package controller

import (
	"encoding/json"
	"strings"
	"testing"

	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func consoleIdentityAgent(spec *agentv1alpha1.ConsoleIdentityTokenSpec, annotations map[string]string) *agentv1alpha1.PlatformAgent {
	a := a2aTestAgent()
	a.Annotations = annotations
	if a.Spec.Integration == nil {
		a.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{}
	}
	a.Spec.Integration.Console = &agentv1alpha1.ConsoleIntegrationSpec{IdentityToken: spec}
	return a
}

func consoleGatewayEnv(t *testing.T, agent *agentv1alpha1.PlatformAgent) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, c := range buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers {
		for _, e := range c.Env {
			out[e.Name] = e.Value
		}
	}
	return out
}

// The gateway gets the console's login token check, and the read route it
// gates, from spec.integration.console.identityToken alone (#9208).
func TestTheGatewayGetsTheConsoleIdentityCheckFromTheCRAlone(t *testing.T) {
	if env := consoleGatewayEnv(t, a2aTestAgent()); env[a2aConsoleIdentityEnvVar] != "" || env[a2aConsoleReadEnvVar] != "" {
		t.Fatalf("with no setting the gateway got %q / %q", env[a2aConsoleIdentityEnvVar], env[a2aConsoleReadEnvVar])
	}
	spec := &agentv1alpha1.ConsoleIdentityTokenSpec{
		Issuer: "https://login.example.com", Audiences: []string{"kube-agents-gateway"},
		JWKSURI:            "https://login.example.com/jwks",
		RequiredClaims:     []agentv1alpha1.ConsoleRequiredClaim{{Name: "hd", Values: []string{"example.com"}}},
		MaxLifetimeSeconds: ptr.To(int32(600)),
	}
	env := consoleGatewayEnv(t, consoleIdentityAgent(spec, nil))
	if env[a2aConsoleReadEnvVar] != "true" {
		t.Fatalf("%s = %q, want true", a2aConsoleReadEnvVar, env[a2aConsoleReadEnvVar])
	}
	var doc map[string]any
	if err := json.Unmarshal([]byte(env[a2aConsoleIdentityEnvVar]), &doc); err != nil {
		t.Fatalf("%s is not JSON: %v", a2aConsoleIdentityEnvVar, err)
	}
	want := map[string]any{"issuer": "https://login.example.com", "audiences": []any{"kube-agents-gateway"},
		"jwksUri": "https://login.example.com/jwks", "requiredClaims": map[string]any{"hd": []any{"example.com"}}, "maxLifetimeSeconds": float64(600)}
	got, _ := json.Marshal(doc)
	w, _ := json.Marshal(want)
	if string(got) != string(w) {
		t.Errorf("document = %s, want %s", got, w)
	}
}

