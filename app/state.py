"""App-wide singletons: QueueEngine, OutputRouter, backend instances, PlexClient."""

from __future__ import annotations

import asyncio
import errno
import json
import ipaddress
import logging
import os
import random
import socket
import time
import urllib.parse
from datetime import datetime, timezone

_log = logging.getLogger(__name__)

# Freshness window for the genre/credit caches (gentle-on-Plex, 2026-06-14
# plan U2/U3). A library rarely changes mid-party; an admin rescan force-
# refreshes regardless, so a long window is safe and keeps Jukeplox off a
# shared Plex server during normal browsing.
CACHE_TTL_S = 6 * 60 * 60
_MAX_CONSECUTIVE_FAILURES = 50
# Random-pick length band (2026-06-20 plan U3): when an admin min/max is set, how
# many random traversals to try for an in-band track before the never-dead-end
# last-resort unfiltered pick. Bounds Plex load; tunable, not a contract.
_SHUFFLE_BAND_TRIES = 25
# Popular Random candidate-resolution cap (2026-06-21 plan U4): how many distinct
# popular-track ids to try resolving (for a playable stream key) before giving up
# and letting the caller fall back to Full Random. Bounds Plex load per advance.
_POPULAR_RESOLVE_TRIES = 8
# Autofill re-roll cap under the plexplayer source lock (2026-08-04-002 plan
# U8): how many post-selection playability failures to re-roll through before
# giving up for the cycle (no pick + one debounced admin notice). Small by
# design — each roll is a whole-library selection; a pool with no Plex-playable
# track must not spin the advance path.
_AUTOFILL_PLEX_LOCK_TRIES = 4
# Sentinel for _shuffle_provider's optional band arg: distinguishes "not passed
# → fetch the admin band" (the Surprise Me floor's no-arg call) from an explicit
# (None, None) "no band" passed by the queue-end caller.
_UNSET = object()


def _log_task_exc(task: asyncio.Task) -> None:
    if not task.cancelled():
        exc = task.exception()
        if exc:
            _log.error("Background task raised: %s", exc, exc_info=exc)


def is_authorized_stream_key(key: str) -> bool:
    """Return True only if key matches a track Jukeplox loaded into the queue.

    Multi-source plan U9: a queued track may carry several holder keys (its holds
    snapshot), and play-time fallback can stream from any of them — so every
    holder key is authorized, not just the primary ``stream_key``."""
    items = list(queue_engine.queue) + list(queue_engine.history)
    if queue_engine.state.current:
        items.append(queue_engine.state.current)
    for item in items:
        if item.track.stream_key == key:
            return True
        for h in (getattr(item.track, "holds", None) or []):
            if h.get("key") == key:
                return True
    return False


from app.output import base as output_base
from app.output.router import OutputRouter
from app.output.direct import DirectAudioBackend
from app.output.chromecast import ChromecastBackend
from app.output.dlna import DlnaBackend
from app.output.airplay import AirPlayBackend
from app.output.plexplayer import PlexPlayerBackend, ServerInfo
from app.output.dacp import DacpServer
from app.queue.engine import QueueEngine
from app.lyrics.prefetch import schedule_prefetch

# ── core singletons ───────────────────────────────────────────────────────────

queue_engine = QueueEngine()
output_router = OutputRouter()

# Radio Mode session (radio plan U3) — the non-destructive takeover of the shared
# output for internet-radio playback. Exposed as a module-level singleton
# mirroring queue_engine/output_router. Its `active` flag backs radio_active()
# below, which gates _should_auto_start()/_do_advance() exactly like the outage
# hold does — so a station takeover keeps the (held) track queue inert without
# arming the outage reconnect machinery.
from app.radio.session import RadioSession  # noqa: E402  (after the singletons)

radio_session = RadioSession()


def radio_active() -> bool:
    """True while a radio station has taken over the shared output (the track
    queue is held for its lifetime). Mirrors ``output_hold_active()``: consulted
    by ``_should_auto_start()`` and ``_do_advance()`` so the held queue consumes
    ZERO items while a station plays, and lifted the moment radio stops (FE-1).
    A no-op (always False) when radio has never been activated."""
    return radio_session.is_active()


# ── playback idle stamp (2026-11-21 plex-health plan U4, KTD5) ───────────────
# "Idle is a stamp, not a predicate." ``playback_idle_since`` is the monotonic
# time playback LAST became idle — nothing playing, no paused item (the engine's
# distinct ``is_paused`` flag) and no radio station — or None while anything is
# live. It is re-evaluated on every engine transition (the single engine-event
# consumer in setup(); every transition reaches it through ``_emit``) and on
# every radio transition (the session state listener), so radio stopping with
# an empty queue stamps idle without an engine event. The deferred Plex
# rebuild runner (``app.plex.health``) consumes ``playback_idle_for()``; the
# existing ``is_playing`` flags say "now", this says "for how long".
playback_idle_since: float | None = None
_idle_clock = time.monotonic   # injectable for tests


def playback_idle_for() -> float | None:
    """Seconds since playback last became idle, or None while anything plays,
    is paused, or a radio station is active."""
    if playback_idle_since is None:
        return None
    return max(0.0, _idle_clock() - playback_idle_since)


def _update_idle_stamp() -> None:
    """Re-evaluate the idle stamp from the engine flags + radio. Sets the stamp
    once on the live→idle edge (a repeated idle evaluation keeps the original
    time) and clears it the moment anything starts."""
    global playback_idle_since
    st = queue_engine.state
    if st.is_playing or st.is_paused or radio_active():
        playback_idle_since = None
    elif playback_idle_since is None:
        playback_idle_since = _idle_clock()


# ── RadioStateEvent broadcast wiring (radio plan U7) ──────────────────────────
# The session is the single source of state/title truth; U7 broadcasts a
# RadioStateEvent {station, status, live_title} via broadcast_to_all on EVERY
# transition AND on each title change (identical for guest+admin, SG-05). The
# event data is read from the session snapshot (app.api.radio.radio_snapshot).
#
# Thread-marshaling (SG-04): the Direct free-title hook fires on a GLib bus
# thread, and a backend failed-hook can fire from a device/watcher thread — so
# the broadcast is always marshaled onto THIS captured event loop via
# run_coroutine_threadsafe (a plain create_task would fail off-loop). The loop is
# captured in setup(); a listener that fires before setup (shouldn't happen in
# the app) is dropped with a debug log rather than raising.
_radio_loop: asyncio.AbstractEventLoop | None = None


async def _do_broadcast_radio_state() -> None:
    """Broadcast the current RadioStateEvent to everyone (guest + admin, SG-05)."""
    from app.api.radio import radio_snapshot
    from app.events.bus import manager
    from app.events.types import RadioStateEvent
    snap = radio_snapshot()
    ev = RadioStateEvent(
        active=snap["active"],
        station=snap["station"],
        status=snap["status"],
        live_title=snap["live_title"],
    )
    try:
        await manager.broadcast_to_all(ev)
    except Exception:
        _log.warning("radio: RadioStateEvent broadcast failed", exc_info=True)


def _broadcast_radio_state() -> None:
    """Fire-and-forget RadioStateEvent broadcast, marshaled onto the app loop.

    Safe to call from any thread (Direct GLib bus, device/watcher threads) — it
    schedules the coroutine on the captured loop via run_coroutine_threadsafe.
    Called on session state transitions and title changes (the U7 listeners)."""
    loop = _radio_loop
    if loop is None:
        _log.debug("radio: broadcast requested before loop captured (dropped)")
        return
    if loop.is_closed():
        # F9: GLib/device-watcher threads can fire hooks after the loop is torn
        # down — run_coroutine_threadsafe on a closed loop raises. Drop quietly.
        _log.debug("radio: broadcast requested after loop closed (dropped)")
        return
    try:
        asyncio.run_coroutine_threadsafe(_do_broadcast_radio_state(), loop)
    except Exception:
        _log.debug("radio: scheduling RadioStateEvent broadcast failed",
                   exc_info=True)


def _on_radio_failed() -> None:
    """A backend reconnect-cap / proxy consumer-gone exhaustion fired (R12).

    Flip the session to the ``failed`` (offline) status and broadcast (F3).
    ``mark_failed()`` returns True when it actually transitioned — in that case it
    already notified the state listeners (which broadcast), so we must NOT
    broadcast again (no double-broadcast on the normal edge). When it returns
    False (already ``failed`` — e.g. a proxy consumer-gone firing after the
    backend already capped out), we direct-broadcast so the offline edge still
    reaches clients. Idempotent + no double-broadcast."""
    transitioned = radio_session.mark_failed()
    if not transitioned:
        _broadcast_radio_state()


def _register_radio_listeners() -> None:
    """Subscribe the U7 broadcast to the session's transition + title changes.

    Idempotent (add_*_listener dedups) so a re-setup() in tests doesn't stack
    listeners. Both a state transition and a title change emit a RadioStateEvent
    (DL-007 — the event carries the live_title)."""
    radio_session.add_state_listener(_broadcast_radio_state)
    # U4 idle stamp: a radio start clears it, a stop with nothing to resume
    # stamps it (the resume dispatch's engine events re-evaluate it anyway).
    radio_session.add_state_listener(_update_idle_stamp)
    # A title change is a lighter event, but the simplest correct thing (per the
    # plan) is to re-broadcast the full RadioStateEvent with the new live_title.
    radio_session.add_title_listener(lambda _title: _broadcast_radio_state())

# One instance per protocol — advance_cb wired in setup()
direct_backend: DirectAudioBackend | None = None
chromecast_backend: ChromecastBackend | None = None
dlna_backend: DlnaBackend | None = None
airplay_backend: AirPlayBackend | None = None
plexplayer_backend: PlexPlayerBackend | None = None

# DACP HTTP server for speaker-initiated AirPlay volume callbacks. One per
# process; created and started in setup(), injected into airplay_backend.
dacp_server: DacpServer | None = None

# The ONE shared AsyncZeroconf, created in setup() and bound to UDP 5353
# (2026-06-15 passive-discovery plan U5). Under host networking it binds
# alongside a host avahi via SO_REUSEPORT (the primary, expected path). Both
# in-process discovery sources read it: Chromecast's CastBrowser via
# chromecast_backend._shared_zconf, and the AirPlay/generic browser via
# app.output.mdns_zeroconf (the watcher passes this instance). None only when
# python-zeroconf is unavailable or the 5353 bind raised EADDRINUSE (degraded
# state, surfaced by U6). The DACP server publishes its _dacp._tcp instance
# through the same handle, so 5353 is never bound twice.
shared_aiozc = None

# ── mDNS discovery status ─────────────────────────────────────────────────────
# True when the shared AsyncZeroconf could not bind UDP 5353 at startup
# (EADDRINUSE — a host avahi holds the port and we are not on host networking).
# In that state there is no in-process discovery source; the U6 degraded banner
# tells the operator to run with --network host. (The avahi/D-Bus fallback and
# its _dbus_* flags were retired in plan U7.)
_mdns_port_unavailable: bool = False

# ── PlexClient factory ────────────────────────────────────────────────────────

_plex_client = None
_plex_client_lock = asyncio.Lock()


async def get_plex_client():
    """Return the SourceRegistry of connected media sources, or None when none.

    Retained under the name ``get_plex_client`` for call-site and test-patch
    continuity during the multi-source transition (U3); ``get_source_registry``
    is the source-neutral alias new code should use. Plex servers register as
    ``PlexSource`` providers; future Jellyfin/local sources register the same way.
    Returns None when no source is configured (callers already degrade on None),
    so a zero-source install starts and stays safe.
    """
    global _plex_client
    if _plex_client is not None:
        return _plex_client
    async with _plex_client_lock:
        if _plex_client is not None:
            return _plex_client
        from app import database
        from app.plex.client import PlexClient
        from app.sources.plex import PlexSource
        from app.sources.registry import SourceRegistry
        sources = []
        servers = await database.get_plex_servers()
        if servers:
            sources = [
                PlexSource(PlexClient(
                    server_url=s["server_url"],
                    token=s["token"],
                    client_id=s["client_id"],
                    machine_id=s["machine_id"],
                    server_name=s.get("name", ""),
                    owner=s.get("owner", ""),
                ))
                for s in servers
            ]
        else:
            # Backward-compat: legacy single-server config (machine_id "").
            cfg = await database.get_plex_config()
            if cfg:
                sources = [PlexSource(
                    PlexClient(cfg["server_url"], cfg["token"], cfg["client_id"]),
                    source_id="",
                )]
        # Jellyfin sources (U10): additive — appended AFTER Plex so the native
        # Plex pipeline stays primary (lower scan priority index). The loop is
        # empty on a Plex-only install, so the registry is byte-identical there
        # (AE6); a Jellyfin-only install still builds a registry. Connecting a
        # non-Plex source is what flips the catalog floor on (guest._catalog_active
        # keys on source_type, not source count).
        jellyfin = await database.get_jellyfin_sources()
        if jellyfin:
            from app.sources.jellyfin import JellyfinSource
            sources += [
                JellyfinSource(
                    server_url=j["server_url"], token=j["token"], user_id=j["user_id"],
                    source_id=j["source_id"], server_name=j["name"], device_id=j["device_id"],
                )
                for j in jellyfin
            ]
        # Local-files sources (U11): same additive/gated posture as Jellyfin —
        # appended after Plex/Jellyfin, empty loop on installs without one, so a
        # Plex-only registry stays byte-identical (AE6). A connected local source
        # is non-Plex, so it flips the catalog floor on (guest._catalog_active).
        local = await database.get_local_sources()
        if local:
            from app.sources.local import LocalSource
            sources += [
                LocalSource(
                    root_dir=l["root_dir"], source_id=l["source_id"], server_name=l["name"],
                )
                for l in local
            ]
        # Subsonic sources (2026-08-10-003 U4): same additive/gated posture — the
        # loop is empty on installs without one, so a Plex-only registry stays
        # byte-identical (AE6). token = the sealed-at-rest secret (opened by
        # get_subsonic_sources); server_url is credential-free. auth_mode
        # ('apikey' | 'token', 2026-08-11-003) is read from the DB — NO network
        # probe here, so the registry build stays offline and cheap.
        subsonic = await database.get_subsonic_sources()
        if subsonic:
            from app.sources.subsonic import SubsonicSource
            sources += [
                SubsonicSource(
                    server_url=s["server_url"], api_key=s["token"], username=s["user"],
                    source_id=s["source_id"], server_name=s["name"],
                    auth_mode=s.get("auth_mode", "apikey"),
                )
                for s in subsonic
            ]
        # Emby sources (2026-08-10-003 U4): additive/gated like Jellyfin — empty
        # loop keeps a Plex-only registry byte-identical (AE6). EmbySource is a
        # JellyfinSource variant, so it takes the same constructor params.
        emby = await database.get_emby_sources()
        if emby:
            from app.sources.emby import EmbySource
            sources += [
                EmbySource(
                    server_url=e["server_url"], token=e["token"], user_id=e["user_id"],
                    source_id=e["source_id"], server_name=e["name"], device_id=e["device_id"],
                )
                for e in emby
            ]
        if sources:
            _plex_client = SourceRegistry(sources)
        return _plex_client


def invalidate_plex_client() -> None:
    global _plex_client, _ondeck, _ondeck_gen
    _plex_client = None
    # The serving path is derived from live registry membership and the album
    # answer embeds the ranked server order, so both move here -- and this is
    # reached by the Plex connect/poll flow, which fires no library-change
    # signal at all.
    trigger_prepared_browse_rebuild()
    from app.api import guest as _guest_api
    _guest_api._enabled_libs_cache = None
    # Bump the refresh generation so an in-flight enabled-libraries refresh that
    # started before this reconfiguration drops its now-stale result instead of
    # writing it back over the cache we just cleared (2026-07-18 review).
    _guest_api._enabled_libs_gen += 1
    # Selection inputs (server / library set) changed → drop any on-deck pick.
    # Sync best-effort clear + gen bump; an in-flight warm sees the bumped gen
    # under the lock and discards its result (2026-06-21 plan U4).
    _ondeck = None
    _ondeck_gen += 1


# Source-neutral aliases (U3): new code should prefer these names. The legacy
# ``get_plex_client`` / ``invalidate_plex_client`` names are retained above as the
# call-site and test-patch surface during the multi-source transition.
get_source_registry = get_plex_client
invalidate_source_registry = invalidate_plex_client


# ── plexplayer backend wiring (2026-08-04-002 plan U3) ────────────────────────
# The five injection points PlexPlayerBackend documents (its module
# docstring is the contract): advance_cb plus the four resolvers below.
# Every async resolver reads the CURRENT source registry through
# get_plex_client() — fresh per call, never caching a client instance, so
# invalidate_plex_client() (source add/remove/re-auth) takes effect on the
# very next dispatch/sweep.


# ── persisted-selection mirror + gate truth (2026-08-04-002 plan U4) ──────────

# In-memory mirror of the PERSISTED ``output_backend_type`` setting: seeded at
# startup from the DB, updated by activate_backend at the exact point it writes
# the setting (a failed switch raises before either changes). Exists so SYNC
# call sites — ``_holder_keys`` (the R9 dispatch filter) and the guest-lean
# ``session_snapshot()`` — can read the selection truth without a DB round-trip.
_selected_output_backend: str = "direct"

# The other two thirds of the same mirror (2026-09-01 plan U1). Same seeding
# point, same update point, same reason: the idle re-attach coordinator's
# ownership predicate and the watcher's purge exemption are both SYNC and both
# need "which device did the admin choose, and what was it called".
#
# LOUD WARNING, and it is a DIFFERENT warning from output_requires_plex()'s:
# the watcher already has ``_default_active_key``, which reads
# ``output_router.active`` — the device currently ATTACHED. That is the wrong
# signal for anything this mirror serves, by definition: the device the idle
# re-attach feature cares about is selected and NOT attached (it is asleep).
# Do not "simplify" these away by pointing them at the router.
#
# The NAME is persisted because AirPlay identity is name-based — its device_id
# is ``host:port``, so the id alone cannot survive a DHCP lease change. Without
# a stored name there is nothing to verify a returning AirPlay device against.
_selected_output_device: str = "default"
_selected_output_device_name: str = ""


def selected_output_key() -> tuple[str, str]:
    """The admin's chosen output as a ``(backend_type, device_id)`` key.

    Sync by design — the watcher's purge-arming path cannot await a DB read.
    See the mirror's warning above for why this is not the router's active
    device."""
    return (_selected_output_backend, _selected_output_device)


def selected_output_name() -> str:
    """Display name of the chosen output, or "" when the backend supplied
    none. Empty is never a wildcard: the identity predicate treats it as
    unverifiable rather than as "matches anything"."""
    return _selected_output_device_name


def _resolve_device_name(backend_type: str, device_id: str) -> str:
    """Best-effort display name for a device being selected, read from the
    watcher registry (where discovery just put it).

    Resolved at Apply time rather than taken as a parameter because the admin
    API sends only backend + id, and the registry is the one place that
    already holds the label the picker showed. Returns "" when the watcher is
    absent or the device is not in the registry — a selection with no
    resolvable name simply cannot use name-based identity verification, which
    is the correct degradation rather than an error."""
    try:
        from app.output import watcher as watcher_mod
        w = watcher_mod.get_watcher()
        if w is None:
            return ""
        entry = w.registry.get((backend_type, device_id))
        if entry is None:
            return ""
        return getattr(entry.device, "name", "") or ""
    except Exception:
        _log.debug("could not resolve display name for %s/%s",
                   backend_type, device_id, exc_info=True)
        return ""


def output_requires_plex() -> bool:
    """Gate truth for every playability-dependent gate (plan U4; U5 enqueue
    rejection, U6 stranded confirm, U8 auto-selection filter, and the
    ``source_lock`` broadcast all key off THIS).

    LOUD WARNING — this deliberately reads the persisted-selection mirror
    (``output_backend_type``, written immediately by ``activate_backend``),
    NOT ``output_router.active`` or ``_backend_type_of(...)``: the router's
    swap is deferred under a mid-play switch (the old backend finishes the
    current track), so router-derived truth would lag the admin's decision
    and let guests queue soon-to-be-stranded tracks during the gap. Do not
    "fix" a gate by pointing it at the router."""
    return _selected_output_backend == "plexplayer"


# U8 auto-selection give-up notice debounce (2026-08-04-002 plan U8): at most
# ONE admin notice per lock session. Reset wherever the persisted selection is
# (re)written — activate_backend and the startup restore — so re-selecting an
# output re-arms exactly one fresh notice, while a queue that sits empty across
# many autofill cycles never toasts the admin per cycle.
_plex_lock_notice_sent: bool = False


async def plex_lock_enabled_ids(*, assume_lock: bool = False) -> set | None:
    """THE single source-lock gate entry (review fix S-1): the U8
    auto-selection gate, the U5 enqueue gate (``guest._plex_playable_ids``
    opens with this), and the U6 stranded pre-check all resolve their
    inert-vs-active decision here, ONCE per request/cycle — never per
    candidate.

    ``None`` ⇒ gate inert: a non-plexplayer backend is selected (skipped
    under ``assume_lock=True`` — the U6 switch-time pre-check evaluates a
    TARGET backend before the selection persists), or the native all-Plex
    path is active, where every candidate is Plex-backed by construction.
    Otherwise the enabled Plex source-id set — possibly EMPTY (plexplayer
    selected but every Plex source vetoed), which correctly makes nothing
    playable."""
    if not assume_lock and not output_requires_plex():
        return None
    if not await catalog_active():
        return None
    return await plex_enabled_source_ids()


async def plex_enabled_source_ids() -> set:
    """The source_ids that qualify a holder as Plex-playable (2026-08-04-002
    plan U4): sources of TYPE "plex" in the live registry, minus the
    Libraries-panel whole-source veto — delegating to
    ``_plexplayer_enabled_sources`` below, the one "enabled Plex sources"
    read (async, fresh, never cached), so the plex_held flag and the
    plexplayer backend's own resolvers can never disagree about eligibility.
    Empty when no registry / no Plex sources — every holder then fails the
    predicate. getattr-tolerant: test registries/stubs may omit
    ``source_id``; an id-less source can hold nothing anyway. (Moved here
    from catalog.views by review fix S-1 — it always was a pure delegation
    to this module.)"""
    ids = {getattr(s, "source_id", None)
           for s in await _plexplayer_enabled_sources()}
    ids.discard(None)
    return ids


