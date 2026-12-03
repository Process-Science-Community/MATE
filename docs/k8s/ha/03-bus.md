# HA track 03: Event bus (full HA)

Status: spec, implementation-ready. Branch `k8s/ha-foundation`. Scope: FULL HA (D1, D10). This spec does not revisit
any decision: api ≥2 replicas RollingUpdate, separate job-worker Deployment (≥2), Postgres only (no Redis),
Patroni PG16 with ~30 s failover, SQLite keeps working for tests and `make lite`.

Rules that bind every PR below: `CLAUDE.md` (contract-change rule with caller list, tests that exercise the **real**
implementation, pyright ratchet, no sleep/retry-until-green tests, planner rules) and `AGENT.md` (raw SQL must run on
SQLite and Postgres unless the feature is explicitly Postgres-only with a documented SQLite fallback; §6 is that
documentation for this track).

---

## 1. Goal & non-goals

### Goals
1. **Cluster delivery.** An event published in any process (api replica, worker replica) reaches every SSE client,
   `/jobs/{id}/stream` and MCP `wait_for_job` waiter on any api replica.
2. **No duplicated work.** Work handlers (processing coordinator settle, analytics job recorder, module
   `@on_event` runners, precompute dispatch) run **once per event cluster-wide**, never once per replica.
3. **Durable at-least-once work.** A work event committed together with its state change is never lost by a pod
   kill, rolling deploy or Patroni failover; handlers are retried with leases and fencing.
4. **Lossless live UI across deploys/failover.** SSE clients reconnect with `Last-Event-ID` and receive every durable
   event they missed (bounded by retention), or an explicit `reset` that makes them re-hydrate.
5. **Tenant isolation holds by construction** on every path (live, replay, SDK subscribe): a user receives only
   events whose `user_id` equals theirs.
6. **Drain-aware streams.** Rolling updates never truncate a stream silently: bus streams hand off with a `drain`
   frame and replay; AI chat streams finish within a drain budget or end with a retryable error frame.
7. **Observable.** Listener state, outbox depth, NOTIFY queue usage, replay/reset counts and work-item backlog are
   visible without user reports.

### Non-goals
- Exactly-once delivery to SSE clients (dedupe by id makes it *effectively* once; not guaranteed under async
  replication loss, see §3.7).
- Replaying ephemeral topics (`job.progress`, `module.log.*`). They are live-only by design.
- Cross-event ordering guarantees for work consumers (handlers are state-reconciling; §3.5).
- The job queue itself (SKIP LOCKED claim, leases, reaper, fencing of job rows), leader election, MCP session state,
  web sessions, S3 coherence: other tracks. This spec defines the bus primitives they use (§4).
- Valkey/Redis backend (D10). The `BusBackend` protocol keeps that door open; nothing is built for it.

---

## 2. Current behaviour (evidence)

### 2.1 Bus core — `apps/api/src/mate/api/events/bus.py`
- Purely in-process: `EventBus._subs: list[_Subscription]`, one bounded `asyncio.Queue` per subscriber
  (`DEFAULT_QUEUE_MAXSIZE = 256`, `bus.py:30`, `:62-66`).
- Full queue drops the oldest event and logs `event_bus.subscriber_dropping` (`bus.py:125-139`).
- `EventEnvelope = {topic, payload, ts}`; no id, no origin, no sequence (`bus.py:33-40`).
- Schema validation per registered topic, reserved keys `user_id`, `log_id` preserved (`bus.py:87-118`).
- `subscribe(patterns, queue_maxsize)` is an async context manager yielding an async iterator (`bus.py:141-164`).
- Topic matching `_topic_matches`: `*` = one segment, `**` = rest, and a pattern matches any topic with **at least**
  as many segments (prefix semantics: `job.*` matches `job.queued.x`) (`bus.py:43-59`).
- Process-global singleton `get_event_bus()/set_event_bus()` (`bus.py:167-178`), created in lifespan
  (`main.py:313-314`), cleared at `main.py:509`.

### 2.2 Publishers (all in-process, all fire-after-commit in a separate step)
| Topic | Site | Notes |
|---|---|---|
| `job.queued` | `jobs/runtime.py:884` | after `session.commit()` at `:882` |
| `job.started` | `jobs/runtime.py:1248` | after the status commit at `:1236` |
| `job.failed` | `jobs/runtime.py:1224`, `:1317`, `:1334`, `:1352` | unbounded `str(exc)` |
| `job.completed` | `jobs/runtime.py:1397` | after commit at `:1395` |
| `job.cancelled` | `jobs/runtime.py:952` | |
| `job.queue.paused/resumed` | `jobs/runtime.py:837`, `:847` | in-memory `_paused_users` |
| `job.progress` | `jobs/runtime.py:253-266` | **every** tick, no throttle; fed by `loader.py:254-283` |
| `job.plan`, `log.imported`, `log.ready` | `ingest/dispatch.py:385-403`, `:560-580` | `log.imported` carries `detected_schema`, `fixed_columns` (unbounded) |
| `log.imported` (reapplied) | `services/log_aggregates.py:752-753` | |
| `module_run.updated` | `modules/processing.py:281-295` | |
| `<module>.completed` | `modules/processing.py:769` | chains precompute DAG |
| `module.installed/uninstalled` | `routes/admin_modules.py:343`, `routes/modules.py:755`, `modules/install_jobs.py:113`, `modules/uninstall.py:57` | |
| `module.log.<level>` | `modules/loader.py:320-345` | once per `ctx.logger` call, arbitrary `fields`, fire-and-forget `spawn` |
| module `ctx.bus.emit` | `modules/loader.py:176-191` (`_SdkBusAdapter`), RPC `modules/ctx_rpc.py:163-165` | `user_id` forced |

Payloads are not JSON-native: the SSE layer needs `_json_default` (`routes/events_sse.py:59-63`, `routes/jobs.py`
same helper). Several exceed Postgres' 8000-byte NOTIFY limit (`job.failed`, `log.imported`, `job.plan`,
`module.log.*`).

### 2.3 Subscribers — two classes
**Observers (need cluster fan-out):**
- `GET /api/v1/events` — `routes/events_sse.py:70-125`. Topic patterns, 15 s `: ping` heartbeat (`:49`), polls
  `is_shutting_down()` every 2 s and **returns silently** (`:95-96`). Tenant filter forwards any envelope **without**
  `user_id` to everyone (`:114-116`). No `id:` lines, no `Last-Event-ID`.
- `GET /api/v1/jobs/{id}/stream` — `routes/jobs.py:157-219`. Reads the snapshot **before** subscribing
  (`:168-174` vs `:178`): a job finishing in between leaves the stream hanging forever (pre-existing race). Tenant
  check allows `user_id is None` (`:208`).
- MCP `wait_for_job` — `mcp/toolsets/jobs.py:121-205`. Subscribes first (`:153`), polls the row every idle tick
  (`_WAIT_IDLE_TICK_S`), so correct without fan-out, only slower.
- Module SDK `ctx.bus.subscribe` — `modules/loader.py:193-202`. **No tenant filter**: a module subscriber sees every
  tenant's events (latent leak; no bundled module calls it today: `rg "bus.subscribe" modules/` is empty).

**Work handlers (must run once cluster-wide):**
- `_job_event_recorder_loop` — `main.py:107-151`, analytics row per terminal job; `record_server_event` commits on
  the passed session (`routes/analytics.py:188-246`).
- `_module_processing_loop` — `main.py:158-176` → `ModuleProcessingCoordinator.on_terminal_job`
  (`modules/processing.py:721-739`) → `_settle` (`:741-772`) publishes `module_run.updated` + `<module>.completed`.
  Serialised by an in-process `asyncio.Lock` per (log, module) (`processing.py:224-233`). Missed ticks are only
  recovered by `reconcile_boot` (`processing.py:966-1003`).
