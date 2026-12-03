"""Advisory locks across processes (04-state-storage §3.2.3).

``advisory_lock`` (async) and ``advisory_lock_sync`` (threads) take a session-level
``pg_try_advisory_lock(ns, hashtext(key))`` on a dedicated coord / sync pool
connection. A watchdog pings that connection; when it dies (failover,
``pg_terminate_backend``, network) the lock is gone server-side, so the handle is
marked lost and, for the async form, the body is cancelled and the block raises
``LockLost``. A lock is a mutual-exclusion optimisation: the body's DB writes must
stay correct (idempotent or fenced) if it is re-run after ``LockLost``.

``xact_lock`` / ``try_xact_lock`` take a transaction-scoped lock in the caller's
session (no extra connection, freed at commit/rollback).

SQLite (lite, tests): one process, so only the process-local layer exists; async
and sync holders of the same key exclude each other through one ``threading.Lock``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from mate.api.config import get_settings
from mate.api.db.dialect import is_postgres
from mate.api.db.engine import get_coord_engine, get_sync_engine
from mate.api.db.ha_ids import LockNs, lock_args

log = logging.getLogger(__name__)

# Per-ping watchdog timeout; the ping interval is `settings.coord_lock_ping_s`
# (COORD_LOCK_PING_S, 04 §4.5).
_PING_TIMEOUT_S = 3.0
_UNLOCK_TIMEOUT_S = 3.0
_BACKOFF_START_S = 0.05
_BACKOFF_MAX_S = 1.0
_LOCAL_POLL_MAX_S = 0.05  # SQLite: async waiter polling a thread-held key


class LockTimeout(Exception):  # noqa: N818 - name fixed by the 04 §4.1 interface
    """The lock was not acquired within ``timeout`` seconds."""


class LockLost(Exception):  # noqa: N818 - name fixed by the 04 §4.1 interface
    """The lock's connection died while the body ran; another holder may exist now."""


class LockHandle(Protocol):
    lost: asyncio.Event

    def check(self) -> None:
        """Raise ``LockLost`` if the lock has been lost."""
        ...


class SyncLockHandle(Protocol):
    lost: threading.Event

    def check(self) -> None:
        """Raise ``LockLost`` if the lock has been lost."""
        ...


def _describe(ns: LockNs, key: str) -> str:
    return f"{ns.name}:{key}"


@dataclass
class _AsyncHandle:
    ns: LockNs
    key: str
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_sent: bool = False

    def check(self) -> None:
        if self.lost.is_set():
            raise LockLost(_describe(self.ns, self.key))


@dataclass
class _SyncHandle:
    ns: LockNs
    key: str
    lost: threading.Event = field(default_factory=threading.Event)

    def check(self) -> None:
        if self.lost.is_set():
            raise LockLost(_describe(self.ns, self.key))


# --------------------------------------------------------------------------- #
# Process-local layer: same-process contention never costs a connection.
# --------------------------------------------------------------------------- #

_SQLITE_SCOPE = 0  # SQLite: one gate per key for the whole process (async + sync)


@dataclass
class _Gate[L]:
    lock: L
    users: int = 0


_registry_lock = threading.Lock()
_thread_gates: dict[tuple[int, int, str], _Gate[threading.Lock]] = {}
_async_gates: dict[tuple[int, int, int, str], _Gate[asyncio.Lock]] = {}


@contextlib.contextmanager
def _thread_gate(scope: int, ns: LockNs, key: str) -> Generator[threading.Lock]:
    k = (scope, int(ns), key)
    with _registry_lock:
        gate = _thread_gates.get(k)
        if gate is None:
            gate = _thread_gates[k] = _Gate(threading.Lock())
        gate.users += 1
    try:
        yield gate.lock
    finally:
        with _registry_lock:
            gate.users -= 1
            if gate.users == 0:
                del _thread_gates[k]


@contextlib.contextmanager
def _async_gate(scope: int, ns: LockNs, key: str) -> Generator[asyncio.Lock]:
    # asyncio.Lock binds to one loop: key by loop as well.
    k = (id(asyncio.get_running_loop()), scope, int(ns), key)
    with _registry_lock:
        gate = _async_gates.get(k)
        if gate is None:
            gate = _async_gates[k] = _Gate(asyncio.Lock())
        gate.users += 1
    try:
        yield gate.lock
    finally:
        with _registry_lock:
            gate.users -= 1
            if gate.users == 0:
                del _async_gates[k]


def _remaining(deadline: float | None, now: float) -> float | None:
    return None if deadline is None else deadline - now