async def notify_plex_lock_giveup() -> None:
    """Admin notice for the U8 empty-filtered-pool give-up: auto-selection
    found no Plex-playable track for the selected output, so the queue simply
    doesn't refill. Rides the U6 notice vehicle (``OutputChangedEvent`` with
    ``backend_type="error"`` → admin toast), debounced to once per lock
    session via ``_plex_lock_notice_sent``. Best-effort: a broadcast failure
    is logged, never raised into the advance/surprise path."""
    global _plex_lock_notice_sent
    if _plex_lock_notice_sent:
        return
    _plex_lock_notice_sent = True
    from app.events.bus import notify_admin_error
    await notify_admin_error(
        "Autofill paused — no Plex-playable tracks for this output")


# Sync mirror of the disabled_sources veto for ``_holder_keys`` (which is sync
# by contract — see its tests). Seeded at startup and refreshed by every
# ``_plexplayer_enabled_sources()`` read (dispatch resolvers + watcher sweeps),
# so it trails the async truth by at most one sweep/dispatch. Staleness is
# safe: ``_plexplayer_server_info_resolver`` re-checks eligibility per dispatch
# and consumes a stale holder as a track-level failure.
_disabled_sources_sync: set = set()


def _plexplayer_source_ids_sync() -> set:
    """Sync view of the enabled Plex source ids for the R9 dispatch filter:
    the registry module global read synchronously (the Companion client
    factory's established pattern — see activate_backend), typed via each
    source's ``source_type``, minus the disabled-sources mirror. Empty when
    the registry hasn't been built — under plexplayer that also means no
    dispatch can resolve, so an empty filter result is already the truth."""
    registry = _plex_client
    if registry is None:
        return set()
    return {s.source_id for s in getattr(registry, "sources", [])
            if getattr(s, "source_type", "") == "plex"
            and s.source_id not in _disabled_sources_sync}


async def _plexplayer_enabled_sources() -> list:
    """Enabled Plex sources from the current registry: type == "plex" minus
    the Libraries-panel whole-source veto (disabled_sources). Empty when no
    registry/no Plex sources — callers degrade (no players, no server)."""
    global _disabled_sources_sync
    registry = await get_plex_client()
    if registry is None:
        return []
    # The same isinstance guard catalog_active() applies: a non-registry
    # object (legacy single-client test double) has no real source list —
    # degrade to [] BEFORE any DB read (the U4 read-time predicate routes
    # payload requests through here, so this must never require a DB).
    sources = getattr(registry, "sources", None)
    if not isinstance(sources, list):
        return []
    from app import database
    try:
        disabled = set(await database.get_disabled_sources())
        # Keep the sync mirror current for _holder_keys (plan U4) — every
        # async read refreshes it, so the mirror rides the sweep/dispatch
        # cadence without its own plumbing.
        _disabled_sources_sync = disabled
    except Exception:
        _log.warning("plexplayer wiring: disabled_sources read failed — "
                     "treating all sources as enabled", exc_info=True)
        disabled = set()
    # getattr on source_id: registry sources always carry it, but stub
    # registries route through here too — an id-less source must degrade,
    # not raise (its holders can't match).
    return [s for s in sources
            if getattr(s, "source_type", "") == "plex"
            and getattr(s, "source_id", None) not in disabled]


def _plexplayer_rating_key_from_member(member_tail: str) -> str | None:
    """The rating key a prefix-stripped alias member carries, or None when
    the member is not metadata-shaped. Alias members for a Plex-held track
    are the compound local_key ``{machine_id}:{ratingKey}`` (catalog
    scan.py: ``local_key = t.id`` via PlexClient._make_id), so the stripped
    tail is the bare ratingKey. Any path shape (part-paths, other provider
    keys) is skipped — no producer emits ``/library/metadata/`` members
    (S-6: the old tolerance branch was dead)."""
    if not member_tail or member_tail.startswith("/"):
        return None
    return member_tail              # bare ratingKey (the _make_id shape)


async def _plexplayer_rating_key_resolver(
    server_machine_id: str, holder_key_part: str, track,
) -> str | None:
    """Recover the rating key for a part-path holder key on one server via
    the durable alias table: track id → catalog identity →
    get_aliases_for_identity("track", …) → the member with the matching
    ``{machine_id}:`` prefix, stripped. Native path (no catalog identity):
    prefix-match ``track.id`` directly. None on no match — the backend
    raises HolderResolutionError and the holder is consumed (track-level,
    never an outage). Resolved LIVE per dispatch, never snapshotted, so
    rescans that re-key a server's library are picked up immediately."""
    from app.catalog import identity as catalog_identity
    from app.catalog import store as catalog_store
    prefix = f"{server_machine_id}:"
    track_id = str(getattr(track, "id", "") or "")
    identity = None
    if track_id:
        try:
            identity = await catalog_identity.identity_for_track_id(track_id)
        except Exception:
            _log.warning("plexplayer: identity lookup failed for %r",
                         track_id, exc_info=True)
    if identity:
        try:
            aliases = await catalog_store.get_aliases_for_identity(
                "track", identity)
        except Exception:
            _log.warning("plexplayer: alias lookup failed for identity %r",
                         identity, exc_info=True)
            aliases = []
        for member in aliases:
            if not member.startswith(prefix):
                continue
            rating_key = _plexplayer_rating_key_from_member(
                member[len(prefix):])
            if rating_key:
                return rating_key
    # Native single-Plex path: the track id IS the compound rating key.
    if track_id.startswith(prefix):
        return _plexplayer_rating_key_from_member(track_id[len(prefix):])
    return None


async def _plexplayer_server_info_resolver(machine_id: str) -> ServerInfo | None:
    """Dispatch-time server binding for createPlayQueue params: the enabled
    Plex source whose source_id == the holder's machine id (PlexSource keys
    its namespace on the server machine_id). The address handed to the
    player is the reachability-probed server_url from auth discovery
    (plex-owned-server-local-url lesson). None → the backend consumes the
    holder as a track-level failure."""
    from app.plex import companion
    for src in await _plexplayer_enabled_sources():
        if src.source_id != machine_id:
            continue
        client = src.client
        protocol, address, port = companion.server_coordinates(
            client.server_url)
        if not address:
            _log.warning("plexplayer: source %s has no parseable server "
                         "address (%r)", machine_id, client.server_url)
            return None
        return ServerInfo(machine_id=machine_id, protocol=protocol,
                          address=address, port=port)
    return None


async def _plexplayer_clients_source() -> list:
    """The merged ``GET /clients`` sweep across enabled Plex sources:
    concurrent legs (dead-server lesson: gather with return_exceptions,
    connect=5 rides the companion client), every per-leg failure logged,
    merged/deduped by player machineIdentifier (first server wins — the
    two-server dedupe), PLUS a GDM broadcast probe leg filling the blind
    spot of a GDM-deaf PMS (TrueNAS-app / bridge-network installs whose
    /clients never learns LAN players — the Caldera-on-Banana case).
    Raises ONLY when every server leg of a non-empty fan-out failed AND
    GDM heard nothing: that is "no scan data", and the watcher sweep must
    leave its registry untouched (sweep_devices contract) instead of
    grace-flipping known players over a server outage. Partial results are
    real data — players seen only by a dead server age out through normal
    grace. Capability filtering (playqueues-creation) stays in the
    backend's sweep_devices — the single eligibility gate."""
    from app.plex import companion as companion_mod
    from app.plex.companion import PmsCompanionClient
    sources = await _plexplayer_enabled_sources()
    if not sources:
        return []

    async def _leg(src):
        pms = PmsCompanionClient.from_plex_client(src.client)
        try:
            return await pms.get_clients()
        finally:
            try:
                await pms.aclose()
            except Exception:
                pass

    results = await asyncio.gather(*(_leg(s) for s in sources),
                                   return_exceptions=True)
    merged: list = []
    seen: set[str] = set()
    failures = 0
    for src, res in zip(sources, results):
        if isinstance(res, BaseException):
            failures += 1
            _log.warning("plexplayer /clients sweep leg failed for source "
                         "%s: %s", src.source_id, res)
            continue
        for player in res:
            if player.machine_identifier in seen:
                continue
            seen.add(player.machine_identifier)
            merged.append(player)
    # GDM leg: server entries win the dedupe; a raising probe is fail-soft
    # (must never sink healthy /clients data).
    try:
        gdm_players = await companion_mod.gdm_probe_players()
    except Exception as exc:
        _log.warning("plexplayer GDM probe leg failed: %s", exc)
        gdm_players = []
    for player in gdm_players:
        if player.machine_identifier in seen:
            continue
        seen.add(player.machine_identifier)
        merged.append(player)
    if failures == len(sources) and not merged:
        raise RuntimeError(
            f"plexplayer /clients sweep: all {failures} Plex server(s) "
            "unreachable and no GDM replies — no scan data")
    return merged


async def _plexplayer_pms_factory(machine_id: str):
    """Per-server PMS Companion client for the U7 play-queue window ops
    (gapless-arm append / revoke delete / window read): the enabled Plex
    source whose source_id == the server machine id, built FRESH per call
    (never cached across invalidate_plex_client) — the backend closes it
    after each op. None → no enabled source for that server (the backend
    declines arming)."""
    from app.plex.companion import PmsCompanionClient
    for src in await _plexplayer_enabled_sources():
        if src.source_id == machine_id:
            return PmsCompanionClient.from_plex_client(src.client)
    return None


def _plexplayer_is_current() -> bool:
    """Is the plexplayer backend still the router's active-or-pending
    backend? (Review fix PLX-2.) The backend consults this before any
    ``notify_outage`` so a RETIRED instance — switched away from while
    paused/idle — can never plant a phantom outage in the NEW backend's
    session. Reads the module global live (setup() rebinds it)."""
    b = plexplayer_backend
    return b is not None and (output_router.active is b
                              or output_router.effective_backend() is b)


def _plexplayer_client_factory(host: str, port: int, player_machine_id: str):
    """Per-player Companion client with the app's controller identity
    (client_id) and account token. Sync by contract (called from
    set_device), so it reads the ALREADY-BUILT registry module global — the
    plexplayer activation/startup-reconnect paths await get_plex_client()
    first to guarantee it. The token/client id come from the FIRST Plex
    source (the primary): player commands ride the account credential, and
    per-SERVER token selection at dispatch time is
    _plexplayer_server_info_resolver's job, not this factory's."""
    from app.output.base import DeviceNotReadyError
    from app.plex.companion import CompanionPlayerClient
    sources = [s for s in getattr(_plex_client, "sources", None) or []
               if getattr(s, "source_type", "") == "plex"]
    if not sources:
        raise DeviceNotReadyError(
            "no Plex source configured — cannot control a Plex player")
    client = sources[0].client
    return CompanionPlayerClient(
        host, port,
        target_machine_id=player_machine_id,
        controller_id=client.client_id,
        token=client.token,
    )


# ── playback advance ──────────────────────────────────────────────────────────

_auto_advance_pending = False
_advance_lock = asyncio.Lock()  # guards against concurrent EOS + skip advancing
# Monotonic counter: incremented by skip so pending EOS _do_advance tasks bail when they
# see the generation changed between their lock-check and lock-acquisition.
_advance_gen: int = 0


def advance_lock() -> asyncio.Lock:
    """The advance serialization lock — the public read for out-of-module
    consumers (the output-session supervisor's boundary/resume paths). Reads
    the module attribute live, so tests that monkeypatch ``_advance_lock``
    keep working unchanged."""
    return _advance_lock


def advance_gen() -> int:
    """The current advance generation (see ``_advance_gen``) — the public
    read for out-of-module consumers. Capture before taking the lock; a
    mismatch after acquisition means a skip superseded the caller."""
    return _advance_gen
# Closing Time mode (2026-06-24 plan U2): True between a trigger-song freeze and
# the admin's resume. In-memory only — a restart while frozen resets it (the
# party is over anyway, and the next trigger play re-arms). Gates the idle
# auto-start so the freeze isn't immediately undone (_should_auto_start).
_closing_active: bool = False
# The active send-off message, mirrored here on freeze so the now-playing/status
# snapshots can render the banner for a late-joining client without a DB read or
# drifting from what was broadcast. Empty when not frozen.
_closing_message: str = ""

# ── gapless playback toggle (2026-07-11 supervisor plan U5) ───────────────────
# Live-applied module flag following the queue_end_behavior triad: persisted
# under "gapless_enabled" ("1"/"0", default OFF), restored in setup(), and
# flipped by POST /admin/settings without a restart. NO playback path consults
# it yet — U6+ (arming lifecycle, per-backend gapless) are the consumers; with
# the toggle off, playback is byte-identical to today by construction.
_gapless_enabled: bool = False
# Arming-generation counter (U6 hook point): bumped on every effective toggle
# flip so U6's device-side arming lifecycle can key revocation off it — an
# armed next must never outlive the toggle state that armed it. Mirrors the
# _ondeck_gen / _advance_gen stale-guard shape (capture at arm time, compare
# later; mismatch = stale). U5 only guarantees the bump is observable; U6
# builds the real arm/revoke lifecycle on top.
_arming_gen: int = 0


def gapless_enabled() -> bool:
    """Live gapless toggle (plan U5). Decision-time read for U6+'s arming and
    per-backend gapless paths — restored from settings at startup, updated by
    the settings POST; never a DB read on the hot path."""
    return _gapless_enabled


def arming_gen() -> int:
    """Current arming generation (U6 revocation hook). Consumers capture the
    value at arm time; a later mismatch means the gapless toggle flipped and
    the armed next is stale (must revoke)."""
    return _arming_gen


def set_gapless_enabled(value: bool) -> None:
    """Live-apply the gapless toggle (settings POST + setup() restore). A real
    flip bumps the arming generation so a device-side armed next (U6) is
    invalidated; a same-value write is a no-op — no revoke churn. The flip
    also fires the arming reconcile directly (U6): a mid-track OFF must
    revoke NOW, not at the next queue event, and an ON flip arms the
    already-warmed effective next."""
    global _gapless_enabled, _arming_gen
    if value != _gapless_enabled:
        _gapless_enabled = value
        _arming_gen += 1
        trigger_arming_eval()

# ── random auto-fill pre-buffer ("on-deck"; 2026-06-21 plan U1/U2) ────────────
# One pre-selected next random track, warmed in the background while the current
# track plays so the next random auto-fill is instant instead of paying the
# whole-library selection lag. It lives OUTSIDE the queue engine, so it can never
# appear in a queue broadcast — invisibility (R5) is structural. Consumed in
# _auto_fill_provider; warmed / invalidated via the event hub. _ondeck_gen is
# bumped on every consume/invalidate so a warm that finishes AFTER an
# invalidation discards its now-stale result (mirrors _advance_gen).
_ondeck = None                     # type: Track | None   # the buffered track, or None
_ondeck_warming: bool = False      # single-flight guard for the warm task
_ondeck_gen: int = 0               # bumped on consume/invalidate; stale-warm guard
_ondeck_lock = asyncio.Lock()      # guards slot read / clear / install


async def _on_dacp_volume_change(session, value: float, absolute: bool) -> None:
    """Bridge DACP server callbacks into the WebSocket event bus.

    Called by app/output/dacp.py when an AirPlay receiver pushes a hardware
    volume change. Applies the echo-guard window so server-initiated writes
    don't echo back as fake external changes, then routes through
    set_volume() so the new level persists to settings (vol:airplay:<id>)
    and survives restarts — without going through set_volume the level
    would only live in self._volume and disappear on the next boot.

    Echo-guard suppression must happen here, NOT inside set_volume:
    set_volume stamps _vol_last_set itself, so calling it always renews
    the window. We only want to skip the call when the incoming change
    IS the echo of our own write.
    """
    if airplay_backend is None:
        return
    from app.output.base import echo_guard_active
    if echo_guard_active(airplay_backend._vol_last_set):
        return  # this is our own write echoing back from the speaker
    if absolute:
        new_level = max(0.0, min(1.0, value))
    else:
        new_level = max(0.0, min(1.0, airplay_backend._volume + value))
    # set_volume persists to settings and writes VOLUME= to cliap2 over the
    # command pipe (a no-op if no session is active). We also broadcast the
    # event so the admin UI updates immediately — set_volume itself does
    # not broadcast (it's the receiving end of slider drags, not the
    # source of external events).
    await airplay_backend.set_volume(new_level)
    from app.events.bus import manager
    from app.events.types import VolumeChangedEvent
    try:
        await manager.broadcast_to_admins(VolumeChangedEvent(level=new_level))
    except Exception:
        _log.warning("DACP: VolumeChangedEvent broadcast failed", exc_info=True)


async def catalog_active() -> bool:
    """True when a non-Plex source is connected, so source-neutral paths (random,
    Surprise Me, genres) serve the merged catalog floor instead of Plex's native
    pipeline (plan U8/U13).

    Mirrors ``guest._catalog_active`` (which delegates here) — gated on source
    TYPE, not count: an all-Plex registry stays native regardless of how many
    servers it spans (AE6 parity), and the floor takes over the moment any
    Jellyfin/local source joins. Defensive: only a real registry exposing a
    ``sources`` list can activate it — any other client shape (mocks, a legacy
    single client) reads as native."""
    reg = await get_plex_client()
    srcs = getattr(reg, "sources", None)
    if not isinstance(srcs, list) or not srcs:
        return False
    return any(getattr(s, "source_type", "plex") != "plex" for s in srcs)


async def _annotate_queue_event(ev) -> None:
    """Stamp ``plex_held`` onto a QueueChangedEvent's queue + history rows
    BEFORE broadcast (2026-08-04-002 plexplayer plan U5).

    Queue re-renders paint straight from the WS payload, never a refetch
    (the ``QueueItem.added_at`` receipt contract), so the U4 per-row flag
    must ride the push or a queue mutation would strip the gray-out until
    the next GET. Delegates to the API layer's annotator — the ONE
    resolution path (identity-mode: one bulk holds read for queue + history
    combined, exactly like the queue GETs). Fail-open by design: an
    annotate failure (catalog mid-rebuild, DB closed in tests) leaves the
    dataclass default True and never blocks the broadcast — the server
    enqueue gate, not the client dim, is the enforcement."""
    try:
        from app.api.guest import _annotate_plex_held
        items = list(ev.queue) + list(ev.history)
        if not items:
            return
        rows = [{"track_id": qi.track_id} for qi in items]
        await _annotate_plex_held(rows)
        for qi, r in zip(items, rows):
            qi.plex_held = bool(r.get("plex_held", True))
    except Exception:
        _log.debug("queue_changed: plex_held annotate failed (broadcasting "
                   "with fail-open defaults)", exc_info=True)


def _queue_event_item(item):
    """Serialize one engine QueueItem into the WS event shape (hoisted out
    of setup()'s _on_event closure so _broadcast_queue_changed is module-
    level and testable — review fix JFR-2)."""
    from app.events.types import QueueItem
    t = item.track
    return QueueItem(
        track_id=t.id,
        title=t.title,
        artist=t.artist,
        album=t.album,
        thumb=t.thumb,
        duration_ms=t.duration_ms,
        album_id=t.album_id,
        added_at=item.added_at,
        owner_token=getattr(item, "owner_token", None),
    )


# Review fix JFR-2: serializes queue_changed snapshot→annotate→broadcast.
# The annotate await between snapshot and broadcast let two overlapping
# mutations invert frames on the wire (older snapshot broadcast last), and
# queue re-renders paint straight from the push — a stale final frame stood
# until the next mutation.
_queue_broadcast_lock = asyncio.Lock()


async def _broadcast_queue_changed() -> None:
    """One queue_changed frame, serialized (JFR-2): the snapshot is taken
    INSIDE the lock, then annotated, then broadcast — so the last frame on
    the wire is always the newest queue state."""
    from app.events.bus import manager
    from app.events.types import QueueChangedEvent
    async with _queue_broadcast_lock:
        ev = QueueChangedEvent(
            queue=[_queue_event_item(i) for i in queue_engine.queue],
            history=[_queue_event_item(i) for i in queue_engine.history],
            is_locked=queue_engine.is_locked,
        )
        # plex_held on every pushed row (plan U5): queue re-renders paint
        # from this payload, not a refetch — see _annotate_queue_event.
        await _annotate_queue_event(ev)
        await manager.broadcast_to_all(ev)


async def _catalog_shuffle(min_ms, max_ms):
    """Whole-library random off the unified catalog — the source-neutral floor
    (plan U13), now an INDEXED single-row pick (2026-08-09 latency fix) rather
    than loading every catalog row per press.

    The catalog spans EVERY connected source, so this is the fast floor for
    all-Plex installs too — the old Plex artist→album→track traversal cost ~2.4s
    per draw and was re-rolled up to ``_PLEX_LOCK_FLOOR_TRIES`` (8×) under the
    plexplayer source-lock and ``_SHUFFLE_BAND_TRIES`` (25×) under a length band
    (the field-reported 15-25s Surprise "Random" press). Band handling mirrors
    ``_within_length`` (inclusive bounds; a missing/zero duration passes) and is
    pushed into SQL, so a match is guaranteed when one exists; when a band
    excludes every row a final UNFILTERED pick keeps the floor from dead-ending.
    Returns a fully-built ``Track`` (carrying its priority-ordered holds for
    play-time fallback and the plexplayer source-lock check) or None when the
    catalog is empty."""
    from app.catalog import store, views
    if min_ms is not None or max_ms is not None:
        row = await store.get_random_track(min_ms=min_ms, max_ms=max_ms)
        if row is not None:
            return await views._track(row)
        # band excluded every row → never-dead-end unfiltered pick below
    row = await store.get_random_track()
    return await views._track(row) if row else None


