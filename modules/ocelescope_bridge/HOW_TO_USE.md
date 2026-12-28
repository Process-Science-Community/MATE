# How to use Ocelescope Bridge

Ocelescope Bridge runs Ocelescope plugins on your object-centric log. Ocelescope is a web framework for object-centric event logs whose analyses ship as plugins, for example object-centric discovery, conformance checks or attribute charts. Each installed plugin becomes a MATE module with its own tile, page and settings; this module is where administrators add and remove them.

## When to use it

- An analysis you need exists as an Ocelescope plugin but not as a MATE module, for example the Object-Centric Inductive Miner.
- You want to compare an Ocelescope method with the MATE module that answers the same question on the same log.
- Use the regular MATE modules when one covers your question: they are faster, update with filters and edits, and offer richer views. Object-Centric Discovery covers OC-DFGs and object-centric Petri nets.

## Before you start

- The module needs an object-centric (OCEL) log with at least 1 event. On a case-centric log it shows an **Unavailable** badge.
- An administrator sets it up once: the first time, the panel shows administrators **Set up runtime**, which downloads Python 3.13 and the Ocelescope library into a separate environment (about 800 MB, a few minutes). The progress is shown again after a reload. Everyone else sees that the runtime is not set up yet.
- An administrator installs the plugins. The **Installed plugins** card, shown to administrators only, has **Install plugin (.zip)** for a plugin's `.zip` (from its releases, or built with `ocelescope build`) and a bin icon per plugin to remove it. A plugin that does not load is refused with the reason. An installed plugin appears for everyone as a module of its own; removing it takes the module away. Other users cannot install plugins, because a plugin is code that runs on the server.

## Settings

Ocelescope Bridge and every plugin module have the same module setting:

| Setting | Default | What it changes |
| --- | --- | --- |
| Run time limit (minutes) | 30 | A plugin run that takes longer is stopped and marked as failed. The value you save on Ocelescope Bridge applies to all your plugins; one saved on a plugin applies to that plugin only. |

Every plugin method brings its own settings, shown in the **Run a method** card on the plugin's page once you choose the **Method**:

| Setting | Default | What it changes |
| --- | --- | --- |
| Method | The plugin's first method | Which method of the plugin runs. |
| Object type and activity lists | The most frequent values, as the plugin asks | Which object types or activities the method uses. **All** and **None** select everything or nothing. |
| Earlier results | None | Methods that build on another method's result list your earlier results of the right type, from any plugin. |
| Method settings | The plugin's defaults | Sliders, choices, numbers and text fields the plugin defines. A field the form cannot draw is a JSON field. |

**Run** stays disabled until every required setting is filled in; the list below it names what is missing.

## Reading the results

### Plugin modules

This page lists the installed plugins with their version and methods. Choose one to open its module. A plugin that could not be loaded is named with the reason. If two versions of a plugin are installed, the newer one is used and the older one is named here. Everything below is on a plugin's own page.

### The run list

Runs are listed above the result, newest first, with status, duration and age. **Stop** ends a run, **Run again** repeats it with the same inputs and settings, and the bin icon deletes it after you confirm. A run you stop, or that a server restart interrupts, counts as failed. The 50 most recent runs per log are kept, across all plugins.

### Graphs

Process models, process trees and directly-follows graphs appear on a canvas you can zoom, pan and enter in fullscreen. Petri net places are circles, with a dot for an initial token and a double ring for a final place; silent transitions are thin dark bars. In object-centric nets each object type has its own colour, and thick arcs are variable arcs. A graph with more than 400 nodes or 1,000 edges is drawn as one image; zoom in to read it. One that cannot be laid out within a minute is shown as tables.

### Tables, charts and images

Tables sort by a click on a column heading and show up to 100 rows per page (**Previous** / **Next**). Charts with more than 2,000 points show an even selection and say so. Bar, line, scatter, histogram and pie charts are drawn in MATE; another chart type is shown as its data. Images a plugin draws itself appear as they are; Graphviz diagrams are drawn on the server.

### Event logs and downloads

When a method returns an event log, the card names its number of events and objects. **OCEL 2.0** downloads it as an SQLite file, which you can import as a new log. **Download** saves any other result in Ocelescope's own file format.

### Failed runs

A failed run shows the reason. When a setting does not fit, it names the field and what is wrong, for example `Top: should be less than or equal to 50`; otherwise it is the plugin's error message. **Technical details** shows the full error report, which helps the plugin's authors.

## Tips and limits

- Each run starts the plugin in its own process and hands it the log, which adds a few seconds before the method itself runs. Choice lists the plugin computes (for example the activities of a chosen object type) take a few seconds the first time; the same list appears at once when you need it again.
- Results belong to the log. When the log's data changes (reimport, a committed filter, an edit), they are cleared, like every module's results. An update of Ocelescope Bridge keeps them.
- MATE keeps each object's first attribute values, not their later changes. Plugins that analyse how object attributes change over time see only the first value.
- A plugin written for an older Ocelescope version can fail on part of its output, for example PM4PY Discovery 1.0.6 with **Enable Token Based Replay** on. The card then shows the error for that output, and the result can still be downloaded.
- Results above 64 MB are shown but not kept for downloads or as input for other methods.
- Plugins are third-party code. Whether one sends data to an outside service depends on the plugin, so check a plugin before using it on confidential logs.

## Method

The bridge hands the log's events, objects and relations to the plugin in Ocelescope's own OCEL format and calls the chosen method exactly as Ocelescope would, with the same settings model and the same chaining of results. It then translates the result's Ocelescope visualization into MATE's views. Ocelescope is developed by the Process and Data Science group at RWTH Aachen University; each plugin cites its own method.
