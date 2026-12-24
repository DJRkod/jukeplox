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
