"""Postgres bus publisher (03-bus §3.3, step B3) against a real Postgres."""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from mate.api.events import Scope
from mate.api.events.pg_backend import PgBusConfig, PostgresBackend

from ..conftest import TEST_USER_ID
from ._db import PgDatabase
from .bus_fixtures import bus_listener, next_body, pg_bus, pg_engine
from .harness import Cluster

ME = TEST_USER_ID


async def _wait(pred: object, timeout_s: float, what: str) -> None:
    assert callable(pred)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not await pred():
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


async def test_publish_and_commit_rolls_back_event_with_state(pg_db: PgDatabase) -> None:
    """An event and its state change commit or vanish together: when COMMIT
    fails, there is no row, no NOTIFY and no local delivery."""
    await pg_db.execute("CREATE TABLE t_state (id int PRIMARY KEY DEFERRABLE INITIALLY DEFERRED)")
    async with pg_bus(pg_db) as bus, bus_listener(pg_db) as sub:
        backend = bus._backend  # pyright: ignore[reportPrivateUsage]
        assert isinstance(backend, PostgresBackend)
        sm = async_sessionmaker(backend._engine)  # pyright: ignore[reportPrivateUsage]
        async with bus.subscribe(["*"]) as local:
            async with sm() as session:
                # Duplicate key, checked only at COMMIT (deferred constraint).
                await session.execute(text("INSERT INTO t_state VALUES (1), (1)"))
                with pytest.raises(Exception, match="t_state_pkey"):
                    await bus.publish_and_commit(
                        session, [("log.ready", {"user_id": ME, "log_id": "lost"})]
                    )
            async with sm() as session:
                await session.execute(text("INSERT INTO t_state VALUES (2)"))
                [kept] = await bus.publish_and_commit(
                    session, [("log.ready", {"user_id": ME, "log_id": "kept"})]
                )
            assert kept.id is not None and kept.epoch == bus.epoch
            first = await asyncio.wait_for(anext(local), 2)
            assert first.payload["log_id"] == "kept"  # the rolled-back one was never dispatched
        body = await next_body(sub)
        assert body["p"]["log_id"] == "kept" and body["i"] == kept.id
    rows = await pg_db.fetch("SELECT payload->>'log_id' AS log_id FROM bus_events")
    assert [r["log_id"] for r in rows] == ["kept"]


async def test_id_order_equals_commit_order_under_concurrent_publishers(
    pg_db: PgDatabase,
) -> None:
    """Without the commit lock, a later INSERT (higher id) can commit first and a
    reader resuming from `id > last` skips the earlier one. With it, the second
    transaction waits until the first commits."""
    async with pg_bus(pg_db) as bus, bus_listener(pg_db) as sub:
        backend = bus._backend  # pyright: ignore[reportPrivateUsage]
        assert isinstance(backend, PostgresBackend)
        sm = async_sessionmaker(backend._engine)  # pyright: ignore[reportPrivateUsage]
        async with sm() as s1, sm() as s2:
            [a] = await backend.write_in_tx(s1, [bus._envelope("t.a", {"user_id": ME})])  # pyright: ignore[reportPrivateUsage]
            second = asyncio.create_task(
                backend.write_in_tx(s2, [bus._envelope("t.b", {"user_id": ME})])  # pyright: ignore[reportPrivateUsage]
            )

            async def blocked() -> bool:
                n = await pg_db.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                )
                return n == 1

            await _wait(blocked, 5, "the second publisher to wait on the commit lock")
            assert not second.done()
            await s1.commit()
            [b] = await asyncio.wait_for(second, 5)
            await s2.commit()
        assert a.id is not None and b.id is not None and a.id < b.id
        ids = [(await next_body(sub))["i"] for _ in range(2)]
        assert ids == [a.id, b.id]


