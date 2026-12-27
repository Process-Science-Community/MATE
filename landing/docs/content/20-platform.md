<!-- Platform — how MATE works, for contributors and operators. -->

<!-- group: Platform -->

# Architecture and data
<!-- slug: architecture -->

Services, state locations, and the path from an uploaded file to a queryable log.

## Services

| Service | Technology | Role | Port |
| --- | --- | --- | --- |
| `api` | Python 3.12, FastAPI | Routes, module loader, jobs, ingest, MATE AI proxy, MCP server | `8000` |
| `web` | Next.js 15, React 19 | Interface, plus esbuild bundling of module frontends | `3000` |
| `keycloak` | Keycloak 26 | OIDC login, realms, roles | `8080` |
| `app-db` | Postgres 16 | Application metadata — the only database the platform reads | internal |
| `keycloak-db` | Postgres 16 | Keycloak's own store | internal |
| `neo4j` | Neo4j 5 | Sidecar for graph-backed modules, behind the `graph` compose profile | loopback |
| `prom` | Java 8, ProM 6 | Engine for `prom_bridge`, behind the `prom` profile | loopback |
| `module-sandbox` | The API image | Runs uploaded modules without network, secrets or database, behind the `sandbox` profile | none |

A host development API runs on SQLite instead, so `make dev` and the test suite need no database server.

:::stack title="How a request travels" caption="Two client paths into one API. The API owns the stores, and reaches outside the host only for what you configured."
- Browser
  - Next.js server components · cookie-backed session
  - Direct API calls · `NEXT_PUBLIC_API_URL`, CORS, Bearer token
- `web` · renders the interface, bundles module frontends
- `api` · routes, modules, jobs, ingest, MCP
  - `app-db` · users, logs, jobs, settings, shares
  - Parquet · event logs and module results under `data/`
  - DuckDB · in-process SQL over Parquet
- Outside the host, only when configured
  - Keycloak · login and JWKS token validation
  - LLM providers · MATE AI and module AI features
  - S3-compatible bucket · `STORAGE_MODE=s3`
:::

## Repository layout

```tree title="Repository"
mate/
├── apps/api/                # FastAPI backend (src/mate/api)
├── apps/web/                # Next.js frontend (app/, components/, lib/)
├── modules/                 # bundled modules – discovered at startup
├── packages/
│   ├── module-sdk-py/       # Python SDK (mate.sdk)
│   ├── module-sdk-ts/       # index of the frontend exports panels may use
│   └── module-sdk-jvm/      # Java SDK
├── data/                    # bind-mounted state
├── docs/                    # design spec, deploy runbook, MCP reference
├── infra/                   # Caddyfile, Keycloak realm and scripts
└── landing/                 # public site and this manual
```

`modules/` sits outside `apps/` on purpose: it is the extension point, and a module is authored and shipped on its own. Folder names are arbitrary — the manifest's `id` is authoritative.

## Technology choices

| Concern | Choice | Why |
| --- | --- | --- |
| Metadata | Postgres (SQLite in dev and tests) | Transactions and concurrency where they matter, zero setup where they do not. |
| Event data | Parquet | Columnar, compressed, 5–20× smaller than XES, readable by every Python data tool. |
| Queries | DuckDB | Embedded SQL over Parquet; no service to run, sub-second aggregation. |
| Jobs | asyncio queue + job rows | No broker, no extra container, state that survives a restart. |
| Live updates | Server-Sent Events | The production proxy chain carries HTTP streaming but drops WebSocket upgrades. |
| Types | Pydantic → OpenAPI → `openapi-typescript` | One schema, generated types, no drift. |

## Metadata tables

| Group | Tables |
| --- | --- |
| Identity and access | `users` (a mirror of the Keycloak subject), `api_tokens`, `user_settings`, `system_settings`, `control_policies` |
| Logs | `process_logs`, `process_folders`, `watched_folders`, `watched_folder_files`, `event_edits` |
| Work | `jobs` (status, progress, payload, parent job) |
| Modules | `module_configs` (per user), `log_module_configs` (per event log), `log_module_runs` (compute state), `module_installs`, `module_reviews` (approval of uploads), `module_feedback`, `module_layouts` |
| Datasets | `hub_datasets`, `hub_dataset_revisions` |
| Sharing | `dashboards`, `teams`, `team_members`, `dashboard_shares` |
| Usage (optional) | `analytics_sessions`, `analytics_events`, plus the OCEL-shaped `analytics_objects`, `analytics_object_relations`, `analytics_event_objects` |

