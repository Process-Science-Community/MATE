"""FastAPI dependency that yields a scoped AsyncSession per request."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.engine import get_sessionmaker


async def _yield_session() -> AsyncIterator[AsyncSession]:
    sm = get_sessionmaker()
    async with sm() as session:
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
