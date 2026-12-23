package controller

import (
	"os"
	"reflect"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	teamsTestSecret   = "teams-creds"
	teamsTestTenant   = "759d68f0-65ed-44cd-8487-ce6221b72b2a"
	teamsTestUser     = "05e62547-5ee7-41be-9639-155d9212be8f"
	teamsTestHome     = "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2"
	teamsTestAppIDKey = "TEAMS_APP_ID"
	teamsTestPassKey  = "TEAMS_APP_PASSWORD"
	// The one value spec.integration.teams.backend takes, and the value the
	// CRD refuses now but an object stored before that may still hold.
	teamsTestBackendGateway = "gateway"
	teamsTestBackendHermes  = "hermes"
	// The operator switch that kept Teams on Hermes. The operator no longer
	// reads it; an install may still set it.
	teamsTestRetiredSwitch = "A2A_TEAMS_BACKEND"
	// The prefix of the Hermes teams platform's env on the agent container
	// and in the managed .env.
	teamsTestHermesEnvPrefix = "TEAMS_"
)

// teamsTestAgent is a2aTestAgent with spec.integration.teams configured the
// way the CRD requires once it is enabled.
func teamsTestAgent(enabled bool) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		Teams: &agentv1alpha1.TeamsSpec{
			Enabled: ptr.To(enabled),
			AppIdSecretRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: teamsTestSecret}, Key: teamsTestAppIDKey,
			},
			AppPasswordSecretRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: teamsTestSecret}, Key: teamsTestPassKey,
			},
			TenantId:     teamsTestTenant,
			AllowedUsers: []string{teamsTestUser},
			HomeChannel:  teamsTestHome,
		},
	}
	return agent
}

// teamsBackendAgent is teamsTestAgent(true) naming a backend.
func teamsBackendAgent(backend string) *agentv1alpha1.PlatformAgent {
	agent := teamsTestAgent(true)
	agent.Spec.Integration.Teams.Backend = backend
	return agent
}

// TestTeamsArmsWheneverItIsEnabled: the gateway serves Teams for every agent
// that enables it. The operator switch that kept Teams on Hermes has no
// effect, and the CR's backend is not read: a stored object that still holds
// "hermes" gets the gateway like one that names "gateway" or nothing.
func TestTeamsArmsWheneverItIsEnabled(t *testing.T) {
	for _, tc := range []struct {
		name  string
		flag  string
		agent *agentv1alpha1.PlatformAgent
		armed bool
	}{
		{"switch unset, teams enabled", "", teamsTestAgent(true), true},
		{"retired switch off, teams enabled", "false", teamsTestAgent(true), true},
		{"retired switch on, teams enabled", "true", teamsTestAgent(true), true},
		{"retired switch off, the CR names the gateway", "false", teamsBackendAgent(teamsTestBackendGateway), true},
		{"switch unset, a stored hermes backend", "", teamsBackendAgent(teamsTestBackendHermes), true},
		{"retired switch off, a stored hermes backend", "false", teamsBackendAgent(teamsTestBackendHermes), true},
		{"retired switch off, teams disabled", "false", teamsTestAgent(false), false},
		{"switch unset, teams disabled", "", teamsTestAgent(false), false},
		{"switch unset, no integration", "", a2aTestAgent(), false},
		{"switch unset, slack only", "", slackTestAgent("next", true), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(teamsTestRetiredSwitch, tc.flag)
			if got := a2aTeamsArmed(tc.agent); got != tc.armed {
				t.Errorf("a2aTeamsArmed = %v, want %v", got, tc.armed)
			}
		})
	}
}

