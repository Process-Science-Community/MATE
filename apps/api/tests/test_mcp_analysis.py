"""Tests for the MCP analysis toolset + the structural data wall.

The wall test is the core deliverable: a module whose ``guidance_payload``
(or module-output route) reaches for raw event rows must fail with a clean
``[conflict]`` tool error - never leak rows. Exercised through the REAL path
(the process loader's ``_make_context`` with ``restrict_event_log=True``), not
by monkeypatching ``build_payload``.
"""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import AsyncClient

from mate.api.auth.dependencies import CurrentUser
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog, ModuleConfig, ModuleInstall, UserSetting
from mate.api.mcp.auth import MCPPrincipal
from mate.api.mcp.consent import MCP_EGRESS_CONSENT_KEY
from mate.api.mcp.errors import MCPToolError
from mate.api.mcp.scopes import ALL_SCOPES, SCOPE_MODULES_READ
from mate.api.mcp.toolsets import analysis
from mate.api.modules.cache import DataVersion, ResultCache
from mate.sdk.decorators import route as sdk_route
from mate.sdk.manifest import EventLogRequirements, Manifest, OutputEntry, Requirements

from .conftest import TEST_USER_ID


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class _FakeRequest:
    def __init__(self, principal: MCPPrincipal | None) -> None:
        self.scope: dict[str, object] = {} if principal is None else {"mate_principal": principal}


class _FakeRequestContext:
    def __init__(self, principal: MCPPrincipal | None) -> None:
        self.request = _FakeRequest(principal)


class _FakeCtx:
    """Stand-in for FastMCP's Context - tools only read request_context.request.scope."""

    def __init__(self, principal: MCPPrincipal | None) -> None:
        self.request_context = _FakeRequestContext(principal)


def _principal(user_id: str = TEST_USER_ID, scopes: tuple[str, ...] = ALL_SCOPES) -> MCPPrincipal:
    cu = CurrentUser(id=user_id, email=None, preferred_username=None, name=None, roles=())
    return MCPPrincipal(user=cu, token_id="tok", scopes=scopes, auth_type="pat")


def _ctx(principal: MCPPrincipal | None) -> Any:
    """Typed-as-Any fake ctx so tool signatures (MCPContext) accept it."""
    return _FakeCtx(principal)


async def _seed_log(log_id: str, user_id: str = TEST_USER_ID) -> None:
    """Owned EventLog row + egress consent for the caller."""
    sm = get_sessionmaker()
    async with sm() as session:
        if await session.get(EventLog, log_id) is None:
            session.add(
                EventLog(id=log_id, user_id=user_id, name=log_id, status="ready", created_at=_now())
            )
        consent = await session.get(UserSetting, (user_id, MCP_EGRESS_CONSENT_KEY))
        if consent is None:
            session.add(UserSetting(user_id=user_id, key=MCP_EGRESS_CONSENT_KEY, value_json=True))
        else:
            consent.value_json = True
        await session.commit()


@contextlib.asynccontextmanager
async def _fake_module(
    module_id: str,
    instance: Any,
    *,
    manifest: Manifest | None = None,
    install_for: str | None = TEST_USER_ID,
) -> AsyncGenerator[Any]:
    """Register a fake loaded module on the REAL loader (+ a ModuleInstall row).

    A SimpleNamespace with .id/.manifest/.instance satisfies every read path the
    analysis tools take. The offload-meta cache is pre-seeded to None so
    ``_make_context`` never dereferences the (absent) discovered folder.
    Restores loader + DB state on exit.
    """
    from mate.api.modules import get_module_loader

    loader = cast(Any, get_module_loader())
    man = manifest or Manifest(id=module_id, name=module_id, version="0.0.1", category="other")
    loader.loaded[module_id] = SimpleNamespace(
        id=module_id,
        manifest=man,
        instance=instance,
        discovered=SimpleNamespace(folder=Path(__file__).parent),
        software={},
    )
    loader._offload_meta_cache[module_id] = None
    sm = get_sessionmaker()
    if install_for is not None:
        async with sm() as session:
            if await session.get(ModuleInstall, (install_for, module_id)) is None:
                session.add(
                    ModuleInstall(user_id=install_for, module_id=module_id, source="upload")
                )
            await session.commit()
    try:
        yield loader
    finally:
        loader.loaded.pop(module_id, None)
        loader._offload_meta_cache.pop(module_id, None)
        async with sm() as session:
            if install_for is not None:
                install = await session.get(ModuleInstall, (install_for, module_id))
                if install is not None:
                    await session.delete(install)
                cfg = await session.get(ModuleConfig, (install_for, module_id))
                if cfg is not None:
                    await session.delete(cfg)
            await session.commit()


