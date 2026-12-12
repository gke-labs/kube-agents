package controller

import (
	"context"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Plugin volume names (#9034).
//
// Each attached AgentPlugin renders one volume in the agent Pod, named by
// buildPluginVolumeName. A volume on spec.deployment.extraVolumes or
// sidecarVolumes under the same name is two volumes of one name, which the API
// server refuses, wedging every reconcile of the CR. The plugin keeps its
// volume: the render drops the CR's entry and every mount naming it on the
// CR's containers, and VolumesDropped reports them under
// pluginVolumeDroppedReason.
//
// The webhook cannot see this. Plugins are separate objects, attached through
// their own spec.agentRef, so whether a name collides is known only once the
// plugins are listed, which Reconcile does once per pass (resolveAgentPlugins).
// The render is handed that list; the status writers read the same list off
// the pass's context (withAttachedPlugins).
//
// Plugin volumes cannot collide with each other: plugin names match
// ^[a-z][a-z0-9]*$ and are at most 56 characters (isValidPluginName), so the
// name is "plugin-" and at most 56 characters with no '-', never hashed, and
// equal names are refused as DuplicatePluginName. No operator volume starts
// with "plugin-" (TestNoOperatorVolumeIsNamedLikeAPluginVolume). A storage can
// collide: one named "plugin" renders "plugin-vol", which is plugin "vol"'s
// volume too. The plugin keeps the name there as well: the storage renders no
// volume and no mount (podStorages), its claim is still created, and
// VolumesDropped names it under the same reason.

const pluginVolumeNamePrefix = "plugin-"

// pluginVolumes is the attached plugins' volume names on one pass, each mapped
// to its plugin's name. known is false when the caller has no plugin list,
// which is not the same as an empty one: see pluginVolumeStatusUnknown.
type pluginVolumes struct {
	byVolume map[string]string
	known    bool
}

// noPluginVolumes is a known, empty list: no plugin attached.
var noPluginVolumes = pluginVolumes{known: true}

// attachedPluginVolumes builds the pass's pluginVolumes from the plugins
// Reconcile resolved, keeping only those the render keeps.
func attachedPluginVolumes(plugins []*agentv1alpha1.AgentPlugin) pluginVolumes {
	byVolume := map[string]string{}
	for _, p := range filterValidAgentPlugins(plugins) {
		byVolume[buildPluginVolumeName(p.Name)] = p.Name
	}
	return pluginVolumes{byVolume: byVolume, known: true}
}

// attachedPluginsKey carries the pass's resolved plugins on its context, the
// way inferenceKeyCallersKey carries its set: Reconcile sets it from the one
// resolveAgentPlugins call whose result it also hands the render, and the two
// status writers read it. A context without one (a writer called outside
// Reconcile) yields an unknown pluginVolumes, never an empty one.
type attachedPluginsKey struct{}

type attachedPlugins struct {
	plugins []*agentv1alpha1.AgentPlugin
}

func withAttachedPlugins(ctx context.Context, plugins []*agentv1alpha1.AgentPlugin) context.Context {
	return context.WithValue(ctx, attachedPluginsKey{}, attachedPlugins{plugins: plugins})
}

// attachedPluginsFrom is the pass's plugin list, and whether the context
// carries one at all.
func attachedPluginsFrom(ctx context.Context) ([]*agentv1alpha1.AgentPlugin, bool) {
	a, ok := ctx.Value(attachedPluginsKey{}).(attachedPlugins)
	return a.plugins, ok
}

func attachedPluginVolumesFrom(ctx context.Context) pluginVolumes {
	plugins, ok := attachedPluginsFrom(ctx)
	if !ok {
		return pluginVolumes{}
	}
	return attachedPluginVolumes(plugins)
}

// pluginVolumeCollisions is the set of names on the CR's two volume lists,
// and of the volumes of the storages the render keeps, that an attached
// plugin's volume also carries. A storage <s> renders the volume <s>-vol and a
// plugin <p> the volume plugin-<p>; plugin names carry no '-', so the one pair
// that meets is a storage named "plugin" and a plugin named "vol".
func pluginVolumeCollisions(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) map[string]bool {
	if agent.Spec.Deployment == nil || len(pv.byVolume) == 0 {
		return nil
	}
	var names map[string]bool
	add := func(name string) {
		if _, ok := pv.byVolume[name]; ok {
			if names == nil {
				names = map[string]bool{}
			}
			names[name] = true
		}
	}
	for _, list := range [][]corev1.Volume{agent.Spec.Deployment.ExtraVolumes, agent.Spec.Deployment.SidecarVolumes} {
		for _, v := range list {
			add(v.Name)
		}
	}
	for _, st := range renderedStorages(agent) {
		add(StorageVolumeName(st.Name))
	}
	return names
}

// podStorages is renderedStorages without the storages whose volume an
// attached plugin's volume carries. The plugin keeps the name: the storage
// renders no volume and no mount. Its claim is still created, by
// buildCustomPVCs from renderedStorages, so the data on it stays and comes
// back when the plugin is detached or the storage renamed.
func podStorages(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) []agentv1alpha1.StorageSpec {
	kept := renderedStorages(agent)
	if len(pv.byVolume) == 0 {
		return kept
	}
	return stripMatching(kept, func(st agentv1alpha1.StorageSpec) bool {
		_, ok := pv.byVolume[StorageVolumeName(st.Name)]
		return ok
	})
}

// pluginVolumeStatusUnknown reports whether VolumesDropped cannot be decided
// without the plugin list: the caller has none, and the spec carries a volume
// a plugin's could collide with. The writers then leave the condition as it
// stands rather than clear an entry for a drop that may still be happening.
// Without such a volume the plugin part is empty whatever is attached. While
// it holds, the whole condition is left alone, its other parts included;
// Reconcile sets the list before any pass that renders, so only a writer
// called outside Reconcile meets it.
func pluginVolumeStatusUnknown(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) bool {
	if pv.known || agent.Spec.Deployment == nil {
		return false
	}
	pluginShaped := func(name string) bool {
		stem, ok := strings.CutPrefix(name, pluginVolumeNamePrefix)
		return ok && isValidPluginName(stem)
	}
	for _, list := range [][]corev1.Volume{agent.Spec.Deployment.ExtraVolumes, agent.Spec.Deployment.SidecarVolumes} {
		for _, v := range list {
			if pluginShaped(v.Name) {
				return true
			}
		}
	}
	for _, st := range renderedStorages(agent) {
		if pluginShaped(StorageVolumeName(st.Name)) {
			return true
		}
	}
	return false
}

// pluginVolumeDroppedEntries names, field and index, each entry the render
// drops for a plugin volume: the volume on either list, then each mount of it
// on extraVolumeMounts, an init container or a sidecar. The same predicate as
// the render's strip, read back against the spec.
func pluginVolumeDroppedEntries(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) []string {
	collide := pluginVolumeCollisions(agent, pv)
	if len(collide) == 0 {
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
			if collide[v.Name] {
				entries = append(entries, fmt.Sprintf(pluginVolumeDroppedEntryFormat, list.field, i, v.Name, pv.byVolume[v.Name]))
			}
		}
	}
	for i, st := range agent.Spec.Deployment.Storages {
		if vol := StorageVolumeName(st.Name); collide[vol] && !StorageDropped(agent, st.Name) && !managedClaimStorage(agent, st) {
			entries = append(entries, fmt.Sprintf(pluginStorageDroppedEntryFormat, storagesField, i, st.Name, vol, pv.byVolume[vol]))
		}
	}
	for i, m := range agent.Spec.Deployment.ExtraVolumeMounts {
		if collide[m.Name] {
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
				if collide[m.Name] {
					entries = append(entries, fmt.Sprintf(watcherContainerMountDroppedEntryFormat, list.field, ci, mi, m.Name))
				}
			}
		}
	}
	return entries
}
