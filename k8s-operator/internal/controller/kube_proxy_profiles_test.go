package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"reflect"
	"slices"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// kubeProxyGateFixturePath is the environments the operator renders for
// kube-proxy, shared with the binary's startup test
// (kube-proxy/cmd/kube-proxy/operator_env_test.go). The two Go modules cannot
// import each other, so the file is what holds the withhold guard here and
// the binary's startup rules there to one answer.
const kubeProxyGateFixturePath = "../../../kube-proxy/testdata/operator_gate_env.json"

// The two outcomes a fixture case names.
const (
	kubeProxyFixtureStarts   = "starts"
	kubeProxyFixtureWithheld = "withheld"
)

// kubeProxyFixtureVariables are the variables a fixture case's environment
// holds: kube-proxy's own audience and callers, the session pair, and the
// gate's variables.
var kubeProxyFixtureVariables = append([]string{
	"CREDENTIAL_PROXY_AUDIENCE",
	"CREDENTIAL_PROXY_ALLOWED_CALLERS",
	"CREDENTIAL_PROXY_SESSION_AUDIENCE",
	"CREDENTIAL_PROXY_SESSION_CALLERS",
}, kubeProxyGateEnvVars...)

type kubeProxyGateFixtureCase struct {
	Name       string `json:"name"`
	Outcome    string `json:"outcome"`
	Identities []struct {
		ServiceAccount string `json:"serviceAccount"`
		Profile        string `json:"profile"`
		Tier           string `json:"tier"`
	} `json:"identities"`
	// SessionView is whether the session pods' cluster view is on, which
	// decides whether kube-proxy renders the session audience and callers.
	SessionView bool   `json:"sessionView"`
	SigningKey  string `json:"signingKey"`
	// MaxLifetime is the lifetime variable's value; nil renders none.
	MaxLifetime *string `json:"maxLifetime"`
	// Pinned is a kube-proxy in rollout fallback, which renders the map's
	// hash (profileIdentitiesRollout).
	Pinned bool              `json:"pinned"`
	Env    map[string]string `json:"env"`
}

// config is the profile configuration the case is rendered from.
func (c kubeProxyGateFixtureCase) config() credentialProxyProfileConfig {
	cfg := credentialProxyProfileConfig{TaskSigningPublic: c.SigningKey, Rollout: map[string]bool{proxyNameKubeProxy: c.Pinned}}
	for _, id := range c.Identities {
		cfg.Identities = append(cfg.Identities, credentialProxyProfileIdentity{ServiceAccount: id.ServiceAccount, Profile: id.Profile, Tier: id.Tier})
	}
	if c.MaxLifetime != nil {
		cfg.MaxLifetime = corev1.EnvVar{Name: credentialProxyTaskCredentialMaxLifetimeEnvVar, Value: *c.MaxLifetime}
	}
	return cfg
}

func kubeProxyGateFixture(t *testing.T) []kubeProxyGateFixtureCase {
	t.Helper()
	raw, err := os.ReadFile(kubeProxyGateFixturePath)
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []kubeProxyGateFixtureCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("%s: %v", kubeProxyGateFixturePath, err)
	}
	return fixture.Cases
}

// kubeProxyFixtureEnv is the fixture's variables as a rendered kube-proxy
// container carries them, absent ones left out.
func kubeProxyFixtureEnv(env []corev1.EnvVar) map[string]string {
	out := map[string]string{}
	for _, e := range env {
		if slices.Contains(kubeProxyFixtureVariables, e.Name) {
			out[e.Name] = e.Value
		}
	}
	return out
}

// profileFenceObject is the profile namespace's fence as reconcileProfileFence
// applies it, which kube-proxy's profile peer and profile-namespace objects
// wait for.
func profileFenceObject(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	return buildProfileNetworkPolicy(agent, nil)
}

// kubeProxyProfileTestConfig is a profile configuration as
// credentialProxyProfileConfigFor returns one: two workers of test-ns's profile
// namespace, a real task-signing public key and the install's lifetime ceiling.
func kubeProxyProfileTestConfig(t *testing.T, agent *agentv1alpha1.PlatformAgent) credentialProxyProfileConfig {
	t.Helper()
	key, _, err := generateA2ATaskSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	cfg := profileBrokerConfig()
	cfg.TaskSigningPublic = key.Public
	cfg.MaxLifetime = a2aTaskCredentialMaxLifetimeEnv(agent)
	return cfg
}

func kubeProxyContainerEnv(t *testing.T, agent *agentv1alpha1.PlatformAgent, gate credentialProxyProfileConfig) []corev1.EnvVar {
	t.Helper()
	return buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", gate).Spec.Template.Spec.Containers[0].Env
}

func mustJSON(t *testing.T, obj any) string {
	t.Helper()
	raw, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// An install without a profile identity renders kube-proxy's Deployment and
// NetworkPolicy byte for byte as before: no gate variable, no profile peer.
func TestKubeProxyRendersNothingForProfilesWithoutAnIdentity(t *testing.T) {
	for _, sessionView := range []string{"true", "false"} {
		t.Setenv(a2aSessionClusterViewEnvVar, sessionView)
		agent := a2aTestAgent()
		keyOnly := kubeProxyProfileTestConfig(t, agent)
		keyOnly.Identities = nil
		for name, c := range map[string]credentialProxyProfileConfig{"zero value": {}, "a key and a lifetime with no identity": keyOnly} {
			gate, problem := kubeProxyProfileGate(agent, c)
			if problem != "" || gate.enabled() {
				t.Fatalf("%s: gate %+v, problem %q", name, gate, problem)
			}
			if got, want := mustJSON(t, buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", gate)), mustJSON(t, buildKubeProxyDeployment(agent, "", true, "tls-hash")); got != want {
				t.Errorf("%s (session view %s): the Deployment differs from an install without profiles", name, sessionView)
			}
			if got, want := mustJSON(t, withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, gate.enabled())), mustJSON(t, buildKubeProxyNetworkPolicy(agent)); got != want {
				t.Errorf("%s (session view %s): the NetworkPolicy differs from an install without profiles", name, sessionView)
			}
		}
		for _, env := range buildKubeProxyDeployment(agent, "", true, "tls-hash").Spec.Template.Spec.Containers[0].Env {
			if slices.Contains(kubeProxyGateEnvVars, env.Name) {
				t.Errorf("kube-proxy renders %s with no profile identity", env.Name)
			}
		}
	}
}

// With a profile identity kube-proxy gets the gate's variables with the
// broker's values, once each, and nothing else of its environment changes. The
// workers go on neither of kube-proxy's own caller lists: the binary admits
// them for the profile audience from the map's keys, and refuses to start on a
// caller admitted twice.
func TestKubeProxyGateEnvIsTheBrokers(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	cfg := kubeProxyProfileTestConfig(t, agent)
	gate, problem := kubeProxyProfileGate(agent, cfg)
	if problem != "" || !reflect.DeepEqual(gate, cfg) {
		t.Fatalf("gate %+v (problem %q), want the broker's configuration unchanged", gate, problem)
	}
	// Both in rollout fallback, so each renders the map's hash too.
	gate.Rollout = map[string]bool{proxyNameKubeProxy: true, proxyNameCredentialProxy: true}
	proxyEnv := kubeProxyContainerEnv(t, agent, gate)
	brokerEnv := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, gate)
	for _, name := range kubeProxyGateEnvVars {
		// Listed for carrying an older Deployment's gate, no longer rendered.
		if name == credentialProxyProfileIdentitiesEnvVar {
			if _, ok := brokerEnvValue(proxyEnv, name); ok {
				t.Errorf("kube-proxy renders %s: the map is the Secret's", name)
			}
			continue
		}
		want, ok := brokerEnvValue(brokerEnv, name)
		if !ok || want == "" {
			t.Fatalf("the broker renders no %s", name)
		}
		if got, _ := brokerEnvValue(proxyEnv, name); got != want {
			t.Errorf("kube-proxy's %s = %q, the broker's is %q", name, got, want)
		}
		if n := brokerEnvCount(proxyEnv, name); n != 1 {
			t.Errorf("kube-proxy renders %s %d times, want 1", name, n)
		}
	}
	rest := slices.DeleteFunc(slices.Clone(proxyEnv), func(e corev1.EnvVar) bool { return slices.Contains(kubeProxyGateEnvVars, e.Name) })
	if !reflect.DeepEqual(rest, kubeProxyContainerEnv(t, agent, credentialProxyProfileConfig{})) {
		t.Error("the gate changed kube-proxy's environment beyond its own variables")
	}
	for _, list := range []string{"CREDENTIAL_PROXY_ALLOWED_CALLERS", "CREDENTIAL_PROXY_SESSION_CALLERS"} {
		value, ok := brokerEnvValue(proxyEnv, list)
		if !ok {
			t.Fatalf("kube-proxy renders no %s", list)
		}
		for _, caller := range strings.Split(value, ",") {
			if slices.Contains(cfg.callers(), caller) {
				t.Errorf("%s names the worker %q, which the binary refuses to start on", list, caller)
			}
		}
	}
}

// The binary refuses to start when the profile audience is one it already
// accepts.
func TestTheProfileAudienceIsNotOneOfKubeProxysOwn(t *testing.T) {
	if credentialProxyProfileAudience == credentialProxyAudience || credentialProxyProfileAudience == credentialProxySessionAudience {
		t.Errorf("the profile audience %q is kube-proxy's own or its session audience", credentialProxyProfileAudience)
	}
}

// The pod template is a function of the key and the lifetime, and of the
// identities only in rollout fallback: the same set in another order renders
// the same template, so a reconcile doesn't roll kube-proxy; a changed key or
// lifetime renders another, so the Deployment rolls onto it; and a changed
// identity renders another only through the map's hash, in rollout fallback. The variables are plain environment, with no hash
// annotation between them and the template.
func TestKubeProxyRollsOnAGateChangeAndOnNothingElse(t *testing.T) {
	agent := a2aTestAgent()
	cfg := kubeProxyProfileTestConfig(t, agent)
	template := func(c credentialProxyProfileConfig) string {
		gate, problem := kubeProxyProfileGate(agent, c)
		if problem != "" {
			t.Fatalf("gate withheld: %s", problem)
		}
		return mustJSON(t, buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", gate).Spec.Template)
	}
	base := template(cfg)
	reordered := cfg
	reordered.Identities = slices.Clone(cfg.Identities)
	slices.Reverse(reordered.Identities)
	if template(cfg) != base || template(reordered) != base {
		t.Error("the pod template changes between renders of one identity set")
	}

	added := cfg
	added.Identities = append(slices.Clone(cfg.Identities), credentialProxyProfileIdentity{
		ServiceAccount: "system:serviceaccount:test-ns-profiles:agentprofile-fixer-read", Profile: "fixer", Tier: "read"})
	rotated := kubeProxyProfileTestConfig(t, agent)
	shorter := cfg
	shorter.MaxLifetime.Value = "1h0m0s"
	for name, c := range map[string]credentialProxyProfileConfig{"a rotated key": rotated, "a lowered lifetime": shorter} {
		if template(c) == base {
			t.Errorf("%s leaves the pod template unchanged, so kube-proxy would not roll onto it", name)
		}
	}
	// An identity is the mounted map's, which each replica re-reads: it
	// rolls kube-proxy only in rollout fallback, through the map's hash.
	if template(added) != base {
		t.Error("an added identity changes the pod template of a kube-proxy the operator confirms from its replicas, so a binding rolls it")
	}
	pinnedBase, pinnedAdded := cfg, added
	pinnedBase.Rollout = map[string]bool{proxyNameKubeProxy: true}
	pinnedAdded.Rollout = pinnedBase.Rollout
	if template(pinnedAdded) == template(pinnedBase) {
		t.Error("in rollout fallback, an added identity leaves the pod template unchanged, so kube-proxy would not roll onto it")
	}
	for _, env := range kubeProxyContainerEnv(t, agent, cfg) {
		if slices.Contains(kubeProxyGateEnvVars, env.Name) && env.ValueFrom != nil {
			t.Errorf("%s is read from %+v, which changes without a roll", env.Name, env.ValueFrom)
		}
	}
}

// A withheld gate is said on the PlatformAgent, once per pass.
func TestAWithheldKubeProxyGateWritesAWarningEvent(t *testing.T) {
	agent := a2aTestAgent()
	recorder := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{Recorder: recorder}
	cfg := kubeProxyProfileTestConfig(t, agent)
	if gate := r.kubeProxyProfileGateFor(context.Background(), agent, cfg); !gate.enabled() || len(recorder.Events) != 0 {
		t.Fatalf("a startable configuration: gate %+v, %d events", gate, len(recorder.Events))
	}
	cfg.MaxLifetime.Value = "169h"
	if gate := r.kubeProxyProfileGateFor(context.Background(), agent, cfg); gate.enabled() {
		t.Fatalf("gate rendered on a lifetime the binary refuses: %+v", gate)
	}
	select {
	case event := <-recorder.Events:
		if !strings.Contains(event, corev1.EventTypeWarning) || !strings.Contains(event, reasonKubeProxyProfileGateWithheld) {
			t.Errorf("event %q, want a Warning with reason %s", event, reasonKubeProxyProfileGateWithheld)
		}
	default:
		t.Error("a withheld gate wrote no Event")
	}
}

// The pod-read pair in the profile namespace is kube-proxy's own in the
// agent's namespace, moved: `get` on pods, bound to the ServiceAccount
// kube-proxy runs as, marked with the agent's labels.
func TestKubeProxyProfilePodReadIsGetOnPodsInTheProfileNamespace(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: "custom-sa"}
	role := buildKubeProxyProfilePodReadRole(agent)
	want := []rbacv1.PolicyRule{{APIGroups: []string{""}, Resources: []string{"pods"}, Verbs: []string{"get"}}}
	if !reflect.DeepEqual(role.Rules, want) {
		t.Errorf("the Role grants %+v, want %+v", role.Rules, want)
	}
	binding := buildKubeProxyProfilePodReadRoleBinding(agent)
	for _, obj := range []client.Object{role, binding} {
		if obj.GetNamespace() != profileNamespaceName(agent) || obj.GetName() != kubeProxyPodReadName(agent) {
			t.Errorf("%T rendered as %s/%s", obj, obj.GetNamespace(), obj.GetName())
		}
		if !agentLabelsMarkComponent(obj, agent, kubeProxyProfilePodReadComponent) {
			t.Errorf("%T lacks the agent's labels: %v", obj, obj.GetLabels())
		}
		if len(obj.GetOwnerReferences()) != 0 {
			t.Errorf("%T carries an owner reference across namespaces", obj)
		}
	}
	if binding.RoleRef.Kind != "Role" || binding.RoleRef.Name != role.Name {
		t.Errorf("the binding refers to %+v, want Role %s", binding.RoleRef, role.Name)
	}
	dep := buildKubeProxyDeployment(agent, "", true, "")
	wantSubject := []rbacv1.Subject{{Kind: "ServiceAccount", Name: dep.Spec.Template.Spec.ServiceAccountName, Namespace: agent.Namespace}}
	if !reflect.DeepEqual(binding.Subjects, wantSubject) || binding.Subjects[0].Name != "custom-sa" {
		t.Errorf("the binding's subjects are %+v, want only kube-proxy's ServiceAccount %+v", binding.Subjects, wantSubject)
	}
}

