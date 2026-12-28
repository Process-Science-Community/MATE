<!-- Using MATE — the application, screen by screen. -->

<!-- group: Using MATE -->

# Importing event logs

The wizard accepts five format families, probes them server-side, and writes nothing until you confirm the interpretation.

## Formats

| Format | Extensions | Mapping step |
| --- | --- | --- |
| XES | `.xes`, `.xes.gz` | none — the file carries its own schema |
| CSV | `.csv` | required: case id, activity, timestamp |
| XML | `.xml` | required: the event element, then column roles |
| JSON event log | `.json` | required: the event path, then column roles |
| OCEL 2.0 | `.jsonocel`, `.xmlocel`, `.sqlite` | none — object-centric structure is in the file |

All formats accept `.gz`, `.bz2`, `.xz`, and `.zip` wrappers.

An archive holding several logs (`.zip`, `.tar`, `.tar.gz`, `.tgz` – a BPI Challenge download, say) opens a picker first. Every log in it starts selected; READMEs, licences and nested archives are listed with the reason they are skipped. Each log you keep is unpacked on its own, gets its own mapping step, and becomes a separate process. Unpacking is bounded by the zip-bomb guards in [Configuration](configuration.html#uploads).

## The mapping wizard

:::steps
1. **Choose a file** — drop it on the zone or pick it from disk.
2. **Upload** — streams to a staging area with byte-level progress; nothing is parsed yet.
3. **Probe** — the server samples a few hundred events and proposes column roles.
4. **Map** — confirm the roles and the format-specific extras.
5. **Import** — parse, normalise, write Parquet. The process is ready as soon as it is saved; modules compute when first opened.
:::

Staged files live under `data/staging/{user}/{token}/` and are removed after two hours, so an abandoned wizard leaves nothing behind.

| Role | Required | Unlocks |
| --- | --- | --- |
| `case_id` | yes | Cases, variants, everything case-scoped. |
| `activity` | yes | Activities, DFGs, models, complexity. |
| `timestamp` | yes | Ordering, time bounds, trends. |
| `end_timestamp` | no | Durations, waiting times, performance metrics. |
| `resource` | no | Actor analyses (`actor_performance` requires it). |
| `cost` | no | Cost aggregations where a module uses them. |

For a CSV file the wizard says which text encoding and delimiter it found; if dates like `03/04` can be read two ways, it asks whether the day or the month comes first. Format extras appear where they apply: XML event element, a JSON array key, and an optional timestamp format (offered for every mapping-based format, used when the sample is ambiguous). Each row carries a confidence chip — `user` → *Your choice*, `exact` → *Matched*, `fuzzy` → *Guessed*, `fallback` → *Inferred from data*. When a provider is configured the wizard re-proposes low-confidence rows automatically and marks them **AI**. Any edit re-opens the confirmation gate; **Confirm mapping** unlocks the import, and **Start import** runs it.

> [!TIP]
> A wrong timestamp format is the most common import mistake. If the probe preview shows dates but a module later reports empty time bounds, remap the roles in the log's settings tab.

## Progress and repair

The checklist mirrors the real job: *Uploading file*, *Reading columns*, *Reading data*, *Processing events*, *Saving*. When *Saving* is done the process is open; there is no module step to wait for, because modules compute the first time you open them. Modules an admin marked *eager* warm up in the background and appear in the jobs drawer.

Fixable problems are repaired rather than rejected — case-insensitive duplicate columns are merged, values are coerced to their column type, timestamps normalised — and the count of fixes is reported. A module that fails is marked and never affects the log.

> [!NOTE]
> Every account has a storage limit and a maximum number of event logs. The import page shows how much of it you use, and *Settings → General* shows what uses the space. Module results count too. If you need more, delete logs or ask an admin.

## After the import

| Action | Where | Effect |
| --- | --- | --- |
| Re-run import | Row menu, or *Maintenance* in the log's settings | Rebuilds from the retained original upload. |
| Remap columns | Log settings → *Column roles* | Forces new roles and re-runs the import. |
| Download original | Row menu | Saves the file as you uploaded it, without filters or cell edits. Not offered for a copy of a published dataset. |
| Duplicate | Row menu | Clones the log row and directory — useful for comparing filtered views. |
| Rename | Row menu → *Rename* (dialog) | Display name only; URLs keep the log id. |
| Delete | Row menu | Cancels its jobs, removes the data on disk and the S3 prefix. |

# Working with logs

Filtering, editing, and organising logs after the first import.

## Filtering

| Level | Where | Scope | Effect |
| --- | --- | --- | --- |
| Column filter | Events tab | The log | Persisted, and **re-runs the modules you have already opened** on commit; the rest compute when opened. |
| Board filter | Dashboard filter bar | One board | Scopes every card without touching module caches. |
| Card options | Card inspector | One card | Options the widget or module output declares. |

Operators are deliberately few: `contains`, `equals`, `gte`, `lte`, `is_null`, `is_not_null`, `in`. Time ranges apply to the timestamp column.

A committed filter is part of the analysis: a bottleneck ranking after excluding a resource is genuinely a ranking of what remains. Clearing it restores the full view and re-runs the modules again.

> [!TIP]
> To compare two periods, duplicate the log, commit a different time range on each copy, and use a comparison module (`process_comparison`, `pcomp`) or a dashboard with cards from both.

## Editing

| Action | How | Effect |
| --- | --- | --- |
| Edit a cell | Events tab → *Edit* → click a cell (<kbd>Enter</kbd> commits, <kbd>Esc</kbd> cancels) | Rewrites the value in `events.parquet` and appends to the edit history. |
| Rename an activity | Activities tab → *Display name* | Changes the label across the app without touching the data. |
| Rename a column | Log settings → *Source & schema* | Sets a display label for a column. |

Every change is recorded in the log's **Edit history**. Re-running the import from the original discards edits — the source file is the only truth.

## Data quality

The quality view reports per-column completeness, and the events table can be restricted to rows with missing values. Both answer one question: whether a module can run on this log. The module card already names any unmet requirement:

| Reason | Fix |
| --- | --- |
| Missing required column | Remap the column roles. |
| Below `min_events` / `min_cases` | Nothing to fix — the module needs more data. |
| Log model mismatch | Use a module that declares your log's model. |
| Optional module missing | Nothing; the card is marked **Limited** and the module runs with less context. |

## Folders

Folders nest freely; moving one refuses to move it into its own descendant. Deleting a folder cascades to its subfolders and logs, after a confirmation that names the count. The tree supports drag-and-drop reordering and a *Move to* row action.

The list reads `?q=` and `?status=` from the URL, so a filtered view is a shareable link.

## Watched folders

A watched folder turns a directory — or an S3 prefix — into an import source.

| Aspect | Behaviour |
| --- | --- |
| Trigger | A poller compares the source against its ledger every 30 s (60 s in `continuous` mode). |
| Modes | `manual` (scan on demand), `interval` (every N seconds), `continuous`. |
| Deduplication | `watched_folder_files` records size plus mtime (local) or ETag (S3), so each file imports once. |
| Source files | Never moved, renamed, or deleted. |
| Custom path | Admins only. A custom local path or S3 prefix is read with the API's full access (other accounts' data included), so every other account gets the managed per-account folder. |
| Mapping | A per-format default mapping is required — there is no wizard for an unattended file. |