- Plain `@on_event` runners — `modules/loader.py:1418-1453` (tenant ownership check `:1433`).
- Job-backed `@on_event` runners — `modules/loader.py:1484-1532` → `precompute_dispatcher`
  (`processing.py:612-647`) or `submit_precompute`. A broadcast would submit one job per replica.

All of these are spawned once per process in lifespan (`main.py:378`, `:411`, loader `_sub_event_tasks`).

### 2.4 Web client — `apps/web/lib/ws.ts` (153 lines)
- fetch-based SSE with `Authorization: Bearer` via `rawFetch` (`ws.ts:73-77`).
- Backoff `[250 … 8000]` ms, **no jitter** (`ws.ts:34`, `:60-65`): clients of a terminating pod reconnect in lockstep.
- `frameData` parses only `data:` (`ws.ts:38-45`); `id:`/`event:` ignored; no `Last-Event-ID`; no dedupe; no reset.
- Published module-SDK alias `@/lib/ws` (`lib/runtime-externals.json:49`; used by `modules/{conformance,
  actor_performance,concept_drift_explainer,pcomp,agentsimulator}/panel/index.tsx`, `packages/module-sdk-ts/src/index.ts`,
  `lib/module-runtime.ts`): **signatures may only change additively**.
- Consumers: `components/jobs/jobs-provider.tsx:54-66` (hydrates `/api/v1/jobs?limit=100` on mount only),
  `:68-176` (subscribes `job.*`, `log.imported`, `log.ready`, `module_run.updated`; re-subscribes when `muted`
  changes, deps at `:176`); `components/settings/module-logs-tail.tsx:46-62` (`module.log.*`);
  `components/module-layout/elements.tsx` (`subscribeJob`).

### 2.5 Shutdown / drain
- `shutdown.py:1-60`: process flag `is_shutting_down()`; SSE loops exit within 2 s of SIGTERM.
- `cli.py:33`, `:44`: `timeout_graceful_shutdown=10` hard-coded.
- AI chat `routes/ai.py:557-579`: on shutdown the generator **returns mid-answer**, the user sees a truncated reply
  with no error.
- `/health` (`main.py:567-569`) is a static `ok`; no readiness distinct from liveness.

### 2.6 Infra facts relevant here
- Driver asyncpg; SQLAlchemy pool per process with `pool_pre_ping=True` (`db/engine.py`).
- Alembic head `0018_hub_datasets`. CI runs SQLite only (`apps/api/tests/conftest.py`); no Postgres service in
  `.github/workflows/ci.yml`.
- Existing bus tests: `tests/test_jobs.py:15` (`test_bus_schema_enforcement`), `:375`
  (`test_sse_events_receives_job_lifecycle`), `tests/test_shutdown_flag.py`, `tests/test_module_processing.py`,
  `tests/test_mcp_jobs.py`.

---

## 3. Target design

### 3.1 Concepts

| Term | Meaning |
|---|---|
| **Instance** | One OS process running the app (api or worker pod). `instance_id = mate.api.instance.instance_id()` (spec 01 §4.1). |
| **LOCAL scope** | Subscriber receives only events published in its own instance. Today's semantics. |
| **CLUSTER scope** | Subscriber receives events published in any instance (own instance: immediately; remote: via LISTEN). Observers only. |
| **Work consumer** | Named, durable, cluster-wide-once handler over a topic pattern set. Replaces every work subscriber in §2.3. Never a `subscribe()`. |
| **Durable topic** | Persisted in `bus_events`, gets a commit-ordered `id`, replayable. Default for every topic. |
| **Ephemeral topic** | NOTIFY-only, no id, never replayed: `job.progress`, `module.log.*`. |
| **Control topic** | Prefix `_ctl.`; NOTIFY-only; delivered to CLUSTER subscribers on **every** instance including the origin; never forwarded to SSE or modules. For cross-pod cancel/pause/reload (consumers in other tracks). |
| **Epoch** | Identity of the Postgres primary incarnation the ids belong to. Changes on failover/restart. |

Topic policy lives in one place, `events/policy.py` (§4.2). Anything starting with `_` is internal and never
serialized to a browser.

### 3.2 Data model (part of `0019_ha_foundation`, spec 01 §3.6 is authoritative)

The tables are created by spec 01 step F3, not by this track. Postgres DDL as it renders:

```sql
-- Durable events. id is assigned under LockNs.BUS_COMMIT => id order == commit order.
CREATE TABLE bus_events (
    id          bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    uid         uuid         NOT NULL,             -- dedupe key across epochs
    topic       varchar(255) NOT NULL,
    user_id     varchar(36)  NULL,                 -- tenant key (copy of payload.user_id); NULL = internal only
    payload     jsonb        NOT NULL,             -- wire-normalised JSON (§3.3.3), <= BUS_MAX_PAYLOAD_BYTES
    origin      varchar(64)  NOT NULL,             -- instance_id() of publisher
    created_at  timestamp    NOT NULL              -- naive UTC, written as timezone('UTC', statement_timestamp())
);
CREATE INDEX ix_bus_events_user_id_id  ON bus_events (user_id, id);   -- replay
CREATE INDEX ix_bus_events_created_at  ON bus_events (created_at);    -- retention
ALTER TABLE bus_events SET (autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 1000,
                            autovacuum_analyze_scale_factor = 0.05);  -- PG only (migration checks dialect)

-- Single-row metadata.
CREATE TABLE bus_meta (
    id             smallint PRIMARY KEY CHECK (id = 1),
    low_watermark  bigint   NOT NULL DEFAULT 0     -- max(id) ever deleted by retention
);
INSERT INTO bus_meta (id, low_watermark) VALUES (1, 0);
```

`created_at` is naive UTC like every other table (spec 01 §3.6); every comparison against it uses the
DB clock (`timezone('UTC', statement_timestamp())`), never `now()`. `extract(epoch FROM created_at)` on a
naive timestamp yields UTC seconds, as the wire `ts` needs.

ORM models `BusEvent`, `BusMeta` (spec 01 §3.7). **Not created**: `bus_work_items` and `bus_consumers`
(durable work consumers are out of scope for the HA release, §3.5).

Advisory lock: `pg_advisory_xact_lock(LockNs.BUS_COMMIT, 0)` from `mate.api.db.ha_ids` (spec 01 §4.3,
`BUS_COMMIT = 0x4D0E`). There is no `db/advisory_keys.py`.

Volume (sanity): durable events are job lifecycle + import + module-run updates: O(10²–10³)/h for ~30 users;
retention 60 min ⇒ table stays in the low MB. Ephemeral traffic never touches tables.

### 3.3 Publish path (Postgres backend)

#### 3.3.1 Two publish APIs
1. `await bus.publish(topic, payload)` — **unchanged signature**, never raises except `EventSchemaError`. Dispatches
   synchronously to local LOCAL+CLUSTER subscribers (as today), then `backend.enqueue(env)` puts it on the
   instance's in-memory **outbox**. Best-effort: lost if the pod dies before the outbox flushes (≤20 ms typical,
   longer during a DB outage).
2. `await bus.publish_and_commit(session, events)` — **transactional outbox**. Writes the durable events (and their
   NOTIFYs) **inside the caller's transaction** and commits it. The state change and the event
   commit or vanish together (also under async-replication loss). After a successful commit, dispatches locally.
   Required for every event that drives work or terminal UI state (§3.3.7).

#### 3.3.2 Durable write algorithm (shared by both paths)
Inside one transaction, **as the last statements before COMMIT** (publish_and_commit performs the COMMIT itself, so
callers cannot add statements after it and hold the lock):

```sql
SELECT pg_advisory_xact_lock(:bus_commit_ns, 0);             -- LockNs.BUS_COMMIT, released at COMMIT/ROLLBACK
INSERT INTO bus_events (uid, topic, user_id, payload, origin, created_at)
     VALUES (:uid, :topic, :user_id, CAST(:payload AS jsonb), :origin,
             timezone('UTC', statement_timestamp()))
  RETURNING id, created_at;                                  -- repeat per event (executemany + RETURNING)
SELECT pg_notify('mate_bus', :body);                         -- per event, in id order
COMMIT;
```

