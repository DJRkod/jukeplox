import asyncio
import logging
import sqlite3
from datetime import UTC, datetime

import aiosqlite

from app.config import settings

_log = logging.getLogger(__name__)

_db: aiosqlite.Connection | None = None
# Shared lock across all write-transactions on the connection.
# aiosqlite serializes statements per connection, but explicit
# BEGIN IMMEDIATE will throw "cannot start a transaction within a
# transaction" if a previous task left a transaction open (e.g.,
# save_queue and save_history racing on track-end — and, fresh-install
# audit F2 2026-08-06, the browse-index and catalog refreshes colliding
# on the empty-enabled fast path). INVARIANT: every explicit
# BEGIN/BEGIN IMMEDIATE transaction on this connection holds this lock
# (reconcile_plex_servers, delete_plex_server, set_genre_cache, set_credit_cache,
# set_browse_index, set_prepared_browse, clear_prepared_browse,
# catalog/store.replace_catalog), as do the
# crawl-scale implicit-transaction alias writers
# (catalog/store.register_alias / repoint_alias) whose execute→commit
# windows otherwise interleave with locked writers during identity
# resolution. The play-count writers (increment_play_count /
# decrement_play_count) are ALSO locked as of 2026-10-21: they are NOT
# low-frequency, and an unlocked implicit transaction open across their await
# made a locked BEGIN IMMEDIATE nest — one operator-facing 500 in 25 minutes
# of soak playback. set_play_track_meta is locked for the same reason:
# state.record_play fires FOUR concurrent tasks per track start, not three,
# and that fourth one was missed on the first pass. Still unlocked: genuinely
# low-frequency implicit writers (set_setting etc.), accepted residual risk
# until the isolation_level=None rework — and every explicit-BEGIN writer now
# routes through _begin_immediate, so a collision with one of them retries
# rather than raising.
_write_tx_lock = asyncio.Lock()

# Holding the lock is necessary but NOT sufficient: an unlocked implicit
# writer can have a transaction open across its own execute->commit await,
# and then a locked BEGIN IMMEDIATE still nests. The 2026-10-21 soak hit
# exactly that -- one 500 on the operator rebuild in 25 minutes of playback,
# because three unlocked increment_play_count tasks fire per track start.
#
# The per-track-start writers are now locked -- all FOUR of them: the three
# increment_play_count tasks and set_play_track_meta, which fe217df missed and
# 2026-10-21 verification caught. This retry is the second line of defence,
# and as of 2026-10-21 EVERY explicit-BEGIN writer in the codebase goes through
# it (test_every_explicit_begin_goes_through_the_retry_helper enforces that), so
# a collision with one of the ~20 remaining unlocked implicit writers -- chiefly
# set_setting, reached from too many places to lock without a re-entrancy audit
# -- degrades to a brief retry instead of raising. A colliding implicit
# transaction commits in milliseconds, so a short bounded backoff clears it.
#
# Deliberately bounded and deliberately loud on exhaustion: a silent
# unbounded retry while holding the write lock would convert a visible 500
# into a stall, and an unbounded loop is the shape that already burned a core
# once in this project.
_BEGIN_RETRIES = 4
_BEGIN_BACKOFF_S = 0.05


async def _begin_immediate(db, what: str) -> None:
    """BEGIN IMMEDIATE, retrying a nested-transaction collision briefly.

    Raises the original OperationalError if the window never clears, so a
    caller that cannot proceed still fails rather than silently continuing
    outside a transaction.
    """
    for attempt in range(_BEGIN_RETRIES):
        try:
            await db.execute("BEGIN IMMEDIATE")
            if attempt:
                _log.info("%s: BEGIN IMMEDIATE succeeded on attempt %d",
                          what, attempt + 1)
            return
        except sqlite3.OperationalError as exc:
            if "within a transaction" not in str(exc):
                raise
            if attempt == _BEGIN_RETRIES - 1:
                _log.warning(
                    "%s: BEGIN IMMEDIATE still colliding after %d attempts; "
                    "an unlocked implicit writer is holding a transaction",
                    what, _BEGIN_RETRIES)
                raise
            await asyncio.sleep(_BEGIN_BACKOFF_S * (attempt + 1))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plex_config (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    server_url  TEXT,
    token       TEXT,
    client_id   TEXT
);

CREATE TABLE IF NOT EXISTS plex_servers (
    machine_id  TEXT PRIMARY KEY,
    server_url  TEXT NOT NULL,
    name        TEXT NOT NULL,
    owner       TEXT NOT NULL,
    token       TEXT NOT NULL,
    client_id   TEXT NOT NULL,
    owned       INTEGER,         -- 1/0; NULL = unknown (pre-2026-06-11 rows)
    -- Source-health columns (2026-11-21 plan U1 / KTD2). The CHECK lives here
    -- only: SQLite cannot add one by ALTER, so a migrated column carries just
    -- the default. INVARIANT: missing_since is non-null exactly when status is
    -- 'no_longer_shared'. Timestamps are ISO-8601 UTC text.
    status            TEXT NOT NULL DEFAULT 'unknown'
                      CHECK (status IN ('usable', 'token_rejected', 'unreachable',
                                        'no_longer_shared', 'unknown')),
    status_checked_at TEXT,
    missing_since     TEXT
);

-- Per-server libraries already seen by the refresh (plan U1 / KTD9): a section
-- absent from here is NEW. enabled_libraries only holds ticked rows, so it
-- cannot tell "new" from "unticked".
CREATE TABLE IF NOT EXISTS plex_seen_libraries (
    machine_id    TEXT NOT NULL,
    section_key   TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (machine_id, section_key)
);

-- Tombstones for admin-removed Plex servers (plan U1 / KTD10): the reconcile
-- skips these so the next sweep does not re-add a removed server as "newly
-- shared". A fresh connect clears them.
CREATE TABLE IF NOT EXISTS plex_removed_servers (
    machine_id TEXT PRIMARY KEY,
    removed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jellyfin_sources (
    source_id   TEXT PRIMARY KEY,   -- registry key namespace ({source_id}:{itemId})
    server_url  TEXT NOT NULL,
    name        TEXT NOT NULL,      -- friendly display name for the source picker
    token       TEXT NOT NULL,      -- AccessToken — credential is TOKEN-ONLY,
    user_id     TEXT NOT NULL,      -- never the account password (plan R24)
    device_id   TEXT NOT NULL       -- stable DeviceId minted at connect time
);

CREATE TABLE IF NOT EXISTS local_sources (
    source_id TEXT PRIMARY KEY,   -- registry key namespace ({source_id}:{relpath})
    name      TEXT NOT NULL,      -- friendly display name for the source picker
    root_dir  TEXT NOT NULL       -- absolute root directory crawled by LocalSource
);

CREATE TABLE IF NOT EXISTS subsonic_sources (
    source_id   TEXT PRIMARY KEY,   -- registry key namespace ({source_id}:{itemId})
    server_url  TEXT NOT NULL,      -- CREDENTIAL-FREE base URL (the API key rides
                                    -- query params only in server-side fetches, U5)
    name        TEXT NOT NULL,      -- friendly display name for the source picker
    token       TEXT NOT NULL,      -- sealed secret: the OpenSubsonic API key
                                    -- (auth_mode='apikey') OR the account password
                                    -- (auth_mode='token'); named `token` so the
                                    -- _reseal helper (hardcoded on `token`) is reused
    user        TEXT NOT NULL,      -- Subsonic username (u= common param)
    client      TEXT NOT NULL,      -- client id sent as c= common param
    auth_mode   TEXT NOT NULL DEFAULT 'apikey'  -- 'apikey' | 'token' (token+salt)
                                    -- fallback, 2026-08-11-003). DEFAULT is a
                                    -- migration fallback for pre-existing rows
                                    -- (all apiKey pre-fallback); every new write
                                    -- passes auth_mode explicitly.
);

CREATE TABLE IF NOT EXISTS emby_sources (
    source_id   TEXT PRIMARY KEY,   -- registry key namespace ({source_id}:{itemId})
    server_url  TEXT NOT NULL,      -- CREDENTIAL-FREE base URL
    name        TEXT NOT NULL,      -- friendly display name for the source picker
    token       TEXT NOT NULL,      -- Emby AccessToken (X-Emby-Token) — credential is
                                    -- TOKEN-ONLY, never the account password (R5)
    user_id     TEXT NOT NULL,      -- Emby UserId minted at connect time
    device_id   TEXT NOT NULL       -- stable DeviceId minted at connect time
);

