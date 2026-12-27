"""Keeps a deleted account deleted.

A signed-in browser goes on sending valid tokens after its account is gone, and the first
request of an unknown id creates an account (``dependencies._jit_sync_user``). So a deletion
leaves a ``deleted_accounts`` row, and a token from a sign-in before it is refused. Signing
in again after it starts a new, empty account.

Every deletion is also a line in ``data/deleted-accounts.txt``, outside the database: a
restored backup or dump is older than some deletions and would bring those accounts back.
``services/user_deletion.repeat_deletions`` deletes them again at the next start, and
``scripts/restore.sh`` carries the lines over into the restored ``data/``.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import structlog
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import get_settings
from mate.api.db.models import DeletedAccount

log = structlog.get_logger(__name__)

# Accounts being deleted right now. The API is one process (the job runtime lives in it),
# so a set is enough to keep requests from writing into an account while it goes.
_in_progress: set[str] = set()

IN_PROGRESS = HTTPException(status_code=409, detail="This account is being deleted.")


@contextmanager
def deletion(user_id: str) -> Generator[None]:
    """Block *user_id*'s requests while its account is deleted. 409 if that already runs."""
    if user_id in _in_progress:
        raise IN_PROGRESS
    _in_progress.add(user_id)
    try:
        yield
    finally:
        _in_progress.discard(user_id)


def ensure_not_in_progress(user_id: str) -> None:
    if user_id in _in_progress:
        raise IN_PROGRESS


async def signed_in_before_deletion(
    session: AsyncSession, user_id: str, claims: Mapping[str, object]
) -> bool:
    """Whether the token's sign-in is older than the deletion of the account.

    ``auth_time`` is the sign-in itself; ``iat`` also moves on when a browser renews its
    token, so it only stands in where the realm does not send ``auth_time``.
    """
    row = await session.get(DeletedAccount, user_id)
    if row is None:
        return False
    signed_in = claims.get("auth_time") or claims.get("iat")
    if not isinstance(signed_in, int | float):
        return True
    return signed_in <= row.deleted_at.replace(tzinfo=UTC).timestamp()


def _list() -> Path:
    return get_settings().data_dir / "deleted-accounts.txt"


def remember(deletions: Mapping[str, datetime]) -> None:
    """Add account ids and when they were deleted (UTC) to the list outside the database."""
    if not deletions:
        return
    with _list().open("a", encoding="utf-8") as file:
        file.writelines(f"{at.isoformat()} {user_id}\n" for user_id, at in deletions.items())
        file.flush()
        os.fsync(file.fileno())


def remembered() -> dict[str, datetime]:
    """Account id -> its last deletion, from the list outside the database."""
    found: dict[str, datetime] = {}
    try:
        lines = _list().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return found
    for line in lines:
        at, _, user_id = line.strip().partition(" ")
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            log.warning("deleted_accounts.unreadable_line", length=len(line))
            continue
        if user_id and (user_id not in found or found[user_id] < when):
            found[user_id] = when
    return found


def forget_before(limit: datetime) -> None:
    """Drop the lines of deletions older than *limit*."""
    entries = remembered()
    keep = {user_id: at for user_id, at in entries.items() if at >= limit}
    if len(keep) == len(entries):
        return
    new = _list().with_suffix(".new")
    new.write_text("".join(f"{at.isoformat()} {uid}\n" for uid, at in keep.items()), "utf-8")
    new.replace(_list())


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


__all__ = [
    "deletion",
    "ensure_not_in_progress",
    "forget_before",
    "now",
    "remember",
    "remembered",
    "signed_in_before_deletion",
]
