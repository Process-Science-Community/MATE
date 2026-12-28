# Mate – Process Analysis Platform

A modular process analysis platform that turns methods from papers into tools others apply to their own event logs. It runs on one host with `docker compose up` and needs no cloud service: on your machine, on your institution's server, or as the hosted instance of ERCIS, University of Münster. New analyses are modules and do not touch the core code.

---

## 1. Design Principles

1. **One host.** Everything runs via `docker compose`. No Redis, no broker. Two app services, `api` and `web`, plus the bundled Keycloak for login. The compose stack also runs PostgreSQL for the metadata and for Keycloak; `make dev` and `make lite` use SQLite instead. Event logs and results live in a single bind-mounted `data/` directory.
2. **Lightweight.** Embedded analytics (DuckDB + Parquet) and a small relational metadata store (SQLite or PostgreSQL).
3. **Modular.** Modules are first-class. Filesystem-discovered with declared capabilities, requirements and dependencies. New modules drop in; the platform picks them up.
4. **Type-safe end-to-end.** Pydantic v2 (Python) ↔ Zod / generated TypeScript types from the OpenAPI schema (web).
5. **Async by default.** FastAPI async, asyncio-based job queue, progress streams over Server-Sent Events (SSE). CPU-bound work goes to `to_thread` / `ProcessPoolExecutor`.
6. **Forward-compatible.** Case-centric logs and object-centric **OCEL 2.0** logs share one storage format, Parquet tables.

---

## 2. Tech Stack

### 2.1 Backend (`apps/api`)

| Concern | Choice | Reason |
|---|---|---|
| Language | Python 3.12+ | pm4py ecosystem, mature async |
| Web framework | FastAPI | async, OpenAPI built-in, Pydantic-native |
| Package manager | `uv` | fast, deterministic, lockfile-based |
| Linter / formatter | `ruff` | one tool, zero config |
| Type checker | `pyright` (strict) | fast, accurate |
| Metadata DB | **SQLite** (WAL mode, `aiosqlite`) in dev and tests, **PostgreSQL** (`asyncpg`) in the compose stack | zero-ops locally; many concurrent users in production. Queries must work on both |
| Event-log storage | **Parquet** files | columnar, compressed, OLAP-friendly |
| Analytics engine | **DuckDB** | embedded SQL over Parquet – sub-second queries on millions of events |
| Process mining | `pm4py` | de facto standard |
| Validation | Pydantic v2 | fast, JSON-schema generation |
| Migrations | Alembic | works with SQLite and PostgreSQL |
| Job queue | asyncio `Queue` + jobs persisted in the metadata DB | no broker, no extra container |
| Realtime | Server-Sent Events | progress + event bus fan-out. The production proxy chain drops WebSocket upgrades but carries HTTP streams |

### 2.2 Frontend (`apps/web`)

| Concern | Choice |
|---|---|
| Framework | Next.js 15 (App Router, RSC where useful) |
| Language | TypeScript 5.x strict |
| Package manager | pnpm (workspace) |
| Server state | TanStack Query v5 |
| Client state | Zustand (with `persist` for UI prefs) |
| UI | shadcn/ui + Tailwind v4 |
| Charts | Recharts |
| Graph canvas | xyflow (React Flow) |
| BPMN render | bpmn-js (read-only `NavigatedViewer`) + bpmn-auto-layout — bundled per-panel, not externalized |
| Realtime | SSE over `fetch` with a `Bearer` header (`apps/web/lib/ws.ts`, name kept from the WebSocket days) |
| Validation | Zod |
| API types | `apps/web/lib/api-types.ts`, written by hand to match the API |

---

## 3. Event Log Storage Strategy

### 3.1 Accepted import formats

| Format | Status | Notes |
|---|---|---|
| **XES** (`.xes`) | primary | IEEE-1849 standard for process mining |
| **CSV** | primary | flat-file with column-mapping wizard at import |
| **XML** (generic), **JSON** (event array) | secondary | mapping-based, advanced users |
| **OCEL 2.0** (`.jsonocel`, `.xmlocel`, `.sqlite`) | supported | object-centric tables under `ocel/`; `.json` and `.xml` are recognised by content |

All of them may be compressed (`.gz`, `.bz2`, `.xz`, `.zip`) or packed in a tar archive.

### 3.2 Internal storage – **Parquet + DuckDB**

XES on disk is too slow to query repeatedly (hundreds of MB of XML to parse for a single aggregation). Therefore on import we **normalise once** and store a canonical, columnar form.

**On-disk layout per imported log:**

```
data/users/{user_id}/event_logs/{log_id}/
├── meta.json          # source format, ingest stats, detected schema, OCEL flag, mapping
├── events.parquet     # flat event table, sorted by (case_id, timestamp)
├── cases.parquet      # cached case-level aggregates
├── original.{ext}     # original upload (for audit / re-export)
└── ocel/              # object-centric tables, written on OCEL import
    ├── events.parquet
    ├── objects.parquet
    ├── relations.parquet  # flattened event↔object map
    └── o2o.parquet        # object↔object relations
```

**Why Parquet?**
- Columnar → group-by activity / resource / case is essentially free.
- Compressed (~5–20× smaller than XES on disk).
- DuckDB reads it directly – no ETL on every query.
- pandas / polars / pm4py all read Parquet natively.
- Fits **OCEL** by adding tables for objects and relations next to the events.

**Why not store events in SQLite?** SQLite is row-oriented – for million-event logs, columnar wins by 10–100× on aggregations.

**Why not store events in Postgres?** DuckDB over Parquet gives the analytical power without loading events into a server. The hosted deployment does run PostgreSQL, but only for the metadata in §3.3.

### 3.3 Hybrid persistence

| Data | Where | Why |
|---|---|---|
| Event records (large, immutable) | Parquet on disk | columnar, fast scans |
| Module result caches | Parquet / JSON per `(log_id, module_id)` under `data/users/{user_id}/module_results/` | reuse across runs |
| Process logs metadata, jobs, users, module configs, dashboards | SQLite / PostgreSQL | row-oriented, transactional |
| Live ad-hoc queries | DuckDB | SQL over Parquet |

The two sides are never joined in one query: DuckDB reads only Parquet, the metadata goes through SQLAlchemy. That is what lets the metadata store be either SQLite or PostgreSQL.

With `STORAGE_MODE=s3` a bucket holds the authoritative copy and `data/` is a local cache; see [`S3_OFFLOAD.md`](./S3_OFFLOAD.md).

### 3.4 Decision summary (your questions)

- **CSV / XML / XES / OCEL** – accept all four on import; **XES** and **CSV** are primary; **OCEL 2.0** logs are stored in their own object-centric tables.
- **Internal canonical storage** – **Parquet** (events) + **JSON manifest** (metadata).
- **SQL or NoSQL?** – **SQL, but split**: SQLite or PostgreSQL for metadata, DuckDB on Parquet for analytics. Best of both: transactional small-data, columnar big-data.

---

## 4. Repository Layout

```
mate/
├── apps/
│   ├── api/                       # FastAPI backend
│   └── web/                       # Next.js frontend
├── modules/                       # Discoverable module packages – flat drop-in directory
│   └── CATALOG.md                 # generated list of the bundled modules
├── packages/
│   ├── module-sdk-py/             # Python SDK for module authors
│   ├── module-sdk-ts/             # Collected frontend exports for module authors (not installed as a package)
│   └── module-sdk-jvm/            # Java SDK for JVM modules
├── data/                          # Bind-mounted in Docker
│   ├── users/{user_id}/           # event_logs/ and module_results/ per user
│   ├── uploaded_modules/          # modules uploaded in the UI
│   └── metadata.db                # SQLite (dev; the compose stack uses PostgreSQL)
├── docker-compose.yml
├── pyproject.toml                 # uv workspace
└── pnpm-workspace.yaml
```

`modules/` is intentionally **outside** `apps/api`. It is the platform's extension point – modules can be authored, version-controlled, and shipped independently of the core. The directory is **flat**: drop a module folder in and it's picked up. **Folder names are arbitrary** – only the `id` and `category` declared in `manifest.yaml` are authoritative. The platform never groups, filters, or routes by directory path.

---

## 5. Module System

### 5.1 Module manifest (`manifest.yaml`)

Every module ships a manifest. Validated on load.

The example below is a worked-out shape so the schema is concrete. It is not the manifest of the bundled `performance` module. The full field list is in [`modules/README.md`](../modules/README.md) §3.

