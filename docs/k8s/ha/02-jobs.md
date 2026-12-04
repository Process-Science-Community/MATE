# 02 — Job runtime: full HA

Status: spec, branch `k8s/ha-foundation`, 2026-12-03. Scope decided (not revisited here): full HA,
true zero downtime, Postgres only (no Redis), Patroni PG16, `STORAGE_MODE=s3`, worker Deployment
with `replicas >= 2`. All paths below are relative to `apps/api/src/mate/api/` unless they start
with `apps/`, `docs/`, `deploy/` or `modules/`.

Sibling tracks referenced: **bus** (event bus / SSE replay), **db** (DB failover + migrations
Job), **storage** (S3 coherence), **singletons** (leader / periodic work), **deploy** (Kustomize,
ArgoCD), **images**, **test-infra** (Postgres CI lane). Where a sibling does not deliver, the
fallback is stated.

---

## 1. Goal & non-goals

### Goal
- Any number of worker pods (`MATE_ROLE=worker`) run jobs from one Postgres-backed queue.
  Any number of api pods (`MATE_ROLE=api`) submit, cancel, pause and observe them.
- No job is run by two pods at once except in the explicitly accepted Patroni-async-rollback
  case (section 3.9); every terminal write is fenced.
- A worker pod that dies (SIGKILL, OOM, node loss) loses its jobs for at most
  `JOB_LEASE_TTL_SECONDS` (90 s); resumable jobs are re-run elsewhere, others fail with a
  clear error. No other pod's jobs are touched (today every boot fails every `running` row).
- A worker rollout (SIGTERM) drains: it stops claiming, lets running jobs finish for
  `JOB_DRAIN_SECONDS`, then requeues resumable work and fails the rest.
- Cancel / kill / timeout / pause / global drain work from any pod.
- The processing coordinator (`modules/processing.py`) is correct with N processes: one
  precompute per (log, module, revision), settle exactly once, chained modules submitted once.
- A Patroni failover (~30 s) fails no job by itself.
- Cluster-wide per-user offload fairness; resumable import; admin job logs and live stats
  that work from any api pod.
- SQLite + `MATE_ROLE=all` (tests, `make lite`, compose) keeps working with the same code.

### Non-goals
- Exactly-once job execution. Handlers stay at-least-once for resumable types and
  at-most-once for non-resumable ones.
- Weighted fair queueing, priorities per tenant, job DAG scheduling beyond what the
  coordinator does today.
- Moving SSE fan-out / replay (bus track), the S3 generation protocol (storage track),
  migration execution (db track), manifests (deploy track).
- Proxying synchronous module `@route` calls from api pods to workers (api pods still load
  modules; see open question Q2).
- A PgBouncer. Advisory locks and LISTEN need session-mode connections to the primary.

---

## 2. Current behaviour (evidence)

| Area | Today | Evidence |
|---|---|---|
| Queue | In-memory `asyncio.Queue` of ids; `submit` inserts the row then `put`s the id locally. Another process never sees it. | `jobs/runtime.py:323`, `:850-898` (`put` at `:897`) |
| Claim | `_run_one` reads the row and sets `running` unconditionally; no worker id, lease, attempt. | `jobs/runtime.py:1207-1236` |
| Terminal writes | Unconditional `UPDATE ... WHERE id=` for completed/failed/cancelled/timeout; success write sits after the `finally`. | `jobs/runtime.py:1310-1396` |
| Boot reconcile | Requeues running import children, then fails **every** other `running` row cluster-wide. | `jobs/runtime.py:588-652` (fail at `:637-645`) |
| Resume | Re-`put`s queued import children into the local queue. | `jobs/runtime.py:654-688`, called `main.py:387` |
| Coordinator boot | Restarts (cancel + resubmit) any in-flight run not owned by an import child. | `modules/processing.py:966-1027`, called `main.py:390` |
| Cancel | Only `queued` rows are written; running cancel is in-memory token + task cancel + offload SIGKILL + subprocess soft/hard hooks. Read-then-write race with `_run_one`. | `jobs/runtime.py:900-956`, hooks `modules/loader.py:611-612` |
| Kill | `cancel()` + `supervisor.kill_job` + hard hook, all local. | `jobs/runtime.py:958-984`, `jobs/supervisor.py:75-84` |
| Timeout | Per-job local `asyncio.sleep(timeout)` then `cancel()`. Default 1800 s. | `jobs/runtime.py:1036-1056`, `config.py:179` |
| Bulk cancel | `cancel_for_logs` filters `payload_json["log_id"]` in Python; `cancel_for_user`, `cancel_all` loop `cancel()`. | `jobs/runtime.py:1058-1140` |
| Bulk cancel callers | hub delete, log delete (x2), user delete ("workers must stop before data is removed"). | `hub/service.py:618`, `services/log_aggregates.py:1264,1385`, `services/user_deletion.py:90` |
| Pause | `_paused_users` set + `_deferred` dict in memory. | `jobs/runtime.py:333-334`, `:824-848`, `:1193-1205` |
| Concurrency | N asyncio worker tasks (1-8, default 2); live resize via `_RETIRE` sentinel; persisted in `system_settings["worker_concurrency"]`. | `config.py:146`, `jobs/runtime.py:110-163`, `:795-822` |
| Offload caps | Process-local global + per-user `asyncio.Semaphore`s. `JobWorker` children take the same slot. | `jobs/runtime.py:400-449`, `modules/loader.py:1573-1592` |
| Progress | Publishes on every tick; DB write every `progress_persist_every`; a DB error raises into the handler and fails the job. | `jobs/runtime.py:235-286` |
| Coordinator lock | `asyncio.Lock` per (log, module); docstring states the single-process assumption. | `modules/processing.py:21-24`, `:224-233` |
| Run-row writes | Read-modify-write by PK, insert on miss; no CAS. | `modules/processing.py:297-322` |
| Settlement | Bus subscriber `_module_processing_loop` → `on_terminal_job` → `_settle` (read-then-write under the local lock), then `<module>.completed` + `_release_waiters`. | `main.py:158-176`, `modules/processing.py:721-817` |
| Analytics | Bus subscriber `_job_event_recorder_loop` records one event per terminal job. | `main.py:107-155` |
| Precompute dispatch | Loader `@on_event` runners subscribe to the local bus and call `coordinator.dispatch`. | `modules/loader.py:1484-1525` |
| Admin stats | `live_stats()` reads local qsize/tasks; `running_jobs()` local handles; `paused_user_ids()` local. | `jobs/runtime.py:761-790`, callers `routes/admin_insights.py:789`, `system/metrics.py:189`, `routes/admin_jobs.py:219` |
| Job log buffer | In-memory `OrderedDict[job_id, deque(maxlen=500)]`, 256 jobs. | `modules/job_logs.py:60-104`, writers `modules/loader.py:330`, `modules/subprocess_host.py:494`, `modules/job_worker.py:124`; reader `routes/admin_jobs.py:118` |
| Per-job SSE | `/jobs/{id}/stream` subscribes to the local bus. | `routes/jobs.py:157-219` |
| Import | Upload handler writes `original_path` on its own disk, then submits; handler opens that absolute path. Not resumable. | `routes/event_logs.py:495-560`, `ingest/dispatch.py:155-186` |
| S3 hydrate | `_hydrated` process-local set short-circuits re-download. | `storage/sync.py:32-105`; `hydrate_original` at `:108`, `:172` |
| Shutdown | Cancels all, SIGKILLs all children, no drain. | `jobs/runtime.py:690-727`, `main.py:459-509` |
| Schema | `jobs` has no `log_id`, worker, lease, attempt columns. Alembic head `0018_hub_datasets`. | `db/models.py:285-329`, `apps/api/alembic/versions/` |
| Tests | SQLite only; no Postgres in CI. | `apps/api/tests/conftest.py:44` |

---

## 3. Target design

### 3.1 Roles (`MATE_ROLE`)

| Role | Claims jobs | Heartbeat / reaper / settle sweep | Control listener | Serves user traffic | Used by |
|---|---|---|---|---|---|
| `api` | no | no | no (sends only) | yes | k8s api Deployment |
| `worker` | yes | yes | yes | `/health`, `/health/live`, `/health/ready` only (no Service routes to it) | k8s worker Deployment |
| `all` (default) | yes | yes | yes | yes | `make lite`, `make dev`, compose, tests |

Both `api` and `worker` load modules (routes need them on api; handlers on worker) and register
job handlers, so `submit`'s type check (`jobs/runtime.py:862`) is unchanged. Neither role runs a
boot reconcile any more; `_reconcile_orphan_running`, `resume_interrupted_precompute` and
`coordinator.reconcile_boot` are deleted (replaced by leases, reaper, settle sweep).

### 3.2 Data model (one Alembic revision, see 3.12 for numbering)

All timestamp columns stay naive-UTC `DateTime` like the rest of the schema. Every lease
comparison uses the **database clock** via `db_utcnow()` / `db_utcnow_plus()` from
`mate.api.db.dialect` (spec 01 §4.2; PG: `timezone('UTC', statement_timestamp())`; SQLite: a bound
Python UTC value), never a pod clock. The migration itself is `0019_ha_foundation`, owned by spec 01
step F3; the tables below are copied there verbatim and 01 §3.6 is authoritative.

