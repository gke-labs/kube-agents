package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	ctrl "sigs.k8s.io/controller-runtime"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const testProvenancePolicyUID = "5e1f7a90-provenance-policy"

// provenancePolicyCreated is when the fixture's provenance policy and its
// binding were created: a day before the fixture's schedules.
var provenancePolicyCreated = scheduleCreated.Add(-24 * time.Hour)

// migratedMut turns the fixture's schedule into one the Hermes cron import
// made: a user schedule with no creator and both marks.
func migratedMut(s *agentv1alpha1.AgentSchedule) {
	userScheduleMut(false)(s)
	s.Labels[MigratedFromLabel] = MigratedFromHermesCron
	s.Annotations = map[string]string{MigratedJobIDAnnotation: "a1b2c3d4e5f6"}
}

// yieldMigrated renders the yield list as the PlatformAgent reconciler does
// with Off in effect, listing ids under profile, so a migrated schedule's
// Hermes copy reads as standing down. controlled false leaves out the
// PlatformAgent's controller reference.
func yieldMigrated(t *testing.T, f *scheduleFixture, controlled bool, profile string, ids ...string) {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kubeagents-system", UID: "agent-uid"}}
	doc := map[string]any{"version": 2, "yield": []string{}, "mark": []string{},
		"profiles": map[string]any{profile: map[string][]string{"yield": ids, "mark": ids}}}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: hermesCronYieldConfigMapName(agent), Namespace: agent.Namespace},
		Data:       map[string]string{hermesCronYieldKey: string(raw) + "\n"},
	}
	if controlled {
		cm.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	}
	if err := provenanceReader(t, f).Create(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
}

// pinFixtureProfile pins the fixture's profile to a cluster, as an
// install's cluster agent is, so a migrated run on it names one.
func pinFixtureProfile(t *testing.T, f *scheduleFixture) {
	t.Helper()
	c := f.c
	var p agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
		t.Fatal(err)
	}
	p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
	if err := c.Update(context.Background(), &p); err != nil {
		t.Fatal(err)
	}
}

// hermesCronOffInEffect sets the fixture's PlatformAgent as the off-switch
// leaves it with Off in effect: spec.schedules.hermesCron Disabled, taken
// effect, and the HermesCron condition at reason.
func hermesCronOffInEffect(t *testing.T, f *scheduleFixture, reason string) {
	t.Helper()
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &agent); err != nil {
		t.Fatal(err)
	}
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{HermesCron: hermesCronOff}
	agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{OffSinceGeneration: 1}
	status := metav1.ConditionTrue
	if reason != reasonHermesCronOff {
		status = metav1.ConditionFalse
	}
	apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: hermesCronConditionType, Status: status, Reason: reason, Message: "test"})
	if err := f.c.Update(context.Background(), &agent); err != nil {
		t.Fatal(err)
	}
}

// provenanceReader is the fixture's API reader, for editing the provenance
// policy or its binding in place.
func provenanceReader(t *testing.T, f *scheduleFixture) client.Client {
	t.Helper()
	c, ok := f.r.APIReader.(client.Client)
	if !ok {
		t.Fatal("the fixture's API reader can't be written")
	}
	return c
}

func deleteProvenanceBinding(t *testing.T, f *scheduleFixture) {
	t.Helper()
	b := &admissionregistrationv1.ValidatingAdmissionPolicyBinding{ObjectMeta: metav1.ObjectMeta{Name: agentScheduleProvenancePolicyName}}
	if err := provenanceReader(t, f).Delete(context.Background(), b); err != nil {
		t.Fatal(err)
	}
}

// The import's marks are the strings the provenance policy keeps to the
// operator.
func TestTheMigrationMarksAreThePolicysVariables(t *testing.T) {
	policy, _ := shippedProvenancePolicy(t)
	want := map[string]string{"fromLabel": "'" + MigratedFromLabel + "'", "jobAnnotation": "'" + MigratedJobIDAnnotation + "'"}
	for _, v := range policy.Spec.Variables {
		if w, ok := want[v.Name]; ok {
			if normalizeCEL(v.Expression) != w {
				t.Errorf("the shipped policy's %s is %s, not %s", v.Name, v.Expression, w)
			}
			delete(want, v.Name)
		}
	}
	if len(want) != 0 {
		t.Fatalf("the shipped policy has no %v", want)
	}
}

