# ProM Bridge – developer notes

Runs [ProM 6](https://promtools.org) plugins unchanged on MATE event logs. The
user guide is `HOW_TO_USE.md`.

## How it works

```
panel ──HTTP──▶ module.py (MATE API process)
                  │ writes the log as XES once per session, then passes keys
                  ▼
                ProM engine (server/, Java 8, compose profile "prom", :8095)
                  │ ProM's own PluginManager, headless PluginContext
                  ▼
                ProM packages (server/ivy.xml, from promworkbench/Releases)
```

- **Engine** (`server/src/org/mate/prom/`): boots ProM through `Boot.boot` with
  `ProMClassLoader`, so plugin discovery, annotations and the type registry are
  ProM's own. `Catalog` lists every plugin variant a headless context can run
  and describes its parameters as `input` (log / Petri net, exchanged as
  XES / PNML), `setting` (simple values, classifiers, settings beans with a
  no-arg constructor) or `object` (any type another plugin produces, chained
  within the session). Swing-only plugins and import/export plugins are hidden.
- **Adapters** (`Adapters.java`): plugins whose only variant needs ProM's
  dialog are wrapped in `@Plugin` methods with settings beans. Today: Inductive
  Miner (IM, IMf, IMlc, IMflc) and alignments (PNetReplayer, A* without ILP).
  Add one here when a common plugin is UI-only.
- **Views** (`Views.java`): results become the panel's view JSON: Petri nets
  and other `DirectedGraph`s as `graph`, logs and replay results as `table`,
  `Dot` as `dot` (rendered to SVG by `module.py` when Graphviz is present),
  anything else as text.
- **Sessions**: one per MATE user and log (`ctx.cache["session"]`), held in
  engine memory and dropped after `MATE_PROM_SESSION_IDLE_MINUTES` (120). Runs,
  views and exchange files (≤ 64 MB, base64) live in `ctx.cache`; a result the
  engine lost is re-imported from that file when a later run needs it. A change of the
  log's data starts a new session. Short of heap (above 70 %), the engine drops the
  sessions idle longest before it takes in a new log.
- **Stopping**: every run has its own thread group. A cancel or the time limit asks the
  plugin to stop, interrupts it, and after 10 s ends its busy threads (`Thread.stop`,
  since most ProM plugins never look). `silenceHeuristicsMiner` empties one ProM debug
  method that is cubic in the number of patterns.
- **Security**: the engine binds loopback in host mode and is not published in
  prod. Set `MATE_PROM_TOKEN` on both sides to require the
  `X-Mate-Prom-Token` header; without it every container on the compose network can
  use the engine, including the upload of jars. Where `MATE_PROM_URL` is set, only an
  administrator's own engine URL counts. The engine holds uploaded logs in memory only;
  `isConfidentialSafe: false` because the log leaves the API process.

## Running the engine

Docker: `COMPOSE_PROFILES=prom` in `.env`, then `docker compose up -d prom`.
The first build resolves about 220 MB of ProM packages.

Without Docker (needs a Java 8 runtime, and a JDK for `javac`/Ivy): set
`MATE_PROM_JAVA8=/path/to/java8/bin/java` in `.env` and `make dev` starts the
engine too. By hand:

```bash
JAVA8=/path/to/java8/bin/java modules/prom_bridge/server/run-local.sh
python3 modules/prom_bridge/server/smoke.py [log.xes]   # end-to-end check
```

`run-local.sh` restarts the engine whenever it exits (crash, or `POST /restart`);
in Docker the compose `restart: unless-stopped` policy does the same. Both set
`MATE_PROM_SUPERVISED=1`, which the restart route requires.

Engine environment: `MATE_PROM_PORT` (8095), `MATE_PROM_BIND`,
`MATE_PROM_TOKEN`,
`MATE_PROM_SESSION_IDLE_MINUTES` (120), `MATE_PROM_MAX_OBJECTS_PER_SESSION`
(300), `MATE_PROM_JAVA_OPTS`.

## Adding ProM packages

Add a `<dependency org="prom" name="<Package>" rev="latest" />` to
`server/ivy.xml` (names as in promworkbench/Releases `Packages/`), rebuild,
and check `GET /plugins`. `build.sh` re-resolves only when `ivy.xml` or
`ivysettings.xml` change. Packages that need native lp_solve are left out.

Without a rebuild, administrators upload jars in the panel (**Plugin
packages**): a plugin `.jar`, or a ProM package `.zip` whose jars are all
added. The engine stores them in `MATE_PROM_EXTENSIONS_DIR` (`extensions/`,
a compose volume `prom-extensions`) and `start.sh` puts them on the class path,
so they load at the next start (**Restart engine**, about 10 s). Uploads must
be valid jars with classes and may not shadow a bundled jar. When a start dies
before the server listens, the next start moves the uploaded jars to
`extensions/disabled`, so a broken jar cannot keep the engine down. A jar is
arbitrary code running with every user's data: admin-only, upload only trusted
ones.

## Tests

```bash
uv run --extra dev pytest modules/prom_bridge/tests            # unit tests
MATE_PROM_TEST_URL=http://localhost:8095 uv run --extra dev pytest modules/prom_bridge/tests  # + end to end
```

## Licensing

The bridge code is MIT. ProM and its packages are separate open-source
projects with their own licenses (mostly GPL/LGPL family; check each package
before redistributing an image). They run in their own container, and the
engine code in `server/` links against them.
