# 00 - Mate HA on Kubernetes: overview, sequence, ownership, contracts

This file is the integration layer over the seven track specs in this folder. Where a track spec and this
file disagree, this file wins, and the track spec is fixed in the same PR that finds the disagreement.

| Spec | Track | Step ids |
|---|---|---|
| `01-foundation.md` | pg CI lane, test harness, migration safety, `0019_ha_foundation`, identity, clock, id registry | F1-F6 |
| `02-jobs.md` | DB claim queue, leases, fencing, drain, cross-pod control | J1-J13 (J1, J2 are done by F1-F4) |
| `03-bus.md` | Postgres event bus, shared `PgListener`, SSE replay | B0-B11 (B2 folded into F3, B6 removed) |
| `04-state-storage.md` | DB resilience, coordination, ticks, leader, S3 coherence, MCP, migrate CLI, health | S2-S15 (S1 done by F1/F4, S13 removed) |
| `05-web.md` | Web sessions in PG, probes, skew protection | W0-W8 |
| `06-images-ci.md` | All images, zivgitlab CI, Harbor, promotion | I1-I16 |
| `07-k8s.md` | Manifests, Patroni, Keycloak, ingress, backups, drills, cutover | K0-K19 (K3 moved to I9/I12) |

## 1. Architecture on one page

```
                           institute proxy (TLS passthrough / SNI)
                                         |
                              Istio ingress gateway (07 K8)
             /auth/* -> keycloak   /api/*, /mcp -> api   / -> web   landing host -> landing
                                         |
   +------------------+   +------------------------+   +------------------------+   +-----------+
   | web  x2 (Next)   |   | api  x2  MATE_ROLE=api |   | worker x2              |   | keycloak  |
   | sessions in PG   |   | HTTP, SSE, MCP         |   | MATE_ROLE=worker       |   | x2 (ISPN  |
   | role mate_web    |   | no job claiming        |   | claims jobs (SKIP      |   | cluster)  |
   | /healthz /readyz |   | /health /health/live   |   | LOCKED), leases,       |   +-----+-----+
   +--------+---------+   | /health/ready          |   | heartbeat, drain       |         |
            |             +-----------+------------+   +-----------+------------+         |
            |                         |  one PgListener per process (LISTEN/NOTIFY)        |
            |                         |  app / coord / sync pools, application_name kind:id|
            v                         v                            v                       v
   +-----------------------------------------------------------------------------------------------+
   | Patroni PG16 (2 members, synchronous_mode, failsafe_mode, k8s ConfigMap DCS), Service mate-pg  |
   | DB mate: jobs + leases, bus_events, web_sessions, ticks, leaders, generations, rate limits     |
   | DB keycloak.  WAL-G -> S3 (<env>/walg/), nightly age-encrypted pg_dump -> S3 (<env>/pgdump/)  |
   +-----------------------------------------------------------------------------------------------+
            S3 payload bucket (STORAGE_MODE=s3): event logs, results, originals, wizard staging,
            generation manifests. Pods keep only an emptyDir cache, evicted under budget (04 S9).
            RWX mate-shared: cv4cdd-models (rw api+worker), neo4j-import. Neo4j x1 with a
            cluster-wide graph lease (06 I13).
```

What each mechanism protects:

| Concern | Mechanism | Spec |
|---|---|---|
| A job runs once, survives a pod loss | `FOR UPDATE SKIP LOCKED` claim, lease + heartbeat, fencing on `(worker_id, attempt)`, leaderless reaper, self-fence after heartbeat outage | 02 |
| Rolling deploys never drop work | worker drain (`JOB_DRAIN_SECONDS=120`, grace 150), api preStop 10 s + `API_GRACEFUL_SHUTDOWN_S=60` (grace 80), SSE `drain` frame | 02, 03, 04, 07 |
| Live updates across pods | `bus_events` outbox in the writer's transaction, ids under `LockNs.BUS_COMMIT`, NOTIFY wake-up, backfill after reconnect, SSE `Last-Event-ID` with epoch reset | 03 |
| One-off periodic work | `scheduler_ticks` claim with the DB clock (no leader needed); `coord_leaders` epochs only where a single long-running owner is required | 04 |
| Cache coherence | `storage_generations` manifests, CAS persist, atomic hydrate | 04 |
| Login survives pod loss and failover | `web_sessions` in PG with L1 cache and buffered writes; store errors never clear the cookie | 05 |
| DB failover (~30 s) | Patroni sync replication; `target_session_attrs=read-write`; transient errors map to 503 + `Retry-After`; `with_db_retry`; listener reconnect + backfill | 04, 03, 07 |
| Mixed versions during rollout | expand-only migrations, `mate-api-migrate` Job as Sync hook wave 0, readiness gate on schema, carried static chunks | 01, 04, 05, 06 |
| Immutable runtime | baked, non-root, read-only image; `MODULES_PREBUILT=true`; `MODULES_REQUIRED=*` | 06 |

