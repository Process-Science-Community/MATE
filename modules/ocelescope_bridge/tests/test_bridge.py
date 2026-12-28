"""End-to-end: MATE route handlers -> real runner process -> probe plugin."""

from __future__ import annotations

import asyncio
import base64
import fcntl
import importlib.util
import os
import shutil
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi import HTTPException
from pydantic import BaseModel, Field

from .conftest import FakeCtx, sample_tables

MODULE_ID = "ocelescope_bridge_bridgeprobe"


def _mod(bridge: Any) -> Any:
    return bridge.OcelescopeBridge()


def _plugin(bridge: Any, module_id: str = MODULE_ID) -> Any:
    return bridge.PluginModule(module_id)


async def _run(
    bridge: Any,
    ctx: FakeCtx,
    method: str,
    config: dict | None = None,
    resources: dict | None = None,
) -> dict:
    run_id = ctx.next_job()
    await _plugin(bridge).run(
        ctx, bridge.RunRequest(method=method, config=config or {}, resources=resources or {})
    )
    return await _plugin(bridge).run_detail(ctx, run_id)


@pytest.mark.asyncio
async def test_describe_lists_methods_inputs_and_providers(bridge: Any, ctx: FakeCtx) -> None:
    res = await _mod(bridge).plugins(ctx)
    assert res["errors"] == []
    (plugin,) = res["plugins"]
    assert plugin["module_id"] == MODULE_ID and plugin["label"] == "Bridge probe"
    methods = {m["name"]: m for m in plugin["methods"]}
    assert set(methods) == {"count", "chain", "merge", "filter_log", "chart", "boom"}
    assert (
        methods["count"]["configuration_schema"]["properties"]["top"]["x-ui-meta"]["type"]
        == "slider"
    )
    assert methods["filter_log"]["providers"] == ["acts_of_type", "types"]
    chain_in = methods["chain"]["inputs"][0]
    assert chain_in["type"] == "resource" and chain_in["resource_label"] == "Activity counts"
    assert methods["merge"]["inputs"][0]["is_list"] is True


@pytest.mark.asyncio
async def test_ocel_options(bridge: Any, ctx: FakeCtx) -> None:
    opts = await _plugin(bridge).ocel_options(ctx)
    assert {o["value"] for o in opts["object_type"]} == {"order", "item"}
    assert {o["value"] for o in opts["event_type"]} == {"create order", "add item", "pay", "ship"}
    assert opts["object_attribute"] == [{"value": "price", "share": 1.0}]
    assert opts["o2o_qualifier"][0]["value"] == "contains"


@pytest.mark.asyncio
async def test_computed_selection_with_dependency(bridge: Any, ctx: FakeCtx) -> None:
    m = _plugin(bridge)
    res = await m.computed(ctx, bridge.ComputedRequest(method="filter_log", providers=["types"]))
    assert sorted(res["values"]["types"]) == ["item", "order"]
    res = await m.computed(
        ctx,
        bridge.ComputedRequest(
            method="filter_log",
            providers=["acts_of_type"],
            input={"pick": {"object_type": "item"}},
        ),
    )
    assert res["values"]["acts_of_type"] == ["add item", "ship"]


