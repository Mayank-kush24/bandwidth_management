"""Run the dashboard: `python main.py`.

Thin launcher around `app.main:app`. The FastAPI app itself lives in app/main.py;
this only parses a few flags and starts uvicorn.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent

# Before the defaults below are read, so APP_HOST and APP_PORT in .env take
# effect. Settings elsewhere parse .env themselves, which leaves os.environ empty.
load_dotenv(PROJECT_ROOT / ".env")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start the Jira bandwidth dashboard.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--host",
        default=os.getenv("APP_HOST", "0.0.0.0"),
        help="interface to bind; the portal's nginx has to be able to reach it",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("APP_PORT", "4008"))
    )
    # Default comes from APP_RELOAD in .env (true for local/LAN work). Explicit
    # flags win so a production host can run `python main.py --no-reload`.
    reload_default = _env_bool("APP_RELOAD", default=True)
    reload_group = parser.add_mutually_exclusive_group()
    reload_group.add_argument(
        "--reload",
        dest="reload",
        action="store_true",
        help="restart when a source/template/config file changes",
    )
    reload_group.add_argument(
        "--no-reload",
        dest="reload",
        action="store_false",
        help="disable auto-reload (use on a shared/production host)",
    )
    parser.set_defaults(reload=reload_default)
    parser.add_argument(
        "--open", action="store_true", help="open the dashboard in a browser"
    )
    parser.add_argument(
        "--log-level", default=os.getenv("LOG_LEVEL", "info").lower()
    )
    return parser.parse_args()


def lan_address() -> str:
    """The address other machines on the network reach this host on.

    Only used for the banner below: a bind address of 0.0.0.0 is not something
    anyone can paste into a browser.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            # Picks the interface the default route would use. Sends nothing.
            probe.connect(("8.8.8.8", 80))
            return probe.getsockname()[0]
        except OSError:
            return "localhost"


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

    host = lan_address() if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{host}:{args.port}"
    print(f"Dashboard  {url}/dashboard", flush=True)
    print(f"API docs   {url}/docs", flush=True)
    if args.reload:
        print("Reload     on  (edit app/, config/, templates, css, yml -> auto-restart)", flush=True)
    else:
        print("Reload     off", flush=True)

    if args.open:
        threading.Timer(1.5, webbrowser.open, args=[f"{url}/dashboard"]).start()

    run_kwargs: dict = {
        "app": "app.main:app",
        "host": args.host,
        "port": args.port,
        "reload": args.reload,
        "log_level": args.log_level,
    }
    if args.reload:
        # Watch the project root so .env and main.py count, but skip the
        # virtualenv and caches — a sync dumping into data/ must not bounce us.
        run_kwargs["reload_dirs"] = [str(PROJECT_ROOT)]
        run_kwargs["reload_includes"] = [
            "*.py",
            "*.html",
            "*.css",
            "*.js",
            "*.yml",
            "*.yaml",
            ".env",
        ]
        run_kwargs["reload_excludes"] = [
            "*/__pycache__/*",
            "*.pyc",
            ".venv/*",
            "*/.venv/*",
            "*.log",
            "*.xlsx",
            "*.csv",
        ]

    uvicorn.run(**run_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