```yaml
id: performance                     # globally unique snake_case
name: Performance                   # human-readable
version: 1.2.0
category: foundation                # foundation | attribute | external_input | advanced | comparison | other
description: Throughput, lead time, waiting / sojourn time, bottleneck detection.
source: []                          # cited works ({title, fullCitation, url?}, max 20); also
                                    # artifacts: for repo/dataset links – see modules/README.md §3
license: MIT

requirements:
  event_log:                        # validated against the log's detected schema
    required_columns:
      - case_id
      - activity
      - timestamp
    optional_columns:
      - resource
      - end_timestamp               # enables waiting / sojourn time
    min_events: 100
    min_cases: 5

  modules: []                       # hard deps – must be loaded for this to load

  optional_modules:                 # soft deps – used if present, warning if not
    - id: discovery
      reason: KPIs are computed per discovered activity; without it, raw activity strings are used.

provides:                           # capabilities advertised on the bus / RPC registry
  - kpi.throughput
  - kpi.lead_time
  - kpi.waiting_time
  - bottleneck.list

consumes:                           # bus events / capabilities this module uses
  - log.imported
  - discovery.completed

dependencies:                       # fully self-contained – installed *into the module folder* at startup
  python:
    requires-python: ">=3.12"
    packages:                       # PEP 631-style; resolved by uv into modules/<folder>/.venv/
      - "scikit-learn>=1.5"
      - "tslearn==0.6.3"
    inherit:                        # taken from the platform – no install
      - pm4py
      - pandas
      - polars
      - duckdb
    isolation: in_process           # in_process (default, fast) | subprocess (true isolation)

frontend:
  panel: ./panel/index.tsx          # module page entry point
  widgets:                          # reusable widgets (also usable from other modules' pages)
    - id: throughput-chart
      entry: ./widgets/Throughput.tsx
    - id: bottleneck-table
      entry: ./widgets/BottleneckTable.tsx

permissions:                        # informational, not enforced
  - read:event_log
  - write:module_results
```

### 5.2 Module categories

| Category | Purpose | Example |
|---|---|---|
| `foundation` | Always-relevant baseline | Discovery, Performance, Object-Centric Discovery, Performance Metrics (Java) |
| `attribute` | Mining beyond control-flow (org / time / cost / decisions) | – (no built-in; the manifest schema still supports this category) |
| `external_input` | Compares the log against an externally-supplied artefact | – (no built-in; the manifest schema still supports this category) |
| `advanced` | Specialised analytics | Conformance, Complexity, CV4CDD, Log Evolution |
| `comparison` | Compares two logs or two views of one | Process Comparison, Pcomp |
| `other` | Catch-all (utility, integrations) | ProM Bridge, Ocelescope Bridge |

### 5.3 Module loading (lifecycle)

