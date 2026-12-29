package controller

import (
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// renderGatewayPod is the gateway pod the render builds for agent, with no
// plugins and default render options.
func renderGatewayPod(agent *agentv1alpha1.PlatformAgent) corev1.PodSpec {
	return buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{}).Spec
}

// testStagerImage is an operator image by digest, as SetStagerImage records it.
const testStagerImage = "registry.example/k8s-operator@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// renderStagedGatewayPod is the gateway pod staging one plugin with the
// stager, the shape that adds the stager's init container and volume.
func renderStagedGatewayPod(agent *agentv1alpha1.PlatformAgent) corev1.PodSpec {
	plugin := pluginVolumeTestPlugin("x", agent.Name)
	return buildPodTemplateSpec(agent, "h", "h", "h", "h", []*agentv1alpha1.AgentPlugin{plugin},
		renderOptions{imageVolumeSupported: false, stagerImage: testStagerImage}).Spec
}

// gatewayVolumeGuarded reports whether a CR volume under name is refused and
// stripped by one of the reservations the gateway pod has.
func gatewayVolumeGuarded(agent *agentv1alpha1.PlatformAgent, name string) bool {
	_, reserved := agentv1alpha1.ReservedVolumeNames[name]
	return reserved || name == agentv1alpha1.A2ANATSCAVolumeName || GatewayVolumeNameReserved(agent, name)
}

// Every volume the operator renders into the gateway pod has a reservation, so
// a CR volume under its name is refused and stripped rather than giving a pod
// with two volumes of one name, which the API server refuses (#8853). Rendered
// with and without a chat backend, since two names exist only under one. And
// the other way: every name the reservation lists is one the render emits, so
// the list cannot keep a name the pod has stopped using.
func TestEveryGatewayVolumeNameIsReserved(t *testing.T) {
	// One agent per chat shape the conditional names follow, so a volume
	// rendered under only one of them is still checked against the classifier.
	rendered := map[string]bool{}
	shapes := scheduleDestinationsAgents()
	// And the watchers' own bus token, which only the switch renders.
	triage := shapes["no chat"]
	triage.agent = triageWatchersTestAgent()
	shapes["triage watcher submit"] = triage
	for shape, tc := range shapes {
		for _, v := range slices.Concat(renderGatewayPod(tc.agent).Volumes, renderStagedGatewayPod(tc.agent).Volumes) {
			// A plugin's own volume has its own reservation (platformagent_plugin_volume_names.go).
			if strings.HasPrefix(v.Name, pluginVolumeNamePrefix) {
				continue
			}
			rendered[v.Name] = true
			if !gatewayVolumeGuarded(tc.agent, v.Name) {
				t.Errorf("%s: the gateway pod renders volume %q with no reservation: add it to platformagent_gateway_volume_names.go", shape, v.Name)
			}
		}
		for _, name := range []string{homeChannelProjectionVolumeName, scheduleDestinationsVolumeName} {
			renders := slices.ContainsFunc(renderGatewayPod(tc.agent).Volumes, func(v corev1.Volume) bool { return v.Name == name })
			if got := GatewayVolumeNameReserved(tc.agent, name); got != renders {
				t.Errorf("%s: %q reserved = %v, but the pod renders it = %v", shape, name, got, renders)
			}
		}
	}
	// The Hermes cron yield list renders only while the switch is in effect,
	// which none of the shapes above is; its name is reserved from the moment
	// the switch is set, before it takes effect, so a CR volume can't be
	// admitted then and clash later.
	for _, tc := range []struct {
		shape            string
		agent            *agentv1alpha1.PlatformAgent
		reserved, render bool
	}{
		{"hermesCron unset", hermesCronAgent("", 0), false, false},
		{"hermesCron Enabled", hermesCronAgent("Enabled", 0), false, false},
		{"hermesCron Disabled, not yet in effect", hermesCronAgent(hermesCronOff, 0), true, false},
		{"hermesCron Disabled, in effect", hermesCronAgent(hermesCronOff, 3), true, true},
	} {
		renders := false
		for _, v := range renderGatewayPod(tc.agent).Volumes {
			rendered[v.Name] = true
			renders = renders || v.Name == hermesCronYieldVolumeName
			if !gatewayVolumeGuarded(tc.agent, v.Name) {
				t.Errorf("%s: the gateway pod renders volume %q with no reservation: add it to platformagent_gateway_volume_names.go", tc.shape, v.Name)
			}
		}
		if renders != tc.render {
			t.Errorf("%s: the pod renders %q = %v, want %v", tc.shape, hermesCronYieldVolumeName, renders, tc.render)
		}
		if got := GatewayVolumeNameReserved(tc.agent, hermesCronYieldVolumeName); got != tc.reserved {
			t.Errorf("%s: %q reserved = %v, want %v", tc.shape, hermesCronYieldVolumeName, got, tc.reserved)
		}
	}
	listed := slices.Concat(gatewayPublicVolumeNames, gatewaySingleContainerVolumeNames, gatewayExecutorVolumeNames,
		[]string{homeChannelProjectionVolumeName, scheduleDestinationsVolumeName, hermesCronYieldVolumeName})
	for _, name := range listed {
		if !rendered[name] {
			t.Errorf("volume %q is reserved but the gateway pod does not render it", name)
		}
	}
}

