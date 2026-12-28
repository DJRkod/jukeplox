import ipaddress
import time
from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel

from app import database
from app.auth import local as local_auth
from app.auth import session as session_mgr

router = APIRouter(prefix="/admin/auth", tags=["auth"])

# ── Brute-force guard ─────────────────────────────────────────────────────────
# In-process counter; resets on restart. Sufficient for single-host deployments.
_MAX_ATTEMPTS = 10
_LOCKOUT_SECONDS = 300
_fail_counts: dict[str, list[float]] = defaultdict(list)


def _check_rate_limit(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _LOCKOUT_SECONDS
    _fail_counts[ip] = [t for t in _fail_counts[ip] if t > cutoff]
    if len(_fail_counts[ip]) >= _MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many failed attempts — try again later")


def _record_failure(ip: str) -> None:
    _fail_counts[ip].append(time.monotonic())

SESSION_COOKIE = "jukeplox_session"

AdminPassword = Annotated[str, AfterValidator(local_auth.check_new_password)]


class PasswordBody(BaseModel):
    password: AdminPassword


def _set_session_cookie(response: Response, token: str) -> None:
    from app.config import settings
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


async def get_session_token(request: Request) -> str | None:
    return request.cookies.get(SESSION_COOKIE)


async def require_admin(request: Request) -> None:
    token = await get_session_token(request)
    if not token or not await session_mgr.validate_session(token):
        raise HTTPException(status_code=401, detail="Authentication required")


# ── automatic sign-in while the password is off ───────────────────────────────
# With the password off, opening /admin signs the browser in with an ordinary
# session. Only a request that is plainly from the LAN qualifies: the address
# the browser used looks local (blocks DNS rebinding, where an outside page
# points its own domain at the jukebox), the connection itself comes from a
# local address (blocks direct internet clients, which can send any Host), and
# it shows no sign of a reverse proxy: a forwarding header, or COOKIE_SECURE,
# which the install guides tell proxied HTTPS installs to set. A proxy that adds
# neither looks exactly like a LAN browser, which is why the guides say to keep
# the password on behind any proxy.
# Anything else gets the login form, where the stored password still works.

_FORWARDING_HEADERS = (
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-real-ip",
)
_LOCAL_NAME_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")


def _local_ip(text: str) -> bool | None:
    """True/False for an IP literal (loopback, private or link-local counts as
    local); None when ``text`` is not an IP address."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _host_looks_local(host_header: str | None) -> bool:
    host = (host_header or "").strip().lower()
    if host.startswith("["):  # [IPv6] or [IPv6]:port
        end = host.find("]")
        name = host[1:end] if end > 0 else ""
    elif host.count(":") == 1:  # name:port or IPv4:port
        name = host.split(":", 1)[0]
    else:
        name = host
    name = name.rstrip(".")
    if not name:
        return False
    as_ip = _local_ip(name)
    if as_ip is not None:
        return as_ip
    return "." not in name or name.endswith(_LOCAL_NAME_SUFFIXES)


def _request_is_local(request: Request) -> bool:
    from app.config import settings
    if settings.cookie_secure:
        return False
    if any(h in request.headers for h in _FORWARDING_HEADERS):
        return False
    if not request.client or not _local_ip(request.client.host):
        return False
    return _host_looks_local(request.headers.get("host"))


async def auto_sign_in_allowed(request: Request) -> bool:
    """The single check for automatic sign-in. The dashboard and login page
    both use it, so they can never redirect to each other in a loop, and the
    dashboard uses it to hide Sign out where signing out would sign straight
    back in."""
    if not _request_is_local(request):
        return False
    if not await _is_setup_complete():
        return False
    return not await local_auth.password_enabled()


async def _issue_session(response: Response) -> None:
    _set_session_cookie(response, await session_mgr.create_session())


async def start_auto_session(response: Response) -> bool:
    """Expired sessions are purged first so unattended visits cannot pile
    rows up. False when the password was turned on since the check."""
    await session_mgr.clean_expired()
    token = await session_mgr.create_auto_session()
    if token is None:
        return False
    _set_session_cookie(response, token)
    return True


# ── setup (first-run only) ────────────────────────────────────────────────────

async def _is_setup_complete() -> bool:
    return bool(await database.get_setting("setup_complete"))


@router.post("/setup")
async def setup(body: PasswordBody, response: Response):
    if await _is_setup_complete():
        raise HTTPException(status_code=403, detail="Setup already complete")
    await local_auth.set_password(body.password)
    await database.set_setting("setup_complete", "1")
    await _issue_session(response)
    return {"ok": True}


# ── local password ────────────────────────────────────────────────────────────

@router.post("/login/local")
async def login_local(body: PasswordBody, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    _check_rate_limit(ip)
    if not await local_auth.has_password():
        raise HTTPException(status_code=403, detail="No admin password configured")
    if not await local_auth.verify_password(body.password):
        _record_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid password")
    _fail_counts.pop(ip, None)
    await database.set_setting("setup_complete", "1")
    await _issue_session(response)
    return {"ok": True}


# ── set a new password (turn on / reset) and turn the password off ──────────
# A False from the auth layer means this session was signed out in the meantime.

@router.post("/password", dependencies=[Depends(require_admin)])
async def set_new_password(body: PasswordBody, request: Request):
    token = await get_session_token(request)
    if not await local_auth.replace_password(body.password, token):
        raise HTTPException(status_code=401, detail="Authentication required")
    return {"ok": True}


@router.post("/password/disable", dependencies=[Depends(require_admin)])
async def disable_password(request: Request):
    token = await get_session_token(request)
    if not await local_auth.disable_password(token):
        raise HTTPException(status_code=401, detail="Authentication required")
    # Lets the page hide Sign out without a second round trip.
    return {"ok": True, "admin_auto_sign_in": await auto_sign_in_allowed(request)}


# ── logout ────────────────────────────────────────────────────────────────────

@router.post("/logout")
async def logout(request: Request, response: Response):
    token = await get_session_token(request)
    if token:
        await session_mgr.invalidate_session(token)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}