func kubeProxyProfileNamespaceObjects(agent *agentv1alpha1.PlatformAgent) map[string]client.Object {
	return map[string]client.Object{
		kubeProxyPodReadName(agent) + " Role":        &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: kubeProxyPodReadName(agent)}},
		kubeProxyPodReadName(agent) + " RoleBinding": &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: kubeProxyPodReadName(agent)}},
		kubeProxyCABundleName(agent) + " ConfigMap":  &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: kubeProxyCABundleName(agent)}},
	}
}

// Deleting the PlatformAgent removes kube-proxy's objects in the profile
// namespace, which nothing owns; ones under those names without this agent's
// labels are someone else's, and stay.
func TestHandleDeletionRemovesKubeProxysProfileNamespaceObjects(t *testing.T) {
	for _, own := range []bool{true, false} {
		scheme := setupScheme()
		agent := a2aTestAgent()
		agent.Finalizers = []string{platformAgentFinalizer}
		now := metav1.Now()
		agent.DeletionTimestamp = &now
		seeded := []client.Object{
			buildKubeProxyProfilePodReadRole(agent),
			buildKubeProxyProfilePodReadRoleBinding(agent),
			buildKubeProxyProfileCABundle(agent, map[string]string{"ca.crt": "pem"}),
		}
		if !own {
			for _, obj := range seeded {
				obj.SetLabels(map[string]string{labelInstance: "foreign-agent"})
			}
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).
			WithObjects(append([]client.Object{agent.DeepCopy()}, seeded...)...).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		ctx := context.Background()
		current := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name}, current); err != nil {
			t.Fatal(err)
		}
		if _, err := r.handleDeletion(ctx, current); err != nil {
			t.Fatalf("handleDeletion (own=%v): %v", own, err)
		}
		for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
			err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj)
			switch {
			case own && !apierrors.IsNotFound(err):
				t.Errorf("this agent's %s survived deletion: %v", name, err)
			case !own && err != nil:
				t.Errorf("a foreign %s was deleted: %v", name, err)
			}
		}
	}
}

// profileWorkerPodsForKubeProxy is the worker pod as the warm pool and the
// Job template render it, with image volumes on and off, each passed through
// withProfileWorkerKubeProxy the way reconcileProfilePools and the
// dispatcher's Job templates pass it.
func profileWorkerPodsForKubeProxy(t *testing.T, agent *agentv1alpha1.PlatformAgent, routed bool) map[string]corev1.PodSpec {
	t.Helper()
	key, _, err := generateA2ATaskSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pods := map[string]corev1.PodSpec{}
	for _, imageVolumes := range []bool{true, false} {
		suffix := " (image volumes " + map[bool]string{true: "on", false: "off"}[imageVolumes] + ")"
		p := testAgentProfile(agent.Namespace, "auditor")
		pool := buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), imageVolumes).Spec.Template.Spec
		withProfileWorkerKubeProxy(&pool, agent, routed)
		pods["warm pool"+suffix] = pool
		templates := map[string]profileJobTemplates{p.Name: {"job": buildProfileJobTemplateAt(agent, &p, "read", imageVolumes, key.Public)}}
		withProfileJobTemplatesKubeProxy(templates, agent, map[bool]profileKubeProxyRoute{true: profileKubeProxyOn, false: profileKubeProxyOff}[routed], nil)
		pods["job template"+suffix] = templates[p.Name]["job"].Spec

		// The core-agent harness adds an init container and a read-only
		// persona mount to the same pod.
		core := testAgentProfile(agent.Namespace, "auditor", func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Type = coreAgentHarnessType })
		corePool := buildProfilePool(agent, &core, "read", agentProfileServiceAccountName(&core, "read"), imageVolumes).Spec.Template.Spec
		withProfileWorkerKubeProxy(&corePool, agent, routed)
		pods["core-agent warm pool"+suffix] = corePool
	}
	return pods
}

// Not routed, a worker pod is the builders' own: no KUBE_PROXY_* variable and
// no kube-proxy CA mount, and the profile namespace's fence opens no egress to
// kube-proxy, so a worker's kubectl goes to the broker as it did before the
// route existed. The builders themselves never render the route.
func TestProfileWorkersAreNotPointedAtKubeProxyUnlessRouted(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	const kubeProxyEnvPrefix = "KUBE_PROXY_"
	unrouted := profileWorkerPodsForKubeProxy(t, agent, false)
	for name, pod := range unrouted {
		containers := append(slices.Clone(pod.InitContainers), pod.Containers...)
		if len(containers) == 0 {
			t.Fatalf("%s renders no container", name)
		}
		for _, c := range containers {
			for _, env := range c.Env {
				if strings.HasPrefix(env.Name, kubeProxyEnvPrefix) || strings.Contains(env.Value, kubeProxyName(agent)) {
					t.Errorf("%s: container %s carries %s=%q without the route", name, c.Name, env.Name, env.Value)
				}
			}
			for _, m := range c.VolumeMounts {
				if m.Name == kubeProxyCAVolumeName || m.MountPath == kubeProxyCAMountPath {
					t.Errorf("%s: container %s mounts kube-proxy's CA without the route", name, c.Name)
				}
			}
		}
		for _, v := range pod.Volumes {
			if strings.Contains(mustJSON(t, v), kubeProxyCABundleName(agent)) {
				t.Errorf("%s mounts kube-proxy's CA bundle through volume %s", name, v.Name)
			}
		}
	}
	// And byte for byte what the builders render.
	p := testAgentProfile(agent.Namespace, "auditor")
	for _, imageVolumes := range []bool{true, false} {
		suffix := " (image volumes " + map[bool]string{true: "on", false: "off"}[imageVolumes] + ")"
		want := buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), imageVolumes).Spec.Template.Spec
		if got := unrouted["warm pool"+suffix]; mustJSON(t, got) != mustJSON(t, want) {
			t.Errorf("warm pool%s changed without the route", suffix)
		}
	}

	fence := buildProfileNetworkPolicy(agent, nil)
	if profileFenceOpensKubeProxy(fence, agent) {
		t.Errorf("the profile fence opens egress to kube-proxy as built: %+v", fence.Spec.Egress)
	}
	if got := withProfileKubeProxyEgress(buildProfileNetworkPolicy(agent, nil), agent, false); !reflect.DeepEqual(got, fence) {
		t.Errorf("the profile fence changed without the route: %+v", got.Spec.Egress)
	}
}

// The two ways a worker stays off kube-proxy, the rollback switch and a keep
// pass whose live object is unrouted, render the broker's URL and no
// KUBE_PROXY_URL on the worker container: the pair on which
// deploy/sandbox/session-kubectl.sh sends kubectl to the broker, whose
// /v1/exec applies the Config Connector node metadata rule
// (config_connector_metadata.kubectl_refusal and kubectl_redact_output).
func TestBothWaysOffTheKubeProxyRouteSendAWorkersKubectlToTheBroker(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	gate := profileBrokerConfig()
	ready := kubeProxyProfileState{gate: gate, read: true, fenced: true, objects: true, rolledOut: true}
	rolling := kubeProxyProfileState{gate: gate, read: true, fenced: true, objects: true}
	key, _, err := generateA2ATaskSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	for name, tc := range map[string]struct {
		switchValue string
		state       kubeProxyProfileState
		live        bool
	}{
		"the switch off, live routed":         {"false", ready, true},
		"the switch off, live unrouted":       {"false", ready, false},
		"keep, with the live object unrouted": {"", rolling, false},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(a2aProfileKubeProxyEnvVar, tc.switchValue)
			route := tc.state.route().workers
			if route.routed(tc.live) {
				t.Fatalf("route %v routes a worker whose live object is routed %v", route, tc.live)
			}
			p := testAgentProfile(agent.Namespace, "auditor")
			pool := buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), true).Spec.Template.Spec
			withProfileWorkerKubeProxy(&pool, agent, route.routed(tc.live))
			templates := map[string]profileJobTemplates{p.Name: {"job": buildProfileJobTemplateAt(agent, &p, "read", true, key.Public)}}
			withProfileJobTemplatesKubeProxy(templates, agent, route, map[string]bool{"job": tc.live})
			for what, spec := range map[string]corev1.PodSpec{"warm pool": pool, "job template": templates[p.Name]["job"].Spec} {
				var worker *corev1.Container
				for i := range spec.Containers {
					if spec.Containers[i].Name == profileWorkerContainer {
						worker = &spec.Containers[i]
					}
				}
				if worker == nil {
					t.Fatalf("%s renders no %s container", what, profileWorkerContainer)
				}
				broker := ""
				for _, env := range worker.Env {
					if env.Name == kubeProxyURLEnv {
						t.Errorf("%s: the worker carries %s=%q", what, env.Name, env.Value)
					}
					if env.Name == "CREDENTIAL_PROXY_URL" {
						broker = env.Value
					}
				}
				if broker != credentialProxyURL(agent) {
					t.Errorf("%s: the worker's CREDENTIAL_PROXY_URL is %q, want the broker's %q", what, broker, credentialProxyURL(agent))
				}
			}
		})
	}
}

