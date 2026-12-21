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
	"context"
	"reflect"
	"regexp"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The port findings_listener.py binds (its LISTEN_PORT).
const findingsListenerTestPort = int32(8701)

// The two values the broker code fixes, written out: the path it reads the
// token at, and the one form of address its relay takes. A change of the
// operator's side alone fails these tests.
const (
	findingsListenerTestTokenPath = "/var/run/secrets/kubeagents/findings-listener/token"
	findingsListenerTestURL       = "http://test-agent-findings.test-ns.svc.cluster.local:8701"
)

// findingsListenerTestURLForm is the address form the relay takes: http, one
// DNS label, the namespace, .svc.cluster.local, the port written out, and nothing behind it.
var findingsListenerTestURLForm = regexp.MustCompile(`^http://[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.test-ns\.svc\.cluster\.local:8701$`)

// The settings that name no pair: unset is the empty value here, since
// the operator reads the name with os.Getenv.
var findingsListenerOffSettings = []string{
	"", " ", ",", " , ,", "fleet-audit", "fleet-audit:", ":weekly-brief", "Fleet-Audit:weekly-brief", "fleet-audit:Weekly_Brief",
	"fleet-audit:weekly-brief:more", "fleet_audit:x,-x:y,x-:y, a b :c,", strings.Repeat("a", 64) + ":weekly-brief", "fleet-audit:" + strings.Repeat("b", 64),
}

// findingsListenerPodContainers is each container of a pod, its init
// containers first: agent-api-auth is an init container of the gateway pod.
func findingsListenerPodContainers(spec corev1.PodSpec) []corev1.Container {
	return append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...)
}

// findingsListenerGatewayContainers is each container of the gateway pod as
// the operator renders it.
func findingsListenerGatewayContainers(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	return findingsListenerPodContainers(buildDeployment(agent, "", "", "", "", nil, renderOptions{}).Spec.Template.Spec)
}

// findingsListenerContainers is every container the operator renders that
// spec.deployment.env or the listener's names could reach: the gateway pod's
// (agent-api-auth is one of them), the broker's and those of the exec tier
// derived from it, init containers included.
func findingsListenerContainers(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	containers := findingsListenerGatewayContainers(agent)
	broker := buildCredentialProxyDeployment(agent, "hash")
	containers = append(containers, findingsListenerPodContainers(broker.Spec.Template.Spec)...)
	exec := buildCredentialProxyExecTierDeployment(agent, broker.DeepCopy())
	for _, c := range findingsListenerPodContainers(exec.Spec.Template.Spec) {
		c.Name = "exec-tier/" + c.Name
		containers = append(containers, c)
	}
	return containers
}

func TestFindingsReadPairsParse(t *testing.T) {
	for _, tc := range []struct {
		setting string
		want    []string
	}{
		{"fleet-audit:weekly-brief", []string{"fleet-audit:weekly-brief"}},
		{" platform:weekly-brief , fleet-audit:weekly-brief,platform:weekly-brief,", []string{"fleet-audit:weekly-brief", "platform:weekly-brief"}},
		{"Bad_Name:ok,ok:ok,-x:y,x-:y,0:0,fleet-audit", []string{"0:0", "ok:ok"}},
		{strings.Repeat("a", 63) + ":" + strings.Repeat("b", 63) + "," + strings.Repeat("a", 64) + ":ok,ok:" + strings.Repeat("b", 64), []string{strings.Repeat("a", 63) + ":" + strings.Repeat("b", 63)}},
	} {
		t.Setenv(findingsReadPairsOperatorEnv, tc.setting)
		if got := findingsReadPairs(); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("setting %q: pairs %q, want %q", tc.setting, got, tc.want)
		}
	}
	for _, setting := range findingsListenerOffSettings {
		t.Setenv(findingsReadPairsOperatorEnv, setting)
		if got := findingsReadPairs(); len(got) != 0 || findingsListenerRendered() {
			t.Errorf("setting %q: pairs %q, want none and the listener off", setting, got)
		}
	}
}

