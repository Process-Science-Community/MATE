"""The storage/transport seam behind `EventBus` (03-bus §4.1).

`InProcessBackend` (this step) serves a single process: SQLite, `make lite`,
tests. `PostgresBackend` (B3/B4) adds the outbox, `bus_events` and LISTEN.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.events.types import BusHealth, Cursor, EventEnvelope

if TYPE_CHECKING:
    from mate.api.events.bus import EventBus


class BusBackend(Protocol):
    name: str
    instance: str  # origin id of this process: mate.api.instance.instance_id()

    async def start(self, bus: EventBus) -> None:
        """Begin delivering; remote events go to `bus.deliver_remote`, epoch
        changes to `bus.deliver_reset`."""
        ...

    async def stop(self, *, drain_s: float) -> None: ...

    def stamp(self, env: EventEnvelope) -> EventEnvelope:
        """Give a committed durable event its id synchronously where the backend
        can (the in-process ring). Returns `env` unchanged when it already has an
        id, is not durable, or ids are assigned later by the database."""
        ...

    def enqueue(self, env: EventEnvelope) -> None:
        """Hand a published event to the wire. Non-blocking, never raises."""
        ...

    async def write_in_tx(
        self, session: AsyncSession, envs: Sequence[EventEnvelope]
    ) -> list[EventEnvelope]:
        """Write durable events inside the caller's open transaction (the caller
        commits). Returns the envelopes, with ids where the write assigned them."""
        ...

    async def replay(
        self, *, user_id: str, after: Cursor | None, limit: int
    ) -> tuple[list[EventEnvelope], bool, int]:
        """`user_id`'s durable events with id > `after.id`, oldest first.

        Returns `(events, reset, head)`; `reset` when the cursor fell below the
        retained window or more than `limit` rows match. The caller has already
        checked the epoch.
        """
        ...

    @property
    def epoch(self) -> str: ...

    @property
    def cluster_via_listener(self) -> bool:
        """True when this backend delivers durable events to CLUSTER subscribers
        itself (commit order, with ids), including the ones this instance
        publishes: the bus then dispatches durable publishes to LOCAL
        subscribers only."""
        ...

    def health(self) -> BusHealth: ...
