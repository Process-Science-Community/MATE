# HA track 04: per-process state, storage coherence, migrations, DB resilience

Status: spec, ready to implement. Branch `k8s/ha-foundation`. Scope decided (D1, D10, D11/D12): full HA,
true zero downtime, Postgres only, Patroni PG16, `STORAGE_MODE=s3`, api ≥ 2 replicas (RollingUpdate),
worker Deployment ≥ 2 replicas. This spec does not revisit those decisions.

Sibling tracks referenced below by name (their spec owns the details):
**Jobs track** (DB queue, `MATE_ROLE`, leases, heartbeats, fencing, reaper, coordinator locks),
**Bus track** (LISTEN/NOTIFY, `bus_events`, SSE replay), **Web track** (web sessions, SSE client),
**Images track** (non-root read-only image, baked venvs/bundles, `MODULES_PREBUILT`, CI → Harbor),
**Infra track** (Kustomize, ArgoCD, Patroni, ESO, Istio, Cilium, PVCs).

---

## 1. Goal and non-goals

### Goal
Remove every assumption in the api that it is the only process, outside the job queue, the bus and web
sessions, so that any number of api and worker pods can run against one Patroni cluster and one S3 bucket
and survive: a rolling deploy (mixed N-1/N window), a pod kill (SIGKILL, OOM, node drain), and a Patroni
failover/switchover (~30 s with no writable primary), with no user-visible 500s, no lost writes, no
duplicate side effects and no stale reads after a write acknowledged to the user.

Concretely this track delivers:
1. Coordination primitives (`mate.api.coord`): pod identity, advisory locks (async + sync, loss-aware),
   tick claims for periodic singletons, advisory-lock leader election with epoch fencing.
2. Migrations out of the container CMD into an ArgoCD migrate Job (Sync hook, wave 0, spec 07 §3.10), with a migration advisory lock,
   `lock_timeout`, a schema-readiness gate, and an expand/contract rule enforced in CI.
3. DB connection resilience for Patroni: timeouts, `target_session_attrs=read-write`, read-only-primary
   invalidation, 503 + `Retry-After`, a retry helper for idempotent background work.
4. S3 cache coherence across pods: a `storage_generations` table with per-directory manifests, fenced
   (CAS) persist, generation-checked hydrate, tombstones, GC; originals out of band so the worker can import
   what an api pod received; import-wizard staging in S3.
5. The local cache reaper enabled under an emptyDir budget.
6. MCP: stateless streamable HTTP; rate limits and concurrency caps in Postgres.
7. In-app `pg_dump` retired in k8s; lifespan startup/shutdown reworked per role; readiness endpoint.
8. Watched-folder polling by per-watch claims.
9. cv4cdd model store moved out of the (read-only) module tree.
10. Admin observability that is correct with N pods (job log lines in DB, pod heartbeats, cgroup stats).

### Non-goals
- Job queue, job leases/heartbeats/fencing/reaper, cross-pod cancel, coordinator per-(log, module) lock
  conversion, `reconcile_boot` replacement: Jobs track (this spec supplies the lock/tick primitives they use).
- Event bus transport and SSE replay: Bus track. Web sessions: Web track.
- Image build, baked venvs, Kustomize/ArgoCD/Patroni manifests: Images/Infra tracks. This spec gives the
  exact env vars, volumes and hook annotations those manifests must carry for the pieces owned here.
- Module upload in k8s (D16; stays off, guarded here).
- Read replicas / read scaling. All app connections go to the primary.

---

## 2. Current behaviour (evidence)

Paths relative to `apps/api/src/mate/api/` unless stated.

### 2.1 Startup / shutdown (`main.py` `lifespan`, l.303-513)
- `_purge_legacy_storage_once` (main.py:264-279, called :307): pre-multi-user wipe + sentinel file in
  `data_dir`; on a per-pod emptyDir it reruns on every pod start. Dead code for k8s.
- `runtime.start()` (main.py:322) → `_reconcile_orphan_running` fails every `running` job cluster-wide
  (jobs/runtime.py:598-652). Jobs track.
- `runtime.resume_interrupted_precompute()` (main.py:387) and `coordinator.reconcile_boot()` (main.py:390,
  modules/processing.py:966-1003) settle/restart every in-flight run regardless of owner. Jobs track.
- Background tasks, all plain `asyncio.create_task`, no coordination (main.py:410-427):
  `_retention_loop` (main.py:74-104: daily `prune_expired`, `prune_old_jobs`, `sweep_staging`),
  `_job_event_recorder_loop` (:107), `_module_processing_loop` (:161), `server_event_writer_loop`
  (services/usage_recorder.py:116, in-memory deque :50), `_watched_folder_poll_loop` (main.py:198-240),
  `eviction_loop` (storage/eviction.py:318), `db_backup_loop` (storage/db_backup.py:308),
  `seed_sample_content` (main.py:423), `ResourceSampler` (system/metrics.py, main.py:429).
- MCP session manager entered in lifespan (main.py:436-441).
- Shutdown (main.py:452-513): kills children, cancels tasks (usage writer is cancelled without a final
  flush, so queued analytics drafts are lost), unloads modules, stops runtime, then **runs a full
  `pg_dump` to S3 on every shutdown** (`backup_sync`, main.py:510-514; storage/db_backup.py:186-207).
- `/health` (main.py:563-565) is static; there is no readiness endpoint.
- uvicorn `timeout_graceful_shutdown=10` (cli.py:44); per-phase teardown cap 6 s (main.py:285).

### 2.2 Migrations
- `apps/api/Dockerfile` last line: `CMD ["sh","-c","alembic -c apps/api/alembic.ini upgrade head && exec mate-api ..."]`,
  i.e. every container start migrates, concurrently on N pods. No `USER` line (Images track).
- `apps/api/alembic/env.py:46-58`: plain `engine_from_config(..., NullPool)`, no lock, no timeouts, one
  transaction for the whole run.
- `Makefile:31,39`, `scripts/lite.sh:95`, `compose.dev.yml:15` also run `alembic upgrade head`.
- History contains contract operations inside `upgrade()`/rewrites that an N-1 pod cannot survive:
  `0011_drop_flows.py:25-26` (DROP TABLE), `0013_drop_storage_config.py:33` (drop_table), data rewrites in
  0012/0014/0016 (per sizing). Head today: `0018_hub_datasets`.

### 2.3 DB engine (`db/engine.py:40-63`)
`create_async_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, pool_recycle=1800)`. No
`connect_args` (no connect timeout, no `command_timeout`, no `target_session_attrs`, no
`application_name`), no `pool_timeout` override, no handler mapping connection loss to 503 (failover
surfaces as 500). Sync engines with `connect_timeout=5` exist only in `storage/db_backup.py:120-121,162-163`.

### 2.4 S3 local cache (no cross-process coherence)
Pre-HA behaviour; replaced by §3.4 (generation-checked hydrate on every read, `ResultCache` reads in §3.4.5).
- `storage/sync.py:32` `_hydrated: set[str]`: once a dir is hydrated or found non-empty locally
  (sync.py:89-93) it is never re-validated. Only local eviction (`forget`, sync.py:45-53) and local delete
  (sync.py:139-140) clear it. Pod B serves its old copy forever after pod A edits.
- `persist_dir_sync` (sync.py:70-79) → `s3.upload_dir` (s3.py:87-108) uploads every local file and never
  deletes remote objects missing locally; errors are logged, not raised (sync.py:9-11, 78-79). A stale pod's
  persist overwrites newer remote files (lost update) and resurrects cleared results.
- Writers: `ResultCache.set` (modules/cache.py:72-81), `ResultCache.clear` (cache.py:111-134, deletes the S3
  prefix, other pods keep local copies), `ResultCache.delete` (cache.py:105-109, **local only, never
  propagated**), cell edits (modules/event_editing.py:165 hydrate, :268 persist), ingest
  (ingest/dispatch.py:364,542), duplicate (services/log_aggregates.py:1251), delete
  (log_aggregates.py:1276,1284), hub publish/use (hub/storage.py:117-127, hub/service.py:584-586), user
  deletion (services/user_deletion.py:132), migration tool (storage/migration.py:58-64).
- Readers: `EventLogAccess._open` (modules/event_log_access.py:236-252), OCEL access
  (object_centric_log_access.py:54), `ResultCache._get_sync` (cache.py:52-70), coordinator seed check
  (processing.py:546), hub (hub/service.py:233,318-320; hub/storage.py:125-127), log_aggregates
  (1020-1021, 1138-1139, 1194-1195), admin download (routes/admin_insights.py:1113).
- mtime-keyed in-process caches: `_READ_CACHE` keyed `(path, getmtime float)` (event_log_access.py:62,
  77) — not inode-aware; `_SPEC_CACHE` / `file_identity` `(path, mtime_ns, size)` (:97-108);
  `_VARIANT_TABLE_CACHE` (services/log_aggregates.py:218).
- Cell-edit lock is an in-process `asyncio.Lock` per log (event_editing.py:36-48).

### 2.5 Import originals and wizard staging
- Wizard staging is local disk by design (ingest/staging.py:1-16), `data/staging/{uid}/{token}/`.
  Upload (`routes/event_logs.py:151`), probe/unpack (:203-252, archive lock :219), confirm (:420-503) are
  separate requests; with 2 pods ~50% of confirms hit "staged upload not found".
- Confirm moves the staged file into the log dir on the api pod's local disk (event_logs.py:502-503) and
  the import job payload carries a local `original_path` (event_logs.py:554, ingest/dispatch.py:159).
  A job claimed by a worker pod cannot see that file.
- `hydrate_dir_sync` deliberately skips `original.*` (sync.py:60-67,100); `hydrate_original_sync`
  (sync.py:108-125) pulls it on demand; `persist_dir_sync` uploads it as part of the dir.
- Archive-unpack lock is in-process (staging.py:108-121, comment says "single worker").
- Staging sweep is local only (staging.py:154-174, run from `_retention_loop`).

### 2.6 Cache reaper (`storage/eviction.py`)
- In-process leases/atime (eviction.py:50-53); `cache_dirs()` covers only `users/*/event_logs/*` and
  `users/*/module_results/*/*` (eviction.py:178-192), not `datasets/` (hub revisions) or staging.
- Safety check before delete is `s3.prefix_nonempty` (eviction.py:243-252): "some object exists", not
  "the remote copy equals the local copy".
- Defaults `local_cache_max_bytes=0`, `cache_evict_dry_run=True` (config.py:292-302): never run for real.

### 2.7 MCP
- `FastMCP("Mate", ..., streamable_http_path="/")` without `stateless_http` (mcp/server.py:44-49) →
  sessions live in `mcp.session_manager` per process (mcp/__init__.py:28-35). mcp 1.28.1 supports
  `stateless_http=True` (`.venv/.../fastmcp/server.py:168,961`). No tool uses session state; the only
  `request_context` use reads the principal (mcp/core.py:59).
- Rate limits: in-memory token buckets and semaphores (mcp/limits.py:17-22); docstring (l.1-5) says
  scale-out needs a shared store. Callers: `mcp/auth.py:147` (`check_rate_limit`),
  `mcp/core.py:118` (`check_write_rate_limit`), `mcp/core.py:149` (`concurrency_gate`).

### 2.8 Other per-process state
- Hub copy-on-use lock (hub/service.py:425-440), sample seeding check-then-insert `UserSetting`
  (services/sample_content.py:166-209), module-id locks for uploads (modules/loader.py:745-762).
- Watched folders: poll loop selects due watches and calls `scan_watch` (main.py:198-240); the ledger is
  read once per scan (ingest/watch.py:118-128); two pods both import every new file. `_import_one`
  stages the source onto the local log dir before submitting the job (watch.py:161ff).
