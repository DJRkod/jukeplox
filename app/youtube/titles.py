"""Turn a YouTube video title and its uploader channel into a playlist entry.

Pure functions, no I/O. The rules are closed lists drawn from a sample of
real playlist items: bare titles on auto-generated "<Artist> - Topic"
channels, "Artist - Title" with noise brackets, the reversed order, album
rips, quoted titles and "Title by Artist". Nothing here scores similarity;
the shipped matcher decides exact, probable or unavailable from the result.

Order for one item:

1. The channel name loses " - Topic", "VEVO", "Official" or "Music" and
   becomes the artist candidate ("Various Artists" gives none).
2. A removed video's placeholder ends the item as unavailable.
3. The title loses a file extension, asterisk groups, noise bracket groups
   at either end, a closed list of trailing noise tokens, and a trailing
   year that follows at least two words.
4. A quoted segment, then "X by Y", then a dash split decide title and artist;
   with none of them the whole title is the title and the channel the artist.
5. The artist segment and the channel are split into the artist list.
6. A title naming a full album, set or mixtape marks the entry unavailable.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from app.playlist.parse import MAX_ARTISTS

# --- closed lists ------------------------------------------------------------

_CHANNEL_TOPIC = re.compile(r"\s+-\s+topic\s*$", re.I)
_CHANNEL_VEVO = re.compile(r"\s*vevo\s*$", re.I)
_CHANNEL_OFFICIAL = re.compile(r"\s*official\s*$", re.I)
_CHANNEL_MUSIC = re.compile(r"\s+music\s*$", re.I)
# Channels run by the artist (or for them): their bare titles never carry the
# artist, so a "by" inside one is part of the song title.
_CHANNEL_ARTIST_OWNED = re.compile(r"(?:\s+-\s+topic|vevo|official)\s*$", re.I)
_NO_ARTIST_CHANNELS = {"various artists"}

REMOVED_PLACEHOLDERS = {"deleted video", "private video"}

_NON_TRACK = re.compile(r"\b(?:full\s+album|album\s+stream|album\s+by|full\s+set|mixtape)\b", re.I)

_YEAR = r"(?:19[5-9]\d|20[0-2]\d)"

# Picture-quality words a video title adds around its noise ("HD", "480p").
_QUALITY = r"(?:hd|hq|uhd|4k|8k|\d{3,4}p|\d{2,3}\s*fps|hd-\d{2,3}fps|widescreen)"
# Bracket content that is never part of a song title, matched against the
# whole content of one bracket group, optionally wrapped in quality words.
_NOISE_CORE = (
    r"official"
    r"|official\b.*\b(?:video|audio|visuali[sz]er|track)\b.*"
    r"|(?:ai\s+)?(?:music|lyrics?)\s+video"
    r"|lyrics?(?:\s+on\s+screen)?"
    r"|with\s+lyrics"
    r"|audio(?:\s+only)?"
    r"|(?:promo\s+)?video"
    r"|(?:hd|uhd|4k)\s+(?:remaster(?:ed)?|upgrade)"
    r"|visuali[sz]er"
    r"|explicit|clean"
    r"|director'?s\s+cut"
    r"|vinyl(?:\s+rip)?"
    r"|(?:new\s+)?leak|new"
    r"|original!*"
    r"|from\s+.+"
    r"|\d{4}"
    r"|[a\u00e1]udio\s+oficial|audio\s+officiel|audio\s+ufficiale|offizielles\s+audio"
)
_NOISE_CONTENT = re.compile(
    r"^(?:" + _QUALITY + r"[\s-]+)*(?:" + _NOISE_CORE + r"|" + _QUALITY + r")(?:[\s-]+" + _QUALITY + r")*$",
    re.I,
)
# A bracket inside a noise bracket ("(Official HD Video [Album Name])").
_NESTED_IN_ROUND = re.compile(r"\(([^()]*?)\s*\[[^\[\]]*\]\s*([^()]*)\)")
_BRACKET_TRAILING = re.compile(r"\s*[(\[{]([^()\[\]{}]*)[)\]}]\s*$")
_BRACKET_LEADING = re.compile(r"^\s*[(\[{]([^()\[\]{}]*)[)\]}]\s*")
_BRACKET_ANY = re.compile(r"\s*[(\[{]([^()\[\]{}]*)[)\]}]")
# A noise group left open at the end ("Title (Official HD Video").
_BRACKET_UNCLOSED = re.compile(r"\s*[(\[{]([^()\[\]{}]*)$")
_ASTERISK_GROUP = re.compile(r"\*+[^*]*\*+")
_EXTENSION = re.compile(r"\.(?:mp4|mp3|m4a|webm|mkv|avi|flv|mov|wmv|wav|flac)\s*$", re.I)
# A trailing token or phrase from a closed list, after a space or a dash.
_TRAILING_TOKEN = re.compile(
    r"(?:\s*[-\u2013\u2014]+\s*|\s+)(?:lyrics|hq|hd|4k|vinyl|audio|widescreen|\d{3,4}p"
    r"|official(?:\s+(?:music|lyrics?|hd|4k))*\s+(?:video|audio))\s*$",
    re.I,
)
_TRAILING_YEAR = re.compile(r"\s+" + _YEAR + r"\s*$")
_TRAILING_VIDEO = re.compile(r"\s+video\s*$", re.I)

# Dash separators: a run of hyphens, an en or em dash, or a single hyphen with
# a space on at least one side. A hyphen with no space either side is tried
# separately and only splits when one side equals the channel artist.
_DASH_SPLIT = re.compile(r"\s*(?:-{2,}|[\u2013\u2014]+)\s*|\s+-\s*|\s*-\s+|\s+:\s+")
_TIGHT_HYPHEN = re.compile(r"(?<=\S)-(?=\S)")
_COLON_PREFIX = re.compile(r"^(.+?):\s+(.+)$")
_WRAPPING_QUOTES = re.compile(r"^['\u2018\u2019\"\u201c\u201d](.+)['\u2018\u2019\"\u201c\u201d]$")

_TRACK_NUMBER = re.compile(r"^(?:\d{1,3}\.?|[A-Da-d]\d{1,2})$")
_LIVE_START = re.compile(r"^live\b", re.I)
_HAS_YEAR = re.compile(r"\b" + _YEAR + r"\b")

_QUOTED = re.compile(r'"([^"]+)"|\u201c([^\u201d]+)\u201d|\'\'(.+?)\'\'')
# Where a venue remainder starts inside the text before a quoted title.
_VENUE_CUT = re.compile(r"\s*@|\s+live\s+(?:at|in|from)\b", re.I)
_BY = re.compile(r"^(.+)\s+by\s+(.+)$", re.I)

_ARTIST_SEP = re.compile(
    r"\s*(?:,|&|\s[xX]\s|\b(?:feat\.?|ft\.?|featuring):?\s)\s*", re.I
)
_ARTIST_TRAILING_BRACKET = re.compile(r"\s*[(\[][^()\[\]]*[)\]]\s*$")


@dataclass
class VideoEntry:
    """What one video becomes: the fields a playlist entry is built from."""

    title: str | None
    artist: str | None
    artists: list[str] = field(default_factory=list)
    primary_artist: str | None = None
    unavailable: bool = False


# --- helpers -------------------------------------------------------------------


def _norm(s: str | None) -> str:
    """Comparison key for channel agreement: accents, case, punctuation and a
    leading "the" folded; "&" read as "and"."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    s = re.sub(r"^\s*the\s+", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _tidy(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" \t-\u2013\u2014|:")


