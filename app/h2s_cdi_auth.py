"""Hack2skill CDI portal auth for this FastAPI app.

A port of the shared Flask helper (`module_template/h2s_cdi_auth.py`) onto
Starlette. The behaviour it implements is the portal's contract, so keep it in
step with the Flask original rather than tailoring it to this app:

  - The portal issues one JWT per login, in the ``h2s_cdi_session`` cookie.
  - Opening the module from the portal dashboard refreshes that cookie with the
    caller's current page permissions, then redirects here.
  - Every request is checked against ``moduleAccess[H2S_CDI_MODULE_ID]``: the
    list of page ids this user may see. ``null`` means all pages, ``[]`` none.
  - An expired or unsigned cookie sends the browser to ``/auth/refresh`` on the
    portal, which re-mints it or bounces to login.

Required env (legacy ``JARVIS_*`` aliases also accepted):

    H2S_CDI_MODULE_ID           slug registered in the portal, e.g. bandwidth
    H2S_CDI_JWT_SECRET          same bytes as the portal's H2S_CDI_JWT_SECRET
    H2S_CDI_REGISTRATION_SECRET portal's MODULE_REGISTRATION_SECRET
    H2S_CDI_URL                 public portal URL, e.g. https://h2s.tech
    H2S_CDI_INTERNAL_URL        optional: portal URL reachable from this host
    APPLICATION_ROOT            path prefix nginx serves this app under
"""

from __future__ import annotations

import logging
import os
from contextvars import ContextVar
from pathlib import Path

import httpx
import jwt
from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

COOKIE_NAME = "h2s_cdi_session"

# Settings below are read once, at import. Anchored to the project root so the
# values do not depend on the working directory uvicorn was started from.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value is not None and str(value).strip() != "":
            return value.strip()
    return default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


JWT_SECRET = _env_first("H2S_CDI_JWT_SECRET", "JARVIS_JWT_SECRET")
MODULE_ID = _env_first("H2S_CDI_MODULE_ID", "JARVIS_MODULE_ID")
PORTAL_URL = _env_first("H2S_CDI_URL", "JARVIS_URL", default="http://localhost:5050").rstrip("/")
INTERNAL_URL = (
    _env_first("H2S_CDI_INTERNAL_URL", "JARVIS_INTERNAL_URL") or PORTAL_URL
).rstrip("/")
REGISTRATION_SECRET = _env_first(
    "H2S_CDI_REGISTRATION_SECRET", "JARVIS_REGISTRATION_SECRET"
)
PUBLIC_BROWSER_URL = _env_first("H2S_CDI_PUBLIC_URL", "JARVIS_PUBLIC_URL").rstrip("/")

# Everything behind the portal is a page in the portal's permission model, so the
# default is on. The escape hatch exists for local work against a machine that
# cannot reach the portal (and for scripts/smoke_pages.py).
AUTH_DISABLED = _bool_env("H2S_CDI_AUTH_DISABLED", default=False)

APPLICATION_ROOT = _env_first("APPLICATION_ROOT")
if APPLICATION_ROOT and not APPLICATION_ROOT.startswith("/"):
    APPLICATION_ROOT = "/" + APPLICATION_ROOT
APPLICATION_ROOT = APPLICATION_ROOT.rstrip("/")

# Flask keeps the live request in a thread local; Starlette has no equivalent, so
# the middleware parks it here for get_portal_url() and friends.
_current_request: ContextVar[Request | None] = ContextVar(
    "h2s_cdi_current_request", default=None
)


# ---------------------------------------------------------------------------
# Portal URLs
# ---------------------------------------------------------------------------

