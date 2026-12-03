"""Single-process bus backend: an in-memory ring of durable events (03-bus §6).

Ids are process-local and strictly increasing; `epoch` is `local-<boot uuid>`,
so a restart changes it and a client resuming with an old cursor is told to
re-hydrate. Replay serves the last `ring_size` durable events, which makes the
SSE replay/reset path identical on SQLite and on Postgres.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections import deque
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.events.policy import is_durable
from mate.api.events.types import BusHealth, Cursor, EventEnvelope
from mate.api.instance import instance_id

if TYPE_CHECKING:
    from mate.api.events.bus import EventBus

RING_SIZE = 5000


class InProcessBackend:
    name = "inprocess"

    def __init__(
        self, *, ring_size: int = RING_SIZE, epoch: str | None = None, instance: str | None = None
    ) -> None:
        self.instance = instance or instance_id()
        self._epoch = epoch or f"local-{uuid.uuid4().hex[:8]}"
        self._ring: deque[EventEnvelope] = deque(maxlen=ring_size)
        self._next_id = 1
        # Highest id that has left the ring: a cursor at or above it is complete.
        self._evicted_upto = 0
        self._bus: EventBus | None = None

    @property
    def epoch(self) -> str:
        return self._epoch

    @property
    def cluster_via_listener(self) -> bool:
        return False  # one process: the ring stamps ids at publish

    async def start(self, bus: EventBus) -> None:
        self._bus = bus

    async def stop(self, *, drain_s: float) -> None:
        self._bus = None

    def stamp(self, env: EventEnvelope) -> EventEnvelope:
        if env.id is not None or not is_durable(env.topic):
            return env
        env = dataclasses.replace(env, id=self._next_id, epoch=self._epoch)
        self._next_id += 1
        if len(self._ring) == self._ring.maxlen and self._ring:
            oldest_id = self._ring[0].id
            assert oldest_id is not None
            self._evicted_upto = oldest_id
        self._ring.append(env)
        return env

    def enqueue(self, env: EventEnvelope) -> None:
        # Single process: local dispatch already reached every subscriber.
        return None

    async def write_in_tx(
        self, session: AsyncSession, envs: Sequence[EventEnvelope]
    ) -> list[EventEnvelope]:
        # Nothing to write; the bus stamps after the caller's commit succeeds, so
        # a rolled-back transaction leaves no event in the ring.
        return list(envs)

    async def replay(
        self, *, user_id: str, after: Cursor | None, limit: int
    ) -> tuple[list[EventEnvelope], bool, int]:
        head = self._next_id - 1
        after_id = after.id if after is not None else head
        if after_id < self._evicted_upto or after_id > head:
            # Below the window (evicted), or a cursor from the future (cannot be
            # this epoch's): either way the client's state is unknown.
            return [], True, head
        out: list[EventEnvelope] = []
        for env in self._ring:
            assert env.id is not None
            if env.id <= after_id or env.payload.get("user_id") != user_id:
                continue
            if len(out) == limit:
                return [], True, head
            out.append(env)
        return out, False, head

    def health(self) -> BusHealth:
        subs = self._bus.subscriber_count if self._bus is not None else 0
        return BusHealth(
            backend=self.name, epoch=self._epoch, instance_id=self.instance, subscribers=subs
        )
