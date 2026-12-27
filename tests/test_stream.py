"""Tests for app.api.stream — Ogg detection and transcoding routing."""

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace

import httpx
import pytest


@pytest.mark.parametrize("content_type,expected", [
    ("audio/ogg", True),
    ("audio/ogg; codecs=vorbis", True),
    ("Audio/OGG", True),
    ("audio/flac", False),
    ("audio/mpeg", False),
    ("audio/mp4", False),
    ("audio/x-flac", False),
    ("application/octet-stream", False),
    ("", False),
])
def test_needs_transcode(content_type: str, expected: bool):
    """Only Ogg-family containers should be flagged for transcoding.

    pyatv's miniaudio backend cannot decode Ogg Vorbis/Opus, so /api/stream
    must transcode it.  Everything else (FLAC, MP3, AAC, etc.) miniaudio
    handles natively or those formats reach downstream players in their
    native form.
    """
    from app.api.stream import _needs_transcode
    assert _needs_transcode(content_type) is expected


@pytest.mark.parametrize("content_type,url,expected", [
    # The bug: Plex does not reliably label Ogg parts as audio/ogg. When it
    # serves an .ogg as octet-stream / application-ogg / video-ogg, the
    # content-type signal misses it and raw Ogg reaches a Cast receiver that
    # rejects it (idle_reason=ERROR). The part's file EXTENSION is the reliable
    # signal and must trigger transcode regardless of content-type.
    ("application/octet-stream", "http://plex/library/parts/67202/1/file.ogg?X-Plex-Token=t", True),
    ("application/ogg", "http://plex/library/parts/1/2/file.oga", True),
    ("video/ogg", "http://plex/library/parts/1/2/file.ogg", True),
    ("audio/ogg", "http://plex/library/parts/1/2/file.opus?x=1", True),
    # Content-type signal still works when the URL is unknown/empty.
    ("audio/ogg", "", True),
    ("application/octet-stream", "", False),
    # Cast/DLNA-native formats stay passthrough even with the URL present.
    ("audio/flac", "http://plex/library/parts/1/2/file.flac", False),
    ("application/octet-stream", "http://plex/library/parts/1/2/file.mp3", False),
    ("audio/mpeg", "http://plex/library/parts/1/2/file.mp3", False),
])
def test_needs_transcode_extension_aware(content_type: str, url: str, expected: bool):
    """Transcode detection must consider the part's file extension, not just
    the upstream content-type — Plex mislabels Ogg parts and the content-type
    alone lets raw Ogg through to Cast/DLNA."""
    from app.api.stream import _needs_transcode
    assert _needs_transcode(content_type, url) is expected


@pytest.mark.parametrize("part_path,expected", [
    ("/library/parts/1/2/file.ogg", True),
    ("/library/parts/1/2/file.oga", True),
    ("/library/parts/1/2/file.opus", True),
    ("/library/parts/1/2/file.OGG", True),
    ("/library/parts/1/2/file.ogg?X-Plex-Token=t", True),
    ("/library/parts/1/2/file.flac", False),
    ("/library/parts/1/2/file.mp3", False),
    ("", False),
])
def test_transcodes_to_flac(part_path: str, expected: bool):
    """transcodes_to_flac is the single source of truth for "will /api/stream
    turn this source into FLAC?" — the Cast/DLNA backends consult it to advertise
    the served content-type instead of the source one."""
    from app.api.stream import transcodes_to_flac
    assert transcodes_to_flac(part_path) is expected


def test_transcodes_to_flac_matches_needs_transcode_extension_arm():
    """The device-facing predicate must agree with the proxy's own extension
    arm — they are the same OGG rule and must never drift (the 2026-06-17 Cast
    bug was the two content-type decisions diverging)."""
    from app.api.stream import transcodes_to_flac, _needs_transcode
    for ext in (".ogg", ".oga", ".opus", ".flac", ".mp3"):
        part = f"/library/parts/1/2/file{ext}"
        # _needs_transcode keys the extension arm off the same path (no content
        # -type hint), so the two must return the same answer.
        assert transcodes_to_flac(part) is _needs_transcode("", part)


@pytest.mark.parametrize("stream_url,part_path,native,expected", [
    # Proxied OGG → /api/stream serves FLAC, so advertise audio/flac, NOT the
    # source audio/ogg (the 2026-06-17 Chromecast "~1s then stops" bug).
    ("http://192.168.1.50/api/stream?key=k%2Ffile.ogg", "/library/parts/1/2/file.ogg", "audio/ogg", "audio/flac"),
    # Proxied non-OGG → no transcode, native passes through unchanged.
    ("http://192.168.1.50/api/stream?key=k%2Ffile.flac", "/library/parts/1/2/file.flac", "audio/flac", "audio/flac"),
    ("http://192.168.1.50/api/stream?key=k%2Ffile.mp3", "/library/parts/1/2/file.mp3", "audio/mpeg", "audio/mpeg"),
    # Direct Plex URL (no proxy) → /api/stream isn't in the path, nothing is
    # transcoded, keep the native source type even for OGG.
    ("http://plex.local/library/parts/1/2/file.ogg?X-Plex-Token=t", "/library/parts/1/2/file.ogg", "audio/ogg", "audio/ogg"),
    # Code-review #11: proxied OGG that Plex serves WITHOUT an ogg extension but
    # WITH an audio/ogg native type → /api/stream still transcodes (content-type
    # arm of _needs_transcode), so advertise audio/flac, not audio/ogg.
    ("http://192.168.1.50/api/stream?key=k%2Ffile.bin", "/library/parts/1/2/file.bin", "audio/ogg", "audio/flac"),
])
def test_device_stream_content_type(stream_url: str, part_path: str, native: str, expected: str):
    """The content-type a Cast/DLNA renderer is told must equal what /api/stream
    actually serves: audio/flac for a proxied OGG source, native otherwise."""
    from app.api.stream import device_stream_content_type
    assert device_stream_content_type(stream_url, part_path, native) == expected


# ── transcoded-stream delivery (2026-06-17 Chromecast bug) ───────────────────
# The proxy used to pipe ffmpeg's stdout (`-f flac pipe:1`), which produces a
# FLAC with no STREAMINFO duration and no seektable, served chunked with no
# Content-Length and Accept-Ranges:none. A constrained Cast receiver (JBL
# Charge 5) ranges/seeks the resource, can't, and drops the session ~1s in.
# The fix transcodes to a SEEKABLE temp file and serves it range-aware.


class _FakeResp:
    """Minimal stand-in for an httpx streaming response: an async byte source
    plus an awaitable aclose(), enough for the transcode/serve helpers."""

    def __init__(self, data: bytes = b""):
        self._data = data
        self.closed = False

    async def aiter_bytes(self, chunk_size: int = 65536):
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i:i + chunk_size]

    async def aclose(self):
        self.closed = True


class _FakeClient:
    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True


