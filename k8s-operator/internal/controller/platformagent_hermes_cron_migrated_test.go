package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var hermesCronTestPolicySince = time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)

// migratedSched is a schedule the Hermes cron import made, created an hour
// after the test policy came into force, accepted and firing at its
// generation; edit lets a case change it.
func migratedSched(name, profile, id string, edit func(*agentv1alpha1.AgentSchedule)) *agentv1alpha1.AgentSchedule {
	s := &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: name, Namespace: "test-ns", Generation: 2,
			CreationTimestamp: metav1.NewTime(hermesCronTestPolicySince.Add(time.Hour)),
			Labels: map[string]string{
				agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser,
				MigratedFromLabel:                      MigratedFromHermesCron,
			},
			Annotations: map[string]string{MigratedJobIDAnnotation: id},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: profile}},
	}
	s.Status.Conditions = []metav1.Condition{{
		Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionTrue,
		Reason: agentScheduleReasonValid, ObservedGeneration: 2,
	}}
	if edit != nil {
		edit(s)
	}
	return s
}

func accepted(status metav1.ConditionStatus, reason string, gen int64) func(*agentv1alpha1.AgentSchedule) {
	return func(s *agentv1alpha1.AgentSchedule) {
		s.Status.Conditions = []metav1.Condition{{Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: status, Reason: reason, ObservedGeneration: gen}}
	}
}

func annotated(key, value string) func(*agentv1alpha1.AgentSchedule) {
	return func(s *agentv1alpha1.AgentSchedule) { s.Annotations[key] = value }
}

func byName(scheds ...*agentv1alpha1.AgentSchedule) map[string]*agentv1alpha1.AgentSchedule {
	out := map[string]*agentv1alpha1.AgentSchedule{}
	for _, s := range scheds {
		out[s.Name] = s
	}
	return out
}

// Only a trusted migrated schedule that fires stands its job down; every
// other one leaves the job running on Hermes cron and counts it.
func TestOnlyATrustedFiringMigratedScheduleYields(t *testing.T) {
	inForce := provenancePolicyInForce{uid: "the-policy-uid", since: hermesCronTestPolicySince}
	deleting := metav1.NewTime(hermesCronTestPolicySince.Add(2 * time.Hour))
	for _, tc := range []struct {
		name       string
		scheds     []*agentv1alpha1.AgentSchedule
		policyTrue bool
		policy     provenancePolicyInForce
		yield      map[string][]string
		running    int
		nonUTC     []string
		untrusted  bool
	}{
		{name: "fires and trusted", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", nil)}, policyTrue: true, policy: inForce,
			yield: map[string][]string{"alice": {"j1"}}},
		{name: "the ProvenancePolicy condition isn't True", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", nil)}, policy: inForce,
			running: 1, untrusted: true},
		{name: "no policy in force", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", nil)}, policyTrue: true,
			running: 1},
		{name: "created before the policy (a forgery's window)", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) {
			s.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(-time.Hour))
		})}, policyTrue: true, policy: inForce, running: 1},
		{name: "created within the enforcement lag", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) {
			s.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(provenancePolicyEnforcementLag))
		})}, policyTrue: true, policy: inForce, running: 1},
		{name: "paused in Hermes, resumed by a person, even reading Accepted", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", annotated(MigratedPausedAnnotation, "true"))}, policyTrue: true, policy: inForce, running: 1},
		{name: "a non-UTC time zone waits and is named", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", annotated(MigratedTimezoneAnnotation, "Europe/Paris"))}, policyTrue: true, policy: inForce,
			running: 1, nonUTC: []string{"s1"}},
		{name: "a delivery the import couldn't carry over runs store-only and yields", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) {
				s.Annotations[MigratedDeliverAnnotation] = "telegram:123"
				s.Annotations[MigratedStoreOnlyAnnotation] = "uncarried-delivery"
			})}, policyTrue: true, policy: inForce, yield: map[string][]string{"alice": {"j1"}}},
		{name: "a non-UTC schedule isn't named while untrusted", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", annotated(MigratedTimezoneAnnotation, "Europe/Paris"))}, policy: inForce,
			running: 1, untrusted: true},
		{name: "suspended by a person", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true })},
			policyTrue: true, policy: inForce, running: 1},
		{name: "being deleted", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) { s.DeletionTimestamp = &deleting })},
			policyTrue: true, policy: inForce, running: 1},
		{name: "admitted but deferred until the fire path ships", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", accepted(metav1.ConditionFalse, agentScheduleReasonUserDeferred, 2))}, policyTrue: true, policy: inForce, running: 1},
		{name: "the policy just came into force, the schedule's own reconcile hasn't admitted it", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", accepted(metav1.ConditionFalse, agentScheduleReasonProvenancePolicyMissing, 2))}, policyTrue: true, policy: inForce, running: 1},
		{name: "accepted at an older generation", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", accepted(metav1.ConditionTrue, agentScheduleReasonValid, 1))}, policyTrue: true, policy: inForce, running: 1},
		{name: "accepted with a reason other than the firing one", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", accepted(metav1.ConditionTrue, "SomeOtherReason", 2))}, policyTrue: true, policy: inForce, running: 1},
		{name: "no Accepted condition", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) { s.Status.Conditions = nil })}, policyTrue: true, policy: inForce, running: 1},
		{name: "a profile name the agent's reader refuses", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "Alice_1", "j1", nil)},
			policyTrue: true, policy: inForce, running: 1},
		{name: "an id longer than the agent's reader takes", scheds: []*agentv1alpha1.AgentSchedule{migratedSched("s1", "alice", strings.Repeat("j", hermesCronMaxIDLen+1), nil)},
			policyTrue: true, policy: inForce, running: 1},
		{name: "the same id in two profiles yields only where its schedule fires", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", nil),
			migratedSched("s2", "bob", "j1", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true }),
		}, policyTrue: true, policy: inForce, yield: map[string][]string{"alice": {"j1"}}, running: 1},
		{name: "two schedules for one job count it once", scheds: []*agentv1alpha1.AgentSchedule{
			migratedSched("s1", "alice", "j1", nil),
			migratedSched("s2", "alice", "j1", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true }),
		}, policyTrue: true, policy: inForce, yield: map[string][]string{"alice": {"j1"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := hermesCronMigratedJobs(byName(tc.scheds...), tc.policyTrue, tc.policy)
			if !reflect.DeepEqual(got.yield, tc.yield) {
				t.Errorf("yield = %v, want %v", got.yield, tc.yield)
			}
			if got.running != tc.running {
				t.Errorf("running = %d, want %d", got.running, tc.running)
			}
			if !reflect.DeepEqual(got.nonUTC, tc.nonUTC) {
				t.Errorf("nonUTC = %v, want %v", got.nonUTC, tc.nonUTC)
			}
			if got.untrusted != tc.untrusted {
				t.Errorf("untrusted = %v, want %v", got.untrusted, tc.untrusted)
			}
		})
	}
}

