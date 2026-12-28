"""Catalog persistence layer (2026-06-27 multi-source plan U5).

Track-grained accessors over the ``catalog_*`` tables defined in
``app/database.py``'s ``_SCHEMA``. The schema lives there (with every other
table, so ``init_db`` builds it); the accessors live here to keep the growing
catalog API out of the already-large ``database`` module.

Two write surfaces with deliberately different lifecycles:

- ``replace_catalog`` atomic-replaces the CONTENT tables (artist/album/track)
  and the holds list in one transaction, mirroring ``set_browse_index`` — a
  scan fully swaps the visible catalog and a failed scan rolls back (the caller
  in U6 only replaces on a good crawl, so a provider failure never empties it).
- ``register_alias`` / ``find_identity`` touch the DURABLE alias table, which a
  scan never wipes. That durability is what makes identity allocate-once /
  match-forward: a vanished-then-returned entity, or a late external ID, maps
  back to its existing identity instead of re-minting (orchestrated by U7's
  ``identity`` module; this module only persists).

Accessors return plain dicts, matching ``database``'s convention. The
connection is shared via ``database._conn()`` (one connection, statements
serialized by aiosqlite).
"""

from app import database

# Column tuples kept as module constants so SELECT and INSERT never drift.
_ARTIST_COLS = "identity, title, base_key, thumb, release_count"
_ALBUM_COLS = (
    "identity, title, title_base, artist, artist_base_key, year, thumb,"
    " subtype, added_at, track_count"
)
_TRACK_COLS = (
    "identity, title, title_base, artist, artist_base_key, album, album_identity,"
    " album_artist, duration_ms, disc_number, track_number, genre, year, thumb,"
    " popularity"
)
_HOLD_COLS = "entity_type, identity, source_id, provider_local_key, priority, server_name"


def _row(cols: str, d: dict) -> tuple:
    """Positional values for an INSERT, in declared column order. Missing keys
    default to None so callers can omit optional fields."""
    return tuple(d.get(c) for c in cols.replace(" ", "").split(","))


# ── write: atomic content + holds replace ────────────────────────────────────

