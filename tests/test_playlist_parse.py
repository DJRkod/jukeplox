"""Spotify export parsers: both CSV dialects, both data-download JSON
generations, the size / row / string caps, and the named failure categories.

All fixture data is fictional.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

from app.playlist.parse import (
    MAX_BYTES,
    MAX_ENTRIES,
    MAX_STRING,
    ParsedPlaylist,
    PlaylistParseError,
    parse_export,
)

FIXTURES = Path(__file__).parent / "fixtures" / "playlist"


def _load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _expect_error(data: bytes, category: str) -> PlaylistParseError:
    with pytest.raises(PlaylistParseError) as info:
        parse_export(data)
    assert info.value.category == category
    return info.value


# --- CSV dialects ---------------------------------------------------------


def test_watsonbox_csv_comma_joined_artists_and_track_duration():
    [pl] = parse_export(_load("watsonbox.csv"))
    assert isinstance(pl, ParsedPlaylist)
    assert pl.truncated is False
    assert len(pl.entries) == 2

    first = pl.entries[0]
    assert first.title == "Satellite Heart"
    assert first.primary_artist == "Dune Radio"
    assert first.artists == ["Dune Radio", "The Lanterns"]
    assert first.album == "Coastline Signals"
    assert first.duration_ms == 214000
    assert first.isrc == "XXA001900001"

    # watsonbox escapes a comma inside one artist's name as "\,".
    second = pl.entries[1]
    assert second.artists == ["Marlow, Finch & Co"]
    assert second.primary_artist == "Marlow, Finch & Co"
    assert second.duration_ms == 187500


def test_pavelkomarov_csv_with_bom_and_semicolon_artists_parses_identically():
    [watson] = parse_export(_load("watsonbox.csv"))
    [pavel] = parse_export(_load("pavelkomarov.csv"))

    def core(e):
        return (e.title, e.artist, e.primary_artist, e.artists, e.album, e.duration_ms)

    assert [core(e) for e in pavel.entries] == [core(e) for e in watson.entries]
    # The byte-order mark must not leak into the first header or value.
    assert pavel.entries[0].title == "Satellite Heart"


def test_semicolon_delimited_csv_is_sniffed():
    data = (
        "Track Name;Artist Name(s);Album Name;Duration (ms)\n"
        "Neon Ferry;Ostra Vale;Night Crossings;201000\n"
    ).encode("utf-8")
    [pl] = parse_export(data)
    e = pl.entries[0]
    assert (e.title, e.primary_artist, e.album, e.duration_ms) == (
        "Neon Ferry", "Ostra Vale", "Night Crossings", 201000)


def test_tab_delimited_csv_with_plain_headers_is_sniffed():
    data = "Title\tArtist\tAlbum\nNeon Ferry\tOstra Vale\tNight Crossings\n".encode()
    [pl] = parse_export(data)
    assert pl.entries[0].title == "Neon Ferry"
    assert pl.entries[0].primary_artist == "Ostra Vale"


def test_csv_named_after_nothing_gets_a_default_name():
    [pl] = parse_export(_load("watsonbox.csv"))
    assert pl.name  # a non-empty placeholder; the route may override it


def test_csv_translated_headers_without_title_column_is_unreadable():
    err = _expect_error(_load("translated_headers.csv"), "unreadable")
    # The message names both accepted shapes.
    assert "CSV" in err.message
    assert "data-download JSON" in err.message


def test_cp1252_csv_falls_back_from_utf8():
    data = "Track Name,Artist Name(s)\nCaf\u00e9 Lights,Ostra Vale\n".encode("cp1252")
    [pl] = parse_export(data)
    assert pl.entries[0].title == "Caf\u00e9 Lights"


def test_csv_row_without_artist_is_kept_in_place_with_no_artist():
    data = (
        "Track Name,Artist Name(s)\n"
        "Neon Ferry,Ostra Vale\n"
        "Garage Demo 3,\n"
        "Satellite Heart,Dune Radio\n"
    ).encode()
    [pl] = parse_export(data)
    assert [e.title for e in pl.entries] == ["Neon Ferry", "Garage Demo 3", "Satellite Heart"]
    assert pl.entries[1].artist is None
    assert pl.entries[1].primary_artist is None
    assert pl.entries[1].artists == []


def test_csv_with_header_but_no_rows_is_empty():
    _expect_error(b"Track Name,Artist Name(s)\n", "empty")


def test_csv_where_no_row_has_title_and_artist_is_empty():
    _expect_error(b"Track Name,Artist Name(s)\nGarage Demo 3,\n,Ostra Vale\n", "empty")


@pytest.mark.parametrize("raw, expected", [
    ("214000", 214000),
    ("214", 214000),          # under 10000 is seconds
    ("3:34", 214000),          # m:ss
    ("1:02:03", 3723000),      # h:mm:ss
    ("", None),
    ("n/a", None),
    ("inf", None),           # non-finite never raises
    ("1e400", None),
    ("1:inf", None),
    ("-5", None),
])
def test_csv_duration_forms(raw, expected):
    data = f"Track Name,Artist Name(s),Duration\nNeon Ferry,Ostra Vale,{raw}\n".encode()
    [pl] = parse_export(data)
    assert pl.entries[0].duration_ms == expected


def test_artist_list_is_capped_at_the_match_route_limit():
    from app.playlist.parse import MAX_ARTISTS
    names = ";".join(f"Artist {i:02d}" for i in range(25))
    data = f'Track Name,Artist Name(s)\nCharity Single,"{names}"\n'.encode()
    [pl] = parse_export(data)
    assert len(pl.entries[0].artists) == MAX_ARTISTS
    assert pl.entries[0].primary_artist == "Artist 00"



@pytest.mark.parametrize("raw, expected", [
    ("Ostra Vale / Dune Radio", ["Ostra Vale", "Dune Radio"]),
    ("Ostra Vale feat. Dune Radio", ["Ostra Vale", "Dune Radio"]),
])
def test_single_column_artist_fallback_separators(raw, expected):
    data = f'Track Name,Artist Name(s)\nNeon Ferry,"{raw}"\n'.encode()
    [pl] = parse_export(data)
    assert pl.entries[0].artists == expected
    assert pl.entries[0].primary_artist == expected[0]


def test_semicolon_column_keeps_comma_and_ampersand_names_whole():
    data = (
        "Track Name,Artist Name(s)\n"
        'Neon Ferry,"Marlow, Finch & Co"\n'
        "Satellite Heart,Dune Radio;The Lanterns\n"
    ).encode()
    [pl] = parse_export(data)
    assert pl.entries[0].artists == ["Marlow, Finch & Co"]
    assert pl.entries[1].artists == ["Dune Radio", "The Lanterns"]


# --- JSON -----------------------------------------------------------------


def test_data_download_json_with_three_playlists_returns_three_with_counts():
    pls = parse_export(_load("spotify_data_download.json"))
    assert [(p.name, len(p.entries)) for p in pls] == [
        ("Friday Night Drive", 3),
        ("Sunday Kitchen", 2),
        ("Late Shift", 1),
    ]
    first = pls[0].entries[0]
    assert (first.title, first.primary_artist, first.album) == (
        "Satellite Heart", "Dune Radio", "Coastline Signals")
    # The JSON export carries no duration.
    assert first.duration_ms is None


def test_json_episode_is_kept_in_place_with_no_artist():
    pls = parse_export(_load("spotify_data_download.json"))
    episode = pls[0].entries[2]
    assert episode.title == "Episode 12: Tidal Notes"
    assert episode.artist is None
    assert episode.artists == []


def test_json_local_track_without_artist_yields_title_and_no_artist():
    pls = parse_export(_load("spotify_data_download.json"))
    local = pls[1].entries[1]
    assert local.title == "Garage Demo 3"
    assert local.artist is None
    assert local.primary_artist is None


def test_json_local_track_with_artist_maps_it():
    doc = {"name": "Demos", "items": [
        {"track": None, "episode": None,
         "localTrack": {"trackName": "Garage Demo 4", "artistName": "Ostra Vale",
                        "albumName": "Tapes"}},
    ]}
    [pl] = parse_export(json.dumps(doc).encode())
    e = pl.entries[0]
    assert (e.title, e.artist, e.album) == ("Garage Demo 4", "Ostra Vale", "Tapes")


def test_single_playlist_object_without_wrapper_older_generation():
    [pl] = parse_export(_load("single_playlist.json"))
    assert pl.name == "Road Trip Classics"
    assert [e.title for e in pl.entries] == ["Neon Ferry", "Satellite Heart"]
    assert pl.entries[0].primary_artist == "Ostra Vale"


def test_json_of_another_shape_is_unreadable():
    err = _expect_error(b'{"tracks": [{"name": "Neon Ferry"}]}', "unreadable")
    assert "CSV" in err.message and "data-download JSON" in err.message


def test_malformed_json_is_unreadable():
    _expect_error(b'{"playlists": [', "unreadable")


def test_json_with_no_playlists_is_empty():
    _expect_error(b'{"playlists": []}', "empty")


def test_entry_to_dict_carries_stored_fields():
    [pl] = parse_export(_load("watsonbox.csv"))
    d = pl.entries[0].to_dict()
    assert d["title"] == "Satellite Heart"
    assert d["artist"] == "Dune Radio, The Lanterns"
    assert d["album"] == "Coastline Signals"
    assert d["duration_ms"] == 214000
    assert d["artists"] == ["Dune Radio", "The Lanterns"]
    assert d["primary_artist"] == "Dune Radio"


# --- caps -----------------------------------------------------------------


def test_csv_over_row_cap_is_cut_and_flagged():
    rows = ["Track Name,Artist Name(s)"] + [
        f"Track {i},Ostra Vale" for i in range(1050)]
    [pl] = parse_export("\n".join(rows).encode())
    assert MAX_ENTRIES == 1000
    assert len(pl.entries) == 1000
    assert pl.truncated is True
    assert pl.entries[-1].title == "Track 999"


def test_json_over_row_cap_is_cut_and_flagged():
    doc = {"name": "Long", "items": [
        {"track": {"trackName": f"Track {i}", "artistName": "Ostra Vale"}}
        for i in range(1050)]}
    [pl] = parse_export(json.dumps(doc).encode())
    assert len(pl.entries) == 1000
    assert pl.truncated is True


def test_bytes_over_size_cap_are_refused_before_parsing(monkeypatch):
    import app.playlist.parse as parse_mod

    def _must_not_decode(*_a, **_k):
        raise AssertionError("decoded an oversized upload")

    monkeypatch.setattr(parse_mod, "_decode", _must_not_decode)
    assert MAX_BYTES == 2 * 1024 * 1024
    _expect_error(b"x" * (MAX_BYTES + 1), "too_large")


def test_bytes_at_size_cap_are_not_refused_for_size():
    body = b"Track Name,Artist Name(s)\nNeon Ferry,Ostra Vale\n"
    data = body + b"\n" * (MAX_BYTES - len(body))
    [pl] = parse_export(data)
    assert pl.entries[0].title == "Neon Ferry"


def test_long_strings_are_cut():
    long_title = "T" * 2000
    long_artist = "A" * 900
    data = f"Track Name,Artist Name(s),Album Name\n{long_title},{long_artist},Night\n".encode()
    [pl] = parse_export(data)
    e = pl.entries[0]
    assert MAX_STRING == 512
    assert e.title == "T" * 512
    assert e.artist == "A" * 512
    assert e.primary_artist == "A" * 512


def test_long_playlist_name_is_cut():
    doc = {"name": "N" * 700, "items": [
        {"track": {"trackName": "Neon Ferry", "artistName": "Ostra Vale"}}]}
    [pl] = parse_export(json.dumps(doc).encode())
    # 100 characters with an ellipsis: a 300-character name turned every picker
    # option into a wall of text and was read out in full (rig review 2026-12-24).
    assert pl.name == "N" * 99 + "\u2026" and len(pl.name) == 100


def test_empty_input_is_empty_or_unreadable():
    with pytest.raises(PlaylistParseError) as info:
        parse_export(b"   \n")
    assert info.value.category in {"empty", "unreadable"}


# --- zip archives, UTF-16, names, episodes ----------------------------------


def _csv_bytes(rows):
    lines = ["Track Name,Artist Name(s),Album Name,Track Duration (ms)"]
    lines += [f"{t},{a},Fictional Album,200000" for t, a in rows]
    return ("\n".join(lines) + "\n").encode()


def _zip(members, method=zipfile.ZIP_STORED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, payload in members:
            zf.writestr(name, payload)
    return buf.getvalue()


def test_zip_of_three_csvs_returns_three_named_playlists():
    data = _zip([
        ("playlists/grunge_night.csv", _csv_bytes([("Neon Ferry", "Ostra Vale")])),
        ("playlists/Road trip.csv", _csv_bytes([("Satellite Heart", "Ostra Vale"), ("Low Tide", "Mara Quint")])),
        ("playlists/late_set.csv", _csv_bytes([("Glass Orchard", "Mara Quint")])),
    ])
    pls = parse_export(data)
    assert [p.name for p in pls] == ["Grunge night", "Road trip", "Late set"]
    assert [len(p.entries) for p in pls] == [1, 2, 1]
    for p in pls:
        assert all(e.title not in ("Track Name", None) for e in p.entries)


def test_deflated_zip_member_expanding_past_the_cap_is_too_large():
    big = b"a" * (MAX_BYTES + 10)
    data = _zip([("big.csv", big)], zipfile.ZIP_DEFLATED)
    assert len(data) < MAX_BYTES
    _expect_error(data, "too_large")


def test_zip_with_101_csv_members_is_too_large():
    row = _csv_bytes([("Neon Ferry", "Ostra Vale")])
    data = _zip([(f"p{i}.csv", row) for i in range(101)])
    _expect_error(data, "too_large")


def test_zip_whose_total_expands_past_four_times_the_cap_is_too_large():
    # Each member stays under the per-member cap; only the sum is over.
    members = [(f"p{i}.csv", b"y" * (MAX_BYTES - 5)) for i in range(5)]
    _expect_error(_zip(members, zipfile.ZIP_DEFLATED), "too_large")


def test_zip_reads_only_csv_members():
    data = _zip([
        ("__MACOSX/._late_set.csv", b"junk"),
        ("notes.txt", b"hello"),
        ("late_set.csv", _csv_bytes([("Glass Orchard", "Mara Quint")])),
    ])
    [pl] = parse_export(data)
    assert pl.name == "Late set"


def test_zip_with_no_csv_is_unreadable():
    _expect_error(_zip([("notes.txt", b"hello")]), "unreadable")


def test_zip_with_an_encrypted_member_is_unreadable():
    data = bytearray(_zip([("late_set.csv", _csv_bytes([("Glass Orchard", "Mara Quint")]))]))
    # Set the encryption bit in both the local and the central directory header.
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = data.find(sig)
        off = i + (6 if sig == b"PK\x03\x04" else 8)
        data[off] |= 0x01
    _expect_error(bytes(data), "unreadable")


def test_a_zip_inside_a_zip_is_not_expanded():
    inner = _zip([("late_set.csv", _csv_bytes([("Glass Orchard", "Mara Quint")]))])
    _expect_error(_zip([("nested.csv", inner)]), "empty")


def test_zip_limit_refusals_name_the_zip_limit_not_the_upload_size():
    # The archive is far under the upload limit, so blaming its size would be false.
    row = _csv_bytes([("Neon Ferry", "Ostra Vale")])
    many = _zip([(f"p{i}.csv", row) for i in range(101)])
    assert len(many) < MAX_BYTES
    err = _expect_error(many, "too_large")
    assert "2 MiB" not in err.message and "100 playlists" in err.message
    members = [(f"p{i}.csv", b"y" * (MAX_BYTES - 5)) for i in range(5)]
    err = _expect_error(_zip(members, zipfile.ZIP_DEFLATED), "too_large")
    assert "2 MiB" not in err.message


def test_zip_member_in_another_compression_method_is_unreadable():
    # Exportify writes stored or deflated members; other methods are refused
    # rather than handed to a decompressor whose read cap varies by interpreter.
    data = _zip([("late_set.csv", _csv_bytes([("Glass Orchard", "Mara Quint")]))], zipfile.ZIP_BZIP2)
    _expect_error(data, "unreadable")


def test_zip_whose_playlists_hold_too_many_entries_in_total_is_too_large():
    # Every member is a legal playlist; only the combined entry count is over.
    rows = [(f"Track {n}", "Ostra Vale") for n in range(1000)]
    members = [(f"p{i}.csv", _csv_bytes(rows)) for i in range(60)]
    err = _expect_error(_zip(members, zipfile.ZIP_DEFLATED), "too_large")
    assert "2 MiB" not in err.message


def test_utf16_tab_delimited_csv_reads_like_its_utf8_twin():
    text = "Track Name\tArtist Name(s)\tAlbum Name\nNeon Ferry\tOstra Vale\tNight Crossings\n"
    [twin] = parse_export(text.encode("utf-8"))
    for enc in ("utf-16", "utf-16-be"):
        raw = text.encode("utf-16") if enc == "utf-16" else b"\xfe\xff" + text.encode("utf-16-be")
        [pl] = parse_export(raw)
        assert [e.to_dict() for e in pl.entries] == [e.to_dict() for e in twin.entries]


@pytest.mark.parametrize("raw,expected", [
    ("grunge_night", "Grunge night"),
    ("late_set", "Late set"),
    ("Mixed_Case_Name", "Mixed_Case_Name"),
    ("My playlist", "My playlist"),
    ("plain", "plain"),
])
def test_prettify_name_only_touches_lowercase_underscore_names(raw, expected):
    from app.playlist.parse import prettify_name
    assert prettify_name(raw) == expected


def test_csv_episode_rows_are_marked_unavailable():
    data = (
        "Track URI,Track Name,Artist Name(s)\n"
        "spotify:episode:abc123,Tidal Notes 12,Harbour Radio\n"
        "spotify:track:xyz789,Neon Ferry,Ostra Vale\n"
    ).encode()
    [pl] = parse_export(data)
    assert [e.unavailable for e in pl.entries] == [True, False]


def test_playlist_of_only_episode_rows_is_returned_marked_unavailable():
    data = (
        "Track URI,Track Name,Artist Name(s)\n"
        "spotify:episode:abc123,Tidal Notes 12,Harbour Radio\n"
    ).encode()
    [pl] = parse_export(data)
    assert all(e.unavailable for e in pl.entries)


def test_json_episode_rows_are_marked_unavailable():
    pls = parse_export(_load("spotify_data_download.json"))
    assert pls[0].entries[2].unavailable is True


def _podcast_json(*names):
    return json.dumps({"playlists": [
        {"name": n, "items": [
            {"track": None, "episode": {"episodeName": f"{n} episode {i}"}, "localTrack": None}
            for i in (1, 2)
        ]}
        for n in names
    ]}).encode()


def test_a_file_of_only_podcast_episodes_says_so():
    """Spotify's data download keeps an episode with no artist; a file holding
    nothing else is refused with the reason, not the generic empty message."""
    err = _expect_error(_podcast_json("Harbour Radio Picks"), "empty")
    assert "only podcast episodes" in err.message and "can't play" in err.message
    err = _expect_error(_podcast_json("Harbour Radio Picks", "Tidal Notes Archive"), "empty")
    assert "only podcast episodes" in err.message


def test_csv_and_zip_of_only_artistless_episodes_say_so():
    rows = "Track URI,Track Name,Artist Name(s)\nspotify:episode:abc123,Tidal Notes 12,\n"
    err = _expect_error(rows.encode(), "empty")
    assert "only podcast episodes" in err.message
    err = _expect_error(_zip([("a.csv", rows.encode()), ("b.csv", rows.encode())]), "empty")
    assert "only podcast episodes" in err.message


def test_a_file_with_titleless_tracks_beside_episodes_keeps_the_generic_message():
    from app.playlist.parse import EMPTY_MESSAGE
    doc = json.dumps({"playlists": [{"name": "Odd Mix", "items": [
        {"episode": {"episodeName": "Tidal Notes 3"}},
        {"track": {"trackName": "", "artistName": "Ostra Vale"}},
    ]}]}).encode()
    assert _expect_error(doc, "empty").message == EMPTY_MESSAGE


def test_empty_message_does_not_repeat_a_word():
    err = _expect_error(b"Track Name,Artist Name(s)\n", "empty")
    assert err.message.lower().count("json") <= 1


def test_uploaded_entries_are_never_premarked_unavailable():
    [pl] = parse_export(_load("watsonbox.csv"))
    assert all(e.unavailable is False for e in pl.entries)
    assert pl.entries[0].to_dict()["unavailable"] is False


def test_an_uploaded_playlist_carries_no_source_marker():
    [pl] = parse_export(_load("watsonbox.csv"))
    d = pl.to_dict()
    assert "source" not in d and "source_id" not in d


def test_a_sourced_playlist_serialises_its_marker():
    from app.playlist.parse import ParsedPlaylist, PlaylistEntry
    pl = ParsedPlaylist(name="Rooftop Party Mix",
                        entries=[PlaylistEntry(title="Deleted video", artist=None, unavailable=True)],
                        source="youtube", source_id="PLfictional0123456789")
    d = pl.to_dict()
    assert d["source"] == "youtube"
    assert d["source_id"] == "PLfictional0123456789"
    assert d["entries"][0]["unavailable"] is True


# ── hostile structure is "unreadable", never an uncaught error ────────────────

@pytest.mark.parametrize("data", [b"[" * 100000, b'{"a":' * 100000], ids=["arrays", "objects"])
def test_deeply_nested_json_is_unreadable(data):
    from app.playlist.parse import PlaylistParseError, parse_export
    with pytest.raises(PlaylistParseError) as exc:
        parse_export(data)
    assert exc.value.category == "unreadable"


def test_a_zip_member_with_an_undecodable_name_is_unreadable():
    import io, zipfile
    from app.playlist.parse import PlaylistParseError, parse_export
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("list.csv", "Track Name,Artist Name(s)\nNeon Ferry,Ostra Vale\n")
    raw = bytearray(buf.getvalue())
    # Mark the local header's name as UTF-8 and make it invalid UTF-8; the
    # central directory still says "list.csv".
    assert raw[:4] == b"PK\x03\x04"
    raw[6] |= 0x08                     # general-purpose flag: UTF-8 names
    raw[30] = 0xFF                     # first byte of the local file name
    with pytest.raises(PlaylistParseError) as exc:
        parse_export(bytes(raw))
    assert exc.value.category == "unreadable"


def test_any_unexpected_parser_failure_is_unreadable(monkeypatch):
    from app.playlist import parse
    def boom(_text):
        raise KeyError("surprise")
    monkeypatch.setattr(parse, "_parse_csv", boom)
    with pytest.raises(parse.PlaylistParseError) as exc:
        parse.parse_export(b"Track Name,Artist Name(s)\nNeon Ferry,Ostra Vale\n")
    assert exc.value.category == "unreadable"