async def test_serve_transcoded_flac_returns_range_capable_file_response(tmp_path, monkeypatch):
    """The transcoded stream is served as a seekable, length-known FileResponse
    (Content-Length + Accept-Ranges + 206), NOT a chunked StreamingResponse with
    Accept-Ranges:none — otherwise a JBL Charge 5 ranges it and fails (2026-06-17)."""
    from app.api import stream as s
    from fastapi.responses import FileResponse

    flac = tmp_path / "out.flac"
    flac.write_bytes(b"fLaC" + b"\0" * 4096)

    async def _fake_get_or_transcode(key, plex_url, headers=None, on_status=None):
        return str(flac)

    monkeypatch.setattr(s, "_get_or_transcode", _fake_get_or_transcode)

    resp = await s._serve_transcoded_flac("k", "http://plex/x.ogg")
    assert isinstance(resp, FileResponse)
    assert resp.media_type == "audio/flac"


async def test_transcode_failure_logs_key_and_exception_class_never_the_token(monkeypatch, caplog):
    """2026-11-22 review: the transcode-failed warning used to print the Plex
    URL (X-Plex-Token embedded) and the exception text (which httpx fills with
    the URL too). It must log the stream key and the exception CLASS only --
    the class-only rule of app/plex/health.py and app/sources/registry.py."""
    from app.api import stream as s
    from fastapi import HTTPException

    url = "http://plex.test:32400/library/parts/1/f.ogg?X-Plex-Token=SECRET-TOKEN-123"

    async def _boom(key, plex_url, headers=None, on_status=None):
        raise RuntimeError(f"upstream failed for {plex_url}")

    monkeypatch.setattr(s, "_get_or_transcode", _boom)
    caplog.set_level(logging.DEBUG, logger="app.api.stream")
    with pytest.raises(HTTPException) as ei:
        await s._serve_transcoded_flac("k1", url)
    assert ei.value.status_code == 502
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "X-Plex-Token" not in text and "SECRET-TOKEN-123" not in text, text
    assert "plex.test" not in text, text
    assert "k1" in text and "RuntimeError" in text


async def test_httpx_request_log_never_carries_the_upstream_token(caplog):
    """httpx logs every request at INFO as ``HTTP Request: GET <full URL>``,
    and the app logs at INFO. The stream proxy's upstream URLs carry
    X-Plex-Token in the query string (the Subsonic source sends its apiKey or
    token and salt the same way), so an INFO-level httpx logger writes the
    token into the container log: rig soak logs from builds before PR #107
    held it on every proxied part fetch. app/main.py raises the httpx and
    httpcore loggers to WARNING at startup; this checks that the running app
    keeps them there, whichever feature modules it imports."""
    import app.main  # noqa: F401  (the app's real startup imports)

    caplog.set_level(logging.INFO)
    transport = httpx.MockTransport(lambda request: httpx.Response(206, content=b"x"))
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get(
            "http://192.0.2.10:32400/library/parts/1/2/file.flac",
            params={"X-Plex-Token": "SECRET-TOKEN-456"},
        )
    assert "SECRET-TOKEN-456" not in caplog.text, (
        "httpx logged a request URL with its token; keep the httpx and "
        "httpcore loggers at WARNING in app/main.py"
    )


async def test_get_or_transcode_caches_one_transcode_per_key(tmp_path, monkeypatch):
    """A burst of Cast probe/Range requests for the same track must transcode
    exactly once and reuse the cached file — the 2026-06-17 fix for the Cast
    416-spam / repeated full-re-transcode storm and the gap before advancing."""
    from app.api import stream as s

    s._TRANSCODE_CACHE.clear()
    calls = {"n": 0}

    async def _fake_fetch(plex_url, headers=None, on_status=None):
        calls["n"] += 1
        p = tmp_path / f"f{calls['n']}.flac"
        p.write_bytes(b"fLaC")
        return str(p)

    monkeypatch.setattr(s, "_fetch_and_transcode", _fake_fetch)
    try:
        p1 = await s._get_or_transcode("KEY", "http://plex/x.ogg")
        p2 = await s._get_or_transcode("KEY", "http://plex/x.ogg")
        p3 = await s._get_or_transcode("KEY", "http://plex/x.ogg")
        assert calls["n"] == 1        # transcoded exactly once
        assert p1 == p2 == p3         # same cached file reused for every request
    finally:
        s._TRANSCODE_CACHE.clear()


async def test_get_or_transcode_coalesces_same_key_parallelizes_distinct(tmp_path, monkeypatch):
    """Code-review #2: concurrent requests for the SAME key transcode once
    (coalesced); requests for DIFFERENT keys transcode CONCURRENTLY — the lock no
    longer serializes unrelated tracks behind one slow transcode."""
    import asyncio as aio
    from app.api import stream as s

    s._TRANSCODE_CACHE.clear()
    s._transcode_inflight.clear()
    release = aio.Event()
    inflight = {"n": 0, "peak": 0}
    calls = {"n": 0}

    async def _fake_fetch(plex_url, headers=None, on_status=None):
        calls["n"] += 1
        inflight["n"] += 1
        inflight["peak"] = max(inflight["peak"], inflight["n"])
        await release.wait()
        inflight["n"] -= 1
        p = tmp_path / f"{calls['n']}.flac"
        p.write_bytes(b"fLaC")
        return str(p)

    monkeypatch.setattr(s, "_fetch_and_transcode", _fake_fetch)
    try:
        a = aio.ensure_future(s._get_or_transcode("K", "u"))
        b = aio.ensure_future(s._get_or_transcode("K", "u"))   # same key → coalesces with a
        await aio.sleep(0.02)
        c = aio.ensure_future(s._get_or_transcode("K2", "u2"))  # different key → parallel
        await aio.sleep(0.02)
        assert inflight["peak"] >= 2     # K and K2 transcoding at the same time
        release.set()
        ra, rb, rc = await aio.gather(a, b, c)
        assert ra == rb                  # same-key callers got the one shared file
        assert calls["n"] == 2           # K once + K2 once (not 3) — a/b coalesced
    finally:
        release.set()
        s._TRANSCODE_CACHE.clear()
        s._transcode_inflight.clear()


async def test_get_or_transcode_evicts_and_unlinks_lru(tmp_path, monkeypatch):
    """The LRU evicts and unlinks old transcodes so temp files don't pile up."""
    from app.api import stream as s

    s._TRANSCODE_CACHE.clear()
    monkeypatch.setattr(s, "_TRANSCODE_CACHE_MAX", 2)
    seq = {"n": 0}

    async def _fake_fetch(plex_url, headers=None, on_status=None):
        p = tmp_path / f"{seq['n']}.flac"
        seq["n"] += 1
        p.write_bytes(b"fLaC")
        return str(p)

    monkeypatch.setattr(s, "_fetch_and_transcode", _fake_fetch)
    try:
        a = await s._get_or_transcode("A", "u")
        b = await s._get_or_transcode("B", "u")
        await s._get_or_transcode("C", "u")  # over capacity → evicts A (LRU)
        assert not os.path.exists(a)          # A's temp file was unlinked
        assert os.path.exists(b)
    finally:
        for p in list(s._TRANSCODE_CACHE.values()):
            if os.path.exists(p):
                os.unlink(p)
        s._TRANSCODE_CACHE.clear()