// Exactly at the reader's bounds everything is listed and nothing is over.
func TestTheProfilesMapAtTheReadersBoundsListsEverything(t *testing.T) {
	inForce := provenancePolicyInForce{uid: "u", since: hermesCronTestPolicySince}
	scheds := map[string]*agentv1alpha1.AgentSchedule{}
	for i := 0; i < hermesCronMaxProfileIDs; i++ {
		s := migratedSched("s"+strconv.Itoa(i), "p"+strconv.Itoa(i%hermesCronMaxProfiles), "j"+strconv.Itoa(i), nil)
		scheds[s.Name] = s
	}
	got := hermesCronMigratedJobs(scheds, true, inForce)
	if got.yielded != hermesCronMaxProfileIDs || len(got.yield) != hermesCronMaxProfiles || got.overBound != 0 || got.running != 0 {
		t.Fatalf("at the bounds: %d yielded in %d profiles, %d over, %d running", got.yielded, len(got.yield), got.overBound, got.running)
	}
	if strings.Contains(hermesCronMigratedClause(got, true, true), "bounds") {
		t.Fatalf("at the bounds the condition says over: %s", hermesCronMigratedClause(got, true, true))
	}
}

// The profiles map is bounded as the agent's reader is: jobs past a bound
// run on Hermes cron and count, rather than making the whole list unreadable.
func TestTheProfilesMapStaysWithinTheReadersBounds(t *testing.T) {
	inForce := provenancePolicyInForce{uid: "u", since: hermesCronTestPolicySince}
	scheds := map[string]*agentv1alpha1.AgentSchedule{}
	for i := 0; i < hermesCronMaxProfileIDs+5; i++ {
		s := migratedSched("s"+strconv.Itoa(i), "alice", "j"+strconv.Itoa(i), nil)
		scheds[s.Name] = s
	}
	got := hermesCronMigratedJobs(scheds, true, inForce)
	if len(got.yield["alice"]) != hermesCronMaxProfileIDs || got.running != 5 || got.yielded != hermesCronMaxProfileIDs || got.overBound != 5 {
		t.Fatalf("one profile past the bound: %d yield, %d running", len(got.yield["alice"]), got.running)
	}
	scheds = map[string]*agentv1alpha1.AgentSchedule{}
	for i := 0; i < hermesCronMaxProfiles+3; i++ {
		s := migratedSched("s"+strconv.Itoa(i), "p"+strconv.Itoa(i), "j", nil)
		scheds[s.Name] = s
	}
	got = hermesCronMigratedJobs(scheds, true, inForce)
	if len(got.yield) != hermesCronMaxProfiles || got.running != 3 || got.overBound != 3 || got.fireProfiles != hermesCronMaxProfiles+3 {
		t.Fatalf("profiles past the bound: %d profiles, %d running", len(got.yield), got.running)
	}
	// The id bound is across every profile, as the reader counts it.
	scheds = map[string]*agentv1alpha1.AgentSchedule{}
	for i := 0; i < hermesCronMaxProfileIDs-10; i++ {
		s := migratedSched("a"+strconv.Itoa(i), "alice", "j"+strconv.Itoa(i), nil)
		scheds[s.Name] = s
	}
	for i := 0; i < 20; i++ {
		s := migratedSched("b"+strconv.Itoa(i), "bob", "j"+strconv.Itoa(i), nil)
		scheds[s.Name] = s
	}
	got = hermesCronMigratedJobs(scheds, true, inForce)
	if got.yielded != hermesCronMaxProfileIDs || len(got.yield["bob"]) != 10 || got.running != 10 || got.overBound != 10 {
		t.Fatalf("ids past the bound across profiles: %d yielded, bob %d, %d running", got.yielded, len(got.yield["bob"]), got.running)
	}
}

