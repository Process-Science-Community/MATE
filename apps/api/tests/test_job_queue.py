"""The DB claim queue with several runtimes on one database (02-jobs §3.3, step J3).

Each runtime here stands for one process: its own engine (connection pool), worker
id and bus, all real (`JobRuntime`, `jobs.queue`). On the api lane they share the
session SQLite file; on the pg lane a Postgres database, where the claim is
`FOR UPDATE SKIP LOCKED`. The multi-process version (real `mate-api` processes,
api and worker roles) is `pg/test_job_roles_pg.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from mate.api.config import get_settings
from mate.api.db.dialect import db_utcnow
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog, Job, JobWorker, User
from mate.api.events.bus import EventBus
from mate.api.instance import pod_name
from mate.api.jobs import queue
from mate.api.jobs.runtime import JobHandle, JobRuntime

from .conftest import TEST_USER_ID

pytestmark = pytest.mark.pg_parity

Handler = Callable[[JobHandle], Awaitable[None]]


async def _wait(pred: Callable[[], Awaitable[bool]], what: str, timeout_s: float = 30) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not await pred():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def _engine() -> AsyncEngine:
    url = get_settings().database_url
    if url.startswith("sqlite"):
        return create_async_engine(url)
    return create_async_engine(url, pool_size=6, max_overflow=2)


class _Pod:
    """One simulated process: a runtime on its own engine."""

    def __init__(self, name: str, role: str, **settings: Any) -> None:
        self.name = name
        self.engine = _engine()
        self.bus = EventBus()
        cfg = get_settings().model_copy(
            update={
                "role": role,
                "worker_concurrency": 4,
                "job_claim_poll_seconds": 0.2,
                **settings,
            }
        )
        self.rt = JobRuntime(
            cfg,
            bus=self.bus,
            worker_id=f"{name}-{uuid.uuid4().hex[:8]}",
            sessionmaker=async_sessionmaker(self.engine, expire_on_commit=False),
        )

    async def close(self) -> None:
        await self.rt.stop()
        await self.engine.dispose()


@asynccontextmanager
async def _pods(*specs: tuple[str, str]) -> AsyncIterator[list[_Pod]]:
    pods = [_Pod(name, role) for name, role in specs]
    try:
        yield pods
    finally:
        for pod in pods:
            await pod.close()


@pytest.fixture(autouse=True)
async def _app_engine_connected() -> None:
    """Connect the app engine before any runtime writes. Its first SQLite connection
    switches the file to WAL, which cannot happen while another engine holds a write
    lock; when this test ran first in its process that was mid-claim, and failed."""
    async with get_sessionmaker()() as session:
        await session.execute(select(1))


@pytest.fixture
async def job_type() -> AsyncIterator[str]:
    """A job type no other test (or leftover row) uses; its rows are removed after."""
    typ = f"test.queue.{uuid.uuid4().hex[:10]}"
    yield typ
    async with get_sessionmaker()() as session:
        await session.execute(delete(Job).where(Job.type.like(f"{typ}%")))
        await session.commit()


async def _rows(typ: str) -> list[Job]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(Job).where(Job.type == typ))).scalars())


async def _row(job_id: str) -> Job:
    async with get_sessionmaker()() as session:
        job = await session.get(Job, job_id)
    assert job is not None
    return job


async def _submit(rt: JobRuntime, typ: str, user_id: str = TEST_USER_ID) -> str:
    return await rt.submit(type_=typ, user_id=user_id, title=typ, payload={})


@pytest.mark.asyncio
async def test_two_runtimes_never_claim_the_same_job(job_type: str) -> None:
    """200 queued jobs, two runtimes with four claim slots each claiming at once:
    every job runs exactly once, on one of them, with attempt 1. Both runtimes
    are held until each has a job running, so the claims really interleave."""
    n = 200
    runs: Counter[str] = Counter()
    ran_on: dict[str, set[str]] = {"a": set(), "b": set()}
    both = asyncio.Event()

    def handler(name: str) -> Handler:
        async def run(handle: JobHandle) -> None:
            runs[handle.id] += 1
            ran_on[name].add(handle.id)
            if ran_on["a"] and ran_on["b"]:
                both.set()
            await asyncio.wait_for(both.wait(), timeout=30)

        return run

    async with _pods(("a", "worker"), ("b", "worker")) as (a, b):
        a.rt.register(job_type, handler("a"))
        b.rt.register(job_type, handler("b"))
        await a.rt.start(claim=False)
        await b.rt.start(claim=False)
        ids = [await _submit(a.rt, job_type) for _ in range(n)]
        await asyncio.gather(a.rt.start_claiming(), b.rt.start_claiming())

        async def all_done() -> bool:
            return sum(r.status == "completed" for r in await _rows(job_type)) == n

        await _wait(all_done, f"{n} jobs to complete", timeout_s=120)

        assert sorted(runs) == sorted(ids)
        assert set(runs.values()) == {1}, [j for j, c in runs.items() if c > 1]
        assert ran_on["a"] and ran_on["b"]
        assert not ran_on["a"] & ran_on["b"]
        owner = {a.rt.worker_id: ran_on["a"], b.rt.worker_id: ran_on["b"]}
        for row in await _rows(job_type):
            assert row.attempt == 1, row.id
            assert row.id in owner[row.worker_id], row.id


@pytest.mark.asyncio
async def test_worker_skips_types_it_has_no_handler_for(job_type: str) -> None:
    """A worker without a handler for a type never claims it (a rolling deploy with a
    changed module set): it runs the newer job it can handle and leaves the older
    one queued, untouched, for the worker that can."""
    other_type = f"{job_type}.other"
    ran: dict[str, str] = {}

    def handler(name: str) -> Handler:
        async def run(handle: JobHandle) -> None:
            ran[handle.id] = name

        return run

    async with _pods(("api", "api"), ("a", "worker"), ("b", "worker")) as (api, a, b):
        api.rt.register(job_type, handler("api"))
        api.rt.register(other_type, handler("api"))
        a.rt.register(job_type, handler("a"))
        b.rt.register(other_type, handler("b"))
        await api.rt.start()
        older = await _submit(api.rt, other_type)
        newer = await _submit(api.rt, job_type)
        await a.rt.start()

        async def newer_done() -> bool:
            return (await _row(newer)).status == "completed"

        await _wait(newer_done, "a to run the job it handles")
        skipped = await _row(older)
        assert (skipped.status, skipped.attempt, skipped.worker_id) == ("queued", 0, None)

        await b.rt.start()

        async def older_done() -> bool:
            return (await _row(older)).status == "completed"

        await _wait(older_done, "b to run the other type")
        assert ran == {newer: "a", older: "b"}
        assert (await _row(older)).worker_id == b.rt.worker_id
        await _cleanup_type(other_type)


async def _cleanup_type(typ: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(delete(Job).where(Job.type == typ))
        await session.commit()


@pytest.mark.asyncio
async def test_api_role_never_claims(job_type: str) -> None:
    """An api process submits but never claims, even with the handler registered and
    the runtime started; the job waits for a worker and runs there."""
    ran: list[str] = []

    async def run(handle: JobHandle) -> None:
        ran.append(handle.id)

    async with _pods(("api", "api"), ("w", "worker")) as (api, w):
        api.rt.register(job_type, run)
        w.rt.register(job_type, run)
        await api.rt.start()
        job_id = await _submit(api.rt, job_type)
        assert api.rt.worker_id is None
        assert api.rt.concurrency() == 4 and (await api.rt.live_stats())["live_workers"] == 0
        assert (await _row(job_id)).status == "queued"

        await w.rt.start()

        async def done() -> bool:
            return (await _row(job_id)).status == "completed"

        await _wait(done, "the worker to run the api's job")
        assert ran == [job_id]
        row = await _row(job_id)
        assert (row.worker_id, row.attempt) == (w.rt.worker_id, 1)
        async with get_sessionmaker()() as session:
            workers = set((await session.execute(select(JobWorker.id))).scalars())
        assert w.rt.worker_id in workers
        assert not any(wid.startswith("api-") for wid in workers)


@pytest.mark.asyncio
async def test_booting_a_second_runtime_leaves_the_first_ones_running_jobs_alone(
    job_type: str,
) -> None:
    """A booting claiming process settles only rows whose owner is gone. The job
    another live worker is running stays `running` under that worker and finishes
    there; a row left by an owner with no worker row is failed (or requeued when
    resumable). The deleted boot reconcile failed every `running` row cluster-wide."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def blocking(handle: JobHandle) -> None:
        started.set()
        await asyncio.wait_for(release.wait(), timeout=30)

    async with _pods(("a", "worker"), ("b", "worker")) as (a, b):
        a.rt.register(job_type, blocking)
        b.rt.register(job_type, blocking)
        await a.rt.start()
        live = await _submit(a.rt, job_type)
        await asyncio.wait_for(started.wait(), timeout=30)

        dead_owner = f"gone-{uuid.uuid4().hex[:8]}"
        orphan, resumable = str(uuid.uuid4()), str(uuid.uuid4())
        async with get_sessionmaker()() as session:
            for jid, can_resume in ((orphan, False), (resumable, True)):
                session.add(
                    Job(
                        id=jid,
                        user_id=TEST_USER_ID,
                        type=f"{job_type}.unhandled",
                        title="left by a dead worker",
                        payload_json={},
                        status="running",
                        worker_id=dead_owner,
                        attempt=1,
                        max_attempts=3,
                        resumable=can_resume,
                    )
                )
            await session.commit()

        await b.rt.start()

        mine = await _row(live)
        assert (mine.status, mine.worker_id, mine.attempt) == ("running", a.rt.worker_id, 1)
        assert ((await _row(orphan)).status, (await _row(orphan)).error) == (
            "failed",
            "Worker terminated before job completed.",
        )
        assert (await _row(resumable)).status == "queued"

        release.set()

        async def done() -> bool:
            return (await _row(live)).status == "completed"

        await _wait(done, "a's job to finish on a")
        assert (await _row(live)).worker_id == a.rt.worker_id
        await _cleanup_type(f"{job_type}.unhandled")