// A migrated schedule within the limits, created under the provenance policy
// in force, is admitted with no creator and fires at its slots like a
// built-in: Accepted=True ScheduleValid, submitted under the migrated trigger
// origin with no creator, no report stream and no script. Once the policy is
// missing or loosened it reads ProvenancePolicyMissing in the same pass and
// sends nothing more, and fires again once the policy is back.
func TestAMigratedScheduleFiresOnlyWhileTheProvenancePolicyHolds(t *testing.T) {
	f := newScheduleFixture(t, migratedMut)
	yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
	hermesCronOffInEffect(t, f, reasonHermesCronOff)
	f.at(t, hourAt(0, 45))
	cond := acceptedOf(t, f)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != agentScheduleReasonValid || !strings.Contains(cond.Message, "migrated") {
		t.Fatalf("Accepted = %+v, want True/%s saying it was admitted as migrated", cond, agentScheduleReasonValid)
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends before its slot = %v", f.gw.sends)
	}
	f.at(t, hourAt(1, 0))
	if len(f.gw.subs) != 1 {
		t.Fatalf("at its slot: %d submissions, want 1", len(f.gw.subs))
	}
	w := f.gw.subs[0]
	if w.Trigger.Origin != scheduleTriggerOriginMigrated || w.Trigger.Name != "schedule/"+f.key.Name || w.Trigger.Stream != "" || w.Trigger.Script != "" || w.Creator != nil ||
		w.Schedule.Namespace != f.key.Namespace || w.Schedule.Name != f.key.Name || w.Prompt == "" || w.Profile != "fleet-audit" {
		t.Fatalf("submission = %+v, want trigger schedule/%s origin migrated, no stream, script or creator", w, f.key.Name)
	}

	deleteProvenanceBinding(t, f)
	f.at(t, hourAt(1, 30))
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != agentScheduleReasonProvenancePolicyMissing {
		t.Fatalf("with the binding gone: Accepted = %+v, want False/%s", cond, agentScheduleReasonProvenancePolicyMissing)
	}
	f.at(t, hourAt(2, 0))
	if len(f.gw.subs) != 1 {
		t.Fatalf("with the binding gone: %d submissions, want still 1", len(f.gw.subs))
	}

	_, binding := shippedProvenancePolicy(t)
	binding.CreationTimestamp = metav1.NewTime(provenancePolicyCreated)
	if err := provenanceReader(t, f).Create(context.Background(), binding); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(2, 30))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonValid {
		t.Fatalf("with the binding back: Accepted = %+v, want %s", cond, agentScheduleReasonValid)
	}
}

// The policy is checked again immediately before each submit: lost between
// the pass's admission and the submit, the run isn't sent, the slot is
// dropped, and the schedule reads ProvenancePolicyMissing.
func TestAMigratedRunIsNotSubmittedIfThePolicyGoesBeforeTheSubmit(t *testing.T) {
	f := newScheduleFixture(t, migratedMut)
	f.at(t, hourAt(0, 45))
	reads := 0
	base := f.r.APIReader
	f.r.APIReader = interceptor.NewClient(base.(client.WithWatch), interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
		if _, ok := obj.(*admissionregistrationv1.ValidatingAdmissionPolicyBinding); ok {
			reads++
			if reads > 1 { // the admission's read passes; the one before the submit doesn't
				return apierrors.NewNotFound(schema.GroupResource{Group: "admissionregistration.k8s.io", Resource: "validatingadmissionpolicybindings"}, key.Name)
			}
		}
		return c.Get(ctx, key, obj, opts...)
	}})
	f.at(t, hourAt(1, 0))
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends = %v, want none: the policy went before the submit", f.gw.sends)
	}
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonProvenancePolicyMissing || !strings.Contains(cond.Message, "wasn't submitted") {
		t.Fatalf("Accepted = %+v, want %s saying the run wasn't submitted", cond, agentScheduleReasonProvenancePolicyMissing)
	}
	if s := f.get(t); s.Status.PendingSlot != nil {
		t.Fatalf("the slot is still pending: %+v", s.Status.PendingSlot)
	}
}

// A run-now on an admitted migrated schedule (which only the operator or an
// admin may set, under the provenance policy) starts a run, as on a built-in.
func TestAMigratedSchedulesRunNowStartsARun(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
	})
	yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
	hermesCronOffInEffect(t, f, reasonHermesCronOff)
	f.at(t, hourAt(0, 45))
	if len(f.gw.origins) != 1 || f.gw.origins[0] != scheduleTriggerOriginMigrated {
		t.Fatalf("origins = %v, want one migrated run", f.gw.origins)
	}
	if s := f.get(t); s.Status.LastHandledRunNow != "tok-1" {
		t.Fatalf("the token wasn't handled: %+v", s.Status)
	}
}

// A migrated schedule doesn't need the creator policy: it names no creator.
func TestAMigratedScheduleIsAdmittedWithoutTheCreatorPolicy(t *testing.T) {
	f := newScheduleFixture(t, migratedMut)
	f.r.CreatorPolicySignalled = func() bool { return false }
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonValid {
		t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonValid)
	}
}

// A creatorless schedule with only one mark, a mark of another value, or an
// empty job id is no migrated schedule: it needs adoption, as before, whether
// or not the provenance policy is in place.
func TestACreatorlessScheduleWithoutBothMarksNeedsAdoption(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
	}{
		{"label only", func(s *agentv1alpha1.AgentSchedule) { delete(s.Annotations, MigratedJobIDAnnotation) }},
		{"job id only", func(s *agentv1alpha1.AgentSchedule) { delete(s.Labels, MigratedFromLabel) }},
		{"label of another value", func(s *agentv1alpha1.AgentSchedule) { s.Labels[MigratedFromLabel] = "elsewhere" }},
		{"empty job id", func(s *agentv1alpha1.AgentSchedule) { s.Annotations[MigratedJobIDAnnotation] = "" }},
	} {
		for _, policy := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s, policy in place %t", tc.name, policy), func(t *testing.T) {
				f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
					migratedMut(s)
					tc.mutate(s)
				})
				if !policy {
					deleteProvenanceBinding(t, f)
				}
				f.at(t, hourAt(0, 45))
				f.at(t, hourAt(1, 0))
				if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonNeedsAdoption {
					t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonNeedsAdoption)
				}
				if len(f.gw.sends) != 0 {
					t.Fatalf("sends = %v, want none", f.gw.sends)
				}
			})
		}
	}
}

