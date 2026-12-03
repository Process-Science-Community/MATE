"""Lifespan per role across real processes (04-state-storage §3.8, step S5).

Periodic work is a tick claimed once per interval cluster-wide (§3.2.4), not a loop
in every pod; a worker pod runs only worker ticks and serves no MCP (§3.8.1).
Every instance here is a real ``mate-api`` process on one Postgres (``harness.py``);
which instance ran a tick is read from ``scheduler_ticks`` and the instances' logs.
"""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any

import asyncpg

from mate.api.db.ha_ids import LockNs

from ._db import PgDatabase
from ._proxy import FlakyProxy
from .harness import Cluster, FakeS3, Instance, TestIdP, wait_until

_FIXTURE_CSV = Path(__file__).resolve().parents[1] / "fixtures" / "sample.csv"
# Poll the tick table often and log every poll ("tick.claimed" / "tick.not_due").
_TICK_ENV = {"TICK_POLL_S": "0.3", "LOG_LEVEL": "debug"}


def _polls(inst: Instance, tick: str) -> tuple[int, int]:
    """(claims, polls) of ``tick`` in the instance's log so far."""
    text = inst.log_path.read_text(errors="replace")
    claims = text.count(f"tick.claimed {tick}\n")
    return claims, claims + text.count(f"tick.not_due {tick}\n")


async def _wait_polled(insts: list[Instance], tick: str, times: int) -> None:
    async def polled() -> bool:
        return all(_polls(i, tick)[1] >= times for i in insts)

    await wait_until(polled, timeout_s=60, interval_s=0.1, what=f"{times} polls of {tick}")


async def _tick_row(db: PgDatabase, name: str) -> asyncpg.Record | None:
    rows = await db.fetch(
        "SELECT run_count, last_owner, last_finished_at FROM scheduler_ticks WHERE name = $1",
        name,
    )
    return rows[0] if rows else None


async def test_retention_tick_runs_once_across_instances(cluster: Cluster) -> None:
    """Two pods polling the same daily retention tick: exactly one runs it. A
    per-pod loop (what retention was before) would prune N times per day."""
    a = await cluster.start("a", env=_TICK_ENV)
    b = await cluster.start("b", env=_TICK_ENV)
    # Each pod has polled the (due-at-first) tick at least three times.
    await _wait_polled([a, b], "retention.analytics", 3)

    claims = [_polls(i, "retention.analytics")[0] for i in (a, b)]
    assert sorted(claims) == [0, 1], claims
    row = await _tick_row(cluster.db, "retention.analytics")
    assert row is not None
    assert row["run_count"] == 1
    assert row["last_owner"] == (a if claims[0] else b).instance_id


async def test_worker_role_does_not_start_mcp_or_api_only_ticks(
    pg_db: PgDatabase, pg_proxy: FlakyProxy, idp: TestIdP, fake_s3: FakeS3, tmp_path: Path
) -> None:
    """A worker pod (no ingress) mounts no MCP server and claims only worker ticks;
    an api pod next to it serves MCP and runs the api ticks, never the worker ones."""
    mcp_env = {
        **_TICK_ENV,
        "MCP_ENABLED": "1",
        "API_BASE_URL": "http://mate",
        "BUS_BACKEND": "postgres",  # api/worker pods refuse the in-process bus
    }
    c = Cluster(pg_db, tmp_path, idp=idp, proxy=pg_proxy, s3=fake_s3)
    try:
        w = await c.start("w", role="worker", env=mcp_env)
        await _wait_polled([w], "retention.jobs", 3)
        # Polled three times, yet no api-only tick was even created by the worker
        # (only the worker ones: retention and the dead-owner job sweep).
        names = {r["name"] for r in await pg_db.fetch("SELECT name FROM scheduler_ticks")}
        assert names == {"retention.jobs", "jobs.dead_owner_sweep"}, names
        row = await _tick_row(pg_db, "retention.jobs")
        assert row is not None and row["last_owner"] == w.instance_id
        async with w.client(c.token(str(uuid.uuid4()))) as cw:
            assert (await cw.post("/mcp/", json={})).status_code == 404
            ready = await cw.get("/health/ready")
            assert ready.status_code == 200 and ready.json()["role"] == "worker"

        a = await c.start("a", role="api", env=mcp_env)
        await _wait_polled([a], "retention.analytics", 3)
        row = await _tick_row(pg_db, "retention.analytics")
        assert row is not None and row["last_owner"] == a.instance_id
        assert _polls(a, "retention.jobs") == (0, 0)
        async with a.client() as ca:
            # Mounted: the MCP auth layer answers (no token), not the 404 of no route.
            assert (await ca.post("/mcp/", json={})).status_code == 401
    except BaseException:
        for inst in c.instances:
            print(f"\n--- {inst.name} ({inst.instance_id}) log ---\n{inst.logs()}")
        raise
    finally:
        await c.stop_all()


