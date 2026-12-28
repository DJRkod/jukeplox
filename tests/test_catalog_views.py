"""U8: catalog-backed browse/search (the universal floor) + the routing gate.

The catalog view builders return one merged, source-invisible entry per release
with holds-derived sources/stream keys; ``_catalog_active`` routes a single
native source (Plex) to its native pipeline and everything else to the catalog.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app import database, state
from app.api import guest
from app.catalog import store, views
from app.config import Settings
from app.sources.base import Capabilities


@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, secret_key="test")
    monkeypatch.setattr(database, "settings", s)
    return s


@pytest.fixture
async def db(tmp_settings):
    await database.init_db()
    yield tmp_settings
    await database.close_db()


async def _seed_two_source_album(db):
    """One artist, one album held by two sources, two tracks (each two holds)."""
    await store.replace_catalog(
        artists=[{"identity": "ar", "title": "Act", "base_key": "act"}],
        albums=[{"identity": "al", "title": "Rec", "title_base": "rec", "artist": "Act",
                 "artist_base_key": "act", "year": 2020, "track_count": 2}],
        tracks=[
            {"identity": "t1", "title": "Song One", "title_base": "song one", "artist": "Act",
             "artist_base_key": "act", "album": "Rec", "album_identity": "al",
             "duration_ms": 180000, "disc_number": 1, "track_number": 1},
            {"identity": "t2", "title": "Song Two", "title_base": "song two", "artist": "Act",
             "artist_base_key": "act", "album": "Rec", "album_identity": "al",
             "duration_ms": 200000, "disc_number": 1, "track_number": 2},
        ],
        holds=[
            {"entity_type": "album", "identity": "al", "source_id": "m1", "provider_local_key": "m1:al", "priority": 0, "server_name": "Plex"},
            {"entity_type": "album", "identity": "al", "source_id": "jelly", "provider_local_key": "jelly:al", "priority": 1, "server_name": "Jelly"},
            {"entity_type": "track", "identity": "t1", "source_id": "m1", "provider_local_key": "m1:p1", "priority": 0, "server_name": "Plex"},
            {"entity_type": "track", "identity": "t1", "source_id": "jelly", "provider_local_key": "jelly:p1", "priority": 1, "server_name": "Jelly"},
            {"entity_type": "track", "identity": "t2", "source_id": "m1", "provider_local_key": "m1:p2", "priority": 0, "server_name": "Plex"},
        ],
    )


# ── view builders ────────────────────────────────────────────────────────────

async def test_artists_and_albums_merged(db):
    await _seed_two_source_album(db)
    arts = await views.artists()
    assert [(a.id, a.title) for a in arts] == [("ar", "Act")]

    albs = await views.albums()
    assert len(albs) == 1  # one merged entry, not one per source
    assert albs[0].id == "al"
    # holds → priority-ordered sources for drill-in routing
    assert [s["server_name"] for s in albs[0].sources] == ["Plex", "Jelly"]
    assert [s["album_id"] for s in albs[0].sources] == ["m1:al", "jelly:al"]


async def test_album_tracks_carry_primary_hold_stream_key(db):
    await _seed_two_source_album(db)
    tracks = await views.album_tracks("al")
    assert [t.id for t in tracks] == ["t1", "t2"]
    # highest-priority hold supplies the resolvable stream key + server name
    assert tracks[0].stream_key == "m1:p1"
    assert tracks[0].server_name == "Plex"
    assert tracks[0].album_id == "al"  # links back to the merged album identity


async def test_artist_albums_by_base_key(db):
    await _seed_two_source_album(db)
    albs = await views.artist_albums("ar")
    assert [a.id for a in albs] == ["al"]


async def test_artist_songs_floor(db):
    await _seed_two_source_album(db)
    songs = await views.artist_songs("ar")
    assert {t.id for t in songs} == {"t1", "t2"}


async def test_artist_songs_includes_featured_tracks_via_albums(db):
    # ce-debug 2026-06-29 (Bug A): a track whose per-track artist differs from the
    # release artist ("Act feat. Guest") must still appear in the artist's All
    # Songs — it's on the artist's own release. The old by-track-artist_base_key
    # filter dropped it (and emptied All Songs entirely for a Various-Artists or
    # all-featured artist). All Songs now gathers via the artist's albums.
    await store.replace_catalog(
        artists=[{"identity": "ar", "title": "Act", "base_key": "act"}],
        albums=[{"identity": "al", "title": "Rec", "title_base": "rec", "artist": "Act",
                 "artist_base_key": "act", "year": 2020, "track_count": 2}],
        tracks=[
            {"identity": "t1", "title": "Solo", "title_base": "solo", "artist": "Act",
             "artist_base_key": "act", "album": "Rec", "album_identity": "al",
             "duration_ms": 180000, "disc_number": 1, "track_number": 1},
            {"identity": "t2", "title": "Collab", "title_base": "collab",
             "artist": "Act feat. Guest", "artist_base_key": "act feat. guest",
             "album": "Rec", "album_identity": "al",
             "duration_ms": 200000, "disc_number": 1, "track_number": 2},
        ],
        holds=[
            {"entity_type": "track", "identity": "t1", "source_id": "m1", "provider_local_key": "m1:p1", "priority": 0, "server_name": "Plex"},
            {"entity_type": "track", "identity": "t2", "source_id": "m1", "provider_local_key": "m1:p2", "priority": 0, "server_name": "Plex"},
        ],
    )
    songs = await views.artist_songs("ar")
    assert {t.id for t in songs} == {"t1", "t2"}  # feat track included via the album


async def test_search_matches_across_entities(db):
    await _seed_two_source_album(db)
    res = await views.search("song one")
    assert [t.id for t in res["tracks"]] == ["t1"]
    res2 = await views.search("rec")
    assert [a.id for a in res2["albums"]] == ["al"]
    res3 = await views.search("act")
    assert [a.id for a in res3["artists"]] == ["ar"]
    assert await views.search("   ") == {"tracks": [], "albums": [], "artists": [], "genres": []}


def _trk_row(identity, title, artist, album, album_identity, **kw):
    return {"identity": identity, "title": title, "title_base": title.lower(),
            "artist": artist, "artist_base_key": artist.lower(), "album": album,
            "album_identity": album_identity, "duration_ms": 200000,
            "disc_number": 1, "track_number": 1, "year": kw.get("year")}


async def test_search_ranks_tracks_by_tier_then_original_copy(db):
    """Catalog search orders exact titles first, then titles starting with the
    query, then a word match, then artist-only matches; each act's original
    copy leads its other copies."""
    await store.replace_catalog(
        artists=[],
        albums=[
            {"identity": "al-lp", "title": "The Long Descent", "title_base": "the long descent",
             "artist": "Vantablack Choir", "artist_base_key": "vantablack choir",
             "year": 1994, "track_count": 14},
            {"identity": "al-live", "title": "Live at the Foundry",
             "title_base": "live at the foundry", "artist": "Vantablack Choir",
             "artist_base_key": "vantablack choir", "year": 2002, "track_count": 16},
        ],
        tracks=[
            _trk_row("kids", "Morning", "Glasshouse Kids", "Wake", "al-x"),
            _trk_row("steps", "Glasshouse Steps", "Delta Rows", "Rows", "al-y"),
            _trk_row("vc-live", "Glasshouse", "Vantablack Choir", "Live at the Foundry",
                     "al-live", year=2002),
            _trk_row("under", "Under the Glasshouse", "Ivy Gate", "Gate", "al-z"),
            _trk_row("vc-lp", "Glasshouse", "Vantablack Choir", "The Long Descent",
                     "al-lp", year=1994),
            _trk_row("amber", "Glasshouse", "Amber Coast", "Tidewater", "al-w"),
        ],
        holds=[],
    )
    res = await views.search("glasshouse")
    assert [t.id for t in res["tracks"]] == ["amber", "vc-lp", "vc-live", "steps", "under", "kids"]


async def test_search_orders_exact_matches_by_stored_popularity(db):
    rows = [_trk_row("quiet", "Lantern", "Aster Field", "A", "al-a"),
            _trk_row("loud", "Lantern", "Zinnia Road", "Z", "al-z")]
    rows[1]["popularity"] = 5000
    rows[0]["popularity"] = 12
    await store.replace_catalog(artists=[], albums=[], tracks=rows, holds=[])
    res = await views.search("lantern")
    assert [t.id for t in res["tracks"]] == ["loud", "quiet"]


async def test_search_qualifier_finds_the_originals_and_ranks_versions_first(db):
    await store.replace_catalog(
        artists=[],
        albums=[{"identity": "al-live", "title": "Live at the Foundry",
                 "title_base": "live at the foundry", "artist": "Copper Lane",
                 "artist_base_key": "copper lane", "year": 2002, "track_count": 12},
                {"identity": "al-x", "title": "Glasshouse Live", "title_base": "glasshouse live",
                 "artist": "Odd Act", "artist_base_key": "odd act", "year": 2001,
                 "track_count": 9}],
        tracks=[
            _trk_row("studio", "Glasshouse", "Amber Coast", "Tidewater", "al-w"),
            _trk_row("live", "Glasshouse", "Copper Lane", "Live at the Foundry", "al-live"),
        ],
        holds=[],
    )
    res = await views.search("glasshouse live")
    assert [t.id for t in res["tracks"]] == ["live", "studio"]
    # Albums still match the full text only.
    assert [a.id for a in res["albums"]] == ["al-x"]


# ── routing gate ─────────────────────────────────────────────────────────────

class _FakeSource:
    def __init__(self, native=True, source_type="plex"):
        self.capabilities = Capabilities(native_search=native)
        self.source_type = source_type


class _FakeRegistry:
    def __init__(self, sources):
        self.sources = sources


async def _gate_with(reg):
    with patch("app.state.get_plex_client", AsyncMock(return_value=reg)):
        return await guest._catalog_active()


async def test_gate_single_plex_source_is_native():
    assert await _gate_with(_FakeRegistry([_FakeSource(source_type="plex")])) is False


async def test_gate_multiple_plex_servers_stay_native():
    # Regression: one PlexSource PER server, so a multi-server Plex install has
    # len(sources) > 1 — but it is still all-Plex and the native pipeline merges
    # the servers (AE6). It must NOT route to the catalog (the jelly bug).
    assert await _gate_with(_FakeRegistry([
        _FakeSource(source_type="plex"), _FakeSource(source_type="plex"),
    ])) is False


async def test_gate_mixed_types_uses_catalog():
    assert await _gate_with(_FakeRegistry([
        _FakeSource(source_type="plex"), _FakeSource(native=True, source_type="jellyfin"),
    ])) is True


async def test_gate_single_non_plex_uses_catalog():
    assert await _gate_with(_FakeRegistry([_FakeSource(native=False, source_type="local")])) is True


async def test_gate_none_or_nonregistry_is_native():
    assert await _gate_with(None) is False
    from unittest.mock import MagicMock
    assert await _gate_with(MagicMock()) is False  # .sources is a Mock, not a list


# ── endpoint routes through the gate to the catalog ──────────────────────────

async def test_browse_artist_songs_endpoint_returns_dict_payload(db):
    # ce-debug 2026-06-29 round 2 (Bug A, real cause): the frontend All-Songs view
    # reads data.tracks / data.releases / data.popular_available. The catalog
    # branch returned a BARE LIST, so data.tracks was undefined → "No songs."
    # (The native branch returns this dict shape; the catalog branch must match.)
    await _seed_two_source_album(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_FakeRegistry([
            _FakeSource(source_type="plex"), _FakeSource(source_type="jellyfin")]))):
        data = await guest.browse_artist_songs("ar")
    assert isinstance(data, dict)
    assert {t["track_id"] for t in data["tracks"]} == {"t1", "t2"}
    assert [r["id"] for r in data["releases"]] == ["al"]
    assert data["popular_available"] is False
    assert all(t["kind"] == "own" and "release" in t for t in data["tracks"])


async def test_browse_artists_endpoint_uses_catalog_when_active(db):
    """The catalog branch moved with the derivation when the route became a
    thin prepared-answer wrapper. Same assertion, same branch -- calling the
    derivation directly keeps this testing routing rather than HTTP plumbing.
    """
    await _seed_two_source_album(db)
    with patch("app.state.get_plex_client",
               AsyncMock(return_value=_FakeRegistry([
                   _FakeSource(source_type="plex"), _FakeSource(source_type="jellyfin")]))):
        arts = await guest._derive_browse_artists()
    assert [a.id for a in arts] == ["ar"]


# ── per-source holds serialization for the picker (parity U2) ────────────────

class _SrcStub:
    def __init__(self, source_id, source_type):
        self.source_id = source_id
        self.source_type = source_type


def _typed_registry():
    # Maps the seed's hold source_ids to their types so labels are type-qualified.
    return _FakeRegistry([_SrcStub("m1", "plex"), _SrcStub("jelly", "jellyfin")])


async def test_track_attaches_per_source_holds_with_type(db):
    await _seed_two_source_album(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        tracks = await views.album_tracks("al")
    t1 = next(t for t in tracks if t.id == "t1")
    # Two holders, priority-ordered (primary first), each carrying server_name,
    # source_type, and the resolvable key.
    assert [(h["server_name"], h["source_type"], h["key"]) for h in t1.holds] == [
        ("Plex", "plex", "m1:p1"), ("Jelly", "jellyfin", "jelly:p1")]
    # Single-holder track → one hold; the picker is suppressed downstream.
    t2 = next(t for t in tracks if t.id == "t2")
    assert [(h["server_name"], h["source_type"]) for h in t2.holds] == [("Plex", "plex")]


async def test_track_dict_emits_sources_for_multi_holder(db):
    await _seed_two_source_album(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        tracks = await views.album_tracks("al")
    d1 = guest._track_dict(next(t for t in tracks if t.id == "t1"))
    assert d1["sources"] == [{"server_name": "Plex", "source_type": "plex"},
                             {"server_name": "Jelly", "source_type": "jellyfin"}]
    # Single holder → no `sources` (frontend hides "Play From Source…").
    d2 = guest._track_dict(next(t for t in tracks if t.id == "t2"))
    assert "sources" not in d2


async def test_album_sources_carry_source_type(db):
    await _seed_two_source_album(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        albs = await views.albums()
    # Album picker labels are type-qualified too (AE1 lists "Plex"/"Jellyfin").
    assert [(s["server_name"], s["source_type"]) for s in albs[0].sources] == [
        ("Plex", "plex"), ("Jelly", "jellyfin")]


# ── source-neutral genres (U13/R16) ──────────────────────────────────────────

async def _seed_genre_catalog(db):
    """Two albums across two genres — Rock (2 tracks, mixed case) + Pop (1) —
    plus one untagged track that must produce no genre row."""
    await store.replace_catalog(
        artists=[{"identity": "ar", "title": "Act", "base_key": "act"}],
        albums=[
            {"identity": "alr", "title": "RockRec", "title_base": "rockrec", "artist": "Act",
             "artist_base_key": "act", "year": 2020, "track_count": 2},
            {"identity": "alp", "title": "PopRec", "title_base": "poprec", "artist": "Act",
             "artist_base_key": "act", "year": 2021, "track_count": 1},
        ],
        tracks=[
            {"identity": "t1", "title": "R1", "title_base": "r1", "artist": "Act",
             "artist_base_key": "act", "album": "RockRec", "album_identity": "alr",
             "genre": "Rock", "duration_ms": 180000, "disc_number": 1, "track_number": 1},
            {"identity": "t2", "title": "R2", "title_base": "r2", "artist": "Act",
             "artist_base_key": "act", "album": "RockRec", "album_identity": "alr",
             "genre": "rock", "duration_ms": 200000, "disc_number": 1, "track_number": 2},
            {"identity": "t3", "title": "P1", "title_base": "p1", "artist": "Act",
             "artist_base_key": "act", "album": "PopRec", "album_identity": "alp",
             "genre": "Pop", "duration_ms": 150000, "disc_number": 1, "track_number": 1},
            {"identity": "t4", "title": "U1", "title_base": "u1", "artist": "Act",
             "artist_base_key": "act", "album": "PopRec", "album_identity": "alp",
             "genre": None, "duration_ms": 150000, "disc_number": 1, "track_number": 2},
        ],
        holds=[
            {"entity_type": "album", "identity": "alr", "source_id": "jelly", "provider_local_key": "jelly:alr", "priority": 0, "server_name": "Jelly"},
            {"entity_type": "album", "identity": "alp", "source_id": "jelly", "provider_local_key": "jelly:alp", "priority": 0, "server_name": "Jelly"},
        ],
    )


async def test_genres_counts_from_track_tags(db):
    await _seed_genre_catalog(db)
    # Rock (2, case-insensitive merge, first spelling wins) ahead of Pop (1);
    # the untagged track contributes nothing.
    assert await views.genres() == [{"name": "Rock", "count": 2}, {"name": "Pop", "count": 1}]


async def test_genres_empty_when_no_tags(db):
    await store.replace_catalog(
        artists=[], albums=[],
        tracks=[{"identity": "t1", "title": "X", "title_base": "x", "artist": "A",
                 "artist_base_key": "a", "album": "Al", "album_identity": None,
                 "duration_ms": 1000}],
        holds=[],
    )
    assert await views.genres() == []  # R16: degrade to empty, never error


async def test_genre_albums_returns_albums_for_style(db):
    await _seed_genre_catalog(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_FakeRegistry([_SrcStub("jelly", "jellyfin")]))):
        albums = await views.genre_albums("rock")  # case-insensitive match
    assert [a.id for a in albums] == ["alr"]
    # Album objects carry holds-derived sources so the shared renderer drills in.
    assert albums[0].sources and albums[0].sources[0]["album_id"] == "jelly:alr"


async def test_genre_albums_unknown_style_empty(db):
    await _seed_genre_catalog(db)
    assert await views.genre_albums("jazz") == []
    assert await views.genre_albums("  ") == []


# ── plex_held playability predicate (2026-08-04-002 plexplayer plan U4) ──────

async def _seed_mixed_playability(db):
    """t1 = Jellyfin PRIMARY + Plex secondary holder (AE4's shape);
    t2 = Jellyfin-only (no Plex-shaped keys at all)."""
    await store.replace_catalog(
        artists=[{"identity": "ar", "title": "Act", "base_key": "act"}],
        albums=[{"identity": "al", "title": "Rec", "title_base": "rec", "artist": "Act",
                 "artist_base_key": "act", "year": 2020, "track_count": 2}],
        tracks=[
            {"identity": "t1", "title": "Both", "title_base": "both", "artist": "Act",
             "artist_base_key": "act", "album": "Rec", "album_identity": "al",
             "duration_ms": 180000, "disc_number": 1, "track_number": 1},
            {"identity": "t2", "title": "Jelly Only", "title_base": "jelly only",
             "artist": "Act", "artist_base_key": "act", "album": "Rec",
             "album_identity": "al", "duration_ms": 200000, "disc_number": 1,
             "track_number": 2},
        ],
        holds=[
            {"entity_type": "track", "identity": "t1", "source_id": "jelly", "provider_local_key": "jelly:p1", "priority": 0, "server_name": "Jelly"},
            {"entity_type": "track", "identity": "t1", "source_id": "m1", "provider_local_key": "m1:p1", "priority": 1, "server_name": "Plex"},
            {"entity_type": "track", "identity": "t2", "source_id": "jelly", "provider_local_key": "jelly:p2", "priority": 0, "server_name": "Jelly"},
        ],
    )


async def test_plex_held_true_with_jellyfin_primary_and_plex_holder(db):
    """Covers AE4: the primary being Jellyfin doesn't matter — ≥1 hold from an
    enabled source of TYPE plex (registry map, never count) makes it True."""
    await _seed_mixed_playability(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        enabled = await state.plex_enabled_source_ids()
    assert enabled == {"m1"}
    assert views.holds_plex_held(await store.get_holds("track", "t1"), enabled) is True


async def test_plex_held_false_for_non_plex_only_identity(db):
    """A Jellyfin/local-only identity has no Plex-shaped keys → False, without
    raising (the tolerance half of AE4)."""
    await _seed_mixed_playability(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        enabled = await state.plex_enabled_source_ids()
    assert views.holds_plex_held(await store.get_holds("track", "t2"), enabled) is False


async def test_plex_held_disabled_plex_source_disqualifies_its_holders(db):
    """Libraries-panel whole-source veto: a disabled Plex source's holders no
    longer qualify — read live per request, no rescan needed."""
    await _seed_mixed_playability(db)
    await database.set_disabled_sources(["m1"])
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        enabled = await state.plex_enabled_source_ids()
    assert enabled == set()
    assert views.holds_plex_held(await store.get_holds("track", "t1"), enabled) is False


def test_holds_plex_held_tolerates_malformed_and_empty_holds():
    """No hold list / odd shapes → False, never a raise."""
    enabled = {"m1"}
    assert views.holds_plex_held(None, enabled) is False
    assert views.holds_plex_held([], enabled) is False
    assert views.holds_plex_held([{"key": "x"}], enabled) is False       # no source_id
    assert views.holds_plex_held(["not-a-dict", 7], enabled) is False    # junk entries
    assert views.holds_plex_held([{"source_id": "jelly", "key": "jelly:p"}], enabled) is False


async def test_plex_enabled_source_ids_empty_without_registry():
    with patch("app.state.get_plex_client", AsyncMock(return_value=None)):
        assert await state.plex_enabled_source_ids() == set()


async def test_get_holds_map_bulk_matches_per_identity_reads(db):
    """The one-query bulk read (list-payload perf guard) agrees with
    get_holds row-for-row; unknown/empty identities simply have no entry."""
    await _seed_mixed_playability(db)
    m = await store.get_holds_map("track", ["t1", "t2", "ghost", "", "t1"])
    assert set(m) == {"t1", "t2"}
    assert m["t1"] == await store.get_holds("track", "t1")
    assert m["t2"] == await store.get_holds("track", "t2")


async def test_browse_album_tracks_catalog_rows_carry_live_plex_held(db):
    """Endpoint-level (catalog floor): every row carries the backend-
    independent flag from THIS request's holds; disabling the Plex source
    flips it live on the next request (no rescan, no refetch semantics)."""
    await _seed_mixed_playability(db)
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        rows = await guest.browse_album_tracks("al")
        assert [(r["track_id"], r["plex_held"]) for r in rows] == [
            ("t1", True), ("t2", False)]
        await database.set_disabled_sources(["m1"])
        rows2 = await guest.browse_album_tracks("al")
        assert [r["plex_held"] for r in rows2] == [False, False]


async def test_annotate_plex_held_identity_mode_resolves_live(db):
    """The tracks-less mode (queue snapshots / persisted most-played rows):
    one bulk holds read keyed by identity; an uncatalogued id degrades to
    False without raising."""
    await _seed_mixed_playability(db)
    rows = [{"track_id": "t1"}, {"track_id": "t2"}, {"track_id": "ghost"}]
    with patch("app.state.get_plex_client", AsyncMock(return_value=_typed_registry())):
        await guest._annotate_plex_held(rows)
    assert [r["plex_held"] for r in rows] == [True, False, False]


# ── U6: the album list must not issue one holds query per album ─────────────
#
# `views.albums()` built each Album with its own `store.get_holds` call, so a
# multi-source install paid one sequential round-trip per album against the one
# shared aiosqlite connection -- thousands of them at a real library size, on
# the event loop. The chunked bulk primitive `store.get_holds_map` was written
# for exactly this ("list payloads stamp every row per request, so this must be
# one holds pass, never per-row get_holds calls") and this path never adopted
# it.
#
# The existing bulk-vs-per-row oracle in this file covers the TRACK entity, so
# album equivalence is re-established here rather than inherited.


class _ExecCounter:
    """Counts statements issued on the shared connection.

    The defect is a COUNT of round-trips, so the assertion is on the count --
    not on latency, which would be flaky, and not on a stand-in flag.
    """

    def __init__(self, real):
        self._real = real
        self.n = 0

    def execute(self, *args, **kwargs):
        self.n += 1
        return self._real.execute(*args, **kwargs)

    def __getattr__(self, name):          # everything else passes through
        return getattr(self._real, name)


def _count_executes(monkeypatch):
    counter = _ExecCounter(database._conn())
    monkeypatch.setattr(database, "_conn", lambda: counter)
    return counter


async def _seed_albums_with_hold_shapes(n_extra=0):
    """Three albums covering the hold shapes that change the emitted payload,
    plus optional filler for chunk-boundary work."""
    albums = [
        {"identity": "two", "title": "Two Holders", "title_base": "two holders",
         "artist": "Act", "artist_base_key": "act", "year": 2001, "track_count": 1},
        {"identity": "none", "title": "No Holders", "title_base": "no holders",
         "artist": "Act", "artist_base_key": "act", "year": 2002, "track_count": 1},
        {"identity": "one", "title": "One Holder", "title_base": "one holder",
         "artist": "Act", "artist_base_key": "act", "year": 2003, "track_count": 1},
    ]
    holds = [
        {"entity_type": "album", "identity": "two", "source_id": "m1",
         "provider_local_key": "m1:two", "priority": 0, "server_name": "Plex"},
        {"entity_type": "album", "identity": "two", "source_id": "jelly",
         "provider_local_key": "jelly:two", "priority": 1, "server_name": "Jelly"},
        {"entity_type": "album", "identity": "one", "source_id": "jelly",
         "provider_local_key": "jelly:one", "priority": 0, "server_name": "Jelly"},
    ]
    for i in range(n_extra):
        ident = "f%d" % i
        albums.append({"identity": ident, "title": "Filler %d" % i,
                       "title_base": "filler %d" % i, "artist": "Act",
                       "artist_base_key": "act", "year": 2010, "track_count": 1})
        holds.append({"entity_type": "album", "identity": ident, "source_id": "m1",
                      "provider_local_key": "m1:%s" % ident, "priority": 0,
                      "server_name": "Plex"})
    await store.replace_catalog(
        artists=[{"identity": "ar", "title": "Act", "base_key": "act"}],
        albums=albums, tracks=[], holds=holds)


async def test_albums_payload_characterization_across_hold_shapes(db):
    """Captures the emitted shape BEFORE the query-shape change, so the change
    is provably behaviour-preserving. Ordering inside `sources` is
    priority-ascending and is load-bearing -- the first hold supplies the
    resolvable key for drill-in routing."""
    await _seed_albums_with_hold_shapes()
    by_id = {a.id: a for a in await views.albums()}

    assert [s["server_name"] for s in by_id["two"].sources] == ["Plex", "Jelly"]
    assert [s["album_id"] for s in by_id["two"].sources] == ["m1:two", "jelly:two"]
    assert [s["server_name"] for s in by_id["one"].sources] == ["Jelly"]
    assert [s["album_id"] for s in by_id["one"].sources] == ["jelly:one"]
    # No holders collapses to None, not an empty list -- the frontend branches
    # on falsiness and an empty list would read as "sources present".
    assert by_id["none"].sources is None


async def test_albums_bulk_holds_match_per_identity_reads(db):
    """The album oracle. The existing equivalence test in this file covers
    entity_type="track" only, so it cannot be inherited for albums."""
    await _seed_albums_with_hold_shapes()
    got = await views.albums()
    for alb in got:
        per_row = await store.get_holds("album", alb.id)
        expected = [{"server_name": h["server_name"] or "",
                     "album_id": h["provider_local_key"],
                     "source_type": ""} for h in per_row] or None
        assert alb.sources == expected, alb.id


# Measured: `views.albums()` carries ~7 statements of fixed overhead (the
# source-type lookup and the album listing) before any holds work. The
# invariant that matters is that the total does not grow with album count, so
# one ceiling is asserted across a 0 -> 501 range rather than three separate
# absolute budgets. Against the per-row implementation this reads 7, 50 and
# 508 respectively.
_ALBUMS_STATEMENT_CEILING = 15


@pytest.mark.parametrize("n_extra,expected_albums", [(0, 3), (40, 43), (498, 501)])
async def test_albums_statement_count_does_not_grow_with_album_count(
        db, monkeypatch, n_extra, expected_albums):
    """The defect itself, asserted on the resource rather than on latency.

    The per-row implementation issued one holds round-trip per album against
    the single shared connection -- 508 statements for 501 albums. The bulk
    pass chunks at 500 bound parameters, so 501 albums crosses the chunk
    boundary and still costs a listing plus two chunks.
    """
    await _seed_albums_with_hold_shapes(n_extra=n_extra)
    counter = _count_executes(monkeypatch)
    albs = await views.albums()
    assert len(albs) == expected_albums
    assert counter.n <= _ALBUMS_STATEMENT_CEILING, (
        "albums() issued %d statements for %d albums -- it must not scale "
        "with album count" % (counter.n, expected_albums))

    # Content still correct at the chunk boundary, not just cheap.
    by_id = {a.id: a for a in albs}
    assert [s["album_id"] for s in by_id["two"].sources] == ["m1:two", "jelly:two"]
    assert by_id["none"].sources is None


async def test_search_live_typed_catalog_album_matches_a_live_search(db):
    """The catalog path hands the ranker each album's stored release type."""
    await store.replace_catalog(
        artists=[],
        albums=[{"identity": "al-enc", "title": "All That Remained",
                 "title_base": "all that remained", "artist": "Marigold",
                 "artist_base_key": "marigold", "year": 2004, "track_count": 14,
                 "subtype": "live"},
                {"identity": "al-lp", "title": "Night Garden", "title_base": "night garden",
                 "artist": "Marigold", "artist_base_key": "marigold", "year": 2001,
                 "track_count": 10, "subtype": "album"}],
        tracks=[
            _trk_row("studio", "Lantern", "Marigold", "Night Garden", "al-lp"),
            _trk_row("encore", "Lantern", "Marigold", "All That Remained", "al-enc"),
        ],
        holds=[],
    )
    res = await views.search("lantern live")
    assert [t.id for t in res["tracks"]] == ["encore", "studio"]
