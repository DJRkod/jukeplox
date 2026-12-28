import asyncio

import bcrypt

from app import database

_HASH_KEY = "admin_local_password_hash"

# bcrypt reads at most 72 bytes and the bcrypt package raises on longer input,
# so the limit is enforced up front as a validation error.
MAX_PASSWORD_BYTES = 72


def check_new_password(plain: str) -> str:
    if not plain:
        raise ValueError("Password must not be empty")
    if len(plain.encode()) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_BYTES} bytes")
    return plain


async def _hash(plain: str) -> str:
    # bcrypt is deliberately slow; keep it off the event loop that also
    # serves audio streams.
    return await asyncio.to_thread(
        lambda: bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode())


async def set_password(plain: str) -> None:
    await database.set_setting(_HASH_KEY, await _hash(plain))
    await database.set_setting(database.ADMIN_PASSWORD_ENABLED_KEY, "1")


async def verify_password(plain: str) -> bool:
    stored = await database.get_setting(_HASH_KEY)
    if not stored:
        return False
    return bcrypt.checkpw(plain.encode(), stored.encode())


async def has_password() -> bool:
    return bool(await database.get_setting(_HASH_KEY))


async def password_enabled() -> bool:
    return await database.get_admin_password_enabled()


async def replace_password(plain: str, keep_token: str) -> bool:
    """Serves both reset and turning the password back on: every session
    except ``keep_token`` is signed out. False when ``keep_token`` is no
    longer a valid session."""
    return await database.apply_admin_auth_change(
        keep_token,
        {_HASH_KEY: await _hash(plain), database.ADMIN_PASSWORD_ENABLED_KEY: "1"},
        sign_out_others=True,
    )


async def disable_password(keep_token: str) -> bool:
    """The stored hash is kept, so the login form still accepts it. False
    when ``keep_token`` is no longer a valid session."""
    return await database.apply_admin_auth_change(
        keep_token, {database.ADMIN_PASSWORD_ENABLED_KEY: "0"},
        sign_out_others=False,
    )
