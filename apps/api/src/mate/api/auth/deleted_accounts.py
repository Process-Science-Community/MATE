"""Keeps a deleted account deleted.

A signed-in browser goes on sending valid tokens after its account is gone, and the first
request of an unknown id creates an account (``dependencies._jit_sync_user``). So a deletion
leaves a ``deleted_accounts`` row, and a token from a sign-in before it is refused. Signing
in again after it starts a new, empty account.
"""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.models import DeletedAccount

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


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


__all__ = ["deletion", "ensure_not_in_progress", "now", "signed_in_before_deletion"]
