# Authoring a Mate Module

This is the practical guide for building a module. For the platform-level rationale (why Parquet, why DuckDB, why per-module venvs) read [`/docs/INSTRUCTIONS.md` §5](../docs/INSTRUCTIONS.md). This document is the contract: what to put on disk, what the platform calls, what your module is allowed to call back.

---

## Quick start

```
pip install "./packages/module-sdk-py[test]"               # Python 3.12; the SDK is not published yet
mate-module new my_module                                  # writes modules/my_module
mate-module run modules/my_module                          # lists the routes with their parameters
mate-module run modules/my_module /summary top=3           # runs one on the bundled sample log
mate-module run modules/my_module /summary --log events.csv --case id --activity step --timestamp at
```

`run` calls the route in your process, with the same log normalisation as the platform's importer, and prints the result as JSON. There is no sandbox, no filter and no other module there, so a run does not prove that the module works hosted. `--log` takes `.csv`, `.xes` and `.xes.gz`. A module folder from someone else runs with your rights, and a log that belongs to a partner must not be passed on for local runs. Details: [§10](#10-testing).

---

## 1. What a module is

A module is a self-contained folder under `modules/<folder>/`. The platform discovers it on startup, installs its declared dependencies into the folder itself, registers its routes / event handlers / jobs, and renders its frontend panel on the per-process page (`/processes/{logId}/modules/{moduleId}`).

A module is **not**:

- A patch to the platform – you never edit `apps/api` or `apps/web` to ship a module.
- A long-running service – the platform owns the FastAPI process, the asyncio event loop, the job queue, and the live event stream (Server-Sent Events). Your code runs inside them.
- A privileged citizen – the same SDK is used by core, third-party, and user modules. There are no internal hooks reserved for first-party code.

To remove a module: delete the folder. Everything it added (its venv, its bundled JS) lives inside the folder.

---

## 2. Folder layout

```
modules/<folder>/
├── manifest.yaml           # required – registration, requirements, deps, frontend
├── module.py               # required – entry point: subclass of Module
├── HOW_TO_USE.md           # required – the user guide (see "The how-to-use guide" below)
├── CHANGELOG.md            # required – one entry per version (docs/MODULE_REVIEW.md)
├── README.md               # optional – developer notes: provenance, method spec, setup
├── pyproject.toml          # optional – written from the manifest if absent, and kept in step with it. Your own file wins over the manifest
├── events.py               # recommended – Pydantic schemas for emitted events
├── tests/                  # pytest tests for your handlers
├── layout.json            # optional – declarative module page (cards on a grid), see §7 "Layout"
├── panel/
│   └── index.tsx           # frontend module page entry (see manifest.frontend.panel)
├── widgets/
│   └── *.tsx               # reusable widgets advertised in manifest.frontend.widgets
├── .venv/                  # auto-created; gitignored
├── .dist/                  # auto-bundled JS; gitignored
└── .installed-hash         # hash of the installed dependency block; gitignored
```

`<folder>` is arbitrary on disk; the manifest's `id` is authoritative.

### The how-to-use guide

`HOW_TO_USE.md` is **required**. It is the module's user guide, written for an analyst using the app rather than for a developer, and one file serves two places: the **How to use** button on the module page (a panel that stays beside the page) and the *Module guides* section of the published manual. `README.md` stays free for developer and provenance notes. Copy [`HOW_TO_USE.template.md`](HOW_TO_USE.template.md) and fill it in; [`temporal_mapper/HOW_TO_USE.md`](temporal_mapper/HOW_TO_USE.md) is a complete example.

```text
# How to use <manifest name>

<Lead: one paragraph, 1-3 sentences – the question the module answers.>

## When to use it
## Before you start
## Settings
## Reading the results
## Tips and limits
## Method
```

| Part | What it holds |
| --- | --- |
| Title and lead | `# How to use` plus the manifest `name` exactly (this also catches a copied guide that was never edited), then one paragraph of at most 600 characters. The manual uses it as the page lead and summary. |
| When to use it | The situations the module fits, and when another module is the better tool. |
| Before you start | The log model, required columns and minimum size (`requirements.event_log`), other modules it needs (`requirements.modules`), and anything external: an uploaded model, a second log, an API key, a sidecar. |
| Settings | Every control with its on-screen label, default and effect, as `Setting \| Default \| What it changes` tables (`### In the panel` and `### On the module page` are fine), or the sentence `This module has no settings.` |
| Reading the results | One `###` per view, chart, table or tab, in the order the panel shows them; end with `### Dashboard cards` when the manifest declares widgets. |
| Tips and limits | Sizes, run time, pitfalls, and what the module does not do. |
| Method | How the result is computed. Name the method and its authors in prose; there is no reference list, because formal citations belong in `source:` and show in the module's info popover. |

The checker enforces the shape, and a portable subset of markdown, because react-markdown (the app) and the manual's builder render differently outside it:

- Exactly the six `##` sections above, in that order, none empty. `###` and `####` are allowed inside; nothing deeper.
- Links are absolute `https://`, `http://` or `mailto:` only.
- No images, raw HTML or HTML comments (put `<module_id>` in backticks), nested lists, horizontal rules, task lists, footnotes, reference-style links, strikethrough or `_underscore_` emphasis (use `*asterisks*`).
- UTF-8, at most 64 KiB.

What the checker cannot see is whether the guide is *true*: write each label, default and limit from the panel and the code, not from memory.

```bash
uv run python -m mate.sdk.guide modules/<folder>   # one module; lists every problem, exits 1 if any
uv run python -m mate.sdk.guide modules            # every module under a root
```

Where it is enforced:

- **Upload.** `POST /api/v1/modules/install` checks the guide before anything is written. A missing or invalid guide fails the install job, and its error lists every problem.
- **Bundled modules.** `apps/api/tests/test_module_guides.py` checks each `modules/*/` folder and that the manual has its page. After editing a guide run `make docs` and commit `landing/docs/site/`.
- **Modules already installed** without a guide keep loading: a `modules.guide.invalid` warning is logged and the module shows no **How to use** button.

---

## 3. `manifest.yaml`

Every field is validated by the SDK ([`packages/module-sdk-py/src/mate/sdk/manifest.py`](../packages/module-sdk-py/src/mate/sdk/manifest.py)). An invalid manifest is logged as an error at startup and that module is skipped; the rest of the platform boots.

```yaml
id: my_module                       # lowercase snake_case, globally unique
name: My Module                     # human-readable
version: 0.1.0
sdk: ">=0.3,<1.0"                   # the mate-sdk versions it was written for (PEP 440); see below
category: foundation                # foundation | attribute | external_input | advanced | comparison | other
description: One-line summary shown on the module card.
source: []                          # optional – cited works; also artifacts: (see below)
license: MIT
keywords: [my topic, synonym, domain term]   # optional – helps MATE AI route chat
                                             # messages to this module. Omit and the
                                             # platform derives them from name/description.

requirements:
  event_log:                        # checked against the log's detected schema
    log_model: case_centric         # case_centric (default) | object_centric – see below
    required_columns: [case_id, activity, timestamp]
    optional_columns: [resource, end_timestamp]
    min_events: 100
    min_cases: 5
  modules: []                       # hard deps – must be loaded
  optional_modules:                 # soft deps – used if present
    - id: discovery
      reason: Activity labels are taken from discovery if available.

provides:                           # capabilities you publish on the registry / bus
  - my_module.compute_something

consumes:                           # bus topics / capabilities you depend on
  - log.imported

dependencies:
  python:
    requires-python: ">=3.12"       # validation gate for in_process (see §8); selector for subprocess
    packages:                       # private to this module – installed into .venv
      - "scikit-learn>=1.5"
    inherit:                        # reuse the platform's already-installed copy
      - pm4py
      - pandas
      - duckdb
    isolation: in_process           # in_process (default, ABI-locked to platform Python) | subprocess
    execution: thread               # in_process jobs only: thread (default) | worker (killable child process)

frontend:
  panel: ./panel/index.tsx
  widgets:
    - id: kpi-card
      entry: ./widgets/KpiCard.tsx
      min_px_w: 320               # see §7 Widgets – declare real pixel floors
      min_px_h: 220
      help:
        what: Headline cycle-time figures for the filtered log.

outputs:                            # typed data the platform renders itself – see §7 Outputs
  - id: summary
    title: Activity summary
    shape: table                    # table | graph | kpi | tree | blob
    route: /summary                 # one of your @route.get paths

permissions:                        # informational, not enforced
  - read:event_log
  - write:module_results
```

