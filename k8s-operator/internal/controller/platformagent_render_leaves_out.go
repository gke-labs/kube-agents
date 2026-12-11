package controller

import (
	"regexp"
	"strconv"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// renderLeftOutField matches a field path under one entry of a spec list the
// render filters: the list, the entry's index, and anything below it.
var renderLeftOutField = regexp.MustCompile(`^spec\.deployment\.(extraVolumes|sidecarVolumes|storages|env)\[(\d+)\](?:\..*)?$`)

// RenderLeavesOut says whether the render leaves out of the agent Pod the
// spec entry that field, a webhook refusal's field path, belongs to, whatever
// admission did. The entries it names, the only ones, each with the drop rule
// that takes it:
//
//   - an extraVolumes or sidecarVolumes entry with a hostPath source
//     (stripHostPathVolumes), or under one of the gateway pod's operator
//     volume names (GatewayVolumeNameReserved, stripGatewayReservedVolumes);
//   - a storages entry whose volume or claim name the API server would refuse
//     (StorageDropped);
//   - a spec.deployment.env entry under a sensitive name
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
	dep := agent.Spec.Deployment
	switch m[1] {
	case "extraVolumes", "sidecarVolumes":
		vols := dep.ExtraVolumes
		if m[1] == "sidecarVolumes" {
			vols = dep.SidecarVolumes
		}
		if i >= len(vols) {
			return false
		}
		return vols[i].HostPath != nil || GatewayVolumeNameReserved(agent, vols[i].Name)
	case "storages":
		return i < len(dep.Storages) && StorageDropped(agent, dep.Storages[i].Name)
	case "env":
		return i < len(dep.Env) && agentv1alpha1.IsSensitiveEnvVar(dep.Env[i].Name)
	}
	return false
}
