package controller

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// kubeProxyGateVariables are the four variables the kube-proxy binary's task
// credential gate reads (kube-proxy/taskgate), which are the broker's.
var kubeProxyGateVariables = []string{
	credentialProxyProfileAudienceEnvVar,
	credentialProxyProfileIdentitiesEnvVar,
	credentialProxyTaskSigningKeysEnvVar,
	credentialProxyTaskCredentialMaxLifetimeEnvVar,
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
			if got, want := mustJSON(t, withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, gate)), mustJSON(t, buildKubeProxyNetworkPolicy(agent)); got != want {
				t.Errorf("%s (session view %s): the NetworkPolicy differs from an install without profiles", name, sessionView)
			}
		}
		for _, env := range buildKubeProxyDeployment(agent, "", true, "tls-hash").Spec.Template.Spec.Containers[0].Env {
			if slices.Contains(kubeProxyGateVariables, env.Name) {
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
	for _, name := range kubeProxyGateVariables {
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
	rest := slices.DeleteFunc(slices.Clone(proxyEnv), func(e corev1.EnvVar) bool { return slices.Contains(kubeProxyGateVariables, e.Name) })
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
		if slices.Contains(kubeProxyGateVariables, env.Name) && env.ValueFrom != nil {
			t.Errorf("%s is read from %+v, which changes without a roll", env.Name, env.ValueFrom)
		}
	}
}

// Every state the profile configuration can be in either starts the kube-proxy
// binary or is withheld from it: taskgate.LoadConfig and proxyserver's
// AudienceCallers checks are startup errors, and a kube-proxy that cannot
// start takes every agent kubectl in the install down.
func TestKubeProxyGateStates(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	identity := func(serviceAccount, profile, tier string) func(*credentialProxyProfileConfig) {
		return func(c *credentialProxyProfileConfig) {
			c.Identities = append(c.Identities, credentialProxyProfileIdentity{ServiceAccount: serviceAccount, Profile: profile, Tier: tier})
		}
	}
	lifetime := func(value string) func(*credentialProxyProfileConfig) {
		return func(c *credentialProxyProfileConfig) { c.MaxLifetime.Value = value }
	}
	for _, tc := range []struct {
		name     string
		mutate   func(*credentialProxyProfileConfig)
		withheld bool
		// absent are gate variables a rendered gate leaves out.
		absent []string
	}{
		{name: "identities, one key, the install's lifetime", mutate: func(*credentialProxyProfileConfig) {}},
		// The binary starts, warns once and refuses every worker.
		{name: "identities and no signing key", mutate: func(c *credentialProxyProfileConfig) { c.TaskSigningPublic = "" },
			absent: []string{credentialProxyTaskSigningKeysEnvVar}},
		// The binary's default, six hours.
		{name: "identities and no lifetime", mutate: func(c *credentialProxyProfileConfig) { c.MaxLifetime = corev1.EnvVar{} },
			absent: []string{credentialProxyTaskCredentialMaxLifetimeEnvVar}},
		{name: "the lifetime at the binary's ceiling", mutate: lifetime(kubeProxyTaskLifetimeCeiling.String())},
		{name: "a worker that is kube-proxy's own allowed caller", mutate: identity(kubeProxyAllowedCaller(agent), "auditor", "read"), withheld: true},
		{name: "a worker that is the session caller", mutate: identity(a2aSessionBrokerCaller(agent), "auditor", "read"), withheld: true},
		{name: "a key that is not a ServiceAccount user", mutate: identity("system:serviceaccount:test-ns-profiles:Bad_Name", "auditor", "read"), withheld: true},
		{name: "a dotted profile name", mutate: identity("system:serviceaccount:test-ns-profiles:dotted", "audit.or", "read"), withheld: true},
		{name: "an empty tier", mutate: identity("system:serviceaccount:test-ns-profiles:tierless", "auditor", ""), withheld: true},
		{name: "a signing key that is not a cluster public key", mutate: func(c *credentialProxyProfileConfig) { c.TaskSigningPublic = testTaskSigningPublic }, withheld: true},
		{name: "a lifetime above the binary's ceiling", mutate: lifetime("169h"), withheld: true},
		{name: "a zero lifetime", mutate: lifetime("0s"), withheld: true},
		{name: "a lifetime that is not a duration", mutate: lifetime("six hours"), withheld: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := kubeProxyProfileTestConfig(t, agent)
			tc.mutate(&cfg)
			gate, problem := kubeProxyProfileGate(agent, cfg)
			if tc.withheld {
				if problem == "" || gate.enabled() {
					t.Fatalf("gate %+v, problem %q; want the gate withheld with a reason", gate, problem)
				}
				if got, want := mustJSON(t, buildKubeProxyDeploymentForProfiles(agent, "", true, "tls-hash", gate)), mustJSON(t, buildKubeProxyDeployment(agent, "", true, "tls-hash")); got != want {
					t.Error("a withheld gate renders a kube-proxy other than the one without profiles")
				}
				if np := withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, gate); !reflect.DeepEqual(np, buildKubeProxyNetworkPolicy(agent)) {
					t.Error("a withheld gate still admits the profile namespace")
				}
				return
			}
			if problem != "" || !gate.enabled() {
				t.Fatalf("gate %+v, problem %q; want it rendered", gate, problem)
			}
			env := kubeProxyContainerEnv(t, agent, gate)
			for _, name := range kubeProxyGateVariables {
				value, ok := brokerEnvValue(env, name)
				if slices.Contains(tc.absent, name) {
					if ok {
						t.Errorf("%s = %q, want it left out", name, value)
					}
					continue
				}
				// Blank would read as unset: the binary stops on a map with
				// a blank profile audience.
				if !ok || strings.TrimSpace(value) == "" {
					t.Errorf("%s is missing or blank", name)
				}
			}
		})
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

// kube-proxy's fence admits the profile namespace on the proxy port alone, and
// only with a gate.
func TestKubeProxyFenceAdmitsTheProfileNamespace(t *testing.T) {
	agent := a2aTestAgent()
	peer := profileNamespacePeer(agent)
	isPeer := func(p networkingv1.NetworkPolicyPeer) bool { return reflect.DeepEqual(p, peer) }
	np := withKubeProxyProfilePeer(buildKubeProxyNetworkPolicy(agent), agent, kubeProxyProfileTestConfig(t, agent))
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

// reconcileKubeProxy with a gate applies the Deployment with it, and in the
// profile namespace the pod-read pair and a copy of the CA bundle that follows
// a rotated CA in the pass that rotates it. Without a gate it writes nothing
// in the profile namespace.
func TestReconcileKubeProxyRendersTheProfileNamespaceWithAGate(t *testing.T) {
	ctx := context.Background()
	for _, withGate := range []bool{true, false} {
		scheme := setupScheme()
		agent := a2aTestAgent()
		agent.UID = "agent-uid"
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, profileNamespaceObject(agent)).
			WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		cfg := credentialProxyProfileConfig{}
		if withGate {
			cfg = kubeProxyProfileTestConfig(t, agent)
		}
		caCopy := func() string {
			t.Helper()
			if err := r.reconcileKubeProxy(ctx, agent, "", true, cfg); err != nil {
				t.Fatal(err)
			}
			for name, obj := range kubeProxyProfileNamespaceObjects(agent) {
				err := cl.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: obj.GetName()}, obj)
				switch {
				case withGate && err != nil:
					t.Fatalf("the profile namespace's %s: %v", name, err)
				case !withGate && !apierrors.IsNotFound(err):
					t.Fatalf("the profile namespace's %s rendered without a gate: %v", name, err)
				}
			}
			if !withGate {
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
				t.Errorf("the profile namespace's CA bundle is not the agent namespace's")
			}
			if !agentLabelsMarkComponent(&copied, agent, kubeProxyProfileCABundleComponent) || len(copied.OwnerReferences) != 0 {
				t.Errorf("the CA bundle copy's labels %v, owners %v", copied.Labels, copied.OwnerReferences)
			}
			return copied.Data["ca.crt"]
		}
		first := caCopy()

		var dep, again = &corev1.PodTemplateSpec{}, &corev1.PodTemplateSpec{}
		readTemplate := func(into *corev1.PodTemplateSpec) {
			t.Helper()
			obj := buildKubeProxyDeployment(agent, "", true, "")
			if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
				t.Fatal(err)
			}
			*into = obj.Spec.Template
		}
		readTemplate(dep)
		_, hasGate := brokerEnvValue(dep.Spec.Containers[0].Env, credentialProxyProfileIdentitiesEnvVar)
		if hasGate != withGate {
			t.Errorf("gate %v: the applied Deployment carries the identity map: %v", withGate, hasGate)
		}
		var np networkingv1.NetworkPolicy
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, &np); err != nil {
			t.Fatal(err)
		}
		admitted := slices.ContainsFunc(np.Spec.Ingress[0].From, func(p networkingv1.NetworkPolicyPeer) bool {
			return reflect.DeepEqual(p, profileNamespacePeer(agent))
		})
		if admitted != withGate {
			t.Errorf("gate %v: the applied NetworkPolicy admits the profile namespace: %v", withGate, admitted)
		}

		// A second pass over the same configuration leaves the template alone.
		if second := caCopy(); second != first {
			t.Error("the CA bundle copy changed between two passes with one CA")
		}
		readTemplate(again)
		if !reflect.DeepEqual(dep, again) {
			t.Error("a second pass changed kube-proxy's pod template")
		}

		// A new CA: the TLS Secret is gone, so the next pass mints one.
		secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: kubeProxyTLSSecretName(agent)}}
		if err := cl.Delete(ctx, secret); err != nil {
			t.Fatal(err)
		}
		if rotated := caCopy(); withGate && rotated == first {
			t.Error("the CA bundle copy kept the old CA after a rotation")
		}
	}
}