- Retention loop runs identical daily DELETEs on every pod (main.py:74-104).
- `db_backup_loop` hourly `pg_dump` on every pod (db_backup.py:308-319).
- cv4cdd `MODEL_ROOT = Path(__file__).parent / "model"` (modules/cv4cdd/module.py:60); uploads write there
  (module.py:386-440). Read-only root FS and per-pod images make this unusable.
- Per-pod observability: job log ring (modules/job_logs.py, read by routes/admin_jobs.py:103-128) — with
  a worker Deployment the api pod answering Admin → Jobs never has the lines; log tail ring
  (system/log_buffer.py:39-40); `ResourceSampler` reads host-wide psutil (system/metrics.py:172), which in a
  container reports the node.
- Short-TTL per-process caches: analytics consent 60 s (routes/analytics.py:137, invalidated only locally
  :153), MCP governance 5 s (mcp/governance.py:29), quota 30 s (storage/quota.py:23),
  `_seen_user_ids` (auth/dependencies.py:49; JIT upsert already tolerates IntegrityError).
- No Postgres anywhere in CI (`.github/workflows`, `apps/api/tests`).

---

## 3. Target design

### 3.0 Conventions
- Timestamps: naive UTC `DateTime` like the rest of `db/models.py`. Every lease, claim, tick, generation and
  expiry comparison uses the **DB clock**: in the SQL of this spec `:now` stands for `db_utcnow(bind)` and
  `:now + x` for `db_utcnow_plus(bind, x)` from `mate.api.db.dialect` (spec 01 §4.2), never a pod clock
  (one rule for all tracks, 00-overview §4.5). Rate-limit buckets use
  `timezone('UTC', clock_timestamp())` because sub-second accuracy matters there.
- Every new raw SQL statement is written once with SQLAlchemy Core and must compile on both dialects,
  unless marked **PG-only** with the SQLite fallback named next to it (AGENT.md rule).
- Pod identity: in SQL `:pod` stands for `mate.api.instance.instance_id()` (spec 01 §4.1, unique per process,
  ≤ 64 chars, derived from `POD_NAME`). There is no `coord.identity` module.

### 3.1 Data model (part of `0019_ha_foundation`; spec 01 §3.6 is authoritative)

This track's tables ship in the one combined revision `0019_ha_foundation` (spec 01 step F3), not in a
revision of its own. Owned (written) by this track: `scheduler_ticks`, `coord_leaders`, `pod_heartbeats`,
`storage_generations`, `rate_limit_buckets`, `rate_limit_leases`, `watched_folders.scan_claimed_by` /
`scan_claimed_until`. `job_log_lines` is owned by the jobs track (spec 02 §3.13, step J11), not here.

Shapes as merged (all timestamps naive UTC written from `db_utcnow`; every identity column is
`String(64)` holding `mate.api.instance.instance_id()`):

```sql
CREATE TABLE scheduler_ticks (
  name              VARCHAR(64)  PRIMARY KEY,
  interval_s        INTEGER      NOT NULL,
  next_due_at       TIMESTAMP    NOT NULL,
  last_owner        VARCHAR(64)  NULL,
  last_started_at   TIMESTAMP    NULL,
  last_finished_at  TIMESTAMP    NULL,
  last_error        VARCHAR(500) NULL,
  run_count         BIGINT       NOT NULL DEFAULT 0
);
CREATE TABLE coord_leaders (
  name          VARCHAR(64)  PRIMARY KEY,
  epoch         BIGINT       NOT NULL DEFAULT 0,
  holder        VARCHAR(64)  NULL,
  acquired_at   TIMESTAMP    NULL,
  heartbeat_at  TIMESTAMP    NULL
);
CREATE TABLE pod_heartbeats (
  pod_id        VARCHAR(64)  PRIMARY KEY,          -- instance_id()
  role          VARCHAR(16)  NOT NULL,             -- all | api | worker
  version       VARCHAR(64)  NOT NULL,             -- MATE_BUILD_SHA ('dev' locally)
  started_at    TIMESTAMP    NOT NULL,
  last_seen_at  TIMESTAMP    NOT NULL,
  stats         JSON         NOT NULL            -- {cpu_pct, mem_bytes, mem_limit_bytes, cache_bytes,
                                                 --  cache_budget_bytes, db_pool_in_use, jobs_running}
);
CREATE INDEX ix_pod_heartbeats_last_seen ON pod_heartbeats (last_seen_at);
CREATE TABLE storage_generations (
  key         VARCHAR(1024) PRIMARY KEY,   -- rel_key(dir), e.g. "mate/users/u/event_logs/l/"
  gen         BIGINT        NOT NULL,      -- 1 on first persist, +1 on every persist/clear/delete
  manifest    JSON          NOT NULL,      -- {"v":1,"files":{"events.parquet":{"o":"o/events.parquet~<objid>","s":123}}}
  user_id     VARCHAR(36)   NULL,
  log_id      VARCHAR(36)   NULL,
  deleted_at  TIMESTAMP     NULL,          -- tombstone
  gc_after    TIMESTAMP     NULL,
  updated_at  TIMESTAMP     NOT NULL,
  updated_by  VARCHAR(64)   NOT NULL       -- instance_id()
);
CREATE INDEX ix_storage_generations_user ON storage_generations (user_id);
CREATE INDEX ix_storage_generations_log  ON storage_generations (log_id);
CREATE INDEX ix_storage_generations_gc   ON storage_generations (gc_after) WHERE gc_after IS NOT NULL;
CREATE TABLE rate_limit_buckets (
  scope VARCHAR(32) NOT NULL, subject VARCHAR(64) NOT NULL, tokens DOUBLE PRECISION NOT NULL,
  updated_at TIMESTAMP NOT NULL, PRIMARY KEY (scope, subject));
CREATE INDEX ix_rate_limit_buckets_updated ON rate_limit_buckets (updated_at);
CREATE TABLE rate_limit_leases (
  id VARCHAR(36) PRIMARY KEY, scope VARCHAR(32) NOT NULL, subject VARCHAR(64) NOT NULL,
  pod_id VARCHAR(64) NOT NULL, acquired_at TIMESTAMP NOT NULL, expires_at TIMESTAMP NOT NULL);
CREATE INDEX ix_rate_limit_leases_subject ON rate_limit_leases (scope, subject, expires_at);
CREATE INDEX ix_rate_limit_leases_expires ON rate_limit_leases (expires_at);
ALTER TABLE watched_folders ADD COLUMN scan_claimed_by    VARCHAR(64) NULL;
ALTER TABLE watched_folders ADD COLUMN scan_claimed_until TIMESTAMP   NULL;
```

ORM models (`SchedulerTick`, `CoordLeader`, `PodHeartbeat`, `StorageGeneration`, `RateLimitBucket`,
`RateLimitLease`, the `WatchedFolder` columns) also land in F3. Tick rows are created lazily by
`ensure_tick`.

### 3.2 Coordination primitives (`mate/api/coord/`)

#### 3.2.1 Lock namespaces and keys
`pg_advisory_[xact_]lock(int4, int4)`: first int = namespace from the single registry
`mate.api.db.ha_ids.LockNs` (spec 01 §4.3; values `0x4D01`..), second = `hashtext(:key)` computed **in SQL**
(so Python, psycopg threads and node agree; there is no Python-side `lock_key()`). Collisions only
over-serialise unrelated keys. Namespaces this track uses:

| `LockNs` | key | owner |
|---|---|---|
| `MIGRATIONS` | 0 | spec 01 (env.py) |
| `LEADER` | leader name | this track |
| `LOG_DATA` | `log_id` | this track (all whole-log writers) |
| `MODULE_RUN` | `f"{log_id}:{module_id}"` | jobs J6 (coordinator) |
| `STORAGE_DIR` | `rel_key(dir)` | this track |
| `HUB_USE` | `f"{user_id}:{rev_id}"` | this track |
| `STAGING_ARCHIVE` | `f"{user_id}/{token}"` | this track |
| `SAMPLE_SEED` | `user_id` | this track |
| `RATE_LIMIT` | `f"{scope}:{subject}"` | this track |
| `WATCH_SCAN` | `watch_id` | this track (manual scan) |

#### 3.2.2 Connection pools
- App pool (existing): `DB_POOL_SIZE` (5) + `DB_MAX_OVERFLOW` (5).
- Coord pool (new, async): dedicated engine on the same URL, `pool_size=COORD_POOL_SIZE` (2),
  `max_overflow=COORD_MAX_OVERFLOW` (4), `pool_pre_ping=True`. Session-level advisory locks and leader
  connections come only from here, so lock holders never starve request handlers and vice versa.
- Sync pool (new, psycopg3): `db/engine.py:get_sync_engine()`, `pool_size=SYNC_POOL_SIZE` (2),
  `max_overflow=SYNC_MAX_OVERFLOW` (4). Used by storage generations and `advisory_lock_sync` from worker
  threads (`ResultCache._get_sync` etc. run under `asyncio.to_thread`) and from execution-worker child
  processes (lazily created per process).
- Budget per pod ≤ 10 + 6 + 6 + 1 (shared `PgListener`, bus B0, used by bus and jobs) = 23. `application_name`
  per pool is `f"{kind}:{instance_id()}"[:63]` with kind `app | coord | sync | listen` (spec 01 §4.6). With api×3 + worker×3 = 138, Keycloak 2×20 = 40,
  Patroni/superuser/replication 15 → **Patroni `max_connections: 300`** (Infra). No PgBouncer (session
  advisory locks, LISTEN and asyncpg prepared statements require session pooling; see §7 Q2).

#### 3.2.3 `advisory_lock` (session-level, loss-aware)
1. Take a process-local `asyncio.Lock` for `(ns, key)` first (same-pod contention never costs a connection).
2. Check out a coord-pool connection; `SET LOCAL`-free autocommit; loop `SELECT pg_try_advisory_lock(ns,k)`
   with 50 ms → 1 s backoff until `timeout` (raise `LockTimeout`). Try-loop instead of blocking
   `pg_advisory_lock` so cancellation and timeouts are clean and no backend waits in the lock manager.
3. Start a watchdog task: every `COORD_LOCK_PING_S` (5 s) `SELECT 1` with 3 s timeout on the lock
   connection. On failure (failover, `pg_terminate_backend`, network): set `handle.lost`, cancel the body's
   task (`task.cancel()`), and on exit convert that cancellation into `LockLost` (via `Task.uncancel()`).
4. On exit: `pg_advisory_unlock(ns,k)`; if that fails, `connection.invalidate()` (closing the backend
   releases the lock); release the local lock.
5. Body contract: everything done under a session lock must be safe to re-run after `LockLost` (CAS/
   idempotent writes). A lock is a mutual-exclusion *optimisation*, the DB write predicates are the
   correctness guarantee (fencing). This is how every caller in this spec is written.
6. SQLite / non-Postgres: only step 1 (process-local lock). Lite and tests are single process.

`xact_lock(session, ns, key)`: `SELECT pg_advisory_xact_lock(ns,k)` inside the caller's transaction; freed
at commit/rollback; no extra connection. PG-only; SQLite no-op (SQLite serialises writers anyway).

`advisory_lock_sync(ns, key, timeout)`: same algorithm on the sync pool for threads; local lock is a
`threading.Lock`; the watchdog is a `threading.Timer` loop that sets `lost` (threads can't be cancelled;
sync callers check `handle.check()` before their commit step).

