# Mirror of the cluster's Gatekeeper `hardened_default` profile (07-k8s.md §2.3). Gatekeeper
# checks Pods, so a Deployment that violates it applies cleanly and then never gets a pod: this
# catches that at render time. Effective values: a container setting overrides the pod's.
package main

import rego.v1

pod_spec := input.spec.template.spec if input.kind in {"Deployment", "StatefulSet", "Job", "DaemonSet", "ReplicaSet"}

pod_spec := input.spec.jobTemplate.spec.template.spec if input.kind == "CronJob"

pod_spec := input.spec if input.kind == "Pod"

# Null-safe accessors: `securityContext: null` (or `~`) is valid YAML and kubeconform accepts it,
# and object.get on a null would leave every rule below undefined instead of denying.
obj(x, k) := v if {
	v := x[k]
	is_object(v)
} else := {}

arr(x, k) := v if {
	v := x[k]
	is_array(v)
} else := []

containers contains c if some c in arr(pod_spec, "containers")

containers contains c if some c in arr(pod_spec, "initContainers")

pod_sc := obj(pod_spec, "securityContext")

sc(c) := obj(c, "securityContext")

effective(c, key) := sc(c)[key] if {
	object.get(sc(c), key, null) != null
} else := object.get(pod_sc, key, null)

subject(c) := sprintf("%s/%s container %s", [input.kind, input.metadata.name, c.name])

deny contains msg if {
	some c in containers
	effective(c, "runAsNonRoot") != true
	msg := sprintf("%s: runAsNonRoot must be true", [subject(c)])
}

deny contains msg if {
	some c in containers
	object.get(sc(c), "allowPrivilegeEscalation", null) != false
	msg := sprintf("%s: allowPrivilegeEscalation must be false", [subject(c)])
}

deny contains msg if {
	some c in containers
	object.get(sc(c), "readOnlyRootFilesystem", null) != true
	msg := sprintf("%s: readOnlyRootFilesystem must be true", [subject(c)])
}

deny contains msg if {
	some c in containers
	not "ALL" in arr(obj(sc(c), "capabilities"), "drop")
	msg := sprintf("%s: capabilities.drop must contain ALL", [subject(c)])
}

deny contains msg if {
	some c in containers
	count(arr(obj(sc(c), "capabilities"), "add")) > 0
	msg := sprintf("%s: capabilities.add is not allowed", [subject(c)])
}

deny contains msg if {
	some c in containers
	object.get(sc(c), "privileged", false) != false
	msg := sprintf("%s: privileged is not allowed", [subject(c)])
}

runtime_default(profile) if profile.type == "RuntimeDefault"

deny contains msg if {
	some c in containers
	not runtime_default(effective(c, "seccompProfile"))
	msg := sprintf("%s: seccompProfile.type must be RuntimeDefault", [subject(c)])
}

required_limits := {"cpu", "memory", "ephemeral-storage"}

deny contains msg if {
	some c in containers
	some r in required_limits
	object.get(obj(obj(c, "resources"), "limits"), r, null) == null
	msg := sprintf("%s: resources.limits.%s is required", [subject(c), r])
}

deny contains msg if {
	some c in containers
	some r in {"cpu", "memory"}
	object.get(obj(obj(c, "resources"), "requests"), r, null) == null
	msg := sprintf("%s: resources.requests.%s is required", [subject(c), r])
}

limit_caps := {"cpu": 8, "memory": 34359738368, "ephemeral-storage": 34359738368}

deny contains msg if {
	some c in containers
	some r, cap in limit_caps
	v := c.resources.limits[r]
	units.parse(sprintf("%v", [v])) > cap
	msg := sprintf("%s: resources.limits.%s %v exceeds the cluster cap", [subject(c), r, v])
}

allowed_volume_types := {"emptyDir", "configMap", "secret", "persistentVolumeClaim", "projected", "downwardAPI", "ephemeral"}

deny contains msg if {
	some v in arr(pod_spec, "volumes")
	some k, _ in v
	k != "name"
	not k in allowed_volume_types
	msg := sprintf("%s/%s volume %s: type %s is not allowed", [input.kind, input.metadata.name, v.name, k])
}

deny contains msg if {
	some k in {"hostNetwork", "hostPID", "hostIPC"}
	object.get(pod_spec, k, false) == true
	msg := sprintf("%s/%s: %s is not allowed", [input.kind, input.metadata.name, k])
}

deny contains msg if {
	some c in containers
	some p in arr(c, "ports")
	object.get(p, "hostPort", null) != null
	msg := sprintf("%s: hostPort is not allowed", [subject(c)])
}
