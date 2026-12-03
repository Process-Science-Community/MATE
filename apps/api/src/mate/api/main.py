"""FastAPI entry point.

Starts the database engine (pool created lazily on first connect), the
DuckDB connection pool, and the asyncio job runtime with the import handler
registered.
"""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import signal
import sys
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

# Process trees discovered from real-world logs can nest deep enough to
# exceed CPython's default 1000-frame recursion limit when FastAPI's
# jsonable_encoder walks the response dict. Raising it once at import time
# is cheap and avoids a class of RecursionError → 500 failures on the
# /process-tree routes.
sys.setrecursionlimit(10_000)

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import select
from sqlalchemy.engine import make_url

from mate.api import __version__
from mate.api.config import Settings, get_settings
from mate.api.coord.ticks import Tick, TickScheduler, set_tick_scheduler
from mate.api.db.engine import dispose_engine, get_sessionmaker
from mate.api.db.listen import get_pg_listener, reset_pg_listener
from mate.api.db.models import Job, ModuleInstall, WatchedFolder
from mate.api.db.resilience import install_db_error_handlers
from mate.api.db.schema_gate import SchemaGateTimeoutError, wait_for_schema
from mate.api.duckdb.pool import get_duckdb_pool
from mate.api.events import EventBus, create_event_bus, resolve_bus_backend, set_event_bus
from mate.api.ingest.dispatch import register_import_handler
from mate.api.ingest.staging import sweep_staging
from mate.api.ingest.watch import scan_watch
from mate.api.jobs.maintenance import prune_old_jobs
from mate.api.jobs.runtime import JobRuntime, load_persisted_concurrency, set_job_runtime
from mate.api.jobs.supervisor import get_child_supervisor
from mate.api.middleware import UsageTrackingMiddleware
from mate.api.modules import CapabilityRegistry, ModuleLoader, set_module_loader
from mate.api.modules.hot_reload import HotReload, sweep_stale_workdirs
from mate.api.modules.install_jobs import register_module_install_handlers
from mate.api.modules.loader import PREBUILT_INDEX_NAME, ModulesRequiredError, check_required
from mate.api.modules.processing import ModuleProcessingCoordinator, set_coordinator
from mate.api.routes import v1
from mate.api.routes.analytics import prune_expired, record_server_event
from mate.api.routes.health import (
    clear_checks,
    register_liveness,
    register_readiness,
    set_schema_ok,
)
from mate.api.routes.health import router as health_router
from mate.api.services.analytics_objects import ObjectRef
from mate.api.services.sample_content import seed_from_settings as seed_sample_content
from mate.api.services.usage_recorder import flush_all as flush_usage_events
from mate.api.services.usage_recorder import server_event_writer_loop
from mate.api.shutdown import (
    install_signal_observer,
    mark_not_ready,
    mark_ready,
    mark_shutting_down,
    reset_for_startup,
)
from mate.api.storage import get_storage_settings
from mate.api.storage.db_backup import (
    BACKUP_INTERVAL,
    backup_sync,
    backup_tick,
    in_app_backup_enabled,
    shutdown_backup_enabled,
)
from mate.api.storage.eviction import eviction_loop
from mate.api.storage.generations import install_storage_error_handlers
from mate.api.storage.module_archive import restore_missing_modules_sync
from mate.api.system.metrics import ResourceSampler, set_resource_sampler
from mate.api.system.pods import PodHeartbeatWriter, prune_stale_heartbeats

# On-demand thread-stack dump for diagnosing an event-loop wedge without killing the
# process first: `docker exec mate-api kill -USR1 1` writes every thread's real stack
# to stderr (captured by `docker compose logs`). Main-thread-only; suppressed elsewhere
# (e.g. a non-main-thread test import).
with suppress(ValueError):
    faulthandler.register(signal.SIGUSR1)

