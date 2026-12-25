"""Parse a Spotify playlist export file into playlists of entries.

Accepted shapes:

* an Exportify-style CSV (watsonbox's comma-joined artists with ``\\,``
  escapes and ``Track Duration (ms)``, or pavelkomarov's semicolon-joined
  artists and ``Duration (ms)``), comma, semicolon or tab delimited;
* the JSON from Spotify's own data download, either the
  ``{"playlists": [...]}`` wrapper or a single playlist object, from both
  the older generation (no ``trackUri`` / ``addedDate``) and the newer one.

Everything here is a pure function over bytes: no I/O, no network. Callers
run :func:`parse_export` off the event loop.

Caps: input above :data:`MAX_BYTES` is refused before it is decoded; each
playlist keeps its first :data:`MAX_ENTRIES` entries and is flagged
``truncated``; every string is cut at :data:`MAX_STRING` characters.

An entry lacking a title or an artist is kept in its position with the
missing field ``None`` so it can be shown as unavailable where it sits.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass, field

MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 1000
MAX_STRING = 512
# Credited artists kept per entry; the match route accepts the same count.
MAX_ARTISTS = 20

DEFAULT_CSV_NAME = "Imported playlist"

UNREADABLE_MESSAGE = (
    "This file is not a playlist export Jukeplox can read. Use an "
    "Exportify-style CSV, or Spotify's data-download JSON "
    "(Account → Privacy → Download your data)."
)
EMPTY_MESSAGE = (
    "This file holds no track with both a title and an artist. Use an "
    "Exportify-style CSV, or the playlist JSON from Spotify's data-download "
    "JSON."
)
TOO_LARGE_MESSAGE = "This file is larger than the 2 MiB limit for a playlist export."


class PlaylistParseError(Exception):
    """A named parse failure. ``category`` is one of ``too_large``,
    ``unreadable`` or ``empty``; ``message`` is guest-facing."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category
        self.message = message


@dataclass
class PlaylistEntry:
    title: str | None
    artist: str | None
    album: str | None = None
    duration_ms: int | None = None
    artists: list[str] = field(default_factory=list)
    primary_artist: str | None = None
    isrc: str | None = None
    # Known not to be a track before matching (a full-album upload, a removed
    # video); the matcher shows it unavailable without probing the catalog.
    unavailable: bool = False

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "duration_ms": self.duration_ms,
            "artists": list(self.artists),
            "primary_artist": self.primary_artist,
            "isrc": self.isrc,
            "unavailable": self.unavailable,
        }


@dataclass
class ParsedPlaylist:
    name: str
    entries: list[PlaylistEntry]
    truncated: bool = False
    # Set for a playlist read from a service rather than an uploaded file;
    # the device store keys such a playlist by its identifier, not its name.
    source: str | None = None
    source_id: str | None = None

    def to_dict(self) -> dict:
        out = {
            "name": self.name,
            "entries": [e.to_dict() for e in self.entries],
            "truncated": self.truncated,
        }
        if self.source:
            out["source"] = self.source
            out["source_id"] = self.source_id
        return out


# --- shared helpers ---------------------------------------------------------


