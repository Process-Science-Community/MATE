"""Coordination primitives across instances on a real Postgres (04 §3.2, step S3).

Each "instance" is its own coord pool (``create_coord_engine``) with its own
``application_name``, i.e. its own Postgres sessions, exactly what separate pods
have; the process-local layer is keyed per pool, so exclusion here comes from
Postgres alone. Backend loss is real ``pg_terminate_backend``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

import pytest
from sqlalchemy import Engine, Update, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mate.api.coord import (
    LeaderContext,
    LeaderElection,
    LockHandle,
    LockLost,
    LockTimeout,
    advisory_lock,
    advisory_lock_sync,
    claim_tick,
    ensure_tick,
    leader_fence,
    try_xact_lock,
    xact_lock,
)
from mate.api.db.engine import (
    create_coord_engine,
    create_sync_engine,
    dispose_engine,
    get_coord_engine,
    get_engine,
    get_sync_engine,
)
from mate.api.db.ha_ids import LockNs
from mate.api.db.models import CoordLeader, SchedulerTick
from mate.api.instance import instance_id

from ._db import PgDatabase

MakeEngine = Callable[[str], AsyncEngine]


@pytest.fixture
async def instance_engine(pg_db: PgDatabase) -> AsyncIterator[MakeEngine]:
    """``make(name)``: a coord pool on ``pg_db`` whose backends are ``coord:<name>``."""
    made: list[AsyncEngine] = []

    def make(name: str) -> AsyncEngine:
        eng = create_coord_engine(pg_db.url(), app_name=f"coord:{name}")
        made.append(eng)
        return eng

    yield make
    for eng in made:
        await eng.dispose()


def _key() -> str:
    return uuid.uuid4().hex


async def test_tick_claim_runs_once_across_two_instances(instance_engine: MakeEngine) -> None:
    """Two pods x 20 concurrent claims of one due tick: exactly one claim wins."""
    a, b = instance_engine("tick-a"), instance_engine("tick-b")
    name = f"t.{_key()[:12]}"
    every = timedelta(minutes=10)
    await asyncio.gather(ensure_tick(name, every, engine=a), ensure_tick(name, every, engine=b))
    claims = [claim_tick(name, every, engine=a, owner="pod-a") for _ in range(20)]
    claims += [claim_tick(name, every, engine=b, owner="pod-b") for _ in range(20)]
    wins = await asyncio.gather(*claims)
    assert wins.count(True) == 1
    async with async_sessionmaker(a)() as s:
        row = (
            await s.execute(select(SchedulerTick).where(SchedulerTick.name == name))
        ).scalar_one()
    assert row.run_count == 1
    assert row.last_owner == ("pod-a" if wins.index(True) < 20 else "pod-b")


async def test_advisory_lock_excludes_across_engines(
    pg_db: PgDatabase, instance_engine: MakeEngine
) -> None:
    a, b = instance_engine("lock-a"), instance_engine("lock-b")
    key = _key()
    async with advisory_lock(LockNs.LOG_DATA, key, engine=a):
        with pytest.raises(LockTimeout):
            async with advisory_lock(LockNs.LOG_DATA, key, engine=b, timeout=0.3):
                pytest.fail("two pods held one lock")
        # The sync pool of a third pod is excluded too (worker-thread persists).
        sync = create_sync_engine(pg_db.url(), app_name="sync:lock-c")
        try:
            with pytest.raises(LockTimeout):
                await asyncio.to_thread(_hold_sync, sync, key, 0.3)
        finally:
            sync.dispose()
    async with advisory_lock(LockNs.LOG_DATA, key, engine=b, timeout=5) as h:
        h.check()


def _hold_sync(engine: Engine, key: str, timeout: float) -> None:
    with advisory_lock_sync(LockNs.LOG_DATA, key, engine=engine, timeout=timeout):
        pass


async def test_advisory_lock_lost_on_backend_terminate_cancels_body(
    pg_db: PgDatabase, instance_engine: MakeEngine
) -> None:
    """A failover / ``pg_terminate_backend`` frees the lock server-side; the holder's
    body must stop (cancelled, ``LockLost``) within two pings, not run on unguarded."""
    a, b = instance_engine("lost-a"), instance_engine("lost-b")
    key = _key()
    ping = 0.5
    held = asyncio.Event()
    body_cancelled = asyncio.Event()
    handles: list[LockHandle] = []

    async def holder() -> None:
        async with advisory_lock(LockNs.LOG_DATA, key, engine=a, ping_s=ping) as h:
            handles.append(h)
            held.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                body_cancelled.set()
                raise

    task = asyncio.create_task(holder())
    await asyncio.wait_for(held.wait(), 10)
    loop = asyncio.get_running_loop()
    assert await pg_db.terminate_backends(application_name="lost-a") == 1
    killed_at = loop.time()
    with pytest.raises(LockLost):
        await asyncio.wait_for(task, 2 * ping + 1)
    assert body_cancelled.is_set()
    assert loop.time() - killed_at < 2 * ping + 0.3
    h = handles[0]
    assert h.lost.is_set()
    # The lock died with the backend: another pod takes it at once.
    async with advisory_lock(LockNs.LOG_DATA, key, engine=b, timeout=2):
        pass
    # And pod A's pool recovers (the dead connection was discarded, not reused).
    async with advisory_lock(LockNs.LOG_DATA, key, engine=a, timeout=5):
        pass


async def test_sync_lock_lost_is_reported_to_the_thread(pg_db: PgDatabase) -> None:
    """Threads cannot be cancelled: the sync watchdog sets ``lost`` and ``check()``
    raises, so a worker-thread persist aborts before its commit step."""
    sync = create_sync_engine(pg_db.url(), app_name="sync:s3-sync-lost")
    key = _key()
    holding = asyncio.Event()
    loop = asyncio.get_running_loop()
    outcome: list[str] = []

    def body() -> None:
        with advisory_lock_sync(LockNs.STORAGE_DIR, key, engine=sync, ping_s=0.2) as h:
            loop.call_soon_threadsafe(holding.set)
            if not h.lost.wait(10):
                outcome.append("never lost")
                return
            try:
                h.check()
            except LockLost:
                outcome.append("lost")

    try:
        t = asyncio.create_task(asyncio.to_thread(body))
        await asyncio.wait_for(holding.wait(), 10)
        assert await pg_db.terminate_backends(application_name="s3-sync-lost") == 1
        await asyncio.wait_for(t, 15)
        assert outcome == ["lost"]
    finally:
        sync.dispose()


async def test_xact_lock_holds_until_commit(instance_engine: MakeEngine) -> None:
    a, b = instance_engine("xact-a"), instance_engine("xact-b")
    key = _key()
    async with AsyncSession(a) as sa, AsyncSession(b) as sb:
        async with sa.begin():
            await xact_lock(sa, LockNs.HUB_USE, key)
            async with sb.begin():
                assert await try_xact_lock(sb, LockNs.HUB_USE, key) is False
        async with sb.begin():
            assert await try_xact_lock(sb, LockNs.HUB_USE, key) is True


async def _await_leader(ctxs: list[LeaderContext], ev: asyncio.Event) -> LeaderContext:
    await asyncio.wait_for(ev.wait(), 15)
    return ctxs[-1]


async def test_leader_steps_down_and_successor_gets_higher_epoch(
    pg_db: PgDatabase, instance_engine: MakeEngine
) -> None:
    """Pod A leads; its backend dies (failover). A must notice (``lost``, body
    cancelled) and B must take over with a strictly higher epoch."""
    a, b = instance_engine("lead-a"), instance_engine("lead-b")
    name = f"l.{_key()[:12]}"
    a_ctx: list[LeaderContext] = []
    b_ctx: list[LeaderContext] = []
    a_on, b_on, a_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def body_a(ctx: LeaderContext) -> None:
        a_ctx.append(ctx)
        a_on.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            a_cancelled.set()
            raise

    async def body_b(ctx: LeaderContext) -> None:
        b_ctx.append(ctx)
        b_on.set()
        await asyncio.Event().wait()

    ea = LeaderElection(name, engine=a, owner="pod-a", heartbeat_s=0.2, retry_s=0.1)
    eb = LeaderElection(name, engine=b, owner="pod-b", heartbeat_s=0.2, retry_s=0.1)
    ta = asyncio.create_task(ea.run(body_a))
    first = await _await_leader(a_ctx, a_on)
    tb = asyncio.create_task(eb.run(body_b))
    try:
        await asyncio.wait({tb}, timeout=0.5)
        assert not b_on.is_set(), "second leader while the first heartbeats"

        assert await pg_db.terminate_backends(application_name="lead-a") >= 1
        await asyncio.wait_for(a_cancelled.wait(), 5)
        assert first.lost.is_set()
        second = await _await_leader(b_ctx, b_on)
        assert second.epoch > first.epoch
        async with AsyncSession(b) as s:
            row = await s.get(CoordLeader, name)
            assert row is not None and (row.holder, row.epoch) == ("pod-b", second.epoch)
    finally:
        for t in (ta, tb):
            t.cancel()
        await asyncio.gather(ta, tb, return_exceptions=True)


async def test_leader_fence_rejects_write_from_old_epoch(instance_engine: MakeEngine) -> None:
    """A deposed leader's fenced write matches no row once the successor bumped the
    epoch, even though the old leader still believes it leads."""
    a, b = instance_engine("fence-a"), instance_engine("fence-b")
    name = f"f.{_key()[:12]}"
    tick = f"t.{_key()[:12]}"
    await ensure_tick(tick, timedelta(minutes=1), engine=a)
    ctxs: list[LeaderContext] = []

    async def record(ctx: LeaderContext) -> None:
        ctxs.append(ctx)

    await LeaderElection(name, engine=a, owner="pod-a").run(record)
    await LeaderElection(name, engine=b, owner="pod-b").run(record)
    old, new = ctxs

    def fenced_write(epoch: int, owner: str) -> Update:
        return (
            update(SchedulerTick)
            .where(SchedulerTick.name == tick, leader_fence(name, epoch, owner=owner))
            .values(last_error=f"written by {owner}")
        )

    async with AsyncSession(a) as s, s.begin():
        assert (await s.execute(fenced_write(old.epoch, "pod-a"))).rowcount == 0
    async with AsyncSession(b) as s, s.begin():
        assert (await s.execute(fenced_write(new.epoch, "pod-b"))).rowcount == 1
    assert new.epoch == old.epoch + 1


@pytest.fixture
async def app_db_is_pg_db(
    pg_db: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Point this process's ``DATABASE_URL`` at ``pg_db`` (whatever MATE_TEST_DB says)."""
    from mate.api import config

    await dispose_engine()
    monkeypatch.setenv("DATABASE_URL", pg_db.url())
    config.get_settings.cache_clear()
    yield
    await dispose_engine()
    monkeypatch.undo()
    config.get_settings.cache_clear()


@pytest.mark.usefixtures("app_db_is_pg_db")
async def test_coord_and_sync_pools_are_separate_and_named_by_instance() -> None:
    """Lock holders must not occupy app connections, and the harness/ops must be able
    to find each pool by ``kind:<instance_id>`` (01 §4.6)."""
    coord = get_coord_engine()
    assert coord is not get_engine()
    async with coord.connect() as c:
        name = (await c.execute(text("SHOW application_name"))).scalar_one()
        tz = (await c.execute(text("SHOW timezone"))).scalar_one()
    assert (name, tz) == (f"coord:{instance_id()}"[:63], "UTC")

    def sync_settings() -> tuple[str, str]:
        with get_sync_engine().connect() as c:
            return (
                c.execute(text("SHOW application_name")).scalar_one(),
                c.execute(text("SHOW timezone")).scalar_one(),
            )

    assert await asyncio.to_thread(sync_settings) == (f"sync:{instance_id()}"[:63], "UTC")