// Routed, the worker container gets kube-proxy's URL, the CA file and the
// proxy's mode, and the CA copy in the profile namespace mounted read-only.
// The warm pool and the Job template get the same, nothing else about the pod
// changes, and the read-only mount stays off the per-task reset.
func TestRoutedProfileWorkersGetKubeProxy(t *testing.T) {
	agent := a2aTestAgent()
	wantEnv := []corev1.EnvVar{
		{Name: "KUBE_PROXY_URL", Value: "https://test-agent-kube-proxy.test-ns.svc.cluster.local:8443"},
		{Name: "KUBE_PROXY_CA_FILE", Value: "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt"},
		{Name: "KUBE_PROXY_MODE", Value: "read-only-dry-run"},
		// The worker's own memory limit for the wrapper's admission (#8100).
		{Name: "SANDBOX_MEMORY_LIMIT_BYTES", ValueFrom: &corev1.EnvVarSource{
			ResourceFieldRef: &corev1.ResourceFieldSelector{ContainerName: "worker", Resource: "limits.memory"},
		}},
	}
	wantMount := corev1.VolumeMount{Name: "kube-proxy-ca", MountPath: "/var/run/secrets/kubeagents/kube-proxy-ca", ReadOnly: true}
	wantVolume := corev1.Volume{Name: "kube-proxy-ca", VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
		LocalObjectReference: corev1.LocalObjectReference{Name: "test-agent-kube-proxy-ca-bundle"},
	}}}
	if wantEnv[0].Value != kubeProxyURL(agent) || wantEnv[2].Value != kubeProxyMode || wantVolume.ConfigMap.Name != kubeProxyCABundleName(agent) {
		t.Fatalf("this test's literals are not kube-proxy's: %s, %s, %s", kubeProxyURL(agent), kubeProxyMode, kubeProxyCABundleName(agent))
	}
	if copied := buildKubeProxyProfileCABundle(agent, nil); copied.Name != wantVolume.ConfigMap.Name || copied.Namespace != profileNamespaceName(agent) {
		t.Fatalf("the worker mounts ConfigMap %s, and the profile namespace's CA copy is %s/%s", wantVolume.ConfigMap.Name, copied.Namespace, copied.Name)
	}

	unrouted := profileWorkerPodsForKubeProxy(t, agent, false)
	routed := profileWorkerPodsForKubeProxy(t, agent, true)
	if len(routed) != len(unrouted) || len(routed) == 0 {
		t.Fatalf("%d routed pods and %d unrouted", len(routed), len(unrouted))
	}
	for name, pod := range routed {
		base := unrouted[name]
		if len(pod.Containers) != 1 || pod.Containers[0].Name != profileWorkerContainer {
			t.Fatalf("%s: containers %+v, want the worker alone", name, pod.Containers)
		}
		c, baseC := pod.Containers[0], base.Containers[0]

		// The task-signing key is generated per render, so the comparison
		// with the unrouted pod leaves that one value out.
		sameEnv := func(a, b []corev1.EnvVar) bool {
			strip := func(in []corev1.EnvVar) []corev1.EnvVar {
				out := slices.Clone(in)
				for i := range out {
					if out[i].Name == profileWorkerTaskSigningKeysEnvVar {
						out[i].Value = ""
					}
				}
				return out
			}
			return reflect.DeepEqual(strip(a), strip(b))
		}
		if len(c.Env) != len(baseC.Env)+len(wantEnv) || !sameEnv(c.Env[:len(baseC.Env)], baseC.Env) {
			t.Errorf("%s: the route changed the worker's other variables", name)
		} else if got := c.Env[len(baseC.Env):]; !reflect.DeepEqual(got, wantEnv) {
			t.Errorf("%s: kube-proxy variables %+v, want %+v", name, got, wantEnv)
		}
		if len(c.VolumeMounts) != len(baseC.VolumeMounts)+1 || !reflect.DeepEqual(c.VolumeMounts[:len(baseC.VolumeMounts)], baseC.VolumeMounts) {
			t.Errorf("%s: the route changed the worker's other mounts", name)
		} else if got := c.VolumeMounts[len(baseC.VolumeMounts)]; !reflect.DeepEqual(got, wantMount) {
			t.Errorf("%s: CA mount %+v, want %+v", name, got, wantMount)
		}
		if len(pod.Volumes) != len(base.Volumes)+1 || !reflect.DeepEqual(pod.Volumes[:len(base.Volumes)], base.Volumes) {
			t.Errorf("%s: the route changed the pod's other volumes", name)
		} else if got := pod.Volumes[len(base.Volumes)]; !reflect.DeepEqual(got, wantVolume) {
			t.Errorf("%s: CA volume %+v, want %+v", name, got, wantVolume)
		}

		// Nothing else: with the additions taken back off, the pod is the
		// unrouted one.
		rest := *pod.DeepCopy()
		rest.Containers[0].Env = rest.Containers[0].Env[:len(baseC.Env)]
		rest.Containers[0].VolumeMounts = rest.Containers[0].VolumeMounts[:len(baseC.VolumeMounts)]
		rest.Volumes = rest.Volumes[:len(base.Volumes)]
		restBase := *base.DeepCopy()
		for _, spec := range []*corev1.PodSpec{&rest, &restBase} {
			for i := range spec.Containers[0].Env {
				if spec.Containers[0].Env[i].Name == profileWorkerTaskSigningKeysEnvVar {
					spec.Containers[0].Env[i].Value = ""
				}
			}
		}
		if mustJSON(t, rest) != mustJSON(t, restBase) {
			t.Errorf("%s: the route changed more than the worker's variables, mount and volume", name)
		}

		// The reset list is the unrouted pod's, and is still every writable
		// emptyDir mount: the CA mount is read-only and no emptyDir.
		reset, baseReset := envOf(c)[profileWorkerResetPathsEnv], envOf(baseC)[profileWorkerResetPathsEnv]
		if reset == "" || reset != baseReset {
			t.Errorf("%s: reset paths %q, want the unrouted pod's %q", name, reset, baseReset)
		}
		if want := strings.Join(profileWorkerResetPaths(c.VolumeMounts, pod.Volumes), ":"); reset != want {
			t.Errorf("%s: reset paths %q, and the routed pod's writable emptyDir mounts are %q", name, reset, want)
		}
		if strings.Contains(reset, kubeProxyCAMountPath) {
			t.Errorf("%s: the reset paths %q name kube-proxy's CA mount", name, reset)
		}
		// The ephemeral-storage request counts emptyDirs alone.
		if got, want := c.Resources.Requests[corev1.ResourceEphemeralStorage], baseC.Resources.Requests[corev1.ResourceEphemeralStorage]; got.Cmp(want) != 0 {
			t.Errorf("%s: ephemeral-storage request %s, want the unrouted pod's %s", name, got.String(), want.String())
		}
		// An init container reaches no cluster.
		for _, init := range pod.InitContainers {
			for _, env := range init.Env {
				if strings.HasPrefix(env.Name, "KUBE_PROXY_") {
					t.Errorf("%s: init container %s carries %s", name, init.Name, env.Name)
				}
			}
			for _, m := range init.VolumeMounts {
				if m.Name == kubeProxyCAVolumeName {
					t.Errorf("%s: init container %s mounts kube-proxy's CA", name, init.Name)
				}
			}
		}
		// What the dispatcher's Job admission policy refuses in a template.
		for _, v := range pod.Volumes {
			if v.HostPath != nil || v.Secret != nil {
				t.Errorf("%s: volume %s is a hostPath or Secret volume, which the Job admission policy refuses", name, v.Name)
			}
		}
	}

	// The warm pool and the Job template agree on the route.
	for _, suffix := range []string{" (image volumes on)", " (image volumes off)"} {
		pool, job := routed["warm pool"+suffix], routed["job template"+suffix]
		poolEnv, jobEnv := envOf(pool.Containers[0]), envOf(job.Containers[0])
		for _, e := range wantEnv {
			if poolEnv[e.Name] != e.Value || jobEnv[e.Name] != e.Value {
				t.Errorf("%s: warm pool %q, Job template %q, want both %q", e.Name+suffix, poolEnv[e.Name], jobEnv[e.Name], e.Value)
			}
		}
		last := func(pod corev1.PodSpec) (corev1.VolumeMount, corev1.Volume) {
			mounts := pod.Containers[0].VolumeMounts
			return mounts[len(mounts)-1], pod.Volumes[len(pod.Volumes)-1]
		}
		poolMount, poolVolume := last(pool)
		jobMount, jobVolume := last(job)
		if !reflect.DeepEqual(poolMount, jobMount) || !reflect.DeepEqual(poolVolume, jobVolume) {
			t.Errorf("the warm pool and the Job template%s mount kube-proxy's CA differently", suffix)
		}
	}
}

// Routed, the profile fence gains one egress rule: kube-proxy's pods in the
// agent's namespace, on the proxy port, and the rules it had are untouched.
func TestRoutedProfileFenceOpensEgressToKubeProxy(t *testing.T) {
	agent := a2aTestAgent()
	base := buildProfileNetworkPolicy(agent, []string{"10.96.0.10"})
	np := withProfileKubeProxyEgress(buildProfileNetworkPolicy(agent, []string{"10.96.0.10"}), agent, true)
	if len(np.Spec.Egress) != len(base.Spec.Egress)+1 || !reflect.DeepEqual(np.Spec.Egress[:len(base.Spec.Egress)], base.Spec.Egress) {
		t.Fatalf("egress rules %+v, want the fence's own and one more", np.Spec.Egress)
	}
	rule := np.Spec.Egress[len(base.Spec.Egress)]
	if len(rule.Ports) != 1 || rule.Ports[0].Port.IntVal != 8443 || rule.Ports[0].Protocol == nil || *rule.Ports[0].Protocol != corev1.ProtocolTCP {
		t.Errorf("kube-proxy egress ports %+v, want TCP 8443 alone", rule.Ports)
	}
	if len(rule.To) != 1 || rule.To[0].IPBlock != nil || rule.To[0].NamespaceSelector == nil || rule.To[0].PodSelector == nil ||
		!reflect.DeepEqual(rule.To[0].NamespaceSelector.MatchLabels, map[string]string{"kubernetes.io/metadata.name": "test-ns"}) ||
		!reflect.DeepEqual(rule.To[0].PodSelector.MatchLabels, kubeProxySelector(agent)) {
		t.Errorf("kube-proxy egress peers %+v, want kube-proxy's pods in the agent's namespace", rule.To)
	}
	if dep := buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", credentialProxyProfileConfig{}); !reflect.DeepEqual(rule.To[0].PodSelector.MatchLabels, dep.Spec.Selector.MatchLabels) {
		t.Errorf("the egress peer %v is not kube-proxy's Deployment selector %v", rule.To[0].PodSelector.MatchLabels, dep.Spec.Selector.MatchLabels)
	}
	np.Spec.Egress = np.Spec.Egress[:len(base.Spec.Egress)]
	if !reflect.DeepEqual(np, base) {
		t.Error("the route changed the fence beyond its one egress rule")
	}
	if !profileFenceOpensKubeProxy(withProfileKubeProxyEgress(buildProfileNetworkPolicy(agent, nil), agent, true), agent) {
		t.Error("profileFenceOpensKubeProxy misses the rule withProfileKubeProxyEgress adds")
	}
}

// The pass's answer for workers is on, off or keep. Off is only for a state
// that is settled: the profile configuration was read and renders no gate (no
// profile identity, or a withheld gate). On needs the gate, the fence, the
// profile namespace's objects and a kube-proxy that has rolled out. Anything
// else, a kube-proxy mid-roll included, keeps what is applied. The switch
// turns the workers off and never the egress; it is on unset and for "true",
// and off for "false" and anything else, as A2A_SESSION_CLUSTER_VIEW reads
// an unrecognised value.
func TestTheKubeProxyRouteIsOnOffOrKeep(t *testing.T) {
	gate := profileBrokerConfig()
	ready := kubeProxyProfileState{gate: gate, read: true, fenced: true, objects: true, rolledOut: true}
	for name, tc := range map[string]struct {
		state kubeProxyProfileState
		want  profileKubeProxyRoute
	}{
		"everything settled":                       {ready, profileKubeProxyOn},
		"a withheld gate, or no profile identity":  {kubeProxyProfileState{read: true, fenced: true, objects: true, rolledOut: true}, profileKubeProxyOff},
		"an unreadable profile configuration":      {kubeProxyProfileState{gate: gate, fenced: true, objects: true, rolledOut: true}, profileKubeProxyKeep},
		"an unreadable configuration and no gate":  {kubeProxyProfileState{}, profileKubeProxyKeep},
		"a gate before the fence":                  {kubeProxyProfileState{gate: gate, read: true}, profileKubeProxyKeep},
		"the profile namespace's write failed":     {kubeProxyProfileState{gate: gate, read: true, fenced: true}, profileKubeProxyKeep},
		"kube-proxy still rolling out with a gate": {kubeProxyProfileState{gate: gate, read: true, fenced: true, objects: true}, profileKubeProxyKeep},
	} {
		if got := tc.state.admitsWorkers(); got != tc.want {
			t.Errorf("%s: admitsWorkers = %v, want %v", name, got, tc.want)
		}
		if got := tc.state.route(); got.workers != tc.want || got.egress != tc.want {
			t.Errorf("%s: route = %+v with the switch unset, want %v for both", name, got, tc.want)
		}
	}
	for value, on := range map[string]bool{"": true, "true": true, "false": false, "False": false, "0": false, "off": false, "yes": false} {
		t.Run("switch="+value, func(t *testing.T) {
			t.Setenv(a2aProfileKubeProxyEnvVar, value)
			if got := profileKubeProxySwitchOn(); got != on {
				t.Errorf("%s=%q: switch on = %v, want %v", a2aProfileKubeProxyEnvVar, value, got, on)
			}
			wantWorkers := profileKubeProxyOff
			if on {
				wantWorkers = profileKubeProxyOn
			}
			if got := ready.route(); got.workers != wantWorkers || got.egress != profileKubeProxyOn {
				t.Errorf("%s=%q on a settled pass: route %+v, want workers %v and the egress on", a2aProfileKubeProxyEnvVar, value, got, wantWorkers)
			}
			// The switch off is off for the workers whatever the pass found,
			// and leaves the egress to what kube-proxy admits.
			rolling := kubeProxyProfileState{gate: gate, read: true, fenced: true, objects: true}
			if got := rolling.route(); got.egress != profileKubeProxyKeep || (got.workers == profileKubeProxyKeep) != on {
				t.Errorf("%s=%q mid-rollout: route %+v", a2aProfileKubeProxyEnvVar, value, got)
			}
		})
	}
	for _, live := range []bool{true, false} {
		if profileKubeProxyKeep.routed(live) != live || !profileKubeProxyOn.routed(live) || profileKubeProxyOff.routed(live) {
			t.Errorf("with the live object routed %v: keep %v, on %v, off %v", live,
				profileKubeProxyKeep.routed(live), profileKubeProxyOn.routed(live), profileKubeProxyOff.routed(live))
		}
	}
}