// chat-home and schedule-destinations are rendered only under a chat backend
// (TestEveryGatewayVolumeNameIsReserved checks which, shape by shape), so they
// are reserved only then: a CR volume under either name on an agent without
// one collides with nothing and is kept.
func TestGatewayChatVolumeNamesAreReservedOnlyUnderChat(t *testing.T) {
	plain := a2aTestAgent()
	chat := slackTestAgent("next", true)
	for _, name := range []string{homeChannelProjectionVolumeName, scheduleDestinationsVolumeName} {
		if GatewayVolumeNameReserved(plain, name) {
			t.Errorf("%q is reserved on an agent with no chat backend", name)
		}
		if !GatewayVolumeNameReserved(chat, name) {
			t.Errorf("%q is not reserved on an agent with Slack", name)
		}
	}
	plain.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{
		{Name: homeChannelProjectionVolumeName, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
	}}
	if !slices.ContainsFunc(renderGatewayPod(plain).Volumes, func(v corev1.Volume) bool {
		return v.Name == homeChannelProjectionVolumeName && v.EmptyDir != nil
	}) {
		t.Error("the CR's own chat-home volume was stripped on an agent that renders none")
	}
}

// gatewayStripTestAgent carries a CR entry for each case the strip decides:
// a volume shadowing a public operator volume, one shadowing a credential
// volume, one under a name of its own; and mounts of the credential volumes on
// the declared bridge, on another sidecar, on an init container, and on
// extraVolumeMounts.
func gatewayStripTestAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	emptyDir := corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}
	allCredentialMounts := []corev1.VolumeMount{
		{Name: agentCredentialProxyTokenVolume, MountPath: "/c/broker"},
		{Name: shellSandboxClientKeyVolume, MountPath: "/c/ssh"},
		{Name: kubeAPITokenVolumeName, MountPath: "/c/kube"},
		{Name: eventWatcherKubeconfigVolumeName, MountPath: "/c/kubeconfig"},
		{Name: shellSandboxClientKeySecretVolume, MountPath: "/c/ssh-secret"},
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{
			{Name: tmpScratchVolumeName, VolumeSource: emptyDir},
			{Name: "own-cache", VolumeSource: emptyDir},
		},
		SidecarVolumes: []corev1.Volume{
			{Name: agentCredentialProxyTokenVolume, VolumeSource: emptyDir},
		},
		Sidecars: []corev1.Container{
			{Name: a2aBridgeContainerName, Image: "example.com/bridge:1", VolumeMounts: slices.Clone(allCredentialMounts)},
			{Name: "logger", Image: "example.com/logger:1", VolumeMounts: append(slices.Clone(allCredentialMounts),
				corev1.VolumeMount{Name: tmpScratchVolumeName, MountPath: "/scratch"})},
		},
		InitContainers: []corev1.Container{
			{Name: "prep", Image: "example.com/prep:1", VolumeMounts: []corev1.VolumeMount{{Name: shellSandboxClientKeyVolume, MountPath: "/c/ssh"}}},
		},
		ExtraVolumeMounts: []corev1.VolumeMount{
			{Name: shellSandboxClientKeyVolume, MountPath: "/c/extra-ssh"},
			{Name: eventWatcherKubeconfigVolumeName, MountPath: "/c/extra-kubeconfig"},
			{Name: "own-cache", MountPath: "/c/own-cache"},
		},
	}
	return agent
}

func gatewayTestContainer(containers []corev1.Container, name string) *corev1.Container {
	for i := range containers {
		if containers[i].Name == name {
			return &containers[i]
		}
	}
	return nil
}

func mountNames(c *corev1.Container) []string {
	var names []string
	for _, m := range c.VolumeMounts {
		names = append(names, m.Name)
	}
	return names
}