1. **Discovery (startup).**
   - Scan `modules/*/manifest.yaml` (one level deep – the directory is flat, folder names are arbitrary, the manifest's `id` is authoritative).
   - Also scan installed Python packages exposing the `mate.modules` entry point – supports installable third-party modules without copying files.
   - With `MODULE_UPLOAD_ENABLED` and a sandbox, also scan `data/uploaded_modules/` (§5.4, *Uploaded modules*).
   - If two modules declare the same `id`, the first one found wins (`modules/`, then uploads, then packages) and the other is skipped with a warning.
2. **Validation.** Parse manifests, build the dependency graph. An invalid manifest, a cycle or a missing **hard** dependency drops that module and everything depending on it, with an error in the log; the platform still boots.
3. **Materialise dependencies (per-module, isolated).** The API container runs `uv venv && uv pip install` into `modules/<folder>/.venv/` when the manifest's `dependencies` hash changes – cached at `modules/<folder>/.installed-hash`, so subsequent boots are near-instant. The web container's bundler (`apps/web/scripts/bundle-modules.mjs`) esbuilds each module's `frontend.panel` + `frontend.widgets` into `modules/<folder>/.dist/` at container start (and watches in dev). The two containers share the bind-mounted `modules/` so they see each other's writes. See §5.4.
4. **Topological load order.** Hard deps loaded first.
5. **Mount.** Register routes at `/api/v1/modules/{id}/*`, subscribe `@on_event` handlers on the bus, register `@job` handlers with the queue. Every handler goes through the loader's `_invoke_handler`, which runs plain `def` handlers in a thread (§5.5), so no handler can block the event loop. A module that brings submodules (§5.9) is asked for them here.
6. **Runtime per-log gating.** When a log is opened, the platform re-evaluates `requirements.event_log` against that log's schema → module is **available** or **unavailable** for that log.
7. **Hot reload (dev).** A `watchdog.Observer` on `modules/` re-loads changed modules without restart, gated on `settings.env == "dev"` so production boots always run with a known module set. 500 ms debounce, excluding writes inside `.venv/` / `.dist/` / `node_modules/` and to `pyproject.toml`, `HOW_TO_USE.md` and `layout.json`. Manifest dep changes trigger an in-place `uv pip install` for that module only. At startup the loader also calls `sweep_stale_workdirs()` to clean up `ff-mod-*` temp dirs older than 24 h that a previous SIGKILL / crash left behind.

### 5.4 Per-module dependencies & isolation

Each module declares its own runtime dependencies in the manifest. The platform installs them **into the module's own folder** at startup. Deleting the module folder removes everything it added – its venv and its bundled JS. **The platform's own `pyproject.toml` and `package.json` are never touched.**

#### Backend (Python)

- Each module folder has its own `pyproject.toml` (or the platform synthesises one from `dependencies.python` in `manifest.yaml`).
- At startup the platform runs `uv venv` and `uv pip install` for that module. The result is a self-contained virtualenv at `modules/<folder>/.venv/`. There is no lockfile, so pin versions in the manifest. An `in_process` module without packages of its own gets no venv.
- A content-hash of the manifest's `dependencies` block is cached at `modules/<folder>/.installed-hash`. On subsequent boots, if the hash matches, the install step is skipped – startup is near-instant.
- Modules are loaded into the platform process via a custom `importlib.abc.MetaPathFinder` that resolves their imports against their own `.venv/site-packages` first. Import order:
  1. Names declared in `dependencies.python.inherit` come from the platform venv.
  2. Its own venv.
  3. Everything else on the platform's path: the standard library, `mate.sdk` and the platform's own packages.

  It does **not** see other modules' deps. The platform's packages are visible even without `inherit`; `inherit` declares the use and keeps the platform's version first.

- **`inherit` mechanism.** Process mining modules typically need pm4py / pandas / polars / duckdb. Re-installing those per module would waste hundreds of MB. Listing them in `inherit:` uses the platform's copy without re-installing – cheap and conflict-free, since the platform's versions are the source of truth. Anything under `packages` is private to the module.

#### Isolation modes

| Mode | When | How |
|---|---|---|
| `in_process` (default) | Pure-Python deps, or deps with no native conflicts with anything inherited / other modules. | The custom `MetaPathFinder` shims imports against `modules/<folder>/.venv/site-packages`. Fast, zero IPC. |
| `subprocess` | Module needs another Python version, or a native lib version that conflicts with the platform's (e.g. `numpy 1.x` while platform ships `numpy 2.x`). | Platform spawns a long-lived worker subprocess from the module's `.venv/bin/python` via [subprocess_host.py](../apps/api/src/mate/api/modules/subprocess_host.py). Communication is bidirectional JSON-RPC over a Unix socket: host → worker for handler calls, worker → host for every `ctx.*` access. Same `ModuleContext` interface; transport is hidden from author. Slower (IPC) but provides true isolation. |

The manifest sets `dependencies.python.isolation: subprocess` explicitly. Auto-promotion is not implemented – authors pick the mode.

**Subprocess isolation.** `@route`, `@job` and `@on_event` all work, and DataFrame views (`pandas()` / `polars()` / `pm4py()`) cross through a Parquet file on the shared disk. Remaining limits:

- The proxied context has no `user_id`, no `open_event_log` (a second log) and no `object_log` (OCEL).
- Callable `@job` titles fall back to a static label.

**JVM modules** (`runtime: {kind: jvm}`) are Java jars mounted through the same bridge. The wire contract is [`modules/PROTOCOL.md`](../modules/PROTOCOL.md).

**In-process jobs** can ask for `execution: worker`, which runs each cancellable job in a killable child process.

**Uploaded modules** are unreviewed code. They never run in the API: the platform scans them, installs wheels only, and runs them through the sandbox bridge ([sandbox.py](../apps/api/src/mate/api/modules/sandbox.py)) in a separate container without network, environment variables or database access. Its supervisor ([sandbox_supervisor.py](../apps/api/src/mate/api/modules/sandbox_supervisor.py)) holds each module to its own share of memory and CPU. An upload is private to its uploader until an administrator approves that version. Limits: [`modules/README.md`](../modules/README.md) §11. Process: [`MODULE_REVIEW.md`](./MODULE_REVIEW.md). Operation: [`DEPLOY.md`](./DEPLOY.md) §4b-3.

#### Frontend (JS / TS)

Same story, with one architectural choice worth flagging: module bundles **must share the host's React, shadcn primitives, and TanStack Query instances** so hook context flows across module boundaries and modules pick up the host's theme automatically. We solve that with a shared runtime contract rather than bundling everything per-module.

- The web container runs [apps/web/scripts/bundle-modules.mjs](../apps/web/scripts/bundle-modules.mjs) – esbuilds each module's `frontend.panel` (and any declared `frontend.widgets`) into `modules/<folder>/.dist/<entry>.js` as a **CJS** bundle with every shared dep marked as `external`, except `lucide-react`: a panel carries the few icons it uses. A one-shot build splits a panel at each `import("./X")` into chunk files beside `panel.js`, fetched when they are needed. The dev script runs it in `--watch` mode alongside `next dev`, unsplit; the production Docker image runs it once at container start.
- **The shared runtime.** [apps/web/lib/module-runtime.ts](../apps/web/lib/module-runtime.ts) lazily imports what a bundle asks for – React, ReactDOM, TanStack Query, xyflow, lucide, recharts, sonner, radix, d3-hierarchy, elkjs, `next/link`, shadcn primitives, the dashboard kit, the shared canvases, and helpers such as `@/lib/api`, `@/lib/format` and `@/lib/ws` – and assigns it to `window.__FF_RUNTIME__`. The list is authoritative: it lives in [apps/web/lib/runtime-externals.json](../apps/web/lib/runtime-externals.json) and is read by both the bundler (as the `external:` array) and the runtime installer (which asserts the two stay in sync).
- **Lazy install.** `installModuleRuntime(specifiers)` returns a Promise and dynamic-imports only the externals a bundle requires, so non-module pages never pay the cost – important because some of those packages (xyflow, recharts) inject styles at import time and would otherwise force hydration mismatches on every page.
- **Serving.** Built bundles are served by FastAPI under `/api/v1/modules/{id}/assets/<path>` ([apps/api/src/mate/api/routes/modules.py](../apps/api/src/mate/api/routes/modules.py)) – strict path-traversal check, `application/javascript` MIME.
- **Loader.** [apps/web/lib/module-panels.tsx](../apps/web/lib/module-panels.tsx) fetches the bundle text, awaits `installModuleRuntime()`, then runs it as an inline script with the page's nonce ([run-bundle.ts](../apps/web/lib/run-bundle.ts)), because the Content Security Policy ([csp.ts](../apps/web/lib/csp.ts)) allows no `eval` or `new Function`. The `require()` shim reads from `window.__FF_RUNTIME__`; its `require.chunk()` fetches and runs a chunk the same way. Picks `Panel`, `default`, or the first React-component-looking export. `getModulePanel(moduleId, { hasFrontend })` returns the wrapper for any module declaring `frontend.panel` and `null` otherwise (so the placeholder card renders without a 404 fetch).
- **Cross-module widgets.** [apps/web/lib/module-widgets.tsx](../apps/web/lib/module-widgets.tsx) exposes `useWidget(sourceModuleId, widgetId)` which resolves a widget bundle via the same loader.
- **Deletion.** Removing the folder removes both `.venv/` and `.dist/`. Nothing in `apps/web/package.json` to revert.

#### Conflict detection & lifecycle

- **Install-time:** `uv` resolves each module's deps independently. A module with an unresolvable spec fails to load (with a clear error) but does not block the rest of the platform.
- **Inherit-conflict:** If a module declares `inherit: [pandas]` but its own `packages:` list also names `pandas`, the manifest is invalid and the module is skipped.
- **Cross-module conflicts at runtime:** impossible by construction – no module sees another module's venv.
- **Removal:** delete the module folder. The next platform start observes the manifest is gone and skips it. There is no "uninstall" command to forget – the deps live entirely under the deleted folder.
- **Ignore in VCS:** `modules/*/.venv/`, `modules/*/.dist/`, `modules/*/node_modules/` and `modules/*/.installed-hash` are gitignored.

#### Trade-offs (worth being explicit about)

- Per-module venvs cost disk space – typically tens of MB per module after `inherit` does its job, hundreds of MB if a module forgoes inheriting and brings its own pandas/numpy. For a local-first tool this is acceptable.
- `subprocess` mode adds ~5–50 ms IPC latency per call. For modules that read large Parquet files via DuckDB locally and only return small results, this is negligible. For chatty modules, prefer `in_process` and `inherit`.
- Hot reload of `dependencies` requires a restart of just that module's subprocess (or, in `in_process` mode, rebuilding its `MetaPathFinder`) – the rest of the platform stays up.

### 5.5 What every module receives – `ModuleContext`

The platform injects a `ModuleContext` into every entry point (route handlers, event handlers, jobs):

```python
class ModuleContext:
    log_id: str                            # the log this invocation is scoped to
    module_id: str                         # the calling module's manifest id
    user_id: str                           # the calling user
    event_log: EventLogAccess              # lazy access – .duckdb_fetch / .pandas() / .polars() / .pm4py()
    bus: EventBus                          # typed pub/sub (Pydantic enforcement opt-in via events.py – §5.7)
    registry: ModuleRegistry               # which modules are installed (calls: §5.7)
    cache: ResultCache                     # per-(log_id, module_id) Parquet/JSON cache
    config: ModuleConfig                   # per-user and per-log settings, merged (§5.10)
    progress: ProgressReporter             # progress.update(0.42, "Computing KPIs")
    logger: structlog.BoundLogger          # also fans out to module.log.<level> on the bus (§7.6.2)
    workdir: Path                          # scratch space, rmtree'd by the loader after every invocation
    run_in_process: RunInProcessProtocol   # await ctx.run_in_process(fn, *args) – child-process offload, §8.3
    open_event_log: OpenEventLogProtocol   # a second, ownership-checked log
    object_log: ObjectCentricLogAccess     # OCEL logs only, otherwise None
    is_admin: bool
    refresh_submodules: ...                # §5.9
```

Workdir cleanup is enforced by the loader's `_invoke_handler` wrapping every handler call in try/finally + `shutil.rmtree(ctx.workdir)`, covering all four invocation sites (`@route` with and without `@job`, `@on_event` with and without `@job`). A startup `sweep_stale_workdirs()` mops up `ff-mod-*` temp dirs older than 24 h that a previous SIGKILL left behind.

`EventLogAccess` is a thin wrapper that hands out the right view of the data on demand:

```python
async with ctx.event_log as log:
    # SQL via DuckDB – preferred for aggregations
    rows = await log.duckdb_fetch("SELECT activity, count(*) FROM events GROUP BY 1")
    # Pandas / Polars – for module code that wants dataframes
    df = await log.polars()
    # pm4py-native – full event log object
    pm_log = await log.pm4py()
```

#### Sync / async safety

Module authors may write handlers as `async def` or plain `def`; the platform guarantees that no plain `def` handler can block the event loop. The decorators only attach metadata. The loader calls every handler – `@route`, `@on_event` and `@job` – through one function:

```python
# apps/api/src/mate/api/modules/loader.py, _invoke_handler (shortened)
if inspect.iscoroutinefunction(bound_method):
    return await bound_method(ctx, *args, **kwargs)
return await asyncio.to_thread(bound_method, ctx, *args, **kwargs)
```

The mounted FastAPI endpoint is always an async wrapper around this call, so FastAPI's own threadpool is not involved. An `async def` handler that does blocking work inline still blocks the loop.

### 5.6 Module entry point – `module.py`

Both snippets below are synthetic illustrations of the SDK shape any module author writes. The bundled module under [modules/performance/](../modules/performance/) looks different: it computes on request and has no precompute.

```python
from mate.sdk import Module, ModuleContext, job, on_event, route

class PerformanceModule(Module):
    id = "performance"

    @on_event("log.imported")
    @job(progress=True, title="Performance – precompute")
    async def precompute(self, ctx: ModuleContext, payload):
        # Lazy by default: this runs the first time a log opens the module (or, for a
        # manifest with `precompute: eager`, right after import) – see §5.7(c).
        async with ctx.event_log as log:
            kpis = await self.compute_kpis(log)
        await ctx.cache.set("kpis", kpis)
        await ctx.bus.emit("performance.kpi.computed", {"log_id": ctx.log_id, "kpis": kpis})

    @route.get("/kpis")
    async def get_kpis(self, ctx: ModuleContext):
        return await ctx.cache.get("kpis") or await self.compute_kpis(ctx)
```

No registration boilerplate – the manifest **is** the registration.

#### `@job` – opt-in for long-running operations

For operations expected to run more than a few seconds (discovery on large logs, exhaustive variant analysis, expensive aggregations), the SDK provides an optional `@job` decorator. It turns a route or event handler into a non-blocking job that integrates with the platform's job queue, progress streaming, and the bottom-left dock + drawer (§7.9).

> **Why not just FastAPI's `BackgroundTasks`?** `BackgroundTasks` is in-process fire-and-forget – no persistence (lost on restart), no progress streaming, no cancellation, no queue ordering, no cross-request observability. The drawer, toasts and dock (§7.9) require **persisted, observable, cancellable** jobs. `@job` is the thin author-facing API on top of the platform's own queue (§8), and it's only needed for long-running work – short routes return their value directly, the way FastAPI users expect.

```python
from mate.sdk import Module, ModuleContext, route, job

class ExtensionModule(Module):                    # synthetic illustration only
    id = "extension"

    @route.post("/expensive-aggregate")
    @job(progress=True, title="Extension – heavy aggregation")
    async def expensive_aggregate(self, ctx: ModuleContext):
        async with ctx.event_log as log:
            await ctx.progress.update(0.1, "Loading inputs")
            inputs = await self.load_inputs(ctx)
            await ctx.progress.update(0.4, "Aggregating")
            result = await self.aggregate(log, inputs)
            await ctx.cache.set("aggregate", result)   # the return value of a job is discarded
            await ctx.progress.update(1.0, "Done")
```

When `@job` is present:

- The endpoint immediately returns `{ "job_id": "..." }` instead of blocking the request.
- The loader inserts a row into the jobs table (with `module_id`, the supplied `title`, and a default `subtitle` derived from the route/payload), pushes the work onto the platform's asyncio job queue, and assigns the job a UUID v7.
- Progress flows through `ctx.progress.update(fraction_or_count, message)` and is broadcast over the SSE streams `GET /events` (`job.*`) and `GET /jobs/{job_id}/stream` – exactly like the import job.
- The frontend handles the `{ job_id }` response generically: it shows a Sonner toast, and the new job appears in the dock and drawer.
- The thread rule from §5.5 still applies – `@job` works on `async def` and `def` handlers identically.

`@job` is **opt-in and additive** – simple, fast operations stay as plain route handlers and return their value directly. Only operations expected to run for more than a few seconds should use it.

Decorator parameters:

| Parameter | Default | Purpose |
|---|---|---|
| `progress` | `False` | Enable `ctx.progress.update(...)` streaming: a fraction `[0,1]`, an absolute `current`+`total`, or a running `int` counter. Optional and never enforced — a silent job degrades to an indeterminate "Working…" bar (plus a client-side stall hint after ~3 min). Long jobs *should* still emit something live. |
| `title` | derived from handler name | Toast + drawer headline. Can also be a callable `(ctx_stub, payload) -> str` resolved at submission time (the loader passes a minimal `{log_id, module_id}` stub since the real `ModuleContext` doesn't exist yet – the job hasn't run). Any exception in the callable falls back to the static default. |
| `subtitle` | derived from `module_id` + route | Drawer subtitle. Also supports the same callable form as `title`. |
| `priority` | `0` | Higher = sooner among the same user's queued jobs; it never overtakes another user's (`jobs/queue.py`). |
| `long` | `False` | The run can take minutes or gigabytes. Long jobs leave one worker free for the others (with a single worker they still run). |
| `cancellable` | `True` | Whether the *Cancel* button is enabled in the drawer. |
| `result_url` | `None` | Optional template (`/processes/{log_id}/modules/{module_id}`) for the toast's *Open* action on success. Accepted, but the frontend does not read it yet. |

### 5.7 Module-to-module communication

Two patterns. The bus is in use; the registry is specified but not wired up.

**(a) Event bus – async pub/sub, fire-and-forget or fan-out.**

```python
# emit
await ctx.bus.emit("performance.kpi.computed", {"log_id": ctx.log_id, "kpis": kpis})

# subscribe
@on_event("performance.kpi.computed")
async def react(self, ctx, payload: dict): ...
```

Events are typed via Pydantic schemas declared in the source module's `events.py` – the loader looks for an `EVENT_SCHEMAS: dict[str, type[BaseModel]]` mapping in that file and registers each `(topic, model)` pair on the bus at load time. Enforcement is **opt-in per topic**: registered topics validate the payload at publish time and raise `EventSchemaError` on mismatch; unregistered topics (including the platform's `job.*` and `log.imported`) pass through untouched so internal events don't have to round-trip through Pydantic. The platform sets `user_id` on every module event; the stream to the browser and the dispatch to handlers filter by it.

