"""Search track ranking (app/search_rank.py).

Every act, album and title here is invented.
"""

from app.models import Track
from app.normalize import DEFAULT_PATTERN_RULES, compile_rules
from app.search_rank import rank_tracks

NO_RULES: list = []
DEFAULT_RULES = compile_rules(DEFAULT_PATTERN_RULES)


def trk(tid, title, artist, album, *, pop=None, score=None, year=None, album_id=None):
    return Track(id=tid, title=title, artist=artist, album=album, duration_ms=200000,
                 year=year, album_id=album_id or f"al-{tid}", popularity=pop,
                 search_score=score)


def ids(tracks):
    return [t.id for t in tracks]


def test_original_album_copy_leads_its_song_then_songs_by_popularity():
    # One very popular act holds four copies of "Glasshouse": the studio album,
    # a single, and two live albums whose track title is bare (the live marker
    # sits only in the album title). A tribute act shares the song's count.
    tracks = [
        trk("lesser-a", "Glasshouse", "Amber Coast", "Tidewater", pop=900, year=2010),
        trk("live-02", "Glasshouse", "Vantablack Choir", "Live at the Foundry", pop=1_600_000, year=2002),
        trk("live-09", "Glasshouse", "Vantablack Choir", "Live in Oslo", pop=1_600_100, year=2009),
        trk("single", "Glasshouse", "Vantablack Choir", "Glasshouse EP", pop=1_600_300, year=1994),
        trk("tribute", "Glasshouse", "Vantablack Tribute", "Covers", pop=1_599_000, year=2026),
        trk("album", "Glasshouse", "Vantablack Choir", "The Long Descent", pop=1_600_000, year=1994),
        trk("lesser-b", "Glasshouse", "Brightwater", "Shoals", pop=60_000, year=2001),
        trk("lesser-c", "Glasshouse", "Copper Lane", "Lanes", pop=4_000, year=2009),
        trk("partial", "Glasshouse Steps", "Delta Rows", "Rows", pop=2_000_000, year=1990),
    ]
    meta = {"al-single": {"track_count": 4}, "al-album": {"track_count": 14},
            "al-live-02": {"track_count": 16}, "al-live-09": {"track_count": 30}}
    out = rank_tracks(tracks, "glasshouse", NO_RULES, meta)
    assert ids(out) == ["album", "single", "live-02", "live-09", "tribute",
                        "lesser-b", "lesser-c", "lesser-a", "partial"]


def test_song_without_popularity_ends_its_tier_then_partial_tier_by_popularity():
    tracks = [
        trk("unknown", "Ember", "Aaron Quiet", "Debut"),
        trk("p-low", "Embers Fall", "Kite Theory", "K", pop=10),
        trk("known", "Ember", "Zephyr Hall", "Z", pop=50),
        trk("p-high", "Ember Days", "Moss Unit", "M", pop=5000),
    ]
    out = rank_tracks(tracks, "ember", NO_RULES, {})
    assert ids(out) == ["known", "unknown", "p-high", "p-low"]


def test_live_suffixed_copy_joins_its_studio_copy_in_the_exact_tier():
    tracks = [
        trk("other", "Ache", "Bramble", "B", pop=100),
        trk("live", "Ache (Live)", "Northfold", "Live Rooms", pop=900, year=2004),
        trk("starts", "Aches and Pains", "Cinder", "C", pop=50_000),
        trk("studio", "Ache", "Northfold", "Northfold", pop=900, year=1998),
    ]
    out = rank_tracks(tracks, "ache", NO_RULES, {})
    assert ids(out) == ["studio", "live", "other", "starts"]


def test_featured_only_hit_ranks_inside_the_exact_tier():
    tracks = [
        trk("obscure-1", "Nearer", "Alder", "A", pop=20),
        trk("feat-hit", "Nearer (feat. Someone Bright)", "Halcyon Drive", "H", pop=800_000,
            score=0.71),
        trk("obscure-2", "Nearer", "Birch", "B", pop=30),
    ]
    out = rank_tracks(tracks, "nearer", NO_RULES, {})
    assert ids(out) == ["feat-hit", "obscure-2", "obscure-1"]


def test_artist_only_matches_sit_below_title_tiers_by_popularity():
    tracks = [
        trk("a-low", "Morning Rain", "Fennel Avenue", "F", pop=10),
        trk("word", "Under the Fennel Tree", "Ivy", "I", pop=1),
        trk("a-high", "Night Drive", "Fennel Avenue", "F", pop=999),
    ]
    out = rank_tracks(tracks, "fennel", NO_RULES, {})
    assert ids(out) == ["word", "a-high", "a-low"]


