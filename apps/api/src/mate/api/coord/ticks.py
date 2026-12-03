"""Tick claims: periodic singletons, at most one run per interval cluster-wide
(04-state-storage §3.2.4).

A ``scheduler_ticks`` row per tick holds ``next_due_at`` on the DB clock. Claiming is
one conditional ``UPDATE ... WHERE next_due_at <= now RETURNING``: of any number of
pods polling at once, exactly one gets the row back. A pod that dies mid-run skips
that run until the next interval (ticked work is idempotent maintenance). No state
lives outside the row, so a failover needs no hand-over.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import DateTime, literal, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from mate.api.config import get_settings
from mate.api.db.dialect import db_utcnow, db_utcnow_plus
from mate.api.db.engine import get_engine
from mate.api.db.models import SchedulerTick
from mate.api.db.resilience import with_db_retry
from mate.api.db.upsert import upsert_insert
from mate.api.instance import instance_id

log = logging.getLogger(__name__)

# Jitter on the poll interval (`settings.tick_poll_s`, TICK_POLL_S, 04 §4.5).
_JITTER = 0.2
_ERROR_MAX = 500  # scheduler_ticks.last_error is VARCHAR(500)
ALL_ROLES = frozenset({"all", "api", "worker"})


@dataclass(frozen=True)
class Tick:
    name: str
    interval: timedelta
    fn: Callable[[], Awaitable[None]]
    roles: frozenset[str] = ALL_ROLES  # matched against the process role (MATE_ROLE)
    timeout: float = 300.0
    # Delay of the very first run after the row is created (fresh database). Zero
    # runs it at once; a periodic job that must not fire on an empty boot (the
    # metadata backup) waits one interval, like the loop it replaced.
    first_run_after: timedelta = timedelta(0)


def _sessions(engine: AsyncEngine | None) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine if engine is not None else get_engine(), expire_on_commit=False
    )


def _seconds(interval: timedelta) -> int:
    s = int(interval.total_seconds())
    if s < 1:
        raise ValueError(f"tick interval must be >= 1 s, got {interval}")
    return s


def _now(session: AsyncSession, now: datetime | None) -> ColumnElement[datetime]:
    return db_utcnow(session) if now is None else literal(now, DateTime())


def _now_plus(session: AsyncSession, now: datetime | None, s: int) -> ColumnElement[datetime]:
    if now is None:
        return db_utcnow_plus(session, s)
    return literal(now + timedelta(seconds=s), DateTime())


async def ensure_tick(
    name: str,
    interval: timedelta,
    *,
    first_run_after: timedelta = timedelta(0),
    engine: AsyncEngine | None = None,
) -> None:
    """Create the tick row if missing (due after ``first_run_after``, default now);
    keep ``interval_s`` current. An existing row's due time is never moved."""
    s = _seconds(interval)
    delay = int(first_run_after.total_seconds())
    async with _sessions(engine)() as session:
        due = db_utcnow_plus(session, delay) if delay > 0 else db_utcnow(session)
        ins = (
            upsert_insert(session, SchedulerTick.__table__)
            .values(name=name, interval_s=s, next_due_at=due, run_count=0)
            .on_conflict_do_nothing(index_elements=["name"])
        )
        await session.execute(ins)
        await session.execute(
            update(SchedulerTick)
            .where(SchedulerTick.name == name, SchedulerTick.interval_s != s)
            .values(interval_s=s)
        )
        await session.commit()


async def claim_tick(
    name: str,
    interval: timedelta,
    *,
    now: datetime | None = None,
    engine: AsyncEngine | None = None,
    owner: str | None = None,
) -> bool:
    """True when this process won the run that is due now (and moved the row on).

    ``now`` overrides the DB clock (naive UTC), for tests that step time; ``engine``
    and ``owner`` default to the app pool and ``instance_id()``.
    """
    s = _seconds(interval)
    async with _sessions(engine)() as session:
        stmt = (
            update(SchedulerTick)
            .where(SchedulerTick.name == name, SchedulerTick.next_due_at <= _now(session, now))
            .values(
                next_due_at=_now_plus(session, now, s),
                last_owner=owner or instance_id(),
                last_started_at=_now(session, now),
                run_count=SchedulerTick.run_count + 1,
                last_error=None,
            )
            .returning(SchedulerTick.run_count)
        )
        won = (await session.execute(stmt)).first() is not None
        await session.commit()
        return won


async def finish_tick(
    name: str,
    *,
    error: str | None,
    engine: AsyncEngine | None = None,
    owner: str | None = None,
) -> None:
    """Record the end of this process's run (only if it still owns the row)."""
    async with _sessions(engine)() as session:
        await session.execute(
            update(SchedulerTick)
            .where(SchedulerTick.name == name, SchedulerTick.last_owner == (owner or instance_id()))
            .values(
                last_finished_at=db_utcnow(session),
                last_error=None if error is None else error[:_ERROR_MAX],
            )
        )
        await session.commit()


async def trigger_tick(name: str, *, engine: AsyncEngine | None = None) -> None:
    """Admin "run now": make the tick due; the next poll of any pod claims it."""
    async with _sessions(engine)() as session:
        await session.execute(
            update(SchedulerTick)
            .where(SchedulerTick.name == name)
            .values(next_due_at=db_utcnow(session))
        )
        await session.commit()


def process_role() -> str:
    """``settings.role`` (``MATE_ROLE``) once the jobs track adds it; ``all`` until then."""
    role = getattr(get_settings(), "role", None)
    return role if isinstance(role, str) and role else "all"


