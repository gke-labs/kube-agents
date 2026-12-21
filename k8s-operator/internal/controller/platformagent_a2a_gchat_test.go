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
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// gchatTestAgent is a2aTestAgent with Google Chat configured the way the
// chart renders it. mode is the CR's spec.mode ("" leaves it absent).
func gchatTestAgent(mode string, enabled bool) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	if mode == "" {
		agent.Spec.Mode = nil
	} else {
		agent.Spec.Mode = ptr.To(mode)
	}
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		GoogleChat: &agentv1alpha1.GoogleChatSpec{
			Enabled:          ptr.To(enabled),
			ProjectID:        "chat-project",
			TopicName:        "platform-agent-chat-events",
			SubscriptionName: "platform-agent-chat-events-sub",
			AllowedUsers:     []string{"one@example.com", "two@example.com"},
		},
	}
	return agent
}

// TestChatConsumerIsChosenByTheChatConfig: the A2A gateway is armed exactly
// when Chat is enabled, whatever spec.mode says (absent, a stored "today",
// "next"), and the legacy Hermes consumer never renders for Chat, so an
// install is never rendered with two Chat consumers or none.
func TestChatConsumerIsChosenByTheChatConfig(t *testing.T) {
	for _, tc := range []struct {
		name          string
		agent         *agentv1alpha1.PlatformAgent
		armed, legacy bool
	}{
		{"no mode with chat", gchatTestAgent("", true), true, false},
		{"a stored today with chat", gchatTestAgent("today", true), true, false},
		{"next with chat", gchatTestAgent("next", true), true, false},
		{"next with chat disabled", gchatTestAgent("next", false), false, false},
		{"no mode with chat disabled", gchatTestAgent("", false), false, false},
		{"no integration", a2aTestAgent(), false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := a2aChatArmed(tc.agent); got != tc.armed {
				t.Errorf("a2aChatArmed = %v, want %v", got, tc.armed)
			}
			if tc.legacy {
				t.Fatal("fixture: no Chat consumer but the gateway exists any more")
			}
		})
	}
}

// TestChatDisplayModeUnsetIsDefault: the gateway's own unset resolves to
// debug for Discord installs; the render is what makes the CR field and the
// env agree, so unset on the CR must reach the gateway as "default".
func TestChatDisplayModeUnsetIsDefault(t *testing.T) {
	if got := a2aChatDisplayMode(""); got != "default" {
		t.Errorf("unset mode renders %q, want default", got)
	}
	if got := a2aChatDisplayMode("debug"); got != "debug" {
		t.Errorf("debug renders %q", got)
	}
	if got := a2aChatDisplayMode("default"); got != "default" {
		t.Errorf("default renders %q", got)
	}
}

// TestTheRelayTokenPathIsTheGatewaysDefault pins the operator's spelling
// of the mount to the gateway's defaultGchatTokenPath in
// a2a/gateway/config.go; the two modules cannot import each other, and
// docs/README.md says they must agree.
func TestTheRelayTokenPathIsTheGatewaysDefault(t *testing.T) {
	if a2aGchatTokenPath != "/var/run/secrets/a2a-chat-relay/token" {
		t.Errorf("a2aGchatTokenPath = %q; a2a/gateway/config.go defaultGchatTokenPath is /var/run/secrets/a2a-chat-relay/token", a2aGchatTokenPath)
	}
	if credentialProxyA2AChatAudience != "kubeagents-credential-proxy-a2a-chat" {
		t.Errorf("audience = %q", credentialProxyA2AChatAudience)
	}
	if credentialProxyA2AChatAudience == credentialProxyChatAudience || credentialProxyA2AChatAudience == credentialProxyAudience {
		t.Error("the a2a-chat audience collides with another; the broker would not confer the a2a-chat role")
	}
}

