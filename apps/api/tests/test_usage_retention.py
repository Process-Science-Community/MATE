"""The daily clean-up: usage rows expire, old rows lose their content, one step cannot
stop another. Only the last test starts the app: its own clean-up would race the others."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from .conftest import TEST_USER_ID, seed_users
from .usage_helpers import purge_usage, stored_events

OTHER_ID = "00000000-0000-7000-8000-0000000000e1"
SECRET = "Kuendigung Mustermann"
LOG_ID = "01a1c648-b005-7206-9eaa-b764228a3076"


@pytest.fixture(autouse=True)
async def _clean() -> AsyncIterator[None]:
    await seed_users((OTHER_ID,))
    await purge_usage(TEST_USER_ID, OTHER_ID)
    yield
    await purge_usage(TEST_USER_ID, OTHER_ID)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _row(user_id: str, days_old: float, **values: Any) -> Any:
    from mate.api.db.models import AnalyticsEvent

    at = _now() - timedelta(days=days_old)
    defaults: dict[str, Any] = {
        "user_id": user_id,
        "session_id": "s",
        "anon_user_id": "a",
        "source": "client",
        "event_type": "click",
        "event_name": "click",
        "occurred_at": at,
        "server_received_at": at,
    }
    return AnalyticsEvent(**defaults | values)


async def _add(*rows: Any) -> None:
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        session.add_all(rows)
        await session.commit()


async def _count(model: Any, user_id: str) -> int:
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        where = model.user_id == user_id
        return int(await session.scalar(select(func.count()).select_from(model).where(where)) or 0)


async def _object_ids(model: Any, user_id: str) -> set[str]:
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        rows = await session.scalars(select(model.object_id).where(model.user_id == user_id))
        return set(rows)


async def test_events_expire_for_every_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also for accounts without a stored choice, the only ones the old job skipped, and in
    more than one batch."""
    from mate.api.db import batches
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import (
        AnalyticsEventObject,
        AnalyticsObject,
        AnalyticsObjectRelation,
        AnalyticsSession,
    )
    from mate.api.services.usage_retention import prune_usage

    old = _now() - timedelta(days=91)
    recent = _now() - timedelta(days=89)
    await _add(*[_row(OTHER_ID, 91) for _ in range(12)], _row(OTHER_ID, 89))
    [first, *_] = await stored_events(OTHER_ID)
    await _add(
        AnalyticsEventObject(event_id=first.id, object_id="job:x", qualifier="r", user_id=OTHER_ID),
        *[
            AnalyticsSession(
                id=f"session-{at.day}-{at.month}",
                user_id=OTHER_ID,
                anon_user_id="a",
                started_at=at,
                last_seen_at=at,
            )
            for at in (old, recent)
        ],
        *[
            AnalyticsObject(
                user_id=OTHER_ID,
                object_id=object_id,
                object_type="job",
                first_seen_at=at,
                last_seen_at=at,
            )
            for object_id, at in (("old", old), ("new", recent), ("app", recent))
        ],
    )
    await _add(
        *[
            AnalyticsObjectRelation(
                user_id=OTHER_ID, src_object_id=src, tgt_object_id=tgt, qualifier="part_of"
            )
            for src, tgt in (("old", "app"), ("app", "old"), ("new", "app"))
        ]
    )
    monkeypatch.setattr(batches, "BATCH_ROWS", 5)
    async with get_sessionmaker()() as session:
        assert await prune_usage(session) == 12
    assert len(await stored_events(OTHER_ID)) == 1
    assert await _count(AnalyticsEventObject, OTHER_ID) == 0
    assert await _count(AnalyticsSession, OTHER_ID) == 1
    assert await _count(AnalyticsObject, OTHER_ID) == 2
    assert await _count(AnalyticsObjectRelation, OTHER_ID) == 1


async def test_a_shorter_choice_applies_to_its_account_only() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.services.usage_config import UsageConfig, save_config
    from mate.api.services.usage_retention import prune_usage

    async with get_sessionmaker()() as session:
        await save_config(session, TEST_USER_ID, UsageConfig(retention_days=7))
    await _add(_row(TEST_USER_ID, 8), _row(TEST_USER_ID, 6), _row(OTHER_ID, 8))
    async with get_sessionmaker()() as session:
        assert await prune_usage(session) == 1
    assert len(await stored_events(TEST_USER_ID)) == 1
    assert len(await stored_events(OTHER_ID)) == 1


async def _reset_scrub() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import SystemSetting
    from mate.api.services.usage_retention import SANITIZED_KEY

    async with get_sessionmaker()() as session:
        marker = await session.get(SystemSetting, SANITIZED_KEY)
        if marker is not None:
            await session.delete(marker)
            await session.commit()


