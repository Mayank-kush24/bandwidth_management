# Integrating an **existing** Flask app with Hack2skill CDI

Use this when you already have a working app and want it behind the portal as a module (`https://your-domain/<slug>/`), with unified login (`h2s_cdi_session` JWT).

For a **brand-new** app, it is easier to start from `module_template/` and its [README](module_template/README.md).

---

## TL;DR checklist

| # | Where | Action |
|---|--------|--------|
| 1 | **This repo** | Run `python scripts/copy_cdi_auth_into_module.py <path-to-your-app>` |
| 2 | **Your app** | Add dependencies: `PyJWT`, `requests`, `python-dotenv` (see `module_template/requirements.txt`) |
| 3 | **Your app** | Copy [module_template/.env.example](module_template/.env.example) → merge into your `.env` (5 required values) |
| 4 | **Your app** | Wire Flask: `ProxyFix`, `SCRIPT_NAME` / `APPLICATION_ROOT`, `register_with_portal`, `@h2s_cdi_auth_required` |
| 5 | **Portal UI** | Nginx Config → add service (slug = module id, port, host) → **Reload Nginx** |
| 6 | **Portal `.env`** | Add `MODULE_URL_<SLUG>=http://<PUBLIC_DOMAIN>/<slug>/` (slug uppercased, underscores; see below) |
| 7 | **Portal** | Restart portal; start your module app; open from **Dashboard** (not raw upstream URL) |

---

## 1. Copy auth files (automated)

From the **JARVIS / CDI repo root**:

```bash
python scripts/copy_cdi_auth_into_module.py D:\path\to\your_app
```

Overwrite existing copies:

```bash
python scripts/copy_cdi_auth_into_module.py D:\path\to\your_app --force
```

You get:

- `h2s_cdi_auth.py` — verify JWT, optional page checks, `register_with_portal`
- `jarvis_auth.py` — thin aliases if you prefer `jarvis_auth_required` / `register_with_jarvis`

---

## 2. Environment variables (your module `.env`)

**Minimum to set** (names are interchangeable per row):

| You set | Alternative names | Must match portal |
|--------|-------------------|-------------------|
| Module slug | `H2S_CDI_MODULE_ID` or `JARVIS_MODULE_ID` | Same as nginx **slug** (e.g. `aws`) |
| JWT secret | `H2S_CDI_JWT_SECRET` or `JARVIS_JWT_SECRET` | Same as portal `H2S_CDI_JWT_SECRET` / `JARVIS_JWT_SECRET` |
| Registration secret | `H2S_CDI_REGISTRATION_SECRET` or `JARVIS_REGISTRATION_SECRET` | Same as portal `MODULE_REGISTRATION_SECRET` |
| Public portal URL | `H2S_CDI_URL` or `JARVIS_URL` | Prefer browser-visible URL, e.g. `https://h2s.tech`. If you use `http://127.0.0.1:5050` here for registration only, links and redirects still resolve correctly **when nginx sets `X-Forwarded-Prefix`** (see generated JWT locations in [nginx_manager.py](nginx_manager.py)). |
| Internal portal URL (optional) | `H2S_CDI_INTERNAL_URL` or `JARVIS_INTERNAL_URL` | Where **this server** can POST `/api/modules/register` (often `http://127.0.0.1:5050` if portal is local) |
| Public URL override (optional) | `H2S_CDI_PUBLIC_URL` or `JARVIS_PUBLIC_URL` | Forces `get_portal_url()` / “Back to CDI dashboard” when you are not behind the stock CDI proxy headers |

**Strongly recommended:**

- `APPLICATION_ROOT=/<slug>` — same as module id with a leading slash (e.g. `/aws`)
- `BASE_URL=http://127.0.0.1:<your-port>` — what your app binds to

**Rule:** `H2S_CDI_MODULE_ID`, JWT secret, and registration secret must match the portal. Wrong JWT secret → redirect loops or 401-style behavior in the module.

Full annotated template: [module_template/.env.example](module_template/.env.example).

---

## 3. Portal configuration

### 3a. Nginx service (portal UI)

- **Slug** = `H2S_CDI_MODULE_ID` (lowercase, no spaces).
- **Port** = your app’s listen port.
- **Host** = IP/hostname nginx can reach (e.g. `127.0.0.1` or `192.168.x.x`).
- **Reload Nginx** after saving.

