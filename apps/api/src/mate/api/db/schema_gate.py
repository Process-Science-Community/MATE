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
touches the DB.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import Literal

import structlog
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from mate.api.db.engine import get_engine

log = structlog.get_logger(__name__)

SchemaState = Literal["ok", "ahead", "behind"]

# apps/api/alembic, shipped next to the source in the image (apps/api/Dockerfile).
ALEMBIC_DIR = Path(__file__).resolve().parents[4] / "alembic"
# How often the gate re-reads the revision while it waits.
POLL_S = 2.0


class SchemaGateTimeoutError(RuntimeError):
    """The database did not reach this image's schema within ``SCHEMA_WAIT_S``."""


@cache
def script_directory() -> ScriptDirectory:
    if not (ALEMBIC_DIR / "env.py").is_file():
        raise RuntimeError(f"alembic scripts not found at {ALEMBIC_DIR}")
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    return ScriptDirectory.from_config(cfg)


def image_heads() -> frozenset[str]:
    return frozenset(script_directory().get_heads())


def _known(script: ScriptDirectory, rev: str) -> bool:
    try:
        script.get_revision(rev)  # raises for a revision this image does not ship
    except Exception:
        return False
    return True


def classify(db_revisions: Iterable[str], script: ScriptDirectory | None = None) -> SchemaState:
    """Compare the DB's ``alembic_version`` rows with this image's scripts."""
    revs = frozenset(db_revisions)
    if not revs:
        return "behind"
    sd = script if script is not None else script_directory()
    if any(not _known(sd, r) for r in revs):
        return "ahead"
    return "ok" if revs == frozenset(sd.get_heads()) else "behind"


def _read_revisions(conn: Connection) -> list[str]:
    if not inspect(conn).has_table("alembic_version"):
        return []
    return [str(r) for (r,) in conn.execute(text("SELECT version_num FROM alembic_version"))]


async def read_db_revisions(engine: AsyncEngine | None = None) -> list[str]:
    eng = engine if engine is not None else get_engine()
    async with eng.connect() as conn:
        return await conn.run_sync(_read_revisions)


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