async def test_oversized_durable_payload_arrives_via_row_reference(pg_db: PgDatabase) -> None:
    async with (
        pg_bus(pg_db, PgBusConfig(max_payload_bytes=50_000)) as bus,
        bus_listener(pg_db) as sub,
    ):
        await bus.publish("log.imported", {"user_id": ME, "blob": "x" * 20_000})
        ref = await next_body(sub)
        assert ref["r"] == 1 and "p" not in ref and ref["u"] == ME
        payload = await pg_db.fetchval(
            "SELECT payload::text FROM bus_events WHERE id = $1", ref["i"]
        )
        assert isinstance(payload, str) and len(json.loads(payload)["blob"]) == 20_000

        # Above the durable cap the row keeps routing keys and small scalars only.
        await bus.publish(
            "log.imported", {"user_id": ME, "log_id": "L", "n": 3, "blob": "y" * 60_000}
        )
        big = await next_body(sub)
        stored = json.loads(
            str(
                await pg_db.fetchval("SELECT payload::text FROM bus_events WHERE id = $1", big["i"])
            )
        )
        assert stored["_truncated"] is True and stored["_bytes"] > 60_000
        assert {stored["user_id"], stored["log_id"], stored["n"]} == {ME, "L", 3}
        assert "blob" not in stored


async def test_oversized_ephemeral_is_truncated_not_raised(pg_db: PgDatabase) -> None:
    async with pg_bus(pg_db) as bus, bus_listener(pg_db) as sub:
        async with bus.subscribe(["*"]) as local:
            await bus.publish("job.progress", {"id": "j1", "user_id": ME, "message": "m" * 20_000})
            await bus.publish(
                "module.log.info", {"module_id": "m", "user_id": ME, "fields": {"x": "f" * 20_000}}
            )
            # Local subscribers still get the full payload.
            assert len((await anext(local)).payload["message"]) == 20_000
        progress = await next_body(sub)
        assert progress["t"] == "job.progress" and len(progress["p"]["message"]) == 512
        assert "i" not in progress  # ephemeral: never an id
        logline = await next_body(sub)
        assert logline["p"]["fields"] == {"_truncated": True}
    assert await pg_db.fetchval("SELECT count(*) FROM bus_events") == 0


async def test_progress_coalesced_and_trailing_value_delivered(pg_db: PgDatabase) -> None:
    cfg = PgBusConfig(progress_min_interval_ms=300)
    async with pg_bus(pg_db, cfg) as bus, bus_listener(pg_db) as sub:
        async with bus.subscribe(["job.progress"]) as local:
            for n in range(10):
                await bus.publish(
                    "job.progress", {"id": "j", "user_id": ME, "current": n, "stage": "a"}
                )
            local_seen = [(await anext(local)).payload["current"] for _ in range(10)]
        assert local_seen == list(range(10))  # coalescing is wire-only
        first = await next_body(sub)
        trailing = await next_body(sub)
        assert (first["p"]["current"], trailing["p"]["current"]) == (0, 9)
        # A stage change is sent at once, not held for the interval.
        started = time.monotonic()
        await bus.publish("job.progress", {"id": "j", "user_id": ME, "current": 10, "stage": "b"})
        staged = await next_body(sub)
        assert staged["p"]["stage"] == "b" and time.monotonic() - started < 0.25


async def test_progress_after_terminal_is_discarded(pg_db: PgDatabase) -> None:
    cfg = PgBusConfig(progress_min_interval_ms=10_000)
    async with pg_bus(pg_db, cfg) as bus, bus_listener(pg_db) as sub:
        await bus.publish("job.progress", {"id": "j", "user_id": ME, "current": 1})
        await bus.publish("job.progress", {"id": "j", "user_id": ME, "current": 2})  # held
        await bus.publish("job.completed", {"id": "j", "user_id": ME})
        await bus.publish("job.progress", {"id": "j", "user_id": ME, "current": 3})  # late
        await bus.publish("log.ready", {"user_id": ME})  # sentinel
        topics = [(await next_body(sub))["t"] for _ in range(3)]
        assert topics == ["job.progress", "job.completed", "log.ready"]