// TestAnArmedGatewayCarriesTheChatBackend: everything the gateway reads to
// select and run the Google Chat adapter, and the token it presents to the
// broker, from one CR.
func TestAnArmedGatewayCarriesTheChatBackend(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := gchatTestAgent("next", true)
	dep := buildA2AGatewayDeployment(agent)
	c := dep.Spec.Template.Spec.Containers[0]
	env := envMapOf(c.Env)

	want := map[string]string{
		a2aGchatRelayURLEnvVar:      "http://test-agent-credential-proxy.test-ns.svc.cluster.local:8765",
		a2aGchatAllowedUsersEnvVar:  "one@example.com,two@example.com",
		a2aGchatAllowAllUsersEnvVar: "false",
		a2aChatDisplayModeEnvVar:    "default",
		a2aGchatTokenPathEnvVar:     a2aGchatTokenPath,
	}
	for name, value := range want {
		if got, ok := env[name]; !ok || got.Value != value {
			t.Errorf("%s = %q (present=%v), want %q", name, got.Value, ok, value)
		}
	}
	// The Discord reference is the default for a gateway no chat backend
	// arms. The explicit CR field beats a hand-made Secret: the reference is
	// omitted rather than left optional, because the Secret being present
	// would otherwise start a Discord bot the CR never asked for.
	if _, ok := env["DISCORD_TOKEN"]; ok {
		t.Error("DISCORD_TOKEN is rendered beside the Chat backend; a discord-bot Secret left in the namespace would start a backend the CR does not name")
	}

	var mount *corev1.VolumeMount
	for i := range c.VolumeMounts {
		if c.VolumeMounts[i].Name == a2aGchatTokenVolume {
			mount = &c.VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("no mount of %s; the gateway reads its relay token from %s", a2aGchatTokenVolume, a2aGchatTokenPath)
	}
	if mount.MountPath != a2aGchatTokenDir || !mount.ReadOnly {
		t.Errorf("token mount = %+v, want read-only at %s", *mount, a2aGchatTokenDir)
	}
	vol := podVolume(dep.Spec.Template, a2aGchatTokenVolume)
	if vol == nil || vol.Projected == nil || len(vol.Projected.Sources) != 1 || vol.Projected.Sources[0].ServiceAccountToken == nil {
		t.Fatalf("volume %s is not a single projected ServiceAccount token: %+v", a2aGchatTokenVolume, vol)
	}
	tok := vol.Projected.Sources[0].ServiceAccountToken
	if tok.Audience != credentialProxyA2AChatAudience {
		t.Errorf("token audience %q, want %q: the broker confers the a2a-chat role by audience", tok.Audience, credentialProxyA2AChatAudience)
	}
	if tok.ExpirationSeconds == nil || *tok.ExpirationSeconds != a2aGchatTokenTTLSeconds {
		t.Errorf("token expiry %v, want %d", tok.ExpirationSeconds, a2aGchatTokenTTLSeconds)
	}
	if tok.Path != a2aGchatTokenKey {
		t.Errorf("token path %q, want %q so the file lands at %s", tok.Path, a2aGchatTokenKey, a2aGchatTokenPath)
	}
	if vol.Projected.DefaultMode == nil || *vol.Projected.DefaultMode != 0400 {
		t.Errorf("token defaultMode %v, want 0400", vol.Projected.DefaultMode)
	}
}

// TestDisplayModeFollowsTheCRField: debug on the CR reaches the gateway.
func TestDisplayModeFollowsTheCRField(t *testing.T) {
	agent := gchatTestAgent("next", true)
	agent.Spec.Integration.GoogleChat.Mode = "debug"
	env := envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
	if env[a2aChatDisplayModeEnvVar].Value != "debug" {
		t.Errorf("%s = %q, want debug", a2aChatDisplayModeEnvVar, env[a2aChatDisplayModeEnvVar].Value)
	}
}

// TestAnUnarmedGatewayRendersAsBefore: an install without Chat, and one with
// Chat disabled, render the gateway exactly as main does, Discord reference
// included. Compared field by field rather than against
// a golden, because the golden path cannot produce a gateway (the callout
// gate holds it in a fake client).
func TestAnUnarmedGatewayRendersAsBefore(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	// The unelected render; the election's env is pinned in the lease tests.
	t.Setenv(a2aGatewayElectionEnvVar, "false")
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
	}{
		{"without chat", a2aTestAgent()},
		{"with chat disabled", gchatTestAgent("next", false)},
		{"no mode, with chat disabled", gchatTestAgent("", false)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dep := buildA2AGatewayDeployment(tc.agent)
			c := dep.Spec.Template.Spec.Containers[0]
			env := envMapOf(c.Env)
			for _, name := range []string{a2aGchatRelayURLEnvVar, a2aGchatAllowedUsersEnvVar, a2aGchatAllowAllUsersEnvVar, a2aChatDisplayModeEnvVar, a2aGchatTokenPathEnvVar} {
				if _, ok := env[name]; ok {
					t.Errorf("%s rendered on an unarmed gateway", name)
				}
			}
			discord, ok := env["DISCORD_TOKEN"]
			if !ok || discord.ValueFrom == nil || discord.ValueFrom.SecretKeyRef == nil || discord.ValueFrom.SecretKeyRef.Name != a2aDiscordBotSecretName {
				t.Errorf("DISCORD_TOKEN is not the optional discord-bot reference on an unarmed gateway: %+v", discord)
			}
			for _, m := range c.VolumeMounts {
				if m.Name == a2aGchatTokenVolume {
					t.Error("the relay token is mounted on an unarmed gateway")
				}
			}
			if podVolume(dep.Spec.Template, a2aGchatTokenVolume) != nil {
				t.Error("the relay token volume is rendered on an unarmed gateway")
			}
			// The order, not only the set: the env list is built in pieces
			// now, and "renders as before" includes where each entry sits.
			var names []string
			for _, e := range c.Env {
				names = append(names, e.Name)
			}
			want := []string{"NATS_URL", a2aNATSCAFileEnv, a2aNATSCAConfigMapEnv, "NATS_USER", "NATS_PASSWORD", "DISCORD_TOKEN", a2aMemoryModeEnvVar, a2aConsoleDoorEnvVar, "A2A_MAX_SESSIONS",
				"A2A_SESSION_CPU_REQUEST", "A2A_SESSION_MEMORY_REQUEST", "A2A_SESSION_CPU_LIMIT", "A2A_SESSION_MEMORY_LIMIT", a2aGatewayRelayPrecreatedEnvVar,
				a2aBusyNoticeAtEnvVar, a2aGatewayMetricsPortEnvVar, "A2A_SPAWN_SESSIONS", a2aDefaultAddresseeEnvVar, "A2A_WORKER_IMAGE", a2aStrictEventsWriterEnvVar, a2aCapabilityRequiredEnvVar, a2aCardStopEnvVar, a2aCardStopTimeoutEnvVar, a2aDelegationRoundsMaxEnvVar, a2aRoomWorkspaceEnvVar, "POD_NAMESPACE",
				"SESSION_KV_SALT", "A2A_OWNER_DEPLOYMENT", "A2A_SESSION_SERVICE_ACCOUNT", a2aGatewayScopeFileEnv, a2aGatewayManagementProjectEnv, a2aPrincipalMapEnvVar}
			// The delegation target allowlists render from the CR's lists
			// whether or not Chat is armed; they are not the Chat adapter's
			// env, so they sit at the tail wherever the CR carries a list.
			for _, e := range a2aTargetAllowlistEnv(tc.agent) {
				want = append(want, e.Name)
			}
			// The resolved scope's ConfigMap, last, whether or not Chat is
			// armed.
			if scopePublisherRendered(tc.agent) {
				want = append(want, a2aResolvedScopeConfigMapEnvVar, a2aScopeClustersConfigMapEnvVar)
			}
			// The schedule check's switch, after it, with the reconciler on.
			if AgentSchedulesEnabled() {
				want = append(want, a2aScheduleCheckEnvVar)
			}
			// The report reader's pair, on every install (a2a_report_reader.go).
			want = append(want, a2aReportStoreURLEnvVar, a2aReportStoreTokenFileEnvVar)
			// The tiers file (#3659), appended after the gateway is built.
			want = append(want, a2aTiersFileEnvVar)
			// The session-signing seed's path, appended after the tiers file,
			// and the credential lifetime ceiling beside it.
			want = append(want, a2aSessionSigningSeedFileEnvVar, credentialProxyTaskCredentialMaxLifetimeEnvVar)
			// The capability-signing seed's path, after it.
			want = append(want, a2aCapSigningSeedFileEnvVar)
			if strings.Join(names, ",") != strings.Join(want, ",") {
				t.Errorf("unarmed env order %v, want %v", names, want)
			}
			if len(c.VolumeMounts) != 7 || c.VolumeMounts[0].Name != "principal-map" || c.VolumeMounts[1].Name != a2aNATSCABundleVolumeName ||
				c.VolumeMounts[2].Name != a2aGatewayScopeVolumeName || c.VolumeMounts[3].Name != a2aReportsTokenVolume || c.VolumeMounts[4].Name != a2aTiersVolume ||
				c.VolumeMounts[5].Name != a2aSessionSigningSeedVolume || c.VolumeMounts[6].Name != a2aCapSigningSeedVolume {
				t.Errorf("unarmed mounts %v, want the principal map, the bus CA, the scope file, the report reader's token, the tiers file and the session- and capability-signing seeds alone", c.VolumeMounts)
			}
		})
	}
}

