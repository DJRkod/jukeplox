"""Source stream proxy — serves media to Cast/DLNA devices that can't reach the source directly.

When the upstream content-type is ``audio/ogg`` (Ogg Vorbis or Ogg Opus),
the stream is transcoded to FLAC via ffmpeg on the fly.  Originally added
to work around pyatv miniaudio's inability to decode Ogg containers
(DecodeError -17 / ``MA_NO_DECODER``); the AirPlay path now uses the
cliap2 subprocess + FFmpeg chain in app/output/airplay.py, which handles
Ogg natively. The FLAC fallback is retained for Chromecast and DLNA, both
of which still benefit from the common-denominator container.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from collections import OrderedDict

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from app import state

_log = logging.getLogger(__name__)

router = APIRouter()


_OGG_EXTS = (".ogg", ".oga", ".opus")
# transcodes_to_flac / device_stream_content_type moved to the neutral app.transcode
# module (code-review #10) so the output backends don't import from the API layer.
# Re-exported here for backward compatibility (existing callers + tests import them
# from app.api.stream).
from app.transcode import transcodes_to_flac, device_stream_content_type  # noqa: E402,F401


def _needs_transcode(content_type: str, url: str = "") -> bool:
    """Whether a stream must be transcoded to FLAC for Cast/DLNA.

    Detection uses BOTH the upstream content-type AND the part's file
    extension. Plex does not reliably label Ogg parts as ``audio/ogg`` — it
    may serve them as ``application/octet-stream``, ``application/ogg``, or
    ``video/ogg`` — so the content-type signal alone misses real Ogg files,
    and raw Ogg then reaches a Cast receiver that rejects it with
    ``idle_reason=ERROR`` after a multi-minute load timeout. The part path
    always carries the true container extension, so it is the reliable signal
    (shared with the backends via :func:`transcodes_to_flac`).
    """
    if content_type.lower().startswith("audio/ogg"):
        return True
    return transcodes_to_flac(url)


def _plex_401_reporter(key: str, registry):
    """Build the ``on_status(code)`` callback the three upstream-open sites call
    (2026-11-21 plex source health, U3 / KTD4). The proxy talks to the source
    with its own httpx client — the token rides in the URL — so the Plex client's
    ``_check_status`` never sees these 401s; this is the only observer. It fires
    ``health.on_server_401`` with the machine id taken from the stream key's
    prefix, and ONLY when the registry says that prefix is a Plex server: a
    Jellyfin or Subsonic 401 must never be attributed to Plex. Any other status
    is ignored, and a failure inside the hook never disturbs the stream."""
    def _on_status(code: int) -> None:
        if code != 401 or not key or ":" not in key:
            return
        try:
            if getattr(registry, "source_type_for", lambda _k: None)(key) != "plex":
                return
            from app.plex import health
            health.on_server_401(key.split(":", 1)[0])
        except Exception:  # noqa: BLE001 — observation only; never break delivery
            _log.debug("stream proxy: 401 report failed for %s", key, exc_info=True)
    return _on_status


@router.get("/api/stream")
async def proxy_plex_stream(key: str, request: Request):
    if not state.is_authorized_stream_key(key):
        raise HTTPException(status_code=403, detail="Stream key not authorized")
    client = await state.get_plex_client()
    if not client:
        raise HTTPException(status_code=503, detail="No media source configured")

    # Source-aware resolution (U4): the owning provider returns a StreamTarget
    # that is either a remote URL (proxied over HTTP, with any auth headers the
    # provider needs injected server-side so no credential rides the URL to LAN
    # devices) or a local filesystem path (served range-aware from disk).
    try:
        target = client.resolve_stream(key)
    except KeyError:
        # The key's prefix names no registered source: the server plex.tv
        # stopped sharing while this track sat in a queue (health plan U5 /
        # #44). The registry refuses to route it to another server; to the
        # device that is a track that no longer exists, not a server fault.
        raise HTTPException(status_code=404, detail="Stream source unavailable")
    if getattr(target, "path", None):
        # Local-file source. The provider enforces path containment (U12); the
        # key already passed is_authorized_stream_key above.
        return FileResponse(target.path)

    source_url = (getattr(target, "url", None) or "").strip()
    if not source_url:
        # Neither a path nor a URL: a local-file key that failed realpath
        # containment (U12 — traversal/symlink escape) or a source with no
        # resolvable target. Reject cleanly rather than fall through to an
        # empty-URL upstream fetch (which 502s with a misleading message).
        raise HTTPException(status_code=404, detail="Stream source unavailable")
    extra_headers = dict(getattr(target, "headers", None) or {})
    on_status = _plex_401_reporter(key, client)
    _log.debug("stream proxy: key=%s", key)

    # OGG-family sources are transcoded to a cached, seekable FLAC and served
    # range-aware from that one file. The part extension is authoritative (parts
    # carry the true container ext — 2026-06-14 learning), so we decide here
    # WITHOUT opening the source and NEVER forward the client's FLAC-coordinate
    # Range to the smaller Ogg upstream. (Forwarding it 416s, and re-transcoding
    # per Range request made the Cast assemble its buffer from many independent
    # transcodes — the 2026-06-17 416-spam / repeated-transcode / mid-playback
    # ERROR.)
    if transcodes_to_flac(source_url):
        return await _serve_transcoded_flac(key, source_url, extra_headers, on_status)

    # Non-Ogg: open the upstream, forwarding Range for native byte-seeking.
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None),
        follow_redirects=True,
    )
    range_header = request.headers.get("range")
    req_headers = dict(extra_headers)
    if range_header:
        req_headers["Range"] = range_header
    try:
        upstream_req = http_client.build_request("GET", source_url, headers=req_headers)
        upstream_resp = await http_client.send(upstream_req, stream=True)
    except Exception:
        await http_client.aclose()
        raise HTTPException(status_code=502, detail="Stream source unavailable")
    on_status(upstream_resp.status_code)

    content_type = upstream_resp.headers.get("content-type", "application/octet-stream")
    # Rare: an Ogg part served without an .ogg-family extension — the
    # content-type is the only signal. Transcode it too (cached, no Range).
    if content_type.lower().startswith("audio/ogg"):
        await upstream_resp.aclose()
        await http_client.aclose()
        return await _serve_transcoded_flac(key, source_url, extra_headers, on_status)

    return _stream_passthrough(upstream_resp, http_client, source_url, extra_headers,
                               on_status=on_status)


# Bounded upstream reconnects per client stream on a mid-body truncation
# (2026-08-09 ce-debug). Reset to zero on any progress, so a stream that keeps
# advancing can survive far more than this many total drops.
_STREAM_RESUME_MAX = 3


def _stream_key_tail(url: str) -> str:
    """Last 40 chars of *url* with any query string removed, so a log line can
    name the stream without ever carrying a token (Plex puts it after ``?``)."""
    return (url or "").split("?", 1)[0][-40:]


def _resume_outcome(served: int, promised: int | None, gave_up: bool) -> str:
    if promised is not None and served >= promised:
        return "completed"
    return "gave-up" if gave_up else "client-closed"


def _log_resume_summary(kind: str, served: int, promised: int | None,
                        total_resumes: int, gave_up: bool, key: str) -> None:
    """One INFO line per upstream connection that resumed at least once."""
    if not total_resumes:
        return
    _log.info(
        "stream proxy: %s connection %s after %d resume(s): %d/%s bytes [%s]",
        kind, _resume_outcome(served, promised, gave_up), total_resumes, served,
        promised if promised is not None else "?", _stream_key_tail(key))


def _content_range_start(value: str) -> int:
    """Absolute start byte from a ``Content-Range: bytes START-END/TOTAL`` header
    (0 when absent/unparseable — i.e. a plain 200 full-body response)."""
    try:
        return int(value.split()[1].split("-", 1)[0])
    except (IndexError, ValueError, AttributeError):
        return 0


def _stream_passthrough(
    plex_resp,
    http_client: httpx.AsyncClient,
    source_url: str,
    base_headers: dict,
    on_status=None,
) -> StreamingResponse:
    resp_headers: dict[str, str] = {
        "Content-Type": plex_resp.headers.get("content-type", "application/octet-stream"),
        "Accept-Ranges": "bytes",
    }
    for h in ("content-length", "content-range"):
        if h in plex_resp.headers:
            resp_headers[h.title()] = plex_resp.headers[h]

    # Resume-on-truncation (2026-08-09 ce-debug). A constrained Cast/DLNA
    # receiver buffers ahead then stops reading; with read=None we stop draining
    # the source, which idle-closes the socket ~90s later. The receiver's next
    # re-request then reads a half-open upstream and httpx raises
    # RemoteProtocolError mid-body — the client gets a body short of
    # Content-Length, the receiver reports idle_reason=ERROR, and the per-track
    # EOS matrix SKIPS the track (the "plays partway then skips" bug). Resuming
    # the upstream from the last delivered byte (the source honors Range — the
    # receiver already gets 206s on this file) hands the client a complete body,
    # so no ERROR and no skip. It also keeps the RemoteProtocolError from
    # propagating as a raw ASGI traceback.
    total: int | None = None
    cl = plex_resp.headers.get("content-length")
    if cl is not None:
        try:
            total = int(cl)
        except ValueError:
            total = None
    base_off = _content_range_start(plex_resp.headers.get("content-range", ""))

    async def _stream():
        resp = plex_resp
        sent = 0
        attempts = 0
        total_resumes = 0
        gave_up = False

        async def _reopen() -> int | None:
            """Re-open the upstream from the next needed byte. Returns the
            upstream status, or None if the reconnect request itself fails.
            Only a 206 carries the requested slice: a 503 body is an error
            page and a 200 means the source ignored Range and restarted from
            byte zero, so neither is forwarded."""
            nonlocal resp, attempts
            attempts += 1
            resume_at = base_off + sent
            _log.info(
                "stream proxy: resuming upstream from byte %d (attempt %d/%d)",
                resume_at, attempts, _STREAM_RESUME_MAX)
            try:
                await resp.aclose()
            except Exception:
                pass
            hdrs = dict(base_headers)
            hdrs["Range"] = f"bytes={resume_at}-"
            try:
                req = http_client.build_request("GET", source_url, headers=hdrs)
                resp = await http_client.send(req, stream=True)
            except Exception as exc:
                _log.warning("stream proxy: resume request failed at byte %d: %r",
                             resume_at, exc)
                return None
            if on_status is not None:
                on_status(resp.status_code)
            if resp.status_code != 206:
                _log.warning(
                    "stream proxy: resume got HTTP %d (not 206) at byte %d; "
                    "discarding its body and retrying", resp.status_code,
                    resume_at)
                try:
                    await resp.aclose()
                except Exception:
                    pass
            return resp.status_code

        async def _resume() -> bool:
            """Re-open until a 206 arrives. False when the budget is spent or
            the reconnect request itself failed: the caller ends the stream."""
            nonlocal total_resumes
            while attempts < _STREAM_RESUME_MAX:
                status = await _reopen()
                if status is None:
                    return False
                if status == 206:
                    total_resumes += 1
                    return True
            _log.warning(
                "stream proxy: upstream truncated at %d/%d bytes; giving "
                "up after %d resume attempt(s)", sent, total, attempts)
            return False

        try:
            while True:
                dropped = False
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if total is not None:
                            room = total - sent
                            if room <= 0:
                                return          # promised body fully delivered
                            if len(chunk) > room:
                                chunk = chunk[:room]
                        # Counted before the hand-off so a receiver that stops
                        # right after this chunk still has it in the summary's
                        # served total; a resume only ever follows a completed
                        # iteration, so its offset is unchanged.
                        sent += len(chunk)
                        yield chunk
                        attempts = 0            # progress resets the budget
                except httpx.TransportError as exc:
                    dropped = True
                    _log.info("stream proxy: upstream dropped at %d/%s bytes: %r",
                              sent, total, exc)
                # Delivered the full promised length → done.
                if total is not None and sent >= total:
                    return
                # Unknown length: completeness is unverifiable and a byte-offset
                # resume has no reliable meaning — end best-effort (prior behavior).
                if total is None:
                    if dropped:
                        _log.warning("stream proxy: upstream dropped on an "
                                     "unknown-length stream; ending")
                    return
                # Known length but short (dropped, or a clean-but-early close):
                # resume from where we stopped, subject to the reconnect budget.
                if not await _resume():
                    gave_up = True
                    return
        finally:
            _log_resume_summary("passthrough", sent, total, total_resumes, gave_up, source_url)
            try:
                await resp.aclose()
            except Exception:
                pass
            await http_client.aclose()

    return StreamingResponse(_stream(), status_code=plex_resp.status_code, headers=resp_headers)


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


_ABANDON_GRACE_S = 5.0


async def _abandon_transcode(feeder_task, proc, tmp_path: str) -> None:
    """Tear a transcode down on an early exit, leaving nothing running.

    Order matters. ffmpeg is killed BEFORE the feeder is awaited: the feeder's
    own ``finally`` awaits ``proc.stdin.wait_closed()``, which cannot complete
    while a live ffmpeg has stopped draining stdin — so awaiting the feeder
    first can wedge this coroutine, and with it the entry in the in-flight
    transcode map, permanently poisoning that cache key.

    Every await is bounded, so a wedged ffmpeg cannot hold the request — or a
    graceful shutdown — open indefinitely. The waits are shielded so a second
    cancellation delivered mid-cleanup cannot kill the child tasks outright,
    though it can still interrupt this coroutine; that residual window is
    accepted, since by then the feeder is already cancelled and ffmpeg already
    killed, so both unwind on their own.
    """
    feeder_task.cancel()
    if proc.returncode is None:
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass  # already reaped
        await _wait_bounded(proc.wait(), "ffmpeg did not exit within %.0fs of kill")
    await _wait_bounded(
        feeder_task,
        "transcode feeder did not stop within %.0fs; it may still hold the "
        "upstream response",
    )
    _unlink_quietly(tmp_path)


async def _wait_bounded(awaitable, timeout_msg: str) -> None:
    """Await *awaitable* with a grace period, never raising on failure."""
    try:
        await asyncio.wait_for(asyncio.shield(awaitable), _ABANDON_GRACE_S)
    except asyncio.TimeoutError:
        _log.warning("stream proxy: " + timeout_msg, _ABANDON_GRACE_S)
    except Exception:
        pass


async def _transcode_to_flac_file(plex_resp, reopen=None, stream_key: str = "") -> str:
    """Transcode the upstream Ogg response into a **seekable** temp FLAC file.

    Writing to a real file rather than ``pipe:1`` is the whole point: ffmpeg
    can only backfill the FLAC STREAMINFO (true total-sample count) and write
    a seektable when the output is seekable. A pipe leaves the stream with an
    unknown duration and no seektable — which a constrained Cast receiver
    (e.g. a JBL Charge 5) cannot range/seek, so it tears the media session
    (and the CASTV2 control channel) down ~1s in (the 2026-06-17 bug). A real
    file also gives us a Content-Length and HTTP range support downstream.

    ``-sample_fmt s16`` keeps the output to universally supported 16-bit FLAC:
    Vorbis decodes to float, which ffmpeg would otherwise encode as 24-bit
    FLAC ("considered experimental"), another constrained-decoder risk.

    ``reopen(offset)`` is an optional coroutine returning a fresh upstream
    response starting at *offset*, or None. Without it a mid-body upstream drop
    truncates the transcode; with it the feed resumes. See ``_feeder`` below.

    Returns the temp file path; the caller owns deletion. Raises
    ``FileNotFoundError`` if ffmpeg is absent and ``RuntimeError`` on a
    non-zero ffmpeg exit (the temp file is removed on failure).
    """
    fd, tmp_path = tempfile.mkstemp(prefix="jukeplox-cast-", suffix=".flac")
    os.close(fd)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel", "error",
            "-i", "pipe:0",
            "-c:a", "flac",
            "-sample_fmt", "s16",
            "-y", tmp_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        _unlink_quietly(tmp_path)
        raise

    # Resume-on-truncation for the TRANSCODE path (2026-08-15, issue #38).
    # The passthrough proxy got this in 2026-08-09; this path never did, and it
    # is the same fault: Plex closes a connection it considers idle mid-body and
    # httpx raises RemoteProtocolError ("received N bytes, expected M"). Measured
    # on the rig at 4 occurrences in ~2 hours of ordinary playback. Untreated it
    # feeds ffmpeg a short input, so the prefetch transcode fails and the ERROR
    # + traceback lands in the log — which is what made `grep Traceback` useless
    # during a soak. Resuming with a Range from the last byte fed hands ffmpeg a
    # complete stream instead, so the failure stops happening rather than being
    # logged more quietly.
    total: int | None = None
    cl = getattr(plex_resp, "headers", {}).get("content-length")
    if cl is not None:
        try:
            total = int(cl)
        except ValueError:
            total = None
    fed = 0

    async def _feeder():
        nonlocal fed
        resp = plex_resp
        attempts = 0
        total_resumes = 0
        gave_up = False
        try:
            while True:
                dropped = False
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if total is not None:
                            room = total - fed
                            if room <= 0:
                                return              # full body already fed
                            if len(chunk) > room:
                                chunk = chunk[:room]
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                        fed += len(chunk)
                        attempts = 0                # progress resets the budget
                except (BrokenPipeError, ConnectionResetError):
                    return  # ffmpeg exited early; its non-zero rc is handled below
                except httpx.TransportError as exc:
                    dropped = True
                    _log.info("stream proxy: transcode upstream dropped at "
                              "%d/%s bytes: %r", fed, total, exc)
                if total is not None and fed >= total:
                    return
                if total is None or reopen is None:
                    # Without a known length a byte-offset resume has no
                    # reliable meaning, and without a reopen we have no way to
                    # ask for one. ffmpeg sees a short input either way.
                    if dropped:
                        _log.warning("stream proxy: transcode upstream dropped "
                                     "at %d bytes and cannot resume "
                                     "(content-length %s)", fed, total)
                    return
                if attempts >= _STREAM_RESUME_MAX:
                    _log.warning("stream proxy: transcode upstream truncated at "
                                 "%d/%d bytes; giving up after %d resume "
                                 "attempt(s)", fed, total, attempts)
                    gave_up = True
                    return
                attempts += 1
                _log.info("stream proxy: resuming transcode upstream from byte "
                          "%d (attempt %d/%d)", fed, attempts, _STREAM_RESUME_MAX)
                resumed = await reopen(fed)
                if resumed is None:
                    gave_up = True
                    return
                total_resumes += 1
                resp = resumed
        except Exception:
            gave_up = True
            _log.exception("stream proxy: upstream→ffmpeg feeder failed")
        finally:
            _log_resume_summary("transcode", fed, total, total_resumes, gave_up, stream_key)
            try:
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except Exception:
                pass

    feeder_task = asyncio.create_task(_feeder())
    try:
        # stderr.read() drains until ffmpeg closes the pipe (i.e. exits); the
        # feeder runs concurrently as a task, so stdin keeps flowing while we
        # wait here.
        stderr = await proc.stderr.read()
        rc = await proc.wait()
        await feeder_task
    except BaseException:
        # Early exit — usually cancellation, when a skip supersedes the prefetch
        # that started this transcode. The feeder must not outlive this call:
        # our caller closes the upstream response in its own `finally`, so an
        # abandoned feeder would be left reading a response that is closed out
        # from under it. httpx raises on that and the feeder logged it as a
        # failure, which is how routine skips came to emit ERROR tracebacks
        # (2026-08-15). Finish the feeder here, and don't strand ffmpeg or its
        # temp file either.
        await _abandon_transcode(feeder_task, proc, tmp_path)
        raise
    if rc != 0:
        _unlink_quietly(tmp_path)
        raise RuntimeError(
            f"ffmpeg exited {rc}: {stderr.decode('utf-8', errors='replace').strip()}"
        )
    if total is not None and fed < total:
        # ffmpeg exits ZERO on a truncated Ogg and writes a short-but-valid
        # FLAC — measured 2026-08-15: a mid-body drop turned a 5s track into a
        # 1.0s file with rc=0. _get_or_transcode caches anything that returns,
        # so that silently became the cached artifact and a device played one
        # second of the track. A short input is a failed transcode, not a small
        # one; fail it so the caller falls back instead of caching a stub.
        _unlink_quietly(tmp_path)
        raise RuntimeError(
            f"upstream truncated: fed {fed} of {total} bytes to ffmpeg"
        )
    try:
        await _add_flac_seektable(tmp_path)
    except BaseException:
        # One line outside the guard above used to be enough to strand the temp
        # FLAC: a cancel here never returns tmp_path, so nothing ever caches or
        # evicts it. _unlink_quietly is idempotent.
        _unlink_quietly(tmp_path)
        raise
    return tmp_path


async def _add_flac_seektable(flac_path: str) -> None:
    """Inject a SEEKTABLE into the transcoded FLAC via ``metaflac`` (best-effort).

    ffmpeg's FLAC muxer writes no seektable. Without one a constrained Cast
    receiver (JBL Charge 5) can't map seek-time -> byte: it blind-byte-estimates
    the offset, lands mid-stream, and its position model desyncs — so after a
    *seek* the track ends with idle_reason=ERROR + a long pause instead of a
    clean FINISHED (2026-06-17; straight playthrough is unaffected). A seektable
    lets it seek accurately and end cleanly.

    Best-effort by design: a missing/failed metaflac degrades to a
    seektable-less FLAC (which still plays straight through), so we log and
    continue rather than fail the stream.

    REVISIT: this is the spec-correct fix, but it is unverified on the JBL
    specifically. If seeking still mis-behaves WITH a seektable, rethink the
    approach — e.g. transcode to a CBR-seekable codec, or advance the queue
    proactively from our own position tracking instead of trusting the receiver.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "metaflac", "--add-seekpoint=10s", flac_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        _log.warning("metaflac not found — serving FLAC without a seektable; "
                     "Cast seeking may desync and ERROR at end-of-track")
        return
    try:
        err = await proc.stderr.read()
        rc = await proc.wait()
    except Exception:
        _log.warning("metaflac --add-seekpoint raised — serving without seektable",
                     exc_info=True)
        return
    if rc != 0:
        _log.warning("metaflac --add-seekpoint failed (rc=%s): %s — serving "
                     "without seektable", rc,
                     err.decode("utf-8", errors="replace").strip())


