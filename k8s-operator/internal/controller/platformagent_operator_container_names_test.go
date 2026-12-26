package controller

import (
	"context"
	"fmt"
	"slices"
	"sort"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// operatorStagingPodSpec is a pod spec carrying the staging init container
// the operator renders for each plugin, which detectPluginFailures reads a
// staging status against.
func operatorStagingPodSpec(plugins ...*agentv1alpha1.AgentPlugin) corev1.PodSpec {
	var spec corev1.PodSpec
	for _, p := range plugins {
		spec.InitContainers = append(spec.InitContainers, buildPluginStagingInitContainer("/opt/data", p, false))
	}
	return spec
}

// podContainerNames is every container name in a pod spec, init containers
// first.
func podContainerNames(spec corev1.PodSpec) []string {
	var names []string
	for _, c := range spec.InitContainers {
		names = append(names, c.Name)
	}
	for _, c := range spec.Containers {
		names = append(names, c.Name)
	}
	return names
}

// assertNoDuplicateContainerName fails on two containers of one name in a
// pod spec, which the API server refuses.
func assertNoDuplicateContainerName(t *testing.T, spec corev1.PodSpec) {
	t.Helper()
	seen := map[string]bool{}
	for _, n := range podContainerNames(spec) {
		if seen[n] {
			t.Errorf("the pod has two containers named %q", n)
		}
		seen[n] = true
	}
}

// Every container the operator renders into the agent Pod is either on
// operatorContainerNames or an attached plugin's staging container, in every
// chat shape, with and without image volumes; and every listed name is
// rendered in each, so the list neither misses nor keeps a stale name.
//
// The stager is the one conditional name here: rendered only when plugins
// are staged and the operator knows its own image digest, so it is checked
// in the staged render with the stager and must be absent from the others.
func TestEveryOperatorContainerNameIsListed(t *testing.T) {
	for shape, tc := range scheduleDestinationsAgents() {
		for _, c := range []struct {
			iv     bool
			stager string
		}{{true, ""}, {false, ""}, {false, testStagerImage}} {
			iv := c.iv
			plugin := pluginVolumeTestPlugin("x", tc.agent.Name)
			spec := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{imageVolumeSupported: iv, stagerImage: c.stager}).Spec
			rendered := podContainerNames(spec)
			if got, want := slices.Contains(rendered, profilepod.StagerName), c.stager != ""; got != want {
				t.Errorf("%s (image volumes %v, stager %q): the stager is rendered = %v, want %v", shape, iv, c.stager, got, want)
			}
			for _, n := range rendered {
				if slices.Contains(operatorContainerNames, n) {
					continue
				}
				if !iv && n == buildPluginStagingContainerName(plugin.Name) {
					continue
				}
				t.Errorf("%s (image volumes %v): the operator renders container %q, and operatorContainerNames does not list it", shape, iv, n)
			}
			for _, n := range operatorContainerNames {
				if n == profilepod.StagerName {
					continue
				}
				if !slices.Contains(rendered, n) {
					t.Errorf("%s (image volumes %v): operatorContainerNames lists %q, and the pod has no such container", shape, iv, n)
				}
			}
		}
	}
}

// operatorNamedContainersAgent declares, on both lists, a container under
// each kind of operator name and one under a free name. The sidecar under
// platform-agent sets BRIDGE_CONCURRENCY, so it would read as a declared
// bridge if it counted.
func operatorNamedContainersAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		InitContainers: []corev1.Container{
			{Name: "keep-init", Image: "cr/keep-init"},
			{Name: fluentBitContainerName, Image: "cr/fluent-bit"},
			{Name: shellSandboxClientKeyContainerName, Image: "cr/ssh-key"},
			{Name: a2aBridgeContainerName, Image: "cr/bridge-init"},
			{Name: "stage-x", Image: "cr/stage-x"},
		},
		Sidecars: []corev1.Container{
			{Name: "keep-side", Image: "cr/keep-side"},
			{Name: a2aAgentContainerName, Image: "cr/agent", Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}},
			{Name: agentAPIAuthContainerName, Image: "cr/auth"},
		},
	}
	return agent
}

