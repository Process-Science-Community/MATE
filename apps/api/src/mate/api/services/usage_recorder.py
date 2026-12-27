"""Writes server-emitted usage events: requests, job outcomes, MCP calls.

The all-requests ``UsageTrackingMiddleware`` would cost one consent SELECT plus one write
transaction per API call if it recorded synchronously. Instead it enqueues a draft here
(pure in-memory, nothing on the request path) and a single background task drains the
queue every couple of seconds. Job outcomes and MCP calls are written directly through
:func:`record_server_event`. Both end in :func:`_write`, which checks the account's
consent and drops everything that is not on the allowlist (``usage_sanitizer``).
Tracking failures are logged and dropped, never surfaced to what they describe.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import AnalyticsEvent, User
from mate.api.services.analytics_objects import (
    ObjectRef,
    derive_server_objects,
    persist_event_objects,
)
from mate.api.services.usage_config import effective_config, recording_clock
from mate.api.services.usage_sanitizer import safe_server_properties

log = structlog.get_logger("usage.recorder")

_MAX_PENDING = 10_000
_DRAIN_INTERVAL_SECONDS = 2.0
# Bound one drain; leftovers are picked up by the next round.
_DRAIN_BATCH = 500


@dataclass(frozen=True)
class ServerEventDraft:
    user_id: str
    event_type: str
    event_name: str
    # Built with ``usage_sanitizer.safe_route_path``: the route with only ids filled in.
    path: str | None
    duration_ms: int | None
    properties: dict[str, Any] | None
    # OCEL object refs beyond the ones derived from path and properties.
    objects: tuple[ObjectRef, ...] = ()
    occurred_at: datetime = field(default_factory=recording_clock)


_pending: deque[ServerEventDraft] = deque(maxlen=_MAX_PENDING)
# Both belong to the event loop of the running writer, which replaces them when it starts.
_wakeup = asyncio.Event()
_draining = asyncio.Lock()


def enqueue_server_event(draft: ServerEventDraft) -> None:
    """Queue one draft for the background writer. Sync, alloc-only, never raises."""
    _pending.append(draft)
    if len(_pending) >= _DRAIN_BATCH:
        _wakeup.set()


def discard_pending(user_id: str) -> None:
    """Forget the queued drafts of an account that is being deleted."""
    kept = [d for d in _pending if d.user_id != user_id]
    _pending.clear()
    _pending.extend(kept)


async def _write(session: AsyncSession, user_id: str, drafts: list[ServerEventDraft]) -> int:
    """Store one account's drafts in one transaction, if it is being recorded."""
    cfg = await effective_config(session, user_id)
    if cfg.recording_since is not None:
        since = cfg.recording_since.replace(tzinfo=None)
        drafts = [d for d in drafts if d.occurred_at >= since]
    if not drafts or not cfg.enabled or await session.get(User, user_id) is None:
        return 0
    now = datetime.now(UTC).replace(tzinfo=None)
    events = [
        AnalyticsEvent(
            user_id=user_id,
            # Backend events have no browser session; a sentinel keeps the
            # NOT NULL column satisfied and lets queries filter them out.
            session_id="server",
            anon_user_id=cfg.anon_user_id_seed,
            source="server",
            event_type=draft.event_type[:32],
            event_name=draft.event_name[:128],
            duration_ms=draft.duration_ms,
            path=(draft.path or None) and draft.path[:512],
            properties=safe_server_properties(draft.properties),
            occurred_at=draft.occurred_at,
            server_received_at=now,
        )
        for draft in drafts
    ]
    session.add_all(events)
    await session.flush()
    event_refs: list[tuple[int, list[ObjectRef]]] = []
    for event, draft in zip(events, drafts, strict=True):
        refs, _ = derive_server_objects(
            path=event.path,
            properties=event.properties,
            anon_user_id=cfg.anon_user_id_seed,
            extra=list(draft.objects),
        )
        event_refs.append((event.id, refs))
    await persist_event_objects(session, user_id=user_id, event_refs=event_refs, relations=set())
    await session.commit()
    return len(events)


async def record_server_event(
    session: AsyncSession,
    *,
    user_id: str,
    event_name: str,
    event_type: str = "operation",
    path: str | None = None,
    duration_ms: int | None = None,
    properties: dict[str, Any] | None = None,
    objects: list[ObjectRef] | None = None,
) -> None:
    """Record one event now. A failure is logged, never raised.

    Commits on the passed session - callers should hand it a session they own.
    """
    draft = ServerEventDraft(
        user_id=user_id,
        event_type=event_type,
        event_name=event_name,
        path=path,
        duration_ms=duration_ms,
        properties=properties,
        objects=tuple(objects or ()),
    )
    try:
        await _write(session, user_id, [draft])
    except Exception:
        log.warning("server_event.record_failed", event_name=event_name, exc_info=True)
        with contextlib.suppress(Exception):
            await session.rollback()


async def _drain() -> None:
    """Write what is queued, and what another drain has taken but not stored yet."""
    async with _draining:
        while await _drain_once() > 0:
            pass


async def _drain_once() -> int:
    """Write up to ``_DRAIN_BATCH`` queued drafts. Returns how many left the queue."""
    by_user: dict[str, list[ServerEventDraft]] = {}
    taken = 0
    while _pending and taken < _DRAIN_BATCH:
        draft = _pending.popleft()
        by_user.setdefault(draft.user_id, []).append(draft)
        taken += 1
    # One transaction per account, so an account deleted in between (its rows have nothing
    # to point at) costs only its own events.
    sm = get_sessionmaker()
    for user_id, drafts in by_user.items():
        try:
            async with sm() as session:
                await _write(session, user_id, drafts)
        except Exception as exc:
            log.warning("usage.recorder.write_failed", events=len(drafts), error=str(exc))
    return taken


async def server_event_writer_loop() -> None:
    """Drain the draft queue every ``_DRAIN_INTERVAL_SECONDS`` (or when full)."""
    global _wakeup, _draining
    _wakeup, _draining = asyncio.Event(), asyncio.Lock()
    while True:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_wakeup.wait(), timeout=_DRAIN_INTERVAL_SECONDS)
        _wakeup.clear()
        try:
            await _drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("usage.recorder.drain_failed", error=str(exc))


async def flush_pending_for_tests() -> None:
    """Drain everything synchronously - deterministic hook for the test suite."""
    await _drain()
