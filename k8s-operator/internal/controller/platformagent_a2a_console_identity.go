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
	if reason := consoleJWKSUnreachable(spec.JWKSURI); reason != "" {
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

// a2aConsoleRouteEnv is the gateway's env for the console read route: the
// login token check and the route together (a2aConsoleIdentityEnv) when the
// setting renders, or the route alone while the web console is on the bus
// (spec.integration.console.webConsoleBus) with no login check to render. A
// console on the bus with no login (a port-forward) still pings the route for
// its health (#9348); with no verifier the gateway refuses every read that
// needs a login, so the route alone reads nothing. A setting that can't be
// rendered still renders no check, so it fails closed the same way.
func a2aConsoleRouteEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if env, _ := a2aConsoleIdentityEnv(agent); env != nil {
		return env
	}
	if _, onBus := webConsoleBusPeer(agent); onBus {
		return []corev1.EnvVar{{Name: a2aConsoleReadEnvVar, Value: strconv.FormatBool(true)}}
	}
	return nil
}

// consoleJWKSUnreachable names why the gateway's egress policy
// (buildA2AGatewayEgressPolicy) can't reach the jwksUri, for the two cases the
// address alone settles: a port other than 443, which the policy never
// admits, and a cluster-local host, which no public-address rule reaches.
// Anything else (a private address, a host that resolves privately, a proxy)
// is the gateway's to find out: a key set it can't fetch refuses every token
// as unchecked, and it logs why.
func consoleJWKSUnreachable(jwksURI string) string {
	if jwksURI == "" {
		return ""
	}
	u, err := url.Parse(jwksURI)
	if err != nil || u.Hostname() == "" {
		return "spec.integration.console.identityToken.jwksUri has no host"
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if port := u.Port(); port != "" && port != "443" {
		return "spec.integration.console.identityToken.jwksUri names port " + port + ", and the gateway's egress policy admits 443 alone; write the keys in with jwks"
	}
	// An address literal isn't a host name: whether the policy reaches it is
	// the gateway's to find out, as for any private address.
	if net.ParseIP(host) != nil {
		return ""
	}
	if strings.HasSuffix(host, ".svc") || strings.Contains(host, ".svc.") || strings.HasSuffix(host, ".cluster.local") || strings.HasSuffix(host, ".internal") || !strings.Contains(host, ".") {
		return "spec.integration.console.identityToken.jwksUri names a cluster-local host, which the gateway's egress policy does not reach; write the keys in with jwks"
	}
	return ""
}
