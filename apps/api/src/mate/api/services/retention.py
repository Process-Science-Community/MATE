"""The daily clean-up: everything that is kept for a limited time only.

======================  =============================  =================================
What                    How long                       Setting
======================  =============================  =================================
Usage events            90 days, or the user's choice  ``USAGE_RETENTION_DAYS``
MCP calls (admin view)  with the usage events          ``USAGE_RETENTION_DAYS``
Finished jobs           90 days                        ``JOB_RETENTION_DAYS`` (0 = keep)
Module feedback         365 days                       ``modules/feedback.py:KEEP_DAYS``
Unconfirmed uploads     hours                          ``ingest/staging.py``
Record of a deletion    90 days                        ``user_deletion.py:KEEP_RECORD``
Published datasets      their own retention date       set by the curator
======================  =============================  =================================

Chats with MATE AI are not in the list because the server never stores them.

It runs when the API starts and then once a day. Each step stands alone, so one that fails
does not keep the others from running, and the outcome is kept for the admin overview.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mate.api.config import get_settings
from mate.api.db.models import SystemSetting
from mate.api.hub.service import disable_expired
from mate.api.ingest.staging import sweep_staging
from mate.api.jobs.maintenance import prune_old_jobs
from mate.api.modules.feedback import prune_feedback
from mate.api.services.usage_retention import prune_usage, sanitize_stored_usage
from mate.api.services.user_deletion import finish_deletions

log = structlog.get_logger("retention")

INTERVAL_SECONDS = 24 * 60 * 60
LAST_RUN_KEY = "retention.last_run"

Sessions = async_sessionmaker[AsyncSession]


async def run_retention(sessions: Sessions) -> dict[str, int | None]:
    """Run every step once. Maps each step to what it removed, None if it failed."""

    def in_session(step: Callable[[AsyncSession], Awaitable[int]]) -> Callable[[], Awaitable[int]]:
        async def run() -> int:
            async with sessions() as session:
                return await step(session)

        return run

    steps: dict[str, Callable[[], Awaitable[int]]] = {
        "usage_events": in_session(prune_usage),
        "usage_content": lambda: sanitize_stored_usage(sessions),
        "jobs": in_session(lambda s: prune_old_jobs(s, get_settings().job_retention_days)),
        "module_feedback": in_session(prune_feedback),
        "datasets_withdrawn": in_session(disable_expired),
        "deleted_accounts": lambda: finish_deletions(sessions),
        "staged_uploads": lambda: asyncio.to_thread(sweep_staging),
    }
    outcome: dict[str, int | None] = {}
    for name, step in steps.items():
        try:
            outcome[name] = await step()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            outcome[name] = None
            log.warning("retention.step_failed", step=name, error=str(exc))
    done = {name: count for name, count in outcome.items() if count}
    if done:
        log.info("retention.done", **done)
    await _remember(sessions, outcome)
    return outcome


async def _remember(sessions: Sessions, outcome: dict[str, int | None]) -> None:
    value: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "removed": outcome}
    try:
        async with sessions() as session:
            await session.merge(SystemSetting(key=LAST_RUN_KEY, value_json=value))
            await session.commit()
    except Exception as exc:
        log.warning("retention.outcome_not_stored", error=str(exc))


async def retention_loop(sessions: Sessions) -> None:
    while True:
        # Work first, then sleep: a server restarted daily would never get to it.
        await run_retention(sessions)
        await asyncio.sleep(INTERVAL_SECONDS)


__all__ = ["INTERVAL_SECONDS", "LAST_RUN_KEY", "retention_loop", "run_retention"]