# ── LRU sizing guard: never evict the currently-playing track (plan U6) ──────

def _stream_fake_fetch(tmp_path):
    seq = {"n": 0}

    async def _fake_fetch(plex_url, headers=None, on_status=None):
        p = tmp_path / f"{seq['n']}.flac"
        seq["n"] += 1
        p.write_bytes(b"fLaC")
        return str(p)

    return _fake_fetch


def _stream_fake_current(*keys):
    """A queue-engine stand-in whose current track holds the given stream keys
    (first = primary stream_key, all = holder snapshot)."""
    from types import SimpleNamespace
    track = SimpleNamespace(stream_key=keys[0],
                            holds=[{"key": k} for k in keys])
    return SimpleNamespace(
        state=SimpleNamespace(current=SimpleNamespace(track=track)))


async def test_evict_skips_currently_playing_tracks_keys(tmp_path, monkeypatch):
    """U6 sizing guard: warming the effective next must never evict the
    CURRENTLY-PLAYING track's artifact — eviction skips its holder keys and
    takes the next-oldest unpinned entry instead."""
    from app.api import stream as s

    s._TRANSCODE_CACHE.clear()
    monkeypatch.setattr(s, "_TRANSCODE_CACHE_MAX", 2)
    monkeypatch.setattr(s, "_fetch_and_transcode", _stream_fake_fetch(tmp_path))
    monkeypatch.setattr(s.state, "queue_engine", _stream_fake_current("CUR"))
    try:
        cur = await s._get_or_transcode("CUR", "u")   # the playing track (LRU-oldest)
        b = await s._get_or_transcode("B", "u")
        await s._get_or_transcode("NEXT", "u")        # the next-track warm, over capacity
        assert "CUR" in s._TRANSCODE_CACHE            # pinned — survived the warm
        assert os.path.exists(cur)
        assert "B" not in s._TRANSCODE_CACHE          # the unpinned LRU went instead
        assert not os.path.exists(b)
        assert "NEXT" in s._TRANSCODE_CACHE
    finally:
        for p in list(s._TRANSCODE_CACHE.values()):
            if os.path.exists(p):
                os.unlink(p)
        s._TRANSCODE_CACHE.clear()


async def test_evict_all_pinned_accepts_bounded_overshoot(tmp_path, monkeypatch):
    """Every cached entry belongs to the current track (multi-holder) → no
    eviction at all: a bounded overshoot beats unlinking an artifact the
    device is actively range-reading."""
    from app.api import stream as s

    s._TRANSCODE_CACHE.clear()
    monkeypatch.setattr(s, "_TRANSCODE_CACHE_MAX", 1)
    monkeypatch.setattr(s, "_fetch_and_transcode", _stream_fake_fetch(tmp_path))
    monkeypatch.setattr(s.state, "queue_engine",
                        _stream_fake_current("CUR", "CUR2"))
    try:
        a = await s._get_or_transcode("CUR", "u")
        b = await s._get_or_transcode("CUR2", "u")   # over capacity, both pinned
        assert set(s._TRANSCODE_CACHE) == {"CUR", "CUR2"}
        assert os.path.exists(a) and os.path.exists(b)
    finally:
        for p in list(s._TRANSCODE_CACHE.values()):
            if os.path.exists(p):
                os.unlink(p)
        s._TRANSCODE_CACHE.clear()


def _ffmpeg_tools_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_transcode_to_flac_file_is_seekable_and_16bit(tmp_path):
    """The transcode must write a SEEKABLE file so ffmpeg backfills STREAMINFO
    (finite duration + seektable) — a pipe leaves duration unknown and the FLAC
    unrangeable. Output must be 16-bit (Vorbis floats would otherwise become
    experimental 24-bit FLAC). This is the hardware-independent proof of the
    2026-06-17 Chromecast root cause."""
    from app.api import stream as s

    ogg = tmp_path / "src.ogg"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=2", "-c:a", "libvorbis", str(ogg)],
        check=True,
    )

    out_path = await s._transcode_to_flac_file(_FakeResp(ogg.read_bytes()))
    try:
        duration = subprocess.check_output(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", out_path],
        ).decode().strip()
        # The pipe path produced "N/A" here; a seekable file yields a real value.
        assert duration not in ("", "N/A")
        assert abs(float(duration) - 2.0) < 0.5

        sample_fmt = subprocess.check_output(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-show_entries", "stream=sample_fmt",
             "-of", "default=noprint_wrappers=1:nokey=1", out_path],
        ).decode().strip()
        assert sample_fmt == "s16"
    finally:
        os.unlink(out_path)


async def test_add_flac_seektable_never_raises(tmp_path):
    """metaflac is best-effort — it must never raise into the request path,
    whether metaflac is absent (host) or the file is unusable (rc!=0)."""
    from app.api import stream as s

    flac = tmp_path / "x.flac"
    flac.write_bytes(b"fLaC" + b"\0" * 64)  # not a real FLAC; metaflac would error
    await s._add_flac_seektable(str(flac))  # no exception regardless of outcome


def _flac_block_types(path: str) -> list[str]:
    names = {0: "STREAMINFO", 1: "PADDING", 2: "APPLICATION", 3: "SEEKTABLE",
             4: "VORBIS_COMMENT", 5: "CUESHEET", 6: "PICTURE"}
    data = open(path, "rb").read()
    assert data[:4] == b"fLaC"
    i, out = 4, []
    while True:
        head = data[i]
        size = int.from_bytes(data[i + 1:i + 4], "big")
        out.append(names.get(head & 0x7f, f"?{head & 0x7f}"))
        i += 4 + size
        if head >> 7:  # last-metadata-block flag
            break
    return out


def _flac_tools_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("metaflac"))


@pytest.mark.skipif(not _flac_tools_available(), reason="ffmpeg/metaflac not installed")
async def test_transcode_adds_seektable(tmp_path):
    """End-to-end: the transcode + metaflac step yields a FLAC WITH a SEEKTABLE,
    so a constrained Cast receiver seeks accurately instead of blind-estimating
    and ERRORing at end-of-track after a seek (2026-06-17)."""
    from app.api import stream as s

    ogg = tmp_path / "src.ogg"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=30", "-c:a", "libvorbis", str(ogg)],
        check=True,
    )
    out_path = await s._transcode_to_flac_file(_FakeResp(ogg.read_bytes()))
    try:
        blocks = _flac_block_types(out_path)
        assert "SEEKTABLE" in blocks, blocks
    finally:
        os.unlink(out_path)


# ── U4: source-aware proxy resolution (resolve_stream branching) ──────────────