// TestTheCRDRefusesTheHermesTeamsBackend: the generated CRD, the file the API
// server enforces, holds spec.integration.teams.backend to the one value
// "gateway", so a write that names "hermes" is refused.
func TestTheCRDRefusesTheHermesTeamsBackend(t *testing.T) {
	raw, err := os.ReadFile("../../config/crd/bases/kubeagents.x-k8s.io_platformagents.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	versions := crd["spec"].(map[string]any)["versions"].([]any)
	if len(versions) == 0 {
		t.Fatal("the CRD serves no version")
	}
	for _, version := range versions {
		node := version
		for _, key := range []string{"schema", "openAPIV3Schema", "properties", "spec", "properties", "integration", "properties", "teams", "properties", "backend"} {
			next, ok := node.(map[string]any)[key]
			if !ok {
				t.Fatalf("the CRD has no %q on the way to spec.integration.teams.backend", key)
			}
			node = next
		}
		backend := node.(map[string]any)
		if !reflect.DeepEqual(backend["enum"], []any{teamsTestBackendGateway}) {
			t.Errorf("enum = %v, want %s alone", backend["enum"], teamsTestBackendGateway)
		}
		if _, defaulted := backend["default"]; defaulted {
			t.Errorf("the field has a schema default (%v); the API server would write it into every stored object it reads", backend["default"])
		}
	}
}

// TestNoHermesTeamsPathIsRendered: with Teams enabled the gateway carries the
// Teams backend and the Hermes side renders none of its own: no Teams env on
// the agent container, no Teams key in the managed .env but the relay URL
// pinned empty, and the Hermes teams
// platform off in config.yaml, so one consumer pulls the broker's queue. That
// holds with the retired operator switch off and for a stored object that
// still holds backend "hermes"; the broker keeps the app credential.
func TestNoHermesTeamsPathIsRendered(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	for _, tc := range []struct {
		name    string
		flag    string
		backend string
	}{
		{"no backend named", "", ""},
		{"no backend named, retired switch off", "false", ""},
		{"the CR names the gateway", "", teamsTestBackendGateway},
		{"a stored hermes backend", "", teamsTestBackendHermes},
		{"a stored hermes backend, retired switch off", "false", teamsTestBackendHermes},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(teamsTestRetiredSwitch, tc.flag)
			agent := teamsBackendAgent(tc.backend)
			gateway := envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
			if got := gateway[a2aTeamsRelayURLEnvVar].Value; got != credentialProxyBaseURL(agent) {
				t.Errorf("%s on the A2A gateway = %q, want the broker", a2aTeamsRelayURLEnvVar, got)
			}
			dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})
			for name := range envMapOf(dep.Spec.Template.Spec.Containers[0].Env) {
				if strings.HasPrefix(name, teamsTestHermesEnvPrefix) {
					t.Errorf("%s rendered on the Hermes gateway", name)
				}
			}
			for _, line := range strings.Split(renderManagedEnv(agent), "\n") {
				if strings.HasPrefix(line, teamsTestHermesEnvPrefix) && line != teamsRelayURLEnvVar+"=" {
					t.Errorf("the managed .env pins a Hermes Teams key: %q", line)
				}
			}
			config := renderConfigYAML(agent, nil)
			if !strings.Contains(config, "teams:\n    enabled: false") {
				t.Errorf("platforms.teams.enabled is not rendered false; config:\n%s", config)
			}
			if strings.Contains(config, "typing_status_text") {
				t.Errorf("a Hermes typing text is rendered; config:\n%s", config)
			}
			if _, ok := brokerEnvOf(agent)["TEAMS_APP_ID"]; !ok {
				t.Error("the broker lost its TEAMS_APP_ID")
			}
		})
	}
}

