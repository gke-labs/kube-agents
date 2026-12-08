package controller

import (
	"strings"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The proxy variables, in both spellings: Go and curl read either, Python's
// requests and httpx read the lowercase one first, and some tools read only
// one of the two.
const (
	proxyEnvHTTP       = "HTTP_PROXY"
	proxyEnvHTTPS      = "HTTPS_PROXY"
	proxyEnvNoProxy    = "NO_PROXY"
	proxyEnvHTTPLower  = "http_proxy"
	proxyEnvHTTPSLower = "https_proxy"
	proxyEnvNoLower    = "no_proxy"

	// proxyNoProxySeparator joins the NO_PROXY entries.
	proxyNoProxySeparator = ","

	// The spec paths a dropped egress entry is logged under.
	additionalEgressField = "spec.networkPolicy.additionalEgress"
	proxyEgressField      = "spec.proxy.egress"
)

// proxyEnvNames is the six proxy variables.
var proxyEnvNames = map[string]bool{
	proxyEnvHTTP: true, proxyEnvHTTPS: true, proxyEnvNoProxy: true,
	proxyEnvHTTPLower: true, proxyEnvHTTPSLower: true, proxyEnvNoLower: true,
}

// proxyNoProxyDefaults are the hosts that never go to the proxy, whatever
// spec.proxy.noProxy adds: the loopback names, the cluster's own DNS
// suffixes (every Service and Pod the install talks to), the metadata server
// under its name and both of its addresses (Workload Identity tokens come
// from it), and the Kubernetes API's Service address, which the kubelet
// expands from the container's own service environment.
var proxyNoProxyDefaults = []string{
	"localhost",
	"127.0.0.1",
	"::1",
	".svc",
	".cluster.local",
	"metadata.google.internal",
	"169.254.169.254",
	metadataDaemonIP,
	"$(KUBERNETES_SERVICE_HOST)",
}

// proxyConfigured reports whether spec.proxy names a proxy.
func proxyConfigured(agent *agentv1alpha1.PlatformAgent) bool {
	return agent != nil && agent.Spec.Proxy != nil &&
		(agent.Spec.Proxy.HTTPProxy != "" || agent.Spec.Proxy.HTTPSProxy != "")
}

// proxyNoProxy is the NO_PROXY value: the defaults, then spec.proxy.noProxy
// in the order written, each entry once.
func proxyNoProxy(agent *agentv1alpha1.PlatformAgent) string {
	seen := make(map[string]bool, len(proxyNoProxyDefaults))
	var entries []string
	add := func(entry string) {
		entry = strings.TrimSpace(entry)
		if entry == "" || seen[entry] {
			return
		}
		seen[entry] = true
		entries = append(entries, entry)
	}
	for _, entry := range proxyNoProxyDefaults {
		add(entry)
	}
	for _, entry := range agent.Spec.Proxy.NoProxy {
		add(entry)
	}
	return strings.Join(entries, proxyNoProxySeparator)
}

// proxyEnv is the proxy variables spec.proxy sets on a container that calls
// out of the cluster, or nil when no proxy is configured. NO_PROXY is always
// among them, so a container told to use the proxy is also told what bypasses
// it.
func proxyEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !proxyConfigured(agent) {
		return nil
	}
	var env []corev1.EnvVar
	if v := agent.Spec.Proxy.HTTPProxy; v != "" {
		env = append(env, corev1.EnvVar{Name: proxyEnvHTTP, Value: v}, corev1.EnvVar{Name: proxyEnvHTTPLower, Value: v})
	}
	if v := agent.Spec.Proxy.HTTPSProxy; v != "" {
		env = append(env, corev1.EnvVar{Name: proxyEnvHTTPS, Value: v}, corev1.EnvVar{Name: proxyEnvHTTPSLower, Value: v})
	}
	noProxy := proxyNoProxy(agent)
	return append(env, corev1.EnvVar{Name: proxyEnvNoProxy, Value: noProxy}, corev1.EnvVar{Name: proxyEnvNoLower, Value: noProxy})
}

// withoutProxyEnv is env less every entry named for a proxy variable.
func withoutProxyEnv(env []corev1.EnvVar) []corev1.EnvVar {
	out := make([]corev1.EnvVar, 0, len(env))
	for _, e := range env {
		if !proxyEnvNames[e.Name] {
			out = append(out, e)
		}
	}
	return out
}

// proxyEgressRules is spec.proxy.egress as NetworkPolicy rules, through the
// same checks spec.networkPolicy.additionalEgress gets (toEgressRulesOf), or
// nil when no proxy is configured. It is added to the egress policy of each
// pod the operator gives the proxy variables that has one: the A2A gateway, the
// Teams inbound receiver and LiteLLM. The policies of the broker and
// kube-proxy limit no egress.
func proxyEgressRules(log logr.Logger, agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule {
	if !proxyConfigured(agent) {
		return nil
	}
	return toEgressRulesOf(log, proxyEgressField, agent.Spec.Proxy.Egress)
}