async def _shuffle_provider(bounds=_UNSET):
    """Return a random track from enabled libraries — the whole-library random
    floor shared by the guest Surprise Me button and the Full Random queue-end
    mode (2026-06-21).

    Draws from the unified, enabled catalog via a single INDEXED pick
    (``_catalog_shuffle``) — source-neutral (works for mixed Plex/Jellyfin/local
    libraries) and instant, with NO per-draw round trips (2026-08-09 latency fix;
    the old Plex artist→album→track traversal cost ~2.4s per draw and was
    re-rolled up to 8× under the plexplayer source-lock and 25× under a length
    band — the 15-25s Surprise "Random" press). The live Plex traversal below is
    kept ONLY as a fail-soft fallback for an all-Plex install whose catalog has
    not been crawled yet (fresh setup) or if the catalog is momentarily
    unreadable, so a press never dead-ends.

    Random-pick length band: applied inside ``_catalog_shuffle`` (in SQL) and,
    on the traversal fallback, per album. ``bounds`` selects where the band
    comes from:
      - ``_UNSET`` (the no-arg Surprise Me call): fetch and apply the admin band
        (``get_random_length_bounds``) — unchanged 2026-06-20 behavior.
      - an explicit ``(min_ms, max_ms)`` (the queue-end caller): use it directly.
        The queue-end length-limit checkbox decides whether that is the real band
        or ``(None, None)``.
    """
    from app import database
    if bounds is _UNSET:
        min_ms, max_ms = await database.get_random_length_bounds()
    else:
        min_ms, max_ms = bounds

    # Source-neutral catalog floor first. Fail-soft: an empty catalog (fresh
    # install pre-crawl) or a momentarily unreadable one degrades to the live
    # Plex traversal below so a press never dead-ends.
    catalog_empty = False
    try:
        track = await _catalog_shuffle(min_ms, max_ms)
        if track is not None:
            return track
        catalog_empty = True  # _catalog_shuffle returns None only when empty
    except Exception as e:
        # Defensive DB-read resilience: a momentarily unreadable catalog degrades
        # to the live traversal rather than dead-ending the press.
        _log.debug("shuffle floor: catalog pick unavailable (%r); "
                   "falling back to live traversal", e)

    # With a non-Plex source connected the catalog is the ONLY floor (the Plex
    # traversal can't see Jellyfin/local tracks), so an empty catalog there means
    # genuinely nothing to play — don't fall through to a partial Plex traversal.
    if catalog_empty and await catalog_active():
        return None

    # Band-invariant fetches are hoisted out of the retry loop — the client and
    # the enabled-library list don't change between attempts, so re-fetching them
    # per retry (up to _SHUFFLE_BAND_TRIES + 1 times) would be wasted work.
    client = await get_plex_client()
    if not client:
        return None
    enabled_keys = {lib["section_key"] for lib in await database.get_effective_enabled_libraries()}
    all_libs = await client.get_libraries()
    libs = [lib for lib in all_libs if lib.key in enabled_keys]
    if not libs:
        return None

    async def _pick(*, band: bool):
        # Re-randomize lib→artist→album→track on each call so retries explore the
        # library; only the library list itself is invariant (hoisted above).
        lib = random.choice(libs)
        artists = await client.get_artists(lib.key)
        if not artists:
            return None
        artist = random.choice(artists)
        albums = await client.get_albums(lib.key, artist_id=artist.id)
        if not albums:
            return None
        album = random.choice(albums)
        tracks = await client.get_tracks(lib.key, album_id=album.id)
        if not tracks:
            return None
        if band:
            from app.queue.surprise import _within_length
            tracks = [t for t in tracks if _within_length(t, min_ms, max_ms)]
            if not tracks:
                return None
        return random.choice(tracks)

    # No band → single unfiltered traversal (unchanged behavior).
    if min_ms is None and max_ms is None:
        return await _pick(band=False)

    # Band set → bounded retries to find an in-band track, then a final
    # unfiltered traversal as the never-dead-end last resort.
    for _ in range(_SHUFFLE_BAND_TRIES):
        track = await _pick(band=True)
        if track is not None:
            return track
    return await _pick(band=False)


async def _popular_provider(bounds):
    """Return a random locally-popular track for the Popular Random queue-end
    mode, or None when none qualifies/resolves (caller falls back to Full
    Random) — 2026-06-21 plan U4.

    Candidates are tracks whose LOCAL play count (``play_counts``, via
    ``get_top_played_tracks``) is >= the admin threshold. The stored play
    metadata has no ``stream_key``, so each random pick is resolved to a playable
    Track through ``client.get_track``. Unresolvable ids (deleted / unreachable)
    are skipped; when a length band is in effect (``bounds`` from the queue-end
    checkbox) out-of-band picks are skipped too. Resolution is bounded by
    ``_POPULAR_RESOLVE_TRIES`` so a pathological pool can't stall the advance.
    """
    from app import database
    client = await get_plex_client()
    if not client:
        return None
    threshold = await database.get_popular_random_threshold()
    # Unbounded (limit=None): the candidate pool is gated by the play-count
    # threshold alone, NOT by the Most Played display cap — a track that clears
    # the threshold is eligible even if it falls outside the leaderboard's top N.
    rows = await database.get_top_played_tracks(None)  # count-desc, with metadata
    candidates = [r["track_id"] for r in rows if r["count"] >= threshold]
    if not candidates:
        return None

    min_ms, max_ms = bounds
    from app.queue.surprise import _within_length
    random.shuffle(candidates)
    for track_id in candidates[:_POPULAR_RESOLVE_TRIES]:
        try:
            track = await client.get_track(track_id)
        except Exception:
            continue  # deleted / unreachable id — skip (mirrors /api/most-played)
        if track is None:
            continue
        if not _within_length(track, min_ms, max_ms):
            continue  # out-of-band (band only active when the checkbox is on)
        return track
    return None


async def _select_auto_fill_track(behavior):
    """Synchronously select an auto-fill track for a random queue-end mode
    (2026-06-21 queue-end rework; extracted in the pre-buffer plan U1).

    POPULAR_RANDOM picks a local-popular track and falls back to Full Random when
    none qualifies; FULL_RANDOM uses the whole-library floor directly. The admin
    length band constrains these modes ONLY when the opt-in queue-end
    length-limit checkbox is on (default off). Surprise Me is unaffected — it
    calls ``_shuffle_provider()`` with no bounds, which keeps fetching+applying
    the band as before.

    This is the SLOW path (whole-library traversal / Plex resolve). The on-deck
    pre-buffer warms it in the background and serves the result instantly via
    ``_auto_fill_provider``.
    """
    from app import database
    from app.queue.models import QueueEndBehavior
    bounds = (
        await database.get_random_length_bounds()
        if await database.get_queue_end_length_limit()
        else (None, None)
    )
    if behavior == QueueEndBehavior.POPULAR_RANDOM:
        track = await _popular_provider(bounds)
        if track is not None:
            return track
        # never dead-end: fall through to the whole-library floor
    return await _shuffle_provider(bounds)


async def _plex_lock_track_playable(track, lock_ids: set) -> bool:
    """One autofill candidate's playability under the plexplayer source lock
    (2026-08-04-002 plan U8). Prefers the candidate's already-loaded holds —
    catalog floor picks carry them (``views._track``) — so the common path is
    a pure set lookup against the per-cycle ``lock_ids`` with zero extra
    reads. A hold-less candidate (e.g. a Popular-Random native resolve) falls
    back to ONE alias-bridging bulk-map resolve through the shared U5 gate
    resolver, so autofill and enqueue can never disagree about playability."""
    from app.catalog import views
    holds = getattr(track, "holds", None)
    if holds:
        return views.holds_plex_held(holds, lock_ids)
    tid = getattr(track, "id", None)
    if not tid:
        return False
    from app.api.guest import _plex_playable_ids
    # assume_lock: the caller already established the lock is active this
    # cycle; a ``None`` (catalog flipped inert mid-cycle) reads as playable.
    playable = await _plex_playable_ids([tid], assume_lock=True)
    return playable is None or tid in playable


async def _auto_fill_provider(behavior):
    """Return the next random auto-fill track for ``QueueEngine.advance()``.

    Serves the pre-warmed on-deck track instantly when one is buffered (2026-06-21
    pre-buffer plan U1); otherwise selects synchronously via
    ``_select_auto_fill_track``. The buffer is best-effort — when the slot is empty
    this is byte-identical to the pre-buffer behavior, so liveness never depends on
    it (R4 never-dead-end fallback). Consuming the slot bumps ``_ondeck_gen`` so an
    in-flight warm cannot reinstall the just-consumed generation.

    Plexplayer source lock (2026-08-04-002 plan U8, R11): the playability
    check wraps THIS provider — post-selection, around the selection call —
    never ``_shuffle_provider`` itself, which other callers (Surprise Me's
    floor, warms) rely on unfenced. The gate input resolves once per cycle;
    an unplayable selection is re-rolled a bounded number of times, then the
    cycle gives up: no pick, one debounced admin notice, the queue simply
    doesn't refill (the conscious never-dead-end inversion for a hard
    playability constraint — see resolve_surprise's floor call site).
    """
    global _ondeck, _ondeck_gen
    lock_ids = await plex_lock_enabled_ids()  # None ⇒ inert (sync short-circuit)
    buffered = None
    async with _ondeck_lock:
        if _ondeck is not None:
            buffered = _ondeck
            _ondeck = None
            _ondeck_gen += 1
    if buffered is not None:
        if lock_ids is None or await _plex_lock_track_playable(buffered, lock_ids):
            return buffered
        # The buffered pick pre-dates the lock (warmed before the switch, or
        # a veto/rescan stripped its holder) — discard it and re-roll below.
    if lock_ids is None:
        return await _select_auto_fill_track(behavior)
    for _ in range(_AUTOFILL_PLEX_LOCK_TRIES):
        track = await _select_auto_fill_track(behavior)
        if track is None:
            # Library genuinely empty — the pre-existing no-pick condition,
            # not a lock give-up; stay quiet (same as every other backend).
            return None
        if await _plex_lock_track_playable(track, lock_ids):
            return track
    await notify_plex_lock_giveup()
    return None


async def invalidate_ondeck_if_track(track_id) -> bool:
    """Invalidate the on-deck slot iff it currently holds ``track_id`` —
    the id-check and the invalidate run under ``_ondeck_lock`` as one atomic
    step (a warm landing between a caller's own read and its invalidate
    could otherwise drop a FRESH pick). Returns True when the slot was
    cleared. The public entry for out-of-module consumers (the Cast flow
    engine's server-side skip) — never reach into ``_ondeck`` directly."""
    global _ondeck, _ondeck_gen
    async with _ondeck_lock:
        if _ondeck is None or getattr(_ondeck, "id", None) != track_id:
            return False
        _ondeck = None
        _ondeck_gen += 1
        return True


async def invalidate_ondeck() -> None:
    """Discard any buffered on-deck track and bump the generation so an in-flight
    warm discards its now-stale result (2026-06-21 plan U2). Called on preemption
    (a user queued a track) and whenever a selection input changes."""
    global _ondeck, _ondeck_gen
    async with _ondeck_lock:
        _ondeck = None
        _ondeck_gen += 1


def trigger_ondeck_warm() -> None:
    """Fire-and-forget: warm the next on-deck random track when it would help.

    Single-flight (no-op while a warm is in flight). Conditions (R1/R9): a random
    queue-end mode is active, a track is playing, the queue tail is empty, and no
    on-deck track is already buffered. Sync + no awaits before the flag is set, so
    the check-then-set is atomic on the event loop (mirrors trigger_genre_refresh).
    """
    global _ondeck_warming
    from app.queue.models import QueueEndBehavior
    if _ondeck_warming or _ondeck is not None:
        return
    if queue_engine.end_behavior not in (
        QueueEndBehavior.POPULAR_RANDOM, QueueEndBehavior.FULL_RANDOM
    ):
        return
    if not queue_engine.state.is_playing or queue_engine.queue:
        return
    _ondeck_warming = True
    task = asyncio.create_task(_warm_ondeck(queue_engine.end_behavior, _ondeck_gen))
    task.add_done_callback(_log_task_exc)


async def _warm_ondeck(behavior, gen: int) -> None:
    """Background warm: select a random track (the slow path) and install it as
    on-deck IFF the generation is unchanged and the slot is still empty, then
    pre-cache its lyrics (R10). A generation bump (consume/invalidate) during the
    select discards the result. Best-effort — exceptions surface via the task's
    done-callback, never to a caller."""
    global _ondeck, _ondeck_warming
    installed = False
    try:
        track = await _select_auto_fill_track(behavior)
        if track is None:
            return
        async with _ondeck_lock:
            if gen == _ondeck_gen and _ondeck is None:
                _ondeck = track
                schedule_prefetch([track], n=1)
                installed = True
    finally:
        _ondeck_warming = False
    if installed:
        # U6: with the queue empty in a random mode, the pick that just landed
        # IS the effective next — let the arming orchestrator see it.
        trigger_arming_eval()


async def _ondeck_react(event: str) -> None:
    """React to a playback/queue event for the on-deck buffer (2026-06-21 plan U3).

    ``now_playing_changed`` → warm the next pick (a track started; warm if the tail
    is empty and a random mode is active). ``queue_changed`` → a non-empty queue
    discards the buffered pick (preemption, R6); an empty queue warms the next one
    (R7). The gating lives in ``trigger_ondeck_warm`` / ``invalidate_ondeck``."""
    if event == "now_playing_changed":
        trigger_ondeck_warm()
    elif event == "queue_changed":
        if queue_engine.queue:
            await invalidate_ondeck()
        else:
            trigger_ondeck_warm()


# ── effective-next prefetch + device-side arming (2026-07-11 plan U6) ─────────
# The generalization of the on-deck warm (R13/R14). While the current track
# plays, the EFFECTIVE next track — queue[0], or the on-deck autofill pick when
# the queue is empty in a random queue-end mode — has its transcode pre-warmed
# through the stream proxy's single-flight cache (PREFETCH: runs regardless of
# the gapless toggle, R13 — cache-warm only, dispatch behavior is untouched),
# and, when the toggle is ON and the active backend is gapless-capable, it is
# armed device-side. Arming is duck-typed, never a Protocol change: the call
# site guards with ``hasattr(backend, "arm_next")`` (mirroring the watcher's
# hasattr-guarded ``register_resolved`` chain); supporting backends (U7/U8)
# implement ``async arm_next(stream_url, track)`` / ``async revoke_next()``
# directly and ``AbstractOutputBackend`` is untouched.
#
# ARMING INPUTS = (gapless toggle via ``arming_gen()``, active backend/device,
# effective next track, Closing Time config). ANY change revokes and re-arms:
# the reconcile below recomputes the effective next and compares it BY OBJECT
# IDENTITY against the armed one, so a tail append is a pure no-op (no revoke
# churn, R14) while a change of queue[0] (remove / reorder / prepend / append
# to an empty queue preempting an armed autofill pick) revokes and re-arms
# (AE6). A device-visible armed next needs this EXPLICIT revoke — the
# generation counter alone only discards in-flight warms (the on-deck doc's
# warning); the counter shape is still reused for staleness after every await.
#
# This is a PARALLEL orchestrator that COMPOSES with the on-deck machinery (it
# READS the slot as the effective next; it never consumes or invalidates it) —
# extending ``_ondeck`` would have forced its existing consumers
# (``_auto_fill_provider``, the invalidate paths) through compare-and-re-arm
# semantics they don't have.
_armed_next_track = None            # Track armed device-side (None = slot empty)
_armed_next_url: str = ""           # the stream URL handed to arm_next
_armed_next_backend = None          # the backend the arm was issued to
_armed_next_agen: int = 0           # arming_gen() captured at arm time
_next_warm_track = None             # last successfully warmed next (memo, by identity)
_next_warm_url: str = ""
_arming_evaluating: bool = False    # single-flight guard for the reconcile task
_arming_dirty: bool = False         # a trigger landed mid-reconcile → run again


def effective_next_track():
    """The track the next boundary would play: ``queue[0]``, else the on-deck
    autofill pick when the queue is empty and a random queue-end mode is
    active (the pick may still be warming — ``_warm_ondeck`` re-triggers the
    reconcile when it lands), else None (the boundary stops). Closing Time is
    deliberately NOT folded in here: this is a sync read, and the send-off
    suppression is the reconcile's async arm-time check (R21) — U9's flow
    lookahead must apply the same ``_closing_trigger_message`` check."""
    from app.queue.models import QueueEndBehavior
    q = queue_engine.queue
    if q:
        return q[0].track
    if queue_engine.end_behavior in (
        QueueEndBehavior.POPULAR_RANDOM, QueueEndBehavior.FULL_RANDOM
    ):
        return _ondeck
    return None


def armed_next():
    """The device-armed ``(track, stream_url)``, or None — the orchestrator-
    side view (tests, U9's flow lookahead). U7's about-to-finish handler must
    NOT come here: it runs on a GLib streaming thread with no asyncio access —
    the backend stashes what it needs in its own thread-safe slot at
    ``arm_next`` time and reads THAT at the boundary."""
    if _armed_next_track is None:
        return None
    return (_armed_next_track, _armed_next_url)


def trigger_arming_eval() -> None:
    """Fire-and-forget: reconcile the armed next against the current arming
    inputs. Single-flight with a dirty-flag re-loop — a trigger landing while
    a reconcile runs marks it dirty and the loop runs once more, so no input
    change is ever lost to coalescing. Sync + loop-guarded so sync call sites
    (``set_gapless_enabled``, the router's ``set_backend``) can fire it; with
    no running loop it no-ops — the next playback/queue event re-evaluates."""
    global _arming_evaluating, _arming_dirty
    if _arming_evaluating:
        _arming_dirty = True
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (sync caller in tests/shutdown) — nothing to arm for
    _arming_evaluating = True
    task = loop.create_task(_arming_eval_loop())
    task.add_done_callback(_log_task_exc)


async def _arming_eval_loop() -> None:
    """Drain reconciles until no trigger landed mid-run. The final dirty-check
    → return → finally sequence has no awaits, so on the single event loop a
    trigger can never land in that gap unseen."""
    global _arming_evaluating, _arming_dirty
    try:
        while True:
            _arming_dirty = False
            await _reconcile_armed_next()
            if not _arming_dirty:
                return
    finally:
        _arming_evaluating = False


async def _reconcile_armed_next() -> None:
    """Compare the DESIRED armed state against the CURRENT one; revoke and/or
    warm+arm to converge. Every await is followed by a recheck of the inputs
    it could have raced (the ``_ondeck_gen`` stale-guard shape), and the
    dirty re-loop in ``_arming_eval_loop`` owns anything that shifted while
    this pass ran. The R21 arm-time check lives here: when the CURRENT track
    is the Closing Time trigger the boundary freezes instead of advancing, so
    nothing is prefetched or armed past it."""
    global _armed_next_track, _armed_next_url, _armed_next_backend
    global _armed_next_agen, _next_warm_track, _next_warm_url
    nxt = effective_next_track()
    cur = queue_engine.state.current
    want_next = (nxt is not None and cur is not None
                 and queue_engine.state.is_playing)
    # The R21 closing check exists to keep DEVICE-SIDE arming from crossing
    # the send-off track; with gapless OFF and nothing armed there is nothing
    # to arm or revoke, so skip the per-queue-event closing-config DB read
    # entirely — the R13 prefetch below is cache-warm only and carries no
    # dispatch behavior. Behavior is identical whenever gapless is on or a
    # slot is armed (the read still gates want_next there).
    if want_next and (gapless_enabled() or _armed_next_track is not None):
        try:
            closing = (await _closing_trigger_message(cur.track)) is not None
        except Exception:
            closing = False  # unreadable config is not a freeze (matches _do_advance's read-at-decision posture)
        if closing:
            want_next = False  # R21: never prepare past the send-off track
        else:
            # The settings read awaited — recompute the cheap inputs.
            nxt = effective_next_track()
            want_next = nxt is not None and queue_engine.state.is_playing
    backend = output_router.active
    arm_wanted = (want_next
                  and gapless_enabled()
                  and not output_router.has_pending
                  and backend is not None
                  and hasattr(backend, "arm_next"))
    if _armed_next_track is not None and (
            not arm_wanted
            or _armed_next_track is not nxt
            or _armed_next_agen != arming_gen()
            or _armed_next_backend is not backend):
        await _revoke_armed_next("arming inputs changed")
    if not want_next:
        return
    # R13 prefetch: warm regardless of the toggle. The memo makes repeat
    # reconciles for the SAME next (every tail append re-enters here) free; a
    # FAILED warm is not memoized, so a recovered source warms on the next
    # event instead of staying dead.
    if _next_warm_track is not nxt:
        url = await _warm_next_transcode(nxt)
        if effective_next_track() is not nxt:
            return  # the queue moved under the warm; the dirty re-loop owns it
        if url is None:
            # Warm failed (source down / no holders): arm nothing — the
            # boundary falls back to today's non-gapless advance with its
            # full holder fallback; never a dead end.
            return
        _next_warm_track, _next_warm_url = nxt, url
    if not arm_wanted or _armed_next_track is nxt:
        return
    # Re-validate the arm inputs after the awaits above (toggle, router,
    # backend, the next itself, and the empty slot) before going device-side.
    backend = output_router.active
    if (not gapless_enabled() or output_router.has_pending
            or backend is None or not hasattr(backend, "arm_next")
            or _armed_next_track is not None
            or effective_next_track() is not nxt):
        return
    try:
        await backend.arm_next(_next_warm_url, nxt)
    except Exception:
        _log.warning("Gapless: arm_next failed for %r — the boundary will "
                     "fall back gapped", getattr(nxt, "title", "?"),
                     exc_info=True)
        return
    _armed_next_track, _armed_next_url = nxt, _next_warm_url
    _armed_next_backend, _armed_next_agen = backend, arming_gen()
    _log.info("Gapless: armed next %r on the active backend",
              getattr(nxt, "title", "?"))


async def _revoke_armed_next(reason: str) -> None:
    """Revoke the device-armed next (if any): clear the orchestrator slot
    FIRST (so overlapping paths observe it empty — no double revoke), then
    call the owning backend's ``revoke_next``. The slot clears even when the
    device call fails — stale server-side arm state is worse than a device
    that needs its boundary fallback (U8 owns per-protocol revoke-failure
    handling). Idempotent no-op when nothing is armed. ``revoke_next`` may
    also fire right after a boundary consumed the arm (post-advance churn) —
    backends must implement it idempotently."""
    global _armed_next_track, _armed_next_url, _armed_next_backend, _armed_next_agen
    track, backend = _armed_next_track, _armed_next_backend
    if track is None:
        return
    _armed_next_track, _armed_next_url = None, ""
    _armed_next_backend, _armed_next_agen = None, 0
    _log.info("Gapless: revoking armed next %r (%s)",
              getattr(track, "title", "?"), reason)
    revoke = getattr(backend, "revoke_next", None)
    if callable(revoke):
        try:
            await revoke()
        except Exception:
            _log.warning("Gapless: revoke_next failed (%s) for %r — slot "
                         "cleared server-side; the boundary falls back gapped",
                         reason, getattr(track, "title", "?"), exc_info=True)


async def notify_closing_config_changed() -> None:
    """Closing Time config edited (admin settings POST → here). The closing
    config is an ARMING INPUT (R21): the armed decision was made under the OLD
    config, so any edit revokes the armed next outright, then re-evaluates —
    the reconcile re-arms only when the new config still allows it (never past
    the send-off track)."""
    await _revoke_armed_next("closing config changed")
    trigger_arming_eval()


