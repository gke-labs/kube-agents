package controller

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func pluginVolumeTestPlugin(name, agentName string) *agentv1alpha1.AgentPlugin {
	return &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: agentName, Image: "example.com/plugins/" + name + ":1"},
	}
}

func configMapVolume(name string) corev1.Volume {
	return corev1.Volume{Name: name, VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
		LocalObjectReference: corev1.LocalObjectReference{Name: "cr-" + name},
	}}}
}

// pluginVolumeTestAgent carries a CR volume under plugin x's volume name on
// extraVolumes and plugin y's on sidecarVolumes, each mounted by the CR, a
// plugin-shaped volume no plugin is attached for, and a plain one.
func pluginVolumeTestAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes:      []corev1.Volume{configMapVolume("keep"), configMapVolume("plugin-x"), configMapVolume("plugin-free")},
		SidecarVolumes:    []corev1.Volume{configMapVolume("plugin-y")},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "plugin-x", MountPath: "/cr/x"}, {Name: "keep", MountPath: "/cr/keep"}, {Name: "plugin-free", MountPath: "/cr/free"}},
		InitContainers:    []corev1.Container{{Name: "cr-init", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "plugin-x", MountPath: "/cr/x"}}}},
		Sidecars:          []corev1.Container{{Name: "cr-side", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "plugin-y", MountPath: "/cr/y"}, {Name: "keep", MountPath: "/cr/keep"}}}},
	}
	return agent
}

func pluginVolumeTestPlugins(agent *agentv1alpha1.PlatformAgent) []*agentv1alpha1.AgentPlugin {
	return []*agentv1alpha1.AgentPlugin{
		pluginVolumeTestPlugin("x", agent.Name),
		pluginVolumeTestPlugin("y", agent.Name),
		pluginVolumeTestPlugin("z", agent.Name),
	}
}

func mountPaths(c *corev1.Container) map[string]string {
	paths := map[string]string{}
	for _, m := range c.VolumeMounts {
		paths[m.MountPath] = m.Name
	}
	return paths
}

// No operator volume of the agent Pod carries a plugin volume's name, in any
// chat shape, so a plugin volume can collide only with a CR entry.
func TestNoOperatorVolumeIsNamedLikeAPluginVolume(t *testing.T) {
	for shape, tc := range scheduleDestinationsAgents() {
		for _, v := range renderGatewayPod(tc.agent).Volumes {
			if strings.HasPrefix(v.Name, pluginVolumeNamePrefix) {
				t.Errorf("%s: the operator renders %q, which an AgentPlugin's volume can be named", shape, v.Name)
			}
		}
	}
}