// A CR container under a fixed operator name, on either list, is left out
// of the render, and the operator's keeps the name. One under a free name
// stays. A sidecar left out is no declared bridge, so the operator renders
// its own.
func TestACRContainerUnderAnOperatorNameIsLeftOut(t *testing.T) {
	agent := operatorNamedContainersAgent()
	spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
	assertNoDuplicateContainerName(t, spec)
	for _, c := range append(slices.Clone(spec.InitContainers), spec.Containers...) {
		if strings.HasPrefix(c.Image, "cr/") && c.Image != "cr/keep-init" && c.Image != "cr/keep-side" && c.Image != "cr/stage-x" {
			t.Errorf("the pod carries the CR's %q (%s)", c.Name, c.Image)
		}
	}
	names := podContainerNames(spec)
	for _, want := range []string{"keep-init", "keep-side", "stage-x", a2aBridgeContainerName} {
		if !slices.Contains(names, want) {
			t.Errorf("the pod has no container %q; it has %v", want, names)
		}
	}
	if a2aBridgeDeclared(agent) {
		t.Error("a sidecar left out under an operator name counts as the declared bridge")
	}
	for _, c := range a2aBridgeSidecarsWhen(agent, false) {
		if c.Name == a2aAgentContainerName {
			t.Error("a sidecar left out under an operator name is among the bridge sidecars the TASKS budget reads")
		}
	}
	agent.Spec.Deployment.Sidecars[1].EnvFrom = []corev1.EnvFromSource{{ConfigMapRef: &corev1.ConfigMapEnvSource{LocalObjectReference: corev1.LocalObjectReference{Name: "cm"}}}}
	agent.Spec.Deployment.Sidecars[1].Env = nil
	if a2aBridgeEnvFromUnread(agent) {
		t.Error("a sidecar left out under an operator name is read for an unread envFrom")
	}
}

// A bridge sidecar under a staging name the render drops leaves the Pod with
// no bridge, since the bridge readers have no plugin list; the entry says so.
func TestABridgeUnderAStagingNameIsNamedAsTheBridge(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{
		{Name: "stage-x", Image: "cr/bridge", Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}},
	}}
	ps := attachedPluginStaging([]*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}, false, "")
	got := containersDroppedEntries(agent, ps)
	want := []string{`spec.deployment.sidecars[0] "stage-x" (the staging init container of AgentPlugin "x"; it is the declared bridge, so the agent Pod runs without a bridge)`}
	if !slices.Equal(got, want) {
		t.Errorf("entries = %q, want %q", got, want)
	}
}

// A CR container under the stager's name is left out, and reported, only
// where the render puts the operator's stager in the Pod: plugins staged and
// the stager's image known. On a cluster with image volumes, with no plugin
// attached, or with no stager image, the CR's container stays and nothing
// is reported.
func TestACRContainerUnderTheStagersNameIsLeftOutOnlyWhereTheStagerRenders(t *testing.T) {
	for _, sidecar := range []bool{false, true} {
		agent := a2aTestAgent()
		cr := corev1.Container{Name: profilepod.StagerName, Image: "cr/stager"}
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
		field := "initContainers"
		if sidecar {
			agent.Spec.Deployment.Sidecars = []corev1.Container{cr}
			field = "sidecars"
		} else {
			agent.Spec.Deployment.InitContainers = []corev1.Container{cr}
		}
		plugins := []*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}
		for name, tc := range map[string]struct {
			plugins []*agentv1alpha1.AgentPlugin
			iv      bool
			stager  string
			dropped bool
		}{
			"staged with the stager": {plugins, false, testStagerImage, true},
			"image volumes":          {plugins, true, testStagerImage, false},
			"no plugin attached":     {nil, false, testStagerImage, false},
			"no stager image":        {plugins, false, "", false},
		} {
			spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", tc.plugins, renderOptions{imageVolumeSupported: tc.iv, stagerImage: tc.stager}).Spec
			assertNoDuplicateContainerName(t, spec)
			kept := slices.ContainsFunc(append(slices.Clone(spec.InitContainers), spec.Containers...), func(c corev1.Container) bool { return c.Image == "cr/stager" })
			if kept == tc.dropped {
				t.Errorf("%s, %s: the pod carries the CR's %q = %v, want %v", field, name, profilepod.StagerName, kept, !tc.dropped)
			}
			got := containersDroppedEntries(agent, attachedPluginStaging(tc.plugins, tc.iv, tc.stager))
			var want []string
			if tc.dropped {
				want = []string{fmt.Sprintf(`spec.deployment.%s[0] %q`, field, profilepod.StagerName)}
			}
			if !slices.Equal(got, want) {
				t.Errorf("%s, %s: entries = %q, want %q", field, name, got, want)
			}
		}
	}
}