// A schedule with a creator is its creator's, marks or not: it goes through
// the creator policy, not the provenance policy.
func TestAMarkedScheduleWithACreatorIsItsCreators(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Labels[MigratedFromLabel] = MigratedFromHermesCron
		s.Annotations[MigratedJobIDAnnotation] = "a1b2c3d4e5f6"
	})
	deleteProvenanceBinding(t, f)
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred || strings.Contains(cond.Message, "migrated") {
		t.Fatalf("Accepted = %+v, want admitted on its creator", cond)
	}
	f.r.CreatorPolicySignalled = func() bool { return false }
	f.at(t, hourAt(0, 50))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonCreatorPolicyMissing {
		t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonCreatorPolicyMissing)
	}
}

// The policy checks writes, not what is stored: a schedule marked before the
// policy and its binding were in force (an install before the policy shipped,
// or before its current copy), or within the moment the API server takes to
// start enforcing them, could have been marked by anyone. It needs adoption.
func TestAScheduleMarkedBeforeTheProvenancePolicyNeedsAdoption(t *testing.T) {
	for _, tc := range []struct {
		name     string
		policy   time.Time
		binding  time.Time
		admitted bool
	}{
		{"both a day before", provenancePolicyCreated, provenancePolicyCreated, true},
		{"policy after", scheduleCreated.Add(time.Hour), provenancePolicyCreated, false},
		{"binding after", provenancePolicyCreated, scheduleCreated.Add(time.Hour), false},
		{"binding within the enforcement lag", provenancePolicyCreated, scheduleCreated.Add(-provenancePolicyEnforcementLag / 2), false},
		{"binding exactly the lag before", provenancePolicyCreated, scheduleCreated.Add(-provenancePolicyEnforcementLag), false},
		{"binding just past the lag", provenancePolicyCreated, scheduleCreated.Add(-provenancePolicyEnforcementLag - time.Second), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, migratedMut)
			c := provenanceReader(t, f)
			ctx := context.Background()
			var p admissionregistrationv1.ValidatingAdmissionPolicy
			var b admissionregistrationv1.ValidatingAdmissionPolicyBinding
			key := client.ObjectKey{Name: agentScheduleProvenancePolicyName}
			if err := c.Get(ctx, key, &p); err != nil {
				t.Fatal(err)
			}
			if err := c.Get(ctx, key, &b); err != nil {
				t.Fatal(err)
			}
			p.CreationTimestamp, b.CreationTimestamp = metav1.NewTime(tc.policy), metav1.NewTime(tc.binding)
			if err := c.Update(ctx, &p); err != nil {
				t.Fatal(err)
			}
			if err := c.Update(ctx, &b); err != nil {
				t.Fatal(err)
			}
			f.at(t, hourAt(0, 45))
			cond := acceptedOf(t, f)
			want := agentScheduleReasonNeedsAdoption
			if tc.admitted {
				want = agentScheduleReasonValid
			}
			if cond == nil || cond.Reason != want {
				t.Fatalf("Accepted = %+v, want %s", cond, want)
			}
			if !tc.admitted && !strings.Contains(cond.Message, "created before the provenance policy") {
				t.Fatalf("message = %q", cond.Message)
			}
		})
	}
}