async def replace_catalog(
    artists: list[dict],
    albums: list[dict],
    tracks: list[dict],
    holds: list[dict],
) -> None:
    """Atomically replace the catalog content + holds in one transaction.

    Mirrors ``database.set_browse_index``: ``BEGIN IMMEDIATE`` → wipe → bulk
    insert → commit (rollback on any error), all under ``_write_tx_lock``
    (audit F2: colliding with the browse-index refresh on the empty-enabled
    fast path raised "cannot start a transaction within a transaction").
    The alias table is intentionally untouched — its durability is the
    identity-stability guarantee. ``INSERT OR IGNORE`` guards against a
    duplicate identity within a single batch.
    """
    db = database._conn()
    async with database._write_tx_lock:
        await database._begin_immediate(db, "replace_catalog")
        try:
            await db.execute("DELETE FROM catalog_artist")
            await db.execute("DELETE FROM catalog_album")
            await db.execute("DELETE FROM catalog_track")
            await db.execute("DELETE FROM catalog_holds")
            if artists:
                await db.executemany(
                    f"INSERT OR IGNORE INTO catalog_artist ({_ARTIST_COLS})"
                    " VALUES (?, ?, ?, ?, ?)",
                    [_row(_ARTIST_COLS, a) for a in artists],
                )
            if albums:
                await db.executemany(
                    f"INSERT OR IGNORE INTO catalog_album ({_ALBUM_COLS})"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [_row(_ALBUM_COLS, a) for a in albums],
                )
            if tracks:
                await db.executemany(
                    f"INSERT OR IGNORE INTO catalog_track ({_TRACK_COLS})"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [_row(_TRACK_COLS, t) for t in tracks],
                )
            if holds:
                await db.executemany(
                    f"INSERT OR IGNORE INTO catalog_holds ({_HOLD_COLS})"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    [_row(_HOLD_COLS, h) for h in holds],
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


# ── write: drop one source's content (2026-11-21 Plex source health U1) ──────

async def delete_catalog_source(source_id: str) -> None:
    """Remove everything ONE source holds, in one transaction, without a crawl.

    A server plex.tv no longer lists must disappear from browse immediately
    (KTD6). Holds are matched on ``source_id`` exactly, and compound identities
    (``"{source_id}:{key}"``) by a LENGTH-BOUNDED substring compare — never
    ``LIKE``, because a machine id may contain ``_``. An entity another source
    still holds survives with only this source's hold removed; an entity whose
    last hold went is deleted from its content table. The alias table is left
    alone (identity durability: a returning server reuses its identities).
    """
    db = database._conn()
    bind = (len(source_id) + 1, source_id + ":")
    async with database._write_tx_lock:
        await database._begin_immediate(db, "delete_catalog_source")
        try:
            for table, etype in (("catalog_track", "track"), ("catalog_album", "album"),
                                 ("catalog_artist", "artist")):
                # "No hold from any OTHER source" — this source's own holds are
                # still present here and must not count as a survivor.
                no_other_hold = (f"NOT EXISTS (SELECT 1 FROM catalog_holds h "
                                 f"WHERE h.entity_type = ? AND h.identity = {table}.identity "
                                 f"AND h.source_id <> ?)")
                # Entities this source held, now orphaned (scoped to those
                # identities so an unrelated hold-less legacy row is never touched).
                await db.execute(
                    f"DELETE FROM {table} WHERE identity IN "
                    f"(SELECT identity FROM catalog_holds WHERE source_id = ? AND entity_type = ?) "
                    f"AND {no_other_hold}",
                    (source_id, etype, etype, source_id))
                # Entities minted from this source's compound key with no hold left.
                await db.execute(
                    f"DELETE FROM {table} WHERE substr(identity, 1, ?) = ? AND {no_other_hold}",
                    (*bind, etype, source_id))
            await db.execute("DELETE FROM catalog_holds WHERE source_id = ?", (source_id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise


# ── read: artists ────────────────────────────────────────────────────────────

async def get_artists() -> list[dict]:
    """Full artist roster. Empty list when the catalog is unpopulated."""
    async with database._conn().execute(
        f"SELECT {_ARTIST_COLS} FROM catalog_artist ORDER BY title COLLATE NOCASE"
    ) as cur:
        return [dict(row) async for row in cur]


async def get_artist(identity: str) -> dict | None:
    async with database._conn().execute(
        f"SELECT {_ARTIST_COLS} FROM catalog_artist WHERE identity = ?", (identity,)
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


# ── read: albums ─────────────────────────────────────────────────────────────

async def get_albums() -> list[dict]:
    async with database._conn().execute(
        f"SELECT {_ALBUM_COLS} FROM catalog_album ORDER BY title COLLATE NOCASE"
    ) as cur:
        return [dict(row) async for row in cur]


async def get_albums_for_artist(artist_base_key: str) -> list[dict]:
    """Every album whose release-artist base-normalizes to ``artist_base_key``
    (indexed — proportional to the artist's releases, not the library)."""
    async with database._conn().execute(
        f"SELECT {_ALBUM_COLS} FROM catalog_album WHERE artist_base_key = ?"
        " ORDER BY year, title COLLATE NOCASE",
        (artist_base_key,),
    ) as cur:
        return [dict(row) async for row in cur]


async def get_album(identity: str) -> dict | None:
    async with database._conn().execute(
        f"SELECT {_ALBUM_COLS} FROM catalog_album WHERE identity = ?", (identity,)
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


# ── read: tracks ─────────────────────────────────────────────────────────────

async def get_tracks_for_album(album_identity: str) -> list[dict]:
    """An album's tracks in disc/track order (NULLs sort last via COALESCE)."""
    async with database._conn().execute(
        f"SELECT {_TRACK_COLS} FROM catalog_track WHERE album_identity = ?"
        " ORDER BY COALESCE(disc_number, 1), COALESCE(track_number, 1000000),"
        " title COLLATE NOCASE",
        (album_identity,),
    ) as cur:
        return [dict(row) async for row in cur]


async def get_track(identity: str) -> dict | None:
    async with database._conn().execute(
        f"SELECT {_TRACK_COLS} FROM catalog_track WHERE identity = ?", (identity,)
    ) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


async def find_tracks_by_identity(title_base: str, artist_base_key: str) -> list[dict]:
    """Every track whose ``(title_base, artist_base_key)`` equals the given
    pair — one probe of ``idx_catalog_track_identity``, the playlist matcher's
    exact tier. Several rows can share a pair (same song on different
    releases); the caller chooses among them. Ordered by identity so the
    caller's lowest-id tie-break is deterministic."""
    if not title_base or not artist_base_key:
        return []
    async with database._conn().execute(
        f"SELECT {_TRACK_COLS} FROM catalog_track"
        " WHERE title_base = ? AND artist_base_key = ? ORDER BY identity",
        (title_base, artist_base_key),
    ) as cur:
        return [dict(row) async for row in cur]


def _prefix_upper_bound(prefix: str) -> str:
    """The smallest string greater than every string that starts with
    ``prefix``: bump its last code point. Keeps ``title_base >= ? AND
    title_base < ?`` a pure index range (no LIKE, no function on the column)."""
    code = ord(prefix[-1]) + 1
    if code == 0xD800:  # skip the surrogate block: not bindable as text
        code = 0xE000
    if code > 0x10FFFF:
        return prefix + "\U0010ffff"
    return prefix[:-1] + chr(code)


# The playlist matcher's prefix tier is bounded: a pool larger than this is
# too ambiguous to pick a probable match from (a one-letter title against a
# big library), and an unauthenticated request must not be able to
# materialise a large slice of the table per entry.
MAX_PREFIX_CANDIDATES = 300


async def find_tracks_by_title_prefix(prefix: str) -> list[dict]:
    """Every track whose ``title_base`` starts with ``prefix`` — an index range
    on the leading column of ``idx_catalog_track_identity``, the playlist
    matcher's candidate pool for a title that did not hit exactly (a
    catalog-side "(Remastered 2019)" is still found for the bare entry title).
    An empty prefix returns nothing rather than the whole table, and a pool
    above ``MAX_PREFIX_CANDIDATES`` returns nothing: it is too ambiguous to
    choose from, and the entry stays unavailable."""
    if not prefix:
        return []
    async with database._conn().execute(
        f"SELECT {_TRACK_COLS} FROM catalog_track"
        " WHERE title_base >= ? AND title_base < ? ORDER BY identity LIMIT ?",
        (prefix, _prefix_upper_bound(prefix), MAX_PREFIX_CANDIDATES + 1),
    ) as cur:
        rows = await cur.fetchall()
    if len(rows) > MAX_PREFIX_CANDIDATES:
        return []
    return [dict(row) for row in rows]


async def get_all_tracks() -> list[dict]:
    """Every track row — the candidate pool for the multi-source search floor
    (U8/U13). NOTE: this streams the WHOLE table; for a single random pick use
    ``get_random_track`` instead (loading 100k+ rows per Surprise/shuffle press
    cost seconds — 2026-08-09 latency fix)."""
    async with database._conn().execute(
        f"SELECT {_TRACK_COLS} FROM catalog_track"
    ) as cur:
        return [dict(row) async for row in cur]


async def get_random_track(
    min_ms: int | None = None, max_ms: int | None = None
) -> dict | None:
    """ONE random track row via an indexed pick — the whole-library random floor's
    candidate, WITHOUT loading the whole table (2026-08-09 latency fix; the old
    floor streamed every row and, for Plex, traversed artist→album→track live at
    ~2.4s per draw). Source-neutral: the catalog spans every connected source.

    With a length band the SQL keeps only in-band rows so a match is GUARANTEED
    when one exists; bounds are INCLUSIVE and a NULL/zero duration always passes,
    mirroring ``surprise._within_length``. Returns None when nothing qualifies
    (a band excludes every row, or the catalog is empty) — the caller owns the
    never-dead-end unfiltered retry."""
    sql = f"SELECT {_TRACK_COLS} FROM catalog_track"
    params: list = []
    if min_ms is not None or max_ms is not None:
        band = []
        if min_ms is not None:
            band.append("duration_ms >= ?")
            params.append(min_ms)
        if max_ms is not None:
            band.append("duration_ms <= ?")
            params.append(max_ms)
        # NULL/zero durations pass (never drop a track whose length we can't read).
        sql += (
            " WHERE duration_ms IS NULL OR duration_ms = 0 OR ("
            + " AND ".join(band) + ")"
        )
    sql += " ORDER BY RANDOM() LIMIT 1"
    async with database._conn().execute(sql, params) as cur:
        row = await cur.fetchone()
        return dict(row) if row else None


async def is_empty() -> bool:
    """True when no tracks are catalogued — distinguishes the 'scanned, nothing
    found' state from the zero-source state (U15)."""
    async with database._conn().execute(
        "SELECT 1 FROM catalog_track LIMIT 1"
    ) as cur:
        return (await cur.fetchone()) is None


# ── read: holds ──────────────────────────────────────────────────────────────

async def get_holds(entity_type: str, identity: str) -> list[dict]:
    """An entity's holds, priority-ascending (highest-priority source first),
    ``source_id`` as a stable tie-break. This is the ordered list U9 snapshots
    onto a queue item and walks for play-time fallback."""
    async with database._conn().execute(
        f"SELECT {_HOLD_COLS} FROM catalog_holds"
        " WHERE entity_type = ? AND identity = ?"
        " ORDER BY priority, source_id",
        (entity_type, identity),
    ) as cur:
        return [dict(row) async for row in cur]


async def get_holds_map(entity_type: str, identities: list[str]) -> dict[str, list[dict]]:
    """Holds for MANY identities in one query — the bulk read behind the
    per-track ``plex_held`` playability flag (2026-08-04-002 plan U4): list
    payloads stamp every row per request, so this must be one holds pass,
    never per-row ``get_holds`` calls. Same row shape/order as ``get_holds``
    (priority-ascending, ``source_id`` tie-break). Identities with no holds
    simply have no entry (callers treat a miss as "no holders")."""
    ids = [i for i in dict.fromkeys(identities) if i]
    out: dict[str, list[dict]] = {}
    # Chunked to stay clear of SQLite's bound-parameter cap (999 in older
    # builds); one query per 500 identities is still "one pass" in practice.
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        async with database._conn().execute(
            f"SELECT {_HOLD_COLS} FROM catalog_holds"
            f" WHERE entity_type = ? AND identity IN ({marks})"
            " ORDER BY priority, source_id",
            (entity_type, *chunk),
        ) as cur:
            async for row in cur:
                out.setdefault(row["identity"], []).append(dict(row))
    return out


async def get_identities_held_by_source(
    source_id: str, entity_type: str = "track"
) -> list[str]:
    """Identities a given source holds — used when a source is removed to find
    its solely-held tracks (U9)."""
    async with database._conn().execute(
        "SELECT identity FROM catalog_holds WHERE source_id = ? AND entity_type = ?",
        (source_id, entity_type),
    ) as cur:
        return [row["identity"] async for row in cur]


async def source_ids_with_holds() -> set[str]:
    """Every ``source_id`` that still holds at least one catalog entity. The
    Plex health sweep compares this against ``no_longer_shared`` servers so a
    vanished server whose purge failed is purged again next sweep (2026-11-22
    review #8)."""
    async with database._conn().execute(
        "SELECT DISTINCT source_id FROM catalog_holds") as cur:
        return {row["source_id"] async for row in cur}


# ── durable identity alias (find-or-create lookup; logic lives in U7) ─────────

async def find_identity(entity_type: str, lookup_key: str) -> str | None:
    """The stable identity a lookup key (external ID or normalized hash) resolves
    to, or None if unseen. The durable half of allocate-once identity."""
    async with database._conn().execute(
        "SELECT identity FROM catalog_identity_alias"
        " WHERE entity_type = ? AND lookup_key = ?",
        (entity_type, lookup_key),
    ) as cur:
        row = await cur.fetchone()
        return row["identity"] if row else None


async def register_alias(entity_type: str, lookup_key: str, identity: str) -> None:
    """Bind a lookup key to an identity, durably. ``INSERT OR IGNORE`` — an
    existing binding is never clobbered, so a key can't be re-pointed at a new
    identity (re-minting is what U7 forbids).

    Holds ``_write_tx_lock``: under the connection's legacy isolation mode the
    execute→commit pair is an implicit transaction held open across an await,
    and identity resolution runs this per-entity — at crawl scale, concurrent
    with the browse refresh — so an unlocked window here collides with locked
    explicit writers (audit F2, 2026-08-06)."""
    db = database._conn()
    async with database._write_tx_lock:
        await db.execute(
            "INSERT OR IGNORE INTO catalog_identity_alias (entity_type, lookup_key, identity)"
            " VALUES (?, ?, ?)",
            (entity_type, lookup_key, identity),
        )
        await db.commit()


async def repoint_alias(entity_type: str, lookup_key: str, identity: str) -> None:
    """Force a lookup key to a new identity (INSERT OR REPLACE), CORRECTING a stale
    binding from a prior over-merge. Unlike ``register_alias`` (OR IGNORE, the
    never-re-mint guarantee), this overwrites — used only by the collision path in
    ``identity.resolve_clusters`` when two distinct clusters would otherwise share
    an identity (ce-debug 2026-06-29). Holds ``_write_tx_lock`` for the same
    implicit-transaction-window reason as ``register_alias``."""
    db = database._conn()
    async with database._write_tx_lock:
        await db.execute(
            "INSERT OR REPLACE INTO catalog_identity_alias (entity_type, lookup_key, identity)"
            " VALUES (?, ?, ?)",
            (entity_type, lookup_key, identity),
        )
        await db.commit()


async def get_aliases_for_identity(entity_type: str, identity: str) -> list[str]:
    """Every lookup key bound to an identity — lets U7 see that a late external
    ID and an earlier normalized-hash key both point at one entity."""
    async with database._conn().execute(
        "SELECT lookup_key FROM catalog_identity_alias"
        " WHERE entity_type = ? AND identity = ? ORDER BY lookup_key",
        (entity_type, identity),
    ) as cur:
        return [row["lookup_key"] async for row in cur]
