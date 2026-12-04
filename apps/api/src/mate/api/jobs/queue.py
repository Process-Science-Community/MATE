"""The DB claim queue (02-jobs §3.3-3.5, step J3).

Jobs are ``jobs`` rows. Any process may enqueue (``status='queued'``); a claiming
process (``MATE_ROLE`` ``worker`` or ``all``) takes the next claimable row with one
statement and owns it under a lease on the database clock. Postgres claims with
``FOR UPDATE SKIP LOCKED`` so any number of workers never take one row twice;
SQLite has a single writer, so a select followed by a ``status='queued'``-guarded
``UPDATE ... RETURNING`` is enough there.

Every write the owner makes on its row afterwards is *fenced*
(``WHERE worker_id = :me AND attempt = :attempt AND status = 'running'``): a row
somebody else has taken over (reaped, cancelled, re-claimed) is never overwritten.

Statements only; the caller owns the session and its transaction. Timestamps come
from ``db_utcnow`` (01 §4.2): Postgres' clock in production, Python's on SQLite.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mate.api.db.dialect import db_utcnow, db_utcnow_plus, is_postgres
from mate.api.db.ha_ids import Channel
from mate.api.db.models import EventLog, Job, JobQueuePause, JobWorker
from mate.api.db.upsert import upsert_insert

WORKER_LOST_ERROR: Final = "Worker terminated before job completed."
SHUTDOWN_ERROR: Final = "Worker shut down before job completed."
IMPORT_CANCELLED_ERROR: Final = "Import cancelled."
RETRY_REFUSED: Final = (
    "Only failed jobs can be retried (an import only while its log reads failed)."
)

ACTIVE_STATUSES: Final = ("queued", "running")
TERMINAL_STATUSES: Final = ("completed", "failed", "cancelled")

# Import jobs are the parents of the per-module precompute children. Mirrors
# ``mate.api.ingest.dispatch.IMPORT_JOB_TYPE`` (the jobs layer never imports ingest).
IMPORT_JOB_TYPE: Final = "event_log.import"

# A select-then-update claim on SQLite can lose a row to another connection between
# the two statements; it then tries the next candidate, this many times.
_SQLITE_CLAIM_TRIES = 5

CancelMode = Literal["cancel", "kill"]


@dataclass(frozen=True)
class ClaimedJob:
    id: str
    user_id: str
    type: str
    title: str
    subtitle: str | None
    module_id: str | None
    payload: dict[str, Any]
    attempt: int
    deadline_at: datetime | None
    parent_job_id: str | None
    log_id: str | None = None


@dataclass(frozen=True)
class HeartbeatRow:
    id: str
    attempt: int
    cancel_requested_at: datetime | None
    cancel_mode: str | None


@dataclass(frozen=True)
class CancelledQueued:
    user_id: str
    type: str
    module_id: str | None


@dataclass(frozen=True)
class CancelRequested:
    worker_id: str | None
    attempt: int
    module_id: str | None


@dataclass(frozen=True)
class SweptJob:
    """A ``running`` row a sweep settled (enough to announce it on the bus)."""

    id: str
    user_id: str
    type: str
    module_id: str | None
    attempt: int


@dataclass(frozen=True)
class SweepResult:
    requeued: list[SweptJob]
    failed: list[SweptJob]
    cancelled: list[SweptJob]

    def __bool__(self) -> bool:
        return bool(self.requeued or self.failed or self.cancelled)


_CLAIM_RETURNING = (
    Job.id,
    Job.user_id,
    Job.type,
    Job.title,
    Job.subtitle,
    Job.module_id,
    Job.payload_json,
    Job.attempt,
    Job.deadline_at,
    Job.parent_job_id,
    Job.log_id,
)


def _claimed(row: Any) -> ClaimedJob:
    payload = row.payload_json
    return ClaimedJob(
        id=row.id,
        user_id=row.user_id,
        type=row.type,
        title=row.title,
        subtitle=row.subtitle,
        module_id=row.module_id,
        payload=dict(payload) if isinstance(payload, dict) else {},
        attempt=int(row.attempt),
        deadline_at=row.deadline_at,
        parent_job_id=row.parent_job_id,
        log_id=row.log_id,
    )


async def notify(session: AsyncSession, channel: Channel, payload: str = "") -> None:
    """``pg_notify`` inside the caller's transaction (delivered on commit); no-op on SQLite."""
    if is_postgres(session):
        await session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": str(channel), "payload": payload},
        )