async def _poll_thread_lock(lock: threading.Lock, deadline: float | None, what: str) -> None:
    """Take a ``threading.Lock`` from async code without blocking the loop."""
    loop = asyncio.get_running_loop()
    delay = 0.005
    while not lock.acquire(blocking=False):
        left = _remaining(deadline, loop.time())
        if left is not None and left <= 0:
            raise LockTimeout(what)
        await asyncio.sleep(delay if left is None else min(delay, left))
        delay = min(delay * 2, _LOCAL_POLL_MAX_S)


# --------------------------------------------------------------------------- #
# Async session lock
# --------------------------------------------------------------------------- #


async def _try_lock_until(
    conn: AsyncConnection, ns: LockNs, key: str, deadline: float | None
) -> None:
    args, params = lock_args(ns, key)
    stmt = text(f"SELECT pg_try_advisory_lock{args}")
    loop = asyncio.get_running_loop()
    delay = _BACKOFF_START_S
    while True:
        if (await conn.execute(stmt, params)).scalar_one():
            return
        left = _remaining(deadline, loop.time())
        if left is not None and left <= 0:
            raise LockTimeout(_describe(ns, key))
        await asyncio.sleep(delay if left is None else min(delay, left))
        delay = min(delay * 2, _BACKOFF_MAX_S)


async def _watchdog(
    conn: AsyncConnection, handle: _AsyncHandle, body: asyncio.Task[object], ping_s: float
) -> None:
    while True:
        await asyncio.sleep(ping_s)
        try:
            await asyncio.wait_for(conn.exec_driver_sql("SELECT 1"), _PING_TIMEOUT_S)
        except Exception as exc:  # any failure means the session (and its lock) may be gone
            log.warning("coord.lock_lost %s: %r", _describe(handle.ns, handle.key), exc)
            handle.lost.set()
            handle.cancel_sent = True
            body.cancel(msg="advisory lock lost")
            return


async def _release(conn: AsyncConnection, ns: LockNs, key: str, lost: bool) -> None:
    args, params = lock_args(ns, key)
    try:
        if not lost:
            try:
                await asyncio.wait_for(
                    conn.execute(text(f"SELECT pg_advisory_unlock{args}"), params),
                    _UNLOCK_TIMEOUT_S,
                )
            except Exception:
                lost = True
        if lost:
            # Closing the backend releases a lock we could not unlock.
            await conn.invalidate()
    finally:
        await conn.close()


@contextlib.asynccontextmanager
async def advisory_lock(
    ns: LockNs,
    key: str,
    *,
    timeout: float | None = 30.0,
    engine: AsyncEngine | None = None,
    ping_s: float | None = None,
) -> AsyncGenerator[LockHandle]:
    """Hold ``(ns, hashtext(key))`` across processes for the block.

    Raises ``LockTimeout`` when not acquired within ``timeout`` (``None`` = wait
    forever) and ``LockLost`` when the lock connection died while the body ran (the
    body is cancelled at its next await). ``engine`` defaults to the coord pool.
    """
    eng = engine if engine is not None else get_coord_engine()
    ping = ping_s if ping_s is not None else get_settings().coord_lock_ping_s
    pg = is_postgres(eng)
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    what = _describe(ns, key)
    scope = id(eng.sync_engine) if pg else _SQLITE_SCOPE
    with _async_gate(scope, ns, key) as local:
        left = _remaining(deadline, loop.time())
        try:
            async with asyncio.timeout(left):
                await local.acquire()
        except TimeoutError:
            raise LockTimeout(what) from None
        try:
            if not pg:
                with _thread_gate(_SQLITE_SCOPE, ns, key) as tlock:
                    await _poll_thread_lock(tlock, deadline, what)
                    try:
                        yield _AsyncHandle(ns, key)
                    finally:
                        tlock.release()
                return
            async with contextlib.AsyncExitStack() as stack:
                conn = await eng.connect()
                stack.push_async_callback(conn.close)
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                await _try_lock_until(conn, ns, key, deadline)
                stack.pop_all()  # from here on _cleanup owns the connection
            task = asyncio.current_task()
            assert task is not None
            handle = _AsyncHandle(ns, key)
            watchdog = asyncio.create_task(_watchdog(conn, handle, task, ping))
            delivered = False
            remaining = 0
            try:
                yield handle
            except asyncio.CancelledError:
                if not handle.cancel_sent:
                    raise
                delivered = True
            finally:
                watchdog.cancel()
                if handle.cancel_sent:
                    if not delivered:
                        # The body finished before our cancel reached it: consume it
                        # here (Python 3.12's uncancel() keeps a pending cancel).
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.sleep(0)
                    remaining = task.uncancel()
                # Shielded: an outside cancel must not leave the lock held on a
                # pooled connection.
                await asyncio.shield(asyncio.ensure_future(_cleanup(watchdog, conn, handle)))
            if handle.cancel_sent:
                if remaining > 0:  # also cancelled from outside: that wins
                    raise asyncio.CancelledError
                raise LockLost(what)
        finally:
            local.release()