// The render's half (#8853). A CR volume under an operator volume's name is
// dropped, so the pod has one volume of each name and the operator's is the
// one kept; a volume under a name of its own stays. The declared bridge keeps
// the two credential volumes the rendered bridge inherits and loses the
// single-container ones; every other CR container loses all five, and keeps a
// mount of a public operator volume, which resolves to the operator's.
func TestTheRenderStripsCREntriesThatCollideWithGatewayVolumes(t *testing.T) {
	pod := renderGatewayPod(gatewayStripTestAgent())

	seen := map[string]int{}
	for _, v := range pod.Volumes {
		seen[v.Name]++
	}
	for name, n := range seen {
		if n > 1 {
			t.Errorf("the pod carries %d volumes named %q; the API server refuses it", n, name)
		}
	}
	for _, v := range pod.Volumes {
		switch v.Name {
		case tmpScratchVolumeName:
			if v.EmptyDir == nil || v.EmptyDir.SizeLimit == nil {
				t.Errorf("tmp-scratch is the CR's volume, not the operator's: %+v", v)
			}
		case agentCredentialProxyTokenVolume:
			if v.Projected == nil {
				t.Errorf("agent-credential-proxy-token is the CR's volume, not the operator's projection: %+v", v)
			}
		}
	}
	if seen["own-cache"] != 1 {
		t.Error("the CR's own-cache volume was dropped")
	}

	bridge := gatewayTestContainer(pod.Containers, a2aBridgeContainerName)
	if bridge == nil {
		t.Fatal("the declared bridge sidecar is not in the pod")
	}
	if got, want := mountNames(bridge), []string{agentCredentialProxyTokenVolume, shellSandboxClientKeyVolume}; !slices.Equal(got[:min(2, len(got))], want) ||
		slices.ContainsFunc(got, func(n string) bool { return slices.Contains(gatewaySingleContainerVolumeNames, n) }) {
		t.Errorf("declared bridge mounts = %v, want the two executor volumes and none of %v", got, gatewaySingleContainerVolumeNames)
	}

	logger := gatewayTestContainer(pod.Containers, "logger")
	if logger == nil {
		t.Fatal("the logger sidecar is not in the pod")
	}
	for _, n := range mountNames(logger) {
		if GatewayVolumeMountRefused(n, false) {
			t.Errorf("sidecar logger still mounts credential volume %q", n)
		}
	}
	if !slices.Contains(mountNames(logger), tmpScratchVolumeName) {
		t.Error("sidecar logger lost its mount of the public tmp-scratch volume")
	}

	prep := gatewayTestContainer(pod.InitContainers, "prep")
	if prep == nil {
		t.Fatal("the prep init container is not in the pod")
	}
	if slices.Contains(mountNames(prep), shellSandboxClientKeyVolume) {
		t.Error("init container prep still mounts sandbox-ssh")
	}

	for _, name := range []string{a2aAgentContainerName, "platform-agent-dashboard"} {
		c := gatewayTestContainer(pod.Containers, name)
		if c == nil {
			// extraVolumeMounts lands in both; a missing one would skip the check.
			t.Fatalf("container %s is not in the pod", name)
		}
		for _, m := range c.VolumeMounts {
			if m.MountPath == "/c/extra-ssh" || m.MountPath == "/c/extra-kubeconfig" {
				t.Errorf("%s carries the extraVolumeMounts credential mount %+v", name, m)
			}
		}
		if name == a2aAgentContainerName && !slices.ContainsFunc(c.VolumeMounts, func(m corev1.VolumeMount) bool { return m.MountPath == "/c/own-cache" }) {
			t.Error("platform-agent lost the extraVolumeMounts entry for the CR's own volume")
		}
	}
}

// The status half: VolumesDropped names every entry the strip took, by field
// and index, and only those, with the reason that says which class it is.
func TestVolumesDroppedNamesTheGatewayVolumeEntries(t *testing.T) {
	agent := gatewayStripTestAgent()
	got := gatewayVolumeDroppedEntries(agent)
	want := []string{
		`spec.deployment.extraVolumes[0] "tmp-scratch"`,
		`spec.deployment.sidecarVolumes[0] "agent-credential-proxy-token"`,
		`spec.deployment.extraVolumeMounts[0] "sandbox-ssh"`,
		`spec.deployment.extraVolumeMounts[1] "event-watcher-kubeconfig"`,
		`spec.deployment.initContainers[0].volumeMounts[0] "sandbox-ssh"`,
		`spec.deployment.sidecars[0].volumeMounts[2] "event-watcher-ksa-token"`,
		`spec.deployment.sidecars[0].volumeMounts[3] "event-watcher-kubeconfig"`,
		`spec.deployment.sidecars[0].volumeMounts[4] "sandbox-ssh-secret"`,
		`spec.deployment.sidecars[1].volumeMounts[0] "agent-credential-proxy-token"`,
		`spec.deployment.sidecars[1].volumeMounts[1] "sandbox-ssh"`,
		`spec.deployment.sidecars[1].volumeMounts[2] "event-watcher-ksa-token"`,
		`spec.deployment.sidecars[1].volumeMounts[3] "event-watcher-kubeconfig"`,
		`spec.deployment.sidecars[1].volumeMounts[4] "sandbox-ssh-secret"`,
	}
	if !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != gatewayVolumeDroppedReason {
		t.Errorf("reason = %q, want %q", r, gatewayVolumeDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes)
	for _, e := range want {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}
	// A CA-bundle entry beside them takes the reason, as before #8853.
	agent.Spec.Deployment.ExtraVolumes = append(agent.Spec.Deployment.ExtraVolumes, corev1.Volume{Name: agentv1alpha1.A2ANATSCAVolumeName})
	if r := volumesDroppedReason(agent, noPluginVolumes); r != caBundleDroppedReason {
		t.Errorf("with a CA-bundle entry too, reason = %q, want %q", r, caBundleDroppedReason)
	}
}
