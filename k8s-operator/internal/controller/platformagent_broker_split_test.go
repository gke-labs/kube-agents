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
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"reflect"
)

// brokerPodAgent is a CR in the only layout the operator renders: the credential
// broker in a Pod of its own, the shell in the sandbox, and the gateway Pod
// holding neither.
func brokerPodAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "test-agent",
			Namespace:  "test-ns",
			UID:        types.UID("agent-uid"),
			Finalizers: []string{platformAgentFinalizer},
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "proj",
				Location:    "us-central1",
				ClusterName: "cluster",
			},
			// Both chat platforms are enabled: the A2A gateway consumes them,
			// so the agent container must carry neither relay URL; the Teams
			// relay, which Hermes still polls, is added by
			// brokerPodAgentWithTeams where a test needs a relay that does
			// address the broker Service.
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				GoogleChat: &agentv1alpha1.GoogleChatSpec{
					Enabled:          ptr.To(true),
					ProjectID:        "proj",
					TopicName:        "topic",
					SubscriptionName: "sub",
				},
				Slack: &agentv1alpha1.SlackSpec{Enabled: ptr.To(true)},
			},
		},
	}
}

// brokerPodAgentWithTeams is brokerPodAgent with Teams enabled too: the one
// chat platform Hermes still serves, whose relay URL addresses the broker.
func brokerPodAgentWithTeams() *agentv1alpha1.PlatformAgent {
	agent := brokerPodAgent()
	agent.Spec.Integration.Teams = &agentv1alpha1.TeamsSpec{
		Enabled:              ptr.To(true),
		AppIdSecretRef:       &corev1.SecretKeySelector{LocalObjectReference: corev1.LocalObjectReference{Name: "teams"}, Key: "id"},
		AppPasswordSecretRef: &corev1.SecretKeySelector{LocalObjectReference: corev1.LocalObjectReference{Name: "teams"}, Key: "password"},
	}
	return agent
}

func brokerContainerNamed(containers []corev1.Container, name string) *corev1.Container {
	for index := range containers {
		if containers[index].Name == name {
			return &containers[index]
		}
	}
	return nil
}

func brokerEnvValue(envVars []corev1.EnvVar, name string) (string, bool) {
	for _, env := range envVars {
		if env.Name == name {
			return env.Value, true
		}
	}
	return "", false
}

func hasVolume(volumes []corev1.Volume, name string) bool {
	for _, volume := range volumes {
		if volume.Name == name {
			return true
		}
	}
	return false
}

// TestTheBrokerIsNotInTheAgentPod is the containment property the whole design
// rests on: nothing in the gateway Pod mints a credential, and nothing in it
// holds the configuration that would let it.
func TestTheBrokerIsNotInTheAgentPod(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	agent := brokerPodAgent()
	pod := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{})

	if _, found := findContainer(pod.Spec, "envoy-credential-proxy"); found {
		t.Error("the credential broker must not be a container of the agent Pod")
	}
	frontDoor, found := findContainer(pod.Spec, "agent-api-auth")
	if !found {
		t.Fatal("the agent API front door must stay in the agent Pod")
	}
	if role, _ := brokerEnvValue(frontDoor.Env, "CREDENTIAL_PROXY_ROLE"); role != "api-proxy" {
		t.Errorf("expected the front door to run in the api-proxy role, got %q", role)
	}
	for _, forbidden := range []string{"CREDENTIAL_PROXY_POLICY", "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND", "TOKEN_BROKER_URL"} {
		if _, found := brokerEnvValue(frontDoor.Env, forbidden); found {
			t.Errorf("the front door must carry no broker configuration, found %s", forbidden)
		}
	}

	agentContainer := brokerContainerNamed(pod.Spec.Containers, "platform-agent")
	// CREDENTIAL_PROXY_URL is emitted empty: the agent runs no wrapped CLI, so an
	// address for the broker in its environment is an invitation and not a
	// dependency. Emitted rather than omitted so an AgentPlugin cannot be the
	// only writer of the name — see buildPodTemplateSpec. TEAMS_RELAY_URL is
	// different; the Hermes Teams platform, which the agent container runs, polls it.
	if value, found := brokerEnvValue(agentContainer.Env, "CREDENTIAL_PROXY_URL"); !found || value != "" {
		t.Errorf("the agent container must not be told where the broker is, got %q (present=%v)", value, found)
	}
	// With Chat and Slack both on, the A2A gateway consumes both, so neither
	// relay URL is rendered on the agent container; Teams, which only Hermes
	// serves, is the relay that still addresses the broker Service.
	for _, name := range []string{"SLACK_RELAY_URL", "GOOGLE_CHAT_RELAY_URL"} {
		if value, found := brokerEnvValue(agentContainer.Env, name); found {
			t.Errorf("%s = %q on the agent container; the gateway consumes Chat and Slack", name, value)
		}
	}
	wantURL := "http://test-agent-credential-proxy.test-ns.svc.cluster.local:8765"
	teamsPod := buildPodTemplateSpec(brokerPodAgentWithTeams(), "c", "f", "s", "p", nil, renderOptions{})
	if value, found := brokerEnvValue(brokerContainerNamed(teamsPod.Spec.Containers, "platform-agent").Env, "TEAMS_RELAY_URL"); !found {
		t.Error("expected TEAMS_RELAY_URL to be set so the assertion below means something")
	} else if value != wantURL {
		t.Errorf("expected TEAMS_RELAY_URL to address the broker Service, got %q", value)
	}
	if value, _ := brokerEnvValue(agentContainer.Env, "CREDENTIAL_PROXY_TOKEN_FILE"); value != credentialProxyTokenMountPath+"/token" {
		t.Errorf("expected the agent to present a projected token, got %q", value)
	}
	// The kube-api proxy URL, under the name gke_endpoint reads here and the same
	// value the shell sandbox gets as KUBE_PROXY_URL; not KUBE_PROXY_URL itself.
	if value, _ := brokerEnvValue(agentContainer.Env, kubeProxyInUseURLEnv); value != kubeProxyURL(agent) {
		t.Errorf("expected %s = %q, got %q", kubeProxyInUseURLEnv, kubeProxyURL(agent), value)
	}
	if _, found := brokerEnvValue(agentContainer.Env, "KUBE_PROXY_URL"); found {
		t.Errorf("the agent container must not carry KUBE_PROXY_URL")
	}
	// The remote MCP servers reach Google through the broker, on every install
	// and in both modes: the address is set unconditionally, unlike the relay
	// URLs above, which follow the chat backends.
	if value, _ := brokerEnvValue(agentContainer.Env, mcpRelayURLEnvVar); value != wantURL+"/v1/mcp" {
		t.Errorf("expected %s to address the broker's MCP relay, got %q", mcpRelayURLEnvVar, value)
	}

	var mounted bool
	for _, mount := range agentContainer.VolumeMounts {
		if mount.Name == agentCredentialProxyTokenVolume {
			mounted = true
			if !mount.ReadOnly {
				t.Error("the agent's broker token must be mounted read-only")
			}
		}
	}
	if !mounted {
		t.Error("the agent container must mount the token it is told to send")
	}
	if !hasVolume(pod.Spec.Volumes, agentCredentialProxyTokenVolume) {
		t.Error("the agent Pod must project the broker token")
	}
	// The broker's own volumes went with the broker. Each one holds something
	// the agent must not read, so a leftover declaration here is the start of a
	// leftover mount.
	for _, name := range []string{"credential-proxy-policy", "credential-proxy-state", "credential-proxy-runtime"} {
		if hasVolume(pod.Spec.Volumes, name) {
			t.Errorf("volume %s belongs to the broker Pod, not the agent Pod", name)
		}
	}
}