// TestTheBrokerArmsTheA2ARelay: one Chat consumer per install. The broker's
// legacy relay instance is built from GOOGLE_CHAT_SUBSCRIPTION_NAME and the
// A2A one from A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME; the second gets the
// install's one subscription and the first is not set, so exactly one
// instance pulls and the proxy's same-name refusal has nothing to refuse.
// The third audience is what confers the a2a-chat role.
func TestTheBrokerArmsTheA2ARelay(t *testing.T) {
	agent := gchatTestAgent("next", true)
	env := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec.Containers[0].Env
	want := map[string]string{
		"GOOGLE_CHAT_PROJECT_ID":             "chat-project",
		a2aGoogleChatSubscriptionEnvVar:      "projects/chat-project/subscriptions/platform-agent-chat-events-sub",
		credentialProxyA2AChatAudienceEnvVar: credentialProxyA2AChatAudience,
		credentialProxyA2AChatCallersEnvVar:  "system:serviceaccount:test-ns:test-agent-a2a-gateway",
	}
	for name, expected := range want {
		if value, found := brokerEnvValue(env, name); !found || value != expected {
			t.Errorf("%s = %q (present=%v), want %q", name, value, found, expected)
		}
	}
	if value, found := brokerEnvValue(env, "GOOGLE_CHAT_SUBSCRIPTION_NAME"); found {
		t.Errorf("GOOGLE_CHAT_SUBSCRIPTION_NAME=%q rendered beside the A2A subscription: two relay instances would split one subscription, and the proxy refuses to start on the pair", value)
	}
	callers, _ := brokerEnvValue(env, "CREDENTIAL_PROXY_ALLOWED_CALLERS")
	if callers != "system:serviceaccount:test-ns:test-agent-gateway-agent,system:serviceaccount:test-ns:test-agent-shell,system:serviceaccount:test-ns:test-agent-a2a-gateway,system:serviceaccount:test-ns:test-agent-a2a-mcp" {
		t.Errorf("CREDENTIAL_PROXY_ALLOWED_CALLERS = %q, want the A2A gateway's ServiceAccount third and the MCP server's fourth", callers)
	}
}