def test_plex_exact_score_keeps_a_title_the_rules_cannot_match_in_the_exact_tier():
    # With no pattern rules, "Café" does not equal "cafe" locally, but Plex
    # folded the accent and scored it exact.
    tracks = [
        trk("prefix", "Cafe Society", "Lark", "L", pop=9999),
        trk("accent", "Café", "Quill", "Q", pop=5, score=0.91),
    ]
    out = rank_tracks(tracks, "cafe", NO_RULES, {})
    assert ids(out) == ["accent", "prefix"]


def test_equal_or_missing_popularity_falls_back_to_artist_then_album():
    tracks = [
        trk("z", "Lantern", "Zinnia", "A"),
        trk("a2", "Lantern", "Aster", "Second"),
        trk("m", "Lantern", "Marigold", "M", pop=7),
        trk("b", "Lantern", "Bluebell", "B", pop=7),
    ]
    out = rank_tracks(tracks, "lantern", NO_RULES, {})
    assert ids(out) == ["b", "m", "a2", "z"]


def test_various_artists_tracks_are_not_grouped_together():
    tracks = [
        trk("va1", "Signal", "Various Artists", "Comp One", pop=5),
        trk("solo", "Signal", "Orchid Field", "O", pop=10),
        trk("va2", "Signal", "Various Artists", "Comp Two", pop=50),
    ]
    out = rank_tracks(tracks, "signal", NO_RULES, {})
    assert ids(out) == ["va2", "solo", "va1"]


def test_missing_year_track_count_and_popularity_sort_after_known_values():
    tracks = [
        trk("no-year", "Quarry", "Sable", "Late", pop=10),
        trk("dated", "Quarry", "Sable", "Early", pop=10, year=2001),
        trk("big", "Quarry", "Sable", "Big", pop=10, year=2001),
    ]
    meta = {"al-big": {"track_count": 20}, "al-dated": {"track_count": None}}
    out = rank_tracks(tracks, "quarry", NO_RULES, meta)
    assert ids(out) == ["big", "dated", "no-year"]


def test_pattern_rules_group_ampersand_and_and_credits_as_one_artist():
    tracks = [
        trk("amp", "Harbour", "Rook & Raven", "Later", pop=40, year=2010),
        trk("other", "Harbour", "Middle Act", "M", pop=45),
        trk("and", "Harbour", "Rook and Raven", "First", pop=40, year=1999),
    ]
    out = rank_tracks(tracks, "harbour", DEFAULT_RULES, {})
    assert ids(out) == ["other", "and", "amp"]


def test_arrival_order_only_breaks_full_ties():
    a = trk("first", "Drift", "Same Act", "Same Album", pop=3)
    b = trk("second", "Drift", "Same Act", "Same Album", pop=3)
    assert ids(rank_tracks([a, b], "drift", NO_RULES, {})) == ["first", "second"]
    assert ids(rank_tracks([b, a], "drift", NO_RULES, {})) == ["second", "first"]


def test_inputs_are_not_mutated():
    tracks = [trk("x", "Fable", "Wren", "W", pop=1), trk("y", "Fable", "Heron", "H", pop=2)]
    before = [(t.id, t.title, t.popularity) for t in tracks]
    out = rank_tracks(tracks, "fable", NO_RULES, {})
    assert [(t.id, t.title, t.popularity) for t in tracks] == before
    assert out is not tracks
    assert ids(out) == ["y", "x"]


def test_a_query_carrying_a_version_tail_still_finds_the_bare_title_exact():
    """A guest typing "ache (live)" gets the song's copies in the exact tier,
    above a more popular title that only starts with the query."""
    tracks = [
        trk("starts", "Ache (Live) Medley", "Cinder", "C", pop=50_000),
        trk("studio", "Ache", "Northfold", "Northfold", pop=900, year=1998),
    ]
    out = rank_tracks(tracks, "ache (live)", NO_RULES, {})
    assert ids(out) == ["studio", "starts"]


def test_a_typed_version_suffix_puts_the_matching_copy_first():
    """A guest who types "ache (live)" wants the live copy, so it leads its
    song's group ahead of the original."""
    tracks = [
        trk("studio", "Ache", "Northfold", "Northfold", pop=900, year=1998),
        trk("live", "Ache (Live)", "Northfold", "Encore", pop=900, year=2004),
    ]
    assert ids(rank_tracks(tracks, "ache (live)", NO_RULES, {})) == ["live", "studio"]
    assert ids(rank_tracks(tracks, "ache", NO_RULES, {})) == ["studio", "live"]