async def _warm_next_transcode(track) -> str | None:
    """Prefetch the effective next (R13): resolve its primary holder to the
    device-facing stream URL (exactly what dispatch would use) and pre-warm
    the transcoded artifact through the stream proxy's single-flight cache —
    the same cache the boundary's GET will hit, so an Ogg-family next serves
    instantly instead of paying the full fetch+transcode at the transition.
    Non-transcode sources need no server-side warm (passthrough / local file):
    URL resolution alone suffices. Only the PRIMARY holder is warmed/armed —
    a boundary fallback still walks the full holder list. Returns the stream
    URL, or None on ANY failure (best-effort by contract): the caller then
    arms nothing and the boundary falls back to today's advance."""
    try:
        client = await get_plex_client()
        if client is None:
            return None
        keys = _holder_keys(track)
        if not keys:
            return None
        key = keys[0]
        url = _make_stream_url(key, client)
        target = client.resolve_stream(key)
        if getattr(target, "path", None):
            return url  # local file — served range-aware from disk; nothing to warm
        source_url = (getattr(target, "url", None) or "").strip()
        if not source_url:
            return None
        from app.transcode import transcodes_to_flac
        if transcodes_to_flac(source_url):
            from app.api import stream as stream_api
            await stream_api._get_or_transcode(
                key, source_url, dict(getattr(target, "headers", None) or {}))
        return url
    except Exception:
        _log.warning("Prefetch: next-track warm failed for %r — the boundary "
                     "will fall back to the non-gapless advance",
                     getattr(track, "title", "?"), exc_info=True)
        return None


def listen_port() -> str:
    """The port this process actually serves on.

    The container entrypoint is ``uvicorn --port ${PORT:-80}``, so PORT is the
    truth and 80 is only its default. Any base we DERIVE (rather than take
    verbatim from STREAM_BASE_URL) has to carry it: a portless base on a
    PORT=8096 install names an address nothing is listening on, and a device
    told to fetch it simply fails.
    """
    return (os.environ.get("PORT") or "80").strip() or "80"


def _host_to_base(host: str) -> str:
    """``http://host`` with the real listen port appended unless it is 80."""
    port = listen_port()
    return f"http://{host}" if port == "80" else f"http://{host}:{port}"


def _stream_url_base() -> str:
    """The device-reachable base URL for server-proxied streams: explicit
    STREAM_BASE_URL, else a specific (non-0.0.0.0) BIND_HOST. "" when neither
    is configured — the per-track dispatch then falls back to the source's
    direct URL; the Cast flow stream (U10) has no such fallback and degrades
    to per-track playback instead. Single-sourced here so the two URL
    builders can never disagree about what "reachable base" means.

    STREAM_BASE_URL is taken verbatim (the admin supplied a complete base,
    port included). The BIND_HOST leg is DERIVED, so it gains the real listen
    port — it previously emitted a portless base that was simply wrong on any
    install not serving on 80."""
    from app.config import settings
    base = settings.stream_base_url
    if not base and settings.bind_host and settings.bind_host != "0.0.0.0":
        base = _host_to_base(settings.bind_host)
    return base.rstrip("/") if base else ""


def _proxy_stream_url(stream_key: str, base: str) -> str:
    """A device-facing ``/api/stream`` proxy URL for ``stream_key`` on ``base``."""
    return base + "/api/stream?key=" + urllib.parse.quote(stream_key, safe="")


# ── LAN-IP auto-detect for URL-auth proxy base (U5) ───────────────────────────

# Detection is cached at first use — the primary LAN IP does not change over a
# run, and the UDP-connect (below) is cheap but needless to repeat. Stored as a
# one-slot cache so it runs ONLY when a URL-auth source is actually streamed
# (a Plex/Jellyfin/Emby-only install never touches this path → AE6 byte-identical
# and no new startup cost).
_detected_lan_ip: str | None = None
_detected_lan_ip_done = False


def _detect_primary_lan_ip() -> str:
    """The host's primary outward-facing IP, via a UDP-connect + getsockname.

    Opens an unconnected UDP socket and "connects" it toward an off-host target;
    no packet is sent, but the kernel picks the source address it *would* use to
    reach that target — i.e. the primary LAN interface's IP on a multi-homed or
    default host. Cached after the first successful detection.

    Raises ``RuntimeError`` if no address can be determined — the caller
    (URL-auth proxy base) then fails loud rather than emitting a raw credentialed
    URL (never leak, never silent). A failure is NOT cached: the ``done`` sentinel
    is set only on a SUCCESSFUL detection, so a transient OSError (no route yet /
    network coming up) does not permanently disable detection — a later call
    re-attempts and can succeed."""
    global _detected_lan_ip, _detected_lan_ip_done
    if _detected_lan_ip_done and _detected_lan_ip:
        return _detected_lan_ip
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # No traffic leaves the host; 8.8.8.8 is only a routing hint so the
            # kernel selects the default-route source IP.
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except OSError as exc:  # no route / no network — cannot establish a base
        # Do NOT cache the negative: allow re-detection on the next call.
        raise RuntimeError(f"LAN IP auto-detection failed: {exc}") from exc
    if not ip or ip.startswith("127."):
        raise RuntimeError(f"LAN IP auto-detection yielded a non-routable address: {ip!r}")
    _detected_lan_ip = ip
    _detected_lan_ip_done = True  # cache ONLY on success
    return ip


# Container/bridge ranges a LAN Cast/DLNA device typically cannot reach. The
# classic Docker default bridge lives in 172.16.0.0/12; user-defined bridges and
# 10.0.0.0/8 overlap real LANs, so we only treat the 172.16/12 range as the
# unreachable-bridge heuristic (matches the plan's "e.g. 172.16.0.0/12" example)
# — a host genuinely on 172.16/12 is rare and STREAM_BASE_URL is the escape.
_BRIDGE_NET = ipaddress.ip_network("172.16.0.0/12")


def _is_bridge_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in _BRIDGE_NET
    except ValueError:
        return False


_autodetect_warned: set[tuple[str, str]] = set()


def resolved_device_base(context: str, *, reject_bridge: bool = False) -> str:
    """The device-reachable absolute base for anything this server streams to
    a LAN device.

    ``STREAM_BASE_URL`` when set (always wins), else a specific (non-0.0.0.0)
    ``BIND_HOST`` — both via ``_stream_url_base()`` so the URL builders can
    never disagree about what a "reachable base" is — otherwise the
    auto-detected primary LAN IP as ``http://<ip>``. Raises ``RuntimeError``
    when none of the three can be established.

    ``context`` names the caller in the warning text only; it has no effect on
    resolution. Single-sourced deliberately: a second copy of this ladder is
    how two callers start disagreeing about reachability, and the Cast flow
    stream needs exactly the same answer the per-track proxy path gets.

    ``reject_bridge`` raises instead of returning an auto-detected
    container/bridge IP. Callers differ in what a wrong base costs them. A
    Cast flow stream is served only by this server and the device commits the
    whole queue to it, so an unreachable base means no audio and a frozen
    queue — worse than the gap that motivated auto-detection at all; that
    caller passes True and takes the visible per-track degrade.

    The URL-auth (Subsonic) caller keeps the permissive default, but NOT
    because it has a better fallback — it does not; refusing there means that
    source cannot play. It keeps the old behaviour because changing it would
    silently convert a warn-and-proxy case into a hard failure in an unrelated
    feature. If that caller's bridge-IP posture should change, it deserves its
    own decision rather than inheriting this one.
    """
    base = _stream_url_base()  # STREAM_BASE_URL, else a specific (non-0.0.0.0) BIND_HOST
    if base:
        return base
    ip = _detect_primary_lan_ip()  # raises RuntimeError when undetectable
    # STREAM_BASE_URL is unset and we are serving via an AUTO-DETECTED base,
    # which a LAN Cast/DLNA device may not be able to reach (a bridge/container
    # IP is the worst case, but any auto-detected interface can be wrong on a
    # multi-homed host). Always recommend STREAM_BASE_URL; call out the bridge
    # case explicitly.
    if reject_bridge and _is_bridge_ip(ip):
        raise RuntimeError(
            f"auto-detected a container/bridge IP ({ip}) for {context}; a "
            "LAN device almost certainly cannot reach it. Set "
            "STREAM_BASE_URL to this server's LAN address.")
    # Once per context+address for BOTH warnings: the per-track callers (local
    # files) would otherwise print one of them twice for every track dispatched.
    # The refusal above stays outside the guard: the dedupe suppresses log
    # lines only, never a decision.
    if (context, ip) in _autodetect_warned:
        return _host_to_base(ip)
    _autodetect_warned.add((context, ip))
    if _is_bridge_ip(ip):
        _log.warning(
            "Stream base auto-detected a container/bridge IP %s for %s — a LAN "
            "Cast/DLNA device likely cannot reach it. Set STREAM_BASE_URL to "
            "this server's LAN address to guarantee playback.", ip, context,
        )
    else:
        _log.warning(
            "STREAM_BASE_URL is not set — auto-detected stream base http://%s "
            "for %s. If a LAN Cast/DLNA device can't reach this address, set "
            "STREAM_BASE_URL to this server's LAN address to guarantee "
            "playback.", ip, context,
        )
    return _host_to_base(ip)


def resolved_proxy_base_for_url_auth() -> str:
    """The device-reachable proxy base a URL-auth source must stream through.

    Thin wrapper over ``resolved_device_base`` that keeps the **fail loud,
    never leak** contract specific to credentialed URLs: when no base can be
    established at all the caller must refuse rather than emit a raw
    credentialed URL, so the RuntimeError names ``STREAM_BASE_URL`` directly.

    Exposed (not just internal) so the admin connect endpoint / UI (U7) can read
    the resolved base to display it."""
    try:
        return resolved_device_base("a URL-auth (Subsonic) source")
    except RuntimeError as exc:
        raise RuntimeError(
            "Cannot determine a device-reachable stream base for a URL-auth "
            "(Subsonic) source, so its credentialed stream URL cannot be safely "
            "proxied. Set STREAM_BASE_URL to this server's LAN address "
            f"(e.g. http://192.168.1.10). ({exc})"
        ) from exc


def _make_stream_url(stream_key: str, client) -> str:
    """Return the playback URL for a track.

    Header-auth sources (Plex/Jellyfin/Emby) keep today's behavior: when
    BIND_HOST is a specific IP (not 0.0.0.0) or STREAM_BASE_URL is set, return a
    /api/stream proxy URL so Cast/DLNA devices that can't reach the source
    directly fetch through Jukeplox; otherwise fall through to the source's raw
    (credential-free) upstream URL.

    URL-auth sources (Subsonic, ``url_borne_auth`` True — R6/P0): the raw
    upstream URL carries the API key, so it is **never** handed to a device.
    Always proxy via /api/stream, on ANY config. The proxy base is
    STREAM_BASE_URL if set, else an auto-detected LAN IP; if no device-reachable
    base can be established, this raises rather than emitting a credentialed URL
    (fail loud on the security axis — never leak, never silent)."""
    # URL-auth force-proxy branch. Guarded so the auto-detect helper runs ONLY
    # when a URL-auth source is actually configured/streamed (AE6: a header-auth-
    # only install is byte-identical and pays no new cost).
    if getattr(client, "url_borne_auth_for", None) is not None \
            and client.url_borne_auth_for(stream_key):
        base = resolved_proxy_base_for_url_auth()
        return _proxy_stream_url(stream_key, base)

    base = _stream_url_base()
    if base:
        return _proxy_stream_url(stream_key, base)
    raw = client.stream_url(stream_key)
    if raw:
        return raw
    # A path-backed source (Local files) has no upstream URL at all: the ONLY
    # way to play it is through /api/stream, so on a wildcard bind with no
    # STREAM_BASE_URL the base must be auto-detected (VM lane 2026-10-26:
    # every Local track dispatched as uri "" and was skipped silently). The
    # same ladder Cast/Subsonic use. When detection raises (no default route:
    # an offline box) fall back to loopback: the Direct backend is this very
    # process, so 127.0.0.1 plays the track that "" would have skipped, and a
    # LAN device was getting nothing either way (R11). Detection is retried
    # on every track (never cached, lan-ip-detect-cached-failure-permanently);
    # only the warning is deduped, so an offline box does not log it per track.
    ctx = "a local-files track"
    try:
        return _proxy_stream_url(stream_key, resolved_device_base(ctx))
    except RuntimeError as exc:
        if (ctx, "loopback") not in _autodetect_warned:
            _autodetect_warned.add((ctx, "loopback"))
            _log.warning(
                "LAN detect failed for a local-files track (%s): streaming over "
                "loopback, so only this machine's Direct backend can play it. "
                "Set STREAM_BASE_URL to this server's LAN address for Cast/DLNA.",
                exc)
        return _proxy_stream_url(stream_key, _host_to_base("127.0.0.1"))


def record_play(track) -> None:
    """Record one play of ``track`` across the leaderboard stores.

    The single source of truth for "a track started playing": increments the
    track/album/artist play counts and upserts the display metadata that backs
    /api/most-played. Fire-and-forget so counting never blocks or fails the
    playback path. Since 2026-07-11 (supervisor plan U1) the ONLY playback
    caller is the output-session supervisor's confirmed-start chokepoint
    (app/output/session.py): every play-start path (natural EOS advance,
    forward Skip, Skip Back) reports its dispatch via ``dispatch_play`` and
    the count fires when the backend confirms playback actually started —
    a dispatch to a dead device never counts.
    """
    from app import database
    # guest.py imports app.state at module level, so the shared serializer is
    # imported at call time to avoid the admin↔guest module cycle — ONE dict
    # shape for capture and the /api/most-played response.
    from app.api.guest import _track_dict
    _t1 = asyncio.create_task(database.increment_play_count("track", track.id))
    _t1.add_done_callback(_log_task_exc)
    _tm = asyncio.create_task(database.set_play_track_meta(track.id, _track_dict(track)))
    _tm.add_done_callback(_log_task_exc)
    if track.album:
        _t2 = asyncio.create_task(database.increment_play_count("album", track.album))
        _t2.add_done_callback(_log_task_exc)
    if track.artist:
        _t3 = asyncio.create_task(database.increment_play_count("artist", track.artist))
        _t3.add_done_callback(_log_task_exc)


# ── Play-data curation: inverse of record_play (2026-07-03 plan U2) ───────────
# These are the inverse chokepoint for record_play. Unlike record_play (sync,
# fire-and-forget so counting never blocks playback), these are async and are
# AWAITED by the admin handler — the mutation must commit before the endpoint
# responds. Both resolve the (possibly stale) incoming key to its live catalog
# identity and act on the WHOLE re-mint sibling set, so the scan-time reconcile's
# max-fold can't silently revert the mutation (ce-debug 2026-07-03; see
# docs/solutions/architecture-patterns/reminted-catalog-identity-repair-keys-resolve-display-live.md).

async def _track_play_keys(track_id: str) -> tuple[str, list[str]]:
    """Return ``(identity, keys)``: the catalog identity ``track_id`` resolves to,
    and every ``play_counts`` track key that resolves to the same identity (the
    re-mint sibling set). ``store.find_identity`` is forward-only (key → identity)
    and cannot enumerate keys resolving TO an identity, so — exactly as
    ``catalog.migrate.migrate_metadata`` does — siblings are found by iterating all
    track counts and forward-resolving each."""
    from app import database
    from app.catalog import identity as cat_identity
    target = await cat_identity.identity_for_track_id(track_id) or track_id
    keys: list[str] = []
    for row in await database.get_all_play_counts("track"):
        key = row["entity_id"]
        resolved = await cat_identity.identity_for_track_id(key) or key
        if resolved == target:
            keys.append(key)
    return target, keys


async def unrecord_play(track_id: str, album: str | None, artist: str | None) -> None:
    """Roll back ONE play — the inverse of ``record_play`` (plan U2, R2/R3).

    Consolidate-then-decrement: fold the track's sibling counts onto its live
    identity with ``max`` (they are copies of the same plays) and delete the
    siblings, THEN decrement the single consolidated identity row by one. This
    avoids both a revert (a higher sibling refolding via ``max`` on the next
    Rescan) and an over-correction (deleting a sibling that held the real total
    while the identity row was 0). Album/artist counts are name-keyed; decrement
    them only when the name is truthy, mirroring ``record_play``'s guards."""
    from app import database
    target, keys = await _track_play_keys(track_id)
    best = 0
    for key in keys:
        best = max(best, await database.get_play_count("track", key))
    await database.set_play_count("track", target, best)
    for key in keys:
        if key != target:
            await database.delete_play_count("track", key)
            await database.delete_play_track_meta(key)
    await database.decrement_play_count("track", target)
    if album:
        await database.decrement_play_count("album", album)
    if artist:
        await database.decrement_play_count("artist", artist)


async def purge_play_track(track_id: str) -> None:
    """Remove a track from Most Played (plan U2, R5/R6): delete the track's
    ``play_counts`` row AND every re-mint sibling key's row plus their captured
    ``play_track_meta``. An incomplete sibling sweep would leave a ``count>0`` row
    that re-surfaces the "removed" track on the leaderboard. Track-scoped — never
    touches the album/artist name-keyed aggregates."""
    from app import database
    _target, keys = await _track_play_keys(track_id)
    for key in keys:
        await database.delete_play_count("track", key)
        await database.delete_play_track_meta(key)


# ── Closing Time mode (2026-06-24 plan U2) ───────────────────────────────────

def _norm(s: str | None) -> str:
    """Case- and whitespace-insensitive normalization for trigger matching:
    collapse internal/edge whitespace and casefold. No feat./remaster fuzzing —
    the admin sets the exact title."""
    return " ".join((s or "").split()).casefold()


async def _closing_trigger_message(track) -> str | None:
    """Return the send-off message if Closing Time is enabled AND ``track`` is
    the configured trigger (title + artist), else None. Settings are read here
    (decision time) so an admin edit/enable takes effect on the next song-end."""
    from app import database
    enabled, title, artist, message = await database.get_closing_time_config()
    if not enabled:
        return None
    if _norm(track.title) == _norm(title) and _norm(track.artist) == _norm(artist):
        return message
    return None


async def _fire_closing(message: str) -> None:
    """Freeze the queue for Closing Time: retire the played trigger to history
    without advancing, then broadcast the banner to every screen. Sets
    ``_closing_active`` BEFORE close_out() emits queue_changed so the idle
    auto-start (which would restart the next track) is suppressed."""
    global _closing_active, _closing_message
    from app.events.bus import manager
    from app.events.types import ClosingTimeEvent
    _closing_active = True
    _closing_message = message
    await queue_engine.close_out()
    try:
        await manager.broadcast_to_all(ClosingTimeEvent(active=True, message=message))
    except Exception:
        _log.warning("Closing Time: banner broadcast failed", exc_info=True)


async def clear_closing() -> None:
    """Drop an active Closing Time freeze and tell every client to hide the
    banner. Idempotent no-op when no freeze is active (avoids spurious banner
    churn). Called by the resume endpoint AND by any admin action that restarts
    playback — Skip / Skip Back — since once music is playing again the freeze is
    over. Does NOT itself start playback; the caller owns that."""
    global _closing_active, _closing_message
    if not _closing_active:
        return
    from app.events.bus import manager
    from app.events.types import ClosingTimeEvent
    _closing_active = False
    _closing_message = ""
    try:
        await manager.broadcast_to_all(ClosingTimeEvent(active=False, message=""))
    except Exception:
        _log.warning("Closing Time: clear broadcast failed", exc_info=True)


async def clear_closing_and_continue() -> None:
    """Admin resumed after a Closing Time freeze: clear the banner everywhere,
    re-arm the trigger (the flag drops, so the next trigger play fires again),
    and continue with the next queued track. Called by the resume endpoint."""
    await clear_closing()
    await _do_advance()


def _should_auto_start() -> bool:
    """Whether a queue_changed should kick off playback: something is queued,
    nothing is playing, no advance already pending, NOT frozen for Closing
    Time, NOT held by a device-level outage (supervisor plan U2), and NOT held
    by a radio takeover (radio plan U3) — the outage/radio hold re-front-inserts
    the interrupted item, and auto-start would otherwise immediately re-dispatch
    it (to the dead device, or to the output radio just took over — FE-1)."""
    from app.output import session as output_session
    return (not queue_engine.state.is_playing
            and bool(queue_engine.queue)
            and not _auto_advance_pending
            and not _closing_active
            and not output_session.output_hold_active()
            and not radio_active())


async def _do_advance() -> None:
    """Pop the next queued track and start playing it. Called by backend EOS callbacks."""
    from app.output.base import DeviceNotReadyError
    from app.output import session as output_session
    if output_session.output_hold_active():
        return  # outage hold: the queue is frozen until resume (plan U2, R15)
    if radio_active():
        return  # radio took over the output: the held queue is inert until stop (radio U3, FE-1)
    captured_gen = _advance_gen
    if _advance_lock.locked():
        return  # skip is in progress; let it own the advance
    async with _advance_lock:
        if _advance_gen != captured_gen:
            return  # a skip occurred between our locked() check and lock acquisition
        # Closing Time: if the track that just ended is the configured trigger,
        # freeze instead of advancing. Checked BEFORE advance() so it beats both
        # the next-track pop and random autofill (both live inside advance()).
        outgoing = queue_engine.state.current
        if outgoing is not None:
            _msg = await _closing_trigger_message(outgoing.track)
            if _msg is not None:
                await _fire_closing(_msg)
                return
        for _ in range(_MAX_CONSECUTIVE_FAILURES):
            if output_session.output_hold_active():
                return  # a hold landed while we were consuming failures (R15)
            next_item = await queue_engine.advance()
            if not next_item:
                return
            client = await get_plex_client()
            if not client:
                return
            try:
                if await _play_with_fallback(next_item, client):
                    return
            except DeviceNotReadyError as exc:
                # Device-level failure (DeviceLostError included): pause and
                # hold the interrupted item as next-up instead of stranding it
                # as a phantom `current` or draining the queue past it
                # (supervisor plan U2, R15/R18 — covers the idle-entry outage:
                # a guest queuing against a dead device lands here too).
                _log.warning(
                    "_do_advance: device-level failure (%s: %s) — entering outage hold",
                    type(exc).__name__, exc,
                )
                await output_session.enter_output_hold("dispatch_failed")
                return
            # Every holder for this item failed to stream (R13: 404/gone/auth, or
            # a removed source that solely held it) — declare it unplayable and
            # advance to the next queued item, flashing the R22 skip notification.
            _log.warning("All holders failed for %r; skipping to next item",
                         next_item.track.title)
            await _emit_track_skipped(next_item.track)
        _log.error("_do_advance: gave up after %d consecutive playback failures",
                   _MAX_CONSECUTIVE_FAILURES)


