"""How this app presents itself to the Hack2skill CDI portal.

`h2s_cdi_auth` is the portable half (do not edit it per-app); this file is the
part that describes *this* module: its pages, and which URL prefixes belong to
each page.

Adding a page:
  1. Add an entry to MODULE_PAGES.
  2. Add its URL prefix to PATH_PAGE_RULES.
  3. Guard its nav link in templates/base.html with ``{% if can('<pageId>') %}``.
Restart the app so the portal picks up the new page.
"""

from __future__ import annotations

import os

from fastapi import FastAPI

from app.h2s_cdi_auth import (
    AUTH_DISABLED,
    MODULE_ID,
    H2SCDIAuthMiddleware,
    register_with_portal,
)

# Each entry is a nav link in this app and a permission unit in the portal.
# "pageId" is what the portal stores in the JWT's moduleAccess list.
MODULE_PAGES: list[dict[str, str]] = [
    {"pageId": "dashboard", "label": "Dashboard", "path": "/dashboard"},
    {"pageId": "capacity", "label": "Team capacity", "path": "/dashboard/capacity"},
    {"pageId": "projects", "label": "Project bandwidth", "path": "/dashboard/projects"},
    {"pageId": "tickets", "label": "Open tickets", "path": "/dashboard/tickets"},
    {"pageId": "triage", "label": "Needs triage", "path": "/dashboard/triage"},
    {"pageId": "tuning", "label": "Tuning", "path": "/dashboard/tuning"},
]

# (URL prefix, pageId) — longest prefix wins. A pageId of None requires a valid
# portal session but no specific page grant.
PATH_PAGE_RULES: list[tuple[str, str | None]] = [
    ("/dashboard", "dashboard"),
    ("/dashboard/capacity", "capacity"),
    # A person's detail page is reached from the capacity views, so it shares
    # their grant rather than being its own permission.
    ("/dashboard/person", "capacity"),
    ("/dashboard/projects", "projects"),
    ("/dashboard/tickets", "tickets"),
    ("/dashboard/triage", "triage"),
    ("/dashboard/tuning", "tuning"),
    # The sync control sits in the topbar of every page, so any signed-in user
    # who can see a page can also refresh the data behind it.
    ("/dashboard/sync", None),
    ("/dashboard/sync-status", None),
    # The JSON API and its docs back the pages above; the pages already gate who
    # gets there, so these only need a valid session.
    ("/api", None),
    ("/docs", None),
    ("/redoc", None),
    ("/openapi.json", None),
]

PUBLIC_PATHS = ("/static", "/favicon.ico", "/health", "/login", "/logout")

# Prefixes that should get a 401 with JSON rather than a redirect to the portal.
API_PATHS = ("/api", "/openapi.json")


def install(app: FastAPI) -> None:
    """Put the portal session check in front of every route."""
    app.add_middleware(
        H2SCDIAuthMiddleware,
        public_paths=PUBLIC_PATHS,
        path_page_rules=PATH_PAGE_RULES,
        api_paths=API_PATHS,
        # "/" only redirects onward, and is not a page in the portal.
        default_page=None,
        page_paths={page["pageId"]: page["path"] for page in MODULE_PAGES},
    )


def register() -> bool:
    """Register this module and its pages with the portal (called at startup)."""
    port = os.getenv("PORT") or os.getenv("APP_PORT") or "4008"
    return register_with_portal(
        MODULE_PAGES,
        module_name=os.getenv("MODULE_NAME", "Bandwidth"),
        base_url=os.getenv("BASE_URL", f"http://127.0.0.1:{port}"),
    )


__all__ = [
    "API_PATHS",
    "AUTH_DISABLED",
    "MODULE_ID",
    "MODULE_PAGES",
    "PATH_PAGE_RULES",
    "PUBLIC_PATHS",
    "install",
    "register",
]