// kube-proxy has rolled out when every replica runs the current template and
// that template carries the gate. It rolls on a gate change (and on a map
// change in rollout fallback), so a Deployment mid-roll is not rolled out.
func TestKubeProxyMidRolloutIsNotRolledOut(t *testing.T) {
	agent := a2aTestAgent()
	rolled := func(mutate func(*appsv1.Deployment)) *appsv1.Deployment {
		dep := buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", profileBrokerConfig())
		dep.Generation = 3
		want := *dep.Spec.Replicas
		dep.Status = appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: want, UpdatedReplicas: want, AvailableReplicas: want}
		if mutate != nil {
			mutate(dep)
		}
		return dep
	}
	if !kubeProxyDeploymentRolledOut(rolled(nil)) {
		t.Fatal("a Deployment with every replica updated and available is not rolled out")
	}
	for name, mutate := range map[string]func(*appsv1.Deployment){
		"a new generation not yet observed": func(d *appsv1.Deployment) { d.Generation++ },
		"one replica on the old template":   func(d *appsv1.Deployment) { d.Status.UpdatedReplicas-- },
		"one replica not available":         func(d *appsv1.Deployment) { d.Status.AvailableReplicas-- },
		"an old replica still terminating":  func(d *appsv1.Deployment) { d.Status.Replicas++ },
		"no status yet":                     func(d *appsv1.Deployment) { d.Status = appsv1.DeploymentStatus{} },
		"a template without the gate": func(d *appsv1.Deployment) {
			d.Spec.Template = buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", credentialProxyProfileConfig{}).Spec.Template
		},
	} {
		if kubeProxyDeploymentRolledOut(rolled(mutate)) {
			t.Errorf("%s: reported rolled out", name)
		}
	}
}

// kubeProxyTestRollout is what the Deployment controller faked by
// kubeProxyRolloutInterceptors reports of kube-proxy.
type kubeProxyTestRollout struct {
	done           bool
	generationLags bool
}

// kubeProxyRolloutInterceptors is the fake client's server-side apply with a
// Deployment controller for kube-proxy behind it: after each apply of
// kube-proxy's Deployment, its status says every replica runs the template
// while rollout.done, and nothing (a roll in progress) otherwise. With
// generationLags it says so of the generation before the applied one, as a
// Deployment's status does until its controller sees a new template.
func kubeProxyRolloutInterceptors(agent *agentv1alpha1.PlatformAgent, rollout *kubeProxyTestRollout) interceptor.Funcs {
	funcs := fakeServerSideApplyInterceptors()
	apply := funcs.Patch
	funcs.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if err := apply(ctx, c, obj, patch, opts...); err != nil {
			return err
		}
		if _, isDeployment := obj.(*appsv1.Deployment); !isDeployment || obj.GetName() != kubeProxyName(agent) || obj.GetNamespace() != agent.Namespace {
			return nil
		}
		live := &appsv1.Deployment{}
		if err := c.Get(ctx, client.ObjectKeyFromObject(obj), live); err != nil {
			return err
		}
		// Through the status subresource, both ways: the fake client gives a
		// Deployment one, so an Update leaves its status alone, and an apply
		// keeps the status the pass before wrote.
		live.Status = appsv1.DeploymentStatus{}
		if rollout.done {
			want := int32(1)
			if live.Spec.Replicas != nil {
				want = *live.Spec.Replicas
			}
			live.Status = appsv1.DeploymentStatus{ObservedGeneration: live.Generation, Replicas: want, UpdatedReplicas: want, AvailableReplicas: want}
			if rollout.generationLags {
				live.Status.ObservedGeneration--
			}
		}
		return c.Status().Update(ctx, live)
	}
	return funcs
}

// reconcileKubeProxy's answer through the whole step: on once kube-proxy has
// rolled out behind the fence, keep while it rolls or before the fence, and
// off with a withheld gate or no identity.
func TestReconcileKubeProxyAnswersOnKeepOrOff(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name      string
		fenced    bool
		rolledOut bool
		read      func(*testing.T, *agentv1alpha1.PlatformAgent) credentialProxyProfileRead
		want      profileKubeProxyRoute
	}{
		{name: "rolled out behind the fence", fenced: true, rolledOut: true, want: profileKubeProxyOn},
		{name: "kube-proxy mid-rollout", fenced: true, rolledOut: false, want: profileKubeProxyKeep},
		{name: "before the fence", fenced: false, rolledOut: true, want: profileKubeProxyKeep},
		{name: "a withheld gate", fenced: true, rolledOut: true, want: profileKubeProxyOff,
			read: func(t *testing.T, agent *agentv1alpha1.PlatformAgent) credentialProxyProfileRead {
				withheld := credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}
				withheld.config.MaxLifetime.Value = "169h"
				return withheld
			}},
		{name: "no profile identity", fenced: true, rolledOut: true, want: profileKubeProxyOff,
			read: func(*testing.T, *agentv1alpha1.PlatformAgent) credentialProxyProfileRead {
				return credentialProxyProfileRead{}
			}},
		{name: "an unreadable profile configuration", fenced: true, rolledOut: true, want: profileKubeProxyKeep,
			read: func(*testing.T, *agentv1alpha1.PlatformAgent) credentialProxyProfileRead {
				return credentialProxyProfileRead{err: errors.New("the profile configuration is unreadable")}
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.UID = "agent-uid"
			scheme := setupScheme()
			objs := []client.Object{agent, profileNamespaceObject(agent)}
			if tc.fenced {
				objs = append(objs, profileFenceObject(agent))
			}
			rollout := kubeProxyTestRollout{done: tc.rolledOut}
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
				WithInterceptorFuncs(kubeProxyRolloutInterceptors(agent, &rollout)).Build()
			// The operator's namespace, so the operator can read kube-proxy's
			// replicas: none run here, so none is behind the map.
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, OperatorNamespace: "kubeagents-system"}
			read := credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}
			if tc.read != nil {
				read = tc.read(t, agent)
			}
			// Twice: the answer of a settled install, not of its first pass.
			var state kubeProxyProfileState
			for range 2 {
				var err error
				if state, err = r.reconcileKubeProxy(ctx, agent, "", true, read); err != nil {
					t.Fatal(err)
				}
			}
			if got := state.route(); got.workers != tc.want || got.egress != tc.want {
				t.Errorf("reconcileKubeProxy returned %+v, route %+v; want %v for the workers and the egress", state, got, tc.want)
			}
		})
	}
}

// The route waits for kube-proxy's replicas as well as its rollout: rolled
// out behind the fence, a replica still reporting an older map keeps the
// route, and the route goes on once it reports the map the pass wrote.
func TestReconcileKubeProxyWaitsForItsReplicasToHoldTheMap(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	scheme := setupScheme()
	replica := confirmTestPod(agent, "kp-a", time.Now())
	rollout := kubeProxyTestRollout{done: true}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent), profileFenceObject(agent), replica).
		WithInterceptorFuncs(kubeProxyRolloutInterceptors(agent, &rollout)).Build()
	reports := "old"
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, OperatorNamespace: "kubeagents-system",
		proxyGeneration: func(context.Context, *corev1.Pod, int32, string) (proxyGenerationReading, error) {
			return proxyGenerationReading{Reports: true, Generation: reports}, nil
		}}
	read := credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}
	route := func() profileKubeProxyRoute {
		t.Helper()
		var state kubeProxyProfileState
		for range 2 {
			var err error
			if state, err = r.reconcileKubeProxy(ctx, agent, "", true, read); err != nil {
				t.Fatal(err)
			}
		}
		if state.route().workers != state.route().egress {
			t.Fatalf("route %+v: the workers and the egress disagree", state.route())
		}
		return state.route().workers
	}
	if got := route(); got != profileKubeProxyKeep {
		t.Errorf("a replica on an older map: route %v, want %v", got, profileKubeProxyKeep)
	}
	reports = profileIdentitiesSHA256(read.config)
	if got := route(); got != profileKubeProxyOn {
		t.Errorf("every replica on the map: route %v, want %v", got, profileKubeProxyOn)
	}
}

// The pass's reading rides its context to the pools, the Job templates and
// the fence; a context without one keeps.
func TestProfileKubeProxyRouteRidesTheContext(t *testing.T) {
	if got := profileKubeProxyRouteFrom(context.Background()); got.workers != profileKubeProxyKeep || got.egress != profileKubeProxyKeep {
		t.Errorf("a bare context: %+v, want keep for both", got)
	}
	want := profileKubeProxyReading{workers: profileKubeProxyOff, egress: profileKubeProxyOn}
	if got := profileKubeProxyRouteFrom(withProfileKubeProxyRoute(context.Background(), want)); got != want {
		t.Errorf("a context carrying %+v returned %+v", want, got)
	}
}

// kubeProxyRouteContext is a pass's context with one answer for the workers
// and the egress.
func kubeProxyRouteContext(route profileKubeProxyRoute) context.Context {
	return withProfileKubeProxyRoute(context.Background(), profileKubeProxyReading{workers: route, egress: route})
}

// The dispatcher's pass renders the context's reading into the warm pools and
// the Job templates the admission policy's params hold. On routes both and
// off unroutes both. Keep, which is every transient fault and a pass with no
// reading, leaves each as its applied object has it: routed stays routed and
// unrouted stays unrouted, so a fault rolls no pool and changes no template.
func TestTheDispatcherRendersThePassesKubeProxyRoute(t *testing.T) {
	agent := a2aTestAgent()
	r, c := jobTemplateTestReconciler(t, agent)
	profiles := []agentv1alpha1.AgentProfile{unattendedProfile(agent, "tse")}
	pns := profileNamespaceName(agent)
	routed := func(ctx context.Context) (pool, template bool) {
		t.Helper()
		if profileErr, err := r.reconcileA2ADispatcher(ctx, agent, profiles, true); err != nil || profileErr != nil {
			t.Fatalf("reconcileA2ADispatcher: %v / %v", err, profileErr)
		}
		var dep appsv1.Deployment
		if err := c.Get(context.Background(), types.NamespacedName{Namespace: pns, Name: profilePoolName("tse", agentv1alpha1.AgentProfileTierRead)}, &dep); err != nil {
			t.Fatalf("the warm pool: %v", err)
		}
		pool = profileWorkerPodRouted(&dep.Spec.Template.Spec)
		mounted := slices.ContainsFunc(dep.Spec.Template.Spec.Volumes, func(v corev1.Volume) bool {
			return v.ConfigMap != nil && v.ConfigMap.Name == kubeProxyCABundleName(agent)
		})
		if url, _ := brokerEnvValue(dep.Spec.Template.Spec.Containers[0].Env, "KUBE_PROXY_URL"); pool != mounted || (pool && url != kubeProxyURL(agent)) {
			t.Errorf("the warm pool: KUBE_PROXY_URL %q, mounts the CA copy %v", url, mounted)
		}
		for i, name := range []string{dispatchJobTemplatePrefix + "tse", dispatchJobTierTemplatePrefix + "tse.read"} {
			var param agentv1alpha1.DispatchJobTemplate
			if err := c.Get(context.Background(), types.NamespacedName{Namespace: pns, Name: name}, &param); err != nil {
				t.Fatalf("the policy's param %s: %v", name, err)
			}
			held, ok := dispatchJobParamTemplate(&param)
			if !ok {
				t.Fatalf("%s holds no template", name)
			}
			got := profileWorkerPodRouted(&held.Spec)
			if i > 0 && got != template {
				t.Errorf("the params disagree on the route: %s is routed %v", name, got)
			}
			template = got
		}
		return pool, template
	}
	for _, step := range []struct {
		name string
		ctx  context.Context
		want bool
	}{
		{"no reading on a fresh install", context.Background(), false},
		{"keep on an unrouted install", kubeProxyRouteContext(profileKubeProxyKeep), false},
		{"on", kubeProxyRouteContext(profileKubeProxyOn), true},
		{"keep on a routed install", kubeProxyRouteContext(profileKubeProxyKeep), true},
		{"no reading on a routed install", context.Background(), true},
		{"off", kubeProxyRouteContext(profileKubeProxyOff), false},
		{"keep after off", kubeProxyRouteContext(profileKubeProxyKeep), false},
		{"the switch off: workers off, egress on", withProfileKubeProxyRoute(context.Background(), profileKubeProxyReading{workers: profileKubeProxyOff, egress: profileKubeProxyOn}), false},
	} {
		if pool, template := routed(step.ctx); pool != step.want || template != step.want {
			t.Fatalf("%s: warm pool routed %v, Job templates routed %v; want both %v", step.name, pool, template, step.want)
		}
	}
}