async def _emit_track_skipped(track) -> None:
    """Broadcast the R22 skip notification when every holder failed (plan U16).

    Admins get the source ids that were tried (from the U9 holds snapshot) as a
    diagnostic; guests get title-only (``sources_tried`` omitted on their
    broadcast). Best-effort — a broadcast failure never blocks the advance."""
    from app.events.bus import manager
    from app.events.types import TrackSkippedEvent
    title = getattr(track, "title", "") or ""
    tried = [h.get("source_id") for h in (getattr(track, "holds", None) or []) if h.get("source_id")]
    try:
        await manager.broadcast_to_admins(
            TrackSkippedEvent(track_title=title, sources_tried=tried or None))
        await manager.broadcast_to_guests(
            TrackSkippedEvent(track_title=title, sources_tried=None))
    except Exception:
        _log.warning("track_skipped broadcast failed", exc_info=True)


def _holder_keys(track) -> list[str]:
    """Priority-ordered resolvable stream keys to try for a track: the
    enqueue-time holds snapshot (multi-source plan U9), else the single
    ``stream_key`` (single-holder track / pre-snapshot queue item).

    R9 (2026-08-04-002 plan U4): while the persisted selected backend is
    ``plexplayer``, only holders from enabled Plex sources are eligible —
    non-Plex holders are skipped entirely (the device plays Plex library
    items, not stream URLs), ordered same-server-first: holders on the
    server of the bound player's last dispatch lead, the rest keep their
    priority order (stable partition — with no current binding the
    priority order alone stands). Every other backend takes the early
    return above the filter — byte-identical behavior."""
    entries = [(h["key"], h.get("source_id"))
               for h in (getattr(track, "holds", None) or []) if h.get("key")]
    if not entries and track.stream_key:
        entries = [(track.stream_key, None)]
    if not output_requires_plex():
        return [k for k, _ in entries]
    plex_ids = _plexplayer_source_ids_sync()

    def _src(key: str, sid) -> str:
        # Holds snapshots carry source_id; the bare stream_key fallback (and
        # any legacy hold without one) is attributed via its compound-key
        # prefix — for Plex sources the source_id IS the server machine_id
        # and every key is "{machine_id}:{...}".
        if sid:
            return sid
        return key.split(":", 1)[0] if ":" in key else ""

    attributed = [(k, _src(k, s)) for k, s in entries]
    filtered = [(k, s) for k, s in attributed if s in plex_ids]
    # S-5: last_dispatch_server is a plain sync read on the backend's own
    # session struct — the only guard needed is the pre-setup() None.
    bound = (plexplayer_backend.last_dispatch_server()
             if plexplayer_backend else None)
    if bound:
        filtered.sort(key=lambda e: 0 if e[1] == bound else 1)  # stable
    return [k for k, _ in filtered]


def _backend_type_of(backend) -> str | None:
    """Which module singleton ``backend`` is ("direct" / "chromecast" /
    "dlna" / "airplay" / "plexplayer"), or None for a foreign instance. The output-session
    supervisor's reconnect loop (plan U3) keys its per-backend attach
    mechanics and cache seeding off this — identity comparison against the
    singletons, so a test fake patched into the module resolves too."""
    if backend is None:
        return None
    for name in ("direct", "chromecast", "dlna", "airplay", "plexplayer"):
        if backend is globals().get(f"{name}_backend"):
            return name
    # Server-fed backends live in the lazy cache, not a module global (U2).
    for sf_type, inst in _server_fed_backends.items():
        if backend is inst:
            return sf_type
    return None


def _output_probe():
    """The active backend's reachability probe as the supervisor's ``ProbeFn``,
    or None when the backend has none (supervisor plan U2).

    hasattr-guarded like the watcher's ``register_resolved`` chain — backends
    opt in by implementing ``probe_liveness()`` (async → ``(reachable,
    transport_state | None)``). Consumed by three callers: ``dispatch_play``
    (the U1 deadline-extension probe), ``_play_with_fallback``'s holder
    tie-breaker, and the session classifier."""
    backend = output_router.active
    probe = getattr(backend, "probe_liveness", None) if backend is not None else None
    return probe if callable(probe) else None


async def dispatch_play(url: str, track, *, play_recorded: bool = False,
                        holder_key: str | None = None) -> None:
    """Dispatch one track to the active output, reporting it to the output-
    session supervisor (2026-07-11 supervisor plan U1).

    The single dispatch chokepoint for every play-start entry point (natural
    advance via ``_play_with_fallback``, admin Skip, admin Skip Back). The play
    is NOT counted here: ``record_play`` fires only from the supervisor's
    confirmed-start chokepoint once the backend reports actual playback —
    "command accepted" is never proof of audio. ``play_recorded`` is the R19
    mark: a resume path replaying an already-counted item sets it so the
    chokepoint skips counting. The active backend's reachability probe rides
    along (U2) so the confirmation deadline's R15 extension and the outage
    classifier get real per-backend probes.

    A dispatch that raises is withdrawn from the supervisor before the error
    propagates, so a failed holder/entry point cannot age into a spurious
    outage-suspected emission.

    ``holder_key`` is the CURRENT attempt's holder key (2026-08-04-002 plan
    U3 — the single-selection-authority handshake the plexplayer backend's
    module docstring documents): backends exposing ``set_dispatch_holder``
    receive it right before play(); the hand-off is unconditional — an
    explicit None clears any stale key from a superseded dispatch — and the
    backend consumes it one-shot. The key is deposited on the router's
    EFFECTIVE backend (pending-or-active — review fix PLX-1): play() runs
    swap_pending() first, so under a deferred switch the pending backend is
    the one that will consume it; targeting ``active`` handed the key to
    the outgoing backend instead. Backends without the hook (all four
    existing ones) are byte-identical."""
    from app.output import session
    supervisor = session.get_supervisor()
    token = supervisor.on_dispatched(track, play_recorded=play_recorded,
                                     probe=_output_probe())
    try:
        setter = getattr(output_router.effective_backend(),
                         "set_dispatch_holder", None)
        if callable(setter):
            setter(holder_key)
        await output_router.play(url, track)
    except BaseException:
        supervisor.on_dispatch_failed(token)
        raise


async def _play_with_fallback(item, client) -> bool:
    """Try each holder in priority order; return True once one plays (R12/R13).

    Re-raises ``DeviceNotReadyError`` (no output device → halt the advance, not a
    holder problem). Returns False when no holder serves, so the caller can skip
    the item. Each attempt is reported to the output-session supervisor via
    ``dispatch_play``; the play is counted only at the supervisor's
    confirmed-start chokepoint (plan U1), never here at dispatch.

    U2 (R15 tie-breaker): a holder failure is ambiguous — bad media or dead
    device. Probe the device before consuming another holder; unreachable
    makes this a device-level failure (``DeviceLostError`` → the caller's
    outage hold), never the track's fault. A probe that itself blows up (or a
    backend without one) yields no evidence — keep today's holder-fallback
    behavior so a broken probe can't freeze playback. The probe runs at most
    ONCE per invocation (this all happens under ``_advance_lock`` — N failing
    holders must not stack N slow probes); the first verdict is reused."""
    from app.output.base import DeviceLostError, DeviceNotReadyError
    play_recorded = bool(getattr(item, "play_recorded", False))
    reachable: bool | None = None
    for key in _holder_keys(item.track):
        try:
            url = _make_stream_url(key, client)
        except KeyError:
            # The key's prefix names no registered source: the server vanished
            # (plex.tv stopped sharing it, health plan U5 / #44) after this
            # track was queued. Not the device's fault -- no tie-breaker probe
            # -- and not a holder that can be retried: on to the next holder,
            # and the caller skips the item when none is left. Before U5 this
            # call sat outside the try and the KeyError escaped the advance
            # task instead of becoming a skip.
            _log.warning("Holder %s for %r names no registered source; trying "
                         "next holder", key, item.track.title)
            continue
        try:
            await dispatch_play(url, item.track, play_recorded=play_recorded,
                                holder_key=key)
            # The R19 mark protected THIS pending play; consume it so a later
            # organic replay (e.g. Skip Back after it finishes) counts again.
            # Safe: any re-hold re-stamps the mark from the supervisor's
            # dispatch state, which captured play_recorded before this clear.
            item.play_recorded = False
            return True
        except DeviceNotReadyError:
            raise
        except Exception:
            _log.warning("Holder %s failed for %r; trying next holder", key, item.track.title)
            if reachable is None:
                probe = _output_probe()
                if probe is None:
                    reachable = True  # no probe — no evidence, keep fallback
                else:
                    try:
                        reachable, _transport = await probe()
                    except Exception:
                        _log.debug("holder tie-breaker probe failed", exc_info=True)
                        reachable = True  # no evidence — don't hold on a broken probe
            if not reachable:
                raise DeviceLostError(
                    f"output device unreachable after holder failure for "
                    f"{item.track.title!r}"
                )
    return False


async def _resume_radio_hold() -> None:
    """Resume the track queue after a radio station stops (radio plan U3, FE-2).

    No existing seam resumes a bare-``hold_current`` paused queue: ``_do_advance``
    early-returns under a hold and is EOS-driven, and ``session.manual_resume``
    is gated by the outage flag radio deliberately never sets. So this is the
    explicit radio-resume dispatch: pop the held front into ``current`` via
    ``queue_engine.advance()`` (it retires nothing — ``current`` is None while
    held, so ``advance`` just promotes the front) and play it from 0:00 through
    ``_play_with_fallback`` (ADV-2).

    ``_play_with_fallback`` honors the held item's ``play_recorded`` mark (no
    double-count on resume — R8) and, if the held source died during a long
    station session, degrades to skip (try the next item) or an outage hold
    (``DeviceNotReadyError`` → ``enter_output_hold``) rather than raising. Called
    only by ``RadioSession.stop()`` AFTER it has cleared ``radio_active`` — the
    gate must be down or ``_play_with_fallback``'s own effects would be inert.

    No-op on an empty queue (an empty-queue takeover held nothing) and, like
    ``_do_advance``, runs under ``_advance_lock`` so it can't race a real EOS
    advance.
    """
    from app.output.base import DeviceNotReadyError
    from app.output import session as output_session
    async with _advance_lock:
        for _ in range(_MAX_CONSECUTIVE_FAILURES):
            if output_session.output_hold_active():
                return  # a hold landed while consuming failures (mirror _do_advance)
            next_item = await queue_engine.advance()
            if not next_item:
                return  # empty queue — nothing was held; return to idle cleanly
            client = await get_plex_client()
            if not client:
                return
            try:
                if await _play_with_fallback(next_item, client):
                    return
            except DeviceNotReadyError as exc:
                _log.warning(
                    "_resume_radio_hold: device-level failure (%s: %s) — outage hold",
                    type(exc).__name__, exc,
                )
                await output_session.enter_output_hold("dispatch_failed")
                return
            _log.warning("Radio resume: all holders failed for %r; skipping",
                         next_item.track.title)
            await _emit_track_skipped(next_item.track)
        _log.error("_resume_radio_hold: gave up after %d consecutive failures",
                   _MAX_CONSECUTIVE_FAILURES)


async def _trigger_auto_advance() -> None:
    """Triggered when the queue gains items while playback is idle.

    Guards against double-invocation: _auto_advance_pending is set True before this
    task is created, and cleared in finally so future queue_changed events can re-arm.
    """
    global _auto_advance_pending
    try:
        if not queue_engine.state.is_playing and queue_engine.queue:
            await _do_advance()
    finally:
        _auto_advance_pending = False


# ── genre cache background refresh ───────────────────────────────────────────

_genre_refresh_running = False


async def cache_is_fresh(setting_key: str, ttl_s: int = CACHE_TTL_S) -> bool:
    """True when the cache stamped at `setting_key` was computed within `ttl_s`.

    Missing or unparseable stamp → not fresh (so a cold cache always recomputes).
    Used at the read call sites to gate the stale-while-revalidate refresh so a
    warm cache does zero Plex work (gentle-on-Plex U2/U3)."""
    from app import database
    stamp = await database.get_setting(setting_key)
    if not stamp:
        return False
    try:
        computed = datetime.fromisoformat(stamp)
        # TypeError guards a naive (tz-less) legacy/hand-edited stamp: we only
        # ever write tz-aware stamps, but subtracting naive from aware raises —
        # degrade to "not fresh" (recompute) rather than 500 the endpoint.
        return (datetime.now(timezone.utc) - computed).total_seconds() < ttl_s
    except (ValueError, TypeError):
        return False


async def stamp_cache(setting_key: str) -> None:
    """Record 'computed just now' for a cache, in one canonical timestamp format."""
    from app import database
    await database.set_setting(setting_key, datetime.now(timezone.utc).isoformat())


async def _refresh_genre_cache() -> None:
    global _genre_refresh_running
    from app import database
    try:
        # Source-neutral genres (plan U13): in a catalog install, genre counts
        # come from the merged catalog's track tags (Plex styles is a native
        # specialization the floor doesn't reach). Recompute + restamp, done.
        if await catalog_active():
            from app.catalog import views
            await database.set_genre_cache(await views.genres())
            await stamp_cache("genre_cache_computed_at")
            return
        client = await get_plex_client()
        if not client:
            return
        libs = await database.get_effective_enabled_libraries()
        if not libs:
            return
        results = await asyncio.gather(
            *[client.get_styles_with_counts(lib["section_key"]) for lib in libs],
            return_exceptions=True,
        )
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for batch in results:
            if isinstance(batch, BaseException):
                continue
            for item in batch:
                norm = item["name"].lower()
                counts[norm] = counts.get(norm, 0) + item["count"]
                names.setdefault(norm, item["name"])
        merged = [{"name": names[k], "count": v} for k, v in counts.items() if v > 0]
        merged.sort(key=lambda x: x["count"], reverse=True)
        await database.set_genre_cache(merged)
        await stamp_cache("genre_cache_computed_at")
    except Exception:
        _log.exception("Genre cache refresh failed")
    finally:
        _genre_refresh_running = False


def trigger_genre_refresh() -> None:
    """Fire-and-forget genre cache refresh. No-op if a refresh is already in-flight."""
    global _genre_refresh_running
    if _genre_refresh_running:
        return
    _genre_refresh_running = True
    task = asyncio.create_task(_refresh_genre_cache())
    task.add_done_callback(_log_task_exc)


# ── credit cache background refresh (2026-06-10 per-track credits plan U2) ───

_credit_refresh_running = False


async def _refresh_credit_cache() -> None:
    """Scan every enabled library's tracks for per-track credits and rebuild
    the credit_cache. Background-only — NEVER called inline on a request
    path; a section-wide track pull is too heavy for that (unlike the genre
    refresh's styles query)."""
    global _credit_refresh_running
    from app import database
    try:
        client = await get_plex_client()
        if not client:
            return
        libs = await database.get_effective_enabled_libraries()
        if not libs:
            return
        results = await asyncio.gather(
            *[client.get_tracks(lib["section_key"]) for lib in libs],
            return_exceptions=True,
        )
        # A fully-failed scan must not wipe a good cache: bail before the
        # atomic replace when every library errored.
        if results and all(isinstance(b, BaseException) for b in results):
            _log.warning("Credit cache refresh: all libraries failed; cache untouched")
            return
        rows: dict[tuple[str, str], dict] = {}
        for batch in results:
            if isinstance(batch, BaseException):
                continue
            for t in batch:
                credit = (t.artist or "").strip()
                release_artist = (t.album_artist or "").strip()
                # Post-U1, Track.artist IS the per-track credit when one
                # exists; a row is index-worthy only when it differs from
                # the release artist (case-insensitive) and both ends are
                # usable.
                if not credit or not t.album_id:
                    continue
                if credit.lower() == release_artist.lower():
                    continue
                key = (credit.lower(), t.album_id)
                rows.setdefault(key, {
                    "name": credit,
                    "name_lower": credit.lower(),
                    "album_id": t.album_id,
                    "album_title": t.album or "",
                    "album_artist": release_artist,
                    "album_thumb": t.thumb,
                    "album_year": t.year,
                    "server_name": t.server_name or None,
                })
        await database.set_credit_cache(list(rows.values()))
        await stamp_cache("credit_cache_computed_at")
        _log.info("Credit cache refreshed: %d act-release rows", len(rows))
    except Exception:
        _log.exception("Credit cache refresh failed")
    finally:
        _credit_refresh_running = False
        # The roster is an input to the ARTISTS answer, and this refresh
        # completes AFTER the response that triggered it -- so a rebuild armed
        # by the same rescan would have captured the pre-crawl roster.
        trigger_prepared_browse_rebuild()


def trigger_credit_refresh() -> None:
    """Fire-and-forget credit cache refresh. Single-flighted — no-op while a
    scan is in flight, so guest-reachable call sites cannot stack
    concurrent full-library track pulls (review fix, security)."""
    global _credit_refresh_running
    if _credit_refresh_running:
        return
    _credit_refresh_running = True
    task = asyncio.create_task(_refresh_credit_cache())
    task.add_done_callback(_log_task_exc)


# ── browse index background refresh (2026-06-21 browse-index plan U2) ────────

_browse_index_refresh_running = False


def _build_browse_index_rows(libs_data: list) -> tuple[list[dict], list[dict]]:
    """Pure transform: (server_name, section_key, artists, albums) tuples →
    (artist_rows, album_rows) ready for database.set_browse_index. No I/O, so
    it is unit-testable with fake Artist/Album objects.

    Both the artist base_key and an album's artist_base_key derive from the
    SAME browse_base_key over the artist name (album.artist == parentTitle ==
    the release artist), so get_browse_albums_for_artist(artist.base_key)
    reproduces today's "albums whose parent is this artist" set."""
    from app.plex.client import browse_base_key
    artist_rows: list[dict] = []
    album_rows: list[dict] = []
    from app.album_fold import with_release_type
    for entry in libs_data:
        # The sixth field, the library's release-type report, is optional.
        server_name, section_key, artists, albums, album_counts, release_types = (
            (*entry, None)[:6])
        for a in artists:
            artist_rows.append({
                "artist_id": a.id,
                "title": a.title,
                "base_key": browse_base_key(a.title),
                "thumb": a.thumb,
                "release_count": a.release_count,
                "server_name": server_name,
                "section_key": section_key,
            })
        for alb in albums:
            album_rows.append({
                "album_id": alb.id,
                "title": alb.title,
                "title_base": browse_base_key(alb.title),
                "artist": alb.artist,
                "artist_base_key": browse_base_key(alb.artist),
                "year": alb.year,
                "thumb": alb.thumb,
                "subtype": with_release_type(alb.id, alb.subtype, release_types),
                "added_at": alb.added_at,
                # Fill track_count from actual track membership only when the
                # source left it None: Plex's newer music agent omits leafCount
                # from the bulk album listing, so alb.track_count is None
                # library-wide and same-title album/single releases can no longer
                # be told apart, collapsing in _group_albums (ce-debug
                # 2026-08-10). A real leafCount (older agent) or a source that
                # supplies its own count is left untouched.
                "track_count": (alb.track_count if alb.track_count is not None
                                else (album_counts or {}).get(alb.id)),
                "server_name": server_name,
                "section_key": section_key,
            })
    return artist_rows, album_rows


async def _refresh_browse_index() -> None:
    """Rebuild the cross-server browse index from BULK per-section crawls — one
    get_artists + one get_albums call per enabled library, NOT per-artist pulls.
    Background-only (a section-wide album pull is too heavy for a request path),
    single-flighted by trigger_browse_index_refresh. Clones the credit-cache
    refresh shape, including the 'all libraries failed → don't wipe a good
    index' guard."""
    global _browse_index_refresh_running, _browse_index_gen, _browse_refresh_failed
    global _browse_counts_degraded
    from app import database
    try:
        client = await get_plex_client()
        if not client:
            return
        enabled_keys = {lib["section_key"] for lib in await database.get_effective_enabled_libraries()}
        if not enabled_keys:
            # Nothing effectively enabled (all libraries disabled or all sources vetoed):
            # clear the index BEFORE hitting the network, so a whole-source OFF still hides
            # its browse content even when Plex is transiently unreachable (Libraries-panel U2).
            await database.set_browse_index([], [])
            await stamp_cache("browse_index_computed_at")
            _browse_index_gen += 1
            await _rebuild_artist_grouping()
            _browse_refresh_failed = False  # intentional clear = success (audit F2)
            _browse_counts_degraded = {}  # nothing enabled → nothing to group
            return
        all_libs = await client.get_libraries()
        libs = [l for l in all_libs if l.key in enabled_keys]
        if not libs:
            return
        artist_results = await asyncio.gather(
            *[client.get_artists(l.key) for l in libs], return_exceptions=True
        )
        album_results = await asyncio.gather(
            *[client.get_albums(l.key) for l in libs], return_exceptions=True
        )
        # Per-album track counts derived from the track listing — Plex's newer
        # music agent no longer returns leafCount on the bulk album listing, so
        # this restores the content signal same-title album/single grouping needs
        # (ce-debug 2026-08-10). Genuinely best-effort: each leg is wrapped so ANY
        # failure — including a source that doesn't implement it (which raises
        # synchronously in a bare comprehension and would bypass gather's
        # return_exceptions, failing the WHOLE refresh) — degrades to {} and never
        # blocks the index replace. It is NOT part of the don't-wipe gate below.
        degraded: dict[str, str] = {}

        async def _safe_album_counts(lib):
            try:
                return await client.get_album_track_counts(lib.key)
            except Exception:
                _log.warning(
                    "album track-count crawl failed for %s — same-title grouping "
                    "degrades to title-only until the next scan", lib.key, exc_info=True,
                )
                # Record WHICH library, so the admin sees more than a boolean.
                # This failure used to be invisible outside this log line: the
                # refresh reports success, refresh_failed stays false, and album
                # dedup is silently off for that whole source (#61).
                degraded[lib.key] = (
                    f"{lib.server_name}: {lib.title}" if lib.server_name else lib.title
                )
                return {}
        async def _safe_album_types(lib):
            try:
                return await client.get_album_release_types(lib.key)
            except Exception:
                _log.warning(
                    "album release-type crawl failed for %s — its albums stay "
                    "untyped until the next scan", lib.key, exc_info=True,
                )
                return None
        count_results, type_results = await asyncio.gather(
            asyncio.gather(*[_safe_album_counts(l) for l in libs]),
            asyncio.gather(*[_safe_album_types(l) for l in libs]),
        )
        # Require BOTH an artist call AND an album call to have succeeded before
        # the atomic replace — never install a PARTIAL index. An asymmetric
        # failure (e.g. every section-wide album query times out while the artist
        # lists return) would otherwise install an artists-only index AND stamp it
        # fresh, so drill-ins show "no releases" with no live fallback until the
        # 6h TTL or a manual Rescan. An empty library is fine: an empty list is a
        # success, not an exception. (Tightens the credit-cache don't-wipe guard
        # for this two-call crawl — review finding #1.)
        artists_ok = any(not isinstance(r, BaseException) for r in artist_results)
        albums_ok = any(not isinstance(r, BaseException) for r in album_results)
        if not (artists_ok and albums_ok):
            # Soft-fail surfacing (audit F2): the don't-wipe guard bails without
            # raising — the most common real failure (unreachable source). Flag it.
            _browse_refresh_failed = True
            _log.warning(
                "Browse index refresh: artists_ok=%s albums_ok=%s — index untouched",
                artists_ok, albums_ok,
            )
            return
        libs_data = []
        for lib, ar, br, cr, tr in zip(libs, artist_results, album_results, count_results,
                                       type_results):
            artists = ar if not isinstance(ar, BaseException) else []
            albums = br if not isinstance(br, BaseException) else []
            libs_data.append((lib.server_name, lib.key, artists, albums, cr,
                              tr if isinstance(tr, dict) else None))
        artist_rows, album_rows = _build_browse_index_rows(libs_data)
        await database.set_browse_index(artist_rows, album_rows)
        await stamp_cache("browse_index_computed_at")
        # Roster changed: invalidate the old grouping signature and rebuild the
        # map for the fresh roster (plan U2). Bump first so the rebuild stamps
        # the new generation; both are in-memory, off-request.
        _browse_index_gen += 1
        await _rebuild_artist_grouping()
        # Published only once the index is actually installed, so a refresh that
        # bailed at the don't-wipe gate leaves the previous verdict standing
        # rather than reporting on grouping that never changed.
        _browse_counts_degraded = degraded
        _log.info(
            "Browse index refreshed: %d artists, %d albums%s",
            len(artist_rows), len(album_rows),
            f" — track counts unavailable for {len(degraded)} librar"
            f"{'y' if len(degraded) == 1 else 'ies'}, album grouping degraded"
            if degraded else "",
        )
        _browse_refresh_failed = False  # own success clears own flag only (audit F2)
    except Exception:
        _browse_refresh_failed = True
        _log.exception("Browse index refresh failed")
    finally:
        _browse_index_refresh_running = False
        # The prepared answer derives from this index, so arm a rebuild here --
        # the real "library contents changed" seam. Deliberately NOT inside
        # _rebuild_artist_grouping, which is also reached from a guest drill-in
        # self-heal: arming there lets ordinary guest navigation kick off a
        # full rebuild. Correctness never depends on this landing; the
        # signature guard already makes a missed arming slow, not wrong.
        trigger_prepared_browse_rebuild()


