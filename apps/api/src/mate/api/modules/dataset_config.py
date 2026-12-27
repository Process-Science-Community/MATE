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
from mate.api.modules.config_secrets import secret_fields
from mate.sdk.manifest import Manifest

SCOPE_DATASET = "dataset"
SECRET_WIDGETS = frozenset({"secret", "password"})


def _dataset_ui(manifest: Manifest) -> dict[str, dict[str, Any]]:
    """``{key: ui}`` for every ``config_schema`` property marked ``ui.scope: dataset``.

    A secret never counts: it belongs to a person, and a log's settings are shown to
    everyone the log is shared with.
    """
    props = (manifest.config_schema or {}).get("properties")
    if not isinstance(props, dict):
        return {}
    secret = secret_fields(manifest)
    return {
        key: spec["ui"]
        for key, spec in props.items()
        if key not in secret
        and isinstance(spec, dict)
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


def recorded_settings(manifest: Manifest, cfg: dict[str, Any]) -> dict[str, Any]:
    """The analysis settings a result was computed with, for its stamp: every dataset key
    of *cfg* or its default in the schema.

    Only these keys. The rest of a config belongs to the account and can hold passwords and
    API keys; one marked as a secret stays out even if it is dataset-scoped.
    """
    props: dict[str, Any] = (manifest.config_schema or {}).get("properties") or {}
    return {
        key: cfg.get(key, props[key].get("default"))
        for key, ui in sorted(_dataset_ui(manifest).items())
        if ui.get("widget") not in SECRET_WIDGETS
    }


def unrecorded_settings(manifest: Manifest) -> list[str]:
    """The names of the settings :func:`recorded_settings` leaves out."""
    props: dict[str, Any] = (manifest.config_schema or {}).get("properties") or {}
    return sorted(props.keys() - recorded_settings(manifest, {}).keys())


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


def validate_config(manifest: Manifest, values: dict[str, Any]) -> list[str]:
    """Problems with *values* against *manifest*'s ``config_schema`` properties.

    Only keys the schema declares are checked (``ai`` / model-store slices and
    unknown keys pass through); ``None`` means "unset" and is always allowed.
    """
    return property_errors(manifest.config_schema or {}, values)


def property_errors(schema: dict[str, Any], values: dict[str, Any]) -> list[str]:
    """Problems with *values* against the ``properties`` of a manifest's *schema*."""
    from jsonschema import Draft202012Validator

    props = schema.get("properties")
    if not isinstance(props, dict):
        return []
    errors: list[str] = []
    for key, value in values.items():
        spec = props.get(key)
        if value is None or not isinstance(spec, dict):
            continue
        # `ui` is a MATE extension, not JSON Schema; strip it so it never trips a keyword.
        rules = {k: v for k, v in spec.items() if k != "ui"}
        for err in Draft202012Validator(rules).iter_errors(value):
            errors.append(f"{key}: {err.message}")
    return errors


def drop_inherited(
    manifest: Manifest, overrides: dict[str, Any], defaults: dict[str, Any]
) -> dict[str, Any]:
    """*overrides* without the keys equal to what the log would inherit anyway.

    Storing such a value would silently pin the log: a later change of the
    owner's default would no longer reach it, with nothing in the UI to show why.
    """
    props = (manifest.config_schema or {}).get("properties") or {}
    out: dict[str, Any] = {}
    for key, value in overrides.items():
        spec = props.get(key) if isinstance(props, dict) else None
        inherited = defaults.get(key, spec.get("default") if isinstance(spec, dict) else None)
        if value is not None and value != inherited:
            out[key] = value
    return out


async def invalidate_inheriting_logs(
    session: AsyncSession,
    manifest: Manifest,
    owner_id: str,
    changed: set[str],
) -> int:
    """Refresh the owner's logs that inherit a changed per-user dataset default.

    A log that overrides every changed key computes with its own values and is
    left alone. Returns how many logs were invalidated.
    """
    from sqlalchemy import select

    from mate.api.modules.processing import get_coordinator

    keys = changed & invalidating_keys(manifest)
    coordinator = get_coordinator()
    if not keys or coordinator is None:
        return 0
    log_ids = (await session.scalars(select(EventLog.id).where(EventLog.user_id == owner_id))).all()
    overrides = {
        row.log_id: set(row.config_json or {})
        for row in await session.scalars(
            select(LogModuleConfig).where(
                LogModuleConfig.module_id == manifest.id,
                LogModuleConfig.log_id.in_(log_ids),
            )
        )
    }
    n = 0
    for log_id in log_ids:
        if keys <= overrides.get(log_id, set()):
            continue
        if await invalidate_log(session, manifest.id, owner_id, log_id):
            n += 1
    return n


async def invalidate_module_everywhere(session: AsyncSession, manifest: Manifest) -> int:
    """Refresh the module's results on every log (an admin lock changed its config).

    Walks all logs, not just precompute runs, so modules that compute inline on
    a cache miss are covered too; ``invalidate_log`` skips logs without results.
    """
    from sqlalchemy import select

    if not invalidating_keys(manifest):
        return 0
    rows = (await session.execute(select(EventLog.id, EventLog.user_id))).all()
    n = 0
    for log_id, user_id in rows:
        if await invalidate_log(session, manifest.id, user_id, log_id):
            n += 1
    return n


async def invalidate_log(
    session: AsyncSession, module_id: str, user_id: str, log_id: str, *, has_run: bool = False
) -> bool:
    """Drop and re-run one module's results for one log; ``False`` if there were none."""
    import contextlib

    from mate.api.config import get_settings
    from mate.api.db.models import LogModuleRun
    from mate.api.modules.loader import get_module_loader
    from mate.api.modules.processing import get_coordinator

    coordinator = get_coordinator()
    if coordinator is None:
        return False
    # Skip logs the module never touched - ResultCache() would create empty dirs.
    owner = get_module_loader().cache_owner(module_id)
    cache_dir = get_settings().module_results_dir_for(user_id) / log_id / owner
    if not has_run and not cache_dir.exists():
        has_run = await session.get(LogModuleRun, (log_id, module_id)) is not None
        if not has_run:
            return False
    # LookupError: the module is no longer available for this log.
    with contextlib.suppress(LookupError):
        await coordinator.invalidate(user_id, log_id, module_id)
        return True
    return False
