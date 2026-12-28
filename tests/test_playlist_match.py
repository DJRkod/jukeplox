"""Playlist catalog matcher: exact / probable / unavailable classification of
export-file entries against the live ``catalog_track`` table.

Every scenario runs against a REAL catalog store (real DDL via ``init_db``,
real ``browse_base_key`` identity columns), seeded through the scan path so
the seam between the store's indexed lookups and the matcher is proven, not
mocked. The one monkeypatch is ``plex_enabled_source_ids`` (no live registry
in tests) and a tripwire on ``get_all_tracks`` (the matcher must never walk
the table).
"""

import time

import pytest

from app import database, state
from app.catalog import scan, store
from app.config import Settings
from app.models import Album, Artist, Library, Track
from app.plex.client import browse_base_key
from app.playlist import match


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, secret_key="test")
    monkeypatch.setattr(database, "settings", s)
    return s


@pytest.fixture
async def db(tmp_settings, monkeypatch):
    await database.init_db()
    # No live registry in tests: no Plex source is enabled unless a test says so.
    async def _none():
        return set()
    monkeypatch.setattr(state, "plex_enabled_source_ids", _none)

    # The matcher must never stream the whole table.
    async def _forbidden():
        raise AssertionError("matcher called store.get_all_tracks()")
    monkeypatch.setattr(store, "get_all_tracks", _forbidden)
    yield tmp_settings
    await database.close_db()


class _FakeSource:
    def __init__(self, source_id, tracks, source_type="plex"):
        self.source_id = source_id
        self.source_type = source_type
        self._tracks = tracks

    async def get_libraries(self):
        return [Library(key=f"{self.source_id}:1", title="Music", type="artist",
                        server_name="Fixture")]

    async def get_artists(self, key):
        seen = {}
        for t in self._tracks:
            seen.setdefault(t.artist, Artist(id=f"{self.source_id}:ar:{t.artist}", title=t.artist))
        return list(seen.values())

    async def get_albums(self, key):
        seen = {}
        for t in self._tracks:
            seen.setdefault(t.album_id, Album(id=t.album_id, title=t.album, artist=t.artist,
                                              track_count=None, year=2020))
        return list(seen.values())

    async def get_tracks(self, key):
        return self._tracks

    async def get_album_release_types(self, key):
        return None


class _FakeRegistry:
    def __init__(self, sources):
        self.sources = sources


def _t(tid, title, artist, album="Rec", dur=180000):
    return Track(id=tid, title=title, artist=artist, album=album, duration_ms=dur,
                 album_id=f"al:{album}:{artist}", track_number=1, disc_number=1,
                 stream_key=tid)


async def _seed(tracks, source_id="m1"):
    """Seed the catalog through the real scan path (clustering, identity
    allocation, holds) from one fake source."""
    ok = await scan.scan_and_replace(_FakeRegistry([_FakeSource(source_id, tracks)]))
    assert ok is True


async def _one(entry):
    rows = await match.match_entries([entry])
    assert len(rows) == 1
    return rows[0]


async def _catalog_id(title, artist):
    rows = await store.find_tracks_by_identity(browse_base_key(title), browse_base_key(artist))
    assert len(rows) == 1, rows
    return rows[0]["identity"]


# ── exact tier ───────────────────────────────────────────────────────────────

async def test_matched_rows_carry_the_catalog_album_id(db):
    """The row kebab's "Go to album" needs the album identity; the catalog row
    already selects it, so a matched row passes it through. An unavailable
    row has no album to go to."""
    await _seed([_t("t1", "Glass Coast", "Mira Solano", album="Tidelines", dur=198000)])
    row = await _one({"title": "Glass Coast", "artist": "Mira Solano"})
    assert row["state"] == match.EXACT
    cat = await store.find_tracks_by_identity(browse_base_key("Glass Coast"), browse_base_key("Mira Solano"))
    assert row["album_id"] == cat[0]["album_identity"] and row["album_id"]
    gone = await _one({"title": "Nothing Here", "artist": "Nobody"})
    assert gone["state"] == match.UNAVAILABLE and "album_id" not in gone