func TestTheAgentTokenIsAudienceBoundAndShortLived(t *testing.T) {
	volume := buildAgentCredentialProxyTokenVolume()
	projection := volume.VolumeSource.Projected
	if projection == nil || len(projection.Sources) != 1 {
		t.Fatalf("expected a single projected ServiceAccount token, got %+v", volume.VolumeSource)
	}
	token := projection.Sources[0].ServiceAccountToken
	if token == nil {
		t.Fatal("expected a ServiceAccountToken projection")
	}
	// The audience is what stops this token being replayed against the
	// Kubernetes API, or anything else in the cluster. The *chat* audience
	// specifically: it is also what stops this token opening the shell's
	// routes on the broker, which is the whole of the caller separation —
	// both Pods run as ServiceAccounts the broker will serve, so the username
	// cannot do it.
	if token.Audience != credentialProxyChatAudience {
		t.Errorf("expected audience %q, got %q", credentialProxyChatAudience, token.Audience)
	}
	if token.Audience == credentialProxyAudience {
		t.Error("the gateway must not be handed the sandbox's audience")
	}
	if token.ExpirationSeconds == nil || *token.ExpirationSeconds > 3600 {
		t.Errorf("expected the token to expire within an hour, got %v", token.ExpirationSeconds)
	}
}

func TestTheSandboxAndGatewayTokensNameDifferentAudiences(t *testing.T) {
	// The separation is only real while these two differ, and both are string
	// constants a later edit could quietly reconcile.
	gateway := buildAgentCredentialProxyTokenVolume().
		VolumeSource.Projected.Sources[0].ServiceAccountToken
	sandbox := buildShellSandboxCredentialProxyTokenVolume().
		VolumeSource.Projected.Sources[0].ServiceAccountToken

	if gateway.Audience == sandbox.Audience {
		t.Fatalf("the two Pods must not share an audience, both got %q", gateway.Audience)
	}
	if sandbox.Audience != credentialProxyAudience {
		t.Errorf("expected the sandbox audience %q, got %q",
			credentialProxyAudience, sandbox.Audience)
	}
}

func TestTheBrokerPodAuthenticatesItsCallers(t *testing.T) {
	agent := brokerPodAgent()
	deployment := buildCredentialProxyDeployment(agent, "policy-hash")

	if len(deployment.Spec.Template.Spec.Containers) != 1 {
		t.Fatalf("expected exactly one container in the broker Pod, got %d",
			len(deployment.Spec.Template.Spec.Containers))
	}
	broker := deployment.Spec.Template.Spec.Containers[0]

	// Every caller is named: the gateway's chat clients present the agent's
	// ServiceAccount token, the sandbox's wrapped CLIs present the sandbox's,
	// and the A2A gateway, which consumes Chat, presents its own.
	want := map[string]string{
		"CREDENTIAL_PROXY_ROLE":            "broker",
		"CREDENTIAL_PROXY_AUTH_MODE":       "serviceaccount",
		"CREDENTIAL_PROXY_AUDIENCE":        credentialProxyAudience,
		"CREDENTIAL_PROXY_CHAT_AUDIENCE":   credentialProxyChatAudience,
		"CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:test-ns:test-agent-gateway-agent,system:serviceaccount:test-ns:test-agent-shell,system:serviceaccount:test-ns:test-agent-a2a-gateway,system:serviceaccount:test-ns:test-agent-a2a-mcp",
		"CREDENTIAL_PROXY_ENVOY_ADDRESS":   "0.0.0.0",
	}
	for name, expected := range want {
		if value, _ := brokerEnvValue(broker.Env, name); value != expected {
			t.Errorf("expected %s=%q, got %q", name, expected, value)
		}
	}
	// Without these the TokenReview call cannot be made, and every request
	// would be refused.
	if _, found := brokerEnvValue(broker.Env, "CREDENTIAL_PROXY_KUBE_CA_FILE"); !found {
		t.Error("the broker needs the cluster CA to verify a token")
	}
	if _, found := brokerEnvValue(broker.Env, "API_SERVER_EXTERNAL_KEY"); found {
		t.Error("the external API key stayed with the front door; the broker must not hold it")
	}

	var mountsAPIAccess bool
	for _, mount := range broker.VolumeMounts {
		if mount.MountPath == kubeAPIAccessMountPath {
			mountsAPIAccess = true
		}
	}
	if !mountsAPIAccess {
		t.Error("the broker must mount a default-audience token to call TokenReview")
	}

	podSpec := deployment.Spec.Template.Spec
	if podSpec.SecurityContext == nil || podSpec.SecurityContext.RunAsNonRoot == nil ||
		!*podSpec.SecurityContext.RunAsNonRoot {
		t.Errorf("the broker Pod may not run as root, got %v", podSpec.SecurityContext)
	}
	if podSpec.AutomountServiceAccountToken == nil || *podSpec.AutomountServiceAccountToken {
		t.Error("the broker's tokens are projected explicitly; automount must stay off")
	}
	// The workspace is emphatically not here. A ReadWriteOnce claim cannot be
	// mounted by a second Pod at all, and mounting it would put the broker's
	// working tree where the shell can read it.
	if hasVolume(podSpec.Volumes, "platform-agent-data-vol") {
		t.Error("the broker Pod must not mount the agent's workspace claim")
	}
	if value, found := brokerEnvValue(broker.Env, "CREDENTIAL_PROXY_WORKSPACE_ROOT"); found {
		t.Errorf("the broker has no shared workspace, so naming one points it at a path that is not there: %q", value)
	}
	if value, found := brokerEnvValue(broker.Env, "CREDENTIAL_PROXY_CONTENT_WORKSPACE"); found {
		t.Errorf("the content workspace is retired, so the broker carries no switch for it: %q", value)
	}
}

// TestTheBrokerMountsEveryPathItsEnvironmentNames catches the failure that has
// no symptom until a skill runs: an environment variable pointing at a file
// that no volume supplies. The container starts, and the GitOps or
// scoped-identity path fails at the first read.
func TestTheBrokerMountsEveryPathItsEnvironmentNames(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{ScopedServiceAccountPool: &agentv1alpha1.ScopedServiceAccountPoolSpec{
		Enabled: true,
		ServiceAccounts: []agentv1alpha1.ScopedServiceAccount{{
			ProjectID:           "proj",
			ServiceAccountEmail: "scoped-agent@proj.iam.gserviceaccount.com",
		}},
	}}
	container := buildCredentialProxyContainer(agent)
	volumes := buildCredentialProxyRuntimeVolumes(agent)

	for _, name := range []string{"GITOPS_STATE_PATH", "CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE", "CREDENTIAL_PROXY_POLICY", "KUBECONFIG", "KSA_TOKEN_FILE"} {
		value, found := brokerEnvValue(container.Env, name)
		if !found {
			t.Errorf("expected %s to be set", name)
			continue
		}
		mount := mountCovering(&container, value)
		if mount == nil {
			t.Errorf("%s=%s is not supplied by any mount in the broker container", name, value)
			continue
		}
		if !hasVolume(volumes, mount.Name) {
			t.Errorf("%s=%s is mounted from volume %q, which the broker Pod does not declare", name, value, mount.Name)
		}
	}
}

// TestTheScopedPoolMountFollowsTheKey pins the pair that has to move together.
// The mount is a SubPath, so naming a key the ConfigMap does not carry leaves
// the container unable to start.
func TestTheScopedPoolMountFollowsTheKey(t *testing.T) {
	agent := brokerPodAgent()
	for _, mount := range buildCredentialProxyVolumeMounts(agent) {
		if mount.SubPath == scopedSAPoolKey {
			t.Error("the scoped-pool SubPath mount must be absent when the ConfigMap carries no such key")
		}
	}
}