// A setting the gateway can't use renders nothing, so it fails closed, and
// the reason says what to change.
func TestAConsoleIdentityTheGatewayCannotUseRendersNothing(t *testing.T) {
	base := func(uri, jwks string) *agentv1alpha1.ConsoleIdentityTokenSpec {
		return &agentv1alpha1.ConsoleIdentityTokenSpec{Issuer: "https://login.example.com", Audiences: []string{"a"}, JWKSURI: uri, JWKS: jwks}
	}
	for name, tc := range map[string]struct {
		spec        *agentv1alpha1.ConsoleIdentityTokenSpec
		annotations map[string]string
		want        string
	}{
		"jwks not JSON":      {base("", "{not json"), nil, "not JSON"},
		"jwks with no key":   {base("", `{"keys":[]}`), nil, "no RSA or P-256 signing key"},
		"an encryption key":  {base("", `{"keys":[{"kty":"RSA","kid":"k","use":"enc"}]}`), nil, "no RSA or P-256 signing key"},
		"a P-384 key":        {base("", `{"keys":[{"kty":"EC","kid":"k","crv":"P-384"}]}`), nil, "no RSA or P-256 signing key"},
		"cluster-local host": {base("https://dex.auth.svc.cluster.local/keys", ""), nil, "cluster-local"},
		"bare host":          {base("https://dex/keys", ""), nil, "cluster-local"},
		"another port":       {base("https://login.example.com:8443/keys", ""), nil, "port 8443"},
	} {
		env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(tc.spec, tc.annotations))
		if env != nil || !strings.Contains(why, tc.want) {
			t.Errorf("%s: env %v, reason %q; want nothing and a reason naming %q", name, env, why, tc.want)
		}
		if e := consoleGatewayEnv(t, consoleIdentityAgent(tc.spec, tc.annotations)); e[a2aConsoleReadEnvVar] != "" {
			t.Errorf("%s: the gateway still got the read route", name)
		}
	}
	// A private address, or a trailing-dot cluster name, is not predicted:
	// the egress policy is the gateway's, and a fetch it blocks fails closed.
	if env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("https://10.1.2.3/keys", ""), nil)); env == nil || why != "" {
		t.Errorf("a private address: env %v, reason %q; want it rendered and left to the gateway", env, why)
	}
	if env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("https://[2001:db8::1]/keys", ""), nil)); env == nil || why != "" {
		t.Errorf("an IPv6 literal: env %v, reason %q; want it rendered, not called cluster-local", env, why)
	}
	if _, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("https://dex.auth.svc.cluster.local./keys", ""), nil)); !strings.Contains(why, "cluster-local") {
		t.Errorf("a trailing-dot cluster name: reason %q, want cluster-local", why)
	}
	// Inline keys need no egress at all.
	if env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("", `{"keys":[{"kty":"RSA","kid":"k1","n":"x","e":"AQAB"}]}`), nil)); env == nil || why != "" {
		t.Errorf("inline jwks: env %v, reason %q", env, why)
	}
}

// A web console on the bus gets the read route even with no login check to
// render, so it can ping the route for its health (#9348). With no login
// check the gateway refuses every read that needs a login, so the route alone
// reads nothing. A login setting that can't be rendered still renders no
// check. The route's env is set once, whichever way it comes.
func TestAWebConsoleOnTheBusGetsTheReadRouteWithOrWithoutALoginCheck(t *testing.T) {
	onBus := func(spec *agentv1alpha1.ConsoleIdentityTokenSpec) *agentv1alpha1.PlatformAgent {
		a := consoleIdentityAgent(spec, nil)
		a.Spec.Integration.Console.WebConsoleBus = &agentv1alpha1.WebConsoleBusSpec{Instance: "kube-agents"}
		return a
	}
	usable := &agentv1alpha1.ConsoleIdentityTokenSpec{Issuer: "https://login.example.com", Audiences: []string{"a"}, JWKSURI: "https://login.example.com/jwks"}
	unusable := &agentv1alpha1.ConsoleIdentityTokenSpec{Issuer: "https://login.example.com", Audiences: []string{"a"}, JWKS: "{not json"}
	for name, tc := range map[string]struct {
		agent        *agentv1alpha1.PlatformAgent
		wantRead     bool
		wantIdentity bool
	}{
		"neither":                          {consoleIdentityAgent(nil, nil), false, false},
		"login check, not on the bus":      {consoleIdentityAgent(usable, nil), true, true},
		"on the bus, no login check":       {onBus(nil), true, false},
		"on the bus, unusable login check": {onBus(unusable), true, false},
		"on the bus with a login check":    {onBus(usable), true, true},
	} {
		reads, identities := 0, 0
		for _, c := range buildA2AGatewayDeployment(tc.agent).Spec.Template.Spec.Containers {
			for _, e := range c.Env {
				switch e.Name {
				case a2aConsoleReadEnvVar:
					reads++
					if e.Value != "true" {
						t.Fatalf("%s: %s = %q, want true", name, e.Name, e.Value)
					}
				case a2aConsoleIdentityEnvVar:
					identities++
				}
			}
		}
		if (reads == 1) != tc.wantRead || reads > 1 {
			t.Fatalf("%s: %s set %d times, want the route %v (once at most)", name, a2aConsoleReadEnvVar, reads, tc.wantRead)
		}
		if (identities == 1) != tc.wantIdentity || identities > 1 {
			t.Fatalf("%s: %s set %d times, want the login check %v", name, a2aConsoleIdentityEnvVar, identities, tc.wantIdentity)
		}
	}
}