async def test_rows_of_older_versions_lose_their_content() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import AnalyticsEventObject, AnalyticsObject
    from mate.api.services.analytics_objects import (
        derive_client_objects,
        persist_event_objects,
    )
    from mate.api.services.usage_retention import sanitize_stored_usage

    target = {"tag": "input", "label": SECRET, "text": SECRET, "id": SECRET}
    await _add(
        _row(
            TEST_USER_ID,
            1,
            path=f"/processes/{LOG_ID}/variants/{SECRET}",
            referrer=f"https://x.example/{SECRET}",
            properties={
                "kind": "click",
                "text": SECRET,
                "target": target,
                "activity": f'click "{SECRET}"',
            },
        ),
        _row(
            TEST_USER_ID,
            1,
            event_type="input",
            event_name="input_change",
            properties={"kind": "input", "input_value": SECRET, "state": {"value": SECRET}},
            # A browser clock two years ahead would have kept it that much longer.
            occurred_at=_now() + timedelta(days=730),
        ),
        _row(
            TEST_USER_ID,
            1,
            source="server",
            event_type="operation",
            event_name="GET /api/v1/hub/datasets/{namespace}/{name}",
            path=f"/api/v1/hub/datasets/acme/{SECRET}",
            properties={
                "method": "GET",
                "status": 200,
                "route": "/api/v1/hub/datasets/{namespace}/{name}",
                "path_params": {"namespace": "acme", "name": SECRET},
            },
        ),
    )
    first = (await stored_events(TEST_USER_ID))[0]
    seen = _now() - timedelta(days=1)
    await _add(
        AnalyticsObject(
            user_id=TEST_USER_ID,
            object_id="elem:0123456789abcdef",
            object_type="ui_element",
            attrs={"label": SECRET},
            first_seen_at=seen,
            last_seen_at=seen,
        ),
        AnalyticsEventObject(
            event_id=first.id,
            object_id="elem:0123456789abcdef",
            qualifier="target",
            user_id=TEST_USER_ID,
        ),
    )
    # A click the new version records before the clean-up gets to run keeps its element.
    async with get_sessionmaker()() as session:
        refs, relations = derive_client_objects(
            path="/processes",
            properties={"selector": "main>button", "target": {"tag": "button"}},
            anon_user_id="a",
            ua_class="desktop",
        )
        await persist_event_objects(
            session, user_id=TEST_USER_ID, event_refs=[(first.id, refs)], relations=relations
        )
        await session.commit()
    await _reset_scrub()
    # Two rows a round: the position has to carry over.
    assert await sanitize_stored_usage(get_sessionmaker(), batch=2) == 3

    click, field, request = await stored_events(TEST_USER_ID)
    assert click.path == f"/processes/{LOG_ID}/variants/*"
    assert click.referrer is None
    assert click.properties == {
        "kind": "click",
        "target": {"tag": "input"},
        "activity": "click input",
    }
    assert field.properties == {"kind": "input", "activity": "change field"}
    assert field.occurred_at == field.server_received_at
    assert request.path == "/api/v1/hub/datasets/*/*"
    assert "path_params" not in request.properties
    recorded = {ref.object_id for ref in refs}
    assert await _object_ids(AnalyticsObject, TEST_USER_ID) == recorded
    assert await _object_ids(AnalyticsEventObject, TEST_USER_ID) == recorded
    # Done once: the next daily run does not read the table again.
    assert await sanitize_stored_usage(get_sessionmaker()) == 0


async def test_a_failing_step_does_not_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import SystemSetting
    from mate.api.services import retention

    async def broken(_session: Any) -> int:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(retention, "prune_usage", broken)
    outcome = await retention.run_retention(get_sessionmaker())
    assert outcome["usage_events"] is None
    assert outcome["jobs"] is not None and outcome["staged_uploads"] is not None
    async with get_sessionmaker()() as session:
        row = await session.get(SystemSetting, retention.LAST_RUN_KEY)
    assert row is not None and isinstance(row.value_json, dict)
    assert row.value_json["removed"]["usage_events"] is None


async def test_cleanup_runs_at_startup() -> None:
    """The app's own loop, not a call from a test: an expired row is gone after a boot."""
    import asyncio

    from .conftest import multi_user_client

    await _add(_row(OTHER_ID, 200))
    async with multi_user_client():
        async with asyncio.timeout(20):
            while await stored_events(OTHER_ID):
                await asyncio.sleep(0.05)