def _clean(value) -> str | None:
    """Strip, cut at the string cap, and map blank to None."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value:
        return None
    return value[:MAX_STRING]


_UNESCAPED_COMMA = re.compile(r"(?<!\\),")
_FALLBACK_SEPARATORS = (" / ", " & ", " feat. ")

# How a field joins several artists. A structured CSV export picks one
# separator for the whole column, so a value without it is one artist even
# when its name holds a comma or an ampersand.
SPLIT_SEMICOLON = "semicolon"
SPLIT_COMMA = "comma"
SPLIT_GUESS = "guess"


def _split_artists(raw: str | None, mode: str = SPLIT_GUESS) -> tuple[str | None, list[str]]:
    """Return ``(display artist, [artists])``; the first is the primary.

    ``semicolon`` splits on ``;`` only; ``comma`` splits on commas not
    escaped as ``\\,`` (watsonbox escapes commas inside a name). ``guess``
    tries ``;``, then unescaped commas, then `` / ``, `` & ``, `` feat. ``.
    """
    raw = _clean(raw)
    if raw is None:
        return None, []
    if mode == SPLIT_SEMICOLON:
        parts = raw.split(";")
    elif mode == SPLIT_COMMA:
        parts = _UNESCAPED_COMMA.split(raw)
    elif ";" in raw:
        parts = raw.split(";")
    elif _UNESCAPED_COMMA.search(raw):
        parts = _UNESCAPED_COMMA.split(raw)
    else:
        parts = [raw]
        for sep in _FALLBACK_SEPARATORS:
            if sep in raw:
                parts = raw.split(sep)
                break
    artists = [p.replace("\\,", ",").strip()[:MAX_STRING] for p in parts]
    artists = [a for a in artists if a][:MAX_ARTISTS]
    if not artists:
        return None, []
    return ", ".join(artists)[:MAX_STRING], artists


def _make_entry(title, artist, album=None, duration_ms=None, isrc=None,
                split_mode: str = SPLIT_GUESS) -> PlaylistEntry:
    display, artists = _split_artists(artist, split_mode)
    return PlaylistEntry(
        title=_clean(title),
        artist=display,
        album=_clean(album),
        duration_ms=duration_ms,
        artists=artists,
        primary_artist=artists[0] if artists else None,
        isrc=_clean(isrc),
    )


def _parse_duration(raw) -> int | None:
    """Integer milliseconds. A value under 10000 is taken as seconds;
    ``m:ss`` and ``h:mm:ss`` are accepted."""
    raw = _clean(raw)
    if raw is None:
        return None
    try:
        if ":" in raw:
            seconds = 0.0
            for part in raw.split(":"):
                seconds = seconds * 60 + float(part)
            if not math.isfinite(seconds) or seconds < 0:
                return None
            return int(round(seconds * 1000))
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if value < 10000:
        value *= 1000
    return int(round(value))


NAME_CAP = 100  # characters; a 300-character name made every picker option a wall of text


def _finish(name: str, entries: list[PlaylistEntry], truncated: bool) -> ParsedPlaylist:
    if len(name) > NAME_CAP:
        name = name[: NAME_CAP - 1].rstrip() + "\u2026"
    return ParsedPlaylist(name=name, entries=entries, truncated=truncated)


def _has_usable(playlists: list[ParsedPlaylist]) -> bool:
    return any(e.title and e.artist for p in playlists for e in p.entries)


# --- decoding ---------------------------------------------------------------


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


# --- CSV ----------------------------------------------------------------------


def _norm_header(h: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (h or "").lower()).strip()


_SYNONYMS: dict[str, list[str]] = {
    "title": ["track name", "track", "title", "song", "name", "song title"],
    "artist": ["artist name(s)", "artist names", "artist", "artists",
               "artist name", "performer"],
    "album": ["album name", "album"],
    "duration": ["track duration (ms)", "duration (ms)", "duration_ms", "duration"],
    "isrc": ["isrc"],
}
_SYNONYMS_NORM = {k: [_norm_header(s) for s in v] for k, v in _SYNONYMS.items()}


def _map_columns(fieldnames: list[str]) -> dict[str, str]:
    by_norm: dict[str, str] = {}
    for name in fieldnames:
        by_norm.setdefault(_norm_header(name), name)
    columns: dict[str, str] = {}
    for key, synonyms in _SYNONYMS_NORM.items():
        for syn in synonyms:
            if syn in by_norm:
                columns[key] = by_norm[syn]
                break
    return columns


def _sniff_delimiter(text: str) -> str:
    header = text.split("\n", 1)[0]
    try:
        return csv.Sniffer().sniff(header, delimiters=",;\t").delimiter
    except csv.Error:
        return ","


def _parse_csv(text: str) -> list[ParsedPlaylist]:
    if not text.strip():
        raise PlaylistParseError("empty", EMPTY_MESSAGE)
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""),
                                delimiter=_sniff_delimiter(text))
        fieldnames = reader.fieldnames or []
        columns = _map_columns(fieldnames)
        if "title" not in columns or "artist" not in columns:
            raise PlaylistParseError("unreadable", UNREADABLE_MESSAGE)
        rows: list[dict] = []
        truncated = False
        for row in reader:
            if not any((v or "").strip() for v in row.values() if isinstance(v, str)):
                continue  # blank line
            if len(rows) >= MAX_ENTRIES:
                truncated = True
                break
            rows.append(row)
    except csv.Error as exc:
        raise PlaylistParseError("unreadable", UNREADABLE_MESSAGE) from exc
    artist_values = [row.get(columns["artist"]) or "" for row in rows]
    if any(";" in v for v in artist_values):
        split_mode = SPLIT_SEMICOLON
    elif any("," in v for v in artist_values):
        split_mode = SPLIT_COMMA
    else:
        split_mode = SPLIT_GUESS
    entries = [
        _make_entry(
            row.get(columns["title"]),
            row.get(columns["artist"]),
            row.get(columns["album"]) if "album" in columns else None,
            _parse_duration(row.get(columns["duration"])) if "duration" in columns else None,
            row.get(columns["isrc"]) if "isrc" in columns else None,
            split_mode,
        )
        for row in rows
    ]
    playlists = [_finish(DEFAULT_CSV_NAME, entries, truncated)]
    if not _has_usable(playlists):
        raise PlaylistParseError("empty", EMPTY_MESSAGE)
    return playlists


# --- JSON ---------------------------------------------------------------------


def _json_item(item) -> PlaylistEntry | None:
    if not isinstance(item, dict):
        return None
    track = item.get("track")
    if isinstance(track, dict):
        return _make_entry(track.get("trackName"), track.get("artistName"),
                           track.get("albumName"))
    episode = item.get("episode")
    if isinstance(episode, dict):
        # Kept in place with no artist so it shows as unavailable.
        return _make_entry(episode.get("episodeName"), None)
    local = item.get("localTrack")
    if isinstance(local, dict):
        return _make_entry(local.get("trackName"), local.get("artistName"),
                           local.get("albumName"))
    return None


def _json_playlist(obj) -> ParsedPlaylist | None:
    if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
        return None
    entries: list[PlaylistEntry] = []
    truncated = False
    for item in obj["items"]:
        entry = _json_item(item)
        if entry is None:
            continue
        if len(entries) >= MAX_ENTRIES:
            truncated = True
            break
        entries.append(entry)
    name = _clean(obj.get("name")) or "Untitled playlist"
    return _finish(name, entries, truncated)


def _parse_json(text: str) -> list[ParsedPlaylist]:
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise PlaylistParseError("unreadable", UNREADABLE_MESSAGE) from exc

    if isinstance(doc, dict) and isinstance(doc.get("playlists"), list):
        candidates = doc["playlists"]
    elif isinstance(doc, dict) and "items" in doc:
        candidates = [doc]
    elif isinstance(doc, list):
        candidates = doc
    else:
        raise PlaylistParseError("unreadable", UNREADABLE_MESSAGE)

    parsed = [_json_playlist(c) for c in candidates]
    if candidates and all(p is None for p in parsed):
        raise PlaylistParseError("unreadable", UNREADABLE_MESSAGE)
    # A playlist with no entries has nothing to show; leave it out.
    playlists = [p for p in parsed if p is not None and p.entries]
    if not _has_usable(playlists):
        raise PlaylistParseError("empty", EMPTY_MESSAGE)
    return playlists


# --- entry point --------------------------------------------------------------


def parse_export(data: bytes) -> list[ParsedPlaylist]:
    """Parse export bytes into one or more playlists, in file order.

    Raises :class:`PlaylistParseError` with category ``too_large`` (before
    any decoding), ``unreadable`` (neither accepted shape, or no title and
    artist columns) or ``empty`` (no entry with both a title and an artist).
    """
    if len(data) > MAX_BYTES:
        raise PlaylistParseError("too_large", TOO_LARGE_MESSAGE)
    text = _decode(data)
    stripped = text.lstrip()
    if stripped[:1] in ("{", "["):
        return _parse_json(stripped)
    return _parse_csv(text)