## 2. Fixed decisions (not revisited)

Full HA with true zero downtime. api ≥ 2 replicas, worker Deployment ≥ 2, web 2, Keycloak 2. Postgres
only, no Redis, no PgBouncer. Patroni PG16, one cluster holding `mate` and `keycloak`, ~30 s failover.
`STORAGE_MODE=s3`. Baked non-root read-only images. zivgitlab CI pushes to Harbor. Kustomize base plus
staging/prod overlays, ArgoCD; prod deploys from branch `deploy/prod`. SQLite stays for tests and
`make lite`.

Decisions taken during integration (binding for all tracks):
- One migration, `0019_ha_foundation` (01 F3), creates every HA table, column and index. No track adds
  its own migration for these tables or its own ORM class for them.
- Durable bus work consumers (`bus_work_items`, `bus_consumers`, `idempotency_key`) are out of scope.
  Job settlement and analytics go through the jobs terminal-hook outbox (J5/J6); module `@on_event`
  handlers are `Scope.LOCAL` subscriptions, backed by `reconcile_runs` (§4.3).
- Jobs, bus and web sweeps are leaderless and idempotent; they do not use ticks. The tick list is closed
  (§4.10).
- The expand/contract check is 01's `apps/api/tests/test_migrations_expand_only.py` with 04's rule set
  and the inline `# contract:` marker. There is no `scripts/ci/check_migrations.py`.
- All Dockerfiles, including Patroni/ops and kc-tools, are spec 06. All manifests and the Patroni
  ConfigMap are spec 07.
- The migrate Job is an ArgoCD **Sync hook at wave 0**, never PreSync (PreSync runs before secrets and
  Patroni exist on a first sync).
- Worker rollouts: base 1/0 (02); the staging and prod overlays use maxSurge 0 / maxUnavailable 1
  because of quota. The other worker keeps claiming, and the drained jobs requeue.
- The cv4cdd model dir is mounted rw on api and worker, because model upload is a module route on api.

## 3. Rules every step follows

- `make check-changed` green; pyright ratchet never raised (AGENT.md).
- A change to a shared contract lists its callers in the commit message (CLAUDE.md
  "Changing a shared contract"). The contracts in §4 are shared contracts.
- New tests earn their place: each test names the behaviour it protects in the spec; no test only
  restates config; no mocks of the component under test (fakes only at the process boundary, such as
  the IdP, S3 via moto, the Keycloak HTTP API or an LLM provider).
- Raw SQL works on SQLite and Postgres, or is marked **PG-only** with its SQLite fallback named next
  to it.
- No flaky workarounds: no retries in tests, no fixed sleeps (condition polls with deadlines only), no
  `xfail` for timing. A flaky multi-process test blocks its step.
- A step does not edit a file owned by another step in the same wave (§6).
- Any CI change measures lane time and critical path before and after and reports them; `backtest.py`
  owner recall stays at 100 %.

## 4. Cross-track contracts

### 4.1 Schema (`0019_ha_foundation`, 01 §3.6 is authoritative)
- `jobs` gains `log_id`, `worker_id` String(64), `attempt`, `max_attempts`, `resumable`, `run_after`,
  `lease_expires_at`, `heartbeat_at`, `deadline_at`, `cancel_requested_at`, `cancel_mode`,
  `settle_claimed_at`, `settled_at`, `log_lines_dropped`; indexes `ix_jobs_claimable` (partial,
  `status='queued'`), `ix_jobs_worker`, `ix_jobs_log_active`, `ix_jobs_unsettled`; fillfactor 80;
  backfills for `log_id` and `settled_at`.
- `log_module_runs.row_version`; `watched_folders.scan_claimed_by`, `scan_claimed_until`.
- New tables: `job_workers`, `job_queue_pauses`, `job_offload_leases`, `job_log_lines`
  (PK `job_id, seq`), `pod_heartbeats`, `bus_events`, `bus_meta`, `web_sessions` (timestamptz, the
  only exception), `rate_limit_buckets`, `rate_limit_leases`, `storage_generations`, `scheduler_ticks`,
  `coord_leaders`.
