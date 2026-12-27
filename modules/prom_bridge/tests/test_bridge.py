"""ProM Bridge: connection logic (unit) and MATE routes -> real mate-prom sidecar (end-to-end)."""

from __future__ import annotations

import base64
import io
from typing import Any

import pytest
from fastapi import HTTPException, UploadFile
from modules.prom_bridge import module as bridge

from .conftest import FakeCtx

# ---------------------------------------------------------------- unit


def test_settings_resolve_config_then_env_then_default() -> None:
    env = {"MATE_PROM_URL": "http://prom:8095/", "MATE_PROM_TOKEN": "t"}
    assert bridge.resolve_settings({}, env) == bridge.Settings("http://prom:8095", "t")
    assert (
        bridge.resolve_settings({"prom_url": "http://x:1", "token": " "}, env).url == "http://x:1"
    )
    assert bridge.resolve_settings({}, {}) == bridge.Settings(bridge.DEFAULT_URL, "")


def test_fits_by_kind_and_by_java_type() -> None:
    net_param = {
        "role": "input",
        "kinds": ["petrinet", "accepting_petrinet"],
        "java_type": "x.Petrinet",
    }
    tree_param = {"role": "object", "java_type": "x.ProcessTree"}
    assert bridge.fits(net_param, {"kind": "accepting_petrinet", "types": []})
    assert not bridge.fits(net_param, {"kind": "log", "types": ["x.XLog"]})
    assert bridge.fits(
        tree_param, {"kind": "other", "types": ["x.ProcessTreeImpl", "x.ProcessTree"]}
    )
    assert not bridge.fits(tree_param, {"kind": "other", "types": ["x.EfficientTree"]})


def test_group_of() -> None:
    assert bridge.group_of({"name": "Inductive Miner", "adapter": True}) == "Recommended"
    assert bridge.group_of({"name": "Alpha Miner"}) == "Discovery"
    assert bridge.group_of({"name": "Social Network (HoW) miner"}) == "Discovery"
    assert bridge.group_of({"name": "Convert Heuristics net into Petri net"}) == "Model conversion"


@pytest.mark.asyncio
async def test_health_reports_unreachable_engine() -> None:
    ctx = FakeCtx("http://127.0.0.1:9")  # nothing listens on the discard port
    res = await bridge.ProMBridge().health(ctx)
    assert res["status"] == "unreachable"
    assert "run-local.sh" in res["detail"]


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(io.BytesIO(data), filename=name)


