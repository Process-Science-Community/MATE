"""Who may still put data on the disk: a storage limit per user and a free-space floor.

Everything that brings data in - an upload, a download from a URL, a dataset copy, a
watched folder, a duplicate, a module archive - asks :func:`admit` first and writes inside
its ``async with`` block:

    async with admission.admit(user.id, size=file.size, new_logs=1, path=paths.root):
        ...  # write under ``path``, commit the log row

Usage is measured on disk each time, never kept as a running total that could drift. Two
uploads that start together cannot both take the last free bytes: while a block is open its
``size`` is reserved, and ``path`` is left out of the measurement so that bytes already
written are not counted twice.

The reservations live in this process, like the job queue and the staging locks: the API
runs as one process (``cli.py``).

A single import may end up above the limit, because the size of the Parquet files is only
known once they are written. The next one is then refused.
"""

from __future__ import annotations

import asyncio
import os
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select

from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog, ModuleReview, UserQuota
from mate.api.ingest.compression import human_bytes
from mate.api.storage import quota
from mate.api.storage.free_space import StorageRefusedError, ensure_free_space, reserve

# A download of unknown length reserves in steps of this size.
_GROW_STEP_BYTES = 64 * 1024**2


@dataclass(frozen=True)
class Limits:
    """``None`` is unlimited."""

    max_bytes: int | None
    max_logs: int | None


@dataclass(frozen=True)
class Usage:
    log_bytes: int
    result_bytes: int
    other_bytes: int  # what else is in the user's folder, e.g. a managed watched folder
    staged_bytes: int
    module_bytes: int
    logs: int
    remote_bytes: int | None = None

    @property
    def total_bytes(self) -> int:
        # With S3 storage the bucket holds every log and the local copy may be evicted.
        data = max(self.log_bytes + self.result_bytes + self.other_bytes, self.remote_bytes or 0)
        return data + self.staged_bytes + self.module_bytes


@dataclass(eq=False)
class Grant:
    """An open reservation. :meth:`grow` extends it while the final size is unknown."""

    user_id: str
    size: int
    new_logs: int
    path: Path | None

    async def grow(self, written: int) -> None:
        """Make sure ``written`` bytes are covered, or refuse with 507."""
        if written <= self.size:
            return
        async with _lock_for(self.user_id):
            limits, usage = await _measure(self.user_id, without=self)
            # A whole step if it fits, so that this does not run for every chunk.
            step = written + _GROW_STEP_BYTES
            room = None if limits.max_bytes is None else limits.max_bytes - usage.total_bytes
            wanted = step if room is None or step <= room else written
            _check_bytes(limits, usage, wanted)
            ensure_free_space(wanted - self.size)
            reserve(wanted - self.size)
            self.size = wanted


_open: dict[str, set[Grant]] = {}
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _lock_for(user_id: str) -> asyncio.Lock:
    lock = _locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[user_id] = lock
    return lock


# ── usage and limits ────────────────────────────────────────────────────────


def tree_size(root: Path, skip: frozenset[Path] = frozenset()) -> int:
    """Bytes under ``root``, without the directories in ``skip``. Links are not followed."""
    total = 0
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            if child not in skip:
                                pending.append(child)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:  # deleted while we look
                        continue
        except OSError:
            continue
    return total


def _measure_disk(user_id: str, module_ids: list[str], skip: frozenset[Path]) -> dict[str, int]:
    settings = get_settings()
    modules = settings.uploaded_modules_dir.absolute()
    logs = settings.event_logs_dir_for(user_id).absolute()
    results = settings.module_results_dir_for(user_id).absolute()
    return {
        "log_bytes": tree_size(logs, skip),
        "result_bytes": tree_size(results, skip),
        "other_bytes": tree_size((settings.users_dir / user_id).absolute(), skip | {logs, results}),
        "staged_bytes": tree_size(settings.staging_dir_for(user_id).absolute(), skip),
        "module_bytes": sum(tree_size(modules / module_id, skip) for module_id in module_ids),
    }