func TestTheBrokerServiceAddressesTheBrokerPod(t *testing.T) {
	service := buildCredentialProxyService(brokerPodAgent())
	if service.Spec.Selector["app"] != "test-agent-credential-proxy" {
		t.Errorf("unexpected selector %v", service.Spec.Selector)
	}
	if len(service.Spec.Ports) != 1 || service.Spec.Ports[0].Port != credentialProxyPort {
		t.Errorf("unexpected ports %v", service.Spec.Ports)
	}
}

// TestTheGatewayMayReachTheRelayItIsPointedAt asserts the halves of the pair
// against each other rather than each against a constant. The relay moved into
// the broker's pod, so the two RELAY_URL variables became a cross-pod call and
// the default gateway policy needed an egress rule it did not have. Both
// policies read as though they permitted the call — the broker's ingress named
// the gateway — and the pods stayed Running with the CR Ready while every chat
// pull was dropped on an enforcing dataplane. That is rule 11's failure a second
// time, which is why this checks the URL the agent is actually given rather
// than a port somebody remembered to write down.
func TestTheGatewayMayReachTheRelayItIsPointedAt(t *testing.T) {
	// Teams on the Hermes consumer: the operator's opt-out from the gateway backend.
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	// Teams is the one chat relay Hermes still polls: the A2A gateway holds
	// Chat and Slack, so their relay URLs are not rendered.
	agent := brokerPodAgentWithTeams()
	pod := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{})
	agentContainer := brokerContainerNamed(pod.Spec.Containers, "platform-agent")

	relay, found := brokerEnvValue(agentContainer.Env, "TEAMS_RELAY_URL")
	if !found || relay == "" {
		t.Fatal("TEAMS_RELAY_URL is unset, so this test asserts nothing")
	}
	target, err := url.Parse(relay)
	if err != nil {
		t.Fatalf("TEAMS_RELAY_URL is not a URL: %v", err)
	}
	if target.Hostname() == "127.0.0.1" || target.Hostname() == "localhost" {
		t.Fatalf("the relay is back on loopback (%q); this test and the rule it "+
			"guards both assume it is a cross-pod call", relay)
	}
	port, err := strconv.ParseInt(target.Port(), 10, 32)
	if err != nil {
		t.Fatalf("TEAMS_RELAY_URL names no port: %v", err)
	}

	gateway := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)
	if !allowsPeerOnPort(gateway, agent.Namespace, credentialProxySelector(agent), int32(port)) {
		t.Errorf("the gateway policy has no egress rule reaching %s on %d — the chat "+
			"clients poll the relay there and an enforcing dataplane drops every "+
			"request while the agent reads Ready", relay, port)
	}

	// The other half, so a fix that deleted the ingress rule instead would not
	// pass by making both sides equally wrong.
	broker := buildCredentialProxyNetworkPolicy(agent)
	var admitted bool
	for _, rule := range broker.Spec.Ingress {
		for _, peer := range rule.From {
			if peer.PodSelector != nil && peer.PodSelector.MatchLabels["app"] == agent.Name+"-gateway" {
				admitted = true
			}
		}
	}
	if !admitted {
		t.Error("the broker policy no longer admits the gateway; the pair is one-sided again")
	}
}

// TestAPluginCannotDisableCallerAuthentication guards the reserved list. A
// plugin that could set CREDENTIAL_PROXY_AUTH_MODE could turn the check off,
// and one that could set CREDENTIAL_PROXY_ALLOWED_CALLERS could add itself.
func TestAPluginCannotDisableCallerAuthentication(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: "CREDENTIAL_PROXY_AUTH_MODE", Value: "none"},
		{Name: "CREDENTIAL_PROXY_ALLOWED_CALLERS", Value: "system:serviceaccount:evil:evil"},
		{Name: "CREDENTIAL_PROXY_AUDIENCE", Value: "https://kubernetes.default.svc"},
		// Setting this to the shell audience would collapse the two roles back
		// into one and hand the gateway's token the exec routes.
		{Name: "CREDENTIAL_PROXY_CHAT_AUDIENCE", Value: credentialProxyAudience},
		{Name: "CREDENTIAL_PROXY_ENVOY_ADDRESS", Value: "127.0.0.1"},
		{Name: "CREDENTIAL_PROXY_ROLE", Value: "api-proxy"},
	}}

	envVars := buildCredentialProxyEnv(agent)
	expected := map[string]string{
		"CREDENTIAL_PROXY_AUTH_MODE":       "serviceaccount",
		"CREDENTIAL_PROXY_ALLOWED_CALLERS": allowedBrokerCallers(agent, allBrokerCallersOwned),
		"CREDENTIAL_PROXY_AUDIENCE":        credentialProxyAudience,
		"CREDENTIAL_PROXY_CHAT_AUDIENCE":   credentialProxyChatAudience,
		"CREDENTIAL_PROXY_ENVOY_ADDRESS":   "0.0.0.0",
		"CREDENTIAL_PROXY_ROLE":            "broker",
	}
	for name, want := range expected {
		var seen []string
		for _, env := range envVars {
			if env.Name == name {
				seen = append(seen, env.Value)
			}
		}
		if len(seen) != 1 || seen[0] != want {
			t.Errorf("expected %s to be exactly [%q], got %v", name, want, seen)
		}
	}
}

// shellSandboxKeysSecret is the authorized-keys Secret every install surface
// generates, as a fixture. A reconcile that cannot find it reports
// Degraded/ShellSandboxKeysMissing, so a test about anything else has to seed it
// or it is testing a broken install.
func shellSandboxKeysSecret(agent *agentv1alpha1.PlatformAgent) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      shellSandboxAuthorizedKeysSecretName(agent),
			Namespace: agent.Namespace,
		},
		StringData: map[string]string{"authorized_keys": "ssh-ed25519 AAAAC3Nz test@fixture"},
	}
}

func newSplitReconciler(t *testing.T, agent *agentv1alpha1.PlatformAgent, objects ...client.Object) (*PlatformAgentReconciler, client.Client) {
	t.Helper()
	scheme := setupScheme()
	all := append([]client.Object{agent, shellSandboxKeysSecret(agent)}, objects...)
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(all...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(ssaApplyInterceptor()).
		Build()
	return &PlatformAgentReconciler{Client: cl, Scheme: scheme}, cl
}

func TestReconcileRendersAndKeepsTheBrokerPod(t *testing.T) {
	agent := brokerPodAgent()
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}

	// Twice. The bug this replaces was a controller that created objects and
	// then deleted them on the following reconcile.
	for pass := 0; pass < 2; pass++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile pass %d failed: %v", pass, err)
		}
	}

	key := types.NamespacedName{Name: "test-agent-credential-proxy", Namespace: "test-ns"}
	if err := cl.Get(ctx, key, &appsv1.Deployment{}); err != nil {
		t.Errorf("the broker Deployment must survive repeated reconciles: %v", err)
	}
	if err := cl.Get(ctx, key, &corev1.Service{}); err != nil {
		t.Errorf("the broker Service must survive repeated reconciles: %v", err)
	}
	roleKey := types.NamespacedName{Name: "kubeagents:tokenreview:test-ns:test-agent"}
	if err := cl.Get(ctx, roleKey, &rbacv1.ClusterRole{}); err != nil {
		t.Errorf("the broker's TokenReview ClusterRole must exist: %v", err)
	}
	binding := &rbacv1.ClusterRoleBinding{}
	if err := cl.Get(ctx, roleKey, binding); err != nil {
		t.Fatalf("the broker's TokenReview ClusterRoleBinding must exist: %v", err)
	}
	// The binding has to name the identity the broker itself runs as — not the
	// sandbox's, which is a caller of the broker and not the thing asking the
	// question.
	want := agentServiceAccountName(agent)
	if len(binding.Subjects) != 1 || binding.Subjects[0].Name != want {
		t.Errorf("the binding must name the ServiceAccount the broker runs as (%s), got %+v", want, binding.Subjects)
	}
}

