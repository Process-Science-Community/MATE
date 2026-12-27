<!-- Module development — the author contract, from first module to distribution. -->

<!-- group: Module development -->

# Your first module

A module is a folder with a manifest, a handler class, and optionally a page. Scaffold one, run it on the lite stack, build its page in the Studio, test it, and ship it.

## Module folder

```tree title="modules/my_module/"
modules/my_module/
├── manifest.yaml           # required – identity, requirements, dependencies, frontend
├── module.py               # required – one Module subclass, instantiated once per process
├── HOW_TO_USE.md           # required – the user guide, shown behind the "How to use" button
├── CHANGELOG.md            # required – one entry per version
├── events.py               # optional – Pydantic payload shapes you emit
├── tests/                  # pytest
├── layout.json             # the module page as a card grid, built in the Studio
├── panel/index.tsx         # optional – a TSX module page, for custom interaction
├── widgets/*.tsx           # dashboard cards
├── .venv/ · .dist/ · node_modules/   # created by the platform, gitignored
└── README.md               # optional – developer notes (provenance, method, setup); not shown in the app
```

Commit the manifest, `module.py`, `HOW_TO_USE.md`, `CHANGELOG.md`, tests, `layout.json`, and frontend sources. Everything else is rebuilt.

## Create a module in six steps

