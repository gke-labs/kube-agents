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
		"a range too wide":   {base("https://10.1.2.3/keys", ""), map[string]string{AnnotationCustomEgressCIDRs: "10.0.0.0/8"}, "private address"},
		"cluster-local host": {base("https://dex.auth.svc.cluster.local/keys", ""), nil, "cluster-local"},
		"bare host":          {base("https://dex/keys", ""), nil, "cluster-local"},
		"private address":    {base("https://10.1.2.3/keys", ""), nil, "private address"},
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
	// A private address the custom egress CIDRs list is reachable.
	env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("https://10.1.2.3/keys", ""), map[string]string{AnnotationCustomEgressCIDRs: "10.1.0.0/16"}))
	if env == nil || why != "" {
		t.Errorf("a private address inside the custom egress CIDRs: env %v, reason %q", env, why)
	}
	// A bare address in the custom CIDRs, and one in the API server CIDRs,
	// are what the egress policy admits too.
	for name, ann := range map[string]map[string]string{
		"bare custom address": {AnnotationCustomEgressCIDRs: "10.1.2.3"},
		"API server CIDR":     {AnnotationAPIServerCIDR: "10.1.2.0/24"},
	} {
		if env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("https://10.1.2.3/keys", ""), ann)); env == nil || why != "" {
			t.Errorf("%s: env %v, reason %q", name, env, why)
		}
	}
	// Inline keys need no egress at all.
	if env, why := a2aConsoleIdentityEnv(consoleIdentityAgent(base("", `{"keys":[{"kty":"RSA","kid":"k1","n":"x","e":"AQAB"}]}`), nil)); env == nil || why != "" {
		t.Errorf("inline jwks: env %v, reason %q", env, why)
	}
}