# Periodic singletons (04-state-storage §3.2.4): one run per interval cluster-wide,
# claimed through `scheduler_ticks` by whichever process polls first. A process
# only runs the ticks whose roles include its own (MATE_ROLE).
_API = frozenset({"api", "all"})
_WORKER = frozenset({"worker", "all"})
_RETENTION_INTERVAL = timedelta(days=1)
_POD_HEARTBEAT_RETENTION_INTERVAL = timedelta(minutes=10)
_SAMPLE_SEED_INTERVAL = timedelta(minutes=10)
# A seeding run waits for every sample import (up to IMPORT_TIMEOUT_SECONDS per
# account); the tick only bounds a run that hangs outright.
_SAMPLE_SEED_TIMEOUT_S = 24 * 3600.0
# Uploads staged by the import wizard live on this process's disk, so their
# sweep stays a per-process loop (the remote sweep is the `staging.sweep_remote`
# tick of the S3 staging step).
_STAGING_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _prune_analytics() -> None:
    """Tick ``retention.analytics``: no-op while no retention window is set."""
    async with get_sessionmaker()() as session:
        pruned = await prune_expired(session)
    if pruned:
        structlog.get_logger("retention").info("retention.analytics_pruned", events=pruned)


async def _prune_jobs() -> None:
    """Tick ``retention.jobs``: terminal jobs older than JOB_RETENTION_DAYS (0 = keep)."""
    days = get_settings().job_retention_days
    if days <= 0:
        return
    async with get_sessionmaker()() as session:
        removed = await prune_old_jobs(session, days)
    if removed:
        structlog.get_logger("retention").info("retention.jobs_pruned", jobs=removed)


async def _prune_pod_heartbeats() -> None:
    await prune_stale_heartbeats()


async def _staging_sweep_loop() -> None:
    """Daily: drop wizard uploads on this process's disk that were never confirmed
    (the user closed the tab on the mapping step). Errors never end the loop."""
    log = structlog.get_logger("retention")
    while True:
        try:
            await asyncio.sleep(_STAGING_SWEEP_INTERVAL_SECONDS)
            swept = await asyncio.to_thread(sweep_staging)
            if swept:
                log.info("retention.staging_swept", directories=swept)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("retention.staging_sweep_failed", error=str(exc))


def _register_ticks(
    scheduler: TickScheduler,
    settings: Settings,
    *,
    runtime: JobRuntime,
    loader: ModuleLoader,
    coordinator: ModuleProcessingCoordinator,
) -> None:
    """The ticks this track owns (04 §3.2.4 table); the scheduler filters by role."""
    scheduler.register(Tick("retention.analytics", _RETENTION_INTERVAL, _prune_analytics, _API))
    scheduler.register(Tick("retention.jobs", _RETENTION_INTERVAL, _prune_jobs, _WORKER))

    async def _sweep_dead_owners() -> None:
        # A worker that died without deregistering (OOM, SIGKILL) leaves its jobs
        # `running`; once its heartbeat is a lease TTL old they are requeued /
        # failed here and their module runs settle from the job.* events. One pod
        # per interval; the lease reaper (02-jobs J4) supersedes it.
        await runtime.sweep_dead_owners()

    scheduler.register(
        Tick(
            "jobs.dead_owner_sweep",
            timedelta(seconds=settings.job_reaper_seconds),
            _sweep_dead_owners,
            _WORKER,
            timeout=60.0,
        )
    )
    scheduler.register(
        Tick(
            "retention.pod_heartbeats",
            _POD_HEARTBEAT_RETENTION_INTERVAL,
            _prune_pod_heartbeats,
            _API,
        )
    )
    if in_app_backup_enabled():
        # Metadata DB snapshot to S3 (no-op in local mode), so losing the VM
        # doesn't orphan the bucket's objects. k8s: DB_BACKUP_IN_APP=false.
        # First run one interval after the row is created, as the old loop did: on
        # a fresh or recreated DB an immediate run would overwrite the only good
        # snapshot in S3 with an empty schema before the operator can restore it.
        scheduler.register(
            Tick(
                "db_backup.in_app",
                BACKUP_INTERVAL,
                backup_tick,
                _API,
                first_run_after=BACKUP_INTERVAL,
            )
        )
    if settings.sample_content_manifest.strip():
        # Sample content for the accounts in SAMPLE_CONTENT_MANIFEST (the
        # conference-reviewer accounts): imports + starter dashboard through the
        # normal job path, once per account.
        async def _seed() -> None:
            await seed_sample_content(get_sessionmaker(), runtime, loader, coordinator)

        scheduler.register(
            Tick(
                "sample_content.seed",
                _SAMPLE_SEED_INTERVAL,
                _seed,
                _API,
                timeout=_SAMPLE_SEED_TIMEOUT_S,
            )
        )