Rules:

- `id` is lowercase snake_case and globally unique across all modules.
- A package cannot appear in both `dependencies.python.packages` and `dependencies.python.inherit` – pick one.
- A cycle or a missing hard dependency in `requirements.modules` drops the affected modules and everything that depends on them, with an error in the log. The rest boot.
- If two folders declare the same `id`, the first one found is loaded and the other is skipped with a warning. `modules/` wins over uploaded modules, those over installed packages.
- `sdk` is a PEP 440 range of the mate-sdk versions the module was tested with (`mate-module new` writes it). A platform whose SDK is outside the range skips that module with the reason in its load errors, and `mate-module validate` reports the same. A malformed range makes the manifest invalid. Without the key any SDK fits, which only bundled modules and uploads installed before this key existed may do: a new upload needs it. An older platform ignores the key.
- `datasets:` is the old name of `outputs:` and is rejected ("`datasets:` was renamed to `outputs:`"); rename the key, the entries keep their shape.

`inherit` exists so process-mining modules don't reinstall pandas/numpy/pm4py per module – those weigh hundreds of MB. Anything listed under `packages` goes into your own `.venv`.

### Citing sources and linking artifacts

Credit goes in two lists. `source` cites the works the module implements – the citation string carries the author names, which is why **the manifest has no author fields**. `artifacts` links whatever else belongs to the module: the reference implementation's repo, a dataset, a demo, a released model.

```yaml
source:                              # max 20 – cited works
  - title: A Great Paper             # required – short label, this is what links out
    fullCitation: >-                 # required – IEEE style, DOI omitted (see below)
      J. Doe and J. Smith, "A great paper," in 2024 6th International Conference
      on Process Mining (ICPM), Aachen, Germany, 2024, pp. 1-8
    url: https://doi.org/10.1109/xxxx  # optional – the DOI link belongs here
  - title: Follow-up Work
    fullCitation: >-
      J. Doe, "Follow-up work," Information Systems, vol. 1, no. 2, pp. 10-25,
      2025
    url: https://doi.org/10.1016/yyyy
artifacts:                           # max 20 – optional named links
  - name: Reference implementation   # required – this is the label the UI shows
    url: https://github.com/janedoe/great-miner   # required
  - name: Benchmark dataset (Zenodo)
    url: https://doi.org/10.5281/zenodo.xxxxxxx
```

**`fullCitation` house style: IEEE, minus the DOI.** IEEE is what the venues this platform cites (ICPM, BPM, TKDE, Elsevier CS journals) print and what their "cite this" buttons emit, so it is the cheapest style to copy correctly. Drop the trailing `, doi: 10.xxxx/yyyy.` – the DOI lives in `url`, and repeating it puts the same link twice in one popover row. End the string after the year (or the page range) with **no** final period:

```
Journal:    A. Author, B. Author, and C. Author, "Title in sentence case,"
            Abbrev. J. Name, vol. X, no. Y, pp. A-B, YEAR
Conference: A. Author et al., "Title in sentence case," in Proc. ICPM, YEAR, pp. A-B
Chapter:    A. Author and B. Author, "Title in sentence case," in Proc. BPM,
            Springer, YEAR
Thesis:     A. Author, "Title in sentence case," master's thesis, University of X, YEAR
```

