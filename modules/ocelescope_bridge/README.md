# Ocelescope Bridge – developer notes

Runs [Ocelescope](https://www.ocelescope.org) plugins unchanged on MATE's
object-centric logs. The user guide is `HOW_TO_USE.md`.

## How it works

```
panel ──HTTP──▶ module.py (MATE API process)
                  │ exports the log's 4 OCEL tables as parquet
                  ▼
                runner/.venv/bin/python -I runner/run.py <cmd> req.json res.json
                  │ Python 3.13 + ocelescope[plugin] (runner/requirements.txt)
                  ▼
                plugin package (plugins/*.zip or folders)
```

- `module.py` never imports `ocelescope` or plugin code. Ocelescope pins
  pm4py, duckdb, polars and pandas versions of its own, and plugins are
  third-party code; a separate interpreter keeps both away from the platform.
  The runner gets a minimal environment, but it is no sandbox: it runs as the API's
  user, with its files (every account's logs), its network and, through `/proc`, its
  environment. Install only plugins whose code somebody has read.
- `runner/run.py` mirrors Ocelescope's own backend: plugin discovery (package
  folder with `__init__.py`, optional `wheels/`), `Plugin.method_map()`,
  `configuration_input(**config)`, resource loading by schema hash, and
  `COMPUTED_SELECTION` providers. Results are translated into the view kinds
  the panel draws (`graph`, `table`, `plotly`, `svg`, `dot`, `json`).
- Every installed plugin is a MATE module: `OcelescopeBridge.submodules()`
  returns one `PluginModule` per plugin (id
  `ocelescope_bridge_<class name>`, shortened with a hash beyond 64 characters), and `ctx.refresh_submodules()` after
  an install, a removal or the setup loads and unloads them. `GET /plugins`
  does the same when the plugin folder was changed by hand. The plugin's
  class name is the identity: the `.zip` name changes with the version, and the
  package folder is often still the template's. The newer of two versions wins. The panel bundle is shared: `panel/index.tsx` shows the
  management page for the bridge and the workspace for a plugin.
- What the plugins say about themselves is kept in `plugins/.described.json`,
  so a restart does not import them all again.
- All plugin modules share the bridge's result cache, which is what lets a
  method take another plugin's result as input.
- Runs, their views and their output files are stored in `ctx.cache`,
  so a log's data change clears them and resource chaining works across runs.
- `runner/constraints.txt` pins every package of a new runtime. Its comment says how to
  update it. A change of `requirements.txt` makes the installed runtime outdated: the
  plugin modules are gone until an administrator runs *Set up runtime* again.
- Every call starts an interpreter, and importing Ocelescope (mostly pm4py) takes about
  4 s and 280 MB. Choice lists are therefore kept in `ctx.cache`, at most two are
  computed at once, and runs wait in the job queue.
- The runner ends when the API dies, holds a lock on its plugin's unpacked files so that
  an update leaves them alone, and is the first process Linux kills when memory runs out.
- The runtime is built by the `POST /setup` job with `uv` (needs network
  access to fetch Python 3.13 and the packages; in Docker, uv's Pythons live
  in `UV_PYTHON_INSTALL_DIR=/app/data/uv-python`, so the venv survives
  container rebuilds).
- Administration (`ctx.is_admin`, the platform's `admin` realm role): setting
  up the runtime, `POST /plugins` (upload a `.zip`; size, zip structure and
  paths are checked, and a plugin that does not load is rolled back) and
  `DELETE /plugins/{name}`. Everyone else can only run installed plugins.
- A run is killed with its whole process group on timeout (module setting
  *Run time limit*, on the bridge for all plugins or per plugin) or job cancel. Memory is bounded by the container's limit.
- Graphviz (`dot`, in the API image) renders `DotVis` results to SVG.

## Known upstream issues (ocelescope 0.13.0)

- `OCEL.write` calls `r4pm.bindings.read_consolidated_ocel_from_duckdb`, which
  r4pm-full 0.7.1 (the pinned version) lacks. OCEL outputs are written with
  `pm4py.write_ocel2_sqlite` instead.
- `OCEL.from_pm4py` fails on pm4py's default empty `object_changes` (untyped
  timestamp column); the runner always passes a typed frame.
- Plugins built against older Ocelescope versions may use renamed classes in
  `visualize()` (e.g. the token-based replay result of pm4py-discovery 1.0.6 uses `Table`
  where 0.13 expects `TableViz`); the bridge shows that output's error and
  keeps the result downloadable.

## Verification

`tests/` runs the real runner against `tests/fixtures/plugins/bridge_probe`
(resource chaining, list inputs, computed selections with dependencies, OCEL
output re-imported by MATE's own OCEL parser, plugin errors, validation).
The tests skip when the runtime is not installed.

Checked by hand against the official plugins OCIM (Object-Centric Inductive
Miner), pm4py-discovery and OCEL Analysis on the Order Management OCEL 2.0 log
(21,008 events, 10,840 objects): every method runs and renders.

## Licensing

The bridge is MIT and contains no Ocelescope code; it installs the
`ocelescope` package into its own environment at runtime. The Ocelescope
repository is licensed AGPL-3.0, and pm4py (also used by MATE itself) is
AGPL-3.0 as well – check what that means for your deployment.