# ── fake module instances ────────────────────────────────────────────────────


class _RawReadingModule:
    """A module whose guidance_payload tries to read raw event rows."""

    async def guidance_payload(self, ctx: Any) -> Any:
        df = await ctx.event_log.pandas()  # must raise behind the wall
        return {"leaked_rows": df.to_dict()}


class _CuratedModule:
    """A well-behaved module: guidance_payload returns aggregates only."""

    async def guidance_payload(self, ctx: Any) -> Any:
        return {"kpi": 42}


class _OutputModule:
    """Module with output routes: one walled, one reading its own cache."""

    @sdk_route.get("/wall-table")
    async def wall_table(self, ctx: Any) -> Any:
        await ctx.event_log.pandas()  # must raise behind the wall
        return {"items": [{"leak": 1}]}

    @sdk_route.get("/cached-table")
    async def cached_table(self, ctx: Any) -> Any:
        rows = await ctx.cache.get("rows")
        return {"items": rows or []}

    @sdk_route.get("/cache/{key}")
    async def cache_by_key(self, ctx: Any, key: str) -> Any:
        return {"items": await ctx.cache.get(key) or []}


_OUT_MANIFEST = Manifest(
    id="mcpan_out_mod",
    name="Output mod",
    version="0.0.1",
    category="other",
    outputs=[
        OutputEntry(id="walled", shape="table", route="/wall-table"),
        OutputEntry(id="cached", shape="table", route="/cached-table"),
        # A concrete path served by a templated route, as in the e2e_viz fixture.
        OutputEntry(id="templated", shape="table", route="/cache/rows"),
    ],
)


# ── the data wall (core deliverable) ─────────────────────────────────────────


async def test_wall_module_output_blocks_raw_rows(client: AsyncClient) -> None:
    """REAL-path regression: get_module_output on a module whose
    guidance_payload calls ctx.event_log.pandas() fails [conflict] - the
    PermissionError from _RestrictedEventLog surfaces cleanly, no data."""
    await _seed_log("mcpan-wall-log")
    async with _fake_module("mcpan_wall_mod", _RawReadingModule()):
        with pytest.raises(MCPToolError) as ei:
            await analysis.get_module_output(
                _ctx(_principal()), log_id="mcpan-wall-log", module_id="mcpan_wall_mod"
            )
        assert ei.value.code == "conflict"
        assert "no computed results" in str(ei.value)
        assert "leaked_rows" not in str(ei.value)


async def test_wall_lets_curated_output_through(client: AsyncClient) -> None:
    await _seed_log("mcpan-ok-log")
    async with _fake_module("mcpan_ok_mod", _CuratedModule()):
        out = await analysis.get_module_output(
            _ctx(_principal()), log_id="mcpan-ok-log", module_id="mcpan_ok_mod"
        )
        assert out["output"] == {"kpi": 42}


async def test_wall_output_data_blocks_raw_rows_and_serves_cache(client: AsyncClient) -> None:
    """get_module_output_data rides resolve_output → run_output_route with the wall:
    a raw-reading route fails [conflict]; a cache-reading route works."""
    await _seed_log("mcpan-out-log")
    async with _fake_module("mcpan_out_mod", _OutputModule(), manifest=_OUT_MANIFEST):
        with pytest.raises(MCPToolError) as ei:
            await analysis.get_module_output_data(
                _ctx(_principal()),
                module_id="mcpan_out_mod",
                output_id="walled",
                log_id="mcpan-out-log",
            )
        assert ei.value.code == "conflict"
        assert "leak" not in str(ei.value)

        cache = ResultCache(
            "mcpan-out-log", "mcpan_out_mod", TEST_USER_ID, data_version=DataVersion(0, None)
        )
        await cache.set("rows", [{"a": 1}])
        out = await analysis.get_module_output_data(
            _ctx(_principal()),
            module_id="mcpan_out_mod",
            output_id="cached",
            log_id="mcpan-out-log",
        )
        assert out["output"]["shape"] == "table"
        assert out["output"]["data"]["rows"] == [{"a": 1}]

        # Server-side resolution matches `/cache/{key}` and passes key="rows",
        # like the HTTP router does for the browser.
        out = await analysis.get_module_output_data(
            _ctx(_principal()),
            module_id="mcpan_out_mod",
            output_id="templated",
            log_id="mcpan-out-log",
        )
        assert out["output"]["data"]["rows"] == [{"a": 1}]


