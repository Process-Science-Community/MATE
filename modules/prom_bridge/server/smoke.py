"""End-to-end smoke test of a running mate-prom server (stdlib only).

    python3 smoke.py [log.xes] [http://localhost:8095]

Imports the log, runs the Alpha Miner, the Inductive Miner adapter, alignments
on the mined net, a social network miner and a chained heuristics-net -> Petri
net conversion, exports the net as PNML and drops the session. Exits non-zero
on the first failure.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

LOG = sys.argv[1] if len(sys.argv) > 1 else "../../../apps/api/tests/fixtures/sample.xes"
BASE = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8095"
TOKEN = os.environ.get("MATE_PROM_TOKEN", "")


def call(
    method: str, path: str, body: bytes | None = None, ctype: str = "application/json"
) -> bytes:
    req = urllib.request.Request(BASE + path, data=body, method=method)
    req.add_header("Content-Type", ctype)
    if TOKEN:
        req.add_header("X-Mate-Prom-Token", TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=600) as res:
            return res.read()
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> {exc.code}: {exc.read().decode()[:2000]}") from exc


def variant(catalog: dict, plugin: str, param_types: list[str]) -> str:
    for p in catalog["plugins"]:
        if p["name"] != plugin:
            continue
        for v in p["variants"]:
            if [x["java_type"].split(".")[-1] for x in v["params"]] == param_types:
                return v["id"]
    raise SystemExit(f"variant not found: {plugin} {param_types}")


def run(sid: str, vid: str, inputs: list[dict]) -> dict:
    t = time.time()
    res = json.loads(
        call(
            "POST", f"/sessions/{sid}/run", json.dumps({"variant": vid, "inputs": inputs}).encode()
        )
    )
    for o in res["outputs"]:
        v = o["view"]
        detail = (
            f"{len(v['nodes'])} nodes"
            if v["type"] == "graph"
            else f"{len(v['rows'])} rows {v.get('caption', '')}"
            if v["type"] == "table"
            else (v.get("text") or v.get("dot") or v.get("message") or "")[:80].replace("\n", " ")
        )
        print(
            f"    -> {o['label']}: {o['kind']} {o['java_type'].split('.')[-1]} [{v['type']}] {detail}"
        )
    print(f"    ({time.time() - t:.1f}s)")
    return res


def main() -> None:
    health = json.loads(call("GET", "/health"))
    print("health", health)
    catalog = json.loads(call("GET", "/plugins"))
    sid = uuid.uuid4().hex
    with open(LOG, "rb") as f:
        log = json.loads(
            call(
                "POST",
                f"/sessions/{sid}/objects?kind=log&name=log.xes",
                f.read(),
                "application/octet-stream",
            )
        )
    print("imported", log)
    key = {"key": log["key"]}

    print("Alpha Miner")
    run(
        sid,
        variant(catalog, "Alpha Miner", ["XLog", "XEventClassifier"]),
        [key, {"value": "EVENT_NAME"}],
    )

    print("Inductive Miner (adapter)")
    im = run(
        sid,
        variant(catalog, "Inductive Miner", ["XLog", "Adapters$InductiveMinerSettings"]),
        [key, {"value": {"variant": "IMf", "noiseThreshold": 0.2}}],
    )
    net = im["outputs"][0]

    print("Alignments (adapter)")
    run(
        sid,
        variant(
            catalog,
            "Conformance checking with alignments",
            ["XLog", "AcceptingPetriNet", "Adapters$AlignmentSettings"],
        ),
        [key, {"key": net["key"]}, {"value": {}}],
    )

    print("Social network (handover of work)")
    run(sid, variant(catalog, "Social Network (HoW) miner", ["XLog"]), [key])

    print("Heuristics Miner -> Petri net (chained)")
    hm = run(
        sid,
        variant(
            catalog,
            "Mine for a Heuristics Net using Heuristics Miner",
            ["XLog", "HeuristicsMinerSettings"],
        ),
        [key, {"value": {}}],
    )
    run(
        sid,
        variant(catalog, "Convert Heuristics net into Petri net", ["HeuristicsNet"]),
        [{"key": hm["outputs"][0]["key"]}],
    )

    pnml = call("GET", f"/sessions/{sid}/objects/{net['key']}/export")
    assert pnml.lstrip().startswith(b"<?xml") and b"<pnml" in pnml[:500], pnml[:200]
    print("PNML export", len(pnml), "bytes")
    sid2 = uuid.uuid4().hex
    back = json.loads(
        call(
            "POST",
            f"/sessions/{sid2}/objects?kind=accepting_petrinet&name=net.pnml",
            pnml,
            "application/octet-stream",
        )
    )
    print("PNML re-import", back)
    call("DELETE", f"/sessions/{sid2}")
    call("DELETE", f"/sessions/{sid}")
    print("OK")


if __name__ == "__main__":
    main()