// TestTheA2AChatBindingGoesWithItsAudience: the broker's a2a-chat callers
// (#6090) are rendered exactly when the a2a-chat audience is, naming the A2A
// gateway's ServiceAccount alone. Turning Chat off drops both, so no binding
// is left behind for a role nothing confers, and a CR's env can't set the
// callers either way: it would choose who holds the role.
func TestTheA2AChatBindingGoesWithItsAudience(t *testing.T) {
	gateway := "system:serviceaccount:test-ns:test-agent-a2a-gateway"
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		armed bool
	}{
		{"chat on", gchatTestAgent("next", true), true},
		{"chat off", gchatTestAgent("next", false), false},
		{"no chat at all", a2aTestAgent(), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.agent.Spec.Deployment == nil {
				tc.agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
			}
			tc.agent.Spec.Deployment.Env = append(tc.agent.Spec.Deployment.Env,
				corev1.EnvVar{Name: credentialProxyA2AChatCallersEnvVar, Value: "system:serviceaccount:test-ns:chosen-by-the-cr"})
			env := buildCredentialProxyDeployment(tc.agent, "policy-hash").Spec.Template.Spec.Containers[0].Env
			_, audience := brokerEnvValue(env, credentialProxyA2AChatAudienceEnvVar)
			var callers []string
			for _, e := range env {
				if e.Name == credentialProxyA2AChatCallersEnvVar {
					callers = append(callers, e.Value)
				}
			}
			if tc.armed {
				if !audience || len(callers) != 1 || callers[0] != gateway {
					t.Errorf("armed: audience present=%v, callers %q; want the audience and exactly %q", audience, callers, gateway)
				}
				return
			}
			if audience || len(callers) != 0 {
				t.Errorf("unarmed: audience present=%v, callers %q; want neither", audience, callers)
			}
		})
	}
}

// TestTheBrokerArmsTheA2ARelayWhateverTheModeSays: a CR with no spec.mode,
// and one still carrying the retired "today", render the A2A relay pair and
// not the legacy subscription: the mode is no longer a switch between the
// two consumers.
func TestTheBrokerArmsTheA2ARelayWhateverTheModeSays(t *testing.T) {
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
	}{
		{"no mode with chat", gchatTestAgent("", true)},
		{"a stored today with chat", gchatTestAgent("today", true)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := buildCredentialProxyDeployment(tc.agent, "policy-hash").Spec.Template.Spec.Containers[0].Env
			if value, found := brokerEnvValue(env, "GOOGLE_CHAT_SUBSCRIPTION_NAME"); found {
				t.Errorf("legacy subscription %q rendered; spec.mode must not select the legacy consumer", value)
			}
			for _, name := range []string{a2aGoogleChatSubscriptionEnvVar, credentialProxyA2AChatAudienceEnvVar} {
				if _, found := brokerEnvValue(env, name); !found {
					t.Errorf("%s not rendered; the A2A relay is not armed", name)
				}
			}
			if callers, _ := brokerEnvValue(env, "CREDENTIAL_PROXY_ALLOWED_CALLERS"); !strings.Contains(callers, "a2a-gateway") {
				t.Errorf("the A2A gateway is not a broker caller: %q", callers)
			}
		})
	}
}