def trigger_browse_index_refresh() -> None:
    """Fire-and-forget browse-index rebuild. Single-flighted — no-op while a
    crawl is in flight, so concurrent triggers (stale read, Rescan, library
    toggle) cannot stack full-library crawls (mirrors trigger_credit_refresh)."""
    global _browse_index_refresh_running
    if _browse_index_refresh_running:
        return
    _browse_index_refresh_running = True
    task = asyncio.create_task(_refresh_browse_index())
    task.add_done_callback(_log_task_exc)


def browse_index_building() -> bool:
    """True while a browse-index crawl is in flight — for the admin status
    badge (plan U6). Accessor so callers don't reach into the module global."""
    return _browse_index_refresh_running


# ── unified catalog background refresh (2026-06-27 multi-source plan U6) ──────
# Runs ALONGSIDE the browse-index refresh during Phase B: the catalog is the
# track-grained, multi-source store U8 switches browse/search onto, but until a
# new source type validates the browse-index is retained for rollback (plan U7),
# so both populate from their triggers. Mirrors the browse-index refresh shape
# (single-flight + don't-wipe guard, the latter living in scan.scan_and_replace).

_catalog_refresh_running = False

# Fresh-install audit F2 (2026-08-06): refresh failures were logs-only while
# the rescan endpoint returned {"ok": true} — silent. Per-refresher failure
# flags, each cleared ONLY by its own refresher's success (a catalog success
# must never clear a standing browse-index failure). The values are booleans —
# a fixed, sanitized sentinel by construction: scan_status() reaches the
# UNAUTHENTICATED guest endpoint, so no exception text may ever flow here
# (raw exceptions stay in the ERROR log).
_catalog_refresh_failed = False
_browse_refresh_failed = False
# {section key -> human label} for libraries whose album track-count crawl failed
# on the most recent installed browse index. Non-empty means album grouping for
# those libraries is running on carried-forward or absent counts, so same-title
# releases may render as separate rows (#61). Deliberately NOT folded into
# _browse_refresh_failed: the index itself is fine, and conflating the two would
# tell an admin their library is stale when it is merely grouped coarsely.
_browse_counts_degraded: dict[str, str] = {}


async def _refresh_catalog() -> None:
    global _catalog_refresh_running, _catalog_refresh_failed
    from app import database
    from app.api import guest as _guest_api
    from app.catalog import scan
    # Generation guard (docs/solutions/design-patterns/async-refresh-must-
    # generation-guard-against-invalidation.md): the registry and enabled keys
    # below are a snapshot of the source set at crawl start. If a source
    # reconfiguration lands mid-crawl (invalidate_plex_client bumps the
    # counter — a Plex server vanishing, a library toggled), replace_catalog
    # has already written the OLD world back, so run again instead of trusting
    # it (2026-11-22 review #2).
    gen = _guest_api._enabled_libs_gen
    rerun = False
    try:
        registry = await get_plex_client()
        if not registry:
            return
        # Effective enabled-library keys = enabled libraries minus any whose source
        # is vetoed (disabled_sources), applied to EVERY source type uniformly so a
        # whole-source OFF switch excludes it from the rebuilt catalog. An empty set
        # (all disabled/vetoed) makes scan_and_replace clear the catalog, not bail.
        # (Libraries-panel U2.)
        enabled_keys = {lib["section_key"] for lib in await database.get_effective_enabled_libraries()}
        replaced = await scan.scan_and_replace(registry, enabled_keys)
        # Soft-fail surfacing (audit F2): scan_and_replace returning False with
        # sources connected is the don't-wipe guard — every section failed (the
        # dead-server case, swallowed per-section by _safe). No exception ever
        # raises on that path, so hook the verdict here. False with NO sources
        # is a normal empty install, not a failure.
        _catalog_refresh_failed = (
            not replaced and bool(getattr(registry, "sources", None) or [])
        )
        if _guest_api._enabled_libs_gen != gen:
            rerun = True
            _log.info("Catalog refresh: source set changed during the crawl — running again")
        if replaced:
            await stamp_cache("catalog_computed_at")
            # R12 mid-session re-validation (2026-08-04-002 plexplayer plan
            # U6): a rescan can strip the last enabled-Plex hold of already-
            # queued tracks (source removed, library disabled, track gone
            # from the server). While a Plex player is the selected output
            # those entries can never play — auto-remove them now, with an
            # admin notice, instead of letting the queue accumulate dead
            # entries the switch-time confirm already promised away (F1).
            # Best-effort: a re-validation failure must not mark the whole
            # refresh failed (the catalog itself replaced fine).
            try:
                await revalidate_plex_queue(trigger="rescan")
            except Exception:
                _log.warning("post-rescan queue re-validation failed",
                             exc_info=True)
    except Exception:
        _catalog_refresh_failed = True
        _log.exception("Catalog refresh failed")
    finally:
        _catalog_refresh_running = False
        # Catalog content is an input to the multi-source answer, and like the
        # credit crawl this lands after the response that triggered it.
        trigger_prepared_browse_rebuild()
        if rerun:
            trigger_catalog_refresh()


def trigger_catalog_refresh() -> None:
    """Fire-and-forget unified-catalog rebuild. Single-flighted (mirrors
    trigger_browse_index_refresh) so concurrent triggers can't stack full
    cross-source crawls."""
    global _catalog_refresh_running
    if _catalog_refresh_running:
        return
    _catalog_refresh_running = True
    task = asyncio.create_task(_refresh_catalog())
    task.add_done_callback(_log_task_exc)


def catalog_building() -> bool:
    """True while a catalog crawl is in flight — for the admin scan-status badge
    (plan U15). Accessor so callers don't reach into the module global."""
    return _catalog_refresh_running


async def scan_status() -> dict:
    """Snapshot of catalog/scan state for the onboarding + scan-status surfaces
    (plan U15/R19/R20). Source-neutral and the single source of truth for both
    the guest empty-state picker and the admin scan badge:

      - ``sources``  number of connected sources (0 = nothing connected → R19
        zero-source state)
      - ``scanning`` a catalog crawl is in flight (first scan or a rescan)
      - ``scanned``  at least one catalog scan has completed (the
        ``catalog_computed_at`` stamp exists)
      - ``empty``    the catalog has no tracks
      - ``refresh_failed`` the most recent catalog OR browse-index refresh
        failed (per-refresher flags, each cleared only by its own success;
        boolean sentinel — never exception text, this payload is
        guest-reachable; audit F2)

    ``empty``/``scanned`` describe the catalog floor; a native Plex-only install
    never populates it, so the guest browse consults this only to choose an
    empty-state message when a browse response itself came back empty (the
    distinction the four R19/R20 states need)."""
    from app import database
    from app.catalog import store
    reg = await get_plex_client()
    sources = len(getattr(reg, "sources", []) or []) if reg else 0
    return {
        "sources": sources,
        "scanning": _catalog_refresh_running,
        "scanned": bool(await database.get_setting("catalog_computed_at")),
        "empty": await store.is_empty(),
        "refresh_failed": _catalog_refresh_failed or _browse_refresh_failed,
        # Boolean ONLY — this payload is guest-reachable, so it carries no
        # library or server names (see the docstring's sentinel rule). The
        # admin route adds the affected libraries on its own side.
        "grouping_degraded": bool(_browse_counts_degraded),
        # Stamp + pattern-rules digest: the Playlist tab keys its cached
        # match results on it, so a rescan OR a rule save expires them.
        "catalog_version": await catalog_version(),
    }


def grouping_degraded_libraries() -> list[str]:
    """Human labels for libraries whose album track-count crawl failed.

    ADMIN-ONLY. These are library and server names; they must never be added to
    :func:`scan_status`, which is guest-reachable and contractually limited to
    boolean sentinels.
    """
    return sorted(_browse_counts_degraded.values())


# ── artist grouping map (rule-norm → base_keys; 2026-06-22 plan U1) ──────────
# Derived, signature-guarded, best-effort cache that lets the artist drill-in
# resolve rule-merged sibling base-keys with an O(1) lookup instead of
# normalizing the WHOLE roster per request (review finding #2). The signature
# ties the map to the (browse-index generation, active rules) it was built
# under; the drill-in consults the map ONLY when the signature matches current,
# else falls back to the live per-request scan — so a stale map can never return
# wrong/fewer releases (plan R5). Held as ONE tuple reference so a concurrent
# read sees either the whole old or whole new (sig, map), never a torn pair (R7).

_browse_index_gen: int = 0
_artist_grouping: tuple | None = None  # ((index_gen, rules_sig), {norm: set(base_key)})


def browse_index_gen() -> int:
    """Monotonic counter of browse-index replacements — one half of the
    grouping-map signature. Bumped on each set_browse_index (see
    _refresh_browse_index)."""
    return _browse_index_gen


def rules_sig(compiled) -> str:
    """Stable signature of the active compiled pattern rules — the other half of
    the grouping-map signature. Changes iff the rule set changes. The compiled
    rules are tiny, so repr() is a cheap, deterministic key."""
    return repr(compiled)


async def catalog_version() -> str | None:
    """Version key for anything a client derives from a catalog match: the
    computed-at stamp joined with a digest of the active pattern rules, or None
    before the first scan. A rescan moves the stamp; a rule save moves the
    digest without a rescan, which is what the Playlist tab's cached match
    results need, because the rules shape every match tier. Timestamp and hex
    only, so the guest-reachable scan-status payload still names no library."""
    import hashlib
    from app import database
    from app.normalize import compile_rules
    stamp = await database.get_setting("catalog_computed_at")
    if not stamp:
        return None
    digest = hashlib.sha1(rules_sig(compile_rules(await database.get_pattern_rules())).encode()).hexdigest()[:12]
    return f"{stamp}|{digest}"


def _build_artist_grouping(rows: list[dict], compiled) -> dict:
    """Pure: roster rows (from database.get_browse_artists()) + compiled rules →
    {rule_norm: set(base_key)}. Uses the SAME normalization as the drill-in's
    _norm (normalize + strip) so map keys line up with lookup keys. No I/O —
    unit-testable with fake rows."""
    from app.normalize import normalize
    out: dict[str, set] = {}
    for r in rows:
        norm = normalize(r.get("title"), compiled).strip()
        out.setdefault(norm, set()).add(r.get("base_key"))
    return out


def _swap_artist_grouping(signature, mapping: dict) -> None:
    """Atomically install a freshly-built grouping under `signature`. Single
    global-reference assignment → concurrent drill-in reads see whole-old or
    whole-new, never a half-built map (R7)."""
    global _artist_grouping
    _artist_grouping = (signature, mapping)


def get_artist_grouping(signature) -> dict | None:
    """Return the grouping map IFF it was built under `signature`
    (= (browse_index_gen(), rules_sig(compiled))); else None. This guard is what
    makes the drill-in's use of the map parity-safe: any drift (startup before
    first build, mid-rebuild race, rules changed but map not yet rebuilt) yields
    None → the caller falls back to the proven per-request scan (plan R4/R5)."""
    g = _artist_grouping
    if g is not None and g[0] == signature:
        return g[1]
    return None


_grouping_rebuild_running = False


async def _rebuild_artist_grouping() -> None:
    """Rebuild + swap the grouping map from the current stored roster and active
    rules, stamped with the FULL (browse_index_gen, rules_sig) signature. DB +
    in-memory only (no Plex). Called inline by the index refresh (gen already
    bumped) and by the rule-save trigger (gen unchanged, rules_sig advanced) —
    both stamp the full signature via this one path."""
    from app import database
    from app.normalize import compile_rules
    try:
        rows = await database.get_browse_artists()
        compiled = compile_rules(await database.get_pattern_rules())
        mapping = _build_artist_grouping(rows, compiled)
        _swap_artist_grouping((browse_index_gen(), rules_sig(compiled)), mapping)
    except Exception:
        _log.exception("Artist grouping rebuild failed")


def trigger_artist_grouping_rebuild() -> None:
    """Fire-and-forget grouping-map rebuild for the rule-save path. Single-
    flighted. Correctness never depends on it landing: the drill-in's signature
    guard falls back to the live scan until the new map is in place (plan R4/R5)."""
    global _grouping_rebuild_running
    if _grouping_rebuild_running:
        return
    _grouping_rebuild_running = True

    async def _run():
        global _grouping_rebuild_running
        try:
            await _rebuild_artist_grouping()
        finally:
            _grouping_rebuild_running = False

    task = asyncio.create_task(_run())
    task.add_done_callback(_log_task_exc)


# ── prepared browse answer ───────────────────────────────────────────────────
#
# The finished browse answer, derived once per input change instead of once per
# request, and served only when a signature of every input it derives from
# matches. Readers COMPARE rather than trust a stamp, which is what makes a
# missed invalidation slow instead of wrong.
#
# Why this does not simply copy the grouping-map precedent above: that map has
# two inputs and controls both, so computing its signature after the build is
# safe. This has eight, and four of them (rules, exclusions, server order,
# enabled libraries) change without touching any generation counter. Composing
# the stored signature from CURRENT inputs after a ~3s build therefore lets a
# mid-build edit produce sig(new) beside bytes(old) -- a matching signature
# over a stale answer, cached in browsers under that validator. So the build
# snapshots its inputs first, derives only from the snapshot, and discards at
# install time unless EVERY component still matches.

# (facet, path) -> (signature, gzip bytes, raw byte length)
_prepared_browse: dict = {}
# The component values the hot path compares against, published by whoever
# last composed them. Keeping these in memory is not an optimisation: composing
# from sequential awaited reads would cost several serialized round-trips on
# the one shared connection for a response that may carry no body at all, and N
# sequential reads can digest an input state that never simultaneously existed.
_prepared_inputs = None
_prepared_failed: dict = {}
_prepared_rebuild_running = False
_prepared_rebuild_dirty = False
# One initial pass plus at most one re-run, for a trigger that landed
# mid-build. See the bounded loop in trigger_prepared_browse_rebuild.
_PREPARED_MAX_PASSES = 2
_prepared_served_live = 0
# Set by the API layer at import time so this module never imports it back.
_prepared_deriver = None


def set_prepared_deriver(fn) -> None:
    """Register the function that derives a facet's rows.

    The derivation lives in the API layer; this module owns the snapshot, the
    guard, the storage and the trigger. Injecting it keeps the dependency
    one-directional and lets every rule above be tested without a route.
    """
    global _prepared_deriver
    _prepared_deriver = fn


def _publish_prepared_inputs(inputs) -> None:
    """Install the component values the hot path reads. One global-reference
    assignment, so a concurrent request sees whole-old or whole-new."""
    global _prepared_inputs
    _prepared_inputs = inputs


def published_prepared_inputs():
    """What the request path compares against, or None before anything has
    composed them (cold process). None means fall back to live derivation,
    which is correct and merely slow."""
    return _prepared_inputs


def _publish_prepared_answer(facet: str, path: str, signature: str,
                             body_gzip: bytes, raw_len: int) -> None:
    global _prepared_browse
    nxt = dict(_prepared_browse)
    nxt[(facet, path)] = (signature, body_gzip, raw_len)
    _prepared_browse = nxt          # whole-old-or-whole-new for readers


def get_prepared_answer(facet: str, path: str, signature: str):
    """The stored bytes IFF they were built under `signature`, else None.

    Any drift -- cold process, mid-rebuild, an input changed, a logic-version
    bump -- yields None and the caller derives live. That is the escape hatch
    the whole design rests on.
    """
    entry = _prepared_browse.get((facet, path))
    if entry is not None and entry[0] == signature:
        return (entry[1], entry[2])
    return None


def note_prepared_served_live() -> None:
    """Count a fallback. A signature that never matches is otherwise invisible:
    zero benefit, higher cost, every test green."""
    global _prepared_served_live
    _prepared_served_live += 1


PREPARED_MULTISOURCE_SETTING = "prepared_browse_multisource"


async def _prepared_multisource_enabled() -> bool:
    """Whether the multi-source prepared answer is switched on.

    Default OFF, and a failed read also means off -- the safe direction for a
    cache on a code path no rig here can exercise.
    """
    from app import database
    try:
        raw = await database.get_setting(PREPARED_MULTISOURCE_SETTING)
    except Exception:
        return False
    return str(raw or "0") in ("1", "true", "True", "on")


async def _prepared_compose_inputs(path: str):
    """Compose the signature inputs from stored state. DB only, no network.

    Content components are digested over the rows actually stored rather than
    taken from the freshness stamps this repo writes -- those advance on every
    refresh whether or not a row changed, so a stamp-derived signature would
    self-invalidate several times a day and again on every restart, forcing a
    full re-derivation and a full multi-megabyte re-download each time.

    Digesting here rather than having each writer persist a digest keeps the
    writers untouched and reads from the same tables the answer is derived
    from, so the two cannot disagree. It is affordable because this runs at
    rebuild and publish time, never on the request path.
    """
    from app import browse_prepared as bp
    from app import database
    from app.normalize import compile_rules

    artists = await database.get_browse_artists()
    albums = await database.get_browse_albums()
    compiled = compile_rules(await database.get_pattern_rules())
    exclusions = await database.get_artist_exclusions()
    libs = await database.get_effective_enabled_libraries()
    servers = await database.get_plex_servers()
    credits = await database.get_credit_acts(va_only=True)

    catalog_content = ""
    registry = ""
    if path == bp.PATH_CATALOG:
        from app.catalog import store as catalog_store
        cat_albums = await catalog_store.get_albums()
        cat_artists = await catalog_store.get_artists()
        catalog_content = bp.digest_values(
            str(len(cat_artists)), str(len(cat_albums)),
            *[str(r.get("identity")) for r in cat_artists],
            *[str(r.get("identity")) for r in cat_albums])
        # Registry membership is REACHABILITY-derived, not configuration:
        # the multi-source album rows carry per-source labels read from the
        # live registry, and the serving-path selector itself is "is any
        # connected source non-Plex". A source that is briefly unreachable at
        # rebuild time would otherwise produce rows with downgraded source
        # attribution that then match the signature and serve fast to everyone.
        reg = await get_plex_client()
        srcs = getattr(reg, "sources", None) or []
        registry = bp.digest_values(*sorted(
            "%s|%s" % (getattr(x, "source_id", ""), getattr(x, "source_type", ""))
            for x in srcs))

    return bp.SignatureInputs(
        path=path,
        catalog_content=catalog_content,
        registry=registry,
        index_content=bp.digest_values(
            str(len(artists)), str(len(albums)),
            *[str(r.get("artist_id")) for r in artists],
            *[str(r.get("album_id")) for r in albums],
            *[str(r.get("track_count")) for r in albums]),
        rules=bp.digest_values(rules_sig(compiled)),
        exclusions=bp.digest_values(*sorted(str(e) for e in (exclusions or []))),
        enabled_libraries=bp.digest_values(
            *sorted(str(l.get("section_key")) for l in (libs or []))),
        server_order=bp.digest_values(
            *[f"{s.get('machine_id')}|{s.get('name')}|{s.get('owned')}"
              for s in (servers or [])]),
        credit_roster=bp.digest_values(
            *sorted(str(c.get("name_lower") or c.get("name"))
                    for c in (credits or []))),
    )


async def publish_prepared_inputs(path: str) -> None:
    """Compose and publish without rebuilding.

    Called at startup so the first request after a restart can match the row
    already in the database -- which is the stated reason for storing the
    answer there rather than in memory.
    """
    try:
        _publish_prepared_inputs(await _prepared_compose_inputs(path))
    except Exception:
        _log.exception("Publishing prepared-browse inputs failed")