@dataclass
class _Entry:
    tick: Tick
    ensured: bool = False
    running: asyncio.Task[None] | None = None


@dataclass
class TickScheduler:
    """One per process: polls registered ticks whose roles include this role.

    Each poll claims every due tick and runs its body in its own task under
    ``asyncio.wait_for(tick.timeout)``. DB errors in the loop are logged and retried
    on the next poll; the loop itself never dies.
    """

    role: str | None = None
    poll_s: float | None = None  # None: settings.tick_poll_s
    engine: AsyncEngine | None = None
    owner: str | None = None
    _entries: dict[str, _Entry] = field(default_factory=dict[str, _Entry], init=False)
    _loop_task: asyncio.Task[None] | None = field(default=None, init=False)
    _stopping: asyncio.Event = field(default_factory=asyncio.Event, init=False)

    def register(self, tick: Tick) -> None:
        if self._loop_task is not None:
            raise RuntimeError("register ticks before TickScheduler.start()")
        if tick.name in self._entries:
            raise ValueError(f"tick {tick.name!r} registered twice")
        _seconds(tick.interval)
        self._entries[tick.name] = _Entry(tick)

    @property
    def names(self) -> list[str]:
        return sorted(self._entries)

    async def start(self) -> None:
        if self._loop_task is None:
            self._stopping = asyncio.Event()
            self._loop_task = asyncio.create_task(self._run(), name="tick-scheduler")

    async def stop(self, grace: float = 5.0) -> None:
        """Stop polling, give running tick bodies ``grace`` s, then cancel them.

        The poll loop is asked to stop and finishes the claim it is in rather than
        being cancelled mid-statement: a DB call cancelled half-way can leave its
        connection checked out inside a transaction (on SQLite: the write lock).
        Only a poll still stuck after ``grace`` (DB retries in an outage) is cancelled.
        """
        loop_task, self._loop_task = self._loop_task, None
        if loop_task is not None:
            self._stopping.set()
            _done, pending = await asyncio.wait({loop_task}, timeout=grace)
            if pending:
                loop_task.cancel()
                await asyncio.wait({loop_task})  # a cancel of stop() itself propagates
        running = [e.running for e in self._entries.values() if e.running is not None]
        if running:
            _done, pending = await asyncio.wait(running, timeout=grace)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending)

    async def poll_once(self) -> list[str]:
        """Claim and start every due tick for this role; return the names started."""
        role = self.role or process_role()
        started: list[str] = []
        for entry in self._entries.values():
            tick = entry.tick
            if self._stopping.is_set():
                break  # stop() was called: claim nothing more
            if role not in tick.roles:
                continue
            if entry.running is not None and not entry.running.done():
                continue  # previous run still going here; never overlap ourselves
            try:
                if not entry.ensured:
                    await with_db_retry(
                        functools.partial(
                            ensure_tick,
                            tick.name,
                            tick.interval,
                            first_run_after=tick.first_run_after,
                            engine=self.engine,
                        ),
                        op=f"tick.ensure:{tick.name}",
                    )
                    entry.ensured = True
                # A claim whose commit acknowledgement was lost is retried and then
                # finds the row moved on: that run is skipped, never doubled.
                won = await with_db_retry(
                    functools.partial(
                        claim_tick, tick.name, tick.interval, engine=self.engine, owner=self.owner
                    ),
                    op=f"tick.claim:{tick.name}",
                )
            except Exception as exc:
                log.warning("tick.db_error %s: %r", tick.name, exc)
                continue
            if not won:
                log.debug("tick.not_due %s", tick.name)
            else:
                log.info("tick.claimed %s", tick.name)
                entry.running = asyncio.create_task(self._execute(tick), name=f"tick:{tick.name}")
                started.append(tick.name)
        return started

    async def _execute(self, tick: Tick) -> None:
        error: str | None = None
        try:
            await asyncio.wait_for(tick.fn(), tick.timeout)
        except TimeoutError:
            error = f"timeout after {tick.timeout:g}s"
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        except Exception as exc:
            log.exception("tick.failed %s", tick.name)
            error = repr(exc)
        finally:
            try:
                await asyncio.shield(
                    with_db_retry(
                        functools.partial(
                            finish_tick,
                            tick.name,
                            error=error,
                            engine=self.engine,
                            owner=self.owner,
                        ),
                        op=f"tick.finish:{tick.name}",
                    )
                )
            except Exception as exc:
                log.warning("tick.finish_failed %s: %r", tick.name, exc)

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.poll_once()
            except Exception:  # pragma: no cover - poll_once already isolates ticks
                log.exception("tick.poll_failed")
            poll_s = self.poll_s if self.poll_s is not None else get_settings().tick_poll_s
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stopping.wait(), poll_s * random.uniform(1 - _JITTER, 1 + _JITTER)
                )


_scheduler: TickScheduler | None = None


def get_tick_scheduler() -> TickScheduler:
    """The process's scheduler. Tracks register ticks before the lifespan starts it."""
    global _scheduler
    if _scheduler is None:
        _scheduler = TickScheduler()
    return _scheduler


def set_tick_scheduler(scheduler: TickScheduler | None) -> None:
    """Install (lifespan start) or drop (teardown) the process's scheduler, so a
    second lifespan in one process (tests) starts from an empty registry."""
    global _scheduler
    _scheduler = scheduler