async def test_exact_match_via_identity_index(db):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio", dur=241000)])
    row = await _one({"title": "Satellite Heart", "artist": "Dune Radio", "duration_ms": 241000})
    assert row["state"] == "exact"
    assert row["track_id"] == await _catalog_id("Satellite Heart", "Dune Radio")
    assert row["title"] == "Satellite Heart" and row["artist"] == "Dune Radio"
    assert row["album"] == "Rec" and row["duration_ms"] == 241000
    assert row["entry_title"] == "Satellite Heart" and row["entry_artist"] == "Dune Radio"
    assert row["plex_held"] is False


async def test_exact_is_case_and_punctuation_insensitive(db):
    await _seed([_t("t1", "Don’t Look Back", "Dune Radio")])
    row = await _one({"title": "DON'T LOOK BACK", "artist": "dune radio"})
    assert row["state"] == "exact"


async def test_entry_listing_two_artists_matches_catalog_first_artist_as_exact(db):
    await _seed([_t("t1", "Night Drive", "Castor & Pike")])
    row = await _one({"title": "Night Drive", "artist": "Castor & Pike, Lora Vane"})
    assert row["state"] == "exact"
    row = await _one({"title": "Night Drive", "artists": ["Castor & Pike", "Lora Vane"]})
    assert row["state"] == "exact"


async def test_two_same_title_tracks_only_the_artist_match_is_returned_exact(db):
    await _seed([
        _t("t1", "Hollow Moon", "Dune Radio", album="A"),
        _t("t2", "Hollow Moon", "The Vantage Line", album="B"),
    ])
    row = await _one({"title": "Hollow Moon", "artist": "The Vantage Line"})
    assert row["state"] == "exact"
    assert row["track_id"] == await _catalog_id("Hollow Moon", "The Vantage Line")


async def test_same_title_different_artist_equal_duration_is_unavailable(db):
    await _seed([_t("t1", "Hollow Moon", "Dune Radio", dur=200000)])
    row = await _one({"title": "Hollow Moon", "artist": "The Vantage Line", "duration_ms": 200000})
    assert row["state"] == "unavailable"
    assert row["track_id"] is None
    assert row["title"] == "Hollow Moon" and row["artist"] == "The Vantage Line"
    assert row["album"] is None and row["duration_ms"] == 200000
    assert row["plex_held"] is False


# ── probable tier ────────────────────────────────────────────────────────────

async def test_remaster_suffix_on_entry_is_probable(db):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio")])
    row = await _one({"title": "Satellite Heart - Remastered 2019", "artist": "Dune Radio"})
    assert row["state"] == "probable"
    assert row["track_id"] == await _catalog_id("Satellite Heart", "Dune Radio")
    assert row["title"] == "Satellite Heart"
    assert row["entry_title"] == "Satellite Heart - Remastered 2019"


async def test_remaster_suffix_on_catalog_side_is_probable(db):
    await _seed([_t("t1", "Satellite Heart (Remastered 2019)", "Dune Radio")])
    row = await _one({"title": "Satellite Heart", "artist": "Dune Radio"})
    assert row["state"] == "probable"
    assert row["title"] == "Satellite Heart (Remastered 2019)"


@pytest.mark.parametrize("suffix", [
    " - Live at Pier 9", " (Live)", " - Radio Edit", " [Mono Version]", " - 2011 Remaster",
    " (Deluxe Edition)", " - Stereo Mix", " - Version 2",
])
async def test_version_vocabulary_suffixes_are_probable(db, suffix):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio")])
    row = await _one({"title": "Satellite Heart" + suffix, "artist": "Dune Radio"})
    assert row["state"] == "probable", suffix


async def test_unrelated_trailing_phrase_is_not_stripped(db):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio")])
    row = await _one({"title": "Satellite Heart - Part Two", "artist": "Dune Radio"})
    assert row["state"] == "unavailable"


async def test_featured_artist_suffix_is_probable(db):
    await _seed([_t("t1", "Half Past Midnight", "Castor & Pike")])
    row = await _one({"title": "Half Past Midnight (feat. Lora Vane)", "artist": "Castor & Pike"})
    assert row["state"] == "probable"
    assert row["track_id"] == await _catalog_id("Half Past Midnight", "Castor & Pike")


async def test_featured_artist_in_entry_artist_is_probable(db):
    await _seed([_t("t1", "Half Past Midnight", "Castor & Pike")])
    row = await _one({"title": "Half Past Midnight", "artist": "Castor & Pike feat. Lora Vane"})
    assert row["state"] == "probable"


