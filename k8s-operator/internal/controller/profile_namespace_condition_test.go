package controller

import (
	"context"
	"strings"
	"testing"
	"unicode/utf8"

	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The ProfileNamespaceReady condition through full Reconcile passes (#3793):
// absent while the profile namespace takes every write, False with the
// failure once it refuses one, kept while it keeps refusing, and removed by
// the first full pass that hits no failure. The refusal is the same one
// TestReconcileRoutesTheWarmPoolAndKeepsItThroughAFault injects: kube-proxy's
// pod-read Role in the profile namespace.
func TestAProfileNamespaceFailureSetsTheConditionUntilACleanPassClearsIt(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := inferenceKeysTestAgent()
	profile := testAgentProfile(agent.Namespace, "auditor", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	})
	rollout := kubeProxyTestRollout{done: true}
	failPodRead := false
	statusWrites := 0
	funcs := kubeProxyRolloutInterceptors(agent, &rollout)
	apply := funcs.Patch
	funcs.Patch = func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if failPodRead && obj.GetNamespace() == profileNamespaceName(agent) && obj.GetName() == kubeProxyPodReadName(agent) {
			return apierrors.NewForbidden(rbacv1.Resource("roles"), obj.GetName(), nil)
		}
		return apply(ctx, c, obj, patch, opts...)
	}
	updateStatus := funcs.SubResourceUpdate
	funcs.SubResourceUpdate = func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
		if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok && sub == "status" {
			statusWrites++
		}
		if updateStatus != nil {
			return updateStatus(ctx, c, sub, obj, opts...)
		}
		return c.SubResource(sub).Update(ctx, obj, opts...)
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, sandboxKeysSecret(agent), discordBotSecret(agent), platformAgentCRDObject(true), litellmGatewayDeployment(agent),
			litellmGatewayReplicaSet(agent), litellmGatewayPod(agent, "litellm-a", "10.1.0.1"), profileNamespaceObject(agent), &profile).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(assigningUIDsOnCreate(funcs)).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	r.inferenceKeyProbe = &fakeInferenceKeyProber{answer: func(string, string) (int, error) { return 401, nil }}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	condition := func(passes int) *metav1.Condition {
		t.Helper()
		for i := range passes {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile %d: %v", i+1, err)
			}
		}
		var got agentv1alpha1.PlatformAgent
		if err := cl.Get(ctx, req.NamespacedName, &got); err != nil {
			t.Fatalf("the PlatformAgent: %v", err)
		}
		// The full pass's writer (updateStatusReady), not a park: the deployment
		// may still be provisioning, but the pass did not stop early.
		if got.Status.Phase == degradedPhase {
			t.Fatalf("the pass parked (%+v); this test reads the full pass's writer", meta.FindStatusCondition(got.Status.Conditions, "Ready"))
		}
		return meta.FindStatusCondition(got.Status.Conditions, profileNamespaceConditionType)
	}

	if got := condition(4); got != nil {
		t.Fatalf("with the profile namespace taking every write: %s = %+v; want it absent", profileNamespaceConditionType, got)
	}

	failPodRead = true
	got := condition(1)
	if got == nil || got.Status != metav1.ConditionFalse || got.Reason != reasonProfileNamespaceFailed {
		t.Fatalf("after a pass the profile namespace refused: %s = %+v; want False, %s", profileNamespaceConditionType, got, reasonProfileNamespaceFailed)
	}
	if !strings.Contains(got.Message, profileNamespaceName(agent)) || !strings.Contains(got.Message, "pod-read Role") {
		t.Errorf("message %q; want it to name the profile namespace and the refused write", got.Message)
	}

	// Persist: a pass that fails the same way keeps it, and does not rewrite the status for it.
	writes := statusWrites
	if again := condition(1); again == nil || again.Message != got.Message || !again.LastTransitionTime.Equal(&got.LastTransitionTime) {
		t.Errorf("after a second refused pass: %+v; want the same condition kept", again)
	}
	if statusWrites != writes {
		t.Errorf("a second identical refused pass wrote the status %d more times; want none", statusWrites-writes)
	}

	// Clear: the first full pass with no failure removes it.
	failPodRead = false
	if cleared := condition(1); cleared != nil {
		t.Errorf("after a pass the profile namespace took: %s = %+v; want it removed", profileNamespaceConditionType, cleared)
	}
}