@pytest.mark.asyncio
async def test_terminal_write_of_a_taken_over_job_is_fenced(job_type: str) -> None:
    """Once another worker owns the row (a later attempt), the first owner's terminal
    write matches nothing: the row keeps the new owner's state and the first owner
    publishes no `job.completed`."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def run(handle: JobHandle) -> None:
        started.set()
        await asyncio.wait_for(release.wait(), timeout=30)

    async with _pods(("a", "worker")) as (a,):
        a.rt.register(job_type, run)
        await a.rt.start()
        async with a.bus.subscribe(("job.*",)) as events:
            job_id = await _submit(a.rt, job_type)
            await asyncio.wait_for(started.wait(), timeout=30)
            async with get_sessionmaker()() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id)
                    .values(worker_id="someone-else", attempt=Job.attempt + 1)
                )
                await session.commit()
            release.set()

            async def handler_gone() -> bool:
                return job_id not in a.rt._running_tasks  # pyright: ignore[reportPrivateUsage]

            await _wait(handler_gone, "the handler to return")
            topics: list[str] = []
            while not events.queue.empty():
                topics.append(events.queue.get_nowait().topic)
        row = await _row(job_id)
        assert (row.status, row.worker_id, row.attempt) == ("running", "someone-else", 2)
        assert "job.started" in topics and "job.completed" not in topics


@pytest.mark.asyncio
async def test_cancel_from_api_runtime_stops_job_running_on_worker(job_type: str) -> None:
    """Cancel on a process that does not run the job flags the row; the owner picks
    the request up on its heartbeat, stops the handler and records `cancelled`."""
    started = asyncio.Event()

    async def run(handle: JobHandle) -> None:
        started.set()
        while True:
            await handle.progress(1)  # the cooperative poll point
            await asyncio.sleep(0.02)

    pods = [_Pod("api", "api"), _Pod("w", "worker", job_heartbeat_seconds=2)]
    api, w = pods
    try:
        api.rt.register(job_type, run)
        w.rt.register(job_type, run)
        await api.rt.start()
        await w.rt.start()
        job_id = await _submit(api.rt, job_type)
        await asyncio.wait_for(started.wait(), timeout=30)
        assert await api.rt.cancel(job_id) is True
        assert (await _row(job_id)).cancel_mode == "cancel"

        async def cancelled() -> bool:
            return (await _row(job_id)).status == "cancelled"

        await _wait(cancelled, "the worker to apply the cancel", timeout_s=20)
        assert (await _row(job_id)).worker_id == w.rt.worker_id
    finally:
        for pod in pods:
            await pod.close()


@pytest.mark.asyncio
async def test_paused_user_jobs_are_not_claimed_and_resume_claims_them(job_type: str) -> None:
    """A pause written by one process holds on another: the worker runs a later job
    of another user and leaves the paused user's job queued until resume."""
    other_user = str(uuid.uuid4())
    async with get_sessionmaker()() as session:
        session.add(User(id=other_user, email=f"{other_user}@mate.local"))
        await session.commit()
    ran: list[str] = []

    async def run(handle: JobHandle) -> None:
        ran.append(handle.id)

    try:
        async with _pods(("api", "api"), ("w", "worker")) as (api, w):
            api.rt.register(job_type, run)
            w.rt.register(job_type, run)
            await api.rt.start()
            await api.rt.pause_queue(TEST_USER_ID)
            paused_job = await _submit(api.rt, job_type)
            free_job = await _submit(api.rt, job_type, user_id=other_user)
            await w.rt.start()

            async def free_done() -> bool:
                return (await _row(free_job)).status == "completed"

            await _wait(free_done, "the other user's job")
            assert (await _row(paused_job)).status == "queued"

            await api.rt.resume_queue(TEST_USER_ID)

            async def paused_done() -> bool:
                return (await _row(paused_job)).status == "completed"

            await _wait(paused_done, "the resumed user's job")
            assert ran == [free_job, paused_job]
    finally:
        async with get_sessionmaker()() as session:
            await session.execute(delete(Job).where(Job.user_id == other_user))
            await session.execute(delete(User).where(User.id == other_user))
            await session.commit()


