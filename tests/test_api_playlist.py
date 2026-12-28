"""Playlist tab routes: the export-file upload and the match call.

The upload is the repo's first multipart handler. Both routes are reached
through the ASGI app at their public paths; the matcher itself is proven
against a real catalog in tests/test_playlist_match.py, so the match route
tests patch it and check the contract around it.
"""

import io
import json
import pathlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "playlist"


@pytest.fixture
def client():
    from app.main import app
    # No database behind the test client: the match route's catalog-version
    # reads are patched to "never scanned, no rules" unless a test patches its
    # own values.
    with patch("app.database.get_setting", AsyncMock(return_value=None)), \
         patch("app.database.get_pattern_rules", AsyncMock(return_value=[])):
        yield TestClient(app, raise_server_exceptions=True)


def _upload(client, name: str, data: bytes, content_type="application/octet-stream"):
    return client.post("/api/playlist/import",
                       files={"file": (name, io.BytesIO(data), content_type)})


# ── upload ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fixture", [
    "watsonbox.csv", "pavelkomarov.csv", "spotify_data_download.json", "single_playlist.json",
])
def test_import_parses_each_fixture_at_the_public_url(client, fixture):
    resp = _upload(client, fixture, (FIXTURES / fixture).read_bytes())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["playlists"], "every fixture yields at least one playlist"
    first = body["playlists"][0]
    assert first["name"] and isinstance(first["entries"], list) and first["entries"]
    entry = first["entries"][0]
    assert set(entry) >= {"title", "artist", "album", "duration_ms", "artists", "primary_artist"}
    assert body["truncated"] is False


def test_import_zip_through_the_public_url_returns_each_playlist(client):
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for stem, title in (("grunge_night", "Neon Ferry"), ("road_trip", "Low Tide")):
            zf.writestr(f"{stem}.csv", f"Track Name,Artist Name(s)\n{title},Ostra Vale\n")
    resp = _upload(client, "export_all.zip", buf.getvalue(), "application/zip")
    assert resp.status_code == 200, resp.text
    assert [p["name"] for p in resp.json()["playlists"]] == ["Grunge night", "Road trip"]


@pytest.mark.parametrize("filename,expected", [
    ("late_set.csv", "Late set"),
    ("Mixed_Case_Name.csv", "Mixed_Case_Name"),
    ("My playlist.csv", "My playlist"),
])
def test_import_prettifies_only_underscore_stems(client, filename, expected):
    resp = _upload(client, filename, (FIXTURES / "watsonbox.csv").read_bytes())
    assert resp.json()["playlists"][0]["name"] == expected


def test_import_marks_an_episode_only_playlist_unavailable(client):
    data = b"Track URI,Track Name,Artist Name(s)\nspotify:episode:abc123,Tidal Notes 12,Harbour Radio\n"
    resp = _upload(client, "pods.csv", data)
    assert resp.status_code == 200, resp.text
    assert all(e["unavailable"] for e in resp.json()["playlists"][0]["entries"])


def test_import_names_a_csv_after_the_file(client):
    """A CSV carries no playlist name, so the uploaded file's name stands in."""
    resp = _upload(client, "Friday Night Drive.csv", (FIXTURES / "watsonbox.csv").read_bytes())
    assert resp.status_code == 200
    assert resp.json()["playlists"][0]["name"] == "Friday Night Drive"


def test_import_data_download_lists_every_playlist_with_counts(client):
    """Spotify's data download holds every playlist in one file; the chooser
    needs each name with its count before one is loaded."""
    resp = _upload(client, "Playlist1.json", (FIXTURES / "spotify_data_download.json").read_bytes())
    assert resp.status_code == 200
    playlists = resp.json()["playlists"]
    assert len(playlists) == 3
    assert all(p["name"] and len(p["entries"]) >= 1 for p in playlists)


def test_import_unreadable_file_is_400_naming_both_accepted_shapes(client):
    resp = _upload(client, "notes.txt", b"just some text\nwith no structure at all\n")
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["category"] == "unreadable"
    assert "CSV" in detail["message"] and "JSON" in detail["message"]


def test_import_of_only_podcast_episodes_is_400_saying_why(client):
    doc = b'{"playlists": [{"name": "Harbour Radio Picks", "items": [{"episode": {"episodeName": "Tidal Notes 12"}}]}]}'
    resp = _upload(client, "Podcasts.json", doc)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["category"] == "empty"
    assert "only podcast episodes" in detail["message"]


def test_import_file_over_the_cap_is_413_before_parsing(client):
    from app.playlist.parse import MAX_BYTES
    big = b"x" * (MAX_BYTES + 1)
    with patch("app.api.playlist.parse_export") as parse:
        resp = _upload(client, "huge.csv", big)
    assert resp.status_code == 413
    assert resp.json()["detail"]["category"] == "too_large"
    parse.assert_not_called()