Logs, folders, watched folders, and teams use soft deletes: the row stays for audit and cascade bookkeeping while the data is removed.

## On-disk layout

```tree title="data/"
data/
├── users/{user_id}/
│   ├── event_logs/{log_id}/
│   │   ├── meta.json         # source format, ingest stats, detected schema, roles
│   │   ├── events.parquet    # event table, sorted by (case, timestamp)
│   │   ├── cases.parquet     # cached per-case aggregates
│   │   ├── original.*        # the untouched upload, for re-import and export
│   │   └── ocel/             # events, objects, relations, o2o (OCEL only)
│   └── module_results/{log_id}/{module_id}/
├── datasets/{dataset_id}/r{n}/    # published dataset revisions, immutable
├── staging/{user_id}/{token}/     # uploads awaiting confirmation (swept after 2 h)
├── uploaded_modules/{module_id}/  # modules installed by upload
└── uv-python/                     # cached interpreters and wheels
```

Log ids and job ids are UUID v7: time-ordered, so they sort and index well without coordination. Display names never appear in URLs, so renaming never breaks a link.

## The import pipeline

| Stage | Module | Does |
| --- | --- | --- |
| Detect | `ingest/detect.py` | Format family from the extension, refined by content sniffing (including OCEL vs case-centric). |
| Decompress | `ingest/compression.py` | gzip, bzip2, xz, zip. |
| Stage | `ingest/staging.py` | Bytes land under `data/staging/{uid}/{token}/` so probing and confirming never re-upload. |
| Probe | `ingest/probe.py` | A bounded sample proposes column roles. |
| Parse | `ingest/{xes,csv_parser,xml_parser,json_parser,ocel}.py` | Format-specific parsing into one frame; XES streams. |
| Map · coerce · aggregate | `mapping.py`, `parquet_coerce.py`, `aggregation.py` | Apply roles, type the columns, normalise timestamps, compute case aggregates. |
| Store · dispatch | `storage.py`, `dispatch.py` | Write the Parquet set, bump the log's data revision, flip the status to `ready`, emit `log.imported`. |

Automatic repairs (duplicate columns, text that should be numeric, mixed timestamp formats) are recorded and reported rather than rejected.

## Storage modes

| Mode | Behaviour |
| --- | --- |
| `local` (default) | One copy of everything under `data/`; the directory is the backup. |
| `s3` | An S3-compatible bucket is authoritative and local disk is a bounded cache with an eviction reaper. |

Details, including migration and quota: [Backup, storage and limits](backup-and-storage.html).

# Jobs, modules and isolation

The job queue, the event bus, and the module system, for module authors and operators.

## The job model

:::flow title="Job lifecycle" caption="Every job ends in a terminal state. A failed or cancelled upstream skips its dependents rather than blocking them."
`queued` → `running` → `completed` · dependents released
`running` → `failed` · the error is kept on the row
`running` → `cancelled` · cooperative, then SIGKILL for isolated workers
`queued` → `paused` · the queue was paused; running jobs continue
:::

| Aspect | Behaviour |
| --- | --- |
| Persistence | The job row and its payload survive restarts; a boot-time pass reconciles logs left mid-import. |
| Progress | A fraction or a count pair, persisted every 1000 events, plus a stage label. |
| Timeouts | `JOB_EXECUTION_TIMEOUT_SECONDS` (default 1800) force-stops a job and its offload children. |
| Retry | The stored payload replays the same work. |

The queue is an in-process asyncio queue sized by `WORKER_CONCURRENCY` (default `2`, admin-changeable live). It takes turns between accounts and gives imports their own places. Heavy CPU work moves to a process pool through `ctx.run_in_process(...)`, bounded by `MODULE_PROCESS_POOL_SIZE` and, per user, by `MAX_OFFLOADS_PER_USER`.

## The event bus

In-process pub/sub, with a bounded queue per subscriber: when one fills, the oldest entry is dropped — acceptable for a progress tick, not for a terminal event.

