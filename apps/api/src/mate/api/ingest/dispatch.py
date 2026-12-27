"""Format detection + the import job handler.

The handler is registered against the `JobRuntime` at app startup. Its payload
shape (set by the route in `routes/event_logs.py`) is::

    {
        "log_id":        str,            # destination directory + DB row id
        "source_format": str,
        "original_path": str,            # the staged upload at data/event_logs/<id>/original.<ext>
        "csv_mapping":   dict | None,    # serialised CsvColumnMapping
    }

On success `events.parquet` / `cases.parquet` / `meta.json` are written and the
row in `process_logs` is moved to status='ready' with its `data_revision` bumped
(so module results computed against the previous data read as stale). Module
precompute is lazy and never gates the log: `mate.api.modules.processing` starts
only the modules that are eager or already used on the log, in the background.
On failure the status is flipped to 'failed' with `error` set.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd
import structlog
from sqlalchemy import CursorResult, case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import get_settings
from mate.api.db.models import EventLog, Job
from mate.api.ingest.build import BuiltLog, ProgressFn, Source, build_log
from mate.api.ingest.compression import detect_compression
from mate.api.ingest.storage import log_paths
from mate.api.jobs.runtime import (
    INTERRUPTED,
    JobCancelled,
    JobHandle,
    JobRuntime,
    OffloadKilledError,
)
from mate.api.schemas.common import utc_isoformat
from mate.api.storage import sync as storage_sync
from mate.api.storage.admission import ensure_within_limits

log = structlog.get_logger(__name__)

IMPORT_JOB_TYPE = "event_log.import"

# Directory inside the log's own, in which an import writes its files before they count.
_STAGING_PREFIX = ".import-"
_staging_in_use: set[Path] = set()


# Parsers tick every 1000 rows, which is far too chatty for the bus on a large
# log. Rate-limit to one event per interval; the DB write throttles itself via
# `settings.progress_persist_every`.
_PARSE_PROGRESS_INTERVAL_SECONDS = 0.5


_STAGE_MESSAGES = {
    "parsing": "Reading events",
    "normalizing": "Normalising events",
    "writing": "Writing the log",
}


def _progress_bridge(handle: JobHandle) -> ProgressFn:
    """Publish the progress of ``build_log`` from its thread onto the event loop.

    A plain callable that schedules the coroutine back on the loop, throttled within a
    stage, and *never raises* into the caller: `handle.progress` polls the cancel token,
    and a cancel is handled where the build is awaited.
    """
    loop = asyncio.get_running_loop()
    state: dict[str, Any] = {"last": 0.0, "stage": "parsing"}

    def tick(count: int, stage: str = "parsing") -> None:
        now = time.monotonic()
        entered = stage != state["stage"]
        if not entered and now - state["last"] < _PARSE_PROGRESS_INTERVAL_SECONDS:
            return
        state.update(last=now, stage=stage)
        future = asyncio.run_coroutine_threadsafe(
            handle.progress(
                count,
                total=None if stage == "parsing" else count,
                stage=stage,
                message=_STAGE_MESSAGES[stage],
                force=entered,
            ),
            loop,
        )
        # Retrieve the result so a cancelled/failed publish never surfaces as an
        # "exception was never retrieved" warning at GC time.
        future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    return tick


# A source up to this size is read in a thread: a process of its own takes longer to start.
_THREAD_MAX_BYTES = 2 * 1024 * 1024
# One import above this size runs at a time (`jobs/queue.py`).
_BIG_BYTES = 50 * 1024 * 1024
# What a compressed event log holds per byte, roughly: XES shrinks 10 to 30 times.
_COMPRESSION_FACTOR = 15


def _source_bytes(path: Path) -> int:
    """About how many bytes there are to parse."""
    try:
        size = path.stat().st_size
        return size * _COMPRESSION_FACTOR if detect_compression(path) else size
    except OSError:
        return 0  # the import itself reports what is wrong with the file


def _is_big(payload: dict[str, Any]) -> bool:
    return _source_bytes(Path(str(payload.get("original_path", "")))) > _BIG_BYTES


async def describe_upload(
    runtime: JobRuntime, user_id: str, path: Path, fn: Callable[..., Any], *args: Any
) -> Any:
    """``fn(path, *args)`` for the import wizard. JSON and plain XML are read whole even for a
    sample, so like the import itself this must not take the API's memory."""
    if _source_bytes(path) <= _THREAD_MAX_BYTES:
        return await asyncio.to_thread(fn, path, *args)
    try:
        return await runtime.run_probe_child(user_id, fn, path, *args)
    except OffloadKilledError as exc:
        raise ValueError(
            "Reading it was stopped, most likely because it needs more memory than the server "
            "has. Upload a part of it, or CSV instead of JSON or XML."
        ) from exc