def test_proxy_serves_local_path_target(tmp_path):
    """A local-file source resolves to a StreamTarget(path=...); the proxy serves
    it via FileResponse (range-aware from disk) rather than the httpx URL path."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    from app.main import app
    from app.sources.base import StreamTarget

    f = tmp_path / "song.flac"
    f.write_bytes(b"fLaC-local-bytes")
    reg = MagicMock()
    reg.resolve_stream = MagicMock(return_value=StreamTarget(path=str(f)))

    with patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=reg)):
        r = TestClient(app).get("/api/stream", params={"key": "local:song"})
    assert r.status_code == 200
    assert r.content == b"fLaC-local-bytes"


def test_proxy_no_source_returns_source_neutral_503():
    """With no source configured the proxy 503s with source-neutral text — no
    'Plex' leaks to a Jellyfin/local-only operator (R14)."""
    from unittest.mock import AsyncMock, patch
    from fastapi.testclient import TestClient
    from app.main import app

    with patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=None)):
        r = TestClient(app).get("/api/stream", params={"key": "x"})
    assert r.status_code == 503
    assert "Plex" not in r.text
    assert r.json()["detail"] == "No media source configured"


def test_proxy_rejects_unauthorized_key():
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.main import app

    with patch("app.state.is_authorized_stream_key", return_value=False):
        r = TestClient(app).get("/api/stream", params={"key": "nope"})
    assert r.status_code == 403


def test_proxy_rejects_uncontained_local_key_with_404():
    """U12: a local key that fails realpath containment resolves to an empty
    StreamTarget (no path, no url). The proxy rejects it (404) rather than falling
    through to an empty-URL upstream fetch (which would 502 misleadingly)."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    from app.main import app
    from app.sources.base import StreamTarget

    reg = MagicMock()
    reg.resolve_stream = MagicMock(return_value=StreamTarget())  # neither path nor url

    with patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=reg)):
        r = TestClient(app).get("/api/stream", params={"key": "loc:../escape"})
    assert r.status_code == 404


# ── passthrough resume on upstream mid-body truncation (2026-08-09 ce-debug) ──
# A constrained Cast/DLNA receiver buffers ahead, stops reading, then re-requests
# every ~90s; with read=None we stop draining Plex, Plex idle-closes the socket,
# and the next read raises RemoteProtocolError mid-body. The client then gets a
# body short of Content-Length, the receiver reports idle_reason=ERROR, and the
# per-track EOS matrix SKIPS the track. The proxy must transparently resume the
# upstream from the last delivered byte so the client always gets a complete body.


class _ByteResp:
    """httpx streaming-response stand-in: yields the given chunks, optionally
    raising RemoteProtocolError afterward (models a mid-body upstream drop)."""

    def __init__(self, chunks, headers, raise_after=False):
        self._chunks = list(chunks)
        self.headers = headers
        self.status_code = 206 if "content-range" in headers else 200
        self.raise_after = raise_after
        self.closed = False

    async def aiter_bytes(self, chunk_size=65536):
        for c in self._chunks:
            yield c
        if self.raise_after:
            raise httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body")

    async def aclose(self):
        self.closed = True