func withProfileReleases(t *testing.T, this, marker, profiles, migrated string) {
	t.Helper()
	savedThis, savedMarker, savedProfiles, savedMigrated := hermesCronThisRelease, hermesCronMarkerSince, hermesCronProfilesSince, hermesCronMigratedSince
	t.Cleanup(func() {
		hermesCronThisRelease, hermesCronMarkerSince, hermesCronProfilesSince, hermesCronMigratedSince = savedThis, savedMarker, savedProfiles, savedMigrated
	})
	hermesCronThisRelease = func() string { return this }
	hermesCronMarkerSince, hermesCronProfilesSince, hermesCronMigratedSince = marker, profiles, migrated
}

// Version 2 is written only from the release after the one whose agent reads
// it (an older pod may still run in that one); a
// migrated job is marked only when the release before already fired migrated
// schedules, read the profiles map and honoured the mark.
func TestTheProfilesMapAndItsMarksWaitForTheirReleases(t *testing.T) {
	yield := map[string][]string{"alice": {"j1", "j2"}}
	for _, tc := range []struct {
		name                             string
		this, marker, profiles, migrated string
		writable                         bool
		marked                           bool
	}{
		{name: "nothing known", this: "0.70.0"},
		{name: "a dev build", this: "latest", marker: "0.60.0", profiles: "0.60.0", migrated: "0.60.0"},
		{name: "the reader ships in this release (an older pod may still be running)", this: "0.70.0", marker: "0.60.0", profiles: "0.70.0", migrated: "0.60.0"},
		{name: "the reader shipped in the release before", this: "0.70.0", marker: "0.60.0", profiles: "0.69.0", migrated: "0.60.0", writable: true, marked: true},
		{name: "the reader ships later", this: "0.70.0", marker: "0.60.0", profiles: "0.71.0", migrated: "0.60.0"},
		{name: "all three in the release before", this: "0.70.0", marker: "0.69.0", profiles: "0.69.0", migrated: "0.69.0", writable: true, marked: true},
		{name: "the fire path new in this release", this: "0.70.0", marker: "0.60.0", profiles: "0.60.0", migrated: "0.70.0", writable: true},
		{name: "the fire path unknown", this: "0.70.0", marker: "0.60.0", profiles: "0.60.0", writable: true},
		{name: "the marker new in this release", this: "0.70.0", marker: "0.70.0", profiles: "0.60.0", migrated: "0.60.0", writable: true},
		{name: "a patch release of the reader", this: "0.70.0", marker: "0.60.0", profiles: "0.69.1", migrated: "0.60.0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withProfileReleases(t, tc.this, tc.marker, tc.profiles, tc.migrated)
			if got := hermesCronProfilesWritable(); got != tc.writable {
				t.Errorf("writable = %v, want %v", got, tc.writable)
			}
			marks := hermesCronMarkedProfiles(yield, nil)
			if got := len(marks["alice"]) == 2; got != tc.marked {
				t.Errorf("marked = %v (%v), want %v", got, marks, tc.marked)
			}
			if marks["alice"] == nil {
				t.Errorf("a mark list is null")
			}
			cm, err := hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), []string{"compliance-audit"}, yield, nil)
			if err != nil {
				t.Fatal(err)
			}
			var doc map[string]any
			if err := json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc); err != nil {
				t.Fatal(err)
			}
			_, hasProfiles := doc["profiles"]
			if wantVersion := map[bool]float64{false: 1, true: 2}[tc.writable]; doc["version"] != wantVersion || hasProfiles != tc.writable {
				t.Errorf("rendered %s", cm.Data[hermesCronYieldKey])
			}
		})
	}
}