// TestNoRenderCarriesBothChatSubscriptions walks every container the
// operator renders for one CR, with and without a spec.mode, and asserts the
// two subscription variables never meet. This is the double-answer guard
// in one assertion.
func TestNoRenderCarriesBothChatSubscriptions(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no mode": gchatTestAgent("", true), "next": gchatTestAgent("next", true)} {
		containers := buildCredentialProxyDeployment(agent, "h").Spec.Template.Spec.Containers
		containers = append(containers, buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers...)
		containers = append(containers, buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{}).Spec.Containers...)
		legacy, a2a := false, false
		for _, c := range containers {
			env := envMapOf(c.Env)
			if _, ok := env["GOOGLE_CHAT_SUBSCRIPTION_NAME"]; ok {
				legacy = true
			}
			if _, ok := env[a2aGoogleChatSubscriptionEnvVar]; ok {
				a2a = true
			}
		}
		if legacy && a2a {
			t.Errorf("%s: both Chat subscription variables are rendered; every message would be answered twice", name)
		}
		if !legacy && !a2a {
			t.Errorf("%s: neither Chat subscription variable is rendered; Chat is enabled and nobody consumes it", name)
		}
	}
}

// TestTheBrokerFenceAdmitsTheGatewayWhenArmed: TokenReview rejects a caller
// the broker does not serve; the NetworkPolicy is the layer that keeps it
// from opening the connection, and the A2A gateway pod must be a peer on
// the broker port when, and only when, it is a caller.
func TestTheBrokerFenceAdmitsTheGatewayWhenArmed(t *testing.T) {
	armed := buildCredentialProxyNetworkPolicy(gchatTestAgent("next", true))
	from := armed.Spec.Ingress[0].From
	if len(from) != 4 {
		t.Fatalf("armed: %d peers on the broker port, want 4 (sandbox, gateway, A2A gateway, MCP): %#v", len(from), from)
	}
	var found bool
	for _, peer := range from {
		if peer.PodSelector != nil && peer.PodSelector.MatchLabels["app"] == "test-agent-a2a-gateway" {
			found = true
			if peer.NamespaceSelector != nil || peer.IPBlock != nil {
				t.Errorf("the A2A gateway peer reaches outside the namespace: %#v", peer)
			}
		}
	}
	if !found {
		t.Error("the A2A gateway pod is not a peer; its relay pulls would be refused before TokenReview")
	}
	// Unarmed, the A2A gateway is still a peer: its report reader calls the
	// store routes on every install (a2a_report_reader.go).
	for _, agent := range []*agentv1alpha1.PlatformAgent{gchatTestAgent("next", false), a2aTestAgent()} {
		if got := len(buildCredentialProxyNetworkPolicy(agent).Spec.Ingress[0].From); got != 4 {
			t.Errorf("unarmed: %d peers, want the four default renders (sandbox, gateway, A2A gateway, MCP)", got)
		}
	}
}

// TestTheLegacyChatConsumerIsNotRendered: the Hermes google_chat platform,
// its relay env on the gateway container and its pins in the managed .env
// are gone from every install, whatever spec.mode says.
func TestTheLegacyChatConsumerIsNotRendered(t *testing.T) {
	legacyNames := []string{"GOOGLE_CHAT_RELAY_URL", "GOOGLE_CHAT_PROJECT_ID", "GOOGLE_CHAT_SUBSCRIPTION_NAME", "GOOGLE_CHAT_ALLOWED_USERS", "GOOGLE_CHAT_ALLOW_ALL_USERS"}
	for _, tc := range []struct {
		name   string
		agent  *agentv1alpha1.PlatformAgent
		legacy bool
	}{
		{"no mode with chat", gchatTestAgent("", true), false},
		{"a stored today with chat", gchatTestAgent("today", true), false},
		{"next with chat", gchatTestAgent("next", true), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", nil, renderOptions{})
			env := envMapOf(brokerContainerNamed(pod.Spec.Containers, "platform-agent").Env)
			managed := renderManagedEnv(tc.agent)
			config := renderConfigYAML(tc.agent, nil)
			for _, name := range legacyNames {
				_, inEnv := env[name]
				inManaged := strings.Contains(managed, name+"=")
				if inEnv != tc.legacy {
					t.Errorf("%s in the gateway container env = %v, want %v", name, inEnv, tc.legacy)
				}
				if inManaged != tc.legacy {
					t.Errorf("%s in the managed .env = %v, want %v", name, inManaged, tc.legacy)
				}
			}
			enabled := strings.Contains(config, "google_chat:\n    enabled: true")
			if enabled != tc.legacy {
				t.Errorf("platforms.google_chat.enabled rendered %v, want %v; config:\n%s", enabled, tc.legacy, config)
			}
		})
	}
}

