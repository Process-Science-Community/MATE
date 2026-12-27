"""Dataset-scoped module settings - ``config_schema`` keys marked
``ui.scope: dataset`` resolve per event log (log override → the log owner's
per-user value → module default), everything else stays per user.

Uses the ``sample_cards`` fixture, whose ``threshold`` is dataset-scoped and
``mode`` is per user.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID
from .test_modules_loader import _seed_sample_log

_MID = "sample_cards"
_OTHER_ID = "ffffffff-0000-7000-8000-0000000000d5"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _echo(c: AsyncClient, log_id: str | None = None) -> dict:
    q = f"?log_id={log_id}" if log_id else ""
    resp = await c.get(f"/api/v1/modules/{_MID}/echo-config{q}")
    assert resp.status_code == 200, resp.text
    return resp.json()["config"]


async def _put_user(c: AsyncClient, config: dict) -> None:
    resp = await c.put(f"/api/v1/modules/{_MID}/config", json={"config": config, "enabled": True})
    assert resp.status_code == 200, resp.text


def _ds(log_id: str) -> str:
    return f"/api/v1/modules/{_MID}/datasets/{log_id}/config"


async def _foreign_log(*, owner_threshold: float, log_threshold: float | None, shared: bool) -> str:
    """A log owned by another user, optionally shared with the test user via a dashboard."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import (
        Dashboard,
        DashboardShare,
        EventLog,
        LogModuleConfig,
        ModuleConfig,
        User,
    )

    log_id, dash_id = str(uuid.uuid4()), str(uuid.uuid4())
    sm = get_sessionmaker()
    async with sm() as s:
        if await s.get(User, _OTHER_ID) is None:
            s.add(User(id=_OTHER_ID, email="dataset-owner@mate.local"))
            await s.flush()
        if await s.get(ModuleConfig, (_OTHER_ID, _MID)) is None:
            s.add(
                ModuleConfig(
                    user_id=_OTHER_ID, module_id=_MID, config_json={"threshold": owner_threshold}
                )
            )
        s.add(EventLog(id=log_id, user_id=_OTHER_ID, name="foreign", status="ready"))
        await s.flush()
        if log_threshold is not None:
            s.add(
                LogModuleConfig(
                    log_id=log_id, module_id=_MID, config_json={"threshold": log_threshold}
                )
            )
        if shared:
            s.add(
                Dashboard(
                    id=dash_id,
                    user_id=_OTHER_ID,
                    name="shared",
                    event_log_id=log_id,
                    log_model="case_centric",
                    layout_json={"items": [{"module_id": _MID}]},
                    created_at=_now(),
                    updated_at=_now(),
                )
            )
            await s.flush()
            s.add(
                DashboardShare(
                    id=str(uuid.uuid4()),
                    dashboard_id=dash_id,
                    target_user_id=TEST_USER_ID,
                    created_by=_OTHER_ID,
                    created_at=_now(),
                )
            )
        await s.commit()
    return log_id


