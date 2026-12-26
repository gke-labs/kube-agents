package controller

import (
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A CR init container or sidecar whose securityContext the operator refuses
// is left out of the rendered Pod, each setting on its own, and
// ContainersDropped names it under ContainerSecurityContextDropped. A
// container beside it with an ordinary securityContext is kept.
func TestAContainerWithARefusedSecurityContextIsLeftOut(t *testing.T) {
	const marker = "example.com/refused-security-context-marker:1"
	for _, tc := range []struct {
		name    string
		sc      *corev1.SecurityContext
		setting string
	}{
		{"privileged", &corev1.SecurityContext{Privileged: ptr.To(true)}, "securityContext.privileged"},
		{"allowPrivilegeEscalation", &corev1.SecurityContext{AllowPrivilegeEscalation: ptr.To(true)}, "securityContext.allowPrivilegeEscalation"},
		{"runAsUser 0", &corev1.SecurityContext{RunAsUser: ptr.To(int64(0))}, "securityContext.runAsUser"},
		{"an added capability", &corev1.SecurityContext{Capabilities: &corev1.Capabilities{Add: []corev1.Capability{"NET_ADMIN"}}}, "securityContext.capabilities.add"},
	} {
		for _, sidecar := range []bool{false, true} {
			list := "init container"
			if sidecar {
				list = "sidecar"
			}
			t.Run(tc.name+" on an "+list, func(t *testing.T) {
				refused := corev1.Container{Name: "refused", Image: marker, SecurityContext: tc.sc}
				kept := corev1.Container{Name: "kept", Image: "example.com/kept:1", SecurityContext: &corev1.SecurityContext{
					Privileged: ptr.To(false), AllowPrivilegeEscalation: ptr.To(false), RunAsUser: ptr.To(int64(1000)),
					Capabilities: &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}}}}
				agent := brokerPodAgent()
				field := initContainersField
				if sidecar {
					agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{refused, kept}}
					field = sidecarsField
				} else {
					agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{refused, kept}}
				}
				pod := renderHostPathPod(t, agent)
				if podHasContainerImage(pod, marker) {
					t.Errorf("the %s with %s is in the Pod", list, tc.setting)
				}
				if !podHasContainerImage(pod, kept.Image) {
					t.Errorf("the %s beside it, with an ordinary securityContext, is not in the Pod", list)
				}
				msg := containersDroppedMessage(agent, noPluginStaging)
				want := field + `[0] "refused" (` + tc.setting + `)`
				if !strings.Contains(msg, want) {
					t.Errorf("ContainersDropped message %q does not name %s", msg, want)
				}
				if strings.Contains(msg, `"kept"`) {
					t.Errorf("ContainersDropped message %q names the kept container", msg)
				}
				if got := containersDroppedReasonFor(agent, noPluginStaging); got != containerSecurityDroppedReason {
					t.Errorf("reason %q, want %q", got, containerSecurityDroppedReason)
				}
			})
		}
	}
}

// A container under an operator container name keeps its reason when a
// securityContext drop is named beside it, and is named once, by the name
// part.
func TestAContainerDroppedForItsNameIsNotNamedTwice(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{
		{Name: fluentBitContainerName, Image: "example.com/fb:1", SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(true)}},
		{Name: "other", Image: "example.com/other:1", SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(true)}},
	}}
	msg := containersDroppedMessage(agent, noPluginStaging)
	if n := strings.Count(msg, `"`+fluentBitContainerName+`"`); n != 1 {
		t.Errorf("the operator-named sidecar is named %d times in %q, want once", n, msg)
	}
	if !strings.Contains(msg, `sidecars[1] "other" (securityContext.privileged)`) {
		t.Errorf("message %q does not name the other privileged sidecar", msg)
	}
	if got := containersDroppedReasonFor(agent, noPluginStaging); got != containersDroppedReason {
		t.Errorf("reason %q, want %q", got, containersDroppedReason)
	}
}