// TestTheAllowlistIsNormalizedTheWayTheGatewayReadsIt: the list the gateway
// sees is normalized with its own grammar (joined, split on commas, trimmed,
// empties dropped), and the allow-all decision is the legacy consumer's rule
// on the RAW CR list (allowAllUsers: absent or a single empty string). So a
// degenerate list - whitespace or commas only - is a restriction to nobody,
// which the gateway announces at boot, never a silent widening to everyone.
func TestTheAllowlistIsNormalizedTheWayTheGatewayReadsIt(t *testing.T) {
	for _, tc := range []struct {
		name     string
		users    []string
		wantList string
		wantAll  string
	}{
		{"whitespace only", []string{" "}, "", "false"},
		{"empty strings only", []string{"", "  "}, "", "false"},
		{"padded and empty entries", []string{" a@example.com ", "", "b@example.com"}, "a@example.com,b@example.com", "false"},
		// The gateway splits the JOINED string on commas, so an entry that is
		// only commas and whitespace is empty on its side too, and an entry
		// that holds a comma is two entries there.
		{"commas only", []string{","}, "", "false"},
		{"commas and whitespace", []string{" , ", ",,"}, "", "false"},
		{"a comma inside one entry", []string{"a@example.com, b@example.com"}, "a@example.com,b@example.com", "false"},
		{"nil", nil, "", "true"},
		{"the legacy pin's single empty string", []string{""}, "", "true"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := gchatTestAgent("next", true)
			agent.Spec.Integration.GoogleChat.AllowedUsers = tc.users
			env := envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
			if got := env[a2aGchatAllowedUsersEnvVar].Value; got != tc.wantList {
				t.Errorf("%s = %q, want %q", a2aGchatAllowedUsersEnvVar, got, tc.wantList)
			}
			if got := env[a2aGchatAllowAllUsersEnvVar].Value; got != tc.wantAll {
				t.Errorf("%s = %q, want %q", a2aGchatAllowAllUsersEnvVar, got, tc.wantAll)
			}
		})
	}
}

// TestTheHomeChannelReachesTheArmedGateway: the chat.notify route posts
// proactive messages to googleChat.homeChannel, so the armed gateway carries
// it, trimmed, and an install with no home channel renders none, which leaves
// the route serving conversation requests only.
func TestTheHomeChannelReachesTheArmedGateway(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	for _, tc := range []struct {
		name, home, want string
		present          bool
	}{
		{"set", "spaces/AAAA", "spaces/AAAA", true},
		{"padded", "  spaces/AAAA ", "spaces/AAAA", true},
		{"unset", "", "", false},
		{"blank", "   ", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := gchatTestAgent("next", true)
			agent.Spec.Integration.GoogleChat.HomeChannel = tc.home
			env := envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aGchatHomeChannelEnvVar]
			if ok != tc.present || got.Value != tc.want {
				t.Errorf("%s = %q (present=%v), want %q (present=%v)", a2aGchatHomeChannelEnvVar, got.Value, ok, tc.want, tc.present)
			}
		})
	}
}