- Seeds: the `bus_meta` row `(1, 0)`. Reserved `system_settings` keys: `jobs.claims_paused`,
  `worker_concurrency`, `platform.maintenance`. No `bus.epoch` key.
- Not created: `bus_work_items`, `bus_consumers`, `bus_consumer_offsets`, `mcp_sessions`,
  `jobs.idempotency_key`, any lease index on `jobs`.
- ORM classes for all of these land in F3 (`db/models.py`); `db/models.py` has no other editor in the
  HA program.

### 4.2 Identity, advisory locks, channels (`mate.api.instance`, `mate.api.db.ha_ids`)
- `instance_id()` (≤ 64 chars, from `MATE_INSTANCE_ID` or `POD_NAME`, unique per process) and
  `pod_name()` (from `POD_NAME`). There is no `coord.identity` and no `MATE_WORKER_NAME`.
- `application_name = f"{kind}:{instance_id()}"[:63]`, kind ∈ `app | coord | sync | listen | alembic`,
  plus `timezone=UTC` on every pool (owner: 04 `db/engine.py`; the listener: 03 `db/listen.py`).
- `LockNs` (int4 namespaces, keys hashed in SQL with `hashtext(:key)`, fixed-key namespaces use key 0):
  MIGRATIONS 0x4D01, LEADER 02, MODULE_RUN 03, STORAGE_DIR 04, HUB_USE 05, STAGING_ARCHIVE 06,
  SAMPLE_SEED 07, WATCH_SCAN 08, WEB_SESSION 09, LOG_DATA 0A, RATE_LIMIT 0B, OFFLOAD_USER 0C,
  RUN_RECONCILE 0D, BUS_COMMIT 0E, TEST_TEMPLATE 7F. Helper `lock_args()`.
- NOTIFY channels: `mate_bus`, `mate_jobs_ready`, `mate_job_control`, `mate_job_config`,
  `mate_offload_free`. A new namespace or channel is added to `ha_ids.py` in the PR that first uses it.

### 4.3 Bus
- `EventBus.publish`, `publish_and_commit`, `broadcast` (topic must start with `_ctl.`), `subscribe`
  with `Scope.LOCAL | Scope.CLUSTER`; tenant filter deny-by-default (03 §4.1).
- `PgListener` (03 B0, `db/listen.py`): one LISTEN connection per process, shared by bus and jobs:
  `start`, `stop`, `subscribe(channel) -> AsyncIterator[str]`, `on_reconnect(cb)`, `connected`;
  `get_pg_listener() -> PgListener | None` (None on SQLite).
- Reserved `_ctl.*` names (closed list): `_ctl.module.reload {module_id}`, `_ctl.config.changed {key}`
  (sent by 07 K14 for `platform.maintenance`), `_ctl.cache.invalidate {cache, key?}` (04 S14 analytics
  consent). Job cancel, pause and config use the jobs channels, never `_ctl.*`.
- SSE: `Last-Event-ID = "<epoch>:<id>"`, epoch = first 12 hex of
  md5(`pg_postmaster_start_time()` + ':' + current database oid). A restore or staging refresh changes the
  oid and resets clients. Frames `hello`, `reset`, `drain`.
- Durable work consumers are out of scope: settle and analytics are the jobs outbox (J5/J6); module
  `@on_event` is `Scope.LOCAL`; `reconcile_runs` repairs what a lost local event missed.

### 4.4 Health and shutdown (owner of `routes/health.py`: 04 S5)
- `GET /health`: static 200, no DB; startup probe.
- `GET /health/live`: liveness; on a worker 503 when the claim loop or heartbeat has not ticked for
  120 s; never a DB query.
- `GET /health/ready`: 503 until startup is done, from `mark_shutting_down()` on, while the schema is
  behind the image head, or while a registered check fails (worker draining or fenced). There is no
  `/ready`. Checks register through the registry in `routes/health.py` (J3, J9 add theirs).
- Web: `GET /healthz` (startup, liveness), `GET /readyz` (readiness); no auth, no DB.
- Shutdown: api preStop 10 s, `API_GRACEFUL_SHUTDOWN_S` (default 10, k8s 60, introduced by B5 in
  `cli.py`), `AI_STREAM_DRAIN_S=45`, grace 80. Worker: no preStop, `JOB_DRAIN_SECONDS=120`, grace 150.
  Web: no preStop, `WEB_SHUTDOWN_DELAY_S=10`, grace 30.

