/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	unattendedTestAccount = "admin@example.com"
	unattendedRowCeiling  = "with-a-ceiling"
	unattendedRowNone     = "without-a-ceiling"
	unattendedRowCanary   = "with-a-ceiling" + builtinCanarySuffix
	// A job id of the image's cron roster that is no row of the test table.
	unattendedRosterJob       = "stall-watch"
	unattendedTestEventBuffer = 16
	// The kind of the pass's own read of the PlatformAgent.
	unattendedPlatformAgentKind = "PlatformAgent"
)

// unattendedPolicyKinds are the two objects the operator reads by name.
var unattendedPolicyKinds = []string{"ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}

func unattendedProposal() []agentv1alpha1.AgentScheduleWriteFamily {
	return []agentv1alpha1.AgentScheduleWriteFamily{agentv1alpha1.AgentScheduleWriteFamilyProposal}
}

// unattendedTestRows is a table with one row that takes the proposal family,
// one that takes none, and a canary whose row names a ceiling all the same.
func unattendedTestRows() []builtinSchedule {
	return []builtinSchedule{
		builtinTestRow(unattendedRowCeiling, func(row *builtinSchedule) { row.WriteCeiling = unattendedProposal() }),
		builtinTestRow(unattendedRowNone, nil),
		builtinTestRow(unattendedRowCanary, func(row *builtinSchedule) {
			row.Canary = true
			row.WriteCeiling = unattendedProposal()
		}),
	}
}

func unattendedEntry(name string, families ...agentv1alpha1.AgentScheduleWriteFamily) agentv1alpha1.AgentScheduleUnattendedWrite {
	return agentv1alpha1.AgentScheduleUnattendedWrite{Name: name, Families: families, SetBy: unattendedTestAccount}
}

// unattendedRepository is one repository item of an entry.
func unattendedRepository(forge, host, path string) agentv1alpha1.AgentScheduleUnattendedRepository {
	return agentv1alpha1.AgentScheduleUnattendedRepository{Forge: forge, Host: host, Path: path}
}

// unattendedEntryWithRepositories is unattendedEntry(name, the proposal
// family) with repositories as its list.
func unattendedEntryWithRepositories(name string, repositories ...agentv1alpha1.AgentScheduleUnattendedRepository) agentv1alpha1.AgentScheduleUnattendedWrite {
	entry := unattendedEntry(name, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	entry.Repositories = repositories
	return entry
}

func unattendedTestAgent(entries ...agentv1alpha1.AgentScheduleUnattendedWrite) *agentv1alpha1.PlatformAgent {
	agent := builtinTestAgent()
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: entries}
	return agent
}

// unattendedPolicyObjects is the admission policy and its binding of the
// shipped file, as the operator reads them: by name, each with a uid and a
// generation, which a fake client does not give.
func unattendedPolicyObjects(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	policy, binding := loadAdmissionPolicyFile(t, unattendedWritesPolicyFile)
	policy.UID, policy.Generation = "policy-uid", 1
	binding.UID, binding.Generation = "binding-uid", 1
	return &policy, &binding
}

// unattendedSetList stores entries as the list of the rig's PlatformAgent.
func unattendedSetList(t *testing.T, g *builtinRig, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) {
	t.Helper()
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := g.c.Get(ctx, client.ObjectKeyFromObject(g.agent), agent); err != nil {
		t.Fatal(err)
	}
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: entries}
	if err := g.c.Update(ctx, agent); err != nil {
		t.Fatal(err)
	}
}

// unattendedStoredRecord is the operator's record on the rig's PlatformAgent.
func unattendedStoredRecord(t *testing.T, g *builtinRig) *agentv1alpha1.UnattendedWritesStatus {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := g.c.Get(context.Background(), client.ObjectKeyFromObject(g.agent), agent); err != nil {
		t.Fatal(err)
	}
	return agent.Status.UnattendedWrites
}

// An entry is cut to the ceiling of its row: a family the row names is kept,
// and every other entry or family is left out and named.
func TestAnUnattendedWriteEntryIsCutToTheCeilingOfItsRow(t *testing.T) {
	agent := unattendedTestAgent(
		unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal, "issue", agentv1alpha1.AgentScheduleWriteFamilyProposal),
		unattendedEntry(unattendedRowNone, agentv1alpha1.AgentScheduleWriteFamilyProposal),
		unattendedEntry(unattendedRowCanary, agentv1alpha1.AgentScheduleWriteFamilyProposal),
		unattendedEntry(unattendedRosterJob, agentv1alpha1.AgentScheduleWriteFamilyProposal),
		unattendedEntry("no-such-schedule", agentv1alpha1.AgentScheduleWriteFamilyProposal),
	)
	writes, problems := unattendedWrites(unattendedWriteEntries(agent), unattendedTestRows())
	if want := map[string][]agentv1alpha1.AgentScheduleWriteFamily{unattendedRowCeiling: unattendedProposal()}; !reflect.DeepEqual(writes, want) {
		t.Errorf("writes = %v, want %v", writes, want)
	}
	want := unattendedWriteProblems{
		unknown: []string{"no-such-schedule"},
		roster:  []string{unattendedRosterJob},
		canary:  []string{unattendedRowCanary},
		cut:     []string{unattendedRowCeiling + " (issue)", unattendedRowNone + " (proposal)"},
	}
	if !reflect.DeepEqual(problems, want) {
		t.Errorf("problems = %+v, want %+v", problems, want)
	}
	message := problems.message()
	for _, name := range []string{"no-such-schedule", unattendedRosterJob, unattendedRowCanary, unattendedRowCeiling + " (issue)", unattendedRowNone + " (proposal)"} {
		if !strings.Contains(message, name) {
			t.Errorf("the message does not name %q: %s", name, message)
		}
	}
}

