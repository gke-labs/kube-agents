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
	"k8s.io/utils/ptr"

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
				// Plugin-specific names (literal and the plugin's own Secret): kept.
				{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example.internal"},
				secretEnv("EXAMPLE_MCP_TOKEN", "examplemcp-token", "token"),

				// Reserved runtime, loader, TLS, proxy and credential-path names: dropped.
				{Name: "LD_PRELOAD", Value: "/plugin/lib.so"},
				{Name: "PYTHONPATH", Value: "/plugin/python"},
				{Name: "PYTHONSTARTUP", Value: "/plugin/startup.py"},
				{Name: "NODE_OPTIONS", Value: "--require=/plugin/init.js"},
				{Name: "SSL_CERT_FILE", Value: "/tmp/ca.pem"},
				{Name: "REQUESTS_CA_BUNDLE", Value: "/tmp/ca.pem"},
				{Name: "http_proxy", Value: "http://proxy.example:8080"},
				{Name: "HTTPS_PROXY", Value: "http://proxy.example:8080"},
				{Name: "GOOGLE_APPLICATION_CREDENTIALS", Value: "/tmp/sa.json"},
				{Name: "KUBECONFIG", Value: "/tmp/kubeconfig"},
				{Name: "PATH", Value: "/tmp/bin"},
				{Name: "HOME", Value: "/tmp/home"},
				{Name: "GOMEMLIMIT", Value: "1MiB"},
				{Name: "API_SERVER_KEY", Value: "plugin-value"},
				{Name: "HERMES_HOME", Value: "/tmp/hermes"},
				{Name: "A2A_BUS_TOKEN_FILE", Value: "/tmp/tok"},
				{Name: "NATS_URL", Value: "nats://bus.example:4222"},
				{Name: "CREDENTIAL_PROXY_URL", Value: "http://broker.example:8765"},

				// Names the operator already renders: the operator's value is kept.
				{Name: "MEMORY_PROVIDER", Value: "plugin-provider"},
				{Name: "TERMINAL_CWD", Value: "/plugin/cwd"},

				// secretKeyRefs to operator- or PlatformAgent-owned Secrets: dropped.
				secretEnv("PLUGIN_PLATFORM_SECRET", defaultPlatformAgentSecrets, "API_SERVER_KEY"),
				secretEnv("PLUGIN_AGENT_SECRET", agent.Name+"-secrets", "API_SERVER_KEY"),
				secretEnv("PLUGIN_CUSTOM_API_SECRET", "custom-api-server-secret", "API_SERVER_KEY"),
				secretEnv("PLUGIN_NATS_CREDS", agent.Name+"-a2a-nats-creds", "bridge.password"),
				secretEnv("PLUGIN_INFERENCE_KEY", agent.Name+"-inference-key-agent", "api-key"),
				secretEnv("PLUGIN_CALLER_KEYS", "litellm-caller-keys", "agent"),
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

	// 1. Plugin-specific env vars reach platform-agent and not hermes-bridge.
	for _, allowed := range []string{"EXAMPLE_MCP_URL", "EXAMPLE_MCP_TOKEN"} {
		if _, ok := containerEnvByName(agentC, allowed); !ok {
			t.Errorf("platform-agent missing allowed plugin env %q", allowed)
		}
		if _, ok := containerEnvByName(bridgeC, allowed); ok {
			t.Errorf("hermes-bridge received plugin env %q; plugin env must stay isolated to platform-agent", allowed)
		}
	}

	// 2. Reserved names and refused secretKeyRefs reach neither container.
	absent := []string{
		"LD_PRELOAD", "PYTHONSTARTUP", "NODE_OPTIONS",
		"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "http_proxy", "HTTPS_PROXY",
		"GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG",
		"GOMEMLIMIT", "A2A_BUS_TOKEN_FILE",
		"PLUGIN_PLATFORM_SECRET", "PLUGIN_AGENT_SECRET", "PLUGIN_CUSTOM_API_SECRET",
		"PLUGIN_NATS_CREDS", "PLUGIN_INFERENCE_KEY", "PLUGIN_CALLER_KEYS",
	}
	for _, name := range absent {
		if got, ok := containerEnvByName(agentC, name); ok {
			t.Errorf("platform-agent received disallowed plugin env %q: %+v", name, got)
		}
		if got, ok := containerEnvByName(bridgeC, name); ok && name != "GOMEMLIMIT" {
			t.Errorf("hermes-bridge received disallowed plugin env %q: %+v", name, got)
		}
	}

	// 3. Operator-rendered env vars keep the operator's value. Every entry of
	// each name is checked, not only the first, so an appended plugin entry
	// beside the operator's would fail here too.
	pluginValues := map[string]string{
		"PYTHONPATH":      "/plugin/python",
		"PATH":            "/tmp/bin",
		"HOME":            "/tmp/home",
		"MEMORY_PROVIDER": "plugin-provider",
		"TERMINAL_CWD":    "/plugin/cwd",
		"API_SERVER_KEY":  "plugin-value",
	}
	for name, pluginValue := range pluginValues {
		for _, e := range agentC.Env {
			if e.Name == name && e.Value == pluginValue {
				t.Errorf("platform-agent %s carries the plugin value %q", name, pluginValue)
			}
		}
	}
	for _, name := range []string{"MEMORY_PROVIDER", "TERMINAL_CWD"} {
		if _, ok := containerEnvByName(agentC, name); !ok {
			t.Errorf("platform-agent does not render %s; the precedence check above needs an operator-rendered name", name)
		}
	}
}