# Transcoded-FLAC cache: stream key → temp FLAC path. A Cast media player
# issues many probe/Range GETs for one track; without a cache each would
# re-fetch from Plex and re-transcode the whole file, and the receiver would
# assemble its buffer from many independent transcodes (the 2026-06-17 416-spam
# / repeated-transcode / mid-playback ERROR). Playback is sequential, so a tiny
# LRU is plenty. Files are unlinked on eviction; on Linux an in-flight
# FileResponse keeps its already-open fd valid after the unlink.
_TRANSCODE_CACHE: "OrderedDict[str, str]" = OrderedDict()
_TRANSCODE_CACHE_MAX = 4
_cache_lock = asyncio.Lock()                            # guards the OrderedDict (O(1) ops only)
_transcode_inflight: "dict[str, asyncio.Future]" = {}  # key -> in-flight transcode task


def _pinned_keys() -> set[str]:
    """Stream keys the LRU must never evict: every holder key of the
    CURRENTLY-PLAYING track (2026-07-11 supervisor plan U6 sizing guard).

    The effective-next prefetch (``state._warm_next_transcode``) now inserts
    entries while the current track's artifact is still being range-served —
    without the pin, a warm plus a burst of probe GETs could push the current
    track out of LRU order, unlink its file, and force a mid-playback
    re-transcode on the next Range request (the 2026-06-17 failure class).
    Pinning by key (rather than raising capacity) is the minimal mechanism:
    LRU semantics stay intact for everything else, no new tunable, and the
    worst-case overshoot is bounded by ONE track's holder count. Reads the
    queue engine at eviction time so the pin follows playback with no
    write-through bookkeeping to forget."""
    cur = state.queue_engine.state.current
    if cur is None:
        return set()
    keys = {h.get("key") for h in (getattr(cur.track, "holds", None) or [])}
    keys.discard(None)
    if cur.track.stream_key:
        keys.add(cur.track.stream_key)
    return keys