The card per folder shows mode, interval, last scan, and a status badge (`active`, `paused`, `error`), with scan, pause/resume, and delete actions. For a local path, the directory must exist **inside the API container** — bind-mount it.

## Log settings

| Section | Holds |
| --- | --- |
| General | Display name and description. |
| Module settings | Analysis settings that belong to this log, one form per enabled module that has any. A field you leave alone uses the module's **Dataset defaults** ([Modules](modules.html#module-settings)). Saving a changed value usually clears the module's results for the log and computes them again; modules you start by hand, such as Conformance Checking, need a new run. |
| Column roles | Required and optional roles with confidence hints; remap re-runs the import. |
| Data quality | Completeness per column. |
| Source & schema | Original filename, format, import time, time bounds, per-column labels. |
| Edit history | Every cell edit with its timestamp. |
| Maintenance | Re-run import, delete. |
| Publish as dataset | Admins only, for a case-centric log that is not itself a copy: publish it to the dataset catalog. |

An OCEL log has only *General*, *Module settings* and *Maintenance*.

# Datasets

A dataset is a published, read-only event log in the catalog at **Datasets** (`/datasets`). Admins publish them; everyone uses them the same way.

## Finding a dataset

Search matches title, summary, `namespace/name` and tags; filter by license, sort by last update or by number of users. You see a dataset only if its visibility includes you:

