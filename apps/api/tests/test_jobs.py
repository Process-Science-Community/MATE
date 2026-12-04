from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

pytestmark = pytest.mark.pg_parity

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.asyncio
async def test_bus_schema_enforcement() -> None:
    """Topics with a registered Pydantic schema must reject malformed
    payloads at publish time (§5.7a). Topics without a schema pass through
    untouched so platform-emitted `job.*` events don't have to round-trip.
    """
    from pydantic import BaseModel

    from mate.api.events.bus import EventBus, EventSchemaError

    class KpiPayload(BaseModel):
        log_id: str
        rate: float

    bus = EventBus()
    bus.register_schema("kpi.computed", KpiPayload)

    # Valid - passes through and gets re-normalised by Pydantic.
    await bus.publish("kpi.computed", {"log_id": "abc", "rate": 1.5})

    # Missing required field - clear error at the publish site.
    with pytest.raises(EventSchemaError):
        await bus.publish("kpi.computed", {"log_id": "abc"})

    # Wrong type - same outcome.
    with pytest.raises(EventSchemaError):
        await bus.publish("kpi.computed", {"log_id": "abc", "rate": "fast"})

    # Untyped topic - bus stays out of the way.
    await bus.publish("anything.goes", {"whatever": 1})

    # Re-registering with a different model is a hard error.
    class Other(BaseModel):
        x: int

    with pytest.raises(EventSchemaError, match="already has a schema"):
        bus.register_schema("kpi.computed", Other)


