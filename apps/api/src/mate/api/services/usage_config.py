"""Whether an account's use of MATE is recorded: the notice, the choice, the policy.

Recording starts only after the account has answered the notice (``NOTICE_VERSION``), and
stops the moment it is switched off in Settings → Privacy. The browser asks the same
question, but :func:`effective_config` is the gate: every recorder (browser batches, the
request log, job outcomes, MCP calls) reads it from the database for each batch, so an
opt-out needs no restart and no cache to expire.

One ``UserSetting`` row (``analytics.config``) holds the choice. Rows written before the
notice existed have no ``choice``: they carried ``enabled: false`` without anyone having
been asked, so those accounts see the notice once, like new ones.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import get_settings
from mate.api.db.models import UserSetting
from mate.api.db.upsert import upsert_insert
from mate.api.schemas.common import UtcDateTime
from mate.api.services.tracking_exemption import is_tracking_exempt

ANALYTICS_CONFIG_KEY = "analytics.config"

_latest = datetime.min


def recording_clock() -> datetime:
    """UTC now (naive), but never earlier than what it returned before.

    ``recording_since`` and the time of a server event are compared to tell what happened
    before the account agreed. The system clock steps back when it is synchronised, and an
    event from right after the switch would then count as from before it and be dropped.
    """
    global _latest
    _latest = max(_latest, datetime.now(UTC).replace(tzinfo=None))
    return _latest


# Raise this when the notice's content changes (more is recorded, someone else sees it):
# every account is then asked again, and nothing is recorded until it has answered.
NOTICE_VERSION = 1


class UsageConfig(BaseModel):
    """The stored row."""

    # True/False once the account has answered, None before.
    choice: bool | None = None
    notice_version: int = 0
    notice_at: UtcDateTime | None = None
    # When recording was last switched on. Requests made before it (the page load that
    # showed the notice) are not recorded after the fact.
    recording_since: UtcDateTime | None = None
    # Shorter than the platform's limit, or None for the platform's limit.
    retention_days: int | None = None
    capture_clicks: bool = True
    capture_perf: bool = True
    capture_errors: bool = True
    capture_inputs: bool = True
    capture_keyboard: bool = True
    capture_pointer: bool = True
    # Pseudonym on every event; replaced when the account deletes its usage data.
    anon_user_id_seed: str = Field(default_factory=lambda: str(uuid.uuid4()))


class EffectiveUsageConfig(UsageConfig):
    """The stored row with the server's policy applied."""

    enabled: bool = False
    notice_required: bool = True
    tracking_exempt: bool = False
    # What the notice preselects: "on" (default) or "off".
    onboarding_mode: str = "on"


def effective(cfg: UsageConfig, *, exempt: bool) -> EffectiveUsageConfig:
    settings = get_settings()
    mode = settings.user_tracking_onboarding
    answered = cfg.notice_version >= NOTICE_VERSION
    wanted = cfg.choice if cfg.choice is not None else mode == "on"
    return EffectiveUsageConfig(
        **cfg.model_dump(exclude={"retention_days"}),
        retention_days=min(
            cfg.retention_days or settings.usage_retention_days, settings.usage_retention_days
        ),
        enabled=answered and wanted and not exempt,
        notice_required=not answered and not exempt,
        tracking_exempt=exempt,
        onboarding_mode=mode,
    )


def parse_config(value: Any) -> UsageConfig:
    return UsageConfig.model_validate(value) if isinstance(value, dict) else UsageConfig()


async def load_config(session: AsyncSession, user_id: str) -> UsageConfig:
    """The account's stored row, created on first use so its pseudonym stays the same."""
    query = select(UserSetting.value_json).where(
        UserSetting.user_id == user_id, UserSetting.key == ANALYTICS_CONFIG_KEY
    )
    value = await session.scalar(query)
    if value is None:
        # Several first requests arrive at once: whoever inserts first decides the seed.
        await session.execute(
            upsert_insert(session, UserSetting)
            .values(
                user_id=user_id,
                key=ANALYTICS_CONFIG_KEY,
                value_json=UsageConfig().model_dump(mode="json"),
                updated_at=datetime.now(UTC).replace(tzinfo=None),
            )
            .on_conflict_do_nothing()
        )
        await session.commit()
        value = await session.scalar(query)
    return parse_config(value)


async def load_config_for_update(session: AsyncSession, user_id: str) -> UsageConfig:
    """The stored row, locked until the caller's transaction ends (PostgreSQL)."""
    return parse_config(
        await session.scalar(
            select(UserSetting.value_json)
            .where(UserSetting.user_id == user_id, UserSetting.key == ANALYTICS_CONFIG_KEY)
            .with_for_update()
        )
    )


async def save_config(session: AsyncSession, user_id: str, cfg: UsageConfig) -> None:
    data = cfg.model_dump(mode="json")
    stmt = upsert_insert(session, UserSetting).values(
        user_id=user_id,
        key=ANALYTICS_CONFIG_KEY,
        value_json=data,
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["user_id", "key"],
            set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
        )
    )
    await session.commit()


async def effective_config(session: AsyncSession, user_id: str) -> EffectiveUsageConfig:
    """Whether and how ``user_id`` is recorded right now. Reads only."""
    value = await session.scalar(
        select(UserSetting.value_json).where(
            UserSetting.user_id == user_id, UserSetting.key == ANALYTICS_CONFIG_KEY
        )
    )
    return effective(parse_config(value), exempt=await is_tracking_exempt(session, user_id))


__all__ = [
    "ANALYTICS_CONFIG_KEY",
    "NOTICE_VERSION",
    "EffectiveUsageConfig",
    "UsageConfig",
    "effective",
    "effective_config",
    "load_config",
    "load_config_for_update",
    "parse_config",
    "recording_clock",
    "save_config",
]
