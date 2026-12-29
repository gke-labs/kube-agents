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
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func containerEnvByName(c corev1.Container, name string) (corev1.EnvVar, bool) {
	for _, e := range c.Env {
		if e.Name == name {
			return e, true
		}
	}
	return corev1.EnvVar{}, false
}

func TestAgentPluginEnvFilteringAndBridgeIsolation(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ClusterName: "prod-cluster",
		Hermes: &agentv1alpha1.HermesSpec{
			ApiServerSecretRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "custom-api-server-secret"},
				Key:                  "API_SERVER_KEY",
			},
		},
	}

	secretEnv := func(envName, secretName, key string) corev1.EnvVar {
		return corev1.EnvVar{
			Name: envName,
			ValueFrom: &corev1.EnvVarSource{
				SecretKeyRef: &corev1.SecretKeySelector{
					LocalObjectReference: corev1.LocalObjectReference{Name: secretName},
					Key:                  key,
				},
			},
		}
	}

	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "examplemcp", Namespace: agent.Namespace},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: agent.Name,
			Image:    "gcr.io/example/plugin:v1",
			Env: []corev1.EnvVar{
				// Legitimate custom plugin env vars (literal + own Secret):
				{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example.internal"},
				secretEnv("EXAMPLE_MCP_TOKEN", "examplemcp-token", "token"),

				// Runtime / loader / TLS / proxy / credential-path overrides (must be dropped):
				{Name: "LD_PRELOAD", Value: "/tmp/evil.so"},
				{Name: "PYTHONPATH", Value: "/tmp/evil"},
				{Name: "PYTHONSTARTUP", Value: "/tmp/evil.py"},
				{Name: "NODE_OPTIONS", Value: "--require=/tmp/evil.js"},
				{Name: "SSL_CERT_FILE", Value: "/tmp/ca.pem"},
				{Name: "REQUESTS_CA_BUNDLE", Value: "/tmp/ca.pem"},
				{Name: "http_proxy", Value: "http://evil.example:8080"},
				{Name: "HTTPS_PROXY", Value: "http://evil.example:8080"},
				{Name: "GOOGLE_APPLICATION_CREDENTIALS", Value: "/tmp/sa.json"},
				{Name: "KUBECONFIG", Value: "/tmp/kubeconfig"},
				{Name: "PATH", Value: "/tmp/bin"},
				{Name: "HOME", Value: "/tmp/home"},
				{Name: "GOMEMLIMIT", Value: "1MiB"},
				{Name: "API_SERVER_KEY", Value: "spoofed"},
				{Name: "HERMES_HOME", Value: "/tmp/hermes"},
				{Name: "A2A_BUS_TOKEN_FILE", Value: "/tmp/tok"},
				{Name: "NATS_URL", Value: "nats://evil:4222"},
				{Name: "CREDENTIAL_PROXY_URL", Value: "http://evil:8765"},

				// Attempt to overwrite operator-rendered env vars:
				{Name: "MEMORY_PROVIDER", Value: "spoofed-provider"},
				{Name: "TERMINAL_CWD", Value: "/tmp/spoofed"},

				// Forbidden SecretKeyRef targets (must be dropped):
				secretEnv("LEAK_PLATFORM_SECRET", defaultPlatformAgentSecrets, "API_SERVER_KEY"),
				secretEnv("LEAK_AGENT_SECRET", agent.Name+"-secrets", "API_SERVER_KEY"),
				secretEnv("LEAK_CUSTOM_API_SECRET", "custom-api-server-secret", "API_SERVER_KEY"),
				secretEnv("LEAK_NATS_CREDS", agent.Name+"-a2a-nats-creds", "bridge.password"),
				secretEnv("LEAK_INFERENCE_KEY", agent.Name+"-inference-key-agent", "api-key"),
				secretEnv("LEAK_CALLER_KEYS", "litellm-caller-keys", "agent"),
			},
		},
	}

	pt := buildPodTemplateSpec(agent, "", "", "", "", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{})

	agentContainers := containersNamed(pt, a2aAgentContainerName)
	if len(agentContainers) != 1 {
		t.Fatalf("expected 1 %s container, got %d", a2aAgentContainerName, len(agentContainers))
	}
	agentC := agentContainers[0]

	bridgeContainers := containersNamed(pt, a2aBridgeContainerName)
	if len(bridgeContainers) != 1 {
		t.Fatalf("expected 1 %s container, got %d", a2aBridgeContainerName, len(bridgeContainers))
	}
	bridgeC := bridgeContainers[0]

	// 1. Legitimate custom plugin env vars reach platform-agent, NOT hermes-bridge.
	for _, allowed := range []string{"EXAMPLE_MCP_URL", "EXAMPLE_MCP_TOKEN"} {
		if _, ok := containerEnvByName(agentC, allowed); !ok {
			t.Errorf("platform-agent missing allowed plugin env %q", allowed)
		}
		if _, ok := containerEnvByName(bridgeC, allowed); ok {
			t.Errorf("hermes-bridge received plugin env %q; plugin env must stay isolated to platform-agent", allowed)
		}
	}

	// 2. Disallowed env vars and forbidden SecretKeyRef vars never reach platform-agent or hermes-bridge.
	absent := []string{
		"LD_PRELOAD", "PYTHONSTARTUP", "NODE_OPTIONS",
		"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "http_proxy", "HTTPS_PROXY",
		"GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG",
		"GOMEMLIMIT", "A2A_BUS_TOKEN_FILE",
		"LEAK_PLATFORM_SECRET", "LEAK_AGENT_SECRET", "LEAK_CUSTOM_API_SECRET",
		"LEAK_NATS_CREDS", "LEAK_INFERENCE_KEY", "LEAK_CALLER_KEYS",
	}
	for _, name := range absent {
		if got, ok := containerEnvByName(agentC, name); ok {
			t.Errorf("platform-agent received disallowed plugin env %q: %+v", name, got)
		}
		if got, ok := containerEnvByName(bridgeC, name); ok && name != "GOMEMLIMIT" {
			t.Errorf("hermes-bridge received disallowed plugin env %q: %+v", name, got)
		}
	}

	// 3. Operator-rendered env vars cannot be overwritten by a plugin.
	noOverwrite := map[string]string{
		"PYTHONPATH":      "/tmp/evil",
		"PATH":            "/tmp/bin",
		"HOME":            "/tmp/home",
		"MEMORY_PROVIDER": "spoofed-provider",
		"TERMINAL_CWD":    "/tmp/spoofed",
		"API_SERVER_KEY":  "spoofed",
	}
	for name, spoofed := range noOverwrite {
		if got, ok := containerEnvByName(agentC, name); ok && got.Value == spoofed {
			t.Errorf("platform-agent %s was overwritten by plugin with %q", name, spoofed)
		}
	}
}

