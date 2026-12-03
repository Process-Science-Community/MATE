"""Jobs a dead process left `running` are recovered (02-jobs §6, step J3 follow-up).

A process killed without its shutdown path (OOM, a crash, SIGKILL after the
container stop timeout) never deletes its `job_workers` row, so for a lease TTL its
heartbeat still looks fresh. Two recoveries, each on real `mate-api` processes:

- a ``MATE_ROLE=all`` process (the compose / VM deploy) restarted in place retires
  its predecessor's row at boot (same pod), settles its jobs and re-runs the module
  run it left in flight, without waiting a TTL;
- with several workers, a surviving one's ``jobs.dead_owner_sweep`` tick settles
  the dead worker's jobs once its heartbeat is a TTL old, and the module run is
  released (failed, so the user can run it again) instead of spinning forever.

Assertions are on database state; the waits only bound how long a test may take.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from ._db import PgDatabase
from ._proxy import FlakyProxy
from .harness import Cluster, FakeS3, Instance, TestIdP, wait_until

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"
_MODULE = "block_mod"
_WORKER_LOST = "Worker terminated before job completed."

_MANIFEST = f"""\
id: {_MODULE}
name: Blocking precompute
version: 0.1.0
category: foundation
description: Test fixture - its precompute blocks while the BLOCK_MARKER file exists.
license: MIT
consumes:
  - log.imported
dependencies:
  python:
    isolation: in_process
"""

_SOURCE = """\
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from mate.sdk import Module, ModuleContext, job, on_event


class BlockModule(Module):
    id = "block_mod"

    @on_event("log.imported")
    @job(title="Blocking precompute")
    async def precompute(self, ctx: ModuleContext, payload: dict) -> None:
        # Blocks for good while the marker exists: the process is killed under it.
        if Path(os.environ["BLOCK_MARKER"]).exists():
            await asyncio.Event().wait()