def channel_candidate(channel: str | None) -> str | None:
    """The uploader channel name as an artist, or None."""
    name = (channel or "").strip()
    if not name:
        return None
    name = _CHANNEL_TOPIC.sub("", name)
    name = _CHANNEL_VEVO.sub("", name)
    while True:
        out = _CHANNEL_MUSIC.sub("", _CHANNEL_OFFICIAL.sub("", name)).strip()
        if out == name or not out:
            break
        name = out
    name = name.strip()
    if not name or name.lower() in _NO_ARTIST_CHANNELS:
        return None
    return name


def _flatten_noise_nesting(s: str) -> str:
    def flat(m):
        outer = (m.group(1) + " " + m.group(2)).strip()
        return f"({outer})" if _NOISE_CONTENT.match(outer) else m.group(0)
    return _NESTED_IN_ROUND.sub(flat, s)


def _strip_noise_brackets(s: str) -> str:
    s = _flatten_noise_nesting(s)
    m = _BRACKET_UNCLOSED.search(s)
    if m and _NOISE_CONTENT.match(m.group(1).strip()) and s[:m.start()].strip():
        s = s[:m.start()]
    inner = _BRACKET_ANY.sub(lambda g: "" if _NOISE_CONTENT.match(g.group(1).strip()) else g.group(0), s)
    if inner.strip():
        s = inner
    while True:
        m = _BRACKET_TRAILING.search(s)
        if m and _NOISE_CONTENT.match(m.group(1).strip()) and s[:m.start()].strip():
            s = s[:m.start()]
            continue
        m = _BRACKET_LEADING.match(s)
        if m and _NOISE_CONTENT.match(m.group(1).strip()) and s[m.end():].strip():
            s = s[m.end():]
            continue
        return s