// An admitted migrated schedule takes a place under the cap, since it will
// run: 31 of them ahead of a stamped schedule, plus one stamped one, push it
// over. A migrated schedule is capped too.
func TestTheCapCountsAdmittedMigratedSchedules(t *testing.T) {
	f, mk := capFixture(t)
	pinFixtureProfile(t, f)
	for i := range 31 {
		mk(fmt.Sprintf("m%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), migratedMut)
	}
	f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("with 31 ahead: Accepted = %+v, want admitted", cond)
	}
	mk("s00", "kubeagents-system", scheduleCreated.Add(-time.Minute), nil)
	f.at(t, hourAt(1, 50))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded {
		t.Fatalf("with 32 ahead, 31 migrated: Accepted = %+v, want %s", cond, agentScheduleReasonUserLimitExceeded)
	}

	// The newest migrated one, m30, has 30 migrated and one stamped ahead.
	f.key.Name = "m30"
	f.at(t, hourAt(1, 55))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonValid {
		t.Fatalf("m30 with 31 ahead: Accepted = %+v, want admitted", cond)
	}
	mk("s01", "kubeagents-system", scheduleCreated.Add(-2*time.Minute), nil)
	f.at(t, hourAt(2, 0))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded {
		t.Fatalf("m30 with 32 ahead: Accepted = %+v, want %s", cond, agentScheduleReasonUserLimitExceeded)
	}
}

// A user schedule whose place under the cap counted migrated schedules by the
// provenance policy is retried, since nothing watches the policy and the
// neighbours' own move to ProvenancePolicyMissing is a status write the
// sibling watch doesn't follow. Kept out by 32 admitted migrated schedules, it
// is retried; once the policy goes, the retry admits it, and it is still
// retried, since the policy coming back would push it out again. One whose
// neighbours are all stamped never reads the policy and isn't retried.
func TestAScheduleCappedByMigratedNeighboursIsRetried(t *testing.T) {
	retried := func(t *testing.T, res ctrl.Result, what string, want bool) {
		t.Helper()
		if got := res.RequeueAfter > 0 && res.RequeueAfter <= creatorPolicyRetry; got != want {
			t.Fatalf("%s: RequeueAfter = %s, want retried = %t", what, res.RequeueAfter, want)
		}
	}
	t.Run("migrated neighbours with no cluster target take no place", func(t *testing.T) {
		// Refused (ProfileTierDisallowed): they never run, so they don't cap
		// the stamped schedule.
		f, mk := capFixture(t)
		for i := range 32 {
			mk(fmt.Sprintf("m%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), migratedMut)
		}
		f.at(t, hourAt(1, 45))
		if cond := acceptedOf(t, f); cond == nil || cond.Reason == agentScheduleReasonUserLimitExceeded {
			t.Fatalf("with 32 unrunnable migrated ahead: Accepted = %+v, want not capped", cond)
		}
	})
	t.Run("migrated neighbours", func(t *testing.T) {
		f, mk := capFixture(t)
		pinFixtureProfile(t, f)
		for i := range 32 {
			mk(fmt.Sprintf("m%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), migratedMut)
		}
		res := f.at(t, hourAt(1, 45))
		if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded {
			t.Fatalf("with 32 migrated ahead: Accepted = %+v, want %s", cond, agentScheduleReasonUserLimitExceeded)
		}
		retried(t, res, "kept out by migrated neighbours", true)

		deleteProvenanceBinding(t, f)
		res = f.at(t, hourAt(1, 47))
		if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
			t.Fatalf("policy gone: Accepted = %+v, want admitted", cond)
		}
		retried(t, res, "admitted while the migrated neighbours don't count", true)
	})
	t.Run("stamped neighbours only", func(t *testing.T) {
		f, mk := capFixture(t)
		for i := range 31 {
			mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
		}
		res := f.at(t, hourAt(1, 45))
		if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
			t.Fatalf("Accepted = %+v, want admitted", cond)
		}
		retried(t, res, "no migrated neighbour", false)
	})
}

// The same from the other side: a migrated schedule kept out by stamped
// neighbours counted under the creator policy, which it doesn't need itself,
// is retried, so it is admitted within the retry once that policy goes.
func TestAMigratedScheduleCappedByStampedNeighboursIsRetried(t *testing.T) {
	f, mk := capFixture(t)
	pinFixtureProfile(t, f)
	for i := range 32 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	mk("m-new", "kubeagents-system", scheduleCreated.Add(2*time.Hour), migratedMut)
	f.key.Name = "m-new"
	res := f.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserLimitExceeded {
		t.Fatalf("with 32 stamped ahead: Accepted = %+v, want %s", cond, agentScheduleReasonUserLimitExceeded)
	}
	if res.RequeueAfter <= 0 || res.RequeueAfter > creatorPolicyRetry {
		t.Fatalf("kept out by stamped neighbours: RequeueAfter = %s, want within %s", res.RequeueAfter, creatorPolicyRetry)
	}
	f.r.CreatorPolicySignalled = func() bool { return false }
	f.at(t, hourAt(1, 47))
	// Admitted, a migrated schedule is accepted and fires (acceptMigrated).
	if cond := acceptedOf(t, f); cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != agentScheduleReasonValid {
		t.Fatalf("creator policy gone: Accepted = %+v, want True/%s (admitted)", cond, agentScheduleReasonValid)
	}
}

// A migrated schedule that isn't admitted takes no place: not while the
// provenance policy is missing, and not one marked before it.
func TestTheCapDoesNotCountMigratedSchedulesNotAdmitted(t *testing.T) {
	for _, tc := range []struct {
		name  string
		setup func(*testing.T, *scheduleFixture)
		older time.Time
	}{
		{"the provenance policy missing", deleteProvenanceBinding, scheduleCreated},
		{"marked before the policy", func(*testing.T, *scheduleFixture) {}, provenancePolicyCreated.Add(-time.Hour)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f, mk := capFixture(t)
			for i := range 31 {
				mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
			}
			mk("m-junk", "kubeagents-system", tc.older, migratedMut)
			tc.setup(t, f)
			f.at(t, hourAt(1, 45))
			if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
				t.Fatalf("Accepted = %+v, want admitted: the migrated schedule took a place", cond)
			}
		})
	}
}

// A schedule marked before the provenance policy existed (an install from
// before the policy shipped) stays unadmitted after the upgrade that installs
// the policy: it reads NeedsAdoption at every pass, fires nothing at its
// slots or on a run-now, and never resolves to its profile's unattended tier.
func TestAScheduleMarkedBeforeAnUpgradeNeverResolvesToUnattended(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
	})
	f.r.Recorder = record.NewFakeRecorder(16)
	// Before the upgrade: no policy at all.
	c := provenanceReader(t, f)
	ctx := context.Background()
	deleteProvenanceBinding(t, f)
	if err := c.Delete(ctx, &admissionregistrationv1.ValidatingAdmissionPolicy{ObjectMeta: metav1.ObjectMeta{Name: agentScheduleProvenancePolicyName}}); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonProvenancePolicyMissing {
		t.Fatalf("before the upgrade: Accepted = %+v, want %s", cond, agentScheduleReasonProvenancePolicyMissing)
	}
	// The upgrade installs the policy and its binding after the schedule.
	installed := scheduleCreated.Add(2 * time.Hour)
	p, b := shippedProvenancePolicy(t)
	p.UID = testProvenancePolicyUID
	p.CreationTimestamp, b.CreationTimestamp = metav1.NewTime(installed), metav1.NewTime(installed)
	if err := c.Create(ctx, p); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, b); err != nil {
		t.Fatal(err)
	}
	for _, at := range []time.Time{hourAt(3, 0), hourAt(4, 0), hourAt(5, 0), hourAt(23, 0)} {
		f.at(t, at)
		cond := acceptedOf(t, f)
		if cond == nil || cond.Reason != agentScheduleReasonNeedsAdoption || strings.Contains(cond.Message, "unattended") {
			t.Fatalf("at %s after the upgrade: Accepted = %+v, want %s", at.Format(time.Kitchen), cond, agentScheduleReasonNeedsAdoption)
		}
	}
	if len(f.gw.sends) != 0 {
		t.Fatalf("sends = %v, want none", f.gw.sends)
	}
}

