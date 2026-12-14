package webhook

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func gatewayVolumesTestAgent(dep *agentv1alpha1.DeploymentSpec) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
		Spec:       agentv1alpha1.PlatformAgentSpec{AgentSpec: agentv1alpha1.AgentSpec{Deployment: dep}},
	}
}

func sidecarMounting(name string, mounts ...string) corev1.Container {
	c := corev1.Container{Name: name, Image: "example.com/" + name + ":1"}
	for _, m := range mounts {
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: m, MountPath: "/m/" + m})
	}
	return c
}

// The admission half of the gateway pod's volume reservations (#8853). A CR
// volume under an operator volume's name is refused. A mount of one of the
// operator's credential volumes is refused on every user-authored surface,
// except that the declared bridge sidecar keeps the two the rendered bridge
// inherits; a mount of a public operator volume by name is admitted.
func TestGatewayVolumeNamesAreReserved(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	emptyDir := corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}
	bridgeByEnv := sidecarMounting("my-bridge", "agent-credential-proxy-token", "sandbox-ssh")
	bridgeByEnv.Env = []corev1.EnvVar{{Name: "BRIDGE_CONCURRENCY", Value: "2"}}
	bridgeByImage := sidecarMounting("my-bridge", "agent-credential-proxy-token", "sandbox-ssh")
	bridgeByImage.Image = "example.com/hermes-bridge:1"

	for _, tc := range []struct {
		name string
		dep  *agentv1alpha1.DeploymentSpec
		path string // the refusal's field; empty means admitted
	}{
		{"a volume shadowing a public operator volume", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "tmp-scratch", VolumeSource: emptyDir}},
		}, "spec.deployment.extraVolumes[0].name"},
		{"a volume shadowing a credential volume", &agentv1alpha1.DeploymentSpec{
			SidecarVolumes: []corev1.Volume{{Name: "agent-credential-proxy-token", VolumeSource: emptyDir}},
		}, "spec.deployment.sidecarVolumes[0].name"},
		{"a volume under chat-home on an agent with no chat backend", &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "chat-home", VolumeSource: emptyDir}},
		}, ""},
		{"a sidecar mounting a public operator volume", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("logger", "tmp-scratch", "platform-agent-data-vol")},
		}, ""},
		{"a sidecar mounting a single-container credential volume", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("logger", "event-watcher-ksa-token")},
		}, "spec.deployment.sidecars[0].volumeMounts[0].name"},
		{"a sidecar mounting an executor credential volume", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("logger", "sandbox-ssh")},
		}, "spec.deployment.sidecars[0].volumeMounts[0].name"},
		{"the declared bridge, by name, mounting the executor volumes", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("hermes-bridge", "agent-credential-proxy-token", "sandbox-ssh")},
		}, ""},
		{"the declared bridge, by BRIDGE_CONCURRENCY, mounting the executor volumes", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{bridgeByEnv},
		}, ""},
		{"the declared bridge, by image, mounting the executor volumes", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{bridgeByImage},
		}, ""},
		{"the declared bridge mounting a single-container credential volume", &agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("hermes-bridge", "agent-credential-proxy-token", "event-watcher-kubeconfig")},
		}, "spec.deployment.sidecars[0].volumeMounts[1].name"},
		{"an init container named like the bridge mounting an executor volume", &agentv1alpha1.DeploymentSpec{
			InitContainers: []corev1.Container{sidecarMounting("hermes-bridge", "sandbox-ssh")},
		}, "spec.deployment.initContainers[0].volumeMounts[0].name"},
		{"extraVolumeMounts naming an executor volume", &agentv1alpha1.DeploymentSpec{
			ExtraVolumeMounts: []corev1.VolumeMount{{Name: "agent-credential-proxy-token", MountPath: "/m/t"}},
		}, "spec.deployment.extraVolumeMounts[0].name"},
		{"extraVolumeMounts naming a single-container volume", &agentv1alpha1.DeploymentSpec{
			ExtraVolumeMounts: []corev1.VolumeMount{{Name: "sandbox-ssh-secret", MountPath: "/m/s"}},
		}, "spec.deployment.extraVolumeMounts[0].name"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, gatewayVolumesTestAgent(tc.dep))
			if tc.path != "" {
				assertFieldError(t, err, tc.path)
				return
			}
			if err != nil {
				t.Errorf("refused: %v", err)
			}
		})
	}

	t.Run("chat-home is reserved once the agent has a chat backend", func(t *testing.T) {
		agent := gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "chat-home", VolumeSource: emptyDir}},
		})
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Slack: &agentv1alpha1.SlackSpec{Enabled: ptr.To(true)}}
		_, err := val.ValidateCreate(ctx, agent)
		assertFieldError(t, err, "spec.deployment.extraVolumes[0].name")
	})

	// The refusal says what to do: an executor volume names the declared
	// bridge as the one container that may mount it; a single-container
	// volume does not.
	t.Run("the executor refusal names the bridge exception", func(t *testing.T) {
		_, err := val.ValidateCreate(ctx, gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{
			Sidecars: []corev1.Container{sidecarMounting("logger", "sandbox-ssh", "event-watcher-ksa-token")},
		}))
		if err == nil {
			t.Fatal("admitted")
		}
		msg := err.Error()
		if !strings.Contains(msg, `volume "sandbox-ssh" is rendered by the operator for the containers that run the agent's tasks; only the declared bridge sidecar may mount it`) {
			t.Errorf("the sandbox-ssh refusal does not name the bridge exception: %s", msg)
		}
		if !strings.Contains(msg, `volume "event-watcher-ksa-token" is rendered by the operator for a single container`) {
			t.Errorf("the event-watcher-ksa-token refusal changed: %s", msg)
		}
	})
}