CREATE TABLE IF NOT EXISTS enabled_libraries (
    section_key TEXT PRIMARY KEY,
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token       TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue_state (
    position      INTEGER PRIMARY KEY,
    track_id      TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    added_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS play_counts (
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entity_type, entity_id)
);

CREATE TABLE IF NOT EXISTS play_history (
    position      INTEGER PRIMARY KEY,
    track_id      TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    played_at     TEXT NOT NULL
);

-- 2026-06-10 most-played plan U1: display metadata for counted tracks,
-- captured at count time (play_history is a bounded deque and cannot back
-- an all-time leaderboard). JSON is the same dict /api/most-played serves.
CREATE TABLE IF NOT EXISTS play_track_meta (
    track_id      TEXT PRIMARY KEY,
    metadata_json TEXT NOT NULL
);

-- 2026-06-26 track-ratings-and-tags plan U1: admin-authored, Jukeplox-LOCAL
-- per-track rating + tags, keyed by the compound track_id (NEVER written to
-- Plex). One rating row per track (1-5; 0/clear deletes the row). Tags are a
-- single JSON array per track (play_track_meta pattern), capped/normalized in
-- the setter — the small per-track cap doesn't justify a row-per-tag table.
CREATE TABLE IF NOT EXISTS track_ratings (
    track_id TEXT PRIMARY KEY,
    stars    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS track_tags (
    track_id  TEXT PRIMARY KEY,
    tags_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS genre_cache (
    name  TEXT NOT NULL,
    count INTEGER NOT NULL
);

-- 2026-06-10 per-track credits plan U2: one row per (credited act, release)
-- pair scanned from track credits. name_lower is the merge/lookup key;
-- album_id is the made (possibly server-compound) id usable by the existing
-- album drill-ins.
CREATE TABLE IF NOT EXISTS credit_cache (
    name         TEXT NOT NULL,
    name_lower   TEXT NOT NULL,
    album_id     TEXT NOT NULL,
    album_title  TEXT NOT NULL,
    album_artist TEXT NOT NULL,
    album_thumb  TEXT,
    album_year   INTEGER,
    server_name  TEXT,
    PRIMARY KEY (name_lower, album_id)
);
CREATE INDEX IF NOT EXISTS idx_credit_cache_name_lower ON credit_cache (name_lower);

-- 2026-06-21 browse-index plan U1: persistent cross-server browse index.
-- Generalizes the credit_cache pattern (atomic-replace cache keyed by a
-- normalized lookup column) to the full artist + album roster, so drill-ins
-- resolve via an indexed lookup instead of re-loading every library's full
-- artist list. base_key / *_base columns hold RULE-INDEPENDENT normalization
-- (app.plex.client._normalize_text — case+typographic fold+strip, NO pattern
-- rules); the rule-aware merge stays at request time so rule edits need no
-- rebuild (plan R11). Raw title/artist are preserved so the existing
-- request-time dedup/group pipeline reconstructs Artist/Album objects unchanged.
CREATE TABLE IF NOT EXISTS browse_artist_index (
    artist_id     TEXT PRIMARY KEY,   -- compound "{machine_id}:{rating_key}"
    title         TEXT NOT NULL,
    base_key      TEXT NOT NULL,
    thumb         TEXT,
    release_count INTEGER,
    server_name   TEXT,
    section_key   TEXT
);
CREATE INDEX IF NOT EXISTS idx_browse_artist_base ON browse_artist_index (base_key);

CREATE TABLE IF NOT EXISTS browse_album_index (
    album_id        TEXT PRIMARY KEY,  -- compound "{machine_id}:{rating_key}"
    title           TEXT NOT NULL,
    title_base      TEXT NOT NULL,
    artist          TEXT NOT NULL,
    artist_base_key TEXT NOT NULL,
    year            INTEGER,
    thumb           TEXT,
    subtype         TEXT,
    added_at        INTEGER,
    track_count     INTEGER,
    server_name     TEXT,
    section_key     TEXT
);
CREATE INDEX IF NOT EXISTS idx_browse_album_artist ON browse_album_index (artist_base_key);
CREATE INDEX IF NOT EXISTS idx_browse_album_identity ON browse_album_index (title_base, artist_base_key);

-- 2026-10-19 client-experience rig U10: guest-reported experience records.
--
-- Deliberately thin, and deliberately joinless. There is no identifier column
-- of any kind: the population is a house party, not the open internet, so a
-- handful of bucketed attributes can narrow to one phone if something exists to
-- join them on. Time is stored to the MINUTE for the same reason.
--
-- `payload_json` is the record exactly as the guest's browser sent it, so the
-- operator-facing view can show precisely what is stored rather than a
-- reinterpretation of it.
--
-- Retention is a rolling row cap applied on write (see prune_client_reports):
-- without one this grows without bound across parties, which is a
-- data-minimisation problem even though nothing ever leaves the installation.
CREATE TABLE IF NOT EXISTS client_reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    minute       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    engine       TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_client_reports_id ON client_reports (id);

-- 2026-06-27 multi-source plan U5: track-grained UNIFIED CATALOG. Supersedes
-- the browse-index (artist+album only) by adding a track table, a STABLE
-- allocate-once local identity per entity (the `identity` PK), an
-- external-ID / normalized-hash lookup table (catalog_identity_alias) that
-- makes identity match-forward across rescans, and a priority-ordered
-- per-entity holds list (catalog_holds) naming which sources hold each entity
-- plus the provider-local stream/drill key for each. The browse-index tables
-- are retained IN PARALLEL until a new source type validates (plan U7 rollback
-- window). Content tables (artist/album/track/holds) are atomic-replaced per
-- scan; the alias table is DURABLE (never wiped) so stable identities — and the
-- ratings/play-counts re-keyed onto them (U7) — survive rebuilds. base_key /
-- *_base columns hold rule-independent normalization (the rule-aware merge runs
-- at request time, mirroring the browse-index), so rule edits need no rebuild.
CREATE TABLE IF NOT EXISTS catalog_artist (
    identity      TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    base_key      TEXT NOT NULL,
    thumb         TEXT,
    release_count INTEGER
);
CREATE INDEX IF NOT EXISTS idx_catalog_artist_base ON catalog_artist (base_key);

CREATE TABLE IF NOT EXISTS catalog_album (
    identity        TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    title_base      TEXT NOT NULL,
    artist          TEXT NOT NULL,
    artist_base_key TEXT NOT NULL,
    year            INTEGER,
    thumb           TEXT,
    subtype         TEXT,
    added_at        INTEGER,
    track_count     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_catalog_album_artist ON catalog_album (artist_base_key);
CREATE INDEX IF NOT EXISTS idx_catalog_album_identity ON catalog_album (title_base, artist_base_key);

CREATE TABLE IF NOT EXISTS catalog_track (
    identity        TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    title_base      TEXT NOT NULL,
    artist          TEXT NOT NULL,
    artist_base_key TEXT NOT NULL,
    album           TEXT,
    album_identity  TEXT,
    album_artist    TEXT,
    duration_ms     INTEGER,
    disc_number     INTEGER,
    track_number    INTEGER,
    genre           TEXT,
    year            INTEGER,
    thumb           TEXT,
    popularity      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_catalog_track_album ON catalog_track (album_identity);
CREATE INDEX IF NOT EXISTS idx_catalog_track_identity ON catalog_track (title_base, artist_base_key);

-- Which sources hold each entity, and the provider-local key (stream-key
-- remainder for tracks; per-source drill key for albums). priority is the
-- global source-priority rank captured at scan time (lower = higher); fallback
-- (U9) walks this list. PK is per (entity, source) so one source holds an
-- entity once.
CREATE TABLE IF NOT EXISTS catalog_holds (
    entity_type        TEXT NOT NULL,    -- 'track' | 'album' | 'artist'
    identity           TEXT NOT NULL,
    source_id          TEXT NOT NULL,
    provider_local_key TEXT NOT NULL,
    priority           INTEGER NOT NULL,
    server_name        TEXT,
    PRIMARY KEY (entity_type, identity, source_id)
);
CREATE INDEX IF NOT EXISTS idx_catalog_holds_entity ON catalog_holds (entity_type, identity);
CREATE INDEX IF NOT EXISTS idx_catalog_holds_source ON catalog_holds (source_id);

-- DURABLE find-or-create lookup: external ID (MusicBrainz etc.) or
-- normalized-hash key → stable local identity. Never wiped by a scan, so a
-- late external ID can attach as an alias of an existing identity (U7) and a
-- vanished-then-returned entity reuses its identity. Lookup keys carry an
-- entity_type scope so a track and album sharing a raw id never collide.
CREATE TABLE IF NOT EXISTS catalog_identity_alias (
    entity_type TEXT NOT NULL,
    lookup_key  TEXT NOT NULL,
    identity    TEXT NOT NULL,
    PRIMARY KEY (entity_type, lookup_key)
);
CREATE INDEX IF NOT EXISTS idx_catalog_alias_identity ON catalog_identity_alias (entity_type, identity);

-- The prepared browse answer: the exact bytes a guest receives, derived once
-- per input change instead of once per request. Served ONLY when `signature`
-- matches the signature composed from current inputs, so a missed
-- invalidation degrades to live derivation rather than to a wrong answer.
--
-- Keyed by (facet, path) because the serving path is derived from live source
-- registry membership rather than configuration: an intermittently-reachable
-- non-Plex source flips it without operator action, and a single-key table
-- would evict the other path's warm bytes on every flip.
--
-- Only the COMPRESSED copy is stored. aiosqlite serializes statements per
-- connection on the one shared connection, so a multi-megabyte write stalls
-- every reader too, not just other writers -- ~307 KB instead of ~3 MB is an
-- order of magnitude less time holding it. A client that does not accept
-- compression is served by expanding this off the event loop.
CREATE TABLE IF NOT EXISTS prepared_browse (
    facet      TEXT NOT NULL,
    path       TEXT NOT NULL,
    signature  TEXT NOT NULL,
    body_gzip  BLOB NOT NULL,
    raw_len    INTEGER NOT NULL,
    built_at   TEXT NOT NULL,
    PRIMARY KEY (facet, path)
);
"""


def _conn() -> aiosqlite.Connection:
    assert _db is not None, "Database not initialized — call init_db() first"
    return _db


async def init_db() -> None:
    global _db
    _db = await aiosqlite.connect(settings.db_path)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(_SCHEMA)
    await _migrate_columns()
    await _migrate_seal_credentials()
    await _db.commit()


async def _migrate_columns() -> None:
    """Idempotent column additions for pre-existing databases.

    CREATE TABLE IF NOT EXISTS never alters existing tables, so columns
    added after a table first shipped need a guarded ALTER. SQLite ADD
    COLUMN is metadata-only (cheap, non-destructive); existing rows get
    NULL, which callers must treat as "unknown".
    """
    async with _db.execute("PRAGMA table_info(plex_servers)") as cur:
        cols = {row["name"] async for row in cur}
    if "owned" not in cols:
        # Collected-library plan U1 (2026-06-11): NULL = ownership unknown
        # (server linked before this shipped) → ranks after known-owned,
        # alphabetical fallback. A re-link/re-save populates it.
        await _db.execute("ALTER TABLE plex_servers ADD COLUMN owned INTEGER")
    if "status" not in cols:
        # Source-health plan U1 (2026-11-21): default only — SQLite cannot ADD a
        # CHECK constraint; the fresh-table CHECK in _SCHEMA guards new installs
        # and set_plex_server_status validates in Python for both.
        await _db.execute(
            "ALTER TABLE plex_servers ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown'")
        # Every server saved BEFORE this build gets a baseline marker (KTD9):
        # its first usable probe records the libraries it already has without
        # enabling any (an unticked owned library has no row and must stay
        # off). The marker is what tells that row apart from a NEW server that
        # happened to be unreachable the first time plex.tv listed it — which
        # has no marker, so its owned libraries are enabled when it first
        # answers (2026-11-22 review #9).
        await _db.execute(
            "INSERT OR IGNORE INTO plex_seen_libraries (machine_id, section_key, first_seen_at) "
            "SELECT machine_id, ?, ? FROM plex_servers",
            (PLEX_SEEN_BASELINE_MARKER, utc_now_iso()))
    if "status_checked_at" not in cols:
        await _db.execute("ALTER TABLE plex_servers ADD COLUMN status_checked_at TEXT")
    if "missing_since" not in cols:
        await _db.execute("ALTER TABLE plex_servers ADD COLUMN missing_since TEXT")

    async with _db.execute("PRAGMA table_info(browse_album_index)") as cur:
        album_cols = {row["name"] async for row in cur}
    if "added_at" not in album_cols:
        # Recently Added plan U2: NULL = add-date unknown (index built before
        # this shipped) → sorts last in the feed. The next crawl populates it.
        await _db.execute("ALTER TABLE browse_album_index ADD COLUMN added_at INTEGER")
    if "track_count" not in album_cols:
        # Same-title plan U2: NULL = track count unknown (index built before this
        # shipped) → can't confirm "same release" for cross-server folding, so
        # treated conservatively (no fold). The next crawl populates it.
        await _db.execute("ALTER TABLE browse_album_index ADD COLUMN track_count INTEGER")

    async with _db.execute("PRAGMA table_info(catalog_track)") as cur:
        catalog_track_cols = {row["name"] async for row in cur}
    if "popularity" not in catalog_track_cols:
        # Search ranking: Plex's Last.fm-derived play count per track. NULL
        # until the next scan, which runs at every startup, fills it.
        await _db.execute("ALTER TABLE catalog_track ADD COLUMN popularity INTEGER")

    async with _db.execute("PRAGMA table_info(subsonic_sources)") as cur:
        sub_cols = {row["name"] async for row in cur}
    if "auth_mode" not in sub_cols:
        # token+salt fallback (2026-08-11-003 U2): pre-existing Subsonic sources
        # were all apiKey, so the DEFAULT correctly stamps them 'apikey'. A
        # constant DEFAULT keeps the NOT NULL ADD COLUMN legal on SQLite.
        await _db.execute(
            "ALTER TABLE subsonic_sources ADD COLUMN auth_mode TEXT NOT NULL "
            "DEFAULT 'apikey'")


async def _migrate_seal_credentials() -> None:
    """One-time upgrade: re-seal any plaintext credential rows at rest (U17/R24).

    Runs on every init_db but is idempotent — already-sealed rows are skipped, so
    after the first upgrade it's a few cheap SELECTs over tiny tables. Reads the
    RAW stored value (not via the opening accessors) and rewrites it sealed. A
    leaked pre-U17 DB still has plaintext tokens until this runs once."""
    from app.sources import secrets

    async def _reseal(select_sql: str, update_sql: str, key_col: str) -> None:
        async with _db.execute(select_sql) as cur:
            rows = [(r[key_col], r["token"]) async for r in cur]
        for key, tok in rows:
            if tok and not secrets.is_sealed(tok):
                await _db.execute(update_sql, (secrets.seal(tok), key))

    await _reseal(
        "SELECT id, token FROM plex_config",
        "UPDATE plex_config SET token = ? WHERE id = ?", "id")
    await _reseal(
        "SELECT machine_id, token FROM plex_servers",
        "UPDATE plex_servers SET token = ? WHERE machine_id = ?", "machine_id")
    await _reseal(
        "SELECT source_id, token FROM jellyfin_sources",
        "UPDATE jellyfin_sources SET token = ? WHERE source_id = ?", "source_id")
    await _reseal(
        "SELECT source_id, token FROM subsonic_sources",
        "UPDATE subsonic_sources SET token = ? WHERE source_id = ?", "source_id")
    await _reseal(
        "SELECT source_id, token FROM emby_sources",
        "UPDATE emby_sources SET token = ? WHERE source_id = ?", "source_id")


async def close_db() -> None:
    global _db
    if _db is not None:
        await _db.close()
        _db = None


# ── settings ─────────────────────────────────────────────────────────────────

async def get_setting(key: str, default: str | None = None) -> str | None:
    async with _conn().execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
        row = await cur.fetchone()
        return row["value"] if row else default


async def _upsert_setting(db, key: str, value: str) -> None:
    """Write one setting without committing, so it can join a transaction."""
    await db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


async def set_setting(key: str, value: str) -> None:
    db = _conn()
    await _upsert_setting(db, key, value)
    await db.commit()


async def get_settings_with_prefix(prefix: str) -> dict[str, str]:
    """Return all settings whose key starts with `prefix`, keyed by the
    suffix (prefix stripped). Used by callers that need to bulk-load
    namespaced keys (e.g. per-device AirPlay protocol verdicts) without
    issuing one round-trip per device.
    """
    async with _conn().execute(
        "SELECT key, value FROM settings WHERE key LIKE ?",
        (f"{prefix}%",),
    ) as cur:
        return {row["key"][len(prefix):]: row["value"] async for row in cur}


async def delete_setting(key: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM settings WHERE key = ?", (key,))
    await db.commit()


# ── plex config ───────────────────────────────────────────────────────────────

async def get_plex_config() -> dict | None:
    from app.sources import secrets
    async with _conn().execute("SELECT * FROM plex_config WHERE id = 1") as cur:
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["token"] = secrets.open_secret(d.get("token"))  # U17: opened for use
        return d


async def set_plex_config(server_url: str, token: str, client_id: str) -> None:
    from app.sources import secrets
    db = _conn()
    await db.execute(
        "INSERT INTO plex_config (id, server_url, token, client_id) VALUES (1, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "server_url = excluded.server_url, token = excluded.token, client_id = excluded.client_id",
        (server_url, secrets.seal(token), client_id),  # U17: sealed at rest (R24)
    )
    await db.commit()


# ── plex servers (multi-server support + source health, 2026-11-21 plan U1) ──

PLEX_SERVER_STATUSES = frozenset(
    {"usable", "token_rejected", "unreachable", "no_longer_shared", "unknown"})


def utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def reconcile_plex_servers(servers: list[dict], *, mark_missing: bool) -> dict:
    """The ONE writer of the plex_servers table (KTD2): an upsert that never
    deletes a row.

    In a single ``BEGIN IMMEDIATE`` transaction under ``_write_tx_lock``:

    1. upsert every supplied row by machine id, keeping the saved ``name`` /
       ``owner`` / ``server_url`` when the incoming value is empty, sealing the
       token at rest (R24), and setting status to the row's ``status`` key when
       given (a resource with no usable address arrives as ``unreachable``) or
       ``usable`` otherwise; a supplied row that was ``no_longer_shared``
       returns to usable with ``missing_since`` cleared;
    2. when ``mark_missing`` is set, mark every row NOT supplied
       ``no_longer_shared`` with ``missing_since`` set once (never bumped);
    3. tombstoned machine ids (``plex_removed_servers``) are skipped in SQL.

    Returns ``{"added", "returned", "vanished", "changed_tokens"}`` as lists of
    machine ids — never a token value. ``new_libraries`` is the caller's
    (U2) business: libraries are not known here.
    """
    from app.sources import secrets
    db = _conn()
    now = utc_now_iso()
    supplied = [s for s in servers if s.get("machine_id")]
    supplied_ids = [s["machine_id"] for s in supplied]
    result = {"added": [], "returned": [], "vanished": [], "changed_tokens": []}
    async with _write_tx_lock:
        await _begin_immediate(db, "reconcile_plex_servers")
        try:
            async with db.execute(
                "SELECT machine_id, token, status FROM plex_servers") as cur:
                before = {r["machine_id"]: (r["token"], r["status"]) async for r in cur}
            async with db.execute("SELECT machine_id FROM plex_removed_servers") as cur:
                tombstoned = {r["machine_id"] async for r in cur}
            for s in supplied:
                mid = s["machine_id"]
                if mid in tombstoned:
                    continue
                status = s.get("status") or "usable"
                if status not in PLEX_SERVER_STATUSES or status == "no_longer_shared":
                    raise ValueError("reconcile_plex_servers: bad status for a supplied row")
                owned = s.get("owned")
                prior = before.get(mid)
                if prior is None:
                    result["added"].append(mid)
                else:
                    if prior[1] == "no_longer_shared":
                        result["returned"].append(mid)
                    if secrets.open_secret(prior[0]) != (s.get("token") or ""):
                        result["changed_tokens"].append(mid)
                # Tombstone filter is ALSO in SQL so a row can never be inserted
                # for a removed server even if the Python set above is stale.
                await db.execute(
                    "INSERT INTO plex_servers (machine_id, server_url, name, owner, token, "
                    "client_id, owned, status, status_checked_at, missing_since) "
                    "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL "
                    "WHERE NOT EXISTS (SELECT 1 FROM plex_removed_servers WHERE machine_id = ?) "
                    "ON CONFLICT(machine_id) DO UPDATE SET "
                    "server_url = CASE WHEN excluded.server_url = '' THEN plex_servers.server_url "
                    "                  ELSE excluded.server_url END, "
                    "name = CASE WHEN excluded.name = '' THEN plex_servers.name ELSE excluded.name END, "
                    "owner = CASE WHEN excluded.owner = '' THEN plex_servers.owner ELSE excluded.owner END, "
                    "token = excluded.token, client_id = excluded.client_id, "
                    "owned = COALESCE(excluded.owned, plex_servers.owned), "
                    "status = excluded.status, status_checked_at = excluded.status_checked_at, "
                    "missing_since = NULL",
                    (mid, s.get("server_url") or "", s.get("name") or "", s.get("owner") or "",
                     secrets.seal(s.get("token") or "") or "", s.get("client_id") or "",
                     None if owned is None else int(bool(owned)), status, now, mid),
                )
            if mark_missing:
                placeholders = ",".join("?" * len(supplied_ids))
                not_in = f" AND machine_id NOT IN ({placeholders})" if supplied_ids else ""
                async with db.execute(
                    "SELECT machine_id FROM plex_servers WHERE status != 'no_longer_shared'"
                    + not_in, supplied_ids) as cur:
                    result["vanished"] = sorted([r["machine_id"] async for r in cur])
                await db.execute(
                    "UPDATE plex_servers SET status = 'no_longer_shared', "
                    "status_checked_at = ?, "
                    "missing_since = COALESCE(missing_since, ?) "
                    "WHERE 1=1" + not_in,
                    [now, now, *supplied_ids],
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return result


async def set_plex_server_status(machine_id: str, status: str) -> None:
    """Record one server's probe / 401 outcome, stamping ``status_checked_at`` and
    maintaining the ``missing_since`` invariant (set once on entering
    ``no_longer_shared``, cleared on leaving it). Validated in Python because a
    migrated table has no CHECK."""
    if status not in PLEX_SERVER_STATUSES:
        raise ValueError(f"unknown plex server status {status!r}")
    now = utc_now_iso()
    db = _conn()
    # Holds ``_write_tx_lock`` (2026-11-22 review #3): the 401 path fires this
    # as a fire-and-forget task, and an unlocked implicit transaction open
    # across the execute->commit await interleaves with a locked
    # ``BEGIN IMMEDIATE`` block (reconcile / delete) on the one shared
    # connection -- the play-count writers' lesson. No caller holds the lock.
    async with _write_tx_lock:
        if status == "no_longer_shared":
            await db.execute(
                "UPDATE plex_servers SET status = ?, status_checked_at = ?, "
                "missing_since = COALESCE(missing_since, ?) WHERE machine_id = ?",
                (status, now, now, machine_id))
        else:
            await db.execute(
                "UPDATE plex_servers SET status = ?, status_checked_at = ?, "
                "missing_since = NULL WHERE machine_id = ?",
                (status, now, machine_id))
        await db.commit()


async def get_plex_servers(include_vanished: bool = False) -> list[dict]:
    """Saved Plex servers with tokens opened for use. A ``no_longer_shared`` row
    is excluded by default so no client is ever built for a vanished server
    (KTD6); the admin list passes ``include_vanished=True``."""
    from app.sources import secrets
    sql = "SELECT * FROM plex_servers"
    if not include_vanished:
        sql += " WHERE status != 'no_longer_shared'"
    async with _conn().execute(sql) as cur:
        rows = [dict(row) async for row in cur]
    for r in rows:
        r["token"] = secrets.open_secret(r.get("token"))  # U17: opened for use
    return rows


async def get_plex_server_statuses() -> dict[str, str]:
    """machine_id -> status for every saved server. Reads NO token column, so
    it can sit on the guest read path (``get_effective_enabled_libraries``)
    without opening a credential."""
    async with _conn().execute("SELECT machine_id, status FROM plex_servers") as cur:
        return {r["machine_id"]: r["status"] async for r in cur}


async def get_plex_server_names() -> dict[str, str]:
    """machine_id -> display name for every saved server, token column untouched
    (log lines and admin text that name a server without opening a credential)."""
    async with _conn().execute("SELECT machine_id, name FROM plex_servers") as cur:
        return {r["machine_id"]: (r["name"] or "") async for r in cur}


def _prefix_match_sql(column: str) -> str:
    """``column`` is ``"{prefix}:..."`` — a length-bounded substring compare,
    never LIKE: a machine id may contain ``_``, which LIKE treats as a wildcard.
    Bind ``(len(prefix) + 1, prefix + ":")``."""
    return f"substr({column}, 1, ?) = ?"


async def delete_plex_server(machine_id: str) -> None:
    """Admin removes a Plex server (KTD10): in ONE transaction delete the server
    row, its ``enabled_libraries`` and ``plex_seen_libraries`` rows (library keys
    by length-bounded prefix), drop it from the ``disabled_sources`` veto (the
    settings row is rewritten inline — ``set_setting`` self-commits and so cannot
    be called inside the transaction), and write the tombstone. All or nothing."""
    db = _conn()
    now = utc_now_iso()
    bind = (len(machine_id) + 1, machine_id + ":")
    async with _write_tx_lock:
        await _begin_immediate(db, "delete_plex_server")
        try:
            await db.execute("DELETE FROM plex_servers WHERE machine_id = ?", (machine_id,))
            await db.execute(
                f"DELETE FROM enabled_libraries WHERE {_prefix_match_sql('section_key')}", bind)
            await db.execute(
                "DELETE FROM plex_seen_libraries WHERE machine_id = ?", (machine_id,))
            async with db.execute(
                "SELECT value FROM settings WHERE key = 'disabled_sources'") as cur:
                row = await cur.fetchone()
            if row is not None:
                vetoed = _parse_disabled_sources(row["value"])
                if machine_id in vetoed:
                    await db.execute(
                        "UPDATE settings SET value = ? WHERE key = 'disabled_sources'",
                        (_json.dumps([v for v in vetoed if v != machine_id]),))
            await db.execute(
                "INSERT INTO plex_removed_servers (machine_id, removed_at) VALUES (?, ?) "
                "ON CONFLICT(machine_id) DO UPDATE SET removed_at = excluded.removed_at",
                (machine_id, now))
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def get_plex_tombstones() -> list[str]:
    async with _conn().execute(
        "SELECT machine_id FROM plex_removed_servers ORDER BY machine_id") as cur:
        return [r["machine_id"] async for r in cur]


async def clear_plex_tombstones() -> None:
    """A connect is the admin asking for the whole account again (KTD10).
    Holds ``_write_tx_lock`` like every other implicit-transaction writer."""
    db = _conn()
    async with _write_tx_lock:
        await db.execute("DELETE FROM plex_removed_servers")
        await db.commit()


# ``plex_seen_libraries`` row with this section key = "saved before the
# source-health build; baseline pending" (KTD9). Written by the U1 migration
# for every row that existed then, and by nothing else in production.
PLEX_SEEN_BASELINE_MARKER = ""


async def get_plex_seen_libraries(machine_id: str) -> list[str]:
    """Section keys the refresh has recorded for a server — the baseline marker
    is not a library and is never returned here."""
    async with _conn().execute(
        "SELECT section_key FROM plex_seen_libraries WHERE machine_id = ? AND section_key != ? "
        "ORDER BY section_key", (machine_id, PLEX_SEEN_BASELINE_MARKER)) as cur:
        return [r["section_key"] async for r in cur]


async def plex_seen_baseline_pending(machine_id: str) -> bool:
    """True while a pre-upgrade server still carries its baseline marker, i.e.
    no usable probe has recorded its libraries yet."""
    async with _conn().execute(
        "SELECT 1 FROM plex_seen_libraries WHERE machine_id = ? AND section_key = ?",
        (machine_id, PLEX_SEEN_BASELINE_MARKER)) as cur:
        return await cur.fetchone() is not None


async def mark_plex_seen_baseline_pending(machine_ids) -> None:
    """Write the baseline marker for servers (what the U1 migration does for
    every pre-existing row; tests use it to stage an upgraded install)."""
    ids = [str(m) for m in machine_ids]
    if not ids:
        return
    db = _conn()
    now = utc_now_iso()
    async with _write_tx_lock:
        await db.executemany(
            "INSERT OR IGNORE INTO plex_seen_libraries (machine_id, section_key, first_seen_at) "
            "VALUES (?, ?, ?)",
            [(m, PLEX_SEEN_BASELINE_MARKER, now) for m in ids])
        await db.commit()


async def add_plex_seen_libraries(machine_id: str, keys) -> None:
    """Record libraries as seen (idempotent; ``first_seen_at`` is kept). The
    first real key retires the server's baseline marker, if any."""
    keys = [str(k) for k in keys if str(k) != PLEX_SEEN_BASELINE_MARKER]
    if not keys:
        return
    db = _conn()
    now = utc_now_iso()
    async with _write_tx_lock:
        await db.executemany(
            "INSERT OR IGNORE INTO plex_seen_libraries (machine_id, section_key, first_seen_at) "
            "VALUES (?, ?, ?)",
            [(machine_id, k, now) for k in keys])
        await db.execute(
            "DELETE FROM plex_seen_libraries WHERE machine_id = ? AND section_key = ?",
            (machine_id, PLEX_SEEN_BASELINE_MARKER))
        await db.commit()


async def get_plex_account_token() -> str | None:
    """The sealed plex.tv account token captured at connect (KTD3). An absent,
    empty, or unopenable value reads as ``None`` so the bootstrap path runs
    instead of a plex.tv call with an empty token."""
    return (await get_sealed_setting("plex_account_token")) or None


async def set_plex_account_token(token: str | None) -> None:
    await set_sealed_setting("plex_account_token", token)


# ── jellyfin sources (multi-source plan U10) ─────────────────────────────────

async def get_jellyfin_sources() -> list[dict]:
    from app.sources import secrets
    async with _conn().execute("SELECT * FROM jellyfin_sources") as cur:
        rows = [dict(row) async for row in cur]
    for r in rows:
        r["token"] = secrets.open_secret(r.get("token"))  # U17: opened for use
    return rows


async def save_jellyfin_source(
    source_id: str, server_url: str, name: str, token: str, user_id: str, device_id: str,
) -> None:
    """Upsert one Jellyfin source. Stores the AccessToken + UserId only — the
    account password is never accepted here (plan R24: credential token-only).
    The token is sealed at rest via app.sources.secrets (U17)."""
    from app.sources import secrets
    db = _conn()
    await db.execute(
        "INSERT INTO jellyfin_sources (source_id, server_url, name, token, user_id, device_id) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET "
        "server_url = excluded.server_url, name = excluded.name, token = excluded.token, "
        "user_id = excluded.user_id, device_id = excluded.device_id",
        (source_id, server_url, name, secrets.seal(token), user_id, device_id),  # U17 (R24)
    )
    await db.commit()


async def delete_jellyfin_source(source_id: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM jellyfin_sources WHERE source_id = ?", (source_id,))
    await db.commit()


# ── subsonic sources (multi-source plan 2026-08-10-003 U3) ───────────────────

async def get_subsonic_sources() -> list[dict]:
    from app.sources import secrets
    async with _conn().execute("SELECT * FROM subsonic_sources") as cur:
        rows = [dict(row) async for row in cur]
    for r in rows:
        r["token"] = secrets.open_secret(r.get("token"))  # U3: opened for use
    return rows


async def save_subsonic_source(
    source_id: str, server_url: str, name: str, token: str, user: str, client: str,
    auth_mode: str,
) -> None:
    """Upsert one OpenSubsonic source. ``auth_mode`` ('apikey' | 'token') is a
    REQUIRED argument (no Python default) so a forgotten mode fails loudly rather
    than silently mis-authing a token server as apiKey (the column's DEFAULT is a
    migration-only fallback for pre-existing rows). ``token`` is the mode's secret
    — the API key or the account password — sealed at rest via app.sources.secrets;
    the server_url stays credential-free (the secret rides query params only in
    server-side fetches, U5)."""
    from app.sources import secrets
    db = _conn()
    await db.execute(
        "INSERT INTO subsonic_sources "
        "(source_id, server_url, name, token, user, client, auth_mode) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET "
        "server_url = excluded.server_url, name = excluded.name, token = excluded.token, "
        "user = excluded.user, client = excluded.client, auth_mode = excluded.auth_mode",
        (source_id, server_url, name, secrets.seal(token), user, client, auth_mode),
    )
    await db.commit()


async def delete_subsonic_source(source_id: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM subsonic_sources WHERE source_id = ?", (source_id,))
    await db.commit()


# ── emby sources (multi-source plan 2026-08-10-003 U3) ───────────────────────

async def get_emby_sources() -> list[dict]:
    from app.sources import secrets
    async with _conn().execute("SELECT * FROM emby_sources") as cur:
        rows = [dict(row) async for row in cur]
    for r in rows:
        r["token"] = secrets.open_secret(r.get("token"))  # U3: opened for use
    return rows


async def save_emby_source(
    source_id: str, server_url: str, name: str, token: str, user_id: str, device_id: str,
) -> None:
    """Upsert one Emby source. Stores the AccessToken + UserId only — the account
    password is never accepted here (R5: credential token-only). The server_url is
    credential-free. The token is sealed at rest via app.sources.secrets (U3)."""
    from app.sources import secrets
    db = _conn()
    await db.execute(
        "INSERT INTO emby_sources (source_id, server_url, name, token, user_id, device_id) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET "
        "server_url = excluded.server_url, name = excluded.name, token = excluded.token, "
        "user_id = excluded.user_id, device_id = excluded.device_id",
        (source_id, server_url, name, secrets.seal(token), user_id, device_id),  # U3 (R5a)
    )
    await db.commit()


async def delete_emby_source(source_id: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM emby_sources WHERE source_id = ?", (source_id,))
    await db.commit()


# ── local file sources (multi-source plan U11) ───────────────────────────────

async def get_local_sources() -> list[dict]:
    async with _conn().execute("SELECT * FROM local_sources") as cur:
        return [dict(row) async for row in cur]


async def save_local_source(source_id: str, name: str, root_dir: str) -> None:
    """Upsert one local-files source (a crawled root directory). Read-only — no
    credential, no media writes (plan R6)."""
    db = _conn()
    await db.execute(
        "INSERT INTO local_sources (source_id, name, root_dir) VALUES (?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET name = excluded.name, root_dir = excluded.root_dir",
        (source_id, name, root_dir),
    )
    await db.commit()


async def delete_local_source(source_id: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM local_sources WHERE source_id = ?", (source_id,))
    await db.commit()


# ── enabled libraries ─────────────────────────────────────────────────────────

async def get_enabled_libraries() -> list[dict]:
    async with _conn().execute("SELECT * FROM enabled_libraries ORDER BY name") as cur:
        return [dict(row) async for row in cur]


def source_id_from_section_key(section_key) -> str:
    """The owning source_id of a library section key. Keys are
    ``"{source_id}:{section}"``; the legacy single Plex server (machine_id == "")
    emits a bare, colon-less key whose source_id is "" (Libraries-panel U2)."""
    k = str(section_key)
    return k.split(":", 1)[0] if ":" in k else ""


async def get_effective_enabled_libraries() -> list[dict]:
    """Enabled-library rows MINUS any whose source is vetoed via
    ``disabled_sources`` (Libraries-panel U2). This is the guest-visible gate:
    every read path that decides what content reaches guests filters through here,
    so a whole-source OFF switch hides all of that source's libraries WITHOUT
    deleting their ``enabled_libraries`` rows — the per-library selection is
    remembered across an off->on toggle. The admin per-library listing keeps using
    ``get_enabled_libraries`` (raw) so the drill-in still shows a vetoed source's
    remembered checkboxes."""
    rows = await get_enabled_libraries()
    try:
        disabled = set(await get_disabled_sources())
    except Exception:
        # Veto set unreadable (e.g. DB error) -> fail open, serve all enabled, same
        # availability posture as get_enabled_libraries itself. A dead settings read
        # would break get_enabled_libraries too, so nothing is lost by not vetoing.
        disabled = set()
    # Source-health plan U1 / KTD6: a server plex.tv no longer lists is hidden
    # at this same chokepoint. EXCLUSION only — legacy keys resolve to "" and
    # Jellyfin/Subsonic/Emby/local keys have no server status; an inclusion
    # filter would hide all of them. Reads no token. Fails open like the veto.
    try:
        statuses = await get_plex_server_statuses()
        vanished = {m for m, st in statuses.items() if st == "no_longer_shared"}
    except Exception:
        vanished = set()
    excluded = disabled | vanished
    if not excluded:
        return rows
    return [r for r in rows if source_id_from_section_key(r["section_key"]) not in excluded]


async def toggle_library(section_key: str, name: str, enabled: bool) -> None:
    db = _conn()
    if enabled:
        await db.execute(
            "INSERT INTO enabled_libraries (section_key, name) VALUES (?, ?) "
            "ON CONFLICT(section_key) DO UPDATE SET name = excluded.name",
            (section_key, name),
        )
    else:
        await db.execute(
            "DELETE FROM enabled_libraries WHERE section_key = ?", (section_key,)
        )
    await db.commit()


# ── sessions ──────────────────────────────────────────────────────────────────

async def create_session(token: str, created_at: str, expires_at: str) -> None:
    db = _conn()
    await db.execute(
        "INSERT INTO admin_sessions (token, created_at, expires_at) VALUES (?, ?, ?)",
        (token, created_at, expires_at),
    )
    await db.commit()


async def get_session(token: str) -> dict | None:
    async with _conn().execute(
        "SELECT * FROM admin_sessions WHERE token = ?", (token,)
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


async def delete_session(token: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))
    await db.commit()


async def delete_expired_sessions(now: str) -> None:
    db = _conn()
    await db.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
    await db.commit()


ADMIN_PASSWORD_ENABLED_KEY = "admin_password_enabled"


async def get_admin_password_enabled() -> bool:
    return await get_setting(ADMIN_PASSWORD_ENABLED_KEY) != "0"


async def create_auto_session(token: str, created_at: str, expires_at: str) -> bool:
    """Insert an automatic sign-in session only while setup is complete and the
    password is still off, re-checked under the write lock. Turning the
    password on deletes every other session in the same lock, so a request that
    read "off" just before that cannot leave a session behind. Returns False,
    inserting nothing, when the password is on.
    """
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "create_auto_session")
        try:
            async with db.execute(
                "SELECT key, value FROM settings WHERE key IN ('setup_complete', ?)",
                (ADMIN_PASSWORD_ENABLED_KEY,),
            ) as cur:
                values = {row["key"]: row["value"] for row in await cur.fetchall()}
            if not values.get("setup_complete") or values.get(ADMIN_PASSWORD_ENABLED_KEY) != "0":
                await db.rollback()
                return False
            await db.execute(
                "INSERT INTO admin_sessions (token, created_at, expires_at) VALUES (?, ?, ?)",
                (token, created_at, expires_at),
            )
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise


async def apply_admin_auth_change(
    keep_token: str, updates: dict[str, str], *, sign_out_others: bool,
) -> bool:
    """Write auth settings on behalf of a signed-in caller, in one transaction.

    The caller's session is re-checked inside the transaction, so a browser
    that another browser has just signed out cannot still flip the password
    state. Returns False, changing nothing, when that session is missing or
    expired.
    """
    now = datetime.now(UTC).isoformat()
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "apply_admin_auth_change")
        try:
            async with db.execute(
                "SELECT 1 FROM admin_sessions WHERE token = ? AND expires_at > ?",
                (keep_token, now),
            ) as cur:
                if await cur.fetchone() is None:
                    await db.rollback()
                    return False
            for key, value in updates.items():
                await _upsert_setting(db, key, value)
            if sign_out_others:
                await db.execute(
                    "DELETE FROM admin_sessions WHERE token != ?", (keep_token,))
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise


# ── queue state ───────────────────────────────────────────────────────────────

async def save_queue(items: list[dict]) -> None:
    async with _write_tx_lock:
        db = _conn()
        # aiosqlite's default mode auto-manages the transaction around
        # the DELETE + executemany + commit pair. Explicit
        # BEGIN IMMEDIATE was throwing "cannot start a transaction
        # within a transaction" when save_queue and save_history fired
        # concurrently on track-end, which broke queue auto-advance.
        try:
            await db.execute("DELETE FROM queue_state")
            await db.executemany(
                "INSERT INTO queue_state (position, track_id, metadata_json, added_at) "
                "VALUES (?, ?, ?, ?)",
                [(i, item["track_id"], item["metadata_json"], item["added_at"]) for i, item in enumerate(items)],
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def load_queue() -> list[dict]:
    async with _conn().execute("SELECT * FROM queue_state ORDER BY position") as cur:
        return [dict(row) async for row in cur]


# ── play history ─────────────────────────────────────────────────────────────

async def save_history(items: list[dict]) -> None:
    async with _write_tx_lock:
        db = _conn()
        try:
            await db.execute("DELETE FROM play_history")
            await db.executemany(
                "INSERT INTO play_history (position, track_id, metadata_json, played_at) "
                "VALUES (?, ?, ?, ?)",
                [(i, item["track_id"], item["metadata_json"], item["added_at"]) for i, item in enumerate(items)],
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def load_history() -> list[dict]:
    async with _conn().execute("SELECT * FROM play_history ORDER BY position") as cur:
        rows = []
        async for row in cur:
            d = dict(row)
            d["added_at"] = d.pop("played_at")
            rows.append(d)
        return rows


# ── play counts ───────────────────────────────────────────────────────────────

async def increment_play_count(entity_type: str, entity_id: str) -> None:
    """Increment play count for a track, album, or artist. entity_type: 'track'|'album'|'artist'.

    Holds ``_write_tx_lock`` because ``state.py`` fires three of these as
    concurrent tasks on every track start, and an unlocked implicit
    transaction open across this await is what made a locked
    ``BEGIN IMMEDIATE`` elsewhere nest and fail (2026-10-21 soak: one 500 on
    the operator rebuild in 25 minutes of playback). Safe to lock: the only
    callers are ``state.py`` fire-and-forget tasks, never a locked writer in
    this module, so there is no re-entrancy deadlock.
    """
    db = _conn()
    async with _write_tx_lock:
        await db.execute(
            "INSERT INTO play_counts (entity_type, entity_id, count) VALUES (?, ?, 1) "
            "ON CONFLICT(entity_type, entity_id) DO UPDATE SET count = count + 1",
            (entity_type, entity_id),
        )
        await db.commit()


async def decrement_play_count(entity_type: str, entity_id: str) -> None:
    """Decrement a play count, floored at zero (never negative); a no-op when the
    row is absent. The inverse of one ``increment_play_count`` — used by
    ``state.unrecord_play`` to roll back a single play (admin play-data curation).

    Holds ``_write_tx_lock`` for the same reason as ``increment_play_count``:
    an unlocked implicit transaction open across this await is what makes a
    locked ``BEGIN IMMEDIATE`` elsewhere nest and fail."""
    db = _conn()
    async with _write_tx_lock:
        await db.execute(
            "UPDATE play_counts SET count = MAX(count - 1, 0) "
            "WHERE entity_type = ? AND entity_id = ?",
            (entity_type, entity_id),
        )
        await db.commit()


async def set_play_count(entity_type: str, entity_id: str, count: int) -> None:
    """Set an absolute play count (catalog identity re-key migration, plan U7).
    ``increment_play_count`` is the normal path; this exists so the migration can
    copy a counted track's total onto its catalog identity."""
    db = _conn()
    await db.execute(
        "INSERT INTO play_counts (entity_type, entity_id, count) VALUES (?, ?, ?) "
        "ON CONFLICT(entity_type, entity_id) DO UPDATE SET count = excluded.count",
        (entity_type, entity_id, int(count)),
    )
    await db.commit()


async def delete_play_count(entity_type: str, entity_id: str) -> None:
    """Remove a play-count row. Used by the catalog reconcile (migrate.py) to
    drop a stale keyed row once its count has been folded onto the live identity,
    so the leaderboard no longer shows the same song once per retained key."""
    db = _conn()
    await db.execute(
        "DELETE FROM play_counts WHERE entity_type = ? AND entity_id = ?",
        (entity_type, entity_id),
    )
    await db.commit()


async def set_play_track_meta(track_id: str, metadata: dict) -> None:
    """Upsert display metadata for a counted track (most-played plan U1).
    Fresh metadata wins — a re-played track self-corrects stale rows.

    Holds ``_write_tx_lock``. This is the FOURTH concurrent task
    ``state.record_play`` fires per track start (alongside the three
    ``increment_play_count`` calls), and it was missed by fe217df: an unlocked
    implicit transaction open across this await is what let a locked
    ``BEGIN IMMEDIATE`` elsewhere nest, so locking only the play-count writers
    left the per-track-start window covered by the retry alone. Safe to lock:
    every caller is a fire-and-forget task (``state.py``, ``api/guest.py``) or a
    direct await from ``catalog/migrate.migrate_metadata``, which never holds
    this lock — so there is no re-entrancy deadlock.
    """
    db = _conn()
    async with _write_tx_lock:
        await db.execute(
            "INSERT INTO play_track_meta (track_id, metadata_json) VALUES (?, ?) "
            "ON CONFLICT(track_id) DO UPDATE SET metadata_json = excluded.metadata_json",
            (track_id, _json.dumps(metadata)),
        )
        await db.commit()


async def delete_play_track_meta(track_id: str) -> None:
    """Remove a captured-metadata row. Reconcile cleanup for a stale key whose
    play-count row was folded onto the live identity (avoids orphan meta rows)."""
    db = _conn()
    await db.execute("DELETE FROM play_track_meta WHERE track_id = ?", (track_id,))
    await db.commit()


async def get_top_played_tracks(limit: int | None = 100) -> list[dict]:
    """Top played tracks joined with captured metadata, count-descending.

    Rows: {"track_id", "count", "metadata"} where metadata is the parsed
    dict or None when no meta row exists yet (pre-feature counts — the
    endpoint live-backfills those).

    ``limit=None`` returns ALL counted tracks (SQLite ``LIMIT -1``). Popular
    Random uses this so its candidate pool is gated only by the play-count
    threshold, not by the leaderboard's display cap — the two are unrelated."""
    async with _conn().execute(
        "SELECT pc.entity_id AS track_id, pc.count, ptm.metadata_json"
        " FROM play_counts pc"
        " LEFT JOIN play_track_meta ptm ON ptm.track_id = pc.entity_id"
        " WHERE pc.entity_type = 'track' AND pc.count > 0"
        " ORDER BY pc.count DESC, pc.entity_id"
        " LIMIT ?",
        (-1 if limit is None else limit,),
    ) as cur:
        rows = []
        async for row in cur:
            meta = None
            if row["metadata_json"]:
                try:
                    meta = _json.loads(row["metadata_json"])
                except (ValueError, TypeError):
                    meta = None
            rows.append({"track_id": row["track_id"], "count": row["count"], "metadata": meta})
        return rows


async def get_all_play_track_meta() -> dict[str, dict]:
    """Every counted track's captured display metadata, as ``{track_id: dict}``.
    Used by the catalog identity re-key migration (plan U7) to carry Most-Played
    display rows onto the new identities."""
    async with _conn().execute("SELECT track_id, metadata_json FROM play_track_meta") as cur:
        out: dict[str, dict] = {}
        async for row in cur:
            try:
                data = _json.loads(row["metadata_json"]) if row["metadata_json"] else None
            except (ValueError, TypeError):
                data = None
            if isinstance(data, dict):
                out[row["track_id"]] = data
        return out


async def get_play_count(entity_type: str, entity_id: str) -> int:
    async with _conn().execute(
        "SELECT count FROM play_counts WHERE entity_type = ? AND entity_id = ?",
        (entity_type, entity_id),
    ) as cur:
        row = await cur.fetchone()
        return row["count"] if row else 0


async def get_play_counts(entity_type: str, entity_ids: list[str]) -> dict[str, int]:
    """Batch fetch play counts for a list of IDs. Returns {id: count}."""
    if not entity_ids:
        return {}
    placeholders = ",".join("?" * len(entity_ids))
    async with _conn().execute(
        f"SELECT entity_id, count FROM play_counts WHERE entity_type = ? AND entity_id IN ({placeholders})",
        [entity_type, *entity_ids],
    ) as cur:
        return {row["entity_id"]: row["count"] async for row in cur}


async def get_all_play_counts(entity_type: str) -> list[dict]:
    """Return all play counts for a given entity type, ordered by count descending."""
    async with _conn().execute(
        "SELECT entity_id, count FROM play_counts WHERE entity_type = ? ORDER BY count DESC",
        (entity_type,),
    ) as cur:
        return [{"entity_id": row["entity_id"], "count": row["count"]} async for row in cur]


# ── track ratings + tags (2026-06-26 track-ratings-and-tags plan U1) ─────────
# Admin-authored, Jukeplox-LOCAL per-track metadata keyed by compound track_id.
# Plex's native rating is never read or written (plan R3). Caps live here as the
# single normalization chokepoint so every writer (endpoint, future importer)
# enforces them identically.

TAG_MAX_LEN = 40          # characters per tag (plan U1 decision)
TAGS_MAX_PER_TRACK = 12   # tags per track (plan U1 decision)


async def get_rating(track_id: str) -> int | None:
    """A track's 0-5 rating, or None when unrated."""
    async with _conn().execute(
        "SELECT stars FROM track_ratings WHERE track_id = ?", (track_id,)
    ) as cur:
        row = await cur.fetchone()
        return row["stars"] if row else None


async def set_rating(track_id: str, stars: int) -> None:
    """Set a track's rating. ``stars <= 0`` clears it (deletes the row) — there
    is no distinct 'rated zero' state (plan U1 decision); 1-5 upserts, clamped
    to 5."""
    db = _conn()
    if stars <= 0:
        await db.execute("DELETE FROM track_ratings WHERE track_id = ?", (track_id,))
    else:
        await db.execute(
            "INSERT INTO track_ratings (track_id, stars) VALUES (?, ?) "
            "ON CONFLICT(track_id) DO UPDATE SET stars = excluded.stars",
            (track_id, min(int(stars), 5)),
        )
    await db.commit()


async def get_ratings(track_ids: list[str]) -> dict[str, int]:
    """Batch fetch ratings for list rendering. Returns {track_id: stars} for
    the rated subset; unrated ids are simply absent."""
    if not track_ids:
        return {}
    placeholders = ",".join("?" * len(track_ids))
    async with _conn().execute(
        f"SELECT track_id, stars FROM track_ratings WHERE track_id IN ({placeholders})",
        track_ids,
    ) as cur:
        return {row["track_id"]: row["stars"] async for row in cur}


def normalize_tags(tags: list[str]) -> list[str]:
    """Trim, drop empties, case-insensitive dedupe (first spelling wins), and
    cap per-tag length + per-track count. The single source of truth for tag
    normalization (plan R6/U1)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        if not isinstance(raw, str):
            continue
        t = raw.strip()[:TAG_MAX_LEN].strip()
        if not t:
            continue
        key = t.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= TAGS_MAX_PER_TRACK:
            break
    return out


async def get_tags(track_id: str) -> list[str]:
    """A track's tags in stored order, or [] when none."""
    async with _conn().execute(
        "SELECT tags_json FROM track_tags WHERE track_id = ?", (track_id,)
    ) as cur:
        row = await cur.fetchone()
    if not row or not row["tags_json"]:
        return []
    try:
        data = _json.loads(row["tags_json"])
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


async def set_tags(track_id: str, tags: list[str]) -> list[str]:
    """Replace a track's tags with the normalized set. An empty result deletes
    the row. Returns the stored (normalized) list so callers can echo the
    truth rather than the raw request."""
    norm = normalize_tags(tags)
    db = _conn()
    if not norm:
        await db.execute("DELETE FROM track_tags WHERE track_id = ?", (track_id,))
    else:
        await db.execute(
            "INSERT INTO track_tags (track_id, tags_json) VALUES (?, ?) "
            "ON CONFLICT(track_id) DO UPDATE SET tags_json = excluded.tags_json",
            (track_id, _json.dumps(norm)),
        )
    await db.commit()
    return norm


async def get_tags_bulk(track_ids: list[str]) -> dict[str, list[str]]:
    """Batch fetch tags for list rendering. Returns {track_id: [tags]} for the
    tagged subset; untagged ids are absent."""
    if not track_ids:
        return {}
    placeholders = ",".join("?" * len(track_ids))
    async with _conn().execute(
        f"SELECT track_id, tags_json FROM track_tags WHERE track_id IN ({placeholders})",
        track_ids,
    ) as cur:
        out: dict[str, list[str]] = {}
        async for row in cur:
            try:
                data = _json.loads(row["tags_json"]) if row["tags_json"] else []
                out[row["track_id"]] = data if isinstance(data, list) else []
            except (ValueError, TypeError):
                out[row["track_id"]] = []
        return out


async def get_all_ratings() -> dict[str, int]:
    """Every track rating as a {track_id: stars} map (mirrors
    get_all_play_counts). Powers the shared module's global rating map for
    rendering pips + the 'rated' sort."""
    async with _conn().execute("SELECT track_id, stars FROM track_ratings") as cur:
        return {row["track_id"]: row["stars"] async for row in cur}


async def get_all_tags() -> dict[str, list[str]]:
    """Every track's tags as a {track_id: [tags]} map. Untagged tracks absent."""
    async with _conn().execute("SELECT track_id, tags_json FROM track_tags") as cur:
        out: dict[str, list[str]] = {}
        async for row in cur:
            try:
                data = _json.loads(row["tags_json"]) if row["tags_json"] else []
                out[row["track_id"]] = data if isinstance(data, list) else []
            except (ValueError, TypeError):
                out[row["track_id"]] = []
        return out


# Searchable + clickable tags: the pure tag matching / dedup-count helpers moved
# to app/tag_utils.py (persistence stays here; search-layer matching lives there).


async def get_top_rated_tracks(limit: int | None = 100) -> list[dict]:
    """Top-rated tracks for the Highest Rated leaderboard (plan U1/R11).

    Ordered rating DESC, then local play count DESC, then track_id (a stable,
    deterministic tie-break mirroring get_top_played_tracks). **Rated tracks
    only** — unrated never appear. Rows: {track_id, stars, play_count,
    metadata} where metadata is the parsed play_track_meta dict or None when no
    capture exists yet (the endpoint live-backfills those, as /api/most-played
    does). ``limit=None`` returns every rated track (SQLite ``LIMIT -1``)."""
    async with _conn().execute(
        "SELECT tr.track_id AS track_id, tr.stars AS stars,"
        " COALESCE(pc.count, 0) AS play_count, ptm.metadata_json"
        " FROM track_ratings tr"
        " LEFT JOIN play_counts pc"
        "   ON pc.entity_type = 'track' AND pc.entity_id = tr.track_id"
        " LEFT JOIN play_track_meta ptm ON ptm.track_id = tr.track_id"
        " ORDER BY tr.stars DESC, play_count DESC, tr.track_id"
        " LIMIT ?",
        (-1 if limit is None else limit,),
    ) as cur:
        rows = []
        async for row in cur:
            meta = None
            if row["metadata_json"]:
                try:
                    meta = _json.loads(row["metadata_json"])
                except (ValueError, TypeError):
                    meta = None
            rows.append({
                "track_id": row["track_id"], "stars": row["stars"],
                "play_count": row["play_count"], "metadata": meta,
            })
        return rows


# ── guest visibility + Browse facet toggles (2026-06-26 ratings-and-tags U4) ──
# Visibility flags default OFF — guests see ratings/tags only when the admin
# opts in (stored "1" = on). Facet flags default ON — every toggleable Browse
# tab shows until the admin hides it (only an explicit "0" hides one).

# The toggleable default-on Browse facets. The id is the canonical key the
# shared module's tab gating uses; Search/Artists/Albums/Now are NOT
# toggleable. Radio is the opt-in exception, handled below.
BROWSE_FACETS = ("genre", "years", "mostplayed", "recentlyadded", "highestrated",
                 "playlist")


async def get_ratings_visible_to_guests() -> bool:
    return (await get_setting("ratings_visible_to_guests")) == "1"


async def get_tags_visible_to_guests() -> bool:
    return (await get_setting("tags_visible_to_guests")) == "1"


async def get_guest_radio_control() -> bool:
    """Whether guests may START/SWITCH radio stations (radio plan U7/U8, R9).

    Stored as "1"/"0" via the settings KV; DEFAULT OFF (guests are read-only-
    visible with an always-allowed stop — start/switch is admin-gated). U7's
    guest ``/api/radio/play`` and ``/api/radio/switch`` routes enforce this
    server-side (403 when off); ``/api/appearance`` exposes it so the shared UI
    can dim the control cosmetically. U8 adds the Setup checkbox that writes it."""
    return (await get_setting("guest_radio_control")) == "1"


async def get_guest_bulk_add() -> bool:
    """Whether guests may queue every available row of an imported playlist
    at once (the "Add N/M tracks" button on the Playlist browse tab). Stored "1"/"0";
    DEFAULT OFF. The guest batch queue route enforces it server-side (403 when
    off); ``/api/appearance`` and the appearance broadcast expose it so the
    shared browse module shows or hides the button live; the Setup checkbox
    writes it. The admin page is never gated."""
    return (await get_setting("guest_bulk_add")) == "1"


# ── Radio Browser last-known-good mirror list (radio U1 / R13) ───────────────
# The Radio Browser directory is discovered live off the `all.api.radio-browser.info`
# A-pool; we persist the last successfully-discovered host list as a JSON array so
# that when live discovery hard-fails (DNS down, every pooled host unreachable) the
# radio client can still fall back to a known set of mirrors instead of surfacing an
# immediate "directory unavailable". Anonymous service — the value carries no
# credentials or PII, only public mirror hostnames.

_RADIO_MIRRORS_KEY = "radio_last_known_mirrors"


async def get_radio_last_known_mirrors() -> list[str]:
    """Return the persisted last-known-good Radio Browser mirror hostnames.

    Empty list if never persisted or the stored value is malformed (treated as
    "no last-known-good" — the client then raises directory-unavailable)."""
    raw = await get_setting(_RADIO_MIRRORS_KEY)
    if not raw:
        return []
    try:
        value = _json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(value, list):
        return []
    return [str(h) for h in value if isinstance(h, str) and h.strip()]


async def set_radio_last_known_mirrors(hosts: list[str]) -> None:
    """Persist the discovered Radio Browser mirror hostnames as last-known-good.

    A no-op for an empty list so a transient discovery hiccup can never blow away
    a good persisted set (never cache a transient failure as a definitive miss)."""
    cleaned = [str(h) for h in (hosts or []) if isinstance(h, str) and h.strip()]
    if not cleaned:
        return
    await set_setting(_RADIO_MIRRORS_KEY, _json.dumps(cleaned))


async def get_browse_facets() -> dict[str, bool]:
    """Per-tab guest visibility. {tab_id: visible}.

    The Browse facets in BROWSE_FACETS default True (visible until the admin
    hides one with an explicit "0"). ``radio`` is the exception — it defaults OFF (opt-in, mirroring
    guest_radio_control), so the Radio tab is hidden from guests until the admin
    turns it on with an explicit "1"."""
    facets = {
        f: (await get_setting(f"facet_{f}")) != "0"
        for f in BROWSE_FACETS
    }
    facets["radio"] = (await get_setting("facet_radio")) == "1"
    return facets


# ── genre cache ───────────────────────────────────────────────────────────────

async def get_prepared_browse(facet: str, path: str) -> dict | None:
    """The stored answer for one facet on one serving path, or None.

    Returns the compressed bytes and the signature they were built under. The
    caller compares that signature against one composed from current inputs and
    falls back to live derivation on any mismatch -- never trusting this row
    just because it exists.
    """
    async with _conn().execute(
        "SELECT facet, path, signature, body_gzip, raw_len, built_at"
        " FROM prepared_browse WHERE facet = ? AND path = ?",
        (facet, path),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return {"facet": row["facet"], "path": row["path"],
            "signature": row["signature"], "body_gzip": row["body_gzip"],
            "raw_len": row["raw_len"], "built_at": row["built_at"]}


async def set_prepared_browse(facet: str, path: str, signature: str,
                              body_gzip: bytes, raw_len: int) -> None:
    """Install one facet's prepared answer.

    A single-row upsert rather than delete-then-insert, which is what makes the
    carry-forward guarantee structural: there is no window in which the prior
    bytes are gone. A failed or partial build therefore leaves the previous
    answer in place and serving, which matters because the alternative --
    installing an empty answer -- is how a derived table in this repo once
    silently emptied itself (#61, and the crawl that took 104,064 tracks to
    zero while reporting success).

    Per-facet by construction: writing artists cannot disturb a good albums
    row. A guard keyed on "the rebuild ran" rather than on each facet is the
    recorded mistake.
    """
    # Local import, matching this module's convention (see the `import json`
    # calls further down) rather than adding a module-level one.
    from datetime import datetime, timezone

    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "set_prepared_browse")
        try:
            await db.execute(
                "INSERT INTO prepared_browse"
                " (facet, path, signature, body_gzip, raw_len, built_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(facet, path) DO UPDATE SET"
                "   signature = excluded.signature,"
                "   body_gzip = excluded.body_gzip,"
                "   raw_len   = excluded.raw_len,"
                "   built_at  = excluded.built_at",
                (facet, path, signature, body_gzip, raw_len,
                 datetime.now(timezone.utc).isoformat()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def clear_prepared_browse() -> int:
    """Drop every stored answer; returns how many rows went.

    For the operator-forced rebuild and for tests. Dropping rather than
    rewriting is safe because a missing row means live derivation, which is
    correct and merely slow.
    """
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "clear_prepared_browse")
        try:
            async with db.execute("SELECT COUNT(*) FROM prepared_browse") as cur:
                n = (await cur.fetchone())[0]
            await db.execute("DELETE FROM prepared_browse")
            await db.commit()
            return n
        except Exception:
            await db.rollback()
            raise


async def get_genre_cache() -> list[dict]:
    """Return cached genre list ordered by count descending. Empty list if unpopulated."""
    async with _conn().execute("SELECT name, count FROM genre_cache ORDER BY count DESC") as cur:
        return [{"name": row["name"], "count": row["count"]} async for row in cur]


async def set_genre_cache(genres: list[dict]) -> None:
    """Atomically replace the genre cache with a new merged list."""
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "set_genre_cache")
        try:
            await db.execute("DELETE FROM genre_cache")
            if genres:
                await db.executemany(
                    "INSERT INTO genre_cache (name, count) VALUES (?, ?)",
                    [(g["name"], g["count"]) for g in genres],
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


# ── pattern rules + artist exclusions (2026-06-10 pattern-rules plan U1) ─────

import json as _json


async def get_pattern_rules() -> list[list[str]]:
    """Admin-defined equivalence rules (lists of strings), as saved —
    including inert ones.

    Never-saved installs get a copy of DEFAULT_PATTERN_RULES (2026-06-10
    follow-up): the defaults are editable data, pre-populating the Setup
    editor. A SAVED empty list stays empty — deleting every rule is a
    choice, not a reset to defaults."""
    raw = await get_setting("pattern_rules")
    if raw is None:
        from app.normalize import DEFAULT_PATTERN_RULES
        return [list(r) for r in DEFAULT_PATTERN_RULES]
    try:
        data = _json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


async def set_pattern_rules(rules: list[list[str]]) -> None:
    await set_setting("pattern_rules", _json.dumps(rules))


async def get_artist_exclusions() -> list[str]:
    """Raw artist names excluded from the Browse roster. Empty when unset."""
    raw = await get_setting("artist_exclusions")
    if not raw:
        return []
    try:
        data = _json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


async def set_artist_exclusions(names: list[str]) -> None:
    await set_setting("artist_exclusions", _json.dumps(names))


async def get_source_priority() -> list[str]:
    """Admin-defined global source priority order — source_ids, highest priority
    first (multi-source plan U9/R12). Empty when unset, in which case scan/
    registry order applies. Used to order a track's holds snapshot at enqueue."""
    raw = await get_setting("source_priority")
    if not raw:
        return []
    try:
        data = _json.loads(raw)
        return [str(x) for x in data] if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


async def set_source_priority(source_ids: list[str]) -> None:
    await set_setting("source_priority", _json.dumps([str(s) for s in source_ids]))


async def get_disabled_sources() -> list[str]:
    """Admin-vetoed sources — source_ids whose whole-source switch is OFF
    (Libraries-panel redesign U1). A source_id present here means every one of its
    libraries is excluded from guest-visible content, regardless of the per-library
    enabled_libraries rows (which are left intact so the selection is remembered
    across an off->on toggle). Empty (the default) = all sources on."""
    return _parse_disabled_sources(await get_setting("disabled_sources"))


def _parse_disabled_sources(raw: str | None) -> list[str]:
    """The stored ``disabled_sources`` JSON as a list of source ids; anything
    unset, malformed or not a list reads as the empty veto."""
    if not raw:
        return []
    try:
        data = _json.loads(raw)
        return [str(x) for x in data] if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


async def set_disabled_sources(source_ids: list[str]) -> None:
    await set_setting("disabled_sources", _json.dumps([str(s) for s in source_ids]))


async def get_random_length_bounds() -> tuple[int | None, int | None]:
    """Min/max length band (in milliseconds) for random track selection —
    Surprise Me + Shuffle (2026-06-20 plan U1).

    Each bound is stored as integer seconds under ``random_min_seconds`` /
    ``random_max_seconds``. A missing, unparseable, or ``<= 0`` value means "no
    bound" and returns ``None`` for that end. Both ``None`` (the default)
    reproduces the pre-feature behavior, so the filter is fully opt-in.
    """
    def _ms(raw: str | None) -> int | None:
        try:
            secs = int(raw) if raw is not None else 0
        except (ValueError, TypeError):
            return None
        return secs * 1000 if secs > 0 else None

    return (
        _ms(await get_setting("random_min_seconds")),
        _ms(await get_setting("random_max_seconds")),
    )


async def get_popular_random_threshold() -> int:
    """Minimum local play count for a track to count as "popular" in the
    Popular Random queue-end mode (2026-06-21 plan U2).

    Stored as an integer string under ``popular_random_threshold``; default 2,
    inclusive (a track with exactly 2 local plays qualifies). A missing or
    unparseable value falls back to 2; a value below 1 clamps to 1."""
    raw = await get_setting("popular_random_threshold")
    try:
        n = int(raw) if raw is not None else 2
    except (ValueError, TypeError):
        return 2
    return n if n >= 1 else 1


async def get_most_played_display_limit() -> int:
    """How many tracks the Most Played leaderboard shows (admin Setup).

    Stored as an integer string under ``most_played_display_limit``; default
    100. A missing or unparseable value falls back to 100; a value below 1
    clamps to 1. Display-only — it does NOT bound the Popular Random pool."""
    raw = await get_setting("most_played_display_limit")
    try:
        n = int(raw) if raw is not None else 100
    except (ValueError, TypeError):
        return 100
    return n if n >= 1 else 1


async def get_resume_window_minutes() -> int:
    """Auto-resume window for output-outage recovery (2026-07-11 supervisor
    plan U3, R8): how long after an outage entered the supervisor may still
    auto-resume playback on re-attach. Per-outage-entry; checked at the
    moment audio would start, never via an expiry timer.

    Stored as an integer string under ``resume_window_minutes``; default 60.
    A missing or unparseable value falls back to 60; a value below 1 clamps
    to 1 (the admin Settings surface — plan U5 — rejects 0/negative at the
    endpoint). Read at decision time so an admin edit applies immediately."""
    raw = await get_setting("resume_window_minutes")
    try:
        n = int(raw) if raw is not None else 60
    except (ValueError, TypeError):
        return 60
    return n if n >= 1 else 1


async def get_gapless_enabled() -> bool:
    """Gapless playback master toggle (2026-07-11 supervisor plan U5, R10).

    Stored as ``"1"``/``"0"`` under ``gapless_enabled``; default OFF — only an
    explicit ``"1"`` enables. Read once at startup into app.state's live module
    flag (``state.gapless_enabled()``) and on the settings GET for hydration;
    playback paths consult the live flag, never this accessor."""
    return (await get_setting("gapless_enabled")) == "1"


# ── server-fed backend (Snapcast/Sendspin) opt-in state (2026-08-11 plan U2) ──
# Zone + pairing state lives in the existing settings KV table (the gapless /
# zone_vol / gapless_verdict precedent) — NO _migrate_columns ALTER is needed
# because nothing here adds a column to an existing table; a dedicated table
# would be over-engineering for a handful of namespaced keys.


async def get_backend_enabled(backend_type: str) -> bool:
    """Whether a dormant-by-default server-fed backend (``snapcast``/``sendspin``)
    is enabled. Stored as ``"1"``/``"0"`` under ``{backend_type}_enabled``;
    default OFF — read once at boot into app.state's live mirror and on the
    settings GET. Persisted SEPARATELY from ``output_backend_type`` (enabled ≠
    selected), so a backend can be enabled-and-running without being the active
    output, and a persisted selection can be restored only if still enabled."""
    return (await get_setting(f"{backend_type}_enabled")) == "1"


async def set_backend_enabled(backend_type: str, value: bool) -> None:
    """Persist the enabled flag for a server-fed backend ("1"/"0")."""
    await set_setting(f"{backend_type}_enabled", "1" if value else "0")


async def get_sealed_setting(key: str) -> str | None:
    """Read a settings-KV value stored sealed (Fernet), opened via the credential
    chokepoint. Legacy plaintext passes through; a lost/rotated key degrades to
    ``""`` (never raises). The Sendspin pairing PSK uses this (U8)."""
    from app.sources import secrets
    return secrets.open_secret(await get_setting(key))


async def set_sealed_setting(key: str, plaintext: str | None) -> None:
    """Seal a credential (Fernet, ``enc:fernet:`` prefix) BEFORE it touches the
    settings table — MANDATORY for the Sendspin PSK (never plaintext at rest,
    R24 posture). An empty/None value clears the row."""
    from app.sources import secrets
    await set_setting(key, secrets.seal(plaintext) or "")


YOUTUBE_KEY_SETTING = "youtube_api_key"


async def get_youtube_api_key() -> str | None:
    """The host's YouTube Data API key, opened from its sealed setting. An
    absent, cleared or unopenable value reads as ``None`` (links then behave
    as if no key was ever entered)."""
    return (await get_sealed_setting(YOUTUBE_KEY_SETTING)) or None


async def set_youtube_api_key(key: str | None) -> None:
    """Seal and store the key; ``None`` or ``""`` clears it."""
    await set_sealed_setting(YOUTUBE_KEY_SETTING, key)


async def youtube_key_set() -> bool:
    """Whether a usable key is stored. Opens the seal, so a key that can no
    longer be decrypted reports False."""
    return bool(await get_youtube_api_key())


async def get_zone_volume(backend_type: str, group_id: str) -> float | None:
    """Persisted per-group zone volume (0..1) under
    ``zone_vol:{backend}:{group_id}``, or None when unset (a corrupted value also
    reads as None → the caller falls back to the live tree)."""
    raw = await get_setting(f"zone_vol:{backend_type}:{group_id}")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


async def set_zone_volume(backend_type: str, group_id: str, level: float) -> None:
    await set_setting(
        f"zone_vol:{backend_type}:{group_id}",
        f"{max(0.0, min(1.0, level)):.4f}")


# Valid stored values for the per-device gapless behavioral verdict (2026-07-11
# supervisor plan U8). Absence of a row IS the third state ("unverified") —
# only DECIDED verdicts are stored, so clearing a row re-opens behavioral
# verification for that device.
_GAPLESS_VERDICTS = ("supported", "unsupported")


async def get_gapless_verdict(backend: str, device_id: str) -> str | None:
    """Per-device gapless behavioral verdict (2026-07-11 supervisor plan U8):
    lazily established by the backend at the first armed boundary (DLNA
    SetNext is verify-then-trust — advertised capability ≠ conformance) and
    cached under ``gapless_verdict:{backend}:{device_id}``. Returns
    ``"supported"`` / ``"unsupported"``, or ``None`` when the device is
    unverified; an unrecognized stored value also reads as ``None`` so a
    corrupted row degrades to re-verification, never to a wrong capability."""
    raw = await get_setting(f"gapless_verdict:{backend}:{device_id}")
    return raw if raw in _GAPLESS_VERDICTS else None


async def set_gapless_verdict(backend: str, device_id: str,
                              verdict: str) -> None:
    """Persist a DECIDED per-device gapless verdict (see
    :func:`get_gapless_verdict`). "unverified" is represented by the ABSENCE
    of the row and is not storable — re-verification is opened by deleting
    the setting, never by writing a third value."""
    if verdict not in _GAPLESS_VERDICTS:
        raise ValueError(f"invalid gapless verdict: {verdict!r}")
    await set_setting(f"gapless_verdict:{backend}:{device_id}", verdict)


async def get_gapless_verdicts(backend: str) -> dict[str, str]:
    """Every cached gapless verdict for *backend*, keyed by device_id — the
    devices-snapshot builder's bulk load (one roundtrip for the whole picker,
    the same posture as the probe cache's ``fetch_all``). Unrecognized values
    are dropped (those devices read unverified)."""
    rows = await get_settings_with_prefix(f"gapless_verdict:{backend}:")
    return {k: v for k, v in rows.items() if v in _GAPLESS_VERDICTS}


# Closing Time mode (2026-06-24 plan): defaults live here so the getter, the
# settings echo, and the EOS detector all resolve the same Semisonic defaults.
CLOSING_TIME_DEFAULT_TITLE = "Closing Time"
CLOSING_TIME_DEFAULT_ARTIST = "Semisonic"
CLOSING_TIME_DEFAULT_MESSAGE = "You don't have to go home, but you can't stay here."


async def get_closing_time_config() -> tuple[bool, str, str, str]:
    """Closing Time mode config (admin Setup, 2026-06-24 plan U1).

    When enabled, the queue freezes after the trigger song (matched on title +
    artist) plays to its natural end, and the message is broadcast to every
    screen until the admin resumes. ``closing_time_enabled`` is stored as
    ``"1"``/``"0"`` (default off); title/artist/message are free strings with
    the Semisonic defaults. Read at decision time so edits take effect
    immediately. Returns ``(enabled, title, artist, message)``. Defaults are
    applied Python-side (single-arg ``get_setting``) to match the other getters;
    a stored empty string is kept as-is (the admin deliberately cleared it)."""
    enabled = (await get_setting("closing_time_enabled")) == "1"
    title = await get_setting("closing_time_title")
    artist = await get_setting("closing_time_artist")
    message = await get_setting("closing_time_message")
    return (
        enabled,
        title if title is not None else CLOSING_TIME_DEFAULT_TITLE,
        artist if artist is not None else CLOSING_TIME_DEFAULT_ARTIST,
        message if message is not None else CLOSING_TIME_DEFAULT_MESSAGE,
    )


async def get_queue_end_length_limit() -> bool:
    """Whether the random length band constrains the queue-end random modes
    (Popular Random + Full Random) — 2026-06-21 plan U2.

    Stored as ``"1"`` / ``"0"`` under ``queue_end_length_limit``; default False
    (off), so queue-end auto-fill is unconstrained by length until the admin
    opts in. Distinct from Surprise Me, whose band applies whenever set."""
    return (await get_setting("queue_end_length_limit")) == "1"


async def get_rail_alpha_mode() -> str:
    """Alphabet-rail construction mode (2026-06-22 plan 004, international rail).

    ``"english"`` (default) keeps the shipped fixed A–Z + per-script trailing
    rail; ``"international"`` rebuilds the rail from the library's actual first
    characters with per-rail thresholds. Stored under ``rail_alpha_mode``;
    unknown/unset → ``"english"`` (the shipped behavior)."""
    raw = await get_setting("rail_alpha_mode")
    return raw if raw in ("english", "international") else "english"


async def _rail_threshold(key: str) -> int:
    """Shared coercion for the International rail thresholds: integer string,
    default 2, unparseable → 2, below 1 clamps to 1 (mirrors the popular-random
    threshold getter)."""
    raw = await get_setting(key)
    try:
        n = int(raw) if raw is not None else 2
    except (ValueError, TypeError):
        return 2
    return n if n >= 1 else 1


async def get_rail_artist_threshold() -> int:
    """Minimum artists sharing a first character for that character to earn its
    own bucket in the International artists rail (2026-06-22 plan 004). Default 2."""
    return await _rail_threshold("rail_artist_threshold")


async def get_rail_album_threshold() -> int:
    """Album-rail counterpart of :func:`get_rail_artist_threshold` (plan 004)."""
    return await _rail_threshold("rail_album_threshold")


# ── credit cache (per-track credited acts; 2026-06-10 plan U2) ───────────────

async def get_credit_acts(va_only: bool = False) -> list[dict]:
    """Distinct credited acts with their appears-on release counts.

    Ordered by name for stable browse merges. Empty list if unpopulated.

    va_only (2026-06-10 browse-VA-gate refinement, R1): restrict to acts
    with at least one appearance on a Various Artists release. The Browse
    roster uses this so collaboration variations credited only on an
    artist's own releases ("!!! & Angelica Garcia" on a "!!!" album) don't
    clutter the artist list; Search keeps the unfiltered set so guest
    appearances stay findable.
    """
    having = (
        " HAVING SUM(LOWER(album_artist) = 'various artists') > 0" if va_only else ""
    )
    async with _conn().execute(
        "SELECT name, name_lower, COUNT(*) AS release_count"
        " FROM credit_cache GROUP BY name_lower" + having +
        " ORDER BY name COLLATE NOCASE"
    ) as cur:
        return [
            {"name": row["name"], "name_lower": row["name_lower"],
             "release_count": row["release_count"]}
            async for row in cur
        ]


async def get_credit_appearances(name_lower: str) -> list[dict]:
    """Releases a credited act appears on (parameterized lookup)."""
    async with _conn().execute(
        "SELECT album_id, album_title, album_artist, album_thumb, album_year, server_name"
        " FROM credit_cache WHERE name_lower = ? ORDER BY album_year, album_title",
        (name_lower,),
    ) as cur:
        return [dict(row) async for row in cur]


async def set_credit_cache(rows: list[dict]) -> None:
    """Atomically replace the credit cache (genre_cache replace pattern)."""
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "set_credit_cache")
        try:
            await db.execute("DELETE FROM credit_cache")
            if rows:
                await db.executemany(
                    "INSERT OR IGNORE INTO credit_cache"
                    " (name, name_lower, album_id, album_title, album_artist,"
                    "  album_thumb, album_year, server_name)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (r["name"], r["name_lower"], r["album_id"], r["album_title"],
                         r["album_artist"], r.get("album_thumb"), r.get("album_year"),
                         r.get("server_name"))
                        for r in rows
                    ],
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


# ── browse index (cross-server artist+album roster; 2026-06-21 plan U1) ──────

_BROWSE_ARTIST_COLS = (
    "artist_id, title, base_key, thumb, release_count, server_name, section_key"
)
_BROWSE_ALBUM_COLS = (
    "album_id, title, title_base, artist, artist_base_key, year, thumb,"
    " subtype, added_at, track_count, server_name, section_key"
)


async def get_browse_artists() -> list[dict]:
    """Full artist roster from the browse index. Empty list if unpopulated.

    Rows carry the raw title (for the request-time dedup/credit/exclusion
    pipeline) plus the rule-independent base_key and per-row server_name."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ARTIST_COLS} FROM browse_artist_index"
    ) as cur:
        return [dict(row) async for row in cur]


async def get_browse_artist_by_id(artist_id: str) -> dict | None:
    """One artist row by compound id, or None. O(1) drill-in entry point."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ARTIST_COLS} FROM browse_artist_index WHERE artist_id = ?",
        (artist_id,),
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_browse_albums() -> list[dict]:
    """Full album roster from the browse index. Empty list if unpopulated."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ALBUM_COLS} FROM browse_album_index"
    ) as cur:
        return [dict(row) async for row in cur]


async def get_browse_albums_for_artist(artist_base_key: str) -> list[dict]:
    """Every album (across all servers) whose release artist base-normalizes to
    artist_base_key. Indexed — proportional to the artist's releases, not the
    library. The cross-server grouping/rule layer runs on top at request time."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ALBUM_COLS} FROM browse_album_index"
        " WHERE artist_base_key = ?",
        (artist_base_key,),
    ) as cur:
        return [dict(row) async for row in cur]


async def get_browse_album_by_id(album_id: str) -> dict | None:
    """One album row by compound id, or None. Drill-in entry point for the
    album→tracks identity resolution."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ALBUM_COLS} FROM browse_album_index WHERE album_id = ?",
        (album_id,),
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_browse_album_meta(album_ids: list[str]) -> dict[str, dict]:
    """Track count, year and release type for each known album id, in one query
    per 500 ids (SQLite's bound-parameter cap). Search ranking uses these to put
    the fuller, earlier, original album copy of a song first, and search's Albums
    section reads the release type from here. Unknown ids are absent."""
    ids = list(dict.fromkeys(i for i in album_ids if i))
    out: dict[str, dict] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" * len(chunk))
        async with _conn().execute(
            "SELECT album_id, track_count, year, subtype FROM browse_album_index"
            f" WHERE album_id IN ({placeholders})",
            chunk,
        ) as cur:
            async for row in cur:
                out[row["album_id"]] = {"track_count": row["track_count"],
                                        "year": row["year"], "subtype": row["subtype"]}
    return out


async def get_browse_albums_by_identity(
    title_base: str, artist_base_key: str
) -> list[dict]:
    """Every per-server copy of one release identity (same base title + base
    artist). Used to resolve a release to its rating-keys across servers so
    album→tracks fetches /children by exact id without re-scanning libraries."""
    async with _conn().execute(
        f"SELECT {_BROWSE_ALBUM_COLS} FROM browse_album_index"
        " WHERE title_base = ? AND artist_base_key = ?",
        (title_base, artist_base_key),
    ) as cur:
        return [dict(row) async for row in cur]


async def set_browse_index(artists: list[dict], albums: list[dict]) -> None:
    """Atomically replace BOTH browse-index tables in one transaction
    (credit_cache replace pattern). INSERT OR IGNORE guards against a duplicate
    compound id within a single crawl batch.

    **Album track counts carry forward (#61).** The counts are DERIVED — Plex's
    newer music agent omits leafCount, so they come from a whole-section track
    crawl whose result lives only in the client's in-memory cache. A refresh
    whose crawl failed therefore used to do more than fail to add counts: the
    DELETE below wiped the previously-good ones, so a single timeout undid every
    successful crawl and a container restart guaranteed a cold start. The system
    could never accumulate a good state.

    So an album arriving with no count inherits the count already stored for that
    same album id. A freshly-derived count always wins, which is the re-point
    path that keeps this from entrenching stale values (see
    docs/solutions/architecture-patterns/durable-derived-mappings-must-self-correct.md
    — reuse-only writes can only preserve old mistakes).

    Carry-forward supplies a COLUMN VALUE for rows the new crawl already
    returned. It never contributes a row, so an album a source no longer reports
    disappears from browse regardless of any stored count.
    """
    db = _conn()
    async with _write_tx_lock:
        await _begin_immediate(db, "set_browse_index")
        try:
            prior_counts: dict[str, int] = {}
            if albums and any(a.get("track_count") is None for a in albums):
                # Read inside the transaction, before the DELETE, so the
                # guarantee is atomic with the replace rather than racing it.
                async with db.execute(
                    "SELECT album_id, track_count FROM browse_album_index"
                    " WHERE track_count IS NOT NULL"
                ) as cur:
                    prior_counts = {r[0]: r[1] async for r in cur}
            await db.execute("DELETE FROM browse_artist_index")
            await db.execute("DELETE FROM browse_album_index")
            if artists:
                await db.executemany(
                    "INSERT OR IGNORE INTO browse_artist_index"
                    f" ({_BROWSE_ARTIST_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (a["artist_id"], a["title"], a["base_key"], a.get("thumb"),
                         a.get("release_count"), a.get("server_name"), a.get("section_key"))
                        for a in artists
                    ],
                )
            if albums:
                await db.executemany(
                    "INSERT OR IGNORE INTO browse_album_index"
                    f" ({_BROWSE_ALBUM_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (a["album_id"], a["title"], a["title_base"], a["artist"],
                         a["artist_base_key"], a.get("year"), a.get("thumb"),
                         a.get("subtype"), a.get("added_at"),
                         (a.get("track_count") if a.get("track_count") is not None
                          else prior_counts.get(a["album_id"])),
                         a.get("server_name"), a.get("section_key"))
                        for a in albums
                    ],
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

# ── Guest experience reports (client-experience rig U10) ─────────────────────
#
# Nothing here is joinable. No identifier is stored, time is minute-resolution,
# and the payload is kept verbatim so the operator-facing view shows exactly
# what was collected rather than a summary of it.

CLIENT_REPORT_ROW_CAP = 5000


async def add_client_reports(records: list[dict]) -> int:
    """Store a batch and prune to the row cap. Returns the number stored.

    Pruning happens on write rather than on a timer: a timer is a thing that can
    silently stop, and the cap exists so an unattended installation cannot
    accumulate guest data indefinitely.
    """
    if not records:
        return 0
    # Local import: this module has no top-level json (the one other use is
    # also function-local), and a NameError here would only surface the first
    # time a guest actually reported something.
    import json
    db = _conn()
    def _payload(r: dict) -> str:
        # Cap the stored size, but never by slicing the serialised form:
        # truncated JSON is unparseable, so the operator-facing view would show
        # "unparseable" instead of the record, which is worse than storing less.
        # Drop the long values and say so, keeping the record readable.
        blob = json.dumps(r, separators=(",", ":"))
        if len(blob) <= 4000:
            return blob
        trimmed = {k: v for k, v in r.items()
                   if not isinstance(v, str) or len(v) <= 200}
        trimmed["_truncated"] = True
        blob = json.dumps(trimmed, separators=(",", ":"))
        return blob if len(blob) <= 4000 else json.dumps(
            {"kind": str(r.get("kind") or "unknown")[:32], "_truncated": True})

    rows = [
        (str(r.get("minute") or "")[:16],
         str(r.get("kind") or "unknown")[:32],
         str(r.get("engine") or "")[:32],
         _payload(r))
        for r in records
    ]
    await db.executemany(
        "INSERT INTO client_reports (minute, kind, engine, payload_json) "
        "VALUES (?, ?, ?, ?)", rows)
    await db.execute(
        "DELETE FROM client_reports WHERE id <= ("
        "  SELECT MAX(id) - ? FROM client_reports)", (CLIENT_REPORT_ROW_CAP,))
    await db.commit()
    return len(rows)


async def get_client_reports(limit: int = 200) -> list[dict]:
    """Most recent first. Feeds the operator's raw-data view."""
    db = _conn()
    import json
    cur = await db.execute(
        "SELECT id, minute, kind, engine, payload_json FROM client_reports "
        "ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 1000)),))
    out = []
    for row in await cur.fetchall():
        try:
            payload = json.loads(row[4])
        except Exception:
            payload = {"unparseable": True}
        out.append({"id": row[0], "minute": row[1], "kind": row[2],
                    "engine": row[3], "payload": payload})
    return out


async def count_client_reports() -> int:
    db = _conn()
    cur = await db.execute("SELECT COUNT(*) FROM client_reports")
    row = await cur.fetchone()
    return int(row[0]) if row else 0


async def clear_client_reports() -> int:
    """Delete everything. The operator must be able to take it all back."""
    n = await count_client_reports()
    db = _conn()
    await db.execute("DELETE FROM client_reports")
    await db.commit()
    return n