// An entry with no family, and a PlatformAgent with no list, give nothing and
// report nothing.
func TestAnEntryWithNoFamilyOptsIntoNothing(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no list":   builtinTestAgent(),
		"no family": unattendedTestAgent(unattendedEntry(unattendedRowCeiling)),
	} {
		writes, problems := unattendedWrites(unattendedWriteEntries(agent), unattendedTestRows())
		if len(writes) != 0 || problems.any() {
			t.Errorf("%s: writes = %v, problems = %+v, want none", name, writes, problems)
		}
	}
	// With no entry, a policy that is not in force is not a problem either.
	if problems := (unattendedWriteProblems{policy: "the policy is gone"}); problems.any() || problems.message() != "" {
		t.Errorf("no list, policy gone: problems = %+v, want none", problems)
	}
}

// No row the operator ships names a ceiling, so an entry gives no schedule a
// write family in this release. The release that gives a row one changes this
// test with it.
func TestNoShippedRowTakesAWriteFamily(t *testing.T) {
	rows := builtinSchedules(builtinTestAgent())
	if len(rows) == 0 {
		t.Fatal("the shipped table is empty")
	}
	var entries []agentv1alpha1.AgentScheduleUnattendedWrite
	for _, row := range rows {
		if len(row.WriteCeiling) != 0 || len(row.Spec.Writes) != 0 {
			t.Errorf("the shipped row %s takes write families: ceiling %v, spec.writes %v", row.Name, row.WriteCeiling, row.Spec.Writes)
		}
		entries = append(entries, unattendedEntry(row.Name, agentv1alpha1.AgentScheduleWriteFamilyProposal))
	}
	if writes, _ := unattendedWrites(entries, rows); len(writes) != 0 {
		t.Errorf("an entry for each shipped row gives %v, want nothing", writes)
	}
}

// unattendedSettledRecord gives the rig's operator a test clock and brings
// the stored record to settled: one pass that stores the versions of the
// policy and of its binding and asks for a pass after the settle time, then
// the clock moves past the settle time, and one more pass. The rig's
// PlatformAgent has no entry at this time.
func unattendedSettledRecord(t *testing.T, g *builtinRig) *unattendedTestClock {
	t.Helper()
	clock := unattendedTestClockOf(g.r, time.Unix(1000, 0))
	if cond, requeue := g.pass(t); cond != nil || requeue != unattendedWritesSettle+unattendedWritesSettleMargin {
		t.Fatalf("the first pass, no entry: condition = %+v, requeue = %v, want no condition and a pass again in %v", cond, requeue, unattendedWritesSettle+unattendedWritesSettleMargin)
	}
	if record := unattendedStoredRecord(t, g); record == nil || record.Policy == nil || record.Settled {
		t.Fatalf("the first pass: the record = %+v, want the versions, not settled", record)
	}
	clock.pastTheSettleTime()
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("the pass after the settle time: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if record := unattendedStoredRecord(t, g); record == nil || !record.Settled {
		t.Fatalf("the pass after the settle time: the record = %+v, want it settled", record)
	}
	return clock
}

// unattendedWritesOf is spec.writes of the rig's schedule name. The list sets
// no spec.suspend.
func unattendedWritesOf(t *testing.T, g *builtinRig, name string) []agentv1alpha1.AgentScheduleWriteFamily {
	t.Helper()
	sched, ok := g.get(t, name)
	if !ok {
		t.Fatalf("%s is not rendered", name)
	}
	if sched.Spec.Suspend {
		t.Errorf("%s is suspended; the list sets no spec.suspend", name)
	}
	return sched.Spec.Writes
}

