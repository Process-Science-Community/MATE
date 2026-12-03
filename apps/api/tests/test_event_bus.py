"""Event bus scopes, replay and tenant isolation (docs/k8s/ha/03-bus.md, step B1).

Every test runs the real `EventBus` + `InProcessBackend`; the SSE tests drive the
real route generators (`stream_events`, `stream_job`) the way `test_jobs.py`
does, since httpx's ASGITransport buffers whole responses.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.responses import StreamingResponse

from mate.api.auth.dependencies import CurrentUser
from mate.api.events import Cursor, EventBus, EventEnvelope, Scope, set_event_bus
from mate.api.events.inprocess_backend import InProcessBackend
from mate.api.events.policy import topic_matches

from .conftest import TEST_USER_EMAIL, TEST_USER_ID, live_job_owner

ME = TEST_USER_ID
OTHER = "00000000-0000-7000-8000-0000000000ff"


def _user(uid: str = ME) -> CurrentUser:
    return CurrentUser(
        id=uid, email=TEST_USER_EMAIL, preferred_username="t", name="T", roles=("user",)
    )


class Frames:
    """Parsed SSE frames from a streaming response body."""

    def __init__(self, resp: StreamingResponse) -> None:
        self._it: AsyncIterator[Any] = resp.body_iterator
        self._buf = ""

    async def next(self, timeout: float = 5.0) -> dict[str, str]:
        async def _read() -> dict[str, str]:
            while "\n\n" not in self._buf:
                chunk = await anext(self._it)
                self._buf += chunk if isinstance(chunk, str) else bytes(chunk).decode()
            raw, self._buf = self._buf.split("\n\n", 1)
            frame: dict[str, str] = {}
            for line in raw.split("\n"):
                key, _, value = line.partition(":")
                frame[key or "comment"] = value.lstrip(" ")
            return frame

        return await asyncio.wait_for(_read(), timeout)

    async def next_message(self) -> dict[str, str]:
        while True:
            frame = await self.next()
            if "comment" not in frame:
                return frame

    async def ended(self, timeout: float = 5.0) -> bool:
        try:
            await self.next(timeout)
        except StopAsyncIteration:
            return True
        return False

    async def close(self) -> None:
        aclose = getattr(self._it, "aclose", None)
        if aclose is not None:
            await aclose()


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> Iterator[EventBus]:
    from mate.api import shutdown

    # A previous test's lifespan teardown leaves the process-wide flag set (the
    # next lifespan start clears it); these tests run no lifespan.
    monkeypatch.setattr(shutdown, "_signalled", False)
    monkeypatch.setattr(shutdown, "_since", None)
    monkeypatch.setattr(shutdown, "_probe", lambda: False)
    b = EventBus(InProcessBackend())
    set_event_bus(b)
    yield b
    set_event_bus(None)


async def _open_events(
    topics: list[str], *, last_event_id: str | None = None, uid: str = ME
) -> Frames:
    from mate.api.routes.events_sse import stream_events

    resp = await stream_events(user=_user(uid), topic=topics, last_event_id=last_event_id)
    return Frames(resp)


# --------------------------------------------------------------------------- #
# Scopes and matching
# --------------------------------------------------------------------------- #


async def test_local_scope_never_receives_remote_events(bus: EventBus) -> None:
    """Work subscribers (LOCAL) must act once, where an event was raised: an
    event delivered from another instance, a control broadcast or a reset must
    reach CLUSTER observers only."""
    remote = EventEnvelope(topic="log.imported", payload={"user_id": ME}, origin="other/1")
    async with (
        bus.subscribe(["*"]) as local,
        bus.subscribe(["*"], scope=Scope.CLUSTER) as cluster,
    ):
        bus.deliver_remote(remote)
        await bus.broadcast("_ctl.config.changed", {"key": "x"})
        bus.deliver_reset("e2", 9)
        await bus.publish("log.ready", {"user_id": ME})

        got_cluster = [await anext(cluster) for _ in range(4)]
        assert [e.topic for e in got_cluster] == [
            "log.imported",
            "_ctl.config.changed",
            "_bus.reset",
            "log.ready",
        ]
        only_local = await asyncio.wait_for(anext(local), 1)
        assert only_local.topic == "log.ready"
        assert local.queue.empty()


def test_topic_matches_table() -> None:
    """One matcher decides subscription, replay and the loader's subscriber
    index (spec name: test_pattern_regex_equivalent_to_topic_matches; no regex
    ships, §3.3.6). The loader must use the same function, not a copy."""
    from mate.api.modules import loader

    assert loader._topic_matches is topic_matches
    table = [
        ("*", "job.queued", True),
        ("**", "a.b.c", True),
        ("job.*", "job.queued", True),
        ("job.*", "job.queued.extra", True),
        ("job.*", "job", False),
        ("job.queued", "job.queued", True),
        ("job.queued", "job.started", False),
        ("log.*.done", "log.x.done", True),
        ("log.*.done", "log.x.fail", False),
        ("module.**", "module.a.b.c", True),
        ("module.log.*", "module.log", False),
        ("x", "y", False),
    ]
    for pattern, topic, expected in table:
        assert topic_matches(pattern, topic) is expected, (pattern, topic)


async def test_durable_events_get_ids_ephemeral_and_internal_do_not(bus: EventBus) -> None:
    async with bus.subscribe(["*"]) as s:
        await bus.publish("job.queued", {"user_id": ME})
        await bus.publish("job.progress", {"user_id": ME})
        await bus.publish("module.log.m1", {"user_id": ME})
        await bus.publish("_internal.thing", {})
        await bus.publish("job.started", {"user_id": ME})
        got = [await anext(s) for _ in range(5)]
    assert [e.id for e in got] == [1, None, None, None, 2]
    assert all(e.epoch == bus.epoch for e in got if e.id is not None)
    assert all(e.uid and e.origin == bus.instance_id for e in got)


async def test_publish_and_commit_dispatches_nothing_when_commit_fails(bus: EventBus) -> None:
    """A rolled-back state change must not be announced (03-bus §3.3.1)."""

    class _FailingSession:
        async def commit(self) -> None:
            raise RuntimeError("commit failed")

    async with bus.subscribe(["*"]) as s:
        with pytest.raises(RuntimeError):
            await bus.publish_and_commit(_FailingSession(), [("log.ready", {"user_id": ME})])  # type: ignore[arg-type]
        await bus.publish("log.other", {"user_id": ME})
        first = await asyncio.wait_for(anext(s), 1)
    assert first.topic == "log.other"
    assert first.id == 1  # the failed event consumed no id and is not replayable
    page = await bus.replay(user_id=ME, patterns=["*"], after=Cursor(bus.epoch, 0), limit=10)
    assert [e.topic for e in page.events] == ["log.other"]


# --------------------------------------------------------------------------- #
# Replay
# --------------------------------------------------------------------------- #


async def test_replay_resets_when_cursor_evicted_or_over_limit() -> None:
    b = EventBus(InProcessBackend(ring_size=3))
    for i in range(5):
        await b.publish("t.x", {"user_id": ME, "i": i})
    # ids 1..5, ring holds 3..5: a cursor at 2 is complete, at 1 it missed id 2.
    ok = await b.replay(user_id=ME, patterns=["*"], after=Cursor(b.epoch, 2), limit=10)
    assert not ok.reset and [e.payload["i"] for e in ok.events] == [2, 3, 4]
    gone = await b.replay(user_id=ME, patterns=["*"], after=Cursor(b.epoch, 1), limit=10)
    assert gone.reset and gone.head == 5
    over = await b.replay(user_id=ME, patterns=["*"], after=Cursor(b.epoch, 2), limit=2)
    assert over.reset
    other = await b.replay(user_id=OTHER, patterns=["*"], after=Cursor(b.epoch, 2), limit=10)
    assert not other.reset and other.events == []


def test_cursor_parse_rejects_malformed() -> None:
    assert Cursor.parse("local-ab12cd34:42") == Cursor("local-ab12cd34", 42)
    assert str(Cursor("abc", 7)) == "abc:7"
    for raw in (None, "", "42", "e:", ":4", "e:-1", "e:1.5", "e e:1", "e:" + "9" * 20):
        assert Cursor.parse(raw) is None, raw


# --------------------------------------------------------------------------- #
# SSE /events
# --------------------------------------------------------------------------- #


async def test_sse_drops_events_without_matching_user_id(bus: EventBus) -> None:
    """Deny-by-default (03-bus §3.8): another tenant's events and unscoped
    events never reach a browser; neither do internal topics."""
    frames = await _open_events(["*"])
    try:
        hello = await frames.next_message()
        assert hello["event"] == "hello"
        await bus.publish("log.imported", {"user_id": OTHER, "secret": 1})
        await bus.publish("log.imported", {"secret": 2})  # unscoped: producer bug
        await bus.publish("_internal.x", {"user_id": ME})
        await bus.publish("log.imported", {"user_id": ME, "mine": True})
        msg = await frames.next_message()
        assert '"mine":true' in msg["data"]
        assert msg["id"] == f"{bus.epoch}:3"  # `_internal.x` took no id
    finally:
        await frames.close()


async def test_sse_replays_from_ring_after_reconnect_with_last_event_id(bus: EventBus) -> None:
    frames = await _open_events(["job.*"])
    hello = await frames.next_message()
    assert hello["event"] == "hello"
    await bus.publish("job.queued", {"user_id": ME, "n": 1})
    first = await frames.next_message()
    await frames.close()  # client drops

    # Missed while disconnected: two of mine, one of another tenant's, one off-topic.
    await bus.publish("job.started", {"user_id": ME, "n": 2})
    await bus.publish("job.started", {"user_id": OTHER, "n": 3})
    await bus.publish("log.imported", {"user_id": ME, "n": 4})
    await bus.publish("job.completed", {"user_id": ME, "n": 5})

    frames = await _open_events(["job.*"], last_event_id=first["id"])
    try:
        replayed = [await frames.next_message() for _ in range(2)]
        assert ['"n":2' in replayed[0]["data"], '"n":5' in replayed[1]["data"]] == [True, True]
        # Live events keep flowing after the replay, with increasing ids.
        await bus.publish("job.failed", {"user_id": ME, "n": 6})
        live = await frames.next_message()
        assert '"n":6' in live["data"] and live["id"] == f"{bus.epoch}:6"
    finally:
        await frames.close()


async def test_sse_resets_on_foreign_epoch(bus: EventBus) -> None:
    """A cursor from before a restart (other epoch) cannot be resumed: the
    client is told to re-hydrate, and gets the current head as its cursor."""
    await bus.publish("job.queued", {"user_id": ME})
    frames = await _open_events(["*"], last_event_id="local-deadbeef:1")
    try:
        frame = await frames.next_message()
        assert frame["event"] == "reset"
        assert frame["id"] == f"{bus.epoch}:1"
        # A live `_bus.reset` (epoch change while connected) is forwarded too.
        bus.deliver_reset("e-new", 77)
        live_reset = await frames.next_message()
        assert live_reset["event"] == "reset" and live_reset["id"] == "e-new:77"
    finally:
        await frames.close()


async def test_sse_closes_stream_on_durable_overflow(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full queue that lost a durable event ends the stream so the client
    reconnects with its cursor and replays losslessly, instead of silently
    skipping it."""
    from mate.api.routes import events_sse

    monkeypatch.setattr(events_sse, "_QUEUE_MAXSIZE", 2)
    frames = await _open_events(["*"])
    try:
        await frames.next_message()  # hello
        for n in range(5):
            await bus.publish("job.queued", {"user_id": ME, "n": n})
        assert await frames.ended()
    finally:
        await frames.close()