**(b) Capability registry – RPC for synchronous queries (not wired up).**

```python
if ctx.registry.has("discovery.dfg"):
    dfg = await ctx.registry.call("discovery.dfg", log_id=ctx.log_id)
else:
    ctx.logger.warning("discovery module not present – falling back to raw activity strings")
```

Intended design: capabilities are declared in `provides:` and callers list them in `consumes:`. Today the loader binds no capability, so `call(...)` raises `LookupError` and `has(...)` is true for module ids only. `provides` / `consumes` are not validated at startup either, apart from one warning for a job-backed subscription that no loaded module provides.

**(c) Precompute – when a module's job runs, and in what order.**

Modules compute **lazily**: a log is `ready` the moment it is parsed, and a module's precompute – `@on_event("log.imported")` (or `ocel.imported`) + `@job` – runs for it only when something asks (the module page, a dashboard card, an MCP read), or at import if the manifest says `precompute: eager` (an admin can override that per module). The platform tracks one run per (log, module) in `log_module_runs`, deduplicates concurrent requests, shows live progress with a Cancel, and mounts the panel only once the run is ready. When the log's data changes (committed filter, reimport/remap, cell edits) it re-runs only the modules already computed on that log, with their cache emptied; the rest stay lazy.

To run *after* another module, subscribe to its reserved `<module_id>.completed` event and/or list it in `requirements.modules`:

```python
@on_event("discovery.completed")   # runs only after `discovery` has computed for the log
@job(progress=True, title="Performance – overlays")
async def precompute(self, ctx, payload): ...
```

The producer does nothing special — the platform **auto-emits `<module_id>.completed`** when a module's precompute job succeeds. The consumer `@on_event`-subscribes and declares the edge for validation: `consumes: [discovery.completed]` + `discovery` under `requirements.optional_modules`. Ordering is **pull-based**: asking for the consumer first runs its producers, then parks the consumer as a `queued` run with no job until they finish; if a producer fails or is cancelled the consumer is failed with that reason instead of waiting forever. Only **job-backed** subscriptions are tracked — a `@on_event` with no `@job` is a fire-and-forget hook (e.g. a cheap cache refresh) that is never gated, shown, or run on demand.

### 5.8 How dependency presence is surfaced to the user

When the user opens a process page:

- The platform checks each module's `requirements.event_log` against the log's detected schema → **available / unavailable** (e.g. *"This module needs a `resource` column on events"*).
- The platform checks `requirements.modules` (hard) and `optional_modules` (soft) against the loaded module set → status badge on the module card (*Limited* or *Unavailable*, with the reason as a tooltip).
- Unavailable modules are rendered **greyed-out** with an inline tooltip explaining what is missing and (where applicable) how to fix it (install the missing module, add the required column, etc.).

### 5.9 Submodules

A module that hosts other people's extensions can present each one as a module of its own, with its own tile, page, settings and guide. It overrides `Module.submodules()` and returns `SubModule` entries whose ids start with `<parent id>_`. The loader mounts them after the parent and again when the parent calls `ctx.refresh_submodules()`, for example after a plugin was installed. A submodule takes its requirements, settings schema and panel from the parent's manifest and shares the parent's result cache. A per-user setting it has no value for takes the parent's. `provides`, `outputs` and widgets stay with the parent. Only reviewed `in_process` modules may do this. `modules/ocelescope_bridge` is the reference; the contract is in [`modules/README.md`](../modules/README.md) §4.

### 5.10 Settings per user and per event log

Each `config_schema` property has a scope. `ui.scope: user` (default) stores one value per user: display options, credentials, connections. `ui.scope: dataset` stores one value per event log, because a sensible threshold depends on the log. A log without its own value uses the log owner's value from the module's settings page, then the schema default. `ctx.config` merges both. The API validates saved values against the schema. Changing a dataset value empties the module's results for that log and re-runs an existing precompute, unless the key says `ui.invalidates: false` ([dataset_config.py](../apps/api/src/mate/api/modules/dataset_config.py)).

### 5.11 Versions

`version` is SemVer and every version has an entry in the module's `CHANGELOG.md`; CI compares the manifest and the routes with the target branch and names the lowest version it accepts. Results are stored with the version that computed them and become outdated when it changes. Rules and review process: [`MODULE_REVIEW.md`](./MODULE_REVIEW.md).

### 5.12 Runs, revisions and stored results

