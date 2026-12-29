package controller

import (
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func withOutboundCA(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	agent = withProxy(agent)
	agent.Spec.Proxy.CABundleRef = &agentv1alpha1.ProxyCABundleRef{Name: "corp-proxy-ca", Key: "bundle.pem"}
	return agent
}

// The five names the broker's clients read the combined file from.
var outboundCATestBrokerVariables = []string{
	"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTPLIB2_CA_CERTS", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE",
}

func outboundCATestVolume(volumes []corev1.Volume, name string) *corev1.Volume {
	for i := range volumes {
		if volumes[i].Name == name {
			return &volumes[i]
		}
	}
	return nil
}

func outboundCATestMount(mounts []corev1.VolumeMount, name string) *corev1.VolumeMount {
	for i := range mounts {
		if mounts[i].Name == name {
			return &mounts[i]
		}
	}
	return nil
}

func outboundCATestContainer(containers []corev1.Container, name string) *corev1.Container {
	for i := range containers {
		if containers[i].Name == name {
			return &containers[i]
		}
	}
	return nil
}

// The Secret volume projects the one named key as ca.crt, read-only and
// optional: Go trusts every file of an SSL_CERT_DIR directory, so a second key
// of the Secret must not land beside it.
func assertOutboundCASecretVolume(t *testing.T, where string, volumes []corev1.Volume) {
	t.Helper()
	v := outboundCATestVolume(volumes, "outbound-ca")
	if v == nil || v.Secret == nil {
		t.Fatalf("%s: no Secret volume outbound-ca in %v", where, volumes)
	}
	s := v.Secret
	if s.SecretName != "corp-proxy-ca" || len(s.Items) != 1 || s.Items[0].Key != "bundle.pem" || s.Items[0].Path != "ca.crt" {
		t.Errorf("%s: outbound-ca projects %s %v, want the key bundle.pem of corp-proxy-ca as ca.crt and nothing else", where, s.SecretName, s.Items)
	}
	if s.Optional == nil || !*s.Optional || s.DefaultMode == nil || *s.DefaultMode != 0o444 {
		t.Errorf("%s: outbound-ca optional=%v mode=%v, want optional and 0444", where, s.Optional, s.DefaultMode)
	}
}

// The gateway and the Teams receiver are Go on the default transport: the
// bundle's directory in SSL_CERT_DIR is read beside the image's own roots.
func TestTheGoPodsTrustTheBundleThroughSSLCertDir(t *testing.T) {
	agent := withOutboundCA(teamsInboundTestAgent())
	for name, dep := range map[string]*appsv1.Deployment{
		"A2A gateway":   buildA2AGatewayDeployment(agent),
		"Teams inbound": buildA2ATeamsInboundDeployment(agent),
	} {
		spec := dep.Spec.Template.Spec
		assertOutboundCASecretVolume(t, name, spec.Volumes)
		if len(spec.InitContainers) != 0 {
			t.Errorf("%s: %d init containers, want none: a Go pod reads the mounted directory", name, len(spec.InitContainers))
		}
		c := spec.Containers[0]
		if got := envValues(c.Env)["SSL_CERT_DIR"]; got != "/etc/kube-agents/outbound-ca" {
			t.Errorf("%s: SSL_CERT_DIR = %q, want the bundle's directory", name, got)
		}
		for _, e := range c.Env {
			if e.Name == "SSL_CERT_FILE" || e.Name == "REQUESTS_CA_BUNDLE" {
				t.Errorf("%s has %s: in Go SSL_CERT_FILE replaces the image's bundle file", name, e.Name)
			}
		}
		m := outboundCATestMount(c.VolumeMounts, "outbound-ca")
		if m == nil || m.MountPath != "/etc/kube-agents/outbound-ca" || !m.ReadOnly {
			t.Errorf("%s: outbound-ca mount = %v, want read-only at /etc/kube-agents/outbound-ca", name, m)
		}
	}
}

// The broker's clients read one CA file, so an init container writes the
// image's roots and the bundle into one, and the broker mounts that file's
// volume read-only: a brokered command can write the broker's scratch volumes.
func TestTheBrokerReadsOneCombinedFileItCannotWrite(t *testing.T) {
	agent := withOutboundCA(teamsInboundTestAgent())
	spec := buildCredentialProxyDeployment(agent, brokerTestPolicyHash).Spec.Template.Spec
	assertOutboundCASecretVolume(t, "broker", spec.Volumes)
	if v := outboundCATestVolume(spec.Volumes, "outbound-ca-trust"); v == nil || v.EmptyDir == nil || v.EmptyDir.SizeLimit == nil {
		t.Fatalf("broker: outbound-ca-trust = %v, want an emptyDir with a size limit", v)
	}

	if len(spec.InitContainers) != 1 {
		t.Fatalf("broker: %d init containers, want the one that writes the combined file", len(spec.InitContainers))
	}
	init := spec.InitContainers[0]
	broker := outboundCATestContainer(spec.Containers, credentialProxyContainerName)
	if broker == nil {
		t.Fatal("no broker container")
	}
	if init.Image != broker.Image || init.ImagePullPolicy != broker.ImagePullPolicy {
		t.Errorf("the init container runs %s (%s) and the broker %s (%s): the public roots in the file must be the running broker image's", init.Image, init.ImagePullPolicy, broker.Image, broker.ImagePullPolicy)
	}
	const file = "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem"
	args := init.Command
	if len(args) != 7 || args[4] != "/etc/ssl/certs/ca-certificates.crt" || args[5] != "/etc/kube-agents/outbound-ca/ca.crt" || args[6] != file {
		t.Errorf("init command = %q, want the image's bundle, the proxy's bundle and %s", args, file)
	}
	if m := outboundCATestMount(init.VolumeMounts, "outbound-ca-trust"); m == nil || m.ReadOnly {
		t.Errorf("the init container's outbound-ca-trust mount = %v, want writable", m)
	}
	if m := outboundCATestMount(init.VolumeMounts, "outbound-ca"); m == nil || !m.ReadOnly {
		t.Errorf("the init container's outbound-ca mount = %v, want read-only", m)
	}
	sc := init.SecurityContext
	if sc == nil || sc.ReadOnlyRootFilesystem == nil || !*sc.ReadOnlyRootFilesystem || sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation {
		t.Errorf("the init container's securityContext = %v, want the hardened one", sc)
	}
	if init.Resources.Limits.Cpu().IsZero() || init.Resources.Requests.Memory().IsZero() {
		t.Errorf("the init container sets no resources: %v", init.Resources)
	}

	if m := outboundCATestMount(broker.VolumeMounts, "outbound-ca-trust"); m == nil || !m.ReadOnly || m.MountPath != "/etc/kube-agents/outbound-ca-trust" {
		t.Errorf("the broker's outbound-ca-trust mount = %v, want read-only", m)
	}
	env := envValues(broker.Env)
	for _, name := range outboundCATestBrokerVariables {
		if env[name] != file {
			t.Errorf("broker: %s = %q, want %s", name, env[name], file)
		}
	}
	if _, ok := env["CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE"]; ok {
		t.Error("broker has CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE when trustCABundleForCloudAPIRelay is unset")
	}
	if _, ok := env["SSL_CERT_DIR"]; ok {
		t.Error("broker has SSL_CERT_DIR; its clients read the combined file")
	}
}

// The Cloud API relay opts into the proxy CA bundle only when
// spec.proxy.trustCABundleForCloudAPIRelay is true; both the broker and its
// exec tier carry the variable then, and spec.deployment.env cannot set or
// override it in either state.
func TestCloudAPIRelayCAOptIn(t *testing.T) {
	const file = "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem"
	const envName = "CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE"

	optedIn := withOutboundCA(execTierTestAgent(ptr.To(int32(2))))
	optedIn.Spec.Proxy.TrustCABundleForCloudAPIRelay = true
	broker := buildCredentialProxyDeployment(optedIn, brokerTestPolicyHash)
	brokerEnv := envValues(outboundCATestContainer(broker.Spec.Template.Spec.Containers, credentialProxyContainerName).Env)
	if brokerEnv[envName] != file {
		t.Errorf("broker: %s = %q, want %s", envName, brokerEnv[envName], file)
	}
	exec := buildCredentialProxyExecTierDeployment(optedIn, broker)
	execEnv := envValues(outboundCATestContainer(exec.Spec.Template.Spec.Containers, credentialProxyContainerName).Env)
	if execEnv[envName] != file {
		t.Errorf("exec tier: %s = %q, want %s", envName, execEnv[envName], file)
	}

	// Unset on the exec tier when the opt-in is false.
	defaultAgent := withOutboundCA(execTierTestAgent(ptr.To(int32(2))))
	defaultBroker := buildCredentialProxyDeployment(defaultAgent, brokerTestPolicyHash)
	defaultExec := buildCredentialProxyExecTierDeployment(defaultAgent, defaultBroker)
	defaultExecEnv := envValues(outboundCATestContainer(defaultExec.Spec.Template.Spec.Containers, credentialProxyContainerName).Env)
	if _, ok := defaultExecEnv[envName]; ok {
		t.Errorf("exec tier has %s when trustCABundleForCloudAPIRelay is false", envName)
	}

	// Without caBundleRef, trustCABundleForCloudAPIRelay renders nothing.
	noBundle := withProxy(teamsInboundTestAgent())
	noBundle.Spec.Proxy.TrustCABundleForCloudAPIRelay = true
	noBundleEnv := envValues(outboundCATestContainer(buildCredentialProxyDeployment(noBundle, brokerTestPolicyHash).Spec.Template.Spec.Containers, credentialProxyContainerName).Env)
	if _, ok := noBundleEnv[envName]; ok {
		t.Errorf("broker has %s when caBundleRef is unset", envName)
	}

	// spec.deployment.env cannot turn it on or point it at another file.
	for _, optIn := range []bool{false, true} {
		agent := withOutboundCA(teamsInboundTestAgent())
		agent.Spec.Proxy.TrustCABundleForCloudAPIRelay = optIn
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: envName, Value: "/tmp/attacker.pem"},
		}}
		rendered := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})
		count := 0
		for _, e := range rendered {
			if e.Name == envName {
				count++
				if !optIn {
					t.Errorf("optIn=false: literal %s leaked into broker env as %q", envName, e.Value)
				} else if e.Value != file {
					t.Errorf("optIn=true: %s = %q, want %s", envName, e.Value, file)
				}
			}
		}
		if optIn && count != 1 {
			t.Errorf("optIn=true: %s appears %d times, want 1", envName, count)
		}
	}

	// No non-broker pod gets the Cloud API relay CA variable.
	optedInTeams := withOutboundCA(teamsInboundTestAgent())
	optedInTeams.Spec.Proxy.TrustCABundleForCloudAPIRelay = true
	for name, dep := range map[string]*appsv1.Deployment{
		"agent":         buildDeployment(optedInTeams, "", "", "", "", nil, renderOptions{}),
		"A2A gateway":   buildA2AGatewayDeployment(optedInTeams),
		"Teams inbound": buildA2ATeamsInboundDeployment(optedInTeams),
	} {
		for _, c := range dep.Spec.Template.Spec.Containers {
			for _, e := range c.Env {
				if e.Name == envName {
					t.Errorf("%s container %s has %s", name, c.Name, envName)
				}
			}
		}
	}
}