// The plugin keeps its volume name: the render drops the CR entry under it and
// every CR mount naming it, and renders the rest, with the plugin, as before.
func TestThePluginKeepsItsVolumeAndTheCREntryIsDropped(t *testing.T) {
	for _, imageVolumes := range []bool{true, false} {
		agent := pluginVolumeTestAgent()
		plugins := pluginVolumeTestPlugins(agent)
		pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: imageVolumes}).Spec

		count := map[string]int{}
		byName := map[string]corev1.Volume{}
		for _, v := range pod.Volumes {
			count[v.Name]++
			byName[v.Name] = v
		}
		for name, n := range count {
			if n > 1 {
				t.Errorf("imageVolumes=%v: the Pod has %d volumes named %q", imageVolumes, n, name)
			}
		}
		for _, p := range []string{"plugin-x", "plugin-y", "plugin-z"} {
			v, ok := byName[p]
			if !ok || v.ConfigMap != nil || (v.Image == nil) != !imageVolumes || (v.EmptyDir == nil) != imageVolumes {
				t.Errorf("imageVolumes=%v: %q is not the plugin's volume: %+v", imageVolumes, p, v)
			}
		}
		for _, kept := range []string{"keep", "plugin-free"} {
			if v, ok := byName[kept]; !ok || v.ConfigMap == nil {
				t.Errorf("imageVolumes=%v: the CR volume %q is missing", imageVolumes, kept)
			}
		}

		agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
		if agentContainer == nil {
			t.Fatal("the platform-agent container is not in the pod")
		}
		paths := mountPaths(agentContainer)
		if _, ok := paths["/cr/x"]; ok {
			t.Errorf("imageVolumes=%v: platform-agent keeps the CR mount of plugin-x", imageVolumes)
		}
		if paths["/cr/keep"] != "keep" || paths["/cr/free"] != "plugin-free" {
			t.Errorf("imageVolumes=%v: platform-agent lost a kept CR mount: %v", imageVolumes, paths)
		}
		for _, p := range []string{"plugin-x", "plugin-y", "plugin-z"} {
			if !slices.ContainsFunc(agentContainer.VolumeMounts, func(m corev1.VolumeMount) bool { return m.Name == p }) {
				t.Errorf("imageVolumes=%v: platform-agent lost the plugin's own mount of %q", imageVolumes, p)
			}
		}
		side := gatewayTestContainer(pod.Containers, "cr-side")
		if side == nil {
			side = gatewayTestContainer(pod.InitContainers, "cr-side")
		}
		if side == nil {
			t.Fatal("the CR sidecar is not in the pod")
		}
		if sp := mountPaths(side); sp["/cr/keep"] != "keep" || sp["/cr/y"] != "" {
			t.Errorf("imageVolumes=%v: the CR sidecar mounts = %v, want keep only", imageVolumes, sp)
		}
		init := gatewayTestContainer(pod.InitContainers, "cr-init")
		if init == nil {
			t.Fatal("the CR init container is not in the pod")
		}
		if len(init.VolumeMounts) != 0 {
			t.Errorf("imageVolumes=%v: the CR init container keeps %v", imageVolumes, init.VolumeMounts)
		}
	}

	// With no plugin attached the CR's own plugin-x renders as before.
	agent := pluginVolumeTestAgent()
	pod := renderGatewayPod(agent)
	if i := slices.IndexFunc(pod.Volumes, func(v corev1.Volume) bool { return v.Name == "plugin-x" }); i < 0 || pod.Volumes[i].ConfigMap == nil {
		t.Error("with no plugin attached, the CR's plugin-x volume is not rendered")
	}
}

// VolumesDropped names each dropped entry, under PluginVolumeEntryDropped when
// they are all it drops; an operator-volume entry takes the reason.
func TestVolumesDroppedNamesThePluginVolumeEntries(t *testing.T) {
	agent := pluginVolumeTestAgent()
	pv := attachedPluginVolumes(pluginVolumeTestPlugins(agent))
	want := []string{
		`spec.deployment.extraVolumes[1] "plugin-x" (volume of AgentPlugin "x")`,
		`spec.deployment.sidecarVolumes[0] "plugin-y" (volume of AgentPlugin "y")`,
		`spec.deployment.extraVolumeMounts[0] "plugin-x"`,
		`spec.deployment.initContainers[0].volumeMounts[0] "plugin-x"`,
		`spec.deployment.sidecars[0].volumeMounts[0] "plugin-y"`,
	}
	if got := pluginVolumeDroppedEntries(agent, pv); !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, pv); r != pluginVolumeDroppedReason {
		t.Errorf("reason = %q, want %q", r, pluginVolumeDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv)
	for _, e := range want {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}
	if msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes); msg != "" {
		t.Errorf("with no plugin attached, the message is %q", msg)
	}

	agent.Spec.Deployment.ExtraVolumes = append(agent.Spec.Deployment.ExtraVolumes, corev1.Volume{Name: tmpScratchVolumeName})
	if r := volumesDroppedReason(agent, pv); r != gatewayVolumeDroppedReason {
		t.Errorf("with an operator-volume entry too, reason = %q, want %q", r, gatewayVolumeDroppedReason)
	}
}

