"""Pasted text to a YouTube playlist identifier, or a refusal.

Pure: no I/O. The identifier is the ``list`` query parameter of a
youtube.com (any subdomain) or youtu.be address found anywhere in the text;
nothing else in the link is used. Lists that only their owner can read
(Watch Later, History, Liked videos, Liked music, radio mixes) are refused
here, before the server asks the API for anything.

:class:`YouTubeReadError` is the one typed failure for this feature; its
``message`` is the sentence a guest sees.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

GUEST_MESSAGES = {
    "no_key": "The host has not enabled YouTube playlist links.",
    "not_playlist": (
        "That isn't a YouTube playlist link. Open the playlist on YouTube and "
        "use Share, then Copy link."
    ),
    "personal_list": (
        "That's Watch Later, History, Liked videos or a mix YouTube makes for "
        "each listener, so it can't be loaded. Share a regular playlist instead."
    ),
    "not_found": "This playlist is private or doesn't exist (public and unlisted playlists work).",
    "key_refused": "YouTube refused the host's YouTube key.",
    "quota": "YouTube's daily limit for this host is used up, try tomorrow.",
    "unreachable": "YouTube could not be reached, try again in a minute.",
    "empty": "This playlist has no videos to match.",
}
GUEST_MESSAGES["key_restricted"] = GUEST_MESSAGES["key_refused"]


class YouTubeReadError(Exception):
    """A named failure. ``category`` is one of the keys of
    :data:`GUEST_MESSAGES`; ``message`` is guest-facing."""

    def __init__(self, category: str, message: str | None = None):
        message = message or GUEST_MESSAGES.get(category, GUEST_MESSAGES["unreachable"])
        super().__init__(message)
        self.category = category
        self.message = message


# A youtube.com or youtu.be address anywhere in the text. The host is checked
# again after parsing, so a look-alike domain never passes.
_URL_IN_TEXT = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:[a-z0-9-]+\.)*(?:youtube\.com|youtu\.be)/[^\s<>\"'\u201c\u201d\u2018\u2019]*",
    re.I,
)
_IDENT = re.compile(r"^[A-Za-z0-9_-]{2,}$")
_TRAILING_PUNCT = ".,;:!?)]}'\"\u201d\u2019"
_BROWSE_PLAYLIST_PREFIX = "/browse/VL"
_PERSONAL = {"WL", "HL", "LL", "LM", "RDMM"}
_CURATED_MIX_PREFIX = "RDCLAK5uy_"


def _allowed_host(host: str) -> bool:
    host = host.lower()
    return host in ("youtube.com", "youtu.be") or host.endswith(".youtube.com")


def extract_playlist_id(text: str | None) -> str:
    """The playlist identifier in ``text``. Raises :class:`YouTubeReadError`
    with ``not_playlist`` when there is none and ``personal_list`` for a list
    only its owner can read."""
    for m in _URL_IN_TEXT.finditer(text or ""):
        url = m.group(0)
        if not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if not _allowed_host(parts.hostname or ""):
            continue
        values = parse_qs(parts.query).get("list")
        if values:
            ident = values[0].strip().rstrip(_TRAILING_PUNCT)
        elif parts.path.startswith(_BROWSE_PLAYLIST_PREFIX):
            # YouTube Music's own playlist page: /browse/VL<playlist id>.
            ident = parts.path[len(_BROWSE_PLAYLIST_PREFIX):].rstrip(_TRAILING_PUNCT)
        else:
            continue
        if not _IDENT.match(ident):
            continue
        if ident in _PERSONAL or (ident.startswith("RD") and not ident.startswith(_CURATED_MIX_PREFIX)):
            raise YouTubeReadError("personal_list")
        return ident
    raise YouTubeReadError("not_playlist")
