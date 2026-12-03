"""A cancel racing the dead-owner sweep on Postgres (READ COMMITTED), step J3.

Each statement of the sweep sees what committed before it ran, and an UPDATE that
waits on a row lock re-checks its WHERE against the row as committed. The tests
interleave deterministically: the test holds a row lock (or the sweep's own open
transaction does), waits until the other side is blocked on it in
``pg_stat_activity``, then commits. Everything is the real code (``jobs.queue``,
``JobRuntime.cancel``) on a database of its own.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from mate.api.db.models import Job
from mate.api.jobs import queue

from ..conftest import TEST_USER_ID
from ._db import PgDatabase

TYPE = "test.cancel_race"


@pytest.fixture
async def engines(pg_db: PgDatabase) -> AsyncIterator[Callable[[str], AsyncEngine]]:
    """``make(name)``: an engine on ``pg_db`` whose sessions are named ``name``."""
    made: list[AsyncEngine] = []

    def make(name: str) -> AsyncEngine:
        eng = create_async_engine(
            pg_db.url(), connect_args={"server_settings": {"application_name": name}}
        )
        made.append(eng)
        return eng

    yield make
    for eng in made:
        await eng.dispose()


async def _running_job_of_a_dead_owner(eng: AsyncEngine) -> str:
    """A resumable job still `running` for a worker that has no row (died): the
    sweep would put it back to `queued`."""
    job_id = str(uuid.uuid4())
    async with async_sessionmaker(eng)() as session:
        session.add(
            Job(
                id=job_id,
                user_id=TEST_USER_ID,
                type=TYPE,
                title="t",
                payload_json={},
                status="running",
                worker_id="gone",
                attempt=1,
                max_attempts=3,
                resumable=True,
            )
        )
        await session.commit()
    return job_id


async def _sweep(eng: AsyncEngine) -> queue.SweepResult:
    async with async_sessionmaker(eng)() as session:
        result = await queue.sweep_dead_owners(
            session, worker_id="sweeper", ttl_s=90, legacy_precompute_max_attempts=2
        )
        await session.commit()
    return result


async def _wait_blocked(eng: AsyncEngine, app: str, task: asyncio.Task[object]) -> None:
    """Until a session named ``app`` (``task``'s) waits on a lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30
    async with eng.connect() as conn:
        while True:
            n = await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :a AND wait_event_type = 'Lock'"
                ),
                {"a": app},
            )
            if n:
                return
            if task.done():
                task.result()  # raises what it raised
                raise AssertionError(f"{app} finished without waiting on the row lock")
            if loop.time() >= deadline:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT application_name, state, wait_event_type, wait_event"
                            " FROM pg_stat_activity WHERE datname = current_database()"
                        )
                    )
                ).all()
                raise AssertionError(f"{app} never blocked on the row lock: {rows}")
            await asyncio.sleep(0.01)


async def _warm(eng: AsyncEngine) -> None:
    """Open (and pool) the engine's first connection before the test takes locks:
    the dialect's first-connect setup must not be what waits."""
    async with async_sessionmaker(eng)() as session:
        await session.execute(select(Job.id).limit(1))


async def _status(eng: AsyncEngine, job_id: str) -> str:
    async with eng.connect() as conn:
        status = await conn.scalar(select(Job.status).where(Job.id == job_id))
    assert status is not None
    return status


async def _claim(eng: AsyncEngine) -> queue.ClaimedJob | None:
    async with async_sessionmaker(eng)() as session:
        return await queue.claim_one(
            session, worker_id="w2", types=[TYPE], per_user_cap=0, ttl_s=90, timeout_s=0
        )


@pytest.mark.asyncio
async def test_cancel_committed_while_the_sweep_runs_settles_the_job_cancelled(
    engines: Callable[[str], AsyncEngine],
) -> None:
    """The cancel request commits after the sweep started but before it reached
    the row (the sweep waits on the row lock the test holds). The job ends
    `cancelled` - not `queued` with the flag set, from where it would run again
    next to the run that superseded it - and no worker claims it."""
    test, sweeper = engines("test"), engines("sweeper")
    job_id = await _running_job_of_a_dead_owner(test)
    await _warm(sweeper)

    async with test.begin() as conn:
        await conn.execute(text("SELECT 1 FROM jobs WHERE id = :id FOR UPDATE"), {"id": job_id})
        sweep = asyncio.create_task(_sweep(sweeper))
        await _wait_blocked(test, "sweeper", sweep)
        # What `request_cancel` commits.
        await conn.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(cancel_requested_at=func.now(), cancel_mode="cancel")
        )
    result = await sweep

    assert [j.id for j in result.cancelled] == [job_id]
    assert (result.requeued, result.failed) == ([], [])
    assert await _status(test, job_id) == "cancelled"
    assert await _claim(test) is None


@pytest.mark.asyncio
async def test_cancel_blocked_behind_a_sweep_that_requeues_the_job_still_cancels_it(
    engines: Callable[[str], AsyncEngine],
) -> None:
    """`JobRuntime.cancel` reads the job as running and waits on its row lock while
    the sweep's transaction puts it back to `queued`. Once that commits the
    running-job request matches nothing; the cancel must look again and cancel the
    queued job, not report it gone and leave it to run again."""
    from mate.api.config import get_settings
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    test, sweeper, canceller = engines("test"), engines("sweeper"), engines("canceller")
    job_id = await _running_job_of_a_dead_owner(test)
    await _warm(canceller)
    rt = JobRuntime(
        get_settings().model_copy(update={"role": "api"}),
        bus=EventBus(),
        worker_id=f"api-{uuid.uuid4().hex[:8]}",
        sessionmaker=async_sessionmaker(canceller, expire_on_commit=False),
    )

    async with async_sessionmaker(sweeper)() as session:
        result = await queue.sweep_dead_owners(
            session, worker_id="sweeper", ttl_s=90, legacy_precompute_max_attempts=2
        )
        assert [j.id for j in result.requeued] == [job_id]
        cancel = asyncio.create_task(rt.cancel(job_id))
        await _wait_blocked(test, "canceller", cancel)
        await session.commit()

    assert await cancel is True
    assert await _status(test, job_id) == "cancelled"
    assert await _claim(test) is None


@pytest.mark.asyncio
async def test_a_queued_job_with_a_cancel_request_is_never_claimed(
    engines: Callable[[str], AsyncEngine],
) -> None:
    """Defence in depth: whatever path leaves a `queued` row flagged for cancel, no
    worker runs it; the next sweep settles it `cancelled`."""
    test = engines("test")
    job_id = await _running_job_of_a_dead_owner(test)
    async with test.begin() as conn:
        await conn.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="queued", worker_id=None, cancel_requested_at=func.now())
        )

    assert await _claim(test) is None
    result = await _sweep(test)
    assert [j.id for j in result.cancelled] == [job_id]
    assert await _status(test, job_id) == "cancelled"
