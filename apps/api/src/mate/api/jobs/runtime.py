"""Job runtime on the DB claim queue (02-jobs, step J3).

- Jobs are ``jobs`` rows (UUID v7 ids). ``submit`` inserts a ``queued`` row on
  any process; claiming processes (``MATE_ROLE`` ``worker`` or ``all``) take
  rows with ``jobs.queue.claim_one`` (Postgres ``FOR UPDATE SKIP LOCKED``,
  SQLite one writer) into ``worker_concurrency`` claim slots. An ``api``
  process never claims. ``all`` (lite, compose, VM, tests) does both in one
  process, which is today's single-process behaviour.
- A claim makes this process the owner of one *attempt* of the row (lease on
  the DB clock, extended by the heartbeat). Every owner write - progress and
  terminal status - is fenced on ``worker_id`` + ``attempt``, so a row another
  process took over is never overwritten.
- Wake-ups: ``mate_jobs_ready`` NOTIFY (Postgres, via the shared
  ``PgListener``) and an in-process event, with a jittered poll as the
  fallback for both.
- Lifecycle events on the platform ``EventBus`` (``job.queued``,
  ``job.started``, ``job.progress``, ``job.completed``, ``job.failed``,
  ``job.cancelled``, ``job.queue.paused``, ``job.queue.resumed``), each with
  ``user_id``. Published by the process that made the transition.
- Cancel: a queued row is cancelled in one statement from any process; a
  running one is flagged on its row and stopped by its owner (at once when
  that is this process, else from the owner's next heartbeat).
- Per-user pause lives in ``job_queue_pauses`` (the claim skips paused users);
  running jobs of a paused user finish.
- Progress is throttled to the DB (every ``progress_persist_every`` ticks,
  best-effort: a DB error never fails the job), but every call broadcasts on
  the bus.
- Retry: re-enqueue with the same payload but a fresh job id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import signal
import sys
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mate.api.config import Settings, get_settings
from mate.api.db.dialect import is_postgres, require_sqlite_returning
from mate.api.db.engine import get_sessionmaker
from mate.api.db.ha_ids import Channel
from mate.api.db.listen import PgListener
from mate.api.db.models import EventLog, Job, SystemSetting
from mate.api.db.resilience import with_db_retry
from mate.api.events import EventBus, Scope, get_event_bus
from mate.api.instance import instance_id, pod_name
from mate.api.jobs import admission, queue
from mate.api.jobs.queue import CancelMode, ClaimedJob
from mate.api.jobs.supervisor import ChildHandle, get_child_supervisor
from mate.api.storage.config import is_s3
from mate.api.uuid7 import uuid7_str
from mate.sdk import Cancelled as SdkCancelled

log = structlog.get_logger(__name__)


# Set in `_run_one` before the handler task is created, so the handler's context -
# and any `ctx.run_in_process` it awaits, which runs in the same task - carries the
# owning job/user. `run_offloaded` reads them to register the spawned child for
# hard-kill and to enforce the per-user offload cap. None for offloads triggered
# outside a job (direct platform callers).
_CURRENT_JOB: ContextVar[str | None] = ContextVar("ff_current_job", default=None)
_CURRENT_USER: ContextVar[str | None] = ContextVar("ff_current_user", default=None)


class _OffloadKilledError(RuntimeError):
    """Raised host-side when an offload child exits without returning a result -
    a SIGKILL from the reaper/cancel path, or a native crash."""


def _recv_offload(conn: Any) -> tuple[bool, Any]:
    """Block (in a worker thread) until the offload child returns or its pipe
    closes. A clean run yields the child's ``(ok, value)``; a SIGKILL (from the
    reaper/cancel path) or a native crash closes the child's write end →
    ``EOFError`` here → `_OffloadKilledError`. No ``waitpid``/``is_alive`` polling, so
    this never races the host-side ``proc.join()`` on the same process object."""
    try:
        return conn.recv()
    except EOFError as exc:
        raise _OffloadKilledError("offload process exited without returning a result") from exc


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

# Roles that claim and run jobs (02-jobs §3.1). `api` only submits and observes.
CLAIMING_ROLES = frozenset({"worker", "all"})

# `/health/live` fails when the heartbeat/claim loop of a claiming process has not
# ticked for this long (00-overview §4.4).
LOOP_STALL_S = 120.0

# A job given back because its run scope is busy on this pod is due again after
# this long (`run_after`). This pod's claim skips it while the scope stays busy and
# claims it as soon as the scope frees (`jobs.admission` wake-up); the delay only
# bounds a give-back loop and lets other pods take it meanwhile.
SCOPE_BUSY_RETRY_S = 1.0

# Bound on deleting this worker's `job_workers` row at shutdown.
_DEREGISTER_TIMEOUT_S = 2.0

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
    sessionmaker: async_sessionmaker[Any]
    settings: Settings
    bus: EventBus
    cancel_token: CancelToken
    started_at: float
    # The claim this handle runs under (02-jobs §3.4): every write on the row is
    # fenced on it. `worker_id` None: a handle built outside a claim (tests).
    attempt: int = 0
    worker_id: str | None = None
    _last_persist_count: int = 0
    # The cancel mode this process already applied to the job (None, "cancel", "kill").
    cancel_applied: str | None = None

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
        values = {
            "progress_current": current,
            "progress_total": total,
            "stage": stage,
            "message": message,
            "rate": rate,
            "eta_seconds": eta,
        }
        # Best-effort (02-jobs §3.9): the bus tick above already reached the UI, and
        # a failover must not fail a long job over a progress row.
        try:
            async with self.sessionmaker() as session:
                if self.worker_id is None:
                    await session.execute(update(Job).where(Job.id == self.id).values(**values))
                else:
                    await queue.fenced_update(
                        session,
                        job_id=self.id,
                        worker_id=self.worker_id,
                        attempt=self.attempt,
                        **values,
                    )
                await session.commit()
        except Exception as exc:
            log.warning("job_runtime.progress_persist_failed", job_id=self.id, error=str(exc))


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
    """Submits jobs to the DB queue and, in a claiming role, claims and runs them.

    Handlers register by `type`; a process only claims types it has a handler for.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        bus: EventBus | None = None,
        *,
        listener: PgListener | None = None,
        worker_id: str | None = None,
        sessionmaker: async_sessionmaker[Any] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._bus = bus
        # The process-wide LISTEN connection (Postgres with the postgres bus), for
        # `mate_jobs_ready` wake-ups; None: in-process wake-ups + the poll only.
        self._listener = listener
        # `job_workers.id` / `jobs.worker_id` of this process. Tests running two
        # runtimes in one process pass distinct ids.
        self._worker_id_override = worker_id
        self._sessionmaker_override = sessionmaker
        self._handlers: dict[str, JobHandler] = {}
        # Claim slots by index; slot k exits once k >= the target concurrency.
        self._slots: dict[int, asyncio.Task[None]] = {}
        self._target_concurrency = _clamp_workers(self.settings.worker_concurrency)
        self._running = False
        self._claiming = False
        # Set (and replaced) on every wake-up: a slot captures the current event
        # before it claims, so a submit between its empty claim and its wait is
        # never missed.
        self._wake = asyncio.Event()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._listen_task: asyncio.Task[None] | None = None
        self._last_loop_tick = time.monotonic()
        # Cached from the DB (own writes at once, others' on the heartbeat) for the
        # synchronous admin reads; the claim itself always reads the table.
        self._paused_cache: set[str] = set()
        # Rows the boot sweep settled, until `announce_boot_sweep` publishes them.
        self._boot_swept: queue.SweepResult | None = None
        self._boot_sweep_done = False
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
        # them through one controller; the two semaphores bound total and per-user
        # concurrency (built lazily on the running loop). `_running_by_user`
        # mirrors live jobs/tenant.
        self._global_offload_sem: asyncio.Semaphore | None = None
        self._user_offload_sems: dict[str, asyncio.Semaphore] = {}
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

    def _ensure_global_offload_sem(self) -> asyncio.Semaphore:
        if self._global_offload_sem is None:
            self._global_offload_sem = asyncio.Semaphore(self._offload_limits()[0])
        return self._global_offload_sem

    def _ensure_user_offload_sem(self, user_id: str) -> asyncio.Semaphore:
        sem = self._user_offload_sems.get(user_id)
        if sem is None:
            sem = asyncio.Semaphore(self._offload_limits()[1])
            self._user_offload_sems[user_id] = sem
        return sem

    @contextlib.asynccontextmanager
    async def _offload_slot(self, user_id: str | None) -> AsyncGenerator[None, None]:
        """Admit one offload: take the per-user permit first (fairness gate), then
        a global permit (hard pool cap). Released in reverse on exit."""
        user_sem = self._ensure_user_offload_sem(user_id) if user_id else None
        if user_sem is not None:
            await user_sem.acquire()
        glob = self._ensure_global_offload_sem()
        try:
            await glob.acquire()
        except BaseException:
            if user_sem is not None:
                user_sem.release()
            raise
        try:
            yield
        finally:
            glob.release()
            if user_sem is not None:
                user_sem.release()

    @contextlib.asynccontextmanager
    async def offload_slot(self) -> AsyncGenerator[None, None]:
        """Admit one heavy child process of the current job under the same global
        + per-user caps as `run_offloaded`. `execution: worker` jobs (JobWorker:
        cv4cdd's TensorFlow at ~2.4 GB each) take it too: without it they were
        bounded only by the job slots, and a multi-account warm-up ran enough of
        them at once to OOM-kill them in the 8 GB api container (Nov 2026)."""
        async with self._offload_slot(_CURRENT_USER.get()):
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
        Concurrency is bounded by a global + per-user semaphore. The cost is a cold
        module import per call - acceptable for the once-per-job mining offloads
        this is built for.
        """
        job_id = _CURRENT_JOB.get()
        user_id = _CURRENT_USER.get()
        async with self._offload_slot(user_id):
            return await self._spawn_offload(job_id, offload, fn, args, kwargs)

    async def _spawn_offload(
        self,
        job_id: str | None,
        offload: tuple[str, str, str] | None,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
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
        recv_task = asyncio.create_task(asyncio.to_thread(_recv_offload, recv_conn))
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

    def register(self, type_: str, handler: JobHandler, *, replace: bool = False) -> None:
        """Bind *handler* to *type_*.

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

    # ------------------------------------------------------------- identity

    @property
    def claims(self) -> bool:
        """Whether this process claims and runs jobs (``worker`` / ``all``)."""
        return self.settings.role in CLAIMING_ROLES

    @property
    def worker_id(self) -> str | None:
        """This process's ``job_workers.id``; None for role ``api`` (it never owns a job)."""
        if not self.claims:
            return None
        return self._worker_id_override or instance_id()

    @property
    def claiming(self) -> bool:
        """True while claim slots run (readiness of a claiming process)."""
        return self._claiming

    def _sm(self) -> async_sessionmaker[Any]:
        return self._sessionmaker_override or get_sessionmaker()

    def _single_process(self) -> bool:
        """SQLite + ``all``: the one process using this database (02-jobs §6), so a
        worker row other than ours belongs to an earlier boot of this process."""
        if self.settings.role != "all":
            return False
        bind = self._sm().kw.get("bind")
        return bind is not None and not is_postgres(bind)

    # ------------------------------------------------------------ lifecycle

    async def start(self, *, claim: bool = True) -> None:
        """Start the runtime.

        Every role loads the pause cache. A claiming role also registers its
        ``job_workers`` row (retiring its pod's earlier one on role ``all``) and
        starts the heartbeat; unless ``claim=False`` it then runs the boot sweep and
        the claim slots (``start_claiming``).
        The lifespan passes ``claim=False``: it runs ``sweep_at_boot`` once the
        module-processing loop is subscribed, so nothing the sweep commits can be
        left unsettled by a startup that aborts before that loop exists.
        """
        if self._running:
            return
        # Resolve the bus now: the lifespan always passes one, and a runtime built
        # without one (and with no global bus) must fail here, every time - not on
        # the first swept row it happens to announce, which depends on what an
        # earlier process left in the database.
        self._ensure_bus()
        self._running = True
        self._target_concurrency = _clamp_workers(self.settings.worker_concurrency)
        await self._refresh_paused_cache()
        if self.claims:
            if not is_postgres(self._sm().kw["bind"]):
                require_sqlite_returning()
            await with_db_retry(self._register_worker, op="jobs.register_worker")
            if self.settings.role == "all":
                await with_db_retry(self._retire_pod_predecessors, op="jobs.retire_pod")
            self._last_loop_tick = time.monotonic()
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name="jobs-heartbeat"
            )
        log.info("job_runtime.started", role=self.settings.role, worker_id=self.worker_id)
        if claim:
            await self.start_claiming()

    async def sweep_at_boot(self) -> queue.SweepResult:
        """Settle the rows dead owners left ``running`` (``jobs.queue.sweep_dead_owners``;
        live owners' jobs are never touched). Once per runtime; empty for role ``api``.

        Their ``job.*`` events are held until ``announce_boot_sweep`` so the boot
        reconcile sees the swept rows before their events settle the runs. The
        caller settles the terminal ones itself if it cannot get that far
        (``main.lifespan``): rows the sweep made terminal are invisible to every
        later sweep, so their runs would otherwise stay in flight.
        """
        if not self._running or not self.claims or self._boot_sweep_done:
            return queue.SweepResult([], [], [])
        self._boot_sweep_done = True
        self._boot_swept = await self._sweep(publish=False)
        return self._boot_swept

    async def announce_boot_sweep(self) -> None:
        """Publish the ``job.*`` events of the rows ``sweep_at_boot`` settled (once)."""
        swept, self._boot_swept = self._boot_swept, None
        if swept:
            await self._announce_swept(swept)

    async def start_claiming(self) -> None:
        """Start the claim slots (no-op for role ``api`` or when already claiming),
        after the boot sweep and its announcement if the caller has not run them."""
        if not self._running or not self.claims or self._claiming:
            return
        await self.sweep_at_boot()
        await self.announce_boot_sweep()
        self._claiming = True
        # A run scope freed on this pod may unblock a job the claim skipped.
        admission.add_free_listener(self._notify_local)
        self._spawn_slots()
        if self._listener is not None and self._listen_task is None:
            self._listener.on_reconnect(self._on_listener_reconnect)
            self._listen_task = asyncio.create_task(self._listen_ready(), name="jobs-listen")
        self._notify_local()
        log.info("job_runtime.claiming", slots=self._target_concurrency)

    def stop_claiming(self) -> None:
        """Claim nothing new; running jobs carry on until ``stop()`` (shutdown start)."""
        if not self._claiming:
            return
        self._claiming = False
        self._notify_local()

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._claiming = False
        admission.remove_free_listener(self._notify_local)
        self._notify_local()
        background = [t for t in (self._heartbeat_task, self._listen_task) if t is not None]
        for t in background:
            t.cancel()
        await self._drain_tasks("background", background)
        self._heartbeat_task = None
        self._listen_task = None
        slots = list(self._slots.values())
        for s in slots:
            s.cancel()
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
        await self._drain_tasks("slots", slots)
        self._slots.clear()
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
        self._running_handles.clear()
        self._global_offload_sem = None
        self._user_offload_sems.clear()
        self._running_by_user.clear()
        # Last: this worker's row goes, so the jobs it was running (stopped above,
        # their rows still `running`) are settled by the next claiming boot.
        if self.claims:
            await self._deregister_worker()
        log.info("job_runtime.stopped")

    async def _drain_tasks(self, group: str, tasks: Iterable[asyncio.Task[Any] | None]) -> None:
        """Await a batch of just-cancelled tasks, time-boxed so teardown can never
        hang. Pure-asyncio tasks (slots, reapers, watchdogs) settle in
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

    # --------------------------------------------------------- worker row

    def _running_snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "id": h.id,
                "user_id": h.user_id,
                "type": h.type,
                "module_id": h.module_id,
                "attempt": h.attempt,
            }
            for h in self._running_handles.values()
        ]

    async def _upsert_worker(self, session: Any) -> None:
        worker_id = self.worker_id
        assert worker_id is not None
        await queue.upsert_worker(
            session,
            worker_id=worker_id,
            pod=pod_name(),
            role=self.settings.role,
            version=self.settings.mate_build_sha,
            concurrency=self._target_concurrency,
            offload_slots=self._offload_limits()[0],
            draining=False,
            job_types=list(self._handlers),
            running=self._running_snapshot(),
        )

    async def _register_worker(self) -> None:
        async with self._sm()() as session:
            await self._upsert_worker(session)
            await session.commit()

    async def _deregister_worker(self) -> None:
        worker_id = self.worker_id
        assert worker_id is not None

        async def _delete() -> None:
            async with self._sm()() as session:
                await queue.delete_worker(session, worker_id)
                await session.commit()

        try:
            await asyncio.wait_for(_delete(), timeout=_DEREGISTER_TIMEOUT_S)
        except Exception as exc:
            # The row then ages out: the next sweep treats it as dead after the TTL.
            log.warning("job_runtime.deregister_failed", error=str(exc))

    async def _retire_pod_predecessors(self) -> None:
        """``MATE_ROLE=all`` is the only claimer of its pod (02-jobs §6): every other
        worker row of this pod is an earlier boot that died without deregistering
        (OOM, crash, SIGKILL after the stop timeout). Drop those rows so the sweep
        below settles their jobs now, not a lease TTL later."""
        worker_id = self.worker_id
        assert worker_id is not None
        async with self._sm()() as session:
            retired = await queue.retire_pod_predecessors(
                session, worker_id=worker_id, pod=pod_name()
            )
            await session.commit()
        if retired:
            log.info("job_runtime.pod_predecessors_retired", worker_ids=retired)

    def _sweep_ttl(self) -> float:
        return 0.0 if self._single_process() else float(self.settings.job_lease_ttl_seconds)

    async def sweep_dead_owners(self) -> queue.SweepResult:
        """Settle ``running`` rows whose owner is gone and announce them.

        The periodic ``jobs.dead_owner_sweep`` tick (one pod per interval) runs this
        on claiming roles, so a worker that died without deregistering has its jobs
        requeued / failed / cancelled once its heartbeat is a lease TTL old, and the
        ``job.*`` events settle their module runs (``_module_processing_loop``).
        """
        return await self._sweep(publish=True)

    async def _sweep(self, *, publish: bool) -> queue.SweepResult:
        """See ``queue.sweep_dead_owners``. On SQLite + ``all`` every other worker
        row is an earlier boot of this process (02-jobs §6), so its rows are settled
        at once; elsewhere an owner counts as gone once its heartbeat is a lease TTL
        old or its row was deleted (shutdown, or a same-pod successor's boot)."""
        worker_id = self.worker_id
        assert worker_id is not None
        ttl = self._sweep_ttl()

        async def _run() -> queue.SweepResult:
            async with self._sm()() as session:
                result = await queue.sweep_dead_owners(
                    session,
                    worker_id=worker_id,
                    ttl_s=ttl,
                    legacy_precompute_max_attempts=self.settings.job_precompute_max_attempts,
                )
                await session.commit()
                return result

        result = await with_db_retry(_run, op="jobs.sweep_dead_owners")
        if result:
            log.info(
                "job_runtime.orphans_reconciled",
                requeued=len(result.requeued),
                failed=len(result.failed),
                cancelled=len(result.cancelled),
            )
        if result.requeued:
            await self._notify_ready()
        if publish and result:
            await self._announce_swept(result)
        return result

    async def _announce_swept(self, result: queue.SweepResult) -> None:
        """The ``job.*`` event of each swept row, as its dead owner would have sent
        it: the jobs drawer updates, and the terminal ones settle their module runs
        on this process (LOCAL ``_module_processing_loop``)."""
        bus = self._ensure_bus()
        for j in result.requeued:
            await bus.publish(
                "job.queued",
                {
                    "id": j.id,
                    "user_id": j.user_id,
                    "type": j.type,
                    "module_id": j.module_id,
                    "attempt": j.attempt,
                    "requeued": True,
                },
            )
        for j in result.failed:
            await bus.publish(
                "job.failed",
                {
                    "id": j.id,
                    "user_id": j.user_id,
                    "type": j.type,
                    "error": queue.WORKER_LOST_ERROR,
                },
            )
        for j in result.cancelled:
            await bus.publish(
                "job.cancelled", {"id": j.id, "user_id": j.user_id, "reason": "worker_lost"}
            )

    async def other_live_workers(self) -> int:
        """Claiming processes other than this one with a fresh heartbeat."""
        worker_id = self.worker_id or ""
        if self._single_process():
            return 0
        async with self._sm()() as session:
            return await queue.other_live_workers(
                session, worker_id=worker_id, ttl_s=float(self.settings.job_lease_ttl_seconds)
            )

    # ------------------------------------------------------------ heartbeat

    def loop_alive(self, max_age_s: float = LOOP_STALL_S) -> bool:
        """Liveness: the heartbeat loop of a claiming process ticked recently.

        Ticks count whether or not the database answered: a failover must not
        restart every worker (it only stops leases from being extended)."""
        if not self.claims or not self._running:
            return True
        task = self._heartbeat_task
        if task is None or task.done():
            return False
        return time.monotonic() - self._last_loop_tick < max_age_s

    async def _heartbeat_loop(self) -> None:
        interval = float(self.settings.job_heartbeat_seconds)
        while self._running:
            self._last_loop_tick = time.monotonic()
            try:
                await self._heartbeat_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("job_runtime.heartbeat_failed", error=str(exc))
            await asyncio.sleep(interval * random.uniform(0.9, 1.1))

    async def _heartbeat_once(self) -> None:
        """Extend this worker's leases, refresh its row and the admin caches, and
        apply cancel requests other processes left on its running jobs."""
        worker_id = self.worker_id
        assert worker_id is not None
        local = {jid: h.attempt for jid, h in self._running_handles.items()}
        async with self._sm()() as session:
            owned = await queue.heartbeat(
                session,
                worker_id=worker_id,
                local=local,
                ttl_s=float(self.settings.job_lease_ttl_seconds),
            )
            await self._upsert_worker(session)
            paused = await queue.paused_users(session)
            await session.commit()
        self._paused_cache = paused
        for job_id, row in owned.items():
            if row.cancel_requested_at is None:
                continue
            handle = self._running_handles.get(job_id)
            if handle is None or handle.attempt != row.attempt:
                continue
            mode: CancelMode = "kill" if row.cancel_mode == "kill" else "cancel"
            await self._apply_cancel_local(job_id, mode, handle.module_id)
        lost = [jid for jid in local if jid not in owned and jid in self._running_handles]
        if lost:
            # Lease expiry and fencing on lost ownership arrive with the reaper (J4).
            log.warning("job_runtime.heartbeat_ownership_lost", job_ids=lost)

    # ------------------------------------------------------------- wake-ups

    def _notify_local(self) -> None:
        wake, self._wake = self._wake, asyncio.Event()
        wake.set()

    async def _notify_ready(self) -> None:
        """Wake this process's slots and, on Postgres, every other worker's."""
        self._notify_local()
        try:
            async with self._sm()() as session:
                await queue.notify(session, Channel.JOBS_READY)
                await session.commit()
        except Exception as exc:  # the poll covers a lost wake-up
            log.warning("job_runtime.notify_failed", error=str(exc))

    async def _listen_ready(self) -> None:
        assert self._listener is not None
        sub = self._listener.subscribe(Channel.JOBS_READY)
        try:
            async for _ in sub:
                self._notify_local()
        finally:
            sub.close()

    async def _on_listener_reconnect(self) -> None:
        # NOTIFYs sent while disconnected are lost: claim once now.
        if self._running:
            self._notify_local()

    def _poll_delay(self) -> float:
        base = float(self.settings.job_claim_poll_seconds)
        return base * random.uniform(0.75, 1.25)

    # ---------------------------------------------------------- claim slots

    def _spawn_slots(self) -> None:
        for k in range(self._target_concurrency):
            task = self._slots.get(k)
            if task is None or task.done():
                self._slots[k] = asyncio.create_task(self._slot_loop(k), name=f"jobs-slot-{k}")

    async def _slot_loop(self, k: int) -> None:
        current = asyncio.current_task()
        try:
            while self._running and self._claiming and k < self._target_concurrency:
                wake = self._wake
                try:
                    job = await self._claim()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("job_runtime.claim_failed", slot=k, error=str(exc), exc_info=True)
                    job = None
                if job is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), timeout=self._poll_delay())
                    continue
                try:
                    await self._run_one(job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception("job_runtime.unexpected_error", job_id=job.id, error=str(exc))
        finally:
            if self._slots.get(k) is current:
                del self._slots[k]

    async def _claim(self) -> ClaimedJob | None:
        worker_id = self.worker_id
        assert worker_id is not None
        if not self._handlers:
            return None
        async with self._sm()() as session:
            return await queue.claim_one(
                session,
                worker_id=worker_id,
                types=list(self._handlers),
                per_user_cap=self.settings.job_max_running_per_user,
                ttl_s=float(self.settings.job_lease_ttl_seconds),
                timeout_s=float(self.settings.job_execution_timeout_seconds or 0),
                busy=admission.busy(),
            )

    # ------------------------------------------------------- admin snapshot

    def concurrency(self) -> int:
        """Claim slots of this process - reflects live changes, not just boot."""
        return self._target_concurrency

    async def live_stats(self) -> dict[str, int]:
        """Runtime snapshot for the admin dashboard (admin-only by convention).

        ``queue_depth`` and ``paused_users`` are cluster-wide, read from the
        database by any role (an ``api`` pod included); ``concurrency``,
        ``live_workers`` and ``running`` are this process's.
        """
        async with self._sm()() as session:
            depth = await queue.queue_depth(session)
            paused = await queue.paused_users(session)
        self._paused_cache = paused
        return {
            "concurrency": self._target_concurrency,
            "live_workers": self._live_worker_count(),
            "queue_depth": depth,
            "running": len(self._running_tasks),
            "paused_users": len(paused),
        }

    def running_jobs(self) -> list[RunningJobInfo]:
        """Snapshot of jobs executing in this process (admin resource breakdown).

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
        return sum(1 for t in self._slots.values() if not t.done())

    async def set_concurrency(self, n: int) -> int:
        """Resize this process's claim slots live (Settings → General → Jobs).

        Scale-up spawns slots at once. Scale-down is graceful: a surplus slot exits
        when idle or after its current job, so a resize never orphans a running
        job. Returns the clamped value actually applied.
        """
        n = _clamp_workers(n)
        # Mutate the shared Settings singleton so the diagnostics blob reflects it.
        self.settings.worker_concurrency = n
        before = self._live_worker_count()
        self._target_concurrency = n
        if self._claiming:
            self._spawn_slots()
            self._notify_local()  # idle surplus slots re-check the target and exit
        log.info("job_runtime.concurrency_changed", workers=n, live_before=before)
        return n

    # ----------------------------------------------------------------- pause

    async def _refresh_paused_cache(self) -> None:
        try:
            async with self._sm()() as session:
                self._paused_cache = await queue.paused_users(session)
        except Exception as exc:
            log.warning("job_runtime.paused_cache_failed", error=str(exc))

    def is_paused(self, user_id: str) -> bool:
        """This process's last view (its own pause/resume at once, others' on the
        heartbeat or a DB read). ``queue_paused`` is the authoritative answer."""
        return user_id in self._paused_cache

    async def queue_paused(self, user_id: str) -> bool:
        """Whether ``user_id``'s queue is paused, read from the database."""
        async with self._sm()() as session:
            paused = user_id in await queue.paused_users(session)
        if paused:
            self._paused_cache.add(user_id)
        else:
            self._paused_cache.discard(user_id)
        return paused

    async def paused_user_ids(self) -> list[str]:
        """Users whose queue is paused (admin monitoring), read from the database."""
        async with self._sm()() as session:
            paused = await queue.paused_users(session)
        self._paused_cache = paused
        return sorted(paused)

    async def pause_queue(self, user_id: str) -> None:
        """Stop claiming ``user_id``'s queued jobs on every worker; running ones finish.

        The event goes out even when the queue already was paused: a client that
        missed the first one (reload, another tab) learns the state from it.
        """
        async with self._sm()() as session:
            changed = await queue.pause_user(session, user_id, by=None)
            await session.commit()
        self._paused_cache.add(user_id)
        # user_id scopes the event so only the pausing user's sessions flip to
        # "Paused" - other tenants' jobs (and dock badges) are unaffected.
        await self._ensure_bus().publish("job.queue.paused", {"user_id": user_id})
        if changed:
            log.info("job_runtime.queue_paused", user_id=user_id)

    async def resume_queue(self, user_id: str) -> None:
        async with self._sm()() as session:
            changed = await queue.resume_user(session, user_id)
            if changed:
                await queue.notify(session, Channel.JOBS_READY)
            await session.commit()
        self._paused_cache.discard(user_id)
        if changed:
            self._notify_local()
            log.info("job_runtime.queue_resumed", user_id=user_id)
        await self._ensure_bus().publish("job.queue.resumed", {"user_id": user_id})

    # ---------------------------------------------------------------- submit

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
        resumable: bool = False,
        max_attempts: int = 1,
    ) -> str:
        """Enqueue a job (any role). ``resumable`` jobs may be re-run from their
        payload when their owner dies, up to ``max_attempts`` claims."""
        submitted = await self._submit(
            type_=type_,
            user_id=user_id,
            title=title,
            payload=payload,
            subtitle=subtitle,
            module_id=module_id,
            priority=priority,
            parent_job_id=parent_job_id,
            job_id=job_id,
            resumable=resumable,
            max_attempts=max_attempts,
        )
        assert submitted is not None  # no guard
        return submitted

    async def _submit(
        self,
        *,
        type_: str,
        user_id: str,
        title: str,
        payload: dict[str, Any],
        subtitle: str | None,
        module_id: str | None,
        priority: int,
        parent_job_id: str | None,
        job_id: str | None,
        resumable: bool,
        max_attempts: int,
        guard: Callable[[AsyncSession], Awaitable[bool]] | None = None,
    ) -> str | None:
        """``submit``; ``guard`` runs first in the insert's transaction, and False
        from it rolls back and enqueues nothing (None)."""
        if type_ not in self._handlers:
            raise RuntimeError(f"No handler registered for job type: {type_}")
        job_id = job_id or uuid7_str()
        log_id = payload.get("log_id")
        async with self._sm()() as session:
            if guard is not None and not await guard(session):
                await session.rollback()
                return None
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
                    log_id=log_id if isinstance(log_id, str) else None,
                    resumable=resumable,
                    max_attempts=max(1, int(max_attempts)),
                )
            )
            await session.flush()
            await queue.notify(session, Channel.JOBS_READY)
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
                "attempt": 0,
                "requeued": False,
            },
        )
        self._notify_local()
        return job_id

    # ---------------------------------------------------------------- cancel

    async def cancel(self, job_id: str) -> bool:
        """Cancel a job from any process. True when it was queued or running.

        - Queued: cancelled in one statement (a concurrent claim either took it
          first - then it is running - or never will) and ``job.cancelled`` is
          published here.
        - Running: the request is flagged on the row. The owner applies it - at
          once when that is this process, else on its next heartbeat - through
          the cooperative ``CancelToken`` (any progress tick polls it), the task
          cancel, the offload SIGKILL and, for a subprocess module, the two-phase
          soft→grace→hard cancel. The owner records the outcome and publishes it.
        """
        return await self._cancel(job_id, "cancel")

    async def kill(self, job_id: str) -> bool:
        """Hard-stop a job *now*, skipping the cooperative grace window.

        The nuclear option behind the admin Jobs "Kill" button for a job that
        won't respond to a normal cancel: the cancel path above, then at once
        SIGKILL the job's whole process tree via the supervisor and, for a
        subprocess-module job, fire the hard kill+respawn instead of waiting out
        the grace.
        """
        return await self._cancel(job_id, "kill")

    def owner_dead_after_s(self) -> float:
        """How long a ``job_workers`` heartbeat may be silent before its owner counts
        as gone for ``wait_stopped``: the lease TTL, the bound the sweep uses before
        it takes the owner's jobs over (``jobs.queue.sweep_dead_owners``).

        Nothing shorter is safe. A live owner's heartbeat is not retried and the
        next one is scheduled only after the last attempt returned, so one pool
        timeout, a DB failover or an async handler hogging the loop can leave it
        silent for several intervals; reading such an owner as dead would let the
        caller clear a cache the job still writes. Waiting longer than the sweep
        gains nothing either: past the TTL the sweep settles the job anyway.
        """
        return float(self.settings.job_lease_ttl_seconds)

    async def wait_stopped(self, job_id: str, timeout_s: float | None = None) -> bool:
        """Wait until ``job_id`` can no longer write anything; True once it cannot.

        That is: running "here" without a local handler (its terminal write was
        lost) - for a job this process owns, its own handler table is the truth,
        whatever its heartbeat row says; or, owned elsewhere, not ``running``, or
        running for an owner that is gone (no worker row, or a heartbeat older than
        ``owner_dead_after_s`` - the lease TTL, as the sweep - its row not yet
        swept). After ``cancel``, a job owned by another live
        process keeps running until its owner applies the request (next heartbeat)
        and its handler unwinds; a caller about to reuse what the job writes
        (``ResultCache``) checks here first. Wakes on the job's terminal event
        (cluster bus) and re-reads the row at least every second. ``timeout_s=0``
        checks once. Defaults to one heartbeat plus the stop grace.
        """
        if timeout_s is None:
            timeout_s = float(
                self.settings.job_heartbeat_seconds + self.settings.job_stop_timeout_seconds
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        dead_after = self.owner_dead_after_s()

        async def _stopped() -> bool:
            if job_id in self._running_tasks or job_id in self._running_handles:
                return False  # its handler runs here, whatever the DB row says
            async with self._sm()() as session:
                row = await queue.job_owner_state(session, job_id, dead_after_s=dead_after)
            if row is None or row.status != "running":
                return True
            # Ours on paper but no handler here (its terminal write was lost): nothing
            # runs it, so nothing can still write its output.
            return row.worker_id == self.worker_id or not row.owner_alive

        async with self._ensure_bus().subscribe(
            ("job.completed", "job.failed", "job.cancelled"), scope=Scope.CLUSTER
        ) as stream:
            it = aiter(stream)
            while True:
                if await _stopped():
                    return True
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(anext(it), timeout=min(1.0, remaining))

    async def _cancel(self, job_id: str, mode: CancelMode) -> bool:
        queued: queue.CancelledQueued | None = None
        requested: queue.CancelRequested | None = None
        status: str | None = None
        for _ in range(3):
            async with self._sm()() as session:
                queued = await queue.cancel_queued(session, job_id)
                if queued is None:
                    requested = await queue.request_cancel(session, job_id, mode)
                await session.commit()
                if queued is not None or requested is not None:
                    break
                # Neither matched: the job is terminal or gone - or it moved between
                # the two statements (a claim started it; a dead-owner sweep put it
                # back to `queued` while this waited on its row lock). Look again,
                # or that requeued job would run once more after this cancel.
                status = await session.scalar(select(Job.status).where(Job.id == job_id))
            if status not in ("queued", "running"):
                break
        if queued is not None:
            await self._ensure_bus().publish(
                "job.cancelled",
                {"id": job_id, "user_id": queued.user_id, "reason": "queued"},
            )
            return True
        if requested is None:
            return False
        # This process runs it: stop it now. (A job running elsewhere is stopped by
        # its owner from the flag, on the owner's next heartbeat.)
        if job_id in self._running_tasks or job_id in self._running_handles:
            await self._apply_cancel_local(job_id, mode, requested.module_id)
        return True

    async def _apply_cancel_local(
        self, job_id: str, mode: CancelMode, module_id: str | None
    ) -> None:
        """Stop a job this process runs (the owner's half of a cancel request)."""
        handle = self._running_handles.get(job_id)
        if handle is not None:
            if handle.cancel_applied == "kill" or handle.cancel_applied == mode:
                return
            first = handle.cancel_applied is None
            handle.cancel_applied = mode
        else:
            first = True
        if first:
            token = self._cancel_tokens.get(job_id)
            if token is not None:
                token.cancel()
            task = self._running_tasks.get(job_id)
            if task is not None:
                task.cancel()
            # An offloaded computation (`ctx.run_in_process`) is pure CPU in a
            # separate process: it ignores both the cooperative token and the asyncio
            # task-cancel above. Hard-kill its children so a reaper-fired timeout (or
            # a user cancel) actually stops the burn instead of orphaning the process
            # to run to natural completion long past its deadline.
            self._kill_offload(job_id)
            # The token/task-cancel above only unwinds the host-side await for a
            # subprocess module - the worker keeps running. Two-phase stop: ask it to
            # wind down cooperatively now (soft), then escalate to kill+respawn after
            # a grace window if it's still running.
            if module_id:
                await self._begin_subprocess_cancel(job_id, module_id)
        if mode == "kill":
            # Escalate immediately rather than via the grace watchdog.
            get_child_supervisor().kill_job(job_id)
            if module_id and self._subprocess_hard_canceller is not None:
                try:
                    await self._subprocess_hard_canceller(job_id, module_id)
                except Exception:
                    logging.exception("hard-kill hook failed for job %s", job_id)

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
        # its own task - it never blocks cancel() or the claim slots.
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
        by `_run_one`. This is what stops a wedged job from holding its claim slot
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
        """Cancel every queued/running job of one of `log_ids`.

        Matches ``jobs.log_id`` (set by ``submit``) and, for rows written without
        it, ``payload_json["log_id"]``. The active set is small (claim slots +
        queue depth, not history), so the payload check runs in Python.
        """
        if not log_ids:
            return 0
        wanted = set(log_ids)
        async with self._sm()() as session:
            rows = (
                await session.execute(
                    select(Job.id, Job.log_id, Job.payload_json).where(
                        Job.status.in_(queue.ACTIVE_STATUSES)
                    )
                )
            ).all()
        cancelled = 0
        for job_id, log_id, payload in rows:
            payload_log = payload.get("log_id") if isinstance(payload, dict) else None
            if (log_id in wanted or payload_log in wanted) and await self.cancel(job_id):
                cancelled += 1
        return cancelled

    async def cancel_all(self) -> int:
        """Cancel every queued and running job. Returns the count cancelled.

        Issues per-job `cancel()` calls so the existing path (row flip or request,
        token signal, task cancel, `job.cancelled` event) runs for each one -
        keeps the UI in sync without a separate broadcast.
        """
        async with self._sm()() as session:
            rows = (
                (await session.execute(select(Job.id).where(Job.status.in_(queue.ACTIVE_STATUSES))))
                .scalars()
                .all()
            )
        cancelled = 0
        for job_id in rows:
            if await self.cancel(job_id):
                cancelled += 1
        return cancelled

    async def cancel_for_user(self, user_id: str) -> int:
        """Cancel every queued/running job owned by *user_id* and drop their queue
        pause. Returns the count cancelled.

        Used by the admin user-deletion flow: jobs must stop before the user's
        on-disk data is removed (the ordering `cancel_for_logs` relies on).
        """
        async with self._sm()() as session:
            rows = (
                (
                    await session.execute(
                        select(Job.id).where(
                            Job.user_id == user_id,
                            Job.status.in_(queue.ACTIVE_STATUSES),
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
        # Drop the pause so a re-created account (same sub) never inherits it.
        async with self._sm()() as session:
            await queue.resume_user(session, user_id)
            await session.commit()
        self._paused_cache.discard(user_id)
        return cancelled

    async def retry(self, job_id: str) -> str | None:
        """Re-enqueue a failed job with the same payload. Returns the new job id.

        An import's log goes ``failed`` -> ``importing`` in the new job's insert
        transaction (its failure set it ``failed``, ``queue.fail_import_logs``), so
        re-import/remap stay refused while the retry runs and a second failure
        settles it with the new error. None when the job is not ``failed``, or its
        log exists and is not ``failed`` (an import in flight, or a later re-import
        already made it ``ready``: the old payload must not run over it).
        """
        async with self._sm()() as session:
            job = await session.get(Job, job_id)
            if job is None or job.status != "failed":
                return None
            type_, user_id, title = job.type, job.user_id, job.title
            subtitle, module_id, payload = job.subtitle, job.module_id, dict(job.payload_json)
            priority, parent_job_id = job.priority, job.parent_job_id
            resumable, max_attempts = bool(job.resumable), int(job.max_attempts or 1)
            log_id = job.log_id if type_ == queue.IMPORT_JOB_TYPE else None

        async def reopen_log(session: AsyncSession) -> bool:
            assert log_id is not None
            reopened = await session.execute(
                update(EventLog)
                .execution_options(synchronize_session=False)
                .where(EventLog.id == log_id, EventLog.status == "failed")
                .values(status="importing", error=None)
            )
            if int(getattr(reopened, "rowcount", 0) or 0) == 1:
                return True
            # A deleted log row: nothing to guard, the handler fails the job.
            return await session.scalar(select(EventLog.id).where(EventLog.id == log_id)) is None

        return await self._submit(
            type_=type_,
            user_id=user_id,
            title=title,
            subtitle=subtitle,
            module_id=module_id,
            payload=payload,
            priority=priority,
            parent_job_id=parent_job_id,
            job_id=None,
            resumable=resumable,
            max_attempts=max_attempts,
            guard=reopen_log if log_id is not None else None,
        )

    # --------------------------------------------------------------- running

    async def _write_terminal(self, job: ClaimedJob, status: str, error: str | None = None) -> bool:
        """The owner's fenced terminal write, retried over a failover.

        False: another process owns the row now (or it already left ``running``),
        so the caller publishes nothing (``job_runtime.fenced_write_rejected``).
        A failed or cancelled import settles its log in the same transaction
        (``queue.fail_import_logs``).
        """
        worker_id = self.worker_id
        assert worker_id is not None

        async def _write() -> bool:
            async with self._sm()() as session:
                ok = await queue.fenced_update(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    attempt=job.attempt,
                    **queue.terminal_values(session, status, error),
                )
                if ok and status in ("failed", "cancelled"):
                    await queue.fail_import_logs(
                        session,
                        [job.id],
                        error=error or queue.IMPORT_CANCELLED_ERROR,
                    )
                await session.commit()
                if ok:
                    return True
                # A retry after a commit whose acknowledgement was lost finds the
                # row already in the state it wrote.
                row = (
                    await session.execute(
                        select(Job.status, Job.worker_id, Job.attempt).where(Job.id == job.id)
                    )
                ).first()
                return (
                    row is not None
                    and row.status == status
                    and row.worker_id == worker_id
                    and int(row.attempt) == job.attempt
                )

        ok = await with_db_retry(
            _write,
            op="jobs.terminal_write",
            deadline_s=self.settings.job_terminal_write_deadline_seconds,
        )
        if not ok:
            log.warning(
                "job_runtime.fenced_write_rejected",
                job_id=job.id,
                attempt=job.attempt,
                status=status,
            )
        return ok

    async def _run_one(self, job: ClaimedJob) -> None:
        bus = self._ensure_bus()
        job_id = job.id
        handler = self._handlers.get(job.type)
        if handler is None:
            # Defensive: the claim filters on registered types, but a module can be
            # unloaded between the claim and here.
            error = f"No handler registered for type {job.type!r}"
            if await self._write_terminal(job, "failed", error):
                await bus.publish(
                    "job.failed",
                    {"id": job_id, "user_id": job.user_id, "type": job.type, "error": error},
                )
            return

        # S3 mode: calls of one module on one log run one at a time per pod. A job
        # whose (module, log) is busy here would only wait for it in this slot -
        # give the claim back instead, before `job.started` (no flicker). Otherwise
        # the job's key counts as busy while it runs, so the claim skips a second
        # job of the same pair until this one ends (`jobs.admission`).
        key = admission.key_of(job.module_id, job.log_id) if is_s3() else None
        if key is not None and key in admission.busy():
            await self._requeue_scope_busy(job, None)
            return
        with admission.holding(key):
            await self._run_admitted(job, handler)

    async def _requeue_scope_busy(self, job: ClaimedJob, token: CancelToken | None) -> None:
        """Put a claimed job back in the queue: its run scope is busy on this pod.

        Not an outcome: no terminal hook, the module run keeps its job id. A cancel
        that already reached the job wins (``cancelled``); a row another process
        owns now is left alone (fenced write rejected, nothing published).
        """
        bus = self._ensure_bus()
        worker_id = self.worker_id
        assert worker_id is not None
        if token is not None and token.cancelled:
            if await self._write_terminal(job, "cancelled"):
                await bus.publish(
                    "job.cancelled", {"id": job.id, "user_id": job.user_id, "reason": "running"}
                )
            return

        async def _write() -> tuple[bool, bool]:
            """(requeued, cancel_requested)"""
            async with self._sm()() as session:
                ok = await queue.requeue_scope_busy(
                    session,
                    job_id=job.id,
                    worker_id=worker_id,
                    attempt=job.attempt,
                    delay_s=SCOPE_BUSY_RETRY_S,
                )
                await session.commit()
                if ok:
                    return True, False
                row = (
                    await session.execute(
                        select(
                            Job.status, Job.worker_id, Job.attempt, Job.cancel_requested_at
                        ).where(Job.id == job.id)
                    )
                ).first()
                if row is None:
                    return False, False
                # A retry after a commit whose acknowledgement was lost.
                if row.status == "queued" and row.worker_id is None:
                    return int(row.attempt) == job.attempt, False
                mine = (
                    row.status == "running"
                    and row.worker_id == worker_id
                    and int(row.attempt) == job.attempt
                )
                return False, mine and row.cancel_requested_at is not None

        requeued, cancel_requested = await with_db_retry(
            _write,
            op="jobs.requeue_scope_busy",
            deadline_s=self.settings.job_terminal_write_deadline_seconds,
        )
        if requeued:
            log.info("job_runtime.requeued_scope_busy", job_id=job.id, attempt=job.attempt)
            await bus.publish(
                "job.queued",
                {
                    "id": job.id,
                    "user_id": job.user_id,
                    "type": job.type,
                    "title": job.title,
                    "module_id": job.module_id,
                    "attempt": job.attempt,
                    "requeued": True,
                    "reason": "scope_busy",
                },
            )
        elif cancel_requested:
            if await self._write_terminal(job, "cancelled"):
                await bus.publish(
                    "job.cancelled", {"id": job.id, "user_id": job.user_id, "reason": "running"}
                )
        else:
            log.warning("job_runtime.fenced_write_rejected", job_id=job.id, status="queued")

    async def _run_admitted(self, job: ClaimedJob, handler: JobHandler) -> None:
        bus = self._ensure_bus()
        job_id = job.id
        token = CancelToken()
        handle = JobHandle(
            id=job_id,
            user_id=job.user_id,
            type=job.type,
            title=job.title,
            subtitle=job.subtitle,
            module_id=job.module_id,
            payload=job.payload,
            sessionmaker=self._sm(),
            settings=self.settings,
            bus=bus,
            cancel_token=token,
            started_at=time.monotonic(),
            attempt=job.attempt,
            worker_id=self.worker_id,
        )
        # Registered before the first await, so a cancel landing from now on finds it.
        self._cancel_tokens[job_id] = token
        self._running_handles[job_id] = handle

        await bus.publish(
            "job.started",
            {
                "id": job_id,
                "user_id": job.user_id,
                "type": job.type,
                "title": job.title,
                "module_id": job.module_id,
                "attempt": job.attempt,
                "worker_id": self.worker_id,
            },
        )

        # Stamp the owning job/user onto the context *before* the handler task is
        # created so the task (and any `ctx.run_in_process` it awaits) inherits
        # them - that's how `run_offloaded` knows which job to register the killable
        # child under and which user's offload cap to charge.
        _CURRENT_JOB.set(job_id)
        _CURRENT_USER.set(job.user_id)
        self._running_by_user[job.user_id] += 1
        handler_task = asyncio.create_task(handler(handle))
        # Its module calls give the claim back instead of waiting for a busy scope.
        admission.mark_job_task(handler_task)
        self._running_tasks[job_id] = handler_task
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
            # slot exits cleanly; the row stays `running` under this worker and is
            # settled by the next claiming boot. JobCancelled / SDK Cancelled, by
            # contrast, only ever mean "this job was cancelled", so they always
            # record the cancelled outcome even if the token flip hasn't been
            # observed yet.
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
                if await self._write_terminal(job, "failed", error):
                    await bus.publish(
                        "job.failed",
                        {"id": job_id, "user_id": job.user_id, "type": job.type, "error": error},
                    )
                return
            if await self._write_terminal(job, "cancelled"):
                await bus.publish(
                    "job.cancelled",
                    {"id": job_id, "user_id": job.user_id, "reason": "running"},
                )
            return
        except admission.ScopeBusyError:
            # The scope got busy between the claim and the module call (a route of
            # the module on the log, say). The wait would hold this slot and count
            # toward the execution timeout: give the claim back instead.
            await self._requeue_scope_busy(job, token)
            return
        except Exception as exc:
            logging.exception("Job handler failed for %s", job_id)
            if await self._write_terminal(job, "failed", str(exc)):
                await bus.publish(
                    "job.failed",
                    {"id": job_id, "user_id": job.user_id, "type": job.type, "error": str(exc)},
                )
            return
        finally:
            self._running_tasks.pop(job_id, None)
            self._running_handles.pop(job_id, None)
            self._cancel_tokens.pop(job_id, None)
            self._timed_out.discard(job_id)
            remaining = self._running_by_user.get(job.user_id, 0) - 1
            if remaining > 0:
                self._running_by_user[job.user_id] = remaining
            else:
                self._running_by_user.pop(job.user_id, None)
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

        if await self._write_terminal(job, "completed"):
            await bus.publish(
                "job.completed",
                {
                    "id": job_id,
                    "user_id": job.user_id,
                    "type": job.type,
                    "module_id": job.module_id,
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
