# 06 — Images + CI (full HA)

Track: container images, the module build path, and the zivgitlab → Harbor pipeline.
Scope is **full HA** (D1, D10–D12): api ≥ 2 replicas with RollingUpdate, a worker Deployment that
scales to ≥ 2, Patroni PG16 holding both DBs (`mate`, `keycloak`), 2 Keycloak replicas, and
`STORAGE_MODE=s3`. Every image in this spec has to run under Gatekeeper `hardened_default`:
non-root, `drop: [ALL]`, `readOnlyRootFilesystem: true` (applied silently, so violations show up
as runtime failures and are never rejected at admission), and per-container limits of cpu ≤ 8 and
memory ≤ 32Gi.

Registry: `harbor.uni-muenster.de/mate/<image>`. CI: `.gitlab-ci.yml` on the zivgitlab pull mirror
`wi/MATE` (D2), using instance runners with dind (`vcpu:8`/`ram:16gb` and `vcpu:4`/`ram:8gb`).

---

## 1. Goal & non-goals

### Goals
1. **Immutable api/worker image.** Every bundled module's venv, the JVM jar check and the panel
   bundles (`.dist/`) are built at CI time and baked in. At runtime the image never writes under
   `/app` and never runs `uv`.
2. **Prebuilt runtime mode** (`MODULES_PREBUILT=true`). Materialising a module only verifies it.
   A mismatch fails the pod's startup. It never triggers a rebuild, so a broken image never
   becomes Ready, and a RollingUpdate with `maxUnavailable: 0` stalls while the old pods keep
   serving.
3. **Hardened images for every component**, each with a documented mount, port, env and uid
   contract (§4.2):

   | Image | Built from | Notes |
   |---|---|---|
   | `api` | Python 3.12 multi-stage | same image runs the api and worker roles; tini |
   | `web` | Next standalone | non-root |
   | `keycloak` | Keycloak 26, optimized | `kc.sh build`, theme baked, clustering for 2 replicas |
   | `kc-tools` | kcadm + realm scripts | runs the config Jobs |
   | `landing` | nginx-unprivileged | |
   | `patroni` | Patroni + PG16 + WAL-G | |
   | `ops` | pg_dump 16, WAL-G, age, rclone, kubectl; backup, verify, restore drill, staging refresh, cutover scripts | same Dockerfile as `patroni` (target `ops`) |
   | `neo4j` | Neo4j with APOC baked | for `actor_performance` |

4. **A read-only smoke test for every image** in CI, run under the same constraints the cluster
   enforces (`--read-only --user <uid>:<gid> --cap-drop ALL --security-opt no-new-privileges`, tmpfs
   only where the manifests mount emptyDirs).
5. **HA-specific image tests:**
   - two Keycloak containers form one cluster;
   - a two-member Patroni cluster fails over, and WAL-G push and fetch round-trip against MinIO.
6. **`.gitlab-ci.yml`**:
   - builds content-addressed images, so an unchanged image is not rebuilt, does not get a new
     digest and does not restart pods;
   - runs the Trivy scan and the smoke tests, then pushes to Harbor;
   - optionally signs with cosign;
   - promotes by opening a GitHub PR on `main` that changes only image digests in
     `deploy/components/images/kustomization.yaml` (staging); prod is promoted by a PR `main → deploy/prod`
     (spec 07 §3.11).
7. **Mixed-version safety at the image level:**
   - the panel ETag is computed from content;
   - `runtime-externals.json` may only grow (removals need a deprecation step);
   - Keycloak `update-compatibility` is checked before every Keycloak rollout.

### Non-goals (owned elsewhere)
- Job queue, leases and the worker role logic. The image only provides the entry points; the jobs
  track (`MATE_ROLE` and the worker command) owns those.
- The bus, the `bus_events` table, sessions, MCP state, rate limits, advisory-lock leader election
  and the Alembic advisory lock (DB, bus and web tracks).
- Kustomize manifests, NetworkPolicies, the Patroni StatefulSet, its RBAC and Services, the ArgoCD
  Applications and the migrate Job manifest (spec 07: ArgoCD Sync hook, wave 0). This spec defines the image contracts
  those manifests must satisfy.
- S3 cache coherence (storage track).
- The web session store, the static-asset union consumption logic and the AI-stream error frames
  (web track). This track's web CI job fills `apps/web/.static-carry/` from the deployed staging and prod
  web digests (spec 05 §3.8); there is no `PREV_WEB_IMAGE` build arg.
- D16, upload hardening (uploads in a Job, scanning, iframe panels). Uploads stay off in k8s
  (`MODULE_UPLOAD_ENABLED=false`).
- Per-module dependency lockfiles. Until they land, `UV_EXCLUDE_NEWER` and the pinned pcomp SHA
  give the same rebuild reproducibility; a follow-up is listed in §7.

---

## 2. Current behaviour (file:line evidence)

### api image (`apps/api/Dockerfile`)
- Single stage on `python:3.12-slim`. It apt-installs git, curl, gnupg and the PGDG
  `postgresql-client-16` (`Dockerfile:20-28`).
- uv comes from `ghcr.io/astral-sh/uv:0.5`, a floating minor version (`:31`). The JRE is copied
  from `eclipse-temurin:21-jre-jammy` (`:37`).
- `uv sync --frozen --no-dev` (`:62`). There is **no `USER`**, so it runs as root.
- It bakes `ENV DATABASE_URL=sqlite…` (`:64-66`).
- **CMD runs Alembic on every start** (`:78`):
  `alembic … upgrade head && exec mate-api`. With N replicas this means concurrent migrations
  with no lock.
- No modules are copied in. Compose bind-mounts `./modules:/app/modules` read-write
  (`docker-compose.yml:98`, `docker-compose.prod.yml:194`) and `./data` (`:95`, `:193`).
- `init: true` in compose supplies a PID-1 reaper (`docker-compose.yml:92`).

### Module venvs are built at boot, inside the module tree
- `ModuleLoader.load_all` → `runtime_for(d.manifest).materialize(...)` (`loader.py:670`). Hot
  reload and upload use `load_one` → `materialize` (`loader.py:779`). A failure is caught and
  recorded in `load_errors`; the module is skipped and nothing crashes (`loader.py:675-685`).
- `PythonRuntime.materialize` delegates to `installer.install_module`
  (`runtimes/python.py:28-32`).
- `install_module` (`installer.py:155-278`):
  - **Skip check** (`:201-223`): the hash file `<folder>/.installed-hash` must equal
    `manifest.dependencies_hash()`, plus `:<major.minor>` for in_process, and
    `site-packages`/`bin/python3` must exist. For subprocess modules `mate/sdk` must also be
    present.
  - **Otherwise it writes into the module folder:**
    1. a synthesised `pyproject.toml` (`:227`);
    2. `rmtree(.venv)` (`:232`);
    3. `uv venv --python <sys.executable | requires-python spec>` (`:242`);
    4. `uv pip install <folder>` (`:249`);
    5. for subprocess modules, the SDK as well (`:262`);
    6. `.installed-hash` (`:268`).
  - in_process venvs are pinned to `sys.executable` (`:194`). Subprocess venvs pass the
    requires-python spec, so uv may **download a managed CPython** into
    `UV_PYTHON_INSTALL_DIR=/app/data/uv-python` (`docker-compose.yml:133`).
- `JvmRuntime.materialize` only validates (JRE version, the jar inside the folder, `Main-Class`),
  but it **writes `.installed-hash`** (`runtimes/jvm.py:52,95`).
- Callers of the installer contract:
  - `loader.load_all` (`loader.py:670`) and `loader.load_one` (`loader.py:779`), which in turn is
    reached from `install_jobs.py:105` (upload) and `hot_reload.py` (dev only);
  - `uninstall.py:49` → `remove_module_artifacts`, which only touches `uploaded_modules_dir`
    (`uninstall.py:45-50`).
- `.dockerignore` already excludes `modules/*/.venv`, `.dist`, `.installed-hash` and `uv.lock`.

### Module inventory (17 bundled modules, `modules/*/manifest.yaml`)

| Kind | Modules | Build cost |
|---|---|---|
| in_process, no private deps (no venv) | complexity, complexity_over_time, complexity_v2, complexity_v2_over_time, conformance, log_evolution, ocel_discovery, performance, performance_over_time, process_comparison, temporal_mapper | none |
| in_process with venv | cv4cdd (`tensorflow>=2.18,<2.21`, `manifest.yaml:75`), discovery (`ortools`, `:69`), concept_drift_explainer (langchain, openai, tiktoken, nltk…), pcomp (`pcomp @ git+https://github.com/cpitsch/pcomp.git`, **unpinned HEAD**, `manifest.yaml:53`) | heavy |
| subprocess venv | agentsimulator (exact pins), actor_performance (`promg==1.0.10`, `neo4j<6`, `manifest.yaml:71-78`) | heavy |
| JVM | performance_java (committed fat jar `modules/performance_java/dist/performance-metrics-all.jar`, 2.2 MB) | none |

### Panel bundles
- The web runner installs an **unlocked** bundler with inline `^` ranges (`apps/web/Dockerfile:62-66`).
- At container start it runs `node bundle-modules.mjs; node server.js` (`:77`). That writes
  `modules/<id>/.dist/` into the bind mount it shares with the api.
- The api serves `.dist` from the loaded module folder (`routes/modules.py:675-722`) with an
  **mtime+size ETag** (`:710-711`).
- In non-watch mode the bundler already sets `process.exitCode = 1` on any failure
  (`bundle-modules.mjs:290-291`); only the web CMD's `;` swallows it.
- The web loader fetches `/api/v1/modules/{id}/assets/panel.js` (`apps/web/lib/module-panels.tsx:76`).
  It installs runtime externals on demand from the bundle's own `require()` scan (`:84`), so a
  bundle only breaks when the web image lacks an external it requires.

### cv4cdd model store
- `MODEL_ROOT = Path(__file__).parent / "model"` (`modules/cv4cdd/module.py:60`), i.e. inside the
  module tree.
- Uploads `mkstemp`/`mkdtemp` into it and rename in place (`module.py:400-411`). This cannot work
  on a read-only image, and cannot work across replicas unless the directory is shared RWX.

### actor_performance / Neo4j
- The importer uses `LOAD CSV … file:///` from the Neo4j import dir (`pipeline/queries.py:95`).
  The api side writes the CSV into `MATE_NEO4J_IMPORT_DIR` (`pipeline/connection.py:24,57`;
  probed for writability at `module.py:167-178`), which compose shares between api and neo4j
  (`docker-compose.yml:180,230`).
- **Runs are serialised by a per-process `asyncio.Lock`** (`module.py:42,182-187`). The graph is a
  single shared scratch DB that is cleared before every run (`pipeline/run.py:94-96`).
  - With ≥ 2 worker pods, two users' runs interleave on the same graph. That is a **cross-tenant
    data leak** as well as a correctness bug.
- Neo4j today is stock `neo4j:5.26-community` with `NEO4J_PLUGINS` downloading APOC at start
  (compose profile `graph`, `docker-compose.yml:207-241`).
- `concept_drift_explainer` builds `OpenAIEmbeddings` (`utils/llm.py:66-88`). langchain calls
  `tiktoken.get_encoding`, which downloads BPE files at first use. That fails under default-deny
  egress and with a read-only HOME.