After the module has registered once with the portal, generated `nginx/proxy_routes.conf` uses the **JWT module** style (no `auth_request`; the app enforces the cookie).

### 3b. Dashboard “Launch” URL and redirects

In the **portal** `.env`, add one line per module (env key is derived from the slug):

- Slug `aws` → `MODULE_URL_AWS=http://h2s.tech/aws/`
- Slug `hr-portal` → `MODULE_URL_HR-PORTAL=http://h2s.tech/hr-portal/`  
  (hyphens preserved; key is `MODULE_URL_` + slug uppercased)

See [config.py](config.py) (`MODULE_URLS`). Restart the portal after editing.

### 3c. User access

- **Level 1:** grant the **service** (same slug) to users in **Users** (or access requests).
- **Level 2 (optional):** **Modules** → page-level permissions for non-admin users.

---

## 4. Code changes in your existing app

### 4a. Dependencies

```
pip install PyJWT requests python-dotenv
```

(or merge [module_template/requirements.txt](module_template/requirements.txt) into yours)

### 4b. Imports and registration

```python
from dotenv import load_dotenv
load_dotenv()

from werkzeug.middleware.proxy_fix import ProxyFix
from h2s_cdi_auth import (
    get_portal_url,
    get_module_pages,
    h2s_cdi_auth_required,
    register_with_portal,
)
```

At **startup** (after `app` exists), register pages with the portal:

```python
MODULE_PAGES = [
    {"pageId": "dashboard", "label": "Dashboard", "path": "/dashboard"},
    # one entry per route you protect with h2s_cdi_auth_required(page="...")
]

# After app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

APPLICATION_ROOT = (os.environ.get("APPLICATION_ROOT") or "").strip()
if APPLICATION_ROOT and not APPLICATION_ROOT.startswith("/"):
    APPLICATION_ROOT = "/" + APPLICATION_ROOT

@app.before_request
def _set_script_name():
    prefix = request.environ.get("HTTP_X_FORWARDED_PREFIX", "").strip().rstrip("/")
    if prefix and not prefix.startswith("/"):
        prefix = "/" + prefix
    if not prefix and APPLICATION_ROOT:
        prefix = APPLICATION_ROOT.rstrip("/")
    if prefix:
        request.environ["SCRIPT_NAME"] = prefix
```

At the bottom of `if __name__ == "__main__":` (or your factory’s startup hook):

```python
register_with_portal(
    MODULE_PAGES,
    module_name=os.environ.get("MODULE_NAME", "My App"),
    base_url=os.environ.get("BASE_URL", f"http://127.0.0.1:{port}"),
)
```

Every `pageId` in `MODULE_PAGES` should match the `page=` argument on routes you protect.

### 4c. Replace (or wrap) auth on user-facing routes

**Before:** `@login_required` or custom session check.  
**After:** `@h2s_cdi_auth_required(page="<pageId>")` with `<pageId>` listed in `MODULE_PAGES`.

Public routes (e.g. `/health`) stay **without** the decorator.

### 4d. Login / logout

- **`/login`:** redirect to `{portal}/login` (use `get_portal_url()`).
- **`/logout`:** redirect to portal; **delete cookie `h2s_cdi_session`** with `path="/"` (and `domain=` if the portal sets cookie domain — match portal behavior). Do **not** only clear an old `jarvis_session` cookie if you use CDI JWT.

### 4e. Optional: keep `import jarvis_auth`

If the codebase uses `jarvis_auth_required` / `register_with_jarvis`, keep **`jarvis_auth.py`** from the copy script (it re-exports the CDI helpers).

### 4f. Back to CDI dashboard (navigation chrome)

In-repo module layouts link to **`https://h2s.tech/dashboard`** with the label **Back to CDI dashboard**. The same URL is returned by **`get_portal_dashboard_url()`** in [module_template/h2s_cdi_auth.py](module_template/h2s_cdi_auth.py) if you prefer a template variable. Other deployments should change that URL in both places if the portal host differs. The main portal [templates/base.html](templates/base.html) does not show this link. If your module is ever embedded in an iframe, consider `target="_top"` on that link.