@pytest.mark.asyncio
async def test_extension_routes_need_an_admin_and_a_safe_name() -> None:
    ctx = FakeCtx("http://127.0.0.1:9")
    b = bridge.ProMBridge()
    for call in (
        b.extensions(ctx),
        b.install_extension(ctx, _upload("x.jar", b"PK")),
        b.remove_extension(ctx, "x.jar"),
        b.restart(ctx),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 403
    ctx.is_admin = True
    for name in ("a b.jar", "x.exe", ".hidden.jar"):
        with pytest.raises(HTTPException) as exc:
            await b.install_extension(ctx, _upload(name, b"PK"))
        assert exc.value.status_code == 400, name


# ---------------------------------------------------------------- end-to-end


def _variant(cat: dict, plugin: str, param_types: list[str]) -> dict:
    for p in cat["plugins"]:
        if p["name"] != plugin:
            continue
        for v in p["variants"]:
            if [x["java_type"].split(".")[-1] for x in v["params"]] == param_types:
                return v
    raise AssertionError(f"variant not found: {plugin} {param_types}")


async def _run(ctx: FakeCtx, variant: dict, inputs: list[dict[str, Any]]) -> dict:
    run_id = ctx.next_job()
    await bridge.ProMBridge().run(
        ctx,
        bridge.RunRequest(variant=variant["id"], inputs=[bridge.InputValue(**i) for i in inputs]),
    )
    return await bridge.ProMBridge().run_detail(ctx, run_id)


@pytest.mark.asyncio
async def test_catalog_groups_adapters_first(ctx: FakeCtx) -> None:
    cat = await bridge.ProMBridge().plugins(ctx)
    assert cat["plugins"][0]["group"] == "Recommended"
    names = {p["name"] for p in cat["plugins"]}
    assert {"Inductive Miner", "Conformance checking with alignments", "Alpha Miner"} <= names
    # Swing visualizers and file importers are never offered
    assert not any(n.lower().startswith(("import ", "visualize", "open ")) for n in names)


@pytest.mark.asyncio
async def test_mine_align_download_and_chain(ctx: FakeCtx) -> None:
    cat = await bridge.ProMBridge().plugins(ctx)
    im = await _run(
        ctx,
        _variant(cat, "Inductive Miner", ["XLog", "Adapters$InductiveMinerSettings"]),
        [
            {"source": "log"},
            {"source": "value", "value": {"variant": "IMf", "noiseThreshold": 0.0}},
        ],
    )
    assert im["status"] == "done", im
    net, tree = im["outputs"]
    assert net["kind"] == "accepting_petrinet" and net["view"]["type"] == "graph" and net["stored"]
    assert "key" not in net  # engine keys stay server-side
    assert "seq(" in tree["view"]["text"] or "xor(" in tree["view"]["text"]

    pnml = await bridge.ProMBridge().download(ctx, im["id"], 0)
    assert b"<pnml" in pnml.body[:500]

    al = await _run(
        ctx,
        _variant(
            cat,
            "Conformance checking with alignments",
            ["XLog", "AcceptingPetriNet", "Adapters$AlignmentSettings"],
        ),
        [
            {"source": "log"},
            {"source": "result", "ref": f"{im['id']}:0"},
            {"source": "value", "value": {}},
        ],
    )
    assert al["status"] == "done", al
    table = al["outputs"][0]["view"]
    assert table["type"] == "table" and "Trace Fitness" in table["caption"]

    hm = await _run(
        ctx,
        _variant(
            cat,
            "Mine for a Heuristics Net using Heuristics Miner",
            ["XLog", "HeuristicsMinerSettings"],
        ),
        [{"source": "log"}, {"source": "value", "value": {}}],
    )
    conv = await _run(
        ctx,
        _variant(cat, "Convert Heuristics net into Petri net", ["HeuristicsNet"]),
        [{"source": "result", "ref": f"{hm['id']}:0"}],
    )
    assert conv["status"] == "done", conv
    assert conv["outputs"][0]["kind"] == "accepting_petrinet"


@pytest.mark.asyncio
async def test_lost_result_is_reimported_from_its_file(ctx: FakeCtx) -> None:
    cat = await bridge.ProMBridge().plugins(ctx)
    alpha = await _run(
        ctx,
        _variant(cat, "Alpha Miner", ["XLog", "XEventClassifier"]),
        [{"source": "log"}, {"source": "value", "value": "EVENT_NAME"}],
    )
    assert alpha["status"] == "done", alpha
    # Simulate an engine restart: drop the whole session.
    sid = await ctx.cache.get("session")
    async with bridge.client_for(ctx) as client:
        await client._request("DELETE", f"/sessions/{sid}")
    bpmn = await _run(
        ctx,
        _variant(cat, "Convert Petri net to BPMN diagram", ["PetrinetGraph"]),
        [{"source": "result", "ref": f"{alpha['id']}:0"}],
    )
    assert bpmn["status"] == "done", bpmn
    assert bpmn["outputs"][0]["view"]["type"] == "graph"


@pytest.mark.asyncio
async def test_failures_are_recorded_and_wrong_inputs_rejected(ctx: FakeCtx) -> None:
    cat = await bridge.ProMBridge().plugins(ctx)
    conv = _variant(cat, "Convert Heuristics net into Petri net", ["HeuristicsNet"])
    with pytest.raises(RuntimeError, match="needs the event log or an earlier result"):
        await _run(ctx, conv, [{"source": "value", "value": 1}])
    alpha = await _run(
        ctx,
        _variant(cat, "Alpha Miner", ["XLog", "XEventClassifier"]),
        [{"source": "log"}, {"source": "value", "value": "EVENT_NAME"}],
    )
    with pytest.raises(RuntimeError, match="does not fit"):
        await _run(ctx, conv, [{"source": "result", "ref": f"{alpha['id']}:0"}])
    runs = (await bridge.ProMBridge().runs(ctx))["runs"]
    assert runs[0]["status"] == "failed" and "does not fit" in runs[0]["error"]
    await bridge.ProMBridge().delete_run(ctx, alpha["id"])
    with pytest.raises(HTTPException):
        await bridge.ProMBridge().run_detail(ctx, alpha["id"])


def test_b64_roundtrip_helper_is_stdlib() -> None:
    # Stored exchange files are base64 strings in the module cache.
    assert base64.b64decode(base64.b64encode(b"<pnml/>").decode()) == b"<pnml/>"


@pytest.mark.asyncio
async def test_extension_upload_rejects_what_is_no_jar(ctx: FakeCtx) -> None:
    ctx.is_admin = True
    b = bridge.ProMBridge()
    before = await b.extensions(ctx)
    for name, data in (("broken.jar", b"not a zip"), ("empty.zip", b"PK\x05\x06" + b"\0" * 18)):
        with pytest.raises(HTTPException) as exc:
            await b.install_extension(ctx, _upload(name, data))
        assert exc.value.status_code == 422, name
    assert (await b.extensions(ctx))["files"] == before["files"]