// Through the reconcile: with the switch in effect and the policy in place,
// a migrated job whose schedule fires goes under its profile, the non-UTC one
// is named and counted, and remaining counts every migrated job that still
// runs on Hermes cron. Removing the policy drops every migrated entry in the
// same pass, built-in yields untouched.
func TestReconcileHermesCronYieldsMigratedJobs(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	withProfileReleases(t, hermesCronThisRelease(), "", "0.1.0", "0.1.0")

	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	policy.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(-time.Hour))
	binding.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince)

	agent := hermesCronAgent(hermesCronOff, 2)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	scheme := setupScheme()
	objs := []client.Object{
		agent, policy, binding,
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false),
		migratedSched("alice-report", "alice", "j1", nil),
		migratedSched("alice-paris", "alice", "j2", annotated(MigratedTimezoneAnnotation, "Europe/Paris")),
		migratedSched("bob-deferred", "bob", "j1", accepted(metav1.ConditionFalse, agentScheduleReasonUserDeferred, 2)),
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}, &agentv1alpha1.AgentSchedule{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		}}
	r.self.name = testOperatorUsername
	if !hermesCronProfilesWritable() {
		t.Fatalf("the test release %q doesn't write the profiles map", hermesCronThisRelease())
	}
	pass := func() (*agentv1alpha1.PlatformAgent, map[string]any) {
		t.Helper()
		cur := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), cur); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
			t.Fatal(err)
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		cm := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
			t.Fatal(err)
		}
		var doc map[string]any
		if err := json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc); err != nil {
			t.Fatal(err)
		}
		return got, doc
	}

	got, doc := pass()
	want := map[string]any{"alice": map[string]any{"yield": []any{"j1"}, "mark": []any{}}}
	if doc["version"] != float64(2) || !reflect.DeepEqual(doc["profiles"], want) || !reflect.DeepEqual(doc["yield"], []any{"compliance-audit"}) {
		t.Fatalf("in place: list %v", doc)
	}
	st := got.Status.HermesCron
	// The roster's job yields; alice's j2 (non-UTC) and bob's j1 (deferred)
	// still run on Hermes cron.
	if st.Yielded != 2 || st.SuspendedMigrated != 1 || st.Remaining == nil || *st.Remaining != 2 {
		t.Fatalf("in place: status %+v remaining %v", st, st.Remaining)
	}
	c := apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronOff || !strings.Contains(c.Message, "alice-paris") || !strings.Contains(c.Message, MigratedNonUTCReason) || !strings.Contains(c.Message, "1 migrated jobs yield") {
		t.Fatalf("in place: condition %+v", c)
	}

	// An agent image override once in effect empties the whole list,
	// migrated entries included, and counts them as running again.
	overridden := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), overridden); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileHermesCron(ctx, overridden, "registry.example/custom/platform-agent:mine"); err != nil {
		t.Fatal(err)
	}
	cmo := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cmo); err != nil {
		t.Fatal(err)
	}
	if data := cmo.Data[hermesCronYieldKey]; strings.Contains(data, "j1") || strings.Contains(data, "compliance-audit") {
		t.Fatalf("overridden: list %s", data)
	}
	if st := overridden.Status.HermesCron; st.Yielded != 0 || st.Remaining == nil || *st.Remaining != 4 {
		t.Fatalf("overridden: status %+v remaining %v", st, st.Remaining)
	}
	if _, doc = pass(); !reflect.DeepEqual(doc["profiles"], want) {
		t.Fatalf("image back: list %v", doc)
	}
	got, _ = pass()
	c = apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType)

	// The policy goes: the PlatformAgent's condition turns False first in
	// the pass, and every migrated entry drops; the built-in still yields.
	got.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionFalse, Reason: provenancePolicyReasonMissing}}
	apimeta.SetStatusCondition(&got.Status.Conditions, *c)
	if err := cl.Status().Update(ctx, got); err != nil {
		t.Fatal(err)
	}
	got, doc = pass()
	// With no migrated entry the list is version 1 again, which any reader takes.
	if _, has := doc["profiles"]; has || doc["version"] != float64(1) || !reflect.DeepEqual(doc["yield"], []any{"compliance-audit"}) {
		t.Fatalf("policy gone: list %v", doc)
	}
	st = got.Status.HermesCron
	if st.Yielded != 1 || st.SuspendedMigrated != 0 || *st.Remaining != 3 {
		t.Fatalf("policy gone: status %+v remaining %d", st, *st.Remaining)
	}
	c = apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType)
	if c == nil || !strings.Contains(c.Message, "provenance policy isn't in place") {
		t.Fatalf("policy gone: condition %+v", c)
	}
}