async def test_catalog_artist_with_feat_split_agrees_with_listed_entry_artist(db):
    await _seed([_t("t1", "Half Past Midnight", "Castor & Pike feat. Lora Vane")])
    row = await _one({"title": "Half Past Midnight", "artists": ["Castor & Pike", "Lora Vane"]})
    assert row["state"] == "exact"


async def test_probable_never_promoted_when_artist_also_differs(db):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio", dur=241000)])
    row = await _one({"title": "Satellite Heart - Remastered 2019", "artist": "The Vantage Line",
                      "duration_ms": 241000})
    assert row["state"] == "unavailable"


async def test_exact_candidate_preferred_over_probable_one(db):
    await _seed([
        _t("t1", "Satellite Heart (Live)", "Dune Radio", album="Live"),
        _t("t2", "Satellite Heart", "Dune Radio", album="Studio"),
    ])
    row = await _one({"title": "Satellite Heart", "artist": "Dune Radio"})
    assert row["state"] == "exact"
    assert row["album"] == "Studio"


# ── duration as a tie-break only ─────────────────────────────────────────────

async def test_duration_within_three_seconds_picks_among_exact_candidates(db):
    await _seed([
        _t("t1", "Hollow Moon", "Dune Radio", album="Short", dur=180000),
        _t("t2", "Hollow Moon", "Dune Radio", album="Long", dur=250000),
    ])
    row = await _one({"title": "Hollow Moon", "artist": "Dune Radio", "duration_ms": 252500})
    assert row["state"] == "exact" and row["album"] == "Long"
    row = await _one({"title": "Hollow Moon", "artist": "Dune Radio", "duration_ms": 178000})
    assert row["state"] == "exact" and row["album"] == "Short"


async def test_closest_duration_wins_inside_the_band(db):
    """Two exact candidates both inside the 3 s band: the one whose length
    matches the export best is chosen (the studio cut over a live take 2.4 s
    longer), not whichever identity sorts first."""
    await _seed([
        _t("t1", "Hollow Moon", "Dune Radio", album="Live", dur=312960),
        _t("t2", "Hollow Moon", "Dune Radio", album="Studio", dur=310533),
    ])
    row = await _one({"title": "Hollow Moon", "artist": "Dune Radio", "duration_ms": 310533})
    assert row["state"] == "exact" and row["album"] == "Studio"


async def test_without_entry_duration_lowest_id_wins(db):
    await _seed([
        _t("t1", "Hollow Moon", "Dune Radio", album="Short", dur=180000),
        _t("t2", "Hollow Moon", "Dune Radio", album="Long", dur=250000),
    ])
    rows = await store.find_tracks_by_identity("hollow moon", "dune radio")
    lowest = min(r["identity"] for r in rows)
    row = await _one({"title": "Hollow Moon", "artist": "Dune Radio"})
    assert row["state"] == "exact" and row["track_id"] == lowest


async def test_duration_mismatch_is_not_a_veto(db):
    await _seed([_t("t1", "Hollow Moon", "Dune Radio", dur=180000)])
    row = await _one({"title": "Hollow Moon", "artist": "Dune Radio", "duration_ms": 420000})
    assert row["state"] == "exact"


# ── live catalog ─────────────────────────────────────────────────────────────

async def test_track_removed_between_calls_flips_exact_to_unavailable(db):
    await _seed([
        _t("t1", "Satellite Heart", "Dune Radio"),
        _t("t2", "Hollow Moon", "Dune Radio"),
    ])
    entry = {"title": "Satellite Heart", "artist": "Dune Radio"}
    assert (await _one(entry))["state"] == "exact"
    await _seed([_t("t2", "Hollow Moon", "Dune Radio")])
    assert (await _one(entry))["state"] == "unavailable"


async def test_order_and_shape_preserved_for_many_entries(db):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio")])
    rows = await match.match_entries([
        {"title": "Nothing Here", "artist": "Nobody"},
        {"title": "Satellite Heart", "artist": "Dune Radio"},
        {"title": "", "artist": ""},
    ])
    assert [r["state"] for r in rows] == ["unavailable", "exact", "unavailable"]
    assert set(rows[0]) == {"state", "track_id", "plex_held", "title", "artist", "album",
                            "duration_ms", "entry_title", "entry_artist"}


async def test_empty_input(db):
    assert await match.match_entries([]) == []


