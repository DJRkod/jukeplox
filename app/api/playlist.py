"""Playlist tab routes: load a playlist from an export file or a YouTube link,
match its entries.

Three public routes with the same no-auth posture as the other guest browse
endpoints:

* ``POST /api/playlist/import`` takes one multipart file, refuses it above
  the size cap before parsing, parses it in a worker thread, and returns the
  playlists it holds (a data download can hold many) so the browser can
  store the raw entries on the device and let the guest choose.
* ``POST /api/playlist/youtube`` takes pasted text holding a YouTube or
  YouTube Music playlist link and returns that playlist in the import
  route's shape, marked with its source and identifier. It refuses personal
  lists and non-playlist text before anything else, and refuses outright
  when the host has stored no key.
* ``POST /api/playlist/match`` takes stored entries and returns one
  classified row per entry, in order. The browser calls it every time the
  tab opens or a playlist is selected, so availability reflects the library
  as it is now, not as it was when the playlist was loaded.

While the host has hidden the Playlist tab, the upload and link routes refuse
a guest with a 403 ``playlist_hidden``. An admin session passes, because the
host's own tab uses these routes. Matching stays open: it costs no quota.

The server keeps no playlist state. This module makes no outbound request
itself: the one outside read, a YouTube playlist through the official Data
API with the host's key, is delegated to ``app.youtube``. A Spotify link is
recognised in the browser only, to explain how to export.
"""

from __future__ import annotations

import asyncio
import pathlib
import time

from fastapi import APIRouter, HTTPException, Request
from starlette.datastructures import UploadFile
from pydantic import BaseModel, Field, field_validator

from app import database, state
from app.api.guest import _playlist_hidden_from, _viewer_is_admin
from app.playlist.match import match_entries
from app.playlist.parse import (
    DEFAULT_CSV_NAME, MAX_ARTISTS, MAX_BYTES, MAX_ENTRIES, MAX_STRING, TOO_LARGE_MESSAGE,
    PlaylistParseError, parse_export, prettify_name,
)
from app.youtube.client import read_playlist
from app.youtube.links import YouTubeReadError, extract_playlist_id

router = APIRouter(tags=["playlist"])


def _error(status: int, category: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"category": category, "message": message})


HIDDEN_MESSAGE = "The host has turned off the Playlist tab."


async def _refuse_if_hidden(request: Request) -> None:
    if await _playlist_hidden_from(request):
        raise _error(403, "playlist_hidden", HIDDEN_MESSAGE)


# Multipart framing around the file: boundaries and part headers.
_UPLOAD_OVERHEAD = 64 * 1024


@router.post("/api/playlist/import")
async def import_playlist(request: Request):
    # Everything here runs before any of the body is read: the framework would
    # otherwise spool an upload of any size to disk before the size check, and
    # a hidden tab would still receive it. The server enforces Content-Length,
    # so a declared size within the cap bounds what arrives.
    await _refuse_if_hidden(request)
    declared = request.headers.get("content-length")
    if declared is None:
        raise _error(411, "too_large", TOO_LARGE_MESSAGE)
    if not declared.isdigit() or int(declared) > MAX_BYTES + _UPLOAD_OVERHEAD:
        raise _error(413, "too_large", TOO_LARGE_MESSAGE)
    form = await request.form(max_files=1, max_fields=1)
    file = form.get("file")
    if not isinstance(file, UploadFile):
        raise HTTPException(status_code=422, detail="Upload one file in the 'file' field")
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise _error(413, "too_large", TOO_LARGE_MESSAGE)
    try:
        playlists = await asyncio.to_thread(parse_export, data)
    except PlaylistParseError as e:
        raise _error(400, e.category, e.message)

    stem = prettify_name(pathlib.Path(file.filename or "").stem.strip())[:MAX_STRING]
    out = []
    for p in playlists:
        name = p.name
        if name == DEFAULT_CSV_NAME and stem:
            name = stem
        out.append({"name": name, "truncated": p.truncated,
                    "entries": [e.to_dict() for e in p.entries]})
    return {"playlists": out, "truncated": any(p.truncated for p in playlists)}


