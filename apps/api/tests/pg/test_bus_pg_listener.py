"""Postgres bus listener (03-bus §3.4, step B4): two real buses on one database,
each with its own LISTEN connection, as two pods would have."""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from mate.api.events import EventBus, EventEnvelope, Scope
from mate.api.events.pg_backend import PostgresBackend, default_epoch

from ..conftest import TEST_USER_ID
from ._db import PgDatabase
from ._proxy import FlakyProxy
from .bus_fixtures import pg_bus, wait_listening
from .harness import Cluster

ME = TEST_USER_ID


def _backend(bus: EventBus) -> PostgresBackend:
    backend = bus._backend  # pyright: ignore[reportPrivateUsage]
    assert isinstance(backend, PostgresBackend)
    return backend


async def _take(stream: object, n: int, timeout_s: float = 10.0) -> list[EventEnvelope]:
    async def _go() -> list[EventEnvelope]:
        return [await anext(stream) for _ in range(n)]  # type: ignore[call-overload]

    return await asyncio.wait_for(_go(), timeout_s)


async def test_event_from_instance_a_reaches_cluster_subscriber_on_b(pg_db: PgDatabase) -> None:
    async with (
        pg_bus(pg_db, instance="a") as a,
        pg_bus(pg_db, instance="b") as b,
        b.subscribe(["*"], scope=Scope.CLUSTER) as b_cluster,
        b.subscribe(["*"]) as b_local,
    ):
        await wait_listening(b)
        await a.publish("log.imported", {"user_id": ME, "n": 1})
        await a.publish("job.progress", {"id": "j", "user_id": ME, "current": 1})
        await a.broadcast("_ctl.config.changed", {"key": "k"})
        got = await _take(b_cluster, 3)
        assert [e.topic for e in got] == ["log.imported", "job.progress", "_ctl.config.changed"]
        durable = got[0]
        assert durable.id is not None and durable.epoch == b.epoch and durable.origin == "a"
        assert durable.payload == {"user_id": ME, "n": 1}
        assert got[1].id is None and got[2].id is None
        # A LOCAL (work) subscriber on B never sees another instance's events.
        assert b_local.queue.empty()  # pyright: ignore[reportAttributeAccessIssue]


async def test_own_origin_event_delivered_once(pg_db: PgDatabase) -> None:
    """The origin dispatches locally at publish; its own NOTIFY must not deliver
    the event a second time."""
    async with (
        pg_bus(pg_db, instance="a") as a,
        pg_bus(pg_db, instance="b") as b,
        a.subscribe(["*"], scope=Scope.CLUSTER) as a_cluster,
    ):
        await wait_listening(a)
        await wait_listening(b)
        await a.publish("log.imported", {"user_id": ME, "via": "publish"})
        sm = async_sessionmaker(_backend(a)._engine)  # pyright: ignore[reportPrivateUsage]
        async with sm() as session:
            await a.publish_and_commit(session, [("log.ready", {"user_id": ME, "via": "tx"})])
        await a.broadcast("_ctl.cache.invalidate", {"cache": "c"})
        # Let A's own NOTIFYs reach A's dispatcher first: NOTIFY order follows
        # commit order, so any duplicate would be queued before the sentinel.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while True:
            own_max = await pg_db.fetchval("SELECT max(id) FROM bus_events WHERE origin = 'a'")
            seen = _backend(a)._last_seen  # pyright: ignore[reportPrivateUsage]
            if own_max == 2 and seen is not None and seen >= own_max:
                break
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        await b.publish("log.ready", {"user_id": ME, "via": "b"})  # sentinel
        got = await _take(a_cluster, 4)
        assert [e.payload.get("via") or e.topic for e in got] == [
            "publish",
            "tx",
            "_ctl.cache.invalidate",
            "b",
        ]
        await asyncio.sleep(0)  # nothing else is queued behind the sentinel
        assert a_cluster.queue.empty()  # pyright: ignore[reportAttributeAccessIssue]