async def _build(handle: JobHandle, source: Source, staging: Path) -> BuiltLog:
    on_progress = _progress_bridge(handle)
    if _source_bytes(source.path) <= _THREAD_MAX_BYTES:
        return await asyncio.to_thread(build_log, source, staging, on_progress)
    try:
        return await handle.run_in_child(build_log, source, staging, on_progress=on_progress)
    except OffloadKilledError as exc:
        handle.raise_if_cancelled()
        raise ValueError(
            "The import was stopped before it finished. Most likely the file needs more memory "
            "than the server has: import a part of it, or as CSV instead of JSON or OCEL."
        ) from exc


async def _stop_if_deleted(handle: JobHandle, log_id: str) -> None:
    """Deleting a log cancels its jobs, but one may have been queued or have finished
    reading at that moment."""
    async with handle.sessionmaker() as session:
        found = await session.scalar(
            select(EventLog.id).where(
                EventLog.id == log_id,
                EventLog.user_id == handle.user_id,
                EventLog.deleted_at.is_(None),
            )
        )
    if found is None:
        raise JobCancelled()


def _topic(object_centric: bool) -> str:
    """Distinct topics, so case-centric subscribers never wake for an OCEL import."""
    return "ocel.imported" if object_centric else "log.imported"


async def _take_over(
    handle: JobHandle, source: Source, built: BuiltLog, staging: Path
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Make the finished files and the row the log's, together: edits of the log and its
    deletion come before or after, not in between."""
    from mate.api.modules.event_editing import log_write_lock

    log_id: str = handle.payload["log_id"]
    object_centric = source.source_format == "ocel"
    paths = log_paths(log_id, handle.user_id)
    log_model = "object_centric" if object_centric else "case_centric"
    counts: dict[str, Any] = {"events_count": built.events_count}
    if built.stats is not None:
        counts.update(
            objects_count=built.stats["objects_count"],
            object_types_count=built.stats["object_types_count"],
            relations_count=built.stats["relations_count"],
        )
    else:
        counts.update(cases_count=built.cases_count, variants_count=built.variants_count)
    meta = {
        "log_id": log_id,
        "source_format": source.source_format,
        **({"ocel_flavor": source.ocel_flavor} if object_centric else {}),
        "source_filename": source.path.name,
        "imported_at": datetime.now(UTC).isoformat(),
        "log_model": log_model,
        **counts,
        "date_min": _to_iso(built.date_min),
        "date_max": _to_iso(built.date_max),
        "detected_schema": built.detected_schema,
        **({} if object_centric else {"mapping": built.mapping}),
    }
    # The log is `ready` the moment it is parsed - module precompute is lazy and
    # never gates it. `data_revision` moves on so results computed against the
    # previous data (a reimport / remap) read as stale.
    async with await log_write_lock(log_id), handle.sessionmaker() as session:
        await _stop_if_deleted(handle, log_id)
        for name in built.files:
            os.replace(staging / name, paths.root / name)
        await asyncio.to_thread(paths.write_meta, meta)
        _nodes, plan = await _precompute_plan(
            _topic(object_centric),
            handle.user_id,
            session,
            log_id=log_id,
            log_model=log_model,
            detected_schema=built.detected_schema,
            events_count=built.events_count,
            cases_count=built.cases_count,
        )
        updated = await session.execute(
            update(EventLog)
            .where(EventLog.id == log_id, EventLog.deleted_at.is_(None))
            .values(
                {"cases_count": None, "variants_count": None, **counts},
            )
            .values(
                status="ready",
                data_revision=EventLog.data_revision + 1,
                log_model=log_model,
                date_min=built.date_min.to_pydatetime() if built.date_min is not None else None,
                date_max=built.date_max.to_pydatetime() if built.date_max is not None else None,
                detected_schema=built.detected_schema,
                column_roles=built.column_roles,
                mapping_needs_review=built.needs_review,
                imported_at=datetime.now(UTC).replace(tzinfo=None),
                error=None,
            )
        )
        if not cast("CursorResult[Any]", updated).rowcount:  # deleted while this ran
            await asyncio.to_thread(paths.remove)
            raise JobCancelled()
        if plan:
            await _stash_precompute_plan(session, handle.id, plan)
        await session.commit()
    return log_model, counts, plan


async def _import_handler(handle: JobHandle) -> None:
    payload = handle.payload
    log_id: str = payload["log_id"]
    source = Source(
        path=Path(payload["original_path"]),
        source_format=payload["source_format"],
        csv_mapping=payload.get("csv_mapping"),
        xml_mapping=payload.get("xml_mapping"),
        json_mapping=payload.get("json_mapping"),
        column_roles=payload.get("column_roles"),
        ocel_flavor=payload.get("ocel_flavor") or "json",
    )
    object_centric = source.source_format == "ocel"

    await _stop_if_deleted(handle, log_id)
    # The upload was checked too, but other imports may have filled the space since.
    await ensure_within_limits(handle.user_id)

    paths = log_paths(log_id, handle.user_id)
    await asyncio.to_thread(paths.ensure)

    log.info(
        "ingest.start",
        log_id=log_id,
        source_format=source.source_format,
        path=str(source.path),
    )
    await handle.progress(0, total=None, stage="parsing", message="Reading source file", force=True)

    # Left by an import the server did not survive.
    for stale in set(paths.root.glob(f"{_STAGING_PREFIX}*")) - _staging_in_use:
        await asyncio.to_thread(shutil.rmtree, stale, ignore_errors=True)
    staging = paths.root / f"{_STAGING_PREFIX}{handle.id}"
    _staging_in_use.add(staging)
    try:
        await asyncio.to_thread(staging.mkdir)
        built = await _build(handle, source, staging)
        # Nothing is replaced for a job cancelled while it was reading.
        handle.raise_if_cancelled()
        finishing = asyncio.ensure_future(_take_over(handle, source, built, staging))
        try:
            log_model, counts, plan = await asyncio.shield(finishing)
        except asyncio.CancelledError:
            # New files with the old row would pass for unchanged data: finish, it is quick.
            await finishing
            raise
    finally:
        _staging_in_use.discard(staging)
        shutil.rmtree(staging, ignore_errors=True)

    if built.rows_dropped_invalid_timestamp > 0:
        log.warning(
            "ingest.rows_dropped_invalid_timestamp",
            log_id=log_id,
            dropped=built.rows_dropped_invalid_timestamp,
            total=built.source_events,
        )

    # Persist the freshly-written log dir to the S3 primary store (no-op in
    # local mode). Best-effort: a failure is logged, the local copy still serves.
    await storage_sync.persist_log(handle.user_id, log_id)

    await handle.progress(
        built.source_events,
        total=built.source_events,
        stage="done",
        message="Import complete",
        force=True,
    )
    log.info("ingest.complete", log_id=log_id, log_model=log_model, **counts)

    # Hand the precompute DAG plan to the jobs UI before the children spawn, so a
    # live import's group card can render waiting/skipped steps immediately (the
    # frontend store otherwise only sees the plan on a full `GET /jobs` rehydrate).
    # Empty when no module will run for this import - the usual lazy case.
    if plan:
        await handle.bus.publish(
            "job.plan",
            {"id": handle.id, "user_id": handle.user_id, "precompute_plan": plan},
        )

    event = {
        "log_id": log_id,
        "user_id": handle.user_id,
        "import_job_id": handle.id,
        **{k: v for k, v in counts.items() if k != "variants_count"},
        "detected_schema": built.detected_schema,
    }
    if not object_centric:
        event["fixed_columns"] = built.fixed_columns
    await handle.bus.publish(_topic(object_centric), event)
    # The log is already openable; the frontend flips it on this.
    await handle.bus.publish("log.ready", {"user_id": handle.user_id, "log_id": log_id})


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        # Normalized to naive UTC at parse - keep the offset in the JSON form.
        return utc_isoformat(value)
    if isinstance(value, datetime):
        return utc_isoformat(value)
    return str(value)


async def _precompute_plan(
    topic: str,
    user_id: str,
    session: AsyncSession,
    *,
    log_id: str,
    log_model: str,
    detected_schema: dict[str, Any] | None,
    events_count: int | None,
    cases_count: int | None,
) -> tuple[set[str], list[dict[str, Any]]]:
    """Modules this import will start in the background, plus the DAG plan for the UI.

    Delegates to the process-global :class:`ModuleProcessingCoordinator`: lazy
    processing means only eager modules and those already used on the log (a
    reimport) run, so this is usually empty. When the coordinator isn't wired (e.g.
    a bare-runtime test that never started the module loader) we return
    ``(set(), [])`` and no module runs.
    """
    from mate.api.modules.processing import get_coordinator

    coordinator = get_coordinator()
    if coordinator is None:
        return set(), []
    return await coordinator.precompute_plan(
        topic,
        user_id,
        session,
        log_id=log_id,
        log_model=log_model,
        detected_schema=detected_schema,
        events_count=events_count,
        cases_count=cases_count,
    )


async def _stash_precompute_plan(
    session: AsyncSession, import_job_id: str, plan: list[dict[str, Any]]
) -> None:
    """Persist the precompute DAG plan onto the import job's payload so the jobs
    UI can render waiting/skipped steps for not-yet-submitted chained modules."""
    job_row = await session.get(Job, import_job_id)
    if job_row is not None:
        payload = dict(job_row.payload_json or {})
        payload["precompute_plan"] = plan
        job_row.payload_json = payload


async def _settle_unfinished(session: AsyncSession, payload: dict[str, Any], reason: str) -> None:
    """An import that did not finish left the log as it was: one that was imported before
    is ``ready`` with its old data, any other is ``failed`` and says why."""
    await session.execute(
        update(EventLog)
        .where(EventLog.id == payload.get("log_id"), EventLog.status == "importing")
        .values(
            status=case((EventLog.imported_at.is_not(None), "ready"), else_="failed"),
            error=case((EventLog.imported_at.is_not(None), None), else_=reason),
        )
    )


def sweep_import_staging() -> int:
    """At start, before any import runs: remove what killed imports had written so far.
    It counts toward its owner's storage limit."""
    left = list(get_settings().users_dir.glob(f"*/event_logs/*/{_STAGING_PREFIX}*"))
    for folder in left:
        shutil.rmtree(folder, ignore_errors=True)
    if left:
        log.info("ingest.staging_removed", folders=len(left))
    return len(left)


