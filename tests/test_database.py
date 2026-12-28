import asyncio
import sqlite3

import pytest

from app import database
from app.config import Settings


@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, secret_key="test")
    monkeypatch.setattr(database, "settings", s)
    return s


@pytest.fixture
async def db(tmp_settings):
    # close_db() is mandatory, not tidiness: aiosqlite runs its connection on a
    # NON-daemon thread, so leaving it open blocks threading._shutdown and hangs
    # the pytest process AFTER the tests have passed. pytest-timeout cannot
    # catch that — it is an interpreter-exit hang, not an in-test one.
    await database.init_db()
    try:
        yield tmp_settings
    finally:
        await database.close_db()


# ── init ──────────────────────────────────────────────────────────────────────

async def test_init_db_creates_tables(db):
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cur:
            names = {row[0] async for row in cur}
    assert {"settings", "plex_config", "enabled_libraries", "admin_sessions", "queue_state"} <= names


async def test_init_db_idempotent(db):
    await database.init_db()  # second call should not raise


async def test_init_db_creates_catalog_tables(db):
    # U5: the unified catalog ships additively alongside the browse-index, which
    # is retained for the U7 rollback window — both must exist after init.
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cur:
            names = {row[0] async for row in cur}
    assert {"catalog_artist", "catalog_album", "catalog_track",
            "catalog_holds", "catalog_identity_alias"} <= names
    assert {"browse_artist_index", "browse_album_index"} <= names  # coexistence


# ── settings ─────────────────────────────────────────────────────────────────

async def test_settings_round_trip(db):
    await database.set_setting("foo", "bar")
    assert await database.get_setting("foo") == "bar"


async def test_settings_missing_returns_default(db):
    assert await database.get_setting("missing") is None
    assert await database.get_setting("missing", "fallback") == "fallback"


async def test_settings_overwrite(db):
    await database.set_setting("key", "v1")
    await database.set_setting("key", "v2")
    assert await database.get_setting("key") == "v2"


async def test_rail_alpha_mode_default_and_validation(db):
    # Default is the shipped English-friendly rail; unknown values fall back to it.
    assert await database.get_rail_alpha_mode() == "english"
    await database.set_setting("rail_alpha_mode", "international")
    assert await database.get_rail_alpha_mode() == "international"
    await database.set_setting("rail_alpha_mode", "bogus")
    assert await database.get_rail_alpha_mode() == "english"


async def test_rail_thresholds_default_and_coerce(db):
    assert await database.get_rail_artist_threshold() == 2
    assert await database.get_rail_album_threshold() == 2
    await database.set_setting("rail_artist_threshold", "5")
    assert await database.get_rail_artist_threshold() == 5
    await database.set_setting("rail_album_threshold", "0")          # clamps to 1
    assert await database.get_rail_album_threshold() == 1
    await database.set_setting("rail_artist_threshold", "notanint")  # → default 2
    assert await database.get_rail_artist_threshold() == 2


# ── plex config ───────────────────────────────────────────────────────────────

async def test_plex_config_round_trip(db):
    await database.set_plex_config("http://plex.local:32400", "tok123", "client-abc")
    cfg = await database.get_plex_config()
    assert cfg["server_url"] == "http://plex.local:32400"
    assert cfg["token"] == "tok123"
    assert cfg["client_id"] == "client-abc"


async def test_plex_config_missing_returns_none(db):
    assert await database.get_plex_config() is None


async def test_plex_config_upsert(db):
    await database.set_plex_config("http://old:32400", "old_tok", "cid")
    await database.set_plex_config("http://new:32400", "new_tok", "cid")
    cfg = await database.get_plex_config()
    assert cfg["server_url"] == "http://new:32400"


# ── jellyfin sources (U10) ────────────────────────────────────────────────────

async def test_jellyfin_sources_empty_by_default(db):
    assert await database.get_jellyfin_sources() == []


async def test_jellyfin_source_round_trip_and_upsert(db):
    await database.save_jellyfin_source(
        "jelly1", "http://jf.local:8096", "Living Room", "tok", "uid", "dev1")
    rows = await database.get_jellyfin_sources()
    assert len(rows) == 1
    assert rows[0]["server_url"] == "http://jf.local:8096"
    assert rows[0]["token"] == "tok" and rows[0]["user_id"] == "uid"
    # upsert on the same source_id replaces, not duplicates
    await database.save_jellyfin_source(
        "jelly1", "http://jf.local:8096", "Den", "tok2", "uid", "dev1")
    rows = await database.get_jellyfin_sources()
    assert len(rows) == 1 and rows[0]["name"] == "Den" and rows[0]["token"] == "tok2"


async def test_jellyfin_source_stores_token_only_no_password_column(db):
    # Plan R24: the account password is never persisted — there is no column for it.
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute("PRAGMA table_info(jellyfin_sources)") as cur:
            cols = {row[1] async for row in cur}
    assert "token" in cols and "user_id" in cols
    assert not ({"password", "pw", "pass"} & cols)


async def test_jellyfin_source_delete(db):
    await database.save_jellyfin_source(
        "jelly1", "http://jf.local:8096", "X", "tok", "uid", "dev1")
    await database.delete_jellyfin_source("jelly1")
    assert await database.get_jellyfin_sources() == []


# ── local file sources (U11) ──────────────────────────────────────────────────

async def test_local_sources_empty_by_default(db):
    assert await database.get_local_sources() == []


async def test_local_source_round_trip_and_upsert(db):
    await database.save_local_source("local-1", "Vinyl Rips", "/music/flac")
    rows = await database.get_local_sources()
    assert len(rows) == 1
    assert rows[0]["source_id"] == "local-1"
    assert rows[0]["name"] == "Vinyl Rips"
    assert rows[0]["root_dir"] == "/music/flac"
    # upsert on the same source_id replaces, not duplicates
    await database.save_local_source("local-1", "Archive", "/mnt/archive")
    rows = await database.get_local_sources()
    assert len(rows) == 1
    assert rows[0]["name"] == "Archive" and rows[0]["root_dir"] == "/mnt/archive"


async def test_local_source_stores_no_credential_column(db):
    # Plan R6/R24: a local source is read-only and credential-free.
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute("PRAGMA table_info(local_sources)") as cur:
            cols = {row[1] async for row in cur}
    assert cols == {"source_id", "name", "root_dir"}


async def test_local_source_delete(db):
    await database.save_local_source("local-1", "X", "/music")
    await database.delete_local_source("local-1")
    assert await database.get_local_sources() == []


# ── enabled libraries ─────────────────────────────────────────────────────────

async def test_toggle_library_enable(db):
    await database.toggle_library("sec1", "Music", enabled=True)
    libs = await database.get_enabled_libraries()
    assert any(lib["section_key"] == "sec1" for lib in libs)


async def test_toggle_library_disable(db):
    await database.toggle_library("sec1", "Music", enabled=True)
    await database.toggle_library("sec1", "Music", enabled=False)
    libs = await database.get_enabled_libraries()
    assert not any(lib["section_key"] == "sec1" for lib in libs)


async def test_enabled_libraries_empty_by_default(db):
    assert await database.get_enabled_libraries() == []


# ── disabled sources (per-source veto, Libraries-panel U1) ────────────────────

async def test_disabled_sources_empty_by_default(db):
    assert await database.get_disabled_sources() == []


async def test_disabled_sources_round_trip(db):
    await database.set_disabled_sources(["jf-abc", "local-123"])
    assert await database.get_disabled_sources() == ["jf-abc", "local-123"]


async def test_disabled_sources_overwrite_and_clear(db):
    await database.set_disabled_sources(["jf-abc"])
    await database.set_disabled_sources(["local-123"])
    assert await database.get_disabled_sources() == ["local-123"]
    await database.set_disabled_sources([])
    assert await database.get_disabled_sources() == []


async def test_disabled_sources_legacy_empty_source_id_round_trips(db):
    # The legacy single Plex server has machine_id == "" -> source_id "".
    await database.set_disabled_sources([""])
    assert await database.get_disabled_sources() == [""]


def test_source_id_from_section_key():
    assert database.source_id_from_section_key("mach:5") == "mach"
    assert database.source_id_from_section_key("jf-abc:12") == "jf-abc"
    assert database.source_id_from_section_key("local-deadbeef:lib") == "local-deadbeef"
    assert database.source_id_from_section_key("5") == ""       # legacy no-colon Plex key
    assert database.source_id_from_section_key("") == ""


async def test_effective_enabled_libraries_no_veto_returns_all(db):
    await database.toggle_library("plexM:1", "Music", enabled=True)
    await database.toggle_library("jf-a:2", "JF Music", enabled=True)
    eff = await database.get_effective_enabled_libraries()
    assert {r["section_key"] for r in eff} == {"plexM:1", "jf-a:2"}


async def test_effective_enabled_libraries_excludes_vetoed_source(db):
    await database.toggle_library("plexM:1", "Music", enabled=True)
    await database.toggle_library("jf-a:2", "JF Music", enabled=True)
    await database.set_disabled_sources(["jf-a"])
    eff = await database.get_effective_enabled_libraries()
    assert {r["section_key"] for r in eff} == {"plexM:1"}
    # Raw enabled rows are untouched — the per-library selection is remembered.
    assert {r["section_key"] for r in await database.get_enabled_libraries()} == {"plexM:1", "jf-a:2"}


async def test_effective_enabled_libraries_legacy_empty_source_vetoed(db):
    await database.toggle_library("5", "Legacy", enabled=True)   # no colon -> source_id ""
    await database.set_disabled_sources([""])
    assert await database.get_effective_enabled_libraries() == []


