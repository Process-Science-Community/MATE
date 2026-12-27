# AGENT.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Output style (every agent and subagent)
- Answer first, in the language of the request. No preamble, no recap of the task, no closing offer.
- As short as the question allows: a question gets 1–5 sentences, a finished change at most about
  15 lines: what changed, how it was checked, what is open. More only when asked for detail.
- Problem → cause → fix. One line per point, at most 5 points per list, no nested lists.
- Paths, commands and identifiers in inline code. Point to `file:line` instead of pasting code or logs;
  from a log, quote only the line that matters.
- Never shorten away: failed or skipped checks, risks, data loss, decisions the owner must take.
- While working: no narration of single steps. Subagents return findings only, one line each with `file:line`.
- Code, commit messages and docs stay in English and in full sentences; docs say each thing once and link to it.

## What this is

Mate is a locally-hosted, modular **process mining** platform. Two app services (`api` + `web`) plus a bundled Keycloak (OIDC) for login. All application data is embedded and on-disk (SQLite metadata + DuckDB/Parquet event logs) – no broker, no cloud. Every user gets a fully isolated workspace; nothing crosses accounts.

Deeper rationale lives in [`docs/INSTRUCTIONS.md`](./docs/INSTRUCTIONS.md) (design) and [`modules/README.md`](./modules/README.md) (the module authoring contract). [`docs/DEPLOY.md`](./docs/DEPLOY.md) covers the VM deploy; [`docs/MCP.md`](./docs/MCP.md) is the MCP server's consumer reference (tools, scopes, client setup). [`docs/README.md`](./docs/README.md) indexes every doc. Read those before large changes – this file is the orientation, not the full spec.

## Commands

Two toolchains: **uv** (Python workspace) and **pnpm** (JS workspace). The `Makefile` is the source of truth – `make help` lists everything.

```bash
make install        # uv sync --extra dev  +  pnpm install
make dev            # run API (uvicorn --reload) + web (next dev) together, no Docker
make lite           # low-memory native stack, no .env: MODULES=a,b, demo login, data/lite/, debugpy :5678 (docs/DEV_LITE.md)
make api        # API only – runs alembic upgrade head first, then uvicorn
make web        # web only
make test           # uv run --extra dev pytest apps/api/tests -v
make typecheck      # cd apps/web && pnpm typecheck (tsc --noEmit)
make check-changed  # run the CI lanes this diff selects (vs origin/main) – do this before pushing
make ci             # every CI lane (static, api + postgres, modules, web, jvm); `make ci-plan` shows the selection
make ci-postgres    # the API suite on PostgreSQL, production's database (Docker)
make fmt            # ruff check --fix . && ruff format .
make catalog        # rebuild modules/CATALOG.md after a manifest change
make docs           # rebuild the manual in landing/docs/site
make sandbox-check  # attack tests against the module sandbox (Docker)
make codegen        # regenerate apps/web/lib/api-types.ts from the running API's /openapi.json
make up             # docker compose, prod-style; DEV=1 adds the dev overlay with hot reload
```