### Keycloak (`infra/keycloak/Dockerfile`)
- The upstream 26.0 `/opt/keycloak` is copied onto `eclipse-temurin:21-jdk-jammy`. The only
  reason is that the VM's CPU lacks x86-64-v2 (`Dockerfile:1-8`). It runs as `USER 1000`.
- It is **not optimized**. `start --import-realm` (`docker-compose.yml:43`) re-augments at boot and
  writes under `/opt/keycloak`.
- The theme is bind-mounted (`docker-compose.yml`, the Keycloak volumes). `test_keycloak_theme.py:60-62`
  asserts that the compose mount exists.
- The config scripts call `docker exec <container> kcadm.sh` (`configure-admin-client.sh:47-49`)
  and need `python3` (and `curl` for the university IdP, `configure-university-idp.sh:76,86`).
  `apply-realm-hardening.sh:22` already calls kcadm directly.

### Landing
- Caddy serves `landing/` (9.4 MB) at `/ /index.html /assets/* /docs /docs/*`
  (`infra/caddy/Caddyfile`, `@landing`).
- `/assets/*` gets `Cache-Control: public, max-age=3600`; the HSTS, nosniff and Referrer-Policy
  headers are global.
- A systemd timer syncs the files from origin/main (`infra/systemd/mate-landing-sync.*`).

### CI
- There is only GitHub Actions (`.github/workflows/ci.yml`, lanes static/api/modules/web/jvm plus
  the gate). **No image has ever been built in CI.**
- The planner puts `.dockerignore` in `NO_LANE` (`scripts/ci/plan.py:104`). `infra/**` and
  compose files select the api lane (`plan.py:259-267`).
- `.gitlab-ci.yml` and `deploy/` do not exist.
- Harbor offers a Docker Hub proxy-cache project (`harbor.uni-muenster.de/proxy-docker/...`), as
  the TutorAI project already uses it (`docs/K8S_MIGRATION_PLAN.md:174`).

### Process model relevant to PID 1
- Children run in their own process groups: offload children `setsid` and workers start with
  `start_new_session=True` (`jobs/supervisor.py:14-17`).
- On Linux, `PR_SET_PDEATHSIG` kills them with the parent (`jobs/proc_guard.py:7`).
- So tini only needs to forward the signal to the main process and reap orphans. Forwarding to the
  whole group with `-g` is neither needed nor wanted: it would SIGTERM module workers before the
  app's own drain.

---

## 3. Target design

### 3.1 Data model

This track adds **no database tables**. Its persistent artefacts are files baked into images and
files in git.

**3.1.1 `/app/modules/.prebuilt-index.json`**, written by the prebuild CLI and read in prebuilt mode:
```json
{
  "schema": 1,
  "build_sha": "<git sha>",
  "python": "3.12.8",
  "created": "2026-12-10T12:00:00Z",
  "modules": {
    "cv4cdd": {
      "runtime": "python",            // "python" | "jvm"
      "isolation": "in_process",      // "in_process" | "subprocess" | null (jvm)
      "installed_hash": "<value written to .installed-hash>",
      "venv": true,                   // false for in_process modules without private deps
      "panel_sha256": "<hex of .dist/panel.js>" | null
    }
  }
}
```

**3.1.2 OCI labels on every image**:
- `org.opencontainers.image.revision=<git sha>`
- `org.opencontainers.image.source=https://github.com/Process-Science-Community/MATE`
- `org.opencontainers.image.created`
- `io.mate.inputs=<input hash>` (§3.6)

The api image also carries `io.mate.alembic-head=<rev>`, the output of `alembic heads` at build
time, which is also written to `/app/ALEMBIC_HEAD`.