---

## 5. Mapping routes to `pageId`

| Rule | Example |
|------|---------|
| One CDI “page” per permission unit | Often one per main nav item |
| `pageId` matches Flask **view name** in the template is optional; it must match `page="..."` and `MODULE_PAGES[].pageId` | `page="dashboard"` |
| APIs under `/api/...` | Either omit CDI decorator (treat as same session as parent page) or use a dedicated `pageId` if you want L2 control |

---

## 6. Verify

1. Module app logs: `[h2s_cdi_auth] Registered with portal...`
2. Portal **Modules** lists your module and pages.
3. Browser: open **Dashboard → Launch** for that service (goes through `/auth/token/<slug>`).
4. DevTools → Application → Cookies → `h2s_cdi_session` present on your public domain.

---

## Troubleshooting

| Symptom | Likely cause |
|--------|----------------|
| Redirect loop `/auth/token/...` ↔ `/auth/refresh` | JWT secret mismatch; or `H2S_CDI_URL` / `JARVIS_URL` wrong (e.g. still `localhost` from browser’s perspective); or module rejects cookie |
| Registration failed | `MODULE_REGISTRATION_SECRET` mismatch; portal not reachable from module host (`H2S_CDI_INTERNAL_URL`) |
| 502 from nginx | Module not running; wrong host/port in service config |
| Works for super admin, not staff | Usually module app bug or env; CDI JWT uses `isAdmin` for portal staff — see [module_template/h2s_cdi_auth.py](module_template/h2s_cdi_auth.py) |
| Pages missing in portal | Restart module app after changing `MODULE_PAGES` |

---

## Google Sign-In (portal)

The portal can accept **Google Identity Services** sign-in on `/login` (alongside email OTP). The browser receives a Google ID token; the portal verifies it server-side with `google-auth`, then issues the same `h2s_cdi_session` JWT as OTP login.

**Environment (portal `.env`):**

- `GOOGLE_OAUTH_CLIENT_ID` — Web application OAuth client ID.
- `H2S_CDI_GOOGLE_SIGNIN_ENABLED=true` — show the button and accept POSTs at `/auth/google/credential`.
- Optional: `GOOGLE_OAUTH_ADDITIONAL_AUDIENCES` — comma-separated extra client IDs for `aud` validation.
- `H2S_CDI_URL` / `JARVIS_URL` — must match the browser origin used for `url_for(..., _external=True)` (GIS `login_uri`).
- In Google Cloud Console, add **Authorized JavaScript origins** for that origin (HTTPS in production).

**Local / production testing**

| Scenario | Expected |
|----------|----------|
| New Google user (email not in `users`) | Row created with `auth_provider=google`, `google_sub` set, redirect to dashboard or no-access. |
| Existing OTP user, same verified Google email | `google_sub` linked, `auth_provider` becomes `both`, same `user_id` and grants preserved. |
| Deactivated user | Flash error; `login_blocked_inactive` in masterlog. |
| Google account with `email_verified=false` | Rejected with clear message. |
| Email row already has a different `google_sub` | `google_collision`; no account takeover. |
| Same credential JWT posted twice within token lifetime | Second request rejected (`credential_replay`). |

**Production checklist:** HTTPS, `SESSION_COOKIE_SECURE=true`, `PUBLIC_DOMAIN` aligned with cookie `domain` and Google origins, DB migration applied (`init_all_tables` on boot or `sql/migrations/001_users_google_oauth.sql`), rate limits appropriate.

**Common issues:** JavaScript origin mismatch in Google Console; `login_uri` still `http://localhost` while testing from another host; clock skew on app servers affecting JWT `exp`.

---

## Related files in this repo

| File | Role |
|------|------|
| [module_template/app.py](module_template/app.py) | Minimal full example |
| [module_template/h2s_cdi_auth.py](module_template/h2s_cdi_auth.py) | Shared middleware (copied into your app) |
| [module_template/jarvis_auth.py](module_template/jarvis_auth.py) | Legacy import compatibility |
| [module_template/.env.example](module_template/.env.example) | Env template for modules |
| [scripts/copy_cdi_auth_into_module.py](scripts/copy_cdi_auth_into_module.py) | Copy auth files into your project |