async def test_live_duplicate_of_replayed_event_suppressed(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event committed after the stream subscribed but before its replay
    query is in both the replay page and the live queue: sent once."""
    await bus.publish("job.queued", {"user_id": ME, "n": 1})
    real_replay = bus.replay

    async def replay_after_a_race(**kw: Any) -> Any:
        await bus.publish("job.started", {"user_id": ME, "n": 2})  # lands in the queue
        return await real_replay(**kw)

    monkeypatch.setattr(bus, "replay", replay_after_a_race)
    frames = await _open_events(["*"], last_event_id=f"{bus.epoch}:1")
    try:
        replayed = await frames.next_message()
        assert '"n":2' in replayed["data"] and replayed["id"] == f"{bus.epoch}:2"
        await bus.publish("job.completed", {"user_id": ME, "n": 3})
        nxt = await frames.next_message()
        assert '"n":3' in nxt["data"]  # not the live copy of n=2
    finally:
        await frames.close()


async def test_sse_emits_drain_frame_on_shutdown(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On shutdown a stream keeps delivering until its own drain moment (a
    random offset within SSE_DRAIN_SPREAD_S), then sends `event: drain` and
    ends, so clients reconnect to other pods spread out instead of at once."""
    from mate.api import shutdown
    from mate.api.config import get_settings
    from mate.api.routes import events_sse

    monkeypatch.setattr(events_sse, "_SHUTDOWN_POLL_S", 0.05)
    monkeypatch.setattr(get_settings(), "sse_drain_spread_s", 2.0)
    offsets: list[tuple[float, float]] = []

    def uniform(a: float, b: float) -> float:
        offsets.append((a, b))
        return 0.4

    monkeypatch.setattr(shutdown.random, "uniform", uniform)
    frames = await _open_events(["*"])
    try:
        assert (await frames.next_message())["event"] == "hello"
        assert offsets == [(0.0, 2.0)]
        loop = asyncio.get_running_loop()
        shutdown.mark_shutting_down()
        started = loop.time()
        await bus.publish("job.queued", {"user_id": ME, "n": 1})
        assert '"n":1' in (await frames.next_message())["data"]  # still live
        drain = await frames.next_message()
        assert drain["event"] == "drain"
        assert loop.time() - started >= 0.35
        assert await frames.ended(timeout=1)
    finally:
        await frames.close()


async def test_job_stream_recheck_runs_while_other_jobs_are_busy(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream listens to `job.*`: a steady flow of other jobs' events must
    not starve the idle re-read that ends it after a missed terminal event."""
    from sqlalchemy import update

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events import get_event_bus
    from mate.api.routes import jobs as jobs_routes

    monkeypatch.setattr(jobs_routes, "_SHUTDOWN_POLL_S", 0.05)
    monkeypatch.setattr(jobs_routes, "_RECHECK_IDLE_S", 0.2)
    job_id = await _add_job("running")
    frames = await _open_job(job_id)
    bus = get_event_bus()

    async def other_jobs() -> None:
        while True:
            await bus.publish("job.progress", {"id": "someone-else", "user_id": ME})
            await asyncio.sleep(0.01)

    noise = asyncio.create_task(other_jobs())
    try:
        assert '"running"' in (await frames.next_message())["data"]
        async with get_sessionmaker()() as s:
            await s.execute(update(Job).where(Job.id == job_id).values(status="completed"))
            await s.commit()
        healed = await frames.next_message()
        assert '"topic":"job.snapshot"' in healed["data"] and '"completed"' in healed["data"]
        assert await frames.ended(timeout=3)
    finally:
        noise.cancel()
        await frames.close()


async def test_job_stream_emits_drain_frame_on_shutdown(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api import shutdown
    from mate.api.config import get_settings
    from mate.api.routes import jobs as jobs_routes

    monkeypatch.setattr(shutdown, "_signalled", False)
    monkeypatch.setattr(shutdown, "_since", None)
    monkeypatch.setattr(shutdown, "_probe", lambda: False)
    monkeypatch.setattr(jobs_routes, "_SHUTDOWN_POLL_S", 0.05)
    monkeypatch.setattr(get_settings(), "sse_drain_spread_s", 0.0)
    frames = await _open_job(await _add_job("running"))
    try:
        assert '"running"' in (await frames.next_message())["data"]
        shutdown.mark_shutting_down()
        assert (await frames.next_message())["event"] == "drain"
        assert await frames.ended(timeout=1)
    finally:
        await frames.close()


# --------------------------------------------------------------------------- #
# Module SDK subscribe
# --------------------------------------------------------------------------- #


async def test_sdk_subscribe_only_yields_own_tenant_events(bus: EventBus) -> None:
    from mate.api.modules.loader import _SdkBusAdapter

    adapter = _SdkBusAdapter(bus, ME)
    it = await adapter.subscribe("x.*")
    nxt = asyncio.ensure_future(anext(it))
    while bus.subscriber_count == 0:  # the generator subscribes on its first step
        await asyncio.sleep(0)
    await bus.publish("x.a", {"user_id": OTHER})
    await bus.publish("x.a", {})
    bus.deliver_remote(EventEnvelope(topic="x.b", payload={"user_id": OTHER}))
    bus.deliver_reset("e", 1)
    bus.deliver_remote(EventEnvelope(topic="x.c", payload={"user_id": ME}))
    got = await asyncio.wait_for(nxt, 2)
    assert got.topic == "x.c"  # remote (CLUSTER) events of my tenant do arrive
    await it.aclose()  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# /jobs/{id}/stream
# --------------------------------------------------------------------------- #


async def _add_job(status: str) -> str:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.uuid7 import uuid7_str

    job_id = uuid7_str()
    async with get_sessionmaker()() as s:
        s.add(
            Job(
                id=job_id,
                user_id=ME,
                type="test",
                title="J",
                status=status,
                worker_id=live_job_owner() if status == "running" else None,
            )
        )
        await s.commit()
    return job_id


async def _open_job(job_id: str) -> Frames:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.routes.jobs import stream_job

    async with get_sessionmaker()() as s:
        resp = await stream_job(job_id=job_id, session=s, user=_user())
    return Frames(resp)


async def test_job_stream_ends_when_job_finishes_before_subscribe(client: Any) -> None:
    job_id = await _add_job("completed")
    frames = await _open_job(job_id)
    try:
        snap = await frames.next_message()
        assert '"topic":"job.snapshot"' in snap["data"] and '"completed"' in snap["data"]
        assert await frames.ended(timeout=3)
    finally:
        await frames.close()


async def test_job_stream_self_heals_missed_terminal_event(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job finishes but its terminal event never reaches this stream (lost
    to overflow, or raised on another instance): an idle re-read of the row
    must end the stream with the terminal snapshot."""
    from sqlalchemy import update

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.routes import jobs as jobs_routes

    monkeypatch.setattr(jobs_routes, "_SHUTDOWN_POLL_S", 0.05)
    monkeypatch.setattr(jobs_routes, "_RECHECK_IDLE_S", 0.1)
    job_id = await _add_job("running")
    frames = await _open_job(job_id)
    try:
        first = await frames.next_message()
        assert '"running"' in first["data"]
        async with get_sessionmaker()() as s:
            await s.execute(update(Job).where(Job.id == job_id).values(status="completed"))
            await s.commit()
        healed = await frames.next_message()
        assert '"topic":"job.snapshot"' in healed["data"] and '"completed"' in healed["data"]
        assert await frames.ended(timeout=3)
    finally:
        await frames.close()
