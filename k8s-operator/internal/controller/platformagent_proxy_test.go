package controller

import (
	"strings"
	"testing"

	"github.com/go-logr/logr"
	"github.com/go-logr/logr/funcr"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// withProxy sets an HTTPS and an HTTP proxy on a private address, one extra
// NO_PROXY host, and the egress rule that reaches the proxy.
func withProxy(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	agent = agent.DeepCopy()
	agent.Spec.Proxy = &agentv1alpha1.ProxySpec{
		HTTPProxy:  "http://proxy.corp.example:3128",
		HTTPSProxy: "http://proxy.corp.example:3128",
		NoProxy:    []string{".corp.example", "localhost"},
		Egress: []agentv1alpha1.EgressRule{{
			To:    []agentv1alpha1.EgressPeer{{CIDR: "10.50.0.10/32"}},
			Ports: []agentv1alpha1.EgressPort{{Port: 3128, Protocol: "TCP"}},
		}},
	}
	return agent
}

func envValues(env []corev1.EnvVar) map[string]string {
	out := map[string]string{}
	for _, e := range env {
		out[e.Name] = e.Value
	}
	return out
}

// reachesProxy reports whether the egress rules admit TCP 3128 to the proxy's
// address in a rule that admits nothing else.
func reachesProxy(rules []networkingv1.NetworkPolicyEgressRule) bool {
	for _, rule := range rules {
		if len(rule.To) != 1 || rule.To[0].IPBlock == nil || rule.To[0].IPBlock.CIDR != "10.50.0.10/32" {
			continue
		}
		if len(rule.Ports) == 1 && rule.Ports[0].Port != nil && rule.Ports[0].Port.IntValue() == 3128 &&
			rule.Ports[0].Protocol != nil && *rule.Ports[0].Protocol == corev1.ProtocolTCP {
			return true
		}
	}
	return false
}

func TestProxyEnvCarriesBothSpellingsAndABuiltInNoProxy(t *testing.T) {
	env := envValues(proxyEnv(withProxy(a2aTestAgent())))
	for _, name := range []string{"HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"} {
		if env[name] != "http://proxy.corp.example:3128" {
			t.Errorf("%s = %q, want the proxy URL", name, env[name])
		}
	}
	want := "localhost,127.0.0.1,::1,.svc,.cluster.local,metadata.google.internal,169.254.169.254,169.254.169.252,$(KUBERNETES_SERVICE_HOST),.corp.example"
	for _, name := range []string{"NO_PROXY", "no_proxy"} {
		if env[name] != want {
			t.Errorf("%s = %q\nwant %q", name, env[name], want)
		}
	}

	// One proxy alone sets only its own pair, and still NO_PROXY.
	httpsOnly := a2aTestAgent()
	httpsOnly.Spec.Proxy = &agentv1alpha1.ProxySpec{HTTPSProxy: "http://proxy.corp.example:3128"}
	env = envValues(proxyEnv(httpsOnly))
	if _, ok := env["HTTP_PROXY"]; ok || env["HTTPS_PROXY"] == "" || env["NO_PROXY"] == "" || len(env) != 4 {
		t.Errorf("an HTTPS proxy alone: got %v", env)
	}
}

func TestNoProxyConfiguredChangesNothing(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no spec.proxy": a2aTestAgent(),
		"an empty spec.proxy": func() *agentv1alpha1.PlatformAgent {
			a := a2aTestAgent()
			a.Spec.Proxy = &agentv1alpha1.ProxySpec{
				NoProxy: []string{".corp.example"},
				Egress: []agentv1alpha1.EgressRule{{
					To:    []agentv1alpha1.EgressPeer{{CIDR: "10.50.0.10/32"}},
					Ports: []agentv1alpha1.EgressPort{{Port: 3128, Protocol: "TCP"}},
				}},
			}
			return a
		}(),
	} {
		if env := proxyEnv(agent); env != nil {
			t.Errorf("%s: proxyEnv = %v, want nil", name, env)
		}
		if rules := proxyEgressRules(logr.Discard(), agent); rules != nil {
			t.Errorf("%s: proxyEgressRules = %v, want nil", name, rules)
		}
		if reachesProxy(buildA2AGatewayEgressPolicy(agent, nil, nil).Spec.Egress) {
			t.Errorf("%s: the gateway's policy reaches the proxy address", name)
		}
	}
}