// The operator copies an entry to spec.writes only when the entry arrived
// while the admission policy and its binding were both in the cluster. With
// one of them gone it takes the copy out and says so. With both back the
// entry stays unused, and the condition names it, until it is removed and set
// again. spec.suspend is the same in each state.
func TestAnEntryIsInUseOnlyWhenItArrivedWhileThePolicyAndItsBindingAreThere(t *testing.T) {
	ctx := context.Background()
	policy, binding := unattendedPolicyObjects(t)
	g := newBuiltinRig(t, unattendedTestAgent(), unattendedTestRows(), policy, binding)
	entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)

	// The operator sees the policy and its binding first, for the settle
	// time, and then the entry.
	clock := unattendedSettledRecord(t, g)
	unattendedSetList(t, g, entry)
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("both in the cluster: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Fatalf("both in the cluster: spec.writes = %v, want %v", got, unattendedProposal())
	}
	if sched, _ := g.get(t, unattendedRowNone); len(sched.Spec.Writes) != 0 {
		t.Errorf("a row no entry names has spec.writes = %v", sched.Spec.Writes)
	}

	for _, gone := range []struct {
		kind   string
		object client.Object
	}{{"ValidatingAdmissionPolicy", policy}, {"ValidatingAdmissionPolicyBinding", binding}} {
		if err := g.c.Delete(ctx, gone.object); err != nil {
			t.Fatal(err)
		}
		cond, requeue := g.pass(t)
		if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
			!strings.Contains(cond.Message, gone.kind+" ") || !strings.Contains(cond.Message, "not in the cluster") || !strings.Contains(cond.Message, entry.Name) {
			t.Errorf("without the %s: condition = %+v, want %s naming it and the entry", gone.kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		}
		if requeue != unattendedWritesPolicyRetry {
			t.Errorf("without the %s: requeue = %v, want %v", gone.kind, requeue, unattendedWritesPolicyRetry)
		}
		if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
			t.Errorf("without the %s: spec.writes = %v, want the earlier copy taken out", gone.kind, got)
		}
		// The object made again is another object.
		gone.object.SetResourceVersion("")
		gone.object.SetUID(gone.object.GetUID() + "-again")
		if err := g.c.Create(ctx, gone.object); err != nil {
			t.Fatal(err)
		}
		cond, requeue = g.pass(t)
		if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
			!strings.Contains(cond.Message, entry.Name+": "+unattendedWritesUnusedNotSeenText) || !strings.Contains(cond.Message, "set it again") {
			t.Errorf("with the %s back: condition = %+v, want the entry named as not used, with what to do", gone.kind, cond)
		}
		// The record has new versions and is not settled: the pass comes again
		// after the settle time.
		if requeue != unattendedWritesSettle+unattendedWritesSettleMargin {
			t.Errorf("with the %s back: requeue = %v, want %v", gone.kind, requeue, unattendedWritesSettle+unattendedWritesSettleMargin)
		}
		if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
			t.Errorf("with the %s back: spec.writes = %v, want no copy: the entry was there before", gone.kind, got)
		}
		// Removed, a pass after the settle time, and set again: the entry
		// arrives with both there and the record settled.
		unattendedSetList(t, g)
		clock.pastTheSettleTime()
		if cond, requeue := g.pass(t); cond != nil || requeue != 0 || !unattendedStoredRecord(t, g).Settled {
			t.Errorf("with the %s back and the entry removed: condition = %+v, requeue = %v, record = %+v, want no condition and a settled record", gone.kind, cond, requeue, unattendedStoredRecord(t, g))
		}
		unattendedSetList(t, g, entry)
		if cond, _ := g.pass(t); cond != nil {
			t.Errorf("with the %s back and the entry set again: condition = %+v, want none", gone.kind, cond)
		}
		if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
			t.Errorf("with the %s back and the entry set again: spec.writes = %v, want %v", gone.kind, got, unattendedProposal())
		}
	}
}

// The policy and its binding as GKE Autopilot stores them, with a namespace
// selector that leaves out system namespaces by name, are in force for a
// PlatformAgent in another namespace: the record gets settled, and an entry
// that arrives then is used. A selector that leaves out the namespace of the
// PlatformAgent is a spec that differs.
func TestThePolicyAsAutopilotStoresItIsInForce(t *testing.T) {
	leftOut := func(names ...string) *metav1.LabelSelector {
		return &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
			Key: "kubernetes.io/metadata.name", Operator: metav1.LabelSelectorOpNotIn, Values: names,
		}}}
	}
	equivalent := admissionregistrationv1.Equivalent
	entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)

	policy, binding := unattendedPolicyObjects(t)
	autopilot := leftOut("kube-system", "gke-gmp-system", "gke-managed-cim")
	policy.Spec.MatchConstraints.NamespaceSelector = autopilot
	binding.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: autopilot.DeepCopy(), MatchPolicy: &equivalent}
	g := newBuiltinRig(t, unattendedTestAgent(), unattendedTestRows(), policy, binding)
	unattendedSettledRecord(t, g)
	unattendedSetList(t, g, entry)
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("the form of GKE Autopilot: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Errorf("the form of GKE Autopilot: spec.writes = %v, want %v", got, unattendedProposal())
	}

	for _, kind := range unattendedPolicyKinds {
		policy, binding := unattendedPolicyObjects(t)
		without := leftOut("kube-system", builtinTestNS)
		if kind == unattendedWritesPolicyKind {
			policy.Spec.MatchConstraints.NamespaceSelector = without
		} else {
			binding.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: without}
		}
		g := newBuiltinRig(t, unattendedTestAgent(entry), unattendedTestRows(), policy, binding)
		cond, _ := g.pass(t)
		if cond == nil || !strings.Contains(cond.Message, kind+" ") || !strings.Contains(cond.Message, "differs") {
			t.Errorf("a %s that leaves out the namespace of the PlatformAgent: condition = %+v, want it named as a spec that differs", kind, cond)
		}
		if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
			t.Errorf("a %s that leaves out the namespace of the PlatformAgent: spec.writes = %v, want none", kind, got)
		}
	}
}

