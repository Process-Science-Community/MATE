"""Analysis toolset: module outputs, results + module lifecycle.

Reads ride the guidance-payload path (curated, aggregate-only module outputs)
plus the module result cache and the module-output layer. Every module read runs
behind the structural data wall (``restrict_event_log=True``): the module sees
its own cached outputs but every raw event-log accessor raises, so nothing can
leak XES/parquet rows into an MCP response. Per-user module ownership
(``module_installs``) gates every module read; writes reuse the module route
internals (admin-lock, ref-counted uninstall, default restore).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import structlog
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog, ModuleConfig, ModuleInstall
from mate.api.hub.gate import source_dataset_for
from mate.api.mcp.core import (
    MCPContext,
    authz,
    confirm_preview,
    ensure_owned_log,
    guarded,
)
from mate.api.mcp.errors import (
    CODE_CONFLICT,
    CODE_INVALID,
    CODE_NOT_FOUND,
    from_http_exception,
    tool_error,
)
from mate.api.mcp.output import CONTINUE, cap, dumps
from mate.api.mcp.registry import mcp_resource, mcp_tool
from mate.api.mcp.scopes import SCOPE_MODULES_MANAGE, SCOPE_MODULES_READ, SCOPE_MODULES_WRITE
from mate.api.modules.cards import AI_KEY, derive_cards
from mate.api.modules.dataset_config import dataset_keys, property_errors
from mate.api.modules.processing import get_coordinator

log = structlog.get_logger("mcp.analysis")

# Per-module budget inside get_process_overview - one slow module must not
# starve the composite (the whole tool still runs under the global timeout).
_OVERVIEW_MODULE_TIMEOUT_S = 8.0

# ResultCache namespace for the process-level (cross-module) AI guidance.
_PLATFORM_GUIDANCE_ID = "__platform__"


_OVERVIEW_BYTES = 20_000
_OVERVIEW_HINT = "Shortened to an overview. get_module_output has the full output of one module."


async def _seed_default_modules(user_id: str) -> None:
    """Give an account that never opened the web app its default modules. The module list
    of the web app does the same; it adds nothing the user removed."""
    from mate.api.modules import get_module_loader
    from mate.api.routes.modules import reconcile_user_default_modules

    async with get_sessionmaker()() as session:
        await reconcile_user_default_modules(session, get_module_loader(), user_id)
        await session.commit()


async def _installed_module_ids(user_id: str) -> set[str]:
    await _seed_default_modules(user_id)
    sm = get_sessionmaker()
    async with sm() as session:
        rows = await session.execute(
            select(ModuleInstall.module_id).where(ModuleInstall.user_id == user_id)
        )
        return set(rows.scalars().all())


async def _ensure_installed(session: AsyncSession, user_id: str, module_id: str) -> None:
    """Per-user module gating: a loaded module the caller hasn't installed is
    not theirs to read (module_installs ref-counts ownership)."""
    if await session.get(ModuleInstall, (user_id, module_id)) is None:
        if module_id in await _installed_module_ids(user_id):
            return
        raise tool_error(CODE_NOT_FOUND, f"Module '{module_id}' is not installed for your account.")


def _no_results_error(log_id: str, module_id: str, reason: str | None = None) -> Exception:
    return tool_error(
        CODE_CONFLICT,
        reason
        or f"Module '{module_id}' has no computed results for this process, and this server cannot "
        "make them: it needs a choice made on its page, or it answers live and stores nothing. "
        f"Its page in the web app: /processes/{log_id}/modules/{module_id}",
    )


async def _ensure_available(row: EventLog, user_id: str, module_id: str) -> None:
    """Refuse a module that cannot work on this log with the reason, before anything runs."""
    from mate.api.modules import get_module_loader

    found = (
        get_module_loader()
        .availability_for(
            detected_schema=row.detected_schema,
            events_count=row.events_count,
            cases_count=row.cases_count,
            installed_module_ids=await _installed_module_ids(user_id),
            log_model=row.log_model,
        )
        .get(module_id)
    )
    if row.status == "ready" and found is not None and found.status == "unavailable":
        raise tool_error(
            CODE_CONFLICT,
            f"Module '{module_id}' does not work on this process: {'; '.join(found.reasons)}",
        )


def _ensure_summary(module_id: str) -> None:
    """get_module_output reads `guidance_payload`; for a module without one, say what to
    call instead of computing it first and failing then."""
    from mate.api.modules import get_module_loader

    loaded = get_module_loader().loaded.get(module_id)
    if loaded is None or callable(getattr(loaded.instance, "guidance_payload", None)):
        return
    outputs = ", ".join(o.id for o in loaded.manifest.outputs)
    raise tool_error(
        CODE_INVALID,
        f"Module '{module_id}' has no summary. "
        + (
            f"Read one of its outputs with get_module_output_data: {outputs}."
            if outputs
            else "get_module_results shows what it stored for this process."
        ),
    )


def _refuse_unknown_settings(
    module_id: str, config: dict[str, Any] | None, stored: set[str] | None
) -> None:
    """A misspelt key was stored and then ignored, and the answer looked like a success.
    *stored*: the account's keys, None for the settings of one log."""
    from mate.api.modules import get_module_loader

    loaded = get_module_loader().loaded.get(module_id)
    declared = ((loaded.manifest.config_schema or {}).get("properties") if loaded else None) or {}
    if loaded is None or not declared:
        return
    if stored is None:
        known = allowed = dataset_keys(loaded.manifest)
    else:
        cards = {c.config_key or c.card_id for c in derive_cards(loaded.manifest)}
        allowed = set(declared)
        known = allowed | stored | cards | {AI_KEY}
    if unknown := sorted(set(config or {}) - known):
        raise tool_error(
            CODE_INVALID,
            f"Unknown setting: {', '.join(unknown)}. Settings: {', '.join(sorted(allowed)) or 'none'}.",
        )