// The ratchet. A CR container could mount the operator's credential volumes
// by name before #8853, and such a mount applied, so an update that keeps one
// the stored object's same container (or extraVolumeMounts) had is admitted
// with a warning; the render drops it either way. One the update adds, or one
// a different container had, is refused. The bus and watcher tokens never
// ratchet: they were refused from the start.
func TestGatewayCredentialVolumeMountsRatchet(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	withSidecars := func(cs ...corev1.Container) *agentv1alpha1.PlatformAgent {
		return gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{Sidecars: cs})
	}
	withInit := func(cs ...corev1.Container) *agentv1alpha1.PlatformAgent {
		return gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{InitContainers: cs})
	}
	withExtra := func(names ...string) *agentv1alpha1.PlatformAgent {
		dep := &agentv1alpha1.DeploymentSpec{}
		for _, n := range names {
			dep.ExtraVolumeMounts = append(dep.ExtraVolumeMounts, corev1.VolumeMount{Name: n, MountPath: "/m/" + n})
		}
		return gatewayVolumesTestAgent(dep)
	}

	for _, tc := range []struct {
		name     string
		old, new *agentv1alpha1.PlatformAgent
		path     string // the refusal's field; empty means admitted with a warning
	}{
		{"a sidecar keeping an executor volume mount", withSidecars(sidecarMounting("logger", "agent-credential-proxy-token")),
			withSidecars(sidecarMounting("logger", "agent-credential-proxy-token")), ""},
		{"a sidecar keeping a single-container volume mount", withSidecars(sidecarMounting("logger", "event-watcher-ksa-token")),
			withSidecars(sidecarMounting("logger", "event-watcher-ksa-token")), ""},
		{"an init container keeping one", withInit(sidecarMounting("prep", "sandbox-ssh")),
			withInit(sidecarMounting("prep", "sandbox-ssh")), ""},
		{"extraVolumeMounts keeping one", withExtra("event-watcher-kubeconfig"), withExtra("event-watcher-kubeconfig"), ""},
		{"a sidecar mount the update adds", withSidecars(sidecarMounting("logger")),
			withSidecars(sidecarMounting("logger", "agent-credential-proxy-token")), "spec.deployment.sidecars[0].volumeMounts[0].name"},
		{"a mount another sidecar had", withSidecars(sidecarMounting("other", "sandbox-ssh")),
			withSidecars(sidecarMounting("logger", "sandbox-ssh")), "spec.deployment.sidecars[0].volumeMounts[0].name"},
		{"an extraVolumeMounts entry the update adds", withExtra(), withExtra("sandbox-ssh-secret"), "spec.deployment.extraVolumeMounts[0].name"},
		{"a kept bus token mount", withSidecars(sidecarMounting("logger", "a2a-bus-token")),
			withSidecars(sidecarMounting("logger", "a2a-bus-token")), "spec.deployment.sidecars[0].volumeMounts[0].name"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.new.Labels = map[string]string{"touched": "yes"}
			warnings, err := val.ValidateUpdate(ctx, tc.old, tc.new)
			if tc.path != "" {
				assertFieldError(t, err, tc.path)
				return
			}
			if err != nil {
				t.Fatalf("an update keeping a mount the stored object had was refused: %v", err)
			}
			var warned bool
			for _, w := range warnings {
				if strings.Contains(w, "rendered by the operator for its own containers") && strings.Contains(w, "VolumesDropped") {
					warned = true
				}
			}
			if !warned {
				t.Errorf("the kept mount was admitted without the warning: %q", warnings)
			}
		})
	}
}

