package controller

import (
	"regexp"
	"strconv"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// renderLeftOutField matches a field path under one entry of a spec list the
// render filters: the list, the entry's index, and the field below it.
var renderLeftOutField = regexp.MustCompile(`^spec\.deployment\.(extraVolumes|sidecarVolumes|storages|env)\[(\d+)\]((?:\..*)?)$`)

// RenderLeavesOut says whether field, a webhook refusal's field path, is the
// refusal of a drop rule that leaves its spec entry out of the agent Pod,
// whatever admission did. The field must be the one that rule's refusal names,
// so another refusal on the same entry is not excused by it. The only ones:
//
//   - extraVolumes[i].hostPath or sidecarVolumes[i].hostPath, on an entry
//     with a hostPath source (stripHostPathVolumes);
//   - extraVolumes[i].name or sidecarVolumes[i].name, on an entry under one of
//     the gateway pod's operator volume names (GatewayVolumeNameReserved,
//     stripGatewayReservedVolumes);
//   - storages[i].name, on a storage whose volume or claim name the API
//     server would refuse (StorageDropped);
//   - env[i].name, on a spec.deployment.env entry under a sensitive name
//     (agentv1alpha1.IsSensitiveEnvVar, which the env merge drops).
//
// The webhook admits an update that leaves the spec unchanged when every
// refusal is on such an entry (gke-labs/kube-agents#9279): the entry never
// reaches the Pod, so admitting the update renders nothing a refusal would
// have kept out. Every other refusal still refuses, and so does any check
// added later until its entry joins this list.
// TestEveryEntryRenderLeavesOutIsLeftOutOfThePod holds the list to the render.
func RenderLeavesOut(agent *agentv1alpha1.PlatformAgent, field string) bool {
	m := renderLeftOutField.FindStringSubmatch(field)
	if m == nil || agent.Spec.Deployment == nil {
		return false
	}
	i, err := strconv.Atoi(m[2])
	if err != nil {
		return false
	}
	dep, sub := agent.Spec.Deployment, m[3]
	switch m[1] {
	case "extraVolumes", "sidecarVolumes":
		vols := dep.ExtraVolumes
		if m[1] == "sidecarVolumes" {
			vols = dep.SidecarVolumes
		}
		if i >= len(vols) {
			return false
		}
		switch sub {
		case ".hostPath":
			return vols[i].HostPath != nil
		case ".name":
			return GatewayVolumeNameReserved(agent, vols[i].Name)
		}
	case "storages":
		return sub == ".name" && i < len(dep.Storages) && StorageDropped(agent, dep.Storages[i].Name)
	case "env":
		return sub == ".name" && i < len(dep.Env) && agentv1alpha1.IsSensitiveEnvVar(dep.Env[i].Name)
	}
	return false
}
