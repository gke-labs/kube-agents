package controller

import (
	"context"
	goerrors "errors"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The finalizer another controller might hold a Secret with, and a value in
// the planted Secret's data that must never reach an error or the CR.
const (
	heldTestFinalizer = "backup.example/protect"
	heldTestDataMark  = "planted-data-must-not-leak"
	// heldTestReconcilePasses is enough passes to get past the finalizer add.
	heldTestReconcilePasses = 3
)

// plantHeldCASecret creates, under the CA Secret's name, a Secret this
// PlatformAgent does not control, carrying a finalizer and a marker in its data.
func plantHeldCASecret(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *corev1.Secret {
	t.Helper()
	s := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:       agentv1alpha1.A2ANATSCASecretName(agent.Name),
			Namespace:  agent.Namespace,
			Finalizers: []string{heldTestFinalizer},
		},
		Data: map[string][]byte{a2aNATSCACertKey: []byte(heldTestDataMark), a2aNATSCAKeyKey: []byte(heldTestDataMark)},
	}
	if err := cl.Create(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	return s
}

// A Secret under the CA's name that this PlatformAgent does not control is
// deleted and replaced (#3675). When a finalizer holds it, the Delete succeeds
// but the object stays, so the Create would fail AlreadyExists on every pass
// with nothing saying why. The pass reports the held Secret instead, naming it
// and its finalizers and nothing from its data, does the same on the next pass
// rather than looping on AlreadyExists, and replaces it once the finalizer is
// gone.
func TestEnsureA2ANATSTLSReportsAFinalizerHoldingAnUnownedSecret(t *testing.T) {
	agent := a2aTestAgent()
	r, cl := a2aTLSTestReconciler(t, agent)
	r.APIReader = cl
	a2aTLSTestClock(t, time.Date(2026, 12, 9, 12, 0, 0, 0, time.UTC))
	ctx := context.Background()
	plantHeldCASecret(t, cl, agent)

	for pass := 1; pass <= 2; pass++ {
		_, err := r.ensureA2ANATSTLS(ctx, agent)
		var held *a2aTLSSecretHeldError
		if !goerrors.As(err, &held) {
			t.Fatalf("pass %d: err = %v, want an a2aTLSSecretHeldError", pass, err)
		}
		if apierrors.IsAlreadyExists(err) {
			t.Errorf("pass %d: still the bare AlreadyExists loop: %v", pass, err)
		}
		msg := held.Error()
		for _, want := range []string{agentv1alpha1.A2ANATSCASecretName(agent.Name), agent.Namespace, heldTestFinalizer} {
			if !strings.Contains(msg, want) {
				t.Errorf("pass %d: message %q does not name %q", pass, msg, want)
			}
		}
		if strings.Contains(msg, heldTestDataMark) {
			t.Errorf("pass %d: message carries the Secret's data: %q", pass, msg)
		}
	}

	// The other controller lets go: the object is gone, and the next pass
	// replaces it with one the PlatformAgent controls.
	s := a2aGetSecret(t, cl, agent, agentv1alpha1.A2ANATSCASecretName(agent.Name))
	s.Finalizers = nil
	if err := cl.Update(ctx, s); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensureA2ANATSTLS(ctx, agent); err != nil {
		t.Fatalf("after the finalizer was removed: %v", err)
	}
	ca := a2aGetSecret(t, cl, agent, agentv1alpha1.A2ANATSCASecretName(agent.Name))
	if len(ca.OwnerReferences) != 1 || ca.OwnerReferences[0].Name != agent.Name {
		t.Errorf("the replacement is not controlled by the PlatformAgent: %+v", ca.OwnerReferences)
	}
	if string(ca.Data[a2aNATSCAKeyKey]) == heldTestDataMark {
		t.Error("the replacement kept the planted data")
	}
}

// The same held Secret through Reconcile: the pass parks Degraded with a reason
// that names the cause, its message names the Secret and the finalizer and
// carries nothing from the Secret's data, and Reconcile returns no error (it
// comes back on a timer, since nothing it watches changes when another
// controller drops its finalizer).
func TestReconcileParksDegradedOnAHeldBusTLSSecret(t *testing.T) {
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
	plantHeldCASecret(t, cl, agent)

	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	// The first pass only adds the CR's own finalizer; the bus renders after.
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
	if ready == nil || ready.Reason != reasonA2ATLSSecretHeld {
		t.Fatalf("Ready = %+v, want reason %s", ready, reasonA2ATLSSecretHeld)
	}
	if stored.Status.Phase != degradedPhase {
		t.Errorf("phase = %q, want Degraded", stored.Status.Phase)
	}
	for _, want := range []string{agentv1alpha1.A2ANATSCASecretName(agent.Name), heldTestFinalizer} {
		if !strings.Contains(ready.Message, want) {
			t.Errorf("Ready message %q does not name %q", ready.Message, want)
		}
	}
	if strings.Contains(ready.Message, heldTestDataMark) {
		t.Errorf("Ready message carries the Secret's data: %q", ready.Message)
	}
}