async def claim_one(
    session: AsyncSession,
    *,
    worker_id: str,
    types: Collection[str],
    per_user_cap: int,
    ttl_s: float,
    timeout_s: float,
    busy: Collection[tuple[str, str]] = (),
) -> ClaimedJob | None:
    """Claim the next runnable job of one of ``types`` for ``worker_id`` and commit.

    Runnable: ``queued``, due (``run_after``), its owner's queue not paused, the
    owner under ``per_user_cap`` running jobs (0 = no cap; approximate under
    concurrency), and its ``(module_id, log_id)`` not in ``busy`` - the run scopes
    busy on the claiming pod (``jobs.admission``, S3 mode): such a job would only
    wait for the scope inside a worker slot. Rows with no module or no log are
    never busy. Order: priority, then age. The claim bumps ``attempt`` (the fencing
    token), sets the lease and, when ``timeout_s > 0``, the execution deadline.
    """
    if not types:
        return None
    now = db_utcnow(session)
    running = aliased(Job)
    cand = select(Job.id).where(
        Job.status == "queued",
        # A queued row with a cancel request is never run: the sweep settles it as
        # cancelled. (Only a requeue can leave one; defence in depth.)
        Job.cancel_requested_at.is_(None),
        or_(Job.run_after.is_(None), Job.run_after <= now),
        Job.type.in_(sorted(types)),
        ~exists().where(JobQueuePause.user_id == Job.user_id),
    )
    if per_user_cap > 0:
        n_running = (
            select(func.count())
            .select_from(running)
            .where(running.user_id == Job.user_id, running.status == "running")
            .scalar_subquery()
        )
        cand = cand.where(n_running < per_user_cap)
    if busy:
        # Spelled out instead of a row-value NOT IN: NULL in either column must
        # keep the row claimable (a NOT IN would turn it NULL, i.e. excluded), and
        # it reads the same on SQLite and Postgres.
        is_busy = or_(*(and_(Job.module_id == m, Job.log_id == lg) for m, lg in sorted(busy)))
        cand = cand.where(or_(Job.module_id.is_(None), Job.log_id.is_(None), ~is_busy))
    cand = cand.order_by(Job.priority.desc(), Job.created_at, Job.id).limit(1)
    values: dict[str, Any] = {
        "status": "running",
        "worker_id": worker_id,
        "attempt": Job.attempt + 1,
        "started_at": now,
        "finished_at": None,
        "error": None,
        "lease_expires_at": db_utcnow_plus(session, ttl_s),
        "heartbeat_at": now,
        "deadline_at": db_utcnow_plus(session, timeout_s) if timeout_s > 0 else None,
        "cancel_requested_at": None,
        "cancel_mode": None,
        "progress_current": 0,
    }
    if is_postgres(session):
        locked = cand.with_for_update(of=Job, skip_locked=True).cte("cand")
        stmt = (
            update(Job)
            .execution_options(synchronize_session=False)
            .where(Job.id == locked.c.id, Job.status == "queued")
            .values(**values)
            .returning(*_CLAIM_RETURNING)
        )
        row = (await session.execute(stmt)).first()
        await session.commit()
        return _claimed(row) if row is not None else None

    for _ in range(_SQLITE_CLAIM_TRIES):
        job_id = (await session.execute(cand)).scalar_one_or_none()
        if job_id is None:
            await session.commit()
            return None
        stmt = (
            update(Job)
            .execution_options(synchronize_session=False)
            .where(Job.id == job_id, Job.status == "queued")
            .values(**values)
            .returning(*_CLAIM_RETURNING)
        )
        row = (await session.execute(stmt)).first()
        await session.commit()
        if row is not None:
            return _claimed(row)
    return None


def _fence(job_id: str, worker_id: str, attempt: int) -> Any:
    return (
        Job.id == job_id,
        Job.worker_id == worker_id,
        Job.attempt == attempt,
        Job.status == "running",
    )


