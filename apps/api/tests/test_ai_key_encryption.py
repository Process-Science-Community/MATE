"""AI provider keys are encrypted in the database and never come back over the API."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID

KEY = "sk-plain-text-provider-key"
OTHER_SECRET = "another-server-key-of-more-than-32-characters"


@pytest.fixture
def server_key() -> Iterator[Any]:
    """``server_key("...")`` sets SECRETS_ENCRYPTION_KEY for one test."""
    from mate.api import config as cfg

    prev = os.environ["SECRETS_ENCRYPTION_KEY"]

    def _set(value: str) -> str:
        os.environ["SECRETS_ENCRYPTION_KEY"] = value
        cfg.get_settings.cache_clear()
        return prev

    yield _set
    _set(prev)


async def _stored() -> Any:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting

    async with get_sessionmaker()() as session:
        row = await session.get(UserSetting, (TEST_USER_ID, "ai.config"))
        return row.value_json if row is not None else None


async def _store(value: Any) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting

    async with get_sessionmaker()() as session:
        await session.merge(UserSetting(user_id=TEST_USER_ID, key="ai.config", value_json=value))
        await session.commit()


async def _usable_key() -> str | None:
    from mate.api.ai_config import load_ai_config
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        return (await load_ai_config(session, TEST_USER_ID)).openai.api_key


async def _protect() -> int:
    from mate.api.ai_config import protect_stored_keys
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        return await protect_stored_keys(session)


@pytest.fixture(autouse=True)
async def _clean() -> AsyncIterator[None]:
    yield
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting

    async with get_sessionmaker()() as session:
        row = await session.get(UserSetting, (TEST_USER_ID, "ai.config"))
        if row is not None:
            await session.delete(row)
            await session.commit()


async def test_a_saved_key_is_encrypted_usable_and_removable(client: AsyncClient) -> None:
    saved = await client.put("/api/v1/ai/config", json={"openai": {"api_key": KEY}})
    assert saved.json()["openai_key_set"] is True
    assert KEY not in saved.text
    assert KEY not in json.dumps(await _stored())
    assert await _usable_key() == KEY

    # The form sends a blank key to keep the stored one.
    kept = await client.put("/api/v1/ai/config", json={"openai": {"base_url": "https://x.example"}})
    assert kept.json()["openai_key_set"] is True
    assert await _usable_key() == KEY

    gone = await client.put("/api/v1/ai/config", json={"remove_keys": ["openai"]})
    assert gone.json()["openai_key_set"] is False
    assert await _usable_key() is None


async def test_keys_from_before_encryption_are_migrated_once() -> None:
    await _store({"system_prompt": "be kind", "openai": {"api_key": KEY, "base_url": None}})
    assert await _usable_key() == KEY
    assert await _protect() == 1
    stored = await _stored()
    assert KEY not in json.dumps(stored)
    assert stored["system_prompt"] == "be kind"
    assert await _usable_key() == KEY
    assert await _protect() == 0


async def test_the_shared_admin_key_is_migrated_too() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ControlPolicy

    async with get_sessionmaker()() as session:
        session.add(
            ControlPolicy(
                scope="setting",
                key="ai.config",
                control_mode="admin",
                admin_value_json={"openai": {"api_key": KEY}},
            )
        )
        await session.commit()
    try:
        assert await _protect() == 1
        async with get_sessionmaker()() as session:
            row = await session.get(ControlPolicy, ("setting", "ai.config"))
            assert row is not None and KEY not in json.dumps(row.admin_value_json)
        assert await _usable_key() == KEY
    finally:
        async with get_sessionmaker()() as session:
            row = await session.get(ControlPolicy, ("setting", "ai.config"))
            await session.delete(row)
            await session.commit()


async def test_replacing_the_server_key(client: AsyncClient, server_key: Any) -> None:
    await client.put("/api/v1/ai/config", json={"openai": {"api_key": KEY}})
    old = server_key(f"{OTHER_SECRET},{os.environ['SECRETS_ENCRYPTION_KEY']}")
    assert await _usable_key() == KEY
    assert await _protect() == 1
    server_key(OTHER_SECRET)
    assert await _usable_key() == KEY

    # The wrong server key: the saved key does not work, but saving other settings must not
    # destroy it, so putting the right one back repairs everything.
    server_key(old)
    assert await _usable_key() is None
    assert await _protect() == 0
    saved = await client.put("/api/v1/ai/config", json={"selected_provider": "openai"})
    assert saved.json()["openai_key_set"] is False
    server_key(OTHER_SECRET)
    assert await _usable_key() == KEY


async def test_without_a_server_key_nothing_is_stored_in_plain_text(
    client: AsyncClient, server_key: Any
) -> None:
    server_key("")
    refused = await client.put("/api/v1/ai/config", json={"openai": {"api_key": KEY}})
    assert refused.status_code == 503
    assert "SECRETS_ENCRYPTION_KEY" in refused.json()["detail"]
    assert await _stored() is None
    # A key saved earlier keeps working, and so do the other settings.
    await _store({"openai": {"api_key": KEY}})
    ok = await client.put("/api/v1/ai/config", json={"selected_provider": "openai"})
    assert ok.status_code == 200
    assert await _usable_key() == KEY


async def test_the_start_tells_the_operator_about_unprotected_and_unreadable_keys(
    server_key: Any,
) -> None:
    from structlog.testing import capture_logs

    async def warnings() -> dict[str, int]:
        with capture_logs() as logs:
            assert await _protect() == 0
        assert KEY not in str(logs)
        return {entry["event"]: entry["keys"] for entry in logs if "keys" in entry}

    await _store({"openai": {"api_key": KEY}})
    old = server_key("")
    assert await warnings() == {"secrets.stored_in_plain_text": 1}
    server_key(old)
    assert await _protect() == 1
    assert await warnings() == {}
    server_key(OTHER_SECRET)
    assert await warnings() == {"secrets.unreadable": 1}


def test_a_short_server_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr, ValidationError

    from mate.api.config import Settings

    with pytest.raises(ValidationError) as caught:
        Settings(secrets_encryption_key=SecretStr("change-me"))
    assert "change-me" not in str(caught.value)
    # The way it really comes in: the error of a refused start is in the container's log.
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "change-me")
    with pytest.raises(ValidationError) as caught:
        Settings()
    assert "at least 32 characters" in str(caught.value)
    assert "change-me" not in str(caught.value)