# ── plex_held ────────────────────────────────────────────────────────────────

async def test_plex_held_reflects_enabled_plex_holder(db, monkeypatch):
    await _seed([_t("t1", "Satellite Heart", "Dune Radio")], source_id="plex-a")
    entry = {"title": "Satellite Heart", "artist": "Dune Radio"}
    assert (await _one(entry))["plex_held"] is False

    async def _enabled():
        return {"plex-a"}
    monkeypatch.setattr(state, "plex_enabled_source_ids", _enabled)
    assert (await _one(entry))["plex_held"] is True


# ── pattern rules affect comparison, never retrieval ─────────────────────────

async def test_artist_rule_turns_unavailable_into_exact(db):
    await _seed([_t("t1", "Night Drive", "Castor & Pike")])
    entry = {"title": "Night Drive", "artist": "Castor and Pike"}
    await database.set_pattern_rules([])
    assert (await _one(entry))["state"] == "unavailable"
    await database.set_pattern_rules([["&", "and"]])
    assert (await _one(entry))["state"] == "exact"


async def test_title_rule_does_not_widen_retrieval(db):
    await _seed([_t("t1", "Rock & Roll Heart", "Dune Radio")])
    await database.set_pattern_rules([["&", "and"]])
    # The title prefix that retrieves candidates is the entry's base key; the
    # rule is applied to the comparison, so a leading-token difference is still
    # a miss. (The catalog side is only reachable when the entry's base key is
    # a prefix of it.)
    row = await _one({"title": "Rock and Roll Heart", "artist": "Dune Radio"})
    assert row["state"] == "unavailable"


# ── store accessors ──────────────────────────────────────────────────────────

async def test_prefix_lookup_returns_only_prefix_rows(db):
    await _seed([
        _t("t1", "Satellite Heart", "Dune Radio", album="A"),
        _t("t2", "Satellite Heart (Live)", "Dune Radio", album="B"),
        _t("t3", "Satellite", "Dune Radio", album="C"),
        _t("t4", "Satellite Hearts Club", "Dune Radio", album="D"),
    ])
    rows = await store.find_tracks_by_title_prefix("satellite heart")
    assert sorted(r["album"] for r in rows) == ["A", "B", "D"]
    assert await store.find_tracks_by_title_prefix("") == []


# ── scale ────────────────────────────────────────────────────────────────────

async def test_prefix_pool_above_the_cap_is_not_fetched_and_entry_stays_unavailable(db):
    """A one-letter title against a library where hundreds of titles share
    that letter must not pull the whole slice: the store returns nothing past
    the cap and the entry is unavailable rather than guessed."""
    from app.catalog.store import MAX_PREFIX_CANDIDATES
    n = MAX_PREFIX_CANDIDATES + 50
    await _seed([_t(f"t{i}", f"A {i:04d}", f"Artist {i:04d}") for i in range(n)])
    pool = await store.find_tracks_by_title_prefix("a")
    assert pool == []
    row = await _one({"title": "A", "artist": "Nobody Known"})
    assert row["state"] == "unavailable"


async def test_thousand_entries_against_fifty_thousand_tracks(db):
    artists = [f"Artist {i:03d}" for i in range(500)]
    tracks = []
    for i in range(50000):
        tracks.append({
            "identity": f"trk{i:06d}", "title": f"Track {i:05d}",
            "title_base": browse_base_key(f"Track {i:05d}"),
            "artist": artists[i % 500], "artist_base_key": browse_base_key(artists[i % 500]),
            "album": f"Album {i // 12}", "album_identity": f"alb{i // 12}",
            "duration_ms": 150000 + (i % 200) * 1000,
        })
    await store.replace_catalog([], [], tracks, [])

    entries = []
    for i in range(1000):
        n = i * 37
        if i % 4 == 0:
            entries.append({"title": f"Track {n:05d} - Remastered 2019", "artist": artists[n % 500]})
        elif i % 4 == 1:
            entries.append({"title": f"Track {n:05d}", "artist": "Nobody Here"})
        else:
            entries.append({"title": f"Track {n:05d}", "artist": artists[n % 500],
                            "duration_ms": 150000 + (n % 200) * 1000})
    t0 = time.perf_counter()
    rows = await match.match_entries(entries)
    elapsed = time.perf_counter() - t0
    print(f"\n1000 entries vs 50000 tracks: {elapsed:.2f}s")
    assert elapsed < 10.0
    states = [r["state"] for r in rows]
    assert states.count("probable") == 250
    assert states.count("unavailable") == 250
    assert states.count("exact") == 500
    assert all(r["track_id"] for r in rows if r["state"] != "unavailable")


