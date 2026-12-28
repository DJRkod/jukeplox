"""Search track ranking: order a merged track list so the version a guest most
likely means comes first.

Pure: no I/O. Both search paths call it, the native Plex path and the
multi-source catalog path, so a guest gets the same order either way.

Order, outermost first:

1. **Match tier**, judged on the title with any version or featured-artist
   tail removed: exact title, title starting with the query, title containing
   a word that starts with the query, then everything else (tracks matched by
   artist name). Tag-only matches are appended after the ranked list by the
   caller. On the native path a copy never ranks
   below the tier its Plex relevance score indicates, which covers titles Plex
   matched through folding the pattern rules don't do.
2. **Song popularity**: copies of one song by one artist form a group that
   takes the best tier and the highest popularity among them. Groups with a
   popularity come before groups without one.
3. **Artist, then the lead copy's album**, A to Z, for equal or missing
   popularity; the Plex score orders the artist-name bucket before that.
4. **Within a song**, a copy matching a version the guest typed ("(live)")
   leads; otherwise the original copy leads: no version tail in the title, no
   "live" in the album title, and not on an album Plex types Live, Remix,
   Compilation, DJ Mix, Mixtape or Demo; then a plain album before an EP
   before a single (Soundtrack and Spoken Word count as albums), then the
   earliest year, then the copy from the album with more tracks. Arrival
   order breaks any remaining tie.

A search ending in "live", "remix" or "version" (bare, after " - ", or in
brackets, after other text) asks for that kind of version. Tiers are then
judged against the text before the qualifier, and within each tier every
copy whose trailing title group (or, for "live" and "remix", album title or
album release type) carries the word ranks above every copy that does not.
For "version", a song (same artist and title before any trailing group) none
of whose copies says "version" lets its copies on Remix-typed albums match
instead. A title equal to the full search, as written or without its trailing
group, ranks above all.

The input list and its tracks are never modified.
"""

from __future__ import annotations

import re
from typing import Iterable

from app.normalize import normalize
from app.title_tails import strip_featured, strip_tails, strip_version

LITERAL, EXACT, STARTS_WITH, WORD, OTHER = -1, 0, 1, 2, 3

_QUALIFIERS = {
    "live": re.compile(r"\blive\b"),
    "remix": re.compile(r"\bremix(?:es|ed)?\b"),
    "version": re.compile(r"\bversions?\b"),
}
_ALBUM_QUALIFIERS = {"live", "remix"}


def _qualifier_form(group: str) -> str:
    return rf"(?P<{group}>live|remix(?:es|ed)?|versions?)"


_QUALIFIED_QUERY = re.compile(
    r"^(?P<base>.*?\S)\s*(?:[(\[]\s*" + _qualifier_form("bracketed") + r"\s*[)\]]"
    r"|\s-\s*" + _qualifier_form("dashed")
    + r"|\s" + _qualifier_form("bare") + r")\s*$"
)
# (?<!\s): start only at the beginning of a whitespace run (see title_tails).
_TRAILING_GROUP = re.compile(r"(?<!\s)\s*[(\[][^()\[\]]*[)\]]\s*$|(?<!\s)\s+-\s+.*$")

_LIVE_ALBUM = re.compile(r"\blive\b")
# Release types (Plex format / content type, via album_meta "subtype").
_DEMOTED_TYPES = {"live", "remix", "compilation", "dj_mix", "mixtape", "demo"}
_FORMAT_RANK = {"ep": 1, "single": 2}
# Artist credits that name no single act; each such track is its own song.
_NO_ACT = {"", "various artists", "various", "va"}


def _score_tier(score: float | None) -> int:
    """Plex hub relevance bands: 0.91 exact, 0.71 starts-with, 0.31 word."""
    if score is None:
        return OTHER
    if score >= 0.9:
        return EXACT
    if score >= 0.7:
        return STARTS_WITH
    if score >= 0.3:
        return WORD
    return OTHER


def _version_words(s: str) -> set[str]:
    """Words of a trailing version tail ("hurt (live at pier 9)" -> live, at,
    pier, 9); empty when the text has no such tail."""
    versionless = strip_version(s)
    if versionless == s or not s.startswith(versionless):
        return set()
    return set(re.findall(r"[0-9a-z]+", s[len(versionless):]))


def _parse_qualifier(q: str) -> tuple[str, str | None]:
    m = _QUALIFIED_QUERY.match(q)
    if not m:
        return q, None
    word = m.group("bracketed") or m.group("dashed") or m.group("bare")
    stem = next(k for k in _QUALIFIERS if word.startswith(k))
    return m.group("base").strip(), stem


