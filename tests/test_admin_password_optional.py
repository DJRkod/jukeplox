"""Optional admin password: automatic sign-in at /admin while it is off.

These drive the real page routes through the test client with the settings
store and session layer patched. They catch route branching and cookie
issuance; the transaction behind turning the password on and off is covered
against a real database in tests/test_auth.py.
"""

from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

LAN_CLIENT = ("192.168.1.30", 50000)


@pytest.fixture
def setup(request):
    """Patch the settings store and the session layer. Yields the store so a
    test can flip the password flag, and the create/clean mocks."""
    store = {"setup_complete": "1", "admin_password_enabled": "0"}

    async def fake_get(key, default=None):
        return store.get(key, default)

    async def fake_validate(token):
        return token == "valid-token"

    create = AsyncMock(return_value="new-token")
    clean = AsyncMock()
    with ExitStack() as stack:
        stack.enter_context(patch("app.database.get_setting", AsyncMock(side_effect=fake_get)))
        stack.enter_context(patch("app.auth.session.validate_session", side_effect=fake_validate))
        stack.enter_context(patch("app.auth.session.create_auto_session", create))
        stack.enter_context(patch("app.auth.session.clean_expired", clean))
        stack.enter_context(patch("app.config.settings.cookie_secure", False))
        yield store, create, clean


def _client(host="192.168.1.20", client=LAN_CLIENT):
    from app.main import app
    return TestClient(app, raise_server_exceptions=True, base_url=f"http://{host}",
                      client=client, follow_redirects=False)


# ── auto sign-in ──────────────────────────────────────────────────────────────

def test_password_off_signs_a_lan_browser_in_at_admin(setup):
    _, create, clean = setup
    resp = _client().get("/admin")
    assert resp.status_code == 200
    assert "jukeplox_session=new-token" in resp.headers["set-cookie"]
    create.assert_awaited_once()
    clean.assert_awaited_once()


@pytest.mark.parametrize("host", [
    "jukebox.lan", "jukeplox", "jukeplox.local", "box.home.arpa", "box.internal",
    "[fe80::1]:8080", "127.0.0.1", "localhost", "192.168.1.20:8080",
])
def test_local_looking_hosts_are_signed_in(setup, host):
    resp = _client(host=host).get("/admin")
    assert resp.status_code == 200
    assert "new-token" in resp.headers.get("set-cookie", "")


@pytest.mark.parametrize("host", ["jukebox.example.com", "8.8.8.8", "8.8.8.8:80"])
def test_other_hosts_get_the_login_form(setup, host):
    _, create, _ = setup
    resp = _client(host=host).get("/admin")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == "/admin/login"
    create.assert_not_awaited()
    login = _client(host=host).get("/admin/login")
    assert login.status_code == 200
    assert 'id="password"' in login.text


def test_a_connection_from_a_public_address_is_not_signed_in(setup):
    _, create, _ = setup
    resp = _client(client=("8.8.8.8", 50000)).get("/admin")
    assert resp.status_code in (302, 307)
    create.assert_not_awaited()


@pytest.mark.parametrize("header", [
    {"x-forwarded-for": "8.8.8.8"},
    {"forwarded": "for=8.8.8.8"},
    {"x-forwarded-host": "jukebox.example.com"},
    {"x-forwarded-proto": "https"},
    {"x-real-ip": "8.8.8.8"},
])
def test_a_proxied_request_is_not_signed_in(setup, header):
    _, create, _ = setup
    resp = _client().get("/admin", headers=header)
    assert resp.status_code in (302, 307)
    create.assert_not_awaited()


def test_an_install_set_up_for_an_https_proxy_is_not_signed_in(setup):
    """COOKIE_SECURE is the guides' signal for an HTTPS reverse proxy, which may
    forward requests without any forwarding header."""
    _, create, _ = setup
    with patch("app.config.settings.cookie_secure", True):
        resp = _client().get("/admin")
    assert resp.status_code in (302, 307)
    create.assert_not_awaited()


@pytest.mark.parametrize("host", ["[::1]", "jukebox.lan.", "JUKEBOX.LAN"])
def test_host_edge_forms_still_count_as_local(setup, host):
    assert "new-token" in _client(host=host).get("/admin").headers.get("set-cookie", "")


def test_password_off_sends_the_login_page_on_to_admin(setup):
    resp = _client().get("/admin/login")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == "/admin"


def test_password_on_keeps_the_login_flow(setup):
    store, create, _ = setup
    store["admin_password_enabled"] = "1"
    resp = _client().get("/admin")
    assert resp.headers["location"] == "/admin/login"
    assert _client().get("/admin/login").status_code == 200
    create.assert_not_awaited()


def test_password_never_set_reads_as_on(setup):
    store, create, _ = setup
    del store["admin_password_enabled"]
    resp = _client().get("/admin")
    assert resp.headers["location"] == "/admin/login"
    create.assert_not_awaited()


def test_before_setup_the_setup_form_shows_and_no_session_is_issued(setup):
    store, create, _ = setup
    del store["setup_complete"]
    assert _client().get("/admin").headers["location"] == "/admin/login"
    login = _client().get("/admin/login")
    assert login.status_code == 200
    assert 'id="setup-password"' in login.text
    create.assert_not_awaited()


def test_an_expired_cookie_gets_a_fresh_session(setup):
    _, create, _ = setup
    c = _client()
    c.cookies.set("jukeplox_session", "expired-token")
    resp = c.get("/admin")
    assert resp.status_code == 200
    create.assert_awaited_once()


def test_a_valid_cookie_gets_no_second_session(setup):
    _, create, _ = setup
    c = _client()
    c.cookies.set("jukeplox_session", "valid-token")
    assert c.get("/admin").status_code == 200
    create.assert_not_awaited()


# ── what auto sign-in does not change ─────────────────────────────────────────

def test_admin_api_and_websocket_still_need_the_cookie(setup):
    c = _client()
    assert c.get("/admin/settings").status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc:
        with c.websocket_connect("/admin/ws") as ws:
            ws.receive_text()
    assert exc.value.code == 4401


def test_a_guest_who_never_opens_admin_stays_a_guest(setup):
    with patch("app.database.get_ratings_visible_to_guests", AsyncMock(return_value=False)), \
         patch("app.database.get_all_ratings", AsyncMock(return_value={"t1": 5})):
        resp = _client().get("/api/track-ratings")
    assert resp.status_code == 200
    assert resp.json() == {}


# ── Sign out link and what guests can see ─────────────────────────────────────

def _sign_out_hidden(html: str) -> bool:
    return '<div class="logout" hidden>' in html


def test_sign_out_is_hidden_where_auto_sign_in_applies(setup):
    assert _sign_out_hidden(_client().get("/admin").text)


def test_sign_out_stays_for_a_password_session_from_a_non_local_address(setup):
    c = _client(host="jukebox.example.com")
    c.cookies.set("jukeplox_session", "valid-token")
    resp = c.get("/admin")
    assert resp.status_code == 200
    assert '<div class="logout">' in resp.text


def test_sign_out_shows_while_the_password_is_on(setup):
    store, _, _ = setup
    store["admin_password_enabled"] = "1"
    c = _client()
    c.cookies.set("jukeplox_session", "valid-token")
    assert '<div class="logout">' in c.get("/admin").text


def test_guests_are_not_told_whether_the_password_is_off(setup):
    body = _client().get("/api/appearance").json()
    assert not any("password" in key for key in body)