# ── entries known not to be tracks ─────────────────────────────────────────────

async def test_a_premarked_entry_is_unavailable_without_probing_the_catalog(db, monkeypatch):
    """A full-album upload or a removed video arrives already marked; even when
    the catalog holds a track of that title and artist it stays unavailable, and
    the catalog is never queried for it."""
    await _seed([_t("t1", "Static Rooms", "Dusk Cartel")])
    probes = []
    real_identity, real_prefix = store.find_tracks_by_identity, store.find_tracks_by_title_prefix

    async def spy_identity(*a):
        probes.append(a)
        return await real_identity(*a)

    async def spy_prefix(*a):
        probes.append(a)
        return await real_prefix(*a)

    monkeypatch.setattr(store, "find_tracks_by_identity", spy_identity)
    monkeypatch.setattr(store, "find_tracks_by_title_prefix", spy_prefix)
    row = await _one({"title": "Static Rooms", "artist": "Dusk Cartel", "unavailable": True})
    assert row["state"] == match.UNAVAILABLE
    assert row["track_id"] is None
    assert row["entry_title"] == "Static Rooms" and row["entry_artist"] == "Dusk Cartel"
    assert probes == []
    plain = await _one({"title": "Static Rooms", "artist": "Dusk Cartel"})
    assert plain["state"] == match.EXACT


# ── punctuation, article and accent variants (probable, never exact) ───────────

async def test_a_unicode_hyphen_in_the_catalog_title_is_found(db):
    """Retrieval used to miss it (the prefix range is on the raw base key);
    once found, the default hyphen pattern rule makes it an exact match."""
    await _seed([_t("t1", "Glass\u2010Hearted Box", "Velvet Static")])
    row = await _one({"title": "Glass-Hearted Box", "artist": "Velvet Static"})
    assert row["state"] == match.EXACT


async def test_a_comma_difference_in_the_title_is_probable(db):
    await _seed([_t("t1", "Hey Lady Nice Shot", "Hollow Pines")])
    row = await _one({"title": "Hey Lady, Nice Shot", "artist": "Hollow Pines"})
    assert row["state"] == match.PROBABLE


@pytest.mark.parametrize("catalog_artist, entry_artist", [
    ("Dune Radio Jr.", "Dune Radio Jr"),
    ("Prodigal", "The Prodigal"),
    ("V.E.S.T.", "VEST"),
])
async def test_artist_punctuation_and_leading_the_are_probable(db, catalog_artist, entry_artist):
    await _seed([_t("t1", "Night Ferry", catalog_artist)])
    row = await _one({"title": "Night Ferry", "artist": entry_artist})
    assert row["state"] == match.PROBABLE


async def test_an_exact_spelling_stays_exact_beside_the_loose_fallback(db):
    await _seed([_t("t1", "Don't Look Down", "Lumen Drive")])
    row = await _one({"title": "Don't Look Down", "artist": "Lumen Drive"})
    assert row["state"] == match.EXACT


async def test_loose_comparison_does_not_match_a_different_title(db):
    await _seed([_t("t1", "Heart-Shaped Boxes", "Velvet Static")])
    row = await _one({"title": "Heart-Shaped Box!", "artist": "Velvet Static"})
    assert row["state"] == match.UNAVAILABLE


def test_whitespace_padded_rows_are_collapsed_before_matching():
    """Rows are guest input; a thousand all-whitespace titles and artists must
    not stall the event loop."""
    import time
    from app.playlist.match import _Entry
    pad = "a" + " " * 510 + "b"
    started = time.perf_counter()
    # An artist-only row goes through the separator split, the slowest path.
    entries = [_Entry({"title": pad, "artist": pad}) for _ in range(1000)]
    listed = [_Entry({"title": pad, "artists": [pad, pad]}) for _ in range(1000)]
    assert time.perf_counter() - started < 0.5
    assert entries[0].title == "a b" and entries[0].artist == "a b"
    assert listed[0].artists == ["a b", "a b"]