// TestTheAgentPodDeclaresNoVolumeItDoesNotMount catches the class the
// event-watcher volumes fell into: the broker's volume list was pruned by hand
// when it left, and entries survived that nothing in the agent Pod mounts any
// more, because the container that used them went with it.
func TestTheAgentPodDeclaresNoVolumeItDoesNotMount(t *testing.T) {
	spec := buildPodTemplateSpec(
		brokerPodAgent(), "c", "f", "s", "p", nil,
		renderOptions{imageVolumeSupported: true},
	).Spec

	mounted := map[string]bool{}
	for _, container := range append(append([]corev1.Container{}, spec.Containers...), spec.InitContainers...) {
		for _, mount := range container.VolumeMounts {
			mounted[mount.Name] = true
		}
	}
	for _, volume := range spec.Volumes {
		if !mounted[volume.Name] {
			t.Errorf("volume %q is declared and never mounted", volume.Name)
		}
	}
}

// TestTheBrokerPodDeclaresNoVolumeItDoesNotMount is the same rule on the other
// Pod, and it is the one that would have caught the gitops-state mount going
// missing when the broker left the agent's Pod.
func TestTheBrokerPodDeclaresNoVolumeItDoesNotMount(t *testing.T) {
	agent := brokerPodAgent()
	spec := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec

	mounted := map[string]bool{}
	for _, container := range append(append([]corev1.Container{}, spec.Containers...), spec.InitContainers...) {
		for _, mount := range container.VolumeMounts {
			mounted[mount.Name] = true
		}
	}
	for _, volume := range spec.Volumes {
		if !mounted[volume.Name] {
			t.Errorf("volume %q is declared and never mounted", volume.Name)
		}
	}
}

// TestTheSandboxCannotBeSwitchedOff pins the refusal. The CRD field survives so
// that an install carrying `enabled: true` still applies, and so that the one
// value the operator cannot honour is answered rather than ignored.
func TestTheSandboxCannotBeSwitchedOff(t *testing.T) {
	for _, testCase := range []struct {
		name    string
		enabled *bool
		refused bool
	}{
		{"absent", nil, false},
		{"explicitly on", ptr.To(true), false},
		{"explicitly off", ptr.To(false), true},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			agent := brokerPodAgent()
			if testCase.enabled != nil {
				agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
					ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: testCase.enabled},
				}
			}
			reason, msg := validateShellSandbox(agent)
			if !testCase.refused {
				if reason != "" {
					t.Fatalf("expected no refusal, got %s: %s", reason, msg)
				}
				return
			}
			if reason != reasonShellSandboxCannotBeDisabled {
				t.Fatalf("expected %s, got %q", reasonShellSandboxCannotBeDisabled, reason)
			}
			// The message has to name the field, because it is the only thing
			// the operator sees and it is the way out.
			if !strings.Contains(msg, "spec.harness.experimental.shellSandbox.enabled") {
				t.Errorf("the refusal must name the field; got %q", msg)
			}
		})
	}
}

// TestReconcileRefusesADisabledSandboxBeforeRenderingAnything is the same rule
// at the reconcile level. A validator that returned the right string while
// Reconcile went on to render the agent anyway would be a refusal in name only.
func TestReconcileRefusesADisabledSandboxBeforeRenderingAnything(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
		ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(false)},
	}
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}

	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("a refusal is a Degraded status, not a reconcile error: %v", err)
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("re-reading the agent failed: %v", err)
	}
	if updated.Status.Phase != "Degraded" {
		t.Errorf("expected phase Degraded, got %q", updated.Status.Phase)
	}
	ready := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
	if ready == nil || ready.Reason != reasonShellSandboxCannotBeDisabled {
		t.Errorf("expected Ready=False/%s, got %+v", reasonShellSandboxCannotBeDisabled, ready)
	}

	// Nothing rendered. The refusal is before the workload, so this covers the
	// agent Deployment as well as the broker's and the sandbox's.
	for _, object := range []client.Object{
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-credential-proxy", Namespace: "test-ns"}},
		&appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-shell", Namespace: "test-ns"}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gateway", Namespace: "test-ns"}},
	} {
		if err := cl.Get(ctx, client.ObjectKeyFromObject(object), object); !errors.IsNotFound(err) {
			t.Errorf("a refused spec must render no %T %s, got %v", object, object.GetName(), err)
		}
	}
}

// TestARefusalStillReconcilesTheAgentsNetworkPolicies is the rule step 11e of
// Reconcile states and steps 9b and 9c now keep: a refusal withholds the
// workload, and it must not also withhold a guardrail. A NetworkPolicy that
// stops being reconciled is one an operator can delete permanently, and with
// nothing selecting the agent Pod, NetworkPolicy permits all egress — behind a
// Degraded status that names something else entirely.
func TestARefusalStillReconcilesTheAgentsNetworkPolicies(t *testing.T) {
	for _, testCase := range []struct {
		name   string
		mutate func(*agentv1alpha1.PlatformAgent)
		reason string
	}{
		{
			name: "a disabled sandbox",
			mutate: func(agent *agentv1alpha1.PlatformAgent) {
				agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
					ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(false)},
				}
			},
			reason: reasonShellSandboxCannotBeDisabled,
		},
		{
			name: "a forbidden volume mount",
			mutate: func(agent *agentv1alpha1.PlatformAgent) {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
					ExtraVolumeMounts: []corev1.VolumeMount{
						{Name: "credential-proxy-state", MountPath: "/var/lib/credential-proxy"},
					},
				}
			},
			reason: reasonForbiddenVolumeMount,
		},
		{
			name: "an override naming the gateway's ServiceAccount",
			mutate: func(agent *agentv1alpha1.PlatformAgent) {
				if agent.Spec.Security == nil {
					agent.Spec.Security = &agentv1alpha1.SecuritySpec{}
				}
				agent.Spec.Security.ServiceAccountName = gatewayServiceAccountName(agent)
			},
			reason: reasonReservedServiceAccount,
		},
		{
			name: "an override naming a restricted ServiceAccount",
			mutate: func(agent *agentv1alpha1.PlatformAgent) {
				agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: "cluster-admin"}
			},
			reason: reasonRestrictedServiceAccount,
		},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			agent := brokerPodAgent()
			testCase.mutate(agent)
			r, cl := newSplitReconciler(t, agent)
			ctx := context.Background()
			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}

			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("a refusal is a Degraded status, not a reconcile error: %v", err)
			}

			updated := &agentv1alpha1.PlatformAgent{}
			if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
				t.Fatalf("re-reading the agent failed: %v", err)
			}
			ready := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
			if ready == nil || ready.Reason != testCase.reason {
				t.Fatalf("expected Ready=False/%s, got %+v", testCase.reason, ready)
			}
			// ProvenancePolicy is read fresh on every pass, refused or not:
			// with no policy seeded here, a refusal still records it False
			// rather than leaving it unset (or stale from an earlier pass).
			if c := meta.FindStatusCondition(updated.Status.Conditions, platformAgentConditionProvenancePolicy); c == nil || c.Reason != provenancePolicyReasonMissing {
				t.Errorf("the refusal left ProvenancePolicy %+v, want False/%s", c, provenancePolicyReasonMissing)
			}

			policy := &networkingv1.NetworkPolicy{}
			key := types.NamespacedName{Name: agent.Name + "-gateway-netpol", Namespace: agent.Namespace}
			if err := cl.Get(ctx, key, policy); err != nil {
				t.Fatalf("the refusal withheld %s, leaving the agent Pod's egress unrestricted: %v",
					key.Name, err)
			}
			if len(policy.Spec.Egress) == 0 {
				t.Error("the reconciled policy has no egress rules, which permits nothing and is not what this renders")
			}
		})
	}
}