#### `jobs` — added columns
| Column | Type | Null | Default | Meaning |
|---|---|---|---|---|
| `log_id` | `String(36)` | yes | — | Copied from `payload_json["log_id"]` at submit; backfilled in the migration (Python loop, like 0016). No FK (logs are deleted while cancelled jobs remain). |
| `worker_id` | `String(64)` | yes | — | `job_workers.id` of the current owner; NULL when not running. |
| `attempt` | `Integer` | no | `0` | **Fencing token.** `+1` on every claim, never decremented. |
| `max_attempts` | `Integer` | no | `1` | Requeue budget for lease loss. Set at submit (3 precompute, 2 import, 1 other). |
| `deferrals` | `Integer` | no | `0` | Claims given back unrun because the job's run scope was busy on the claiming pod (S3 mode, scope admission below; migration `0021_job_deferrals`). Crash budgets compare `attempt - deferrals`. |
| `resumable` | `Boolean` | no | `false` | Safe to re-run from the payload alone. |
| `run_after` | `DateTime` | yes | — | NULL = claimable now; backoff after a lease-loss requeue, or after a scope-busy give-back (`SCOPE_BUSY_RETRY_S`). |
| `lease_expires_at` | `DateTime` | yes | — | Owner must heartbeat before this. |
| `heartbeat_at` | `DateTime` | yes | — | Last successful heartbeat (display/debug). |
| `deadline_at` | `DateTime` | yes | — | `claim time + job_execution_timeout_seconds` (NULL if disabled). |
| `cancel_requested_at` | `DateTime` | yes | — | Set by any pod on cancel/kill of a running job. |
| `cancel_mode` | `String(8)` | yes | — | `cancel` or `kill` (kill wins over cancel). |
| `settle_claimed_at` | `DateTime` | yes | — | Terminal-hook outbox claim (3.6). |
| `settled_at` | `DateTime` | yes | — | Terminal hooks done. Backfilled `= finished_at` for existing terminal rows. |
| `log_lines_dropped` | `Integer` | no | `0` | Lines evicted from `job_log_lines` (truncation flag for the admin panel). |

Status values are unchanged: `queued | running | completed | failed | cancelled`.

#### New tables
```sql
CREATE TABLE job_workers (
  id            VARCHAR(64) PRIMARY KEY,   -- mate.api.instance.instance_id()
  pod           VARCHAR(255) NOT NULL,     -- mate.api.instance.pod_name() (POD_NAME downward API)
  role          VARCHAR(16) NOT NULL,      -- worker | all
  version       VARCHAR(64),               -- MATE_BUILD_SHA (spec 06)
  started_at    TIMESTAMP   NOT NULL,
  heartbeat_at  TIMESTAMP   NOT NULL,
  concurrency   INTEGER     NOT NULL,      -- claim slots
  offload_slots INTEGER     NOT NULL,      -- module_process_pool_size on this pod
  draining      BOOLEAN     NOT NULL DEFAULT false,
  job_types     JSON        NOT NULL,      -- registered handler types (debug / admin)
  running_json  JSON        NOT NULL       -- [{id,user_id,type,module_id,started_at,child_rss_bytes}]
);

CREATE TABLE job_queue_pauses (
  user_id   VARCHAR(36) PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  paused_at TIMESTAMP NOT NULL,
  paused_by VARCHAR(36)                    -- admin user id, NULL = self
);

CREATE TABLE job_offload_leases (
  id               VARCHAR(36) PRIMARY KEY,                               -- uuid7
  job_id           VARCHAR(36) NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  user_id          VARCHAR(36) NOT NULL,
  worker_id        VARCHAR(64) NOT NULL,
  acquired_at      TIMESTAMP   NOT NULL,
  lease_expires_at TIMESTAMP   NOT NULL
);
CREATE INDEX ix_offload_leases_user ON job_offload_leases (user_id, lease_expires_at);
CREATE INDEX ix_offload_leases_worker ON job_offload_leases (worker_id);

CREATE TABLE job_log_lines (
  job_id  VARCHAR(36) NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  seq     INTEGER     NOT NULL,                       -- per-job sequence from the single owning writer
  ts      TIMESTAMP   NOT NULL,
  level   VARCHAR(16) NOT NULL,
  event   TEXT        NOT NULL,
  fields  JSON        NULL,
  PRIMARY KEY (job_id, seq)
);
```

#### Indexes on `jobs`
Partial indexes work on both dialects (`postgresql_where=` + `sqlite_where=`):
```sql
CREATE INDEX ix_jobs_claimable     ON jobs (priority DESC, created_at, id) WHERE status = 'queued';
CREATE INDEX ix_jobs_worker        ON jobs (worker_id)                     WHERE status = 'running';
CREATE INDEX ix_jobs_log_active    ON jobs (log_id)          WHERE status IN ('queued','running');
CREATE INDEX ix_jobs_unsettled     ON jobs (finished_at)     WHERE settled_at IS NULL
                                                               AND status IN ('completed','failed','cancelled');
```
`ix_jobs_user_status` (existing) serves the per-user running count. There is no index on
`lease_expires_at` (keeps heartbeat UPDATEs HOT, spec 01 §3.6 a); the reaper scans the small
`ix_jobs_worker` set of running rows and filters `lease_expires_at < db_utcnow()`.

#### `log_module_runs` — added column
| Column | Type | Default | Meaning |
|---|---|---|---|
| `row_version` | `Integer NOT NULL` | `0` | CAS token, `+1` on every write. |
| `superseded_job_id` | `String(36)` | `NULL` | Migration 0020 (J3). While parked: the run's earlier job, cancelled but maybe still running; the release waits for it before clearing the cache. |

#### `system_settings` keys
- `worker_concurrency` (existing key, `jobs/runtime.py:110`): now the **per-worker-pod** claim
  slot count.
- `jobs.claims_paused`: `{"paused": bool, "at": iso, "by": user_id|"cli"}`. Global drain.

All additions are nullable or constant-default, so PG16 adds them without a table rewrite and old
pods keep working against the new schema (expand step). The downgrade drops them.

### 3.3 Claim (SKIP LOCKED queue)

`jobs/queue.py: claim_one(conn, worker_id, types, settings) -> ClaimedJob | None`. PG:

```sql
WITH cand AS (
  SELECT j.id FROM jobs j
  WHERE j.status = 'queued'
    AND (j.run_after IS NULL OR j.run_after <= :now)
    AND j.type = ANY(:types)
    AND NOT EXISTS (SELECT 1 FROM job_queue_pauses p WHERE p.user_id = j.user_id)
    AND (:per_user_cap = 0 OR
         (SELECT count(*) FROM jobs r WHERE r.user_id = j.user_id AND r.status = 'running')
           < :per_user_cap)
  ORDER BY j.priority DESC, j.created_at, j.id
  FOR UPDATE OF j SKIP LOCKED
  LIMIT 1
)
UPDATE jobs SET
  status = 'running', worker_id = :worker_id, attempt = jobs.attempt + 1,
  started_at = :now, finished_at = NULL, error = NULL,
  lease_expires_at = :now + make_interval(secs => :ttl), heartbeat_at = :now,
  deadline_at = CASE WHEN :timeout > 0 THEN :now + make_interval(secs => :timeout) END,
  cancel_requested_at = NULL, cancel_mode = NULL, progress_current = 0
FROM cand WHERE jobs.id = cand.id AND jobs.status = 'queued'
RETURNING jobs.*;
```
`:now` is `timezone('utc', now())` inlined (not a bind) on PG. SQLite: identical statement
minus `FOR UPDATE ... SKIP LOCKED` and with `:now`/intervals computed in Python
(`UPDATE ... RETURNING` exists since SQLite 3.35; SQLite serialises writers, so no double claim).

- **Type filter**: `:types` = `sorted(runtime._handlers)`. A pod never claims a type it cannot
  run (rolling deploy with a changed module set). The "No handler registered" branch in
  `_run_one` (`jobs/runtime.py:1218-1233`) remains only as a defensive path.
