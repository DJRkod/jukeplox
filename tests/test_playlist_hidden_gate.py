"""The server enforces a hidden Playlist tab.

While the host has hidden the Playlist tab (``facet_playlist`` stored as "0"),
a guest's export upload, YouTube link read and Add all are refused with a 403
the page can name, so a guest page that has not yet heard about the hide
cannot keep spending YouTube quota or filling the queue. The host's own
Playlist tab calls the same routes, so an admin session passes. Matching
stays open: it costs no quota and reads only the local catalog.
"""

import io
import pathlib
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.test_api_guest import _wire_batch_tracks, mock_deps  # noqa: F401  (fixture)

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "playlist"
YT_LINK = "https://music.youtube.com/playlist?list=PLfictionalHiddenGate0001"


def _settings(**values):
    """get_setting backed by a fixed dict: unset keys read as None."""
    async def get_setting(key):
        return values.get(key)
    return patch("app.database.get_setting", AsyncMock(side_effect=get_setting))


def _hidden():
    return _settings(facet_playlist="0")


def _as_admin(admin: bool):
    return patch("app.api.guest._viewer_is_admin", AsyncMock(return_value=admin))


@pytest.fixture
def client(mock_deps):  # noqa: F811
    from app.main import app
    return TestClient(app, raise_server_exceptions=True)


def _upload(client):
    data = (FIXTURES / "watsonbox.csv").read_bytes()
    return client.post("/api/playlist/import",
                       files={"file": ("Rooftop.csv", io.BytesIO(data), "text/csv")})


def _youtube(client, reader):
    from app.playlist.parse import ParsedPlaylist, PlaylistEntry
    reader.return_value = ParsedPlaylist(
        name="Rooftop Party Mix",
        entries=[PlaylistEntry(title="Night Ferry", artist="Velvet Static",
                               artists=["Velvet Static"], primary_artist="Velvet Static")],
        truncated=False, source="youtube", source_id="PLfictionalHiddenGate0001")
    with patch("app.database.get_youtube_api_key", AsyncMock(return_value="fake-key")), \
         patch("app.api.playlist.read_playlist", reader):
        return client.post("/api/playlist/youtube", json={"url": YT_LINK})


def _assert_playlist_hidden(resp):
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["category"] == "playlist_hidden"
    assert detail["message"]


# ── guest refused ────────────────────────────────────────────────────────────

def test_guest_upload_refused_while_tab_hidden(client):
    with _hidden(), _as_admin(False):
        _assert_playlist_hidden(_upload(client))


def test_guest_link_read_refused_before_youtube_is_asked(client):
    reader = AsyncMock()
    with _hidden(), _as_admin(False):
        _assert_playlist_hidden(_youtube(client, reader))
    reader.assert_not_awaited()


async def test_guest_add_all_refused_while_tab_hidden(client, mock_deps):  # noqa: F811
    qe, plex = mock_deps
    _wire_batch_tracks(plex, ["t0", "t1"])
    with _hidden(), _as_admin(False), \
         patch("app.database.get_guest_bulk_add", AsyncMock(return_value=True)):
        resp = client.post("/api/queue/batch", json={"track_ids": ["t0", "t1"]})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "playlist_hidden"
    assert qe.queue == []


async def test_hidden_tab_wins_over_bulk_add_off(client, mock_deps):  # noqa: F811
    """A stale page with both off converges on the hide, not on a bulk-add
    message that would tell the guest the tab still exists."""
    qe, plex = mock_deps
    _wire_batch_tracks(plex, ["t0"])
    with _hidden(), _as_admin(False), \
         patch("app.database.get_guest_bulk_add", AsyncMock(return_value=False)):
        resp = client.post("/api/queue/batch", json={"track_ids": ["t0"]})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "playlist_hidden"


def test_guest_match_still_works_while_tab_hidden(client):
    with _hidden(), _as_admin(False), \
         patch("app.api.playlist.match_entries", AsyncMock(return_value=[])), \
         patch("app.database.get_pattern_rules", AsyncMock(return_value=[])):
        resp = client.post("/api/playlist/match",
                           json={"entries": [{"title": "Night Ferry", "artist": "Velvet Static"}]})
    assert resp.status_code == 200, resp.text


# ── admin passes ─────────────────────────────────────────────────────────────

def test_admin_upload_passes_while_tab_hidden(client):
    with _hidden(), _as_admin(True):
        resp = _upload(client)
    assert resp.status_code == 200, resp.text
    assert resp.json()["playlists"]


def test_admin_link_read_passes_while_tab_hidden(client):
    reader = AsyncMock()
    with _hidden(), _as_admin(True):
        resp = _youtube(client, reader)
    assert resp.status_code == 200, resp.text
    reader.assert_awaited_once()


async def test_admin_add_all_passes_while_tab_hidden(client, mock_deps):  # noqa: F811
    qe, plex = mock_deps
    _wire_batch_tracks(plex, ["t0", "t1"])
    with _hidden(), _as_admin(True):
        resp = client.post("/api/queue/batch", json={"track_ids": ["t0", "t1"]})
    assert resp.status_code == 200, resp.text
    assert [i.track_id for i in qe.queue] == ["t0", "t1"]


# ── visible tab: the gate is inert ───────────────────────────────────────────

def test_guest_upload_passes_while_tab_visible(client):
    with _settings(facet_playlist="1"), _as_admin(False):
        resp = _upload(client)
    assert resp.status_code == 200, resp.text
