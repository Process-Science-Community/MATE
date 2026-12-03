# HA track 01: Foundation (Postgres CI lane, multi-process harness, migration 0019)

Status: spec, ready to implement. Branch base: `k8s/ha-foundation`. Alembic head today: `0018_hub_datasets`.
Scope decided elsewhere and not revisited here: full HA (api ≥ 2 replicas with RollingUpdate,
worker Deployment that scales to ≥ 2 with leases, heartbeats, fencing and a reaper), Postgres only
(no Redis), Patroni PG 16 with a ~30 s failover, `STORAGE_MODE=s3`, SQLite kept for tests and
`make lite`.

Every other HA track builds on three things from this track:

1. a CI lane that runs real Postgres 16 (`pg`), selected by the planner and enforced by `CI gate`;
2. a pytest harness that runs chosen existing API tests on Postgres, gives each test its own
   database, and starts **two or more real api/worker processes** against one database, with fault
   injection (connection loss, DB outage, pod kill, SIGTERM);
3. **one** additive migration, `0019_ha_foundation`, containing every table, column and index the
   other tracks need, plus the shared helpers that name things consistently (instance identity,
   DB clock, advisory-lock namespaces, NOTIFY channels).

---

## 1. Goal & non-goals

### Goals
- G1. `pg` CI lane: Postgres 16 started by one script used both in CI and locally, `make ci-pg`
  as the single entry point, planner rule, gate entry, measured lane time, backtest recall still
  100 %.
- G2. Postgres test fixtures: per-test database cloned from a migrated template (the template is
  built with `alembic upgrade head`, so the PG lane also tests the migration chain as prod runs
  it), plus a `pg_parity` marker that runs an existing API test file unchanged on Postgres.
- G3. Multi-process harness: N real `mate-api` processes (role `api`/`worker`/`all`), one shared
  database, separate `DATA_DIR` per process (emptyDir semantics), real JWT auth through a local
  JWKS, optional fake S3, a TCP proxy in front of Postgres to simulate a Patroni failover, and
  SIGKILL/SIGTERM per process.
- G4. Migration `0019_ha_foundation`: all new HA schema in one additive, online-safe revision that
  also runs on SQLite. Matching ORM models in `db/models.py`.
- G5. Migration safety for RollingUpdate: an advisory lock and `lock_timeout` in `alembic/env.py`,
  a connect retry that survives a failover, an expand-only rule enforced by a test, and a
  models-vs-migrations parity test on both backends.
- G6. Shared naming helpers other tracks import instead of inventing their own:
  `mate.api.instance`, `mate.api.db.dialect`, `mate.api.db.ha_ids`.

### Non-goals (owned by other tracks; this track only provides schema + harness)
- Claim queue, leases, heartbeats, reaper, cancel, drain (jobs track).
- Bus backend, LISTEN/NOTIFY, SSE replay, epoch logic (bus track).
- Advisory-lock context managers, leader election loop, `claim_tick` (singletons/leader track).
- Session store code in web (web track). MCP stateless mode and rate limiter code (MCP track).
- S3 generation-checked hydrate/persist (storage track).
- Engine `connect_args`, 503 mapping, failover retry policy in app code (DB-resilience track).
- Kubernetes manifests, the ArgoCD migrate Job (Sync hook, wave 0), Patroni (infra track). This track defines what
  the migrate Job runs (`mate-api-migrate`, i.e. `alembic upgrade head` with the env.py lock), not the Job itself.
- No effort estimates in this document.

---

## 2. Current behaviour (evidence)

### CI and tests
- No Postgres anywhere in CI. Lanes are `static | api | modules | web | jvm`
  (`scripts/ci/plan.py:33`, `.github/workflows/ci.yml:36-167`). The gate hard-codes the same five
  lanes (`ci.yml:174`, `ci.yml:189`).
- The api lane is SQLite only: `tests/conftest.py:44` sets
  `DATABASE_URL=sqlite+aiosqlite:///…/metadata.db`.
- Tests never run Alembic. The schema comes from `Base.metadata.create_all(engine)`
  (`tests/conftest.py:63-65`). Migrations are only unit-tested one at a time on in-memory SQLite
  (`tests/test_hub_migration.py:19-31`, same pattern in `test_card_migration.py:16-21`). So the
  migration chain on Postgres, which is what prod runs, is first executed at deploy time, and drift
  between `models.py` and the migrations is not detected anywhere.
- `make ci-api` = `pytest apps/api/tests -q -p no:cacheprovider -n auto --durations=10`
  (`Makefile:112-114`). `run_lanes.py:35-41` maps each lane to `make ci-<lane>`.
- Planner: anything under `apps/api/` adds `api` + `static` (`plan.py:213-216`). CI files are full
  triggers (`plan.py:82-88`). The backtest owner mapping knows only api/modules/static tests
  (`scripts/ci/backtest.py:29-37`).
- Measured lane times: the api job takes 97 s wall time, 84 s of it in `make`, and it is the
  critical path of a full run (about 1 min 50 s push to gate). Per-job overhead is 13-19 s
  (`docs/ci/README.md:112-125`).
- There is no multi-process test of any kind. The only app fixtures are in-process ASGI clients
  with the auth dependency overridden (`tests/conftest.py:134-172`, `318-382`).

### Database layer
- Engine: one global async engine per process, `pool_pre_ping=True`, pool 5+5 on Postgres, no
  `connect_args` (no connect timeout, no `application_name`, no time zone)
  (`db/engine.py:35-68`, `config.py:43-44`).
- Dialect branching already exists in three places (`db/upsert.py:21-26`,
  `routes/admin_insights.py:142-170`, `db/migrate_to_postgres.py:68-83`). AGENT.md requires raw SQL
  to work on both dialects.
- Timestamps are naive UTC written by the Python clock (`models.py:31-32` `_utcnow`). There is no
  DB-clock helper. Lease arithmetic with naive columns and `now()` would depend on the server's
  `TimeZone`.
- `jobs` has no claim/lease/fencing columns and no `log_id` column. The log id is stored in
  `payload_json` (`models.py:285-329`).
- `watched_folders` has no claim columns (`models.py:196-250`).
- The only autoincrement keys are `Integer` (`models.py:513`, `models.py:567`). A `BigInteger`
  primary key on SQLite is not a rowid alias and does not autoincrement, so any new BIGINT
  identity needs a SQLite variant.
- `db/migrate_to_postgres.py:87-124` copies every `Base` table in FK order and resets integer
  sequences (`BigInteger` is an `Integer` subclass, so new identity columns are covered).

### Migrations
- `alembic/env.py:46-58`: one transaction, no advisory lock, no `lock_timeout`, no connect retry.
- `apps/api/Dockerfile:78`: every container start runs `alembic upgrade head`, so N replicas
  migrate concurrently at each rollout.
- Migrations are written idempotently, guarded on the live schema (`0016_lazy_module_processing.py`,
  `0018_hub_datasets.py` docstring). Backfills from `payload_json` are done in Python to avoid
  dialect JSON SQL (`0016:57-139`).
- `make lite` runs `alembic upgrade head` on SQLite (`scripts/lite.sh:33`, `:95`), so 0019 must
  migrate on SQLite.

### Per-process state other tracks will move to the DB (why 0019 needs each table)
- Job queue, pause and cancel are in memory: `_paused_users`/`_deferred` (`jobs/runtime.py:333-334`).
  Boot reconcile fails every `running` row (`jobs/runtime.py:598-652`).
- The coordinator relies on a single process (`modules/processing.py:21-23`).
- MCP rate buckets are in memory (`mcp/limits.py:15-22`). MCP sessions are stateful in memory
  (`mcp/server.py:43-47`, `mcp/__init__.py:28-35`).
- The S3 hydrate cache is never re-validated (`storage/sync.py:32`).
- Singleton loops run on every process (`main.py:410`, `:415`, `:421`).
- No instance or pod identity exists anywhere in `apps/api/src` (grep for
  `HOSTNAME|instance_id|gethostname` finds nothing).
- `cli.py:40-48`: TCP only, `timeout_graceful_shutdown=10` hard-coded (`cli.py:33`, `:44`).

---

## 3. Target design

### 3.1 The `pg` CI lane

**Postgres provisioning: one script, CI and local.** `scripts/ci/pg_up.sh`:
- If `MATE_TEST_PG_URL` is set, wait for `pg_isready` against it (30 s deadline). Exit non-zero on
  timeout.