def _last_segment(s: str) -> str:
    return _DASH_SPLIT.split(s)[-1]


def _strip_trailing_video(s: str) -> str:
    """A trailing bare "Video" goes only after two or more words in the same
    dash segment, so a song called "Video" keeps its title."""
    m = _TRAILING_VIDEO.search(s)
    if not m or len(_last_segment(s[:m.start()]).split()) < 2:
        return s
    return s[:m.start()]


def _strip_trailing_year(s: str) -> str:
    """Drop a trailing year only when two or more words precede it in the
    same dash segment, so "1999" and "Disco 2000" keep theirs."""
    m = _TRAILING_YEAR.search(s)
    if not m:
        return s
    if len(_last_segment(s[:m.start()]).split()) < 2:
        return s
    return s[:m.start()]


def clean_title(raw: str) -> str:
    """Remove the noise that is never part of a song title."""
    s = _EXTENSION.sub("", raw)
    s = _ASTERISK_GROUP.sub(" ", s)
    s = _tidy(s)
    while True:
        before = s
        s = _strip_noise_brackets(s)
        out = _TRAILING_TOKEN.sub("", s)
        if out.strip():
            s = out
        s = _strip_trailing_year(s)
        s = _strip_trailing_video(s)
        s = _tidy(s)
        if s == before:
            return s


def _split_artist_text(text: str | None) -> list[str]:
    if not text:
        return []
    parts = []
    for part in _ARTIST_SEP.split(text):
        part = _ARTIST_TRAILING_BRACKET.sub("", part)
        part = part.strip(" ()[]")
        if part:
            parts.append(part)
    return parts


def _agrees(text: str, chan: str | None) -> bool:
    """The text, or one act it names, is the channel artist."""
    if not chan:
        return False
    key = _norm(chan)
    if _norm(text) == key:
        return True
    return any(_norm(p) == key for p in _split_artist_text(text))


def _build(title: str | None, artist_text: str | None, chan: str | None) -> VideoEntry:
    """Assemble the entry. The channel artist leads the list when it is used;
    the artist text, as written, is the display credit when there is one."""
    names: list[str] = []
    if chan and (artist_text is None or _agrees(artist_text, chan)):
        names.append(chan)
        names.extend(_split_artist_text(chan))
    if artist_text:
        names.extend(_split_artist_text(artist_text))
    seen: set[str] = set()
    artists: list[str] = []
    for n in names:
        k = _norm(n)
        if k and k not in seen:
            seen.add(k)
            artists.append(n)
    artists = artists[:MAX_ARTISTS]
    display = artist_text or chan
    if display:
        display = _ARTIST_TRAILING_BRACKET.sub("", display).strip() or display
    if title:
        title = _tidy(title)
        unquoted = _WRAPPING_QUOTES.match(title)
        if unquoted and unquoted.group(1).strip():
            title = unquoted.group(1).strip()
    return VideoEntry(
        title=title or None,
        artist=display if artists else None,
        artists=artists,
        primary_artist=artists[0] if artists else None,
    )


# --- the three title shapes ------------------------------------------------------