@pytest.mark.asyncio
async def test_runtime_run_in_process_uses_worker_pid() -> None:
    """`JobRuntime.run_in_process` must execute the callable in a different
    process so GIL-bound work parallelises (§8.3). We compare PIDs as the
    direct evidence - `os.getpid` is picklable and returns the worker's PID
    when run inside the executor.
    """
    from mate.api.jobs.runtime import JobRuntime

    rt = JobRuntime()
    try:
        worker_pid = await rt.run_in_process(os.getpid)
        assert worker_pid != os.getpid()
        # Each call is its own short-lived, killable process now (no warm pool), so
        # the second call runs in a *different* child - we only assert it's off the
        # main process; a distinct pid is expected, not required.
        again = await rt.run_in_process(os.getpid)
        assert again != os.getpid()
        # kwargs path: max(a, b, key=...) is awkward to pickle; use a simple
        # picklable case to confirm kwargs route through.
        rounded = await rt.run_in_process(round, 1.55555, ndigits=2)
        assert rounded == 1.56
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_job_execution_timeout_reaps_hung_job() -> None:
    """A handler that runs past `job_execution_timeout_seconds` is force-stopped
    by the wall-clock reaper, recorded as a failed-timeout (not a user cancel),
    and its worker slot is freed - the slot leak behind cross-user starvation
    (one user's wedged precompute draining the shared pool). A handler that
    finishes within budget is never reaped.
    """
    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    from .conftest import TEST_USER_ID

    settings = get_settings().model_copy(
        update={"job_execution_timeout_seconds": 1, "worker_concurrency": 1}
    )
    rt = JobRuntime(settings=settings, bus=EventBus())

    async def hang(_handle: object) -> None:
        await asyncio.sleep(30)  # no cancel poll - only the reaper can stop it

    async def quick(_handle: object) -> None:
        return None

    rt.register("test.hang", hang)
    rt.register("test.quick", quick)
    sm = get_sessionmaker()

    async def _status(job_id: str) -> tuple[str, str | None]:
        async with sm() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            return job.status, job.error

    try:
        await rt.start()
        # worker_concurrency=1 → quick runs (and finishes) first, then hang.
        quick_id = await rt.submit(
            type_="test.quick", user_id=TEST_USER_ID, title="quick", payload={}
        )
        hang_id = await rt.submit(type_="test.hang", user_id=TEST_USER_ID, title="hang", payload={})

        quick_status = "queued"
        for _ in range(40):  # ≤2s: well inside the 1s budget, untouched by reaper
            quick_status, _ = await _status(quick_id)
            if quick_status == "completed":
                break
            await asyncio.sleep(0.05)
        assert quick_status == "completed"

        hang_status, hang_err = "running", None
        for _ in range(60):  # ≤6s: reaper fires at ~1s, then records the outcome
            hang_status, hang_err = await _status(hang_id)
            if hang_status in {"failed", "cancelled", "completed"}:
                break
            await asyncio.sleep(0.1)
        assert hang_status == "failed"
        assert hang_err is not None and "timeout" in hang_err.lower()

        # Slot freed - the whole point: a wedged job can't hold a worker forever.
        assert (await rt.live_stats())["running"] == 0
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_reaper_sigkills_offloaded_process() -> None:
    """The wall-clock reaper must actually *kill* a runaway `ctx.run_in_process`
    offload, not just flip the DB row. An offloaded computation runs in a separate
    process that never sees the cooperative token or the asyncio task-cancel, so
    before the kill wiring it ran to natural completion long past its deadline (the
    53-min-on-a-30-min-timeout symptom). Assert the child is SIGKILLed and gone.
    """
    import time

    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    from .conftest import TEST_USER_ID

    settings = get_settings().model_copy(
        update={"job_execution_timeout_seconds": 1, "worker_concurrency": 1}
    )
    rt = JobRuntime(settings=settings, bus=EventBus())

    async def offloaded_hang(_handle: object) -> None:
        # `time.sleep` is a stdlib (picklable, child-importable) stand-in for a long
        # pm4py mining call: it runs in a child the cooperative token can't reach,
        # so only a kill stops it. 300s >> the 1s timeout.
        await rt.run_in_process(time.sleep, 300)

    rt.register("test.offload_hang", offloaded_hang)
    sm = get_sessionmaker()

    async def _status(job_id: str) -> tuple[str, str | None]:
        async with sm() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            return job.status, job.error

    try:
        await rt.start()
        job_id = await rt.submit(
            type_="test.offload_hang", user_id=TEST_USER_ID, title="offload", payload={}
        )

        import os

        from mate.api.jobs.supervisor import get_child_supervisor

        def _pid_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True

        # Grab the offload child's pid the supervisor registered for this job,
        # while it's running.
        pid: int | None = None
        for _ in range(100):  # ≤5s (covers spawn/forkserver child startup)
            for h in get_child_supervisor().snapshot():
                if h.job_id == job_id and h.kind == "offload":
                    pid = h.pid
                    break
            if pid is not None:
                break
            await asyncio.sleep(0.05)
        assert pid is not None, "offload child was never registered with the supervisor"
        assert _pid_alive(pid)

        # Reaper fires at ~1s → job recorded as a failed-timeout (not a user cancel).
        status, err = "running", None
        for _ in range(60):  # ≤6s
            status, err = await _status(job_id)
            if status in {"failed", "cancelled", "completed"}:
                break
            await asyncio.sleep(0.1)
        assert status == "failed"
        assert err is not None and "timeout" in err.lower()

        # The fix: the offloaded OS process is actually dead - SIGKILLed by the
        # reaper through the supervisor and reaped, not left burning a core to
        # completion (it was a 300s sleep; it cannot have finished in this window).
        for _ in range(40):  # ≤2s for the host-side join/reap to settle
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid)
        assert (await rt.live_stats())["running"] == 0
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_per_user_offload_cap_bounds_concurrency() -> None:
    """`max_offloads_per_user` caps how many offloads one tenant runs at once,
    below the global pool size - so a single user's burst of heavy mining can't
    hold every offload slot and starve other tenants (the multi-tenant fix). With
    the knob at 0 the per-user cap defaults to the pool size (no bite).
    """
    from mate.api.config import get_settings
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import _CURRENT_JOB, _CURRENT_USER, JobRuntime

    settings = get_settings().model_copy(
        update={"module_process_pool_size": 4, "max_offloads_per_user": 2}
    )
    rt = JobRuntime(settings=settings, bus=EventBus())
    assert rt._offload_limits() == (4, 2)  # (global, per-user)

    live = 0
    peak = 0
    release = asyncio.Event()

    async def fake_spawn(
        _job_id: object, _offload: object, _fn: object, _args: object, _kwargs: object
    ) -> None:
        # Stand in for the real per-call process so the test is deterministic and
        # spawns nothing; it just holds the admitted slot until released.
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        try:
            await release.wait()
        finally:
            live -= 1

    rt._spawn_offload = fake_spawn  # type: ignore[method-assign]

    async def one_offload() -> None:
        jtok = _CURRENT_JOB.set("job-A")
        utok = _CURRENT_USER.set("user-A")  # all five charge the same tenant
        try:
            await rt.run_offloaded(None, os.getpid)
        finally:
            _CURRENT_JOB.reset(jtok)
            _CURRENT_USER.reset(utok)

    tasks = [asyncio.create_task(one_offload()) for _ in range(5)]
    try:
        for _ in range(50):  # let admission settle
            await asyncio.sleep(0.01)
            if live >= 2:
                break
        await asyncio.sleep(0.1)  # give any wrongly-admitted extra a chance to show
        assert peak == 2  # never more than the per-user cap, though global=4, tasks=5
        assert live == 2
    finally:
        release.set()
        await asyncio.gather(*tasks)

    # Knob at 0 (default) → per-user cap equals the global pool: no bite single-tenant.
    open_rt = JobRuntime(
        settings=get_settings().model_copy(update={"module_process_pool_size": 3}),
        bus=EventBus(),
    )
    assert open_rt._offload_limits() == (3, 3)


