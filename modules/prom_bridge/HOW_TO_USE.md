# How to use ProM Bridge

ProM Bridge runs ProM 6 plugins on your event log. ProM is the long-standing process mining toolkit with hundreds of plugins: miners, conformance checkers, social network analyses, model conversions. You pick a plugin, choose its inputs and settings, and see the result as a Petri net, graph, table or diagram in MATE.

## When to use it

- An analysis you need exists as a ProM plugin but not as a MATE module, for example the Heuristics Miner with its Petri net conversion or a ProM social network.
- You want to compare a ProM result with the MATE module that answers the same question on the same log.
- Use the regular MATE modules when one covers your question: they update with filters and edits and offer richer views.

## Before you start

- The module needs a case-centric log with a case ID, an activity and a timestamp.
- The ProM engine must run. It is a separate service next to MATE. If it is not reachable, administrators see how to start it (`COMPOSE_PROFILES=prom`, or `run-local.sh` without Docker); everyone else sees that the engine is not running. The panel opens on its own once the engine answers.

## Settings

The module page has three settings. Most installations leave the first two empty.

| Setting | Default | What it changes |
| --- | --- | --- |
| ProM engine URL | Automatic | Where the engine runs. Empty uses the platform's setting (in Docker `http://prom:8095`), else `http://localhost:8095`. If the platform has a setting, only an administrator's own URL is used. |
| Access token | Automatic | Needed only when the engine was started with a token. |
| Run time limit (minutes) | 25 | A plugin run that takes longer is stopped and marked as failed. MATE itself ends every job after 30 minutes unless the operator set another limit, so a higher value alone does not give a run more time. |

Every plugin brings its own inputs and settings, shown in the **Run a ProM plugin** card:

| Setting | Default | What it changes |
| --- | --- | --- |
| **Plugin** | The first plugin that runs on the log alone (Inductive Miner) | Opens a searchable list; type part of a name, package or keyword. Plugins are grouped: **Recommended** (MATE adapters for the Inductive Miner and alignments), Discovery, Conformance, Organisational, Event log, Model conversion, Other. |
| **Variant** | The first variant that works on this log or a Petri net | Shown when ProM offers the plugin in several forms: for other net types (reset or inhibitor nets), with extra inputs, or as different algorithms (Alpha classic, Alpha plus, …). Variants that need results you do not have yet are marked. |
| Event log inputs | This event log | **This event log**, or an event log an earlier run returned. |
| Model and other inputs | The newest fitting result | An earlier result of the right type, for example a Petri net for alignments or a heuristics net for its conversion. A **Marking** input takes the initial marking of a Petri net result. If none exists yet, the field names the type to produce first. |
| Plugin settings | ProM's defaults | Choices, numbers, switches and text fields the plugin defines. **Classifier** chooses how events are grouped: by activity name, by activity and lifecycle, or by resource. |

**Run** stays disabled until every input is chosen; the list below it names what is missing.

## Reading the results

### The run list

**Runs** lists every run, newest first, with its status (Waiting, Running, Done or Failed), duration and age. Click a run to see its result. While it runs, **Stop** ends it, and you can leave the page: the run goes on. **Run again** repeats a run with the same inputs and settings. The bin icon deletes a run after you confirm. The 50 most recent runs per log are kept.

### Petri nets and graphs

Petri nets appear on a canvas you can zoom, pan and enter in fullscreen. Places are circles with a dot for an initial token and a double ring for a final place; invisible transitions are black bars. Other ProM graphs (heuristics nets, social networks, transition systems) use the same canvas.

### Tables and text

Tables sort by a click on a column heading and show up to 100 rows per page (**Previous** / **Next**). An event log result is summarised as a table of activities with their event and case counts. Alignments show one row per group of traces with fitness and moves, and the overall fitness above the table. Analysis results are shown as ProM's text, for example `Net is live: False`. Intermediate ProM objects without a text form say so; they exist to be passed on.

### Chaining plugins

Many ProM plugins do not show anything themselves: they convert, filter or prepare an object for the next plugin. Below every result, **Continue with this result** (or **Intermediate ProM result - process it further**) lists the plugins that take it as an input. Picking one selects it in the **Run a ProM plugin** card with this result already filled in; check the other inputs and settings, then **Run**.

### Downloads

Event logs download as **XES** and Petri nets as **PNML**, so you can open them in ProM or import a log into MATE again.

### Failed runs

A failed run shows ProM's error message or why it was stopped. **Technical details** shows the full Java error report.

## Tips and limits

- Results build on each other: mine a heuristics net, then continue with **Convert Heuristics net into Petri net**, then with **Conformance checking with alignments** or **Analyze Liveness**.
- The engine keeps intermediate results only for a while (2 hours idle by default) and loses them on a restart. Petri nets and event logs are re-sent automatically; for other result types run the producing plugin again.
- Results belong to the log. When the log's data changes, they are cleared, like every module's results. An update of ProM Bridge keeps them.
- A graph with more than 400 nodes or 1,000 edges is drawn as one image; zoom in to read it. One that cannot be laid out within a minute is shown as tables. One with more than 3,000 nodes is not drawn: the result says that it has too many nodes to draw. A Petri net of that size can still be downloaded as **PNML**.
- Results above 64 MB, and Petri nets whose file takes longer than a minute to write, are kept without a download.
- Alignments are the slowest step: their time grows with the number of different traces and with the freedom of the model. On a log with thousands of different traces, filter the log first.
- Plugins that only have a ProM dialog and no MATE adapter are not listed.
- Administrators can add plugins that are not built in: under **Plugin packages (administrators)**, click **Upload .jar / .zip** for a plugin `.jar` or a ProM package `.zip`, then click **Restart engine**. The new plugins appear in the list once it is back, usually in less than a minute. A restart ends running ProM jobs; results stay.
- If the engine stops, it starts again by itself. The page shows a notice meanwhile and reconnects.
- The log is sent to the ProM engine service, so the module is not marked as safe for confidential logs.

## Method

The bridge loads ProM 6 with its own plugin manager and calls each plugin as ProM does, with a headless plugin context. Logs and Petri nets travel as XES and PNML; other results stay in the engine and can be passed to later plugins. ProM is developed by the process mining community around Eindhoven University of Technology and RWTH Aachen University (van Dongen et al., 2005); the approach follows ProM4Py (Kaemmerling, Goulart Rocha, van der Aalst, 2024). Each plugin cites its own method in ProM.