def test_import_requires_a_file_part(client):
    resp = client.post("/api/playlist/import")
    assert resp.status_code == 422


# ── match ────────────────────────────────────────────────────────────────────

def test_match_passes_entries_through_in_order_and_returns_rows(client):
    rows = [
        {"state": "exact", "track_id": "id-1", "plex_held": True, "title": "Neon Highway",
         "artist": "The Velvet Static", "album": "Afterglow", "duration_ms": 222000,
         "entry_title": "Neon Highway", "entry_artist": "The Velvet Static"},
        {"state": "unavailable", "track_id": None, "plex_held": False, "title": "Run the Lights",
         "artist": "Brass Monday", "album": None, "duration_ms": 178000,
         "entry_title": "Run the Lights", "entry_artist": "Brass Monday"},
    ]
    with patch("app.api.playlist.match_entries", AsyncMock(return_value=rows)) as m:
        resp = client.post("/api/playlist/match", json={"entries": [
            {"title": "Neon Highway", "artist": "The Velvet Static", "duration_ms": 222000},
            {"title": "Run the Lights", "artist": "Brass Monday", "artists": ["Brass Monday"]},
        ]})
    assert resp.status_code == 200
    assert resp.json()["rows"] == rows
    sent = m.await_args.args[0]
    assert [e["title"] for e in sent] == ["Neon Highway", "Run the Lights"]
    assert sent[1]["artists"] == ["Brass Monday"]


def test_match_echoes_the_catalog_version_so_the_client_can_cache(client):
    """The client caches matched rows per playlist against the catalog
    version: the computed-at stamp plus a digest of the pattern rules (null
    before a first scan). A rule save changes the match outcome without a
    rescan, so it has to move the key too."""
    def post():
        with patch("app.api.playlist.match_entries", AsyncMock(return_value=[])):
            return client.post("/api/playlist/match", json={"entries": [{"title": "x", "artist": "y"}]})
    stamp = "2026-12-24T00:00:00+00:00"
    with patch("app.database.get_setting", AsyncMock(return_value=stamp)) as gs:
        before = post().json()["catalog_version"]
    assert before.startswith(stamp + "|") and len(before) > len(stamp) + 1
    assert gs.await_args.args[0] == "catalog_computed_at"
    with patch("app.database.get_setting", AsyncMock(return_value=stamp)), \
         patch("app.database.get_pattern_rules", AsyncMock(return_value=[["Feat", "feat.", "ft."]])):
        after = post().json()["catalog_version"]
    assert after != before and after.startswith(stamp + "|"), "a rule save moves the key without a rescan"
    assert post().json()["catalog_version"] is None


def test_match_truncates_an_oversized_artist_list_instead_of_rejecting(client):
    """Entries stored on a device before the artist cap must keep matching."""
    with patch("app.api.playlist.match_entries", AsyncMock(return_value=[])) as m:
        resp = client.post("/api/playlist/match", json={"entries": [
            {"title": "Charity Single", "artist": "Many", "artists": [f"A{i}" for i in range(25)]},
        ]})
    assert resp.status_code == 200
    assert len(m.await_args.args[0][0]["artists"]) == 20


def test_match_caps_the_entry_count(client):
    too_many = [{"title": f"t{i}", "artist": "a"} for i in range(1001)]
    assert client.post("/api/playlist/match", json={"entries": too_many}).status_code == 422
    assert client.post("/api/playlist/match", json={"entries": []}).status_code == 422


def test_match_treats_a_spotify_url_as_an_ordinary_string(client):
    """No request ever leaves the server for a pasted link: a URL in a title is
    matched like any other text and nothing names Spotify in the route."""
    captured = {}
    async def fake(entries):
        captured["entries"] = entries
        return [{"state": "unavailable", "track_id": None, "plex_held": False,
                 "title": e["title"], "artist": e.get("artist"), "album": None,
                 "duration_ms": None, "entry_title": e["title"], "entry_artist": e.get("artist")}
                for e in entries]
    with patch("app.api.playlist.match_entries", AsyncMock(side_effect=fake)):
        resp = client.post("/api/playlist/match", json={"entries": [
            {"title": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "artist": None},
        ]})
    assert resp.status_code == 200
    assert resp.json()["rows"][0]["state"] == "unavailable"
    assert captured["entries"][0]["title"].startswith("https://")


