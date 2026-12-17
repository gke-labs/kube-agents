package controller

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Every entry RenderLeavesOut names is really left out of the rendered Pod,
// and an entry it doesn't name is kept: the webhook admits an unchanged-spec
// update over the first kind only (gke-labs/kube-agents#9279), so the list
// must not name an entry the render keeps. Each case carries a marker the
// operator never renders itself, so its absence is the CR entry's.
func TestEveryEntryRenderLeavesOutIsLeftOutOfThePod(t *testing.T) {
	const marker = "render-leaves-out-marker"
	markerVolume := func(name string) corev1.Volume {
		return corev1.Volume{Name: name, VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: marker}}}}
	}
	hostPath := corev1.Volume{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/" + marker}}}
	for _, tc := range []struct {
		name  string
		dep   *agentv1alpha1.DeploymentSpec
		field string
		left  bool
		// inPod says whether the case's entry reached the Pod.
		inPod func(pod corev1.PodSpec) bool
	}{
		{"a hostPath extra volume", &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{hostPath}},
			"spec.deployment.extraVolumes[0].hostPath", true, podHasVolumeNamed("host")},
		{"a hostPath sidecar volume", &agentv1alpha1.DeploymentSpec{SidecarVolumes: []corev1.Volume{hostPath}},
			"spec.deployment.sidecarVolumes[0].hostPath", true, podHasVolumeNamed("host")},
		{"an extra volume under an operator volume name", &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{markerVolume("tmp-scratch")}},
			"spec.deployment.extraVolumes[0].name", true, podHasConfigMapVolume(marker)},
		{"a sidecar volume under an operator credential volume name", &agentv1alpha1.DeploymentSpec{SidecarVolumes: []corev1.Volume{markerVolume("agent-credential-proxy-token")}},
			"spec.deployment.sidecarVolumes[0].name", true, podHasConfigMapVolume(marker)},
		{"a storage whose claim name is refused", &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{{Name: "cache-", MountPath: "/c"}}},
			"spec.deployment.storages[0].name", true, podHasVolumeNamed("cache--vol")},
		{"a sensitive env entry", &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: "API_SERVER_KEY", Value: marker}}},
			"spec.deployment.env[0].name", true, podHasEnvValue(marker)},
		{"a privileged sidecar", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{Name: "logger", Image: "example.com/" + marker,
			SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(true)}}}},
			"spec.deployment.sidecars[0].securityContext.privileged", true, podHasImage("example.com/" + marker)},
		{"an init container that runs as root", &agentv1alpha1.DeploymentSpec{InitContainers: []corev1.Container{{Name: "setup", Image: "example.com/" + marker,
			SecurityContext: &corev1.SecurityContext{RunAsUser: ptr.To(int64(0))}}}},
			"spec.deployment.initContainers[0].securityContext.runAsUser", true, podHasImage("example.com/" + marker)},
		{"an extra volume of an inference key Secret", &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{{Name: "keys",
			VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "test-agent-inference-key-curator"}}}}},
			"spec.deployment.extraVolumes[0].secret.secretName", true, podHasSecretVolume("test-agent-inference-key-curator")},
		{"a sidecar volume projecting the caller-key map", &agentv1alpha1.DeploymentSpec{SidecarVolumes: []corev1.Volume{{Name: "keys",
			VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{
				{Secret: &corev1.SecretProjection{LocalObjectReference: corev1.LocalObjectReference{Name: agentv1alpha1.InferenceCallerKeysSecretName}}}}}}}}},
			"spec.deployment.sidecarVolumes[0].projected.sources[0].secret.name", true, podHasSecretVolume(agentv1alpha1.InferenceCallerKeysSecretName)},
		// Controls: the same lists with entries the render keeps.
		{"an ordinary extra volume", &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{markerVolume("scratch")}},
			"spec.deployment.extraVolumes[0].name", false, podHasConfigMapVolume(marker)},
		{"an ordinary storage", &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{{Name: "cache", MountPath: "/c"}}},
			"spec.deployment.storages[0].name", false, podHasVolumeNamed("cache-vol")},
		{"an ordinary env entry", &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: "MY_SETTING", Value: marker}}},
			"spec.deployment.env[0].name", false, podHasEnvValue(marker)},
		{"a sidecar with an ordinary securityContext", &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{Name: "logger", Image: "example.com/" + marker,
			SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(false)}}}},
			"spec.deployment.sidecars[0].securityContext.privileged", false, podHasImage("example.com/" + marker)},
		{"an extra volume of another Secret", &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{{Name: "keys",
			VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "settings"}}}}},
			"spec.deployment.extraVolumes[0].secret.secretName", false, podHasSecretVolume("settings")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := brokerPodAgent()
			agent.Spec.Deployment = tc.dep
			if got := RenderLeavesOut(agent, tc.field); got != tc.left {
				t.Fatalf("RenderLeavesOut(%s) = %v, want %v", tc.field, got, tc.left)
			}
			pod := renderHostPathPod(t, agent)
			if tc.inPod(pod) == tc.left {
				t.Errorf("the entry at %s: in the Pod %v, but RenderLeavesOut says left out %v", tc.field, tc.inPod(pod), tc.left)
			}
		})
	}
}