"""


def _install_module(cluster: Cluster) -> None:
    root = cluster.modules_dir / _MODULE
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(_MANIFEST)
    (root / "module.py").write_text(_SOURCE)


async def _import_log(inst: Instance, token: str) -> str:
    async with inst.client(token) as c:
        with _FIXTURE.open("rb") as fh:
            resp = await c.post(
                "/api/v1/event-logs", files={"file": ("sample.xes", fh, "application/xml")}
            )
        assert resp.status_code == 202, resp.text
        log_id = str(resp.json()["log_id"])

        async def ready() -> bool:
            r = await c.get(f"/api/v1/event-logs/{log_id}")
            assert r.json()["status"] != "failed", r.text
            return r.json()["status"] == "ready"

        await wait_until(ready, timeout_s=60, what="the import")
    return log_id


async def _start_blocked_run(
    db: PgDatabase, inst: Instance, token: str, user: str, log_id: str
) -> str:
    """Own the module, ask for its run, wait until a worker runs the job; its id."""
    await db.execute(
        "INSERT INTO module_installs (user_id, module_id, source, installed_at) "
        "VALUES ($1, $2, 'test', now()) ON CONFLICT DO NOTHING",
        user,
        _MODULE,
    )
    async with inst.client(token) as c:
        resp = await c.post(f"/api/v1/event-logs/{log_id}/module-runs/{_MODULE}")
    assert resp.status_code == 200, resp.text
    [state] = [s for s in resp.json() if s["module_id"] == _MODULE]
    job_id = str(state["job_id"])

    async def running() -> bool:
        return await db.fetchval("SELECT status FROM jobs WHERE id = $1", job_id) == "running"

    await wait_until(running, timeout_s=30, what="the module job to run")
    return job_id


async def _job(db: PgDatabase, job_id: str) -> Any:
    [row] = await db.fetch("SELECT status, error, worker_id FROM jobs WHERE id = $1", job_id)
    return row


async def _run(db: PgDatabase, log_id: str) -> Any:
    [row] = await db.fetch(
        "SELECT status, job_id, error FROM log_module_runs WHERE log_id = $1 AND module_id = $2",
        log_id,
        _MODULE,
    )
    return row


def _dump(c: Cluster) -> None:
    for inst in c.instances:
        print(f"\n--- {inst.name} ({inst.instance_id}) log ---\n{inst.logs(tail=400)}")


async def test_all_role_restarted_after_sigkill_settles_its_predecessors_jobs_at_boot(
    pg_db: PgDatabase, pg_proxy: FlakyProxy, idp: TestIdP, tmp_path: Path
) -> None:
    """The compose deploy: one ``all`` process on Postgres, SIGKILLed with a module
    job running and back within the lease TTL (90 s). Its predecessor's heartbeat
    is still fresh, but the same pod cannot run two processes: the new one retires
    that row at boot, the job fails as worker-lost, and the boot reconcile re-runs
    the module run, which now completes (the marker is gone). The container id
    changed with the restart; the pod name did not."""
    marker = tmp_path / "block-precompute"
    # A recreated container: a new HOSTNAME (container id), the same POD_NAME
    # (docker-compose.yml pins it; the harness keeps it per instance name).
    env = {"BLOCK_MARKER": str(marker), "HOSTNAME": "container-1"}
    c = Cluster(pg_db, tmp_path, idp=idp, proxy=pg_proxy)
    _install_module(c)
    try:
        a = await c.start("a", env=env)
        user = str(uuid.uuid4())
        token = c.token(user)
        log_id = await _import_log(a, token)
        marker.touch()
        job_id = await _start_blocked_run(pg_db, a, token, user, log_id)
        assert (await _job(pg_db, job_id))["worker_id"] == "a-0"

        a.sigkill()
        await a.wait_exit(10)
        marker.unlink()
        await c.restart(a, keep_data=True, env={**env, "HOSTNAME": "container-2"})

        async def settled() -> bool:
            return (await _run(pg_db, log_id))["status"] == "ready"

        # Well inside the 90 s TTL: only the same-pod boot rule can settle it this soon.
        await wait_until(settled, timeout_s=45, what="the module run to be re-run and ready")
        old = await _job(pg_db, job_id)
        assert (old["status"], old["error"], old["worker_id"]) == ("failed", _WORKER_LOST, None)
        run = await _run(pg_db, log_id)
        assert run["job_id"] != job_id
        assert (await _job(pg_db, run["job_id"]))["status"] == "completed"
        workers = {r["id"] for r in await pg_db.fetch("SELECT id FROM job_workers")}
        assert workers == {"a-1"}
    except BaseException:
        _dump(c)
        raise
    finally:
        await c.stop_all()


async def test_surviving_worker_settles_a_sigkilled_workers_jobs_after_the_ttl(
    pg_db: PgDatabase, pg_proxy: FlakyProxy, idp: TestIdP, fake_s3: FakeS3, tmp_path: Path
) -> None:
    """Two workers and an api pod. The worker running a module job is SIGKILLed;
    once its heartbeat is a lease TTL old the other worker's dead-owner sweep fails
    the job as worker-lost, and the run is settled ``failed`` from the job event,
    so the module page stops spinning and offers Retry."""
    marker = tmp_path / "block-precompute"
    shared = tmp_path / "shared-data"
    shared.mkdir()
    env = {
        "BUS_BACKEND": "postgres",
        "DATA_DIR": str(shared),
        "BLOCK_MARKER": str(marker),
        "JOB_LEASE_TTL_SECONDS": "30",
        "JOB_HEARTBEAT_SECONDS": "5",
        "JOB_REAPER_SECONDS": "5",
        "TICK_POLL_S": "1",
    }
    c = Cluster(pg_db, tmp_path, idp=idp, proxy=pg_proxy, s3=fake_s3)
    _install_module(c)
    try:
        w1 = await c.start("w1", role="worker", env=env)
        api = await c.start("api", role="api", env=env)
        user = str(uuid.uuid4())
        token = c.token(user)
        log_id = await _import_log(api, token)
        marker.touch()
        job_id = await _start_blocked_run(pg_db, api, token, user, log_id)
        assert (await _job(pg_db, job_id))["worker_id"] == w1.instance_id

        w2 = await c.start("w2", role="worker", env=env)
        w1.sigkill()
        await w1.wait_exit(10)

        async def released() -> bool:
            return (await _run(pg_db, log_id))["status"] == "failed"

        await wait_until(released, timeout_s=120, what="the dead worker's run to be settled")
        old = await _job(pg_db, job_id)
        assert (old["status"], old["error"]) == ("failed", _WORKER_LOST)
        run = await _run(pg_db, log_id)
        assert run["job_id"] == job_id and run["error"] == _WORKER_LOST
        # The sweep ran on the survivor: w1 is dead, the api role never sweeps.
        owner = await pg_db.fetchval(
            "SELECT last_owner FROM scheduler_ticks WHERE name = 'jobs.dead_owner_sweep'"
        )
        assert owner == w2.instance_id
        async with api.client(token) as ca:
            [state] = [
                s
                for s in (await ca.get(f"/api/v1/event-logs/{log_id}/module-runs")).json()
                if s["module_id"] == _MODULE
            ]
        assert state["status"] == "failed"
    except BaseException:
        _dump(c)
        raise
    finally:
        await c.stop_all()