// TestTheManagedEnvPinsTheTeamsRelayURLEmpty: the managed .env holds the line
// TEAMS_RELAY_URL= with an empty value, once and as its last line, on each
// render: with Teams on, with Teams off, with no integration, for a stored
// "hermes" backend, and with a plugin set. Two renders give the same text.
func TestTheManagedEnvPinsTheTeamsRelayURLEmpty(t *testing.T) {
	plugins := []*agentv1alpha1.AgentPlugin{pubsubPlugin("stockout", stockoutPluginConfig)}
	teamsInProject := agentInProject("my-gcp-project")
	teamsInProject.Spec.Integration = teamsTestAgent(true).Spec.Integration
	for _, tc := range []struct {
		name    string
		agent   *agentv1alpha1.PlatformAgent
		plugins []*agentv1alpha1.AgentPlugin
	}{
		{"teams on", teamsTestAgent(true), nil},
		{"teams off", teamsTestAgent(false), nil},
		{"no integration", a2aTestAgent(), nil},
		{"a stored hermes backend", teamsBackendAgent(teamsTestBackendHermes), nil},
		{"teams on, a plugin set", teamsInProject, plugins},
		{"no integration, a plugin set", agentInProject("my-gcp-project"), plugins},
	} {
		t.Run(tc.name, func(t *testing.T) {
			managed := buildConfigMapData(tc.agent, tc.plugins)[managedEnvKey]
			var pinned []string
			for _, line := range strings.Split(managed, "\n") {
				if key, _, _ := strings.Cut(line, "="); key == teamsRelayURLEnvVar {
					pinned = append(pinned, line)
				}
			}
			if want := []string{teamsRelayURLEnvVar + "="}; !reflect.DeepEqual(pinned, want) {
				t.Errorf("the managed .env lines for %s = %q, want %q:\n%s", teamsRelayURLEnvVar, pinned, want, managed)
			}
			if !strings.HasSuffix(managed, "\n"+teamsRelayURLEnvVar+"=\n") {
				t.Errorf("%s is not the last line of the managed .env:\n%s", teamsRelayURLEnvVar, managed)
			}
			if again := buildConfigMapData(tc.agent, tc.plugins)[managedEnvKey]; again != managed {
				t.Errorf("two renders of the managed .env differ:\n%s\n---\n%s", managed, again)
			}
		})
	}
}

// TestAnArmedGatewayCarriesTheTeamsBackend: armed, the gateway carries the
// Teams relay URL (the broker), the CR's gates as the CRD defines them, the
// tenant and the home channel, the projected relay token, and no Discord
// reference.
func TestAnArmedGatewayCarriesTheTeamsBackend(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := teamsTestAgent(true)
	dep := buildA2AGatewayDeployment(agent)
	container := dep.Spec.Template.Spec.Containers[0]
	env := envMapOf(container.Env)
	for name, want := range map[string]string{
		a2aTeamsRelayURLEnvVar:      credentialProxyBaseURL(agent),
		a2aTeamsTokenPathEnvVar:     a2aGchatTokenPath,
		a2aTeamsAllowedUsersEnvVar:  teamsTestUser,
		a2aTeamsAllowAllUsersEnvVar: "false",
		a2aTeamsTenantIDEnvVar:      teamsTestTenant,
		a2aTeamsHomeChannelEnvVar:   teamsTestHome,
	} {
		if got := env[name].Value; got != want {
			t.Errorf("%s = %q, want %q", name, got, want)
		}
	}
	if _, ok := env[a2aTeamsAdaptiveCardsEnvVar]; ok {
		t.Error("the card switch is rendered although the CR leaves it on")
	}
	if _, ok := env["DISCORD_TOKEN"]; ok {
		t.Error("DISCORD_TOKEN is rendered beside the Teams backend")
	}
	mounted := false
	for _, m := range container.VolumeMounts {
		if m.Name == a2aGchatTokenVolume && m.MountPath == a2aGchatTokenDir {
			mounted = true
		}
	}
	if !mounted {
		t.Error("the relay token is not mounted on a Teams-only gateway")
	}
	projected := false
	for _, v := range dep.Spec.Template.Spec.Volumes {
		if v.Name == a2aGchatTokenVolume && v.Projected != nil {
			projected = true
		}
	}
	if !projected {
		t.Error("the relay token volume is not projected on a Teams-only gateway")
	}
	// The gates follow the CRD: an empty list with the switch off admits
	// nobody; the switch on admits everyone; the card switch renders only
	// when off.
	agent.Spec.Integration.Teams.AllowedUsers = nil
	agent.Spec.Integration.Teams.AdaptiveCards = ptr.To(false)
	env = envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
	if env[a2aTeamsAllowAllUsersEnvVar].Value != "false" || env[a2aTeamsAllowedUsersEnvVar].Value != "" {
		t.Errorf("empty list, switch off: allow-all %q, list %q", env[a2aTeamsAllowAllUsersEnvVar].Value, env[a2aTeamsAllowedUsersEnvVar].Value)
	}
	if env[a2aTeamsAdaptiveCardsEnvVar].Value != "false" {
		t.Errorf("card switch %q, want false", env[a2aTeamsAdaptiveCardsEnvVar].Value)
	}
	agent.Spec.Integration.Teams.AllowAllUsers = ptr.To(true)
	agent.Spec.Integration.Teams.AllowedUsers = []string{teamsTestUser}
	env = envMapOf(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env)
	if env[a2aTeamsAllowAllUsersEnvVar].Value != "true" {
		t.Errorf("switch on with a list: allow-all %q, want true", env[a2aTeamsAllowAllUsersEnvVar].Value)
	}
}