def _check_params(module_id: str, output_id: str, params: dict[str, Any] | None) -> None:
    """Refuse what the output's ``params_schema`` does not allow, in its own words."""
    from mate.api.modules import get_module_loader

    loaded = get_module_loader().loaded.get(module_id)
    entry = (
        next((o for o in loaded.manifest.outputs if o.id == output_id), None) if loaded else None
    )
    if entry is None or not params:
        return
    schema = entry.params_schema or {}
    known = schema.get("properties") or {}
    problems = [f"unknown parameter '{key}'" for key in params if key not in known]
    problems += property_errors(schema, params)
    if problems:
        allowed = ", ".join(known) or "none"
        raise tool_error(CODE_INVALID, f"{'; '.join(problems)}. Parameters: {allowed}.")


async def _compute_outputs(
    user_id: str,
    log_id: str,
    module_id: str,
    output_id: str | None = None,
    params: dict[str, Any] | None = None,
) -> str | None:
    """Fill the cache with what the precompute leaves out, the way opening the page does.

    Runs the routes behind its declared outputs (or only *output_id*) with access to the log
    and drops what they return: the caller reads the result through the data wall
    afterwards, like every other. Returns why nothing could be computed, if the module said.
    """
    from mate.api.modules import get_module_loader

    loader = get_module_loader()
    loaded = loader.loaded.get(module_id)
    entries = [
        o
        for o in (loaded.manifest.outputs if loaded is not None else [])
        if (o.id == output_id if output_id else not (o.params_schema or {}).get("required"))
    ]
    reason: str | None = None
    for route in dict.fromkeys(entry.route for entry in entries):
        try:
            await loader.run_output_route(module_id, route, log_id, user_id, params=params)
        except HTTPException as exc:
            reason = reason or str(exc.detail)
        except Exception as exc:
            log.warning("mcp.compute_outputs.failed", module_id=module_id, error=str(exc))
    return reason