- Keep it short: abbreviated IEEE journal names (`Inf. Sci.`, `Inf. Syst.`, `IEEE Trans. Knowl. Data Eng.`, `Fundam. Inform.`, `Softw. Impacts`) and `in Proc. <ACRONYM>, YEAR` instead of the full proceedings title. The row is ~380px wide in the About popover; a spelled-out conference name wraps to four lines and says nothing extra.
- Authors as `F. M. Surname`, initials first, `and` before the last one; 6+ authors may collapse to `A. Author et al.`. Since the manifest has no author fields, this string is the **only** place authors are credited – get the names right and don't truncate to the first one.
- Title inside the quotes verbatim as published, sentence case. `title:` above it repeats it (it's the UI label and the popover link text).
- Cite the work(s) the module **implements**, not every measure it happens to compute. Per-metric attributions belong in the panel's hover hints (see `complexity/panel/metric-info.tsx`), not in twelve `source` entries.
- Mixing styles (APA, ACM, plain prose) across manifests is the thing to avoid – every module's About box shows citations from a different manifest side by side.

Other rules:

- `source[]` entries are `{ title (required), fullCitation (required), url? }`; `artifacts[]` entries are `{ name (required), url (required) }`. Each list caps at 20; more makes the manifest invalid.
- `author`, `author_url`, `authors`, `paper_url` and `papers` are **removed**. A manifest still declaring any of them is rejected at startup with a migration hint – put the names in `fullCitation` instead.
- Both lists render as rows in the platform's "About this module" box: a source shows its title (linked when `url` is set) with the full citation underneath, an artifact shows its name as a link. Omit a list and nothing renders.
- `fullCitation` is the YAML spelling (the SDK field is `full_citation`, and the API serialises it back as `fullCitation`).

Live examples: [`pcomp/manifest.yaml`](./pcomp/manifest.yaml) (two sources + two artifacts), [`actor_performance/manifest.yaml`](./actor_performance/manifest.yaml). Schema: `Source`, `Artifact`, `MAX_SOURCES`/`MAX_ARTIFACTS` in [`manifest.py`](../packages/module-sdk-py/src/mate/sdk/manifest.py).

### `log_model` – case-centric vs object-centric (declare it!)

Every module declares which **log model** it operates on via `requirements.event_log.log_model`:

| Value | Log shape | Reads from |
|---|---|---|
| `case_centric` (default) | Classic event log – one `case_id` per trace, flat `activity`/`timestamp` events. | `ctx.event_log` |
| `object_centric` | OCEL – events relate to many objects of different types; no single case notion. | `ctx.object_log` |

This is the **single isolation switch** between the two worlds. The platform makes a module available *only* on logs whose model matches: a `case_centric` module never appears for an OCEL log, and an `object_centric` module never appears for a case-centric log ([`availability.py`](../apps/api/src/mate/api/modules/availability.py) checks this first and short-circuits, so the column/count checks below only run when the model already matches). Because of that gate, the loader binds exactly one of `ctx.event_log` / `ctx.object_log` – reach for the one your declared model implies.

The field **defaults to `case_centric`**, so a classic process-mining module works without declaring it – but declare it explicitly anyway (every bundled module does) so the model a module targets is visible on its manifest at a glance. `required_columns`, `optional_columns`, `min_events`, and `min_cases` apply to the case-centric event table; for `object_centric` modules gate on `min_events` (and the OCEL counts surfaced on the log) rather than case-centric columns.

---

## 4. `module.py` – the entry point

```python
from mate.sdk import Module, ModuleContext, on_event, route, job


class MyModule(Module):
    id = "my_module"                           # must match manifest.id

    @route.get("/kpis")
    async def get_kpis(self, ctx: ModuleContext) -> dict:
        if not await ctx.cache.is_current("kpis"):  # none yet, or of earlier data (§ ctx.cache)
            await ctx.cache.set("kpis", await self._compute(ctx))
        return await ctx.cache.get("kpis")

    @on_event("log.imported")
    @job(progress=True, title="My Module – precompute")
    async def precompute(self, ctx: ModuleContext, payload: dict) -> None:
        await ctx.cache.set("kpis", await self._compute(ctx))

    @route.post("/recompute")
    @job(progress=True, title="My Module – recompute")
    async def recompute(self, ctx: ModuleContext) -> dict:
        await ctx.progress.update(0.0, "Loading log")
        async with ctx.event_log as log:
            df = await log.pandas()
        await ctx.progress.update(0.5, "Computing")
        kpis = self._reduce(df)
        await ctx.cache.set("kpis", kpis)
        await ctx.progress.update(1.0, "Done")
        return kpis
```

Rules:

- One subclass of `Module` per module file. The loader instantiates it exactly once per process – never instantiate it yourself.
- The class attribute `id` must equal `manifest.yaml::id`.
- Decorators only attach metadata. There is no `register(...)` call – the manifest is the registration.
- Handlers may be `async def` or plain `def`. The loader runs every sync handler (`@route`, `@on_event` and `@job`) through `asyncio.to_thread`, so it cannot block the event loop.
- For anything expected to run more than a few seconds, add `@job` so the user sees a toast / dock entry / progress bar instead of a hung request.

### `@route.*`

Mounts at `/api/v1/modules/{id}/<path>`. The HTTP method comes from the decorator (`route.get`, `route.post`, `route.put`, `route.patch`, `route.delete`).

```python
@route.get("/things/{thing_id}")
async def get_thing(self, ctx: ModuleContext, thing_id: str) -> Thing: ...
```

Path parameters and request bodies use FastAPI semantics. Pydantic models for request/response are first-class.

People a dashboard is shared with see your cards with the owner's data. They may call `GET` routes; every other method and every `@job` answers `403` to them. Mark a `POST` that only asks and changes nothing with `@route.post(..., read_only=True)`.

### `@on_event(topic)`

Subscribes to a bus topic. Topics are dotted strings. `*` matches one segment (`log.*`) and `**` the rest; prefer the exact topic. An event without a `user_id` is not delivered to module handlers.

Built-in platform topics include `log.imported`, `ocel.imported`, `log.ready`, `<module_id>.completed`, and `job.queued|started|progress|completed|failed|cancelled`. Module-emitted topics are namespaced by module id (`my_module.something`).

### `@job(...)`

Stack `@job` on top of a `@route` or `@on_event` handler to make it asynchronous and observable.

| Param | Default | Effect |
|---|---|---|
| `progress` | `False` | Enables `ctx.progress.update(...)` streaming. |
| `title` | derived | Toast + drawer headline. May be a `(ctx, payload) -> str` callable. |
| `subtitle` | derived | Drawer subtitle. |
| `priority` | `0` | Higher = sooner among the *same user's* queued jobs. It never overtakes another user's. |
| `long` | `False` | Set it when a run can take minutes or gigabytes. Such jobs never occupy every worker, so short jobs of other modules keep flowing. |
| `cancellable` | `True` | Whether the *Cancel* button is enabled. |
| `result_url` | `None` | URL template for the toast's *Open* action on success. |

When `@job` wraps a route, the route returns `{ "job_id": "..." }` immediately and the work runs on the platform's queue. The handler's return value is discarded, so store the result in `ctx.cache`.

---

### `submodules()` – modules your module brings along

A module that hosts other people's extensions can turn each one into a module with its own tile, page, settings and guide. Override `submodules()`:

```python
class PluginHost(Module):
    id = "plugin_host"

    async def submodules(self) -> list[SubModule]:
        return [
            SubModule(
                id=f"plugin_host_{p.slug}",   # must start with "<your id>_"
                name=p.label, version=p.version, description=p.summary,
                guide=p.guide_markdown,        # HOW_TO_USE.md format, optional
                module=PluginPage(p.slug),     # a Module instance with its own handlers
            )
            for p in installed_plugins()
        ]
```

- The loader reads it after your module loads. After an install or removal call `await ctx.refresh_submodules()`: new entries load, missing ones unload, entries whose fields changed reload.
- Everything `SubModule` does not name (requirements, settings schema, panel, permissions) comes from your manifest, except `provides`, `outputs` and widgets, which stay with your module only. Your panel bundle renders all of them; tell them apart by the `moduleId` prop.
- `ctx.module_id` is the submodule's own. So is `ctx.config`, except that a per-user setting without a value of its own takes the one saved on your module. `ctx.cache` is shared with your module and its other submodules, so one can build on another's result.
- They are on by default for every user when your module is a bundled one, whatever your `default_enabled` says.
- Only for reviewed `in_process` modules. `submodules()` runs while the platform starts, so keep it fast. `modules/ocelescope_bridge` is the reference.

## 5. `ModuleContext` – what every handler receives

Defined in [`packages/module-sdk-py/src/mate/sdk/context.py`](../packages/module-sdk-py/src/mate/sdk/context.py). All fields are typed Protocols – depend on the Protocol, not the implementation.

```python
@dataclass
class ModuleContext:
    log_id: str                     # the log this invocation is scoped to ("" for global routes)
    module_id: str
    user_id: str
    event_log: EventLogAccessProtocol
    object_log: ObjectCentricLogAccessProtocol | None   # bound for object_centric modules only
    open_event_log: ...             # a second log, see below
    bus: EventBusProtocol
    registry: ModuleRegistryProtocol
    cache: ResultCacheProtocol
    config: ModuleConfigProtocol
    progress: ProgressReporterProtocol
    logger: structlog.BoundLogger
    workdir: Path                   # scratch space, auto-cleaned on completion
    run_in_process: ...             # await ctx.run_in_process(module_level_fn, *args): CPU-bound work in a child process
    is_admin: bool
    refresh_submodules: ...         # see "submodules()" above

    def is_cancelled(self) -> bool: ...
    async def check_cancelled(self) -> None: ...        # raises mate.sdk.Cancelled
```

### `ctx.event_log`

Lazy access to the log. Always use the async-context-manager form so the platform can manage file handles and DuckDB connections:

```python
async with ctx.event_log as log:
    rows = await log.duckdb_fetch(
        "SELECT activity, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC"
    )
    df = await log.pandas(columns=["case_id", "activity", "timestamp"])  # only these; or .polars(), .pm4py()
```

Prefer DuckDB for aggregations (millions of rows in milliseconds). Use pandas/polars when you need DataFrame semantics. Use `pm4py` only when an algorithm needs the pm4py event log object – it's the heaviest.

### `ctx.open_event_log(log_id, filters=None)` – reading a *second* log

`ctx.event_log` is bound to the one log the invocation is scoped to. When a module genuinely needs another log too (comparison, benchmarking), `ctx.open_event_log(other_log_id)` returns a second `EventLogAccess` with the **same** interface:

```python
async with ctx.event_log as base, await ctx.open_event_log(other_id) as other:
    base_df = await base.pandas()
    other_df = await other.pandas()
```

It is the only sanctioned cross-log accessor and it **enforces tenant isolation**: the target must be a case-centric log owned by the same user, else it raises (a log belonging to another user is reported as "not found" – never confirmed). Don't reach into `mate.api.*` internals to open a log yourself – that bypasses the ownership check.

`filters` decides which rows that view serves (same `{field, op, value}` entries as `active_filter`):

| `filters` | view serves |
| --- | --- |
| `None` (default) | the target log's own committed Events-tab filter, exactly like the primary view |
| a list | **replaces** that committed filter, for this view only – nothing is persisted |
| `[]` | the raw log, committed filter ignored |

That's what makes *the same log twice* a meaningful pair – the filter, not the log id, is what identifies a view:

```python
# Two cohorts of one log, compared in a single request.
north = [{"field": "region", "op": "equals", "value": "north"}]
south = [{"field": "region", "op": "equals", "value": "south"}]
async with await ctx.open_event_log(ctx.log_id, north) as a, \
           await ctx.open_event_log(ctx.log_id, south) as b:
    ...
```

Cache accordingly: if you memoise a cross-log result, hash **every** view's `(log_id, filter)` into the key, or two differently filtered comparisons of one log collide on one entry (`modules/process_comparison` is the reference). In-process only – the subprocess/JVM bridge does not proxy `open_event_log`.

### `ctx.cache`

Per-`(log_id, module_id)` result cache. Use it to memoise expensive computations across requests:

```python
if not await ctx.cache.is_current("kpis"):
    await ctx.cache.set("kpis", await self._compute(ctx))
return await ctx.cache.get("kpis")
```

`is_current(key)` is false when there is no entry, when the log's data changed (reimport/remap, a committed filter, a cell edit) after the context that wrote it was made, and when another version of your module wrote it. For a result a user started and waited or paid for (a simulation, a plugin run, an AI answer), pass the first module version whose stored format and calculation still hold: `is_current("run", since="1.2.0")`. Otherwise every update of your module takes it away. A result from before the platform recorded versions counts only for `since="0"`. `exists(key)` only looks for the entry. For MATE AI, AI guidance and MCP an entry that is not current does not exist: `get` returns `None` in the context your `guidance_payload` gets. A run that started before a data change cannot overwrite or delete an entry made after it.

What the platform clears for you: when the log's data changes (reimport/remap, a committed filter, a cell edit) it empties this module's cache **before re-running its precompute** – but only for modules that have a precompute and were already computed on the log (see *Precompute* below). Changing a **dataset setting** (see `ctx.config`) also empties it and re-runs an existing precompute, unless every changed key says `ui.invalidates: false` – on the log's own Settings tab, on the owner's "Dataset defaults" (for every log that inherits them) and when an admin locks or changes the module's configuration card. It does **not** watch per-user (non-dataset) config, and a module without a precompute gets no clearing on data changes: check `is_current`, and put everything else your result depends on (config values, granularity…) into the cache *key*. Keys starting with `__` are reserved for the platform (the stored AI guidance) – never write them.

### `ctx.config`

User-set configuration, validated against your `config_schema`. Read with `ctx.config.value` (full dict) or `ctx.config.get(key, default)`.

Each `config_schema` property lives in one of two places, chosen with `ui.scope`:

- `user` (default): one value per user – display and layout options, credentials, connection settings. Edited on the module's settings page.
- `dataset`: one value per event log – thresholds and other analysis parameters that should differ between logs. Edited on the log's *Settings → Module settings* section (or `PUT /api/v1/modules/{id}/datasets/{log_id}/config`). A log without its own value falls back to the log owner's value from the settings page ("Dataset defaults"), then to your schema `default`. Everyone reading the log, including shared-dashboard viewers, gets the owner's values. Only `dataset` values are written into *Cite this result* (`…/origin/method`), so give every parameter that changes a result this scope.

`ctx.config` merges both into one flat dict, so the module code does not change. Saved values are validated against the property's JSON Schema (type, `minimum`/`maximum`, `enum`, …) and rejected with 422 otherwise; a per-log value equal to what the log would inherit is not stored, so later default changes still reach it. Changing a dataset value clears the module's result cache for that log; set `ui.invalidates: false` on a key that is already part of your cache keys to skip that (discovery's heuristics thresholds).

```yaml
config_schema:
  properties:
    confidence_threshold:
      type: number
      default: 0.5
      ui: { widget: slider, scope: dataset }
```

### `ctx.progress`

Inside a `@job(progress=True)` handler, emit progress to the dock + drawer + live event stream. Pick whichever style fits – all three render a live bar, none requires you to know the total up front:

```python
# 1. Fraction (0.0–1.0, no total) → determinate percentage bar.
await ctx.progress.update(0.42, "Computing fitness")

# 2. Absolute counts (current + total) → determinate bar *and* an ETA.
await ctx.progress.update(current=4200, total=10000, stage="replay")

# 3. Unknown scope → pass an integer running counter so the row reads
#    "{n} processed" instead of sitting on a dead "Estimating…" pulse.
await ctx.progress.update(current=processed_so_far)
```

A `float` `current` in `[0, 1]` with no `total` is read as a fraction (mapped to 0–100); an `int` `current` is always a running counter (`update(current=1)` is "1 processed", not "100%"). Progress is **optional and never enforced** — omit it and the job still runs, just with an indeterminate "Working…" bar (and a stall hint if it stays silent past ~3 min). But for long jobs you *should* **emit *something* live** – never leave the bar silent for minutes.

### Precompute – when your module runs

Modules compute **lazily**. A log is `ready` the moment it is parsed, and your module's precompute – an `@on_event("log.imported")` (or `ocel.imported`) handler stacked with `@job` – runs for it only when something asks: the user opens the module page, a dashboard card shows it, or an MCP tool reads it. The platform starts the job, shows live progress with a Cancel, and mounts your panel only once it has finished, so a panel can assume its cache is filled; opening it again is instant.

Say whether it should *also* run in the background after every import with the manifest field `precompute`:

```yaml
precompute: lazy    # default – computes the first time a log opens it
precompute: eager   # also warm it right after every import
```

`eager` costs CPU on every import of every user, so reserve it for a module whose output nearly everyone opens first (no bundled module uses it). It is a recommendation: an admin can override it per module in **Admin → Modules**. Neither setting changes what your handler does.

After the log's data changes (committed filter, reimport/remap, cell edits) the platform re-runs only the modules *already computed* on that log, with their cache emptied first; modules nobody opened stay lazy. So a precompute handler must:

- rebuild everything from `ctx.event_log` – the payload only carries `log_id` and counts, and has **no `import_job_id`** when the run is on demand;
- be idempotent: it runs on demand, again after data changes, and again after an API restart that interrupted it;
- write its results to `ctx.cache` under keys derived from its inputs.

**Ordering.** To run *after* another module, subscribe to its reserved `<module_id>.completed` event (the platform auto-emits it when that module's precompute succeeds, so the producer does nothing special) and/or list it under `requirements.modules`:

```python
@on_event("discovery.completed")   # runs only after `discovery` has computed for the log
@job(progress=True, title="My overlay")
async def precompute(self, ctx, payload): ...
```

Declare the edge: `consumes: [discovery.completed]` plus `discovery` under `requirements.optional_modules`. Opening your module first runs the producer, then your job; if the producer fails or is cancelled, your module shows that error with a Retry instead of waiting forever. A module with **no precompute of its own but a hard `requirements.modules` dependency that has one** (Concept Drift Explainer → CV4CDD) is gated on that dependency the same way. A `@on_event` *without* `@job` (e.g. a cheap cache refresh) is fire-and-forget: never tracked, never shown, never part of any of this.

When a run is part of an import (an eager module), the jobs UI shows it in the import's step list in **execution order** (topological; alphabetical by module id within a layer) – rely on that order when writing progress copy.

### `ctx.workdir`

A temporary directory unique to this invocation. Cleaned automatically on completion.

### `ctx.logger`

A `structlog.BoundLogger` already bound with `module_id` and `log_id`. Use it: its lines also reach the job's log and the live **Logs** tail on the module's detail page. `print()` only lands in the API's stdout (or, from a worker process, in the captured worker output).

---

## 6. Communicating with other modules

Two patterns. The event bus is the one to use today; the registry has no callable capabilities yet.

### (a) Event bus – fire-and-forget, fan-out

```python
# emitter
await ctx.bus.emit("my_module.kpi.computed", {"log_id": ctx.log_id, "kpis": kpis})

# subscriber (in another module)
@on_event("my_module.kpi.computed")
async def react(self, ctx: ModuleContext, payload: dict) -> None: ...
```

Topics you emit must be listed in your manifest's `provides:` (or be one of the platform's built-in topics). Topics you subscribe to must be listed in your `consumes:`. The platform does not enforce either list. It only logs `modules.precompute_subscription_unprovided` at startup when a job-backed `@on_event` waits for a topic no loaded module provides. `ctx.bus.emit` sets `user_id` itself and fills in `log_id` when you leave it out.

Payload checks are opt-in: map topics to Pydantic models in `EVENT_SCHEMAS` in your `events.py` (see `modules/agentsimulator/events.py`). The bus validates those topics on publish and raises on a mismatch; every other topic passes unchecked.

### (b) Capability registry – request/response (not usable yet)

The registry is meant for asking another module for a value. Today only `has()` with a **module id** works. No capability is ever bound, so `has("<capability>")` is `False` and `call(...)` raises `LookupError`:

```python
if not ctx.registry.has("conformance"):
    ctx.logger.warning("conformance not installed; skipping fitness annotation")
```

To build on another module's result, depend on it (`requirements.modules` or `optional_modules`), run after its `<module_id>.completed` event, and recompute what you need from the log, or fetch its route from your panel.

---

## 7. Frontend

The platform loads each module's frontend bundle from `modules/<folder>/.dist/` – your panel and widgets are bundled with esbuild at platform startup, not as part of the Next.js build.

**What you may import:** the specifiers listed in [`apps/web/lib/runtime-externals.json`](../apps/web/lib/runtime-externals.json), such as `react`, `@/components/ui/button`, `@/components/dashboards/kit` or `@/lib/api`. At runtime they resolve to the host's own instances, so theme and React context carry over. Any other `@/` path is copied into your bundle in dev and does not resolve in the production image. `packages/module-sdk-ts` re-exports much of this surface, but it is not installed as a package: importing `@mate/module-sdk-ts` fails the bundle. `import type` lines are erased and may point anywhere.

### Panel

`manifest.frontend.panel` is the entry rendered on `/processes/{logId}/modules/{moduleId}`. Minimum shape:

```tsx
// modules/<folder>/panel/index.tsx
export default function Panel({ logId, moduleId }: { logId: string; moduleId: string }) {
  return <div>...</div>;
}
```

Build the panel from the platform's frame, `@/components/module-panel`, so it looks and behaves like every other module:

```tsx
import { PanelBody, PanelError, PanelLoading, PanelSection, PanelToolbar, SelectField } from "@/components/module-panel";

if (q.isLoading) return <PanelLoading toolbar />;
if (q.isError) return <PanelError error={q.error} what="the timeline" onRetry={() => void q.refetch()} />;
return (
  <PanelBody>
    <PanelToolbar actions={<Button onClick={run}>Run</Button>}>
      <SelectField label="Period" value={period} options={PERIODS} onChange={setPeriod} />
    </PanelToolbar>
    <PanelSection title="Cases per week" hint={<InfoHint label="What counts as a case?">…</InfoHint>} contentClassName="h-80">
      <ChartFrame>…</ChartFrame>
    </PanelSection>
  </PanelBody>
);
```

| Need | Use |
| --- | --- |
| Vertical rhythm, control row, titled result | `PanelBody`, `PanelToolbar`, `PanelSection` |
| Controls with a label | `SelectField`, `NumberField`, `SwitchField`, `MultiSelectField`; anything else inside `PanelField` |
| Form left, results right | `PanelSplit` |
| Loading, failure, a limit worth knowing | `PanelLoading`, `PanelError`, `PanelNotice`; "nothing here yet" is `@/components/empty-state` |
| A job started from the panel | `usePanelJob` and `PanelProgress` |
| Metrics per time slice, with drift bands | `MetricsOverTime` from `@/components/module-panel/metrics-over-time` (its header names the route it expects) |
| KPI tiles, chart box, colours, ⓘ | `KpiGrid`/`KpiTile`, `ChartFrame`, `seriesColor`, `InfoHint` from `@/components/dashboards/kit` |

The top bar shows the module's name, description and guide: do not repeat them in the panel. Take colours from `seriesColor`/`sequentialScale`/`statusColor` or the CSS tokens, never a literal, so light and dark both work. For anything else use the `@/components/ui/…` entries of the import list.

**Linking entities.** Wherever your UI renders a variant or an activity, make it clickable: build the href with `variantHref(logId, variantId)` / `activityHref(logId, rawActivityName)` from `@/lib/dashboards/drill` and render it with `next/link` (a runtime external) — the canonical entity views live at those URLs, and a real `<Link>` keeps route skeletons and cmd-click working. Both helpers take **raw** ids/names and encode once — never pre-encode. Filter-style jumps (e.g. "show variants with this activity") stay explicit buttons using the `DRILL_PARAMS` vocabulary; widgets emitting `onDrill({ params: { activity } })` (or `variant`) land on the entity view automatically unless they target a specific module.

### Outputs (data the platform renders for you)

An **output** is a named, typed piece of data your module exposes – no frontend code. Each `outputs:` entry points at one of your `@route.get` paths (a concrete path such as `/data/rows` may be served by a templated route like `/data/{name}`); the platform calls it, normalizes the JSON into a shape-tagged envelope and renders it with a built-in visualization (bar, line, table, process map, KPI, ...). Outputs show up in a dashboard's **Cards & data** palette, can back `viz` cards in `layout.json`, and are listed for MCP clients (`list_module_outputs` / `get_module_output_data`). An MCP client reads only what your route finds in `ctx.cache`, never the events, so an output of a route that stores nothing stays unreadable there.

```yaml
outputs:
  - id: summary                     # unique within the module
    title: Activity summary
    description: Events and cases per activity.   # one-line palette blurb
    icon: Table                     # Lucide name
    shape: table                    # table | graph | kpi | tree | blob – picks the compatible visualizations
    route: /summary                 # GET /api/v1/modules/<id>/summary; filters + result cache apply
    log_models: [case_centric]      # default; add object_centric for OCEL boards
    params_schema:                  # optional query params; a `controls` card in layout.json edits them
      properties:
        top: {type: integer, default: 10, minimum: 1, maximum: 50}
```

Use an output when a built-in visualization shows your data well; ship a [widget](#widgets) when it needs custom React. Which route responses each shape accepts: [`docs/DEV_LITE.md` → Visualization catalog](../docs/DEV_LITE.md#visualization-catalog).

### Layout (no-code alternative to a panel)

A module page does not need React. `modules/<folder>/layout.json` describes it as cards on the dashboard grid, each bound to one of the module's `outputs` (rendered by a built-in visualization) or one of its `frontend.widgets`:

```json
{
  "version": 1,
  "items": [
    {
      "i": "summary-table", "kind": "viz", "module_id": "my_module",
      "output_ref": { "module_id": "my_module", "output_id": "summary" },
      "viz_id": "table", "mapping": {}, "title": "Activity summary",
      "x": 0, "y": 0, "w": 12, "h": 8, "config": {}
    }
  ]
}
```

The schema is `mate.sdk.ModuleLayout` / `LayoutItem` (items mirror a dashboard card). Without a panel, the module page renders the layout read-only; with both, the layout's tabs come first and the panel is the last tab, **Panel**. Build it visually in the dev-only Studio (`/dev/studio/<id>` under `make lite`, see [`docs/DEV_LITE.md`](../docs/DEV_LITE.md)) instead of writing it by hand; `mate-module validate` checks that every card points at a declared output or widget.

The Studio palette lists the platform's visualization catalog (Charts, Process models & graphs, Matrices, KPIs, Tables & lists, Text & status). A catalog card binds your first output of a shape it accepts; without one it is a "Needs data" placeholder that shows the manifest and route snippets to add, and `mate-module validate` fails until it is bound. Which route responses each shape accepts: [`docs/DEV_LITE.md` → Visualization catalog](../docs/DEV_LITE.md#visualization-catalog).

### Widgets

A widget is your module's card on a dashboard. Declare it in `manifest.frontend.widgets`, or let `make widget ID=<module> NAME=my-widget` write `widgets/MyWidget.tsx` and the manifest entry for you ([`docs/DEV_LITE.md` → Custom widgets](../docs/DEV_LITE.md#custom-widgets)); `mate-module validate` checks that every `entry` file exists.

```yaml
widgets:
  - id: bottlenecks
    entry: ./widgets/Bottlenecks.tsx
    title: Bottlenecks
    description: Slowest activities by median duration.   # one-line palette blurb
    icon: Timer                                           # Lucide name

    # Sizing. default_*/min_* are units on the fixed 12-column grid.
    default_w: 4
    default_h: 9
    min_w: 3
    min_h: 6
    # ...but declare the PIXEL floors too. A grid unit is only a real size once
    # the board's width is known, so these are what actually stop the card
    # being shrunk below what it can render. Measure them in the browser.
    min_px_w: 320
    min_px_h: 240

    # The ⓘ. `description` is the blurb; this is the real explanation.
    help:
      what: Which activities take longest, ranked by median duration.
      read: Longer bars are slower. The number is the median, not the mean.
      computed: Average time to the next event, over all cases.
      docs_url: https://…                                 # optional

    # Per-card options. Same JSON-Schema dialect as a module's config_schema.
    config_schema:
      properties:
        top_n:
          type: integer
          title: Activities shown
          minimum: 3
          maximum: 25
          default: 8
          ui: { widget: slider }

    # If the card shows several figures, declare them: the user can then pick a
    # subset per placement, and the chosen ids arrive as `config.kpis`.
    kpis:
      - { id: median, title: Median duration, info: Half of cases are faster. }
      - { id: p95,    title: P95 duration,    default: false }

    # If the card can render more than one of your module's views, declare them
    # and which config keys apply to each — the card's settings panel then shows
    # the knobs that actually apply to the selected view.
    views:
      - { id: bars,  title: Bar chart, exposes: [top_n] }
      - { id: table, title: Table,     exposes: [top_n, show_counts] }

    # Where clicking a number in the card navigates. Optional — without it the
    # platform still offers "open in module" for the declaring module.
    drill:
      module_id: performance          # defaults to this module
      params: { view: bottlenecks }   # merged into every drill from this card

    # Only when your controls can't be expressed as JSON Schema (a canvas with
    # layout modes, live thresholds, rendering toggles). The card's settings
    # panel mounts this instead of generating a form. Prefer config_schema.
    settings_entry: ./widgets/BottlenecksSettings.tsx
```

**Sizing is the one to get right.** A card whose minimum is too small renders unreadably; one whose minimum is too large can't share a row. Set `min_px_w`/`min_px_h` to the size at which the widget still communicates, then check it on a board at exactly that size.

#### Build the card from the shared kit

Don't hand-roll a card shell or pick your own chart colours — a board shows cards from several modules at once, and it has to read as one product.

```tsx
import {
  CardShell, KpiTile, KpiGrid, InfoHint,   // structure
  seriesColor, sequentialScale, statusColor, CHART_CHROME,   // colour
} from "@/components/dashboards/kit";

export default function Bottlenecks({ logId, config, onDrill }) {
  const { data, isLoading, isError } = useBottlenecks(logId);
  return (
    <CardShell loading={isLoading} error={isError} empty={!data?.items.length}>
      <Bar dataKey="avg" fill={seriesColor(0)}
           onClick={(b) => onDrill?.({ params: { activity: b.activity } })} />
    </CardShell>
  );
}
```

- **`CardShell` owns scrolling.** The card frame is `overflow-hidden`; if your widget adds its own scroll container the board gets a scrollbar inside a scrollbar. Pass `scroll` only for genuinely tabular content.
- **Colour by job, not by looks.** `seriesColor(i)` for distinct things (fixed order, never cycled — colour follows the entity, not its rank, so filtering must not repaint the survivors); `sequentialScale(t)` for magnitude; `divergingScale(t)` for above/below a baseline; `statusColor()` only for good/warning/serious/critical, and always with an icon + label. Past 8 series, fold the tail into "Other" — a 9th hue is indistinguishable under colourblindness.
- **One series → one colour.** Shading each bar by its own length double-encodes the value and spends the only free channel on information the bar already shows.
- **Gridlines are solid hairlines** (`CHART_CHROME.grid`). Dashed reads as "threshold".
- **Never a dual-axis chart.** Two measures of different scale → two cards, or index both to a common base.

#### Drill-down

`onDrill` is passed in by the dashboard (and is `undefined` when a panel embeds your widget, so always call it optionally). It turns a number into a way in:

```tsx
onDrill?.({ params: { activity } });                    // this module, filtered
onDrill?.({ moduleId: "performance", params: { activity } });   // another module
onDrill?.();                                            // just open this module
```

Use the standard parameter names from `DRILL_PARAMS` (`activity`, `from`/`to`, `case`, `variant`, `object_type`, `ts_from`/`ts_to`, `view`, `metric`) — cross-module links only work because both sides agree on them. On the receiving side read them with `useDrillParams()` rather than parsing the query string by hand.

Widgets can also be embedded by *other* modules:

```tsx
import { useWidget } from "@/lib/module-widgets";

const ThroughputChart = useWidget("performance", "throughput-chart");
return <ThroughputChart logId={logId} config={{}} />;
```

`useWidget` lazy-loads, renders a `Skeleton` while loading, and a placeholder card if the source module is missing.

**Removed:** `frontend.page_layout` and `frontend.side_rail` no longer exist — nothing ever rendered them. Manifests still declaring them keep loading; the keys are ignored.

### Canvases (graphs / diagrams) – the shared contract

Every graph, map or diagram view in the platform is **one canvas with one control cluster**. `modules/discovery` → DFG is the reference; new modules inherit it by using the shell instead of building chrome.

Non-negotiables:

- **Render through `CanvasShell`** (`@/components/visualizations/canvases/shared/canvas-shell`). It brings the dotted grid, idle-fading minimap, exact initial fit, drag-threshold guard (a click never persists as a drag) and pseudo-fullscreen. Never mount `<ReactFlow>` yourself and never hand-roll a zoom/fit/fullscreen pill. A non-React-Flow viewer (bpmn-js etc.) renders `CanvasControlCluster` from `…/canvas-toolbar` directly – same pill, same order.
- **Every control goes in the cluster's settings popover** – `settings={…}` on the canvas, built from the `CanvasSetting*` primitives in `…/canvas-toolbar` (`CanvasSettings`, `CanvasSettingsSection`, `CanvasSettingsSelect`, `CanvasSettingsSwitch`, `CanvasSettingsSegmented`, `CanvasSettingsSlider`, `CanvasSettingsSearch`, `CanvasSettingsActions`). Don't hand-roll rows and **don't put a filter bar above the canvas** – the graph runs full-bleed, and the controls stay reachable in fullscreen. Model/algorithm pickers that drive a fetch belong in there too, in a leading `CanvasSettingsSection title="Model"`.
- **`onReset`** wires the cluster's reset button (discard dragged positions / re-run the layout). Omit it only when the layout can't be dragged.
- **Expensive settings commit on release** – `onCommit` on a slider, not `onChange`, so one drag doesn't queue one re-mine per pixel.
- **Never unmount the canvas to show a spinner.** A refetch triggered from the popover would close the popover mid-interaction. Keep the last result on screen and pass `busy` (the shell renders a "Working…" chip); the discovery panel's `useSticky` helper is the pattern.

```tsx
<CanvasShell
  nodes={nodes}
  edges={edges}
  nodeTypes={nodeTypes}
  busy={query.isFetching}
  settings={
    <CanvasSettings>
      <CanvasSettingsSelect label="Edge label" value={mode} onChange={setMode} options={MODES} />
      <CanvasSettingsSwitch label="Hide self-loops" checked={hide} onChange={setHide} />
    </CanvasSettings>
  }
  onReset={() => resetPositions()}
  onNodesChange={onNodesChange}
  onNodeDragStop={onNodeDragStop}
/>
```

Both shared files are runtime externals (`apps/web/lib/runtime-externals.json`), so importing them adds nothing to your bundle.

### Talking to your backend

Use the platform fetch helper – it injects the auth/session correctly and respects the API base URL:

```tsx
import { api } from "@/lib/api";
const kpis = await api(`/api/v1/modules/${moduleId}/kpis?log_id=${logId}`);
```

For real-time updates, subscribe to the `GET /api/v1/events` stream (Server-Sent Events) filtered by your topic:

```tsx
import { subscribeBus } from "@/lib/ws";

useEffect(() => {
  const sub = subscribeBus(["my_module.kpi.computed"], (env) => { ... });
  return () => sub.close();
}, []);
```

---

## 8. Dependencies & isolation

### Python

The platform creates and owns `modules/<folder>/.venv`. An `in_process` module without `packages` and without a `pyproject.toml` gets none.

- On every boot, the platform hashes your `dependencies` block. If unchanged, it skips reinstalling – boots are near-instant. (For `in_process` modules the hash also folds in the platform's Python version, so a venv built under a different Python – e.g. a host-mode 3.13 venv bind-mounted into a 3.12 container – rebuilds automatically instead of crashing on import.)
- Your code resolves imports against `.venv/site-packages` first, then against everything the platform itself has installed. `inherit` names always come from the platform. Other modules' dependencies are not visible. List a platform package you use under `inherit` even though it would also import without that: nothing else records the dependency.

**Python version (important).** `in_process` modules (the default) are imported into the *platform's own interpreter*, so their venv is always built on **exactly that Python** – currently 3.12. Your manifest's `requires-python` is a **validation gate**, not an interpreter selector: if the platform's Python doesn't satisfy it, the module fails to load with a clear, actionable message. You therefore **never hand-pin `<3.13`** to dodge ABI mismatches – the platform pins the interpreter for you. Declare `requires-python` only when your dependencies genuinely can't run on a newer Python (e.g. a C-extension with no wheels for it); the gate then turns that into a fast, clear failure instead of a cryptic wheel-build error.

If you genuinely need a **different Python version** than the platform, set `isolation: subprocess`. The platform spawns a long-lived worker from your venv on its own interpreter (selected by `requires-python`; uv picks or auto-downloads it) and proxies handler calls over a Unix-socket JSON-RPC. The `ModuleContext` interface is unchanged – `@route`, `@job`, and `@on_event` all work, and `event_log.pandas()/polars()/pm4py()` stream the log to your process via a Parquet handoff. Caveats: each call adds 5–50 ms; `inherit` names are installed into your own venv in their newest version, not in the platform's (no shared interpreter to inherit from across a process boundary), so pin under `packages` what your figures depend on; a different Python too unless `requires-python` says which; job cancellation is best-effort; dynamic `@job(title=...)` callables fall back to a static label; the context has no `user_id`, `open_event_log` or `object_log`. Use subprocess only when you actually need a different Python or have a hard native-lib conflict (e.g. `numpy 1.x` while the platform ships `numpy 2.x`).

### Other languages

A module's backend doesn't have to be Python at all – see [§13](#13-writing-a-module-in-another-language-jvm) for the JVM runtime (and the reserved Node/R designs). Frontend panels/widgets are TypeScript regardless of the backend language.

### Needs a whole server next to the platform?

If your dependency is not a library but a **server process of its own** (a graph
database, a search engine, …), it ships as an optional compose-profile sidecar – the
module only connects to a configured address and must treat the shared instance as
transient scratch. Full contract + checklist: [`SIDECAR_SERVICES.md`](./SIDECAR_SERVICES.md)
(reference implementation: `modules/actor_performance` with Neo4j).

### npm

The manifest accepts `dependencies.npm`, but nothing installs it yet. A panel can use the runtime externals (§7) and, bundled into its own file, `bpmn-js`, `bpmn-auto-layout` and `diagram-js-minimap`. Other packages of `apps/web` resolve in dev but not in the production image. Bundles land in `.dist/`.

### Don't touch

- `apps/api/pyproject.toml` and `apps/web/package.json` are off-limits to module authors. If a module modifies them, that's a bug. Your dependencies belong in your manifest.

### `.gitignore` per module

```
.venv/
.dist/
node_modules/
__pycache__/
.installed-hash
```

Commit `manifest.yaml`, `module.py`, `HOW_TO_USE.md`, `CHANGELOG.md`, your tests, `layout.json` and your frontend sources.

---

## 9. Lifecycle a module goes through

1. **Discovery.** On boot the platform scans `modules/*/manifest.yaml` (one level deep) and any installed Python entry points exposing `mate.modules`.
2. **Validation.** Manifests parsed; dep graph built; an invalid manifest, a cycle or a missing hard dep drops that module and its dependents with an error in the log.
3. **Materialise dependencies.** `uv venv` + `uv pip install` per module if its dep hash changed. The web side bundles the panel and widgets.
4. **Topological load.** Hard-dep order. Your module's `Module` subclass is instantiated once.
5. **Mount.** Routes registered at `/api/v1/modules/{id}/*`, `@on_event` handlers subscribed, `@job` handlers registered with the queue.
6. **Per-log gating.** When a log is opened, the platform re-evaluates `requirements.event_log` against that log's model and schema. The `log_model` gate runs first – a module whose declared model doesn't match the log is **unavailable** and hidden from the grid (case-centric and object-centric modules never cross). If the model matches, the column / `min_events` / `min_cases` checks decide **available** vs **unavailable**, with a tooltip explaining what's missing.
7. **Hot reload (dev).** With `ENV=dev` (set by `make lite`), a watchdog on `modules/` re-loads changed files without a platform restart. A changed dependency block reinstalls that module's `.venv` only. `pyproject.toml`, `HOW_TO_USE.md` and `layout.json` are not watched; the layout is read fresh on every request anyway.

If a module fails to load (manifest error, install error, import error), the failure is reported on the per-module card and in `/modules/{moduleId}` – the rest of the platform stays up.

---

## 10. Testing

Put pytest tests in `modules/<folder>/tests/` (`mate-module new` writes a first one). `mate.sdk.testing` builds a fake `ModuleContext` over a small sample log, so a handler runs without the platform:

```python
# modules/my_module/tests/test_handlers.py
import asyncio
from pathlib import Path

from mate.sdk.testing import build_test_context, load_module, sample_log

MODULE = load_module(Path(__file__).parents[1])  # imports module.py like the loader does


def test_summary() -> None:
    async def check() -> None:
        log = sample_log(rows=1000)
        ctx = await build_test_context(log_id=log.id, module_id="my_module")
        out = await MODULE.summary(ctx)
        assert out["rows"]

    asyncio.run(check())
```

- `sample_log(rows=None)`: the bundled case-centric log (10 cases, `case_id/activity/timestamp/resource`), tiled to exactly `rows` events when given. Returns an object with `.id` and `.frame` (pandas).
- `build_test_context(log=None, *, log_id=None, module_id=..., user_id=..., config=None, workdir=None)`: `ctx.event_log` serves the log through pandas / duckdb / polars / pm4py; `ctx.cache` is in memory; `ctx.progress` and `ctx.bus` record their calls (`RecordingProgress.calls`, `RecordingBus.events`); `ctx.registry` knows no other module; `ctx.run_in_process` runs in a thread; `ctx.config` carries `config`. Object-centric logs are not faked (`ctx.object_log` is `None`).
- `load_module(folder)`: imports `<folder>/module.py` as the package `mate_mod_<id>` (relative imports work) and returns an instance; it checks the class id against the manifest.

Run them with `mate-module test <folder>`, which accepts any module folder (also outside a checkout) and passes extra arguments to pytest. In this repository `make test ID=my_module` does the same for `modules/my_module`. `pip install "mate-sdk[test]"` brings pytest, pandas, pyarrow, DuckDB and lxml; pm4py and polars stay your own dependency.

To call a route on a log of your own instead of the sample, use `mate-module run`:

```
mate-module run modules/my_module                       # routes, their parameters, types and defaults
mate-module run modules/my_module /summary top=3        # key=value per parameter, checked against the handler's types
mate-module run modules/my_module POST:/recount         # a method prefix; GET wins when several share a path
mate-module run modules/my_module /summary --log events.xes.gz
mate-module run modules/my_module /summary --log events.csv --case id --activity step --timestamp at
mate-module run modules/my_module /summary --config top_default=5
```

- The log is a `.csv`, `.xes` or `.xes.gz` and is normalised by the same code as the platform's import (`mate.sdk.ingest`, internal). A CSV is read comma-separated and as text. If the case, activity or timestamp column was only guessed, `run` stops and names the three flags.
- Parameters are stricter than on the server: an unknown name or a missing required one is an error, values are checked against the handler's annotations, and a model or list is written as JSON. A `@job` route runs directly and prints the keys it cached.
- Before a `GET` route it runs the module's job-backed `@on_event("log.imported")` handler, as the hosted page does. Object-centric and JVM modules, and logs below the manifest's `required_columns`, `min_events` or `min_cases`, are refused.
- `packages:` are not installed for a run: it uses what this Python has, and warns when that is another version than the manifest asks for.
- The result is JSON on stdout (NaN is an error, as in the API); notes and warnings go to stderr, exit status 1 on failure. After the run it warns for each cache value that is not JSON or exceeds 32 MB: that works as a reviewed module and fails as an upload.

---

## 11. Distribution

A module ships in one of three ways:

1. **Bundled default** – commit the folder under `modules/`. Every user is seeded with it on first login.
2. **Archive upload** – pack the folder as `.zip`, `.tar`, `.tar.gz` or `.tgz` and import it at *Modules → Install a module* (`/modules/import`, `POST /api/v1/modules/install`, at most 50 MB, 200 MB unpacked). For trying something out without a pull request. The module is validated, scanned, given its dependencies and started once; only then does it replace an earlier version, in `data/uploaded_modules/<id>/`. It is private to you. *Ask for review* on its page asks an administrator, who reads the code and the scan report under *Admin → Modules*. Once approved, every account can add it under *Modules → Add modules*. A new version of an approved module waits for its own review while the approved one keeps running; a new version of any other upload replaces it at once and is private.

   An uploaded module runs in the **sandbox**, whatever its manifest says, also after the approval. The same code works there and as a bundled module if it stays within these limits:

   | Topic | In the sandbox |
   | --- | --- |
   | Runtime | Python, on the platform's version. No JVM |
   | Logs | Case-centric only. `ctx.event_log` works on a copy of the log the call is about |
   | Page | `layout.json` and `outputs:`. TSX panels and widgets are not loaded |
   | Dependencies | Wheels from PyPI. No source builds, links or git repositories |
   | Cache | JSON values up to 32 MB: `df.to_dict("records")`, not the DataFrame |
   | Memory and CPU | 1 GB with its temporary files, and one core on average, unless the administrator set other limits. Over the memory limit the worker is stopped and the call fails with that reason |
   | Not available | Network, files of the platform, environment variables, event bus, calls to other modules, `@on_event`, AI models, `model_store`, `guidance` |

   Upload needs `MODULE_UPLOAD_ENABLED=true` and the sandbox container ([`docs/DEPLOY.md`](../docs/DEPLOY.md) §4b-3); it is off by default. Another user's module with the same id is rejected unless the upload is byte-identical.
3. **Python package** – publish a package exposing a `mate.modules` entry point whose value is the package name; the package folder must hold `manifest.yaml` next to `__init__.py`. The platform discovers it without copying files into `modules/`. A folder under `modules/` with the same id wins. Entry-point modules are not hot-reloaded.

Run `make validate` (or `mate-module validate <folder>`) before shipping; its `note:` lines do not fail it, they list a TODO left in `manifest.yaml` or `HOW_TO_USE.md`, a missing `sdk:` range and each reason the module would not run unchanged as an upload. What a reviewer checks, how the version is raised and the way from issue to release: [`docs/MODULE_REVIEW.md`](../docs/MODULE_REVIEW.md). Every module in this folder: [`CATALOG.md`](./CATALOG.md).

---

## 12. Author checklist

Before submitting a module:

- [ ] `make validate` passes: the manifest loads and carries a SemVer `version`, every widget file exists, `HOW_TO_USE.md` passes the guide check (also `uv run python -m mate.sdk.guide modules/<folder>`), and every `layout.json` card points at a declared output or widget.
- [ ] `version` is raised and `CHANGELOG.md` has an entry for it (`docs/MODULE_REVIEW.md`); `make catalog` was run.
- [ ] Every label, default and limit in `HOW_TO_USE.md` was checked against the panel and the code (§2).
- [ ] `README.md`, if you keep one, holds developer notes only; what users need to know lives in the guide.
- [ ] `requirements.event_log.log_model` is set to the model the module targets (`case_centric` or `object_centric`).
- [ ] `id` matches between `manifest.yaml` and `module.py`.
- [ ] Every emitted bus topic is in `provides:`; every subscribed topic is in `consumes:`.
- [ ] No imports of `mate.api`; in the frontend only paths from `apps/web/lib/runtime-externals.json` (§7).
- [ ] Long operations use `@job(progress=True)` (progress is optional but recommended for long jobs).
- [ ] Precompute that must run after another module subscribes to its `<module_id>.completed` event (not a phantom topic nobody emits) and/or lists it in `requirements.modules`; the handler is job-backed (`@on_event` + `@job`) – a plain `@on_event` is never tracked.
- [ ] A precompute handler is idempotent and rebuilds from `ctx.event_log` alone (it also runs on demand, after data changes, and again after an interrupted run is restarted); `precompute: eager` is set only if the module is the first thing people open.
- [ ] Sync `def` handlers are fine – don't reach for `asyncio.run` or `loop.run_until_complete`. The loader runs them in a thread.
- [ ] A route that takes a file checks who may send it and what is in it. Files that every account shares, or that can contain code (models, plugins), need `ctx.is_admin`. Before any library parses an uploaded XML file, call `mate.sdk.ingest.xml_guard.refuse_entities`, with the encoding that library forces (pm4py: `utf-8`). Bodies above 50 MB are accepted from administrators only.
- [ ] Tests run green against the platform's `inherit` versions.
- [ ] Every graph/diagram view goes through `CanvasShell` (or `CanvasControlCluster` for a non-React-Flow viewer), with all its controls in the `settings` popover and no filter bar above the canvas.
- [ ] Every widget declares `min_px_w`/`min_px_h` measured in the browser, and still reads correctly on a board at exactly that size.
- [ ] Widgets build on the shared kit (`CardShell`/`KpiTile`/`seriesColor`) — no private `_kit.tsx`, no hardcoded chart hex.
- [ ] Clickable marks call `onDrill` with a standard `DRILL_PARAMS` name.
- [ ] Every widget declares `help.what` — a card with no explanation is a card nobody trusts.
- [ ] A widget showing more than one figure declares `kpis:` so a placement can show a subset.
- [ ] A widget exposing knobs its module's panel also has declares `views:`/`config_schema` for them, so the card isn't a stripped-down version of the panel.
- [ ] No platform-level files modified (`apps/api/pyproject.toml`, `apps/web/package.json`, etc.).
- [ ] `.venv/`, `.dist/`, `node_modules/`, `.installed-hash` gitignored.

If all of those hold, dropping the folder into `modules/` and restarting is enough – the module is live.

---

## 13. Writing a module in another language (JVM)

The platform's worker bridge is language-agnostic: any process that speaks the
wire protocol in [`PROTOCOL.md`](./PROTOCOL.md) (newline-delimited JSON-RPC
over a Unix socket + Parquet data handoff) can be a module backend. The first
supported foreign runtime is the **JVM** – the process-mining research
ecosystem (ProM et al.) is Java, and wrapping an existing Java algorithm as a
Mate module is exactly the intended use.

### How it works

- Your manifest declares a `runtime:` block instead of Python deps:

  ```yaml
  runtime:
    kind: jvm
    jar: dist/my-module-all.jar   # folder-relative, self-contained fat jar
    requires-java: 17             # minimum Java feature version (17 = floor)
    jvm-args: ["-Xmx1g"]          # optional JVM flags
  ```

- The module ships as a **self-contained fat jar** (a runnable jar with a
  `Main-Class` bundling every dependency). There is no server-side
  Maven/Gradle resolution – the platform only needs a JRE (bundled in the api
  Docker image; on a bare dev host install Temurin 17+, e.g.
  `brew install --cask temurin@21`). Without a JRE the module is skipped at
  boot with a clear warning and uploads fail with an actionable message.
- Foreign-runtime modules are always process-isolated (the bridge). All the
  [§8 subprocess caveats](#8-dependencies--isolation) apply: ~1–50 ms per
  `ctx.*` call, no typed request bodies on routes (module config is the input
  channel), no `user_id`/`open_event_log`/OCEL on the proxied context, static
  job titles only.
- Frontend panels/widgets/`outputs:` work exactly as for Python modules –
  they never knew what language the backend was.

### The Java SDK

`packages/module-sdk-jvm` (Gradle; build with `make jvm`, needs JDK 17+)
ships `mate-sdk-jvm-<v>-all.jar` – the only compile-time dependency you need
(Jackson is bundled + relocated, so your own Jackson can't conflict).

```java
public static void main(String[] argv) {
    MateModule.builder("performance_java")
        .onEventJob("compute_on_import", "log.imported",
            JobSpec.of().progress(true).cancellable(true).title("Performance metrics"),
            MyImpl::compute)
        .route("get_kpis", RouteSpec.get("/kpis"), MyImpl::getKpis)
        .build()
        .run(argv);   // connects, handshakes, serves - never returns
}

static Object mine(ModuleContext ctx, CallArgs args) {
    List<List<Object>> rows = ctx.eventLog().duckdbFetch(
        "SELECT case_id, activity FROM events ORDER BY case_id, timestamp",
        List.of());
    ctx.progress().update(0.5, "mining");
    ctx.checkCancelled();                      // throws CancelledException
    Map<String, Object> model = compute(rows);
    ctx.cache().setJson("model", model);       // JSON cache values only
    return model;                              // JSON-representable result
}
```

Context surface: `eventLog()` (`duckdbFetch` runs host-side with zero local
deps; `materialize()` hands you a Parquet path – DuckDB JDBC's
`read_parquet` is the recommended reader, deliberately not an SDK
dependency), `cache()` (JSON envelopes; reading a Python-pickled entry throws
`UnsupportedCacheValueException`), `bus()`, `progress()`, `logger()`,
`registry()`, `config()`, `workdir()`, `checkCancelled()`. Restricted
invocations omit raw-data paths – touching them throws `DataWallException`
(never guess paths).

Cancellation: platform cancel makes every `ctx.*` call throw
`CancelledException` (an `Error`, so a broad `catch (Exception)` can't
swallow it); poll `checkCancelled()` in tight compute loops – after ~3 s of
grace the platform SIGKILLs the worker instead.

The reference module is [`modules/performance_java`](./performance_java/)
(source under `packages/module-sdk-jvm/examples/performance-metrics`); the
cross-runtime conformance suite lives at
`apps/api/tests/test_worker_conformance.py`.

### Author checklist (JVM)

- [ ] Fat jar builds reproducibly (`shadowJar` with `Main-Class`), committed
      or shipped inside the upload archive at the manifest's `runtime.jar`
      path.
- [ ] No `dependencies.python` block (the validator rejects it).
- [ ] Results/cache values are pure JSON; big artefacts go as files under
      `cache().dir()` with JSON metadata.
- [ ] Long jobs tick `progress()` and poll `checkCancelled()`.
- [ ] `duckdbFetch` results stay well under the 256 MiB frame limit –
      aggregate in SQL or use `materialize()`.

### Reserved: Node and R (design, not yet accepted)

The manifest kinds below are **rejected today**; the designs are recorded so
the runtimes can land without protocol changes:

- **Node** – `runtime: {kind: node, entry: dist/worker.mjs, requires-node: ">=20"}`.
  Distribution mirrors the fat-jar philosophy: a single esbuild-bundled,
  self-contained `worker.mjs` (no server-side `npm ci`). Node speaks
  `AF_UNIX` natively (`net.createConnection({path})`); the SDK would be a new
  `packages/module-worker-node` (the existing `module-sdk-ts` stays
  frontend-only). Adds a Node binary to the api image when implemented.
- **R** – `runtime: {kind: r, entry: worker.R, requires-r: ">=4.3", packages: [...]}`
  with `Rscript` installing into a module-local `.rlib` (hash-skipped like
  venvs). Base R has no `AF_UNIX` client, so the R SDK needs `nanonext`/
  `processx` – or protocol v1.1 extends the socket argv with a scheme prefix
  (`unix:` | `tcp:127.0.0.1:<port>`, opt-in localhost listener). Reserved
  extension point; protocol v1 stays Unix-socket-only.
