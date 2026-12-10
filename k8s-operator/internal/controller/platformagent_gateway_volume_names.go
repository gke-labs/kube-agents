package controller

import (
	"slices"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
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
// spec.deployment.storages is not covered here: each storage renders a volume
// named <name>-vol, and in StatefulSet mode a RWO one becomes a claim template
// the StatefulSet controller substitutes for a same-named pod volume rather
// than refusing. That is #9045.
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
		fluentBitConfigVolumeName,
		systemMetadataVolumeName,
		settingsVolumeName,
		gitopsStateVolumeName,
		tmpScratchVolumeName,
		credentialProxyTmpVolumeName,
		eventWatcherAlertExcludeVolume,
	}
	gatewaySingleContainerVolumeNames = []string{
		kubeAPITokenVolumeName,
		eventWatcherKubeconfigVolumeName,
		shellSandboxClientKeySecretVolume,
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