async def _require_computed(user_id: str, log_id: str, module_id: str) -> bool:
    """Start the module's compute for this log if it has not run, and refuse the read
    until it has.

    MCP reads run behind the data wall: they see a module's cached results, never raw
    events, so a module that has not computed for the log has nothing to return - and
    an agent cannot "run the analysis" itself. Modules compute lazily, so ask the
    processing coordinator to start it and hand back the job to wait on. ``False`` for a
    module with nothing to precompute: see :func:`_compute_outputs`.
    """
    coordinator = get_coordinator()
    if coordinator is None:
        return False
    try:
        states = await coordinator.ensure(user_id, log_id, module_id)
    except LookupError as exc:
        raise tool_error(CODE_NOT_FOUND, str(exc)) from exc
    for state in states:
        if state.status == "ready":
            continue
        if state.status in ("failed", "cancelled", "unavailable"):
            detail = f": {state.error}" if state.error else "."
            raise tool_error(
                CODE_CONFLICT,
                f"Module '{state.module_id}' {state.status} for this process{detail}",
            )
        if state.status == "idle":
            raise tool_error(
                CODE_CONFLICT, "The process is not ready yet - wait for its import to finish."
            )
        # Queued or running; a module waiting on another has no job of its own, so
        # point at the first job in flight among the modules it needs.
        job_id = next((s.job_id for s in states if s.job_id and s.status != "ready"), None)
        hint = (
            f"call wait_for_job('{job_id}') and retry"
            if job_id
            else "retry shortly (see list_jobs)"
        )
        raise tool_error(
            CODE_CONFLICT,
            f"Module '{state.module_id}' is computing for this process - {hint}.",
        )
    return bool(states)


async def _attribution(session: AsyncSession, row: EventLog) -> dict[str, Any] | None:
    """Citation for results computed on a log copied from a dataset (else None)."""
    info = await source_dataset_for(session, row)
    if info is None:
        return None
    return {
        "slug": info.slug,
        "title": info.title,
        "revision": info.revision,
        "license_id": info.license_id,
        "citation": info.citation,
    }


