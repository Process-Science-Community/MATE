"""Lifecycle sync between local working dirs and the S3 primary store.

Every op no-ops unless :func:`is_s3`; in local mode the platform behaves exactly
as before (byte-for-byte) and ``persist`` returns 0. In S3 mode the work is done by
:mod:`mate.api.storage.generations` (04 §3.4): every dir is a generation-managed
key, ``persist`` publishes a new generation (fenced, CAS on the DB row) and
``hydrate`` checks the row on every read, so a write on one pod is visible to the
next read on any pod.

Errors are raised, not swallowed (04 §7 risk 3): ``persist`` raises
``StoragePersistError`` / ``StaleGeneration`` / ``StorageKeyDeleted``; ``hydrate``
raises ``DatabaseUnavailable`` when the DB is down and the dir has no local copy,
and ``s3.StorageError`` when a cold dir cannot be fetched. A stamped (warm) dir is
served from local disk through either outage.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

import structlog

from mate.api.config import get_settings
from mate.api.storage import generations
from mate.api.storage.config import is_s3

log = structlog.get_logger(__name__)

PersistMode = Literal["replace", "merge"]


def rel_key(local_dir: Path) -> str:
    """Map a local dir under ``data_dir`` to its mirrored S3 key prefix."""
    return generations.default_store().rel_key(local_dir)


def forget(local_dir: Path) -> None:
    """Drop a dir's hydration short-circuit so the next read re-checks the DB.

    Called by the cache reaper after it evicts the local copy (the stamp went with
    the files, so the next hydrate downloads the whole current generation).
    """
    generations.default_store().forget(local_dir)


# --------------------------------------------------------------------------
# Sync core (safe to call from worker threads, e.g. the result cache).
# --------------------------------------------------------------------------


def persist_dir_sync(
    local_dir: Path,
    *,
    mode: PersistMode = "replace",
    changed: Iterable[str] | None = None,
    deleted: Iterable[str] | None = None,
    base_gen: int | None = None,
    fence: Callable[[], None] | None = None,
) -> int:
    """Publish ``local_dir`` as a new generation; returns it (0 in local mode).

    ``replace`` (default) publishes the local tree and requires the local copy to
    be based on the current generation (``base_gen``, default: the local stamp).
    A root ``original.*`` is uploaded out of band. ``merge`` applies ``changed`` /
    ``deleted`` relpaths onto the current manifest. ``fence`` runs right before the
    commit (Jobs-track run fencing).
    """
    if not is_s3():
        return 0
    return generations.default_store().persist(
        local_dir, mode=mode, changed=changed, deleted=deleted, base_gen=base_gen, fence=fence
    )


def hydrate_dir_sync(local_dir: Path, *, include_original: bool = False) -> None:
    """Bring ``local_dir`` to the current generation (one DB lookup per call)."""
    if not is_s3():
        return
    generations.default_store().hydrate(local_dir, include_original=include_original)


def persist_original_sync(local_dir: Path) -> None:
    """Upload the dir's root ``original.*`` to ``{key}original.{ext}`` if not yet there."""
    if not is_s3():
        return
    generations.default_store().persist_original(local_dir)


def hydrate_original_sync(local_dir: Path) -> None:
    """Fetch only a log's retained ``original.*`` upload (S3 mode).

    Data hydration deliberately skips the original; re-import / remap / duplicate /
    admin-download call this to pull it on demand. No-op if a local ``original.*``
    already exists or in local mode. Failures are logged (the caller then finds no
    original and reports it).
    """
    if not is_s3():
        return
    generations.default_store().hydrate_original(local_dir)


def delete_dir_remote_sync(local_dir: Path) -> None:
    """Delete a dir remotely: tombstone it (and every key under it).

    A result dir of a log that still exists is cleared instead (new generation with
    an empty manifest, the key stays writable): that is ``ResultCache.clear``, which
    persists what it kept right after. See ``GenerationStore.delete_remote``.
    """
    if not is_s3():
        return
    generations.default_store().delete_remote(local_dir)


# --------------------------------------------------------------------------
# Async wrappers (off the event loop) + per-resource helpers.
# --------------------------------------------------------------------------


async def persist_dir(
    local_dir: Path,
    *,
    mode: PersistMode = "replace",
    changed: Iterable[str] | None = None,
    deleted: Iterable[str] | None = None,
    base_gen: int | None = None,
    fence: Callable[[], None] | None = None,
) -> int:
    return await asyncio.to_thread(
        lambda: persist_dir_sync(
            local_dir, mode=mode, changed=changed, deleted=deleted, base_gen=base_gen, fence=fence
        )
    )


async def hydrate_dir(local_dir: Path, *, include_original: bool = False) -> None:
    await asyncio.to_thread(lambda: hydrate_dir_sync(local_dir, include_original=include_original))


async def delete_dir_remote(local_dir: Path) -> None:
    await asyncio.to_thread(delete_dir_remote_sync, local_dir)


def _log_dir(user_id: str, log_id: str) -> Path:
    return get_settings().event_logs_dir_for(user_id) / log_id


async def persist_log(
    user_id: str,
    log_id: str,
    *,
    mode: PersistMode = "replace",
    changed: Iterable[str] | None = None,
    deleted: Iterable[str] | None = None,
    base_gen: int | None = None,
    fence: Callable[[], None] | None = None,
) -> int:
    return await persist_dir(
        _log_dir(user_id, log_id),
        mode=mode,
        changed=changed,
        deleted=deleted,
        base_gen=base_gen,
        fence=fence,
    )


async def persist_original(user_id: str, log_id: str) -> None:
    """Upload a log's retained upload before an import job is submitted (S8 wires it)."""
    await asyncio.to_thread(persist_original_sync, _log_dir(user_id, log_id))


async def hydrate_log(user_id: str, log_id: str) -> None:
    await hydrate_dir(_log_dir(user_id, log_id))


async def hydrate_original(user_id: str, log_id: str) -> None:
    """Pull a log's retained upload on demand (re-import / remap / duplicate /
    admin-download). Pairs with :func:`hydrate_log`, which omits the original."""
    await asyncio.to_thread(hydrate_original_sync, _log_dir(user_id, log_id))


async def delete_log(user_id: str, log_id: str) -> None:
    """Tombstone a deleted log's dir and all its module result keys (S3 mode)."""
    await asyncio.to_thread(generations.tombstone_log_sync, user_id, log_id)