// newUnattendedRigWithPolicyRead is newBuiltinRig whose client calls read,
// with the kind, before each read of the PlatformAgent, of the admission
// policy or of its binding, and fails that read with the error read returns.
func newUnattendedRigWithPolicyRead(t *testing.T, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, read func(kind string) error, objs ...client.Object) *builtinRig {
	t.Helper()
	base := []client.Object{agent, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: rows[0].Spec.ProfileRef.Name, Namespace: agent.Namespace}}}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append(base, objs...)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			kind := ""
			switch object := obj.(type) {
			case *agentv1alpha1.PlatformAgent:
				kind = unattendedPlatformAgentKind
			case *unstructured.Unstructured:
				kind = object.GetKind()
			}
			if kind != "" {
				if err := read(kind); err != nil {
					return err
				}
			}
			return c.Get(ctx, key, obj, opts...)
		}}).Build()
	rec := record.NewFakeRecorder(unattendedTestEventBuffer)
	r := &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }}
	return &builtinRig{c: c, r: r, agent: agent, rec: rec}
}

// Each pass reads the PlatformAgent, then the policy, then its binding, one
// time each, also for a PlatformAgent with no entry. An install that lacks
// the policy and has no entry gets no condition for it, and no record.
func TestEachPassReadsThePlatformAgentThenThePolicyThenItsBinding(t *testing.T) {
	var reads []string
	note := func(kind string) error { reads = append(reads, kind); return nil }
	want := append([]string{unattendedPlatformAgentKind}, unattendedPolicyKinds...)

	g := newUnattendedRigWithPolicyRead(t, builtinTestAgent(), unattendedTestRows(), note)
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("no entry and no policy: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	// The policy is not in the cluster, so the pass does not read the binding.
	if absent := want[:len(want)-1]; !slices.Equal(reads, absent) {
		t.Errorf("no entry and no policy: the reads are %v, want %v", reads, absent)
	}
	if record := unattendedStoredRecord(t, g); record != nil {
		t.Errorf("no entry and no policy: the record = %+v, want none", record)
	}

	reads = nil
	policy, binding := unattendedPolicyObjects(t)
	g = newUnattendedRigWithPolicyRead(t, builtinTestAgent(), unattendedTestRows(), note, policy, binding)
	unattendedTestClockOf(g.r, time.Unix(1000, 0))
	// The record gets the two versions and is not settled: the pass comes
	// again after the settle time, also with no entry.
	if cond, requeue := g.pass(t); cond != nil || requeue != unattendedWritesSettle+unattendedWritesSettleMargin {
		t.Errorf("no entry: condition = %+v, requeue = %v, want no condition and a pass again in %v", cond, requeue, unattendedWritesSettle+unattendedWritesSettleMargin)
	}
	if !slices.Equal(reads, want) {
		t.Errorf("no entry: the reads are %v, want %v", reads, want)
	}
	record := unattendedStoredRecord(t, g)
	if record == nil || record.Policy == nil || record.Binding == nil || len(record.Entries) != 0 {
		t.Fatalf("no entry: the record = %+v, want the two versions and no item", record)
	}
	if got, want := *record.Policy, (agentv1alpha1.UnattendedWritesObjectVersion{UID: string(policy.UID), Generation: policy.Generation}); got != want {
		t.Errorf("no entry: the record's policy version = %+v, want %+v", got, want)
	}

	reads = nil
	policy, binding = unattendedPolicyObjects(t)
	withEntry := unattendedTestAgent(unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal))
	g = newUnattendedRigWithPolicyRead(t, withEntry, unattendedTestRows(), note, policy, binding)
	g.pass(t)
	if !slices.Equal(reads, want) {
		t.Errorf("an entry: the reads are %v, want %v", reads, want)
	}
}

