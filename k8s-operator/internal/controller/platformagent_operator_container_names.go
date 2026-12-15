package controller

import (
	"context"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// Operator container names (#9120).
//
// The operator renders its own init containers and containers in the agent
// Pod beside the ones a CR declares on spec.deployment.initContainers and
// spec.deployment.sidecars. Init containers and containers share one name
// space in a Pod, so a CR entry under one of the operator's names on either
// list is two containers of one name, which the API server refuses, wedging
// every reconcile of the CR. The operator keeps the name: the render leaves
// the CR's entry out, and ContainersDropped names it.
//
// Two kinds of name:
//
//   - The fixed ones, operatorContainerNames, rendered in every chat shape
//     (TestEveryOperatorContainerNameIsListed), the dashboard only while it
//     is enabled, the bridge only when the CR declares none, and the stager
//     only where plugins are staged and the operator knows its own image
//     digest (pluginStaging.stager). The webhook
//     refuses a CR entry under any of them, with a ratchet for one the
//     stored object already has. The one exception is a sidecar named
//     hermes-bridge: that is how a CR declares its own bridge, and the
//     operator renders none beside it (a2aBridgeDeclared). The render
//     leaves an entry out only where the operator renders that container
//     (operatorContainerRendered).
//   - An AgentPlugin's staging init container, buildPluginStagingContainerName,
//     rendered only when image volumes are unsupported and only for the
//     plugins attached. The webhook sees neither, so only the render drops
//     these, on the pass's plugin list and image-volume answer
//     (pluginStaging).

const (
	sandboxCredentialCleanupContainerName = "sandbox-credential-cleanup" // #nosec G101 -- container name, not a credential
	shellSandboxClientKeyContainerName    = "sandbox-ssh-key"
	dashboardContainerName                = "platform-agent-dashboard"
	fluentBitContainerName                = "fluent-bit"

	containersDroppedConditionType = "ContainersDropped"
	containersDroppedReason        = "OperatorContainerEntryDropped"
	// containersDroppedEntryFormat names one entry: field, index and name.
	containersDroppedEntryFormat = "%s[%d] %q"
	// containersDroppedStagingEntryFormat names one entry under a plugin's
	// staging container name, and the plugin.
	containersDroppedStagingEntryFormat = "%s[%d] %q (the staging init container of AgentPlugin %q)"
	// containersDroppedStagingBridgeEntryFormat is that entry for a sidecar
	// the bridge readers take as the declared bridge: they have no plugin list
	// (keptCRSidecars), so the operator renders no bridge of its own, and the
	// agent runs without one until the sidecar is renamed.
	containersDroppedStagingBridgeEntryFormat = "%s[%d] %q (the staging init container of AgentPlugin %q; it is the declared bridge, so the agent Pod runs without a bridge)"
	// containersDroppedStagerBridgeEntryFormat and its replaced variant are
	// those two for a sidecar under the stager's name: the bridge readers
	// have no plugin list either, so they don't know the stager renders.
	containersDroppedStagerBridgeEntryFormat         = "%s[%d] %q (the operator's plugin stager; it is the declared bridge, so the agent Pod runs without a bridge)"
	containersDroppedStagerReplacedBridgeEntryFormat = "%s[%d] %q (the operator's plugin stager; it is the declared bridge, and its securityContext is refused, so the operator renders its own bridge in its place)"
	// containersDroppedStagingReplacedBridgeEntryFormat is that entry when
	// its securityContext is refused as well: the bridge readers drop it for
	// that (keptCRSidecars), so the operator renders its own bridge.
	containersDroppedStagingReplacedBridgeEntryFormat = "%s[%d] %q (the staging init container of AgentPlugin %q; it is the declared bridge, and its securityContext is refused, so the operator renders its own bridge in its place)"
	containersDroppedMessageFormat                    = "Entries under the name of a container the operator renders into the agent Pod " +
		"are left out of the Pod template it renders: %s. A second container under one of those names is refused by " +
		"the API server. Rename them to clear this condition."
)

// operatorContainerNames is every container the operator renders into the
// agent Pod under a fixed name, init containers and containers both.
var operatorContainerNames = []string{
	profilepod.StagerName,
	sandboxCredentialCleanupContainerName,
	shellSandboxClientKeyContainerName,
	agentAPIAuthContainerName,
	a2aAgentContainerName,
	dashboardContainerName,
	fluentBitContainerName,
	a2aBridgeContainerName,
}

// OperatorContainerNameReserved reports whether a CR container under this
// name, on the sidecars list when sidecar is true and on initContainers
// otherwise, takes one of the operator's fixed container names. The webhook
// reads it too.
func OperatorContainerNameReserved(name string, sidecar bool) bool {
	if sidecar && name == a2aBridgeContainerName {
		return false
	}
	for _, n := range operatorContainerNames {
		if n == name {
			return true
		}
	}
	return false
}

// pluginStaging is the staging init container names the render gives the
// pass's attached plugins, each mapped to its plugin's name: empty when image
// volumes are supported, since then nothing is staged. known is false when
// the caller has either the plugin list or the image-volume answer missing:
// see containersDroppedStatusUnknown. stager is whether the render puts the
// operator's stager in front of them: only with a staging name and the
// stager's image (renderOptions.stagerImage).
type pluginStaging struct {
	byContainer map[string]string
	stager      bool
	known       bool
}

// noPluginStaging is a known, empty set.
var noPluginStaging = pluginStaging{known: true}

// attachedPluginStaging is the render's staging names for these plugins:
// the ones it keeps, and only when it stages at all. stagerImage is the
// render's (renderOptions.stagerImage).
func attachedPluginStaging(plugins []*agentv1alpha1.AgentPlugin, imageVolumeSupported bool, stagerImage string) pluginStaging {
	if imageVolumeSupported {
		return noPluginStaging
	}
	byContainer := map[string]string{}
	for _, p := range filterValidAgentPlugins(plugins) {
		byContainer[buildPluginStagingContainerName(p.Name)] = p.Name
	}
	return pluginStaging{byContainer: byContainer, stager: len(byContainer) > 0 && stagerImage != "", known: true}
}

// imageVolumeSupportKey carries the pass's image-volume answer on its
// context. Reconcile resolves it once, next to the plugin list, and both the
// render and the status writers read it from there, so the writers report
// the drop the render made: the resolver caches only an answer discovery
// gave, and a second call could get another one.
type imageVolumeSupportKey struct{}

func withImageVolumeSupport(ctx context.Context, supported bool) context.Context {
	return context.WithValue(ctx, imageVolumeSupportKey{}, supported)
}

func imageVolumeSupportFrom(ctx context.Context) (supported, ok bool) {
	supported, ok = ctx.Value(imageVolumeSupportKey{}).(bool)
	return supported, ok
}

// attachedPluginStagingFrom is the pass's pluginStaging, unknown unless the
// context carries both the plugin list and the image-volume answer.
func attachedPluginStagingFrom(ctx context.Context) pluginStaging {
	plugins, ok := attachedPluginsFrom(ctx)
	if !ok {
		return pluginStaging{}
	}
	supported, ok := imageVolumeSupportFrom(ctx)
	if !ok {
		return pluginStaging{}
	}
	return attachedPluginStaging(plugins, supported, stagerImageRef())
}

// operatorContainerRendered reports whether the operator renders a container
// under this fixed name into this agent's Pod, so that a CR entry under it on
// that list collides. Three of the names are conditional: the dashboard
// renders only while enabled, the operator renders no bridge beside a
// declared one, so an init container named hermes-bridge collides only when
// no sidecar is the declared bridge, and the stager renders only where ps
// says so. The webhook refuses every fixed name whatever the spec says,
// since a later edit or cluster could turn any of them on; the
// render and ContainersDropped leave out only an entry that collides, so a
// CR that reconciled keeps its container.
func operatorContainerRendered(agent *agentv1alpha1.PlatformAgent, name string, sidecar bool, ps pluginStaging) bool {
	if !OperatorContainerNameReserved(name, sidecar) {
		return false
	}
	switch name {
	case dashboardContainerName:
		return isDashboardEnabled(agent)
	case a2aBridgeContainerName:
		return !a2aBridgeDeclared(agent)
	case profilepod.StagerName:
		return ps.stager
	}
	return true
}

// crContainerDropped reports whether the render leaves out this CR container:
// under a fixed operator name the operator renders for this agent, under the
// staging name of a plugin it stages, or with a securityContext the operator
// refuses (containerSecurityDropped, platformagent_container_security.go).
func crContainerDropped(agent *agentv1alpha1.PlatformAgent, c corev1.Container, sidecar bool, ps pluginStaging) bool {
	return crContainerNameDropped(agent, c, sidecar, ps) || containerSecurityDropped(c)
}

// crContainerNameDropped is crContainerDropped's name half: under a fixed
// operator name the operator renders for this agent, or under the staging
// name of a plugin it stages.
func crContainerNameDropped(agent *agentv1alpha1.PlatformAgent, c corev1.Container, sidecar bool, ps pluginStaging) bool {
	if operatorContainerRendered(agent, c.Name, sidecar, ps) {
		return true
	}
	_, staged := ps.byContainer[c.Name]
	return staged
}

// keptCRContainers is the list without the entries crContainerDropped leaves
// out. The input is not modified.
func keptCRContainers(agent *agentv1alpha1.PlatformAgent, containers []corev1.Container, sidecar bool, ps pluginStaging) []corev1.Container {
	var kept []corev1.Container
	for _, c := range containers {
		if !crContainerDropped(agent, c, sidecar, ps) {
			kept = append(kept, c)
		}
	}
	return kept
}

// keptCRSidecars is the CR's sidecars without those under a fixed operator
// name: what the bridge readers count. A sidecar under a plugin's staging
// name or the stager's is not taken out here, since those readers have no
// plugin list. One
// that is also a bridge is still taken as the declared bridge, so where the
// render drops it the Pod has no bridge at all; ContainersDropped says so
// (containersDroppedStagingBridgeEntryFormat).
func keptCRSidecars(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	if agent == nil || agent.Spec.Deployment == nil {
		return nil
	}
	return keptCRContainers(agent, agent.Spec.Deployment.Sidecars, true, noPluginStaging)
}

// containersDroppedEntries names, field and index, each CR container the
// render leaves out. The same predicate as the render, read back against the
// spec.
func containersDroppedEntries(agent *agentv1alpha1.PlatformAgent, ps pluginStaging) []string {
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
			if c.Name == profilepod.StagerName && list.sidecar && a2aIsBridgeSidecar(c) && operatorContainerRendered(agent, c.Name, list.sidecar, ps) {
				format := containersDroppedStagerBridgeEntryFormat
				if containerSecurityDropped(c) {
					format = containersDroppedStagerReplacedBridgeEntryFormat
				}
				entries = append(entries, fmt.Sprintf(format, list.field, i, c.Name))
			} else if operatorContainerRendered(agent, c.Name, list.sidecar, ps) {
				entries = append(entries, fmt.Sprintf(containersDroppedEntryFormat, list.field, i, c.Name))
			} else if plugin, ok := ps.byContainer[c.Name]; ok {
				format := containersDroppedStagingEntryFormat
				if list.sidecar && a2aIsBridgeSidecar(c) {
					format = containersDroppedStagingBridgeEntryFormat
					if containerSecurityDropped(c) {
						// The bridge readers drop it too, for its
						// securityContext, so the operator renders its own.
						format = containersDroppedStagingReplacedBridgeEntryFormat
					}
				}
				entries = append(entries, fmt.Sprintf(format, list.field, i, c.Name, plugin))
			}
		}
	}
	return entries
}

