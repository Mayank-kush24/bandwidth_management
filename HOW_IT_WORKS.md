# How Bandwidth Management Works

This app answers one question: **how loaded is each person relative to their usual load?** It syncs Jira tickets into Postgres, turns open tickets into **load points**, compares those to a **personal baseline**, and shows the result as a **bandwidth %** on a dashboard.

It does **not** use calendar hours or logged time. Capacity is relative load points, not billable hours.

---

## High-level architecture

```
python main.py
    → uvicorn app.main:app  (default port 4008)
         │
         ├─ CDI auth (Hack2skill portal JWT)
         ├─ Refresh pipeline (API → sheet → score)
         ├─ Postgres (jira_* + bw_* tables)
         └─ Dashboard (Jinja + HTMX) + JSON APIs
```

| Layer | Role |
|---|---|
| `main.py` | Starts uvicorn |
| `app/main.py` | FastAPI app, lifespan, routers |
| `app/config.py` | Env-based settings (DB, Jira, sheet, refresh) |
| `app/services/` | Jira sync, sheet import, refresh orchestration, scheduler |
| `app/bandwidth/` | Classify, weight, baseline, snapshot cache |
| `app/routers/` | HTML dashboard + JSON endpoints |
| `config/bandwidth.yml` | All scoring knobs (weights, bands, teams, employees) |
| PostgreSQL | Source of truth for tickets and bandwidth tables |

---

## End-to-end data flow

```
Jira REST API ──┐
                ├─→ Postgres jira_* tables
Google Sheet / ─┘        │
local xlsx               ▼
                   seed employees (bw_employees)
                   classify tickets (bw_issue_class)
                   weekly history (bw_load_snapshots)
                         │
                         ▼
                   score open tickets → load points
                         │
                         ▼
                   person load ÷ baseline × 100 = bandwidth %
                         │
                         ▼
                   in-memory snapshot → dashboard / API
```

---

## 1. How data is fetched

A **refresh** runs three independent steps (`app/services/refresh.py`). One failing does not skip the others.

### Step A — Jira API sync

**Entry:** `_sync_api()` → `app/services/sync.py` → `sync_issues()`

1. Read the last sync cursor from `jira_sync_state` (unless `full=True`).
2. Apply `SYNC_OVERLAP_MINUTES` (default 2) so minute-precision JQL does not miss updates.
3. Build JQL from `JIRA_JQL` / `JIRA_PROJECTS`.
4. Page through search results via `JiraClient.search()`.
5. Upsert each issue (plus changelog, comments, worklogs as needed).
6. Advance the cursor; optionally soft-delete reconcile.

**Credentials (`.env`):** `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`.

### Step B — Google Sheet / xlsx gap fill

**Entry:** `_sync_sheet()` → `import_sheet_if_present()`

- Prefer a live Google Sheet when `GOOGLE_SHEET_*` is configured.
- Otherwise use the newest `Jira Capture*.xlsx` or `SHEET_IMPORT_PATH`.
- Sheet rows **never overwrite** API-synced rows (`last_event_type != sheet.import`).

This fills gaps when webhook capture has tickets the API sync has not seen yet.

### Step C — Bandwidth scoring

**Entry:** `_score_bandwidth()`

1. `seed_employees()` — roster from `config/bandwidth.yml` → `bw_employees`.
2. `classify_all()` — work types → `bw_issue_class`.
3. `persist_snapshots(...)` — weekly historical loads → `bw_load_snapshots`.
4. `invalidate()` — drop the in-memory display cache so the UI rebuilds.

### When refresh runs

| Trigger | Behavior |
|---|---|
| Dashboard **Sync** button | `POST /dashboard/sync` |
| API | `POST /api/sync/refresh` |
| Scheduler | Every `AUTO_REFRESH_MINUTES` (default 60), after `AUTO_REFRESH_INITIAL_DELAY_SECONDS` (default 60) |
| Overlap | Second refresh while one is running → `RefreshBusy` (skipped) |

Set `AUTO_REFRESH_MINUTES=0` to disable the in-process scheduler.

### Auth (not a data source)

Pages are gated by Hack2skill CDI portal JWT (`app/cdi.py`, `app/h2s_cdi_auth.py`). Public without a session: `/static`, `/health`, `/login`, `/logout`.

### What is *not* used for the roster

The employee CSV sometimes present in the repo is **not** wired in. People and teams come from `config/bandwidth.yml` → `bw_employees`, matched to Jira users by account id / display name.

