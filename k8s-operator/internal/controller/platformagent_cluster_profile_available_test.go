package controller

import (
	"context"
	"fmt"
	"os"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/event"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// chartProfilesTemplatePath is the chart template that renders the cluster
// AgentProfile under profiles.cluster.enabled.
const chartProfilesTemplatePath = "../../../charts/kube-agents/templates/profiles.yaml"

// clusterProfileWithCard is the cluster AgentProfile in namespace, its
// CardPublished condition True or False.
func clusterProfileWithCard(namespace string, published bool) *agentv1alpha1.AgentProfile {
	p := testAgentProfile(namespace, clusterProfileName)
	status, reason := metav1.ConditionFalse, reasonAgentProfileBusConfigPending
	if published {
		status, reason = metav1.ConditionTrue, reasonAgentProfilePublished
	}
	meta.SetStatusCondition(&p.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentProfileConditionCardPublished, Status: status, Reason: reason})
	return &p
}

// clusterProfileAvailableRig is a stored session-route agent beside objs, and
// a reconciler whose status writes go through funcs.
func clusterProfileAvailableRig(t *testing.T, funcs interceptor.Funcs, objs ...client.Object) (*PlatformAgentReconciler, *record.FakeRecorder, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	scheme := setupScheme()
	agent := sessionRouteTestAgent()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent}, objs...)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(funcs).Build()
	rec := record.NewFakeRecorder(16)
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), stored); err != nil {
		t.Fatal(err)
	}
	return &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec}, rec, stored
}

// TestASessionRouteWithoutAClusterProfileIsReportedOnce: on the session route
// with no cluster AgentProfile, ClusterProfileAvailable is False,
// NoClusterProfile, and its message names the refusal and the fix. One Warning
// event over several passes, also when the first write conflicts: the event
// goes out only once the condition is stored.
func TestASessionRouteWithoutAClusterProfileIsReportedOnce(t *testing.T) {
	conflicts := 1
	r, rec, agent := clusterProfileAvailableRig(t, interceptor.Funcs{SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
		if conflicts > 0 {
			conflicts--
			return apierrors.NewConflict(schema.GroupResource{Resource: "platformagents"}, obj.GetName(), nil)
		}
		return c.SubResource(sub).Update(ctx, obj, opts...)
	}})
	ctx := context.Background()
	if err := r.syncClusterProfileAvailable(ctx, agent); err == nil {
		t.Fatal("the conflicting write reported no error")
	}
	// The next pass reads the object as stored: without the condition.
	meta.RemoveStatusCondition(&agent.Status.Conditions, clusterProfileAvailableCondition)
	for i := 0; i < 2; i++ {
		if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}
	c := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition)
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != clusterProfileAvailableReasonNoClusterProfile {
		t.Fatalf("condition %+v, want False %s", c, clusterProfileAvailableReasonNoClusterProfile)
	}
	for _, want := range []string{"profiles.cluster.enabled", "a delegation to it is refused", "AgentProfile named cluster in test-ns that declares the parameters project, location and cluster"} {
		if !strings.Contains(c.Message, want) {
			t.Errorf("message %q doesn't say %q", c.Message, want)
		}
	}
	events := drainEvents(rec)
	if len(events) != 1 || !strings.HasPrefix(events[0], "Warning "+clusterProfileAvailableReasonNoClusterProfile) {
		t.Errorf("events %q over a conflict and two passes, want one Warning %s", events, clusterProfileAvailableReasonNoClusterProfile)
	}
}

// TestClusterProfileAvailableFollowsTheClusterProfilesCard: on the session route the
// condition is True once the cluster profile's card is published, False
// ClusterProfileNotReady while it isn't, and False NoClusterProfile for a
// profile being deleted. Only NoClusterProfile is a Warning event: a card
// that isn't published yet is how every enabled profile starts.
func TestClusterProfileAvailableFollowsTheClusterProfilesCard(t *testing.T) {
	deleting := clusterProfileWithCard("test-ns", true)
	deleting.Finalizers = []string{agentProfileFinalizer}
	deleting.DeletionTimestamp = ptr.To(metav1.Now())
	for _, tc := range []struct {
		name    string
		profile *agentv1alpha1.AgentProfile
		status  metav1.ConditionStatus
		reason  string
		events  int
	}{
		{"card published", clusterProfileWithCard("test-ns", true), metav1.ConditionTrue, clusterProfileAvailableReasonReady, 0},
		{"card not published", clusterProfileWithCard("test-ns", false), metav1.ConditionFalse, clusterProfileAvailableReasonNotReady, 0},
		{"profile being deleted", deleting, metav1.ConditionFalse, clusterProfileAvailableReasonNoClusterProfile, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, rec, agent := clusterProfileAvailableRig(t, interceptor.Funcs{}, tc.profile)
			if err := r.syncClusterProfileAvailable(context.Background(), agent); err != nil {
				t.Fatal(err)
			}
			c := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition)
			if c == nil || c.Status != tc.status || c.Reason != tc.reason {
				t.Fatalf("condition %+v, want %s %s", c, tc.status, tc.reason)
			}
			if events := drainEvents(rec); len(events) != tc.events {
				t.Errorf("events %q, want %d", events, tc.events)
			}
		})
	}
}

