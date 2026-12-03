"""Runtime configuration. Reads from env / .env via pydantic-settings."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _csv_set(raw: str) -> frozenset[str]:
    """Parse a comma-separated env value into a set of non-empty, trimmed items."""
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    data_dir: Path = Field(default=Path("data"), description="Bind-mounted persistent data root.")
    modules_dir: Path = Field(
        default=Path("modules"),
        description="Filesystem-discovered module folder (§5.3).",
    )
    # The api image bakes every bundled module's venv at build time and sets
    # this; must stay false wherever `./modules` is bind-mounted (dev, lite).
    modules_prebuilt: bool = Field(
        default=False,
        description="MODULES_PREBUILT - verify baked venvs under modules_dir; never install.",
    )
    # Startup gate (`modules/loader.py:check_required`): a required module that
    # fails to load aborts the lifespan, so a broken image never becomes Ready.
    # Empty (the default, lite/dev) keeps today's skip-and-boot behaviour.
    modules_required: str = Field(
        default="",
        description="MODULES_REQUIRED - csv of module ids or '*'; startup fails if any is not loaded.",
    )
    database_url: str = Field(
        default="sqlite+aiosqlite:///data/metadata.db",
        description=(
            "Async SQLAlchemy URL. Production is PostgreSQL "
            "(postgresql+asyncpg://user:pass@host/db); the SQLite default exists "
            "so `make dev` and the test suite run without a database server."
        ),
    )
    # Per-process connection pool (PostgreSQL only; ignored on SQLite). Each api
    # and worker replica opens its own pool, so keep the product of replicas x
    # (pool_size + max_overflow) under the server's max_connections.
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    # DB resilience for a Patroni failover (04-state-storage §3.3, PostgreSQL only):
    # fail fast instead of hanging, and answer 503 + Retry-After instead of 500.
    db_connect_timeout_s: float = Field(
        default=5.0, gt=0, le=120, description="DB_CONNECT_TIMEOUT_S - connect timeout."
    )
    db_command_timeout_s: float = Field(
        default=120.0, gt=0, le=3600, description="DB_COMMAND_TIMEOUT_S - asyncpg per statement."
    )
    db_pool_timeout_s: float = Field(
        default=10.0, gt=0, le=300, description="DB_POOL_TIMEOUT_S - app pool checkout wait."
    )
    db_target_session_attrs: Literal[
        "any", "read-write", "read-only", "primary", "standby", "prefer-standby"
    ] = Field(
        default="read-write",
        description="DB_TARGET_SESSION_ATTRS - 'read-write' refuses a demoted node.",
    )
    db_idle_in_tx_timeout_ms: int = Field(
        default=60_000,
        ge=0,
        le=3_600_000,
        description="DB_IDLE_IN_TX_TIMEOUT_MS - idle_in_transaction_session_timeout (0 = off).",
    )
    db_retry_after_s: int = Field(
        default=5, ge=1, le=300, description="DB_RETRY_AFTER_S - Retry-After on a DB 503."
    )
    db_retry_deadline_s: float = Field(
        default=45.0, gt=0, le=600, description="DB_RETRY_DEADLINE_S - with_db_retry deadline."
    )
    # Coordination pools and timings (04 §3.2, §4.5). Per pod at most
    # app (pool+overflow) + coord + sync + 1 LISTEN connections.
    coord_pool_size: int = Field(default=2, ge=1, le=50, description="COORD_POOL_SIZE")
    coord_max_overflow: int = Field(default=4, ge=0, le=50, description="COORD_MAX_OVERFLOW")
    sync_pool_size: int = Field(default=2, ge=1, le=50, description="SYNC_POOL_SIZE")
    sync_max_overflow: int = Field(default=4, ge=0, le=50, description="SYNC_MAX_OVERFLOW")
    coord_lock_ping_s: float = Field(
        default=5.0, gt=0, le=300, description="COORD_LOCK_PING_S - advisory lock watchdog."
    )
    tick_poll_s: float = Field(
        default=15.0, gt=0, le=3600, description="TICK_POLL_S - tick scheduler poll interval."
    )
    leader_heartbeat_s: float = Field(
        default=5.0, gt=0, le=300, description="LEADER_HEARTBEAT_S - leader liveness check."
    )
    leader_retry_s: float = Field(
        default=5.0, gt=0, le=300, description="LEADER_RETRY_S - follower retry interval."
    )
    # The process-wide LISTEN connection (03-bus §3.4, db/listen.py). Must reach
    # the primary directly (session-level; never through transaction pooling).
    bus_listen_database_url: str | None = Field(
        default=None,
        description="BUS_LISTEN_DATABASE_URL - LISTEN DSN; default: DATABASE_URL.",
    )
    bus_listen_probe_s: float = Field(
        default=5.0, gt=0, le=60, description="BUS_LISTEN_PROBE_S - SELECT 1 probe interval."
    )
    # Bus backend (03-bus §4.4). `postgres` is opt-in until the listener (B4)
    # lands; `auto` resolves to the in-process backend until then.
    bus_backend: Literal["auto", "inprocess", "postgres"] = Field(
        default="auto", description="BUS_BACKEND - auto | inprocess | postgres."
    )
    bus_max_payload_bytes: int = Field(
        default=262_144, ge=1024, description="BUS_MAX_PAYLOAD_BYTES - durable payload cap."
    )
    bus_notify_inline_max_bytes: int = Field(
        default=7_500,
        ge=512,
        le=7_900,
        description="BUS_NOTIFY_INLINE_MAX_BYTES - larger NOTIFY bodies use a row reference.",
    )
    bus_outbox_max: int = Field(default=10_000, ge=100, description="BUS_OUTBOX_MAX")
    bus_outbox_batch: int = Field(default=100, ge=1, le=1000, description="BUS_OUTBOX_BATCH")
    bus_outbox_flush_ms: int = Field(default=20, ge=1, le=1000, description="BUS_OUTBOX_FLUSH_MS")
    bus_progress_min_interval_ms: int = Field(
        default=250, ge=0, le=10_000, description="BUS_PROGRESS_MIN_INTERVAL_MS"
    )
    bus_replay_max_rows: int = Field(
        default=2000,
        ge=1,
        le=100_000,
        description="BUS_REPLAY_MAX_ROWS - SSE replay above this many rows resets instead.",
    )
    bus_retention_minutes: int = Field(
        default=60, ge=5, le=1440, description="BUS_RETENTION_MINUTES - durable event retention."
    )
    # Drain-aware streaming (03-bus §3.9). Each SSE stream closes with
    # `event: drain` at a random moment within this spread after shutdown began,
    # so reconnects to the remaining pods are staggered. Keep it well below
    # the uvicorn graceful timeout (API_GRACEFUL_SHUTDOWN_S via `mate-api`; the
    # dev `uvicorn --reload` runs use 3 s and set this to 0).
    sse_drain_spread_s: float = Field(
        default=5.0, ge=0, le=120, description="SSE_DRAIN_SPREAD_S - stagger of drain frames."
    )
    api_graceful_shutdown_s: int = Field(
        default=10,
        ge=1,
        le=600,
        description="API_GRACEFUL_SHUTDOWN_S - uvicorn timeout_graceful_shutdown (k8s: 60).",
    )
    # Process role (04 §3.8.1; the jobs track's J3 gives `api`/`worker` their job
    # semantics). `all` runs everything in one process (VM, lite, compose, tests).
    # `api`/`worker` need Postgres + S3 storage and no module upload (refused at start).
    role: Literal["all", "api", "worker"] = Field(
        default="all",
        validation_alias="MATE_ROLE",
        description="MATE_ROLE - all | api | worker.",
    )
    # The in-app metadata DB backup (hourly tick + shutdown dump, storage/db_backup.py).
    # k8s sets false: Patroni/pgBackRest own backups there (04 §3.8.1).
    db_backup_in_app: bool = Field(
        default=True,
        description="DB_BACKUP_IN_APP - in-app metadata backup tick + shutdown dump (S3 mode).",
    )
    # Readiness schema gate (04 §3.8.3): how long startup waits for the database to
    # reach this image's alembic head (the migrate Job) before giving up.
    schema_wait_s: float = Field(
        default=600.0, gt=0, le=86_400, description="SCHEMA_WAIT_S - schema gate wait."
    )
    mate_build_sha: str = Field(
        default="dev", description="MATE_BUILD_SHA - build id, in pod_heartbeats.version."
    )

    log_level: Literal["debug", "info", "warning", "error"] = "info"

    env: Literal["dev", "prod"] = Field(
        default="prod",
        description="Set to 'dev' to enable watchdog hot-reload of modules/ (§5.3 #7).",
    )

    # --- Lite dev mode (docs/DEV_LITE.md) ------------------------------------
    modules_only: str = Field(
        default="",
        description="MODULES_ONLY - csv of module ids to load (plus their hard deps); empty = all.",
    )
    dev_force_thread: bool = Field(
        default=False,
        description="DEV_FORCE_THREAD - run `execution: worker` jobs in-process so breakpoints bind.",
    )
    debugpy_port: int = Field(
        default=0, ge=0, le=65535, description="DEBUGPY_PORT - >0: API listens for debugpy here."
    )
    debugpy_workers: bool = Field(
        default=False,
        description="DEBUGPY_WORKERS - worker subprocesses listen for debugpy on a free port.",
    )

    # Behaviour-tracking policy & onboarding default. Read by the frontend via
    # GET /api/v1/usage/config (surfaced as `onboarding_mode`):
    #   force - tracking is ON for every user; the onboarding privacy step and
    #           the Settings → Privacy tab are hidden, and users cannot opt out.
    #   on    - tracking is enabled by default during onboarding (opt-out flow).
    #   off   - tracking is disabled by default during onboarding (opt-in flow).
    user_tracking_onboarding: Literal["force", "on", "off"] = Field(
        default="force",
        description="USER_TRACKING_ONBOARDING - tracking default/policy (force|on|off).",
    )
    # Per-user exemption from usage tracking, overriding the policy above (even
    # `force`): no client, request, job or MCP event is ever recorded for an
    # exempt account, and GET /usage/config reports `enabled: false` so the
    # browser does not capture either. An account is exempt when it holds one of
    # these Keycloak realm roles, or its username / Keycloak id is listed below.
    # Used for the anonymous conference-reviewer accounts
    # (infra/keycloak/create-reviewer-accounts.sh assigns the `reviewer` role).
    # Comma-separated; empty disables that rule.
    user_tracking_exempt_roles: str = Field(
        default="reviewer",
        description="USER_TRACKING_EXEMPT_ROLES - realm roles never tracked (comma-separated).",
    )
    user_tracking_exempt_users: str = Field(
        default="",
        description="USER_TRACKING_EXEMPT_USERS - usernames or Keycloak ids never tracked "
        "(comma-separated).",
    )

    # Sample content seeded into listed accounts at API start (see
    # services/sample_content.py): a JSON manifest naming the accounts, the
    # sample logs (paths relative to the manifest) and a starter dashboard.
    # Each account is seeded once (marker in user_settings); re-runs skip it.
    # infra/keycloak/create-reviewer-accounts.sh writes one for the reviewers.
    # Empty disables seeding.
    sample_content_manifest: str = Field(
        default="",
        description="SAMPLE_CONTENT_MANIFEST - path to a sample-content manifest seeded at start.",
    )

    # In-platform module upload (POST /modules/install). Off by default: an
    # uploaded module runs inside the API process (or a subprocess that inherits
    # its full environment) and can read every account's data and the server's
    # secrets - there is no sandbox yet. Modules ship to a hosted instance through
    # a reviewed pull request into modules/; authors run unpublished modules
    # locally in lite mode (docs/DEV_LITE.md), which turns this on for itself.
    # See docs/strategy/hub-roadmap.md for the sandbox plan that would let
    # community modules run on a hosted instance again.
    module_upload_enabled: bool = Field(
        default=False,
        description="MODULE_UPLOAD_ENABLED - allow uploading module archives in the UI/API.",
    )

    # Dataset hub (published event logs, copy-on-use; mate.api.hub). Off hides
    # the /hub routes and the web nav; the takedown / external-AI gates on logs
    # already derived from a dataset stay active either way.
    hub_datasets_enabled: bool = Field(
        default=True,
        description="HUB_DATASETS_ENABLED - show the dataset hub (/datasets).",
    )

    # Realm roles kept inside their own account (default `reviewer`, the role
    # infra/keycloak/create-reviewer-accounts.sh grants). Holders cannot use the
    # features that reach beyond it: uploading a module (its code runs inside
    # the API process and can read every account's data), a watched folder on a
    # custom host / bucket path (it can point at any directory, other accounts'
    # data included), and minting API tokens (checked against MATE only, so they
    # would outlive a disabled Keycloak account). Comma-separated; empty = none.
    sandboxed_roles: str = Field(
        default="reviewer",
        description="SANDBOXED_ROLES - realm roles confined to their own account "
        "(comma-separated).",
    )

    # Job queue. ``worker_concurrency`` is the boot default for the asyncio
    # worker pool; an admin can change it live at Settings → General → Jobs
    # (persisted in ``system_settings`` and re-applied over this default at boot).
    worker_concurrency: int = Field(default=2, ge=1, le=8)
    progress_persist_every: int = Field(
        default=1000,
        description="Persist job progress to SQLite every N processed events.",
    )
    # Soft-cancel grace for subprocess-isolated module jobs (§7.9). On cancel the
    # worker is asked to wind down cooperatively (RPC-error on its next ctx call);
    # if it hasn't stopped after this many seconds the host hard-kills+respawns it
    # (the existing SIGKILL fallback). Keep small so a stuck native job dies
    # promptly, but non-zero so a cooperative worker gets a chance to unwind.
    subprocess_cancel_grace_seconds: float = Field(default=3.0, ge=0, le=60)

    # Java launcher used by the JVM module runtime (modules/PROTOCOL.md). Bare
    # name resolves on PATH; the Docker image bakes a Temurin JRE onto PATH, dev
    # hosts need their own JRE only when actually running Java modules.
    java_bin: str = Field(default="java")

    # Crash-respawn policy for worker-bridged modules (modules/PROTOCOL.md §8).
    # A worker that exits unexpectedly is respawned with exponential backoff
    # (0.5s · 2^attempt, capped); after this many consecutive failed starts the
    # bridge enters a terminal failed state (calls error immediately) until the
    # module is fixed/reloaded. The counter resets once a worker stays up 60s,
    # so a rare OOM kill self-heals while a boot-crash loop can't burn CPU.
    subprocess_respawn_max_attempts: int = Field(default=5, ge=1, le=50)
    subprocess_respawn_backoff_cap_seconds: float = Field(default=30.0, ge=0.5, le=300)

    # Wall-clock backstop for a single job execution. A handler still running
    # after this many seconds is force-stopped (cooperative token + the subprocess
    # two-phase kill) and recorded as a timeout failure, so a wedged job can never
    # hold its worker slot forever - the slot leak behind the cross-user starvation
    # we saw (one user's stuck precompute jobs draining the shared pool). A safety
    # net, not a tuning knob: keep it well above a legitimate large-log import.
    # `0` disables it. Tune down only if every job on the deployment is known-fast.
    job_execution_timeout_seconds: int = Field(default=1800, ge=0, le=86400)

    # DB claim queue (02-jobs §3.3-3.11, §4.1). Jobs are rows claimed with
    # `FOR UPDATE SKIP LOCKED` (SQLite: one writer) by every `worker`/`all` process;
    # `worker_concurrency` is the claim-slot count of *this* process. Every lease
    # and deadline is on the database clock.
    job_lease_ttl_seconds: int = Field(
        default=90, ge=30, le=600, description="JOB_LEASE_TTL_SECONDS - running-job lease."
    )
    job_heartbeat_seconds: int = Field(
        default=10, ge=2, le=60, description="JOB_HEARTBEAT_SECONDS - lease renewal interval."
    )
    job_claim_poll_seconds: float = Field(
        default=2.0,
        ge=0.2,
        le=30,
        description="JOB_CLAIM_POLL_SECONDS - idle claim poll (NOTIFY/local wake-ups are faster).",
    )
    job_reaper_seconds: int = Field(
        default=15, ge=5, le=300, description="JOB_REAPER_SECONDS - lease-expiry sweep interval."
    )
    job_drain_seconds: int = Field(
        default=0,
        ge=0,
        le=3600,
        description="JOB_DRAIN_SECONDS - SIGTERM drain of running jobs (k8s worker: 120).",
    )
    job_retry_backoff_seconds: float = Field(
        default=15.0,
        ge=0,
        le=300,
        description="JOB_RETRY_BACKOFF_SECONDS - first requeue backoff, doubles per attempt.",
    )
    job_max_running_per_user: int = Field(
        default=0,
        ge=0,
        le=64,
        description="JOB_MAX_RUNNING_PER_USER - running jobs per user cluster-wide (0 = off).",
    )
    job_precompute_max_attempts: int = Field(
        default=3, ge=1, le=10, description="JOB_PRECOMPUTE_MAX_ATTEMPTS - precompute re-runs."
    )
    job_import_max_attempts: int = Field(
        default=2, ge=1, le=10, description="JOB_IMPORT_MAX_ATTEMPTS - import re-runs."
    )
    job_stop_timeout_seconds: float = Field(
        default=30.0,
        ge=0,
        le=600,
        description="JOB_STOP_TIMEOUT_SECONDS - delete flows wait this long for jobs to stop.",
    )
    job_terminal_write_deadline_seconds: float = Field(
        default=120.0,
        ge=1,
        le=600,
        description="JOB_TERMINAL_WRITE_DEADLINE_SECONDS - retry window of a terminal write.",
    )
    job_log_flush_seconds: float = Field(
        default=1.0, ge=0.1, le=60, description="JOB_LOG_FLUSH_SECONDS - job log line flush."
    )
    coord_lock_max_connections: int = Field(
        default=4,
        ge=1,
        le=32,
        description="COORD_LOCK_MAX_CONNECTIONS - coordinator advisory-lock connections.",
    )

    # CPU offload (§8.3). `ctx.run_in_process` ships the heaviest module compute
    # (pm4py/networkx mining) to a `ProcessPoolExecutor` so it runs on multiple
    # cores instead of contending on the GIL. Sized independently of
    # `worker_concurrency` (which only gates asyncio job slots) - default to the
    # box's cores, capped so a many-core host doesn't fork an absurd pool.
    module_process_pool_size: int = Field(
        default_factory=lambda: min((os.cpu_count() or 2), 8),
        ge=1,
        le=64,
        description="MODULE_PROCESS_POOL_SIZE - worker processes for ctx.run_in_process.",
    )

    # Per-user fairness cap on concurrent CPU offloads (§8.3). The offload pool is
    # shared across tenants; without a per-user bound one user's burst of heavy
    # mining can hold every `module_process_pool_size` slot and starve others
    # (the cross-user starvation the job timeout was meant to bound but couldn't,
    # because an offloaded process ignored cooperative cancel). `0` resolves to
    # `module_process_pool_size` (no bite on a single-tenant box); set a smaller
    # value on a multi-tenant deployment so no one user holds more than this many
    # offload processes at once.
    max_offloads_per_user: int = Field(
        default=0,
        ge=0,
        le=64,
        description="MAX_OFFLOADS_PER_USER - per-user concurrent ctx.run_in_process cap (0=pool size).",
    )

    # DuckDB tuning (§9). `duckdb_threads=0` leaves DuckDB's default (all cores -
    # right for single-query ingest); set a positive cap to stop a many-card
    # dashboard's concurrent widget queries from oversubscribing the box.
    # `duckdb_memory_limit` is a DuckDB size string (e.g. "4GB"); empty leaves
    # DuckDB's own default. Object-cache + unordered scans are always applied.
    duckdb_threads: int = Field(default=0, ge=0, le=256)
    duckdb_memory_limit: str = Field(default="", description="DUCKDB_MEMORY_LIMIT e.g. '4GB'.")

    # Shared, mtime-guarded Parquet read cache (§5.5). Many dashboard widgets on
    # one log each call `event_log.pandas()`, re-reading the same Parquet; this
    # caps how many materialised frames we keep so N widgets collapse to one read
    # within the freshness window. 0 disables; bounded by a per-frame size guard.
    event_log_cache_entries: int = Field(default=3, ge=0, le=64)

    # --- Compressed / archived uploads (zip-bomb guards) --------------------
    # Every decompression of an upload is bounded by the bytes it actually
    # produces (never by what an archive claims about itself), by how far it may
    # expand relative to its packed size, and by how many archive entries we are
    # willing to look at. The members of one archive share a single budget, so
    # unpacking them one at a time can't add up past it.
    ingest_max_decompressed_bytes: int = Field(
        default=10 * 1024**3,
        ge=1024**2,
        description="INGEST_MAX_DECOMPRESSED_BYTES - cap on what one upload may unpack to.",
    )
    ingest_max_compression_ratio: int = Field(
        default=1000,
        ge=0,
        description="INGEST_MAX_COMPRESSION_RATIO - unpacked/packed size cap (0 disables).",
    )
    ingest_max_archive_entries: int = Field(
        default=10_000,
        ge=1,
        le=1_000_000,
        description="INGEST_MAX_ARCHIVE_ENTRIES - entries an uploaded archive may hold.",
    )

    # --- Storage backend (see docs/S3_OFFLOAD.md) --------------------------
    # Where event logs + module outputs are durably stored. ``local`` (default)
    # keeps everything under ``data_dir``; ``s3`` makes an S3-compatible bucket
    # (AWS S3, Ceph RGW, MinIO, …) the authoritative store and local disk a
    # bounded working cache - the point is that the VM volume no longer has to
    # hold every byte ever imported. Configured HERE ONLY (.env / compose env);
    # there is no admin UI and no DB row - changing the backend is an operator
    # action: edit the env, restart, run the migration CLI
    # (``python -m mate.api.storage.migration``) to move existing data.
    storage_mode: Literal["local", "s3"] = Field(
        default="local",
        description="STORAGE_MODE - 'local' (single copy on disk) or 's3' (bucket authoritative).",
    )
    # Endpoint URL incl. scheme (e.g. https://rgw.example.org or
    # http://minio:9000). Leave EMPTY for AWS S3 proper - boto3 derives the
    # regional endpoint. Required for every non-AWS provider.
    storage_s3_endpoint: str = Field(default="", description="STORAGE_S3_ENDPOINT")
    storage_s3_bucket: str = Field(default="", description="STORAGE_S3_BUCKET")
    # Region: required by AWS (picks the endpoint + SigV4 scope); most
    # S3-compatibles ignore it (any value works; Cloudflare R2 wants 'auto').
    storage_s3_region: str = Field(default="", description="STORAGE_S3_REGION")
    storage_s3_access_key: str = Field(default="", description="STORAGE_S3_ACCESS_KEY")
    storage_s3_secret_key: str = Field(default="", description="STORAGE_S3_SECRET_KEY")
    # Path-style addressing (host/bucket/key). Required by most self-hosted
    # providers (Ceph RGW, MinIO without wildcard DNS); AWS prefers
    # virtual-host style - set false there.
    storage_s3_path_style: bool = Field(default=True, description="STORAGE_S3_PATH_STYLE")
    storage_s3_use_ssl: bool = Field(default=True, description="STORAGE_S3_USE_SSL")
    # TLS certificate verification: '' = verify against system CAs (default),
    # 'false' = disable verification, or a path to a CA bundle - for on-prem
    # endpoints with an internal CA.
    storage_s3_verify: str = Field(default="", description="STORAGE_S3_VERIFY")
    # Key prefix inside the bucket (share one bucket between deployments).
    storage_s3_prefix: str = Field(default="", description="STORAGE_S3_PREFIX")
    # Total-bucket ceiling in bytes enforced on new imports (507 when reached).
    # 0 = no quota.
    storage_s3_quota_bytes: int = Field(
        default=0, ge=0, description="STORAGE_S3_QUOTA_BYTES - 0 disables the quota."
    )

    # --- S3 local-cache eviction (see docs/S3_OFFLOAD.md) ------------------
    # In S3 mode the bucket is authoritative and local disk is a reclaimable
    # cache. When the cache exceeds ``local_cache_max_bytes`` a background reaper
    # deletes the least-recently-used log/output dirs locally (they survive on S3
    # and re-hydrate on the next read). ``0`` disables eviction - local disk keeps
    # every synced copy, the pre-eviction behaviour. No effect in local mode,
    # where the local copy is the only copy.
    local_cache_max_bytes: int = Field(
        default=0,
        ge=0,
        description="LOCAL_CACHE_MAX_BYTES - S3-mode local cache high-water mark (0=disabled).",
    )
    # Safety: the reaper logs candidates but deletes nothing while true. Soak in
    # dry-run, confirm the candidate set, then flip to false to enable deletes.
    cache_evict_dry_run: bool = Field(
        default=True,
        description="CACHE_EVICT_DRY_RUN - log eviction candidates without deleting.",
    )
    # Never evict a dir accessed within this window - guards against deleting a
    # tree whose S3 upload is still in flight just after a write.
    cache_evict_min_age_seconds: int = Field(default=600, ge=0)
    # How often the reaper wakes.
    cache_evict_interval_seconds: int = Field(default=60, ge=5, le=3600)

    # Jobs-table retention (see S3_OFFLOAD.md). Terminal jobs older than this many
    # days are pruned by the daily retention sweeper - bounds metadata.db growth on
    # a busy deployment. `0` keeps every job forever (the pre-retention behaviour).
    job_retention_days: int = Field(
        default=0,
        ge=0,
        description="JOB_RETENTION_DAYS - prune terminal jobs older than N days (0=keep forever).",
    )

    # Live system-resource sampler (Admin → System). A background task samples
    # CPU/RAM every ``metrics_sample_interval_seconds`` into a ring buffer of the
    # last ``metrics_history_samples`` points (default 90 x 2s = 3 min of history).
    # Cheap enough to run always-on; not persisted.
    metrics_sample_interval_seconds: float = Field(default=2.0, ge=0.5, le=30)
    metrics_history_samples: int = Field(default=90, ge=10, le=600)

    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000"],
        description="Allowed origins for the Next.js dev server.",
    )

    # Keycloak / OIDC. Set in docker-compose; required for any authenticated
    # request to succeed. The `iss` claim on issued tokens must equal
    # ``keycloak_issuer`` (browser-facing URL). The JWKS endpoint can live on
    # a different host (e.g. the docker DNS name) - ``keycloak_jwks_url`` lets
    # the API fetch keys without going via the browser-facing hostname.
    keycloak_issuer: str = Field(
        default="http://localhost:8080/realms/flows-funds",
        description="OIDC issuer URL - must match the `iss` claim on tokens.",
    )
    keycloak_jwks_url: str = Field(
        default="http://localhost:8080/realms/flows-funds/protocol/openid-connect/certs",
        description="Where the API fetches signing keys (back-channel).",
    )
    keycloak_audience: str = Field(
        default="flows-funds-api",
        description="Expected `aud` claim on access tokens.",
    )
    keycloak_jwks_ttl_seconds: int = Field(default=3600, ge=60)

    # Keycloak admin REST client (server-to-server). Used ONLY by the admin
    # "delete user" flow to remove the account from Keycloak after the local
    # data purge - distinct from the validation config above. Needs a
    # confidential client whose service account holds the realm-management role
    # ``manage-users``. When base_url/client_secret are unset (dev, demo, tests,
    # or a prod misconfig) the admin client is a logged no-op: the Mate-side
    # purge still succeeds and the caller is told KC was not touched, so a
    # misconfiguration fails SAFE instead of silently half-deleting. ``keycloak_realm``
    # is the realm segment of the admin REST path (the issuer/JWKS URLs above
    # embed it, but the admin API needs it explicitly).
    keycloak_admin_base_url: str | None = Field(
        default=None,
        description="KEYCLOAK_ADMIN_BASE_URL - internal Keycloak base (e.g. http://keycloak:8080/auth).",
    )
    keycloak_realm: str = Field(
        default="flows-funds",
        description="KEYCLOAK_REALM - realm segment for the admin REST path.",
    )
    keycloak_admin_client_id: str | None = Field(
        default=None,
        description="KEYCLOAK_ADMIN_CLIENT_ID - confidential client with a manage-users service account.",
    )
    keycloak_admin_client_secret: str | None = Field(
        default=None,
        description="KEYCLOAK_ADMIN_CLIENT_SECRET - secret for the admin client.",
    )

    # Demo/dev login bypass. When true, a request whose bearer token equals the
    # demo sentinel (see auth/dependencies.DEMO_ACCESS_TOKEN) is resolved to a
    # fixed, non-admin demo user WITHOUT any Keycloak/JWKS validation. Pairs with
    # DEMO_MODE on the web app, which auto-signs that demo session in.
    # NEVER enable in a multi-tenant or public production deployment - it lets
    # anyone in as the demo user with no credentials.
    demo_mode: bool = Field(
        default=False,
        description="DEMO_MODE - accept the demo sentinel token as a fixed demo user (no auth).",
    )

    # When DEMO_MODE is on, grant the fixed demo user the realm "admin" role so it
    # can reach admin-gated routes (/admin/*). No effect unless demo_mode is set.
    # Pairs with DEMO_ADMIN on the web app, which flags the demo session isAdmin.
    demo_admin: bool = Field(
        default=False,
        description="DEMO_ADMIN - give the demo user the admin role (only when DEMO_MODE is on).",
    )

    # MCP server (Model Context Protocol). When enabled the API mounts a
    # read-only MCP endpoint at ``/mcp`` (streamable HTTP) so external MCP
    # clients (Claude Desktop, claude.ai, customer agents) can consume a user's
    # process-mining outputs. Authenticated by a per-user API token (PAT) minted
    # at Settings → API tokens. Default OFF - turning it on opens a network
    # surface that reaches outside the local box, so it must be a deliberate
    # opt-in (consistent with the local-first default).
    mcp_enabled: bool = Field(
        default=False,
        description="MCP_ENABLED - mount the read-only MCP server at /mcp.",
    )
    # Public base URL of this API (e.g. https://mate.example.com), used only to
    # advertise the MCP endpoint URL in the UI. Empty falls back to deriving it
    # from the incoming request.
    api_base_url: str | None = Field(
        default=None,
        description="API_BASE_URL - public base URL, advertised for the MCP endpoint.",
    )
    # MCP rate limiting + concurrency (single-instance, in-process). The per-user
    # token bucket admits ``per_minute`` requests with a ``burst`` ceiling;
    # ``0`` disables it. Concurrency caps bound simultaneous tool executions.
    mcp_rate_limit_per_minute: int = Field(default=120, ge=0, le=100_000)
    mcp_rate_limit_burst: int = Field(default=40, ge=0, le=100_000)
    mcp_max_concurrency_per_user: int = Field(default=4, ge=1, le=64)
    mcp_max_concurrency_global: int = Field(default=32, ge=1, le=512)
    # Wall-clock cap on a single MCP tool call (a tool runs inline in the request,
    # not via the job runtime, so it needs its own timeout).
    mcp_tool_timeout_seconds: float = Field(default=30.0, ge=1, le=600)
    # Pre-registered Keycloak public OAuth client id for MCP clients (DCR not
    # assumed). Surfaced via /api/v1/api-tokens/mcp-info; empty = PAT-only.
    mcp_oauth_client_id: str | None = Field(
        default=None,
        description="MCP_OAUTH_CLIENT_ID - pre-registered Keycloak client for MCP OAuth.",
    )
    # Require explicit per-user opt-in before MCP serves a user's data to an
    # external client (local-first egress gate). Off = minting a token suffices.
    mcp_require_egress_consent: bool = Field(
        default=True,
        description="MCP_REQUIRE_EGRESS_CONSENT - gate MCP data egress on per-user consent.",
    )
    # Server-wide write lock. At boot: write tools are not registered at all.
    # Live: an admin can also flip mcp.read_only (SystemSetting) without a
    # restart - registered write tools then refuse with a read_only error.
    mcp_read_only: bool = Field(
        default=False,
        description="MCP_READ_ONLY - expose only read tools over MCP.",
    )
    # Which toolsets to register, csv (see mcp/registry.py). Empty = every
    # toolset except `admin`; the literal "all" also enables `admin`.
    mcp_toolsets: str = Field(
        default="",
        description="MCP_TOOLSETS - csv of enabled toolsets; empty = all except admin.",
    )
    # Tighter bucket charged only by mutating tools (on top of the per-request
    # rate limit). 0 disables it.
    mcp_write_rate_limit_per_minute: int = Field(default=30, ge=0, le=100_000)
    mcp_write_rate_limit_burst: int = Field(default=10, ge=0, le=100_000)

    @property
    def tracking_exempt_roles(self) -> frozenset[str]:
        return _csv_set(self.user_tracking_exempt_roles)

    @property
    def tracking_exempt_users(self) -> frozenset[str]:
        return _csv_set(self.user_tracking_exempt_users)

    @property
    def sandboxed_role_set(self) -> frozenset[str]:
        return _csv_set(self.sandboxed_roles)

    @property
    def modules_only_ids(self) -> set[str]:
        return {m.strip() for m in self.modules_only.split(",") if m.strip()}

    @property
    def dev_tools_enabled(self) -> bool:
        """Dev router + Studio writes: only on a local dev box with the demo bypass."""
        return self.env == "dev" and self.demo_mode

    @model_validator(mode="after")
    def _refuse_demo_in_prod(self) -> Settings:
        """Fail closed: the demo bypass accepts a fixed, signature-less sentinel
        token as a (optionally admin) user, so it must never run in a prod
        deployment. A stray DEMO_MODE in the operator's .env (e.g. copied from
        .env.example) would otherwise hand anyone admin with no credentials.
        The prod compose also hard-pins DEMO_MODE/DEMO_ADMIN off; this is the
        belt-and-braces guard inside the app itself."""
        if self.env == "prod" and self.demo_mode:
            raise ValueError(
                "DEMO_MODE must not be enabled when ENV=prod: the demo bypass "
                "accepts an unauthenticated sentinel token. Set DEMO_MODE=false "
                "(and DEMO_ADMIN=false) for any hosted deployment."
            )
        return self

    @model_validator(mode="after")
    def _lease_outlives_heartbeats(self) -> Settings:
        """A lease must survive a Patroni failover plus retries (02-jobs §3.4): the
        owner self-fences after ``ttl - 2 * heartbeat`` without a heartbeat, which has
        to leave several heartbeats of slack."""
        if self.job_lease_ttl_seconds < 6 * self.job_heartbeat_seconds:
            raise ValueError(
                f"JOB_LEASE_TTL_SECONDS={self.job_lease_ttl_seconds} must be at least 6 x "
                f"JOB_HEARTBEAT_SECONDS={self.job_heartbeat_seconds}"
            )
        return self

    @model_validator(mode="after")
    def _refuse_mixed_modules_required(self) -> Settings:
        """``*`` already means every module; ``*,foo`` is a typo or an attempt at
        an exclusion syntax that does not exist, so refuse it instead of guessing."""
        ids = {m.strip() for m in self.modules_required.split(",") if m.strip()}
        if "*" in ids and len(ids) > 1:
            raise ValueError(
                f"MODULES_REQUIRED={self.modules_required!r}: use '*' alone or a list of "
                "module ids; to leave a module out, list the required ids explicitly."
            )
        return self

    @property
    def modules_required_ids(self) -> set[str] | Literal["*"]:
        """``MODULES_REQUIRED`` parsed: ``"*"`` or a set of ids (empty: no gate)."""
        ids = {m.strip() for m in self.modules_required.split(",") if m.strip()}
        return "*" if "*" in ids else ids

    @property
    def users_dir(self) -> Path:
        return self.data_dir / "users"

    @property
    def uploaded_modules_dir(self) -> Path:
        """Persistent root for user-uploaded modules.

        Kept separate from ``modules_dir`` (the git-tracked repo defaults) so an
        upload can never overwrite or sit next to a default's code. Discovery
        scans both roots; a default and an upload sharing an id is a hard error.
        """
        return self.data_dir / "uploaded_modules"

    @property
    def staging_dir(self) -> Path:
        """Root for uploads staged by the import wizard but not yet confirmed.

        The wizard uploads once, probes the staged file for its columns, and
        only creates the log once the user confirms the mapping - so an
        abandoned wizard leaves bytes here. Never user-visible; swept by TTL
        (``_staging_sweep`` in ``main.py``).
        """
        return self.data_dir / "staging"

    @property
    def datasets_dir(self) -> Path:
        """Root of the published dataset revisions (``{dataset_id}/r{n}/``).

        Written only by ``mate.api.hub.storage`` (created lazily there). Lives
        outside ``users/`` so cache eviction and user deletion never touch it;
        ``local_cache_bytes`` does not count it.
        """
        return self.data_dir / "datasets"

    def event_logs_dir_for(self, user_id: str) -> Path:
        return self.users_dir / user_id / "event_logs"

    def staging_dir_for(self, user_id: str) -> Path:
        return self.staging_dir / user_id

    def module_results_dir_for(self, user_id: str) -> Path:
        return self.users_dir / user_id / "module_results"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.users_dir.mkdir(parents=True, exist_ok=True)
        self.uploaded_modules_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    def ensure_user_dirs(self, user_id: str) -> None:
        self.event_logs_dir_for(user_id).mkdir(parents=True, exist_ok=True)
        self.module_results_dir_for(user_id).mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