// TestTheAgentRoutesProactivePostsToTheGatewayExactlyWhenArmed: the agent
// container is told, in A2A_NOTIFY_CONVERSATIONS, every platform whose route
// the gateway arms, home channel or not, Chat first, and in
// A2A_NOTIFY_PLATFORM the armed platforms whose home channel the CR sets.
// The second may be absent; the agent then sends home posts to Slack's
// projected channel or to every armed route. Both read CR fields only, so a
// learned channel rolls no pod. Telling either with no route behind it sends
// posts to a subject nobody answers.
func TestTheAgentRoutesProactivePostsToTheGatewayExactlyWhenArmed(t *testing.T) {
	for _, tc := range []struct {
		name                            string
		agent                           *agentv1alpha1.PlatformAgent
		wantPlatform, wantConversations string // "" for absent
	}{
		{"no mode with chat", gchatTestAgent("", true), "", "google_chat"},
		{"a stored today with chat", gchatTestAgent("today", true), "", "google_chat"},
		{"next with chat", withHome(gchatTestAgent("next", true), "spaces/AAAA"), "google_chat", "google_chat"},
		{"next with chat, no home channel", gchatTestAgent("next", true), "", "google_chat"},
		{"next with slack, no home channel", slackTestAgent("next", true), "", "slack"},
		// Both backends share the gateway, so both carry conversation
		// reports; the platform list names the ones with a CR home.
		{"next with chat and slack, no homes", chatAndSlackTestAgent("next"), "", "google_chat,slack"},
		{"next with chat and slack, slack home only", withSlackHomeChannel(chatAndSlackTestAgent("next"), "C0HOME"), "slack", "google_chat,slack"},
		{"next with chat and slack, chat home only", withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), "google_chat", "google_chat,slack"},
		{"next with chat and slack, both homes", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), "C0HOME"), "google_chat,slack", "google_chat,slack"},
		// A malformed home drops only that platform's route; the other stays.
		{"next with chat and slack, slack home a name", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), "#ops"), "google_chat", "google_chat"},
		{"next with chat and slack, chat home not a space", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "AAAA"), "C0HOME"), "slack", "slack"},
		{"next with chat and slack, both homes malformed", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "AAAA"), "#ops"), "", ""},
		{"next with chat, not a space", withHome(gchatTestAgent("next", true), "spaces/AAAA/threads/B"), "", ""},
		{"next with chat, bare id", withHome(gchatTestAgent("next", true), "AAAA"), "", ""},
		{"next without chat", withHome(gchatTestAgent("next", false), "spaces/AAAA"), "", ""},
		{"no mode with chat and home", withHome(gchatTestAgent("", true), "spaces/AAAA"), "google_chat", "google_chat"},
		{"no mode with chat and slack", chatAndSlackTestAgent(""), "", "google_chat,slack"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", nil, renderOptions{})
			env := envMapOf(brokerContainerNamed(pod.Spec.Containers, "platform-agent").Env)
			for name, want := range map[string]string{a2aNotifyPlatformEnvVar: tc.wantPlatform, a2aNotifyConversationsEnvVar: tc.wantConversations} {
				got, ok := env[name]
				if ok != (want != "") {
					t.Fatalf("%s present = %v, want %v", name, ok, want != "")
				}
				if ok && got.Value != want {
					t.Errorf("%s = %q, want %q (the platform names the agent-side callers use)", name, got.Value, want)
				}
			}
			if tc.wantConversations != "" {
				for _, name := range []string{"GOOGLE_CHAT_RELAY_URL", "SLACK_RELAY_URL"} {
					if _, ok := env[name]; ok {
						t.Errorf("the notify route and the legacy Hermes relay env %s both render", name)
					}
				}
			}
		})
	}
}

// TestNotifyPlatformsOrderIsChatThenSlack: the conversations list names every
// armed route, Chat before Slack, whatever home channels are set, and Slack
// alone on a Slack-only install.
func TestNotifyPlatformsOrderIsChatThenSlack(t *testing.T) {
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		want  []string
	}{
		{"chat and slack, no homes", chatAndSlackTestAgent("next"), []string{"google_chat", "slack"}},
		{"chat and slack, slack home", withSlackHomeChannel(chatAndSlackTestAgent("next"), "C0HOME"), []string{"google_chat", "slack"}},
		{"chat and slack, chat home", withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), []string{"google_chat", "slack"}},
		{"chat only, no home", gchatTestAgent("next", true), []string{"google_chat"}},
		{"slack only", slackTestAgent("next", true), []string{"slack"}},
		{"no mode", chatAndSlackTestAgent(""), []string{"google_chat", "slack"}},
	} {
		if got := a2aNotifyPlatforms(tc.agent); !slices.Equal(got, tc.want) {
			t.Errorf("%s: a2aNotifyPlatforms = %q, want %q", tc.name, got, tc.want)
		}
	}
}

// TestNotifyHomePlatformsAreTheArmedRoutesWithACRHome: the platform list
// names the armed routes whose CR home channel is set and well-formed, Chat
// before Slack, and is empty when none is: no fallback to every armed route,
// and no admitted record, which only the projected file carries.
func TestNotifyHomePlatformsAreTheArmedRoutesWithACRHome(t *testing.T) {
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		want  []string
	}{
		{"chat and slack, no homes", chatAndSlackTestAgent("next"), nil},
		{"chat and slack, slack home", withSlackHomeChannel(chatAndSlackTestAgent("next"), "C0HOME"), []string{"slack"}},
		{"chat and slack, chat home", withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), []string{"google_chat"}},
		{"chat and slack, both homes", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "spaces/AAAA"), "C0HOME"), []string{"google_chat", "slack"}},
		{"chat and slack, chat home not a space", withSlackHomeChannel(withHome(chatAndSlackTestAgent("next"), "AAAA"), "C0HOME"), []string{"slack"}},
		{"chat only, no home", gchatTestAgent("next", true), nil},
		{"chat only, home", withHome(gchatTestAgent("next", true), "spaces/AAAA"), []string{"google_chat"}},
		{"slack only, no home", slackTestAgent("next", true), nil},
		{"slack only, home", withSlackHomeChannel(slackTestAgent("next", true), "C0HOME"), []string{"slack"}},
		{"no mode, both homes", withSlackHomeChannel(withHome(chatAndSlackTestAgent(""), "spaces/AAAA"), "C0HOME"), []string{"google_chat", "slack"}},
	} {
		if got := a2aNotifyHomePlatforms(tc.agent); !slices.Equal(got, tc.want) {
			t.Errorf("%s: a2aNotifyHomePlatforms = %q, want %q", tc.name, got, tc.want)
		}
	}
}