def _on_postgres() -> bool:
    return not get_settings().database_url.startswith("sqlite")


async def _seed_worker(worker_id: str, *, pod: str, age_s: float) -> None:
    """A `job_workers` row whose last heartbeat was ``age_s`` ago (DB-clock naive UTC)."""
    async with get_sessionmaker()() as session:
        now = await session.scalar(select(db_utcnow(session)))
        assert now is not None
        at = now - timedelta(seconds=age_s)
        session.add(
            JobWorker(
                id=worker_id,
                pod=pod,
                role="worker",
                started_at=at,
                heartbeat_at=at,
                concurrency=1,
                offload_slots=1,
                job_types=[],
                running_json=[],
            )
        )
        await session.commit()


async def _seed_running(typ: str, owner: str, **fields: Any) -> str:
    job_id = str(uuid.uuid4())
    async with get_sessionmaker()() as session:
        session.add(
            Job(
                id=job_id,
                user_id=TEST_USER_ID,
                type=typ,
                title="seeded",
                payload_json={},
                status="running",
                worker_id=owner,
                **{"attempt": 1, **fields},
            )
        )
        await session.commit()
    return job_id


async def _drop_workers(*ids: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(delete(JobWorker).where(JobWorker.id.in_(ids)))
        await session.commit()


@pytest.mark.asyncio
async def test_periodic_sweep_settles_dead_owners_jobs_and_announces_them(job_type: str) -> None:
    """The ``jobs.dead_owner_sweep`` body on a live worker: rows of an owner whose
    heartbeat is a lease TTL old are failed / requeued / cancelled by their rules and
    each is announced (the terminal events settle module runs); a fresh owner's
    rows are left alone. Claims given back for a busy run scope (``deferrals``) are
    not executions: they never use up the crash-requeue budget."""
    typ = f"{job_type}.unhandled"
    dead, fresh = f"dead-{uuid.uuid4().hex[:8]}", f"fresh-{uuid.uuid4().hex[:8]}"
    async with _pods(("b", "worker")) as (b,):
        await b.rt.start()
        ttl = b.rt.settings.job_lease_ttl_seconds
        await _seed_worker(dead, pod="gone", age_s=ttl + 30)
        await _seed_worker(fresh, pod="elsewhere", age_s=1)
        try:
            lost = await _seed_running(typ, dead)
            resumable = await _seed_running(typ, dead, resumable=True, max_attempts=3)
            # Third claim, two of them given back unrun: one execution, so it re-runs.
            deferred = await _seed_running(
                typ, dead, resumable=True, max_attempts=2, attempt=3, deferrals=2
            )
            cancelled = await _seed_running(
                typ, dead, cancel_requested_at=datetime(2026, 1, 1), cancel_mode="cancel"
            )
            alive = await _seed_running(typ, fresh)
            async with b.bus.subscribe(("job.*",)) as events:
                result = await b.rt.sweep_dead_owners()
                seen: dict[str, tuple[str, dict[str, Any]]] = {}
                while not events.queue.empty():
                    env = events.queue.get_nowait()
                    seen[env.payload["id"]] = (env.topic, env.payload)

            assert [j.id for j in result.failed] == [lost]
            assert {j.id for j in result.requeued} == {resumable, deferred}
            assert [j.id for j in result.cancelled] == [cancelled]
            row = await _row(lost)
            assert (row.status, row.error, row.worker_id) == (
                "failed",
                "Worker terminated before job completed.",
                None,
            )
            assert (await _row(resumable)).status == "queued"
            assert (await _row(deferred)).status == "queued"
            assert (await _row(cancelled)).status == "cancelled"
            assert (await _row(alive)).status == "running"
            assert seen[lost][0] == "job.failed"
            assert seen[lost][1]["user_id"] == TEST_USER_ID
            assert seen[resumable][0] == "job.queued" and seen[resumable][1]["requeued"] is True
            assert seen[cancelled][0] == "job.cancelled"
            assert alive not in seen
        finally:
            await _drop_workers(dead, fresh)


async def _seed_log(status: str = "importing") -> str:
    log_id = str(uuid.uuid4())
    async with get_sessionmaker()() as session:
        session.add(EventLog(id=log_id, user_id=TEST_USER_ID, name="seeded", status=status))
        await session.commit()
    return log_id


async def _log_state(log_id: str) -> tuple[str, str | None]:
    async with get_sessionmaker()() as session:
        row = await session.get(EventLog, log_id)
    assert row is not None
    return row.status, row.error


async def _drop_logs(*log_ids: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(delete(Job).where(Job.log_id.in_(log_ids)))
        await session.execute(delete(EventLog).where(EventLog.id.in_(log_ids)))
        await session.commit()


@pytest.mark.asyncio
async def test_an_import_that_ends_without_completing_fails_its_log() -> None:
    """The import handler only writes ``ready``. An import job its worker never
    finished (a restart mid-import: the dead-owner / boot sweep), one cancelled
    while its owner was gone, and one cancelled while still queued must each
    leave their log ``failed`` with the reason, not ``importing`` forever (the
    log list polls while importing and the log can't be re-imported). A log
    with a newer import still queued, or one that is already ``ready``, keeps
    its state."""
    imp = queue.IMPORT_JOB_TYPE
    dead = f"dead-{uuid.uuid4().hex[:8]}"
    logs = [await _seed_log() for _ in range(4)] + [await _seed_log("ready")]
    lost_log, cancel_log, newer_log, queued_log, ready_log = logs
    async with _pods(("b", "worker"), ("api", "api")) as (b, api):
        await b.rt.start()
        await _seed_worker(dead, pod="gone", age_s=b.rt.settings.job_lease_ttl_seconds + 30)
        try:
            await _seed_running(imp, dead, log_id=lost_log)
            await _seed_running(
                imp,
                dead,
                log_id=cancel_log,
                cancel_requested_at=datetime(2026, 1, 1),
                cancel_mode="cancel",
            )
            await _seed_running(imp, dead, log_id=newer_log)
            async with get_sessionmaker()() as session:
                session.add(
                    Job(
                        id=str(uuid.uuid4()),
                        user_id=TEST_USER_ID,
                        type=imp,
                        title="re-import",
                        payload_json={},
                        status="queued",  # no runtime here handles imports: stays queued
                        log_id=newer_log,
                    )
                )
                await session.commit()
            await _seed_running(imp, dead, log_id=ready_log)

            result = await b.rt.sweep_dead_owners()
            assert len(result.failed) == 3 and len(result.cancelled) == 1
            assert await _log_state(lost_log) == ("failed", queue.WORKER_LOST_ERROR)
            assert await _log_state(cancel_log) == ("failed", queue.IMPORT_CANCELLED_ERROR)
            assert await _log_state(newer_log) == ("importing", None)
            assert await _log_state(ready_log) == ("ready", None)

            # Cancelled before any worker claimed it (an api-role process never claims).
            async def never(handle: JobHandle) -> None:
                raise AssertionError("an api-role runtime ran a job")

            api.rt.register(imp, never)
            await api.rt.start()
            job_id = await api.rt.submit(
                type_=imp, user_id=TEST_USER_ID, title="import", payload={"log_id": queued_log}
            )
            assert await api.rt.cancel(job_id)
            assert (await _row(job_id)).status == "cancelled"
            assert await _log_state(queued_log) == ("failed", queue.IMPORT_CANCELLED_ERROR)
        finally:
            await _drop_workers(dead)
            await _drop_logs(*logs)


@pytest.mark.asyncio
async def test_a_live_import_that_fails_or_is_cancelled_fails_its_log_and_retry_reopens_it() -> (
    None
):
    """The owner's own terminal write settles the log in the same transaction: a
    running import the user cancels reads ``failed`` / "Import cancelled.", one
    whose handler raises reads ``failed`` with that error. Retrying the failed job
    puts the log back to ``importing`` while it runs (re-import stays refused), a
    second failure settles it with the new error, and a retry while the log is
    importing, or after it became ready, is refused."""
    imp = queue.IMPORT_JOB_TYPE
    cancel_log, fail_log = logs = [await _seed_log(), await _seed_log()]
    gate = asyncio.Event()
    attempts: list[str] = []

    async def handler(handle: JobHandle) -> None:
        log_id = handle.payload["log_id"]
        if log_id == cancel_log:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=30)
        attempts.append(log_id)
        if len(attempts) == 2:
            await asyncio.wait_for(gate.wait(), timeout=30)
        raise RuntimeError(f"parse error #{len(attempts)}")

    async def ended(job_id: str) -> bool:
        return (await _row(job_id)).status in ("failed", "cancelled", "completed")

    try:
        async with _pods(("b", "worker")) as (b,):
            b.rt.register(imp, handler)
            await b.rt.start()

            running = await b.rt.submit(
                type_=imp, user_id=TEST_USER_ID, title="import", payload={"log_id": cancel_log}
            )

            async def is_running() -> bool:
                return (await _row(running)).status == "running"

            await _wait(is_running, "the import to start")
            assert await b.rt.cancel(running)
            await _wait(lambda: ended(running), "the cancel to land")
            assert (await _row(running)).status == "cancelled"
            assert await _log_state(cancel_log) == ("failed", queue.IMPORT_CANCELLED_ERROR)

            first = await b.rt.submit(
                type_=imp, user_id=TEST_USER_ID, title="import", payload={"log_id": fail_log}
            )
            await _wait(lambda: ended(first), "the import to fail")
            assert await _log_state(fail_log) == ("failed", "parse error #1")

            second = await b.rt.retry(first)
            assert second is not None
            assert await _log_state(fail_log) == ("importing", None)
            assert await b.rt.retry(first) is None  # its log is importing again
            gate.set()
            await _wait(lambda: ended(second), "the retry to fail")
            assert (await _row(second)).status == "failed"
            assert await _log_state(fail_log) == ("failed", "parse error #2")
            # A later re-import made the log ready: the old payload must not run over it.
            async with get_sessionmaker()() as session:
                await session.execute(
                    update(EventLog).where(EventLog.id == fail_log).values(status="ready")
                )
                await session.commit()
            assert await b.rt.retry(second) is None
            assert await _log_state(fail_log) == ("ready", "parse error #2")
    finally:
        await _drop_logs(*logs)


@pytest.mark.asyncio
async def test_all_role_boot_retires_its_pods_previous_worker_row(job_type: str) -> None:
    """A restarted ``all`` process (compose / VM: one process per pod) treats its
    pod's earlier worker row as dead however fresh its heartbeat (SIGKILL leaves it
    behind), so that row's job is settled at boot. Another pod's live worker keeps
    its job on Postgres; on SQLite there is no other process to keep one."""
    typ = f"{job_type}.unhandled"
    prev, other = f"prev-{uuid.uuid4().hex[:8]}", f"other-{uuid.uuid4().hex[:8]}"
    await _seed_worker(prev, pod=pod_name(), age_s=1)
    await _seed_worker(other, pod=f"not-{pod_name()}", age_s=1)
    try:
        orphan = await _seed_running(typ, prev)
        theirs = await _seed_running(typ, other)
        async with _pods(("n", "all")) as (n,):
            await n.rt.start(claim=False)
            await n.rt.sweep_at_boot()
            row = await _row(orphan)
            assert (row.status, row.error) == ("failed", "Worker terminated before job completed.")
            async with get_sessionmaker()() as session:
                ids = set((await session.execute(select(JobWorker.id))).scalars())
            assert prev not in ids and n.rt.worker_id in ids
            if _on_postgres():
                assert (await _row(theirs)).status == "running"
                assert await n.rt.other_live_workers() == 1
            else:
                assert (await _row(theirs)).status == "failed"
                assert await n.rt.other_live_workers() == 0
    finally:
        await _drop_workers(prev, other)


@pytest.mark.asyncio
async def test_wait_stopped_returns_once_the_owner_has_stopped_a_cancelled_job(
    job_type: str,
) -> None:
    """A cancel from a process that does not run the job only flags it; the
    coordinator clears the job's cache after `wait_stopped`, so that must not return
    while the owner (heartbeat every 2 s) still runs the handler."""
    started = asyncio.Event()

    async def run(handle: JobHandle) -> None:
        started.set()
        while True:
            await handle.progress(1)
            await asyncio.sleep(0.02)

    pods = [_Pod("api", "api"), _Pod("w", "worker", job_heartbeat_seconds=2)]
    api, w = pods
    try:
        api.rt.register(job_type, run)
        w.rt.register(job_type, run)
        await api.rt.start()
        await w.rt.start()
        job_id = await _submit(api.rt, job_type)
        await asyncio.wait_for(started.wait(), timeout=30)
        assert await api.rt.cancel(job_id) is True
        assert await api.rt.wait_stopped(job_id, timeout_s=20) is True
        assert (await _row(job_id)).status == "cancelled"
        assert job_id not in w.rt._running_tasks  # pyright: ignore[reportPrivateUsage]
    finally:
        for pod in pods:
            await pod.close()


async def _silence_heartbeat(pod: _Pod, age_s: float) -> None:
    """Stop ``pod``'s heartbeat (as a stalled loop or a DB outage would) and date its
    last one ``age_s`` seconds back on the DB clock. Its handlers keep running."""
    task = pod.rt._heartbeat_task  # pyright: ignore[reportPrivateUsage]
    assert task is not None
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await _date_heartbeat(pod, age_s)


async def _run_forever(handle: JobHandle) -> None:
    while True:
        await handle.progress(1)
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_wait_stopped_waits_for_a_silent_owner_until_its_lease_expired(
    job_type: str,
) -> None:
    """A live owner's heartbeat can stall for several intervals (one pool timeout,
    a DB failover, a busy loop). While its job's lease has not expired - the sweep's
    own bound - the job counts as running; once it has, as stopped."""
    pods = [_Pod("api", "api"), _Pod("w", "worker", job_heartbeat_seconds=2)]
    api, w = pods
    try:
        api.rt.register(job_type, _never_runs)
        w.rt.register(job_type, _run_forever)
        await api.rt.start()
        await w.rt.start()
        job_id = await _submit(api.rt, job_type)
        await _wait(lambda: _has_status(job_id, "running"), "the job to start")
        ttl = float(w.rt.settings.job_lease_ttl_seconds)

        await _silence_heartbeat(w, age_s=ttl - 15)  # many beats missed, lease not expired
        assert await api.rt.wait_stopped(job_id, timeout_s=0) is False

        await _date_heartbeat(w, age_s=ttl + 5)
        assert await api.rt.wait_stopped(job_id, timeout_s=0) is True
    finally:
        for pod in pods:
            await pod.close()


@pytest.mark.asyncio
async def test_wait_stopped_trusts_its_own_running_handler_over_its_heartbeat(
    job_type: str,
) -> None:
    """For a job this process runs, its own handler table decides: with its own
    heartbeat row long expired, the job still counts as running here until the
    handler has returned."""
    pods = [_Pod("w", "worker", job_heartbeat_seconds=2)]
    [w] = pods
    try:
        w.rt.register(job_type, _run_forever)
        await w.rt.start()
        job_id = await _submit(w.rt, job_type)
        await _wait(lambda: _has_status(job_id, "running"), "the job to start")
        await _silence_heartbeat(w, age_s=float(w.rt.settings.job_lease_ttl_seconds) + 5)

        assert await w.rt.wait_stopped(job_id, timeout_s=0) is False
        assert await w.rt.cancel(job_id) is True
        assert await w.rt.wait_stopped(job_id, timeout_s=20) is True
        assert job_id not in w.rt._running_tasks  # pyright: ignore[reportPrivateUsage]
    finally:
        for pod in pods:
            await pod.close()


async def _has_status(job_id: str, status: str) -> bool:
    return (await _row(job_id)).status == status


async def _date_heartbeat(pod: _Pod, age_s: float) -> None:
    """Date ``pod``'s last heartbeat ``age_s`` seconds back on the DB clock."""
    async with get_sessionmaker()() as session:
        now = await session.scalar(select(db_utcnow(session)))
        assert now is not None
        await session.execute(
            update(JobWorker)
            .where(JobWorker.id == pod.rt.worker_id)
            .values(heartbeat_at=now - timedelta(seconds=age_s))
        )
        await session.commit()


async def _never_runs(handle: JobHandle) -> None:  # registered on api roles only
    raise AssertionError(f"an api process ran {handle.id}")


@pytest.mark.asyncio
async def test_api_role_admin_reads_come_from_the_database(job_type: str) -> None:
    """An api process runs no heartbeat, yet its admin reads (queue depth, paused
    users) show what another process wrote, not a cache frozen at boot."""
    typ = f"{job_type}.unhandled"
    async with _pods(("api", "api"), ("x", "api")) as (api, x):
        await api.rt.start()
        x.rt.register(typ, _never_runs)
        await x.rt.start()
        await x.rt.pause_queue(TEST_USER_ID)
        try:
            for _ in range(3):
                await _submit(x.rt, typ)
            async with get_sessionmaker()() as session:
                queued = await session.scalar(
                    select(func.count()).select_from(Job).where(Job.status == "queued")
                )
            stats = await api.rt.live_stats()
            assert stats["queue_depth"] == queued and queued is not None and queued >= 3
            assert stats["paused_users"] >= 1
            assert TEST_USER_ID in await api.rt.paused_user_ids()
            assert await api.rt.queue_paused(TEST_USER_ID) is True
        finally:
            await x.rt.resume_queue(TEST_USER_ID)
        assert TEST_USER_ID not in await api.rt.paused_user_ids()
        assert await api.rt.queue_paused(TEST_USER_ID) is False


@pytest.mark.asyncio
async def test_claim_skips_only_the_jobs_whose_module_and_log_are_busy(job_type: str) -> None:
    """``claim_one(busy=...)`` (S6 scope admission): a queued job of a busy
    ``(module_id, log_id)`` is passed over for younger ones, while jobs that only
    share the module or the log, or have no module or no log, stay claimable."""
    from mate.api.jobs import queue

    log_l, log_o = str(uuid.uuid4()), str(uuid.uuid4())
    seeded: list[str] = []
    async with get_sessionmaker()() as session:
        for module_id, log_id in (
            ("perf", log_l),  # busy: oldest, must never be claimed
            ("perf", log_o),
            ("discovery", log_l),
            (None, log_l),
            ("perf", None),
        ):
            job_id = str(uuid.uuid4())
            seeded.append(job_id)
            session.add(
                Job(
                    id=job_id,
                    user_id=TEST_USER_ID,
                    type=job_type,
                    title="seeded",
                    payload_json={},
                    status="queued",
                    module_id=module_id,
                    log_id=log_id,
                    created_at=datetime(2026, 1, 1) + timedelta(seconds=len(seeded)),
                )
            )
        await session.commit()
    claimed: list[str] = []
    for _ in range(len(seeded)):
        async with get_sessionmaker()() as session:
            job = await queue.claim_one(
                session,
                worker_id=f"w-{uuid.uuid4().hex[:8]}",
                types=[job_type],
                per_user_cap=0,
                ttl_s=60,
                timeout_s=0,
                busy={("perf", log_l)},
            )
        if job is None:
            break
        claimed.append(job.id)
    assert claimed == seeded[1:]
    assert (await _row(seeded[0])).status == "queued"
