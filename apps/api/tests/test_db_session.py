"""A request may not hold a database connection while it waits for something else.

On PostgreSQL the pool has ten. The tests run on a pool of one, so a request that asks for
a second connection while it keeps the first, or reads files with one in hand while others
need it, fails here instead of under load.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from mate.api.db import engine as db_engine
from mate.api.db.models import User
from mate.api.db.session import _yield_session

from .conftest import TEST_USER_ID
from .test_event_log_data import _seed_log


@pytest.fixture
async def one_connection(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The app's engine with a pool of a single connection."""

    def small(url: str, **settings: Any) -> Any:
        settings |= {"pool_size": 1, "max_overflow": 0, "pool_timeout": 3}
        settings.pop("poolclass", None)
        return create_async_engine(url, **settings)

    await db_engine.dispose_engine()
    monkeypatch.setattr(db_engine, "create_async_engine", small)
    yield db_engine.get_engine
    await db_engine.dispose_engine()


async def test_a_read_gives_the_connection_back_and_a_write_keeps_it(one_connection: Any) -> None:
    in_use = one_connection().pool.checkedout
    sessions = _yield_session()
    session = await anext(sessions)

    user = await session.get(User, TEST_USER_ID)
    assert user is not None
    now = user.created_at
    await session.scalar(select(User.id))
    assert in_use() == 0

    await session.execute(update(User).where(User.id == TEST_USER_ID).values(name="Changed"))
    await session.scalar(select(User.id))
    assert in_use() == 1  # still the same transaction
    await session.rollback()
    assert in_use() == 0

    # Another session writes; a rollback makes this one read it again.
    assert (seen := await session.get(User, TEST_USER_ID)) is not None
    async with db_engine.get_sessionmaker()() as other:
        await other.execute(update(User).where(User.id == TEST_USER_ID).values(name="Newer"))
        await other.commit()
    await session.rollback()
    assert (again := await session.get(User, TEST_USER_ID)) is seen and again.name == "Newer"

    # Flushed by the SELECT, and undone with everything else.
    session.add(User(id="half-done", created_at=now, last_seen_at=now))
    assert await session.scalar(select(User.id).where(User.id == "half-done")) == "half-done"
    await session.rollback()
    assert await session.get(User, "half-done") is None

    await session.get(User, TEST_USER_ID, with_for_update=True, populate_existing=True)
    assert in_use() == 1
    await sessions.aclose()
    assert in_use() == 0


async def test_requests_of_a_page_share_one_connection(
    one_connection: Any, client: AsyncClient
) -> None:
    log_id = await _seed_log(client)
    base = f"/api/v1/event-logs/{log_id}"
    board = await client.post("/api/v1/dashboards", json={"name": "B", "event_log_id": log_id})
    assert board.status_code == 201, board.text

    reads = [
        "/api/v1/event-logs",
        "/api/v1/modules",
        f"/api/v1/modules?log_id={log_id}",
        "/api/v1/jobs",
        "/api/v1/dashboards",
        f"/api/v1/dashboards/{board.json()['id']}",
        "/api/v1/sharing/shared-with-me",
        base,
        f"{base}/events",
        f"{base}/variants",
        f"{base}/activities",
        f"{base}/time-bounds",
        f"{base}/data-quality",
        f"{base}/module-runs",
        f"{base}/edits",
        f"{base}/columns/activity/values",
    ]
    answers = await asyncio.gather(*(client.get(path) for path in reads * 2))
    assert {a.status_code for a in answers} == {200}

    edit = await client.patch(f"{base}/events/0", json={"field": "activity", "value": "X"})
    assert edit.status_code == 200, edit.text
    kept = await client.put(f"{base}/active-filter", json={"active_filter": None})
    assert kept.status_code == 200, kept.text
    assert (await client.delete(base)).status_code == 204