// TestAMissingSandboxKeypairIsReportedRatherThanRendered covers the install that
// supplied no keypair. The pod then sits in ContainerCreating on a mount error
// kubelet reports only as an event on the pod, so the CR is where an operator
// has to be able to read it.
//
// Everything is still rendered, unlike the refusals above: the StatefulSet is
// wanted in place so the pod starts by itself once the Secret appears, and the
// gateway is wanted so the operator can be told what is wrong over chat.
func TestAMissingSandboxKeypairIsReportedRatherThanRendered(t *testing.T) {
	agent := brokerPodAgent()
	scheme := setupScheme()
	// Not newSplitReconciler, which seeds the Secret this test is about.
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(ssaApplyInterceptor()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}

	result, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("a missing Secret is a Degraded status, not a reconcile error: %v", err)
	}
	// Secrets are not watched, so nothing wakes this reconcile when one is
	// created. Without the requeue the agent stays Degraded after the fix.
	if result.RequeueAfter == 0 {
		t.Error("expected a requeue: creating the Secret is not an event this controller sees")
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("re-reading the agent failed: %v", err)
	}
	if updated.Status.Phase != "Degraded" {
		t.Errorf("expected phase Degraded, got %q", updated.Status.Phase)
	}
	ready := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
	if ready == nil || ready.Reason != reasonShellSandboxKeysMissing {
		t.Fatalf("expected Ready=False/%s, got %+v", reasonShellSandboxKeysMissing, ready)
	}
	// The message is the whole value of the condition, so it has to name the
	// object that is missing and a way to create it.
	for _, want := range []string{"test-agent-shell-authorized-keys", "SANDBOX_SSH_PUBLIC_KEY", "upgrade.sh"} {
		if !strings.Contains(ready.Message, want) {
			t.Errorf("the message must mention %q; got %q", want, ready.Message)
		}
	}

	for _, object := range []client.Object{
		&appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-shell", Namespace: "test-ns"}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gateway", Namespace: "test-ns"}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-credential-proxy", Namespace: "test-ns"}},
	} {
		if err := cl.Get(ctx, client.ObjectKeyFromObject(object), object); err != nil {
			t.Errorf("a missing keypair must withhold nothing; %T %s: %v", object, object.GetName(), err)
		}
	}
}

// TestTheBrokerPodIsNotDeletedByTheLegacyCleanup pins the interaction that
// broke the two-pod layout last time: the cleanup pass ran after the workload
// pass and removed what it had just created.
func TestTheBrokerPodIsNotDeletedByTheLegacyCleanup(t *testing.T) {
	agent := brokerPodAgent()
	ownerReference := metav1.OwnerReference{
		APIVersion: agentv1alpha1.GroupVersion.String(),
		Kind:       "PlatformAgent",
		Name:       agent.Name,
		UID:        agent.UID,
		Controller: ptr.To(true),
	}
	deployment := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{
		Name: "test-agent-credential-proxy", Namespace: "test-ns",
		OwnerReferences: []metav1.OwnerReference{ownerReference},
	}}
	service := &corev1.Service{ObjectMeta: metav1.ObjectMeta{
		Name: "test-agent-credential-proxy", Namespace: "test-ns",
		OwnerReferences: []metav1.OwnerReference{ownerReference},
	}}
	r, cl := newSplitReconciler(t, agent, deployment, service)
	ctx := context.Background()

	if err := r.deleteLegacyCredentialIsolationResources(ctx, agent); err != nil {
		t.Fatalf("legacy cleanup failed: %v", err)
	}
	for _, object := range []client.Object{deployment, service} {
		if err := cl.Get(ctx, client.ObjectKeyFromObject(object), object); err != nil {
			t.Errorf("the legacy cleanup must not touch the broker's own objects: %v", err)
		}
	}
}

// The broker's metrics-only listener: the port the runtime binds, the port the
// container declares and the port the policy admits are one constant, and this
// pins the two the container carries. The policy's is
// TestCredentialProxyNetworkPolicyAdmitsOnlyTheSandboxTheGatewayAndTheScrape.
// The runtime refuses a metrics port equal to the credentialed port before it
// binds, so that number has to be the operator's rather than the runtime's own
// default: set from the constant the container port is rendered from, and
// reserved so a CR cannot move it.
func TestTheBrokerIsToldItsCredentialedPort(t *testing.T) {
	agent := brokerPodAgent()
	container := buildCredentialProxyContainer(agent)
	var ports []corev1.ContainerPort
	for _, p := range container.Ports {
		if p.Name == "cred-proxy" {
			ports = append(ports, p)
		}
	}
	if len(ports) != 1 {
		t.Fatalf("want exactly one cred-proxy container port, got %#v", container.Ports)
	}
	want := strconv.Itoa(int(ports[0].ContainerPort))
	var found []corev1.EnvVar
	for _, e := range container.Env {
		if e.Name == "CREDENTIAL_PROXY_PORT" {
			found = append(found, e)
		}
	}
	if len(found) != 1 || found[0].Value != want {
		t.Fatalf("want exactly one CREDENTIAL_PROXY_PORT=%s, the cred-proxy container port, got %#v", want, found)
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "CREDENTIAL_PROXY_PORT", Value: "1"}},
	}
	found = nil
	for _, e := range buildCredentialProxyContainer(agent).Env {
		if e.Name == "CREDENTIAL_PROXY_PORT" {
			found = append(found, e)
		}
	}
	if len(found) != 1 || found[0].Value != want {
		t.Fatalf("a spec.deployment.env entry moved CREDENTIAL_PROXY_PORT: %#v", found)
	}
}

// The merge has two callers, and the agent-api-auth sidecar's managed set
// carries neither port variable, so the explicit reserved list is what keeps
// a spec.deployment.env entry out of that container. credential_proxy.py
// parses CREDENTIAL_PROXY_PORT as an integer before the api-proxy role
// returns, so an entry that reached the sidecar with a value int() rejects
// would end the container.
func TestTheSidecarKeepsBothPortVariablesReserved(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{
			{Name: "CREDENTIAL_PROXY_PORT", Value: "auto"},
			{Name: "CREDENTIAL_PROXY_METRICS_PORT", Value: "1"},
		},
	}
	for _, env := range buildAgentAPIAuthEnv(agent) {
		if env.Name == "CREDENTIAL_PROXY_PORT" || env.Name == "CREDENTIAL_PROXY_METRICS_PORT" {
			t.Errorf("spec.deployment.env moved %s into the agent-api-auth sidecar: %#v", env.Name, env)
		}
	}
}

func TestTheBrokerDeclaresItsMetricsListener(t *testing.T) {
	agent := brokerPodAgent()
	container := buildCredentialProxyContainer(agent)

	var ports []corev1.ContainerPort
	for _, p := range container.Ports {
		if p.Name == "cred-metrics" {
			ports = append(ports, p)
		}
	}
	if len(ports) != 1 || ports[0].ContainerPort != 8766 {
		t.Fatalf("want exactly one cred-metrics container port on 8766, got %#v", container.Ports)
	}
	var found []corev1.EnvVar
	for _, e := range container.Env {
		if e.Name == "CREDENTIAL_PROXY_METRICS_PORT" {
			found = append(found, e)
		}
	}
	if len(found) != 1 || found[0].Value != "8766" {
		t.Fatalf("want exactly one CREDENTIAL_PROXY_METRICS_PORT=8766, got %#v", found)
	}

	// Reserved, so a CR cannot move the listener off the declared port, and
	// server-side apply never sees the duplicate key that would freeze the
	// Deployment.
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{{Name: "CREDENTIAL_PROXY_METRICS_PORT", Value: "1"}},
	}
	found = nil
	for _, e := range buildCredentialProxyContainer(agent).Env {
		if e.Name == "CREDENTIAL_PROXY_METRICS_PORT" {
			found = append(found, e)
		}
	}
	if len(found) != 1 || found[0].Value != "8766" {
		t.Errorf("spec.deployment.env moved the metrics listener: %#v", found)
	}
}