async def settle_interrupted_imports(session: AsyncSession) -> None:
    """At start: settle the logs whose import went down with the previous process."""
    waiting = set(
        (await session.scalars(select(EventLog.id).where(EventLog.status == "importing"))).all()
    )
    if not waiting:
        return
    active = await session.scalars(
        select(Job.payload_json).where(
            Job.type == IMPORT_JOB_TYPE, Job.status.in_(("queued", "running"))
        )
    )
    waiting -= {payload.get("log_id") for payload in active}
    # Older versions left a log "importing" also when its import failed for a reason.
    reasons: dict[str, str] = {}
    if waiting:
        failed = await session.execute(
            select(Job.payload_json, Job.error)
            .where(Job.type == IMPORT_JOB_TYPE, Job.status == "failed")
            .order_by(Job.created_at)
        )
        reasons = {
            payload.get("log_id"): error
            for payload, error in failed
            if error and error not in (INTERRUPTED, "Worker terminated before job completed.")
        }
    for log_id in waiting:
        await _settle_unfinished(
            session,
            {"log_id": log_id},
            reasons.get(log_id, "The import was interrupted. Import the file again."),
        )
    await session.commit()
    if waiting:
        log.info("ingest.interrupted_settled", logs=len(waiting))


def register_import_handler(runtime: JobRuntime) -> None:
    runtime.register(
        IMPORT_JOB_TYPE,
        _import_handler,
        lane="import",
        is_big=_is_big,
        on_unfinished=_settle_unfinished,
    )


__all__ = [
    "IMPORT_JOB_TYPE",
    "register_import_handler",
    "settle_interrupted_imports",
    "sweep_import_staging",
]