async def _module_output(
    user_id: str, log_id: str, module_id: str, path: str | None = None, offset: int = 0
) -> dict[str, Any]:
    from mate.api.routes.ai_guidance import build_payload

    async def _read() -> Any:
        # restrict_event_log=True is the structural data wall: a module whose
        # guidance_payload reaches for raw event rows hits PermissionError
        # instead of leaking them into the MCP response.
        payload, _system, _prefix = await build_payload(
            module_id, log_id, user_id, restrict_event_log=True
        )
        return payload

    sm = get_sessionmaker()
    async with sm() as session:
        row = await ensure_owned_log(session, log_id, user_id)
        await _ensure_installed(session, user_id, module_id)
        _ensure_summary(module_id)
        await _ensure_available(row, user_id, module_id)
        attribution = await _attribution(session, row)
    precomputed = await _require_computed(user_id, log_id, module_id)
    reason: str | None = None
    try:
        try:
            payload = await _read()
        except (HTTPException, PermissionError) as exc:
            if precomputed or (isinstance(exc, HTTPException) and exc.status_code != 409):
                raise
            reason = await _compute_outputs(user_id, log_id, module_id)
            payload = await _read()
    except HTTPException as exc:
        if exc.status_code == 409:
            raise _no_results_error(log_id, module_id, reason) from exc
        raise from_http_exception(exc) from exc
    except PermissionError as exc:
        raise _no_results_error(log_id, module_id, reason) from exc
    out: dict[str, Any] = {"log_id": log_id, "module_id": module_id, "output": payload}
    if attribution is not None:
        out["attribution"] = attribution
    return cap(out, path=path, offset=offset, hint=CONTINUE)


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def list_modules(ctx: MCPContext, log_id: str) -> list[dict[str, Any]]:
    """List your analysis modules and whether they work on a process.

    ``has_guidance``: get_module_output can read it. ``availability``:
    ``available|degraded|unavailable`` for this log, with ``reasons`` if not
    available. ``run_status``: ``idle|queued|running|ready|stale|failed|cancelled|
    unavailable``, null if the module computes on demand. Reading the output
    starts what is ``idle`` or ``stale``.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> list[dict[str, Any]]:
        from mate.api.modules import get_module_loader

        loader = get_module_loader()
        sm = get_sessionmaker()
        async with sm() as session:
            log_row = await ensure_owned_log(session, log_id, p.user.id)
            detected_schema = log_row.detected_schema
            events_count = log_row.events_count
            cases_count = log_row.cases_count
            log_model = log_row.log_model
            rows = await session.execute(
                select(ModuleConfig.module_id, ModuleConfig.enabled).where(
                    ModuleConfig.user_id == p.user.id
                )
            )
            enabled_map: dict[str, bool] = {mid: bool(en) for mid, en in rows.all()}
        installed = await _installed_module_ids(p.user.id)
        coordinator = get_coordinator()
        run_status: dict[str, str] = {}
        if coordinator is not None:
            run_status = {
                s.module_id: s.status for s in await coordinator.list_states(p.user.id, log_id)
            }
        # Same availability computation the GET /modules?log_id= route uses.
        avail_map = loader.availability_for(
            detected_schema=detected_schema,
            events_count=events_count,
            cases_count=cases_count,
            installed_module_ids=installed,
            log_model=log_model,
        )
        out: list[dict[str, Any]] = []
        for mid in sorted(installed):
            loaded = loader.loaded.get(mid)
            if loaded is None:
                continue
            man = loaded.manifest
            avail = avail_map.get(mid)
            entry: dict[str, Any] = {
                "module_id": mid,
                "name": man.name or mid,
                "description": (man.description or "").split(". ")[0],
                "enabled": enabled_map.get(mid, man.default_enabled),
                "has_guidance": callable(getattr(loaded.instance, "guidance_payload", None)),
                "availability": avail.status if avail is not None else None,
                "run_status": run_status.get(mid),
            }
            if avail is not None and avail.status != "available":
                entry["reasons"] = list(avail.reasons)
            out.append(entry)
        return out

    return await guarded(p, "list_modules", {"log_id": log_id}, _impl())


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_module_output(
    ctx: MCPContext, log_id: str, module_id: str, path: str | None = None, offset: int = 0
) -> dict[str, Any]:
    """Get one module's curated analytical output for a process (no raw event rows).

    Starts the module if it has not computed yet. ``path`` (e.g. ``output/summary``)
    and ``offset`` read one part, or what a shortened answer lists in ``omitted``.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p,
        "get_module_output",
        {"log_id": log_id, "module_id": module_id},
        _module_output(p.user.id, log_id, module_id, path, offset),
    )


