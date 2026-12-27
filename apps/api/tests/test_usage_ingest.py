"""Who is recorded: the notice, the opt-out, and the checks that do not trust the browser.

Nothing is stored before the account answered the notice, and nothing after it switched
tracking off, whatever the browser sends and whichever recorder writes.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID
from .usage_helpers import accept_notice, batch, event, purge_usage, stored_events


@pytest.fixture(autouse=True)
async def _clean(client: AsyncClient) -> AsyncIterator[None]:
    await purge_usage(TEST_USER_ID)
    yield
    await purge_usage(TEST_USER_ID)


@pytest.fixture
def onboarding_mode() -> Iterator[object]:
    """Set ``USER_TRACKING_ONBOARDING`` for one test: ``onboarding_mode("off")``."""
    from mate.api import config as cfg

    prev = os.environ.get("USER_TRACKING_ONBOARDING")

    def _set(value: str | None) -> None:
        if value is None:
            os.environ.pop("USER_TRACKING_ONBOARDING", None)
        else:
            os.environ["USER_TRACKING_ONBOARDING"] = value
        cfg.get_settings.cache_clear()

    yield _set
    _set(prev)


async def _sync(client: AsyncClient, seed: str, **kw: object) -> int:
    return (await client.post("/api/v1/usage/sync", json=batch(seed), **kw)).status_code  # type: ignore[arg-type]


async def test_nothing_is_recorded_before_the_notice_is_answered(client: AsyncClient) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.services.usage_recorder import record_server_event

    cfg = (await client.get("/api/v1/usage/config")).json()
    assert cfg["notice_required"] is True
    assert cfg["onboarding_mode"] == "on"
    assert cfg["enabled"] is False
    # A browser that ignores the answer, and one that asks for tracking without the notice.
    assert await _sync(client, cfg["anon_user_id_seed"]) == 204
    put = await client.put("/api/v1/usage/config", json={"enabled": True})
    assert put.json()["enabled"] is False
    assert await _sync(client, cfg["anon_user_id_seed"]) == 204
    async with get_sessionmaker()() as session:
        await record_server_event(session, user_id=TEST_USER_ID, event_name="import")
    assert await stored_events(TEST_USER_ID) == []


async def test_opt_out_stops_every_recorder_at_once(client: AsyncClient) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.services.usage_recorder import (
        ServerEventDraft,
        enqueue_server_event,
        flush_pending_for_tests,
        record_server_event,
    )

    cfg = await accept_notice(client)
    assert cfg["enabled"] is True and cfg["notice_required"] is False
    assert await _sync(client, cfg["anon_user_id_seed"]) == 202
    assert len(await stored_events(TEST_USER_ID)) == 1

    # Queued while tracking was on, written after it was switched off: dropped.
    enqueue_server_event(ServerEventDraft(TEST_USER_ID, "operation", "GET /x", "/x", 1, None))
    off = (await client.put("/api/v1/usage/config", json={"enabled": False})).json()
    assert off["enabled"] is False and off["notice_required"] is False
    await flush_pending_for_tests()
    async with get_sessionmaker()() as session:
        await record_server_event(session, user_id=TEST_USER_ID, event_name="import")
    assert await _sync(client, cfg["anon_user_id_seed"]) == 204
    assert len(await stored_events(TEST_USER_ID)) == 1

    on = (await client.put("/api/v1/usage/config", json={"enabled": True})).json()
    assert on["enabled"] is True


async def test_the_first_batches_of_a_visit_may_arrive_together(client: AsyncClient) -> None:
    """The timer's batch and the one a closing page sends both open the same session."""
    seed = (await accept_notice(client))["anon_user_id_seed"]
    assert await asyncio.gather(*(_sync(client, seed) for _ in range(20))) == [202] * 20
    assert len(await stored_events(TEST_USER_ID)) == 20
    summary = (await client.get("/api/v1/usage/summary")).json()
    assert summary["total_sessions"] == 1