// Every pod given the proxy variables can reach the proxy, and a pod's policy
// gains that one rule and no other. The broker's policy limits no egress, so
// it has no rule to gain.
func TestProxyEgressIsAddedToEachPolicyOfAPodThatUsesTheProxy(t *testing.T) {
	plain := teamsInboundTestAgent()
	proxied := withProxy(plain)
	profile := func(agent *agentv1alpha1.PlatformAgent) netpolProfile {
		p := defaultTestNetpolProfile()
		p.ProxyEgress = proxyEgressRules(logr.Discard(), agent)
		return p
	}
	for name, build := range map[string]func(*agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule{
		"LiteLLM": func(a *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule {
			return buildLiteLLMNetworkPolicy(a, profile(a)).Spec.Egress
		},
		"A2A gateway": func(a *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule {
			return buildA2AGatewayEgressPolicy(a, nil, nil).Spec.Egress
		},
		"Teams inbound": func(a *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule {
			return buildTeamsInboundNetworkPolicy(a, nil).Spec.Egress
		},
	} {
		before, after := build(plain), build(proxied)
		if reachesProxy(before) {
			t.Errorf("%s: reaches the proxy address with no proxy configured", name)
		}
		if !reachesProxy(after) {
			t.Errorf("%s: cannot reach the proxy: %+v", name, after)
		}
		if len(after) != len(before)+1 {
			t.Errorf("%s: %d egress rules with a proxy, %d without; want exactly one more", name, len(after), len(before))
		}
	}

	if got := buildCredentialProxyNetworkPolicy(proxied).Spec.PolicyTypes; len(got) != 1 || got[0] != networkingv1.PolicyTypeIngress {
		t.Errorf("the broker's policy types are %v; the proxy rule is left off it because it limits no egress", got)
	}
}

// Nothing in the agent pod is given the proxy variables, so its policy gains
// no route to the proxy: with the FQDN allowlist on, that route would be one
// the allowlist does not see.
func TestTheAgentPodGetsNeitherTheProxyNorARouteToIt(t *testing.T) {
	plain := teamsInboundTestAgent()
	proxied := withProxy(plain)
	profile := func(agent *agentv1alpha1.PlatformAgent) netpolProfile {
		p := defaultTestNetpolProfile()
		p.ProxyEgress = proxyEgressRules(logr.Discard(), agent)
		return p
	}
	for _, fqdn := range []bool{false, true} {
		before := buildNetworkPolicy(plain, nil, profile(plain), fqdn, "", true).Spec.Egress
		after := buildNetworkPolicy(proxied, nil, profile(proxied), fqdn, "", true).Spec.Egress
		if reachesProxy(after) || len(after) != len(before) {
			t.Errorf("fqdn=%v: the agent pod's policy has %d egress rules with a proxy and %d without, reaches the proxy: %v", fqdn, len(after), len(before), reachesProxy(after))
		}
	}
	// No container of the agent pod is given the variables, proxy set or not.
	for _, c := range buildDeployment(proxied, "", "", "", "", nil, renderOptions{}).Spec.Template.Spec.Containers {
		for _, e := range c.Env {
			if proxyEnvNames[e.Name] {
				t.Errorf("the agent pod's %s container has %s", c.Name, e.Name)
			}
		}
	}
	for _, e := range buildAgentAPIAuthEnv(proxied) {
		if proxyEnvNames[e.Name] {
			t.Errorf("the agent API auth sidecar has %s", e.Name)
		}
	}
	for _, e := range buildCredentialProxyEnvForPlugins(plain, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}) {
		if proxyEnvNames[e.Name] {
			t.Errorf("the broker has %s with no proxy configured", e.Name)
		}
	}
}

func TestProxyEnvReachesThePodsThatCallOut(t *testing.T) {
	agent := withProxy(teamsInboundTestAgent())

	containers := map[string][]corev1.EnvVar{
		"credential broker": buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}),
		"A2A gateway":       a2aGatewayProxyEnv(agent),
		"Teams inbound":     buildA2ATeamsInboundDeployment(agent).Spec.Template.Spec.Containers[0].Env,
	}
	for name, env := range containers {
		got := envValues(env)
		if got["HTTPS_PROXY"] != "http://proxy.corp.example:3128" || got["https_proxy"] != "http://proxy.corp.example:3128" {
			t.Errorf("%s: HTTPS_PROXY = %q, https_proxy = %q", name, got["HTTPS_PROXY"], got["https_proxy"])
		}
		if !strings.Contains(got["NO_PROXY"], ".svc") || !strings.Contains(got["NO_PROXY"], ".corp.example") {
			t.Errorf("%s: NO_PROXY = %q", name, got["NO_PROXY"])
		}
	}

	// The Teams receiver without a proxy gets none of the variables.
	for _, e := range buildA2ATeamsInboundDeployment(teamsInboundTestAgent()).Spec.Template.Spec.Containers[0].Env {
		if strings.Contains(strings.ToUpper(e.Name), "PROXY") {
			t.Errorf("Teams inbound with no proxy configured has %s", e.Name)
		}
	}
}

// With spec.proxy set its variables are the ones the broker and the gateway
// get, once each, in place of literal proxy entries of spec.deployment.env;
// without spec.proxy those entries pass as before.
func TestSpecProxyTakesThePlaceOfTheLiteralProxyEntries(t *testing.T) {
	legacy := a2aTestAgent()
	legacy.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: "HTTPS_PROXY", Value: "http://old-proxy.example:8080"},
		{Name: "NO_PROXY", Value: "only.this.example"},
	}}

	if got := envValues(a2aGatewayProxyEnv(legacy)); got["HTTPS_PROXY"] != "http://old-proxy.example:8080" || got["NO_PROXY"] != "only.this.example" {
		t.Errorf("gateway without spec.proxy: %v, want the literal entries", got)
	}
	if got := envValues(buildCredentialProxyEnvForPlugins(legacy, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})); got["HTTPS_PROXY"] != "http://old-proxy.example:8080" {
		t.Errorf("broker without spec.proxy: HTTPS_PROXY = %q, want the literal entry", got["HTTPS_PROXY"])
	}

	both := withProxy(legacy)
	for name, env := range map[string][]corev1.EnvVar{
		"gateway": a2aGatewayProxyEnv(both),
		"broker":  buildCredentialProxyEnvForPlugins(both, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}),
	} {
		count := 0
		for _, e := range env {
			if e.Name == "HTTPS_PROXY" {
				count++
				if e.Value != "http://proxy.corp.example:3128" {
					t.Errorf("%s: HTTPS_PROXY = %q, want spec.proxy's", name, e.Value)
				}
			}
			if e.Name == "NO_PROXY" && e.Value == "only.this.example" {
				t.Errorf("%s: NO_PROXY is the literal entry, want spec.proxy's list", name)
			}
		}
		if count != 1 {
			t.Errorf("%s: HTTPS_PROXY set %d times, want once", name, count)
		}
	}
}

