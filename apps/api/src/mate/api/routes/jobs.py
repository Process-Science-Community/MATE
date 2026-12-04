"""/api/v1/jobs/* - full surface (§7.9.5).

GET  /jobs                       - paginated/filtered list (drives the drawer)
GET  /jobs/queue                 - whether the caller's queue is paused
GET  /jobs/{id}                  - detail / poll
POST /jobs/{id}/cancel           - cooperative cancel
POST /jobs/{id}/retry            - re-enqueue a failed job; returns new id
POST /jobs/queue/pause           - stop pulling new jobs
POST /jobs/queue/resume          - resume
GET  /events                     - topic-filtered SSE stream (`?topic=job.*`)
GET  /jobs/{id}/stream           - high-frequency SSE progress for a single job
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from mate.api.auth import (
    CurrentUserDep,
    get_owned_job,
)
from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import Job
from mate.api.db.session import SessionDep
from mate.api.events import Scope, get_event_bus
from mate.api.events.policy import TERMINAL_JOB_TOPICS
from mate.api.events.wire import wire_json
from mate.api.jobs import queue
from mate.api.jobs.runtime import get_job_runtime
from mate.api.schemas.jobs import JobDetail, JobQueueState
from mate.api.shutdown import DRAIN_FRAME, StreamDrain

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("", response_model=list[JobDetail])
async def list_jobs(
    session: SessionDep,
    user: CurrentUserDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    type_filter: Annotated[str | None, Query(alias="type")] = None,
    since: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[JobDetail]:
    stmt = select(Job).where(Job.user_id == user.id).order_by(Job.created_at.desc()).limit(limit)
    if status_filter:
        stmt = stmt.where(Job.status == status_filter)
    if type_filter:
        stmt = stmt.where(Job.type == type_filter)
    if since:
        # Stored datetimes are naive UTC; an offset-aware `since` (e.g. the
        # `...Z` created_at we now emit, echoed back) must be normalized before
        # the SQL comparison or SQLite compares mismatched text forms.
        if since.tzinfo is not None:
            since = since.astimezone(UTC).replace(tzinfo=None)
        stmt = stmt.where(Job.created_at >= since)
    rows = (await session.execute(stmt)).scalars().all()
    return [JobDetail.model_validate(r) for r in rows]


@router.get("/queue", response_model=JobQueueState)
async def get_queue_state(user: CurrentUserDep) -> JobQueueState:
    """Whether the caller's queue is paused (persisted; the drawer reads it on load
    and after a stream reconnect, then follows `job.queue.paused|resumed`)."""
    return JobQueueState(paused=await get_job_runtime().queue_paused(user.id))


@router.get("/{job_id}", response_model=JobDetail)
async def get_job(job_id: str, session: SessionDep, user: CurrentUserDep) -> JobDetail:
    row = await get_owned_job(session, job_id, user.id)
    return JobDetail.model_validate(row)


@router.post("/{job_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_job(job_id: str, session: SessionDep, user: CurrentUserDep) -> None:
    await get_owned_job(session, job_id, user.id)
    runtime = get_job_runtime()
    ok = await runtime.cancel(job_id)
    if not ok:
        raise HTTPException(
            status_code=409,
            detail="Job cannot be cancelled - already finished or unknown.",
        )


@router.post("/cancel-all")
async def cancel_all_jobs(session: SessionDep, user: CurrentUserDep) -> dict[str, int]:
    """Cancel every queued and running job owned by the user."""
    ids = (
        (
            await session.execute(
                select(Job.id).where(
                    Job.user_id == user.id,
                    Job.status.in_(("queued", "running")),
                )
            )
        )
        .scalars()
        .all()
    )
    runtime = get_job_runtime()
    cancelled = 0
    for job_id in ids:
        if await runtime.cancel(job_id):
            cancelled += 1
    return {"cancelled": cancelled}


@router.post("/{job_id}/retry")
async def retry_job(job_id: str, session: SessionDep, user: CurrentUserDep) -> dict[str, str]:
    await get_owned_job(session, job_id, user.id)
    runtime = get_job_runtime()
    new_id = await runtime.retry(job_id)
    if new_id is None:
        raise HTTPException(
            status_code=409,
            detail=queue.RETRY_REFUSED,
        )
    return {"job_id": new_id}


@router.post("/queue/pause", status_code=status.HTTP_204_NO_CONTENT)
async def pause_queue(user: CurrentUserDep) -> None:
    """Pause only the caller's jobs - other users' queues keep flowing."""
    await get_job_runtime().pause_queue(user.id)


@router.post("/queue/resume", status_code=status.HTTP_204_NO_CONTENT)
async def resume_queue(user: CurrentUserDep) -> None:
    await get_job_runtime().resume_queue(user.id)


# -- Streaming (SSE) ---------------------------------------------------------
#
# Server-Sent Events, not WebSocket - see ``events_sse.py`` for why the prod
# proxy chain forces this. Auth is the standard ``Authorization: Bearer``
# header via ``CurrentUserDep``.

# Idle keep-alive cadence; matches ``events_sse._HEARTBEAT_S``.
_HEARTBEAT_S = 15.0
# Shutdown-flag poll cadence; matches ``events_sse._SHUTDOWN_POLL_S``.
_SHUTDOWN_POLL_S = 2.0
# After this long without an event for the job, re-read its row: a terminal
# event missed (queue overflow, another instance before cluster delivery) must
# not leave the stream open forever.
_RECHECK_IDLE_S = 10.0
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _sse(envelope: dict[str, Any]) -> str:
    return f"data: {wire_json(envelope)}\n\n"


async def _job_snapshot(job_id: str, user_id: str) -> dict[str, Any] | None:
    """The job's row as a `job.snapshot` payload, read in a fresh session (the
    request session is gone by the time the stream body runs)."""
    async with get_sessionmaker()() as session:
        row = await session.get(Job, job_id)
        if row is None or row.user_id != user_id:
            return None
        return JobDetail.model_validate(row).model_dump(mode="json")


@router.get("/{job_id}/stream")
async def stream_job(job_id: str, session: SessionDep, user: CurrentUserDep) -> StreamingResponse:
    """High-frequency per-job progress (toast inline bar + drawer focused row).

    Subscribes (CLUSTER) to `job.*` filtered by id, *then* sends a `job.snapshot`
    of the row, so a job that changes between the two is never missed (spec
    §7.9.5; 03-bus §3.6.3). A job already terminal at snapshot time ends the
    stream at once; an idle stream re-reads the row and ends with a fresh
    snapshot once the job is terminal.
    """
    bus = get_event_bus()
    drain = StreamDrain(get_settings().sse_drain_spread_s)

    row = await session.get(Job, job_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found")

    async def _gen() -> AsyncIterator[str]:
        async with bus.subscribe(["job.*"], scope=Scope.CLUSTER) as stream:
            snapshot = await _job_snapshot(job_id, user.id)
            if snapshot is None:
                return
            yield _sse({"topic": "job.snapshot", "payload": snapshot})
            if snapshot["status"] in _TERMINAL_STATUSES:
                return
            # One pending pull kept alive across idle ticks - see events_sse._gen.
            nxt = asyncio.ensure_future(anext(stream))
            loop = asyncio.get_running_loop()
            last_ping = last_seen = loop.time()
            try:
                while True:
                    # Poll the shutdown flag so the stream ends during uvicorn's
                    # connection drain instead of being force-cancelled at the
                    # grace deadline (which prints a CancelledError ASGI traceback);
                    # `drain` makes the client reconnect to another pod at once.
                    if drain.due():
                        yield DRAIN_FRAME
                        return
                    done, _ = await asyncio.wait({nxt}, timeout=drain.wait_s(_SHUTDOWN_POLL_S))
                    now = loop.time()
                    # Checked whether or not an event arrived: other jobs' events
                    # (the subscription is `job.*`) must not starve the recheck.
                    if now - last_seen >= _RECHECK_IDLE_S:
                        last_seen = now
                        snapshot = await _job_snapshot(job_id, user.id)
                        if snapshot is None:
                            return
                        if snapshot["status"] in _TERMINAL_STATUSES:
                            yield _sse({"topic": "job.snapshot", "payload": snapshot})
                            return
                    if not done:
                        if now - last_ping >= _HEARTBEAT_S:
                            last_ping = now
                            yield ": ping\n\n"
                        continue
                    try:
                        env = nxt.result()
                    except StopAsyncIteration:
                        return
                    nxt = asyncio.ensure_future(anext(stream))
                    payload = env.payload
                    if payload.get("id") != job_id or payload.get("user_id") != user.id:
                        continue
                    last_seen = last_ping = now
                    yield _sse(env.to_json())
                    if env.topic in TERMINAL_JOB_TOPICS:
                        # Terminal event - end the stream cleanly.
                        return
            finally:
                nxt.cancel()
                with contextlib.suppress(BaseException):
                    await nxt

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_SSE_HEADERS)