| Topic | Emitted when |
| --- | --- |
| `job.queued` · `job.started` · `job.progress` · `job.completed` · `job.failed` · `job.cancelled` | Job lifecycle |
| `job.plan` · `job.snapshot` · `job.queue.paused` · `job.queue.resumed` | Plan published, client resync, queue control |
| `log.imported` · `ocel.imported` · `log.ready` | Import normalised (also re-sent when a committed filter changes the data) · the log is open |
| `module_run.updated` | A module's compute state for a log changed |
| `<module_id>.completed` | A module's precompute succeeded for a log |
| `module.log.*` · `module.installed` · `module.uninstalled` | Module log line · install finished · module removed |

`GET /api/v1/events?topic=…` is the platform stream, `GET /api/v1/jobs/{id}/stream` the per-job one; both are SSE with a Bearer header, and the client reconnects with backoff.

## The module system

| Stage | Behaviour |
| --- | --- |
| Discovery | Scans `modules/*/manifest.yaml` one level deep, plus installed packages exposing the `mate.modules` entry point. |
| Validation | Parses manifests and builds the dependency graph; a cycle or a missing hard dependency logs a named error (`modules.discovery.dependency_cycle`, `…requirement_missing`) and drops that module plus everything depending on it — the rest still boots. |
| Materialisation | Creates or reuses `modules/<folder>/.venv` (hashed dependency block) and bundles the frontend into `.dist/`. |
| Mount | Routes under `/api/v1/modules/{id}/*`, event handlers on the bus, job handlers on the queue, capabilities in the registry. |
| Gating | Per log: log model, required columns, `min_events`/`min_cases`, required modules, and the user's enable switch. |
| Hot reload | Dev only: changed files reload in place; a changed dependency block rebuilds that module's environment. |

**Precompute** is declared by stacking `@on_event("log.imported")` and `@job` on one handler, and it is **lazy**: a log is `ready` once parsed, and a module computes for it only when something asks — opening the module page, a dashboard card, or an MCP read — or at import for a manifest that says `precompute: eager` (an admin can override that per module). One row per (log, module) in `log_module_runs` records the state (`queued`, `running`, `ready`, `failed`, `cancelled`); `idle` and `stale` are derived by comparing the row with the log's data revision and the module's version, so a data change never has to touch a row. Requests are deduplicated per (log, module).

A committed filter, a reimport or a cell edit bumps the data revision and re-runs only the modules already computed on the log, with their result cache emptied first (cell edits wait for a pause). Ordering is pull-based: asking for a module first runs what it depends on — the modules it chains off via `<module_id>.completed`, and its hard `requirements.modules` — and parks it until they finish. A module whose upstream fails or is cancelled is failed with that reason, never left waiting. A run lost to an API restart is resubmitted at boot.

**Install** is a job: an uploaded archive (`POST /api/v1/modules/install`) lands in `data/uploaded_modules/{id}/`, after it was validated, scanned, given its dependencies and started once in the sandbox — a failure leaves the earlier version in place. It is private to the uploader until an administrator approves that version under *Admin → Modules*; then every account can add it, and a separate switch recommends it to all. A new version of an approved module waits in its own folder until it is approved, while the old one keeps running. Uploaded modules always run in the sandbox: a separate container without network, secrets or database access, reached over the same worker bridge as other runtimes. Git-URL and registry installs are specified in the design docs but not implemented; discovery separately picks up installed packages that expose the `mate.modules` entry point. Ownership is reference-counted per user, and shared artifacts are deleted at zero owners, except those of bundled and approved modules.

**Submodules** are modules a reviewed in-process module brings along by overriding `Module.submodules()`. Each has its own tile, page, settings and guide, with an id that starts with the parent's. `ocelescope_bridge` uses this: every plugin an administrator installs there is a module of its own. Such plugins run in a separate process, not in the sandbox.

## Isolation modes

| Mode | Declared by | Runs in | Use it when |
| --- | --- | --- | --- |
| In-process, thread | `isolation: in_process`, `execution: thread` (default) | The API process, thread pool | Almost everything. |
| In-process, killable worker | `execution: worker` | A throwaway child of the API | Long native calls that ignore cooperative cancellation. |
| Subprocess | `isolation: subprocess` | A long-lived worker on the module's own interpreter | A different Python version, or a native-library conflict. |
| Foreign runtime | `runtime: { kind: jvm }` | A worker started from the module's own fat jar | Java methods. |
| Sandbox | Not declared: always, for uploaded modules | A worker in the `module-sandbox` container, as its own system user | Code nobody has reviewed. |

