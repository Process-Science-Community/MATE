"""MATE_ROLE split of the job runtime across real processes (02-jobs §3.1, step J3).

An api pod enqueues, a worker pod claims and runs; the job's events, published on
the worker, reach the api pod's SSE stream through the Postgres bus. Real
`mate-api` processes on one Postgres (`harness.py`), S3 storage as api/worker
roles require.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

from ._db import PgDatabase
from ._proxy import FlakyProxy
from .harness import Cluster, FakeS3, Instance, TestIdP, wait_until

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"


async def _job_frames(
    api: Instance, token: str, upload: Any, *, timeout_s: float = 60
) -> tuple[str, list[dict[str, Any]]]:
    """Open the api pod's `/api/v1/events`, then run ``upload`` (returns the job id);
    collect the stream's `job.*` frames of that job until its `job.completed`."""
    frames: list[dict[str, Any]] = []
    job_id: dict[str, str] = {}
    subscribed = asyncio.Event()

    async def read() -> None:
        async with api.client(token) as c, c.stream("GET", "/api/v1/events") as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line.startswith("event: hello"):
                    subscribed.set()
                if not line.startswith("data: "):
                    continue
                data = json.loads(line.removeprefix("data: "))
                topic = data.get("topic", "")
                if not topic.startswith("job.") or data["payload"].get("id") != job_id.get("id"):
                    continue
                frames.append(data)
                if topic == "job.completed":
                    return

    reader = asyncio.create_task(read())
    try:
        await asyncio.wait_for(subscribed.wait(), timeout=30)
        job_id["id"] = await upload()
        await asyncio.wait_for(reader, timeout=timeout_s)
    finally:
        reader.cancel()
    return job_id["id"], frames


async def test_api_pods_job_runs_once_on_a_worker_and_its_events_reach_the_api_sse(
    pg_db: PgDatabase, pg_proxy: FlakyProxy, idp: TestIdP, fake_s3: FakeS3, tmp_path: Path
) -> None:
    """The upload lands on the api pod, which only enqueues; the worker claims the
    import (attempt 1, its worker id), runs it once, and the api pod's SSE stream
    sees `job.queued` -> `job.started` (on the worker) -> `job.completed`.

    Both pods share DATA_DIR: the import still reads its original from the upload's
    local path (originals move to S3 with 04 S8 / 02 J12)."""
    shared = tmp_path / "shared-data"
    shared.mkdir()
    env = {"BUS_BACKEND": "postgres", "DATA_DIR": str(shared)}
    c = Cluster(pg_db, tmp_path, idp=idp, proxy=pg_proxy, s3=fake_s3)
    try:
        worker = await c.start("w", role="worker", env=env)
        api = await c.start("a", role="api", env=env)
        user = str(uuid.uuid4())
        token = c.token(user)

        async def upload() -> str:
            async with api.client(token) as ca:
                with _FIXTURE.open("rb") as fh:
                    resp = await ca.post(
                        "/api/v1/event-logs",
                        files={"file": ("sample.xes", fh, "application/xml")},
                    )
            assert resp.status_code == 202, resp.text
            return str(resp.json()["job_id"])

        job_id, frames = await _job_frames(api, token, upload)

        assert all(f["payload"]["user_id"] == user for f in frames)
        lifecycle = [f for f in frames if f["topic"] != "job.progress"]
        assert [f["topic"] for f in lifecycle] == ["job.queued", "job.started", "job.completed"]
        started = lifecycle[1]["payload"]
        assert (started["worker_id"], started["attempt"]) == (worker.instance_id, 1)
        [row] = await pg_db.fetch(
            "SELECT status, worker_id, attempt FROM jobs WHERE id = $1", job_id
        )
        assert (row["status"], row["worker_id"], row["attempt"]) == (
            "completed",
            worker.instance_id,
            1,
        )
        # Only the worker registered as a claimer; the api pod never did.
        workers = {r["id"] for r in await pg_db.fetch("SELECT id FROM job_workers")}
        assert workers == {worker.instance_id}

        async def logged() -> bool:
            return "job_runtime.claiming" in worker.logs(tail=10_000)

        await wait_until(logged, timeout_s=10, what="the worker's claiming log line")
        assert "job_runtime.claiming" not in api.logs(tail=10_000)
    except BaseException:
        for inst in c.instances:
            print(f"\n--- {inst.name} ({inst.instance_id}) log ---\n{inst.logs()}")
        raise
    finally:
        await c.stop_all()