// Before the release whose agent reads the profiles map, the list stays
// version 1 and nothing migrated yields, whatever the schedules say.
func TestReconcileHermesCronKeepsVersionOneUntilTheReaderShips(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	// The fire path settled, so only the reader's release keeps the list at
	// version 1 here.
	withProfileReleases(t, hermesCronThisRelease(), "", "", "0.1.0")

	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	agent := hermesCronAgent(hermesCronOff, 2)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, policy, binding,
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), migratedSched("alice-report", "alice", "j1", nil)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		}}
	r.self.name = testOperatorUsername
	cur := agent.DeepCopy()
	if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
		t.Fatal(err)
	}
	if data := cm.Data[hermesCronYieldKey]; !strings.Contains(data, `"version":1`) || strings.Contains(data, "profiles") {
		t.Fatalf("list %s", data)
	}
	c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
	if c == nil || !strings.Contains(c.Message, "doesn't take a profile's yield list") || cur.Status.HermesCron.Yielded != 1 || *cur.Status.HermesCron.Remaining != 1 {
		t.Fatalf("condition %+v status %+v", c, cur.Status.HermesCron)
	}
}

// Before Off takes effect nothing migrated yields, and every migrated job
// counts as running.
func TestNoMigratedJobYieldsBeforeOffTakesEffect(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, false
	runClaimsTestEnv(t, runClaimsTestOperator)
	withProfileReleases(t, hermesCronThisRelease(), "", "0.1.0", "0.1.0")

	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	agent := hermesCronAgent(hermesCronOff, 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, policy, binding,
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), migratedSched("alice-report", "alice", "j1", nil)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		}}
	r.self.name = testOperatorUsername
	cur := agent.DeepCopy()
	if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	st := cur.Status.HermesCron
	c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronGatesUnmet || st.Yielded != 0 || st.Remaining == nil || *st.Remaining != 2 || strings.Contains(c.Message, "migrated jobs yield") {
		t.Fatalf("condition %+v status %+v remaining %v", c, st, st.Remaining)
	}
}

// A CRD from before piece 3 prunes suspendedMigrated: the field gets its own
// record, so the rest of the block is still written, and a CRD that stores it
// clears the record.
func TestAnOlderCRDPrunesOnlySuspendedMigrated(t *testing.T) {
	ctx := context.Background()
	r := &PlatformAgentReconciler{}
	agent := hermesCronAgent(hermesCronOff, 2)
	stored := &agentv1alpha1.HermesCronStatus{LastImage: "img", OffSinceGeneration: 2, Yielded: 3, Remaining: ptr.To(int32(4))}
	wrote := stored.DeepCopy()
	wrote.SuspendedMigrated = 2
	agent.Status.HermesCron = stored
	r.noteHermesCronEcho(ctx, agent, wrote)
	if !r.hermesCronSuspendedMigratedPruned(agent) || r.hermesCronPruned(agent) || r.hermesCronRemainingPruned(agent) {
		t.Fatalf("records: suspended %v block %v remaining %v", r.hermesCronSuspendedMigratedPruned(agent), r.hermesCronPruned(agent), r.hermesCronRemainingPruned(agent))
	}
	agent.Status.HermesCron = wrote.DeepCopy()
	r.noteHermesCronEcho(ctx, agent, wrote)
	if r.hermesCronSuspendedMigratedPruned(agent) {
		t.Fatal("a CRD that stores the field kept the record")
	}
}

// Past the bounds, through the reconcile: the list stays within them (so the
// agent can read it and the listed jobs still yield), the condition is
// YieldListOverBound with the counts and a Warning, and the jobs left off
// count as remaining.
func TestReconcileHermesCronSaysWhenTheListWouldPassItsBounds(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	withProfileReleases(t, hermesCronThisRelease(), "", "0.1.0", "0.1.0")

	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	policy.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(-time.Hour))
	binding.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince)
	agent := hermesCronAgent(hermesCronOff, 2)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	objs := []client.Object{agent, policy, binding, ownedBuiltin(agent, "compliance-audit", "fleet-audit", false)}
	for i := 0; i < hermesCronMaxProfiles+2; i++ {
		objs = append(objs, migratedSched("s"+strconv.Itoa(i), "p"+strconv.Itoa(i), "j", nil))
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		}}
	r.self.name = testOperatorUsername
	cur := agent.DeepCopy()
	if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Version  int                        `json:"version"`
		Profiles map[string]json.RawMessage `json:"profiles"`
	}
	if err := json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Version != 2 || len(doc.Profiles) != hermesCronMaxProfiles {
		t.Fatalf("the list holds %d profiles (version %d), want %d", len(doc.Profiles), doc.Version, hermesCronMaxProfiles)
	}
	c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != reasonHermesCronOverBound || !strings.Contains(c.Message, "258 migrated jobs in 258 profiles") || !strings.Contains(c.Message, "so 2 of them") {
		t.Fatalf("condition %+v", c)
	}
	if st := cur.Status.HermesCron; st.Remaining == nil || *st.Remaining != 2 || st.Yielded != int32(hermesCronMaxProfiles+1) {
		t.Fatalf("status %+v remaining %v", st, st.Remaining)
	}
	select {
	case e := <-rec.Events:
		if !strings.Contains(e, reasonHermesCronOverBound) {
			t.Errorf("event %q", e)
		}
	default:
		t.Error("no Warning event")
	}
	// A lost replacement outranks the bound: the condition stays
	// ReplacementLost, and the bounds clause is still in the message.
	sched := &agentv1alpha1.AgentSchedule{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: "compliance-audit"}, sched); err != nil {
		t.Fatal(err)
	}
	sched.Spec.Suspend = true
	if err := cl.Update(ctx, sched); err != nil {
		t.Fatal(err)
	}
	again := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), again); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileHermesCron(ctx, again, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	if c := apimeta.FindStatusCondition(again.Status.Conditions, hermesCronConditionType); c == nil || c.Reason != reasonHermesCronReplacementLost || !strings.Contains(c.Message, "bounds") {
		t.Fatalf("lost and over the bound: condition %+v", c)
	}
}