async def test_listener_backfills_after_pg_terminate_backend(
    pg_db: PgDatabase, pg_proxy: FlakyProxy
) -> None:
    """Events committed while B's LISTEN connection is down (killed backend, then
    unreachable), or between its re-LISTEN and its backfill, are delivered once,
    in order, after it reconnects."""
    async with (
        pg_bus(pg_db, instance="a") as a,
        pg_bus(pg_db, instance="b", listen_port=pg_proxy.port) as b,
        b.subscribe(["*"], scope=Scope.CLUSTER) as b_cluster,
    ):
        await wait_listening(b)
        await a.publish("t.x", {"user_id": ME, "n": 0})
        assert (await _take(b_cluster, 1))[0].payload["n"] == 0
        pg_proxy.cut()  # resets B's LISTEN socket and refuses reconnects
        await pg_db.terminate_backends(application_name="listen:b")  # if still alive

        async def b_down() -> bool:
            return not _backend(b)._listener.connected  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]

        deadline = asyncio.get_running_loop().time() + 5
        while not await b_down():
            assert asyncio.get_running_loop().time() < deadline, "B never noticed the outage"
            await asyncio.sleep(0.02)
        for n in range(1, 6):
            await a.publish("t.x", {"user_id": ME, "n": n})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while await pg_db.fetchval("SELECT count(*) FROM bus_events") < 6:
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        assert b_cluster.queue.empty()  # pyright: ignore[reportAttributeAccessIssue]
        # Hold B's receive path so that n=6 is committed after B LISTENs again but
        # before its backfill runs: the backfill delivers it and its NOTIFY, queued
        # behind, must not deliver it a second time.
        recv_lock = _backend(b)._recv_lock  # pyright: ignore[reportPrivateUsage]
        await recv_lock.acquire()

        def waiters() -> int:
            return len(recv_lock._waiters or ())  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownArgumentType]

        try:
            pg_proxy.restore()
            deadline = loop.time() + 20
            while waiters() < 1:  # the reconnect backfill is waiting
                assert loop.time() < deadline, "B never reconnected"
                await asyncio.sleep(0.02)
            await a.publish("t.x", {"user_id": ME, "n": 6})
            deadline = loop.time() + 5
            while waiters() < 2:  # the dispatcher holds n=6's NOTIFY
                assert loop.time() < deadline, "n=6's NOTIFY never reached B"
                await asyncio.sleep(0.02)
        finally:
            recv_lock.release()
        got = await _take(b_cluster, 6, timeout_s=20)
        assert [e.payload["n"] for e in got] == [1, 2, 3, 4, 5, 6]
        assert [e.id for e in got] == sorted(e.id for e in got)
        assert _backend(b).backfilled == 6
        await a.publish("t.x", {"user_id": ME, "n": 7})  # live again, no duplicates
        assert (await _take(b_cluster, 1))[0].payload["n"] == 7


async def test_epoch_change_triggers_time_window_backfill_and_reset(
    pg_db: PgDatabase, pg_proxy: FlakyProxy
) -> None:
    """After a failover the epoch changes and ids may have moved: B delivers the
    events from around the outage it has not seen (by uid), then tells its
    CLUSTER subscribers to reset. Only the epoch source is injected."""
    epoch = {"value": "aaaaaaaaaaaa"}

    async def fake_epoch(conn: AsyncConnection) -> str:
        await default_epoch(conn)  # still a real round trip
        return epoch["value"]

    async with (
        pg_bus(pg_db, instance="a") as a,
        pg_bus(pg_db, instance="b", listen_port=pg_proxy.port, epoch_fn=fake_epoch) as b,
        b.subscribe(["*"], scope=Scope.CLUSTER) as b_cluster,
    ):
        await wait_listening(b)
        await a.publish("t.x", {"user_id": ME, "n": 0})
        assert (await _take(b_cluster, 1))[0].payload["n"] == 0  # seen live before
        pg_proxy.cut()
        await pg_db.terminate_backends(application_name="listen:b")
        epoch["value"] = "bbbbbbbbbbbb"
        for n in (1, 2):
            await a.publish("t.x", {"user_id": ME, "n": n})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while await pg_db.fetchval("SELECT count(*) FROM bus_events") < 3:
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        pg_proxy.restore()
        got = await _take(b_cluster, 3, timeout_s=20)
        assert [e.payload.get("n") for e in got[:2]] == [1, 2]  # n=0 not redelivered
        assert got[2].topic == "_bus.reset"
        assert got[2].payload["epoch"] == "bbbbbbbbbbbb" == b.epoch
        assert got[2].payload["head"] == await pg_db.fetchval("SELECT max(id) FROM bus_events")
        assert _backend(b).epoch_changes == 1


async def test_listener_down_does_not_fail_readiness(pg_db: PgDatabase, cluster: Cluster) -> None:
    """A failover hits every pod's listener at once; it must not fail health or
    publishing, or the whole fleet would be restarted/unrouted."""
    inst = await cluster.start(
        "a",
        env={
            "BUS_BACKEND": "postgres",
            "BUS_LISTEN_DATABASE_URL": "postgresql://postgres:x@127.0.0.1:1/none",
        },
    )
    user = str(uuid.uuid4())
    async with inst.client(cluster.token(user)) as c:
        assert (await c.get("/health")).status_code == 200
        assert (await c.get("/api/v1/dashboards")).status_code == 200
        from pathlib import Path

        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"
        with fixture.open("rb") as fh:
            resp = await c.post(
                "/api/v1/event-logs", files={"file": ("sample.xes", fh, "application/xml")}
            )
        assert resp.status_code == 202
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30
    query = "SELECT count(*) FROM bus_events WHERE user_id = $1 AND topic = 'job.completed'"
    while await pg_db.fetchval(query, user) != 1:
        assert loop.time() < deadline, inst.logs()
        await asyncio.sleep(0.1)
