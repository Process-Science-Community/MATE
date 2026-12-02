"""Dataset-scoped module settings - the per-log half of a module's config.

A manifest marks a ``config_schema`` property ``ui.scope: dataset`` when its
value belongs to the data being analysed (a threshold, a window count) rather
than to the person looking at it (layout, credentials). Those keys resolve per
event log:

    log override (``log_module_configs``)
      → the log owner's per-user value (``module_configs``)
        → absent, so the module's own default applies

Everything else stays per user. The resolved slice is merged into the flat
``ctx.config`` dict, so modules read it exactly as before.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.models import EventLog, LogModuleConfig, ModuleConfig
from mate.sdk.manifest import Manifest

SCOPE_DATASET = "dataset"


def _dataset_ui(manifest: Manifest) -> dict[str, dict[str, Any]]:
    """``{key: ui}`` for every ``config_schema`` property marked ``ui.scope: dataset``."""
    props = (manifest.config_schema or {}).get("properties")
    if not isinstance(props, dict):
        return {}
    return {
        key: spec["ui"]
        for key, spec in props.items()
        if isinstance(spec, dict)
        and isinstance(spec.get("ui"), dict)
        and spec["ui"].get("scope") == SCOPE_DATASET
    }


def dataset_keys(manifest: Manifest) -> set[str]:
    """The ``config_schema`` keys *manifest* marks ``ui.scope: dataset``."""
    return set(_dataset_ui(manifest))


def invalidating_keys(manifest: Manifest) -> set[str]:
    """Dataset keys whose change must drop the module's cached results for the log.

    All of them, unless a property says ``ui.invalidates: false`` - for a module
    that already puts that value into its own cache keys (discovery's heuristics
    thresholds), where wiping the cache would only force needless recomputes.
    """
    return {k for k, ui in _dataset_ui(manifest).items() if ui.get("invalidates") is not False}


async def dataset_parts(
    session: AsyncSession, manifest: Manifest, log: EventLog
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(defaults, overrides)`` for *log*'s dataset keys.

    ``defaults`` is the owner's per-user value for each key that has one;
    ``overrides`` is what the log itself stores. Both only hold dataset keys.
    """
    keys = dataset_keys(manifest)
    if not keys:
        return {}, {}
    owner = await session.get(ModuleConfig, (log.user_id, manifest.id))
    defaults = {k: v for k, v in ((owner and owner.config_json) or {}).items() if k in keys}
    row = await session.get(LogModuleConfig, (log.id, manifest.id))
    overrides = {k: v for k, v in ((row and row.config_json) or {}).items() if k in keys}
    return defaults, overrides


async def apply_dataset_config(
    session: AsyncSession, manifest: Manifest, log: EventLog, cfg: dict[str, Any]
) -> dict[str, Any]:
    """*cfg* with every dataset key replaced by *log*'s resolved value.

    The caller's own values for dataset keys are dropped first: a shared-board
    viewer must compute with the owner's settings, not their own.
    """
    keys = dataset_keys(manifest)
    if not keys:
        return cfg
    defaults, overrides = await dataset_parts(session, manifest, log)
    out = {k: v for k, v in cfg.items() if k not in keys}
    out.update(defaults)
    out.update(overrides)
    return out