// A yielded job whose schedule fires only through spec.timeZone (it keeps
// the import's time-zone annotation) is marked only once the release before
// this one also fired those; the others are marked as before.
func TestATimeZonedMigratedJobIsMarkedOnlyAfterItsRelease(t *testing.T) {
	yield := map[string][]string{"alice": {"j1", "j2"}}
	zoned := map[string]map[string]bool{"alice": {"j2": true}}
	for _, tc := range []struct {
		name, timeZone string
		want           []string
	}{
		{name: "the time-zone release unknown", want: []string{"j1"}},
		{name: "new in this release", timeZone: "0.70.0", want: []string{"j1"}},
		{name: "in the release before", timeZone: "0.69.0", want: []string{"j1", "j2"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withProfileReleases(t, "0.70.0", "0.60.0", "0.60.0", "0.60.0")
			saved := hermesCronTimeZoneSince
			t.Cleanup(func() { hermesCronTimeZoneSince = saved })
			hermesCronTimeZoneSince = tc.timeZone
			if got := hermesCronMarkedProfiles(yield, zoned)["alice"]; !reflect.DeepEqual(got, tc.want) {
				t.Errorf("marks = %v, want %v", got, tc.want)
			}
		})
	}
}

// The watch requeues the agents for a migrated schedule's create, delete,
// spec change or Accepted change, and ignores the rest.
func TestTheMigratedScheduleWatchFollowsWhatChangesTheYield(t *testing.T) {
	base := migratedSched("s1", "alice", "j1", nil)
	other := base.DeepCopy()
	delete(other.Labels, MigratedFromLabel)
	suspended := base.DeepCopy()
	suspended.Generation = 3
	lost := base.DeepCopy()
	lost.Status.Conditions[0].Status, lost.Status.Conditions[0].Reason = metav1.ConditionFalse, agentScheduleReasonUserDeferred
	slot := base.DeepCopy()
	slot.Status.LastScheduleTime = &metav1.Time{Time: hermesCronTestPolicySince.Add(2 * time.Hour)}
	deleting := base.DeepCopy()
	now := metav1.NewTime(hermesCronTestPolicySince.Add(3 * time.Hour))
	deleting.DeletionTimestamp = &now
	for _, tc := range []struct {
		name     string
		old, new client.Object
		want     bool
	}{
		{"created", nil, base, true},
		{"a schedule that isn't migrated", nil, other, false},
		{"its spec changed (suspended)", base, suspended, true},
		{"it lost Accepted", base, lost, true},
		{"it gained Accepted", lost, base, true},
		{"being deleted", base, deleting, true},
		{"a slot's status, nothing else", base, slot, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := migratedScheduleEventMatters(tc.old, tc.new); got != tc.want {
				t.Fatalf("got %v, want %v", got, tc.want)
			}
		})
	}
}

// The profiles map stays inside the reader's whole-file cap however long the
// ids are: past the byte budget, jobs aren't listed and count as over.
func TestTheProfilesMapStaysWithinItsByteBudget(t *testing.T) {
	inForce := provenancePolicyInForce{uid: "u", since: hermesCronTestPolicySince}
	scheds := map[string]*agentv1alpha1.AgentSchedule{}
	for i := 0; i < hermesCronMaxProfileIDs; i++ {
		id := strings.Repeat("j", 200) + strconv.Itoa(i)
		s := migratedSched("s"+strconv.Itoa(i), "p"+strconv.Itoa(i%200), id, nil)
		scheds[s.Name] = s
	}
	got := hermesCronMigratedJobs(scheds, true, inForce)
	withProfileReleases(t, "0.70.0", "0.1.0", "0.1.0", "0.1.0")
	cm, err := hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), nil, got.yield, nil)
	if err != nil {
		t.Fatal(err)
	}
	data := cm.Data[hermesCronYieldKey]
	if !strings.Contains(data, `"version":2`) || !strings.Contains(data, `"profiles"`) {
		t.Fatalf("no version 2 profiles map rendered: %.200s", data)
	}
	if n := len(data); n > 256<<10 || got.overBound == 0 || got.yielded+got.overBound != hermesCronMaxProfileIDs {
		t.Fatalf("rendered %d bytes, %d yielded, %d over", n, got.yielded, got.overBound)
	}
}

