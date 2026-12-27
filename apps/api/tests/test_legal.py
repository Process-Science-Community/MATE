"""The public facts behind the legal pages, and the warning for admins."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from .conftest import TEST_USER_ID, act_as, multi_user_client

REPO = Path(__file__).resolve().parents[3]
PERSONAL = ("OPERATOR_ADDRESS", "OPERATOR_REPRESENTATIVE", "OPERATOR_EMAIL", "PRIVACY_CONTACT")


async def test_legal_info_is_public_and_says_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mate.api import config as cfg
    from mate.api.main import create_app

    # No dependency override: this is a visitor without any token.
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://testserver") as visitor:
        info = (await visitor.get("/api/v1/legal")).json()
        # Nothing about a person is invented: it is empty and reported as such.
        assert info["missing"] == list(PERSONAL)
        assert info["operator"]["email"] == "" and info["operator"]["address"] == []
        assert "ERCIS" in info["operator"]["name"]
        assert info["usage_retention_days"] == 90
        assert (await visitor.get("/api/v1/admin/privacy-status")).status_code == 401

        for name in PERSONAL:
            monkeypatch.setenv(name, "Line 1\\nLine 2" if name == "OPERATOR_ADDRESS" else "filled")
        cfg.get_settings.cache_clear()
        try:
            info = (await visitor.get("/api/v1/legal")).json()
        finally:
            monkeypatch.undo()
            cfg.get_settings.cache_clear()
        assert info["missing"] == []
        assert info["operator"]["address"] == ["Line 1", "Line 2"]


async def test_admins_are_warned_until_the_operator_is_filled_in() -> None:
    async with multi_user_client() as (c, state):
        assert (await c.get("/api/v1/admin/privacy-status")).status_code == 403
        act_as(state, TEST_USER_ID, ("user", "admin"))
        status = (await c.get("/api/v1/admin/privacy-status")).json()
    assert status["missing_operator_fields"] == list(PERSONAL)
    assert status["encryption_key_missing"] is False


async def test_compose_and_env_example_ship_the_documented_privacy_defaults() -> None:
    """The container gets its values from docker-compose.yml, not from config.py: a default
    that differs there is what production runs with."""
    from mate.api.config import Settings

    compose = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    for name in (
        "USER_TRACKING_ONBOARDING",
        "USAGE_RETENTION_DAYS",
        "JOB_RETENTION_DAYS",
        "BACKUP_RETENTION_DAYS",
        "SECRETS_ENCRYPTION_KEY",
        "OPERATOR_NAME",
        "OPERATOR_ADDRESS",
        "OPERATOR_REPRESENTATIVE",
        "OPERATOR_EMAIL",
        "OPERATOR_PHONE",
        "PRIVACY_CONTACT",
        "PRIVACY_AUTHORITY",
    ):
        default = Settings.model_fields[name.lower()].default
        value = default.get_secret_value() if isinstance(default, SecretStr) else str(default)
        assert f"{name}: ${{{name}:-{value}}}\n" in compose, f"docker-compose.yml: {name}"
        assert re.search(rf"^(# )?{name}={re.escape(value)}$", example, re.M), (
            f".env.example: {name}"
        )