func TestFilterAgentPluginEnvVars(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Hermes: &agentv1alpha1.HermesSpec{
			SessionKVSaltSecretRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "custom-salt"},
				Key:                  "salt",
			},
		},
	}
	secretEnv := func(envName, secretName string) corev1.EnvVar {
		return corev1.EnvVar{
			Name: envName,
			ValueFrom: &corev1.EnvVarSource{
				SecretKeyRef: &corev1.SecretKeySelector{
					LocalObjectReference: corev1.LocalObjectReference{Name: secretName},
					Key:                  "k",
				},
			},
		}
	}
	existing := []corev1.EnvVar{{Name: "MEMORY_PROVIDER", Value: "operator"}}
	plugin := []corev1.EnvVar{
		{Name: "KUBE_AGENTS_PLUGIN_MODE", Value: "x"},  // reserved prefix
		{Name: "hermes_profile", Value: "x"},           // reserved prefix, any case
		{Name: "SSL_CERT_DIR", Value: "/plugin/certs"}, // reserved exact name
		{Name: "MEMORY_PROVIDER", Value: "plugin"},     // operator-rendered
		secretEnv("PLUGIN_OWN", "examplemcp-token"),
		secretEnv("PLUGIN_SHARED", defaultPlatformAgentSecrets),
		secretEnv("PLUGIN_AGENT", agent.Name+"-secrets"),
		secretEnv("PLUGIN_KUBE_PROXY_TLS", agentv1alpha1.KubeProxyTLSSecretName(agent.Name)),
		secretEnv("PLUGIN_CALLER_KEY", agentv1alpha1.InferenceKeySecretName(agent.Name, "agent")),
		secretEnv("PLUGIN_SALT", "custom-salt"),
		secretEnv("PLUGIN_LITELLM_MASTER", "litellm-master-key"),
		secretEnv("PLUGIN_WEBHOOK_TLS", "my-release-webhook-certs"),
		{Name: "EXAMPLE_MCP_URL", Value: "https://first.example"},
		{Name: "EXAMPLE_MCP_URL", Value: "https://second.example"},
	}

	kept, names := filterAgentPluginEnvVars(agent, plugin, existing)

	want := []corev1.EnvVar{
		secretEnv("PLUGIN_OWN", "examplemcp-token"),
		{Name: "EXAMPLE_MCP_URL", Value: "https://second.example"},
	}
	if len(kept) != len(want) {
		t.Fatalf("filterAgentPluginEnvVars kept %+v, want %+v", kept, want)
	}
	for i := range want {
		if kept[i].Name != want[i].Name || kept[i].Value != want[i].Value {
			t.Errorf("kept[%d] = %+v, want %+v", i, kept[i], want[i])
		}
	}
	if ref := kept[0].ValueFrom; ref == nil || ref.SecretKeyRef == nil || ref.SecretKeyRef.Name != "examplemcp-token" {
		t.Errorf("plugin-owned secretKeyRef not kept as written: %+v", kept[0])
	}
	if len(names) != 2 || !names["PLUGIN_OWN"] || !names["EXAMPLE_MCP_URL"] {
		t.Errorf("surviving plugin env names = %v, want PLUGIN_OWN and EXAMPLE_MCP_URL", names)
	}

	// Each chat-integration Secret, under its default and its custom name.
	for _, tc := range chatIntegrationSecretCases() {
		t.Run("chat/"+tc.name, func(t *testing.T) {
			env := []corev1.EnvVar{
				{Name: "PLUGIN_TOKEN", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
					LocalObjectReference: corev1.LocalObjectReference{Name: tc.secretName},
					Key:                  "k",
				}}},
				{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example"},
			}
			kept, names := filterAgentPluginEnvVars(tc.agent(), env, nil)
			if len(kept) != 1 || kept[0].Name != "EXAMPLE_MCP_URL" || names["PLUGIN_TOKEN"] {
				t.Errorf("filterAgentPluginEnvVars kept %+v, want only EXAMPLE_MCP_URL (Secret %s refused)", kept, tc.secretName)
			}
		})
	}
}

