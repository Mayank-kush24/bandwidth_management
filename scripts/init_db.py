"""Create the database (if missing) and all tables.

Usage: python -m scripts.init_db
"""

import sys

import psycopg
from sqlalchemy.engine import make_url

from app.config import get_settings
from app.db import create_all


def ensure_database_exists() -> None:
    settings = get_settings()
    url = make_url(settings.sqlalchemy_url)
    target = url.database
    if not target:
        raise SystemExit("No database name configured (set DB_NAME in .env)")

    print(f"Connecting to {settings.safe_sqlalchemy_url}")
    # Connect to the maintenance database, since the target may not exist yet.
    # Keyword args (not a DSN string) so spaces or quotes in the password are safe.
    with psycopg.connect(
        host=url.host or "localhost",
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        dbname="postgres",
        connect_timeout=settings.db_connect_timeout,
        autocommit=True,
    ) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (target,)
        ).fetchone()
        if exists:
            print(f"Database '{target}' already exists")
            return
        # Identifier, not a value, so it cannot be parameterized; quote it instead.
        connection.execute(f'CREATE DATABASE "{target}"')
        print(f"Created database '{target}'")


def main() -> int:
    try:
        ensure_database_exists()
    except psycopg.OperationalError as exc:
        print(f"Could not reach PostgreSQL: {exc}", file=sys.stderr)
        print(
            "Check DB_HOST / DB_PORT / DB_USER / DB_PASSWORD in .env and that the "
            "server is running.",
            file=sys.stderr,
        )
        return 1
    create_all()
    print("All tables created / verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