- **Scope admission** (S3 mode, HA S6; `jobs/admission.py`): the calls of one module on one log
  run one at a time per pod (`modules.cache.module_run_storage`), and a job must never wait for
  that in a claim slot. `claim_one(busy=...)` skips queued rows whose `(module_id, log_id)` is
  busy on the claiming pod (held or awaited by any call, or claimed by a running job of this
  pod); rows with either column NULL are never busy. A job that still finds its scope taken
  after the claim gives the claim back: `_run_one` before `job.started` (key already busy), or
  the job's own module call raising `ScopeBusyError` (scope taken between claim and call). The give-
  back is `queue.requeue_scope_busy`: the owner's fenced write plus `cancel_requested_at IS
  NULL`, back to `queued` with no owner, `run_after = now + SCOPE_BUSY_RETRY_S`, `deferrals +
  1`, `attempt` untouched; `job.queued` with `requeued: true, reason: "scope_busy"`. A cancel
  that reached the job wins (`cancelled`). The execution reaper never times a wait for a scope.
  Releasing a key wakes the pod's claim slots. The busy set is per pod: other pods may run the
  job meanwhile (their writes meet in the storage generation). Local mode: always empty.
- **Global drain**: `jobs.claims_paused` is not in SQL; each worker caches it (reloaded on
  `mate_job_config` NOTIFY and every 30 s) and its claim slots do not call `claim_one` while set.
- **Per-user cap** `JOB_MAX_RUNNING_PER_USER` (0 = off): approximate under concurrency (two
  workers can each see `cap-1`); the hard cap on heavy processes is the offload lease (3.8).
- **Wake-up**: after the submit commit, `pg_notify('mate_jobs_ready', '')`. Each worker LISTENs;
  a notification wakes all idle slots on that pod. Fallback poll every
  `JOB_CLAIM_POLL_SECONDS` (2 s, jittered ±25 %) because NOTIFY is lost across a failover and
  while the LISTEN connection is down. SQLite/`all`: an in-process `asyncio.Event` set by
  `submit`, plus the same poll.
- **Claim slots** replace `_worker_loop` and `_RETIRE`: slot `k` loops
  `while running and not draining: if k >= target: exit; job = claim_one(); if job: _run_one(job) else wait(wakeup | poll)`.
  `set_concurrency` raises the target and spawns slots, or lowers it and lets surplus slots
  exit after their current job.

### 3.4 Lease, heartbeat, fencing

Defaults: `JOB_LEASE_TTL_SECONDS=90`, `JOB_HEARTBEAT_SECONDS=10`. TTL must exceed Patroni
failover (~30 s) plus retry backoff; enforced `ttl >= 6 * heartbeat` at settings validation.

One heartbeat task per worker process, every `heartbeat` seconds, one transaction:
```sql
UPDATE jobs SET lease_expires_at = :now + make_interval(secs => :ttl), heartbeat_at = :now
WHERE worker_id = :worker_id AND status = 'running' AND id = ANY(:local_ids)
RETURNING id, attempt, cancel_requested_at, cancel_mode, deadline_at;

UPDATE job_offload_leases SET lease_expires_at = :now + make_interval(secs => :ttl)
WHERE worker_id = :worker_id;

UPDATE job_workers SET heartbeat_at = :now, draining = :draining, concurrency = :target,
       running_json = :snapshot WHERE id = :worker_id;    -- INSERT if rowcount = 0 (re-register)
```
- A local job whose `(id, attempt)` is missing from `RETURNING` has **lost ownership**
  (reaped, or the claim was rolled back by a failover). The worker *fences itself* for that job:
  sets the token, cancels the task, `supervisor.kill_job`, subprocess hard cancel, and marks the
  local handle `lost` so `_run_one` writes nothing and publishes nothing.
- A returned row with `cancel_requested_at` set and not yet applied locally → apply cancel
  (fallback for a missed `mate_job_control` NOTIFY).
- **Self-fence on DB loss**: if no heartbeat transaction has committed for
  `ttl - 2*heartbeat` seconds (70 s, measured on the local monotonic clock from the *start* of
  the last successful heartbeat, which is conservative), the worker kills all local jobs as
  `lost`, flips `/health/ready` to 503 (and `/health/live` stays 200) and stops claiming. When the DB returns it re-registers
  (new `job_workers` row upsert) and resumes. This guarantees the old owner has stopped before
  the reaper (at `ttl` in DB time) lets anyone else start.

**Fenced writes.** Every write a job owner makes on its row carries
`WHERE id = :id AND worker_id = :worker_id AND attempt = :attempt AND status = 'running'`:
progress persistence, terminal `completed/failed/cancelled`, drain requeue. `rowcount == 0` →
log `job_runtime.fenced_write_rejected`, publish nothing, run no terminal hook.

### 3.5 Lease-expiry reaper (leaderless)

Runs on every `worker`/`all` process every `JOB_REAPER_SECONDS` (15 s, jittered). No leader is
needed: each expired row is transitioned exactly once by whoever locks it.

```sql
WITH exp AS (
  SELECT id FROM jobs
  WHERE status = 'running'
    AND (lease_expires_at < :now
         OR (lease_expires_at IS NULL AND started_at < :now - make_interval(secs => :ttl)))  -- pre-migration rows
  ORDER BY lease_expires_at NULLS FIRST
  FOR UPDATE SKIP LOCKED LIMIT 50
)
UPDATE jobs SET
  status = CASE
    WHEN jobs.cancel_requested_at IS NOT NULL                     THEN 'cancelled'
    WHEN jobs.resumable AND jobs.attempt < jobs.max_attempts      THEN 'queued'
    ELSE 'failed' END,
  error = CASE
    WHEN jobs.cancel_requested_at IS NULL
     AND NOT (jobs.resumable AND jobs.attempt < jobs.max_attempts)
    THEN 'Worker terminated before job completed.' END,
  finished_at = CASE WHEN <terminal> THEN :now END,
  run_after   = CASE WHEN <queued> THEN :now + make_interval(secs => :backoff_for_attempt) END,
  worker_id = NULL, lease_expires_at = NULL, heartbeat_at = NULL, deadline_at = NULL