@pytest.mark.asyncio
async def test_run_chain_merge_and_ocel_output(bridge: Any, ctx: FakeCtx, tmp_path: Path) -> None:
    count = await _run(bridge, ctx, "count", {"object_types": ["item"], "top": 5})
    assert count["status"] == "done"
    (out,) = count["outputs"]
    assert out["views"][0]["type"] == "table"
    assert {r["activity"]: r["n"] for r in out["views"][0]["rows"]} == {"add item": 2, "ship": 1}

    # Resource chaining: the stored Counts result feeds `chain`, four outputs back.
    # Stored as base64 text, as before 0.2.1, it still does.
    key = f"file:{count['id']}:0"
    ctx.cache.d[key] = base64.b64encode(ctx.cache.d[key]).decode()
    chain = await _run(bridge, ctx, "chain", resources={"counts": [f"{count['id']}:0"]})
    kinds = [o["views"][0]["type"] for o in chain["outputs"]]
    assert kinds == ["graph", "svg", "dot", "json"]
    graph = chain["outputs"][0]["views"][0]
    assert [n["id"] for n in graph["nodes"]] == ["add item", "ship"] and len(graph["edges"]) == 1

    # A list input takes several earlier results.
    merged = await _run(
        bridge, ctx, "merge", resources={"chains": [f"{chain['id']}:0", f"{chain['id']}:0"]}
    )
    # Graph node ids repeat, so the merged chain shows up as its edge count.
    assert len(merged["outputs"][0]["views"][0]["edges"]) == 3

    # An OCEL output downloads as an OCEL 2.0 SQLite file MATE can import again.
    filtered = await _run(
        bridge, ctx, "filter_log", {"pick": {"object_type": "order", "activity": "pay"}}
    )
    (ocel_out,) = filtered["outputs"]
    assert ocel_out["kind"] == "ocel" and ocel_out["summary"] == {"events": 4, "objects": 1}
    resp = await _plugin(bridge).download(ctx, filtered["id"], 0)
    path = tmp_path / "out.sqlite"
    path.write_bytes(resp.body)
    from mate.api.ingest.ocel import parse_ocel

    parsed = parse_ocel(path, flavor="sqlite")
    assert set(parsed.objects["ocel:type"]) == {"order"} and len(parsed.events) == 4

    runs = (await _plugin(bridge).runs(ctx))["runs"]
    assert [r["method"] for r in runs] == ["filter_log", "merge", "chain", "count"]
    assert all(r["status"] == "done" for r in runs)


@pytest.mark.asyncio
async def test_plotly_arrays_arrive_as_plain_lists(bridge: Any, ctx: FakeCtx) -> None:
    """plotly >= 6 stores arrays as base64 typed arrays; the panel needs lists."""
    run = await _run(bridge, ctx, "chart")
    fig = run["outputs"][0]["views"][0]["figure"]
    (trace,) = fig["data"]
    assert trace["type"] == "bar"
    assert dict(zip(trace["x"], trace["y"], strict=True)) == {
        "add item": 2,
        "ship": 1,
        "create order": 1,
        "pay": 1,
    }


@pytest.mark.asyncio
async def test_wrong_resource_type_and_missing_input_are_rejected(
    bridge: Any, ctx: FakeCtx
) -> None:
    count = await _run(bridge, ctx, "count", {"object_types": ["order"], "top": 3})
    with pytest.raises(RuntimeError, match="does not fit"):
        await _run(bridge, ctx, "merge", resources={"chains": [f"{count['id']}:0"]})
    with pytest.raises(RuntimeError, match="needs an earlier result"):
        await _run(bridge, ctx, "chain")


@pytest.mark.asyncio
async def test_plugin_error_and_invalid_config_are_recorded(bridge: Any, ctx: FakeCtx) -> None:
    with pytest.raises(RuntimeError, match="plugin exploded"):
        await _run(bridge, ctx, "boom")
    with pytest.raises(RuntimeError, match="settings: Top: should be less than or equal to 50"):
        await _run(bridge, ctx, "count", {"object_types": ["order"], "top": 999})
    runs = (await _plugin(bridge).runs(ctx))["runs"]
    assert [r["status"] for r in runs] == ["failed", "failed"]
    assert "plugin exploded" in runs[1]["error"]
    # A run refused before the plugin starts opens with its reason, too.
    with pytest.raises(RuntimeError, match="needs an earlier result"):
        await _run(bridge, ctx, "chain")
    assert "needs an earlier" in (await _plugin(bridge).run_detail(ctx, "job3"))["error"]