// Run claims off once Off is in effect: every user schedule's run is refused,
// so nothing migrated yields and the condition says why.
func TestNoMigratedJobYieldsWhileRunClaimsAreOff(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	withProfileReleases(t, hermesCronThisRelease(), "", "0.1.0", "0.1.0")
	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	agent := hermesCronAgent(hermesCronOff, 2) // in effect, run claims not requested
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, policy, binding,
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), migratedSched("alice-report", "alice", "j1", nil)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		}}
	r.self.name = testOperatorUsername
	cur := agent.DeepCopy()
	if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
		t.Fatal(err)
	}
	c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
	if strings.Contains(cm.Data[hermesCronYieldKey], "j1") || c == nil || !strings.Contains(c.Message, "run claims aren't on") || *cur.Status.HermesCron.Remaining != 1 {
		t.Fatalf("list %s, condition %+v, remaining %v", cm.Data[hermesCronYieldKey], c, cur.Status.HermesCron.Remaining)
	}
}

// A CRD that stores the block but prunes both newer fields gets a record for
// each, not the whole-block record, so the rest is still written.
func TestACRDWithoutBothNewerFieldsRecordsEach(t *testing.T) {
	ctx := context.Background()
	r := &PlatformAgentReconciler{}
	agent := hermesCronAgent(hermesCronOff, 2)
	wrote := &agentv1alpha1.HermesCronStatus{LastImage: "img", OffSinceGeneration: 2, Yielded: 3, Remaining: ptr.To(int32(4)), SuspendedMigrated: 1}
	agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{LastImage: "img", OffSinceGeneration: 2, Yielded: 3}
	r.noteHermesCronEcho(ctx, agent, wrote)
	if r.hermesCronPruned(agent) || !r.hermesCronRemainingPruned(agent) || !r.hermesCronSuspendedMigratedPruned(agent) {
		t.Fatalf("records: block %v remaining %v suspended %v", r.hermesCronPruned(agent), r.hermesCronRemainingPruned(agent), r.hermesCronSuspendedMigratedPruned(agent))
	}
}

// With the list unreadable, the migrated clause says those jobs should
// yield, not that they do.
func TestTheMigratedClauseDoesNotClaimAYieldTheAgentCantRead(t *testing.T) {
	m := hermesCronMigrated{yielded: 2, total: 2}
	if c := hermesCronMigratedClause(m, true, true); !strings.Contains(c, "2 migrated jobs yield") {
		t.Fatalf("read: %q", c)
	}
	if c := hermesCronMigratedClause(m, true, false); strings.Contains(c, "migrated jobs yield to") || !strings.Contains(c, "should yield") {
		t.Fatalf("unreadable: %q", c)
	}
}

// The upgrade into the release that first fires migrated schedules: gateway
// pods still on the previous image may refuse their runs, so nothing
// migrated yields yet, the job keeps running on Hermes cron, and the
// condition says why. One release later it yields.
func TestNoMigratedJobYieldsInTheReleaseThatFirstFiresThem(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	this := hermesCronThisRelease()
	major, minor, _, ok := hermesCronRelease(this)
	if !ok {
		t.Fatalf("the test release %q isn't X.Y.Z", this)
	}
	before := fmt.Sprintf("%d.%d.0", major, minor-1)
	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	policy.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(-time.Hour))
	binding.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince)
	for _, tc := range []struct {
		name, firesSince string
		yields           bool
	}{
		{"fires from this release", fmt.Sprintf("%d.%d.0", major, minor), false},
		{"fired in the release before", before, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withProfileReleases(t, this, "", before, tc.firesSince)
			agent := hermesCronAgent(hermesCronOff, 2)
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
			agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, policy.DeepCopy(), binding.DeepCopy(),
				ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), migratedSched("alice-report", "alice", "j1", nil)).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
				BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
					return []builtinSchedule{liveRow("compliance-audit")}
				}}
			r.self.name = testOperatorUsername
			cur := agent.DeepCopy()
			if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
				t.Fatal(err)
			}
			cm := &corev1.ConfigMap{}
			if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
				t.Fatal(err)
			}
			listed := strings.Contains(cm.Data[hermesCronYieldKey], `"j1"`)
			c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
			says := c != nil && strings.Contains(c.Message, "first fires migrated schedules")
			if listed != tc.yields || says == tc.yields {
				t.Fatalf("listed %v, condition %+v; list %s", listed, c, cm.Data[hermesCronYieldKey])
			}
			if !tc.yields && (cur.Status.HermesCron.Remaining == nil || *cur.Status.HermesCron.Remaining != 1) {
				t.Fatalf("remaining %v, want the migrated job counted", cur.Status.HermesCron.Remaining)
			}
			// The built-in yields either way; the migrated job only once settled.
			if want := map[bool]int32{false: 1, true: 2}[tc.yields]; cur.Status.HermesCron.Yielded != want {
				t.Fatalf("yielded %d, want %d", cur.Status.HermesCron.Yielded, want)
			}
		})
	}
}