def _browser_portal_base(request: Request | None = None) -> str:
    """Portal origin to use in links and redirects the browser will follow.

    Behind the CDI nginx proxy the client's own origin arrives in
    ``X-Forwarded-Host``, so links keep working even when ``H2S_CDI_URL`` is a
    localhost address used only for registration. ``H2S_CDI_PUBLIC_URL`` forces
    the value when this app sits behind some other proxy.
    """
    if PUBLIC_BROWSER_URL:
        return PUBLIC_BROWSER_URL
    request = request or _current_request.get()
    if request is not None and (request.headers.get("x-forwarded-prefix") or "").strip():
        proto = (
            request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
        ).split(",")[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "https"
        host = (
            request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        ).split(",")[0].strip()
        if host:
            return f"{proto}://{host}"
    return PORTAL_URL


def get_portal_url(request: Request | None = None) -> str:
    """Portal base URL for redirects and template links."""
    return _browser_portal_base(request)


def get_portal_dashboard_url(request: Request | None = None) -> str:
    """The "Back to CDI dashboard" target."""
    return f"{get_portal_url(request)}/dashboard"


def get_login_url(request: Request | None = None) -> str:
    return f"{get_portal_url(request)}/login"


def _refresh_url(request: Request | None = None) -> str:
    return f"{get_portal_url(request)}/auth/refresh?module={MODULE_ID}"


# ---------------------------------------------------------------------------
# Token and permissions
# ---------------------------------------------------------------------------

def decode_token(token: str) -> dict | None:
    if not JWT_SECRET:
        return None
    try:
        return jwt.decode(
            token, JWT_SECRET, algorithms=["HS256"], options={"verify_exp": True}
        )
    except Exception:
        return None


def get_user(request: Request | None = None) -> dict | None:
    request = request or _current_request.get()
    if request is None:
        return None
    return getattr(request.state, "user", None)


def get_module_pages(user: dict | None = None) -> list[str] | None:
    """Page ids this user may open in this module.

    ``None`` means unrestricted (admin, or the portal sent null); ``[]`` means no
    access at all.
    """
    if user is None:
        user = get_user()
    if user is None:
        return []
    if user.get("isAdmin"):
        return None
    module_access = user.get("moduleAccess") or {}
    if not isinstance(module_access, dict):
        return []
    wanted = MODULE_ID.strip().lower()
    if not wanted:
        return []
    for key, value in module_access.items():
        if (key or "").strip().lower() == wanted:
            if value is None:
                return None
            return value if isinstance(value, list) else []
    return []


def get_module_event_allowlist(user: dict | None = None) -> list[str] | None:
    """Initiative names this user may see, for modules that filter by event.

    ``None`` means unrestricted.
    """
    if user is None:
        user = get_user()
    if user is None:
        return []
    if user.get("isAdmin"):
        return None
    raw = user.get("moduleEventAccess") or {}
    if not isinstance(raw, dict):
        return None
    wanted = MODULE_ID.strip().lower()
    if not wanted:
        return None
    for key, value in raw.items():
        if (key or "").strip().lower() == wanted:
            if value is None:
                return None
            return value if isinstance(value, list) else []
    return None


def can_view(page_id: str, user: dict | None = None) -> bool:
    if AUTH_DISABLED:
        return True
    pages = get_module_pages(user)
    return pages is None or page_id in pages


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _normalize(path: str | None) -> str:
    path = (path or "").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    return path


def _prefix_matches(path: str, prefix: str) -> bool:
    """True when path is exactly prefix, or sits under it."""
    path = _normalize(path)
    prefix = _normalize(prefix).rstrip("/")
    if not prefix:
        return path == "/"
    return path == prefix or path.startswith(prefix + "/")


def _resolve_page(
    path: str,
    rules: list[tuple[str, str | None]],
    default_page: str | None,
) -> str | None:
    """Longest matching prefix wins; no match falls back to default_page."""
    for prefix, page_id in sorted(
        rules, key=lambda rule: len(_normalize(rule[0]).rstrip("/")), reverse=True
    ):
        if _prefix_matches(path, prefix):
            return page_id
    return default_page


def mount_prefix(request_or_scope: Request | Scope) -> str:
    """The path prefix this app is served under, ready to prepend to a URL."""
    scope = (
        request_or_scope.scope
        if isinstance(request_or_scope, Request)
        else request_or_scope
    )
    return (scope.get("root_path") or "").rstrip("/")


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

class H2SCDIAuthMiddleware:
    """Verify the portal cookie on every request, and honour the mount prefix.

    public_paths     prefixes that skip auth entirely (health, static, login)
    path_page_rules  (prefix, pageId) pairs; pageId None = valid JWT is enough
    api_paths        prefixes answered with 401 JSON instead of a redirect
    default_page     pageId for paths no rule matched
    page_paths       pageId -> URL, used to send a refused user somewhere they
                     are allowed. Page ids need not look like their URLs.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        public_paths: tuple[str, ...] = (),
        path_page_rules: list[tuple[str, str | None]] | None = None,
        api_paths: tuple[str, ...] = (),
        default_page: str | None = None,
        page_paths: dict[str, str] | None = None,
    ) -> None:
        self.app = app
        self.public_paths = tuple(public_paths)
        self.path_page_rules = list(path_page_rules or [])
        self.api_paths = tuple(api_paths)
        self.default_page = default_page
        self.page_paths = dict(page_paths or {})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        self._apply_mount_prefix(scope)
        scope.setdefault("state", {})
        request = Request(scope, receive)
        token = _current_request.set(request)
        try:
            response = self._check(request)
            if response is not None:
                await response(scope, receive, send)
                return
            await self.app(scope, receive, send)
        finally:
            _current_request.reset(token)

    def _apply_mount_prefix(self, scope: Scope) -> None:
        """Make the request look the same however nginx was configured.

        Starlette expects root_path to be a prefix of the path: sub-apps such as
        the StaticFiles mount subtract it again to find their own route. A
        proxy_pass that ends in "/" strips the prefix before forwarding, which
        would break that, so put it back and let routing take it off once.
        """
        headers = Request(scope).headers
        prefix = (headers.get("x-forwarded-prefix") or "").strip().rstrip("/")
        if prefix and not prefix.startswith("/"):
            prefix = "/" + prefix
        prefix = prefix or APPLICATION_ROOT
        if not prefix:
            return

        scope["root_path"] = prefix
        path = scope.get("path") or "/"
        if path != prefix and not path.startswith(prefix + "/"):
            scope["path"] = prefix + path
            raw_path = scope.get("raw_path")
            if raw_path:
                scope["raw_path"] = prefix.encode("latin-1") + raw_path

    def _routing_path(self, request: Request) -> str:
        """Request path with the mount prefix removed, for matching rules."""
        path = _normalize(request.url.path)
        root = mount_prefix(request)
        if root:
            if path == root:
                return "/"
            if path.startswith(root + "/"):
                path = path[len(root) :]
        return _normalize(path)

    def _check(self, request: Request) -> Response | None:
        if request.method == "OPTIONS":
            return None

        path = self._routing_path(request)
        if any(_prefix_matches(path, p) for p in self.public_paths):
            return None

        if AUTH_DISABLED:
            request.state.user = None
            return None

        page = _resolve_page(path, self.path_page_rules, self.default_page)
        wants_json = any(_prefix_matches(path, p) for p in self.api_paths)

        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return self._bounce(request, _refresh_url(request), wants_json)

        payload = decode_token(token)
        if not payload:
            response = self._bounce(request, _refresh_url(request), wants_json)
            response.delete_cookie(COOKIE_NAME, path="/")
            return response

        request.state.user = payload

        # A valid portal session is not enough on its own: the user also has to
        # hold this module. Otherwise rules with no page id (the JSON API, the
        # docs) would be open to every signed-in portal user.
        allowed = get_module_pages(payload)
        if allowed is not None and not allowed:
            return self._bounce(
                request,
                get_portal_dashboard_url(request),
                wants_json,
                json_status=403,
                detail=f"No access to the {MODULE_ID!r} module",
            )

        if page and not can_view(page, payload):
            return self._bounce(
                request,
                self._first_allowed_url(request, payload),
                wants_json,
                json_status=403,
                detail=f"No access to the {page!r} page of this module",
            )

        return None

    def _first_allowed_url(self, request: Request, payload: dict) -> str:
        """Somewhere this user can actually go, for a refused request."""
        for page_id in get_module_pages(payload) or []:
            path = self.page_paths.get(page_id)
            if path:
                return f"{mount_prefix(request)}{path}"
        return get_portal_dashboard_url(request)

    def _bounce(
        self,
        request: Request,
        target: str,
        wants_json: bool,
        json_status: int = 401,
        detail: str = "Not authenticated with the CDI portal",
    ) -> Response:
        """Send the caller to the portal in whichever way it can follow.

        A plain 302 only works for a document request: XHR would follow it and
        swap portal HTML into the page, and fetch() callers want a status they
        can branch on.
        """
        if wants_json:
            return JSONResponse(
                {"detail": detail, "location": target}, status_code=json_status
            )
        if request.headers.get("hx-request") == "true":
            # htmx acts on HX-Redirect, and ignores bodies of error responses.
            return Response(status_code=204, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=302)


# ---------------------------------------------------------------------------
# Startup registration
# ---------------------------------------------------------------------------

def register_with_portal(
    pages: list[dict],
    module_name: str = "",
    base_url: str = "",
) -> bool:
    """Announce this module and its pages to the portal. Never fatal."""
    if not REGISTRATION_SECRET:
        logger.warning(
            "H2S_CDI_REGISTRATION_SECRET not set; module %r will not register",
            MODULE_ID or "?",
        )
        return False
    if not MODULE_ID:
        logger.warning("H2S_CDI_MODULE_ID not set; skipping portal registration")
        return False

    try:
        response = httpx.post(
            f"{INTERNAL_URL}/api/modules/register",
            json={
                "moduleId": MODULE_ID,
                "moduleName": module_name or MODULE_ID.upper(),
                "baseUrl": base_url,
                "pages": pages,
            },
            headers={"x-module-secret": REGISTRATION_SECRET},
            timeout=5,
        )
    except httpx.RequestError as exc:
        logger.warning(
            "Could not reach the CDI portal at %s (%s); registration skipped",
            INTERNAL_URL,
            exc,
        )
        return False

    if response.status_code == 200:
        data = response.json()
        logger.info(
            "Registered with CDI portal as %r: %s pages (%s new, %s archived)",
            MODULE_ID,
            data.get("pagesIncoming", 0),
            data.get("pagesNew", 0),
            data.get("pagesArchived", 0),
        )
        return True

    logger.warning(
        "CDI portal registration failed: HTTP %s — %s",
        response.status_code,
        response.text[:200],
    )
    return False


__all__ = [
    "AUTH_DISABLED",
    "COOKIE_NAME",
    "MODULE_ID",
    "H2SCDIAuthMiddleware",
    "can_view",
    "decode_token",
    "get_login_url",
    "get_module_event_allowlist",
    "get_module_pages",
    "get_portal_dashboard_url",
    "get_portal_url",
    "get_user",
    "mount_prefix",
    "register_with_portal",
]