// A read of the policy or of its binding that the API server refuses, or that
// fails in another way, shows nothing of the two: at that pass no entry is
// used, the copy is taken out, the condition says which read, the record
// stays as it is, and the pass looks again. The next pass with two good reads
// uses the entry again: its mark is still checked.
func TestAReadOfThePolicyThatFailsMeansNoEntryIsUsedAtThatPass(t *testing.T) {
	failures := map[string]error{
		"refused": apierrors.NewForbidden(schema.GroupResource{Group: admissionregistrationv1.GroupName, Resource: "validatingadmissionpolicies"}, unattendedWritesPolicyName, errors.New("no get grant")),
		"failed":  apierrors.NewServiceUnavailable("the API server is busy"),
	}
	for name, failure := range failures {
		for _, kind := range unattendedPolicyKinds {
			failing := false
			read := func(read string) error {
				if failing && read == kind {
					return failure
				}
				return nil
			}
			entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)
			policy, binding := unattendedPolicyObjects(t)
			g := newUnattendedRigWithPolicyRead(t, unattendedTestAgent(), unattendedTestRows(), read, policy, binding)
			unattendedSettledRecord(t, g)
			unattendedSetList(t, g, entry)
			if cond, _ := g.pass(t); cond != nil {
				t.Fatalf("%s, %s: before the failure: condition = %+v, want none", name, kind, cond)
			}
			if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
				t.Fatalf("%s, %s: before the failure: spec.writes = %v, want %v", name, kind, got, unattendedProposal())
			}
			before := unattendedStoredRecord(t, g)

			failing = true
			cond, requeue := g.pass(t)
			if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
				!strings.Contains(cond.Message, kind+" ") || !strings.Contains(cond.Message, entry.Name) || strings.Contains(cond.Message, "set it again") {
				t.Errorf("%s, %s: condition = %+v, want %s naming the read and the entry, with nothing to set again", name, kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
			}
			if requeue != unattendedWritesPolicyRetry {
				t.Errorf("%s, %s: requeue = %v, want %v", name, kind, requeue, unattendedWritesPolicyRetry)
			}
			if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
				t.Errorf("%s, %s: spec.writes = %v, want the copy taken out", name, kind, got)
			}
			if after := unattendedStoredRecord(t, g); !reflect.DeepEqual(before, after) {
				t.Errorf("%s, %s: the record changed at the pass with the failed read: %+v, then %+v", name, kind, before, after)
			}

			failing = false
			if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
				t.Errorf("%s, %s: after the failure: condition = %+v, requeue = %v, want none", name, kind, cond, requeue)
			}
			if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
				t.Errorf("%s, %s: after the failure: spec.writes = %v, want %v again", name, kind, got, unattendedProposal())
			}
			if after := unattendedStoredRecord(t, g); !reflect.DeepEqual(before, after) || after.Entries[0].Mark != agentv1alpha1.UnattendedWriteMarkChecked {
				t.Errorf("%s, %s: after the failure: the record = %+v, want it as before, the entry checked", name, kind, after)
			}
		}
	}
}

// A read of the policy or of its binding that fails while the stored record
// has the two versions and is not settled, with no entry in the list: the
// pass looks again, so that the record gets settled with no other event. A
// settled record with no entry asks for no pass.
func TestAFailedReadWithAnUnsettledRecordAndNoEntryLooksAgain(t *testing.T) {
	failure := apierrors.NewServiceUnavailable("the API server is busy")
	for _, kind := range unattendedPolicyKinds {
		failing := false
		read := func(read string) error {
			if failing && read == kind {
				return failure
			}
			return nil
		}
		policy, binding := unattendedPolicyObjects(t)
		g := newUnattendedRigWithPolicyRead(t, unattendedTestAgent(), unattendedTestRows(), read, policy, binding)
		clock := unattendedTestClockOf(g.r, time.Unix(1000, 0))
		if cond, requeue := g.pass(t); cond != nil || requeue != unattendedWritesSettle+unattendedWritesSettleMargin {
			t.Fatalf("%s: the first pass: condition = %+v, requeue = %v, want no condition and a pass again in %v", kind, cond, requeue, unattendedWritesSettle+unattendedWritesSettleMargin)
		}
		before := unattendedStoredRecord(t, g)
		if before == nil || before.Policy == nil || before.Settled {
			t.Fatalf("%s: the first pass: the record = %+v, want the versions, not settled", kind, before)
		}

		failing = true
		clock.pastTheSettleTime()
		cond, requeue := g.pass(t)
		if cond != nil {
			t.Errorf("%s: a failed read with no entry: condition = %+v, want none", kind, cond)
		}
		if requeue != unattendedWritesPolicyRetry {
			t.Errorf("%s: a failed read with a record that is not settled: requeue = %v, want %v", kind, requeue, unattendedWritesPolicyRetry)
		}
		if after := unattendedStoredRecord(t, g); !reflect.DeepEqual(before, after) {
			t.Errorf("%s: the record changed at the pass with the failed read: %+v, then %+v", kind, before, after)
		}

		failing = false
		if cond, requeue := g.pass(t); cond != nil || requeue != 0 || !unattendedStoredRecord(t, g).Settled {
			t.Errorf("%s: after the failure: condition = %+v, requeue = %v, record = %+v, want no condition, no pass again and a settled record", kind, cond, requeue, unattendedStoredRecord(t, g))
		}
		failing = true
		if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
			t.Errorf("%s: a failed read with a settled record and no entry: condition = %+v, requeue = %v, want none", kind, cond, requeue)
		}
	}
}

// An API server that does not serve the kind of the policy (Kubernetes 1.29,
// where the chart installs no policy) is a policy that is not in the
// cluster, not a failed read: the entry is unchecked, and the condition says
// that the object is not in the cluster.
func TestAKindThatTheAPIServerDoesNotServeIsAPolicyThatIsNotInTheCluster(t *testing.T) {
	for _, kind := range unattendedPolicyKinds {
		notServed := &apimeta.NoKindMatchError{
			GroupKind:        schema.GroupKind{Group: admissionregistrationv1.GroupName, Kind: kind},
			SearchedVersions: []string{admissionregistrationv1.SchemeGroupVersion.Version},
		}
		read := func(read string) error {
			if read == kind {
				return notServed
			}
			return nil
		}
		entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)
		policy, binding := unattendedPolicyObjects(t)
		g := newUnattendedRigWithPolicyRead(t, unattendedTestAgent(entry), unattendedTestRows(), read, policy, binding)
		cond, requeue := g.pass(t)
		if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
			!strings.Contains(cond.Message, kind+" ") || !strings.Contains(cond.Message, "not in the cluster") || !strings.Contains(cond.Message, entry.Name) {
			t.Errorf("%s not served: condition = %+v, want %s naming it as not in the cluster, and the entry", kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		}
		if requeue != unattendedWritesPolicyRetry {
			t.Errorf("%s not served: requeue = %v, want %v", kind, requeue, unattendedWritesPolicyRetry)
		}
		if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
			t.Errorf("%s not served: spec.writes = %v, want none", kind, got)
		}
		stored := unattendedStoredRecord(t, g)
		if stored == nil || stored.Policy != nil || len(stored.Entries) != 1 || stored.Entries[0].Mark != agentv1alpha1.UnattendedWriteMarkUnchecked {
			t.Errorf("%s not served: the record = %+v, want no version and the entry unchecked", kind, stored)
		}
	}
}