FROM exp WHERE jobs.id = exp.id
RETURNING jobs.id, jobs.status, jobs.user_id, jobs.type, jobs.module_id, jobs.attempt;
```
- `backoff_for_attempt = min(300, JOB_RETRY_BACKOFF_SECONDS * 2^(attempt-1))`, computed as a SQL
  expression on PG and in Python on SQLite.
- The error string is exactly today's `_WORKER_LOST` (`modules/processing.py:66`), moved to
  `jobs/queue.py: WORKER_LOST_ERROR` and imported by `processing.py`.
- For each returned row: publish `job.queued` (`requeued: true, attempt`) or the terminal event,
  then run terminal hooks (3.6) for terminal ones.
- An `event_log.import` row that ends `failed`/`cancelled` settles its log `importing` →
  `failed` (with the job's error, or "Import cancelled.") in the same transaction
  (`jobs/queue.py: fail_import_logs`), unless another import of that log is still
  queued/running. The owner's own terminal write and `cancel_queued` do the same, and a retry
  of a failed import reopens the log `failed` → `importing` in the new job's insert
  transaction. Migration `0022_fail_stuck_imports` settled the logs stuck before this.
- Same sweep also: `DELETE FROM job_offload_leases WHERE lease_expires_at < :now`;
  `DELETE FROM job_workers WHERE heartbeat_at < :now - interval '10 minutes'`.

### 3.6 Terminal transitions and the terminal-hook outbox

A *terminal transition* is any committed write that moves a job to `completed | failed |
cancelled`: `_run_one` (owner), queued-cancel (any pod), reaper (any worker), drain (owner).

After the commit, the process that made the transition calls
`runtime._settle_terminal(job_id)`:
1. Claim: `UPDATE jobs SET settle_claimed_at = :now WHERE id = :id AND settled_at IS NULL AND
   status IN ('completed','failed','cancelled') AND (settle_claimed_at IS NULL OR
   settle_claimed_at < :now - interval '120 seconds') RETURNING *`. No row → somebody else has it.
2. Run every registered hook in order, each in its own `try/except` (log, continue):
   `coordinator.on_terminal_job`, then `record_job_analytics` (the body of
   `_job_event_recorder_loop`, `main.py:107-155`).
3. `UPDATE jobs SET settled_at = :now WHERE id = :id`.

The **settle sweep** (worker/`all`, every 30 s) picks
`status IN terminal AND settled_at IS NULL AND finished_at < :now - 30 s` (index
`ix_jobs_unsettled`, `LIMIT 100`) and runs `_settle_terminal` for each. That covers a process
that died between the terminal commit and its hooks. Hooks are therefore at-least-once; the
coordinator hook is idempotent by CAS (3.7); analytics may double-record only on a crash inside
the 120 s claim window (accepted).

`main.py` deletes `_module_processing_loop` and the bus subscription in `_job_event_recorder_loop`;
both become hooks registered in every role (api pods make queued-cancel transitions).

Terminal bus events (`job.completed|failed|cancelled`) are still published by the transitioning
process after commit, for observers only (SSE, MCP `wait_for_job`). Nothing that *does work*
subscribes to them any more.

### 3.7 Coordinator (`modules/processing.py`)

**Lock.** `_locked(log_id, module_id)` becomes:
1. a process-local `asyncio.Lock` per key (keeps same-pod waiters off DB connections), then
2. on PG, a dedicated connection from the engine (`engine.connect()`, not a session) that runs
   `BEGIN; SET LOCAL lock_timeout = '30s'; SELECT pg_advisory_xact_lock(:ns, hashtext(:key))`
   with `ns = LockNs.MODULE_RUN` (spec 01 §4.3) and `key = f"{log_id}:{module_id}"`; held until the block
   exits, then `COMMIT`. Transaction-scoped so a crashed holder never leaks it. At most
   `COORD_LOCK_MAX_CONNECTIONS` (default 4) such connections per process (semaphore).
   SQLite: step 1 only.

**CAS on rows.** An advisory lock disappears silently when its connection dies (Patroni
failover); the holder keeps running. Every row write is therefore conditional:
- `_write_row(..., expect_version: int | None)`: `expect_version is None` →
  `INSERT ... ON CONFLICT (log_id, module_id) DO NOTHING` (dialect `insert`); otherwise
  `UPDATE ... SET ..., row_version = row_version + 1 WHERE log_id=:l AND module_id=:m AND
  row_version = :expect`. Zero rows → raise `RunRowConflict`. `_ensure_one` catches it once,
  re-reads and re-evaluates; a second conflict propagates (logged by callers, row is in a
  consistent state written by the winner).
- `_read` returns `row_version`.
- `_settle`: single statement
  `UPDATE log_module_runs SET status=:s, error=:e, finished_at=:f, row_version=row_version+1
   WHERE log_id=:l AND module_id=:m AND job_id=:job_id AND status IN ('queued','running')
   RETURNING row_version`. No row → already settled or superseded: return without publishing,
  without `<module>.completed`, without `_release_waiters`. This makes settle exactly-once even
  with the hook running twice.
- The submitted job id and cache clear ordering stay as today (`processing.py:487-512`):
  cancel old → clear cache → submit → write row. If the write then hits `RunRowConflict`, the
  just-submitted job is cancelled (`runtime.cancel`) before re-evaluating, so no orphan job runs.

**Cancel inside `_ensure_one`.** `runtime.cancel(old_job_id)` is now a request (3.10). That is
sufficient for the row (the old job id no longer matches, so its settle is a no-op), but the
old job is not fenced from the *cache*: it may still write result files until its owner applies
the cancel (NOTIFY latency, worst case 1 heartbeat + subprocess grace). Mitigation: module result writes for a job check
`handle.cancelled` before `ResultCache` writes (existing cooperative poll in
`ctx.progress`), and the storage track's fenced persist rejects writes from a non-current
generation. Residual risk listed in 7.

**Reconcile.** `reconcile_boot` is replaced by `reconcile_runs()` run by the settle sweep every
60 s on worker/`all` pods under `pg_try_advisory_xact_lock(LockNs.RUN_RECONCILE, 0)` (skip if
another pod holds it). For each in-flight `log_module_runs` row:
- `job_id IS NULL` (waiting) → `_ensure_one` (idempotent).
- job missing (pruned) → `_ensure_one(restart=True)`.
- job terminal and `settled_at IS NOT NULL` but row still in flight → `_settle` (CAS).
- job `queued`/`running` → leave alone (never cancel a job with a live lease).
- job terminal, unsettled → leave to the settle sweep.
Change vs today: a run whose job failed with `WORKER_LOST_ERROR` (after exhausting
`max_attempts`) settles as `failed` instead of being restarted once at boot; the reaper has
already retried it `max_attempts` times.

**Unchanged per pod:** `schedule_refresh` debounce (`processing.py:695-707`). Two api pods may
both refresh one log; `_ensure_one` is idempotent for fresh rows. Lost debounces only leave rows
`stale`.

**Dispatch.** `dispatch` stays driven by local-scope bus delivery of `log.imported` /
`ocel.imported` / `<module>.completed` (requirement on the bus track, section 4.6).

### 3.8 Offload slots

- **Per pod (memory guard)**: the global `asyncio.Semaphore` of size `module_process_pool_size`
  stays process-local. In k8s, `MODULE_PROCESS_POOL_SIZE` is set explicitly from the pod's memory
  limit (auto-sizing reads node capacity, not the cgroup).
- **Per user, cluster-wide**: `_offload_slot(user_id)` on PG acquires a row in
  `job_offload_leases` **before** the pod semaphore (a waiting user slot must not hold a pod
  slot):
  ```sql
  BEGIN;
  SELECT pg_advisory_xact_lock(:ns_offload, hashtext(:user_id));
  INSERT INTO job_offload_leases (id, job_id, user_id, worker_id, acquired_at, lease_expires_at)
  SELECT :id, :job_id, :user_id, :worker_id, :now, :now + make_interval(secs => :ttl)
  WHERE (SELECT count(*) FROM job_offload_leases
         WHERE user_id = :user_id AND lease_expires_at > :now) < :per_user_cap
  RETURNING id;
  COMMIT;
  ```
  No row → wait for `mate_offload_free` NOTIFY (payload `user_id`) or 1 s jittered poll, retry.
  Release: `DELETE ... WHERE id = :id` + `pg_notify('mate_offload_free', :user_id)`.
  `per_user_cap = max_offloads_per_user or module_process_pool_size` (existing semantics,
  `jobs/runtime.py:400-406`). Leases are heartbeated with the job (3.4), cascade-deleted with
  the job, and reaped when expired.
- A DB error while acquiring retries with backoff (does not fail the job); while waiting the job
  stays cancellable (token polled each retry).
- SQLite/`all`: today's two local semaphores, unchanged.
- `offload_slot()` / `run_offloaded()` signatures unchanged; `JobWorker` keeps using
  `offload_slot()` (`modules/loader.py:1591`).

### 3.9 Failure modes

| Event | Behaviour |
|---|---|
| **Worker pod SIGKILL / OOM / node loss** | Children die by PDEATHSIG / parent-death pipe (`jobs/proc_guard.py`). Leases expire ≤ 90 s; another worker's reaper requeues resumable (`attempt < max_attempts`) with backoff, fails the rest with `WORKER_LOST_ERROR`, runs terminal hooks. Run rows settle via the hook (CAS). Other pods' jobs untouched. |
| **Offload child OOM** | Children set `oom_score_adj=1000` (J12) so the cgroup OOM killer picks the child; the job fails with the existing offload-killed error; the worker survives. |
| **Graceful SIGTERM (rolling worker deploy)** | 3.11 drain. New pod (`maxSurge=1`) claims while old drains. |
| **api pod SIGTERM** | No job state. In-flight `submit` either committed (job exists) or not (client got an error). |
| **Patroni failover (~30 s)** | All runtime DB calls retry transient errors with jittered backoff (`db/resilience.py: with_db_retry`, spec 04 S2). Claim slots back off; heartbeat retries; self-fence only after 70 s without a heartbeat (> failover). Progress persistence is best-effort and never fails the job (fixes `jobs/runtime.py:273-286`). Terminal writes retry up to `JOB_TERMINAL_WRITE_DEADLINE_SECONDS` (120 s); if the lease was reaped meanwhile, the fenced write is rejected — correct. LISTEN reconnects, then runs one immediate claim poll + heartbeat. Advisory xact locks die with their connection; CAS (3.7) is the guard; the interrupted `_ensure_one` fails, callers retry (HTTP 503 from db track). |
| **Async-replication rollback after failover** | A committed claim can vanish: row is `queued` again while the old owner runs it. Next heartbeat returns no row → owner fences the job; another worker re-runs it. A lost terminal write: row stays `running` owned by a worker that dropped it → heartbeat does not extend it → reaper requeues/fails it. **Accepted**: a resumable job can run twice; a non-resumable job can be reported failed although it completed. Infra track should enable Patroni `synchronous_mode` (Q4) to remove this. |
| **Mixed-version window (rolling)** | Type filter prevents claiming unknown types. Payload rule: a handler change that old pods cannot read must change the job type string (`event_log.import` → `event_log.import.v2`). Control NOTIFY payloads carry `"v": 1`; unknown versions/fields are ignored. Schema follows expand/contract (db track). `job_workers.version` shows skew in admin. |
| **First DB-queue release** | Old in-memory runtime and new claiming runtime must never overlap (old `_run_one` flips status unconditionally, `jobs/runtime.py:1234`). The VM→k8s cutover is dump/restore, so k8s never runs the old version. On the VM the release is a plain restart. Pre-migration `running` rows (no lease) are reaped after `ttl` (3.5). |
| **Two api pods race `ensure` for one (log, module)** | Advisory lock serialises; CAS catches a lock lost to failover. One job submitted. |
| **Worker settles while api ensures** | Same lock + CAS; settle of a superseded job id matches no row. |
| **Cancel lands on api pod, job on worker** | Row flag + NOTIFY; owner applies; heartbeat poll is the fallback (≤ 10 s). |
| **Cancel of a job whose owner died** | Flag set; reaper turns it into `cancelled`. |
| **DB unreachable at submit** | 503 via `install_db_error_handlers` (spec 04 S2); nothing enqueued. |
| **NOTIFY queue full / lost** | Every NOTIFY has a poll fallback (claim 2 s, cancel 10 s via heartbeat, offload 1 s, config 30 s). |
| **All workers down** | api keeps accepting; jobs wait `queued`. Admin stats show `live_workers = 0`. |

### 3.10 Cross-replica cancel / kill / timeout / pause / drain

`cancel(job_id)` / `kill(job_id)` on any pod (`jobs/control.py`):
1. `UPDATE jobs SET status='cancelled', finished_at=:now WHERE id=:id AND status='queued'
   RETURNING user_id, type, module_id` → if a row: publish `job.cancelled {reason:"queued"}`,
   `_settle_terminal`, return `True`. Closes today's read-then-write race.
2. Else `UPDATE jobs SET cancel_requested_at = COALESCE(cancel_requested_at, :now),
   cancel_mode = CASE WHEN :mode = 'kill' THEN 'kill' ELSE COALESCE(cancel_mode, 'cancel') END
   WHERE id=:id AND status='running' RETURNING worker_id, attempt, module_id` → if a row:
   `pg_notify('mate_job_control', '{"v":1,"op":"cancel","id":..,"mode":..,"attempt":..}')`;
   if `worker_id == self.worker_id`, apply locally immediately. Return `True`.
3. Else `False`.

The owner's `_apply_cancel_local(job_id, mode)` is today's running-path body unchanged
(`jobs/runtime.py:925-950` for cancel, `:977-983` for kill): token, task cancel,
`_kill_offload`, subprocess soft → grace → hard, `supervisor.kill_job` for kill. It ignores
messages whose `attempt` differs from the local one.

**Timeout**: the owner keeps `_reap_after_timeout`, scheduled for `deadline_at - now` (DB
values from the claim). A requeued job gets a fresh deadline per attempt. If the owner dies the
lease handles it.

**Bulk** (same signatures, now SQL): `cancel_for_logs` uses `jobs.log_id IN (...)`;
`cancel_for_user` uses `user_id`; `cancel_all` all active. Each: one `UPDATE ... RETURNING` for
queued rows (per-row `job.cancelled` + `_settle_terminal`), one `UPDATE ... RETURNING` for
running rows, NOTIFY per running row (payload < 200 B, well under 8000 B). `cancel_for_user`
also deletes the user's `job_queue_pauses` row.

**Stopping before deleting data** (contract change): `cancel` no longer means "stopped on
return". New `wait_stopped(ids, timeout)` polls (0.5 s) until all rows are terminal. Callers
that delete files (`services/user_deletion.py:90`, `services/log_aggregates.py:1264,1385`,
`hub/service.py:618`) call the bulk cancel with `wait_seconds=JOB_STOP_TIMEOUT_SECONDS` (30):
request cancel → wait `subprocess_cancel_grace_seconds + 10` → escalate remaining to `kill` →
wait the rest → if still live, log `job_runtime.stop_timeout` with ids and proceed (residual
risk: a fenced-off zombie may write into a deleted dir; storage track's fenced persist rejects
its uploads).

**Pause** (`pause_queue`/`resume_queue`): `INSERT ... ON CONFLICT DO NOTHING` / `DELETE` on
`job_queue_pauses`, publish `job.queue.paused|resumed` (existing topics), resume also
`pg_notify('mate_jobs_ready')`. Running jobs continue (unchanged semantics). `_deferred` and
`_maybe_defer` are deleted.

**Global drain** (`jobs.claims_paused`): `set_claims_paused(paused, by)` writes the setting and
`pg_notify('mate_job_config', '{"v":1,"key":"jobs.claims_paused"}')`. Workers stop claiming;
running jobs finish. Exposed as admin route and CLI (4.5). Used by the cutover runbook and
by maintenance.

**Concurrency**: `set_concurrency(n)` persists `worker_concurrency` and NOTIFYs
`mate_job_config`; every worker applies it as its per-pod slot target. `concurrency()` returns
the persisted value cached in-process. UI wording "per worker pod" (J11).

### 3.11 Graceful SIGTERM drain (worker / all)

Lifespan teardown order for roles that claim (`main.py` `finally`, before `kill_all`):
1. `runtime.drain(JOB_DRAIN_SECONDS)`:
   a. stop all claim slots; `job_workers.draining = true` (heartbeat continues throughout);
      `/health/ready` → 503.
   b. wait until no local job runs or the timeout elapses.
   c. for each remaining job: mark local handle `released` (so `_run_one` writes nothing),
      apply local kill (token, task cancel, `supervisor.kill_job`, subprocess hard), then one
      fenced UPDATE:
      ```sql
      UPDATE jobs SET
        status = CASE WHEN resumable AND attempt < 10 THEN 'queued' ELSE 'failed' END,
        max_attempts = CASE WHEN resumable THEN max_attempts + 1 ELSE max_attempts END,
        error = CASE WHEN NOT resumable OR attempt >= 10 THEN 'Worker shut down before job completed.' END,
        finished_at = CASE WHEN NOT resumable OR attempt >= 10 THEN :now END,
        worker_id = NULL, lease_expires_at = NULL, run_after = NULL, deadline_at = NULL
      WHERE id=:id AND worker_id=:w AND attempt=:a AND status='running'
      ```
      (`max_attempts + 1`: a deploy does not consume the crash budget; `attempt` stays
      monotonic for fencing; hard ceiling 10.) Publish `job.queued {requeued:true}` or
      `job.failed` + `_settle_terminal`; NOTIFY `mate_jobs_ready`.
   d. release this pod's offload leases; delete its `job_workers` row.
2. Then today's teardown (`kill_all`, `loader.unload_all`, `runtime.stop`).

`JOB_DRAIN_SECONDS` default 0 in `all` role (fast `--reload`), 120 in the k8s worker overlay.
Deployment `terminationGracePeriodSeconds = JOB_DRAIN_SECONDS + 30`. The drain runs outside the
`_SHUTDOWN_PHASE_TIMEOUT_S` wrapper (`main.py:500-507`). uvicorn's
`--timeout-graceful-shutdown` only bounds HTTP connections; the worker pod has none long-lived.
Role `api`: no drain (no jobs); readiness/preStop per spec 03 §3.9 (`API_GRACEFUL_SHUTDOWN_S`) and spec 07.

### 3.12 Resumable import

- Upload (`routes/event_logs.py:495-560`) and watched-folder import (`ingest/watch.py`): after
  the original is on local disk, `await persist_original(user_id, log_id)` (storage track) before
  `runtime.submit`. Payload gains `original_name` (file name inside the log dir); keeps
  `original_path` for one release (mixed-version), then drop it (contract step).
- `_import_handler` (`ingest/dispatch.py:155`): resolve
  `paths.root / payload.get("original_name", Path(payload["original_path"]).name)`, then
  `await hydrate_original(user_id, log_id)` (`storage/sync.py:172`). If `handle.attempt > 1`:
  `await reset_import_outputs(user_id, log_id)` = delete everything in the log dir except
  `original.*` locally and in S3 (storage track helper), reset `process_logs` counts and status
  to `importing` (no `data_revision` bump).
- Submit with `resumable=True, max_attempts=JOB_IMPORT_MAX_ATTEMPTS (2)`.
- `JobHandle` gains `attempt: int` (read-only).
- Staged uploads (`/stage`, `ingest/staging.py`) live in S3 in `STORAGE_MODE=s3` (spec 04 S8; there
  is no RWX staging volume); the move into the log dir happens on the api pod before persist.

### 3.13 Cross-pod job log buffer

- This track owns `job_log_lines` writing and reading (spec 04 S14 does not ship a second flusher;
  it only adds the System-page metrics).
- `JobLogBuffer.append` (sync, thread-safe; `modules/job_logs.py:69`) unchanged for producers.
  It additionally assigns a per-job `seq` and queues the line for a `JobLogSink` task (worker /
  `all`) that every `JOB_LOG_FLUSH_SECONDS` (1 s) does one batched `INSERT` (best-effort: on DB
  error keep up to 2000 pending lines, then drop oldest and count them).
- Cap 500 lines per job (same as today): after a flush, if `max_seq - 500 >= min_seq`,
  `DELETE FROM job_log_lines WHERE job_id=:j AND seq <= :max_seq - 500` and
  `UPDATE jobs SET log_lines_dropped = :n`.
- Reader `routes/admin_jobs.py:104-118`: local buffer if this process has the job (fresher),
  else `SELECT ... WHERE job_id=:j ORDER BY seq DESC LIMIT :limit`; `truncated` =
  `log_lines_dropped > 0`.
- `jobs/maintenance.py: prune_old_jobs` deletes `job_log_lines` for pruned jobs explicitly
  (SQLite may run without FK enforcement).

### 3.14 Admin live stats from the DB

`live_stats()` becomes `async` and returns (existing keys preserved, new keys additive):
```python
{"concurrency": int,        # persisted per-pod target
 "live_workers": int,       # sum(concurrency) of fresh, non-draining job_workers
 "queue_depth": int,        # count(status='queued')
 "claimable": int,          # queued, not paused, run_after due
 "running": int,            # count(status='running')
 "paused_users": int,       # count(job_queue_pauses)
 "claims_paused": bool,
 "workers": [{"id","pod","version","concurrency","draining","heartbeat_age_s","running"}]}