# Pasted text can carry a share-sheet sentence around the link.
MAX_LINK_TEXT = 2048

# Status per YouTube failure: the guest's own input, a playlist that is not
# there, a host that has not enabled links, or YouTube failing the server.
_YOUTUBE_STATUS = {
    "not_playlist": 400, "personal_list": 400, "empty": 400,
    "not_found": 404, "no_key": 403,
    "key_refused": 502, "quota": 502, "unreachable": 502,
}


# Each link read spends the host's daily YouTube quota (one call, plus one per
# page of a long playlist), so a guest gets a few reads a minute. The host's
# own page is not limited. In-process and reset on restart, like the radio
# station browse limiter.
_YOUTUBE_RATE_MAX = 5
_YOUTUBE_RATE_WINDOW_S = 60.0
_youtube_hits: dict[str, list[float]] = {}
RATE_LIMITED_MESSAGE = "Too many playlist links at once. Wait a minute and try again."


def _check_youtube_rate_limit(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _YOUTUBE_RATE_WINDOW_S
    hits = [t for t in _youtube_hits.get(ip, ()) if t > cutoff]
    if len(hits) >= _YOUTUBE_RATE_MAX:
        _youtube_hits[ip] = hits
        raise _error(429, "rate_limited", RATE_LIMITED_MESSAGE)
    hits.append(now)
    _youtube_hits[ip] = hits
    for k in [k for k, v in _youtube_hits.items() if k != ip and not any(t > cutoff for t in v)]:
        del _youtube_hits[k]


def _reset_youtube_rate_limit() -> None:
    """Test hook: clear the per-IP link-read buckets."""
    _youtube_hits.clear()


class YouTubeLinkRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=MAX_LINK_TEXT)


@router.post("/api/playlist/youtube")
async def youtube_playlist(body: YouTubeLinkRequest, request: Request):
    await _refuse_if_hidden(request)
    if not await _viewer_is_admin(request):
        _check_youtube_rate_limit(request.client.host if request.client else "unknown")
    try:
        playlist_id = extract_playlist_id(body.url)
        key = await database.get_youtube_api_key()
        if not key:
            raise YouTubeReadError("no_key")
        p = await read_playlist(playlist_id, key)
    except YouTubeReadError as e:
        category = e.category if e.category in _YOUTUBE_STATUS else "unreachable"
        raise _error(_YOUTUBE_STATUS[category], category, e.message)
    return {"playlists": [p.to_dict()], "truncated": p.truncated}


class MatchEntry(BaseModel):
    title: str | None = Field(default=None, max_length=MAX_STRING)
    artist: str | None = Field(default=None, max_length=MAX_STRING)
    artists: list[str] = Field(default_factory=list)
    primary_artist: str | None = Field(default=None, max_length=MAX_STRING)
    album: str | None = Field(default=None, max_length=MAX_STRING)
    duration_ms: int | None = Field(default=None, ge=0)
    # Marked by the server when the playlist was read (a full-album upload, a
    # removed video): shown unavailable without matching.
    unavailable: bool = False

    # Entries stored on a device before the cap existed, or built by hand,
    # must keep matching: truncate rather than reject.
    @field_validator("artists", mode="before")
    @classmethod
    def _cap_artists(cls, v):
        if isinstance(v, list):
            return [str(a)[:MAX_STRING] for a in v[:MAX_ARTISTS]]
        return v


class MatchRequest(BaseModel):
    entries: list[MatchEntry] = Field(..., min_length=1, max_length=MAX_ENTRIES)


@router.post("/api/playlist/match")
async def match_playlist(body: MatchRequest):
    rows = await match_entries([e.model_dump() for e in body.entries])
    # The client caches matched rows per playlist against this key (null
    # before the first scan); a rescan or a pattern-rule save moves it.
    return {"rows": rows, "catalog_version": await state.catalog_version()}