| Visibility | Who sees it |
| --- | --- |
| Private | Admins (a draft). |
| Restricted | Members of one team. |
| Public | Every signed-in account. Reviewer accounts see only openly licensed public datasets. |

A dataset you cannot see answers "not found". The page shows the card (license, citation, publisher, source), statistics (cases, events, activities, variants, time span, columns), the top activities and variants, and the first 50 rows.

## Using a dataset

**Use this dataset** copies it into your own processes – the event data and the module results that were precomputed for it, never the original upload. Your copy is an ordinary log: filter it, edit cells, build dashboards. Nothing you do changes the dataset.

| Aspect | Behaviour |
| --- | --- |
| Repeat clicks | Open your existing copy. **Add another copy** makes a fresh one. |
| Precomputed modules | Open instantly on your copy as long as you keep that module's default settings and have not filtered or edited the data. Other modules compute on first open. |
| Attribution | A banner on the process and module pages names the dataset, its license and citation; dashboards on a copy carry the same footer. Cite the dataset when you publish results. |
| Not available | Re-import and column remapping (there is no original file). |
| External AI | Allowed unless the dataset's license forbids it; then MATE AI and MCP clients refuse the copy. |
| Withdrawn | If an admin withdraws the dataset, or its *Retain until* date has passed, your copy stops serving data and shows why; you can still delete it. |

## Publishing (admins)

Settings tab of your own log → **Publish as dataset**. The log must be ready, case-centric, not itself a copy, and have no committed filter. Fill in the card: namespace and name (the URL), title, license (a curated list; `other` needs a name and URL), citation and publisher (required beyond private), source URL or DOI, tags, and whether external AI is allowed. Start **private**, check the page, then widen visibility from the curator panel on the dataset page, where **Disable**, **Enable** and **Purge** also live.

Only results of modules that precompute on import, up to date for the log, ship with a dataset; the dialog lists them. Run those modules with default settings before publishing.

# Exploring a process

The process page is the workspace for one log. Its tabs are URL-backed, so any view — a filtered event list, a variant, an activity — is a shareable link.

## Process page layout

The breadcrumb carries the name and the Overview tab opens with the stat strip (format, cases, events, variants, date range, import time); an OCEL log is badged object-centric and shows its object types, objects, events and activities instead. The data tabs — Events, Variants, Activities (or Objects/Events/Relationships on an OCEL log) — stay disabled until the log is `ready`; Overview and Settings are always available. Banners appear for a mapping that needs review, an import in progress, and a failure.

