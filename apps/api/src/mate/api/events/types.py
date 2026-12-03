"""Bus value types (03-bus §4.1): scopes, envelopes, replay cursors."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

_EPOCH_RE = re.compile(r"[A-Za-z0-9-]{1,32}")


class Scope(StrEnum):
    """Which publishes a subscriber sees.

    LOCAL: only events published in this process (work subscribers: a handler
    must run once, where the event was raised). CLUSTER: events from every
    instance, plus control broadcasts and ``_bus.reset`` (observers: SSE, MCP,
    module SDK subscribers).
    """

    LOCAL = "local"
    CLUSTER = "cluster"


@dataclass(frozen=True)
class EventEnvelope:
    topic: str
    payload: dict[str, Any]
    ts: float = field(default_factory=time.time)
    # Durable, commit-ordered id within `epoch`; None for ephemeral, internal and
    # not-yet-written events.
    id: int | None = None
    epoch: str | None = None
    origin: str | None = None  # instance_id() of the publisher
    uid: str | None = None  # uuid4 hex, stable across delivery paths

    @property
    def cursor(self) -> Cursor | None:
        if self.id is None or self.epoch is None:
            return None
        return Cursor(self.epoch, self.id)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"topic": self.topic, "payload": self.payload, "ts": self.ts}
        cursor = self.cursor
        if cursor is not None:
            out["id"] = str(cursor)
        return out


@dataclass(frozen=True)
class Cursor:
    """An SSE resume point: ``<epoch>:<id>`` (the ``Last-Event-ID`` value)."""

    epoch: str
    id: int

    @staticmethod
    def parse(raw: str | None) -> Cursor | None:
        """Parse ``epoch:id``; anything malformed is treated as absent."""
        if not raw:
            return None
        epoch, sep, num = raw.strip().rpartition(":")
        if not sep or not _EPOCH_RE.fullmatch(epoch) or not num.isdigit() or len(num) > 19:
            return None
        return Cursor(epoch, int(num))

    def __str__(self) -> str:
        return f"{self.epoch}:{self.id}"


@dataclass(frozen=True)
class ReplayPage:
    events: list[EventEnvelope]
    reset: bool  # the cursor is unusable: the client must re-hydrate
    epoch: str
    head: int  # highest durable id at replay time


@dataclass(frozen=True)
class BusHealth:
    backend: str
    epoch: str
    instance_id: str
    subscribers: int
    listener_up: bool | None = None  # None: the backend has no listener
    outbox_depth: int = 0
    outbox_dropped: int = 0


class EventSubscription(Protocol):
    """What ``EventBus.subscribe`` yields: an async iterator of envelopes."""

    def __aiter__(self) -> AsyncIterator[EventEnvelope]: ...

    async def __anext__(self) -> EventEnvelope: ...

    @property
    def dropped_durable(self) -> int:
        """Durable events dropped because the queue was full (a gap the
        subscriber cannot see otherwise)."""
        ...
