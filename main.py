"""Run the dashboard: `python main.py`.

Thin launcher around `app.main:app`. The FastAPI app itself lives in app/main.py;
this only parses a few flags and starts uvicorn.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start the Jira bandwidth dashboard.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--host",
        default=os.getenv("APP_HOST", "127.0.0.1"),
        help="interface to bind; these endpoints have no auth, so keep it local",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("APP_PORT", "4008"))
    )
    parser.add_argument(
        "--reload", action="store_true", help="restart when a source file changes"
    )
    parser.add_argument(
        "--open", action="store_true", help="open the dashboard in a browser"
    )
    parser.add_argument(
        "--log-level", default=os.getenv("LOG_LEVEL", "info").lower()
    )
    return parser.parse_args()


def check_database() -> str | None:
    """Return an error string if Postgres is unreachable, else None.

    Worth doing up front: without it the app starts fine and every page then
    fails with a stack trace that buries the actual cause.
    """
    from sqlalchemy import text

    from app.config import get_settings
    from app.db import engine

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return None
    except Exception as exc:
        return f"{get_settings().safe_sqlalchemy_url}\n  {exc}"


def main() -> int:
    # Settings read `.env` relative to the working directory, so anchor to the
    # project root and `python path/to/main.py` works from anywhere.
    os.chdir(PROJECT_ROOT)
    sys.path.insert(0, str(PROJECT_ROOT))

    args = parse_args()

    try:
        import uvicorn

        db_error = check_database()
    except ModuleNotFoundError as exc:
        venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        hint = (
            f"  {venv_python} main.py"
            if venv_python.exists()
            else f"  {sys.executable} -m pip install -r requirements.txt"
        )
        print(
            f"Missing dependency '{exc.name}'. This interpreter "
            f"({sys.executable}) is not the project's virtualenv.\n"
            f"Run it with:\n{hint}",
            file=sys.stderr,
        )
        return 1

    if db_error:
        print(f"Cannot reach the database:\n  {db_error}", file=sys.stderr)
        print(
            "\nCheck the DB_* values in .env, that PostgreSQL is running, and that "
            "`python -m scripts.init_db` has been run.",
            file=sys.stderr,
        )
        return 1

    url = f"http://{'localhost' if args.host in ('0.0.0.0', '127.0.0.1') else args.host}:{args.port}"
    print(f"Dashboard  {url}/dashboard", flush=True)
    print(f"API docs   {url}/docs", flush=True)

    if args.open:
        threading.Timer(1.5, webbrowser.open, args=[f"{url}/dashboard"]).start()

    uvicorn.run(
        "app.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