def test_playlist_route_module_makes_no_outbound_requests():
    """Structural pin for the no-Spotify-read decision: the route module and
    the playlist package import no HTTP client and name no Spotify host."""
    root = pathlib.Path(__file__).parent.parent
    sources = [root / "app" / "api" / "playlist.py",
               *sorted((root / "app" / "playlist").glob("*.py"))]
    for src in sources:
        text = src.read_text(encoding="utf-8")
        for needle in ("httpx", "aiohttp", "urllib.request", "requests", "spotify.com"):
            assert needle not in text, f"{src.name} mentions {needle}"


# ── YouTube playlist links ─────────────────────────────────────────────────────

YT_KEY = "AIzaFAKE-route-test-key-0001"
YT_PL = "PLfictional0123456789"
YT_LINK = f"have a listen https://music.youtube.com/playlist?list={YT_PL}&si=x1"


def _yt_playlist():
    from app.playlist.parse import ParsedPlaylist, PlaylistEntry
    return ParsedPlaylist(
        name="Rooftop Party Mix",
        entries=[PlaylistEntry(title="Night Ferry", artist="Velvet Static",
                               artists=["Velvet Static"], primary_artist="Velvet Static"),
                 PlaylistEntry(title="Deleted video", artist=None, unavailable=True)],
        truncated=False, source="youtube", source_id=YT_PL)


def _yt(client, text, key=YT_KEY, reader=None):
    reader = reader or AsyncMock(return_value=_yt_playlist())
    with patch("app.database.get_youtube_api_key", AsyncMock(return_value=key)), \
         patch("app.api.playlist.read_playlist", reader):
        return client.post("/api/playlist/youtube", json={"url": text}), reader


def test_a_youtube_link_returns_the_import_shape_with_its_source(client):
    resp, reader = _yt(client, YT_LINK)
    assert resp.status_code == 200
    body = resp.json()
    assert body["truncated"] is False
    [pl] = body["playlists"]
    assert pl["name"] == "Rooftop Party Mix"
    assert pl["source"] == "youtube" and pl["source_id"] == YT_PL
    assert pl["entries"][0]["title"] == "Night Ferry"
    assert pl["entries"][1]["unavailable"] is True
    reader.assert_awaited_once_with(YT_PL, YT_KEY)
    assert YT_KEY not in resp.text


def test_without_a_stored_key_the_link_is_refused_and_nothing_is_read(client):
    resp, reader = _yt(client, YT_LINK, key=None)
    assert resp.status_code == 403
    assert resp.json()["detail"]["category"] == "no_key"
    reader.assert_not_awaited()


@pytest.mark.parametrize("text, category", [
    ("https://www.youtube.com/watch?v=RDdQw4w9WgXc&list=RDdQw4w9WgXcQ", "personal_list"),
    ("https://www.youtube.com/playlist?list=WL", "personal_list"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "not_playlist"),
    ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "not_playlist"),
])
def test_links_refused_locally_never_reach_the_reader(client, text, category):
    resp, reader = _yt(client, text)
    assert resp.status_code == 400
    assert resp.json()["detail"]["category"] == category
    reader.assert_not_awaited()


@pytest.mark.parametrize("category, status, fragment", [
    ("not_found", 404, "private or doesn't exist (public and unlisted playlists work)"),
    ("quota", 502, "daily limit for this host is used up"),
    ("key_refused", 502, "refused the host's YouTube key"),
    ("unreachable", 502, "could not be reached, try again in a minute"),
    ("empty", 400, "no videos to match"),
])
def test_reader_failures_map_to_status_and_guest_sentence(client, category, status, fragment):
    from app.youtube.links import YouTubeReadError
    resp, _ = _yt(client, YT_LINK, reader=AsyncMock(side_effect=YouTubeReadError(category)))
    assert resp.status_code == status
    detail = resp.json()["detail"]
    assert detail["category"] == category
    assert fragment in detail["message"]


def test_an_oversized_link_body_is_refused_before_parsing(client):
    resp, reader = _yt(client, "https://www.youtube.com/playlist?list=" + "A" * 3000)
    assert resp.status_code in (413, 422)
    reader.assert_not_awaited()


def test_match_treats_a_youtube_url_as_an_ordinary_string(client):
    captured = {}
    async def fake(entries):
        captured["entries"] = entries
        return [{"state": "unavailable", "track_id": None, "plex_held": False,
                 "title": e["title"], "artist": e.get("artist"), "album": None,
                 "duration_ms": None, "entry_title": e["title"], "entry_artist": e.get("artist")}
                for e in entries]
    with patch("app.api.playlist.match_entries", AsyncMock(side_effect=fake)):
        resp = client.post("/api/playlist/match", json={"entries": [
            {"title": f"https://www.youtube.com/playlist?list={YT_PL}", "artist": None},
        ]})
    assert resp.status_code == 200
    assert captured["entries"][0]["title"].startswith("https://www.youtube.com/")