### 4.5 Clock and timestamps
- Every lease, claim, tick, generation and expiry comparison uses the DB clock:
  `db_utcnow(bind)` and `db_utcnow_plus(bind, seconds)` from `mate.api.db.dialect`. Never a pod clock.
- Columns are naive UTC `DateTime`, except `web_sessions` (timestamptz, written by Node).
- Rate-limit buckets use `timezone('UTC', clock_timestamp())` (sub-second).

### 4.6 Environment variables (names are final)

| Name | Where | Owner |
|---|---|---|
| `POD_NAME` (fieldRef), `MATE_INSTANCE_ID` (override, tests) | api, worker | 01 F2 |
| `MATE_BUILD_SHA` (baked) | all app images | 06 |
| `MATE_ROLE` ∈ `api` \| `worker` \| `all` (default `all`) | api, worker | 02 J3 |
| `DATABASE_URL`, `BUS_LISTEN_DATABASE_URL`, `BUS_BACKEND`, `BUS_LISTEN_PROBE_S`, `BUS_RETENTION_*` | api, worker | 03 |
| `API_GRACEFUL_SHUTDOWN_S`, `AI_STREAM_DRAIN_S` | api | 03 B5, B9 |
| `JOB_DRAIN_SECONDS`, `JOB_LEASE_TTL_SECONDS`, `JOB_HEARTBEAT_SECONDS`, `WORKER_CONCURRENCY` | worker | 02 |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `COORD_POOL_SIZE`, `COORD_MAX_OVERFLOW`, `SYNC_POOL_SIZE`, `SYNC_MAX_OVERFLOW` | api, worker | 04 S2/S3 |
| `MATE_MIGRATION_LOCK_TIMEOUT_MS`, `MATE_MIGRATION_CONNECT_TIMEOUT_S` (env.py), `MATE_MIGRATION_RETRIES` (CLI), `MATE_ALLOW_DESTRUCTIVE_DOWNGRADE` | migrate Job | 01 F2, 04 S4 |
| `DB_BACKUP_IN_APP=false`, `STORAGE_MODE=s3`, `CACHE_HARD_LIMIT_BYTES`, `CACHE_EVICT_DRY_RUN` | api, worker | 04 |
| `MODULES_PREBUILT=true`, `MODULES_REQUIRED=*`, `MATE_CV4CDD_MODEL_DIR=/app/shared/cv4cdd-models`, `MATE_NEO4J_IMPORT_DIR` | api, worker | 06 |
| `SESSION_STORE=pg`, `WEB_SESSION_DATABASE_URL`, `SESSION_ENCRYPTION_KEYS`, `WEB_SHUTDOWN_DELAY_S` | web | 05 |
| `MATE_TEST_DB`, `MATE_TEST_PG_URL` | tests only | 01 F1 |

Retired names (must not appear anywhere): `MATE_WORKER_NAME`, `MATE_VERSION`, `UVICORN_GRACEFUL_S`,
`MATE_GRACEFUL_SHUTDOWN_SECONDS`, `TEST_POSTGRES_URL`, `MATE_INGEST_STAGING_DIR`, `MODULE_DATA_DIR`,
`JOB_LOG_MAX_LINES`, `PREV_WEB_IMAGE`.

### 4.7 Connection budget
Per api/worker pod ≤ 23 (app 10 + coord 6 + sync 6 + listen 1, 04 §3.2.2). api×3 + worker×3 (with one
surge each) = 138; Keycloak 2×20 = 40; `mate_web` `CONNECTION LIMIT 30`; Patroni, superuser,
replication, jobs 15. Total 223 under Patroni **`max_connections: 300`**. A change that raises a pool
or replica count updates this sum in the same PR.

### 4.8 Migrations
- `alembic/env.py` takes `pg_advisory_lock(LockNs.MIGRATIONS, 0)` with `lock_timeout`, in one
  transaction (01 F2). `mate-api-migrate` (04 S4, `db/migrate.py`) is a thin wrapper with retries.
- The api never migrates on boot in containers. k8s: Job `migrate`, Sync hook wave 0, image `api`,
  `command: ["mate-api-migrate"]`. Compose: one-shot `migrate` service.
- Expand-only in the release that ships it; contract in a later release with a `# contract:` marker;
  `/health/ready` stays 503 while the schema is behind the image head and is OK when it is ahead.
- Never downgrade 0019 in prod.