async def _rebuild_prepared_browse() -> None:
    """Rebuild both facets. DB + in-memory only, no network.

    Being network-free is what makes this cheap enough to arm on an admin
    policy edit -- roughly three seconds of local work rather than a crawl.
    """
    global _prepared_rebuild_dirty
    from app import browse_prepared as bp
    from app import database

    path = bp.PATH_CATALOG if await catalog_active() else bp.PATH_NATIVE

    if path == bp.PATH_CATALOG and not await _prepared_multisource_enabled():
        # The rig this was validated on is all-Plex and cannot exercise the
        # multi-source derivation at all, and its rows are not a pure function
        # of the catalog tables (see the registry note above). So it stays
        # opt-in until it has been exercised against a synthetic non-Plex
        # source. Storing nothing means the path derives live -- today's
        # behaviour, unchanged.
        return

    # 1. Snapshot. Every later step reads this and nothing else.
    try:
        snapshot = await _prepared_compose_inputs(path)
    except Exception:
        _log.exception("Prepared-browse snapshot failed")
        _prepared_rebuild_dirty = True
        return

    built = {}
    for facet in (bp.FACET_ALBUMS, bp.FACET_ARTISTS):
        try:
            rows = await _prepared_deriver(facet, path, snapshot)
            loop = asyncio.get_running_loop()
            # Serialization and compression are CPU. An executor hop bounds
            # thread residency, not GIL residency -- a single large JSON encode
            # holds the GIL for its duration -- so this is necessary but not
            # sufficient, and the loop-lag budget is measured on hardware.
            raw = await loop.run_in_executor(None, bp.serialize, rows)
            packed = await loop.run_in_executor(None, bp.compress, raw)
            built[facet] = (bp.signature(facet, snapshot), packed, len(raw))
        except Exception:
            # Per facet, never keyed on "the rebuild ran": a guard of that
            # shape is what once emptied a populated table while reporting
            # success. A failure here leaves the previous answer serving.
            _log.exception("Prepared-browse rebuild failed for %s", facet)
            _prepared_failed[facet] = True
            _prepared_rebuild_dirty = True

    if not built:
        return

    # 2. The total guard. Recompose from live inputs and discard unless EVERY
    #    component still matches -- an index generation alone would miss four
    #    of them.
    try:
        current = await _prepared_compose_inputs(path)
    except Exception:
        _log.exception("Prepared-browse install check failed")
        _prepared_rebuild_dirty = True
        return
    if current != snapshot:
        _log.info("Prepared-browse result discarded: an input moved mid-build")
        _prepared_rebuild_dirty = True
        return

    for facet, (signature, packed, raw_len) in built.items():
        try:
            await database.set_prepared_browse(facet, path, signature, packed,
                                               raw_len)
            _publish_prepared_answer(facet, path, signature, packed, raw_len)
            _prepared_failed[facet] = False
        except Exception:
            _log.exception("Storing the prepared %s answer failed", facet)
            _prepared_failed[facet] = True
            _prepared_rebuild_dirty = True
    _publish_prepared_inputs(snapshot)


def trigger_prepared_browse_rebuild() -> None:
    """Fire-and-forget rebuild, single-flighted WITH a dirty re-arm.

    Every other trigger in this module simply no-ops while a build is in
    flight, which is correct for a crawl and wrong here: the dropped trigger is
    an invalidation, and the in-flight build is about to install a result
    computed before it. So a trigger arriving mid-build sets a dirty flag and
    exactly one further rebuild runs on completion.
    """
    global _prepared_rebuild_running, _prepared_rebuild_dirty
    if _prepared_rebuild_running:
        _prepared_rebuild_dirty = True
        return
    _prepared_rebuild_running = True

    async def _run():
        global _prepared_rebuild_running, _prepared_rebuild_dirty
        try:
            # BOUNDED. An unbounded loop spins forever when the rebuild fails
            # persistently, because failure sets the dirty flag -- "retry while
            # dirty" then never terminates and burns a core. One re-run is what
            # the design needs (a trigger that landed mid-build must not be
            # dropped); a durable failure waits for the next real trigger.
            for _ in range(_PREPARED_MAX_PASSES):
                _prepared_rebuild_dirty = False
                await _rebuild_prepared_browse()
                if not _prepared_rebuild_dirty:
                    break
        finally:
            _prepared_rebuild_running = False

    task = asyncio.create_task(_run())
    task.add_done_callback(_log_task_exc)


async def load_prepared_answers() -> None:
    """Re-publish the stored answers at startup.

    Without this the database row is write-only: the serving path compares
    against the in-memory copy, which is empty in a fresh process, so every
    request after a restart falls back to live derivation until a rebuild
    completes. That would make the stated reason for storing the answer in
    SQLite rather than memory -- "a warm first request after a restart" --
    simply untrue.

    Best-effort and never blocking: on any failure the answer is absent, which
    means live derivation, which is correct and merely slow.
    """
    from app import browse_prepared as bp
    from app import database
    try:
        path = bp.PATH_CATALOG if await catalog_active() else bp.PATH_NATIVE
        for facet in (bp.FACET_ALBUMS, bp.FACET_ARTISTS):
            row = await database.get_prepared_browse(facet, path)
            if row:
                _publish_prepared_answer(facet, path, row["signature"],
                                         row["body_gzip"], row["raw_len"])
        # Publish the inputs too, or nothing can match what was just loaded.
        _publish_prepared_inputs(await _prepared_compose_inputs(path))
    except Exception:
        _log.exception("Loading stored prepared-browse answers failed")


def drop_prepared_answers() -> None:
    """Forget the in-memory copies as well as the stored rows.

    Clearing only the table would leave the published bytes serving until the
    process restarted, so an operator-forced rebuild would look like it did
    nothing.
    """
    global _prepared_browse, _prepared_inputs
    _prepared_browse = {}
    _prepared_inputs = None


def prepared_browse_building() -> bool:
    return _prepared_rebuild_running


def prepared_browse_status() -> dict:
    """Operator-facing state.

    "current" below means "matches its inputs", NOT "matches the library": the
    Plex-connect flow fires no library-change signal, so the index itself can
    be known-stale while an answer built from it is perfectly current.
    """
    return {
        "building": _prepared_rebuild_running,
        "stored_facets": sorted(f for (f, _p) in _prepared_browse),
        "failed_facets": sorted(f for f, bad in _prepared_failed.items() if bad),
        "served_live": _prepared_served_live,
    }


def _seed_startup_address(backend, device_id: str, addr: dict):
    """Seed *backend*'s address cache from the persisted
    ``output_addr:{device_id}`` blob so the boot attach needs no discovery
    round (R3), and return a zero-arg **undo** callable that drops that seed
    again — or ``None`` when this backend has no boot-seedable cache
    (plexplayer reads its own persisted address inside ``set_device``).

    2026-08-20 plan U1 / R5: every seedable backend consults its address
    cache BEFORE falling through to discovery (Chromecast's ``_sync_connect``
    is the diagnosed case), so a seed left behind by a FAILED boot attach
    shadows anything discovery subsequently finds and makes the retry an
    exact repeat of the failure. The undo is scoped to *our* value: an entry
    a discovery arrival replaced while the attach ran is not ours to remove.

    A malformed blob raises out of here (missing host/port/location) BEFORE
    anything is written — the caller's except-and-fall-through to discovery
    is unchanged, and there is no half-written seed to undo.
    """
    from app.output.chromecast import ChromecastBackend
    from app.output.airplay import AirPlayBackend
    from app.output.dlna import DlnaBackend
    name = addr.get("name", device_id)
    if isinstance(backend, ChromecastBackend):
        cache = backend._dbus_index
        value = (name, addr["host"], int(addr["port"]))
    elif isinstance(backend, AirPlayBackend):
        # Empty TXT dict on cached-reconnect path: cliap2 will then
        # likely fail HAP pair-verify and surface a re-pair event on
        # stderr, which the watcher converts to an OutputChangedEvent.
        # That signals the user to rescan rather than silently using
        # a stale cached address.
        cache = backend._device_addr
        value = (name, addr["host"], int(addr["port"]), {})
    elif isinstance(backend, DlnaBackend):
        # DLNA's address is its description LOCATION URL (persisted
        # by DlnaBackend.set_device since supervisor plan U3).
        cache = backend._device_locations
        value = addr["location"]
    else:
        return None
    cache[device_id] = value

    def _undo() -> None:
        if cache.get(device_id) == value:
            del cache[device_id]

    return _undo


async def _startup_reconnect(backend, device_id: str) -> None:
    """Reconnect to the last-used device, then hand the device to the idle
    re-attach coordinator. Fire-and-forget; never raises.

    The reconcile lives HERE, wrapping every exit, rather than in a `finally`
    inside the body. It was in the body and that was wrong: the
    cached-address branch returns early on success, which is the NORMAL path
    once ``output_addr:{device_id}`` has been persisted, so the common case
    never reconciled. A restart with a sleeping speaker then left the
    coordinator unarmed forever — the device is absent from the rebuilt
    registry, so no offline edge fires either, and boot is the only trigger
    there is. Found on the validation rig 2026-09-03; the unit test that
    claimed to cover "every path" had stubbed the address lookup to None and
    only ever exercised the discovery branch.
    """
    try:
        await _startup_reconnect_attach(backend, device_id)
    finally:
        # A boot-time miss is not terminal: the device may simply be asleep,
        # and a restart between parties is a normal thing to do. On a
        # SUCCESSFUL attach this is a cheap no-op (the predicate goes false),
        # which is why it can sit on every exit unconditionally.
        try:
            from app.output import idle_reattach
            idle_reattach.reconcile()
        except Exception:
            _log.debug("idle re-attach reconcile after startup reconnect "
                       "failed", exc_info=True)


async def _startup_reconnect_attach(backend, device_id: str) -> None:
    """The attach itself. Fire-and-forget; never raises.

    Runs under ``output_session._attach_serial`` across each ``set_device``
    (2026-08-20 plan U1): this coroutine is spawned as a bare task from the
    boot restore path, so an Apply pressed during startup used to interleave
    two attaches on the same singleton backend. It follows the same
    capture-epoch / re-validate-after-acquiring discipline as the
    supervisor's ``_seed_and_set_device`` — a manual switch bumps the
    attach-epoch before it queues for the lock, so a boot attach that lost
    the race aborts WITHOUT calling set_device rather than committing the old
    device's internals over the newly switched one's. Discovery itself stays
    OUTSIDE the lock; only the attach is serialised.
    """
    from app import database
    from app.output import session as output_session

    sup = output_session.get_supervisor()
    epoch = sup.attach_epoch

    def _superseded() -> bool:
        if sup.attach_epoch == epoch:
            return False
        _log.info("startup reconnect for %r superseded by a manual switch "
                  "— not attaching", device_id)
        return True

    # plexplayer (2026-08-04-002 plan U3): its Companion client factory is
    # sync and reads the source-registry module global, so build the
    # registry BEFORE set_device. The cached-address path below needs no
    # per-backend seeding branch — PlexPlayerBackend.set_device reads its
    # own persisted output_addr:{device_id} when its address cache is cold.
    if isinstance(backend, PlexPlayerBackend):
        try:
            await get_plex_client()
        except Exception:
            _log.warning("startup reconnect: source-registry build failed "
                         "for plexplayer", exc_info=True)

    # R3: Try cached address first — no mDNS, no D-Bus, no socket mount required.
    addr_raw = await database.get_setting(f"output_addr:{device_id}")
    if addr_raw:
        undo_seed = None
        try:
            addr = json.loads(addr_raw)
            async with output_session._attach_serial:
                if _superseded():
                    return
                undo_seed = _seed_startup_address(backend, device_id, addr)
                await backend.set_device(device_id)
            return  # R4: connected via cached address, no discovery needed
        except output_base.AttachSuperseded:
            # Something newer owns this backend — an admin Apply, or a retire.
            # Stand down entirely (2026-08-20 re-review ADV-14): falling
            # through to discovery would start ANOTHER attach and re-enter the
            # race we just lost, and the seed must survive because the address
            # was never the problem. This is the outcome that used to be
            # indistinguishable from success.
            _log.debug("startup reconnect for %r stood down: a newer attach "
                       "owns the backend", device_id)
            return
        except Exception:
            # R6: stale address — fall through silently to discover_devices.
            # U1/R5: drop the seed first, or the cache-before-discovery
            # lookup below re-dials the identical dead address.
            if undo_seed is not None:
                undo_seed()

    # R5/R6: Fall through to discovery (unchanged from original path).
    if _superseded():
        return
    try:
        await backend.discover_devices()
    except Exception:
        _log.warning("startup reconnect discover failed", exc_info=True)
    try:
        async with output_session._attach_serial:
            if _superseded():
                return
            await backend.set_device(device_id)
    except output_base.AttachSuperseded:
        # Same stand-down as the cached-address branch above, which is where
        # this handler was missing (2026-08-21 review). Without it a superseded
        # boot attach fell into the generic handler below and told the admin
        # "Device address may have changed — rescan" with a WARNING traceback:
        # a false alarm about the wrong problem, for an attach that lost a race
        # it was right to lose.
        _log.info("startup reconnect for %r stood down after discovery: a "
                  "newer attach owns the backend", device_id)
        return
    except Exception:
        # R7: both cached address and discovery failed — emit specific actionable message.
        _log.warning("startup reconnect failed for device %r", device_id, exc_info=True)
        try:
            from app.events.bus import manager
            from app.events.types import OutputChangedEvent
            await manager.broadcast_to_admins(OutputChangedEvent(
                backend_type="error",
                device_name=(
                    "Device address may have changed — "
                    "open Output settings and rescan to reconnect"
                ),
            ))
        except Exception:
            pass


# ── startup wiring ────────────────────────────────────────────────────────────

async def setup() -> None:
    """Initialize backends and wire event callbacks. Called at app startup."""
    global direct_backend, chromecast_backend, dlna_backend, airplay_backend
    global plexplayer_backend
    global _mdns_port_unavailable, shared_aiozc

    # Enforce the art-cache size cap as a background task — it loads the
    # on-disk index and evicts down to settings.art_cache_size_mb if it
    # exceeded the cap (e.g., cap was reduced between runs per R7).
    #
    # Scheduled via `asyncio.create_task` instead of awaited so a huge
    # on-disk cache doesn't delay the lifespan yield (and thus delay every
    # backend init + the first request being served). The task runs in
    # the background, and any exception is logged + swallowed inside
    # `enforce_cap_async` itself. Concurrent get/put requests coordinate
    # with the load via the cache's internal `_load_event` so they
    # observe the index population atomically once the executor completes.
    try:
        from app.cache import cache as _art_cache
        _t = asyncio.create_task(_art_cache.enforce_cap_async())
        _t.add_done_callback(
            lambda t: t.exception() if not t.cancelled() and t.exception() else None,
        )
    except Exception:
        _log.warning("art cache startup enforcement scheduling failed", exc_info=True)

    direct_backend = DirectAudioBackend(advance_cb=_do_advance)
    chromecast_backend = ChromecastBackend(advance_cb=_do_advance)
    dlna_backend = DlnaBackend(advance_cb=_do_advance)
    airplay_backend = AirPlayBackend(advance_cb=_do_advance)
    # Fifth backend (2026-08-04-002 plan U3): Plex Companion receivers.
    # The resolvers are the U2/U7 injection contract — see the
    # "plexplayer backend wiring" section above.
    plexplayer_backend = PlexPlayerBackend(
        advance_cb=_do_advance,
        rating_key_resolver=_plexplayer_rating_key_resolver,
        server_info_resolver=_plexplayer_server_info_resolver,
        clients_source=_plexplayer_clients_source,
        client_factory=_plexplayer_client_factory,
        pms_factory=_plexplayer_pms_factory,
        is_current=_plexplayer_is_current,
    )

    # ── Radio Mode wiring (radio plan U7) ─────────────────────────────────────
    # Capture the app event loop for the thread-marshaled RadioStateEvent
    # broadcast (the Direct title hook fires on a GLib thread; a backend
    # failed-hook can fire off-loop). Then subscribe the U7 broadcast to the
    # session's transition + title changes, wire each backend's failed-hook to
    # the "station offline" path (R12/U4), and feed the Direct FREE bus-tag title
    # into the session (U6). The Cast/DLNA/AirPlay periodic ICY read is owned by
    # the session itself (U6); those backends only need the failed hook here.
    global _radio_loop
    _radio_loop = asyncio.get_running_loop()
    _register_radio_listeners()
    for _b in (direct_backend, chromecast_backend, dlna_backend, airplay_backend):
        if _b is None:
            continue
        if hasattr(_b, "set_radio_failed_hook"):
            _b.set_radio_failed_hook(_on_radio_failed)
        else:
            # F15: a backend that forgot the radio failed-hook can never surface a
            # "station offline" state — catch it loudly rather than silently.
            _log.warning("radio: backend %s lacks set_radio_failed_hook — its "
                         "station-offline path is dead", type(_b).__name__)
    # Direct's live title is FREE (GStreamer bus tag) — feed it straight into the
    # session, which re-sanitizes + notifies the title listeners (→ RadioStateEvent).
    if direct_backend is not None and hasattr(direct_backend, "set_radio_title_hook"):
        direct_backend.set_radio_title_hook(radio_session.set_title)
    # U5 proxy consumer-gone exhaustion (Cast/DLNA) also means "station offline".
    # F3: register _on_radio_failed as the DEFAULT consumer-gone callback so EVERY
    # per-station transcode-proxy session minted by radio_proxy_url gets it — the
    # old one-shot attach against current_radio_stream() (None at boot) never
    # covered the per-station sessions, so the grace-expiry offline path was dead.
    try:
        from app.radio import stream as _radio_stream
        _radio_stream.set_default_consumer_gone_callback(_on_radio_failed)
        # Also cover any session that happens to already exist at setup time.
        _rs = _radio_stream.current_radio_stream()
        if _rs is not None:
            _rs.add_consumer_gone_listener(_on_radio_failed)
    except Exception:
        _log.debug("radio: could not wire consumer-gone default", exc_info=True)

    # Create ONE shared AsyncZeroconf — the single in-process mDNS stack for
    # ALL passive discovery (2026-06-15 plan U5). Chromecast's CastBrowser and
    # the AirPlay/generic browser (app.output.mdns_zeroconf) both read it, and
    # the DACP server publishes its _dacp._tcp.local. instance through it, so
    # 5353 is bound exactly once. Under host networking it binds alongside a
    # host avahi via SO_REUSEPORT — the primary, expected path. A failed bind
    # is the degraded state the U6 banner surfaces (run with --network host),
    # not a reason to crash; discovery simply has no in-process source.
    _shared_aiozc = None
    try:
        from zeroconf.asyncio import AsyncZeroconf as _AsyncZeroconf
        _shared_aiozc = _AsyncZeroconf()
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EADDRINUSE:
            _mdns_port_unavailable = True
            _log.warning(
                "Cannot bind mDNS port 5353: %s — a host avahi likely owns it. "
                "Falling back to avahi over D-Bus for Cast/AirPlay discovery "
                "(needs /run/dbus/system_bus_socket mounted). To use the faster "
                "in-process path instead, run with --network host on a host "
                "where avahi permits other stacks (disallow-other-stacks=no).",
                exc,
            )
        else:
            _log.error("Shared Zeroconf init failed: %s", exc)
    except ImportError:
        pass

    # Publish module-level so the device watcher's default subscribe path can
    # hand this single instance to app.output.mdns_zeroconf (no second bind).
    shared_aiozc = _shared_aiozc

    if _shared_aiozc is not None:
        # One Zeroconf, two browsers: CastBrowser (sync Zeroconf) for Cast,
        # AsyncServiceBrowser (the shared AsyncZeroconf) for AirPlay/_raop.
        chromecast_backend._shared_zconf = _shared_aiozc.zeroconf

    # ── DACP server (speaker-initiated AirPlay volume) ───────────────────
    global dacp_server
    dacp_server = DacpServer()
    try:
        await dacp_server.start(shared_aiozc=_shared_aiozc)
    except Exception as exc:
        _log.warning(
            "DACP server failed to start: %s — speaker-initiated AirPlay "
            "volume changes will not surface, but UI-to-speaker volume still "
            "works", exc,
        )
        dacp_server = None
    if dacp_server is not None:
        airplay_backend._dacp_server = dacp_server
        dacp_server._on_volume_change = _on_dacp_volume_change

    queue_engine._auto_fill_provider = _auto_fill_provider

    # Restore the saved queue-end behavior (2026-06-21 plan U2). Without this the
    # engine silently reverts to STOP on every restart until the admin re-saves,
    # so Popular/Full Random would not survive a reboot. coerce_* migrates the
    # retired shuffle/repeat values and defaults unknown/missing → STOP.
    from app import database
    from app.queue.models import coerce_queue_end_behavior
    queue_engine.end_behavior = coerce_queue_end_behavior(
        await database.get_setting("queue_end_behavior")
    )

    # Restore the gapless toggle (2026-07-11 supervisor plan U5) — same
    # startup-restore posture as queue_end_behavior above: without this the
    # live flag would silently revert to OFF on every restart until the admin
    # re-saved. Default off; the setter also seeds the arming generation.
    set_gapless_enabled(await database.get_gapless_enabled())

    # Restore last active backend from DB
    global _selected_output_backend, _disabled_sources_sync, _plex_lock_notice_sent
    global _selected_output_device, _selected_output_device_name
    backend_type = await database.get_setting("output_backend_type") or "direct"
    device_id = await database.get_setting("output_device_id") or "default"
    # Seed the persisted-selection mirror (plan U4): output_requires_plex()
    # and _holder_keys read it sync; from here on activate_backend keeps it
    # aligned with the setting it writes.
    _selected_output_backend = backend_type
    # …and the device id + name thirds (2026-09-01 plan U1), which the purge
    # exemption and the re-attach ownership predicate read sync.
    _selected_output_device = device_id
    _selected_output_device_name = (
        await database.get_setting("output_device_name") or "")
    _plex_lock_notice_sent = False  # U8: a boot starts a fresh notice session
    try:
        _disabled_sources_sync = set(await database.get_disabled_sources())
    except Exception:
        _disabled_sources_sync = set()

    # Boot-restore ordering (2026-08-11 plan U2, R17): re-construct + start any
    # ENABLED server-fed backend BEFORE _set_backend_by_type points the router at
    # a persisted selection. Enabled-ness is persisted separately from selection,
    # so a backend can be enabled without being selected (its server still starts,
    # ready for clients). If the enable path raises (e.g. a port conflict), the
    # backend stays dormant and a persisted selection of it will HOLD in
    # _set_backend_by_type rather than fall to the host speakers.
    for _sf in SERVER_FED_BACKEND_TYPES:
        try:
            if await database.get_backend_enabled(_sf):
                await enable_server_fed_backend(_sf)
        except Exception:
            _log.warning("boot: enabling server-fed backend %r failed — it stays "
                         "dormant", _sf, exc_info=True)

    _set_backend_by_type(backend_type)
    if device_id != "default" and output_router.active:
        if backend_type in {"chromecast", "airplay", "dlna", "plexplayer"}:
            # Discovery takes time — run in background to avoid blocking startup
            asyncio.create_task(_startup_reconnect(output_router.active, device_id))
        else:
            try:
                # Under _attach_serial like every other attach (2026-08-20
                # plan U1): uncontended here — setup() runs before the app
                # serves, so no Apply can be in flight — but the invariant
                # "no path reaches a backend's attach without the lock" is
                # what stops the next caller being written without it.
                from app.output import session as _output_session
                async with _output_session._attach_serial:
                    await output_router.active.set_device(device_id)
            except Exception:
                pass

    # Wire queue engine callbacks → WebSocket broadcasts
    from app.events.bus import manager
    from app.events.types import (
        LockChangedEvent,
        NowPlayingEvent,
        PlaybackStateEvent,
    )

    async def _on_event(event: str, payload=None) -> None:
        global _auto_advance_pending
        if event == "queue_changed":
            # Snapshot + annotate + broadcast, serialized (review fix
            # JFR-2) — see _broadcast_queue_changed.
            await _broadcast_queue_changed()
            # Warm lyrics for the next-up window. Re-runs on every queue mutation
            # (add / remove / reorder / Play-next), so a bumped track that lands in
            # the window is warmed immediately. Fire-and-forget — never blocks the
            # broadcast (plan 2026-06-18-001 U3).
            schedule_prefetch([i.track for i in queue_engine.queue])
            # On-deck pre-buffer reaction (2026-06-21 plan U3).
            await _ondeck_react("queue_changed")
            # Effective-next prefetch + arming reconcile (2026-07-11 plan U6):
            # a queue mutation may have changed the effective next — recompute
            # and compare against the armed one (tail appends no-op there).
            trigger_arming_eval()
            # Auto-start: if nothing is playing and the queue just got items, begin
            # playback — unless a Closing Time freeze is active (which must not be
            # undone by restarting the next track). See _should_auto_start.
            if _should_auto_start():
                _auto_advance_pending = True
                _adv_task = asyncio.create_task(_trigger_auto_advance())
                _adv_task.add_done_callback(_log_task_exc)
        elif event == "lock_changed":
            await manager.broadcast_to_all(LockChangedEvent(is_locked=bool(payload)))
        elif event == "now_playing_changed":
            state = queue_engine.state
            if state.current:
                t = state.current.track
                ev = NowPlayingEvent(
                    track_id=t.id,
                    title=t.title,
                    artist=t.artist,
                    album=t.album,
                    album_id=t.album_id,
                    thumb=t.thumb,
                    duration_ms=t.duration_ms,
                    is_playing=state.is_playing,
                    is_paused=state.is_paused,
                )
            else:
                ev = NowPlayingEvent(is_playing=False, is_paused=False)
            await manager.broadcast_to_all(ev)
            # After an advance the window slides forward — warm the new next-up.
            schedule_prefetch([i.track for i in queue_engine.queue])
            # On-deck pre-buffer reaction (2026-06-21 plan U3).
            await _ondeck_react("now_playing_changed")
            # Effective-next prefetch + arming reconcile (2026-07-11 plan U6):
            # a track started (or playback stopped) — warm the new effective
            # next and arm it where gapless is on; the boundary that just
            # consumed an armed next re-arms the one after it here.
            trigger_arming_eval()
        elif event == "playback_state_changed":
            state = queue_engine.state
            await manager.broadcast_to_all(
                PlaybackStateEvent(is_playing=state.is_playing, is_paused=state.is_paused)
            )
        # U4 idle stamp: every engine transition funnels through _emit → here.
        # Evaluated AFTER the per-event work so a stop whose queue_changed
        # auto-starts the next track is read with the engine's final flags.
        _update_idle_stamp()

    queue_engine.add_callback(_on_event)

    # Restore queue from DB
    await queue_engine.load_from_db()
    # Nothing plays at boot: start the idle clock now so a rebuild deferred
    # across a restart (plex_rebuild_pending) still fires after ten quiet
    # minutes on a box nobody touches.
    _update_idle_stamp()


