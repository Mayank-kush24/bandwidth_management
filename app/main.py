import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.config import get_settings
from app.db import create_all, engine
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