// A job paused in Hermes, or read in another time zone, waits for adoption
// even once someone resumes its schedule: resuming must not run a job its
// owner paused, or one that would fire at another hour, at the unattended
// tier. Neither takes a place under the cap.
func TestAMigratedJobThatWaitsForAdoptionIsNotAdmittedWhenResumed(t *testing.T) {
	for _, tc := range []struct {
		name, key, value, why string
	}{
		{"paused in Hermes", MigratedPausedAnnotation, "true", "paused in Hermes"},
		{"another time zone", MigratedTimezoneAnnotation, "America/Toronto", MigratedNonUTCReason},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				migratedMut(s)
				s.Annotations[tc.key] = tc.value
				s.Spec.Suspend = false // resumed by someone after the import
			})
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonNeedsAdoption || !strings.Contains(cond.Message, tc.why) {
				t.Fatalf("Accepted = %+v, want %s saying %q", cond, agentScheduleReasonNeedsAdoption, tc.why)
			}
			if len(f.gw.sends) != 0 {
				t.Fatalf("sends = %v, want none", f.gw.sends)
			}

			g, mk := capFixture(t)
			for i := range 31 {
				mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
			}
			mk("m-waiting", "kubeagents-system", scheduleCreated.Add(-time.Minute), func(s *agentv1alpha1.AgentSchedule) {
				migratedMut(s)
				s.Annotations[tc.key] = tc.value
			})
			g.at(t, hourAt(1, 45))
			if cond := acceptedOf(t, g); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
				t.Fatalf("Accepted = %+v, want admitted: the waiting migrated schedule took a place", cond)
			}
		})
	}
}

// A job whose delivery the import couldn't carry over doesn't wait for
// adoption: it runs store-only, or to the home channel, with its original
// record kept for a later release (#10780). So it is admitted like any
// migrated job, its store-only marks included, and takes a place.
func TestAMigratedJobWithAnUncarriedDeliveryIsAdmitted(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Annotations[MigratedDeliverAnnotation] = "telegram:12345"
		s.Annotations[MigratedStoreOnlyAnnotation] = "uncarried-delivery"
		s.Annotations[MigratedOriginalSHA256Annotation] = strings.Repeat("a", 64)
		s.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryLocal
	})
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason == agentScheduleReasonNeedsAdoption || migratedWaitsForAdoption(f.get(t)) != "" {
		t.Fatalf("Accepted = %+v, want admitted, not waiting for adoption", cond)
	}
}

// A migrated schedule runs at its profile's unattended tier, so a profile
// that doesn't allow it refuses the schedule, which takes no place.
func TestAMigratedScheduleNeedsAProfileAllowingUnattended(t *testing.T) {
	f := newScheduleFixture(t, migratedMut, agentv1alpha1.AgentProfileTierRead)
	f.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, f); cond == nil || cond.Reason != agentScheduleReasonProfileDisallowed {
		t.Fatalf("Accepted = %+v, want %s", cond, agentScheduleReasonProfileDisallowed)
	}
	// A stamped schedule on the same profile is admitted: it runs at its
	// creator's tier, resolved when it fires.
	g := newScheduleFixture(t, userScheduleMut(true), agentv1alpha1.AgentProfileTierRead)
	g.at(t, hourAt(0, 45))
	if cond := acceptedOf(t, g); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("stamped: Accepted = %+v, want %s", cond, agentScheduleReasonUserDeferred)
	}

	h, mk := capFixture(t)
	read := testAgentProfile("kubeagents-system", "read-only", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
	})
	if err := h.c.Create(context.Background(), &read); err != nil {
		t.Fatal(err)
	}
	for i := range 31 {
		mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
	}
	mk("m-read", "kubeagents-system", scheduleCreated.Add(-time.Minute), func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Spec.ProfileRef.Name = "read-only"
	})
	h.at(t, hourAt(1, 45))
	if cond := acceptedOf(t, h); cond == nil || cond.Reason != agentScheduleReasonUserDeferred {
		t.Fatalf("Accepted = %+v, want admitted: the migrated schedule on a read-only profile took a place", cond)
	}
}

// Nothing watches the provenance policy: a migrated schedule waiting on it is
// retried, and so is an admitted one, so the policy's loss is seen within the
// retry. A stamped schedule that is admitted isn't retried for it.
func TestMigratedSchedulesAreRetriedForTheProvenancePolicy(t *testing.T) {
	f := newScheduleFixture(t, migratedMut)
	if res := f.at(t, hourAt(0, 45)); res.RequeueAfter <= 0 || res.RequeueAfter > creatorPolicyRetry {
		t.Fatalf("admitted migrated: RequeueAfter = %s, want within %s", res.RequeueAfter, creatorPolicyRetry)
	}
	deleteProvenanceBinding(t, f)
	if res := f.at(t, hourAt(0, 47)); res.RequeueAfter <= 0 || res.RequeueAfter > creatorPolicyRetry {
		t.Fatalf("policy missing: RequeueAfter = %s, want within %s", res.RequeueAfter, creatorPolicyRetry)
	}
	g := newScheduleFixture(t, userScheduleMut(true))
	if res := g.at(t, hourAt(0, 45)); res.RequeueAfter != 0 {
		t.Fatalf("admitted stamped: RequeueAfter = %s, want none", res.RequeueAfter)
	}
}