async def fenced_update(
    session: AsyncSession, *, job_id: str, worker_id: str, attempt: int, **values: Any
) -> bool:
    """Update the owner's row iff this worker still owns this attempt of it.

    False means the row was taken over (or already left ``running``): the caller
    must write nothing else, publish nothing and run no terminal hook. The caller
    commits.
    """
    result = await session.execute(
        update(Job)
        .execution_options(synchronize_session=False)
        .where(*_fence(job_id, worker_id, attempt))
        .values(**values)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def requeue_scope_busy(
    session: AsyncSession, *, job_id: str, worker_id: str, attempt: int, delay_s: float
) -> bool:
    """Give a claimed job back because its run scope is busy on this pod.

    The owner's fenced write, plus ``cancel_requested_at IS NULL``: a row flagged by
    a cancel stays ``running`` here and the caller settles it ``cancelled``. The row
    is ``queued`` again with no owner, due after ``delay_s`` (other pods may claim it
    then; this one skips it while the scope stays busy), and ``deferrals + 1`` keeps
    the claim out of the crash-requeue budget. ``attempt`` is not touched (fencing
    token). False: nothing was written. The caller commits.
    """
    result = await session.execute(
        update(Job)
        .execution_options(synchronize_session=False)
        .where(*_fence(job_id, worker_id, attempt), Job.cancel_requested_at.is_(None))
        .values(
            status="queued",
            worker_id=None,
            started_at=None,
            error=None,
            progress_current=0,
            lease_expires_at=None,
            heartbeat_at=None,
            deadline_at=None,
            run_after=db_utcnow_plus(session, delay_s),
            deferrals=Job.deferrals + 1,
        )
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def fail_import_logs(session: AsyncSession, job_ids: Collection[str], *, error: str) -> int:
    """Settle the logs of import jobs that ended without completing: ``importing`` ->
    ``failed`` with ``error``.

    The import handler only ever writes ``ready``; every other end of an import
    (handler error, cancel, a dead owner's sweep) leaves the log ``importing``
    unless the job's terminal write settles it too. Call this in the same
    transaction as that write, for ``failed``/``cancelled`` rows only. Only a log
    still ``importing`` with no other ``queued``/``running`` import job is touched,
    so a newer re-import of the same log keeps its state. Non-import ids are
    ignored. Returns the number of logs settled. The caller commits.
    """
    if not job_ids:
        return 0
    other = aliased(Job)
    result = await session.execute(
        update(EventLog)
        .execution_options(synchronize_session=False)
        .where(
            EventLog.status == "importing",
            EventLog.id.in_(
                select(Job.log_id).where(
                    Job.id.in_(list(job_ids)),
                    Job.type == IMPORT_JOB_TYPE,
                    Job.log_id.is_not(None),
                )
            ),
            ~exists().where(
                other.log_id == EventLog.id,
                other.type == IMPORT_JOB_TYPE,
                other.status.in_(ACTIVE_STATUSES),
            ),
        )
        .values(status="failed", error=error)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def terminal_values(session: AsyncSession, status: str, error: str | None) -> dict[str, Any]:
    """Column values of an owner's terminal transition (DB clock)."""
    return {
        "status": status,
        "error": error,
        "finished_at": db_utcnow(session),
        "lease_expires_at": None,
    }


async def heartbeat(
    session: AsyncSession, *, worker_id: str, local: Mapping[str, int], ttl_s: float
) -> dict[str, HeartbeatRow]:
    """Extend the leases of this worker's running jobs; ``local`` maps id -> attempt.

    Returns the rows still owned (id -> row), with any cancel request another pod
    left on them. A local job missing from the result has lost ownership. The
    caller commits.
    """
    if not local:
        return {}
    now = db_utcnow(session)
    stmt = (
        update(Job)
        .execution_options(synchronize_session=False)
        .where(Job.worker_id == worker_id, Job.status == "running", Job.id.in_(list(local)))
        .values(lease_expires_at=db_utcnow_plus(session, ttl_s), heartbeat_at=now)
        .returning(Job.id, Job.attempt, Job.cancel_requested_at, Job.cancel_mode)
    )
    out: dict[str, HeartbeatRow] = {}
    for row in (await session.execute(stmt)).all():
        if local.get(row.id) == int(row.attempt):
            out[row.id] = HeartbeatRow(
                id=row.id,
                attempt=int(row.attempt),
                cancel_requested_at=row.cancel_requested_at,
                cancel_mode=row.cancel_mode,
            )
    return out


async def upsert_worker(
    session: AsyncSession,
    *,
    worker_id: str,
    pod: str,
    role: str,
    version: str | None,
    concurrency: int,
    offload_slots: int,
    draining: bool,
    job_types: Sequence[str],
    running: list[dict[str, Any]],
) -> None:
    """Register this worker or refresh its heartbeat row (``job_workers``). Caller commits."""
    now = db_utcnow(session)
    fields: dict[str, Any] = {
        "pod": pod,
        "role": role,
        "version": version,
        "heartbeat_at": now,
        "concurrency": concurrency,
        "offload_slots": offload_slots,
        "draining": draining,
        "job_types": sorted(job_types),
        "running_json": running,
    }
    stmt = (
        upsert_insert(session, JobWorker)
        .values(id=worker_id, started_at=now, **fields)
        .on_conflict_do_update(index_elements=[JobWorker.id], set_=fields)
    )
    await session.execute(stmt)


async def delete_worker(session: AsyncSession, worker_id: str) -> None:
    await session.execute(delete(JobWorker).where(JobWorker.id == worker_id))


def _live_worker_ids(session: AsyncSession, ttl_s: float) -> Any:
    return select(JobWorker.id).where(JobWorker.heartbeat_at >= db_utcnow_plus(session, -ttl_s))


async def retire_pod_predecessors(session: AsyncSession, *, worker_id: str, pod: str) -> list[str]:
    """Delete the worker rows of ``pod`` other than ``worker_id``; return their ids.

    For a process that is the only claimer of its pod (``MATE_ROLE=all``: the VM /
    compose container, 02-jobs §6): any other row of the same pod is an earlier boot
    that died without deregistering (OOM, SIGKILL after the stop timeout). Its
    heartbeat may still be fresh, but its process is gone. Caller commits.
    """
    rows = await session.execute(
        delete(JobWorker)
        .where(JobWorker.pod == pod, JobWorker.id != worker_id)
        .returning(JobWorker.id)
    )
    return list(rows.scalars())


async def other_live_workers(session: AsyncSession, *, worker_id: str, ttl_s: float) -> int:
    """Workers other than ``worker_id`` that heartbeated within ``ttl_s``."""
    n = await session.scalar(
        select(func.count())
        .select_from(JobWorker)
        .where(JobWorker.id != worker_id, JobWorker.id.in_(_live_worker_ids(session, ttl_s)))
    )
    return int(n or 0)


_SWEPT_RETURNING = (Job.id, Job.user_id, Job.type, Job.module_id, Job.attempt)


def _swept(row: Any) -> SweptJob:
    return SweptJob(
        id=row.id,
        user_id=row.user_id,
        type=row.type,
        module_id=row.module_id,
        attempt=int(row.attempt or 0),
    )


async def sweep_dead_owners(
    session: AsyncSession,
    *,
    worker_id: str,
    ttl_s: float,
    legacy_precompute_max_attempts: int,
) -> SweepResult:
    """Settle ``running`` rows whose owner is gone (claiming boot + ``jobs.dead_owner_sweep``).

    An owner is gone when it has no ``job_workers`` row that heartbeated within
    ``ttl_s`` (a stopping worker deletes its row; a live one refreshes it every
    heartbeat), or when the row predates the claim queue (``worker_id`` NULL). Live
    owners' jobs are never touched, whichever process boots. Such a row becomes
    ``cancelled`` when a cancel was requested, ``queued`` again when it is safe to
    re-run (``resumable`` within ``max_attempts``, or a precompute child of an
    import, the rule before ``resumable`` existed), else ``failed`` with
    ``WORKER_LOST_ERROR``. Also forgets worker rows silent for ten minutes. The
    caller commits.
    """
    dead = (
        Job.status == "running",
        or_(Job.worker_id.is_(None), Job.worker_id.not_in(_live_worker_ids(session, ttl_s))),
        or_(Job.worker_id.is_(None), Job.worker_id != worker_id),
    )
    now = db_utcnow(session)
    cleared: dict[str, Any] = {
        "worker_id": None,
        "lease_expires_at": None,
        "heartbeat_at": None,
        "deadline_at": None,
    }
    # A cancel request can commit between these statements (READ COMMITTED: each
    # sees what committed before it ran). So requeue and fail only unflagged rows,
    # and settle flagged ones last: a row flagged at any point before that last
    # statement ends `cancelled`, never `queued` (it would run again next to the
    # run that superseded it) or `failed`.
    not_cancelled = Job.cancel_requested_at.is_(None)
    parent = aliased(Job)
    import_children = Job.parent_job_id.in_(select(parent.id).where(parent.type == IMPORT_JOB_TYPE))
    # Claims given back for a busy run scope (`requeue_scope_busy`) never ran the
    # job: they don't count against the crash budget.
    executions = Job.attempt - Job.deferrals
    requeue = or_(
        Job.resumable.is_(True) & (executions < Job.max_attempts),
        import_children & (executions < legacy_precompute_max_attempts),
    )
    requeued = (
        await session.execute(
            update(Job)
            .execution_options(synchronize_session=False)
            .where(*dead, not_cancelled, requeue)
            .values(
                status="queued",
                started_at=None,
                error=None,
                progress_current=0,
                run_after=None,
                **cleared,
            )
            .returning(*_SWEPT_RETURNING)
        )
    ).all()
    failed = (
        await session.execute(
            update(Job)
            .execution_options(synchronize_session=False)
            .where(*dead, not_cancelled)
            .values(status="failed", error=WORKER_LOST_ERROR, finished_at=now, **cleared)
            .returning(*_SWEPT_RETURNING)
        )
    ).all()
    # Flagged rows: a dead owner's, and a `queued` one flagged anyway (claim_one
    # never claims those; see there).
    cancelled = (
        await session.execute(
            update(Job)
            .execution_options(synchronize_session=False)
            .where(
                or_(and_(*dead), Job.status == "queued"),
                Job.cancel_requested_at.is_not(None),
            )
            .values(status="cancelled", finished_at=now, **cleared)
            .returning(*_SWEPT_RETURNING)
        )
    ).all()
    await fail_import_logs(session, [r.id for r in failed], error=WORKER_LOST_ERROR)
    await fail_import_logs(session, [r.id for r in cancelled], error=IMPORT_CANCELLED_ERROR)
    await session.execute(
        delete(JobWorker).where(JobWorker.heartbeat_at < db_utcnow_plus(session, -600))
    )
    return SweepResult(
        requeued=[_swept(r) for r in requeued],
        failed=[_swept(r) for r in failed],
        cancelled=[_swept(r) for r in cancelled],
    )


@dataclass(frozen=True)
class JobOwnerState:
    status: str
    worker_id: str | None
    owner_alive: bool


async def job_owner_state(
    session: AsyncSession, job_id: str, *, dead_after_s: float
) -> JobOwnerState | None:
    """A job's status and whether its owner still heartbeats (within
    ``dead_after_s`` on the DB clock; no owner or no worker row: not alive)."""
    alive = JobWorker.heartbeat_at >= db_utcnow_plus(session, -dead_after_s)
    row = (
        await session.execute(
            select(Job.status, Job.worker_id, alive.label("alive"))
            .outerjoin(JobWorker, JobWorker.id == Job.worker_id)
            .where(Job.id == job_id)
        )
    ).first()
    if row is None:
        return None
    return JobOwnerState(status=row.status, worker_id=row.worker_id, owner_alive=bool(row.alive))


async def cancel_queued(session: AsyncSession, job_id: str) -> CancelledQueued | None:
    """``queued`` -> ``cancelled`` in one statement (no race with a claim); an import's
    log is settled ``failed`` with it (``fail_import_logs``). Caller commits."""
    row = (
        await session.execute(
            update(Job)
            .execution_options(synchronize_session=False)
            .where(Job.id == job_id, Job.status == "queued")
            .values(status="cancelled", finished_at=db_utcnow(session))
            .returning(Job.user_id, Job.type, Job.module_id)
        )
    ).first()
    if row is None:
        return None
    await fail_import_logs(session, [job_id], error=IMPORT_CANCELLED_ERROR)
    return CancelledQueued(user_id=row.user_id, type=row.type, module_id=row.module_id)


async def request_cancel(
    session: AsyncSession, job_id: str, mode: CancelMode
) -> CancelRequested | None:
    """Flag a ``running`` job for cancel (``kill`` wins over ``cancel``). Caller commits.

    The owner applies it: at once when it is this process, otherwise from its next
    heartbeat.
    """
    mode_expr: Any = "kill" if mode == "kill" else func.coalesce(Job.cancel_mode, "cancel")
    row = (
        await session.execute(
            update(Job)
            .execution_options(synchronize_session=False)
            .where(Job.id == job_id, Job.status == "running")
            .values(
                cancel_requested_at=func.coalesce(Job.cancel_requested_at, db_utcnow(session)),
                cancel_mode=mode_expr,
            )
            .returning(Job.worker_id, Job.attempt, Job.module_id)
        )
    ).first()
    if row is None:
        return None
    return CancelRequested(
        worker_id=row.worker_id, attempt=int(row.attempt), module_id=row.module_id
    )


async def queue_depth(session: AsyncSession) -> int:
    n = await session.scalar(select(func.count()).select_from(Job).where(Job.status == "queued"))
    return int(n or 0)


async def pause_user(session: AsyncSession, user_id: str, *, by: str | None) -> bool:
    """Pause ``user_id``'s queue; True when it was not paused. Caller commits."""
    stmt = (
        upsert_insert(session, JobQueuePause)
        .values(user_id=user_id, paused_at=db_utcnow(session), paused_by=by)
        .on_conflict_do_nothing(index_elements=[JobQueuePause.user_id])
        .returning(JobQueuePause.user_id)
    )
    return (await session.execute(stmt)).first() is not None


async def resume_user(session: AsyncSession, user_id: str) -> bool:
    """Resume ``user_id``'s queue; True when it was paused. Caller commits."""
    result = await session.execute(delete(JobQueuePause).where(JobQueuePause.user_id == user_id))
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def paused_users(session: AsyncSession) -> set[str]:
    return set((await session.execute(select(JobQueuePause.user_id))).scalars())
