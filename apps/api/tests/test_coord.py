"""Coordination primitives (04-state-storage §3.2, step S3) on the app database.

``pg_parity``: SQLite in the api lane, Postgres in the pg lane, through the real
``get_engine`` / ``get_coord_engine`` / ``get_sync_engine``. Cross-instance cases
(two pools as two pods, backend termination) live in ``tests/pg/test_coord_pg.py``.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from mate.api.coord import (
    LeaderContext,
    LeaderElection,
    LockTimeout,
    Tick,
    TickScheduler,
    advisory_lock,
    advisory_lock_sync,
    claim_tick,
    ensure_tick,
    leader_fence,
    trigger_tick,
)
from mate.api.db.engine import get_sessionmaker
from mate.api.db.ha_ids import LockNs
from mate.api.db.models import CoordLeader, SchedulerTick

pytestmark = pytest.mark.pg_parity

HOUR = timedelta(hours=1)


def _name(prefix: str) -> str:
    return f"{prefix}.{uuid.uuid4().hex[:12]}"


async def _tick_row(name: str) -> SchedulerTick:
    async with get_sessionmaker()() as s:
        row = (
            await s.execute(select(SchedulerTick).where(SchedulerTick.name == name))
        ).scalar_one()
        return row


async def test_tick_claim_once_per_interval_single_process() -> None:
    """20 concurrent polls of a due tick: exactly one wins and moves the row on; it is
    not due again until the interval has passed (04 §3.2.4 claim contract)."""
    name = _name("t.claim")
    await ensure_tick(name, HOUR)
    await ensure_tick(name, HOUR)  # idempotent: a second pod's ensure must not reset it

    wins = await asyncio.gather(*(claim_tick(name, HOUR, owner=f"p{i}") for i in range(20)))
    assert wins.count(True) == 1
    row = await _tick_row(name)
    assert row.run_count == 1
    assert row.last_owner == f"p{wins.index(True)}"
    assert row.next_due_at > row.last_started_at  # type: ignore[operator]

    assert await claim_tick(name, HOUR) is False  # not due yet
    later = datetime.now(UTC).replace(tzinfo=None) + HOUR + timedelta(seconds=5)
    assert await claim_tick(name, HOUR, now=later) is True
    assert (await _tick_row(name)).run_count == 2


async def test_ensure_tick_first_run_after_delays_only_a_new_row() -> None:
    """A tick with ``first_run_after`` is not due on a fresh row until that delay
    has passed; a later ensure (another pod, a restart) never moves it back."""
    name = _name("t.first")
    await ensure_tick(name, HOUR, first_run_after=HOUR)
    await ensure_tick(name, HOUR)  # a pod without the delay must not make it due now
    assert await claim_tick(name, HOUR) is False
    later = datetime.now(UTC).replace(tzinfo=None) + HOUR + timedelta(seconds=5)
    assert await claim_tick(name, HOUR, now=later) is True


async def test_ensure_tick_updates_interval_without_moving_due_time() -> None:
    name = _name("t.interval")
    await ensure_tick(name, HOUR)
    due = (await _tick_row(name)).next_due_at
    await ensure_tick(name, timedelta(minutes=5))
    row = await _tick_row(name)
    assert (row.interval_s, row.next_due_at) == (300, due)


async def test_scheduler_runs_due_tick_once_records_outcome_and_filters_roles() -> None:
    """A poll runs each due tick of this role once and records finish/error on the row;
    a worker-only tick never runs on an api process; "run now" makes it due again."""
    ok, bad, worker_only = _name("t.ok"), _name("t.bad"), _name("t.worker")
    runs: list[str] = []

    async def ok_fn() -> None:
        runs.append(ok)

    async def bad_fn() -> None:
        runs.append(bad)
        raise RuntimeError("boom")

    async def worker_fn() -> None:
        runs.append(worker_only)

    sched = TickScheduler(role="api", owner="pod-api")
    sched.register(Tick(ok, HOUR, ok_fn))
    sched.register(Tick(bad, HOUR, bad_fn))
    sched.register(Tick(worker_only, HOUR, worker_fn, roles=frozenset({"worker", "all"})))
    with pytest.raises(ValueError):
        sched.register(Tick(ok, HOUR, ok_fn))

    assert sorted(await sched.poll_once()) == sorted([ok, bad])
    await sched.stop()  # waits for the started bodies
    assert sorted(runs) == sorted([ok, bad])
    ok_row, bad_row = await _tick_row(ok), await _tick_row(bad)
    assert ok_row.last_owner == "pod-api" and ok_row.last_finished_at is not None
    assert ok_row.last_error is None
    assert bad_row.last_error is not None and "boom" in bad_row.last_error

    assert await sched.poll_once() == []  # nothing due within the hour
    await trigger_tick(ok)
    assert await sched.poll_once() == [ok]
    await sched.stop()
    assert runs.count(ok) == 2


async def test_scheduler_stop_lets_an_in_flight_claim_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown must not cancel a claim mid-statement: a DB call cancelled half-way
    can leave its connection checked out inside a transaction (on SQLite the write
    lock stayed held and the next writer failed with "database is locked"). A claim
    stuck past the grace (DB outage) is still cancelled, so shutdown stays bounded."""
    from mate.api.coord import ticks

    real_claim = ticks.claim_tick
    release = asyncio.Event()
    entered = asyncio.Event()
    outcomes: list[str] = []

    async def gated_claim(*args: object, **kwargs: object) -> bool:
        entered.set()
        try:
            await release.wait()
            won = await real_claim(*args, **kwargs)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            outcomes.append("cancelled")
            raise
        outcomes.append(f"won={won}")
        return won

    monkeypatch.setattr(ticks, "claim_tick", gated_claim)
    name, runs = _name("t.stop"), []

    async def body() -> None:
        runs.append(name)

    sched = TickScheduler(role="api", owner="pod-stop", poll_s=3600)
    sched.register(Tick(name, HOUR, body))
    await sched.start()
    await asyncio.wait_for(entered.wait(), 10)
    stopping = asyncio.create_task(sched.stop(grace=5))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(stopping, 10)
    assert outcomes == ["won=True"]
    assert runs == [name]
    assert (await _tick_row(name)).run_count == 1

    entered.clear()
    release.clear()
    stuck = TickScheduler(role="api", owner="pod-stuck", poll_s=3600)
    stuck.register(Tick(_name("t.stuck"), HOUR, body))
    await stuck.start()
    await asyncio.wait_for(entered.wait(), 10)
    await asyncio.wait_for(stuck.stop(grace=0.1), 5)
    assert outcomes[-1] == "cancelled"


