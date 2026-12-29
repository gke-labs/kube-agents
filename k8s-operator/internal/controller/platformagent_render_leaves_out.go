package controller

import (
	"regexp"
	"strconv"
	"strings"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// renderLeftOutField matches a field path under one entry of a spec list the
// render filters: the list, the entry's index, and the field below it.
var renderLeftOutField = regexp.MustCompile(`^spec\.deployment\.(extraVolumes|sidecarVolumes|storages|env|initContainers|sidecars)\[(\d+)\]((?:\..*)?)$`)

// projectedSecretSourceField matches the field of a projected volume's Secret
// source: its index.
var projectedSecretSourceField = regexp.MustCompile(`^\.projected\.sources\[(\d+)\]\.secret\.name$`)

// externalMCPLeftOutField matches the field that a refusal of an external MCP
// server's credentialsRef names: the item's index, and the field of the
// reference.
var externalMCPLeftOutField = regexp.MustCompile(`^spec\.integration\.mcpServers\[(\d+)\]\.credentialsRef\.(` + externalMCPCredentialsRefKeyField + `)$`)

// externalMCPCredentialsRefKeyField is the field of a credentialsRef that the
// refusal of a key of the shared credentials Secret names.
const externalMCPCredentialsRefKeyField = "key"

// RenderLeavesOut says whether field, a webhook refusal's field path, is the
// refusal of a drop rule that leaves its spec entry out of the agent Pod,
// whatever admission did. The field must be the one that rule's refusal names,
// so another refusal on the same entry is not excused by it. The only ones:
//
//   - spec.integration.mcpServers[i].credentialsRef.key, on an item that
//     names a key of the shared credentials Secret
//     (agentv1alpha1.IsSharedCredentialsSecretKey). This entry is not one
//     of the agent Pod: the operator does not give the item to the
//     credential broker and mounts nothing for it, and an Event names it, no
//     condition. TestRenderLeavesOutAnExternalMCPServerItemWithASharedCredentialsKey
//     holds it against the items that the broker gets;
//   - extraVolumes[i].hostPath or sidecarVolumes[i].hostPath, on an entry
//     with a hostPath source (stripHostPathVolumes);
//   - extraVolumes[i].name or sidecarVolumes[i].name, on an entry under one of
//     the gateway pod's operator volume names (GatewayVolumeNameReserved,
//     stripGatewayReservedVolumes);
//   - extraVolumes[i].secret.secretName or .projected.sources[j].secret.name
//     (and the same on sidecarVolumes), on a source naming an inference key
//     Secret (InferenceKeySources, which leaves the volume out);
//   - storages[i].name, on a storage whose volume or claim name the API
//     server would refuse (StorageDropped);
//   - env[i].name, on a spec.deployment.env entry under a sensitive name
//     (agentv1alpha1.IsSensitiveEnvVar, which the env merge drops);
//   - initContainers[i].securityContext.<setting> or the same on sidecars,
//     on a setting ContainerSecurityRefusals names (which leaves the
//     container out).
//
// The webhook admits an update that leaves the spec unchanged when every
// refusal is on such an entry (gke-labs/kube-agents#9279): the entry never
// reaches the Pod, so admitting the update renders nothing a refusal would
// have kept out. It also admits such an update when the refusal is the one
// for another PlatformAgent in the cluster, which is no entry of this list.
// Every other refusal still refuses, and so does any check added later until
// its entry joins this list.
// TestEveryEntryRenderLeavesOutIsLeftOutOfThePod holds the list to the render.
func RenderLeavesOut(agent *agentv1alpha1.PlatformAgent, field string) bool {
	if externalMCPServerLeftOut(agent, field) {
		return true
	}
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
		source := -2
		if sub == ".secret.secretName" {
			source = -1
		} else if pm := projectedSecretSourceField.FindStringSubmatch(sub); pm != nil {
			if j, err := strconv.Atoi(pm[1]); err == nil {
				source = j
			}
		}
		for _, src := range InferenceKeySources(vols[i]) {
			if src.Source == source {
				return true
			}
		}
	case "initContainers", "sidecars":
		containers := dep.InitContainers
		if m[1] == "sidecars" {
			containers = dep.Sidecars
		}
		if i >= len(containers) {
			return false
		}
		for _, r := range ContainerSecurityRefusals(containers[i].SecurityContext) {
			if sub == ".securityContext."+strings.Join(r.Field, ".") {
				return true
			}
		}
	case "storages":
		return sub == ".name" && i < len(dep.Storages) && StorageDropped(agent, dep.Storages[i].Name)
	case "env":
		return sub == ".name" && i < len(dep.Env) && agentv1alpha1.IsSensitiveEnvVar(dep.Env[i].Name)
	}
	return false
}

// externalMCPServerLeftOut says whether field is the refusal of a
// credentialsRef rule on an external MCP server item that the operator does
// not give to the credential broker
// (PlatformAgentIntegrationSpec.ValidExternalMCPServers leaves it out, so the
// broker gets no entry, no mount and no volume for it). Only the rule of a key
// of the shared credentials Secret is here: its refusal names the key field,
// and no other refusal of the webhook names that field of an item with such a
// key.
func externalMCPServerLeftOut(agent *agentv1alpha1.PlatformAgent, field string) bool {
	m := externalMCPLeftOutField.FindStringSubmatch(field)
	if m == nil || agent.Spec.Integration == nil {
		return false
	}
	i, err := strconv.Atoi(m[1])
	if err != nil || i >= len(agent.Spec.Integration.MCPServers) {
		return false
	}
	ref := agent.Spec.Integration.MCPServers[i].CredentialsRef
	switch m[2] {
	case externalMCPCredentialsRefKeyField:
		return agentv1alpha1.IsSharedCredentialsSecretKey(ref.Name, ref.Key)
	}
	return false
}