// containersDroppedMessage is the ContainersDropped condition's message, or
// "" when the render leaves no CR container out and the condition is to be
// absent: the entries under an operator container name, then those left out
// for their securityContext.
func containersDroppedMessage(agent *agentv1alpha1.PlatformAgent, ps pluginStaging) string {
	var parts []string
	if entries := containersDroppedEntries(agent, ps); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(containersDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := containerSecurityDroppedEntries(agent, ps); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(containerSecurityDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	return strings.Join(parts, " ")
}

// containersDroppedReasonFor is the ContainersDropped condition's Reason:
// OperatorContainerEntryDropped whenever an entry under an operator container
// name is among those left out, ContainerSecurityContextDropped when only
// entries left out for their securityContext are.
func containersDroppedReasonFor(agent *agentv1alpha1.PlatformAgent, ps pluginStaging) string {
	if len(containersDroppedEntries(agent, ps)) == 0 && len(containerSecurityDroppedEntries(agent, ps)) > 0 {
		return containerSecurityDroppedReason
	}
	return containersDroppedReason
}

// containersDroppedStatusUnknown reports whether ContainersDropped cannot be
// decided without the pass's plugin list or image-volume answer: the caller
// lacks one, and the spec carries a container named like a staging container.
// The writers then leave the condition as it stands, on the terms
// pluginVolumeStatusUnknown gives for VolumesDropped.
func containersDroppedStatusUnknown(agent *agentv1alpha1.PlatformAgent, ps pluginStaging) bool {
	if ps.known || agent.Spec.Deployment == nil {
		return false
	}
	for _, list := range [][]corev1.Container{agent.Spec.Deployment.InitContainers, agent.Spec.Deployment.Sidecars} {
		for _, c := range list {
			if strings.HasPrefix(c.Name, pluginStagingContainerPrefix) {
				return true
			}
		}
	}
	return false
}

// containersDroppedConditionCurrent reports whether the ContainersDropped
// condition already says msg, where "" means absent. Both status writers gate
// their write on it, as they do on hostPathDroppedConditionCurrent.
func containersDroppedConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, ps pluginStaging) bool {
	if containersDroppedStatusUnknown(agent, ps) {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == containersDroppedReasonFor(agent, ps) && existing.Message == msg
}

// setContainersDroppedCondition writes the ContainersDropped condition, or
// removes it when msg is "". The caller does the API write. With ps unknown
// it leaves the condition alone, on the terms
// containersDroppedConditionCurrent gives.
func setContainersDroppedCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time, ps pluginStaging) {
	if containersDroppedStatusUnknown(agent, ps) {
		return
	}
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, containersDroppedConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               containersDroppedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             containersDroppedReasonFor(agent, ps),
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// isOperatorStagingContainer reports whether a pod's init container is the
// staging container the operator renders for this plugin: its name, a mount
// of the plugin's volume, and the staging command copying into that mount
// (buildPluginStagingInitContainer). detectPluginFailures reads only those,
// so a CR init container under the same name is not reported on the plugin.
// The image is not compared: an admission policy may rewrite it (a mirror, a
// digest pin), and the operator's container is still the plugin's.
//
// Both staging commands count: the stager's copier (profilepod.StagerBinary
// in plugin mode, #9327) and the shell script, which an operator without the
// stager's image renders and which a pod an older operator rendered still
// runs until it rolls.
func isOperatorStagingContainer(c corev1.Container, plugin *agentv1alpha1.AgentPlugin) bool {
	if c.Name != buildPluginStagingContainerName(plugin.Name) || len(c.Command) != 3 {
		return false
	}
	shell := c.Command[0] == "/bin/sh" && c.Command[1] == "-c"
	copier := c.Command[0] == profilepod.StagerBinary && c.Command[1] == pluginStagerMode
	if !shell && !copier {
		return false
	}
	for _, m := range c.VolumeMounts {
		if m.Name != buildPluginVolumeName(plugin.Name) {
			continue
		}
		if shell && strings.HasPrefix(c.Command[2], "mkdir -p "+m.MountPath+" && ") {
			return true
		}
		if copier && c.Command[2] == m.MountPath {
			return true
		}
	}
	return false
}

// isOperatorStagerContainer reports whether a pod's init container is the
// stager the operator renders ahead of the plugin staging containers: its
// name, its install command, and a mount of its volume. A CR init container
// under the name is dropped from the render (operatorContainerNames), so a
// pod the operator rendered has only its own.
func isOperatorStagerContainer(c corev1.Container) bool {
	if c.Name != profilepod.StagerName || len(c.Command) != 3 || c.Command[1] != "install" || c.Command[2] != profilepod.StagerBinary {
		return false
	}
	for _, m := range c.VolumeMounts {
		if m.Name == profilepod.StagerName && m.MountPath == profilepod.StagerMountPath {
			return true
		}
	}
	return false
}