class StartupRefusedError(RuntimeError):
    """A configuration this process must not run with (04 §3.8.1)."""


def _startup_refusals(settings: Settings) -> list[str]:
    """Why this process must not start; empty when it may."""
    if settings.role == "all":
        return []
    reasons: list[str] = []
    if settings.module_upload_enabled:
        reasons.append(
            "MODULE_UPLOAD_ENABLED=true needs MATE_ROLE=all: uploaded modules are per-process files"
        )
    if settings.storage_mode == "local":
        reasons.append("STORAGE_MODE=local needs MATE_ROLE=all: local storage is not shared")
    if make_url(settings.database_url).get_backend_name() != "postgresql":
        reasons.append(f"MATE_ROLE={settings.role} needs a PostgreSQL DATABASE_URL")
    if resolve_bus_backend(settings) != "postgres":
        reasons.append(
            f"MATE_ROLE={settings.role} needs BUS_BACKEND=postgres: the in-process bus does"
            " not reach the other pods (a worker's job events would never reach an api pod)"
        )
    return reasons


def _mcp_served(settings: Settings) -> bool:
    """MCP runs where there is ingress: never on a worker (04 §3.8.1)."""
    return settings.mcp_enabled and settings.role != "worker"


async def _job_event_recorder_loop(bus: EventBus) -> None:
    """Mirror job outcomes into the unified analytics stream as ``job`` events.

    Subscribes to the platform's terminal ``job.*`` topics and records one
    server-side analytics event per finished job, carrying the job type,
    status, module, and real runtime duration (from the ``jobs`` row). This is
    why the job runtime itself needs no tracking code. Gated per-user by
    ``record_server_event``; failures are swallowed so the bus keeps draining.
    """
    log = structlog.get_logger("usage.jobs")
    sm = get_sessionmaker()
    async with bus.subscribe(("job.completed", "job.failed", "job.cancelled")) as stream:
        async for envelope in stream:
            try:
                payload = envelope.payload
                job_id = payload.get("id")
                user_id = payload.get("user_id")
                if not job_id or not user_id:
                    continue
                async with sm() as session:
                    job = await session.get(Job, job_id)
                    if job is None:
                        continue
                    duration_ms: int | None = None
                    if job.started_at and job.finished_at:
                        duration_ms = int((job.finished_at - job.started_at).total_seconds() * 1000)
                    job_objects = [ObjectRef(f"job:{job.id}", "job", "resource")]
                    if job.module_id:
                        job_objects.append(
                            ObjectRef(f"module:{job.module_id}", "module", "resource")
                        )
                    await record_server_event(
                        session,
                        user_id=user_id,
                        event_type="job",
                        event_name=job.type,
                        duration_ms=duration_ms,
                        properties={
                            "job_id": job.id,
                            "status": job.status,
                            "module_id": job.module_id,
                            "error": (job.error or None) and job.error[:240],
                        },
                        objects=job_objects,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("usage.jobs.record_failed", error=str(exc))


async def _module_processing_loop(bus: EventBus, coordinator: ModuleProcessingCoordinator) -> None:
    """Settle a module's per-log run when its precompute job finishes.

    Subscribes to the terminal ``job.*`` topics and hands each one to the
    coordinator, which updates the matching ``log_module_runs`` row, announces it
    and wakes anything waiting on that module. Failures are swallowed so the bus
    keeps draining (a missed tick is recovered by the boot reconcile on the next
    restart). Local scope: the process that made a terminal transition settles it.
    """
    proc_log = structlog.get_logger("modules.processing")
    async with bus.subscribe(("job.completed", "job.failed", "job.cancelled")) as stream:
        async for envelope in stream:
            try:
                await coordinator.on_terminal_job(envelope.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                proc_log.warning("modules.processing.terminal_job_failed", error=str(exc))


# How often the watched-folder poller wakes; per-watch cadence is enforced on
# top of this base tick. `continuous` mode effectively scans every tick.
_WATCH_POLL_TICK_SECONDS = 30
_WATCH_CONTINUOUS_INTERVAL_SECONDS = 60


def _watch_due(watch: WatchedFolder, now: datetime) -> bool:
    if watch.last_scanned_at is None:
        return True
    if watch.mode == "continuous":
        interval = _WATCH_CONTINUOUS_INTERVAL_SECONDS
    elif watch.mode == "interval":
        interval = watch.interval_seconds or 0
        if interval <= 0:
            return False
    else:  # manual - never auto-scanned
        return False
    return watch.last_scanned_at + timedelta(seconds=interval) <= now


async def _watched_folder_poll_loop(runtime: JobRuntime) -> None:
    """Periodically scan active watched folders and import new/changed files.

    Each tick selects non-deleted, active watches in interval/continuous mode
    whose cadence is due and runs the shared `scan_watch` per watch. Failures are
    swallowed (and recorded on the watch row by `scan_watch`) so the loop never
    dies on a transient source error.
    """
    poll_log = structlog.get_logger("ingest.watch")
    sm = get_sessionmaker()
    while True:
        try:
            await asyncio.sleep(_WATCH_POLL_TICK_SECONDS)
            now = datetime.now(UTC).replace(tzinfo=None)
            async with sm() as session:
                candidates = (
                    (
                        await session.execute(
                            select(WatchedFolder).where(
                                WatchedFolder.deleted_at.is_(None),
                                WatchedFolder.status == "active",
                                WatchedFolder.mode.in_(("interval", "continuous")),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                due = [w for w in candidates if _watch_due(w, now)]
            for watch in due:
                try:
                    async with sm() as session:
                        fresh = await session.get(WatchedFolder, watch.id)
                        if fresh is None or fresh.deleted_at is not None:
                            continue
                        await scan_watch(fresh, session=session, runtime=runtime)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    poll_log.warning("watch.poll_scan_failed", watch_id=watch.id, error=str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            poll_log.warning("watch.poll_failed", error=str(exc))


def _configure_logging(level: str) -> None:
    # Local import: this module's top-level imports already trip E402 (they sit
    # after ``sys.setrecursionlimit`` above), and the renderer is only needed here.
    from mate.api.system.log_buffer import ring_buffer_renderer

    logging.basicConfig(level=level.upper())
    # basicConfig is a no-op once an import configured the root logger (the MCP SDK
    # does, at INFO), which left LOG_LEVEL without effect on stdlib loggers.
    logging.getLogger().setLevel(level.upper())
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            # Renders JSON to stdout exactly like ``JSONRenderer()`` and also tees
            # each line into a bounded ring buffer for the diagnostics log tail.
            ring_buffer_renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
    )


# Per-phase grace for the lifespan teardown. Both wrapped phases are already
# internally time-boxed; this is insurance so a *future* unbounded await in
# shutdown can't wedge the `finally` - uvicorn waits on it, and a wedged finally
# is what stalled `--reload` restarts and `docker stop` (see `JobRuntime.stop`).
_SHUTDOWN_PHASE_TIMEOUT_S = 6.0
_USAGE_FLUSH_TIMEOUT_S = 3.0


def _start_debugpy(port: int) -> None:
    """Lite dev (DEBUGPY_PORT): let an IDE attach to this API process. Never waits
    for a client; a missing debugpy or a second call (tests) only warns."""
    try:
        import debugpy  # type: ignore[import-not-found]

        debugpy.listen(("127.0.0.1", port))
    except Exception as exc:
        structlog.get_logger("api.startup").warning(
            "debugpy.listen_failed", port=port, error=str(exc)
        )
        return
    structlog.get_logger("api.startup").info("debugpy.listening", port=port)


# In-flight tick bodies get this long to finish at shutdown, then are cancelled
# (their claim is simply consumed, 04 §3.8.4).
_TICK_STOP_GRACE_S = 5.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup in the order of 04-state-storage §3.8.2, teardown as §3.8.4.

    Per role (``MATE_ROLE``, §3.8.1): every role runs the schema gate, heartbeat,
    loader, tick scheduler (role-filtered ticks), usage writer and eviction reaper;
    the watched-folder poller runs on ``all`` and ``worker``, MCP on ``all`` and
    ``api``, hot reload only on a dev ``all``.
    """
    settings = get_settings()
    settings.ensure_dirs()
    _configure_logging(settings.log_level)
    startup_log = structlog.get_logger("api.startup")
    role = settings.role
    reset_for_startup()
    set_schema_ok(False)
    refusals = _startup_refusals(settings)
    if refusals:
        for reason in refusals:
            startup_log.error("startup.refused", role=role, reason=reason)
        raise StartupRefusedError("; ".join(refusals))
    if settings.debugpy_port:
        _start_debugpy(settings.debugpy_port)

    # Schema gate (§3.8.3): the migrate Job, not this process, brings the DB to
    # head. Wait for it (or accept a newer schema: this pod is N-1 in a rollout).
    try:
        schema_state = await wait_for_schema(wait_s=settings.schema_wait_s)
    except SchemaGateTimeoutError as exc:
        startup_log.error("startup.schema_gate_failed", error=str(exc))
        await dispose_engine()
        raise
    set_schema_ok(True)
    startup_log.info("startup.role", role=role, schema=schema_state)

    heartbeat = PodHeartbeatWriter(role=role, version=settings.mate_build_sha)
    await heartbeat.start()

    bus = create_event_bus(settings)
    await bus.start()
    # The process-wide LISTEN connection (03-bus §3.4): started when the bus
    # uses it; it connects in the background and never blocks boot.
    pg_listener = get_pg_listener() if bus.health().backend == "postgres" else None
    if pg_listener is not None:
        await pg_listener.start()
    set_event_bus(bus)

    # Re-apply an admin's persisted worker concurrency over the env default so a
    # live change at Settings → General → Jobs survives a restart. Set before
    # start() so the worker pool spawns at the right size from the first boot.
    persisted_concurrency = await load_persisted_concurrency()
    if persisted_concurrency is not None:
        settings.worker_concurrency = persisted_concurrency

    # MATE_ROLE (02-jobs §3.1): every role submits to the DB queue; `worker` and
    # `all` also claim. Started without claiming: a claiming role registers its
    # worker row and settles what a dead owner left running, and claims only once
    # every handler (modules included) is registered, below.
    runtime = JobRuntime(settings, bus=bus, listener=pg_listener)
    register_import_handler(runtime)
    set_job_runtime(runtime)
    await runtime.start(claim=False)

    registry = CapabilityRegistry()
    loader = ModuleLoader(
        modules_dir=settings.modules_dir.resolve(),
        uploaded_modules_dir=settings.uploaded_modules_dir.resolve(),
        bus=bus,
        runtime=runtime,
        registry=registry,
        api_app=app,
    )
    set_module_loader(loader)
    register_module_install_handlers(runtime, loader)

    # S3 mode with upload on: re-materialise any *owned* upload whose source is
    # missing locally (fresh VM), before the loader discovers modules. Nothing at
    # boot deletes an uploaded-module folder: the earlier sweep keyed on install
    # rows, so any change to those rows could have wiped module sources.
    if get_storage_settings().is_s3 and settings.module_upload_enabled:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(ModuleInstall.module_id).distinct())
            install_ids = {mid for (mid,) in rows.all()}
        up_dir = settings.uploaded_modules_dir.resolve()
        await asyncio.to_thread(restore_missing_modules_sync, up_dir, install_ids)

    try:
        await loader.load_all()
    except Exception:
        # Last-resort net: a batch-aborting failure must not stop the platform
        # from booting - but it must be loud. Swallowing it silently once left
        # the whole module system dark with no modules and no log line. The
        # known per-module failure modes (invalid manifest, duplicate id,
        # unsatisfiable/cyclic requirement, install/import error) are logged +
        # skipped inside discovery and the loader; nothing routine lands here.
        structlog.get_logger("modules.loader").exception("modules.load_all_failed")

    # MODULES_REQUIRED (k8s overlays set `*`): a required module that did not load
    # aborts startup, so uvicorn exits 1 and a broken image never becomes Ready.
    # Empty (lite/dev default) checks nothing. Stop what already started first so
    # an aborted boot leaves no workers or job tasks behind.
    try:
        check_required(
            loader,
            settings.modules_required_ids,
            settings.modules_dir.resolve() / PREBUILT_INDEX_NAME
            if settings.modules_prebuilt
            else None,
        )
    except ModulesRequiredError as exc:
        structlog.get_logger("modules.loader").error("modules.required_failed", error=str(exc))
        get_child_supervisor().kill_all()
        await loader.unload_all()
        await runtime.stop()
        set_module_loader(None)
        set_job_runtime(None)
        await bus.stop()
        await reset_pg_listener()
        set_event_bus(None)
        await heartbeat.stop()
        set_schema_ok(False)
        await dispose_engine()
        raise

    # Lazy module processing: a log is `ready` as soon as it is parsed, and this
    # coordinator tracks each module's precompute run per log (`log_module_runs`).
    # Wired after the loader loads so its subscriber index is populated, and exposed
    # on app state + a module-level singleton for the ingest handler, the module-run
    # routes and cell edits.
    coordinator = ModuleProcessingCoordinator(loader, bus, get_sessionmaker())
    app.state.module_processing_coordinator = coordinator
    set_coordinator(coordinator)
    # Job-backed `@on_event` runners ask the coordinator whether an event is worth a
    # job (an eager module, or one already computed for the log) instead of
    # submitting one for every module on every import.
    loader.precompute_dispatcher = coordinator.dispatch
    # Subscribe to terminal job events *before* anything can finish: claiming
    # starts below, and a `job.completed` published before this loop is listening
    # would leave its run stuck in flight. The sleep lets the task reach its
    # subscription.
    processing_task = asyncio.create_task(_module_processing_loop(bus, coordinator))
    await asyncio.sleep(0)

    # Settle the jobs dead owners left running (requeue / fail / cancel). Only now,
    # with the loop above subscribed: a row the sweep makes terminal is invisible to
    # every later sweep, so committing it on a startup that then aborts (e.g.
    # MODULES_REQUIRED above) would leave its run in flight for good.
    swept = await runtime.sweep_at_boot()
    try:
        # Settle the runs a previous process left in flight. It must see the swept
        # rows (a dead owner's job still `running` would read as live and its run be
        # restarted beside it), so the sweep's events are held until it is done.
        # It restarts runs whose job is still queued/running, which is only right
        # when no other worker can own that job: never on an `api` pod, and on a
        # claiming pod only while it is the one live worker (the cross-pod
        # replacement is `reconcile_runs`, 02-jobs J6).
        if runtime.claims and await runtime.other_live_workers() == 0:
            await coordinator.reconcile_boot()
    finally:
        # Settle the swept terminal jobs' runs here, also when the reconcile
        # raised: the loop may not get to the events before the process exits.
        # Idempotent with the loop's delivery and with a run the reconcile moved on.
        for j in (*swept.failed, *swept.cancelled):
            try:
                await coordinator.on_terminal_job({"id": j.id})
            except Exception:
                startup_log.exception("modules.processing.boot_settle_failed", job_id=j.id)
        await runtime.announce_boot_sweep()
    # Every handler is registered: claim (a no-op for MATE_ROLE=api).
    await runtime.start_claiming()
    if runtime.claims:
        # /health/live fails when the heartbeat/claim loop stalls (00-overview §4.4).
        register_liveness("jobs.loop", runtime.loop_alive)
        register_readiness("jobs.claiming", lambda: runtime.claiming)

    # Periodic singletons (retention, backup, sample content): one run per
    # interval cluster-wide; this process runs only its role's ticks.
    scheduler = TickScheduler()
    set_tick_scheduler(scheduler)
    _register_ticks(scheduler, settings, runtime=runtime, loader=loader, coordinator=coordinator)
    await scheduler.start()

    # Sweep any `ff-mod-*` temp dirs older than 24h that earlier crashes left
    # behind (the per-invocation cleanup in `_invoke_handler` handles the
    # happy path; this catches SIGKILL/restart leaks).
    sweep_stale_workdirs()

    # Dev-only watchdog so module edits hot-reload without a restart (§5.3 #7).
    hot_reload: HotReload | None = None
    if settings.env == "dev" and role == "all":
        hot_reload = HotReload(loader)
        hot_reload.start()

    # Touch the DuckDB pool so the first request doesn't pay the init cost.
    get_duckdb_pool()

    # Warm the storage-backend config so the sync hooks (and a possible S3
    # primary store) are live from the first request after a restart.
    get_storage_settings()

    # Per-process loops (their state is this process's).
    tasks: list[asyncio.Task[None]] = [
        asyncio.create_task(_job_event_recorder_loop(bus)),
        # Batched writer behind the all-requests UsageTrackingMiddleware - drafts
        # are queued in-memory on the request path and persisted here.
        asyncio.create_task(server_event_writer_loop()),
        # S3-mode local-cache reaper: bounds the working set so the bucket can be
        # the authoritative copy. No-op in local mode or with no budget set.
        asyncio.create_task(eviction_loop()),
        asyncio.create_task(_staging_sweep_loop()),
        processing_task,
    ]
    if role in ("all", "worker"):
        tasks.append(asyncio.create_task(_watched_folder_poll_loop(runtime)))

    # Live CPU/RAM sampler for Admin → System. Built after the loader so its first
    # breakdown can already see subprocess workers; manages its own asyncio task.
    sampler = ResourceSampler(settings, loader=loader, runtime=runtime)
    set_resource_sampler(sampler)
    await sampler.start()

    # Run the MCP streamable-HTTP session manager for the app's lifetime when
    # the server is mounted (a mounted sub-app's own lifespan never fires).
    mcp_cm = None
    if _mcp_served(settings):
        from mate.api.mcp import mcp_session_manager

        mcp_cm = mcp_session_manager()
        await mcp_cm.__aenter__()

    # Chain onto uvicorn's own SIGINT/SIGTERM handlers (installed before this
    # lifespan ran) so long-lived SSE streams learn about shutdown at signal
    # time. Uvicorn drains connections BEFORE running this teardown, so a flag
    # flipped in the `finally` below arrives far too late: the drain would hit
    # `--timeout-graceful-shutdown`, force-cancel the open `/events` stream and
    # print a CancelledError ASGI traceback + a 500 on every `--reload` restart.
    # The same flag turns `/health/ready` to 503 (k8s stops routing here).
    restore_signals = install_signal_observer()
    mark_ready()

    shutdown_log = structlog.get_logger("api.shutdown")
    try:
        yield
    finally:
        # Belt and braces for a shutdown that reaches the lifespan without a
        # signal (programmatic teardown, test harness): anything still streaming
        # gets one more chance to notice and close itself.
        mark_shutting_down()
        mark_not_ready()
        restore_signals()
        # Claim nothing more while the rest of the process winds down (running
        # jobs keep going until `runtime.stop` below).
        runtime.stop_claiming()
        # No new periodic work; a tick body still running gets a short grace.
        try:
            await asyncio.wait_for(
                scheduler.stop(grace=_TICK_STOP_GRACE_S), timeout=_SHUTDOWN_PHASE_TIMEOUT_S
            )
        except TimeoutError:
            shutdown_log.warning("shutdown.phase_timeout", phase="tick_scheduler")
        except Exception:
            shutdown_log.exception("shutdown.phase_failed", phase="tick_scheduler")
        set_tick_scheduler(None)
        if mcp_cm is not None:
            try:
                await mcp_cm.__aexit__(None, None, None)
            except Exception:
                shutdown_log.exception("shutdown.mcp_stop_failed")
        # Authoritative stop, unconditional: SIGKILL every child the platform owns
        # (offload children, subprocess + per-job workers) through the one
        # controller, so nothing survives shutdown regardless of how the graceful
        # per-subsystem teardown below fares. Idempotent with it. The parent-death
        # guard covers the SIGKILL case where this never runs.
        try:
            get_child_supervisor().kill_all()
        except Exception:
            shutdown_log.exception("shutdown.kill_all_failed")
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        # The writer is stopped: write what it still held (bounded; 04 §3.8.4).
        flushed = await flush_usage_events(timeout=_USAGE_FLUSH_TIMEOUT_S)
        shutdown_log.info("shutdown.usage_flushed", events=flushed)
        # This pod's heartbeat row goes now; the retention tick covers a crash.
        await heartbeat.stop()
        if hot_reload is not None:
            hot_reload.stop()
        await sampler.stop()
        set_resource_sampler(None)
        coordinator.stop()
        set_coordinator(None)
        # Both teardowns are internally time-boxed (subprocess hosts fall back to
        # SIGKILL; runtime.stop drains are graced), but wrap them anyway: uvicorn
        # waits on this `finally`, so any future unbounded await here would wedge
        # restart/stop. On overrun, log and press on so the pool/engine still close.
        for label, coro in (
            ("unload_all", loader.unload_all()),
            ("runtime_stop", runtime.stop()),
        ):
            try:
                await asyncio.wait_for(coro, timeout=_SHUTDOWN_PHASE_TIMEOUT_S)
            except TimeoutError:
                shutdown_log.warning("shutdown.phase_timeout", phase=label)
            except Exception:
                shutdown_log.exception("shutdown.phase_failed", phase=label)
        set_module_loader(None)
        set_job_runtime(None)
        # The bus flushes its outbox on stop, before the engine closes below.
        await bus.stop()
        await reset_pg_listener()
        set_event_bus(None)
        # Final metadata DB snapshot to S3 (no-op in local mode), only for a
        # single-process deployment with the in-app backup on (DB_BACKUP_IN_APP):
        # never a pg_dump per api/worker pod (04 §3.8.4).
        if shutdown_backup_enabled():
            try:
                await asyncio.to_thread(backup_sync)
            except Exception:
                shutdown_log.warning("shutdown.db_backup_failed", exc_info=True)
        get_duckdb_pool().close_all()
        clear_checks()
        set_schema_ok(False)
        await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    if settings.demo_mode and settings.mcp_enabled:
        # The demo bypass is refused on /mcp (see mcp/auth.resolve_mcp_principal),
        # but this combination must never reach production - flag it loudly.
        structlog.get_logger("api.startup").warning(
            "mcp.demo_mode_combo",
            detail="DEMO_MODE and MCP_ENABLED are both on; never do this in production.",
        )
    app = FastAPI(
        title="Mate API",
        version=__version__,
        description="Backend for the Mate process analysis platform.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=True,
    )
    # Times a curated allowlist of business operations and records them as
    # server-side analytics events (transparent to streaming responses).
    app.add_middleware(UsageTrackingMiddleware)
    # Compress JSON/JS bodies (variants, events pages, module bundles): the VM
    # proxy does not compress for us. Starlette's GZipMiddleware skips
    # `text/event-stream` by default, so the SSE endpoints (/events,
    # /jobs/{id}/stream, AI chat) keep flushing live and unbuffered.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    # A transient DB failure (failover, restart) is 503 + Retry-After, not 500.
    install_db_error_handlers(app)
    # Storage generations (S3 mode): a raced whole-log write is 409 log_changed,
    # an S3 / persist failure 503 + Retry-After.
    install_storage_error_handlers(app)
    app.include_router(v1)
    if settings.dev_tools_enabled:
        from mate.api.routes.dev import router as dev_router

        app.include_router(dev_router, prefix="/api/v1")

    # Read-only MCP server for external consumers (opt-in). Mounted as a raw
    # ASGI sub-app (the module loader's @route mechanism can't host one); its
    # streamable-HTTP session manager is run from the lifespan below.
    if _mcp_served(settings):
        from mate.api.mcp import build_mcp_asgi_app
        from mate.api.mcp.oauth import router as mcp_oauth_router

        app.mount("/mcp", build_mcp_asgi_app())
        # OAuth protected-resource metadata at the root (RFC 9728 well-known path).
        app.include_router(mcp_oauth_router)

    # /health, /health/live, /health/ready (04 §3.8.3): no DB, no auth.
    app.include_router(health_router)

    return app


app = create_app()
