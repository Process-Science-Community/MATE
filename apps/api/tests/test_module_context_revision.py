"""Every module context carries its log's data revision (``mate.sdk.freshness``).

A module stamps a cached result with ``ctx.event_log.data_revision`` and serves it
only while the revision is unchanged - the freshness check that holds on every
pod (file mtimes don't: an S3-mode pod's copy is as old as its download). These
tests build contexts with the REAL ``ModuleLoader._make_context`` and hand them to
the REAL bridge code (``ctx_rpc.build_ctx_meta`` -> ``subprocess_worker``'s event
log proxy), so a path that drops the revision (unknown = recompute every time) or
freezes it (a stale result served after a reimport/filter/cell edit) fails here.
"""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime
from typing import Any, cast

from httpx import AsyncClient
from sqlalchemy import update

from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog
from mate.api.modules import get_module_loader
from mate.api.modules.ctx_rpc import build_ctx_meta
from mate.api.modules.event_log_access import EventLogAccess
from mate.api.modules.loader import _RestrictedEventLog  # pyright: ignore[reportPrivateUsage]
from mate.api.modules.subprocess_worker import _EventLogProxy  # pyright: ignore[reportPrivateUsage]
from mate.sdk import ModuleContext

from .conftest import TEST_USER_ID

_MODULE = "rev_probe_mod"  # not loaded: the context is built for any module id


async def _seed_log(revision: int) -> str:
    log_id = str(uuid.uuid4())
    async with get_sessionmaker()() as session:
        session.add(
            EventLog(
                id=log_id,
                user_id=TEST_USER_ID,
                name=log_id,
                status="ready",
                log_model="case_centric",
                data_revision=revision,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        await session.commit()
    return log_id


async def _set_revision(log_id: str, revision: int) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EventLog).where(EventLog.id == log_id).values(data_revision=revision)
        )
        await session.commit()


async def _context(log_id: str, **kw: Any) -> ModuleContext:
    return await cast(Any, get_module_loader())._make_context(_MODULE, log_id, TEST_USER_ID, **kw)


def _proxy_revision(ctx: ModuleContext) -> Any:
    """What a subprocess/JVM worker's ``ctx.event_log.data_revision`` answers."""
    return _EventLogProxy(cast(Any, None), "token", build_ctx_meta(ctx)).data_revision


async def test_contexts_carry_the_logs_current_data_revision(client: AsyncClient) -> None:
    """The primary view, the AI-restricted view and ``ctx.open_event_log`` views
    each report their own log's ``EventLog.data_revision``; a data change (the
    revision bumped in the DB) reaches the next context, while a view already
    handed out keeps the revision it was opened at (a result computed from it is
    stamped with the data it actually read)."""
    log_id, other_id = await _seed_log(7), await _seed_log(3)
    ctx = await _context(log_id)
    restricted = await _context(log_id, restrict_event_log=True)
    try:
        assert isinstance(ctx.event_log, EventLogAccess)
        assert ctx.event_log.data_revision == 7
        assert isinstance(restricted.event_log, _RestrictedEventLog)
        assert restricted.event_log.data_revision == 7  # readable behind the data wall
        other = await ctx.open_event_log(other_id)
        assert other.data_revision == 3  # type: ignore[attr-defined]

        await _set_revision(log_id, 8)
        await _set_revision(other_id, 4)
        fresh = await _context(log_id)
        try:
            assert fresh.event_log.data_revision == 8  # type: ignore[attr-defined]
            assert (await fresh.open_event_log(other_id)).data_revision == 4  # type: ignore[attr-defined]
        finally:
            shutil.rmtree(fresh.workdir, ignore_errors=True)
        assert ctx.event_log.data_revision == 7
    finally:
        shutil.rmtree(ctx.workdir, ignore_errors=True)
        shutil.rmtree(restricted.workdir, ignore_errors=True)


async def test_bridged_workers_see_the_same_data_revision(client: AsyncClient) -> None:
    """Subprocess/JVM modules read the revision from the ctx snapshot the host
    sends (``build_ctx_meta``): the same number the in-process view has, also for
    the AI-restricted context (whose raw paths stay withheld), and None - unknown,
    never fresh - for a context bound to no log."""
    log_id = await _seed_log(5)
    ctx = await _context(log_id)
    restricted = await _context(log_id, restrict_event_log=True)
    unbound = await _context("")
    try:
        assert build_ctx_meta(ctx)["data_revision"] == 5
        assert _proxy_revision(ctx) == 5

        walled = build_ctx_meta(restricted)
        assert walled["data_revision"] == 5
        assert "events_path" not in walled
        assert _proxy_revision(restricted) == 5

        assert _proxy_revision(unbound) is None
        assert _EventLogProxy(cast(Any, None), "token", {}).data_revision is None
    finally:
        for c in (ctx, restricted, unbound):
            shutil.rmtree(c.workdir, ignore_errors=True)
