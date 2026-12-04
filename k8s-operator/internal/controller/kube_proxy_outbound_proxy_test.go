package controller

import (
	"strings"
	"testing"

	networkingv1 "k8s.io/api/networking/v1"
)

// kube-proxy calls out of the cluster (the GKE API, Google's token endpoints,
// fleet control planes), so it gets spec.proxy's variables with the built-in
// NO_PROXY, like the other pods that call out.
func TestKubeProxyGetsTheProxyVariables(t *testing.T) {
	agent := withProxy(shellSandboxTestAgent())
	c := buildKubeProxyDeployment(agent, "", true, "").Spec.Template.Spec.Containers[0]
	env := envValues(c.Env)
	for _, name := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"} {
		if env[name] != "http://proxy.corp.example:3128" {
			t.Errorf("%s = %q, want the proxy URL", name, env[name])
		}
	}
	for _, name := range []string{"NO_PROXY", "no_proxy"} {
		for _, host := range []string{".svc", ".cluster.local", "metadata.google.internal", "$(KUBERNETES_SERVICE_HOST)", ".corp.example"} {
			if !strings.Contains(env[name], host) {
				t.Errorf("%s = %q, want it to hold %s", name, env[name], host)
			}
		}
	}
}

// It trusts the proxy's CA bundle as the A2A gateway does: the one named key
// mounted read-only and SSL_CERT_DIR naming its directory. No init container
// and no combined file: it is Go on the default roots.
func TestKubeProxyTrustsTheBundleThroughSSLCertDir(t *testing.T) {
	agent := withOutboundCA(shellSandboxTestAgent())
	spec := buildKubeProxyDeployment(agent, "", true, "").Spec.Template.Spec
	assertOutboundCASecretVolume(t, "kube-proxy", spec.Volumes)
	if len(spec.InitContainers) != 0 {
		t.Errorf("kube-proxy has %d init containers, want none", len(spec.InitContainers))
	}
	c := spec.Containers[0]
	if got := envValues(c.Env)["SSL_CERT_DIR"]; got != "/etc/kube-agents/outbound-ca" {
		t.Errorf("SSL_CERT_DIR = %q, want the bundle's directory", got)
	}
	for _, e := range c.Env {
		if e.Name == "SSL_CERT_FILE" || e.Name == "REQUESTS_CA_BUNDLE" {
			t.Errorf("kube-proxy has %s: in Go SSL_CERT_FILE replaces the image's bundle file", e.Name)
		}
	}
	m := outboundCATestMount(c.VolumeMounts, "outbound-ca")
	if m == nil || m.MountPath != "/etc/kube-agents/outbound-ca" || !m.ReadOnly {
		t.Errorf("outbound-ca mount = %v, want read-only at /etc/kube-agents/outbound-ca", m)
	}
	seen := map[string]bool{}
	for _, v := range spec.Volumes {
		if seen[v.Name] {
			t.Errorf("kube-proxy has two volumes named %s", v.Name)
		}
		seen[v.Name] = true
	}
}

// With no proxy, or a proxy and no bundle, kube-proxy renders as before for
// the part each one adds.
func TestKubeProxyWithoutAProxyOrABundleGetsNeither(t *testing.T) {
	plain := buildKubeProxyDeployment(shellSandboxTestAgent(), "", true, "").Spec.Template.Spec
	for _, e := range plain.Containers[0].Env {
		if proxyEnvNames[e.Name] || e.Name == "SSL_CERT_DIR" {
			t.Errorf("kube-proxy with no proxy configured has %s", e.Name)
		}
	}
	for _, v := range plain.Volumes {
		if strings.HasPrefix(v.Name, "outbound-ca") {
			t.Errorf("kube-proxy with no proxy configured has the volume %s", v.Name)
		}
	}
	proxied := buildKubeProxyDeployment(withProxy(shellSandboxTestAgent()), "", true, "").Spec.Template.Spec
	if len(proxied.Volumes) != len(plain.Volumes) || len(proxied.Containers[0].VolumeMounts) != len(plain.Containers[0].VolumeMounts) {
		t.Errorf("a proxy with no bundle changed kube-proxy's volumes or mounts")
	}
	if _, ok := envValues(proxied.Containers[0].Env)["SSL_CERT_DIR"]; ok {
		t.Error("a proxy with no bundle set SSL_CERT_DIR on kube-proxy")
	}
	if got, want := len(proxied.Containers[0].Env)-len(plain.Containers[0].Env), len(proxyEnv(withProxy(shellSandboxTestAgent()))); got != want {
		t.Errorf("a proxy added %d variables to kube-proxy, want %d", got, want)
	}
}

// Its NetworkPolicy limits ingress only, so the proxy needs no egress rule
// there; a proxy must not turn egress limiting on for it.
func TestKubeProxyPolicyStaysIngressOnly(t *testing.T) {
	for name, np := range map[string]*networkingv1.NetworkPolicy{
		"no proxy": buildKubeProxyNetworkPolicy(shellSandboxTestAgent()),
		"a proxy":  buildKubeProxyNetworkPolicy(withProxy(shellSandboxTestAgent())),
	} {
		if len(np.Spec.PolicyTypes) != 1 || np.Spec.PolicyTypes[0] != networkingv1.PolicyTypeIngress || len(np.Spec.Egress) != 0 {
			t.Errorf("%s: kube-proxy's policy types = %v with %d egress rules, want Ingress only", name, np.Spec.PolicyTypes, len(np.Spec.Egress))
		}
	}
}