// Fields outside the lists RenderLeavesOut covers, indexes past a list's end,
// and a refusal on a left-out entry at a field other than its drop rule's are
// never left out: their refusals keep refusing.
func TestRenderLeavesOutNamesNothingElse(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{
			{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/x"}}},
			{Name: "a2a-bus-token", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/y"}}},
			{Name: "tmp-scratch", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
			{Name: "keys", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "test-agent-inference-key-agent"}}},
		},
		Sidecars: []corev1.Container{
			{Name: "logger", Image: "example.com/logger:1"},
			{Name: "root", Image: "example.com/root:1", SecurityContext: &corev1.SecurityContext{Privileged: ptr.To(true)}},
		},
		Env: []corev1.EnvVar{{Name: "API_SERVER_KEY", Value: "x"}},
	}
	for _, field := range []string{
		"",
		// A hostPath entry's other refusals: its name, the entry as a whole,
		// and a field below its hostPath.
		"spec.deployment.extraVolumes[0]",
		"spec.deployment.extraVolumes[0].name",
		"spec.deployment.extraVolumes[1].name",
		"spec.deployment.extraVolumes[0].hostPath.path",
		// A gateway volume name's other refusals.
		"spec.deployment.extraVolumes[2].emptyDir",
		"spec.deployment.extraVolumes[2].hostPath",
		// A privileged sidecar's other refusals, and a setting it doesn't have.
		"spec.deployment.sidecars[1].name",
		"spec.deployment.sidecars[1].volumeMounts[0].name",
		"spec.deployment.sidecars[1].securityContext.runAsUser",
		"spec.deployment.sidecars[1]",
		// An inference key volume's other refusals, and a source it doesn't
		// carry.
		"spec.deployment.extraVolumes[3].name",
		"spec.deployment.extraVolumes[3].projected.sources[0].secret.name",
		"spec.deployment.extraVolumes[3].secret",
		// A sensitive env entry's other refusals.
		"spec.deployment.env[0].valueFrom.secretKeyRef.name",
		"spec.deployment.sidecars[0].securityContext.privileged",
		"spec.security.serviceAccountName",
		"spec.deployment.extraVolumes[4].hostPath",
		"spec.deployment.extraVolumesX[0].hostPath",
		"spec.deployment.storages[0].name",
		"metadata.name",
	} {
		if RenderLeavesOut(agent, field) {
			t.Errorf("RenderLeavesOut(%q) = true, want false", field)
		}
	}
}

func podHasVolumeNamed(name string) func(corev1.PodSpec) bool {
	return func(pod corev1.PodSpec) bool { return hasVolume(pod.Volumes, name) }
}

func podHasConfigMapVolume(configMap string) func(corev1.PodSpec) bool {
	return func(pod corev1.PodSpec) bool {
		for _, v := range pod.Volumes {
			if v.ConfigMap != nil && v.ConfigMap.Name == configMap {
				return true
			}
		}
		return false
	}
}

func podHasEnvValue(value string) func(corev1.PodSpec) bool {
	return func(pod corev1.PodSpec) bool {
		for _, c := range append(append([]corev1.Container{}, pod.InitContainers...), pod.Containers...) {
			for _, e := range c.Env {
				if e.Value == value {
					return true
				}
			}
		}
		return false
	}
}

