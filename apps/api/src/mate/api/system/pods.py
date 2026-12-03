"""Per-pod heartbeat rows in ``pod_heartbeats`` (04-state-storage §3.8.2, §3.12).

Every process (api, worker, all) upserts its row on start and every
``HEARTBEAT_INTERVAL_S``, deletes it on a clean shutdown, and the
``retention.pod_heartbeats`` tick removes rows of pods that died without one.
Admin → System lists the live ones (S14). Timestamps are the DB clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from typing import Any

import structlog
from sqlalchemy import delete

from mate.api.db.dialect import db_utcnow, db_utcnow_plus
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import PodHeartbeat
from mate.api.db.resilience import with_db_retry
from mate.api.db.upsert import upsert_insert
from mate.api.instance import instance_id

log = structlog.get_logger(__name__)

HEARTBEAT_INTERVAL_S = 15.0
# A row older than this belongs to a pod that died without deleting it.
STALE_AFTER_S = 3600
# Bound on the shutdown delete: the pod is going away, the retention tick
# removes the row anyway if this does not make it.
_STOP_DEADLINE_S = 3.0


class PodHeartbeatWriter:
    """Writes this process's ``pod_heartbeats`` row until ``stop()``."""

    def __init__(
        self,
        *,
        role: str,
        version: str,
        interval_s: float = HEARTBEAT_INTERVAL_S,
        stats: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.pod_id = instance_id()
        self.role = role
        self.version = version[:64]
        self.interval_s = interval_s
        self._stats = stats
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def _upsert(self) -> None:
        stats: dict[str, Any] = {"pid": os.getpid()}
        if self._stats is not None:
            stats.update(self._stats())
        async with get_sessionmaker()() as session:
            now = db_utcnow(session)
            stmt = upsert_insert(session, PodHeartbeat.__table__).values(
                pod_id=self.pod_id,
                role=self.role,
                version=self.version,
                started_at=now,
                last_seen_at=now,
                stats=stats,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["pod_id"],
                set_={"last_seen_at": stmt.excluded.last_seen_at, "stats": stmt.excluded.stats},
            )
            await session.execute(stmt)
            await session.commit()

    async def beat_once(self) -> None:
        await with_db_retry(self._upsert, op="pods.heartbeat")

    async def start(self) -> None:
        """First beat inline (startup order, 04 §3.8.2), then the loop."""
        try:
            await self.beat_once()
        except Exception as exc:
            # The DB passed the schema gate a moment ago; the loop keeps trying.
            log.warning("pods.heartbeat_failed", error=f"{type(exc).__name__}: {exc}")
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="pod-heartbeat")

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), self.interval_s)
            if self._stopping.is_set():
                return
            try:
                await self.beat_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("pods.heartbeat_failed", error=f"{type(exc).__name__}: {exc}")

    async def stop(self) -> None:
        """Stop beating and delete this pod's row (bounded, never raises)."""
        task, self._task = self._task, None
        if task is not None:
            # Let a beat in flight finish instead of cancelling it mid-statement
            # (a half-cancelled DB call can keep its connection in a transaction).
            self._stopping.set()
            _done, pending = await asyncio.wait({task}, timeout=_STOP_DEADLINE_S)
            if pending:
                task.cancel()
                await asyncio.wait({task})

        async def _delete() -> None:
            async with get_sessionmaker()() as session:
                await session.execute(
                    delete(PodHeartbeat).where(PodHeartbeat.pod_id == self.pod_id)
                )
                await session.commit()

        try:
            await asyncio.wait_for(
                with_db_retry(_delete, op="pods.delete", deadline_s=_STOP_DEADLINE_S),
                timeout=_STOP_DEADLINE_S + 1,
            )
        except Exception as exc:
            log.warning("pods.delete_failed", error=f"{type(exc).__name__}: {exc}")


async def prune_stale_heartbeats(max_age_s: int = STALE_AFTER_S) -> int:
    """Tick ``retention.pod_heartbeats``: drop rows not seen for ``max_age_s``."""
    async with get_sessionmaker()() as session:
        result = await session.execute(
            delete(PodHeartbeat).where(
                PodHeartbeat.last_seen_at < db_utcnow_plus(session, -max_age_s)
            )
        )
        await session.commit()
    removed = int(getattr(result, "rowcount", 0) or 0)
    if removed:
        log.info("retention.pod_heartbeats_pruned", pods=removed)
    return removed