// The applied fence follows the pass's egress reading: on opens the rule, off
// closes it, and keep (a transient fault, kube-proxy mid-roll, or a refusal
// that reconciles the guardrails ahead of kube-proxy's step and so has no
// reading) leaves the rule the fence has. The switch is not in it: with the
// switch off, a worker that still holds the variables keeps its path.
func TestTheProfileFenceFollowsThePassesKubeProxyEgress(t *testing.T) {
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	r, cl := kubeProxyProfileTestReconciler(agent, false)
	bare := context.Background()
	apply := func(ctx context.Context) bool {
		t.Helper()
		fenced, err := r.reconcileProfileFence(ctx, agent, nil)
		if err != nil || !fenced {
			t.Fatalf("reconcileProfileFence: fenced %v, err %v", fenced, err)
		}
		var np networkingv1.NetworkPolicy
		if err := cl.Get(bare, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); err != nil {
			t.Fatal(err)
		}
		return profileFenceOpensKubeProxy(&np, agent)
	}
	for _, step := range []struct {
		name string
		ctx  context.Context
		want bool
	}{
		{"a first fence with no reading", bare, false},
		{"off", kubeProxyRouteContext(profileKubeProxyOff), false},
		{"keep on a closed fence", kubeProxyRouteContext(profileKubeProxyKeep), false},
		{"on", kubeProxyRouteContext(profileKubeProxyOn), true},
		{"keep on an open fence", kubeProxyRouteContext(profileKubeProxyKeep), true},
		{"no reading on an open fence", bare, true},
		{"workers off and the egress kept", withProfileKubeProxyRoute(bare, profileKubeProxyReading{workers: profileKubeProxyOff, egress: profileKubeProxyKeep}), true},
		{"workers off and the egress on", withProfileKubeProxyRoute(bare, profileKubeProxyReading{workers: profileKubeProxyOff, egress: profileKubeProxyOn}), true},
		{"off again", kubeProxyRouteContext(profileKubeProxyOff), false},
	} {
		if got := apply(step.ctx); got != step.want {
			t.Fatalf("%s: the fence opens egress to kube-proxy: %v, want %v", step.name, got, step.want)
		}
	}
	// The switch alone changes nothing on the fence.
	if !apply(kubeProxyRouteContext(profileKubeProxyOn)) {
		t.Fatal("on opened no egress")
	}
	t.Setenv(a2aProfileKubeProxyEnvVar, "false")
	if !apply(bare) {
		t.Error("the switch off closed the egress on a pass with no reading")
	}
}

// Reconcile carries kube-proxy's answer to the profile fence, here through a
// pass refused at the egress allowlist, which reconciles the guardrails
// after kube-proxy's step and never reaches the pools. A settled install
// opens the fence. From there nothing short of the gate going off closes it:
// not the switch, which unroutes the pools and templates on the passes that
// reach them, and not a kube-proxy that is rolling. When the last profile
// goes the fence closes, and the CA copy stays for a pod that still mounts it.
func TestReconcileCarriesKubeProxysAnswerToTheProfileFence(t *testing.T) {
	scheme := setupScheme()
	agent := egressPolicyAgent(func(a *agentv1alpha1.PlatformAgent) {
		a.Spec.Security.EgressAllowlist = &agentv1alpha1.EgressAllowlistSpec{ControlPlaneCIDRs: []string{"0.0.0.0/0"}}
	})
	profile := testAgentProfile(agent.Namespace, "auditor")
	rollout := kubeProxyTestRollout{done: true}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, profileNamespaceObject(agent), profileFenceObject(agent), &profile).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(kubeProxyRolloutInterceptors(agent, &rollout)).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	refusedPass := func() bool {
		t.Helper()
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile: %v", err)
		}
		stored := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
			t.Fatal(err)
		}
		var reason string
		for _, condition := range stored.Status.Conditions {
			if condition.Type == "Ready" {
				reason = condition.Reason
			}
		}
		if reason != reasonEgressAllowlistRefused {
			t.Fatalf("the pass was not refused at the egress allowlist (Ready reason %q), so this test proves nothing", reason)
		}
		var np networkingv1.NetworkPolicy
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); err != nil {
			t.Fatal(err)
		}
		return profileFenceOpensKubeProxy(&np, agent)
	}
	var before networkingv1.NetworkPolicy
	if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &before); err != nil {
		t.Fatal(err)
	}
	if profileFenceOpensKubeProxy(&before, agent) {
		t.Fatal("the fence opens egress to kube-proxy before any pass, so this test proves nothing")
	}

	// The first pass applies the profile namespace's objects behind the
	// fence that is already there, and kube-proxy rolls out.
	if !refusedPass() && !refusedPass() {
		t.Fatal("a settled install's passes opened no egress to kube-proxy: the reading never reached the fence")
	}
	rollout.done = false
	if !refusedPass() {
		t.Error("a pass with kube-proxy mid-rollout closed the egress")
	}
	rollout.done = true
	t.Setenv(a2aProfileKubeProxyEnvVar, "false")
	if !refusedPass() {
		t.Error("a guardrail-only pass with the switch off closed the egress under workers that may still be routed")
	}
	t.Setenv(a2aProfileKubeProxyEnvVar, "")

	// The last profile goes, and the gate with it: kube-proxy admits no
	// worker, so the fence closes.
	if err := cl.Delete(ctx, &profile); err != nil {
		t.Fatal(err)
	}
	if refusedPass() {
		t.Error("the fence still opens egress to kube-proxy with no gate")
	}
	var copied corev1.ConfigMap
	if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: kubeProxyCABundleName(agent)}, &copied); err != nil {
		t.Errorf("the CA bundle copy went with the gate, under any pod that still mounts it: %v", err)
	}
}

// A kube-proxy that has not rolled out keeps workers where they are, and
// says so on the PlatformAgent: a Normal Event with a fixed message, so a roll
// that never ends is visible and the repeats fold into one Event. A rolled-out
// kube-proxy writes none.
func TestAKubeProxyStillRollingOutWritesAnEvent(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name    string
		rollout kubeProxyTestRollout
		want    bool
	}{
		{"mid-rollout", kubeProxyTestRollout{}, true},
		{"the new generation not yet observed", kubeProxyTestRollout{done: true, generationLags: true}, true},
		{"rolled out", kubeProxyTestRollout{done: true}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.UID = "agent-uid"
			scheme := setupScheme()
			rollout := tc.rollout
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent), profileFenceObject(agent)).
				WithInterceptorFuncs(kubeProxyRolloutInterceptors(agent, &rollout)).Build()
			recorder := record.NewFakeRecorder(16)
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder, OperatorNamespace: "kubeagents-system"}
			state, err := r.reconcileKubeProxy(ctx, agent, "", true, credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)})
			if err != nil {
				t.Fatal(err)
			}
			if !state.objects || state.rolledOut == tc.want {
				t.Fatalf("reconcileKubeProxy returned %+v; want the objects applied and rolled out %v", state, !tc.want)
			}
			var waiting []string
			for drained := false; !drained; {
				select {
				case event := <-recorder.Events:
					if strings.Contains(event, reasonKubeProxyProfileRouteWaiting) {
						waiting = append(waiting, event)
					}
				default:
					drained = true
				}
			}
			switch {
			case !tc.want && len(waiting) != 0:
				t.Errorf("a rolled-out kube-proxy wrote %q", waiting)
			case tc.want && len(waiting) != 1:
				t.Fatalf("%d %s Events in one pass, want one: %q", len(waiting), reasonKubeProxyProfileRouteWaiting, waiting)
			case tc.want && waiting[0] != corev1.EventTypeNormal+" "+reasonKubeProxyProfileRouteWaiting+" "+kubeProxyProfileRouteWaitingMessage:
				t.Errorf("event %q, want a Normal Event with the fixed message", waiting[0])
			}
		})
	}
}

// kubeProxyKeepReadFaultReconciler is jobTemplateTestReconciler with one more
// seam: while *failList names "pools" or "templates", listing the warm pools
// or the dispatcher's Job templates in the profile namespace fails.
func kubeProxyKeepReadFaultReconciler(t *testing.T, agent *agentv1alpha1.PlatformAgent, failList *string) (*PlatformAgentReconciler, client.Client) {
	t.Helper()
	withDispatcher(t)
	t.Setenv(a2aDispatcherJobPolicyEnvVar, "true")
	scheme := setupScheme()
	policy, binding := shippedDispatcherJobPolicy(t)
	funcs := fakeServerSideApplyInterceptors()
	funcs.List = func(ctx context.Context, cl client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
		var options client.ListOptions
		options.ApplyOptions(opts)
		if options.Namespace == profileNamespaceName(agent) {
			_, pools := list.(*appsv1.DeploymentList)
			_, templates := list.(*agentv1alpha1.DispatchJobTemplateList)
			if (pools && *failList == "pools") || (templates && *failList == "templates") {
				return errors.New("the API server is unavailable")
			}
		}
		return cl.List(ctx, list, opts...)
	}
	c := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(agent, chartProfileNamespace(agent), policy, binding, jobTestNATSCABundle(agent)).
		WithInterceptorFuncs(funcs).Build()
	return &PlatformAgentReconciler{Client: c, Scheme: scheme}, c
}

// On a pass that keeps, a failed read of what is applied rewrites no pool and
// no param on a guess and is the profile namespace's failure: a routed
// install's warm pool and Job templates are still routed after the pass, the
// object whose read failed is not rewritten, and the dispatcher's own
// Deployment still renders. (Job mode is off for that pass, as for any failed
// read of the params; that is not asserted here.)
func TestAFailedKeepReadRewritesNoPoolOrParamAndIsTheProfileNamespaces(t *testing.T) {
	agent := a2aTestAgent()
	failList := ""
	r, c := kubeProxyKeepReadFaultReconciler(t, agent, &failList)
	profiles := []agentv1alpha1.AgentProfile{unattendedProfile(agent, "tse")}
	pns := profileNamespaceName(agent)
	bare := context.Background()
	poolKey := types.NamespacedName{Namespace: pns, Name: profilePoolName("tse", agentv1alpha1.AgentProfileTierRead)}
	paramNames := []string{dispatchJobTemplatePrefix + "tse", dispatchJobTierTemplatePrefix + "tse.read"}
	// applied is each object's resourceVersion, after checking it is routed.
	applied := func(when string) map[string]string {
		t.Helper()
		versions := map[string]string{}
		var pool appsv1.Deployment
		if err := c.Get(bare, poolKey, &pool); err != nil {
			t.Fatalf("%s: the warm pool: %v", when, err)
		}
		if !profileWorkerPodRouted(&pool.Spec.Template.Spec) {
			t.Errorf("%s: the warm pool is no longer routed", when)
		}
		versions["pool"] = pool.ResourceVersion
		for _, name := range paramNames {
			var param agentv1alpha1.DispatchJobTemplate
			if err := c.Get(bare, types.NamespacedName{Namespace: pns, Name: name}, &param); err != nil {
				t.Fatalf("%s: the policy's param %s: %v", when, name, err)
			}
			held, ok := dispatchJobParamTemplate(&param)
			if !ok || !profileWorkerPodRouted(&held.Spec) {
				t.Errorf("%s: the Job template %s is no longer routed", when, name)
			}
			versions[name] = param.ResourceVersion
		}
		return versions
	}
	if profileErr, err := r.reconcileA2ADispatcher(kubeProxyRouteContext(profileKubeProxyOn), agent, profiles, true); err != nil || profileErr != nil {
		t.Fatalf("the routed pass: %v / %v", err, profileErr)
	}
	routed := applied("after the routed pass")

	for _, tc := range []struct {
		fail      string
		untouched []string
	}{
		{"templates", paramNames},
		{"pools", []string{"pool"}},
	} {
		failList = tc.fail
		profileErr, err := r.reconcileA2ADispatcher(kubeProxyRouteContext(profileKubeProxyKeep), agent, profiles, true)
		if err != nil {
			t.Fatalf("a failed read of the applied %s failed the agent's own pass: %v", tc.fail, err)
		}
		if profileErr == nil {
			t.Errorf("a failed read of the applied %s was reported nowhere", tc.fail)
		}
		after := applied("after a failed read of the applied " + tc.fail)
		for _, name := range tc.untouched {
			if after[name] != routed[name] {
				t.Errorf("a failed read of the applied %s rewrote %s on a guess", tc.fail, name)
			}
		}
		var dispatcher appsv1.Deployment
		if err := c.Get(bare, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatcherName(agent)}, &dispatcher); err != nil {
			t.Errorf("a failed read of the applied %s cost the dispatcher its Deployment: %v", tc.fail, err)
		}
		// The read works again: the pass keeps, without an error.
		failList = ""
		if profileErr, err := r.reconcileA2ADispatcher(kubeProxyRouteContext(profileKubeProxyKeep), agent, profiles, true); err != nil || profileErr != nil {
			t.Fatalf("the pass after a failed read of the applied %s: %v / %v", tc.fail, err, profileErr)
		}
		routed = applied("after the read of the applied " + tc.fail + " recovered")
	}
}