// Storages (#9045): each renders a volume named <name>-vol into the agent Pod,
// so a name that lands on an operator volume, or whose volume name is not a
// valid one, is refused at its own field. Its claim takes the bare name, so a
// name that is no valid claim name (a trailing '-', #9034) is refused too. A name that renders a volume the
// agent Pod does not carry is admitted. No ratchet: an update that keeps a
// stored one is refused too.
func TestStorageNamesWhoseVolumeWouldBeRefused(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	withStorage := func(name string) *agentv1alpha1.PlatformAgent {
		return gatewayVolumesTestAgent(&agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{
			{Name: "cache", MountPath: "/s/cache"},
			{Name: name, MountPath: "/s/x"},
		}})
	}
	const at = "spec.deployment.storages[1].name"
	for _, tc := range []struct {
		name, storage, want string // want: "" admitted, else a substring of the refusal
	}{
		{"an operator volume's stem", "platform-agent-data", "a name the operator renders into the agent Pod"},
		{"another operator volume's stem", "platform-agent-resolved-scope", "a name the operator renders into the agent Pod"},
		{"60 characters", strings.Repeat("a", 60), "not a valid volume name"},
		{"a dot", "my.cache", "not a valid volume name"},
		{"upper case", "Cache", "not a valid volume name"},
		{"a leading dash", "-cache", "not a valid volume name"},
		{"an underscore", "my_cache", "not a valid volume name"},
		{"empty", "", "not a valid volume name"},
		{"a trailing dash", "cache-", "a claim name must end with a letter or digit"},
		{"a digit and a trailing dash", "9-", "a claim name must end with a letter or digit"},
		{"59 characters", strings.Repeat("a", 59), ""},
		{"an operator volume of another pod", "platform-agent-hold", ""},
		{"a plain name", "scratch", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, withStorage(tc.storage))
			if tc.want == "" {
				if err != nil {
					t.Errorf("refused: %v", err)
				}
				return
			}
			assertFieldError(t, err, at)
			if !strings.Contains(err.Error(), tc.want) {
				t.Errorf("refusal does not say %q: %v", tc.want, err)
			}
		})
	}

	t.Run("an update keeping a stored one is refused", func(t *testing.T) {
		stored := withStorage("platform-agent-data")
		update := stored.DeepCopy()
		update.Annotations = map[string]string{"touch": "1"}
		_, err := val.ValidateUpdate(ctx, stored, update)
		assertFieldError(t, err, at)
	})
}