# ── server-fed backends: dormant opt-in activation (2026-08-11 plan U2) ──────
# Unlike the five EAGER backends above (constructed in setup(), stored in module
# globals, listed in _get_backend's static dict), the server-fed backends
# (Snapcast, Sendspin) are DORMANT BY DEFAULT: their module is never imported
# and no instance is constructed until an admin enables the backend (R16). A
# disabled server-fed backend costs ~0 at runtime, and its heavy library
# (``snapcast`` / ``aiosendspin`` + PyAV) is only imported inside the enable
# path. Enabled-ness is persisted SEPARATELY from selection and restored at boot
# BEFORE the router is pointed at a persisted server-fed selection, so a selected
# server-fed backend can never fall through to the host speakers (R17).

SERVER_FED_BACKEND_TYPES: tuple[str, ...] = ("snapcast", "sendspin")

# Live enabled-state mirror (settings-backed, gapless_enabled shape): read sync
# on the registration path, written by set_backend_enabled + the setup() restore.
_server_fed_enabled: dict[str, bool] = {t: False for t in SERVER_FED_BACKEND_TYPES}
# Lazily-constructed instances, keyed by type. Absence = dormant (not
# constructed). _get_backend returns the cached instance or None — NEVER direct.
_server_fed_backends: dict[str, Any] = {}


def is_server_fed_backend(backend_type: str) -> bool:
    return backend_type in SERVER_FED_BACKEND_TYPES


def server_fed_backend_enabled(backend_type: str) -> bool:
    """Live enabled mirror for a server-fed backend (sync, no DB read)."""
    return _server_fed_enabled.get(backend_type, False)


def get_server_fed_backend(backend_type: str):
    """The constructed instance for an enabled server-fed backend, or None when
    dormant. NEVER falls back to ``direct_backend`` — a None here means the
    caller must HOLD, not blast the queue out the host speakers (R17)."""
    return _server_fed_backends.get(backend_type)


def _construct_server_fed_backend(backend_type: str):
    """Function-local import + construct — the single construction chokepoint.
    The import is deliberately inside the function so a disabled backend imports
    nothing at boot (dormancy). U5/U7 own the concrete classes."""
    if backend_type == "snapcast":
        from app.output.snapcast import SnapcastBackend
        return SnapcastBackend(advance_cb=_do_advance)
    if backend_type == "sendspin":
        from app.output.sendspin import SendspinBackend
        return SendspinBackend(advance_cb=_do_advance)
    raise ValueError(f"{backend_type!r} is not a server-fed backend type")


async def enable_server_fed_backend(backend_type: str):
    """Construct (if needed) + start the backend's server, and mark it enabled.
    Idempotent. The enabled mirror flips to True ONLY after a successful start —
    a start failure evicts the half-built instance and re-raises so a failed
    enable stays 'failed' (the U9 toggle latches on this), never
    'enabled-but-dead'."""
    if backend_type not in SERVER_FED_BACKEND_TYPES:
        raise ValueError(f"{backend_type!r} is not a server-fed backend type")
    backend = _server_fed_backends.get(backend_type)
    if backend is None:
        backend = _construct_server_fed_backend(backend_type)
        _server_fed_backends[backend_type] = backend
    starter = getattr(backend, "enable", None)  # backend-owned server start
    if callable(starter):
        try:
            await starter()
        except BaseException:
            _server_fed_backends.pop(backend_type, None)
            _server_fed_enabled[backend_type] = False
            raise
    _server_fed_enabled[backend_type] = True
    return backend


async def disable_server_fed_backend(backend_type: str) -> None:
    """Stop the backend's server, evict the instance, and mark it disabled.
    Idempotent. If the disabled backend was the active router output, drop the
    router to a held state rather than silently activating direct — re-selection
    UX belongs to the admin layer (U9), and an implicit host-speaker fall is
    exactly the R17 leak we forbid."""
    backend = _server_fed_backends.pop(backend_type, None)
    _server_fed_enabled[backend_type] = False
    if backend is not None:
        if output_router.active is backend:
            try:
                output_router.set_backend(None)
            except Exception:
                _log.warning("disable %s: router detach failed", backend_type,
                             exc_info=True)
        stopper = getattr(backend, "disable", None)
        if callable(stopper):
            try:
                await stopper()
            except Exception:
                _log.warning("disable %s: backend teardown failed", backend_type,
                             exc_info=True)


async def set_backend_enabled(backend_type: str, value: bool):
    """Persist + apply an enable/disable toggle for a server-fed backend. On
    enable, constructs + starts (raising on failure without persisting True); on
    disable, tears down. Returns the backend on enable, None on disable."""
    from app import database
    if value:
        backend = await enable_server_fed_backend(backend_type)
        await database.set_backend_enabled(backend_type, True)
        return backend
    await disable_server_fed_backend(backend_type)
    await database.set_backend_enabled(backend_type, False)
    return None


EAGER_BACKEND_ATTRS: tuple[str, ...] = (
    "direct_backend", "chromecast_backend", "dlna_backend", "airplay_backend",
    "plexplayer_backend",
)


def all_output_backends() -> list:
    """Every output backend instance this process has actually constructed.

    The five eager singletons (None before ``setup()`` runs) plus whichever
    server-fed backends an admin has enabled — the same two populations
    ``_get_backend`` routes between, read as a list instead of by type.

    Exists for shutdown (2026-08-20 plan U6): releasing only
    ``output_router.active`` would leave every backend the user switched
    AWAY from during the session holding its adopted connection at process
    exit — and the switch-away release is best-effort, so "the router's
    active one is the only one that can still be holding anything" is not a
    safe assumption to build shutdown on."""
    backends = [b for b in (globals().get(attr) for attr in EAGER_BACKEND_ATTRS)
                if b is not None]
    backends.extend(b for b in _server_fed_backends.values() if b is not None)
    return backends


def _get_backend(backend_type: str):
    if backend_type in SERVER_FED_BACKEND_TYPES:
        # Dormant-aware: the lazily-constructed instance, or None when not
        # enabled/constructed. NEVER direct_backend — a persisted server-fed
        # selection resolving to direct would blast the queue out the host
        # speakers (R17). Callers treat None as "hold".
        return _server_fed_backends.get(backend_type)
    return {
        "direct": direct_backend,
        "chromecast": chromecast_backend,
        "dlna": dlna_backend,
        "airplay": airplay_backend,
        "plexplayer": plexplayer_backend,
    }.get(backend_type, direct_backend)


def _set_backend_by_type(backend_type: str) -> None:
    backend = _get_backend(backend_type)
    if backend:
        output_router.set_backend(backend)
    elif backend_type in SERVER_FED_BACKEND_TYPES:
        # Known server-fed type selected but not constructed/enabled → HOLD.
        # Do NOT fall through to direct (that is the R17 host-speaker leak).
        _log.warning(
            "output backend %r is selected but not enabled/constructed — "
            "holding (no host-speaker fallback)", backend_type)


# ── stranded-queue evaluation + removal (2026-08-04-002 plexplayer plan U6) ──
# The switch-time confirm (R7/R8, POST /admin/output/active) and the R12
# mid-session re-validation (rescan completion, Libraries-panel veto change)
# share one evaluation and one removal path. Both live OUTSIDE
# activate_backend on purpose: activate_backend's failure semantics are
# "raise before any state changes" (router rollback + reopen_outage), and
# queue mutation inside it would entangle removal with that rollback. The
# API route runs the two-phase confirm and calls these helpers; the
# re-validation hooks call revalidate_plex_queue directly.


async def plex_stranded_entries(*, assume_lock: bool = False) -> list:
    """The upcoming-queue entries with no enabled-Plex holder — the tracks a
    Plex-player output can never play. Empty list when nothing is stranded
    OR the gate is inert (non-plexplayer selection unless *assume_lock*,
    native Plex-only path — see ``_plex_playable_ids``).

    ``assume_lock=True`` evaluates against a hypothetical plexplayer
    selection (the switch-time pre-check, before the selection persists).
    The CURRENTLY-PLAYING track is not queue state (``queue_engine.queue``
    excludes ``state.current``) and is deliberately absent: a confirmed
    mid-play switch lets it finish on the old backend (deferred-swap
    semantics), and the boundary handles it from there."""
    entries = list(queue_engine.queue)
    if not entries:
        return []
    from app.api.guest import _plex_playable_ids
    playable = await _plex_playable_ids(
        [i.track_id for i in entries], assume_lock=assume_lock)
    if playable is None:
        return []
    return [i for i in entries if i.track_id not in playable]


async def remove_stranded_entries(stranded: list) -> int:
    """Remove previously-evaluated stranded entries by their
    ``(track_id, added_at)`` receipts — ``queue_engine.remove_entries``, so
    every surviving entry keeps its receipt (guest undo/remove intact) and
    the single ``queue_changed`` broadcast re-annotates ``plex_held``.
    Returns the count ACTUALLY removed (entries that played or were removed
    since evaluation match nothing and contribute 0 — the confirm response
    and the re-validation notice both report this live number).

    Held-front discipline (the queue_clear/queue_remove mechanic): when an
    outage hold is active, the queue front IS the held item — dropping it
    must bump ``_advance_gen`` so an in-flight resume treats whatever
    fronts next as fresh at 0:00 instead of seeking the removed track's
    held position into it."""
    global _advance_gen
    if not stranded:
        return 0
    from app.output import session as output_session
    front = queue_engine.queue[0] if queue_engine.queue else None
    if (output_session.output_hold_active() and front is not None
            and any(i.track_id == front.track_id
                    and i.added_at == front.added_at for i in stranded)):
        _advance_gen += 1
    # U7 armed-next revocation (the seam U6 left): a removal set containing
    # the ARMED next track revokes the arm slot on the owning backend
    # (revoke_next + one-shot slot discard) BEFORE remove_entries drops the
    # entry, or the device would natively advance into a track the queue no
    # longer holds. _revoke_armed_next clears the orchestrator slot first
    # and tolerates a failed device call (the backend's stale watch owns
    # the correction).
    armed = _armed_next_track
    if armed is not None and any(
            i.track_id == getattr(armed, "id", None) for i in stranded):
        await _revoke_armed_next("stranded removal")
    return await queue_engine.remove_entries(
        [(i.track_id, i.added_at) for i in stranded])


def snapshot_stranded_positions(stranded: list) -> list:
    """``(position, item)`` pairs for the stranded entries as they sit in
    the queue RIGHT NOW — captured immediately before ``
    remove_stranded_entries`` so a failed ``activate_backend`` can restore
    the queue byte-identically (review fix PLX-3: removal must not be
    durable when the switch it paid for never happened). Matched by object
    identity: ``plex_stranded_entries`` hands back the live QueueItem
    objects, and identity can't confuse duplicate receipts."""
    ids = {id(i) for i in stranded}
    return [(idx, item) for idx, item in enumerate(queue_engine.queue)
            if id(item) in ids]


async def restore_stranded_entries(snapshot: list) -> int:
    """Roll back a stranded removal after ``activate_backend`` raised
    (PLX-3): re-insert the captured ``(position, item)`` pairs at their
    original positions, receipts intact. Delegates to the queue engine's
    batch restore (one lock/persist/broadcast)."""
    return await queue_engine.restore_entries(snapshot)


async def revalidate_plex_queue(*, trigger: str) -> int:
    """R12 (2026-08-04-002 plexplayer plan U6): mid-session re-validation.
    Called on rescan completion (``_refresh_catalog``) and on a
    Libraries-panel whole-source veto change (``_set_source_disabled``)
    — events that can strip queued tracks' last enabled-Plex hold while a
    Plex player is already the selected output. Auto-removes the newly
    stranded entries (no dialog — the admin's standing switch decision
    already covered "unplayable entries get removed") and emits an admin
    notice with the actual removed count. No-op (0) while the gate is
    inert. *trigger* is human-readable notice text ("rescan",
    "library change")."""
    stranded = await plex_stranded_entries()
    if not stranded:
        return 0
    removed = await remove_stranded_entries(stranded)
    if removed:
        _log.info("Queue re-validation (%s): removed %d track(s) with no "
                  "enabled-Plex holder while plexplayer is selected",
                  trigger, removed)
        # Admin notice on the established admin-toast channel (S-2: the
        # shared best-effort helper — startup reconnect + Chromecast
        # failure notices ride the same vehicle).
        from app.events.bus import notify_admin_error
        plural = "" if removed == 1 else "s"
        await notify_admin_error(
            f"Removed {removed} queued track{plural} the Plex player "
            f"can't play (after {trigger})")
    return removed


async def activate_backend(
    backend_type: str, device_id: str, *, host: str | None = None,
) -> None:
    """Switch active backend, persist the choice, and auto-start if queue has items.

    When *host* is provided (the cross-protocol picker sets it on every
    Apply), also persist:
      - ``output_host`` — the canonical "which host is currently active"
        signal independent of the in-memory discovery cache, so a server
        restart still surfaces the right host to the frontend on first
        page load.
      - ``device_via:{host}`` — the per-device Via preference, so the
        next session pre-selects the same protocol without a second
        click.
    """
    global _auto_advance_pending, _selected_output_backend, _plex_lock_notice_sent
    global _selected_output_device, _selected_output_device_name
    from app import database
    from app.config import settings
    from app.output import session as output_session
    # R17 switch-as-resume, cancellation half (supervisor plan U3): bump the
    # attach-epoch and retire the old device's retry loop BEFORE any await —
    # an in-flight executor attach of the OLD device must find its epoch
    # stale, and no backoff tick may re-attach it after this point. The hold
    # itself clears only after the switch succeeds (below), so a failed
    # switch leaves the queue protected. The retired outage context is
    # snapshotted first: a FAILED switch hands it back to reopen_outage, or
    # auto-reconnect would be dead for the rest of the hold.
    prev_outage = output_session.get_supervisor().peek_outage()
    output_session.notify_manual_switch()
    if backend_type in ("chromecast", "dlna") and not settings.stream_base_url:
        _log.warning(
            "SECURITY: STREAM_BASE_URL is not set — Plex auth tokens will be embedded "
            "in %s stream URLs and sent in cleartext over the LAN. "
            "Set STREAM_BASE_URL to a Jukeplox-reachable URL to use the stream proxy instead.",
            backend_type,
        )
    new_backend = _get_backend(backend_type)
    if backend_type == "plexplayer":
        # The Companion client factory reads the source-registry module
        # global synchronously inside set_device — make sure it's built
        # before the switch (fresh installs may not have touched it yet).
        try:
            await get_plex_client()
        except Exception:
            _log.warning("activate_backend: source-registry build failed "
                         "for plexplayer", exc_info=True)
    if new_backend:
        # Mark the intent now, commit the router later (2026-08-20 re-review
        # ADV-13/CR-4; scoped 2026-08-21). This is what stops the backend being
        # abandoned from holding outage authority, keeping a stale gapless arm,
        # and deciding the immediate-vs-deferred branch, for the whole duration
        # of an attach that can run ~30s.
        #
        # The `with` is load-bearing, not stylistic: the previous paired
        # begin/end version cleared the intent in an `except Exception`, which
        # does not catch CancelledError — so a cancelled Apply left the router
        # believing a switch was permanently in flight and the live output
        # could never open an outage hold again.
        with output_router.switching_to(new_backend) as switch:
            if device_id != "default":
                try:
                    # Under the supervisor's attach-serial lock: an in-flight
                    # re-attach of the OLD device either finishes before this
                    # set_device starts, or acquires after it and aborts on the
                    # bumped epoch — its executor connect can never finish last
                    # and overwrite the new device's backend internals.
                    async with output_session._attach_serial:
                        await new_backend.set_device(device_id)
                except Exception:
                    # No intent teardown here: leaving the `with` does it, on
                    # this route and on the cancellation route the old
                    # `except Exception` silently missed.
                    if (output_session.output_hold_active()
                            and prev_outage is not None):
                        # The switch failed while an outage held the queue:
                        # notify_manual_switch retired the reconnect loop
                        # above, so re-open it — the previous device is still
                        # the way back (resume window keeps counting, R8).
                        output_session.get_supervisor().reopen_outage(prev_outage)
                    raise
            # Point the router at the new backend only once it is genuinely
            # attached (2026-08-20 review F2). This used to run BEFORE the
            # attach, with a set_backend(prev_backend) rollback in the except
            # above, and that ordering turned a FAILED switch destructive:
            # the immediate branch reassigns _active and spawns
            # _stop_and_warn(old), whose release guard (``old is not
            # self._active``) then reads true precisely because _active is
            # already the incoming backend. The outgoing backend was released,
            # the rollback restored the router POINTER but not the connection,
            # and the user's previously-working output was left detached —
            # worst on the paused path, where resume() no-ops on a null
            # connection so the UI flips to playing with no audio, no
            # exception and no outage hold to self-heal from.
            #
            # Attaching first also needs no rollback: nothing between here and
            # the attach touches the router, no backend's set_device reads it,
            # and a failure now leaves the old backend exactly as it was —
            # which is the invariant admin.py has documented all along ("a
            # failed switch leaves the old backend playing").
            #
            # commit() rather than set_backend(): the immediate-vs-deferred
            # decision uses the playing state this intent captured when the
            # admin asked, not what the attach has since done to it.
            switch.commit()
    # Persist the selection AND update its in-memory mirror at the same point
    # (plan U4): output_requires_plex() / the source_lock broadcast key off
    # this persisted truth — never the router, whose swap defers mid-play. A
    # failed switch raised above, so neither changes on failure.
    _selected_output_backend = backend_type
    # The device id + name thirds of the same mirror (2026-09-01 plan U1),
    # updated at the same point and for the same reason. The name is resolved
    # HERE, while the device is definitionally in the registry (the admin just
    # picked it from the list the registry produced) — a lookup deferred to
    # first use would run after an eviction could have removed it.
    _selected_output_device = device_id
    _selected_output_device_name = _resolve_device_name(backend_type, device_id)
    # U8: every committed selection starts a fresh lock session — re-arm the
    # one-shot auto-selection give-up notice.
    _plex_lock_notice_sent = False
    await database.set_setting("output_backend_type", backend_type)
    await database.set_setting("output_device_id", device_id)
    await database.set_setting("output_device_name", _selected_output_device_name)
    if host:
        await database.set_setting("output_host", host)
        await database.set_setting(f"device_via:{host}", backend_type)
    # A manual device/backend switch during an outage hold acts as a manual
    # resume onto the new output (R17): the old retry loop was cancelled
    # atomically up top (notify_manual_switch); clear the hold HERE, after
    # the switch succeeded, so the auto-start below isn't gated and the held
    # item (queue front, play_recorded marked) dispatches restart-from-top.
    output_session.clear_output_hold()
    # Broadcast the OutputSessionEvent unconditionally on every successful
    # switch (plan U4): the lean payload's ``source_lock`` flips from the
    # persisted-selection mirror set above, so open guest/admin pages learn
    # the new gate truth immediately — even while the router's deferred swap
    # lets the OLD backend finish the current track. (clear_output_hold only
    # emits when a hold was actually cleared — not enough on a normal
    # switch.) Best-effort by emit_session_event's own contract.
    await output_session.emit_session_event()
    # If tracks are queued and nothing is playing, start now on the newly selected backend
    if (not queue_engine.state.is_playing
            and queue_engine.queue
            and not _auto_advance_pending):
        _auto_advance_pending = True
        asyncio.create_task(_trigger_auto_advance())
