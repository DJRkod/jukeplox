"""Playlist catalog matcher: classify export-file entries against the live
``catalog_track`` table as exact, probable or unavailable.

Matching runs on the server against the catalog, never by walking a live
source: the catalog is source-neutral and already filtered to enabled
libraries at rebuild time, so "no enabled source holds it" is absence from
the table, and a rescan or a disabled source shows up on the very next call.

Two tiers, both indexed:

* **Exact by identity.** ``browse_base_key`` of the entry's title and its
  primary artist is probed against ``idx_catalog_track_identity``. Equal
  base keys are equal under any pattern-rule set, so a hit is exact without
  consulting the rules.
* **Candidates by title prefix.** On a miss, every track whose ``title_base``
  starts with the entry's *stripped* title base is fetched by an index
  range, and each is compared to the entry after both pass through the
  admin's pattern rules (``normalize``). Equal after the rules alone is
  exact; equal only after one bounded strip (a version-vocabulary tail such
  as "- Remastered 2019" / "(Live at Pier 9)", or a featured-artist group)
  is probable. Nothing promotes a probable to exact.

Pattern rules affect comparison, never retrieval: a rule can make two
spellings equal, but it does not change which rows the prefix range finds.
Duration within three seconds only orders candidates that already match;
an unknown duration does nothing and a mismatch never vetoes.

Database access stays on the event loop through the store's async
accessors, batched per chunk of entries; the pure-Python normalise / strip /
compare pass over the fetched candidates runs in a worker thread.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata

from app import database
from app.catalog import store
from app.normalize import compile_rules, normalize
from app.plex.client import browse_base_key

EXACT = "exact"
PROBABLE = "probable"
UNAVAILABLE = "unavailable"

DURATION_TOLERANCE_MS = 3000

CHUNK_SIZE = 200

# Version vocabulary: the first word of a trailing " - phrase" or a trailing
# bracketed group, optionally preceded or followed by a four-digit year, with
# any further words after it ("Remastered 2019", "2011 Remaster",
# "Live at Pier 9", "Radio Edit", "Mono Version", "Deluxe Edition").
_VOCAB = r"(?:remaster(?:ed)?|live|radio edit|version|mix|mono|stereo|deluxe)"
_VERSION_TAIL = re.compile(
    r"\s+-\s+(?:\d{4}\s+)?" + _VOCAB + r"\b.*$"
    r"|\s*[(\[]\s*(?:\d{4}\s+)?" + _VOCAB + r"\b[^()\[\]]*[)\]]\s*$"
)

# Featured-artist group: a trailing "feat. X" / "ft. X" / "featuring X", bare
# or bracketed, in a title or an artist credit.
_FEAT_WORD = r"(?:feat\.?|ft\.?|featuring)"
_FEAT_TAIL = re.compile(
    r"\s*[(\[]\s*" + _FEAT_WORD + r"\s+[^()\[\]]*[)\]]\s*$"
    r"|\s+" + _FEAT_WORD + r"\s+.*$"
)

# Catalog-artist splits for artist agreement: a credit that carries a
# featured act, an ampersand or a comma names several acts; any listed entry
# artist equal to one of them agrees.
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|\(|\)|\[|\]|\b" + _FEAT_WORD + r"\s)\s*")

# Export-file artist field separators (several acts in one string).
_ENTRY_ARTIST_SEP = re.compile(r"\s*[,;]\s*")


# Loose key for the probable tier only: accents, punctuation, spacing and a
# leading "the" folded, so "Heart‐Shaped Box" (U+2010), "Hey Man, Nice Shot",
# "Dinosaur Jr." and "The Prodigy" agree with the plain spelling. Equality
# under this key is never exact.
_LOOSE_DROP = re.compile(r"[^0-9a-z]+")
_LOOSE_ARTICLE = re.compile(r"^\s*the\s+")
# Retrieval: the leading run of plain characters, so a title whose catalog
# spelling differs only in punctuation is still among the candidates.
_PLAIN_RUN = re.compile(r"^[0-9a-z ]+")
_MIN_PLAIN_PREFIX = 4


def _loose(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return _LOOSE_DROP.sub("", _LOOSE_ARTICLE.sub("", s))


def _plain_prefix(prefix: str) -> str | None:
    """A shorter retrieval prefix that stops at the first punctuation mark,
    or None when the prefix has none or the plain part is too short."""
    m = _PLAIN_RUN.match(prefix)
    if not m or m.end() == len(prefix):
        return None
    plain = m.group(0).rstrip()
    return plain if len(plain) >= _MIN_PLAIN_PREFIX else None


def strip_version(s: str) -> str:
    """Remove every trailing version-vocabulary tail (stacked tails too)."""
    while True:
        out = _VERSION_TAIL.sub("", s).strip()
        if out == s or not out:
            return out if out else s
        s = out


def strip_featured(s: str) -> str:
    """Remove a trailing featured-artist group."""
    out = _FEAT_TAIL.sub("", s).strip()
    return out or s


def _strip(s: str) -> str:
    """Both bounded strips, applied until stable."""
    while True:
        out = strip_featured(strip_version(s))
        if out == s:
            return s
        s = out


def _entry_artists(entry: dict) -> list[str]:
    """The entry's listed artists, first-listed first. An explicit ``artists``
    list wins; otherwise the single ``artist`` field is split on the export
    separators. Always includes the unsplit credit so a single act whose name
    contains a comma still probes the index as written."""
    listed = entry.get("artists")
    single = (entry.get("artist") or "").strip()
    out: list[str] = []
    if isinstance(listed, list) and listed:
        out = [str(a).strip() for a in listed if str(a or "").strip()]
    elif single:
        out = [a for a in _ENTRY_ARTIST_SEP.split(single) if a]
    if single and single not in out:
        out.insert(1 if out else 0, single)
    return out


def _entry_duration(entry: dict) -> int | None:
    d = entry.get("duration_ms")
    try:
        d = int(d) if d is not None else None
    except (TypeError, ValueError):
        return None
    return d if d and d > 0 else None


class _Entry:
    """One entry's precomputed keys: base keys for the index probe and the
    prefix range, computed once on the loop before the batch is issued."""

    __slots__ = ("raw", "title", "artist", "artists", "duration_ms",
                 "title_base", "artist_bases", "prefix", "plain_prefix", "premarked")

    def __init__(self, raw: dict):
        self.raw = raw
        self.premarked = bool(raw.get("unavailable"))
        self.title = str(raw.get("title") or "").strip()
        self.artists = _entry_artists(raw)
        self.artist = str(raw.get("artist") or (self.artists[0] if self.artists else "")).strip()
        self.duration_ms = _entry_duration(raw)
        self.title_base = browse_base_key(self.title)
        # Primary probes: the unsplit credit and the first-listed act.
        bases = [browse_base_key(a) for a in self.artists[:2]]
        self.artist_bases = list(dict.fromkeys(b for b in bases if b))
        self.prefix = _strip(self.title_base)
        self.plain_prefix = _plain_prefix(self.prefix)


def _unavailable(e: _Entry) -> dict:
    return {
        "state": UNAVAILABLE, "track_id": None, "plex_held": False,
        "title": e.title, "artist": e.artist, "album": e.raw.get("album"),
        "duration_ms": e.duration_ms,
        "entry_title": e.title, "entry_artist": e.artist,
    }


def _matched(e: _Entry, state: str, row: dict) -> dict:
    return {
        "state": state, "track_id": row["identity"], "plex_held": False,
        "title": row.get("title"), "artist": row.get("artist"),
        "album": row.get("album"), "album_id": row.get("album_identity"),
        "duration_ms": row.get("duration_ms"),
        "entry_title": e.title, "entry_artist": e.artist,
    }


def _rank_key(e: _Entry, state: str, row: dict) -> tuple:
    """Exact before probable, then duration agreement (only when both sides
    know a duration), then the closest duration inside the band, then lowest
    identity."""
    agree, delta = 1, 0
    d = row.get("duration_ms")
    if e.duration_ms is not None and d:
        delta = abs(int(d) - e.duration_ms)
        agree = 0 if delta <= DURATION_TOLERANCE_MS else 1
    return (0 if state == EXACT else 1, agree, delta if agree == 0 else 0, str(row["identity"]))


def _title_tier(entry_norm: str, cand_norm: str) -> str | None:
    if entry_norm == cand_norm:
        return EXACT
    if _strip(entry_norm) == _strip(cand_norm):
        return PROBABLE
    loose = _loose(_strip(entry_norm))
    if loose and loose == _loose(_strip(cand_norm)):
        return PROBABLE
    return None


def _artist_tier(entry_norms: list[str], cand_base: str, compiled) -> str | None:
    """Artist agreement under the rules. Exact: the first-listed (or unsplit)
    entry artist equals the catalog artist, or any listed entry artist equals
    one act of a catalog credit that carries a feat./&/comma split. Probable:
    equal only after the featured-artist strip on the entry side."""
    cand_norm = normalize(cand_base, compiled).strip()
    if not entry_norms:
        return None
    if cand_norm in entry_norms[:2]:
        return EXACT
    parts = [normalize(p, compiled).strip() for p in _ARTIST_SPLIT.split(cand_base)]
    parts = [p for p in parts if p]
    if len(parts) > 1 and any(a in parts for a in entry_norms):
        return EXACT
    cand_stripped = strip_featured(cand_norm)
    for a in entry_norms[:2]:
        if strip_featured(a) == cand_stripped:
            return PROBABLE
    loose_cands = {_loose(c) for c in [cand_norm, *(parts if len(parts) > 1 else [])]} - {""}
    if any(_loose(a) in loose_cands for a in entry_norms[:2]):
        return PROBABLE
    return None


def _combine(title: str | None, artist: str | None) -> str | None:
    if title is None or artist is None:
        return None
    return EXACT if title == EXACT and artist == EXACT else PROBABLE


def _classify_chunk(entries: list[_Entry], exact_rows: list[list[dict]],
                    cand_rows: list[list[dict]], compiled) -> list[tuple[str, dict] | None]:
    """Pure compare pass (worker thread): per entry, the chosen
    ``(state, row)`` or None."""
    out: list[tuple[str, dict] | None] = []
    for e, exact, cands in zip(entries, exact_rows, cand_rows):
        if exact:
            best = min(exact, key=lambda r: _rank_key(e, EXACT, r))
            out.append((EXACT, best))
            continue
        if not cands:
            out.append(None)
            continue
        title_norm = normalize(e.title_base, compiled).strip()
        artist_norms = [normalize(browse_base_key(a), compiled).strip() for a in e.artists]
        artist_norms = [a for a in artist_norms if a]
        best = None
        best_key = None
        for row in cands:
            tt = _title_tier(title_norm, normalize(row.get("title_base") or "", compiled).strip())
            if tt is None:
                continue
            at = _artist_tier(artist_norms, row.get("artist_base_key") or "", compiled)
            state = _combine(tt, at)
            if state is None:
                continue
            key = _rank_key(e, state, row)
            if best_key is None or key < best_key:
                best, best_key = (state, row), key
        out.append(best)
    return out


async def _plex_held_flags(track_ids: list[str]) -> dict[str, bool]:
    """``plex_held`` per matched identity, mirroring the guest/admin list
    annotation: a holder from an enabled Plex source. Resolved live through
    one bulk holds read so a rescan or a disabled source is reflected."""
    if not track_ids:
        return {}
    from app import state
    from app.catalog import views
    try:
        enabled = await state.plex_enabled_source_ids()
    except Exception:
        enabled = set()
    if not enabled:
        return {tid: False for tid in track_ids}
    holds_map = await store.get_holds_map("track", track_ids)
    return {tid: views.holds_plex_held(holds_map.get(tid), enabled) for tid in track_ids}


async def match_entries(entries: list[dict]) -> list[dict]:
    """Classify ``entries`` (``{title, artist, artists?, album?, duration_ms?,
    unavailable?}``) against the live catalog, one result per entry in the
    input order (an entry marked ``unavailable`` is not probed):
    ``{state, track_id, plex_held, title, artist, album, duration_ms,
    entry_title, entry_artist}`` — the catalog's values for a matched row,
    the entry's own for an unavailable one."""
    if not entries:
        return []
    compiled = compile_rules(await database.get_pattern_rules())
    prepared = [_Entry(raw) for raw in entries]
    results: list[dict] = []
    prefix_cache: dict[str, list[dict]] = {}

    for start in range(0, len(prepared), CHUNK_SIZE):
        chunk = prepared[start:start + CHUNK_SIZE]
        exact_rows: list[list[dict]] = []
        cand_rows: list[list[dict]] = []
        for e in chunk:
            exact: list[dict] = []
            if e.premarked:
                exact_rows.append(exact)
                cand_rows.append([])
                continue
            if e.title_base:
                for ab in e.artist_bases:
                    exact.extend(await store.find_tracks_by_identity(e.title_base, ab))
            exact_rows.append(exact)
            cands: list[dict] = []
            if not exact and e.prefix and e.artist_bases:
                if e.prefix not in prefix_cache:
                    prefix_cache[e.prefix] = await store.find_tracks_by_title_prefix(e.prefix)
                cands = prefix_cache[e.prefix]
                if e.plain_prefix:
                    if e.plain_prefix not in prefix_cache:
                        prefix_cache[e.plain_prefix] = await store.find_tracks_by_title_prefix(e.plain_prefix)
                    seen = {r["identity"] for r in cands}
                    cands = cands + [r for r in prefix_cache[e.plain_prefix] if r["identity"] not in seen]
            cand_rows.append(cands)
        picks = await asyncio.to_thread(_classify_chunk, chunk, exact_rows, cand_rows, compiled)
        for e, pick in zip(chunk, picks):
            results.append(_matched(e, pick[0], pick[1]) if pick else _unavailable(e))

    matched_ids = [r["track_id"] for r in results if r["track_id"]]
    flags = await _plex_held_flags(list(dict.fromkeys(matched_ids)))
    for r in results:
        if r["track_id"]:
            r["plex_held"] = flags.get(r["track_id"], False)
    return results