func podHasImage(image string) func(corev1.PodSpec) bool {
	return func(pod corev1.PodSpec) bool { return podHasContainerImage(pod, image) }
}

func podHasSecretVolume(secret string) func(corev1.PodSpec) bool {
	return func(pod corev1.PodSpec) bool { return podHasSecretSource(pod, secret) }
}

// An external MCP server item whose credentialsRef names a key of the shared
// credentials Secret is not given to the credential broker, and
// RenderLeavesOut names the key field of that item and nothing else of the
// list: the webhook admits an unchanged-spec update over that refusal only
// (gke-labs/kube-agents#9279). An item that the broker gets is never named.
func TestRenderLeavesOutAnExternalMCPServerItemWithASharedCredentialsKey(t *testing.T) {
	item := func(name, key string) agentv1alpha1.ExternalMCPServerSpec {
		return agentv1alpha1.ExternalMCPServerSpec{
			Name: agentv1alpha1.ExternalMCPServerDatadog, Site: "datadoghq.com",
			CredentialsRef: agentv1alpha1.ExternalMCPCredentialsRef{Name: name, Key: key},
		}
	}
	given := func(agent *agentv1alpha1.PlatformAgent, key string) bool {
		for _, server := range agent.Spec.Integration.ValidExternalMCPServers() {
			if server.CredentialsRef.Key == key {
				return true
			}
		}
		return false
	}
	const keyField = "spec.integration.mcpServers[0].credentialsRef.key"
	for _, key := range agentv1alpha1.SharedCredentialsSecretKeys() {
		agent := brokerPodAgent()
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: []agentv1alpha1.ExternalMCPServerSpec{
			item(agentv1alpha1.SharedCredentialsSecretName, key),
			item(agentv1alpha1.SharedCredentialsSecretName, "DD_API_KEY"),
		}}
		if !RenderLeavesOut(agent, keyField) {
			t.Errorf("key %q: RenderLeavesOut(%s) = false, want true", key, keyField)
		}
		if given(agent, key) {
			t.Errorf("key %q: the broker gets the item, but RenderLeavesOut says that it is left out", key)
		}
		if !given(agent, "DD_API_KEY") {
			t.Errorf("key %q: the item behind it is not given to the broker", key)
		}
	}

	agent := brokerPodAgent()
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: []agentv1alpha1.ExternalMCPServerSpec{
		item(agentv1alpha1.SharedCredentialsSecretName, "API_SERVER_KEY"),
		item(agentv1alpha1.SharedCredentialsSecretName, "DD_API_KEY"),
	}}
	for _, field := range []string{
		// The item that the broker gets: another key of the shared Secret.
		"spec.integration.mcpServers[1].credentialsRef.key",
		// The other fields of the item that is left out, and the item as a
		// whole: another refusal on it is not excused.
		"spec.integration.mcpServers[0].credentialsRef.name",
		"spec.integration.mcpServers[0].credentialsRef",
		"spec.integration.mcpServers[0].site",
		"spec.integration.mcpServers[0]",
		"spec.integration.mcpServers[0].credentialsRef.key.x",
		"x.spec.integration.mcpServers[0].credentialsRef.key",
		// An index past the end of the list.
		"spec.integration.mcpServers[2].credentialsRef.key",
	} {
		if RenderLeavesOut(agent, field) {
			t.Errorf("RenderLeavesOut(%s) = true, want false", field)
		}
	}
	if !given(agent, "DD_API_KEY") || given(agent, "API_SERVER_KEY") {
		t.Errorf("the broker gets %v, want only the item with the key DD_API_KEY", agent.Spec.Integration.ValidExternalMCPServers())
	}
	// A listed key in a Secret with another name: the broker gets the item.
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: []agentv1alpha1.ExternalMCPServerSpec{
		item("team-credentials", "SESSION_KV_SALT"),
	}}
	if RenderLeavesOut(agent, keyField) || !given(agent, "SESSION_KV_SALT") {
		t.Errorf("a listed key in a Secret with another name: RenderLeavesOut %v, given to the broker %v", RenderLeavesOut(agent, keyField), given(agent, "SESSION_KV_SALT"))
	}
	agent.Spec.Integration = nil
	if RenderLeavesOut(agent, keyField) {
		t.Errorf("RenderLeavesOut(%s) = true with no spec.integration", keyField)
	}
}
