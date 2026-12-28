"""Shared AI-config types + accessors.

Lives outside ``routes/`` on purpose: importing anything from ``routes/``
triggers ``routes/__init__.py``, which mounts every router. That would
create a cycle when ``modules/refactor.py`` (used by ``routes/modules.py``)
needs to read the user's API key. Keep this module free of FastAPI route
declarations.
"""

from __future__ import annotations

import copy
from typing import Any, Literal

import structlog
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api import secret_box
from mate.api.db.models import ControlPolicy, UserSetting

log = structlog.get_logger(__name__)

AI_CONFIG_KEY = "ai.config"

Provider = Literal["anthropic", "openai", "unigpt", "custom"]


class ProviderConfig(BaseModel):
    api_key: str | None = None
    base_url: str | None = None


OPENAI_BASE_URL = "https://api.openai.com/v1"


def openai_compat_base_url(provider: Provider, base_url: str | None) -> str:
    """Where requests for an OpenAI-compatible provider go, "" when nobody said. An address
    saved for OpenAI (a proxy, a gateway) wins over OpenAI's own: ignoring it would send data
    to a place the user had replaced."""
    return base_url or (OPENAI_BASE_URL if provider == "openai" else "")


class AiConfigPayload(BaseModel):
    system_prompt: str = ""
    anthropic: ProviderConfig = Field(default_factory=ProviderConfig)
    openai: ProviderConfig = Field(default_factory=ProviderConfig)
    unigpt: ProviderConfig = Field(default_factory=ProviderConfig)
    custom: ProviderConfig = Field(default_factory=ProviderConfig)
    selected_provider: Provider | None = None
    selected_model: str | None = None
    # Optional cheaper model (same provider) used only for the intent classifier
    # behind MATE AI's navigation routing. Falls back to ``selected_model`` when
    # unset, so existing configs keep working untouched.
    classifier_model: str | None = None
    # Opt-in: when true, MATE AI may read the user's process data (names + stats
    # like variant/case counts) to answer questions and navigate to named
    # processes. Sends that data to the configured provider, so it defaults off.
    allow_process_data: bool = False


class AiConfigOut(BaseModel):
    """Masked AI config returned to the browser - never carries an API key.

    The keys are stored encrypted (``secret_box``) and flow to the outbound provider call
    via ``load_ai_config``; here we expose only *whether* a key is stored per
    provider (``*_key_set``) so the form can show a "leave blank to keep"
    placeholder, plus ``controlled_by_admin`` so the UI can render a read-only
    "controlled by your administrator" state. When admin-controlled the masked
    *shared* config is shown to every user.
    """

    system_prompt: str = ""
    anthropic_base_url: str | None = None
    openai_base_url: str | None = None
    unigpt_base_url: str | None = None
    custom_base_url: str | None = None
    anthropic_key_set: bool = False
    openai_key_set: bool = False
    unigpt_key_set: bool = False
    custom_key_set: bool = False
    selected_provider: Provider | None = None
    selected_model: str | None = None
    classifier_model: str | None = None
    allow_process_data: bool = False
    controlled_by_admin: bool = False


def mask_config(cfg: AiConfigPayload, *, controlled_by_admin: bool) -> AiConfigOut:
    return AiConfigOut(
        system_prompt=cfg.system_prompt,
        anthropic_base_url=cfg.anthropic.base_url,
        openai_base_url=cfg.openai.base_url,
        unigpt_base_url=cfg.unigpt.base_url,
        custom_base_url=cfg.custom.base_url,
        anthropic_key_set=bool(cfg.anthropic.api_key),
        openai_key_set=bool(cfg.openai.api_key),
        unigpt_key_set=bool(cfg.unigpt.api_key),
        custom_key_set=bool(cfg.custom.api_key),
        selected_provider=cfg.selected_provider,
        selected_model=cfg.selected_model,
        classifier_model=cfg.classifier_model,
        allow_process_data=cfg.allow_process_data,
        controlled_by_admin=controlled_by_admin,
    )


PROVIDERS: tuple[Provider, ...] = ("anthropic", "openai", "unigpt", "custom")


class AiConfigUpdate(AiConfigPayload):
    """What a browser saves. A blank key keeps the stored one, so removing has a field."""

    remove_keys: list[Provider] = Field(default_factory=list)


def _stored_key(value: Any, provider: str) -> str | None:
    config = value.get(provider) if isinstance(value, dict) else None
    key = config.get("api_key") if isinstance(config, dict) else None
    return key if isinstance(key, str) and key else None


def from_storage(value: Any) -> AiConfigPayload:
    """The config in a stored ``ai.config`` value, its keys readable.

    A key that cannot be decrypted counts as not set; the stored value stays untouched.
    """
    if not isinstance(value, dict):
        return AiConfigPayload()
    cfg = AiConfigPayload.model_validate(value)
    keys = {p: secret_box.unseal(key) for p in PROVIDERS if (key := _stored_key(value, p))}
    return cfg.model_copy(
        update={p: getattr(cfg, p).model_copy(update={"api_key": k}) for p, k in keys.items()}
    )