def _from_quotes(s: str, chan: str | None, topic: bool) -> VideoEntry | None:
    m = _QUOTED.search(s)
    if not m:
        return None
    title = next(g for g in m.groups() if g)
    before = _tidy(s[:m.start()])
    after = _tidy(s[m.end():])
    cut = _VENUE_CUT.search(before)
    if cut:
        before = _tidy(before[:cut.start()])
    artist = before or None
    if topic and artist and not _agrees(artist, chan):
        # A Topic title is the bare song title; the quote belongs to it.
        return None
    if artist is None and after:
        by = re.match(r"^by\s+(.+)$", after, re.I)
        if by:
            artist = _tidy(re.split(r"\s+feat\b[.:]?", by.group(1), maxsplit=1, flags=re.I)[0]) or None
    return _build(title, artist, chan)


def _from_by(s: str, chan: str | None, artist_owned: bool) -> VideoEntry | None:
    if _DASH_SPLIT.search(s):
        return None
    m = _BY.match(s)
    if not m:
        return None
    title, artist = _tidy(m.group(1)), _tidy(m.group(2))
    # On an artist-owned channel the title is bare and the channel is the
    # artist, so "Stand by Me" stays whole unless "by" names the channel.
    if artist_owned and not _agrees(artist, chan):
        return None
    return _build(title, artist, chan)


def _segments(s: str, chan: str | None) -> list[str]:
    segs = [p for p in (_tidy(x) for x in _DASH_SPLIT.split(s)) if p]
    if len(segs) == 1 and chan:
        for m in _TIGHT_HYPHEN.finditer(s):
            left, right = _tidy(s[:m.start()]), _tidy(s[m.end():])
            if left and right and (_agrees(left, chan) or _agrees(right, chan)):
                return [left, right]
        # "Artist: Title" when the left side names the channel artist.
        m = _COLON_PREFIX.match(s)
        if m and _agrees(_tidy(m.group(1)), chan):
            return [_tidy(m.group(1)), _tidy(m.group(2))]
    return segs


def _from_two(a: str, b: str, chan: str | None, topic: bool, whole: str) -> VideoEntry:
    if _agrees(a, chan):
        return _build(b, a, chan)
    if _agrees(b, chan):
        return _build(a, b, chan)
    if topic:
        # Neither side names the auto-generated channel's artist, so the dash
        # belongs to the title ("River Deep - Mountain High").
        return _build(whole, None, chan)
    return _build(b, a, chan)


def _from_dashes(s: str, chan: str | None, topic: bool) -> VideoEntry | None:
    segs = _segments(s, chan)
    if len(segs) < 2:
        return None
    if len(segs) >= 3:
        for i, seg in enumerate(segs):
            if i + 1 < len(segs) and _TRACK_NUMBER.match(seg):
                if chan:
                    # Album - 05 - Title: the album goes with the number.
                    return _build(segs[i + 1], None, chan)
                segs = segs[:i] + segs[i + 1:]
                break
    if len(segs) >= 3 and (_LIVE_START.match(segs[-1]) or _HAS_YEAR.search(segs[-1])):
        segs = segs[:-1]
    if len(segs) == 2:
        return _from_two(segs[0], segs[1], chan, topic, s)
    for i, seg in enumerate(segs):
        if _agrees(seg, chan):
            return _build(" - ".join(segs[:i] + segs[i + 1:]), seg, chan)
    return _build(" - ".join(segs[1:]), segs[0], chan)


# --- entry point -------------------------------------------------------------------


def parse_video(title: str | None, channel: str | None) -> VideoEntry:
    """One video's entry fields from its title and its uploader channel name."""
    raw = (title or "").strip()
    if not raw:
        return VideoEntry(title=None, artist=None, unavailable=True)
    if raw.lower() in REMOVED_PLACEHOLDERS and not (channel or "").strip():
        return VideoEntry(title=raw, artist=None, unavailable=True)

    chan = channel_candidate(channel)
    topic = bool(channel and _CHANNEL_TOPIC.search(channel))
    artist_owned = bool(channel and _CHANNEL_ARTIST_OWNED.search(channel))
    cleaned = clean_title(raw) or raw

    entry = (
        _from_quotes(cleaned, chan, topic)
        or _from_by(cleaned, chan, artist_owned)
        or _from_dashes(cleaned, chan, topic)
        or _build(cleaned, None, chan)
    )
    if _NON_TRACK.search(raw):
        entry.unavailable = True
    if not entry.title:
        entry.unavailable = True
    return entry
