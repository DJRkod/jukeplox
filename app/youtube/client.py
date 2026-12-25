"""YouTube Data API reader: one playlist's title and items, with the host's key.

This is the only module in the app that contacts YouTube, and it contacts
only the Data API host below, only with a key the host stored. A guest's
link read makes two kinds of call: the playlist lookup (title) and the item
pages, 50 items each, until the playlist ends or the entry cap is reached.
Saving a key makes one validation call that reads no playlist.

The key travels in the ``x-goog-api-key`` header. httpx logs every request
URL at INFO and the app runs at INFO, so the ``httpx`` logger is raised to
WARNING and filtered so no record naming this host is ever written; failures
here are logged by category and playlist identifier only.

A read is all-or-nothing: any failed page fails the read with a
:class:`YouTubeReadError`, and nothing returns an empty success. Identical
playlist identifiers read at the same time share one read.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from app.playlist.parse import MAX_ENTRIES, MAX_STRING, ParsedPlaylist, PlaylistEntry, _finish
from app.youtube.links import YouTubeReadError
from app.youtube.titles import parse_video

API_BASE = "https://www.googleapis.com/youtube/v3"
_API_HOST = "www.googleapis.com/youtube"

# A cold TLS connection to a third-party API can take several seconds; a 3 s
# timeout once made every lyrics lookup fail soft (see app/lyrics/client.py).
REQUEST_TIMEOUT = 10.0
READ_DEADLINE = 60.0
PAGE_SIZE = 50
# False sends the key as the ``key`` query parameter instead; the log filter
# below keeps it out of the log either way.
KEY_IN_HEADER = True

_ITEM_FIELDS = "nextPageToken,items(snippet(title,position,videoOwnerChannelTitle,resourceId/videoId))"
_TITLE_FIELDS = "items(snippet(title))"
DEFAULT_NAME = "YouTube playlist"

log = logging.getLogger(__name__)


class _DropApiUrls(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return _API_HOST not in record.getMessage()
        except Exception:
            return False


for _name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_name)
    if _lg.level == logging.NOTSET or _lg.level < logging.WARNING:
        _lg.setLevel(logging.WARNING)
    if not any(isinstance(f, _DropApiUrls) for f in _lg.filters):
        _lg.addFilter(_DropApiUrls())


# --- error mapping ---------------------------------------------------------------

# API_KEY_SERVICE_BLOCKED: the key's API restrictions leave out this API.
_KEY_REFUSED = {"keyInvalid", "keyExpired", "accessNotConfigured",
                "API_KEY_INVALID", "API_KEY_EXPIRED", "SERVICE_DISABLED",
                "API_KEY_SERVICE_BLOCKED"}
# The key's application restriction (referrer, IP, app) blocks this server.
_KEY_RESTRICTED = {"ipRefererBlocked", "API_KEY_HTTP_REFERRER_BLOCKED",
                   "API_KEY_IP_ADDRESS_BLOCKED", "API_KEY_ANDROID_APP_BLOCKED",
                   "API_KEY_IOS_APP_BLOCKED"}
_QUOTA = {"quotaExceeded", "dailyLimitExceeded"}
_THROTTLED = {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
_NOT_FOUND = {"playlistNotFound", "playlistItemsNotAccessible", "playlistForbidden"}


def _reasons(body) -> list[str]:
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return []
    out = []
    for key in ("errors", "details"):
        for item in err.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                out.append(item["reason"])
    return out


def map_error(status: int, body) -> str:
    """A failure category from the API's reasons, ``errors`` before
    ``details``, then from the HTTP status. ``key_restricted`` means the
    key's application restriction blocks this server."""
    for reason in _reasons(body):
        if reason in _KEY_REFUSED:
            return "key_refused"
        if reason in _KEY_RESTRICTED:
            return "key_restricted"
        if reason in _QUOTA:
            return "quota"
        if reason in _THROTTLED:
            return "unreachable"
        if reason in _NOT_FOUND:
            return "not_found"
    if status == 404:
        return "not_found"
    if status in (401, 403):
        return "key_refused"
    return "unreachable"


