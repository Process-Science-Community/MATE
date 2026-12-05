"""Render-time checks for deploy/ (07-k8s.md §5 K1, K10). Run by `make deploy-validate`.

Pipeline per overlay: kustomize build -> kubeconform -strict against the vendored schemas
(deploy/schemas) -> conftest against deploy/policy -> the cross-object checks below.

Per-object rules (Gatekeeper mirror, digests, labels, emptyDir sizes) live in deploy/policy;
the tests here prove each rule fires on a believable bad manifest, so a broken policy cannot
pass by matching nothing. Needs kustomize (or kubectl >= 1.31), kubeconform and conftest on
PATH: a missing tool fails, it never skips.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[1]
REPO = DEPLOY.parent
OVERLAYS = ("prod", "staging")
# prod with components/fit32 switched on (the 16 CPU / 32 GiB fallback, 07 §3.5).
FIT32 = "tests/fixtures/prod-fit32"
SCHEMA_LOCATIONS = (
    f"{DEPLOY}/schemas/core/{{{{.ResourceKind}}}}{{{{.KindSuffix}}}}.json",
    f"{DEPLOY}/schemas/crd/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json",
)
K8S_VERSION = "1.35.8"

Obj = dict[str, Any]


# --------------------------------------------------------------------------- tools


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.fail(f"{name} not on PATH: run `make deploy-tools` (pinned, into .venv/bin)")
    return path


def _kustomize_cmd() -> list[str]:
    if env := os.environ.get("KUSTOMIZE"):
        return env.split()
    if shutil.which("kustomize"):
        return ["kustomize", "build"]
    if shutil.which("kubectl"):
        return ["kubectl", "kustomize"]
    pytest.fail("neither kustomize nor kubectl on PATH: run `make deploy-tools`")


@cache
def render_text(overlay: str) -> str:
    """Render deploy/overlays/<overlay>, or a test overlay given as a path under deploy/."""
    path = DEPLOY / overlay if "/" in overlay else DEPLOY / "overlays" / overlay
    out = subprocess.run(
        [*_kustomize_cmd(), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def render(overlay: str) -> list[Obj]:
    return [d for d in yaml.safe_load_all(render_text(overlay)) if d]


def kubeconform(path: Path) -> subprocess.CompletedProcess[str]:
    locations = [arg for loc in SCHEMA_LOCATIONS for arg in ("-schema-location", loc)]
    return subprocess.run(
        [
            _tool("kubeconform"),
            "-strict",
            "-summary",
            "-kubernetes-version",
            K8S_VERSION,
            *locations,
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def conftest(paths: list[Path]) -> dict[str, list[str]]:
    """Failure messages per file (conftest's json output)."""
    out = subprocess.run(
        [
            _tool("conftest"),
            "test",
            "--no-color",
            "--output",
            "json",
            "--policy",
            str(DEPLOY / "policy"),
            *map(str, paths),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode in (0, 1), out.stderr or out.stdout
    results: dict[str, list[str]] = {}
    for r in json.loads(out.stdout):
        msgs = [f["msg"] for f in r.get("failures") or []]
        results.setdefault(r["filename"], []).extend(msgs)
    return results


# --------------------------------------------------------------------------- helpers

_BIN = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}
_DEC = {"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}


def quantity(v: str | int | float) -> float:
    """Kubernetes quantity -> number (cores for cpu, bytes for memory/storage)."""
    s = str(v)
    if s.endswith("m"):
        return float(s[:-1]) / 1000
    for suffix, mult in (*_BIN.items(), *_DEC.items()):
        if s.endswith(suffix):
            return float(s[: -len(suffix)]) * mult
    return float(s)


def duckdb_bytes(v: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(KB|MB|GB|TB|KiB|MiB|GiB|TiB)", v)
    assert m, f"unparsed DuckDB size {v!r}"
    mult = {
        "KB": 1e3,
        "MB": 1e6,
        "GB": 1e9,
        "TB": 1e12,
        "KiB": 2**10,
        "MiB": 2**20,
        "GiB": 2**30,
        "TiB": 2**40,
    }[m[2]]
    return float(m[1]) * mult


def pod_template(o: Obj) -> Obj | None:
    if o["kind"] in ("Deployment", "StatefulSet", "Job", "DaemonSet"):
        return o["spec"]["template"]
    if o["kind"] == "CronJob":
        return o["spec"]["jobTemplate"]["spec"]["template"]
    return None


def workloads(objs: list[Obj]) -> Iterator[tuple[Obj, Obj]]:
    for o in objs:
        t = pod_template(o)
        if t is not None:
            yield o, t


def one(objs: list[Obj], kind: str, name: str) -> Obj:
    hits = [o for o in objs if o["kind"] == kind and o["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)} rendered"
    return hits[0]


def by_prefix(objs: list[Obj], kind: str, prefix: str) -> Obj:
    """Generated ConfigMaps carry a hash suffix."""
    hits = [o for o in objs if o["kind"] == kind and o["metadata"]["name"].startswith(prefix + "-")]
    assert len(hits) == 1, f"{kind}/{prefix}-*: {len(hits)} rendered"
    return hits[0]


def effective_env(objs: list[Obj], container: Obj) -> dict[str, str]:
    """envFrom ConfigMaps first, then env (which wins, as in the kubelet)."""
    env: dict[str, str] = {}
    for src in container.get("envFrom", []):
        if ref := src.get("configMapRef"):
            env.update(one(objs, "ConfigMap", ref["name"]).get("data", {}))
    for e in container.get("env", []):
        if "value" in e:
            env[e["name"]] = e["value"]
    return env


def selects(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


def surge(d: Obj) -> int:
    strategy = d["spec"].get("strategy", {})
    if strategy.get("type", "RollingUpdate") != "RollingUpdate":
        return 0
    s = strategy.get("rollingUpdate", {}).get("maxSurge", "25%")
    if isinstance(s, str) and s.endswith("%"):
        return math.ceil(d["spec"].get("replicas", 1) * int(s[:-1]) / 100)
    return int(s)


def pod_limits(pod: Obj) -> dict[str, float]:
    """A pod's effective limits: max(sum of containers, largest init container)."""
    keys = ("cpu", "memory", "ephemeral-storage")

    def lim(c: Obj) -> dict[str, float]:
        limits = c.get("resources", {}).get("limits", {})
        return {k: quantity(limits[k]) if k in limits else 0.0 for k in keys}

    apps = [lim(c) for c in pod["containers"]]
    inits = [lim(c) for c in pod.get("initContainers", [])]
    return {k: max(sum(a[k] for a in apps), max((i[k] for i in inits), default=0.0)) for k in keys}


def quota_usage(objs: list[Obj]) -> dict[str, float]:
    """Peak Σ limits during a rollout: every Deployment/StatefulSet at replicas + maxSurge, plus
    the largest set of Jobs that run at once (hooks of one sync wave run together)."""
    total = {"cpu": 0.0, "memory": 0.0, "ephemeral-storage": 0.0}
    waves: dict[str, dict[str, float]] = {}
    for o, t in workloads(objs):
        per_pod = pod_limits(t["spec"])
        if o["kind"] in ("Deployment", "StatefulSet"):
            n = o["spec"].get("replicas", 1) + (surge(o) if o["kind"] == "Deployment" else 0)
            for k in total:
                total[k] += n * per_pod[k]
        elif o["kind"] == "Job":
            wave = o["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave", "0")
            acc = waves.setdefault(wave, dict.fromkeys(total, 0.0))
            for k in total:
                acc[k] += o["spec"].get("parallelism", 1) * per_pod[k]
    for k in total:
        total[k] += max((w[k] for w in waves.values()), default=0.0)
    return total


def pdb_problems(objs: list[Obj]) -> list[str]:
    problems: list[str] = []
    pods = [(o, t) for o, t in workloads(objs) if o["kind"] in ("Deployment", "StatefulSet")]
    for pdb in (o for o in objs if o["kind"] == "PodDisruptionBudget"):
        name = pdb["metadata"]["name"]
        sel = pdb["spec"]["selector"]["matchLabels"]
        matched = [o for o, t in pods if selects(sel, t["metadata"].get("labels", {}))]
        if len(matched) != 1:
            problems.append(f"{name}: selects {len(matched)} workloads, want exactly 1")
            continue
        replicas = matched[0]["spec"].get("replicas", 1)
        spec = pdb["spec"]
        if "maxUnavailable" in spec:
            if int(spec["maxUnavailable"]) < 1:
                problems.append(f"{name}: maxUnavailable {spec['maxUnavailable']} blocks drains")
        elif int(spec.get("minAvailable", 0)) >= replicas:
            problems.append(f"{name}: minAvailable {spec['minAvailable']} >= replicas {replicas}")
    return problems


def params(overlay: str | None) -> dict[str, str]:
    path = DEPLOY / ("base" if overlay is None else f"overlays/{overlay}") / "params.env"
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


# --------------------------------------------------------------------------- render + schemas


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_overlay_renders_every_app_workload(overlay: str) -> None:
    objs = render(overlay)
    kinds = {(o["kind"], o["metadata"]["name"]) for o in objs}
    for name in ("api", "worker", "web", "landing"):
        assert ("Deployment", name) in kinds
        assert ("PodDisruptionBudget", name) in kinds
    for name in ("api", "web", "landing"):
        assert ("Service", name) in kinds
    assert {("Job", "migrate"), ("Job", "shared-pvc-init")} <= kinds
    assert ("PersistentVolumeClaim", "mate-shared") in kinds
    ns = {o["metadata"].get("namespace") for o in objs}
    assert ns == {params(overlay)["NS"]}
    # env-params is local-config: read by replacements, never applied.
    assert not [o for o in objs if o["metadata"]["name"] == "env-params"]


@pytest.mark.parametrize("overlay", (*OVERLAYS, FIT32))
def test_overlay_passes_kubeconform_and_policy(overlay: str, tmp_path: Path) -> None:
    f = tmp_path / f"{overlay.replace('/', '_')}.yaml"
    f.write_text(render_text(overlay))
    kc = kubeconform(f)
    assert kc.returncode == 0, kc.stdout + kc.stderr
    assert f"Valid: {len(render(overlay))}," in kc.stdout, kc.stdout
    assert conftest([f]) == {str(f): []}


CR_FIXTURES = DEPLOY / "tests" / "fixtures" / "crs.yaml"


def test_vendored_schemas_cover_the_crds_and_reject_unknown_fields(tmp_path: Path) -> None:
    docs = [d for d in yaml.safe_load_all(CR_FIXTURES.read_text()) if d]
    kc = kubeconform(CR_FIXTURES)
    assert kc.returncode == 0, kc.stdout + kc.stderr
    assert f"Valid: {len(docs)}," in kc.stdout, kc.stdout
    # -strict: an unknown field (a typo) is an error, for CRDs as for core kinds.
    for i, doc in enumerate(docs):
        bad = copy.deepcopy(doc)
        bad["spec"]["notAField"] = True
        f = tmp_path / f"bad{i}.yaml"
        f.write_text(yaml.safe_dump(bad))
        assert kubeconform(f).returncode == 1, f"{doc['kind']}: unknown field accepted"
    # The policy tests' good workload is itself schema-valid (a typo there would test nothing).
    kc = kubeconform(DEPLOY / "tests" / "fixtures" / "workload.yaml")
    assert kc.returncode == 0 and "Valid: 3," in kc.stdout, kc.stdout + kc.stderr
    # A kind without a vendored schema fails instead of being skipped.
    f = tmp_path / "unknown-kind.yaml"
    f.write_text(
        yaml.safe_dump(
            {"apiVersion": "apps/v1", "kind": "DaemonSet", "metadata": {"name": "x"}, "spec": {}}
        )
    )
    kc = kubeconform(f)
    assert kc.returncode == 1 and "could not find schema" in kc.stdout + kc.stderr, kc.stdout


# --------------------------------------------------------------------------- policy rules fire

Mutation = Callable[[Obj], None]


def _pod(o: Obj) -> Obj:
    return o["spec"]["template"]["spec"]


def _c(o: Obj) -> Obj:
    return _pod(o)["containers"][0]


def _set(path: str, value: Any) -> Mutation:
    def m(o: Obj) -> None:
        node: Any = o
        *head, last = path.split(".")
        for k in head:
            node = node[int(k)] if isinstance(node, list) else node.setdefault(k, {})
        node[last] = value

    return m


def _as_cronjob(o: Obj) -> None:
    tmpl = o["spec"]["template"]
    tmpl["spec"]["containers"][0]["securityContext"]["privileged"] = True
    o.clear()
    o.update(
        {
            "apiVersion": "batch/v1",
            "kind": "CronJob",
            "metadata": {"name": "as-cronjob", "labels": {"app.kubernetes.io/part-of": "mate"}},
            "spec": {"schedule": "0 0 * * *", "jobTemplate": {"spec": {"template": tmpl}}},
        }
    )


def _bad_init(o: Obj) -> None:
    _pod(o)["initContainers"] = [
        {"name": "init-bad", "image": _c(o)["image"], "resources": _c(o)["resources"]}
    ]


C = "spec.template.spec.containers.0"
POD = "spec.template.spec"
HARDENED_CASES: dict[str, tuple[Mutation, str]] = {
    "no-ephemeral-limit": (
        lambda o: _c(o)["resources"]["limits"].pop("ephemeral-storage"),
        "resources.limits.ephemeral-storage is required",
    ),
    "no-memory-request": (
        lambda o: _c(o)["resources"]["requests"].pop("memory"),
        "resources.requests.memory is required",
    ),
    "cpu-over-cap": (_set(f"{C}.resources.limits.cpu", "9"), "limits.cpu 9 exceeds"),
    "memory-over-cap": (_set(f"{C}.resources.limits.memory", "33Gi"), "limits.memory 33Gi exceeds"),
    "ephemeral-over-cap": (
        _set(f"{C}.resources.limits.ephemeral-storage", "33Gi"),
        "limits.ephemeral-storage 33Gi exceeds",
    ),
    "pod-runs-as-root": (
        _set(f"{POD}.securityContext.runAsNonRoot", False),
        "runAsNonRoot must be true",
    ),
    "container-overrides-nonroot": (
        _set(f"{C}.securityContext.runAsNonRoot", False),
        "runAsNonRoot must be true",
    ),
    "privilege-escalation": (
        _set(f"{C}.securityContext.allowPrivilegeEscalation", True),
        "allowPrivilegeEscalation must be false",
    ),
    "writable-rootfs": (
        _set(f"{C}.securityContext.readOnlyRootFilesystem", False),
        "readOnlyRootFilesystem must be true",
    ),
    "capabilities-kept": (
        _set(f"{C}.securityContext.capabilities.drop", []),
        "capabilities.drop must contain ALL",
    ),
    "capability-added": (
        _set(f"{C}.securityContext.capabilities.add", ["NET_ADMIN"]),
        "capabilities.add is not allowed",
    ),
    "seccomp-unconfined": (
        _set(f"{C}.securityContext.seccompProfile", {"type": "Unconfined"}),
        "seccompProfile.type must be RuntimeDefault",
    ),
    "init-container-unhardened": (_bad_init, "container init-bad: allowPrivilegeEscalation"),
    "cronjob-privileged": (_as_cronjob, "privileged is not allowed"),
    "hostpath-volume": (
        lambda o: _pod(o)["volumes"].append({"name": "host", "hostPath": {"path": "/"}}),
        "type hostPath is not allowed",
    ),
    "host-network": (_set(f"{POD}.hostNetwork", True), "hostNetwork is not allowed"),
}
DIGEST_CASES: dict[str, tuple[Mutation, str]] = {
    "tag-only": (
        _set(f"{C}.image", "registry.example.invalid/mate/api:1.0"),
        "must be pinned by digest",
    ),
    "tag-and-digest": (
        _set(f"{C}.image", "registry.example.invalid/mate/api:1.0@sha256:" + "a" * 64),
        "must be pinned by digest",
    ),
    "bare-name": (_set(f"{C}.image", "api"), "must be pinned by digest"),
}
MATE_CASES: dict[str, tuple[Mutation, str]] = {
    "token-automounted": (
        _set(f"{POD}.automountServiceAccountToken", True),
        "automountServiceAccountToken must be false",
    ),
    "service-links-on": (
        lambda o: _pod(o).pop("enableServiceLinks"),
        "enableServiceLinks must be false",
    ),
    "fsgroup-policy-missing": (
        lambda o: _pod(o)["securityContext"].pop("fsGroupChangePolicy"),
        "fsGroupChangePolicy must be OnRootMismatch",
    ),
    "emptydir-unbounded": (
        lambda o: _pod(o)["volumes"].append({"name": "scratch", "emptyDir": {}}),
        "emptyDir needs a sizeLimit",
    ),
    "selects-on-app": (_set("spec.selector.matchLabels", {"app": "api"}), "selects on `app:`"),
    "not-part-of-mate": (
        lambda o: o["metadata"]["labels"].pop("app.kubernetes.io/part-of"),
        "app.kubernetes.io/part-of=mate is missing",
    ),
    "template-not-part-of-mate": (
        lambda o: o["spec"]["template"]["metadata"]["labels"].pop("app.kubernetes.io/part-of"),
        "pod template lacks app.kubernetes.io/part-of=mate",
    ),
    "fsgroup-missing": (
        lambda o: _pod(o)["securityContext"].pop("fsGroup"),
        "securityContext.fsGroup must be set",
    ),
    "spread-selects-on-app": (
        lambda o: _pod(o)["topologySpreadConstraints"][0].update(
            labelSelector={"matchLabels": {"app": "api"}}
        ),
        "selects on `app:`",
    ),
    "anti-affinity-expression-on-app": (
        _set(
            f"{POD}.affinity.podAntiAffinity.preferredDuringSchedulingIgnoredDuringExecution",
            [
                {
                    "weight": 1,
                    "podAffinityTerm": {
                        "topologyKey": "kubernetes.io/hostname",
                        "labelSelector": {
                            "matchExpressions": [
                                {"key": "app", "operator": "In", "values": ["api"]}
                            ]
                        },
                    },
                }
            ],
        ),
        "selects on `app:`",
    ),
    "required-affinity-on-app": (
        _set(
            f"{POD}.affinity.podAffinity.requiredDuringSchedulingIgnoredDuringExecution",
            [
                {
                    "topologyKey": "kubernetes.io/hostname",
                    "labelSelector": {"matchLabels": {"app": "api"}},
                }
            ],
        ),
        "selects on `app:`",
    ),
    "spread-match-label-keys-app": (
        lambda o: _pod(o)["topologySpreadConstraints"][0].update(matchLabelKeys=["app"]),
        "selects on `app:`",
    ),
    "request-over-limit": (
        _set(f"{C}.resources.requests.cpu", "2"),
        "resources.requests.cpu 2 exceeds its limit 1",
    ),
}
# `securityContext: ~` is valid YAML that kubeconform accepts; a policy that reads through it
# with object.get would match nothing and pass the pod.
NULL_CASES: dict[str, tuple[Mutation, str]] = {
    "pod-securitycontext-null": (
        _set(f"{POD}.securityContext", None),
        "securityContext.fsGroup must be set",
    ),
    "container-securitycontext-null": (
        _set(f"{C}.securityContext", None),
        "allowPrivilegeEscalation must be false",
    ),
    "limits-null": (_set(f"{C}.resources.limits", None), "resources.limits.cpu is required"),
    "host-port": (_set(f"{C}.ports.0.hostPort", 8000), "hostPort is not allowed"),
}
# Explicit values that mean the default must not be reported (a false positive blocks a sync).
CLEAN_CASES: dict[str, Mutation] = {
    "privileged-null": _set(f"{C}.securityContext.privileged", None),
    "privileged-false": _set(f"{C}.securityContext.privileged", False),
    "request-equals-limit": _set(f"{C}.resources.requests.cpu", "1"),
}
SERVICE_CASES: dict[str, tuple[Mutation, str]] = {
    "service-selects-on-app": (_set("spec.selector", {"app": "api"}), "selects on `app:`"),
    "service-port-without-protocol": (
        _set("spec.ports.0.name", "web"),
        "name needs a protocol prefix or appProtocol",
    ),
    "service-port-name-null": (
        _set("spec.ports.0.name", None),
        "name needs a protocol prefix or appProtocol",
    ),
    "service-app-protocol-null": (
        lambda o: o["spec"]["ports"][0].update(name="web", appProtocol=None),
        "name needs a protocol prefix or appProtocol",
    ),
}


def _cnp_as_specs_list(o: Obj) -> None:
    rule = o.pop("spec")
    rule["egress"][0]["toEndpoints"] = [{"matchLabels": {"k8s:app": "api"}}]
    o["specs"] = [rule]


NETPOL_CASES: dict[str, tuple[Mutation, str]] = {
    "cnp-peer-selects-on-app": (
        _set("spec.egress.0.toEndpoints", [{"matchLabels": {"k8s:app": "api"}}]),
        "selects on `app:`",
    ),
    "cnp-endpoint-selects-on-app": (
        _set("spec.endpointSelector", {"matchLabels": {"app": "web"}}),
        "selects on `app:`",
    ),
    "cnp-specs-list-on-app": (_cnp_as_specs_list, "selects on `app:`"),
}
K8S_NETPOL_CASES: dict[str, tuple[Mutation, str]] = {
    "netpol-pod-selector-on-app": (
        _set("spec.podSelector.matchLabels", {"app": "web"}),
        "selects on `app:`",
    ),
    "netpol-ingress-peer-on-app": (
        _set("spec.ingress.0.from.0.podSelector.matchLabels", {"app": "api"}),
        "selects on `app:`",
    ),
    "netpol-egress-peer-on-app": (
        _set("spec.egress.0.to.0.podSelector.matchLabels", {"app": "api"}),
        "selects on `app:`",
    ),
}
K8S_NETPOL_BASE: Obj = {
    "apiVersion": "networking.k8s.io/v1",
    "kind": "NetworkPolicy",
    "metadata": {"name": "web", "labels": {"app.kubernetes.io/part-of": "mate"}},
    "spec": {
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "web"}},
        "ingress": [{"from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "x"}}}]}],
        "egress": [{"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "api"}}}]}],
    },
}
NETWORK_CASES = {**SERVICE_CASES, **NETPOL_CASES, **K8S_NETPOL_CASES}
GOOD = ("good", "good-service", "good-netpol", "good-k8s-netpol")
ALL_CASES = {**HARDENED_CASES, **DIGEST_CASES, **MATE_CASES, **NULL_CASES}


def fixture_objs(name: str) -> list[Obj]:
    return [d for d in yaml.safe_load_all((DEPLOY / "tests" / "fixtures" / name).read_text()) if d]


def _netpol_base() -> Obj:
    cnp = one(fixture_objs("crs.yaml"), "CiliumNetworkPolicy", "web")
    cnp["metadata"]["labels"] = {"app.kubernetes.io/part-of": "mate"}
    return cnp


@pytest.fixture(scope="module")
def policy_results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[str]]:
    """Run conftest once over known-good objects (fixtures/workload.yaml's Deployment and
    Service, the CiliumNetworkPolicy fixture) and one mutated copy per case. The rendered
    overlays are checked as a whole in test_overlay_passes_kubeconform_and_policy."""
    workload = fixture_objs("workload.yaml")
    bases = {
        "good": (one(workload, "Deployment", "example"), ALL_CASES),
        "good-service": (one(workload, "Service", "example"), SERVICE_CASES),
        "good-netpol": (_netpol_base(), NETPOL_CASES),
        "good-k8s-netpol": (K8S_NETPOL_BASE, K8S_NETPOL_CASES),
    }
    d = tmp_path_factory.mktemp("policy")
    files: dict[str, Path] = {}
    for good_name, (good, cases) in bases.items():
        for case, mutate in {
            good_name: lambda o: None,
            **{k: m for k, (m, _) in cases.items()},
            **(CLEAN_CASES if good_name == "good" else {}),
        }.items():
            doc = copy.deepcopy(good)
            mutate(doc)
            files[case] = d / f"{case}.yaml"
            files[case].write_text(yaml.safe_dump(doc))
    results = conftest(list(files.values()))
    return {case: results.get(str(f), []) for case, f in files.items()}


def _fires(results: dict[str, list[str]], case: str, expected: str) -> None:
    for good in GOOD:
        assert results[good] == [], (good, results[good])
    hits = [m for m in results[case] if expected in m]
    assert hits, f"{case}: no failure containing {expected!r}; got {results[case]}"


@pytest.mark.parametrize("case", sorted(HARDENED_CASES))
def test_every_container_satisfies_hardened_default(
    case: str, policy_results: dict[str, list[str]]
) -> None:
    """Pods that pass `kubectl apply` but that Gatekeeper rejects on the ReplicaSet."""
    _fires(policy_results, case, HARDENED_CASES[case][1])


@pytest.mark.parametrize("case", sorted(DIGEST_CASES))
def test_no_image_tags_only_digests(case: str, policy_results: dict[str, list[str]]) -> None:
    _fires(policy_results, case, DIGEST_CASES[case][1])


@pytest.mark.parametrize("case", sorted(MATE_CASES))
def test_pod_template_invariants(case: str, policy_results: dict[str, list[str]]) -> None:
    _fires(policy_results, case, MATE_CASES[case][1])


@pytest.mark.parametrize("case", sorted(NULL_CASES))
def test_null_fields_do_not_bypass_policy(case: str, policy_results: dict[str, list[str]]) -> None:
    _fires(policy_results, case, NULL_CASES[case][1])


@pytest.mark.parametrize("case", sorted(NETWORK_CASES))
def test_services_and_network_policies(case: str, policy_results: dict[str, list[str]]) -> None:
    _fires(policy_results, case, NETWORK_CASES[case][1])


@pytest.mark.parametrize("case", sorted(CLEAN_CASES))
def test_default_values_are_not_reported(case: str, policy_results: dict[str, list[str]]) -> None:
    assert policy_results[case] == [], policy_results[case]


# --------------------------------------------------------------------------- cross-object


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_no_placeholder_survives_render(overlay: str) -> None:
    text = render_text(overlay)
    assert "_PLACEHOLDER" not in text, [ln for ln in text.splitlines() if "_PLACEHOLDER" in ln]
    p = params(overlay)
    assert p.keys() == params(None).keys(), "overlay params.env keys differ from base"
    assert not [v for v in p.values() if "PLACEHOLDER" in v]
    host = p["HOST"]
    api_env = by_prefix(render(overlay), "ConfigMap", "mate-api-env")["data"]
    assert json.loads(api_env["CORS_ORIGINS"]) == [f"https://{host}"]
    assert api_env["STORAGE_S3_BUCKET"] == p["S3_PAYLOAD_BUCKET"]


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_pdbs_never_block_drains(overlay: str) -> None:
    assert pdb_problems(render(overlay)) == []


def test_pdb_check_catches_blocking_budgets() -> None:
    good = fixture_objs("workload.yaml")
    assert pdb_problems(good) == []
    nothing = {"matchLabels": {"app.kubernetes.io/name": "nothing"}}
    for spec, expected in (
        ({"maxUnavailable": 0}, "maxUnavailable 0 blocks drains"),
        ({"minAvailable": 2}, "minAvailable 2 >= replicas 2"),
        ({"maxUnavailable": 1, "selector": nothing}, "selects 0 workloads"),
    ):
        objs = copy.deepcopy(good)
        pdb = one(objs, "PodDisruptionBudget", "example")
        pdb["spec"] = {"selector": pdb["spec"]["selector"], **spec}
        assert [p for p in pdb_problems(objs) if expected in p], (spec, pdb_problems(objs))


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_quota_fits(overlay: str) -> None:
    """A rollout (one surge pod per maxSurge) plus the largest concurrent Job set must fit the
    namespace quota, or the rollout's new pod is never scheduled."""
    p = params(overlay)
    quota = {
        "cpu": quantity(p["QUOTA_CPU"]),
        "memory": quantity(p["QUOTA_MEMORY"]),
        "ephemeral-storage": quantity(p["QUOTA_EPHEMERAL_STORAGE"]),
    }
    used = quota_usage(render(overlay))
    over = {k: (used[k], quota[k]) for k in quota if used[k] > quota[k]}
    assert not over, over


def test_fit32_fits_the_granted_quota() -> None:
    """The 16 CPU / 32 GiB fallback (07 §3.5) must actually shrink the workloads it names and
    keep a rollout inside that quota, with every size setting still inside its new limit."""
    objs = render(FIT32)
    worker = one(objs, "Deployment", "worker")["spec"]["template"]["spec"]["containers"][0]
    assert worker["resources"]["limits"]["memory"] == "6Gi"
    assert effective_env(objs, worker)["MODULE_PROCESS_POOL_SIZE"] == "1"
    used = quota_usage(objs)
    assert used["cpu"] <= 16 and used["memory"] <= 32 * 2**30, used
    assert size_problems(objs) == []


def test_quota_usage_counts_surge_and_concurrent_jobs() -> None:
    objs = render("staging")
    base = quota_usage(objs)
    api = one(objs, "Deployment", "api")
    per_api = pod_limits(api["spec"]["template"]["spec"])["memory"]
    api["spec"]["strategy"]["rollingUpdate"]["maxSurge"] = 2
    assert quota_usage(objs)["memory"] == pytest.approx(base["memory"] + per_api)
    # Two hooks in one wave run together; in different waves they do not.
    init = one(objs, "Job", "shared-pvc-init")
    migrate = one(objs, "Job", "migrate")
    init["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] = "0"
    job_mem = pod_limits(init["spec"]["template"]["spec"])["memory"]
    assert quota_usage(objs)["memory"] == pytest.approx(base["memory"] + per_api + job_mem)
    assert migrate["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "0"


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_worker_has_no_service_and_grace_exceeds_drain(overlay: str) -> None:
    objs = render(overlay)
    worker = one(objs, "Deployment", "worker")
    labels = worker["spec"]["template"]["metadata"]["labels"]
    services = [
        o["metadata"]["name"]
        for o in objs
        if o["kind"] == "Service" and selects(o["spec"].get("selector", {}), labels)
    ]
    assert services == [], "the worker serves no traffic; a Service would route users to it"
    pod = worker["spec"]["template"]["spec"]
    drain = int(effective_env(objs, pod["containers"][0])["JOB_DRAIN_SECONDS"])
    assert pod["terminationGracePeriodSeconds"] > drain


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_api_grace_covers_prestop_and_drain(overlay: str) -> None:
    """SIGTERM arrives after preStop; uvicorn then drains for API_GRACEFUL_SHUTDOWN_S."""
    objs = render(overlay)
    pod = one(objs, "Deployment", "api")["spec"]["template"]["spec"]
    c = pod["containers"][0]
    pre_stop = c["lifecycle"]["preStop"]["sleep"]["seconds"]
    drain = int(effective_env(objs, c)["API_GRACEFUL_SHUTDOWN_S"])
    assert pod["terminationGracePeriodSeconds"] > pre_stop + drain


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_startup_probe_outlasts_the_schema_wait(overlay: str) -> None:
    """uvicorn binds only after the lifespan's schema gate (SCHEMA_WAIT_S) and module load; a
    shorter startupProbe budget restarts a pod that is waiting for the migrate Job."""
    objs = render(overlay)
    for name in ("api", "worker"):
        c = one(objs, "Deployment", name)["spec"]["template"]["spec"]["containers"][0]
        probe = c["startupProbe"]
        budget = probe.get("periodSeconds", 10) * probe.get("failureThreshold", 3)
        assert budget >= float(effective_env(objs, c)["SCHEMA_WAIT_S"]), name


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_api_and_worker_share_image_digest(overlay: str) -> None:
    """Mixed api/worker versions are only supported during a rollout, never by config."""
    objs = render(overlay)
    images = {
        name: one(objs, kind, name)["spec"]["template"]["spec"]["containers"][0]["image"]
        for kind, name in (("Deployment", "api"), ("Deployment", "worker"), ("Job", "migrate"))
    }
    assert len(set(images.values())) == 1, images
    assert "@sha256:" in images["api"]


def size_problems(objs: list[Obj]) -> list[str]:
    problems: list[str] = []
    for o, t in workloads(objs):
        pod = t["spec"]
        volumes = {v["name"]: v for v in pod.get("volumes", [])}
        for c in pod["containers"]:
            where = f"{o['kind']}/{o['metadata']['name']}/{c['name']}"
            limits = c["resources"]["limits"]
            mem = quantity(limits["memory"])
            env = effective_env(objs, c)
            mounts = {m["mountPath"]: volumes[m["name"]] for m in c.get("volumeMounts", [])}
            empty = {
                p: quantity(v["emptyDir"]["sizeLimit"])
                for p, v in mounts.items()
                if "emptyDir" in v
            }
            if sum(empty.values()) > quantity(limits["ephemeral-storage"]):
                problems.append(f"{where}: emptyDirs exceed the ephemeral-storage limit")
            # The cache shares /app/data with the unbounded DuckDB spill and in-flight imports:
            # 0.6 x sizeLimit (04 §3.6), or kubelet evicts the pod at the volume's limit.
            data_dir = empty.get(env.get("DATA_DIR", "/app/data"), 0)
            cache_max = int(env.get("LOCAL_CACHE_MAX_BYTES", 0))
            if cache_max > 0.6 * data_dir:
                problems.append(f"{where}: LOCAL_CACHE_MAX_BYTES exceeds 0.6 x the data emptyDir")
            if "DUCKDB_MEMORY_LIMIT" in env and duckdb_bytes(env["DUCKDB_MEMORY_LIMIT"]) >= mem:
                problems.append(f"{where}: DUCKDB_MEMORY_LIMIT >= memory limit")
            heap = re.search(r"--max-old-space-size=(\d+)", env.get("NODE_OPTIONS", ""))
            if heap and int(heap[1]) * 2**20 >= mem:
                problems.append(f"{where}: Node heap >= memory limit")
    return problems


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_sizes_fit_their_limits_and_volumes(overlay: str) -> None:
    """Settings sized against memory or disk must fit the container's limit or volume, else the
    pod is OOM-killed or evicted under load rather than at deploy time."""
    assert size_problems(render(overlay)) == []


def test_size_check_catches_prod_settings_on_staging_sizes() -> None:
    # The believable bug: an overlay shrinks limits/volumes but keeps prod's env values.
    objs = render("staging")
    prod = render("prod")
    for name in ("api", "worker"):
        c = one(objs, "Deployment", name)["spec"]["template"]["spec"]["containers"][0]
        prod_env = {
            e["name"]: e
            for e in one(prod, "Deployment", name)["spec"]["template"]["spec"]["containers"][0][
                "env"
            ]
        }
        c["env"] = [prod_env[e["name"]] for e in c["env"]]
    web_env = by_prefix(objs, "ConfigMap", "mate-web-env")["data"]
    web_env["NODE_OPTIONS"] = by_prefix(prod, "ConfigMap", "mate-web-env")["data"]["NODE_OPTIONS"]
    worker = one(objs, "Deployment", "worker")["spec"]["template"]["spec"]
    worker["containers"][0]["resources"]["limits"]["ephemeral-storage"] = "8Gi"
    api = one(objs, "Deployment", "api")["spec"]["template"]["spec"]["containers"][0]
    for e in api["env"]:
        if e["name"] == "DUCKDB_MEMORY_LIMIT":
            e["value"] = "2GB"  # > the 1536Mi staging limit
    assert sorted(size_problems(objs)) == [
        "Deployment/api/api: DUCKDB_MEMORY_LIMIT >= memory limit",
        "Deployment/api/api: LOCAL_CACHE_MAX_BYTES exceeds 0.6 x the data emptyDir",
        "Deployment/web/web: Node heap >= memory limit",
        "Deployment/worker/worker: LOCAL_CACHE_MAX_BYTES exceeds 0.6 x the data emptyDir",
        "Deployment/worker/worker: emptyDirs exceed the ephemeral-storage limit",
    ]


def test_size_check_pins_the_cache_fraction() -> None:
    """The cache may use 0.6 of /app/data, not a byte more (04 §3.6): the rest is headroom for
    the DuckDB spill and in-flight imports on the same volume."""
    objs = render("staging")
    api = one(objs, "Deployment", "api")["spec"]["template"]["spec"]
    data = next(v for v in api["volumes"] if v["name"] == "data")
    size = quantity(data["emptyDir"]["sizeLimit"])
    cache_env = next(e for e in api["containers"][0]["env"] if e["name"] == "LOCAL_CACHE_MAX_BYTES")
    for value, reported in ((int(0.6 * size), False), (int(0.6 * size) + 1, True)):
        cache_env["value"] = str(value)
        hit = "Deployment/api/api: LOCAL_CACHE_MAX_BYTES exceeds 0.6 x the data emptyDir"
        assert (hit in size_problems(objs)) is reported, value


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_runtime_containers_keep_home_and_tmp_on_tmp(overlay: str) -> None:
    """Python/Node/JVM write to HOME and TMPDIR; on a read-only rootfs both must be /tmp."""
    objs = render(overlay)
    runtimes = {"api", "web", "keycloak", "kc-tools", "neo4j"}
    checked = 0
    for o, t in workloads(objs):
        for c in t["spec"]["containers"]:
            image = c["image"].split("@")[0].rsplit("/", 1)[-1]
            if image not in runtimes:
                continue
            env = effective_env(objs, c)
            where = f"{o['kind']}/{o['metadata']['name']}"
            assert (env.get("HOME"), env.get("TMPDIR")) == ("/tmp", "/tmp"), where
            assert any(m["mountPath"] == "/tmp" for m in c.get("volumeMounts", [])), where
            checked += 1
    assert checked >= 4