class _OnDemandModule:
    """Computes when its page asks, like `performance`: no precompute, the result is cached."""

    @sdk_route.get("/kpis")
    async def kpis(self, ctx: Any) -> Any:
        async with ctx.event_log as log:
            df = await log.pandas()
        await ctx.cache.set("kpis", {"events": len(df)})
        return {"items": df.astype(str).to_dict("records")}

    @sdk_route.get("/raw")
    async def raw(self, ctx: Any) -> Any:
        async with ctx.event_log as log:
            return {"items": (await log.pandas()).astype(str).to_dict("records")}

    async def guidance_payload(self, ctx: Any) -> Any:
        return await ctx.cache.get("kpis")


async def test_an_on_demand_module_computes_and_only_its_cached_result_is_read(
    client: AsyncClient,
) -> None:
    """Without this an agent cannot get e.g. the bottlenecks unless somebody opened the page
    before. The route runs with access to the log, so its return value must not get out."""
    from tests.test_modules_loader import _seed_sample_log

    log_id = await _seed_sample_log(client)
    await _seed_log(log_id)  # consent
    manifest = Manifest(
        id="mcpan_demand_mod",
        name="On demand",
        version="0.0.1",
        category="other",
        outputs=[
            OutputEntry(id="kpis", shape="table", route="/kpis"),
            OutputEntry(id="raw", shape="table", route="/raw"),
        ],
    )
    async with _fake_module("mcpan_demand_mod", _OnDemandModule(), manifest=manifest):
        ctx = _ctx(_principal())
        out = await analysis.get_module_output(ctx, log_id=log_id, module_id="mcpan_demand_mod")
        assert out["output"]["events"] > 0
        assert set(out["output"]) == {"events"}

        for output_id in ("raw", "kpis"):
            with pytest.raises(MCPToolError) as ei:
                await analysis.get_module_output_data(
                    ctx, module_id="mcpan_demand_mod", output_id=output_id, log_id=log_id
                )
            assert ei.value.code == "conflict"


