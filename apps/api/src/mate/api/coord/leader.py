"""Leader election for continuous singletons (04-state-storage §3.2.5).

Periodic work uses ticks (``coord.ticks``); a leader is for loops that need
sub-second reaction. The leader holds ``pg_try_advisory_lock(LEADER, hashtext(name))``
on a dedicated coord connection, bumps ``coord_leaders.epoch`` on that connection
and heartbeats the row. A failed or zero-row heartbeat steps it down: ``lost`` is
set, the body is cancelled and the connection is discarded (which frees the lock
if it still exists). Writes that must not race a successor add
``leader_fence(name, epoch)``: the epoch is the fencing token.

SQLite: one process, so leadership is a process-local lock per name; the row is
still written so ``leader_fence`` means the same on both backends.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import exists, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.sql.elements import ColumnElement

from mate.api.config import get_settings
from mate.api.db.dialect import db_utcnow, is_postgres
from mate.api.db.engine import get_coord_engine
from mate.api.db.ha_ids import LockNs, lock_args
from mate.api.db.models import CoordLeader
from mate.api.instance import instance_id

log = logging.getLogger(__name__)

_HEARTBEAT_TIMEOUT_S = 3.0
_JITTER = 0.2

_local_leaders: dict[tuple[int, str], asyncio.Lock] = {}


@dataclass
class LeaderContext:
    name: str
    epoch: int
    lost: asyncio.Event = field(default_factory=asyncio.Event)


def leader_fence(name: str, epoch: int, *, owner: str | None = None) -> ColumnElement[bool]:
    """``EXISTS (coord_leaders row with this name, epoch and holder)``.

    Add it to the WHERE of a write that a deposed leader must not make: once a
    successor bumped the epoch, the old leader's write matches no row.
    """
    return exists().where(
        CoordLeader.name == name,
        CoordLeader.epoch == epoch,
        CoordLeader.holder == (owner or instance_id()),
    )


class LeaderElection:
    def __init__(
        self,
        name: str,
        *,
        heartbeat_s: float | None = None,
        retry_s: float | None = None,
        engine: AsyncEngine | None = None,
        owner: str | None = None,
    ) -> None:
        self.name = name
        # Defaults: LEADER_HEARTBEAT_S / LEADER_RETRY_S (04 §4.5).
        settings = get_settings()
        self.heartbeat_s = heartbeat_s if heartbeat_s is not None else settings.leader_heartbeat_s
        self.retry_s = retry_s if retry_s is not None else settings.leader_retry_s
        self._engine = engine
        self.owner = owner or instance_id()

    def _get_engine(self) -> AsyncEngine:
        return self._engine if self._engine is not None else get_coord_engine()

    def _jittered(self, s: float) -> float:
        return s * random.uniform(1 - _JITTER, 1 + _JITTER)

    async def run(self, body: Callable[[LeaderContext], Awaitable[None]]) -> None:
        """Campaign, lead while the body runs, step down on loss and campaign again.

        Returns when the body returns normally; a body that raises is logged and
        re-run after the next successful campaign. Runs until cancelled otherwise.
        """
        engine = self._get_engine()
        if not is_postgres(engine):
            await self._run_local(engine, body)
            return
        while True:
            conn = await self._campaign(engine)
            done = await self._lead(conn, body)
            if done:
                return
            await asyncio.sleep(self._jittered(self.retry_s))

    # -- Postgres ----------------------------------------------------------------

    async def _campaign(self, engine: AsyncEngine) -> AsyncConnection:
        args, params = lock_args(LockNs.LEADER, self.name)
        stmt = text(f"SELECT pg_try_advisory_lock{args}")
        while True:
            conn: AsyncConnection | None = None
            try:
                conn = await engine.connect()
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                if (await conn.execute(stmt, params)).scalar_one():
                    return conn
            except Exception as exc:
                log.warning("leader.campaign_error %s: %r", self.name, exc)
            except BaseException:
                if conn is not None:
                    await asyncio.shield(_discard(conn, invalidate=False))
                raise
            if conn is not None:
                await _discard(conn, invalidate=False)
            await asyncio.sleep(self._jittered(self.retry_s))

    async def _lead(
        self, conn: AsyncConnection, body: Callable[[LeaderContext], Awaitable[None]]
    ) -> bool:
        """Lead on ``conn`` (which holds the lock). True when the body returned normally."""
        try:
            epoch = await _bump_epoch(conn, self.name, self.owner)
        except BaseException:
            await asyncio.shield(_discard(conn, invalidate=True))
            raise
        log.info("leader.elected %s epoch=%d holder=%s", self.name, epoch, self.owner)
        return await self._supervise(conn, body, LeaderContext(self.name, epoch))

    async def _supervise(
        self,
        conn: AsyncConnection | None,
        body: Callable[[LeaderContext], Awaitable[None]],
        ctx: LeaderContext,
    ) -> bool:
        task = asyncio.ensure_future(body(ctx))
        healthy = True
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=self.heartbeat_s)
                if task.done():
                    break
                if not await self._heartbeat(conn, ctx.epoch):
                    healthy = False
                    log.warning("leader.lost %s epoch=%d", self.name, ctx.epoch)
                    ctx.lost.set()
                    task.cancel()
                    # asyncio.wait, not `await task`: the body's CancelledError stays
                    # in the task, while a cancel of run() itself still propagates.
                    await asyncio.wait({task})
                    return False
        except BaseException:
            ctx.lost.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})  # second outer cancel: stop waiting, re-raise
            raise
        finally:
            if conn is not None:
                await asyncio.shield(_release(conn, self.name, healthy))
        exc = task.exception() if not task.cancelled() else None
        if exc is not None or task.cancelled():
            log.error("leader.body_failed %s: %r", self.name, exc)
            return False
        return True

    async def _heartbeat(self, conn: AsyncConnection | None, epoch: int) -> bool:
        stmt = (
            update(CoordLeader)
            .where(
                CoordLeader.name == self.name,
                CoordLeader.holder == self.owner,
                CoordLeader.epoch == epoch,
            )
            .execution_options(synchronize_session=False)
        )
        try:
            if conn is not None:
                res = await asyncio.wait_for(
                    conn.execute(stmt.values(heartbeat_at=db_utcnow(conn))), _HEARTBEAT_TIMEOUT_S
                )
                return res.rowcount == 1
            async with self._get_engine().begin() as c:
                res = await c.execute(stmt.values(heartbeat_at=db_utcnow(c)))
                return res.rowcount == 1
        except Exception as exc:
            log.warning("leader.heartbeat_failed %s: %r", self.name, exc)
            return False

    # -- SQLite --------------------------------------------------------------------

    async def _run_local(
        self, engine: AsyncEngine, body: Callable[[LeaderContext], Awaitable[None]]
    ) -> None:
        key = (id(asyncio.get_running_loop()), self.name)
        lock = _local_leaders.setdefault(key, asyncio.Lock())
        while True:
            async with lock:
                async with engine.begin() as c:
                    epoch = await _bump_epoch(c, self.name, self.owner)
                if await self._supervise(None, body, LeaderContext(self.name, epoch)):
                    return
            await asyncio.sleep(self._jittered(self.retry_s))


async def _bump_epoch(conn: AsyncConnection, name: str, owner: str) -> int:
    insert = pg_insert if is_postgres(conn) else sqlite_insert
    await conn.execute(
        insert(CoordLeader)
        .values(name=name, epoch=0)
        .on_conflict_do_nothing(index_elements=["name"])
    )
    now = db_utcnow(conn)
    res = await conn.execute(
        update(CoordLeader)
        .where(CoordLeader.name == name)
        .values(epoch=CoordLeader.epoch + 1, holder=owner, acquired_at=now, heartbeat_at=now)
        .returning(CoordLeader.epoch)
    )
    return int(res.scalar_one())


async def _release(conn: AsyncConnection, name: str, healthy: bool) -> None:
    if healthy:
        args, params = lock_args(LockNs.LEADER, name)
        try:
            await asyncio.wait_for(
                conn.execute(text(f"SELECT pg_advisory_unlock{args}"), params),
                _HEARTBEAT_TIMEOUT_S,
            )
        except Exception:
            healthy = False
    await _discard(conn, invalidate=not healthy)


async def _discard(conn: AsyncConnection, *, invalidate: bool) -> None:
    try:
        if invalidate:
            # Closing the backend frees a lock we can no longer unlock.
            await conn.invalidate()
    finally:
        await conn.close()