// TestClusterProfileAvailableIsAbsentOffTheSessionRoute: the platform route removes a
// condition an earlier session route left, and so does a session route the
// operator holds on platform (no room in TASKS for one session). While the
// operator can't read AgentProfiles the session route leaves the condition as
// it is, and leaving the route removes it all the same: that reads none.
func TestClusterProfileAvailableIsAbsentOffTheSessionRoute(t *testing.T) {
	for _, tc := range []struct {
		name  string
		route func(*agentv1alpha1.PlatformAgent)
	}{
		{"platform route", func(a *agentv1alpha1.PlatformAgent) { a.Spec.Harness.Tuning.DefaultRoute = nil }},
		{"session route held on platform", func(a *agentv1alpha1.PlatformAgent) { a.Status.EffectiveSessionCap = ptr.To(0) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, _, agent := clusterProfileAvailableRig(t, interceptor.Funcs{})
			ctx := context.Background()
			if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
				t.Fatal(err)
			}
			if meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition) == nil {
				t.Fatal("precondition: the session route wrote no condition")
			}
			tc.route(agent)
			if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
				t.Fatal(err)
			}
			if c := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition); c != nil {
				t.Errorf("the condition stays off the session route: %+v", c)
			}
		})
	}

	r, _, agent := clusterProfileAvailableRig(t, interceptor.Funcs{})
	ctx := context.Background()
	if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
		t.Fatal(err)
	}
	// A profile a read would find: left unread, it changes nothing.
	if err := r.Create(ctx, clusterProfileWithCard(agent.Namespace, true)); err != nil {
		t.Fatal(err)
	}
	r.agentProfilesUnreadable = true
	if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition); c == nil || c.Reason != clusterProfileAvailableReasonNoClusterProfile {
		t.Errorf("on the session route with AgentProfiles unreadable the condition is %+v, want it left as it was", c)
	}
	agent.Spec.Harness.Tuning.DefaultRoute = nil
	if err := r.syncClusterProfileAvailable(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(agent.Status.Conditions, clusterProfileAvailableCondition); c != nil {
		t.Errorf("off the session route with AgentProfiles unreadable the condition stays: %+v", c)
	}
}

// TestTheChartsClusterProfileIsTheOneTheConditionReads: the chart renders the
// cluster AgentProfile under the name the condition reads. A rename on one side
// alone would leave the condition reading NoClusterProfile beside a running
// profile.
func TestTheChartsClusterProfileIsTheOneTheConditionReads(t *testing.T) {
	raw, err := os.ReadFile(chartProfilesTemplatePath)
	if err != nil {
		t.Fatal(err)
	}
	if want := fmt.Sprintf("name: {{ %q | quote }}", clusterProfileName); !strings.Contains(string(raw), want) {
		t.Errorf("%s renders no AgentProfile named %q (no %q)", chartProfilesTemplatePath, clusterProfileName, want)
	}
}

// TestTheClusterProfilesCardEnqueuesThePlatformAgent: a change of the cluster
// profile's CardPublished status enqueues the PlatformAgent, which the
// generation-only watch wouldn't: the AgentProfile reconciler writes status.
// A change of reason alone, or another profile's card, doesn't.
func TestTheClusterProfilesCardEnqueuesThePlatformAgent(t *testing.T) {
	held, published := clusterProfileWithCard("test-ns", false), clusterProfileWithCard("test-ns", true)
	otherHeld := clusterProfileWithCard("test-ns", false)
	otherHeld.Name = "tse"
	otherPublished := clusterProfileWithCard("test-ns", true)
	otherPublished.Name = "tse"
	busDown := held.DeepCopy()
	meta.SetStatusCondition(&busDown.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentProfileConditionCardPublished, Status: metav1.ConditionFalse, Reason: reasonAgentProfileBusError})
	p := clusterProfileCardChanged()
	for _, tc := range []struct {
		name     string
		old, new client.Object
		want     bool
	}{
		{"card published", held, published, true},
		{"card withdrawn", published, held, true},
		{"reason alone", held, busDown, false},
		{"another profile's card", otherHeld, otherPublished, false},
	} {
		if got := p.Update(event.UpdateEvent{ObjectOld: tc.old, ObjectNew: tc.new}); got != tc.want {
			t.Errorf("%s: predicate %v, want %v", tc.name, got, tc.want)
		}
	}
}

// TestTheReconcileWritesTheClusterProfileAvailableConditionOnce: through
// Reconcile, a session-route install with no cluster profile gets
// ClusterProfileAvailable False and one Warning event over several passes,
// also after the generation moves, and the platform route removes it.
func TestTheReconcileWritesTheClusterProfileAvailableConditionOnce(t *testing.T) {
	agent := sessionRouteTestAgent()
	r, cl, req := a2aGateTestReconciler(t, agent)
	r.busStreamState = noTasks
	rec := record.NewFakeRecorder(64)
	r.Recorder = rec
	ctx := context.Background()
	reconcileTwice(t, ctx, r, req)

	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(got.Status.Conditions, clusterProfileAvailableCondition); c == nil || c.Reason != clusterProfileAvailableReasonNoClusterProfile {
		t.Fatalf("after Reconcile the condition is %+v, want %s", c, clusterProfileAvailableReasonNoClusterProfile)
	}
	got.Generation++
	if err := cl.Update(ctx, got); err != nil {
		t.Fatal(err)
	}
	reconcileTwice(t, ctx, r, req)
	warnings := 0
	for _, e := range drainEvents(rec) {
		if strings.Contains(e, clusterProfileAvailableReasonNoClusterProfile) {
			warnings++
		}
	}
	if warnings != 1 {
		t.Errorf("%d %s warnings over four passes and a generation change, want one", warnings, clusterProfileAvailableReasonNoClusterProfile)
	}

	if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	got.Spec.Harness.Tuning.DefaultRoute = nil
	if err := cl.Update(ctx, got); err != nil {
		t.Fatal(err)
	}
	reconcileTwice(t, ctx, r, req)
	if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(got.Status.Conditions, clusterProfileAvailableCondition); c != nil {
		t.Errorf("the platform route left the condition: %+v", c)
	}
}