def update_for_storage(update: AiConfigPayload, stored: Any) -> dict[str, Any]:
    """The value to store after ``update``: new keys encrypted, blank ones kept as stored.

    The only way a key gets into the database. Refuses a new key (503) while the server
    has nothing to encrypt it with.
    """
    data = AiConfigPayload.model_validate(update.model_dump()).model_dump()
    remove = set(update.remove_keys) if isinstance(update, AiConfigUpdate) else set()
    for provider in PROVIDERS:
        new = (data[provider]["api_key"] or "").strip()
        if new:
            try:
                data[provider]["api_key"] = secret_box.seal(new)
            except secret_box.NoEncryptionKeyError as exc:
                raise HTTPException(
                    status_code=503,
                    detail="API keys cannot be saved: the server has no encryption key. "
                    "Ask the operator to set SECRETS_ENCRYPTION_KEY.",
                ) from exc
        else:
            data[provider]["api_key"] = (
                None if provider in remove else _stored_key(stored, provider)
            )
    return data


async def protect_stored_keys(session: AsyncSession) -> int:
    """Encrypt keys stored before encryption, and those of a replaced encryption key.

    Runs at every start, before the first request. Each row is locked and saved on its
    own, so a failure half-way leaves readable rows and the next start goes on. Tells the
    operator about keys it cannot protect or open.
    """
    changed = plain = unreadable = 0
    targets: list[tuple[type[UserSetting] | type[ControlPolicy], tuple[str, str]]] = [
        (UserSetting, (str(user_id), AI_CONFIG_KEY))
        for user_id in await session.scalars(
            select(UserSetting.user_id).where(UserSetting.key == AI_CONFIG_KEY)
        )
    ]
    targets.append((ControlPolicy, ("setting", AI_CONFIG_KEY)))
    for model, key in targets:
        row = await session.get(model, key, with_for_update=True)
        value = (
            None
            if row is None
            else (row.value_json if isinstance(row, UserSetting) else row.admin_value_json)
        )
        if row is None or not isinstance(value, dict):
            continue
        data = copy.deepcopy(value)
        for provider in PROVIDERS:
            stored = _stored_key(value, provider)
            if not stored:
                continue
            if secret_box.unseal(stored) is None:
                unreadable += 1
            elif not secret_box.can_seal():
                plain += 1
            elif secret_box.needs_sealing(stored):
                data[provider]["api_key"] = secret_box.seal(secret_box.unseal(stored) or "")
        if data != value:
            if isinstance(row, UserSetting):
                row.value_json = data
            else:
                row.admin_value_json = data
            changed += 1
        await session.commit()
    if plain:
        log.warning(
            "secrets.stored_in_plain_text",
            keys=plain,
            hint="Set SECRETS_ENCRYPTION_KEY and restart: the start encrypts them.",
        )
    if unreadable:
        log.warning(
            "secrets.unreadable",
            keys=unreadable,
            hint="SECRETS_ENCRYPTION_KEY is not the key they were saved with. With the old "
            "key back (also behind the new one, after a comma) they work again.",
        )
    return changed


async def load_ai_config(session: AsyncSession, user_id: str) -> AiConfigPayload:
    """Effective AI config for ``user_id`` - the single read chokepoint.

    When an admin has locked ``ai.config`` (``mate.api.policy``), the shared
    admin value is returned for *every* user, so the resolved key flows from one
    place into ``_provider_creds`` and on to every outbound provider call.
    Otherwise the user's own ``ai.config`` UserSetting is used.
    """
    from mate.api.policy import SCOPE_SETTING, resolve

    admin_value, controlled = await resolve(session, SCOPE_SETTING, AI_CONFIG_KEY, user_id)
    if controlled:
        return from_storage(admin_value)
    row = await session.get(UserSetting, (user_id, AI_CONFIG_KEY))
    return from_storage(row.value_json if row is not None else None)


async def ai_control_state(session: AsyncSession, user_id: str) -> bool:
    """Whether ``ai.config`` is admin-controlled for ``user_id`` (routes mask/403)."""
    from mate.api.policy import SCOPE_SETTING, resolve

    _, controlled = await resolve(session, SCOPE_SETTING, AI_CONFIG_KEY, user_id)
    return controlled


async def _provider_creds(
    session: AsyncSession, provider: Provider, user_id: str
) -> tuple[str, str | None]:
    cfg = await load_ai_config(session, user_id)
    p = getattr(cfg, provider)
    if not p.api_key:
        raise HTTPException(
            status_code=400,
            detail=f"No API key configured for {provider!r}. Save one in Settings → AI first.",
        )
    return p.api_key, p.base_url