// With a bundle set the five variables are the operator's: a literal entry
// of spec.deployment.env does not replace the file the broker trusts.
func TestALiteralCAVariableDoesNotReplaceTheBundle(t *testing.T) {
	agent := withOutboundCA(teamsInboundTestAgent())
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: "SSL_CERT_FILE", Value: "/tmp/mine.pem"},
		{Name: "REQUESTS_CA_BUNDLE", Value: "/tmp/mine.pem"},
		{Name: "HTTPLIB2_CA_CERTS", Value: "/tmp/mine.pem"},
		{Name: "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", Value: "/tmp/mine.pem"},
		{Name: "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE", Value: "/tmp/mine.pem"},
	}}
	managed := map[string]bool{}
	for _, name := range outboundCATestBrokerVariables {
		managed[name] = true
	}
	seen := map[string]int{}
	for _, e := range buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}) {
		if managed[e.Name] {
			seen[e.Name]++
			if e.Value != "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem" {
				t.Errorf("%s = %q, want the combined file", e.Name, e.Value)
			}
		}
	}
	for _, name := range outboundCATestBrokerVariables {
		if seen[name] != 1 {
			t.Errorf("%s appears %d times, want once", name, seen[name])
		}
	}
}

// The exec tier runs the brokered commands and keeps the proxy variables, so
// it keeps the bundle too: a Secret volume it does not drop (the other is the
// profile identity map's, which holds no credential), the file's volume, the
// init container and the five variables.
func TestTheExecTierKeepsTheBundleAndNoOtherSecretVolume(t *testing.T) {
	agent := withOutboundCA(execTierTestAgent(ptr.To(int32(2))))
	broker := buildCredentialProxyDeployment(agent, brokerTestPolicyHash)
	spec := buildCredentialProxyExecTierDeployment(agent, broker).Spec.Template.Spec

	assertOutboundCASecretVolume(t, "exec tier", spec.Volumes)
	for _, v := range spec.Volumes {
		if volumeHoldsSecret(v) && v.Name != "outbound-ca" && v.Name != profileIdentitiesVolumeName {
			t.Errorf("the exec tier keeps the Secret volume %s", v.Name)
		}
	}
	if outboundCATestVolume(spec.Volumes, "outbound-ca-trust") == nil || len(spec.InitContainers) != 1 {
		t.Fatalf("the exec tier has no combined file: volumes %v, %d init containers", spec.Volumes, len(spec.InitContainers))
	}
	c := outboundCATestContainer(spec.Containers, credentialProxyContainerName)
	if c == nil {
		t.Fatal("no broker container in the exec tier")
	}
	if m := outboundCATestMount(c.VolumeMounts, "outbound-ca-trust"); m == nil || !m.ReadOnly {
		t.Errorf("exec tier: outbound-ca-trust mount = %v, want read-only", m)
	}
	env := envValues(c.Env)
	if env["HTTPS_PROXY"] == "" {
		t.Fatal("the exec tier has no HTTPS_PROXY; this test assumes it keeps the proxy variables")
	}
	for _, name := range outboundCATestBrokerVariables {
		if env[name] != "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem" {
			t.Errorf("exec tier: %s = %q", name, env[name])
		}
	}

	// Without a bundle the tier drops every other Secret volume, as before.
	plain := execTierTestAgent(ptr.To(int32(2)))
	for _, v := range buildCredentialProxyExecTierDeployment(plain, buildCredentialProxyDeployment(plain, brokerTestPolicyHash)).Spec.Template.Spec.Volumes {
		if volumeHoldsSecret(v) && v.Name != profileIdentitiesVolumeName {
			t.Errorf("with no bundle the exec tier keeps the Secret volume %s", v.Name)
		}
	}
}