- **Who starts a run.** Job-backed `@on_event` runners do not submit a job themselves. They hand the event to `ModuleLoader.precompute_dispatcher`, which runs the module only if it is eager or in the log's *working set* (it ran there before and did not fail), and is enabled and available. The module page, a dashboard card and an MCP read call `ModuleProcessingCoordinator.ensure` ([processing.py](../apps/api/src/mate/api/modules/processing.py)), which runs prerequisites first (`ModuleLoader.precompute_deps`).
- **State.** One `log_module_runs` row per (log, module), written under a per-(log, module) lock. `idle` (no row) and `stale` (data revision or module version moved on) are derived when read.
- **Data revision.** Import, reimport, remap, a committed filter and a cell edit raise `EventLog.data_revision`. Filter and reimport refresh the working set through the re-published `log.imported`, cell edits through a debounced `schedule_refresh`. Before a stale result is computed again, `ensure` empties the module's `ResultCache` except the keys that start with `__`.
- **Stamp.** Next to each cache entry, a `.rev` file names the data revision, the module version, the time, the module's dataset settings, the commit MATE was built from and the library versions ([cache.py](../apps/api/src/mate/api/modules/cache.py), `Stamp`). Only the first two decide whether an entry is current. The rest is for *Cite this result* (`GET /event-logs/{id}/modules/{module}/origin/method`), which also lists what was not recorded. Secrets are never written into a stamp.
- **In the web app.** `ModuleRunGate` (module page) and `CardRunGate` (dashboard card, owner only) POST `/event-logs/{id}/module-runs/{module}` and show progress and Cancel; the `module_run.updated` event keeps them live. A running job without a tick for three minutes (`STALL_THRESHOLD_MS`) shows a hint.

---

## 6. API Surface (`/api/v1/`)

The main routes. The complete, generated table is in the manual ([`40-interfaces.md`](../landing/docs/content/40-interfaces.md)).

| Path | Purpose |
|---|---|
| `POST /event-logs` | Multipart upload; returns `{ log_id, job_id }` |
| `GET /event-logs` | List logs with status + stats |
| `GET /event-logs/{id}` | Detail incl. detected schema |
| `DELETE /event-logs/{id}` | Tombstone + cleanup |
| `GET /jobs/{id}` | Poll job state |
| `GET /jobs/{id}/stream` | Real-time progress (SSE) |
| `GET / POST /event-logs/{id}/module-runs[/{module}]` | State of the module runs for a log; POST starts one (§5.7c) |
| `GET /modules` | List manifests + per-log availability |
| `GET /modules/{id}/manifest` | Full manifest |
| `GET / PUT /modules/{id}/config` | User config |
| `GET / PUT /modules/{id}/datasets/{log_id}/config` | Settings for one event log (§5.10) |
| `GET /modules/{id}/guide` | The module's `HOW_TO_USE.md` |
| `GET /modules/{id}/layout` | The module's `layout.json`. With `?log_id=...`, GET and PUT address the unused per-user layout (§7.7) |
| `GET /module-outputs/{module}/{output}?log_id=...` | A module's typed output in one envelope |
| `GET /modules/{id}/assets/{path}` | Serve `modules/<id>/.dist/<path>` – the bundled panel + widgets (§5.4) |
| `POST /modules/install` | Multipart archive upload (`.zip`, `.tar`, `.tar.gz`, `.tgz`) – returns `{ job_id }`. Off unless `MODULE_UPLOAD_ENABLED` |
| `GET /modules/{id}/review`, `POST /modules/{id}/review/request` | Release state of an uploaded module; ask for its release. Administrators decide under `/admin/modules/{id}/review` |
| `DELETE /modules/{id}` | Uninstall for the calling user, emits `module.uninstalled` |
| `*  /modules/{id}/...` | Module-defined routes |
| `GET /system/storage` | Filesystem totals + `data/` & `modules/` directory sizes for the Settings → General gauge |
| `GET /system/diagnostics` | Single JSON blob for the *Copy diagnostics* button (§7.6.3) |
| `GET /events` | SSE stream of the user's events for live UI updates (`?topic=` repeatable; `module.log.*` carries per-module log lines) |

FastAPI serves the schema at `/openapi.json`. The types `apps/web` uses are written by hand in [api-types.ts](../apps/web/lib/api-types.ts): change them together with a route or schema. `make codegen` would replace that file and the names the web app imports.

---

## 7. Frontend Structure

### 7.1 Design system & UI guidelines

- **shadcn/ui everywhere it fits** – `Button`, `Input`, `Card`, `Dialog`, `DropdownMenu`, `Sheet`, `Tabs`, `Tooltip`, `Toast` (Sonner), `Table`, `Skeleton`, `Switch`, `Slider`, `Progress`, `Badge`, `Breadcrumb`. Custom components only when shadcn doesn't cover a need.
- **Modern look.** Tailwind v4, generous whitespace, soft elevation (one or two `shadow-sm`/`shadow-md` levels), 12 px / 16 px / 24 px spacing scale, rounded-`xl` cards, subtle motion via `framer-motion` (≤ 200 ms easings only). Focus on calm, dense-when-needed dashboards – not glassmorphism or heavy gradients.
- **Light + dark mode.** `next-themes` with `system` default. All colours live behind CSS variables (`--background`, `--foreground`, `--primary`, `--muted`, `--accent`, `--destructive`, `--surface`, `--surface-elevated`, etc.) defined in `globals.css`. **Zero hardcoded colours in components.** Theme toggle in the sidebar footer (light / dark; Settings → General also offers *System*).
- **Cursor + interaction.** Every clickable element gets `cursor-pointer` on hover. Disabled elements use `cursor-not-allowed` + a tooltip explaining why. Keyboard-first: every action reachable by Tab + Enter.
- **Iconography.** `lucide-react` only – no emoji, no mixed icon sets.
- **Empty states & errors.** Every list/section has a designed empty state (icon + headline + one-line hint + primary CTA) and a designed error state. Never render a blank panel.
- **Loading.** `Skeleton` placeholders matching the eventual layout (not spinners) for above-the-fold content; spinners only inside buttons during submit.
- **Accessibility.** Honour `prefers-reduced-motion`; AA contrast in both themes; semantic landmarks (`<header>`, `<main>`, `<nav>`); shadcn's Radix primitives provide ARIA out of the box – keep that.

### 7.2 Routing & URLs

```
apps/web/app/(platform)/
├── layout.tsx                           # sidebar + topbar + providers
├── processes/
│   ├── page.tsx                         # landing: folders + list + import
│   ├── import/page.tsx                  # upload + column-mapping wizard
│   ├── watched/page.tsx                 # watched folders
│   └── [logId]/                         # logId is a UUID v7
│       ├── page.tsx                     # process detail: sectioned grid of module cards
│       ├── activities/page.tsx          # one activity
│       ├── variants/[variantId]/page.tsx
│       └── modules/
│           └── [moduleId]/page.tsx      # single-module deep view for this log
├── dashboards/                          # list and [dashboardId]
├── datasets/                            # dataset hub (HUB_DATASETS_ENABLED)
├── modules/
│   ├── page.tsx                         # installed modules
│   ├── [moduleId]/page.tsx              # per-module config & details
│   └── import/page.tsx                  # upload a module
├── settings/                            # general | privacy | ai | api | about
├── admin/                               # administrators only
├── profile/page.tsx
└── dev/                                 # dev tools and Studio (ENV=dev + DEMO_MODE only)
```

**URL identity.** Event logs are addressed by **UUID v7** (`logId`) embedded in the URL – `/processes/{logId}` and `/processes/{logId}/modules/{moduleId}`. UUID v7 is time-ordered (good for indexing & natural sort) and globally unique without coordination. The UUID is also the directory name in `data/users/{userId}/event_logs/{logId}/`. The user-visible *display name* of a log is editable and stored in the metadata DB (`process_logs.name`); URLs never use the display name.

`moduleId` in URLs is the manifest `id` (snake_case, e.g. `performance`).

### 7.3 Processes landing page (`/processes`)

The default landing page after start. Three regions, top-down:

1. **Header.** A case-centric / object-centric filter and an action group (top-right): *Watched folders*, *New folder*, *Import event log* → opens `/processes/import`.

2. **Process list.** Logs and nested folders. Columns:
   - Display name (editable via inline `Popover` rename).
   - Status – `Badge`: `importing` / `ready` / `failed` (with inline retry).
   - Cases / events / variants (small numeric stats).
   - Date range covered by the log.
   - Imported at (relative time, full timestamp on hover).
   - Source format.
   - Row actions (`DropdownMenu`): *Open*, *Rename*, *Duplicate*, re-run import, move to folder, *Delete* (with `AlertDialog` confirm).
   - **In-progress rows are greyed and non-clickable**, with a small inline progress bar.
   - **Failed rows** show the failure reason in a `HoverCard` and offer *Retry*.

3. **Empty state.** First-run users see a designed empty state with the same primary action.

### 7.4 Process detail page (`/processes/{logId}`)

Opens when the user clicks a *ready* process. Layout:

