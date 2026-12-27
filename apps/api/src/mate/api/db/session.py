"""FastAPI dependency that yields a scoped AsyncSession per request."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from mate.api.db.engine import get_engine


class RequestSession(AsyncSession):
    """Gives its connection back after every read, not only when the request ends.

    A session keeps the connection of its first SELECT until it commits. Requests read a
    row or two and then wait: for DuckDB, for a compute slot, for a client that uploads, or
    for code that opens a session of its own. Ten of them held the whole pool and waited
    for an eleventh connection, until every request failed after 30 seconds.

    Under READ COMMITTED each statement sees the newest data anyway, so ending the
    transaction after a read changes nothing for the next one. A transaction that has
    written or locked anything stays open until the request commits it.
    """

    async def _give_back(self) -> None:
        sync = self.sync_session
        if sync.info.get(_KEEP) or sync.new or sync.dirty or sync.deleted:
            return
        await self.commit()

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        result = await super().execute(*args, **kwargs)
        await self._give_back()
        return result

    async def scalar(self, *args: Any, **kwargs: Any) -> Any:
        result = await super().scalar(*args, **kwargs)
        await self._give_back()
        return result

    async def scalars(self, *args: Any, **kwargs: Any) -> Any:
        result = await super().scalars(*args, **kwargs)
        await self._give_back()
        return result

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        result = await super().get(*args, **kwargs)
        await self._give_back()
        return result

    async def rollback(self) -> None:
        """Also forget what was read, as a rollback does while a transaction is open."""
        await super().rollback()
        self.expire_all()

    async def stream(self, *args: Any, **kwargs: Any) -> Any:
        self.sync_session.info[_KEEP] = True  # its rows are still to come
        return await super().stream(*args, **kwargs)


class _SyncRequestSession(Session):
    """What a `RequestSession` drives; a class of its own to listen to."""


_KEEP = "keep_connection"


@event.listens_for(_SyncRequestSession, "do_orm_execute")
def keep_for_locks_and_writes(state: ORMExecuteState) -> None:
    # Raw SQL is not known to be a read either.
    if not state.is_select or getattr(state.statement, "_for_update_arg", None) is not None:
        state.session.info[_KEEP] = True


@event.listens_for(_SyncRequestSession, "after_flush")
def keep_for_flushed_rows(session: Session, _context: Any) -> None:
    session.info[_KEEP] = True


@event.listens_for(_SyncRequestSession, "after_transaction_end")
def transaction_over(session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_KEEP, None)


async def _yield_session() -> AsyncIterator[AsyncSession]:
    async with RequestSession(
        get_engine(), sync_session_class=_SyncRequestSession, expire_on_commit=False
    ) as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# "function": closed when the handler returns, not when the last byte of its answer is sent.
# A stream or a slow download would otherwise keep one of the few connections for as long as
# the client likes.
SessionDep = Annotated[AsyncSession, Depends(_yield_session, scope="function")]
session_dependency = _yield_session
