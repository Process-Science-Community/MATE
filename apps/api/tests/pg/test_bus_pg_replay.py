"""SSE replay on Postgres and bus retention (03-bus §3.6, step B5), on a real
Postgres and real `mate-api` processes."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from mate.api.events import Cursor, EventBus, EventEnvelope
from mate.api.events.pg_backend import PgBusConfig, PostgresBackend

from ..conftest import TEST_USER_ID
from ._db import PgDatabase
from .bus_fixtures import pg_bus
from .harness import Cluster, Instance

ME = TEST_USER_ID
OTHER = "00000000-0000-7000-8000-0000000000ff"
_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"


def _backend(bus: EventBus) -> PostgresBackend:
    backend = bus._backend  # pyright: ignore[reportPrivateUsage]
    assert isinstance(backend, PostgresBackend)
    return backend


async def _commit(bus: EventBus, user_id: str, n: int) -> EventEnvelope:
    sm = async_sessionmaker(_backend(bus)._engine)  # pyright: ignore[reportPrivateUsage]
    async with sm() as session:
        [env] = await bus.publish_and_commit(session, [("log.ready", {"user_id": user_id, "n": n})])
    return env


async def _wait(pred: Any, timeout_s: float, what: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not await pred():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.05)


async def _is(value: Any, expected: object) -> bool:
    return await value == expected


async def _sse(
    c: httpx.AsyncClient, n: int, *, last_event_id: str | None = None, timeout_s: float = 20
) -> list[dict[str, Any]]:
    """The first `n` non-comment frames of `GET /api/v1/events` (topic `*`)."""
    headers = {"Last-Event-ID": last_event_id} if last_event_id else {}
    frames: list[dict[str, Any]] = []

    async def _read() -> None:
        async with c.stream("GET", "/api/v1/events", headers=headers) as resp:
            assert resp.status_code == 200
            frame: dict[str, Any] = {}
            async for line in resp.aiter_lines():
                if line:
                    key, _, value = line.partition(":")
                    if key:
                        frame[key] = value.lstrip(" ")
                    continue
                if frame:
                    if "data" in frame:
                        frame["data"] = json.loads(frame["data"])
                    frames.append(frame)
                    frame = {}
                    if len(frames) == n:
                        return

    await asyncio.wait_for(_read(), timeout_s)
    return frames


async def _import(inst: Instance, token: str) -> str:
    async with inst.client(token) as c:
        with _FIXTURE.open("rb") as fh:
            resp = await c.post(
                "/api/v1/event-logs", files={"file": ("sample.xes", fh, "application/xml")}
            )
    assert resp.status_code == 202, resp.text
    return str(resp.json()["job_id"])


async def test_sse_replays_missed_durable_events_across_instances_and_tenants(
    pg_db: PgDatabase, cluster: Cluster
) -> None:
    """A client that reconnects to another pod with its cursor gets exactly the
    durable events of its own tenant committed while it was away (here raised
    on a different instance), in id order, and nothing of another tenant's."""
    env = {"BUS_BACKEND": "postgres"}
    a = await cluster.start("a", env=env)
    b = await cluster.start("b", env=env)
    me, other = str(uuid.uuid4()), str(uuid.uuid4())
    async with b.client(cluster.token(me)) as c:
        [hello] = await _sse(c, 1)
    assert hello["event"] == "hello"
    cursor = Cursor.parse(hello["id"])
    assert cursor is not None

    await _import(a, cluster.token(me))
    await _import(a, cluster.token(other))

    async def both_done() -> bool:
        n = await pg_db.fetchval(
            "SELECT count(*) FROM bus_events WHERE topic = 'job.completed' AND user_id IN ($1, $2)",
            me,
            other,
        )
        return n == 2

    await _wait(both_done, 60, "both imports to complete")
    mine = [
        r["id"]
        for r in await pg_db.fetch(
            "SELECT id FROM bus_events WHERE user_id = $1 AND id > $2 ORDER BY id", me, cursor.id
        )
    ]
    assert len(mine) >= 4  # queued, started, log.imported, completed at least

    async with b.client(cluster.token(me)) as c:
        replayed = await _sse(c, len(mine), last_event_id=hello["id"])
    assert [Cursor.parse(f["id"]) for f in replayed] == [Cursor(cursor.epoch, i) for i in mine]
    assert all(f["data"]["payload"]["user_id"] == me for f in replayed)
    topics = {f["data"]["topic"] for f in replayed}
    assert {"job.queued", "log.imported", "job.completed"} <= topics


async def test_sse_reset_when_cursor_below_low_watermark(pg_db: PgDatabase) -> None:
    """Retention (its own loop, as in every pod) deletes expired rows and
    raises the low watermark; a cursor below it cannot be resumed losslessly
    and resets, one at it still replays."""
    cfg = PgBusConfig(retention_minutes=60, retention_every_s=0.05)
    async with pg_bus(pg_db, cfg) as bus:
        e1, e2, e3 = [await _commit(bus, ME, n) for n in (1, 2, 3)]
        assert e1.id is not None and e2.id is not None and e3.id is not None
        await pg_db.execute(
            "UPDATE bus_events SET created_at = created_at - interval '2 hours' WHERE id <= $1",
            e2.id,
        )

        async def expired_gone() -> bool:
            return await pg_db.fetchval("SELECT count(*) FROM bus_events") == 1

        await _wait(expired_gone, 10, "the retention loop to delete expired rows")
        assert await pg_db.fetchval("SELECT low_watermark FROM bus_meta WHERE id = 1") == e2.id

        below = await bus.replay(
            user_id=ME, patterns=["*"], after=Cursor(bus.epoch, e1.id), limit=100
        )
        assert below.reset and below.events == [] and below.head == e3.id
        at = await bus.replay(user_id=ME, patterns=["*"], after=Cursor(bus.epoch, e2.id), limit=100)
        assert not at.reset and [e.payload["n"] for e in at.events] == [3]

        # A quiet hour later retention has emptied the table. The newest cursor
        # is still valid: head must not fall back to 0 (a "future" cursor).
        await pg_db.execute("UPDATE bus_events SET created_at = created_at - interval '2 hours'")
        await _wait(
            lambda: _is(pg_db.fetchval("SELECT count(*) FROM bus_events"), 0), 10, "an empty table"
        )
        quiet = await bus.replay(
            user_id=ME, patterns=["*"], after=Cursor(bus.epoch, e3.id), limit=100
        )
        assert not quiet.reset and quiet.events == [] and quiet.head == e3.id


async def test_sse_reset_when_replay_exceeds_limit(pg_db: PgDatabase) -> None:
    """Only the viewer's rows count toward the limit (filtered in SQL)."""
    async with pg_bus(pg_db) as bus:
        start = Cursor(bus.epoch, 0)
        for n in range(3):
            await _commit(bus, ME, n)
        for n in range(5):
            await _commit(bus, OTHER, n)
        over = await bus.replay(user_id=ME, patterns=["*"], after=start, limit=2)
        assert over.reset and over.events == []
        fits = await bus.replay(user_id=ME, patterns=["*"], after=start, limit=3)
        assert not fits.reset
        assert [(e.payload["user_id"], e.payload["n"]) for e in fits.events] == [
            (ME, 0),
            (ME, 1),
            (ME, 2),
        ]