// TestATeamsOnlyGatewayIsABrokerCaller: with Teams armed and Google Chat
// off, the broker still admits the gateway: its caller list, its ingress
// NetworkPolicy and the a2a-chat audience it confers the role by.
func TestATeamsOnlyGatewayIsABrokerCaller(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := teamsTestAgent(true)
	gatewaySA := "system:serviceaccount:" + agent.Namespace + ":" + a2aGatewayName(agent)
	if callers := allowedBrokerCallers(agent, brokerCallerOwnership{}); !strings.Contains(callers, gatewaySA) {
		t.Errorf("broker callers %q lack the A2A gateway", callers)
	}
	admitted := false
	for _, rule := range buildCredentialProxyNetworkPolicy(agent).Spec.Ingress {
		for _, peer := range rule.From {
			if peer.PodSelector != nil && peer.PodSelector.MatchLabels["app"] == a2aGatewayName(agent) {
				admitted = true
			}
		}
	}
	if !admitted {
		t.Error("the broker's NetworkPolicy does not admit the A2A gateway pod")
	}
	broker := brokerEnvOf(agent)
	if broker[credentialProxyA2AChatAudienceEnvVar].Value != credentialProxyA2AChatAudience {
		t.Errorf("the broker is not told the a2a-chat audience: %+v", broker[credentialProxyA2AChatAudienceEnvVar])
	}
	if got := broker[credentialProxyA2AChatCallersEnvVar].Value; got != a2aGatewayBrokerCaller(agent) {
		t.Errorf("the broker is not told the a2a-chat binding: %s = %q, want the gateway's ServiceAccount", credentialProxyA2AChatCallersEnvVar, got)
	}
	// Teams off: the gateway stays a broker caller on every install (its
	// report reader calls the store routes), but neither a2a-chat value
	// renders, so the role it is admitted to does not widen.
	agent = teamsTestAgent(false)
	if callers := allowedBrokerCallers(agent, brokerCallerOwnership{}); !strings.Contains(callers, gatewaySA) {
		t.Errorf("broker callers %q dropped the A2A gateway with Teams off; the report reader still calls the broker", callers)
	}
	broker = brokerEnvOf(agent)
	if _, ok := broker[credentialProxyA2AChatCallersEnvVar]; ok {
		t.Errorf("the a2a-chat binding rendered with no relay armed: %+v", broker[credentialProxyA2AChatCallersEnvVar])
	}
	if _, ok := broker[credentialProxyA2AChatAudienceEnvVar]; ok {
		t.Error("the a2a-chat audience is rendered while Teams is off")
	}
}

// brokerEnvOf is the credential-proxy container's env for agent, keyed by
// name, as the broker Deployment renders it.
func brokerEnvOf(agent *agentv1alpha1.PlatformAgent) map[string]corev1.EnvVar {
	return envMapOf(buildCredentialProxyEnvForPlugins(agent, nil, brokerCallerOwnership{}, credentialProxyProfileConfig{}))
}

// TestChatAndTeamsShareOneRelayToken: with both relay-backed backends armed
// the gateway mounts the token once and carries both relay URLs.
func TestChatAndTeamsShareOneRelayToken(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := gchatTestAgent("next", true)
	agent.Spec.Integration.Teams = teamsTestAgent(true).Spec.Integration.Teams
	dep := buildA2AGatewayDeployment(agent)
	count := 0
	for _, v := range dep.Spec.Template.Spec.Volumes {
		if v.Name == a2aGchatTokenVolume {
			count++
		}
	}
	if count != 1 {
		t.Fatalf("relay token volume rendered %d times", count)
	}
	env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)
	if env[a2aGchatRelayURLEnvVar].Value == "" || env[a2aTeamsRelayURLEnvVar].Value == "" {
		t.Error("both relay URLs should be rendered")
	}
}

