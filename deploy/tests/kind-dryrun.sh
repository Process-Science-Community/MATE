#!/usr/bin/env bash
# Server-side dry-run of both overlays against a local kind cluster (local only; CI runs the
# offline `make deploy-validate`). Installs the pinned upstream CRDs from
# deploy/schemas/sources.yaml (CRDs only, no controllers, sha256-verified) and the namespaces,
# then `kubectl apply --server-side --dry-run=server` each overlay: the API server's own
# validation, defaulting and admission, as ArgoCD (ServerSideApply=true) would submit it.
#
#   kind create cluster --name mate-k1 --image kindest/node:v1.35.8@sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0
#   make deploy-dryrun                       # KIND_CLUSTER=mate-k1 by default
#
# Never point this at a real cluster: it creates CRDs and namespaces.
set -euo pipefail

CLUSTER="${1:-mate-k1}"
CTX="kind-$CLUSTER"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-uv run python}"

case "$(kubectl config view -o jsonpath="{.contexts[?(@.name==\"$CTX\")].context.cluster}")" in
  "$CTX") ;;
  *) echo "no kubectl context $CTX (kind create cluster --name $CLUSTER)" >&2; exit 2 ;;
esac
K=(kubectl --context "$CTX")

if command -v kustomize >/dev/null; then RENDER=(kustomize build); else RENDER=(kubectl kustomize); fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "== CRDs (pinned, sha256-verified)"
$PY - "$HERE/schemas/sources.yaml" "$work" <<'EOF'
import hashlib, sys, urllib.request, yaml
sources, work = sys.argv[1], sys.argv[2]
for src in yaml.safe_load(open(sources))["crds"]:
    data = urllib.request.urlopen(src["url"], timeout=60).read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != src["sha256"]:
        sys.exit(f"{src['name']}: sha256 {digest} != pinned {src['sha256']}")
    open(f"{work}/{src['name']}.crds.yaml", "wb").write(data)
    print(f"  {src['name']}: ok")
EOF
for f in "$work"/*.crds.yaml; do
  "${K[@]}" apply --server-side --force-conflicts -f "$f" >/dev/null
done
"${K[@]}" wait --for=condition=Established crd --all --timeout=120s >/dev/null

rc=0
for overlay in staging prod; do
  ns="$(sed -n 's/^NS=//p' "$HERE/overlays/$overlay/params.env")"
  "${K[@]}" create namespace "$ns" --dry-run=client -o yaml | "${K[@]}" apply -f - >/dev/null
  echo "== $overlay (namespace $ns)"
  "${RENDER[@]}" "$HERE/overlays/$overlay" > "$work/$overlay.yaml"
  n="$(grep -c '^kind:' "$work/$overlay.yaml" || true)"
  if [ "$n" = 0 ]; then
    echo "  $overlay: renders no objects"
  elif "${K[@]}" apply --server-side --dry-run=server --field-manager=argocd-controller \
      -f "$work/$overlay.yaml"; then
    echo "  $overlay: server dry-run ok ($n objects)"
  else
    rc=1
  fi
  # The fixtures cover the CRD kinds the overlays do not render yet (K2/K7/K8/K12).
  if ! "${K[@]}" apply --server-side --dry-run=server -n "$ns" \
      -f "$HERE/tests/fixtures/crs.yaml" >/dev/null; then
    rc=1
  fi

  # A Deployment's dry-run never reaches pod admission (the cluster rejects bad pods only on
  # the ReplicaSet). Submit every pod template as a Pod into a namespace that enforces Pod
  # Security "restricted", the closest built-in to Gatekeeper's hardened_default. The policy
  # tests' good workload (fixtures/workload.yaml) goes along, so the mirror and PSA agree on it.
  psa="$ns-psa"
  "${K[@]}" create namespace "$psa" --dry-run=client -o yaml \
    | "${K[@]}" label --local -f - pod-security.kubernetes.io/enforce=restricted -o yaml \
    | "${K[@]}" apply -f - >/dev/null
  $PY - "$work/$overlay.yaml" "$psa" "$HERE/tests/fixtures/workload.yaml" > "$work/$overlay.pods.yaml" <<'EOF'
import sys, yaml
src, ns, fixture = sys.argv[1], sys.argv[2], sys.argv[3]
pods = []
docs = [*yaml.safe_load_all(open(src)), *yaml.safe_load_all(open(fixture))]
for d in docs:
    if not d:
        continue
    if d["kind"] in ("Deployment", "StatefulSet", "Job"):
        t = d["spec"]["template"]
    elif d["kind"] == "CronJob":
        t = d["spec"]["jobTemplate"]["spec"]["template"]
    else:
        continue
    meta = {"name": f"{d['kind'].lower()}-{d['metadata']['name']}", "namespace": ns,
            "labels": t.get("metadata", {}).get("labels", {})}
    spec = dict(t["spec"])
    # A StatefulSet's pods get one PVC per volumeClaimTemplate; a bare Pod needs a volume of
    # that name to mount, so stand in a sized emptyDir (admission checks the pod, not storage).
    have = {v["name"] for v in spec.get("volumes") or []}
    claims = [c["metadata"]["name"] for c in d["spec"].get("volumeClaimTemplates") or []
              if d["kind"] == "StatefulSet" and c["metadata"]["name"] not in have]
    if claims:
        spec["volumes"] = [*(spec.get("volumes") or []),
                           *({"name": n, "emptyDir": {"sizeLimit": "1Gi"}} for n in claims)]
    pods.append({"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": spec})
# The ServiceAccounts arrive with K2; stand-ins in this throwaway namespace let admission run.
sas = sorted({p["spec"]["serviceAccountName"] for p in pods if p["spec"].get("serviceAccountName")})
yaml.safe_dump_all(
    [{"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": n, "namespace": ns}}
     for n in sas] or [{"apiVersion": "v1", "kind": "ServiceAccount",
                        "metadata": {"name": "default", "namespace": ns}}],
    open(src + ".sas.yaml", "w"))
yaml.safe_dump_all(pods, sys.stdout)
EOF
  "${K[@]}" apply -f "$work/$overlay.yaml.sas.yaml" >/dev/null
  if out="$("${K[@]}" apply --dry-run=server -f "$work/$overlay.pods.yaml" 2>&1)"; then
    echo "  $overlay: $(grep -c 'created (server dry run)' <<<"$out") pod templates admitted under PSA restricted"
    if grep -qi warning <<<"$out"; then echo "$out" | grep -i warning; rc=1; fi
  else
    echo "$out"; rc=1
  fi
done
exit "$rc"