- Otherwise start, or reuse if running, container `mate-ci-pg`:
  `docker run -d --name mate-ci-pg -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=mate --tmpfs /var/lib/postgresql/data:rw postgres:16-alpine@sha256:<pinned> -c max_connections=400 -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c timezone=UTC`
  Wait for ready. Print `postgresql://postgres:mate@127.0.0.1:55432/postgres`.
- If neither docker nor `MATE_TEST_PG_URL` is available, exit 2 with
  `pg lane needs docker or MATE_TEST_PG_URL`. Never skip.
- `--reset` removes and recreates the container.

The image is pinned by digest with the same major (16) as the Patroni image. The weekly full run
catches drift. A GitHub `services:` container is **not** used: service containers cannot pass
server arguments (`max_connections`, `fsync=off`), and a service container would make CI differ
from `make ci-pg` locally, which `CLAUDE.md` forbids ("CI runs exactly the make ci-* targets").

**Make target** (`Makefile`):
```make
PG_TESTS ?= apps/api/tests
ci-pg: ## Lane: Postgres 16 - migration chain, pg + pg_parity tests, multi-process harness
	@url=$$(bash scripts/ci/pg_up.sh) && \
	MATE_TEST_DB=pg MATE_TEST_PG_URL="$${MATE_TEST_PG_URL:-$$url}" \
	uv run --extra dev pytest $(PG_TESTS) -q -p no:cacheprovider -n auto -m "pg or pg_parity" --durations=10
```

**Workflow job** (`.github/workflows/ci.yml`), parallel to `api`:
```yaml
  pg:
    needs: plan
    if: needs.plan.outputs.run_pg == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
        with: { version: ${{ env.UV_VERSION }}, enable-cache: true, cache-dependency-glob: uv.lock }
      - run: uv sync --extra dev --frozen
      - run: make ci-pg
```
The gate gets `pg` in `needs:` and in its lane tuple. The `plan` job exports `run_pg`.

**Planner** (`scripts/ci/plan.py`):
- `LANES = ("static", "api", "modules", "web", "jvm", "pg")`.
- `pg` is added with the same reason wherever the planner adds `api` for a whole-suite reason:
  `api-owner` (any `apps/api/**`), `sdk-py`, `python-lock` (`uv.lock`), `ops-input`
  (`infra/**`, `scripts/**`, compose files, `.env.example`). Full triggers already cover every lane.
- `pg` is **not** added for `api-narrow-input` (guides), `api-declared-input` (web files read by
  API tests) or `module-manifest-consumer`. None of those can change DB behaviour. A web track
  that adds PG-backed web tests extends this rule in the same PR (§7).
- `write_github_output` emits `run_pg`. `summary_markdown` lists it.
- `run_lanes.lane_commands("pg") == [["make", "ci-pg"]]`.
- `backtest.test_owner`: `apps/api/tests/pg/**` → `("pg", None)`. Files carrying
  `pytestmark = pytest.mark.pg_parity` are owned by `api` (they also run there), so they need no
  mapping.

Why the lane follows `api` instead of a narrower path list: HA behaviour that only Postgres can
show (SKIP LOCKED, NOTIFY, advisory locks, JSON operators, `ON CONFLICT`, time zones) is spread
over `db/`, `jobs/`, `events/`, `storage/`, `mcp/`, `modules/processing.py`, `main.py` and any route
with raw SQL. A narrower list is a recall risk. The lane runs in parallel, so it only costs
compute and adds nothing to feedback time as long as it finishes before `api` (§3.1 budget).

**Budget, measured before and after (CLAUDE.md "Changing CI itself"):**
- Hard target: the `pg` job's wall time ≤ the `api` job's wall time (97 s today), so the critical
  path does not change.
- Report in the PR: pg job wall time and its `make` step, critical path before and after, runner
  minutes per full run before and after, `backtest.py` lane mix and owner recall (must stay 100 %).
- If over budget: trim the `pg_parity` set (§3.2) by the measured `--durations`, never the `pg`
  tests and never the dialect-branch files (`admin_insights`, `analytics_objects`, `modules_per_user`).

### 3.2 Test backends, markers and fixtures

**Environment variables (test only):**

| Var | Values | Meaning |
|---|---|---|
| `MATE_TEST_DB` | `sqlite` (default) \| `pg` | Backend of the session DB used by the existing fixtures (`client`, `_sync_engine`, …). |
| `MATE_TEST_PG_URL` | libpq URL of a maintenance DB with `CREATEDB` | Required if `MATE_TEST_DB=pg` (else `pytest.UsageError`). If unset, `pg` items are deselected. |

**Markers** (registered in `apps/api/pyproject.toml` `[tool.pytest.ini_options] markers`):
- `pg`: the test needs Postgres (it uses `pg_db`, `cluster`, …). It runs only when
  `MATE_TEST_PG_URL` is set. `pytest_collection_modifyitems` in `tests/conftest.py` **deselects**
  these items when the URL is unset, and `pytest_terminal_summary` prints
  `N Postgres tests deselected; run make ci-pg`. Deselection is not a skip: the items are not
  reported as passed. `make ci-api` stays unchanged.
- `pg_parity`: an existing test file that runs on whichever backend `MATE_TEST_DB` selects. It runs
  in the api lane (SQLite) and again in the pg lane (Postgres). It is applied per file with
  `pytestmark = pytest.mark.pg_parity`.

**Initial `pg_parity` set** (each file is opted in only after it passes on PG; a failure is a prod
bug and is fixed in its own PR first, see F5):
`test_admin_insights.py`, `test_analytics_objects.py`, `test_modules_per_user.py` (dialect
branches: `_is_postgres`, `upsert_insert`), `test_jobs.py`, `test_job_cancel.py`,
`test_module_processing.py`, `test_precompute_ordering.py` (the files the jobs/coordinator tracks
will rewrite), `test_hub_datasets.py`, `test_watched_folders.py`, `test_mcp_jobs.py`.

**Template database algorithm** (`tests/pg/_db.py`, used by both the session DB and per-test DBs):
1. `key = sha256(sorted contents of apps/api/alembic/versions/*.py + alembic/env.py + SEED_VERSION)[:12]`,
   `tpl = f"mate_tpl_{key}"`.
2. On the admin connection: `SELECT pg_advisory_lock(LockNs.TEST_TEMPLATE, 0)`.
3. If `tpl` does not exist in `pg_database`:
   - `DROP DATABASE IF EXISTS "{tpl}_build" WITH (FORCE)`, then `CREATE DATABASE "{tpl}_build"`.
   - Run `sys.executable -m alembic -c apps/api/alembic.ini upgrade head` as a subprocess with
     `DATABASE_URL=postgresql+asyncpg://…/{tpl}_build`. This is the real `env.py` and the real chain.
   - Seed the `TEST_USER_ID` row (the same values as `conftest.py:72-84`), using psycopg.
   - `ALTER DATABASE "{tpl}_build" RENAME TO "{tpl}"`, then
     `ALTER DATABASE "{tpl}" WITH IS_TEMPLATE true ALLOW_CONNECTIONS false`.
     Build-then-rename means a crashed build never leaves a half-built template that looks valid.
4. `clone(name)`: `CREATE DATABASE "{name}" TEMPLATE "{tpl}" STRATEGY FILE_COPY` under the same
   advisory lock. Serialising the clones avoids "source database is being accessed" without retries.
5. `pg_advisory_unlock`.

Database names: session DB `mate_s_{PYTEST_XDIST_TESTRUNUID[:8]}_{PYTEST_XDIST_WORKER or "main"}`.
Per-test DB `mate_f_{uuid4().hex[:12]}`. Both are dropped at teardown with `WITH (FORCE)`.

**`_configure_env` on `MATE_TEST_DB=pg`** (`tests/conftest.py:41-87`):
- Clone the session DB and set `DATABASE_URL=postgresql+asyncpg://…/mate_s_…`. Skip `create_all`
  and seeding, because the template already contains them.
- Set `DB_POOL_SIZE=3` and `DB_MAX_OVERFLOW=2` to keep connections inside the budget (§3.4).
- `_sync_engine` (`conftest.py:90-97`) uses `mate.api.db.dialect.sync_url()` instead of
  `.replace("+aiosqlite", "")`.

**Postgres fixtures** (`apps/api/tests/pg/conftest.py`; every test using them is marked `pg`):