// A writer with no plugin list leaves VolumesDropped as it stands when the
// spec has a volume a plugin's could collide with, and a known empty list
// clears it. Without such a volume, no list is needed to decide.
func TestAnUnknownPluginListLeavesVolumesDroppedAlone(t *testing.T) {
	agent := pluginVolumeTestAgent()
	pv := attachedPluginVolumes(pluginVolumeTestPlugins(agent))
	now := metav1.Now()
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv)
	setHostPathDroppedCondition(agent, msg, now, pv)
	before := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType)
	if before == nil || before.Reason != pluginVolumeDroppedReason || before.Message != msg {
		t.Fatalf("condition with the plugins known = %+v", before)
	}

	unknown := pluginVolumes{}
	unknownMsg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, unknown)
	if !hostPathDroppedConditionCurrent(agent, unknownMsg, unknown) {
		t.Error("with no plugin list, the standing condition is not current, so the writer would rewrite it")
	}
	setHostPathDroppedCondition(agent, unknownMsg, now, unknown)
	if after := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType); after == nil || *after != *before {
		t.Errorf("with no plugin list, the condition changed to %+v", after)
	}

	if hostPathDroppedConditionCurrent(agent, unknownMsg, noPluginVolumes) {
		t.Error("with no plugin attached, the plugin-volume condition reads current")
	}
	setHostPathDroppedCondition(agent, hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes), now, noPluginVolumes)
	if c := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType); c != nil {
		t.Errorf("with no plugin attached, the condition stays: %+v", c)
	}

	// No plugin-shaped volume: the unknown list decides like a known one.
	plain := a2aTestAgent()
	plain.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{configMapVolume("keep"), configMapVolume("plugin-Not_a_plugin")}}
	plain.Status.Conditions = []metav1.Condition{{Type: hostPathDroppedConditionType, Status: metav1.ConditionTrue, Reason: pluginVolumeDroppedReason, Message: "stale"}}
	if pluginVolumeStatusUnknown(plain, unknown) {
		t.Error("a spec with no plugin-shaped volume needs the plugin list")
	}
	setHostPathDroppedCondition(plain, hostPathDroppedMessage(plain, rolloutNotKnownIncomplete, unknown), now, unknown)
	if c := meta.FindStatusCondition(plain.Status.Conditions, hostPathDroppedConditionType); c != nil {
		t.Errorf("the stale condition stays on a spec that needs no plugin list: %+v", c)
	}
}

// One Reconcile: the plugin list resolveAgentPlugins returns reaches both the
// render and the status writers, so the Deployment drops the CR entry and the
// CR reports that same entry. A writer reading a different list, or none,
// would leave the condition out.
func TestReconcileReportsThePluginVolumeEntryItDropped(t *testing.T) {
	agent := sizedAgent("")
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{configMapVolume("plugin-x")}}
	r, cl := sizeFixture(t, agent, pluginVolumeTestPlugin("x", agent.Name))

	ctx := context.Background()
	if plugins, err := r.resolveAgentPlugins(ctx, agent); err != nil || len(plugins) != 1 {
		t.Fatalf("resolveAgentPlugins = %v, %v; want plugin x", plugins, err)
	}
	got := reconcileOnce(t, r, cl, agent)

	dep := &appsv1.Deployment{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + "-gateway"}, dep); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	n := 0
	for _, v := range dep.Spec.Template.Spec.Volumes {
		if v.Name == "plugin-x" {
			n++
			if v.ConfigMap != nil {
				t.Error("the Deployment carries the CR's plugin-x, not the plugin's")
			}
		}
	}
	if n != 1 {
		t.Errorf("the Deployment has %d volumes named plugin-x, want 1", n)
	}
	cond := meta.FindStatusCondition(got.Status.Conditions, hostPathDroppedConditionType)
	if cond == nil || cond.Reason != pluginVolumeDroppedReason ||
		!strings.Contains(cond.Message, `spec.deployment.extraVolumes[0] "plugin-x" (volume of AgentPlugin "x")`) {
		t.Errorf("VolumesDropped = %+v, want the plugin-x entry under %s", cond, pluginVolumeDroppedReason)
	}
}

// The context carries the list it was given, and a context without one reads
// as unknown, not as no plugin attached.
func TestTheAttachedPluginListOnTheContext(t *testing.T) {
	plugins := pluginVolumeTestPlugins(a2aTestAgent())
	ctx := withAttachedPlugins(context.Background(), plugins)
	got, ok := attachedPluginsFrom(ctx)
	if !ok || len(got) != len(plugins) || &got[0] != &plugins[0] {
		t.Errorf("the context does not carry the list it was given")
	}
	if pv := attachedPluginVolumesFrom(context.Background()); pv.known {
		t.Error("a context without a list reads as known")
	}
	if pv := attachedPluginVolumesFrom(withAttachedPlugins(context.Background(), nil)); !pv.known || len(pv.byVolume) != 0 {
		t.Errorf("an empty list reads as %+v, want known and empty", pv)
	}
}