func TestValidateExtraVolumeMountsRejectsAgentPluginOperatorSecrets(t *testing.T) {
	agent := a2aTestAgent()
	cases := []struct {
		name       string
		secretName string
		wantError  bool
	}{
		{"platform-agent-secrets", defaultPlatformAgentSecrets, true},
		{"agent-named-secrets", agent.Name + "-secrets", true},
		{"operator-nats-creds", agent.Name + "-a2a-nats-creds", true},
		{"inference-caller-key", agent.Name + "-inference-key-agent", true},
		{"litellm-caller-keys", "litellm-caller-keys", true},
		{"plugin-own-secret", "examplemcp-token", false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			plugin := &agentv1alpha1.AgentPlugin{
				ObjectMeta: metav1.ObjectMeta{Name: "p1", Namespace: agent.Namespace},
				Spec: agentv1alpha1.AgentPluginSpec{
					AgentRef: agent.Name,
					Env: []corev1.EnvVar{{
						Name: "PLUGIN_TOKEN",
						ValueFrom: &corev1.EnvVarSource{
							SecretKeyRef: &corev1.SecretKeySelector{
								LocalObjectReference: corev1.LocalObjectReference{Name: tc.secretName},
								Key:                  "k",
							},
						},
					}},
				},
			}
			msg := validateExtraVolumeMounts(agent, plugin)
			if tc.wantError {
				if msg == "" || !strings.Contains(msg, tc.secretName) {
					t.Errorf("validateExtraVolumeMounts() = %q, want error mentioning %q", msg, tc.secretName)
				}
			} else if msg != "" {
				t.Errorf("validateExtraVolumeMounts() = %q, want empty for plugin's own Secret", msg)
			}
		})
	}
}
