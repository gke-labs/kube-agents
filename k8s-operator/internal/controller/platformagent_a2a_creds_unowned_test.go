package controller

import (
	"context"
	goerrors "errors"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// unownedCredsDataMark is a value in the planted Secret's data that must never
// reach an error or the CR.
const unownedCredsDataMark = "planted-password-must-not-leak"

// plantUnownedCredsSecret creates, under the bus creds Secret's name, a Secret
// this PlatformAgent does not control, every key carrying a marker.
func plantUnownedCredsSecret(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	data := map[string][]byte{}
	for _, key := range a2aCredsKeys {
		data[key] = []byte(unownedCredsDataMark)
	}
	s := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aCredsSecretName(agent), Namespace: agent.Namespace},
		Data:       data,
	}
	if err := cl.Create(context.Background(), s); err != nil {
		t.Fatal(err)
	}
}

// A bus creds Secret this PlatformAgent does not control is refused, not
// adopted: its passwords are of unknown origin. The refusal is a typed error
// whose message names the Secret and the remedy and carries nothing from its
// data, and the Secret is left as it was (#8853).
func TestEnsureA2ACredsSecretRefusesAnUnownedSecretByName(t *testing.T) {
	agent := a2aTestAgent()
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: cl.Scheme()}
	plantUnownedCredsSecret(t, cl, agent)

	_, err := r.ensureA2ACredsSecret(context.Background(), agent)
	var unowned *a2aCredsSecretUnownedError
	if !goerrors.As(err, &unowned) {
		t.Fatalf("err = %v, want an a2aCredsSecretUnownedError", err)
	}
	msg := unowned.Error()
	for _, want := range []string{agent.Namespace + "/" + a2aCredsSecretName(agent), "delete it", "creates a fresh one"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message %q does not carry %q", msg, want)
		}
	}
	if strings.Contains(msg, unownedCredsDataMark) {
		t.Errorf("message carries the Secret's data: %q", msg)
	}
	s := a2aGetSecret(t, cl, agent, a2aCredsSecretName(agent))
	if len(s.OwnerReferences) != 0 {
		t.Errorf("the unowned Secret was adopted: %+v", s.OwnerReferences)
	}
	for _, key := range a2aCredsKeys {
		if string(s.Data[key]) != unownedCredsDataMark {
			t.Errorf("the unowned Secret's %s was rewritten", key)
		}
	}
}

// The same Secret through Reconcile: the pass parks Degraded with a reason
// naming the cause and a message naming the Secret, carrying nothing from its
// data. Reconcile returns no error and comes back on a timer, since deleting
// a Secret the PlatformAgent does not own raises no event it watches. The park
// is before the workload renders, so it reconciles the agent's network
// guardrails first, as EgressAllowlistRefused does. Once the Secret is
// deleted, the next pass creates the PlatformAgent's own and moves on.
func TestReconcileParksDegradedOnAnUnownedBusCredsSecret(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := a2aTestAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	plantUnownedCredsSecret(t, cl, agent)

	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	stored := &agentv1alpha1.PlatformAgent{}
	var ready *metav1.Condition
	for pass := 1; pass <= heldTestReconcilePasses; pass++ {
		res, err := r.Reconcile(ctx, req)
		if err != nil {
			t.Fatalf("Reconcile %d returned an error rather than parking: %v", pass, err)
		}
		if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
			t.Fatal(err)
		}
		if ready = meta.FindStatusCondition(stored.Status.Conditions, "Ready"); ready != nil {
			if res.RequeueAfter <= 0 {
				t.Errorf("Reconcile %d parks without coming back by itself: %+v", pass, res)
			}
			break
		}
	}
	if ready == nil || ready.Reason != reasonA2ACredsSecretUnowned {
		t.Fatalf("Ready = %+v, want reason %s", ready, reasonA2ACredsSecretUnowned)
	}
	if stored.Status.Phase != degradedPhase {
		t.Errorf("phase = %q, want Degraded", stored.Status.Phase)
	}
	if !strings.Contains(ready.Message, agent.Namespace+"/"+a2aCredsSecretName(agent)) || !strings.Contains(ready.Message, "delete it") {
		t.Errorf("Ready message %q does not name the Secret and the remedy", ready.Message)
	}
	if strings.Contains(ready.Message, unownedCredsDataMark) {
		t.Errorf("Ready message carries the Secret's data: %q", ready.Message)
	}
	var np networkingv1.NetworkPolicy
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-gateway-netpol"}, &np); err != nil {
		t.Errorf("the park left the agent's gateway NetworkPolicy unreconciled: %v", err)
	}

	// The remedy: delete it, and the operator creates its own.
	if err := cl.Delete(ctx, &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: a2aCredsSecretName(agent), Namespace: agent.Namespace}}); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile after the delete: %v", err)
	}
	s := a2aGetSecret(t, cl, agent, a2aCredsSecretName(agent))
	if !metav1.IsControlledBy(s, agent) {
		t.Errorf("the replacement is not controlled by the PlatformAgent: %+v", s.OwnerReferences)
	}
	if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
		t.Fatal(err)
	}
	if r := meta.FindStatusCondition(stored.Status.Conditions, "Ready"); r != nil && r.Reason == reasonA2ACredsSecretUnowned {
		t.Errorf("still parked on the unowned Secret after it was deleted: %+v", r)
	}
}

// The A2A stack ensures the bus creds Secret a second time, after the
// workload. A Secret planted between the two ensures is refused there, and the
// pass parks the same way rather than failing with nothing in status. The
// reader serves the first read of the name as it is (absent, so the ensure
// before the workload creates the PlatformAgent's own) and every later read as
// a Secret the PlatformAgent does not control.
func TestReconcileParksDegradedOnABusCredsSecretPlantedMidPass(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := a2aTestAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	credsKey := types.NamespacedName{Namespace: agent.Namespace, Name: a2aCredsSecretName(agent)}
	reads := 0
	reader := interceptor.NewClient(cl, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if key != credsKey {
				return c.Get(ctx, key, obj, opts...)
			}
			reads++
			if err := c.Get(ctx, key, obj, opts...); err != nil || reads == 1 {
				return err
			}
			obj.SetOwnerReferences(nil)
			return nil
		},
	})
	r := &PlatformAgentReconciler{Client: cl, APIReader: reader, Scheme: scheme}
	ctx := context.Background()

	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	stored := &agentv1alpha1.PlatformAgent{}
	var ready *metav1.Condition
	for pass := 1; pass <= heldTestReconcilePasses; pass++ {
		res, err := r.Reconcile(ctx, req)
		if err != nil {
			t.Fatalf("Reconcile %d returned an error rather than parking: %v", pass, err)
		}
		if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
			t.Fatal(err)
		}
		if ready = meta.FindStatusCondition(stored.Status.Conditions, "Ready"); ready != nil {
			if res.RequeueAfter <= 0 {
				t.Errorf("Reconcile %d parks without coming back by itself: %+v", pass, res)
			}
			break
		}
	}
	if reads < 2 {
		t.Fatalf("the creds Secret was read %d times; the test never reached the second ensure", reads)
	}
	if ready == nil || ready.Reason != reasonA2ACredsSecretUnowned {
		t.Fatalf("Ready = %+v, want reason %s", ready, reasonA2ACredsSecretUnowned)
	}
	if !strings.Contains(ready.Message, credsKey.String()) {
		t.Errorf("Ready message %q does not name the Secret", ready.Message)
	}
}