async def test_publish_never_raises_while_db_unreachable(pg_db: PgDatabase) -> None:
    dead = "postgresql+asyncpg://postgres:x@127.0.0.1:1/none"
    async with pg_engine(pg_db, url=dead) as engine:
        backend = PostgresBackend(engine, PgBusConfig(outbox_max=20))
        from mate.api.events import EventBus

        bus = EventBus(backend)
        await bus.start()  # epoch unavailable: logged, boot goes on
        async with bus.subscribe(["*"], scope=Scope.CLUSTER) as local:
            started = time.monotonic()
            for n in range(50):
                await bus.publish("log.ready", {"user_id": ME, "n": n})
                await bus.publish("job.progress", {"id": f"j{n}", "user_id": ME})
            assert time.monotonic() - started < 1.0
            assert (await anext(local)).payload["n"] == 0  # local delivery unaffected

        async def failed_once() -> bool:
            return backend.flush_failures >= 1

        await _wait(failed_once, 10, "a failed flush")
        assert 0 < backend.outbox_depth <= 20 + PgBusConfig().outbox_batch
        assert backend.dropped.get("ephemeral", 0) > 0  # shed before durable
        started = time.monotonic()
        await bus.stop(drain_s=0.5)
        assert time.monotonic() - started < 3
        assert backend.outbox_depth == 0 and backend.dropped.get("durable", 0) > 0


async def test_poison_event_is_dropped_without_stalling_the_outbox(pg_db: PgDatabase) -> None:
    """A deterministic data error (here a 40-char user_id > varchar(36)) must cost
    only that event; retrying it forever would block every later event. A NUL
    (jsonb rejects it) or a lone surrogate (not encodable as UTF-8, e.g. from a
    subprocess module's JSON-RPC) in a payload string is stored, not dropped."""
    async with pg_bus(pg_db) as bus, bus_listener(pg_db) as sub:
        backend = bus._backend  # pyright: ignore[reportPrivateUsage]
        assert isinstance(backend, PostgresBackend)
        await bus.publish("job.failed", {"user_id": ME, "id": "j0", "error": "bad\x00byte"})
        await bus.publish("job.progress", {"user_id": ME, "id": "j1", "message": "lone \udc80"})
        await bus.publish("log.ready", {"user_id": "u" * 40})  # poison
        await bus.publish("log.ready", {"user_id": ME, "after": True, "s": "x\ud800y"})
        bodies = [await next_body(sub) for _ in range(3)]
        assert bodies[0]["p"]["error"] == "bad\ufffdbyte"
        assert bodies[1]["p"]["message"] == "lone \ufffd"
        assert bodies[2]["p"]["after"] is True and bodies[2]["p"]["s"] == "x\ufffdy"
        assert backend.dropped.get("poison") == 1
    assert await pg_db.fetchval("SELECT count(*) FROM bus_events") == 2


async def test_real_import_on_postgres_bus_notifies_lifecycle_in_id_order(
    pg_db: PgDatabase, cluster: Cluster
) -> None:
    """A real `mate-api` with BUS_BACKEND=postgres: an import's durable lifecycle
    reaches `mate_bus` with ascending ids, the tenant key set, and rows behind
    them (what B4's listener and B5's replay will read)."""
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"
    inst = await cluster.start("a", env={"BUS_BACKEND": "postgres"})
    user = str(uuid.uuid4())
    async with bus_listener(pg_db) as sub, inst.client(cluster.token(user)) as c:
        with fixture.open("rb") as fh:
            resp = await c.post(
                "/api/v1/event-logs", files={"file": ("sample.xes", fh, "application/xml")}
            )
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]
        seen: list[dict[str, object]] = []
        while not any(b["t"] == "job.completed" and b["p"].get("id") == job_id for b in seen):
            seen.append(await next_body(sub, timeout_s=30))
    durable = [b for b in seen if b["k"] == "d"]
    topics = [b["t"] for b in durable]
    assert {"job.queued", "job.started", "log.imported", "job.completed"} <= set(topics)
    ids = [b["i"] for b in durable]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert all(b["u"] == user and b["o"] == "a-0" for b in durable)
    rows = await pg_db.fetchval("SELECT count(*) FROM bus_events WHERE user_id = $1", user)
    assert rows == len(durable)
