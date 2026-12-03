"""Migration runner safety on Postgres (01-foundation §3.5, F2).

Each test runs the real ``alembic upgrade`` in a subprocess, the way the migrate
Job and compose replicas run it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory

from ._db import _ALEMBIC_INI, REPO, PgDatabase
from ._proxy import FlakyProxy


def _head() -> str:
    head = ScriptDirectory.from_config(Config(str(_ALEMBIC_INI))).get_current_head()
    assert head is not None
    return head


def _alembic(url: str, target: str = "head", **env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "alembic", "-c", str(_ALEMBIC_INI), "upgrade", target],
        cwd=REPO,
        env={**os.environ, "DATABASE_URL": url, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _finish(proc: subprocess.Popen[str], timeout_s: float) -> tuple[int, str]:
    out, _ = proc.communicate(timeout=timeout_s)
    return proc.returncode, out


def _psycopg(db: PgDatabase, **kw: Any) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=db.host, port=db.port, user=db.user, password=db.password, dbname=db.name, **kw
    )


def _lock_wait_s(db: PgDatabase, proc: subprocess.Popen[str]) -> float:
    """Seconds the migrator's statement spent waiting on a lock, by the server's
    clock: from that statement's ``query_start`` until it stops waiting."""
    started = None
    with _psycopg(db, autocommit=True) as watcher:
        deadline = time.monotonic() + 60
        while proc.poll() is None and time.monotonic() < deadline:
            row = watcher.execute(
                "SELECT query_start, clock_timestamp() FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND pid <> pg_backend_pid()"
            ).fetchone()
            if row is not None:
                started = started or row[0]
            elif started is not None:
                ended = watcher.execute("SELECT clock_timestamp()").fetchone()
                assert ended is not None
                return (ended[0] - started).total_seconds()
            time.sleep(0.02)
        ended = watcher.execute("SELECT clock_timestamp()").fetchone()
    assert started is not None, "the migrator never waited on the held lock"
    assert ended is not None
    return (ended[0] - started).total_seconds()


def _versions(db: PgDatabase) -> list[str]:
    with _psycopg(db) as conn:
        return [r[0] for r in conn.execute("SELECT version_num FROM alembic_version").fetchall()]


def test_concurrent_upgrades_serialise(pg_empty_db: PgDatabase) -> None:
    """Two replicas (or a retried Job) migrating at once must not race the guarded
    DDL ("relation already exists"): the second waits on the advisory lock, then
    finds the schema at head and does nothing."""
    url = pg_empty_db.url("asyncpg")
    procs = [_alembic(url), _alembic(url)]
    results = [_finish(p, 180) for p in procs]
    for rc, out in results:
        assert rc == 0, out[-3000:]
    assert _versions(pg_empty_db) == [_head()]


def test_upgrade_waits_out_db_outage(pg_empty_db: PgDatabase, pg_proxy: FlakyProxy) -> None:
    """A migrate Job that starts during a Patroni failover retries the connect and
    succeeds once the primary is back, instead of crash-looping."""
    pg_proxy.cut()
    proc = _alembic(pg_empty_db.url("asyncpg", port=pg_proxy.port))
    try:
        deadline = time.monotonic() + 30
        while pg_proxy.connections_refused < 2:  # it retried at least once
            assert proc.poll() is None, proc.communicate()[0][-3000:]
            assert time.monotonic() < deadline, "migrator never retried the connect"
            time.sleep(0.05)
    finally:
        pg_proxy.restore()
    rc, out = _finish(proc, 180)
    assert rc == 0, out[-3000:]
    assert _versions(pg_empty_db) == [_head()]


def test_ddl_fails_fast_behind_long_transaction(pg_empty_db: PgDatabase) -> None:
    """DDL queued behind a long-running transaction gives up after ``lock_timeout``
    instead of waiting: a waiting ACCESS EXCLUSIVE request blocks every later query
    on the table, which takes the API down during a rollout (lock-queue pile-up)."""
    url = pg_empty_db.url("asyncpg")
    rc, out = _finish(_alembic(url, "0017_rename_module_outputs"), 180)
    assert rc == 0, out[-3000:]

    lock_timeout_s = 1.0
    with _psycopg(pg_empty_db) as holder:  # an old pod's long read transaction
        holder.execute("LOCK TABLE process_logs IN ACCESS SHARE MODE")
        proc = _alembic(url, MATE_MIGRATION_LOCK_TIMEOUT_MS=str(int(lock_timeout_s * 1000)))
        waited_s = _lock_wait_s(pg_empty_db, proc)
        rc, out = _finish(proc, 60)
        assert rc != 0, "0018 altered process_logs while another transaction held it"
        assert "lock timeout" in out, out[-3000:]
        # The configured 1 s, not the 5 s default: measured on the server from the
        # DDL statement's start, so subprocess start-up under CPU load is excluded.
        assert waited_s < lock_timeout_s + 2, waited_s
        # Readers are not queued behind a migration that gave up.
        with _psycopg(pg_empty_db, autocommit=True) as reader:
            reader.execute("SET statement_timeout = 2000")
            reader.execute("SELECT 1 FROM process_logs LIMIT 1")
        holder.rollback()
    # The failed migration rolled back as a whole and released the advisory lock.
    assert _versions(pg_empty_db) == ["0017_rename_module_outputs"]
    rc, out = _finish(_alembic(url), 180)
    assert rc == 0, out[-3000:]