- **Run a single Python test:** `uv run --extra dev pytest apps/api/tests/test_foo.py::test_bar -v`
- **Modules:** `make new ID=x [PANEL=1]` scaffolds, `make test ID=x` runs `modules/x/tests`, `make validate` checks manifest + `HOW_TO_USE.md` + `layout.json` (all via the SDK's `mate-module` CLI). Debugging recipes per execution mode: [`docs/DEV_LITE.md`](./docs/DEV_LITE.md).
- **Type-check Python:** `uv run python scripts/ci/pyright_ratchet.py` (strict; fails only above the baseline). Plain `uv run pyright` always lists the old errors.
- **Destructive targets:** `make clean` wipes `data/` and the Docker databases, `make deploy` pushes and changes production. Run neither unless the user asked for exactly that. `make preflight` kills whatever listens on `:8000`.
- **DB migration:** add a file under `apps/api/alembic/versions/`; `make api` and the api container both run `alembic upgrade head` on boot.
- After changing API route signatures or Pydantic schemas, run `make codegen` (API must be running on `:8000`) so the web app's generated types stay in sync.

## Architecture

### Monorepo layout
- `apps/api/` – FastAPI backend (Python 3.12, `src/mate/api/`).
- `apps/web/` – Next.js 15 (App Router, React 19, Tailwind, shadcn-style UI in `components/ui/`).
- `packages/module-sdk-py/` – Python SDK module authors subclass (`mate.sdk`).
- `packages/module-sdk-ts/` – index of the frontend exports panels may use. Not installed as a package: panels import the `@/` paths in `runtime-externals.json` directly.
- `packages/module-sdk-jvm/` – Java SDK for JVM modules (Gradle; `make jvm`).
- `modules/` – bundled module packages, discovered at startup (see below).
- `data/` – bind-mounted: `metadata.db` (SQLite), per-user Parquet under `users/{user_id}/`, uploaded modules, cached uv runtimes. `make clean` wipes it.

The Python workspace (`pyproject.toml` `[tool.uv.workspace]`) has members `apps/api` + `packages/module-sdk-py`. The pnpm workspace (`pnpm-workspace.yaml`) has `apps/web` and `packages/module-sdk-ts`.

### The module system (the heart of the platform)
Modules are the extension mechanism – process-discovery, performance, complexity, drift detection, etc. all ship as modules under `modules/`, using the exact same SDK as third-party/user modules (no privileged first-party hooks).

- **Loader** (`apps/api/src/mate/api/modules/loader.py`) discovers `modules/*/manifest.yaml` on startup, validates the dep graph, materialises each module's own `.venv` (`uv venv` + `uv pip install`, deps declared in the manifest, hashed to skip unchanged) and esbuilt frontend bundle (`.dist/`), then topologically mounts them: routes at `/api/v1/modules/{id}/*`, `@on_event` handlers on the bus, `@job` handlers on the queue. **in_process venvs are built on the platform's exact interpreter (ABI-locked, currently 3.12) – a manifest's `requires-python` is a validation gate for in_process but an interpreter selector for subprocess** (`installer.py`). The repo's `.python-version` pins the platform to 3.12 so dev and Docker agree.
- A module is a `Module` subclass (`module.py`) instantiated **once per process**. Handlers receive a `ModuleContext` (`packages/module-sdk-py/src/mate/sdk/context.py`) exposing the event log (DuckDB/pandas/polars/pm4py), per-`(log_id, module_id)` cache, config, progress reporter, bus, and capability registry. All as typed Protocols – depend on the Protocol, not the impl.
- Modules talk to each other two ways: the **event bus** (fire-and-forget, must declare `provides:`/`consumes:` in the manifest) and the **capability registry** (typed request/response RPC).
- `isolation: subprocess` in a manifest runs the module in a long-lived worker on its own venv Python, proxied over Unix-socket JSON-RPC (`subprocess_host.py` / `subprocess_worker.py`) – for a **different Python version** than the platform or a hard native-lib conflict. Supports `@route`/`@job`/`@on_event`; DataFrames (`event_log.pandas()/polars()/pm4py()`) cross via a Parquet handoff on the shared filesystem.
- **Modules don't have to be Python.** A manifest `runtime:` block (`kind: jvm`, self-contained fat jar, JRE baked into the api image) mounts the module through the same bridge; the wire contract is `modules/PROTOCOL.md`, per-runtime materialise/launch lives in `apps/api/src/mate/api/modules/runtimes/`, and `modules/performance_java` is the reference. Node/R kinds are design-reserved (rejected today). Worker crashes auto-respawn with backoff (`test_bridge_respawn.py`); cross-runtime conformance in `test_worker_conformance.py` (JVM cases need `make jvm` + a JDK, else they skip).
- **A module can bring modules along** (`Module.submodules()` + `ctx.refresh_submodules()`, loader `_sync_submodules`): each gets its own tile, page, settings and guide, lives in the parent's folder and shares its result cache. `modules/ocelescope_bridge` turns every installed Ocelescope plugin into one. A loaded id therefore need not have a folder of its own: use `LoadedModule.discovered.folder` / `parent_id`, never `modules/<id>`.
- **Per-user ownership** is reference-counted via the `module_installs` table – modules are shared in-process code but each user owns their install (gates list/upload/delete). Don't assume a module is globally enabled.
- **Frontend panels** are bundled separately by `apps/web/scripts/bundle-modules.mjs` (runs on `predev`/`build` and watches in dev), NOT by the Next build. Panels may only import `@/` paths listed in `apps/web/lib/runtime-externals.json` – other imports break the esbuild bundle.
- **Module outputs** are a module's named, typed data results, declared under manifest `outputs:` (`table`/`graph`/`kpi`/`tree`/`blob`, each an existing GET route) and drawn by the platform's generic viz cards (`output_ref` in `layout.json` and dashboards; catalog `GET /api/v1/module-outputs/catalog`, package `mate/api/module_outputs/`; MCP `list_module_outputs` / `get_module_output_data`). Never call them "datasets": that word is reserved for published event logs (`docs/strategy/dataset-hub-plan.md`), and a manifest with `datasets:` fails validation.
- **Every module ships `HOW_TO_USE.md`** (fixed format, validated by `mate.sdk.guide`; spec in `modules/README.md` §2). One file feeds the topbar **How to use** panel (`GET /api/v1/modules/{id}/guide`, `has_guide` on `ModuleSummary`) and the manual's *Module guides* group. Upload rejects a missing/invalid guide; boot and hot reload only warn. Check with `uv run python -m mate.sdk.guide modules`, rebuild the manual with `make docs`. Changing a module's controls, defaults or limits means updating its guide in the same change.

When working on a module, never edit `apps/api` or `apps/web` to ship it, and never touch `apps/api/pyproject.toml` / `apps/web/package.json` from a module – its deps belong in its manifest.

### Event bus (`apps/api/src/mate/api/events/bus.py`)
In-process pub/sub. Each subscriber has a bounded queue (oldest dropped when full – a `job.progress` tick is expendable). Drives the frontend `GET /api/v1/events` (topic-filtered SSE) and per-job `GET /api/v1/jobs/{id}/stream` (also SSE). These are **Server-Sent Events, not WebSocket** – the prod proxy chain (uni edge proxy → Caddy → api) carries HTTP streaming transparently but drops WS upgrades, so a WS handshake reaches the API as a plain `GET` and 404s; the client (`apps/web/lib/ws.ts`, name kept for the module-SDK alias) reads SSE over `fetch` with a `Bearer` header. **Tenant-isolation invariant:** every user-scoped bus event MUST carry `user_id` – the stream fan-out filters by it server-side, and omitting it leaks the event to all users.

### Job runtime (`apps/api/src/mate/api/jobs/runtime.py`)
asyncio-based queue (no external broker) that takes turns between users; imports have their own workers (`jobs/queue.py`). A module GET that computes on the spot goes through `modules/reads.py`: one computation per question, a slot from `jobs/slots.py`, `503` + `Retry-After` when none is free. Read only the columns you need: `ctx.event_log.pandas(columns=[...])`. Long operations (`@job` handlers, log import) run here and stream `job.queued|started|progress|completed|failed|cancelled` over the bus. `main.py`'s `_job_event_recorder_loop` mirrors terminal job events into the analytics stream, so the runtime itself needs no tracking code.

### Job progress & lazy module processing
- **Progress is optional, never enforced.** `@job(progress=False)` is the default; `ctx.progress.update(...)` takes a fraction `[0,1]`, an absolute `current`+`total`, or a running `int` counter. A silent job degrades to an indeterminate "Working…" bar; a running job that stops ticking for `STALL_THRESHOLD_MS` (3 min, `apps/web/lib/stores/jobs.ts`) shows a client-side "no progress" hint. Long jobs *should* emit something live — it's a guideline + author-checklist item, not a runtime gate.
- **Modules compute lazily; a log is `ready` as soon as it is parsed.** A module's precompute is `@on_event("log.imported")` (or `ocel.imported`) + `@job`. It runs only when asked – the module page, a dashboard card or an MCP read calls `ModuleProcessingCoordinator.ensure` (`modules/processing.py`) – or at import if the manifest says `precompute: eager` (admin-overridable in Admin → Modules). Job-backed `@on_event` runners no longer submit directly: they hand each event to `ModuleLoader.precompute_dispatcher`, which runs the module only if it is eager or already in the log's *working set* (it ran there before and didn't fail), and is enabled + available. Submit with `ModuleLoader.submit_precompute`, never `runtime.submit` by hand.
- **State is one `log_module_runs` row per (log, module).** `idle` (no row) and `stale` (`data_revision` / module version moved on) are derived at read time. Every data change (import, reimport/remap, committed filter, cell edit) bumps `EventLog.data_revision`; filter/reimport refresh the working set via the re-published `log.imported`, cell edits via a debounced `schedule_refresh`. `ensure` empties the module's `ResultCache` (keeping `__*` keys) before re-running a stale result. Each cache entry's `.rev` stamp names the data revision, module version and time that wrote it (`modules/cache.py:Stamp`); `is_current` needs both to match, and `GET /event-logs/{id}/modules/{module}/origin` shows them.
- **Ordering is pull-based.** `ensure` runs prerequisites first (`ModuleLoader.precompute_deps`: producers it chains off via `<module_id>.completed` + hard `requirements.modules`) and parks the dependent as a `queued` row with no job; it is released when they finish, or failed if one fails/cancels. The platform still auto-emits `<module_id>.completed` on success. Writes to one row run under a per-(log, module) lock, including the terminal-job handler.
- **The frontend gates on it.** `ModuleRunGate` (module page, when `ModuleSummary.precompute_deps` is non-empty) and `CardRunGate` (dashboard cards, owners only) POST `/event-logs/{id}/module-runs/{module}` and show progress + Cancel; `GET …/module-runs` + the `module_run.updated` SSE event (carries `user_id`) keep it live. These hooks use the **app** QueryClient (`getAppQueryClient`) – module pages and dashboards own isolated clients.

### Auth & tenant isolation
Login is mandatory. Web side: Auth.js v5 (`apps/web/auth.ts`), JWT-only sessions (no DB adapter), Keycloak OIDC, token rotation in the `jwt` callback. API side: PyJWT + JWKS validation (`apps/api/src/mate/api/auth/`). Every resource is keyed by the Keycloak `sub` claim; `CurrentUserDep` resolves it and upserts the `users` row on first sighting. On-disk data lives under `data/users/{user_id}/`. The realm role `admin` gates `/admin/export`. The browser calls the FastAPI backend **directly** via `NEXT_PUBLIC_API_URL` (CORS-configured); server components use `apiServer()` with the cookie-backed token.

### Event log ingest
Upload XES / XES.gz / CSV → parsed (`apps/api/src/mate/api/ingest/`) → stored as Parquet, queried via a pooled DuckDB connection (`duckdb/pool.py`). Modules read logs through `ctx.event_log`; prefer DuckDB for aggregations.

### Web app
Next.js App Router under `apps/web/app/`: `(auth)/` for login, `(platform)/` for the authed app (`processes`, `models`, `dashboards`, `settings`, `admin`, `profile`). Data fetching via TanStack Query (`lib/queries.ts`, `lib/*-queries.ts`); client state via Zustand (`lib/stores/`). The typed fetch wrapper is `lib/api.ts` (browser) / `lib/api-server.ts` (server). `@/*` → `apps/web/`, `@modules/*` → `modules/`.

## Current direction (read before module, security or hub work)

- Plan, decisions and open items: [`docs/strategy/hub-roadmap.md`](./docs/strategy/hub-roadmap.md) (MATE as "the Hugging Face for process science"; Hugging Face comparison; staged roadmap; tracking/privacy and large-log follow-ups).
- Code under `modules/` is reviewed and **not sandboxed**: `in_process` runs in the API, `subprocess` inherits the API's full env. Code under `data/uploaded_modules/` is unreviewed and **always** runs through `SandboxBridge` (`modules/sandbox.py`): never import it, unpickle its output, run its SQL or read its files on the host. Run `make sandbox-check` after changing `sandbox*.py`, the worker bridge or the `module-sandbox` service.
- Module upload needs `MODULE_UPLOAD_ENABLED=true` and a sandbox (`MODULE_SANDBOX_DIR`, compose profile `sandbox`; lite mode runs a plain child process instead). An upload is private until an admin approves it (`modules/reviews.py`, Admin → Modules). Approved = every account can add it (`GET /modules/catalog`); *Recommended* (the admin default set) is a separate switch. A new version of an approved module is staged in `.pending-<id>-<hash>` and never runs before its own approval.
- Custom watched-folder paths are admin-only (`auth/dependencies.py:may_watch_custom_path`).
- Every DuckDB connection must call `duckdb/pool.py:apply_resource_limits`.
- Production DB is Postgres; tests and lite run SQLite. Raw SQL functions must work on both (see the helpers in `routes/admin_insights.py`).

## Conventions
- Python: ruff (line length 100, formatter-enforced) + pyright strict. Alembic version files are exempt from lint.
- Analytics/tracking: capture **every** DOM click, not just interactive elements. Avoid ad-blocker trigger words (`/analytics`, `/events`, `/track`) in API paths – use `/usage`, `/sync`, `/insights` instead (existing routes already follow this).
- Onboarding completion and other account-scoped flags are **per-user server state** (UserSetting via the API), not localStorage.
- Mutations that edit an existing resource are **optimistic**: `onMutate` cancels in-flight queries, snapshots the cache, and writes the expected next state; `onError` rolls back from the snapshot; `onSettled` invalidates to reconcile with the server (canonical examples in `lib/queries.ts`). Plain `onSuccess`-invalidate is fine only for create/duplicate, where there's no prior row to update.