// A CR volume whose source is an inference key Secret, directly or as a
// projected source, is left out of the rendered Pod with every mount naming
// it, on the agent container, init containers and sidecars, and
// VolumesDropped names it under InferenceKeySourceDropped, on either volume
// list. A volume beside it is kept, with its mounts.
func TestAVolumeSourcingAnInferenceKeyIsLeftOut(t *testing.T) {
	for _, list := range []string{"sidecarVolumes", "extraVolumes"} {
		for _, tc := range []struct {
			name   string
			source corev1.VolumeSource
			secret string
		}{
			{"a secret volume of a class's key", corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "test-agent-inference-key-curator"}},
				"test-agent-inference-key-curator"},
			// The rule reads the form of the name, for a PlatformAgent of any name
			// (agentv1alpha1.IsInferenceKeySecretName).
			{"a secret volume with the key form and another name in front", corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "other-agent-inference-key-agent"}},
				"other-agent-inference-key-agent"},
			{"a projected source of the caller-key map", corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{
				{ConfigMap: &corev1.ConfigMapProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "settings"}}},
				{Secret: &corev1.SecretProjection{LocalObjectReference: corev1.LocalObjectReference{Name: agentv1alpha1.InferenceCallerKeysSecretName}}},
			}}}, agentv1alpha1.InferenceCallerKeysSecretName},
		} {
			t.Run(tc.name+" on "+list, func(t *testing.T) {
				mounts := []corev1.VolumeMount{{Name: "keys", MountPath: "/keys"}, {Name: "scratch", MountPath: "/scratch"}}
				keys := corev1.Volume{Name: "keys", VolumeSource: tc.source}
				scratch := corev1.Volume{Name: "scratch", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}
				agent := brokerPodAgent()
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
					ExtraVolumeMounts: mounts,
					Sidecars:          []corev1.Container{{Name: "reader", Image: "example.com/reader:1", VolumeMounts: mounts}},
					InitContainers:    []corev1.Container{{Name: "prep", Image: "example.com/prep:1", VolumeMounts: mounts}},
				}
				if list == "extraVolumes" {
					agent.Spec.Deployment.ExtraVolumes = []corev1.Volume{keys, scratch}
				} else {
					agent.Spec.Deployment.SidecarVolumes = []corev1.Volume{keys}
					agent.Spec.Deployment.ExtraVolumes = []corev1.Volume{scratch}
				}
				pod := renderHostPathPod(t, agent)
				if podHasSecretSource(pod, tc.secret) {
					t.Errorf("a volume sourcing Secret %s is in the Pod", tc.secret)
				}
				if !hasVolume(pod.Volumes, "scratch") {
					t.Error("the volume beside it is not in the Pod")
				}
				seen := map[string]bool{}
				for _, c := range append(append([]corev1.Container{}, pod.InitContainers...), pod.Containers...) {
					switch c.Name {
					case "platform-agent", "reader", "prep":
						seen[c.Name] = true
					default:
						continue
					}
					var names []string
					for _, m := range c.VolumeMounts {
						names = append(names, m.Name)
					}
					joined := "," + strings.Join(names, ",") + ","
					if strings.Contains(joined, ",keys,") {
						t.Errorf("container %s still mounts the left-out volume", c.Name)
					}
					if !strings.Contains(joined, ",scratch,") {
						t.Errorf("container %s lost its mount of the kept volume", c.Name)
					}
				}
				for _, name := range []string{"platform-agent", "reader", "prep"} {
					if !seen[name] {
						t.Errorf("container %s is not in the Pod", name)
					}
				}
				msg := hostPathDroppedMessage(agent, false, pluginVolumes{known: true})
				want := `spec.deployment.` + list + `[0] "keys" (Secret ` + tc.secret + `)`
				if !strings.Contains(msg, want) {
					t.Errorf("VolumesDropped message %q does not name %s", msg, want)
				}
				if got := volumesDroppedReason(agent, pluginVolumes{known: true}); got != inferenceKeySourceDroppedReason {
					t.Errorf("reason %q, want %q", got, inferenceKeySourceDroppedReason)
				}
			})
		}
	}
}

// A Secret volume of a Secret merely named like an inference key (no class
// after the infix), or of a Secret with another name, is not an inference
// key source, and is kept. A name with the whole form is left out for a
// PlatformAgent of any name (TestAVolumeSourcingAnInferenceKeyIsLeftOut).
func TestAnotherSecretVolumeIsKept(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{
		{Name: "other-secret", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "other-agent-settings"}}},
		{Name: "bare-infix", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "test-agent-inference-key-"}}},
	}}
	pod := renderHostPathPod(t, agent)
	for _, name := range []string{"other-secret", "bare-infix"} {
		if !hasVolume(pod.Volumes, name) {
			t.Errorf("volume %s is not in the Pod", name)
		}
	}
	if msg := hostPathDroppedMessage(agent, false, pluginVolumes{known: true}); msg != "" {
		t.Errorf("VolumesDropped message %q, want none", msg)
	}
}