```
`running_jobs()` stays local (the ResourceSampler, `system/metrics.py:189`, measures this
process); new `async running_jobs_cluster()` reads `job_workers.running_json` for the admin
System page. `paused_user_ids()` becomes `async` (one caller, `routes/admin_jobs.py:219`).

### 3.15 Connection budget per process (PG)

The authoritative per-pod budget is spec 04 §3.2.2 (app pool 10 + coord 6 + sync 6 + 1 shared
`PgListener` = 23). The coordinator xact locks are taken on the app pool and capped by
`COORD_LOCK_MAX_CONNECTIONS`. Patroni `max_connections: 300` (00-overview §4.7; specs 06 and 07
use the same number).

---

## 4. Public interfaces

### 4.1 Settings / env vars (`config.py`)
| Env | Field | Type | Default | Notes |
|---|---|---|---|---|
| `MATE_ROLE` | `role` | `Literal["api","worker","all"]` | `all` | |
| `POD_NAME` | — (read by `mate.api.instance.pod_name()`) | `str` | hostname | k8s: `fieldRef: metadata.name` |
| `MATE_BUILD_SHA` | `build_sha` | `str` | `dev` | baked by spec 06, shown in admin (`job_workers.version`) |
| `JOB_LEASE_TTL_SECONDS` | `job_lease_ttl_seconds` | int 30-600 | 90 | must be ≥ 6 × heartbeat |
| `JOB_HEARTBEAT_SECONDS` | `job_heartbeat_seconds` | int 2-60 | 10 | |
| `JOB_CLAIM_POLL_SECONDS` | `job_claim_poll_seconds` | float 0.2-30 | 2.0 | |
| `JOB_REAPER_SECONDS` | `job_reaper_seconds` | int 5-300 | 15 | |
| `JOB_DRAIN_SECONDS` | `job_drain_seconds` | int 0-3600 | 0 (`all`) / overlay 120 | |
| `JOB_RETRY_BACKOFF_SECONDS` | `job_retry_backoff_seconds` | float | 15 | doubles per attempt, cap 300 |
| `JOB_MAX_RUNNING_PER_USER` | `job_max_running_per_user` | int ≥0 | 0 | 0 = off |
| `JOB_PRECOMPUTE_MAX_ATTEMPTS` | `job_precompute_max_attempts` | int 1-10 | 3 | |
| `JOB_IMPORT_MAX_ATTEMPTS` | `job_import_max_attempts` | int 1-10 | 2 | |
| `JOB_STOP_TIMEOUT_SECONDS` | `job_stop_timeout_seconds` | float | 30 | used by delete flows |
| `JOB_TERMINAL_WRITE_DEADLINE_SECONDS` | — | float | 120 | |
| `JOB_LOG_FLUSH_SECONDS` | `job_log_flush_seconds` | float | 1.0 | |
| `COORD_LOCK_MAX_CONNECTIONS` | `coord_lock_max_connections` | int 1-32 | 4 | |
| existing | `worker_concurrency`, `module_process_pool_size`, `max_offloads_per_user`, `job_execution_timeout_seconds`, `subprocess_cancel_grace_seconds` | | | semantics now per worker pod (first two) / cluster-wide (per-user) |

### 4.2 Python (`jobs/runtime.py`, `jobs/queue.py`, `jobs/control.py`)
```python
# jobs/queue.py
WORKER_LOST_ERROR: Final = "Worker terminated before job completed."
SHUTDOWN_ERROR: Final = "Worker shut down before job completed."
# LockNs and Channel come from mate.api.db.ha_ids (spec 01 §4.3): MODULE_RUN, OFFLOAD_USER,
# RUN_RECONCILE; channels JOBS_READY, JOB_CONTROL, JOB_CONFIG, OFFLOAD_FREE.
# The DB clock comes from mate.api.db.dialect.db_utcnow / db_utcnow_plus.
@dataclass(frozen=True)
class ClaimedJob:
    id: str; user_id: str; type: str; title: str; subtitle: str | None
    module_id: str | None; payload: dict[str, Any]; attempt: int
    deadline_at: datetime | None; parent_job_id: str | None; log_id: str | None = None