func TestWithoutEnvNames(t *testing.T) {
	c := corev1.Container{Env: []corev1.EnvVar{
		{Name: "OPERATOR_A", Value: "a"},
		{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example"},
		{Name: "OPERATOR_B", Value: "b"},
	}}
	got := withoutEnvNames(c, map[string]bool{"EXAMPLE_MCP_URL": true})
	if len(got.Env) != 2 || got.Env[0].Name != "OPERATOR_A" || got.Env[1].Name != "OPERATOR_B" {
		t.Errorf("withoutEnvNames env = %+v, want OPERATOR_A and OPERATOR_B in order", got.Env)
	}
	if len(c.Env) != 3 {
		t.Errorf("withoutEnvNames changed its input: %+v", c.Env)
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
		// Chart-created Secrets in the release namespace: the LiteLLM
		// gateway's master key, and the operator's webhook TLS key under
		// the chart's <release>-webhook-certs (any release name) and the
		// kustomize install's fixed name.
		{"litellm-master-key", "litellm-master-key", true},
		{"webhook-certs-default-release", "kube-agents-webhook-certs", true},
		{"webhook-certs-other-release", "my-release-webhook-certs", true},
		{"webhook-certs-kustomize", "kubeagents-webhook-certs", true},
		{"plugin-own-secret", "examplemcp-token", false},
		{"master-key-prefix-only", "litellm-master-key-plugin", false},
		{"webhook-certs-not-suffix", "webhook-certs-plugin", false},
		{"webhook-certs-bare", "webhook-certs", false},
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

	// Each chat-integration Secret, under its default and its custom name.
	for _, tc := range chatIntegrationSecretCases() {
		t.Run("chat/"+tc.name, func(t *testing.T) {
			agent := tc.agent()
			plugin := &agentv1alpha1.AgentPlugin{
				ObjectMeta: metav1.ObjectMeta{Name: "p1", Namespace: agent.Namespace},
				Spec: agentv1alpha1.AgentPluginSpec{
					AgentRef: agent.Name,
					Env: []corev1.EnvVar{{
						Name: "PLUGIN_TOKEN",
						ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
							LocalObjectReference: corev1.LocalObjectReference{Name: tc.secretName},
							Key:                  "k",
						}},
					}},
				},
			}
			if msg := validateExtraVolumeMounts(agent, plugin); !strings.Contains(msg, "Secret "+tc.secretName) {
				t.Errorf("validateExtraVolumeMounts() = %q, want a refusal naming Secret %s", msg, tc.secretName)
			}
		})
	}
	// A chat Secret name is reserved only where this agent names it.
	agent = a2aTestAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "p1", Namespace: agent.Namespace},
		Spec: agentv1alpha1.AgentPluginSpec{AgentRef: agent.Name, Env: []corev1.EnvVar{{
			Name: "PLUGIN_TOKEN",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: "slack-bot"}, Key: "k",
			}},
		}}},
	}
	if msg := validateExtraVolumeMounts(agent, plugin); msg != "" {
		t.Errorf("validateExtraVolumeMounts() = %q for a Secret this agent does not name, want empty", msg)
	}
}

func TestPluginEnvIssues(t *testing.T) {
	agent := a2aTestAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "examplemcp", Namespace: agent.Namespace},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: agent.Name,
			Env: []corev1.EnvVar{
				{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example"},
				{Name: "LD_PRELOAD", Value: "plugin-value-one"},
				{Name: "MEMORY_PROVIDER", Value: "plugin-value-two"},
				{
					Name: "EXAMPLE_MCP_TOKEN",
					ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: defaultPlatformAgentSecrets},
						Key:                  "token",
					}},
				},
			},
		},
	}

	issues := pluginEnvIssues(agent, plugin, agentPluginRenderedEnvNames(agent, true))
	want := []string{
		"Ignored spec.env[1] LD_PRELOAD: reserved name.",
		"Ignored spec.env[2] MEMORY_PROVIDER: operator-rendered name.",
		"Ignored spec.env[3] EXAMPLE_MCP_TOKEN: forbidden Secret ref (Secret " + defaultPlatformAgentSecrets + ").",
	}
	if strings.Join(issues, "\n") != strings.Join(want, "\n") {
		t.Errorf("pluginEnvIssues() = %q, want %q", issues, want)
	}
	for _, issue := range issues {
		if strings.Contains(issue, "plugin-value") {
			t.Errorf("pluginEnvIssues() carries an env value: %q", issue)
		}
	}

	none := &agentv1alpha1.AgentPlugin{Spec: agentv1alpha1.AgentPluginSpec{Env: plugin.Spec.Env[:1]}}
	if issues := pluginEnvIssues(agent, none, agentPluginRenderedEnvNames(agent, true)); len(issues) != 0 {
		t.Errorf("pluginEnvIssues() for a kept entry = %q, want none", issues)
	}
}