def limits_from(row: UserQuota | None) -> Limits:
    """The limits that apply to a user with this ``user_quotas`` row."""
    settings = get_settings()

    def pick(custom: int | None, default: int) -> int | None:
        return (default if custom is None else custom) or None

    return Limits(
        max_bytes=pick(row.max_bytes if row else None, settings.user_storage_quota_bytes),
        max_logs=pick(row.max_logs if row else None, settings.user_max_event_logs),
    )


async def _measure(user_id: str, *, without: Grant | None = None) -> tuple[Limits, Usage]:
    """The user's limits and usage, open reservations included (except ``without``)."""
    open_grants = list(_open.get(user_id, ()))
    async with get_sessionmaker()() as session:
        row = await session.get(UserQuota, user_id)
        logs = await session.scalar(
            select(func.count())
            .select_from(EventLog)
            .where(EventLog.user_id == user_id, EventLog.deleted_at.is_(None))
        )
        module_ids = list(
            await session.scalars(
                select(ModuleReview.module_id).where(ModuleReview.uploader_id == user_id)
            )
        )
    skip = frozenset(g.path.absolute() for g in open_grants if g.path is not None)
    disk = await asyncio.to_thread(_measure_disk, user_id, module_ids, skip)
    remote = await asyncio.to_thread(quota.user_usage_bytes, user_id)
    others = [g for g in open_grants if g is not without]
    disk["staged_bytes"] += sum(g.size for g in others)
    return limits_from(row), Usage(
        **disk,
        logs=int(logs or 0) + sum(g.new_logs for g in others),
        remote_bytes=remote,
    )


async def usage_of(user_id: str) -> tuple[Limits, Usage]:
    """Limits and current usage for display."""
    return await _measure(user_id)


def _check_bytes(limits: Limits, usage: Usage, size: int) -> None:
    if limits.max_bytes is None or usage.total_bytes + size <= limits.max_bytes:
        return
    needs = f" and this needs {human_bytes(size)} more" if size else ""
    raise StorageRefusedError(
        f"Your storage is full: you use {human_bytes(usage.total_bytes)} of "
        f"{human_bytes(limits.max_bytes)}{needs}. Delete event logs you no longer need, or "
        "ask an administrator for more space."
    )


def _check_logs(limits: Limits, usage: Usage, new_logs: int) -> None:
    if not new_logs or limits.max_logs is None or usage.logs + new_logs <= limits.max_logs:
        return
    raise StorageRefusedError(
        f"You have {usage.logs} of at most {limits.max_logs} event logs. Delete event logs "
        "you no longer need, or ask an administrator for a higher limit."
    )


# ── admission ───────────────────────────────────────────────────────────────


@asynccontextmanager
async def admit(
    user_id: str,
    *,
    size: int | None = 0,
    new_logs: int = 0,
    path: Path | None = None,
) -> AsyncGenerator[Grant]:
    """Reserve room for a write, or refuse it with 507.

    ``size``: the bytes about to be written, ``None`` if unknown (then call
    :meth:`Grant.grow` while writing). ``new_logs``: event log rows the block will commit.
    ``path``: the directory it writes to. Never open a second block for the same user inside
    one that counts the same bytes.
    """
    grant = Grant(user_id=user_id, size=size or 0, new_logs=new_logs, path=path)
    async with _lock_for(user_id):
        limits, usage = await _measure(user_id)
        _check_logs(limits, usage, new_logs)
        _check_bytes(limits, usage, grant.size)
        if await asyncio.to_thread(quota.over_quota_sync):
            raise StorageRefusedError(
                "The platform's storage is full. Please tell the administrator "
                "(STORAGE_S3_QUOTA_BYTES)."
            )
        ensure_free_space(grant.size)
        _open.setdefault(user_id, set()).add(grant)
        reserve(grant.size)
    try:
        yield grant
    finally:
        reserve(-grant.size)
        _open[user_id].discard(grant)
        if not _open[user_id]:
            del _open[user_id]


async def ensure_within_limits(user_id: str) -> None:
    """Refuse (507) if the user is already above the storage limit or the disk is low."""
    async with admit(user_id):
        pass