// A read of the PlatformAgent that fails is the pass's error: no schedule is
// written.
func TestAReadOfThePlatformAgentThatFailsEndsThePass(t *testing.T) {
	failure := apierrors.NewServiceUnavailable("the API server is busy")
	read := func(kind string) error {
		if kind == unattendedPlatformAgentKind {
			return failure
		}
		return nil
	}
	g := newUnattendedRigWithPolicyRead(t, builtinTestAgent(), unattendedTestRows(), read)
	if _, _, err := g.r.reconcileBuiltinSchedules(context.Background(), g.agent); !errors.Is(err, failure) {
		t.Errorf("err = %v, want the failed read of the PlatformAgent", err)
	}
	if _, ok := g.get(t, unattendedRowCeiling); ok {
		t.Errorf("the pass rendered a schedule after the failed read")
	}
}

// A status write of the record that fails means no entry is used at that
// pass: the copy of an earlier pass is taken out, the condition says that the
// record is not stored, and the pass runs again soon.
func TestARecordThatIsNotStoredMeansNoEntryIsUsedAtThatPass(t *testing.T) {
	failure := apierrors.NewServiceUnavailable("the API server is busy")
	failing := false
	entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	second := unattendedEntry(unattendedRowNone)
	policy, binding := unattendedPolicyObjects(t)
	agent := unattendedTestAgent()
	base := []client.Object{agent, policy, binding, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: unattendedTestRows()[0].Spec.ProfileRef.Name, Namespace: agent.Namespace}}}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(base...).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{SubResourceUpdate: func(ctx context.Context, c client.Client, subResourceName string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			if failing {
				return failure
			}
			return c.SubResource(subResourceName).Update(ctx, obj, opts...)
		}}).Build()
	g := &builtinRig{c: c, agent: agent, rec: record.NewFakeRecorder(unattendedTestEventBuffer), r: &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return unattendedTestRows() }}}
	unattendedSettledRecord(t, g)
	unattendedSetList(t, g, entry)
	g.pass(t)
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Fatalf("before the failure: spec.writes = %v, want %v", got, unattendedProposal())
	}
	before := unattendedStoredRecord(t, g)
	held := g.agent.Status.UnattendedWrites.DeepCopy()

	// A second entry arrives, so the pass has a new record to store.
	unattendedSetList(t, g, entry, second)
	failing = true
	cond, requeue := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured || !strings.Contains(cond.Message, "did not store its record") {
		t.Errorf("condition = %+v, want %s saying that the record is not stored", cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
	}
	if requeue != unattendedWritesRecordRetry {
		t.Errorf("requeue = %v, want %v", requeue, unattendedWritesRecordRetry)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
		t.Errorf("spec.writes = %v, want the copy of the earlier pass taken out", got)
	}
	if after := unattendedStoredRecord(t, g); !reflect.DeepEqual(before, after) {
		t.Errorf("the stored record changed: %+v, then %+v", before, after)
	}
	if !reflect.DeepEqual(g.agent.Status.UnattendedWrites, held) {
		t.Errorf("the reconcile's object got a record that is not stored: %+v, want %+v", g.agent.Status.UnattendedWrites, held)
	}

	failing = false
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the next pass: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Errorf("the next pass: spec.writes = %v, want %v again", got, unattendedProposal())
	}
	after := unattendedStoredRecord(t, g)
	if after == nil || len(after.Entries) != 2 || after.Entries[0].Mark != agentv1alpha1.UnattendedWriteMarkChecked || after.Entries[1].Mark != agentv1alpha1.UnattendedWriteMarkChecked {
		t.Errorf("the next pass: the record = %+v, want the two entries checked", after)
	}
	if !reflect.DeepEqual(g.agent.Status.UnattendedWrites, after) {
		t.Errorf("the reconcile's object holds %+v, want the stored record %+v", g.agent.Status.UnattendedWrites, after)
	}
}