// No container of the agent's pod gets the bundle, its variables or its volume.
func TestTheAgentPodGetsNoBundle(t *testing.T) {
	agent := withOutboundCA(teamsInboundTestAgent())
	spec := buildDeployment(agent, "", "", "", "", nil, renderOptions{}).Spec.Template.Spec
	for _, v := range spec.Volumes {
		if strings.HasPrefix(v.Name, "outbound-ca") {
			t.Errorf("the agent pod has the volume %s", v.Name)
		}
	}
	for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
		for _, e := range c.Env {
			switch e.Name {
			case "SSL_CERT_DIR", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTPLIB2_CA_CERTS", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE", "CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE":
				t.Errorf("the agent pod's %s container has %s", c.Name, e.Name)
			}
		}
		for _, m := range c.VolumeMounts {
			if strings.HasPrefix(m.Name, "outbound-ca") {
				t.Errorf("the agent pod's %s container mounts %s", c.Name, m.Name)
			}
		}
	}
	for _, e := range buildAgentAPIAuthEnv(agent) {
		if e.Name == "SSL_CERT_FILE" || e.Name == "REQUESTS_CA_BUNDLE" || e.Name == "SSL_CERT_DIR" {
			t.Errorf("the agent API auth sidecar has %s", e.Name)
		}
	}
}