// A bridge sidecar under the stager's name, where the stager renders, leaves
// the Pod with no bridge, as one under a staging name does; the entry says so.
func TestABridgeUnderTheStagersNameIsNamedAsTheBridge(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{
		{Name: profilepod.StagerName, Image: "cr/bridge", Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}},
	}}
	ps := attachedPluginStaging([]*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}, false, testStagerImage)
	got := containersDroppedEntries(agent, ps)
	want := []string{`spec.deployment.sidecars[0] "kube-agents-stager" (the operator's plugin stager; it is the declared bridge, so the agent Pod runs without a bridge)`}
	if !slices.Equal(got, want) {
		t.Errorf("entries = %q, want %q", got, want)
	}
}

// A sidecar named hermes-bridge is the declared bridge: kept, and the
// operator renders none beside it.
func TestADeclaredBridgeSidecarIsKept(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Sidecars: []corev1.Container{{Name: a2aBridgeContainerName, Image: "cr/bridge"}},
	}
	if OperatorContainerNameReserved(a2aBridgeContainerName, true) {
		t.Error("a hermes-bridge sidecar is reserved")
	}
	if !OperatorContainerNameReserved(a2aBridgeContainerName, false) {
		t.Error("a hermes-bridge init container is not reserved")
	}
	spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
	assertNoDuplicateContainerName(t, spec)
	found := false
	for _, c := range spec.Containers {
		if c.Name == a2aBridgeContainerName {
			found = c.Image == "cr/bridge"
		}
	}
	if !found {
		t.Error("the pod's hermes-bridge is not the declared one")
	}
	if msg := containersDroppedMessage(agent, noPluginStaging); msg != "" {
		t.Errorf("a declared bridge is reported: %s", msg)
	}
}

// A CR container under an attached plugin's staging name is left out only
// where the operator stages that plugin: image volumes unsupported, plugin
// attached. Elsewhere it renders and nothing is reported.
func TestAStagingNameIsLeftOutOnlyWhereThePluginIsStaged(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		InitContainers: []corev1.Container{{Name: "stage-x", Image: "cr/stage-x"}},
		Sidecars:       []corev1.Container{{Name: "stage-y", Image: "cr/stage-y"}},
	}
	x := pluginVolumeTestPlugin("x", agent.Name)
	y := pluginVolumeTestPlugin("y", agent.Name)
	plugins := []*agentv1alpha1.AgentPlugin{x, y}

	spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: false}).Spec
	assertNoDuplicateContainerName(t, spec)
	for _, c := range append(slices.Clone(spec.InitContainers), spec.Containers...) {
		if strings.HasPrefix(c.Image, "cr/") {
			t.Errorf("staged: the pod carries the CR's %q", c.Name)
		}
	}
	entries := containersDroppedEntries(agent, attachedPluginStaging(plugins, false, ""))
	want := []string{
		`spec.deployment.initContainers[0] "stage-x" (the staging init container of AgentPlugin "x")`,
		`spec.deployment.sidecars[0] "stage-y" (the staging init container of AgentPlugin "y")`,
	}
	if !slices.Equal(entries, want) {
		t.Errorf("entries = %q, want %q", entries, want)
	}

	for name, tc := range map[string]struct {
		plugins []*agentv1alpha1.AgentPlugin
		iv      bool
	}{
		"image volumes": {plugins, true},
		"no plugin":     {nil, false},
	} {
		spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", tc.plugins, renderOptions{imageVolumeSupported: tc.iv}).Spec
		assertNoDuplicateContainerName(t, spec)
		names := podContainerNames(spec)
		if !slices.Contains(names, "stage-x") || !slices.Contains(names, "stage-y") {
			t.Errorf("%s: the CR's stage-x and stage-y should render; the pod has %v", name, names)
		}
		if msg := containersDroppedMessage(agent, attachedPluginStaging(tc.plugins, tc.iv, "")); msg != "" {
			t.Errorf("%s: reported %s", name, msg)
		}
	}

	// An invalid plugin is not staged, so its staging name is not taken.
	bad := pluginVolumeTestPlugin("Bad", agent.Name)
	if _, ok := attachedPluginStaging([]*agentv1alpha1.AgentPlugin{bad}, false, "").byContainer[buildPluginStagingContainerName(bad.Name)]; ok {
		t.Error("an invalid plugin's staging name is in the set")
	}
}

