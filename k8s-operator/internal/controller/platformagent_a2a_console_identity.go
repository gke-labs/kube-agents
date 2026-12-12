package controller

import (
	"encoding/json"
	"net"
	"net/url"
	"strconv"
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The gateway's side of the web console (#9208): how it checks the ingress
// login token the console forwards (a2a/gateway/console_identity.go reads it),
// and the console read route that check gates.
const (
	a2aConsoleIdentityEnvVar = "A2A_CONSOLE_IDENTITY_TOKEN"
	a2aConsoleReadEnvVar     = "A2A_CONSOLE_READ"
	// reasonConsoleIdentityNotRendered is the Warning event's reason when
	// the setting can't be given to the gateway.
	reasonConsoleIdentityNotRendered = "ConsoleIdentityNotRendered"
)

// a2aConsoleIdentity is the gateway's A2A_CONSOLE_IDENTITY_TOKEN document:
// the identityToken setting less its header.
type a2aConsoleIdentity struct {
	Issuer             string              `json:"issuer"`
	Audiences          []string            `json:"audiences"`
	JWKSURI            string              `json:"jwksUri,omitempty"`
	JWKS               json.RawMessage     `json:"jwks,omitempty"`
	RequiredClaims     map[string][]string `json:"requiredClaims,omitempty"`
	MaxLifetimeSeconds int32               `json:"maxLifetimeSeconds,omitempty"`
}

func consoleIdentitySpec(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.ConsoleIdentityTokenSpec {
	if agent.Spec.Integration == nil || agent.Spec.Integration.Console == nil {
		return nil
	}
	return agent.Spec.Integration.Console.IdentityToken
}

// a2aConsoleIdentityEnv is the gateway's env for the console's login token
// check and the read route it gates, or nothing with no setting, or a reason
// the setting can't be rendered: jwks that isn't JSON, or a jwksUri the
// gateway's egress policy can't reach (consoleJWKSUnreachable). Rendering
// nothing then fails closed: the gateway reads no conversations and keeps
// console turns the shared principal's.
func a2aConsoleIdentityEnv(agent *agentv1alpha1.PlatformAgent) ([]corev1.EnvVar, string) {
	spec := consoleIdentitySpec(agent)
	if spec == nil {
		return nil, ""
	}
	doc := a2aConsoleIdentity{Issuer: spec.Issuer, Audiences: spec.Audiences, JWKSURI: spec.JWKSURI}
	if spec.JWKS != "" {
		if !json.Valid([]byte(spec.JWKS)) {
			return nil, "spec.integration.console.identityToken.jwks is not JSON"
		}
		// The gateway refuses a set with no signing key it can use; refuse
		// the shape here so the reason is on the CR, not in its log.
		// The same rules as a2a/lib/identitytoken's parseKeySet: a key id,
		// a signing use (or none), and an RSA key or a P-256 one. The
		// modulus and the point are the gateway's to check.
		var set struct {
			Keys []struct {
				Kty string `json:"kty"`
				Kid string `json:"kid"`
				Use string `json:"use"`
				Crv string `json:"crv"`
			} `json:"keys"`
		}
		usable := false
		if json.Unmarshal([]byte(spec.JWKS), &set) == nil {
			for _, k := range set.Keys {
				if k.Kid == "" || (k.Use != "" && k.Use != "sig") {
					continue
				}
				if k.Kty == "RSA" || (k.Kty == "EC" && k.Crv == "P-256") {
					usable = true
				}
			}
		}
		if !usable {
			return nil, "spec.integration.console.identityToken.jwks holds no RSA or P-256 signing key with a key id"
		}
		doc.JWKS = json.RawMessage(spec.JWKS)
	}
	if reason := consoleJWKSUnreachable(agent, spec.JWKSURI); reason != "" {
		return nil, reason
	}
	if len(spec.RequiredClaims) > 0 {
		doc.RequiredClaims = map[string][]string{}
		for _, c := range spec.RequiredClaims {
			doc.RequiredClaims[c.Name] = c.Values
		}
	}
	if spec.MaxLifetimeSeconds != nil {
		doc.MaxLifetimeSeconds = *spec.MaxLifetimeSeconds
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		return nil, "spec.integration.console.identityToken does not encode"
	}
	return []corev1.EnvVar{
		{Name: a2aConsoleIdentityEnvVar, Value: string(raw)},
		{Name: a2aConsoleReadEnvVar, Value: strconv.FormatBool(true)},
	}, ""
}

// consoleJWKSUnreachable names why the gateway's egress policy
// (buildA2AGatewayEgressPolicy) would refuse the jwksUri, as far as the
// address alone says: a cluster-local name, or a private, link-local or
// shared address outside the custom egress CIDRs. A public name is assumed
// public, which is what publicHTTPSEgressRule admits on 443; a name that
// resolves privately fails the fetch, and the gateway refuses tokens as
// unchecked rather than accepting them.
func consoleJWKSUnreachable(agent *agentv1alpha1.PlatformAgent, jwksURI string) string {
	if jwksURI == "" {
		return ""
	}
	u, err := url.Parse(jwksURI)
	if err != nil || u.Hostname() == "" {
		return "spec.integration.console.identityToken.jwksUri has no host"
	}
	host := strings.ToLower(u.Hostname())
	if port := u.Port(); port != "" && port != "443" {
		return "spec.integration.console.identityToken.jwksUri names port " + port + ", and the gateway's egress policy admits 443 alone; write the keys in with jwks"
	}
	if strings.HasSuffix(host, ".svc") || strings.Contains(host, ".svc.") || strings.HasSuffix(host, ".cluster.local") || strings.HasSuffix(host, ".internal") || !strings.Contains(host, ".") {
		return "spec.integration.console.identityToken.jwksUri names a cluster-local host, which the gateway's egress policy does not reach; write the keys in with jwks"
	}
	ip := net.ParseIP(host)
	if ip == nil || !consolePrivateAddress(ip) {
		return ""
	}
	// The same entries, read the same way, as the egress policy admits
	// them (apiServerEgressTargets): the custom egress CIDRs and the API
	// server's, bare addresses as /32 or /128, and a range wider than the
	// floor dropped.
	for _, cidr := range egressTargetEntries(agent) {
		if n, ok := normalizeCIDRTarget(cidr, true); ok && n.Contains(ip) {
			return ""
		}
	}
	return "spec.integration.console.identityToken.jwksUri is a private address outside the custom egress CIDRs, which the gateway's egress policy does not reach; list it there or write the keys in with jwks"
}

// egressTargetEntries is the custom egress CIDRs and the API server CIDRs
// annotations, split: the entries the gateway's egress policy admits on 443
// besides public addresses.
func egressTargetEntries(agent *agentv1alpha1.PlatformAgent) []string {
	var out []string
	for _, ann := range []string{AnnotationCustomEgressCIDRs, AnnotationAPIServerCIDR} {
		for _, c := range strings.Split(agent.Annotations[ann], ",") {
			if c = strings.TrimSpace(c); c != "" {
				out = append(out, c)
			}
		}
	}
	return out
}

func consolePrivateAddress(ip net.IP) bool {
	for _, cidr := range []string{"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "fc00::/7", "fe80::/10"} {
		if _, n, _ := net.ParseCIDR(cidr); n.Contains(ip) {
			return true
		}
	}
	return ip.IsLoopback()
}