// I-1020's transition: an admitted migrated schedule whose Hermes cron copy
// still runs reads Accepted=True ScheduleValid (so the yield list can stand
// that copy down) but submits nothing, and says so on Submitted. It submits
// once its job is in the yield list the PlatformAgent controls, and from the
// release that removes Hermes cron whatever the list says.
func TestAMigratedScheduleIsHeldWhileItsHermesCopyRuns(t *testing.T) {
	held := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.subs) != 0 {
			t.Fatalf("submitted %d runs while the Hermes copy runs", len(f.gw.subs))
		}
		if c := acceptedOf(t, f); c == nil || c.Status != metav1.ConditionTrue || c.Reason != agentScheduleReasonValid {
			t.Fatalf("Accepted = %+v, want True/%s so the job can yield", c, agentScheduleReasonValid)
		}
		c := apimeta.FindStatusCondition(f.get(t).Status.Conditions, agentv1alpha1.AgentScheduleConditionSubmitted)
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonHermesStillRunning {
			t.Fatalf("Submitted = %+v, want False/%s", c, agentScheduleReasonHermesStillRunning)
		}
	}
	fires := func(t *testing.T, f *scheduleFixture) {
		t.Helper()
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		if len(f.gw.subs) != 1 || f.gw.subs[0].Trigger.Origin != scheduleTriggerOriginMigrated {
			t.Fatalf("submissions = %+v, want one migrated run", f.gw.subs)
		}
	}
	t.Run("Off not in effect: no yield list, held", func(t *testing.T) {
		held(t, newScheduleFixture(t, migratedMut))
	})
	t.Run("Off in effect, its job not listed: held", func(t *testing.T) {
		f := newScheduleFixture(t, migratedMut)
		yieldMigrated(t, f, true, "fleet-audit", "another-job")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("listed, but Off not in effect (a stale list): held", func(t *testing.T) {
		f := newScheduleFixture(t, migratedMut)
		yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
		held(t, f)
	})
	for _, reason := range []string{reasonHermesCronYieldUnreadable, reasonHermesCronYieldNotApplied, reasonHermesCronImagesOverridden} {
		t.Run("listed, but nothing yields ("+reason+"): held", func(t *testing.T) {
			f := newScheduleFixture(t, migratedMut)
			yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
			hermesCronOffInEffect(t, f, reason)
			held(t, f)
		})
	}
	t.Run("listed under another profile: held", func(t *testing.T) {
		f := newScheduleFixture(t, migratedMut)
		yieldMigrated(t, f, true, "cluster", "a1b2c3d4e5f6")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("a list the PlatformAgent doesn't control: held", func(t *testing.T) {
		f := newScheduleFixture(t, migratedMut)
		yieldMigrated(t, f, false, "fleet-audit", "a1b2c3d4e5f6")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		held(t, f)
	})
	t.Run("its job listed: submitted", func(t *testing.T) {
		f := newScheduleFixture(t, migratedMut)
		yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
		hermesCronOffInEffect(t, f, reasonHermesCronOff)
		fires(t, f)
	})
	t.Run("the removal release, the install no longer held: submitted with no list", func(t *testing.T) {
		savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
		t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
		hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
		f := newScheduleFixture(t, migratedMut)
		var a agentv1alpha1.PlatformAgent
		if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
			t.Fatal(err)
		}
		a.Status.HermesCron = &agentv1alpha1.HermesCronStatus{Remaining: ptr.To(int32(0))}
		if err := f.c.Update(context.Background(), &a); err != nil {
			t.Fatal(err)
		}
		fires(t, f)
	})
	t.Run("the release before removal: held", func(t *testing.T) {
		savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
		t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
		hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.69.3" }
		held(t, newScheduleFixture(t, migratedMut))
	})
}

// A migrated run gets no report credential, so the gateway refuses one whose
// route names no cluster. Such a schedule isn't admitted: admitted, it would
// stand its Hermes copy down and run nowhere; not admitted, it never yields
// and Hermes keeps running it. The gateway's two routes to a cluster are the
// profile's pin, or a profile that takes a target with the run naming all of
// project, location and cluster.
func TestAMigratedScheduleIsAdmittedOnlyWithAClusterTarget(t *testing.T) {
	pinned := &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
	takesTarget := []agentv1alpha1.AgentProfileParameter{{Name: "project"}, {Name: "location"}, {Name: "cluster"}}
	full := map[string]string{"project": "p1", "location": "us-east1", "cluster": "prod"}
	for _, tc := range []struct {
		name    string
		ref     *agentv1alpha1.AgentProfileClusterRef
		params  []agentv1alpha1.AgentProfileParameter
		yield   bool
		sched   map[string]string
		problem string
	}{
		{"pinned, no target named", pinned, nil, false, nil, ""},
		{"pinned, its own cluster named", pinned, nil, false, full, ""},
		{"pinned, another cluster named", pinned, nil, false, map[string]string{"project": "p1", "location": "us-east1", "cluster": "dev"}, "names another target"},
		{"takes a target, all three named", nil, takesTarget, false, full, ""},
		{"takes a target, cluster alone", nil, takesTarget, false, map[string]string{"cluster": "prod"}, "doesn't name all of"},
		{"takes a target, none named", nil, takesTarget, false, nil, "doesn't name all of"},
		{"no pin and no target", nil, nil, false, full, "doesn't declare the schedule's parameter"},
		{"no pin and no target, none named", nil, nil, false, nil, "doesn't take a cluster target"},
		{"project-shaped", nil, []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}}, false, map[string]string{"project": "p1"}, "doesn't take a cluster target"},
		{"takes a target but yields to a pinned profile", nil, takesTarget, true, full, "yieldToPinned"},
		// The gateway's parameter check (checkDeclaredParameters).
		{"pinned, a required parameter the import doesn't name", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "namespace", Required: true}}, false, nil, "requires parameter \"namespace\""},
		{"pinned, an optional parameter unnamed", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "namespace"}}, false, nil, ""},
		{"pinned, a parameter the profile doesn't declare", pinned, nil, false, map[string]string{"namespace": "x"}, "doesn't declare the schedule's parameter \"namespace\""},
		{"pinned, its target parameters required, none named (the pin fills them)", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}, {Name: "location", Required: true}, {Name: "cluster", Required: true}}, false, nil, ""},
		{"pinned, an empty target value", pinned, nil, false, map[string]string{"project": ""}, "isn't one the gateway takes"},
		{"pinned, an empty required value", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "namespace", Required: true}}, false, map[string]string{"namespace": ""}, "isn't one the gateway takes"},
		{"pinned, a value with a slash", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "namespace"}}, false, map[string]string{"namespace": "a/b"}, "isn't one the gateway takes"},
		{"pinned, its pin value outside the grammar", &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "bad/name"}, nil, false, nil, "pin filled in"},
		{"pinned, over the parameter cap once the pin fills the target", pinned, manyDeclared(14), false, manyNamed(14), "pin filled in"},
		{"pinned, its own full target named", pinned, nil, false, full, ""},
		{"pinned with required target parameters, a partial target named", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}, {Name: "location", Required: true}, {Name: "cluster", Required: true}}, false, map[string]string{"project": "p1"}, "requires parameter"},
		{"pinned, a value starting with a dash", pinned, []agentv1alpha1.AgentProfileParameter{{Name: "namespace"}}, false, map[string]string{"namespace": "-x"}, "isn't one the gateway takes"},
		{"takes a target, all three named, another required one missing", nil, append(slices.Clone(takesTarget), agentv1alpha1.AgentProfileParameter{Name: "namespace", Required: true}), false, full, "requires parameter"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: "fleet-audit"}}
			p.Spec.ClusterRef, p.Spec.Parameters, p.Spec.YieldToPinned = tc.ref, tc.params, tc.yield
			got := migratedClusterProblem(p, tc.sched)
			if (tc.problem == "") != (got == "") || !strings.Contains(got, tc.problem) {
				t.Fatalf("problem = %q, want one containing %q", got, tc.problem)
			}
		})
	}
	t.Run("through the reconciler: no cluster target, not accepted and never yields", func(t *testing.T) {
		f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
			migratedMut(s)
			s.Spec.Parameters = map[string]string{"project": "p1"}
		})
		// A profile that takes a target, named only in part: the parameters
		// pass, and the run names no cluster.
		var p agentv1alpha1.AgentProfile
		if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "fleet-audit"}, &p); err != nil {
			t.Fatal(err)
		}
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "project"}, {Name: "location"}, {Name: "cluster"}}
		if err := f.c.Update(context.Background(), &p); err != nil {
			t.Fatal(err)
		}
		yieldMigrated(t, f, true, "fleet-audit", "a1b2c3d4e5f6")
		f.at(t, hourAt(0, 45))
		f.at(t, hourAt(1, 0))
		c := acceptedOf(t, f)
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != agentScheduleReasonProfileDisallowed || !strings.Contains(c.Message, "must name a cluster") {
			t.Fatalf("Accepted = %+v, want False/%s naming the missing cluster", c, agentScheduleReasonProfileDisallowed)
		}
		if hermesCronScheduleFires(f.get(t)) {
			t.Fatal("a schedule with no cluster target reads as firing, so its Hermes copy would yield")
		}
		if len(f.gw.subs) != 0 {
			t.Fatalf("submitted %d runs with no cluster target", len(f.gw.subs))
		}
	})
}