async def _fetch_and_transcode(plex_url: str, headers: dict | None = None,
                               on_status=None) -> str:
    """Fetch the FULL upstream Ogg (no Range) and transcode it to a seekable
    temp FLAC file. The client's Range is never forwarded — FLAC byte offsets
    don't map to Ogg offsets, and a FLAC-coordinate Range 416s against the
    smaller Ogg source. Any provider auth headers are injected server-side."""
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None),
        follow_redirects=True,
    )
    try:
        plex_resp = await http_client.send(
            http_client.build_request("GET", plex_url, headers=headers or {}), stream=True
        )
    except Exception:
        await http_client.aclose()
        raise HTTPException(status_code=502, detail="Stream source unavailable")
    if on_status is not None:
        on_status(plex_resp.status_code)
    # The feeder may replace the response when it resumes, so the close below
    # has to target whichever one is live, not the one we opened.
    current = {"resp": plex_resp}

    async def _reopen(offset: int):
        """Re-open the upstream from *offset*, or return None if it can't be."""
        try:
            await current["resp"].aclose()
        except Exception:
            pass
        hdrs = dict(headers or {})
        hdrs["Range"] = f"bytes={offset}-"
        try:
            req = http_client.build_request("GET", plex_url, headers=hdrs)
            resp = await http_client.send(req, stream=True)
        except Exception as exc:
            _log.warning("stream proxy: transcode resume request failed at byte "
                         "%d: %r", offset, exc)
            return None
        if on_status is not None:
            on_status(resp.status_code)
        if resp.status_code != 206:
            # A 200 means the source ignored Range and restarted from zero.
            # Feeding that on would duplicate everything already sent to ffmpeg
            # and corrupt the output — worse than the truncation we're fixing.
            _log.warning("stream proxy: transcode resume got HTTP %d (not 206) "
                         "at byte %d; not resuming", resp.status_code, offset)
            try:
                await resp.aclose()
            except Exception:
                pass
            return None
        current["resp"] = resp
        return resp

    try:
        return await _transcode_to_flac_file(
            plex_resp, reopen=_reopen, stream_key=plex_url)
    finally:
        try:
            await current["resp"].aclose()
        except Exception:
            pass
        await http_client.aclose()