def qualifier_base(query: str) -> str | None:
    """The text before a trailing version qualifier ("closer live" -> "closer"),
    or None when the search carries no qualifier."""
    base, qualifier = _parse_qualifier((query or "").lower().strip())
    return base if qualifier else None


def _title_tier(title: str, query: str) -> int:
    if not query:
        return OTHER
    if title == query:
        return EXACT
    if title.startswith(query):
        return STARTS_WITH
    if re.search(r"(?:^|\W)" + re.escape(query), title):
        return WORD
    return OTHER


def rank_tracks(
    tracks: Iterable,
    query: str,
    compiled: list,
    album_meta: dict | None = None,
) -> list:
    """Return ``tracks`` in ranked order as a new list.

    ``compiled`` is the compiled pattern-rule list (``normalize`` input).
    ``album_meta`` maps an album id to ``{"track_count": int|None,
    "year": int|None, "subtype": str|None}``.
    """
    album_meta = album_meta or {}

    def norm(s: str | None) -> str:
        return normalize(s or "", compiled).strip()

    q = norm(query)
    q_bare = strip_tails(q)
    base, qualifier = _parse_qualifier(q)
    typed_version = set() if qualifier else _version_words(q)

    copies = []
    for idx, t in enumerate(tracks):
        title = norm(t.title)
        versionless = strip_version(title)
        bare = strip_tails(versionless)
        trail = _TRAILING_GROUP.search(title) if qualifier else None
        untrailed = title[:trail.start()].strip() if trail else title
        if qualifier:
            tier = min(_title_tier(title, base), _title_tier(untrailed, base),
                       _title_tier(bare, base))
        else:
            tier = _title_tier(title, q)
            if bare != title:
                tier = min(tier, _title_tier(bare, q))
            if q_bare != q:
                tier = min(tier, _title_tier(bare, q_bare))
        tier = min(tier, _score_tier(getattr(t, "search_score", None)))
        if qualifier and q in (title, untrailed):
            tier = LITERAL
        artist = norm(strip_featured(norm(t.artist)))
        meta = album_meta.get(t.album_id) or {}
        year = t.year or meta.get("year")
        count = meta.get("track_count")
        rtype = (meta.get("subtype") or "").lower()
        album = norm(t.album)
        is_version = (versionless != title or bool(_LIVE_ALBUM.search(album))
                      or rtype in _DEMOTED_TYPES)
        trail_hit = bool(trail and _QUALIFIERS[qualifier].search(trail.group()))
        album_hit = qualifier in _ALBUM_QUALIFIERS and bool(
            _QUALIFIERS[qualifier].search(album) or rtype == qualifier)
        copies.append({
            "t": t, "idx": idx, "tier": tier, "artist": artist, "album": album,
            "matches": trail_hit or album_hit, "rtype": rtype,
            "bare": bare, "untrailed_bare": strip_tails(untrailed),
            "pop": getattr(t, "popularity", None),
            "score": getattr(t, "search_score", None),
            # A guest who typed a version ("hurt (live)") wants that copy
            # first; otherwise the original leads.
            "copy_key": (
                not (typed_version and typed_version <= (
                    _version_words(title) | set(re.findall(r"[0-9a-z]+", album)))),
                is_version, _FORMAT_RANK.get(rtype, 0),
                year is None, year or 0, count is None, -(count or 0), idx),
        })

    if qualifier == "version":
        # Per song, Remix-typed copies stand in only when no copy says "version".
        titled = {(c["artist"], c["untrailed_bare"]) for c in copies if c["matches"]}
        for c in copies:
            if c["rtype"] == "remix" and (c["artist"], c["untrailed_bare"]) not in titled:
                c["matches"] = True
    for c in copies:
        c["song"] = ((c["artist"], c["untrailed_bare"] if c["matches"] else c["bare"],
                      c["matches"])
                     if c["artist"] not in _NO_ACT else ("\0", c["idx"]))

    groups: dict = {}
    for c in copies:
        groups.setdefault(c["song"], []).append(c)

    def group_key(members: list) -> tuple:
        members.sort(key=lambda c: c["copy_key"])
        lead = members[0]
        tier = min(c["tier"] for c in members)
        pops = [c["pop"] for c in members if c["pop"] is not None]
        pop = max(pops) if pops else None
        scores = [c["score"] for c in members if c["score"] is not None]
        other_score = -max(scores) if (tier == OTHER and scores) else 0.0
        return (
            tier,
            not lead["matches"],
            pop is None,
            -(pop or 0),
            other_score,
            lead["artist"],
            lead["album"],
            min(c["idx"] for c in members),
        )

    ordered = sorted(groups.values(), key=group_key)
    return [c["t"] for members in ordered for c in members]