**3.1.3 Promotion files in git** (layout owned by spec 07, content written by this track's CI):
- `deploy/components/images/kustomization.yaml` (a Kustomize component included by both overlays) has an
  `images:` block with exactly these names: `api`, `web`, `landing`, `keycloak`, `kc-tools`, `patroni`,
  `ops`, `neo4j`. Each entry carries `newName: harbor.uni-muenster.de/mate/<name>` and `digest: sha256:…`.
  Staging deploys `main`; prod deploys the protected branch `deploy/prod`.
- `deploy/components/images/RELEASE` is plain text, not referenced by kustomize, so that editing it
  never restarts pods:
  ```
  source_sha=<git sha the digests were built from>
  api_inputs=<16 hex>
  web_inputs=<16 hex>
  ...
  ```

**3.1.4 `apps/web/lib/runtime-externals.deprecated.json`** (new): `{"<specifier>": "<reason>"}`.
A specifier may be removed from `runtime-externals.json` only if it was already listed here in the
version currently deployed to prod (§3.5.3).

### 3.2 Module prebuild CLI + immutable prebuilt mode

**Build time.** In the image's `modules` stage:
```
python -m mate.api.modules.prebuild --modules-dir /app/modules --index /app/modules/.prebuilt-index.json
```
1. Discovers modules with the same `discover()` and `keep_only()` as `load_all`, honouring
   `MODULES_ONLY` if set. Uploaded modules are never included.
2. Topologically sorts them. For each, it calls `runtime_for(m).materialize(folder, m, force=True)`
   with `MODULES_PREBUILT` **unset**, so the normal installer path runs.
3. For in_process venvs it records `installed_hash` and `venv`. It then imports each module's
   entry point in a fresh subprocess (`<venv or platform python> -c "import <module pkg>"`, with
   the finder registered as at runtime), so an `ImportError` fails the build rather than a pod.
4. Exits 1 if any module fails, unless the module is listed in `--allow-fail a,b`; CI never passes
   that flag. It prints a table (module, runtime, seconds, ok/error).
5. Writes the index atomically (temp file + `os.replace`).

The interpreter is forced to the image's system Python 3.12 via `UV_PYTHON_PREFERENCE=only-system`
and `UV_PYTHON_DOWNLOADS=never`. This holds for subprocess modules too:
- the specs are `>=3.12`, `>=3.12,<3.13` and `>=3.10`, and all are satisfied by 3.12;
- if a future manifest needs another interpreter, the build fails loudly, and the fix is a
  Dockerfile `uv python install` into `/opt/python`, never `/app/data`.

Venvs are created at their final path `/app/modules/<id>/.venv`, because shebangs and
`pyvenv.cfg` are absolute. The runtime stage `COPY`s `/app` to the same path.

**Runtime.** When `Settings.modules_prebuilt` is true **and** the module folder is under
`settings.modules_dir`:
- **`install_module`** calls `verify_prebuilt(folder, manifest)`:
  1. Recompute `expected` exactly as today (`installer.py:200-206`).
  2. Read `.installed-hash`. If it is missing or differs, raise
     `ModulePrebuiltMismatch(ModuleInstallError)` with the message
     `"Module {id!r}: image was built for a different manifest/interpreter (have {have}, need {expected}). Rebuild the image; prebuilt mode never installs at runtime."`
  3. Apply the same checks as the skip path: `site.exists()`, `venv_python.exists()`, the
     in_process ABI match, and `mate/sdk` presence for subprocess modules.
  4. Return `site`, or `None` for modules without a venv. **No writes of any kind.**
- **`force=True`** in prebuilt mode raises `ModulePrebuiltMismatch("force reinstall is not allowed in prebuilt mode")`.
- **`JvmRuntime.materialize`** runs all of today's validations but skips `hash_file.write_text`
  (`jvm.py:95`). Instead it compares the hash and raises `ModulePrebuiltMismatch` on a mismatch.
- **Folders outside `modules_dir`** (uploads) keep today's behaviour, so lite and VM uploads still
  work. In k8s uploads are off.

**Startup gate.** New setting `MODULES_REQUIRED` (csv of ids, or `*`), checked after `load_all`:
- If any required id is in `loader.load_errors`, or appears in the prebuilt index but was not
  discovered, lifespan startup raises `ModulesRequiredError`. uvicorn then exits 1 and the pod
  never becomes Ready.
- `*` means every id in the prebuilt index (prebuilt mode) or every discovered default (otherwise).
- The image sets nothing. Both overlays set `MODULES_REQUIRED=*`, minus any agreed optional id
  (§7).

**Verify subcommand** (for the smoke test and debugging):
`python -m mate.api.modules.prebuild --verify [--import]` runs the runtime checks with
`MODULES_PREBUILT=true` against the index. With `--import` it also imports each module (in_process
via the finder; subprocess modules via `<venv>/bin/python -c "import mate.sdk, <pkg>"`). Exit 0 or 1.

**Build-time warmups.** These are explicit Dockerfile `RUN`s, not manifest features, to keep the
manifest contract unchanged:
- `concept_drift_explainer`: run
  `TIKTOKEN_CACHE_DIR=/app/cache/tiktoken /app/modules/concept_drift_explainer/.venv/bin/python -c "import tiktoken; [tiktoken.get_encoding(e) for e in ('cl100k_base','o200k_base')]"`.
  The runtime then sets `TIKTOKEN_CACHE_DIR=/app/cache/tiktoken`, which is read-only and already
  populated.
- `python -m compileall -q /app/modules /app/apps /app/packages` (`PYTHONDONTWRITEBYTECODE=1` at
  runtime means nothing is cached later).

**cv4cdd model location.**
- `modules/cv4cdd/module.py:60` becomes
  `MODEL_ROOT = Path(os.environ.get("MATE_CV4CDD_MODEL_DIR") or Path(__file__).parent / "model")`.
  The overlays point it at `/app/shared/cv4cdd-models`, subPath `cv4cdd-models` of the RWX PVC
  `mate-shared` (spec 07 §3.4.5), mounted read-write on api (uploads are module routes) and worker.
  This replaces spec 04's `MODULE_DATA_DIR` proposal.
- Upload staging stays inside `MODEL_ROOT` (`module.py:405,411`), which keeps rename atomic on one
  filesystem. A concurrent upload of the same name on two replicas: the second `rename` finds the
  destination and returns the existing 409 (`module.py:393-397`). That check is a TOCTOU race;
  close it by using `os.rename` on a directory, which fails with `ENOTEMPTY`/`EEXIST` if the
  destination exists, and mapping that error to 409.

### 3.3 api image (`apps/api/Dockerfile`, rewritten)

Stages, all bases pinned by digest. `ARG PROXY=harbor.uni-muenster.de/proxy-docker/`, default `""`
for local builds.

| Stage | Base | Does |
|---|---|---|
| `pybase` | `${PROXY}library/python:3.12-slim-bookworm@sha256:…` | `apt-get install` of ca-certificates, tini, libgomp1 (ortools/TF); PGDG `postgresql-client-16` (kept for `storage/db_backup.py`; major must match the server, `Dockerfile:9-19`); Temurin 21 JRE `COPY --from=${PROXY}library/eclipse-temurin:21-jre-jammy@sha256:… /opt/java/openjdk`; `pip install uv==<exact>` (no ghcr.io) |
| `builder` | `pybase` | adds git and build-essential (pcomp is a git dep). `WORKDIR /app`; COPY the workspace metadata, then `uv sync --frozen --no-dev` (layer 1: platform deps); COPY `modules/*/manifest.yaml` + `modules/*/pyproject.toml` only; then a **dependency-only prebuild** `python -m mate.api.modules.prebuild --deps-only` (layer 2: venvs, keyed only on manifests); then COPY `apps/api/src`, `packages/module-sdk-py/src`, `modules/` (layer 3: code) and run the full prebuild (fast: hashes match, so it only verifies, imports and writes the index); then the warmups, `compileall`, and `alembic heads > /app/ALEMBIC_HEAD` |
| `panels` | `${PROXY}library/node:22.18.0-bookworm-slim@sha256:…` | `COPY apps/web/scripts/bundler/{package.json,package-lock.json}` → `npm ci`; COPY `bundle-modules.mjs`, `runtime-externals.json`, `modules/`; `FF_MODULES_DIR=/src/modules FF_RUNTIME_EXTERNALS=… node bundle-modules.mjs` (**fails the build on any panel error**, `bundle-modules.mjs:291`) |
| `runtime` | `pybase` | `COPY --from=builder --chown=0:0 /app /app`; `COPY --from=panels --chown=0:0 /src/modules/<id>/.dist` per module (one `COPY --from=panels /src/modules/ /app/modules/` with `.dist` only, done via an intermediate `/out` tree the panels stage assembles); then a small Python step fills `panel_sha256` in the index; `chmod -R a-w /app` (defence in depth); `USER 10001:0` |

**Dependency-only prebuild (`--deps-only`).** This keeps the heavy dependency layer (TensorFlow
and friends) cached across code-only commits. Today `uv pip install <folder>` installs the
module's own project and its dependencies in one step (`installer.py:249`). That is split in two
by an internal helper, `_install(folder, manifest, *, deps_only: bool)`. The public
`install_module` signature does not change.
- **Layer 2, `--deps-only`.** The build context contains only `modules/*/manifest.yaml`.
  1. `uv venv` creates the venv.
  2. `uv pip install --python .venv <packages…>` installs `dependencies.python.packages`. For
     subprocess modules it also installs `inherit` and the SDK.
  3. No project install, and no `.installed-hash` is written.

  The result depends only on the manifests.
- **Layer 3, the full prebuild.** The full source is copied in.
  1. `uv pip install --no-deps --python .venv <folder>` installs the module project. This is
     fast, and the dependencies are already satisfied.
  2. `.installed-hash` is written.
  3. The module is verified and imported.

  A module without a venv returns `None`.
- If the module project declares a dependency the manifest does not list, the `--no-deps`
  install leaves that import missing. The import check in the full prebuild catches this, and the
  build fails.

**uv settings in the builder:**
- `UV_LINK_MODE=hardlink` and `UV_CACHE_DIR=/app/.uv-cache` inside the same `RUN`, with the cache
  deleted at the end of the `RUN`. Identical wheels across venvs (numpy, pandas, scipy, pyarrow ×5)
  then share inodes, and the layer tar keeps the hard links.
- `UV_COMPILE_BYTECODE=1`.
- `UV_EXCLUDE_NEWER=${UV_EXCLUDE_NEWER}`, a build arg CI sets to the commit timestamp of the last
  change to any `modules/*/manifest.yaml`. Rebuilds of the same SHA then resolve identically.

**pcomp** is pinned to a commit in `modules/pcomp/manifest.yaml`:
`"pcomp @ git+https://github.com/cpitsch/pcomp.git@<sha40>"`.

**Runtime ENV** (baked):
```
PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
HOME=/tmp TMPDIR=/tmp XDG_CACHE_HOME=/tmp/.cache MPLCONFIGDIR=/tmp/.mpl
JAVA_HOME=/opt/java/openjdk PATH=/app/.venv/bin:/opt/java/openjdk/bin:$PATH
JAVA_TOOL_OPTIONS="-XX:-UsePerfData -Djava.util.prefs.userRoot=/tmp/.java"
MODULES_DIR=/app/modules DATA_DIR=/app/data MODULES_PREBUILT=true
UV_PYTHON_DOWNLOADS=never UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1
TIKTOKEN_CACHE_DIR=/app/cache/tiktoken
MATE_BUILD_SHA=<sha> MATE_IMAGE=api
```
- `DATABASE_URL` is **removed** from the image. The Settings default (`config.py:32-39`, SQLite
  under `data/`) still applies when the image runs standalone.
- `WORKDIR /app`, so `alembic.ini`'s `script_location = apps/api/alembic` resolves.

**Entry point**:
```
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["mate-api", "--host", "0.0.0.0", "--port", "8000"]
```
There is no `-g` (§2, process model). **No Alembic in the CMD.** Migrations run as the ArgoCD
migrate Job (Sync hook, wave 0, spec 07 §3.10) with the same image: `["mate-api-migrate"]` (spec 04
S4, a wrapper around `alembic upgrade head`). The lock in `env.py` belongs to spec 01 F2. The worker Deployment overrides `command`/`args` and sets `MATE_ROLE` per the
jobs track; the image hardcodes no role.

**Writable paths required at runtime** (everything else is read-only):

| Path | Mount | Used by |
|---|---|---|
| `/tmp` | emptyDir, `sizeLimit` from smoke measurement (start: api 4Gi, worker 16Gi) | `ff-mod-*` workdirs (`loader.py:1835`), `ff-sock-*` sockets (`subprocess_host.py:202`), HOME caches, uploads, pg_dump temp, Parquet handoff |
| `/app/data` | emptyDir (s3 mode local cache; storage track sets the size) | `DATA_DIR`: `users/`, `staging/`, `datasets/` cache, `uploaded_modules/` (empty) |
| `/app/shared` | RWX PVC `mate-shared`, subPaths below | `cv4cdd-models` (api + worker, rw), `neo4j-import` (worker). No import staging (S3, spec 04 S8) |

`.dockerignore` gains these entries:
```
FandFPMIF/
modules/*/tests/
modules/*/.e2e_tmp/
modules/cv4cdd/model/
modules/*/original/
papers/
simulated_data/
apps/web/.next/
landing/
```
It drops `modules/*/uv.lock` only if we later adopt locks. `modules/performance_java/dist/*.jar`
stays in the context.

### 3.4 Panel asset serving (api)

`routes/modules.py:709-712`: the ETag becomes `"sha256-<first 32 hex of sha256(file bytes)>"`.
It is computed once per `(path, st_mtime_ns, st_size)` and memoised in a module-level
`dict[tuple[str, int, int], str]` capped at 512 entries (FIFO eviction). Reasons:
- In images, mtimes are build-time artefacts. Two different builds with identical size and
  normalised mtimes (reproducible builds, `SOURCE_DATE_EPOCH`) would otherwise share an ETag,
  which means a stale panel after a deploy.
- Across replicas of the same image, content hashes agree, so revalidation stays a 304 no matter
  which pod answers.

`Cache-Control: private, no-cache` stays.

### 3.5 Other images

#### 3.5.1 web (`apps/web/Dockerfile`). Mechanics only; the web track owns server code.
- `npm install -g pnpm@<exact>`. COPY `pnpm-lock.yaml`; `pnpm install --frozen-lockfile --filter "@mate/web..."`.
- `ARG NEXT_PUBLIC_API_URL=""`, a relative URL, so one image serves both environments
  (`lib/api.ts:29` uses `??`).
- Static carry (spec 05 §3.8): the builder runs
  `node scripts/carry-static.mjs --carry /carry --into .next/static --sha $GIT_SHA --keep 5` over
  `COPY apps/web/.static-carry/ /carry/`. The web CI job fills `.static-carry/` beforehand with
  `crane export` of `/app/apps/web/.next/static` from the two deployed web digests
  (`deploy/components/images/kustomization.yaml` on `main` and on `deploy/prod`). No `PREV_WEB_IMAGE`.
- The runner drops `/opt/ff-bundler` and the bundling CMD. Panels now come from the api image.
- Files `COPY --chown=0:0` (root-owned, read-only). `USER 10001:10001`, `ENTRYPOINT ["/sbin/tini","--"]` (`apk add tini`),
  `CMD ["node","/app/apps/web/server.js"]`. All other web Dockerfile details per spec 05 §3.7.
- No Docker `HEALTHCHECK`; k8s probes replace it.
- Writable: `/tmp` and `/app/apps/web/.next/cache` (emptyDirs).

#### 3.5.2 Keycloak (`infra/keycloak/Dockerfile`, rewritten)
- `ARG KC_VERSION` is pinned to an **exact 26.x patch ≥ 26.2**: the latest one at implementation
  time, recorded in the Dockerfile. Reasons:
  - since 26.1 the default `jdbc-ping` cache stack discovers members through the DB, so there is
    no headless Service, multicast or DNS_PING to tune under Cilium;
  - from 26.2, `kc.sh update-compatibility` decides whether a rolling update is safe.

  The VM is moved to **the same version** before cutover (compose image bump; §5 I9). That
  makes the one-way schema migration happen once on the VM, so D18's reverse-dump rollback stays
  possible.
- `ARG KC_BASE=upstream|temurin`:
  - `upstream` is `quay.io/keycloak/keycloak:${KC_VERSION}@sha256:…`, the UBI9 image; it needs
    x86-64-v2, which the cluster nodes must expose (§7);
  - `temurin` copies `/opt/keycloak` onto `eclipse-temurin:21-jre-jammy` (today's VM variant).

  CI builds `upstream` for the cluster and `temurin` for the VM as tag suffix `-vm`.
- Builder:
  ```
  COPY infra/keycloak/themes/mate /opt/keycloak/themes/mate
  RUN /opt/keycloak/bin/kc.sh build --db=postgres --health-enabled=true --metrics-enabled=true \
      --http-relative-path=/auth --http-management-relative-path=/ \
      --cache=ispn --features=<exactly today's enabled set; none extra>
  RUN /opt/keycloak/bin/kc.sh update-compatibility metadata --file=/opt/keycloak/compat.json
  ```
  If the pinned version marks the feature as needed, also enable `rolling-updates:v1` for the
  metadata/check commands.
- Runtime: copy `/opt/keycloak` from the builder; `USER 1000`;
  `ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]`; `CMD ["start","--optimized"]`.
- Runtime env (set in overlays; listed in §4.2): `KC_CACHE_STACK=jdbc-ping`. Verify with
  `kc.sh show-config` in the smoke test whether that option is build-time or runtime for the
  pinned version, and pass it in whichever phase it belongs to.
- Writable: `/opt/keycloak/data` and `/tmp` (emptyDirs).
- **The image contains no realm JSON.** A fresh realm is created via kc-tools Jobs (infra track).
- Ports: 8080 (http, behind Istio), 9000 (management: `/health/{started,ready,live}`, `/metrics`),
  7800 (JGroups), 57800 (JGroups FD). Infra NetworkPolicy must allow 7800 and 57800 between
  Keycloak pods.
- Sessions: KC 26 persistent user sessions are on by default and are stored in the `keycloak` DB.
  A rolling restart and the loss of one replica therefore do not log users out.
  - A Patroni failover is a ≈ 30 s DB outage for Keycloak too: token refreshes fail and logins get
    5xx during that window.
  - The DSN must use the primary-only Service with `targetServerType=primary`; infra owns this.

#### 3.5.3 kc-tools (`infra/keycloak/tools.Dockerfile`)
- Base `pybase`-like `python:3.12-slim-bookworm` with `curl`, `bash`, `tini`; Temurin 21 JRE;
  `COPY --from=keycloak-upstream /opt/keycloak/bin/kcadm.sh /opt/keycloak/bin/client/ …`.
- `COPY infra/keycloak/*.sh infra/keycloak/realm-export/ /opt/mate/keycloak/`. The realm export is
  included only as a template source for the fresh-realm Job; it carries a dev secret, which the
  Job must override.
- `USER 1000`, `HOME=/tmp` (kcadm writes `~/.keycloak/kcadm.config`).
- Script contract change: each `configure-*.sh` gets
  `kc() { if [ -n "${KC_CONTAINER:-}" ]; then docker exec "$KC_CONTAINER" "$KCADM" "$@"; else "$KCADM" "$@"; fi; }`.
  `KC_CONTAINER` stays the default on the VM; the Jobs set `KC_CONTAINER=""`. The same applies to
  `kc_pipe` (`docker exec -i`). The reviewer scripts are VM-only (D15) and are not ported.

#### 3.5.4 landing (`landing/Dockerfile`, `landing/nginx.conf`)
- `FROM ${PROXY}nginxinc/nginx-unprivileged:1.27-alpine@sha256:…` (uid 101, port 8080).
  `COPY landing/ /usr/share/nginx/html/`, excluding `docs/content`, `docs/build.mjs`,
  `docs/gen-endpoints.py` and `README.md`.
- `nginx.conf`:
  - `pid /tmp/nginx.pid`, and all `*_temp_path` in `/tmp`;
  - `location = /healthz { return 200; }`;
  - `location /assets/ { add_header Cache-Control "public, max-age=3600"; }`;
  - `gzip on` for html/css/js/svg/json;
  - `add_header X-Content-Type-Options nosniff always; add_header Referrer-Policy strict-origin-when-cross-origin always;`.

  HSTS is set at the Istio gateway/VirtualService, not here.
- Writable: `/tmp`. This replaces `infra/systemd/mate-landing-sync.*` for k8s.

#### 3.5.5 patroni + ops (`infra/patroni/Dockerfile`, two targets)

**Reconciled with spec 07 (binding):** the Dockerfile lives at `infra/patroni/Dockerfile` (not
`infra/postgres/`), targets `patroni` and `ops` (the former `pg-backup` target, extended with `kubectl` and
the spec 07 ops scripts). Patroni's configuration is **not** baked: spec 07 §3.8.2 mounts `patroni.yml` from
a ConfigMap at `/etc/patroni`, and the entrypoint is `patroni /etc/patroni/patroni.yml` (no
`patroni-entrypoint` renderer, no `patroni.base.yml`). Its `max_connections` is **300**. The image scripts
live in `infra/patroni/bin/` (`post-bootstrap.sh`, `walg-archive-push`, `walg-restore-command`,
`walg-replica-fetch`, `walg-backup-loop.sh`, `walg-restore.sh`); the ops target also copies `infra/ops/*.sh`
and `infra/ops/cutover/`. Logical dumps use spec 07's `infra/ops/pgdump-to-s3.sh` with keys
`<env>/pgdump/<db>/<ts>.dump.age`; `pg-backup-verify.sh` and `pg-restore-drill.sh` read that layout. This
track (I12) owns the Dockerfile, `infra/patroni/bin/*`, `pgdump-to-s3.sh`, `pg-backup-verify.sh`,
`pg-restore-drill.sh` and the smoke test config `infra/patroni/test/`; spec 07 owns the remaining
`infra/ops/*` scripts and all manifests.

```
FROM golang:<pinned>-bookworm AS walg
  git clone --depth 1 --branch v<WALG_VERSION> https://github.com/wal-g/wal-g && \
  USE_LIBSODIUM=1 USE_LZO=1 make deps pg_build   → /out/wal-g
FROM ${PROXY}library/postgres:16-bookworm@sha256:… AS pgbase
  apt: python3 python3-venv libsodium23 curl tini
  python3 -m venv /opt/patroni && /opt/patroni/bin/pip install "patroni[kubernetes,etcd3]==<exact 4.x>" "psycopg[binary]==<exact>"
  COPY --from=walg /out/wal-g /usr/local/bin/wal-g
  COPY infra/patroni/bin/* /usr/local/bin/
FROM pgbase AS patroni
  USER 999:999   (Debian 'postgres')
  ENTRYPOINT ["/usr/bin/tini","--"]  CMD ["/opt/patroni/bin/patroni","/etc/patroni/patroni.yml"]
FROM pgbase AS ops
  apt: age  ;  rclone <exact> (static binary, sha256-verified)
  USER 999:999   ENTRYPOINT ["/usr/bin/tini","--"]
```

**Scripts in `infra/patroni/bin/`**, all `set -euo pipefail` bash unless noted:
- No entrypoint renderer: Patroni reads spec 07's ConfigMap `/etc/patroni/patroni.yml` directly (pgpass
  `/tmp/pgpass`, `unix_socket_directories=/var/run/postgresql` are set there). A WAL-G restore bootstrap is
  selected by spec 07's `pg-restore` component.
- `post-bootstrap.sh <connstring>` (`bootstrap.post_bootstrap`) creates:
  - roles `mate` (`MATE_DB_PASSWORD`) and `keycloak` (`KEYCLOAK_DB_PASSWORD`), each owning DB
    `mate` resp. `keycloak`, with `REVOKE ALL ON DATABASE … FROM PUBLIC` and no cross grants;
  - role `mate_backup` LOGIN (`BACKUP_DB_PASSWORD`) `IN ROLE pg_read_all_data`.

  It is idempotent (`DO $$ … IF NOT EXISTS`).
- `walg-archive-push <path>` runs `exec wal-g wal-push "$1"`. If `WALG_S3_PREFIX` is unset it
  exits 1, so archiving fails loudly; when archiving is disabled, set `archive_mode=off` instead.
- `walg-restore-command <file> <path>` runs `exec wal-g wal-fetch "$1" "$2"`.
- `walg-replica-fetch` (`create_replica_methods: [walg, basebackup]`, `walg: {command: walg-replica-fetch, no_leader: true, keep_data: false}`)
  runs `wal-g backup-fetch "$PGDATA" LATEST`.
- `walg-bootstrap-restore`: `backup-fetch` of `WALG_RESTORE_BACKUP` (default `LATEST`), then
  writes `recovery.signal` and `restore_command`. `recovery_target_time=$WALG_RECOVERY_TARGET_TIME`
  if set; `recovery_target_action=promote`.
- `walg-backup-loop` is the sidecar command:
  - loop forever: sleep until the next `WALG_BASEBACKUP_HOUR` (UTC, default 2) + random 0–600 s;
  - if `curl -sf http://127.0.0.1:8008/primary`, run `wal-g backup-push "$PGDATA"` and then
    `wal-g delete retain FULL "${WALG_RETAIN_FULL:-7}" --confirm`;
  - log one JSON line per attempt;
  - on failure retry after 15 min, three times at most. Freshness alerting is done by
    `pg-backup-verify.sh`.
- (ops target) `pgdump-to-s3.sh`:
  - for db in `mate keycloak`: `pg_dump -Fc -h "$PGHOST" -U mate_backup "$db" | age -r "$BACKUP_AGE_RECIPIENT" | rclone rcat ":s3:$BACKUP_BUCKET/$ENV/pgdump/$db/$(date -u +%Y%m%dT%H%M%SZ).dump.age"`.
    The rclone S3 backend is configured from env (`RCLONE_S3_*`).
  - `pg_dump` connects to the primary Service; on connection failure it retries 6× at 10 s, which
    covers a failover.
- `pg-backup-verify.sh`: exit 1 if the newest `<env>/pgdump/<db>/` object is older than
  `LOGICAL_MAX_AGE_H` (default 26), or if `wal-g backup-list --json` has no backup newer than
  `BASEBACKUP_MAX_AGE_H` (default 26).
- `pg-restore-drill.sh`:
  1. needs `BACKUP_AGE_IDENTITY`, mounted only into the drill Job;
  2. `initdb` into `/tmp/drill` and start `postgres` on `127.0.0.1:55432`;
  3. restore the latest logical dumps;
  4. assert `SELECT version_num FROM alembic_version` equals `EXPECTED_ALEMBIC_HEAD` when it is
     set, and that the keycloak `realm` table count is > 0;
  5. with `PITR=1`, additionally do a `backup-fetch` and a recovery to `WALG_RECOVERY_TARGET_TIME`
     in `/tmp/pitr`, and verify a sentinel row.

  Prints timings, so RTO is measured.

**Patroni configuration**: owned by spec 07 §3.8.2 (ConfigMap). The image's smoke test uses its own
`infra/patroni/test/patroni.smoke.yml` (etcd3 DCS) with the same `bootstrap.dcs` keys as spec 07, including
`synchronous_mode: true`, `synchronous_mode_strict: false`, `failsafe_mode: true`,
`create_replica_methods: [walg, basebackup]` and `max_connections: 300`.

`max_connections: 300` (spec 04 §3.2.2 is the authoritative budget: ≤ 23 per api/worker pod) assumes:

| Client | Calculation | Connections |
|---|---|---|
| api pods | 3 × (5 + 5) | 30 |
| workers | 4 × (5 + 5) | 40 |
| LISTEN | 1 per pod | 7 |
| Keycloak | 2 × `KC_DB_POOL_MAX_SIZE=20` | 40 |
| backups and admin | | 10 |
| **Total** | | **127** |

That leaves headroom. The DB and infra tracks confirm the numbers.

#### 3.5.6 neo4j (`infra/neo4j/Dockerfile`, `infra/neo4j/neo4j.conf`)
- `FROM ${PROXY}library/neo4j:5.26.<patch>-community@sha256:…`;
  `RUN cp /var/lib/neo4j/labs/apoc-*-core.jar /var/lib/neo4j/plugins/`. APOC is baked in, so
  nothing is downloaded at start.
- Baked `/etc/neo4j/neo4j.conf`:
  - `server.directories.data=/data`, `logs=/logs`, `run=/tmp/neo4j-run`, `import=/import`;
  - `dbms.security.procedures.unrestricted=apoc.*`;
  - `server.default_listen_address=0.0.0.0`;
  - `server.memory.heap.max_size=1g`, `server.memory.pagecache.size=512m`;
  - `dbms.usage_report.enabled=false`;
  - `server.http.enabled=false`; only bolt on port 7687.
- `ENV NEO4J_CONF=/etc/neo4j`;
  `ENTRYPOINT ["tini","--","/var/lib/neo4j/bin/neo4j","console"]`. This **bypasses
  `docker-entrypoint.sh`**, which chowns and rewrites conf. `USER 7474:7474`.
- Initial password: the infra pod spec gets an initContainer from the same image,
  `neo4j-admin dbms set-initial-password "$NEO4J_PASSWORD"`, on the shared `/data` emptyDir. The
  graph is scratch (D14).
- Writable: `/data`, `/logs` and `/tmp` (emptyDirs). `/import` is the manilabronze subPath
  `neo4j-import`, mounted **read-only**; the worker pods mount the same subPath read-write at
  `/app/shared/neo4j-import` = `MATE_NEO4J_IMPORT_DIR`.

### 3.6 CI (`.gitlab-ci.yml`)

**Content addressing.** `scripts/ci/image_inputs.py <image>` prints a 16-hex SHA-256 over the
sorted `(path, git blob sha)` of tracked files matching that image's globs. It uses
`git ls-files -s`, so it is deterministic and independent of mtimes.

| image | input globs |
|---|---|
| api | `apps/api/**`, `packages/module-sdk-py/**`, `modules/**` (excluding `modules/*/tests/**`), `apps/web/scripts/bundle-modules.mjs`, `apps/web/scripts/bundler/**`, `apps/web/lib/runtime-externals.json`, `pyproject.toml`, `uv.lock`, `.python-version`, `.dockerignore` |
| web | `apps/web/**`, `packages/module-sdk-ts/**`, `packages/shared-types/**`, `modules/**`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `package.json`, `.dockerignore` (plus the two carried web digests folded in) |
| keycloak | `infra/keycloak/Dockerfile`, `infra/keycloak/themes/**` |
| kc-tools | `infra/keycloak/**` |
| landing | `landing/**` |
| patroni | `infra/patroni/**` |
| ops | `infra/patroni/**`, `infra/ops/**` |
| neo4j | `infra/neo4j/**` |

Each image's own Dockerfile path is always included, as are the build args (`UV_EXCLUDE_NEWER`,
`KC_VERSION`, base digests), which are folded into the hash.