// With a setting that names no pair the operator renders nothing for the
// listener: none of its names on a container of the gateway pod, of the
// broker or of the exec tier, no container port, no token, no rule on the
// port, and the render is the render of an unset setting.
func TestFindingsListenerIsNotRenderedWithNoPair(t *testing.T) {
	agent := reportStoreAgent("")
	profile := netpolProfile{Generated: true, OperatorNamespace: "kubeagents-system"}
	t.Setenv(findingsReadPairsOperatorEnv, "")
	unsetContainers := findingsListenerContainers(agent)
	unsetBroker := buildCredentialProxyDeployment(agent, "hash")
	unsetPolicy := buildNetworkPolicy(agent, nil, profile, false, "", false)
	for _, setting := range findingsListenerOffSettings {
		t.Setenv(findingsReadPairsOperatorEnv, setting)
		containers := findingsListenerContainers(agent)
		for _, c := range containers {
			for _, name := range append(append([]string{}, findingsListenerEnvNames...), findingsReadEnvNames...) {
				if value, ok := storeEnvValue(c.Env, name); ok {
					t.Errorf("setting %q: container %s carries %s=%q", setting, c.Name, name, value)
				}
			}
			for _, p := range c.Ports {
				if p.ContainerPort == findingsListenerTestPort || p.Name == findingsListenerPortName {
					t.Errorf("setting %q: container %s declares the listener's port", setting, c.Name)
				}
			}
			for _, m := range c.VolumeMounts {
				if m.Name == findingsListenerTokenVolume || strings.HasPrefix(findingsListenerTestTokenPath, m.MountPath+"/") {
					t.Errorf("setting %q: container %s mounts %s at %s", setting, c.Name, m.Name, m.MountPath)
				}
			}
		}
		broker := buildCredentialProxyDeployment(agent, "hash")
		for _, v := range broker.Spec.Template.Spec.Volumes {
			if v.Name == findingsListenerTokenVolume {
				t.Errorf("setting %q: the broker carries the listener's token volume", setting)
			}
		}
		policy := buildNetworkPolicy(agent, nil, profile, false, "", false)
		for _, rule := range policy.Spec.Ingress {
			if admits(rule, corev1.ProtocolTCP, findingsListenerTestPort) {
				t.Errorf("setting %q: a rule of the gateway policy admits the listener's port: %+v", setting, rule)
			}
		}
		if !reflect.DeepEqual(containers, unsetContainers) || !reflect.DeepEqual(broker, unsetBroker) || !reflect.DeepEqual(policy, unsetPolicy) {
			t.Errorf("setting %q: the render differs from the render of an unset setting", setting)
		}
	}
}