| Tab | Contents |
| --- | --- |
| Overview | Stat strip, then the module grid with search; disabled cards state their reason. |
| Events | Virtualised event table with search, per-column filters, sorting, and edit mode. |
| Variants | Aggregated variants: cases, average duration, share of cases, last seen. |
| Activities | Activity list with event counts and editable display names. |
| Settings | Everything in [log settings](working-with-logs.html#log-settings). |

OCEL logs swap the middle tabs for **Objects**, **Events**, and **Relationships**, driven by the log's own Parquet schema.

## Events tab

| Control | Behaviour |
| --- | --- |
| Cross-column search | Debounced 300 ms. |
| Missing-values switch | Shows only rows with empty cells. |
| Column filters | Operators per column type — string: `contains`, `equals`, `is_null`, `is_not_null`; numeric, duration, and datetime: `equals`, `gte`, `lte`, `is_null`, `is_not_null`; enum and boolean: `equals`, `is_null`, `is_not_null`. |
| Apply / Restore | Commits the filter to the log (re-running modules), or restores the unfiltered view. |
| Case chip | Arriving with `?case_id=` restricts the table to that case. |
| Paging | 25, 50, 100, or 200 rows. |

## Variants and activities

The variants tab filters by activity and minimum case count, sorts by cases, duration, or recency, and shows each variant's share of all cases. Opening a variant gives its sequence, a duration histogram, attribute breakdowns, and the list of its cases. The activities tab lists each activity with its event count and lets you set a display name used across the app.

**Download CSV** on either tab saves every row that matches the current filter, not only the page you see. Values are raw, for use in a script: durations in seconds, shares as fractions, dates in ISO format, a variant's activities as a JSON list. Table cards on dashboards have the same download below the table, and every graph has **Download as image** in its toolbar.

## Cross-module navigation

Wherever a module renders an activity or a variant, the label links into the matching view, carrying the standard drill parameters (`activity`, `case`, `variant`, `object_type`, `ts_from`/`ts_to`, `view`, `metric`; `from`/`to` name the two ends of a graph edge). That is what makes a chart a starting point rather than an endpoint.

# Modules

Modules are the platform's capabilities. The **Module Settings** page in the sidebar manages which ones your account has.

## Module library

| Element | Detail |
| --- | --- |
| Search | Filters by name, description, and keywords, over your modules and the ones you can add. |
| Row | Name, version, description, a *Configure* link, and the enable switch. Modules are grouped under category headings. |
| Enable switch | Turns the module on or off for your account; disabled modules disappear from grids and dashboards. |
| Configure | Opens the module's page with its settings form. |
| Restore defaults | Re-adds the default modules you removed. |
| Add modules | The modules you do not have: ones that ship with the platform and uploads an administrator approved. *Add* puts one into your account only. |
| Install a module | Upload an archive — `.zip`, `.tar`, `.tar.gz`, or `.tgz`. |

Installation runs as a job: unpack, validate, scan the code, install its dependencies, start it once. A failed install names the reason and leaves the earlier version in place. No restart is needed. If import is turned off on your platform, the page explains the alternatives.

A module you uploaded carries an *Uploaded* badge and is private to you. The **Uploaded module** card on its page shows the status (*Private*, *Review requested*, *Approved* or *Not approved*), the scan report and *Ask for review*: an administrator reads the code and decides. After the approval every account can add the module under *Add modules*. If you upload a new version then, it waits for its own review, and the approved version keeps running for everyone until it is decided.

An uploaded module always runs in a sandbox, also after the approval: it has no network and sees only the event log it is opened with. This works for Python modules on case-centric logs whose page is a `layout.json`.

*Reviewed* means an administrator checked that the module is safe to run. It says nothing about its results.

## Where a result comes from

The last line of a module page names the module version that computed the stored result, the time, and the state of your log's data (its *data revision*, which goes up with every import, edit, and committed filter). Dashboard cards show the same under ⓘ. If the module or the log changed since, the line says so. *Cite this result* shows how the result was produced: module and library versions, the module's analysis settings, the filter, the checksum (SHA-256) of the uploaded file, and the literature behind the method. *Copy text* is for a report, *Download JSON* for whoever repeats the analysis. The name of the log and the values of the filter are left out unless you tick them. Choices made on the page itself, such as a selected algorithm, are not recorded, and the text says so. MATE does not archive the log either; use a published dataset if others must be able to repeat the analysis.

## Feedback on a module

*Send feedback*, next to the origin, sends a short text about the module. The dialog lists everything that is sent before you send it. The person who uploaded the module sees your text, the module version, whether a filter was active, and the day, but not who you are. Administrators also see your account. Do not enter names, case numbers, or figures from your log. Nobody can reply there, and feedback is deleted after 365 days. If you uploaded a module, you read its feedback on the module's page.

Some modules evaluate individual resources, for example `actor_performance`. MATE says so on the module: if the resources are people, clarify first whether you may do that.

The module detail page shows an About popover (description, longer *about*, cited works, artifacts), the *Provides*/*Consumes* lists, the configuration forms, a live tail of that module's log lines, and the *Uninstall* action in its danger zone.

## Module settings

A module's settings belong either to your account or to the event log.

| Setting | Where | Applies to |
| --- | --- | --- |
| Of your account (layout options, connections, keys) | **Module Settings** → the module → **Configuration** | You, on every log. |
| Of the event log (thresholds, window counts), as a default | The same card, under **Dataset defaults** | Every log of yours without its own value. |
| Of the event log, for one log | The log's **Settings** tab → **Module settings** | That log. Only its owner can change it. |

When an administrator controls a module's configuration, both places are read-only.

## How to use

Every module ships a guide: when to use it, what it needs, every setting, how to read each view, its limits and its method. On a module page (and on the module's detail page) the **How to use** button in the top bar, beside **MATE AI**, opens it in a panel that stays next to the page, so you can read it while you work. The panel shares that column with MATE AI (opening one closes the other), follows you from one module to the next, and closes on pages that have no guide. The same text is published here under *Module guides*, one page per bundled module.

A module installed before guides became compulsory may have none; it works as before and simply shows no button.

## Availability

A module is offered for a log only when all of these hold:

- the log model matches (`case_centric` or `object_centric`),
- every column in `required_columns` exists,
- `min_events` and `min_cases` are met,
- every module in `requirements.modules` is installed for your account,
- the module is enabled for your account.

A missing `optional_modules` entry does not block it; the card is marked **Limited** and the module is expected to degrade gracefully.

## Bundled modules

Each module name links to its guide, the same text the app shows behind the module page's **How to use** button.

| Module | Id | Category | Needs | Produces |
| --- | --- | --- | --- | --- |
| [Discovery](guide-discovery.html) | `discovery` | foundation | `case_id`, `activity`, `timestamp`; ≥50 events, ≥2 cases | DFG, Petri nets, process tree, heuristics net, BPMN; 4 outputs + 3 widgets |
| [Performance](guide-performance.html) | `performance` | foundation | case, activity, timestamp; ≥100 events, ≥5 cases | Throughput, cycle times (average, median, P90), slowest steps; 5 outputs + 3 widgets |
| [Object-Centric Discovery](guide-ocel-discovery.html) | `ocel_discovery` | foundation | object-centric log | OC-DFG, object-centric Petri net, per-type summaries; 5 outputs + 4 widgets |
| [Performance Metrics (Java)](guide-performance-java.html) | `performance_java` | foundation | case, activity, timestamp; ≥10 events; a JRE | Timing metrics computed in Java; 3 outputs |
| [Complexity](guide-complexity.html) | `complexity` | advanced | ≥50 events, ≥2 cases | Entropy, Lempel-Ziv, affinity, structure, Pentland metrics; 1 output + 2 widgets |
| [Complexity V2](guide-complexity-v2.html) | `complexity_v2` | advanced | ≥50 events, ≥2 cases | A 28-metric suite plus a transition-probability matrix; 1 output + 2 widgets |
| [Complexity Over Time](guide-complexity-over-time.html) | `complexity_over_time` | advanced | ≥50 events, ≥2 cases | Complexity metrics per time slice; 1 widget |
| [Complexity V2 Over Time](guide-complexity-v2-over-time.html) | `complexity_v2_over_time` | advanced | ≥50 events, ≥2 cases | The 28-metric suite per time slice; 1 widget |
| [Conformance Checking](guide-conformance.html) | `conformance` | advanced | a reference BPMN; ≥50 events, ≥2 cases | Fitness, precision, ranked deviations; 2 outputs + 2 widgets |
| [CV4CDD - Concept Drift Detection](guide-cv4cdd.html) | `cv4cdd` | advanced | ≥200 events, ≥20 cases, model upload | CNN-based concept-drift detections; 1 output + 1 widget |
| [Concept Drift Explainer](guide-concept-drift-explainer.html) | `concept_drift_explainer` | advanced | `cv4cdd`; ≥200 events, ≥20 cases; OpenAI + Pinecone | Ranked, citation-backed explanations for each drift; 1 output + 1 widget |
| [Log Evolution](guide-log-evolution.html) | `log_evolution` | advanced | case, activity, timestamp; ≥50 events, ≥2 cases | Arrivals vs completions, WIP, activity mix, dotted chart; 2 outputs + 4 widgets |
| [Performance Over Time](guide-performance-over-time.html) | `performance_over_time` | advanced | case, activity, timestamp; ≥50 events, ≥2 cases | Performance KPIs per time slice; 1 widget |
| [Temporal Mapper](guide-temporal-mapper.html) | `temporal_mapper` | advanced | case, activity, timestamp; ≥50 events, ≥2 cases | States of similar calendar periods, their directed transitions, a time-to-time distance heatmap |
| [Actor Performance](guide-actor-performance.html) | `actor_performance` | advanced | `resource`; ≥100 events, ≥5 cases; Neo4j sidecar | Waiting-time decomposition per actor behaviour |
| [AgentSimulator](guide-agentsimulator.html) | `agentsimulator` | advanced | case, activity, timestamp, `resource`; ≥200 events, ≥20 cases | Agent-based simulation plus a fidelity score; 3 widgets |
| [Pcomp](guide-pcomp.html) | `pcomp` | comparison | two logs; ≥50 events, ≥2 cases | Two-sample hypothesis test on Earth Mover's Distance |
| [Process Comparison](guide-process-comparison.html) | `process_comparison` | comparison | two logs; ≥50 events, ≥2 cases | Side-by-side DFG diff, variant differences, EMD similarity |
| [Activity summary](guide-activity-summary.html) | `activity_summary` | other | case, activity, timestamp | Events and cases per activity; 1 output |
| [ProM Bridge](guide-prom-bridge.html) | `prom_bridge` | other | case-centric log; the ProM engine | Runs ProM plugins on the log |
| [Ocelescope Bridge](guide-ocelescope-bridge.html) | `ocelescope_bridge` | other | object-centric log | Installs Ocelescope plugins; each one becomes a module of its own |

Three modules have notable behaviour: **Discovery** can derive Petri nets (Alpha, Alpha+, Inductive, ILP, IMF), process trees, heuristics nets, and BPMN, and publishes its models as outputs other modules can render. **Performance** declares an optional dependency on Discovery: without it, the module is marked **Limited**. **Concept Drift Explainer** is the reference for a module with an external dependency chain and an `ai_models` block that renders its own model pickers.

## Ownership

Module ownership is per account and reference-counted: uninstalling removes *your* install, and shared artifacts (virtual environment, bundle, caches) are deleted when the last owner leaves. **Restore defaults** on the **Module Settings** page re-adds the default modules you removed. Uploaded modules live in `data/uploaded_modules/`, never in the repository's `modules/` tree. Operators can withhold a module from new accounts, or change what new accounts get, on *Admin → Modules*; existing owners keep their install.

# Jobs and the interface

Every long operation is a job, and the interface reports them consistently.

## Where jobs appear

| Surface | Where | What it gives you |
| --- | --- | --- |
| Toasts | Bottom-right | One per lifecycle event; failures stay until dismissed and offer *Details*. Rapid sequences collapse. |
| Dock | Bottom-left pill | Active count and the top job's progress; hover expands the three most recent, with per-job cancel. Disappears 30 s after the last job completes. |
| Drawer | The pill, or <kbd>j</kbd> <kbd>j</kbd> | Every job: *All / Running / Queued / Finished*, filter by title or id, cancel all running, pause or resume the queue. |
| Plan checklist | Import groups in the drawer | The modules an import started in the background (the eager ones, or those you had already opened on a re-import): each step as *waiting*, *running*, *skipped*, or *done*, with *Waiting on X* where an ordering edge was declared. |

## Job row fields

| Element | Meaning |
| --- | --- |
| Status | `queued`, `running`, `paused`, `completed`, `failed`, `cancelled`. |
| Progress | A percentage when the module reports fractions or counts; indeterminate otherwise. |
| Rate and ETA | From the last 20 progress samples, or the module's own `eta_seconds` hint. |
| Stall hint | After three minutes without a tick. A hint about the job, not an error. |
| Actions | *Cancel*; *Retry* when the job failed. The job id copies from the details dialog. |

The queue runs `WORKER_CONCURRENCY` jobs in parallel (default `2`, changeable live by an admin) and takes turns between accounts, so one person's long list does not hold up everyone else. Imports have places of their own, with one large file at a time. A job's declared priority orders your own jobs only and is shown in its details; there is no manual reordering. The queue can be paused without interrupting running work, and a job past `JOB_EXECUTION_TIMEOUT_SECONDS` (default 1800) is force-stopped, offload children included.

## Keyboard shortcuts

| Keys | Action |
| --- | --- |
| <kbd>j</kbd> <kbd>j</kbd> | Open the jobs drawer (ignored while typing). |
| <kbd>Enter</kbd> / <kbd>Space</kbd> | Open the focused job's details. |
| <kbd>Esc</kbd> | Close a sheet, dialog, or tour step. |
| <kbd>←</kbd> <kbd>→</kbd> | Move through the product tour. |
| <kbd>cmd</kbd>/<kbd>ctrl</kbd> + <kbd>A</kbd> · <kbd>D</kbd> · <kbd>Delete</kbd> | Select all, duplicate, remove cards (dashboard edit mode). |
| Arrows (+ <kbd>shift</kbd>) | Nudge the selected cards. |

## Interface conventions

| Convention | Meaning |
| --- | --- |
| Colour | Only semantic: good, warning, serious, critical — always with an icon or label, never colour alone. |
| Loading | Skeletons above the fold; a canvas keeps its last result instead of unmounting. |
| Empty and error states | Every list has a designed empty state with the action that fills it, and a designed error state. |
| Motion | `prefers-reduced-motion` disables animation across the app. |

# Dashboards

A dashboard is a canvas of cards from any module, scoped by one filter bar and shareable read-only.

## Creating and editing

:::steps
1. Open **Dashboards** and choose **New dashboard**, **Start from template**, or **Import** a JSON snapshot.
2. Switch to edit mode: the **Cards & data** palette lists widgets modules ship and module outputs the platform renders.
3. Drag a card onto the grid, move it by its body, resize it by its corner.
4. Select a card to open the inspector: title, and the options the card declares.
5. Leave edit mode — changes autosave, there is no save button.
:::

| Control | Behaviour |
| --- | --- |
| Zoom | Buttons, <kbd>cmd</kbd>/<kbd>ctrl</kbd> + wheel, pinch, *Fit*. |
| Selection | Click, shift-click, or drag; arrows nudge. |
| Undo / redo | Toolbar buttons, or <kbd>cmd</kbd>/<kbd>ctrl</kbd> + <kbd>Z</kbd> and <kbd>cmd</kbd>/<kbd>ctrl</kbd> + <kbd>shift</kbd> + <kbd>Z</kbd>. |
| Board filters | Column filters and a time range, applied to every card. |

Card filtering is deliberately not per card: filtering belongs to the board or to the card's own declared options. Sizes are enforced in two units — grid units keep the layout tidy, and the card's declared pixel floors keep it readable.

## Card types

| Kind | Source | When to use it |
| --- | --- | --- |
| Widget | A React component the module ships, declared in `manifest.frontend.widgets` | The visual is the point: a bespoke chart or layout. |
| Output | A typed data output (`table`, `graph`, `kpi`, `tree`, `blob`) the module declares under `outputs:`, rendered by the platform | The result is data: you get the platform's table, graph, or KPI rendering for free. |

## Sharing

| Action | Who | Notes |
| --- | --- | --- |
| Share with a user or a team | Owner | Read-only; recipients find it under *Shared with me*. |
| Revoke | Owner | Immediate. |
| Join a team | Admin-managed | Teams are the sharing unit; without one, the dialog says so. |

A shared board opens read-only: no palette, no inspector, no filters. If the owner filtered it, readers are told that the figures do not cover the full log. **Export** writes a portable JSON snapshot with placements, layout keys, and settings but no dashboard or database ids, so it can be imported into another account or installation.

# MATE AI

The assistant runs in a right-hand panel: context-aware, restricted by a data wall, and configured per account.

| Element | Behaviour |
| --- | --- |
| Context | Attached automatically from the URL: current page, log, and the module open on the page. |
| Starters | Suggested questions that change with context; the strip hides itself once you have asked there. |
| Answers | Streamed over Server-Sent Events, with navigation chips that deep-link into the app. |
| Guidance cards | Per-module and per-process explanations you can generate, refresh, or regenerate; cached with the module's results. |
| No provider | The panel says so and links to *Settings → AI*; the starter chips are disabled. |

## Providers

| Provider | Notes |
| --- | --- |
| Anthropic | Native transport; no embeddings. |
| OpenAI | Also used for embeddings. |
| UniGPT | Institutional gateway; base URL required. |
| Custom | Any OpenAI-compatible endpoint. |

The form takes a key (masked afterwards; leaving it blank keeps the stored key), a base URL where needed, then *Fetch models* to populate the pickers. When an administrator controls the AI configuration, the panel is read-only and says so. Modules can go further: `ai_models` in their manifest renders their own provider and model selectors, and `self_hosted: true` gives a module an isolated key field.

## The data wall

> [!WARNING]
> Neither MATE AI nor the MCP server can read raw event rows. The restriction is structural: the context built for an AI request has its event-log accessors replaced by objects that raise on any access. What reaches a model is aggregates, cached module outputs, and metadata the page already shows.

One switch decides what the chat may use, off by default: *Access process data* enables the process list (which logs exist and their headline figures), activity and variant aggregates (at most 40 activities and the top 15 variants, not for OCEL logs), and the stored module results of the open process. While it is off, the chat explains concepts and modules but has none of your data. A guidance card is a separate request: it sends the module's result to the provider when you generate or refresh it.

# Settings and admin

Settings are per user and stored server-side, so they follow the account across browsers. The **Profile** page holds the account itself.

## Settings tabs

| Tab | Contents |
| --- | --- |
| General | Theme (light/dark/system), back-button behaviour, notification muting, process proficiency, confidential-modules-only filter, storage gauge. |
| Privacy | Usage tracking on or off, with separate switches for changed fields, shortcuts, and mouse movement, and how long records are kept; your records by type, their exports (NDJSON, OCEL 2.0 JSON/SQLite) and deletion; export of all your data and deletion of your account. |
| AI | Provider, key, base URL, model, and prompt fields for [MATE AI](mate-ai.html). |
| API & MCP | MCP endpoint and client snippet, the external-data-access consent, and personal access tokens (name + scopes at creation, secret shown once, revoke). |
| About | Version, restart the product tour, and **Copy diagnostics** — one blob with system facts, versions, module summaries, and recent log lines. |

## Onboarding

The first login starts with the tracking notice: allow usage tracking or not. Everyone answers it once, also accounts that existed before. Then follow a welcome step (experience level), an embedded import form, a step that shows the prepared analysis, and then a seven-step product tour. Completion is per-user server state, resettable from *About*.

## Admin

The `admin` realm role unlocks an **Admin** section. Every page is gated server-side and says so when the role is missing.

| Page | Use it for |
| --- | --- |
| Overview | Platform analytics: new users, logs by status and format, top users, jobs by status and failures, sessions, top pages, activity by hour. |
| Users | Search, per-user ownership detail, account deletion (Mate data plus the Keycloak identity). |
| Teams | Create, rename, delete teams; manage members. |
| Jobs | The whole queue: pause/resume, cancel, retry, force-kill a process tree, live per-job log tail. |
| Modules | Approving or rejecting uploaded modules, per-user installs, defaults, precompute on import, withholding a module from new users. |
| Controls | Platform-wide module configuration, the shared AI configuration, per-module model pins, worker-pool sizing. |
| Event logs | Every log with owner, status, format, and a download of the original upload. |
| System | Live CPU and memory, load by source, running jobs. |
| Data export | The metadata snapshot (download only — it spans all users, so treat it as sensitive) plus a filterable behaviour export with a live preview. |

Anything an administrator sets at platform level wins over a user's own setting; users see a read-only banner naming who controls it.