**Per-image job, `build:<image>`.** It is a single job, because moving 5 GB images between jobs
costs more than it saves:
1. `INPUTS=$(python3 scripts/ci/image_inputs.py <image>)`.
2. If `crane digest harbor…/mate/<image>:in-$INPUTS` succeeds, run
   `crane tag … $CI_COMMIT_SHA`, write the digest to the dotenv artifact and **stop**. No build,
   no new digest, no restart on promotion.
3. `docker buildx build --cache-from type=registry,ref=harbor…/mate/cache:<image> --cache-to type=registry,ref=…,mode=max --label … --load -t ci/<image>:$CI_COMMIT_SHA`.
4. `python3 scripts/ci/image_smoke.py --image ci/<image>:$CI_COMMIT_SHA --kind <image>` (§3.7).
5. Trivy:
   - blocking: `trivy image --scanners vuln,secret --severity CRITICAL --ignore-unfixed --exit-code 1 --ignorefile .trivyignore`;
   - non-blocking: `trivy image --severity HIGH,CRITICAL --format json -o trivy-<image>.json`,
     kept as an artifact for 30 days.

   `.trivyignore` entries each need a comment with an expiry date; review enforces that.
6. `docker tag` → push `harbor…/mate/<image>:$CI_COMMIT_SHA` and `:in-$INPUTS`. Record
   `<IMAGE>_DIGEST` from `docker buildx imagetools inspect`.