### 4.9 Images and promotion
- Harbor project `mate`, images `api` (also worker and migrate), `web`, `landing`, `keycloak`,
  `kc-tools`, `patroni`, `ops`, `neo4j`.
- uids: api/worker/web/ops 10001:10001; keycloak and kc-tools 1000:1000; patroni 999; landing 101;
  neo4j 7474. All run with a read-only rootfs and drop ALL.
- Digests live in `deploy/components/images/kustomization.yaml` plus `RELEASE`; CI opens the bump PR
  to `main` (staging), and promotion is a PR `main → deploy/prod`. The web image carries the static
  chunks of the deployed staging and prod releases.

### 4.10 Roles and periodic work
- `MATE_ROLE=api`: HTTP, SSE, MCP, ticks; never claims jobs. `worker`: claims jobs, runs the job
  sweeps and ticks, no MCP. `all`: both (lite, compose, VM bridge).
- Tick list (closed): `retention.analytics`, `retention.jobs`, `retention.rate_limits`,
  `retention.pod_heartbeats`, `storage.gc`, `staging.sweep_remote`, `db_backup.in_app`,
  `sample_content.seed`.

## 5. Sequence (dependency-ordered waves of PR-sized steps)

A wave starts when every step it depends on has merged to `main`. Steps inside a wave run in parallel
and never edit the same file (§6). Drills and cutover run on the cluster, not in CI.

| Wave | Steps | Needs |
|---|---|---|
| 0 | F1 pg lane + backend switch; I1 prebuilt installer; I5 panel ETag; W4 web probes/shutdown; W5 Next headers; K0 CIT/sysadmin mail | none |
| 1 | F2 migration safety + `instance.py` + `ha_ids`; I2 prebuild CLI + required modules; W0 web test harness; I6 cv4cdd model dir; I8 externals checker | F1 / I1 |
| 2 | F3 `0019` + models + clock helpers; F4 multi-process harness; B0 `PgListener`; B1 bus refactor; W3 hostname-agnostic web; I11 landing image; S10 MCP stateless | F2 |
| 3 | S3 coordination primitives; B3 bus publisher; W1 web session stores; I3 api Dockerfile; B8 web live-update client | F3, B1, W0, I2 |
| 4 | S2 DB resilience; W2 Auth.js wiring; I4 read-only smoke; I7 web image | S3, W1, I3, W3 |
| 5 | S5 lifespan per role + health registry + shutdown; S4 migrate CLI; S6 storage generations; I10 `.gitlab-ci.yml` + Harbor push | S3, I3, K0 (Harbor) |
| 6 | B4 bus listener; S7 storage callers; B9 drain-aware AI stream; K1 `deploy/` skeleton + manifest CI; I12 patroni + ops images; I9 Keycloak + kc-tools images | B3, B0, S6, I10 |
| 7 | J3 DB claim queue + role split; B5 SSE replay + retention + drain; I14 promotion; I15 GitHub image lane; K2 identity and secrets | F3, F4, B0, S2, S5, B4, K1 |
| 8 | J4 leases/heartbeat/reaper; B7 transactional publishers; S11 MCP limits in PG; B10 bus observability; I13 neo4j image + graph lease; K4 Patroni cluster | J3, B5, I12, K2 |
| 9 | J5 terminal-hook outbox; W6 skew protection + web smoke; K5 WAL-G + PITR | J4, I7, K4 |
| 10 | J6 coordinator locks + CAS; J7 cross-pod cancel; S8 originals and staging in S3; K6 logical dumps | J5, S7 |
| 11 | J8 pause/drain/concurrency in DB; S9 cache reaper; J12 resumable import; K7 network policies | J4, S8 |
| 12 | J9 graceful drain; K8 Istio ingress; K16 VM bridge release; W7 web HA e2e spec + VM pg sessions | J8, S8, W2, I3, I7, I9 |
| 13 | J10 offload fairness; S14 admin observability; K9 Keycloak HA | J4, S5, I9, K4 |
| 14 | J11 admin live stats + cross-pod logs; S12 watched-folder claims; K11 Neo4j | J4, S3, I13 |
| 15 | K14 maintenance read-only mode; B11 two-process bus test + `docker-compose.test-ha.yml` | J8, B4, J5, J6 |
| 16 | K10 app workloads; K12 ArgoCD + promotion; F6 hand-off docs | waves 0-15 |
| 17 | Staging drills: K13 zero-downtime matrix, S15 failover drill, J13 job drills, B11 staging part, W7 drill, K5 PITR drill, I12 staging failover; K15 first staging refresh | K10, K12 |
| 18 | K17 prod namespace + rehearsals; K19 monitoring (when the CIT form is back); I16 docs; W8 web cleanup | 17, K16 running ≥ 3 days |
| 19 | K18 cutover + hypercare, after the go/no-go in §8 | 18 |