async def claim_one(session: AsyncSession, *, worker_id: str, types: Sequence[str],
                    per_user_cap: int, ttl_s: int, timeout_s: int,
                    busy: Collection[tuple[str, str]] = ()) -> ClaimedJob | None: ...
async def requeue_scope_busy(session: AsyncSession, *, job_id: str, worker_id: str,
                             attempt: int, delay_s: float) -> bool: ...
async def heartbeat(session: AsyncSession, *, worker_id: str,
                    local: Mapping[str, int]) -> dict[str, HeartbeatRow]: ...   # id -> row
async def reap_expired(session: AsyncSession, *, ttl_s: int, backoff_s: float,
                       limit: int = 50) -> list[ReapedJob]: ...
async def fenced_update(session: AsyncSession, *, job_id: str, worker_id: str,
                        attempt: int, **values: Any) -> bool: ...

# jobs/runtime.py  (JobRuntime)
async def start(self) -> None                      # registers worker row + heartbeat (claiming roles)
async def sweep_at_boot(self) -> SweepResult       # dead owners' rows; only once the module-processing
                                                   # loop is subscribed (an aborted boot commits nothing)
async def start_claiming(self) -> None             # after loader.load_all(); no-op for role=api
async def submit(self, *, type_: str, user_id: str, title: str, payload: dict[str, Any],
                 subtitle: str | None = None, module_id: str | None = None, priority: int = 0,
                 parent_job_id: str | None = None, job_id: str | None = None,
                 resumable: bool = False, max_attempts: int = 1) -> str
async def cancel(self, job_id: str) -> bool        # True = cancelled (queued) or requested (running)
async def kill(self, job_id: str) -> bool
async def wait_stopped(self, job_ids: Sequence[str], timeout: float) -> set[str]   # still active
async def cancel_for_logs(self, log_ids: list[str], *, wait_seconds: float = 0) -> int
async def cancel_for_user(self, user_id: str, *, wait_seconds: float = 0) -> int
async def cancel_all(self, *, wait_seconds: float = 0) -> int
async def pause_queue(self, user_id: str) -> None
async def resume_queue(self, user_id: str) -> None
async def is_paused(self, user_id: str) -> bool                       # was sync
async def paused_user_ids(self) -> list[str]                          # was sync
async def set_claims_paused(self, paused: bool, *, by: str) -> None
async def claims_paused(self) -> bool
def concurrency(self) -> int                                          # cached persisted value
async def set_concurrency(self, n: int) -> int                        # persists + NOTIFY
async def live_stats(self) -> dict[str, Any]                          # was sync, shape 3.14
def running_jobs(self) -> list[RunningJobInfo]                        # local, unchanged
async def running_jobs_cluster(self) -> list[RunningJobInfo]
def add_terminal_hook(self, fn: Callable[[TerminalJob], Awaitable[None]]) -> None
async def drain(self, timeout: float) -> DrainReport
async def retry(self, job_id: str) -> str | None                      # unchanged; copies resumable/max_attempts
@property
def worker_id(self) -> str | None                                     # None for role=api

@dataclass(frozen=True)
class TerminalJob:
    id: str; user_id: str; type: str; module_id: str | None; log_id: str | None
    parent_job_id: str | None; status: Literal["completed","failed","cancelled"]
    error: str | None; started_at: datetime | None; finished_at: datetime | None

class JobHandle:           # added field
    attempt: int