// The plugin part has its own entry budget, so the message stays under the
// condition cap with every part at its widest: a hostPath flood and hundreds
// of plugin-volume entries beside it.
func TestThePluginPartKeepsTheMessageUnderTheConditionCap(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = hostPathFloodDeploymentSpec(floodedHostPathCount, floodedHostPathNameLen)
	var plugins []*agentv1alpha1.AgentPlugin
	for i := 0; i < 400; i++ {
		name := fmt.Sprintf("p%03d%s", i, strings.Repeat("a", 52))
		plugins = append(plugins, pluginVolumeTestPlugin(name, agent.Name))
		vol := buildPluginVolumeName(name)
		agent.Spec.Deployment.SidecarVolumes = append(agent.Spec.Deployment.SidecarVolumes, configMapVolume(vol))
		agent.Spec.Deployment.ExtraVolumeMounts = append(agent.Spec.Deployment.ExtraVolumeMounts, corev1.VolumeMount{Name: vol, MountPath: "/cr/" + name})
	}
	msg := hostPathDroppedMessage(agent, rolloutIncomplete, attachedPluginVolumes(plugins))
	if len(msg) > conditionMessageMaxLength {
		t.Errorf("message is %d characters, over the %d the CRD schema allows", len(msg), conditionMessageMaxLength)
	}
	if !strings.Contains(msg, `spec.deployment.sidecarVolumes[0] "plugin-p000`) {
		t.Errorf("message does not name the first plugin-volume entry")
	}
	if n := len(hostPathOverflowCountPattern.FindAllStringSubmatch(msg, -1)); n < 2 {
		t.Errorf("message counts the overflow of %d parts, want the hostPath and plugin parts both", n)
	}
	t.Logf("%d-character message", len(msg))
}

// A hostPath and a plugin-volume collision on one spec: both are left out of
// the render, the message names both, and HostPathVolumeDropped keeps the
// reason.
func TestAHostPathAndAPluginCollisionAreBothDropped(t *testing.T) {
	agent := pluginVolumeTestAgent()
	agent.Spec.Deployment.ExtraVolumes = append(agent.Spec.Deployment.ExtraVolumes, corev1.Volume{
		Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var/x"}},
	})
	plugins := pluginVolumeTestPlugins(agent)
	pv := attachedPluginVolumes(plugins)

	tmpl := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: true})
	for _, v := range tmpl.Spec.Volumes {
		if v.Name == "host" {
			t.Error("the Pod renders the hostPath volume")
		}
		if v.Name == "plugin-x" && v.ConfigMap != nil {
			t.Error("the Pod renders the CR's plugin-x")
		}
	}
	if r := volumesDroppedReason(agent, pv); r != hostPathDroppedReason {
		t.Errorf("reason = %q, want %q", r, hostPathDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv)
	for _, e := range []string{`"host"`, `spec.deployment.extraVolumes[1] "plugin-x" (volume of AgentPlugin "x")`} {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}
}

// A plugin the render leaves out (an invalid name, a built-in's name) has no
// volume in the Pod, so a CR volume under the name it would have had is kept
// and nothing is reported.
func TestAPluginTheRenderLeavesOutReportsNothing(t *testing.T) {
	agent := a2aTestAgent()
	builtin := strings.ReplaceAll(DefaultBuiltInPlugins[0], "_", "")
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{
		configMapVolume(buildPluginVolumeName(builtin)),
		configMapVolume(buildPluginVolumeName(strings.Repeat("a", 57))),
	}}
	plugins := []*agentv1alpha1.AgentPlugin{
		pluginVolumeTestPlugin(builtin, agent.Name),
		pluginVolumeTestPlugin(strings.Repeat("a", 57), agent.Name),
	}
	pv := attachedPluginVolumes(plugins)
	if got := pluginVolumeDroppedEntries(agent, pv); len(got) != 0 {
		t.Errorf("entries = %v, want none", got)
	}
	if msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv); msg != "" {
		t.Errorf("message = %q, want none", msg)
	}
	tmpl := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: true})
	for _, v := range agent.Spec.Deployment.ExtraVolumes {
		if !slices.ContainsFunc(tmpl.Spec.Volumes, func(p corev1.Volume) bool { return p.Name == v.Name && p.ConfigMap != nil }) {
			t.Errorf("the Pod lost the CR's %q", v.Name)
		}
	}
}