In-process modules run on the platform's interpreter (currently 3.12) and are ABI-locked to it: `requires-python` is a *validation gate* there, and an interpreter selector for subprocess modules. Each module's `.venv` is private; `inherit` names libraries the platform already ships (pandas, numpy, pm4py, duckdb) — an in-process module resolves them from the platform's interpreter, while a subprocess module installs them into its own environment, because no interpreter is shared across the process boundary.

The **subprocess bridge** is a Unix socket with newline-delimited JSON: a 30-second handshake, `ctx.*` calls proxied back to the host, DataFrames handed over as Parquet, a three-second soft-cancel window followed by `SIGKILL`, and automatic respawn with exponential backoff (capped at 30 s, five consecutive attempts, ladder reset after 60 s of stable uptime). The **JVM runtime** speaks the same protocol, so the SDK surface (`eventLog()`, `cache()`, `bus()`, `progress()`, …) is equivalent.

**Sidecars** are optional compose profiles the operator starts; the module only connects to a configured address, probes health, wipes its scratch space before and after a run, and keeps results in `ctx.cache`.

## MATE AI internals

Prompt assembly per call: base system prompt → navigation note → only if the user allowed *Access process data*: the process list, activity and variant aggregates (≤40 activities, top 15 variants; skipped for OCEL) and cached module outputs within a character budget → the user's own prompt. Raw rows are never part of any of it: the module context built for an AI call has its event-log accessors replaced by objects that raise on access — the same mechanism the MCP server uses.

Guidance is cached per module and log together with a hash of the payload it was generated from, so it invalidates itself when the underlying result changes.

## Observability

| Endpoint | Returns |
| --- | --- |
| `GET /health` | Liveness for containers and the deploy script. |
| `GET /api/v1/system/storage` | Disk usage by category. |
| `GET /api/v1/system/resources` | Live CPU and memory (admin). |
| `GET /api/v1/system/jobs` · `PUT` | Worker concurrency; resize it live (admin). |
| `GET /api/v1/system/diagnostics` | The copy-paste diagnostics blob. |
| `GET /api/v1/system/mcp-metrics` | Prometheus text for MCP calls, latency, and rate limits. |

Logs are structured, namespaced per module, and mirrored into a bounded in-memory ring buffer that the admin Jobs page tails. Container logs are capped by the compose log driver so a noisy module cannot fill the disk.

# Security and privacy

The invariants that protect a deployment, and the controls on data leaving it.

## Tenant isolation

- Every resource carries the owning user's id, and ownership is checked on every read and write path.
- Filesystem paths are derived from `data/users/{user_id}/`.
- Every user-scoped bus event carries `user_id`; the SSE fan-out filters on it. An event without it reaches every connected client.
- A module receives only its caller's log, an ownership-checked second log, and a result cache scoped to `(log_id, module_id)`.
- The only read into another account is an explicit, read-only dashboard share. A published dataset is copied into the account of whoever uses it.
- A foreign user's resource is indistinguishable from a missing one (`404`).

## Authentication and roles

Login is mandatory and delegated to Keycloak. The web app keeps a JWT-only session (Auth.js v5) with token rotation; the API validates every Bearer token against the realm's JWKS endpoint and inserts a `users` row the first time it sees a subject. If the session cookie outgrows the browser's 4 KB limit, `SESSION_STORE_DIR` moves session state server-side.

The login page offers the university account, email and password and, when `KEYCLOAK_SOCIAL_IDPS` is set, Google, Microsoft and GitHub. Every sign-in identity is its own account. A provider whose email already belongs to an account stops with an explanation instead of attaching to it: a provider's email proves nothing about who owns the account behind it. One person connects several methods to one account under *Profile → Sign-in methods*; two accounts cannot be merged.

Signing out ends the Keycloak session, not just the web app's: `/logout` redeems the session's refresh token at Keycloak, which revokes every token of it and kills the single-sign-on cookie in the browser. Every sign-in also forces a credentials prompt (`prompt=login`, passed on to the university IdP), so a second person on the same browser is never signed in as the first. A university session that outlives the logout is outside MATE's reach; whether it re-prompts depends on the IdP honouring `prompt=login`.

| Role | Grants |
| --- | --- |
| default realm roles | Normal use. |
| `admin` | Admin pages and routes, cross-user job control, module policies, the metadata export, the admin MCP toolset. |