def test_a_typed_live_suffix_matches_a_live_album_copy_with_a_bare_title():
    tracks = [
        trk("studio", "Ache", "Northfold", "Northfold", pop=900, year=1998),
        trk("live-album", "Ache", "Northfold", "Live Rooms", pop=900, year=2004),
    ]
    assert ids(rank_tracks(tracks, "ache (live)", NO_RULES, {})) == ["live-album", "studio"]


# ── version qualifiers: "live", "remix", "version" at the end of a search ──

def test_live_qualifier_puts_every_live_copy_above_every_original():
    tracks = [
        trk("studio-a", "Glasshouse", "Amber Coast", "Tidewater", pop=9000),
        trk("studio-b", "Glasshouse", "Brightwater", "Shoals", pop=500),
        trk("live-title", "Glasshouse (Live)", "Brightwater", "Encore", pop=500),
        trk("live-album", "Glasshouse", "Copper Lane", "Live at the Foundry", pop=40),
    ]
    out = rank_tracks(tracks, "glasshouse live", NO_RULES, {})
    assert ids(out) == ["live-title", "live-album", "studio-a", "studio-b"]


def test_remix_qualifier_matches_a_remix_word_anywhere_in_the_trailing_group():
    tracks = [
        trk("original", "Glasshouse", "Amber Coast", "Tidewater", pop=9000),
        trk("club", "Glasshouse (Club Remix)", "Amber Coast", "Singles", pop=10),
        trk("remix-album", "Glasshouse", "Amber Coast", "Glasshouse Remixes", pop=5),
    ]
    out = rank_tracks(tracks, "glasshouse (remix)", NO_RULES, {})
    assert ids(out) == ["club", "remix-album", "original"]


def test_a_qualifier_word_alone_or_not_at_the_end_is_an_ordinary_search():
    tracks = [
        trk("band", "Selling the Drama", "Live", "Throwing Copper", pop=50),
        trk("song", "Live Forever", "Northern Lads", "Definitely", pop=900),
        trk("concert", "Forever", "Someone", "Live in Leeds", pop=10),
    ]
    assert ids(rank_tracks(tracks, "live forever", NO_RULES, {}))[0] == "song"
    alone = rank_tracks(tracks, "live", NO_RULES, {})
    assert ids(alone)[0] == "song"  # title starts with "live"; nothing treated as a qualifier


def test_a_title_equal_to_the_full_search_stays_first():
    tracks = [
        trk("long-live-copy", "Long (Live)", "Quarry", "Encore", pop=10**6),
        trk("remaster", "Long Live - 2011 Remaster", "Sable", "Reissue", pop=20),
        trk("literal", "Long Live", "Tern", "Anthem", pop=30),
    ]
    out = rank_tracks(tracks, "long live", NO_RULES, {})
    assert ids(out) == ["literal", "remaster", "long-live-copy"]


def test_a_little_known_live_copy_outranks_a_popular_original():
    tracks = [
        trk("popular", "Hurt", "Big Act", "Spiral", pop=10**6),
        trk("obscure-live", "Hurt (Live)", "Small Act", "Basement Tapes", pop=3),
    ]
    assert ids(rank_tracks(tracks, "hurt live", NO_RULES, {})) == ["obscure-live", "popular"]


def test_dashed_and_bracketed_qualifiers_rank_like_the_bare_word():
    tracks = [
        trk("studio", "Hurt", "Big Act", "Spiral", pop=10**6),
        trk("live", "Hurt (Live)", "Small Act", "Encore", pop=3),
    ]
    expected = ["live", "studio"]
    for q in ("hurt live", "hurt - live", "hurt [live]", "hurt (live)"):
        assert ids(rank_tracks(tracks, q, NO_RULES, {})) == expected, q


def test_version_matches_the_track_title_but_not_a_deluxe_album_name():
    tracks = [
        trk("deluxe", "Closer", "Act", "Long Night (Deluxe Version)", pop=5000),
        trk("acoustic", "Closer - Acoustic Version", "Act", "Sessions", pop=10),
    ]
    out = rank_tracks(tracks, "closer version", NO_RULES, {})
    assert ids(out) == ["acoustic", "deluxe"]


def test_other_typed_version_words_still_only_reorder_within_the_song():
    tracks = [
        trk("other-act", "Closer", "Amber Coast", "A", pop=9000),
        trk("orig", "Closer", "Brightwater", "B", pop=100, year=1990),
        trk("remaster", "Closer (Remaster)", "Brightwater", "B Deluxe", pop=100, year=2010),
    ]
    out = rank_tracks(tracks, "closer (remaster)", NO_RULES, {})
    assert ids(out) == ["other-act", "remaster", "orig"]


# ── album release types (release-types plan U5) ──────────────────────────────

