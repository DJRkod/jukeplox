"""Playlist tab routes: upload a Spotify export file, match its entries.

Two public routes with the same no-auth posture as the other guest browse
endpoints:

* ``POST /api/playlist/import`` takes one multipart file, refuses it above
  the size cap before parsing, parses it in a worker thread, and returns the
  playlists it holds (a data download can hold many) so the browser can
  store the raw entries on the device and let the guest choose.
* ``POST /api/playlist/match`` takes stored entries and returns one
  classified row per entry, in order. The browser calls it every time the
  tab opens or a playlist is selected, so availability reflects the library
  as it is now, not as it was when the file was loaded.

The server keeps no playlist state and makes no outbound request on behalf
of this tab; a pasted link is recognised in the browser only, to explain how
to export.
"""

from __future__ import annotations

import asyncio
import pathlib

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator

from app import database, state
from app.playlist.match import match_entries
from app.playlist.parse import (
    DEFAULT_CSV_NAME, MAX_ARTISTS, MAX_BYTES, MAX_ENTRIES, MAX_STRING, TOO_LARGE_MESSAGE,
    PlaylistParseError, parse_export,
)

router = APIRouter(tags=["playlist"])


def _error(status: int, category: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"category": category, "message": message})


@router.post("/api/playlist/import")
async def import_playlist(file: UploadFile = File(...)):
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise _error(413, "too_large", TOO_LARGE_MESSAGE)
    try:
        playlists = await asyncio.to_thread(parse_export, data)
    except PlaylistParseError as e:
        raise _error(400, e.category, e.message)

    stem = pathlib.Path(file.filename or "").stem.strip()[:MAX_STRING]
    out = []
    for p in playlists:
        name = p.name
        if name == DEFAULT_CSV_NAME and stem:
            name = stem
        out.append({"name": name, "truncated": p.truncated,
                    "entries": [e.to_dict() for e in p.entries]})
    return {"playlists": out, "truncated": any(p.truncated for p in playlists)}


class MatchEntry(BaseModel):
    title: str | None = Field(default=None, max_length=MAX_STRING)
    artist: str | None = Field(default=None, max_length=MAX_STRING)
    artists: list[str] = Field(default_factory=list)
    primary_artist: str | None = Field(default=None, max_length=MAX_STRING)
    album: str | None = Field(default=None, max_length=MAX_STRING)
    duration_ms: int | None = Field(default=None, ge=0)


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