// The same for the fence: on a pass that keeps, a failed read of the applied
// fence applies none, so the rule routed workers use stays, and the failure
// is the profile namespace's (profileNamespaceError), which costs the agent's
// own fences nothing.
func TestAFailedFenceReadOnKeepAppliesNoFence(t *testing.T) {
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	scheme := setupScheme()
	fail := false
	funcs := fakeServerSideApplyInterceptors()
	funcs.Get = func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
		if _, isPolicy := obj.(*networkingv1.NetworkPolicy); isPolicy && fail && key.Namespace == profileNamespaceName(agent) {
			return errors.New("the API server is unavailable")
		}
		return cl.Get(ctx, key, obj, opts...)
	}
	// The un-intercepted client reads the fence back.
	inner := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent)).Build()
	cl := interceptor.NewClient(inner, funcs)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	bare := context.Background()
	fence := func() networkingv1.NetworkPolicy {
		t.Helper()
		var np networkingv1.NetworkPolicy
		if err := inner.Get(bare, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); err != nil {
			t.Fatal(err)
		}
		return np
	}
	if fenced, err := r.reconcileProfileFence(kubeProxyRouteContext(profileKubeProxyOn), agent, nil); err != nil || !fenced {
		t.Fatalf("the routed pass: fenced %v, err %v", fenced, err)
	}
	before := fence()
	if !profileFenceOpensKubeProxy(&before, agent) {
		t.Fatal("the routed pass opened no egress to kube-proxy")
	}

	fail = true
	fenced, err := r.reconcileProfileFence(kubeProxyRouteContext(profileKubeProxyKeep), agent, nil)
	if err == nil || fenced {
		t.Errorf("a failed read of the applied fence: fenced %v, err %v; want an error and no fence reported", fenced, err)
	}
	if after := fence(); after.ResourceVersion != before.ResourceVersion || !profileFenceOpensKubeProxy(&after, agent) {
		t.Error("a failed read of the applied fence rewrote it on a guess")
	}
	_, profileFenced, _, err := r.reconcileA2ANetworkFencesNow(kubeProxyRouteContext(profileKubeProxyKeep), agent)
	var confined *profileNamespaceError
	if !errors.As(err, &confined) || profileFenced {
		t.Errorf("reconcileA2ANetworkFences returned profile fenced %v, err %v; want the profile namespace's error alone", profileFenced, err)
	}
	if after := fence(); after.ResourceVersion != before.ResourceVersion {
		t.Error("the fences' pass rewrote the profile fence over a failed read")
	}
	// An answer that needs no read applies the fence whatever the read does.
	if fenced, err := r.reconcileProfileFence(kubeProxyRouteContext(profileKubeProxyOn), agent, nil); err != nil || !fenced {
		t.Errorf("an on pass with the fence unreadable: fenced %v, err %v", fenced, err)
	}
}

// Reconcile, start to finish, with a profile: the pass's answer reaches the
// warm pool and the profile fence through reconcileA2A. A kube-proxy whose
// new generation is not yet observed keeps (here, unrouted, since nothing is
// applied yet); once it has rolled out the pool is routed and the fence
// opens; and a pass on which kube-proxy's pod-read Role in the profile
// namespace cannot be written leaves both routed.
func TestReconcileRoutesTheWarmPoolAndKeepsItThroughAFault(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := inferenceKeysTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	})
	rollout := kubeProxyTestRollout{done: true, generationLags: true}
	failPodRead := false
	funcs := kubeProxyRolloutInterceptors(agent, &rollout)
	apply := funcs.Patch
	funcs.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if failPodRead && obj.GetNamespace() == profileNamespaceName(agent) && obj.GetName() == kubeProxyPodReadName(agent) {
			return apierrors.NewForbidden(rbacv1.Resource("roles"), obj.GetName(), nil)
		}
		return apply(ctx, c, obj, patch, opts...)
	}
	// The objects callerKeysTest reconciles to a warm pool with.
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, sandboxKeysSecret(agent), discordBotSecret(agent), platformAgentCRDObject(true), litellmGatewayDeployment(agent),
			litellmGatewayReplicaSet(agent), litellmGatewayPod(agent, "litellm-a", "10.1.0.1"), profileNamespaceObject(agent), &profile).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(assigningUIDsOnCreate(funcs)).
		Build()
	// OperatorNamespace, so the proxies' map can be read: the fake runs no
	// proxy pod, so every replica holds it (proxyProfileMapHolds).
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, OperatorNamespace: "kubeagents-system"}
	r.inferenceKeyProbe = &fakeInferenceKeyProber{answer: func(string, string) (int, error) { return http.StatusUnauthorized, nil }}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	routed := func(passes int) (pool, egress bool) {
		t.Helper()
		for i := range passes {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile %d: %v", i+1, err)
			}
		}
		var dep appsv1.Deployment
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profilePoolName("auditor", agentv1alpha1.AgentProfileTierRead)}, &dep); err != nil {
			t.Fatalf("the warm pool: %v", err)
		}
		var np networkingv1.NetworkPolicy
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); err != nil {
			t.Fatalf("the profile fence: %v", err)
		}
		return profileWorkerPodRouted(&dep.Spec.Template.Spec), profileFenceOpensKubeProxy(&np, agent)
	}
	if pool, egress := routed(4); pool || egress {
		t.Fatalf("with kube-proxy's new generation not yet observed: warm pool routed %v, egress open %v; want neither", pool, egress)
	}
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); len(env) == 0 {
		t.Fatal("kube-proxy rendered no gate for the bound profile, so nothing here could route a worker")
	}
	rollout.generationLags = false
	if pool, egress := routed(2); !pool || !egress {
		t.Fatalf("with kube-proxy rolled out: warm pool routed %v, egress open %v; want both: the pass's answer did not reach them through Reconcile", pool, egress)
	}
	failPodRead = true
	if pool, egress := routed(2); !pool || !egress {
		t.Errorf("after passes that could not write kube-proxy's pod-read Role: warm pool routed %v, egress open %v; want both kept", pool, egress)
	}
}

// The operator's render and its withhold guard, held to the fixture the
// kube-proxy binary's startup test reads. A "starts" case is an environment
// the operator renders, which the binary must start on; a "withheld" case is
// what the operator would render if the guard let it through, which the
// binary must refuse. The guard copies the binary's startup rules into a
// module that cannot import them, so each side is tested against the file
// and the file is what keeps them together: a kube-proxy that cannot start
// takes every agent kubectl in the install down.
func TestKubeProxyGateRendersAndWithholdsWhatTheSharedFixtureSays(t *testing.T) {
	agent := a2aTestAgent()
	seen := map[string]int{}
	views := map[bool]int{}
	names := map[string]bool{}
	installLifetimeStarts := false
	for _, c := range kubeProxyGateFixture(t) {
		if names[c.Name] {
			t.Errorf("the fixture names %q twice", c.Name)
		}
		names[c.Name] = true
		seen[c.Outcome]++
		views[c.SessionView]++
		t.Run(c.Name, func(t *testing.T) {
			t.Setenv(a2aSessionClusterViewEnvVar, strconv.FormatBool(c.SessionView))
			withoutProfiles := mustJSON(t, buildKubeProxyDeployment(agent, "", true, "tls-hash"))
			cfg := c.config()
			// What the operator renders from the configuration with no guard
			// in the way is the case's environment, variable for variable.
			unguarded := buildKubeProxyDeploymentWithGateEnv(agent, "", true, "tls-hash", kubeProxyProfileEnv(cfg))
			if got := kubeProxyFixtureEnv(unguarded.Spec.Template.Spec.Containers[0].Env); !reflect.DeepEqual(got, c.Env) {
				t.Fatalf("the operator renders\n%v\nthe fixture holds\n%v", got, c.Env)
			}
			gate, problem := kubeProxyProfileGate(agent, cfg)
			rendered := buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", gate)
			switch c.Outcome {
			case kubeProxyFixtureStarts:
				if problem != "" {
					t.Fatalf("the guard withholds an environment the binary starts on: %s", problem)
				}
				if got := kubeProxyFixtureEnv(rendered.Spec.Template.Spec.Containers[0].Env); !reflect.DeepEqual(got, c.Env) {
					t.Errorf("past the guard the operator renders\n%v\nthe fixture holds\n%v", got, c.Env)
				}
				if c.MaxLifetime != nil && *c.MaxLifetime == a2aTaskCredentialMaxLifetimeEnv(agent).Value && len(c.Identities) > 0 {
					installLifetimeStarts = true
				}
			case kubeProxyFixtureWithheld:
				if problem == "" || gate.enabled() {
					t.Fatalf("gate %+v, problem %q; the binary refuses this environment, so the guard must withhold it", gate, problem)
				}
				if mustJSON(t, rendered) != withoutProfiles {
					t.Error("a withheld gate renders a kube-proxy other than the one without profiles")
				}
			default:
				t.Fatalf("outcome %q is neither %q nor %q", c.Outcome, kubeProxyFixtureStarts, kubeProxyFixtureWithheld)
			}
		})
	}
	if seen[kubeProxyFixtureStarts] == 0 || seen[kubeProxyFixtureWithheld] == 0 {
		t.Errorf("the fixture holds %v; want cases of both outcomes", seen)
	}
	if views[true] == 0 || views[false] == 0 {
		t.Errorf("the fixture holds %v cases by session view; want both agent shapes", views)
	}
	if !installLifetimeStarts {
		t.Errorf("no starting case carries the lifetime an install renders (%s)", a2aTaskCredentialMaxLifetimeEnv(agent).Value)
	}
}

// kube-proxy's fence admits the profile namespace on the proxy port alone,
// only when told to.
func TestKubeProxyFenceAdmitsTheProfileNamespace(t *testing.T) {
	agent := a2aTestAgent()
	peer := profileNamespacePeer(agent)
	isPeer := func(p networkingv1.NetworkPolicyPeer) bool { return reflect.DeepEqual(p, peer) }
	np := withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, true)
	if !slices.ContainsFunc(np.Spec.Ingress[0].From, isPeer) {
		t.Errorf("kube-proxy's proxy-port rule does not admit the profile namespace: %+v", np.Spec.Ingress[0].From)
	}
	if got := np.Spec.Ingress[0].Ports; len(got) != 1 || got[0].Port.IntVal != kubeProxyPort {
		t.Errorf("the profile peer is admitted on %+v, want the proxy port alone", got)
	}
	for _, rule := range np.Spec.Ingress[1:] {
		if slices.ContainsFunc(rule.From, isPeer) {
			t.Errorf("the profile namespace is admitted on %+v", rule.Ports)
		}
	}
	if slices.Contains(np.Spec.PolicyTypes, networkingv1.PolicyTypeEgress) {
		t.Error("kube-proxy's fence gained an egress policy")
	}
	if without := withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, false); !reflect.DeepEqual(without, buildKubeProxyNetworkPolicy(agent)) {
		t.Error("kube-proxy's fence changed without the profile peer")
	}
}

// kubeProxyProfileTestReconciler is a reconciler over a fake client holding
// the agent and its profile namespace, with that namespace's fence when
// fenced.
func kubeProxyProfileTestReconciler(agent *agentv1alpha1.PlatformAgent, fenced bool) (*PlatformAgentReconciler, client.Client) {
	scheme := setupScheme()
	objs := []client.Object{agent, profileNamespaceObject(agent)}
	if fenced {
		objs = append(objs, profileFenceObject(agent))
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	return &PlatformAgentReconciler{Client: cl, Scheme: scheme}, cl
}

func appliedKubeProxyDeployment(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	t.Helper()
	dep := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, dep); err != nil {
		t.Fatalf("kube-proxy's Deployment: %v", err)
	}
	return dep
}

func appliedKubeProxyAdmitsProfiles(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) bool {
	t.Helper()
	var np networkingv1.NetworkPolicy
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, &np); err != nil {
		t.Fatalf("kube-proxy's NetworkPolicy: %v", err)
	}
	return slices.ContainsFunc(np.Spec.Ingress[0].From, func(p networkingv1.NetworkPolicyPeer) bool {
		return reflect.DeepEqual(p, profileNamespacePeer(agent))
	})
}

