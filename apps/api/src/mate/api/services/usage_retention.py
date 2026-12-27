"""How long usage events stay, and the clean-up of rows older versions stored.

``prune_usage`` deletes what is older than ``USAGE_RETENTION_DAYS`` (90 by default), or
than the shorter time an account chose. It covers every account, also those that never
opened the app again.

``sanitize_stored_usage`` runs once per ``SANITIZER_VERSION``: versions of MATE before the
allowlist (``usage_sanitizer``) stored typed text, clicked labels and page addresses, and
this rewrites those rows to what would be stored today. It works through the table in
batches and remembers its position, so a restart continues where it stopped.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mate.api.config import get_settings
from mate.api.db.batches import delete_in_batches
from mate.api.db.models import (
    AnalyticsEvent,
    AnalyticsEventObject,
    AnalyticsObject,
    AnalyticsObjectRelation,
    AnalyticsSession,
    SystemSetting,
    UserSetting,
)
from mate.api.services import usage_sanitizer as clean
from mate.api.services.usage_config import ANALYTICS_CONFIG_KEY, parse_config

log = structlog.get_logger("retention.usage")

Sessions = async_sessionmaker[AsyncSession]

# Raise when the sanitizer drops something it used to keep: stored rows are rewritten once.
SANITIZER_VERSION = 1
SANITIZED_KEY = "usage.sanitized"
_SCRUB_BATCH = 1000


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def prune_usage(session: AsyncSession) -> int:
    """Delete expired usage data of every account. Returns the number of events removed."""
    limit = get_settings().usage_retention_days
    removed = await _prune_before(session, _now() - timedelta(days=limit), user_id=None)
    rows = await session.execute(
        select(UserSetting.user_id, UserSetting.value_json).where(
            UserSetting.key == ANALYTICS_CONFIG_KEY
        )
    )
    shorter = {
        str(user_id): days
        for user_id, value in rows
        if (days := parse_config(value).retention_days) and days < limit
    }
    for user_id, days in shorter.items():
        removed += await _prune_before(session, _now() - timedelta(days=days), user_id=user_id)
    return removed


async def _prune_before(session: AsyncSession, cutoff: datetime, *, user_id: str | None) -> int:
    def of_user(model: Any) -> list[Any]:
        return [] if user_id is None else [model.user_id == user_id]

    # Links between events and objects go with their event (ON DELETE CASCADE).
    removed = await delete_in_batches(
        session, AnalyticsEvent, [AnalyticsEvent.occurred_at < cutoff, *of_user(AnalyticsEvent)]
    )
    await delete_in_batches(
        session,
        AnalyticsSession,
        [AnalyticsSession.last_seen_at < cutoff, *of_user(AnalyticsSession)],
    )
    await delete_in_batches(
        session, AnalyticsObject, [AnalyticsObject.last_seen_at < cutoff, *of_user(AnalyticsObject)]
    )
    await _drop_dangling_relations(session, of_user(AnalyticsObjectRelation))
    return removed


async def _drop_dangling_relations(session: AsyncSession, of_user: list[Any]) -> None:
    relation = AnalyticsObjectRelation

    def missing(object_id: Any) -> Any:
        return ~exists().where(
            and_(
                AnalyticsObject.user_id == relation.user_id, AnalyticsObject.object_id == object_id
            )
        )

    await delete_in_batches(
        session,
        relation,
        [or_(missing(relation.src_object_id), missing(relation.tgt_object_id)), *of_user],
    )


# --------------------------------------------------------------------------
# Rows from before the allowlist
# --------------------------------------------------------------------------


def _sanitized(event: AnalyticsEvent) -> dict[str, Any]:
    """The column values the event would have if it were recorded today."""
    props = event.properties if isinstance(event.properties, dict) else {}
    received = event.server_received_at
    values: dict[str, Any] = {
        "referrer": None,
        "locale": clean.safe_locale(event.locale),
        "tz": clean.safe_tz(event.tz),
        "ua_class": clean.safe_ua_class(event.ua_class),
        # A browser clock ahead of ours would keep the row past its time.
        "occurred_at": min(event.occurred_at, received) if received else event.occurred_at,
    }
    if event.source == "server":
        route = props.get("route")
        values["properties"] = clean.safe_server_properties(props)
        values["path"] = (
            clean.safe_route_path(route, props.get("path_params"))
            if isinstance(route, str) and route.startswith("/")
            else None
        )
    else:
        name, properties = clean.safe_client_event(event.event_type, event.event_name, props)
        values |= {
            "event_name": name,
            "properties": properties,
            "path": clean.safe_page_path(event.path),
        }
    return values


def _content_id(object_id: Any) -> Any:
    """Element objects of older versions: digests of a label and dom id, stored beside them.

    Told by their prefix, not their age: the app records clicks while this runs.
    """
    return or_(object_id.like("elem:%"), object_id.like("group:%"))


async def sanitize_stored_usage(sessions: Sessions, *, batch: int = _SCRUB_BATCH) -> int:
    """Remove content from rows an older version stored. Returns how many were rewritten."""
    async with sessions() as session:
        marker = await session.get(SystemSetting, SANITIZED_KEY)
        state: dict[str, Any] = {}
        if marker is not None and isinstance(marker.value_json, dict):
            state = dict(marker.value_json)
        if state.get("version") != SANITIZER_VERSION:
            # Everything stored from here on is clean already.
            last = await session.scalar(select(func.max(AnalyticsEvent.id)))
            state = {
                "version": SANITIZER_VERSION,
                "started_at": _now().isoformat(),
                "through_id": int(last or 0),
                "position": 0,
                "done": False,
            }
            await _save_state(session, state)
    if state["done"]:
        return 0

    rewritten = 0
    while state["position"] < state["through_id"]:
        async with sessions() as session:
            events = list(
                await session.scalars(
                    select(AnalyticsEvent)
                    .where(
                        AnalyticsEvent.id > state["position"],
                        AnalyticsEvent.id <= state["through_id"],
                    )
                    .order_by(AnalyticsEvent.id)
                    .limit(batch)
                )
            )
            if not events:
                break
            for event in events:
                changed = {
                    column: value
                    for column, value in _sanitized(event).items()
                    if getattr(event, column) != value
                }
                for column, value in changed.items():
                    setattr(event, column, value)
                rewritten += bool(changed)
            await session.execute(
                delete(AnalyticsEventObject).where(
                    AnalyticsEventObject.event_id.in_([event.id for event in events]),
                    _content_id(AnalyticsEventObject.object_id),
                )
            )
            state["position"] = events[-1].id
            await _save_state(session, state)
        await asyncio.sleep(0)

    started = datetime.fromisoformat(state["started_at"])
    async with sessions() as session:
        await delete_in_batches(session, AnalyticsObject, [_content_id(AnalyticsObject.object_id)])
        await _drop_dangling_relations(session, [])
        for row in await session.scalars(
            select(AnalyticsSession).where(AnalyticsSession.started_at < started)
        ):
            row.entry_path = clean.safe_page_path(row.entry_path)
        state["done"] = True
        await _save_state(session, state)
    if rewritten:
        log.info("retention.usage_content_removed", events=rewritten)
    return rewritten


async def _save_state(session: AsyncSession, state: dict[str, Any]) -> None:
    row = await session.get(SystemSetting, SANITIZED_KEY)
    if row is None:
        session.add(SystemSetting(key=SANITIZED_KEY, value_json=dict(state)))
    else:
        row.value_json = dict(state)
    await session.commit()


__all__ = ["SANITIZED_KEY", "SANITIZER_VERSION", "prune_usage", "sanitize_stored_usage"]
