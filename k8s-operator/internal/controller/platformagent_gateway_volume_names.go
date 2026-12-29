package controller

import (
	"fmt"
	"slices"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/validation"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// The gateway pod's operator volume names that agentv1alpha1.ReservedVolumeNames
// and the bus CA bundle's name do not already reserve (#8853). A CR volume
// under one of them gives a pod with two volumes of one name, which the API
// server refuses, wedging every reconcile of the CR with nothing in status. So
// the webhook refuses such a volume and the render strips it (VolumesDropped
// names it), as for the CA bundle. The render-time strip is what holds: the
// chart's webhook is optional and runs at failurePolicy Ignore.
//
// Three classes, by what a container mounting the volume by name holds.
//
//   - gatewayPublicVolumeNames are reserved on shadowing only, as the CA
//     bundle is: a CR container mounting one by name is admitted and gets the
//     operator's volume. That mount was allowed before and stays so; this
//     change does not decide whether any of them should be narrowed.
//   - gatewaySingleContainerVolumeNames hold a credential that one operator
//     container uses. Reserved as a2a-bus-token is: a CR mount naming one is
//     refused on every user-authored mount surface and stripped at render.
//   - gatewayExecutorVolumeNames hold a credential that every container that
//     executes the agent's tasks uses: the platform-agent container, and the
//     bridge, which the operator renders from that container's mounts
//     (buildA2ABridgeContainer). Reserved the same way, except on the
//     declared bridge sidecar, which mounts them to do the rendered bridge's
//     job. a2aIsBridgeSidecar picks the declared bridge from what the CR
//     author writes (its container name, its BRIDGE_CONCURRENCY, or its
//     image), so this follows the supported configuration and is not a
//     boundary against the CR's author.
//
// The last two keep a ratchet in the webhook: a CR container could mount these
// by name before, and that mount applied, so an update that keeps one the
// stored object had is admitted with a warning. The render strips it either way.
//
// chat-home is rendered only under Slack or Google Chat
// (a2aHomeChannelProjected), and schedule-destinations only under Slack,
// Google Chat, or Microsoft Teams served by the gateway
// (scheduleDestinationsMounted). Each is reserved only when the render emits
// it; a CR volume under either name on another agent collides with nothing.
//
// spec.deployment.storages is covered by StorageDropped below (#9045): each
// storage renders a volume named <name>-vol, which can land on one of these
// names too.
//
// TestEveryGatewayVolumeNameIsReserved renders the pod and fails on an
// operator volume none of these, ReservedVolumeNames, or the CA name covers.
var (
	gatewayPublicVolumeNames = []string{
		platformAgentDataVolumeName,
		platformAgentConfigVolumeName,
		managedVolumeName,
		scopeVolumeName,
		resolvedScopeVolumeName,
		scopeClustersVolumeName,
		fluentBitConfigVolumeName,
		systemMetadataVolumeName,
		settingsVolumeName,
		gitopsStateVolumeName,
		tmpScratchVolumeName,
		credentialProxyTmpVolumeName,
		eventWatcherAlertExcludeVolume,
		eventWatcherHoldVolumeName,
	}
	gatewaySingleContainerVolumeNames = []string{
		// The stager's copier (#9327). It holds no credential, but it is
		// rendered only while plugins are staged and the operator knows its
		// own image digest, so a CR mount naming it would name a missing
		// volume whenever it isn't, and the API server would refuse the pod.
		// Refused and stripped like these, it never reaches a CR container.
		profilepod.StagerName,
		kubeAPITokenVolumeName,
		eventWatcherKubeconfigVolumeName,
		shellSandboxClientKeySecretVolume,
		// The watchers' bus token, agent-api-auth's alone
		// (platformagent_triage_watchers.go). Rendered only with
		// spec.harness.tuning.triage.watcherSubmit on, and reserved either
		// way, so turning the field on can't wedge a CR that took the name.
		triageWatchersBusTokenVolume,
		// The audit-report store's seed grant, agent-api-auth's alone
		// (report_seed_grant.go).
		reportSeedGrantVolume,
	}
	gatewayExecutorVolumeNames = []string{
		agentCredentialProxyTokenVolume,
		shellSandboxClientKeyVolume,
	}
)

// GatewayVolumeNameReserved reports whether a CR volume under name, on
// spec.deployment.extraVolumes or sidecarVolumes, would shadow a volume the
// operator renders into this agent's gateway pod, among those
// agentv1alpha1.ReservedVolumeNames and the CA bundle's name leave out.
func GatewayVolumeNameReserved(agent *agentv1alpha1.PlatformAgent, name string) bool {
	switch {
	case slices.Contains(gatewayPublicVolumeNames, name),
		slices.Contains(gatewaySingleContainerVolumeNames, name),
		slices.Contains(gatewayExecutorVolumeNames, name):
		return true
	case name == homeChannelProjectionVolumeName:
		return a2aHomeChannelProjected(agent)
	case name == scheduleDestinationsVolumeName:
		return scheduleDestinationsMounted(agent)
	case name == hermesCronYieldVolumeName:
		// Reserved from the moment the switch is set, not only once it takes
		// effect: at admission offSinceGeneration is still 0, and a CR volume
		// admitted then would clash with the list's volume later (#8853).
		return hermesCronSetting(agent) == hermesCronOff
	}
	return false
}

// GatewayVolumeMountRefused reports whether a CR mount naming one of the
// operator's credential volumes is refused. onBridge is true only for the
// declared bridge sidecar (IsA2ABridgeSidecar); extraVolumeMounts and init
// containers pass false.
func GatewayVolumeMountRefused(name string, onBridge bool) bool {
	if slices.Contains(gatewaySingleContainerVolumeNames, name) {
		return true
	}
	return !onBridge && slices.Contains(gatewayExecutorVolumeNames, name)
}

// IsA2ABridgeSidecar reports whether a CR sidecar is the declared bridge. See
// a2aIsBridgeSidecar.
func IsA2ABridgeSidecar(c corev1.Container) bool { return a2aIsBridgeSidecar(c) }

// stripGatewayReservedVolumes removes the CR volumes GatewayVolumeNameReserved
// names. A mount naming one stays and resolves to the operator's volume,
// unless gatewayStripCredentialMounts takes it.
func stripGatewayReservedVolumes(agent *agentv1alpha1.PlatformAgent, volumes []corev1.Volume) []corev1.Volume {
	return stripMatching(volumes, func(v corev1.Volume) bool { return GatewayVolumeNameReserved(agent, v.Name) })
}

// gatewayStripCredentialMounts removes from CR containers every mount
// GatewayVolumeMountRefused refuses. sidecars says whether these are
// spec.deployment.sidecars, where the declared bridge keeps the executor
// volumes; init containers never do.
func gatewayStripCredentialMounts(containers []corev1.Container, sidecars bool) []corev1.Container {
	if !slices.ContainsFunc(containers, func(c corev1.Container) bool {
		onBridge := sidecars && a2aIsBridgeSidecar(c)
		return slices.ContainsFunc(c.VolumeMounts, func(m corev1.VolumeMount) bool { return GatewayVolumeMountRefused(m.Name, onBridge) })
	}) {
		return containers
	}
	out := make([]corev1.Container, len(containers))
	for i, c := range containers {
		onBridge := sidecars && a2aIsBridgeSidecar(c)
		c.VolumeMounts = stripMatching(slices.Clone(c.VolumeMounts), func(m corev1.VolumeMount) bool { return GatewayVolumeMountRefused(m.Name, onBridge) })
		out[i] = c
	}
	return out
}

// gatewayStripCredentialVolumeMounts is the same removal against
// spec.deployment.extraVolumeMounts, which the render appends to the
// platform-agent and dashboard containers: neither is the declared bridge.
func gatewayStripCredentialVolumeMounts(mounts []corev1.VolumeMount) []corev1.VolumeMount {
	return stripMatching(mounts, func(m corev1.VolumeMount) bool { return GatewayVolumeMountRefused(m.Name, false) })
}

// storageVolumeNameSuffix is what a storage's name gets to name its pod volume
// (buildCustomStorageVolumes, buildCustomStorageVolumeMounts and, in
// StatefulSet mode, buildRWOVolumeClaimTemplates).
const storageVolumeNameSuffix = "-vol"

// StorageVolumeName is the agent Pod volume a storage renders as.
func StorageVolumeName(storageName string) string { return storageName + storageVolumeNameSuffix }

// StorageVolumeNameCollides reports whether a storage's volume lands on a
// volume the operator renders into the agent Pod: platform-agent-data,
// -config, -managed, -scope and -resolved-scope do today. Two volumes of one
// name are a Deployment the API server refuses, so every reconcile of the CR
// fails (#9045).
func StorageVolumeNameCollides(agent *agentv1alpha1.PlatformAgent, storageName string) bool {
	return GatewayVolumeNameReserved(agent, StorageVolumeName(storageName))
}

// StorageVolumeNameInvalid reports whether a storage's volume name is not one
// the API server takes: a volume name is a DNS-1123 label (lowercase letters,
// digits and '-', starting and ending with a letter or digit, at most 63
// characters), so a storage name over 59 characters, or one with a '.' or an
// upper-case letter, gives a refused Deployment the same way (#9045).
func StorageVolumeNameInvalid(storageName string) bool {
	return len(validation.IsDNS1123Label(StorageVolumeName(storageName))) > 0
}

// StorageClaimNameInvalid reports whether a storage's name is not a claim name
// the API server takes. The claim is named after the storage, without the
// volume suffix, and a claim name is a DNS-1123 subdomain, which must end with
// a letter or digit: a name ending in '-' gives a valid volume name and a
// refused claim. reconcilePVC creates the claims before the Deployment, so
// such a CR stopped there on every reconcile (#9034).
func StorageClaimNameInvalid(storageName string) bool {
	return len(validation.IsDNS1123Subdomain(storageName)) > 0
}

// StorageNameInvalid reports whether a storage's volume name or its claim name
// is not one the API server takes.
func StorageNameInvalid(storageName string) bool {
	return StorageVolumeNameInvalid(storageName) || StorageClaimNameInvalid(storageName)
}

// StorageDropped reports whether the render leaves a storage out of the agent
// Pod: its volume, its mount, its claim template and its claim. The webhook
// refuses such a storage; this holds where the webhook did not run. No
// ratchet: a stored storage under such a name gave a Deployment the API server
// refused, or a claim it refused before the Deployment (the StatefulSet path,
// where the first would not have been, is unreachable while
// supportedGatewayReplicas is 1), so it never applied. The exception is a
// storage named after platform-agent-scope or platform-agent-resolved-scope
// on a release before the operator rendered that volume (up to 0.6.0 and
// 0.29.0): it did apply there, and after a one-step upgrade the webhook refuses
// an update that changes the spec until it is renamed, as its refusal says.
func StorageDropped(agent *agentv1alpha1.PlatformAgent, storageName string) bool {
	return StorageVolumeNameCollides(agent, storageName) || StorageNameInvalid(storageName)
}

// storageDroppedVolumeNames is the set of volume names of the storages the
// render leaves out for an invalid name. The CR's mounts naming one go with
// the storage, since no volume of that name is rendered. A storage whose
// volume lands on an operator volume is not in it: a CR mount of that name
// gets the operator's volume, as any other mount of an operator volume does.
// Nor is a name a volume on the CR's own lists carries: a mount of it gets
// that volume.
func storageDroppedVolumeNames(agent *agentv1alpha1.PlatformAgent) map[string]bool {
	if agent.Spec.Deployment == nil {
		return nil
	}
	crVolume := func(name string) bool {
		for _, list := range [][]corev1.Volume{agent.Spec.Deployment.ExtraVolumes, agent.Spec.Deployment.SidecarVolumes} {
			if slices.ContainsFunc(list, func(v corev1.Volume) bool { return v.Name == name }) {
				return true
			}
		}
		return false
	}
	var names map[string]bool
	for _, st := range agent.Spec.Deployment.Storages {
		if StorageNameInvalid(st.Name) && !crVolume(StorageVolumeName(st.Name)) {
			if names == nil {
				names = map[string]bool{}
			}
			names[StorageVolumeName(st.Name)] = true
		}
	}
	return names
}

// renderedStorages is spec.deployment.storages without the ones the render
// leaves out, in order: those StorageDropped names and those whose claim is a
// managed claim (managedClaimStorage). Every storage builder reads it rather
// than the spec, so a dropped storage gets no volume, no mount, no claim and
// no claim template.
func renderedStorages(agent *agentv1alpha1.PlatformAgent) []agentv1alpha1.StorageSpec {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var kept []agentv1alpha1.StorageSpec
	for _, st := range agent.Spec.Deployment.Storages {
		if !StorageDropped(agent, st.Name) && !managedClaimStorage(agent, st) {
			kept = append(kept, st)
		}
	}
	return kept
}

// volumeMountDroppedEntries names, field and index, each mount on
// extraVolumeMounts, an init container or a sidecar that names one of names.
func volumeMountDroppedEntries(agent *agentv1alpha1.PlatformAgent, names map[string]bool) []string {
	if agent.Spec.Deployment == nil || len(names) == 0 {
		return nil
	}
	var entries []string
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
