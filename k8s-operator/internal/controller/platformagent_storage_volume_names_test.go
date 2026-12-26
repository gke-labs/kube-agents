package controller

import (
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// storageTestAgent carries one storage for each case StorageDropped decides:
// two that land on operator volumes, three whose volume name the API server
// refuses (length, '.', upper case), and two it keeps, one of them under the
// name of an operator volume that is not in the agent Pod.
func storageTestAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{
		{Name: "platform-agent-data", MountPath: "/s/data"},
		{Name: "cache", MountPath: "/s/cache"},
		{Name: strings.Repeat("a", 60), MountPath: "/s/long"},
		{Name: "my.cache", MountPath: "/s/dot"},
		{Name: "platform-agent-scope", MountPath: "/s/scope"},
		{Name: "Cache", MountPath: "/s/upper"},
		{Name: "platform-agent-hold", MountPath: "/s/hold"},
	}}
	return agent
}

// Every operator volume of the agent Pod a storage can land on, which is each
// one whose name ends in the storage suffix, is a storage name the render
// drops. A new such volume is covered without a change here, since the
// predicate reads the same classifier TestEveryGatewayVolumeNameIsReserved
// keeps whole.
func TestEveryOperatorVolumeAStorageCanLandOnIsDropped(t *testing.T) {
	for shape, tc := range scheduleDestinationsAgents() {
		n := 0
		for _, v := range renderGatewayPod(tc.agent).Volumes {
			stem, ok := strings.CutSuffix(v.Name, storageVolumeNameSuffix)
			if !ok {
				continue
			}
			n++
			if !StorageDropped(tc.agent, stem) {
				t.Errorf("%s: a storage named %q renders the volume %q, which the Pod already has, and is not dropped", shape, stem, v.Name)
			}
		}
		if n < 5 {
			t.Errorf("%s: only %d operator volumes end in %q; the render changed under this test", shape, n, storageVolumeNameSuffix)
		}
	}
}

// The render leaves a dropped storage out entirely: no volume, no mount, no
// claim, no claim template. The other storages, and the operator's own volume
// under the colliding name, are as before.
func TestTheRenderDropsStoragesWhoseVolumeWouldBeRefused(t *testing.T) {
	agent := storageTestAgent()
	pod := renderGatewayPod(agent)

	count := map[string]int{}
	for _, v := range pod.Volumes {
		count[v.Name]++
	}
	for name, n := range count {
		if n > 1 {
			t.Errorf("the Pod has %d volumes named %q", n, name)
		}
	}
	data := slices.IndexFunc(pod.Volumes, func(v corev1.Volume) bool { return v.Name == platformAgentDataVolumeName })
	if data < 0 || pod.Volumes[data].PersistentVolumeClaim == nil || pod.Volumes[data].PersistentVolumeClaim.ClaimName != agent.Name+"-data" {
		t.Errorf("the operator's data volume is not the agent's data claim: %+v", pod.Volumes[data])
	}
	for _, kept := range []string{"cache-vol", "platform-agent-hold-vol"} {
		if count[kept] != 1 {
			t.Errorf("the kept storage's volume %q is missing", kept)
		}
	}
	for name := range count {
		if strings.HasPrefix(name, "aaaa") || strings.Contains(name, ".") || strings.ContainsAny(name, "C") {
			t.Errorf("the Pod renders the dropped storage volume %q", name)
		}
	}

	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	paths := map[string]bool{}
	for _, m := range agentContainer.VolumeMounts {
		paths[m.MountPath] = true
	}
	for _, p := range []string{"/s/data", "/s/long", "/s/dot", "/s/scope", "/s/upper"} {
		if paths[p] {
			t.Errorf("platform-agent still mounts the dropped storage at %s", p)
		}
	}
	for _, p := range []string{"/s/cache", "/s/hold"} {
		if !paths[p] {
			t.Errorf("platform-agent lost the kept storage's mount at %s", p)
		}
	}

	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatal(err)
	}
	var claims []string
	for _, p := range pvcs {
		claims = append(claims, p.Name)
	}
	if want := []string{"cache", "platform-agent-hold"}; !slices.Equal(claims, want) {
		t.Errorf("claims = %v, want %v", claims, want)
	}

	// The StatefulSet path, unreachable while supportedGatewayReplicas is 1,
	// reads the same kept list: a ReadWriteOnce storage under a dropped name
	// gets no claim template there either.
	for i := range agent.Spec.Deployment.Storages {
		agent.Spec.Deployment.Storages[i].AccessModes = []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce}
	}
	var templates []string
	for _, c := range buildRWOVolumeClaimTemplates(agent) {
		templates = append(templates, c.Name)
	}
	if want := []string{"cache-vol", "platform-agent-hold-vol"}; !slices.Equal(templates, want) {
		t.Errorf("claim templates = %v, want %v", templates, want)
	}
}

// VolumesDropped names each dropped storage with its volume and why, under
// StorageEntryDropped when storages are all it drops, and the older reasons
// keep precedence.
func TestVolumesDroppedNamesTheDroppedStorages(t *testing.T) {
	agent := storageTestAgent()
	long := strings.Repeat("a", 60)
	want := []string{
		`spec.deployment.storages[0] "platform-agent-data" (volume "platform-agent-data-vol" is an operator volume)`,
		`spec.deployment.storages[2] "` + long + `" (volume "` + long + `-vol" is not a valid volume name)`,
		`spec.deployment.storages[3] "my.cache" (volume "my.cache-vol" is not a valid volume name)`,
		`spec.deployment.storages[4] "platform-agent-scope" (volume "platform-agent-scope-vol" is an operator volume)`,
		`spec.deployment.storages[5] "Cache" (volume "Cache-vol" is not a valid volume name)`,
	}
	if got := storageDroppedEntries(agent); !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != storageDroppedReason {
		t.Errorf("reason = %q, want %q", r, storageDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes)
	for _, e := range want {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}

	// An operator-volume entry beside them takes the reason.
	agent.Spec.Deployment.ExtraVolumes = []corev1.Volume{{Name: tmpScratchVolumeName}}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != gatewayVolumeDroppedReason {
		t.Errorf("with an operator-volume entry too, reason = %q, want %q", r, gatewayVolumeDroppedReason)
	}

	// No storage dropped, no part and no condition.
	clean := a2aTestAgent()
	clean.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{{Name: "cache", MountPath: "/s/cache"}}}
	if msg := hostPathDroppedMessage(clean, rolloutNotKnownIncomplete, noPluginVolumes); msg != "" {
		t.Errorf("a clean storage list gives the message %q", msg)
	}
}