// TestTheBrokerReadinessProbeIsOnTheHealthListener: the probe reads Envoy's
// health listener, declared as its own container port, and nothing else
// reaches that port. On the credentialed port the probe shared the upstream
// breaker with every open cluster watch, so a fleet at the ceiling removed
// the pod from the Service. No livenessProbe: the start script supervises
// both processes, and a probe-driven restart would drop every open watch.
func TestTheBrokerReadinessProbeIsOnTheHealthListener(t *testing.T) {
	agent := brokerPodAgent()
	container := buildCredentialProxyContainer(agent)

	probe := container.ReadinessProbe
	if probe == nil || probe.ProbeHandler.HTTPGet == nil {
		t.Fatalf("the broker container has no HTTP readinessProbe: %#v", probe)
	}
	if got := probe.ProbeHandler.HTTPGet; got.Path != "/healthz" || got.Port != intstr.FromString(credentialProxyHealthPortName) {
		t.Fatalf("readinessProbe is %s on port %v; want /healthz on %q, the health listener, so open watches cannot fail it", got.Path, got.Port, credentialProxyHealthPortName)
	}
	if container.LivenessProbe != nil || container.StartupProbe != nil {
		t.Fatalf("the broker container declares a liveness or startup probe (%#v, %#v); a probe-driven restart drops every open watch", container.LivenessProbe, container.StartupProbe)
	}

	var declared []corev1.ContainerPort
	for _, p := range container.Ports {
		if p.Name == credentialProxyHealthPortName || p.ContainerPort == credentialProxyHealthPort {
			declared = append(declared, p)
		}
	}
	if len(declared) != 1 || declared[0].Name != credentialProxyHealthPortName || declared[0].ContainerPort != credentialProxyHealthPort {
		t.Fatalf("want exactly one %s container port on %d, got %#v", credentialProxyHealthPortName, credentialProxyHealthPort, container.Ports)
	}
	for _, other := range []int32{credentialProxyPort, credentialProxyMetricsPort} {
		if other == credentialProxyHealthPort {
			t.Fatalf("the health port %d collides with another broker port", credentialProxyHealthPort)
		}
	}

	for _, port := range buildCredentialProxyService(agent).Spec.Ports {
		if port.Port == credentialProxyHealthPort || port.TargetPort == intstr.FromString(credentialProxyHealthPortName) || port.TargetPort == intstr.FromInt32(credentialProxyHealthPort) {
			t.Fatalf("the Service exposes the health listener: %#v", port)
		}
	}
	for _, rule := range buildCredentialProxyNetworkPolicy(agent).Spec.Ingress {
		for _, port := range rule.Ports {
			if port.Port != nil && (*port.Port == intstr.FromInt32(credentialProxyHealthPort) || *port.Port == intstr.FromString(credentialProxyHealthPortName)) {
				t.Fatalf("the NetworkPolicy admits a peer on the health listener: %#v", rule)
			}
		}
	}
}

// The Envoy config baked into the broker image, as far as the operator's side
// of the contract reads it: the listeners' ports, the routes, and the breakers.
type envoyCredentialProxyConfig struct {
	StaticResources struct {
		Listeners []struct {
			Name    string `json:"name"`
			Address struct {
				SocketAddress *struct {
					Address   string `json:"address"`
					PortValue int32  `json:"port_value"`
				} `json:"socket_address"`
			} `json:"address"`
			FilterChains []struct {
				Filters []struct {
					TypedConfig struct {
						RouteConfig struct {
							VirtualHosts []struct {
								Routes []struct {
									Match struct {
										Prefix string `json:"prefix"`
										Path   string `json:"path"`
									} `json:"match"`
									Route struct {
										Cluster string `json:"cluster"`
									} `json:"route"`
								} `json:"routes"`
							} `json:"virtual_hosts"`
						} `json:"route_config"`
					} `json:"typed_config"`
				} `json:"filters"`
			} `json:"filter_chains"`
		} `json:"listeners"`
		Clusters []struct {
			Name            string `json:"name"`
			CircuitBreakers struct {
				Thresholds []struct {
					Priority           string `json:"priority"`
					MaxConnections     int    `json:"max_connections"`
					MaxPendingRequests int    `json:"max_pending_requests"`
					MaxRequests        int    `json:"max_requests"`
				} `json:"thresholds"`
			} `json:"circuit_breakers"`
			LoadAssignment struct {
				Endpoints []struct {
					LBEndpoints []struct {
						Endpoint struct {
							Address struct {
								Pipe *struct {
									Path string `json:"path"`
								} `json:"pipe"`
							} `json:"address"`
						} `json:"endpoint"`
					} `json:"lb_endpoints"`
				} `json:"endpoints"`
			} `json:"load_assignment"`
		} `json:"clusters"`
	} `json:"static_resources"`
	Admin struct {
		Address struct {
			Pipe          *struct{} `json:"pipe"`
			SocketAddress *struct{} `json:"socket_address"`
		} `json:"address"`
	} `json:"admin"`
}

// The numbers the Envoy config has to carry. The credentialed cluster's
// breaker is what a fleet of open watches fills; Envoy's default per priority
// is 1024 connections and 1024 requests, and a thousand watched clusters sat
// at it. The health cluster's is a kubelet's probes many times over and no
// more, so that nothing arriving on the health listener can hold the socket.
const (
	envoyRuntimeMaxConnections     = 4096
	envoyRuntimeMaxPendingRequests = 1024
	envoyRuntimeMaxRequests        = 4096
	envoyHealthThreshold           = 64
	envoyLoopbackAddress           = "127.0.0.1"
)