Roles arrive in the access token, so a change takes effect at the next refresh rather than the next logout.

## Credentials

| Credential | Lifetime | Scope |
| --- | --- | --- |
| Session JWT | 24 h, rotated | The web app. |
| Personal access token (`mate_pat_…`) | Until revoked | Explicit scopes, never `admin`, only its owner's data. |
| OAuth access token (MCP) | Keycloak lifetimes | Scopes plus, for the admin toolset, the `admin` realm role. |

Tokens are stored as hashes with a display prefix; the secret is shown once. Independently of the credential, each user must opt in to external data access before MCP tools return their data.

## The data wall

Raw event rows, distinct column values, OCEL object rows, and file downloads are structurally unavailable to MATE AI and to every MCP tool. It is enforced by construction — restricted event-log accessors on AI-invoked contexts — not by prompt instructions.

## Usage analytics

At first sign-in every user is told what is recorded and answers with *Allow usage tracking* or *No usage tracking*; `USER_TRACKING_ONBOARDING` (`on` or `off`) decides which one is preselected. Nothing is recorded before the answer, and *Settings → Privacy* changes it at any time. The server enforces the choice: it drops events of accounts that said no, whatever a browser sends.

Client events (page views, clicks, changed fields, shortcuts, pointer movement, web vitals, errors) and server events (authenticated requests by route template, job outcomes, MCP tool calls) say what kind of element or function was used and where. They never hold content: no typed text, chat messages, table cells, search words, or names of activities, cases, logs and files. The browser does not send it, and the server stores only properties on an allowlist, so an outdated browser cannot add any.

Events are deleted after 90 days (`USAGE_RETENTION_DAYS`), or earlier if the user chooses so. They stay in the instance's own database, in the OCEL-shaped schema the platform uses for process analysis. Exports are NDJSON, OCEL 2.0 JSON, or OCEL 2.0 SQLite; administrators can export the events of all users.

## Your data and your account

*Settings → Privacy* exports everything stored about an account as one zip (logs, results, settings, modules, usage events; without keys and passwords) and deletes the account. Deleting stops running jobs, revokes API tokens and shares, and removes the database rows and files, including those in an S3 bucket. Published datasets and approved modules stay available, because others build on them, but lose the link to the account. The sign-in account in Keycloak is only removed if the operator [connected the admin client](https://github.com/Process-Science-Community/MATE/blob/main/docs/DEPLOY.md).

The public pages `/legal/privacy` and `/legal/imprint` (German and English) describe this for each instance, with the operator from its settings.

## Stored keys

AI provider keys and module passwords are encrypted in the database with `SECRETS_ENCRYPTION_KEY`, which lives in the server's environment. The API never returns them, only whether one is set.

Routes deliberately avoid ad-blocker trigger words: `/usage`, `/sync`, `/insights` instead of `/analytics`, `/events`, `/track`.

## Resource limits on a shared host

| Setting | Bounds |
| --- | --- |
| `WORKER_CONCURRENCY` | Concurrent jobs (1–8). |
| `MODULE_PROCESS_POOL_SIZE` | Concurrent CPU-offload processes. |
| `MAX_OFFLOADS_PER_USER` | One account's share of that pool — set it below the pool size. |
| `DUCKDB_THREADS` / `DUCKDB_MEMORY_LIMIT` | One query's CPU and memory. |
| Container memory limits | The production overlay caps `api` at 8 GB, `web` at 768 MB, Keycloak at 1 GB, each database at 512 MB, the proxy at 128 MB. It also fixes the offload pool at 2, offloads per user at 1 and DuckDB at 2 threads and 2 GB. |

## Hardening checklist

- [ ] Rotate `AUTH_SECRET` and `KEYCLOAK_CLIENT_SECRET` before any non-local deployment.
- [ ] Replace the seeded realm user's password; grant `admin` deliberately, never by default.
- [ ] Keep `DEMO_MODE` off everywhere except a disposable workshop host.
- [ ] Keep `MCP_ENABLED=false` unless you need it; prefer PATs over broad OAuth grants.
- [ ] Set `MAX_OFFLOADS_PER_USER`, `DUCKDB_THREADS`, and container memory limits on a shared host.
- [ ] Turn on module upload only together with the sandbox, and run `make sandbox-check` first.
- [ ] Back up both `data/` and the metadata database, and verify a restore once.