- **Header bar.** Display name (inline editable), source format `Badge`, key stats inline (`12,438 cases · 184,620 events · 17 variants`), date range, **`Tabs`**: *Overview* (the module grid, default) · *Events* (browseable table) · *Variants* · *Activities* · *Settings* (just for this log: rename, column roles, dataset-scoped module settings, re-import, delete). Object-centric logs have their own tab set.
- **Module grid (Overview tab).** Sectioned by `category` in this fixed order: `foundation` (*Process Discovery*) → `attribute` (*Attribute Analysis*) → `external_input` (*External Data*) → `advanced` (*Process Intelligence*) → `comparison` (*Process Comparison*) → `other` (*Other*). Each section is a labelled subheader with its module cards laid out in a responsive 1 / 2 / 3 / 4-column grid.

Each module card (shadcn `Card`):

| State | Visual | Behaviour |
|---|---|---|
| **available** | Full colour, hover lift, `cursor-pointer` | Clicking opens `/processes/{logId}/modules/{moduleId}`. Card body shows the module's lightweight summary (`frontend.panel` may export a `Summary` component; otherwise a default 2-line description). |
| **unavailable – log requirements unmet** | Greyed (`opacity-60`, no hover lift), `cursor-not-allowed` | Click is suppressed. A `Tooltip` lists the unmet `requirements.event_log` (e.g. *"Needs a `cost` column on events"*, *"Needs at least 100 events; this log has 23"*). A `Badge` reads "Unavailable". |
| **unavailable – missing hard module dep** | Greyed | `Tooltip`: *"Requires the *Discovery* module – not currently installed. "*. |
| **degraded – missing optional module dep** | Full colour, but with an amber `Badge` "Limited" | Clickable. Inline note explains what's missing and what feature is unavailable. |
| **disabled by user (in Settings)** | Hidden by default; toggle in section header to show greyed | Clicking is suppressed; the card carries a "Disabled" badge. |
| **last run failed** | "Failed" `Badge` | Clickable; the module page shows the error with a Retry. |
| **computing** | "Computing" `Badge` | Clickable; the module page shows progress with a Cancel. |

A module that failed to load (manifest or install error) is not mounted and has no card here; the API log names the error.

- **Filtering & search.** A small filter bar above the grid: *Show unavailable* `Switch`, *Show disabled* `Switch`, free-text filter. Persisted in `ui.store`.
- **Per-card top-right** `DropdownMenu` (kebab): *About this module*, *Configure*, *Open in new tab*.

### 7.5 Module page (`/processes/{logId}/modules/{moduleId}`)

Renders the module against this specific log. A module page is a `layout.json` card grid, a `frontend.panel`, or both; with both, the layout's tabs come first and the panel is the last tab. Until the module's precompute has finished, a gate shows progress instead (§5.7c). Layout:

- **Breadcrumb:** `Processes / {log display name} / {module name}`.
- **Topbar:** the module's *About* info and the **How to use** button, which opens its `HOW_TO_USE.md` beside the page.
- **Body:** the log filter bar (unless `frontend.log_filter: false`) and the module's cards or panel.

Cross-linking: any widget can deep-link to another module on the same log via a stable URL (`/processes/{logId}/modules/{otherId}?focus=...`) – preserves the `logId` so the user always stays on this process.

### 7.6 Settings page (`/settings`)

Top-level tabs: **General · Privacy · AI · API & MCP · About**. Modules have their own page, `/modules` (§7.6.2).

#### 7.6.1 General

shadcn `Form` sections:

- **Appearance.** Theme (`Light` / `Dark` / `System`).
- **Data & storage.** Live gauge powered by `GET /api/v1/system/storage` – filesystem total/used/free progress bar plus per-directory byte totals for `data/` and `modules/`, showing the absolute paths of each bind-mount.
- **Jobs.** Worker concurrency is set under *Admin*, backed by `GET`/`PUT /system/jobs`. An **admin** can change it, which resizes the asyncio worker pool immediately (graceful – running jobs are never interrupted) and persists it in `system_settings` so the change survives a restart. This is a **system-wide** setting (one shared runtime for all tenants), not part of the per-user settings sync.
- **Usage tracking.** Every user answers a notice at first sign-in (`USER_TRACKING_ONBOARDING` = `on` / `off` sets the preselected answer, default `on`) and changes the answer under *Privacy*. Nothing is recorded before that; the server enforces it (`services/usage_config.py`) and stores no content (`services/usage_sanitizer.py`).

Settings live in client-side zustand stores (`useUi`, [apps/web/lib/stores/ui.ts](../apps/web/lib/stores/ui.ts); `useVizSettings`) with the `persist` middleware writing to `localStorage` for instant reads. [apps/web/components/server-state-sync.tsx](../apps/web/components/server-state-sync.tsx) then bridges these stores to per-user server state in `user_settings (key, value_json)`: each store is hydrated from the server on sign-in and changes are debounce-saved back, so prefs are per-account and follow the user across browsers instead of bleeding between accounts via shared `localStorage`.

#### 7.6.2 Modules (`/modules`)

A list of the user's **installed** modules, grouped by category, each with an **enable/disable `Switch`** and a link to its page. A search covers names, descriptions and keywords. *Add modules* lists what the user does not have: bundled modules and approved uploads. *Restore defaults* re-adds removed bundled modules, *Install a module* opens `/modules/import`. An administrator can lock a module's configuration for everyone; the switch is then frozen.

Each module's page (`/modules/{moduleId}`) shows:

- **AI models:** only for modules that declare `ai_models`.
- **Configuration:** the module's `config_schema` rendered as a form. User-scoped values are saved to `module_configs`; the dataset-scoped ones appear as *Dataset defaults* (§5.10).
- **Logs:** a live tail of `ctx.logger.*` lines, streamed over `GET /api/v1/events` subscribed to `module.log.*` and filtered client-side by `payload.module_id`. The loader wraps every `ctx.logger` call to also publish onto that topic ([apps/web/components/settings/module-logs-tail.tsx](../apps/web/components/settings/module-logs-tail.tsx)).
- **Uploaded module** (uploads only): the review state, *Ask for review*, a new version that waits, and for its uploader the feedback received.
- **Danger zone:** uninstall. It removes the module for this user. The shared folder is deleted only when the last owner removes it, and never for bundled or approved modules.

##### Uploading a module (`/modules/import`)

- One archive (`.zip` / `.tar.gz` / `.tar` / `.tgz`), posted to `POST /api/v1/modules/install`. The route streams it to `data/module-uploads/` and submits a `modules.upload` job that unpacks with size limits, validates, scans, installs the dependencies, starts the module once in the sandbox and then loads it (`modules/install_jobs.py`).
- The route answers with `{ "job_id": "..." }`, so the dock and drawer show progress like an import.
- On failure or cancellation the job row says so, and the version installed before keeps running.
- Installing from a git URL or from PyPI in the UI was planned and is not implemented; there are no such routes. A package that exposes the `mate.modules` entry point is found at startup (§5.3).

#### 7.6.3 About

Platform version, license, a *Restart product tour* button, and a one-click *Copy diagnostics* button. The button hits `GET /api/v1/system/diagnostics` and writes the returned JSON blob (platform version, Python version, OS, settings, installed module summaries with isolation mode) to the clipboard for pasting into a support thread.

### 7.7 Per-module page customisation