// The parameter bounds admission copies are the gateway's own (a2a/lib
// payload.go): the operator can't import it, so the source is read.
func TestTheMigratedParameterBoundsAreTheGateways(t *testing.T) {
	src, err := os.ReadFile("../../../a2a/lib/payload.go")
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{
		fmt.Sprintf("TaskParametersMax        = %d", migratedParamsMax),
		fmt.Sprintf("TaskParameterValueMaxLen = %d", migratedParamValueMaxLen),
		"TaskParameterNameRE = regexp.MustCompile(`" + migratedParamNameRE.String() + "`)",
		"taskParameterValue  = regexp.MustCompile(`" + migratedParamValueRE.String() + "`)",
	} {
		if !strings.Contains(string(src), want) {
			t.Errorf("a2a/lib/payload.go no longer holds %s", want)
		}
	}
}

func manyDeclared(n int) []agentv1alpha1.AgentProfileParameter {
	out := make([]agentv1alpha1.AgentProfileParameter, n)
	for i := range out {
		out[i] = agentv1alpha1.AgentProfileParameter{Name: fmt.Sprintf("p%d", i)}
	}
	return out
}

func manyNamed(n int) map[string]string {
	out := map[string]string{}
	for i := range n {
		out[fmt.Sprintf("p%d", i)] = "v"
	}
	return out
}

