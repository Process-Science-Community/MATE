"""Real Postgres-backed buses for tests of any track (03-bus §4.1).

`pg_bus(db)` yields a started `EventBus` on `PostgresBackend` against the test
database; `bus_listener(db)` yields a NOTIFY subscription on `mate_bus`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mate.api.db.ha_ids import Channel
from mate.api.db.listen import PgListener, Subscription, listen_dsn
from mate.api.events import EventBus
from mate.api.events.pg_backend import PgBusConfig, PostgresBackend

from ._db import PgDatabase


@contextlib.asynccontextmanager
async def pg_engine(db: PgDatabase, *, url: str | None = None) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(url or db.url("asyncpg"), pool_size=2, max_overflow=2)
    try:
        yield engine
    finally:
        await engine.dispose()


@contextlib.asynccontextmanager
async def pg_bus(
    db: PgDatabase, cfg: PgBusConfig | None = None, *, url: str | None = None
) -> AsyncIterator[EventBus]:
    async with pg_engine(db, url=url) as engine:
        bus = EventBus(PostgresBackend(engine, cfg))
        await bus.start()
        try:
            yield bus
        finally:
            await bus.stop(drain_s=5)


@contextlib.asynccontextmanager
async def bus_listener(db: PgDatabase) -> AsyncIterator[Subscription]:
    listener = PgListener(listen_dsn(db.url()), application_name="listen:bus-test", probe_s=1)
    await listener.start()
    sub = listener.subscribe(Channel.BUS)
    try:
        await sub.ready()
        yield sub
    finally:
        await listener.stop()


async def next_body(sub: Subscription, timeout_s: float = 5.0) -> dict[str, Any]:
    import asyncio

    return json.loads(await asyncio.wait_for(sub.__anext__(), timeout_s))
