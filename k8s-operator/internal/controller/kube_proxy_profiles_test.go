package controller

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"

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
// gate's four.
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
	MaxLifetime *string           `json:"maxLifetime"`
	Env         map[string]string `json:"env"`
}

// config is the profile configuration the case is rendered from.
func (c kubeProxyGateFixtureCase) config() credentialProxyProfileConfig {
	cfg := credentialProxyProfileConfig{TaskSigningPublic: c.SigningKey}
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

// With a profile identity kube-proxy gets the gate's four variables with the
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
	proxyEnv := kubeProxyContainerEnv(t, agent, gate)
	brokerEnv := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, cfg)
	for _, name := range kubeProxyGateEnvVars {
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
		t.Error("the gate changed kube-proxy's environment beyond its four variables")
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

// The pod template is a function of the identities and the key: the same set
// in another order renders the same template, so a reconcile doesn't roll
// kube-proxy, and a changed identity, key or lifetime renders another, so the
// Deployment rolls onto it. The variables are plain environment, with no hash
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
	for name, c := range map[string]credentialProxyProfileConfig{"an added identity": added, "a rotated key": rotated, "a lowered lifetime": shorter} {
		if template(c) == base {
			t.Errorf("%s leaves the pod template unchanged, so kube-proxy would not roll onto it", name)
		}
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

// This change wires the proxy's side only. A worker pod gets no KUBE_PROXY_*
// variable and no kube-proxy CA mount, and the profile namespace's fence opens
// no egress to kube-proxy, so a worker's kubectl still goes to the broker.
// Giving workers KUBE_PROXY_URL is the change that carries the eval case.
func TestProfileWorkersAreNotPointedAtKubeProxy(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	p := testAgentProfile(agent.Namespace, "auditor")
	key, _, err := generateA2ATaskSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pods := map[string]corev1.PodSpec{}
	for _, imageVolumes := range []bool{true, false} {
		suffix := " (image volumes " + map[bool]string{true: "on", false: "off"}[imageVolumes] + ")"
		pods["warm pool"+suffix] = buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), imageVolumes).Spec.Template.Spec
		pods["job template"+suffix] = buildProfileJobTemplateAt(agent, &p, "read", imageVolumes, key.Public).Spec
	}
	const kubeProxyEnvPrefix = "KUBE_PROXY_"
	for name, pod := range pods {
		containers := append(slices.Clone(pod.InitContainers), pod.Containers...)
		if len(containers) == 0 {
			t.Fatalf("%s renders no container", name)
		}
		for _, c := range containers {
			for _, env := range c.Env {
				if strings.HasPrefix(env.Name, kubeProxyEnvPrefix) || strings.Contains(env.Value, kubeProxyName(agent)) {
					t.Errorf("%s: container %s carries %s=%q; workers are not pointed at kube-proxy by this change", name, c.Name, env.Name, env.Value)
				}
			}
		}
		for _, v := range pod.Volumes {
			if strings.Contains(mustJSON(t, v), kubeProxyCABundleName(agent)) {
				t.Errorf("%s mounts kube-proxy's CA bundle through volume %s", name, v.Name)
			}
		}
	}

	fence := buildProfileNetworkPolicy(agent, nil)
	for _, rule := range fence.Spec.Egress {
		for _, to := range rule.To {
			if to.PodSelector != nil && reflect.DeepEqual(to.PodSelector.MatchLabels, kubeProxySelector(agent)) {
				t.Errorf("the profile fence has an egress rule to kube-proxy: %+v", rule)
			}
		}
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
				_, hasGate := brokerEnvValue(appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec.Containers[0].Env, credentialProxyProfileIdentitiesEnvVar)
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
	if _, err := r.reconcileKubeProxy(ctx, agent, "", true, credentialProxyProfileRead{config: kubeProxyProfileTestConfig(t, agent)}); err != nil {
		t.Fatalf("a refused write in the profile namespace failed kube-proxy's reconcile: %v", err)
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
	if len(want) != len(kubeProxyGateEnvVars) {
		t.Fatalf("the readable pass rendered gate variables %+v, want all of %v", want, kubeProxyGateEnvVars)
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
		{"no profile identity", credentialProxyProfileRead{}, 0},
		{"no profile identity again", credentialProxyProfileRead{}, 0},
		{"an unreadable configuration with nothing there", unreadable, 0},
		{"the gate back", gated, all},
		{"a withheld gate", withheld, 0},
		{"the gate back once more", gated, all},
	} {
		pass(step.read)
		if got := present(); got != step.want {
			t.Fatalf("after %s: %d of kube-proxy's objects in the profile namespace, want %d", step.name, got, step.want)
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
		if err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj); !apierrors.IsNotFound(err) {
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
