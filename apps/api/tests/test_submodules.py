"""Modules a module brings along at runtime (`Module.submodules`), on the real loader."""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
from httpx import AsyncClient

from tests.conftest import TEST_USER_ID, _sample_mod_client
from tests.test_modules_loader import _seed_sample_log

M = "/api/v1/modules"


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    # Not seeded: a submodule reaches users the way a repo default does.
    async with _sample_mod_client(tmp_path, seed=False, mod="host_mod") as c:
        yield c


async def _listed(client: AsyncClient) -> dict[str, dict]:
    return {m["id"]: m for m in (await client.get(M)).json()}


@pytest.mark.asyncio
async def test_submodule_is_a_module_of_its_own(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mods = await _listed(client)
    assert set(mods) == {"host_mod", "host_mod_alpha"}
    alpha = mods["host_mod_alpha"]
    assert (alpha["name"], alpha["version"], alpha["has_guide"]) == ("Alpha", "1.0", True)
    assert alpha["enabled"] and not mods["host_mod"]["enabled"]
    assert (await client.get(f"{M}/host_mod_alpha/name")).json() == {
        "name": "alpha",
        "module_id": "host_mod_alpha",
    }
    guide = (await client.get(f"{M}/host_mod_alpha/guide")).json()
    assert guide["markdown"] == "# How to use Alpha"

    # Results live with the parent, so its other submodules can build on them.
    log_id = await _seed_sample_log(client)
    await client.post(f"{M}/host_mod_alpha/note?log_id={log_id}")
    assert (await client.get(f"{M}/host_mod/note?log_id={log_id}")).json() == {"note": "alpha"}
    # Each of the two names only what it computed itself, with its own version.
    origin = f"/api/v1/event-logs/{log_id}/modules/{{}}/origin"
    computed = (await client.get(origin.format("host_mod_alpha"))).json()["computed"]
    assert computed["module_version"].startswith("1.0")
    assert computed["last_at"] is not None
    assert (await client.get(origin.format("host_mod"))).json()["computed"] is None
    # MCP and the AI chat read them there as well, without another submodule's.
    from mate.api.mcp.toolsets.analysis import _module_results
    from mate.api.modules import get_module_loader
    from mate.api.routes.ai import ChatContext, _build_context_block

    ctx = await cast(Any, get_module_loader())._make_context("host_mod", log_id, TEST_USER_ID)
    shutil.rmtree(ctx.workdir)
    cache = ctx.cache
    own, other = {"module_id": "host_mod_alpha"}, {"module_id": "host_mod_beta"}
    await cache.set("runs", [own, other])
    await cache.set("run-beta", other)
    out = await _module_results(TEST_USER_ID, log_id, "host_mod_alpha")
    assert out["results"] == {"note": "alpha", "runs": [own]}
    assert set((await _module_results(TEST_USER_ID, log_id, "host_mod"))["keys"]) == {
        "note",
        "run-beta",
        "runs",
    }
    monkeypatch.setattr(
        get_module_loader().loaded["host_mod_alpha"].instance,
        "guidance_payload",
        lambda ctx: None,
        raising=False,
    )
    block = await _build_context_block(
        ChatContext(log_id=log_id, module_ids=["host_mod_alpha"]), TEST_USER_ID
    )
    assert '"note": "alpha"' in block
    assert not (cache.dir.parent / "host_mod_alpha").exists()
    # A changed analysis setting of the submodule clears them there, too.
    await client.put(
        f"{M}/host_mod_alpha/datasets/{log_id}/config", json={"overrides": {"threshold": 0.9}}
    )
    assert (await client.get(f"{M}/host_mod/note?log_id={log_id}")).json() == {"note": None}


@pytest.mark.asyncio
async def test_a_submodule_follows_the_parents_setting_until_it_has_its_own(
    client: AsyncClient,
) -> None:
    from mate.api.modules import get_module_loader

    await _listed(client)  # first visit grants the defaults

    async def save(module_id: str, config: dict) -> None:
        saved = await client.put(f"{M}/{module_id}/config", json={"config": config})
        assert saved.status_code == 200, saved.text

    async def seen() -> dict:
        """What the settings page shows; a handler must compute with the same."""
        shown = (await client.get(f"{M}/host_mod_alpha/config")).json()["config"]
        ctx = await get_module_loader()._make_context("host_mod_alpha", "", TEST_USER_ID)
        ctx.workdir.rmdir()
        assert ctx.config.value == shown
        return shown

    # `threshold` belongs to a log, so it does not carry over.
    await save("host_mod", {"limit": 120, "threshold": 0.9})
    assert await seen() == {"limit": 120}
    # The page saves the whole form. That must not pin the inherited value.
    await save("host_mod_alpha", {"limit": 120, "threshold": 0.7})
    await save("host_mod", {"limit": 60})
    assert await seen() == {"limit": 60, "threshold": 0.7}
    await save("host_mod_alpha", {"limit": 5})
    await save("host_mod", {"limit": 5})
    await save("host_mod_alpha", {"limit": 5})  # its own value, though the parent's is equal
    await save("host_mod", {"limit": 90})
    assert await seen() == {"limit": 5}


@pytest.mark.asyncio
async def test_refresh_loads_updates_and_unloads(client: AsyncClient) -> None:
    await _listed(client)  # first visit grants the defaults
    await client.post(f"{M}/host_mod/parts", json={"alpha": "2.0", "beta": "1.0"})
    mods = await _listed(client)
    assert set(mods) == {"host_mod", "host_mod_alpha", "host_mod_beta"}
    assert mods["host_mod_alpha"]["version"] == "2.0"
    assert (await client.get(f"{M}/host_mod_beta/name")).json()["name"] == "beta"

    # An id outside the parent's own name space is refused: it could pose as another module.
    # So is one the database columns do not hold: Postgres would fail every module list.
    parts = {"beta": "1.0", "sample_mod": "1.0", "x" * 56: "1.0"}
    await client.post(f"{M}/host_mod/parts", json=parts)
    assert set(await _listed(client)) == {"host_mod", "host_mod_beta"}
    assert (await client.get(f"{M}/host_mod_alpha/name")).status_code == 404


@pytest.mark.asyncio
async def test_reloading_or_unloading_the_parent_takes_its_submodules_along(
    client: AsyncClient,
) -> None:
    from mate.api.modules import get_module_loader

    loader = get_module_loader()
    parent = loader.loaded["host_mod"].discovered
    before = loader.loaded["host_mod_alpha"].instance
    await loader.load_one(parent.folder, parent.manifest)
    assert loader.loaded["host_mod_alpha"].instance is not before
    assert (await client.get(f"{M}/host_mod_alpha/name")).status_code == 200
    await loader.unload_one("host_mod")
    assert not loader.loaded and not loader.default_module_ids & {"host_mod_alpha"}