// With no bundle, or a bundle on a proxy for plain HTTP only, nothing renders:
// no volume, no init container, no variable.
func TestNoBundleChangesNothing(t *testing.T) {
	httpOnly := withOutboundCA(teamsInboundTestAgent())
	httpOnly.Spec.Proxy.HTTPSProxy = ""
	noProxy := teamsInboundTestAgent()
	noProxy.Spec.Proxy = &agentv1alpha1.ProxySpec{CABundleRef: &agentv1alpha1.ProxyCABundleRef{Name: "corp-proxy-ca"}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"a proxy and no bundle":        withProxy(teamsInboundTestAgent()),
		"a bundle on an HTTP proxy":    httpOnly,
		"a bundle and no proxy URL":    noProxy,
		"neither a proxy nor a bundle": teamsInboundTestAgent(),
	} {
		if outboundCAConfigured(agent) {
			t.Errorf("%s: the bundle is configured", name)
		}
		for where, dep := range map[string]*appsv1.Deployment{
			"broker":        buildCredentialProxyDeployment(agent, brokerTestPolicyHash),
			"A2A gateway":   buildA2AGatewayDeployment(agent),
			"Teams inbound": buildA2ATeamsInboundDeployment(agent),
		} {
			spec := dep.Spec.Template.Spec
			if len(spec.InitContainers) != 0 {
				t.Errorf("%s: %s has %d init containers", name, where, len(spec.InitContainers))
			}
			for _, v := range spec.Volumes {
				if strings.HasPrefix(v.Name, "outbound-ca") {
					t.Errorf("%s: %s has the volume %s", name, where, v.Name)
				}
			}
			for _, c := range spec.Containers {
				for _, e := range c.Env {
					switch e.Name {
					case "SSL_CERT_DIR", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTPLIB2_CA_CERTS", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE", "CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE":
						t.Errorf("%s: %s has %s", name, where, e.Name)
					}
				}
			}
		}
	}
}