```
`ModuleLoader.submit_precompute` passes `resumable=True,
max_attempts=settings.job_precompute_max_attempts`. Import passes
`resumable=True, max_attempts=settings.job_import_max_attempts`. `submit` sets
`log_id = payload.get("log_id")` when it is a `str`.

Coordinator (`modules/processing.py`):
```python
class RunRowConflict(Exception): ...
async def on_terminal_job(self, job: TerminalJob) -> None          # was payload dict
async def reconcile_runs(self) -> None                             # replaces reconcile_boot
```

### 4.3 SQL channels (Postgres `LISTEN/NOTIFY`)
| Channel | Payload (JSON, `"v":1`) | Sent by | Consumed by |
|---|---|---|---|
| `mate_jobs_ready` | `""` | submit, resume, reaper/drain requeue | worker claim slots |
| `mate_job_control` | `{"v":1,"op":"cancel","id","mode":"cancel"\|"kill","attempt"}` | any pod | owning worker |
| `mate_job_config` | `{"v":1,"key":"worker_concurrency"\|"jobs.claims_paused"}` | admin routes / CLI | all workers |
| `mate_offload_free` | `"<user_id>"` | offload release | workers waiting on that user |

NOTIFY is sent on the same connection/transaction as the write when possible
(`SELECT pg_notify(...)` inside the transaction), so it is delivered only on commit.

### 4.4 Bus topics (unchanged names; additive fields)
- `job.queued` gains `attempt: int`, `requeued: bool`.
- `job.started` gains `attempt`, `worker_id`.
- `job.completed|failed|cancelled`, `job.progress`, `job.queue.paused|resumed`,
  `module_run.updated` unchanged. All carry `user_id` (tenant invariant).

### 4.5 HTTP / CLI
- `GET /api/v1/admin/jobs/claims` → `{"paused": bool, "at", "by"}`;
  `PUT /api/v1/admin/jobs/claims {"paused": bool}` (admin role). Path avoids `/events`/`/track`.
- `GET /api/v1/system/jobs/workers` (admin) → `live_stats()["workers"]`.
- CLI `python -m mate.api.jobs.ctl claims {pause|resume|status}` and
  `python -m mate.api.jobs.ctl workers` (uses `DATABASE_URL`; for the cutover runbook / `kubectl exec`).
- `/health/ready` on worker/`all`: 503 while draining or self-fenced (registered as a readiness
  check in `routes/health.py`, spec 04 S5). `/health/live`: 503 if the claim/heartbeat loop has not
  ticked for 120 s. `/health` stays static and never touches the DB.

### 4.6 Required from other tracks
- **bus**: (a) subscribe scope `local` vs `cluster`; `@on_event` runners and `log.imported` /
  `ocel.imported` / `<module>.completed` / module domain topics delivered **local only**;
  (b) `job.*`, `job.queue.*`, `module_run.updated` **cluster** to SSE `/events`,
  `/jobs/{id}/stream` (`routes/jobs.py:157`), MCP `wait_for_job`; (c) `job.progress` coalesced
  ≤ 4/s/job and not stored for replay; (d) a shared listener
  `db/listen.py: class PgListener: async def subscribe(channel: str) -> AsyncIterator[str];
  def on_reconnect(cb: Callable[[], Awaitable[None]]) -> None`. If the bus track has not
  **Resolved**: `db/listen.py` is shipped by bus step B0 before J3 starts (00-overview §5).
- **db** (spec 04 S2): `db/resilience.py: async def with_db_retry(fn, *, op: str, deadline_s: float | None = None, ...) -> T`
  and `def is_transient_db_error(exc: BaseException) -> bool` (asyncpg
  `ConnectionDoesNotExistError`, `CannotConnectNowError`, `AdminShutdownError`,
  `ReadOnlySQLTransactionError`, SQLAlchemy `OperationalError`/`InterfaceError`,
  `DBAPIError.connection_invalidated`); DB-unavailable → 503 mapping; asyncpg
  `connect_timeout` + `target_session_attrs=read-write`; migrate Job (ArgoCD Sync hook wave 0,
  `mate-api-migrate`); the combined revision is `0019_ha_foundation` (spec 01 F3).
- **storage**: `persist_original(user_id, log_id)`; `reset_import_outputs(user_id, log_id)`
  (keep `original.*`); generation-checked hydrate so a worker reads what an api pod wrote and
  vice versa (`ResultCache.clear` on api in `_ensure_one`, results written on worker); fenced
  persist that rejects writes from a superseded job; S3-backed `/stage` (spec 04 S8).
- **singletons** (spec 04): nothing blocking (reaper and sweeps are leaderless / try-lock). The lock
  registry is `mate.api.db.ha_ids.LockNs` (spec 01 §4.3).
- **deploy**: worker Deployment (`MATE_ROLE=worker`, replicas ≥ 2, RollingUpdate
  `maxSurge: 1, maxUnavailable: 0`, `terminationGracePeriodSeconds: 150`, PDB `minAvailable: 1`,
  `POD_NAME` from `metadata.name`, explicit `WORKER_CONCURRENCY`,
  `MODULE_PROCESS_POOL_SIZE`, `JOB_DRAIN_SECONDS=120`, `DB_POOL_SIZE=8`, no Service);
  api Deployment `MATE_ROLE=api`; egress to Postgres only; Patroni `max_connections: 300`.
- **images**: tini as PID 1; `TMPDIR`, `HOME` on a disk `emptyDir` (mkdtemp sockets
  `modules/job_worker.py:65`, `ff-mod-*`, forkserver socket).
- **test-infra** (spec 01 F1/F4): the `pg` lane, `pg` marker, a fresh database per test
  (`pg_db`), `pg_engine_factory` for the in-process 2-runtime tests (two `JobRuntime` + two engines
  + two `PgListener`s), and the multi-process `cluster` harness for kill/SIGTERM tests.

---

## 5. Work breakdown (ordered, PR-sized)

Each step lists files, tests (behaviour protected) and verification. Every PR: `make
check-changed`, pyright ratchet not raised, callers of changed contracts listed in the commit
message (CLAUDE.md "Changing a shared contract"). PG-only tests carry the `pg` marker; SQLite
tests stay in the default lane.

Step ids are `J1`..`J13`; 00-overview §5 places them in the cross-track sequence and its file
ownership table decides who edits shared files (`main.py`, `config.py`, `routes/health.py`) in
each wave.

1. **J1. Schema: done by spec 01 F3** (`0019_ha_foundation` contains every column, table and index
   of 3.2, plus the `log_id` and `settled_at` backfills and their tests). Nothing to ship here; the
   jobs owner reviews F3.
2. **J2. Postgres lane + harness: done by spec 01 F1 (lane, `pg_db`) and F4 (`cluster`).** The
   planner rule from F1 already selects `pg` for `jobs/**`, `modules/processing.py`, `events/**`,
   `db/**`, `alembic/**`. Jobs PG tests live in `apps/api/tests/pg/` and are marked `pg`.
3. **J3. DB claim queue + role split.** Files: `jobs/queue.py` (new), `jobs/runtime.py`,
   `config.py` (`role`, `JOB_*`), `main.py` (role gating of job start), `routes/health.py`
   (register the worker readiness/liveness checks; the registry itself comes from spec 04 S5), `ingest/dispatch.py`
   (no change in behaviour). Replace `_queue`, `_worker_loop`, `_RETIRE`, `_maybe_defer`,
   `_reconcile_orphan_running`, `resume_interrupted_precompute`; `start()` / `start_claiming()`;
   `MATE_ROLE`; fenced terminal and progress writes; best-effort progress persistence;
   `job_workers` registration (heartbeat task without lease logic yet: claim sets the lease,
   heartbeat extends it). Tests:
   `test_jobs.py::test_submit_then_claim_runs_on_sqlite` (existing runtime tests must pass
   unchanged in `all` role),
   `test_job_queue_pg.py::test_two_runtimes_never_claim_the_same_job` (200 jobs, 2 runtimes × 4
   slots, each job runs exactly once),
   `::test_worker_skips_types_it_has_no_handler_for`,
   `::test_api_role_never_claims`,
   `::test_booting_a_second_runtime_leaves_the_first_ones_running_jobs_alone` (guards the
   deleted destructive reconcile),
   `test_jobs.py::test_progress_db_error_does_not_fail_job`.
   Verify: `make lite` import + precompute end-to-end; two local `MATE_ROLE=worker` processes +
   one `api` against a local PG16 (`compose.dev.yml` postgres service) run an import.
4. **J4. Leases, heartbeat, self-fence, reaper.** Files: `jobs/queue.py`, `jobs/runtime.py`.
   Tests (pg): `test_job_queue_pg.py::test_expired_lease_requeues_resumable_job_with_backoff`,
   `::test_expired_lease_fails_non_resumable_with_worker_lost_error`,
   `::test_fenced_write_from_stale_attempt_is_rejected_and_publishes_nothing`,
   `::test_heartbeat_missing_row_kills_local_job` (simulate reaper by direct UPDATE),
   `::test_self_fence_after_heartbeat_outage` (make the engine fail for > ttl-2hb with small
   TTLs). SQLite: `test_jobs.py::test_reaper_on_sqlite_requeues_expired_job`.
   Verify: local 2-worker setup, `kill -9` one worker mid cv4cdd, job reruns on the other
   within ~90 s + backoff.
5. **J5. Terminal-hook outbox; settlement and analytics off the bus.** Files: `jobs/runtime.py`,
   `main.py`, `usage/…` (recorder body moved to `record_job_analytics`),
   `modules/processing.py` (`on_terminal_job(TerminalJob)`). Tests:
   `test_module_processing.py::test_terminal_hook_settles_run_once_when_called_twice`,
   `::test_settle_sweep_runs_hooks_for_unsettled_terminal_job` (crash between commit and hook),
   `test_job_queue_pg.py::test_two_runtimes_record_one_analytics_event_per_job`.
   Verify: drawer + module page update on job completion in `make lite`.
6. **J6. Coordinator advisory locks + CAS + `reconcile_runs`.** Files: `modules/processing.py`,
   (`LogModuleRun.row_version` is already mapped by spec 01 F3; this step does not edit `db/models.py`). Tests (pg, real coordinator, real runtime — no stub of
   the coordinator): `test_module_processing_pg.py::test_concurrent_ensure_from_two_processes_submits_one_job`,
   `::test_settle_of_superseded_job_does_not_resurrect_row`,
   `::test_lost_advisory_lock_is_caught_by_cas` (terminate the lock connection with
   `pg_terminate_backend` mid-`_ensure_one`),
   `::test_reconcile_runs_never_cancels_job_with_live_lease`;
   SQLite: existing `test_precompute_ordering.py` passes unchanged.
   Verify: dashboard with 6 cards opened in two browser sessions hitting two api processes
   creates one job per module.
7. **J7. Cross-replica cancel / kill / timeout + `wait_stopped`.** Files: `jobs/control.py` (new),
   `jobs/runtime.py`, callers `routes/jobs.py:78,104`, `routes/admin_jobs.py:292,306,343`,
   `mcp/toolsets/jobs.py:220,276`, `services/user_deletion.py:90`,
   `services/log_aggregates.py:1264,1385`, `hub/service.py:618`. Tests:
   `test_job_cancel_pg.py::test_cancel_on_api_runtime_stops_job_running_on_worker_runtime`
   (in-process handler, offload child, subprocess module, `execution: worker` JobWorker — real
   bridge, `test_subprocess_cancel.py` fixtures),
   `::test_kill_escalates_without_grace_across_runtimes`,
   `::test_cancel_survives_missed_notify_via_heartbeat_poll` (LISTEN disabled),
   `::test_cancel_of_queued_job_races_claim_exactly_one_outcome`,
   `test_user_deletion.py::test_user_deletion_waits_for_running_jobs_before_removing_files`,
   `test_job_cancel.py` (SQLite) unchanged and green.
   Verify: Cancel button in the drawer on api process A stops a cv4cdd job on worker B.
8. **J8. Pause + global drain + concurrency in DB.** Files: `jobs/runtime.py`, `routes/jobs.py`,
   `routes/admin_jobs.py`, `routes/system.py`, `routes/admin_policies.py`,
   `mcp/toolsets/jobs.py`, `jobs/ctl.py` (new), web `apps/web/app/(platform)/admin/...` wording,
   `make codegen`. Tests: `test_jobs.py::test_paused_user_jobs_are_not_claimed_and_resume_claims_them`
   (SQLite), `test_job_queue_pg.py::test_pause_on_one_runtime_blocks_claims_on_another`,
   `::test_claims_paused_stops_all_workers_running_jobs_finish`,
   `test_system_jobs.py::test_set_concurrency_applies_on_other_runtime`.
   Verify: admin toggle + CLI on a 2-worker local stack.
9. **J9. Graceful drain on SIGTERM.** Files: `jobs/runtime.py`, `main.py`, `routes/health.py`,
   `shutdown.py`. Tests: `test_job_queue_pg.py::test_drain_requeues_resumable_and_fails_others`,
   `::test_drain_does_not_consume_attempt_budget`,
   `test_jobs.py::test_drain_waits_for_short_job_to_finish` (SQLite).
   Verify: `kill -TERM` a worker with a long job; second worker picks it up; no `failed` row.
10. **J10. Cluster-wide offload fairness.** Files: `jobs/runtime.py`, `jobs/queue.py`. Tests:
    `test_job_queue_pg.py::test_per_user_offload_cap_holds_across_two_runtimes`,
    `::test_waiting_user_slot_does_not_hold_pod_slot` (other user proceeds),
    `::test_offload_lease_of_dead_worker_is_reaped`. SQLite: existing offload tests unchanged.
11. **J11. Admin live stats + cross-pod job logs.** Files: `jobs/runtime.py`,
    `modules/job_logs.py`, `routes/admin_jobs.py`, `routes/admin_insights.py:789`,
    `system/metrics.py`, `jobs/maintenance.py`, web admin Jobs/System pages, `make codegen`.
    Tests: `test_job_logs.py::test_lines_written_on_worker_are_readable_from_api_runtime` (pg),
    `::test_log_cap_keeps_last_500_and_sets_truncated`,
    `test_admin_jobs.py::test_live_stats_counts_jobs_running_on_other_runtime` (pg),
    `test_jobs_maintenance.py::test_prune_removes_log_lines` (SQLite).
    Verify: admin Jobs page on api process shows worker rows, queue depth, log lines.
12. **J12. Resumable import + child hardening.** Files: `routes/event_logs.py`, `ingest/dispatch.py`,
    `ingest/watch.py`, `modules/process_offload.py`, `modules/job_worker.py`,
    `modules/subprocess_worker.py` (`oom_score_adj=1000` in children, Linux only, best-effort).
    Tests: `test_ingest.py::test_import_rerun_after_interruption_produces_identical_log` (run
    handler, kill midway via cancel token, re-run with `attempt=2`),
    `::test_import_reads_original_from_s3_when_local_missing` (moto/minio fixture used by the
    storage tests). Verify: in staging, delete the worker pod during a large XES import; the
    import completes on the other worker.
13. **J13. Staging drills (deploy track runs them; jobs track owns the job checks).**
    `kubectl delete pod` worker mid-cv4cdd; `kubectl rollout restart` worker with jobs running;
    `patronictl switchover` and primary pod kill with 20 jobs queued/running; api rollout during
    import with `/jobs/{id}/stream` open; global drain + resume. Pass criteria: no job in
    `running` with expired lease after 2 × TTL, no duplicate `log_module_runs` settle
    (`module_run.updated` count), no `failed` caused by failover alone.

Steps J3–J9 are the critical path (J3 → J4 → {J5 → J6, J7, J8, J9}); J10–J12 can run in parallel after J4.
J3 needs F3 (schema), F4 (harness), B0 (`db/listen.py`), S2 (`with_db_retry`) and S5 (health registry).

---

## 6. SQLite / lite-mode behaviour

- `MATE_ROLE=all` default; `make lite`, `make dev`, compose, tests run the full runtime in one
  process: claim slots, heartbeat, reaper, settle sweep, outbox, drain (0 s).
- Claim: same `UPDATE ... RETURNING` without `SKIP LOCKED` (SQLite ≥ 3.35; check at boot,
  fail fast with a clear message if older). One writer at a time → no double claim.
- Wake-ups: in-process `asyncio.Event`s replace NOTIFY (`mate_jobs_ready`,
  `mate_job_control`, `mate_job_config`, `mate_offload_free`), polls keep the same intervals.
  Implemented behind `jobs/notify.py: class JobSignals` with `PgJobSignals` / `LocalJobSignals`.
- Leases and reaper work identically (timestamps from Python); a lite restart leaves `running`
  rows that the reaper requeues/fails after TTL. To keep today's instant recovery on
  `--reload`, role `all` on SQLite runs one boot sweep: rows whose `worker_id` belongs to a
  `job_workers` row with `pod == this host` and a different boot id are expired immediately
  (single-process invariant holds on SQLite only). Documented Postgres-only difference.
- Coordinator: in-process `asyncio.Lock` only (no advisory locks); CAS (`row_version`) runs on
  both dialects.
- Offload: local semaphores only; `job_offload_leases` unused on SQLite.
- Job logs: `job_log_lines` written on both dialects (cheap, keeps one code path).
- Raw SQL: all statements are SQLAlchemy Core with dialect branches only for
  `FOR UPDATE SKIP LOCKED`, `make_interval`, `pg_notify`, `pg_advisory_*`, `ANY(:array)`
  (SQLite: `IN :expanding`). Tests for the SQLite path live in the default lane; PG paths in
  the `pg` lane.

---

## 7. Risks & open questions

### Risks
- **Contract changes with many callers**: async `cancel` semantics, `live_stats` /
  `paused_user_ids` / `is_paused` becoming `async`, `on_terminal_job(TerminalJob)`. Missing a
  caller of the delete flows deletes data under a live job. Mitigation: callers listed in §2 and
  J7; `wait_seconds` default 0 keeps other callers non-blocking.
- **Async replication rollback** (3.9) can double-run a resumable job or misreport a
  non-resumable one. Accepted unless Patroni `synchronous_mode` is on.
- **Cache writes from a cancelled-but-not-yet-stopped old job** (≤ 1 heartbeat, plus
  subprocess grace) can land after `ResultCache.clear` on another pod. Depends on the storage
  track's fenced persist; without it, a stale result file can survive until the next run.
  Since J3 the coordinator waits for the run's earlier jobs (`log_module_runs.superseded_job_id`,
  `JobRuntime.wait_stopped`) before clearing, parking the run past a 3 s budget; an owner counts
  as gone only once its lease expired, as the sweep. Remaining gap, for J4 fencing: an in-process
  handler running blocking work in `asyncio.to_thread` cannot be interrupted - after a local
  cancel its task ends and the job turns terminal while the thread keeps computing and may still
  write into the cleared cache. Predates J3 (single-process cancel behaved the same).
- **NOTIFY channel volume**: one `mate_jobs_ready` per submit and a `mate_job_control` per
  running cancel; fine at MATE scale (hundreds/minute). `job.progress` is the bus track's
  problem (coalescing).
- **Lock connection pressure**: coordinator xact locks hold a connection per concurrent
  `_ensure_one`; capped by `COORD_LOCK_MAX_CONNECTIONS`, beyond that callers queue in-process.
- **Self-fence threshold vs failover**: 70 s > ~30 s failover, but a Patroni failover that
  takes > 70 s kills every running job on every worker (they get requeued if resumable). Tune
  TTL up if staging drills show longer failovers.
- **Worker memory**: per-pod caps only bound one pod; total heavy children = workers ×
  `MODULE_PROCESS_POOL_SIZE` must fit the 32 GiB namespace quota (deploy track).
- **Pre-migration `running` rows** at first k8s boot are reaped after TTL as `WORKER_LOST`
  (import children requeued if resumable). Expected; the cutover runbook pauses claims and
  drains on the VM first (`jobs.ctl claims pause`).

### Open questions
- **Q1** Should plain module `@job` handlers (route-triggered, not precompute) be able to declare
  `resumable=True` via the SDK (`@job(resumable=True)`)? That is an SDK contract change; until
  then they fail on lease loss / drain timeout.
- **Q2** api pods load all modules including subprocess bridges just for `@route`s; memory split
  api vs worker is decided by images/deploy, not here.
- **Q3** `JOB_DRAIN_SECONDS` / `terminationGracePeriodSeconds`: 120/150 trades rollout speed
  against interrupting jobs up to 1800 s. A longer grace (e.g. 600/630) makes rollouts slow but
  nearly never interrupts. Product call.
- **Q4** Resolved: Patroni `synchronous_mode: true`, `synchronous_mode_strict: false` (spec 07
  §3.8.2), which removes the async-rollback case except when the sync standby is already down.
- **Q5** Resolved: `db/listen.py` is bus step B1, the lock registry is `db/ha_ids.py` (spec 01).
- **Q6** Retention of `job_log_lines` beyond job retention (`prune_old_jobs`)? Default: same as
  jobs.
- **Q7** `JOB_MAX_RUNNING_PER_USER` default for prod (proposal: 2 with 2 workers × 2 slots), and
  whether admins are exempt.
