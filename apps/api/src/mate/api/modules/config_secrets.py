"""Secrets inside a module's settings: encrypted in the database, never sent to a browser.

Two kinds: the key of a module that brings its own AI account (``config["ai"]["api_key"]``)
and every ``config_schema`` property with ``ui.widget: secret`` or ``password``. They are
stored sealed (``secret_box``) in ``module_configs`` and in admin-locked cards, and opened
only for the config a handler sees (``ModuleLoader.resolved_config``).

A browser reads which ones are set (:func:`secrets_set`) and sends a value to replace one,
a blank or nothing to keep it, and ``null`` to remove it.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any, cast

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api import secret_box
from mate.api.db.models import ControlPolicy, ModuleConfig
from mate.sdk.manifest import Manifest

_WIDGETS = {"secret", "password"}
_AI_KEY = ("ai", "api_key")

Path = tuple[str, ...]


def secret_fields(manifest: Manifest | None) -> set[str]:
    """The ``config_schema`` keys *manifest* declares as secret."""
    props = ((manifest.config_schema if manifest else None) or {}).get("properties")
    if not isinstance(props, dict):
        return set()
    return {
        key
        for key, spec in cast("dict[str, Any]", props).items()
        if isinstance(spec, dict)
        and isinstance(ui := cast("dict[str, Any]", spec).get("ui"), dict)
        and cast("dict[str, Any]", ui).get("widget") in _WIDGETS
    }


def _paths(manifest: Manifest | None) -> list[Path]:
    return [_AI_KEY, *((key,) for key in sorted(secret_fields(manifest)))]


def _parent(cfg: Mapping[str, Any], path: Path) -> dict[str, Any] | None:
    node: Any = cfg
    for part in path[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
    return cast("dict[str, Any]", node) if isinstance(node, dict) else None


def _get(cfg: Mapping[str, Any], path: Path) -> str | None:
    value = (_parent(cfg, path) or {}).get(path[-1])
    return value if isinstance(value, str) and value else None


def secrets_set(manifest: Manifest | None, cfg: Mapping[str, Any]) -> list[str]:
    """Which usable secrets *cfg* holds, as ``ai.api_key`` or the property name."""
    return [
        ".".join(path)
        for path in _paths(manifest)
        if (value := _get(cfg, path)) and secret_box.unseal(value)
    ]


def masked(manifest: Manifest | None, cfg: Mapping[str, Any]) -> dict[str, Any]:
    """*cfg* without its secrets, for a browser.

    Drops sealed values wherever they are: the manifest of a module that is not loaded is
    unknown, and a new version may have renamed a field.
    """
    out = copy.deepcopy(dict(cfg))
    for path in _paths(manifest):
        parent = _parent(out, path)
        if parent is not None:
            parent.pop(path[-1], None)
    return cast("dict[str, Any]", _drop_sealed(out))


def _drop_sealed(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: _drop_sealed(v)
            for k, v in cast("dict[str, Any]", node).items()
            if not (isinstance(v, str) and secret_box.is_sealed(v))
        }
    return node


def opened(manifest: Manifest | None, cfg: Mapping[str, Any]) -> dict[str, Any]:
    """*cfg* with readable secrets, for the module. One that cannot be decrypted is unset."""
    out = copy.deepcopy(dict(cfg))
    for path in _paths(manifest):
        sealed = _get(out, path)
        parent = _parent(out, path)
        if sealed is None or parent is None or not secret_box.is_sealed(sealed):
            continue
        value = secret_box.unseal(sealed)
        if value is None:
            del parent[path[-1]]
        else:
            parent[path[-1]] = value
    return out


def for_storage(
    manifest: Manifest | None, new: Mapping[str, Any], stored: Mapping[str, Any]
) -> dict[str, Any]:
    """*new* as it may be saved over *stored*: new secrets sealed, blank ones kept.

    Refuses a new secret (503) while the server has nothing to encrypt it with.
    """
    out = copy.deepcopy(dict(new))
    for path in _paths(manifest):
        before = _get(stored, path)
        parent = _parent(out, path)
        if parent is None:
            # The whole slice is missing. Without this, a client that does not know the
            # AI card would delete its key.
            if before is not None and path[0] not in out:
                out[path[0]] = copy.deepcopy(stored[path[0]])
            continue
        given = parent.pop(path[-1], "")
        if given is None:
            continue
        if isinstance(given, str) and not given.strip():
            given = before
        if given is None:
            continue
        if given != before:
            try:
                given = secret_box.seal(str(given).strip())
            except secret_box.NoEncryptionKeyError as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Keys and passwords cannot be saved: the server has no encryption "
                    "key. Ask the operator to set SECRETS_ENCRYPTION_KEY.",
                ) from exc
        parent[path[-1]] = given
    # `masked` hides every sealed value, also one whose field this manifest does not name.
    for key, value in stored.items():
        if key not in new and isinstance(value, str) and secret_box.is_sealed(value):
            out[key] = value
    return out


def _resealed(manifest: Manifest | None, cfg: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(cfg))
    for path in _paths(manifest):
        value = _get(out, path)
        parent = _parent(out, path)
        if value is not None and parent is not None and secret_box.needs_sealing(value):
            parent[path[-1]] = secret_box.seal(secret_box.unseal(value) or "")
    return out


async def protect_module_secrets(session: AsyncSession, manifests: Iterable[Manifest]) -> int:
    """Encrypt module secrets stored before encryption or with a replaced server key.

    Runs at startup once the modules are loaded, because only a manifest says which
    settings are secret. Row by row, like ``ai_config.protect_stored_keys``.
    """
    if not secret_box.can_seal():
        return 0
    by_id = {m.id: m for m in manifests}
    changed = 0
    for user_id, module_id in (
        await session.execute(select(ModuleConfig.user_id, ModuleConfig.module_id))
    ).all():
        row = await session.get(ModuleConfig, (user_id, module_id), with_for_update=True)
        if row is not None and row.config_json:
            data = _resealed(by_id.get(module_id), row.config_json)
            if data != row.config_json:
                row.config_json = data
                changed += 1
        await session.commit()
    for key in (
        await session.scalars(select(ControlPolicy.key).where(ControlPolicy.scope == "card"))
    ).all():
        policy = await session.get(ControlPolicy, ("card", key), with_for_update=True)
        value = policy.admin_value_json if policy is not None else None
        if policy is not None and isinstance(value, dict):
            data = _resealed(by_id.get(key.rpartition(":")[0]), value)
            if data != value:
                policy.admin_value_json = data
                changed += 1
        await session.commit()
    return changed


__all__ = [
    "for_storage",
    "masked",
    "opened",
    "protect_module_secrets",
    "secret_fields",
    "secrets_set",
]