async def test_advisory_lock_serialises_a_key_and_times_out() -> None:
    key = _name("k")
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with advisory_lock(LockNs.LOG_DATA, key):
            holding.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await asyncio.wait_for(holding.wait(), 10)
    with pytest.raises(LockTimeout):
        async with advisory_lock(LockNs.LOG_DATA, key, timeout=0.2):
            pytest.fail("acquired a held lock")
    # Another key, and the same key in another namespace, are independent.
    async with advisory_lock(LockNs.LOG_DATA, key + "x", timeout=1):
        pass
    async with advisory_lock(LockNs.HUB_USE, key, timeout=1):
        pass
    release.set()
    await asyncio.wait_for(task, 10)
    async with advisory_lock(LockNs.LOG_DATA, key, timeout=5) as h:
        h.check()


async def test_sync_and_async_holders_of_a_key_exclude_each_other() -> None:
    """Thread code (``advisory_lock_sync``) and async code take the same lock: a
    persist in a worker thread must not overlap an async writer of that key."""
    key = _name("k")

    def try_sync(timeout: float) -> str:
        try:
            with advisory_lock_sync(LockNs.STORAGE_DIR, key, timeout=timeout):
                return "acquired"
        except LockTimeout:
            return "timeout"

    async with advisory_lock(LockNs.STORAGE_DIR, key):
        assert await asyncio.to_thread(try_sync, 0.2) == "timeout"
    assert await asyncio.to_thread(try_sync, 5) == "acquired"

    held, release = threading.Event(), threading.Event()

    def hold_sync() -> None:
        with advisory_lock_sync(LockNs.STORAGE_DIR, key) as h:
            held.set()
            release.wait(10)
            h.check()

    t = asyncio.create_task(asyncio.to_thread(hold_sync))
    assert await asyncio.to_thread(held.wait, 10)
    with pytest.raises(LockTimeout):
        async with advisory_lock(LockNs.STORAGE_DIR, key, timeout=0.2):
            pytest.fail("acquired a lock held by a thread")
    release.set()
    await asyncio.wait_for(t, 10)