def test_the_match_route_carries_the_unavailable_mark_to_the_matcher(client):
    captured = {}
    async def fake(entries):
        captured["entries"] = entries
        return []
    with patch("app.api.playlist.match_entries", AsyncMock(side_effect=fake)):
        resp = client.post("/api/playlist/match", json={"entries": [
            {"title": "Deleted video", "artist": None, "unavailable": True},
            {"title": "Night Ferry", "artist": "Velvet Static"},
        ]})
    assert resp.status_code == 200
    assert [e["unavailable"] for e in captured["entries"]] == [True, False]


# The one outside host this feature may contact, and the one module allowed to.
_YT_API_HOST = "www.googleapis.com"
_YT_CLIENT = pathlib.Path(__file__).parent.parent / "app" / "youtube" / "client.py"
_HOSTNAME = __import__("re").compile(r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|be|dev)\b")


def _api_host_offenders(files: dict[str, str]) -> list[str]:
    """Names of the files, other than the YouTube client, that name the Data
    API host."""
    return [name for name, text in files.items()
            if name != str(_YT_CLIENT) and _YT_API_HOST in text]


def test_only_the_youtube_client_contacts_the_data_api_host():
    """The reader is the one module that imports an HTTP client for this
    feature and the one file under app/ that names the API host; the shipped
    no-outbound scan above keeps the route module and the playlist package
    free of any HTTP client."""
    text = _YT_CLIENT.read_text(encoding="utf-8")
    assert "httpx" in text
    assert set(_HOSTNAME.findall(text)) == {_YT_API_HOST}
    root = pathlib.Path(__file__).parent.parent / "app"
    files = {str(p): p.read_text(encoding="utf-8") for p in root.rglob("*.py")}
    assert _api_host_offenders(files) == []


def test_the_host_scan_catches_a_planted_literal():
    planted = {str(_YT_CLIENT): "httpx " + _YT_API_HOST,
               "app/api/playlist.py": f'URL = "https://{_YT_API_HOST}/youtube/v3"'}
    assert _api_host_offenders(planted) == ["app/api/playlist.py"]


# ── security review follow-ups ────────────────────────────────────────────────

def test_a_deeply_nested_upload_is_a_400_not_a_server_error(client):
    resp = _upload(client, "nested.json", b"[" * 100000)
    assert resp.status_code == 400
    assert resp.json()["detail"]["category"] == "unreadable"


def test_an_upload_declaring_more_than_the_cap_is_refused_before_it_is_read(client):
    from app.playlist.parse import MAX_BYTES
    with patch("starlette.requests.Request.form") as form:
        resp = client.post("/api/playlist/import", content=b"x",
                           headers={"content-type": "multipart/form-data; boundary=b",
                                    "content-length": str(MAX_BYTES + 10 * 1024 * 1024)})
    assert resp.status_code == 413
    assert resp.json()["detail"]["category"] == "too_large"
    form.assert_not_called()


def test_an_upload_without_a_declared_length_is_refused(client):
    def chunks():
        yield b"--b\r\n"
    with patch("starlette.requests.Request.form") as form:
        resp = client.post("/api/playlist/import", content=chunks(),
                           headers={"content-type": "multipart/form-data; boundary=b"})
    assert resp.status_code == 411
    form.assert_not_called()


def test_a_hidden_tab_refuses_an_upload_before_reading_it(client):
    with patch("app.api.playlist._playlist_hidden_from", AsyncMock(return_value=True)), \
         patch("starlette.requests.Request.form") as form:
        resp = client.post("/api/playlist/import", content=b"x",
                           headers={"content-type": "multipart/form-data; boundary=b",
                                    "content-length": "999999999"})
    assert resp.status_code == 403
    form.assert_not_called()


def test_a_guest_gets_five_link_reads_a_minute(client):
    from app.api.playlist import _YOUTUBE_RATE_MAX
    for _ in range(_YOUTUBE_RATE_MAX):
        resp, _reader = _yt(client, YT_LINK)
        assert resp.status_code == 200
    resp, reader = _yt(client, YT_LINK)
    assert resp.status_code == 429
    assert resp.json()["detail"]["category"] == "rate_limited"
    reader.assert_not_awaited()


def test_the_hosts_own_link_reads_are_not_limited(client):
    from app.api.playlist import _YOUTUBE_RATE_MAX
    with patch("app.api.playlist._viewer_is_admin", AsyncMock(return_value=True)):
        for _ in range(_YOUTUBE_RATE_MAX + 2):
            resp, _reader = _yt(client, YT_LINK)
            assert resp.status_code == 200