async def _cleanup(watchdog: asyncio.Task[None], conn: AsyncConnection, h: _AsyncHandle) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await watchdog
    await _release(conn, h.ns, h.key, h.lost.is_set())


# --------------------------------------------------------------------------- #
# Transaction locks
# --------------------------------------------------------------------------- #


async def xact_lock(session: AsyncSession, ns: LockNs, key: str) -> None:
    """``pg_advisory_xact_lock`` in the caller's transaction (blocking until granted).

    Freed at commit/rollback. SQLite: no-op (it serialises writers anyway).
    """
    if not is_postgres(session):
        return
    args, params = lock_args(ns, key)
    await session.execute(text(f"SELECT pg_advisory_xact_lock{args}"), params)


async def try_xact_lock(session: AsyncSession, ns: LockNs, key: str) -> bool:
    """Non-blocking ``xact_lock``: True when granted. SQLite: always True."""
    if not is_postgres(session):
        return True
    args, params = lock_args(ns, key)
    got = (
        await session.execute(text(f"SELECT pg_try_advisory_xact_lock{args}"), params)
    ).scalar_one()
    return bool(got)


# --------------------------------------------------------------------------- #
# Sync session lock (worker threads, child processes)
# --------------------------------------------------------------------------- #


def _sync_watchdog(
    conn: Connection, handle: _SyncHandle, stop: threading.Event, ping_s: float
) -> Callable[[], None]:
    def run() -> None:
        while not stop.wait(ping_s):
            try:
                conn.exec_driver_sql("SELECT 1")
            except Exception as exc:
                log.warning("coord.lock_lost %s: %r", _describe(handle.ns, handle.key), exc)
                handle.lost.set()
                return

    return run


def _sync_try_lock_until(conn: Connection, ns: LockNs, key: str, deadline: float | None) -> None:
    args, params = lock_args(ns, key)
    stmt = text(f"SELECT pg_try_advisory_lock{args}")
    delay = _BACKOFF_START_S
    while True:
        if conn.execute(stmt, params).scalar_one():
            return
        left = _remaining(deadline, time.monotonic())
        if left is not None and left <= 0:
            raise LockTimeout(_describe(ns, key))
        time.sleep(delay if left is None else min(delay, left))
        delay = min(delay * 2, _BACKOFF_MAX_S)


def _sync_release(conn: Connection, ns: LockNs, key: str, lost: bool) -> None:
    args, params = lock_args(ns, key)
    try:
        if not lost:
            try:
                conn.execute(text(f"SELECT pg_advisory_unlock{args}"), params)
            except Exception:
                lost = True
        if lost:
            conn.invalidate()
    finally:
        conn.close()


@contextlib.contextmanager
def advisory_lock_sync(
    ns: LockNs,
    key: str,
    *,
    timeout: float | None = 30.0,
    engine: Engine | None = None,
    ping_s: float | None = None,
) -> Generator[SyncLockHandle]:
    """``advisory_lock`` for threads, on the sync pool.

    Threads cannot be cancelled: the watchdog only sets ``handle.lost``, so the body
    calls ``handle.check()`` right before its commit step.
    """
    eng = engine if engine is not None else get_sync_engine()
    ping = ping_s if ping_s is not None else get_settings().coord_lock_ping_s
    pg = is_postgres(eng)
    deadline = None if timeout is None else time.monotonic() + timeout
    what = _describe(ns, key)
    with _thread_gate(id(eng) if pg else _SQLITE_SCOPE, ns, key) as local:
        if not local.acquire(timeout=-1 if timeout is None else max(timeout, 0.0)):
            raise LockTimeout(what)
        try:
            if not pg:
                yield _SyncHandle(ns, key)
                return
            conn = eng.connect().execution_options(isolation_level="AUTOCOMMIT")
            try:
                _sync_try_lock_until(conn, ns, key, deadline)
            except BaseException:
                conn.close()
                raise
            handle = _SyncHandle(ns, key)
            stop = threading.Event()
            dog = threading.Thread(
                target=_sync_watchdog(conn, handle, stop, ping),
                name=f"coord-lock-{what}"[:60],
                daemon=True,
            )
            dog.start()
            try:
                yield handle
            finally:
                stop.set()
                dog.join()
                _sync_release(conn, ns, key, handle.lost.is_set())
        finally:
            local.release()