func TestTheConditionMessageIsTheFirstFailureAndACount(t *testing.T) {
	f := profileNamespaceFailuresFrom(withProfileNamespaceFailures(context.Background()))
	if f.message() != "" {
		t.Fatalf("a pass with no failure: %q; want empty", f.message())
	}
	f.add("profile namespace ns-profiles: apply the Role failed: forbidden")
	f.add("profile namespace ns-profiles: read the key failed: timeout")
	f.add("profile namespace ns-profiles: read the key failed: timeout")
	want := "profile namespace ns-profiles: apply the Role failed: forbidden (and 2 more profile-namespace failures this pass)"
	if got := f.message(); got != want {
		t.Errorf("message = %q; want %q", got, want)
	}

	long := profileNamespaceFailuresFrom(withProfileNamespaceFailures(context.Background()))
	long.add(strings.Repeat("x", profileNamespaceMessageMax+50))
	if got := long.message(); len(got) != profileNamespaceMessageMax+len("...") {
		t.Errorf("a long failure gives a message of %d bytes; want it cut to %d plus an ellipsis", len(got), profileNamespaceMessageMax)
	}

	// A multibyte character across the cut is not split: a split one would be
	// stored as U+FFFD and never compare equal, rewriting the status every pass.
	multi := profileNamespaceFailuresFrom(withProfileNamespaceFailures(context.Background()))
	multi.add(strings.Repeat("x", profileNamespaceMessageMax-1) + "é" + strings.Repeat("y", 10))
	if got := multi.message(); !utf8.ValidString(got) || got != strings.Repeat("x", profileNamespaceMessageMax-1)+"..." {
		t.Errorf("a cut through a multibyte character gives %q (valid UTF-8: %v); want the cut before it", got[len(got)-8:], utf8.ValidString(got))
	}

	// Outside Reconcile there is no collector, and adding to it is a no-op.
	var none *profileNamespaceFailures = profileNamespaceFailuresFrom(context.Background())
	none.add("ignored")
	if none.message() != "" {
		t.Error("a nil collector has a message")
	}
}

func TestAParkWritesAFailureButNeverClearsOne(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{}
	now := metav1.Now()
	msg := "profile namespace ns-profiles: apply the Role failed: forbidden"

	// A park that failed writes it.
	if profileNamespaceConditionCurrent(agent, msg, false) {
		t.Fatal("a park that failed reads the absent condition as current")
	}
	setProfileNamespaceCondition(agent, msg, false, now)
	if !profileNamespaceConditionCurrent(agent, msg, false) || !profileNamespaceConditionCurrent(agent, msg, true) {
		t.Fatal("the condition just written is not current")
	}

	// A park with no failure leaves it as it stands; a full pass with none removes it.
	if !profileNamespaceConditionCurrent(agent, "", false) {
		t.Error("a park with no failure would rewrite the status for the condition")
	}
	setProfileNamespaceCondition(agent, "", false, now)
	if meta.FindStatusCondition(agent.Status.Conditions, profileNamespaceConditionType) == nil {
		t.Error("a park with no failure cleared the condition; it never reached most of the sites")
	}
	if profileNamespaceConditionCurrent(agent, "", true) {
		t.Error("a full clean pass reads the present condition as current")
	}
	setProfileNamespaceCondition(agent, "", true, now)
	if c := meta.FindStatusCondition(agent.Status.Conditions, profileNamespaceConditionType); c != nil {
		t.Errorf("a full clean pass left %+v", c)
	}

	// A different failure is a change.
	setProfileNamespaceCondition(agent, msg, true, now)
	if profileNamespaceConditionCurrent(agent, msg+" again", false) {
		t.Error("a different failure reads as current")
	}

	// A spec edit with the same failure refreshes the condition's generation.
	if !profileNamespaceConditionCurrent(agent, msg, false) {
		t.Fatal("the condition just written is not current")
	}
	agent.Generation++
	if profileNamespaceConditionCurrent(agent, msg, false) {
		t.Error("a condition from an older generation reads as current")
	}
}
