"""``mate-api-migrate`` on Postgres (04-state-storage §3.13.1, S4).

Every test runs the installed console script in a subprocess against a real server,
the way the migrate Job runs it. ``alembic/env.py``'s own guarantees (advisory lock,
connect retry, ``lock_timeout``) are ``test_alembic_runner.py``; these tests cover
what the wrapper adds: whole-upgrade retries on transient errors, its exit codes, and
that two migrators at once still end with one migrating and one no-op.

Nothing here waits on the wall clock for a pass: each step waits for the CLI to say
what it did (its stdout) or for the server to show it (``pg_locks``).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mate.api.db import migrate
from mate.api.db.ha_ids import LockNs

from ._db import PgDatabase, alembic_ok
from ._proxy import FlakyProxy

MIGRATE = Path(sys.executable).parent / "mate-api-migrate"


def _start(url: str, **env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(MIGRATE)],
        cwd="/",
        env={**os.environ, "DATABASE_URL": url, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _read_until(proc: subprocess.Popen[str], needle: str) -> str:
    """The CLI's output up to and including the first line containing ``needle``;
    fails if the process exits first."""
    assert proc.stdout is not None
    seen: list[str] = []
    while line := proc.stdout.readline():
        seen.append(line)
        if needle in line:
            return "".join(seen)
    raise AssertionError(f"exited before {needle!r}:\n{''.join(seen)[-3000:]}")


def _finish(proc: subprocess.Popen[str], before: str = "") -> tuple[int, str]:
    out, _ = proc.communicate(timeout=300)
    return proc.returncode, before + out


def _psycopg(db: PgDatabase, **kw: Any) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=db.host, port=db.port, user=db.user, password=db.password, dbname=db.name, **kw
    )


def _versions(db: PgDatabase) -> list[str]:
    with _psycopg(db) as conn:
        return [r[0] for r in conn.execute("SELECT version_num FROM alembic_version").fetchall()]


def _head() -> list[str]:
    return sorted(migrate.image_heads())


def test_lock_timeout_retries_then_succeeds(pg_empty_db: PgDatabase) -> None:
    """DDL behind an old pod's long transaction hits ``lock_timeout`` (55P03) and
    rolls back; the Job retries the whole upgrade and finishes once that transaction
    ends, instead of failing the sync."""
    url = pg_empty_db.url("asyncpg")
    alembic_ok(url, "upgrade", "0017_rename_module_outputs")
    with _psycopg(pg_empty_db) as holder:  # 0018 alters process_logs
        holder.execute("LOCK TABLE process_logs IN ACCESS SHARE MODE")
        proc = _start(url, MATE_MIGRATION_LOCK_TIMEOUT_MS="500")
        before = _read_until(proc, "retrying in")
        assert "LockNotAvailable" in before, before[-3000:]
        holder.rollback()
    rc, out = _finish(proc, before)
    assert rc == 0, out[-3000:]
    assert _versions(pg_empty_db) == _head()


def test_db_that_comes_up_late(pg_empty_db: PgDatabase, pg_proxy: FlakyProxy) -> None:
    """Connect failures that outlast env.py's own connect retry (here: none, timeout 0)
    are retried by the wrapper; the Job succeeds once the database answers."""
    pg_proxy.cut()
    proc = _start(
        pg_empty_db.url("asyncpg", port=pg_proxy.port), MATE_MIGRATION_CONNECT_TIMEOUT_S="0"
    )
    try:
        before = _read_until(proc, "attempt 3/")  # two whole attempts failed
    finally:
        pg_proxy.restore()
    rc, out = _finish(proc, before)
    assert rc == 0, out[-3000:]
    assert _versions(pg_empty_db) == _head()


def test_gives_up_with_tempfail_after_the_retry_budget(
    pg_empty_db: PgDatabase, pg_proxy: FlakyProxy
) -> None:
    """A database that never answers ends the Job with EX_TEMPFAIL after exactly
    ``MATE_MIGRATION_RETRIES`` + 1 attempts (bounded, and told apart from a broken
    migration's exit 1)."""
    pg_proxy.cut()
    proc = _start(
        pg_empty_db.url("asyncpg", port=pg_proxy.port),
        MATE_MIGRATION_CONNECT_TIMEOUT_S="0",
        MATE_MIGRATION_RETRIES="1",
    )
    rc, out = _finish(proc)
    assert rc == migrate.EXIT_TEMPFAIL, out[-3000:]
    assert out.count("mate-api-migrate: attempt ") == 2, out[-3000:]
    assert "giving up after 2 attempts" in out


@pytest.mark.parametrize("broken", ["password", "database"])
def test_rejected_connect_fails_at_once(pg_empty_db: PgDatabase, broken: str) -> None:
    """A wrong password (APP_DB_PASSWORD changed after the volume was initialised) or a
    missing database is a config error: exit 1 after one attempt, without env.py's
    connect retry either, instead of ~25 min of retries that keep a compose deploy
    hanging with the api down and end in EX_TEMPFAIL."""
    if broken == "password":
        db = replace(pg_empty_db, password=pg_empty_db.password + "-wrong")
    else:
        db = replace(pg_empty_db, name=f"mate_missing_{uuid.uuid4().hex[:12]}")
    rc, out = _finish(_start(db.url("asyncpg")))  # default 120 s connect budget, 10 retries
    assert rc == migrate.EXIT_FAILED, out[-3000:]
    assert out.count("mate-api-migrate: attempt ") == 1, out[-3000:]
    assert "retrying" not in out, out[-3000:]  # neither the CLI's nor env.py's retry
    assert ("authentication failed" if broken == "password" else "does not exist") in out


def test_two_migrators_one_migrates_the_other_noops(pg_empty_db: PgDatabase) -> None:
    """Two Jobs (an overlapping re-sync, or compose and a manual run) at once: both
    wait on the migration lock, one applies every revision, the other then finds the
    schema at head, applies nothing, and both exit 0."""
    url = pg_empty_db.url("asyncpg")
    with _psycopg(pg_empty_db, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s, 0)", (int(LockNs.MIGRATIONS),))
        procs = [_start(url), _start(url)]
        deadline = time.monotonic() + 120  # a guard against a hang, not a pass condition
        while True:
            row = holder.execute(
                "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database"
                " WHERE d.datname = current_database() AND l.locktype = 'advisory'"
                " AND l.classid::bigint = %s AND NOT l.granted",
                (int(LockNs.MIGRATIONS),),
            ).fetchone()
            assert row is not None
            if row[0] == 2:
                break
            assert all(p.poll() is None for p in procs), [p.communicate() for p in procs]
            assert time.monotonic() < deadline, "the migrators never queued on the lock"
            time.sleep(0.05)
        holder.execute("SELECT pg_advisory_unlock(%s, 0)", (int(LockNs.MIGRATIONS),))
    results = [_finish(p) for p in procs]
    for rc, out in results:
        assert rc == 0, out[-3000:]
    assert sorted("Running upgrade" in out for _, out in results) == [False, True]
    assert _versions(pg_empty_db) == _head()