// The entries name every left-out container by field and index, in spec
// order, and the condition carries them under its reason.
func TestContainersDroppedNamesEveryLeftOutEntry(t *testing.T) {
	agent := operatorNamedContainersAgent()
	ps := attachedPluginStaging([]*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}, false, "")
	got := containersDroppedEntries(agent, ps)
	want := []string{
		`spec.deployment.initContainers[1] "fluent-bit"`,
		`spec.deployment.initContainers[2] "sandbox-ssh-key"`,
		`spec.deployment.initContainers[3] "hermes-bridge"`,
		`spec.deployment.initContainers[4] "stage-x" (the staging init container of AgentPlugin "x")`,
		`spec.deployment.sidecars[1] "platform-agent"`,
		`spec.deployment.sidecars[2] "agent-api-auth"`,
	}
	if !slices.Equal(got, want) {
		t.Errorf("entries = %q,\nwant %q", got, want)
	}
	msg := containersDroppedMessage(agent, ps)
	now := metav1.Now()
	setContainersDroppedCondition(agent, msg, now, ps)
	c := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType)
	if c == nil || c.Status != metav1.ConditionTrue || c.Reason != containersDroppedReason || c.Message != msg {
		t.Fatalf("ContainersDropped = %+v, want True/%s with %q", c, containersDroppedReason, msg)
	}
	if !containersDroppedConditionCurrent(agent, msg, ps) {
		t.Error("the condition just written is not current")
	}
	agent.Spec.Deployment = nil
	if containersDroppedConditionCurrent(agent, "", noPluginStaging) {
		t.Error("a condition to be cleared reads as current")
	}
	setContainersDroppedCondition(agent, "", now, noPluginStaging)
	if c := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType); c != nil {
		t.Errorf("the condition was not cleared: %+v", c)
	}
}

// Without the plugin list or the image-volume answer, the staging part
// cannot be decided: with a stage-shaped container the writers leave the
// condition as it stands, and without one they decide on the fixed names.
func TestAnUnknownStagingSetLeavesContainersDroppedAlone(t *testing.T) {
	plugin := pluginVolumeTestPlugin("x", "a")
	for name, ctx := range map[string]context.Context{
		"nothing":            context.Background(),
		"plugins only":       withAttachedPlugins(context.Background(), []*agentv1alpha1.AgentPlugin{plugin}),
		"image volumes only": withImageVolumeSupport(context.Background(), false),
	} {
		if ps := attachedPluginStagingFrom(ctx); ps.known {
			t.Errorf("%s: the staging set reads as known", name)
		}
	}
	ps := attachedPluginStagingFrom(withImageVolumeSupport(withAttachedPlugins(context.Background(), []*agentv1alpha1.AgentPlugin{plugin}), false))
	if !ps.known || ps.byContainer["stage-x"] != "x" {
		t.Errorf("with both on the context, staging = %+v, want stage-x for x", ps)
	}

	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{{Name: "stage-x", Image: "cr/x"}}}
	stale := metav1.Condition{Type: containersDroppedConditionType, Status: metav1.ConditionTrue, Reason: containersDroppedReason, Message: "stale"}
	agent.Status.Conditions = []metav1.Condition{stale}
	if !containersDroppedConditionCurrent(agent, "", pluginStaging{}) {
		t.Error("unknown staging set with a stage-shaped container: the condition does not read as current")
	}
	setContainersDroppedCondition(agent, "", metav1.Now(), pluginStaging{})
	if c := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType); c == nil || c.Message != "stale" {
		t.Errorf("unknown staging set: the writer touched the condition: %+v", c)
	}

	agent.Spec.Deployment.InitContainers[0].Name = "free"
	if containersDroppedConditionCurrent(agent, "", pluginStaging{}) {
		t.Error("with no stage-shaped container, an unknown set still leaves a stale condition current")
	}
}