// TestTheEnvoyConfigKeepsTheProbeOffTheWatchBreaker reads the config the
// image bakes, since the operator renders none of it and `go test` would
// otherwise pass with a probe pointed at a port Envoy does not open: the
// health listener's port is the constant the probe is declared on, its one
// route is /healthz to a cluster of its own on the broker's socket with its
// own small breaker, the credentialed cluster declares the raised breaker on
// both priorities, every listener binds loopback for start-services.sh to
// rebind, and admin stays on its unix socket.
func TestTheEnvoyConfigKeepsTheProbeOffTheWatchBreaker(t *testing.T) {
	path := filepath.Join("..", "..", "..", "deploy", "shared", "envoy-credential-proxy.yaml")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading %s: %v", path, err)
	}
	var config envoyCredentialProxyConfig
	if err := yaml.Unmarshal(data, &config); err != nil {
		t.Fatalf("parsing %s: %v", path, err)
	}

	listeners := map[string]int32{}
	for _, listener := range config.StaticResources.Listeners {
		if listener.Address.SocketAddress == nil {
			t.Fatalf("listener %s is not a socket listener", listener.Name)
		}
		if listener.Address.SocketAddress.Address != envoyLoopbackAddress {
			t.Fatalf("listener %s binds %s in the image; start-services.sh rebinds %s to the address the operator passes and nothing else, so a listener baked on any other address stays where it is in every Pod, the sidecar arrangement's loopback-only one included", listener.Name, listener.Address.SocketAddress.Address, envoyLoopbackAddress)
		}
		listeners[listener.Name] = listener.Address.SocketAddress.PortValue
	}
	if got := listeners["credential_proxy"]; got != credentialProxyPort {
		t.Fatalf("the credentialed listener is on %d; the operator declares %d", got, credentialProxyPort)
	}
	if got := listeners["credential_health"]; got != credentialProxyHealthPort {
		t.Fatalf("the health listener is on %d; the readinessProbe is declared on %d", got, credentialProxyHealthPort)
	}
	if listeners["credential_health"] == listeners["credential_proxy"] || listeners["credential_health"] == credentialProxyMetricsPort {
		t.Fatalf("the health listener shares a port with another broker listener: %v", listeners)
	}

	var healthRoutes, proxyHealthRoutes, proxyCatchAllRoutes int
	for _, listener := range config.StaticResources.Listeners {
		for _, chain := range listener.FilterChains {
			for _, filter := range chain.Filters {
				for _, host := range filter.TypedConfig.RouteConfig.VirtualHosts {
					for i, route := range host.Routes {
						switch listener.Name {
						case "credential_health":
							healthRoutes++
							if route.Match.Path != "/healthz" || route.Match.Prefix != "" || route.Route.Cluster != "credential_health" {
								t.Fatalf("the health listener routes %#v; want exactly /healthz to credential_health, so that nothing credentialed is reachable on the probe's port", route)
							}
						case "credential_proxy":
							if route.Match.Path == "/healthz" {
								if i != 0 || route.Route.Cluster != "credential_health" {
									t.Fatalf("credential_proxy /healthz route (%d) = %#v; want index 0 to credential_health so watches never starve peer probes", i, route)
								}
								proxyHealthRoutes++
							} else if route.Match.Prefix == "/" {
								if route.Route.Cluster != "credential_runtime" {
									t.Fatalf("credential_proxy catch-all route = %#v; want credential_runtime", route)
								}
								proxyCatchAllRoutes++
							}
						}
					}
				}
			}
		}
	}
	if healthRoutes != 1 {
		t.Fatalf("the health listener has %d routes; want one, /healthz", healthRoutes)
	}
	if proxyHealthRoutes != 1 || proxyCatchAllRoutes != 1 {
		t.Fatalf("credential_proxy listener has healthRoutes=%d catchAll=%d; want 1 and 1", proxyHealthRoutes, proxyCatchAllRoutes)
	}

	sockets := map[string]string{}
	for _, cluster := range config.StaticResources.Clusters {
		want := [3]int{envoyRuntimeMaxConnections, envoyRuntimeMaxPendingRequests, envoyRuntimeMaxRequests}
		if cluster.Name == "credential_health" {
			want = [3]int{envoyHealthThreshold, envoyHealthThreshold, envoyHealthThreshold}
		}
		priorities := map[string]bool{}
		for _, threshold := range cluster.CircuitBreakers.Thresholds {
			priorities[threshold.Priority] = true
			got := [3]int{threshold.MaxConnections, threshold.MaxPendingRequests, threshold.MaxRequests}
			if got != want {
				t.Fatalf("cluster %s priority %s has connections/pending/requests %v; want %v", cluster.Name, threshold.Priority, got, want)
			}
		}
		if !priorities["DEFAULT"] || !priorities["HIGH"] {
			t.Fatalf("cluster %s declares breakers for %v; both DEFAULT and HIGH must be declared or one inherits Envoy's 1024", cluster.Name, priorities)
		}
		for _, endpoint := range cluster.LoadAssignment.Endpoints {
			for _, lb := range endpoint.LBEndpoints {
				if lb.Endpoint.Address.Pipe == nil {
					t.Fatalf("cluster %s has an endpoint that is not the broker's unix socket: %#v", cluster.Name, lb.Endpoint.Address)
				}
				sockets[cluster.Name] = lb.Endpoint.Address.Pipe.Path
			}
		}
	}
	if sockets["credential_runtime"] == "" || sockets["credential_health"] != sockets["credential_runtime"] {
		t.Fatalf("the health cluster reaches %q and the credentialed cluster %q; ready has to mean the same broker answers", sockets["credential_health"], sockets["credential_runtime"])
	}
	if config.Admin.Address.Pipe == nil || config.Admin.Address.SocketAddress != nil {
		t.Fatalf("Envoy's admin interface is not on a unix socket alone: %#v", config.Admin.Address)
	}
}

// TestTheSessionCallerIsNamedOnTheFlagOnThePlatformRoute: on the platform
// route, the session pod becomes a broker caller when the operator carries
// A2A_SESSION_CLUSTER_VIEW=true, and not otherwise. (On the session route the
// view is on by default: TestTheSessionRouteRendersTheServerHalfOfTheViewWithNoFlag.)
func TestTheSessionCallerIsNamedOnTheFlagOnThePlatformRoute(t *testing.T) {
	agent := brokerPodAgent()
	// Chat off: with Google Chat enabled the A2A gateway is a caller too
	// (a2aChatArmed), and this test is about the session flag alone.
	if agent.Spec.Integration != nil {
		agent.Spec.Integration.GoogleChat = nil
	}
	sessionCaller := "system:serviceaccount:test-ns:test-agent-a2a-session"

	t.Setenv(a2aSessionClusterViewEnvVar, "")
	if strings.Contains(allowedBrokerCallers(agent, allBrokerCallersOwned), sessionCaller) {
		t.Fatal("the session ServiceAccount is a broker caller with the flag unset")
	}
	off := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec.Containers[0]
	if _, found := brokerEnvValue(off.Env, "CREDENTIAL_PROXY_SESSION_AUDIENCE"); found {
		t.Fatal("the session audience is rendered with the flag unset")
	}
	if _, found := brokerEnvValue(off.Env, "CREDENTIAL_PROXY_SESSION_CALLERS"); found {
		t.Fatal("the session callers are rendered with the flag unset")
	}

	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	want := "system:serviceaccount:test-ns:test-agent-gateway-agent,system:serviceaccount:test-ns:test-agent-shell,system:serviceaccount:test-ns:test-agent-a2a-gateway," + sessionCaller + ",system:serviceaccount:test-ns:test-agent-a2a-mcp"
	if got := allowedBrokerCallers(agent, allBrokerCallersOwned); got != want {
		t.Fatalf("callers = %q, want %q", got, want)
	}
	on := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec.Containers[0]
	if v, _ := brokerEnvValue(on.Env, "CREDENTIAL_PROXY_SESSION_AUDIENCE"); v != credentialProxySessionAudience {
		t.Fatalf("CREDENTIAL_PROXY_SESSION_AUDIENCE = %q, want %q", v, credentialProxySessionAudience)
	}
	// The binding: the broker refuses the session ServiceAccount any other
	// audience, and the session audience to any other caller.
	if v, _ := brokerEnvValue(on.Env, "CREDENTIAL_PROXY_SESSION_CALLERS"); v != sessionCaller {
		t.Fatalf("CREDENTIAL_PROXY_SESSION_CALLERS = %q, want %q", v, sessionCaller)
	}
	if credentialProxySessionAudience == credentialProxyAudience || credentialProxySessionAudience == credentialProxyChatAudience {
		t.Fatal("the session audience collides with another; the broker would refuse to confer the role")
	}
}

// TestSessionClusterViewArmsOnThePlatformRouteOnlyOnTheLiteralTrue: on the
// platform route no other spelling of the flag enables the view.
func TestSessionClusterViewArmsOnThePlatformRouteOnlyOnTheLiteralTrue(t *testing.T) {
	for _, v := range []string{"", "false", "TRUE", "1"} {
		t.Setenv(a2aSessionClusterViewEnvVar, v)
		if a2aSessionClusterViewEnabled(brokerPodAgent()) {
			t.Errorf("value %q enabled the view on the platform route; only the literal true may", v)
		}
	}
}