// TestAnUnarmedGatewayCarriesNoTeamsEnv: with Teams disabled, the gateway
// carries no Teams env and keeps the Discord reference.
func TestAnUnarmedGatewayCarriesNoTeamsEnv(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	env := envMapOf(buildA2AGatewayDeployment(teamsTestAgent(false)).Spec.Template.Spec.Containers[0].Env)
	for n := range env {
		if strings.HasPrefix(n, "A2A_TEAMS_") {
			t.Errorf("%s is rendered on a gateway Teams does not arm", n)
		}
	}
	if e, ok := env["DISCORD_TOKEN"]; !ok || e.ValueFrom.SecretKeyRef.Name != a2aDiscordBotSecretName {
		t.Errorf("DISCORD_TOKEN = %+v, want the optional discord-bot reference", e)
	}
}

// TestTeamsJoinsTheNotifyPlatforms: armed, Teams is a conversation route the
// agent side may report a card back to, and a home platform when the CR
// names a home channel.
func TestTeamsJoinsTheNotifyPlatforms(t *testing.T) {
	agent := teamsTestAgent(true)
	if got := a2aNotifyPlatforms(agent); strings.Join(got, ",") != a2aNotifyPlatformTeams {
		t.Errorf("notify platforms %v, want teams alone", got)
	}
	if got := a2aNotifyHomePlatforms(agent); strings.Join(got, ",") != a2aNotifyPlatformTeams {
		t.Errorf("home platforms %v, want teams alone", got)
	}
	agent.Spec.Integration.Teams.HomeChannel = " "
	if got := a2aNotifyHomePlatforms(agent); len(got) != 0 {
		t.Errorf("home platforms %v with a blank home channel", got)
	}
	if got := a2aNotifyPlatforms(agent); strings.Join(got, ",") != a2aNotifyPlatformTeams {
		t.Errorf("notify platforms %v with a blank home channel, want teams (conversation posts)", got)
	}
	// A home the gateway refuses (NewTeamsNotifier: whitespace inside, or a
	// URL) drops the whole route there, so the agent is told of neither.
	for _, malformed := range []string{"19:a b@thread.tacv2", "https://teams.microsoft.com/l/channel/x", "spaces/AAA", "C0123ABCD", "19:", "a:", "19:abc@thread.tacv2/General?groupId=1", "19:a\u00a0b@thread.tacv2", teamsTestHome + ";messageid=1794603936403", teamsTestHome + ";messageId=1794603936403"} {
		agent.Spec.Integration.Teams.HomeChannel = malformed
		if got := a2aNotifyPlatforms(agent); len(got) != 0 {
			t.Errorf("notify platforms %v with home %q, which the gateway refuses", got, malformed)
		}
		if got := a2aNotifyHomePlatforms(agent); len(got) != 0 {
			t.Errorf("home platforms %v with home %q", got, malformed)
		}
	}
	for _, good := range []string{teamsTestHome, "19:group@thread.v2", "a:1UxxASmI_WSV5PQj3K0Nd3K292l62BfKLXmPpH6cQlZN7Ogxu7L_EoFVo9EhRcJ4ybzI"} {
		agent.Spec.Integration.Teams.HomeChannel = good
		if got := a2aNotifyHomePlatforms(agent); strings.Join(got, ",") != a2aNotifyPlatformTeams {
			t.Errorf("home platforms %v with home %q, which the gateway takes", got, good)
		}
	}
	agent.Spec.Integration.Teams.HomeChannel = teamsTestHome
	agent.Spec.Integration.Teams.Enabled = ptr.To(false)
	if got := a2aNotifyPlatforms(agent); len(got) != 0 {
		t.Errorf("notify platforms %v while Teams is off", got)
	}
}

