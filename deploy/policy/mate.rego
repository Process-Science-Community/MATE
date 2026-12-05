# Our own per-object invariants (07-k8s.md §3.3, §3.4.1, §2.3). Cross-object checks (quota,
# PDB vs replicas, placeholders, env vs volume sizes) live in deploy/tests/test_manifests.py.
package main

import rego.v1

# Patroni manages its own leader Endpoints/ConfigMaps and staging-refresh scales Deployments;
# nothing else talks to the API server (§3.4.1).
needs_api_token if pod_template.metadata.labels["app.kubernetes.io/name"] == "patroni"

needs_api_token if pod_template.metadata.labels["app.kubernetes.io/component"] == "staging-refresh"

deny contains msg if {
	pod_spec
	not needs_api_token
	object.get(pod_spec, "automountServiceAccountToken", null) != false
	msg := sprintf("%s/%s: automountServiceAccountToken must be false", [input.kind, input.metadata.name])
}

deny contains msg if {
	pod_spec
	object.get(pod_spec, "enableServiceLinks", null) != false
	msg := sprintf("%s/%s: enableServiceLinks must be false", [input.kind, input.metadata.name])
}

deny contains msg if {
	pod_spec
	object.get(pod_sc, "fsGroup", null) == null
	msg := sprintf("%s/%s: pod securityContext.fsGroup must be set (image gid)", [input.kind, input.metadata.name])
}

deny contains msg if {
	pod_spec
	object.get(pod_sc, "fsGroupChangePolicy", null) != "OnRootMismatch"
	msg := sprintf("%s/%s: fsGroupChangePolicy must be OnRootMismatch", [input.kind, input.metadata.name])
}

deny contains msg if {
	some v in arr(pod_spec, "volumes")
	"emptyDir" in object.keys(v)
	object.get(obj(v, "emptyDir"), "sizeLimit", null) == null
	msg := sprintf("%s/%s volume %s: emptyDir needs a sizeLimit", [input.kind, input.metadata.name, v.name])
}

# Images: registry/name@sha256:<64 hex>, never a tag (also not tag+digest).
digest_ref := `^[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9._-]+)+@sha256:[0-9a-f]{64}$`

deny contains msg if {
	some c in containers
	not regex.match(digest_ref, c.image)
	msg := sprintf("%s: image %q must be pinned by digest (registry/name@sha256:..., no tag)", [subject(c), c.image])
}

# Every rendered object belongs to mate; network policies select on these labels (§3.3).
deny contains msg if {
	object.get(obj(input.metadata, "labels"), "app.kubernetes.io/part-of", null) != "mate"
	msg := sprintf("%s/%s: label app.kubernetes.io/part-of=mate is missing", [input.kind, input.metadata.name])
}

pod_template := input.spec.template if input.kind in {"Deployment", "StatefulSet", "Job", "DaemonSet", "ReplicaSet"}

pod_template := input.spec.jobTemplate.spec.template if input.kind == "CronJob"

deny contains msg if {
	part_of := object.get(obj(obj(pod_template, "metadata"), "labels"), "app.kubernetes.io/part-of", null)
	part_of != "mate"
	msg := sprintf("%s/%s: pod template lacks app.kubernetes.io/part-of=mate", [input.kind, input.metadata.name])
}

# Never select on `app:` (§3.3); network policies select on app.kubernetes.io/* labels. Every
# label selector counts: workload/PDB selectors, Service selectors, topology spread and pod
# (anti-)affinity terms (incl. matchLabelKeys/mismatchLabelKeys), NetworkPolicy and
# CiliumNetworkPolicy endpoint selectors (`spec` and the `specs` list), in both matchLabels and
# matchExpressions. Cilium keys may carry a source prefix (`k8s:app`).
spec := obj(input, "spec")

label_selectors contains s if {
	input.kind == "Service"
	s := {"matchLabels": obj(spec, "selector")}
}