async def _get_or_transcode(key: str, plex_url: str, headers: dict | None = None,
                            on_status=None) -> str:
    """Return a cached transcoded FLAC path for *key*, transcoding once on miss.

    Concurrent requests for the SAME key coalesce onto one transcode (a per-key
    in-flight future), so a burst of Cast Range probes transcodes exactly once;
    requests for DIFFERENT keys transcode CONCURRENTLY. The lock is held only for
    O(1) OrderedDict reads/writes — never across the transcode itself — so one
    slow track no longer blocks unrelated tracks (code-review #2, 2026-06-18).
    Evicts (and unlinks) the least-recently-used entries.
    """
    async with _cache_lock:
        path = _TRANSCODE_CACHE.get(key)
        if path and os.path.exists(path):
            _TRANSCODE_CACHE.move_to_end(key)
            return path
        if path:  # cached entry whose temp file vanished — drop and remake
            _TRANSCODE_CACHE.pop(key, None)
        task = _transcode_inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(
                _fetch_and_transcode(plex_url, headers, on_status=on_status))
            _transcode_inflight[key] = task
            task.add_done_callback(lambda _t, k=key: _transcode_inflight.pop(k, None))

    # Await OUTSIDE the lock so different keys transcode concurrently; same-key
    # callers share this one task. shield keeps a cancelled awaiter (client
    # disconnect) from cancelling the shared transcode.
    new_path = await asyncio.shield(task)

    async with _cache_lock:
        if key not in _TRANSCODE_CACHE:
            _TRANSCODE_CACHE[key] = new_path
            _TRANSCODE_CACHE.move_to_end(key)
            # Evict LRU-first, skipping the currently-playing track's keys and
            # the entry just made (U6 sizing guard — see _pinned_keys). All
            # candidates pinned → stop: a bounded overshoot beats unlinking
            # the artifact a device is actively range-reading.
            pinned = _pinned_keys()
            pinned.add(key)
            while len(_TRANSCODE_CACHE) > _TRANSCODE_CACHE_MAX:
                victim = next((k for k in _TRANSCODE_CACHE if k not in pinned),
                              None)
                if victim is None:
                    break
                _unlink_quietly(_TRANSCODE_CACHE.pop(victim))
            _log.info("stream proxy: transcoded → seekable FLAC (%d bytes); "
                      "cached as %s, serving range-aware", os.path.getsize(new_path), key)
    return new_path


