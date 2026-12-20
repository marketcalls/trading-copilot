"""Clear a login lockout by hand.

The login lock (5 failed attempts, then 15 minutes) lives on the user row.
If someone keeps the account locked, run this from the project folder:

    uv run python scripts/unlock_admin.py             # every account
    uv run python scripts/unlock_admin.py --user NAME # one account

It resets ``failed_logins`` and ``locked_until`` and touches nothing else.
It reads the database location from the same settings as the app (.env and
COPILOT_* variables) and needs no password: having shell access to the
project folder already means full control of the data.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings, get_settings  # noqa: E402
from app.db.repositories import users as users_repo  # noqa: E402
from app.db.session import make_engine, make_session_factory  # noqa: E402


def unlock_accounts(settings: Settings, username: str | None = None) -> int:
    """Reset lockout state; returns the number of accounts touched."""
    if not settings.db_path.exists():
        return 0
    engine = make_engine(settings.db_path)
    try:
        with make_session_factory(engine)() as db:
            count = users_repo.unlock(db, username)
            db.commit()
            return count
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--user", help="unlock only this username")
    args = parser.parse_args(argv)
    count = unlock_accounts(get_settings(), args.user)
    if count == 0:
        print("No matching account found; nothing changed.")
        return 1
    print(f"Cleared the login lock on {count} account(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