label_selectors contains s if {
	input.kind != "Service"
	s := obj(spec, "selector")
}

# Scheduling terms: topology spread and pod (anti-)affinity, required and preferred.
pod_terms contains t if some t in arr(pod_spec, "topologySpreadConstraints")

pod_terms contains t if {
	some kind in {"podAffinity", "podAntiAffinity"}
	some t in arr(obj(obj(pod_spec, "affinity"), kind), "requiredDuringSchedulingIgnoredDuringExecution")
}

pod_terms contains t if {
	some kind in {"podAffinity", "podAntiAffinity"}
	some p in arr(obj(obj(pod_spec, "affinity"), kind), "preferredDuringSchedulingIgnoredDuringExecution")
	t := obj(p, "podAffinityTerm")
}

label_selectors contains s if {
	some t in pod_terms
	s := obj(t, "labelSelector")
}

# matchLabelKeys/mismatchLabelKeys copy the pod's value of each key into the selector.
label_selectors contains s if {
	some t in pod_terms
	keys := array.concat(arr(t, "matchLabelKeys"), arr(t, "mismatchLabelKeys"))
	s := {"matchExpressions": [{"key": k} | some k in keys; is_string(k)]}
}

label_selectors contains s if {
	input.kind == "NetworkPolicy"
	s := obj(spec, "podSelector")
}

label_selectors contains s if {
	input.kind == "NetworkPolicy"
	some dir, peers in {"ingress": "from", "egress": "to"}
	some rule in arr(spec, dir)
	some peer in arr(rule, peers)
	s := obj(peer, "podSelector")
}

cilium_rules contains r if {
	input.kind in {"CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"}
	r := spec
}

cilium_rules contains r if {
	input.kind in {"CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"}
	some r in arr(input, "specs")
}

label_selectors contains s if {
	some r in cilium_rules
	s := obj(r, "endpointSelector")
}

label_selectors contains s if {
	some r in cilium_rules
	some dir, peers in {
		"ingress": "fromEndpoints", "ingressDeny": "fromEndpoints",
		"egress": "toEndpoints", "egressDeny": "toEndpoints",
	}
	some rule in arr(r, dir)
	some s in arr(rule, peers)
}

label_key(k) := parts[count(parts) - 1] if parts := split(k, ":")

selector_keys(s) := {label_key(k) | some k, _ in obj(s, "matchLabels")} | {label_key(e.key) |
	some e in arr(s, "matchExpressions")
	is_string(e.key)
}

deny contains msg if {
	some s in label_selectors
	"app" in selector_keys(s)
	msg := sprintf("%s/%s: selects on `app:`; use app.kubernetes.io/name or /component", [input.kind, input.metadata.name])
}

# Istio picks the protocol from the port name or appProtocol (§2.3).
protocol_prefixes := {"http", "http2", "https", "grpc", "tcp", "tls", "mongo", "redis", "mysql"}

has_app_protocol(p) if {
	ap := object.get(p, "appProtocol", null)
	is_string(ap)
	ap != ""
}

str(x) := x if is_string(x)

str(x) := "" if not is_string(x)

deny contains msg if {
	input.kind == "Service"
	some p in arr(spec, "ports")
	not has_app_protocol(p)
	prefix := split(str(object.get(p, "name", "")), "-")[0]
	not prefix in protocol_prefixes
	msg := sprintf("Service/%s port %v: name needs a protocol prefix or appProtocol", [input.metadata.name, p.port])
}

# The API server rejects a container whose request exceeds its limit (§3.5 overlays and the fit32
# component patch limits only, so a shrink can cross a base request).
deny contains msg if {
	some c in containers
	some r, req in obj(obj(c, "resources"), "requests")
	lim := obj(obj(c, "resources"), "limits")[r]
	units.parse(sprintf("%v", [req])) > units.parse(sprintf("%v", [lim]))
	msg := sprintf("%s: resources.requests.%s %v exceeds its limit %v", [subject(c), r, req, lim])
}
