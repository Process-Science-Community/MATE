"""Keys and passwords in module settings: encrypted at rest, usable by the module, never
returned to a browser (``sample_cards``: an AI card and a ``password`` field)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID
from .test_ai_key_encryption import server_key  # noqa: F401  (fixture)
from .test_modules_loader import _seed_sample_log

M = "/api/v1/modules/sample_cards"
CARDS = "/api/v1/admin/controls/items/card"
AI = "sk-module-openai-key"
TOKEN = "service-token-value"


@pytest.fixture(autouse=True)
async def _clean() -> AsyncIterator[None]:
    yield
    from sqlalchemy import delete

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleConfig

    async with get_sessionmaker()() as s:
        await s.execute(delete(ModuleConfig).where(ModuleConfig.module_id == "sample_cards"))
        await s.commit()


async def _put(c: AsyncClient, config: dict[str, Any]) -> dict[str, Any]:
    resp = await c.put(f"{M}/config", json={"config": config, "enabled": True})
    assert resp.status_code == 200, resp.text
    assert AI not in resp.text and TOKEN not in resp.text and "enc:v1:" not in resp.text
    return resp.json()


async def _seen_by_module(c: AsyncClient) -> dict[str, Any]:
    return (await c.get(f"{M}/echo-config")).json()["config"]


async def _row() -> Any:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleConfig

    async with get_sessionmaker()() as s:
        row = await s.get(ModuleConfig, (TEST_USER_ID, "sample_cards"))
        return row.config_json if row is not None else None


async def test_a_users_module_secrets(admin_client_with_sample_cards: AsyncClient) -> None:
    c = admin_client_with_sample_cards
    saved = await _put(
        c, {"mode": "slow", "service_token": TOKEN, "ai": {"api_key": AI, "llm_model": "m1"}}
    )
    assert saved["secrets_set"] == ["ai.api_key", "service_token"]
    assert saved["config"] == {"mode": "slow", "ai": {"llm_model": "m1"}}
    assert AI not in json.dumps(await _row()) and TOKEN not in json.dumps(await _row())
    seen = await _seen_by_module(c)
    assert (seen["ai"]["api_key"], seen["service_token"]) == (AI, TOKEN)

    # What a page sends back after reading the masked form: blank, or no key at all.
    await _put(c, {"mode": "fast", "service_token": "", "ai": {"api_key": "", "llm_model": "m2"}})
    await _put(c, {"mode": "fast"})
    seen = await _seen_by_module(c)
    assert (seen["ai"]["api_key"], seen["service_token"]) == (AI, TOKEN)

    # A log's settings are shown to everyone it is shared with: no secret among them,
    # even if a manifest says ``scope: dataset``.
    log_id = await _seed_sample_log(c)
    shown = await c.get(f"{M}/datasets/{log_id}/config")
    assert shown.status_code == 200 and "service_token" not in shown.text

    # ``null`` removes one and leaves the other.
    removed = await _put(c, {"service_token": None, "ai": {"llm_model": "m2"}})
    assert removed["secrets_set"] == ["ai.api_key"]
    assert "service_token" not in await _seen_by_module(c)


async def test_an_admins_shared_module_secrets(admin_client_with_sample_cards: AsyncClient) -> None:
    c = admin_client_with_sample_cards

    async def lock(card: str, value: dict[str, Any]) -> dict[str, Any]:
        resp = await c.put(
            f"{CARDS}/sample_cards:{card}", json={"control_mode": "admin", "admin_value": value}
        )
        assert resp.status_code == 200, resp.text
        assert AI not in resp.text and TOKEN not in resp.text and "enc:v1:" not in resp.text
        return resp.json()

    try:
        item = await lock("ai", {"ai": {"api_key": AI, "llm_model": "shared"}})
        assert (item["secret_set"], item["secrets_set"]) == (True, ["ai.api_key"])
        await lock("config", {"service_token": TOKEN, "mode": "slow"})
        # Saving again without retyping the keys keeps them.
        await lock("ai", {"ai": {"api_key": "", "llm_model": "other"}})
        await lock("config", {"mode": "fast"})
        seen = await _seen_by_module(c)
        assert (seen["ai"]["api_key"], seen["ai"]["llm_model"]) == (AI, "other")
        assert (seen["service_token"], seen["mode"]) == (TOKEN, "fast")

        for url in (f"{M}/config", "/api/v1/admin/controls/items?scope=card"):
            text = (await c.get(url)).text
            assert "sample_cards" in text or "secrets_set" in text
            assert AI not in text and TOKEN not in text and "enc:v1:" not in text
        # The user's own save under the lock does not copy the shared key into their row.
        await _put(c, {"mode": "slow"})
        assert "api_key" not in json.dumps(await _row())
    finally:
        for card in ("ai", "config"):
            await c.put(f"{CARDS}/sample_cards:{card}", json={"control_mode": "user"})


async def test_old_plain_module_secrets_are_encrypted_at_startup(
    admin_client_with_sample_cards: AsyncClient,
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleConfig
    from mate.api.modules import get_module_loader
    from mate.api.modules.config_secrets import protect_module_secrets

    c = admin_client_with_sample_cards
    old = {"mode": "slow", "service_token": TOKEN, "ai": {"api_key": AI, "llm_model": "m"}}
    async with get_sessionmaker()() as s:
        await s.merge(ModuleConfig(user_id=TEST_USER_ID, module_id="sample_cards", config_json=old))
        await s.commit()
    # Before the migration ran it already works and is already hidden.
    assert await _seen_by_module(c) == old
    assert AI not in (await c.get(f"{M}/config")).text

    async with get_sessionmaker()() as s:
        assert await protect_module_secrets(s, get_module_loader().manifests()) == 1
        assert await protect_module_secrets(s, get_module_loader().manifests()) == 0
    row = await _row()
    assert AI not in json.dumps(row) and TOKEN not in json.dumps(row) and row["mode"] == "slow"
    assert await _seen_by_module(c) == old


async def test_module_secrets_need_a_server_key(
    admin_client_with_sample_cards: AsyncClient,
    server_key: Any,  # noqa: F811
) -> None:
    c = admin_client_with_sample_cards
    server_key("")
    body = {"config": {"service_token": TOKEN}, "enabled": True}
    refused = await c.put(f"{M}/config", json=body)
    assert refused.status_code == 503 and "SECRETS_ENCRYPTION_KEY" in refused.json()["detail"]
    assert TOKEN not in json.dumps(await _row())
    await _put(c, {"mode": "slow"})
