"""In-process asyncio job runtime.

What's wired (phase 4):

  - SQLite-persisted Job rows; UUID v7 ids.
  - Configurable worker pool (asyncio tasks) with cooperative cancellation
    via a per-job `asyncio.Event`.
  - Lifecycle events emitted on the platform `EventBus`: `job.queued`,
    `job.started`, `job.progress`, `job.completed`, `job.failed`,
    `job.cancelled`, `job.queue.paused`, `job.queue.resumed`.
  - Order of the queue (`queue.py`): fair between users, by priority within one
    user's jobs, imports on workers of their own.
  - Per-user pause/resume: a paused user's jobs stay queued until they resume;
    other tenants keep flowing and already-running jobs of the paused user
    finish (the spec calls pause/resume out in §7.9.5).
  - Progress is throttled to SQLite (every `progress_persist_every` ticks),
    but every call broadcasts on the bus - this keeps the drawer's per-job
    `WS /jobs/{id}/stream` smooth without writing to disk thousands of times
    per import.
  - Retry: re-enqueue with the same payload but a fresh job id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from mate.api.config import Settings, get_settings
from mate.api.db.engine import get_sessionmaker, is_database_away
from mate.api.db.models import Job, SystemSetting
from mate.api.events import EventBus, get_event_bus
from mate.api.jobs.queue import JobQueue, Lane
from mate.api.jobs.slots import LIGHT_SLOTS, LIGHT_SLOTS_PER_USER, ComputeTicket, FairSlots
from mate.api.jobs.supervisor import ChildHandle, get_child_supervisor
from mate.api.storage.free_space import storage_trouble
from mate.api.uuid7 import uuid7_str
from mate.sdk import Cancelled as SdkCancelled

log = structlog.get_logger(__name__)


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# Set in `_run_one` before the handler task is created, so the handler's context -
# and any `ctx.run_in_process` it awaits, which runs in the same task - carries the
# owning job/user. `run_offloaded` reads them to register the spawned child for
# hard-kill and to enforce the per-user offload cap. None for offloads triggered
# outside a job (direct platform callers).
_CURRENT_JOB: ContextVar[str | None] = ContextVar("ff_current_job", default=None)
_CURRENT_USER: ContextVar[str | None] = ContextVar("ff_current_user", default=None)


class OffloadKilledError(RuntimeError):
    """Raised host-side when an offload child exits without returning a result -
    a SIGKILL from the reaper/cancel path, or a native crash."""


def _recv_offload(conn: Any, on_progress: Callable[..., None] | None) -> tuple[bool, Any]:
    """Block (in a worker thread) until the offload child returns or its pipe
    closes. A clean run yields the child's ``(ok, value)``; a SIGKILL (from the
    reaper/cancel path) or a native crash closes the child's write end →
    ``EOFError`` here → `OffloadKilledError`. No ``waitpid``/``is_alive`` polling, so
    this never races the host-side ``proc.join()`` on the same process object.

    Before its result the child may send ``("progress", args)`` any number of times."""
    try:
        while (message := conn.recv())[0] == "progress":
            if on_progress is not None:
                on_progress(*message[1])
        return message
    except EOFError as exc:
        raise OffloadKilledError("offload process exited without returning a result") from exc


def _sigkill_proc(proc: Any) -> None:
    """SIGKILL an offload child *and its process group*, so grandchildren the
    payload spawned (e.g. joblib/loky workers) die with it.

    The child ``setsid()``s, so its group id == its pid: ``killpg(pid)`` hits
    exactly that group. If ``setsid`` failed the child isn't a group leader and
    no group has id == pid → ``ProcessLookupError``, and we fall back to a
    single-process kill. The host's own group id can never equal a child pid, so
    this can never signal the API process.
    """
    pid = proc.pid
    if pid is None:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError, OSError):
        with contextlib.suppress(Exception):
            proc.kill()


# Worker-pool sizing bounds - mirror ``Settings.worker_concurrency`` (ge=1, le=8).
# Surfaced to the UI by ``GET /system/jobs`` so the slider can't post out of range.
MIN_WORKERS = 1
MAX_WORKERS = 8

# ``system_settings`` key under which an admin's live worker-concurrency change is
# persisted so it survives a restart (re-applied in ``main.py`` at boot).
WORKER_CONCURRENCY_KEY = "worker_concurrency"

# Workers that run imports and nothing else, on top of ``worker_concurrency``. Two, so
# that small files keep flowing past a big one (`queue.py` lets one big import run).
IMPORT_WORKERS = 2

# Threads behind ``asyncio.to_thread``. The default (cores + 4) is 8 on the production VM,
# and every waiting offload, DuckDB statement and in-process computation occupies one:
# with those taken, a list route could not even read a file.
_THREADS = 40

# Import-job type whose children are the per-module precompute jobs. Mirrors
# ``mate.api.ingest.dispatch.IMPORT_JOB_TYPE`` - inlined so the jobs layer never
# imports the ingest layer. A precompute child is idempotent (it recomputes from
# the log and overwrites its result cache), so one interrupted by a restart is
# safe to re-run; the import job itself is not (partial parquet writes).
_IMPORT_JOB_TYPE = "event_log.import"

# Per-batch grace for `stop()`'s task drains. Pure-asyncio tasks settle far
# inside this; it only bites when a handler is wedged in an uncancellable C call
# (offload children are already SIGKILLed before the drain). Kept short so an
# uvicorn `--reload` restart - and a container `docker stop` - never stalls.
_SHUTDOWN_DRAIN_GRACE_S = 3.0


def _clamp_workers(n: int) -> int:
    return max(MIN_WORKERS, min(MAX_WORKERS, int(n)))


async def load_persisted_concurrency() -> int | None:
    """Read the admin-set worker concurrency from ``system_settings``.

    Returns ``None`` when nothing was persisted (fresh DB / never changed) so the
    caller keeps the env/default value. Tolerant of a missing table or bad value
    - boot must never fail because of this optional setting.
    """
    try:
        sm = get_sessionmaker()
        async with sm() as session:
            row = await session.get(SystemSetting, WORKER_CONCURRENCY_KEY)
        value = row.value_json if row is not None else None
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        return _clamp_workers(value)
    except Exception:
        log.warning("job_runtime.load_persisted_concurrency_failed", exc_info=True)
        return None


async def save_persisted_concurrency(n: int) -> None:
    """Upsert the worker-concurrency value into ``system_settings``."""
    sm = get_sessionmaker()
    async with sm() as session:
        row = await session.get(SystemSetting, WORKER_CONCURRENCY_KEY)
        if row is None:
            session.add(SystemSetting(key=WORKER_CONCURRENCY_KEY, value_json=_clamp_workers(n)))
        else:
            row.value_json = _clamp_workers(n)
        await session.commit()


class JobCancelled(BaseException):
    """Raised inside a handler when the job is cancelled cooperatively.

    Derives from :class:`BaseException` (not :class:`Exception`) so a handler's
    broad ``except Exception:`` can't swallow a cooperative cancel - it mirrors
    :class:`asyncio.CancelledError`. ``_run_one`` catches it on a branch that
    precedes the generic ``except Exception``, turning it into ``job.cancelled``.
    """


# Cooperative-cancel exception types caught on the cancel branch of ``_run_one``,
# all deriving from BaseException so a handler's broad ``except Exception`` can't
# swallow them: ``JobCancelled`` (raised by JobHandle), ``asyncio.CancelledError``
# (task-cancel / shutdown), and the SDK's ``Cancelled`` - raised by a module via
# ``ctx.check_cancelled``, or reconstructed on the host from a subprocess
# worker's soft cancel (``subprocess_worker`` translates the cancel RPC error).
_COOPERATIVE_CANCEL_EXC: tuple[type[BaseException], ...] = (
    JobCancelled,
    asyncio.CancelledError,
    SdkCancelled,
)


JobHandler = Callable[["JobHandle"], Awaitable[None]]
# (session, payload, reason), see `JobRuntime.register`.
UnfinishedHook = Callable[[AsyncSession, dict[str, Any], str], Awaitable[None]]

_CANCELLED = "The job was cancelled."
# What the owner of a job reads when the server went down, or the database, while it ran.
INTERRUPTED = "The server was restarted before this was finished. Please start it again."
_DATABASE_LOST = "The database was not reachable while this was running. Please start it again."


@dataclass
class CancelToken:
    _flag: asyncio.Event = field(default_factory=asyncio.Event)

    def cancel(self) -> None:
        self._flag.set()

    @property
    def cancelled(self) -> bool:
        return self._flag.is_set()

    def raise_if_cancelled(self) -> None:
        if self._flag.is_set():
            raise JobCancelled()


@dataclass
class JobHandle:
    """Handed to a job handler. Provides progress reporting, payload access,
    a sessionmaker, the cancel token, and the bus.
    """

    id: str
    user_id: str
    type: str
    title: str
    subtitle: str | None
    module_id: str | None
    payload: dict[str, Any]
    sessionmaker: async_sessionmaker
    settings: Settings
    bus: EventBus
    cancel_token: CancelToken
    started_at: float
    # `JobRuntime.run_import_child`; None in tests that run a handler by hand.
    run_import_child: Callable[..., Awaitable[Any]] | None = None
    _last_persist_count: int = 0

    async def run_in_child(
        self, fn: Callable[..., Any], /, *args: Any, on_progress: Callable[..., None]
    ) -> Any:
        """``fn(*args, on_progress)`` in a process that cancelling this job kills."""
        if self.run_import_child is None:
            return await asyncio.to_thread(fn, *args, on_progress)
        return await self.run_import_child(self.id, fn, *args, on_progress=on_progress)

    @property
    def cancelled(self) -> bool:
        return self.cancel_token.cancelled

    def raise_if_cancelled(self) -> None:
        self.cancel_token.raise_if_cancelled()

    async def progress(
        self,
        current: int,
        total: int | None = None,
        *,
        stage: str | None = None,
        message: str | None = None,
        force: bool = False,
    ) -> None:
        # Auto-poll cooperative cancel on *every* progress tick - before any bus
        # publish or DB write. This makes any handler/module that reports progress
        # soft-cancellable for free (the import job, all in-process modules that
        # call ctx.progress.update, etc.) without each one wiring a poll itself.
        self.cancel_token.raise_if_cancelled()
        elapsed = max(time.monotonic() - self.started_at, 1e-6)
        rate = current / elapsed if current else None
        eta = ((total - current) / rate) if (rate and total and total > current) else None

        await self.bus.publish(
            "job.progress",
            {
                "id": self.id,
                "user_id": self.user_id,
                "type": self.type,
                "module_id": self.module_id,
                "current": current,
                "total": total,
                "stage": stage,
                "message": message,
                "rate": rate,
                "eta_seconds": eta,
            },
        )

        every = self.settings.progress_persist_every
        if not force and (current - self._last_persist_count) < every:
            return
        self._last_persist_count = current
        async with self.sessionmaker() as session:
            await session.execute(
                update(Job)
                .where(Job.id == self.id)
                .values(
                    progress_current=current,
                    progress_total=total,
                    stage=stage,
                    message=message,
                    rate=rate,
                    eta_seconds=eta,
                )
            )
            await session.commit()


@dataclass(frozen=True)
class RunningJobInfo:
    """Lightweight snapshot of an executing job for the admin resource sampler."""

    id: str
    user_id: str
    type: str
    title: str
    module_id: str | None
    started_at: float


def _mp_context():
    """Start method for the CPU-offload pool. Never plain ``fork``: the asyncio
    loop + DuckDB threads are already running, so a forked child can deadlock on
    an inherited lock. ``forkserver`` (Linux) forks from a clean server process;
    macOS uses ``spawn`` (its ``fork`` is unsafe with native libs)."""
    import multiprocessing as mp

    if sys.platform == "darwin":
        return mp.get_context("spawn")
    try:
        return mp.get_context("forkserver")
    except ValueError:  # pragma: no cover - forkserver unavailable
        return mp.get_context("spawn")


class JobRuntime:
    """Asyncio queue + worker pool. Handlers register by `type`."""

    def __init__(self, settings: Settings | None = None, bus: EventBus | None = None) -> None:
        self.settings = settings or get_settings()
        self._bus = bus
        # Held in memory only, pause included: neither survives a process restart.
        self._queue = JobQueue()
        self._handlers: dict[str, JobHandler] = {}
        self._lanes: dict[str, Lane] = {}
        self._is_big: dict[str, Callable[[dict[str, Any]], bool]] = {}
        self._on_unfinished: dict[str, UnfinishedHook] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._import_workers: list[asyncio.Task[None]] = []
        self._target_concurrency = _clamp_workers(self.settings.worker_concurrency)
        self._running = False
        self._cancel_tokens: dict[str, CancelToken] = {}
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        # Live JobHandles for currently-executing jobs, keyed by job-id. Mirrors
        # `_running_tasks` (set in `_run_one`, popped in its finally); lets the
        # admin resource sampler attribute load to module/user without a DB hit.
        self._running_handles: dict[str, JobHandle] = {}
        # Killable CPU-offload (§8.3). One short-lived process per
        # `ctx.run_in_process` call (not a shared pool), so the reaper/cancel path
        # can SIGKILL a runaway offload without collateral-killing other tenants'
        # offloads. Live children are owned by the process-global
        # `ChildProcessSupervisor` (keyed by job_id) so cancel/shutdown hard-kill
        # them through one controller. `_heavy` bounds them in total and per user,
        # together with the HTTP reads that compute (`slots.py`); reads of small
        # logs use `_light`. `_running_by_user` mirrors live jobs/tenant.
        self._heavy = FairSlots(*self._offload_limits(), reserved=1, bounded=True)
        self._light = FairSlots(LIGHT_SLOTS, LIGHT_SLOTS_PER_USER, bounded=True)
        # Looking into an upload: whoever chose the file waits, so not behind the modules.
        self._probes = FairSlots(2, 1, bounded=True)
        self._running_by_user: Counter[str] = Counter()
        # Two-phase cancel hooks for subprocess-isolated module jobs (wired by
        # the module loader). The cooperative token + asyncio task-cancel only
        # unwind the host-side proxy await; the worker process keeps running the
        # handler. So on cancel we first call the *soft* hook (flag the worker so
        # its next ctx RPC raises and it unwinds cooperatively), then - after a
        # grace window - the *hard* hook (SIGKILL+respawn) if it hasn't stopped.
        self._subprocess_soft_canceller: Callable[[str, str], Awaitable[None]] | None = None
        self._subprocess_hard_canceller: Callable[[str, str], Awaitable[None]] | None = None
        # Grace-window watchdogs spawned by `cancel()`; tracked so they're
        # cleaned up when the job ends (`_run_one` finally) or the runtime stops.
        self._escalation_tasks: dict[str, asyncio.Task[None]] = {}
        # Wall-clock reaper watchdogs (one per running job) + the set of job-ids a
        # reaper has fired on, so `_run_one` records a timeout as a failure rather
        # than a user-cancel. Both cleared in `_run_one`'s finally.
        self._timeout_tasks: dict[str, asyncio.Task[None]] = {}
        self._timed_out: set[str] = set()

    def set_subprocess_soft_canceller(
        self, fn: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        """Register the soft `(job_id, module_id) -> None` cancel hook.

        Called immediately on cancel; should flag the worker so its next ctx RPC
        raises (cooperative wind-down) and return at once - never block.
        """
        self._subprocess_soft_canceller = fn

    def set_subprocess_hard_canceller(
        self, fn: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        """Register the hard `(job_id, module_id) -> None` cancel hook.

        Called only after the grace window elapses and the job is still running -
        the SIGKILL+respawn escalation for a worker that didn't wind down.
        """
        self._subprocess_hard_canceller = fn

    def set_subprocess_canceller(self, fn: Callable[[str, str], Awaitable[None]] | None) -> None:
        """Back-compat shim: register a single hook as the *hard* canceller.

        Older call sites wired one kill+respawn hook via this method; they keep
        working (the cancel path falls back to it when no soft hook is set).
        """
        self._subprocess_hard_canceller = fn

    def _ensure_bus(self) -> EventBus:
        return self._bus if self._bus is not None else get_event_bus()

    def _offload_limits(self) -> tuple[int, int]:
        """``(global, per_user)`` concurrent-offload caps. Per-user defaults to the
        global cap (no bite on a single-tenant box); `max_offloads_per_user`
        lowers it so one tenant can't hold every slot. Both clamped ``>= 1``."""
        glob = max(1, int(self.settings.module_process_pool_size))
        per_user = int(self.settings.max_offloads_per_user) or glob
        return glob, max(1, min(per_user, glob))

    def compute_ticket(self, user_id: str, *, patience: float | None = None) -> ComputeTicket:
        """The claim of one HTTP handler on the compute slots."""
        return ComputeTicket(self._heavy, self._light, user_id, patience=patience)

    @contextlib.asynccontextmanager
    async def offload_slot(self) -> AsyncGenerator[None, None]:
        """Admit one heavy child process of the current job under the same global
        + per-user caps as `run_offloaded`. `execution: worker` jobs (JobWorker:
        cv4cdd's TensorFlow at ~2.4 GB each) take it too: without it they were
        bounded only by the job slots, and a multi-account warm-up ran enough of
        them at once to OOM-kill them in the 8 GB api container (Nov 2026)."""
        async with self._heavy.slot(_CURRENT_USER.get(), background=True):
            yield

    async def run_offloaded(
        self,
        offload: tuple[str, str, str] | None,
        fn: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run `fn` in a dedicated, killable offload process (§8.3).

        When `offload` is the calling module's `(folder, site_packages,
        module_file)` - bound per-module by the loader - the child imports that
        module by path and calls `fn` by name, so a spawned/forkserver child can
        reach a *dynamically-loaded* module's function (not importable by its
        synthetic `sys.modules` name). `offload=None` is the direct path for
        platform callers, where `fn` must be importable by qualified name. Args +
        return must be picklable either way.

        One short-lived process per call - **not** a warm pool. The wall-clock
        reaper (and any cancel) must be able to SIGKILL a runaway offload, which a
        `ProcessPoolExecutor` future can't do once it's running; per-call processes
        also keep killing one tenant's offload from collateral-killing another's.
        Concurrency is bounded in total and per user (`slots.py`). The cost is a cold
        module import per call - acceptable for the once-per-job mining offloads
        this is built for.
        """
        job_id = _CURRENT_JOB.get()
        user_id = _CURRENT_USER.get()
        async with self._heavy.slot(user_id, background=True):
            return await self._spawn_offload(job_id, offload, fn, args, kwargs)

    async def run_offloaded_for(
        self,
        ticket: ComputeTicket,
        offload: tuple[str, str, str] | None,
        fn: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """`run_offloaded` for an HTTP handler, on the slot its *ticket* stands for."""
        async with ticket.child_process():
            return await self._spawn_offload(None, offload, fn, args, kwargs)

    async def run_import_child(
        self, job_id: str, fn: Callable[..., Any], /, *args: Any, on_progress: Callable[..., None]
    ) -> Any:
        """``fn(*args, on_progress)`` in a killable child of the import job *job_id*. It takes
        no compute slot: the import lane bounds these (`queue.py`), and a file must not
        wait for the modules of others. *on_progress* is called in a thread."""
        return await self._spawn_offload(job_id, None, fn, args, {}, on_progress)

    async def run_probe_child(self, user_id: str, fn: Callable[..., Any], /, *args: Any) -> Any:
        """``fn(*args)`` in a killable child for a request that describes an upload."""
        async with self._probes.slot(user_id):
            return await self._spawn_offload(None, None, fn, args, {})

    async def _spawn_offload(
        self,
        job_id: str | None,
        offload: tuple[str, str, str] | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        on_progress: Callable[..., None] | None = None,
    ) -> Any:
        from mate.api.modules.process_offload import offload_child_main

        if offload is None:
            spec: dict[str, Any] = {"kind": "direct", "fn": fn, "args": args, "kwargs": kwargs}
        else:
            folder, site_packages, module_file = offload
            spec = {
                "kind": "module",
                "folder": folder,
                "site_packages": site_packages,
                "module_file": module_file,
                "qualname": fn.__qualname__,
                "args": args,
                "kwargs": kwargs,
            }

        spec["reports_progress"] = on_progress is not None

        mp_ctx = _mp_context()
        recv_conn, send_conn = mp_ctx.Pipe(duplex=False)
        # Parent-death channel: the child holds `death_r` and self-terminates (with
        # its whole process group) the instant this write end closes - i.e. when the
        # API dies without a graceful teardown (SIGKILL, `--reload` hard restart,
        # crash). Only the API ever holds `death_w`, so it tracks the API *directly*
        # and works under forkserver too, where the child's parent is the
        # fork-server (which survives the API) rather than us.
        death_r, death_w = mp_ctx.Pipe(duplex=False)
        # daemon=False: a payload may itself spawn (joblib/loky); daemonic procs
        # can't have children. We own teardown via `_sigkill_proc` + join instead.
        proc = mp_ctx.Process(
            target=offload_child_main, args=(send_conn, spec, death_r), daemon=False
        )
        proc.start()
        send_conn.close()  # host keeps only the read end; the child owns the write end
        death_r.close()  # child owns the read end; host keeps only the write end
        # Hand the child to the supervisor so cancel/shutdown can hard-kill its
        # whole group through one controller. Reaping (`proc.join`) stays here.
        handle: ChildHandle | None = None
        if proc.pid is not None:
            handle = get_child_supervisor().register(
                ChildHandle(pid=proc.pid, kind="offload", job_id=job_id)
            )
        # The blocking recv runs in a thread we keep a handle to; cancelling the
        # job cancels the `shield` (we react by killing the child) but never the
        # recv task, so the pipe is always drained before we close it.
        recv_task = asyncio.create_task(asyncio.to_thread(_recv_offload, recv_conn, on_progress))
        try:
            ok, value = await asyncio.shield(recv_task)
        except asyncio.CancelledError:
            # Reaper/cancel: SIGKILL the child so its blocked recv() EOFs and the
            # recv task settles, then wait it out before tearing down the pipe.
            if proc.is_alive():
                _sigkill_proc(proc)
            with contextlib.suppress(Exception):
                await recv_task
            raise
        finally:
            get_child_supervisor().unregister(handle)
            if proc.is_alive():
                _sigkill_proc(proc)
            # Reap the child (shielded so a re-cancel can't skip it → zombie), then
            # close our pipe ends now that the recv task has settled. The child is
            # already dead here, so closing `death_w` can't trigger a spurious
            # group-kill on a live computation.
            with contextlib.suppress(Exception):
                await asyncio.shield(asyncio.to_thread(proc.join))
            recv_conn.close()
            with contextlib.suppress(Exception):
                death_w.close()
        if ok:
            return value
        raise value  # exception raised inside the child, re-raised on the host

    def _kill_offload(self, job_id: str) -> None:
        """Hard-kill every live offload child of `job_id`. Called from `cancel()`
        (and thus the wall-clock reaper) so a runaway offloaded computation - which
        ignores the cooperative token and the asyncio task-cancel - actually stops
        burning CPU instead of running to natural completion past its timeout."""
        get_child_supervisor().kill_job(job_id)

    async def run_in_process(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Direct CPU offload for platform callers (`fn` importable by qualified
        name). Module handlers instead get a per-module-bound `ctx.run_in_process`
        that also ships the module's import metadata (see `run_offloaded`)."""
        return await self.run_offloaded(None, fn, *args, **kwargs)

    def register(
        self,
        type_: str,
        handler: JobHandler,
        *,
        replace: bool = False,
        lane: Lane = "general",
        is_big: Callable[[dict[str, Any]], bool] | None = None,
        on_unfinished: UnfinishedHook | None = None,
    ) -> None:
        """Bind *handler* to *type_*.

        *lane* picks the workers that run it and *is_big* tells from the payload
        whether a job is so large or long that it must not take every worker (`queue.py`).
        *on_unfinished* is called with the payload and the reason when a job failed,
        timed out or was cancelled, queued ones included. It runs in the transaction
        that records this, so what the job was for never says otherwise.

        Duplicate registration is an error by default - two callers claiming one
        job type is a bug, and the second would silently shadow the first.
        `replace=True` is the module loader rebinding a type it already owns
        after a reload: the handler closes over the module instance, so keeping
        the original would run every future job against the previous instance
        (for a subprocess module, one whose worker has already been stopped).
        """
        if type_ in self._handlers and not replace:
            raise RuntimeError(f"Job type already registered: {type_}")
        self._handlers[type_] = handler
        self._lanes[type_] = lane
        if is_big is None:
            self._is_big.pop(type_, None)  # a reloaded module may have dropped it
        else:
            self._is_big[type_] = is_big
        if on_unfinished is not None:
            self._on_unfinished[type_] = on_unfinished

    async def _unfinished(
        self, session: AsyncSession, type_: str, payload: dict[str, Any], reason: str
    ) -> None:
        hook = self._on_unfinished.get(type_)
        if hook is not None:
            await hook(session, payload, reason)

    def _enqueue(
        self, job_id: str, user_id: str, type_: str, priority: int, payload: dict[str, Any]
    ) -> None:
        is_big = self._is_big.get(type_)
        self._queue.put(
            job_id,
            user_id,
            lane=self._lanes.get(type_, "general"),
            priority=priority,
            big=is_big is not None and is_big(payload),
        )

    async def start(self) -> None:
        if self._running:
            return
        await self._reconcile_orphan_running()
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(_THREADS, thread_name_prefix="mate")
        )
        self._running = True
        self._target_concurrency = _clamp_workers(self.settings.worker_concurrency)
        for _ in range(self._target_concurrency):
            self._workers.append(asyncio.create_task(self._worker_loop()))
        for _ in range(IMPORT_WORKERS):
            self._import_workers.append(asyncio.create_task(self._import_loop()))
        log.info("job_runtime.started", workers=self._target_concurrency)

    async def _reconcile_orphan_running(self) -> None:
        """Reconcile rows left ``running`` by a previous process.

        A worker can only crash mid-job (process killed, ``--reload`` restart,
        container stop) - there's no in-process thread to resume an in-flight
        job, so a ``running`` row would otherwise stay ``running`` forever and
        show a phantom active task. We split by resumability:

        * **Precompute children** (an idempotent ``@on_event`` + ``@job`` under
          an import job) are reset to ``queued`` instead of failed;
          ``resume_interrupted_precompute()`` re-enqueues them once the loader
          has re-registered their handlers. Without this a log whose *slow*
          modules (cv4cdd, complexity-over-time) were still running at a dev
          ``--reload`` restart stranded them as ``failed`` with empty result
          caches - the panels then read "nothing", so the jobs looked like they
          "did nothing".
        * **Everything else** (the import job itself, route-triggered jobs) is
          failed as before: re-running isn't safe / wasn't asked for. The log of a killed
          import is settled by ``ingest.dispatch.settle_interrupted_imports()``.
        """
        sm = get_sessionmaker()
        parent = aliased(Job)
        async with sm() as session:
            # Interrupted precompute children (parent is an import job) → requeue.
            resumable = set(
                (
                    await session.execute(
                        select(Job.id)
                        .join(parent, Job.parent_job_id == parent.id)
                        .where(Job.status == "running", parent.type == _IMPORT_JOB_TYPE)
                    )
                ).scalars()
            )
            if resumable:
                await session.execute(
                    update(Job)
                    .where(Job.id.in_(resumable))
                    .values(status="queued", started_at=None, error=None, progress_current=0)
                )
            # Whatever is left cannot be resumed → fail, so its owner sees it and can
            # retry. That includes jobs that never started: the queue lives in memory,
            # nobody would ever pick them up. Queued imports and import children are
            # the exception, `resume_interrupted_precompute()` enqueues them again.
            import_children = select(Job.id).join(
                parent, and_(Job.parent_job_id == parent.id, parent.type == _IMPORT_JOB_TYPE)
            )
            failed = await session.execute(
                update(Job)
                .where(
                    or_(
                        Job.status == "running",
                        and_(
                            Job.status == "queued",
                            Job.type != _IMPORT_JOB_TYPE,
                            Job.id.not_in(import_children),
                        ),
                    )
                )
                .values(
                    status="failed",
                    error=INTERRUPTED,
                    finished_at=_utcnow_naive(),
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            if resumable or failed.rowcount:
                log.info(
                    "job_runtime.orphans_reconciled",
                    requeued=len(resumable),
                    failed=failed.rowcount,
                )

    async def resume_interrupted_precompute(self) -> None:
        """Re-enqueue imports and precompute children a previous process left ``queued``.

        An import that never started has written nothing, so its row is enough to run
        it. For the children this covers both jobs queued at the crash and the ``running`` ones
        ``_reconcile_orphan_running()`` reset to ``queued``. Called from the
        lifespan *after* the loader re-registers the ``module.<id>.event.<topic>``
        handlers (a queued job with no handler would just fail in ``_run_one``)
        and before the app serves any new import, so it never double-enqueues a
        live job. Each precompute handler rebuilds its context purely from the
        persisted payload (``log_id`` + ``_event_payload``), so the DB row alone
        is enough to re-run it to completion - which writes the module output and
        lets the processing gate finally reach ``ready``. An import that never
        started has its upload staged on disk and nothing written yet, so it runs
        too; it used to stay ``queued`` forever, its log stuck on "importing".
        """
        sm = get_sessionmaker()
        parent = aliased(Job)
        async with sm() as session:
            rows = (
                await session.execute(
                    select(Job.id, Job.user_id, Job.type, Job.priority, Job.payload_json)
                    .outerjoin(parent, Job.parent_job_id == parent.id)
                    .where(
                        Job.status == "queued",
                        or_(parent.type == _IMPORT_JOB_TYPE, Job.type == _IMPORT_JOB_TYPE),
                    )
                    .order_by(Job.created_at, Job.id)
                )
            ).all()
        # Skip a job whose module was uninstalled since the crash (handler gone);
        # enqueuing it would only fail it. Rare, and the gate cascade-skips it.
        resumable = [row for row in rows if row.type in self._handlers]
        unhandled = {row.type for row in rows if row.type not in self._handlers}
        for row in resumable:
            self._enqueue(row.id, row.user_id, row.type, row.priority, dict(row.payload_json))
        if resumable or unhandled:
            log.info(
                "job_runtime.precompute_resumed",
                resumed=len(resumable),
                unhandled=len(unhandled),
            )

    def is_alive(self) -> bool:
        """Whether a submitted job would be picked up (the readiness check)."""
        return self._running and self._live_worker_count() > 0

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        workers = [*self._workers, *self._import_workers]
        for w in workers:
            w.cancel()
        await self._drain_tasks("workers", workers)
        self._workers.clear()
        self._import_workers.clear()
        # Cancel every in-flight handler, then *immediately* SIGKILL its offload
        # children. A handler blocked in `_recv_offload` (a worker thread parked on
        # `conn.recv()`) only unblocks once its child dies and the pipe EOFs - so the
        # kill must precede the drain, not trail it. The old order (drain, then kill
        # at the very end) deadlocked shutdown: the gather awaited a task that was
        # itself waiting on a child we hadn't killed yet, and - with no uvicorn
        # graceful-shutdown timeout - the server waited on the lifespan forever.
        for task in self._running_tasks.values():
            task.cancel()
        get_child_supervisor().kill_all()
        await self._drain_tasks("jobs", self._running_tasks.values())
        self._running_tasks.clear()
        # Tear down any in-flight grace watchdogs so they don't fire (and try to
        # hard-kill a worker) after the runtime has stopped.
        for esc in self._escalation_tasks.values():
            esc.cancel()
        await self._drain_tasks("escalations", self._escalation_tasks.values())
        self._escalation_tasks.clear()
        for reaper in self._timeout_tasks.values():
            reaper.cancel()
        await self._drain_tasks("reapers", self._timeout_tasks.values())
        self._timeout_tasks.clear()
        self._timed_out.clear()
        for tok in self._cancel_tokens.values():
            tok.cancel()
        self._cancel_tokens.clear()
        self._running_by_user.clear()
        log.info("job_runtime.stopped")

    async def _drain_tasks(self, group: str, tasks: Iterable[asyncio.Task[Any]]) -> None:
        """Await a batch of just-cancelled tasks, time-boxed so teardown can never
        hang. Pure-asyncio tasks (workers, reapers, watchdogs) settle in
        microseconds; the one batch that can stall is ``jobs``, when a handler is
        wedged in an uncancellable C call (pm4py/DuckDB on a worker thread). Each
        job's offload children are SIGKILLed *before* this runs, so the only
        straggler left is a leaked thread we could never join anyway - drop it and
        let the process exit rather than pin shutdown on it."""
        pending = [t for t in tasks if t is not None]
        if not pending:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=_SHUTDOWN_DRAIN_GRACE_S,
            )
        except TimeoutError:
            still = sum(1 for t in pending if not t.done())
            log.warning("job_runtime.stop_drain_timeout", group=group, pending=still)

    @contextlib.asynccontextmanager
    async def lifespan(self):
        await self.start()
        try:
            yield self
        finally:
            await self.stop()

    def concurrency(self) -> int:
        """Current target worker count - reflects live changes, not just boot."""
        return self._target_concurrency

    def live_stats(self) -> dict[str, int]:
        """In-memory runtime snapshot for the admin dashboard.

        Cross-user counts (the asyncio queue is shared across all tenants), so
        this is admin-only by convention - the route gates it.
        """
        return {
            "concurrency": self._target_concurrency,
            "live_workers": self._live_worker_count(),
            "queue_depth": len(self._queue),
            "running": len(self._running_tasks),
            "paused_users": len(self._queue.paused),
        }

    def running_jobs(self) -> list[RunningJobInfo]:
        """Snapshot of currently-executing jobs (admin resource breakdown).

        Cross-user and in-memory - admin-only by convention, like `live_stats`.
        """
        return [
            RunningJobInfo(
                id=h.id,
                user_id=h.user_id,
                type=h.type,
                title=h.title,
                module_id=h.module_id,
                started_at=h.started_at,
            )
            for h in self._running_handles.values()
        ]

    def _live_worker_count(self) -> int:
        return sum(1 for w in self._workers if not w.done())

    async def set_concurrency(self, n: int) -> int:
        """Resize the worker pool live (Settings → General → Jobs, admin-only).

        Scale-up spawns workers immediately. Scale-down is graceful: an idle
        surplus worker retires at once, a busy one after it finishes its current
        job, so a resize never orphans a running job. The compute slots (§8.3) and
        the import workers keep their number. Returns the clamped value applied.
        """
        n = _clamp_workers(n)
        # Mutate the shared Settings singleton so the diagnostics blob reflects the
        # live value.
        self.settings.worker_concurrency = n
        self._target_concurrency = n
        if not self._running:
            return n
        self._workers = [w for w in self._workers if not w.done()]
        live = len(self._workers)
        if n > live:
            for _ in range(n - live):
                self._workers.append(asyncio.create_task(self._worker_loop()))
        else:
            self._queue.wake()
        log.info("job_runtime.concurrency_changed", workers=n, live_before=live)
        return n

    def is_paused(self, user_id: str) -> bool:
        return user_id in self._queue.paused

    def paused_user_ids(self) -> list[str]:
        """Snapshot of users whose queue is currently paused (admin monitoring)."""
        return sorted(self._queue.paused)

    async def pause_queue(self, user_id: str) -> None:
        if user_id in self._queue.paused:
            return
        self._queue.pause(user_id)
        # user_id scopes the event so only the pausing user's sessions flip to
        # "Paused" - other tenants' jobs (and dock badges) are unaffected.
        await self._ensure_bus().publish("job.queue.paused", {"user_id": user_id})
        log.info("job_runtime.queue_paused", user_id=user_id)

    async def resume_queue(self, user_id: str) -> None:
        if user_id not in self._queue.paused:
            return
        self._queue.resume(user_id)
        await self._ensure_bus().publish("job.queue.resumed", {"user_id": user_id})
        log.info("job_runtime.queue_resumed", user_id=user_id)

    async def submit(
        self,
        *,
        type_: str,
        user_id: str,
        title: str,
        payload: dict[str, Any],
        subtitle: str | None = None,
        module_id: str | None = None,
        priority: int = 0,
        parent_job_id: str | None = None,
        job_id: str | None = None,
    ) -> str:
        if type_ not in self._handlers:
            raise RuntimeError(f"No handler registered for job type: {type_}")
        job_id = job_id or uuid7_str()
        sm = get_sessionmaker()
        async with sm() as session:
            session.add(
                Job(
                    id=job_id,
                    user_id=user_id,
                    type=type_,
                    title=title,
                    subtitle=subtitle,
                    module_id=module_id,
                    payload_json=payload,
                    status="queued",
                    priority=priority,
                    parent_job_id=parent_job_id,
                )
            )
            await session.commit()

        await self._ensure_bus().publish(
            "job.queued",
            {
                "id": job_id,
                "user_id": user_id,
                "type": type_,
                "title": title,
                "subtitle": subtitle,
                "module_id": module_id,
                "priority": priority,
                "parent_job_id": parent_job_id,
            },
        )
        self._enqueue(job_id, user_id, type_, priority, payload)
        return job_id

    async def cancel(self, job_id: str) -> bool:
        """Mark a job cancelled. Returns True if it was queued or running.

        - If running: the cooperative `CancelToken` is set; the handler is
          expected to call `handle.raise_if_cancelled()` periodically (any
          progress tick polls it for free). The worker catches `JobCancelled`
          and updates the row + emits the event. For a subprocess module the
          token can't reach the worker, so we additionally run the two-phase
          soft→grace→hard cancel (see below).
        - If queued: it leaves the queue, the row is marked cancelled and the
          event emitted right away.
        """
        sm = get_sessionmaker()
        async with sm() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return False
            if job.status not in {"queued", "running"}:
                return False
            running = job.status == "running"
            owner_id = job.user_id
            module_id = job.module_id
            if not running:
                job.status = "cancelled"
                job.finished_at = _utcnow_naive()
                await self._unfinished(session, job.type, dict(job.payload_json), _CANCELLED)
                await session.commit()
                self._queue.remove(job_id)

        token = self._cancel_tokens.get(job_id)
        if token is not None:
            token.cancel()

        task = self._running_tasks.get(job_id)
        if task is not None:
            task.cancel()

        # An offloaded computation (`ctx.run_in_process`) is pure CPU in a separate
        # process: it ignores both the cooperative token and the asyncio
        # task-cancel above. Hard-kill its children so a reaper-fired timeout (or a
        # user cancel) actually stops the burn instead of orphaning the process to
        # run to natural completion long past its deadline.
        if running:
            self._kill_offload(job_id)

        # The token/task-cancel above only unwinds the host-side await for a
        # subprocess module - the worker keeps running. Two-phase stop: ask it to
        # wind down cooperatively now (soft), then escalate to kill+respawn after
        # a grace window if it's still running.
        if running and module_id:
            await self._begin_subprocess_cancel(job_id, module_id)

        if not running:
            await self._ensure_bus().publish(
                "job.cancelled",
                {"id": job_id, "user_id": owner_id, "reason": "queued"},
            )
        return True

    async def kill(self, job_id: str) -> bool:
        """Hard-stop a job *now*, skipping the cooperative grace window.

        The nuclear option behind the admin Jobs "Kill" button for a job that
        won't respond to a normal cancel: run the usual `cancel()` (mark the row,
        flip the token, cancel the task, SIGKILL offload children, soft-signal a
        subprocess worker), then immediately escalate - SIGKILL the job's whole
        process tree via the supervisor and, for a subprocess-module job, fire the
        hard kill+respawn at once instead of waiting out the grace.
        """
        sm = get_sessionmaker()
        async with sm() as session:
            job = await session.get(Job, job_id)
            if job is None or job.status not in {"queued", "running"}:
                return False
            module_id = job.module_id
            running = job.status == "running"

        await self.cancel(job_id)
        # Escalate immediately rather than via the grace watchdog.
        get_child_supervisor().kill_job(job_id)
        if running and module_id and self._subprocess_hard_canceller is not None:
            try:
                await self._subprocess_hard_canceller(job_id, module_id)
            except Exception:
                logging.exception("hard-kill hook failed for job %s", job_id)
        return True

    async def _begin_subprocess_cancel(self, job_id: str, module_id: str) -> None:
        """Soft-cancel a running subprocess job, then arm the grace watchdog.

        The soft hook only flags the worker (its next ctx RPC raises) and returns
        immediately, so cancel() stays responsive. If neither hook is wired (a
        plain in-process module - no bridge) this is a no-op: such jobs stop on
        the cooperative token alone.
        """
        soft = self._subprocess_soft_canceller
        if soft is not None:
            try:
                await soft(job_id, module_id)
            except Exception:
                logging.exception("subprocess soft-cancel hook failed for job %s", job_id)
        # Arm the escalation watchdog only if a hard hook exists and one isn't
        # already running for this job. The watchdog sleeps off the event loop in
        # its own task - it never blocks cancel() or the worker pool.
        if self._subprocess_hard_canceller is not None and job_id not in self._escalation_tasks:
            self._escalation_tasks[job_id] = asyncio.create_task(
                self._escalate_subprocess_cancel(job_id, module_id)
            )

    async def _escalate_subprocess_cancel(self, job_id: str, module_id: str) -> None:
        """Wait out the grace window, then hard-kill the worker iff still running.

        A worker that wound down cooperatively (its handler task left
        `_running_tasks` and `_run_one` cancelled this watchdog in its finally)
        is never hard-killed. One that ignored the soft signal - a native job
        with no poll point - gets the SIGKILL+respawn it would have gotten before
        this two-phase change, just delayed by the grace.
        """
        grace = self.settings.subprocess_cancel_grace_seconds
        try:
            await asyncio.sleep(grace)
        except asyncio.CancelledError:
            return
        # Still running after grace → escalate. (If it finished, `_run_one` has
        # already popped the task and cancelled this watchdog.)
        if job_id not in self._running_tasks:
            return
        hard = self._subprocess_hard_canceller
        if hard is None:
            return
        try:
            await hard(job_id, module_id)
        except Exception:
            logging.exception("subprocess hard-cancel hook failed for job %s", job_id)
        finally:
            self._escalation_tasks.pop(job_id, None)

    async def _reap_after_timeout(self, job_id: str, timeout: float) -> None:
        """Wall-clock backstop for one running job.

        A handler still running after `timeout` seconds is force-stopped via the
        normal `cancel()` path (cooperative token + asyncio task-cancel + the
        subprocess two-phase soft->hard kill), then recorded as a timeout failure
        by `_run_one`. This is what stops a wedged job from holding its worker slot
        forever - the slot leak behind cross-user job starvation. Cancelled by
        `_run_one`'s finally the instant the job ends, so a job that finishes
        within budget is never reaped.
        """
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            return
        # Lost the race with normal completion - the finally already pulled it.
        if job_id not in self._running_tasks:
            return
        self._timed_out.add(job_id)
        log.warning("job_runtime.job_timed_out", job_id=job_id, timeout_seconds=timeout)
        await self.cancel(job_id)

    async def cancel_for_logs(self, log_ids: list[str]) -> int:
        """Cancel every queued/running job whose payload references one of `log_ids`.

        Jobs don't carry an indexed `log_id` column - the affiliation lives in
        `payload_json["log_id"]`. We pull all active jobs and filter in Python,
        which is fine because the active set is small (bounded by the worker
        pool + queue depth, not history).
        """
        if not log_ids:
            return 0
        wanted = set(log_ids)
        sm = get_sessionmaker()
        async with sm() as session:
            rows = (
                await session.execute(
                    select(Job.id, Job.payload_json).where(Job.status.in_(("queued", "running")))
                )
            ).all()

        cancelled = 0
        for job_id, payload in rows:
            if (
                isinstance(payload, dict)
                and payload.get("log_id") in wanted
                and await self.cancel(job_id)
            ):
                cancelled += 1
        return cancelled

    async def cancel_all(self) -> int:
        """Cancel every queued and running job. Returns the count cancelled.

        Issues per-job `cancel()` calls so the existing path (DB row flip,
        token signal, asyncio task cancel, `job.cancelled` event) runs for
        each one - keeps the UI in sync without a separate broadcast.
        """
        sm = get_sessionmaker()
        async with sm() as session:
            rows = (
                (await session.execute(select(Job.id).where(Job.status.in_(("queued", "running")))))
                .scalars()
                .all()
            )

        cancelled = 0
        for job_id in rows:
            if await self.cancel(job_id):
                cancelled += 1
        return cancelled

    async def cancel_for_user(self, user_id: str) -> int:
        """Cancel every queued/running job owned by *user_id* and drop any
        parked queue state for them. Returns the count cancelled.

        Used by the admin user-deletion flow: workers must stop before the
        user's on-disk data is removed (the ordering `cancel_for_logs` relies
        on). `Job.user_id` is a real indexed column, so unlike `cancel_for_logs`
        this filters in SQL.
        """
        sm = get_sessionmaker()
        async with sm() as session:
            rows = (
                (
                    await session.execute(
                        select(Job.id).where(
                            Job.user_id == user_id,
                            Job.status.in_(("queued", "running")),
                        )
                    )
                )
                .scalars()
                .all()
            )

        cancelled = 0
        for job_id in rows:
            if await self.cancel(job_id):
                cancelled += 1
        # A re-created account (same sub) must not inherit the deleted one's pause.
        self._queue.resume(user_id)
        return cancelled

    async def retry(self, job_id: str) -> str | None:
        """Re-enqueue a failed job with the same payload. Returns the new job id."""
        sm = get_sessionmaker()
        async with sm() as session:
            job = await session.get(Job, job_id)
            if job is None or job.status != "failed":
                return None
            new_id = await self.submit(
                type_=job.type,
                user_id=job.user_id,
                title=job.title,
                subtitle=job.subtitle,
                module_id=job.module_id,
                payload=dict(job.payload_json),
                priority=job.priority,
                parent_job_id=job.parent_job_id,
            )
        return new_id

    async def _worker_loop(self) -> None:
        me = asyncio.current_task()
        while self._running:
            # Graceful scale-down (`set_concurrency`): the surplus retires between jobs.
            if self._live_worker_count() > self._target_concurrency:
                self._workers = [w for w in self._workers if w is not me]
                return
            await self._work("general")

    async def _import_loop(self) -> None:
        while self._running:
            await self._work("import")

    async def _work(self, lane: Lane) -> None:
        """Run the next job of *lane*, or wait until the queue changes."""
        max_big = max(1, self._target_concurrency - 1) if lane == "general" else 1
        job = self._queue.take(lane, max_big)
        if job is None:
            await self._queue.changed()
            return
        try:
            await self._run_one(job.id, get_sessionmaker())
        except Exception as exc:
            log.exception("job_runtime.unexpected_error", job_id=job.id, error=str(exc))
        finally:
            self._queue.done(job)

    async def _once_database_answers[T](self, job_id: str, step: Callable[[], Awaitable[T]]) -> T:
        """Run a database step of a job; while the database is away, wait for it.

        The queue lives in memory: a job dropped here stays "queued" or "running" for
        its owner until the next restart. *step* must be safe to run again.
        """
        delay = 1.0
        while True:
            try:
                return await step()
            except Exception as exc:
                if not (is_database_away(exc) or isinstance(exc, OSError)):
                    raise
                log.warning("job_runtime.waiting_for_database", job_id=job_id, error=str(exc))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)

    async def _begin(self, job_id: str, sm: async_sessionmaker[AsyncSession]) -> Job | None:
        """Mark a queued job running. None when there is nothing to run."""
        bus = self._ensure_bus()
        async with sm() as session:
            job = await session.get(Job, job_id)
            if job is None:
                log.warning("job_runtime.missing_job", job_id=job_id)
                return None
            if job.status == "cancelled":
                # Cancelled while queued - already handled in `cancel()`.
                return None
            handler = self._handlers.get(job.type)
            if handler is None:
                job.status = "failed"
                job.error = f"No handler registered for type {job.type!r}"
                job.finished_at = _utcnow_naive()
                await session.commit()
                await bus.publish(
                    "job.failed",
                    {
                        "id": job.id,
                        "user_id": job.user_id,
                        "type": job.type,
                        "error": job.error,
                    },
                )
                return None
            job.status = "running"
            job.started_at = _utcnow_naive()
            await session.commit()
            return job

    async def _end(self, handle: JobHandle, status: str, error: str | None = None) -> None:
        """Record how a job ended, and settle what it was for if it did not complete."""
        finished_at = _utcnow_naive()

        async def write() -> None:
            async with handle.sessionmaker() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == handle.id)
                    .values(status=status, error=error, finished_at=finished_at)
                )
                if status != "completed":
                    await self._unfinished(
                        session, handle.type, handle.payload, error or _CANCELLED
                    )
                await session.commit()

        await self._once_database_answers(handle.id, write)

    async def _run_one(self, job_id: str, sm: async_sessionmaker[AsyncSession]) -> None:
        bus = self._ensure_bus()
        job = await self._once_database_answers(job_id, lambda: self._begin(job_id, sm))
        if job is None:
            return

        handle_payload = dict(job.payload_json)
        handle_title = job.title
        handle_subtitle = job.subtitle
        handle_module_id = job.module_id
        handle_type = job.type
        handle_user_id = job.user_id

        token = CancelToken()
        self._cancel_tokens[job_id] = token

        await bus.publish(
            "job.started",
            {
                "id": job_id,
                "user_id": handle_user_id,
                "type": handle_type,
                "title": handle_title,
                "module_id": handle_module_id,
            },
        )

        handle = JobHandle(
            id=job_id,
            user_id=handle_user_id,
            type=handle_type,
            title=handle_title,
            subtitle=handle_subtitle,
            module_id=handle_module_id,
            payload=handle_payload,
            sessionmaker=sm,
            settings=self.settings,
            bus=bus,
            cancel_token=token,
            started_at=time.monotonic(),
            run_import_child=self.run_import_child,
        )

        # Stamp the owning job/user onto the context *before* the handler task is
        # created so the task (and any `ctx.run_in_process` it awaits) inherits
        # them - that's how `run_offloaded` knows which job to register the killable
        # child under and which user's offload cap to charge.
        _CURRENT_JOB.set(job_id)
        _CURRENT_USER.set(handle_user_id)
        self._running_by_user[handle_user_id] += 1
        handler_task = asyncio.create_task(self._handlers[handle_type](handle))
        self._running_tasks[job_id] = handler_task
        self._running_handles[job_id] = handle
        timeout = self.settings.job_execution_timeout_seconds
        if timeout and timeout > 0:
            self._timeout_tasks[job_id] = asyncio.create_task(
                self._reap_after_timeout(job_id, float(timeout))
            )
        try:
            await handler_task
        except _COOPERATIVE_CANCEL_EXC as exc:
            # A genuine task-cancel with no cooperative token set is a shutdown
            # signal (stop() cancels every running task) - propagate it so the
            # worker exits cleanly. JobCancelled / SDK Cancelled, by contrast,
            # only ever mean "this job was cancelled", so they always record the
            # cancelled outcome even if the token flip hasn't been observed yet.
            if isinstance(exc, asyncio.CancelledError) and not token.cancelled:
                handler_task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await handler_task
                raise
            # A reaper-fired timeout reuses this cooperative-cancel path (the reaper
            # calls `cancel()`), but it's an operator-relevant failure, not a user
            # cancel - record it as failed-timeout so it surfaces in the jobs UI.
            if job_id in self._timed_out:
                error = (
                    f"Job exceeded the {self.settings.job_execution_timeout_seconds}s "
                    "execution timeout and was stopped."
                )
                await self._end(handle, "failed", error)
                await bus.publish(
                    "job.failed",
                    {
                        "id": job_id,
                        "user_id": handle_user_id,
                        "type": handle_type,
                        "error": error,
                    },
                )
                return
            await self._end(handle, "cancelled")
            await bus.publish(
                "job.cancelled",
                {"id": job_id, "user_id": handle_user_id, "reason": "running"},
            )
            return
        except Exception as exc:
            logging.exception("Job handler failed for %s", job_id)
            error = _DATABASE_LOST if is_database_away(exc) else storage_trouble(exc) or str(exc)
            await self._end(handle, "failed", error)
            await bus.publish(
                "job.failed",
                {
                    "id": job_id,
                    "user_id": handle_user_id,
                    "type": handle_type,
                    "error": error,
                },
            )
            return
        finally:
            self._running_tasks.pop(job_id, None)
            self._running_handles.pop(job_id, None)
            self._cancel_tokens.pop(job_id, None)
            self._timed_out.discard(job_id)
            remaining = self._running_by_user.get(handle_user_id, 0) - 1
            if remaining > 0:
                self._running_by_user[handle_user_id] = remaining
            else:
                self._running_by_user.pop(handle_user_id, None)
            # Any offload child still registered here leaked past its handler
            # (handler raised/was cancelled mid-offload before `_spawn_offload`'s
            # own finally ran). Kill + forget so a stuck process can't outlive its
            # job and keep burning a core / holding a slot.
            get_child_supervisor().kill_job(job_id)
            # The job ended (any outcome) - stop its wall-clock reaper so a job that
            # finished within budget is never reaped after the fact.
            reaper = self._timeout_tasks.pop(job_id, None)
            if reaper is not None:
                reaper.cancel()
            # The job ended (any outcome) - cancel its grace watchdog so a
            # cooperatively-cancelled (or just-completed) subprocess worker is
            # never hard-killed after the fact, and a reused worker isn't poisoned.
            escalation = self._escalation_tasks.pop(job_id, None)
            if escalation is not None:
                escalation.cancel()

        await self._end(handle, "completed")

        await bus.publish(
            "job.completed",
            {
                "id": job_id,
                "user_id": handle_user_id,
                "type": handle_type,
                "module_id": handle_module_id,
            },
        )


_runtime: JobRuntime | None = None


def set_job_runtime(rt: JobRuntime | None) -> None:
    global _runtime
    _runtime = rt


def get_job_runtime() -> JobRuntime:
    if _runtime is None:
        raise RuntimeError("Job runtime is not initialised - startup did not run.")
    return _runtime