// Reconcile resolves the image-volume answer once and carries it, and the
// status it writes names the staging-name entry the render left out.
func TestReconcileReportsTheContainerItDropped(t *testing.T) {
	agent := sizedAgent("")
	agent.Annotations = map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "false"}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		InitContainers: []corev1.Container{{Name: "stage-x", Image: "cr/stage-x"}, {Name: fluentBitContainerName, Image: "cr/fluent-bit"}},
	}
	r, cl := sizeFixture(t, agent, pluginVolumeTestPlugin("x", agent.Name))
	got := reconcileOnce(t, r, cl, agent)

	dep := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + "-gateway"}, dep); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	assertNoDuplicateContainerName(t, dep.Spec.Template.Spec)
	cond := meta.FindStatusCondition(got.Status.Conditions, containersDroppedConditionType)
	want := containersDroppedMessage(agent, attachedPluginStaging([]*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("x", agent.Name)}, false, ""))
	if cond == nil || cond.Reason != containersDroppedReason || cond.Message != want ||
		!strings.Contains(cond.Message, `"stage-x" (the staging init container of AgentPlugin "x")`) {
		t.Errorf("ContainersDropped = %+v, want %q", cond, want)
	}
}

// The Degraded writer reports the entry on a pass that rendered, and leaves
// the condition alone without the staging set.
func TestTheDegradedWriterReportsTheContainerEntry(t *testing.T) {
	agent := sizedAgent("")
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{{Name: "stage-x", Image: "cr/stage-x"}}}
	plugin := pluginVolumeTestPlugin("x", agent.Name)
	r, _ := sizeFixture(t, agent, plugin)

	if err := r.updateStatusDegraded(context.Background(), agent, reasonShellSandboxKeysMissing, "the sandbox keypair Secret is missing", workloadRendered); err != nil {
		t.Fatalf("updateStatusDegraded without a set: %v", err)
	}
	if c := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType); c != nil {
		t.Errorf("with no staging set on the context, the writer wrote %+v", c)
	}

	ctx := withImageVolumeSupport(withAttachedPlugins(context.Background(), []*agentv1alpha1.AgentPlugin{plugin}), false)
	if err := r.updateStatusDegraded(ctx, agent, reasonShellSandboxKeysMissing, "the sandbox keypair Secret is missing", workloadRendered); err != nil {
		t.Fatalf("updateStatusDegraded: %v", err)
	}
	c := meta.FindStatusCondition(agent.Status.Conditions, containersDroppedConditionType)
	if c == nil || c.Reason != containersDroppedReason || !strings.Contains(c.Message, `"stage-x" (the staging init container of AgentPlugin "x")`) {
		t.Errorf("ContainersDropped = %+v, want the stage-x entry", c)
	}
}