// When the allowlist names a pair, agent-api-auth carries the switch, the
// broker's subject, the broker's pod-name prefix and the port, and no other
// container of the gateway pod does.
func TestFindingsListenerSidecarRendersWhenTheAllowlistNamesAPair(t *testing.T) {
	t.Setenv(findingsReadPairsOperatorEnv, "fleet-audit:weekly-brief")
	agent := reportStoreAgent("")
	var sidecars []corev1.Container
	for _, c := range findingsListenerGatewayContainers(agent) {
		if c.Name == agentAPIAuthContainerName {
			sidecars = append(sidecars, c)
		}
	}
	if len(sidecars) != 1 {
		t.Fatalf("the gateway pod renders %d containers named %s, want 1", len(sidecars), agentAPIAuthContainerName)
	}
	sidecar := sidecars[0]
	for name, want := range map[string]string{
		findingsListenerEnabledEnv:          "1",
		findingsListenerAllowedSubjectEnv:   "system:serviceaccount:test-ns:test-agent",
		findingsListenerAllowedPodPrefixEnv: "test-agent-credential-proxy-",
	} {
		if got, ok := storeEnvValue(sidecar.Env, name); !ok || got != want {
			t.Errorf("%s=%q (set %v), want %q", name, got, ok, want)
		}
	}
	if _, ok := storeEnvValue(sidecar.Env, findingsListenerKeyEnv); ok {
		t.Errorf("the operator sets the listener's key name; the listener's start derives it")
	}
	var ports []corev1.ContainerPort
	for _, p := range sidecar.Ports {
		if p.ContainerPort == findingsListenerTestPort || p.Name == findingsListenerPortName {
			ports = append(ports, p)
		}
	}
	if want := []corev1.ContainerPort{{Name: "findings", ContainerPort: findingsListenerTestPort}}; !reflect.DeepEqual(ports, want) {
		t.Errorf("the listener's port on agent-api-auth is %+v, want %+v", ports, want)
	}
	for _, c := range findingsListenerGatewayContainers(agent) {
		if c.Name == agentAPIAuthContainerName {
			continue
		}
		for _, name := range findingsListenerEnvNames {
			if _, ok := storeEnvValue(c.Env, name); ok {
				t.Errorf("container %s carries %s", c.Name, name)
			}
		}
		for _, p := range c.Ports {
			if p.ContainerPort == findingsListenerTestPort {
				t.Errorf("container %s declares the listener's port", c.Name)
			}
		}
	}
	// The subject follows spec.security.serviceAccountName, the broker's.
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: "custom-broker"}
	if got, _ := storeEnvValue(buildAgentAPIAuthEnv(agent), findingsListenerAllowedSubjectEnv); got != "system:serviceaccount:test-ns:custom-broker" {
		t.Errorf("subject %q does not follow the broker's ServiceAccount", got)
	}
}

// The broker carries one token of the listener's audience at the path its
// code reads, the address in the one form its relay takes, and the sorted
// allowlist. No environment name gives the token's path. The exec tier
// derived from it carries none of the three.
func TestFindingsListenerBrokerTokenAddressAndExecTierDrop(t *testing.T) {
	t.Setenv(findingsReadPairsOperatorEnv, " platform:weekly-brief ,fleet-audit:weekly-brief,Bad_Name:weekly-brief,platform:weekly-brief")
	agent := reportStoreAgent("")
	broker := buildCredentialProxyDeployment(agent, "hash")
	spec := broker.Spec.Template.Spec
	var volumes []corev1.Volume
	for _, v := range spec.Volumes {
		if v.Name == findingsListenerTokenVolume {
			volumes = append(volumes, v)
		}
	}
	if len(volumes) != 1 || volumes[0].Projected == nil || len(volumes[0].Projected.Sources) != 1 {
		t.Fatalf("the broker's volumes for the listener's token: %+v, want one projected volume with one source", volumes)
	}
	token := volumes[0].Projected.Sources[0].ServiceAccountToken
	if token == nil || token.Audience != "kubeagents-findings-listener" {
		t.Fatalf("the token is not bound to the listener's audience: %+v", token)
	}
	if token.ExpirationSeconds == nil || *token.ExpirationSeconds != 3600 || volumes[0].Projected.DefaultMode == nil || *volumes[0].Projected.DefaultMode != 0400 {
		t.Errorf("the token's expiry and file mode are not 3600 seconds and 0400")
	}
	var mountPaths []string
	for _, c := range findingsListenerPodContainers(spec) {
		for _, m := range c.VolumeMounts {
			if m.Name == findingsListenerTokenVolume {
				if !m.ReadOnly {
					t.Errorf("the token mount on %s is writable", c.Name)
				}
				mountPaths = append(mountPaths, c.Name+":"+m.MountPath+"/"+token.Path)
			}
		}
	}
	if want := []string{spec.Containers[0].Name + ":" + findingsListenerTestTokenPath}; !reflect.DeepEqual(mountPaths, want) {
		t.Errorf("the token is mounted at %q, want %q alone: the broker's container reads it at a constant path", mountPaths, want)
	}
	env := spec.Containers[0].Env
	if url, _ := storeEnvValue(env, findingsListenerURLEnv); url != findingsListenerTestURL || !findingsListenerTestURLForm.MatchString(url) {
		t.Errorf("address %q, want %q", url, findingsListenerTestURL)
	}
	if pairs, _ := storeEnvValue(env, findingsReadPairsEnv); pairs != "fleet-audit:weekly-brief,platform:weekly-brief" {
		t.Errorf("allowlist %q, want the entries of the pair form once each, sorted", pairs)
	}
	for _, e := range env {
		if strings.Contains(e.Value, "/var/run/secrets/kubeagents/findings-listener") {
			t.Errorf("%s=%q names the token's path; no environment name gives it", e.Name, e.Value)
		}
	}
	// The gateway pod carries neither of the broker's two names.
	for _, c := range findingsListenerGatewayContainers(agent) {
		for _, name := range findingsReadEnvNames {
			if _, ok := storeEnvValue(c.Env, name); ok {
				t.Errorf("container %s of the gateway pod carries %s", c.Name, name)
			}
		}
	}

	exec := buildCredentialProxyExecTierDeployment(agent, broker.DeepCopy())
	for _, v := range exec.Spec.Template.Spec.Volumes {
		if v.Name == findingsListenerTokenVolume {
			t.Errorf("the exec tier keeps the listener's token volume")
		}
		if v.Projected != nil {
			for _, src := range v.Projected.Sources {
				if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience == findingsListenerAudience {
					t.Errorf("the exec tier holds a token of the listener's audience in volume %s", v.Name)
				}
			}
		}
	}
	for _, c := range findingsListenerPodContainers(exec.Spec.Template.Spec) {
		for _, m := range c.VolumeMounts {
			if m.Name == findingsListenerTokenVolume {
				t.Errorf("the exec tier mounts the listener's token")
			}
		}
		for _, name := range findingsReadEnvNames {
			if _, ok := storeEnvValue(c.Env, name); ok {
				t.Errorf("the exec tier keeps %s", name)
			}
		}
	}
}