| Fixture | Scope | Yields |
|---|---|---|
| `pg_server` | session | `PgServer` (admin DSN, host, port, credentials) |
| `pg_template` | session | template name (built per the algorithm above) |
| `pg_db` | function | `PgDatabase`: a fresh clone of the template (migrated + test user) |
| `pg_empty_db` | function | `PgDatabase` created from `template0` (for migration tests) |
| `pg_engine_factory` | function | `make(*, pool_size=2, application_name=...) -> AsyncEngine` on `pg_db`; all disposed at teardown |
| `pg_proxy` | function | `FlakyProxy` in front of `pg_server` |
| `idp` | session | `TestIdP` (RSA key + JWKS HTTP server on 127.0.0.1) |
| `fake_s3` | session server, function bucket | `FakeS3` (moto `ThreadedMotoServer`, a new bucket per test) |
| `cluster` | function | `Cluster` bound to `pg_db`, `pg_proxy`, `idp`, `tmp_path`. Stops every instance at teardown and attaches each instance's log to the report if the test failed |

### 3.3 Multi-process harness (`apps/api/tests/pg/harness.py`)

**Process model.** Each `Instance` is a real `mate-api` started as
`sys.executable -m mate.api.cli --uds <tmp>/<name>.sock` (new `--uds` flag; see F4). This is the
real entrypoint, so the shutdown probe and lifespan behave as in prod. A Unix socket avoids
port-allocation races. The client is
`httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=...), base_url="http://mate")`.

**Per-instance environment** (merged in this order: harness defaults < `Cluster(base_env)` < `start(env=...)`):
```
DATABASE_URL       = postgresql+asyncpg://postgres:…@127.0.0.1:<pg_proxy.port>/<pg_db.name>
DATA_DIR           = <tmp_path>/<name>/data          # per instance, i.e. emptyDir semantics
MODULES_DIR        = <tmp_path>/modules              # shared, read-only copy of fixture modules
MATE_INSTANCE_ID   = <name>-<restart_count>
MATE_ROLE          = api | worker | all              # ignored until jobs step J3 reads it
WORKER_CONCURRENCY = 1
DB_POOL_SIZE = 2, DB_MAX_OVERFLOW = 2
DB_BACKUP_IN_APP   = false
KEYCLOAK_ISSUER / KEYCLOAK_JWKS_URL / KEYCLOAK_AUDIENCE = idp.env()
STORAGE_MODE + STORAGE_S3_* = fake_s3.env()          # only when the cluster is given fake_s3
PYTHONUNBUFFERED = 1; stdout+stderr -> <tmp_path>/<name>.log
```
Nothing in the harness bypasses auth. Requests carry `Authorization: Bearer idp.token(user_id, roles=...)`,
and the API JIT-creates the `users` row as in prod.

**Readiness.** `wait_healthy()` polls `GET /health` until it returns 200, with a deadline
(default 60 s). On timeout it raises with the last 200 log lines. Every wait in the harness is a
condition poll with a deadline (`wait_until(predicate, timeout_s, interval_s=0.05)`). There are no
fixed sleeps.

**Fault injection.**

| Real-world event | Harness call | Mechanism |
|---|---|---|
| Pod kill / OOM kill | `inst.sigkill()` | `SIGKILL` to the process group (children die via the existing PDEATHSIG guard) |
| Rolling-update stop | `inst.sigterm(); await inst.wait_exit(t)` | `SIGTERM`. Returns the exit code |
| Container restart, same emptyDir | `await cluster.restart(inst, keep_data=True)` | new process, same `DATA_DIR`, new `MATE_INSTANCE_ID` suffix |
| Pod replaced (new emptyDir) | `await cluster.restart(inst, keep_data=False)` | fresh `DATA_DIR` |
| Patroni failover (all connections drop, DB unreachable ~30 s) | `with pg_proxy.outage(): ...` or `pg_proxy.cut()` / `pg_proxy.restore()` | proxy RSTs every open connection, then refuses new ones until restored |
| Backend killed (one connection or one instance) | `await pg_db.terminate_backends(application_name=...)` | `pg_terminate_backend` (needs `application_name` = instance id, see §4.6) |
| Switchover (short blip) | `pg_proxy.cut(); pg_proxy.restore()` | same as above, without the wait |
| Mixed version window | `test_0019_*_old_writer_*` (§5 F3) | SQL written exactly as 0018-era code issues it, run against the 0019 schema |

`FlakyProxy` runs its own asyncio loop in a daemon thread, so blocking test code cannot stall it.
It forwards bytes 1:1, and `cut()` closes both sides with `SO_LINGER 0` (RST, like a dead primary).
It keeps counters (`connections_total`, `connections_open`) that tests can assert on.

What the harness cannot simulate: async-replication commit loss on failover (a committed row
disappears) and a clock jump on the new primary. Those are covered by the staging drill (infra
track).

**Smoke tests that ship with the harness** (they only assert behaviour that holds today):
- `test_two_instances_share_one_database`: a dashboard created through A is listed through B
  (shared DB, real JWT auth, separate `DATA_DIR`).
- `test_sigkill_of_one_instance_leaves_the_other_serving`.
- `test_instance_recovers_after_db_outage`: `pg_proxy.outage()` for 5 s. After `restore()`, the
  next request through B succeeds within 10 s (the `pool_pre_ping` path).
- `test_idp_rejects_foreign_key`: a token signed with another key gets 401. This guards the harness
  against a bypass that would silently make every multi-process test unauthenticated.

Later tracks add their own multi-process tests under `apps/api/tests/pg/`, for example "booting B
leaves A's running job untouched" (jobs), "event published on A reaches SSE on B" (bus) and
"edit on A visible on B within 2 s" (storage).

### 3.4 Connection budget in the pg lane
GitHub `ubuntu-latest` gives 4 xdist workers. Worst case per worker: session engine 5 + a 2-process
cluster × (pool 4 + LISTEN 1 + lock/leader 2) + admin 1 ≈ 20. 4 × 20 = 80, well under
`max_connections=400`. A 4-instance chaos test is still under 200. If a test exceeds this, Postgres
errors with `too many clients` and the test fails. The budget is never raised silently.

### 3.5 Migration safety (`alembic/env.py`)

Online path, Postgres only (SQLite is unchanged apart from the shared `sync_url`):
1. **Connect with retry**: retry `OperationalError` with full-jitter backoff (0.5 → 8 s) until
   `MATE_MIGRATION_CONNECT_TIMEOUT_S` (default 120). This covers a migrate Job starting during a
   Patroni failover.
2. `SET application_name = 'alembic:' || <instance_id>` (same `kind:id` form as §4.6), `SET lock_timeout = '<MATE_MIGRATION_LOCK_TIMEOUT_MS>ms'`
   (default 5000), `SET statement_timeout = 0`.
3. `SELECT pg_advisory_lock(LockNs.MIGRATIONS, 0)` on that session, before
   `context.begin_transaction()`. A second migrator blocks, then finds the DB at head and does nothing.
4. Run the migrations (one transaction, transactional DDL as today), then
   `pg_advisory_unlock(LockNs.MIGRATIONS, 0)`.

Failure behaviour:
- **Failover mid-migration**: the connection dies, Postgres rolls back the DDL transaction, and the
  session lock is released with the connection. The Job exits non-zero, Kubernetes retries
  (`backoffLimit`, infra track), and the guarded, idempotent migration re-runs from the last
  committed revision.
- **`lock_timeout` hit** (an old pod holds a long transaction on `jobs`): the DDL fails fast instead
  of queuing behind it and blocking every later query on that table (the lock-queue pile-up). The
  Job retries.
- Compose and `make lite`, where the api CMD still migrates: replicas that start together serialise
  on the advisory lock.

**Expand/contract rule** (enforced from 0019 on by `test_migrations_expand_only`):
- Within one release, a migration may only add tables, nullable columns, NOT NULL columns with a
  constant `server_default`, indexes, or storage parameters. It may backfill idempotently, in
  batches of ≤ 10 000 rows per statement on tables that can be large.
- Drop, rename, type change or NOT NULL tightening is a *contract* migration. It ships at least one
  release after the code that stopped using the object has fully rolled out, and its module
  docstring carries a line `Contract: <object> unused since <release/commit>`.
- An index on a large table (`analytics_events`, `event_edits`, `process_logs`) uses
  `postgresql_concurrently=True` inside `op.get_context().autocommit_block()`. 0019 touches only
  small tables (`jobs` is pruned by `prune_old_jobs`; `watched_folders` is tiny), so it uses plain
  `CREATE INDEX` under `lock_timeout`.

### 3.6 Migration `0019_ha_foundation`: data model