// A parameter refusal reads as one, through the reconciler, not as a
// missing cluster.
func TestAMigratedParameterRefusalSaysSo(t *testing.T) {
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Spec.Parameters = map[string]string{"namespace": "a/b"}
	})
	pinFixtureProfile(t, f)
	f.at(t, hourAt(0, 45))
	c := acceptedOf(t, f)
	if c == nil || c.Reason != agentScheduleReasonProfileDisallowed || !strings.Contains(c.Message, "the gateway would refuse a migrated run's parameters") || strings.Contains(c.Message, "must name a cluster") {
		t.Fatalf("Accepted = %+v, want the parameters refusal", c)
	}
}

// At the removal release a migrated schedule runs with no yield list only on
// an install no longer held on Hermes cron (status.hermesCron.remaining set
// to 0). Held (remaining unset, or above 0), the job still runs on Hermes, so
// the schedule keeps waiting for its job in the yield list, and a stopped one
// that resumes there never runs alongside it.
func TestAtRemovalAHeldInstallStillHoldsMigratedSchedules(t *testing.T) {
	savedRemoval, savedThis := hermesCronRemovalSince, hermesCronThisRelease
	t.Cleanup(func() { hermesCronRemovalSince, hermesCronThisRelease = savedRemoval, savedThis })
	hermesCronRemovalSince, hermesCronThisRelease = "0.70.0", func() string { return "0.70.0" }
	remaining := func(n *int32) func(*testing.T, *scheduleFixture) {
		return func(t *testing.T, f *scheduleFixture) {
			var a agentv1alpha1.PlatformAgent
			if err := f.c.Get(context.Background(), client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &a); err != nil {
				t.Fatal(err)
			}
			if a.Status.HermesCron == nil {
				a.Status.HermesCron = &agentv1alpha1.HermesCronStatus{}
			}
			a.Status.HermesCron.Remaining = n
			if err := f.c.Update(context.Background(), &a); err != nil {
				t.Fatal(err)
			}
		}
	}
	for _, tc := range []struct {
		name  string
		set   func(*testing.T, *scheduleFixture)
		fires bool
	}{
		{"no status: held", func(*testing.T, *scheduleFixture) {}, false},
		{"status written, remaining unset: held", remaining(nil), false},
		{"remaining 2: held", remaining(ptr.To(int32(2))), false},
		{"remaining 0: released", remaining(ptr.To(int32(0))), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, migratedMut)
			tc.set(t, f)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if got := len(f.gw.subs) == 1; got != tc.fires {
				t.Fatalf("submissions = %d, want fired = %t", len(f.gw.subs), tc.fires)
			}
		})
	}
	// Held, the schedule still fires once its job yields, as before removal.
	for _, tc := range []struct {
		name   string
		listed string
		fires  bool
	}{
		{"held, its job in the yield list: submitted", "a1b2c3d4e5f6", true},
		{"held, its job not listed: not submitted", "another-job", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, migratedMut)
			yieldMigrated(t, f, true, "fleet-audit", tc.listed)
			hermesCronOffInEffect(t, f, reasonHermesCronOff)
			remaining(ptr.To(int32(2)))(t, f)
			f.at(t, hourAt(0, 45))
			f.at(t, hourAt(1, 0))
			if got := len(f.gw.subs) == 1; got != tc.fires {
				t.Fatalf("submissions = %d, want fired = %t", len(f.gw.subs), tc.fires)
			}
		})
	}
}

// A migrated schedule stopped for refused runs isn't firing, so its job stays
// off the yield list and counts as one still on Hermes cron (Remaining), which
// holds the removal release on that install.
func TestAStoppedMigratedJobCountsAsStillOnHermes(t *testing.T) {
	stopped := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{}, Annotations: map[string]string{}}}
	migratedMut(stopped)
	stopped.Name, stopped.Namespace, stopped.Generation = "m-stopped", "kubeagents-system", 1
	stopped.CreationTimestamp = metav1.NewTime(provenancePolicyCreated.Add(2 * time.Minute))
	stopped.Spec.ProfileRef.Name = "fleet-audit"
	apimeta.SetStatusCondition(&stopped.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentScheduleConditionAccepted,
		Status: metav1.ConditionFalse, Reason: agentScheduleReasonMigratedRunRefused, ObservedGeneration: 1})
	policy := provenancePolicyInForce{uid: testProvenancePolicyUID, since: provenancePolicyCreated}
	m := hermesCronMigratedJobs(map[string]*agentv1alpha1.AgentSchedule{stopped.Name: stopped}, true, policy)
	if m.yielded != 0 || m.running != 1 {
		t.Fatalf("yielded %d, running %d; want 0 and 1", m.yielded, m.running)
	}
	if got := hermesCronRemaining(nil, nil, m.running); got == nil || *got < 1 {
		t.Fatalf("Remaining = %v, want the stopped job counted", got)
	}
}
