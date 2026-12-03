"""Startup schema gate (04-state-storage §3.8.3).

The api no longer migrates on boot in containers (the migrate Job does, 04 §3.13),
so a pod can start before the Job has finished. It must not serve until the
database has reached this image's alembic head:

- ``ok``: the DB revision is this image's head.
- ``ahead``: the DB revision is unknown to this image's scripts, i.e. a newer
  release already migrated and this pod is N-1 during a rollout or rollback.
  Expand/contract keeps that schema compatible, so this is also OK.
- ``behind``: the DB revision is an older revision of this image (or there is
  no ``alembic_version`` at all): keep waiting for the migrate Job.

One read at startup (retried until ``SCHEMA_WAIT_S``); the readiness probe never
touches the DB. The judgement itself is ``mate.api.db.migrate.classify``, the same
one ``mate-api-migrate`` exits on, so "the Job succeeded" and "the pods pass the
gate" cannot disagree.
"""

from __future__ import annotations

import asyncio
import time
from typing import Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from mate.api.db.engine import get_engine
from mate.api.db.migrate import SchemaState, classify, image_heads, read_revisions

log = structlog.get_logger(__name__)

# How often the gate re-reads the revision while it waits.
POLL_S = 2.0


class SchemaGateTimeoutError(RuntimeError):
    """The database did not reach this image's schema within ``SCHEMA_WAIT_S``."""


async def read_db_revisions(engine: AsyncEngine | None = None) -> list[str]:
    eng = engine if engine is not None else get_engine()
    async with eng.connect() as conn:
        return await conn.run_sync(read_revisions)


async def wait_for_schema(*, wait_s: float, engine: AsyncEngine | None = None) -> SchemaState:
    """Block until the schema is ``ok`` or ``ahead``; raise ``SchemaGateTimeoutError``
    after ``wait_s``. DB errors (failover, not up yet) count as "keep waiting"."""
    deadline = time.monotonic() + wait_s
    heads = sorted(image_heads())
    last: str | None = None
    while True:
        try:
            revs = await read_db_revisions(engine)
            state: SchemaState | Literal["unavailable"] = classify(revs)
            detail = f"db={sorted(revs)} image={heads}"
        except Exception as exc:
            state, detail = "unavailable", f"{type(exc).__name__}: {exc}"
        if state == "ok" or state == "ahead":
            log.info("schema_gate.passed", state=state, detail=detail)
            return state
        if state != last:
            log.warning("schema_gate.waiting", state=state, detail=detail)
            last = state
        if time.monotonic() >= deadline:
            raise SchemaGateTimeoutError(
                f"database schema not at this image's head after {wait_s:g}s ({state}: {detail})"
            )
        await asyncio.sleep(min(POLL_S, max(0.0, deadline - time.monotonic())))