async def test_effective_enabled_libraries_fails_open_when_veto_unreadable(db, monkeypatch):
    await database.toggle_library("plexM:1", "Music", enabled=True)

    async def boom():
        raise RuntimeError("settings read failed")

    monkeypatch.setattr(database, "get_disabled_sources", boom)
    eff = await database.get_effective_enabled_libraries()
    assert {r["section_key"] for r in eff} == {"plexM:1"}


# ── sessions ──────────────────────────────────────────────────────────────────

async def test_session_create_and_retrieve(db):
    await database.create_session("tok", "2026-01-01T00:00:00", "2026-01-01T08:00:00")
    session = await database.get_session("tok")
    assert session is not None
    assert session["token"] == "tok"


async def test_session_missing_returns_none(db):
    assert await database.get_session("nonexistent") is None


async def test_session_delete(db):
    await database.create_session("tok", "2026-01-01T00:00:00", "2026-01-01T08:00:00")
    await database.delete_session("tok")
    assert await database.get_session("tok") is None


async def test_delete_expired_sessions(db):
    await database.create_session("expired", "2026-01-01T00:00:00", "2026-01-01T08:00:00")
    await database.create_session("valid", "2026-01-01T00:00:00", "2026-12-31T08:00:00")
    await database.delete_expired_sessions("2026-06-01T00:00:00")
    assert await database.get_session("expired") is None
    assert await database.get_session("valid") is not None


# ── queue state ───────────────────────────────────────────────────────────────

async def test_queue_save_and_load(db):
    items = [
        {"track_id": "t1", "metadata_json": '{"title":"A"}', "added_at": "2026-01-01T00:00:00"},
        {"track_id": "t2", "metadata_json": '{"title":"B"}', "added_at": "2026-01-01T00:01:00"},
    ]
    await database.save_queue(items)
    loaded = await database.load_queue()
    assert len(loaded) == 2
    assert loaded[0]["track_id"] == "t1"
    assert loaded[1]["track_id"] == "t2"


async def test_queue_save_replaces_existing(db):
    await database.save_queue([
        {"track_id": "old", "metadata_json": "{}", "added_at": "2026-01-01T00:00:00"},
    ])
    await database.save_queue([
        {"track_id": "new", "metadata_json": "{}", "added_at": "2026-01-01T00:00:00"},
    ])
    loaded = await database.load_queue()
    assert len(loaded) == 1
    assert loaded[0]["track_id"] == "new"


async def test_queue_load_empty(db):
    assert await database.load_queue() == []


# ── credit cache (2026-06-10 per-track credits plan U2) ──────────────────────

_CREDIT_ROWS = [
    {"name": "13th Floor Elevators", "name_lower": "13th floor elevators",
     "album_id": "al-nuggets", "album_title": "Nuggets", "album_artist": "Various Artists",
     "album_thumb": "/t/1", "album_year": 1972, "server_name": "My Plex"},
    {"name": "The Seeds", "name_lower": "the seeds",
     "album_id": "al-nuggets", "album_title": "Nuggets", "album_artist": "Various Artists",
     "album_thumb": "/t/1", "album_year": 1972, "server_name": "My Plex"},
    {"name": "13th Floor Elevators", "name_lower": "13th floor elevators",
     "album_id": "al-texas", "album_title": "Texas Psych Comp", "album_artist": "Various Artists",
     "album_thumb": None, "album_year": 1985, "server_name": "My Plex"},
]


async def test_credit_cache_round_trip(db):
    await database.set_credit_cache(_CREDIT_ROWS)
    acts = await database.get_credit_acts()
    assert [(a["name"], a["release_count"]) for a in acts] == [
        ("13th Floor Elevators", 2), ("The Seeds", 1)]
    apps = await database.get_credit_appearances("13th floor elevators")
    assert [a["album_id"] for a in apps] == ["al-nuggets", "al-texas"]
    assert apps[0]["album_artist"] == "Various Artists"


async def test_credit_cache_replace_removes_stale(db):
    await database.set_credit_cache(_CREDIT_ROWS)
    await database.set_credit_cache(_CREDIT_ROWS[:1])
    acts = await database.get_credit_acts()
    assert [a["name"] for a in acts] == ["13th Floor Elevators"]
    assert acts[0]["release_count"] == 1


async def test_credit_cache_empty_replace_clears(db):
    await database.set_credit_cache(_CREDIT_ROWS)
    await database.set_credit_cache([])
    assert await database.get_credit_acts() == []


async def test_credit_appearances_unknown_name_empty(db):
    await database.set_credit_cache(_CREDIT_ROWS)
    assert await database.get_credit_appearances("nobody") == []


async def test_credit_cache_duplicate_pairs_ignored(db):
    await database.set_credit_cache(_CREDIT_ROWS + _CREDIT_ROWS[:1])
    acts = await database.get_credit_acts()
    assert [(a["name"], a["release_count"]) for a in acts] == [
        ("13th Floor Elevators", 2), ("The Seeds", 1)]


_NON_VA_ROW = {
    "name": "!!! & Angelica Garcia", "name_lower": "!!! & angelica garcia",
    "album_id": "al-own", "album_title": "Wallop", "album_artist": "!!!",
    "album_thumb": None, "album_year": 2019, "server_name": "My Plex",
}


async def test_credit_acts_va_only_excludes_non_va_variations(db):
    """Browse-VA-gate R1/AE1/AE2: acts whose appearances are all on non-VA
    releases drop out under va_only; VA-compilation acts survive."""
    await database.set_credit_cache(_CREDIT_ROWS + [_NON_VA_ROW])
    gated = await database.get_credit_acts(va_only=True)
    assert [a["name"] for a in gated] == ["13th Floor Elevators", "The Seeds"]
    ungated = await database.get_credit_acts()
    assert "!!! & Angelica Garcia" in [a["name"] for a in ungated]


async def test_credit_acts_va_only_mixed_act_survives_with_full_count(db):
    """An act with BOTH a VA appearance and a non-VA variation row passes
    the gate, and its count covers all appearances (the gate filters acts,
    not rows)."""
    mixed = dict(_NON_VA_ROW, name="13th Floor Elevators",
                 name_lower="13th floor elevators", album_id="al-guest")
    await database.set_credit_cache(_CREDIT_ROWS + [mixed])
    gated = await database.get_credit_acts(va_only=True)
    elevators = next(a for a in gated if a["name"] == "13th Floor Elevators")
    assert elevators["release_count"] == 3  # 2 VA + 1 non-VA appearance


async def test_credit_acts_va_only_case_insensitive_va_match(db):
    row = dict(_NON_VA_ROW, album_artist="VARIOUS ARTISTS")
    await database.set_credit_cache([row])
    gated = await database.get_credit_acts(va_only=True)
    assert [a["name"] for a in gated] == ["!!! & Angelica Garcia"]


# ── pattern rules + exclusions storage (2026-06-10 pattern-rules plan U1) ────

async def test_pattern_rules_round_trip(db):
    rules = [["&", "and"], ["'", "’", "´"]]
    await database.set_pattern_rules(rules)
    assert await database.get_pattern_rules() == rules


async def test_pattern_rules_unset_returns_editable_defaults(db):
    """Never-saved installs get the shipped defaults (data, not behavior);
    exclusions have no defaults."""
    from app.normalize import DEFAULT_PATTERN_RULES
    got = await database.get_pattern_rules()
    assert got == DEFAULT_PATTERN_RULES
    assert got is not DEFAULT_PATTERN_RULES  # caller-safe copy
    assert got[0] is not DEFAULT_PATTERN_RULES[0]
    assert await database.get_artist_exclusions() == []


async def test_pattern_rules_saved_empty_stays_empty(db):
    """Deleting every rule is a choice, not a reset: a SAVED empty list
    must not resurrect the defaults."""
    await database.set_pattern_rules([])
    assert await database.get_pattern_rules() == []


async def test_artist_exclusions_round_trip(db):
    await database.set_artist_exclusions(["[dialogue]", "Various Artists Chorus"])
    assert await database.get_artist_exclusions() == ["[dialogue]", "Various Artists Chorus"]


async def test_pattern_rules_corrupt_json_returns_empty(db):
    await database.set_setting("pattern_rules", "{not json")
    assert await database.get_pattern_rules() == []


# ── play_track_meta + top played (2026-06-10 most-played plan U1) ────────────

_META = {"track_id": "t1", "title": "Song", "artist": "A", "album": "B",
         "thumb": None, "duration_ms": 1000, "server_name": "My Plex"}


async def test_play_track_meta_upsert_fresh_wins(db):
    await database.set_play_track_meta("t1", _META)
    await database.set_play_track_meta("t1", dict(_META, title="Renamed"))
    rows = await database.get_top_played_tracks()
    assert rows == []  # no counts yet — meta alone doesn't surface
    await database.increment_play_count("track", "t1")
    rows = await database.get_top_played_tracks()
    assert rows[0]["metadata"]["title"] == "Renamed"  # one row, fresh meta


async def test_top_played_orders_caps_and_flags_missing_meta(db):
    for tid, plays in [("t1", 3), ("t2", 5), ("t3", 1)]:
        for _ in range(plays):
            await database.increment_play_count("track", tid)
    await database.set_play_track_meta("t1", _META)
    await database.set_play_track_meta("t2", dict(_META, track_id="t2"))
    # t3 has no meta row (pre-feature count) → metadata None
    rows = await database.get_top_played_tracks()
    assert [r["track_id"] for r in rows] == ["t2", "t1", "t3"]
    assert [r["count"] for r in rows] == [5, 3, 1]
    assert rows[2]["metadata"] is None
    capped = await database.get_top_played_tracks(limit=2)
    assert [r["track_id"] for r in capped] == ["t2", "t1"]


async def test_top_played_ignores_album_artist_counts(db):
    await database.increment_play_count("album", "Some Album")
    await database.increment_play_count("artist", "Some Artist")
    assert await database.get_top_played_tracks() == []


