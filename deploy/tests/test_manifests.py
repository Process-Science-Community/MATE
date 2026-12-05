"""Render-time checks for deploy/ (07-k8s.md §5 K1). Run by `make deploy-validate`.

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
import os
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


def selects(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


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
def test_overlay_passes_kubeconform_and_policy(overlay: str, tmp_path: Path) -> None:
    f = tmp_path / f"{overlay}.yaml"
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
SERVICE_CASES: dict[str, tuple[Mutation, str]] = {
    "service-selects-on-app": (_set("spec.selector", {"app": "api"}), "selects on `app:`"),
    "service-port-without-protocol": (
        _set("spec.ports.0.name", "web"),
        "name needs a protocol prefix or appProtocol",
    ),
}
NETPOL_CASES: dict[str, tuple[Mutation, str]] = {
    "cnp-peer-selects-on-app": (
        _set("spec.egress.0.toEndpoints", [{"matchLabels": {"k8s:app": "api"}}]),
        "selects on `app:`",
    ),
    "cnp-endpoint-selects-on-app": (
        _set("spec.endpointSelector", {"matchLabels": {"app": "web"}}),
        "selects on `app:`",
    ),
}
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
    }
    d = tmp_path_factory.mktemp("policy")
    files: dict[str, Path] = {}
    for good_name, (good, cases) in bases.items():
        for case, mutate in {
            good_name: lambda o: None,
            **{k: m for k, (m, _) in cases.items()},
        }.items():
            doc = copy.deepcopy(good)
            mutate(doc)
            files[case] = d / f"{case}.yaml"
            files[case].write_text(yaml.safe_dump(doc))
    results = conftest(list(files.values()))
    return {case: results.get(str(f), []) for case, f in files.items()}


def _fires(results: dict[str, list[str]], case: str, expected: str) -> None:
    for good in ("good", "good-service", "good-netpol"):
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


@pytest.mark.parametrize("case", sorted({**SERVICE_CASES, **NETPOL_CASES}))
def test_services_and_network_policies(case: str, policy_results: dict[str, list[str]]) -> None:
    _fires(policy_results, case, {**SERVICE_CASES, **NETPOL_CASES}[case][1])


# --------------------------------------------------------------------------- cross-object


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_no_placeholder_survives_render(overlay: str) -> None:
    text = render_text(overlay)
    assert "_PLACEHOLDER" not in text, [ln for ln in text.splitlines() if "_PLACEHOLDER" in ln]
    p = params(overlay)
    assert p.keys() == params(None).keys(), "overlay params.env keys differ from base"
    assert not [v for v in p.values() if "PLACEHOLDER" in v]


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