// A proxy egress entry goes through the checks additionalEgress gets: a peer
// too broad to be a proxy's address is dropped, and with it the rule. The
// drop is logged under spec.proxy.egress, the list the entry was written in.
func TestProxyEgressIsCheckedLikeAdditionalEgress(t *testing.T) {
	agent := withProxy(a2aTestAgent())
	agent.Spec.Proxy.Egress = []agentv1alpha1.EgressRule{{
		To:    []agentv1alpha1.EgressPeer{{CIDR: "0.0.0.0/0"}},
		Ports: []agentv1alpha1.EgressPort{{Port: 3128, Protocol: "TCP"}},
	}}
	var lines []string
	log := funcr.New(func(_, args string) { lines = append(lines, args) }, funcr.Options{})
	if rules := proxyEgressRules(log, agent); len(rules) != 0 {
		t.Errorf("a proxy egress of 0.0.0.0/0 produced %+v, want it dropped", rules)
	}
	logged := strings.Join(lines, "\n")
	if !strings.Contains(logged, "spec.proxy.egress") || strings.Contains(logged, "additionalEgress") {
		t.Errorf("the drop is logged as:\n%s\nwant it under spec.proxy.egress", logged)
	}

	// The same entry under additionalEgress keeps that field's name.
	lines = nil
	toEgressRules(log, agent.Spec.Proxy.Egress)
	if logged := strings.Join(lines, "\n"); !strings.Contains(logged, "spec.networkPolicy.additionalEgress") {
		t.Errorf("an additionalEgress drop is logged as:\n%s", logged)
	}
}

// With spec.proxy set, no literal proxy entry of spec.deployment.env reaches
// the broker or the gateway, whichever of the six names it has: one proxy
// URL in spec.proxy and a literal entry for the other scheme would be two
// proxies.
func TestSpecProxyDropsEveryLiteralProxyEntry(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Proxy = &agentv1alpha1.ProxySpec{HTTPSProxy: "http://proxy.corp.example:3128"}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: "HTTP_PROXY", Value: "http://old-proxy.example:8080"},
		{Name: "http_proxy", Value: "http://old-proxy.example:8080"},
		{Name: "HTTPS_PROXY", Value: "http://old-proxy.example:8080"},
		{Name: "no_proxy", Value: "only.this.example"},
		{Name: "LOG_LEVEL", Value: "debug"},
	}}
	for name, env := range map[string][]corev1.EnvVar{
		"gateway": a2aGatewayProxyEnv(agent),
		"broker":  buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}),
	} {
		got := envValues(env)
		if _, ok := got["HTTP_PROXY"]; ok {
			t.Errorf("%s: HTTP_PROXY = %q, want none: spec.proxy sets only an HTTPS proxy", name, got["HTTP_PROXY"])
		}
		if _, ok := got["http_proxy"]; ok {
			t.Errorf("%s: http_proxy = %q, want none", name, got["http_proxy"])
		}
		if got["HTTPS_PROXY"] != "http://proxy.corp.example:3128" {
			t.Errorf("%s: HTTPS_PROXY = %q, want spec.proxy's", name, got["HTTPS_PROXY"])
		}
		if got["no_proxy"] == "only.this.example" || !strings.Contains(got["no_proxy"], ".svc") {
			t.Errorf("%s: no_proxy = %q, want spec.proxy's list", name, got["no_proxy"])
		}
	}
	// A custom entry that is no proxy variable still reaches the broker.
	if got := envValues(buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})); got["LOG_LEVEL"] != "debug" {
		t.Errorf("broker: LOG_LEVEL = %q, want the custom entry kept", got["LOG_LEVEL"])
	}
}
