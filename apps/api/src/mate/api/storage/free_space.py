"""The free-space floor: writes stop while the data volume is nearly full.

A full volume is worse than a refused import: SQLite and PostgreSQL stop accepting writes,
half-written Parquet files stay behind, and nobody can log in to delete anything. So new
imports and calculations are refused while ``STORAGE_MIN_FREE_BYTES`` are not free; reading
and deleting keep working.
"""

from __future__ import annotations

import errno
import shutil
import threading
from pathlib import Path

import structlog
from fastapi import HTTPException, status

from mate.api.config import get_settings

log = structlog.get_logger(__name__)

# The floor never takes more than this share of a volume, so a small one stays usable.
_MAX_FLOOR_SHARE = 0.1

# Bytes promised to open imports (`admission.admit`) that are not on the disk yet.
_reserved = 0
_reserved_lock = threading.Lock()


class StorageRefusedError(HTTPException):
    """507 with a message meant for the user; in a job it is the job's error text."""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=status.HTTP_507_INSUFFICIENT_STORAGE, detail=detail)

    def __str__(self) -> str:
        return str(self.detail)


def reserve(size: int) -> None:
    """Count ``size`` bytes as used from now on; a negative size gives them back."""
    global _reserved
    with _reserved_lock:
        _reserved += size


def _existing(path: Path) -> Path:
    path = path.absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def has_free_space(extra: int = 0, path: Path | None = None) -> bool:
    """Whether ``extra`` more bytes on the volume of ``path`` (the data volume by default)
    leave the floor untouched. Costs one ``statvfs``."""
    settings = get_settings()
    if not settings.storage_min_free_bytes:
        return True
    disk = shutil.disk_usage(_existing(path or settings.data_dir))
    floor = min(settings.storage_min_free_bytes, int(disk.total * _MAX_FLOOR_SHARE))
    return disk.free - extra - _reserved >= floor


def ensure_free_space(extra: int = 0, path: Path | None = None) -> None:
    """Refuse (507) a write that would take the volume below the floor."""
    if has_free_space(extra, path):
        return
    log.warning("storage.low_disk_space", extra=extra, reserved=_reserved)
    raise StorageRefusedError(
        "The server is low on disk space, so imports and calculations are paused. "
        "You can still open and delete your data. Please tell the administrator."
    )


def storage_trouble(exc: BaseException) -> str | None:
    """What to tell the user when the data volume is full or refuses the write. ``None`` for
    every other error. The error itself names a path on the server, so it is only logged."""
    if not isinstance(exc, OSError):
        return None
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        log.error("disk.full", error=str(exc))
        return "The server has no storage left, so nothing was saved. Please tell its operator."
    if (
        exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
        and isinstance(exc.filename, str)
        and Path(exc.filename).absolute().is_relative_to(get_settings().data_dir.absolute())
    ):
        log.error("storage.not_writable", error=str(exc))
        return (
            "The server may not write to its data folder, so nothing was saved. "
            "Please tell its operator."
        )
    return None


__all__ = [
    "StorageRefusedError",
    "ensure_free_space",
    "has_free_space",
    "reserve",
    "storage_trouble",
]
