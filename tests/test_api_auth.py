"""Regression tests for auth API routes after Plex OAuth removal."""

import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture
def mock_session():
    async def fake_validate(token):
        return token == "valid-token"
    with patch("app.auth.session.validate_session", side_effect=fake_validate):
        yield


@pytest.fixture
def authed_client(mock_session):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=True)
    c.cookies.set("jukeplox_session", "valid-token")
    return c


# ── Removed Plex auth endpoints → 404 (AC2) ──────────────────────────────────

def test_plex_pin_endpoint_removed(client):
    resp = client.get("/admin/auth/plex/pin")
    assert resp.status_code == 404


def test_plex_poll_endpoint_removed(client):
    resp = client.get("/admin/auth/plex/poll/1?client_id=abc")
    assert resp.status_code == 404


# ── In-dashboard Plex connect unaffected (AC4) ────────────────────────────────

def test_plex_connect_pin_still_works(authed_client):
    with patch(
        "app.auth.plex_oauth.start_flow",
        AsyncMock(return_value={"id": 1, "code": "ABCD", "client_id": "x", "auth_url": "https://plex.tv"}),
    ):
        resp = authed_client.get("/admin/plex/connect/pin")
    assert resp.status_code == 200
    assert resp.json()["id"] == 1


# ── Local auth still works (AC3) ─────────────────────────────────────────────

def test_setup_still_works(client):
    with patch("app.database.get_setting", AsyncMock(return_value=None)), \
         patch("app.auth.local.set_password", AsyncMock()), \
         patch("app.database.set_setting", AsyncMock()), \
         patch("app.auth.session.create_session", AsyncMock(return_value="tok")), \
         patch("app.config.settings") as ms:
        ms.cookie_secure = False
        resp = client.post("/admin/auth/setup", json={"password": "hunter2-hunter2"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


# ── Password rule: no minimum length, not empty, at most 72 bytes ─────────────

def test_setup_accepts_a_three_character_password(client):
    with patch("app.database.get_setting", AsyncMock(return_value=None)), \
         patch("app.auth.local.set_password", AsyncMock()), \
         patch("app.database.set_setting", AsyncMock()), \
         patch("app.auth.session.create_session", AsyncMock(return_value="tok")), \
         patch("app.config.settings") as ms:
        ms.cookie_secure = False
        resp = client.post("/admin/auth/setup", json={"password": "abc"})
    assert resp.status_code == 200


@pytest.mark.parametrize("password", ["", "x" * 73])
def test_setup_rejects_empty_or_over_long_password(client, password):
    with patch("app.database.get_setting", AsyncMock(return_value=None)):
        resp = client.post("/admin/auth/setup", json={"password": password})
    assert resp.status_code == 422


def test_login_rejects_over_long_password_instead_of_erroring(client):
    resp = client.post("/admin/auth/login/local", json={"password": "x" * 73})
    assert resp.status_code == 422


def test_change_password_route_is_gone(authed_client):
    resp = authed_client.post(
        "/admin/auth/change-password",
        json={"current_password": "old", "new_password": "new"},
    )
    assert resp.status_code in (404, 405)


# ── Set a new password (turn on / reset) and turn the password off ────────────

def test_set_password_passes_the_callers_session(authed_client):
    replace = AsyncMock(return_value=True)
    with patch("app.auth.local.replace_password", replace):
        resp = authed_client.post("/admin/auth/password", json={"password": "jam"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    replace.assert_awaited_once_with("jam", "valid-token")
    assert "jukeplox_session" not in resp.headers.get("set-cookie", "")


def test_set_password_requires_a_session(client):
    resp = client.post("/admin/auth/password", json={"password": "jam"})
    assert resp.status_code == 401


@pytest.mark.parametrize("password", ["", "x" * 73])
def test_set_password_rejects_empty_or_over_long(authed_client, password):
    resp = authed_client.post("/admin/auth/password", json={"password": password})
    assert resp.status_code == 422


def test_set_password_refused_when_the_session_was_just_signed_out(authed_client):
    with patch("app.auth.local.replace_password", AsyncMock(return_value=False)):
        resp = authed_client.post("/admin/auth/password", json={"password": "jam"})
    assert resp.status_code == 401


def test_disable_passes_the_callers_session(authed_client):
    disable = AsyncMock(return_value=True)
    with patch("app.auth.local.disable_password", disable):
        resp = authed_client.post("/admin/auth/password/disable")
    assert resp.status_code == 200
    disable.assert_awaited_once_with("valid-token")


def test_disable_requires_a_session(client):
    resp = client.post("/admin/auth/password/disable")
    assert resp.status_code == 401


def test_disable_refused_when_the_session_was_just_signed_out(authed_client):
    with patch("app.auth.local.disable_password", AsyncMock(return_value=False)):
        resp = authed_client.post("/admin/auth/password/disable")
    assert resp.status_code == 401


def test_login_accepts_short_legacy_password(client):
    # Upgrade safety: an existing install with a pre-enforcement short password
    # must still log in; login has no minimum length.
    with patch("app.auth.local.has_password", AsyncMock(return_value=True)), \
         patch("app.auth.local.verify_password", AsyncMock(return_value=True)), \
         patch("app.database.set_setting", AsyncMock()), \
         patch("app.auth.session.create_session", AsyncMock(return_value="tok")), \
         patch("app.config.settings") as ms:
        ms.cookie_secure = False
        resp = client.post("/admin/auth/login/local", json={"password": "short"})
    assert resp.status_code == 200


def test_login_local_still_works(client):
    with patch("app.auth.local.has_password", AsyncMock(return_value=True)), \
         patch("app.auth.local.verify_password", AsyncMock(return_value=True)), \
         patch("app.database.set_setting", AsyncMock()), \
         patch("app.auth.session.create_session", AsyncMock(return_value="tok")), \
         patch("app.config.settings") as ms:
        ms.cookie_secure = False
        resp = client.post("/admin/auth/login/local", json={"password": "hunter2"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