// A failing CR init container under a plugin's staging name is not the
// plugin's: the scan reads only the staging container the operator rendered.
func TestAPluginFailureIsReadOnlyFromItsOwnStagingContainer(t *testing.T) {
	agent := podReadAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "demo", Namespace: agent.Namespace},
		Spec:       agentv1alpha1.AgentPluginSpec{Image: "example.com/demo:v1"},
	}
	pinned := buildPluginStagingInitContainer("/opt/data", plugin, false)
	pinned.Image = "mirror.example.com/demo@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	failing := []corev1.ContainerStatus{{
		Name:  buildPluginStagingContainerName(plugin.Name),
		State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff"}},
	}}
	for name, tc := range map[string]struct {
		container corev1.Container
		want      bool
	}{
		"operator's":                          {buildPluginStagingInitContainer("/opt/data", plugin, false), true},
		"CR's":                                {corev1.Container{Name: buildPluginStagingContainerName(plugin.Name), Image: "cr/other"}, false},
		"CR's, plugin image, no plugin mount": {corev1.Container{Name: buildPluginStagingContainerName(plugin.Name), Image: plugin.Spec.Image}, false},
		"CR's, plugin image and mount, own command": {corev1.Container{
			Name: buildPluginStagingContainerName(plugin.Name), Image: plugin.Spec.Image, Command: []string{"/bin/sh", "-c", "exit 1"},
			VolumeMounts: []corev1.VolumeMount{{Name: buildPluginVolumeName(plugin.Name), MountPath: "/x"}},
		}, false},
		"operator's, image pinned by an admission policy": {pinned, true},
		"CR's, staging command over another volume": {corev1.Container{
			Name: buildPluginStagingContainerName(plugin.Name), Image: plugin.Spec.Image, Command: []string{"/bin/sh", "-c", "mkdir -p /x && true"},
			VolumeMounts: []corev1.VolumeMount{{Name: "cr-scratch", MountPath: "/x"}},
		}, false},
	} {
		pod := gatewayPodWaiting(agent, platformAgentContainerName, reasonPodInitializing)
		pod.Spec.InitContainers = []corev1.Container{tc.container}
		pod.Status.InitContainerStatuses = failing
		r, _ := podReadRig(t, agent, pod)
		failures, err := r.detectPluginFailures(context.Background(), agent, []*agentv1alpha1.AgentPlugin{plugin})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if _, got := failures[plugin.Name]; got != tc.want {
			t.Errorf("%s: plugin failure reported = %v, want %v", name, got, tc.want)
		}
	}
}

// No name is listed twice.
func TestOperatorContainerNamesHaveNoRepeat(t *testing.T) {
	names := slices.Clone(operatorContainerNames)
	sort.Strings(names)
	if len(slices.Compact(names)) != len(operatorContainerNames) {
		t.Errorf("operatorContainerNames repeats a name: %v", operatorContainerNames)
	}
}

// An entry under a conditional operator name is left out only where the
// operator renders that container: the dashboard while enabled, and the
// bridge only when no sidecar is the declared one. Elsewhere it reconciled,
// and it still renders, with nothing reported.
func TestAConditionalOperatorNameIsLeftOutOnlyWhereItRenders(t *testing.T) {
	off := false
	agent := a2aTestAgent()
	if agent.Spec.Harness == nil {
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	}
	if agent.Spec.Harness.Hermes == nil {
		agent.Spec.Harness.Hermes = &agentv1alpha1.HermesSpec{}
	}
	agent.Spec.Harness.Hermes.DashboardEnabled = &off
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		InitContainers: []corev1.Container{{Name: a2aBridgeContainerName, Image: "cr/bridge-init"}},
		Sidecars: []corev1.Container{
			{Name: dashboardContainerName, Image: "cr/dashboard"},
			{Name: "my-bridge", Image: "cr/bridge", Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}},
		},
	}
	spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
	assertNoDuplicateContainerName(t, spec)
	images := map[string]string{}
	for _, c := range append(slices.Clone(spec.InitContainers), spec.Containers...) {
		images[c.Name] = c.Image
	}
	if images[dashboardContainerName] != "cr/dashboard" {
		t.Errorf("dashboard off: the CR's %s should render; got image %q", dashboardContainerName, images[dashboardContainerName])
	}
	if images[a2aBridgeContainerName] != "cr/bridge-init" {
		t.Errorf("bridge declared: the CR's %s init container should render; got image %q", a2aBridgeContainerName, images[a2aBridgeContainerName])
	}
	if msg := containersDroppedMessage(agent, noPluginStaging); msg != "" {
		t.Errorf("reported entries that render: %s", msg)
	}

	on := true
	agent.Spec.Harness.Hermes.DashboardEnabled = &on
	agent.Spec.Deployment.Sidecars = agent.Spec.Deployment.Sidecars[:1]
	want := []string{
		`spec.deployment.initContainers[0] "hermes-bridge"`,
		`spec.deployment.sidecars[0] "platform-agent-dashboard"`,
	}
	if got := containersDroppedEntries(agent, noPluginStaging); !slices.Equal(got, want) {
		t.Errorf("dashboard on, no declared bridge: entries = %q, want %q", got, want)
	}
	spec = buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
	assertNoDuplicateContainerName(t, spec)
}