class _ResumeClient:
    """httpx.AsyncClient stand-in that hands out queued responses to successive
    send() calls and records the request headers (so the resume Range can be
    asserted)."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []
        self.closed = False

    def build_request(self, method, url, headers=None):
        return SimpleNamespace(method=method, url=url, headers=dict(headers or {}))

    async def send(self, req, stream=True):
        self.requests.append((req.url, dict(req.headers)))
        return self._responses.pop(0)

    async def aclose(self):
        self.closed = True


async def _drain(streaming_response) -> bytes:
    return b"".join([chunk async for chunk in streaming_response.body_iterator])


async def test_passthrough_resumes_on_upstream_truncation():
    """The core fix: when Plex closes the connection mid-body, the proxy re-opens
    the upstream with a Range from the last delivered byte and delivers the FULL
    Content-Length worth of bytes — so the receiver never sees a short body (and
    never skips)."""
    from app.api import stream as s

    full = bytes(range(256)) * 40          # 10240 bytes
    total = len(full)
    split = 4096
    first = _ByteResp(
        [full[:split]],
        {"content-length": str(total), "content-type": "audio/flac"},
        raise_after=True,                  # drops mid-body after 4096 bytes
    )
    second = _ByteResp(
        [full[split:]],
        {"content-length": str(total - split),
         "content-range": f"bytes {split}-{total - 1}/{total}",
         "content-type": "audio/flac"},
    )
    client = _ResumeClient([second])

    resp = s._stream_passthrough(
        first, client, "http://plex/file.flac", {"X-Plex-Token": "t"})
    body = await _drain(resp)

    assert body == full                    # complete body delivered despite the drop
    assert len(client.requests) == 1       # exactly one resume
    _url, hdrs = client.requests[0]
    assert hdrs["Range"] == f"bytes={split}-"   # resumed from the truncation offset
    assert hdrs["X-Plex-Token"] == "t"     # base auth headers carried onto the resume
    assert first.closed and second.closed and client.closed


async def test_passthrough_resume_offset_accounts_for_client_range():
    """When the client's own request was a Range (206), the resume offset is
    ABSOLUTE — base (from Content-Range) plus bytes already sent — not relative."""
    from app.api import stream as s

    # Upstream 206 for client Range bytes=1000-: serves bytes 1000..1999.
    tail = bytes(range(256)) * 4           # 1024 bytes of range body
    base, total_size = 1000, 2024
    length = len(tail)
    first = _ByteResp(
        [tail[:400]],
        {"content-length": str(length),
         "content-range": f"bytes {base}-{base + length - 1}/{total_size}",
         "content-type": "audio/flac"},
        raise_after=True,
    )
    second = _ByteResp(
        [tail[400:]],
        {"content-length": str(length - 400),
         "content-range": f"bytes {base + 400}-{base + length - 1}/{total_size}",
         "content-type": "audio/flac"},
    )
    client = _ResumeClient([second])

    resp = s._stream_passthrough(first, client, "http://plex/f.flac", {})
    body = await _drain(resp)

    assert body == tail
    _url, hdrs = client.requests[0]
    assert hdrs["Range"] == f"bytes={base + 400}-"   # 1000 + 400 delivered


async def test_passthrough_resume_rejects_non_206_body():
    """2026-12-20 live rig: a resume request answered HTTP 503 (Plex briefly
    unavailable) was forwarded as if it were the next slice of audio — its
    error body landed inside the FLAC stream, the Cast receiver hit the
    corrupt frame and reported idle_reason=ERROR, and the track skipped. A
    non-206 resume response is NOT audio: its body must never reach the client,
    and the proxy must try again from the same byte."""
    from app.api import stream as s

    full = bytes(range(256)) * 40          # 10240 bytes
    total = len(full)
    split = 4096
    first = _ByteResp(
        [full[:split]],
        {"content-length": str(total), "content-type": "audio/flac"},
        raise_after=True,
    )
    garbage = b"<html>503 Service Unavailable</html>"
    denied = _ByteResp([garbage], {"content-type": "text/html",
                                   "content-length": str(len(garbage))})
    denied.status_code = 503
    good = _ByteResp(
        [full[split:]],
        {"content-length": str(total - split),
         "content-range": f"bytes {split}-{total - 1}/{total}",
         "content-type": "audio/flac"},
    )
    client = _ResumeClient([denied, good])
    seen: list[int] = []

    resp = s._stream_passthrough(
        first, client, "http://plex/file.flac", {}, on_status=seen.append)
    body = await _drain(resp)

    assert garbage not in body             # the error page is not audio
    assert body == full                    # the real bytes arrived intact
    assert [h["Range"] for _u, h in client.requests] == [
        f"bytes={split}-", f"bytes={split}-"]   # retried from the SAME offset
    assert 503 in seen                     # the status is still reported
    assert denied.closed and good.closed and client.closed


async def test_passthrough_persistent_non_206_resume_is_bounded(monkeypatch):
    """A source that keeps answering a resume with 503 counts against the
    resume budget like a dropped connection — no infinite loop, nothing of
    the error bodies delivered."""
    from app.api import stream as s

    monkeypatch.setattr(s, "_STREAM_RESUME_MAX", 2)
    total = 10000
    first = _ByteResp(
        [b"x" * 100],
        {"content-length": str(total), "content-type": "audio/flac"},
        raise_after=True,
    )
    denials = []
    for _ in range(5):
        d = _ByteResp([b"<html>503</html>"], {"content-type": "text/html"})
        d.status_code = 503
        denials.append(d)
    client = _ResumeClient(denials)

    resp = s._stream_passthrough(first, client, "http://plex/f", {})
    body = await _drain(resp)              # must not raise

    assert body == b"x" * 100             # only the real audio bytes
    assert len(client.requests) == 2      # bounded by _STREAM_RESUME_MAX
    assert client.closed


async def test_passthrough_gives_up_after_max_resume_attempts(monkeypatch):
    """A persistently failing upstream must NOT loop forever or raise into the
    ASGI layer — it resumes up to the bounded budget, then ends quietly with
    whatever was delivered."""
    from app.api import stream as s

    monkeypatch.setattr(s, "_STREAM_RESUME_MAX", 2)
    total = 10000
    first = _ByteResp(
        [b"x" * 100],
        {"content-length": str(total), "content-type": "audio/flac"},
        raise_after=True,
    )
    # Every resume immediately drops again (no progress).
    resumes = [
        _ByteResp(
            [],
            {"content-length": str(total - 100),
             "content-range": f"bytes 100-{total - 1}/{total}"},
            raise_after=True,
        )
        for _ in range(5)
    ]
    client = _ResumeClient(resumes)

    resp = s._stream_passthrough(first, client, "http://plex/f", {})
    body = await _drain(resp)              # must not raise

    assert body == b"x" * 100             # only what actually arrived
    assert len(client.requests) == 2      # bounded by _STREAM_RESUME_MAX
    assert client.closed


async def test_passthrough_clean_stream_yields_all_and_closes():
    """A healthy upstream streams straight through, opens no resume request, and
    closes both the response and the client."""
    from app.api import stream as s

    full = b"abcdef" * 1000
    up = _ByteResp(
        [full[i:i + 4096] for i in range(0, len(full), 4096)],
        {"content-length": str(len(full)), "content-type": "audio/flac"},
    )
    client = _ResumeClient([])

    resp = s._stream_passthrough(up, client, "http://plex/f", {})
    body = await _drain(resp)

    assert body == full
    assert client.requests == []          # no resume needed
    assert up.closed and client.closed


# ── Per-connection resume summary ─────────────────────────────────────────────
#
# A Cast track is many upstream connections. Each connection that needed at
# least one resume leaves one INFO line saying how it ended, so a soak can group
# resumes by stream key instead of counting individual "resuming" lines.

_KEYED_URL = "http://192.0.2.10:32400/library/parts/1/2/file.flac?X-Plex-Token=SECRETTOKEN"


def _resume_summaries(caplog):
    return [r for r in caplog.records
            if r.name == "app.api.stream" and r.levelno == logging.INFO
            and "resume(s)" in r.getMessage()]


async def test_passthrough_resume_summary_after_two_resumes_to_completion(caplog):
    """Two truncations, two 206 resumes, full body delivered: exactly one
    summary line, saying completed, the full byte count and two resumes, and
    never carrying the token that rides in the URL's query string."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    full = bytes(range(256)) * 40          # 10240 bytes
    total = len(full)
    first = _ByteResp(
        [full[:3000]], {"content-length": str(total)}, raise_after=True)
    second = _ByteResp(
        [full[3000:6000]],
        {"content-length": str(total - 3000),
         "content-range": f"bytes 3000-{total - 1}/{total}"},
        raise_after=True)
    third = _ByteResp(
        [full[6000:]],
        {"content-length": str(total - 6000),
         "content-range": f"bytes 6000-{total - 1}/{total}"})
    client = _ResumeClient([second, third])

    body = await _drain(s._stream_passthrough(first, client, _KEYED_URL, {}))

    assert body == full
    found = _resume_summaries(caplog)
    assert len(found) == 1
    msg = found[0].getMessage()
    assert "completed" in msg
    assert f"{total}/{total}" in msg
    assert "2 resume" in msg
    assert "file.flac" in msg              # the stream key's tail identifies it
    assert "SECRETTOKEN" not in msg and "X-Plex-Token" not in msg and "?" not in msg


async def test_passthrough_clean_stream_logs_no_resume_summary(caplog):
    """A connection that never needed a resume leaves no summary line."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    full = b"abcdef" * 1000
    up = _ByteResp(
        [full[i:i + 4096] for i in range(0, len(full), 4096)],
        {"content-length": str(len(full))})

    body = await _drain(s._stream_passthrough(up, _ResumeClient([]), _KEYED_URL, {}))

    assert body == full
    assert _resume_summaries(caplog) == []


async def test_passthrough_resume_summary_when_client_closes_early(caplog):
    """One truncation and one 206 resume, then the receiver stops reading before
    the promised length: the summary says client-closed with bytes served below
    bytes promised."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    full = bytes(range(256)) * 40          # 10240 bytes
    total = len(full)
    first = _ByteResp(
        [full[:4096]], {"content-length": str(total)}, raise_after=True)
    second = _ByteResp(
        [full[4096:8192], full[8192:]],
        {"content-length": str(total - 4096),
         "content-range": f"bytes 4096-{total - 1}/{total}"})
    client = _ResumeClient([second])

    body_iter = s._stream_passthrough(first, client, _KEYED_URL, {}).body_iterator
    got = [await body_iter.__anext__(), await body_iter.__anext__()]
    assert b"".join(got) == full[:8192]
    await body_iter.aclose()               # the receiver stopped reading

    found = _resume_summaries(caplog)
    assert len(found) == 1
    msg = found[0].getMessage()
    assert "client-closed" in msg
    assert f"8192/{total}" in msg
    assert "1 resume" in msg