// TestAnArmedTeamsBackendIsAChatPlatform: NoChatPlatform says nothing the
// agent raises unprompted reaches chat; the gateway serves an enabled Teams
// and the delivery resolver names it, so the condition is absent. With Teams
// off and no other platform it stands.
func TestAnArmedTeamsBackendIsAChatPlatform(t *testing.T) {
	if msg := noChatPlatformMsg(teamsTestAgent(true)); msg != "" {
		t.Errorf("NoChatPlatform set with the Teams backend armed: %q", msg)
	}
	if msg := noChatPlatformMsg(teamsTestAgent(false)); msg == "" {
		t.Error("NoChatPlatform absent while Teams is off and no other platform is enabled")
	}
}

// TestTheBrokerLearnsTheTeamsConsumerFromTheOperator: the broker admits the
// a2a-chat role on its Teams routes only while CREDENTIAL_PROXY_TEAMS_A2A_CALLER
// reads true, which the operator renders exactly when the gateway's Teams
// backend is armed; a Chat-only gateway, or a disabled Teams, gets no such word.
func TestTheBrokerLearnsTheTeamsConsumerFromTheOperator(t *testing.T) {
	if got := brokerEnvOf(teamsTestAgent(true))[credentialProxyTeamsA2ACallerEnvVar].Value; got != "true" {
		t.Errorf("%s = %q with the backend armed, want true", credentialProxyTeamsA2ACallerEnvVar, got)
	}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"teams disabled": teamsTestAgent(false),
		"chat only":      gchatTestAgent("next", true),
	} {
		if _, ok := brokerEnvOf(agent)[credentialProxyTeamsA2ACallerEnvVar]; ok {
			t.Errorf("%s: %s rendered", name, credentialProxyTeamsA2ACallerEnvVar)
		}
	}
}

// TestTheExecTierDropsTheTeamsCallerWord: the exec tier runs no relay and
// refuses the Teams routes, so the word that opens them to the gateway is not
// copied onto its pods, and turning Teams on or off rolls no exec replica.
func TestTheExecTierDropsTheTeamsCallerWord(t *testing.T) {
	if !credentialProxyExecTierEnvDropped[credentialProxyTeamsA2ACallerEnvVar] {
		t.Fatalf("%s is copied onto exec-tier pods", credentialProxyTeamsA2ACallerEnvVar)
	}
}

// TestTheTeamsTargetAllowlistReachesTheGateway: the CR's teams.allowedUsers
// gates a session's delegation to the platform agent as Chat's and Slack's
// lists do (A2A_TARGET_ALLOWED_USERS_TEAMS, lowercased): rendered while the
// backend is armed and allow-all is off, empty for an empty list (admits
// nobody), absent under allow-all and with Teams off.
func TestTheTeamsTargetAllowlistReachesTheGateway(t *testing.T) {
	agent := teamsTestAgent(true)
	agent.Spec.Integration.Teams.AllowedUsers = []string{" 05E62547-5EE7-41BE-9639-155D9212BE8F ", "29:1abc"}
	env := envMapOf(a2aTargetAllowlistEnv(agent))
	if got := env[a2aTargetAllowedUsersTeamsEnvVar].Value; got != "05e62547-5ee7-41be-9639-155d9212be8f,29:1abc" {
		t.Errorf("rendered %q", got)
	}
	agent.Spec.Integration.Teams.AllowedUsers = nil
	if v, ok := envMapOf(a2aTargetAllowlistEnv(agent))[a2aTargetAllowedUsersTeamsEnvVar]; !ok || v.Value != "" {
		t.Errorf("an empty list with allow-all off must render empty (admits nobody): %v %q", ok, v.Value)
	}
	agent.Spec.Integration.Teams.AllowAllUsers = ptr.To(true)
	if _, ok := envMapOf(a2aTargetAllowlistEnv(agent))[a2aTargetAllowedUsersTeamsEnvVar]; ok {
		t.Error("rendered under allow-all")
	}
	agent.Spec.Integration.Teams.Enabled = ptr.To(false)
	agent.Spec.Integration.Teams.AllowAllUsers = ptr.To(false)
	if _, ok := envMapOf(a2aTargetAllowlistEnv(agent))[a2aTargetAllowedUsersTeamsEnvVar]; ok {
		t.Error("rendered while Teams is off")
	}
}