File `apps/api/alembic/versions/0019_ha_foundation.py`, `revision = "0019_ha_foundation"`,
`down_revision = "0018_hub_datasets"`. It is idempotent and guarded on the live schema (0016/0018
style). Every timestamp is naive UTC (`sa.DateTime()`), matching the existing schema. Code compares
them with the DB clock (`db_utcnow`, §4.2), never the pod clock.

Type shorthands used below:
- `ID64 = String(64)` (instance id)
- `BIGID = BigInteger().with_variant(Integer(), "sqlite")`, primary key with autoincrement (bigserial on
  PG, rowid alias on SQLite)
- `JSONX = JSON().with_variant(JSONB(), "postgresql")`

#### a) `jobs`: new columns (jobs track, spec 02 §3.2)

| Column | Type | Null | Default | Meaning |
|---|---|---|---|---|
| `log_id` | `String(36)` | yes | | no FK (a job outlives its log). Set at submit from `payload_json["log_id"]`; backfilled |
| `worker_id` | `String(64)` | yes | | `instance_id()` of the current/last claimer (= `job_workers.id`) |
| `attempt` | `Integer` | no | `server_default '0'` | **fencing token**: `+1` on every claim, never decremented |
| `max_attempts` | `Integer` | no | `server_default '1'` | requeue budget on lease loss (3 precompute, 2 import, 1 other; set at submit) |
| `resumable` | `Boolean` | no | `server_default false` | safe to re-run from the payload alone |
| `run_after` | `DateTime` | yes | | not claimable before this (NULL = now). Retry backoff |
| `lease_expires_at` | `DateTime` | yes | | owner must heartbeat before this |
| `heartbeat_at` | `DateTime` | yes | | last successful heartbeat |
| `deadline_at` | `DateTime` | yes | | claim time + `job_execution_timeout_seconds` (NULL = no deadline) |
| `cancel_requested_at` | `DateTime` | yes | | cross-replica cancel flag |
| `cancel_mode` | `String(8)` | yes | | `'cancel'` \| `'kill'` (kill wins) |
| `settle_claimed_at` | `DateTime` | yes | | terminal-hook outbox claim (spec 02 §3.6) |
| `settled_at` | `DateTime` | yes | | terminal hooks done. Backfilled `= finished_at` for existing terminal rows |
| `log_lines_dropped` | `Integer` | no | `server_default '0'` | lines evicted from `job_log_lines` |