async def test_passthrough_resume_summary_when_budget_spent(monkeypatch, caplog):
    """Resumes that succeed (206) but never make progress exhaust the budget:
    the existing give-up warning is still logged, plus one gave-up summary."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    monkeypatch.setattr(s, "_STREAM_RESUME_MAX", 2)
    total = 10000
    first = _ByteResp(
        [b"x" * 100], {"content-length": str(total)}, raise_after=True)
    resumes = [
        _ByteResp(
            [],
            {"content-length": str(total - 100),
             "content-range": f"bytes 100-{total - 1}/{total}"},
            raise_after=True)
        for _ in range(5)
    ]
    client = _ResumeClient(resumes)

    body = await _drain(s._stream_passthrough(first, client, _KEYED_URL, {}))

    assert body == b"x" * 100
    assert any("giving up" in r.getMessage() for r in caplog.records)
    found = _resume_summaries(caplog)
    assert len(found) == 1
    msg = found[0].getMessage()
    assert "gave-up" in msg
    assert f"100/{total}" in msg
    assert "2 resume" in msg


async def test_passthrough_non_206_resumes_alone_log_no_summary(monkeypatch, caplog):
    """Resume attempts answered with 503 never succeed, so the connection had
    zero resumes and leaves no summary (the give-up warning still appears)."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    monkeypatch.setattr(s, "_STREAM_RESUME_MAX", 2)
    first = _ByteResp(
        [b"x" * 100], {"content-length": "10000"}, raise_after=True)
    denials = []
    for _ in range(5):
        d = _ByteResp([b"<html>503</html>"], {"content-type": "text/html"})
        d.status_code = 503
        denials.append(d)

    await _drain(s._stream_passthrough(first, _ResumeClient(denials), _KEYED_URL, {}))

    assert any("giving up" in r.getMessage() for r in caplog.records)
    assert _resume_summaries(caplog) == []


# ── Transcode feeder lifetime (#38) ───────────────────────────────────────────
#
# A prefetch transcode that gets cancelled (the host skipped) used to leave its
# feeder task running against a response the caller had already closed in its
# `finally`. httpx then raised inside the orphaned task and it was logged as a
# failure — routine skips producing ERROR tracebacks, which is what made
# `grep Traceback` useless for finding real faults during a soak.