---

## 2. How bandwidth is calculated

### Mental model

| Concept | Meaning |
|---|---|
| **Load points** | Relative cost of holding open tickets (not hours) |
| **Current load** | Sum of weights of a person’s non-excluded open tickets |
| **Baseline** | Typical weekly load from history (trimmed mean, with fallbacks) |
| **Bandwidth %** | `(current_load / baseline) × 100` |
| **Band** | green / amber / red from thresholds in YAML |

---

### 2.1 Classify each ticket

`app/bandwidth/classify.py` assigns a **work type** from the issue summary:

1. Milestone-like status → `milestone` (excluded from load).
2. First matching regex in `config/bandwidth.yml` → `work_types.*` (optional team preference tiebreak).
3. Else → `unclassified`.
4. Manual override in `bw_issue_class` wins when `manual_override` is set.

Each work type has a **base weight** and **expected_days** (e.g. bug_fix = 3.0 / 8 days, creative = 1.5 / 3 days). These were calibrated from completed-ticket cycle times; they are relative load, not logged hours.

---

### 2.2 Weight one ticket

`app/bandwidth/weights.py` → `compute_ticket_weight()`:

```
weight = base × subtask_mult × issue_type_mult × staleness_mult × status_bucket_mult
```

If excluded → `weight = 0` (ticket may still show in triage).

| Factor | Source | Typical default |
|---|---|---|
| `base` | `work_types.<type>.weight` | e.g. 1.0–3.0 |
| `subtask_mult` | `subtask_multiplier` if subtask | **0.5**, else **1.0** |
| `issue_type_mult` | `issue_type_multipliers[IssueType]` | usually **1.0** (skipped for subtasks) |
| `stale_mult` | see below | capped at **1.5** |
| `bucket_mult` | status bucket | active **1.0**, queued **0.6**, blocked **0.25**, parked / handed_off / closed **0** |

#### Staleness

Days in current status = time since `status_category_changed_at` (else `created_at`).

While days ≤ expected:

```
stale_mult = 1.0
```

Past expected (default max 1.5):

```
stale_mult = min(1.5, 1 + 0.5 × (days − expected) / expected)
```

Tickets past expected_days are marked **stuck** (unless excluded).

#### Exclusions (weight 0)

| Reason | When |
|---|---|
| `milestone_status` | Work type or status matches milestone patterns |
| `done` | Done category or terminal status bucket |
| `unassigned` | No assignee (if enabled) |
| `dormant_project` | Project last activity older than `dormant_project_days` (45) |
| `parked` / `handed_off` / … | Status bucket multiplier ≤ 0 |

Status buckets exist because Jira’s `statusCategory` is inconsistent across projects — the same name can land in different categories. Buckets match on the **status name** (loosely: case/spacing/punctuation ignored).

---

### 2.3 Person current load

`app/bandwidth/engine.py` → `people_from_tickets()`:

```
current_load = Σ weight of non-excluded open tickets assigned to this person
```

---

### 2.4 Baseline

Weekly loads are stored in `bw_load_snapshots` by replaying changelog history (`app/bandwidth/history.py` → `persist_snapshots`).

For each person (`_baseline_for` / `_baselines_for_many`):

1. Take the last **`baseline.weeks`** (default **8**) weekly `load_points`.
2. Compute a **trimmed mean**: if ≥ 4 values and `trim: true`, drop min and max, then average.
3. Mark **provisional** if usable weeks &lt; `min_weeks` (4) **or** personal mean &lt; `floor` (2.0).
4. If provisional → use **team median** of peers’ means (else floor).
5. Always `baseline = max(value, floor)` so tiny denominators do not explode the %.

Sparkline on person pages is those recent weekly loads.

---

### 2.5 Which project the load belongs to

Every ticket already carries its Jira project, and the sync stores the readable
project (space) name on `jira_projects` from `fields.project.name`, so the same
weights answer a second question without any new scoring: **which project is
consuming the bandwidth?**

`app/bandwidth/engine.py` → `projects_from_tickets()` groups the scored tickets
two ways:

| Number | Meaning |
|---|---|
| Project **load** | Σ weight of that project's non-excluded open tickets |
| Project **share of total** | project load ÷ all counted load × 100 |
| **Of project** (per person) | that person's load in the project ÷ project load × 100 |
| **Of their load** (per person) | that person's load in the project ÷ their current load × 100 |
| **Of baseline** (per person) | that person's load in the project ÷ their baseline × 100 |