// The address has the one form for a long agent name too: one DNS label.
func TestFindingsListenerAddressIsOneLabel(t *testing.T) {
	agent := reportStoreAgent("")
	agent.Name = strings.Repeat("a", 63-len("-report-store"))
	if name := findingsListenerName(agent); len(name) > 63 {
		t.Errorf("an agent name that fits the report store's Service gives a %d-character name for the listener's", len(name))
	}
	if url := findingsListenerURL(agent); !findingsListenerTestURLForm.MatchString(url) {
		t.Errorf("address %q is not in the one form", url)
	}
}

// A CR cannot set a name of the listener, or of the broker's two, through
// spec.deployment.env: with the setting off none is rendered, and with it on
// each keeps the operator's value.
func TestFindingsListenerEnvIsReserved(t *testing.T) {
	const fromTheCR = "from-the-cr"
	names := append(append([]string{}, findingsListenerEnvNames...), findingsReadEnvNames...)
	if len(findingsListenerEnvNames) != 4 || len(findingsReadEnvNames) != 2 {
		t.Fatalf("the reserved names are %q and %q, want the switch, the subject, the prefix and the key, then the address and the allowlist",
			findingsListenerEnvNames, findingsReadEnvNames)
	}
	for _, setting := range []string{"", "fleet-audit:weekly-brief"} {
		t.Setenv(findingsReadPairsOperatorEnv, setting)
		agent := reportStoreAgent("")
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
		for _, name := range names {
			agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: name, Value: fromTheCR})
		}
		for _, c := range findingsListenerContainers(agent) {
			for _, e := range c.Env {
				if e.Value == fromTheCR {
					t.Errorf("setting %q: spec.deployment.env set %s on container %s", setting, e.Name, c.Name)
				}
			}
		}
	}
}