@pytest.mark.asyncio
async def test_dataset_config_round_trip_and_fallback(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    c = admin_client_with_sample_cards
    log_a = await _seed_sample_log(c)
    log_b = await _seed_sample_log(c)
    await _put_user(c, {"threshold": 0.3, "mode": "fast"})

    # No override yet: the owner's per-user value is the dataset default.
    got = (await c.get(_ds(log_a))).json()
    assert got["defaults"] == {"threshold": 0.3}
    assert got["overrides"] == {}
    assert got["config"] == {"threshold": 0.3}
    assert got["editable"] is True and got["locked"] is False

    # Override on log A only; per-user keys are filtered out of the dataset slice.
    put = await c.put(_ds(log_a), json={"overrides": {"threshold": 0.8, "mode": "slow"}})
    assert put.status_code == 200, put.text
    assert put.json()["overrides"] == {"threshold": 0.8}

    assert await _echo(c, log_a) == {"threshold": 0.8, "mode": "fast"}
    assert (await _echo(c, log_b))["threshold"] == 0.3
    assert (await _echo(c))["threshold"] == 0.3  # no log bound → per-user value

    # Reset → back to the owner's default.
    reset = await c.put(_ds(log_a), json={"overrides": {"threshold": None}})
    assert reset.json()["config"] == {"threshold": 0.3}
    assert (await _echo(c, log_a))["threshold"] == 0.3


@pytest.mark.asyncio
async def test_save_changes_only_the_sent_keys(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    """Two views of one log each save their own key; neither reverts the other's."""
    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    await c.put(_ds(log_id), json={"overrides": {"threshold": 0.8}})
    put = await c.put(_ds(log_id), json={"overrides": {"window": 20}})
    assert put.json()["overrides"] == {"threshold": 0.8, "window": 20}

    put = await c.put(_ds(log_id), json={"overrides": {"threshold": None}})
    assert put.json()["overrides"] == {"window": 20}


@pytest.mark.asyncio
async def test_first_saves_at_the_same_moment_both_survive(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    c = admin_client_with_sample_cards
    for _ in range(5):
        log_id = await _seed_sample_log(c)
        saves = await asyncio.gather(
            c.put(_ds(log_id), json={"overrides": {"threshold": 0.8}}),
            c.put(_ds(log_id), json={"overrides": {"window": 20}}),
        )
        assert [r.status_code for r in saves] == [200, 200]
        stored = (await c.get(_ds(log_id))).json()["overrides"]
        assert stored == {"threshold": 0.8, "window": 20}


@pytest.mark.asyncio
async def test_dataset_config_change_clears_result_cache(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    from mate.api.modules.cache import ResultCache

    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    cache = ResultCache(log_id, _MID, TEST_USER_ID)
    await cache.set("result", {"stale": True})
    assert await cache.get("result") is not None

    # Saving the same values is a no-op and keeps results.
    await c.put(_ds(log_id), json={"overrides": {}})
    assert await cache.get("result") is not None

    # A key declared `ui.invalidates: false` keeps results too.
    await c.put(_ds(log_id), json={"overrides": {"window": 20}})
    assert await cache.get("result") is not None

    await c.put(_ds(log_id), json={"overrides": {"threshold": 0.9}})
    assert await ResultCache(log_id, _MID, TEST_USER_ID).get("result") is None


@pytest.mark.asyncio
async def test_dataset_config_foreign_log(admin_client_with_sample_cards: AsyncClient) -> None:
    c = admin_client_with_sample_cards
    await _put_user(c, {"threshold": 0.3})

    private = await _foreign_log(owner_threshold=0.7, log_threshold=None, shared=False)
    assert (await c.get(_ds(private))).status_code == 404
    assert (await c.put(_ds(private), json={"overrides": {"threshold": 0.1}})).status_code == 404

    # A shared-board viewer computes with the owner's values, never their own,
    # and may read but not change them.
    shared = await _foreign_log(owner_threshold=0.7, log_threshold=0.9, shared=True)
    assert (await _echo(c, shared))["threshold"] == 0.9
    got = (await c.get(_ds(shared))).json()
    assert got["config"] == {"threshold": 0.9}
    assert got["defaults"] == {"threshold": 0.7}
    assert got["editable"] is False
    assert (await c.put(_ds(shared), json={"overrides": {"threshold": 0.1}})).status_code == 404


@pytest.mark.asyncio
async def test_log_override_is_part_of_the_published_fingerprint(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    """Results published with a dataset were computed with the log's own values, so
    a copy on default settings must recompute instead of adopting them."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog
    from mate.api.modules import get_module_loader

    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    loader = get_module_loader()

    async def fingerprint() -> str:
        async with get_sessionmaker()() as session:
            log = await session.get(EventLog, log_id)
            return await loader.config_fingerprint(session, _MID, TEST_USER_ID, log)

    before = await fingerprint()
    await c.put(_ds(log_id), json={"overrides": {"threshold": 0.8}})
    assert await fingerprint() != before


@pytest.mark.asyncio
async def test_admin_lock_beats_dataset_override(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    await c.put(_ds(log_id), json={"overrides": {"threshold": 0.8}})

    lock = await c.put(
        f"/api/v1/admin/controls/items/card/{_MID}:config",
        json={"control_mode": "admin", "admin_value": {"threshold": 0.95}},
    )
    assert lock.status_code == 200, lock.text
    try:
        assert (await _echo(c, log_id))["threshold"] == 0.95
        # Locked: edits are ignored, the stored override survives.
        put = await c.put(_ds(log_id), json={"overrides": {"threshold": 0.1}})
        assert put.json()["overrides"] == {"threshold": 0.8}
        assert put.json()["locked"] is True
        assert put.json()["config"] == {"threshold": 0.95}
    finally:
        await c.put(
            f"/api/v1/admin/controls/items/card/{_MID}:config", json={"control_mode": "user"}
        )


@pytest.mark.asyncio
async def test_user_default_change_clears_inheriting_logs(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    """The per-user value is the default of every log without its own: changing
    it must drop those logs' results, but not the results of a log that overrides."""
    from mate.api.modules.cache import ResultCache

    c = admin_client_with_sample_cards
    inheriting = await _seed_sample_log(c)
    overriding = await _seed_sample_log(c)
    await _put_user(c, {"threshold": 0.3, "mode": "fast"})
    await c.put(_ds(overriding), json={"overrides": {"threshold": 0.8}})
    for log_id in (inheriting, overriding):
        await ResultCache(log_id, _MID, TEST_USER_ID).set("result", {"stale": True})

    # A per-user-only key changes nothing for the platform cache.
    await _put_user(c, {"threshold": 0.3, "mode": "slow"})
    assert await ResultCache(inheriting, _MID, TEST_USER_ID).get("result") is not None

    await _put_user(c, {"threshold": 0.4, "mode": "slow"})
    assert await ResultCache(inheriting, _MID, TEST_USER_ID).get("result") is None
    assert await ResultCache(overriding, _MID, TEST_USER_ID).get("result") is not None


@pytest.mark.asyncio
async def test_invalid_values_are_rejected(admin_client_with_sample_cards: AsyncClient) -> None:
    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)

    bad = await c.put(_ds(log_id), json={"overrides": {"threshold": "high"}})
    assert bad.status_code == 422, bad.text
    assert "threshold" in bad.json()["detail"]
    bad = await c.put(_ds(log_id), json={"overrides": {"window": 2.5}})
    assert bad.status_code == 422, bad.text

    bad = await c.put(
        f"/api/v1/modules/{_MID}/config", json={"config": {"mode": 3}, "enabled": True}
    )
    assert bad.status_code == 422, bad.text
    assert (await c.get(_ds(log_id))).json()["overrides"] == {}


@pytest.mark.asyncio
async def test_override_equal_to_inherited_is_not_stored(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    """Saving the inherited value must not pin the log to it."""
    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    await _put_user(c, {"threshold": 0.3})

    put = await c.put(_ds(log_id), json={"overrides": {"threshold": 0.3, "window": 10}})
    assert put.json()["overrides"] == {}  # 0.3 = owner default, 10 = schema default

    await _put_user(c, {"threshold": 0.6})
    assert (await _echo(c, log_id))["threshold"] == 0.6


@pytest.mark.asyncio
async def test_admin_lock_change_clears_result_cache(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    from mate.api.modules.cache import ResultCache

    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    url = f"/api/v1/admin/controls/items/card/{_MID}:config"
    await ResultCache(log_id, _MID, TEST_USER_ID).set("result", {"stale": True})
    try:
        await c.put(url, json={"control_mode": "admin", "admin_value": {"threshold": 0.95}})
        assert await ResultCache(log_id, _MID, TEST_USER_ID).get("result") is None
    finally:
        await c.put(url, json={"control_mode": "user"})


@pytest.mark.asyncio
async def test_admin_lock_value_is_validated(admin_client_with_sample_cards: AsyncClient) -> None:
    c = admin_client_with_sample_cards
    url = f"/api/v1/admin/controls/items/card/{_MID}:config"
    try:
        bad = await c.put(url, json={"control_mode": "admin", "admin_value": {"threshold": "x"}})
        assert bad.status_code == 422, bad.text
    finally:
        await c.put(url, json={"control_mode": "user"})


@pytest.mark.asyncio
async def test_duplicating_a_log_keeps_its_settings(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    c = admin_client_with_sample_cards
    log_id = await _seed_sample_log(c)
    assert (await c.put(_ds(log_id), json={"overrides": {"threshold": 0.9}})).status_code == 200
    copy = (await c.post(f"/api/v1/event-logs/{log_id}/duplicate")).json()
    assert (await _echo(c, copy["id"]))["threshold"] == 0.9
