"""`GET /api/v1/events` - topic-filtered platform-wide stream (§7.9.5).

Server-Sent Events, **not** WebSocket. The production proxy chain (uni edge
proxy → Caddy → api) carries HTTP streaming transparently but drops WebSocket
upgrades: a WS handshake reaches the API as a plain `GET` with the upgrade
headers stripped, so the WS-only route 404s and the live feed silently dies.
SSE rides the exact same path Mate AI streaming already uses successfully - see
``infra/caddy/Caddyfile`` and ``apps/api/src/mate/api/routes/ai.py``.

Query params:

  - `topic` (repeatable) - bus pattern(s) to subscribe to. Defaults to `*`.
    Examples: `?topic=job.*`, `?topic=job.completed&topic=job.failed`.

Auth is the standard ``Authorization: Bearer`` header (the browser client uses
``fetch`` streaming, which - unlike ``EventSource``/``WebSocket`` - can set
headers), so the token no longer rides in the URL where it would leak into the
access logs.

The frontend opens one of these per session for toasts + drawer updates; the
high-frequency per-job feed is the separate ``GET /jobs/{id}/stream`` next door.

Tenant isolation is deny-by-default (03-bus §3.8): an envelope is sent only
when its payload's ``user_id`` equals the viewer's. One without a ``user_id`` is
a producer bug; it is dropped and logged once per topic
(``event_bus.sse_dropped_unscoped``) instead of reaching every user.

Replay (03-bus §3.6): durable frames carry ``id: <epoch>:<n>``. A client that
reconnects with ``Last-Event-ID`` (or ``?last_event_id=``) gets the events it
missed; when that is impossible (other epoch, cursor outside the retained
window, too many rows) it gets ``event: reset`` and re-hydrates. A fresh
connection gets ``event: hello`` carrying the current cursor. On shutdown each
stream ends with ``event: drain`` at a staggered moment (03-bus §3.9); the
client reconnects at once, to another pod, with its cursor.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Header, Query
from fastapi.responses import StreamingResponse

from mate.api.auth import CurrentUserDep
from mate.api.config import get_settings
from mate.api.events import Cursor, EventEnvelope, Scope, get_event_bus
from mate.api.events.policy import RESET_TOPIC, is_internal
from mate.api.events.wire import wire_json
from mate.api.shutdown import DRAIN_FRAME, StreamDrain

router = APIRouter(tags=["events"])
log = structlog.get_logger(__name__)

# Emit an SSE comment after this many idle seconds so intermediary proxies don't
# treat a quiet stream as dead and close it. A `job.progress` tick is usually
# far more frequent, but the stream can sit silent for minutes between jobs.
_HEARTBEAT_S = 15.0

# Re-check the shutdown flag this often so a `while True` stream self-closes
# (with `event: drain`, within SSE_DRAIN_SPREAD_S of SIGTERM) ahead of uvicorn's
# graceful-shutdown timeout.
_SHUTDOWN_POLL_S = 2.0

# A replay can be large; the live queue must absorb what arrives meanwhile.
_QUEUE_MAXSIZE = 1024

# Headers that keep proxies from buffering the stream (mirrors the AI route).
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# Topics already reported as dropped for lacking a `user_id` (log once each).
_unscoped_reported: set[str] = set()


def _frame(env: EventEnvelope) -> str:
    cursor = env.cursor
    head = f"id: {cursor}\n" if cursor is not None else ""
    return f"{head}data: {wire_json(env.to_json())}\n\n"


def _control_frame(kind: str, epoch: str, head: int) -> str:
    return f"event: {kind}\nid: {epoch}:{head}\ndata: {{}}\n\n"


def _visible_to(env: EventEnvelope, user_id: str) -> bool:
    owner: Any = env.payload.get("user_id")
    if owner is None and env.topic not in _unscoped_reported:
        _unscoped_reported.add(env.topic)
        log.warning("event_bus.sse_dropped_unscoped", topic=env.topic)
    return owner == user_id


@router.get("/events")
async def stream_events(
    user: CurrentUserDep,
    topic: Annotated[list[str] | None, Query()] = None,
    last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    last_event_id: Annotated[str | None, Query()] = None,
) -> StreamingResponse:
    bus = get_event_bus()
    topics = topic or ["*"]
    cursor = Cursor.parse(last_event_id_header or last_event_id)
    settings = get_settings()
    replay_limit = settings.bus_replay_max_rows
    drain = StreamDrain(settings.sse_drain_spread_s)

    async def _gen() -> AsyncIterator[str]:
        # `async with` lives inside the generator so the bus subscription is torn
        # down the moment the client disconnects (the generator is closed).
        # Subscribe FIRST, then replay: everything committed after the replay's
        # head arrives live, and the overlap is deduped by id.
        async with bus.subscribe(
            topics, scope=Scope.CLUSTER, queue_maxsize=_QUEUE_MAXSIZE
        ) as stream:
            page = await bus.replay(
                user_id=user.id, patterns=topics, after=cursor, limit=replay_limit
            )
            # Dedupe floor: replayed ids. A fresh or reset stream has no floor;
            # everything queued since subscribing is newer than the client's state.
            max_sent = 0
            if page.reset:
                log.info("event_bus.sse_reset", reason="cursor", user_id=user.id)
                yield _control_frame("reset", page.epoch, page.head)
            elif cursor is None:
                yield _control_frame("hello", page.epoch, page.head)
            else:
                max_sent = cursor.id
                for env in page.events:
                    yield _frame(env)
                    max_sent = max(max_sent, env.id or 0)
            # Keep ONE pending pull alive across idle ticks. `asyncio.wait` with a
            # timeout does NOT cancel the task when it fires (unlike `wait_for`).
            nxt = asyncio.ensure_future(anext(stream))
            loop = asyncio.get_running_loop()
            last_write = loop.time()
            try:
                while True:
                    # Poll the shutdown flag so the stream ends during uvicorn's
                    # connection drain instead of being force-cancelled at the
                    # grace deadline (which prints a CancelledError ASGI traceback),
                    # and tells the client to reconnect elsewhere right away.
                    if drain.due():
                        yield DRAIN_FRAME
                        return
                    done, _ = await asyncio.wait({nxt}, timeout=drain.wait_s(_SHUTDOWN_POLL_S))
                    if not done:
                        if loop.time() - last_write >= _HEARTBEAT_S:
                            last_write = loop.time()
                            yield ": ping\n\n"
                        continue
                    try:
                        env = nxt.result()
                    except StopAsyncIteration:
                        return
                    if stream.dropped_durable:
                        # The queue overflowed and lost a durable event: end the
                        # stream so the client reconnects with its cursor and
                        # replays the gap losslessly.
                        log.warning("event_bus.sse_overflow_close", user_id=user.id)
                        return
                    # Re-arm the pull before yielding so no event is missed.
                    nxt = asyncio.ensure_future(anext(stream))
                    if env.topic == RESET_TOPIC:
                        log.info("event_bus.sse_reset", reason="epoch", user_id=user.id)
                        last_write = loop.time()
                        yield _control_frame(
                            "reset", str(env.payload["epoch"]), int(env.payload["head"])
                        )
                        max_sent = 0
                        continue
                    if is_internal(env.topic) or not _visible_to(env, user.id):
                        continue
                    if env.id is not None:
                        if env.id <= max_sent:
                            continue  # already replayed
                        max_sent = env.id
                    last_write = loop.time()
                    yield _frame(env)
            finally:
                # Cancel the orphaned pull on client disconnect / shutdown so the
                # bus subscription's queue isn't left with a dangling reader.
                nxt.cancel()
                with contextlib.suppress(BaseException):
                    await nxt

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_SSE_HEADERS)
