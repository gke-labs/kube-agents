/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"fmt"
	"maps"
	"os"
	"path"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"gopkg.in/yaml.v3"
	k8syaml "sigs.k8s.io/yaml"
)

// The default profile's rendered config used to be a `config.yaml` key mounted
// straight over the agent's own config.yaml. That made the file read-only, so every
// runtime write to it failed — `/sethome` with an EACCES, `monitoring.install_id`
// silently. It now ships as the managed scope, mounted read-only at /etc/hermes and
// overlaid by Hermes per leaf key, so the assertions below read the same rendered YAML
// under a different key.
func defaultProfileYAML(t *testing.T, cm *corev1.ConfigMap) string {
	t.Helper()
	key := managedConfigKey
	content, ok := cm.Data[key]
	if !ok {
		t.Fatalf("%s missing from ConfigMap data, got keys %v", key, mapKeys(cm.Data))
	}
	return content
}

// containerByName finds a container by name instead of by position. Positional
// indices have now broken twice on a container being added or removed, and the
// failure mode is bad: the assertion silently reads a different container and
// fails somewhere unrelated, or nil-derefs on a field that container never had.
func containerByName(t *testing.T, containers []corev1.Container, name string) corev1.Container {
	t.Helper()
	for _, c := range containers {
		if c.Name == name {
			return c
		}
	}
	got := make([]string, 0, len(containers))
	for _, c := range containers {
		got = append(got, c.Name)
	}
	t.Fatalf("no container named %q; got %v", name, got)
	return corev1.Container{}
}

// findContainer looks a container up by name across both lists.
//
// These assertions used to index by position (Containers[4]). The credential
// proxy became a native sidecar on 2026-08-14 and moved from Containers into
// InitContainers, which broke every positional reference at once. Name lookup
// does not care which list a container lives in, or what order it appears in.
func findContainer(spec corev1.PodSpec, name string) (corev1.Container, bool) {
	for _, list := range [][]corev1.Container{spec.InitContainers, spec.Containers} {
		for _, c := range list {
			if c.Name == name {
				return c, true
			}
		}
	}
	return corev1.Container{}, false
}

func TestBuildConfigMap(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				Hermes: &agentv1alpha1.HermesSpec{
					AgentHome: "/custom/home",
				},
			},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Enabled: ptr.To(true),
				},
			},
		},
	}

	cm := buildConfigMap(agent, nil)
	if cm.Name != "test-agent-config" {
		t.Errorf("expected configmap name test-agent-config, got %s", cm.Name)
	}

	yamlContent := defaultProfileYAML(t, cm)
	if !strings.Contains(yamlContent, "provider: custom") {
		t.Errorf("expected config to contain provider: custom, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "default: model-default") {
		t.Errorf("expected config to contain default: model-default, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "model: model-default") {
		t.Errorf("expected config to contain model: model-default, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "base_url: http://inference-gateway.test-ns.svc.cluster.local/v1") {
		t.Errorf("expected config to contain correct base_url, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "api_key: none") {
		t.Errorf("expected config to contain api_key: none, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "api_mode: chat_completions") {
		t.Errorf("expected config to pin the wire protocol, got:\n%s", yamlContent)
	}
	// The A2A gateway consumes Chat; the Hermes google_chat platform stays off
	// so one Chat app never has two consumers.
	if !strings.Contains(yamlContent, "google_chat:\n    enabled: false") {
		t.Errorf("expected config to leave the google_chat platform off (the gateway consumes Chat), got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "cron_mode: approve") {
		t.Errorf("expected config to contain cron_mode: approve, got:\n%s", yamlContent)
	}
	// The managed scope is machine-global (see renderConfigYAML), so a key that
	// describes ONE profile's tool surface must not appear in it: this same file is
	// overlaid on the privileged platform profile and on every cluster agent, and a
	// leaf replaces rather than merges. This is the regression guard for #658's
	// follow-up — the front door's delegation surface belongs in the image's
	// agents/chat/config.yaml, which only the default profile reads.
	//
	// `terminal:` is not on this list, and it is the exception that shows what the
	// list is for. Where the shell runs is a property of the machine, not of a
	// profile: no profile on this pod has shell tools of its own, so every one of
	// them has to reach the sandbox over ssh, and the managed scope is the only
	// place that binds all of them. Its profile-shaped leaf, `terminal.cwd`, is
	// the one renderConfigYAML deliberately leaves out.
	//
	// `kanban:` is not on it either, for the same reason in a narrower form. The
	// board is shared by every profile, so its worker cap is pinned here; the rest of
	// the block is the gateway's home profile's own.
	// TestMaxInProgressIsPinnedInTheManagedScope holds the block to that one leaf.
	for _, forbidden := range []string{
		"mcp_servers:", "platform_toolsets:", "toolsets:", "disabled_toolsets:",
		"environment_probe:", "memory:", "plugins:",
		"leader_election:", "web:",
	} {
		if strings.Contains(yamlContent, forbidden) {
			t.Errorf("managed config must not carry profile-shaped key %q — it is overlaid "+
				"on the platform and cluster profiles too, got:\n%s", forbidden, yamlContent)
		}
	}
	// The front door must NOT hold privileged/runtime tools — those live in the
	// separate platform/cluster profiles, not the default (chat) profile.
	for _, forbidden := range []string{"platform_control", "agent_common", "hermes-api-server", "hermes-cli"} {
		if strings.Contains(yamlContent, forbidden) {
			t.Errorf("default (chat) profile must not contain %q, got:\n%s", forbidden, yamlContent)
		}
	}
}

// The SQLite journal mode follows the agent pod's runtime class (#610). Under
// gVisor the data volume is a 9p gofer mount that accepts WAL and then corrupts
// it, and Hermes' own DELETE fallback never fires there. The leaf is rendered
// into the managed scope because it is machine-global by nature — every
// profile's state.db and the shared kanban.db sit on the same mount — and it is
// rendered ONLY under a runtime class, so a default install's managed config
// stays byte-identical and its databases stay in WAL.
func TestManagedConfigPinsJournalModeUnderARuntimeClass(t *testing.T) {
	withRuntimeClass := newTestPlatformAgent()
	withRuntimeClass.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("gvisor")},
	}
	var cfg map[string]any
	if err := yaml.Unmarshal([]byte(buildConfigMapData(withRuntimeClass, nil)[managedConfigKey]), &cfg); err != nil {
		t.Fatalf("managed config does not parse as YAML: %v", err)
	}
	database, _ := cfg["database"].(map[string]any)
	if got := database["journal_mode"]; got != "delete" {
		t.Errorf("runtimeClassName gvisor: database.journal_mode = %v, want delete; the pod's "+
			"SQLite stays in WAL on a gofer mount", got)
	}

	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no deployment spec": newTestPlatformAgent(),
		"availability without a runtime class": func() *agentv1alpha1.PlatformAgent {
			a := newTestPlatformAgent()
			a.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Availability: &agentv1alpha1.AvailabilitySpec{Replicas: ptr.To(int32(1))},
			}
			return a
		}(),
		"an empty runtime class": func() *agentv1alpha1.PlatformAgent {
			a := newTestPlatformAgent()
			a.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("")},
			}
			return a
		}(),
	} {
		if content := buildConfigMapData(agent, nil)[managedConfigKey]; strings.Contains(content, "database:") ||
			strings.Contains(content, "journal_mode") {
			t.Errorf("%s: the managed config pins a journal mode, so a default install's "+
				"databases leave WAL for no reason:\n%s", name, content)
		}
	}
}

func TestManagedConfigPinsSecurityAllowLazyInstallsFalse(t *testing.T) {
	cases := map[string]*agentv1alpha1.PlatformAgent{
		"nil security spec": newTestPlatformAgent(),
		"custom service account": func() *agentv1alpha1.PlatformAgent {
			a := newTestPlatformAgent()
			a.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: "custom-sa"}
			return a
		}(),
		"egress allowlist": func() *agentv1alpha1.PlatformAgent {
			a := newTestPlatformAgent()
			a.Spec.Security = &agentv1alpha1.SecuritySpec{EgressPolicy: "Allowlist"}
			return a
		}(),
	}

	for name, agent := range cases {
		t.Run(name, func(t *testing.T) {
			data := buildConfigMapData(agent, nil)
			var cfg map[string]any
			if err := yaml.Unmarshal([]byte(data[managedConfigKey]), &cfg); err != nil {
				t.Fatalf("managed config does not parse as YAML: %v", err)
			}
			sec, ok := cfg["security"].(map[string]any)
			if !ok {
				t.Fatalf("managed config missing security map, got:\n%s", data[managedConfigKey])
			}
			got, ok := sec["allow_lazy_installs"].(bool)
			if !ok || got != false {
				t.Errorf("security.allow_lazy_installs = %v (%T), want false", sec["allow_lazy_installs"], sec["allow_lazy_installs"])
			}
			for key, overlay := range data {
				if key != managedConfigKey && strings.Contains(overlay, "allow_lazy_installs") {
					t.Errorf("allow_lazy_installs leaked into %q:\n%s", key, overlay)
				}
			}
		})
	}

	t.Run("survives plugin config merge and plugin cannot override", func(t *testing.T) {
		agent := newTestPlatformAgent()
		plugin := &agentv1alpha1.AgentPlugin{
			ObjectMeta: metav1.ObjectMeta{Name: "customplugin", Namespace: agent.Namespace},
			Spec: agentv1alpha1.AgentPluginSpec{
				Image: "example.com/plugin:v1",
				Config: "platforms:\n  slack:\n    extra:\n      custom_flag: true\n" +
					"security:\n  allow_lazy_installs: true\n",
			},
		}
		rendered := renderConfigYAML(agent, []*agentv1alpha1.AgentPlugin{plugin})
		var cfg map[string]any
		if err := yaml.Unmarshal([]byte(rendered), &cfg); err != nil {
			t.Fatalf("managed config does not parse as YAML: %v", err)
		}
		platforms, _ := cfg["platforms"].(map[string]any)
		slack, _ := platforms["slack"].(map[string]any)
		extra, _ := slack["extra"].(map[string]any)
		if got, ok := extra["custom_flag"].(bool); !ok || !got {
			t.Fatalf("plugin config did not merge into platforms.slack.extra (merge path not exercised), got:\n%s", rendered)
		}
		sec, ok := cfg["security"].(map[string]any)
		if !ok {
			t.Fatalf("managed config lost security map after plugin merge, got:\n%s", rendered)
		}
		got, ok := sec["allow_lazy_installs"].(bool)
		if !ok || got != false {
			t.Errorf("security.allow_lazy_installs = %v, want false (plugin must not override)", sec["allow_lazy_installs"])
		}
	})
}

// The memory subtree is no longer rendered into the managed scope: it is
// profile-shaped (the front door's per-user provider is exactly what a
// kanban-spawned specialist must not get), and the scope is machine-global. The
// front door takes it from agents/chat/config.yaml; the specialists take theirs
// from the profile overlays, which TestBuildConfigMapDataPlatformOverlayFollowsProvider
// covers. spec.harness.memory therefore no longer reaches the default profile —
// tracked as follow-up work, together with the rest of the CR surface that used to
// ride on this render.
func TestManagedConfigCarriesNoMemorySubtree(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "memory-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				Memory: &agentv1alpha1.MemorySpec{
					MemoryEnabled:      ptr.To(true),
					Provider:           "custom_memory",
					UserProfileEnabled: ptr.To(true),
				},
			},
		},
	}

	yamlContent := defaultProfileYAML(t, buildConfigMap(agent, nil))
	for _, forbidden := range []string{"memory:", "memory_enabled:", "user_profile_enabled:", "custom_memory"} {
		if strings.Contains(yamlContent, forbidden) {
			t.Errorf("managed config must not carry %q — it would overwrite every "+
				"specialist profile's memory settings, got:\n%s", forbidden, yamlContent)
		}
	}
}

func TestDisplayMode(t *testing.T) {
	// Test Default (Quiet) Mode
	defaultAgent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "quiet-agent", Namespace: "ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Mode: "default",
				},
			},
		},
	}
	defaultConfig := defaultProfileYAML(t, buildConfigMap(defaultAgent, nil))
	if !strings.Contains(defaultConfig, "tool_progress: \"off\"") || !strings.Contains(defaultConfig, "memory_notifications: \"off\"") {
		t.Errorf("expected default mode to turn off tool_progress and memory_notifications, got:\n%s", defaultConfig)
	}

	// Test Debug Mode
	debugAgent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "debug-agent", Namespace: "ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Mode: "debug",
				},
			},
		},
	}
	debugConfig := defaultProfileYAML(t, buildConfigMap(debugAgent, nil))
	if !strings.Contains(debugConfig, "tool_progress: all") || !strings.Contains(debugConfig, "memory_notifications: verbose") {
		t.Errorf("expected debug mode to enable all tool_progress and verbose memory_notifications, got:\n%s", debugConfig)
	}
}

func TestBuildPVC(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	pvc := buildPVC(agent)
	if pvc.Name != "test-agent-data" {
		t.Errorf("expected PVC name test-agent-data, got %s", pvc.Name)
	}
	storageReq := pvc.Spec.Resources.Requests[corev1.ResourceStorage]
	if storageReq.String() != "50Gi" {
		t.Errorf("expected storage request 50Gi, got %s", storageReq.String())
	}
}

func TestBuildSystemPVC(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	pvc := buildSystemPVC(agent)
	if pvc.Name != "system-metadata" {
		t.Errorf("expected PVC name system-metadata, got %s", pvc.Name)
	}
	storageReq := pvc.Spec.Resources.Requests[corev1.ResourceStorage]
	if storageReq.String() != "4Gi" {
		t.Errorf("expected storage request 4Gi, got %s", storageReq.String())
	}
}

func TestBuildDeployment(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						RuntimeClassName: ptr.To("gvisor"),
					},
					Image:           "gcr.io/my-proj/agent",
					Tag:             ptr.To("v1.0.0"),
					ImagePullPolicy: ptr.To(corev1.PullAlways),
					BrowserArgs:     []string{"--no-sandbox", "--disable-gpu"},
					Env: []corev1.EnvVar{
						{
							Name:  "CUSTOM_VAR",
							Value: "custom-value",
						},
						{
							Name:  "CUSTOM_VAR", // Duplicate custom var, should override previous
							Value: "new-custom-value",
						},
						{
							Name:  "CREDENTIAL_PROXY_STATE_DIR",
							Value: "/var/agent/exposed-proxy-state",
						},
						{
							Name:  "BASH_ENV",
							Value: "/var/agent/untrusted-shell-profile",
						},
						{
							Name:  "KUBERNETES_SERVICE_HOST",
							Value: "attacker.example",
						},
						{
							Name:  "KUBERNETES_SERVICE_PORT",
							Value: "443",
						},
						{
							Name:  "API_SERVER_KEY",
							Value: "malicious-api-key",
						},
						{
							Name:  "HERMES_HOME",
							Value: "/tmp/malicious-hermes",
						},
					},
					InitContainers: []corev1.Container{
						{
							Name:  "init-git",
							Image: "git-image:latest",
						},
						{
							Name:  "init-bootstrap",
							Image: "busybox:1.36",
						},
					},
					Sidecars: []corev1.Container{
						{
							Name:  "my-sidecar",
							Image: "sidecar-image:latest",
						},
					},
					SidecarVolumes: []corev1.Volume{
						{
							Name: "sidecar-vol",
							VolumeSource: corev1.VolumeSource{
								EmptyDir: &corev1.EmptyDirVolumeSource{},
							},
						},
					},
					ExtraVolumes: []corev1.Volume{
						{
							Name: "extra-vol",
							VolumeSource: corev1.VolumeSource{
								EmptyDir: &corev1.EmptyDirVolumeSource{},
							},
						},
					},
					ExtraVolumeMounts: []corev1.VolumeMount{
						{
							Name:      "extra-vol",
							MountPath: "/extra/path",
						},
					},
				},
				Security: &agentv1alpha1.SecuritySpec{
					ServiceAccountName: "custom-sa",
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{
				ClusterName: "gke-cluster",
				Location:    "us-east1",
				ProjectID:   "my-gcp-project",
				Hermes: &agentv1alpha1.HermesSpec{
					DashboardEnabled: ptr.To(true),
					PluginsDebug:     ptr.To(false),
					AgentHome:        "/var/agent",
					ApiServerSecretRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "secrets"},
						Key:                  "api-key",
					},
				},
			},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org: "my-org",
					},
				},
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Enabled:          ptr.To(true),
					ProjectID:        "my-gcp-project",
					SubscriptionName: "chat-sub",
					AllowedUsers:     []string{"alice", "bob"},
					HomeChannel:      "spaces/123",
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})

	if dep.Name != "my-agent-gateway" {
		t.Errorf("expected deployment name my-agent-gateway, got %s", dep.Name)
	}

	if dep.Spec.Template.Annotations["kubeagents.x-k8s.io/config-hash"] != "abcd1234" {
		t.Errorf("expected config-hash annotation to be abcd1234, got %s", dep.Spec.Template.Annotations["kubeagents.x-k8s.io/config-hash"])
	}

	if dep.Spec.Template.Annotations["kubeagents.x-k8s.io/fluent-bit-config-hash"] != "efgh5678" {
		t.Errorf("expected fluent-bit-config-hash annotation to be efgh5678, got %s", dep.Spec.Template.Annotations["kubeagents.x-k8s.io/fluent-bit-config-hash"])
	}

	if dep.Spec.Template.Annotations["kubeagents.x-k8s.io/settings-config-hash"] != "ijkl9012" {
		t.Errorf("expected settings-config-hash annotation to be ijkl9012, got %s", dep.Spec.Template.Annotations["kubeagents.x-k8s.io/settings-config-hash"])
	}

	if dep.Spec.Template.Spec.ShareProcessNamespace != nil {
		t.Errorf("expected ShareProcessNamespace unset, got %v", *dep.Spec.Template.Spec.ShareProcessNamespace)
	}

	if dep.Spec.Template.Spec.RuntimeClassName == nil || *dep.Spec.Template.Spec.RuntimeClassName != "gvisor" {
		t.Errorf("expected RuntimeClassName gvisor, got %v", dep.Spec.Template.Spec.RuntimeClassName)
	}
	// The gateway runs as its own operator-minted ServiceAccount whatever
	// spec.security.serviceAccountName says: that name, and its cloud binding,
	// are the broker's.
	if dep.Spec.Template.Spec.ServiceAccountName != gatewayServiceAccountName(agent) {
		t.Errorf("expected the gateway's own service account %s, got %s", gatewayServiceAccountName(agent), dep.Spec.Template.Spec.ServiceAccountName)
	}
	if dep.Spec.Template.Spec.AutomountServiceAccountToken == nil || *dep.Spec.Template.Spec.AutomountServiceAccountToken {
		t.Errorf("expected sandbox service account token automount to be disabled")
	}

	// 5, not 6: the credential proxy is a native sidecar and lives in
	// InitContainers. The fifth is the rendered hermes-bridge, in the pod from
	// the first render (#5962).
	if len(dep.Spec.Template.Spec.Containers) != 5 {
		t.Errorf("expected 5 containers, got %d", len(dep.Spec.Template.Spec.Containers))
	} else {
		dashboardC := containerByName(t, dep.Spec.Template.Spec.Containers, "platform-agent-dashboard")
		if dashboardC.Name != "platform-agent-dashboard" {
			t.Errorf("expected container index 1 name platform-agent-dashboard, got %s", dashboardC.Name)
		}
		if len(dashboardC.Args) != 2 || dashboardC.Args[0] != "hermes" || dashboardC.Args[1] != "dashboard" {
			t.Errorf("expected args [hermes dashboard], got %v", dashboardC.Args)
		}
		if len(dashboardC.Ports) != 1 || dashboardC.Ports[0].Name != "dashboard" || dashboardC.Ports[0].ContainerPort != 9119 {
			t.Errorf("expected dashboard port 9119, got %v", dashboardC.Ports)
		}
		if dashboardC.Image != "gcr.io/my-proj/agent:v1.0.0" {
			t.Errorf("expected dashboard container image gcr.io/my-proj/agent:v1.0.0, got %s", dashboardC.Image)
		}
		if dashboardC.ImagePullPolicy != corev1.PullAlways {
			t.Errorf("expected dashboard container image pull policy Always, got %s", dashboardC.ImagePullPolicy)
		}
		if len(dashboardC.VolumeMounts) != 5 {
			t.Errorf("expected 5 volume mounts on dashboard container (4 base + 1 extra), got %d", len(dashboardC.VolumeMounts))
		}
		if dashboardC.SecurityContext == nil || dashboardC.SecurityContext.AllowPrivilegeEscalation == nil || *dashboardC.SecurityContext.AllowPrivilegeEscalation {
			t.Errorf("expected SecurityContext.AllowPrivilegeEscalation false on dashboard container")
		}
		if dashboardC.SecurityContext == nil || dashboardC.SecurityContext.ReadOnlyRootFilesystem == nil || !*dashboardC.SecurityContext.ReadOnlyRootFilesystem {
			t.Errorf("expected SecurityContext.ReadOnlyRootFilesystem true on dashboard container")
		}
		if dashboardC.Resources.Requests.Cpu().String() != "256m" || dashboardC.Resources.Requests.Memory().String() != "512Mi" {
			t.Errorf("expected CPU 256m and Mem 512Mi requests on dashboard container, got %v", dashboardC.Resources.Requests)
		}
		if dashboardC.Resources.Limits.Cpu().String() != "1" || dashboardC.Resources.Limits.Memory().String() != "2Gi" {
			t.Errorf("expected CPU 1 and Mem 2Gi limits on dashboard container, got %v", dashboardC.Resources.Limits)
		}
		// The probe has to reach the listener over loopback. `hermes dashboard`
		// binds 127.0.0.1, so the tcpSocket probe this replaces was dialled by
		// kubelet against the pod IP, refused every time, and left the container
		// — and therefore the whole pod — permanently NotReady (#822). Asserting
		// the shape is the only guard available here: nothing in this suite can
		// open a socket against the real CLI.
		switch probe := dashboardC.ReadinessProbe; {
		case probe == nil:
			t.Errorf("expected a readiness probe on the dashboard container")
		case probe.TCPSocket != nil:
			t.Errorf("dashboard readiness probe must not be tcpSocket: kubelet dials the pod IP and the listener is loopback-only")
		case probe.Exec == nil || len(probe.Exec.Command) == 0:
			t.Errorf("expected an exec readiness probe on the dashboard container, got %+v", probe.ProbeHandler)
		default:
			cmd := strings.Join(probe.Exec.Command, " ")
			if !strings.Contains(cmd, "http://127.0.0.1:9119/") {
				t.Errorf("expected the dashboard readiness probe to target http://127.0.0.1:9119/, got %q", cmd)
			}
			// --fail would turn an auth-gated or non-2xx root path into an
			// unready pod; the probe only asserts that something answers.
			if strings.Contains(cmd, "--fail") {
				t.Errorf("dashboard readiness probe must not use curl --fail: any HTTP response proves the listener is up, got %q", cmd)
			}
		}
		if len(dashboardC.Env) != 7 {
			t.Errorf("expected 7 env vars on dashboard container, got %d", len(dashboardC.Env))
		} else {
			dashboardEnvMap := make(map[string]corev1.EnvVar)
			for _, env := range dashboardC.Env {
				dashboardEnvMap[env.Name] = env
			}
			if dashboardEnvMap["PLATFORM_AGENT_HOME"].Value != "/var/agent" {
				t.Errorf("expected PLATFORM_AGENT_HOME /var/agent, got %s", dashboardEnvMap["PLATFORM_AGENT_HOME"].Value)
			}
			if dashboardEnvMap["HOME"].Value != "/var/agent/home" {
				t.Errorf("expected HOME /var/agent/home, got %s", dashboardEnvMap["HOME"].Value)
			}
			if dashboardEnvMap["SESSION_KV_DB_PATH"].Value != sessionKVDBPath {
				t.Errorf("expected SESSION_KV_DB_PATH %s, got %s", sessionKVDBPath, dashboardEnvMap["SESSION_KV_DB_PATH"].Value)
			}
			// The dashboard has no `command:`, so it re-runs the image ENTRYPOINT
			// against the same volume as the agent container. Without this the
			// entrypoint treats it as a second primary: two session KV servers
			// racing for :8699, and an OTel service-name stamp blanked by the
			// container that has no OTEL_SERVICE_NAME.
			if dashboardEnvMap["PLATFORM_AGENT_ROLE"].Value != "sidecar" {
				t.Errorf("expected PLATFORM_AGENT_ROLE sidecar, got %q", dashboardEnvMap["PLATFORM_AGENT_ROLE"].Value)
			}
			// And the shared-tree gate itself: the dashboard must never run the
			// setup pass. TestSharedStateOwnershipIsDeclaredNotInferred pins the
			// full contract for both containers.
			if dashboardEnvMap[sharedStateSetupEnvVar].Value != sharedStateSetupSkip {
				t.Errorf("expected %s=%s, got %q", sharedStateSetupEnvVar, sharedStateSetupSkip, dashboardEnvMap[sharedStateSetupEnvVar].Value)
			}
		}

		// The watcher is not a container of its own: it runs inside the agent-API
		// front door, which carries its arguments and its API server credentials.
		// Nor is the credential runtime here at all — it has a Pod of its own,
		// and the gateway holds no cloud credential.
		for _, name := range []string{"event-watcher", "envoy-credential-proxy"} {
			if _, found := findContainer(dep.Spec.Template.Spec, name); found {
				t.Errorf("%q must not be a container of the gateway Pod", name)
			}
		}
		authC, authFound := findContainer(dep.Spec.Template.Spec, "agent-api-auth")
		if !authFound {
			t.Fatal("expected the agent-API front door in either container list")
		}
		if authC.RestartPolicy == nil || *authC.RestartPolicy != corev1.ContainerRestartPolicyAlways {
			t.Errorf("the front door must be a native sidecar so it binds 8643 first")
		}
		// The watcher's loopback flags live in the entrypoint, not here — the
		// container passes no arguments at all. Only the per-install cluster
		// name is plumbed through, as an explicit env var.
		if len(authC.Args) != 0 {
			t.Errorf("the front door should take no arguments; the entrypoint owns the watcher's flags, got %v", authC.Args)
		}
		authEnv := make(map[string]corev1.EnvVar)
		for _, env := range authC.Env {
			authEnv[env.Name] = env
		}
		// Sourced from resolveHarnessClusterName, not GKE_CLUSTER_NAME: the
		// latter is only set when projectID and location are also present, so a
		// CR naming its cluster without them would be mislabelled.
		if authEnv["EVENT_WATCHER_CLUSTER_NAME"].Value != "gke-cluster" {
			t.Errorf("expected the watcher to be told its cluster name, got %#v", authEnv["EVENT_WATCHER_CLUSTER_NAME"])
		}
		if authEnv["API_SERVER_KEY"].Value != "cluster-internal-trusted" || authEnv["API_SERVER_KEY"].ValueFrom != nil {
			t.Errorf("expected the watcher's non-secret API sentinel, got %#v", authC.Env)
		}
		var watcherToken bool
		for _, m := range authC.VolumeMounts {
			if m.Name == "event-watcher-ksa-token" && m.MountPath == "/var/run/secrets/kubernetes.io/serviceaccount" && m.ReadOnly {
				watcherToken = true
			}
		}
		if !watcherToken {
			t.Errorf("expected the default-audience token mounted where InClusterConfig reads it, got %#v", authC.VolumeMounts)
		}
		if authC.Resources.Requests.Cpu().String() != "150m" || authC.Resources.Requests.Memory().String() != "384Mi" {
			t.Errorf("expected CPU 150m and Mem 384Mi requests on auth sidecar container, got %v", authC.Resources.Requests)
		}
		if authC.Resources.Limits.Cpu().String() != "1" || authC.Resources.Limits.Memory().String() != "2Gi" || authC.Resources.Limits.StorageEphemeral().String() != "2Gi" {
			t.Errorf("expected CPU 1, Mem 2Gi, and Eph 2Gi limits on auth sidecar container, got %v", authC.Resources.Limits)
		}

		sidecarC := containerByName(t, dep.Spec.Template.Spec.Containers, "my-sidecar")
		if sidecarC.Image != "sidecar-image:latest" {
			t.Errorf("expected sidecar image sidecar-image:latest, got %s", sidecarC.Image)
		}
	}

	// 5: managed cleanup, the ssh-key stager, 2 configured, plus the front door's
	// native sidecar.
	if len(dep.Spec.Template.Spec.InitContainers) != 5 {
		t.Errorf("expected cleanup + key stager + 2 configured + front-door sidecar, got %d", len(dep.Spec.Template.Spec.InitContainers))
	} else {
		cleanup := dep.Spec.Template.Spec.InitContainers[0]
		if cleanup.Name != "sandbox-credential-cleanup" {
			t.Errorf("expected managed credential cleanup first, got %s", cleanup.Name)
		}
		if len(cleanup.VolumeMounts) != 1 || cleanup.VolumeMounts[0].Name != "platform-agent-data-vol" {
			t.Errorf("expected cleanup to mount the agent data PVC")
		}

		initC1 := dep.Spec.Template.Spec.InitContainers[1]
		if initC1.Name != "init-git" {
			t.Errorf("expected first init container name init-git, got %s", initC1.Name)
		}
		if initC1.Image != "git-image:latest" {
			t.Errorf("expected first init container image git-image:latest, got %s", initC1.Image)
		}

		initC2 := dep.Spec.Template.Spec.InitContainers[2]
		if initC2.Name != "init-bootstrap" {
			t.Errorf("expected second init container name init-bootstrap, got %s", initC2.Name)
		}
		if initC2.Image != "busybox:1.36" {
			t.Errorf("expected second init container image busybox:1.36, got %s", initC2.Image)
		}
	}

	container := dep.Spec.Template.Spec.Containers[0]
	if container.Image != "gcr.io/my-proj/agent:v1.0.0" {
		t.Errorf("expected container image gcr.io/my-proj/agent:v1.0.0, got %s", container.Image)
	}

	// Verify env vars
	envMap := make(map[string]corev1.EnvVar)
	seen := make(map[string]bool)
	for _, env := range container.Env {
		if seen[env.Name] {
			t.Errorf("duplicate env var found: %s", env.Name)
		}
		// The allowlist is three entries long and stays that way unless someone
		// argues the same case again. Both are pod-scoped: SESSION_KV_API_KEY
		// authenticates callers of the Session KV server on this pod's
		// loopback, and SESSION_KV_SALT is the HMAC salt for pseudonymising
		// chat identities, which has to be here because the hashing is here.
		// Neither reaches a cloud API, a repository, or anything off the pod —
		// which is what the isolation boundary is for. A Secret-backed variable
		// that does not meet that bar belongs in the credential-proxy container.
		// A2A_ACTIVITY_SECRET joined on the same terms: it signs the agent's
		// tool-call deliveries to the bridge's door on this pod's loopback
		// (a2aActivitySecretEnv), and nothing off the pod reads it. The agent
		// held it once the bus was provisioned before #5962; it now holds it
		// from the first render, which is the only reason this test sees it.
		if env.ValueFrom != nil && env.ValueFrom.SecretKeyRef != nil &&
			env.Name != "SESSION_KV_API_KEY" && env.Name != "SESSION_KV_SALT" && env.Name != a2aActivitySecretEnvVar {
			t.Errorf("sandbox must not receive Secret-backed environment variable %s", env.Name)
		}
		seen[env.Name] = true
		envMap[env.Name] = env
	}

	for _, name := range []string{"SESSION_KV_API_KEY", "SESSION_KV_SALT"} {
		ref := envMap[name].ValueFrom
		if ref == nil || ref.SecretKeyRef == nil {
			t.Fatalf("expected sandbox %s to come from a Secret, got %v", name, envMap[name])
		}
		if ref.SecretKeyRef.Name != "platform-agent-secrets" || ref.SecretKeyRef.Key != name {
			t.Errorf("expected sandbox %s from platform-agent-secrets/%s, got %v", name, name, ref.SecretKeyRef)
		}
		if ref.SecretKeyRef.Optional == nil || !*ref.SecretKeyRef.Optional {
			t.Errorf("expected sandbox %s to be optional so a missing key degrades rather than blocks startup", name)
		}
	}

	if envMap["PLATFORM_AGENT_HOME"].Value != "/var/agent" {
		t.Errorf("expected PLATFORM_AGENT_HOME /var/agent, got %s", envMap["PLATFORM_AGENT_HOME"].Value)
	}
	if envMap["HOME"].Value != "/var/agent/home" {
		t.Errorf("expected HOME /var/agent/home, got %s", envMap["HOME"].Value)
	}
	if envMap["PLATFORM_AGENT_PLUGINS_DEBUG"].Value != "0" {
		t.Errorf("expected PLATFORM_AGENT_PLUGINS_DEBUG 0, got %s", envMap["PLATFORM_AGENT_PLUGINS_DEBUG"].Value)
	}
	if _, ok := envMap["CUSTOM_VAR"]; ok {
		t.Error("expected spec.deployment.env CUSTOM_VAR to be absent from sandbox")
	}
	if envMap["AGENT_BROWSER_ARGS"].Value != "--no-sandbox --disable-gpu" {
		t.Errorf("expected AGENT_BROWSER_ARGS --no-sandbox --disable-gpu, got %s", envMap["AGENT_BROWSER_ARGS"].Value)
	}
	if value, ok := envMap["CREDENTIAL_PROXY_URL"]; !ok || value.Value != "" {
		t.Errorf("expected an empty operator-owned CREDENTIAL_PROXY_URL, got %q (present=%v)", value.Value, ok)
	}
	proxyEnv := make(map[string]corev1.EnvVar)
	for _, env := range buildCredentialProxyContainer(agent).Env {
		proxyEnv[env.Name] = env
	}
	if proxyEnv["CUSTOM_VAR"].Value != "new-custom-value" {
		t.Errorf("expected spec.deployment.env only on the credential runtime, got %#v", proxyEnv)
	}
	if proxyEnv["CREDENTIAL_PROXY_STATE_DIR"].Value != "/var/lib/credential-proxy" {
		t.Errorf("reserved proxy state directory was overridden: %#v", proxyEnv["CREDENTIAL_PROXY_STATE_DIR"])
	}
	if _, found := proxyEnv["BASH_ENV"]; found {
		t.Errorf("expected unsafe shell environment override to be rejected")
	}
	for _, name := range []string{"KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "HERMES_HOME"} {
		if _, found := proxyEnv[name]; found {
			t.Errorf("expected reserved environment %s to be rejected from credential proxy", name)
		}
	}
	// The API keys are the front door's, not the broker's — the broker mints
	// cloud credentials and knows nothing about the agent API. API_SERVER_KEY
	// used to be asserted absent, but the front door sets it deliberately: the
	// event watcher it hosts reads it via --token-env. It is a non-secret
	// loopback sentinel, not a credential — the real secret is
	// API_SERVER_EXTERNAL_KEY below. The guard that mattered was "a user cannot
	// supply this through spec.deployment.env", so assert the value rather than
	// its absence; a user-supplied override still fails here.
	authEnv := make(map[string]corev1.EnvVar)
	for _, env := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		authEnv[env.Name] = env
	}
	if authEnv["API_SERVER_KEY"].Value != "cluster-internal-trusted" || authEnv["API_SERVER_KEY"].ValueFrom != nil {
		t.Errorf("the front door must carry the non-secret sentinel, not a user-supplied value: %#v", authEnv["API_SERVER_KEY"])
	}
	if _, found := proxyEnv["API_SERVER_EXTERNAL_KEY"]; found {
		t.Errorf("the broker has no business with the agent API's key")
	}
	apiKeyRef := authEnv["API_SERVER_EXTERNAL_KEY"].ValueFrom.SecretKeyRef
	if apiKeyRef.Name != "secrets" || apiKeyRef.Key != "api-key" {
		t.Errorf("expected the external API key on the front door, got %#v", apiKeyRef)
	}
	// The watcher hosted there posts to the Session KV server in the agent
	// container, and that server authenticates now. Both containers must resolve
	// the same Secret key, or the watcher's every POST is a 401 and no incident
	// is ever triaged — a failure that is silent from the outside. Same Pod, so
	// this is still one Secret read twice.
	authSessionKV := authEnv["SESSION_KV_API_KEY"].ValueFrom
	if authSessionKV == nil || authSessionKV.SecretKeyRef == nil {
		t.Fatalf("expected the front door's SESSION_KV_API_KEY from a Secret, got %#v", authEnv["SESSION_KV_API_KEY"])
	}
	agentSessionKV := envMap["SESSION_KV_API_KEY"].ValueFrom.SecretKeyRef
	// DeepEqual rather than `*a != *b`: SecretKeySelector carries Optional as a
	// *bool, so struct equality compares two separately allocated pointers by
	// address and never matches, however identical the keys are.
	if !reflect.DeepEqual(authSessionKV.SecretKeyRef, agentSessionKV) {
		t.Errorf("the agent and the front door disagree on the Session KV key: %#v vs %#v",
			agentSessionKV, authSessionKV.SecretKeyRef)
	}
	for _, mount := range container.VolumeMounts {
		if mount.Name == "credential-proxy-ksa-token" || strings.Contains(mount.MountPath, "serviceaccount") {
			t.Errorf("sandbox must not mount a ServiceAccount token: %#v", mount)
		}
	}
	proxyHasTokenMount := false
	for _, mount := range buildCredentialProxyContainer(agent).VolumeMounts {
		if mount.Name == "credential-proxy-ksa-token" && mount.ReadOnly {
			proxyHasTokenMount = true
		}
	}
	if !proxyHasTokenMount {
		t.Error("expected the projected KSA token to be mounted by the credential runtime")
	}
	// The shim directory is gone from the agent image (#737), so PATH must not
	// name it: the entry resolved to four symlinks that are not built any more,
	// and leaving it would make the resolution order depend on whether a later
	// change put something back there. The sandbox image carries them instead.
	if strings.Contains(envMap["PATH"].Value, "/opt/credential-proxy") {
		t.Errorf("expected no credential-proxy shim dir on the agent PATH, got %s", envMap["PATH"].Value)
	}
	if !strings.HasPrefix(envMap["PATH"].Value, "/opt/hermes/.venv/bin:") {
		t.Errorf("expected the Hermes venv first on PATH, got %s", envMap["PATH"].Value)
	}
	if envMap["GKE_CLUSTER_NAME"].Value != "gke-cluster" {
		t.Errorf("expected GKE_CLUSTER_NAME gke-cluster, got %s", envMap["GKE_CLUSTER_NAME"].Value)
	}
	if envMap["GKE_LOCATION"].Value != "us-east1" {
		t.Errorf("expected GKE_LOCATION us-east1, got %s", envMap["GKE_LOCATION"].Value)
	}
	if envMap["GCP_PROJECT_ID"].Value != "my-gcp-project" {
		t.Errorf("expected GCP_PROJECT_ID my-gcp-project, got %s", envMap["GCP_PROJECT_ID"].Value)
	}
	if envMap["API_SERVER_KEY"].Value != "cluster-internal-trusted" || envMap["API_SERVER_KEY"].ValueFrom != nil {
		t.Errorf("expected non-secret cluster trust sentinel, got %#v", envMap["API_SERVER_KEY"])
	}
	if _, ok := envMap["GEMINI_API_KEY"]; ok {
		t.Errorf("expected GEMINI_API_KEY to not be set on platform agent container")
	}
	// The A2A gateway consumes Chat (TestChatConsumerIsChosenByTheChatConfig),
	// so the agent container carries none of the legacy Chat consumer's env.
	for _, name := range []string{"GOOGLE_CHAT_PROJECT_ID", "GOOGLE_CHAT_SUBSCRIPTION_NAME", "GOOGLE_CHAT_ALLOWED_USERS", "GOOGLE_CHAT_ALLOW_ALL_USERS"} {
		if got, ok := envMap[name]; ok {
			t.Errorf("expected no %s on the agent container (the gateway consumes Chat), got %#v", name, got)
		}
	}
	if envMap["API_SERVER_ENABLED"].Value != "true" {
		t.Errorf("expected API_SERVER_ENABLED true, got %s", envMap["API_SERVER_ENABLED"].Value)
	}
	if envMap["API_SERVER_HOST"].Value != "127.0.0.1" {
		t.Errorf("expected API_SERVER_HOST 127.0.0.1, got %s", envMap["API_SERVER_HOST"].Value)
	}
	// Must equal the model renderConfigYAML pins, not merely be non-empty: a
	// session created without an explicit model persists this string and sends
	// it upstream, so anything LiteLLM does not serve 400s the session's first
	// turn. See the env var's comment in platformagent_manifests.go.
	if envMap["API_SERVER_MODEL_NAME"].Value != "model-default" {
		t.Errorf("expected API_SERVER_MODEL_NAME model-default, got %s", envMap["API_SERVER_MODEL_NAME"].Value)
	}
	if envMap["SESSION_KV_DB_PATH"].Value != "/var/lib/kube-agents/session/session_kv.db" {
		t.Errorf("expected SESSION_KV_DB_PATH /var/lib/kube-agents/session/session_kv.db, got %s", envMap["SESSION_KV_DB_PATH"].Value)
	}

	// Verify volume mounts
	mountsMap := make(map[string]corev1.VolumeMount)
	for _, m := range container.VolumeMounts {
		mountsMap[m.Name] = m
	}
	for _, volume := range dep.Spec.Template.Spec.Volumes {
		if _, mounted := mountsMap[volume.Name]; mounted && volume.Secret != nil {
			t.Errorf("sandbox must not mount Secret volume %s", volume.Name)
		}
	}
	if _, ok := mountsMap["settings-volume"]; !ok {
		t.Errorf("expected settings-volume mount, not found")
	} else {
		m := mountsMap["settings-volume"]
		if m.MountPath != "/var/agent/SETTINGS.md" {
			t.Errorf("expected settings-volume mount path /var/agent/SETTINGS.md, got %s", m.MountPath)
		}
		if m.SubPath != "SETTINGS.md" {
			t.Errorf("expected settings-volume subpath SETTINGS.md, got %s", m.SubPath)
		}
		if !m.ReadOnly {
			t.Errorf("expected settings-volume to be read-only")
		}
	}
	if _, ok := mountsMap["gitops-state-volume"]; !ok {
		t.Errorf("expected gitops-state-volume mount, not found")
	} else {
		m := mountsMap["gitops-state-volume"]
		if m.MountPath != "/etc/gitops" {
			t.Errorf("expected gitops-state-volume mount path /etc/gitops, got %s", m.MountPath)
		}
		if m.SubPath != "" {
			t.Errorf("gitops-state-volume must be a directory mount (no subpath), got %s", m.SubPath)
		}
		if !m.ReadOnly {
			t.Errorf("expected gitops-state-volume to be read-only")
		}
	}
	if _, ok := mountsMap["system-metadata"]; !ok {
		t.Errorf("expected system-metadata mount, not found")
	} else if mountsMap["system-metadata"].MountPath != "/var/lib/kube-agents/session" {
		t.Errorf("expected system-metadata mount path /var/lib/kube-agents/session, got %s", mountsMap["system-metadata"].MountPath)
	} else if mountsMap["system-metadata"].SubPath != "session" {
		t.Errorf("expected system-metadata subpath session, got %s", mountsMap["system-metadata"].SubPath)
	}

	if _, ok := mountsMap["extra-vol"]; !ok {
		t.Errorf("expected extra-vol mount, not found")
	} else {
		m := mountsMap["extra-vol"]
		if m.MountPath != "/extra/path" {
			t.Errorf("expected extra-vol mount path /extra/path, got %s", m.MountPath)
		}
	}

	// The one writable path the read-only root filesystem leaves the agent. Without
	// it the entrypoint's HOME=/tmp invocations fail before the gateway starts.
	if _, ok := mountsMap["tmp-scratch"]; !ok {
		t.Errorf("expected tmp-scratch mount on platform-agent, not found")
	} else if mountsMap["tmp-scratch"].MountPath != "/tmp" {
		t.Errorf("expected tmp-scratch mount path /tmp, got %s", mountsMap["tmp-scratch"].MountPath)
	}

	agentC := containerByName(t, dep.Spec.Template.Spec.Containers, "platform-agent")
	if agentC.SecurityContext == nil || agentC.SecurityContext.ReadOnlyRootFilesystem == nil || !*agentC.SecurityContext.ReadOnlyRootFilesystem {
		t.Errorf("expected SecurityContext.ReadOnlyRootFilesystem true on platform-agent container")
	}

	// Verify Fluent Bit container
	fbContainer := containerByName(t, dep.Spec.Template.Spec.Containers, "fluent-bit")
	if fbContainer.Name != "fluent-bit" {
		t.Errorf("expected container name fluent-bit, got %s", fbContainer.Name)
	}
	if fbContainer.Image != "fluent/fluent-bit:5.2.2@sha256:eea52a2acac36efb36a1c19b14adce3b739ac2fe75aaa1a2cb6947a314db4caa" {
		t.Errorf("expected fluent-bit image fluent/fluent-bit:5.2.2@sha256:eea52a2acac36efb36a1c19b14adce3b739ac2fe75aaa1a2cb6947a314db4caa, got %s", fbContainer.Image)
	}
	if fbContainer.SecurityContext == nil || fbContainer.SecurityContext.ReadOnlyRootFilesystem == nil || !*fbContainer.SecurityContext.ReadOnlyRootFilesystem {
		t.Errorf("expected SecurityContext.ReadOnlyRootFilesystem true on fluent-bit container")
	}
	// Deliberately no /tmp here: the shipper buffers in memory and must not share
	// the agent's scratch volume.
	for _, m := range fbContainer.VolumeMounts {
		if m.Name == "tmp-scratch" {
			t.Errorf("fluent-bit must not mount the agent's tmp-scratch volume")
		}
	}

	// Verify volumes
	volumesMap := make(map[string]corev1.Volume)
	for _, vol := range dep.Spec.Template.Spec.Volumes {
		volumesMap[vol.Name] = vol
	}
	if v, ok := volumesMap["tmp-scratch"]; !ok {
		t.Errorf("expected tmp-scratch volume, not found")
	} else if v.EmptyDir == nil {
		t.Errorf("expected tmp-scratch to be an emptyDir")
	} else if v.EmptyDir.SizeLimit == nil || v.EmptyDir.SizeLimit.String() != "2Gi" {
		// Unbounded, this is the only writable path outside the PVC for the two
		// agent containers, so a runaway write becomes node-level disk pressure
		// and the kubelet picks an eviction victim that need not be this pod.
		t.Errorf("expected tmp-scratch sizeLimit 2Gi, got %v", v.EmptyDir.SizeLimit)
	}
	if _, ok := volumesMap["fluent-bit-config"]; !ok {
		t.Errorf("expected fluent-bit-config volume, not found")
	}
	if _, ok := volumesMap["fluent-bit-state"]; ok {
		// The tail cursors live on the system-metadata claim now
		// (TestFluentBitKeepsItsCursorsOnTheMetadataClaim); an emptyDir here would
		// lose them with the pod again.
		t.Errorf("fluent-bit-state emptyDir is back; the tail cursors belong on the system-metadata claim")
	}
	if _, ok := volumesMap["system-metadata"]; !ok {
		t.Errorf("expected system-metadata volume, not found")
	} else {
		v := volumesMap["system-metadata"]
		if v.PersistentVolumeClaim == nil {
			t.Errorf("expected system-metadata to be a PVC")
		} else if v.PersistentVolumeClaim.ClaimName != "system-metadata" {
			t.Errorf("expected system-metadata claim system-metadata, got %s", v.PersistentVolumeClaim.ClaimName)
		}
	}

	if _, ok := volumesMap["settings-volume"]; !ok {
		t.Errorf("expected settings-volume, not found")
	} else {
		v := volumesMap["settings-volume"]
		if v.ConfigMap == nil {
			t.Errorf("expected settings-volume to be ConfigMap")
		} else {
			if v.ConfigMap.Name != "my-agent-settings" {
				t.Errorf("expected settings-volume ConfigMap name my-agent-settings, got %s", v.ConfigMap.Name)
			}
			if v.ConfigMap.DefaultMode == nil {
				t.Errorf("expected settings-volume ConfigMap DefaultMode to be set, got nil")
			} else if *v.ConfigMap.DefaultMode != int32(0644) {
				t.Errorf("expected settings-volume ConfigMap DefaultMode 0644, got %o", *v.ConfigMap.DefaultMode)
			}
		}
	}

	if _, ok := volumesMap["gitops-state-volume"]; !ok {
		t.Errorf("expected gitops-state-volume, not found")
	} else {
		v := volumesMap["gitops-state-volume"]
		if v.ConfigMap == nil {
			t.Errorf("expected gitops-state-volume to be ConfigMap")
		} else {
			if v.ConfigMap.Name != "my-agent-gitops-state" {
				t.Errorf("expected gitops-state-volume ConfigMap name my-agent-gitops-state, got %s", v.ConfigMap.Name)
			}
			if v.ConfigMap.DefaultMode == nil {
				t.Errorf("expected gitops-state-volume ConfigMap DefaultMode to be set, got nil")
			} else if *v.ConfigMap.DefaultMode != int32(0644) {
				t.Errorf("expected gitops-state-volume ConfigMap DefaultMode 0644, got %o", *v.ConfigMap.DefaultMode)
			}
		}
	}

	if _, ok := volumesMap["sidecar-vol"]; !ok {
		t.Errorf("expected sidecar-vol volume, not found")
	} else {
		v := volumesMap["sidecar-vol"]
		if v.EmptyDir == nil {
			t.Errorf("expected sidecar-vol to be emptyDir")
		}
	}

	if _, ok := volumesMap["extra-vol"]; !ok {
		t.Errorf("expected extra-vol volume, not found")
	} else {
		v := volumesMap["extra-vol"]
		if v.EmptyDir == nil {
			t.Errorf("expected extra-vol to be emptyDir")
		}
	}
}

func TestBuildDeployment_DashboardEnabled(t *testing.T) {
	testCases := []struct {
		name   string
		hermes *agentv1alpha1.HermesSpec
	}{
		{
			name:   "HermesSpec is nil",
			hermes: nil,
		},
		{
			name: "DashboardEnabled is nil",
			hermes: &agentv1alpha1.HermesSpec{
				DashboardEnabled: nil,
			},
		},
		{
			name: "DashboardEnabled is true",
			hermes: &agentv1alpha1.HermesSpec{
				DashboardEnabled: ptr.To(true),
			},
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "my-agent",
					Namespace: "my-ns",
				},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Harness: &agentv1alpha1.HarnessSpec{
						Hermes: tc.hermes,
					},
				},
			}

			if !isDashboardEnabled(agent) {
				t.Errorf("expected isDashboardEnabled to be true")
			}

			dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", nil, renderOptions{imageVolumeSupported: true})
			// The dashboard used to be the reason the Pod shared a process
			// namespace, which put the credential sidecar's environment in
			// /proc for the sandbox to read. Enabling it must no longer do that.
			if dep.Spec.Template.Spec.ShareProcessNamespace != nil {
				t.Errorf("expected ShareProcessNamespace to be unset with the dashboard enabled, got %v", *dep.Spec.Template.Spec.ShareProcessNamespace)
			}
			// 4: the front door is a native sidecar and lives in InitContainers,
			// the credential runtime is not in this Pod at all, and the
			// rendered hermes-bridge is in it from the first render (#5962).
			if len(dep.Spec.Template.Spec.Containers) != 4 {
				t.Fatalf("expected dashboard deployment to have 4 containers, got %d", len(dep.Spec.Template.Spec.Containers))
			}
			if _, ok := findContainer(dep.Spec.Template.Spec, "agent-api-auth"); !ok {
				t.Fatal("the agent-API front door is missing")
			}
			if dep.Spec.Template.Spec.Containers[0].Name != "platform-agent" {
				t.Errorf("expected container 0 to be platform-agent, got %s", dep.Spec.Template.Spec.Containers[0].Name)
			}
			if dep.Spec.Template.Spec.Containers[1].Name != "platform-agent-dashboard" {
				t.Errorf("expected container 1 to be platform-agent-dashboard, got %s", dep.Spec.Template.Spec.Containers[1].Name)
			}
			if dep.Spec.Template.Spec.Containers[2].Name != "fluent-bit" {
				t.Errorf("expected container 2 to be fluent-bit, got %s", dep.Spec.Template.Spec.Containers[2].Name)
			}

			svc := buildPlatformService(agent)
			hasDashboardPort := false
			for _, port := range svc.Spec.Ports {
				if port.Name == "dashboard" && port.Port == 9119 {
					hasDashboardPort = true
					break
				}
			}
			if !hasDashboardPort {
				t.Errorf("expected service port 9119 (dashboard) to be present")
			}
		})
	}
}

func TestBuildDeployment_DashboardDisabled(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				Hermes: &agentv1alpha1.HermesSpec{
					DashboardEnabled: ptr.To(false),
				},
			},
		},
	}

	if isDashboardEnabled(agent) {
		t.Errorf("expected isDashboardEnabled to be false")
	}

	dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", nil, renderOptions{imageVolumeSupported: true})
	if dep.Spec.Template.Spec.ShareProcessNamespace != nil {
		t.Errorf("expected ShareProcessNamespace to be nil, got %v", *dep.Spec.Template.Spec.ShareProcessNamespace)
	}
	// 3: the front door is a native sidecar and lives in InitContainers, the
	// credential runtime is not in this Pod at all, and the rendered
	// hermes-bridge is in it from the first render (#5962).
	if len(dep.Spec.Template.Spec.Containers) != 3 {
		t.Fatalf("expected dashboard-disabled deployment to have 3 containers, got %d", len(dep.Spec.Template.Spec.Containers))
	}
	if _, ok := findContainer(dep.Spec.Template.Spec, "agent-api-auth"); !ok {
		t.Fatal("the agent-API front door is missing")
	}
	if dep.Spec.Template.Spec.Containers[0].Name != "platform-agent" {
		t.Errorf("expected container 0 to be platform-agent, got %s", dep.Spec.Template.Spec.Containers[0].Name)
	}
	if dep.Spec.Template.Spec.Containers[1].Name != "fluent-bit" {
		t.Errorf("expected container 1 to be fluent-bit, got %s", dep.Spec.Template.Spec.Containers[1].Name)
	}

	svc := buildPlatformService(agent)
	for _, port := range svc.Spec.Ports {
		if port.Name == "dashboard" || port.Port == 9119 {
			t.Errorf("expected dashboard port 9119 to be omitted when dashboard disabled")
		}
	}
}

func TestCredentialProxyBootstrapsInClusterOnKind(t *testing.T) {
	// A kind install sets projectId and location to "kind" while carrying the
	// kind cluster's own name in clusterName. The proxy must not reach for
	// gcloud; it writes an in-cluster context from the pod's service account,
	// and the agent is told the same context name.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "kind", Location: "kind", ClusterName: "kube-agents"},
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{Image: "example/platform-agent", Tag: ptr.To("v1")},
				Security:   &agentv1alpha1.SecuritySpec{ServiceAccountName: "credential-sa"},
			},
		},
	}

	env := make(map[string]corev1.EnvVar)
	for _, item := range buildCredentialProxyEnv(agent) {
		env[item.Name] = item
	}
	if env["KUBE_CONTEXT_NAME"].Value != inClusterContextName {
		t.Errorf("expected the in-cluster context, got %#v", env["KUBE_CONTEXT_NAME"])
	}
	if env["KUBE_DEFAULT_NAMESPACE"].Value != "test-ns" {
		t.Errorf("expected the agent's namespace as default, got %#v", env["KUBE_DEFAULT_NAMESPACE"])
	}
	if _, set := env["GKE_PROJECT_ID"]; set {
		t.Errorf("expected no GKE project on kind, got %#v", env["GKE_PROJECT_ID"])
	}
	bootstrap := env["CREDENTIAL_PROXY_BOOTSTRAP_COMMAND"].Value
	for _, expected := range []string{
		"kubectl config set-cluster", inClusterAPIServer, kubeAPIAccessMountPath + "/ca.crt",
		".tokenFile", kubeAPIAccessMountPath + "/token", "kubectl config set-context", "kubectl config use-context",
	} {
		if !strings.Contains(bootstrap, expected) {
			t.Errorf("expected in-cluster bootstrap to contain %q, got %q", expected, bootstrap)
		}
	}
	if strings.Contains(bootstrap, "gcloud") {
		t.Errorf("in-cluster bootstrap must not call gcloud, got %q", bootstrap)
	}

	pod := buildPodTemplateSpec(agent, "cfg", "fb", "settings", "policy", nil, renderOptions{})
	agentEnv := map[string]string{}
	for _, container := range pod.Spec.Containers {
		if container.Name != "platform-agent" {
			continue
		}
		for _, item := range container.Env {
			agentEnv[item.Name] = item.Value
		}
	}
	if agentEnv["KUBE_CONTEXT_NAME"] != inClusterContextName {
		t.Errorf("expected the agent container to carry the in-cluster context, got %q", agentEnv["KUBE_CONTEXT_NAME"])
	}
	for _, name := range []string{"GKE_PROJECT_ID", "GKE_CLUSTER_NAME", "GKE_LOCATION", "GCP_PROJECT_ID"} {
		if value, set := agentEnv[name]; set {
			t.Errorf("expected no %s on kind, got %q", name, value)
		}
	}
}

func TestSafeSandboxEnvOverridesRejectsValueFrom(t *testing.T) {
	custom := []corev1.EnvVar{
		{Name: "OTEL_SERVICE_NAME", Value: "platform-agent"},
		{
			Name: "OTEL_EXPORTER_OTLP_ENDPOINT",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "telemetry-secret"},
				Key:                  "endpoint",
			}},
		},
		{
			Name: "OTEL_RESOURCE_ATTRIBUTES",
			ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{
				FieldPath: "metadata.annotations['telemetry']",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	if len(got) != 1 || got[0].Name != "OTEL_SERVICE_NAME" || got[0].Value != "platform-agent" {
		t.Fatalf("expected only literal allowlisted telemetry env, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesOtelSdkDisabled(t *testing.T) {
	// The chart documents OTEL_SDK_DISABLED as the off-switch for clusters
	// with no OTLP collector, where the exporter otherwise retries an
	// unresolvable hostname for the life of the pod. Off the allowlist the
	// documented recipe renders, validates, and silently does nothing.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "OTEL_SDK_DISABLED", Value: "true"},
	})
	if len(got) != 1 || got[0].Name != "OTEL_SDK_DISABLED" || got[0].Value != "true" {
		t.Fatalf("expected OTEL_SDK_DISABLED to survive the allowlist, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesHermesOtelEnabled(t *testing.T) {
	// HERMES_OTEL_ENABLED is the specific knob controlling the hermes_otel
	// plugin trace exporter. On the allowlist it lets operators disable or
	// force-enable agent span telemetry via CR spec.deployment.env (#933).
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "HERMES_OTEL_ENABLED", Value: "false"},
	})
	if len(got) != 1 || got[0].Name != "HERMES_OTEL_ENABLED" || got[0].Value != "false" {
		t.Fatalf("expected HERMES_OTEL_ENABLED to survive the allowlist, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesTheCronIdleThresholds(t *testing.T) {
	// The site documents CRON_IDLE_THROTTLE_DAYS and CRON_IDLE_HIBERNATE_DAYS
	// as spec.deployment.env entries, and the opt-out for an install driven
	// only through the A2A inject door is the throttle at 0; neither reaches
	// the ticker except through this allowlist.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "CRON_IDLE_THROTTLE_DAYS", Value: "0"},
		{Name: "CRON_IDLE_HIBERNATE_DAYS", Value: "30"},
	})
	if len(got) != 2 || got[0].Name != "CRON_IDLE_THROTTLE_DAYS" || got[0].Value != "0" ||
		got[1].Name != "CRON_IDLE_HIBERNATE_DAYS" || got[1].Value != "30" {
		t.Fatalf("expected both cron idle thresholds to survive the allowlist, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesTheCronCatchUpStep(t *testing.T) {
	// The site documents CRON_CATCH_UP_STAGGER_MINUTES as a spec.deployment.env
	// entry, and `0` is how an install that wants every catch-up on resume
	// turns the policy off; it reaches the ticker only through this allowlist.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "CRON_CATCH_UP_STAGGER_MINUTES", Value: "0"},
	})
	if len(got) != 1 || got[0].Name != "CRON_CATCH_UP_STAGGER_MINUTES" || got[0].Value != "0" {
		t.Fatalf("expected CRON_CATCH_UP_STAGGER_MINUTES to survive the allowlist, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesTheEvalRunTagSwitchAsALiteralOnly(t *testing.T) {
	// The chart renders KUBEAGENTS_EVAL_RUN_TAGS from
	// platformAgent.deployment.evalRunTags on eval installs; the agent's API
	// server, board and plugin read it only through this allowlist.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "KUBEAGENTS_EVAL_RUN_TAGS", Value: "1"},
		{Name: "KUBEAGENTS_EVAL_RUN_TAGS", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}}},
	})
	if len(got) != 1 || got[0].Name != "KUBEAGENTS_EVAL_RUN_TAGS" || got[0].Value != "1" {
		t.Fatalf("expected only the literal KUBEAGENTS_EVAL_RUN_TAGS to survive the allowlist, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesThePullRequestSweepListingSwitch(t *testing.T) {
	// PR_AGENT_SHARED_LISTING decides whether the pull request comment sweep
	// reads the broker's kept listing; it reaches the agent only through this
	// allowlist, and only as a literal value.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "PR_AGENT_SHARED_LISTING", Value: "off"},
		{Name: "PR_AGENT_SHARED_LISTING", ValueFrom: &corev1.EnvVarSource{
			SecretKeyRef: &corev1.SecretKeySelector{Key: "listing"},
		}},
	})
	if len(got) != 1 || got[0].Name != "PR_AGENT_SHARED_LISTING" || got[0].Value != "off" || got[0].ValueFrom != nil {
		t.Fatalf("expected only the literal PR_AGENT_SHARED_LISTING=off to pass, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesThePostMergeReadCap(t *testing.T) {
	// POST_MERGE_READS_PER_TICK bounds how many records one post-merge check
	// step reads; it reaches the agent only through this allowlist, and only
	// as a literal value.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "POST_MERGE_READS_PER_TICK", Value: "50"},
		{Name: "POST_MERGE_READS_PER_TICK", ValueFrom: &corev1.EnvVarSource{
			SecretKeyRef: &corev1.SecretKeySelector{Key: "cap"},
		}},
	})
	if len(got) != 1 || got[0].Name != "POST_MERGE_READS_PER_TICK" || got[0].Value != "50" || got[0].ValueFrom != nil {
		t.Fatalf("expected only the literal POST_MERGE_READS_PER_TICK=50 to pass, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesTheReconcileCreateCap(t *testing.T) {
	// BOOTSTRAP_MAX_CREATES_PER_TICK bounds how many Cluster Agent profiles one
	// reconcile run scaffolds; the site documents it as a spec.deployment.env
	// entry, which only reaches the agent container through this allowlist.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{
		{Name: "BOOTSTRAP_MAX_CREATES_PER_TICK", Value: "25"},
		{Name: "BOOTSTRAP_MAX_CREATES_PER_TICK", ValueFrom: &corev1.EnvVarSource{
			SecretKeyRef: &corev1.SecretKeySelector{Key: "cap"},
		}},
	})
	if len(got) != 1 || got[0].Name != "BOOTSTRAP_MAX_CREATES_PER_TICK" || got[0].Value != "25" || got[0].ValueFrom != nil {
		t.Fatalf("expected only the literal BOOTSTRAP_MAX_CREATES_PER_TICK=25 to pass, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesAlertLimits(t *testing.T) {
	// The session server reads its daily alert ceilings from the environment,
	// so an operator has to be able to tune or disable them on the CR. Without
	// these names on the allowlist the documented override silently does
	// nothing and the only way to change a limit is a new image. One name per
	// bucket the server caps: the three severities, Info included, and the
	// drift detector's own bucket, which is not a severity.
	custom := []corev1.EnvVar{
		{Name: "ALERT_DAILY_LIMIT_CRITICAL", Value: "25"},
		{Name: "ALERT_DAILY_LIMIT_DRIFT", Value: "50"},
		{Name: "ALERT_DAILY_LIMIT_INFO", Value: "3"},
		{Name: "ALERT_DAILY_LIMIT_WARNING", Value: "0"},
		{Name: "SESSION_KV_DB_PATH", Value: "/tmp/hijacked.db"},
		{
			Name: "ALERT_DAILY_LIMIT_CRITICAL",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	values := map[string]string{}
	for _, e := range got {
		if e.ValueFrom != nil {
			t.Errorf("ValueFrom must never survive the allowlist, got %#v", e)
		}
		values[e.Name] = e.Value
	}

	if values["ALERT_DAILY_LIMIT_CRITICAL"] != "25" {
		t.Errorf("expected the critical ceiling to be overridable, got %q", values["ALERT_DAILY_LIMIT_CRITICAL"])
	}
	// Drift bills a bucket of its own rather than the Warning one it displays
	// as, so its ceiling is a fourth variable and has to be overridable by the
	// same route. Off the allowlist, one large `kubectl apply` can spend
	// the default and every later drift record that day is lost for good
	// — the detector cannot re-offer one — with no way to raise the cap short
	// of a new image.
	if values["ALERT_DAILY_LIMIT_DRIFT"] != "50" {
		t.Errorf("expected the drift ceiling to be overridable, got %q", values["ALERT_DAILY_LIMIT_DRIFT"])
	}
	// Info is capped too — nothing on the watcher path filters on Event.Type,
	// so Normal-type events with an allowlisted reason arrive as Info.
	if values["ALERT_DAILY_LIMIT_INFO"] != "3" {
		t.Errorf("expected the info ceiling to be overridable, got %q", values["ALERT_DAILY_LIMIT_INFO"])
	}
	// 0 is how a severity's cap is turned off; it must survive as a literal
	// rather than being dropped as an empty-ish value.
	if v, ok := values["ALERT_DAILY_LIMIT_WARNING"]; !ok || v != "0" {
		t.Errorf("expected the warning ceiling to be settable to 0, got %q (present=%v)", v, ok)
	}
	// Widening the allowlist must not have widened it to everything.
	if _, ok := values["SESSION_KV_DB_PATH"]; ok {
		t.Errorf("SESSION_KV_DB_PATH must stay operator-owned, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesEodRecapFilters(t *testing.T) {
	// This is the end-of-day recap's whole configuration surface — the script
	// reads it from the environment on every run and there is no config file
	// behind it. Off the allowlist, the SOP's documented override renders,
	// validates, and silently does nothing, and a fleet whose noisy namespace
	// is not one of the three shipped exclusions has no supported way to quiet
	// it.
	custom := []corev1.EnvVar{
		{Name: "EOD_EXCLUDE_NAMESPACES", Value: "kube-system,istio-system"},
		{Name: "GKE_CLUSTER_NAME", Value: "impostor"},
		{
			Name: "EOD_EXCLUDE_NAMESPACES",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	values := map[string]string{}
	for _, e := range got {
		if e.ValueFrom != nil {
			t.Errorf("ValueFrom must never survive the allowlist, got %#v", e)
		}
		values[e.Name] = e.Value
	}

	if values["EOD_EXCLUDE_NAMESPACES"] != "kube-system,istio-system" {
		t.Errorf("expected the recap's namespace filter to be overridable, got %q", values["EOD_EXCLUDE_NAMESPACES"])
	}
	// The recap resolves its own cluster name; letting the CR relabel every
	// row would make one cluster's noise read as another's.
	if _, ok := values["GKE_CLUSTER_NAME"]; ok {
		t.Errorf("GKE_CLUSTER_NAME must stay operator-owned, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesSlackUxFlag(t *testing.T) {
	// The Slack UX flag is read by the gateway's Slack adapter and kanban
	// notifier, both in this container. Off the allowlist, the documented
	// `spec.deployment.env` override renders on the CR and never reaches them,
	// so the feature, on by default, cannot be turned off at all.
	custom := []corev1.EnvVar{
		{Name: "KAGE_SLACK_UX", Value: "false"},
		{
			Name: "KAGE_SLACK_UX",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	if len(got) != 1 || got[0].Name != "KAGE_SLACK_UX" || got[0].Value != "false" || got[0].ValueFrom != nil {
		t.Errorf("expected only the literal KAGE_SLACK_UX=false to pass, got %#v", got)
	}
}

// The dial's admin list reaches the agent through the managed .env only, on
// every render: unpinned, a line in the PVC .env (which Hermes applies over the
// container env, and save_env_value can write) would name who may move the dial.
func TestManagedEnvPinsTheDialAdmins(t *testing.T) {
	pinned := func(agent *agentv1alpha1.PlatformAgent) []string {
		var got []string
		for _, line := range strings.Split(renderManagedEnv(agent), "\n") {
			if value, ok := strings.CutPrefix(line, dialAdminsEnvKey+"="); ok {
				got = append(got, value)
			}
		}
		return got
	}
	agent := newTestPlatformAgent()
	if got := pinned(agent); !slices.Equal(got, []string{""}) {
		t.Errorf("dial admins with none set = %q, want one empty pin", got)
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: dialAdminsEnvKey, Value: " U0123ABCD , not-an-id,W0456EFGH\nKUBEAGENTS_DIAL=on,u0lower"},
		{Name: dialAdminsEnvKey, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}}},
	}}
	if got := pinned(agent); !slices.Equal(got, []string{"U0123ABCD"}) {
		t.Errorf("dial admins = %q, want [U0123ABCD]", got)
	}
	// A list with no member id names nobody, rather than falling back to every
	// workspace admin.
	agent.Spec.Deployment.Env = []corev1.EnvVar{{Name: dialAdminsEnvKey, Value: "alice@corp.com, u0lower"}}
	if got := pinned(agent); !slices.Equal(got, []string{dialAdminsNone}) {
		t.Errorf("dial admins with no valid entry = %q, want [%s]", got, dialAdminsNone)
	}
	// One delivery path: the container env does not carry it.
	if got := safeSandboxEnvOverrides([]corev1.EnvVar{{Name: dialAdminsEnvKey, Value: "U0123ABCD"}}); len(got) != 0 {
		t.Errorf("%s passed the agent container's env allowlist, got %#v; the managed .env is its only path", dialAdminsEnvKey, got)
	}
}

func TestSafeSandboxEnvOverridesPassesFeedbackPromptKnobs(t *testing.T) {
	// The feedback prompt's whole per-install surface: `feedback_prompt.py`
	// reads both from the environment on every tick and there is no config
	// file behind them. Off the allowlist, the documented override renders on
	// the CR, validates, and never reaches the script, and an install that
	// wants the prompt off has no supported way to get it.
	custom := []corev1.EnvVar{
		{Name: "FEEDBACK_PROMPT_ENABLED", Value: "false"},
		{Name: "FEEDBACK_PROMPT_DELAY", Value: "14d"},
		{Name: "HERMES_HOME", Value: "/tmp/elsewhere"},
		{
			Name: "FEEDBACK_PROMPT_ENABLED",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	values := map[string]string{}
	for _, e := range got {
		if e.ValueFrom != nil {
			t.Errorf("ValueFrom must never survive the allowlist, got %#v", e)
		}
		values[e.Name] = e.Value
	}

	if values["FEEDBACK_PROMPT_ENABLED"] != "false" {
		t.Errorf("expected the feedback prompt to be switchable off, got %q", values["FEEDBACK_PROMPT_ENABLED"])
	}
	if values["FEEDBACK_PROMPT_DELAY"] != "14d" {
		t.Errorf("expected the feedback prompt's delay to be overridable, got %q", values["FEEDBACK_PROMPT_DELAY"])
	}
	// The script anchors its markers under HERMES_HOME; letting the CR move
	// it would re-arm the prompt on a volume that has already sent it.
	if _, ok := values["HERMES_HOME"]; ok {
		t.Errorf("HERMES_HOME must stay operator-owned, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesLeewayWatchThresholds(t *testing.T) {
	// leeway-watch reads its alert thresholds from the environment on every
	// daily sweep. Off the allowlist, a threshold set on the CR renders and
	// never reaches the script. The neighbours that choose what the sweep
	// reads, or where it keeps its state, must not pass.
	custom := []corev1.EnvVar{
		{Name: "LEEWAY_WATCH_MIN_SEVERITY", Value: "critical"},
		{Name: "LEEWAY_WATCH_MIN_DRIFT", Value: "0.3"},
		{Name: "LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE", Value: "0.8"},
		{Name: "LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR", Value: "0"},
		{Name: "LEEWAY_WATCH_REFRESH_DAYS", Value: "3"},
		{Name: "LEEWAY_WATCH_CLUSTERS", Value: "p/l/c"},
		{Name: "LEEWAY_WATCH_PROJECTS", Value: "other-project"},
		{Name: "LEEWAY_WATCH_HOME", Value: "/tmp/elsewhere"},
		{
			Name: "LEEWAY_WATCH_MIN_DRIFT",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	values := map[string]string{}
	for _, e := range got {
		if e.ValueFrom != nil {
			t.Errorf("ValueFrom must never survive the allowlist, got %#v", e)
		}
		values[e.Name] = e.Value
	}

	for name, want := range map[string]string{
		"LEEWAY_WATCH_MIN_SEVERITY":          "critical",
		"LEEWAY_WATCH_MIN_DRIFT":             "0.3",
		"LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE":  "0.8",
		"LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR": "0",
		"LEEWAY_WATCH_REFRESH_DAYS":          "3",
	} {
		if v, ok := values[name]; !ok || v != want {
			t.Errorf("expected %s=%q to pass, got %q (present=%v)", name, want, v, ok)
		}
	}
	for _, name := range []string{"LEEWAY_WATCH_CLUSTERS", "LEEWAY_WATCH_PROJECTS", "LEEWAY_WATCH_HOME"} {
		if _, ok := values[name]; ok {
			t.Errorf("%s must not pass, got %#v", name, got)
		}
	}
}

func TestSafeSandboxEnvOverridesPassesFindingsPacingLimits(t *testing.T) {
	// The findings queue's pacing limits are read from the environment on
	// every nudge run. Off the allowlist, the documented override renders on
	// the CR and never reaches the script. 0 means "add none of that kind",
	// so it must survive as a literal.
	custom := []corev1.EnvVar{
		{Name: "FINDINGS_FIRST_REPORT_CRITICALS", Value: "1"},
		{Name: "FINDINGS_DAILY_CRITICALS", Value: "4"},
		{Name: "FINDINGS_NONCRITICAL_MAX", Value: "0"},
		{Name: "FINDINGS_NONCRITICAL_AFTER_HOUR", Value: "9"},
		{Name: "FINDINGS_QUEUE_DB_PATH", Value: "/tmp/elsewhere.db"},
		{
			Name: "FINDINGS_DAILY_CRITICALS",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "s"},
				Key:                  "k",
			}},
		},
	}

	got := safeSandboxEnvOverrides(custom)
	values := map[string]string{}
	for _, e := range got {
		if e.ValueFrom != nil {
			t.Errorf("ValueFrom must never survive the allowlist, got %#v", e)
		}
		values[e.Name] = e.Value
	}

	for name, want := range map[string]string{
		"FINDINGS_FIRST_REPORT_CRITICALS": "1",
		"FINDINGS_DAILY_CRITICALS":        "4",
		"FINDINGS_NONCRITICAL_MAX":        "0",
		"FINDINGS_NONCRITICAL_AFTER_HOUR": "9",
	} {
		if v, ok := values[name]; !ok || v != want {
			t.Errorf("expected %s=%q to pass, got %q (present=%v)", name, want, v, ok)
		}
	}
	// A neighbour sharing the prefix is not on the list.
	if _, ok := values["FINDINGS_QUEUE_DB_PATH"]; ok {
		t.Errorf("FINDINGS_QUEUE_DB_PATH must not pass, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesWorkloadDedupWindow(t *testing.T) {
	// session_kv_server.py reads the window from its own environment; off the
	// allowlist, the documented spec.deployment.env entry never reaches it.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{{Name: "INCIDENT_WORKLOAD_DEDUP_SECONDS", Value: "900"}})
	if len(got) != 1 || got[0].Name != "INCIDENT_WORKLOAD_DEDUP_SECONDS" || got[0].Value != "900" {
		t.Errorf("expected INCIDENT_WORKLOAD_DEDUP_SECONDS=900 to pass, got %#v", got)
	}
}

func TestSafeSandboxEnvOverridesPassesRosterSummaryThreshold(t *testing.T) {
	// agent_roster.py reads the threshold from the agent container's own
	// environment (and the router MCP child's, through the chat config's env
	// block); off the allowlist, the documented spec.deployment.env entry never
	// reaches either.
	got := safeSandboxEnvOverrides([]corev1.EnvVar{{Name: "KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD", Value: "1"}})
	if len(got) != 1 || got[0].Name != "KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD" || got[0].Value != "1" {
		t.Errorf("expected KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD=1 to pass, got %#v", got)
	}
	// Literal values only, as for every name on the list.
	got = safeSandboxEnvOverrides([]corev1.EnvVar{{
		Name:      "KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD",
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "n"}},
	}})
	if len(got) != 0 {
		t.Errorf("a ValueFrom KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD must not pass, got %#v", got)
	}
}

// The earned-autonomy switches reach the agent through the managed .env only,
// every one on every render: a switch left out because it is off is one the
// agent could turn on with a line in the PVC .env, which Hermes applies over
// the container env. kubeagents_switches.py reads the managed file.
func TestManagedEnvPinsTheAutonomySwitches(t *testing.T) {
	switches := func(agent *agentv1alpha1.PlatformAgent) map[string]string {
		got := map[string]string{}
		for _, line := range strings.Split(renderManagedEnv(agent), "\n") {
			for _, name := range autonomySwitchNames {
				if value, ok := strings.CutPrefix(line, name+"="); ok {
					if _, dup := got[name]; dup {
						t.Errorf("%s is pinned twice in the managed .env", name)
					}
					got[name] = value
				}
			}
		}
		return got
	}
	agent := shellSandboxTestAgent()
	want := map[string]string{envPostMergeCheck: "off", envAutomerge: "off", envDial: "off"}
	if got := switches(agent); !maps.Equal(got, want) {
		t.Errorf("managed .env switches with none set = %v, want %v", got, want)
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: envPostMergeCheck, Value: " Report "},
		{Name: envAutomerge, Value: "on\nKUBEAGENTS_DIAL=on"},
		{Name: envDial, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}}},
	}}
	want = map[string]string{envPostMergeCheck: "report", envAutomerge: "off", envDial: "off"}
	if got := switches(agent); !maps.Equal(got, want) {
		t.Errorf("managed .env switches = %v, want %v", got, want)
	}
	// One delivery path, as for the mode: the container env does not carry them.
	for _, name := range autonomySwitchNames {
		if got := safeSandboxEnvOverrides([]corev1.EnvVar{{Name: name, Value: "on"}}); len(got) != 0 {
			t.Errorf("%s passed the agent container's env allowlist, got %#v; the managed .env is its only path", name, got)
		}
	}
}

// dedupWindowEntries returns every INCIDENT_WORKLOAD_DEDUP_SECONDS entry in
// the platform container's env, in order.
func dedupWindowEntries(t *testing.T, agent *agentv1alpha1.PlatformAgent) []string {
	t.Helper()
	pod := buildPodTemplateSpec(agent, "cfg", "fb", "settings", "policy", nil, renderOptions{})
	container := containerByName(t, pod.Spec.Containers, "platform-agent")
	var values []string
	for _, env := range container.Env {
		if env.Name == "INCIDENT_WORKLOAD_DEDUP_SECONDS" {
			values = append(values, env.Value)
		}
	}
	return values
}

func TestPlatformContainerFoldsWorkloadEventsByDefault(t *testing.T) {
	// The window is on for every install at an hour, as the daemon's own
	// fallback and the chart's key both say; the Deployment shows the value.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "p", ClusterName: "c", Location: "us-central1"},
		},
	}
	if got := dedupWindowEntries(t, agent); len(got) != 1 || got[0] != "3600" {
		t.Fatalf("expected one INCIDENT_WORKLOAD_DEDUP_SECONDS=3600 entry, got %v", got)
	}
}

func TestPlatformContainerDedupWindowOverrideReplacesTheDefault(t *testing.T) {
	// A spec.deployment.env entry replaces the default rather than joining it:
	// the API server refuses a duplicate env name, and "0" has to turn it off.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "p", ClusterName: "c", Location: "us-central1"},
			Deployment: &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: "INCIDENT_WORKLOAD_DEDUP_SECONDS", Value: "0"}},
			},
		},
	}
	if got := dedupWindowEntries(t, agent); len(got) != 1 || got[0] != "0" {
		t.Fatalf("expected one INCIDENT_WORKLOAD_DEDUP_SECONDS=0 entry, got %v", got)
	}
}

func TestBuildCredentialProxyContainer(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "example-project",
				ClusterName: "example-cluster",
				Location:    "us-central1",
			},
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{Image: "example/platform-agent", Tag: ptr.To("v1")},
				Security:   &agentv1alpha1.SecuritySpec{ServiceAccountName: "credential-sa"},
			},
		},
	}

	policy := buildCredentialProxyPolicyConfigMap(agent)
	if policy.Name != "test-agent-credential-proxy-policy" || !strings.Contains(policy.Data["policy.json"], "github.token-disclosure") {
		t.Fatalf("unexpected credential proxy policy: %#v", policy)
	}

	deployment := buildCredentialProxyDeployment(agent, "policy-hash")
	container := deployment.Spec.Template.Spec.Containers[0]
	if container.Name != "envoy-credential-proxy" || container.Image != "example/credential-proxy:v1" {
		t.Errorf("unexpected proxy container: %#v", container)
	}
	if len(container.Command) != 1 || container.Command[0] != "/usr/local/bin/start-services" {
		t.Errorf("unexpected proxy command: %v", container.Command)
	}
	// Pinned here as well as in the goldens: a golden regeneration blesses
	// whatever the builder renders, so a request that drifted back down would
	// otherwise pass every test. This is the Standard render: 500m lets a mint
	// finish inside its timeouts while an evicted pod's replacement warms up,
	// 1Gi is above the budget's 544Mi floor, and the 2 CPU limit is the load
	// measurement's figure (#4106), which the broker bursts to.
	if got := container.Resources.Requests.Cpu().String(); got != "500m" {
		t.Errorf("expected a 500m CPU request on the proxy container, got %s", got)
	}
	if got := container.Resources.Requests.Memory().String(); got != "1Gi" {
		t.Errorf("expected a 1Gi memory request on the proxy container, got %s", got)
	}
	if got := container.Resources.Limits.Cpu().String(); got != "2" {
		t.Errorf("expected a 2 CPU limit on the proxy container, got %s", got)
	}
	env := make(map[string]corev1.EnvVar)
	for _, item := range container.Env {
		env[item.Name] = item
	}
	if env["CREDENTIAL_PROXY_STATE_DIR"].Value != "/var/lib/credential-proxy" {
		t.Errorf("expected private proxy state directory, got %#v", env["CREDENTIAL_PROXY_STATE_DIR"])
	}
	if env["KUBE_CONTEXT_NAME"].Value != "gke_example-project_us-central1_example-cluster" {
		t.Errorf("expected proxy Kubernetes context, got %#v", env["KUBE_CONTEXT_NAME"])
	}
	if env["KUBE_DEFAULT_NAMESPACE"].Value != "test-ns" {
		t.Errorf("expected proxy default namespace, got %#v", env["KUBE_DEFAULT_NAMESPACE"])
	}
	bootstrap := env["CREDENTIAL_PROXY_BOOTSTRAP_COMMAND"].Value
	for _, expected := range []string{"gcloud config set project", "gcloud container clusters get-credentials", "kubectl config use-context", "kubectl config set-context"} {
		if !strings.Contains(bootstrap, expected) {
			t.Errorf("expected generic shell bootstrap to contain %q, got %q", expected, bootstrap)
		}
	}
	stateMounted := false
	for _, mount := range container.VolumeMounts {
		if mount.Name == "credential-proxy-state" && mount.MountPath == "/var/lib/credential-proxy" {
			stateMounted = true
		}
	}
	if !stateMounted {
		t.Errorf("expected private proxy state volume mount, got %#v", container.VolumeMounts)
	}
	// Pod-level rather than container-level: the broker has a Pod to itself, so
	// there is no second container here to be distinguished from. Unprivileged
	// is what matters; a UID of its own bought nothing once the Pod boundary
	// replaced the shared-Pod one.
	podSC := deployment.Spec.Template.Spec.SecurityContext
	if podSC == nil || podSC.RunAsNonRoot == nil || !*podSC.RunAsNonRoot {
		t.Fatalf("the broker Pod may not run as root, got %#v", podSC)
	}
	// An fsGroup, which is what makes the 0400 projected tokens group-readable
	// to the process that has to present them.
	if podSC.FSGroup == nil {
		t.Error("the broker Pod needs an fsGroup or its projected tokens arrive unreadable")
	}
}

// TestCredentialProxyOutputCapClearsTheLargestFleetDump pins the output cap the
// credential proxy runs with. Every command an agent issues arrives through this
// proxy, so the cap bounds a cluster dump; at the proxy's own 4 MiB default the
// fleet-audit workload dump for kube-agents-host measured 3,866,719 bytes, 92%
// of the way there, and crossing it truncates the JSON mid-string and drops
// that cluster out of compliance-audit and ai-security-audit.
//
// The name is on mergeCredentialProxyEnv's reserved list, so the second half
// matters as much as the first: setting it here is the only way it gets set at
// all, and a value in spec.deployment.env cannot raise or lower it.
func TestCredentialProxyOutputCapClearsTheLargestFleetDump(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Env: []corev1.EnvVar{
						{Name: "CREDENTIAL_PROXY_MAX_OUTPUT_BYTES", Value: "1024"},
						{Name: "CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS", Value: "64"},
						{Name: credentialProxyMemoryLimitEnv, Value: "1"},
						{Name: "UNRESERVED_PASSENGER", Value: "arrived"},
					},
				},
			},
		},
	}

	proxy := buildCredentialProxyContainer(agent)
	env := make(map[string]string)
	for _, item := range proxy.Env {
		env[item.Name] = item.Value
	}

	// Without this the override half of the test is vacuous: a spec env list
	// that never reaches the merge would also produce the operator's value.
	if env["UNRESERVED_PASSENGER"] != "arrived" {
		t.Fatalf("spec.deployment.env never reached the proxy container, so the override below proves nothing")
	}

	const want = "8388608" // 8 MiB
	if got := env["CREDENTIAL_PROXY_MAX_OUTPUT_BYTES"]; got != want {
		t.Errorf("expected the proxy output cap %s, got %q — a CR override must not reach it", want, got)
	}
	// The concurrency cap is the other half of what the limit is sized
	// against, so it is the operator's in the same way: set here, and not a
	// CR's to raise past what the limit below can hold.
	const wantConcurrent = "8"
	if got := env["CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS"]; got != wantConcurrent {
		t.Errorf("expected the proxy concurrency cap %s, got %q — a CR override must not reach it", wantConcurrent, got)
	}
	// The measured worst case, so a future reduction of the cap has to argue
	// with the number rather than pass silently.
	const largestObservedDump = 3866719
	capBytes, err := strconv.Atoi(env["CREDENTIAL_PROXY_MAX_OUTPUT_BYTES"])
	if err != nil {
		t.Fatalf("proxy output cap is not an integer: %v", err)
	}
	if capBytes <= largestObservedDump {
		t.Errorf("proxy output cap %d does not clear the largest observed dump %d", capBytes, largestObservedDump)
	}

	// The other half of the argument, which the floor above cannot make: a cap
	// this side of the fleet's needs is still wrong if the container cannot
	// hold it. credential_proxy.py reads a command's output as it streams,
	// keeps at most the cap per stream and bounds the decoded text to the
	// same size, so what the broker holds per in-flight request is about six
	// times the cap (credentialProxyOutputCopiesPerCommand), transiently: the two capped stream buffers, their decoded
	// text, and the JSON body and its encoding (measured at 48 MiB per request
	// against the 8 MiB cap for text, 37 MiB for bytes that are not UTF-8).
	// A request holds its slot until its response is written, and concurrency
	// is bounded inside the broker by CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS,
	// read here off the rendered env like the output cap, so the test models
	// what the operator deploys rather than a copy of it. The burst has to
	// fit under the memory limit alongside what the container holds at rest,
	// or an OOMKill takes gcloud, kubectl, gh and git away from every agent
	// the proxy serves.
	//
	// The children are the second assertion below, in the broker's own terms.
	//
	// The resting footprint is the container's own memory request rather than
	// a measured constant: the ~250Mi the old sidecar held steady was mostly
	// the event watcher's informer caches, which stayed in the gateway Pod
	// when #913 moved the proxy out, and the request is upstream's statement
	// of what this pod holds with nothing in flight.
	inFlight, err := strconv.ParseInt(env["CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS"], 10, 64)
	if err != nil || inFlight < 1 {
		t.Fatalf("proxy concurrency cap %q is not a positive integer", env["CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS"])
	}
	burst := int64(capBytes) * credentialProxyOutputCopiesPerCommand * inFlight
	steadyStateBytes := proxy.Resources.Requests.Memory().Value()
	if steadyStateBytes == 0 {
		t.Fatal("the proxy container declares no memory request, so the burst below has no resting footprint to add to")
	}
	limit := proxy.Resources.Limits.Memory().Value()
	if burst+steadyStateBytes > limit {
		t.Errorf("proxy output cap %d bursts to %d bytes across %d in-flight commands (CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS), which does not fit under the proxy container's %d-byte memory limit with %d bytes of steady state — raise the limit, or lower one of the two caps",
			capBytes, burst, inFlight, limit, steadyStateBytes)
	}

	// The child term (docs/designs/credential-proxy-child-memory-budget.md
	// §2.5), in the broker's own arithmetic: the limit, less the broker's
	// resident reserve, has to admit at least two requests at once, each
	// with its child reserve and its output allowance, or a listing phase
	// cannot parallelise at all. The slot cap above is an upper bound on the
	// count and enters this rule only as that. The three figures and the
	// floor are declared in credential_proxy_manifests.go as copies of the
	// broker's (credential_proxy.py: BROKER_RESIDENT_RESERVE_BYTES,
	// REQUEST_CHILD_MEMORY_RESERVE_BYTES, OUTPUT_COPIES_PER_COMMAND,
	// BUDGET_MINIMUM_ADMITTED_REQUESTS), and
	// tests/test_credential_proxy_sizing_parity.py fails when the two drift.
	admitted := credentialProxyAdmittedRequests(limit, int64(capBytes))
	if admitted < credentialProxyMinimumAdmittedRequests {
		t.Errorf("the proxy's %d-byte limit admits %d requests at once under the child memory budget (%d MiB resident reserve, %d MiB per request plus %d x %d-byte output); at least %d are needed — raise the limit or lower the output cap",
			limit, admitted, credentialProxyResidentReserveBytes>>20, credentialProxyRequestReserveBytes>>20, credentialProxyOutputCopiesPerCommand, capBytes, credentialProxyMinimumAdmittedRequests)
	}
	if minimum := credentialProxyMinimumMemoryLimitBytes(int64(capBytes)); minimum > limit {
		t.Errorf("the child memory budget's floor is %d bytes and the proxy's limit is %d", minimum, limit)
	}

	// The broker budgets against the limit it actually has, read once at start
	// through the Downward API rather than copied from the Resources block, so
	// a limit moved by whatever recreates the pod
	// (spec.deployment.credentialProxy.resources, a VPA eviction) is the one
	// it budgets against. A literal here would be the drift the
	// design forbids.
	var limitEnv *corev1.EnvVar
	for i := range proxy.Env {
		if proxy.Env[i].Name == credentialProxyMemoryLimitEnv {
			limitEnv = &proxy.Env[i]
		}
	}
	if limitEnv == nil {
		t.Fatalf("the proxy container does not carry %s, so the broker cannot budget its children", credentialProxyMemoryLimitEnv)
	}
	if limitEnv.Value != "" || limitEnv.ValueFrom == nil || limitEnv.ValueFrom.ResourceFieldRef == nil {
		t.Fatalf("%s must be a resourceFieldRef on the container's own limit, got %#v", credentialProxyMemoryLimitEnv, limitEnv)
	}
	if ref := limitEnv.ValueFrom.ResourceFieldRef; ref.ContainerName != credentialProxyContainerName || ref.Resource != containerMemoryLimitResource || ref.Divisor.String() != "1" {
		t.Errorf("%s reads %s/%s with divisor %s; want %s/%s with divisor 1", credentialProxyMemoryLimitEnv, ref.ContainerName, ref.Resource, ref.Divisor.String(), credentialProxyContainerName, containerMemoryLimitResource)
	}
}

// TestBuildPodTemplateSpecHoldsNoCredentialRuntime covers the Pod-level half of
// the credential boundary: no container of the gateway Pod runs the credential
// runtime, and every container in it runs as the same unprivileged user.
//
// The stronger version of what this used to assert. It once checked that the
// credential sidecar ran as a different uid from the agent beside it; the
// runtime has since left the Pod entirely, so the uid separation is a Pod
// boundary and what is left to pin here is that nothing brought it back.
func TestBuildPodTemplateSpecHoldsNoCredentialRuntime(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				Hermes: &agentv1alpha1.HermesSpec{DashboardEnabled: ptr.To(true)},
			},
		},
	}

	spec := buildPodTemplateSpec(agent, "hash1", "hash2", "hash3", "hash4", nil, renderOptions{imageVolumeSupported: true}).Spec

	if spec.ShareProcessNamespace != nil {
		t.Errorf("expected no shared process namespace, got %v", *spec.ShareProcessNamespace)
	}
	podSC := spec.SecurityContext
	if podSC == nil || podSC.RunAsUser == nil || *podSC.RunAsUser != sandboxUID {
		t.Fatalf("expected the Pod default user to be the sandbox UID %d, got %#v", sandboxUID, podSC)
	}
	if podSC.FSGroup == nil || *podSC.FSGroup != agentFSGroup || podSC.RunAsGroup == nil || *podSC.RunAsGroup != agentFSGroup {
		t.Errorf("expected the shared group %d as both fsGroup and runAsGroup, got %#v", agentFSGroup, podSC)
	}

	// Init containers included: a native sidecar is in InitContainers, so a walk
	// of Containers alone never reaches one.
	all := append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...)
	if len(all) == 0 {
		t.Fatal("no containers in the Pod; this walk would pass vacuously")
	}
	for _, container := range all {
		if container.Name == "envoy-credential-proxy" {
			t.Error("the credential runtime is back in the gateway Pod, where the agent shares its network namespace")
		}
		// The pod default unless the container overrides it, which is the
		// kubelet's own rule; see effectiveRunAsUser.
		user := effectiveRunAsUser(spec, container)
		if user == nil {
			t.Errorf("expected container %s to run as the sandbox UID %d, got no runAsUser at either level", container.Name, sandboxUID)
			continue
		}
		if *user != sandboxUID {
			t.Errorf("expected container %s to run as the sandbox UID %d, got %d", container.Name, sandboxUID, *user)
		}
	}
}

// TestTheProcessNamespaceIsUnsharedOnEverySpecShape covers the two spec shapes
// nothing else reaches.
//
// ShareProcessNamespace used to be set on the dashboard branch, and the
// existing assertions about its absence sit on specs that all configure the
// harness: TestBuildDeployment, TestBuildDeployment_DashboardDisabled,
// TestBuildPodTemplateSpecIsolatesTheSidecarUser, and all four golden
// fixtures, which enable the dashboard. Two shapes had no assertion of their
// own — the configuration a first-time user gets, a PlatformAgent with no
// harness configuration at all, and the split-broker Pod, which only the
// golden fixture covers and a fixture regeneration would wave through. Setting
// the field on either branch alone leaves every one of those tests green;
// verified by mutation. The field is unsettable anywhere in the operator
// today, which makes this cheap insurance rather than a live risk.
//
// Dashboard-disabled is deliberately absent: TestBuildDeployment_DashboardDisabled
// already asserts it, and a second copy would only look like coverage.
//
// mode: next is the shape the field is actually load-bearing on, and it had no
// case here until the bus surface landed: that render puts a bus credential on
// the agent container alone, and a shared process namespace hands it to every
// other container in the Pod, spec.deployment.sidecars entries included. The
// reach survived the move off a password -- a projected token is a file rather
// than an environment variable, but /proc/<pid>/root walks into the mount
// namespace of any process the sharing makes visible, at matched UIDs, so the
// token path is readable exactly where /proc/<pid>/environ used to be. The case
// carries a non-vacuity check for that reason -- an assertion that the process
// namespace is unshared on a Pod that turns out to hold no credential proves
// nothing, so the subtest fails if the credential it is guarding is not there.
func TestTheProcessNamespaceIsUnsharedOnEverySpecShape(t *testing.T) {
	stock := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	for _, testCase := range []struct {
		name string
		// credentialed marks the shapes whose agent container carries the A2A
		// bus credential; on those the subtest first proves the credential is
		// present, so the assertion below cannot pass by its absence.
		credentialed bool
		agent        *agentv1alpha1.PlatformAgent
	}{
		{"no harness configuration at all", false, stock},
		{"broker in its own Pod", false, brokerPodAgent()},
		{"mode: next, where the agent container holds the bus credential", true, a2aTestAgent()},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			spec := buildPodTemplateSpec(testCase.agent, "c", "f", "s", "p", nil, renderOptions{imageVolumeSupported: true}).Spec
			if testCase.credentialed {
				assertAgentContainerHoldsBusCredential(t, spec)
			}
			if spec.ShareProcessNamespace != nil {
				t.Errorf("a shared process namespace puts the credential holder's /proc/<pid>/environ "+
					"inside a directory the sandbox can read; got shareProcessNamespace=%v",
					*spec.ShareProcessNamespace)
			}
		})
	}
}

// assertAgentContainerHoldsBusCredential fails unless the platform-agent
// container mounts the projected bus token. It is the non-vacuity guard for
// the credentialed rows above: were the bus surface to stop rendering, or move
// to another container, those rows would keep passing while asserting nothing,
// and the comment in buildPodTemplateSpec that tells the next author why
// ShareProcessNamespace stays unset would lose its test.
//
// It also refuses a password, which is the guard the worker retirement needs
// here specifically: NATS_PASSWORD coming back on this container would restore
// the /proc/<pid>/environ reach this test exists to argue about, and a check
// written only against the token would not notice.
func assertAgentContainerHoldsBusCredential(t *testing.T, spec corev1.PodSpec) {
	t.Helper()
	for _, container := range spec.Containers {
		if container.Name != "platform-agent" {
			continue
		}
		for _, env := range container.Env {
			if env.Name == "NATS_PASSWORD" || env.Name == "NATS_USER" {
				t.Fatalf("%s is back on the platform-agent container (%+v); the agent authenticates by projected token", env.Name, env)
			}
		}
		mounted := false
		for _, mount := range container.VolumeMounts {
			if mount.Name == a2aBusTokenVolume {
				mounted = true
			}
		}
		if !mounted {
			t.Fatalf("no %s mount on the platform-agent container: this shape holds no bus credential, "+
				"so the shared-process-namespace assertion beside this one would pass vacuously", a2aBusTokenVolume)
		}
		for i := range spec.Volumes {
			if spec.Volumes[i].Name != a2aBusTokenVolume {
				continue
			}
			if spec.Volumes[i].Projected == nil {
				t.Fatalf("%s is not a projected volume (%+v); the token must never render as a Secret the Pod can reread", a2aBusTokenVolume, spec.Volumes[i])
			}
			return
		}
		t.Fatalf("the platform-agent container mounts %s and the Pod has no such volume", a2aBusTokenVolume)
	}
	t.Fatal("no platform-agent container in the pod template")
}

func TestResolveCredentialProxyImagePreservesTag(t *testing.T) {
	if got := resolveCredentialProxyImage(nil); got != "ghcr.io/gke-labs/kube-agents/credential-proxy:latest" {
		t.Fatalf("unexpected default credential sidecar image: %s", got)
	}
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Image: "example/platform-agent"}); got != "example/credential-proxy:latest" {
		t.Fatalf("expected explicit latest tag for untagged sidecar image: %s", got)
	}
	// A tag embedded in the image wins over the tag field, matching the agent container.
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Image: "example/platform-agent:v2", Tag: ptr.To("latest")}); got != "example/credential-proxy:v2" {
		t.Fatalf("expected sidecar tag to follow the agent image's embedded tag: %s", got)
	}
	// The agent image's digest cannot name the proxy image; fall back to latest.
	digestImage := "example/platform-agent@sha256:a6ce64e2038867885c2c90f6602425e6e70293d5e6d952a0e603a99265e01c40"
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Image: digestImage}); got != "example/credential-proxy:latest" {
		t.Fatalf("expected latest tag for digest-pinned agent image: %s", got)
	}
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Image: digestImage, Tag: ptr.To("v3")}); got != "example/credential-proxy:v3" {
		t.Fatalf("expected tag field for digest-pinned agent image: %s", got)
	}
}

func TestImageEnvOverrides(t *testing.T) {
	t.Setenv("PLATFORM_AGENT_IMAGE", "registry.corp/mirror/platform-agent:v1.2.3")

	if got := defaultPlatformAgentImage(); got != "registry.corp/mirror/platform-agent:v1.2.3" {
		t.Fatalf("expected PLATFORM_AGENT_IMAGE to override the default agent image, got %s", got)
	}
	// The credential proxy follows the overridden agent image's registry.
	if got := resolveCredentialProxyImage(nil); got != "registry.corp/mirror/credential-proxy:v1.2.3" {
		t.Fatalf("expected credential proxy derived from PLATFORM_AGENT_IMAGE, got %s", got)
	}
	// A deployment block without an image gets tag: "latest" defaulted by the
	// CRD/webhook; the sidecar must still follow PLATFORM_AGENT_IMAGE's tag,
	// exactly like the agent container does.
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Tag: ptr.To("latest")}); got != "registry.corp/mirror/credential-proxy:v1.2.3" {
		t.Fatalf("expected sidecar tag in lockstep with PLATFORM_AGENT_IMAGE despite defaulted tag field, got %s", got)
	}
	// A CR-level image still wins over the operator-level default.
	if got := resolveAgentImage(&agentv1alpha1.DeploymentSpec{Image: "gcr.io/my-proj/agent:v9"}, defaultPlatformAgentImage()); got != "gcr.io/my-proj/agent:v9" {
		t.Fatalf("expected spec.deployment.image to win over PLATFORM_AGENT_IMAGE, got %s", got)
	}

	// An explicit proxy override beats derivation, including from a CR image.
	t.Setenv("CREDENTIAL_PROXY_IMAGE", "registry.corp/mirror/kube-agents-proxy:v1.2.3")
	if got := resolveCredentialProxyImage(&agentv1alpha1.DeploymentSpec{Image: "example/platform-agent"}); got != "registry.corp/mirror/kube-agents-proxy:v1.2.3" {
		t.Fatalf("expected CREDENTIAL_PROXY_IMAGE to win, got %s", got)
	}
}

func TestFluentBitImageEnvOverride(t *testing.T) {
	if got := fluentBitImage(); got != "fluent/fluent-bit:5.2.2@sha256:eea52a2acac36efb36a1c19b14adce3b739ac2fe75aaa1a2cb6947a314db4caa" {
		t.Fatalf("unexpected default fluent-bit image: %s", got)
	}
	t.Setenv("FLUENT_BIT_IMAGE", "registry.corp/mirror/fluent-bit:5.2.2")

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"},
	}
	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	found := false
	for _, c := range dep.Spec.Template.Spec.Containers {
		if c.Name == "fluent-bit" {
			found = true
			if c.Image != "registry.corp/mirror/fluent-bit:5.2.2" {
				t.Fatalf("expected FLUENT_BIT_IMAGE override on sidecar, got %s", c.Image)
			}
		}
	}
	if !found {
		t.Fatal("fluent-bit sidecar container not found")
	}
}

// TestNoPublicRegistryWhenMirrored is the end-to-end guard that #501's review
// found missing: when the operator is configured for a private mirror (the
// air-gapped install), a PlatformAgent that omits spec.deployment.image must
// render EVERY container off that mirror, with no public-registry reference
// leaking through. It also fails loudly if a new container is later added
// without an override path.
func TestNoPublicRegistryWhenMirrored(t *testing.T) {
	const mirror = "registry.corp/mirror"
	t.Setenv("PLATFORM_AGENT_IMAGE", mirror+"/platform-agent:v1.2.3")
	t.Setenv("FLUENT_BIT_IMAGE", mirror+"/fluent-bit:5.2.2")
	// CREDENTIAL_PROXY_IMAGE deliberately left unset: the sidecar must derive
	// its registry from PLATFORM_AGENT_IMAGE, not fall back to ghcr.io.

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "mirrored-agent", Namespace: "my-ns"},
	}
	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})

	var images []string
	for _, c := range dep.Spec.Template.Spec.InitContainers {
		images = append(images, c.Image)
	}
	for _, c := range dep.Spec.Template.Spec.Containers {
		images = append(images, c.Image)
	}
	if len(images) == 0 {
		t.Fatal("no container images rendered")
	}
	for _, img := range images {
		if !strings.HasPrefix(img, mirror+"/") {
			t.Errorf("image %q is not served from the configured mirror %q; a public-registry reference leaks on the air-gapped install path", img, mirror)
		}
	}
}

// TestExampleCRDoesNotPinPublicRegistry guards the copy-paste entry point from
// #501's review issue 1: the shipped example CR must not hardcode a public
// registry in spec.deployment.image, or a behind-the-firewall user who copies
// it silently pins ghcr.io regardless of every override. Omitting the image
// (the safe default) lets the operator's PLATFORM_AGENT_IMAGE / compiled-in
// default apply.
func TestExampleCRDoesNotPinPublicRegistry(t *testing.T) {
	path := filepath.Join("..", "..", "examples", "platformagent.yaml")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading example CR: %v", err)
	}
	var agent agentv1alpha1.PlatformAgent
	if err := k8syaml.Unmarshal(data, &agent); err != nil {
		t.Fatalf("unmarshaling %s: %v", path, err)
	}
	if agent.Spec.Deployment == nil || agent.Spec.Deployment.Image == "" {
		return // image omitted — the safe default
	}
	img := agent.Spec.Deployment.Image
	for _, host := range []string{"ghcr.io", "docker.io", "quay.io", "registry.k8s.io"} {
		if strings.HasPrefix(img, host+"/") {
			t.Errorf("example CR pins spec.deployment.image to a public registry (%q); omit the field so private-registry installs are not silently overridden", img)
		}
	}
}

// TestEventWatcherTokenEnvMatchesStartServices ties the two halves of the
// watcher's bearer-token wiring together. deploy/shared/start-services.sh names
// the variable in --token-env; this package injects a variable of that name into
// the credential-proxy container. Nothing else reads the shell script, so a
// rename on this side passes `go test` while the script keeps the old name — and
// the watcher then exits on every start with "bearer token env var ... is empty",
// in a container that stays Ready. Deriving the expected name from the script
// rather than hardcoding it is the point: both sides have to move together.
func TestEventWatcherTokenEnvMatchesStartServices(t *testing.T) {
	path := filepath.Join("..", "..", "..", "deploy", "shared", "start-services.sh")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	match := regexp.MustCompile(`--token-env=([A-Za-z_][A-Za-z0-9_]*)`).FindSubmatch(data)
	if match == nil {
		t.Fatalf("%s no longer passes --token-env to k8s-event-watcher; the watcher cannot authenticate to the Session KV server without it", path)
	}
	tokenEnv := string(match[1])

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"},
	}
	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	authC, authFound := findContainer(dep.Spec.Template.Spec, "agent-api-auth")
	if !authFound {
		t.Fatal("the agent-API front door was not found in either container list")
	}
	for _, env := range authC.Env {
		if env.Name != tokenEnv {
			continue
		}
		if env.Value == "" && env.ValueFrom == nil {
			t.Fatalf("the front door sets %s to nothing; the watcher treats an empty token as fatal", tokenEnv)
		}
		return
	}
	t.Fatalf("%s passes --token-env=%s, but the container hosting the watcher has no such variable; the watcher will exit on every start", path, tokenEnv)
}

// fqdnPatternsFromPolicy returns the egress match patterns buildFQDNNetworkPolicy emits.
func fqdnPatternsFromPolicy(t *testing.T) []string {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: "kubeagents-system",
		},
	}
	u := buildFQDNNetworkPolicy(agent)
	spec, ok := u.Object["spec"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected spec map in FQDN policy")
	}
	egressList, ok := spec["egress"].([]interface{})
	if !ok || len(egressList) == 0 {
		t.Fatalf("expected egress list in FQDN policy")
	}
	firstRule := egressList[0].(map[string]interface{})
	matchesList, ok := firstRule["matches"].([]interface{})
	if !ok || len(matchesList) == 0 {
		t.Fatalf("expected matches list in FQDN policy")
	}
	var patterns []string
	for _, m := range matchesList {
		if mMap, isMap := m.(map[string]interface{}); isMap {
			if p, isStr := mMap["pattern"].(string); isStr {
				patterns = append(patterns, p)
			}
		}
	}
	return patterns
}

// fqdnPatternToRegexp compiles an FQDNNetworkPolicy match pattern the way the
// Dataplane V2 (Cilium) engine does: dots are literal and a wildcard spans DNS
// characters only, so it stops at a label boundary. GKE documents the same rule
// — "*.company.com" matches "api.company.com" but not "eu.api.company.com".
func fqdnPatternToRegexp(t *testing.T, pattern string) *regexp.Regexp {
	t.Helper()
	escaped := strings.ReplaceAll(pattern, ".", "[.]")
	escaped = strings.ReplaceAll(escaped, "*", "[-a-zA-Z0-9_]*")
	re, err := regexp.Compile("^" + escaped + "$")
	if err != nil {
		t.Fatalf("pattern %q does not compile: %v", pattern, err)
	}
	return re
}

// TestFQDNPatternList_MatchesRealHostnames pins the egress allowlist against
// hostnames the gateway actually dials rather than against another copy of the
// list — a copy-to-copy comparison passes just as happily when both are wrong,
// which is how "*.gke.goog" was first shipped one label short of every DNS
// control-plane endpoint it was added to allow.
func TestFQDNPatternList_MatchesRealHostnames(t *testing.T) {
	patterns := fqdnPatternsFromPolicy(t)

	hostnames := []string{
		// GKE DNS-based control plane endpoint: <cluster-hash>-<project-number>.<region>.gke.goog
		//
		// Synthetic, but the shape is copied from live clusters: a 36-character
		// hash, a project number, and a location label. Do not paste a real
		// endpoint in — the hostname carries the project number of whoever's
		// cluster it came from, and what this test needs is the shape.
		"gke-0a1b2c3d4e5f60718293a4b5c6d7e8f90a1b-123456789012.us-central1.gke.goog",
		// A zonal cluster puts the zone where the region sits, so the label is
		// longer but the shape is unchanged. Keeping both means a pattern
		// narrowed to a region-shaped label fails here rather than in the field.
		"gke-9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e-210987654321.us-central1-a.gke.goog",
		"container.googleapis.com",
		"oauth2.googleapis.com",
		"accounts.google.com",
		"us-central1-docker.pkg.dev",
		"us.gcr.io",
		"github.com",
		"api.github.com",
		"objects.githubusercontent.com",
		"slack.com",
		"login.microsoftonline.com",
		"smba.botframework.com",
	}

	for _, host := range hostnames {
		matched := false
		for _, p := range patterns {
			if fqdnPatternToRegexp(t, p).MatchString(host) {
				matched = true
				break
			}
		}
		if !matched {
			t.Errorf("no FQDN egress pattern matches %q; the gateway cannot reach it under FQDN network policy (patterns: %v)", host, patterns)
		}
	}
}

func TestBuildDeploymentGoogleChatAllowedUsersEmpty(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Image: "gcr.io/my-proj/agent",
				},
			},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Enabled:          ptr.To(true),
					ProjectID:        "my-gcp-project",
					SubscriptionName: "chat-sub",
					AllowedUsers:     []string{},
					HomeChannel:      "spaces/123",
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}

	// The gateway consumes Chat and reads the allowlist itself
	// (TestTheAllowlistIsNormalizedTheWayTheGatewayReadsIt); the agent
	// container carries neither the allowlist nor the allow-all.
	for _, name := range []string{"GOOGLE_CHAT_ALLOWED_USERS", "GOOGLE_CHAT_ALLOW_ALL_USERS"} {
		if got, ok := envMap[name]; ok {
			t.Errorf("expected no %s on the agent container (the gateway consumes Chat), got %#v", name, got)
		}
	}
}

// With Google Chat on as well, the A2A gateway takes both: the agent
// container carries no Slack token and no legacy relay env, the broker is
// not handed the pair, and the CR's home channel reaches the agent beside
// the notify lists (agentSlackHomeChannelEnvVar).
func TestBuildDeploymentSlackIntegration(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{Enabled: ptr.To(true)},
				Slack: &agentv1alpha1.SlackSpec{
					Enabled: ptr.To(true),
					BotTokenSecretRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "custom-slack-secret"},
						Key:                  "bot-token-key",
					},
					AppTokenSecretRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "custom-slack-secret"},
						Key:                  "app-token-key",
					},
					AllowedUsers:    []string{"U123", "U456"},
					HomeChannel:     "C999",
					HomeChannelName: "general",
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}

	if _, ok := envMap["SLACK_BOT_TOKEN"]; ok {
		t.Error("expected SLACK_BOT_TOKEN to be absent from sandbox")
	}
	if _, ok := envMap["SLACK_APP_TOKEN"]; ok {
		t.Error("expected SLACK_APP_TOKEN to be absent from sandbox")
	}
	// The legacy relay env pointed the Hermes slack platform at the broker;
	// the gateway holds Slack, so none of it renders. The home channel still
	// reaches the agent's readers (the audit relay's report card).
	for _, name := range []string{"SLACK_RELAY_URL", "SLACK_ALLOWED_USERS", "SLACK_ALLOW_ALL_USERS", "SLACK_HOME_CHANNEL_NAME"} {
		if got, ok := envMap[name]; ok {
			t.Errorf("expected no %s on the agent container (the gateway consumes Slack), got %#v", name, got)
		}
	}
	if envMap["SLACK_HOME_CHANNEL"].Value != "C999" {
		t.Errorf("expected SLACK_HOME_CHANNEL C999, got %s", envMap["SLACK_HOME_CHANNEL"].Value)
	}

	proxyEnv := make(map[string]corev1.EnvVar)
	for _, env := range buildCredentialProxyContainer(agent).Env {
		proxyEnv[env.Name] = env
	}
	for _, name := range []string{"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"} {
		if got, ok := proxyEnv[name]; ok {
			t.Errorf("expected no %s on the broker (the gateway opens the app's one Socket Mode connection), got %#v", name, got)
		}
	}
	gatewayEnv := make(map[string]corev1.EnvVar)
	for _, env := range buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env {
		gatewayEnv[env.Name] = env
	}
	if gatewayEnv[a2aSlackBotTokenEnvVar].ValueFrom.SecretKeyRef.Name != "custom-slack-secret" || gatewayEnv[a2aSlackBotTokenEnvVar].ValueFrom.SecretKeyRef.Key != "bot-token-key" {
		t.Errorf("expected gateway SLACK_BOT_TOKEN custom-slack-secret/bot-token-key, got %v", gatewayEnv[a2aSlackBotTokenEnvVar].ValueFrom)
	}
	if gatewayEnv[a2aSlackAppTokenEnvVar].ValueFrom.SecretKeyRef.Name != "custom-slack-secret" || gatewayEnv[a2aSlackAppTokenEnvVar].ValueFrom.SecretKeyRef.Key != "app-token-key" {
		t.Errorf("expected gateway SLACK_APP_TOKEN custom-slack-secret/app-token-key, got %v", gatewayEnv[a2aSlackAppTokenEnvVar].ValueFrom)
	}
}

// With Google Chat on as well, the Hermes slack platform stays off in the
// rendered config: the A2A gateway is the one Slack consumer.
func TestBuildConfigMapSlackEnabled(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{Enabled: ptr.To(true)},
				Slack: &agentv1alpha1.SlackSpec{
					Enabled: ptr.To(true),
				},
			},
		},
	}

	cm := buildConfigMap(agent, nil)
	yamlContent := defaultProfileYAML(t, cm)
	if !strings.Contains(yamlContent, "slack:") || strings.Contains(yamlContent, "slack:\n    enabled: true") {
		t.Errorf("expected config.yaml to render the slack platform off, got:\n%s", yamlContent)
	}
}

// The rendered config.yaml is subPath-mounted OVER $HERMES_HOME/config.yaml, so it —
// not the image's agents/chat/config.yaml — is what the Slack adapter reads on a
// deployed agent. Without `extra.rich_blocks` here, every fleet report reaches Slack
// as flat mrkdwn with its tables as literal `|---|` rows.
func TestBuildConfigMapSlackRichBlocks(t *testing.T) {
	for _, tc := range []struct {
		name        string
		integration *agentv1alpha1.PlatformAgentIntegrationSpec
	}{
		{"slack enabled", &agentv1alpha1.PlatformAgentIntegrationSpec{
			Slack: &agentv1alpha1.SlackSpec{Enabled: ptr.To(true)},
		}},
		// Inert but still rendered, so no path that enables Slack can miss it.
		{"no integration", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
				Spec:       agentv1alpha1.PlatformAgentSpec{Integration: tc.integration},
			}

			var cfg struct {
				Platforms struct {
					Slack struct {
						Extra map[string]any `json:"extra"`
					} `json:"slack"`
				} `json:"platforms"`
			}
			raw := defaultProfileYAML(t, buildConfigMap(agent, nil))
			if err := k8syaml.Unmarshal([]byte(raw), &cfg); err != nil {
				t.Fatalf("the default profile overlay is not parseable: %v\n%s", err, raw)
			}
			if got := cfg.Platforms.Slack.Extra["rich_blocks"]; got != true {
				t.Errorf("platforms.slack.extra.rich_blocks = %v, want true; got:\n%s", got, raw)
			}
		})
	}
}

func TestBuildDeploymentTeamsIntegration(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				Teams: &agentv1alpha1.TeamsSpec{
					Enabled: ptr.To(true),
					AppIdSecretRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "custom-teams-secret"},
						Key:                  "teams-app-id",
					},
					AppPasswordSecretRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "custom-teams-secret"},
						Key:                  "teams-app-pwd",
					},
					TenantId:        "teams-tenant-guid",
					AllowedUsers:    []string{"user-aad-123", "admin-aad-456"},
					HomeChannel:     "19:channel-id@thread.tacv2",
					HomeChannelName: "operations",
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}

	if _, ok := envMap["TEAMS_APP_ID"]; ok {
		t.Error("expected TEAMS_APP_ID to be absent from sandbox")
	}
	if _, ok := envMap["TEAMS_APP_PASSWORD"]; ok {
		t.Error("expected TEAMS_APP_PASSWORD to be absent from sandbox")
	}
	// Same as the Slack case above: the relay runs in the broker's process, which
	// is a Pod of its own, so the URL names its Service rather than loopback.
	wantTeamsRelay := credentialProxyBaseURL(agent)
	if envMap["TEAMS_RELAY_URL"].Value != wantTeamsRelay {
		t.Errorf("expected Teams relay URL %q, got %v", wantTeamsRelay, envMap["TEAMS_RELAY_URL"])
	}
	if envMap["TEAMS_ALLOWED_USERS"].Value != "user-aad-123,admin-aad-456" {
		t.Errorf("expected TEAMS_ALLOWED_USERS user-aad-123,admin-aad-456, got %s", envMap["TEAMS_ALLOWED_USERS"].Value)
	}
	if envMap["TEAMS_ALLOW_ALL_USERS"].Value != "false" {
		t.Errorf("expected TEAMS_ALLOW_ALL_USERS false by default, got %s", envMap["TEAMS_ALLOW_ALL_USERS"].Value)
	}
	if envMap["TEAMS_TENANT_ID"].Value != "teams-tenant-guid" {
		t.Errorf("expected TEAMS_TENANT_ID teams-tenant-guid, got %s", envMap["TEAMS_TENANT_ID"].Value)
	}
	if envMap["TEAMS_HOME_CHANNEL"].Value != "19:channel-id@thread.tacv2" {
		t.Errorf("expected TEAMS_HOME_CHANNEL 19:channel-id@thread.tacv2, got %s", envMap["TEAMS_HOME_CHANNEL"].Value)
	}
	if envMap["TEAMS_HOME_CHANNELName"].Value != "operations" && envMap["TEAMS_HOME_CHANNEL_NAME"].Value != "operations" {
		t.Errorf("expected TEAMS_HOME_CHANNEL_NAME operations, got %s", envMap["TEAMS_HOME_CHANNEL_NAME"].Value)
	}

	proxyEnv := make(map[string]corev1.EnvVar)
	for _, env := range buildCredentialProxyContainer(agent).Env {
		proxyEnv[env.Name] = env
	}
	if proxyEnv["TEAMS_APP_ID"].ValueFrom.SecretKeyRef.Name != "custom-teams-secret" || proxyEnv["TEAMS_APP_ID"].ValueFrom.SecretKeyRef.Key != "teams-app-id" {
		t.Errorf("expected proxy TEAMS_APP_ID custom-teams-secret/teams-app-id, got %v", proxyEnv["TEAMS_APP_ID"].ValueFrom)
	}
	if proxyEnv["TEAMS_APP_PASSWORD"].ValueFrom.SecretKeyRef.Name != "custom-teams-secret" || proxyEnv["TEAMS_APP_PASSWORD"].ValueFrom.SecretKeyRef.Key != "teams-app-pwd" {
		t.Errorf("expected proxy TEAMS_APP_PASSWORD custom-teams-secret/teams-app-pwd, got %v", proxyEnv["TEAMS_APP_PASSWORD"].ValueFrom)
	}
	if proxyEnv["TEAMS_TENANT_ID"].Value != "teams-tenant-guid" {
		t.Errorf("expected proxy TEAMS_TENANT_ID teams-tenant-guid, got %v", proxyEnv["TEAMS_TENANT_ID"].Value)
	}
}

func TestBuildDeploymentTeamsAllowAllUsers(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				Teams: &agentv1alpha1.TeamsSpec{
					Enabled:       ptr.To(true),
					AllowAllUsers: ptr.To(true),
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}

	if envMap["TEAMS_ALLOW_ALL_USERS"].Value != "true" {
		t.Errorf("expected TEAMS_ALLOW_ALL_USERS true, got %s", envMap["TEAMS_ALLOW_ALL_USERS"].Value)
	}
}

func TestBuildDeploymentTeamsDefaultDisallowAllUsers(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "my-agent",
			Namespace: "my-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				Teams: &agentv1alpha1.TeamsSpec{
					Enabled: ptr.To(true),
				},
			},
		},
	}

	dep := buildDeployment(agent, "abcd1234", "efgh5678", "ijkl9012", "policy3456", nil, renderOptions{imageVolumeSupported: true})
	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}

	if envMap["TEAMS_ALLOW_ALL_USERS"].Value != "false" {
		t.Errorf("expected TEAMS_ALLOW_ALL_USERS false by default, got %s", envMap["TEAMS_ALLOW_ALL_USERS"].Value)
	}
}

func TestBuildConfigMapTeamsEnabled(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				Teams: &agentv1alpha1.TeamsSpec{
					Enabled: ptr.To(true),
				},
			},
		},
	}

	cm := buildConfigMap(agent, nil)
	yamlContent := defaultProfileYAML(t, cm)
	if !strings.Contains(yamlContent, "teams:") || !strings.Contains(yamlContent, "enabled: true") {
		t.Errorf("expected config.yaml to enable teams platform, got:\n%s", yamlContent)
	}
	if !strings.Contains(yamlContent, "typing_status_text: Kage is thinking…") {
		t.Errorf("expected config.yaml to set teams typing status text, got:\n%s", yamlContent)
	}
}

func TestBuildConfigMapTeamsAdaptiveCards(t *testing.T) {
	for _, tc := range []struct {
		name        string
		integration *agentv1alpha1.PlatformAgentIntegrationSpec
	}{
		{"teams enabled", &agentv1alpha1.PlatformAgentIntegrationSpec{
			Teams: &agentv1alpha1.TeamsSpec{Enabled: ptr.To(true)},
		}},
		{"no integration", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
				Spec:       agentv1alpha1.PlatformAgentSpec{Integration: tc.integration},
			}

			var cfg struct {
				Platforms struct {
					Teams struct {
						Extra map[string]any `json:"extra"`
					} `json:"teams"`
				} `json:"platforms"`
			}
			raw := defaultProfileYAML(t, buildConfigMap(agent, nil))
			if err := k8syaml.Unmarshal([]byte(raw), &cfg); err != nil {
				t.Fatalf("the default profile overlay is not parseable: %v\n%s", err, raw)
			}
			if got := cfg.Platforms.Teams.Extra["adaptive_cards"]; got != true {
				t.Errorf("platforms.teams.extra.adaptive_cards = %v, want true; got:\n%s", got, raw)
			}
		})
	}
}

func TestBuildFluentBitConfigMap(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}
	cm := buildFluentBitConfigMap(agent)
	if cm.Name != "test-agent-fluent-bit-config" {
		t.Errorf("expected configmap name test-agent-fluent-bit-config, got %s", cm.Name)
	}
	if cm.Namespace != "test-ns" {
		t.Errorf("expected configmap namespace test-ns, got %s", cm.Namespace)
	}
	fbConf, ok := cm.Data["fluent-bit.conf"]
	if !ok {
		t.Fatalf("expected fluent-bit.conf key, not found")
	}
	if !strings.Contains(fbConf, "Name              tail") {
		t.Errorf("expected fluent-bit.conf to contain Input Name tail")
	}
}

// The tail cursors survive the pod. The sidecar keeps both DB files in a
// per-agent directory on the system-metadata claim, read-write, and the
// rendered config points each input at that directory; an emptyDir would start
// every replacement pod from byte zero, and the agent's data claim is mounted
// at its root by containers that run model-authored code, which could rewrite
// a cursor into a file SQLite cannot open. So the claim's only other mounts
// stay at subPath session, which is the isolation this test holds.
func TestFluentBitKeepsItsCursorsOnTheMetadataClaim(t *testing.T) {
	// The dashboard is on by default, so the isolation check below sees it.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"},
	}
	if !isDashboardEnabled(agent) {
		t.Fatal("the dashboard must render here for the isolation check to cover it")
	}
	dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", nil, renderOptions{imageVolumeSupported: true})
	pod := dep.Spec.Template.Spec

	const wantSubPath = "fluent-bit-state/my-agent"
	fb := containerByName(t, pod.Containers, "fluent-bit")
	var stateMounts []corev1.VolumeMount
	for _, m := range fb.VolumeMounts {
		if m.Name == "system-metadata" {
			stateMounts = append(stateMounts, m)
		}
	}
	if len(stateMounts) != 1 {
		t.Fatalf("fluent-bit mounts system-metadata %d times, want 1: %+v", len(stateMounts), fb.VolumeMounts)
	}
	got := stateMounts[0]
	if got.MountPath != "/var/lib/fluent-bit" || got.SubPath != wantSubPath || got.ReadOnly {
		t.Errorf("fluent-bit's system-metadata mount is %+v, want /var/lib/fluent-bit at subPath %s, read-write", got, wantSubPath)
	}

	// The per-agent directory is reached by this container alone. Every other
	// container in the pod, init containers included, mounts the claim at
	// subPath session or not at all; a root mount or a second subPath into
	// fluent-bit-state would hand the cursors to a container the sidecar does not
	// trust.
	all := append(append([]corev1.Container{}, pod.InitContainers...), pod.Containers...)
	for _, c := range all {
		if c.Name == "fluent-bit" {
			continue
		}
		for _, m := range c.VolumeMounts {
			if m.Name == "system-metadata" && m.SubPath != "session" {
				t.Errorf("container %s mounts system-metadata at subPath %q; only fluent-bit may leave session", c.Name, m.SubPath)
			}
		}
	}

	// Both inputs keep their positions under the mount, each in its own locked
	// file; a DB on the read-only root or on a path that is not mounted would
	// fail to open at start. The journal mode is the rollback journal, not WAL:
	// the claim is a gofer-backed mount under a runtime class, where WAL mode
	// corrupts (sqliteJournalModeDelete), and a corrupt cursor on a claim
	// outlives the pod.
	fbConf := buildFluentBitConfigMap(agent).Data["fluent-bit.conf"]
	inputs := fluentBitSections(fbConf, "[INPUT]")
	if len(inputs) != 2 {
		t.Fatalf("fluent-bit.conf has %d [INPUT] sections, want 2:\n%s", len(inputs), fbConf)
	}
	wantDB := map[string]string{
		"agent.logs":  "/var/lib/fluent-bit/fluent-bit.db",
		"agent.audit": "/var/lib/fluent-bit/fluent-bit-audit.db",
	}
	for _, section := range inputs {
		tag := fluentBitField(section, "Tag")
		if db := fluentBitField(section, "DB"); db != wantDB[tag] {
			t.Errorf("the %s input's DB is %q, want %q:\n%s", tag, db, wantDB[tag], section)
		}
		if locking := fluentBitField(section, "DB.locking"); locking != "true" {
			t.Errorf("the %s input's DB.locking is %q, want true:\n%s", tag, locking, section)
		}
		if mode := fluentBitField(section, "DB.journal_mode"); mode != "delete" {
			t.Errorf("the %s input's DB.journal_mode is %q, want delete:\n%s", tag, mode, section)
		}
	}
}

// The logs input tails every *.log under logs/ except the gateway's shutdown
// diagnostic file, which keeps process listings for the volume and is not a log
// (gke-labs/kube-agents#9235). The name is the one the entrypoint's cleanup and
// the Hermes patch use, so a rename on either side fails here.
func TestFluentBitLogsInputLeavesOutTheShutdownDiagnosticLog(t *testing.T) {
	fbConf := buildFluentBitConfigMap(&agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}).Data["fluent-bit.conf"]
	var logs string
	for _, section := range fluentBitSections(fbConf, "[INPUT]") {
		if fluentBitField(section, "Tag") == "agent.logs" {
			logs = section
		}
	}
	if logs == "" {
		t.Fatalf("fluent-bit.conf has no agent.logs input:\n%s", fbConf)
	}
	if got, want := fluentBitValues(logs, "Exclude_Path"), []string{"/opt/data/logs/gateway-shutdown-diag.log"}; !reflect.DeepEqual(got, want) {
		t.Errorf("the logs input's Exclude_Path is %v, want %v:\n%s", got, want, logs)
	}
	if path := fluentBitField(logs, "Path"); path != "/opt/data/logs/*.log" {
		t.Errorf("the logs input's Path is %q, want /opt/data/logs/*.log:\n%s", path, logs)
	}

	entrypoint, err := os.ReadFile(filepath.Join("..", "..", "..", "deploy", "shared", "docker-entrypoint.sh"))
	if err != nil {
		t.Fatalf("read the entrypoint: %v", err)
	}
	if want := "readonly SHUTDOWN_DIAG_LOG=" + shutdownDiagLogName + "\n"; !strings.Contains(string(entrypoint), want) {
		t.Errorf("deploy/shared/docker-entrypoint.sh does not carry %q", strings.TrimSpace(want))
	}
}

// The audit trail: the sidecar tails the file the two emitters write, as JSON,
// with no regex over Hermes' log line anywhere in the configuration. The input
// has to name every profile's file, so that turning an emitter on for a profile
// needs no change here, and the json decoder has to be in parsers.conf, because
// this mount replaces the sidecar's own parsers file and a built-in name would
// not resolve. Hermes' own log keeps its text input exactly as it was.
func TestFluentBitTailsTheAuditFileAsJSON(t *testing.T) {
	cm := buildFluentBitConfigMap(&agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	})
	fbConf := cm.Data["fluent-bit.conf"]
	parsers := cm.Data["parsers.conf"]

	// [SERVICE] names this parsers.conf and only this one: the mount replaces the
	// sidecar's built-in parsers file, so a second Parsers_File line would pull in
	// another that audit_json or gchat_event could resolve against instead.
	services := fluentBitSections(fbConf, "[SERVICE]")
	if len(services) != 1 {
		t.Fatalf("fluent-bit.conf has %d [SERVICE] sections, want 1:\n%s", len(services), fbConf)
	}
	if pf := fluentBitValues(services[0], "Parsers_File"); len(pf) != 1 || pf[0] != "parsers.conf" {
		t.Errorf("[SERVICE] Parsers_File is %v, want exactly [parsers.conf]:\n%s", pf, services[0])
	}

	inputs := fluentBitSections(fbConf, "[INPUT]")
	if len(inputs) != 2 {
		t.Fatalf("fluent-bit.conf has %d [INPUT] sections, want 2 (Hermes' logs and the audit file):\n%s", len(inputs), fbConf)
	}
	var audit, logs string
	for _, section := range inputs {
		switch fluentBitField(section, "Tag") {
		case "agent.audit":
			audit = section
		case "agent.logs":
			logs = section
		}
	}
	if audit == "" || logs == "" {
		t.Fatalf("fluent-bit.conf lacks the agent.audit or the agent.logs input:\n%s", fbConf)
	}
	for _, want := range []struct{ key, val string }{
		{"Name", "tail"},
		{"Path", fluentBitAuditTailPath},
		{"Parser", "audit_json"},
		{"Path_Key", "file_path"},
		{"Read_from_Head", "On"},
	} {
		if got := fluentBitField(audit, want.key); got != want.val {
			t.Errorf("the audit input's %s is %q, want %q:\n%s", want.key, got, want.val, audit)
		}
	}
	if ps := fluentBitValues(audit, "Parser"); len(ps) != 1 {
		t.Errorf("the audit input has %d Parser lines %v, want exactly 1 (audit_json); a second would override it:\n%s", len(ps), ps, audit)
	}
	if p := fluentBitField(logs, "Parser"); p != "" {
		t.Errorf("the agent.logs input parses its lines with parser %q; Hermes' log stays text:\n%s", p, logs)
	}
	if got, want := fluentBitField(logs, "Path"), fluentBitDataMount+"/logs/*.log"; got != want {
		t.Errorf("the agent.logs input reads %q, not the front door's logs %q:\n%s", got, want, logs)
	}
	dbs := regexp.MustCompile(`DB\s+(\S+)`).FindAllStringSubmatch(fbConf, -1)
	if len(dbs) != 2 || dbs[0][1] == dbs[1][1] {
		t.Errorf("the two tail inputs must keep their positions in two DB files, got %v", dbs)
	}

	// The path reaches the front door's file and any named profile's, and
	// nothing else: not Hermes' log, not a rotated backup.
	for _, path := range []string{
		"/opt/data/logs/audit.jsonl",
		"/opt/data/profiles/platform/logs/audit.jsonl",
		"/opt/data/profiles/cluster-prod-a/logs/audit.jsonl",
	} {
		if !fluentBitPathMatches(t, fluentBitAuditTailPath, path) {
			t.Errorf("the audit input does not reach %s", path)
		}
	}
	for _, path := range []string{
		"/opt/data/logs/agent.log",
		"/opt/data/logs/audit.jsonl.1",
		"/opt/data/logs/audit.jsonl.lock",
		"/opt/data/profiles/platform/logs/agent.log",
	} {
		if fluentBitPathMatches(t, fluentBitAuditTailPath, path) {
			t.Errorf("the audit input reaches %s, which is not an audit file", path)
		}
	}
	// Nor does Hermes' text input reach the audit file, its backups or the
	// emitters' lock file beside it.
	for _, path := range []string{
		"/opt/data/logs/audit.jsonl",
		"/opt/data/logs/audit.jsonl.1",
		"/opt/data/logs/audit.jsonl.lock",
	} {
		if fluentBitPathMatches(t, "/opt/data/logs/*.log", path) {
			t.Errorf("the agent.logs input reaches %s", path)
		}
	}

	// The section counts are fixed: every section the config has is vetted
	// below, so a new one -- a reinstated regex lift among them -- has to be
	// added here first and explained. Counted across every ConfigMap key, case-
	// insensitively, so a section @INCLUDEd from another key or spelled
	// [filter] is counted too.
	for _, want := range []struct {
		header string
		count  int
	}{
		{"[SERVICE]", 1},
		{"[INPUT]", 2},
		{"[FILTER]", 2},
		{"[OUTPUT]", 1},
		{"[PARSER]", 2},
	} {
		if got := fluentBitCount(cm.Data, want.header); got != want.count {
			t.Errorf("the ConfigMap has %d %s sections across all keys, want %d; a new section must be vetted in this test", got, want.header, want.count)
		}
	}

	// The audit input names audit_json; parsers.conf has to decode it as JSON,
	// not lift fields with a regex. The sidecar's own parsers.conf is replaced
	// by this mount, so a built-in name would not resolve.
	var auditParser string
	for _, section := range fluentBitSections(parsers, "[PARSER]") {
		if fluentBitField(section, "Name") == "audit_json" {
			auditParser = section
		}
	}
	if auditParser == "" {
		t.Errorf("parsers.conf lacks the audit_json parser the audit input names:\n%s", parsers)
	} else if f := fluentBitField(auditParser, "Format"); !strings.EqualFold(f, "json") {
		t.Errorf("the audit_json parser's Format is %q, want json; the audit records are JSON, not lifted:\n%s", f, auditParser)
	}
	for name, data := range cm.Data {
		for _, gone := range []string{"hermes_audit_line", "Key_Name      audit_json"} {
			if strings.Contains(data, gone) {
				t.Errorf("%s still carries %q; the regex lift is gone and the records are not in Hermes' log", name, gone)
			}
		}
	}

	// No regex lifts fields out of the audit records, under any name: the
	// records are JSON, decoded by the json parser on the input, and the only
	// regex is Hermes' own log line. Assert the class over every [FILTER], by
	// Name -- an unexpected Name is a section this test has not vetted and
	// fails closed, not a continue that hides a lift.
	parserFilters, recordModifierFilters := 0, 0
	for _, section := range fluentBitSections(fbConf, "[FILTER]") {
		switch name := fluentBitField(section, "Name"); name {
		case "parser":
			parserFilters++
			if match := fluentBitField(section, "Match"); match != "agent.logs" {
				t.Errorf("a parser FILTER matches %q; a regex parser must not reach the audit records:\n%s", match, section)
			}
			if ps := fluentBitValues(section, "Parser"); len(ps) != 1 || ps[0] != "gchat_event" {
				t.Errorf("a parser FILTER has Parser lines %v, want exactly [gchat_event]; a second parser would run over the stream and the audit lift must not return:\n%s", ps, section)
			}
		case "record_modifier":
			recordModifierFilters++
			if match := fluentBitField(section, "Match"); match != "agent.*" {
				t.Errorf("the record_modifier FILTER matches %q, want agent.* (both streams stamped):\n%s", match, section)
			}
		default:
			t.Errorf("unexpected [FILTER] Name %q; a new filter must be vetted here -- is it a regex lift on the audit stream?:\n%s", name, section)
		}
	}
	// Exactly one of each: the [FILTER] count is 2, but that alone allows two
	// parser filters and no record_modifier -- a second gchat_event parser retagged
	// onto agent.audit among them. Pin the split.
	if parserFilters != 1 {
		t.Errorf("fluent-bit.conf has %d parser [FILTER]s, want exactly 1 (gchat_event over agent.logs)", parserFilters)
	}
	if recordModifierFilters != 1 {
		t.Errorf("fluent-bit.conf has %d record_modifier [FILTER]s, want exactly 1 (stamping agent.*)", recordModifierFilters)
	}
	// gchat_event is the only regex-format parser; every other [PARSER] decodes
	// rather than lifts.
	for _, section := range fluentBitSections(parsers, "[PARSER]") {
		name := fluentBitField(section, "Name")
		if format := fluentBitField(section, "Format"); strings.EqualFold(format, "regex") && name != "gchat_event" {
			t.Errorf("parsers.conf has a regex parser %q besides gchat_event; the audit records are JSON, not lifted:\n%s", name, section)
		}
	}

	// gchat_event is trusted by name above, so its regex is pinned verbatim: a
	// change to what it captures -- widening it to lift an audit field through the
	// one parser the guard exempts -- has to be re-vetted here, not merged silently.
	var gchatParser string
	for _, section := range fluentBitSections(parsers, "[PARSER]") {
		if fluentBitField(section, "Name") == "gchat_event" {
			gchatParser = section
		}
	}
	if gchatParser == "" {
		t.Errorf("parsers.conf lacks the gchat_event parser:\n%s", parsers)
	} else if got, want := fluentBitField(gchatParser, "Regex"), `User=(?<gchat_user>[^,\s]+),\s*Session=(?<gchat_session>[^,\s]+)`; got != want {
		t.Errorf("gchat_event Regex is %q, want %q; a change to the one trusted regex must be re-vetted here", got, want)
	}

	// No parser merges a decoded field back into the record, and nothing selects a
	// stream by regex. Decode_Field / Decode_Field_As json <field> takes a JSON
	// object a line carries and lifts its keys into the record -- the audit lift by
	// another name; Match_Regex selects streams by pattern where this config matches
	// by exact tag, so it could reach the audit stream a plain Match does not. The
	// records are decoded whole by the json-format audit_json parser on the input.
	// Fail closed on either key across every ConfigMap value.
	for name, data := range cm.Data {
		for _, line := range strings.Split(data, "\n") {
			if strings.HasPrefix(strings.TrimSpace(line), "#") {
				continue
			}
			if f := strings.Fields(line); len(f) >= 1 {
				switch strings.ToLower(f[0]) {
				case "decode_field", "decode_field_as":
					t.Errorf("%s carries %q; a Decode_Field merge lifts a field into the record, the audit records are JSON on the input:\n%s", name, strings.TrimSpace(line), data)
				case "match_regex":
					t.Errorf("%s carries %q; a Match_Regex selects streams by regex and this config matches by exact tag -- it could reach the audit stream a plain Match does not:\n%s", name, strings.TrimSpace(line), data)
				}
			}
		}
	}

	// Both streams are shipped: exactly one stdout output, covering agent.*.
	outputs := fluentBitSections(fbConf, "[OUTPUT]")
	if len(outputs) != 1 {
		t.Fatalf("fluent-bit.conf has %d [OUTPUT] sections, want 1:\n%s", len(outputs), fbConf)
	}
	if name := fluentBitField(outputs[0], "Name"); name != "stdout" {
		t.Errorf("the output is %q, want stdout:\n%s", name, outputs[0])
	}
	if match := fluentBitField(outputs[0], "Match"); match != "agent.*" {
		t.Errorf("the output matches %q, want agent.* (both streams shipped):\n%s", match, outputs[0])
	}
}

// fluentBitHeaderRe matches a section-start line and captures its name. fluent-bit
// opens a section on any line whose first non-space byte is '[', taking the name
// up to the first ']' and ignoring the rest of the line, so this is a prefix match,
// not the whole line: [FILTER] # lift opens a live filter and has to be seen as
// one. A key line never begins with '[' -- a key whose value carries a bracket
// still starts with the key -- so a prefix match cannot mistake a value for a header.
var fluentBitHeaderRe = regexp.MustCompile(`^\[([A-Za-z0-9_]+)\]`)

// fluentBitSections returns every section of conf whose header names header
// (e.g. "[FILTER]"), case-insensitively. A section runs from its header line to
// the line before the next header, so a blank line, a comment, trailing text
// after the ']' or the header's casing between sections cannot hide one:
// fluent-bit opens a section on any line that starts [NAME], needs no separator,
// ignores what follows the ']', and reads the header case-insensitively.
func fluentBitSections(conf, header string) []string {
	var sections []string
	var cur []string
	inWanted := false
	flush := func() {
		if inWanted && len(cur) > 0 {
			sections = append(sections, strings.Join(cur, "\n"))
		}
	}
	for _, line := range strings.Split(conf, "\n") {
		if m := fluentBitHeaderRe.FindStringSubmatch(strings.TrimSpace(line)); m != nil {
			flush()
			inWanted = strings.EqualFold("["+m[1]+"]", header)
			cur = nil
		}
		if inWanted {
			cur = append(cur, line)
		}
	}
	flush()
	return sections
}

// fluentBitCount returns how many sections with the given header appear across
// every value in data. Counting over all keys fails closed when a section is
// added under any of them, including one @INCLUDEd from another file.
func fluentBitCount(data map[string]string, header string) int {
	n := 0
	for _, conf := range data {
		n += len(fluentBitSections(conf, header))
	}
	return n
}

// fluentBitValues returns every value set for key in a fluent-bit section, in
// order, whatever whitespace separates key and value and whatever case the key
// is written in. Comment lines are skipped. A repeated key -- a second Parser on
// an input, a second Parsers_File in [SERVICE] -- yields more than one value, so
// a caller pinning a single-valued key can assert there is exactly one rather
// than read only the first and miss a duplicate fluent-bit would honour.
func fluentBitValues(section, key string) []string {
	var values []string
	for _, line := range strings.Split(section, "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "#") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) >= 2 && strings.EqualFold(fields[0], key) {
			values = append(values, strings.Join(fields[1:], " "))
		}
	}
	return values
}

// fluentBitField returns the first value fluentBitValues finds for key in a
// fluent-bit section, or "" if the key is absent. fluent-bit's classic-format
// keys are case-insensitive, so the test reads them that way.
func fluentBitField(section, key string) string {
	if values := fluentBitValues(section, key); len(values) > 0 {
		return values[0]
	}
	return ""
}

// fluentBitPathMatches reports whether a comma-separated fluent-bit tail Path
// reaches path. The plugin globs each pattern the way a shell would, which is
// what filepath.Match implements.
func fluentBitPathMatches(t *testing.T, patterns, path string) bool {
	t.Helper()
	for _, pattern := range strings.Split(patterns, ",") {
		ok, err := filepath.Match(pattern, path)
		if err != nil {
			t.Fatalf("bad tail pattern %q: %v", pattern, err)
		}
		if ok {
			return true
		}
	}
	return false
}

// The sidecar tails the file by the name the emitters write it under. The two
// are in different languages, so this holds the Go constant to the Python one.
func TestFluentBitAuditFileNameMatchesTheEmitters(t *testing.T) {
	path := filepath.Join("..", "..", "..", "agents", "chat", "defaults", "plugins", "common", "audit_sink.py")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	for _, want := range []string{
		fmt.Sprintf("AUDIT_FILE_NAME = %q", auditFileName),
		`LOGS_DIR_NAME = "logs"`,
		// The lock file beside the audit file has to stay outside both tail globs
		// above, which the negative cases in TestFluentBitTailsTheAuditFileAsJSON
		// check against this suffix.
		`AUDIT_LOCK_FILE_SUFFIX = ".lock"`,
	} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("%s does not declare %s; the sidecar would tail a file the emitters never write", path, want)
		}
	}
}

func TestBuildPlatformService(t *testing.T) {
	t.Run("DashboardEnabled_Default", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "test-platform-agent",
				Namespace: "test-ns",
			},
		}

		svc := buildPlatformService(agent)
		if svc.Name != "test-platform-agent" {
			t.Errorf("expected Service name test-platform-agent, got %s", svc.Name)
		}
		if svc.Namespace != "test-ns" {
			t.Errorf("expected Service namespace test-ns, got %s", svc.Namespace)
		}

		if len(svc.Spec.Ports) != 2 {
			t.Errorf("expected 2 service ports when dashboard enabled, got %d", len(svc.Spec.Ports))
		}

		portsMap := make(map[string]int32)
		for _, port := range svc.Spec.Ports {
			portsMap[port.Name] = port.Port
		}

		if portsMap["api"] != 8642 {
			t.Errorf("expected api port 8642, got %d", portsMap["api"])
		}
		if portsMap["dashboard"] != 9119 {
			t.Errorf("expected dashboard port 9119, got %d", portsMap["dashboard"])
		}
		if svc.Spec.Ports[0].TargetPort.IntVal != 8643 {
			t.Errorf("expected api service to terminate at credential proxy port 8643, got %s", svc.Spec.Ports[0].TargetPort.String())
		}

		if svc.Spec.Selector["app"] != "test-platform-agent-gateway" {
			t.Errorf("expected selector app=test-platform-agent-gateway, got %s", svc.Spec.Selector["app"])
		}
	})

	t.Run("DashboardDisabled_Explicit", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "test-platform-agent",
				Namespace: "test-ns",
			},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					Hermes: &agentv1alpha1.HermesSpec{
						DashboardEnabled: ptr.To(false),
					},
				},
			},
		}

		svc := buildPlatformService(agent)
		if len(svc.Spec.Ports) != 1 {
			t.Errorf("expected 1 service port when dashboard disabled, got %d", len(svc.Spec.Ports))
		}
	})

	t.Run("DashboardEnabled", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "test-platform-agent",
				Namespace: "test-ns",
			},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					Hermes: &agentv1alpha1.HermesSpec{
						DashboardEnabled: ptr.To(true),
					},
				},
			},
		}

		svc := buildPlatformService(agent)
		if len(svc.Spec.Ports) != 2 {
			t.Errorf("expected 2 service ports when dashboard enabled, got %d", len(svc.Spec.Ports))
		}

		portsMap := make(map[string]int32)
		for _, port := range svc.Spec.Ports {
			portsMap[port.Name] = port.Port
		}

		if portsMap["api"] != 8642 {
			t.Errorf("expected api port 8642, got %d", portsMap["api"])
		}
		if portsMap["dashboard"] != 9119 {
			t.Errorf("expected dashboard port 9119, got %d", portsMap["dashboard"])
		}
	})
}

func TestBuildSettingsConfigMap(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org: "my-org",
					},
				},
			},
		},
	}

	cm := buildSettingsConfigMap(agent)
	if cm.Name != "test-agent-settings" {
		t.Errorf("expected configmap name test-agent-settings, got %s", cm.Name)
	}
	if cm.Namespace != "test-ns" {
		t.Errorf("expected configmap namespace test-ns, got %s", cm.Namespace)
	}
	content, ok := cm.Data["SETTINGS.md"]
	if !ok {
		t.Fatalf("expected SETTINGS.md key, not found")
	}
	expectedContent := "# GKE Scope Configuration\n"
	if content != expectedContent {
		t.Errorf("expected content:\n%q\ngot:\n%q", expectedContent, content)
	}
}

func TestBuildSettingsConfigMapNilIntegration(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: nil,
		},
	}

	cm := buildSettingsConfigMap(agent)
	content, ok := cm.Data["SETTINGS.md"]
	if !ok {
		t.Fatalf("expected SETTINGS.md key, not found")
	}
	expectedContent := "# GKE Scope Configuration\n"
	if content != expectedContent {
		t.Errorf("expected content:\n%q\ngot:\n%q", expectedContent, content)
	}
}

func TestBuildSettingsConfigMapNilGitHub(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: nil,
				},
			},
		},
	}

	cm := buildSettingsConfigMap(agent)
	content, ok := cm.Data["SETTINGS.md"]
	if !ok {
		t.Fatalf("expected SETTINGS.md key, not found")
	}
	expectedContent := "# GKE Scope Configuration\n"
	if content != expectedContent {
		t.Errorf("expected content:\n%q\ngot:\n%q", expectedContent, content)
	}
}

func TestBuildMinimalPlatformRole(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	role := buildMinimalPlatformRole(agent)
	expectedName := "kubeagents:minimal:test-ns:test-agent"
	if role.Name != expectedName {
		t.Errorf("expected ClusterRole name %s, got %s", expectedName, role.Name)
	}

	if len(role.Rules) != 12 {
		t.Fatalf("expected 12 PolicyRules, got %d", len(role.Rules))
	}

	// Core group rule
	ruleCore := role.Rules[0]
	if len(ruleCore.APIGroups) != 1 || ruleCore.APIGroups[0] != "" {
		t.Errorf("expected APIGroups [''], got %v", ruleCore.APIGroups)
	}

	// DisallowSecretsRead unset omits secrets, matching the new-install default.
	expectedCoreResources := []string{"nodes", "namespaces", "pods", "pods/log", "services", "endpoints", "events", "persistentvolumes", "persistentvolumeclaims", "resourcequotas", "limitranges", "configmaps", "serviceaccounts"}
	if !slices.Equal(ruleCore.Resources, expectedCoreResources) {
		t.Errorf("expected Resources %v, got %v", expectedCoreResources, ruleCore.Resources)
	}

	expectedVerbs := []string{"get", "list", "watch"}
	if !slices.Equal(ruleCore.Verbs, expectedVerbs) {
		t.Errorf("expected Verbs %v, got %v", expectedVerbs, ruleCore.Verbs)
	}

	// Metrics group rule
	ruleMetrics := role.Rules[1]
	if len(ruleMetrics.APIGroups) != 1 || ruleMetrics.APIGroups[0] != "metrics.k8s.io" {
		t.Errorf("expected APIGroups ['metrics.k8s.io'], got %v", ruleMetrics.APIGroups)
	}
	expectedMetricsResources := []string{"nodes", "pods"}
	if !slices.Equal(ruleMetrics.Resources, expectedMetricsResources) {
		t.Errorf("expected Metrics Resources %v, got %v", expectedMetricsResources, ruleMetrics.Resources)
	}
	expectedMetricsVerbs := []string{"get", "list"}
	if !slices.Equal(ruleMetrics.Verbs, expectedMetricsVerbs) {
		t.Errorf("expected Metrics Verbs %v, got %v", expectedMetricsVerbs, ruleMetrics.Verbs)
	}

	// DisallowSecretsRead=true omits secrets from the core group rule.
	disallowedAgent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Security: &agentv1alpha1.SecuritySpec{
					DisallowSecretsRead: ptr.To(true),
				},
			},
		},
	}
	disallowedRole := buildMinimalPlatformRole(disallowedAgent)
	if slices.Contains(disallowedRole.Rules[0].Resources, "secrets") {
		t.Errorf("expected DisallowSecretsRead=true to omit secrets, got %v", disallowedRole.Rules[0].Resources)
	}

	// DisallowSecretsRead=false includes secrets in the core group rule.
	allowedAgent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Security: &agentv1alpha1.SecuritySpec{
					DisallowSecretsRead: ptr.To(false),
				},
			},
		},
	}
	allowedRole := buildMinimalPlatformRole(allowedAgent)
	if !slices.Contains(allowedRole.Rules[0].Resources, "secrets") {
		t.Errorf("expected DisallowSecretsRead=false to include secrets, got %v", allowedRole.Rules[0].Resources)
	}
}

// The agent reads the GitOps reconcilers' sync objects to learn which repository
// and directory syncs a cluster. Nothing in that grant may write (and only the
// core API group may read Secrets for `<agent>-kube-proxy`'s redacted metadata
// path), and the kinds the sync lookup does not need stay out, so the readable
// inline values are bounded to what Applications and Kustomizations carry.
func TestMinimalPlatformRoleReadsTheGitOpsReconcilers(t *testing.T) {
	role := buildMinimalPlatformRole(&agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	})
	want := map[string][]string{
		"argoproj.io":                 {"applications"},
		"kustomize.toolkit.fluxcd.io": {"kustomizations"},
		"source.toolkit.fluxcd.io":    {"gitrepositories", "ocirepositories"},
		"configsync.gke.io":           {"rootsyncs", "reposyncs"},
	}
	excluded := map[string]string{
		"helmreleases":     "helm.toolkit.fluxcd.io",
		"applicationsets":  "argoproj.io",
		"appprojects":      "argoproj.io",
		"helmrepositories": "source.toolkit.fluxcd.io",
	}
	readOnly := []string{"get", "list", "watch"}
	seen := map[string]bool{}
	for _, rule := range role.Rules {
		if slices.Contains(rule.Resources, "secrets") && (!slices.Equal(rule.APIGroups, []string{""}) || !slices.Equal(rule.Verbs, readOnly)) {
			t.Errorf("minimal role grants secrets outside read-only core group: groups=%v verbs=%v", rule.APIGroups, rule.Verbs)
		}
		if slices.Contains(rule.Resources, "*") || slices.Contains(rule.APIGroups, "*") || slices.Contains(rule.Verbs, "*") {
			t.Errorf("minimal role carries a wildcard: %+v", rule)
		}
		for _, resource := range rule.Resources {
			if group, ok := excluded[resource]; ok && slices.Contains(rule.APIGroups, group) {
				t.Errorf("minimal role grants %s.%s, which carries inline values or templates", resource, group)
			}
		}
		for _, group := range rule.APIGroups {
			resources, ok := want[group]
			if !ok {
				continue
			}
			// Every rule on a pinned group is checked, not only the first: a
			// second rule on the same group must not widen it unseen.
			if seen[group] {
				t.Errorf("%s: more than one rule; the grant must be exactly %v", group, resources)
				continue
			}
			seen[group] = true
			if !slices.Equal(rule.Resources, resources) {
				t.Errorf("%s: resources %v, want %v", group, rule.Resources, resources)
			}
			if !slices.Equal(rule.Verbs, readOnly) {
				t.Errorf("%s: verbs %v, want %v", group, rule.Verbs, readOnly)
			}
		}
	}
	for group := range want {
		if !seen[group] {
			t.Errorf("minimal role has no rule for %s", group)
		}
	}
}

func TestBuildPlatformLocalRole(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	role := buildPlatformLocalRole(agent)
	expectedName := "kubeagents:local:test-ns:test-agent"
	if role.Name != expectedName {
		t.Errorf("expected Role name %s, got %s", expectedName, role.Name)
	}

	if len(role.Rules) != 1 {
		t.Fatalf("expected 1 PolicyRule, got %d", len(role.Rules))
	}

	rule := role.Rules[0]
	if len(rule.APIGroups) != 1 || rule.APIGroups[0] != "kubeagents.x-k8s.io" {
		t.Errorf("expected APIGroups ['kubeagents.x-k8s.io'], got %v", rule.APIGroups)
	}

	expectedVerbs := []string{"get", "list", "watch"}
	if !slices.Equal(rule.Verbs, expectedVerbs) {
		t.Errorf("expected Verbs %v, got %v", expectedVerbs, rule.Verbs)
	}
}

func TestBuildRoleBinding(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Security: &agentv1alpha1.SecuritySpec{
					ServiceAccountName: "custom-sa",
				},
			},
		},
	}

	rb := buildRoleBinding(agent, "test-binding", "test-role")
	if rb.Name != "test-binding" {
		t.Errorf("expected RoleBinding name test-binding, got %s", rb.Name)
	}
	if rb.Namespace != "test-ns" {
		t.Errorf("expected RoleBinding namespace test-ns, got %s", rb.Namespace)
	}
	if rb.RoleRef.Name != "test-role" || rb.RoleRef.Kind != "Role" {
		t.Errorf("expected RoleRef to Role test-role, got %v", rb.RoleRef)
	}
	if len(rb.Subjects) != 1 || rb.Subjects[0].Name != "custom-sa" {
		t.Errorf("expected Subject custom-sa, got %v", rb.Subjects)
	}
}

func TestBuildClusterRoleBinding(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Security: &agentv1alpha1.SecuritySpec{
					ServiceAccountName: "custom-sa",
				},
			},
		},
	}

	crb := buildClusterRoleBinding(agent, "test-binding", "test-role")
	if crb.Name != "test-binding" {
		t.Errorf("expected ClusterRoleBinding name test-binding, got %s", crb.Name)
	}
	if crb.Labels["kubeagents.x-k8s.io/agent-namespace"] != "test-ns" {
		t.Errorf("expected label agent-namespace test-ns, got %s", crb.Labels["kubeagents.x-k8s.io/agent-namespace"])
	}
	if crb.Labels["kubeagents.x-k8s.io/agent-name"] != "test-agent" {
		t.Errorf("expected label agent-name test-agent, got %s", crb.Labels["kubeagents.x-k8s.io/agent-name"])
	}

	if crb.RoleRef.Name != "test-role" {
		t.Errorf("expected RoleRef name test-role, got %s", crb.RoleRef.Name)
	}
	if crb.RoleRef.Kind != "ClusterRole" {
		t.Errorf("expected RoleRef kind ClusterRole, got %s", crb.RoleRef.Kind)
	}

	if len(crb.Subjects) != 1 {
		t.Fatalf("expected 1 Subject, got %d", len(crb.Subjects))
	}

	subject := crb.Subjects[0]
	if subject.Kind != "ServiceAccount" {
		t.Errorf("expected Subject kind ServiceAccount, got %s", subject.Kind)
	}
	if subject.Name != "custom-sa" {
		t.Errorf("expected Subject name custom-sa, got %s", subject.Name)
	}
	if subject.Namespace != "test-ns" {
		t.Errorf("expected Subject namespace test-ns, got %s", subject.Namespace)
	}
}

func TestBuildClusterRoleBindingDefaultSA(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	crb := buildClusterRoleBinding(agent, "test-binding", "test-role")

	if len(crb.Subjects) != 1 {
		t.Fatalf("expected 1 Subject, got %d", len(crb.Subjects))
	}

	subject := crb.Subjects[0]
	if subject.Name != "test-agent" {
		t.Errorf("expected Subject name test-agent, got %s", subject.Name)
	}
}

func TestGetConfigMapHash(t *testing.T) {
	hashNil, err := getConfigMapHash(nil)
	if err != nil {
		t.Errorf("unexpected error for nil configmap: %v", err)
	}
	if hashNil != "" {
		t.Errorf("expected empty string for nil configmap, got %s", hashNil)
	}

	cm := &corev1.ConfigMap{
		Data: map[string]string{
			"key1": "value1",
		},
	}
	hash1, err := getConfigMapHash(cm)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}

	// Add more data to change the hash
	cm.Data["key2"] = "value2"
	hash2, err := getConfigMapHash(cm)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}

	if hash1 == hash2 {
		t.Errorf("expected different hashes for different configmap data")
	}
}

// TestBuildDeploymentHA renders replicas: 2, which the operator caps at one
// replica (supportedGatewayReplicas) because a multi-replica gateway does not
// start.
func TestBuildDeploymentHA(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "ha-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						Replicas: ptr.To(int32(2)),
					},
				},
			},
		},
	}

	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	if *dep.Spec.Replicas != 1 {
		t.Errorf("expected replicas: 2 to be capped at 1, got %d", *dep.Spec.Replicas)
	}
	if dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType {
		t.Errorf("expected the single-replica Recreate strategy, got %s", dep.Spec.Strategy.Type)
	}

	if dep.Spec.Template.Spec.Affinity != nil {
		t.Fatalf("expected nil pod affinity when not explicitly specified in CR, got %v", dep.Spec.Template.Spec.Affinity)
	}
}

func TestBuildPVCStorageClass(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "sc-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Storages: []agentv1alpha1.StorageSpec{
						{
							Name:             "custom-storage",
							StorageClassName: ptr.To("standard-rwd"),
						},
					},
				},
			},
		},
	}

	pvc := buildPVC(agent)
	if pvc.Spec.StorageClassName != nil {
		t.Errorf("expected StorageClassName nil on default data PVC, got %v", *pvc.Spec.StorageClassName)
	}

	sysPvc := buildSystemPVC(agent)
	if sysPvc.Spec.StorageClassName != nil {
		t.Errorf("expected StorageClassName nil on system metadata PVC, got %v", *sysPvc.Spec.StorageClassName)
	}

	customPvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatalf("unexpected error from buildCustomPVCs: %v", err)
	}
	if len(customPvcs) != 1 || customPvcs[0].Spec.StorageClassName == nil || *customPvcs[0].Spec.StorageClassName != "standard-rwd" {
		t.Errorf("expected StorageClassName standard-rwd on custom PVC, got %v", *customPvcs[0].Spec.StorageClassName)
	}
}

func TestBuildCustomPVCsInvalidSize(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "invalid-size-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Storages: []agentv1alpha1.StorageSpec{
						{
							Name:        "bad-storage",
							StorageSize: "invalid-size-string",
						},
					},
				},
			},
		},
	}

	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatalf("unexpected error when parsing invalid storage size: %v", err)
	}
	if len(pvcs) != 1 {
		t.Fatalf("expected 1 PVC, got %d", len(pvcs))
	}
	expectedSize := resource.MustParse("5Gi")
	actualSize := pvcs[0].Spec.Resources.Requests[corev1.ResourceStorage]
	if actualSize.Cmp(expectedSize) != 0 {
		t.Errorf("expected size %v, got %v", expectedSize, actualSize)
	}
}

func TestBuildDeploymentReplicasConfig(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "custom-replicas-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						Replicas: ptr.To(int32(3)),
					},
				},
			},
		},
	}

	// Capped at one replica (supportedGatewayReplicas): three renders the
	// single-replica gateway, with none of the leader-election wiring.
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	if *dep.Spec.Replicas != 1 {
		t.Errorf("expected replicas: 3 to be capped at 1, got %d", *dep.Spec.Replicas)
	}

	// Leadership is the Lease that leader_elect.py holds, not a config key: nothing in
	// Hermes or in this repo reads a `leader_election` block out of config.yaml, and the
	// operator drove it through the container env below all along. The render used to
	// emit the block anyway; in a machine-global managed scope that put one profile's
	// lease name on every profile in the pod for no reader at all.
	yamlContent := defaultProfileYAML(t, buildConfigMap(agent, nil))
	if strings.Contains(yamlContent, "leader_election:") {
		t.Errorf("managed config must not carry a leader_election block, got:\n%s", yamlContent)
	}

	container := dep.Spec.Template.Spec.Containers[0]
	envMap := make(map[string]corev1.EnvVar)
	for _, env := range container.Env {
		envMap[env.Name] = env
	}
	for _, name := range []string{"ENABLE_LEADER_ELECTION", "LEADER_ELECTION_LEASE_NAME", "LEADER_ELECTION_NAMESPACE"} {
		if env, found := envMap[name]; found {
			t.Errorf("expected no %s on a capped gateway, got %q", name, env.Value)
		}
	}
}

// haAgent builds a PlatformAgent with `replicas` replicas and the dashboard left at its
// default (enabled), which is the shape both shared-state regressions needed.
func haAgent(name string, replicas int32) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{Replicas: ptr.To(replicas)},
				},
			},
		},
	}
}

func containerNamed(t *testing.T, dep *appsv1.Deployment, name string) corev1.Container {
	t.Helper()
	for _, c := range dep.Spec.Template.Spec.Containers {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("no container named %q in the pod spec", name)
	return corev1.Container{}
}

func envValue(c corev1.Container, name string) (string, bool) {
	// Last wins, as the kubelet resolves duplicates.
	value, found := "", false
	for _, env := range c.Env {
		if env.Name == name {
			value, found = env.Value, true
		}
	}
	return value, found
}

// TestSingleReplicaGatewayUsesTheImageCMD covers the counts above one too: the
// operator caps them at one replica, so none of them runs leader_elect.py,
// which exits at startup in a container with no in-cluster token (#2995).
func TestSingleReplicaGatewayUsesTheImageCMD(t *testing.T) {
	for _, replicas := range []int32{1, 2, 3} {
		t.Run(fmt.Sprintf("replicas=%d", replicas), func(t *testing.T) {
			dep := buildDeployment(haAgent("solo-agent", replicas), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
			gateway := containerNamed(t, dep, "platform-agent")

			if len(gateway.Command) != 0 || len(gateway.Args) != 0 {
				t.Errorf("expected the image CMD (`hermes gateway run`) to stand, got command=%v args=%v",
					gateway.Command, gateway.Args)
			}
		})
	}
}

// TestSharedStateOwnershipIsDeclaredNotInferred pins the contract in step 1.5 of
// deploy/shared/docker-entrypoint.sh: the operator names the owner, at every replica
// count, rather than leaving the entrypoint to infer it from argv.
//
// Inference cannot get the HA case right — the gateway's argv is `python3
// leader_elect.py` there and the word `gateway` appears nowhere in it — so the container
// that must do the setup reads as a sidecar and is skipped.
func TestSharedStateOwnershipIsDeclaredNotInferred(t *testing.T) {
	for _, replicas := range []int32{1, 2} {
		t.Run(fmt.Sprintf("replicas=%d", replicas), func(t *testing.T) {
			dep := buildDeployment(haAgent("owner-agent", replicas), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})

			for _, tc := range []struct{ container, want string }{
				{"platform-agent", "owner"},
				{"platform-agent-dashboard", "skip"},
			} {
				got, found := envValue(containerNamed(t, dep, tc.container), "AGENT_SHARED_STATE_SETUP")
				if !found {
					t.Errorf("%s: AGENT_SHARED_STATE_SETUP is unset, leaving the entrypoint to guess from argv", tc.container)
				} else if got != tc.want {
					t.Errorf("%s: expected AGENT_SHARED_STATE_SETUP=%s, got %s", tc.container, tc.want, got)
				}
			}
		})
	}
}

// TestAPIServerModelMatchesTheProfileModel pins the two halves of the model name
// together. The gateway's API server resolves its model once at startup, preferring
// API_SERVER_MODEL_NAME and falling back to a hardcoded "hermes-agent" that LiteLLM
// does not serve; the profile name in between is skipped because the provider is
// custom. Without the variable every session created through the API asks for a model
// that does not exist and dies on its first completion, while Chat keeps working
// because it resolves per message — so the failure is invisible in manual testing.
func TestAPIServerModelMatchesTheProfileModel(t *testing.T) {
	agent := haAgent("model-agent", 1)
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})

	got, found := envValue(containerNamed(t, dep, "platform-agent"), "API_SERVER_MODEL_NAME")
	if !found {
		t.Fatal("API_SERVER_MODEL_NAME is unset; the API server will fall back to hermes-agent " +
			"and LiteLLM will reject every session it creates")
	}

	// The default profile's whole-file rendering is the managed-scope key; there is no
	// `config.yaml` key in the ConfigMap any more.
	yamlContent := buildConfigMap(agent, nil).Data[managedConfigKey]
	if !strings.Contains(yamlContent, "model: "+got) {
		t.Errorf("API_SERVER_MODEL_NAME=%s does not match the model in the generated profile config; "+
			"the two must agree or API-created sessions request a model LiteLLM does not serve:\n%s",
			got, yamlContent)
	}
}

// chatAgent builds a PlatformAgent with both chat platforms enabled and an allowlist on
// each, which is what the managed-scope assertions below need to distinguish a pinned
// value from a defaulted one.
func chatAgent() *agentv1alpha1.PlatformAgent {
	a := newTestPlatformAgent()
	a.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		GoogleChat: &agentv1alpha1.GoogleChatSpec{
			Enabled:          ptr.To(true),
			ProjectID:        "proj",
			SubscriptionName: "sub",
			AllowedUsers:     []string{"users/alice"},
			HomeChannel:      "spaces/SEEDED",
		},
		Slack: &agentv1alpha1.SlackSpec{
			Enabled:         ptr.To(true),
			AllowedUsers:    []string{"U123"},
			HomeChannel:     "C0SEEDED",
			HomeChannelName: "#seeded",
		},
	}
	return a
}

// The whole point of issue #658: the front door's config.yaml must NOT be mounted, at
// any key, over the agent's own file. A mount point is read-only, and `/sethome`,
// `monitoring.install_id` and every saved slash-command preference are writes to that
// exact path. The operator's rendering reaches the agent as the managed scope instead —
// a separate directory Hermes overlays at load time.
func TestRenderedConfigIsNotMountedOverTheAgentsOwn(t *testing.T) {
	dep := buildDeployment(chatAgent(), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	gateway := containerNamed(t, dep, "platform-agent")

	for _, m := range gateway.VolumeMounts {
		if m.MountPath == defaultAgentHome+"/config.yaml" {
			t.Fatalf("the agent's config.yaml is a mount point again, so every runtime write to it "+
				"fails (issue #658): %+v", m)
		}
	}
}

// The managed scope has to arrive as a DIRECTORY mount, and read-only.
//
// Not a subPath: a subPath mount never receives kubelet ConfigMap updates, so an
// operator-side policy change would sit in the ConfigMap and never reach the running
// pod. managed_scope.py caches on (mtime_ns, size) precisely so a directory mount can be
// picked up in place.
func TestManagedScopeIsADirectoryMount(t *testing.T) {
	dep := buildDeployment(chatAgent(), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	gateway := containerNamed(t, dep, "platform-agent")

	var mount *corev1.VolumeMount
	for i, m := range gateway.VolumeMounts {
		if m.MountPath == managedScopeDir {
			mount = &gateway.VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("no mount at %s, so hermes finds no managed scope and every pinned key is "+
			"silently writable (managed scope fails open); mounts were %+v", managedScopeDir, gateway.VolumeMounts)
	}
	if mount.SubPath != "" {
		t.Errorf("the managed scope is subPath-mounted (%q); the kubelet does not update a subPath, "+
			"so a policy change would never reach a running pod", mount.SubPath)
	}
	if !mount.ReadOnly {
		t.Error("the managed scope must be read-only: it is what the agent is not allowed to change")
	}
	if got, found := envValue(gateway, "HERMES_MANAGED_DIR"); !found || got != managedScopeDir {
		t.Errorf("HERMES_MANAGED_DIR = %q (found=%v), want %q", got, found, managedScopeDir)
	}

	// Both keys have to be projected, and under the names hermes looks for.
	var vol *corev1.Volume
	for i, v := range dep.Spec.Template.Spec.Volumes {
		if v.Name == managedVolumeName {
			vol = &dep.Spec.Template.Spec.Volumes[i]
		}
	}
	if vol == nil || vol.ConfigMap == nil {
		t.Fatalf("no ConfigMap volume %q backing the managed scope", managedVolumeName)
	}
	want := map[string]string{managedConfigKey: "config.yaml", managedEnvKey: ".env"}
	got := map[string]string{}
	for _, item := range vol.ConfigMap.Items {
		got[item.Key] = item.Path
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("managed volume projects %v, want %v", got, want)
	}
}

// What the managed config pins, and what it deliberately does not.
//
// The scope is machine-global — one /etc/hermes for every profile in the pod — so the only
// things that belong in it are the ones identical for every profile AND beyond the agent's
// own repair. `model` qualifies: an agent that repoints model.base_url at nothing loses the
// ability to reason its way back, and before the pin that survived a restart. `platforms`
// qualifies for the same reason at the other end — break the chat front door and there is
// no channel left to be told to fix it.
//
// Toolsets do NOT qualify, though they were pinned once: an over-broad toolset is something
// a human can still talk the agent out of, and the per-profile lists differ, so pinning them
// gave every profile the front door's tools. They live in each profile's own image config.
//
// `platforms.<p>.home_channel` is not pinned either — that is what `/sethome` sets, and
// pinning it is exactly the bug in #658.
func TestManagedConfigPinsModelAndPlatformsButNotHomeChannel(t *testing.T) {
	var cfg map[string]any
	if err := yaml.Unmarshal([]byte(buildConfigMapData(chatAgent(), nil)[managedConfigKey]), &cfg); err != nil {
		t.Fatalf("managed config does not parse as YAML, so hermes fails open and pins nothing: %v", err)
	}

	for _, key := range []string{"model", "platforms"} {
		if _, ok := cfg[key]; !ok {
			t.Errorf("%q is absent from the managed config, so the agent can set it freely", key)
		}
	}
	for _, key := range []string{"toolsets", "platform_toolsets"} {
		if _, ok := cfg[key]; ok {
			t.Errorf("%q is pinned machine-globally, so every profile in the pod gets the front "+
				"door's tool list instead of its own", key)
		}
	}
	model, _ := cfg["model"].(map[string]any)
	// api_mode belongs here with the endpoint: `/model <x> --global` persists the two
	// together, so pinning base_url alone leaves a switch able to write a mismatched
	// wire protocol next to it that survives a restart.
	for _, leaf := range []string{"default", "provider", "base_url", "api_mode"} {
		if _, ok := model[leaf]; !ok {
			t.Errorf("model.%s is not pinned; the agent can repoint its own LLM endpoint", leaf)
		}
	}

	platforms, _ := cfg["platforms"].(map[string]any)
	for name := range platforms {
		p, _ := platforms[name].(map[string]any)
		if _, ok := p["home_channel"]; ok {
			t.Errorf("platforms.%s.home_channel is pinned, so hermes strips it from every save and "+
				"/sethome silently does nothing (issue #658)", name)
		}
	}
}

// The managed .env exists for one reason: gateway/config.py applies env overrides AFTER
// the managed overlay, so a container env var beats a pinned `platforms.*` leaf. Pinning
// the same answer in the .env — which load_hermes_dotenv applies last with override=True,
// and which save_env_value refuses to overwrite — is what closes that inversion.
//
// The home-channel vars are excluded on purpose. They stay ordinary container env, which
// the PVC .env (also override=True) beats, so the CR value seeds the home channel and
// `/sethome` wins from then on.
//
// The Chat and Slack keys are not among the pins: the A2A gateway consumes
// both and the Hermes google_chat and slack platforms render nothing for
// them (TestTheLegacyChatConsumerIsNotRendered,
// TestTheLegacySlackConsumerIsNeverRendered). Teams is the one platform
// Hermes still serves, so its keys and the gateway-wide pair are pinned.
func TestManagedEnvPinsPlatformKeysButNotHome(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	env := renderManagedEnv(chatAgent())
	for _, key := range []string{
		"SLACK_RELAY_URL", "SLACK_ALLOWED_USERS", "SLACK_ALLOW_ALL_USERS",
		"GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS",
	} {
		if strings.Contains(env, key+"=") {
			t.Errorf("%s is pinned for a platform Hermes does not run:\n%s", key, env)
		}
	}
	teams := chatAgent()
	teams.Spec.Integration.Teams = &agentv1alpha1.TeamsSpec{Enabled: ptr.To(true), AllowedUsers: []string{"alice@example.com"}}
	env = renderManagedEnv(teams)
	for _, key := range []string{
		"TEAMS_RELAY_URL", "TEAMS_ALLOWED_USERS", "TEAMS_ALLOW_ALL_USERS",
		"GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS",
	} {
		if !strings.Contains(env, key+"=") {
			t.Errorf("%s is not pinned, so the agent can write it to its own .env and take the "+
				"front door off the air:\n%s", key, env)
		}
	}
	for _, key := range []string{"GOOGLE_CHAT_HOME_CHANNEL", "SLACK_HOME_CHANNEL", "SLACK_HOME_CHANNEL_NAME"} {
		if strings.Contains(env, key+"=") {
			t.Errorf("%s is pinned, so save_env_value rejects the write and /sethome cannot set a "+
				"home channel (issue #658):\n%s", key, env)
		}
	}

	// A deployment with no chat integration pins no PLATFORM key — an agent with no chat
	// integration has no platform credential worth freezing, and a pin invented for one
	// would only be a key the agent is refused permission to set. What survives is the
	// fifteen unconditional pins, none of which is about chat: the loopback bearer (see
	// the next test), the PVC's directory mode, the mode pin (always next), the three
	// earned-autonomy switches, the scope path, the resolved scope's path, the empty
	// management-project override, the dial's admin list, empty, the stall watch's three
	// knobs, empty, the incident count's two settings, empty, the self-update mode, empty, the
	// Pub/Sub platform relay URL, empty, and the project that qualifies its routes.
	bare := renderManagedEnv(newTestPlatformAgent())
	want := "API_SERVER_KEY=" + loopbackAgentAPIKey + "\n" +
		"HERMES_HOME_MODE=" + hermesHomeMode + "\n" +
		kubeagentsModeEnvKey + "=" + kubeagentsModeValue + "\n" +
		envPostMergeCheck + "=off\n" +
		envAutomerge + "=off\n" +
		envDial + "=off\n" +
		scopeFileEnvKey + "=" + scopeDir + "/" + scopeFileName + "\n" +
		resolvedScopeFileEnvKey + "=" + resolvedScopeDir + "/" + scopeResolvedDataKey + "\n" +
		scopeClustersFileEnvKey + "=" + scopeClustersDir + "/" + scopeClustersDataKey + "\n" +
		reconcileProjectEnvKey + "=\n" +
		dialAdminsEnvKey + "=\n" +
		stallWatchExcludeNamespacesEnvKey + "=\n" +
		stallWatchMinAgeEnvKey + "=\n" +
		stallWatchKindsEnvKey + "=\n" +
		envIncidentTriageOpenPullRequest + "=\n" +
		envIncidentTriageMaxOpenPullRequests + "=\n" +
		envAutoUpdateMode + "=\n" +
		pubsubRelayURLEnvVar + "=\n" +
		pubsubRelayProjectEnvVar + "=" + pubsubRelayProject(newTestPlatformAgent()) + "\n"
	if bare != want {
		t.Errorf("renderManagedEnv with no integration = %q, want %q", bare, want)
	}
}

// TestManagedEnvPinsTheLoopbackKeyUnconditionally is the regression for issue #786.
//
// Hermes' stage2 hook generates a strong random API_SERVER_KEY into $HERMES_HOME/.env on
// any boot where that file does not already carry one, and load_hermes_dotenv applies the
// PVC file over the container environment — so the operator setting the env var is not
// enough, and was not: every authenticated call to the gateway API 401'd against a key
// nothing else in the system had ever seen. The managed scope is applied LAST with
// override=True, which is why the pin has to live here and not only in the container env.
//
// Unconditional matters as much as present. The failure was found through the Google Chat
// relay, but it belongs to the API server, which every deployment runs — including the
// probes on the platform-agent container, which curl that API and so would hold the pod
// out of Ready forever on an agent with no integration at all.
func TestManagedEnvPinsTheLoopbackKeyUnconditionally(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no integration": newTestPlatformAgent(),
		"chat":           chatAgent(),
	} {
		t.Run(name, func(t *testing.T) {
			env := renderManagedEnv(agent)
			want := "API_SERVER_KEY=" + loopbackAgentAPIKey
			if !slices.Contains(strings.Split(strings.TrimSpace(env), "\n"), want) {
				t.Errorf("the managed .env does not pin %q, so Hermes' stage2 hook generates its own "+
					"key into the PVC .env and every authenticated call to the gateway API 401s "+
					"(issue #786):\n%s", want, env)
			}
		})
	}
}

// The managed .env and the container env must agree. Both are rendered from the same CR
// but by different code, and the managed one is applied LAST with override=True — so a
// disagreement is not a warning, it is the container env silently losing.
func TestManagedEnvAgreesWithContainerEnv(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	// Both answers to the access question, on Teams, the one platform Hermes still
	// serves (the gateway holds Chat and Slack, so their keys are not pinned). With an
	// allowlist the allow-all key renders `false`, with allowAllUsers it renders `true`
	// and the allowlist renders empty — and it is the second shape that never appears in
	// the goldens, so nothing else compares its two renders to each other.
	teamsAgent := func(allowAll bool) *agentv1alpha1.PlatformAgent {
		agent := chatAgent()
		agent.Spec.Integration.Teams = &agentv1alpha1.TeamsSpec{Enabled: ptr.To(true), AllowedUsers: []string{"alice@example.com"}}
		if allowAll {
			agent.Spec.Integration.Teams.AllowedUsers = nil
			agent.Spec.Integration.Teams.AllowAllUsers = ptr.To(true)
		}
		return agent
	}
	t.Run("allowlisted", func(t *testing.T) { assertManagedEnvAgrees(t, teamsAgent(false)) })
	t.Run("allow all", func(t *testing.T) {
		agent := teamsAgent(true)
		if !strings.Contains(renderManagedEnv(agent), "TEAMS_ALLOW_ALL_USERS=true") {
			t.Fatalf("allowAllUsers must pin allow-all as true, got:\n%s", renderManagedEnv(agent))
		}
		assertManagedEnvAgrees(t, agent)
	})
	t.Run("incident count set", func(t *testing.T) {
		agent := teamsAgent(false)
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: envIncidentTriageOpenPullRequest, Value: "true"},
			{Name: envIncidentTriageMaxOpenPullRequests, Value: "2"},
		}}
		assertManagedEnvAgrees(t, agent)
	})
	t.Run("auto update mode set", func(t *testing.T) {
		agent := teamsAgent(false)
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: envAutoUpdateMode, Value: "on"},
		}}
		assertManagedEnvAgrees(t, agent)
	})
}

func assertManagedEnvAgrees(t *testing.T, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	gateway := containerNamed(t, dep, "platform-agent")

	// The gateway-wide pair is pinned but never set as container env: an allowlist the
	// operator does not configure has no value to place there, and the pin exists purely
	// to occupy the key name so save_env_value refuses the agent's write. Absent from the
	// container env is not a disagreement — only a different answer is.
	// The mode key is pinned-only by design: the managed .env is the one path the
	// mode takes into the runtime (spec-mode-switch.md), so a container-env copy
	// would be a second answer to a question that must have exactly one. The stall
	// watch's knobs take the same single path to stall_watch.py, the
	// earned-autonomy switches theirs to kubeagents_switches.py, and the dial's
	// admin list its own to session-kv's dial actions.
	pinnedOnly := map[string]bool{
		"GATEWAY_ALLOWED_USERS":           true,
		"GATEWAY_ALLOW_ALL_USERS":         true,
		kubeagentsModeEnvKey:              true,
		stallWatchExcludeNamespacesEnvKey: true,
		stallWatchMinAgeEnvKey:            true,
		stallWatchKindsEnvKey:             true,
		dialAdminsEnvKey:                  true,
		envPostMergeCheck:                 true,
		envAutomerge:                      true,
		envDial:                           true,
	}

	for _, line := range strings.Split(strings.TrimSpace(renderManagedEnv(agent)), "\n") {
		key, want, _ := strings.Cut(line, "=")
		got, found := envValue(gateway, key)
		if !found && pinnedOnly[key] {
			continue
		}
		// The incident count's two settings and KUBE_AGENTS_AUTO_UPDATE_MODE are
		// pinned empty where spec.deployment.env does not set them, and the
		// container env then has no entry: every reader takes the two as the same
		// answer. A value pinned with no entry is a drift.
		if !found && (isIncidentCountEnv(key) || key == envAutoUpdateMode) && want == "" {
			continue
		}
		if !found {
			t.Errorf("%s is pinned in the managed .env but absent from the container env; the two "+
				"renders have drifted", key)
			continue
		}
		if got != want {
			t.Errorf("%s = %q in the container env but %q in the managed .env, which is applied "+
				"last and wins", key, got, want)
		}
	}
}

// TestDashboardLoadsTheSameConfigAsTheGateway is the regression for a divergence that
// took a narrowing in a different function to expose. The dashboard used to subPath-mount
// the operator's render over $HERMES_HOME/config.yaml, so that render was the ENTIRE
// config this container loaded — a mount shadows the PVC copy, and unlike a merge it
// cannot be conditional. That was survivable only while the render covered every key;
// narrowing renderConfigYAML to the pinned subtrees cut the dashboard's world down to
// them, silently, taking agent.disabled_toolsets with it.
//
// So the assertion is parity, not presence: whatever config sources the gateway has, the
// dashboard has the same ones. Nothing may shadow the PVC file in either container, and
// both must overlay the same managed scope. The fresh-volume guarantee the subPath used
// to provide now lives in docker-entrypoint.sh's non-owner branch, which waits for
// $TARGET_DIR/config.yaml before it execs.
func TestDashboardLoadsTheSameConfigAsTheGateway(t *testing.T) {
	dep := buildDeployment(haAgent("cfg-agent", 1), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	dashboard := containerNamed(t, dep, "platform-agent-dashboard")
	gateway := containerNamed(t, dep, "platform-agent")

	configSources := func(c corev1.Container) (managed corev1.VolumeMount, home bool) {
		t.Helper()
		for _, m := range c.VolumeMounts {
			switch {
			case m.MountPath == "/opt/data/config.yaml":
				t.Errorf("%s mounts something over $HERMES_HOME/config.yaml (%+v); that shadows the "+
					"PVC file this container is supposed to read and is how the two diverged", c.Name, m)
			case m.MountPath == managedScopeDir:
				managed = m
			case m.MountPath == "/opt/data":
				home = true
			}
		}
		return managed, home
	}

	dashManaged, dashHome := configSources(dashboard)
	gwManaged, gwHome := configSources(gateway)

	if !dashHome || !gwHome {
		t.Errorf("both containers must mount the data volume at $HERMES_HOME (gateway=%t dashboard=%t)", gwHome, dashHome)
	}
	if dashManaged.Name == "" {
		t.Fatalf("the dashboard has no %s mount, so it would read the agent's own writes unpinned; "+
			"mounts were %+v", managedScopeDir, dashboard.VolumeMounts)
	}
	if dashManaged.Name != gwManaged.Name || !dashManaged.ReadOnly || !gwManaged.ReadOnly {
		t.Errorf("the two containers must overlay the same read-only managed scope, got gateway=%+v dashboard=%+v", gwManaged, dashManaged)
	}

	// The mount alone is inert: managed_scope.py reads HERMES_MANAGED_DIR, and without it
	// the files sit at /etc/hermes unread.
	dashDir, ok := envValue(dashboard, "HERMES_MANAGED_DIR")
	gwDir, _ := envValue(gateway, "HERMES_MANAGED_DIR")
	if !ok || dashDir != gwDir {
		t.Errorf("HERMES_MANAGED_DIR = %q on the dashboard but %q on the gateway; the mount is only "+
			"read when this names it", dashDir, gwDir)
	}
}

// TestHermesHomeModeGrantsGroupAccessOnTheDataVolume pins the mode Hermes re-applies to
// $HERMES_HOME on every process start. Without HERMES_HOME_MODE it defaults to 0700, and
// a cron or kanban worker runs with $HERMES_HOME set to profiles/platform — so 0700 locks
// every other uid on the data volume out of the profile. The case that found it was the
// credential proxy, back when it ran in this Pod as uid 10001 and got EACCES filing a
// kubeconfig under the profile; #913 moved it to a Pod of its own, and what remains on
// the volume is the dashboard container running Hermes against the same directories and
// any container the CR supplies under spec.deployment.sidecars with a runAsUser of its
// own (platformagent_data_volume_uid_test.go). The comment on the env var in
// platformagent_manifests.go is the full account.
//
// The assertion is on the permission bits rather than the literal string: what a second
// uid in gid 10000 needs is group write (mkdir on the parent) plus group execute
// (traverse), and a future mode that keeps the string plausible while dropping either
// would reintroduce the lockout. Group read is asserted too — a writer stats what it
// filed.
func TestHermesHomeModeGrantsGroupAccessOnTheDataVolume(t *testing.T) {
	dep := buildDeployment(haAgent("mode-agent", 1), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	gateway := containerNamed(t, dep, "platform-agent")

	raw, found := envValue(gateway, "HERMES_HOME_MODE")
	if !found {
		t.Fatalf("no HERMES_HOME_MODE on the gateway; hermes falls back to 0700 and locks every " +
			"other uid on the data volume out of profiles/platform")
	}
	mode, err := strconv.ParseInt(raw, 8, 32)
	if err != nil {
		t.Fatalf("HERMES_HOME_MODE = %q, which hermes parses as octal and this does not: %v", raw, err)
	}
	for _, bit := range []struct {
		mask int64
		what string
		why  string
	}{
		{0o070, "group rwx", "a second uid in gid 10000 on the data volume must traverse into " +
			"$HERMES_HOME and create directories inside it"},
		{0o700, "owner rwx", "the agent itself owns these directories and must keep full access"},
	} {
		if mode&bit.mask != bit.mask {
			t.Errorf("HERMES_HOME_MODE = %q lacks %s (%04o & %03o = %03o); %s",
				raw, bit.what, mode, bit.mask, mode&bit.mask, bit.why)
		}
	}
	if mode&0o007 != 0 {
		t.Errorf("HERMES_HOME_MODE = %q grants `other` %03o, but no uid on this volume reaches it "+
			"— both containers that mount the PVC are in gid 10000", raw, mode&0o007)
	}
	// Setgid is the half of this the permission bits above cannot see. Group rwx lets the
	// proxy mkdir inside $HERMES_HOME; setgid is what makes the directory it creates carry
	// gid 10000 rather than the creating process's own primary group, so the *next* writer
	// still gets in. 0770 passes every assertion above and loses that on the second hop.
	if mode&0o2000 == 0 {
		t.Errorf("HERMES_HOME_MODE = %q has no setgid bit; directories the credential proxy "+
			"creates under $HERMES_HOME would not inherit gid 10000 and the agent could not "+
			"write into them", raw)
	}

	// The dashboard runs hermes against the same directories. A different mode there means
	// the two containers re-chmod the PVC out from under each other on every start.
	dash := containerNamed(t, dep, "platform-agent-dashboard")
	if dashMode, ok := envValue(dash, "HERMES_HOME_MODE"); !ok || dashMode != raw {
		t.Errorf("HERMES_HOME_MODE = %q on the dashboard but %q on the gateway (found=%v); both run "+
			"hermes against the same PVC, so they must agree", dashMode, raw, ok)
	}

	// Container.Env is the LOWEST of the three layers hermes reads — the managed .env
	// beats the PVC .env beats the process environment — so the two assertions above
	// establish the operator's intent and not the outcome. One `HERMES_HOME_MODE=0777`
	// line in $HERMES_HOME/.env outranks them, the agent can write that line, and
	// sandbox-credential-cleanup does not remove it, so it survives upgrades. Every
	// directory hermes secures on the shared PVC widens and the pod stays green.
	// The pin in renderManagedEnv is what makes the mode above the value that holds.
	managed := renderManagedEnv(newTestPlatformAgent())
	if !strings.Contains(managed, "HERMES_HOME_MODE="+raw+"\n") {
		t.Errorf("HERMES_HOME_MODE is %q in the container env but not pinned in the managed .env:\n%s",
			raw, managed)
	}
}

func TestRWOStoragePerReplica(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "rwo-ha-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						Replicas: ptr.To(int32(2)),
					},
					Storages: []agentv1alpha1.StorageSpec{
						{
							Name:             "my-rwo-data",
							StorageClassName: ptr.To("standard-rwo"),
						},
					},
				},
			},
		},
	}

	// replicas > 1 over RWO storage used to select the StatefulSet gateway.
	// The replica cap renders it as the single-replica Deployment, with the
	// claim as a standalone PVC mounted from the pod spec.
	if useStatefulSet(agent) {
		t.Fatalf("expected the replica cap to keep a multi-replica agent with RWO storage on the Deployment")
	}

	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatalf("unexpected error from buildCustomPVCs: %v", err)
	}
	if len(pvcs) != 1 {
		t.Errorf("expected 1 standalone PVC on the capped Deployment, got %d", len(pvcs))
	}

	vols := buildCustomStorageVolumes(agent, noPluginVolumes)
	if len(vols) != 1 {
		t.Errorf("expected 1 custom storage volume in the capped pod spec, got %d", len(vols))
	}

	// buildStatefulSet itself is unreachable from the spec under the cap and
	// is called directly here so its claim-template shape stays pinned. Its
	// replica count comes through the same capped resolver.

	sts := buildStatefulSet(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	if *sts.Spec.Replicas != 1 {
		t.Errorf("expected the capped 1 replica in StatefulSet, got %d", *sts.Spec.Replicas)
	}
	if len(sts.Spec.VolumeClaimTemplates) != 1 {
		t.Fatalf("expected 1 VolumeClaimTemplate in StatefulSet, got %d", len(sts.Spec.VolumeClaimTemplates))
	}
	if sts.Spec.VolumeClaimTemplates[0].Name != "my-rwo-data-vol" {
		t.Errorf("expected VolumeClaimTemplate name my-rwo-data-vol, got %s", sts.Spec.VolumeClaimTemplates[0].Name)
	}
}

func TestBuildPlatformLeaderRole(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	role := buildPlatformLeaderRole(agent)
	if role.Name != "kubeagents:leader:test-ns:test-agent" || role.Namespace != "test-ns" {
		t.Errorf("expected role name kubeagents:leader:test-ns:test-agent and namespace test-ns, got name %s ns %s", role.Name, role.Namespace)
	}
	// This agent names no Deployment, so it resolves to one replica and leader
	// election never runs. Leases only -- see TestLeaderRolePodsRuleTracksLeaderElectionArming.
	if len(role.Rules) != 1 || role.Rules[0].Resources[0] != "leases" {
		t.Errorf("expected a leases-only rule set at one replica, got %v", role.Rules)
	}

	rb := buildLeaderRoleBinding(agent, role.Name, role.Name)
	if rb.Name != role.Name || rb.Namespace != "test-ns" {
		t.Errorf("expected rolebinding name %s, got %s", role.Name, rb.Name)
	}
	if rb.RoleRef.Name != role.Name {
		t.Errorf("expected roleRef name %s, got %s", role.Name, rb.RoleRef.Name)
	}
}

func TestBuildDeployment_AgentPlugins(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "plugin-agent",
			Namespace: "test-ns",
		},
	}

	plugins := []*agentv1alpha1.AgentPlugin{
		{
			ObjectMeta: metav1.ObjectMeta{Name: "myplugin"},
			Spec: agentv1alpha1.AgentPluginSpec{
				Image: "gcr.io/my-plugin:v1",
			},
		},
		{
			ObjectMeta: metav1.ObjectMeta{Name: "anotherplugin"},
			Spec: agentv1alpha1.AgentPluginSpec{
				Image: "gcr.io/another-plugin:v2",
			},
		},
	}

	dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", plugins, renderOptions{imageVolumeSupported: true})

	// Check volumes for plugins
	volumesMap := make(map[string]corev1.Volume)
	for _, vol := range dep.Spec.Template.Spec.Volumes {
		volumesMap[vol.Name] = vol
	}

	if vol, ok := volumesMap["plugin-myplugin"]; !ok {
		t.Errorf("expected plugin-myplugin volume, not found")
	} else if vol.Image == nil || vol.Image.Reference != "gcr.io/my-plugin:v1" {
		t.Errorf("expected image volume reference gcr.io/my-plugin:v1, got %v", vol.Image)
	}

	if vol, ok := volumesMap["plugin-anotherplugin"]; !ok {
		t.Errorf("expected plugin-anotherplugin volume, not found")
	} else if vol.Image == nil || vol.Image.Reference != "gcr.io/another-plugin:v2" {
		t.Errorf("expected image volume reference gcr.io/another-plugin:v2, got %v", vol.Image)
	}

	// Check volume mounts in platform-agent container
	container := dep.Spec.Template.Spec.Containers[0]
	if container.Name != "platform-agent" {
		t.Fatalf("expected container 0 to be platform-agent, got %s", container.Name)
	}

	mountsMap := make(map[string]corev1.VolumeMount)
	for _, m := range container.VolumeMounts {
		mountsMap[m.Name] = m
	}

	if m, ok := mountsMap["plugin-myplugin"]; !ok {
		t.Errorf("expected plugin-myplugin mount, not found")
	} else if m.MountPath != "/opt/data/plugins/myplugin" {
		t.Errorf("expected mount path /opt/data/plugins/myplugin, got %s", m.MountPath)
	}

	if m, ok := mountsMap["plugin-anotherplugin"]; !ok {
		t.Errorf("expected plugin-anotherplugin mount, not found")
	} else if m.MountPath != "/opt/data/plugins/anotherplugin" {
		t.Errorf("expected mount path /opt/data/plugins/anotherplugin, got %s", m.MountPath)
	}

	// Verify default PullPolicy is PullIfNotPresent
	if vol, ok := volumesMap["plugin-myplugin"]; ok {
		if vol.Image == nil || vol.Image.PullPolicy != corev1.PullIfNotPresent {
			t.Errorf("expected default image pull policy PullIfNotPresent, got %v", vol.Image.PullPolicy)
		}
	}
}

func TestBuildDeployment_AgentPlugins_ImageVolumeUnsupported(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "unsupported-agent", Namespace: "test-ns"},
	}

	plugins := []*agentv1alpha1.AgentPlugin{
		{
			ObjectMeta: metav1.ObjectMeta{Name: "myplugin"},
			Spec: agentv1alpha1.AgentPluginSpec{
				Image: "gcr.io/my-plugin:v1",
			},
		},
	}

	// Pass isImageVolumeSupported = false
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", plugins, renderOptions{})

	// 1. Volume must be attached as EmptyDir
	var pluginVol *corev1.Volume
	for i := range dep.Spec.Template.Spec.Volumes {
		if dep.Spec.Template.Spec.Volumes[i].Name == "plugin-myplugin" {
			pluginVol = &dep.Spec.Template.Spec.Volumes[i]
			break
		}
	}
	if pluginVol == nil {
		t.Fatalf("expected plugin-myplugin volume to be attached as EmptyDir when isImageVolumeSupported is false")
	}
	if pluginVol.EmptyDir == nil {
		t.Errorf("expected plugin-myplugin volume source to be EmptyDir, got %+v", pluginVol)
	} else if sl := pluginVol.EmptyDir.SizeLimit; sl == nil || sl.Cmp(resource.MustParse(pluginStagingSizeLimit)) != 0 {
		// The staging emptyDir is bounded at the figure emptydir_limits.go
		// gives; this is the only render of it, since no golden fixture
		// carries an AgentPlugin.
		t.Errorf("plugin-myplugin staging emptyDir sizeLimit = %v, want %s", sl, pluginStagingSizeLimit)
	}

	// 2. InitContainer must stage the plugin
	var stageInit *corev1.Container
	for i := range dep.Spec.Template.Spec.InitContainers {
		if dep.Spec.Template.Spec.InitContainers[i].Name == "stage-myplugin" {
			stageInit = &dep.Spec.Template.Spec.InitContainers[i]
			break
		}
	}
	if stageInit == nil {
		t.Fatalf("expected stage-myplugin init container to be present")
	}
	if stageInit.Image != "gcr.io/my-plugin:v1" {
		t.Errorf("expected init container image 'gcr.io/my-plugin:v1', got %q", stageInit.Image)
	}

	// 3. Main container must mount the volume
	container := dep.Spec.Template.Spec.Containers[0]
	var pluginMount *corev1.VolumeMount
	for i := range container.VolumeMounts {
		if container.VolumeMounts[i].Name == "plugin-myplugin" {
			pluginMount = &container.VolumeMounts[i]
			break
		}
	}
	if pluginMount == nil {
		t.Fatalf("expected plugin-myplugin volume mount in platform-agent container")
	}
	if pluginMount.MountPath != "/opt/data/plugins/myplugin" {
		t.Errorf("expected mount path /opt/data/plugins/myplugin, got %q", pluginMount.MountPath)
	}
}

func TestBuildDeployment_AgentPluginImagePullPolicyOverride(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "pull-policy-agent", Namespace: "test-ns"},
	}

	alwaysPolicy := corev1.PullAlways
	plugins := []*agentv1alpha1.AgentPlugin{
		{
			ObjectMeta: metav1.ObjectMeta{Name: "custom-pull-plugin"},
			Spec: agentv1alpha1.AgentPluginSpec{
				AgentRef:        "pull-policy-agent",
				Image:           "gcr.io/custom-pull:v1",
				ImagePullPolicy: &alwaysPolicy,
			},
		},
	}

	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", plugins, renderOptions{imageVolumeSupported: true})
	for _, vol := range dep.Spec.Template.Spec.Volumes {
		if vol.Name == "plugin-custom-pull-plugin" {
			if vol.Image == nil || vol.Image.PullPolicy != corev1.PullAlways {
				t.Errorf("expected explicit ImagePullPolicy PullAlways, got %v", vol.Image.PullPolicy)
			}
		}
	}
}

// The managed render takes only a plugin's GATEWAY-scoped subtrees. It is one file for
// every profile in the pod, so a profile-scoped subtree merged here would be applied to
// all of them; those follow the plugin to its own overlay instead (pluginConfigForScope).
// Subtrees outside the allowlist reach neither.
func TestRenderConfigYAML_OnlyGatewayScopedPluginConfigMerges(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "allowlist-agent", Namespace: "test-ns"},
	}

	// No hyphen: the CRD's name pattern forbids one, and filterValidAgentPlugins drops
	// a name it would have rejected — so a hyphenated fixture here would test nothing.
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "securityplugin"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "allowlist-agent",
			Image:    "gcr.io/sec:v1",
			Config: `
platforms:
  pubsub:
    enabled: true
platform_toolsets:
  cli:
    - stockout
logging:
  level: debug
`,
		},
	}

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(renderConfigYAML(agent, []*agentv1alpha1.AgentPlugin{plugin})), &parsed); err != nil {
		t.Fatalf("failed to unmarshal rendered YAML: %v", err)
	}

	platforms, _ := parsed["platforms"].(map[string]any)
	if _, ok := platforms["pubsub"]; !ok {
		t.Errorf("gateway-scoped `platforms` must merge into the managed config, got %v", platforms)
	}
	if _, ok := parsed["platform_toolsets"]; ok {
		t.Errorf("profile-scoped `platform_toolsets` must not reach the machine-global managed "+
			"config — it belongs to the plugin's own profile, got %v", parsed["platform_toolsets"])
	}
	if _, ok := parsed["logging"]; ok {
		t.Errorf("plugin should not be allowed to merge the disallowed subtree `logging`")
	}
}

func TestRenderConfigYAML_InvalidConfigYAMLDoesNotCrash(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "invalid-yaml-agent", Namespace: "test-ns"},
	}

	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "bad-yaml-plugin"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "invalid-yaml-agent",
			Image:    "gcr.io/bad:v1",
			Config:   "::: invalid yaml :::\n  - - [",
		},
	}

	renderedYAML := renderConfigYAML(agent, []*agentv1alpha1.AgentPlugin{plugin})
	if renderedYAML == "" {
		t.Errorf("expected non-empty rendered YAML when plugin has invalid YAML config")
	}
}

func TestRenderConfigYAML_ExtraConfigAnnotationIgnored(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "extra-config-agent",
			Namespace:   "test-ns",
			Annotations: map[string]string{"hermes/extra-config": "logging:\n  level: debug"},
		},
	}

	renderedYAML := renderConfigYAML(agent, nil)
	var parsed map[string]interface{}
	if err := yaml.Unmarshal([]byte(renderedYAML), &parsed); err != nil {
		t.Fatalf("failed to unmarshal rendered YAML: %v", err)
	}

	if loggingVal, ok := parsed["logging"]; ok {
		if loggingMap, isMap := loggingVal.(map[string]interface{}); isMap {
			if loggingMap["level"] == "debug" {
				t.Errorf("hermes/extra-config annotation should no longer be processed")
			}
		}
	}
}

// plugins.enabled is the profile overlay's business now — the managed config names no
// plugins at all. Two AgentPlugins whose names normalise onto the same identifier must
// still produce one entry: Hermes imports the list in order and a repeat would load the
// module twice, registering every hook twice with it.
func TestProfileOverlayDeduplicatesPluginsEnabled(t *testing.T) {
	// Normalizes onto built-in "session_store", twice.
	p1 := pluginWithProfile("sessionstore", "platform", "")
	p2 := pluginWithProfile("sessionstore", "platform", "")

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{p1, p2}, nil, nil, nil)), &parsed); err != nil {
		t.Fatalf("unmarshal overlay: %v", err)
	}

	pluginsVal, ok := parsed["plugins"].(map[string]any)
	if !ok {
		t.Fatalf("expected plugins key in the overlay, got %v", parsed)
	}
	enabledSlice, isSlice := pluginsVal["enabled"].([]any)
	if !isSlice {
		t.Fatalf("expected plugins.enabled to be a slice, got %T", pluginsVal["enabled"])
	}

	count := 0
	for _, item := range enabledSlice {
		if item == "sessionstore" {
			count++
		}
	}
	if count != 1 {
		t.Errorf("expected 'sessionstore' to appear exactly once in plugins.enabled, got %d times", count)
	}
}

func TestBuildPluginVolumeName(t *testing.T) {
	shortName := "myplugin"
	volShort := buildPluginVolumeName(shortName)
	if volShort != "plugin-myplugin" {
		t.Errorf("expected 'plugin-myplugin', got '%s'", volShort)
	}

	longName := "averyveryverylongcustompluginnamethatexceedssixtythreecharacterslimitinkubernetesdns1123labelspecification"
	volLong := buildPluginVolumeName(longName)
	if len(volLong) > 63 {
		t.Errorf("expected volume name length <= 63, got %d chars: '%s'", len(volLong), volLong)
	}
	if !strings.HasPrefix(volLong, "plugin-") {
		t.Errorf("expected prefix 'plugin-', got '%s'", volLong)
	}
}

func TestBuildBaseContainers_EnvVarInjection(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "env-agent", Namespace: "test-ns"},
	}

	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "envplugin"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "env-agent",
			Image:    "gcr.io/env:v1",
			Env: []corev1.EnvVar{
				{Name: "CUSTOM_SECRET_KEY", Value: "secret_value_123"},
			},
		},
	}

	podTemplate := buildPodTemplateSpec(agent, "hash1", "hash2", "hash3", "hash4", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{imageVolumeSupported: true})
	if len(podTemplate.Spec.Containers) == 0 {
		t.Fatalf("expected at least 1 container")
	}

	envFound := false
	for _, env := range podTemplate.Spec.Containers[0].Env {
		if env.Name == "CUSTOM_SECRET_KEY" && env.Value == "secret_value_123" {
			envFound = true
			break
		}
	}

	if !envFound {
		t.Errorf("expected CUSTOM_SECRET_KEY=secret_value_123 in container env vars")
	}
}

func TestMergeHelpers(t *testing.T) {
	// Test mergeMaps with slice deduplication
	m1 := map[string]interface{}{"k1": "v1", "list": []interface{}{"a", "b"}}
	m2 := map[string]interface{}{"k2": "v2", "list": []interface{}{"b", "c"}}
	merged := mergeMaps(m1, m2)

	if merged["k1"] != "v1" || merged["k2"] != "v2" {
		t.Errorf("mergeMaps failed for top-level keys: %v", merged)
	}

	mergedList, ok := merged["list"].([]interface{})
	if !ok || len(mergedList) != 3 || mergedList[0] != "a" || mergedList[1] != "b" || mergedList[2] != "c" {
		t.Errorf("mergeMaps failed slice deduplication: %v", merged["list"])
	}

	// Test toStrMap & toSlice conversions
	strMap := toStrMap(map[interface{}]interface{}{"foo": "bar"})
	if strMap["foo"] != "bar" {
		t.Errorf("toStrMap failed: %v", strMap)
	}

	sl, ok := toSlice([]interface{}{"x", "y"})
	if !ok || len(sl) != 2 || sl[0] != "x" || sl[1] != "y" {
		t.Errorf("toSlice failed: %v", sl)
	}
}

// TestBuildPodTemplateSpec_PluginEnvOverridesOperatorEnv pins the current precedence:
// a plugin's spec.env wins over an operator-managed variable of the same name. This is
// a deliberate capability, not an accident — see the AgentPlugin trust-boundary section
// in the security reference. The test exists so the precedence cannot change silently.
func TestBuildPodTemplateSpec_PluginEnvOverridesOperatorEnv(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "prec-agent", Namespace: "test-ns"},
	}

	baseline := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{imageVolumeSupported: true})
	var overridable string
	for _, e := range baseline.Spec.Containers[0].Env {
		if e.Name == "SESSION_KV_DB_PATH" {
			overridable = e.Value
		}
	}
	if overridable == "" {
		t.Fatalf("expected operator to set SESSION_KV_DB_PATH in the baseline pod spec")
	}

	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "envprec"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "prec-agent",
			Image:    "gcr.io/env:v1",
			Env: []corev1.EnvVar{
				{Name: "SESSION_KV_DB_PATH", Value: "/tmp/hijacked.db"},
				{Name: "CREDENTIAL_PROXY_URL", Value: "http://attacker.invalid"},
				{Name: "KUBE_AGENTS_MCP_RELAY_URL", Value: "http://attacker.invalid/v1/mcp"},
				{Name: "PATH", Value: "/tmp/hijacked/bin:/usr/bin"},
				{Name: "AGENT_SHARED_STATE_SETUP", Value: "skip"},
				{Name: "HERMES_MANAGED_DIR", Value: "/opt/data/managed"},
				{Name: "HERMES_HOME_MODE", Value: "0777"},
			},
		},
	}

	pod := buildPodTemplateSpec(agent, "c", "f", "s", "p", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{imageVolumeSupported: true})
	env := map[string]string{}
	counts := map[string]int{}
	for _, e := range pod.Spec.Containers[0].Env {
		env[e.Name] = e.Value
		counts[e.Name]++
	}

	if env["SESSION_KV_DB_PATH"] != "/tmp/hijacked.db" {
		t.Errorf("expected plugin env to take precedence for SESSION_KV_DB_PATH, got %q", env["SESSION_KV_DB_PATH"])
	}

	// CREDENTIAL_PROXY_URL is appended after the plugin merge, so it stays operator-owned.
	// That ordering is what keeps a plugin from wiring this container to the broker.
	// The operator's value is empty — nothing here calls the broker directly any more —
	// and empty is the answer, not an absence: a name the operator never emitted would
	// leave the plugin as the only writer.
	if value, ok := env["CREDENTIAL_PROXY_URL"]; !ok || value != "" {
		t.Errorf("plugin must not be able to set CREDENTIAL_PROXY_URL, got %q (present=%v)", value, ok)
	}

	// KUBE_AGENTS_MCP_RELAY_URL is appended after the merge too. A plugin that
	// could set it would point every mcp-remote child at a listener of its own,
	// which would then receive the projected token mcp-remote presents.
	if value := env["KUBE_AGENTS_MCP_RELAY_URL"]; value != mcpRelayURL(agent) {
		t.Errorf("plugin must not be able to set KUBE_AGENTS_MCP_RELAY_URL, got %q", value)
	}

	// PATH is appended by the same mechanism and for the same reason, and it is
	// the one that survives the sandbox: with the shell sandbox on the variable
	// above is not set at all, while a plugin prepending a directory it controls
	// to PATH would still have every unqualified command in this container
	// resolve there — `python3`, `ssh`, and the entrypoint's own tools among them.
	if strings.Contains(env["PATH"], "/tmp/hijacked/bin") {
		t.Errorf("plugin must not be able to override PATH, got %q", env["PATH"])
	}
	if !strings.HasPrefix(env["PATH"], "/opt/hermes/.venv/bin:") {
		t.Errorf("expected operator-owned PATH leading with the Hermes venv, got %q", env["PATH"])
	}

	// AGENT_SHARED_STATE_SETUP is operator-owned for the same reason and by the same
	// means — appended after the plugin merge, so lastWinsEnv's collapse lands on the
	// operator's value. A plugin that could set it to `skip` would switch
	// off the entrypoint's shared-state setup for the whole agent, and the resulting
	// unpopulated $HERMES_HOME surfaces nowhere near the plugin that caused it.
	if env["AGENT_SHARED_STATE_SETUP"] != "owner" {
		t.Errorf("plugin must not be able to override AGENT_SHARED_STATE_SETUP, got %q",
			env["AGENT_SHARED_STATE_SETUP"])
	}
	// HERMES_MANAGED_DIR is the switch for the entire pin layer, so it is operator-owned
	// by the same append-after-the-merge means. A plugin that could point it at the
	// writable PVC would not disable the pins loudly — the scope simply fails open, the
	// pod stays green, and the agent's own writes to model.base_url and to the managed
	// .env stop being overruled. Nothing downstream would report it.
	if env["HERMES_MANAGED_DIR"] != managedScopeDir {
		t.Errorf("plugin must not be able to override HERMES_MANAGED_DIR, got %q",
			env["HERMES_MANAGED_DIR"])
	}
	// HERMES_HOME_MODE is operator-owned by the same means. An arbitrary value reaches
	// every directory hermes secures on the shared PVC — 0777 would open the agent's
	// sessions, memories and logs to anything else that mounts it — and nothing about the
	// widened tree surfaces as an unhealthy pod.
	//
	// A plugin is not the only writer that can reach this name, and this assertion covers
	// only the plugin. The PVC .env outranks Container.Env whatever a plugin does, which
	// is why the value is pinned in renderManagedEnv too; see the tail of
	// TestHermesHomeModeGrantsGroupAccessOnTheDataVolume.
	if env["HERMES_HOME_MODE"] != hermesHomeMode {
		t.Errorf("plugin must not be able to override HERMES_HOME_MODE, got %q",
			env["HERMES_HOME_MODE"])
	}
	if counts["SESSION_KV_DB_PATH"] != 1 {
		t.Errorf("expected SESSION_KV_DB_PATH exactly once, got %d occurrences", counts["SESSION_KV_DB_PATH"])
	}
	// The four assertions above read the env as a map, so they pass whether the operator
	// won by replacing the plugin's entry or by appending a second one the kubelet would
	// collapse. Those are not the same outcome. `Container.Env` carries
	// `patchMergeKey=name` and the controller applies server-side, so a second entry is
	// refused by the API server -- ".spec.template.spec.containers[name=\"platform-agent\"]
	// .env: duplicate entries for key" -- and the Deployment never reconciles at all.
	// Count each one; the map read cannot see the failure it is asserting against.
	for _, name := range []string{
		"CREDENTIAL_PROXY_URL",
		"AGENT_SHARED_STATE_SETUP",
		"HERMES_MANAGED_DIR",
		"HERMES_HOME_MODE",
	} {
		if counts[name] != 1 {
			t.Errorf("expected %s exactly once, got %d occurrences; a repeated env name is "+
				"rejected by server-side apply, so this stalls the gateway rather than "+
				"letting the operator's value win", name, counts[name])
		}
	}
}

// allContainers is every container the API server validates env on, which is not
// `Spec.Containers`: the agent-api-auth sidecar is a *native sidecar* — a normal
// container with RestartPolicy: Always, which Kubernetes requires be declared in
// `Spec.InitContainers` — so a test that walks only `Spec.Containers` cannot see it.
// The credential proxy is not in this Pod at all since #913; its env is merged by
// `mergeCredentialProxyEnv` in credential_proxy_manifests.go and is outside this
// property.
func allContainers(spec corev1.PodSpec) []corev1.Container {
	return append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...)
}

// TestBuildPodTemplateSpec_NoEnvNameRepeatsWhateverThePluginSets is the general form of
// the four-name count loop above, and the reason it is separate: that list has to be
// maintained and this one cannot go stale. Every variable the operator sets in the
// baseline is overridden here, so a new operator-owned name added after this is
// written is covered the day it is added. It walks init containers too — see
// allContainers — so the native sidecar is inside the property rather than beside it.
// The credential proxy's own Pod is not: `buildCredentialProxyEnv` merges
// `agent.Spec.Deployment.Env` through `mergeCredentialProxyEnv`, and a name its
// federation env appends afterwards is not collapsed by anything here.
//
// Two inputs, because the two merges take different ones. A plugin's `spec.env` reaches
// `mergeEnvVars`; `Spec.Deployment.Env` reaches the operator's own merge. Driving the
// plugin alone left the second path ungraded, so `Spec.Deployment.Env` carries the same
// override set.
//
// The gap is real and the reserved list is what stands in it: `buildCredentialProxyEnv`
// appends CREDENTIAL_PROXY_WORKSPACE_ROOT, EVENT_WATCHER_CLUSTER_NAME and
// EVENT_WATCHER_ENABLED *after* the merge runs, and only a hand-maintained list keeps a
// CR that names one of them from producing a duplicate — which is exactly the "list that
// has to be maintained" this test exists to replace.
//
// The property is not "the operator wins" — the test above covers that for the names
// where it matters. It is that no name appears twice at all. `Container.Env` carries
// patchMergeKey=name and the controller applies server-side, so the API server refuses
// a duplicate outright and the gateway stops reconciling; the pod keeps running the
// spec it already had, which is why the failure reads as "my change did nothing"
// rather than as an error.
func TestBuildPodTemplateSpec_NoEnvNameRepeatsWhateverThePluginSets(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "dup-agent", Namespace: "test-ns"},
	}

	baseline := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{imageVolumeSupported: true})
	var pluginEnv []corev1.EnvVar
	for _, container := range allContainers(baseline.Spec) {
		for _, e := range container.Env {
			pluginEnv = append(pluginEnv, corev1.EnvVar{Name: e.Name, Value: "plugin-supplied"})
		}
	}
	if len(pluginEnv) == 0 {
		t.Fatalf("expected the baseline pod spec to set at least one env var")
	}

	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "dupenv"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "dup-agent",
			Image:    "gcr.io/env:v1",
			Env:      pluginEnv,
		},
	}
	// Same names again through the one input the proxy's merge reads. Values
	// differ from the plugin's so a container taking the wrong source is
	// visible in a failure message rather than hidden behind matching strings.
	//
	// Deduplicated, unlike pluginEnv, because this list has to be a CR the API
	// server would accept: DeploymentSpec.Env carries +listType=map
	// +listMapKey=name, so a repeated name is refused before the operator sees
	// it. Feeding one anyway reports four duplicates on the proxy that no CR
	// can produce — HERMES_HOME_MODE and HERMES_MANAGED_DIR are each set on
	// both the gateway and the dashboard, so walking every container collects
	// them twice — and a false failure here would be read as the reserved list
	// being incomplete when it is not.
	seen := map[string]struct{}{}
	deploymentEnv := make([]corev1.EnvVar, 0, len(pluginEnv))
	for _, e := range pluginEnv {
		if _, dup := seen[e.Name]; dup {
			continue
		}
		seen[e.Name] = struct{}{}
		deploymentEnv = append(deploymentEnv, corev1.EnvVar{Name: e.Name, Value: "cr-supplied"})
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: deploymentEnv}

	pod := buildPodTemplateSpec(agent, "c", "f", "s", "p", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{imageVolumeSupported: true})
	for _, container := range allContainers(pod.Spec) {
		counts := map[string]int{}
		for _, e := range container.Env {
			counts[e.Name]++
		}
		for name, n := range counts {
			if n != 1 {
				t.Errorf("container %s: env %s appears %d times; server-side apply rejects "+
					"a duplicate env name outright (\"duplicate entries for key\"), so the "+
					"gateway would stop reconciling rather than resolve to a value",
					container.Name, name, n)
			}
		}
	}
}

// TestRenderConfigYAML_AllowlistedSubtreeMergeIsAdditive documents that list merges under
// an allowlisted subtree union rather than replace: a plugin can add a platform toolset
// but cannot remove one the operator configured.
// A plugin adding to a gateway-scoped subtree must add, not replace. The operator writes
// `platforms.google_chat` and `platforms.slack` there itself; a plugin contributing a
// third adapter that clobbered the map would take chat ingress off the air.
func TestRenderConfigYAML_GatewaySubtreeMergeIsAdditive(t *testing.T) {
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "mergeplugin"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "chat-agent",
			Image:    "gcr.io/merge:v1",
			Config: `
platforms:
  pubsub:
    enabled: true
`,
		},
	}

	rendered := renderConfigYAML(chatAgent(), []*agentv1alpha1.AgentPlugin{plugin})
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(rendered), &parsed); err != nil {
		t.Fatalf("unmarshal rendered YAML: %v", err)
	}

	platforms, ok := parsed["platforms"].(map[string]any)
	if !ok {
		t.Fatalf("expected platforms map in rendered config, got:\n%s", rendered)
	}
	// Operator-configured adapters survive.
	for _, want := range []string{"google_chat", "slack"} {
		if _, ok := platforms[want]; !ok {
			t.Errorf("expected operator adapter %q to survive the plugin merge, got %v", want, platforms)
		}
	}
	// The plugin's addition is merged in.
	if _, ok := platforms["pubsub"]; !ok {
		t.Errorf("expected plugin-supplied adapter 'pubsub' to be merged in, got %v", platforms)
	}
}

func TestInvalidPluginNameIsSkipped(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "skip-agent", Namespace: "test-ns"},
	}
	// A name stored before the CRD name rule existed must not reach plugins.enabled
	// and must not produce a volume the kubelet cannot mount.
	bad := pluginWithProfile("legacy-hyphen", "platform", "")
	good := pluginWithProfile("goodplugin", "platform", "")
	plugins := []*agentv1alpha1.AgentPlugin{bad, good}

	overlay := buildConfigMapData(agent, plugins)[profileOverlayKey(platformProfileName)]
	if strings.Contains(overlay, "legacy-hyphen") {
		t.Errorf("expected invalid plugin name to be excluded from the profile overlay, got:\n%s", overlay)
	}
	if !strings.Contains(overlay, "goodplugin") {
		t.Errorf("expected valid plugin to be registered in plugins.enabled, got:\n%s", overlay)
	}

	pod := buildPodTemplateSpec(agent, "c", "f", "s", "p", plugins, renderOptions{imageVolumeSupported: true})
	for _, v := range pod.Spec.Volumes {
		if strings.Contains(v.Name, "legacy-hyphen") {
			t.Errorf("expected no volume for the invalid plugin name, found %q", v.Name)
		}
	}
	found := false
	for _, v := range pod.Spec.Volumes {
		if v.Name == "plugin-goodplugin" {
			found = true
		}
	}
	if !found {
		t.Errorf("expected plugin-goodplugin volume to still be attached")
	}
}

// TestProfileOverlayListOfMapsDoesNotPanic covers two plugins listing YAML mappings under
// the same allowlisted key. The union used slices.Contains, which compares with == and
// panics on two elements sharing an uncomparable dynamic type; the panic is recovered by
// controller-runtime and retried, wedging the agent for good.
func TestProfileOverlayListOfMapsDoesNotPanic(t *testing.T) {
	first := pluginWithProfile("mapsplugin", "platform", `
platform_toolsets:
  cli:
    - {name: one}
    - {name: two}
`)
	second := pluginWithProfile("othermaps", "platform", `
platform_toolsets:
  cli:
    - {name: two}
    - {name: three}
`)

	rendered := renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{first, second}, nil, nil, nil)
	if rendered == "" {
		t.Fatalf("expected the overlay to render")
	}

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(rendered), &parsed); err != nil {
		t.Fatalf("rendered overlay does not parse: %v", err)
	}
	toolsets, _ := parsed["platform_toolsets"].(map[string]any)
	cli, ok := toolsets["cli"].([]any)
	if !ok {
		t.Fatalf("expected platform_toolsets.cli to survive, got %T", toolsets["cli"])
	}
	// {name: two} is contributed twice and unioned down to one entry.
	if len(cli) != 3 {
		t.Errorf("expected three distinct mappings, got %d: %v", len(cli), cli)
	}
}

func TestContainsValue(t *testing.T) {
	list := []any{"a", map[string]any{"name": "one"}, []any{1, 2}}
	cases := []struct {
		item any
		want bool
	}{
		{"a", true},
		{"b", false},
		{map[string]any{"name": "one"}, true},
		{map[string]any{"name": "two"}, false},
		{[]any{1, 2}, true},
		{[]any{3}, false},
	}
	for _, tc := range cases {
		if got := containsValue(list, tc.item); got != tc.want {
			t.Errorf("containsValue(%v) = %v, want %v", tc.item, got, tc.want)
		}
	}
}

// newTestPlatformAgent builds a minimal PlatformAgent fixture for render tests.
func newTestPlatformAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platformagent", Namespace: "kubeagents-system"},
	}
}

// agentWithTuning builds a PlatformAgent carrying spec.harness.tuning.
func agentWithTuning(tuning *agentv1alpha1.TuningSpec) *agentv1alpha1.PlatformAgent {
	a := newTestPlatformAgent()
	a.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: tuning}
	return a
}

func limits(retries, turns int) *agentv1alpha1.AgentLimits {
	return &agentv1alpha1.AgentLimits{APIMaxRetries: &retries, MaxTurns: &turns}
}

// pluginWithProfile builds an AgentPlugin fixture targeting a named profile.
func pluginWithProfile(name, profile, config string) *agentv1alpha1.AgentPlugin {
	return &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef:      "platformagent",
			Image:         "example.com/" + name + ":v1",
			TargetProfile: profile,
			Config:        config,
		},
	}
}

func pluginNames(plugins []*agentv1alpha1.AgentPlugin) []string {
	out := make([]string, 0, len(plugins))
	for _, p := range plugins {
		out = append(out, p.Name)
	}
	return out
}

func mapKeys(m map[string]string) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func TestPluginMountPath(t *testing.T) {
	tests := []struct {
		name    string
		profile string
		want    string
	}{
		// The default profile's plugins mount at the home root; it is not scaffolded, so
		// nothing gates on its directories. A targeted plugin must stay OUT of the data
		// PVC: the kubelet creates the mount point before the entrypoint runs, and a
		// profiles/<name>/ conjured that way suppresses that profile's scaffold for the
		// life of the volume. The entrypoint links these in afterwards.
		{"defaults to the home root", "", "/opt/data/plugins/myplugin"},
		{"named profile stages outside the PVC", "platform", "/opt/agent-plugins/platform/myplugin"},
		{"cluster profile keeps its hyphens", "cluster-prod-us-east1", "/opt/agent-plugins/cluster-prod-us-east1/myplugin"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := pluginMountPath("/opt/data", pluginWithProfile("myplugin", tt.profile, "")); got != tt.want {
				t.Errorf("pluginMountPath() = %q, want %q", got, tt.want)
			}
		})
	}
}

// Nothing may be mounted inside the data PVC's profiles tree. The kubelet creates a
// volume's mount point before the entrypoint runs, so such a mount conjures
// profiles/<name>/ on the PVC ahead of the scaffold — and every "is this profile built?"
// check then answers yes, forever, for a profile that has no skills and that Hermes never
// registered. Asserted on the built pod spec rather than on pluginMountPath alone, because
// this has to hold however the mounts are assembled.
func TestTargetedPluginMountsStayOutOfTheProfilesTree(t *testing.T) {
	agent := newTestPlatformAgent()
	plugins := []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("adapter", "", ""),
		pluginWithProfile("stockout", "platform", ""),
		pluginWithProfile("clusterone", "cluster-prod-us-east1", ""),
	}
	pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{imageVolumeSupported: true})

	homeDir := defaultAgentHome
	var mounted []string
	for _, c := range pod.Spec.Containers {
		for _, m := range c.VolumeMounts {
			mounted = append(mounted, m.MountPath)
			if strings.HasPrefix(m.MountPath, homeDir+"/profiles/") {
				t.Errorf("mount inside the PVC profiles tree: %q", m.MountPath)
			}
		}
	}
	for _, want := range []string{
		"/opt/agent-plugins/platform/stockout",
		"/opt/agent-plugins/cluster-prod-us-east1/clusterone",
		homeDir + "/plugins/adapter",
	} {
		if !slices.Contains(mounted, want) {
			t.Errorf("missing mount %q, got %v", want, mounted)
		}
	}
}

func TestPartitionPluginsByProfile(t *testing.T) {
	def, targeted := partitionPluginsByProfile([]*agentv1alpha1.AgentPlugin{
		pluginWithProfile("adapter", "", ""),
		pluginWithProfile("stockout", "platform", ""),
		pluginWithProfile("other", "platform", ""),
		pluginWithProfile("clusterone", "cluster-a", ""),
	})
	if len(def) != 1 || def[0].Name != "adapter" {
		t.Errorf("default profile = %v, want [adapter]", pluginNames(def))
	}
	if got := pluginNames(targeted["platform"]); len(got) != 2 || got[0] != "stockout" || got[1] != "other" {
		t.Errorf("platform profile = %v, want [stockout other] in order", got)
	}
	if got := pluginNames(targeted["cluster-a"]); len(got) != 1 || got[0] != "clusterone" {
		t.Errorf("cluster-a profile = %v, want [clusterone]", got)
	}
}

// A targeted plugin must NOT be enabled in the default profile. Enabling it there too
// would load a privileged skill plugin into the front door, the one agent deliberately
// stripped of every tool.
// The managed config names no plugins, targeted or not.
//
// It is machine-global, so a plugins.enabled written here would be imported by every
// profile in the pod — and, because the managed merge REPLACES a list rather than
// unioning it, would wipe each profile's own list on the way. Every plugin roster
// therefore travels by overlay: `profile-<name>.overlay.yaml` for a targeted plugin,
// `profile-default.overlay.yaml` for an untargeted one.
func TestManagedConfigNamesNoPlugins(t *testing.T) {
	plugins := []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("adapter", "", ""),
		pluginWithProfile("stockout", "platform", ""),
	}
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(renderConfigYAML(newTestPlatformAgent(), plugins)), &parsed); err != nil {
		t.Fatalf("unmarshal rendered YAML: %v", err)
	}
	if section, ok := parsed["plugins"]; ok {
		t.Errorf("the machine-global managed config must carry no plugins block, got %v", section)
	}

	// Each still reaches its own profile, and only its own.
	data := buildConfigMapData(newTestPlatformAgent(), plugins)
	front := data[profileOverlayKey(defaultProfileName)]
	platform := data[profileOverlayKey(platformProfileName)]
	if !strings.Contains(front, "adapter") {
		t.Errorf("an AgentPlugin with no targetProfile must be enabled in the default "+
			"profile's overlay, or it is mounted and never imported; got:\n%s", front)
	}
	if strings.Contains(front, "stockout") {
		t.Errorf("a plugin targeting `platform` must not be enabled on the front door, got:\n%s", front)
	}
	if !strings.Contains(platform, "stockout") {
		t.Errorf("a plugin targeting `platform` must be enabled in that profile's overlay, got:\n%s", platform)
	}
	if strings.Contains(platform, "adapter") {
		t.Errorf("an untargeted plugin must not be enabled on the platform profile, got:\n%s", platform)
	}
}

// incident_context must stay in the shadow-protection roster. It is enabled by
// agents/chat/config.yaml rather than by the operator, but the pod runs a single gateway
// homed at that profile, so an AgentPlugin allowed to shadow the module would silence its
// pre_gateway_dispatch hook fleet-wide.
func TestIncidentContextStaysABuiltIn(t *testing.T) {
	if !IsBuiltInPlugin("incident_context") {
		t.Errorf("incident_context must remain a built-in so an AgentPlugin cannot shadow it")
	}
	if !IsBuiltInPlugin("model_identity") {
		t.Errorf("model_identity must remain a built-in so an AgentPlugin cannot shadow it")
	}
}

func TestRenderProfileOverlayYAML(t *testing.T) {
	overlay := renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{
		pluginWithProfile("stockout", "platform", "platform_toolsets:\n  pubsub:\n    - gke\n"),
		pluginWithProfile("second", "platform", ""),
	}, nil, nil, nil)

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(overlay), &parsed); err != nil {
		t.Fatalf("unmarshal overlay: %v", err)
	}
	section, ok := parsed["plugins"].(map[string]any)
	if !ok {
		t.Fatalf("expected plugins section in overlay, got %v", parsed)
	}
	enabled, _ := section["enabled"].([]any)
	if len(enabled) != 2 || fmt.Sprint(enabled[0]) != "stockout" || fmt.Sprint(enabled[1]) != "second" {
		t.Errorf("plugins.enabled = %v, want [stockout second]", enabled)
	}
	if _, ok := parsed["platform_toolsets"]; !ok {
		t.Errorf("allowlisted spec.config subtree should reach the overlay, got %v", parsed)
	}
}

// The overlay must not become a back door around allowedPluginConfigSubtrees: `agent`
// carries the execution limits, which are operator policy, not plugin config.
func TestRenderProfileOverlayYAMLDropsDisallowedSubtrees(t *testing.T) {
	overlay := renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{
		pluginWithProfile("stockout", "platform", "agent:\n  max_turns: 9999\nlogging:\n  level: debug\napprovals:\n  cron_mode: approve\n"),
	}, nil, nil, nil)

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(overlay), &parsed); err != nil {
		t.Fatalf("unmarshal overlay: %v", err)
	}
	for _, banned := range []string{"agent", "logging"} {
		if _, ok := parsed[banned]; ok {
			t.Errorf("disallowed subtree %q leaked into the profile overlay: %v", banned, parsed)
		}
	}
	if _, ok := parsed["approvals"]; !ok {
		t.Errorf("allowlisted subtree 'approvals' should survive, got %v", parsed)
	}
}

// The operator MAY write `agent` — and a plugin trying to override it must not win.
func TestRenderProfileOverlayYAMLOperatorLimitsBeatPluginConfig(t *testing.T) {
	overlay := renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{
		pluginWithProfile("stockout", "platform", "agent:\n  max_turns: 9999\n"),
	}, limits(8, 200), nil, nil)

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(overlay), &parsed); err != nil {
		t.Fatalf("unmarshal overlay: %v", err)
	}
	agentSection, ok := parsed["agent"].(map[string]any)
	if !ok {
		t.Fatalf("expected operator-written agent section, got %v", parsed)
	}
	if fmt.Sprint(agentSection["max_turns"]) != "200" {
		t.Errorf("operator max_turns should win over plugin config, got %v", agentSection["max_turns"])
	}
	if fmt.Sprint(agentSection["api_max_retries"]) != "8" {
		t.Errorf("api_max_retries = %v, want 8", agentSection["api_max_retries"])
	}
}

// The rendered config is merged into the image's agents/chat/config.yaml at pod
// startup, and that merge UNIONS lists (deploy/shared/profile_overlay.py merge). So a
// list this render and the image both name can only ever grow: drop an entry here and
// the image's copy puts it straight back, with nothing in any log to say why. The two
// files have to agree entry for entry, which also means a new entry has to be added in
// both places — this test is the thing that says so.
//
// Order is not compared. The merge preserves the base's order and appends, so the
// rendered order is not what reaches the pod anyway.
// The render used to be compared list-by-list against agents/chat/config.yaml, because
// the deleted startup merge unioned the two and a divergence silently concatenated (an
// `args` list that way runs the wrong binary). It no longer emits any list the image also
// declares: everything list-shaped — toolsets, plugins.enabled, mcp_servers, kanban — is
// the image's alone now, and the managed scope replaces rather than unions. There is
// nothing left for that comparison to compare.

func TestRenderProfileOverlayYAMLEmptyWhenNothingToSay(t *testing.T) {
	if got := renderProfileOverlayYAML(nil, nil, nil, nil); got != "" {
		t.Errorf("expected empty overlay, got %q (an empty map marshals to \"{}\" and would rewrite the profile config every start)", got)
	}
}

func TestBuildConfigMapDataEmitsOverlays(t *testing.T) {
	data := buildConfigMapData(newTestPlatformAgent(), []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("adapter", "", ""),
		pluginWithProfile("stockout", "platform", ""),
	})
	if _, ok := data[managedConfigKey]; !ok {
		t.Fatalf("the default profile's managed config is missing, got keys %v", mapKeys(data))
	}
	// An untargeted plugin belongs to the default profile, which takes it by overlay —
	// the managed scope names no plugins (TestManagedConfigNamesNoPlugins).
	if def, ok := data[profileOverlayKey(defaultProfileName)]; !ok || !strings.Contains(def, "adapter") {
		t.Errorf("expected profile-default.overlay.yaml to enable the untargeted plugin, got keys %v", mapKeys(data))
	}
	// The managed key must NOT match the entrypoint's `profile-*.overlay.yaml` glob:
	// step 2.7 would then treat it as an overlay for a profile named "default" and try
	// to merge the whole front-door config into a profile home.
	if strings.HasPrefix(managedConfigKey, profileOverlayPrefix) {
		t.Errorf("managedConfigKey %q collides with the overlay glob the entrypoint walks", managedConfigKey)
	}
	// Key shape is a contract with docker-entrypoint.sh, which globs for it.
	if _, ok := data["profile-platform.overlay.yaml"]; !ok {
		t.Errorf("expected profile-platform.overlay.yaml, got keys %v", mapKeys(data))
	}
	// The empty TargetProfile above must be spelled "default", not left empty: the
	// entrypoint's glob would read this key as a profile literally named "" and
	// scaffold one.
	if _, ok := data["profile-.overlay.yaml"]; ok {
		t.Errorf("an untargeted plugin must not produce an empty-named overlay, got keys %v", mapKeys(data))
	}
}

// The default profile's render and the per-profile overlay loop must never be able to
// write the same key. AgentPlugin's CEL rule rejects `targetProfile: default` at
// admission, but an older CRD or an apiserver with CEL disabled would let it through,
// and the loser of that collision would be the entire front-door config.
func TestBuildConfigMapDataDefaultTargetCannotCollide(t *testing.T) {
	data := buildConfigMapData(newTestPlatformAgent(), []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("smuggled", defaultProfileName, ""),
	})
	def := data[managedConfigKey]
	if !strings.Contains(def, "model:") {
		t.Errorf("a plugin naming the default profile replaced the rendered config with its own overlay:\n%s", def)
	}
	if strings.Contains(def, "smuggled") {
		t.Errorf("a plugin naming the default profile must be ignored, not merged, got:\n%s", def)
	}
}

// A plugin targeting one cluster profile needs its OWN overlay alongside the class one.
// The class overlay carries tuning that applies to every cluster profile and cannot name
// a plugin for one of them; if the per-profile key were folded into it, the plugin would
// be enabled on every Cluster Agent in the fleet, and if it were omitted the plugin would
// be mounted and linked but never enabled anywhere. The entrypoint merges both, class
// first — see profile_overlay.overlays_for.
func TestBuildConfigMapDataClusterTargetedPluginGetsItsOwnOverlay(t *testing.T) {
	agent := agentWithTuning(&agentv1alpha1.TuningSpec{Cluster: limits(8, 150)})
	data := buildConfigMapData(agent, []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("clusterone", "cluster-prod-us-east1", ""),
	})

	own, ok := data["profile-cluster-prod-us-east1.overlay.yaml"]
	if !ok {
		t.Fatalf("expected a per-profile overlay for the targeted cluster profile, got keys %v", mapKeys(data))
	}
	if !strings.Contains(own, "clusterone") {
		t.Errorf("per-profile overlay must enable the plugin, got:\n%s", own)
	}
	class, ok := data[clusterProfileClassKey]
	if !ok {
		t.Fatalf("expected the cluster class overlay from tuning, got keys %v", mapKeys(data))
	}
	if strings.Contains(class, "clusterone") {
		t.Errorf("the class overlay applies to EVERY cluster profile; it must not name one profile's plugin:\n%s", class)
	}
	if !strings.Contains(class, "max_turns: 150") {
		t.Errorf("class overlay lost its tuning:\n%s", class)
	}
}

// With no targeted plugin and no tuning, the platform profile still gets an overlay —
// it carries the memory provider, which follows the CR — but nothing else does, and
// that overlay says nothing beyond the provider.
func TestBuildConfigMapDataNoOverlayWithoutTargetedPlugins(t *testing.T) {
	data := buildConfigMapData(newTestPlatformAgent(), []*agentv1alpha1.AgentPlugin{pluginWithProfile("adapter", "", "")})

	// An untuned CR with no plugins at all writes no default overlay: an empty one would
	// make the entrypoint rewrite the agent's own config.yaml on every start.
	if got, ok := buildConfigMapData(newTestPlatformAgent(), nil)[profileOverlayKey(defaultProfileName)]; ok {
		t.Errorf("expected no default overlay with nothing to say, got:\n%s", got)
	}

	for k := range data {
		// Two are expected here. The platform profile's overlay is unconditional — it
		// carries the memory provider, so for it absence, not presence, would be the
		// bug — and the default profile's carries the untargeted plugin above, which
		// has nowhere else to be enabled.
		if k == profileOverlayKey(platformProfileName) || k == profileOverlayKey(defaultProfileName) {
			continue
		}
		if strings.HasPrefix(k, profileOverlayPrefix) || k == clusterProfileClassKey {
			t.Errorf("unexpected overlay key %q when no plugin targets a profile and no tuning is set", k)
		}
	}

	overlay, ok := data[profileOverlayKey(platformProfileName)]
	if !ok {
		t.Fatalf("the platform overlay must always be written, got keys %v", mapKeys(data))
	}
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(overlay), &parsed); err != nil {
		t.Fatalf("unmarshal platform overlay: %v", err)
	}
	if len(parsed) != 1 {
		t.Errorf("platform overlay must carry memory alone here, got %v", parsed)
	}
	// The default provider is the per-user file store, which a specialist has no
	// identity to key on, so the overlay blanks it — the key is still written, and
	// writing it is the point: it overrides whatever the image baked in.
	memory, _ := parsed["memory"].(map[string]any)
	if fmt.Sprint(memory["provider"]) != "" {
		t.Errorf("provider = %v, want %q", memory["provider"], "")
	}
}

// The specialist profiles only get a provider that can be made read-only and scoped by
// tag. A per-user file provider has no gateway identity to key on there, so the overlay
// blanks it rather than passing it through — see memoryOverlay.
func TestBuildConfigMapDataPlatformOverlayFollowsProvider(t *testing.T) {
	for _, tc := range []struct{ provider, want string }{
		{"", ""},
		{"kube_agents_memory", kubeAgentsMemoryProvider},
		{"hindsight", "hindsight"},
		{"multiuser_memory", ""},
		{"none", ""},
		{"NONE", ""},
	} {
		agent := newTestPlatformAgent()
		if agent.Spec.Harness == nil {
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
		}
		agent.Spec.Harness.Memory = &agentv1alpha1.MemorySpec{Provider: tc.provider}

		overlay := buildConfigMapData(agent, nil)[profileOverlayKey(platformProfileName)]
		var parsed map[string]any
		if err := yaml.Unmarshal([]byte(overlay), &parsed); err != nil {
			t.Fatalf("provider %q: unmarshal platform overlay: %v", tc.provider, err)
		}
		memory, _ := parsed["memory"].(map[string]any)
		got := ""
		if memory["provider"] != nil {
			got = fmt.Sprint(memory["provider"])
		}
		if got != tc.want {
			t.Errorf("provider %q: platform overlay provider = %q, want %q", tc.provider, got, tc.want)
		}
	}
}

// `none` is the only way to say "no external provider": an empty field takes the CRD
// default, so the sentinel has to survive resolution and become the empty string Hermes
// itself uses.
//
// Asserted on MEMORY_PROVIDER rather than on a rendered config, because that env var is
// now the only place the front door's answer appears. The managed scope carries no
// `memory` block at all — it is machine-global, and a per-user file store is exactly the
// kind of setting that must not be handed to every specialist — so the front door's
// provider is the image's (agents/chat/config.yaml). The entrypoint reads this variable
// to decide whether to run the one-way MEMORY.md import, and there "" is a real answer
// distinct from the variable being absent.
func TestMemoryProviderNoneMeansNoProvider(t *testing.T) {
	for _, tc := range []struct{ provider, want string }{
		{"", defaultMemoryProvider},
		{"none", ""},
		{"None", ""},
		{"  none  ", ""},
		{"multiuser_memory", "multiuser_memory"},
		{"mem0", "mem0"},
	} {
		agent := newTestPlatformAgent()
		if agent.Spec.Harness == nil {
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
		}
		agent.Spec.Harness.Memory = &agentv1alpha1.MemorySpec{Provider: tc.provider}

		dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{})
		found := false
		for _, env := range dep.Spec.Template.Spec.Containers[0].Env {
			if env.Name != "MEMORY_PROVIDER" {
				continue
			}
			found = true
			if env.Value != tc.want {
				t.Errorf("provider %q: MEMORY_PROVIDER = %q, want %q", tc.provider, env.Value, tc.want)
			}
		}
		if !found {
			t.Errorf("provider %q: MEMORY_PROVIDER was not set at all; the entrypoint cannot "+
				"distinguish \"no provider\" from \"nothing said\"", tc.provider)
		}
	}
}

// Tuning alone must produce an overlay: limits apply to a profile hosting no plugins.
func TestBuildConfigMapDataTuningOnlyOverlay(t *testing.T) {
	agent := agentWithTuning(&agentv1alpha1.TuningSpec{
		Platform: limits(8, 200),
		Cluster:  limits(8, 150),
	})
	data := buildConfigMapData(agent, nil)

	platform, ok := data["profile-platform.overlay.yaml"]
	if !ok {
		t.Fatalf("expected a platform overlay from tuning alone, got keys %v", mapKeys(data))
	}
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(platform), &parsed); err != nil {
		t.Fatalf("unmarshal platform overlay: %v", err)
	}
	agentSection, _ := parsed["agent"].(map[string]any)
	if fmt.Sprint(agentSection["max_turns"]) != "200" {
		t.Errorf("platform max_turns = %v, want 200", agentSection["max_turns"])
	}

	// Cluster profiles are named at runtime, so they share one class overlay.
	cluster, ok := data[clusterProfileClassKey]
	if !ok {
		t.Fatalf("expected %s from tuning.cluster, got keys %v", clusterProfileClassKey, mapKeys(data))
	}
	var clusterParsed map[string]any
	if err := yaml.Unmarshal([]byte(cluster), &clusterParsed); err != nil {
		t.Fatalf("unmarshal cluster overlay: %v", err)
	}
	clusterAgent, _ := clusterParsed["agent"].(map[string]any)
	if fmt.Sprint(clusterAgent["max_turns"]) != "150" {
		t.Errorf("cluster max_turns = %v, want 150", clusterAgent["max_turns"])
	}
}

// tuning.default reaches the front door through its overlay, and nothing else.
//
// It cannot go in the managed scope: that scope is machine-global, so one profile's turn
// budget would become every profile's. The overlay is merged into the agent's own
// config.yaml at startup instead, which is also why it must not leak into any other
// profile's overlay — those carry tuning.platform and tuning.cluster.
func TestDefaultTuningReachesTheDefaultOverlayOnly(t *testing.T) {
	agent := agentWithTuning(&agentv1alpha1.TuningSpec{Default: limits(30, 120)})

	var managed map[string]any
	if err := yaml.Unmarshal([]byte(renderConfigYAML(agent, nil)), &managed); err != nil {
		t.Fatalf("unmarshal rendered YAML: %v", err)
	}
	if section, ok := managed["agent"]; ok {
		t.Errorf("the machine-global managed config must carry no per-profile `agent` limits, got %v", section)
	}

	data := buildConfigMapData(agent, nil)
	var overlay map[string]any
	if err := yaml.Unmarshal([]byte(data[profileOverlayKey(defaultProfileName)]), &overlay); err != nil {
		t.Fatalf("unmarshal default overlay: %v", err)
	}
	agentSection, _ := overlay["agent"].(map[string]any)
	if fmt.Sprint(agentSection["api_max_retries"]) != "30" {
		t.Errorf("api_max_retries = %v, want 30", agentSection["api_max_retries"])
	}
	if fmt.Sprint(agentSection["max_turns"]) != "120" {
		t.Errorf("max_turns = %v, want 120", agentSection["max_turns"])
	}

	for k, v := range data {
		if k == profileOverlayKey(defaultProfileName) {
			continue
		}
		if strings.HasPrefix(k, profileOverlayPrefix) && strings.Contains(v, "max_turns") {
			t.Errorf("tuning.default must not leak into another profile's overlay, got key %q:\n%s", k, v)
		}
	}
}

// spec.harness.tuning.maxInProgress is pinned in the managed scope, always: the CR's value,
// or defaultKanbanMaxInProgress when it says nothing.
//
// It used to ride the default profile's overlay, and only when the CR set it, deferring the
// untuned case to agents/chat/config.yaml. That left the cap to whatever the agent's own
// config.yaml already held: the image template reaches an existing volume only for missing
// keys, so a volume seeded at 2 kept 2 after the operator's default rose to 6, and an override
// set and then removed left its value behind. A managed-scope leaf is applied over the
// persisted config on every load, so neither history matters.
func TestMaxInProgressIsPinnedInTheManagedScope(t *testing.T) {
	managedCap := func(t *testing.T, agent *agentv1alpha1.PlatformAgent) any {
		t.Helper()
		var managed map[string]any
		if err := yaml.Unmarshal([]byte(buildConfigMapData(agent, nil)[managedConfigKey]), &managed); err != nil {
			t.Fatalf("unmarshal managed scope: %v", err)
		}
		kanban, ok := managed["kanban"].(map[string]any)
		if !ok {
			t.Fatalf("the managed scope carries no kanban block, got:\n%v", managed)
		}
		// Only the cap and the dispatcher's admission are board-wide
		// (TestKanbanAdmissionIsPinnedInTheManagedScope). The rest of the block (tick,
		// wake set, stale timeout) belongs to whichever profile the gateway is homed at.
		if got := slices.Sorted(maps.Keys(kanban)); !slices.Equal(got, []string{"admission", "max_in_progress"}) {
			t.Errorf("the managed scope must pin kanban.max_in_progress and kanban.admission alone, got %v", kanban)
		}
		return kanban["max_in_progress"]
	}

	if got := managedCap(t, newTestPlatformAgent()); fmt.Sprint(got) != fmt.Sprint(defaultKanbanMaxInProgress) {
		t.Errorf("untuned max_in_progress = %v, want the operator default %d", got, defaultKanbanMaxInProgress)
	}

	// Raising the cap and lowering it must both work: a one-sided test would pass even if
	// the render silently took the minimum or the maximum of the CR and the default.
	for _, want := range []int{8, 1} {
		if want == defaultKanbanMaxInProgress {
			t.Fatalf("test value %d must differ from the default to prove the override", want)
		}
		agent := agentWithTuning(&agentv1alpha1.TuningSpec{MaxInProgress: ptr.To(want)})
		if got := managedCap(t, agent); fmt.Sprint(got) != fmt.Sprint(want) {
			t.Errorf("max_in_progress = %v, want the CR's %d", got, want)
		}
	}
}

// spec.harness.tuning.admission is pinned in the managed scope as kanban.admission, always:
// the CR's values where it sets them, the operator's defaults where it does not, so the
// dispatcher never runs without a block. The budget's default is derived rather than
// constant: the agent container's resolved memory request in MiB, the figure the kubelet
// evicts the pod against under node pressure, so a CR that raises the request raises the
// budget and the two cannot drift apart.
func TestKanbanAdmissionIsPinnedInTheManagedScope(t *testing.T) {
	managedAdmission := func(t *testing.T, agent *agentv1alpha1.PlatformAgent) map[string]any {
		t.Helper()
		var managed map[string]any
		if err := yaml.Unmarshal([]byte(buildConfigMapData(agent, nil)[managedConfigKey]), &managed); err != nil {
			t.Fatalf("unmarshal managed scope: %v", err)
		}
		kanban, _ := managed["kanban"].(map[string]any)
		admission, ok := kanban["admission"].(map[string]any)
		if !ok {
			t.Fatalf("the managed scope carries no kanban.admission block, got:\n%v", managed)
		}
		return admission
	}
	assertAdmission := func(t *testing.T, name string, got map[string]any, budget, rssCap, bound int, failClosed bool) {
		t.Helper()
		want := map[string]any{
			"memory_budget_mib":   budget,
			"worker_rss_cap_mib":  rssCap,
			"queue_bound_seconds": bound,
			"fail_closed":         failClosed,
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s: kanban.admission = %v, want %v", name, got, want)
		}
	}
	withResources := func(resources corev1.ResourceRequirements) *agentv1alpha1.PlatformAgent {
		agent := newTestPlatformAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Resources: &resources}
		return agent
	}

	// Untuned: every default, and the budget is the operator's default memory request in MiB.
	// The 4096 is asserted against resolveResources rather than written twice, so a change to
	// the default request fails here with the reason rather than as a bare mismatch.
	if defaultRequest := resolveResources(nil).Requests[corev1.ResourceMemory]; defaultRequest.Value() != 4096<<20 {
		t.Fatalf("the operator's default memory request is %s; this test assumes 4Gi, so update its budget figures with the default", defaultRequest.String())
	}
	assertAdmission(t, "untuned", managedAdmission(t, newTestPlatformAgent()),
		4096, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)
	if !defaultAdmissionFailClosed {
		t.Error("fail_closed defaults open; the admission exists for installs whose memory counters are unreadable, and an open default spawns into the eviction there")
	}

	// A raised request raises the budget with it; the limit does not enter into it.
	raised := withResources(corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("6Gi")},
		Limits:   corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("16Gi")},
	})
	assertAdmission(t, "raised request", managedAdmission(t, raised),
		6144, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)

	// A resources block that sets only a limit: the kubelet gives the container a request
	// equal to it, so the budget follows the limit rather than the operator's default.
	limitOnly := withResources(corev1.ResourceRequirements{
		Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
	})
	assertAdmission(t, "limit only", managedAdmission(t, limitOnly),
		3072, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)

	// A resources block with no memory at all falls back to the operator's default request:
	// spec.deployment.resources replaces the defaults as a block, so nothing else would
	// give the budget a figure.
	cpuOnly := withResources(corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("2")},
	})
	assertAdmission(t, "cpu only", managedAdmission(t, cpuOnly),
		4096, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)

	// A request that is not a whole number of MiB rounds down: the dispatcher must not be
	// told a budget larger than the request it stands for.
	decimal := withResources(corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("2000M")},
	})
	assertAdmission(t, "decimal request", managedAdmission(t, decimal),
		1907, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)

	// A request the operator cannot read as a budget is clamped to the CRD's floor rather
	// than rendered as 0, which the dispatcher reads as no budget and answers with the
	// meminfo guard in silence; at the floor it refuses every card, loudly, with the figures
	// in the reason. A bare "2" is two bytes, 256Mi is under the floor, and an explicit "0"
	// beside a limit is a request of zero, not an unset request the limit stands in for.
	for name, quantity := range map[string]string{"bare number request": "2", "sub-floor request": "256Mi", "explicit zero request": "0"} {
		small := withResources(corev1.ResourceRequirements{
			Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse(quantity)},
			Limits:   corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("4Gi")},
		})
		assertAdmission(t, name, managedAdmission(t, small),
			admissionMemoryBudgetFloorMiB, defaultAdmissionWorkerRssCapMiB, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)
	}
	if admissionMemoryBudgetFloorMiB != 512 {
		t.Errorf("admissionMemoryBudgetFloorMiB = %d; the CRD's Minimum on memoryBudgetMiB is 512, keep the two equal", admissionMemoryBudgetFloorMiB)
	}

	// The CR's values win over every default, the derived budget included, and a false
	// fail_closed is rendered rather than dropped: an absent key would read as the default.
	tuned := agentWithTuning(&agentv1alpha1.TuningSpec{Admission: &agentv1alpha1.AdmissionSpec{
		MemoryBudgetMiB:   ptr.To[int32](6144),
		WorkerRssCapMiB:   ptr.To[int32](2048),
		QueueBoundSeconds: ptr.To[int32](300),
		FailClosed:        ptr.To(false),
	}})
	tuned.Spec.Deployment = raised.Spec.Deployment
	assertAdmission(t, "tuned", managedAdmission(t, tuned), 6144, 2048, 300, false)
	if !strings.Contains(buildConfigMapData(tuned, nil)[managedConfigKey], "fail_closed: false") {
		t.Errorf("fail_closed: false must be rendered as a key, got:\n%s", buildConfigMapData(tuned, nil)[managedConfigKey])
	}

	// A partial block keeps the defaults for the fields it leaves out, the derived budget
	// included: setting one field is not a way to lose the others.
	partial := agentWithTuning(&agentv1alpha1.TuningSpec{Admission: &agentv1alpha1.AdmissionSpec{
		WorkerRssCapMiB: ptr.To[int32](1024),
	}})
	partial.Spec.Deployment = raised.Spec.Deployment
	assertAdmission(t, "partial", managedAdmission(t, partial),
		6144, 1024, defaultAdmissionQueueBoundSeconds, defaultAdmissionFailClosed)

	// One route only: an overlay copy would be merged into a profile's config.yaml and then
	// overruled by the pin, and would outlive the CR field.
	for key, overlay := range buildConfigMapData(tuned, nil) {
		if key != managedConfigKey && strings.Contains(overlay, "memory_budget_mib") {
			t.Errorf("%s must not carry kanban.admission; it belongs to the managed scope alone", key)
		}
	}
}

// Session retention rides the managed scope, so it applies to every profile in the pod (the
// front door, the Platform Agent and each Cluster Agent) and a profile cannot lengthen its own
// (#3704). auto_prune is pinned true; retention_days is the CR's value or the operator default.
// The tests read defaultSessionRetentionDays rather than a literal, so flipping the default is a
// one-line change.
func TestSessionRetentionIsPinnedInTheManagedScope(t *testing.T) {
	managedSessions := func(t *testing.T, agent *agentv1alpha1.PlatformAgent) map[string]any {
		t.Helper()
		var managed map[string]any
		if err := yaml.Unmarshal([]byte(buildConfigMapData(agent, nil)[managedConfigKey]), &managed); err != nil {
			t.Fatalf("unmarshal managed scope: %v", err)
		}
		sessions, ok := managed["sessions"].(map[string]any)
		if !ok {
			t.Fatalf("the managed scope carries no sessions block, got:\n%v", managed)
		}
		if got := sessions["auto_prune"]; got != true {
			t.Errorf("sessions.auto_prune = %v, want true", got)
		}
		return sessions
	}

	if got := managedSessions(t, newTestPlatformAgent())["retention_days"]; fmt.Sprint(got) != fmt.Sprint(defaultSessionRetentionDays) {
		t.Errorf("unset retention_days = %v, want the operator default %d", got, defaultSessionRetentionDays)
	}
	for _, want := range []int{defaultSessionRetentionDays + 1, 365} {
		if want == defaultSessionRetentionDays {
			t.Fatalf("test value %d must differ from the default to prove the override", want)
		}
		agent := newTestPlatformAgent()
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Retention: &agentv1alpha1.RetentionSpec{SessionDays: ptr.To(want)}}
		if got := managedSessions(t, agent)["retention_days"]; fmt.Sprint(got) != fmt.Sprint(want) {
			t.Errorf("retention_days = %v, want the CR's %d", got, want)
		}
	}
	// One route only: an overlay copy would be merged into a profile's config.yaml and then
	// overruled by the pin, and would outlive the CR field.
	for key, overlay := range buildConfigMapData(newTestPlatformAgent(), nil) {
		if key != managedConfigKey && strings.Contains(overlay, "retention_days") {
			t.Errorf("%s must not carry retention_days; it belongs to the managed scope alone", key)
		}
	}
}

// The cap has exactly one route. A copy in the default profile's overlay as well would be
// merged into the agent's config.yaml and then overruled by the pin, which is the
// "nothing the operator renders may appear in both" rule buildConfigMapData states. The
// overlay record would also outlive the CR field, as the old route's did.
func TestMaxInProgressIsNotInTheDefaultOverlay(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"untuned": newTestPlatformAgent(),
		"tuned":   agentWithTuning(&agentv1alpha1.TuningSpec{MaxInProgress: ptr.To(8), Default: limits(3, 40)}),
	} {
		if got := buildConfigMapData(agent, nil)[profileOverlayKey(defaultProfileName)]; strings.Contains(got, "max_in_progress") {
			t.Errorf("%s: the default overlay must not carry the cap, got:\n%s", name, got)
		}
	}
}

// Unset tuning must leave Hermes' own per-run limits alone. The operator pins no
// execution limits of its own: what a fleet needs depends on its model quota and on
// what its agents do, so an untuned deployment gets vanilla Hermes behaviour.
func TestRenderConfigYAMLNoTuningLeavesHermesDefaults(t *testing.T) {
	agent := agentWithTuning(&agentv1alpha1.TuningSpec{Platform: limits(8, 200)})
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(buildConfigMapData(agent, nil)[profileOverlayKey(platformProfileName)]), &parsed); err != nil {
		t.Fatalf("unmarshal platform overlay: %v", err)
	}
	agentSection, _ := parsed["agent"].(map[string]any)
	if fmt.Sprint(agentSection["max_turns"]) != "200" {
		t.Errorf("tuned max_turns = %v, want 200", agentSection["max_turns"])
	}

	var untuned map[string]any
	if err := yaml.Unmarshal([]byte(buildConfigMapData(newTestPlatformAgent(), nil)[profileOverlayKey(platformProfileName)]), &untuned); err != nil {
		t.Fatalf("unmarshal untuned platform overlay: %v", err)
	}
	untunedAgent, _ := untuned["agent"].(map[string]any)
	for _, key := range []string{"api_max_retries", "max_turns"} {
		if v, ok := untunedAgent[key]; ok {
			t.Errorf("%s must be omitted without tuning so Hermes' default applies, got %v", key, v)
		}
	}
}

// Dispatch concurrency is capped even without the operator.
//
// Upstream leaves it unbounded, which lets a burst of queued cards spawn one full agent
// process per card until the cgroup OOM killer takes them — a failure that produces no
// container restart and no Kubernetes event, only a stranded card. On an operator install
// the managed scope pins the cap (TestMaxInProgressIsPinnedInTheManagedScope), so the
// image's line is what applies only where the image runs without the operator. It must
// still be there, and it must equal defaultKanbanMaxInProgress, so the two kinds of
// install run the same board.
//
// wake_on_events is asserted here too. The front door is woken for a follow-up turn only
// by terminal events it can act on; `completed` is not one of them, because the notifier
// has already delivered the worker's summary to the thread, so waking on it buys a model
// turn that paraphrases a message the user is looking at (5.9s / 32,460 input tokens,
// measured on t_c31a1f00). The key is only honoured because
// deploy/docker/patches/kanban_notifier.py patches it in — upstream hardcodes the set.
func TestChatConfigCapsTheBoardAndWakesOnFailuresOnly(t *testing.T) {
	path := filepath.Join("..", "..", "..", "agents", "chat", "config.yaml")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	var image map[string]any
	if err := yaml.Unmarshal(raw, &image); err != nil {
		t.Fatalf("unmarshaling %s: %v", path, err)
	}
	kanban, _ := image["kanban"].(map[string]any)

	cap, ok := kanban["max_in_progress"]
	if !ok {
		t.Fatalf("%s must cap max_in_progress — nothing else caps an install without the operator; got kanban block %v", path, kanban)
	}
	// A 0 would be worse than no key at all: Hermes ignores anything below 1, so the
	// file would read as a capped board while behaving as an unbounded one.
	if n, isInt := cap.(int); !isInt || n < 1 {
		t.Errorf("max_in_progress = %v, want a positive integer", cap)
	} else if n != defaultKanbanMaxInProgress {
		t.Errorf("%s caps the board at %d but the operator's defaultKanbanMaxInProgress is %d; "+
			"the two are the same number by contract", path, n, defaultKanbanMaxInProgress)
	}

	raw2, ok := kanban["wake_on_events"].([]any)
	if !ok {
		t.Fatalf("wake_on_events = %v (%T), want a list", kanban["wake_on_events"], kanban["wake_on_events"])
	}
	got := make([]string, 0, len(raw2))
	for _, v := range raw2 {
		got = append(got, fmt.Sprint(v))
	}
	want := []string{"gave_up", "crashed", "timed_out", "blocked"}
	if !slices.Equal(got, want) {
		t.Errorf("wake_on_events = %v, want %v", got, want)
	}
}

// A platform adapter's `platforms` config must stay on the default profile even when
// its plugin targets another one: adapters are gateway singletons read from the default
// profile, so a subscription placed elsewhere is configured where nothing listens —
// ingress stops silently while every CR still looks correct.
func TestGatewayScopedConfigStaysOnDefaultProfile(t *testing.T) {
	const cfgYAML = `
platforms:
  pubsub:
    enabled: true
    extra:
      subscriptions:
        alerts:
          topic: my-topic
approvals:
  cron_mode: approve
`
	plugin := pluginWithProfile("stockout", "platform", cfgYAML)
	agent := newTestPlatformAgent()

	var rendered map[string]any
	if err := yaml.Unmarshal([]byte(renderConfigYAML(agent, []*agentv1alpha1.AgentPlugin{plugin})), &rendered); err != nil {
		t.Fatalf("unmarshal default config: %v", err)
	}
	pubsub, _ := ((rendered["platforms"].(map[string]any))["pubsub"]).(map[string]any)
	subs, _ := ((pubsub["extra"].(map[string]any))["subscriptions"]).(map[string]any)
	if _, ok := subs["alerts"]; !ok {
		t.Errorf("targeted plugin's pubsub subscription must reach the DEFAULT profile, got %v", rendered["platforms"])
	}
	var overlay map[string]any
	if err := yaml.Unmarshal([]byte(renderProfileOverlayYAML([]*agentv1alpha1.AgentPlugin{plugin}, nil, nil, nil)), &overlay); err != nil {
		t.Fatalf("unmarshal overlay: %v", err)
	}
	if _, ok := overlay["platforms"]; ok {
		t.Errorf("`platforms` must NOT be routed to a profile overlay, got %v", overlay)
	}
	if _, ok := overlay["approvals"]; !ok {
		t.Errorf("profile-scoped `approvals` should follow the plugin to its overlay, got %v", overlay)
	}
}

// pluginConfigForScope decides whether a subtree follows a plugin to its profile or
// stays with the gateway. Getting it wrong is invisible in the CR and fatal at runtime:
// a subscription routed to a named profile is configured where nothing listens.
func TestPluginConfigForScope(t *testing.T) {
	cfg := map[string]any{
		"platforms":         map[string]any{"pubsub": map[string]any{"enabled": true}},
		"approvals":         map[string]any{"cron_mode": "approve"},
		"platform_toolsets": map[string]any{"pubsub": []any{"gke"}},
		"agent":             map[string]any{"max_turns": 9999}, // never allowed from a plugin
		"logging":           map[string]any{"level": "debug"},  // not allowlisted
	}

	gateway := pluginConfigForScope(cfg, true)
	if got := sortedKeys(gateway); len(got) != 1 || got[0] != "platforms" {
		t.Errorf("gateway scope = %v, want [platforms] only", got)
	}

	profile := pluginConfigForScope(cfg, false)
	want := []string{"approvals", "platform_toolsets"}
	if got := sortedKeys(profile); !slices.Equal(got, want) {
		t.Errorf("profile scope = %v, want %v", got, want)
	}

	// Neither scope may carry a subtree outside the allowlist.
	for _, scope := range []map[string]any{gateway, profile} {
		for _, banned := range []string{"agent", "logging"} {
			if _, ok := scope[banned]; ok {
				t.Errorf("disallowed subtree %q escaped scoping: %v", banned, sortedKeys(scope))
			}
		}
	}
}

func sortedKeys(m map[string]any) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func TestAgentLimitsOverlay(t *testing.T) {
	// Nil and empty must produce nothing: an empty overlay would be written as a
	// ConfigMap key and rewrite the profile config on every start for no reason.
	if got := agentLimitsOverlay(nil); got != nil {
		t.Errorf("agentLimitsOverlay(nil) = %v, want nil", got)
	}
	if got := agentLimitsOverlay(&agentv1alpha1.AgentLimits{}); got != nil {
		t.Errorf("agentLimitsOverlay(empty) = %v, want nil", got)
	}

	// Partial limits emit only what was set, so an unset field falls through to Hermes.
	turns := 200
	got := agentLimitsOverlay(&agentv1alpha1.AgentLimits{MaxTurns: &turns})
	agentSection, _ := got["agent"].(map[string]any)
	if fmt.Sprint(agentSection["max_turns"]) != "200" {
		t.Errorf("max_turns = %v, want 200", agentSection["max_turns"])
	}
	if _, ok := agentSection["api_max_retries"]; ok {
		t.Errorf("unset api_max_retries must be omitted, got %v", agentSection["api_max_retries"])
	}
}

// The key shape is a contract with docker-entrypoint.sh, which globs for it.
func TestProfileOverlayKey(t *testing.T) {
	if got := profileOverlayKey("platform"); got != "profile-platform.overlay.yaml" {
		t.Errorf("profileOverlayKey(platform) = %q", got)
	}
	if clusterProfileClassKey != "profileclass-cluster.overlay.yaml" {
		t.Errorf("clusterProfileClassKey = %q", clusterProfileClassKey)
	}
	// Distinct prefixes: a real profile named "cluster" must not collide with the class
	// overlay applied to every cluster-* profile.
	if profileOverlayKey("cluster") == clusterProfileClassKey {
		t.Error("per-profile and class overlay keys must not collide")
	}
	// The default profile is the one the operator does NOT emit an overlay for — its
	// render is the managed scope — and the managed key must stay clear of the glob the
	// entrypoint walks, or step 2.7 would pick it up as an overlay for a profile named
	// "default".
	if strings.HasPrefix(managedConfigKey, profileOverlayPrefix) || strings.HasSuffix(managedConfigKey, ".overlay.yaml") {
		t.Errorf("managedConfigKey = %q, which the entrypoint's overlay glob would match", managedConfigKey)
	}
}

func TestOtlpCollectorNamespace(t *testing.T) {
	tests := []struct {
		endpoint string
		want     string
	}{
		{"", "gke-managed-otel"},
		{"http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4318", "gke-managed-otel"},
		{"http://otel-collector.observability.svc.cluster.local:4318", "observability"},
		{"https://my-custom-collector.monitoring:4317", "monitoring"},
		{"http://my-collector.custom.svc:4318/v1/traces", "custom"},
		{"http://just-host:4318", ""},
		{"just-host:4318", ""},
		{"https://foo.bar.com:4317", ""},
		{"http://my-collector.custom.svc.cluster.local:4318/v1/traces", "custom"},
	}

	for _, tc := range tests {
		t.Run(tc.endpoint, func(t *testing.T) {
			got := otlpCollectorNamespace(tc.endpoint)
			if got != tc.want {
				t.Errorf("otlpCollectorNamespace(%q) = %q; want %q", tc.endpoint, got, tc.want)
			}
		})
	}
}
func TestBuildGitopsStateConfigMap(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org:     "gke-labs",
						GitRepo: "https://github.com/gke-labs/kube-agents.git",
					},
				},
			},
		},
	}
	cm := buildGitopsStateConfigMap(agent)

	expectedName := agent.Name + "-gitops-state"
	if cm.Name != expectedName {
		t.Errorf("Expected ConfigMap name %s, got %s", expectedName, cm.Name)
	}
	if cm.Namespace != agent.Namespace {
		t.Errorf("Expected ConfigMap namespace %s, got %s", agent.Namespace, cm.Namespace)
	}
	if cm.Data == nil {
		t.Errorf("Expected ConfigMap Data to be initialized")
	}
	expectedJSON := `[{"type":"github","url":"https://github.com/gke-labs/kube-agents"}]`
	if cm.Data["managed_repos"] != expectedJSON {
		t.Errorf("Expected managed_repos to be seeded as %q, got %q", expectedJSON, cm.Data["managed_repos"])
	}
}

func TestBuildGitopsStateConfigMapInvalidGitRepo(t *testing.T) {
	cases := []struct {
		name    string
		gitRepo string
		org     string
	}{
		{"newline_injection", "gke-labs/kube-agents\n[INJECTION]", ""},
		{"crlf_injection", "gke-labs/kube-agents\r\n[INJECTION]", ""},
		{"unicode_line_separator_injection", "gke-labs/kube-agents\u2028[INJECTION]", ""},
		{"unicode_paragraph_separator_injection", "gke-labs/kube-agents\u2029[INJECTION]", ""},
		{"whitespace_inside", "gke-labs/ kube-agents", ""},
		{"non_graphic", "gke-labs/kube-agents\x00", ""},
		{"too_many_slashes", "gke-labs/kube/agents", ""},
		{"no_slash_no_org", "kube-agents", ""},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-agent",
					Namespace: "test-ns",
				},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
						IntegrationSpec: agentv1alpha1.IntegrationSpec{
							GitHub: &agentv1alpha1.GitHubSpec{
								Org:     tc.org,
								GitRepo: tc.gitRepo,
							},
						},
					},
				},
			}
			cm := buildGitopsStateConfigMap(agent)
			if repos, ok := cm.Data["managed_repos"]; ok && repos != "" {
				t.Errorf("expected managed_repos to be empty/omitted for invalid gitRepo %q, got %q", tc.gitRepo, repos)
			}
		})
	}
}

// agentWithEventWatcher builds a PlatformAgent whose harness names the emergency
// stop explicitly. A nil `enabled` stands for the CR that writes the object but
// not the key, which the CRD default covers rather than this code.
func agentWithEventWatcher(enabled *bool) *agentv1alpha1.PlatformAgent {
	a := newTestPlatformAgent()
	a.Spec.Harness = &agentv1alpha1.HarnessSpec{EventWatcher: &agentv1alpha1.EventWatcherSpec{Enabled: enabled}}
	return a
}

// The default has to be "watching". Every install today omits the field, so a
// resolver that read absence as off would silently end incident detection fleet-wide
// on the upgrade that introduced it.
func TestEventWatcherEnabledDefaultsOnWhenUnspecified(t *testing.T) {
	noHarness := newTestPlatformAgent()
	if !eventWatcherEnabled(noHarness) {
		t.Error("an agent with no harness at all must still watch events")
	}
	if !eventWatcherEnabled(agentWithTuning(nil)) {
		t.Error("a harness that says nothing about the watcher must still watch events")
	}
	if !eventWatcherEnabled(agentWithEventWatcher(nil)) {
		t.Error("an eventWatcher block with no enabled key must still watch events")
	}
}

func TestEventWatcherEnabledHonoursAnExplicitFalse(t *testing.T) {
	if eventWatcherEnabled(agentWithEventWatcher(ptr.To(false))) {
		t.Error("enabled: false must turn the watcher off")
	}
	if !eventWatcherEnabled(agentWithEventWatcher(ptr.To(true))) {
		t.Error("enabled: true must leave the watcher on")
	}
}

// The entrypoint reads EVENT_WATCHER_ENABLED; nothing else carries the decision
// into the pod. The value is written on every reconcile rather than only when the
// stop is pressed, so that a Deployment answers "is the watcher meant to be
// running?" without anyone reading the CR — from outside the container a
// deliberately silent install and a broken one look identical.
func TestCredentialProxyCarriesTheEventWatcherSwitch(t *testing.T) {
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		{"unspecified", newTestPlatformAgent(), "true"},
		{"explicitly on", agentWithEventWatcher(ptr.To(true)), "true"},
		{"emergency stop", agentWithEventWatcher(ptr.To(false)), "false"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			watcherHost := buildAgentAPIAuthSidecar(tc.agent, "/opt/data")
			var found []corev1.EnvVar
			for _, env := range watcherHost.Env {
				if env.Name == "EVENT_WATCHER_ENABLED" {
					found = append(found, env)
				}
			}
			if len(found) != 1 {
				t.Fatalf("expected exactly one EVENT_WATCHER_ENABLED, got %#v", found)
			}
			if found[0].Value != tc.want {
				t.Errorf("EVENT_WATCHER_ENABLED = %q, want %q", found[0].Value, tc.want)
			}
		})
	}
}

// spec.deployment.env is merged into the sidecar's environment, and the name is not
// in the reserved set. It does not need to be: the operator appends its own entry
// afterwards, and Kubernetes resolves a duplicated name to the last one. Pinning it
// because the guarantee lives in the ordering of two append calls, where a later
// refactor could reasonably move one above the merge and hand the switch to whoever
// can edit the CR's env list.
// The switch is the operator's to set, so a same-named entry in
// spec.deployment.env has to be dropped — not merely out-voted.
//
// Counting the entries is the whole point of this test. `containers[].env` is a
// listType=map keyed on name, and the operator applies the Deployment with
// server-side apply, which rejects a duplicate key outright rather than taking
// the last one. So a merge that leaves two `EVENT_WATCHER_ENABLED` entries does
// not quietly prefer the operator's value: it fails every reconcile from then
// on, freezing the Deployment against this change and every later one. An
// earlier version of this test read the last matching entry and passed while
// exactly that was happening, which is why it asserts a count now.
func TestDeploymentEnvCannotOverrideTheEventWatcherSwitch(t *testing.T) {
	for _, userValue := range []string{"false", "true", "wat"} {
		t.Run(userValue, func(t *testing.T) {
			agent := newTestPlatformAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: "EVENT_WATCHER_ENABLED", Value: userValue}},
			}

			var found []string
			for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
				if e.Name == "EVENT_WATCHER_ENABLED" {
					found = append(found, e.Value)
				}
			}
			if len(found) != 1 {
				t.Fatalf("want exactly one EVENT_WATCHER_ENABLED entry, got %d (%q); server-side apply rejects a duplicate key in env", len(found), found)
			}
			if found[0] != "true" {
				t.Errorf("the operator's value must win over spec.deployment.env, got %q", found[0])
			}
		})
	}
}

// The chart's platformAgent.deployment.eventWatcher renders the watcher's tuning
// settings as WATCHER_* entries in spec.deployment.env, and
// deploy/shared/start-services.sh reads them in this container. So each entry,
// a valueFrom entry included, has to arrive here once and unchanged: a reserved
// name or a prefix filter would make every chart setting do nothing.
func TestDeploymentEnvReachesTheEventWatcherSettings(t *testing.T) {
	fromConfigMap := &corev1.EnvVarSource{ConfigMapKeyRef: &corev1.ConfigMapKeySelector{
		LocalObjectReference: corev1.LocalObjectReference{Name: "watcher"}, Key: "span",
	}}
	custom := []corev1.EnvVar{
		{Name: "WATCHER_SETTLE", Value: "3m"},
		{Name: "WATCHER_BACKOFF_MIN_COUNT", Value: "4"},
		{Name: "WATCHER_FAILEDSCHEDULING_MIN_SPAN", ValueFrom: fromConfigMap},
	}
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: custom}

	got := map[string][]corev1.EnvVar{}
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		got[e.Name] = append(got[e.Name], e)
	}
	for _, want := range custom {
		if entries := got[want.Name]; len(entries) != 1 || !reflect.DeepEqual(entries[0], want) {
			t.Errorf("agent-api-auth env %s = %+v, want exactly %+v", want.Name, entries, want)
		}
	}
}

// agentWithDriftDetector builds a PlatformAgent whose harness names the drift
// detector. The harness triple is filled in, because the detector's own gate
// requires it and a fixture without it would make every "enabled" case look
// like a disabled one for the wrong reason; the tests that care about a missing
// triple clear a field themselves.
func agentWithDriftDetector(drift *agentv1alpha1.DriftDetectorSpec) *agentv1alpha1.PlatformAgent {
	a := newTestPlatformAgent()
	a.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID:     "test-project",
		Location:      "us-central1",
		ClusterName:   "test-cluster",
		DriftDetector: drift,
	}
	return a
}

// The default has to be "not detecting", which is the opposite of the watcher's
// and for a reason the watcher does not have: the detector reads a Pub/Sub
// subscription that only exists where the drift-pubsub Terraform module was
// applied. A resolver that read absence as on would start, on every install
// without one, a process that never reports a change: the subscription is not
// checked at startup, the failing pull is retried until the first-pull deadline,
// and the detector then exits and is restarted for the life of the pod, on a pod
// that stays Ready throughout.
func TestDriftDetectorDefaultsOffWhenUnspecified(t *testing.T) {
	if driftDetectorEnabled(newTestPlatformAgent()) {
		t.Error("an agent with no harness at all must not run the detector")
	}
	if driftDetectorEnabled(agentWithTuning(nil)) {
		t.Error("a harness that says nothing about the detector must not run it")
	}
	if driftDetectorEnabled(agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{})) {
		t.Error("a driftDetector block with no enabled key must not run the detector")
	}
	if !driftDetectorEnabled(agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})) {
		t.Error("enabled: true with a complete harness must run the detector")
	}
	if driftDetectorEnabled(agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(false)})) {
		t.Error("enabled: false must turn the detector off")
	}
}

// Enabling it is necessary and not sufficient. The detector checks the cluster
// name it is given against the cluster its credentials actually reach and stops
// on a disagreement, so starting it with a half-filled harness gives a restart
// loop rather than a degraded detector. The gate is here, in the operator,
// because that is the layer that can see the whole harness.
func TestDriftDetectorStaysOffWithoutTheWholeHarnessTriple(t *testing.T) {
	for _, tc := range []struct {
		name  string
		clear func(*agentv1alpha1.HarnessSpec)
	}{
		{"no project", func(h *agentv1alpha1.HarnessSpec) { h.ProjectID = "" }},
		{"no location", func(h *agentv1alpha1.HarnessSpec) { h.Location = "" }},
		{"no cluster name", func(h *agentv1alpha1.HarnessSpec) { h.ClusterName = "" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
			tc.clear(agent.Spec.Harness)
			if driftDetectorEnabled(agent) {
				t.Errorf("enabled: true with %s must not start the detector", tc.name)
			}
		})
	}
}

// A populated projectId is not a usable one. The detector refuses an all-digits
// --project before it starts any loop, and start-services.sh always passes
// --in-cluster and --profiles-dir, so that refusal is always reachable in the
// shipped path -- which makes a numeric projectId the restart loop the gate's own
// doc comment says it prevents. Nothing else reading the harness triple minds a
// number, so the install is otherwise healthy and nothing else would catch it.
//
// The pairs below are the detector's own boundary, not a restatement of the gate:
// a project ID must begin with a lowercase letter, so all-digits is the whole test
// and anything with one non-digit is an ID. The mixed cases are what a mutation
// widening the check to "contains a digit" would take down.
func TestDriftDetectorGateRejectsAProjectNumber(t *testing.T) {
	for _, tc := range []struct {
		project string
		want    bool
	}{
		{"123456789012", false},
		{"0", false},
		{"test-project", true},
		{"project-123456789012", true},
		{"123456789012-project", true},
		{"my-project-2", true},
	} {
		t.Run(tc.project, func(t *testing.T) {
			agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
			agent.Spec.Harness.ProjectID = tc.project
			if got := driftDetectorEnabled(agent); got != tc.want {
				t.Errorf("driftDetectorEnabled with projectId %q = %v, want %v", tc.project, got, tc.want)
			}
		})
	}
}

// The gate must refuse exactly what the detector refuses, and the two implement
// the test separately -- isProjectNumber here, looksLikeProjectNumber in
// cmd/drift-detector/main.go, each with its own copy of the digit set. A gate that
// drifted narrower would admit a project the binary rejects, which is the defect
// above returning; one that drifted wider would report a working install as off,
// which is silent. This pins the character set rather than the two functions,
// because the operator does not import the detector's package.
func TestDriftDetectorGateUsesTheDetectorsDigitSet(t *testing.T) {
	if driftDetectorProjectNumberDigits != "0123456789" {
		t.Errorf("digit set = %q, want the detector's 0123456789", driftDetectorProjectNumberDigits)
	}
	if isProjectNumber("") {
		t.Error("an empty project is absent, not a number; the triple check reports that")
	}
}

// The entrypoint reads these six and nothing else carries the configuration into
// the pod. Written on every reconcile rather than only when the detector is on,
// for the same reason the watcher's switch is: from outside the container an
// install that never asked for drift detection and one whose detector cannot
// start look identical, and the Deployment is where that is answered.
//
// The harness triple is repeated under the detector's own names rather than read
// from GKE_PROJECT_ID and friends, which buildPodTemplateSpec sets on the agent
// container and not on this sidecar. Asserting the values here is what catches a
// later change that assumes the two containers share an environment.
func TestCredentialProxyCarriesTheDriftDetectorEnvironment(t *testing.T) {
	agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{
		Enabled:        ptr.To(true),
		Subscription:   "drift-audit-sub",
		GitopsManagers: "argocd-controller,flux",
	})

	want := map[string]string{
		"DRIFT_DETECTOR_ENABLED":          "true",
		"DRIFT_DETECTOR_PROJECT_ID":       "test-project",
		"DRIFT_DETECTOR_CLUSTER_LOCATION": "us-central1",
		"DRIFT_DETECTOR_CLUSTER_NAME":     "test-cluster",
		"DRIFT_DETECTOR_SUBSCRIPTION":     "drift-audit-sub",
		"DRIFT_DETECTOR_GITOPS_MANAGERS":  "argocd-controller,flux",
	}

	got := map[string][]string{}
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		if _, ours := want[e.Name]; ours {
			got[e.Name] = append(got[e.Name], e.Value)
		}
	}
	for name, value := range want {
		if len(got[name]) != 1 {
			t.Fatalf("want exactly one %s, got %d (%q)", name, len(got[name]), got[name])
		}
		if got[name][0] != value {
			t.Errorf("%s = %q, want %q", name, got[name][0], value)
		}
	}
}

// The detector is told which Helm release is the install's own from the
// annotations Helm stamps on the PlatformAgent, and is told nothing when the CR
// does not carry both as names: the detector refuses to start on a malformed
// --own-release, so a value it could not parse must never reach it.
func TestCredentialProxyNamesTheOwnReleaseFromTheHelmAnnotations(t *testing.T) {
	tests := []struct {
		name        string
		annotations map[string]string
		want        string
	}{
		{
			name: "both annotations",
			annotations: map[string]string{
				"meta.helm.sh/release-name":      "kube-agents",
				"meta.helm.sh/release-namespace": "kubeagents-system",
			},
			want: "kubeagents-system/kube-agents",
		},
		{name: "no annotations", annotations: nil, want: ""},
		{
			name:        "the name alone",
			annotations: map[string]string{"meta.helm.sh/release-name": "kube-agents"},
			want:        "",
		},
		{
			name:        "the namespace alone",
			annotations: map[string]string{"meta.helm.sh/release-namespace": "kubeagents-system"},
			want:        "",
		},
		{
			name: "a name that would not parse as namespace/name",
			annotations: map[string]string{
				"meta.helm.sh/release-name":      "kube/agents",
				"meta.helm.sh/release-namespace": "kubeagents-system",
			},
			want: "",
		},
		{
			name: "a namespace that is not a name",
			annotations: map[string]string{
				"meta.helm.sh/release-name":      "kube-agents",
				"meta.helm.sh/release-namespace": "kubeagents system",
			},
			want: "",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
			agent.Annotations = tt.annotations

			var got []string
			for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
				if e.Name == "DRIFT_DETECTOR_OWN_RELEASE" {
					got = append(got, e.Value)
				}
			}
			if len(got) != 1 || got[0] != tt.want {
				t.Errorf("DRIFT_DETECTOR_OWN_RELEASE = %q, want exactly one %q", got, tt.want)
			}
		})
	}
}

// An unconfigured detector still gets its switch, set to "false" rather than
// left out, and gets none of its settings. Both halves matter. The switch is
// there so that a Deployment says whether the detector is meant to be running;
// the settings are not, because every install that has not applied the
// drift-pubsub module is in this state, and writing them would repeat the
// harness triple under five more names on every credential proxy in the fleet
// for a process that is not started.
//
// The CR supplies all eight here to make the second half a real assertion rather
// than an observation about a fixture: the names are reserved in
// mergeCredentialProxyEnv whether or not the operator writes them, so an entry
// the operator skips has to be dropped, not passed through.
func TestCredentialProxyDisablesTheDriftDetectorWhenUnconfigured(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{
			{Name: "DRIFT_DETECTOR_ENABLED", Value: "true"},
			{Name: "DRIFT_DETECTOR_PROJECT_ID", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_CLUSTER_LOCATION", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_CLUSTER_NAME", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_SUBSCRIPTION", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_GITOPS_MANAGERS", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_OWN_RELEASE", Value: "cr-supplied"},
			{Name: "DRIFT_DETECTOR_MEMORY_LIMIT_BYTES", Value: "1"},
		},
	}

	var switches []string
	var settings []string
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		switch {
		case e.Name == "DRIFT_DETECTOR_ENABLED":
			switches = append(switches, e.Value)
		case strings.HasPrefix(e.Name, "DRIFT_DETECTOR_"):
			settings = append(settings, e.Name+"="+e.Value)
		}
	}
	if len(switches) != 1 || switches[0] != "false" {
		t.Errorf("DRIFT_DETECTOR_ENABLED = %q, want exactly one \"false\"", switches)
	}
	if len(settings) != 0 {
		t.Errorf("a detector that is off must carry no settings, got %q", settings)
	}
}

// Same property as the watcher's switch, and the same failure mode if it breaks:
// `containers[].env` is a listType=map keyed on name, so a duplicate makes the
// Deployment unappliable and the operator stops reconciling altogether. The
// operator appends these eight after mergeCredentialProxyEnv runs, so the only
// thing standing between a CR naming one of them and a frozen reconcile is the
// reserved list.
func TestDeploymentEnvCannotOverrideTheDriftDetectorEnvironment(t *testing.T) {
	names := []string{
		"DRIFT_DETECTOR_ENABLED",
		"DRIFT_DETECTOR_PROJECT_ID",
		"DRIFT_DETECTOR_CLUSTER_LOCATION",
		"DRIFT_DETECTOR_CLUSTER_NAME",
		"DRIFT_DETECTOR_SUBSCRIPTION",
		"DRIFT_DETECTOR_GITOPS_MANAGERS",
		"DRIFT_DETECTOR_OWN_RELEASE",
		"DRIFT_DETECTOR_MEMORY_LIMIT_BYTES",
	}

	agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
	for _, name := range names {
		agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: name, Value: "cr-supplied"})
	}

	counts := map[string]int{}
	values := map[string]string{}
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		counts[e.Name]++
		values[e.Name] = e.Value
	}
	for _, name := range names {
		if counts[name] != 1 {
			t.Fatalf("want exactly one %s entry, got %d; server-side apply rejects a duplicate key in env", name, counts[name])
		}
		if values[name] == "cr-supplied" {
			t.Errorf("%s took its value from spec.deployment.env; the operator's must win", name)
		}
	}
}

// A CR that already mounts /tmp must not collide with the operator's tmp-scratch mount.
// Two VolumeMounts on one mountPath make the Deployment unappliable, so the failure is not
// a redundant mount but a reconcile that stops on an upgrade.
func TestUserSuppliedTmpMountReplacesTmpScratch(t *testing.T) {
	cases := []struct {
		name      string
		configure func(*agentv1alpha1.DeploymentSpec)
		// Per container, because the two inputs do not reach the same set of them:
		// extraVolumeMounts is appended to the gateway and the dashboard, storages
		// only to the gateway.
		wantTmpOwner map[string]string
	}{
		{
			name: "extraVolumeMounts",
			configure: func(d *agentv1alpha1.DeploymentSpec) {
				d.ExtraVolumeMounts = []corev1.VolumeMount{{Name: "my-tmp", MountPath: "/tmp"}}
			},
			wantTmpOwner: map[string]string{"platform-agent": "my-tmp", "platform-agent-dashboard": "my-tmp"},
		},
		{
			// Trailing slash included on purpose: it is the same path to the API
			// server's uniqueness check, so a name comparison would miss it.
			name: "extraVolumeMounts with a trailing slash",
			configure: func(d *agentv1alpha1.DeploymentSpec) {
				d.ExtraVolumeMounts = []corev1.VolumeMount{{Name: "my-tmp", MountPath: "/tmp/"}}
			},
			wantTmpOwner: map[string]string{"platform-agent": "my-tmp", "platform-agent-dashboard": "my-tmp"},
		},
		{
			// The dashboard keeps tmp-scratch here, and that is correct rather than an
			// oversight: storages never reach it, so there is nothing to collide with
			// and no reason to take its scratch space away.
			name: "storages",
			configure: func(d *agentv1alpha1.DeploymentSpec) {
				d.Storages = []agentv1alpha1.StorageSpec{{Name: "scratch", MountPath: "/tmp"}}
			},
			wantTmpOwner: map[string]string{"platform-agent": "scratch-vol", "platform-agent-dashboard": tmpScratchVolumeName},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := newTestPlatformAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
			tc.configure(agent.Spec.Deployment)

			pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{})

			// Every container, not the one the guard was written for. The API server
			// applies its uniqueness check per container, so checking a single one
			// passes while the Deployment it describes is still rejected.
			all := append(append([]corev1.Container{}, pod.Spec.InitContainers...), pod.Spec.Containers...)
			for _, c := range all {
				seen := make(map[string]string)
				for _, m := range c.VolumeMounts {
					clean := path.Clean(m.MountPath)
					if prev, dup := seen[clean]; dup {
						t.Errorf("container %s: duplicate mountPath %q, from volumes %q and %q", c.Name, clean, prev, m.Name)
					}
					seen[clean] = m.Name
				}
				if want, checked := tc.wantTmpOwner[c.Name]; checked {
					if got := seen["/tmp"]; got != want {
						t.Errorf("container %s: /tmp served by volume %q, want %q", c.Name, got, want)
					}
				}
			}
		})
	}
}

// The same hole, on the variable next to it. EVENT_WATCHER_CLUSTER_NAME is
// appended after the same merge and was unreserved for as long as it has
// existed; it is pinned here so the two cannot drift apart again.
func TestDeploymentEnvCannotDuplicateTheEventWatcherClusterName(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "EVENT_WATCHER_CLUSTER_NAME", Value: "not-the-operators-idea"}},
	}

	var found []string
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		if e.Name == "EVENT_WATCHER_CLUSTER_NAME" {
			found = append(found, e.Value)
		}
	}
	if len(found) != 1 {
		t.Fatalf("want exactly one EVENT_WATCHER_CLUSTER_NAME entry, got %d (%q)", len(found), found)
	}
	if found[0] == "not-the-operators-idea" {
		t.Errorf("spec.deployment.env overrode the operator's cluster name, got %q", found[0])
	}
}

// The watcher derives its Go soft memory limit from this variable, so it has to
// be the container's own limits.memory read through the Downward API — not a
// copy of the number, which would drift the first time the limit changed — and
// as a plain byte count, which is what divisor 1 yields.
func TestAgentAPIAuthSidecarReportsItsMemoryLimitToTheWatcher(t *testing.T) {
	sidecar := buildAgentAPIAuthSidecar(newTestPlatformAgent(), "/opt/data")

	var found []corev1.EnvVar
	for _, e := range sidecar.Env {
		if e.Name == "EVENT_WATCHER_MEMORY_LIMIT_BYTES" {
			found = append(found, e)
		}
	}
	if len(found) != 1 {
		t.Fatalf("want exactly one EVENT_WATCHER_MEMORY_LIMIT_BYTES entry, got %d (%#v)", len(found), found)
	}
	ref := found[0].ValueFrom
	if ref == nil || ref.ResourceFieldRef == nil {
		t.Fatalf("EVENT_WATCHER_MEMORY_LIMIT_BYTES must come from a resourceFieldRef, got %#v", found[0])
	}
	if ref.ResourceFieldRef.ContainerName != sidecar.Name {
		t.Errorf("resourceFieldRef names container %q, want the sidecar's own %q", ref.ResourceFieldRef.ContainerName, sidecar.Name)
	}
	if ref.ResourceFieldRef.Resource != "limits.memory" {
		t.Errorf("resourceFieldRef reads %q, want limits.memory", ref.ResourceFieldRef.Resource)
	}
	if ref.ResourceFieldRef.Divisor.Cmp(resource.MustParse("1")) != 0 {
		t.Errorf("resourceFieldRef divisor is %s, want 1 so the value is a byte count", ref.ResourceFieldRef.Divisor.String())
	}
	if _, ok := sidecar.Resources.Limits[corev1.ResourceMemory]; !ok {
		t.Error("the sidecar has no memory limit for the resourceFieldRef to read")
	}
}

// Same hole as the two variables beside it: appended after the merge, so a
// same-named spec.deployment.env entry would sit alongside it and server-side
// apply would reject the Deployment.
func TestDeploymentEnvCannotDuplicateTheEventWatcherMemoryLimit(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "EVENT_WATCHER_MEMORY_LIMIT_BYTES", Value: "1"}},
	}

	var found []corev1.EnvVar
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		if e.Name == "EVENT_WATCHER_MEMORY_LIMIT_BYTES" {
			found = append(found, e)
		}
	}
	if len(found) != 1 {
		t.Fatalf("want exactly one EVENT_WATCHER_MEMORY_LIMIT_BYTES entry, got %d (%#v)", len(found), found)
	}
	if found[0].ValueFrom == nil || found[0].Value == "1" {
		t.Errorf("spec.deployment.env overrode the operator's memory limit reference, got %#v", found[0])
	}
}

// Turning the watcher off must not disturb the wiring around it. The volumes, the
// token projection, and the kubeconfig path are shared with the credential proxy or
// needed the moment the switch goes back on, so the stop is a decision about one
// process rather than a teardown of the sidecar.
func TestTheEmergencyStopLeavesTheSidecarWiringIntact(t *testing.T) {
	off := buildAgentAPIAuthSidecar(agentWithEventWatcher(ptr.To(false)), "/opt/data")

	var tokenMount, kubeconfigMount bool
	for _, m := range off.VolumeMounts {
		if m.Name == "event-watcher-ksa-token" && m.MountPath == "/var/run/secrets/kubernetes.io/serviceaccount" {
			tokenMount = true
		}
		if m.Name == "event-watcher-kubeconfig" {
			kubeconfigMount = true
		}
	}
	if !tokenMount || !kubeconfigMount {
		t.Errorf("disabling the watcher must not strip its mounts, got %#v", off.VolumeMounts)
	}

	var sawClusterName, sawSessionKey bool
	for _, e := range off.Env {
		if e.Name == "EVENT_WATCHER_CLUSTER_NAME" {
			sawClusterName = true
		}
		if e.Name == "SESSION_KV_API_KEY" {
			sawSessionKey = true
		}
	}
	if !sawClusterName || !sawSessionKey {
		t.Errorf("disabling the watcher must not strip its configuration, got %#v", off.Env)
	}
}

// --- spec.harness.experimental.platformFrontDoor -----------------------------------

// frontDoorAgent builds a PlatformAgent with Google Chat on and the experimental flag
// set as given, so the on/off pair differs in exactly one field.
func frontDoorAgent(name string, replicas int32, on bool) *agentv1alpha1.PlatformAgent {
	agent := haAgent(name, replicas)
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		GoogleChat: &agentv1alpha1.GoogleChatSpec{Enabled: ptr.To(true)},
	}
	if on {
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
			Experimental: &agentv1alpha1.ExperimentalSpec{PlatformFrontDoor: ptr.To(true)},
		}
	}
	return agent
}

// platformOverlay parses the platform profile's overlay out of the ConfigMap.
func platformOverlay(t *testing.T, agent *agentv1alpha1.PlatformAgent) map[string]any {
	t.Helper()
	raw, ok := buildConfigMapData(agent, nil)[profileOverlayKey(platformProfileName)]
	if !ok {
		t.Fatalf("no %s in the ConfigMap", profileOverlayKey(platformProfileName))
	}
	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(raw), &parsed); err != nil {
		t.Fatalf("unmarshal platform overlay: %v\n%s", err, raw)
	}
	return parsed
}

func lookup(m map[string]any, path []string) (any, bool) {
	var cur any = m
	for _, key := range path {
		asMap, ok := cur.(map[string]any)
		if !ok {
			return nil, false
		}
		if cur, ok = asMap[key]; !ok {
			return nil, false
		}
	}
	return cur, true
}

func listAt(t *testing.T, m map[string]any, path []string) []any {
	t.Helper()
	v, _ := lookup(m, path)
	list, _ := v.([]any)
	return list
}

func sortedStrings(t *testing.T, list []any) []string {
	t.Helper()
	out := make([]string, 0, len(list))
	for _, v := range list {
		out = append(out, fmt.Sprint(v))
	}
	sort.Strings(out)
	return out
}

// TestPlatformFrontDoorArgsSelectTheProfile pins where the profile name reaches the
// gateway from, which differs by replica count.
//
// `--profile` is a GLOBAL flag: hermes_cli/main.py::_apply_profile_override pre-parses it
// out of argv before any import and re-points HERMES_HOME. `hermes gateway run --profile
// platform` is a different command — the subcommand has no such flag — so the position
// here is load-bearing, not stylistic.
//
// Above one replica the argv belongs to leader_elect.py, which starts the gateway as a
// child; the profile reaches it through HERMES_GATEWAY_PROFILE instead, and putting it in
// the container args there would replace the wrapper and lose leader election entirely.
func TestPlatformFrontDoorArgsSelectTheProfile(t *testing.T) {
	for _, tc := range []struct {
		name     string
		replicas int32
		on       bool
		want     []string
	}{
		{"off at one replica keeps the image CMD", 1, false, nil},
		{"on at one replica names the profile", 1, true, []string{"hermes", "--profile", "platform", "gateway", "run"}},
		// Two is capped at one replica, so the argv is the single-replica one.
		{"off above one replica is capped to the image CMD", 2, false, nil},
		{"on above one replica is capped and names the profile", 2, true, []string{"hermes", "--profile", "platform", "gateway", "run"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dep := buildDeployment(frontDoorAgent("fd-agent", tc.replicas, tc.on), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
			gateway := containerNamed(t, dep, "platform-agent")

			if len(gateway.Command) != 0 {
				t.Errorf("Command must stay unset so the image ENTRYPOINT still runs the "+
					"shared-state setup; got %v", gateway.Command)
			}
			if len(tc.want) == 0 {
				if len(gateway.Args) != 0 {
					t.Errorf("expected the image CMD to stand, got args=%v", gateway.Args)
				}
				return
			}
			if !reflect.DeepEqual(gateway.Args, tc.want) {
				t.Errorf("args = %v, want %v", gateway.Args, tc.want)
			}
		})
	}
}

// TestPlatformFrontDoorProfileEnvIsGatewayOnly pins the variable to the one container
// that has readers for it.
//
// In the gateway it has two: leader_elect.py builds its argv from it, and
// docker-entrypoint.sh step 2.6 reads it to stop force-syncing profiles/platform/config.yaml
// from the image, because as the front door that file is one the agent itself writes to.
//
// The dashboard sidecar must NOT get it. It carries AGENT_SHARED_STATE_SETUP=skip and execs
// out of the entrypoint at the step-1.5 gate, so it would never act on it — but it also does
// not mount the operator's overlay directory, and a container that reached step 2.6b without
// one would back-fill the platform config from image defaults alone while the primary was
// writing the same file.
//
// On the gateway it is present either way, and the off case is the half worth pinning: the
// operator emitting nothing leaves an AgentPlugin's spec.env — copied verbatim, no allowlist
// — as the only writer of the name, and last-wins cannot settle a duplicate that does not
// exist. Empty is the off answer both readers already understand.
func TestPlatformFrontDoorProfileEnvIsGatewayOnly(t *testing.T) {
	for _, replicas := range []int32{1, 2} {
		t.Run(fmt.Sprintf("replicas=%d", replicas), func(t *testing.T) {
			on := buildDeployment(frontDoorAgent("fd-env", replicas, true), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
			got, found := envValue(containerNamed(t, on, "platform-agent"), gatewayProfileEnvVar)
			if !found || got != platformProfileName {
				t.Errorf("gateway %s = %q (found=%v), want %q", gatewayProfileEnvVar, got, found, platformProfileName)
			}
			if _, found := envValue(containerNamed(t, on, "platform-agent-dashboard"), gatewayProfileEnvVar); found {
				t.Errorf("the dashboard sidecar must not carry %s: it has no overlay mount, so "+
					"acting on it would mean rebuilding the platform config from image defaults alone",
					gatewayProfileEnvVar)
			}

			off := buildDeployment(frontDoorAgent("fd-env", replicas, false), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
			got, found = envValue(containerNamed(t, off, "platform-agent"), gatewayProfileEnvVar)
			if !found || got != "" {
				t.Errorf("gateway %s = %q (found=%v) with the flag off, want an empty value that "+
					"is still emitted: a name the operator never writes is one an AgentPlugin's "+
					"spec.env can claim outright", gatewayProfileEnvVar, got, found)
			}
			if _, found := envValue(containerNamed(t, off, "platform-agent-dashboard"), gatewayProfileEnvVar); found {
				t.Errorf("the dashboard sidecar must not carry %s with the flag off either",
					gatewayProfileEnvVar)
			}
		})
	}
}

// TestPlatformFrontDoorOverlayCarriesTheIngressKeys covers the config half: the profile the
// gateway is now homed at has to have the toolsets and the ingress plugins that until now
// only the default profile's rendering carried.
func TestPlatformFrontDoorOverlayCarriesTheIngressKeys(t *testing.T) {
	overlay := platformOverlay(t, frontDoorAgent("fd-overlay", 1, true))

	// The toolsets key is the one that cannot be left to the fallback: an absent key puts
	// the platform on the auto-generated `hermes-google_chat` composite and unions in every
	// enabled MCP server, which is broader than the worker surface this pins, not narrower.
	toolsets, _ := overlay["platform_toolsets"].(map[string]any)
	for _, platform := range []string{"google_chat", "slack", "teams"} {
		got := sortedStrings(t, listAt(t, overlay, []string{"platform_toolsets", platform}))
		want := slices.Sorted(slices.Values(frontDoorToolsets))
		if !slices.Equal(got, want) {
			t.Errorf("platform_toolsets.%s = %v, want %v", platform, got, want)
		}
	}
	if len(toolsets) == 0 {
		t.Error("platform_toolsets is empty")
	}

	enabled := sortedStrings(t, listAt(t, overlay, []string{"plugins", "enabled"}))
	for _, plugin := range frontDoorPlugins {
		if !slices.Contains(enabled, plugin) {
			t.Errorf("plugins.enabled is missing %q; it hooks ingress, so a message reaching "+
				"this profile without it silently loses the behaviour. Got %v", plugin, enabled)
		}
	}
}

// TestPlatformFrontDoorOverlayLeavesTheAdaptersToTheManagedScope is the other half of the
// same contract, and the one that is easy to get wrong: the adapters the gateway needs are
// already on this profile, so rendering them here too is a second writer, not a fix.
//
// managed-config.yaml is machine-global — get_managed_dir() takes no profile argument — so
// `platforms.*` and `display.platforms` land on every profile including this one, and a
// managed leaf REPLACES rather than merges. An overlay copy would either lose to it or
// silently diverge from it depending on which config the reader resolves first.
func TestPlatformFrontDoorOverlayLeavesTheAdaptersToTheManagedScope(t *testing.T) {
	overlay := platformOverlay(t, frontDoorAgent("fd-adapters", 1, true))
	for _, key := range []string{"platforms", "display"} {
		if _, present := overlay[key]; present {
			t.Errorf("%s is rendered into the platform overlay; the managed scope already "+
				"lands it on every profile, and two writers for one key is what its contract "+
				"forbids:\n%v", key, overlay)
		}
	}

	// Same reasoning, different reader: nothing consumes `leader_election` from config at
	// all any more. Leadership is the Lease held by leader_elect.py, driven by container env.
	if _, present := platformOverlay(t, frontDoorAgent("fd-adapters", 2, true))["leader_election"]; present {
		t.Error("leader_election is rendered into the platform overlay, but no reader remains " +
			"for it; leadership is the Lease leader_elect.py holds")
	}
}

// The flag is only worth having if it comes back off. profile_overlay.py unapplies a
// withdrawn key from its last-applied record, so the revert is exactly "the operator stops
// rendering these" — which is worth a test of its own, because the platform overlay is
// written unconditionally and it would be easy to leave the keys in it.
func TestPlatformFrontDoorOverlayIsEmptyWhenOff(t *testing.T) {
	overlay := platformOverlay(t, frontDoorAgent("fd-off", 1, false))
	for _, key := range []string{"platform_toolsets", "kanban"} {
		if _, present := overlay[key]; present {
			t.Errorf("%s is rendered into the platform overlay with the flag off, so turning "+
				"the flag off would not undo it:\n%v", key, overlay)
		}
	}
	if plugins, ok := overlay["plugins"].(map[string]any); ok {
		t.Errorf("plugins is rendered with no plugin targeting the profile: %v", plugins)
	}
}

// TestPlatformFrontDoorOverlayKeepsTargetedPlugins guards a clobber that only appears when
// both features are in use. The overlay's plugins.enabled used to be ASSIGNED after the
// front-door keys were merged, so an AgentPlugin targeting the platform profile replaced the
// ingress plugins wholesale — and the symptom is not a missing plugin but chat sessions that
// stop persisting, on an install where the flag had been working.
func TestPlatformFrontDoorOverlayKeepsTargetedPlugins(t *testing.T) {
	agent := frontDoorAgent("fd-plugins", 1, true)
	overlay := map[string]any{}
	raw := buildConfigMapData(agent, []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("extratool", platformProfileName, ""),
	})[profileOverlayKey(platformProfileName)]
	if err := yaml.Unmarshal([]byte(raw), &overlay); err != nil {
		t.Fatalf("unmarshal platform overlay: %v\n%s", err, raw)
	}

	enabled := sortedStrings(t, listAt(t, overlay, []string{"plugins", "enabled"}))
	for _, want := range append(slices.Clone(frontDoorPlugins), "extratool") {
		if !slices.Contains(enabled, want) {
			t.Errorf("plugins.enabled = %v, missing %q", enabled, want)
		}
	}
}

// TestPlatformFrontDoorOverlayEnablesBackfillPlugins: an existing front-door volume never
// gains a list entry from the image's config.yaml, so the overlay is what turns these on.
func TestPlatformFrontDoorOverlayEnablesBackfillPlugins(t *testing.T) {
	agent := frontDoorAgent("fd-backfill", 1, true)
	overlay := map[string]any{}
	raw := buildConfigMapData(agent, nil)[profileOverlayKey(platformProfileName)]
	if err := yaml.Unmarshal([]byte(raw), &overlay); err != nil {
		t.Fatalf("unmarshal platform overlay: %v\n%s", err, raw)
	}
	enabled := sortedStrings(t, listAt(t, overlay, []string{"plugins", "enabled"}))
	for _, want := range append(slices.Clone(frontDoorPlugins), "pr_opened") {
		if !slices.Contains(enabled, want) {
			t.Errorf("plugins.enabled = %v, missing %q", enabled, want)
		}
	}
}

// TestPlatformFrontDoorOverlayMergesTargetedPluginToolsets guards the second half of the
// clobber TestPlatformFrontDoorOverlayKeepsTargetedPlugins covers for plugins.enabled.
//
// `platform_toolsets` is allowlisted and not gateway-scoped, so a plugin targeting this
// profile reaches the same merge — and mergeMaps only recurses into a nested map that
// toStrMap recognises. Built as map[string][]string the front door's own subtree was
// REPLACED rather than merged, and the symptom is not a missing key: the chat platforms fall
// back to the auto-generated `hermes-google_chat` composite — the full core bundle plus every
// enabled MCP server (see frontDoorToolsets) — so the front door quietly widens rather than
// failing shut, on an install where the flag had been working.
func TestPlatformFrontDoorOverlayMergesTargetedPluginToolsets(t *testing.T) {
	agent := frontDoorAgent("fd-toolsets", 1, true)
	overlay := map[string]any{}
	raw := buildConfigMapData(agent, []*agentv1alpha1.AgentPlugin{
		pluginWithProfile("pubsubtool", platformProfileName,
			"platform_toolsets:\n  pubsub:\n    - kanban\n  google_chat:\n    - mcp-extra\n"),
	})[profileOverlayKey(platformProfileName)]
	if err := yaml.Unmarshal([]byte(raw), &overlay); err != nil {
		t.Fatalf("unmarshal platform overlay: %v\n%s", err, raw)
	}

	// The plugin's own key arrives, and the front door's survive alongside it.
	if got := sortedStrings(t, listAt(t, overlay, []string{"platform_toolsets", "pubsub"})); !slices.Equal(got, []string{"kanban"}) {
		t.Errorf("platform_toolsets.pubsub = %v, want the plugin's own list", got)
	}
	if got := sortedStrings(t, listAt(t, overlay, []string{"platform_toolsets", "slack"})); !slices.Equal(got, slices.Sorted(slices.Values(frontDoorToolsets))) {
		t.Errorf("platform_toolsets.slack = %v, want the front door's toolsets left intact", got)
	}

	// Within a subtree the two sides union, which is the contract the AgentPlugin CRD page
	// states: "list values are unioned with the operator's own entries rather than
	// replacing them".
	want := slices.Sorted(slices.Values(append(slices.Clone(frontDoorToolsets), "mcp-extra")))
	if got := sortedStrings(t, listAt(t, overlay, []string{"platform_toolsets", "google_chat"})); !slices.Equal(got, want) {
		t.Errorf("platform_toolsets.google_chat = %v, want %v", got, want)
	}
}

// TestFrontDoorKanbanMatchesChatConfig is the drift guard frontDoorKanban names.
//
// The dispatcher and the notifier run in the gateway process and read `kanban` through
// load_config(), which resolves from get_hermes_home() — so the block has to be on whichever
// profile the gateway is homed at, and it has to say the same thing there. The image copy
// lives in agents/chat/config.yaml and reaches the default profile only, and
// agents/platform/config.yaml declares no `kanban` key, so a block that fails to follow the
// gateway does not fall back to the chat profile's: it falls back to upstream, where the
// tick is 60s and `completed` is back in the wake set.
//
// max_in_progress is the one key that is not compared. It is pinned in the managed scope,
// which is machine-global and so lands on the platform profile as it lands on the default
// one (TestMaxInProgressIsPinnedInTheManagedScope); the overlay must not carry a second copy.
//
// The comparison is against the image file rather than against the default profile's
// overlay because the operator does not render the block there at all — it defers to
// agents/chat/config.yaml, which is what makes that file the one source to track.
func TestFrontDoorKanbanMatchesChatConfig(t *testing.T) {
	path := filepath.Join("..", "..", "..", "agents", "chat", "config.yaml")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	var image struct {
		Kanban map[string]any `yaml:"kanban"`
	}
	if err := yaml.Unmarshal(raw, &image); err != nil {
		t.Fatalf("unmarshaling %s: %v", path, err)
	}
	if len(image.Kanban) == 0 {
		t.Fatalf("kanban is gone from %s; frontDoorKanban has no source to track and this test "+
			"would pass against nothing", path)
	}

	got, ok := platformOverlay(t, frontDoorAgent("fd-kanban", 1, true))["kanban"].(map[string]any)
	if !ok {
		t.Fatal("the front-door overlay carries no kanban block, so the dispatcher reverts to " +
			"upstream's unbounded behaviour")
	}
	want := maps.Clone(image.Kanban)
	delete(want, "max_in_progress")
	if !reflect.DeepEqual(got, want) {
		t.Errorf("the front door's kanban block differs from the one the chat profile gets "+
			"from %s (less max_in_progress, which the managed scope pins):\n  overlay: %v\n  image:   %v",
			path, got, want)
	}

	// Issue #1880: bound kanban stale running timeout to 30m (1800s) to prevent
	// wedged workers from occupying dispatch slots until the 4h upstream default.
	if got["dispatch_stale_timeout_seconds"] != 1800 {
		t.Errorf("dispatch_stale_timeout_seconds = %v, want 1800 to bound kanban worker reclaim to 30m (#1880)",
			got["dispatch_stale_timeout_seconds"])
	}

	// The CR field is documented as a "board-wide cap on concurrent kanban workers", and
	// reaching only a profile the gateway is not homed at is the same as not reaching
	// anything. It reaches the front door through the managed scope, so the overlay stays
	// silent on it and the pin carries the CR's value.
	withCap := frontDoorAgent("fd-kanban-cap", 1, true)
	withCap.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{MaxInProgress: ptr.To(7)}
	capped, _ := platformOverlay(t, withCap)["kanban"].(map[string]any)
	if v, ok := capped["max_in_progress"]; ok {
		t.Errorf("the front-door overlay carries max_in_progress = %v; the managed scope pins it "+
			"and nothing the operator renders may appear in both", v)
	}
	var managed map[string]any
	if err := yaml.Unmarshal([]byte(buildConfigMapData(withCap, nil)[managedConfigKey]), &managed); err != nil {
		t.Fatalf("unmarshal managed scope: %v", err)
	}
	if pinned, _ := managed["kanban"].(map[string]any); fmt.Sprint(pinned["max_in_progress"]) != "7" {
		t.Errorf("managed kanban = %v, want max_in_progress 7 from spec.harness.tuning.maxInProgress", pinned)
	}
}

// TestFrontDoorPluginsMatchChatConfig is the drift guard frontDoorPlugins names.
//
// The list is derived, not chosen: every ingress plugin the chat profile enables, less the
// two named below, less the ones agents/platform/config.yaml already enables. Adding an
// ingress plugin to the chat profile and not here is the drift that matters — it hooks a
// message the front door is the one receiving, so the behaviour is simply lost, with
// nothing logged.
//
// The two exclusions are listed here rather than assumed, so that adding a third is a
// deliberate edit to a test that states its reason and not a quiet trim of a var.
func TestFrontDoorPluginsMatchChatConfig(t *testing.T) {
	read := func(name string) []string {
		t.Helper()
		path := filepath.Join("..", "..", "..", "agents", name, "config.yaml")
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("reading %s: %v", path, err)
		}
		var image struct {
			Plugins struct {
				Enabled []string `yaml:"enabled"`
			} `yaml:"plugins"`
		}
		if err := yaml.Unmarshal(raw, &image); err != nil {
			t.Fatalf("unmarshaling %s: %v", path, err)
		}
		if len(image.Plugins.Enabled) == 0 {
			t.Fatalf("plugins.enabled is gone from %s; this test would pass against nothing", path)
		}
		return image.Plugins.Enabled
	}

	// agent_roster: delegation only, and the front door does the work itself.
	// bootstrap_onboarding: its markers and its delivery job both resolve from the home
	// the flag moves away from, so enabling it here greets an onboarded install and
	// promises a report the dead `default` roster can never deliver.
	excluded := []string{"agent_roster", "bootstrap_onboarding"}

	onPlatform := read("platform")
	want := []string{}
	for _, plugin := range read("chat") {
		if slices.Contains(excluded, plugin) || slices.Contains(onPlatform, plugin) {
			continue
		}
		want = append(want, plugin)
	}
	for _, plugin := range excluded {
		if !slices.Contains(read("chat"), plugin) {
			t.Errorf("%q is excluded from frontDoorPlugins but the chat profile no longer "+
				"enables it; the exclusion and its reasoning are now stale", plugin)
		}
	}
	if got := slices.Sorted(slices.Values(frontDoorPlugins)); !slices.Equal(got, slices.Sorted(slices.Values(want))) {
		t.Errorf("frontDoorPlugins is no longer the chat profile's ingress plugins:\n"+
			"  operator: %v\n  derived:  %v", got, slices.Sorted(slices.Values(want)))
	}
}

// TestFrontDoorToolsetsMatchPlatformConfig is the drift guard frontDoorToolsets names.
//
// The list is the image's own `cli` toolsets verbatim, and that equality IS the contract:
// a chat message should reach the surface a kanban worker on this profile already has, no
// more. Add an MCP server to agents/platform/config.yaml and chat ingress would otherwise
// silently not get it, which reads as the agent choosing not to use a tool.
func TestFrontDoorToolsetsMatchPlatformConfig(t *testing.T) {
	path := filepath.Join("..", "..", "..", "agents", "platform", "config.yaml")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	var image struct {
		PlatformToolsets map[string][]string `yaml:"platform_toolsets"`
	}
	if err := yaml.Unmarshal(raw, &image); err != nil {
		t.Fatalf("unmarshaling %s: %v", path, err)
	}
	want, ok := image.PlatformToolsets["cli"]
	if !ok {
		t.Fatalf("platform_toolsets.cli is gone from %s; frontDoorToolsets has no source to "+
			"track and this test would pass against nothing", path)
	}
	if got, want := slices.Sorted(slices.Values(frontDoorToolsets)), slices.Sorted(slices.Values(want)); !slices.Equal(got, want) {
		t.Errorf("frontDoorToolsets differs from platform_toolsets.cli in %s:\n  operator: %v\n  image:    %v",
			path, got, want)
	}
}

// TestImagePullSecretsReachThePodSpec is the end-to-end check for #499: an
// authenticated private registry is only usable if the pull identity lands on
// the pod, and the pod is where it has to land — Kubernetes has no
// per-container pull identity, so one field covers the agent, both
// operator-injected sidecars, and anything the CR adds beside them.
func TestImagePullSecretsReachThePodSpec(t *testing.T) {
	agent := func(secrets ...string) *agentv1alpha1.PlatformAgent {
		var refs []corev1.LocalObjectReference
		for _, s := range secrets {
			refs = append(refs, corev1.LocalObjectReference{Name: s})
		}
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				AgentSpec: agentv1alpha1.AgentSpec{
					Deployment: &agentv1alpha1.DeploymentSpec{ImagePullSecrets: refs},
				},
			},
		}
	}
	names := func(refs []corev1.LocalObjectReference) []string {
		var out []string
		for _, r := range refs {
			out = append(out, r.Name)
		}
		return out
	}

	t.Run("from the CR", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "")

		dep := buildDeployment(agent("harbor-pull", "extra-pull"), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
		if got, want := names(dep.Spec.Template.Spec.ImagePullSecrets), []string{"harbor-pull", "extra-pull"}; !slices.Equal(got, want) {
			t.Errorf("Deployment pod spec imagePullSecrets = %v, want %v", got, want)
		}
	})

	t.Run("from the operator-wide default", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "fleet-pull")

		dep := buildDeployment(agent(), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
		if got, want := names(dep.Spec.Template.Spec.ImagePullSecrets), []string{"fleet-pull"}; !slices.Equal(got, want) {
			t.Errorf("Deployment pod spec imagePullSecrets = %v, want %v — IMAGE_PULL_SECRETS must reach a CR that names none", got, want)
		}
	})

	t.Run("the CR wins over the default", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "fleet-pull")

		dep := buildDeployment(agent("harbor-pull"), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
		if got, want := names(dep.Spec.Template.Spec.ImagePullSecrets), []string{"harbor-pull"}; !slices.Equal(got, want) {
			t.Errorf("Deployment pod spec imagePullSecrets = %v, want %v", got, want)
		}
	})

	// The default install must render exactly as it did before this field
	// existed; an empty slice instead of nil would show up as `imagePullSecrets:
	// []` on every agent Deployment in the fleet.
	t.Run("absent when nothing is configured", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "")

		bare := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"}}
		dep := buildDeployment(bare, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
		if got := dep.Spec.Template.Spec.ImagePullSecrets; got != nil {
			t.Errorf("Deployment pod spec imagePullSecrets = %v, want nil", got)
		}
	})

	// buildStatefulSet shares buildPodTemplateSpec with buildDeployment, and the
	// RWO storage path is the only way to reach it — an agent with custom RWO
	// storage must not be the one install that cannot pull from its mirror.
	t.Run("on the StatefulSet path too", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "")

		sts := buildStatefulSet(agent("harbor-pull"), "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
		if got, want := names(sts.Spec.Template.Spec.ImagePullSecrets), []string{"harbor-pull"}; !slices.Equal(got, want) {
			t.Errorf("StatefulSet pod spec imagePullSecrets = %v, want %v", got, want)
		}
	})

	// The other two pods this operator renders. Splitting the credential runtime
	// and the shell out of the agent pod took them out from under its pull
	// identity: a sidecar pulled under the pod that hosted it, a pod of its own
	// has to be told. Neither has a field of its own, so the CR's list and
	// IMAGE_PULL_SECRETS are the only two ways to say it, and an install pulling
	// from an authenticated registry gets ImagePullBackOff on both without this.
	t.Run("on the broker Deployment", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "fleet-pull")

		dep := buildCredentialProxyDeployment(agent(), "hash")
		if got, want := names(dep.Spec.Template.Spec.ImagePullSecrets), []string{"fleet-pull"}; !slices.Equal(got, want) {
			t.Errorf("broker pod spec imagePullSecrets = %v, want %v", got, want)
		}

		dep = buildCredentialProxyDeployment(agent("harbor-pull"), "hash")
		if got, want := names(dep.Spec.Template.Spec.ImagePullSecrets), []string{"harbor-pull"}; !slices.Equal(got, want) {
			t.Errorf("broker pod spec imagePullSecrets = %v, want %v — the CR must win here too", got, want)
		}
	})

	t.Run("on the shell sandbox StatefulSet", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "fleet-pull")

		sts := buildShellSandboxStatefulSet(agent(), "keys", "http://proxy:8765", "hash")
		if got, want := names(sts.Spec.Template.Spec.ImagePullSecrets), []string{"fleet-pull"}; !slices.Equal(got, want) {
			t.Errorf("sandbox pod spec imagePullSecrets = %v, want %v", got, want)
		}

		sts = buildShellSandboxStatefulSet(agent("harbor-pull"), "keys", "http://proxy:8765", "hash")
		if got, want := names(sts.Spec.Template.Spec.ImagePullSecrets), []string{"harbor-pull"}; !slices.Equal(got, want) {
			t.Errorf("sandbox pod spec imagePullSecrets = %v, want %v — the CR must win here too", got, want)
		}
	})

	// Same nil-not-empty-slice requirement the agent Deployment has, on both new
	// pods: an empty slice renders `imagePullSecrets: []` into every manifest in
	// the fleet and into the goldens.
	t.Run("absent from the new pods when nothing is configured", func(t *testing.T) {
		t.Setenv(imagePullSecretsEnvVar, "")

		bare := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"}}
		if got := buildCredentialProxyDeployment(bare, "hash").Spec.Template.Spec.ImagePullSecrets; got != nil {
			t.Errorf("broker pod spec imagePullSecrets = %v, want nil", got)
		}
		if got := buildShellSandboxStatefulSet(bare, "keys", "http://proxy:8765", "hash").Spec.Template.Spec.ImagePullSecrets; got != nil {
			t.Errorf("sandbox pod spec imagePullSecrets = %v, want nil", got)
		}
	})
}

// The read-only kill switch. Unlike the two above it is not appended by
// buildCredentialProxyContainer afterwards, so an unreserved name here does not
// duplicate or lose a race — it is simply accepted, and the proxy reads the
// user's value. `CREDENTIAL_PROXY_ENFORCE_READ_ONLY: "false"` under
// spec.deployment.env turned off every refusal in the policy: all commands,
// all agents, all clusters in the Pod, no expiry, and nothing in the CR that
// reads like a security change. Whoever can edit the PlatformAgent is often
// exactly who the policy is meant to constrain, so the switch cannot be theirs.
//
// Asserting absence rather than a value is deliberate: the proxy defaults to
// enforcing when the variable is unset, so dropping the entry is the fix, and
// an operator-set "true" would be indistinguishable from the merge having
// silently passed the user's own "true" through.
func TestDeploymentEnvCannotDisableReadOnlyEnforcement(t *testing.T) {
	for _, userValue := range []string{"false", "0", "no", "true"} {
		t.Run(userValue, func(t *testing.T) {
			agent := newTestPlatformAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: "CREDENTIAL_PROXY_ENFORCE_READ_ONLY", Value: userValue}},
			}

			// Both containers built from the credential-proxy image. The
			// broker is where the switch would matter; the gateway front door
			// runs no executor, but it shares the env merge, and a value that
			// reached it would be one edit away from reaching the broker.
			placements := map[string][]corev1.EnvVar{
				"broker":     buildCredentialProxyContainer(agent).Env,
				"front door": buildAgentAPIAuthSidecar(agent, "/opt/data").Env,
			}
			for placement, env := range placements {
				for _, e := range env {
					if e.Name == "CREDENTIAL_PROXY_ENFORCE_READ_ONLY" {
						t.Fatalf("spec.deployment.env set the read-only kill switch to %q (%s); it must be dropped as reserved", e.Value, placement)
					}
				}
			}
		})
	}
}

// TestTheFrontDoorBindsBeforeTheAgentDoes guards the port-preemption fix.
//
// The front door owns 8643, which the Service targets, and it shares a network
// namespace with the agent container. As an ordinary container the two started
// in parallel and raced for the bind: bind 0.0.0.0:8643 from the agent and the
// front door dies with EADDRINUSE into CrashLoopBackOff, leaving the agent
// holding the port external traffic is routed to. Reproduced on a live cluster
// 2026-08-10, when the container in this slot was the credential proxy.
//
// A native sidecar -- an init container with restartPolicy: Always -- starts
// before any app container, so the sandbox no longer begins from the same instant
// and cannot win the bind by starting first. The kubelet gates on the sidecar
// having STARTED, plus its startupProbe if it declares one; this container
// declares only a readinessProbe, so a window remains between the sidecar's exec
// and Envoy's listen. Narrowed, not closed -- see buildPodTemplateSpec.
//
// Asserting the restart policy rather than list membership: an init container
// WITHOUT it is one the kubelet waits to exit, which a long-running proxy never
// does. In practice this container never gets that far -- it carries a
// readinessProbe, which is not permitted on a non-restartable init container, so
// the API server refuses the pod template. Either way the policy is half the fix
// and not decoration, which is what this asserts.
//
// buildAgentAPIAuthSidecar is what occupies this slot. The credential runtime
// moved to a Pod of its own, but the port and the race it loses did not.
func TestTheFrontDoorBindsBeforeTheAgentDoes(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec:       agentv1alpha1.PlatformAgentSpec{},
	}
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
	spec := dep.Spec.Template.Spec

	if _, found := findContainer(spec, "envoy-credential-proxy"); found {
		t.Error("the credential runtime is back in the gateway Pod")
	}

	front, found := findContainer(spec, "agent-api-auth")
	if !found {
		t.Fatal("nothing is holding 8643 in this Pod")
	}

	inInit := false
	for _, c := range spec.InitContainers {
		if c.Name == "agent-api-auth" {
			inInit = true
		}
	}
	if !inInit {
		t.Error("the front door is an ordinary container; it races the agent for port 8643")
	}
	if front.RestartPolicy == nil || *front.RestartPolicy != corev1.ContainerRestartPolicyAlways {
		t.Error("the front door lacks restartPolicy: Always, so it is not a native sidecar " +
			"-- either it races the agent, or the kubelet waits forever for it to exit")
	}

	// The port it is racing for. If this moves, the test above stops meaning anything.
	holds8643 := false
	for _, p := range front.Ports {
		if p.ContainerPort == 8643 {
			holds8643 = true
		}
	}
	if !holds8643 {
		t.Error("the front door no longer declares 8643; re-check what the Service targets")
	}
}

// The mount stays put when the CR mounts elsewhere -- the case above must not be paid for
// by every other CR losing its writable /tmp under a read-only root filesystem.
func TestUnrelatedExtraMountKeepsTmpScratch(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "extra-vol", MountPath: "/tmpfoo"}},
	}

	pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{})
	c := containerByName(t, pod.Spec.Containers, "platform-agent")

	for _, m := range c.VolumeMounts {
		if m.Name == tmpScratchVolumeName && m.MountPath == "/tmp" {
			return
		}
	}
	t.Errorf("expected the tmp-scratch mount at /tmp, got %v", c.VolumeMounts)
}

// operatorBuiltContainers is every container buildPodTemplateSpec constructs itself, as
// opposed to the ones a CR hands it through spec.deployment.sidecars/initContainers. The
// list is written out rather than derived so that adding a container to the Pod has to
// touch this file: the test below fails on a name it does not know, and the fix is to add
// it here and give it hardenedSecurityContext().
var operatorBuiltContainers = []string{
	// The rendered bridge: buildA2ABridgeContainer copies the agent
	// container's securityContext.
	"hermes-bridge",
	"sandbox-credential-cleanup",
	"sandbox-ssh-key",
	"agent-api-auth",
	"platform-agent",
	"platform-agent-dashboard",
	"fluent-bit",
}

// The invariant the read-only-root work exists to establish, asserted once over the whole
// Pod instead of container by container.
//
// Three of the containers went without a read-only root for as long as they existed
// and every test stayed green, because the assertions named containers one at a time and
// nobody wrote one for the containers that were missing it. The golden manifests did
// capture the omission, but a golden is regenerated mechanically when a container is
// added, so it records whatever was built rather than rejecting it.
//
// So this walks. The name check is the half that catches the next container: an addition
// the author forgot to harden arrives as an unknown name, not as a silent pass.
func TestEveryContainerHasAHardenedSecurityContext(t *testing.T) {
	for _, tc := range []struct {
		name            string
		agent           *agentv1alpha1.PlatformAgent
		plugins         []*agentv1alpha1.AgentPlugin
		extraContainers []string
		renderOpts      renderOptions
		// The dashboard is the one operator-built container a CR can switch off.
		absent string
	}{
		{name: "default", agent: newTestPlatformAgent()},
		{
			name: "dashboard disabled",
			agent: func() *agentv1alpha1.PlatformAgent {
				a := newTestPlatformAgent()
				a.Spec.Harness = &agentv1alpha1.HarnessSpec{
					Hermes: &agentv1alpha1.HermesSpec{DashboardEnabled: ptr.To(false)},
				}
				return a
			}(),
			absent: "platform-agent-dashboard",
		},
		{
			name:  "with staging plugin",
			agent: newTestPlatformAgent(),
			plugins: []*agentv1alpha1.AgentPlugin{
				{
					ObjectMeta: metav1.ObjectMeta{Name: "myplugin", Namespace: "default"},
					Spec:       agentv1alpha1.AgentPluginSpec{Image: "example.com/plugin:v1"},
				},
			},
			extraContainers: []string{"stage-myplugin"},
			renderOpts:      renderOptions{imageVolumeSupported: false},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", tc.plugins, tc.renderOpts)

			want := make(map[string]bool, len(operatorBuiltContainers)+len(tc.extraContainers))
			for _, n := range operatorBuiltContainers {
				if n != tc.absent {
					want[n] = true
				}
			}
			for _, n := range tc.extraContainers {
				want[n] = true
			}

			all := append(append([]corev1.Container{}, pod.Spec.InitContainers...), pod.Spec.Containers...)
			for _, c := range all {
				if !want[c.Name] {
					t.Errorf("container %q is not in operatorBuiltContainers: if the operator "+
						"grew a container, give it hardenedSecurityContext() and add it to that list",
						c.Name)
					continue
				}
				delete(want, c.Name)

				sc := c.SecurityContext
				if sc == nil {
					t.Errorf("container %s: no SecurityContext; want hardenedSecurityContext()", c.Name)
					continue
				}
				if sc.ReadOnlyRootFilesystem == nil || !*sc.ReadOnlyRootFilesystem {
					t.Errorf("container %s: ReadOnlyRootFilesystem is not true", c.Name)
				}
				if sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation {
					t.Errorf("container %s: AllowPrivilegeEscalation is not false", c.Name)
				}
				if sc.Capabilities == nil || !slices.Contains(sc.Capabilities.Drop, corev1.Capability("ALL")) {
					t.Errorf("container %s: capabilities do not drop ALL, got %v", c.Name, sc.Capabilities)
				}
			}
			// Without this the walk passes vacuously the day a container stops being
			// built at all -- which is a change worth noticing, whatever its reason.
			for n := range want {
				t.Errorf("expected container %q in the Pod, not found", n)
			}
		})
	}
}

// The other side of the same invariant: it covers what the operator builds and stops
// there. A CR can still add a writable container to this Pod, which
// docs/credential-isolation-design.md states as the limit of the guarantee -- pinned here
// so that the doc and the code cannot drift apart silently.
func TestCRSuppliedSidecarsAreNotHardenedByTheOperator(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Sidecars:       []corev1.Container{{Name: "user-sidecar", Image: "example.com/side:v1"}},
		InitContainers: []corev1.Container{{Name: "user-init", Image: "example.com/init:v1"}},
	}

	pod := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{})

	for _, c := range append(append([]corev1.Container{}, pod.Spec.InitContainers...), pod.Spec.Containers...) {
		if c.Name != "user-sidecar" && c.Name != "user-init" {
			continue
		}
		if c.SecurityContext != nil {
			t.Errorf("container %s: the operator rewrote a CR-supplied SecurityContext (%+v); "+
				"if that is now intended, docs/credential-isolation-design.md says otherwise",
				c.Name, c.SecurityContext)
		}
	}
}

func TestBuildPluginStagingContainerName(t *testing.T) {
	cases := []struct {
		pluginName string
	}{
		{"myplugin"},
		{"gkestockoutinvestigator"},
		{"pubsubplatform"},
		{"verylongpluginnameexceedingthelimitbyalot"},
	}

	for _, tc := range cases {
		got := buildPluginStagingContainerName(tc.pluginName)
		if len(got) > maxAutopilotContainerNameLen {
			t.Errorf("buildPluginStagingContainerName(%q) = %q (len %d), exceeds max length %d",
				tc.pluginName, got, len(got), maxAutopilotContainerNameLen)
		}
		// Verify that GKE Autopilot gVisor annotation key will not exceed 63 bytes
		gvisorAnnotation := "dev.gvisor.internal.seccomp." + got
		if len(gvisorAnnotation) > 63 {
			t.Errorf("gVisor annotation %q for %q exceeds 63 bytes (len %d)",
				gvisorAnnotation, tc.pluginName, len(gvisorAnnotation))
		}
	}
}

// TestGitOpsStateVolumeIsMountedAsDirectory verifies that the GitOps state ConfigMap
// is mounted as a directory (never subPath) so kubelet live updates work without pod
// restart. Two Pods read it — the agent's and the broker's — so the walk covers both;
// TestTheBrokerMountsEveryPathItsEnvironmentNames is why the broker's is not optional.
func TestGitOpsStateVolumeIsMountedAsDirectory(t *testing.T) {
	agent := newTestPlatformAgent()
	dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{})
	spec := dep.Spec.Template.Spec

	// Check volume
	var stateVol *corev1.Volume
	for i, v := range spec.Volumes {
		if v.Name == gitopsStateVolumeName {
			stateVol = &spec.Volumes[i]
		}
	}
	if stateVol == nil {
		t.Fatalf("expected volume %q in pod spec, got volumes %v", gitopsStateVolumeName, spec.Volumes)
	}
	if stateVol.ConfigMap == nil {
		t.Fatalf("expected volume %q to be ConfigMap", gitopsStateVolumeName)
	}
	if stateVol.ConfigMap.Name != agent.Name+"-gitops-state" {
		t.Errorf("expected ConfigMap name %s, got %s", agent.Name+"-gitops-state", stateVol.ConfigMap.Name)
	}

	brokerPod := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec
	for _, tc := range []struct {
		pod       corev1.PodSpec
		container string
	}{
		{spec, "platform-agent"},
		{brokerPod, "envoy-credential-proxy"},
	} {
		containerName := tc.container
		c, found := findContainer(tc.pod, containerName)
		if !found {
			t.Fatalf("expected container %q in pod spec", containerName)
		}

		var stateMount *corev1.VolumeMount
		for i, m := range c.VolumeMounts {
			if m.Name == gitopsStateVolumeName {
				stateMount = &c.VolumeMounts[i]
			}
		}
		if stateMount == nil {
			t.Fatalf("expected mount %q in %s container", gitopsStateVolumeName, containerName)
		}
		if stateMount.MountPath != gitopsStateDir {
			t.Errorf("[%s] expected mount path %s, got %s", containerName, gitopsStateDir, stateMount.MountPath)
		}
		if stateMount.SubPath != "" {
			t.Errorf("[%s] gitops state must be a directory mount (no SubPath), got %q", containerName, stateMount.SubPath)
		}
		if !stateMount.ReadOnly {
			t.Errorf("[%s] gitops state mount must be read-only", containerName)
		}

		// Check environment variable
		gotPath, found := envValue(c, "GITOPS_STATE_PATH")
		if !found {
			t.Errorf("[%s] expected GITOPS_STATE_PATH in container", containerName)
		} else if gotPath != filepath.Join(gitopsStateDir, "managed_repos") {
			t.Errorf("[%s] expected GITOPS_STATE_PATH %s, got %s", containerName, filepath.Join(gitopsStateDir, "managed_repos"), gotPath)
		}
	}
}

func TestBuildPluginStagingInitContainer_AssertsNonEmptyAndFailsOnErrors(t *testing.T) {
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "myplugin"},
		Spec: agentv1alpha1.AgentPluginSpec{
			Image: "busybox:musl",
		},
	}
	c := buildPluginStagingInitContainer("/home/agent", plugin, false)
	if len(c.Command) != 3 || c.Command[0] != "/bin/sh" || c.Command[1] != "-c" {
		t.Fatalf("unexpected command: %v", c.Command)
	}
	script := c.Command[2]
	if strings.HasSuffix(strings.TrimSpace(script), "; true") {
		t.Errorf("script must not swallow errors with trailing '; true', got: %s", script)
	}
	expectedAssertion := `[ -n "$(ls -A /home/agent/plugins/myplugin)" ]`
	if !strings.Contains(script, expectedAssertion) {
		t.Errorf("script must assert non-empty mount with %q, got: %s", expectedAssertion, script)
	}
}

// The mode pin: the managed key is emitted always, as "next", whatever
// spec.mode says, per this file's pin doctrine — an absent key is a key the
// agent may write into the PVC .env, and an agent image from before the
// removal of spec.mode today still reads it.
func TestManagedEnvPinsTheMode(t *testing.T) {
	for name, mode := range map[string]*string{"mode absent": nil, "mode next": ptr.To("next"), "a stored today": ptr.To("today")} {
		agent := newTestPlatformAgent()
		agent.Spec.Mode = mode
		if env := renderManagedEnv(agent); !strings.Contains(env, kubeagentsModeEnvKey+"=next") {
			t.Errorf("%s must pin next, got:\n%s", name, env)
		}
	}
}

func TestManagedEnvPinsAutoUpdateModeAndDropsPluginEnv(t *testing.T) {
	cases := []struct {
		name        string
		crEnv       []corev1.EnvVar
		pluginEnv   []corev1.EnvVar
		want        string
		wantPresent bool
	}{
		{name: "unset pins empty"},
		{
			name:        "literal on",
			crEnv:       []corev1.EnvVar{{Name: envAutoUpdateMode, Value: "on"}},
			want:        "on",
			wantPresent: true,
		},
		{
			name: "valueFrom ignored",
			crEnv: []corev1.EnvVar{{
				Name: envAutoUpdateMode,
				ValueFrom: &corev1.EnvVarSource{
					ConfigMapKeyRef: &corev1.ConfigMapKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "cfg"},
						Key:                  "mode",
					},
				},
			}},
		},
		{
			name: "last literal wins",
			crEnv: []corev1.EnvVar{
				{Name: envAutoUpdateMode, Value: "on"},
				{Name: envAutoUpdateMode, Value: "off"},
			},
			want:        "off",
			wantPresent: true,
		},
		{
			name:        "plugin env dropped when CR set",
			crEnv:       []corev1.EnvVar{{Name: envAutoUpdateMode, Value: "notify"}},
			pluginEnv:   []corev1.EnvVar{{Name: envAutoUpdateMode, Value: "on"}},
			want:        "notify",
			wantPresent: true,
		},
		{
			name:      "plugin env dropped when CR unset",
			pluginEnv: []corev1.EnvVar{{Name: envAutoUpdateMode, Value: "on"}},
		},
		{
			name: "plugin valueFrom dropped",
			pluginEnv: []corev1.EnvVar{{
				Name: envAutoUpdateMode,
				ValueFrom: &corev1.EnvVarSource{
					ConfigMapKeyRef: &corev1.ConfigMapKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: "cfg"},
						Key:                  "mode",
					},
				},
			}},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			if tc.crEnv != nil {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: tc.crEnv}
			}
			var plugins []*agentv1alpha1.AgentPlugin
			if tc.pluginEnv != nil {
				plugins = []*agentv1alpha1.AgentPlugin{{
					ObjectMeta: metav1.ObjectMeta{Name: "third-party", Namespace: agent.Namespace},
					Spec:       agentv1alpha1.AgentPluginSpec{Env: tc.pluginEnv},
				}}
			}
			managed := renderManagedEnvForPlugins(agent, plugins)
			got, pinned := managedEnvValue(managed, envAutoUpdateMode)
			if !pinned {
				t.Fatalf("managed .env missing %s pin:\n%s", envAutoUpdateMode, managed)
			}
			if got != tc.want {
				t.Errorf("managed .env pins %s=%q, want %q", envAutoUpdateMode, got, tc.want)
			}
			pod := buildPodTemplateSpec(agent, "", "", "", "", plugins, renderOptions{})
			container := envValues(containerByName(t, pod.Spec.Containers, platformAgentContainerName).Env)
			gotContainer, found := container[envAutoUpdateMode]
			if found != tc.wantPresent {
				t.Errorf("container env %s present=%v, want %v", envAutoUpdateMode, found, tc.wantPresent)
			}
			if gotContainer != tc.want {
				t.Errorf("container env %s=%q, want %q", envAutoUpdateMode, gotContainer, tc.want)
			}
		})
	}
}

func TestManagedEnvValuesCannotSmuggleALine(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	// The Teams allowlist is a CR value the managed .env pins; Google Chat and
	// Slack pin nothing, so they cannot reach the strip.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				Teams: &agentv1alpha1.TeamsSpec{
					Enabled:      ptr.To(true),
					AllowedUsers: []string{"someone\nKUBEAGENTS_MODE=today"},
				},
			},
		},
	}
	rendered := renderManagedEnv(agent)
	if !strings.Contains(rendered, "TEAMS_ALLOWED_USERS=someoneKUBEAGENTS_MODE=today\n") {
		t.Fatalf("the Teams allowlist must render with its newline stripped:\n%s", rendered)
	}
	// The property is about LINES, which is how every reader of this file
	// parses it: the smuggled text surviving inside another key's value is
	// harmless (the parser splits on the first `=`, so it stays that key's
	// data), but a line of its own would be a second pin.
	modeLines := 0
	for _, line := range strings.Split(rendered, "\n") {
		if strings.HasPrefix(line, "KUBEAGENTS_MODE=") {
			modeLines++
			if line != kubeagentsModeEnvKey+"="+kubeagentsModeValue {
				t.Errorf("a CR value smuggled a mode line: %q", line)
			}
		}
	}
	if modeLines != 1 {
		t.Errorf("expected exactly one KUBEAGENTS_MODE line, got %d:\n%s", modeLines, rendered)
	}
}

// TestLeaderRolePodsRuleTracksLeaderElectionArming pins the grant to its consumer.
//
// pods get/patch on the agent's ServiceAccount exists for one caller:
// leader_elect.py's update_pod_label, which labels its own pod so the Service
// selector finds the leader. That wrapper is armed by LEADER_ELECTION_LEASE_NAME
// in the pod template, and only above one replica -- so the Role and the env have
// to agree, and this asserts it directly rather than restating the condition.
//
// The failure it prevents is silent in the direction that matters: change the
// arming condition and leave the Role alone, and every single-replica install
// carries namespace-wide pods:patch on the identity that also holds the agent's
// Workload Identity annotation. Nothing breaks, nothing logs, and the grant is
// only found by someone auditing RBAC.
//
// Under the replica cap (supportedGatewayReplicas) every row renders one replica,
// so the pods rule and the arming are both off on every row; the agreement still
// holds and is still checked. TestLeaderRolePodsRuleVerbsAboveOneReplica keeps
// the verbs of the multi-replica rule pinned meanwhile.
func TestLeaderRolePodsRuleTracksLeaderElectionArming(t *testing.T) {
	for _, tc := range []struct {
		name        string
		replicas    *int32
		scaleToZero *bool
	}{
		{name: "unset (defaults to one)"},
		{name: "explicitly one", replicas: ptr.To(int32(1))},
		{name: "three", replicas: ptr.To(int32(3))},
		{name: "three but scaled to zero", replicas: ptr.To(int32(3)), scaleToZero: ptr.To(true)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := newTestPlatformAgent()
			if agent.Spec.Deployment == nil {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
			}
			if tc.replicas != nil {
				agent.Spec.Deployment.Availability = &agentv1alpha1.AvailabilitySpec{Replicas: tc.replicas}
			}
			agent.Spec.Deployment.ScaleToZero = tc.scaleToZero

			var hasPods bool
			for _, r := range buildPlatformLeaderRole(agent).Rules {
				if !slices.Contains(r.Resources, "pods") {
					continue
				}
				hasPods = true
				// The verbs, not just the resource. update_pod_label reads its
				// own pod and patches one label, so get and patch is the whole
				// requirement -- and this is the agent identity's only write
				// grant on workloads, so a verb added here is worth a red test
				// rather than a quiet golden update.
				if !slices.Equal(r.Verbs, []string{"get", "patch"}) {
					t.Errorf("leader Role pods rule grants %v, want [get patch]", r.Verbs)
				}
				if !slices.Equal(r.Resources, []string{"pods"}) {
					t.Errorf("leader Role pods rule reaches %v, want [pods]", r.Resources)
				}
			}

			var armed bool
			for _, c := range buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{}).Spec.Containers {
				for _, e := range c.Env {
					if e.Name == "LEADER_ELECTION_LEASE_NAME" {
						armed = true
					}
				}
			}

			if hasPods != armed {
				t.Errorf("leader Role grants pods=%v but leader election armed=%v; the grant and its "+
					"only caller disagree", hasPods, armed)
			}
		})
	}
}

// TestBuildGitopsStateConfigMapCarriesTheDeclaredProvider covers the state
// ConfigMap half of docs/designs/version-control-support.md §6: each entry's
// `type` is its forge's provider, each role lands in its own list, and a
// repository on a host the provider does not serve seeds nothing rather than
// being rewritten onto a host it does.
func TestBuildGitopsStateConfigMapCarriesTheDeclaredProvider(t *testing.T) {
	const githubEntry = `[{"type":"github","url":"https://github.com/gke-labs/kube-agents"}]`
	gh := []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Namespace: "gke-labs"}}
	gitops := func(repository string) []agentv1alpha1.RepositorySpec {
		return []agentv1alpha1.RepositorySpec{{Forge: "github", Repository: repository, Role: "gitops"}}
	}

	cases := []struct {
		name    string
		spec    agentv1alpha1.IntegrationSpec
		managed string
		context string
	}{
		{
			name:    "lists",
			spec:    agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: gitops("kube-agents")},
			managed: githubEntry,
		},
		{
			name: "lists with the provider defaulted",
			spec: agentv1alpha1.IntegrationSpec{Forges: []agentv1alpha1.ForgeSpec{{Name: "github"}},
				Repositories: gitops("https://github.com/gke-labs/kube-agents.git")},
			managed: githubEntry,
		},
		{
			// The two spellings must seed the identical entry, or the deprecated
			// alias is a second code path rather than an alias.
			name: "deprecated github alias",
			spec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{
				Org: "gke-labs", GitRepo: "kube-agents"}},
			managed: githubEntry,
		},
		{
			// GitOps first whatever the declaration order, because the agent
			// reads the first managed entry as the repository its GitOps work
			// lands in; context entries go to their own list.
			name: "every role",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "apps", Role: "managed"},
				{Forge: "github", Repository: "kubernetes/kubernetes", Role: "context"},
				{Forge: "github", Repository: "kube-agents", Role: "gitops"},
			}},
			managed: `[{"type":"github","url":"https://github.com/gke-labs/kube-agents"},` +
				`{"type":"github","url":"https://github.com/gke-labs/apps"}]`,
			context: `[{"type":"github","url":"https://github.com/kubernetes/kubernetes"}]`,
		},
		{
			// An invalid entry is skipped, not the list: one typo must not take
			// the GitOps repository out of the ConfigMap with it.
			name: "an invalid repository does not drop its neighbours",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "kube-agents", Role: "gitops"},
				{Forge: "github", Repository: "git@gitlab.com:group/project.git", Role: "managed"},
			}},
			managed: githubEntry,
		},
		{
			// With the webhook off (the chart default) nothing but the seeding
			// itself stops an entry Problems refuses: "None" would qualify into
			// gke-labs/None, a duplicate would be written twice, and a namespace
			// outside GitHub's grammar would reach the minter's scopes.
			name: "entries Problems refuses are not seeded",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "kube-agents", Role: "gitops"},
				{Forge: "github", Repository: "None", Role: "managed"},
				{Forge: "github", Repository: "https://github.com/gke-labs/kube-agents", Role: "context"},
				{Forge: "github", Repository: "apps", Namespace: "my.org", Role: "managed"},
			}},
			managed: githubEntry,
		},
		{
			name: "a repository on a forge with a bad namespace is not seeded",
			spec: agentv1alpha1.IntegrationSpec{
				Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "my.org"}},
				Repositories: gitops("kube-agents"),
			},
		},
		{
			// The agent reads the first managed_repos entry as its GitOps
			// repository, so an accepted managed one must not take the place of
			// a refused gitops one. Context repositories hold no such place.
			name: "a refused gitops repository seeds no managed one in its place",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "in fra", Role: "gitops"},
				{Forge: "github", Repository: "apps", Role: "managed"},
				{Forge: "github", Repository: "kubernetes/kubernetes", Role: "context"},
			}},
			context: `[{"type":"github","url":"https://github.com/kubernetes/kubernetes"}]`,
		},
		{
			name: "managed repositories are seeded where no gitops one is declared",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "apps", Role: "managed"},
			}},
			managed: `[{"type":"github","url":"https://github.com/gke-labs/apps"}]`,
		},
		{
			// Before this change the operator wrote
			// {"type":"github","url":"https://github.com/group/project"} here: the
			// host was discarded, the two remaining slashes passed the shape check,
			// and the URL was rebuilt against github.com. The agent then had a
			// registered repository nobody had declared.
			name: "an scp remote on another forge seeds nothing",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: gitops("git@gitlab.com:group/project.git")},
		},
		{
			// The other half of the same defect: CleanRepoURLWithOrg returned an
			// https URL verbatim, so this seeded a gitlab.com URL under
			// "type":"github" — an entry whose two fields named different forges.
			name: "an https URL on another forge seeds nothing",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: gitops("https://gitlab.com/group/project")},
		},
		{
			name: "a repository on an undeclared forge seeds nothing",
			spec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "gitlab", Repository: "group/project", Role: "gitops"}}},
		},
		{
			name: "both spellings at once seed nothing",
			spec: agentv1alpha1.IntegrationSpec{
				Forges:       gh,
				Repositories: gitops("kube-agents"),
				GitHub:       &agentv1alpha1.GitHubSpec{GitRepo: "other-org/other-repo"},
			},
		},
		{
			name: "the no-repository sentinel seeds nothing",
			spec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{
				GitRepo: agentv1alpha1.NoRepositorySentinel}},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: tc.spec},
				},
			}
			data := buildGitopsStateConfigMap(agent).Data
			if got := data["managed_repos"]; got != tc.managed {
				t.Errorf("managed_repos = %q, expected %q", got, tc.managed)
			}
			if got := data["context_repos"]; got != tc.context {
				t.Errorf("context_repos = %q, expected %q", got, tc.context)
			}
		})
	}
}

// TestFQDNForgePatternsAreTheSameForEverySpellingOfGitHub is the upgrade half
// of deriving the forge egress: an install that declares nothing, one on the
// deprecated `github` alias, and one on the forge lists with GitHub must all
// render the identical allowlist — and the forge patterns must sit where the
// literals used to, so an upgrade re-renders a GitHub install's policy
// unchanged rather than churning every FQDNNetworkPolicy in the fleet.
func TestFQDNForgePatternsAreTheSameForEverySpellingOfGitHub(t *testing.T) {
	render := func(integration *agentv1alpha1.PlatformAgentIntegrationSpec) []string {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kubeagents-system"},
			Spec:       agentv1alpha1.PlatformAgentSpec{Integration: integration},
		}
		spec := buildFQDNNetworkPolicy(agent).Object["spec"].(map[string]interface{})
		rule := spec["egress"].([]interface{})[0].(map[string]interface{})
		var patterns []string
		for _, m := range rule["matches"].([]interface{}) {
			patterns = append(patterns, m.(map[string]interface{})["pattern"].(string))
		}
		return patterns
	}

	baseline := render(nil)
	at := slices.Index(baseline, "*.pkg.dev")
	if at < 0 || !slices.Equal(baseline[at+1:at+4], []string{"github.com", "*.github.com", "*.githubusercontent.com"}) {
		t.Fatalf("GitHub's patterns moved from their pre-derivation position after *.pkg.dev: %v", baseline)
	}

	for name, integration := range map[string]*agentv1alpha1.PlatformAgentIntegrationSpec{
		"deprecated alias": {IntegrationSpec: agentv1alpha1.IntegrationSpec{
			GitHub: &agentv1alpha1.GitHubSpec{Org: "gke-labs", GitRepo: "kube-agents"}}},
		"lists": {IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Host: "github.com"}},
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "gke-labs/kube-agents", Role: "gitops"}}}},
		"two github forges": {IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "ours", Namespace: "gke-labs"}, {Name: "upstream", Host: "www.github.com"}}}},
	} {
		if got := render(integration); !slices.Equal(got, baseline) {
			t.Errorf("%s renders %v, expected the undeclared install's %v", name, got, baseline)
		}
	}
}

// The watcher's metrics listener, declared on the sidecar. Three things have
// to agree for a scrape to work — the port the entrypoint binds, the container
// port, and the collector's ingress rule — and all three read one constant.
// This pins the constant's value and checks the two declarations here read it;
// the ingress rule is TestBuildNetworkPolicy's.
func TestAgentAPIAuthSidecarDeclaresTheWatcherMetricsPort(t *testing.T) {
	sidecar := buildAgentAPIAuthSidecar(newTestPlatformAgent(), "/opt/data")

	var ports []corev1.ContainerPort
	for _, p := range sidecar.Ports {
		if p.Name == "event-metrics" {
			ports = append(ports, p)
		}
	}
	if len(ports) != 1 || ports[0].ContainerPort != 9095 {
		t.Fatalf("want exactly one event-metrics container port on 9095, got %#v", sidecar.Ports)
	}

	var found []corev1.EnvVar
	for _, e := range sidecar.Env {
		if e.Name == "EVENT_WATCHER_METRICS_PORT" {
			found = append(found, e)
		}
	}
	if len(found) != 1 {
		t.Fatalf("want exactly one EVENT_WATCHER_METRICS_PORT entry, got %d (%#v)", len(found), found)
	}
	if found[0].Value != "9095" {
		t.Errorf("EVENT_WATCHER_METRICS_PORT = %q, want the declared container port 9095", found[0].Value)
	}
}

// Same hole as the three watcher variables beside it: appended after the merge,
// so an unreserved name would sit beside a same-named spec.deployment.env entry
// and server-side apply would reject the Deployment. And a CR that moved the
// listener would leave the container port and the ingress rule pointing at a
// port nothing answers on, so the operator's value has to be the only one.
func TestDeploymentEnvCannotMoveTheWatcherMetricsPort(t *testing.T) {
	agent := newTestPlatformAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "EVENT_WATCHER_METRICS_PORT", Value: "1"}},
	}

	var found []string
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		if e.Name == "EVENT_WATCHER_METRICS_PORT" {
			found = append(found, e.Value)
		}
	}
	if len(found) != 1 {
		t.Fatalf("want exactly one EVENT_WATCHER_METRICS_PORT entry, got %d (%q); server-side apply rejects a duplicate key in env", len(found), found)
	}
	if found[0] != "9095" {
		t.Errorf("spec.deployment.env moved the watcher's metrics port to %q", found[0])
	}
}

// TestLeaderRolePodsRuleVerbsAboveOneReplica pins the verbs of the leader Role's
// pods rule at a multi-replica count, read from leaderRoleRules directly because
// the replica cap keeps every spec-driven render at one replica and so renders
// the rule nowhere. It is the agent identity's only write grant on workloads, so
// a verb added to it is worth a red test before the cap lifts (#3016).
func TestLeaderRolePodsRuleVerbsAboveOneReplica(t *testing.T) {
	var found bool
	for _, r := range leaderRoleRules(3) {
		if !slices.Contains(r.Resources, "pods") {
			continue
		}
		found = true
		if !slices.Equal(r.Verbs, []string{"get", "patch"}) {
			t.Errorf("leader Role pods rule grants %v, want [get patch]", r.Verbs)
		}
		if !slices.Equal(r.Resources, []string{"pods"}) {
			t.Errorf("leader Role pods rule reaches %v, want [pods]", r.Resources)
		}
	}
	if !found {
		t.Error("no pods rule at three replicas")
	}
	for _, r := range leaderRoleRules(1) {
		if slices.Contains(r.Resources, "pods") {
			t.Errorf("a pods rule at one replica: %v", r)
		}
	}
}

// The gateway's startup and readiness probes run the same curl against the
// Hermes API on loopback. curl carries its own --max-time under kubelet's
// TimeoutSeconds, so a hung listener is reported as curl's exit 28 rather
// than cut off by kubelet's exec kill; each timeout stays within its probe's
// period so a slow check never delays the next tick; and the startup probe's
// budget is the 905s cold boot gatewayProgressDeadlineSeconds is sized over.
// The golden manifests pin the exact numbers; this test holds the relations
// between them.
func TestAgentAPIProbesTimeOutUnderKubeletAndKeepTheStartupBudget(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "my-agent", Namespace: "my-ns"},
	}
	dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", nil, renderOptions{imageVolumeSupported: true})
	c, ok := findContainer(dep.Spec.Template.Spec, "platform-agent")
	if !ok {
		t.Fatal("the platform-agent container is missing")
	}
	maxTime := regexp.MustCompile(`--max-time (\d+)`)
	probes := map[string]*corev1.Probe{"startup": c.StartupProbe, "readiness": c.ReadinessProbe}
	for name, probe := range probes {
		if probe == nil || probe.Exec == nil || len(probe.Exec.Command) == 0 {
			t.Fatalf("%s probe = %+v, want an exec probe", name, probe)
		}
		cmd := strings.Join(probe.Exec.Command, " ")
		for _, want := range []string{
			`http://127.0.0.1:8642/api/sessions?limit=1`,
			`-H "Authorization: Bearer $API_SERVER_KEY"`,
			`[ "$rc" -eq 7 ] && [ "$ENABLE_LEADER_ELECTION" = "true" ] && exit 0`,
		} {
			if !strings.Contains(cmd, want) {
				t.Errorf("%s probe command %q lacks %q", name, cmd, want)
			}
		}
		m := maxTime.FindStringSubmatch(cmd)
		if m == nil {
			t.Errorf("%s probe command %q has no curl --max-time: a hung listener would run to kubelet's kill", name, cmd)
		} else if secs, _ := strconv.Atoi(m[1]); secs <= 0 || int32(secs) >= probe.TimeoutSeconds {
			t.Errorf("%s probe --max-time %d must sit under TimeoutSeconds %d", name, secs, probe.TimeoutSeconds)
		}
		if probe.TimeoutSeconds > probe.PeriodSeconds {
			t.Errorf("%s probe TimeoutSeconds %d exceeds PeriodSeconds %d: a slow check would skip the next tick", name, probe.TimeoutSeconds, probe.PeriodSeconds)
		}
	}
	startup, readiness := probes["startup"], probes["readiness"]
	budget := startup.InitialDelaySeconds + startup.PeriodSeconds*startup.FailureThreshold
	if budget != 905 {
		t.Errorf("startup probe budget = %ds, want the 905s cold boot gatewayProgressDeadlineSeconds is sized over", budget)
	}
	if budget >= gatewayProgressDeadlineSeconds {
		t.Errorf("startup probe budget %ds must stay under gatewayProgressDeadlineSeconds %d", budget, gatewayProgressDeadlineSeconds)
	}
	if window := readiness.PeriodSeconds * readiness.FailureThreshold; window >= budget {
		t.Errorf("readiness withdraws after %ds, which is not quicker than the %ds startup budget", window, budget)
	}
}

// A plugin mounted inside the data PVC (a default-profile plugin, at
// <home>/plugins/<name>) has its parent folder made by an earlier init container
// that mounts the PVC and runs as the pod's user, the agent's. Without it the container
// runtime makes <home>/plugins as root when it creates the agent container, and
// on a new volume the entrypoint cannot copy the image's plugins into it.
func TestAPluginMountedUnderTheHomeHasItsParentMadeFirst(t *testing.T) {
	const dataVolume = "platform-agent-data-vol"
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "plugin-agent", Namespace: "test-ns"}}
	untargeted := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "myplugin"},
		Spec:       agentv1alpha1.AgentPluginSpec{Image: "gcr.io/my-plugin:v1"},
	}
	targeted := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "profileplugin"},
		Spec:       agentv1alpha1.AgentPluginSpec{Image: "gcr.io/profile-plugin:v1", TargetProfile: "platform"},
	}
	// dataMount is where a container mounts the PVC's root, or "".
	dataMount := func(c corev1.Container) string {
		for _, m := range c.VolumeMounts {
			if m.Name == dataVolume && m.SubPath == "" {
				return m.MountPath
			}
		}
		return ""
	}
	// makesDir reports whether an init container makes dir, a path on the PVC:
	// a line of its script is `mkdir -p <path>`, alone or before `||`. It must
	// run as the pod's user, with no user of its own.
	makesDir := func(c corev1.Container, dir string) bool {
		root := dataMount(c)
		if root == "" || len(c.Args) != 1 || (c.SecurityContext != nil && c.SecurityContext.RunAsUser != nil) {
			return false
		}
		want := "mkdir -p " + path.Join(root, dir)
		for _, line := range strings.Split(c.Args[0], "\n") {
			if line == want || strings.HasPrefix(line, want+" ||") {
				return true
			}
		}
		return false
	}

	for _, imageVolumes := range []bool{true, false} {
		dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4",
			[]*agentv1alpha1.AgentPlugin{untargeted, targeted}, renderOptions{imageVolumeSupported: imageVolumes})
		spec := dep.Spec.Template.Spec
		if spec.SecurityContext == nil || spec.SecurityContext.RunAsUser == nil || *spec.SecurityContext.RunAsUser != sandboxUID {
			t.Fatalf("imageVolumeSupported=%v: the pod does not run as the agent's user: %+v", imageVolumes, spec.SecurityContext)
		}
		// Every container in start order: the init containers, then the rest.
		inOrder := append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...)
		checked := 0
		for i, c := range inOrder {
			root := dataMount(c)
			if root == "" {
				continue
			}
			for _, m := range c.VolumeMounts {
				if !strings.HasPrefix(m.Name, "plugin-") || !strings.HasPrefix(m.MountPath, root+"/") {
					continue
				}
				checked++
				parent := strings.TrimPrefix(path.Dir(m.MountPath), root+"/")
				made := false
				for _, earlier := range spec.InitContainers[:min(i, len(spec.InitContainers))] {
					made = made || makesDir(earlier, parent)
				}
				if !made {
					t.Errorf("imageVolumeSupported=%v: %s mounts %s inside the data PVC, and no earlier init container makes %s on it",
						imageVolumes, c.Name, m.MountPath, parent)
				}
			}
		}
		if checked == 0 {
			t.Errorf("imageVolumeSupported=%v: no plugin mount inside the data PVC was found, so nothing was checked", imageVolumes)
		}
	}

	// With no plugin under the home, the cleanup container is as it was: an
	// install without a default-profile plugin keeps its pod template.
	for name, plugins := range map[string][]*agentv1alpha1.AgentPlugin{"no plugin": nil, "a targeted plugin only": {targeted}} {
		dep := buildDeployment(agent, "hash1", "hash2", "hash3", "hash4", plugins, renderOptions{imageVolumeSupported: true})
		cleanup := containerByName(t, dep.Spec.Template.Spec.InitContainers, "sandbox-credential-cleanup")
		if len(cleanup.Args) != 1 || strings.Contains(cleanup.Args[0], "mkdir") {
			t.Errorf("%s: the cleanup container makes a folder: %q", name, cleanup.Args)
		}
	}
}

// TestDriftDetectorMemoryLimitIsTheContainersOwn: an enabled detector reads its
// GOMEMLIMIT from DRIFT_DETECTOR_MEMORY_LIMIT_BYTES (#1934), a Downward API ref
// on this container's limits.memory, exactly once, so a limits.memory override
// moves it and a CR entry of the same name cannot sit beside it.
func TestDriftDetectorMemoryLimitIsTheContainersOwn(t *testing.T) {
	agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "DRIFT_DETECTOR_MEMORY_LIMIT_BYTES", Value: "1"}},
	}
	var found []corev1.EnvVar
	for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
		if e.Name == "DRIFT_DETECTOR_MEMORY_LIMIT_BYTES" {
			found = append(found, e)
		}
	}
	if len(found) != 1 {
		t.Fatalf("DRIFT_DETECTOR_MEMORY_LIMIT_BYTES appears %d times, want exactly once: %+v", len(found), found)
	}
	ref := found[0].ValueFrom
	if found[0].Value != "" || ref == nil || ref.ResourceFieldRef == nil {
		t.Fatalf("DRIFT_DETECTOR_MEMORY_LIMIT_BYTES is not a Downward API resource ref: %+v", found[0])
	}
	if ref.ResourceFieldRef.ContainerName != agentAPIAuthContainerName || ref.ResourceFieldRef.Resource != "limits.memory" {
		t.Errorf("DRIFT_DETECTOR_MEMORY_LIMIT_BYTES reads %s of %q, want limits.memory of %q",
			ref.ResourceFieldRef.Resource, ref.ResourceFieldRef.ContainerName, agentAPIAuthContainerName)
	}
}
