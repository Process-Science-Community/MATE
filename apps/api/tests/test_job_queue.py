"""The DB claim queue with several runtimes on one database (02-jobs §3.3, step J3).

Each runtime here stands for one process: its own engine (connection pool), worker
id and bus, all real (`JobRuntime`, `jobs.queue`). On the api lane they share the
session SQLite file; on the pg lane a Postgres database, where the claim is
`FOR UPDATE SKIP LOCKED`. The multi-process version (real `mate-api` processes,
api and worker roles) is `pg/test_job_roles_pg.py`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import Job, JobWorker, User
from mate.api.events.bus import EventBus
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
        assert api.rt.concurrency() == 4 and api.rt.live_stats()["live_workers"] == 0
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