#### 3.2.4 Tick claims (periodic singletons; preferred over leaders)
```
-- ensure_tick (once per process per name)
INSERT INTO scheduler_ticks (name, interval_s, next_due_at, run_count) VALUES (:n, :i, <db_utcnow>, 0)
ON CONFLICT (name) DO NOTHING;              -- dialect insert (postgresql/sqlite .on_conflict_do_nothing)
UPDATE scheduler_ticks SET interval_s = :i WHERE name = :n AND interval_s <> :i;

-- claim_tick
UPDATE scheduler_ticks
   SET next_due_at = <db_utcnow_plus(interval_s)>, last_owner = :instance_id, last_started_at = <db_utcnow>,
       run_count = run_count + 1, last_error = NULL
 WHERE name = :n AND next_due_at <= <db_utcnow>
RETURNING run_count;                         -- 1 row = this pod runs it; 0 rows = someone else did / not due
```
(`<db_utcnow>` / `<db_utcnow_plus>` are the SQL expressions from `mate.api.db.dialect` (spec 01 §4.2): the DB
clock, never the pod clock.) Semantics: at most one run per interval
cluster-wide; a pod dying mid-run skips that run until the next interval (all ticked work is idempotent
maintenance). Finish: `UPDATE ... SET last_finished_at=<db_utcnow>, last_error=:err WHERE name=:n AND last_owner=:instance_id`.
Admin "run now": `UPDATE scheduler_ticks SET next_due_at=<db_utcnow> WHERE name=:n`.

`TickScheduler` (one per pod): every `TICK_POLL_S` (15 s, ±20 % jitter) iterate registered ticks whose role
matches `settings.role` (`MATE_ROLE`), try `claim_tick`, run the body with `asyncio.wait_for(timeout)` in its own task,
record result. DB errors in the scheduler loop are transient-logged and retried next poll. Failover-safe
by construction: no state outside the row.

Registered ticks (the complete list; the jobs reaper and `reconcile_runs`, bus retention and the web session
sweep are leaderless by design and do **not** use ticks):

| name | interval | roles | body |
|---|---|---|---|
| `retention.analytics` | 24 h | api,all | `prune_expired` |
| `retention.jobs` | 24 h | worker,all | `prune_old_jobs` (body owned by jobs; also deletes `job_log_lines`) |
| `retention.rate_limits` | 1 h | api,all | delete buckets idle > 1 h, expired leases |
| `retention.pod_heartbeats` | 10 min | api,all | delete rows `last_seen_at < now-1h` |
| `storage.gc` | 5 min | worker,all | §3.4.7 |
| `staging.sweep_remote` | 15 min | api,all | §3.5.3 |
| `db_backup.in_app` | 1 h | api,all | only registered when `DB_BACKUP_IN_APP=true` |
| `sample_content.seed` | 10 min | api,all | only when `SAMPLE_CONTENT_MANIFEST` set |

Per-pod loops that stay per-pod by design (state is per pod): eviction reaper, usage writer, local staging
sweep, `sweep_stale_workdirs`, resource sampler, heartbeat writer, and the jobs track's job-log sink.

#### 3.2.5 Leader election (continuous singletons only)
D10 names advisory-lock leader election; it is provided for continuous loops that need sub-second
reaction. Nothing in this track needs one (all periodic work uses ticks); Jobs/Bus tracks may.
1. Campaign: dedicated coord connection (not returned to the pool while leading); `pg_try_advisory_lock(LEADER, name)`
   every `LEADER_RETRY_S` (5 s, jittered).
2. On success, on the same connection: upsert `coord_leaders` and
   `UPDATE coord_leaders SET epoch=epoch+1, holder=:instance_id, acquired_at=<db_utcnow>, heartbeat_at=<db_utcnow> WHERE name=:n RETURNING epoch`.
3. Run `body(LeaderContext(name, epoch, lost))` in a task. Heartbeat every `LEADER_HEARTBEAT_S` (5 s):
   `UPDATE coord_leaders SET heartbeat_at=<db_utcnow> WHERE name=:n AND holder=:instance_id AND epoch=:e` with 3 s timeout;
   0 rows or error → step down: set `lost`, cancel body, invalidate the connection, back to campaign.
4. Fencing: writes by a leader that must not race a successor add
   `AND EXISTS (SELECT 1 FROM coord_leaders WHERE name=:n AND epoch=:e AND holder=:instance_id)` (helper
   `leader_fence(name, epoch)` returns that clause).
5. Failover: the old primary's connections die → heartbeat fails ≤ 8 s → step down. On the new primary
   no advisory locks exist → another pod acquires within ≤ 5 s and bumps the epoch. With async replication
   the last epoch bump can be lost; `holder` + `epoch` together remain unique because the old holder has
   already stepped down (it cannot heartbeat). Patroni `synchronous_mode: true` (decided, spec 07) closes this except while the sync standby is down.
6. SQLite: always leader, epoch 1, no table writes.

### 3.3 DB connection resilience (Patroni)

#### 3.3.1 Engine
```python
connect_args = {
  "timeout": settings.db_connect_timeout_s,             # asyncpg connect timeout, default 5
  "command_timeout": settings.db_command_timeout_s,     # default 120; per statement client-side cap
  "target_session_attrs": settings.db_target_session_attrs,  # "read-write" (asyncpg >= 0.25; lock has 0.31.0)
  "server_settings": {
      "application_name": f"app:{instance_id()}"[:63],   # coord pool: "coord:", sync pool: "sync:" (spec 01 §4.6)
      "timezone": "UTC",
      "idle_in_transaction_session_timeout": str(settings.db_idle_in_tx_timeout_ms),  # 60000
      "tcp_keepalives_idle": "10", "tcp_keepalives_interval": "5", "tcp_keepalives_count": "3",
  },
}
create_async_engine(url, pool_pre_ping=True, pool_size=..., max_overflow=..., pool_recycle=1800,
                    pool_timeout=settings.db_pool_timeout_s,  # default 10
                    connect_args=connect_args)               # Postgres only; SQLite unchanged
```
Sync (psycopg) equivalents: `connect_timeout`, `target_session_attrs=read-write`, `application_name=sync:<instance_id>`, `options="-c timezone=UTC ..."`,
`keepalives=1, keepalives_idle=10, keepalives_interval=5, keepalives_count=3`, `options="-c idle_in_transaction_session_timeout=60000"`.

`DATABASE_URL` points at the Patroni primary Service (`mate-pg` → selector `role=primary`/`master`,
Infra track). `target_session_attrs=read-write` rejects a stale endpoint that still points at a demoted
node. Multi-host DSNs are not required.

Read-only invalidation: `event.listen(engine.sync_engine, "handle_error", _mark_disconnect)` sets
`context.is_disconnect = True` when the DBAPI error is `ReadOnlySQLTransactionError` (SQLSTATE 25006),
`AdminShutdownError` (57P01), `CannotConnectNowError` (57P03) or `ConnectionDoesNotExistError`, so the pool
discards that connection (and with `pool_pre_ping` everything else stale) instead of reusing it.