7. Optional: `cosign sign --key env://COSIGN_PRIVATE_KEY harbor…@$DIGEST`, only when
   `COSIGN_PRIVATE_KEY` is set. Attach an SBOM with `trivy image --format cyclonedx` plus
   `cosign attest`.

**Runner tags:**
- `build:api` and `build:web` use `vcpu:8`, `ram:16gb`;
- `build:patroni` (both targets plus the failover test) uses `vcpu:4`, `ram:8gb`;
- the others use `vcpu:4`, `ram:8gb`.

**Services:** `docker:27-dind` (via proxy) with `DOCKER_TLS_CERTDIR=/certs`. `docker login
harbor.uni-muenster.de` with `HARBOR_ROBOT_USER`/`HARBOR_ROBOT_TOKEN`, both masked and protected.

**Pipeline rules:**
- `workflow:rules`: run on `main` and on tags `v*`. Branches `k8s/*` run the build and smoke
  stages without pushing `:$SHA`, and with `--cache-to` disabled. All other branches run only on a
  manual web trigger.
- A commit whose changed files are all under `deploy/**` (computed in `prepare` as
  `git diff --name-only $(cat deploy/components/images/RELEASE | sed -n s/source_sha=//p) HEAD`)
  skips `build:*` and `promote:*`. This breaks the promotion loop.

**Promotion jobs:**
- `promote:staging` runs automatically on `main` after all `build:*` jobs pass.
  `scripts/ci/promote.py --env staging --from-dotenv build.env`:
  - rewrites only the digests that changed, plus `RELEASE`;
  - pushes branch `promote/staging-<sha8>` to GitHub with `GITHUB_PROMOTE_TOKEN` (a fine-grained
    PAT limited to contents:write + pull_requests:write on the repo);
  - opens a PR titled `deploy(staging): <sha8>`.

  The body lists the changed images, the alembic head delta (`io.mate.alembic-head` old → new),
  the Keycloak compatibility verdict and links to the Trivy reports. Humans merge; after the merge
  the mirror sync reaches ArgoCD.
- `promote:prod` is `when: manual` on `main`. It opens a PR `main → deploy/prod` (spec 07 §3.11), so
  prod gets the byte-identical digests and manifests that staging ran.
- `keycloak:compat` runs before promotion when the Keycloak digest changed:
  1. extract `/opt/keycloak/compat.json` from the digest currently in the target overlay;
  2. run `kc.sh update-compatibility check --file=old.json` in the new image;
  3. exit 0 means rolling update; exit 3 means recreate. In that case the PR body says
     `KEYCLOAK ROLLOUT REQUIRES RECREATE`, adds label `needs-recreate`, and the PR also changes the
     patch `deploy/components/images/keycloak-strategy.yaml` to `Recreate` (spec 07 K1 provides that file). Any
     other exit code fails the job.

**Branch-protected variables:** `HARBOR_ROBOT_USER`, `HARBOR_ROBOT_TOKEN`, `GITHUB_PROMOTE_TOKEN`,
and optionally `COSIGN_PRIVATE_KEY` / `COSIGN_PASSWORD`.

**Runner egress required:**
- `harbor.uni-muenster.de`;
- `pypi.org` and `files.pythonhosted.org`;
- `registry.npmjs.org`;
- `github.com` / `codeload.github.com` (pcomp, wal-g);
- `proxy.golang.org`;
- `quay.io` (Keycloak), unless a Harbor quay proxy exists;
- `api.github.com`;
- `openaipublic.blob.core.windows.net` (the tiktoken warmup).

**GitHub-side guard (required check).** A new `image` lane in `.github/workflows/ci.yml`, selected
by `plan.py` for these paths:
- `apps/api/Dockerfile`, `.dockerignore`;
- `modules/*/manifest.yaml`, `modules/*/pyproject.toml`;
- `apps/api/src/mate/api/modules/{installer.py,prebuild.py,runtimes/**}`;
- `apps/web/scripts/bundle-modules.mjs`, `apps/web/scripts/bundler/**`;
- `infra/**/Dockerfile`, `landing/Dockerfile`, `landing/nginx.conf`;
- `infra/patroni/**`, `infra/neo4j/**`, `scripts/ci/image_*.py`, `.gitlab-ci.yml`.

It builds the affected images (no push, GHA cache) and runs the same `image_smoke.py`. On `main`
and weekly it runs for all images. This catches Dockerfile and manifest breaks **before merge**,
since GitLab only sees code after merge. Following CLAUDE.md "Changing CI itself", measure lane
time and disk use before enabling it in the gate. The disk cleanup step frees ≈ 30 GB on
`ubuntu-latest`.

### 3.7 Smoke tests (`scripts/ci/image_smoke.py`, stdlib only)

Common `docker run` flags are
`--read-only --cap-drop ALL --security-opt no-new-privileges --user <uid>:<gid>`, plus `--tmpfs` for
exactly the emptyDir paths in §3.3 and §3.5 (`/tmp` with `exec`, because module workers and the
JVM need it), and a per-run docker network.

| kind | Asserts |
|---|---|
| api | (1) In the image: `python -m mate.api.modules.prebuild --verify --import` exits 0; `/app/modules/cv4cdd/.venv/bin/python -c "import tensorflow"` exits 0; `find /app -newer /app/ALEMBIC_HEAD -print -quit` returns nothing after the test (no writes under `/app`). (2) Against `postgres:16`, with `DATABASE_URL=postgresql+asyncpg://…`, `DEMO_MODE=true DEMO_ADMIN=true MODULES_REQUIRED=* STORAGE_MODE=local`: run `alembic upgrade head` as a one-off container, then start the api; `/health` must be 200 within 600 s; `GET /api/v1/modules` (Bearer `demo-access-token`) must list every id in the index; for every module with `panel_sha256`, `GET …/assets/panel.js` is 200 with ETag `"sha256-…"`, and a repeated request with `If-None-Match` gets 304; upload `apps/api/tests/fixtures/sample.xes`, POST `/event-logs/{id}/module-runs/{m}` for `performance` (in_process, no venv), `discovery` (in_process venv) and `performance_java` (JVM), and poll until each is `completed` (timeout 300 s). (3) Record the peak `/tmp` usage with `du` every 2 s and print it, for the emptyDir `sizeLimit`. (4) SIGTERM the container: it must exit 0 within 30 s with the lifespan-shutdown log line, which proves tini forwards the signal. (5) The same container with `STORAGE_MODE=local` and the default SQLite URL also reaches `/health` 200, which keeps the image usable for a single-host deploy. |
| web | `/` → 200 or 3xx, `/_next/static/<one file from build manifest>` → 200, no writes outside the tmpfs |
| keycloak | With `postgres:16`: two containers `kc1`/`kc2` on one network, each starting `start --optimized` with `KC_CACHE_STACK=jdbc-ping`; both `/health/ready` UP within 180 s; logs contain an ISPN cluster view with 2 members; GET `/auth/realms/master/.well-known/openid-configuration` → 200 on both; `kc.sh show-config` shows no runtime re-augmentation; `/opt/keycloak/compat.json` exists |
| kc-tools | `kcadm.sh config credentials` against the Keycloak smoke instance with `HOME=/tmp` succeeds; `bash -n` passes on every script |
| landing | `/healthz` 200, `/` 200 with `X-Content-Type-Options`, `/assets/<file>` with `Cache-Control: public, max-age=3600` |
| patroni | etcd3 + MinIO + 2 Patroni containers (uid 999, read-only, tmpfs `/tmp` and `/var/run/postgresql`, a docker volume for `/var/lib/postgresql/data`): (a) a leader is elected and the replica streams (`patronictl list` shows 1 Leader + 1 Sync Standby); (b) `walg-backup-loop --once` creates a base backup and `wal-g backup-list` shows it; (c) insert sentinel row R1, `docker kill` the leader, and the replica becomes leader within 45 s, keeping R1 (sync mode); (d) the old leader restarts and rejoins as a replica (pg_rewind); (e) a fresh third container with an empty volume bootstraps via `walg-replica-fetch` and catches up; (f) the roles `mate`, `keycloak` and `mate_backup` exist with the expected grants |
| ops | Against the patroni smoke cluster: `pgdump-to-s3.sh` writes 2 objects to MinIO; `pg-backup-verify.sh` exits 0; `pg-restore-drill.sh` exits 0 and reports timings; with the objects deleted, `pg-backup-verify.sh` exits 1 |
| neo4j | With the initContainer step emulated: start, wait for `cypher-shell 'RETURN apoc.version()'` to succeed, `LOAD CSV` from `/import/sample.csv` mounted read-only |

### 3.8 actor_performance on ≥ 2 workers

1. **Import directory.** `MATE_NEO4J_IMPORT_DIR=/app/shared/neo4j-import` on worker pods, read-write
   on manilabronze; the Neo4j pod mounts the same subPath read-only. This needs no code change.
   The bolt-only importer is deferred (§7).