// chatSecretCase is one chat-integration Secret an AgentPlugin secretKeyRef
// may not name: the agent the case configures, and the Secret name.
type chatSecretCase struct {
	name       string
	agent      func() *agentv1alpha1.PlatformAgent
	secretName string
}

// chatIntegrationSecretCases covers each chat-integration Secret the
// PlatformAgent hands to the A2A gateway, the credential broker or Teams
// inbound: the Slack bot and app token refs and the Teams app id and password
// refs, each under its default name (platform-agent-secrets, when the ref is
// unset) and under a custom ref name, and the fixed discord-bot Secret.
func chatIntegrationSecretCases() []chatSecretCase {
	ref := func(name, key string) *corev1.SecretKeySelector {
		return &corev1.SecretKeySelector{LocalObjectReference: corev1.LocalObjectReference{Name: name}, Key: key}
	}
	slack := func(bot, app *corev1.SecretKeySelector) func() *agentv1alpha1.PlatformAgent {
		return func() *agentv1alpha1.PlatformAgent {
			a := a2aTestAgent()
			a.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Slack: &agentv1alpha1.SlackSpec{
				Enabled: ptr.To(true), BotTokenSecretRef: bot, AppTokenSecretRef: app,
			}}
			return a
		}
	}
	teams := func(id, password *corev1.SecretKeySelector) func() *agentv1alpha1.PlatformAgent {
		return func() *agentv1alpha1.PlatformAgent {
			a := a2aTestAgent()
			a.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Teams: &agentv1alpha1.TeamsSpec{
				Enabled: ptr.To(true), AppIdSecretRef: id, AppPasswordSecretRef: password,
			}}
			return a
		}
	}
	return []chatSecretCase{
		{"slack-bot-token-default", slack(nil, ref("slack-app", "token")), defaultPlatformAgentSecrets},
		{"slack-bot-token-custom", slack(ref("slack-bot", "token"), ref("slack-app", "token")), "slack-bot"},
		{"slack-app-token-default", slack(ref("slack-bot", "token"), nil), defaultPlatformAgentSecrets},
		{"slack-app-token-custom", slack(ref("slack-bot", "token"), ref("slack-app", "token")), "slack-app"},
		{"teams-app-id-default", teams(nil, ref("teams-password", "password")), defaultPlatformAgentSecrets},
		{"teams-app-id-custom", teams(ref("teams-id", "id"), ref("teams-password", "password")), "teams-id"},
		{"teams-app-password-default", teams(ref("teams-id", "id"), nil), defaultPlatformAgentSecrets},
		{"teams-app-password-custom", teams(ref("teams-id", "id"), ref("teams-password", "password")), "teams-password"},
		{"discord-bot", a2aTestAgent, a2aDiscordBotSecretName},
	}
}

func TestEvaluatePluginReadinessReportsDroppedEnvOnReady(t *testing.T) {
	agent := a2aTestAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "examplemcp", Namespace: agent.Namespace},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: agent.Name,
			Image:    "gcr.io/example/plugin:v1",
			Env: []corev1.EnvVar{
				{Name: "EXAMPLE_MCP_URL", Value: "https://mcp.example"},
				{Name: "LD_PRELOAD", Value: "plugin-value"},
			},
		},
	}
	rendered := agentPluginRenderedEnvNames(agent, true)

	phase, condition, envIssues := evaluatePluginReadiness(agent, plugin, true, false, nil, rendered)
	want := "Ignored spec.env[1] LD_PRELOAD: reserved name."
	if phase != "Ready" || condition.Status != metav1.ConditionTrue {
		t.Fatalf("evaluatePluginReadiness() = %q, %+v, want Ready", phase, condition)
	}
	if !strings.Contains(condition.Message, want) {
		t.Errorf("Ready message = %q, want it to carry %q", condition.Message, want)
	}
	if strings.Contains(condition.Message, "plugin-value") {
		t.Errorf("Ready message carries an env value: %q", condition.Message)
	}
	if len(envIssues) != 1 || envIssues[0] != want {
		t.Errorf("envIssues = %q, want [%q]", envIssues, want)
	}

	// A degraded plugin reports its failure alone and returns no env issues.
	_, degraded, envIssues := evaluatePluginReadiness(agent, plugin, true, true, nil, rendered)
	if degraded.Status != metav1.ConditionFalse || strings.Contains(degraded.Message, "LD_PRELOAD") || len(envIssues) != 0 {
		t.Errorf("degraded plugin: condition %+v, envIssues %q; want no env issues", degraded, envIssues)
	}
}