// With the allowlist naming a pair, the gateway policy carries the
// listener's rule, the broker's pods to 8701, exactly once, and nothing else
// in it admits that port.
func TestGatewayNetpolCarriesTheFindingsRule(t *testing.T) {
	t.Setenv(findingsReadPairsOperatorEnv, "fleet-audit:weekly-brief")
	profile := netpolProfile{Generated: true, OperatorNamespace: "kubeagents-system"}
	agent := reportStoreAgent("")
	np := buildNetworkPolicy(agent, nil, profile, false, "", false)
	rules := findingsListenerIngressRules(agent)
	if len(rules) != 1 {
		t.Fatalf("the listener has %d rules, want 1", len(rules))
	}
	want := rules[0]
	var count int
	for _, rule := range np.Spec.Ingress {
		if reflect.DeepEqual(rule, want) {
			count++
			continue
		}
		if admits(rule, corev1.ProtocolTCP, findingsListenerTestPort) {
			t.Errorf("a rule other than the broker's admits 8701: %+v", rule)
		}
	}
	if count != 1 {
		t.Fatalf("the gateway policy carries the listener's rule %d times, want 1: %+v", count, np.Spec.Ingress)
	}
	if got := want.From[0].PodSelector.MatchLabels; !reflect.DeepEqual(got, credentialProxySelector(agent)) || len(want.From) != 1 {
		t.Errorf("the listener's rule admits %+v, want the broker's pods alone", want.From)
	}
	if len(want.Ports) != 1 || want.Ports[0].Port.IntVal != findingsListenerTestPort || want.Ports[0].EndPort != nil {
		t.Errorf("the listener's rule admits ports %+v, want %d alone", want.Ports, findingsListenerTestPort)
	}
	if admits(want, corev1.ProtocolTCP, auditReportStorePort) {
		t.Errorf("the listener's rule admits the report store's port")
	}
}

// The reconcile applies the Service only when the allowlist names a pair,
// deletes it when the setting is taken back, and never deletes a same-named
// Service it does not control.
func TestReconcileFindingsListener(t *testing.T) {
	ctx := context.Background()
	key := types.NamespacedName{Namespace: "test-ns", Name: "test-agent-findings"}
	scheme := setupScheme()
	agent := reportStoreAgent("")
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	t.Setenv(findingsReadPairsOperatorEnv, "")
	if err := r.reconcileFindingsListener(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := cl.Get(ctx, key, &corev1.Service{}); err == nil {
		t.Fatalf("a Service is rendered with an unset allowlist")
	}

	t.Setenv(findingsReadPairsOperatorEnv, "fleet-audit:weekly-brief")
	if err := r.reconcileFindingsListener(ctx, agent); err != nil {
		t.Fatal(err)
	}
	svc := &corev1.Service{}
	if err := cl.Get(ctx, key, svc); err != nil {
		t.Fatalf("Service not rendered: %v", err)
	}
	if !metav1.IsControlledBy(svc, agent) {
		t.Errorf("Service is not controlled by the agent")
	}
	if want := map[string]string{"app": "test-agent-gateway"}; !reflect.DeepEqual(svc.Spec.Selector, want) {
		t.Errorf("the Service selects %v, want the gateway pod %v", svc.Spec.Selector, want)
	}
	if len(svc.Spec.Ports) != 1 || svc.Spec.Ports[0].Port != findingsListenerTestPort || svc.Spec.Ports[0].TargetPort != intstr.FromInt32(findingsListenerTestPort) {
		t.Errorf("the Service's ports are %+v, want %d to the port number %d", svc.Spec.Ports, findingsListenerTestPort, findingsListenerTestPort)
	}
	if svc.Spec.Type != corev1.ServiceTypeClusterIP {
		t.Errorf("the Service has the type %q, want ClusterIP", svc.Spec.Type)
	}

	t.Setenv(findingsReadPairsOperatorEnv, "fleet-audit")
	if err := r.reconcileFindingsListener(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := cl.Get(ctx, key, &corev1.Service{}); err == nil {
		t.Errorf("the Service survived a setting that names no pair")
	}

	foreign := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: key.Name, Namespace: key.Namespace}}
	other := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, foreign).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r = &PlatformAgentReconciler{Client: other, Scheme: scheme}
	t.Setenv(findingsReadPairsOperatorEnv, "")
	if err := r.reconcileFindingsListener(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := other.Get(ctx, key, &corev1.Service{}); err != nil {
		t.Errorf("deleted a Service it does not control: %v", err)
	}
}