class _SlowResp:
    """Streaming response that behaves like httpx after aclose(): an iteration
    still in flight when the response is closed raises. Chunks are deliberately
    small and paced so a test can cancel mid-stream."""

    def __init__(self, data: bytes, chunk: int = 4096, delay: float = 0.03):
        self._data = data
        self._chunk = chunk
        self._delay = delay
        self.closed = False
        self.iterating = False
        self.chunks = 0

    async def aiter_bytes(self, chunk_size: int = 65536):
        self.iterating = True
        try:
            for i in range(0, len(self._data), self._chunk):
                await asyncio.sleep(self._delay)
                if self.closed:
                    raise httpx.StreamClosed()
                self.chunks += 1
                yield self._data[i:i + self._chunk]
        finally:
            self.iterating = False

    async def wait_mid_stream(self, chunks: int = 2, timeout: float = 5.0):
        """Block until the feeder is demonstrably mid-stream. Driving the cancel
        off observed progress rather than a fixed sleep keeps the test off the
        wall clock — the fixture audio is small enough that a sleep long enough
        to be reliable on a slow box is also long enough to miss the window."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self.chunks < chunks:
            assert asyncio.get_running_loop().time() < deadline, "feeder never started"
            await asyncio.sleep(0.01)
        assert self.iterating, "precondition: the feeder must still be mid-stream"

    async def aclose(self):
        self.closed = True


class _DropResp:
    """Upstream that drops mid-body with no content-length, so nothing can be
    resumed from — not a cancellation."""

    headers: dict = {}

    def __init__(self):
        self.closed = False

    async def aiter_bytes(self, chunk_size: int = 65536):
        yield b"\x00" * 4096
        raise httpx.RemoteProtocolError("peer closed connection mid-body")

    async def aclose(self):
        self.closed = True


class _BrokenPipeResp:
    """Upstream iteration that trips a broken pipe, i.e. ffmpeg exited early."""

    def __init__(self):
        self.closed = False

    async def aiter_bytes(self, chunk_size: int = 65536):
        yield b"\x00" * 1024
        raise BrokenPipeError()

    async def aclose(self):
        self.closed = True


def _make_ogg(tmp_path, seconds: int = 5):
    ogg = tmp_path / "src.ogg"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "libvorbis",
         str(ogg)],
        check=True,
    )
    return ogg


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_completed_transcode_logs_no_error(tmp_path, caplog):
    """Happy path: a transcode that runs to completion still produces output and
    logs nothing at error level."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    resp = _SlowResp(_make_ogg(tmp_path, 2).read_bytes(), delay=0.0)
    out_path = await s._transcode_to_flac_file(resp)
    try:
        assert os.path.getsize(out_path) > 0
        assert not _errors(caplog)
    finally:
        os.unlink(out_path)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_cancelled_transcode_leaves_no_feeder_and_logs_no_error(tmp_path, caplog):
    """Covers AE3. Cancelling a transcode mid-stream must finish the feeder, not
    merely abandon it — so the caller closing the response cannot make a
    still-running task raise, and no ERROR or traceback is logged."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    resp = _SlowResp(_make_ogg(tmp_path, 30).read_bytes())

    task = asyncio.create_task(s._transcode_to_flac_file(resp))
    await resp.wait_mid_stream()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # This is what _fetch_and_transcode's `finally` does immediately after.
    await resp.aclose()
    assert not resp.iterating, "feeder task outlived the response it reads"

    await asyncio.sleep(0.1)   # give any orphan the chance to blow up
    assert not _errors(caplog)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_cancel_before_first_chunk_leaves_no_error(tmp_path, caplog):
    """Edge: cancellation arriving before any byte is read is still clean."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    resp = _SlowResp(_make_ogg(tmp_path, 2).read_bytes(), delay=0.5)

    task = asyncio.create_task(s._transcode_to_flac_file(resp))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await resp.aclose()
    await asyncio.sleep(0.1)
    assert not resp.iterating
    assert not _errors(caplog)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_unresumable_upstream_drop_warns_without_a_traceback(caplog):
    """A mid-body transport drop is a recoverable upstream condition, not a
    fault in us. Measured on the rig at 4/2h of ordinary playback, so it must
    not carry an ERROR traceback — that is what buried real signals. Without a
    content-length there is nothing to resume from, so it warns and stops."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    with pytest.raises(RuntimeError):          # ffmpeg still rejects short input
        await s._transcode_to_flac_file(_DropResp())

    assert not _errors(caplog), "a recoverable upstream drop must not log ERROR"
    assert any("cannot resume" in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_unexpected_feeder_exception_still_logs_error(caplog):
    """The catch-all must survive: anything that is NOT a transport drop is
    still an unexplained fault and keeps its ERROR + traceback."""
    from app.api import stream as s

    class _Exploding:
        headers = {}

        async def aiter_bytes(self, chunk_size=65536):
            yield bytes(1024)
            raise ValueError("something genuinely unexpected")

        async def aclose(self):
            pass

    caplog.set_level(logging.DEBUG)
    with pytest.raises(RuntimeError):
        await s._transcode_to_flac_file(_Exploding())

    errs = _errors(caplog)
    assert errs, "an unexpected feeder exception must still be ERROR"
    assert any(r.exc_info for r in errs), "and must keep its traceback"


class _TruncatingResp:
    """Serves *data* but drops mid-body, exactly as Plex does when it decides a
    connection is idle: content-length promises the whole object, the body stops
    short, and httpx raises RemoteProtocolError."""

    def __init__(self, data: bytes, cut: int, offset: int = 0, drop: bool = True):
        self._data = data
        self._cut = cut
        self._offset = offset
        self._drop = drop
        self.headers = {"content-length": str(len(data) - offset)}
        self.closed = False

    async def aiter_bytes(self, chunk_size: int = 65536):
        body = self._data[self._offset:]
        limit = self._cut if self._drop else len(body)
        pos = 0
        while pos < limit:
            end = min(pos + 4096, limit)
            yield body[pos:end]
            pos = end
        if self._drop:
            raise httpx.RemoteProtocolError(
                f"peer closed connection without sending complete message body "
                f"(received {limit}, expected {len(body)})")

    async def aclose(self):
        self.closed = True


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_transcode_resumes_after_an_upstream_drop(tmp_path, caplog):
    """Covers the real #38 defect. The upstream drops halfway; the feeder asks
    for the rest with a Range and ffmpeg receives a complete stream, so the
    transcode SUCCEEDS instead of failing on a short input."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    data = _make_ogg(tmp_path, 5).read_bytes()
    first = _TruncatingResp(data, cut=len(data) // 2)
    opened = []

    async def reopen(offset):
        opened.append(offset)
        return _TruncatingResp(data, cut=0, offset=offset, drop=False)

    out_path = await s._transcode_to_flac_file(first, reopen=reopen)
    try:
        assert opened == [len(data) // 2], f"resumed from the wrong byte: {opened}"
        assert os.path.getsize(out_path) > 0
        assert not _errors(caplog)
        # The whole point: a real, playable duration, not a truncated stub.
        dur = subprocess.check_output(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", out_path]).decode().strip()
        assert abs(float(dur) - 5.0) < 0.6, f"resumed transcode is short: {dur}s"
    finally:
        os.unlink(out_path)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_transcode_resume_is_bounded(tmp_path, caplog):
    """An upstream that keeps dropping must not be retried forever."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    data = _make_ogg(tmp_path, 2).read_bytes()
    attempts = []

    async def reopen(offset):
        attempts.append(offset)
        # Never makes progress past the cut, so the budget must stop it.
        return _TruncatingResp(data, cut=0, offset=offset)

    with pytest.raises(RuntimeError):
        await s._transcode_to_flac_file(
            _TruncatingResp(data, cut=len(data) // 2), reopen=reopen)

    assert len(attempts) <= s._STREAM_RESUME_MAX, f"unbounded retries: {attempts}"
    assert any("giving up" in r.getMessage() for r in caplog.records)
    assert not _errors(caplog)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_transcode_does_not_resume_when_reopen_declines(tmp_path, caplog):
    """reopen returning None (e.g. the source answered 200, ignoring Range) must
    end the feed, never restart it — replaying bytes already handed to ffmpeg
    would corrupt the output, which is worse than the truncation."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    data = _make_ogg(tmp_path, 2).read_bytes()
    calls = []

    async def reopen(offset):
        calls.append(offset)
        return None

    with pytest.raises(RuntimeError):
        await s._transcode_to_flac_file(
            _TruncatingResp(data, cut=len(data) // 2), reopen=reopen)

    assert calls == [len(data) // 2]
    assert not _errors(caplog)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_transcode_resume_summary_after_one_resume(tmp_path, caplog):
    """A transcode feed that dropped once and resumed once leaves one summary
    line labelled transcode, with the outcome, byte counts and resume total."""
    from app.api import stream as s

    caplog.set_level(logging.INFO, logger="app.api.stream")
    data = _make_ogg(tmp_path, 5).read_bytes()

    async def reopen(offset):
        return _TruncatingResp(data, cut=0, offset=offset, drop=False)

    out_path = await s._transcode_to_flac_file(
        _TruncatingResp(data, cut=len(data) // 2), reopen=reopen,
        stream_key="http://192.0.2.10:32400/library/parts/1/2/file.ogg?X-Plex-Token=SECRETTOKEN")
    os.unlink(out_path)

    found = _resume_summaries(caplog)
    assert len(found) == 1
    msg = found[0].getMessage()
    assert "transcode" in msg
    assert "completed" in msg
    assert f"{len(data)}/{len(data)}" in msg
    assert "1 resume" in msg
    assert "file.ogg" in msg
    assert "SECRETTOKEN" not in msg and "?" not in msg


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_broken_pipe_is_not_an_error(caplog):
    """Error path: ffmpeg exiting early trips a broken pipe on the feed. That is
    reported through the non-zero rc, not as a feeder failure."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    with pytest.raises(RuntimeError):
        await s._transcode_to_flac_file(_BrokenPipeResp())

    assert not _errors(caplog)


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_cancelled_transcode_kills_ffmpeg(tmp_path, monkeypatch):
    """Cancellation must not strand the ffmpeg child. Awaiting the feeder before
    killing ffmpeg could also wedge here, because the feeder's finally awaits
    stdin.wait_closed() and a live ffmpeg that stopped draining stdin never lets
    that complete — so this also pins the kill-then-await ordering."""
    from app.api import stream as s

    procs = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        proc = await real_exec(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)

    resp = _SlowResp(_make_ogg(tmp_path, 30).read_bytes())
    task = asyncio.create_task(s._transcode_to_flac_file(resp))
    await resp.wait_mid_stream()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert procs, "ffmpeg was never spawned"
    assert procs[0].returncode is not None, "ffmpeg left running after cancellation"


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_cancel_during_seektable_unlinks_temp_file(tmp_path, monkeypatch):
    """The seektable call used to sit one line outside the cleanup guard, so a
    cancel there returned no path — nothing could ever cache or evict the temp
    FLAC, and it leaked for the life of the container."""
    from app.api import stream as s

    seen = {}

    async def slow_seektable(path):
        seen["path"] = path
        await asyncio.sleep(30)

    monkeypatch.setattr(s, "_add_flac_seektable", slow_seektable)

    resp = _SlowResp(_make_ogg(tmp_path, 2).read_bytes(), delay=0.0)
    task = asyncio.create_task(s._transcode_to_flac_file(resp))
    for _ in range(300):
        if "path" in seen:
            break
        await asyncio.sleep(0.02)
    assert "path" in seen, "never reached the seektable stage"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not os.path.exists(seen["path"]), "temp FLAC stranded by cancellation"


@pytest.mark.skipif(not _ffmpeg_tools_available(), reason="ffmpeg/ffprobe not installed")
async def test_truncated_upstream_never_yields_a_short_cached_transcode(tmp_path, caplog):
    """The dangerous half of #38. ffmpeg exits ZERO on a truncated Ogg and
    writes a short-but-valid FLAC — measured at 1.0s from a 5s track. Since
    _get_or_transcode caches whatever returns, that stub became the cached
    artifact and a Cast/DLNA device played one second of the track. An
    incomplete feed must fail, not return."""
    from app.api import stream as s

    caplog.set_level(logging.DEBUG)
    data = _make_ogg(tmp_path, 5).read_bytes()

    def _stubs():
        d = tempfile.gettempdir()
        return {p for p in os.listdir(d) if p.startswith("jukeplox-cast-")}

    before = _stubs()
    with pytest.raises(RuntimeError, match="truncated"):
        await s._transcode_to_flac_file(_TruncatingResp(data, cut=len(data) // 2))

    # The rejected transcode must not leave its artifact behind for the cache
    # (or a later run) to find. Scoped to this call: on Windows an unrelated
    # killed-ffmpeg path can leave a zero-byte stub that the host cannot unlink
    # while the handle is open — verified absent on Linux, where it ships.
    assert not (_stubs() - before), "rejected transcode left its temp file behind"


# ── U3 (2026-11-21 plex source health): upstream 401 reaches the health hook ──
# The proxy uses its own httpx client with the token in the URL and sees only a
# status integer. A Plex upstream 401 fires health.on_server_401 with the key's
# machine id; a non-Plex prefix never does.

_B_FLAC = "http://plex-b.example.invalid:32400/library/parts/1/2/file.flac"
_B_OGG = "http://plex-b.example.invalid:32400/library/parts/9/1/file.ogg"


def _plex_reg(url: str, source_type="plex"):
    from unittest.mock import MagicMock
    from app.sources.base import StreamTarget
    reg = MagicMock()
    reg.resolve_stream = MagicMock(return_value=StreamTarget(url=url))
    reg.source_type_for = MagicMock(return_value=source_type)
    return reg


def test_proxy_plex_upstream_401_calls_hook_with_key_machine_id():
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    import respx
    from app.main import app
    url = _B_FLAC + "?X-Plex-Token=t"
    hook = MagicMock()
    with respx.mock(assert_all_called=False) as rx, \
         patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=_plex_reg(url))), \
         patch("app.plex.health.on_server_401", hook):
        rx.get(url__startswith=_B_FLAC).mock(return_value=httpx.Response(401, content=b""))
        r = TestClient(app).get("/api/stream", params={"key": "B:/library/parts/1/2/file.flac"})
    assert r.status_code == 401
    hook.assert_called_once_with("B")


def test_proxy_jellyfin_upstream_401_does_not_call_hook():
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    import respx
    from app.main import app
    url = "http://jf.example.invalid:8096/Audio/1/stream.flac"
    hook = MagicMock()
    with respx.mock(assert_all_called=False) as rx, \
         patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=_plex_reg(url, "jellyfin"))), \
         patch("app.plex.health.on_server_401", hook):
        rx.get(url).mock(return_value=httpx.Response(401, content=b""))
        r = TestClient(app).get("/api/stream", params={"key": "JF:1"})
    assert r.status_code == 401
    hook.assert_not_called()


def test_proxy_plex_upstream_200_does_not_call_hook():
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    import respx
    from app.main import app
    hook = MagicMock()
    with respx.mock(assert_all_called=False) as rx, \
         patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=_plex_reg(_B_FLAC))), \
         patch("app.plex.health.on_server_401", hook):
        rx.get(_B_FLAC).mock(return_value=httpx.Response(
            200, content=b"fLaC", headers={"content-type": "audio/flac"}))
        r = TestClient(app).get("/api/stream", params={"key": "B:/library/parts/1/2/file.flac"})
    assert r.status_code == 200 and r.content == b"fLaC"
    hook.assert_not_called()


async def test_passthrough_resume_401_reports_status():
    """The reopen path sees the upstream status too: a token revoked mid-track
    surfaces on the resume request."""
    from app.api import stream as s
    first = _ByteResp([b"x" * 10], {"content-length": "20", "content-type": "audio/flac"},
                      raise_after=True)
    denied = _ByteResp([b""], {})
    denied.status_code = 401
    client = _ResumeClient([denied])
    seen: list[int] = []
    resp = s._stream_passthrough(first, client, "http://plex/file.flac", {}, on_status=seen.append)
    await _drain(resp)
    assert 401 in seen


async def test_fetch_and_transcode_401_reports_status_once(monkeypatch):
    """An Ogg source: the transcode fetch opens the upstream itself, so its
    status must be observed here — nothing else in the chain sees it."""
    from unittest.mock import AsyncMock
    import respx
    from app.api import stream as s
    url = _B_OGG + "?X-Plex-Token=t"
    seen: list[int] = []
    monkeypatch.setattr(s, "_transcode_to_flac_file", AsyncMock(return_value="/tmp/x.flac"))
    with respx.mock(assert_all_called=False) as rx:
        rx.get(url__startswith=_B_OGG).mock(return_value=httpx.Response(401, content=b""))
        await s._fetch_and_transcode(url, {}, on_status=seen.append)
    assert seen == [401]


def test_proxy_ogg_upstream_401_calls_hook_once(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    import respx
    from app.main import app
    from app.api import stream as s
    flac = tmp_path / "out.flac"
    flac.write_bytes(b"fLaC")
    url = _B_OGG + "?X-Plex-Token=t"
    key = "B:/library/parts/9/1/file.ogg-u3"
    hook = MagicMock()
    monkeypatch.setattr(s, "_transcode_to_flac_file", AsyncMock(return_value=str(flac)))
    s._TRANSCODE_CACHE.pop(key, None)
    try:
        with respx.mock(assert_all_called=False) as rx, \
             patch("app.state.is_authorized_stream_key", return_value=True), \
             patch("app.state.get_plex_client", AsyncMock(return_value=_plex_reg(url))), \
             patch("app.plex.health.on_server_401", hook):
            rx.get(url__startswith=_B_OGG).mock(return_value=httpx.Response(401, content=b""))
            r = TestClient(app).get("/api/stream", params={"key": key})
    finally:
        s._TRANSCODE_CACHE.pop(key, None)
    assert r.status_code == 200
    hook.assert_called_once_with("B")


def test_proxy_unknown_source_prefix_returns_404_not_500():
    """Health plan U5 / #44: a stream key whose prefix names no registered source
    (a server plex.tv stopped sharing mid-party, still sitting in a guest's
    queue) makes the registry raise ``KeyError``. The proxy maps that to 404 --
    the track is gone, not a server fault -- instead of an unhandled 500."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from fastapi.testclient import TestClient
    from app.main import app

    reg = MagicMock()
    reg.resolve_stream = MagicMock(side_effect=KeyError("machine-gone"))

    with patch("app.state.is_authorized_stream_key", return_value=True), \
         patch("app.state.get_plex_client", AsyncMock(return_value=reg)):
        r = TestClient(app).get("/api/stream", params={"key": "machine-gone:part"})
    assert r.status_code == 404
    assert "machine-gone" not in r.text  # no key echo; a fixed, neutral detail