// The release comparison behind the fire-path gate: settled only when the
// fire release is a known X.Y.0 strictly before this one; everything else
// keeps migrated jobs on Hermes cron.
func TestTheFirePathSettlesOnlyAReleaseLater(t *testing.T) {
	for _, tc := range []struct {
		this, since string
		want        bool
	}{
		{"0.70.0", "", false},
		{"latest", "0.60.0", false},
		{"", "0.60.0", false},
		{"0.70.3", "0.70.0", false},
		{"0.70.0", "0.69.0", true},
		{"1.0.0", "0.99.0", true},
		{"0.70.0", "0.69.1", false},
	} {
		t.Run(tc.this+"/"+tc.since, func(t *testing.T) {
			withProfileReleases(t, tc.this, "", "", tc.since)
			if got := hermesCronMigratedFiringSettled(); got != tc.want {
				t.Fatalf("settled = %v, want %v", got, tc.want)
			}
		})
	}
}

// An upgrade that skipped a release: the fire release is before this one,
// but A2A gateway pods from before the fire path are still running. While any
// gateway pod runs another image nothing migrated yields, with the reason; a
// rollout of the same image keeps yields; once the old pods are gone the job
// yields.
func TestNoMigratedJobYieldsWhileAGatewayPodRunsAnotherImage(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	withProfileReleases(t, hermesCronThisRelease(), "", "0.1.0", "0.1.0")
	policy, binding := shippedProvenancePolicy(t)
	policy.UID = types.UID("the-policy-uid")
	policy.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince.Add(-time.Hour))
	binding.CreationTimestamp = metav1.NewTime(hermesCronTestPolicySince)
	agent := hermesCronAgent(hermesCronOff, 2)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	agent.Status.Conditions = []metav1.Condition{{Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace}}
	gatewayPod := func(name, image string) *corev1.Pod {
		return &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: map[string]string{"app": a2aGatewayName(agent)}},
			Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: a2aGatewayContainerName, Image: image}}},
		}
	}
	current := a2aGatewayImage()
	for _, tc := range []struct {
		name   string
		pods   []client.Object
		yields bool
	}{
		{"an old gateway pod beside a new one", []client.Object{gatewayPod("gw-old", "registry.example/gateway:0.58.0"), gatewayPod("gw-new", current)}, false},
		{"a same-image rollout", []client.Object{gatewayPod("gw-a", current), gatewayPod("gw-b", current)}, true},
		{"the old pods gone", []client.Object{gatewayPod("gw-new", current)}, true},
		{"a finished old pod left behind", []client.Object{func() client.Object {
			p := gatewayPod("gw-old", "registry.example/gateway:0.58.0")
			p.Status.Phase = corev1.PodFailed
			return p
		}(), gatewayPod("gw-new", current)}, true},
		{"a sidecar on another image", []client.Object{func() client.Object {
			p := gatewayPod("gw-new", current)
			p.Spec.Containers = append(p.Spec.Containers, corev1.Container{Name: "sidecar", Image: "registry.example/sidecar:1"})
			return p
		}()}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			scheme := setupScheme()
			objs := append([]client.Object{agent.DeepCopy(), policy.DeepCopy(), binding.DeepCopy(),
				ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), migratedSched("alice-report", "alice", "j1", nil)}, tc.pods...)
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16),
				BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
					return []builtinSchedule{liveRow("compliance-audit")}
				}}
			r.self.name = testOperatorUsername
			cur := &agentv1alpha1.PlatformAgent{}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), cur); err != nil {
				t.Fatal(err)
			}
			if err := r.reconcileHermesCron(ctx, cur, hermesCronTestImage()); err != nil {
				t.Fatal(err)
			}
			cm := &corev1.ConfigMap{}
			if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
				t.Fatal(err)
			}
			listed := strings.Contains(cm.Data[hermesCronYieldKey], `"j1"`)
			c := apimeta.FindStatusCondition(cur.Status.Conditions, hermesCronConditionType)
			if c == nil {
				t.Fatalf("no HermesCron condition: %+v", cur.Status)
			}
			says := c != nil && strings.Contains(c.Message, "gw-old")
			if listed != tc.yields || says == tc.yields {
				t.Fatalf("listed %v, condition %+v, status %+v, conds %+v", listed, c, cur.Status.HermesCron, cur.Status.Conditions)
			}
		})
	}
}