def _manifest(tmp_path: Path, user_id: str) -> Path:
    root = tmp_path / "sample-content"
    root.mkdir()
    shutil.copyfile(_FIXTURE_CSV, root / "orders.csv")
    mapping = {
        "case_id": "case_id",
        "activity": "activity",
        "timestamp": "timestamp",
        "resource": "resource",
    }
    path = root / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "users": [{"id": user_id, "username": "reviewer-pg"}],
                "logs": [{"file": "orders.csv", "name": "Orders", "csv_mapping": mapping}],
                "warm_modules": [],
            }
        )
    )
    return path


async def _seeded(db: PgDatabase, user_id: str) -> tuple[int, int]:
    """(sample_content.seeded markers, event logs) of the account."""
    marks = await db.fetchval(
        "SELECT count(*) FROM user_settings WHERE user_id = $1 AND key = 'sample_content.seeded'",
        user_id,
    )
    logs = await db.fetchval("SELECT count(*) FROM process_logs WHERE user_id = $1", user_id)
    assert isinstance(marks, int) and isinstance(logs, int)
    return marks, logs


async def test_sample_seed_two_instances_seeds_once(cluster: Cluster, tmp_path: Path) -> None:
    """Both pods start with the same SAMPLE_CONTENT_MANIFEST: the account gets its
    sample log once, not once per pod (seeding was a start-up task in every process)."""
    user_id = str(uuid.uuid4())
    env = {**_TICK_ENV, "SAMPLE_CONTENT_MANIFEST": str(_manifest(tmp_path, user_id))}
    a = await cluster.start("a", env=env)
    b = await cluster.start("b", env=env)

    async def seeded() -> bool:
        return (await _seeded(cluster.db, user_id))[0] >= 1

    await wait_until(seeded, timeout_s=120, interval_s=0.2, what="the account to be seeded")
    await _wait_polled([a, b], "sample_content.seed", 3)
    assert await _seeded(cluster.db, user_id) == (1, 1)
    assert sorted(_polls(i, "sample_content.seed")[0] for i in (a, b)) == [0, 1]


async def test_sample_seed_skips_account_locked_by_another_seeder(
    cluster: Cluster, tmp_path: Path
) -> None:
    """A seeding run still importing when the next tick fires elsewhere holds the
    account's SAMPLE_SEED lock: the other run skips the account instead of importing
    its logs a second time, and a later run seeds it once the lock is free."""
    user_id = str(uuid.uuid4())
    env = {**_TICK_ENV, "SAMPLE_CONTENT_MANIFEST": str(_manifest(tmp_path, user_id))}
    holder: Any = await asyncpg.connect(
        host=cluster.db.host,
        port=cluster.db.port,
        user=cluster.db.user,
        password=cluster.db.password,
        database=cluster.db.name,
    )
    try:
        assert await holder.fetchval(
            "SELECT pg_try_advisory_lock($1, hashtext($2))", int(LockNs.SAMPLE_SEED), user_id
        )
        a = await cluster.start("a", env=env)

        async def run_finished() -> bool:
            row = await _tick_row(cluster.db, "sample_content.seed")
            return row is not None and row["last_finished_at"] is not None

        await wait_until(run_finished, timeout_s=60, interval_s=0.1, what="the seed tick run")
        assert "sample_content.seed_in_progress_elsewhere" in a.logs()
        assert await _seeded(cluster.db, user_id) == (0, 0)
    finally:
        await holder.close()  # releases the lock

    # Admin "run now" (trigger_tick) instead of waiting out the 10 min interval.
    await cluster.db.execute(
        "UPDATE scheduler_ticks SET next_due_at = timezone('UTC', now()) "
        "WHERE name = 'sample_content.seed'"
    )

    async def seeded() -> bool:
        return (await _seeded(cluster.db, user_id))[0] >= 1

    await wait_until(seeded, timeout_s=120, interval_s=0.2, what="the account to be seeded")
    assert await _seeded(cluster.db, user_id) == (1, 1)