async def test_decrement_play_count_floors_at_zero_and_noops(db):
    await database.increment_play_count("track", "t1")
    await database.increment_play_count("track", "t1")          # count = 2
    await database.decrement_play_count("track", "t1")
    assert await database.get_play_count("track", "t1") == 1
    await database.decrement_play_count("track", "t1")
    await database.decrement_play_count("track", "t1")          # already 0 → floor
    assert await database.get_play_count("track", "t1") == 0
    await database.decrement_play_count("track", "absent")      # no row → no-op
    assert await database.get_play_count("track", "absent") == 0


async def test_decrement_play_count_is_name_keyed_and_independent(db):
    await database.increment_play_count("album", "Broken")
    await database.increment_play_count("track", "t1")
    await database.decrement_play_count("album", "Broken")      # name-keyed album row
    assert await database.get_play_count("album", "Broken") == 0
    assert await database.get_play_count("track", "t1") == 1    # track row untouched


async def test_top_played_unbounded_returns_all_with_none_limit(db):
    """limit=None returns every counted track (SQLite LIMIT -1). Popular Random
    relies on this: its pool is gated by the play-count threshold, NOT by the
    Most Played leaderboard's display cap."""
    for i in range(105):
        await database.increment_play_count("track", f"t{i:03d}")
    assert len(await database.get_top_played_tracks(None)) == 105
    assert len(await database.get_top_played_tracks()) == 100  # default still caps


async def test_most_played_display_limit_default_and_clamp(db):
    """Display limit: unset → 100; stored value honored; below 1 clamps to 1;
    unparseable falls back to 100 (mirrors get_popular_random_threshold)."""
    assert await database.get_most_played_display_limit() == 100
    await database.set_setting("most_played_display_limit", "25")
    assert await database.get_most_played_display_limit() == 25
    await database.set_setting("most_played_display_limit", "0")
    assert await database.get_most_played_display_limit() == 1
    await database.set_setting("most_played_display_limit", "notanint")
    assert await database.get_most_played_display_limit() == 100


# ── plex_servers ownership (2026-06-11 collected-library plan U1) ─────────────

def _server_row(machine_id, name, **extra):
    row = {
        "machine_id": machine_id, "server_url": f"http://{machine_id}:32400",
        "name": name, "owner": "admin", "token": "tok", "client_id": "cid",
    }
    row.update(extra)
    return row


async def test_plex_servers_owned_persisted(db):
    await database.reconcile_plex_servers([
        _server_row("m1", "Zeta", owned=True),
        _server_row("m2", "Alpha", owned=False),
        _server_row("m3", "Mu"),  # no owned key (legacy caller) → NULL
    ], mark_missing=True)
    rows = {r["machine_id"]: r for r in await database.get_plex_servers()}
    assert rows["m1"]["owned"] == 1
    assert rows["m2"]["owned"] == 0
    assert rows["m3"]["owned"] is None


async def test_owned_column_added_to_legacy_db(tmp_settings):
    """A DB created before the owned column existed gains it on init
    without data loss (guarded ALTER; NULL = unknown)."""
    import aiosqlite
    async with aiosqlite.connect(tmp_settings.db_path) as conn:
        await conn.execute(
            "CREATE TABLE plex_servers ("
            "machine_id TEXT PRIMARY KEY, server_url TEXT NOT NULL, "
            "name TEXT NOT NULL, owner TEXT NOT NULL, token TEXT NOT NULL, "
            "client_id TEXT NOT NULL)"
        )
        await conn.execute(
            "INSERT INTO plex_servers VALUES ('mOld', 'http://x', 'Old', 'admin', 't', 'c')"
        )
        await conn.commit()
    await database.init_db()
    rows = await database.get_plex_servers()
    assert len(rows) == 1
    assert rows[0]["name"] == "Old"
    assert rows[0]["owned"] is None
    # idempotent across restarts
    await database.init_db()


# ── browse index (2026-06-21 plan U1) ────────────────────────────────────────

def _artist_row(artist_id, title, base_key, server="A", section="A:1", **kw):
    return {"artist_id": artist_id, "title": title, "base_key": base_key,
            "thumb": kw.get("thumb"), "release_count": kw.get("release_count"),
            "server_name": server, "section_key": section}


def _album_row(album_id, title, title_base, artist, artist_base, server="A",
               section="A:1", **kw):
    return {"album_id": album_id, "title": title, "title_base": title_base,
            "artist": artist, "artist_base_key": artist_base,
            "year": kw.get("year"), "thumb": kw.get("thumb"),
            "subtype": kw.get("subtype"), "added_at": kw.get("added_at"),
            "track_count": kw.get("track_count"),
            "server_name": server, "section_key": section}


async def test_browse_index_round_trip(db):
    artists = [_artist_row("A:1", "Radiohead", "radiohead", release_count=9)]
    albums = [_album_row("A:10", "OK Computer", "ok computer", "Radiohead",
                         "radiohead", year=1997)]
    await database.set_browse_index(artists, albums)
    got_a = await database.get_browse_artists()
    got_b = await database.get_browse_albums()
    assert len(got_a) == 1 and got_a[0]["title"] == "Radiohead"
    assert got_a[0]["release_count"] == 9 and got_a[0]["base_key"] == "radiohead"
    assert len(got_b) == 1 and got_b[0]["year"] == 1997
    assert got_b[0]["artist_base_key"] == "radiohead"


async def test_browse_index_albums_for_artist_cross_server(db):
    # Same artist identity on two servers; a different artist must be excluded.
    albums = [
        _album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead", server="A"),
        _album_row("B:10", "Amnesiac", "amnesiac", "Radiohead", "radiohead", server="B"),
        _album_row("A:99", "Blue", "blue", "Joni Mitchell", "joni mitchell"),
    ]
    await database.set_browse_index([], albums)
    rows = await database.get_browse_albums_for_artist("radiohead")
    assert {r["album_id"] for r in rows} == {"A:10", "B:10"}
    assert {r["server_name"] for r in rows} == {"A", "B"}
    assert await database.get_browse_albums_for_artist("nobody") == []


async def test_browse_index_by_identity_resolves_per_server_copies(db):
    albums = [
        _album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead", server="A"),
        _album_row("B:55", "Kid A", "kid a", "Radiohead", "radiohead", server="B"),
        _album_row("A:11", "Kid A", "kid a", "Other Band", "other band"),
    ]
    await database.set_browse_index([], albums)
    rows = await database.get_browse_albums_by_identity("kid a", "radiohead")
    assert {r["album_id"] for r in rows} == {"A:10", "B:55"}


async def test_browse_index_by_id_lookups(db):
    await database.set_browse_index(
        [_artist_row("A:1", "Radiohead", "radiohead")],
        [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead")],
    )
    assert (await database.get_browse_artist_by_id("A:1"))["title"] == "Radiohead"
    assert (await database.get_browse_album_by_id("A:10"))["title"] == "Kid A"
    assert await database.get_browse_artist_by_id("missing") is None
    assert await database.get_browse_album_by_id("missing") is None


async def test_browse_album_meta_batches_size_and_year_by_id(db):
    await database.set_browse_index([], [
        _album_row("A:10", "Tidewater", "tidewater", "Amber Coast", "amber coast",
                   year=2010, track_count=12, subtype="live"),
        _album_row("A:11", "Shoals", "shoals", "Brightwater", "brightwater"),
    ])
    meta = await database.get_browse_album_meta(["A:10", "A:11", "missing", "A:10"])
    assert meta == {"A:10": {"track_count": 12, "year": 2010, "subtype": "live"},
                    "A:11": {"track_count": None, "year": None, "subtype": None}}
    assert await database.get_browse_album_meta([]) == {}


async def test_browse_index_atomic_replace(db):
    await database.set_browse_index(
        [_artist_row("A:1", "Old", "old")],
        [_album_row("A:10", "Old Alb", "old alb", "Old", "old")],
    )
    await database.set_browse_index(
        [_artist_row("A:2", "New", "new")],
        [_album_row("A:20", "New Alb", "new alb", "New", "new")],
    )
    arts = await database.get_browse_artists()
    albs = await database.get_browse_albums()
    assert [a["artist_id"] for a in arts] == ["A:2"]
    assert [a["album_id"] for a in albs] == ["A:20"]


# ── derived track counts carry forward (#61, plan U2) ────────────────────────
#
# Counts are derived from a whole-section track crawl whose result lives only in
# an in-memory cache. Before this, a refresh whose crawl failed did not merely
# fail to add counts -- the atomic replace WIPED the good ones, so one timeout
# undid every successful crawl and a restart guaranteed a cold start.

async def test_track_count_carries_forward_when_a_refresh_has_none(db):
    """A crawl failure must not cost counts that were already established."""
    await database.set_browse_index(
        [], [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead",
                        track_count=11)])
    # next refresh: crawl failed, so every album arrives with track_count None
    await database.set_browse_index(
        [], [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead")])

    albs = await database.get_browse_albums()
    assert [a["track_count"] for a in albs] == [11]


async def test_a_fresh_count_supersedes_the_stored_one(db):
    """The re-point path: carry-forward must not entrench a stale value."""
    await database.set_browse_index(
        [], [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead",
                        track_count=11)])
    await database.set_browse_index(
        [], [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead",
                        track_count=12)])

    assert [a["track_count"] for a in await database.get_browse_albums()] == [12]


async def test_carry_forward_never_resurrects_a_removed_album(db):
    """It supplies a column value for rows the crawl returned -- never a row."""
    await database.set_browse_index(
        [], [_album_row("A:10", "Gone", "gone", "Band", "band", track_count=9),
             _album_row("A:11", "Stays", "stays", "Band", "band", track_count=4)])
    await database.set_browse_index(
        [], [_album_row("A:11", "Stays", "stays", "Band", "band")])

    albs = await database.get_browse_albums()
    assert [a["album_id"] for a in albs] == ["A:11"]
    assert albs[0]["track_count"] == 4


