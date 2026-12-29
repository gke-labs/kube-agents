package controller

import (
	"context"
	"errors"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func profileIdentitiesTestSecret(t *testing.T, cl client.Client, agent client.Object) *corev1.Secret {
	t.Helper()
	secret := &corev1.Secret{}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: agent.GetNamespace(), Name: agentv1alpha1.ProfileIdentitiesSecretName(agent.GetName())}, secret); err != nil {
		t.Fatalf("the profile identity Secret: %v", err)
	}
	return secret
}

// The writer creates the Secret owned by the PlatformAgent, rewrites it when
// the map changes (a bind, an unbind to "{}", an edit to its data), leaves it
// alone when the map is the one it holds, and refuses one it does not own.
func TestEnsureProfileIdentitiesSecretWritesTheMapAndOnlyTheMap(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	r, cl := kubeProxyProfileTestReconciler(agent, true)
	bound := kubeProxyProfileTestConfig(t, agent)
	unbound := credentialProxyProfileConfig{}

	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, unbound); err != nil {
		t.Fatalf("create: %v", err)
	}
	secret := profileIdentitiesTestSecret(t, cl, agent)
	if !metav1.IsControlledBy(secret, agent) {
		t.Errorf("owners %v, want the PlatformAgent", secret.OwnerReferences)
	}
	if got := string(secret.Data[profileIdentitiesKey]); got != "{}" {
		t.Errorf("no profile bound: the map is %q, want {}", got)
	}

	// A bind rewrites it with the map whose hash the proxies name.
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, bound); err != nil {
		t.Fatalf("bind: %v", err)
	}
	secret = profileIdentitiesTestSecret(t, cl, agent)
	if got := string(secret.Data[profileIdentitiesKey]); got != bound.identitiesJSON() || got == "{}" {
		t.Errorf("bound: the map is %q, want %q", got, bound.identitiesJSON())
	}

	// The same map again is no write.
	version := secret.ResourceVersion
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, bound); err != nil {
		t.Fatalf("unchanged: %v", err)
	}
	if got := profileIdentitiesTestSecret(t, cl, agent).ResourceVersion; got != version {
		t.Errorf("an unchanged map wrote the Secret: resourceVersion %s, was %s", got, version)
	}

	// An edit to its data, an extra key included, is overwritten.
	secret.Data[profileIdentitiesKey] = []byte(`{"system:serviceaccount:x:y":{"profile":"p","tier":"t"}}`)
	secret.Data["extra"] = []byte("x")
	if err := cl.Update(ctx, secret); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, bound); err != nil {
		t.Fatalf("after an edit: %v", err)
	}
	secret = profileIdentitiesTestSecret(t, cl, agent)
	if got := string(secret.Data[profileIdentitiesKey]); got != bound.identitiesJSON() || len(secret.Data) != 1 {
		t.Errorf("an edited Secret holds %v, want the operator's map alone", secret.Data)
	}

	// So is a key added beside an unchanged map.
	secret.Data["extra"] = []byte("x")
	if err := cl.Update(ctx, secret); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, bound); err != nil {
		t.Fatalf("after an added key: %v", err)
	}
	if got := profileIdentitiesTestSecret(t, cl, agent).Data; len(got) != 1 {
		t.Errorf("a Secret with an added key holds %v after a pass, want the map alone", got)
	}

	// An unbind writes "{}".
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, unbound); err != nil {
		t.Fatalf("unbind: %v", err)
	}
	if got := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey]); got != "{}" {
		t.Errorf("unbound: the map is %q, want {}", got)
	}

	// One it does not own is refused and left as it is.
	secret = profileIdentitiesTestSecret(t, cl, agent)
	secret.OwnerReferences = nil
	if err := cl.Update(ctx, secret); err != nil {
		t.Fatal(err)
	}
	_, err := r.ensureProfileIdentitiesSecret(ctx, agent, bound)
	if err == nil || !strings.Contains(err.Error(), "profile identity Secret") {
		t.Errorf("an unowned Secret: %v, want a refusal", err)
	}
	if got := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey]); got != "{}" {
		t.Errorf("an unowned Secret was written: %q", got)
	}
}

// Through the whole reconcile: a pass that cannot write the Secret is a failed
// profile read. kube-proxy keeps the gate it runs with, the broker step
// returns the error, and neither proxy's template names the new map's hash
// while the file still holds the old one.
func TestAFailedProfileIdentitySecretWriteKeepsBothProxiesOnTheOldMap(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	r, cl, req := a2aGateTestReconciler(t, agent, profileNamespaceObject(agent), &profile)
	for i := range 3 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	hashes := func() (string, string) {
		t.Helper()
		broker := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, broker); err != nil {
			t.Fatalf("the broker's Deployment: %v", err)
		}
		b, _ := brokerEnvValue(broker.Spec.Template.Spec.Containers[0].Env, credentialProxyProfileIdentitiesSHA256EnvVar)
		k, _ := brokerEnvValue(appliedKubeProxyDeployment(t, cl, agent).Spec.Template.Spec.Containers[0].Env, credentialProxyProfileIdentitiesSHA256EnvVar)
		return b, k
	}
	brokerHash, proxyHash := hashes()
	if brokerHash == "" || brokerHash != proxyHash {
		t.Fatalf("bound: the broker names hash %q and kube-proxy %q, want one hash", brokerHash, proxyHash)
	}
	written := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey])

	// The Secret is no longer the PlatformAgent's, and a second profile binds.
	secret := profileIdentitiesTestSecret(t, cl, agent)
	secret.OwnerReferences = nil
	if err := cl.Update(ctx, secret); err != nil {
		t.Fatal(err)
	}
	second := testAgentProfile(agent.Namespace, "triager")
	if err := cl.Create(ctx, &second); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Reconcile(ctx, req); err == nil || !strings.Contains(err.Error(), "profile identity Secret") {
		t.Fatalf("Reconcile with an unwritable Secret: %v, want the write's error", err)
	}
	if b, k := hashes(); b != brokerHash || k != proxyHash {
		t.Errorf("after a failed write the broker names %q and kube-proxy %q, want both still %q", b, k, brokerHash)
	}
	if got := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey]); got != written {
		t.Errorf("the unowned Secret was written: %q", got)
	}
}

// A failed profile read writes nothing. The map it would write is the empty
// one, which the broker takes as a narrowing, so one transient list error
// would drop every bound profile's worker until the next good pass.
func TestAFailedProfileReadLeavesTheIdentitySecretAlone(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor")
	r, cl, req := a2aGateTestReconciler(t, agent, profileNamespaceObject(agent), &profile)
	for i := range 3 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	written := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey])
	if written == "" || written == "{}" {
		t.Fatalf("bound: the Secret holds %q, want the auditor's identity", written)
	}

	failing := interceptor.NewClient(cl.(client.WithWatch), interceptor.Funcs{
		List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
			if _, ok := list.(*agentv1alpha1.AgentProfileList); ok {
				return errors.New("injected AgentProfile list failure")
			}
			return c.List(ctx, list, opts...)
		},
	})
	failed := &PlatformAgentReconciler{Client: failing, Scheme: r.Scheme}
	if _, err := failed.Reconcile(ctx, req); err == nil {
		t.Fatal("Reconcile with a failing AgentProfile list returned no error")
	}
	if got := string(profileIdentitiesTestSecret(t, cl, agent).Data[profileIdentitiesKey]); got != written {
		t.Errorf("after a failed read the Secret holds %q, want still %q", got, written)
	}
}