async def test_an_output_the_precompute_leaves_out_is_computed_when_asked_for(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery only precomputes the process map; its models must still be readable."""
    from tests.test_modules_loader import _seed_sample_log

    class _Coordinator:
        async def ensure(self, *_args: Any) -> list[Any]:
            return [SimpleNamespace(module_id="mcpan_part_mod", status="ready")]

    class _Module:
        @sdk_route.get("/net")
        async def net(self, ctx: Any) -> Any:
            if (cached := await ctx.cache.get("net")) is None:
                async with ctx.event_log as log:
                    cached = {"items": [{"events": len(await log.pandas())}]}
                await ctx.cache.set("net", cached)
            return cached

    monkeypatch.setattr(analysis, "get_coordinator", _Coordinator)
    log_id = await _seed_sample_log(client)
    await _seed_log(log_id)  # consent
    manifest = Manifest(
        id="mcpan_part_mod",
        name="Partly on demand",
        version="0.0.1",
        category="other",
        outputs=[OutputEntry(id="net", shape="table", route="/net")],
    )
    async with _fake_module("mcpan_part_mod", _Module(), manifest=manifest):
        out = await analysis.get_module_output_data(
            _ctx(_principal()), module_id="mcpan_part_mod", output_id="net", log_id=log_id
        )
    assert out["output"]["data"]["rows"][0]["events"] > 0


async def test_an_account_that_never_opened_the_web_app_has_the_default_modules(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.db.models import User
    from mate.api.modules import get_module_loader

    user_id = "mcpan-fresh-user"
    async with get_sessionmaker()() as session:
        session.add(User(id=user_id, created_at=_now(), last_seen_at=_now()))
        await session.commit()
    await _seed_log("mcpan-fresh-log", user_id)
    async with _fake_module("mcpan_default_mod", _CuratedModule(), install_for=None):
        monkeypatch.setattr(get_module_loader(), "default_module_ids", {"mcpan_default_mod"})
        ctx = _ctx(_principal(user_id))
        listed = await analysis.list_modules(ctx, log_id="mcpan-fresh-log")
        assert [m["module_id"] for m in listed] == ["mcpan_default_mod"]

        # Removed on purpose: it does not come back.
        async with get_sessionmaker()() as session:
            await session.delete(await session.get(ModuleInstall, (user_id, "mcpan_default_mod")))
            await session.commit()
        assert await analysis.list_modules(ctx, log_id="mcpan-fresh-log") == []


async def test_make_context_restrict_passthrough(client: AsyncClient) -> None:
    """Unit check: _make_context(..., restrict_event_log=True) yields a ctx
    whose event_log raises PermissionError on every raw accessor."""
    from mate.api.modules import get_module_loader

    await _seed_log("mcpan-restrict-log")
    loader = cast(Any, get_module_loader())
    ctx = await loader._make_context(
        "mcpan_probe_mod", "mcpan-restrict-log", TEST_USER_ID, restrict_event_log=True
    )
    try:
        with pytest.raises(PermissionError):
            await ctx.event_log.pandas()
        with pytest.raises(PermissionError):
            await ctx.event_log.duckdb_fetch("SELECT 1")
    finally:
        shutil.rmtree(ctx.workdir, ignore_errors=True)


# ── reads ────────────────────────────────────────────────────────────────────


async def test_list_modules_installed_with_availability(client: AsyncClient) -> None:
    await _seed_log("mcpan-list-log")
    async with _fake_module("mcpan_list_mod", _CuratedModule()):
        out = await analysis.list_modules(_ctx(_principal()), log_id="mcpan-list-log")
        entry = next(e for e in out if e["module_id"] == "mcpan_list_mod")
        assert entry["name"] == "mcpan_list_mod"
        assert entry["enabled"] is True
        assert entry["has_guidance"] is True
        assert entry["availability"] == "available"
        assert "reasons" not in entry


async def test_get_process_overview_concurrent_skips_failures(client: AsyncClient) -> None:
    await _seed_log("mcpan-ov-log")
    async with (
        _fake_module("mcpan_ov_ok", _CuratedModule()),
        _fake_module("mcpan_ov_raw", _RawReadingModule()),
    ):
        out = await analysis.get_process_overview(_ctx(_principal()), log_id="mcpan-ov-log")
        assert out["modules"]["mcpan_ov_ok"] == {"kpi": 42}
        assert "mcpan_ov_raw" not in out["modules"]
        assert "not computed yet" in out["skipped"]["mcpan_ov_raw"]


async def test_get_module_results_canonical_public_keys_only(client: AsyncClient) -> None:
    await _seed_log("mcpan-res-log")
    async with _fake_module("mcpan_res_mod", SimpleNamespace()):
        cache = ResultCache(
            "mcpan-res-log", "mcpan_res_mod", TEST_USER_ID, data_version=DataVersion(0, None)
        )
        await cache.set("kpis", {"n": 1})
        await cache.set("model", b"PAR1")
        (cache.dir / "__ai_guidance.json").write_text(json.dumps({"secret": True}))
        variant = cache.dir / "_v_abc"
        variant.mkdir()
        (variant / "kpis.json").write_text(json.dumps({"n": 999}))

        out = await analysis.get_module_results(
            _ctx(_principal()), log_id="mcpan-res-log", module_id="mcpan_res_mod"
        )
        assert out["keys"] == ["kpis"]
        assert out["results"] == {"kpis": {"n": 1}}
        assert out["artifact_keys"] == ["model"]


async def test_results_from_before_a_data_change_are_not_handed_out(client: AsyncClient) -> None:
    """An on-demand module's results stay on disk when the log's data changes. Neither MCP
    nor MATE AI may pass them on as current."""
    from mate.api.routes.ai import ChatContext, _build_context_block
    from tests.test_modules_loader import _seed_sample_log

    log_id = await _seed_sample_log(client)
    await _seed_log(log_id)  # consent
    in_guidance: list[Any] = []

    async def guidance_payload(ctx: Any) -> None:
        in_guidance[:] = [await ctx.cache.get("fitness"), await ctx.cache.exists("fitness")]

    instance = SimpleNamespace(guidance_payload=guidance_payload)

    async def handed_out() -> tuple[dict[str, Any], list[str], str]:
        out = await analysis.get_module_results(_ctx(_principal()), log_id, "mcpan_old_mod")
        chat = await _build_context_block(
            ChatContext(log_id=log_id, module_ids=["mcpan_old_mod"]), TEST_USER_ID
        )
        return out["results"], out["outdated_keys"], chat

    async with _fake_module("mcpan_old_mod", instance) as loader:

        async def cache() -> ResultCache:
            ctx = await loader._make_context("mcpan_old_mod", log_id, TEST_USER_ID)
            shutil.rmtree(ctx.workdir)
            return ctx.cache

        before = await cache()
        await before.set("fitness", {"value": 0.91})
        # Written by a version of MATE that did not record which module version computed it.
        (before.dir / "legacy.json").write_text('{"value": 0.77}')
        results, outdated, chat = await handed_out()
        assert set(results) == {"fitness"} and outdated == ["legacy"]
        assert "0.91" in chat and "0.77" not in chat
        assert in_guidance == [{"value": 0.91}, True]

        changed = await client.put(
            f"/api/v1/event-logs/{log_id}/active-filter",
            json={"filter": [{"field": "activity", "op": "equals", "value": "check stock"}]},
        )
        assert changed.status_code == 200, changed.text
        # A run that began before the change and ends after it.
        await before.set("late", {"value": 0.66})
        results, outdated, chat = await handed_out()
        assert results == {} and outdated == ["fitness", "late", "legacy"]
        assert chat == ""
        assert in_guidance == [None, False]

        await (await cache()).set("fitness", {"value": 0.5})
        results, outdated, _ = await handed_out()
        assert results == {"fitness": {"value": 0.5}} and outdated == ["late", "legacy"]
        # The old run is still going. It must neither replace nor remove the newer result.
        await before.set("fitness", {"value": 0.91})
        await before.delete("fitness")
        results, _, _ = await handed_out()
        assert results == {"fitness": {"value": 0.5}}


async def test_get_module_results_requires_install(client: AsyncClient) -> None:
    await _seed_log("mcpan-res2-log")
    with pytest.raises(MCPToolError) as ei:
        await analysis.get_module_results(
            _ctx(_principal()), log_id="mcpan-res2-log", module_id="mcpan_ghost_mod"
        )
    assert ei.value.code == "not_found"


async def test_list_module_outputs_catalog(client: AsyncClient) -> None:
    await _seed_log("mcpan-cat-log")  # just for consent seeding
    async with _fake_module("mcpan_out_mod", _OutputModule(), manifest=_OUT_MANIFEST):
        out = await analysis.list_module_outputs(_ctx(_principal()))
        mine = [e for e in out if e["module_id"] == "mcpan_out_mod"]
        assert {e["output_id"] for e in mine} == {"walled", "cached", "templated"}
        assert all(e["shape"] == "table" for e in mine)
        assert mine[0]["log_models"] == ["case_centric"]


async def test_get_cached_guidance_empty_then_cached(client: AsyncClient) -> None:
    await _seed_log("mcpan-guid-log")
    out = await analysis.get_cached_guidance(
        _ctx(_principal()), log_id="mcpan-guid-log", module_id="__platform__"
    )
    assert out["cached"] is False and out["guidance"] is None

    record = {
        "guidance": {"interpretation": "x", "recommended_actions": [], "anomaly_flags": []},
        "output_hash": "abc123",
        "generated_at": 1.0,
        "model": "m",
        "provider": "p",
    }
    await ResultCache("mcpan-guid-log", "__platform__", TEST_USER_ID).set("__ai_guidance", record)
    out = await analysis.get_cached_guidance(
        _ctx(_principal()), log_id="mcpan-guid-log", module_id="__platform__"
    )
    assert out["cached"] is True
    assert out["output_hash"] == "abc123"
    assert out["guidance"]["interpretation"] == "x"


# ── writes ───────────────────────────────────────────────────────────────────


async def test_set_module_config_not_owned_is_not_found(client: AsyncClient) -> None:
    await _seed_log("mcpan-cfg0-log")  # consent
    with pytest.raises(MCPToolError) as ei:
        await analysis.set_module_config(
            _ctx(_principal()), module_id="mcpan_ghost_mod", enabled=False
        )
    assert ei.value.code == "not_found"


async def test_set_module_config_merges_partial_updates(client: AsyncClient) -> None:
    await _seed_log("mcpan-cfg-log")  # consent
    async with _fake_module("mcpan_cfg_mod", SimpleNamespace()):
        out = await analysis.set_module_config(
            _ctx(_principal()), module_id="mcpan_cfg_mod", config={"a": 1}, enabled=False
        )
        assert out == {"module_id": "mcpan_cfg_mod", "config": {"a": 1}, "enabled": False}
        # enabled-only update keeps the stored config.
        out2 = await analysis.set_module_config(
            _ctx(_principal()), module_id="mcpan_cfg_mod", enabled=True
        )
        assert out2["config"] == {"a": 1} and out2["enabled"] is True

        sm = get_sessionmaker()
        async with sm() as session:
            row = await session.get(ModuleConfig, (TEST_USER_ID, "mcpan_cfg_mod"))
            assert row is not None and row.enabled is True and row.config_json == {"a": 1}


async def test_wrong_arguments_say_what_is_right(client: AsyncClient) -> None:
    """An agent has only the message. A misspelt setting was stored and reported as a
    success, a wrong parameter named a Python function, and a module without a summary was
    computed first and refused then."""
    log_id = "mcpan-hint-log"
    await _seed_log(log_id)
    params = {"properties": {"top": {"type": "integer", "maximum": 50}}}
    manifest = Manifest(
        id="mcpan_hint_mod",
        name="Hints",
        version="0.0.1",
        category="other",
        config_schema={"properties": {"k": {"type": "number"}}},
        outputs=[
            OutputEntry(id="cached", shape="table", route="/cached-table", params_schema=params)
        ],
    )
    ctx = _ctx(_principal())

    async def refused(call: Any) -> str:
        with pytest.raises(MCPToolError) as ei:
            await call
        assert ei.value.code == "invalid"
        return str(ei.value)

    async with _fake_module("mcpan_hint_mod", _OutputModule(), manifest=manifest):
        mod = "mcpan_hint_mod"
        assert "Settings: k" in await refused(
            analysis.set_module_config(ctx, module_id=mod, config={"kk": 1})
        )
        assert (await analysis.set_module_config(ctx, module_id=mod, config={"k": 1}))[
            "config"
        ] == {"k": 1}
        assert "get_module_output_data: cached" in await refused(
            analysis.get_module_output(ctx, log_id=log_id, module_id=mod)
        )
        for wrong in ({"tpo": 3}, {"top": 999}):
            assert "Parameters: top" in await refused(
                analysis.get_module_output_data(
                    ctx, module_id=mod, output_id="cached", log_id=log_id, params=wrong
                )
            )


async def test_a_module_for_other_logs_says_so(client: AsyncClient) -> None:
    """It said that opening its page would compute it, which no page can."""
    log_id = "mcpan-model-log"
    await _seed_log(log_id)
    manifest = Manifest(
        id="mcpan_ocel_mod",
        name="Objects",
        version="0.0.1",
        category="other",
        requirements=Requirements(event_log=EventLogRequirements(log_model="object_centric")),
    )
    async with _fake_module("mcpan_ocel_mod", _CuratedModule(), manifest=manifest):
        with pytest.raises(MCPToolError, match="does not work on this process"):
            await analysis.get_module_output(
                _ctx(_principal()), log_id=log_id, module_id="mcpan_ocel_mod"
            )


async def test_set_module_config_scope_denied(client: AsyncClient) -> None:
    p = _principal(scopes=(SCOPE_MODULES_READ,))
    with pytest.raises(MCPToolError) as ei:
        await analysis.set_module_config(_ctx(p), module_id="whatever", enabled=True)
    assert ei.value.code == "scope_missing"


async def test_uninstall_module_preview_then_confirm(client: AsyncClient) -> None:
    await _seed_log("mcpan-del-log")  # consent
    async with _fake_module("mcpan_del_mod", SimpleNamespace()):
        preview = await analysis.uninstall_module(_ctx(_principal()), module_id="mcpan_del_mod")
        assert preview["confirmed"] is False
        assert "[confirm_required]" in preview["message"]
        assert preview["preview"]["module_id"] == "mcpan_del_mod"
        assert preview["preview"]["last_owner"] is True
        assert preview["preview"]["removes_shared_artifacts"] is True

        sm = get_sessionmaker()
        async with sm() as session:  # preview must not mutate
            assert await session.get(ModuleInstall, (TEST_USER_ID, "mcpan_del_mod")) is not None

        done = await analysis.uninstall_module(
            _ctx(_principal()), module_id="mcpan_del_mod", confirm=True
        )
        assert done == {"uninstalled": "mcpan_del_mod", "last_owner": True}
        async with sm() as session:
            assert await session.get(ModuleInstall, (TEST_USER_ID, "mcpan_del_mod")) is None


async def test_restore_default_modules_reports_restored(client: AsyncClient) -> None:
    await _seed_log("mcpan-rest-log")  # consent
    out = await analysis.restore_default_modules(_ctx(_principal()))
    assert out == {"restored": []}  # test loader ships no default modules


@pytest.mark.asyncio
async def test_mcp_refuses_no_egress_derived_log_but_allows_delete(tmp_path: Any) -> None:
    from mate.api.mcp.toolsets import datasets, processes

    from .conftest import multi_user_client
    from .hub_support import HUB_USERS, STUDENT, import_log, publish, use

    async with multi_user_client(HUB_USERS, mods=("sample_mod",), tmp_path=tmp_path) as (c, st):
        log_id = await import_log(c, st)
        open_ds = await publish(c, st, log_id, title="Open copy")
        closed_ds = await publish(c, st, log_id, allow_external_ai=False)
        open_id = (await use(c, st, STUDENT, open_ds["slug"])).json()["log"]["id"]
        closed_id = (await use(c, st, STUDENT, closed_ds["slug"])).json()["log"]["id"]
        await _seed_log(closed_id, STUDENT)  # egress consent for the principal
        ctx = _ctx(_principal(STUDENT))

        # The dataset tools find both and hand out the existing copy, but never
        # preview rows, nor statistics of the one that forbids external AI.
        found = await datasets.search_datasets(ctx, q=open_ds["namespace"])
        assert [d["slug"] for d in found["items"]] == [open_ds["slug"]]
        assert "stats" in (await datasets.get_dataset(ctx, open_ds["slug"]))["revision"]
        closed_card = await datasets.get_dataset(ctx, closed_ds["slug"])
        assert not {"stats", "preview"} & closed_card["revision"].keys()
        reused = await datasets.use_dataset(ctx, open_ds["slug"])
        assert (reused["log_id"], reused["created"]) == (open_id, False)
        private = await publish(c, st, log_id, visibility="private")
        with pytest.raises(MCPToolError, match=r"\[not_found\]"):
            await datasets.use_dataset(ctx, private["slug"])

        for call in (
            processes.get_process(ctx, closed_id),
            processes.get_activities(ctx, closed_id),
            analysis.get_module_output(ctx, closed_id, "sample_mod"),
        ):
            with pytest.raises(MCPToolError, match=r"\[forbidden\]"):
                await call

        # A copy whose dataset allows external AI is served - with its attribution.
        detail = await processes.get_process(ctx, open_id)
        assert detail["source_dataset"]["slug"] == open_ds["slug"]
        listed = await processes.list_processes(ctx)
        by_id = {p["id"]: p for p in listed["items"]}
        assert by_id[open_id]["source_dataset"]["citation"] == open_ds["citation"]
        # The no-egress copy is not listed at all - not its name, not its counts
        # (same rule as the AI chat's process catalog).
        assert closed_id not in by_id

        # Deleting sends nothing anywhere: allowed.
        out = await processes.delete_process(ctx, closed_id, confirm=True)
        assert out == {"deleted": True, "log_id": closed_id}