Needs `uv`, `pnpm` (Node) and Python 3.12; see [Contributing](contributing.html#toolchains).

:::steps
1. **New** — scaffold the folder. `PANEL=1` also writes `panel/index.tsx`; the id must be snake_case and the folder must not exist.

   ```bash title="Terminal"
   make install                  # once: uv + pnpm dependencies
   make new ID=my_module         # = uv run mate-module new my_module [--panel]
   ```

   The scaffold passes validation as written: a `manifest.yaml` (`in_process`, one `summary` table output with a `top` param), a `module.py` (`GET /summary` plus a `POST /recount` job), a `HOW_TO_USE.md`, a `CHANGELOG.md`, a `layout.json` with one card of each common kind, and `tests/test_my_module.py`.

2. **Run** — start the lite stack with only your module loaded and leave it running, then open the sample log and the module.

   ```bash title="Terminal"
   make lite MODULES=my_module   # API + bundler + web on :8000 / :3000; Ctrl-C stops all three
   ```

   No Docker and no `.env`: you are signed in as an admin demo user, a sample log (120 cases) is imported on first start, and data lives under `data/lite/`. Hard dependencies are added to `MODULES` automatically; leave it out to load every module.

3. **Build the page** — open **Dev** in the sidebar (`/dev`), then **Open Studio**. **Save** writes `modules/my_module/layout.json` — see [The Studio](frontend-panels-widgets-and-outputs.html#the-studio). Edit `module.py`, `manifest.yaml` and `HOW_TO_USE.md` alongside. Saving `module.py` or `manifest.yaml` reloads the module; `HOW_TO_USE.md` is read fresh on every request.
4. **Test** — in a second terminal, `make test ID=my_module` runs `modules/my_module/tests` — see [Testing and publishing](testing-and-publishing.html).
5. **Validate** — `make validate` checks every module's manifest, version, widget files, guide and `layout.json`, and exits `1` on any problem.
6. **Ship** — open a pull request that commits the folder (it becomes a bundled module). To try a module without a pull request, upload it under **Modules → Install a module**, where the operator enabled it: it runs in a sandbox, for you alone until an administrator approves it. A new bundled module also needs its manual page: run `make docs` and commit `landing/docs/site/`. Run `make catalog` too, which updates `modules/CATALOG.md`.
:::

## The how-to-use guide

Every module ships `HOW_TO_USE.md` next to its manifest, in one fixed format. It is compulsory: an upload without a valid guide is rejected, and the test suite checks every bundled module. The platform shows that one file in two places: the **How to use** button on the module page, and the *Module guides* section of this manual.

```md title="modules/my_module/HOW_TO_USE.md"
# How to use My Module

One short paragraph: the question the module answers and what you get back.

## When to use it
## Before you start
## Settings
## Reading the results
## Tips and limits
## Method
```

`make new` writes a valid, filled-in `HOW_TO_USE.md`; edit it in place. Only a module not created with `make new` starts from the template. Then check it; the checker lists every problem with its line number and exits `1` if there is any.

```bash title="Terminal"
cp modules/HOW_TO_USE.template.md modules/my_module/HOW_TO_USE.md   # only without make new
uv run mate-module validate modules/my_module                        # or: make validate
```

A bundled module's guide is also its page in this manual: run `make docs` after changing it.

The title must read `# How to use <the manifest name>`, all six sections are required in this order, and *Settings* is a `Setting | Default | What it changes` table (or the sentence "This module has no settings."). The same file renders in the app and here, so the format is a small markdown subset: absolute links only, no images, no HTML, no nested lists. [`modules/README.md`](https://github.com/Process-Science-Community/MATE/blob/main/modules/README.md) has the full rules and what belongs in each section.

> [!NOTE]
> Modules that were uploaded before guides became compulsory keep loading; they log a warning and show no **How to use** button until they are uploaded again with a guide.

## A minimal module that computes a result

```python title="modules/my_module/module.py"
from mate.sdk import Module, ModuleContext, job, on_event, route


class MyModule(Module):
    id = "my_module"  # must equal manifest.id

    async def _compute(self, ctx: ModuleContext) -> dict:
        async with ctx.event_log as log:
            rows = await log.duckdb_fetch(
                "SELECT activity, count(*) AS events FROM events GROUP BY 1 ORDER BY 2 DESC LIMIT 10"
            )
        return {"top_activities": [{"activity": a, "events": n} for a, n in rows]}

    @route.get("/top-activities")
    async def top_activities(self, ctx: ModuleContext) -> dict:
        cached = await ctx.cache.get("top_activities")
        if cached is not None:
            return cached
        result = await self._compute(ctx)
        await ctx.cache.set("top_activities", result)
        return result

    @on_event("log.imported")
    @job(progress=True, title="My Module - precompute")
    async def precompute(self, ctx: ModuleContext, payload: dict) -> None:
        await ctx.progress.update(0.1, "Loading log")
        await ctx.cache.set("top_activities", await self._compute(ctx))
        await ctx.progress.update(1.0, "Done")
```

```yaml title="modules/my_module/manifest.yaml"
id: my_module
name: My Module
version: 0.1.0
category: attribute
description: Lists the most frequent activities in the log.
license: MIT

requirements:
  event_log:
    log_model: case_centric
    required_columns: [case_id, activity, timestamp]
    min_events: 1

provides: [my_module.top_activities]
consumes: [log.imported]

dependencies:
  python:
    requires-python: ">=3.12"
    inherit: [pandas]
```

| Piece | Effect |
| --- | --- |
| `id` in both files | The loader matches them; a mismatch fails the load with a clear error. |
| `@route.get` | Registered under `/api/v1/modules/my_module/top-activities`, with auth and OpenAPI types handled. |
| `@job` under `@on_event` | The precompute becomes a job the platform runs when a log first needs the module: it appears in the jobs UI and drives the page's progress state. |
| `ctx.cache` | Results stored per `(log_id, module_id)`, surviving restarts. |
| `requirements.event_log` | The card is only offered on case-centric logs with those columns. |

## Startup sequence

:::steps
1. **Discovery** — the folder is found by scanning `modules/*/manifest.yaml`, or from a `mate.modules` entry point.
2. **Validation** — the manifest is parsed and the dependency graph built; a cycle or a missing hard dependency logs a named error and drops that module plus its dependents, so one broken module never bricks the boot.
3. **Materialisation** — the dependency block is hashed; if it changed, `uv venv` + `uv pip install` runs in the folder and the frontend is bundled into `.dist/`.
4. **Import and instantiate** — `module.py` is imported under a private namespace with the module's own `site-packages`; your class is constructed exactly once per process.
5. **Binding** — routes mounted, event handlers subscribed, job handlers registered. Modules that bring [submodules](handlers-and-the-context.html#submodules) are asked for them now.
:::

## Development loop

| Task | How |
| --- | --- |
| Work on several modules | `make lite MODULES=a,b`; each reloads on its own. A folder created while the stack runs is picked up without a restart if its id is in `MODULES` (or `MODULES` is empty); otherwise restart with the id added. |
| Change a handler | Save; in `ENV=dev` the watchdog reloads that module in place. Earlier results go stale and recompute on the next open. |
| Change requirements or dependencies | Save; gating re-evaluates, and a changed dependency block reinstalls that module's `.venv`. |
| Change the page | A Studio **Save** rewrites `layout.json` without restarting anything. A panel or widget is rebuilt by the bundler; refocus the tab. |
| Change platform code | uvicorn restarts the API, which drops an attached debugger; attach again. |
| List modules | `make modules`: id, version, name, runtime, UI (panel, layout, widgets, outputs). |
| Start from scratch | `make reset` deletes `data/lite/` and nothing else. |
| Free a busy port | Lite never kills another process: `DEBUGPY_PORT=5679 make lite PORT=8001 WEB_PORT=3001`. |

## Debugging

| What | Where |
| --- | --- |
| Logs | The terminal running `make lite` (API, bundler, Next.js). `LOG_LEVEL=debug make lite` is more verbose. `ctx.logger` lines also reach the job log and the **Logs** tail on `/modules/<id>`. |
| Tracebacks | A load failure shows on `/dev`. A handler that raises in a worker logs `modules.worker.handler_error` with the full traceback, also sent to the job log and the module's live tail. |
| Breakpoints | VS Code **Python Debugger** extension, launch config **Attach: MATE API (lite)** on `127.0.0.1:5678`. The API listens once at startup and never waits, so the stack runs the same without a debugger. `DEBUGPY_PORT=0` turns it off. |
| `execution: worker` jobs | Lite sets `DEV_FORCE_THREAD=true`, so they run in the API process and breakpoints bind. `DEV_FORCE_THREAD=false make lite` tests the real worker path. |
| `isolation: subprocess` | `DEBUGPY_WORKERS=true make lite`; each worker logs `MATE_DEBUGPY module=<id> pid=<pid> port=<port>`. Attach with **Attach: module worker (pick port)**. `debugpy` must be in the module's own venv while you debug. |
| Tests | **Python: module tests** runs pytest on the folder of the open file under the debugger. |

A job paused on a breakpoint keeps its wall clock running (`JOB_EXECUTION_TIMEOUT_SECONDS`, default 1800, `0` disables). JVM debugging, the full environment `make lite` sets, and a troubleshooting table are in [`docs/DEV_LITE.md`](https://github.com/Process-Science-Community/MATE/blob/main/docs/DEV_LITE.md).

## Constraints

- Do not import `mate.api` — the SDK is the contract. A panel or widget may import only the paths in `apps/web/lib/runtime-externals.json`.
- Do not construct log paths yourself; the ones from `ctx` are ownership-checked.
- Do not keep state on `self`; the instance is shared and jobs run concurrently.
- Do not call `asyncio.run` inside a handler.

# The manifest

`manifest.yaml` is the registration, the contract, and the documentation of a module. The SDK validates it locally; the loader validates it again at startup.

```yaml title="manifest.yaml"
id: my_module                       # lowercase snake_case, globally unique
name: My Module
version: 0.1.0
category: advanced                  # foundation | attribute | external_input | advanced | comparison | other
description: One line, shown on the module card.
about: >-                           # 2-4 sentences for "About this module"
  What the module does and when it is worth opening.
license: MIT
keywords: [conformance check, playback]   # helps MATE AI route chat to this module
default_enabled: true
precompute: lazy                    # lazy | eager
isConfidentialSafe: true            # true only if the log never leaves the host

requirements:
  event_log:
    log_model: case_centric         # case_centric (default) | object_centric
    required_columns: [case_id, activity, timestamp]
    optional_columns: [resource, end_timestamp]
    min_events: 100
    min_cases: 5
  modules: [discovery]              # hard dependencies
  optional_modules:
    - id: performance
      reason: Cycle times come from performance when it is installed.

provides: [my_module.metrics]       # capabilities and topics you publish
consumes: [log.imported, discovery.completed]

dependencies:
  python:
    requires-python: ">=3.12"
    packages: ["scikit-learn>=1.5"] # private to this module
    inherit: [pm4py, pandas]        # reuse the platform's copies
    isolation: in_process           # in_process | subprocess
    execution: thread               # thread | worker

runtime:                            # JVM modules instead of dependencies.python
  kind: jvm
  jar: dist/my-module-all.jar
  requires-java: 17
  jvm-args: ["-Xmx1g"]

frontend:
  panel: ./panel/index.tsx
  panel_help: { what: …, read: …, computed: … }
  log_filter: true
  widgets: [...]                    # see the frontend chapter

outputs:                            # typed data the platform renders
  - id: ranking
    title: Activity ranking
    shape: table                    # table | graph | kpi | tree | blob
    route: /ranking

ai_models:                          # optional generated settings card
  llm: { title: LLM, description: Used to summarise results. }
model_store: { title: Model files, config_key: model }

source:                             # citations, max 20
  - title: A Great Paper
    fullCitation: >-
      J. Doe and J. Smith, "A great paper," in 2024 6th International Conference
      on Process Mining (ICPM), Aachen, Germany, 2024, pp. 1-8
    url: https://doi.org/10.1109/xxxx
artifacts:                          # other links, max 20
  - { name: Reference implementation, url: https://github.com/janedoe/great-miner }

config_schema:                      # renders the settings form
  properties:
    threshold: { type: number, title: Drift threshold, minimum: 0, maximum: 1, default: 0.25, ui: { scope: dataset } }
```

## Field reference

| Field | Notes |
| --- | --- |
| `id` | Lowercase snake_case, globally unique, must match the class attribute in `module.py`. |
| `sdk` | The `mate-sdk` versions the module was written for, for example `">=0.3,<1.0"`. Required for an upload. A module whose range does not match is not loaded, and *Admin → Modules* says why. |
| `category` | Where the card sits in the grid: `foundation`, `attribute`, `external_input`, `advanced`, `comparison`, `other`. |
| `about` | Longer plain-language text for the info box; falls back to `description`. |
| `requirements.event_log` | The availability gate: log model, columns, minimum events and cases. |
| `requirements.modules` / `optional_modules` | Hard and soft module dependencies. A cycle or a missing hard dependency drops the affected modules and logs an error; the rest boot. |
| `provides` / `consumes` | The contract you publish and rely on; a boot-time check logs an unmatched job-backed subscription (`modules.precompute_subscription_unprovided`). Availability does not depend on it; that comes from `requirements`. |
| `default_enabled` | Whether new accounts get the module enabled. |
| `precompute` | `lazy` (default) computes the first time a log opens the module; `eager` also runs it in the background right after every import. Reserve `eager` for a module whose output nearly everyone opens first — it costs CPU on every import, and an admin can override it per module. |
| `isConfidentialSafe` | Set `true` only when the log never leaves the host. |
| `source` / `artifacts` | Citations and links, at most 20 each. |
| `outputs` | Typed data outputs (`table`, `graph`, `kpi`, `tree`, `blob`), each an existing GET route the platform renders on module pages and dashboards; see [Outputs](frontend-panels-widgets-and-outputs.html#outputs). |
| `config_schema` | JSON-Schema-flavoured; the platform renders the form and validates saved values. `ui: { scope: dataset }` stores a key per event log; see [Configuration](handlers-and-the-context.html#configuration). |
| `ai_models` / `model_store` | Opt into generated AI-model selectors or a model-file upload card. |

## Validation rules

- A package cannot be in both `packages` and `inherit`.
- A top-level `datasets:` key is a hard error: it was renamed to `outputs:` (the entries keep the same shape).
- Declaring `author`, `author_url`, `authors`, `paper_url`, or `papers` is a hard error — credit belongs in `source[].fullCitation`, in IEEE style with the DOI omitted (the DOI goes in `url`).
- A foreign `runtime` must not declare `packages`, `inherit`, or `requires-python`, and may not force `isolation: in_process`; its `jar` must be folder-relative.
- `log_model` is the single switch between the two log worlds: `case_centric` reads `ctx.event_log`, `object_centric` reads `ctx.object_log`, and a module never appears on the wrong kind of log.

```bash title="Terminal"
# validate before the platform does: manifest, HOW_TO_USE.md and layout.json
make validate                                       # every module; exit 1 on any problem
uv run mate-module validate modules/my_module       # one module
```

# Handlers and the context

`module.py` holds one `Module` subclass with three kinds of handler, all receiving an injected `ModuleContext`.

## Handler kinds

| Decorator | Registers | Notes |
| --- | --- | --- |
| `@route.get("/path")` | An HTTP route under `/api/v1/modules/{id}/*` | `route.get/post/put/patch/delete`; FastAPI semantics for path parameters and Pydantic bodies; `name=` sets the OpenAPI operation id, `response_model=` the shape. |
| `@on_event("topic")` | A bus subscription | Dotted topics; wildcards such as `log.*` match. Declare it in `consumes:`. |
| `@job(...)` | Makes the handler a persisted job | Stack it under a route or event handler. A route answers with `{"job_id": …}` immediately; the handler's return value is discarded, so store the result in `ctx.cache`. |

| `@job` parameter | Default | Effect |
| --- | --- | --- |
| `progress` | `False` | Enables `ctx.progress.update(...)` streaming. |
| `title` / `subtitle` | derived | Toast and drawer text; a `(ctx, payload) -> str` callable works in-process. |
| `priority` | `0` | Higher runs sooner among the same user's queued jobs; it never overtakes another user's. |
| `cancellable` | `True` | Shows the cancel affordance. |
| `result_url` | `None` | URL template for the toast's *Open* action. |

Handlers may be `async def` or plain `def`; sync handlers run through `asyncio.to_thread`, so they cannot block the event loop.

## Module context

Every member is a Protocol — depend on the contract, not an implementation.

| Member | Purpose |
| --- | --- |
| `ctx.log_id` · `ctx.module_id` · `ctx.user_id` | Scope of this invocation; `log_id` is empty for global routes. |
| `ctx.event_log` · `ctx.object_log` | Lazy views of the log; the object-centric one is bound only for `object_centric` modules. |
| `ctx.open_event_log(log_id, filters)` | A second, ownership-checked log — for comparisons. |
| `ctx.cache` | Per-`(log_id, module_id)` results: `get`, `set`, `exists`, `delete`. |
| `ctx.config` | The user's configuration, validated against your schema; read it defensively (`ctx.config.get(key, default)`). |
| `ctx.progress` | `update(fraction, message)`, `update(current=…, total=…, stage=…)`, or a running counter. |
| `ctx.bus` · `ctx.registry` | Emit topics; ask whether another module is installed. |
| `ctx.logger` | Structured logging bound with module and log ids. `print()` only reaches the API's stdout or the worker's captured output. |
| `ctx.workdir` | Scratch space, removed after the invocation. |
| `ctx.run_in_process(fn, …)` | Offload CPU-bound work to the platform's process pool. |
| `ctx.is_cancelled()` · `await ctx.check_cancelled()` | Cooperative cancellation. |
| `ctx.is_admin` | Whether the calling user is an administrator. |
| `await ctx.refresh_submodules()` | Load and unload [submodules](#submodules) after your list changed. |

```python title="Cancellation and progress in a long loop"
for i, chunk in enumerate(chunks):
    await ctx.check_cancelled()          # raises mate.sdk.Cancelled
    process(chunk)
    await ctx.progress.update(current=i + 1, total=len(chunks), stage="slices")
```

`Cancelled` derives from `BaseException` on purpose, so a broad `except Exception` cannot swallow a cancellation request. Progress is optional but a job that runs for minutes should emit something — the UI flags a silent job as stalled after three minutes.

## Configuration

`config_schema` is JSON-Schema-flavoured with a `ui` hint the form renderer understands: `enum` becomes a select, bounded numbers a slider, booleans a switch, arrays repeating inputs, and `ui: { widget: textarea }` a text area. Values are per user and per module, so a fresh account has none — always pass defaults to `ctx.config.get`. Mark analysis parameters (thresholds and the like) `ui: { scope: dataset }` to store them per event log instead: a log without its own value uses the owner's per-user value, then the schema default, and `ctx.config` merges both into one dict. Changing a dataset value empties the module's result cache for that log (opt out per key with `ui: { invalidates: false }` when the value is already in your cache keys). Per-user configuration changes do not invalidate caches automatically: delete the keys whose values they affect.

```python title="Invalidating on a configuration change"
@route.put("/config-hook")
async def on_config_changed(self, ctx: ModuleContext) -> dict:
    await ctx.cache.delete("ranking")
    return {"invalidated": ["ranking"]}
```

The platform does not call this route by itself; your panel does after saving. It is simpler to put the value into the cache key.

## Submodules

A module that hosts other people's extensions can turn each one into a module with its own tile, page, settings and guide. Override `submodules()`:

```python title="One module per installed plugin"
class PluginHost(Module):
    id = "plugin_host"

    async def submodules(self) -> list[SubModule]:   # from mate.sdk import SubModule
        return [
            SubModule(
                id=f"plugin_host_{p.slug}",          # must start with "<your id>_"
                name=p.label, version=p.version, description=p.summary,
                guide=p.guide_markdown,              # HOW_TO_USE.md format, optional
                module=PluginPage(p.slug),           # a Module instance with its own handlers
            )
            for p in installed_plugins()
        ]
```

- The loader reads the list after your module loads and again on `await ctx.refresh_submodules()`: new entries load, missing ones unload, changed ones reload.
- Requirements, settings schema, panel and permissions come from your manifest. `provides`, `outputs` and widgets stay with your module only.
- `ctx.module_id` and `ctx.config` are the submodule's own; `ctx.cache` is shared with your module.
- Only for reviewed `in_process` modules. `modules/ocelescope_bridge` is the reference.

# Logs, jobs and results

Reading the log, declaring long-running work, and storing results.

## Reading the log

| View | Returns | Cost | Use it for |
| --- | --- | --- | --- |
| `await log.duckdb_fetch(sql, params)` | `list[tuple]` | lowest | Aggregations, joins, window functions — the default. |
| `await log.pandas(columns=[...])` · `.polars()` | DataFrame | medium | Library algorithms that expect one. Name the columns you use: a million events with every column take gigabytes. |
| `await log.pm4py()` | pm4py event log | highest | Only when an algorithm insists on it. |

```python title="Read through the context manager"
async with ctx.event_log as log:
    rows = await log.duckdb_fetch(
        "SELECT activity, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC LIMIT 20"
    )
    df = await log.pandas()
    path = log.events_path       # the Parquet file itself
    filters = log.active_filter  # what the user committed
```

| Relation | Contents |
| --- | --- |
| `events` | The event table **with the committed filter applied** — what the user sees. |
| `events_src` | The unfiltered table, for comparisons against the whole log. |
| `cases` | Per-case aggregates: event count, start, end, duration. |

Columns are the mapped roles plus every other column of the source file, with types coerced at import. `log.column_specs()` and `log.data_quality()` let a module adapt to what is actually there instead of assuming.

> [!TIP]
> Iterating a DataFrame row by row is the most common performance mistake in module code. Aggregate in DuckDB; if you need per-row work, push a module-level function through `ctx.run_in_process(...)`.

For object-centric logs, `ctx.object_log` exposes `events_pandas()`, `objects_pandas()`, `relations_pandas()`, `o2o_pandas()`, and `ocel()`, backed by the relations `ocel_events`, `ocel_objects`, `ocel_relations`, `ocel_o2o`.

## Precompute, jobs and progress

```python title="The canonical precompute handler"
@on_event("log.imported")
@job(progress=True, title="My Module - precompute")
async def precompute(self, ctx: ModuleContext, payload: dict) -> None:
    await ctx.progress.update(0.05, "Loading log")
    async with ctx.event_log as log:
        df = await log.pandas()
    await ctx.progress.update(0.35, "Computing")
    result = await ctx.run_in_process(heavy, df)   # a module-level function, not a method
    await ctx.progress.update(0.9, "Caching")
    await ctx.cache.set("result", result)
    await ctx.progress.update(1.0, "Done")
```

- Precompute is **lazy**. The platform runs the job the first time a log needs the module (the page, a dashboard card, an MCP read) and mounts your panel only once it has finished, so the panel can assume its cache is filled. `precompute: eager` in the manifest also runs it after every import.
- Only job-backed handlers are tracked. A handler without `@job` is fire-and-forget: no run state, never shown, never run on demand.
- The handler also runs after the log's data changes and again after an interrupted run is restarted, and its payload has no `import_job_id` when run on demand: make it idempotent and rebuild from `ctx.event_log` alone. Other jobs run in parallel up to the worker limit, so keep memory bounded.
- To run after another module, subscribe to `<module_id>.completed` — see [Module communication](module-communication.html).

## Results

| Output | Where |
| --- | --- |
| Structured result (KPIs, rankings, summaries) | `ctx.cache` as JSON — readable by routes, outputs, and MCP tools. |
| Tabular result | `ctx.cache` as a DataFrame (stored as Parquet). |
| Large binary or model artifact | `ctx.cache` as bytes; `ctx.workdir` only for scratch. |
| Transient per-request computation | Nothing — compute and return. |

```python title="A cache key that encodes what changes the answer"
key = f"ranking:top_n={top_n}:threshold={threshold:.3f}"
if await ctx.cache.exists(key):
    return await ctx.cache.get(key)
```

Invalidate on the events that change the answer: a configuration write, a re-import, a completed upstream module.

# Module communication

Modules never import each other. They communicate through the event bus and order themselves through one reserved topic. A second mechanism, the capability registry, is specified but has no callable capabilities yet.

## Declaring the interface

```yaml title="manifest.yaml"
provides: [my_module.metrics, my_module.analysis.completed]
consumes: [log.imported, discovery.completed]
requirements:
  optional_modules:
    - id: performance
      reason: Uses cycle times when performance is installed.
```

Availability comes from `requirements`. The run order comes from `requirements.modules` and the `<module_id>.completed` topics you subscribe to. `provides` and `consumes` document the interface; the platform does not enforce them and only warns at startup about a job-backed subscription no loaded module provides.

## Event bus — fire-and-forget

```python title="Emitting and reacting"
await ctx.bus.emit(
    "my_module.analysis.completed",
    {"log_id": ctx.log_id, "summary": summary},
)


@on_event("my_module.analysis.completed")
async def react(self, ctx: ModuleContext, payload: dict) -> None:
    ctx.logger.info("upstream_finished", summary=payload["summary"])
```

The platform sets `user_id` on every event you emit, and `log_id` when it is missing. Keep payloads small and JSON-serialisable; never rely on ordering between topics.

## Capability registry — request/response

> [!NOTE]
> Not usable yet. The platform binds no capabilities, so `ctx.registry.call(...)` raises `LookupError` and `has("<capability>")` is `False`. `has("<module_id>")` works.

```python title="Checking for an optional module"
if not ctx.registry.has("performance"):
    ctx.logger.warning("performance_missing", fallback="computing locally")
```

Declare the module under `requirements.optional_modules`, so the card reads *Limited* when it is missing.

## Ordering

```python title="Running after another module"
@on_event("discovery.completed")
@job(progress=True, title="My overlay")
async def overlay(self, ctx: ModuleContext, payload: dict) -> None:
    # discovery's precompute succeeded, so its cache entries are present
    ...
```

- The platform emits `<module_id>.completed` when a module's precompute job **succeeds**; a failure or cancellation emits nothing.
- Opening a dependent first runs its producers, then its own job. If a producer fails or is cancelled the dependent shows that error with a Retry instead of waiting forever. A module that only *requires* one (`requirements.modules`) is gated on it the same way.
- Steps in an import's plan are ordered topologically, then alphabetically by module id within a layer — deterministic enough to describe in progress copy.

| Need | Mechanism |
| --- | --- |
| "Something happened, react if you care" | Bus topic. |
| "I need a value from another module" | Compute it from the log, or fetch that module's route from your panel. |
| "Run after module X" | `@on_event("X.completed")` + `@job`. |
| "Reuse another module's widget" | `useWidget(moduleId, widgetId)` in the frontend. |

# Frontend: panels, widgets and outputs

A module page is either a `layout.json` card grid built in the Studio, or a TSX panel. TSX (panels and widgets) is TypeScript regardless of the backend language; the platform bundles it with esbuild into `.dist/` at startup, the Next.js build never sees your sources, and it should import only what `apps/web/lib/runtime-externals.json` lists, plus npm packages it bundles (see [Declaring dependencies](dependencies-isolation-and-runtimes.html#declaring-dependencies)).

## Choosing a page

| Use | When | What renders |
| --- | --- | --- |
| `layout.json` | Text, parameters, run buttons, charts, tables and tabs are enough. The default; no TSX. | The module page renders the grid, with the log filter bar. |
| `panel/index.tsx` | The page needs custom interaction. `make new ID=x PANEL=1` scaffolds one. | With a layout too, the layout's tabs come first and the panel is the last tab, **Panel**. |
| `widgets/*.tsx` | One card the catalog cannot draw, reusable on the module page and on dashboards. | A `widget` card in the layout, or a dashboard card. |

## The Studio

`/dev/studio/<id>` (from **Dev** → **Open Studio**, only with `ENV=dev` and `DEMO_MODE=true`; `make lite` sets both) edits `layout.json` inside the real module page: a 12-column grid of cards, the same grid dashboards use. **Edit** shows the palette and inspector as overlays; **Preview** renders the unsaved draft exactly as the module page will. **Save** writes `modules/<id>/layout.json`, **Reload** reloads the module like a hot reload, and clicking an **action** card runs the real route on the selected log.

| Kind | Shows | Needs |
| --- | --- | --- |
| `text` | Markdown, frameless on the page. | `config.markdown` |
| `controls` | A form over the page params (`source: params`, from outputs' `params_schema`) or the module config (`source: config`, with **Save**). | `module_id`; optional `config.keys` (omitted or `[]` = all) |
| `action` | A button that POSTs a module route. A `@job` route shows progress, then refetches the page's cards. | `module_id`, `config.route` |
| `viz` | A platform visualization of one of the module's outputs; chart and field mapping are set in the inspector. | `viz_id`, `output_ref` |
| `widget` | One of the module's `frontend.widgets`. | `widget_id` (plus `module_id`) |

`text`, `controls` and `action` exist only in `layout.json`; dashboards never offer them. Param values live on the page, shared by all tabs, and each viz card sends only the params its own output declares. **Tabs** adds, renames and deletes tabs (`"tabs": [{"id": "overview", "title": "Overview"}]`); a card without `tab` belongs to the first.

The palette's **Visualizations** section is the catalog, in six groups: Charts, Process models & graphs, Matrices, KPIs, Tables & lists, Text & status. Each row shows `→ <output>` when the module has an output of a shape it accepts, else `needs data`. Adding a row binds the first compatible output; pick another under **Data** in the inspector. Without one, the card is a **Needs data** placeholder that shows the manifest `outputs:` item and the `@route.get` to paste. The Studio saves a placeholder, but `make validate` fails until it is bound.

When nothing in the catalog fits, scaffold a TSX widget: it writes `widgets/MyWidget.tsx` (a bar chart over the first output's route) and adds the `frontend.widgets` entry to the manifest. It appears in the palette's module group within seconds.

```bash title="Terminal"
make widget ID=my_module NAME=my-widget   # = uv run mate-module widget my_module my-widget [--title T] [--output O]
```

Every `layout.json` rule — tabs, params, actions, validation, and the route shapes each output accepts — is in [`docs/DEV_LITE.md`](https://github.com/Process-Science-Community/MATE/blob/main/docs/DEV_LITE.md).

## Panels

```tsx title="modules/my_module/panel/index.tsx"
import { CardShell, KpiGrid, KpiTile } from "@/components/dashboards/kit";

export default function Panel({ logId, moduleId }: { logId: string; moduleId: string }) {
  const { data, isLoading, isError } = useModuleData(moduleId, logId);
  return (
    <CardShell loading={isLoading} error={isError} empty={!data}>
      <KpiGrid>
        {data?.kpis.map((kpi) => (
          <KpiTile key={kpi.id} label={kpi.title} value={kpi.value} />
        ))}
      </KpiGrid>
    </CardShell>
  );
}
```

| Import | From | Use it for |
| --- | --- | --- |
| `CardShell`, `CardSection`, `CardEmpty`, `CardError`, `InfoHint` | `@/components/dashboards/kit` | The frame: loading, empty, and error states, plus scrolling. Never add your own scroll container inside it. |
| `KpiTile`, `KpiGrid` | `@/components/dashboards/kit` | Headline figures with consistent typography. |
| `seriesColor(i)`, `sequentialScale(t)`, `divergingScale`, `statusColor(role)`, `CHART_CHROME` | `@/components/dashboards/kit` | Colour by job, not by look. |
| `variantHref(logId, id)`, `activityHref(logId, name)`, `useDrillParams()`, `DRILL_PARAMS` | `@/lib/dashboards/drill` | Links into the process page, encoded once. |
| `api`, `ApiError` | `@/lib/api` | Fetching with the session attached. |
| `subscribeBus`, `subscribeJob` | `@/lib/ws` | Live updates. |
| `useWidget(moduleId, widgetId)` | `@/lib/module-widgets` | Embed another module's widget, lazily. |

`packages/module-sdk-ts` re-exports these, but it is not installed as a package: importing `@mate/module-sdk-ts` fails the bundle.

```tsx title="Links and live updates"
<Link href={variantHref(logId, variant.id)}>{variant.label}</Link>

const kpis = await api(`/api/v1/modules/${moduleId}/kpis?log_id=${logId}`);
const sub = subscribeBus(["my_module.analysis.completed"], () => refetch());   // sub.close() on unmount
```

## Widgets

```yaml title="A widget declaration"
frontend:
  widgets:
    - id: bottlenecks
      entry: ./widgets/Bottlenecks.tsx
      title: Bottlenecks
      description: Slowest activities by median duration.   # palette blurb
      icon: Timer
      default_w: 4        # grid units on the 12-column board
      default_h: 9
      min_w: 3
      min_h: 6
      min_px_w: 320       # pixel floors – the real minimums
      min_px_h: 240
      resizable: true     # false locks the card to default_w/default_h
      log_models: [case_centric]
      help: { what: …, read: …, computed: … }
      config_schema: { properties: { top_n: { type: integer, default: 8 } } }
      kpis: [{ id: median, title: Median duration }]
      views: [{ id: bars, title: Bar chart, exposes: [top_n] }]
      drill: { module_id: performance, params: { view: bottlenecks } }
```

Sizing is the field to get right. Grid units keep the layout tidy but are relative to the board's width; the pixel floors are what actually keep a card readable. Measure them in the browser at exactly that size.

```tsx title="A card body"
export default function Bottlenecks({ logId, config, onDrill }: WidgetProps) {
  const { data, isLoading, isError } = useBottlenecks(logId, { topN: config?.top_n ?? 8 });

  return (
    <CardShell loading={isLoading} error={isError} empty={!data?.items.length}>
      <BarChart
        data={data?.items ?? []}
        fill={seriesColor(0)}
        onClick={(bar) => onDrill?.({ params: { activity: bar.activity } })}
      />
    </CardShell>
  );
}
```

`onDrill` is `undefined` when a panel embeds the widget, so always call it optionally. Colour rules: one series means one colour; never shade a bar by its own length; fold a long tail into "Other"; use solid hairline gridlines; never build a dual-axis chart.

## Canvases

Graphs, maps, and diagrams render through `CanvasShell`, which provides the dotted grid, the minimap, the initial fit, the drag guard, and pseudo-fullscreen. Every control belongs in its settings popover (built from the `CanvasSetting*` primitives), expensive settings commit on release (`onCommit`), and a busy canvas keeps its last result instead of unmounting to show a spinner.

## Outputs

When the result is data rather than pixels, declare an output and skip React entirely:

```yaml title="An output declaration"
outputs:
  - id: ranking
    title: Activity ranking
    shape: table            # table | graph | kpi | tree | blob
    route: /ranking         # one of your @route paths
    params_schema: { properties: { top_n: { type: integer, default: 10 } } }
```

```python title="Serving it"
@route.get("/ranking")
async def ranking(self, ctx: ModuleContext, top_n: int = 10) -> dict:
    payload = {
        "shape": "table",
        "columns": [
            {"key": "activity", "title": "Activity", "type": "string"},
            {"key": "events", "title": "Events", "type": "number"},
        ],
        "rows": [...],
    }
    await ctx.cache.set(f"ranking:{top_n}", payload)
    return payload
```

| Use an output when | Use a widget when |
| --- | --- |
| The result is tabular, a graph, or figures | The visual is the point |
| You want the platform's table, pagination, and export | You need bespoke layout or interaction |
| The same data should be readable by MCP tools | You are embedding another module's widget |

# Dependencies, isolation and runtimes

Where a module's code runs, and which libraries it can import.

## Declaring dependencies

```yaml title="dependencies block"
dependencies:
  python:
    requires-python: ">=3.12"
    packages: ["scikit-learn>=1.5"]   # private to your module, installed into .venv
    inherit: [pm4py, pandas, numpy]   # reuse the platform's installed copies
    isolation: in_process             # in_process (default) | subprocess
    execution: thread                 # thread (default) | worker
```

| Field | Meaning |
| --- | --- |
| `packages` | Installed into `modules/<folder>/.venv`; other modules cannot see them. |
| `inherit` | Names the platform already ships — avoids reinstalling hundreds of megabytes per module. A package may not appear in both lists. |
| `requires-python` | A validation gate for `in_process`, an interpreter selector for `subprocess`. |
| `npm` (next to `python`) | Accepted, but nothing installs it yet. Besides the runtime externals a panel can bundle `bpmn-js`, `bpmn-auto-layout` and `diagram-js-minimap`; other packages of `apps/web` resolve in dev but not in the production image. |
| `execution` | In-process only: `thread` (fast, cooperative cancel) or `worker` (killable child process). |

Each environment is hashed: unchanged dependencies are skipped on boot, and for `in_process` modules the platform's `major.minor` Python version is part of the hash, so an interpreter upgrade rebuilds automatically. A private import namespace puts your `.venv/site-packages` first, so your versions win and other modules' packages stay invisible. Names you do not install yourself resolve against the platform's packages; list the ones you use under `inherit`.

> [!NOTE]
> In-process modules are ABI-locked to the platform's interpreter (currently 3.12). Never pin an upper bound to dodge an ABI mismatch — use `subprocess` when you genuinely need another interpreter.

## Choosing an isolation mode

| Situation | Mode |
| --- | --- |
| Pure Python, finishes quickly | `in_process` + `thread` (default). |
| Long native call that ignores cancellation | `in_process` + `execution: worker`. |
| Another Python version, or a native-library conflict | `isolation: subprocess`. |
| A Java library | `runtime: { kind: jvm }`. |
| A method that needs its own server | A sidecar service. |

**Subprocess** modules run in a long-lived worker on their own interpreter, with every `ctx` call proxied over a Unix-socket JSON-RPC connection and DataFrames handed over as Parquet. Each context touch costs roughly 1–50 ms, so batch: one aggregated `duckdb_fetch` beats a thousand calls. Cancellation is a three-second soft window followed by `SIGKILL` of the process group; a crashed worker respawns with exponential backoff, and a crash loop becomes a terminal error rather than a hot loop.

**JVM** modules ship as one self-contained fat jar with a `Main-Class` and speak the same protocol, so routes, jobs and event handlers work the same. Both subprocess and JVM modules lack `ctx.user_id`, `ctx.open_event_log` and `ctx.object_log`; the JVM SDK also takes no typed route parameters:

```java title="A JVM module entry point"
public static void main(String[] argv) {
    MateModule.builder("my_jvm_module")
        .onEventJob("precompute", "log.imported",
            JobSpec.of().progress(true).cancellable(true).title("My JVM analysis"),
            MyImpl::precompute)
        .route("get_ranking", RouteSpec.get("/ranking"), MyImpl::getRanking)
        .build()
        .run(argv);   // connects, handshakes, serves - never returns
}
```

The context offers `eventLog()` (with `duckdbFetch` running host-side and `materialize()` returning a Parquet path), `cache()`, `bus()`, `registry()`, `progress()`, `logger()`, `config()`, `workdir()`, and `checkCancelled()`. Build with `make jvm`; `modules/performance_java` is the reference. There is no server-side Maven or Gradle resolution — the jar must bundle everything but the JRE.

**Sidecar services** (a graph database, a search engine, a solver) follow a fixed contract: declared under an optional compose profile the operator starts, bound to loopback, addressed through a config → environment → default chain, probed with a health check that produces an actionable error, wiped before and after each run, and never treated as a store — results go to `ctx.cache`. Full rules: [`modules/SIDECAR_SERVICES.md`](https://github.com/Process-Science-Community/MATE/blob/main/modules/SIDECAR_SERVICES.md).

# Testing and publishing

Module tests are ordinary pytest in `modules/<id>/tests/`; `make new` writes a first one. `mate.sdk.testing` builds a fake `ModuleContext` over a small sample log, so a handler runs without the platform.

## Unit tests

```python title="modules/my_module/tests/test_my_module.py"
import asyncio
from pathlib import Path

from mate.sdk.testing import build_test_context, load_module, sample_log

MODULE = load_module(Path(__file__).parents[1])  # imports module.py like the loader does


def test_summary_counts_every_event() -> None:
    async def check() -> None:
        log = sample_log(rows=200)
        ctx = await build_test_context(log_id=log.id, module_id="my_module")
        out = await MODULE.summary(ctx)
        assert sum(row["events"] for row in out["rows"]) == 200

    asyncio.run(check())
```

| Helper | Gives you |
| --- | --- |
| `sample_log(rows=None)` | The bundled case-centric log (10 cases), tiled to exactly `rows` events; `.id` and `.frame` (pandas). |
| `build_test_context(log=None, *, log_id=, module_id=, user_id=, config=, workdir=)` | `ctx.event_log` over that log; an in-memory `ctx.cache`; `ctx.progress` and `ctx.bus` that record their calls; a registry that knows no other module. Object-centric logs are not faked. |
| `load_module(folder)` | An instance of `module.py`, checked against the manifest id. |

Name tests as expectations.

| Layer | Test with |
| --- | --- |
| Pure computation | Plain functions — fast, and where the subtle bugs live. |
| Handler wiring | Fakes for the two or three context members it uses. |
| Output payloads | Shape assertions against the declared `shape`. |
| Frontend | A manual pass: loading, empty, and error states; live updates; dark mode and compact density; the card at exactly `min_px_w` × `min_px_h`. |

| Make target | `mate-module` equivalent | Does |
| --- | --- | --- |
| — | `uv run mate-module run modules/my_module /summary top=5 --log my.csv` | Calls one route without a server and prints its JSON. Without `--log` it uses a small sample; without a route it lists them. No sandbox, no filters, no other modules. |
| `make test ID=my_module` | `uv run mate-module test my_module` | Runs `modules/my_module/tests`; the CLI passes extra arguments to pytest. |
| `make validate` | `uv run mate-module validate [folders]` | Checks manifest, version, widget files, `HOW_TO_USE.md` and `layout.json`; exit `1` on any problem. |
| — | `uv run mate-module scan [folders]` | Static security scan; exit `1` on a blocking finding. CI runs it too. |
| `make catalog` | `uv run mate-module list --markdown` | Rewrites `modules/CATALOG.md`. |
| `make modules` | `uv run mate-module list` | Lists every module: id, version, name, runtime, UI. |
| `make new ID=x [PANEL=1]` | `uv run mate-module new x [--panel]` | Scaffolds `modules/x/`. |
| `make widget ID=x NAME=y` | `uv run mate-module widget x y` | Adds a TSX widget and its manifest entry. |
| `make test` | — | The platform suite, incl. module fixtures. |

```yaml title="CI for a module"
- uses: astral-sh/setup-uv@v5
- run: uv sync --extra dev
- run: uv run mate-module validate modules/my_module
- run: uv run mate-module test my_module
```

Validating the manifest and the guide first is deliberate: they are the cheapest checks and the most common failures.

## Distribution channels

| Channel | Input | Best for |
| --- | --- | --- |
| Pull request | The folder under `modules/` | The default channel for shared instances: reviewed, versioned, shipped with the next deploy. |
| Upload | A `.zip`, `.tar`, `.tar.gz`, or `.tgz` of the folder | Trying something out and sharing a prototype. Scanned, then run in a sandbox without network, private until an administrator approves it, then available to every account. Python, case-centric logs and `layout.json` pages only. Off unless the operator set up the sandbox. |
| Installed package | A package exposing the `mate.modules` entry point | Modules shipped through your own infrastructure — discovery picks it up at boot; the UI has no registry browser. |

What a reviewer checks, the scan findings and the way from proposal to release are in [`docs/MODULE_REVIEW.md`](https://github.com/Process-Science-Community/MATE/blob/main/docs/MODULE_REVIEW.md). For an upload, *Ask for review* on the module's page asks an administrator, who reads the code and the scan report under **Admin → Modules**. After approval everyone can add the module under **Add modules**. A new version of an approved module waits for its own approval, and the approved one keeps running until then.

Install runs as a job and rolls back cleanly on failure. Git-URL and registry channels are specified in `docs/INSTRUCTIONS.md` but not implemented yet. Package an archive with the manifest, `module.py`, `HOW_TO_USE.md`, `CHANGELOG.md`, tests and `layout.json` — exclude `.venv/`, `.dist/`, `node_modules/`, and large model files (those belong in `model_store`). An archive without a valid `HOW_TO_USE.md` is rejected before anything is written; the install job's error lists what is wrong.

## Versioning

`version:` is `MAJOR.MINOR.PATCH`, and every version needs an entry in `CHANGELOG.md`; CI checks both. Removing or changing an output, widget, setting, route or topic is a major change, adding one is minor, everything else a patch. Before 1.0.0 a breaking change raises the minor number. If old and new results should not be compared, raise the major number even when the interface stays the same.

Precomputed results are stored with the version that produced them. After an update they are marked outdated and computed again when someone opens the module. A module that computes inline on a cache miss has no such run: ask `ctx.cache.is_current(key)`, which is false for a result of another module version. Renaming a `config_schema` property orphans stored values, so add the new name and read both for one release.

## Author checklist

- [ ] `make validate` passes (manifest, guide, `layout.json` with no unbound placeholder), and `id` matches `module.py`.
- [ ] `log_model` matches the log the module can actually handle.
- [ ] Every emitted topic is in `provides:`; every subscription is in `consumes:`.
- [ ] Precompute ordering uses `<module_id>.completed` (or `requirements.modules`), not hope; the handler is idempotent and rebuilds from `ctx.event_log`.
- [ ] Long jobs use `@job(progress=True)` and check cancellation at loop boundaries.
- [ ] Results live in `ctx.cache` under keys that encode the parameters that change them.
- [ ] No imports of `mate.api`; panels and widgets import only what `apps/web/lib/runtime-externals.json` lists.
- [ ] Widgets use the shared kit and declare `min_px_w`/`min_px_h` measured in a browser.
- [ ] `.venv/`, `.dist/`, `node_modules/` are gitignored.
- [ ] `version` is raised, `CHANGELOG.md` has an entry for it, and `make catalog` was run.
- [ ] `make test ID=my_module` passes.
- [ ] Every label, default and limit in `HOW_TO_USE.md` was checked against the module page and the code.
- [ ] `README.md`, if you keep one, holds developer notes only (provenance, method, any external dependency); what users need to know lives in the guide.

The symptoms and fixes for the failures that remain are in [Troubleshooting](troubleshooting.html).
