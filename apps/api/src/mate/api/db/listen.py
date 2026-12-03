"""The process-wide Postgres LISTEN connection (03-bus §3.4, step B0).

One raw asyncpg connection per process, outside the SQLAlchemy pool, shared by
the bus (``mate_bus``) and the job queue (``mate_jobs_ready`` and friends):

- connects directly to the primary (``target_session_attrs=read-write``, and
  asserts ``NOT pg_is_in_recovery()``): LISTEN is impossible on a standby;
- fans every notification of a channel out to each subscriber's queue;
- probes the connection with ``SELECT 1`` every ``probe_s`` (a half-open socket
  after a failover is found within seconds, not after the TCP timeout);
- on any failure reconnects forever with full-jitter backoff (0.2 s -> 5 s),
  re-LISTENs every channel, then runs the ``on_reconnect`` callbacks so callers
  can backfill what they missed while disconnected.

Notifications sent while disconnected are lost by design: NOTIFY is only a
wake-up; the durable state is in tables, and ``on_reconnect`` is where callers
re-read it. Never started on SQLite (``get_pg_listener()`` returns None).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable

import asyncpg
from sqlalchemy.engine import make_url

from mate.api.config import get_settings
from mate.api.instance import application_name as app_name_for

log = logging.getLogger(__name__)

_BACKOFF_FIRST_S = 0.2
_BACKOFF_MAX_S = 5.0
_PROBE_TIMEOUT_S = 3.0
_CONNECT_TIMEOUT_S = 5
_CLOSED = object()


def listen_dsn(database_url: str) -> str:
    """A plain libpq DSN for asyncpg from an app ``DATABASE_URL`` (drops ``+driver``)."""
    url = make_url(database_url)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


class Subscription:
    """Notifications of one channel, as an async iterator of payload strings.

    Registered when created, so nothing sent after ``await ready()`` is missed
    while the listener is connected. ``close()`` (or leaving an ``async for``
    through ``aclose``) unsubscribes.
    """

    def __init__(self, listener: PgListener, channel: str) -> None:
        self._listener = listener
        self.channel = channel
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self._closed = False

    def deliver(self, item: object) -> None:
        self._queue.put_nowait(item)

    async def ready(self) -> None:
        """Wait until the channel is LISTENed on a live connection."""
        await self._listener.wait_listening(self.channel)

    def __aiter__(self) -> AsyncIterator[str]:
        return self

    async def __anext__(self) -> str:
        if self._closed:
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _CLOSED:
            self._closed = True
            raise StopAsyncIteration
        assert isinstance(item, str)
        return item

    async def aclose(self) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._listener.unsubscribe(self)


class PgListener:
    def __init__(
        self,
        dsn: str,
        *,
        application_name: str | None = None,
        probe_s: float = 5.0,
    ) -> None:
        self._dsn = dsn
        self._application_name = (application_name or app_name_for("listen"))[:63]
        self._probe_s = probe_s
        self._subs: dict[str, set[Subscription]] = {}
        self._reconnect_cbs: list[Callable[[], Awaitable[None]]] = []
        self._conn: asyncpg.Connection | None = None
        self._conn_lock = asyncio.Lock()  # asyncpg allows one operation at a time
        self._listening: set[str] = set()
        self._state_changed = asyncio.Condition()
        self._lost = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._connects = 0

    # ------------------------------------------------------------------ public

    @property
    def connected(self) -> bool:
        return self._conn is not None and not self._conn.is_closed()

    async def start(self) -> None:
        """Start connecting in the background; retries forever, never raises."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="pg-listener")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close_conn()
        for subs in self._subs.values():
            for sub in subs:
                sub.deliver(_CLOSED)
        self._subs.clear()

    def subscribe(self, channel: str) -> Subscription:
        """Subscribe to ``channel``; the first subscriber LISTENs on it."""
        sub = Subscription(self, str(channel))
        first = sub.channel not in self._subs
        self._subs.setdefault(sub.channel, set()).add(sub)
        if first and self.connected:
            asyncio.get_running_loop().create_task(self._listen(sub.channel))
        return sub

    def on_reconnect(self, cb: Callable[[], Awaitable[None]]) -> None:
        """Run ``cb`` after every reconnect, once all channels are LISTENed again."""
        self._reconnect_cbs.append(cb)

    # ---------------------------------------------------------------- internal

    def _notify(self, _conn: object, _pid: int, channel: str, payload: str) -> None:
        for sub in list(self._subs.get(channel, ())):
            sub.deliver(payload)

    def _terminated(self, _conn: object) -> None:
        self._lost.set()

    def unsubscribe(self, sub: Subscription) -> None:
        subs = self._subs.get(sub.channel)
        if subs is None:
            return
        subs.discard(sub)
        if not subs:
            del self._subs[sub.channel]
            if self.connected:
                asyncio.get_running_loop().create_task(self._unlisten(sub.channel))

    async def _listen(self, channel: str) -> None:
        try:
            async with self._conn_lock:
                conn = self._conn
                if conn is None or conn.is_closed() or channel in self._listening:
                    return
                await conn.add_listener(channel, self._notify)
                self._listening.add(channel)
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            log.warning("pg_listener.listen_failed", extra={"channel": channel, "error": repr(exc)})
            self._lost.set()
            return
        async with self._state_changed:
            self._state_changed.notify_all()

    async def _unlisten(self, channel: str) -> None:
        with contextlib.suppress(OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
            async with self._conn_lock:
                conn = self._conn
                if conn is None or conn.is_closed() or channel in self._subs:
                    return
                await conn.remove_listener(channel, self._notify)
                self._listening.discard(channel)

    async def wait_listening(self, channel: str) -> None:
        async with self._state_changed:
            await self._state_changed.wait_for(lambda: channel in self._listening)

    async def _connect(self) -> asyncpg.Connection:
        conn: asyncpg.Connection = await asyncpg.connect(
            self._dsn,
            timeout=_CONNECT_TIMEOUT_S,
            target_session_attrs="read-write",
            server_settings={
                "application_name": self._application_name,
                "tcp_keepalives_idle": "10",
                "tcp_keepalives_interval": "5",
                "tcp_keepalives_count": "3",
            },
        )
        try:
            if await conn.fetchval("SELECT pg_is_in_recovery()"):
                raise ConnectionError("LISTEN connection reached a standby")
            conn.add_termination_listener(self._terminated)
            for channel in list(self._subs):
                await conn.add_listener(channel, self._notify)
        except BaseException:
            await conn.close(timeout=1)
            raise
        return conn

    async def _close_conn(self) -> None:
        async with self._conn_lock:
            conn, self._conn = self._conn, None
            self._listening.clear()
        if conn is not None and not conn.is_closed():
            with contextlib.suppress(Exception):
                await conn.close(timeout=1)
            if not conn.is_closed():
                conn.terminate()

    async def _probe_until_lost(self) -> None:
        """Return when the connection is known dead."""
        while not self._lost.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._lost.wait(), self._probe_s)
            if self._lost.is_set():
                return
            try:
                async with self._conn_lock:
                    conn = self._conn
                    if conn is None or conn.is_closed():
                        return
                    await asyncio.wait_for(conn.fetchval("SELECT 1"), _PROBE_TIMEOUT_S)
            except (TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
                log.warning("pg_listener.probe_failed", extra={"error": repr(exc)})
                return

    async def _run(self) -> None:
        attempt = 0
        while True:
            try:
                conn = await self._connect()
            except (
                OSError,
                TimeoutError,
                ConnectionError,
                asyncpg.PostgresError,
                asyncpg.InterfaceError,
            ) as exc:
                delay = random.uniform(0, min(_BACKOFF_MAX_S, _BACKOFF_FIRST_S * 2**attempt))
                attempt += 1
                log.warning(
                    "pg_listener.connect_failed",
                    extra={"error": repr(exc), "retry_in_s": round(delay, 2)},
                )
                await asyncio.sleep(delay)
                continue
            attempt = 0
            self._lost.clear()
            async with self._conn_lock:
                self._conn = conn
                self._listening = set(self._subs)
            self._connects += 1
            async with self._state_changed:
                self._state_changed.notify_all()
            # Channels subscribed while connecting were LISTENed in _connect or get
            # picked up here.
            for channel in list(self._subs):
                if channel not in self._listening:
                    await self._listen(channel)
            if self._connects > 1:
                log.info("pg_listener.reconnected")
                for cb in list(self._reconnect_cbs):
                    try:
                        await cb()
                    except Exception:
                        log.exception("pg_listener.on_reconnect_failed")
            await self._probe_until_lost()
            await self._close_conn()


_listener: PgListener | None = None


def get_pg_listener() -> PgListener | None:
    """The process-wide listener, or None when the database is not PostgreSQL."""
    global _listener
    if _listener is None:
        settings = get_settings()
        url = settings.bus_listen_database_url or settings.database_url
        if make_url(url).get_backend_name() != "postgresql":
            return None
        _listener = PgListener(listen_dsn(url), probe_s=settings.bus_listen_probe_s)
    return _listener


async def reset_pg_listener() -> None:
    """Stop and forget the process-wide listener (lifespan shutdown, tests)."""
    global _listener
    listener, _listener = _listener, None
    if listener is not None:
        await listener.stop()