// A failure confined to the profile namespace costs kube-proxy nothing: the
// agent namespace's objects are applied and the pass carries on.
func TestAProfileNamespaceFailureDoesNotFailKubeProxy(t *testing.T) {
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
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(interceptors).Build()
	recorder := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	if err := r.reconcileKubeProxy(ctx, agent, "", true, kubeProxyProfileTestConfig(t, agent)); err != nil {
		t.Fatalf("a refused write in the profile namespace failed kube-proxy's reconcile: %v", err)
	}
	dep := buildKubeProxyDeployment(agent, "", true, "")
	if err := cl.Get(ctx, client.ObjectKeyFromObject(dep), dep); err != nil {
		t.Fatalf("kube-proxy's Deployment was not applied: %v", err)
	}
	select {
	case event := <-recorder.Events:
		if !strings.Contains(event, reasonProfileNamespaceFailed) {
			t.Errorf("event %q, want reason %s", event, reasonProfileNamespaceFailed)
		}
	default:
		t.Error("the profile namespace's failure wrote no Event")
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

// One reading of the profile configuration a pass, ahead of kube-proxy, handed
// to kube-proxy and to the broker: read twice, an AgentProfile created between
// the two would put a worker in one identity map and not the other.
func TestThePassReadsTheProfileConfigurationOnceForKubeProxyAndTheBroker(t *testing.T) {
	src, err := os.ReadFile("platformagent_controller.go")
	if err != nil {
		t.Fatal(err)
	}
	text := string(src)
	const read = "brokerProfiles, err := r.credentialProxyProfileConfigFor(ctx, renderAgent)"
	at := strings.Index(text, read)
	if at < 0 || strings.Count(text, "credentialProxyProfileConfigFor(") != 1 {
		t.Fatal("the reconcile reads the profile configuration other than once, as brokerProfiles")
	}
	for _, render := range []string{
		"r.reconcileKubeProxy(ctx, renderAgent, otlpEndpoint, otlpDisabled, brokerProfiles)",
		"r.reconcileCredentialProxy(ctx, renderAgent, proxyPolicyHash, agentPlugins, owned, brokerProfiles)",
	} {
		if strings.Count(text, render) != 1 || strings.Index(text, render) < at {
			t.Errorf("%s does not render, once, from the pass's one reading", render)
		}
	}
}