Why the lock: identity values are assigned at INSERT, not COMMIT. Without serialisation a reader can observe id 101
committed before 100, and `WHERE id > last` replay/backfill skips 100. Holding `LockNs.BUS_COMMIT` from INSERT to
COMMIT makes the commit order equal the id order, so `id > last_seen` is exact. Cost: one short critical section per
durable transaction (INSERT + COMMIT fsync, a few ms); Postgres already serialises NOTIFYing commits on its own
notify-queue lock, so throughput is essentially unchanged. Deadlock-free because the bus lock is always the **last**
lock a transaction takes and the bus statements wait on no row locks.

#### 3.3.3 Wire normalisation and size limits
- `wire_json(payload)`: `json.dumps(payload, default=_json_default, separators=(",", ":"), ensure_ascii=False)` with
  the existing `_json_default` (datetime → `utc_isoformat`, else `str`), moved to `events/wire.py` and imported by
  `events_sse.py` and `routes/jobs.py` (removes the duplicate).
- Local subscribers keep receiving the original Python objects; **remote** subscribers and work consumers receive the
  JSON-normalised dict. All cluster/work consumers in this repo already tolerate JSON (SSE, MCP, coordinator reads
  only `id`; module handlers already receive JSON over subprocess RPC).
- `BUS_MAX_PAYLOAD_BYTES` (default 262144): a durable payload larger than this is stored as
  `{"_truncated": true, "_bytes": n, **reserved keys, **scalar top-level keys ≤ 1 KiB}` and logs
  `event_bus.payload_truncated` (topic, bytes). Never raises into the caller.
- NOTIFY body (UTF-8 bytes must be `< 8000`; we cap at `BUS_NOTIFY_INLINE_MAX_BYTES` = 7500):

  ```json
  {"v":1,"k":"d","i":123,"x":"<uid hex>","o":"<instance>","t":"job.completed","u":"<user_id|null>",
   "ts":1733220000.123,"p":{...}}
  ```
  `k`: `d` durable, `e` ephemeral, `c` control. `p` omitted and `"r":1` set when the body would exceed 7500 bytes
  (durable only: the listener fetches the row).
  Ephemeral/control oversize: `job.progress` truncates `message` to 512 chars; `module.log.*` replaces `fields` with
  `{"_truncated": true}`; if still too large the event is dropped with counter `bus_notify_dropped_total{topic}`.
  Readers ignore unknown keys and drop `v` > 1 with a warning (forward-compatible mixed-version window).

#### 3.3.4 Outbox writer (non-transactional `publish`)
- Per instance: bounded deque `BUS_OUTBOX_MAX` (10000). One writer task. Flush when ≥ `BUS_OUTBOX_BATCH` (100) or
  every `BUS_OUTBOX_FLUSH_MS` (20) ms.
- One transaction per batch on a pooled SQLAlchemy connection: if the batch contains durable events run §3.3.2 for
  them (lock taken once); ephemeral/control events → `pg_notify` in the same transaction, order preserved.
- DB error (failover): keep the batch, retry with full-jitter backoff 0.25 s → 5 s cap. While failing, ephemeral
  events older than 5 s are discarded first; if the outbox is full, drop ephemeral, then the oldest durable with
  `event_bus.outbox_overflow` at ERROR and `bus_outbox_dropped_total{kind}`. `publish()` never blocks or raises.
- Shutdown: `bus.stop()` flushes with a deadline of `min(5 s, remaining grace)`; remaining events are logged and
  counted as dropped.

#### 3.3.5 Progress coalescing and rate limits (wire only)
- `job.progress`: per `payload["id"]` at most one wire send per `BUS_PROGRESS_MIN_INTERVAL_MS` (250). Latest value
  wins; a trailing flush is always scheduled so the **last** value is sent. Sent immediately when `stage` differs from
  the last sent stage.
- On any terminal `job.completed|job.failed|job.cancelled` for id X (seen by this instance via either publish path):
  drop pending progress for X and remember X in an LRU (10 000 ids, 10 min) so late ticks for X are discarded.
  Prevents a progress frame arriving after the terminal frame.
- `module.log.*`: token bucket per `(module_id, user_id)`: 50/s burst 200; excess dropped and counted.
- Local subscribers still see every tick (unchanged).

#### 3.3.6 Pattern → regex
Out of scope with §3.5 (it only served `bus_consumers.topic_regex`). `pattern_to_regex` is not shipped.

#### 3.3.7 Which publisher uses which API
| Topic(s) | API | Owner of the change |
|---|---|---|
| `job.queued`, `job.started`, `job.completed`, `job.failed`, `job.cancelled` | `publish_and_commit` in the same tx as the (fenced) job-row write | job-queue track (this track provides the API + test helper) |
| `job.queue.paused/resumed` | `publish_and_commit` with the pause-row write | job-queue track |
| `module_run.updated`, `<module>.completed` | `publish_and_commit` in `_write_row`/`_settle` tx | this track (B7), coordinated with coordinator-lock owner |
| `log.imported`, `log.ready`, `job.plan` (`ingest/dispatch.py`), reapplied `log.imported` (`services/log_aggregates.py`) | `publish_and_commit` with the log-row status commit | this track (B7) |
| `module.installed/uninstalled` | `publish_and_commit` with `record_install` / uninstall commit | this track (B7) |
| `job.progress`, `module.log.*`, module `ctx.bus.emit` | `publish` (best-effort) | unchanged |
| `_ctl.*` | `broadcast` | consumers in job/module tracks |

Until a producer is converted it keeps `publish()`; behaviour is correct but at-most-once on pod crash in the
commit→flush gap.

### 3.4 Receive path: dedicated LISTEN connection (per instance, api and worker roles)

- The listen connection is the process-wide `mate.api.db.listen.PgListener` (step B0, shared with the jobs
  channels of spec 02 §4.3): one raw `asyncpg.Connection` per instance, **outside** the SQLAlchemy pool, DSN
  `BUS_LISTEN_DATABASE_URL` (default: `DATABASE_URL` converted to plain `postgresql://`). The bus subscribes to
  `mate_bus` and registers an `on_reconnect` callback that runs steps 2-4 below. Requirements (to confirm with the DB track): reaches
  the **Patroni primary** directly (session-level; LISTEN is impossible on a standby and broken through PgBouncer
  transaction pooling); connect with `target_session_attrs=read-write`, `timeout=5`, `server_settings=
  {"application_name": "listen:<instance_id>", "tcp_keepalives_idle": "10", "tcp_keepalives_interval": "5",
  "tcp_keepalives_count": "3"}`. Budget: +1 connection per instance, shared by bus and jobs (spec 04 §3.2.2).
- Startup sequence (also used on every reconnect):
  1. connect; `LISTEN mate_bus`; register `add_listener` callback (sync; it only `put_nowait`s the raw body into an
     unbounded `asyncio.Queue` — unbounded is safe because the dispatcher drains it and NOTIFY volume is bounded by
     §3.3.5) and `add_termination_listener`.
  2. `epoch_now = SELECT md5(pg_postmaster_start_time()::text || ':' || (SELECT oid FROM pg_database WHERE datname =
     current_database())::text)` → first 12 hex chars. (Both are readable by any role; a promoted standby has a
     different start time than the old primary, and a database swapped in by restore or staging refresh, spec 07
     §3.13/§3.15, has a new oid, so cursors from the old database always get `reset`.)
  3. **Backfill** (§3.4.1).
  4. Start the dispatcher on the notification queue; notifications with `i <= last_seen_id` are dropped (already
     backfilled).
