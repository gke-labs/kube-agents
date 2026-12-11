package controller

import (
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A storage whose volume lands on an attached plugin's volume: the plugin
// keeps the name, the storage renders no volume and no mount, the spec's
// mount of that name goes with it, and the claim is still created.
// VolumesDropped names the storage and the mount under
// PluginVolumeEntryDropped. With no plugin attached the storage renders.
func TestAStorageOnAPluginVolumeNameIsLeftOutAndKeepsItsClaim(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Storages: []agentv1alpha1.StorageSpec{
			{Name: "plugin", MountPath: "/s/plugin"},
			{Name: "cache", MountPath: "/s/cache"},
		},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "plugin-vol", MountPath: "/cr/plugin"}},
	}
	plugins := []*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("vol", agent.Name)}
	pv := attachedPluginVolumes(plugins)

	pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: true}).Spec
	n := 0
	for _, v := range pod.Volumes {
		if v.Name == "plugin-vol" {
			n++
			if v.PersistentVolumeClaim != nil {
				t.Error("the Pod renders the storage's claim under the plugin's volume name")
			}
		}
	}
	if n != 1 {
		t.Errorf("the Pod has %d volumes named plugin-vol, want the plugin's alone", n)
	}
	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	paths := mountPaths(agentContainer)
	for _, p := range []string{"/s/plugin", "/cr/plugin"} {
		if _, ok := paths[p]; ok {
			t.Errorf("platform-agent still mounts %s", p)
		}
	}
	if paths["/s/cache"] != "cache-vol" {
		t.Error("platform-agent lost the other storage's mount")
	}

	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatal(err)
	}
	var claims []string
	for _, p := range pvcs {
		claims = append(claims, p.Name)
	}
	if want := []string{"plugin", "cache"}; !slices.Equal(claims, want) {
		t.Errorf("claims = %v, want %v", claims, want)
	}

	want := []string{
		`spec.deployment.storages[0] "plugin" (volume "plugin-vol" of AgentPlugin "vol")`,
		`spec.deployment.extraVolumeMounts[0] "plugin-vol"`,
	}
	if got := pluginVolumeDroppedEntries(agent, pv); !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, pv); r != pluginVolumeDroppedReason {
		t.Errorf("reason = %q, want %q", r, pluginVolumeDroppedReason)
	}
	if !pluginVolumeStatusUnknown(agent, pluginVolumes{}) {
		t.Error("a storage whose volume has a plugin volume's shape does not need the plugin list")
	}

	free := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
	if !slices.ContainsFunc(free.Volumes, func(v corev1.Volume) bool {
		return v.Name == "plugin-vol" && v.PersistentVolumeClaim != nil && v.PersistentVolumeClaim.ClaimName == "plugin"
	}) {
		t.Error("with no plugin attached, the storage's volume is not rendered")
	}
	if msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes); msg != "" {
		t.Errorf("with no plugin attached, the message is %q", msg)
	}
}

// A storage name ending in '-' gives a valid volume name and a claim name the
// API server refuses: the storage is left out with its claim and reported.
func TestAStorageWhoseClaimNameIsInvalidIsDropped(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{
		{Name: "cache-", MountPath: "/s/dash"},
		{Name: "9-", MountPath: "/s/nine"},
		{Name: "cache", MountPath: "/s/cache"},
	}}
	for _, name := range []string{"cache-", "9-"} {
		if StorageVolumeNameInvalid(name) || !StorageClaimNameInvalid(name) {
			t.Errorf("%q: want a valid volume name and an invalid claim name", name)
		}
	}
	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatal(err)
	}
	if len(pvcs) != 1 || pvcs[0].Name != "cache" {
		t.Errorf("claims = %v, want cache alone", pvcs)
	}
	pod := renderGatewayPod(agent)
	for _, v := range pod.Volumes {
		if v.Name == "cache--vol" || v.Name == "9--vol" {
			t.Errorf("the Pod renders the dropped storage volume %q", v.Name)
		}
	}
	want := []string{
		`spec.deployment.storages[0] "cache-" (claim "cache-" is not a valid claim name)`,
		`spec.deployment.storages[1] "9-" (claim "9-" is not a valid claim name)`,
	}
	if got := storageDroppedEntries(agent); !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != storageDroppedReason {
		t.Errorf("reason = %q, want %q", r, storageDroppedReason)
	}
}

