from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

_settings = get_settings()

engine = create_engine(
    _settings.sqlalchemy_url,
    echo=_settings.db_echo,
    pool_size=_settings.db_pool_size,
    max_overflow=_settings.db_max_overflow,
    pool_pre_ping=True,
    future=True,
    # Fail fast when Postgres is unreachable: a dropped (rather than refused) connection
    # would otherwise block a request for the OS-level TCP timeout.
    connect_args={
        "connect_timeout": _settings.db_connect_timeout,
        "application_name": "jira-webhook-sync",
    },
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session: commits on success, rolls back on failure."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def create_all() -> None:
    from app import models  # noqa: F401  (ensure models are registered)

    models.Base.metadata.create_all(bind=engine)