// The Degraded writer reads the plugin list off the pass's context, so a
// Degraded pass that rendered reports the plugin-volume entry the render
// dropped, and one with no list on its context leaves the condition alone.
func TestTheDegradedWriterReportsThePluginVolumeEntry(t *testing.T) {
	agent := sizedAgent("")
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{configMapVolume("plugin-x")}}
	plugin := pluginVolumeTestPlugin("x", agent.Name)
	r, _ := sizeFixture(t, agent, plugin)

	if err := r.updateStatusDegraded(context.Background(), agent, reasonShellSandboxKeysMissing, "the sandbox keypair Secret is missing", workloadRendered); err != nil {
		t.Fatalf("updateStatusDegraded without a list: %v", err)
	}
	if c := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType); c != nil {
		t.Errorf("with no list on the context, the writer wrote %+v", c)
	}

	ctx := withAttachedPlugins(context.Background(), []*agentv1alpha1.AgentPlugin{plugin})
	if err := r.updateStatusDegraded(ctx, agent, reasonShellSandboxKeysMissing, "the sandbox keypair Secret is missing", workloadRendered); err != nil {
		t.Fatalf("updateStatusDegraded: %v", err)
	}
	c := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType)
	if c == nil || c.Reason != pluginVolumeDroppedReason ||
		!strings.Contains(c.Message, `spec.deployment.extraVolumes[0] "plugin-x" (volume of AgentPlugin "x")`) {
		t.Errorf("VolumesDropped = %+v, want the plugin-x entry under %s", c, pluginVolumeDroppedReason)
	}
}

// StorageEntryDropped ranks above PluginVolumeEntryDropped, and the message
// names both parts.
func TestAStorageEntryTakesTheReasonFromAPluginEntry(t *testing.T) {
	agent := pluginVolumeTestAgent()
	agent.Spec.Deployment.Storages = []agentv1alpha1.StorageSpec{{Name: "my.cache", MountPath: "/s/dot"}}
	pv := attachedPluginVolumes(pluginVolumeTestPlugins(agent))
	if r := volumesDroppedReason(agent, pv); r != storageDroppedReason {
		t.Errorf("reason = %q, want %q", r, storageDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv)
	for _, e := range []string{`spec.deployment.storages[0] "my.cache"`, `spec.deployment.extraVolumes[1] "plugin-x" (volume of AgentPlugin "x")`} {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}
}

// ManagedClaimEntryDropped ranks above PluginVolumeEntryDropped. A CR volume
// under a plugin's volume name that also names a managed claim is left out
// once and reported under both.
func TestAManagedClaimEntryTakesTheReasonFromAPluginEntry(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{
		{Name: "plugin-x", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: "data-other-shell-0"}}},
	}}
	plugins := []*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}
	pv := attachedPluginVolumes(plugins)
	if r := volumesDroppedReason(agent, pv); r != managedClaimDroppedReason {
		t.Errorf("reason = %q, want %q", r, managedClaimDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, pv)
	for _, e := range []string{
		`spec.deployment.extraVolumes[0] "plugin-x" (claim "data-other-shell-0")`,
		`spec.deployment.extraVolumes[0] "plugin-x" (volume of AgentPlugin "x")`,
	} {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}
	pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: true}).Spec
	n := 0
	for _, v := range pod.Volumes {
		if v.Name == "plugin-x" {
			n++
			if v.PersistentVolumeClaim != nil {
				t.Error("the Pod renders the CR's plugin-x claim volume")
			}
		}
	}
	if n != 1 {
		t.Errorf("the Pod has %d volumes named plugin-x, want the plugin's alone", n)
	}
}