F5 (PG parity fixes, one PR per finding) floats from wave 1 on. An F5 PR may not edit a file that §6
assigns to another step in the same wave; it waits for the next free wave for that file.

Critical path: F1 → F2 → F3 → S3 → S2 → S5 → J3 → J4 → J5 → … → J11 → K14 → K10 → drills → cutover. The
jobs chain is serial by construction (every J step edits `jobs/runtime.py`), so the other tracks are
packed around it.

## 6. File ownership per wave

One owner per shared file per wave. A step that needs a shared file in a wave where it does not own it
moves to a later wave; it does not hand edits to the owner. Track-private new files are owned by their
step and are not listed.

| File | Owner by wave |
|---|---|
| `apps/api/src/mate/api/main.py` | 1 I2 · 2 B1 · 4 S2 · 5 S5 · 6 B4 · 7 J3 · 8 S11 · 9 J5 · 10 S8 · 11 S9 · 12 J9 · 13 S14 · 14 S12 · 15 K14 |
| `apps/api/src/mate/api/config.py` | 0 I1 · 1 I2 · 2 B1 · 3 B3 · 4 S2 · 5 S5 · 6 B9 · 7 J3 · 11 S9 |
| `apps/api/src/mate/api/routes/health.py` | 5 S5 (creates the registry) · 7 J3 · 12 J9 |
| `apps/api/src/mate/api/cli.py` | 2 F4 (`--uds`) · 7 B5 (`API_GRACEFUL_SHUTDOWN_S`) |
| `apps/api/src/mate/api/shutdown.py` | 5 S5 · 7 B5 · 12 J9 |
| `apps/api/src/mate/api/jobs/runtime.py` | 7 J3 · 8 J4 · 9 J5 · 10 J7 · 11 J8 · 12 J9 · 13 J10 · 14 J11 · 15 K14 |
| `apps/api/src/mate/api/jobs/queue.py` | 7 J3 · 8 J4 · 13 J10 |
| `apps/api/src/mate/api/db/models.py` | 2 F3 only |
| `apps/api/src/mate/api/db/engine.py` | 3 S3 · 4 S2 |
| `apps/api/src/mate/api/db/dialect.py` | 0 F1 (`sync_url`, `is_postgres`) · 2 F3 (clock helpers) |
| `apps/api/src/mate/api/db/ha_ids.py`, `instance.py` | 1 F2 · 2 F3 (full registry); later: append-only by the step that adds a namespace, one per wave |
| `apps/api/src/mate/api/db/listen.py` | 2 B0 |
| `events/pg_backend.py` | 3 B3 · 6 B4 · 7 B5 · 8 B10 |
| `routes/events_sse.py` | 2 B1 · 7 B5 · 8 B10 |
| `routes/jobs.py` | 2 B1 · 7 B5 · 10 J7 · 11 J8 |
| `mcp/toolsets/jobs.py` | 2 B1 · 10 J7 · 11 J8 |
| `routes/admin_jobs.py` | 10 J7 · 11 J8 · 14 J11 |
| `modules/processing.py` | 8 B7 · 9 J5 · 10 J6 |
| `modules/loader.py` | 1 I2 · 2 B1 |
| `ingest/dispatch.py` | 6 S7 · 7 J3 · 8 B7 · 10 S8 · 11 J12 |
| `ingest/watch.py` | 10 S8 · 11 J12 · 14 S12 |
| `routes/event_logs.py` | 10 S8 · 11 J12 |
| `storage/sync.py` | 5 S6 · 10 S8 · 11 S9 |
| `services/log_aggregates.py` | 6 S7 · 8 B7 · 10 J7 |
| `services/user_deletion.py` | 6 S7 · 7 B5 · 10 J7 |
| `services/usage_recorder.py` | 4 S2 · 9 J5 |
| `hub/service.py` | 6 S7 · 10 J7 |
| `system/pods.py` | 5 S5 · 13 S14 |
| `system/metrics.py` | 13 S14 · 14 J11 |
| `routes/system.py` | 11 J8 · 13 S14 |
| `routes/admin_insights.py` | 2 F3 · 14 J11 |
| `routes/modules.py` | 0 I5 · 8 B7 |
| `apps/api/pyproject.toml`, `uv.lock` | 0 F1 (markers) · 2 F4 (moto) · 5 S4 (`mate-api-migrate` script) |
| `apps/api/Dockerfile`, `.dockerignore` | 3 I3 · 18 W8 |
| `apps/web/Dockerfile` | 4 I7 · 18 W8 |
| `apps/web/package.json` | 1 W0 · 2 W3 · 3 W1 |
| `apps/web/lib/api.ts` | 2 W3 · 4 W2 |
| `apps/web/lib/api-types.ts` (codegen) | 3 B8 · 11 J8 · 13 S14 · 14 J11 |
| `apps/web/components/mate-ai/mate-ai-sidebar.tsx` | 3 B8 · 6 B9 |
| web admin pages (`apps/web/app/(platform)/admin/**`) | 11 J8 · 13 S14 · 14 J11 |
| `scripts/ci/plan.py`, `test_plan.py`, `run_lanes.py`, `backtest.py` | 0 F1 · 1 I8 · 2 I11 · 3 W1 · 5 I10 · 6 K1 · 7 I15 |
| `.github/workflows/ci.yml` | 0 F1 · 1 I8 · 7 I15 · 8 I13 |
| `.gitlab-ci.yml` | 5 I10 (creates) · 6 I12 · 7 I14 · 8 I13 |
| `Makefile` | 0 F1 · 1 W0 · 3 I3 · 6 K1 |
| `docker-compose.yml`, `docker-compose.prod.yml`, `compose.dev.yml` | 2 W3 · 3 I3 · 4 I7 · 5 S4 · 6 I9 · 12 W7 |
| `AGENT.md` | 0 F1 · 2 W3 · 5 S4 · 18 I16 |
| `docs/DEPLOY.md` | 1 I6 · 2 W3 · 5 S4 · 16 F6 · 18 I16 |
| `docs/ci/README.md` | 0 F1 · 5 I10 · 7 I15 |
| `infra/keycloak/**` | 6 I9 · 13 K9 |
| `infra/patroni/**`, `infra/ops/{pgdump-to-s3,pg-backup-verify,pg-restore-drill}.sh` | 6 I12 (06) |
| `infra/ops/{staging-refresh.sh,refresh-scrub.sql,cutover/*}` | 17 K15 · 18 K17 (07) |
| `infra/vm/docker-compose.bridge.yml` | 12 K16 |
| `deploy/base/kustomization.yaml`, `deploy/overlays/*/kustomization.yaml` | 6 K1 (lists every base subdir with an empty `kustomization.yaml`), then the single K step of each later wave: 7 K2 · 8 K4 · 9 K5 · 10 K6 · 11 K7 · 12 K8 · 13 K9 · 14 K11 · 16 K10/K12 (K10 owns base and overlays; K12 touches only `deploy/argocd/`) |
| `deploy/components/images/**` | 6 K1 (creates) · then CI promotion PRs only (I14) |

