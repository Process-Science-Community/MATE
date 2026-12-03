"""DB resilience (04-state-storage §3.3, step S2): transient DB errors are 503 +
Retry-After for requests, retried for background work, and re-queued, not lost,
by the usage writer.

The Postgres side (real failover, terminated backends, read-only node) is in
``pg/test_failover.py``; here the transient error is injected into the real app,
session dependency and writer.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from asyncpg.exceptions import InternalClientError
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import exc as sa_exc
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db import engine as db_engine
from mate.api.db.engine import create_coord_engine, get_sessionmaker
from mate.api.db.models import AnalyticsEvent, Dashboard
from mate.api.db.resilience import (
    DatabaseUnavailable,
    is_transient_db_error,
    with_db_retry,
    with_db_retry_sync,
)
from mate.api.services import usage_recorder
from mate.api.services.usage_recorder import ServerEventDraft, enqueue_server_event

from .conftest import TEST_USER_ID, _override_current_user_for_tests


def _connection_lost() -> sa_exc.OperationalError:
    """What SQLAlchemy raises when the server went away under a pooled connection."""
    return sa_exc.OperationalError(
        "COMMIT", {}, ConnectionResetError("connection reset"), connection_invalidated=True
    )


@pytest.fixture
async def app() -> AsyncIterator[FastAPI]:
    from mate.api.main import create_app

    application = create_app()
    _override_current_user_for_tests(application)
    async with application.router.lifespan_context(application):
        yield application


async def _dashboard_count(name: str) -> int:
    async with get_sessionmaker()() as s:
        return (await s.execute(select(func.count()).where(Dashboard.name == name))).scalar_one()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_connection_lost, id="connection-invalidated"),
        pytest.param(lambda: DatabaseUnavailable("connect refused"), id="connect-failed"),
        pytest.param(lambda: sa_exc.TimeoutError("QueuePool limit"), id="pool-checkout-timeout"),
        pytest.param(
            lambda: InternalClientError(
                "cannot switch to state 15; another operation (2) is in progress"
            ),
            id="asyncpg-raw-after-terminate",
        ),
    ],
)
async def test_connection_loss_maps_to_503_with_retry_after(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, error: Callable[[], Exception]
) -> None:
    """A write whose commit hit a failover answers 503 + Retry-After (the web client
    and Istio retry it) instead of 500, and nothing was written. Goes through the real
    ``SessionDep`` (commit before the response) and the handlers ``create_app``
    installs."""

    async def _fail(self: AsyncSession) -> None:
        raise error()

    name = f"resil-{uuid.uuid4().hex[:8]}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        monkeypatch.setattr(AsyncSession, "commit", _fail)
        resp = await c.post("/api/v1/dashboards", json={"name": name})
        monkeypatch.undo()
    assert resp.status_code == 503, resp.text
    assert resp.headers["retry-after"] == "5"
    assert resp.json()["code"] == "db_unavailable"
    assert await _dashboard_count(name) == 0


async def test_non_transient_db_error_stays_500(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 503 mapping is for outages only: a constraint violation is a bug and must
    not be disguised as "retry shortly" (clients would retry a write forever)."""

    async def _fail(self: AsyncSession) -> None:
        raise sa_exc.IntegrityError("INSERT", {}, ValueError("duplicate key"))

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        monkeypatch.setattr(AsyncSession, "commit", _fail)
        resp = await c.post("/api/v1/dashboards", json={"name": "x"})
    assert resp.status_code == 500


async def test_failed_connect_is_transient_and_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused or silent Postgres endpoint (a Patroni switchover) fails within
    DB_CONNECT_TIMEOUT_S as ``DatabaseUnavailable``, instead of hanging a request for
    asyncpg's 60 s default or surfacing as a bare ``OSError`` (a 500)."""
    settings = db_engine.get_settings().model_copy(update={"db_connect_timeout_s": 0.3})
    monkeypatch.setattr(db_engine, "get_settings", lambda: settings)
    silent = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
    silent_port = silent.sockets[0].getsockname()[1]
    try:
        for port in (1, silent_port):  # nothing listening / accepts but never answers
            eng = create_coord_engine(f"postgresql+asyncpg://u:p@127.0.0.1:{port}/db")
            try:
                async with asyncio.timeout(5):
                    with pytest.raises(DatabaseUnavailable) as raised:
                        async with eng.connect():
                            pass
            finally:
                await eng.dispose()
            assert is_transient_db_error(raised.value)
    finally:
        silent.close()