async def test_requests_made_before_the_answer_are_not_recorded_afterwards(
    client: AsyncClient,
) -> None:
    """The page load that showed the notice is still in the writer's queue when it is
    answered; accepting must not make it count."""
    from mate.api.services.usage_recorder import (
        ServerEventDraft,
        enqueue_server_event,
        flush_pending_for_tests,
    )

    enqueue_server_event(ServerEventDraft(TEST_USER_ID, "operation", "GET /before", "/", 1, None))
    await accept_notice(client)
    enqueue_server_event(ServerEventDraft(TEST_USER_ID, "operation", "GET /after", "/", 1, None))
    await flush_pending_for_tests()
    assert [e.event_name for e in await stored_events(TEST_USER_ID)] == ["GET /after"]


async def test_accounts_from_before_the_notice_are_asked_once(client: AsyncClient) -> None:
    """Older versions stored ``enabled`` without asking (GET wrote the default)."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting
    from mate.api.services.usage_config import ANALYTICS_CONFIG_KEY

    seed = "0f0f0f0f-1111-4222-8333-444444444444"
    async with get_sessionmaker()() as session:
        session.add(
            UserSetting(
                user_id=TEST_USER_ID,
                key=ANALYTICS_CONFIG_KEY,
                value_json={
                    "enabled": True,
                    "retention_days": None,
                    "opted_in_at": "2026-01-01T00:00:00",
                    "anon_user_id_seed": seed,
                },
            )
        )
        await session.commit()
    cfg = (await client.get("/api/v1/usage/config")).json()
    assert cfg["notice_required"] is True and cfg["enabled"] is False
    assert cfg["anon_user_id_seed"] == seed
    assert (await accept_notice(client, enabled=False))["notice_required"] is False
    assert (await client.get("/api/v1/usage/config")).json()["notice_required"] is False


@pytest.mark.parametrize(
    ("value", "mode", "recorded"), [("off", "off", False), ("force", "on", True)]
)
async def test_policy_decides_the_default_never_the_answer(
    client: AsyncClient, onboarding_mode, value: str, mode: str, recorded: bool
) -> None:
    """``force`` in an old .env no longer means "no opt-out"."""
    onboarding_mode(value)
    acknowledged = await client.put("/api/v1/usage/config", json={"notice_acknowledged": True})
    assert acknowledged.json()["onboarding_mode"] == mode
    assert acknowledged.json()["enabled"] is recorded
    for enabled in (True, False):
        put = await client.put("/api/v1/usage/config", json={"enabled": enabled})
        assert put.json()["enabled"] is enabled


async def test_browser_privacy_signal_is_honoured(client: AsyncClient) -> None:
    cfg = await accept_notice(client)
    for header in ("Sec-GPC", "DNT"):
        assert await _sync(client, cfg["anon_user_id_seed"], headers={header: "1"}) == 204
    assert await stored_events(TEST_USER_ID) == []


async def test_stale_pseudonym_is_dropped(client: AsyncClient) -> None:
    """A tab still open after "delete my usage data" keeps sending the old pseudonym."""
    old = (await accept_notice(client))["anon_user_id_seed"]
    assert await _sync(client, old) == 202
    wiped = (await client.delete("/api/v1/usage/sync")).json()
    assert wiped["deleted_events"] == 1
    assert await _sync(client, old) == 204
    assert await _sync(client, wiped["new_anon_user_id_seed"]) == 202
    assert len(await stored_events(TEST_USER_ID)) == 1


async def test_event_time_cannot_outlive_retention(client: AsyncClient) -> None:
    """Retention counts from the event's time, which the browser supplies."""
    seed = (await accept_notice(client))["anon_user_id_seed"]
    future = (datetime.now(UTC) + timedelta(days=5000)).isoformat()
    resp = await client.post("/api/v1/usage/sync", json=batch(seed, event(occurred_at=future)))
    assert resp.status_code == 202
    [row] = await stored_events(TEST_USER_ID)
    assert row.occurred_at <= row.server_received_at


async def test_first_requests_in_parallel_agree_on_one_pseudonym(client: AsyncClient) -> None:
    import asyncio

    replies = await asyncio.gather(*(client.get("/api/v1/usage/config") for _ in range(6)))
    assert {r.status_code for r in replies} == {200}
    assert len({r.json()["anon_user_id_seed"] for r in replies}) == 1


async def test_own_retention_is_only_ever_shorter(client: AsyncClient) -> None:
    async def put(days: int) -> int:
        resp = await client.put("/api/v1/usage/config", json={"retention_days": days})
        return resp.json()["retention_days"]

    assert await put(30) == 30
    assert await put(3000) == 90