// TestTheAgentCarriesNoChatHomeChannel: the agent container carries no
// GOOGLE_CHAT_HOME_CHANNEL, whatever the CR sets and whatever spec.mode
// says: the platform list carries Chat's home, and an added variable would
// roll the pod on upgrade.
func TestTheAgentCarriesNoChatHomeChannel(t *testing.T) {
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
	}{
		{"next with chat and slack, chat home set", withHome(chatAndSlackTestAgent("next"), "spaces/AAAA")},
		{"next with chat, home set", withHome(gchatTestAgent("next", true), "spaces/AAAA")},
		{"next slack only", withSlackHomeChannel(slackTestAgent("next", true), "C0HOME")},
		{"no mode with chat and home", withHome(gchatTestAgent("", true), "spaces/AAAA")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", nil, renderOptions{})
			for _, e := range brokerContainerNamed(pod.Spec.Containers, "platform-agent").Env {
				if e.Name == "GOOGLE_CHAT_HOME_CHANNEL" {
					t.Errorf("GOOGLE_CHAT_HOME_CHANNEL = %q, want absent", e.Value)
				}
			}
		})
	}
}

func withHome(agent *agentv1alpha1.PlatformAgent, home string) *agentv1alpha1.PlatformAgent {
	agent.Spec.Integration.GoogleChat.HomeChannel = home
	return agent
}

func withSlackHomeChannel(agent *agentv1alpha1.PlatformAgent, home string) *agentv1alpha1.PlatformAgent {
	agent.Spec.Integration.Slack.HomeChannel = home
	return agent
}

// TestGchatAnswerFeedbackOffIsTheOnlyRenderedState: googleChat.answerFeedback
// reaches the gateway only as its off switch, and only when Chat is the
// gateway's backend; unset or true renders nothing.
func TestGchatAnswerFeedbackOffIsTheOnlyRenderedState(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	off, on := false, true
	for _, tc := range []struct {
		name    string
		agent   *agentv1alpha1.PlatformAgent
		setting *bool
		want    string
		present bool
	}{
		{"unset", gchatTestAgent("next", true), nil, "", false},
		{"true", gchatTestAgent("next", true), &on, "", false},
		{"false", gchatTestAgent("next", true), &off, "false", true},
		{"false with no mode", gchatTestAgent("", true), &off, "false", true},
		{"false with chat disabled", gchatTestAgent("next", false), &off, "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.agent.Spec.Integration.GoogleChat.AnswerFeedback = tc.setting
			env := envMapOf(buildA2AGatewayDeployment(tc.agent).Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aGchatAnswerFeedbackEnvVar]
			if ok != tc.present || got.Value != tc.want {
				t.Errorf("%s = %q (rendered %v), want %q (rendered %v)", a2aGchatAnswerFeedbackEnvVar, got.Value, ok, tc.want, tc.present)
			}
		})
	}
}

func TestGoogleChatServiceAccountReachesBrokerOnlyWhenSet(t *testing.T) {
	const chatSA = "kubeagents-chat-gsa@workspace-chat-proj.iam.gserviceaccount.com"
	for _, tc := range []struct {
		name    string
		enabled bool
		sa      string
		want    string
		present bool
	}{
		{"same-project unset", true, "", "", false},
		{"whitespace only", true, "   ", "", false},
		{"cross-project set", true, chatSA, chatSA, true},
		{"cross-project padded", true, " " + chatSA + " ", chatSA, true},
		{"chat disabled with sa set", false, chatSA, "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := gchatTestAgent("next", tc.enabled)
			agent.Spec.Integration.GoogleChat.ServiceAccountEmail = tc.sa
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: googleChatServiceAccountEnvVar, Value: "spoofed@evil.iam.gserviceaccount.com"}},
			}
			env := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec.Containers[0].Env
			got, ok := brokerEnvValue(env, googleChatServiceAccountEnvVar)
			if ok != tc.present || got != tc.want {
				t.Errorf("%s = %q (present=%v), want %q (present=%v)", googleChatServiceAccountEnvVar, got, ok, tc.want, tc.present)
			}
		})
	}
	if !credentialProxyExecTierEnvDropped[googleChatServiceAccountEnvVar] {
		t.Errorf("%s must be dropped from the exec tier env", googleChatServiceAccountEnvVar)
	}
}