- Dispatcher (single task, preserves order): parse body; `k=d`: if `i <= last_seen_id` skip; if `r=1` fetch the row
  (`SELECT … FROM bus_events WHERE id = ANY(:ids)`, batched for consecutive refs); set `last_seen_id = i`; if
  `o == instance_id` skip delivery (already dispatched locally) else deliver to CLUSTER subscribers. `k=e`: deliver
  if `o != instance_id`. `k=c`: deliver if `o != instance_id` (origin already delivered locally in `broadcast`).
- Liveness probe: every `BUS_LISTEN_PROBE_S` (5) run `SELECT 1` with a 3 s timeout on the listen connection; failure,
  termination callback, or any exception ⇒ close and reconnect with full-jitter backoff 0.2 s → 5 s cap, forever.
  Detects a half-open socket after failover within ≤ 8 s instead of the TCP timeout.
- Additionally every 30 s run `SELECT pg_notification_queue_usage()`; export as gauge; WARN above 0.1.

#### 3.4.1 Backfill after (re)connect
```
if epoch_now == epoch_prev (or first connect):
    loop: SELECT id, uid, topic, user_id, payload, origin, extract(epoch from created_at)
            FROM bus_events WHERE id > :last_seen_id ORDER BY id LIMIT 5000
          deliver non-own-origin rows to CLUSTER subscribers; last_seen_id = max(id); until < 5000 rows
else:  # failover/restart: ids may have regressed (async replication) or advanced
    rows = SELECT … FROM bus_events WHERE created_at >= :disconnected_at - interval '10 seconds' ORDER BY id
    deliver rows whose uid is not in the recent-uid ring (last 20 000 uids delivered/published by this instance)
    last_seen_id = coalesce(max(id) over the whole table, 0)
    epoch_prev = epoch_now
    deliver synthetic EventEnvelope(topic="_bus.reset", payload={"epoch": epoch_now}) to CLUSTER subscribers
```
On first connect at boot `last_seen_id = SELECT coalesce(max(id),0) FROM bus_events` (a fresh instance has no
subscribers that need history; SSE replay handles clients).

#### 3.4.2 Health
`bus.health()` → `BusHealth(backend, listener_state: "connected"|"reconnecting"|"disabled", listener_down_since,
epoch, last_seen_id, outbox_depth, outbox_dropped, notify_queue_usage)`. Exposed
in `GET /health/details` (admin) and logged as `event_bus.stats` every 60 s. **Never** part of liveness or readiness:
a Patroni failover affects every pod at once, and failing probes would restart or unroute the whole fleet.

### 3.5 Durable work consumers: out of scope (decided in 00-overview §4.3)

The generic `register_consumer` machinery (`bus_work_items`, `bus_consumers`, claim/lease/ack, dead letters) is
**not** built for the HA release. Each work subscriber of §2.3 is handled as follows instead:

| Subscriber | Replacement | Owner |
|---|---|---|
| `_job_event_recorder_loop` (`main.py:107-151`) | terminal-hook outbox `record_job_analytics` (claimed via `jobs.settle_claimed_at`, swept via `ix_jobs_unsettled`) | jobs J5 |
| `_module_processing_loop` (`main.py:158-176`) | terminal hook `coordinator.on_terminal_job` + CAS on `log_module_runs.row_version` + `reconcile_runs` | jobs J5/J6 |
| Plain `@on_event` runners (`loader.py:1418-1453`) | stay bus subscribers with `Scope.LOCAL`: they run once, in the process that published the event. Lost only if that process dies within the dispatch (today's at-most-once) | this track, B1 |
| Job-backed `@on_event` runners (`loader.py:1484-1532`) | `Scope.LOCAL` as above, so one submit per event (no per-replica duplication). A lost dispatch is repaired by the coordinator's lazy `_ensure_one` and the 60 s `reconcile_runs` | B1 + jobs J6 |

There is therefore no `jobs.idempotency_key`. The coordinator's `asyncio.Lock` becomes
`pg_advisory_xact_lock(LockNs.MODULE_RUN, hashtext(...))` in jobs J6.

### 3.6 SSE delivery and replay

#### 3.6.1 Cursor
`id: <epoch>:<id>` on every durable frame (`epoch` = 12 hex, `id` decimal). Client sends it back as the
`Last-Event-ID` request header (the fetch client can set headers); `?last_event_id=` is accepted as fallback.
Malformed ⇒ treated as absent.

#### 3.6.2 `GET /api/v1/events` algorithm
```
cursor = parse(Last-Event-ID or last_event_id)
async with bus.subscribe(topics, scope=CLUSTER, queue_maxsize=1024) as stream:     # subscribe FIRST
    page = await bus.replay(user_id=me, patterns=topics,
                            after=cursor, limit=BUS_REPLAY_MAX_ROWS)               # §4.1
    if page.reset:            yield "event: reset\nid: {page.epoch}:{page.head}\ndata: {}\n\n"
    elif cursor is None:      yield "event: hello\nid: {page.epoch}:{page.head}\ndata: {}\n\n"
    else: for env in page.events: yield frame(env)                                 # all have ids
    max_sent = page.head if (page.reset or cursor is None) else max(cursor.id, last replayed id)
    live loop (existing heartbeat / shutdown polling kept):
        env.topic startswith "_bus.reset" -> yield reset frame with new epoch/head; max_sent = head
        env.topic startswith "_"          -> skip
        env.payload.get("user_id") != me  -> skip          # deny-by-default; see 3.8
        env.id is not None and env.id <= max_sent -> skip  # dedupe replay/live overlap
        yield frame(env); if env.id: max_sent = env.id
        if stream.dropped_durable: return                  # client reconnects with cursor and replays losslessly
```
`page.reset` is true when: `cursor.epoch != bus.epoch`, or `cursor.id < bus_meta.low_watermark`, or more than
`limit` rows match. `head` = `SELECT coalesce(max(id),0) FROM bus_events` taken **after** subscribing, so every
durable event with `id > head` arrives live.

Replay query (Postgres):
```sql
SELECT id, uid, topic, user_id, payload, origin, extract(epoch FROM created_at) AS ts
  FROM bus_events
 WHERE user_id = :user_id AND id > :after
 ORDER BY id
 LIMIT :limit_plus_one;
SELECT low_watermark FROM bus_meta WHERE id = 1;
SELECT coalesce(max(id), 0) FROM bus_events;
```
Topic filtering is done in Python with `_topic_matches` (patterns are few, rows are per-user and short-lived).

#### 3.6.3 `GET /api/v1/jobs/{id}/stream`
CLUSTER scope; **subscribe before reading the snapshot** (fixes `jobs.py:168-178` race); no ids/replay (the snapshot
is the replay); every 10 idle seconds re-read the row and, if terminal, emit it as `job.snapshot` and end
(self-heals a missed terminal event, mirrors MCP's idle tick); tenant check tightened to `user_id == me`.

#### 3.6.4 MCP `wait_for_job`
CLUSTER scope; otherwise unchanged (it already subscribes first and polls).

#### 3.6.5 Module SDK `ctx.bus.subscribe`
CLUSTER scope **and** filtered to `payload.user_id == self._user_id` (closes the latent cross-tenant leak in
`loader.py:193-202`). Topics starting with `_` are never delivered.

### 3.7 Failure modes

| Scenario | Behaviour | Guarantee |
|---|---|---|
| **Patroni failover (~30 s)** | `publish_and_commit` callers get a DB error from their own tx (their retry policy, job track). Outbox writer retries with backoff, sheds ephemeral first. Listener probe fails ≤ 8 s → reconnect loop → new primary → epoch changes → time-window backfill + uid dedupe → `_bus.reset` to SSE streams → clients re-hydrate. `LockNs.BUS_COMMIT` vanishes with the aborted tx. | No durable event committed on the surviving timeline is lost. With **async** replication, events lost with the old primary are lost **together with their state change** (same tx), so DB and event history stay consistent; clients that saw them live are reset. |
| **Rolling deploy (api)** | preStop sleep removes the pod from endpoints; SIGTERM ⇒ readiness 503, each SSE stream waits `rand(0, SSE_DRAIN_SPREAD_S)` then sends `event: drain` and closes; client reconnects (jitter 0–1 s) with `Last-Event-ID` to another pod and replays the gap. AI streams continue up to `AI_STREAM_DRAIN_S`, then emit a retryable error frame. Outbox flushed in `bus.stop()`. | No missed durable event; no silent truncation. |
| **Rolling deploy (worker)** | Outbox flushed in `bus.stop()`; job work is drained by spec 02 §3.11. | Durable events committed with their state are not lost. |
| **Pod kill (SIGKILL/OOM)** | Unflushed outbox (best-effort topics only) lost. LISTEN session closed by server. SSE clients reconnect elsewhere and replay. | Durable (`publish_and_commit`) events unaffected. |
| **Subscriber overflow** | CLUSTER SSE subscription queue (1024) drops a durable event ⇒ stream closes ⇒ client reconnect + replay. | Lossless within retention. |
| **Client offline > retention / laptop sleep** | Cursor below `low_watermark` ⇒ `reset` ⇒ client re-hydrates. | Correct state, no history. |
| **Mixed-version window** | Wire `v` field: readers drop unknown `v`, ignore unknown keys. Schema changes to bus tables follow expand/contract. | Old and new pods interoperate for one release step. |
| **Switching `BUS_BACKEND` inprocess→postgres** on a multi-replica deployment | Not supported as a rolling change (old pods would not NOTIFY). First PG-bus deploy is the k8s cutover (dump/restore, no mixed window). On staging, the first switch is a one-off `kubectl rollout restart` with `maxSurge=0`/Recreate. | Documented in the runbook. |
| **NOTIFY queue filling** (listener stuck in a long tx — impossible here, listener runs no tx) | Gauge + alert at 10 %. | |

### 3.8 Tenant isolation invariant
- Every user-scoped event **must** carry `user_id` (unchanged rule, `AGENT.md`).
- New: SSE `/events`, replay, `/jobs/{id}/stream`, and SDK subscribe are **deny-by-default**: an envelope without a
  `user_id` equal to the viewer is never sent to a browser or module. Today such events go to everyone
  (`events_sse.py:114-116`, `jobs.py:208`). An audit test (B1) publishes from every platform producer path
  covered by existing tests and asserts `user_id` is present; SSE logs `event_bus.sse_dropped_unscoped` (once per
  topic per process) so a forgotten `user_id` surfaces instead of leaking.
- `bus_events.user_id` is extracted at insert; replay filters in SQL (`user_id = :me`), never in Python only.
- Account deletion: `DELETE FROM bus_events WHERE user_id = :uid` is added to the user
  deletion path; otherwise retention removes rows within 60 min.

### 3.9 Drain-aware streaming
- `shutdown.py`: add `shutting_down_since() -> float | None` (monotonic); `mark_shutting_down()` records it.
- `/health/live` (always 200, no DB) and `/health/ready` (503 once `is_shutting_down()`, else 200; no DB). `/health`
  stays as-is for compatibility. If another track already introduced these routes, reuse them.
- `cli.py`: `timeout_graceful_shutdown=settings.api_graceful_shutdown_s` (default 10; k8s overlay 60).
- k8s (infra track applies, values defined here): `preStop: sleep 10`; `terminationGracePeriodSeconds: 80`
  (10 + 60 + 10). VirtualService routes `/api/v1/events`, `/api/v1/jobs/*/stream`, `/api/v1/ai/*`, `/mcp`:
  `timeout: 0s`, `retries.attempts: 0`. Envoy stream idle timeout must exceed the 15 s heartbeat (default 5 min OK).
- AI chat (`routes/ai.py:557-579`): on shutdown keep streaming until done or `AI_STREAM_DRAIN_S` (45) after
  `shutting_down_since()`; then yield `_sse({"error": "Server is restarting - please resend.", "retryable": true,
  "code": "server_draining"})` and return. Web `components/mate-ai/mate-ai-sidebar.tsx` shows the message with a
  "Resend" action when `retryable` is true (additive field).

### 3.10 Observability
Metrics (Prometheus names; exported once the observability track provides `/metrics`; until then the same values
are in `event_bus.stats` logs and `/health/details`):
- `mate_bus_outbox_depth` (gauge), `mate_bus_outbox_dropped_total{kind}`
- `mate_bus_publish_latency_seconds` (histogram, enqueue→commit)
- `mate_bus_deliver_lag_seconds` (histogram, `now - envelope.ts` at remote delivery)
- `mate_bus_listener_up` (gauge 0/1), `mate_bus_listener_reconnects_total`, `mate_bus_backfill_events_total`,
  `mate_bus_epoch_changes_total`
- `mate_bus_notify_queue_usage` (gauge), `mate_bus_notify_dropped_total{topic}`, `mate_bus_payload_truncated_total{topic}`
- `mate_bus_sse_connections` (gauge), `mate_bus_sse_replayed_total`, `mate_bus_sse_resets_total{reason}`,
  `mate_bus_subscriber_dropped_total{scope}`
- `mate_bus_work_pending{consumer}`, `mate_bus_work_dead_total{consumer}`, `mate_bus_work_retries_total{consumer}`,
  `mate_bus_work_duration_seconds{consumer}`, `mate_bus_work_lease_lost_total{consumer}`
Alerts: listener down > 60 s on any pod; notify queue usage > 10 %; `work_pending` oldest item > 5 min; any `dead`.
Structured log events: `event_bus.listener_connected|disconnected|epoch_changed`, `event_bus.backfill`,
`event_bus.outbox_overflow`, `event_bus.work_dead`, `event_bus.work_lease_lost`, `event_bus.sse_reset`.

---

## 4. Public interfaces (exact)

### 4.1 Python — `mate.api.events`
```python
# events/types.py
class Scope(StrEnum):
    LOCAL = "local"
    CLUSTER = "cluster"

@dataclass(frozen=True)
class EventEnvelope:
    topic: str
    payload: dict[str, Any]
    ts: float = field(default_factory=time.time)
    id: int | None = None        # durable, commit-ordered; None for ephemeral/control/not-yet-written
    epoch: str | None = None
    origin: str | None = None    # instance_id
    uid: str | None = None       # uuid4 hex
    def to_json(self) -> dict[str, Any]: ...   # {"topic","payload","ts"} (+ "id": "<epoch>:<id>" when durable)

@dataclass(frozen=True)
class Cursor:
    epoch: str
    id: int
    @staticmethod
    def parse(raw: str | None) -> Cursor | None: ...
    def __str__(self) -> str: ...              # f"{epoch}:{id}"

@dataclass(frozen=True)
class ReplayPage:
    events: list[EventEnvelope]
    reset: bool
    epoch: str
    head: int

class EventSubscription(Protocol, AsyncIterator[EventEnvelope]):
    @property
    def dropped_durable(self) -> int: ...

# events/bus.py
class EventBus:
    def __init__(self, backend: BusBackend | None = None) -> None: ...   # None => InProcessBackend()
    def register_schema(self, topic: str, model: type[BaseModel]) -> None: ...      # unchanged
    async def start(self) -> None: ...
    async def stop(self, *, drain_s: float = 5.0) -> None: ...
    async def publish(self, topic: str, payload: dict[str, Any]) -> None: ...      # unchanged signature
    async def publish_and_commit(
        self, session: AsyncSession, events: Sequence[tuple[str, dict[str, Any]]]
    ) -> list[EventEnvelope]: ...    # validates schemas, writes, COMMITs session, dispatches locally; raises on DB error
    async def broadcast(self, topic: str, payload: dict[str, Any]) -> None: ...   # topic must start with "_ctl."
    def subscribe(
        self, patterns: Iterable[str] = ("*",), *, queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        scope: Scope = Scope.LOCAL,
    ) -> AbstractAsyncContextManager[EventSubscription]: ...                      # default LOCAL = today
    async def replay(
        self, *, user_id: str, patterns: Sequence[str], after: Cursor | None, limit: int
    ) -> ReplayPage: ...
    @property
    def epoch(self) -> str: ...
    @property
    def instance_id(self) -> str: ...            # == mate.api.instance.instance_id()
    def health(self) -> BusHealth: ...

def create_event_bus(settings: Settings) -> EventBus: ...   # picks backend from BUS_BACKEND / dialect
def get_event_bus() -> EventBus: ...                         # unchanged
def set_event_bus(bus: EventBus | None) -> None: ...         # unchanged

# events/backend.py
class BusBackend(Protocol):
    async def start(self, bus: EventBus) -> None: ...        # bus gives deliver_remote / deliver_reset callbacks
    async def stop(self, *, drain_s: float) -> None: ...
    def enqueue(self, env: EventEnvelope) -> None: ...       # non-blocking, never raises
    async def write_in_tx(self, session: AsyncSession, envs: Sequence[EventEnvelope]) -> list[EventEnvelope]: ...
    async def replay(self, *, user_id: str, after: Cursor | None, limit: int) -> tuple[list[EventEnvelope], bool, int]: ...
    @property
    def epoch(self) -> str: ...
    def health(self) -> BusHealth: ...

class InProcessBackend(BusBackend): ...   # events/inprocess_backend.py
class PostgresBackend(BusBackend): ...    # events/pg_backend.py

# events/policy.py
EPHEMERAL_PATTERNS: tuple[str, ...] = ("job.progress", "module.log.*")
CONTROL_PREFIX = "_ctl."
INTERNAL_PREFIX = "_"
def is_ephemeral(topic: str) -> bool: ...
def is_control(topic: str) -> bool: ...
def is_internal(topic: str) -> bool: ...
TERMINAL_JOB_TOPICS: frozenset[str] = frozenset({"job.completed", "job.failed", "job.cancelled"})

# events/wire.py
def json_default(value: Any) -> Any: ...
def wire_json(payload: dict[str, Any]) -> str: ...
```
`from mate.api.events import EventBus, EventEnvelope, Scope, Cursor, get_event_bus, set_event_bus,
create_event_bus` (extend `events/__init__.py`).

Testing helper (for other tracks' tests, real backends only): `apps/api/tests/pg/bus_fixtures.py` provides
`pg_bus(instance_id) -> AsyncIterator[EventBus]` (started `PostgresBackend` on the per-worker test DB) and
`two_pg_buses()`.

### 4.2 Control channel contract (for job-queue and module tracks)
- Publish: `await bus.broadcast("_ctl.<area>.<verb>", payload)`; payload ≤ 7 KB JSON; delivered to CLUSTER
  subscribers on **all** instances including the origin; **not durable**: receivers must also reconcile from DB state
  (poll) because a broadcast during a listener outage is lost.
- Subscribe: `async with bus.subscribe(["_ctl.module.*"], scope=Scope.CLUSTER) as s:`.
- Reserved names (complete list; consumers owned elsewhere):
  - `_ctl.module.reload {module_id}`: module hot reload (module system).
  - `_ctl.config.changed {key}`: a `system_settings` key changed; `key="platform.maintenance"` is sent by 07 K14
    `maintenance.set_mode`, and every instance refreshes its cached mode.
  - `_ctl.cache.invalidate {cache, key?}`: drop a per-pod cache entry; first user is analytics consent (04 S14).
  A new name is added to this list in the PR that first publishes it.
  Job cancel/pause/config do **not** use `_ctl.*`: they use the jobs NOTIFY channels `mate_job_control`,
  `mate_job_config`, `mate_jobs_ready` (spec 02 §4.3) on the shared `PgListener`.

### 4.3 SQL objects other tracks rely on
- Tables `bus_events`, `bus_meta` (§3.2, created by spec 01 F3); NOTIFY channel `Channel.BUS = "mate_bus"`;
  advisory lock `LockNs.BUS_COMMIT`. Nobody else writes these tables.
- `mate.api.db.listen.PgListener` (B0), used by spec 02:
  ```python
  class PgListener:
      def __init__(self, dsn: str, *, application_name: str) -> None: ...
      async def start(self) -> None: ...                       # connects in the background, retries forever
      async def stop(self) -> None: ...
      def subscribe(self, channel: Channel) -> AsyncIterator[str]: ...   # LISTEN on first subscriber
      def on_reconnect(self, cb: Callable[[], Awaitable[None]]) -> None: ...  # after every re-LISTEN
      @property
      def connected(self) -> bool: ...
  def get_pg_listener() -> PgListener | None: ...             # None on SQLite
  ```
- No `jobs.idempotency_key` (§3.5).

### 4.4 Settings / env vars (`config.py`)
| Env | Type / default | Meaning |
|---|---|---|
| `BUS_BACKEND` | `auto` \| `inprocess` \| `postgres`; `auto` | `auto` = postgres iff `DATABASE_URL` is PostgreSQL |
| `BUS_LISTEN_DATABASE_URL` | str, default derived from `DATABASE_URL` | direct-to-primary session DSN for LISTEN |
| `MATE_INSTANCE_ID` | owned by spec 01 §4.1 (`instance_id()`, default `f"{pod_name()[:50]}/{12 hex}"`) | origin id |
| `BUS_RETENTION_MINUTES` | int 60 (5–1440) | durable event retention |
| `BUS_REPLAY_MAX_ROWS` | int 2000 | above ⇒ `reset` |
| `BUS_MAX_PAYLOAD_BYTES` | int 262144 | durable payload cap |
| `BUS_NOTIFY_INLINE_MAX_BYTES` | int 7500 (≤ 7900) | above ⇒ row reference |
| `BUS_OUTBOX_MAX` / `BUS_OUTBOX_BATCH` / `BUS_OUTBOX_FLUSH_MS` | 10000 / 100 / 20 | outbox writer |
| `BUS_PROGRESS_MIN_INTERVAL_MS` | int 250 | job.progress coalescing |
| `BUS_LISTEN_PROBE_S` | float 5 | listener probe |
| `SSE_DRAIN_SPREAD_S` | float 5 | stagger of `drain` frames |
| `AI_STREAM_DRAIN_S` | float 45 | AI answer completion budget on shutdown |
| `API_GRACEFUL_SHUTDOWN_S` | int 10 (k8s 60) | uvicorn `timeout_graceful_shutdown` |

### 4.5 SSE wire contract (browser)
- Frames: `data:` JSON `{"topic","payload","ts","id"?}`; optional `id: <epoch>:<n>`; `event:` one of
  (absent = message), `hello`, `reset`, `drain`. `: ping` every 15 s.
- Request: `Last-Event-ID: <epoch>:<n>` header, or `?last_event_id=`.

### 4.6 Web — `apps/web/lib/ws.ts` (additive only)
```ts
export interface StreamOptions {
  onReset?: () => void;       // server said: your cursor is unusable - re-hydrate state
  onReconnect?: () => void;   // a stream re-opened after a drop (not called on first open)
}
export function subscribeBus<T = Record<string, unknown>>(
  topics: string[], onMessage: Listener<T>, opts?: StreamOptions): Subscription;
export function subscribeJob<T = Record<string, unknown>>(
  jobId: string, onMessage: Listener<T>, opts?: StreamOptions): Subscription;
```
`BusEnvelope` in `lib/api-types.ts` gains optional `id?: string` (regenerated via `make codegen` if it comes from
OpenAPI; else hand-edit).

---

## 5. Work breakdown (ordered, PR-sized)

Each PR: `make check-changed` green, pyright not above the ratchet, commit message lists callers for any shared
contract it changes. "pg lane" = the Postgres pytest lane from spec 01 F1. Step ids are `B0`..`B11`;
00-overview §5 places them in the cross-track sequence and decides who edits shared files per wave.

**B0 — Shared `PgListener` (`db/listen.py`)** (the PG lane itself is spec 01 F1; nothing to do here for CI)
- Files: `apps/api/src/mate/api/db/listen.py` (new), `apps/api/tests/pg/test_pg_listener.py` (new).
- Behaviour: one raw asyncpg LISTEN connection per process (`application_name = "listen:<instance_id>"`,
  keepalives, `target_session_attrs=read-write`, asserts `NOT pg_is_in_recovery()`), multi-channel fan-out to
  per-subscriber queues, `SELECT 1` probe every `BUS_LISTEN_PROBE_S`, reconnect with full-jitter backoff, re-LISTEN
  all channels, then `on_reconnect` callbacks. Not started on SQLite. Not wired into `main.py` yet (B4 and J3 do).
- Tests (pg): `test_listener_delivers_notify_to_every_subscriber_of_a_channel`,
  `test_listener_relistens_and_calls_on_reconnect_after_pg_terminate_backend` (protects every cross-pod wake-up
  after a failover), `test_listener_survives_proxy_outage` (`pg_proxy.outage()`).

**B1 — Bus refactor: types, scopes, backend protocol, in-process backend, tenant deny-by-default**
- Files: `events/{bus.py,types.py,backend.py,inprocess_backend.py,policy.py,wire.py,__init__.py}`, `main.py`
  (`create_event_bus`, `bus.start/stop`), `routes/events_sse.py`, `routes/jobs.py`, `mcp/toolsets/jobs.py`,
  `modules/loader.py` (`_SdkBusAdapter.subscribe` scope+filter), `config.py` (bus settings).
- Behaviour: CLUSTER on the observers; InProcess backend keeps an in-memory ring (last 5000 durable events) with
  monotonically increasing ids and `epoch = "local-" + boot uuid[:8]`, so SSE replay/reset logic is identical on
  SQLite; deny-by-default tenant filter; `/jobs/{id}/stream` subscribes before snapshot + idle row re-check.
- Contract: `EventBus.subscribe/publish`, `EventEnvelope`. Callers to list: `events_sse.py:81`, `jobs.py:178`,
  `mcp/toolsets/jobs.py:153`, `main.py:118`, `main.py:168`, `loader.py:198`, `:1421`, `:1486`; publishers in §2.2.
- Tests (all against the real in-process bus): `test_local_scope_never_receives_remote_events`,
  `test_sse_drops_events_without_matching_user_id` (extend `test_jobs.py:375`),
  `test_sdk_subscribe_only_yields_own_tenant_events`, `test_job_stream_ends_when_job_finishes_before_subscribe`,
  `test_job_stream_self_heals_missed_terminal_event`, `test_pattern_regex_equivalent_to_topic_matches` (table/property),
  `test_sse_replays_from_ring_after_reconnect_with_last_event_id`, `test_sse_resets_on_foreign_epoch`.
- Verify: `make check-changed`; `make lite`, open the app, run an import, observe toasts and dock.

**B2 — (folded into spec 01 F3)** The `bus_events`/`bus_meta` tables and models ship in `0019_ha_foundation`.
Nothing to do here.

**B3 — PostgresBackend publisher: outbox, transactional publish, NOTIFY sizing, coalescing**
- Files: `events/pg_backend.py` (publisher half), `events/bus.py` (`publish_and_commit`, `broadcast`), `config.py`.
- Tests (pg lane, real Postgres): `test_publish_and_commit_rolls_back_event_with_state`,
  `test_id_order_equals_commit_order_under_concurrent_publishers` (two sessions interleaved: the later-inserted
  commits first; assert a listener sees ids ascending and backfill `id > x` misses nothing),
  `test_oversized_durable_payload_arrives_via_row_reference`, `test_oversized_ephemeral_is_truncated_not_raised`,
  `test_progress_coalesced_and_trailing_value_delivered`, `test_progress_after_terminal_is_discarded`,
  `test_publish_never_raises_while_db_unreachable` (point DSN at a closed port).
- Verify: pg lane; manual `make api` against a local `postgres:16` with `BUS_BACKEND=postgres`, `psql LISTEN mate_bus`
  shows bodies during an import.

**B4 — PostgresBackend listener: dedicated connection, reconnect, backfill, epoch, health**
- Files: `events/pg_backend.py` (listener half, on top of B0 `PgListener`), `main.py` (start the process-wide
  `PgListener` in lifespan; `/health/details`).
- Tests (pg lane, two real `EventBus` instances on one DB): `test_event_from_instance_a_reaches_cluster_subscriber_on_b`,
  `test_own_origin_event_delivered_once`, `test_listener_backfills_after_pg_terminate_backend` (terminate B's listen
  backend by `application_name`, publish on A meanwhile, assert B delivers all durable events once),
  `test_epoch_change_triggers_time_window_backfill_and_reset` (epoch function injected via constructor parameter;
  the change itself is the only thing faked), `test_listener_down_does_not_fail_readiness`.
- Verify: pg lane; local: two `uvicorn` processes on :8000/:8001 on one Postgres, SSE on :8001, import on :8000;
  `docker restart` postgres mid-import; dock reaches "completed".

**B5 — SSE replay on Postgres, retention, low watermark, drain frames**
- Files: `events/pg_backend.py` (`replay`, retention loop), `routes/events_sse.py` (hello/reset/drain), `routes/jobs.py`
  (drain), `shutdown.py` (`shutting_down_since`), `cli.py` (`API_GRACEFUL_SHUTDOWN_S`), user-deletion path (bus rows).
  The `/health/live` and `/health/ready` routes are spec 04 S5 (`routes/health.py` check registry); this step
  relies on `/health/ready` returning 503 once `mark_shutting_down()` ran.
- Retention (every instance, every 60 s; idempotent, no leader needed):
  ```sql
  WITH doomed AS (
    SELECT e.id FROM bus_events e
     WHERE e.created_at < timezone('UTC', statement_timestamp()) - make_interval(mins => :retention)
     ORDER BY e.id LIMIT 5000 FOR UPDATE SKIP LOCKED)
  DELETE FROM bus_events WHERE id IN (SELECT id FROM doomed) RETURNING id;
  UPDATE bus_meta SET low_watermark = GREATEST(low_watermark, :max_deleted) WHERE id = 1;
  ```
  (loop while 5000 rows were deleted).
- Tests: `test_sse_replays_missed_durable_events_after_reconnect` (pg),
  `test_sse_replay_excludes_other_tenants`, `test_sse_reset_when_cursor_below_low_watermark`,
  `test_sse_reset_when_replay_exceeds_limit`, `test_live_duplicate_of_replayed_event_suppressed`,
  `test_sse_closes_stream_on_durable_overflow`,
  `test_sse_emits_drain_frame_on_shutdown` (extends `test_shutdown_flag.py` style), `test_ready_returns_503_when_shutting_down`.
- Verify: pg lane + the two-process manual check with an api restart mid-import.

**B6 — removed** (durable work consumers out of scope, §3.5). The platform work handlers move to the jobs
terminal-hook outbox in J5/J6. `modules/loader.py` keeps `@on_event` as `Scope.LOCAL` subscriptions (B1).

**B7 — Transactional publishers in this track's area**
- Files: `modules/processing.py` (`_write_row`/`_settle` → `publish_and_commit`), `ingest/dispatch.py`,
  `services/log_aggregates.py`, `routes/admin_modules.py`, `routes/modules.py`, `modules/install_jobs.py`,
  `modules/uninstall.py`.
- Contract: these producers' commit points move into `publish_and_commit`; callers of each function listed.
- Tests: `test_log_ready_not_published_when_status_commit_fails` (SQLite path: in-process backend commits then
  dispatches), `test_module_run_update_and_event_atomic` (pg).
- Verify: `make check-changed`, `make lite` import flow, pg lane.

**B8 — Web client: cursor, jitter, dedupe, reset/drain, re-hydrate; monotonic job store**
- Files: `apps/web/lib/ws.ts`, `apps/web/lib/stores/jobs.ts` (`applyEvent`: ignore non-terminal events for a job
  already terminal), `components/jobs/jobs-provider.tsx` (`onReset` ⇒ re-fetch `/api/v1/jobs?limit=100` + invalidate
  `queryKeys.eventLogs()` and all `moduleRuns`), `components/settings/module-logs-tail.tsx` (no change needed; verify),
  `components/mate-ai/mate-ai-sidebar.tsx` (retryable error), `lib/api-types.ts`.
- ws.ts algorithm: parse `id:`/`event:`/`data:`/`retry:` per frame; `lastEventId` kept in a module-level
  `Map<path, string>` (survives the `muted` re-subscribe at `jobs-provider.tsx:176`) and sent as `Last-Event-ID`;
  `hello`/`reset` set the cursor; `reset` calls `opts.onReset`; `drain` aborts and reconnects after
  `random(0, 1000)` ms with `attempt = 0`; backoff = full jitter `random(100, min(8000, 250 * 2^attempt))`;
  dedupe ring of the last 512 ids per subscription; `onReconnect` after any successful re-open.
  Re-hydrate **only** on `reset` (not on every reconnect: a snapshot followed by older replayed events would regress
  state; the monotonic store guard is the second line of defence).
- Tests: Playwright `apps/web/e2e/live-updates-reconnect.spec.ts`: start an import, `context.setOffline(true)` for
  3 s during it, `setOffline(false)`; assert the dock shows the job completed and exactly one "Imported" toast.
  Second case: restart the api (lite) mid-import ⇒ `reset` path ⇒ dock correct. `pnpm typecheck`.
- Verify: `make e2e` + manual in `make lite`: watch Network tab for `Last-Event-ID` on reconnect.

**B9 — Drain-aware AI stream**
- Files: `routes/ai.py`, `config.py` (`AI_STREAM_DRAIN_S`), `components/mate-ai/mate-ai-sidebar.tsx` (if not in B8).
- Tests: `test_ai_stream_completes_within_drain_budget_after_shutdown`,
  `test_ai_stream_emits_retryable_error_when_budget_exceeded` (provider stream faked at the httpx boundary — outside
  the contract).
- Verify: `make lite`, start a long answer, SIGTERM the api, observe completion or the retryable message.

**B10 — Observability**
- Files: `events/metrics.py` (counters/gauges via the project's metrics facility, or structlog stats until it exists),
  `events/pg_backend.py`, `routes/events_sse.py`; alert rules handed to infra.
- Tests: `test_bus_health_reports_listener_down_and_outbox_depth` (pg).
- Verify: `/health/details` during a `docker restart postgres`.

**B11 — Multi-replica HA drill (sign-off evidence)**
- Files: `docker-compose.test-ha.yml` (2× api role, 2× worker role, postgres), `apps/api/tests/pg/test_bus_multi_process.py`
  (spawns two real `uvicorn` processes on the pg test DB; marker `pg`, slow-lane if the planner has one).
- Assertions: SSE on api-B gets every durable event from a job on worker-A; killing api-B mid-stream and reconnecting
  to api-C with the cursor loses nothing; `pg_terminate_backend` of every listener loses no durable event; precompute
  jobs and analytics rows exactly once (via jobs J5/J6); >8 KB `job.failed`/`log.imported` intact.
- Staging (with infra): RollingUpdate of api and worker under synthetic import load; `patronictl switchover` and a
  primary pod kill during an import. Pass = zero SSE-visible gaps (client-side id continuity log), zero duplicate
  work rows, recovery < 60 s without manual steps.

Order/parallelism (waves in 00-overview §5): B0 (after F2: it uses `instance_id()`) → B1 → B3 (after F3) → B4 → B5 → B7; B8 can start after B1 (works against
the in-process ring); B9 independent; B10 after B4; B11 last (needs F4, J5, J6).

---

## 6. SQLite / lite-mode behaviour

The Postgres-only parts are **explicitly Postgres-only** with this documented fallback (`AGENT.md` rule):

| Feature | Postgres | SQLite / `make lite` / tests |
|---|---|---|
| Backend | `PostgresBackend` | `InProcessBackend` (`BUS_BACKEND=auto` resolves by dialect) |
| Cross-process delivery | LISTEN/NOTIFY | none needed: single process |
| Durable ids / replay | `bus_events` + commit lock | in-memory ring (5000 durable events), process-local ids, `epoch = local-<boot>`; restart ⇒ `reset` ⇒ client re-hydrates |
| `publish_and_commit` | event rows + NOTIFY in caller tx | `session.commit()` then local dispatch (same observable ordering as today) |
| Retention | SQL loop | ring eviction |
| Coalescing | wire only | n/a (no wire) |
| Tables | used | created by the migration, unused (keeps alembic parity) |

No raw SQL of this track runs on SQLite. Every Postgres-only SQL string lives in `events/pg_backend.py` only, and the
module is imported lazily by `create_event_bus` so lite installs never need it at import time beyond asyncpg (already
a dependency).

---

## 7. Risks & open questions

### Risks
1. **LISTEN path to the primary.** If `DATABASE_URL` goes through PgBouncer (transaction mode) or a non-primary
   Service, LISTEN silently receives nothing. Mitigation: separate `BUS_LISTEN_DATABASE_URL`; listener asserts
   `NOT pg_is_in_recovery()` after connect and refuses (reconnects) otherwise; startup log states the target host.
2. **Commit-lock contention.** A caller doing slow work between `write_in_tx` and COMMIT would stall all durable
   publishers. Mitigation: only `publish_and_commit` (which commits itself) and the outbox writer take the lock;
   `write_in_tx` is backend-private. Metric `publish_latency` alerts on regressions.
3. **At-most-once module handlers.** `@on_event` runs once in the publishing process (LOCAL). A pod death between
   commit and dispatch loses that one dispatch. Mitigation: the coordinator's lazy ensure and `reconcile_runs`
   (jobs J6) recreate missing precompute runs; plain handlers today already re-run on reimport.
4. **Async replication.** Resolved: Patroni runs `synchronous_mode: true` (not strict, spec 07 §3.8.2). Only a
   failover while the sync standby is already down can lose commits; then clients get `reset`.
5. **NOTIFY global lock** under large imports. Mitigation: coalescing + rate limit (mandatory, not optional), and
   gauge/alert on queue usage.
6. **Contract breadth.** B1 touches every bus caller; CLAUDE.md requires caller lists and real-implementation
   tests per caller path — budget review time accordingly.
7. **`@/lib/ws` is a published SDK alias.** Only additive changes; module panels that call `subscribeJob` without
   options keep working.

### Open questions (resolved in 00-overview)
1. LISTEN target: the primary Service `mate-pg` (Patroni primary-only Service, spec 07 §4.1.1), no PgBouncer, `synchronous_mode: true`,
   `max_connections: 300`.
2. Jobs: `MATE_ROLE` = `api | worker | all` (`settings.role`). `job.*` terminal events stay `bus.publish` after
   the fenced commit (observers only, spec 02 §3.6); no `idempotency_key`; the coordinator lock is J6; job
   control uses jobs NOTIFY channels, not `_ctl.job.*`.
3. Leader/scheduler: retention needs no leader (idempotent with `SKIP LOCKED`); lock ids live in `db/ha_ids.py`.
4. Infra (spec 07): api preStop 10 s, grace 80 s, `API_GRACEFUL_SHUTDOWN_S=60`; VirtualService stream routes with
   `timeout: 0s` and no retries; HTTP/2 at the gateway. Work-consumer ordering is moot (§3.5).
5. Observability: `events/metrics.py` logs `event_bus.stats` until spec 07 K19 provides a scrape target.
6. MCP: stateless (spec 04 S10); no EventStore.
7. Product: retention 60 min stands.