// The operator's A2A_TEAMS_ANSWER_FEEDBACK=false reaches an armed gateway
// under the same name, and nothing else does: unset, "true" or a typo leaves
// the pod as it was, and an unarmed gateway never carries it.
func TestTheTeamsAnswerFeedbackSwitchReachesAnArmedGateway(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	for _, tc := range []struct {
		name  string
		armed bool
		flag  string
		want  bool
	}{
		{"armed, off", true, "false", true},
		{"armed, unset", true, "", false},
		{"armed, on", true, "true", false},
		{"armed, typo", true, "no", false},
		{"unarmed, off", false, "false", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aTeamsAnswerFeedbackEnvVar, tc.flag)
			dep := buildA2AGatewayDeployment(teamsTestAgent(tc.armed))
			if dep == nil {
				if tc.want {
					t.Fatal("no gateway Deployment although the backend is armed")
				}
				return
			}
			env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aTeamsAnswerFeedbackEnvVar]
			if ok != tc.want {
				t.Fatalf("rendered = %v, want %v", ok, tc.want)
			}
			if ok && got.Value != "false" {
				t.Errorf("value = %q, want false", got.Value)
			}
		})
	}
}

// The CR's answerFeedback turns answer feedback off on the gateway's Teams
// backend, as on Slack and Google Chat: false renders the off, true or unset
// renders nothing, and the operator's switch from before the field still
// turns it off beside a true.
func TestTheTeamsAnswerFeedbackFieldReachesTheGateway(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	off, on := false, true
	for _, tc := range []struct {
		name    string
		field   *bool
		flag    string
		backend string
		want    bool
	}{
		{"field off", &off, "", "", true},
		{"field on", &on, "", "", false},
		{"field unset", nil, "", "", false},
		{"field on, switch off", &on, "false", "", true},
		{"field off, the CR names the gateway", &off, "", teamsTestBackendGateway, true},
		{"field off, a stored hermes backend", &off, "", teamsTestBackendHermes, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aTeamsAnswerFeedbackEnvVar, tc.flag)
			agent := teamsBackendAgent(tc.backend)
			agent.Spec.Integration.Teams.AnswerFeedback = tc.field
			dep := buildA2AGatewayDeployment(agent)
			if dep == nil {
				if tc.want {
					t.Fatal("no gateway Deployment although the gateway serves Teams")
				}
				return
			}
			env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aTeamsAnswerFeedbackEnvVar]
			if ok != tc.want {
				t.Fatalf("rendered = %v, want %v", ok, tc.want)
			}
			if ok && got.Value != "false" {
				t.Errorf("value = %q, want false", got.Value)
			}
		})
	}
}

// The operator's A2A_TEAMS_MESSAGE_MARKS=false reaches an armed gateway
// under the same name, and nothing else does: unset, "true" or a typo leaves
// the pod as it was, and an unarmed gateway never carries it.
func TestTheTeamsMessageMarksSwitchReachesAnArmedGateway(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	for _, tc := range []struct {
		name  string
		armed bool
		flag  string
		want  bool
	}{
		{"armed, off", true, "false", true},
		{"armed, unset", true, "", false},
		{"armed, on", true, "true", false},
		{"armed, typo", true, "no", false},
		{"unarmed, off", false, "false", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aTeamsMessageMarksEnvVar, tc.flag)
			dep := buildA2AGatewayDeployment(teamsTestAgent(tc.armed))
			if dep == nil {
				if tc.want {
					t.Fatal("no gateway Deployment although the backend is armed")
				}
				return
			}
			env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)
			got, ok := env[a2aTeamsMessageMarksEnvVar]
			if ok != tc.want {
				t.Fatalf("rendered = %v, want %v", ok, tc.want)
			}
			if ok && got.Value != "false" {
				t.Errorf("value = %q, want false", got.Value)
			}
		})
	}
}
