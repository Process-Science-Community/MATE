"""Pod-local admission of module jobs to busy run scopes (S3 mode, HA S6).

In S3 mode the calls of one module on one log run one at a time per pod
(``modules.cache.module_run_storage``). A plain route or ``@on_event`` call waits
for the scope, but a job must never wait while it holds one of the runtime's claim
slots: a long precompute of M on L plus a second M-on-L job would then stall every
job on the pod. So:

- every hold of a scope counts its ``(module_id, log_id)`` key here, waiters
  included, and so does every running job of the runtime that has one (S3 mode);
- the claim skips queued jobs whose key is busy on this pod (``busy()``);
- a job call that still finds its scope taken (the scope got busy between claim
  and invoke) raises ``ScopeBusyError`` instead of waiting, and the runtime puts the
  job back in the queue and frees the slot;
- when a key's last holder lets go, the free listeners (the runtime's local
  wake-up) run, so a skipped job is claimed at once instead of at the next poll.

Everything here is per event loop and per process: pods never wait for each other
(their writes meet in the storage generation). Local mode never registers a key.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections import Counter
from collections.abc import Callable, Generator

import structlog

log = structlog.get_logger(__name__)

Key = tuple[str, str]
"""``(module_id, log_id)``: the unit the claim can see (``Job.module_id``, ``Job.log_id``)."""


class ScopeBusyError(Exception):
    """A job call found its run scope taken on this pod; requeue it, don't wait."""

    def __init__(self, key: Key | None) -> None:
        self.key = key
        super().__init__(f"run scope busy on this pod: {key!r}")


class _State:
    def __init__(self) -> None:
        self.counts: Counter[Key] = Counter()
        self.listeners: list[Callable[[], None]] = []
        self.job_tasks: weakref.WeakSet[asyncio.Task[object]] = weakref.WeakSet()


_states: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _State] = weakref.WeakKeyDictionary()


def _state() -> _State:
    loop = asyncio.get_running_loop()
    state = _states.get(loop)
    if state is None:
        state = _states[loop] = _State()
    return state


def key_of(module_id: object, log_id: object) -> Key | None:
    """The admission key, or None for a call/job that has no log (never busy)."""
    if isinstance(module_id, str) and module_id and isinstance(log_id, str) and log_id:
        return (module_id, log_id)
    return None


@contextlib.contextmanager
def holding(key: Key | None) -> Generator[None]:
    """Count ``key`` as busy on this pod for the duration (no-op for ``None``)."""
    if key is None:
        yield
        return
    state = _state()
    state.counts[key] += 1
    try:
        yield
    finally:
        state.counts[key] -= 1
        if state.counts[key] <= 0:
            del state.counts[key]
            for listener in list(state.listeners):
                try:
                    listener()
                except Exception:  # a wake-up must never break a release
                    log.warning("admission.listener_failed", exc_info=True)


def busy() -> frozenset[Key]:
    """The keys busy on this pod right now (empty outside an event loop)."""
    try:
        state = _state()
    except RuntimeError:
        return frozenset()
    return frozenset(state.counts)


def add_free_listener(listener: Callable[[], None]) -> None:
    state = _state()
    if listener not in state.listeners:
        state.listeners.append(listener)


def remove_free_listener(listener: Callable[[], None]) -> None:
    with contextlib.suppress(RuntimeError, ValueError):
        _state().listeners.remove(listener)


def mark_job_task(task: asyncio.Task[object]) -> None:
    """``task`` runs a claimed job's handler: its module calls never wait for a scope.

    Only that task itself: a task a handler spawns (or a module's event runner a
    job happened to create) is not a job call and waits like a route.
    """
    task.get_loop()  # same loop as the registry it joins
    _state().job_tasks.add(task)


def in_job_task() -> bool:
    task = asyncio.current_task()
    return task is not None and task in _state().job_tasks
