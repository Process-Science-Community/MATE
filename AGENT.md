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

MATE is a modular **process mining** platform: methods from papers become tools that others apply to their own event logs. It is self-hostable software plus one hosted instance. Two app services (`api` + `web`) and a bundled Keycloak (OIDC); metadata in PostgreSQL (compose stack) or SQLite (`make dev`, `make lite`, tests), event logs as Parquet queried with DuckDB, no broker. Every user has an isolated workspace; nothing crosses accounts unless it is shared on purpose.

This file is the orientation. Before a large change read the part you touch: [`docs/INSTRUCTIONS.md`](./docs/INSTRUCTIONS.md) (design), [`modules/README.md`](./modules/README.md) (module contract), [`docs/DEPLOY.md`](./docs/DEPLOY.md), [`docs/MCP.md`](./docs/MCP.md); [`docs/README.md`](./docs/README.md) indexes the rest.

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
make ci             # every CI lane (static, api + postgres, modules, web, jvm, ops, images); `make ci-plan` shows the selection
make ci-postgres    # the API suite on PostgreSQL, production's database (Docker)
make fmt            # ruff check --fix . && ruff format .
make catalog        # rebuild modules/CATALOG.md after a manifest change
make docs           # rebuild the manual in landing/docs/site
make sandbox-check  # attack tests against the module sandbox (Docker)
make codegen        # OVERWRITES the hand-written apps/web/lib/api-types.ts with types from /openapi.json
make up             # docker compose, prod-style; DEV=1 adds the dev overlay with hot reload
```

- **Run a single Python test:** `uv run --extra dev pytest apps/api/tests/test_foo.py::test_bar -v`
- **Modules:** `make new ID=x [PANEL=1]` scaffolds, `make test ID=x` runs `modules/x/tests`, `make validate` checks manifest + `HOW_TO_USE.md` + `layout.json` (all via the SDK's `mate-module` CLI). Debugging recipes per execution mode: [`docs/DEV_LITE.md`](./docs/DEV_LITE.md).
- **Type-check Python:** `uv run python scripts/ci/pyright_ratchet.py` (strict; fails only above the baseline). Plain `uv run pyright` always lists the old errors.
- **Destructive targets:** `make clean` wipes `data/` and the Docker databases, `make deploy` pushes and changes production. Run neither unless the user asked for exactly that. `make preflight` kills whatever listens on `:8000`.
- **DB migration:** add a file under `apps/api/alembic/versions/`; `make api` and the api container both run `alembic upgrade head` on boot.
- After changing API route signatures or Pydantic schemas, update `apps/web/lib/api-types.ts` by hand in the same change. Do not run `make codegen`: it replaces the names the web app imports.

## Architecture

### Monorepo layout
- `apps/api/` – FastAPI backend (Python 3.12, `src/mate/api/`).
- `apps/web/` – Next.js 15 (App Router, React 19, Tailwind, shadcn-style UI in `components/ui/`).
- `packages/module-sdk-py/` – Python SDK module authors subclass (`mate.sdk`).
- `packages/module-sdk-ts/` – index of the frontend exports panels may use. Not installed as a package: panels import the `@/` paths in `runtime-externals.json` directly.
- `packages/module-sdk-jvm/` – Java SDK for JVM modules (Gradle; `make jvm`).
- `modules/` – bundled module packages, discovered at startup (see below).
- `data/` – bind-mounted: `metadata.db` (SQLite setups only), per-user Parquet under `users/{user_id}/`, uploaded modules, cached uv runtimes. `make clean` wipes it.

The Python workspace (`pyproject.toml` `[tool.uv.workspace]`) has members `apps/api` + `packages/module-sdk-py`. The pnpm workspace (`pnpm-workspace.yaml`) has `apps/web` and `packages/module-sdk-ts`.

### Modules
Every analysis is a module under `modules/` on the same SDK as third-party code; there are no first-party hooks. Design: `docs/INSTRUCTIONS.md` §5. What you must know before editing:

- **Loader** (`apps/api/src/mate/api/modules/loader.py`): discovers manifests, builds a `.venv` and a `.dist/` bundle per module, mounts routes at `/api/v1/modules/{id}/*`, `@on_event` handlers and `@job` handlers. in_process venvs use the platform's exact Python (3.12, `.python-version`).
- A `Module` subclass is instantiated **once per process**. Handlers get a `ModuleContext` (`packages/module-sdk-py/src/mate/sdk/context.py`); depend on its Protocols, not on the implementations.
- Modules talk through the **event bus** (declare `provides:`/`consumes:`) and the **capability registry**.
- `isolation: subprocess` and `runtime: {kind: jvm}` run behind one JSON-RPC bridge (`subprocess_host.py`, `subprocess_worker.py`, `runtimes/`; contract `modules/PROTOCOL.md`; reference `modules/performance_java`). JVM conformance cases need `make jvm` and a JDK, else they skip.
- **Submodules** (`Module.submodules()`, `modules/ocelescope_bridge`): a loaded id need not have a folder. Use `LoadedModule.discovered.folder` / `parent_id`, never `modules/<id>`.
- **Ownership** is per user (`module_installs`), the code is shared. Never assume a module is enabled for everyone.
- **Panels** are bundled by `apps/web/scripts/bundle-modules.mjs`, not by the Next build, and may import only `@/` paths listed in `apps/web/lib/runtime-externals.json`.
- **Outputs** (manifest `outputs:`, package `mate/api/module_outputs/`) are typed results for the generic viz cards and MCP. Never call them "datasets": that word means published event logs, and a manifest with `datasets:` fails validation.
- **`HOW_TO_USE.md`** is mandatory (`mate.sdk.guide`; upload rejects a missing one). Changing a module's controls, defaults or limits means updating it in the same change. Check: `uv run python -m mate.sdk.guide modules`.
- When working on a module, never edit `apps/api`, `apps/web` or their dependency files to ship it; its dependencies belong in its manifest.

### Precompute and stored results
Modules compute lazily; a log is `ready` once parsed. Details: `docs/INSTRUCTIONS.md` §5.7(c) and §5.12. Rules:

- Start a precompute only through `ModuleProcessingCoordinator.ensure` (`modules/processing.py`) or `ModuleLoader.submit_precompute`, never `runtime.submit` by hand.
- Every data change must bump `EventLog.data_revision`; results of an older revision or module version are `stale`.
- Read cached results only when `ResultCache.is_current` says so (`modules/cache.py`). The `.rev` stamp also records time, dataset settings and library versions; `GET /event-logs/{id}/modules/{module}/origin` and `…/origin/method` (page: *Cite this result*, MCP: `get_result_method`) show them.
- Writes to one `log_module_runs` row happen under its per-(log, module) lock.
- The page gates on the run (`ModuleRunGate`, `CardRunGate`). These hooks use the **app** QueryClient (`getAppQueryClient`); module pages and dashboards own isolated clients.
- Job progress is optional (`@job(progress=False)`). Long jobs *should* call `ctx.progress.update(...)`; a silent one shows an indeterminate bar.

### Event bus and jobs
- **Bus** (`apps/api/src/mate/api/events/bus.py`): in-process pub/sub with bounded queues (oldest dropped). **Tenant-isolation invariant:** every user-scoped event MUST carry `user_id`; the stream fan-out filters by it, and omitting it leaks the event to all users.
- **Streams are Server-Sent Events, not WebSocket** (`GET /api/v1/events`, `GET /api/v1/jobs/{id}/stream`): the production proxy chain drops WS upgrades. The client is `apps/web/lib/ws.ts` (old name kept for the SDK alias).
- **Jobs** (`apps/api/src/mate/api/jobs/runtime.py`): asyncio queue in memory, so the API is one process. Accounts take turns; imports have their own workers (`jobs/queue.py`). `main.py`'s `_job_event_recorder_loop` mirrors finished jobs into the usage stream; the runtime needs no tracking code.
- **Module GETs that compute** go through `modules/reads.py`: one computation per question, a slot from `jobs/slots.py`, `503` + `Retry-After` when none is free. Read only the columns you need: `ctx.event_log.pandas(columns=[...])`.

### Auth & tenant isolation
Login is mandatory. Web side: Auth.js v5 (`apps/web/auth.ts`), JWT-only sessions (no DB adapter), Keycloak OIDC, token rotation in the `jwt` callback. API side: PyJWT + JWKS validation (`apps/api/src/mate/api/auth/`). Every resource is keyed by the Keycloak `sub` claim; `CurrentUserDep` resolves it and upserts the `users` row on first sighting. On-disk data lives under `data/users/{user_id}/`. The realm role `admin` gates `/admin/export`. The browser calls the FastAPI backend **directly** via `NEXT_PUBLIC_API_URL` (CORS-configured); server components read the session with `auth()` and fetch over `INTERNAL_API_URL`.

### Event log ingest
Upload XES / XES.gz / CSV → parsed (`apps/api/src/mate/api/ingest/`) → stored as Parquet, queried via DuckDB, one connection per request. Modules read logs through `ctx.event_log`; prefer DuckDB for aggregations.

### Web app
Next.js App Router under `apps/web/app/`: `(auth)/` for login, `(platform)/` for the authed app (`processes`, `models`, `dashboards`, `settings`, `admin`, `profile`). Data fetching via TanStack Query (`lib/queries.ts`, `lib/*-queries.ts`); client state via Zustand (`lib/stores/`). The typed fetch wrapper is `lib/api.ts`. `@/*` → `apps/web/`, `@modules/*` → `modules/`.

## Current direction (read before module, security or hub work)

- Plan, decisions and open items: [`docs/strategy/hub-roadmap.md`](./docs/strategy/hub-roadmap.md) (course and research first, then one partner pilot, then the hub; success measures; staged plan; open follow-ups).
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
