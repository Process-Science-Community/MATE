"""One registry for advisory-lock namespaces and NOTIFY channels (01-foundation §4.3).

Every ``pg_advisory_[xact_]lock`` call takes ``(LockNs.X, hashtext(:key))`` or
``(LockNs.X, 0)`` for a fixed-key namespace. The key is hashed in SQL, never in
Python, so Python, psycopg worker threads and node agree on it. A new namespace
or channel is added here in the change that first uses it; values are never
reused.
"""

from __future__ import annotations

from enum import IntEnum, StrEnum


class LockNs(IntEnum):
    """First argument (int4) of ``pg_advisory_[xact_]lock(int4, int4)``. Never reuse a value."""

    MIGRATIONS = 0x4D01  # key 0                              (01 alembic/env.py)
    LEADER = 0x4D02  # key = leader name                      (04 coord/leader.py)
    MODULE_RUN = 0x4D03  # key = f"{log_id}:{module_id}"      (02 coordinator)
    STORAGE_DIR = 0x4D04  # key = storage_generations.key     (04 storage)
    HUB_USE = 0x4D05  # key = f"{user_id}:{rev_id}"           (04)
    STAGING_ARCHIVE = 0x4D06  # key = f"{user_id}/{token}"    (04)
    SAMPLE_SEED = 0x4D07  # key = user_id                     (04)
    WATCH_SCAN = 0x4D08  # key = watch_id                     (04)
    WEB_SESSION = 0x4D09  # reserved for the web track (node uses the same number)
    LOG_DATA = 0x4D0A  # key = log_id                         (04, all whole-log writers)
    RATE_LIMIT = 0x4D0B  # key = f"{scope}:{subject}"         (04 MCP limits)
    OFFLOAD_USER = 0x4D0C  # key = user_id                    (02 offload slots)
    RUN_RECONCILE = 0x4D0D  # key 0                           (02 reconcile_runs)
    BUS_COMMIT = 0x4D0E  # key 0                              (03 durable publish)
    TEST_TEMPLATE = 0x4D7F  # key 0, test harness only        (tests/pg/_db.py)


class Channel(StrEnum):
    """LISTEN/NOTIFY channel names."""

    BUS = "mate_bus"  # 03
    JOBS_READY = "mate_jobs_ready"  # 02
    JOB_CONTROL = "mate_job_control"  # 02 (cancel/kill)
    JOB_CONFIG = "mate_job_config"  # 02 (worker_concurrency, claims_paused)
    OFFLOAD_FREE = "mate_offload_free"  # 02


# Reserved system_settings keys (01 §3.6 d).
SETTING_CLAIMS_PAUSED = "jobs.claims_paused"
SETTING_WORKER_CONCURRENCY = "worker_concurrency"
SETTING_MAINTENANCE = "platform.maintenance"


def lock_args(ns: LockNs, key: str | None) -> tuple[str, dict[str, object]]:
    """SQL argument list and params for ``pg_advisory_*lock``.

    ``('(:lock_ns, hashtext(:lock_key))', {...})``, or ``('(:lock_ns, 0)', {...})``
    when ``key`` is None (the fixed-key namespaces).
    """
    if key is None:
        return "(:lock_ns, 0)", {"lock_ns": int(ns)}
    return "(:lock_ns, hashtext(:lock_key))", {"lock_ns": int(ns), "lock_key": key}