// The default key applies to an object stored without one.
func TestTheBundleKeyDefaultsToCACrt(t *testing.T) {
	agent := withOutboundCA(teamsInboundTestAgent())
	agent.Spec.Proxy.CABundleRef.Key = ""
	v := outboundCATestVolume(outboundCAVolumes(agent), "outbound-ca")
	if v == nil || v.Secret.Items[0].Key != "ca.crt" {
		t.Errorf("volume = %v, want the key ca.crt", v)
	}
}

// The bundle's volume sits beside a forge's own CA volume under another name.
func TestTheBundleVolumeSharesNoNameWithAForgeCA(t *testing.T) {
	if strings.HasPrefix(outboundCAVolumeName, forgeCAVolumePrefix) || strings.HasPrefix(outboundCATrustVolumeName, forgeCAVolumePrefix) {
		t.Errorf("%s or %s is under the reserved forge prefix %s", outboundCAVolumeName, outboundCATrustVolumeName, forgeCAVolumePrefix)
	}
	agent := withOutboundCA(teamsInboundTestAgent())
	seen := map[string]bool{}
	for _, v := range buildCredentialProxyDeployment(agent, brokerTestPolicyHash).Spec.Template.Spec.Volumes {
		if seen[v.Name] {
			t.Errorf("the broker has two volumes named %s", v.Name)
		}
		seen[v.Name] = true
	}
}
