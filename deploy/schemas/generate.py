"""Regenerate the vendored kubeconform schemas from the pinned inputs in sources.yaml.

    uv run python deploy/schemas/generate.py

Writes deploy/schemas/core/<file> (copied as published) and
deploy/schemas/crd/<group>/<kind>_<version>.json (converted from the CRD's openAPIV3Schema the
way kubeconform's openapi2jsonschema.py does in strict mode: every object that declares
`properties` rejects unknown keys unless it preserves unknown fields, and int-or-string becomes
a string|integer union). Every CRD download must match its pinned sha256.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:  # pinned https URLs only
        return resp.read()


COMBINATORS = ("anyOf", "oneOf", "allOf")
SCHEMA_MAPS = ("properties", "patternProperties", "definitions")


def strict(node: Any, branch: bool = False) -> Any:
    """kubectl-style strictness: unknown keys are errors where the schema lists properties.

    Recurses only through schema keywords (a `default`, `enum` or `example` value is data, and a
    field may itself be called "properties"). `branch` marks a schema directly under
    anyOf/oneOf/allOf/not: those only add constraints to the object their parent describes
    (e.g. Cilium's "one of ingress/egress"), so closing them would reject the parent's other
    properties.
    """
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = dict(node)
    for k in SCHEMA_MAPS:
        if isinstance(node.get(k), dict):
            out[k] = {name: strict(sub) for name, sub in node[k].items()}
    for k in COMBINATORS:
        if isinstance(node.get(k), list):
            out[k] = [strict(sub, branch=True) for sub in node[k]]
    if isinstance(node.get("not"), dict):
        out["not"] = strict(node["not"], branch=True)
    if isinstance(node.get("items"), dict):
        out["items"] = strict(node["items"])
    if isinstance(node.get("additionalProperties"), dict):
        out["additionalProperties"] = strict(node["additionalProperties"])
    if branch:
        return out
    int_or_string = out.get("format") == "int-or-string" or out.get("x-kubernetes-int-or-string")
    if int_or_string and "anyOf" not in out and "oneOf" not in out:
        out.pop("format", None)
        out.pop("type", None)
        out["oneOf"] = [{"type": "string"}, {"type": "integer"}]
    if (
        "properties" in out
        and "additionalProperties" not in out
        and not out.get("x-kubernetes-preserve-unknown-fields")
    ):
        out["additionalProperties"] = False
    return out


def crd_schema(crd: dict[str, Any], version: str) -> dict[str, Any]:
    for v in crd["spec"]["versions"]:
        if v["name"] == version:
            if not v.get("served", False):
                raise SystemExit(f"{crd['metadata']['name']} {version} is not served")
            schema = dict(v["schema"]["openAPIV3Schema"])
            # Some CRDs (Istio) describe only spec/status; the API server adds these.
            schema["properties"] = {
                "apiVersion": {"type": "string"},
                "kind": {"type": "string"},
                "metadata": {"type": "object"},
                **schema.get("properties", {}),
            }
            return strict(schema)
    raise SystemExit(f"{crd['metadata']['name']} has no version {version}")


def main() -> int:
    sources = yaml.safe_load((HERE / "sources.yaml").read_text())

    core_dir = HERE / "core"
    shutil.rmtree(core_dir, ignore_errors=True)
    core_dir.mkdir()
    for name in sources["core"]["files"]:
        data = fetch(f"{sources['core']['base']}/{name}")
        json.loads(data)  # must be JSON
        (core_dir / name).write_bytes(data)
        print(f"core  {name}")

    crd_dir = HERE / "crd"
    shutil.rmtree(crd_dir, ignore_errors=True)
    for src in sources["crds"]:
        data = fetch(src["url"])
        digest = hashlib.sha256(data).hexdigest()
        if digest != src["sha256"]:
            raise SystemExit(f"{src['name']}: sha256 {digest} != pinned {src['sha256']}")
        crds = {
            (d["spec"]["group"], d["spec"]["names"]["kind"]): d
            for d in yaml.safe_load_all(data)
            if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition"
        }
        for triple in src["kinds"]:
            group, kind, version = triple.split("/")
            crd = crds.get((group, kind))
            if crd is None:
                raise SystemExit(f"{src['name']}: no CRD for {group}/{kind}")
            out = crd_dir / group / f"{kind.lower()}_{version}.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(crd_schema(crd, version), indent=1, sort_keys=True) + "\n")
            print(f"crd   {group}/{out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
