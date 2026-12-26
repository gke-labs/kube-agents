package controller

import (
	"context"
	"reflect"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// dispatcherFenceKey is where the dispatcher's fence lives.
func dispatcherFenceKey(agent *agentv1alpha1.PlatformAgent) types.NamespacedName {
	return types.NamespacedName{Name: a2aDispatcherName(agent), Namespace: agent.Namespace}
}

// The refusal path applies only the fences (reconcileAgentNetworkGuardrails
// reaches reconcileA2ANetworkFences, never reconcileA2A), so a refused or
// Degraded CR must still re-apply the dispatcher's fence over a dispatcher
// that runs, or a deleted fence stays deleted with the counter open to the
// pod network. Over no dispatcher it renders nothing.
func TestTheDispatcherFenceIsKeptOnTheRefusalPath(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	scheme := setupScheme()

	t.Run("dispatcher running", func(t *testing.T) {
		// The operator applies its dispatcher with this agent as controller,
		// and the fence covers only a dispatcher this agent controls.
		dep := buildA2ADispatcherDeployment(agent)
		if err := ctrl.SetControllerReference(agent, dep, scheme); err != nil {
			t.Fatal(err)
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, dep).
			WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if _, _, _, err := r.reconcileA2ANetworkFencesNow(ctx, agent); err != nil {
			t.Fatal(err)
		}
		np := &networkingv1.NetworkPolicy{}
		if err := cl.Get(ctx, dispatcherFenceKey(agent), np); err != nil {
			t.Fatalf("no dispatcher fence after the refusal path's fences pass: %v", err)
		}
		want := buildA2ADispatcherNetworkPolicy(agent)
		if !reflect.DeepEqual(np.Spec, want.Spec) {
			t.Errorf("the rescued fence is %+v, want the builder's %+v", np.Spec, want.Spec)
		}
	})

	t.Run("no dispatcher", func(t *testing.T) {
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
			WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		_, _, fenced, err := r.reconcileA2ANetworkFencesNow(ctx, agent)
		if err != nil {
			t.Fatal(err)
		}
		if fenced {
			t.Error("reported the dispatcher fenced with no dispatcher running")
		}
		if err := cl.Get(ctx, dispatcherFenceKey(agent), &networkingv1.NetworkPolicy{}); !apierrors.IsNotFound(err) {
			t.Errorf("a dispatcher fence over no dispatcher (err=%v)", err)
		}
	})
}

// TestTheDispatcherFenceIsAppliedOncePerPass counts the server-side applies
// of the dispatcher's fence and Deployment across reconcileA2A: the pass that
// first renders the dispatcher (theCalloutIsServing's, with no Deployment
// beforehand, so the render writes the fence itself), then passes over the
// running install (the fences pass writes it). Each applies the fence exactly
// once, ahead of the Deployment, as the gateway's fence is
// (TestTheA2AGatewayFenceIsAppliedOncePerPass).
func TestTheDispatcherFenceIsAppliedOncePerPass(t *testing.T) {
	withDispatcher(t)
	t.Setenv(a2aInjectBackendEnvVar, "")
	t.Setenv(a2aAgentDoorEnvVar, "")
	ctx := context.Background()
	agent := a2aTestAgent()

	var applies []string
	funcs := assigningUIDsOnCreate(fakeServerSideApplyInterceptors())
	inner := funcs.Patch
	funcs.Patch = func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if patch.Type() == types.ApplyPatchType && obj.GetNamespace() == agent.Namespace && obj.GetName() == a2aDispatcherName(agent) {
			switch obj.(type) {
			case *networkingv1.NetworkPolicy:
				applies = append(applies, "fence")
			case *appsv1.Deployment:
				applies = append(applies, "deployment")
			}
		}
		return inner(ctx, cl, obj, patch, opts...)
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, sandboxKeysSecret(agent), discordBotSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(funcs).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	want := []string{"fence", "deployment"}

	// The first render: no dispatcher Deployment exists yet, so the fences
	// pass applies no fence and the render writes it ahead of the Deployment.
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aDispatcherName(agent), Namespace: agent.Namespace}, &appsv1.Deployment{}); !apierrors.IsNotFound(err) {
		t.Fatalf("precondition: the dispatcher Deployment exists before the first render (err=%v)", err)
	}
	theCalloutIsServing(t, ctx, cl, r, agent)
	if !reflect.DeepEqual(applies, want) {
		t.Errorf("first render: dispatcher applies in order %v, want %v (the render's fence, ahead of the Deployment)", applies, want)
	}

	for _, pass := range []string{"running install", "running install again"} {
		applies = nil
		if _, err := r.reconcileA2A(ctx, agent, homeChannelRecord{}); err != nil {
			t.Fatalf("%s: reconcileA2A: %v", pass, err)
		}
		if !reflect.DeepEqual(applies, want) {
			t.Errorf("%s: dispatcher applies in order %v, want %v (the fence once, ahead of the Deployment)", pass, applies, want)
		}
	}
	if err := cl.Get(ctx, dispatcherFenceKey(agent), &networkingv1.NetworkPolicy{}); err != nil {
		t.Errorf("no dispatcher fence after two passes: %v", err)
	}
}

// The dispatcher fence step fences only an A2A dispatcher Deployment this agent
// controls, on the gateway's terms: a Deployment of that name another agent
// controls keeps its own policy (#9193).
func TestTheDispatcherFenceSkipsADeploymentAnotherAgentControls(t *testing.T) {
	x := a2aTestAgent()
	x.Name, x.UID = "x", "uid-x"
	other := a2aTestAgent()
	other.Name, other.UID = "x-a2a", "uid-x-a2a"
	foreign := ownedDeployment(other, a2aDispatcherName(x), 1)
	r, _ := newSplitReconciler(t, x, foreign)
	_, _, dispatcherFenced, err := r.reconcileA2ANetworkFencesNow(context.Background(), x)
	if err != nil {
		t.Fatal(err)
	}
	if dispatcherFenced {
		t.Error("agent x fenced a Deployment named for its A2A dispatcher that agent x-a2a controls")
	}

	own := ownedDeployment(x, a2aDispatcherName(x), 1)
	r, _ = newSplitReconciler(t, x, own)
	if _, _, dispatcherFenced, err = r.reconcileA2ANetworkFencesNow(context.Background(), x); err != nil || !dispatcherFenced {
		t.Errorf("its own dispatcher isn't fenced: %v %v", dispatcherFenced, err)
	}
}
