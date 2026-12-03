"""FastAPI dependency that yields a scoped AsyncSession per request.

``scope="function"``: the session commits (or rolls back) and closes when the
path operation returns, **before** the response is sent. FastAPI's default for
yield dependencies (``"request"``) runs the teardown after the response: a
commit that failed (e.g. during a database failover) then reached the client as
a 2xx for a write that never happened, or as a dropped connection, and every
streaming response (SSE) held its pooled connection until the stream ended.
"""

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


SessionDep = Annotated[AsyncSession, Depends(_yield_session, scope="function")]
session_dependency = _yield_session