@pytest.mark.asyncio
async def test_submit_then_claim_runs_on_sqlite() -> None:
    """In the single-process role (`all`, lite and tests) a submitted job goes
    through the DB queue: it is claimed by this process under a lease, run once,
    and every lifecycle event carries the owner's `user_id`. The same test runs on
    Postgres in the pg lane."""
    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job, JobWorker
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobHandle, JobRuntime

    from .conftest import TEST_USER_ID

    bus = EventBus()
    rt = JobRuntime(settings=get_settings(), bus=bus)
    ran: list[tuple[str, int]] = []

    async def handler(handle: JobHandle) -> None:
        ran.append((handle.id, handle.attempt))

    rt.register("test.claim_sqlite", handler)
    sm = get_sessionmaker()
    try:
        await rt.start()
        async with sm() as session:
            assert await session.get(JobWorker, rt.worker_id) is not None
        async with bus.subscribe(("job.*",)) as events:
            job_id = await rt.submit(
                type_="test.claim_sqlite",
                user_id=TEST_USER_ID,
                title="t",
                payload={"log_id": "log-x"},
            )
            seen: list[tuple[str, dict]] = []
            while not seen or seen[-1][0] != "job.completed":
                env = await asyncio.wait_for(events.queue.get(), timeout=10)
                seen.append((env.topic, env.payload))
        assert [t for t, _ in seen] == ["job.queued", "job.started", "job.completed"]
        assert all(p["user_id"] == TEST_USER_ID for _, p in seen)
        assert seen[1][1]["attempt"] == 1 and seen[1][1]["worker_id"] == rt.worker_id
        assert ran == [(job_id, 1)]
        async with sm() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert (job.status, job.worker_id, job.attempt, job.log_id) == (
                "completed",
                rt.worker_id,
                1,
                "log-x",
            )
            assert job.started_at is not None and job.finished_at is not None
    finally:
        await rt.stop()
    async with sm() as session:
        assert await session.get(JobWorker, rt.worker_id) is None  # deregistered on stop
        await session.execute(delete(Job).where(Job.type == "test.claim_sqlite"))
        await session.commit()