def test_file_errors_are_not_db_outages() -> None:
    """A bare OSError counts only when the DB stack raised it: a missing file in a
    handler must stay a 500, not become "retry shortly"."""
    try:
        open("/nonexistent/mate-resilience")  # noqa: SIM115
    except OSError as exc:
        assert not is_transient_db_error(exc)
    else:  # pragma: no cover
        raise AssertionError("expected FileNotFoundError")


async def test_with_db_retry_retries_only_transient_errors_until_the_deadline() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise _connection_lost()
        return "done"

    assert await with_db_retry(flaky, op="t", base_delay_s=0.001) == "done"
    assert calls == 3

    calls = 0

    async def broken() -> None:
        nonlocal calls
        calls += 1
        raise ValueError("bug")

    with pytest.raises(ValueError):
        await with_db_retry(broken, op="t", base_delay_s=0.001)
    assert calls == 1  # a bug is not retried

    calls = 0

    async def down() -> None:
        nonlocal calls
        calls += 1
        raise _connection_lost()

    with pytest.raises(sa_exc.OperationalError):
        await with_db_retry(down, op="t", deadline_s=0.1, base_delay_s=0.001, max_delay_s=0.01)
    assert calls > 1  # retried, then gave up with the last error


def test_with_db_retry_sync_retries_transient_errors() -> None:
    calls = 0

    def flaky() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DatabaseUnavailable("down")
        return 7

    assert with_db_retry_sync(flaky, op="t", base_delay_s=0.001) == 7
    assert calls == 2


def _draft(name: str) -> ServerEventDraft:
    return ServerEventDraft(
        user_id=TEST_USER_ID,
        event_type="operation",
        event_name=name,
        path="/api/v1/x",
        duration_ms=1,
        properties=None,
    )


async def _event_count(name: str) -> int:
    async with get_sessionmaker()() as s:
        return (
            await s.execute(select(func.count()).where(AnalyticsEvent.event_name == name))
        ).scalar_one()


async def test_usage_batch_requeued_on_transient_error(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drain that hits a failover puts its batch back (in order) and the next drain
    writes it exactly once; a non-transient failure drops the batch, so one bad draft
    cannot wedge the writer forever."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await c.get("/api/v1/usage/config")  # seeds the consent row (enabled)
    await usage_recorder.flush_all(timeout=5)
    name = f"requeue-{uuid.uuid4().hex[:8]}"
    drafts = [_draft(name) for _ in range(3)]
    for d in drafts:
        enqueue_server_event(d)

    real = usage_recorder.persist_event_objects
    failures: list[Exception] = [_connection_lost()]

    async def fail_once(*args: Any, **kwargs: Any) -> None:
        if failures:
            raise failures.pop()
        await real(*args, **kwargs)

    monkeypatch.setattr(usage_recorder, "persist_event_objects", fail_once)
    with pytest.raises(sa_exc.OperationalError):
        await usage_recorder._drain_once()  # pyright: ignore[reportPrivateUsage]
    assert list(usage_recorder._pending) == drafts  # pyright: ignore[reportPrivateUsage]
    assert await usage_recorder.flush_all(timeout=5) == 3
    assert await _event_count(name) == 3

    poison = f"poison-{uuid.uuid4().hex[:8]}"
    enqueue_server_event(_draft(poison))
    failures.append(ValueError("bad draft"))
    with pytest.raises(ValueError):
        await usage_recorder._drain_once()  # pyright: ignore[reportPrivateUsage]
    assert not usage_recorder._pending  # pyright: ignore[reportPrivateUsage]
    assert await _event_count(poison) == 0


async def test_shutdown_flushes_queued_usage_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Events queued when the pod stops are written by the lifespan's final flush,
    not lost with the cancelled writer (04 §3.8.4)."""
    from mate.api.main import create_app

    # The writer loop never drains on its own here: only the shutdown flush can.
    monkeypatch.setattr(usage_recorder, "_DRAIN_INTERVAL_SECONDS", 3600.0)
    application = create_app()
    _override_current_user_for_tests(application)
    name = f"shutdown-{uuid.uuid4().hex[:8]}"
    async with (
        AsyncClient(transport=ASGITransport(app=application), base_url="http://t") as c,
        application.router.lifespan_context(application),
    ):
        await c.get("/api/v1/usage/config")
        enqueue_server_event(_draft(name))
    assert await _event_count(name) == 1
