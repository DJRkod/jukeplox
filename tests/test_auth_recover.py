"""The host-side recovery command that turns the admin password off.

These run against a real database in a temp DATA_DIR. They catch the write,
the exit codes and the wrong-directory refusal; the `docker exec` path itself
is checked on the test rig.
"""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app import database
from app.auth import local as local_auth
from app.auth import recover
from app.config import Settings

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
async def data_dir(tmp_path, monkeypatch):
    """A real Jukeplox database with setup complete and the password on."""
    s = Settings(data_dir=tmp_path, secret_key="test", session_ttl_hours=8)
    monkeypatch.setattr(database, "settings", s)
    await database.init_db()
    try:
        await local_auth.set_password("abc")
        await database.set_setting("setup_complete", "1")
    finally:
        await database.close_db()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


def _setting(data_dir: Path, key: str):
    with sqlite3.connect(data_dir / "jukeplox.db") as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def test_recovery_turns_the_password_off_and_keeps_the_hash(data_dir, capsys):
    stored_hash = _setting(data_dir, "admin_local_password_hash")

    assert recover.main() == 0

    assert _setting(data_dir, "admin_password_enabled") == "0"
    assert _setting(data_dir, "admin_local_password_hash") == stored_hash
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) == 1
    assert "off" in out
    assert stored_hash not in out


def test_recovery_when_already_off_still_succeeds(data_dir):
    assert recover.main() == 0
    assert recover.main() == 0
    assert _setting(data_dir, "admin_password_enabled") == "0"


def test_recovery_before_setup_changes_nothing(data_dir, capsys):
    with sqlite3.connect(data_dir / "jukeplox.db") as conn:
        conn.execute("DELETE FROM settings WHERE key = 'setup_complete'")

    assert recover.main() == 0

    assert _setting(data_dir, "admin_password_enabled") == "1"
    assert "setup" in capsys.readouterr().out.lower()


def test_recovery_refuses_a_directory_with_no_database(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "not-the-data-dir"
    empty.mkdir()
    monkeypatch.setenv("DATA_DIR", str(empty))

    assert recover.main() != 0

    assert list(empty.iterdir()) == []
    assert str(empty / "jukeplox.db") in capsys.readouterr().out


def test_recovery_runs_as_a_module(data_dir):
    result = subprocess.run(
        [sys.executable, "-m", "app.auth.recover"], cwd=REPO,
        capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _setting(data_dir, "admin_password_enabled") == "0"


def test_recovery_writes_the_same_key_the_app_reads():
    assert recover.PASSWORD_ENABLED_KEY == database.ADMIN_PASSWORD_ENABLED_KEY