async def test_one_leader_at_a_time_and_epoch_fences_the_predecessor() -> None:
    """A second candidate waits while the first leads, then leads with a higher epoch;
    a write fenced with the old epoch matches nothing (04 §3.2.5 steps 2, 4)."""
    leader_name = _name("lead")
    a_ctx: list[LeaderContext] = []
    b_ctx: list[LeaderContext] = []
    a_leads, a_release = asyncio.Event(), asyncio.Event()

    async def body_a(ctx: LeaderContext) -> None:
        a_ctx.append(ctx)
        a_leads.set()
        await a_release.wait()

    async def body_b(ctx: LeaderContext) -> None:
        b_ctx.append(ctx)

    a = asyncio.create_task(LeaderElection(leader_name, owner="pod-a", retry_s=0.05).run(body_a))
    await asyncio.wait_for(a_leads.wait(), 10)
    b: asyncio.Task[None] | None = None
    try:
        b = asyncio.create_task(
            LeaderElection(leader_name, owner="pod-b", retry_s=0.05).run(body_b)
        )
        await asyncio.wait({b}, timeout=0.3)
        assert not b_ctx, "two leaders at once"

        async with get_sessionmaker()() as s:
            row = (
                await s.execute(select(CoordLeader).where(CoordLeader.name == leader_name))
            ).scalar_one()
            assert (row.holder, row.epoch) == ("pod-a", a_ctx[0].epoch)

        a_release.set()
        await asyncio.wait_for(a, 10)
        await asyncio.wait_for(b, 10)
        assert b_ctx[0].epoch == a_ctx[0].epoch + 1
    finally:
        for t in (a, b):
            if t is not None:
                t.cancel()
        await asyncio.gather(*(t for t in (a, b) if t is not None), return_exceptions=True)

    async with get_sessionmaker()() as s:
        old = await s.execute(
            update(CoordLeader)
            .where(leader_fence(leader_name, a_ctx[0].epoch, owner="pod-a"))
            .where(CoordLeader.name == leader_name)
            .values(acquired_at=CoordLeader.acquired_at)
        )
        new = await s.execute(
            update(CoordLeader)
            .where(leader_fence(leader_name, b_ctx[0].epoch, owner="pod-b"))
            .where(CoordLeader.name == leader_name)
            .values(acquired_at=CoordLeader.acquired_at)
        )
        await s.commit()
    assert (old.rowcount, new.rowcount) == (0, 1)  # type: ignore[attr-defined]


async def test_leader_steps_down_when_its_row_was_taken_over() -> None:
    """The lock connection survives but the row no longer names this epoch (a
    successor took over on a new primary): the zero-row heartbeat must depose the
    leader, not only a failed one."""
    name = _name("lead")
    ctxs: list[LeaderContext] = []
    leading, cancelled = asyncio.Event(), asyncio.Event()

    async def body(ctx: LeaderContext) -> None:
        ctxs.append(ctx)
        leading.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    run = asyncio.create_task(
        LeaderElection(name, owner="pod-a", heartbeat_s=0.1, retry_s=10).run(body)
    )
    try:
        await asyncio.wait_for(leading.wait(), 10)
        async with get_sessionmaker()() as s:
            await s.execute(
                update(CoordLeader)
                .where(CoordLeader.name == name)
                .values(epoch=CoordLeader.epoch + 1, holder="pod-b")
            )
            await s.commit()
        await asyncio.wait_for(cancelled.wait(), 5)
        assert ctxs[0].lost.is_set()
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
