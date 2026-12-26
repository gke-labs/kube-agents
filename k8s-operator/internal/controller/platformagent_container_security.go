package controller

import (
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// User container securityContext and inference key volume sources.
//
// The webhook refuses a CR init container or sidecar whose securityContext
// asks for privilege, and a CR volume whose source has the name of a Secret
// that the operator writes the inference gateway's caller keys into
// (agentv1alpha1.IsInferenceKeySecretName). The render applies
// the same rules: it leaves such a container, or such a volume and every mount
// naming it, out of the Pod template, and ContainersDropped or VolumesDropped
// names the entry, as for a hostPath volume. One rule each, read by both.

// ContainerSecurityRefusal is one securityContext setting the operator
// refuses on a CR init container or sidecar: its path under securityContext,
// and why.
type ContainerSecurityRefusal struct {
	Field   []string
	Message string
}

// ContainerSecurityRefusals lists the settings of sc the operator refuses on
// a CR init container or sidecar: privileged, allowPrivilegeEscalation true,
// runAsUser 0, and any added capability. The webhook refuses each, at
// securityContext.<Field>; the render leaves out a container with any.
func ContainerSecurityRefusals(sc *corev1.SecurityContext) []ContainerSecurityRefusal {
	if sc == nil {
		return nil
	}
	var refusals []ContainerSecurityRefusal
	if sc.Privileged != nil && *sc.Privileged {
		refusals = append(refusals, ContainerSecurityRefusal{[]string{"privileged"}, "privileged containers are forbidden"})
	}
	if sc.AllowPrivilegeEscalation != nil && *sc.AllowPrivilegeEscalation {
		refusals = append(refusals, ContainerSecurityRefusal{[]string{"allowPrivilegeEscalation"}, "allowPrivilegeEscalation must be false"})
	}
	if sc.RunAsUser != nil && *sc.RunAsUser == 0 {
		refusals = append(refusals, ContainerSecurityRefusal{[]string{"runAsUser"}, "running containers as root (runAsUser=0) is forbidden"})
	}
	if sc.Capabilities != nil && len(sc.Capabilities.Add) > 0 {
		refusals = append(refusals, ContainerSecurityRefusal{[]string{"capabilities", "add"}, "adding capabilities is forbidden"})
	}
	return refusals
}

// containerSecurityDropped reports whether the render leaves out this CR
// container for its securityContext.
func containerSecurityDropped(c corev1.Container) bool {
	return len(ContainerSecurityRefusals(c.SecurityContext)) > 0
}

// containerSecurityRefusedFields is c's refused settings as the entry names
// them: securityContext.privileged and so on, comma-separated.
func containerSecurityRefusedFields(c corev1.Container) string {
	refusals := ContainerSecurityRefusals(c.SecurityContext)
	fields := make([]string, 0, len(refusals))
	for _, r := range refusals {
		fields = append(fields, "securityContext."+strings.Join(r.Field, "."))
	}
	return strings.Join(fields, ", ")
}

// InferenceKeySource is one Secret source of a CR volume naming an inference
// key Secret (agentv1alpha1.IsInferenceKeySecretName): Source is -1 for the
// volume's own secret source, or the index into its projected sources.
type InferenceKeySource struct {
	Source int
	Secret string
}

// InferenceKeySources lists vol's Secret sources that have the name of an
// inference key Secret, by the form of the name and for a PlatformAgent of
// any name (agentv1alpha1.IsInferenceKeySecretName). The webhook refuses
// each; the render leaves out a volume with any.
func InferenceKeySources(vol corev1.Volume) []InferenceKeySource {
	var sources []InferenceKeySource
	if vol.Secret != nil && agentv1alpha1.IsInferenceKeySecretName(vol.Secret.SecretName) {
		sources = append(sources, InferenceKeySource{Source: -1, Secret: vol.Secret.SecretName})
	}
	if vol.Projected != nil {
		for i, src := range vol.Projected.Sources {
			if src.Secret != nil && agentv1alpha1.IsInferenceKeySecretName(src.Secret.Name) {
				sources = append(sources, InferenceKeySource{Source: i, Secret: src.Secret.Name})
			}
		}
	}
	return sources
}

// inferenceKeyVolumeDropped reports whether the render leaves out this CR
// volume for an inference key source.
func inferenceKeyVolumeDropped(agent *agentv1alpha1.PlatformAgent, vol corev1.Volume) bool {
	return len(InferenceKeySources(vol)) > 0
}

// inferenceKeyVolumeNames is the set of names of the CR volumes, on either
// list, the render leaves out for an inference key source. Every CR mount
// naming one goes with it.
func inferenceKeyVolumeNames(agent *agentv1alpha1.PlatformAgent) map[string]bool {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var names map[string]bool
	for _, list := range [][]corev1.Volume{agent.Spec.Deployment.ExtraVolumes, agent.Spec.Deployment.SidecarVolumes} {
		for _, v := range list {
			if inferenceKeyVolumeDropped(agent, v) {
				if names == nil {
					names = map[string]bool{}
				}
				names[v.Name] = true
			}
		}
	}
	return names
}

const (
	inferenceKeySourceDroppedReason = "InferenceKeySourceDropped"
	// inferenceKeySourceDroppedEntryFormat names one volume: field, index,
	// name, and the Secrets it named.
	inferenceKeySourceDroppedEntryFormat   = "%s[%d] %q (Secret %s)"
	inferenceKeySourceDroppedMessageFormat = "Volumes whose source is a Secret with the name of one that the operator writes inference gateway caller keys into " +
		"are left out of the Pod template it renders, along with every volumeMount naming them: %s. " +
		"The operator gives each caller its own class's key. Remove the entries to clear this condition."

	containerSecurityDroppedReason = "ContainerSecurityContextDropped"
	// containerSecurityDroppedEntryFormat names one container: field, index,
	// name, and the settings refused.
	containerSecurityDroppedEntryFormat = "%s[%d] %q (%s)"
	// containerSecurityDroppedBridgeEntryFormat is that entry for the
	// declared bridge sidecar: the operator renders its own bridge instead.
	containerSecurityDroppedBridgeEntryFormat = "%s[%d] %q (%s; it is the declared bridge, so the operator renders its own bridge in its place)"
	containerSecurityDroppedMessageFormat     = "Init containers and sidecars whose securityContext asks for what the operator refuses " +
		"(privileged, allowPrivilegeEscalation, runAsUser 0, or added capabilities) are left out of the Pod template it renders: %s. " +
		"Remove those settings to clear this condition."
)

// inferenceKeySourceDroppedEntries names, field and index, each CR volume the
// render leaves out for an inference key source. The same predicate as the
// render, read back against the spec.
func inferenceKeySourceDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var entries []string
	for _, list := range []struct {
		field   string
		volumes []corev1.Volume
	}{
		{hostPathExtraVolumesField, agent.Spec.Deployment.ExtraVolumes},
		{hostPathSidecarVolumesField, agent.Spec.Deployment.SidecarVolumes},
	} {
		for i, v := range list.volumes {
			sources := InferenceKeySources(v)
			if len(sources) == 0 {
				continue
			}
			secrets := make([]string, 0, len(sources))
			for _, s := range sources {
				secrets = append(secrets, s.Secret)
			}
			entries = append(entries, fmt.Sprintf(inferenceKeySourceDroppedEntryFormat, list.field, i, v.Name, strings.Join(secrets, ", ")))
		}
	}
	return entries
}

// containerSecurityDroppedEntries names, field and index, each CR container
// the render leaves out for its securityContext and for nothing else: one
// under an operator container name is named by containersDroppedEntries'
// name part.
func containerSecurityDroppedEntries(agent *agentv1alpha1.PlatformAgent, ps pluginStaging) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var entries []string
	for _, list := range []struct {
		field      string
		containers []corev1.Container
		sidecar    bool
	}{
		{initContainersField, agent.Spec.Deployment.InitContainers, false},
		{sidecarsField, agent.Spec.Deployment.Sidecars, true},
	} {
		for i, c := range list.containers {
			if !containerSecurityDropped(c) || crContainerNameDropped(agent, c, list.sidecar, ps) {
				continue
			}
			format := containerSecurityDroppedEntryFormat
			if list.sidecar && a2aIsBridgeSidecar(c) {
				format = containerSecurityDroppedBridgeEntryFormat
			}
			entries = append(entries, fmt.Sprintf(format, list.field, i, c.Name, containerSecurityRefusedFields(c)))
		}
	}
	return entries
}