# --- transport ---------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _shared_client() -> httpx.AsyncClient:
    """One pooled client per event loop (a process singleton under uvicorn)."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False)
        _client_loop = loop
    return _client


async def _get(path: str, params: dict, key: str) -> dict:
    params = dict(params)
    headers = {}
    if KEY_IN_HEADER:
        headers["x-goog-api-key"] = key
    else:
        params["key"] = key
    try:
        r = await _shared_client().get(API_BASE + path, params=params, headers=headers)
    except (httpx.HTTPError, ValueError):
        # ValueError: httpx could not encode the request (a non-ASCII key).
        raise YouTubeReadError("unreachable") from None
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200:
        raise YouTubeReadError(map_error(r.status_code, body))
    if not isinstance(body, dict):
        raise YouTubeReadError("unreachable")
    return body


# --- reading one playlist ------------------------------------------------------------


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:MAX_STRING] if value else None


def _entry(item) -> PlaylistEntry:
    snippet = item.get("snippet") if isinstance(item, dict) else None
    snippet = snippet if isinstance(snippet, dict) else {}
    v = parse_video(_text(snippet.get("title")), _text(snippet.get("videoOwnerChannelTitle")))
    artists = [a[:MAX_STRING] for a in v.artists]
    return PlaylistEntry(
        title=_text(v.title),
        artist=_text(v.artist),
        artists=artists,
        primary_artist=artists[0] if artists else None,
        unavailable=v.unavailable,
    )


async def _read(playlist_id: str, key: str) -> ParsedPlaylist:
    found = await _get("/playlists", {"part": "snippet", "id": playlist_id,
                                      "fields": _TITLE_FIELDS}, key)
    items = found.get("items") or []
    if not items or not isinstance(items[0], dict):
        raise YouTubeReadError("not_found")
    name = _text((items[0].get("snippet") or {}).get("title")) or DEFAULT_NAME

    entries: list[PlaylistEntry] = []
    seen_positions: set[int] = set()
    truncated = False
    token = None
    while True:
        params = {"part": "snippet", "playlistId": playlist_id,
                  "maxResults": PAGE_SIZE, "fields": _ITEM_FIELDS}
        if token:
            params["pageToken"] = token
        page = await _get("/playlistItems", params, key)
        added = 0
        for item in page.get("items") or []:
            position = ((item.get("snippet") or {}) if isinstance(item, dict) else {}).get("position")
            if isinstance(position, int):
                if position in seen_positions:
                    continue
                seen_positions.add(position)
            if len(entries) >= MAX_ENTRIES:
                truncated = True
                break
            entries.append(_entry(item))
            added += 1
        token = page.get("nextPageToken")
        # Curated YouTube Music lists keep issuing a next-page token while
        # re-sending the same positions; a page that adds nothing ends the read.
        if truncated or not token or added == 0:
            break
        if len(entries) >= MAX_ENTRIES:
            truncated = True
            break
    if not entries:
        raise YouTubeReadError("empty")
    playlist = _finish(name, entries, truncated)
    playlist.source = "youtube"
    playlist.source_id = playlist_id
    return playlist


async def _read_with_deadline(playlist_id: str, key: str) -> ParsedPlaylist:
    try:
        async with asyncio.timeout(READ_DEADLINE):
            return await _read(playlist_id, key)
    except TimeoutError:
        raise YouTubeReadError("unreachable") from None
    except YouTubeReadError as exc:
        if exc.category == "key_restricted":
            # Guests are told only that the key was refused; the host learns
            # about the restriction when saving the key.
            exc = YouTubeReadError("key_refused")
        log.warning("YouTube playlist read failed: %s (playlist %s)", exc.category, playlist_id)
        raise exc from None


_inflight: dict[str, asyncio.Task] = {}


def _settled(playlist_id: str, task: asyncio.Task) -> None:
    if _inflight.get(playlist_id) is task:
        del _inflight[playlist_id]
    if not task.cancelled():
        task.exception()  # retrieved here so an abandoned failure is not reported


async def read_playlist(playlist_id: str, key: str) -> ParsedPlaylist:
    """Read one playlist. A second caller for the same identifier while a
    read is running awaits that read instead of starting another. Raises
    :class:`YouTubeReadError` on every failure."""
    task = _inflight.get(playlist_id)
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(_read_with_deadline(playlist_id, key))
        _inflight[playlist_id] = task
        task.add_done_callback(lambda t, pid=playlist_id: _settled(pid, t))
    return await asyncio.shield(task)


async def validate_key(key: str) -> str | None:
    """One call that needs a working key and reads no playlist. Returns None
    when the key works, otherwise ``key_refused``, ``key_restricted``,
    ``quota`` or ``unreachable``."""
    try:
        async with asyncio.timeout(READ_DEADLINE):
            await _get("/i18nRegions", {"part": "snippet"}, key)
    except TimeoutError:
        return "unreachable"
    except YouTubeReadError as exc:
        log.warning("YouTube key check failed: %s", exc.category)
        return "unreachable" if exc.category == "not_found" else exc.category
    return None