// The pass reads the PlatformAgent, the policy and its binding through the
// operator's reader with no cache (a2aReader), not through the manager's
// client, whose reads come from a cache. Here each read of one of the three
// through the manager's client fails. The pass still sees the entry arrive
// and uses it, and the manager's client gets no such read.
func TestThePassReadsThroughTheReaderWithNoCache(t *testing.T) {
	policy, binding := unattendedPolicyObjects(t)
	agent := unattendedTestAgent()
	rows := unattendedTestRows()
	base := []client.Object{agent, policy, binding, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: rows[0].Spec.ProfileRef.Name, Namespace: agent.Namespace}}}
	direct := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(base...).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	var throughTheManager []string
	manager := interceptor.NewClient(direct, interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
		kind := ""
		switch object := obj.(type) {
		case *agentv1alpha1.PlatformAgent:
			kind = unattendedPlatformAgentKind
		case *admissionregistrationv1.ValidatingAdmissionPolicy:
			kind = unattendedWritesPolicyKind
		case *admissionregistrationv1.ValidatingAdmissionPolicyBinding:
			kind = unattendedWritesBindingKind
		case *unstructured.Unstructured:
			if slices.Contains(unattendedPolicyKinds, object.GetKind()) {
				kind = object.GetKind()
			}
		}
		if kind == "" {
			return c.Get(ctx, key, obj, opts...)
		}
		throughTheManager = append(throughTheManager, kind)
		return apierrors.NewServiceUnavailable("a read of the " + kind + " through the manager's client")
	}})
	g := &builtinRig{c: direct, agent: agent, rec: record.NewFakeRecorder(unattendedTestEventBuffer), r: &PlatformAgentReconciler{
		Client: manager, APIReader: direct, Scheme: direct.Scheme(),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows },
	}}

	unattendedSettledRecord(t, g)
	unattendedSetList(t, g, unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal))
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the entry arrived: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Errorf("the entry arrived: spec.writes = %v, want %v", got, unattendedProposal())
	}
	if len(throughTheManager) != 0 {
		t.Errorf("the pass read %v through the manager's client, want each of these reads through the reader with no cache", throughTheManager)
	}
}