// The gate's environment follows the profile configuration alone. The profile
// peer and the profile namespace's objects also wait for that namespace's
// fence, as the bus's peer and the broker's pod read there do; the copy of the
// CA bundle follows a new CA in the pass that mints it.
func TestKubeProxyProfileWiringWaitsForTheProfileFence(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name           string
		gated, fenced  bool
		wantGate       bool
		wantPeerAndObj bool
	}{
		{name: "a gate and the fence", gated: true, fenced: true, wantGate: true, wantPeerAndObj: true},
		{name: "a gate before the fence", gated: true, fenced: false, wantGate: true},
		{name: "the fence and no gate", gated: false, fenced: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.UID = "agent-uid"
			r, cl := kubeProxyProfileTestReconciler(agent, tc.fenced)
			var read credentialProxyProfileRead
			if tc.gated {
				read.config = kubeProxyProfileTestConfig(t, agent)
			}
			pass := func() string {
				t.Helper()
				state, err := r.reconcileKubeProxy(ctx, agent, "", true, read)
				if err != nil {
					t.Fatal(err)
				}
				if state.gate.enabled() != tc.gated || !state.read || state.fenced != tc.wantPeerAndObj {
					t.Fatalf("reconcileKubeProxy returned %+v; want a gate: %v, read, fenced: %v", state, tc.gated, tc.wantPeerAndObj)
				}
				// The pass says whether it applied the CA copy a routed worker
				// mounts. No Deployment controller runs here, so kube-proxy is
				// never rolled out: a gate keeps, and no gate is off.
				wantRoute := profileKubeProxyKeep
				if !tc.gated {
					wantRoute = profileKubeProxyOff
				}
				if state.objects != tc.wantPeerAndObj || state.rolledOut || state.admitsWorkers() != wantRoute {
					t.Fatalf("reconcileKubeProxy reports the profile namespace's objects applied: %v, rolled out: %v, admits workers: %v; want %v, false, %v",
						state.objects, state.rolledOut, state.admitsWorkers(), tc.wantPeerAndObj, wantRoute)
				}
				for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
					err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj)
					switch {
					case tc.wantPeerAndObj && err != nil:
						t.Fatalf("the profile namespace's %s: %v", name, err)
					case !tc.wantPeerAndObj && !apierrors.IsNotFound(err):
						t.Fatalf("the profile namespace's %s rendered: %v", name, err)
					}
				}
				if got := appliedKubeProxyAdmitsProfiles(t, cl, agent); got != tc.wantPeerAndObj {
					t.Errorf("the applied NetworkPolicy admits the profile namespace: %v, want %v", got, tc.wantPeerAndObj)
				}
				_, hasGate := brokerEnvValue(appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec.Containers[0].Env, credentialProxyProfileIdentitiesFileEnvVar)
				if hasGate != tc.wantGate {
					t.Errorf("the applied Deployment carries the identity map: %v, want %v", hasGate, tc.wantGate)
				}
				if !tc.wantPeerAndObj {
					return ""
				}
				var source, copied corev1.ConfigMap
				if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyCABundleName(agent)}, &source); err != nil {
					t.Fatal(err)
				}
				if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: kubeProxyCABundleName(agent)}, &copied); err != nil {
					t.Fatal(err)
				}
				if source.Data["ca.crt"] == "" || !reflect.DeepEqual(copied.Data, source.Data) {
					t.Error("the profile namespace's CA bundle is not the agent namespace's")
				}
				if !agentLabelsMarkComponent(&copied, agent, kubeProxyProfileCABundleComponent) || len(copied.OwnerReferences) != 0 {
					t.Errorf("the CA bundle copy's labels %v, owners %v", copied.Labels, copied.OwnerReferences)
				}
				return copied.Data["ca.crt"]
			}
			first := pass()
			template := mustJSON(t, appliedKubeProxyDeployment(t, cl, agent).Spec)
			if second := pass(); second != first {
				t.Error("the CA bundle copy changed between two passes with one CA")
			}
			if mustJSON(t, appliedKubeProxyDeployment(t, cl, agent).Spec) != template {
				t.Error("a second pass changed kube-proxy's Deployment")
			}
			// A new CA: the TLS Secret is gone, so the next pass mints one.
			secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: kubeProxyTLSSecretName(agent)}}
			if err := cl.Delete(ctx, secret); err != nil {
				t.Fatal(err)
			}
			if rotated := pass(); tc.wantPeerAndObj && rotated == first {
				t.Error("the CA bundle copy kept the old CA after a rotation")
			}
		})
	}
}

// A failure confined to the profile namespace is logged and written as an
// Event; it is not kube-proxy's.
func TestAProfileNamespaceFailureIsNotKubeProxys(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	interceptors := fakeServerSideApplyInterceptors()
	apply := interceptors.Patch
	interceptors.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if obj.GetNamespace() == profileNamespaceName(agent) {
			return apierrors.NewForbidden(rbacv1.Resource("roles"), obj.GetName(), nil)
		}
		return apply(ctx, c, obj, patch, opts...)
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent), profileFenceObject(agent)).
		WithInterceptorFuncs(interceptors).Build()
	recorder := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	state, err := r.reconcileKubeProxy(ctx, agent, "", true, credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)})
	if err != nil {
		t.Fatalf("a refused write in the profile namespace failed kube-proxy's reconcile: %v", err)
	}
	// The CA copy was not applied this pass. That is a fault, not a settled
	// answer, so the workers' route is kept as it is.
	if !state.gate.enabled() || !state.fenced || state.objects || state.admitsWorkers() != profileKubeProxyKeep {
		t.Errorf("reconcileKubeProxy returned %+v, admits workers %v; want the gate and the fence, the objects not applied and the route kept", state, state.admitsWorkers())
	}
	appliedKubeProxyDeployment(t, cl, agent)
	select {
	case event := <-recorder.Events:
		if !strings.Contains(event, reasonProfileNamespaceFailed) {
			t.Errorf("event %q, want reason %s", event, reasonProfileNamespaceFailed)
		}
	default:
		t.Error("the profile namespace's failure wrote no Event")
	}
}

// A profile configuration that cannot be read costs kube-proxy nothing: it
// keeps the gate its Deployment already carries, so the gate neither turns off
// nor rolls the pods, and everything else about kube-proxy still reconciles
// (here its image). With no Deployment yet, an unreadable configuration
// renders no gate. The unreadable configuration is the broker step's error.
func TestAFailedProfileReadKeepsKubeProxysGate(t *testing.T) {
	ctx := context.Background()
	unreadable := credentialProxyProfileRead{err: errors.New("the profile configuration is unreadable")}
	const nextImage = "registry.example/kube-proxy:next"

	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	r, cl := kubeProxyProfileTestReconciler(agent, true)
	reconcile := func(read credentialProxyProfileRead) (credentialProxyProfileConfig, string) {
		t.Helper()
		state, err := r.reconcileKubeProxy(ctx, agent, "", true, read)
		if err != nil {
			t.Fatalf("reconcileKubeProxy: %v", err)
		}
		if state.read != (read.err == nil) {
			t.Errorf("reconcileKubeProxy reports the configuration read: %v, with read error %v", state.read, read.err)
		}
		return state.gate, mustJSON(t, appliedKubeProxyDeployment(t, cl, agent).Spec)
	}
	gateEnv := func() []corev1.EnvVar { return kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)) }

	// Two readable passes: the gate is on, and the second admits the peer.
	cfg := kubeProxyProfileTestConfig(t, agent)
	if gate, _ := reconcile(credentialProxyProfileRead{config: cfg}); !gate.enabled() {
		t.Fatal("no gate from a readable configuration")
	}
	_, readable := reconcile(credentialProxyProfileRead{config: cfg})
	want := gateEnv()
	if !reflect.DeepEqual(want, kubeProxyProfileEnv(cfg)) {
		t.Fatalf("the readable pass rendered gate variables %+v, want %+v", want, kubeProxyProfileEnv(cfg))
	}

	// The read fails: the Deployment is byte for byte the readable pass's.
	for pass := range 2 {
		gate, spec := reconcile(unreadable)
		if gate.enabled() {
			t.Errorf("unreadable pass %d returned a gate to render the profile namespace from: %+v", pass+1, gate)
		}
		if spec != readable {
			t.Errorf("unreadable pass %d changed kube-proxy's Deployment", pass+1)
		}
	}
	if !appliedKubeProxyAdmitsProfiles(t, cl, agent) {
		t.Error("an unreadable pass dropped the profile peer of a gate that is still on")
	}

	// Another input of kube-proxy still reaches it, and the gate rides along.
	t.Setenv(kubeProxyImageEnvVar, nextImage)
	_, moved := reconcile(unreadable)
	if got := appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec.Containers[0].Image; got != nextImage {
		t.Errorf("image %q after an unreadable pass, want %q: kube-proxy stopped reconciling", got, nextImage)
	}
	if !reflect.DeepEqual(gateEnv(), want) {
		t.Errorf("the gate changed under an unreadable configuration: %+v, want %+v", gateEnv(), want)
	}
	if _, again := reconcile(unreadable); again != moved {
		t.Error("a second unreadable pass changed kube-proxy's Deployment")
	}

	// No Deployment to carry a gate over from.
	fresh := a2aTestAgent()
	fresh.UID = "agent-uid"
	fr, fcl := kubeProxyProfileTestReconciler(fresh, true)
	if _, err := fr.reconcileKubeProxy(ctx, fresh, "", true, unreadable); err != nil {
		t.Fatalf("first pass with an unreadable configuration: %v", err)
	}
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, fcl, fresh)); len(env) != 0 {
		t.Errorf("a first pass with an unreadable configuration rendered a gate: %+v", env)
	}

	// The broker step returns the read's error and renders nothing.
	if _, err := fr.reconcileCredentialProxy(ctx, fresh, brokerTestPolicyHash, nil, allBrokerCallersOwned, unreadable); !errors.Is(err, unreadable.err) {
		t.Errorf("reconcileCredentialProxy returned %v, want the read's error", err)
	}
	if err := fcl.Get(ctx, types.NamespacedName{Namespace: fresh.Namespace, Name: credentialProxyName(fresh)}, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Errorf("the broker's Deployment rendered from an unreadable configuration: %v", err)
	}
}

// Through the whole reconcile, with an AgentProfile bound: kube-proxy's gate
// and the broker's profile role carry one identity map, one audience, one key
// and one lifetime, from the pass's one reading; and once the profile
// namespace is fenced, kube-proxy admits it and has its pod read and CA copy
// there.
func TestTheReconcileRendersOneProfileConfigurationOnKubeProxyAndTheBroker(t *testing.T) {
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	r, cl, req := a2aGateTestReconciler(t, agent, profileNamespaceObject(agent), &profile)
	ctx := context.Background()
	for i := range 3 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	broker := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, broker); err != nil {
		t.Fatalf("the broker's Deployment: %v", err)
	}
	proxyEnv := appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec.Containers[0].Env
	for _, name := range kubeProxyGateEnvVars {
		if name == credentialProxyProfileIdentitiesEnvVar {
			continue // carried from an older Deployment, never rendered
		}
		want, ok := brokerEnvValue(broker.Spec.Template.Spec.Containers[0].Env, name)
		if !ok || want == "" {
			t.Fatalf("the broker renders no %s for a bound profile", name)
		}
		if got, _ := brokerEnvValue(proxyEnv, name); got != want {
			t.Errorf("kube-proxy's %s = %q, the broker's is %q", name, got, want)
		}
	}
	if !appliedKubeProxyAdmitsProfiles(t, cl, agent) {
		t.Error("kube-proxy does not admit the fenced profile namespace")
	}
	// The one map both read: the Secret's, owned by the PlatformAgent, whose
	// hash both name, and which both mount whole at the path both name.
	secret := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: profileIdentitiesSecretName(agent)}, secret); err != nil {
		t.Fatalf("the profile identity Secret: %v", err)
	}
	if !metav1.IsControlledBy(secret, agent) {
		t.Errorf("the profile identity Secret's owners %v, want the PlatformAgent", secret.OwnerReferences)
	}
	sum := sha256.Sum256(secret.Data[profileIdentitiesKey])
	if got, _ := brokerEnvValue(proxyEnv, credentialProxyProfileIdentitiesSHA256EnvVar); got != hex.EncodeToString(sum[:]) {
		t.Errorf("the rendered hash %q is not the Secret's map's", got)
	}
	var mapped map[string]map[string]string
	if err := json.Unmarshal(secret.Data[profileIdentitiesKey], &mapped); err != nil || len(mapped) == 0 {
		t.Errorf("the Secret's map %q: %v, want the bound profile's workers", secret.Data[profileIdentitiesKey], err)
	}
	for _, spec := range []corev1.PodSpec{broker.Spec.Template.Spec, appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec} {
		if !slices.ContainsFunc(spec.Volumes, func(v corev1.Volume) bool {
			return v.Secret != nil && v.Secret.SecretName == profileIdentitiesSecretName(agent)
		}) {
			t.Error("a proxy does not mount the profile identity Secret")
		}
		if !slices.ContainsFunc(spec.Containers[0].VolumeMounts, func(m corev1.VolumeMount) bool {
			return m.Name == profileIdentitiesVolumeName && m.MountPath == profileIdentitiesDir && m.SubPath == ""
		}) {
			t.Error("a proxy does not mount the profile identity volume whole at its directory")
		}
	}
	for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj); err != nil {
			t.Errorf("the profile namespace's %s: %v", name, err)
		}
	}
}

// Through the whole reconcile, with a profile configuration that cannot be
// read (a Secret this agent does not own sits at the task-signing key's name):
// kube-proxy and the shell sandbox are reconciled, and the pass fails at the
// broker, which renders nothing, as it did when the broker step made the read.
func TestTheReconcileKeepsKubeProxyAndTheShellWhenProfilesAreUnreadable(t *testing.T) {
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	foreign := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: a2aTaskSigningKeyName(agent)}}
	r, cl, req := a2aGateTestReconciler(t, agent, profileNamespaceObject(agent), &profile, foreign)
	ctx := context.Background()
	const refusal = "refusing to adopt unowned Secret"
	var err error
	for range 3 {
		_, err = r.Reconcile(ctx, req)
	}
	if err == nil || !strings.Contains(err.Error(), refusal) {
		t.Fatalf("Reconcile returned %v, want the task-signing key's refusal", err)
	}
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); len(env) != 0 {
		t.Errorf("kube-proxy rendered a gate from an unreadable configuration: %+v", env)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: shellSandboxName(agent)}, &appsv1.StatefulSet{}); err != nil {
		t.Errorf("the shell sandbox was not reconciled: %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Errorf("the broker's Deployment rendered from an unreadable configuration: %v", err)
	}
}