## 7. Test and verification plan

### 7.1 Lanes and local behaviour
- Local development has no Postgres and no Docker. `make test` and `make check-changed` deselect every
  `pg` item and print `N Postgres tests deselected; run make ci-pg` (01 §3.2). Deselection is not a
  pass; the PR description states that the `pg` lane ran in CI.
- `pg_parity` files run on SQLite in the `api` lane and again on Postgres in the `pg` lane.
- CI lane `pg` (`make ci-pg`, Postgres 16 started by `scripts/ci/pg_up.sh`) is mandatory whenever the
  planner selects it (any `apps/api/**`, `uv.lock`, `infra/**`, `scripts/**`, compose, plus
  `apps/web/lib/session/**` and `apps/web/auth.ts` from W1). `pg_up.sh` exits 2 when it has neither
  Docker nor `MATE_TEST_PG_URL`; it never skips. Web `*.pg.test.ts` fail when `CI=true` and
  `MATE_TEST_PG_URL` is unset, and skip with a printed reason locally.
- Multi-process tests use the `cluster` harness (01 §3.3, F4): real `mate-api` processes on Unix
  sockets, real JWT auth against a test IdP, moto S3, `FlakyProxy` for failover, `SIGKILL`/`SIGTERM`.
  The harness smoke file must pass 20 consecutive local-CI runs before F4 merges.