async def test_unknown_stays_unknown_with_nothing_stored(db):
    await database.set_browse_index(
        [], [_album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead")])
    assert [a["track_count"] for a in await database.get_browse_albums()] == [None]


async def test_carry_forward_is_per_album_not_positional(db):
    """Two albums, only one previously counted -- the count must not bleed."""
    await database.set_browse_index(
        [], [_album_row("A:10", "One", "one", "Band", "band", track_count=7)])
    await database.set_browse_index(
        [], [_album_row("A:20", "Two", "two", "Band", "band"),
             _album_row("A:10", "One", "one", "Band", "band")])

    got = {a["album_id"]: a["track_count"] for a in await database.get_browse_albums()}
    assert got == {"A:10": 7, "A:20": None}


async def test_carry_forward_does_not_disturb_the_artist_index(db):
    await database.set_browse_index(
        [_artist_row("A:1", "Band", "band", release_count=3)],
        [_album_row("A:10", "One", "one", "Band", "band", track_count=7)])
    await database.set_browse_index(
        [_artist_row("A:1", "Band", "band", release_count=4)],
        [_album_row("A:10", "One", "one", "Band", "band")])

    arts = await database.get_browse_artists()
    assert [a["release_count"] for a in arts] == [4]


async def test_browse_index_empty_clears(db):
    await database.set_browse_index(
        [_artist_row("A:1", "X", "x")], [_album_row("A:10", "Y", "y", "X", "x")]
    )
    await database.set_browse_index([], [])
    assert await database.get_browse_artists() == []
    assert await database.get_browse_albums() == []


async def test_browse_index_compound_ids_survive(db):
    # Machine-prefixed compound ids (with ':') round-trip intact.
    await database.set_browse_index(
        [_artist_row("machineB:42", "Björk", "björk")],
        [_album_row("machineB:43", "Homogenic", "homogenic", "Björk", "björk")],
    )
    assert (await database.get_browse_artist_by_id("machineB:42"))["title"] == "Björk"
    rows = await database.get_browse_albums_for_artist("björk")
    assert rows[0]["album_id"] == "machineB:43"


async def test_browse_index_added_at_round_trips(db):
    """Recently Added plan U2: added_at persists through set/get; None allowed."""
    albums = [
        _album_row("A:10", "Kid A", "kid a", "Radiohead", "radiohead",
                   added_at=1700000000),
        _album_row("A:11", "Untitled", "untitled", "X", "x"),  # no added_at → None
    ]
    await database.set_browse_index([], albums)
    got = {r["album_id"]: r for r in await database.get_browse_albums()}
    assert got["A:10"]["added_at"] == 1700000000
    assert got["A:11"]["added_at"] is None


async def test_browse_album_index_added_at_migration(db):
    """U2: a browse_album_index predating added_at gains the column on migrate
    without dropping rows (mirrors the plex_servers.owned precedent)."""
    conn = database._conn()
    await conn.execute("DROP TABLE browse_album_index")
    await conn.execute(
        "CREATE TABLE browse_album_index (album_id TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " title_base TEXT NOT NULL, artist TEXT NOT NULL, artist_base_key TEXT NOT NULL,"
        " year INTEGER, thumb TEXT, subtype TEXT, server_name TEXT, section_key TEXT)"
    )
    await conn.execute(
        "INSERT INTO browse_album_index (album_id,title,title_base,artist,artist_base_key)"
        " VALUES ('A:1','T','t','Ar','ar')"
    )
    await conn.commit()
    await database._migrate_columns()
    await conn.commit()
    async with conn.execute("PRAGMA table_info(browse_album_index)") as cur:
        cols = {row["name"] async for row in cur}
    assert "added_at" in cols
    rows = await database.get_browse_albums()
    assert len(rows) == 1 and rows[0]["added_at"] is None


async def test_catalog_track_popularity_migration(db):
    """A catalog_track predating popularity gains the column on migrate; old
    rows read as no popularity until the next scan."""
    conn = database._conn()
    await conn.execute("DROP TABLE catalog_track")
    await conn.execute(
        "CREATE TABLE catalog_track (identity TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " title_base TEXT NOT NULL, artist TEXT NOT NULL, artist_base_key TEXT NOT NULL,"
        " album TEXT, album_identity TEXT, album_artist TEXT, duration_ms INTEGER,"
        " disc_number INTEGER, track_number INTEGER, genre TEXT, year INTEGER, thumb TEXT)"
    )
    await conn.execute(
        "INSERT INTO catalog_track (identity,title,title_base,artist,artist_base_key)"
        " VALUES ('t1','Glasshouse','glasshouse','Act','act')"
    )
    await conn.commit()
    await database._migrate_columns()
    await conn.commit()
    async with conn.execute("SELECT popularity FROM catalog_track") as cur:
        assert [row["popularity"] async for row in cur] == [None]


async def test_browse_index_track_count_round_trips(db):
    """Same-title plan U2: track_count persists through set/get; None allowed."""
    albums = [
        _album_row("A:10", "Loveless", "loveless", "My Bloody Valentine",
                   "my bloody valentine", track_count=11),
        _album_row("A:11", "Untitled", "untitled", "X", "x"),  # no count → None
    ]
    await database.set_browse_index([], albums)
    got = {r["album_id"]: r for r in await database.get_browse_albums()}
    assert got["A:10"]["track_count"] == 11
    assert got["A:11"]["track_count"] is None


async def test_browse_album_index_track_count_migration(db):
    """U2: an index predating track_count gains the column on migrate without
    dropping rows."""
    conn = database._conn()
    await conn.execute("DROP TABLE browse_album_index")
    await conn.execute(
        "CREATE TABLE browse_album_index (album_id TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " title_base TEXT NOT NULL, artist TEXT NOT NULL, artist_base_key TEXT NOT NULL,"
        " year INTEGER, thumb TEXT, subtype TEXT, added_at INTEGER, server_name TEXT,"
        " section_key TEXT)"
    )
    await conn.execute(
        "INSERT INTO browse_album_index (album_id,title,title_base,artist,artist_base_key)"
        " VALUES ('A:1','T','t','Ar','ar')"
    )
    await conn.commit()
    await database._migrate_columns()
    await conn.commit()
    async with conn.execute("PRAGMA table_info(browse_album_index)") as cur:
        cols = {row["name"] async for row in cur}
    assert "track_count" in cols
    rows = await database.get_browse_albums()
    assert len(rows) == 1 and rows[0]["track_count"] is None


async def test_browse_index_tables_created(db):
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cur:
            names = {row[0] async for row in cur}
    assert {"browse_artist_index", "browse_album_index"} <= names


# ── track ratings + tags (2026-06-26 track-ratings-and-tags plan U1) ─────────

async def test_ratings_tags_tables_created(db):
    import aiosqlite
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cur:
            names = {row[0] async for row in cur}
    assert {"track_ratings", "track_tags"} <= names


async def test_rating_set_get_overwrite(db):
    assert await database.get_rating("t1") is None          # unrated by default
    await database.set_rating("t1", 4)
    assert await database.get_rating("t1") == 4
    await database.set_rating("t1", 2)                       # re-rate overwrites
    assert await database.get_rating("t1") == 2


async def test_rating_zero_clears(db):
    await database.set_rating("t1", 5)
    await database.set_rating("t1", 0)                       # 0 == clear, no zero state
    assert await database.get_rating("t1") is None


async def test_rating_clamped_to_five(db):
    await database.set_rating("t1", 9)
    assert await database.get_rating("t1") == 5


async def test_get_ratings_batch(db):
    await database.set_rating("t1", 3)
    await database.set_rating("t2", 5)
    assert await database.get_ratings(["t1", "t2", "t3"]) == {"t1": 3, "t2": 5}
    assert await database.get_ratings([]) == {}


async def test_tags_normalize_trim_dedupe_dropempty(db):
    stored = await database.set_tags("t1", ["  Fun ", "fun", "", "FUN", "Chill"])
    assert stored == ["Fun", "Chill"]                       # trim + case-insensitive dedupe + drop empty
    assert await database.get_tags("t1") == ["Fun", "Chill"]


async def test_tags_caps(db):
    stored = await database.set_tags("t1", ["x" * 60])
    assert stored == ["x" * database.TAG_MAX_LEN]           # per-tag length cap
    stored = await database.set_tags("t2", [f"tag{i}" for i in range(20)])
    assert len(stored) == database.TAGS_MAX_PER_TRACK       # per-track count cap


async def test_tags_empty_deletes_row(db):
    await database.set_tags("t1", ["a"])
    assert await database.get_tags("t1") == ["a"]
    await database.set_tags("t1", [])
    assert await database.get_tags("t1") == []


async def test_get_tags_bulk(db):
    await database.set_tags("t1", ["a", "b"])
    await database.set_tags("t2", ["c"])
    assert await database.get_tags_bulk(["t1", "t2", "t3"]) == {"t1": ["a", "b"], "t2": ["c"]}
    assert await database.get_tags_bulk([]) == {}


async def test_top_rated_ordering_and_rated_only(db):
    await database.set_rating("t1", 5)
    await database.set_rating("t2", 5)
    await database.set_rating("t3", 3)
    for _ in range(3):
        await database.increment_play_count("track", "t2")
    await database.increment_play_count("track", "t1")
    rows = await database.get_top_rated_tracks()
    # rating DESC, then play_count DESC: t2 (5★/3), t1 (5★/1), t3 (3★/0)
    assert [r["track_id"] for r in rows] == ["t2", "t1", "t3"]
    assert rows[0]["stars"] == 5 and rows[0]["play_count"] == 3


async def test_top_rated_excludes_unrated(db):
    assert await database.get_top_rated_tracks() == []
    await database.increment_play_count("track", "t9")      # played but never rated
    assert await database.get_top_rated_tracks() == []


async def test_top_rated_metadata_backfill_shape(db):
    await database.set_rating("t1", 4)
    rows = await database.get_top_rated_tracks()
    assert rows[0]["metadata"] is None                      # uncaptured → endpoint backfills
    await database.set_play_track_meta("t1", {"track_id": "t1", "title": "Song"})
    rows = await database.get_top_rated_tracks()
    assert rows[0]["metadata"]["title"] == "Song"


async def test_guest_visibility_defaults_off(db):
    assert await database.get_ratings_visible_to_guests() is False
    assert await database.get_tags_visible_to_guests() is False
    await database.set_setting("ratings_visible_to_guests", "1")
    assert await database.get_ratings_visible_to_guests() is True


async def test_browse_facets_default_on(db):
    facets = await database.get_browse_facets()
    assert set(facets) == {"genre", "years", "mostplayed", "recentlyadded",
                           "highestrated", "playlist", "radio"}
    # The catalogue facets and the Playlist tab are on by default; Radio is the
    # exception — it is opt-in, so guests do not see it until an admin turns it on.
    assert all(v for k, v in facets.items() if k != "radio")
    assert facets["playlist"] is True
    assert facets["radio"] is False
    await database.set_setting("facet_playlist", "0")
    assert (await database.get_browse_facets())["playlist"] is False
    await database.set_setting("facet_years", "0")
    assert (await database.get_browse_facets())["years"] is False
    await database.set_setting("facet_radio", "1")
    assert (await database.get_browse_facets())["radio"] is True


# ── U17: credential at-rest hardening (R24) ──────────────────────────────────

async def test_plex_servers_token_round_trips_and_sealed_at_rest(db):
    from pathlib import Path
    import aiosqlite
    from app.sources import secrets
    await database.reconcile_plex_servers([{
        "machine_id": "m1", "server_url": "http://x", "name": "Home", "owner": "me",
        "token": "PLEX-SECRET-XYZ", "client_id": "c1", "owned": 1}], mark_missing=True)
    # get_* opens the token back to plaintext for provider use.
    got = await database.get_plex_servers()
    assert got[0]["token"] == "PLEX-SECRET-XYZ"
    # The raw DB bytes never contain the plaintext token (sealed at rest, R24).
    assert b"PLEX-SECRET-XYZ" not in Path(db.db_path).read_bytes()
    # And the stored column is in sealed form.
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute("SELECT token FROM plex_servers WHERE machine_id='m1'") as cur:
            stored = (await cur.fetchone())[0]
    assert secrets.is_sealed(stored)


async def test_plex_config_token_round_trips_and_sealed(db):
    import aiosqlite
    from app.sources import secrets
    await database.set_plex_config("http://x", "CONFIG-TOKEN-9", "client-9")
    cfg = await database.get_plex_config()
    assert cfg["token"] == "CONFIG-TOKEN-9"
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute("SELECT token FROM plex_config WHERE id=1") as cur:
            stored = (await cur.fetchone())[0]
    assert secrets.is_sealed(stored) and "CONFIG-TOKEN-9" not in stored


async def test_jellyfin_token_round_trips_and_sealed(db):
    import aiosqlite
    from app.sources import secrets
    await database.save_jellyfin_source("jf-1", "http://jf", "Den", "JF-TOKEN-77", "u1", "dev1")
    got = await database.get_jellyfin_sources()
    assert got[0]["token"] == "JF-TOKEN-77"
    async with aiosqlite.connect(db.db_path) as conn:
        async with conn.execute("SELECT token FROM jellyfin_sources WHERE source_id='jf-1'") as cur:
            stored = (await cur.fetchone())[0]
    assert secrets.is_sealed(stored) and "JF-TOKEN-77" not in stored


async def test_plaintext_tokens_migrated_to_sealed_on_upgrade(db):
    from app.sources import secrets
    conn = database._conn()
    # Simulate a pre-U17 row: a plaintext token written directly (bypassing seal).
    await conn.execute(
        "INSERT INTO plex_servers (machine_id, server_url, name, owner, token, client_id, owned) "
        "VALUES ('m9','http://x','Home','me','LEGACY-PLAINTEXT','c1',1)")
    await conn.commit()
    await database._migrate_seal_credentials()
    await conn.commit()
    async with conn.execute("SELECT token FROM plex_servers WHERE machine_id='m9'") as cur:
        stored = (await cur.fetchone())[0]
    assert secrets.is_sealed(stored)  # re-sealed on upgrade
    got = {s["machine_id"]: s for s in await database.get_plex_servers()}
    assert got["m9"]["token"] == "LEGACY-PLAINTEXT"  # still authenticates (opens back)


async def test_seal_migration_is_idempotent(db):
    await database.reconcile_plex_servers([{
        "machine_id": "m1", "server_url": "http://x", "name": "Home", "owner": "me",
        "token": "TOK", "client_id": "c1", "owned": 1}], mark_missing=True)
    conn = database._conn()
    async with conn.execute("SELECT token FROM plex_servers WHERE machine_id='m1'") as cur:
        first = (await cur.fetchone())[0]
    await database._migrate_seal_credentials()  # already sealed → must not double-seal
    await conn.commit()
    async with conn.execute("SELECT token FROM plex_servers WHERE machine_id='m1'") as cur:
        second = (await cur.fetchone())[0]
    assert first == second  # unchanged
    assert (await database.get_plex_servers())[0]["token"] == "TOK"


# ── U2: prepared browse answer storage ──────────────────────────────────────
#
# Stores the exact bytes a guest receives, keyed by (facet, serving path).
# Three properties are deliberate and tested here rather than assumed:
#
# * **Upsert, never delete-then-insert.** There is no window in which the
#   prior bytes are gone, so a failed or partial build leaves the previous
#   answer serving. The alternative -- installing an empty answer -- is how a
#   derived table in this repo once emptied itself while reporting success.
# * **Per-facet and per-path by construction.** Writing artists cannot disturb
#   a good albums row, and a serving-path flip (which happens on source
#   reachability, not operator action) does not evict the other path's bytes.
# * **The writer holds the shared write lock.** aiosqlite serializes
#   statements on the one shared connection and an unlocked explicit BEGIN is
#   a deterministic, silent collision -- the fresh-install-audit failure.


async def test_prepared_browse_round_trips_per_facet_and_path(db):
    await database.set_prepared_browse("albums", "native", "sig-a", b"gz-a", 3000)
    await database.set_prepared_browse("artists", "native", "sig-b", b"gz-b", 900)

    alb = await database.get_prepared_browse("albums", "native")
    art = await database.get_prepared_browse("artists", "native")
    assert (alb["signature"], alb["body_gzip"], alb["raw_len"]) == ("sig-a", b"gz-a", 3000)
    assert (art["signature"], art["body_gzip"], art["raw_len"]) == ("sig-b", b"gz-b", 900)
    assert alb["built_at"]


async def test_prepared_browse_missing_row_returns_none(db):
    assert await database.get_prepared_browse("albums", "native") is None


async def test_writing_one_facet_leaves_the_other_intact(db):
    await database.set_prepared_browse("albums", "native", "sig-a", b"gz-a", 1)
    await database.set_prepared_browse("artists", "native", "sig-b", b"gz-b", 1)
    await database.set_prepared_browse("albums", "native", "sig-a2", b"gz-a2", 2)

    assert (await database.get_prepared_browse("artists", "native"))["signature"] == "sig-b"
    assert (await database.get_prepared_browse("albums", "native"))["signature"] == "sig-a2"


async def test_serving_paths_do_not_evict_each_other(db):
    """A non-Plex source being briefly unreachable flips the serving path with
    no operator action. A single-key table would throw away the warm answer on
    every flip and the install might never hold one."""
    await database.set_prepared_browse("albums", "native", "sig-n", b"gz-n", 1)
    await database.set_prepared_browse("albums", "catalog", "sig-c", b"gz-c", 1)
    assert (await database.get_prepared_browse("albums", "native"))["signature"] == "sig-n"
    assert (await database.get_prepared_browse("albums", "catalog"))["signature"] == "sig-c"


async def test_a_failed_write_leaves_the_previous_answer_serving(db):
    """Asserted on the stored bytes, not on a return code."""
    await database.set_prepared_browse("albums", "native", "good", b"good-bytes", 10)

    # A body the driver cannot bind forces the write to fail inside the
    # transaction, after BEGIN.
    with pytest.raises(Exception):
        await database.set_prepared_browse("albums", "native", "bad",
                                           object(), 11)  # type: ignore[arg-type]

    row = await database.get_prepared_browse("albums", "native")
    assert (row["signature"], row["body_gzip"]) == ("good", b"good-bytes")


async def test_failed_write_does_not_leave_a_transaction_open(db):
    """The collision this repo has already paid for: a writer that fails after
    BEGIN without rolling back leaves the next explicit BEGIN raising
    "cannot start a transaction within a transaction" on the shared
    connection."""
    with pytest.raises(Exception):
        await database.set_prepared_browse("albums", "native", "bad", object(), 1)  # type: ignore[arg-type]
    # The very next locked writer must still work.
    await database.set_prepared_browse("albums", "native", "after", b"x", 1)
    assert (await database.get_prepared_browse("albums", "native"))["signature"] == "after"


async def test_concurrent_writers_do_not_collide(db):
    """Gathered writers are the shape that produced "cannot start a
    transaction within a transaction" on this connection before the lock
    invariant existed."""
    import asyncio
    await asyncio.gather(*[
        database.set_prepared_browse(f, p, f"sig-{f}-{p}", b"gz", 1)
        for f in ("albums", "artists") for p in ("native", "catalog")
    ])
    for f in ("albums", "artists"):
        for p in ("native", "catalog"):
            row = await database.get_prepared_browse(f, p)
            assert row["signature"] == f"sig-{f}-{p}"


async def test_a_realistic_body_round_trips_without_truncation(db):
    """~307 KB is the measured compressed size of the real albums payload."""
    import gzip
    body = gzip.compress(b"x" * 3_000_000, compresslevel=6, mtime=0)
    await database.set_prepared_browse("albums", "native", "sig", body, 3_000_000)
    row = await database.get_prepared_browse("albums", "native")
    assert row["body_gzip"] == body
    assert gzip.decompress(row["body_gzip"]) == b"x" * 3_000_000
    assert row["raw_len"] == 3_000_000


async def test_clear_prepared_browse_reports_what_it_dropped(db):
    await database.set_prepared_browse("albums", "native", "a", b"x", 1)
    await database.set_prepared_browse("artists", "native", "b", b"y", 1)
    assert await database.clear_prepared_browse() == 2
    assert await database.get_prepared_browse("albums", "native") is None
    assert await database.clear_prepared_browse() == 0


async def test_write_does_not_block_a_reader_for_long(db):
    """The connection, not the lock, is the scarce resource.

    aiosqlite serializes statements per connection, so a multi-megabyte write
    stalls readers too -- which is why only the compressed copy is stored. This
    records the reader's added latency with a write in flight rather than
    asserting a lock-hold duration, and is generous enough not to be a
    flaky timing test: it fails only if a realistic write starves a reader for
    most of a second.
    """
    import asyncio
    import gzip
    import time

    body = gzip.compress(b"y" * 3_000_000, compresslevel=6, mtime=0)
    await database.set_prepared_browse("albums", "native", "warm", body, 3_000_000)

    writer = asyncio.create_task(
        database.set_prepared_browse("albums", "native", "hot", body, 3_000_000))
    await asyncio.sleep(0)                      # let the writer start
    t0 = time.perf_counter()
    await database.get_prepared_browse("artists", "native")
    reader_s = time.perf_counter() - t0
    await writer

    assert reader_s < 1.0, (
        "a reader waited %.3fs behind one prepared-answer write; the stored "
        "copy is meant to be small enough that this stays short" % reader_s)


_BEGIN_COLLIDE_GRACE = 0.08

# ── transaction-collision window (2026-10-21 soak finding) ──────────────────
#
# The soak hit `cannot start a transaction within a transaction` on
# POST /admin/browse/prepared/rebuild -> 500, once in 25 minutes of concurrent
# playback. Holding _write_tx_lock is necessary but not sufficient: an
# UNLOCKED implicit writer can have a transaction open across its own
# execute->commit await, and a locked BEGIN IMMEDIATE then nests anyway.
#
# The fix has two halves and they must be tested SEPARATELY, because the
# retry masks the lock. A plain "run them concurrently and assert no error"
# test passes whether or not the play-count writers hold the lock -- the retry
# would absorb the collision -- so such a test is vacuous for the lock half.


async def _open_implicit_transaction(conn):
    """Leave a transaction open the way an unlocked writer does.

    A DML statement in aiosqlite's default isolation mode opens a transaction
    that stays open until commit/rollback. This is the window.
    """
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES ('collision-probe', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value")


async def test_prepared_write_retries_through_a_foreign_open_transaction(db):
    """The retry half. A prepared write that collides must still land."""
    conn = database._conn()
    await _open_implicit_transaction(conn)

    task = asyncio.create_task(
        database.set_prepared_browse("albums", "native", "sig-retry", b"gz", 7))
    # Let it collide at least once before the window closes.
    await asyncio.sleep(_BEGIN_COLLIDE_GRACE)
    await conn.commit()
    await task                      # must not raise

    got = await database.get_prepared_browse("albums", "native")
    assert got is not None and got["signature"] == "sig-retry", (
        "the prepared write did not land after retrying through a collision")


async def test_clear_prepared_retries_through_a_foreign_open_transaction(db):
    """The operator-facing path -- this is the one that answered 500."""
    await database.set_prepared_browse("albums", "native", "sig-x", b"gz", 7)
    conn = database._conn()
    await _open_implicit_transaction(conn)

    task = asyncio.create_task(database.clear_prepared_browse())
    await asyncio.sleep(_BEGIN_COLLIDE_GRACE)
    await conn.commit()
    dropped = await task            # must not raise

    assert dropped == 1
    assert await database.get_prepared_browse("albums", "native") is None


async def test_begin_immediate_gives_up_rather_than_hanging(db):
    """Bounded, and loud. An unbounded retry while holding the write lock
    would turn a visible 500 into a stall, and this project has already
    burned a core once on an unbounded retry loop."""
    conn = database._conn()
    await _open_implicit_transaction(conn)
    try:
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            await database.set_prepared_browse("albums", "native", "s", b"g", 1)
    finally:
        await conn.rollback()


async def test_begin_immediate_is_bounded_in_time(db):
    """The retry budget must stay small enough that a caller fails fast."""
    total = sum(database._BEGIN_BACKOFF_S * (i + 1)
                for i in range(database._BEGIN_RETRIES - 1))
    assert total < 1.0, (
        "the BEGIN retry budget is %.2fs; it is held under _write_tx_lock, so "
        "a long budget stalls every other writer" % total)


async def test_play_count_writers_hold_the_write_lock(db):
    """The lock half, isolated from the retry.

    Instruments the lock itself rather than racing, because a race-based test
    would be absorbed by the retry and pass either way. Mutation-checked:
    removing `async with _write_tx_lock` from either writer fails this.
    """
    acquired = []
    real = database._write_tx_lock

    class Tracking:
        async def __aenter__(self):
            acquired.append(True)
            return await real.__aenter__()

        async def __aexit__(self, *a):
            return await real.__aexit__(*a)

    database._write_tx_lock = Tracking()
    try:
        await database.increment_play_count("track", "t-lock")
        assert acquired, "increment_play_count did not take _write_tx_lock"
        acquired.clear()
        await database.decrement_play_count("track", "t-lock")
        assert acquired, "decrement_play_count did not take _write_tx_lock"
    finally:
        database._write_tx_lock = real


async def test_concurrent_play_counts_and_prepared_writes_all_succeed(db):
    """End-to-end shape of the soak failure, as a regression guard.

    state.py fires three increment_play_count tasks per track start; the
    prepared answer writes on every library or policy change. This runs both
    at once. It passes with either half of the fix in place, which is exactly
    why the two tests above exist -- this one proves the combination works,
    not which half is doing the work.
    """
    async def bump(i):
        await database.increment_play_count("track", "t%d" % (i % 4))

    async def store(i):
        await database.set_prepared_browse(
            "albums", "native", "sig-%d" % i, b"gz", 10 + i)

    await asyncio.gather(*([bump(i) for i in range(24)]
                           + [store(i) for i in range(8)]))

    got = await database.get_prepared_browse("albums", "native")
    assert got is not None, "no prepared row survived the concurrent run"


# ── closing the two gaps fe217df left (2026-10-21) ─────────────────────────
#
# fe217df locked the three increment_play_count tasks and gave the two prepared
# writers a bounded retry. Verifying it afterwards found two gaps, and nothing
# in the suite covered either:
#
#   1. record_play fires FOUR concurrent tasks per track start. The fourth,
#      set_play_track_meta, was still an unlocked implicit writer -- the exact
#      shape increment_play_count had before the fix -- so the per-track-start
#      window was covered by the retry alone.
#   2. The retry is only reachable via _begin_immediate, and only the two
#      prepared writers called it. Five other locked explicit-BEGIN writers
#      issued a bare BEGIN and raised on first collision. set_browse_index was
#      the dangerous one: every library refresh, and a silent failure mode.
#
# The structural test below is the load-bearing one. The behavioural tests
# prove today's writers retry; the structural test is what stops the NEXT
# writer from reintroducing the gap.


async def test_per_track_start_writers_all_hold_the_write_lock(db):
    """All FOUR tasks state.record_play fires per track start must be locked.

    Locking three of four leaves the window open and covered only by the
    retry, which is best-effort. Mutation-checked: unlocking any one of these
    fails this test.
    """
    acquired = []
    real = database._write_tx_lock

    class Tracking:
        async def __aenter__(self):
            acquired.append(True)
            return await real.__aenter__()

        async def __aexit__(self, *a):
            return await real.__aexit__(*a)

    database._write_tx_lock = Tracking()
    try:
        for label, call in (
            ("increment_play_count",
             lambda: database.increment_play_count("track", "t-4")),
            ("decrement_play_count",
             lambda: database.decrement_play_count("track", "t-4")),
            ("set_play_track_meta",
             lambda: database.set_play_track_meta("t-4", {"title": "x"})),
        ):
            acquired.clear()
            await call()
            assert acquired, "%s did not take _write_tx_lock" % label
    finally:
        database._write_tx_lock = real


def test_every_explicit_begin_goes_through_the_retry_helper():
    """No explicit BEGIN may bypass _begin_immediate.

    Derived rather than hand-listed, so a writer added later cannot quietly
    reintroduce the gap. Five writers were bypassing the helper until
    2026-10-21 (save_plex_servers, set_genre_cache, set_credit_cache,
    set_browse_index, catalog/store.replace_catalog), and set_browse_index
    runs on every library refresh with a silent failure mode.

    Scope is decided by the ENCLOSING FUNCTION, via AST -- not by proximity.
    A first version of this test looked backwards a fixed number of characters
    for the string `_begin_immediate` and was therefore fooled by an unrelated
    call a few lines above the offending BEGIN: it passed under mutation. A
    structural guard that can be defeated by where code happens to sit is not
    a guard.
    """
    import ast
    import pathlib

    root = pathlib.Path(database.__file__).resolve().parent
    offenders = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                if not (isinstance(f, ast.Attribute) and f.attr == "execute"):
                    continue
                if not node.args:
                    continue
                a0 = node.args[0]
                if not (isinstance(a0, ast.Constant)
                        and isinstance(a0.value, str)
                        and a0.value.upper().startswith("BEGIN")):
                    continue
                # The helper's own BEGIN is the single legitimate occurrence.
                if fn.name == "_begin_immediate":
                    continue
                offenders.append("%s:%d in %s()"
                                 % (path.relative_to(root.parent),
                                    node.lineno, fn.name))

    assert offenders == [], (
        "these sites issue an explicit BEGIN without the retry helper, so they "
        "raise on the first collision with an unlocked implicit writer: %s"
        % offenders)


async def test_set_browse_index_retries_through_a_foreign_open_transaction(db):
    """The highest-risk bypass: a library refresh, and a silent failure mode.

    Before 2026-10-21 this raised on the first collision, failing a refresh and
    leaving stale browse data with the suite green.
    """
    conn = database._conn()
    await _open_implicit_transaction(conn)

    albums = [_album_row("A:10", "OK Computer", "ok computer", "Radiohead",
                         "radiohead", year=1997)]
    task = asyncio.create_task(database.set_browse_index([], albums))
    await asyncio.sleep(_BEGIN_COLLIDE_GRACE)
    await conn.commit()
    await task                      # must not raise

    rows = await database.get_browse_albums()
    assert [r["title"] for r in rows] == ["OK Computer"], (
        "the browse-index refresh did not land after retrying a collision")


async def test_set_genre_cache_retries_through_a_foreign_open_transaction(db):
    """Representative of the remaining promoted writers."""
    conn = database._conn()
    await _open_implicit_transaction(conn)

    task = asyncio.create_task(
        database.set_genre_cache([{"name": "Jazz", "count": 3}]))
    await asyncio.sleep(_BEGIN_COLLIDE_GRACE)
    await conn.commit()
    await task                      # must not raise

    got = await database.get_genre_cache()
    assert [(g["name"], g["count"]) for g in got] == [("Jazz", 3)]


# ── Plex source health (2026-11-21 plan U1): status columns, reconcile, ──────
# seen set, tombstones, account token, chokepoint exclusion.

def _health_row(machine_id, name="Srv", **extra):
    row = {
        "machine_id": machine_id, "server_url": f"http://{machine_id}.example:32400",
        "name": name, "owner": "admin", "token": f"tok-{machine_id}",
        "client_id": "cid", "owned": 1,
    }
    row.update(extra)
    return row


async def _raw_rows(table="plex_servers"):
    async with database._conn().execute(f"SELECT * FROM {table}") as cur:
        return {r[0]: dict(r) async for r in cur}


async def test_health_columns_added_to_legacy_db_once(tmp_settings):
    """Pre-existing plex_servers gains status/status_checked_at/missing_since
    exactly once; a second init is a no-op (idempotent guarded ALTER)."""
    import aiosqlite
    async with aiosqlite.connect(tmp_settings.db_path) as conn:
        await conn.execute(
            "CREATE TABLE plex_servers ("
            "machine_id TEXT PRIMARY KEY, server_url TEXT NOT NULL, "
            "name TEXT NOT NULL, owner TEXT NOT NULL, token TEXT NOT NULL, "
            "client_id TEXT NOT NULL, owned INTEGER)"
        )
        await conn.execute(
            "INSERT INTO plex_servers VALUES ('m1','http://x','Home','me','T','c1',1)")
        await conn.commit()
    await database.init_db()
    try:
        await database.init_db()  # second run must not raise "duplicate column"
        rows = await _raw_rows()
        assert set(rows["m1"]) >= {"status", "status_checked_at", "missing_since"}
        assert rows["m1"]["status"] == "unknown"
        assert rows["m1"]["missing_since"] is None
        async with database._conn().execute(
            "SELECT name FROM sqlite_master WHERE type='table'") as cur:
            names = {r["name"] async for r in cur}
        assert {"plex_seen_libraries", "plex_removed_servers"} <= names
    finally:
        await database.close_db()


async def test_fresh_db_rejects_invalid_status(db):
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    with pytest.raises(sqlite3.IntegrityError):
        await database._conn().execute(
            "UPDATE plex_servers SET status = 'bogus' WHERE machine_id = 'm1'")


async def test_reconcile_marks_missing_then_returns_to_usable(db):
    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    rows = await _raw_rows()
    assert {r["status"] for r in rows.values()} == {"usable"}
    assert all(r["status_checked_at"] for r in rows.values())

    # Second reconcile: only m1 listed, with a rotated token.
    await database.reconcile_plex_servers(
        [_health_row("m1", token="tok-m1-new")], mark_missing=True)
    rows = await _raw_rows()
    assert set(rows) == {"m1", "m2"}  # never deletes
    assert rows["m1"]["status"] == "usable" and rows["m1"]["missing_since"] is None
    assert rows["m2"]["status"] == "no_longer_shared"
    assert rows["m2"]["missing_since"] is not None
    first_missing = rows["m2"]["missing_since"]
    opened = {r["machine_id"]: r["token"]
              for r in await database.get_plex_servers(include_vanished=True)}
    assert opened["m1"] == "tok-m1-new"  # re-sealed
    from app.sources import secrets
    assert secrets.is_sealed(rows["m1"]["token"])

    # Still missing on a third pass: missing_since is set once, not bumped.
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    assert (await _raw_rows())["m2"]["missing_since"] == first_missing

    # Fourth pass lists both: m2 returns to usable, missing_since cleared.
    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    rows = await _raw_rows()
    assert rows["m2"]["status"] == "usable" and rows["m2"]["missing_since"] is None


async def test_reconcile_returns_structured_diff(db):
    r = await database.reconcile_plex_servers([_health_row("m1"), _health_row("m2")],
                                              mark_missing=True)
    assert sorted(r["added"]) == ["m1", "m2"] and r["vanished"] == [] and r["returned"] == []
    r = await database.reconcile_plex_servers([_health_row("m1", token="n")],
                                              mark_missing=True)
    assert r["vanished"] == ["m2"] and r["changed_tokens"] == ["m1"] and r["added"] == []
    r = await database.reconcile_plex_servers([_health_row("m1", token="n"), _health_row("m2")],
                                              mark_missing=True)
    assert r["returned"] == ["m2"] and r["changed_tokens"] == []  # same token back
    for key in ("added", "returned", "vanished", "changed_tokens"):
        assert all("tok" not in str(v) for v in r[key])  # no token values leak


async def test_reconcile_mark_missing_false_touches_only_supplied(db):
    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    before = (await _raw_rows())["m2"]
    await database.reconcile_plex_servers([_health_row("m1", name="Renamed")],
                                          mark_missing=False)
    rows = await _raw_rows()
    assert rows["m2"] == before
    assert rows["m1"]["name"] == "Renamed"


async def test_reconcile_supplied_status_override_and_url_kept(db):
    """A resource with no usable address is upserted with the saved URL kept and
    status 'unreachable', never marked missing (KTD2)."""
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    await database.reconcile_plex_servers(
        [_health_row("m1", server_url="", status="unreachable")], mark_missing=True)
    row = (await _raw_rows())["m1"]
    assert row["server_url"] == "http://m1.example:32400"
    assert row["status"] == "unreachable" and row["missing_since"] is None


async def test_reconcile_empty_name_keeps_saved_and_tombstone_skipped(db):
    await database.reconcile_plex_servers(
        [_health_row("m1", name="Keep Me", owner="orig")], mark_missing=True)
    await database.reconcile_plex_servers(
        [_health_row("m1", name="", owner="")], mark_missing=True)
    row = (await _raw_rows())["m1"]
    assert row["name"] == "Keep Me" and row["owner"] == "orig"

    await database.delete_plex_server("m1")
    assert await database.get_plex_tombstones() == ["m1"]
    r = await database.reconcile_plex_servers([_health_row("m1"), _health_row("m2")],
                                              mark_missing=True)
    assert set(await _raw_rows()) == {"m2"}
    assert r["added"] == ["m2"]
    # Invariant: tombstones and servers are disjoint.
    assert not (set(await database.get_plex_tombstones()) & set(await _raw_rows()))
    await database.clear_plex_tombstones()
    assert await database.get_plex_tombstones() == []


async def test_set_plex_server_status_maintains_missing_since_invariant(db):
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    await database.set_plex_server_status("m1", "token_rejected")
    row = (await _raw_rows())["m1"]
    assert row["status"] == "token_rejected" and row["missing_since"] is None
    assert row["status_checked_at"]
    await database.set_plex_server_status("m1", "no_longer_shared")
    row = (await _raw_rows())["m1"]
    assert row["missing_since"] is not None
    await database.set_plex_server_status("m1", "usable")
    row = (await _raw_rows())["m1"]
    assert row["status"] == "usable" and row["missing_since"] is None
    with pytest.raises(ValueError):
        await database.set_plex_server_status("m1", "bogus")


async def test_get_plex_servers_hides_vanished_and_statuses_open_no_token(db, monkeypatch):
    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    assert [s["machine_id"] for s in await database.get_plex_servers()] == ["m1"]
    full = {s["machine_id"]: s for s in await database.get_plex_servers(include_vanished=True)}
    assert set(full) == {"m1", "m2"}
    assert full["m2"]["status"] == "no_longer_shared"

    from app.sources import secrets
    calls = []
    monkeypatch.setattr(secrets, "open_secret",
                        lambda v: calls.append(v) or v)
    statuses = await database.get_plex_server_statuses()
    assert statuses == {"m1": "usable", "m2": "no_longer_shared"}
    assert calls == []


async def test_effective_libraries_exclude_no_longer_shared_only(db, monkeypatch):
    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    await database.toggle_library("m1:1", "Music One", True)
    await database.toggle_library("m2:1", "Music Two", True)
    await database.toggle_library("3", "Legacy", True)          # prefix-less key
    await database.toggle_library("jf-abc:9", "Jelly", True)   # no server status

    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    keys = {r["section_key"] for r in await database.get_effective_enabled_libraries()}
    assert keys == {"m1:1", "3", "jf-abc:9"}
    # The enabled_libraries row itself is untouched.
    assert "m2:1" in {r["section_key"] for r in await database.get_enabled_libraries()}

    await database.reconcile_plex_servers(
        [_health_row("m1"), _health_row("m2")], mark_missing=True)
    keys = {r["section_key"] for r in await database.get_effective_enabled_libraries()}
    assert keys == {"m1:1", "m2:1", "3", "jf-abc:9"}

    # A status read error fails open (list unfiltered), like the veto branch.
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)

    async def boom():
        raise RuntimeError("db gone")
    monkeypatch.setattr(database, "get_plex_server_statuses", boom)
    keys = {r["section_key"] for r in await database.get_effective_enabled_libraries()}
    assert keys == {"m1:1", "m2:1", "3", "jf-abc:9"}


async def test_delete_plex_server_removes_everything_and_tombstones(db):
    await database.reconcile_plex_servers(
        [_health_row("m_1"), _health_row("m_10")], mark_missing=True)
    await database.toggle_library("m_1:1", "A", True)
    await database.toggle_library("m_10:1", "B", True)
    await database.add_plex_seen_libraries("m_1", ["1", "2"])
    await database.add_plex_seen_libraries("m_10", ["1"])
    await database.set_disabled_sources(["m_1", "m_10", "jf-x"])

    await database.delete_plex_server("m_1")

    assert set(await _raw_rows()) == {"m_10"}
    assert {r["section_key"] for r in await database.get_enabled_libraries()} == {"m_10:1"}
    assert await database.get_plex_seen_libraries("m_1") == []
    assert await database.get_plex_seen_libraries("m_10") == ["1"]
    assert await database.get_disabled_sources() == ["m_10", "jf-x"]
    assert await database.get_plex_tombstones() == ["m_1"]
    # Invariant: no library/seen row carries a tombstoned prefix.
    for r in await database.get_enabled_libraries():
        assert database.source_id_from_section_key(r["section_key"]) != "m_1"


async def test_delete_plex_server_is_all_or_nothing(db, monkeypatch):
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    await database.toggle_library("m1:1", "A", True)
    await database.set_disabled_sources(["m1"])
    conn = database._conn()
    real_exec = conn.execute

    def failing(sql, *a, **kw):
        if "plex_removed_servers" in sql and sql.lstrip().upper().startswith("INSERT"):
            raise RuntimeError("disk full")
        return real_exec(sql, *a, **kw)
    monkeypatch.setattr(conn, "execute", failing)
    with pytest.raises(RuntimeError):
        await database.delete_plex_server("m1")
    monkeypatch.undo()
    assert set(await _raw_rows()) == {"m1"}
    assert {r["section_key"] for r in await database.get_enabled_libraries()} == {"m1:1"}
    assert await database.get_disabled_sources() == ["m1"]
    assert await database.get_plex_tombstones() == []


async def test_seen_libraries_round_trip_and_idempotent(db):
    assert await database.get_plex_seen_libraries("m1") == []
    await database.add_plex_seen_libraries("m1", ["2", "1"])
    await database.add_plex_seen_libraries("m1", ["1", "3"])  # no dupes, no error
    assert await database.get_plex_seen_libraries("m1") == ["1", "2", "3"]
    assert await database.get_plex_seen_libraries("m2") == []


async def test_plex_account_token_sealed_round_trip_and_corrupt_reads_none(db):
    from pathlib import Path
    assert await database.get_plex_account_token() is None
    await database.set_plex_account_token("ACCOUNT-SECRET-123")
    assert await database.get_plex_account_token() == "ACCOUNT-SECRET-123"
    assert b"ACCOUNT-SECRET-123" not in Path(db.db_path).read_bytes()
    await database.set_setting("plex_account_token", "enc:fernet:garbage")
    assert await database.get_plex_account_token() is None
    await database.set_plex_account_token(None)
    assert await database.get_plex_account_token() is None


async def test_health_writers_hold_the_write_lock(db):
    acquired = []
    real = database._write_tx_lock

    class Tracking:
        async def __aenter__(self):
            acquired.append(True)
            return await real.__aenter__()

        async def __aexit__(self, *a):
            return await real.__aexit__(*a)

    database._write_tx_lock = Tracking()
    try:
        for label, call in (
            ("reconcile_plex_servers",
             lambda: database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)),
            # 2026-11-22 review #3: the single execute+commit writers too -- an
            # unlocked implicit transaction open across their await is what
            # nests into another task's BEGIN IMMEDIATE on the shared connection.
            ("set_plex_server_status",
             lambda: database.set_plex_server_status("m1", "token_rejected")),
            ("add_plex_seen_libraries",
             lambda: database.add_plex_seen_libraries("m1", ["m1:1"])),
            ("mark_plex_seen_baseline_pending",
             lambda: database.mark_plex_seen_baseline_pending(["m1"])),
            ("clear_plex_tombstones", database.clear_plex_tombstones),
            ("delete_plex_server", lambda: database.delete_plex_server("m1")),
        ):
            acquired.clear()
            await call()
            assert acquired, "%s did not take _write_tx_lock" % label
    finally:
        database._write_tx_lock = real


async def test_status_write_during_reconcile_waits_for_the_lock_and_reconcile_commits_whole(db):
    """2026-11-22 review #3: a fire-and-forget 401 status write issued while a
    reconcile holds ``_write_tx_lock`` must WAIT, not interleave with the open
    BEGIN IMMEDIATE block. Instrumented at ``_begin_immediate``: the status
    task is launched right after BEGIN and given several loop turns; it must
    still be pending when the reconcile commits, and both outcomes land --
    the reconcile's row set whole, then the status on top of it. Mutation
    checked: dropping the lock from set_plex_server_status fails the pending
    assertion (the status UPDATE rides inside the reconcile's transaction)."""
    await database.reconcile_plex_servers([_health_row("m1")], mark_missing=True)
    real_begin = database._begin_immediate
    launched = {}

    async def spying_begin(conn, what):
        await real_begin(conn, what)
        task = asyncio.ensure_future(database.set_plex_server_status("m1", "token_rejected"))
        launched["task"] = task
        for _ in range(5):
            await asyncio.sleep(0)
        launched["pending_after_begin"] = not task.done()

    database._begin_immediate = spying_begin
    try:
        result = await database.reconcile_plex_servers(
            [_health_row("m1", name="Renamed"), _health_row("m2")], mark_missing=True)
    finally:
        database._begin_immediate = real_begin
    assert launched["pending_after_begin"],         "set_plex_server_status ran inside the reconcile's open transaction"
    await launched["task"]
    rows = await _raw_rows()
    assert result["added"] == ["m2"]
    assert rows["m1"]["name"] == "Renamed" and rows["m2"]["status"] == "usable"
    assert rows["m1"]["status"] == "token_rejected"   # the waited write landed after


async def test_plex_status_migration_marks_pre_existing_servers_baseline_pending(db):
    """Source-health U1 + 2026-11-22 review #9: a server saved before the status
    columns existed gets a baseline marker, so its first usable probe records
    its libraries without enabling any; the marker is not a library and the
    first real key retires it."""
    conn = database._conn()
    await conn.execute("DROP TABLE plex_servers")
    await conn.execute(
        "CREATE TABLE plex_servers (machine_id TEXT PRIMARY KEY, server_url TEXT NOT NULL,"
        " name TEXT NOT NULL, owner TEXT NOT NULL, token TEXT NOT NULL,"
        " client_id TEXT NOT NULL, owned INTEGER)")
    await conn.execute(
        "INSERT INTO plex_servers (machine_id, server_url, name, owner, token, client_id, owned)"
        " VALUES ('old', 'https://old.example.invalid:32400', 'Old', 'me', 't', 'cid', 1)")
    await conn.commit()
    await database._migrate_columns()
    await conn.commit()

    assert await database.plex_seen_baseline_pending("old")
    assert await database.get_plex_seen_libraries("old") == []
    assert not await database.plex_seen_baseline_pending("new")

    await database.add_plex_seen_libraries("old", ["1", "2"])
    assert await database.get_plex_seen_libraries("old") == ["1", "2"]
    assert not await database.plex_seen_baseline_pending("old")
    # Idempotent: a second migration pass never re-marks a recorded server.
    await database._migrate_columns()
    assert not await database.plex_seen_baseline_pending("old")


# ── YouTube Data API key (sealed setting) ───────────────────────────────────────

async def test_youtube_key_round_trips_and_is_sealed_at_rest(db):
    from app.sources import secrets
    assert await database.get_youtube_api_key() is None
    assert await database.youtube_key_set() is False
    await database.set_youtube_api_key("AIzaFAKE-youtube-key-123")
    assert await database.get_youtube_api_key() == "AIzaFAKE-youtube-key-123"
    assert await database.youtube_key_set() is True
    stored = await database.get_setting("youtube_api_key")
    assert secrets.is_sealed(stored) and "AIzaFAKE-youtube-key-123" not in stored


async def test_clearing_the_youtube_key(db):
    await database.set_youtube_api_key("AIzaFAKE-youtube-key-123")
    await database.set_youtube_api_key(None)
    assert await database.get_youtube_api_key() is None
    assert await database.youtube_key_set() is False


async def test_an_unopenable_youtube_key_reads_as_no_key(db):
    from unittest.mock import patch
    await database.set_youtube_api_key("AIzaFAKE-youtube-key-123")
    with patch("app.sources.secrets.open_secret", return_value=""):
        assert await database.get_youtube_api_key() is None
        assert await database.youtube_key_set() is False
