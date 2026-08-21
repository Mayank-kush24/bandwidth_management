import logging
from contextlib import asynccontextmanager
from pathlib import Path

import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import cdi
from app.config import get_settings
from app.db import create_all, engine
from app.h2s_cdi_auth import (
    AUTH_DISABLED,
    COOKIE_NAME,
    get_login_url,
    get_portal_dashboard_url,
)
from app.routers import bandwidth, dashboard, data, sync

settings = get_settings()
logging.basicConfig(
    level=settings.log_level.upper(),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.auto_create_tables:
        create_all()
        logger.info("Database schema ready")
    if AUTH_DISABLED:
        logger.warning(
            "H2S_CDI_AUTH_DISABLED is set: serving every page without a portal "
            "session. Never run this way on a reachable host."
        )
    else:
        # A blocking HTTP call, but it is bounded and runs once per boot.
        await anyio.to_thread.run_sync(cdi.register)

    from app.services.scheduler import start_auto_refresh

    start_auto_refresh(
        interval_minutes=settings.auto_refresh_minutes,
        initial_delay_seconds=settings.auto_refresh_initial_delay_seconds,
    )
    yield
    engine.dispose()


app = FastAPI(
    title="Jira Bandwidth Service",
    description=(
        "Pulls issue data from the Jira REST API into PostgreSQL, "
        "scores employee bandwidth from ticket weights, and serves a dashboard."
    ),
    version="2.1.0",
    lifespan=lifespan,
)

cdi.install(app)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(sync.router)
app.include_router(data.router)
app.include_router(bandwidth.router)
app.include_router(dashboard.router)


@app.get("/health", tags=["ops"])
def health() -> dict:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except Exception as exc:
        logger.error("Health check failed: %s", exc)
        return {"status": "degraded", "database": f"error: {exc}"}


@app.get("/login", include_in_schema=False)
def login(request: Request) -> RedirectResponse:
    """Sign-in lives in the portal; this app never sees credentials."""
    return RedirectResponse(get_login_url(request))


@app.get("/logout", include_in_schema=False)
def logout(request: Request) -> RedirectResponse:
    """Drop the portal session cookie, then hand back to the portal."""
    response = RedirectResponse(get_portal_dashboard_url(request))
    response.delete_cookie(COOKIE_NAME, path="/")
    return response