@pytest.mark.asyncio
async def test_a_stopped_run_does_not_stay_running(
    bridge: Any, ctx: FakeCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()

    async def _hang(*_a: Any, **_k: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    await bridge.describe_plugins()  # cached: only the run itself hangs
    monkeypatch.setattr(bridge, "invoke_runner", _hang)
    m = _plugin(bridge)
    task = asyncio.create_task(_run(bridge, ctx, "count"))
    await started.wait()
    assert [r["status"] for r in (await m.runs(ctx))["runs"]] == ["running"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.cache.d["runs"][0]["status"] == "failed"
    assert "stopped" in (await m.run_detail(ctx, "job1"))["error"]

    # A restart leaves "running" in the stored index with no run behind it.
    ctx.cache.d["runs"][0]["status"] = "running"
    (run,) = (await m.runs(ctx))["runs"]
    assert run["status"] == "failed" and "restart" in run["error"]


@pytest.mark.asyncio
async def test_a_run_that_fails_while_storing_leaves_no_files(
    bridge: Any, ctx: FakeCtx, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _two_outputs(*_a: Any, **_k: Any) -> dict[str, Any]:
        outputs = []
        for n in range(2):
            (tmp_path / str(n)).write_bytes(b"x")
            outputs.append({"file": str(tmp_path / str(n)), "kind": "r", "label": "R"})
        return {"outputs": outputs}

    await bridge.describe_plugins()
    monkeypatch.setattr(bridge, "invoke_runner", _two_outputs)
    store = ctx.cache.set

    async def _full(key: str, value: Any) -> None:
        if key.endswith(":1"):
            raise OSError(28, "No space left on device")
        await store(key, value)

    monkeypatch.setattr(ctx.cache, "set", _full)
    with pytest.raises(OSError, match="No space"):
        await _run(bridge, ctx, "count")
    assert ctx.cache.d["runs"][0]["status"] == "failed"
    assert not [k for k in ctx.cache.d if k.startswith("file:")]


@pytest.mark.asyncio
async def test_deleting_a_run_keeps_a_result_stored_meanwhile(bridge: Any, ctx: FakeCtx) -> None:
    b = {"id": "b", "status": "running"}
    ctx.cache.d["runs"] = [b, {"id": "a", "status": "done"}]
    await asyncio.gather(
        _plugin(bridge).delete_run(ctx, "a"),
        bridge._upsert_summary(ctx, {**b, "status": "done"}),
    )
    assert ctx.cache.d["runs"] == [{"id": "b", "status": "done"}]


@pytest.mark.asyncio
async def test_a_data_change_clears_the_earlier_runs(bridge: Any, ctx: FakeCtx) -> None:
    ctx.cache.d["runs"] = [{"id": "old", "status": "done"}]
    ctx.cache.d["run:old"] = {"outputs": [{}]}
    ctx.cache.d["file:old:0"] = b"x"
    ctx.cache.outdated.add("runs")
    assert await bridge._run_index(ctx) == []
    await bridge._upsert_summary(ctx, {"id": "new", "status": "done"})
    assert ctx.cache.d == {"runs": [{"id": "new", "status": "done"}]}


@pytest.mark.asyncio
async def test_a_run_overtaken_by_a_data_change_leaves_nothing(
    bridge: Any, ctx: FakeCtx, tmp_path: Path
) -> None:
    from mate.api.modules.cache import DataVersion, ResultCache

    def on(revision: int) -> ResultCache:
        version = DataVersion(revision, None)
        return ResultCache("log-1", "bridge", "user-1", root=tmp_path, data_version=version)

    ctx.cache = on(4)
    await bridge._upsert_summary(ctx, {"id": "old", "status": "running"})
    ctx.cache = on(5)
    await bridge._upsert_summary(ctx, {"id": "new", "status": "running"})
    ctx.cache = on(4)
    await ctx.cache.set("file:old:0", b"x")
    await ctx.cache.set("run:old", {"outputs": [{}]})
    await bridge._upsert_summary(ctx, {"id": "old", "status": "done"})
    assert [r["id"] for r in await on(5).get("runs")] == ["new"]
    assert not list(on(5).dir.glob("*old*"))


@pytest.mark.asyncio
async def test_an_update_of_the_bridge_keeps_the_runs(
    bridge: Any, ctx: FakeCtx, tmp_path: Path
) -> None:
    from mate.api.modules.cache import DataVersion, ResultCache

    def on(revision: int, version: str) -> ResultCache:
        data = DataVersion(revision, None)
        return ResultCache(
            "log-1", "b", "user-1", root=tmp_path, data_version=data, module_version=version
        )

    ctx.cache = on(4, "0.2.2")
    await ctx.cache.set("run:old", {"outputs": []})
    await bridge._upsert_summary(ctx, {"id": "old", "status": "done"})
    ctx.cache = on(4, "0.2.3")
    await bridge._upsert_summary(ctx, {"id": "new", "status": "done"})
    assert [r["id"] for r in await bridge._run_index(ctx)] == ["new", "old"]
    assert await ctx.cache.get("run:old") is not None
    ctx.cache = on(5, "0.2.3")
    assert await bridge._run_index(ctx) == []


_LEAVES_A_PROCESS = """
import subprocess, sys
from ocelescope import Plugin

if sys.argv[1] == "describe":
    child = subprocess.Popen(["sleep", "300"])
    (__import__("pathlib").Path(__file__).parents[1] / "child.pid").write_text(str(child.pid))
    print("x" * 5_000_000)


class Leaver(Plugin):
    label = "Leaver"
    version = "1.0"
"""


@pytest.mark.asyncio
async def test_a_plugin_leaves_no_process_behind(bridge: Any, tmp_path: Path) -> None:
    """Its output goes to a file, so a child that holds it open does not block the end."""
    folder = bridge.plugin_dir() / "leaver"
    folder.mkdir()
    (folder / "__init__.py").write_text(_LEAVES_A_PROCESS)
    described = await asyncio.wait_for(bridge.describe_plugins(), 120)
    assert "Leaver" in [p["label"] for p in described["plugins"]]
    pid = int((bridge.plugin_dir() / "child.pid").read_text())
    for _ in range(100):  # init reaps it
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.05)
    pytest.fail("the plugin's child process is still running")


@pytest.mark.asyncio
async def test_choices_are_computed_once_and_requests_share_a_describe(
    bridge: Any, ctx: FakeCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    invoke = bridge.invoke_runner

    async def _count(command: str, *a: Any, **k: Any) -> dict[str, Any]:
        started.append(command)
        return await invoke(command, *a, **k)

    monkeypatch.setattr(bridge, "invoke_runner", _count)
    m = _plugin(bridge)
    await asyncio.gather(m.plugin(ctx), m.plugin(ctx), m.plugin(ctx))
    assert started == ["describe"]
    body = bridge.ComputedRequest(method="filter_log", providers=["types"])
    first = await m.computed(ctx, body)
    assert await m.computed(ctx, body) == first
    assert started == ["describe", "computed"]


@pytest.mark.asyncio
async def test_a_linked_plugin_folder_is_noticed(bridge: Any, tmp_path: Path) -> None:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "__init__.py").write_text("")
    before = bridge._plugin_dir_fingerprint()
    (bridge.plugin_dir() / "linked").symlink_to(folder)
    linked = bridge._plugin_dir_fingerprint()
    (folder / "__init__.py").write_text("x = 1")
    assert len({before, linked, bridge._plugin_dir_fingerprint()}) == 3


@pytest.mark.asyncio
async def test_plugins_changed_by_hand_are_synced_once(
    bridge: Any, ctx: FakeCtx, tmp_path: Path
) -> None:
    m = _mod(bridge)
    synced: list[list[str]] = []

    async def _refresh() -> None:  # what the loader does with it
        synced.append([s.id for s in await m.submodules()])

    ctx.refresh_submodules = _refresh  # type: ignore[method-assign]
    await m.submodules()  # the start
    await m.plugins(ctx)
    assert synced == []
    plugins = tmp_path / "fixture_plugins"
    code = (plugins / "bridge_probe" / "__init__.py").read_text()
    (plugins / "by_hand").mkdir()
    (plugins / "by_hand" / "__init__.py").write_text(
        code.replace("class BridgeProbe(", "class ByHand(")
    )
    await m.plugins(ctx)
    await m.plugins(ctx)
    assert synced == [[MODULE_ID, "ocelescope_bridge_byhand"]]
    shutil.rmtree(plugins / "by_hand")
    await m.plugins(ctx)
    assert synced[1:] == [[MODULE_ID]]


def test_module_ids_fit_the_platform_column() -> None:
    from modules.ocelescope_bridge import module as bridge

    long = "ObjectCentricDirectlyFollowsGraphConformanceChecking"
    plugins = [{"id": n, "name": n, "version": "1.0"} for n in ("Short", long + "A", long + "B")]
    ids = [p["module_id"] for p in bridge._with_module_ids(plugins, [])["plugins"]]
    assert ids[0] == "ocelescope_bridge_short"
    assert len(set(ids)) == 3 and all(len(f"module.{i}.run") <= 64 for i in ids)


@pytest.mark.asyncio
async def test_unknown_plugin_and_deleted_run(bridge: Any, ctx: FakeCtx) -> None:
    with pytest.raises(HTTPException) as e:
        await _plugin(bridge, "ocelescope_bridge_nope").run(ctx, bridge.RunRequest(method="x"))
    assert e.value.status_code == 404
    count = await _run(bridge, ctx, "count", {"object_types": ["order"], "top": 3})
    await _plugin(bridge).delete_run(ctx, count["id"])
    assert (await _plugin(bridge).runs(ctx))["runs"] == []
    assert not any(k.startswith(f"file:{count['id']}") for k in ctx.cache.d)


def _runner() -> Any:
    spec = importlib.util.spec_from_file_location(
        "bridge_run", Path(__file__).parents[1] / "runner" / "run.py"
    )
    assert spec is not None and spec.loader is not None
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    return run


def test_invalid_settings_are_named_as_in_the_form() -> None:
    """Of a choice between two groups of settings, pydantic reports the errors of both."""

    class Event(BaseModel):
        kind: str = Field(title="Activity")

    class Object(BaseModel):
        kind: str = Field(title="Object type")
        other: str

    class Settings(BaseModel):
        pick: Event | Object = Field(title="Selection")
        names: list[int] = []

    run = _runner()
    with pytest.raises(run.InvalidSettingsError) as failed:
        run._settings(Settings, {"pick": {}, "names": [1, "x"]})
    text = run.reason(failed.value)
    assert text.startswith("Check these settings: Selection > Activity: needs a value; Names")
    assert "entry 2: should be a valid integer" in text and "Object type" not in text


def test_object_attribute_columns_become_attribute_values() -> None:
    """MATE keeps object attributes as columns; Ocelescope wants change rows."""
    run = _runner()
    t = sample_tables()
    changes = run.object_changes_from_columns(t["objects"], t["events"]["ocel:timestamp"].dtype)
    assert changes[["ocel:oid", "ocel:field", "price"]].to_dict("records") == [
        {"ocel:oid": "i1", "ocel:field": "price", "price": 2.5},
        {"ocel:oid": "i2", "ocel:field": "price", "price": 4.0},
    ]
    assert (changes["ocel:timestamp"] == pd.Timestamp(0, tz="UTC")).all()
    empty = run.object_changes_from_columns(
        t["objects"].drop(columns=["price"]), t["events"]["ocel:timestamp"].dtype
    )
    assert len(empty) == 0 and "ocel:timestamp" in empty.columns


def _zip_of(folder: Path, dest: Path, inner: str = "bridge_probe") -> Path:
    import zipfile

    with zipfile.ZipFile(dest, "w") as zf:
        for f in folder.rglob("*.py"):
            zf.write(f, f"{inner}/{f.relative_to(folder)}")
    return dest


class _Upload:
    """Stand-in for FastAPI's UploadFile."""

    def __init__(self, path: Path, name: str | None = None) -> None:
        self.filename = name or path.name
        self._data = path.read_bytes()

    async def read(self, n: int = -1) -> bytes:
        return self._data if n < 0 else self._data[:n]


@pytest.mark.asyncio
async def test_plugin_management_is_admin_only(
    bridge: Any, ctx: FakeCtx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .conftest import FIXTURE_PLUGINS

    monkeypatch.setenv("MATE_OCELESCOPE_PLUGIN_DIR", str(tmp_path / "plugins"))
    bridge._describe_cache.clear()
    m = _mod(bridge)
    archive = _zip_of(FIXTURE_PLUGINS / "bridge_probe", tmp_path / "probe.zip")

    for call in (
        m.install_plugin(ctx, _Upload(archive)),
        m.remove_plugin(ctx, "probe.zip"),
        m.setup(ctx),
    ):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 403
    assert (await m.status(ctx))["plugin_dir"] is None

    ctx.is_admin = True
    res = await m.install_plugin(ctx, _Upload(archive))
    assert res == {
        "installed": "probe.zip",
        "plugins": [{"label": "Bridge probe", "version": "0.1.0"}],
    }
    (tmp_path / "plugins" / "README.md").write_text("not a plugin")
    assert (await m.status(ctx))["installed"] == ["probe.zip"]
    assert [p["id"] for p in (await m.plugins(ctx))["plugins"]] == ["probe__bridge_probe"]

    # Not a zip, no plugin package, and a package that does not import are all refused
    # and leave nothing behind.
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip")
    broken_dir = tmp_path / "broken"
    broken_dir.mkdir()
    (broken_dir / "__init__.py").write_text("raise ImportError('missing dependency')\n")
    flat = tmp_path / "flat.zip"
    import zipfile

    with zipfile.ZipFile(flat, "w") as zf:
        zf.writestr("plugin.py", "x = 1\n")
    for bad, code in (
        (junk, 400),
        (flat, 400),
        (_zip_of(broken_dir, tmp_path / "broken.zip", "broken"), 422),
    ):
        with pytest.raises(HTTPException) as e:
            await m.install_plugin(ctx, _Upload(bad))
        assert e.value.status_code == code, (bad, e.value.detail)
    assert (await m.status(ctx))["installed"] == ["probe.zip"]
    # A path in the file name never leaves the plugin folder.
    await m.remove_plugin(ctx, "probe.zip")
    res = await m.install_plugin(ctx, _Upload(archive, "../evil.zip"))
    assert res["installed"] == "evil.zip" and not (tmp_path / "evil.zip").exists()
    await m.remove_plugin(ctx, "evil.zip")
    assert (await m.status(ctx))["installed"] == []
    assert (await m.plugins(ctx))["plugins"] == []


@pytest.mark.asyncio
async def test_each_plugin_is_a_module_and_the_newer_version_runs(
    bridge: Any, ctx: FakeCtx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.sdk.guide import check_guide

    from .conftest import FIXTURE_PLUGINS

    monkeypatch.setenv("MATE_OCELESCOPE_PLUGIN_DIR", str(tmp_path / "plugins"))
    ctx.is_admin = True
    m = _mod(bridge)
    source = FIXTURE_PLUGINS / "bridge_probe"
    await m.install_plugin(ctx, _Upload(_zip_of(source, tmp_path / "probe-0.1.0.zip")))
    newer = tmp_path / "newer"
    newer.mkdir()
    code = (source / "__init__.py").read_text()
    (newer / "__init__.py").write_text(code.replace('version = "0.1.0"', 'version = "0.10.0"'))
    await m.install_plugin(ctx, _Upload(_zip_of(newer, tmp_path / "probe-0.10.0.zip", "renamed")))

    (sub,) = await m.submodules()
    assert (sub.id, sub.name, sub.version) == (MODULE_ID, "Bridge probe", "0.10.0")
    (tmp_path / "HOW_TO_USE.md").write_text(sub.guide)
    assert check_guide(tmp_path, sub.name) == []
    (error,) = (await m.plugins(ctx))["errors"]
    assert error["id"].startswith("probe_0_1_0__") and "Remove one" in error["error"]

    # Removing "probe" leaves the unpacked files of "probe-0.1.0" alone.
    await m.install_plugin(ctx, _Upload(_zip_of(newer, tmp_path / "probe.zip")))
    unpacked = {p.name[:-13] for p in (tmp_path / "plugins" / ".extracted").iterdir()}
    assert unpacked == {"probe", "probe-0.1.0", "probe-0.10.0"}
    await m.remove_plugin(ctx, "probe.zip")
    # Not while a plugin runs: it may still import from its unpacked files.
    (used,) = (tmp_path / "plugins" / ".extracted").glob("probe-" + "[0-9a-f]" * 12)
    fd = os.open(used, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)  # as `_plugin` in run.py
    await m.plugins(ctx)
    assert len(list((tmp_path / "plugins" / ".extracted").iterdir())) == 3
    os.close(fd)
    bridge._describe_cache.clear()
    (tmp_path / "plugins" / ".described.json").unlink()
    await m.plugins(ctx)
    unpacked = {p.name[:-13] for p in (tmp_path / "plugins" / ".extracted").iterdir()}
    assert unpacked == {"probe-0.1.0", "probe-0.10.0"}

    # The older version alone comes back once the newer one is removed.
    await m.remove_plugin(ctx, "probe-0.10.0.zip")
    assert [s.version for s in await m.submodules()] == ["0.1.0"]


@pytest.mark.asyncio
async def test_runs_of_other_plugins_are_listed_apart(bridge: Any, ctx: FakeCtx) -> None:
    await _run(bridge, ctx, "count", {"object_types": ["order"], "top": 3})
    ctx.cache.d["runs"].append(
        {**ctx.cache.d["runs"][0], "id": "other", "module_id": "ocelescope_bridge_other"}
    )
    listed = await _plugin(bridge).runs(ctx)
    assert [r["id"] for r in listed["runs"]] == ["job1"]
    assert [r["id"] for r in listed["others"]] == ["other"]


_WHEEL_PLUGIN = """
from typing import Annotated

import bridge_dep
import tzdata
from ocelescope import OCEL, OCELAnnotation, Plugin, Resource, TableColumn, TableViz, plugin_method


class Found(Resource):
    label = "Found"
    values: dict[str, str]

    def visualize(self) -> TableViz:
        return TableViz(
            columns=[TableColumn(id="k"), TableColumn(id="v")],
            rows=[{"k": k, "v": v} for k, v in sorted(self.values.items())],
        )


class WheelProbe(Plugin):
    label = "Wheel probe"
    version = "1.0.0"

    @plugin_method(label="Which")
    def which(self, ocel: Annotated[OCEL, OCELAnnotation(label="Log")]) -> Found:
        try:
            import bridge_dep_win  # noqa: F401

            win = "loaded"
        except ImportError:
            win = "skipped"
        return Found(values={
            "dep": bridge_dep.helper(len(ocel.events.df)),
            "tzdata": "bundled" if getattr(tzdata, "FAKE", False) else "runtime",
            "win": win,
        })
"""


def _wheel(dest: Path, dist: str, tag: str, pkg: str, code: str) -> Path:
    import zipfile

    whl = dest / f"{dist}-1.0-{tag}.whl"
    info = f"{dist}-1.0.dist-info"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{pkg}/__init__.py", code)
        zf.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n")
        zf.writestr(f"{info}/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        zf.writestr(f"{info}/RECORD", "")
    return whl


@pytest.mark.asyncio
async def test_plugin_with_bundled_wheels(
    bridge: Any, ctx: FakeCtx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wheels in ``<pkg>/wheels`` load like in Ocelescope: compatible ones only, and
    never in place of a package the runtime already has."""
    import zipfile

    src = tmp_path / "src"
    wheels = src / "wheels"
    wheels.mkdir(parents=True)
    (src / "__init__.py").write_text(_WHEEL_PLUGIN)
    _wheel(
        wheels,
        "bridge_dep",
        "py3-none-any",
        "bridge_dep",
        "def helper(n):\n    return f'from wheel: {n} events'\n",
    )
    _wheel(wheels, "bridge_dep_win", "cp27-cp27m-win32", "bridge_dep_win", "")
    # tzdata ships with the runtime (pandas needs it) but is not imported yet.
    _wheel(wheels, "tzdata", "py3-none-any", "tzdata", "FAKE = True\n")
    archive = tmp_path / "wheely.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for f in src.rglob("*"):
            if f.is_file():
                zf.write(f, f"wheel_probe/{f.relative_to(src)}")

    plugin_dir = tmp_path / "plugins"
    monkeypatch.setenv("MATE_OCELESCOPE_PLUGIN_DIR", str(plugin_dir))
    bridge._describe_cache.clear()
    ctx.is_admin = True
    m = _mod(bridge)
    assert (await m.install_plugin(ctx, _Upload(archive)))["plugins"] == [
        {"label": "Wheel probe", "version": "1.0.0"}
    ]

    run_id = ctx.next_job()
    wheel = _plugin(bridge, "ocelescope_bridge_wheelprobe")
    await wheel.run(ctx, bridge.RunRequest(method="which"))
    run = await wheel.run_detail(ctx, run_id)
    assert run["status"] == "done", run
    rows = {r["k"]: r["v"] for r in run["outputs"][0]["views"][0]["rows"]}
    assert rows == {"dep": "from wheel: 5 events", "tzdata": "runtime", "win": "skipped"}

    # Each wheel is unpacked once, next to the plugin, and nothing is left half-done.
    (extracted,) = (plugin_dir / ".extracted").iterdir()
    assert sorted(p.name for p in extracted.iterdir() if p.name.startswith(".wheel-")) == [
        ".wheel-bridge_dep-1.0-py3-none-any",
        ".wheel-tzdata-1.0-py3-none-any",
    ]
    assert not [p for p in extracted.iterdir() if ".tmp" in p.name]