- Image smoke (`scripts/ci/image_smoke.py --kind api|web|landing|keycloak|kc-tools|patroni|ops`) runs
  each image read-only as its uid. Manifest checks (`deploy-validate`: kustomize, kubeconform, conftest,
  `deploy/tests/test_manifests.py`) run in the static lane from K1.

### 7.2 Which steps need real Postgres

| Needs the `pg` lane (CI) | SQLite / no DB is enough |
|---|---|
| F1, F2, F3, F4, F5; B0, B3, B4, B5, B7, B10, B11; J3, J4, J5, J6, J7, J8, J9, J10, J11; S2, S3, S4, S5, S6, S7, S8, S11, S12; W1, W2; K14 (one test) | B1, B8, B9; J12 (moto); S9, S10, S14; W0, W3-W6; all I steps (image smoke instead); K1, K2, K4-K11 (manifest tests); K15 dry-run test |

Every pg-lane step also keeps its SQLite behaviour green (lite and the default suite).

### 7.3 Two-process and cluster evidence before staging
- F4 harness smoke; J3 `test_two_runtimes_never_claim_the_same_job`; J7 cross-runtime cancel; B4 cross
  instance delivery and backfill after `pg_terminate_backend`; S3 tick claimed once; S6/S7 cross-pod
  edits; S11 shared rate limits; S12 watch claims; W2 two-replica refresh; B11 two `uvicorn` processes.
- Local manual check per step as stated in each spec (two processes on one Postgres where available,
  else in CI only; say which in the PR).

### 7.4 Staging drills (wave 17; results recorded in `docs/k8s/ZERO_DOWNTIME.md` and `docs/k8s/ha/DRILL.md`)

| Drill | Owner | Pass |
|---|---|---|
| K13 zero-downtime matrix (§3.14 of 07): rolling api, worker, web, Keycloak; expand migration; node drain | 07 | 0 HTTP 5xx outside failover windows; probe report attached |
| S15 `patronictl switchover`, primary pod delete, api/worker pod delete mid-import, emptyDir pressure | 04 | 0 HTTP 500; 503 only within ≤ 40 s windows; 0 lost/duplicated imports or edits; 0 duplicate ticks |
| J13 worker kill mid-cv4cdd, worker rollout with jobs, failover with 20 jobs, global drain + resume | 02 | no `running` job with an expired lease after 2×TTL; no duplicate settle; no `failed` from failover alone |
| B11 rolling api/worker under import load, switchover, listener kills | 03 | SSE loses no durable event; exactly-once analytics |
| W7 `ha-session.spec.ts` during web/Keycloak restarts and PG failover | 05 | cookie never cleared; no `/login` navigation |
| K5 PITR to T-15 min; K6 dump restore; I12 failover under load | 07, 06 | row counts match; RTO recorded; recovery < 60 s |
| K15 two consecutive staging refreshes | 07 | login works; prod URIs absent; bus epoch reset seen by clients |

## 8. Go/no-go checklist for cutover (K18)

All must be true; any "no" postpones the cutover.

1. Every step in waves 0-16 merged; `main` green including the `pg`, `image` and static lanes; pyright
   ratchet not raised.
2. Staging runs the exact digests in `deploy/components/images` that the prod promotion PR carries.
3. All wave-17 drills passed on the release candidate, with reports linked; no open failure returned to
   an owning track.
4. Patroni: 2/2 members streaming, sync standby set, `pg_stat_archiver.failed_count = 0` for 24 h, a base
   backup < 26 h old, last logical dump restored successfully, PITR RTO recorded.
5. Connection budget (§4.7) checked against `pg_stat_activity` under drill load: peak < 80 % of 300.
6. Keycloak: 2-node cluster view, login and token refresh survive deleting either pod, realm on the target
   version already running on the VM.
7. VM bridge release (K16) has served from S3 with `MATE_ROLE=all` and PG sessions for ≥ 3 days; object
   counts and bytes verified.
8. Two K17 rehearsals and one rollback rehearsal done; freeze estimate ≤ 5 min; row counts equal.
9. Maintenance read-only mode (K14) verified on staging during K13; CLI tested by the person running the
   cutover.
10. Network policy probe green in prod ns; golden routes pass through the institute proxy with
    `--resolve`.
11. Monitoring/alerts for CronJob success, archiver failures, no leader, replication lag, OOMKilled in
    place, or a named person watches them manually during hypercare.
12. Rollback plan: VM kept read-only and restartable for the hypercare month; DNS/proxy switch back tested
    in the rollback rehearsal.
