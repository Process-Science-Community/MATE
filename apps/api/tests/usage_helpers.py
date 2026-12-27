"""What the usage-log tests share: rows, consent and a clean slate for one account."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient

SESSION_ID = "11111111-2222-4333-8444-555555555555"


def event(event_type: str = "click", name: str = "click", **extra: Any) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "event_name": name,
        "occurred_at": datetime.now(UTC).isoformat(),
        "path": "/processes",
        "properties": {"kind": "click", "target": {"tag": "button"}},
        **extra,
    }


def batch(anon_user_id: str, *events: dict[str, Any], **session: Any) -> dict[str, Any]:
    return {
        "session": {
            "id": SESSION_ID,
            "anon_user_id": anon_user_id,
            "started_at": datetime.now(UTC).isoformat(),
            "ua_class": "desktop",
            **session,
        },
        "events": list(events) or [event()],
    }


async def accept_notice(client: AsyncClient, *, enabled: bool = True) -> dict[str, Any]:
    """Answer the tracking notice like the web app does. Returns the config."""
    resp = await client.put(
        "/api/v1/usage/config", json={"enabled": enabled, "notice_acknowledged": True}
    )
    assert resp.status_code == 200, resp.text
    config = resp.json()
    assert config["enabled"] is enabled or config["tracking_exempt"], config
    return config


async def stored_events(user_id: str) -> list[Any]:
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import AnalyticsEvent

    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            select(AnalyticsEvent)
            .where(AnalyticsEvent.user_id == user_id)
            .order_by(AnalyticsEvent.id)
        )
        return list(rows)


async def purge_usage(*user_ids: str) -> None:
    """Drop the accounts' usage rows and choice.

    Other tests record events for the shared test user (jobs, MCP calls), so tests that
    count rows start and end clean.
    """
    from sqlalchemy import delete

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import (
        AnalyticsEvent,
        AnalyticsObject,
        AnalyticsObjectRelation,
        AnalyticsSession,
        UserSetting,
    )
    from mate.api.services.tracking_exemption import TRACKING_EXEMPT_KEY
    from mate.api.services.usage_config import ANALYTICS_CONFIG_KEY
    from mate.api.services.usage_recorder import discard_pending

    for user_id in user_ids:
        discard_pending(user_id)
    async with get_sessionmaker()() as session:
        for model in (AnalyticsEvent, AnalyticsObject, AnalyticsObjectRelation, AnalyticsSession):
            await session.execute(delete(model).where(model.user_id.in_(user_ids)))
        await session.execute(
            delete(UserSetting).where(
                UserSetting.user_id.in_(user_ids),
                UserSetting.key.in_([ANALYTICS_CONFIG_KEY, TRACKING_EXEMPT_KEY]),
            )
        )
        await session.commit()
