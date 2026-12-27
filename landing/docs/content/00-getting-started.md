<!-- Getting started — what MATE is, how to run it, and one pass through the product. -->

<!-- group: Getting started -->

# Introduction

MATE is an open-source platform for process mining. It turns methods from papers into tools that you apply to your own event log: process models, performance figures, conformance results, drift reports. Every analysis is a module. You can host MATE yourself or use the hosted instance of ERCIS, University of Münster, at [mate.uni-muenster.de](https://mate.uni-muenster.de).

## Audience

| Role | What MATE gives you |
| --- | --- |
| **Student or lecturer** | Published event logs and ready-made methods in the browser, one workspace per person. |
| **Researcher** | Methods from papers on your own log, with a record of how each result was produced. For your own method: scheduling, progress, caching, a settings UI, dashboard cards, and your citation next to the result. |
| **Analyst** | A guided path from an uploaded log to charts, models, and dashboards — no code. |
| **Operator** | One compose stack to deploy, back up, and monitor. |

## How a log becomes a result

:::stack title="One log, from upload to result" caption="An import normalises the file once. A module computes from that cached result the first time you open it, and the interface reads the cache — never the raw upload."
- `file` · XES, CSV, XML, or OCEL 2.0
- `import job` · parse, normalise, write Parquet
- `Parquet log` · the event table plus cached case aggregates
  - `module runs` · one per (log, module), started when a module is first opened
  - `filters & edits` · committing a filter re-runs the modules you have already opened
- `module results` · cached per (log, module)
  - panels, widgets, and outputs
  - `MATE AI` · aggregates only, behind the data wall
- `dashboards` · cards from any module, on one canvas
:::

Three properties shape everything else in this manual:

- **Data stays on the instance.** Logs, results, and metadata are stored on the server MATE runs on: yours if you host it, the operator's on the hosted instance. Data leaves it only through a service that someone configures on purpose, such as an AI provider, S3 storage, or an MCP client.
- **Modular.** The bundled analyses use the same SDK, loader, and gating rules as modules you install later. There are no privileged hooks.
- **Typed end to end.** Pydantic defines the API, one OpenAPI schema generates the web app's types, and module authors program against Protocols.

## What MATE is not

- **Not a store for confidential company data by default.** On the hosted instance, the people who run the server can access the stored logs. Upload confidential or personal data only after an agreement with the operator, or host MATE yourself.
- **Not a finished product with support.** It is research software under the MIT license, without a service level or a warranty.
- **Not a judge of methods.** A module review checks that the code is safe to run, not that its results are right.
- **Not a publisher.** Papers and datasets stay with their publishers; MATE links to them.
- **Not monitoring in real time.** MATE analyses logs that you import, once or from a watched folder.

## Reading paths

| Goal | Read |
| --- | --- |
| Run MATE | [Install and start](install-and-start.html) |
| See it work once | [Your first analysis](your-first-analysis.html) |
| Import and explore real logs | [Using MATE](importing-event-logs.html) |
| Build a module | [Your first module](your-first-module.html) |
| Call MATE from a script or an agent | [REST API](rest-api.html) · [MCP server](mcp-server.html) |
| Run a deployment | [Deployment](deployment.html) · [Troubleshooting](troubleshooting.html) |
| Work on the platform itself | [How MATE works](architecture.html) · [Contributing](contributing.html) |

## Glossary

Process mining has its own vocabulary; MATE adds a few terms.

| Term | Meaning |
| --- | --- |
| **Event log** | A table of events: what happened, when, and in which case. |
| **Case** | A process instance (an order, a claim) identified by a case id; its events form a trace. |
| **Activity** | The label of what happened — `Registered`, `Approved`. |
| **Variant** | The sequence of activities a case followed. Cases that took the same path share one. |
| **Directly-follows graph (DFG)** | Activities as nodes, observed successions as edges. |
| **Petri net · process tree · BPMN** | Model notations. Discovery produces them; conformance replays a log against one. |
| **Conformance** | Fitness (was every trace replayable), precision, and the deviations found. |
| **Concept drift** | A change in the process over time: a new branch, a vanishing activity, shifted timing. |
| **OCEL** | Object-centric event log: events relate to many objects of different types, so there is no single case notion. |
| **Module** | The unit of extension: a folder with a manifest, a handler class, and optionally a frontend. |
| **Manifest** | `manifest.yaml` — identity, log requirements, dependencies, capabilities, frontend, citations. |
| **Precompute** | The job a module runs for a log to fill its cache. It starts the first time the module is opened (or right after import, for the few *eager* modules), so every later open is instant. |
| **Capability** | A named request/response function one module publishes for another. |
| **Event bus** | In-process pub/sub; modules emit and subscribe to declared topics. |
| **Dataset** | An event log an administrator published in the dataset hub. Using it copies it into your workspace. |
| **Job** | A persisted, observable long operation: import, precompute, install, re-import. |
| **Output** | A typed data output a module declares under `outputs:` (`table`, `graph`, `kpi`, `tree`, `blob`); the platform renders it itself. |
| **Widget** | A dashboard card a module ships as a React component. |
| **Guidance** | Cached, module-scoped AI explanation, generated on demand. |
| **Data wall** | The rule that raw event rows never reach an AI model — MATE AI or MCP. |

# Install and start

From a clean host to a logged-in workspace. The whole stack is one compose file.

## Requirements

- Docker Desktop or Docker Engine with Compose v2.
- Free ports `3000` (web), `8000` (API), `8080` (Keycloak).
- ~3 GB for images, plus room for your data.

Python, Node, `uv`, and `pnpm` are only needed for host development ([Contributing](contributing.html)).

## Quick start

:::steps
1. Clone and enter the repository.

   ```bash title="Terminal"
   git clone https://github.com/Process-Science-Community/MATE.git mate
   cd mate
   ```

2. Create the environment file and make the bundled Keycloak reachable under the name it announces, `keycloak`.

   ```bash title="Terminal"
   cp .env.example .env
   echo "127.0.0.1 keycloak" | sudo tee -a /etc/hosts
   ```

   In `.env`, set `AUTH_SECRET` (`openssl rand -base64 32`). Before anyone else can reach the stack, also rotate `KEYCLOAK_CLIENT_SECRET`, in `.env` and in the realm.

3. Build and start everything.

   ```bash title="Terminal"
   make up
   ```

4. Open [http://localhost:3000](http://localhost:3000) and sign in as `admin@flows-funds.local` with `flowsfunds`. Keycloak forces a password change on first login.

5. Add users in the Keycloak console at [http://keycloak:8080/admin](http://keycloak:8080/admin) (`admin` / `admin`), realm `flows-funds`.
:::

> [!WARNING]
> The seeded account is not an administrator. The `admin` realm role gates the admin pages and the metadata export; assign it in the Keycloak console, then sign in again.

## First boot

| Stage | What happens | Time |
| --- | --- | --- |
| Images build | API, web, Keycloak | 3–8 min |
| Databases start | `app-db`, `keycloak-db` | seconds |
| Realm import | Keycloak imports the realm on an empty database | ~30 s |
| API boots | Migrations run, then the loader builds one virtual environment per bundled module | up to 10 min |
| Web boots | Next.js starts and bundles module frontends | ~1 min |

The API health check deliberately allows ten minutes for this. Later boots hash each module's dependency block, skip what is unchanged, and start in seconds.

## Running modes

| Command | What you get |
| --- | --- |
| `make up` | Base compose file: production-style images, detached. The default. |
| `make up DEV=1` | Base plus `compose.dev.yml`: hot reload inside Docker. |
| `make dev` | Host dev servers (API + web) with the fastest reload, against your `.env`. Needs `uv`, `pnpm`, Python 3.12. |
| `make lite [MODULES=a,b]` | Low-memory native stack for module work: no Docker, no `.env`, demo login, a sample log seeded, only the named modules loaded. Needs `uv`, `pnpm`, Python 3.12. See [Your first module](your-first-module.html). |
| Prod overlay | `docker-compose.prod.yml`: Caddy with TLS, one public origin, no public app ports. See [Deployment](deployment.html). |

## Daily operations

```bash title="Terminal"
make down                     # stop (keeps volumes and data)
make up                       # start again, reusing module environments
docker compose logs -f api    # follow the API log (also: web, keycloak)
```

`docker compose down -v` deletes the database volumes: all metadata and all Keycloak users. `make clean` does the same and also deletes event logs, results, datasets and the host-development SQLite database under `data/`. Neither can be undone. `make reset` deletes only the lite stack's `data/lite/`. `make help` lists every target.

> [!NOTE]
> For a workshop without Keycloak, `DEMO_MODE=true` together with `ENV=dev` signs everyone in as a fixed local user. Never enable it on a shared deployment — the MCP server refuses the demo token by design.

# Your first analysis

One log from import to dashboard: import it, monitor the jobs, open a module, and build a board.

## 1. Import a log

:::steps
1. Open **Processes** and click **Import event log**.
2. Drop a file: `.xes`, `.xes.gz`, `.csv`, `.xml`, `.json`, `.jsonocel`, `.xmlocel`, `.sqlite`, `.ocelsqlite`, `.gz`/`.bz2`/`.xz`/`.zip` variants, and `.tar` archives.
3. The upload stages, then the server probes a few hundred events and proposes column roles.
4. Confirm the mapping — the only step where a wrong answer costs a re-import.
5. Submit. The wizard switches to a live checklist: reading, processing, saving. The process is ready the moment it is saved.
:::

| Role | Required | Unlocks |
| --- | --- | --- |
| `case_id` | yes | Cases, variants, everything case-scoped. |
| `activity` | yes | Activities, DFGs, models, complexity. |
| `timestamp` | yes | Ordering, time bounds, trends. |
| `end_timestamp` | no | Durations, waiting times, most performance metrics. |
| `resource` | no | Actor analyses; `actor_performance` requires it. |

Each row shows how the proposal was made — `user` → *Your choice*, `exact` → *Matched*, `fuzzy` → *Guessed*, `fallback` → *Inferred from data* — and low-confidence guesses are flagged. When a provider is configured, the wizard re-proposes those rows automatically and marks them **AI**. XES and OCEL files carry their own schema and skip this step.

## 2. Watch the jobs

The checklist ends when the file is saved, and the process is **ready** from that moment — nothing waits on modules. They compute lazily: each runs the first time you open it. The few marked *eager* (Discovery) also warm up in the background right after the import, and show in the jobs drawer; a module that fails never affects the log.

| Status | Meaning |
| --- | --- |
| `importing` | The file is parsed and normalised. |
| `ready` | Saved and open. Each module computes the first time you open it. |
| `failed` | The import failed; the row shows why, with a retry. |

## 3. Open the process

Click the row. The process page opens on the module grid, grouped by category.

| Card state | Meaning |
| --- | --- |
| Available | Everything the module needs is present — shown without a badge. |
| Limited | An optional module dependency is missing; the module runs with less context. |
| Unavailable | The log model, a required column, a minimum count, or a hard dependency does not match; the tooltip names the reason. |
| Disabled | Turned off for your account. |
| Computing | Its job is running right now. The card stays openable and shows the progress. |
| Failed | Its last run failed. Open it to see why and retry. |

## 4. Read a module

Open **Discovery** for the process as a directly-follows graph (and Petri net, process tree, heuristics net, or BPMN), **Performance** for throughput and bottlenecks, **Complexity v2** for a metric suite. The first time you open a module for a log it computes: you see live progress with a **Cancel**, and the page appears when it finishes. Later opens are instant, and the result refreshes by itself after the log's data changes. Each page is the module's own panel inside the platform's frame: breadcrumb, version, **Configure** (a form generated from the module's schema, saved per user; analysis thresholds are saved per event log, under the log's *Settings → Module settings*), an info hint with the module's description and citations, and a **How to use** button that opens the module's guide beside the page: what the module needs, every setting, and how to read each view.

## 5. Compose a dashboard

:::steps
1. Open **Dashboards** and create a board, or start from a template.
2. In edit mode, drag cards from the palette: widgets modules ship, and module outputs the platform renders.
3. Select a card to set its options; the board's filter bar scopes every card at once.
4. Share the board read-only with a user or a team.
:::

## 6. Ask the assistant

The MATE AI panel attaches context from the current view — process, open module, page — and answers with links that navigate the app. If no provider is configured it says so and links to *Settings → AI*.

> [!NOTE]
> The assistant reads aggregates and cached module outputs only. Raw event rows never enter a prompt, which is what lets it sit next to confidential data.

## Recap

| Action | What the platform did |
| --- | --- |
| Dropped a file | Staged, probed, parsed, normalised, written as Parquet under `data/users/{uid}/event_logs/{log_id}/`. |
| Confirmed a mapping | Column roles stored on the log; a `log.imported` event dispatched. |
| Watched a checklist | The file was saved and the process became ready; only eager modules (Discovery) started in the background. |
| Opened a module | The first time, the platform ran its job (and any module it depends on) with live progress, then mounted its panel on the cached result. |
| Filtered the log | The filter was committed and the modules you had already opened re-ran, so results match what you see; the rest compute when opened. |