// The spec's mounts of a storage left out for an invalid name go with it, on
// extraVolumeMounts, an init container and a sidecar, and are reported. A mount
// of a storage whose volume lands on an operator volume stays: it gets the
// operator's volume.
func TestTheSpecsMountsOfAnInvalidStoragesVolumeAreDropped(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Storages: []agentv1alpha1.StorageSpec{
			{Name: "my.cache", MountPath: "/s/dot"},
			{Name: "Cache", MountPath: "/s/upper"},
			{Name: "cache-", MountPath: "/s/dash"},
			{Name: "platform-agent-data", MountPath: "/s/data"},
		},
		ExtraVolumeMounts: []corev1.VolumeMount{
			{Name: "my.cache-vol", MountPath: "/cr/dot"},
			{Name: "platform-agent-data-vol", MountPath: "/cr/data"},
		},
		InitContainers: []corev1.Container{{Name: "cr-init", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "cache--vol", MountPath: "/cr/dash"}}}},
		Sidecars:       []corev1.Container{{Name: "cr-side", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "Cache-vol", MountPath: "/cr/upper"}}}},
	}
	pod := renderGatewayPod(agent)
	volumes := map[string]bool{}
	for _, v := range pod.Volumes {
		volumes[v.Name] = true
	}
	for _, c := range append(append([]corev1.Container{}, pod.InitContainers...), pod.Containers...) {
		for _, m := range c.VolumeMounts {
			if !volumes[m.Name] {
				t.Errorf("container %s mounts %q, which the Pod has no volume for", c.Name, m.Name)
			}
		}
	}
	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	if mountPaths(agentContainer)["/cr/data"] != "platform-agent-data-vol" {
		t.Error("the spec's mount of an operator volume was dropped")
	}

	got := storageDroppedEntries(agent)
	for _, e := range []string{
		`spec.deployment.extraVolumeMounts[0] "my.cache-vol"`,
		`spec.deployment.initContainers[0].volumeMounts[0] "cache--vol"`,
		`spec.deployment.sidecars[0].volumeMounts[0] "Cache-vol"`,
	} {
		if !slices.Contains(got, e) {
			t.Errorf("entries do not name %s: %v", e, got)
		}
	}
	if slices.Contains(got, `spec.deployment.extraVolumeMounts[1] "platform-agent-data-vol"`) {
		t.Errorf("entries name the kept mount of an operator volume: %v", got)
	}
}

// A mount naming a left-out storage's volume stays when a volume on the CR's
// own lists carries that name: the mount gets that volume. A mount the
// managed-claim part names is not named again under the storage part.
func TestADroppedStoragesMountStripKeepsCRVolumesAndIsNamedOnce(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Storages:          []agentv1alpha1.StorageSpec{{Name: "foo-"}},
		ExtraVolumes:      []corev1.Volume{{Name: "foo--vol", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "foo--vol", MountPath: "/cr/foo"}},
	}
	pod := renderGatewayPod(agent)
	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	if mountPaths(agentContainer)["/cr/foo"] != "foo--vol" {
		t.Error("the mount of the CR's own volume was dropped with the storage")
	}
	if got := storageDroppedEntries(agent); slices.Contains(got, `spec.deployment.extraVolumeMounts[0] "foo--vol"`) {
		t.Errorf("entries name the kept mount: %v", got)
	}

	managed := a2aTestAgent()
	managed.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Storages:          []agentv1alpha1.StorageSpec{{Name: "x-bus-stage-y-"}},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "x-bus-stage-y--vol", MountPath: "/cr/x"}},
	}
	msg := hostPathDroppedMessage(managed, rolloutNotKnownIncomplete, noPluginVolumes)
	if n := strings.Count(msg, `spec.deployment.extraVolumeMounts[0] "x-bus-stage-y--vol"`); n != 1 {
		t.Errorf("the mount is named %d times, want once: %q", n, msg)
	}
}
