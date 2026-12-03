"""Platform pub/sub event bus (03-bus).

Consumers:

  - The frontend, via `GET /api/v1/events` (SSE, topic-filtered, replayable)
    and per-job `GET /api/v1/jobs/{id}/stream` - CLUSTER-scope observers.
  - MCP `wait_for_job` and module SDK `ctx.bus.subscribe` - CLUSTER observers.
  - The platform's work subscribers (job recorder, module processing,
    `@on_event` runners) - LOCAL scope: they act once, where the event was
    raised.

Each subscriber is fed via its own bounded queue so a slow consumer can never
block the publisher or other consumers. When the queue is full the oldest
event is dropped - better to lose a `job.progress` tick than stall the whole
pipeline. A dropped *durable* event is counted on the subscription
(`dropped_durable`) so an SSE stream can close and let the client replay.

Storage and cross-instance transport sit behind `BusBackend`; this step ships
`InProcessBackend` (one process, in-memory replay ring).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import Settings
from mate.api.events.backend import BusBackend
from mate.api.events.inprocess_backend import InProcessBackend
from mate.api.events.policy import RESET_TOPIC, is_control, is_durable, topic_matches
from mate.api.events.types import (
    BusHealth,
    Cursor,
    EventEnvelope,
    ReplayPage,
    Scope,
)

log = structlog.get_logger(__name__)

DEFAULT_QUEUE_MAXSIZE = 256

# Kept for importers of the old private name; `policy.topic_matches` is the one matcher.
_topic_matches = topic_matches


class _Subscription:
    """One subscriber's queue; iterated by the consumer (`EventSubscription`).

    A plain class iterator, not an async generator: cancelling a pending
    `anext()` (an idle timeout in a caller) cannot close it.
    """

    def __init__(self, patterns: tuple[str, ...], scope: Scope, maxsize: int) -> None:
        self.patterns = patterns
        self.scope = scope
        self.queue: asyncio.Queue[EventEnvelope] = asyncio.Queue(maxsize=maxsize)
        self.drops = 0
        self._dropped_durable = 0

    @property
    def dropped_durable(self) -> int:
        return self._dropped_durable

    def matches(self, topic: str) -> bool:
        return any(topic_matches(p, topic) for p in self.patterns)

    def offer(self, env: EventEnvelope) -> None:
        try:
            self.queue.put_nowait(env)
            return
        except asyncio.QueueFull:
            pass
        try:
            dropped = self.queue.get_nowait()
            if dropped.id is not None:
                self._dropped_durable += 1
            self.queue.put_nowait(env)
        except (asyncio.QueueEmpty, asyncio.QueueFull):
            pass
        self.drops += 1
        if self.drops == 1 or self.drops % 100 == 0:
            log.warning(
                "event_bus.subscriber_dropping",
                patterns=self.patterns,
                scope=self.scope.value,
                drops=self.drops,
                dropped_durable=self._dropped_durable,
            )

    def __aiter__(self) -> _Subscription:
        return self

    async def __anext__(self) -> EventEnvelope:
        return await self.queue.get()


class EventSchemaError(ValueError):
    """Raised by `EventBus.publish` when a payload fails the registered
    Pydantic schema for its topic (§5.7a). Surfacing fast at the publish
    site keeps producer bugs out of subscriber queues - subscribers only
    ever see validated payloads.
    """


class EventBus:
    def __init__(self, backend: BusBackend | None = None) -> None:
        self._backend: BusBackend = backend if backend is not None else InProcessBackend()
        self._subs: list[_Subscription] = []
        # Topic → Pydantic model. Modules register via `events.py` at load
        # time (see loader._register_module_events); the platform-emitted
        # `job.*` and `log.imported` topics are left unregistered so they
        # don't need to round-trip through Pydantic.
        self._schemas: dict[str, type[BaseModel]] = {}
        self._started = False

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if not self._started:
            await self._backend.start(self)
            self._started = True

    async def stop(self, *, drain_s: float = 5.0) -> None:
        if self._started:
            self._started = False
            await self._backend.stop(drain_s=drain_s)

    @property
    def epoch(self) -> str:
        return self._backend.epoch

    @property
    def instance_id(self) -> str:
        return self._backend.instance

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    def health(self) -> BusHealth:
        return self._backend.health()

    # -------------------------------------------------------------- schemas

    def register_schema(self, topic: str, model: type[BaseModel]) -> None:
        """Register a Pydantic model for `topic`. Exact-match only - wildcard
        patterns are deliberately unsupported here (they'd make multi-match
        ambiguous). Re-registering the same topic with a different model
        raises.
        """
        existing = self._schemas.get(topic)
        if existing is not None and existing is not model:
            raise EventSchemaError(
                f"Topic {topic!r} already has a schema registered: {existing!r}."
            )
        self._schemas[topic] = model

    # Platform routing keys that live alongside a module's domain payload.
    # They are preserved across schema validation so a module-authored schema
    # that doesn't model them can't strip them - the SSE fan-out and the
    # loader's @on_event dispatch both key on `user_id` for tenant isolation.
    _RESERVED_KEYS = ("user_id", "log_id")

    def _envelope(self, topic: str, payload: dict[str, Any]) -> EventEnvelope:
        schema = self._schemas.get(topic)
        if schema is not None:
            reserved = {k: payload[k] for k in self._RESERVED_KEYS if k in payload}
            try:
                payload = schema.model_validate(payload).model_dump()
            except ValidationError as exc:
                raise EventSchemaError(
                    f"Event {topic!r} payload failed schema validation: {exc}"
                ) from exc
            # Re-attach without clobbering a value the schema legitimately set.
            for key, value in reserved.items():
                payload.setdefault(key, value)
        return EventEnvelope(
            topic=topic, payload=payload, origin=self._backend.instance, uid=uuid.uuid4().hex
        )

    # -------------------------------------------------------------- publish

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        """Publish best-effort. Never raises except `EventSchemaError`."""
        if is_control(topic):
            raise ValueError(f"{topic!r} is a control topic; use broadcast()")
        env = self._backend.stamp(self._envelope(topic, payload))
        self._dispatch_published(env)
        self._backend.enqueue(env)

    async def publish_and_commit(
        self, session: AsyncSession, events: Sequence[tuple[str, dict[str, Any]]]
    ) -> list[EventEnvelope]:
        """Commit `session` together with `events`; dispatch only once committed.

        Raises (and dispatches nothing) when the commit fails, so subscribers
        never see an event whose state change was rolled back.
        """
        envs = [self._envelope(topic, payload) for topic, payload in events]
        for env in envs:
            if is_control(env.topic):
                raise ValueError(f"{env.topic!r} is a control topic; use broadcast()")
        written = await self._backend.write_in_tx(session, envs)
        await session.commit()
        out = [self._backend.stamp(env) for env in written]
        for env in out:
            self._dispatch_published(env)
        return out

    async def broadcast(self, topic: str, payload: dict[str, Any]) -> None:
        """Send a `_ctl.*` control event to CLUSTER subscribers on every
        instance, this one included. Not durable: receivers also reconcile
        from database state."""
        if not is_control(topic):
            raise ValueError(f"broadcast() takes `_ctl.*` topics only, got {topic!r}")
        env = self._envelope(topic, payload)
        self._dispatch(env, remote=True)
        self._backend.enqueue(env)

    # ------------------------------------------------- backend → subscribers

    def deliver_remote(self, env: EventEnvelope) -> None:
        """An event published by another instance (CLUSTER subscribers only)."""
        self._dispatch(env, remote=True)

    def deliver_reset(self, epoch: str, head: int) -> None:
        """The replay cursor space changed: tell every CLUSTER subscriber."""
        env = EventEnvelope(topic=RESET_TOPIC, payload={"epoch": epoch, "head": head})
        for sub in list(self._subs):
            if sub.scope is Scope.CLUSTER:
                sub.offer(env)

    def _dispatch_published(self, env: EventEnvelope) -> None:
        """An event published here. A durable one goes to CLUSTER subscribers
        through the backend's listener when it has one, so they get it with its
        id and in id order (SSE cursors, overflow detection, replay dedupe all
        rely on both); LOCAL work subscribers get it now."""
        if self._backend.cluster_via_listener and is_durable(env.topic):
            for sub in list(self._subs):
                if sub.scope is Scope.LOCAL and sub.matches(env.topic):
                    sub.offer(env)
            return
        self._dispatch(env, remote=False)

    def _dispatch(self, env: EventEnvelope, *, remote: bool) -> None:
        for sub in list(self._subs):
            if remote and sub.scope is not Scope.CLUSTER:
                continue
            if sub.matches(env.topic):
                sub.offer(env)

    # ------------------------------------------------------------ subscribe

    @contextlib.asynccontextmanager
    async def subscribe(
        self,
        patterns: Iterable[str] = ("*",),
        *,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        scope: Scope = Scope.LOCAL,
    ) -> AsyncIterator[_Subscription]:
        """Yield an async iterator of envelopes matching any of `patterns`.

        LOCAL (default) sees this process's publishes; CLUSTER also sees other
        instances', control broadcasts and `_bus.reset`.
        """
        sub = _Subscription(tuple(patterns) or ("*",), scope, queue_maxsize)
        self._subs.append(sub)
        try:
            yield sub
        finally:
            with contextlib.suppress(ValueError):
                self._subs.remove(sub)

    # --------------------------------------------------------------- replay

    async def replay(
        self, *, user_id: str, patterns: Sequence[str], after: Cursor | None, limit: int
    ) -> ReplayPage:
        """`user_id`'s durable events after `after` that match `patterns`.

        `reset` when the cursor is from another epoch, fell out of the retained
        window, or more than `limit` rows match: the client must re-hydrate.
        """
        epoch = self._backend.epoch
        if after is not None and after.epoch != epoch:
            _, _, head = await self._backend.replay(user_id=user_id, after=None, limit=0)
            return ReplayPage(events=[], reset=True, epoch=epoch, head=head)
        rows, reset, head = await self._backend.replay(user_id=user_id, after=after, limit=limit)
        pats = tuple(patterns) or ("*",)
        events = [e for e in rows if any(topic_matches(p, e.topic) for p in pats)]
        return ReplayPage(events=[] if reset else events, reset=reset, epoch=epoch, head=head)


def resolve_bus_backend(settings: Settings) -> Literal["inprocess", "postgres"]:
    """The backend `create_event_bus` builds for these settings.

    `auto` still means in-process (03-bus §6 has `auto` = postgres on a PostgreSQL
    URL; flipping it changes the single-pod VM and is a separate, deliberate step).
    """
    return "inprocess" if settings.bus_backend in ("auto", "inprocess") else "postgres"


def create_event_bus(settings: Settings) -> EventBus:
    """The bus for this process.

    `BUS_BACKEND=postgres` (PostgreSQL `DATABASE_URL` only) selects the Postgres
    backend; see `resolve_bus_backend` for `auto`.
    """
    if resolve_bus_backend(settings) == "inprocess":
        return EventBus(InProcessBackend())
    from sqlalchemy.engine import make_url

    if make_url(settings.database_url).get_backend_name() != "postgresql":
        raise ValueError("BUS_BACKEND=postgres needs a PostgreSQL DATABASE_URL")
    # Imported lazily: lite installs never load the Postgres-only module.
    from mate.api.db.engine import get_engine
    from mate.api.db.listen import get_pg_listener
    from mate.api.events.pg_backend import PgBusConfig, PostgresBackend

    cfg = PgBusConfig(
        max_payload_bytes=settings.bus_max_payload_bytes,
        notify_inline_max_bytes=settings.bus_notify_inline_max_bytes,
        outbox_max=settings.bus_outbox_max,
        outbox_batch=settings.bus_outbox_batch,
        outbox_flush_ms=settings.bus_outbox_flush_ms,
        progress_min_interval_ms=settings.bus_progress_min_interval_ms,
        retention_minutes=settings.bus_retention_minutes,
    )
    return EventBus(PostgresBackend(get_engine(), cfg, listener=get_pg_listener()))


_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    if _bus is None:
        raise RuntimeError("Event bus is not initialised - startup did not run.")
    return _bus


def set_event_bus(bus: EventBus | None) -> None:
    global _bus
    _bus = bus