async def _serve_transcoded_flac(key: str, plex_url: str, headers: dict | None = None,
                                 on_status=None):
    """Serve the cached, seekable FLAC for *key* via a range-aware FileResponse
    (Content-Length + Accept-Ranges + 206). Transcodes once on cache miss."""
    try:
        path = await _get_or_transcode(key, plex_url, headers, on_status=on_status)
    except HTTPException:
        raise
    except FileNotFoundError:
        _log.error("ffmpeg not found in PATH — cannot transcode %s", key)
        raise HTTPException(status_code=502, detail="Transcoder unavailable")
    except Exception as exc:
        # Log the stream KEY and the exception CLASS only: ``plex_url`` carries
        # X-Plex-Token and an httpx error's text can quote the URL (2026-11-22
        # review; the class-only rule of app/plex/health.py and sources/registry.py).
        _log.warning("stream proxy: transcode failed for %s: %s", key, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Transcode failed")
    return FileResponse(path, media_type="audio/flac")


# ── Cast flow-mode stream (2026-07-11 supervisor plan U9) ─────────────────────
# The api→output import direction is the allowed one (app/transcode.py's
# layering rule forbids only the reverse); the flow ENGINE lives in
# app/output/flow.py and this route is its single HTTP consumer surface.
from app.output import flow as output_flow  # noqa: E402


async def _primed_flow_body(first: bytes, rest):
    """The flow response body: the primed first chunk, then the bound
    generator (``itertools.chain`` shape). The finally closes ``rest``
    deterministically whenever this wrapper starts; if Starlette abandons
    the wrapper UNSTARTED (instant disconnect), dropping it releases the
    only reference to ``rest`` — which IS started (suspended at a yield),
    so asyncio's async-generator finalization runs its binding-release
    finally promptly."""
    try:
        yield first
        async for chunk in rest:
            yield chunk
    finally:
        await rest.aclose()


@router.get("/api/stream/flow/{session_id}")
async def stream_flow(session_id: str, request: Request):
    """Serve the continuous flow-mode stream for the active flow session.

    SINGLE-SESSION resource, entirely unlike the seekable per-track proxy
    above: exactly one consumer may be bound. A consumer disconnect arms the
    session's short grace timer, and a new GET within it RE-BINDS the same
    session mid-stream (Cast receivers re-request the media URL after
    transient hiccups — the stream resumes from the current encode position,
    never from zero). A second concurrent GET while a consumer is bound is
    rejected with 409 and never spawns a second stitcher.

    Auth posture: capability URL — deliberately NO ``is_authorized_stream_key``
    check on this route. ``session_id`` is an unguessable 128-bit token
    (``secrets.token_urlsafe(16)``) minted per flow session, and the id
    itself IS the credential: presenting it is the authorization, the same
    no-cookie posture as the per-track route's queue-authorized ``?key=``
    (renderers can't send cookies, so a bearer-style URL secret is the only
    workable scheme). A wrong or stale id 404s below having done no work,
    so unauthenticated probing costs one registry dict lookup — there is
    nothing an extra key check would reject earlier or more cheaply.

    Served chunked and Range-less (the Cast live-read pattern): any Range
    header is ignored and the response advertises ``Accept-Ranges: none`` —
    a flow stream has no byte-addressable past to seek into.

    The binding is PRIMED here rather than handed to Starlette cold:
    ``bind_consumer`` marks the single consumer bound synchronously, but
    only the generator body's finally releases it — and a never-STARTED
    async generator runs no body and no finally, so a client that dropped
    before Starlette's first ``__anext__`` would strand the binding forever
    (every receiver re-request 409s, with the recovery grace armed only in
    that same finally). Awaiting the first chunk in the route guarantees the
    generator is started, and a started generator's finally IS guaranteed —
    cancellation mid-priming, ``aclose``, and GC finalization all run it.
    No await separates the conflict check from the bind, so two rapid GETs
    still resolve to exactly one 200 and one 409.
    """
    del request  # Range-less by design; the request carries nothing we honor
    session = output_flow.get_flow_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="No active flow session")
    headers = {"Accept-Ranges": "none", "Cache-Control": "no-store"}
    try:
        body = session.bind_consumer()
    except output_flow.FlowConsumerConflict:
        raise HTTPException(
            status_code=409, detail="Flow stream already bound to a consumer")
    try:
        first = await body.__anext__()  # the priming read (see docstring)
    except StopAsyncIteration:
        # Ended-and-drained session: nothing left to stream. The priming ran
        # the generator to completion, finally included — nothing to release.
        return Response(b"", media_type=session.content_type, headers=headers)
    return StreamingResponse(
        _primed_flow_body(first, body),
        media_type=session.content_type,
        headers=headers,
    )


