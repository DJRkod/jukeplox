"""Turn the admin password off from a shell on the host.

    python -m app.auth.recover

For an owner who has forgotten the password: afterwards, opening /admin from a
device on the LAN signs straight in, and a new password can be set in Setup.
Only someone with a shell on the host can run this, which keeps the password
off-switch inside the same trust boundary as the data directory itself.

This deliberately avoids importing ``app.config`` and ``app.database``: loading
the app's settings creates ``secret.key`` and opening the app's database creates
``jukeplox.db``, so a command pointed at the wrong data directory would quietly
build an empty install there and report that nothing needed recovering.
"""

import os
import sqlite3
import sys
import time
from pathlib import Path

PASSWORD_ENABLED_KEY = "admin_password_enabled"

# Same default as app.config.Settings.data_dir.
_DEFAULT_DATA_DIR = "/data"


def _turn_password_off(db_path: Path) -> bool:
    """Returns False when setup was never completed (nothing to recover)."""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=rw", uri=True, timeout=5)
    try:
        with conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'setup_complete'").fetchone()
            if not row or not row[0]:
                return False
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, '0') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (PASSWORD_ENABLED_KEY,),
            )
        return True
    finally:
        conn.close()


def main() -> int:
    db_path = Path(os.environ.get("DATA_DIR") or _DEFAULT_DATA_DIR) / "jukeplox.db"
    if not db_path.is_file():
        print(f"No Jukeplox database at {db_path}. Set DATA_DIR to the install's "
              "data directory, as the install guide shows.")
        return 1
    for attempt in range(2):
        try:
            turned_off = _turn_password_off(db_path)
            break
        except sqlite3.OperationalError as exc:
            if attempt == 0 and "locked" in str(exc):
                time.sleep(1)
                continue
            print(f"Could not update {db_path}: {exc}")
            return 1
    if not turned_off:
        print("First-run setup has not been completed, so there is no password "
              "to turn off.")
        return 0
    print("Admin password is now off. Open /admin from a device on your network "
          "and set a new password under Setup.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
