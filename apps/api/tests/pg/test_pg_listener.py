"""The shared LISTEN connection (03-bus §3.4, step B0) against a real Postgres."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from mate.api.db.listen import PgListener, Subscription, listen_dsn

from ._db import PgDatabase
from ._proxy import FlakyProxy

CHANNEL = "mate_bus"


async def _next(sub: Subscription, timeout_s: float = 5.0) -> str:
    return await asyncio.wait_for(sub.__anext__(), timeout_s)


async def _wait(pred: object, timeout_s: float, what: str) -> None:
    assert callable(pred)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not pred():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


@pytest.fixture
async def listener(pg_db: PgDatabase) -> AsyncIterator[PgListener]:
    lst = PgListener(listen_dsn(pg_db.url()), application_name="listen:b0-test", probe_s=0.2)
    await lst.start()
    yield lst
    await lst.stop()


async def test_listener_delivers_notify_to_every_subscriber_of_a_channel(
    pg_db: PgDatabase, listener: PgListener
) -> None:
    """Bus and job queue share one connection: each subscriber sees every payload,
    and other channels do not leak in."""
    a, b = listener.subscribe(CHANNEL), listener.subscribe(CHANNEL)
    other = listener.subscribe("mate_jobs_ready")
    for s in (a, b, other):
        await asyncio.wait_for(s.ready(), 10)
    await pg_db.execute(f"NOTIFY {CHANNEL}, 'one'")
    await pg_db.execute("NOTIFY mate_jobs_ready, 'job'")
    assert await _next(a) == "one"
    assert await _next(b) == "one"
    assert await _next(other) == "job"


async def test_listener_relistens_and_calls_on_reconnect_after_pg_terminate_backend(
    pg_db: PgDatabase, listener: PgListener
) -> None:
    """After a failover kills the session, every channel is LISTENed again and the
    callers get their backfill hook; without that, cross-pod wake-ups stop."""
    reconnected = asyncio.Event()

    async def on_reconnect() -> None:
        reconnected.set()

    listener.on_reconnect(on_reconnect)
    sub = listener.subscribe(CHANNEL)
    await asyncio.wait_for(sub.ready(), 10)
    killed = await pg_db.terminate_backends(application_name="b0-test")
    assert killed == 1
    await asyncio.wait_for(reconnected.wait(), 15)
    await asyncio.wait_for(sub.ready(), 10)
    await pg_db.execute(f"NOTIFY {CHANNEL}, 'after'")
    assert await _next(sub) == "after"


async def test_listener_survives_proxy_outage(pg_db: PgDatabase, pg_proxy: FlakyProxy) -> None:
    """A dead primary (connections reset, new ones refused) is detected and the
    listener comes back by itself once the database is reachable again."""
    reconnected = asyncio.Event()

    async def on_reconnect() -> None:
        reconnected.set()

    lst = PgListener(
        listen_dsn(pg_db.url(port=pg_proxy.port)),
        application_name="listen:b0-proxy",
        probe_s=0.2,
    )
    lst.on_reconnect(on_reconnect)
    await lst.start()
    try:
        sub = lst.subscribe(CHANNEL)
        await asyncio.wait_for(sub.ready(), 10)
        with pg_proxy.outage():
            await _wait(lambda: not lst.connected, 10, "the listener to notice the outage")
            await _wait(lambda: pg_proxy.connections_refused >= 1, 10, "a reconnect attempt")
        await asyncio.wait_for(reconnected.wait(), 15)
        await asyncio.wait_for(sub.ready(), 10)
        await pg_db.execute(f"NOTIFY {CHANNEL}, 'back'")
        assert await _next(sub) == "back"
    finally:
        await lst.stop()