# ── Cast/DLNA radio transcode-proxy stream (radio plan U5) ────────────────────
# Same api→output import direction as the flow route: the radio transcode-proxy
# ENGINE lives in app/radio/stream.py and this route is its single HTTP consumer
# surface. GStreamer-direct and AirPlay do NOT use this route — they connect to
# the SSRF-validated final URL directly, host-side.
from app.radio import stream as radio_stream  # noqa: E402


async def _primed_radio_body(first: bytes, rest):
    """The radio response body: the primed first chunk, then the bound generator
    (identical priming discipline to ``_primed_flow_body`` — a never-started
    generator would strand the single-consumer binding)."""
    try:
        yield first
        async for chunk in rest:
            yield chunk
    finally:
        await rest.aclose()


@router.get("/api/radio/stream/{session_id}")
async def stream_radio(session_id: str, request: Request):
    """Serve the endless, Range-less radio transcode-proxy stream for the active
    radio session (Cast/DLNA only).

    Auth posture: **capability URL (SEC-001)** — deliberately NO
    ``is_authorized_stream_key`` check. ``session_id`` is an unguessable 128-bit
    token (``secrets.token_urlsafe(16)``) minted per radio station start; the id
    itself IS the credential, exactly like the flow route. A wrong or stale id
    404s below **having done NO upstream work** — the lookup is one registry read,
    so this is never an open proxy, and a station switch/stop invalidates the id so
    a stale device can't re-bind onto a new station.

    Served chunked and Range-less (the Cast/DLNA live-read pattern): any Range
    header is ignored and the response advertises ``Accept-Ranges: none`` — a live
    radio stream has no byte-addressable past to seek into. Reconnect-on-drop
    happens on the INGEST side (the session respawns ffmpeg from "now", never a
    byte-offset resume) — the consumer just keeps reading the same session.

    SINGLE-CONSUMER: exactly one consumer may be bound. A disconnect arms a grace
    timer and a re-GET within it re-binds the SAME session mid-stream (Cast
    receivers re-request after transient hiccups); a second concurrent GET while a
    consumer is bound is rejected with 409. The binding is PRIMED here (first
    ``__anext__`` awaited in the route) so a client that drops before Starlette's
    first read can't strand the binding — identical to the flow route.
    """
    del request  # Range-less by design; the request carries nothing we honor
    session = radio_stream.get_radio_stream(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="No active radio session")
    headers = {"Accept-Ranges": "none", "Cache-Control": "no-store"}
    try:
        body = session.bind_consumer()
    except radio_stream.RadioConsumerConflict:
        raise HTTPException(
            status_code=409, detail="Radio stream already bound to a consumer")
    try:
        first = await body.__anext__()  # the priming read (see docstring)
    except StopAsyncIteration:
        return Response(b"", media_type=session.content_type, headers=headers)
    return StreamingResponse(
        _primed_radio_body(first, body),
        media_type=session.content_type,
        headers=headers,
    )