// kube-proxy's objects in the profile namespace follow the gate while the
// PlatformAgent lives: applied with it, removed when the profile configuration
// is read and renders no gate (the last profile gone, or a withheld gate), and
// applied again when it returns. An unreadable configuration leaves them, as
// it leaves the gate. Objects under those names without this agent's labels
// are someone else's, and stay.
func TestKubeProxyProfileObjectsFollowTheGate(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	r, cl := kubeProxyProfileTestReconciler(agent, true)
	present := func() int {
		t.Helper()
		n := 0
		for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
			err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj)
			switch {
			case err == nil:
				n++
			case !apierrors.IsNotFound(err):
				t.Fatalf("the profile namespace's %s: %v", name, err)
			}
		}
		return n
	}
	pass := func(read credentialProxyProfileRead) {
		t.Helper()
		if _, err := r.reconcileKubeProxy(ctx, agent, "", true, read); err != nil {
			t.Fatal(err)
		}
	}
	all := len(kubeProxyProfileNamespaceObjects(agent))
	// With no gate the pod read goes and the CA copy stays: a worker pod or
	// a Job from an earlier template may still mount it.
	const caCopyAlone = 1
	gated := credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}
	withheld := gated
	withheld.config.MaxLifetime.Value = "169h"
	unreadable := credentialProxyProfileRead{err: errors.New("the profile configuration is unreadable")}

	for _, step := range []struct {
		name string
		read credentialProxyProfileRead
		want int
	}{
		{"a gate", gated, all},
		{"an unreadable configuration", unreadable, all},
		{"no profile identity", credentialProxyProfileRead{}, caCopyAlone},
		{"no profile identity again", credentialProxyProfileRead{}, caCopyAlone},
		{"an unreadable configuration with no pod read there", unreadable, caCopyAlone},
		{"the gate back", gated, all},
		{"a withheld gate", withheld, caCopyAlone},
		{"the gate back once more", gated, all},
	} {
		pass(step.read)
		if got := present(); got != step.want {
			t.Fatalf("after %s: %d of kube-proxy's objects in the profile namespace, want %d", step.name, got, step.want)
		}
		if step.want == caCopyAlone {
			if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: kubeProxyCABundleName(agent)}, &corev1.ConfigMap{}); err != nil {
				t.Fatalf("after %s: the one object left is not the CA copy: %v", step.name, err)
			}
		}
	}

	// Another agent's objects under the same names.
	other := a2aTestAgent()
	other.UID = "agent-uid"
	foreign := []client.Object{
		buildKubeProxyProfilePodReadRole(other),
		buildKubeProxyProfilePodReadRoleBinding(other),
		buildKubeProxyProfileCABundle(other, map[string]string{"ca.crt": "pem"}),
	}
	for _, obj := range foreign {
		obj.SetLabels(map[string]string{labelInstance: "foreign-agent"})
	}
	scheme := setupScheme()
	fcl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{other}, foreign...)...).Build()
	fr := &PlatformAgentReconciler{Client: fcl, Scheme: scheme}
	fr.reconcileKubeProxyProfileObjects(ctx, other, kubeProxyProfileState{read: true})
	for _, obj := range foreign {
		if err := fcl.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
			t.Errorf("a foreign %T under kube-proxy's name was removed: %v", obj, err)
		}
	}
}

// With the profile configuration unreadable, a failure to read kube-proxy's
// Deployment back (other than its absence) fails kube-proxy's reconcile for
// the pass and applies nothing: rendering without the answer would either
// drop a gate that is on or invent one.
func TestAFailedReadBackOfKubeProxysDeploymentFailsThePass(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	down := true
	interceptors := fakeServerSideApplyInterceptors()
	interceptors.Get = func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
		if _, isDeployment := obj.(*appsv1.Deployment); isDeployment && down && key.Name == kubeProxyName(agent) {
			return apierrors.NewServiceUnavailable("the API server is unavailable")
		}
		return c.Get(ctx, key, obj, opts...)
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(interceptors).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	unreadable := credentialProxyProfileRead{err: errors.New("the profile configuration is unreadable")}
	_, err := r.reconcileKubeProxy(ctx, agent, "", true, unreadable)
	if err == nil || !apierrors.IsServiceUnavailable(err) {
		t.Fatalf("reconcileKubeProxy returned %v, want the Deployment read's error", err)
	}
	down = false
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Errorf("kube-proxy's Deployment was applied without the read-back: %v", err)
	}
}

// With the profile configuration unreadable, the gate variables on the live
// Deployment are carried as they are, a partial or hand-edited set included:
// the operator does not judge or repair them without the configuration. The
// next readable pass renders the gate whole again.
func TestAnUnreadablePassCarriesAHandEditedGateUnchanged(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	r, cl := kubeProxyProfileTestReconciler(agent, true)
	readable := credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}
	unreadable := credentialProxyProfileRead{err: errors.New("the profile configuration is unreadable")}
	if _, err := r.reconcileKubeProxy(ctx, agent, "", true, readable); err != nil {
		t.Fatal(err)
	}
	whole := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent))

	// By hand: the audience removed and the lifetime changed.
	const edited = "1h0m0s"
	live := appliedKubeProxyDeployment(t, cl, agent)
	container := &live.Spec.Template.Spec.Containers[0]
	container.Env = slices.DeleteFunc(container.Env, func(e corev1.EnvVar) bool { return e.Name == credentialProxyProfileAudienceEnvVar })
	for i := range container.Env {
		if container.Env[i].Name == credentialProxyTaskCredentialMaxLifetimeEnvVar {
			container.Env[i].Value = edited
		}
	}
	if err := cl.Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	partial := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent))
	if len(partial) != len(whole)-1 {
		t.Fatalf("the hand edit left gate variables %+v", partial)
	}

	if _, err := r.reconcileKubeProxy(ctx, agent, "", true, unreadable); err != nil {
		t.Fatal(err)
	}
	if got := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); !reflect.DeepEqual(got, partial) {
		t.Errorf("an unreadable pass rendered gate variables %+v, want the live ones carried unchanged %+v", got, partial)
	}
	if _, err := r.reconcileKubeProxy(ctx, agent, "", true, readable); err != nil {
		t.Fatal(err)
	}
	if got := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); !reflect.DeepEqual(got, whole) {
		t.Errorf("a readable pass rendered gate variables %+v, want the whole gate %+v", got, whole)
	}
}

// kube-proxy's objects in the profile namespace reconcile with kube-proxy, not
// after the A2A stack, so a pass that returns in between keeps them in step.
// Here every pass is refused at the egress allowlist, which returns before the
// A2A stack and keeps doing so until the spec is edited: a new CA still
// reaches the copy in the pass that mints it, and the objects still go when
// the last profile does. The fence is seeded, as earlier passes left it: a
// refused pass never reaches the step that applies it.
func TestARefusedPassStillKeepsKubeProxysProfileObjectsInStep(t *testing.T) {
	scheme := setupScheme()
	agent := egressPolicyAgent(func(a *agentv1alpha1.PlatformAgent) {
		a.Spec.Security.EgressAllowlist = &agentv1alpha1.EgressAllowlistSpec{ControlPlaneCIDRs: []string{"0.0.0.0/0"}}
	})
	profile := testAgentProfile(agent.Namespace, "auditor")
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, profileNamespaceObject(agent), profileFenceObject(agent), &profile).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(ssaApplyInterceptor()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	refusedPass := func() {
		t.Helper()
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile: %v", err)
		}
		stored := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
			t.Fatal(err)
		}
		var reason string
		for _, condition := range stored.Status.Conditions {
			if condition.Type == "Ready" {
				reason = condition.Reason
			}
		}
		if reason != reasonEgressAllowlistRefused {
			t.Fatalf("the pass was not refused at the egress allowlist (Ready reason %q), so this test proves nothing", reason)
		}
	}
	caCopy := func() string {
		t.Helper()
		var source, copied corev1.ConfigMap
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyCABundleName(agent)}, &source); err != nil {
			t.Fatal(err)
		}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: kubeProxyCABundleName(agent)}, &copied); err != nil {
			t.Fatalf("the CA bundle copy in the profile namespace: %v", err)
		}
		if source.Data["ca.crt"] == "" || copied.Data["ca.crt"] != source.Data["ca.crt"] {
			t.Error("the profile namespace's CA bundle is not the agent namespace's")
		}
		return copied.Data["ca.crt"]
	}

	refusedPass()
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); len(env) == 0 {
		t.Fatal("kube-proxy rendered no gate for the bound profile, so there is nothing in the profile namespace to keep in step")
	}
	for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj); err != nil {
			t.Fatalf("the profile namespace's %s after a refused pass: %v", name, err)
		}
	}
	first := caCopy()

	// A new CA: the TLS Secret is gone, so the next pass mints one.
	if err := cl.Delete(ctx, &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: kubeProxyTLSSecretName(agent)}}); err != nil {
		t.Fatal(err)
	}
	refusedPass()
	if rotated := caCopy(); rotated == first {
		t.Error("a refused pass rotated kube-proxy's CA and left the old one in the profile namespace's copy")
	}

	// The last profile goes, and the gate with it.
	if err := cl.Delete(ctx, &profile); err != nil {
		t.Fatal(err)
	}
	refusedPass()
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); len(env) != 0 {
		t.Fatalf("kube-proxy still renders a gate with no profile bound: %+v", env)
	}
	for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
		err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj)
		// The CA copy stays for a pod that still mounts it; the pod read goes.
		if _, isCACopy := obj.(*corev1.ConfigMap); isCACopy {
			if err != nil {
				t.Errorf("the profile namespace's %s went with the gate on a refused pass: %v", name, err)
			}
			continue
		}
		if !apierrors.IsNotFound(err) {
			t.Errorf("the profile namespace's %s outlived the gate on a refused pass: %v", name, err)
		}
	}
}

// A fresh install whose profile namespace does not exist yet when kube-proxy
// reconciles: nothing is written there and nothing fails. Once the namespace
// exists and a pass has fenced it, the passes after render kube-proxy's
// objects in it.
func TestKubeProxysProfileObjectsConvergeOnceTheProfileNamespaceExists(t *testing.T) {
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	r, cl, req := a2aGateTestReconciler(t, agent, &profile)
	ctx := context.Background()
	passes := func(n int) {
		t.Helper()
		for i := range n {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile %d: %v", i+1, err)
			}
		}
	}
	passes(2)
	if env := kubeProxyLiveGateEnv(appliedKubeProxyDeployment(t, cl, agent)); len(env) != 0 {
		t.Errorf("kube-proxy rendered a gate with no profile namespace: %+v", env)
	}
	for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj); !apierrors.IsNotFound(err) {
			t.Errorf("the profile namespace's %s before the namespace exists: %v", name, err)
		}
	}

	if err := cl.Create(ctx, profileNamespaceObject(agent)); err != nil {
		t.Fatal(err)
	}
	passes(3)
	for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj); err != nil {
			t.Errorf("the profile namespace's %s once the namespace exists and is fenced: %v", name, err)
		}
	}
	if !appliedKubeProxyAdmitsProfiles(t, cl, agent) {
		t.Error("kube-proxy does not admit the profile namespace once it is fenced")
	}
}

// callers is the identity map's ServiceAccounts, sorted: the profile
// audience's callers, which the operator renders on no caller list.
func (c credentialProxyProfileConfig) callers() []string {
	seen := map[string]bool{}
	var out []string
	for _, id := range c.Identities {
		if !seen[id.ServiceAccount] {
			seen[id.ServiceAccount] = true
			out = append(out, id.ServiceAccount)
		}
	}
	sort.Strings(out)
	return out
}

// A Deployment an older operator rendered carries the map in its environment.
// kubeProxyLiveGateEnv reads that variable off it, and nothing unrelated, so
// the gate it returns is the one the older Deployment runs with. This drives
// the helper alone. The pass that calls it when the profile read fails,
// kubeProxyGateEnvFor, is held by TestAFailedProfileReadKeepsKubeProxysGate
// and TestAnUnreadablePassCarriesAHandEditedGateUnchanged.
func TestAFailedReadCarriesAnOlderDeploymentsIdentityMap(t *testing.T) {
	older := &appsv1.Deployment{Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
		Containers: []corev1.Container{{Name: kubeProxyContainerName, Env: []corev1.EnvVar{
			{Name: credentialProxyProfileIdentitiesEnvVar, Value: `{"system:serviceaccount:ns:sa":{"profile":"p","tier":"read"}}`},
			{Name: "UNRELATED", Value: "x"},
		}}},
	}}}}
	got := kubeProxyLiveGateEnv(older)
	if len(got) != 1 || got[0].Name != credentialProxyProfileIdentitiesEnvVar {
		t.Errorf("carried %v, want only %s", got, credentialProxyProfileIdentitiesEnvVar)
	}
}