2. **Cluster-wide run lease** in `modules/actor_performance/pipeline/run.py`, replacing reliance on
   `_RUN_LOCK`. The local lock stays as the first gate.
   - Acquire: before `clear()`, `GraphPipeline.acquire_lease(owner=f"{hostname}:{pid}:{job_id}", ttl_s=120)`:
     ```cypher
     CREATE CONSTRAINT mate_run_lease IF NOT EXISTS FOR (l:MateRunLease) REQUIRE l.id IS UNIQUE;
     MERGE (l:MateRunLease {id: 'graph'})
       ON CREATE SET l.owner = $owner, l.expires = timestamp() + $ttl_ms
     WITH l
     FOREACH (_ IN CASE WHEN l.owner <> $owner AND l.expires < timestamp() THEN [1] ELSE [] END |
       SET l.owner = $owner, l.expires = timestamp() + $ttl_ms)
     RETURN l.owner = $owner AS acquired;
     ```
     If it is not acquired, report progress `"Waiting for graph engine (another analysis is running)"`
     and retry every 5 s, observing `ctx.check_cancelled()`.
   - Renew: a daemon thread renews every 30 s with `SET l.expires = … WHERE l.owner = $owner`.
   - Fence: each stage first calls `assert_lease()`, which raises `RuntimeError("graph lease lost")`
     if `owner <> $owner`.
   - Release: in `finally`, `MATCH (l:MateRunLease {id:'graph', owner:$owner}) DELETE l`.
   - `clear()` / `wipe()` (`run.py:94-96,175`) are replaced by
     `MATCH (n) WHERE NOT n:MateRunLease CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS`,
     plus whatever index and constraint cleanup promg's `clear_db(replace=False)` performs. Read
     its source in the venv while implementing and mirror it, excluding `mate_run_lease`.
3. Neo4j itself stays a single replica: Community has no clustering, and the data is scratch. A
   Neo4j restart fails in-flight actor_performance jobs with the existing "Neo4j unavailable"
   message. That is a feature-level degradation, not platform downtime (§7).

### 3.9 Failure modes

| Event | Behaviour (image/CI level) |
|---|---|
| **Rolling deploy of api/worker** | The new pod pulls the image (≈ 2 GB compressed; cold node: minutes). `startupProbe` covers module load (TF import; measured in smoke). With `MODULES_REQUIRED=*`, a broken module crashes the new pod; the old pods keep serving (`maxUnavailable: 0`) and the rollout stalls visibly. No pod ever installs anything. |
| **Mixed-version window (api vN and vN+1)** | Each pod is self-consistent: venvs, index and panels come from one image. Panel ETags are content hashes, so the browser can never pin a stale bundle. Panels from vN+1 that call new module routes are covered by the expand/contract rule (DB/api tracks). Web vM and api vN: `runtime-externals.json` only grows (`scripts/ci/check_externals_growth.py`), so any web pod can run any bundle, in either deploy order. |
| **Mixed-version DB schema** | The image carries `io.mate.alembic-head`. The promotion PR shows the head delta. Migrations run once in the migrate Job (Sync hook wave 0), never in a pod CMD. |
| **Pod kill (SIGTERM / SIGKILL)** | tini forwards SIGTERM to uvicorn or the worker main (no `-g`); the app drains (jobs/web tracks) and reaps children via `supervisor.py`/`proc_guard.py`. On SIGKILL, PDEATHSIG kills the children. The emptyDir `/tmp` is discarded; nothing on the image filesystem needs cleanup. |
| **Patroni failover (≈ 30 s)** | Image side: sync mode means a promoted replica has every acknowledged commit. The old primary rejoins with `pg_rewind`, or is re-cloned via `walg-replica-fetch` / `basebackup`. `walg-backup-loop` runs only on the member whose `/primary` returns 200, so it moves with the leader; a backup interrupted by failover is retried after 15 min on the new primary. `pgdump-to-s3.sh` retries for 60 s. WAL archiving restarts on the new primary; a WAL segment that was in flight is re-archived (`wal-push` is idempotent for identical content). |
| **Patroni pod kill, PVC loss** | The new member bootstraps from WAL-G (`no_leader: true` works even during a leader outage) or from `basebackup`. |
| **Keycloak rolling restart** | jdbc-ping membership plus persistent sessions: no logouts. An incompatible version (compat exit 3) is flagged in the promotion PR and switches the rollout to Recreate for that release (a 1–2 min login outage; API calls with existing tokens are unaffected because the api validates against cached JWKS; the auth track confirms caching). |
| **Keycloak pod kill** | The other replica serves. Infinispan rebalances (owners = 2). Sessions are persisted in the DB. |
| **Harbor down** | Running pods are unaffected. New pods on nodes without the image cache fail to pull, so rollouts stall and old pods keep serving. CI fails at push, and nothing is promoted. |
| **Build non-determinism** | Without per-module locks, a rebuild of the same `manifest.yaml` with a different `UV_EXCLUDE_NEWER` can resolve differently. Mitigation: `UV_EXCLUDE_NEWER` is derived from git, so it is the same for the same inputs, and the inputs hash includes it, so a rebuild with identical inputs reuses the `in-<hash>` image anyway. |
| **Neo4j restart** | Running actor_performance jobs fail with "Neo4j unavailable". The lease expires after 120 s and the next run takes it over. |
| **Promotion loop** | Commits that only touch `deploy/**` skip builds. Digests change only when the inputs change. |

---

## 4. Public interfaces other tracks depend on

### 4.1 Python (`apps/api`)

```python
# apps/api/src/mate/api/config.py  (Settings)
modules_prebuilt: bool = Field(default=False, description="MODULES_PREBUILT - verify baked venvs under modules_dir; never install.")
modules_required: str = Field(default="", description="MODULES_REQUIRED - csv of module ids or '*'; startup fails if any is not loaded.")
@property
def modules_required_ids(self) -> set[str] | Literal["*"]: ...

# apps/api/src/mate/api/modules/installer.py
class ModulePrebuiltMismatch(ModuleInstallError): ...
def verify_prebuilt(folder: Path, manifest: Manifest) -> Path | None: ...   # pure read; raises ModulePrebuiltMismatch
async def install_module(folder: Path, manifest: Manifest, *, force: bool = False) -> Path | None  # signature unchanged; prebuilt branch added
async def install_module_deps_only(folder: Path, manifest: Manifest) -> None: ...  # build-time layer-2 helper; never called at runtime

# apps/api/src/mate/api/modules/prebuild.py  (new)
@dataclass(frozen=True)
class PrebuildResult:
    module_id: str
    runtime: Literal["python", "jvm"]
    isolation: Literal["in_process", "subprocess"] | None
    venv: bool
    installed_hash: str | None
    ok: bool
    error: str | None
    seconds: float
async def prebuild_all(modules_dir: Path, *, deps_only: bool = False, only: set[str] | None = None) -> list[PrebuildResult]: ...
def verify_all(modules_dir: Path, index_path: Path, *, do_import: bool) -> list[PrebuildResult]: ...
def write_index(path: Path, results: list[PrebuildResult], *, build_sha: str) -> None: ...  # atomic
def main(argv: list[str] | None = None) -> int: ...
#   python -m mate.api.modules.prebuild [--modules-dir P] [--index P] [--deps-only] [--verify] [--import] [--allow-fail a,b]

# apps/api/src/mate/api/modules/loader.py
class ModulesRequiredError(RuntimeError): ...
def check_required(loader: ModuleLoader, required: set[str] | Literal["*"], index_path: Path | None) -> None: ...  # called by main.py lifespan after load_all

# apps/api/src/mate/api/routes/modules.py
def _content_etag(path: Path) -> str: ...   # '"sha256-<32hex>"', memoised by (path, mtime_ns, size)
```

### 4.2 Image contracts (for infra manifests)