// The stored record of a pass is the one of the pass's own read of the
// PlatformAgent, not the one on the reconcile's object. Here the reconcile's
// object carries an older record, in which the entry is checked, and the
// stored record says unchecked: the entry is not used, and the pass writes no
// record.
func TestThePassTakesTheStoredRecordFromItsOwnRead(t *testing.T) {
	policy, binding := unattendedPolicyObjects(t)
	entry := unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	// The entry is there at the first pass, so the stored record marks it unchecked.
	g := newBuiltinRig(t, unattendedTestAgent(entry), unattendedTestRows(), policy, binding)
	g.pass(t)
	stored := &agentv1alpha1.PlatformAgent{}
	if err := g.c.Get(context.Background(), client.ObjectKeyFromObject(g.agent), stored); err != nil {
		t.Fatal(err)
	}
	record := stored.Status.UnattendedWrites
	if record == nil || len(record.Entries) != 1 || record.Entries[0].Mark != agentv1alpha1.UnattendedWriteMarkUnchecked || record.Policy == nil || record.Binding == nil {
		t.Fatalf("the stored record = %+v, want the two versions and the entry unchecked; the fixture would not show the case", record)
	}

	older := stored.DeepCopy()
	older.Status.UnattendedWrites.Entries[0].Mark = agentv1alpha1.UnattendedWriteMarkChecked
	cond, _, err := g.r.reconcileBuiltinSchedules(context.Background(), older)
	if err != nil {
		t.Fatal(err)
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured || !strings.Contains(cond.Message, entry.Name+": "+unattendedWritesUnusedNotSeenText) {
		t.Errorf("condition = %+v, want %s naming the entry as not used", cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); len(got) != 0 {
		t.Errorf("spec.writes = %v, want none: the stored record marks the entry unchecked", got)
	}
	after := &agentv1alpha1.PlatformAgent{}
	if err := g.c.Get(context.Background(), client.ObjectKeyFromObject(g.agent), after); err != nil {
		t.Fatal(err)
	}
	if after.ResourceVersion != stored.ResourceVersion || !reflect.DeepEqual(after.Status.UnattendedWrites, record) {
		t.Errorf("the pass wrote the PlatformAgent: the record %+v at resourceVersion %s, then %+v at %s", record, stored.ResourceVersion, after.Status.UnattendedWrites, after.ResourceVersion)
	}
}

// The problems join the BuiltinSchedules condition: alone they are its
// reason, and beside a more serious one they add to its message.
func TestUnattendedWriteProblemsJoinTheBuiltinSchedulesCondition(t *testing.T) {
	agent := unattendedTestAgent()
	problems := unattendedWriteProblems{unknown: []string{"no-such-schedule"}}
	if cond := (unattendedWriteProblems{}).onto(agent, nil); cond != nil {
		t.Errorf("no problem and no condition: %+v, want none", cond)
	}
	alone := problems.onto(agent, nil)
	if alone == nil || alone.Type != builtinSchedulesConditionType || alone.Status != metav1.ConditionFalse ||
		alone.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured || !strings.Contains(alone.Message, "no-such-schedule") {
		t.Errorf("alone: %+v", alone)
	}
	other := &metav1.Condition{Type: builtinSchedulesConditionType, Status: metav1.ConditionFalse, Reason: builtinSchedulesReasonOverrideUnknown, Message: "an override"}
	joined := problems.onto(agent, other)
	if joined.Reason != builtinSchedulesReasonOverrideUnknown || !strings.HasPrefix(joined.Message, "an override; ") || !strings.Contains(joined.Message, "no-such-schedule") {
		t.Errorf("beside another reason: %+v", joined)
	}
	if !slices.Contains(builtinSchedulesConditionReasons, builtinSchedulesReasonUnattendedWriteNotHonoured) {
		t.Errorf("%s is not among the condition's documented reasons", builtinSchedulesReasonUnattendedWriteNotHonoured)
	}
}

// spec.writes is the operator's to copy: a schedule that is no built-in and
// carries it is not accepted.
func TestOnlyABuiltinScheduleMayCarryWrites(t *testing.T) {
	sched := userSchedule("mine")
	sched.Spec.Writes = unattendedProposal()
	if msg := agentScheduleScriptProblem(sched, agentv1alpha1.AgentScheduleOriginUser); !strings.Contains(msg, "spec.writes") {
		t.Errorf("a user schedule with spec.writes: %q, want it refused for spec.writes", msg)
	}
	if msg := agentScheduleScriptProblem(sched, agentv1alpha1.AgentScheduleOriginBuiltin); msg != "" {
		t.Errorf("a built-in with spec.writes: %q, want accepted", msg)
	}
}

// loadAdmissionPolicyFile is the policy and the binding of a file of
// config/admission.
func loadAdmissionPolicyFile(t *testing.T, path string) (admissionregistrationv1.ValidatingAdmissionPolicy, admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	documents := strings.Split(string(raw), "\n---\n")
	if len(documents) != 2 {
		t.Fatalf("%s holds %d documents, want the policy and its binding", path, len(documents))
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := yaml.UnmarshalStrict([]byte(documents[0]), &policy); err != nil {
		t.Fatalf("%s: the policy: %v", path, err)
	}
	if err := yaml.UnmarshalStrict([]byte(documents[1]), &binding); err != nil {
		t.Fatalf("%s: the binding: %v", path, err)
	}
	return policy, binding
}

// policyVariable is the expression of the policy's variable name.
func policyVariable(t *testing.T, policy admissionregistrationv1.ValidatingAdmissionPolicy, name string) string {
	t.Helper()
	for _, variable := range policy.Spec.Variables {
		if variable.Name == name {
			return variable.Expression
		}
	}
	t.Fatalf("the policy %s has no variable %s", policy.Name, name)
	return ""
}

// The policy decides that an entry is unchanged by comparing its keys one by
// one. So each key of an entry in the CRD must be a key the policy compares:
// a new key fails here until the policy's `unchecked` variable compares it.
// A new key also needs a look at the operator's digest of an entry
// (unattendedWriteDigest): two entries that the policy takes as equal have
// one digest. The policy compares repositories as one list, so a key of a
// repository item is no key of this list.
func TestThePolicyComparesEachKeyOfAnEntry(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatal(err)
	}
	policy, _ := loadAdmissionPolicyFile(t, unattendedWritesPolicyFile)
	unchecked := policyVariable(t, policy, "unchecked")
	for i, spec := range crdSpecSchemas(t, parseCRD(t, raw)) {
		item := spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)[unattendedListField].(map[string]any)["items"].(map[string]any)
		keys := slices.Sorted(maps.Keys(item["properties"].(map[string]any)))
		if !slices.Equal(keys, []string{"families", "name", "repositories", "setBy"}) {
			t.Errorf("version %d: an entry has the keys %v, want [families name repositories setBy]: a new key needs a comparison in the policy's unchecked variable, a look at the operator's digest of an entry, and then this list", i, keys)
		}
		for _, key := range keys {
			if !strings.Contains(unchecked, "o."+key) || !strings.Contains(unchecked, "e."+key) {
				t.Errorf("version %d: the policy's unchecked variable does not compare the key %s of a stored and of a sent entry", i, key)
			}
		}
	}
}

// The policy's hold on the web console selects the console by the expression
// the console's own policy matches it with, and its names are the ones the
// operator reads.
func TestTheUnattendedWritesPolicyMatchesTheConsoleAsItsOwnPolicyDoes(t *testing.T) {
	policy, binding := loadAdmissionPolicyFile(t, unattendedWritesPolicyFile)
	if policy.Name != unattendedWritesPolicyName || binding.Name != unattendedWritesPolicyName || binding.Spec.PolicyName != unattendedWritesPolicyName {
		t.Errorf("the names are %q, %q and policyName %q, want %q for each: the operator reads them by that name",
			policy.Name, binding.Name, binding.Spec.PolicyName, unattendedWritesPolicyName)
	}
	console, _ := loadAdmissionPolicyFile(t, webConsoleCRPolicyFile)
	if len(console.Spec.MatchConditions) != 1 {
		t.Fatalf("the console's policy has %d match conditions, want 1", len(console.Spec.MatchConditions))
	}
	held := policyVariable(t, policy, "isWebConsole")
	if normalizeCEL(held) != normalizeCEL(console.Spec.MatchConditions[0].Expression) {
		t.Errorf("isWebConsole = %q, want the console policy's match condition %q", held, console.Spec.MatchConditions[0].Expression)
	}
}