def _skip_reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return f"timed out after {_OVERVIEW_MODULE_TIMEOUT_S:g}s"
    if isinstance(exc, HTTPException) and exc.status_code != 409:
        return str(exc.detail)
    if isinstance(exc, HTTPException | PermissionError):
        return "not computed yet - get_module_output starts it or says what it needs"
    return f"failed: {type(exc).__name__}"


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_process_overview(ctx: MCPContext, log_id: str) -> dict[str, Any]:
    """What every module already computed for a process, shortened to an overview.

    Modules without a result are listed in ``skipped``; get_module_output starts
    them and has the full output.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> dict[str, Any]:
        from mate.api.routes.ai_guidance import build_payload, enabled_modules_with_guidance

        sm = get_sessionmaker()
        async with sm() as session:
            await ensure_owned_log(session, log_id, p.user.id)
            module_ids = await enabled_modules_with_guidance(session, p.user.id)
        installed = await _installed_module_ids(p.user.id)
        targets = [mid for mid in module_ids if mid in installed]

        async def _one(mid: str) -> Any:
            payload, _system, _prefix = await asyncio.wait_for(
                build_payload(mid, log_id, p.user.id, restrict_event_log=True),
                timeout=_OVERVIEW_MODULE_TIMEOUT_S,
            )
            return payload

        results = await asyncio.gather(*(_one(mid) for mid in targets), return_exceptions=True)
        composite: dict[str, Any] = {}
        skipped: dict[str, str] = {}
        for mid, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                skipped[mid] = _skip_reason(result)
            else:
                composite[mid] = result
        return cap(
            {"log_id": log_id, "modules": composite, "skipped": skipped},
            hint=_OVERVIEW_HINT,
            limit=_OVERVIEW_BYTES,
        )

    return await guarded(p, "get_process_overview", {"log_id": log_id}, _impl())


# ── result cache / module outputs / cached guidance (direct curated reads) ───


async def _module_results(
    user_id: str, log_id: str, module_id: str, path: str | None = None, offset: int = 0
) -> dict[str, Any]:
    from mate.api.modules import get_module_loader
    from mate.api.modules.cache import DataVersion, ResultCache

    sm = get_sessionmaker()
    async with sm() as session:
        data_version = DataVersion.of(await ensure_owned_log(session, log_id, user_id))
        await _ensure_installed(session, user_id, module_id)
    await _require_computed(user_id, log_id, module_id)
    loader = get_module_loader()
    owner = loader.cache_owner(module_id)
    cache = ResultCache(
        log_id,
        owner,
        user_id,
        data_version=data_version,
        module_version=loader.run_version(owner),
    )

    def _foreign(value: Any) -> bool:
        # A submodule shares its parent's cache; an entry that names another
        # submodule in `module_id` is that one's result.
        return owner != module_id and (
            isinstance(value, dict)
            and cast("dict[str, Any]", value).get("module_id", module_id) != module_id
        )

    def _read() -> tuple[dict[str, Any], list[str], list[str]]:
        results: dict[str, Any] = {}
        artifacts: list[str] = []
        outdated: list[str] = []
        try:
            entries = sorted(cache.dir.iterdir())
        except OSError:
            entries = []
        for path in entries:
            # Canonical variant only: `_v_<digest>` filter forks are dirs and
            # `is_file()` skips them. `__`-prefixed keys are internal caches
            # (e.g. the stored AI guidance) - never surfaced here.
            if not path.is_file() or path.stem.startswith("__"):
                continue
            if path.suffix not in (".json", ".parquet", ".bin"):
                continue
            if not cache.is_current_sync(path.stem):
                outdated.append(path.stem)
            elif path.suffix == ".json":
                try:
                    value = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(value, list):
                    value = [item for item in cast("list[Any]", value) if not _foreign(item)]
                if not _foreign(value):
                    results[path.stem] = value
            else:
                artifacts.append(path.stem)
        return results, artifacts, outdated

    results, artifacts, outdated = await asyncio.to_thread(_read)
    return cap(
        {
            "log_id": log_id,
            "module_id": module_id,
            "keys": sorted(results),
            "results": results,
            "artifact_keys": artifacts,
            "outdated_keys": outdated,
        },
        path=path,
        offset=offset,
        hint=CONTINUE,
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_module_results(
    ctx: MCPContext, log_id: str, module_id: str, path: str | None = None, offset: int = 0
) -> dict[str, Any]:
    """Read everything a module stored for a process; get_module_output is the short form.

    ``results`` holds the JSON entries, ``artifact_keys`` the names of binary ones.
    ``outdated_keys`` are from before the log or the module last changed; run the
    module again to get them. ``path`` (e.g. ``results/dfg``) and ``offset`` read one
    part, or what a shortened answer lists in ``omitted``.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p,
        "get_module_results",
        {"log_id": log_id, "module_id": module_id},
        _module_results(p.user.id, log_id, module_id, path, offset),
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_result_method(
    ctx: MCPContext,
    log_id: str,
    module_id: str,
    include_log_name: bool = False,
    include_filter_values: bool = False,
) -> dict[str, Any]:
    """How a module's result for a process was produced, to cite or repeat it.

    ``text`` is ready for a report: module and data version, settings, filter, a hash
    of the log file and the references. ``not_recorded`` says what is missing.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> dict[str, Any]:
        from mate.api.routes.module_origin import get_result_method as method_route

        async with get_sessionmaker()() as session:
            await ensure_owned_log(session, log_id, p.user.id)
            await _ensure_installed(session, p.user.id, module_id)
            try:
                method = await method_route(
                    log_id,
                    module_id,
                    session,
                    p.user,
                    log_name=include_log_name,
                    filter_values=include_filter_values,
                )
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
        return method.model_dump(mode="json", exclude_none=True)

    return await guarded(
        p, "get_result_method", {"log_id": log_id, "module_id": module_id}, _impl()
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def list_module_outputs(ctx: MCPContext) -> list[dict[str, Any]]:
    """List the named data outputs of your modules, for get_module_output_data.

    ``shape`` is table|graph|kpi|tree|blob.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> list[dict[str, Any]]:
        from mate.api.routes.module_outputs import list_outputs as output_catalog

        sm = get_sessionmaker()
        async with sm() as session:
            try:
                entries = await output_catalog(session, p.user)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
        return [e.model_dump(exclude_none=True) for e in entries]

    return await guarded(p, "list_module_outputs", {}, _impl())


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_module_output_data(
    ctx: MCPContext,
    module_id: str,
    output_id: str,
    log_id: str,
    params: dict[str, Any] | None = None,
    path: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Get one named output of a module for a process (ids: list_module_outputs).

    ``params``: see the output's ``params_schema``. ``path`` (e.g. ``output/rows``)
    and ``offset`` read one part, or what a shortened answer lists in ``omitted``.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> dict[str, Any]:
        from mate.api.module_outputs.adapters import resolve_output
        from mate.api.modules import get_module_loader

        sm = get_sessionmaker()
        async with sm() as session:
            row = await ensure_owned_log(session, log_id, p.user.id)
            await _ensure_installed(session, p.user.id, module_id)
            _check_params(module_id, output_id, params)
            await _ensure_available(row, p.user.id, module_id)
            attribution = await _attribution(session, row)
        await _require_computed(p.user.id, log_id, module_id)
        try:
            loader = get_module_loader()
        except HTTPException as exc:
            raise from_http_exception(exc) from exc

        async def _read() -> Any:
            return await resolve_output(
                loader,
                module_id,
                output_id,
                log_id,
                p.user.id,
                params=params,
                restrict_event_log=True,
            )

        reason: str | None = None
        try:
            try:
                envelope = await _read()
            except PermissionError:
                # Not stored: the module has no precompute, or mines this result on demand.
                reason = await _compute_outputs(p.user.id, log_id, module_id, output_id, params)
                envelope = await _read()
        except PermissionError as exc:
            raise _no_results_error(log_id, module_id, reason) from exc
        except HTTPException as exc:
            raise from_http_exception(exc) from exc
        except ValueError as exc:
            raise tool_error(CODE_NOT_FOUND, str(exc)) from exc
        out: dict[str, Any] = {
            "log_id": log_id,
            "module_id": module_id,
            "output_id": output_id,
            "output": envelope.model_dump(by_alias=True),
        }
        if attribution is not None:
            out["attribution"] = attribution
        return cap(out, path=path, offset=offset, hint=CONTINUE)

    return await guarded(
        p,
        "get_module_output_data",
        {"log_id": log_id, "module_id": module_id, "output_id": output_id},
        _impl(),
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_cached_guidance(ctx: MCPContext, log_id: str, module_id: str) -> dict[str, Any]:
    """Read the stored AI interpretation of a module, or of the process with
    ``module_id="__platform__"``. Never starts an AI call; ``cached: false`` if none.
    """
    p = await authz(ctx, SCOPE_MODULES_READ)

    async def _impl() -> dict[str, Any]:
        from mate.api.modules.cache import ResultCache
        from mate.api.routes.ai_guidance import GUIDANCE_CACHE_KEY

        sm = get_sessionmaker()
        async with sm() as session:
            await ensure_owned_log(session, log_id, p.user.id)
            if module_id != _PLATFORM_GUIDANCE_ID:
                await _ensure_installed(session, p.user.id, module_id)
        cached = await ResultCache(log_id, module_id, p.user.id).get(GUIDANCE_CACHE_KEY)
        if not isinstance(cached, dict):
            return {"log_id": log_id, "module_id": module_id, "cached": False, "guidance": None}
        return {
            "log_id": log_id,
            "module_id": module_id,
            "cached": True,
            "guidance": cached.get("guidance"),
            "output_hash": cached.get("output_hash"),
            "generated_at": cached.get("generated_at"),
            "model": cached.get("model"),
            "provider": cached.get("provider"),
        }

    return await guarded(
        p, "get_cached_guidance", {"log_id": log_id, "module_id": module_id}, _impl()
    )


# ── module lifecycle (writes - reuse the module route internals) ─────────────


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_WRITE, write=True, idempotent=True)
async def set_module_config(
    ctx: MCPContext,
    module_id: str,
    config: dict[str, Any] | None = None,
    enabled: bool | None = None,
    log_id: str | None = None,
) -> dict[str, Any]:
    """Change a module's settings and/or its ``enabled`` flag for your account.

    ``config`` is merged onto the current values. With ``log_id`` it changes the
    analysis settings of that log instead, and ``enabled`` is ignored. Values an
    administrator locked do not change; invalid values are rejected.
    """
    p = await authz(ctx, SCOPE_MODULES_WRITE, write=True)

    async def _impl() -> dict[str, Any]:
        from mate.api.routes.modules import (
            DatasetConfigPayload,
            ModuleConfigPayload,
            get_config,
            get_dataset_config,
            put_config,
            put_dataset_config,
        )

        sm = get_sessionmaker()
        async with sm() as session:
            try:
                if log_id is not None:
                    current_ds = await get_dataset_config(module_id, log_id, session, p.user)
                    _refuse_unknown_settings(module_id, config, None)
                    saved_ds = await put_dataset_config(
                        module_id,
                        log_id,
                        DatasetConfigPayload(overrides={**current_ds.overrides, **(config or {})}),
                        session,
                        p.user,
                    )
                    return {"module_id": module_id, "log_id": log_id, "config": saved_ds.config}
                # Same internals as GET/PUT /modules/{id}/config: per-user
                # ownership gate (404) + admin card locks (locked keys kept).
                current = await get_config(module_id, session, p.user)
                _refuse_unknown_settings(module_id, config, set(current.config))
                merged = ModuleConfigPayload(
                    # Merge, don't replace: PUT stores the whole dict, so a
                    # partial ``config`` would otherwise wipe every other key.
                    config={**current.config, **(config or {})},
                    enabled=current.enabled if enabled is None else enabled,
                )
                saved = await put_config(module_id, merged, session, p.user)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
        return {"module_id": module_id, "config": saved.config, "enabled": saved.enabled}

    return await guarded(
        p,
        "set_module_config",
        {"module_id": module_id, "log_id": log_id},
        _impl(),
        mutation=True,
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_MANAGE, write=True, destructive=True)
async def uninstall_module(
    ctx: MCPContext, module_id: str, confirm: bool = False
) -> dict[str, Any]:
    """Remove a module from your account. DESTRUCTIVE.

    Without ``confirm`` it only shows what would happen, e.g. that an uploaded module
    is deleted because you are its last user.
    """
    p = await authz(ctx, SCOPE_MODULES_MANAGE, write=True)

    async def _impl() -> dict[str, Any]:
        from mate.api.modules import get_module_loader
        from mate.api.modules.installs import owner_count
        from mate.api.routes.modules import uninstall

        sm = get_sessionmaker()
        async with sm() as session:
            await _ensure_installed(session, p.user.id, module_id)
            owners = await owner_count(session, module_id)
        try:
            loader = get_module_loader()
        except HTTPException as exc:
            raise from_http_exception(exc) from exc
        loaded = loader.loaded.get(module_id)
        name = loaded.manifest.name if loaded is not None else module_id
        last_owner = owners <= 1
        # Mirrors DELETE /modules/{id}: shared artifacts are only torn down when
        # the last owner uninstalls a non-default (uploaded) module.
        removes_artifacts = last_owner and module_id not in loader.default_module_ids
        if not confirm:
            return confirm_preview(
                "uninstall_module",
                {
                    "module_id": module_id,
                    "name": name,
                    "last_owner": last_owner,
                    "removes_shared_artifacts": removes_artifacts,
                },
            )
        async with sm() as session:
            try:
                await uninstall(module_id, session, p.user)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
        return {"uninstalled": module_id, "last_owner": last_owner}

    return await guarded(p, "uninstall_module", {"module_id": module_id}, _impl(), mutation=True)


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_MANAGE, write=True, idempotent=True)
async def restore_default_modules(ctx: MCPContext) -> dict[str, Any]:
    """Re-add any default modules you previously removed (idempotent).

    Only ever adds the platform defaults - never touches custom uploads.
    Returns the ids that were restored (empty when nothing was missing).
    """
    p = await authz(ctx, SCOPE_MODULES_MANAGE, write=True)

    async def _impl() -> dict[str, Any]:
        from mate.api.routes.modules import restore_defaults

        sm = get_sessionmaker()
        async with sm() as session:
            try:
                resp = await restore_defaults(session, p.user)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
        return {"restored": resp.restored}

    return await guarded(p, "restore_default_modules", {}, _impl(), mutation=True)