@pytest.mark.asyncio
async def test_progress_db_error_does_not_fail_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Progress persistence is best-effort: a DB error writing the progress row (a
    failover) is logged, the bus tick still goes out, and the job completes. It used
    to raise into the handler and fail a long import or precompute."""
    from sqlalchemy.exc import OperationalError

    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events.bus import EventBus
    from mate.api.jobs import queue
    from mate.api.jobs.runtime import JobHandle, JobRuntime

    from .conftest import TEST_USER_ID

    real_fenced_update = queue.fenced_update

    async def failing_progress_write(session: object, **kw: object) -> bool:
        if "progress_current" in kw:  # the progress row; terminal writes go through
            raise OperationalError("UPDATE jobs", {}, Exception("server closed the connection"))
        return await real_fenced_update(session, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(queue, "fenced_update", failing_progress_write)
    bus = EventBus()
    rt = JobRuntime(settings=get_settings(), bus=bus)

    async def handler(handle: JobHandle) -> None:
        await handle.progress(5, 10, force=True)

    rt.register("test.progress_db_error", handler)
    sm = get_sessionmaker()
    try:
        await rt.start()
        async with bus.subscribe(("job.*",)) as events:
            job_id = await rt.submit(
                type_="test.progress_db_error", user_id=TEST_USER_ID, title="t", payload={}
            )
            topics: list[str] = []
            while not topics or topics[-1] not in ("job.completed", "job.failed"):
                topics.append((await asyncio.wait_for(events.queue.get(), timeout=10)).topic)
        assert topics == ["job.queued", "job.started", "job.progress", "job.completed"]
        async with sm() as session:
            job = await session.get(Job, job_id)
            assert job is not None and (job.status, job.error) == ("completed", None)
    finally:
        await rt.stop()
        async with sm() as session:
            await session.execute(delete(Job).where(Job.type == "test.progress_db_error"))
            await session.commit()


async def _wait(
    client: AsyncClient, log_id: str, target: str = "ready", timeout: float = 5.0
) -> dict:
    deadline = asyncio.get_event_loop().time() + timeout
    last: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/api/v1/event-logs/{log_id}")
        last = resp.json()
        if last["status"] == target:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"Did not reach {target!r} in {timeout}s - last: {last}")


@pytest.mark.asyncio
async def test_jobs_list_filters(client: AsyncClient) -> None:
    with (FIXTURES / "sample.xes").open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xes", f, "application/xml")},
        )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    listing = await client.get("/api/v1/jobs", params={"type": "event_log.import"})
    assert listing.status_code == 200
    rows = listing.json()
    assert any(r["id"] == job_id for r in rows)
    for r in rows:
        assert r["type"] == "event_log.import"

    # The log turns `ready` inside the import handler; the job row is marked
    # completed only after the handler returns, so wait for the job itself.
    deadline = asyncio.get_event_loop().time() + 30
    while (await client.get(f"/api/v1/jobs/{job_id}")).json()["status"] != "completed":
        assert asyncio.get_event_loop().time() < deadline, "import job never completed"
        await asyncio.sleep(0.05)
    # Newer completed jobs (precomputes, other tests in this worker) may exist:
    # combine the filters so the import job is in the page by construction.
    finished = await client.get(
        "/api/v1/jobs", params={"status": "completed", "type": "event_log.import", "limit": 100}
    )
    assert finished.status_code == 200
    rows = finished.json()
    assert any(r["id"] == job_id for r in rows)
    assert all(r["status"] == "completed" and r["type"] == "event_log.import" for r in rows)


@pytest.mark.asyncio
async def test_retry_only_failed(client: AsyncClient) -> None:
    with (FIXTURES / "sample.xes").open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xes", f, "application/xml")},
        )
    job_id = resp.json()["job_id"]
    await _wait(client, resp.json()["log_id"], target="ready")

    rejected = await client.post(f"/api/v1/jobs/{job_id}/retry")
    assert rejected.status_code == 409


@pytest.mark.asyncio
async def test_cancel_unknown_job_404(client: AsyncClient) -> None:
    # Cancel enforces ownership first (get_owned_job), so an unknown/not-yours
    # job id is 404 - like get/retry. 409 is reserved for "exists but finished".
    resp = await client.post("/api/v1/jobs/00000000-0000-0000-0000-000000000000/cancel")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_pause_state_is_readable_and_every_pause_is_announced(client: AsyncClient) -> None:
    """The pause persists, so a reloaded drawer reads it from `GET /jobs/queue`; a
    repeated pause/resume is idempotent and still announced, so a client that
    missed the first event (another tab, a reload) catches up from the second."""
    from mate.api.events import get_event_bus

    async def paused() -> bool:
        resp = await client.get("/api/v1/jobs/queue")
        assert resp.status_code == 200
        return bool(resp.json()["paused"])

    assert await paused() is False
    async with get_event_bus().subscribe(("job.queue.*",)) as events:
        for _ in range(2):
            assert (await client.post("/api/v1/jobs/queue/pause")).status_code == 204
            assert await paused() is True
        for _ in range(2):
            assert (await client.post("/api/v1/jobs/queue/resume")).status_code == 204
            assert await paused() is False
        topics: list[str] = []
        while not events.queue.empty():
            topics.append(events.queue.get_nowait().topic)
    assert topics == ["job.queue.paused"] * 2 + ["job.queue.resumed"] * 2


@pytest.mark.asyncio
async def test_sse_events_receives_job_lifecycle(client: AsyncClient) -> None:
    """The platform SSE stream relays a job's queued/started/completed lifecycle.

    The stream is SSE, not WebSocket: the prod proxy chain drops WS upgrades, so
    a handshake reaches the API as a plain GET and 404s. httpx's ASGITransport
    buffers the whole response and so can't read an open-ended stream, so we
    drive the route's streaming generator directly while a real import publishes
    `job.*` events onto the bus.
    """
    from mate.api.auth.dependencies import CurrentUser
    from mate.api.routes.events_sse import stream_events

    from .conftest import TEST_USER_EMAIL, TEST_USER_ID

    user = CurrentUser(
        id=TEST_USER_ID,
        email=TEST_USER_EMAIL,
        preferred_username="test",
        name="Test User",
        roles=("user",),
    )
    resp = await stream_events(user=user, topic=["job.*"])
    received: list[dict] = []
    subscribed = asyncio.Event()

    async def _collect() -> None:
        buf = ""
        async for chunk in resp.body_iterator:
            buf += chunk if isinstance(chunk, str) else bytes(chunk).decode()
            while "\n\n" in buf:
                frame, buf = buf.split("\n\n", 1)
                lines = frame.split("\n")
                if any(line.startswith("event: hello") for line in lines):
                    subscribed.set()  # the stream is live: publishes from now on arrive
                    continue
                for line in lines:
                    if not line.startswith("data:"):  # skip `: ping`, `id:` lines
                        continue
                    msg = json.loads(line[5:].lstrip(" "))
                    received.append(msg)
                    if msg["topic"] == "job.completed":
                        return

    async def _kick() -> None:
        await subscribed.wait()
        with (FIXTURES / "sample.xes").open("rb") as f:
            await client.post(
                "/api/v1/event-logs",
                files={"file": ("sample.xes", f, "application/xml")},
            )

    try:
        await asyncio.wait_for(asyncio.gather(_collect(), _kick()), timeout=15)
    finally:
        await resp.body_iterator.aclose()

    topics = [m["topic"] for m in received]
    assert "job.queued" in topics
    assert "job.started" in topics
    assert "job.completed" in topics


@pytest.mark.asyncio
async def test_interrupted_precompute_resumes_on_restart() -> None:
    """A precompute job killed mid-run (or left queued) by a restart must re-run
    on the next boot, not strand with an empty result cache.

    Regression: importing a log locally with `make dev` (`uvicorn --reload`), the
    *slow* modules (cv4cdd ~70s, complexity-over-time) were still running when a
    reload restarted the API. The boot reconcile marked them `failed` and stranded
    the queued ones, so nothing ever wrote their output - the dock showed the jobs
    but their panels were empty, i.e. they "did nothing". Precompute jobs are
    idempotent and re-runnable from their persisted row, so an interrupted one is
    reset to `queued` and re-enqueued instead.
    """
    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    from .conftest import TEST_USER_ID

    rt = JobRuntime(settings=get_settings(), bus=EventBus())
    ran: list[str] = []

    async def precompute(handle: object) -> None:
        ran.append(handle.id)  # type: ignore[attr-defined]

    # Precompute handlers are registered under exactly this type shape by the
    # module loader (`module.<id>.event.<topic>`).
    rt.register("module.demo.event.log_imported", precompute)
    sm = get_sessionmaker()

    async def _status(job_id: str) -> str:
        async with sm() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            return job.status

    def _child(jid: str, status: str, *, parent: str | None) -> Job:
        return Job(
            id=jid,
            user_id=TEST_USER_ID,
            type="module.demo.event.log_imported",
            title="demo precompute",
            module_id="demo",
            parent_job_id=parent,
            payload_json={"log_id": "log-1", "_event_payload": {}},
            status=status,
        )

    # The state a crash-mid-import leaves behind: a completed import job with one
    # child left `running` (slow module killed mid-run) and one still `queued`
    # (never got a worker), plus an unrelated `running` job with no import parent
    # (must fail as before, not resume).
    seeded = ["imp-1", "pc-running", "pc-queued", "other-running"]
    async with sm() as session:
        session.add(
            Job(
                id="imp-1",
                user_id=TEST_USER_ID,
                type="event_log.import",
                title="import",
                payload_json={"log_id": "log-1"},
                status="completed",
            )
        )
        session.add(_child("pc-running", "running", parent="imp-1"))
        session.add(_child("pc-queued", "queued", parent="imp-1"))
        session.add(_child("other-running", "running", parent=None))
        await session.commit()

    try:
        # Settles the dead owner's rows, then claims: no separate resume step - a
        # queued row is in the claim queue whichever process enqueued it.
        await rt.start(claim=False)
        await rt.sweep_at_boot()

        # Killed precompute child → reset to `queued` (resumable), not failed.
        assert await _status("pc-running") == "queued"
        # Unrelated running job (no import parent) → failed as before.
        assert await _status("other-running") == "failed"

        await rt.start_claiming()

        for jid in ("pc-running", "pc-queued"):
            for _ in range(60):  # ≤3s
                if await _status(jid) == "completed":
                    break
                await asyncio.sleep(0.05)
            assert await _status(jid) == "completed", jid
        assert set(ran) == {"pc-running", "pc-queued"}  # both actually re-ran
        assert await _status("other-running") == "failed"  # never resumed
    finally:
        await rt.stop()
        async with sm() as session:
            for jid in seeded:
                row = await session.get(Job, jid)
                if row is not None:
                    await session.delete(row)
            await session.commit()


@pytest.mark.asyncio
async def test_worker_execution_jobs_share_the_offload_caps(tmp_path: Path) -> None:
    """`execution: worker` jobs (JobWorker children, cv4cdd's TensorFlow at ~2.4 GB)
    must wait for the same global + per-user slots as `run_offloaded`. They used
    to be bounded only by the job slots: the reviewer warm-up (5 accounts) ran
    several at once and the 8 GB api container OOM-killed them (Nov 2026).
    Drives the real `ModuleLoader._invoke_handler` and the real caps; only the
    child process is stood in for."""
    from unittest.mock import MagicMock

    from mate.api.config import get_settings
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import _CURRENT_JOB, _CURRENT_USER, JobRuntime
    from mate.api.modules import loader as loader_mod
    from mate.api.modules.loader import ModuleLoader

    rt = JobRuntime(
        settings=get_settings().model_copy(
            update={"module_process_pool_size": 2, "max_offloads_per_user": 1}
        ),
        bus=EventBus(),
    )
    ld = ModuleLoader(modules_dir=tmp_path, bus=MagicMock(), runtime=rt, registry=MagicMock())
    ld._uses_worker_execution = lambda _mid: True  # type: ignore[method-assign]
    ld._offload_meta = lambda _mid: ("folder", "site", "module.py")  # type: ignore[method-assign]

    live, peak = 0, 0
    release = asyncio.Event()

    class _FakeWorker:
        def __init__(self, **_kw: object) -> None:
            pass

        async def run(self, *_a: object) -> str:
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            try:
                await release.wait()
            finally:
                live -= 1
            return "ok"

    original = loader_mod.JobWorker
    loader_mod.JobWorker = _FakeWorker  # type: ignore[misc,assignment]

    async def handler(_ctx: object) -> None:  # never runs in-process here
        raise AssertionError("worker-execution job ran in-process")

    async def one_job(user: str, n: int) -> object:
        ctx = MagicMock(module_id="cv4cdd", _ff_job_id=f"job-{user}-{n}")
        ctx.workdir = str(tmp_path / f"w-{user}-{n}")
        jtok, utok = _CURRENT_JOB.set(f"job-{user}-{n}"), _CURRENT_USER.set(user)
        try:
            return await ld._invoke_handler(handler, ctx)
        finally:
            _CURRENT_JOB.reset(jtok)
            _CURRENT_USER.reset(utok)

    # Five accounts x two jobs, like the reviewer warm-up.
    tasks = [asyncio.create_task(one_job(f"u{u}", n)) for u in range(5) for n in range(2)]
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if live >= 2:
                break
        await asyncio.sleep(0.1)  # give a wrongly admitted extra a chance to show
        assert peak == 2, f"{peak} worker children at once; global cap is 2"
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
        loader_mod.JobWorker = original  # type: ignore[misc]
    assert results == ["ok"] * 10


def test_compose_api_keeps_its_pod_name_and_has_time_to_deregister() -> None:
    """The compose deploy is one `MATE_ROLE=all` api process. A restarted process
    retires its predecessor's job-worker row by pod name (02-jobs §6), so the name
    must survive `docker compose up -d` recreating the container (HOSTNAME, the
    fallback, is the container id), and the stop grace must cover the uvicorn
    drain plus the lifespan phases so a normal recreate deregisters cleanly."""
    import yaml

    from mate.api.config import Settings

    repo = Path(__file__).resolve().parents[3]
    api = yaml.safe_load((repo / "docker-compose.yml").read_text(encoding="utf-8"))["services"][
        "api"
    ]
    pod = api["environment"]["POD_NAME"]
    assert isinstance(pod, str) and pod and "$" not in pod, pod
    grace = api["stop_grace_period"]
    assert isinstance(grace, str) and grace.endswith("s"), grace
    graceful = Settings.model_fields["api_graceful_shutdown_s"].default
    # uvicorn drain + scheduler/usage/unload/runtime phases (6 + 3 + 6 + 6 s boxes).
    assert int(grace[:-1]) >= graceful + 21 + 10, grace
