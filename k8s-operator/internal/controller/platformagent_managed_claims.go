package controller

import (
	"fmt"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Claims the operator or the chart manages for other components.
//
// A PlatformAgent volume source may not name a claim the operator or the chart
// manages for a component other than the agent Pod (agentv1alpha1.
// ManagedClaimName): a persistentVolumeClaim volume on extraVolumes or
// sidecarVolumes, or a storage, whose claim is its name. The webhook refuses a
// new one and admits one the stored object already had, with a warning; the
// render leaves every one out of the agent Pod either way, with every mount
// naming its volume on the CR's containers, and VolumesDropped names them
// under managedClaimDroppedReason. The agent's own data and system-metadata
// claims are not managed claims.

// managedClaimVolume reports whether v is a persistentVolumeClaim volume
// naming a managed claim.
func managedClaimVolume(agent *agentv1alpha1.PlatformAgent, v corev1.Volume) bool {
	return v.PersistentVolumeClaim != nil && agentv1alpha1.ManagedClaimName(agent.Name, v.PersistentVolumeClaim.ClaimName)
}

// managedClaimStorage reports whether a storage's claim, which is named after
// it, is a managed claim.
func managedClaimStorage(agent *agentv1alpha1.PlatformAgent, st agentv1alpha1.StorageSpec) bool {
	return agentv1alpha1.ManagedClaimName(agent.Name, st.Name)
}

// renderedStorages is spec.deployment.storages without the storages the render
// leaves out. Every storage builder reads it, so a dropped storage gets no
// volume, no mount, no claim and no claim template.
func renderedStorages(agent *agentv1alpha1.PlatformAgent) []agentv1alpha1.StorageSpec {
	if agent.Spec.Deployment == nil {
		return nil
	}
	return stripMatching(agent.Spec.Deployment.Storages, func(st agentv1alpha1.StorageSpec) bool {
		return managedClaimStorage(agent, st)
	})
}

// managedClaimVolumeNames is the set of pod volume names the render leaves
// out for naming a managed claim: each such volume on either list, and the
// volume of each such storage. The CR's mounts naming one go with it, or the
// Pod would mount a volume it does not have.
func managedClaimVolumeNames(agent *agentv1alpha1.PlatformAgent) map[string]bool {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var names map[string]bool
	add := func(name string) {
		if names == nil {
			names = map[string]bool{}
		}
		names[name] = true
	}
	for _, list := range [][]corev1.Volume{agent.Spec.Deployment.ExtraVolumes, agent.Spec.Deployment.SidecarVolumes} {
		for _, v := range list {
			if managedClaimVolume(agent, v) {
				add(v.Name)
			}
		}
	}
	for _, st := range agent.Spec.Deployment.Storages {
		if managedClaimStorage(agent, st) {
			add(st.Name + "-vol")
		}
	}
	return names
}

// managedClaimDroppedEntries names, field and index, each entry the render
// leaves out for a managed claim: the volumes and storages, then each mount
// of one of their volumes on extraVolumeMounts, an init container or a
// sidecar. The same predicates as the render, read back against the spec.
func managedClaimDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	names := managedClaimVolumeNames(agent)
	if len(names) == 0 {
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
			if managedClaimVolume(agent, v) {
				entries = append(entries, fmt.Sprintf(managedClaimDroppedEntryFormat, list.field, i, v.Name, v.PersistentVolumeClaim.ClaimName))
			}
		}
	}
	for i, st := range agent.Spec.Deployment.Storages {
		if managedClaimStorage(agent, st) {
			entries = append(entries, fmt.Sprintf(managedClaimDroppedEntryFormat, storagesField, i, st.Name, st.Name))
		}
	}
	for i, m := range agent.Spec.Deployment.ExtraVolumeMounts {
		if names[m.Name] {
			entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, extraVolumeMountsField, i, m.Name))
		}
	}
	for _, list := range []struct {
		field      string
		containers []corev1.Container
	}{
		{initContainersField, agent.Spec.Deployment.InitContainers},
		{sidecarsField, agent.Spec.Deployment.Sidecars},
	} {
		for ci, c := range list.containers {
			for mi, m := range c.VolumeMounts {
				if names[m.Name] {
					entries = append(entries, fmt.Sprintf(watcherContainerMountDroppedEntryFormat, list.field, ci, mi, m.Name))
				}
			}
		}
	}
	return entries
}