Shares are of load points, not ticket counts: a project holding two stale bugs
takes more bandwidth than one holding five fresh social posts.

A person's project shares sum to their current load, and "of baseline" shares
sum to their utilisation, so a project row reads on the same scale as the
headline percentage. Projects whose open tickets are all excluded (milestone
boards, parked work) show up with zero load and are left out of the charts.

`PersonBandwidth.project_mix` holds the same split per person, keyed by project.

---

### 2.6 Bandwidth % and colour bands

```
bandwidth_pct = (current_load / baseline) × 100
```

Defaults from `config/bandwidth.yml`:

| Band | Threshold | Meaning |
|---|---|---|
| **green** | &lt; 60% | Room for more |
| **amber** | 60–90% | Near capacity |
| **red** | ≥ 90% | Overloaded |

---

### Worked example

Someone owns:

- 1 active bug (base 3.0, not stale) → **3.0**
- 1 queued creative (base 1.5 × 0.6) → **0.9**
- 1 parked ticket → **0** (excluded)

`current_load = 3.9`. If baseline is `5.0`:

```
bandwidth_pct = 3.9 / 5.0 × 100 = 78%  → amber
```

---

## 3. Display cache

`app/bandwidth/snapshot.py` holds a process-wide scored snapshot used by all dashboard pages.

- Fingerprints open-issue counts/timestamps, `bw_*` data, and YAML mtime.
- Rebuilds via `score_open_tickets` → `people_from_tickets` when stale.
- Recheck throttled (~5s); writers call `invalidate()` after refresh.

---

## 4. Dashboard views

All read the snapshot. Access is gated by CDI page permissions.

| Path | What you see |
|---|---|
| `/dashboard` | Org/team stats, band counts, red alerts |
| `/dashboard/capacity` | Full roster cards (filter team / band / search) |
| `/dashboard/projects` | Every project’s load and its share of total bandwidth |
| `/dashboard/projects/{key}` | One project: whose bandwidth it uses, and how much of theirs |
| `/dashboard/person/{id}` | One person’s %, baseline, sparkline, tickets, work-type mix, project split |
| `/dashboard/tickets` | Open tickets with weights / stuck / excluded |
| `/dashboard/triage` | Excluded open tickets by reason |
| `/dashboard/tuning` | Edit weights, bands, overrides, employee teams |

JSON mirrors live under `/api/bandwidth/*`.

---

## 5. Where to tune things

| Want to change… | Edit |
|---|---|
| Work-type weights, status buckets, bands, teams, employees | `config/bandwidth.yml` |
| Jira/DB/sheet/refresh timing | `.env` (see `.env.example`) |
| Weight formula itself | `app/bandwidth/weights.py` |
| Baseline / % / bands logic | `app/bandwidth/engine.py` |
| Sync behaviour | `app/services/sync.py`, `refresh.py` |

After YAML edits: run a refresh (or restart) so classify + snapshots + cache pick up the new config. The Tuning page can also write selected knobs back into YAML.

---

## 6. Key files cheatsheet

| Path | Responsibility |
|---|---|
| `app/services/jira_client.py` | Jira HTTP |
| `app/services/sync.py` / `upserts.py` | Incremental sync |
| `app/services/sheet_import.py` / `google_sheet.py` | Sheet gap fill |
| `app/services/refresh.py` | Full pipeline |
| `app/services/scheduler.py` | Periodic refresh |
| `app/bandwidth/classify.py` | Work-type rules |
| `app/bandwidth/status.py` | Status → bucket |
| `app/bandwidth/weights.py` | Per-ticket weight |
| `app/bandwidth/engine.py` | Score people, %, bands, project rollups |
| `app/bandwidth/history.py` | Changelog → weekly snapshots |
| `app/bandwidth/snapshot.py` | Display cache |
| `scripts/bw_classify.py` | Seed + classify CLI |
| `scripts/bw_snapshot.py` | Snapshot CLI |
| `SCHEMA.md` | Jira table schema |
| `MODULE_INTEGRATION.md` | CDI portal integration |

---

## One-sentence summary

**Fetch tickets from Jira (and optionally a sheet), score each open ticket into relative load points using YAML rules, divide each person’s total by their historical typical load, and show that ratio as green / amber / red bandwidth on the dashboard.**