Two more hooks per Postgres engine (S2, found while testing it): `do_connect` raises a refused / reset /
timed-out connect (asyncpg raises those as a bare `OSError` or a raw driver error that SQLAlchemy does not
wrap) as `DatabaseUnavailable`, so the 503 handler needs no handler on `OSError`; and the pre-ping treats a
raw driver error as "reconnect" (after `pg_terminate_backend`, asyncpg fails most pings with a raw
`InternalClientError`, which SQLAlchemy's pre-ping re-raised: one 500 per pooled connection).
`pool_timeout` applies to the app pool only; coord/sync waiters are bounded by their lock timeout.

#### 3.3.2 Error classification and HTTP mapping (`db/resilience.py`)
`is_transient_db_error(exc)` is True for: `sqlalchemy.exc.DBAPIError` with `connection_invalidated`;
`sqlalchemy.exc.TimeoutError` (pool checkout); `sqlalchemy.exc.OperationalError`/`InterfaceError` whose
`orig` is one of asyncpg `CannotConnectNowError`, `ConnectionDoesNotExistError`, `AdminShutdownError`,
`ReadOnlySQLTransactionError`, `InterfaceError`(connection closed), `TooManyConnectionsError`, psycopg
`OperationalError`; bare `OSError`/`ConnectionError`/`TimeoutError` raised during connect; SQLSTATE in
{`08000`,`08003`,`08006`,`08001`,`08004`,`57P01`,`57P02`,`57P03`,`25006`,`53300`}. Also `DatabaseUnavailable`.

`install_db_error_handlers(app)`: exception handler on `Exception` subclasses above → `503`,
`Retry-After: DB_RETRY_AFTER_S` (5), body `{"detail": "Service temporarily unavailable, retry shortly.",
"code": "db_unavailable"}`. Logged once per 10 s per pod (rate-limited warning), not as an error trace.
SSE handlers already open: they end the stream; the client reconnects with `Last-Event-ID` (Bus/Web tracks).

Client side (Web track): queries already retry (apps/web/lib/get-query-client.ts:22); mutations must retry
on `503` + `code=db_unavailable` honouring `Retry-After`, max 6 attempts / 45 s, only for mutations marked
idempotent (PUT/DELETE and POSTs with an `Idempotency-Key`). Istio VirtualService retries:
`retryOn: connect-failure,refused-stream,reset` only (no 5xx; POSTs are not idempotent).

#### 3.3.3 Background retry
`with_db_retry(fn, *, op, deadline_s=DB_RETRY_DEADLINE_S (45), base_delay_s=0.25, max_delay_s=5.0)`:
retries `fn()` (a fresh session per attempt) only on `is_transient_db_error`, full-jitter exponential
backoff, raises the last error after the deadline. Use only for idempotent units. Applied to: tick claims
and tick finish, heartbeat writer, usage writer drain (failed batch re-queued at the left of the deque,
bounded by `maxlen`), watched-folder claim, generation lookups in hydrate (§3.4.5),
`ensure_tick`. Loops never die on a transient error; they log `db.transient` and continue.

Probes never touch the DB (a failover must not restart every pod): liveness `/health`, readiness
`/health/ready` (§3.8.3).

### 3.4 S3 cache coherence

#### 3.4.1 Unit and keys
The unit stays the directory `sync.py` already moves: a log dir `users/{u}/event_logs/{l}/`, a module
result dir `users/{u}/module_results/{l}/{m}/` (including `_v_*` subdirs), a hub revision dir
(`datasets/.../r{n}/data/`, `.../results/{m}/`), and (new) a staging dir `staging/{u}/{token}/`.
`key = rel_key(dir)` (unchanged function, sync.py:36-42).

S3 layout under `key` (new; the VM never wrote to S3, D6, so no data migration exists to break):
- `{key}o/{relpath}~{objid}` — immutable data objects; `objid` = uuid7 hex (no dashes). Never overwritten.
- `{key}original.{ext}` — the retained upload, out of band (not in the manifest), written once per log.
- Local stamp file `{dir}/.mate-gen.json` = `{"key", "gen", "files": {relpath: objid}}`; never uploaded.
- Excluded from manifests: root `original.*`, anything named `.mate-*`, temp dirs `.mate-tmp-*`.

The DB row is the only source of truth for "what is the current content of this dir".

#### 3.4.2 Persist (writers) — fenced
```
persist_dir_sync(dir, *, mode="replace"|"merge", changed=None, deleted=None, base_gen=None) -> int
```
Under `advisory_lock_sync(STORAGE_DIR, key, timeout=STORAGE_LOCK_TIMEOUT_S (60))` and the per-dir
in-process `threading.RLock` (`_dir_lock(dir)`, shared with hydrate on the same pod):
1. `row = SELECT gen, manifest, deleted_at FROM storage_generations WHERE key=:k`.
2. If `row.deleted_at` → raise `StorageKeyDeleted` (the writer belongs to a deleted log/user; never
   resurrect). If no row and the key has a `log_id`, insert only if the log exists:
   `INSERT INTO storage_generations (...) SELECT ... WHERE EXISTS (SELECT 1 FROM process_logs WHERE id=:log_id)`;
   0 rows → `StorageKeyDeleted`.
3. Compute the new file set:
   - `replace`: the local tree (minus exclusions). Requires `base_gen` (default: the local stamp gen,
     0 if no stamp) `== row.gen` (0 if no row), else raise `StaleGeneration(key, local, remote)`.
   - `merge`: `row.manifest.files` − `deleted` ∪ {each `changed` relpath → new object}. No base check
     (independent keys; last writer per file wins, which is the `ResultCache` semantic today).
4. Upload only files whose (relpath, size, sha-less identity) is new: every `changed` file in merge mode;
   in replace mode every local file whose stamp objid is missing or whose size/mtime_ns changed since the
   stamp was written (stamp also stores `size`, `mtime_ns`). Each upload goes to a fresh `objid` key.
5. CAS: `UPDATE storage_generations SET gen=gen+1, manifest=:m, deleted_at=NULL, gc_after=:now+grace,
   updated_at=:now, updated_by=:pod WHERE key=:k AND gen=:row_gen RETURNING gen` (or the INSERT for gen 1).
   0 rows can only happen to a writer that bypassed the lock (or after `LockLost`): raise `StaleGeneration`.
6. Reconcile local to the new manifest (delete local files not in it, except exclusions) and write the
   stamp atomically (tmp + `os.replace`). Update the in-process `_validated[key] = (gen, now)`.
7. Errors: S3 or DB failure raises `StoragePersistError` (new: today errors are swallowed). Objects already
   uploaded and not referenced are reclaimed by GC.

Async wrappers keep their names (`persist_dir`, `persist_log`) and gain the same keyword arguments.

#### 3.4.3 Writer rules (who uses which mode)
| writer | file:line today | mode | lock above persist |
|---|---|---|---|
| `ResultCache.set` | cache.py:72-81 | merge, `changed={file}` | none (STORAGE_DIR inside persist) |
| `ResultCache.delete` | cache.py:105-109 | merge, `deleted={files}` (new: propagates) | none |
| `ResultCache.clear(keep_reserved)` | cache.py:111-134 | merge, `deleted=` all non-`__*` (or all) files in the current manifest; replaces `delete_dir_remote_sync`+`persist` | none |
| import finalize | dispatch.py:364,542 | replace | `LOG_DATA(log_id)` around write-parquet + persist |
| cell edit / bulk fill | event_editing.py:165-268 | replace (hydrate first under the lock) | `LOG_DATA(log_id)` replaces the asyncio lock (event_editing.py:36-48) |
| duplicate / hub use / hub publish | log_aggregates.py:1251, hub/service.py:584-586, hub/storage.py:117-119 | replace on a brand-new key | none needed (new ids) |
| log delete / results delete | log_aggregates.py:1276,1284 | `tombstone_dir_sync` | `LOG_DATA(log_id)` |
| user delete | user_deletion.py:132 | `tombstone_user_sync(user_id)` | none |
| migration tool `to_s3` | migration.py:58 | replace with `base_gen=0` | n/a (one-shot, write freeze) |

`StaleGeneration` on a replace under `LOG_DATA` is a bug signal (someone wrote without the lock): the request
returns `409 {"code":"log_changed"}`, the import job fails with a clear error. The coordinator must not let a
superseded job's `ResultCache.set` resurrect cleared results; that is enforced by Jobs-track run fencing
(the write happens only while the job's lease/epoch is current). This spec exposes
`ResultCache(..., fence: Callable[[], None] | None)` called right before step 5 so the Jobs track can plug the
check in without touching storage code (see §4.4).

#### 3.4.4 Delete = tombstone
`tombstone_dir_sync(dir)`: under STORAGE_DIR lock: `UPDATE ... SET gen=gen+1, manifest='{"v":1,"files":{}}',
deleted_at=:now, gc_after=:now WHERE key=:k` (insert a tombstone if no row), then `s3.delete_prefix(key)`
(existing), wipe local, `quota.invalidate_usage_cache()`.
`tombstone_user_sync(user_id)`: same `UPDATE ... WHERE user_id=:u` (index), then delete the user prefix.
`tombstone_log_sync(user_id, log_id)`: `WHERE log_id=:l` (log dir + all its module result dirs).
Tombstones are removed by GC after `STORAGE_TOMBSTONE_TTL_S` (7 d).

#### 3.4.5 Hydrate (readers) — generation-checked
```
hydrate_dir_sync(dir, *, include_original=False) -> None   # same name, same call sites
```
1. Local mode → return (unchanged behaviour).
2. If `_validated[key]` is younger than `STORAGE_GEN_CHECK_TTL_MS` (default **0** = always check) → return.
3. `row = SELECT gen, manifest, deleted_at ...` via sync pool with `with_db_retry` (deadline 10 s). If the DB
   is unavailable: serve the local copy if a stamp exists (log `storage.hydrate_stale_served`), else raise
   `DatabaseUnavailable` (→ 503).
4. Under `_dir_lock(dir)`:
   - no row: if a stamp exists → the dir was never persisted remotely or got purged → wipe local files
     (leave originals); else leave local untouched (a fresh dir being written on this pod).
   - `deleted_at` set → wipe local, drop stamp.
   - `stamp.gen == row.gen` and local sizes match the stamp → `eviction.touch`, done.
   - otherwise: for each manifest file whose stamp objid differs or local file is missing/size-mismatched,
     download `{key}{obj}` to `{dir}/.mate-tmp-{uuid}/{relpath}`, verify size, `os.replace` into place and
     `os.utime(path, ns=(t,t))` with `t = time.time_ns()` (guarantees a new `(ino, mtime_ns)` for the mtime-
     keyed caches); delete local files not in the manifest; remove the tmp dir; write the stamp last.
5. `_validated[key] = (row.gen, monotonic())`.

`include_original=True` additionally ensures `original.*` (replaces the separate `hydrate_original_sync`
download logic; that function stays as a thin wrapper).

Consistency guarantees: read-your-writes across pods (the CAS commits before the writer returns and every
read checks the row); no lost update (CAS + lock); no resurrection (tombstones + log-exists insert guard);
per-file atomic swaps (a reader with an open file keeps the old inode). Not guaranteed: a single reader
opening `events.parquet` and `cases.parquet` at different moments can see two generations; same as today
within one pod, documented.

Cost: one PK lookup per hydrate call (~0.3-1 ms in-cluster). Measured on staging in step S7; if p95 read
latency regresses > 5 %, set `STORAGE_GEN_CHECK_TTL_MS` per call site (e.g. 250 ms for dashboard card reads)
and add a Bus-track `storage.gen` NOTIFY that clears `_validated` early (topic reserved, §4.7).

`ResultCache` read semantics (modules/cache.py):
- `get` and `exists` run inside `ResultCache.reading()` (lease + `hydrate_dir_sync`, blocking, off the
  loop): a pod whose result dir is cold or behind serves the generation another pod published and never
  recomputes or republishes it. Local mode: `exists` is a plain file check (no thread hop).
- Every platform read of a module's cache files goes through `reading()` or `get`/`exists`; `ResultCache.dir`
  alone may be cold.
- `ctx.cache.dir` is write scratch: no hydrate at call start. Writes there are published by the call
  (PROTOCOL.md §7); reads go through `get`/`exists`.
- Currency is not a storage property: a published result can predate the log's latest data change.
  Modules stamp results with `EventLog.data_revision` (`mate.sdk.freshness`, `ctx.event_log.data_revision`,
  ctx meta `data_revision` over the bridge) and treat a mismatch or unknown revision as a miss. Never by file
  mtime (a hydrated file's mtime is its download time, see above) or by listing the dir. Accepted cost: one
  recompute per old (unstamped) result after the deploy that introduces stamping, and one after each
  committed filter.
- Stamps are relative to their log. A hub dataset snapshot ships a stamped result only if it is stamped at
  the source log's current revision and restamps it to the copy's starting revision 0; other stamps are
  stale and stay behind (`hub/storage.py` `ships`, `_copy_result`), so a copy never serves them once its
  own revision reaches that number.

#### 3.4.6 In-process caches keyed by file identity
`_READ_CACHE` (event_log_access.py:62,77) switches its key to `file_identity(path)` (`(path, mtime_ns, size)`)
plus `st_ino`; `file_identity` gains `st_ino` too. With the `os.utime` in 3.4.5 every swapped file gets a
new identity. `_VARIANT_TABLE_CACHE` already uses `file_identity`.

#### 3.4.7 Garbage collection (tick `storage.gc`, 5 min)
`SELECT key, gen, manifest, deleted_at FROM storage_generations WHERE gc_after <= :now ORDER BY gc_after LIMIT 200`.
For each: list `{key}o/`; delete objects not referenced by the manifest and with `LastModified < now -
STORAGE_GC_GRACE_S` (900 s; covers a reader still downloading an older manifest). Then
`UPDATE ... SET gc_after=NULL WHERE key=:k AND gen=:gen` (if gen moved on, leave it for the next pass).
Tombstones older than `STORAGE_TOMBSTONE_TTL_S` are deleted after their prefix is confirmed empty.
A reader that loses the race (object GC'd mid-download, only possible after 15 min) re-reads the row and
retries once.

#### 3.4.8 Quota
`s3.usage` (quota.py) counts unreferenced objects until GC; bounded by grace × write rate. Accepted.

### 3.5 Import originals and wizard staging

#### 3.5.1 Originals reach the worker
- New `persist_original_sync(dir)` uploads `dir/original.*` to `{key}original.{ext}` (multipart, existing
  `upload_object`). Called **before** any `event_log.import` job is submitted: wizard confirm and direct
  upload (routes/event_logs.py:498-560), watched-folder `_import_one` (ingest/watch.py:161ff), import-from-URL,
  any other submitter of the import job (`rg 'IMPORT_JOB_TYPE|"event_log.import"'` in that PR; known: ingest/watch.py:211, routes/event_logs.py, services/log_aggregates.py reimport/remap paths). Failure → 503 (upload)
  or a recorded watch-file failure; no job is submitted without its original.
- `_run_import` (ingest/dispatch.py:159) calls `await storage_sync.hydrate_original(user_id, log_id)` before
  opening `original_path`. `original_path` stays in the payload (same absolute path on every pod: `DATA_DIR`
  is `/app/data` everywhere) for mixed-version compatibility.

#### 3.5.2 Staging in S3 (S3 mode only)
- Staging dirs `staging/{uid}/{token}/` become generation-managed keys (no `log_id`; `user_id` parsed).
- `/stage` (event_logs.py:151): write locally as today, then `persist_dir_sync(root, mode="replace")` and
  `persist_original_sync(root)` before answering.
- Probe/unpack/confirm (event_logs.py:203-252, 420-503): `hydrate_dir_sync(root, include_original=True)`
  before `resolve_staged`. Archive member unpack takes `advisory_lock(STAGING_ARCHIVE, f"{uid}/{token}")`
  instead of `staging.lock_for` (staging.py:108-121), hydrates the archive dir, writes the member slot,
  persists the slot and the archive manifest (merge, `changed={"manifest.json"}`).
- Confirm: S3 server-side `copy_object({staging_key}original.{ext} → {log_key}original.{ext})` (new
  `s3.copy_object`), move the local file if present (else nothing local; the worker hydrates), tombstone the
  staging key.
- Local mode: unchanged (single process).

#### 3.5.3 Staging sweep
Local per-pod sweep stays in a per-pod loop (hourly). Remote tick `staging.sweep_remote` (15 min):
`SELECT key FROM storage_generations WHERE key LIKE :staging_prefix AND updated_at < :now - STAGING_TTL`
(LIKE on a prefix; few rows) → `tombstone_dir_sync`. Infra adds an S3 lifecycle rule expiring
`{prefix}/staging/` after 2 days as a backstop.

### 3.6 Cache reaper with emptyDir budget
- Volumes (Infra track applies): `/app/data` = emptyDir `cache` with `sizeLimit: ${CACHE_EMPTYDIR_GI}Gi`;
  `/tmp` = emptyDir `tmp` with its own `sizeLimit` (offload children, `ff-mod-*` workdirs, parquet
  handoffs). Staging lives under `/app/data/staging` and counts against the cache volume.
- Env per overlay: `LOCAL_CACHE_MAX_BYTES = 0.6 × sizeLimit` (headroom for in-flight imports, staging and
  downloads not counted by `cache_dirs()`), `CACHE_EVICT_DRY_RUN=false` (after the staging soak),
  `CACHE_EVICT_MIN_AGE_SECONDS=300`, `CACHE_EVICT_INTERVAL_SECONDS=30`.
- `cache_dirs()` adds hub revision dirs (`datasets/**/r*/data`, `.../results/*`) and settled staging dirs.
- `_remote_has_copy` (eviction.py:243-252) → `generations.is_local_clean(dir)`: stamp exists, stamp gen ==
  DB gen, and every local non-excluded file matches the stamp (size, mtime_ns). Never evicts unpersisted
  data; on DB unavailability returns False (never delete on doubt).
- High-water guard: before a hydrate downloads N bytes, if `cache_total + N > 0.85 × sizeLimit`
  (`CACHE_HARD_LIMIT_BYTES`), run one synchronous `evict_once` (ignoring `min_age`) for the shortfall; if still
  short, raise `StorageCacheFull` → 503 `Retry-After: 10` (never let the kubelet evict the pod).
- `cache_bytes` and the budget go into `pod_heartbeats.stats` and a structlog line per sweep.

### 3.7 MCP

#### 3.7.1 Stateless streamable HTTP
`FastMCP("Mate", ..., stateless_http=True)` (mcp/server.py:44). Each POST is self-contained; no
`Mcp-Session-Id` is issued; GET (server-initiated stream) returns 405, which spec-compliant clients handle.
`mcp_session_manager()` stays entered in the lifespan (the stateless manager still needs its task group).
`wait_for_job` already streams within one request and polls the job row. Progress notifications sent
inside a request still work. Nothing else changes in auth (`MCPAuthMiddleware`) or tools.

#### 3.7.2 Rate limits in Postgres (**PG-only**; SQLite fallback = today's in-memory buckets)
Token bucket per `(scope, subject)`, refill `rate/60` per second, capacity `max(rate, burst)`:
```sql
INSERT INTO rate_limit_buckets AS b (scope, subject, tokens, updated_at)
VALUES (:scope, :subject, :cap - 1, timezone('UTC', clock_timestamp()))
ON CONFLICT (scope, subject) DO UPDATE
   SET tokens = LEAST(:cap, b.tokens + EXTRACT(EPOCH FROM timezone('UTC', clock_timestamp()) - b.updated_at) * :refill) - 1,
       updated_at = timezone('UTC', clock_timestamp())
 WHERE LEAST(:cap, b.tokens + EXTRACT(EPOCH FROM timezone('UTC', clock_timestamp()) - b.updated_at) * :refill) >= 1
RETURNING tokens;
```
1 row → allowed. 0 rows → denied; `retry_after = ceil((1 - current) / refill)` from
`SELECT LEAST(:cap, tokens + EXTRACT(EPOCH FROM timezone('UTC', clock_timestamp())-updated_at)*:refill) FROM ...`.
Row-level locking of the upsert serialises concurrent calls for one subject; no advisory lock needed.
DB transient error → **fail open** (allow, log `mcp.rate_limit_unavailable`): a limiter must not turn a
failover into an MCP outage.

#### 3.7.3 Concurrency caps in Postgres (**PG-only**; SQLite fallback = today's semaphores)
Acquire (after the existing per-pod semaphores, which stay as a cheap first gate):
```sql
BEGIN;
SELECT pg_advisory_xact_lock(:rate_limit_ns, hashtext('mcp.conc:*'));      -- LockNs.RATE_LIMIT; global first, then user: no deadlock
SELECT pg_advisory_xact_lock(:rate_limit_ns, hashtext('mcp.conc:' || :user));
SELECT count(*) FROM rate_limit_leases WHERE scope='mcp.conc' AND subject='*'   AND expires_at > :now;
SELECT count(*) FROM rate_limit_leases WHERE scope='mcp.conc' AND subject=:user AND expires_at > :now;
-- if both under cap:
INSERT INTO rate_limit_leases VALUES (:id1,'mcp.conc','*',:pod,:now,:now+:ttl), (:id2,'mcp.conc',:user,:pod,:now,:now+:ttl);
COMMIT;
```
Full → poll every 250 ms up to `MCP_GATE_WAIT_S` (30) then the existing rate-limited error with
`retry_after=5`. Release: `DELETE ... WHERE id IN (:id1,:id2)`. A per-pod renewer extends held leases
every 60 s (`expires_at = now + MCP_LEASE_TTL_S` (300)); a killed pod's leases expire. DB error →
fail open (per-pod semaphore still bounds).

### 3.8 Lifespan, roles, readiness, shutdown

#### 3.8.1 Role matrix (`MATE_ROLE` = `settings.role`, introduced by jobs J3: `all` default for VM/lite/tests, `api`, `worker`)
| component | all | api | worker |
|---|---|---|---|
| `_purge_legacy_storage_once` | deleted | deleted | deleted |
| `ensure_dirs` (emptyDir) | yes | yes | yes |
| schema gate (3.8.3) | yes | yes | yes |
| module loader `load_all` (prebuilt in k8s, Images track) | yes | yes | yes |
| `TickScheduler` | yes | yes | yes (role-filtered ticks) |
| usage writer (per pod) + final flush | yes | yes | yes |
| watched-folder poll loop | yes | no | yes |
| eviction reaper (per pod) | yes | yes | yes |
| `db_backup_loop` | only if `DB_BACKUP_IN_APP` | never (tick if enabled) | never |
| shutdown `backup_sync` | only if `DB_BACKUP_IN_APP` and role `all` | never | never |
| MCP session manager | if enabled | if enabled | no (no ingress) |
| `ResourceSampler` + heartbeat writer | yes | yes | yes |
| HotReload | dev only | no | no |
| `seed_sample_content` task | via tick | via tick | no |
| Jobs-track components (runtime, reconcile, coordinator wiring) | Jobs track | Jobs track | Jobs track |

Startup refusals (exit 1 with a clear log line): `MODULE_UPLOAD_ENABLED=true` and `MATE_ROLE != all`
(uploaded modules are per-pod files, loader `_id_locks` loader.py:751 are process-local, D16);
`STORAGE_MODE=local` and `MATE_ROLE != all` (local storage cannot be shared); Postgres URL missing while
`MATE_ROLE != all`.

#### 3.8.2 Startup order (k8s)
`ensure_dirs` → logging → engine (resilient) → schema gate (blocks, retries) → `pod_heartbeats` upsert →
Jobs-track runtime/bus → loader → coordinator → `TickScheduler.start()` → per-pod loops → MCP manager →
`mark_ready()`. This track owns `routes/health.py` as a **check registry** (S5): `register_readiness(name,
fn)` and `register_liveness(name, fn)`; jobs J3/J9 register the worker draining/fenced and loop-stall checks.

#### 3.8.3 Readiness
- `GET /health` unchanged (static; kept for compose, `make lite`, the harness and the k8s startupProbe).
- `GET /health/live` → 200 unless a registered liveness check fails (worker: claim/heartbeat loop stalled
  > 120 s, spec 02). Used as the k8s livenessProbe on api and worker.
- `GET /health/ready` → 200 `{"status":"ready","pod":..,"role":..}` iff `startup_complete and not
  is_shutting_down() and schema_ok` and every registered readiness check passes (worker: not draining, not
  self-fenced); else 503. No DB query per probe. There is no separate `/ready`.
- `schema_ok`: at startup read `SELECT version_num FROM alembic_version` (with retry until
  `SCHEMA_WAIT_S` (600) then exit 1). OK iff the DB revision equals the image head or is unknown to the
  image's `ScriptDirectory` (a newer schema, i.e. this pod is N-1 during rollout/rollback; expand/contract
  guarantees compatibility). DB older than image head → keep waiting (migrate Job not done). The image head is
  read from `ScriptDirectory.from_config(...)` (alembic files ship in the image).

#### 3.8.4 Shutdown (api: `terminationGracePeriodSeconds: 80`, spec 07)
1. `preStop: sleep 10` (spec 07; endpoint removal propagates through Istio).
2. SIGTERM → `mark_shutting_down()` (shutdown.py:53) → `/health/ready` 503; SSE streams send `drain` and close
   (spec 03 §3.9); uvicorn drains with `timeout_graceful_shutdown=API_GRACEFUL_SHUTDOWN_S` (default 10, k8s
   60; the setting is introduced by bus step B5 in `cli.py`).
3. Lifespan teardown: stop `TickScheduler` (in-flight tick bodies get 5 s, then cancelled; their claim is
   simply consumed); stop MCP manager; release leader/session locks (close coord pool); final usage flush
   (`_drain_once` until empty, ≤ 3 s); `DELETE FROM pod_heartbeats WHERE pod_id=:instance_id`;
   existing child kill/unload/runtime stop; **no pg_dump** unless role `all` + `DB_BACKUP_IN_APP`;
   dispose engines.
Worker grace and job drain: Jobs track.

### 3.9 In-process locks → coordination
- Hub `_use_lock` (hub/service.py:425-440) → `advisory_lock(HUB_USE, f"{user_id}:{rev_id}", timeout=60)`; the
  body already re-checks for an existing copy inside the lock.
- `seed_user` (sample_content.py:166) → `advisory_lock(SAMPLE_SEED, user_id)` around check+import+insert
  of the `UserSetting` sentinel; `seed_sample_content` becomes tick `sample_content.seed` (idempotent).
- Staging archive lock: §3.5.2. Cell-edit lock: `LOG_DATA` (§3.4.3).
- Analytics consent invalidation (routes/analytics.py:153): `bus.broadcast("_ctl.cache.invalidate",
  {"kind":"consent","user_id":...})` (spec 03 §4.2 control topic: cluster-wide, never durable, never sent to SSE),
  handler calls the local `invalidate_consent_cache`; until the Bus track lands, `_CONSENT_TTL_SECONDS = 10`. Same topic with
  `kind: "tracking_exemption"` for services/tracking_exemption.py. MCP governance (5 s) and quota (30 s) TTLs
  accepted as is.

### 3.10 Watched folders: per-watch claims
Poll loop (worker/all role) every 30 s, per due watch:
```sql
UPDATE watched_folders
   SET scan_claimed_by = :instance_id, scan_claimed_until = <db_utcnow_plus(WATCH_SCAN_LEASE_S)>   -- 900
 WHERE id = :id AND deleted_at IS NULL AND status = 'active'
   AND (scan_claimed_until IS NULL OR scan_claimed_until < <db_utcnow>)
RETURNING id;
```
Winner runs `scan_watch` (with `persist_original_sync` per staged file, §3.5.1), then
`UPDATE ... SET scan_claimed_by=NULL, scan_claimed_until=NULL WHERE id=:id AND scan_claimed_by=:instance_id`.
Long scans renew the lease every 60 s. A killed pod's claim expires after 15 min. Manual
`POST /watched-folders/{id}/scan` uses the same claim (any status except deleted); if held → `409
{"code":"scan_in_progress"}`. Ledger rows keep their unique `(watch_id, source_name)` constraint as the last
line of defence. Works on SQLite unchanged (RETURNING supported).

### 3.11 cv4cdd model store
Moved to spec 06 step I6: `MATE_CV4CDD_MODEL_DIR=/app/shared/cv4cdd-models` on the RWX PVC `mate-shared`
(spec 07 §3.4.5), atomic upload rename, built-in models baked read-only. No `MODULE_DATA_DIR` setting and no
`mate-module-data` PVC.

### 3.12 Admin observability with N pods
- `job_log_lines`: owned by jobs J11 (spec 02 §3.13: per-pod sink, 1 s batches, cap 500 lines,
  `jobs.log_lines_dropped`). This track ships no flusher.
- `pod_heartbeats`: writer every 15 s (upsert). `ResourceSampler` reads cgroup v2 (`/sys/fs/cgroup/cpu.stat`,
  `memory.current`, `memory.max`) when present, psutil otherwise (VM/lite). Admin → System `/resources`
  returns this pod's live sample plus `pods: [...]` from rows with `last_seen_at > now-60s`.
- Log tail (system/log_buffer.py): stays per pod; response gains `pod` and the UI labels it "this pod
  only"; operators use `kubectl logs`/cluster logging.
- Every admin diagnostics response includes `pod` (header `X-Mate-Pod` on all responses for support).

### 3.13 Migrations: migrate Job, lock, expand/contract

#### 3.13.1 Runner
The lock, connect retry and `lock_timeout` live in `alembic/env.py` (spec 01 §3.5, step F2:
`pg_advisory_lock(LockNs.MIGRATIONS, 0)`, env `MATE_MIGRATION_CONNECT_TIMEOUT_S` (120),
`MATE_MIGRATION_LOCK_TIMEOUT_MS` (5000), one transaction). So `make api`, compose and lite are safe with no
wrapper. This track adds only the console script `mate-api-migrate` (`db/migrate.py`):
1. Run `alembic -c <packaged alembic.ini> upgrade head` in-process.
2. On `LockNotAvailable` (55P03, i.e. `lock_timeout` hit behind a long transaction) or a transient connect
   error after env.py's own retry: retry the whole upgrade up to `MATE_MIGRATION_RETRIES` (10) with 2-30 s
   full-jitter backoff (applied revisions are skipped).
3. Exit 0, or non-zero on any other error (ArgoCD sync fails, old pods keep serving).
`db/migrate.py` also exposes `schema_status()` for the readiness gate (§3.8.3).

#### 3.13.2 Where migrations run
- k8s: the `mate-migrate` Job is an ArgoCD **Sync hook in wave 0** (not PreSync: PreSync runs before the
  secrets and Patroni of a first sync exist). Manifest owned by spec 07 (K10, §3.10): same api image digest,
  `command: ["mate-api-migrate"]`, `backoffLimit: 3`, `activeDeadlineSeconds: 1800`, hook-delete-policy
  `BeforeHookCreation`, read-only root, `/tmp` emptyDir, netpol egress to `mate-pg`.
- Image: `CMD ["mate-api","--host","0.0.0.0","--port","8000"]` (no alembic). Spec 06 (I3) owns the Dockerfile.
- Compose (`docker-compose.yml`, `docker-compose.prod.yml`): new one-shot service `migrate`
  (`command: mate-api-migrate`, `restart: "no"`), `api` gets `depends_on: {migrate: {condition:
  service_completed_successfully}}`. `compose.dev.yml:15` keeps its inline alembic call (dev).
- `make api`, `make dev`, `scripts/lite.sh:95`: unchanged commands (env.py lock makes them safe).

#### 3.13.3 Expand/contract rule
The rule text and its checker are spec 01 §3.5 / F2 (`apps/api/tests/test_migrations_expand_only.py`, AST
scan of revisions after `0018_hub_datasets`). The checker covers: `op.drop_table`, `op.drop_column`,
`op.rename_table`, `op.alter_column(nullable=False | type_= | new_column_name=)`, `op.drop_index` on unique
indexes, `op.drop_constraint`, `op.execute`/`sa.text` strings matching
`\b(DROP|RENAME|ALTER\s+TABLE\s+\S+\s+ALTER|TRUNCATE)\b`, and `add_column(nullable=False)` without
`server_default`. Each flagged line must carry an inline `# contract: <PR or revision that removed the last
use>` comment. Indexes on large tables (`analytics_events`, `event_edits`, `process_logs`, `bus_events`) use
`postgresql_concurrently=True` inside `autocommit_block()`; idempotent backfills are allowed in `upgrade()`
only for small/pruned tables (`jobs`), otherwise they run as a tick or one-off Job. There is no
`scripts/ci/check_migrations.py`.

### 3.14 Failure modes

| event | behaviour with this design |
|---|---|
| Patroni switchover/failover (~30 s, no primary) | Request DB calls fail fast (connect timeout 5 s, pool timeout 10 s) → 503 + `Retry-After: 5`; web retries; SSE reconnects with replay (Bus). Pooled connections invalidated by `handle_error`/pre-ping. Session advisory locks lost → watchdog cancels bodies with `LockLost`; DB writes inside them are CAS/fenced so a re-run is safe. Leaders step down ≤ 8 s, new leader + epoch on the new primary. Tick claims: a claim committed on the old primary but lost in async replication is re-claimed once (idempotent bodies). Hydrate with a stamp serves local (possibly stale) data, without a stamp → 503. Persist → `StoragePersistError` → request 503 / job fails and is retried by the Jobs track; uploaded-but-unreferenced objects are GC'd. Rate limiter fails open. Usage batches re-queued. Probes unaffected (no DB), so no restart storm. |
| `target_session_attrs` hits a demoted node | connection refused by asyncpg/libpq, retried by the pool on next checkout → transient → 503 for at most the failover window. |
| api pod SIGKILL | in-flight requests fail at the client (retried); its session locks die with its backends (PG releases); its tick claim is consumed (run skipped until next interval); its MCP leases and watch claims expire (300 s / 900 s); its local cache is gone (others never depended on it, S3 + DB are authoritative); unpersisted writes never got acknowledged (persist precedes the response). |
| worker pod SIGKILL mid-import | Jobs track reaps the job; the original is in S3 (persisted before submit), so a retry on another worker works. A half-done persist leaves orphan objects only (no CAS) → GC. |
| rolling deploy (maxUnavailable 0, maxSurge 1) | migrate Job (Sync hook wave 0, expand-only) completes first; N-1 pods run against the N schema; readiness gate prevents N pods from serving before the schema is at head. New tables/columns are invisible to N-1 code. Tick names added in N run only on N pods; removed ones linger harmlessly as rows. |
| mixed-version storage | N-1 and N both speak manifests v1 (the generation scheme ships in the first k8s image; there is no pre-generation S3 data). Readers ignore unknown manifest fields; a manifest `v` > supported → treat as cache miss and fetch nothing → 503 (only possible on a rollback across a manifest format change, which then must be expand-only too). |
| mixed-version MCP | stateless: any pod serves any call. |
| S3 outage | hydrate of a stamped dir serves local; cold dir → 503; persist → error (no ack). |
| emptyDir near full | synchronous evict, then 503 `StorageCacheFull`; never kubelet eviction. |
| two pods edit the same log cell | serialised by `LOG_DATA`; second sees the first's result (hydrate under the lock). |
| stale pod writes ResultCache after a clear on another pod | merge onto the cleared manifest: only the newly set key survives (correct "clear then set"); superseded runs are prevented by the Jobs-track fence hook. |
| log deleted while a job still writes results | `StorageKeyDeleted` on persist (tombstone / log-exists guard); job fails quietly as "log deleted". |
| clock skew between pods | ticks/leases tolerate seconds; rate limits use DB clock. |

---

## 4. Public interfaces other tracks depend on

### 4.1 `mate.api.coord`
```python
# identity: mate.api.instance.instance_id() / pod_name() (spec 01 §4.1); role: settings.role (MATE_ROLE)
# namespaces: mate.api.db.ha_ids.LockNs (spec 01 §4.3); keys are hashed in SQL with hashtext()

# coord/locks.py
class LockTimeout(Exception): ...
class LockLost(Exception): ...
class LockHandle(Protocol):
    lost: asyncio.Event
    def check(self) -> None: ...                  # raises LockLost if lost
@asynccontextmanager
async def advisory_lock(ns: LockNs, key: str, *, timeout: float | None = 30.0) -> AsyncIterator[LockHandle]: ...
async def xact_lock(session: AsyncSession, ns: LockNs, key: str) -> None: ...
async def try_xact_lock(session: AsyncSession, ns: LockNs, key: str) -> bool: ...
@contextmanager
def advisory_lock_sync(ns: LockNs, key: str, *, timeout: float | None = 30.0) -> Iterator[SyncLockHandle]: ...

# coord/ticks.py
@dataclass(frozen=True)
class Tick:
    name: str
    interval: timedelta
    fn: Callable[[], Awaitable[None]]
    roles: frozenset[str] = frozenset({"all", "api", "worker"})   # matched against settings.role
    timeout: float = 300.0
async def ensure_tick(name: str, interval: timedelta) -> None: ...
async def claim_tick(name: str, interval: timedelta, *, now: datetime | None = None) -> bool: ...
async def finish_tick(name: str, *, error: str | None) -> None: ...
async def trigger_tick(name: str) -> None: ...    # admin "run now"
class TickScheduler:
    def register(self, tick: Tick) -> None: ...
    async def start(self) -> None: ...
    async def stop(self, grace: float = 5.0) -> None: ...
def get_tick_scheduler() -> TickScheduler: ...    # set in lifespan; other tracks register before start()

# coord/leader.py
@dataclass
class LeaderContext:
    name: str
    epoch: int
    lost: asyncio.Event
class LeaderElection:
    def __init__(self, name: str, *, heartbeat_s: float = 5.0, retry_s: float = 5.0) -> None: ...
    async def run(self, body: Callable[[LeaderContext], Awaitable[None]]) -> None: ...  # until cancelled
def leader_fence(name: str, epoch: int) -> ColumnElement[bool]: ...  # EXISTS(... epoch=:e AND holder=:instance_id)
```

### 4.2 `mate.api.db`
```python
# db/engine.py (additions)
def get_coord_engine() -> AsyncEngine: ...        # PG: separate small pool; SQLite: returns get_engine()
def get_sync_engine() -> Engine: ...              # psycopg3 / sqlite3, per process, lazily created
# db/resilience.py
class DatabaseUnavailable(Exception): ...
def is_transient_db_error(exc: BaseException) -> bool: ...
async def with_db_retry(fn: Callable[[], Awaitable[T]], *, op: str,
                        deadline_s: float | None = None, base_delay_s: float = 0.25,
                        max_delay_s: float = 5.0) -> T: ...
def with_db_retry_sync(fn: Callable[[], T], *, op: str, deadline_s: float | None = None) -> T: ...
def install_db_error_handlers(app: FastAPI) -> None: ...
# db/migrate.py
def main(argv: list[str] | None = None) -> int: ...   # console script `mate-api-migrate`
def schema_status() -> Literal["ok", "behind", "ahead"]: ...  # used by the readiness gate
```

### 4.3 `mate.api.storage`
```python
# storage/generations.py
@dataclass(frozen=True)
class FileRef: obj: str; size: int
@dataclass(frozen=True)
class Manifest: gen: int; files: Mapping[str, FileRef]; deleted: bool; v: int = 1
class StaleGeneration(Exception): ...             # key, local_gen, remote_gen
class StorageKeyDeleted(Exception): ...
class StoragePersistError(Exception): ...
class StorageCacheFull(Exception): ...
def current_manifest(key: str) -> Manifest | None: ...
def local_generation(local_dir: Path) -> int | None: ...
def is_local_clean(local_dir: Path) -> bool: ...
def tombstone_dir_sync(local_dir: Path) -> None: ...
def tombstone_log_sync(user_id: str, log_id: str) -> None: ...
def tombstone_user_sync(user_id: str) -> None: ...
async def gc_once(limit: int = 200) -> int: ...

# storage/sync.py (changed signatures; same names)
def persist_dir_sync(local_dir: Path, *, mode: Literal["replace", "merge"] = "replace",
                     changed: Iterable[str] | None = None, deleted: Iterable[str] | None = None,
                     base_gen: int | None = None, fence: Callable[[], None] | None = None) -> int: ...
def hydrate_dir_sync(local_dir: Path, *, include_original: bool = False) -> None: ...
def persist_original_sync(local_dir: Path) -> None: ...
def hydrate_original_sync(local_dir: Path) -> None: ...      # kept
def delete_dir_remote_sync(local_dir: Path) -> None: ...     # now = tombstone_dir_sync
async def persist_dir(...same kwargs) -> int: ...; async def persist_log(user_id, log_id, **kw) -> int: ...
async def persist_original(user_id: str, log_id: str) -> None: ...
# In local mode every function keeps today's no-op behaviour and persist returns 0.

# storage/s3.py (new helper)
def copy_object(src_key: str, dst_key: str, s: StorageSettings | None = None) -> None: ...

# modules/cache.py
class ResultCache:
    def __init__(self, log_id: str, module_id: str, user_id: str, root: Path | None = None,
                 variant: str | None = None, *,
                 fence: Callable[[], None] | None = None) -> None: ...  # fence: Jobs track run check
```

### 4.4 Hooks for the Jobs track
- `ResultCache(..., fence=...)`: called inside the STORAGE_DIR lock right before the CAS; raise to abort
  (e.g. `RunSuperseded`). The loader builds the job's `ModuleContext.cache` with the job's fence.
- `LockNs.MODULE_RUN` reserved for the coordinator; `advisory_lock` is the intended primitive.
- Tick `retention.jobs` calls the jobs track's `prune_old_jobs`.
- `job_log_lines` is written and read by jobs J11 only.
- `pod_heartbeats.stats.jobs_running`: the Jobs track provides `get_job_runtime().running_count()`.

### 4.5 Environment variables (all in `config.py` `Settings`, defaults = VM/lite behaviour)
| var | default | k8s staging/prod | meaning |
|---|---|---|---|
| `POD_NAME` | unset | Downward API `metadata.name` | pod identity |
| `MATE_BUILD_SHA` | `dev` | baked by spec 06 | in `pod_heartbeats.version` |
| `DB_CONNECT_TIMEOUT_S` | 5 | 5 | asyncpg/psycopg connect timeout |
| `DB_COMMAND_TIMEOUT_S` | 120 | 120 | asyncpg `command_timeout` |
| `DB_POOL_TIMEOUT_S` | 10 | 10 | pool checkout timeout |
| `DB_TARGET_SESSION_ATTRS` | `read-write` | `read-write` | PG only |
| `DB_IDLE_IN_TX_TIMEOUT_MS` | 60000 | 60000 | server setting |
| `DB_RETRY_AFTER_S` | 5 | 5 | 503 header |
| `DB_RETRY_DEADLINE_S` | 45 | 45 | background retry deadline |
| `COORD_POOL_SIZE` / `COORD_MAX_OVERFLOW` | 2 / 4 | 2 / 4 | coord pool |
| `SYNC_POOL_SIZE` / `SYNC_MAX_OVERFLOW` | 2 / 4 | 2 / 4 | sync pool |
| `COORD_LOCK_PING_S` | 5 | 5 | lock watchdog |
| `TICK_POLL_S` | 15 | 15 | scheduler poll |
| `LEADER_HEARTBEAT_S` / `LEADER_RETRY_S` | 5 / 5 | 5 / 5 | leader election |
| `STORAGE_GEN_CHECK_TTL_MS` | 0 | 0 | hydrate DB check TTL |
| `STORAGE_LOCK_TIMEOUT_S` | 60 | 60 | persist lock wait |
| `STORAGE_GC_GRACE_S` | 900 | 900 | GC grace |
| `STORAGE_TOMBSTONE_TTL_S` | 604800 | 604800 | tombstone lifetime |
| `LOCAL_CACHE_MAX_BYTES` | 0 | 0.6 × cache sizeLimit | reaper budget (existing) |
| `CACHE_HARD_LIMIT_BYTES` | 0 (off) | 0.85 × cache sizeLimit | synchronous evict / 503 |
| `CACHE_EVICT_DRY_RUN` | true | false after soak | existing |
| `DB_BACKUP_IN_APP` | true | false | in-app pg_dump loop + shutdown dump |
| `MCP_GATE_WAIT_S` / `MCP_LEASE_TTL_S` | 30 / 300 | 30 / 300 | MCP concurrency |
| `WATCH_SCAN_LEASE_S` | 900 | 900 | watch claim |
| `API_GRACEFUL_SHUTDOWN_S` | 10 | 60 | uvicorn drain (introduced by bus B5, listed here for completeness) |
| `SCHEMA_WAIT_S` | 600 | 600 | readiness gate wait |
| `MATE_MIGRATION_RETRIES` | 10 | 10 | `mate-api-migrate` whole-upgrade retries (env.py's own vars are spec 01 §3.5) |

### 4.6 HTTP
- `GET /health/ready` and `GET /health/live` (new): §3.8.3. Spec 07: startupProbe `GET /health`
  (`failureThreshold × period ≥ 600 s`), readinessProbe `/health/ready`, livenessProbe `/health/live`.
- `503 {"code":"db_unavailable"}` + `Retry-After` (DB), `503 {"code":"cache_full"}` + `Retry-After: 10`,
  `409 {"code":"log_changed"}`, `409 {"code":"scan_in_progress"}`. Web track handles them.
- Response header `X-Mate-Pod` on every response.
- `GET /api/v1/system/resources` gains `pods: [{pod_id, role, version, started_at, last_seen_at, stats}]`
  (run `make codegen`).

### 4.7 Bus topics used (spec 03 transport)
`_ctl.cache.invalidate` via `bus.broadcast` (control topic: every instance, not durable, never forwarded to
clients) payload `{"kind": "consent"|"tracking_exemption"|"storage_gen", "user_id"?: str, "key"?: str}`.

---

## 5. Work breakdown (ordered, PR-sized)

Each PR: `make check-changed` green, pyright ratchet not raised, commit message lists callers for every
changed shared contract (CLAUDE.md). New multi-process tests live in `apps/api/tests/pg/` (marker `pg`,
fixtures `pg_db`, `pg_proxy`, `fake_s3`, `cluster` from spec 01) and run in the `pg` lane. 00-overview §5
places these steps in the cross-track sequence and assigns shared files per wave.

**S1. (done by spec 01 F1 + F4)** The `pg` lane, planner rules, per-test databases, moto S3 and the
multi-process `cluster` harness come from spec 01. The planner paths this track needs
(`apps/api/src/mate/api/{db,coord,storage,mcp}/**`, `ingest/staging.py`, `ingest/watch.py`) are added to the
F1 `pg` rule.

**S2. DB resilience**
- Files: `db/engine.py`, `db/resilience.py` (new), `config.py`, `main.py` (`install_db_error_handlers`),
  `services/usage_recorder.py` (re-queue failed batch; final flush function `flush_all(timeout)`),
  `apps/api/tests/test_db_resilience.py`, `apps/api/tests/pg/test_failover.py`.
- Tests: `test_connection_loss_maps_to_503_with_retry_after` (SQLite: inject `OperationalError` via a
  failing session dependency); `test_terminated_backends_mid_request_returns_503_then_recovers` (pg:
  `pg_terminate_backend` all app backends, next request 503 or 200, the one after 200);
  `test_readonly_error_invalidates_pooled_connection` (pg: `SET default_transaction_read_only=on` on a pooled
  connection via ALTER ROLE in a test DB, assert it is discarded); `test_usage_batch_requeued_on_transient_error`.
- Verify: on a local docker PG, `docker restart` the DB under `hey`/curl load against `make api`: only 503s,
  no 500s, recovery < 10 s after PG is back.

**S3. Coordination primitives** (schema already in `0019_ha_foundation`, spec 01 F3)
- Files: `coord/{__init__,locks,ticks,leader}.py`, `db/engine.py` (`get_coord_engine`, `get_sync_engine`),
  `apps/api/tests/test_coord.py`, `apps/api/tests/pg/test_coord_pg.py`.
- Tests: `test_tick_claim_runs_once_across_two_instances` (pg, 2 instances × 20 concurrent claims → exactly
  1 true); `test_tick_claim_sqlite_single_process` (same contract on SQLite); `test_advisory_lock_excludes_across_engines`;
  `test_advisory_lock_lost_on_backend_terminate_cancels_body` (pg: terminate the lock backend, body gets
  `LockLost` within 2 × ping); `test_leader_steps_down_and_successor_gets_higher_epoch`;
  `test_leader_fence_rejects_write_from_old_epoch`.
- Verify: the `pg` lane (`make ci-pg`).

**S4. Migrations out of the CMD**
- Files: `db/migrate.py` (new: `main`, `schema_status`), `apps/api/pyproject.toml` (`mate-api-migrate`
  script), `docker-compose.yml`, `docker-compose.prod.yml` (`migrate` service), `apps/api/tests/test_migrate_cli.py`,
  `apps/api/tests/pg/test_migrate_cli_pg.py`, `AGENT.md` (expand/contract rule, "DB migration" bullet: the
  api no longer migrates on boot in containers), `docs/DEPLOY.md`. Not here: `env.py` (spec 01 F2), the
  Dockerfile CMD (spec 06 I3), `/health/ready` (S5), the expand/contract checker (spec 01 F2).
- Tests: `test_lock_timeout_retries_then_succeeds` (pg: hold an ACCESS EXCLUSIVE lock on a table a migration
  touches for 8 s; `mate-api-migrate` retries and finishes; protects the Job against a long transaction on an
  old pod); `test_schema_status_ahead_behind_ok` (SQLite: stamp revisions, assert the three answers).
  Concurrency of two migrators is already F2's `test_concurrent_upgrades_serialise`.
- Verify: `docker compose up` on a fresh volume (migrate runs once, api starts); `make lite` unchanged.

**S5. Lifespan per role, tick scheduler wiring, pg_dump retirement, shutdown**
- Files: `main.py` (role matrix §3.8.1, remove `_purge_legacy_storage_once`, `_retention_loop` → ticks,
  `TickScheduler`, startup refusals, schema gate, shutdown sequence), `routes/health.py` (check registry,
  `/health/live`, `/health/ready`), `storage/db_backup.py` (`DB_BACKUP_IN_APP` gate, tick body),
  `services/sample_content.py` (tick + `SAMPLE_SEED` lock), `system/pods.py` (new heartbeat writer),
  `config.py`, `shutdown.py` (`mark_ready`, `is_ready`),
  `apps/api/tests/test_lifespan.py` (extend existing lifespan tests if present).
- Tests: `test_shutdown_flushes_queued_usage_events`; `test_no_pg_dump_on_shutdown_when_in_app_backup_off`;
  `test_worker_role_does_not_start_mcp_or_api_only_ticks`; `test_upload_enabled_with_multi_role_refuses_start`;
  `test_sample_seed_two_instances_seeds_once` (pg); `test_retention_tick_runs_once_across_instances` (pg);
  `test_ready_false_until_schema_at_image_head`; `test_ready_true_when_schema_ahead_of_image`;
  `test_ready_503_when_a_registered_check_fails`.
- Verify: `make lite` boots and shuts down cleanly (no `pg_dump`, log shows usage flush); two local
  `mate-api` processes on one PG: retention tick claimed once (log `tick.claimed` on one pod).

**S6. Storage generations core**
- Files: `storage/generations.py` (new), `storage/sync.py`, `storage/s3.py` (`copy_object`, upload single
  object to explicit key), `apps/api/tests/test_storage_generations.py`, `apps/api/tests/pg/test_storage_coherence.py`.
- Tests (moto S3, both dialects unless noted): `test_cross_pod_read_sees_edit_immediately` (instance A
  persists gen 2; B's next hydrate returns new bytes); `test_stale_pod_replace_persist_raises_stale_generation`;
  `test_merge_persist_keeps_other_pods_keys`; `test_clear_not_resurrected_by_stale_pod_merge`;
  `test_tombstoned_key_refuses_persist`; `test_persist_for_missing_log_refused`;
  `test_hydrate_swaps_files_atomically_and_changes_identity` (an open file handle keeps old bytes; `file_identity`
  changes); `test_gc_deletes_only_unreferenced_objects_past_grace`; `test_hydrate_serves_stamped_local_when_db_down`.
- Verify: the PG lane; manual: two `make api` processes with MinIO, edit a cell via process A, read via B.

**S7. Storage callers**
- Files: `modules/cache.py` (merge semantics, `delete` propagates, `clear` via manifest, `fence`),
  `modules/event_editing.py` (`LOG_DATA` lock replaces `_lock_for`), `ingest/dispatch.py` (`LOG_DATA`
  around finalize+persist), `services/log_aggregates.py` (delete → `tombstone_log_sync`),
  `services/user_deletion.py` (`tombstone_user_sync`), `hub/storage.py`, `hub/service.py` (`result_files`
  excludes `.mate-*`; `HUB_USE` lock), `storage/migration.py` (`_push_one` replace `base_gen=0`, `_pull_one`
  → `hydrate_dir_sync`), `modules/event_log_access.py` (`_READ_CACHE` key = identity incl. inode).
  Commit message lists every caller from §2.4 with its new mode.
- Tests: `test_concurrent_cell_edits_on_two_instances_both_applied` (pg); `test_result_delete_propagates_to_other_instance`;
  `test_log_delete_wipes_other_instance_local_copy`; `test_hub_use_double_click_two_instances_one_copy` (pg);
  extend `test_storage_s3_transfer.py` for the new layout (replace, not add). Delete tests that asserted the
  old flat key layout.
- Verify: staging (or local MinIO + 2 processes): dashboard on pod B after recompute on pod A shows the new
  result without reload delay; measure `ResultCache.get` and `EventLogAccess` open p50/p95 before/after
  (record numbers in the PR).

**S8. Originals and wizard staging in S3**
- Files: `storage/sync.py` (`persist_original`), `routes/event_logs.py`, `ingest/staging.py` (S3-backed
  helpers, `lock_for` → `STAGING_ARCHIVE`), `ingest/watch.py`, `ingest/dispatch.py` (hydrate original),
  every other `IMPORT_JOB_TYPE` submitter, `main.py` (`staging.sweep_remote` tick).
- Tests: `test_wizard_confirm_on_other_instance_finds_staged_upload` (pg+S3: stage on A, probe on B,
  confirm on A); `test_import_job_on_other_instance_reads_original_from_s3`;
  `test_archive_member_unpack_concurrent_instances_respects_budget` (pg); `test_remote_staging_sweep_tombstones_expired`.
- Verify: staging wizard import 10× with 2 api pods: 10/10 succeed.

**S9. Cache reaper under emptyDir budget**
- Files: `storage/eviction.py` (`is_local_clean`, hub dirs, high-water guard, `StorageCacheFull`),
  `storage/sync.py` (guard call), `config.py` (`CACHE_HARD_LIMIT_BYTES`), `main.py` (503 handler), deploy
  overlay values (handed to Infra).
- Tests: `test_eviction_skips_unpersisted_dir` (replaces the `prefix_nonempty` test);
  `test_eviction_skips_dir_stale_vs_db`; `test_hydrate_over_hard_limit_evicts_then_503`.
- Verify: staging soak 48 h in dry-run (log candidates), then `CACHE_EVICT_DRY_RUN=false`; load test that
  hydrates > budget: pods stay up, cache bytes oscillate below budget.

**S10. MCP stateless**
- Files: `mcp/server.py`, `mcp/__init__.py` (docstring), `docs/MCP.md`, `apps/api/tests/test_mcp_e2e.py`.
- Tests: `test_mcp_calls_alternating_two_instances_without_session` (initialize on A, tools/call on B,
  wait_for_job on A). Replace any test that asserted `Mcp-Session-Id`.
- Verify: Claude Code + Claude Desktop (and one other listed client) against staging with 2 api pods:
  list_processes, wait_for_job.

**S11. MCP rate limits + concurrency in Postgres**
- Files: `mcp/limits.py` (backend selection by dialect; `check_rate_limit`/`check_write_rate_limit` become
  `async`; `concurrency_gate` gains PG leases + renewer), `mcp/auth.py:147`, `mcp/core.py:118,149`,
  `main.py` (`retention.rate_limits` tick), `apps/api/tests/test_mcp_core.py`, `apps/api/tests/pg/test_mcp_limits_pg.py`.
  Callers (commit message): `mcp/auth.py` (await), `mcp/core.py` (await), tests.
- Tests: `test_rate_limit_shared_across_instances` (pg: burst 5, 3 calls on A + 3 on B → 6th denied with
  retry_after ≥ 1); `test_rate_limit_fails_open_when_db_unavailable`; `test_concurrency_cap_global_across_instances`;
  `test_expired_lease_of_dead_pod_frees_slot`; existing SQLite bucket tests keep guarding the fallback.
- Verify: PG lane; staging smoke with a scripted client at 2× the limit.

**S12. Watched-folder claims**
- Files: `main.py` (poll loop → claim), `ingest/watch.py`, `routes/watched_folders.py` (manual scan claim, 409),
  `apps/api/tests/test_watched_folders.py`, `apps/api/tests/pg/test_watch_claims.py`.
- Tests: `test_watch_poll_two_instances_import_once` (pg+S3, 3 new files → 3 imports total);
  `test_manual_scan_while_claimed_returns_409`; `test_expired_claim_is_taken_over`.
- Verify: staging watch with interval 60 s and 2 workers: ledger shows each file once.

**S13. removed** (cv4cdd model store moved to spec 06 I6, §3.11).

**S14. Admin observability**
- Files: `system/metrics.py` (cgroup v2),
  `system/pods.py`, `routes/system.py` (`pods`), `routes/analytics.py` + `services/tracking_exemption.py`
  (bus invalidation or 10 s TTL), `main.py` (`X-Mate-Pod` middleware), web Admin → System/Jobs labels
  (`apps/web`, `make codegen`).
- Tests: `test_cgroup_sampler_reads_memory_current` (tmp fake cgroup dir); `test_resources_lists_live_pods_only`.
  (Cross-pod job logs are tested in jobs J11.)
- Verify: staging Admin → System lists all pods.

**S15. Failover / rolling-deploy drill (acceptance; with Jobs/Bus/Web/Infra)**
- Files: `scripts/ha/drill.py` (load: browse, wizard import, cell edit + cross-pod read, MCP `wait_for_job`,
  SSE open), `docs/k8s/ha/DRILL.md` (procedure + recorded results).
- Scenarios: `patronictl switchover`; delete the primary pod; rolling api deploy including an expand
  migration; `kubectl delete pod` of an api and a worker mid-import; emptyDir pressure.
- Pass criteria: 0 HTTP 500; 503s only inside failover windows (≤ 40 s); 0 lost/duplicated imports or
  cell edits; 0 stale reads after an acknowledged write; 0 duplicate tick runs (`scheduler_ticks.run_count`
  vs. log lines); no pod restarts from probes.

Order/parallelism (after F3/F4; waves in 00-overview §5): S3 → S2 (consecutive waves: both edit `db/engine.py`) → S4, S5, S6 (parallel after S3) → S7 → S8, S9 → S15.
S10 needs only F1. S12 after S3. S11 after S3. S14 after S5.

---

## 6. SQLite / lite-mode behaviour

| feature | SQLite (tests, `make lite`, VM until cutover) |
|---|---|
| `advisory_lock` / `_sync` | process-local `asyncio.Lock` / `threading.Lock` only |
| `xact_lock`, `try_xact_lock` | no-op / always True (SQLite serialises writers) |
| ticks | same SQL, works (single process claims every due tick) |
| leader election | always leader, epoch 1, no table writes |
| DB resilience | `connect_args` not applied; 503 mapping still active (e.g. `database is locked` is **not** classified transient) |
| migrations | `env.py` skips the PG lock (spec 01); `mate-api-migrate` works on SQLite; `make api`/lite unchanged |
| readiness gate | same logic (alembic_version exists on SQLite) |
| storage generations | used only when `STORAGE_MODE=s3`; same SQL on SQLite via the sync sqlite3 engine. Local mode: all storage functions keep today's no-op behaviour byte for byte |
| staging | local disk unless S3 mode |
| rate limits | **PG-only**; SQLite keeps in-memory token buckets and semaphores (documented in `mcp/limits.py`) |
| watch claims | same SQL (RETURNING, SQLite ≥ 3.35) |
| pod_heartbeats | same SQL; written in lite too (cheap) |
| role | `MATE_ROLE=all` default: everything runs in one process exactly as today, minus the legacy purge |
| `DB_BACKUP_IN_APP` | default true: the VM keeps hourly + shutdown backups unchanged |

Raw SQL in this spec uses only constructs both dialects support except the rate-limit upsert
(`LEAST`, `EXTRACT`, `timezone('UTC', clock_timestamp())`), the advisory lock functions and `postgresql_concurrently`, each
behind a dialect check (`is_postgres()`).

---

## 7. Risks and open questions

### Risks
1. **Hot-path latency** (§3.4.5): one PK lookup per `ResultCache.get`/`EventLogAccess` open; dashboards fire
   dozens per page. Mitigation: measure in S7; per-call-site TTL + `storage.gen` NOTIFY invalidation as the
   prepared fallback.
2. **Pool exhaustion**: session locks and sync-thread lookups now use their own pools; the hard cap is
   Patroni `max_connections`. Mitigation: budget in §3.2.2, `db_pool_in_use` in heartbeats, alert at 80 %.
3. **Persist now raises** (contract change): callers that relied on swallowed errors (ResultCache.set in
   module jobs, hub publish) now fail loudly during S3/DB blips. Intended (no silent divergence), but job
   retry policy (Jobs track) must cover `StoragePersistError` as retryable.
4. **Session locks across failover**: correctness rests on CAS/fencing in every body; a future caller that
   writes non-idempotently under `advisory_lock` reintroduces races. Mitigation: docstring contract + review
   rule; Jobs-track coordinator writes are CAS already in their spec.
5. **Expand/contract discipline is new**; the checker is heuristic (string/AST). Mitigation: reviewers treat
   `# contract:` as a release-gated item; S15 drill includes a migration.
6. **RWX manilabronze** for cv4cdd models (`mate-shared`, spec 07) and TF SavedModel loads over NFS: slower
   cold load. Accepted.
7. **Async replication** loses the last committed tick/epoch/generation on failover. Ticks/epochs: tolerable
   (§3.2.5). Generations: a lost CAS means the row says gen N while objects for N+1 exist and the writer was
   acked → **acknowledged write lost** for edits in the last ~ms before failover. Patroni runs
   `synchronous_mode: true` (decided); the loss remains possible only while the sync standby is down.

### Open questions
1. Resolved: one combined `0019_ha_foundation`, owned by spec 01 F3.
2. Resolved: no PgBouncer (spec 07); the app connects to the `mate-pg` primary Service.
3. Resolved: `synchronous_mode: true`, not strict (spec 07 §3.8.2).
4. CIT ephemeral-storage quota per pod (sets `CACHE_EMPTYDIR_GI`, budget and hard limit). Spec 07 K0.
5. Keep the in-app pg_dump as a third backup (as a tick) or rely only on WAL-G + CronJob (D13)? Spec default:
   off in k8s.
6. Which MCP clients must be smoke-tested against stateless mode (S10)?
7. Are interval/continuous watched folders configured in prod (affects S12 urgency only)?
8. Should Admin → System offer "run tick now" (uses `trigger_tick`)? Cheap; default no UI until asked.
9. Jobs track (J6): `ResultCache(fence=...)` is the run-fencing hook; `StoragePersistError` is treated as a
   lease-loss-equivalent failure (requeue if `resumable`).