- Each module can ship a default page as `layout.json` in its folder, built in the dev-only Studio. Users do not rearrange it.
- **Layout persistence: superseded, frontend removed.** The `module_layouts (user_id, log_id, module_id, layout_json)` table and its `GET / PUT /api/v1/modules/{id}/layout?log_id=...` routes still exist, but the frontend that saved per-user layouts is gone. (The `useModuleLayout` hook in `lib/dev-queries.ts` reads the module's `layout.json` instead.) The idea was that a module *page* would become a user-arrangeable widget grid; Dashboards took that role instead, and no module ever called the hooks. The table is retained rather than dropped (a destructive migration for no gain) — treat it as dead, not as an API.
- Widgets share a small contract: `Widget(props: { logId, moduleId, config }) → ReactNode`.
- **Cross-module widget reuse** – a widget exposed by one module can be embedded on another module's page, provided the source module is installed. `useWidget(sourceModuleId, widgetId)` from `@/lib/module-widgets` ([apps/web/lib/module-widgets.tsx](../apps/web/lib/module-widgets.tsx)) resolves the bundle lazily via the same loader as panels, renders a `Skeleton`, then a placeholder card if the source module is missing or disabled. The bundler in [bundle-modules.mjs](../apps/web/scripts/bundle-modules.mjs) already produces one bundle per `frontend.widgets[]` entry (`.dist/widget-<id>.js`).
- **Public SDK surface.** [packages/module-sdk-ts/src/index.ts](../packages/module-sdk-ts/src/index.ts) re-exports `useWidget`, the dashboard widget kit (`CardShell` / `KpiTile` / `seriesColor` …), the drill-down helpers (`DRILL_PARAMS`, `resolveDrillHref`, `useDrillParams`), the settings-scope helpers (`useCardScope`, `panelScope`), the `api` / `rawFetch` HTTP helpers, the `subscribeBus` / `subscribeJob` stream helpers, and `cn` / `formatDuration` / `formatNumber`. The package is not installed anywhere, so modules import the host's `@/` paths listed in `runtime-externals.json` instead; `@mate/module-sdk-ts` does not resolve in the bundler.

### 7.8 Persistent chrome (sidebar + topbar)

- **Sidebar** (collapsible, persisted): nav links – *Processes* (default), *Datasets* (when the hub is on), *Dashboards*, *Module Settings*, *Settings*, plus *Admin* for administrators and *Dev* in dev. Footer: theme toggle, jobs, profile.
- **Topbar:** back button and breadcrumb, module info, **How to use** on module pages, and the MATE AI button.
- **Bottom-left job dock** is global – present on every page.

### 7.9 Jobs – toasts, dock & drawer

Three coordinated surfaces, all driven by one jobs store ([apps/web/lib/stores/jobs.ts](../apps/web/lib/stores/jobs.ts)), fed by `GET /events` filtered to `job.*` (SSE):

#### 7.9.1 Toast notifications (`Sonner`)

Toasts report outcomes; running work is shown by the dock.

| Event | Toast variant | Content |
|---|---|---|
| `log.ready` | `success` | *"Imported - Order-to-Cash 2024"* with action *Open* (deep-links to `/processes/{logId}`). |
| `log.imported` | `info` | Only when the import repaired columns with mixed types. |
| `job.completed` | `success` | *"Completed - …"*, not for imports or module precomputes. |
| `job.failed` | `error` | *"Failed - …"* with the error and action *Details* (opens the drawer). Persists until dismissed. |
| `job.cancelled` | `warning` | *"Cancelled - …"*. |

Notes:

- A run that an open module page already shows raises no toast.
- Users can mute non-error toasts in Settings → General.
- The Sonner `<Toaster />` mounts once in `apps/web/components/providers.tsx` with `richColors`, `closeButton`, bottom-right position.

#### 7.9.2 Bottom-left dock (always visible while jobs are active)

Built on shadcn `Card` + `Progress`. Two display modes:

- **Pill (collapsed, default).** Compact: spinner + active count + the foremost job's title truncated + percentage. *"⟳ 2 jobs · Order-to-Cash 2024 · 47%"*. Pulse animation while progress is moving; static when stalled.
- **Stack (expanded on hover).** Up to 3 most recent active jobs as small rows: title, mini-progress, ETA, cancel `Button` (icon-only, ghost variant).

The whole dock is **a single clickable target** – clicking anywhere (pill or stack) opens the **Jobs drawer** (§7.9.3).

The dock auto-hides when there are no active or recently finished jobs (last 30 s); it does not flash on/off – it slides in/out with a 150 ms ease.

#### 7.9.3 Jobs drawer (`Sheet`, side="left")

Opens from the dock or the sidebar. Full-height side sheet, ~420 px wide.

**Header.** Title *Jobs* and a menu for *Pause queue* / *Resume queue* / *Cancel all running*.

**Body.** A virtualised list (TanStack Virtual) grouped by status, default order: **Running → Queued → Finished (most recent first)**. `Tabs` at the top let the user filter to one status. A search field filters by title or job id.

Each job row renders a shadcn `Card` (compact) with:

- **Title.** The job's display title (e.g. *"Import – Order-to-Cash 2024"*; modules can supply their own job titles via the SDK, e.g. *"Discovery – Inductive miner on Order-to-Cash 2024"*).
- **Subtitle.** `{type} · {module_id?} · {target}` – short technical breadcrumb.
- **Status badge.** `queued` / `running` / `paused` / `completed` / `failed` / `cancelled`, colour-coded against CSS variables.
- **Progress.** shadcn `Progress` bar with `current / total` (e.g. *"94,210 / 184,620 events"*) and percentage.
- **Stage line.** Current `stage` from the event payload (`parsing`, `normalizing`, `indexing`, etc.) and the latest `message`.
- **Timing.** Started `Xs ago`, **estimated time remaining** (see §7.9.4), throughput (e.g. *"23,400 events/s"*).
- **Actions.** `Cancel` (running/queued) and `Retry` (failed).
- **Details** (`Dialog`, on click): payload, error and job ID, both copyable.

**Empty states.**

- No jobs ever: *"No jobs yet. Import an event log to get started."* + primary CTA.
- No active jobs but finished present: shows *Finished* group only, with a *Clear* button.

**Keyboard.** `j` then `j` opens the drawer; `Esc` closes; `Enter` opens row details.

#### 7.9.4 Time estimation

Each running job streams `{ current, total, started_at }`. The frontend computes ETA with a **moving-average rate** over the last *N* progress samples (default 20) – handles uneven progress tick rates and slows-downs without jumping.

```
elapsed   = now - started_at
rate      = ema(samples)         # events / second, exponentially-weighted, α = 0.3
remaining = (total - current) / rate
eta_text  = formatDuration(remaining)   // "~12 s", "~3 min", "~1 h 4 min"
```

If `total` is unknown (e.g. streaming source where line count isn't known yet) the row shows an indeterminate `Progress` and *Estimating…* in place of ETA. Once `total` is known mid-job, the bar transitions smoothly to determinate.

Backend hint: progress payloads include an optional `eta_seconds` so a module can override the heuristic when it has better information (e.g. a known per-event cost). Frontend prefers backend ETA when present.

#### 7.9.5 Backend support for the drawer

To power the drawer, the API exposes:

| Path | Purpose |
|---|---|
| `GET /jobs?status=&type=&since=&limit=` | List with filters, newest first; used to populate the drawer on open and after reconnects. |
| `GET /events` | Topic-filtered SSE stream (`job.*`) – drives toasts and incremental drawer updates without per-job sockets. |
| `GET /jobs/{job_id}/stream` | High-frequency progress for one job (SSE). |
| `POST /jobs/{job_id}/cancel` | Cooperative cancellation. |
| `POST /jobs/{job_id}/retry` | Re-enqueues a failed job with the same payload. |
| `POST /jobs/cancel-all` | Cancel all of the user's queued and running jobs. |
| `POST /jobs/queue/pause` `POST /jobs/queue/resume` | Control of the user's own queue (does not interrupt running jobs). |

The Job model (§8) carries for this: `title`, `subtitle`, `module_id?`, `eta_seconds?`, `rate?`, `priority`, `parent_job_id?` (for module-spawned subjobs).

---

## 8. Job & Progress Architecture

### 8.1 Job model & status

- **Job model** in the metadata DB: `id, user_id, type, title, subtitle, module_id?, payload_json, status, progress_current, progress_total, stage, message, error, rate?, eta_seconds?, priority, parent_job_id?, created_at, started_at?, finished_at?`. Status values: `queued | running | paused | completed | failed | cancelled`. The `title` / `subtitle` are user-facing strings that the producing module supplies (defaults are computed from `type` + `payload`).

### 8.2 Job types

| Type | When | Who creates | Module-scoped | Purpose |
|---|---|---|---|---|
| `event_log.import` | User uploads an event log via `/processes/import` | Platform (core) | No | Parse and normalise XES / CSV / XML / OCEL into Parquet. Multi-stage: `parsing` → `normalizing` → `indexing`. |
| `module.{module_id}.…` | Module defines a `@job`-decorated route or event handler | Module (SDK `@job`) | Yes (module_id required) | Long-running module computation (discovery on large logs, expensive aggregations, etc.). Title supplied by the module's `@job(title=...)` decorator. |

**Notes:**
- The `module_id` field is `NULL` for import jobs and set for module jobs. Module uploads run as `modules.upload`.
- When a module declares `@job(progress=True)` on a handler, the loader automatically inserts a Job row, assigns it a UUID v7, and returns `{ job_id }` to the client (non-blocking). For handlers without `@job`, the request blocks and returns the result directly.
- Module jobs inherit the same progress streaming, cancellation, and drawer integration as import jobs. The frontend treats them uniformly.

### 8.3 Job lifecycle & worker pool

- **Producer.** REST endpoints (import, module `@route` with `@job`) insert a Job row, push a marker onto an in-process `asyncio.Queue`.
- **Worker pool.** In-process asyncio tasks (configurable `WORKER_CONCURRENCY`, default 2), plus separate workers for imports. The queue takes turns between users (`jobs/queue.py`); reads that compute take a slot (`jobs/slots.py`, `modules/reads.py`). Progress is persisted every N events (default 1000) and broadcast over the event bus.
- **Stream.** The SSE routes subscribe to the in-process event bus. The client reconnects with backoff and re-reads job state from `GET /jobs`.
- **No Redis / Celery / RQ / Dramatiq.** The queue lives in memory, so the API runs as one process.
- For heavy CPU work (e.g. inductive mining on a million-event log), `JobRuntime` starts one child process per call, at most `MODULE_PROCESS_POOL_SIZE` at a time, so a cancelled computation can be killed. Module authors offload via `await ctx.run_in_process(fn, *args, **kwargs)` ([context.py](../packages/module-sdk-py/src/mate/sdk/context.py)) – standard pickling rules apply (picklable args/return) and the callable must be a module-level function, called from an otherwise-async handler. Still no broker.

---

## 9. Async / Sync Decisions

| Operation | Mode | Why |
|---|---|---|
| HTTP endpoints | async | I/O-bound (DB, file) |
| Module handlers written as sync `def` (`@route`, `@on_event`, `@job`) | `asyncio.to_thread` in the loader (§5.5) | one rule for every handler kind |
| Event-log parsing (XES → Parquet) | async, chunked, with line-progress; CPU-heavy bits via `to_thread` | progress reporting + non-blocking event loop |
| Module compute (pm4py) | `asyncio.to_thread` (or `ctx.run_in_process` for the heaviest) | pm4py is sync, CPU-bound, sometimes single-threaded GIL-bound |
| DuckDB queries | sync API wrapped in `to_thread`, **per-thread connection pool** | DuckDB is single-threaded per connection |
| Bus / capability calls | async | uniform |
| Frontend ↔ backend | async fetch + SSE | progressive UX |

**Connection pooling.** One DuckDB connection per worker thread, recycled (`contextvars`-based pool). SQLite uses `aiosqlite` with WAL mode, PostgreSQL `asyncpg`; FastAPI dependencies hand out scoped sessions.

---

## 10. Local Hosting (Docker)

The base file is [`docker-compose.yml`](../docker-compose.yml); `compose.dev.yml` adds hot reload and `docker-compose.prod.yml` the production proxy and settings ([`DEPLOY.md`](./DEPLOY.md)).

| Service | Started | Role |
|---|---|---|
| `api`, `web` | always | the application |
| `keycloak`, `keycloak-db` | always | login (OIDC) |
| `app-db` | always | PostgreSQL for the metadata |
| `module-sandbox` | profile `sandbox` | runs uploaded modules (§5.4) |
| `neo4j` | profile `graph` | graph engine for `actor_performance` |
| `prom` | profile `prom` | ProM engine for `prom_bridge` |

No Redis and no broker. Event logs and results live in the `data/` bind-mount, the metadata in the `app-db` volume: a backup needs both. The `api` and `web` containers share the `modules/` bind-mount: the API serves bundled assets under `/api/v1/modules/{id}/assets/...`, and the web container's entrypoint runs the module bundler (esbuild via [bundle-modules.mjs](../apps/web/scripts/bundle-modules.mjs)) before handing off to Next, so every bundled module's `.dist/` is fresh by the time the first request hits.

---

## 11. Built-in modules

Several modules ship bundled in `modules/` and load at platform startup. The **foundation** modules below double as the **acceptance test** for the module SDK – all are authored through the same public SDK that any third-party module would use, with no platform-side privileges.

| Module id | Category | Scope |
|---|---|---|
| `discovery` | foundation | pm4py inductive / heuristics / alpha; outputs Petri net / DFG / process tree / prefix tree |
| `performance` | foundation | Lead / sojourn / wait time, throughput, bottleneck detection |
| `performance_java` | foundation | Timing metrics from a Java jar; the reference for the JVM runtime |
| `ocel_discovery` | foundation | Object-centric (OCEL) discovery over the events / objects / relations / o2o tables |

All bundled modules with version, category and runtime are listed in [`modules/CATALOG.md`](../modules/CATALOG.md) (generated by `make catalog`). They load the same way and are owned per user like any install. Further modules come in by pull request, by upload into the sandbox (§7.6.2), or from an installed package with the `mate.modules` entry point.

---

## 12. Adding a New Module

`make new ID=my_module` writes the files of steps 1–5 as a working scaffold.

1. Create a folder under `modules/` – the folder name is arbitrary (convention: same as the module's `id`, but not enforced).
2. Create `modules/<folder>/manifest.yaml` – id, version, category, requirements, provides, consumes, **dependencies**, frontend.
3. Create `modules/<folder>/module.py` – implement `Module` class using the SDK. Handlers may be written as `async def` or plain `def`: the loader runs the plain ones in a thread (§5.5). For operations expected to run more than a few seconds, add `@job(progress=True)` (§5.6) to get a persisted job, progress streaming and a non-blocking `job_id` response.
4. Create `modules/<folder>/HOW_TO_USE.md` – the **compulsory** user guide, in the fixed format described in `modules/README.md` §2 (start from `modules/HOW_TO_USE.template.md`; check it with `uv run python -m mate.sdk.guide modules/<folder>`). An upload without a valid guide is rejected. The app shows it behind the **How to use** button on the module page, and the manual publishes it under *Module guides*.
5. Create `modules/<folder>/CHANGELOG.md` – one entry per version (§5.11).
6. *(optional)* Create `layout.json`, or `modules/<folder>/panel/` and widget files, for the frontend page.
7. *(optional)* Declare event/payload types in `events.py`.
8. Restart (or rely on hot reload in dev). On first boot the platform creates `modules/<folder>/.venv/` and `modules/<folder>/.dist/` automatically – nothing to install by hand, nothing leaks into the platform.

**Removing a module:** delete the folder. All its dependencies and bundles go with it. The platform's own dependencies are unaffected.

The platform discovers the module automatically. **No edits to `main.py`, no hardcoded frontend registry.**

---

## 13. Default User Flow

1. **Land on `/processes`.** First-time users see the empty state with a primary *Import event log* CTA.
2. **Import an event log** via *Import event log* → `/processes/import` → drop file → (CSV: column-mapping wizard) → submit. The platform allocates a `logId` (UUID v7), creates a **Job**, and returns to `/processes`. The new entry appears in the list, greyed and non-clickable, with an inline progress bar.
3. **Bottom-left dock** shows the progress of the running import.
4. On completion: toast, row un-greys, becomes clickable.
5. **Clicking a process** opens `/processes/{logId}` – a sectioned grid of module cards grouped by category (§7.4). New accounts start with the bundled modules. Available modules are clickable; unavailable modules are greyed with an inline tooltip reason; modules with missing optional deps show an amber "Limited" badge.
6. **Clicking a module card** opens `/processes/{logId}/modules/{moduleId}` – the module's deep page for that specific log. Its analysis starts on the first visit (§5.7c).
7. **Settings (`/settings`)** is reachable from the sidebar at any time. Tabs: *General*, *Privacy*, *AI*, *API & MCP*, *About*. Modules are managed on their own page, `/modules`: enable / disable / configure / uninstall, plus *Install a module*.

---

## 14. Migration Notes (vs. `oldinstructions.md`)

The previous design document described a Postgres + JSONB graph with hardcoded built-in modules registered in `main.py`. The differences worth flagging:

- **Postgres → SQLite + DuckDB + Parquet.** Gained columnar analytics. PostgreSQL later came back for the metadata of the hosted deployment (§2.1).
- **Built-in modules in `main.py` → manifest-discovered modules.** Removed the registration boilerplate; modules are now extension-point packages, and the bundled foundation modules (Discovery, Performance, Object-Centric Discovery) are authored through the same public SDK any third-party module would use (see §11).
- **Hardcoded frontend module registry → manifest-driven dynamic imports.** Frontend no longer needs edits per module.
- **Event-log workspace + per-process detail.** The old `/discover` workspace and any analytics shipped with the platform are not carried over – analytics is the responsibility of modules that live alongside the platform, not inside it.
- **Job + progress system.** Was implicit; now first-class with live streaming and a bottom-left progress dock.
- **Module-to-module communication.** Was absent; now an event bus with opt-in payload schemas. The capability registry is specified but not wired up (§5.7b).
- **OCEL.** Now supported end-to-end: `.jsonocel` / `.xmlocel` / OCEL 2.0 `.sqlite` imports parse into object-centric Parquet tables under `ocel/` (events, objects, relations, o2o), surfaced by the Object-Centric Discovery foundation module – kept separate from the case-centric XES/CSV pipeline.

---

## 15. Out of Scope

- **True streaming / real-time event ingestion (CDC).** Ingestion is batch-import based. *Watched Folders* add a storage-backed source that is polled and auto-imports new files, but there is no live event stream / change-data-capture path that ingests events as they happen.
- **A couple of narrow module-runtime limits**, documented where they apply rather than repeated here: `dependencies.npm` in a manifest is accepted but nothing installs it, and `subprocess` and JVM modules have no second log, no OCEL access and no `user_id` (§5.4).