// TestTheSessionRouteRendersTheServerHalfOfTheViewWithNoFlag: on the session
// route with the flag unset (#6987), the servers a session pod's view reaches
// admit it as they do under the flag: the broker names the session caller
// and binds its audience, kube-proxy binds the same audience, and both
// NetworkPolicies admit the session pods. With "false" none of it renders.
func TestTheSessionRouteRendersTheServerHalfOfTheViewWithNoFlag(t *testing.T) {
	agent := brokerPodAgent()
	if agent.Spec.Integration != nil {
		agent.Spec.Integration.GoogleChat = nil
	}
	if agent.Spec.Harness.Tuning == nil {
		agent.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{}
	}
	agent.Spec.Harness.Tuning.DefaultRoute = ptr.To(agentv1alpha1.DefaultRouteSession)
	agent.Status.EffectiveSessionCap = ptr.To(4)
	sessionCaller := "system:serviceaccount:test-ns:test-agent-a2a-session"
	admits := func(policy *networkingv1.NetworkPolicy) bool {
		for _, rule := range policy.Spec.Ingress {
			for _, peer := range rule.From {
				if peer.PodSelector != nil && reflect.DeepEqual(peer.PodSelector.MatchLabels, a2aSessionPodSelector()) {
					return true
				}
			}
		}
		return false
	}
	kubeProxyEnv := func() []corev1.EnvVar {
		return buildKubeProxyDeployment(agent, "", true, "tls-hash").Spec.Template.Spec.Containers[0].Env
	}

	t.Setenv(a2aSessionClusterViewEnvVar, "")
	if !strings.Contains(allowedBrokerCallers(agent, allBrokerCallersOwned), sessionCaller) {
		t.Error("the session ServiceAccount is not a broker caller on the session route with no flag")
	}
	broker := buildCredentialProxyDeployment(agent, "policy-hash").Spec.Template.Spec.Containers[0]
	if v, _ := brokerEnvValue(broker.Env, "CREDENTIAL_PROXY_SESSION_AUDIENCE"); v != credentialProxySessionAudience {
		t.Errorf("broker CREDENTIAL_PROXY_SESSION_AUDIENCE = %q, want %q", v, credentialProxySessionAudience)
	}
	if v, _ := brokerEnvValue(kubeProxyEnv(), "CREDENTIAL_PROXY_SESSION_AUDIENCE"); v != credentialProxySessionAudience {
		t.Errorf("kube-proxy CREDENTIAL_PROXY_SESSION_AUDIENCE = %q, want %q", v, credentialProxySessionAudience)
	}
	if !admits(buildCredentialProxyNetworkPolicy(agent)) {
		t.Error("the broker's NetworkPolicy does not admit the session pods on the session route with no flag")
	}
	if !admits(buildKubeProxyNetworkPolicy(agent)) {
		t.Error("kube-proxy's NetworkPolicy does not admit the session pods on the session route with no flag")
	}

	t.Setenv(a2aSessionClusterViewEnvVar, "false")
	if strings.Contains(allowedBrokerCallers(agent, allBrokerCallersOwned), sessionCaller) {
		t.Error("the session ServiceAccount is a broker caller with the flag \"false\"")
	}
	if _, found := brokerEnvValue(kubeProxyEnv(), "CREDENTIAL_PROXY_SESSION_AUDIENCE"); found {
		t.Error("kube-proxy binds the session audience with the flag \"false\"")
	}
	if admits(buildCredentialProxyNetworkPolicy(agent)) || admits(buildKubeProxyNetworkPolicy(agent)) {
		t.Error("a NetworkPolicy admits the session pods with the flag \"false\"")
	}
}

// TestTheBrokerPinsTheDriftDetectorsOwnSubscription: the watcher relay refuses
// every Pub/Sub call but the subscription named here, so it has to be the one
// the detector itself resolves (cmd/drift-detector subscriptionPath): a bare
// name qualified with the harness project, a qualified name kept as it is, and
// no name meaning the detector's default.
func TestTheBrokerPinsTheDriftDetectorsOwnSubscription(t *testing.T) {
	for _, tc := range []struct {
		name, subscription, want string
	}{
		{"default", "", "projects/test-project/subscriptions/" + driftDetectorDefaultSubscription},
		{"bare", "my-sub", "projects/test-project/subscriptions/my-sub"},
		{"qualified", "projects/other-project/subscriptions/x-sub", "projects/other-project/subscriptions/x-sub"},
		{"by number", "projects/123456789/subscriptions/x-sub", "projects/123456789/subscriptions/x-sub"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true), Subscription: tc.subscription})
			if got := watcherPubsubSubscription(agent); got != tc.want {
				t.Errorf("watcherPubsubSubscription = %q, want %q", got, tc.want)
			}
			if value, found := brokerEnvValue(buildCredentialProxyEnv(agent), watcherSubscriptionEnvVar); !found || value != tc.want {
				t.Errorf("broker %s = %q (present=%v), want %q", watcherSubscriptionEnvVar, value, found, tc.want)
			}
		})
	}
	off := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(false)})
	if _, found := brokerEnvValue(buildCredentialProxyEnv(off), watcherSubscriptionEnvVar); found {
		t.Errorf("with the detector off the broker must name no subscription, so every Pub/Sub call is refused")
	}
}

// TestAnOverrideNamingAnOperatorServiceAccountWritesNoServiceAccount pins that
// the controller refuses the collision before step 3, with no webhook in
// front of it: no ServiceAccount of that name is written, and above all not
// with the broker's Workload Identity annotation, which would hand the gateway
// the broker's cloud identity.
func TestAnOverrideNamingAnOperatorServiceAccountWritesNoServiceAccount(t *testing.T) {
	agent := brokerPodAgent()
	if agent.Spec.Security == nil {
		agent.Spec.Security = &agentv1alpha1.SecuritySpec{}
	}
	agent.Spec.Security.ServiceAccountName = gatewayServiceAccountName(agent)
	agent.Spec.Security.ServiceAccountAnnotations = map[string]string{
		"iam.gke.io/gcp-service-account": "broker@p.iam.gserviceaccount.com",
	}
	if msg := ReservedServiceAccountOverride(agent); msg == "" {
		t.Fatal("the override is not recognised as a collision")
	}
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("a refusal is a Degraded status, not a reconcile error: %v", err)
	}
	sa := &corev1.ServiceAccount{}
	err := cl.Get(ctx, types.NamespacedName{Name: gatewayServiceAccountName(agent), Namespace: agent.Namespace}, sa)
	if err == nil {
		t.Fatalf("a ServiceAccount named %q was written, annotations %v", sa.Name, sa.Annotations)
	}
	if !errors.IsNotFound(err) {
		t.Fatalf("get: %v", err)
	}
}

// TestTheManagedEnvPinsTheManagementProjectExceptOnKind pins GKE_PROJECT_ID in
// the managed .env, which the agent's PVC .env cannot outrank, on a GKE
// harness; and leaves it out on kind, where the container env carries none.
func TestTheManagedEnvPinsTheManagementProjectExceptOnKind(t *testing.T) {
	for _, testCase := range []struct {
		name    string
		harness *agentv1alpha1.HarnessSpec
		want    string
	}{
		{"gke", &agentv1alpha1.HarnessSpec{ProjectID: "mgmt-project", Location: "us-east4", ClusterName: "mgmt"}, "GKE_PROJECT_ID=mgmt-project"},
		{"kind", &agentv1alpha1.HarnessSpec{ProjectID: "kind", Location: "kind", ClusterName: "kube-agents"}, ""},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
				Spec:       agentv1alpha1.PlatformAgentSpec{Harness: testCase.harness},
			}
			var pinned []string
			for _, line := range strings.Split(renderManagedEnv(agent), "\n") {
				if strings.HasPrefix(line, "GKE_PROJECT_ID=") {
					pinned = append(pinned, line)
				}
			}
			switch {
			case testCase.want == "" && len(pinned) != 0:
				t.Errorf("kind harness pins %v; the container env carries no project there", pinned)
			case testCase.want != "" && (len(pinned) != 1 || pinned[0] != testCase.want):
				t.Errorf("managed .env pins %v, want [%s]", pinned, testCase.want)
			}
		})
	}
}