func podHasContainerImage(pod corev1.PodSpec, image string) bool {
	for _, c := range append(append([]corev1.Container{}, pod.InitContainers...), pod.Containers...) {
		if c.Image == image {
			return true
		}
	}
	return false
}

func podHasSecretSource(pod corev1.PodSpec, secret string) bool {
	for _, v := range pod.Volumes {
		if v.Secret != nil && v.Secret.SecretName == secret {
			return true
		}
		if v.Projected != nil {
			for _, s := range v.Projected.Sources {
				if s.Secret != nil && s.Secret.Name == secret {
					return true
				}
			}
		}
	}
	return false
}

// A declared bridge under a plugin's staging name whose securityContext is
// also refused is dropped by the bridge readers too, so the operator renders
// its own bridge, and the entry says so rather than that the Pod runs
// without one.
func TestAStagedBridgeWithARefusedSecurityContextSaysTheOperatorReplacesIt(t *testing.T) {
	agent := brokerPodAgent()
	staged := buildPluginStagingContainerName("tools")
	bridge := corev1.Container{Name: staged, Image: "example.com/bridge:1",
		Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}}
	ps := pluginStaging{byContainer: map[string]string{staged: "tools"}, known: true}
	for _, tc := range []struct {
		name string
		sc   *corev1.SecurityContext
		want string
	}{
		{"ordinary", nil, "so the agent Pod runs without a bridge"},
		{"privileged", &corev1.SecurityContext{Privileged: ptr.To(true)}, "so the operator renders its own bridge in its place"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := bridge
			c.SecurityContext = tc.sc
			if !a2aIsBridgeSidecar(c) {
				t.Fatal("the sidecar is not taken as a bridge; the case can't stand")
			}
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c}}
			if msg := containersDroppedMessage(agent, ps); !strings.Contains(msg, tc.want) {
				t.Errorf("message %q, want it to say %q", msg, tc.want)
			}
		})
	}
}

// A declared bridge whose securityContext the operator refuses is left out
// of the rendered Pod, and the operator renders its own bridge in its place,
// once: by name, by BRIDGE_CONCURRENCY, or by image. The condition's text
// says so (TestAStagedBridgeWithARefusedSecurityContextSaysTheOperatorReplacesIt);
// this pins the Pod.
func TestAPrivilegedDeclaredBridgeIsReplacedByTheOperatorsBridge(t *testing.T) {
	const crImage = "example.com/" + a2aBridgeImageName + ":cr"
	for _, tc := range []struct {
		name   string
		bridge corev1.Container
	}{
		{"by name", corev1.Container{Name: a2aBridgeContainerName, Image: "example.com/cr-bridge:1"}},
		{"by BRIDGE_CONCURRENCY", corev1.Container{Name: "my-bridge", Image: "example.com/cr-bridge:1",
			Env: []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}}},
		{"by image", corev1.Container{Name: "my-bridge", Image: crImage}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := tc.bridge
			c.SecurityContext = &corev1.SecurityContext{Privileged: ptr.To(true)}
			if !a2aIsBridgeSidecar(c) {
				t.Fatal("the sidecar is not taken as a bridge; the case can't stand")
			}
			agent := a2aTestAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{c}}
			if a2aBridgeDeclared(agent) {
				t.Error("a bridge left out for its securityContext counts as the declared bridge")
			}
			spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{imageVolumeSupported: true}).Spec
			assertNoDuplicateContainerName(t, spec)
			bridges := 0
			for _, pc := range append(slices.Clone(spec.InitContainers), spec.Containers...) {
				if pc.Image == c.Image || pc.Name == "my-bridge" {
					t.Errorf("the Pod carries the declared bridge %q (%s)", pc.Name, pc.Image)
				}
				if pc.Name == a2aBridgeContainerName {
					bridges++
					if pc.SecurityContext != nil && pc.SecurityContext.Privileged != nil && *pc.SecurityContext.Privileged {
						t.Error("the bridge in the Pod is privileged")
					}
				}
			}
			if bridges != 1 {
				t.Errorf("the Pod has %d containers named %q, want the operator's one; it has %v", bridges, a2aBridgeContainerName, podContainerNames(spec))
			}
		})
	}
}
