"""All-requests usage middleware + batched server-event writer.

The middleware never touches the DB on the request path - it enqueues drafts
that the background writer persists (consent-gated, objects materialised).
Exercised here without HTTP: the auth override in tests bypasses the real
``get_current_user`` that stamps ``scope.state.user_id``, so we drive
``_enqueue`` and the drain directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID
from .usage_helpers import accept_notice, purge_usage, stored_events

LOG_ID = "01a1c648-b005-7206-9eaa-b764228a3076"


def test_excluded_paths() -> None:
    from mate.api.middleware.usage import _excluded

    assert _excluded("OPTIONS", "/api/v1/event-logs")
    assert _excluded("HEAD", "/api/v1/event-logs")
    assert _excluded("POST", "/api/v1/usage/sync")
    assert _excluded("GET", "/api/v1/events")
    assert _excluded("GET", "/api/v1/admin/insights/overview")
    assert _excluded("GET", "/api/v1/jobs/abc/stream")
    assert _excluded("GET", "/health")
    assert not _excluded("GET", "/api/v1/event-logs")
    assert not _excluded("DELETE", "/api/v1/event-logs/abc")
    assert not _excluded("GET", "/api/v1/jobs/abc")


def test_business_op_names_kept() -> None:
    from mate.api.middleware.usage import _match_op

    assert _match_op("POST", "/api/v1/ai/chat") == "ai_chat"
    assert _match_op("DELETE", "/api/v1/event-logs/x") == "process_deleted"
    assert _match_op("GET", "/api/v1/event-logs") is None


@pytest.mark.asyncio
async def test_enqueued_request_becomes_operation_event(client: AsyncClient) -> None:
    await accept_notice(client)

    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import AnalyticsEvent, AnalyticsEventObject
    from mate.api.middleware.usage import UsageTrackingMiddleware
    from mate.api.services.usage_recorder import flush_pending_for_tests

    mw = UsageTrackingMiddleware(app=None)
    scope = {
        "route": SimpleNamespace(path_format="/api/v1/event-logs/{log_id}"),
        "path_params": {"log_id": LOG_ID},
    }
    mw._enqueue(scope, "GET", f"/api/v1/event-logs/{LOG_ID}", TEST_USER_ID, 200, 42)
    await flush_pending_for_tests()

    sm = get_sessionmaker()
    async with sm() as session:
        row = (
            await session.execute(
                select(AnalyticsEvent).where(
                    AnalyticsEvent.user_id == TEST_USER_ID,
                    AnalyticsEvent.event_name == "GET /api/v1/event-logs/{log_id}",
                )
            )
        ).scalar_one()
        assert row.source == "server"
        assert row.event_type == "operation"
        assert row.duration_ms == 42
        assert row.properties is not None
        assert row.properties["path_params"] == {"log_id": LOG_ID}

        # The path param materialised as an OCEL resource object.
        e2o = (
            await session.execute(
                select(AnalyticsEventObject.object_id).where(
                    AnalyticsEventObject.event_id == row.id
                )
            )
        ).all()
        object_ids = {str(oid) for (oid,) in e2o}
        assert f"log:{LOG_ID}" in object_ids
        assert "app:mate-api" in object_ids


async def test_address_parts_that_are_not_ids_are_not_stored(client: AsyncClient) -> None:
    """A dataset's name and a variant are content; the route says what was called."""
    from mate.api.middleware.usage import UsageTrackingMiddleware
    from mate.api.services.usage_recorder import flush_pending_for_tests

    await accept_notice(client)
    template = "/api/v1/hub/datasets/{namespace}/{name}"
    scope = {
        "route": SimpleNamespace(path_format=template),
        "path_params": {"namespace": "acme", "name": "layoffs"},
    }
    UsageTrackingMiddleware(app=None)._enqueue(
        scope, "GET", "/api/v1/hub/datasets/acme/layoffs", TEST_USER_ID, 200, 1
    )
    await flush_pending_for_tests()
    [row] = await stored_events(TEST_USER_ID)
    assert row.path == "/api/v1/hub/datasets/*/*"
    assert row.properties == {"method": "GET", "status": 200, "route": template}


async def test_privacy_signal_keeps_a_request_out(client: AsyncClient) -> None:
    from mate.api.middleware.usage import UsageTrackingMiddleware
    from mate.api.services.usage_recorder import flush_pending_for_tests

    config = await accept_notice(client)
    assert config["enabled"], config

    async def app(scope, receive, send) -> None:
        scope.setdefault("state", {})["user_id"] = TEST_USER_ID

    middleware = UsageTrackingMiddleware(app)
    for headers in ([(b"sec-gpc", b"1")], [(b"dnt", b"1")], [(b"dnt", b"0")]):
        scope = {"type": "http", "method": "GET", "path": "/api/v1/modules", "headers": headers}
        await middleware(scope, None, None)
    await flush_pending_for_tests()
    assert len(await stored_events(TEST_USER_ID)) == 1


async def test_a_clock_step_back_does_not_lose_events(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clock synchronisation can set the time back between the opt-in and the next request."""
    from mate.api.services import usage_config
    from mate.api.services.usage_recorder import (
        ServerEventDraft,
        enqueue_server_event,
        flush_pending_for_tests,
    )

    before = ServerEventDraft(TEST_USER_ID, "operation", "GET /before", "/x", 1, None)
    await accept_notice(client)

    class SteppedBack(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(seconds=1)

    monkeypatch.setattr(usage_config, "datetime", SteppedBack)
    enqueue_server_event(before)
    enqueue_server_event(ServerEventDraft(TEST_USER_ID, "operation", "GET /x", "/x", 1, None))
    await flush_pending_for_tests()
    assert [e.event_name for e in await stored_events(TEST_USER_ID)] == ["GET /x"]


async def test_the_writer_stores_events_without_a_flush(client: AsyncClient) -> None:
    """Its wake-up signal must belong to the loop the app runs in now."""
    from mate.api.services import usage_recorder

    await accept_notice(client)
    for _ in range(usage_recorder._DRAIN_BATCH):  # a full batch wakes it at once
        usage_recorder.enqueue_server_event(
            usage_recorder.ServerEventDraft(TEST_USER_ID, "operation", "GET /x", "/x", 1, None)
        )
    async with asyncio.timeout(10):
        while usage_recorder._pending:
            await asyncio.sleep(0.01)
    await usage_recorder.flush_pending_for_tests()  # waits for the write in progress
    assert len(await stored_events(TEST_USER_ID)) == usage_recorder._DRAIN_BATCH


async def test_a_deleted_account_does_not_cost_others_their_events(client: AsyncClient) -> None:
    """The queue holds events of several accounts; one of them may be gone by now."""
    from mate.api.services.usage_recorder import (
        ServerEventDraft,
        enqueue_server_event,
        flush_pending_for_tests,
    )

    await accept_notice(client)
    for user_id in ("99999999-0000-7000-8000-000000000000", TEST_USER_ID):
        enqueue_server_event(ServerEventDraft(user_id, "operation", "GET /x", "/x", 1, None))
    await flush_pending_for_tests()
    assert len(await stored_events(TEST_USER_ID)) == 1


@pytest.fixture(autouse=True)
async def _clean(client: AsyncClient) -> AsyncIterator[None]:
    await purge_usage(TEST_USER_ID)
    yield
    await purge_usage(TEST_USER_ID)
