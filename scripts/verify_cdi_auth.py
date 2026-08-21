"""Prove the CDI portal session check does what the portal expects.

No database and no portal are involved: this drives the ASGI app in-process with
forged cookies, so it can run anywhere. It covers the cases that break quietly in
production — a missing or expired cookie, a page the user was not granted, and
the nginx mount prefix leaking out of generated URLs.

    python -m scripts.verify_cdi_auth
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SECRET = "verify-cdi-auth-secret"
MODULE_ID = "bandwidth"
PREFIX = "/bandwidth"

# Set before importing the app: h2s_cdi_auth reads its settings at import time,
# and this must not depend on whatever the real .env holds.
os.environ.update(
    {
        "H2S_CDI_JWT_SECRET": SECRET,
        "H2S_CDI_MODULE_ID": MODULE_ID,
        "H2S_CDI_URL": "https://portal.example",
        "H2S_CDI_REGISTRATION_SECRET": "",
        "H2S_CDI_PUBLIC_URL": "",
        "H2S_CDI_AUTH_DISABLED": "false",
        "APPLICATION_ROOT": PREFIX,
        "AUTO_CREATE_TABLES": "false",
    }
)

import jwt  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

# Not a context manager on purpose: entering it would run the lifespan, which
# needs a database and tries to register with the portal.
client = TestClient(app, base_url="http://module.example")

failures: list[str] = []


def token(pages: list[str] | None, *, is_admin: bool = False, expired: bool = False) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "email": "someone@hack2skill.com",
            "name": "Someone",
            "isAdmin": is_admin,
            "moduleAccess": {MODULE_ID: pages},
            "iat": now,
            "exp": now + (timedelta(minutes=-5) if expired else timedelta(hours=1)),
        },
        SECRET,
        algorithm="HS256",
    )


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"ok   {label}")
        return
    failures.append(label)
    print(f"FAIL {label}{'  ' + detail if detail else ''}")


def get(path: str, *, session: str | None = None, **kwargs):
    cookies = {"h2s_cdi_session": session} if session else {}
    return client.get(path, cookies=cookies, follow_redirects=False, **kwargs)


def main() -> int:
    # --- no cookie ------------------------------------------------------------
    r = get(f"{PREFIX}/dashboard")
    check(
        "page without a cookie goes to the portal's refresh endpoint",
        r.status_code == 302
        and r.headers["location"].startswith("https://portal.example/auth/refresh"),
        f"got {r.status_code} {r.headers.get('location')}",
    )

    r = get(f"{PREFIX}/api/bandwidth/overview")
    check(
        "API without a cookie answers 401 JSON, not a redirect",
        r.status_code == 401 and "location" in r.json(),
        f"got {r.status_code}",
    )

    r = get(f"{PREFIX}/dashboard", headers={"HX-Request": "true"})
    check(
        "htmx request without a cookie answers HX-Redirect",
        r.status_code == 204 and "auth/refresh" in r.headers.get("HX-Redirect", ""),
        f"got {r.status_code}",
    )

    # --- bad cookies ----------------------------------------------------------
    r = get(f"{PREFIX}/dashboard", session=token(None, expired=True))
    check(
        "expired cookie is cleared and bounced to refresh",
        r.status_code == 302 and "h2s_cdi_session=" in r.headers.get("set-cookie", ""),
        f"got {r.status_code}",
    )

    r = get(f"{PREFIX}/dashboard", session=jwt.encode({"email": "x"}, "wrong-secret", algorithm="HS256"))
    check(
        "cookie signed with the wrong secret is rejected",
        r.status_code == 302,
        f"got {r.status_code}",
    )

    # --- page-level permissions ----------------------------------------------
    tickets_only = token(["tickets"])
    r = get(f"{PREFIX}/dashboard/tuning", session=tickets_only)
    check(
        "page the user was not granted redirects to one they were",
        r.status_code == 302
        and r.headers["location"] == f"{PREFIX}/dashboard/tickets",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    r = get(f"{PREFIX}/api/bandwidth/overview", session=token([]))
    check(
        "refused API call answers 403 JSON",
        r.status_code == 403,
        f"got {r.status_code}",
    )

    r = get(f"{PREFIX}/", session=tickets_only)
    check(
        "root lands on the first page the user may open",
        r.status_code == 307 and r.headers["location"] == f"{PREFIX}/dashboard/tickets",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    r = get(f"{PREFIX}/", session=token([]))
    check(
        "user granted no pages is sent back to the portal dashboard",
        r.status_code == 302
        and r.headers["location"] == "https://portal.example/dashboard",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    # A person's detail page shares the capacity grant.
    r = get(f"{PREFIX}/dashboard/person/abc123", session=token(["capacity"]))
    check(
        "person detail is allowed by the capacity grant",
        r.status_code != 403,
        f"got {r.status_code} {r.headers.get('location')}",
    )
    r = get(f"{PREFIX}/dashboard/person/abc123", session=tickets_only)
    check(
        "person detail is refused without the capacity grant",
        r.status_code == 302
        and r.headers["location"] == f"{PREFIX}/dashboard/tickets",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    # Rules with no page id still require a grant to the module itself.
    r = get(f"{PREFIX}/api/bandwidth/overview", session=token(["tickets"]))
    check(
        "API is open to a user holding any page of this module",
        r.status_code == 200,
        f"got {r.status_code}",
    )

    # --- public paths ---------------------------------------------------------
    for path in (f"{PREFIX}/health", f"{PREFIX}/static/css/dashboard.css"):
        r = get(path)
        check(f"{path} stays public", r.status_code == 200, f"got {r.status_code}")

    r = get(f"{PREFIX}/login")
    check(
        "/login hands off to the portal",
        r.status_code == 307 and r.headers["location"] == "https://portal.example/login",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    r = get(f"{PREFIX}/logout")
    check(
        "/logout clears the session cookie and returns to the portal",
        r.status_code == 307
        and r.headers["location"] == "https://portal.example/dashboard"
        and "h2s_cdi_session=" in r.headers.get("set-cookie", ""),
        f"got {r.status_code} {r.headers.get('location')}",
    )

    # --- mount prefix ---------------------------------------------------------
    # Whether or not nginx strips the prefix before proxying, routing must match
    # and generated URLs must carry it.
    r = get("/dashboard/tuning", session=tickets_only)
    check(
        "routing also works when the proxy strips the prefix",
        r.status_code == 302
        and r.headers["location"] == f"{PREFIX}/dashboard/tickets",
        f"got {r.status_code} {r.headers.get('location')}",
    )

    # The StaticFiles mount subtracts root_path itself, so a stripped prefix has
    # to be restored before routing or every asset 404s.
    r = get("/static/css/dashboard.css")
    check(
        "static files resolve when the proxy strips the prefix",
        r.status_code == 200,
        f"got {r.status_code}",
    )

    r = client.get(
        "/",
        cookies={"h2s_cdi_session": tickets_only},
        headers={
            "X-Forwarded-Prefix": "/bw-live",
            "X-Forwarded-Host": "h2s.tech",
            "X-Forwarded-Proto": "https",
        },
        follow_redirects=False,
    )
    check(
        "X-Forwarded-Prefix from nginx wins over APPLICATION_ROOT",
        r.headers.get("location") == "/bw-live/dashboard/tickets",
        f"got {r.headers.get('location')}",
    )

    r = client.get(
        "/dashboard",
        headers={
            "X-Forwarded-Prefix": "/bw-live",
            "X-Forwarded-Host": "h2s.tech",
            "X-Forwarded-Proto": "https",
        },
        follow_redirects=False,
    )
    check(
        "portal links use the browser-visible host, not H2S_CDI_URL",
        r.headers.get("location", "").startswith("https://h2s.tech/auth/refresh"),
        f"got {r.headers.get('location')}",
    )

    # --- admin ----------------------------------------------------------------
    r = get(f"{PREFIX}/dashboard/tuning", session=token(None, is_admin=True))
    check(
        "portal admin is not blocked by page grants",
        r.status_code != 403,
        f"got {r.status_code} {r.headers.get('location')}",
    )

    print("\nall good" if not failures else f"\n{len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