# ── curated per-domain tools (thin, friendlier intent over get_module_output) ─


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_bottlenecks(ctx: MCPContext, log_id: str) -> dict[str, Any]:
    """Performance KPIs + the top bottleneck activities for a process."""
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p, "get_bottlenecks", {"log_id": log_id}, _module_output(p.user.id, log_id, "performance")
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_conformance(ctx: MCPContext, log_id: str) -> dict[str, Any]:
    """Conformance fitness/precision + per-activity deviations vs the reference model."""
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p, "get_conformance", {"log_id": log_id}, _module_output(p.user.id, log_id, "conformance")
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_process_model(ctx: MCPContext, log_id: str) -> dict[str, Any]:
    """The discovered process-model overview (activities, paths) for a process."""
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p, "get_process_model", {"log_id": log_id}, _module_output(p.user.id, log_id, "discovery")
    )


@mcp_tool(toolset="analysis", scope=SCOPE_MODULES_READ, idempotent=True)
async def get_drifts(ctx: MCPContext, log_id: str) -> dict[str, Any]:
    """Detected concept drifts (type, time window, confidence) for a process."""
    p = await authz(ctx, SCOPE_MODULES_READ)
    return await guarded(
        p, "get_drifts", {"log_id": log_id}, _module_output(p.user.id, log_id, "cv4cdd")
    )


@mcp_resource("mate://process/{log_id}/module/{module_id}", toolset="analysis")
async def module_output_resource(log_id: str, module_id: str) -> str:
    """One module's curated output as a JSON resource."""
    from mate.api.mcp.server import mcp

    ctx = mcp.get_context()
    p = await authz(ctx, SCOPE_MODULES_READ)  # type: ignore[arg-type]
    result = await guarded(
        p,
        "resource:module_output",
        {"log_id": log_id, "module_id": module_id},
        _module_output(p.user.id, log_id, module_id),
    )
    return dumps(cap(result))