There is **no** `jobs.idempotency_key` (spec 03's durable work consumers are out of scope, see 00-overview §4).

Indexes (partial on both dialects, `postgresql_where=` + `sqlite_where=`):
- `ix_jobs_claimable ON jobs (priority DESC, created_at, id) WHERE status = 'queued'`
- `ix_jobs_worker ON jobs (worker_id) WHERE status = 'running'`. It serves the heartbeat UPDATE, the
  per-worker cancel poll **and the lease reaper** (running rows are few; the reaper filters
  `lease_expires_at` on this small set).
- `ix_jobs_log_active ON jobs (log_id) WHERE status IN ('queued','running')`
- `ix_jobs_unsettled ON jobs (finished_at) WHERE settled_at IS NULL AND status IN ('completed','failed','cancelled')`

`lease_expires_at` and `heartbeat_at` are deliberately **not** indexed (spec 02's `ix_jobs_running_lease`
is dropped). The heartbeat updates them every 10 s per running job, and leaving them out of every
index keeps those updates HOT. `ALTER TABLE jobs SET (fillfactor = 80)` (PG only, metadata only, no
rewrite) leaves page room for that.

Backfills, idempotent:
- `log_id`, PG: `UPDATE jobs SET log_id = payload_json->>'log_id' WHERE log_id IS NULL AND length(payload_json->>'log_id') = 36`
- `log_id`, SQLite: `UPDATE jobs SET log_id = json_extract(payload_json, '$.log_id') WHERE log_id IS NULL AND length(json_extract(payload_json, '$.log_id')) = 36`
- `settled_at`, both: `UPDATE jobs SET settled_at = finished_at WHERE settled_at IS NULL AND status IN ('completed','failed','cancelled')`
  (rows without `finished_at` get `created_at`, so the outbox never replays pre-0019 hooks).

Fencing contract (encoded in the column semantics; the jobs track implements it):
- claim sets `status='running', worker_id=:me, attempt=attempt+1, lease_expires_at=db_utcnow_plus(ttl), heartbeat_at=db_utcnow`
- every later write by the owner carries `WHERE id=:id AND status='running' AND worker_id=:me AND attempt=:attempt`

`log_module_runs`: new column `row_version Integer NOT NULL server_default '0'` (CAS token, `+1` on
every write; spec 02 §3.7).

#### b) New tables

Owner = the track whose code writes the table. Everything is naive UTC `DateTime` written from
`db_utcnow` **except** `web_sessions` (timestamptz, because node writes it; documented exception).

```text
job_workers                              -- worker registry + heartbeat (jobs, 02 §3.2)
  id               String(64)  PK        -- instance_id()
  pod              String(255) NOT NULL  -- pod_name()
  role             String(16)  NOT NULL  -- worker | all  (api pods do not register)
  version          String(64)  NULL      -- MATE_BUILD_SHA
  started_at       DateTime    NOT NULL
  heartbeat_at     DateTime    NOT NULL
  concurrency      Integer     NOT NULL  -- claim slots
  offload_slots    Integer     NOT NULL  -- module_process_pool_size on this pod
  draining         Boolean     NOT NULL  server_default false
  job_types        JSONX       NOT NULL  -- registered handler types
  running_json     JSONX       NOT NULL  -- [{id,user_id,type,module_id,started_at,child_rss_bytes}]
  INDEX ix_job_workers_heartbeat_at (heartbeat_at)
  PG: fillfactor = 50

job_queue_pauses                         -- per-user pause (jobs)
  user_id          String(36)  PK  FK users.id ON DELETE CASCADE
  paused_at        DateTime    NOT NULL
  paused_by        String(36)  NULL      -- admin user id, NULL = self

job_offload_leases                       -- cluster-wide per-user offload cap (jobs, 02 §3.8)
  id               String(36)  PK        -- uuid7
  job_id           String(36)  NOT NULL  FK jobs.id ON DELETE CASCADE
  user_id          String(36)  NOT NULL
  worker_id        String(64)  NOT NULL
  acquired_at      DateTime    NOT NULL
  lease_expires_at DateTime    NOT NULL
  INDEX ix_offload_leases_user (user_id, lease_expires_at)
  INDEX ix_offload_leases_worker (worker_id)

job_log_lines                            -- cross-pod admin job log (jobs, 02 §3.13)
  job_id           String(36)  NOT NULL  FK jobs.id ON DELETE CASCADE
  seq              Integer     NOT NULL  -- per job, assigned by the single owning writer
  ts               DateTime    NOT NULL
  level            String(16)  NOT NULL
  event            Text        NOT NULL
  fields           JSONX       NULL
  PRIMARY KEY (job_id, seq)

pod_heartbeats                           -- every pod incl. api (state-storage, 04 §3.12)
  pod_id           String(64)  PK        -- instance_id()
  role             String(16)  NOT NULL  -- api | worker | all
  version          String(64)  NOT NULL  -- MATE_BUILD_SHA ('dev' locally)
  started_at       DateTime    NOT NULL
  last_seen_at     DateTime    NOT NULL
  stats            JSONX       NOT NULL
  INDEX ix_pod_heartbeats_last_seen (last_seen_at)

bus_events                               -- durable bus topics, SSE replay (bus, 03 §3.2)
  id               BIGID       PK        -- assigned under LockNs.BUS_COMMIT => id order == commit order
  uid              Uuid        NOT NULL  -- dedupe across epochs
  topic            String(255) NOT NULL
  user_id          String(36)  NULL      -- tenant key; no FK (retention removes rows)
  payload          JSONX       NOT NULL
  origin           String(64)  NOT NULL  -- instance_id()
  created_at       DateTime    NOT NULL  -- db_utcnow
  INDEX ix_bus_events_user_id_id (user_id, id)
  INDEX ix_bus_events_created_at (created_at)
  PG: autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 1000,
      autovacuum_analyze_scale_factor = 0.05

bus_meta                                 -- single row (bus)
  id               SmallInteger PK  CHECK (id = 1)
  low_watermark    BigInteger  NOT NULL  server_default 0   -- max(id) ever deleted by retention
  seed: INSERT (1, 0) if missing

web_sessions                             -- Auth.js session store (web, 05 §3.2; node writes it)
  sid_hash         LargeBinary(32) PK    -- sha256(utf8(sid))
  user_sub         String(255) NULL      -- Keycloak sub; NULL for demo sessions
  key_id           SmallInteger NOT NULL -- SESSION_ENCRYPTION_KEYS entry
  token_ct         LargeBinary NOT NULL  -- nonce(12) || AES-256-GCM ct || tag(16)
  version          BigInteger  NOT NULL  server_default 1   -- CAS
  expires_at       DateTime(timezone=True) NOT NULL
  created_at       DateTime(timezone=True) NOT NULL  server_default now()
  updated_at       DateTime(timezone=True) NOT NULL  server_default now()
  INDEX ix_web_sessions_expires_at (expires_at)
  INDEX ix_web_sessions_user_sub (user_sub)
  PG: fillfactor = 70
  PG: GRANT SELECT, INSERT, UPDATE, DELETE ON web_sessions TO mate_web  (if role exists)

rate_limit_buckets                       -- token buckets (state-storage, 04 §3.7.2)
  scope            String(32)  PK        -- 'mcp.req' | 'mcp.write'
  subject          String(64)  PK        -- user id
  tokens           Float       NOT NULL
  updated_at       DateTime    NOT NULL
  INDEX ix_rate_limit_buckets_updated (updated_at)
  PG: fillfactor = 70

rate_limit_leases                        -- concurrency caps (state-storage, 04 §3.7.3)
  id               String(36)  PK        -- uuid7
  scope            String(32)  NOT NULL
  subject          String(64)  NOT NULL  -- user id or '*'
  pod_id           String(64)  NOT NULL  -- instance_id()
  acquired_at      DateTime    NOT NULL
  expires_at       DateTime    NOT NULL
  INDEX ix_rate_limit_leases_subject (scope, subject, expires_at)
  INDEX ix_rate_limit_leases_expires (expires_at)

storage_generations                      -- S3 cache coherence (state-storage, 04 §3.4)
  key              String(1024) PK       -- rel_key(dir)
  gen              BigInteger  NOT NULL
  manifest         JSONX       NOT NULL
  user_id          String(36)  NULL
  log_id           String(36)  NULL
  deleted_at       DateTime    NULL      -- tombstone
  gc_after         DateTime    NULL
  updated_at       DateTime    NOT NULL
  updated_by       String(64)  NOT NULL  -- instance_id()
  INDEX ix_storage_generations_user (user_id)
  INDEX ix_storage_generations_log (log_id)
  INDEX ix_storage_generations_gc (gc_after) WHERE gc_after IS NOT NULL   (partial on both dialects)
  PG: fillfactor = 80

scheduler_ticks                          -- exactly-once periodic work claims (state-storage, 04 §3.2.4)
  name             String(64)  PK
  interval_s       Integer     NOT NULL
  next_due_at      DateTime    NOT NULL
  last_owner       String(64)  NULL      -- instance_id()
  last_started_at  DateTime    NULL
  last_finished_at DateTime    NULL
  last_error       String(500) NULL
  run_count        BigInteger  NOT NULL  server_default 0

coord_leaders                            -- leader epochs = fencing tokens (state-storage, 04 §3.2.5)
  name             String(64)  PK
  epoch            BigInteger  NOT NULL  server_default 0
  holder           String(64)  NULL      -- instance_id()
  acquired_at      DateTime    NULL
  heartbeat_at     DateTime    NULL
```

Not created (decided in 00-overview, do not add back without a new revision): `bus_consumer_offsets`,
`bus_work_items`, `bus_consumers` (durable work consumers deferred), `mcp_sessions` (MCP becomes
`stateless_http`), `rate_limits` (replaced by `rate_limit_buckets`), `leader_leases` (replaced by
`coord_leaders`).

#### c) `watched_folders`: new columns (state-storage, per-watch claim, 04 §3.10)

| Column | Type | Null | Meaning |
|---|---|---|---|
| `scan_claimed_by` | `String(64)` | yes | `instance_id()` that claimed the current scan |
| `scan_claimed_until` | `DateTime` | yes | claim expiry. A scan that outlives it can be re-claimed |

#### d) Seeds and reserved keys
- `bus_meta` row `(1, 0)`. No `bus.epoch` seed: the bus epoch is derived from
  `pg_postmaster_start_time()` plus the database oid at listener start (spec 03 §3.4), which changes on
  every Patroni promotion, restore and staging-refresh swap.
- Reserved `system_settings` keys (constants in `db/ha_ids.py`): `jobs.claims_paused`,
  `worker_concurrency` (existing key, now per worker pod), `platform.maintenance` (cutover write
  freeze, spec 07 §4.1.6).
- `scheduler_ticks` rows are created lazily by `ensure_tick`; the migration seeds none.

#### e) Downgrade
Drops the new tables in reverse FK order, the three `jobs` indexes, the new columns via
`op.batch_alter_table` (SQLite-safe), and resets `jobs` fillfactor. On PG it **refuses** while
`web_sessions` has rows, because a downgrade would log out every user, unless
`MATE_ALLOW_DESTRUCTIVE_DOWNGRADE=1`. A production rollback never runs the downgrade: the migrate
Job only upgrades, and old code runs on the 0019 schema (the mixed-version case below).

#### f) Failure modes of the schema itself
- **Rolling deploy / mixed version** (0018-era code on the 0019 schema). Old pods never name the new
  columns. Their `INSERT INTO jobs (...)` gets `attempt=0`, `max_attempts=1`, `resumable=false`, `log_lines_dropped=0` and NULLs. Their ORM
  `SELECT`s list only known columns. Old pods never touch the new tables. Proven by
  `test_0019_old_writer_insert_and_update_jobs` on both backends. Running the in-memory queue and the
  claim queue at the same time is a jobs-track release concern (the first claim release is
  stop-the-world). The schema does not make it worse.
- **Patroni failover during 0019**: see §3.5. The migration is one transaction, the backfill is
  idempotent, and the guards skip objects that already exist.
- **Pod kill**: no effect on the schema.
- **Session time zone ≠ UTC** on a new primary (misconfigured Patroni): `db_utcnow` uses
  `timezone('UTC', statement_timestamp())`, so lease arithmetic stays correct. Proven by
  `test_db_utcnow_is_utc_under_non_utc_session`.
- **Large `jobs` table at migration time**: the `ADD COLUMN`s are metadata-only on PG 11+. The
  backfill is one UPDATE over a table bounded by `prune_old_jobs`. The index builds take a SHARE lock
  for milliseconds to seconds under `lock_timeout`. If production `jobs` exceeds 200 k rows, the
  backfill is switched to 10 k-row batches before merge (check the VM count with `SELECT count(*)`
  in F3).

### 3.7 ORM models (`db/models.py`)
- Add the `Job` attributes above and `LogModuleRun.row_version`. Declare the partial indexes *after*
  the class, e.g. `Index("ix_jobs_claimable", Job.priority.desc(), Job.created_at, Job.id, postgresql_where=Job.status == "queued", sqlite_where=Job.status == "queued")`,
  and likewise `ix_jobs_worker`, `ix_jobs_log_active`, `ix_jobs_unsettled`.
- New classes, one per table: `JobWorker`, `JobQueuePause`, `JobOffloadLease`, `JobLogLine`,
  `PodHeartbeat`, `BusEvent`, `BusMeta`, `WebSession`, `RateLimitBucket`, `RateLimitLease`,
  `StorageGeneration`, `SchedulerTick`, `CoordLeader`. `WatchedFolder` gets `scan_claimed_by` and
  `scan_claimed_until`. All of them land in F3; feature tracks never add their own model for these
  tables.
- `server_default`s exactly as in the migration, so `create_all` (SQLite tests) and the migration
  produce the same schema. `test_models_match_migrations` enforces this.
- PG storage parameters and the GRANT live only in the migration. They are not ORM-visible and are
  asserted by `test_0019_pg_storage_params_and_grant`.

---

## 4. Public interfaces other tracks depend on

### 4.1 `mate.api.instance` (new, `apps/api/src/mate/api/instance.py`)
```python
def pod_name() -> str:
    """POD_NAME env (downward API) or HOSTNAME env or socket.gethostname()."""

def instance_id() -> str:
    """Stable for the life of this process, unique across restarts, len <= 64.
    MATE_INSTANCE_ID env if set (validated: 1..64 chars, [A-Za-z0-9._:/-]),
    else f"{pod_name()[:50]}/{secrets.token_hex(6)}". Cached at first call."""
```
Used as `jobs.worker_id`, `job_workers.id`, `job_offload_leases.worker_id`, `pod_heartbeats.pod_id`,
`bus_events.origin`, `scheduler_ticks.last_owner`, `coord_leaders.holder`,
`storage_generations.updated_by`, `rate_limit_leases.pod_id`, `watched_folders.scan_claimed_by`, and in
the PG `application_name` (§4.6). This is the **only** identity function: spec 04's
`coord.identity.pod_id()` and spec 02's `MATE_WORKER_NAME` are replaced by it. `pod_role()` lives in
`mate.api.config` as `settings.role` (`MATE_ROLE`, spec 02 §3.1).

### 4.2 `mate.api.db.dialect` (new)
```python
Bindish = AsyncSession | Session | AsyncConnection | Connection | AsyncEngine | Engine | Dialect

def is_postgres(bind: Bindish) -> bool
def sync_url(url: str) -> str          # '+asyncpg'->'+psycopg', '+aiosqlite'->''  (env.py, migrate_to_postgres, tests)
def db_utcnow(bind: Bindish) -> ColumnElement[datetime]
    # PG: func.timezone('UTC', func.statement_timestamp())   -> naive UTC on the DB clock
    # SQLite: literal(datetime.now(UTC).replace(tzinfo=None), DateTime())  (single process, one clock)
def db_utcnow_plus(bind: Bindish, seconds: float) -> ColumnElement[datetime]
    # PG: db_utcnow(bind) + literal(timedelta(seconds=seconds), Interval())
    # SQLite: literal(now + timedelta(seconds=seconds), DateTime())
def require_sqlite_returning() -> None  # raises RuntimeError if sqlite3.sqlite_version_info < (3, 35)
```
`routes/admin_insights.py:_is_postgres` and `db/upsert.py` switch to `is_postgres`. This is
mechanical; the callers are those two files only.

### 4.3 `mate.api.db.ha_ids` (new): one registry, no ad-hoc numbers or names
```python
class LockNs(IntEnum):               # first arg of pg_advisory_[xact_]lock(int4, int4); never reuse a value
    MIGRATIONS      = 0x4D01         # key 0                                  (01 env.py)
    LEADER          = 0x4D02         # key = leader name                      (04 coord/leader.py)
    MODULE_RUN      = 0x4D03         # key = f"{log_id}:{module_id}"          (02 coordinator)
    STORAGE_DIR     = 0x4D04         # key = storage_generations.key          (04 storage)
    HUB_USE         = 0x4D05         # key = f"{user_id}:{rev_id}"            (04)
    STAGING_ARCHIVE = 0x4D06         # key = f"{user_id}/{token}"             (04)
    SAMPLE_SEED     = 0x4D07         # key = user_id                          (04)
    WATCH_SCAN      = 0x4D08         # key = watch_id                         (04)
    WEB_SESSION     = 0x4D09         # reserved for the web track (node uses the same number)
    LOG_DATA        = 0x4D0A         # key = log_id                           (04, all whole-log writers)
    RATE_LIMIT      = 0x4D0B         # key = f"{scope}:{subject}"             (04 MCP limits)
    OFFLOAD_USER    = 0x4D0C         # key = user_id                          (02 offload slots)
    RUN_RECONCILE   = 0x4D0D         # key 0                                  (02 reconcile_runs)
    BUS_COMMIT      = 0x4D0E         # key 0                                  (03 durable publish)
    TEST_TEMPLATE   = 0x4D7F         # key 0, test harness only

class Channel(StrEnum):              # LISTEN/NOTIFY channel names
    BUS          = "mate_bus"            # 03
    JOBS_READY   = "mate_jobs_ready"     # 02
    JOB_CONTROL  = "mate_job_control"    # 02 (cancel/kill)
    JOB_CONFIG   = "mate_job_config"     # 02 (worker_concurrency, claims_paused)
    OFFLOAD_FREE = "mate_offload_free"   # 02

SETTING_CLAIMS_PAUSED = "jobs.claims_paused"
SETTING_WORKER_CONCURRENCY = "worker_concurrency"
SETTING_MAINTENANCE = "platform.maintenance"

def lock_args(ns: LockNs, key: str | None) -> tuple[str, dict[str, object]]:
    """SQL fragment and params: '(:ns, hashtext(:key))' or '(:ns, 0)' for key None."""
```
The SQL form is always `pg_advisory_[xact_]lock(:ns, hashtext(:key))`, or `(:ns, 0)` for the fixed-key
namespaces. The key is hashed in SQL, never in Python (spec 04's blake2b `lock_key()` is dropped), so
Python, psycopg worker threads and node agree. `mate.api.coord` imports `LockNs` from here; there is
no `coord/namespaces.py`, no `jobs/queue.LockNS` and no `db/advisory_keys.py`. A new namespace or
channel is added here, in the PR that introduces it, by the step that owns `ha_ids.py` in that wave
(00-overview §5).

### 4.4 Schema (§3.6) and ORM class names (§3.7)
These are frozen once F3 merges to `main`. Any later need is a new additive revision `0020_*` and
later, which follows the expand-only rule.

### 4.5 Test interfaces
- Markers `pg` and `pg_parity`. Env `MATE_TEST_DB` and `MATE_TEST_PG_URL` (§3.2).
- Fixtures in `apps/api/tests/pg/conftest.py` (§3.2 table).
- `apps/api/tests/pg/harness.py`:
```python
@dataclass(frozen=True)
class PgDatabase:
    name: str; host: str; port: int; user: str; password: str
    def url(self, driver: Literal["asyncpg", "psycopg"] = "asyncpg", *, port: int | None = None) -> str
    async def execute(self, sql: str, *args: object) -> str
    async def fetch(self, sql: str, *args: object) -> list[asyncpg.Record]
    async def fetchval(self, sql: str, *args: object) -> object
    async def terminate_backends(self, *, application_name: str | None = None) -> int

class FlakyProxy:
    port: int; connections_total: int; connections_open: int
    def cut(self) -> None; def restore(self) -> None
    def outage(self) -> contextlib.AbstractContextManager[None]
    def close(self) -> None

class TestIdP:
    issuer: str; jwks_url: str; audience: str
    def token(self, user_id: str, *, roles: tuple[str, ...] = ("user",),
              email: str | None = None, ttl_s: int = 900) -> str
    def env(self) -> dict[str, str]

class FakeS3:
    endpoint: str; bucket: str
    def env(self) -> dict[str, str]
    def client(self) -> Any            # boto3 S3 client against the fake

@dataclass
class Instance:
    name: str; role: str; instance_id: str; data_dir: Path; uds: Path; log_path: Path
    def client(self, token: str | None = None) -> httpx.AsyncClient
    async def wait_healthy(self, timeout_s: float = 60.0) -> None
    def sigterm(self) -> None; def sigkill(self) -> None
    async def wait_exit(self, timeout_s: float) -> int
    def logs(self, tail: int = 200) -> str

class Cluster:
    def __init__(self, db: PgDatabase, tmp_path: Path, *, idp: TestIdP, proxy: FlakyProxy,
                 s3: FakeS3 | None = None, modules: tuple[str, ...] = ("sample_mod",),
                 base_env: Mapping[str, str] = {}) -> None
    async def start(self, name: str, *, role: Literal["api", "worker", "all"] = "all",
                    env: Mapping[str, str] = {}) -> Instance
    async def restart(self, inst: Instance, *, keep_data: bool, env: Mapping[str, str] = {}) -> Instance
    async def stop_all(self) -> None
    def token(self, user_id: str, roles: tuple[str, ...] = ("user",)) -> str

async def wait_until(pred: Callable[[], Awaitable[bool]], *, timeout_s: float,
                     interval_s: float = 0.05, what: str) -> None
```
- `mate-api --uds PATH` (cli flag). It binds a Unix socket instead of host/port and keeps the
  shutdown probe.

### 4.6 Requirements this track places on others (part of the contract)
- **State-storage track (04, owner of `db/engine.py`)**: the asyncpg `connect_args` sets
  `server_settings={"application_name": f"{kind}:{instance_id()}"[:63], "timezone": "UTC"}` with
  `kind` in `app | coord | sync | listen | alembic` (one per pool, spec 04 §3.2.2 and spec 03 §3.4).
  The harness's `terminate_backends(application_name=...)` matches the instance id as a suffix
  (`application_name LIKE '%:' || :id`), so it kills every pool of that instance.
- **Infra track**: the migrate Job (ArgoCD Sync hook, wave 0, spec 07 §3.10) runs `mate-api-migrate`
  (spec 04 `db/migrate.py`: a thin wrapper around `alembic -c apps/api/alembic.ini upgrade head`) with the env vars from §3.5. The Patroni bootstrap creates login role `mate_web` before the first
  migration, or the infra Job re-runs `GRANT SELECT, INSERT, UPDATE, DELETE ON web_sessions TO mate_web`
  (idempotent). Patroni `postgresql.parameters.timezone: UTC`. The DSN goes directly to the primary
  (no PgBouncer), because LISTEN, session advisory locks and the migration lock need a session.
- Env vars introduced here: `MATE_INSTANCE_ID`, `POD_NAME` (read only), `MATE_MIGRATION_CONNECT_TIMEOUT_S`,
  `MATE_MIGRATION_LOCK_TIMEOUT_MS`, `MATE_ALLOW_DESTRUCTIVE_DOWNGRADE`, and for tests
  `MATE_TEST_DB` and `MATE_TEST_PG_URL`.

---

## 5. Work breakdown (ordered, PR-sized)

Each PR runs `make check-changed`. PRs touching CI files select the full suite by design.

### F1. Postgres lane + backend switch + parity guard
Files:
- `scripts/ci/pg_up.sh` (new)
- `Makefile` (`ci-pg`, help text)
- `.github/workflows/ci.yml` (`pg` job, `run_pg` output, gate `needs` + tuple)
- `scripts/ci/plan.py` (`LANES`, `pg` rules, output, summary)
- `scripts/ci/run_lanes.py` (lane command)
- `scripts/ci/backtest.py` (`test_owner` for `apps/api/tests/pg/`)
- `scripts/ci/test_plan.py`
- `apps/api/pyproject.toml` (markers)
- `apps/api/tests/conftest.py` (`MATE_TEST_DB` branch, deselect hook, terminal summary, `sync_url`)
- `apps/api/tests/pg/__init__.py`, `apps/api/tests/pg/_db.py`, `apps/api/tests/pg/conftest.py` (server/template/db fixtures only)
- `apps/api/src/mate/api/db/dialect.py` (at least `sync_url` and `is_postgres`; the clock helpers can follow in F3)
- `apps/api/tests/test_migrations_parity.py` (new)
- `docs/ci/README.md` (lane table, diagram, measurements)
- `AGENT.md` (one line under Commands: `make ci-pg`, markers)

Tests:
- `test_plan.py::test_api_source_selects_pg_lane`: protects against an api change that skips the PG lane.
- `test_plan.py::test_web_only_and_guide_only_do_not_select_pg`: keeps the lane from becoming always-on.
- `test_plan.py::test_full_trigger_selects_pg`: covered by the existing parametrised full test once `LANES` grows. Extend its assertion rather than adding a new test.
- `test_migrations_parity.py::test_models_match_migrations` (marked `pg_parity`): `alembic upgrade head` into an empty DB (SQLite tmp file; on PG, `pg_empty_db`), then
  `alembic.autogenerate.compare_metadata(MigrationContext, Base.metadata)` must return no
  table/column/index diffs. `compare_type=False` in this PR. Every pre-existing diff it finds is either
  fixed in a migration (in 0019 if it is the same release) or listed in `KNOWN_DRIFT` with a reason.
  The list must only ever shrink. This protects against a model column that exists in tests
  (`create_all`) but not in prod (migrations), which is how the SQLite-only suite would let an HA
  column silently miss production.
- `pg/test_pg_harness_db.py::test_clone_is_isolated`: a write in one `pg_db` is invisible in another. Protects test isolation under xdist.
- Initial `pg_parity` markers on the §3.2 set that pass.

Verify: `make ci-pg` locally and in CI. Report pg job wall time, critical path and runner minutes
before and after, plus the `backtest.py` lane mix and owner recall (100 %). Run
`uv run --extra dev pytest scripts/ci/test_plan.py`. Check that `make test` without PG prints the
deselection line and passes.

### F2. Migration runner safety
Files: `apps/api/alembic/env.py`, `apps/api/src/mate/api/db/ha_ids.py` (new, `LockNs` at least
`MIGRATIONS`, `TEST_TEMPLATE`), `apps/api/src/mate/api/instance.py` (new),
`apps/api/tests/pg/test_alembic_runner.py` (new), `apps/api/tests/test_migrations_expand_only.py` (new).

Tests:
- `test_concurrent_upgrades_serialise` (pg): two `alembic upgrade head` subprocesses on `pg_empty_db` started together. Both exit 0, and `alembic_version` holds exactly one row = head. Protects against concurrent replicas/Jobs racing guarded DDL ("relation already exists").
- `test_upgrade_waits_out_db_outage` (pg): the migration's DSN points at `pg_proxy` in `cut()`. Restore after 3 s. The subprocess exits 0. Protects the migrate Job starting during a failover.
- `test_ddl_fails_fast_behind_long_transaction` (pg): a test connection holds `LOCK TABLE jobs IN ACCESS SHARE MODE` in an open transaction. The upgrade from 0018 to head exits non-zero within lock_timeout + 5 s, and a concurrent `SELECT 1 FROM jobs` from a third connection is not blocked. Protects against the lock-queue pile-up taking the API down during a rollout.
- `test_migrations_expand_only` (sqlite lane, AST scan of revisions ≥ 0019): any `drop_table`, `drop_column`, `rename_table`, `alter_column(nullable=False | new_column_name= | type_=)` inside `upgrade()` fails unless the docstring has a `Contract:` line. Protects old pods during RollingUpdate.
- `test_instance_id_env_and_default`: env override is validated, the default fits ≤ 64 characters and is stable within the process. Protects against a column overflow on `jobs.worker_id` (String(64)) and every other `String(64)` identity column in §3.6.

Verify: `make ci-pg`, then `make lite` boots (the SQLite path is unchanged).

### F3. Migration 0019 + models + clock helpers
Files: `apps/api/alembic/versions/0019_ha_foundation.py` (new), `apps/api/src/mate/api/db/models.py`,
`apps/api/src/mate/api/db/dialect.py` (`db_utcnow`, `db_utcnow_plus`, `require_sqlite_returning`),
`apps/api/src/mate/api/db/ha_ids.py` (full registry as in §4.3), `apps/api/src/mate/api/routes/admin_insights.py`
+ `db/upsert.py` (use `is_postgres`), `apps/api/tests/test_ha_foundation_migration.py` (new, `pg_parity`).

Before writing: run `SELECT count(*) FROM jobs` on the VM DB to decide between single and batched
backfill (§3.6 f). Collect sign-off on the table list from the owners of every track (§7 Q1).

Tests (all in `test_ha_foundation_migration.py`, run on both backends via `pg_parity` unless noted):
- `test_0019_roundtrip`: upgrade 0018→0019→downgrade→upgrade on an empty DB. The schema equals models (reuses the parity comparator), and the downgrade leaves exactly the 0018 schema. Protects the rollback path in staging.
- `test_0019_old_writer_insert_and_update_jobs`: after upgrade, the exact 0018-era `INSERT INTO jobs (id, user_id, type, title, payload_json, status, progress_current, priority, created_at) VALUES (...)` and `UPDATE jobs SET status='running', started_at=...` succeed, and the row reads `attempt=0, max_attempts=1, worker_id NULL, settled_at NULL`. Protects the mixed-version window.
- `test_0019_backfills_log_id`: seeded 0018 jobs with `payload_json.log_id` (valid), a missing one, and a non-36-char one map to `log_id`/NULL/NULL. A second upgrade run changes nothing. Protects `cancel_for_logs` becoming SQL on a wrong column.
- `test_bigint_ids_autoincrement`: insert into `bus_events` without `id` on SQLite and PG. Ids are increasing and non-null. Protects the SQLite BIGINT-not-rowid trap.
- `test_0019_pg_storage_params_and_grant` (pg only): `pg_class.reloptions` for `jobs`, `bus_events`, `web_sessions`, `rate_limit_buckets` holds the values from §3.6. With role `mate_web` created before the upgrade, `has_table_privilege('mate_web','web_sessions','UPDATE')` is true and `has_table_privilege('mate_web','jobs','SELECT')` is false. Protects least privilege for the web role.
- `test_0019_downgrade_refuses_with_live_sessions` (pg only): a row in `web_sessions` makes the downgrade raise unless `MATE_ALLOW_DESTRUCTIVE_DOWNGRADE=1`.
- `test_db_utcnow_is_utc_under_non_utc_session` (pg only): `SET TIME ZONE 'Europe/Berlin'`, then `SELECT db_utcnow` is within 2 s of `datetime.now(UTC)` naive. Protects leases against a 1-hour shift that would make the reaper requeue every running job.
- `test_db_utcnow_plus_orders_correctly` (both): `db_utcnow_plus(bind, 90) > db_utcnow(bind)`, compared in SQL. Protects the SQLite string-compare path.
- `test_claim_index_is_partial` (pg only): `pg_indexes.indexdef` of `ix_jobs_claimable` contains `WHERE ((status)::text = 'queued'::text)`. This is a cheap guard that the claim index stays small.

Verify: `make ci-pg`, `make check-changed`, `make lite` (migrates SQLite to 0019, app boots, an import
works). Deploy to the VM compose stack (Postgres) as its own release before any code uses the new
schema (expand first).

### F4. Multi-process harness
Files: `apps/api/src/mate/api/cli.py` (`--uds`), `apps/api/pyproject.toml` (dev dep `moto[server]`),
`uv.lock`, `apps/api/tests/pg/harness.py` (new), `apps/api/tests/pg/conftest.py` (proxy/idp/s3/cluster
fixtures), `apps/api/tests/pg/test_harness_smoke.py` (new).

Tests: the four smoke tests in §3.3. Each names the harness behaviour it protects: shared DB with
real auth, independent processes, recovery after an outage, and no silent auth bypass. Also
`test_cli_uds_serves_health`, in the api lane, no PG: `mate-api --uds` answers `/health`. This
protects the new flag, the only production-code change in F4.

Verify: `make ci-pg` and its measured time (budget §3.1). Run the harness smoke file 20 times
locally (`pytest --count` is not installed, so a shell loop) with zero failures before merge. A
flaky harness poisons every later track, and CLAUDE.md forbids retries.

### F5. PG parity widening (one PR per finding)
For each file of the §3.2 set that failed on PG in F1: a PR that fixes the production code (a real
Postgres bug), adds `pg_parity` to the file, and states the bug in the commit message. If a fix
changes a shared contract, the commit message lists its callers (CLAUDE.md). Finished when the whole
§3.2 set carries the marker and the lane is still within budget.

### F6. Hand-off docs
`docs/k8s/ha/README.md` (or this file, §4 kept current): the migration rules (§3.5), how to write a
multi-process test (a skeleton using `cluster`), and the `ha_ids` registry rule. Update
`docs/DEPLOY.md` with the env.py migration env vars and the "never downgrade 0019 in prod" note.

Dependency order: F1 → F2 → F3. F4 can run in parallel with F3 once F2 merges. F5 runs in
parallel with everything after F1. Other tracks can start on top of F3 (schema) and F4 (harness).
The jobs, bus and storage multi-process tests need F4.

---

## 6. SQLite / lite-mode behaviour

0019 migrates on SQLite (`make lite` runs `alembic upgrade head`; tests use `create_all`). Every
table exists. What the app does with each on SQLite is decided by the owning track. The required
fallback is:

| Object | SQLite / lite behaviour |
|---|---|
| `jobs` new columns + partial indexes | Used. Single process. The claim is `UPDATE … RETURNING` without `SKIP LOCKED` (writers serialise). Needs SQLite ≥ 3.35 (`require_sqlite_returning()` at startup when the backend is SQLite). Leases and heartbeats are written but there is no second process to reap them |
| `job_workers`, `job_queue_pauses`, `job_offload_leases`, `job_log_lines`, `pod_heartbeats`, `log_module_runs.row_version` | Used as on PG (plain SQL, no PG features) |
| `bus_events`, `bus_meta` | Created, unused. The bus stays in-process on SQLite. Postgres-only feature with this documented fallback |
| `web_sessions` | Created, unused. Web uses `SESSION_STORE=file` in dev/lite. The table is PG-only by design (web connects to Postgres) |
| `rate_limit_buckets`, `rate_limit_leases` | Created, unused. SQLite keeps today's in-memory buckets and semaphores (spec 04 §3.7.2-3, PG-only feature with documented fallback) |
| `storage_generations` | Unused in `STORAGE_MODE=local` (lite). Used whenever `STORAGE_MODE=s3`, on either backend |
| `scheduler_ticks`, `coord_leaders` | Claims work on SQLite (single writer). The leader is always this process (no advisory locks on SQLite: `is_postgres` false means the lock is an in-process `asyncio.Lock`, spec 04 §3.2) |
| `watched_folders.scan_*` | Used. The CAS claim works on SQLite |
| PG storage params, GRANT | Skipped on SQLite (dialect guard) |
| `db_utcnow*` | The Python clock (one process, one clock) |
| env.py lock / timeouts | Not applied on SQLite. Unchanged lite behaviour |

The SQLite api lane keeps proving all of this. Every `pg_parity` file and every migration test
except those explicitly marked pg-only also runs on SQLite.

---

## 7. Risks & open questions

Risks:
- R1. **Unknown drift between `models.py` and migrations.** It has never been checked
  (`conftest.py:63-65` uses `create_all`). `test_models_match_migrations` may fail on day one.
  Mitigation: fix real drift in 0019 (same release) or document it in a shrinking `KNOWN_DRIFT`
  list. Never loosen the comparator to green.
- R2. **Existing code that fails on Postgres.** The `pg_parity` set may expose prod bugs that no test
  has caught. Mitigation: F5, one fix PR per finding. The marker is only applied after the fix.
- R3. **Lane time over budget.** Container start, template build and process boots add up.
  Mitigation: the measure-first rule, trimming the `pg_parity` set by `--durations` (not the `pg`
  tests), and keeping fixture modules minimal (`sample_mod`) in harness boots.
- R4. **Harness flakiness.** Mitigation: Unix sockets (no port races), deadline-based condition
  waits, logs attached on failure, the 20× local loop gate in F4. Any flake is a harness bug fixed at
  its root, never retried.
- R5. **0019 freezes early.** A table missed now becomes `0020`. That is harmless (additive), but a
  column *shape* mistake (for example `storage_generations.key` too short) needs a contract migration
  later. Mitigation: sign-off by each track owner before F3 merges (Q1).
- R6. **Downgrade loses data** in `web_sessions`, `bus_events` and the rest. Mitigation: the refusal
  guard, and the documented rule that prod never downgrades. Rollback = old code on the new schema.
- R7. **moto ≠ the uni S3.** ETag, list consistency and multipart behaviour can differ.
  Mitigation: harness tests assert app-level coherence only. The staging drill (infra track) runs
  against the real endpoint.
- R8. **The harness cannot reproduce async-replication commit loss or a primary clock jump.**
  Mitigation: the staging Patroni drill. All fencing uses CAS on `(worker_id, attempt)` and
  `coord_leaders.epoch`, not timing.

Open questions (owner in brackets):
- Q1. Column sign-off: **resolved by 00-overview** (§3.6 is the merged list from specs 02, 03, 04,
  05). `mcp_sessions`, `bus_consumer_offsets`, `leader_leases`, `rate_limits` and `bus_events.tx_id`
  are dropped. Track owners still review the PR, but may only request shape fixes, not new tables.
- Q2. Bus epoch: **resolved**: derived from `pg_postmaster_start_time()` and the database oid (spec 03 §3.4), no seed row.
- Q3. Web PG tests: **resolved**: `*.pg.test.ts` run in `make ci-pg` (node setup added to the `pg` job
  in web step W1) with `MATE_TEST_PG_URL`; the planner adds `pg` for `apps/web/lib/session/**` and
  `apps/web/auth.ts`.
- Q4. The production `jobs` row count decides single vs batched backfill (F3 pre-step).
- Q5. Does the migrate Job also need `MATE_MIGRATION_LOCK_TIMEOUT_MS` raised for the
  data-migration rehearsal (dump/restore, then upgrade)? Default 5 s is fine for an idle DB [infra].

What this track needs from other areas:
- DB-resilience: `application_name` = `instance_id()` and `timezone=UTC` in `connect_args` (§4.6).
- Infra: role `mate_web`, Patroni `timezone: UTC`, a primary-direct DSN (no PgBouncer), and a
  migrate Job running the §3.5 command.
- Every track: put new advisory-lock namespaces and NOTIFY channels in `db/ha_ids.py`. Do not write
  migrations that touch 0019's objects before F3 merges. After that, only additive `0020+`.