def test_ae2_live_typed_album_matches_a_live_search():
    """The live album's names never say "live"; Plex's release type does."""
    tracks = [
        trk("studio", "Lantern", "Marigold", "Night Garden", pop=500, year=2001),
        trk("encore", "Lantern", "Marigold", "All That Remained", pop=500, year=2004),
    ]
    meta = {"al-studio": {"subtype": "album"}, "al-encore": {"subtype": "live"}}
    assert ids(rank_tracks(tracks, "lantern live", NO_RULES, meta)) == ["encore", "studio"]


def test_remix_typed_album_matches_a_remix_search():
    tracks = [
        trk("studio", "Lantern", "Marigold", "Night Garden", pop=500),
        trk("rework", "Lantern", "Marigold", "Reworked", pop=500),
    ]
    meta = {"al-rework": {"subtype": "remix"}}
    assert ids(rank_tracks(tracks, "lantern remix", NO_RULES, meta)) == ["rework", "studio"]


def test_ae3_version_search_prefers_the_titled_version_over_remix_albums():
    tracks = [
        trk("studio", "Lantern", "Marigold", "Night Garden", pop=1000),
        trk("precursor", "Lantern (Precursor)", "Marigold", "Further Down", pop=50),
        trk("single-v", "Lantern - Single Version", "Marigold", "Lantern", pop=1000),
    ]
    meta = {"al-precursor": {"subtype": "remix"}, "al-single-v": {"subtype": "single"}}
    out = ids(rank_tracks(tracks, "lantern version", NO_RULES, meta))
    assert out == ["single-v", "studio", "precursor"]


def test_ae3_version_search_falls_back_to_remix_albums_per_song():
    """No "Lantern" copy says "version"; another song's "Album Version" title
    does not block the fallback for this one."""
    tracks = [
        trk("studio", "Lantern", "Marigold", "Night Garden", pop=1000),
        trk("precursor", "Lantern (Precursor)", "Marigold", "Further Down", pop=50),
        trk("other", "Lanterns Lit (Album Version)", "Copper Lane", "Lanes", pop=9000),
    ]
    meta = {"al-precursor": {"subtype": "remix"}}
    out = ids(rank_tracks(tracks, "lantern version", NO_RULES, meta))
    assert out[0] == "precursor"


def test_ae4_plain_search_orders_album_then_single_then_compilation():
    """The single came out first and its album is shorter than the compilation;
    the release type still decides."""
    tracks = [
        trk("hits", "Lantern", "Marigold", "Greatest Lights", pop=500, year=2010),
        trk("single", "Lantern", "Marigold", "Lantern", pop=500, year=2000),
        trk("album", "Lantern", "Marigold", "Night Garden", pop=500, year=2001),
    ]
    meta = {"al-hits": {"subtype": "compilation", "track_count": 20},
            "al-single": {"subtype": "single", "track_count": 2},
            "al-album": {"subtype": "album", "track_count": 10}}
    assert ids(rank_tracks(tracks, "lantern", NO_RULES, meta)) == ["album", "single", "hits"]


def test_soundtrack_copy_counts_as_an_original():
    tracks = [
        trk("hits", "Lantern", "Marigold", "Greatest Lights", pop=500, year=2010),
        trk("film", "Lantern", "Marigold", "Harbor Film", pop=500, year=1999),
    ]
    meta = {"al-hits": {"subtype": "compilation"}, "al-film": {"subtype": "soundtrack"}}
    assert ids(rank_tracks(tracks, "lantern", NO_RULES, meta)) == ["film", "hits"]


def test_plain_search_orders_ep_between_album_and_single_and_demotes_remix():
    tracks = [
        trk("remix", "Lantern", "Marigold", "Reworked", pop=500, year=1999),
        trk("single", "Lantern", "Marigold", "Lantern", pop=500, year=2000),
        trk("ep", "Lantern", "Marigold", "Lantern EP", pop=500, year=2000),
        trk("spoken", "Lantern", "Marigold", "Readings", pop=500, year=2005),
    ]
    meta = {"al-remix": {"subtype": "remix"}, "al-single": {"subtype": "single"},
            "al-ep": {"subtype": "ep"}, "al-spoken": {"subtype": "spoken_word"}}
    assert ids(rank_tracks(tracks, "lantern", NO_RULES, meta)) == ["spoken", "ep", "single", "remix"]


def test_ranking_a_long_whitespace_query_stays_fast():
    import time
    from app.search_rank import rank_tracks
    started = time.perf_counter()
    rank_tracks([], "a" + " " * 20000 + "b", [], {})
    assert time.perf_counter() - started < 0.5