| Image | uid:gid | Command | Ports | Required writable mounts | Probes |
|---|---|---|---|---|---|
| `api` | 10001:10001 | default `tini -- mate-api --host 0.0.0.0 --port 8000`; migrate Job `mate-api-migrate`; worker: same command with `MATE_ROLE=worker` | 8000 | `/tmp` (emptyDir), `/app/data` (emptyDir); `/app/shared` (RWX) | startup `/health`, readiness `/health/ready`, liveness `/health/live` (spec 04 §3.8.3) |
| `web` | 10001:10001 | `tini -- node /app/apps/web/server.js` | 3000 | `/tmp`, `/app/apps/web/.next/cache` | startup/liveness `/healthz`, readiness `/readyz` (spec 05 §3.10) |
| `keycloak` | 1000:1000 | `kc.sh start --optimized` | 8080, 9000, 7800, 57800 | `/opt/keycloak/data`, `/tmp` | `:9000/health/started`, `/health/ready`, `/health/live` |
| `kc-tools` | 1000:1000 | `bash /opt/mate/keycloak/<script>.sh` | none | `/tmp` | none |
| `landing` | 101:101 | nginx default | 8080 | `/tmp` | `/healthz` |
| `patroni` | 999:999 | `tini -- patroni /etc/patroni/patroni.yml` (ConfigMap, spec 07); sidecar `walg-backup-loop.sh` | 5432, 8008 | PVC (data_dir set by spec 07's ConfigMap), `/var/run/postgresql`, `/tmp` | `:8008/liveness`, `/readiness` |
| `ops` | 10001:10001 | `pgdump-to-s3.sh` / `pg-backup-verify.sh` / `pg-restore-drill.sh` / `staging-refresh.sh` / `cutover/*` | none | `/tmp` (drill: size ≥ 3× DB size) | none |
| `neo4j` | 7474:7474 | `tini -- neo4j console`; init `neo4j-admin dbms set-initial-password` | 7687 | `/data`, `/logs`, `/tmp`; `/import` (RWX subPath, read-only) | tcp 7687 |

All of them set `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`
and `readOnlyRootFilesystem: true`. None needs an added capability.

### 4.3 Environment variables (new or changed meaning)

**api / worker:**
- `MODULES_PREBUILT` (image default `true`; must be `false` wherever `./modules` is bind-mounted).
- `MODULES_REQUIRED` (overlays set `*`).
- `MATE_BUILD_SHA` (baked).
- `MATE_CV4CDD_MODEL_DIR=/app/shared/cv4cdd-models`.
- `MATE_NEO4J_IMPORT_DIR=/app/shared/neo4j-import` (worker).
- `TIKTOKEN_CACHE_DIR` (baked).
- `HOME`, `TMPDIR`, `XDG_CACHE_HOME`, `MPLCONFIGDIR`, `JAVA_TOOL_OPTIONS` (baked).
- `UV_PYTHON_DOWNLOADS=never`, `UV_PYTHON_PREFERENCE=only-system` (baked).

**Keycloak runtime:**
- `KC_DB_URL`, `KC_DB_USERNAME`, `KC_DB_PASSWORD`, `KC_DB_POOL_MAX_SIZE=20`;
- `KC_HOSTNAME=https://<host>/auth`, `KC_PROXY_HEADERS=xforwarded`, `KC_HTTP_ENABLED=true`;
- `KC_CACHE_STACK=jdbc-ping`, `KC_SPI_THEME_STATIC_MAX_AGE=3600`;
- `KC_BOOTSTRAP_ADMIN_USERNAME`/`PASSWORD` (first start only);
- `JAVA_OPTS_KC_HEAP=-XX:MaxRAMPercentage=70`.

**kc-tools:**
- `KC_CONTAINER=""`, `KCADM=/opt/keycloak/bin/kcadm.sh`;
- `KC_SERVER_INTERNAL=http://keycloak:8080/auth`, `REALM`;
- `KEYCLOAK_ADMIN`, `KEYCLOAK_ADMIN_PASSWORD`;
- plus each script's existing variables.

**patroni:**
- Patroni identity, DCS and REST:
  - `PATRONI_NAME` (pod name), `PATRONI_SCOPE=mate-pg`;
  - `PATRONI_KUBERNETES_NAMESPACE`, `PATRONI_KUBERNETES_LABELS`, `PATRONI_KUBERNETES_POD_IP`,
    `PATRONI_KUBERNETES_USE_ENDPOINTS`;
  - `PATRONI_POSTGRESQL_CONNECT_ADDRESS`, `PATRONI_RESTAPI_CONNECT_ADDRESS`;
  - `PATRONI_SUPERUSER_USERNAME=postgres`, `PATRONI_SUPERUSER_PASSWORD`;
  - `PATRONI_REPLICATION_USERNAME=replicator`, `PATRONI_REPLICATION_PASSWORD`;
  - `PATRONI_REWIND_USERNAME`/`PASSWORD` (optional).
- DB role passwords: `MATE_DB_PASSWORD`, `KEYCLOAK_DB_PASSWORD`, `BACKUP_DB_PASSWORD`.
- `WALG_RESTORE_BACKUP`, `WALG_RECOVERY_TARGET_TIME` (bootstrap method is chosen in spec 07's ConfigMap / pg-restore component).
- WAL-G:
  - `WALG_S3_PREFIX=s3://<backup-bucket>/wal-g/mate-pg`;
  - `AWS_ENDPOINT`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
    `AWS_S3_FORCE_PATH_STYLE=true`;
  - `WALG_LIBSODIUM_KEY` (64 hex) + `WALG_LIBSODIUM_KEY_TRANSFORM=hex`,
    `WALG_COMPRESSION_METHOD=zstd`;
  - `WALG_RETAIN_FULL=7`, `WALG_BASEBACKUP_HOUR=2`.

**ops:**
- `PGHOST` (primary Service), `PGUSER=mate_backup`, `PGPASSWORD`;
- `BACKUP_BUCKET`, `RCLONE_S3_PROVIDER=Other`, `RCLONE_S3_ENDPOINT`,
  `RCLONE_S3_ACCESS_KEY_ID`, `RCLONE_S3_SECRET_ACCESS_KEY`, `RCLONE_S3_REGION`;
- `BACKUP_AGE_RECIPIENT` (public key; the only key material in the nightly Job);
- `BACKUP_AGE_IDENTITY` (drill Job only);
- `LOGICAL_MAX_AGE_H`, `BASEBACKUP_MAX_AGE_H`, `EXPECTED_ALEMBIC_HEAD`, `PITR`;
- plus the `WALG_*` set for verify and drill.

**neo4j:** `NEO4J_PASSWORD` (initContainer only).

**CI variables:**
- `HARBOR_ROBOT_USER`, `HARBOR_ROBOT_TOKEN`, `GITHUB_PROMOTE_TOKEN`;
- `COSIGN_PRIVATE_KEY`, `COSIGN_PASSWORD` (optional);
- `UV_EXCLUDE_NEWER` (computed), `PROXY`.

### 4.4 Files and scripts

| Path | What it is |
|---|---|
| `scripts/ci/image_inputs.py <image>` | Prints the 16-hex inputs hash |
| `scripts/ci/image_smoke.py --image REF --kind {api,web,keycloak,kc-tools,landing,patroni,ops,neo4j}` | Exits 0 or 1 |
| `scripts/ci/promote.py --env {staging,prod} [--from-dotenv build.env]` | staging: edits `deploy/components/images/*` on a branch and opens a PR to `main`; prod: opens a PR `main → deploy/prod` |
| `scripts/ci/check_externals_growth.py` | Compares `runtime-externals.json` against `git show $(prod RELEASE source_sha):…`. Fails on a removal unless the specifier is in that revision's `runtime-externals.deprecated.json` |
| `deploy/components/images/kustomization.yaml` | `images:` names (§3.1.3); file created by spec 07 K1 |
| `deploy/components/images/RELEASE` | Release record (§3.1.3) |
| `deploy/components/images/keycloak-strategy.yaml` | Created by spec 07 K1; toggled by promotion |

---

## 5. Work breakdown (ordered, PR-sized)

Step ids are `I1`..`I16`; 00-overview §5 places them in the cross-track sequence and its ownership table
decides who edits shared files (`config.py`, `main.py`, `scripts/ci/plan.py`, `.github/workflows/ci.yml`) per wave.

I1–I4 are the api critical path. I5–I8 can run in parallel with them. I10 is CI, which needs Harbor (CIT, spec 07 K0).

**I1. Prebuilt mode in the installer and JVM runtime**
- Files: `config.py` (`modules_prebuilt`), `modules/installer.py` (`verify_prebuilt`,
  `ModulePrebuiltMismatch`, prebuilt branch, `_install(deps_only)` split), `modules/runtimes/jvm.py`
  (no write in prebuilt mode), `apps/api/tests/test_module_python_version.py` (extend),
  `apps/api/tests/test_runtimes.py` (extend).
- Commit message callers list: `loader.load_all` (`loader.py:670`), `loader.load_one`
  (`loader.py:779`, reached from `install_jobs.py:105` and `hot_reload.py`), `PythonRuntime.materialize`
  (`runtimes/python.py:32`). `uninstall.remove_module_artifacts` is unaffected (uploads dir only).
- Tests, all against the real installer/runtime:
  - `test_prebuilt_verify_never_writes`: build a real in_process venv in `tmp_path` via
    `install_module`, `chmod -R a-w` the folder, set prebuilt, call `install_module`. It returns
    `site`, and the tree mtimes are unchanged. Protects against a "rebuild on read-only FS" crash.
  - `test_prebuilt_hash_mismatch_raises`: edit the manifest packages. Expects
    `ModulePrebuiltMismatch`, and `uv` is never invoked (asserted via a `_run` spy that only
    observes; the real code path runs). Protects the "silent runtime install" invariant.
  - `test_prebuilt_scope_is_modules_dir_only`: a folder under `uploaded_modules_dir` still
    installs normally (lite/VM uploads).
  - `test_jvm_prebuilt_validates_without_writing` (extends `test_jvm_materialize_writes_hash_and_skips`).
- Verify: `make check-changed`; pyright ratchet not raised.

**I2. Prebuild CLI + required-modules gate**
- Files: `modules/prebuild.py` (new), `modules/loader.py` (`check_required`), `main.py` (call after
  `load_all`), `config.py` (`modules_required`), `apps/api/tests/test_prebuild.py` (new; one file,
  three tests).
- Tests:
  - `test_prebuild_then_verify_roundtrip`: two tiny fixture modules (one in_process with one small
    pure-Python dep from the local wheel cache, one JVM with the conformance jar if present, else
    no-venv). `prebuild_all` → `write_index` → `verify_all(do_import=True)` all ok, with no writes
    on verify.
  - `test_prebuild_fails_on_broken_module`: a module whose `module.py` raises `ImportError` makes
    `main()` return 1 and the index is not written.
  - `test_required_module_failure_aborts_startup`: lifespan with `MODULES_REQUIRED=*` and a module
    in `load_errors` raises `ModulesRequiredError`. Protects "a broken image never becomes Ready".
- Verify: run `python -m mate.api.modules.prebuild` locally on the real `modules/` (≈ 15–25 min
  cold), then `--verify --import`.

**I3. api Dockerfile rewrite + panels stage + bundler lockfile**
- Files:
  - `apps/api/Dockerfile`, `.dockerignore`;
  - `apps/web/scripts/bundler/package.json` + `package-lock.json` (new; versions equal to today's
    inline ranges resolved now);
  - `modules/pcomp/manifest.yaml` (pin the SHA; update `HOW_TO_USE.md` only if it mentions an
    install source);
  - `docker-compose.yml` (api: `MODULES_PREBUILT: "false"`, since it still bind-mounts `./modules`);
  - `Makefile` (`image-api`, `image-smoke KIND=… IMAGE=…`).
- Tests: none in pytest. The build itself plus I4's smoke are the guard. Keep
  `test_runtime_externals_parity.py` green.
- Verify:
  - `docker build -f apps/api/Dockerfile .` succeeds;
  - `docker history` shows the layer sizes, which are recorded in the PR;
  - rebuild after touching only `modules/performance/module.py`: layer 2 (venvs) is cached.

**I4. Read-only smoke for api + fix-ups**
- Files: `scripts/ci/image_smoke.py` (api kind), plus any stray-write fixes found in
  `apps/api/src/...` and `modules/*` (for example matplotlib or pm4py cache paths, Java prefs).
  Each fix is its own commit with the observed error.
- Planner: add `scripts/ci/image_smoke.py` to `API_DECLARED_INPUTS` if any pytest reads it
  (none planned).
- Verify:
  - all assertions in §3.7 (api) pass locally;
  - record peak `/tmp` and the startup time;
  - send `/tmp` sizeLimit and startupProbe numbers to infra.

**I5. Content ETag for panel assets**
- Files: `routes/modules.py`, `apps/api/tests/test_modules_loader.py` (or the existing assets test
  file; extend, don't add).
- Test: `test_panel_etag_changes_with_content_not_mtime`. Write `panel.js`, read the ETag; rewrite
  the same bytes with a new mtime and the ETag is the same; change one byte, restore the mtime with
  `os.utime`, and the ETag differs.
- Contract: response headers only; there are no web callers of the ETag format
  (`module-panels.tsx` uses plain fetch revalidation).

**I6. cv4cdd model dir env + atomic upload rename**
- Files: `modules/cv4cdd/module.py`, `modules/cv4cdd/tests/` (extend),
  `modules/cv4cdd/HOW_TO_USE.md` (if it states the path), `docs/DEPLOY.md`.
- Tests:
  - `test_model_root_env_override`: list, upload and delete use `MATE_CV4CDD_MODEL_DIR`;
  - `test_concurrent_same_name_upload_conflicts`: two staged dirs renamed to the same name, the
    second → 409, and the first model is intact.
- Verify: `make test ID=cv4cdd`.

**I7. Web image mechanics**
- Coordinate with the web track; do not touch the session code.
- Files: `apps/web/Dockerfile`, `docker-compose.yml`/`compose.dev.yml` (the web service no longer
  bundles; dev keeps `pnpm dev` watch), `docker-compose.prod.yml`.
- Test: `image_smoke.py --kind web`.
- Verify:
  - `docker run --read-only` serves `/`;
  - a build with a filled `.static-carry/` contains the old chunk file names.

**I8. `check_externals_growth.py` + `runtime-externals.deprecated.json`**
- Files: `scripts/ci/check_externals_growth.py`, `apps/web/lib/runtime-externals.deprecated.json`,
  `scripts/ci/plan.py` (`runtime-externals*.json` → static lane), `scripts/ci/test_plan.py`,
  `.github/workflows/ci.yml` (static lane runs it).
- Test: `test_externals_removal_requires_prior_deprecation` in `scripts/ci/` (pytest, using a temp
  git repo fixture). It protects against a web/api rollout breaking panels.
- Verify: `uv run --extra dev pytest scripts/ci/test_plan.py`; `python3 scripts/ci/backtest.py`
  (owner recall 100%).

**I9. Keycloak image (optimized, theme baked, clustering) + kc-tools + VM version alignment**
- Files:
  - `infra/keycloak/Dockerfile`, `infra/keycloak/tools.Dockerfile` (new);
  - `infra/keycloak/configure-*.sh` (the `kc()` switch);
  - `docker-compose.yml` (dev: upstream `${KC_VERSION}`, theme mount kept);
  - `docker-compose.prod.yml` (VM: `temurin` variant of the same version, `start --optimized`;
    realm import stays a dev-only command);
  - `apps/api/tests/test_keycloak_theme.py` (extend: also assert that the Dockerfile `COPY`s the
    theme dir named in the realm JSON). It protects the "theme named in N places" contract.
- Tests: `image_smoke.py --kind keycloak` (the 2-node cluster view) and `--kind kc-tools`.
- Verify (manual, staging):
  - restore a copy of the VM's `keycloak` DB dump, start the new version and check that the
    migration succeeds;
  - log in locally, through the university IdP and through a social IdP;
  - check the theme and the admin-client delete flow.

  Then bump the VM in a scheduled window **before** cutover.

**I10. `.gitlab-ci.yml` skeleton (api, web, keycloak, kc-tools, landing) + inputs hashing + push**
- Files: `.gitlab-ci.yml`, `scripts/ci/image_inputs.py`, `.trivyignore`, `scripts/ci/plan.py`
  (add `.gitlab-ci.yml` and `scripts/ci/image_*.py` to the CI-contract paths; move `.dockerignore`
  out of `NO_LANE` into the new `image` lane), `scripts/ci/test_plan.py`, `docs/ci/README.md`.
- Test: `test_image_inputs_ignores_untracked_and_mtime` (scripts/ci). The same tree gives the same
  hash after `touch`, and a tracked change gives a different hash. It protects against needless
  restarts on promotion.
- Verify:
  - the first pipeline on the mirror is green;
  - a second pipeline on an unchanged tree skips every build (`crane tag` only);
  - a pipeline after a landing-only change rebuilds only `landing`.

**I11. Landing image**
- Files: `landing/Dockerfile`, `landing/nginx.conf`, `scripts/ci/plan.py` (landing Dockerfile and
  conf → image lane; the rest of `landing/**` stays as today).
- Test: `image_smoke.py --kind landing`.
- Verify: headers match the Caddy behaviour, compared with `curl -I` against the VM.

**I12. Postgres images (patroni + ops) + failover smoke** (absorbs spec 07 K3's image work and K5's scripts)
- Files: `infra/patroni/Dockerfile`, `infra/patroni/bin/*`, `infra/patroni/test/{compose.smoke.yml,patroni.smoke.yml}`
  (used by `image_smoke.py --kind patroni`), `infra/ops/{pgdump-to-s3.sh,pg-backup-verify.sh,pg-restore-drill.sh}`,
  `infra/keycloak/tools.Dockerfile` is I9.
- Tests: the `patroni` and `ops` smoke kinds in §3.7. They protect:
  - failover without losing acknowledged commits;
  - rejoin after failover;
  - replica bootstrap from backup;
  - backups proven restorable;
  - staleness detection.
- Verify:
  - CI green;
  - on staging (with infra): `patronictl switchover` and `kubectl delete pod <primary>` under load
    (the DB track's harness); recovery < 60 s.

**I13. Neo4j image + actor_performance cluster lease**
- Files: `infra/neo4j/Dockerfile`, `infra/neo4j/neo4j.conf`, `modules/actor_performance/pipeline/run.py`,
  `modules/actor_performance/module.py`, `modules/actor_performance/tests/` (extend),
  `modules/actor_performance/HOW_TO_USE.md` (the "Waiting for graph engine" behaviour, if
  documented).
- Tests (need a real Neo4j: the module tests already have a Neo4j-gated path; run them in the CI
  modules lane with a `neo4j` service container built from this image):
  - `test_lease_excludes_second_runner`: two `GraphPipeline` instances with different owners; the
    second's `acquire_lease` is False until the first releases;
  - `test_expired_lease_is_taken_over`: ttl 1 s;
  - `test_clear_keeps_lease_node`;
  - `test_lost_lease_aborts_stage`.

  Together they protect against two users' graphs mixing.
- Verify: two worker containers started via `make lite`-style env against one Neo4j, two logs
  submitted simultaneously, and both results correct and distinct.

**I14. Promotion + Keycloak compat + optional signing**
- Files: `scripts/ci/promote.py`, `.gitlab-ci.yml` (`promote:*`, `keycloak:compat`, `sign`).
- Test: `test_promote_edits_only_changed_digests` (scripts/ci; works on a fixture overlay dir). It
  protects against restarting Patroni or Keycloak on unrelated releases.
- Verify:
  - a dry run against a fork prints the PR body;
  - one real staging promotion PR is merged and ArgoCD syncs it.

**I15. GitHub `image` lane (pre-merge guard)**
- Files: `.github/workflows/ci.yml`, `scripts/ci/plan.py`, `scripts/ci/test_plan.py`,
  `docs/ci/README.md` (measurements).
- Verify:
  - measure lane time and disk before/after, and report them side by side (CLAUDE.md);
  - `backtest.py` recall stays 100%;
  - the gate includes the lane only after two green weeks on main.

**I16. Docs**
- `docs/DEPLOY.md`: images, prebuilt mode, model dir, the VM chown step.
- `modules/README.md`: adding or changing a bundled module requires an image rebuild; the
  requires-python/system-Python rule.
- `AGENT.md`: one line on `MODULES_PREBUILT`.

**VM transition (part of I3 and I7).** The VM can switch to the Harbor-built api and web images
for its last releases:
- `chown -R 10001:10001 data/` before the first start of a non-root image;
- remove the `./modules` api bind mount in `docker-compose.prod.yml`;
- set `MODULE_UPLOAD_ENABLED=false`, which is already the default.

That is a one-time step in `docs/DEPLOY.md`.

---

## 6. SQLite / lite-mode behaviour

- `MODULES_PREBUILT` defaults to `false` in `Settings`. `make lite`, `make dev`, `make test` and
  module tests take **exactly today's installer path**: hash-skip and `uv` install into
  `modules/<id>/.venv`.
- `MODULES_REQUIRED` defaults to `""`, so lite never fails startup on a broken module.
- Compose dev and base (`docker-compose.yml`) bind-mount `./modules` and set
  `MODULES_PREBUILT: "false"`, so the dev container installs as before.
- The image's own default DB (`DATABASE_URL` unset) is still SQLite under `/app/data`, from the
  Settings default. Smoke check (5) in §3.7 keeps the image bootable on SQLite.
- No raw SQL is introduced by this track. The Postgres-only parts are confined to images: Patroni,
  WAL-G, `pgdump-to-s3.sh`, and `postgresql-client-16` in the api image. The api's
  `storage/db_backup.py` already skips on SQLite.
- The content-hash ETag, the cv4cdd env override and the actor_performance lease are
  backend-agnostic. The lease lives in Neo4j, not in the platform DB.
- In lite, the panel bundles are still produced by `pnpm dev`/`predev` into `modules/<id>/.dist`,
  and the api serves them from there unchanged.

---

## 7. Risks & open questions

**Risks**
1. **Read-only surprises in third-party libraries** (pm4py/matplotlib, TF/Keras, nltk, ortools,
   the JVM). They fail at runtime, not at admission. I4 is where they surface; budget fix-up
   time there.
2. **api image size** is ≈ 4–6 GB uncompressed and ≈ 1.5–2.5 GB compressed (to be measured in
   I3). Cold-node pulls slow down rollouts and reschedules, though not availability, as long as
   `maxUnavailable: 0` holds. Mitigation: hardlinked wheels across venvs, and `tensorflow-cpu` for
   cv4cdd (a follow-up after a regression run on the production model; agentsimulator pins TF
   separately).
3. **Reproducibility** without per-module locks. Mitigations: `UV_EXCLUDE_NEWER` from git, the
   pinned pcomp SHA, and inputs-hash reuse. Per-module `uv pip compile` locks are the follow-up.
4. **The Keycloak version bump is one-way.** It is mitigated by bumping the VM to the same version
   first. A failed VM bump has to be rolled back from the VM DB dump taken just before it.
5. **Runner, mirror and Harbor unknowns.** Pipelines may not trigger on mirror updates. The quay.io
   and ghcr proxies may not exist. Harbor quota: each api image is ≈ 2 GB compressed, so
   retention should keep the last 10 `:<sha>` tags plus every digest currently in an overlay.
   Request ≥ 30 GB.
6. **Sync replication cost.** Commit latency rises by one in-cluster RTT. When a single replica is
   down, `synchronous_mode_strict: false` drops to async, so RPO is no longer 0 during that window.
   This is accepted and documented.
7. **The Neo4j lease depends on promg internals** (the `clear_db` replacement). A promg upgrade
   must re-check this, so promg stays pinned at `==1.0.10`.

**Open questions**
1. Do the cluster nodes expose x86-64-v2? If not, the cluster also uses the `temurin` Keycloak
   variant, which is supported by the build arg.
2. Is there a Harbor proxy-cache for `quay.io` and `ghcr.io`, or only `proxy-docker`? Without
   quay, a manual `mirror:upstream` job runs `crane copy` of the pinned Keycloak digest into
   `mate/upstream-keycloak`.
3. Which exact Keycloak 26.x patch, and does the `rolling-updates` feature need explicit
   enabling? This is decided while implementing I9 and recorded in the Dockerfile.
4. Is `actor_performance` in `MODULES_REQUIRED`? It loads without Neo4j, so yes, unless the
   `graph` workload is not deployed at all; then exclude it via `MODULES_ONLY`.
5. Does WAL-G go to the ms2 backup bucket under the same CIT keys as the logical dumps, or get a
   separate write-only key? Recommended: a separate key with a separate prefix.
6. Does the team want staging promotion PRs auto-merged when CI is green? Prod stays manual
   regardless.
7. GitHub `image` lane cost on hosted runners, especially disk. If it is not viable, run it weekly
   only, plus on the `k8s/*` branches via GitLab, and accept post-merge detection for Dockerfile
   changes.

**Needed from other tracks**
- **Jobs:**
  - the worker command/args and `MATE_ROLE` values (the image hardcodes none);
  - confirmation that the graceful drain relies on SIGTERM to the main process only (no `tini -g`);
  - optionally a generic cluster-wide concurrency group. If it exists, actor_performance can drop
    the Neo4j lease in favour of it.
- **DB/migrations:** the Alembic advisory lock in `env.py`; that the migrate Job uses the api image
  command in §4.2; and the connection budget against `max_connections: 300`.
- **Storage:** the `/app/data` emptyDir size; RWX subPaths `cv4cdd-models`, `neo4j-import` and
  import staging under `/app/shared`; the backup bucket layout (`<env>/walg/`, `<env>/pgdump/`, spec 07 §4.1.7).
- **Web:** `carry-static.mjs` consuming `.static-carry/`; session store without rootfs writes;
  confirmation that the web image no longer needs `modules/` at runtime.
- **Infra:**
  - manifests honouring §4.2 (securityContext, emptyDirs, probes, sizeLimits from I4);
  - NetworkPolicies: Keycloak 7800/57800 pod-to-pod; Patroni 5432/8008 between members; worker →
    neo4j 7687; backup Jobs → S3;
  - the Patroni RBAC + DCS choice;
  - `deploy/components/images/` with the `images:` names and the `RELEASE` file;
  - the `keycloak-strategy.yaml` patch;
  - the Harbor `imagePullSecret`.
- **CIT:** the Harbor project `mate` (robot push/pull, quota ≥ 30 GB, tag immutability for 40-hex
  tags), proxy caches, runner egress (§3.6), the "trigger pipelines for mirror updates" setting,
  and the backup bucket keys.
