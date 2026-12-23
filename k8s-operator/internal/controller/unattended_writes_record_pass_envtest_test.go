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
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator's record of spec.schedules.unattendedWrites
// (platformagent_unattended_writes_record.go): the operator of this commit
// against a real API server and the shipped policy file. Each test names its
// number in the list of tests of the record. Tests 10 to 12 and the failed
// read put a step between two calls of one pass, or fail one call, through
// unattendedSteppedClient; the API server below it is the real one, so a
// refused write is the refusal of the API server.

const (
	// unattendedRecordReconciles is the most reconciles a test gives the whole
	// reconcile to come to rest. It is a far backstop, not a measure.
	unattendedRecordReconciles = 8
	// unattendedNotSettledRequeue is the requeue of a pass that leaves a
	// record with the two versions that is not settled, with the test clock:
	// that clock does not move inside a pass.
	unattendedNotSettledRequeue = unattendedWritesSettle + unattendedWritesSettleMargin
)

// unattendedSteppedClient is a client with a step before a Get and before a
// status update.
type unattendedSteppedClient struct {
	client.Client
	// beforeGet runs before each Get, with the object that the Get reads
	// into. An error that it returns is the Get's.
	beforeGet func(obj client.Object) error
	// beforeStatusUpdate runs before each status update. An error that it
	// returns is the update's.
	beforeStatusUpdate func() error
}

func (c *unattendedSteppedClient) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if c.beforeGet != nil {
		if err := c.beforeGet(obj); err != nil {
			return err
		}
	}
	return c.Client.Get(ctx, key, obj, opts...)
}

func (c *unattendedSteppedClient) Status() client.SubResourceWriter {
	return &unattendedSteppedStatus{SubResourceWriter: c.Client.Status(), stepped: c}
}

type unattendedSteppedStatus struct {
	client.SubResourceWriter
	stepped *unattendedSteppedClient
}

func (s *unattendedSteppedStatus) Update(ctx context.Context, obj client.Object, opts ...client.SubResourceUpdateOption) error {
	if s.stepped.beforeStatusUpdate != nil {
		if err := s.stepped.beforeStatusUpdate(); err != nil {
			return err
		}
	}
	return s.SubResourceWriter.Update(ctx, obj, opts...)
}

// onceBeforeTheReadOf runs step one time, before the first read of the
// admission object of kind. An error that step returns is that read's.
func (c *unattendedSteppedClient) onceBeforeTheReadOf(kind string, step func() error) {
	c.beforeGet = func(obj client.Object) error {
		if stored, ok := obj.(*unstructured.Unstructured); !ok || stored.GetKind() != kind {
			return nil
		}
		c.beforeGet = nil
		return step()
	}
}

// onceBeforeTheStatusUpdate runs step one time, before the next status
// update. An error that step returns is the update's.
func (c *unattendedSteppedClient) onceBeforeTheStatusUpdate(step func() error) {
	c.beforeStatusUpdate = func() error {
		c.beforeStatusUpdate = nil
		return step()
	}
}

// unattendedRecordRig is unattendedPolicyRig with the operator, two built-in
// rows that take the proposal family, and one PlatformAgent.
type unattendedRecordRig struct {
	*unattendedPolicyRig
	// stepped is the client that the operator reads and writes through.
	stepped *unattendedSteppedClient
	// clock is the clock of the operator.
	clock *unattendedTestClock
	r     *PlatformAgentReconciler
	rows  []builtinSchedule
}

// newUnattendedRecordRig is the rig, with the shipped policy file applied
// when policy is set.
func newUnattendedRecordRig(t *testing.T, namespace string, policy bool) *unattendedRecordRig {
	t.Helper()
	g := &unattendedRecordRig{unattendedPolicyRig: newUnattendedPolicyRig(t, namespace)}
	if policy {
		applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	}
	ceiling := func(row *builtinSchedule) {
		row.WriteCeiling = []agentv1alpha1.AgentScheduleWriteFamily{agentv1alpha1.AgentScheduleWriteFamilyProposal}
	}
	g.rows = []builtinSchedule{builtinTestRow(unattendedPolicyRowFirst, ceiling), builtinTestRow(unattendedPolicyRowSecond, ceiling)}
	profile := testAgentProfile(g.namespace, g.rows[0].Spec.ProfileRef.Name)
	mustCreate(g.ctx, t, g.admin, &profile)
	g.stepped = &unattendedSteppedClient{Client: g.admin}
	g.r = g.operator(g.stepped)
	g.clock = unattendedTestClockOf(g.r, time.Unix(1000, 0))
	return g
}

// operator is an operator that reads and writes through c.
func (g *unattendedRecordRig) operator(c client.Client) *PlatformAgentReconciler {
	return &PlatformAgentReconciler{
		Client: c, APIReader: c, Scheme: c.Scheme(), Recorder: record.NewFakeRecorder(unattendedPolicyEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return g.rows },
	}
}

// first and second are an entry for each row. Each one names the admin
// account.
func (g *unattendedRecordRig) first() agentv1alpha1.AgentScheduleUnattendedWrite {
	return g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

func (g *unattendedRecordRig) second() agentv1alpha1.AgentScheduleUnattendedWrite {
	return g.entry(unattendedPolicyRowSecond, unattendedPolicyAdmin, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// create is the admin account's create of the PlatformAgent with entries.
func (g *unattendedRecordRig) create(t *testing.T, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) {
	t.Helper()
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, entries...)); err != nil {
		t.Fatal(err)
	}
}

// set is the admin account's update of the list to entries.
func (g *unattendedRecordRig) set(t *testing.T, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) {
	t.Helper()
	if err := g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent, entries...); err != nil {
		t.Fatal(err)
	}
}

// pass is one pass of the rig's operator over the built-in schedules.
func (g *unattendedRecordRig) pass(t *testing.T) (*metav1.Condition, time.Duration) {
	t.Helper()
	return g.passOf(t, g.r)
}

func (g *unattendedRecordRig) passOf(t *testing.T, r *PlatformAgentReconciler) (*metav1.Condition, time.Duration) {
	t.Helper()
	cond, requeue, err := r.reconcileBuiltinSchedules(g.ctx, g.stored(t, unattendedPolicyAgent))
	if err != nil {
		t.Fatalf("reconciling the built-in schedules: %v", err)
	}
	return cond, requeue
}

// settle moves the operator's clock past the settle time and runs a pass:
// the stored record is settled after it, and a new entry can get checked.
func (g *unattendedRecordRig) settle(t *testing.T) {
	t.Helper()
	g.clock.pastTheSettleTime()
	g.pass(t)
	if record := g.record(t); record == nil || !record.Settled {
		t.Fatalf("after the settle time and a pass the record = %+v, want it settled", record)
	}
}

// record is the stored record.
func (g *unattendedRecordRig) record(t *testing.T) *agentv1alpha1.UnattendedWritesStatus {
	t.Helper()
	return g.stored(t, unattendedPolicyAgent).Status.UnattendedWrites
}

// wantMarks checks the stored record against want, the mark of each entry of
// the stored list by its name: one item for each entry, and no other item.
func (g *unattendedRecordRig) wantMarks(t *testing.T, what string, want map[string]agentv1alpha1.UnattendedWriteMark) {
	t.Helper()
	agent := g.stored(t, unattendedPolicyAgent)
	got := map[string]agentv1alpha1.UnattendedWriteMark{}
	var items []agentv1alpha1.UnattendedWriteEntryStatus
	if agent.Status.UnattendedWrites != nil {
		items = agent.Status.UnattendedWrites.Entries
	}
	for _, entry := range unattendedWriteEntries(agent) {
		digest := unattendedWriteDigest(entry)
		if i := slices.IndexFunc(items, func(item agentv1alpha1.UnattendedWriteEntryStatus) bool { return item.Digest == digest }); i >= 0 {
			got[entry.Name] = items[i].Mark
		}
	}
	if !maps.Equal(got, want) || len(items) != len(want) {
		t.Errorf("%s: the marks are %v in a record of %d items, want %v and no other item", what, got, len(items), want)
	}
}

// wantWrites checks spec.writes of the built-in schedule row.
func (g *unattendedRecordRig) wantWrites(t *testing.T, what, row string, want ...agentv1alpha1.AgentScheduleWriteFamily) {
	t.Helper()
	sched := &agentv1alpha1.AgentSchedule{}
	if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: g.namespace, Name: row}, sched); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(sched.Spec.Writes, want) {
		t.Errorf("%s: spec.writes of %s = %v, want %v", what, row, sched.Spec.Writes, want)
	}
}

// wantUnattendedWriteNamed checks that cond is the condition of an entry that
// is not honoured, and that its message holds each of parts.
func wantUnattendedWriteNamed(t *testing.T, what string, cond *metav1.Condition, parts ...string) {
	t.Helper()
	if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured {
		t.Errorf("%s: condition = %+v, want %s", what, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		return
	}
	for _, part := range parts {
		if !strings.Contains(cond.Message, part) {
			t.Errorf("%s: the condition does not hold %q: %s", what, part, cond.Message)
		}
	}
}

// unattendedUncheckedText is the text of the condition for the entry name
// that was in the list before the operator saw the policy in force.
func unattendedUncheckedText(name string) string {
	return name + ": " + unattendedWritesUnusedNotSeenText
}

// makeAgain creates object, which was deleted, again: another object with
// the same name and spec.
func (g *unattendedRecordRig) makeAgain(t *testing.T, object client.Object) {
	t.Helper()
	object.SetResourceVersion("")
	object.SetUID("")
	if err := g.admin.Create(g.ctx, object); err != nil {
		t.Fatal(err)
	}
}

// startWithACheckedEntry is the start of most tests: the operator sees the
// policy in force with an empty list, then the first entry arrives, and a
// pass marks it checked and copies it.
func (g *unattendedRecordRig) startWithACheckedEntry(t *testing.T) {
	t.Helper()
	g.create(t)
	if cond, requeue := g.pass(t); cond != nil || requeue != unattendedNotSettledRequeue {
		t.Fatalf("the first pass, with no entry: condition = %+v, requeue = %v, want no condition and a pass again in %v", cond, requeue, unattendedNotSettledRequeue)
	}
	g.settle(t)
	g.set(t, g.first())
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("the pass after the entry arrived: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	g.wantMarks(t, "the start", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the start", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	if t.Failed() {
		t.FailNow()
	}
}

// policyGoesAndComesBack deletes the policy, has the pipeline account write
// entries as the list while nothing checks setBy, and makes the policy again.
func (g *unattendedRecordRig) policyGoesAndComesBack(t *testing.T, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) {
	t.Helper()
	policy, _ := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
	// Wait for the existing policy to be enforced before deleting it so
	// awaitEnforced(t, false) cannot pass while the initial create is still
	// compiling and later activate ahead of the queued delete.
	g.awaitEnforced(t, true)
	if err := g.admin.Delete(g.ctx, policy); err != nil {
		t.Fatal(err)
	}
	g.awaitEnforced(t, false)
	if err := g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, entries...); err != nil {
		t.Fatalf("an entry written while the policy is gone: %v", err)
	}
	g.makeAgain(t, policy)
}

// Test 1: an entry that arrives while the policy is in force at both passes
// is checked and is copied to spec.writes. A pass with nothing new writes
// nothing to the PlatformAgent.
func TestUnattendedWritesRecord01AnEntryThatArrivesWhileThePolicyIsInForceIsChecked(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-1", true)
	g.create(t)
	if cond, requeue := g.pass(t); cond != nil || requeue != unattendedNotSettledRequeue {
		t.Fatalf("the first pass, with no entry: condition = %+v, requeue = %v, want no condition and a pass again in %v", cond, requeue, unattendedNotSettledRequeue)
	}
	policy, binding := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
	want := &agentv1alpha1.UnattendedWritesStatus{
		Policy:  &agentv1alpha1.UnattendedWritesObjectVersion{UID: string(policy.UID), Generation: policy.Generation},
		Binding: &agentv1alpha1.UnattendedWritesObjectVersion{UID: string(binding.UID), Generation: binding.Generation},
	}
	if got := g.record(t); !reflect.DeepEqual(got, want) {
		t.Fatalf("the record after the first pass = %+v, want the two versions and no item: %+v", got, want)
	}

	g.settle(t)
	g.set(t, g.first())
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the entry arrived: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	g.wantMarks(t, "the entry arrived", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the entry arrived", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	g.wantWrites(t, "the entry arrived", unattendedPolicyRowSecond)

	version := g.stored(t, unattendedPolicyAgent).ResourceVersion
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("a pass with nothing new: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := g.stored(t, unattendedPolicyAgent).ResourceVersion; got != version {
		t.Errorf("a pass with nothing new wrote the PlatformAgent: resourceVersion %s, then %s", version, got)
	}
	g.wantWrites(t, "a pass with nothing new", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// Test 1 through Reconcile: the record is stored, the entry is copied, and
// the status write of the reconcile after the record's write ends as a
// requeue with no error. The status that the reconcile then writes holds the
// record.
func TestUnattendedWritesRecord01ThroughTheWholeReconcile(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-reconcile", true)
	g.create(t)
	mustCreate(g.ctx, t, g.admin, shellSandboxKeysSecret(g.stored(t, unattendedPolicyAgent)))
	req := ctrl.Request{NamespacedName: types.NamespacedName{Namespace: g.namespace, Name: unattendedPolicyAgent}}
	// rest reconciles until a reconcile wrote the status of the current
	// generation and the next one changes nothing.
	rest := func(what string) {
		t.Helper()
		for range unattendedRecordReconciles {
			before := g.stored(t, unattendedPolicyAgent)
			if _, err := g.r.Reconcile(g.ctx, req); err != nil {
				t.Fatalf("%s: Reconcile: %v", what, err)
			}
			after := g.stored(t, unattendedPolicyAgent)
			if after.Status.ObservedGeneration == after.Generation && reflect.DeepEqual(before.Status.UnattendedWrites, after.Status.UnattendedWrites) &&
				before.Status.ObservedGeneration == after.Status.ObservedGeneration {
				return
			}
		}
		t.Fatalf("%s: the reconcile did not come to rest in %d passes", what, unattendedRecordReconciles)
	}
	rest("no entry")
	if record := g.record(t); record == nil || record.Policy == nil || record.Binding == nil {
		t.Fatalf("no entry: the record = %+v, want the two versions", record)
	}

	// The record is settled after the settle time, and then the entry arrives.
	g.clock.pastTheSettleTime()
	rest("after the settle time")
	if record := g.record(t); record == nil || !record.Settled {
		t.Fatalf("after the settle time: the record = %+v, want it settled", record)
	}
	g.set(t, g.first())
	rest("the entry arrived")
	g.wantMarks(t, "the entry arrived", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the entry arrived", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	agent := g.stored(t, unattendedPolicyAgent)
	if cond := meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType); cond != nil {
		t.Errorf("the entry arrived: the %s condition = %+v, want none", builtinSchedulesConditionType, cond)
	}

	// An entry that the operator does not use is named on the stored condition.
	policy, _ := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
	if err := g.admin.Delete(g.ctx, policy); err != nil {
		t.Fatal(err)
	}
	g.makeAgain(t, policy)
	// The first reconcile sees the new policy and stores the record; its later
	// status write ends as a requeue. The second reconcile sees the entry only
	// as unchecked, and it is the one that stores the condition. The stored
	// text is true for an entry that was in use until the policy changed.
	for _, pass := range []string{"the first reconcile after the policy is made again", "the second reconcile"} {
		if _, err := g.r.Reconcile(g.ctx, req); err != nil {
			t.Fatalf("%s: Reconcile: %v", pass, err)
		}
		g.wantMarks(t, pass, map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
		g.wantWrites(t, pass, unattendedPolicyRowFirst)
	}
	agent = g.stored(t, unattendedPolicyAgent)
	wantUnattendedWriteNamed(t, "the stored condition of the second reconcile", meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType),
		unattendedPolicyRowFirst+": "+unattendedWritesUnusedNotSeenText, "the policy or its binding changed since", "set it again")
	// It is the same text at rest.
	rest("the policy made again")
	agent = g.stored(t, unattendedPolicyAgent)
	wantUnattendedWriteNamed(t, "the policy made again, at rest", meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType),
		unattendedPolicyRowFirst+": "+unattendedWritesUnusedNotSeenText)
}

// Test 2: an entry that is there at the first pass of an object, with no
// record, is unchecked, also with the policy enforced at the create.
func TestUnattendedWritesRecord02AnEntryAtTheFirstPassIsUnchecked(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-2", true)
	g.awaitEnforced(t, true)
	g.create(t, g.first())
	for _, pass := range []string{"the first pass", "the second pass"} {
		cond, requeue := g.pass(t)
		wantUnattendedWriteNamed(t, pass, cond, unattendedUncheckedText(unattendedPolicyRowFirst), "remove it, wait until this condition does not name it and status.unattendedWrites.settled is true, and set it again")
		if requeue != unattendedNotSettledRequeue {
			t.Errorf("%s: requeue = %v, want %v", pass, requeue, unattendedNotSettledRequeue)
		}
		g.wantMarks(t, pass, map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
		g.wantWrites(t, pass, unattendedPolicyRowFirst)
	}
}

// The digest follows the compare of the admission policy: an entry that
// another account sends again in a form that the policy takes as equal keeps
// its digest, so an unchecked entry stays unchecked. The type takes one
// family (proposal) and refuses a family two times, so two families in
// another order cannot be sent; the forms that can are the unchanged entry,
// and an empty families list for an absent one.
func TestUnattendedWritesRecordAnUncheckedEntrySentAgainByAnotherAccountStaysUnchecked(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-resend", true)
	g.awaitEnforced(t, true)
	noFamily := g.entry(unattendedPolicyRowSecond, unattendedPolicyAdmin)
	g.create(t, g.first(), noFamily)
	unchecked := map[string]agentv1alpha1.UnattendedWriteMark{
		unattendedPolicyRowFirst:  agentv1alpha1.UnattendedWriteMarkUnchecked,
		unattendedPolicyRowSecond: agentv1alpha1.UnattendedWriteMarkUnchecked,
	}
	g.pass(t)
	g.wantMarks(t, "the first pass", unchecked)
	// The stored record is settled: an entry with a new digest would get
	// checked at the next pass.
	g.settle(t)
	g.wantMarks(t, "after the settle time", unchecked)
	before := g.record(t)

	// The other account sends the list again, with an empty families list
	// where the stored entry has none. The policy admits the write.
	key := types.NamespacedName{Namespace: g.namespace, Name: unattendedPolicyAgent}
	if families, found := storedUnattendedList(g.ctx, t, g.admin, key)[1].(map[string]any)["families"]; found {
		t.Fatalf("the stored entry has families = %v before the write; the fixture would not show the case", families)
	}
	again := `{"spec":{"schedules":{"unattendedWrites":[` +
		`{"name":"` + unattendedPolicyRowFirst + `","families":["proposal"],"setBy":"` + g.username(unattendedPolicyAdmin) + `"},` +
		`{"name":"` + unattendedPolicyRowSecond + `","families":[],"setBy":"` + g.username(unattendedPolicyAdmin) + `"}]}}}`
	if err := g.clients[unattendedPolicyPipeline].Patch(g.ctx, g.agent(unattendedPolicyAgent), client.RawPatch(types.MergePatchType, []byte(again))); err != nil {
		t.Fatalf("another account sending the list again in an equal form: refused, want admitted: %v", err)
	}
	if families, found := storedUnattendedList(g.ctx, t, g.admin, key)[1].(map[string]any)["families"]; !found || len(families.([]any)) != 0 {
		t.Fatalf("the stored entry has families = %v (found: %v) after the write, want an empty list; the fixture would not show the case", families, found)
	}

	cond, _ := g.pass(t)
	wantUnattendedWriteNamed(t, "after the list is sent again", cond, unattendedPolicyRowFirst, unattendedPolicyRowSecond)
	g.wantMarks(t, "after the list is sent again", unchecked)
	if after := g.record(t); !reflect.DeepEqual(before, after) {
		t.Errorf("the record changed when the list was sent again: %+v, then %+v", before, after)
	}
	g.wantWrites(t, "after the list is sent again", unattendedPolicyRowFirst)
}

// Test 3: an entry is written with no policy; then the policy is made; the
// entry is never used, at any later pass. Removed, one pass, and set again:
// it is used.
func TestUnattendedWritesRecord03AnEntryFromBeforeThePolicyIsNeverUsed(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-3", false)
	g.create(t, g.first())
	unchecked := map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked}

	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "pass 1, with no policy", cond, unattendedWritesPolicyKind+" ", "not in the cluster", unattendedPolicyRowFirst)
	if requeue != unattendedWritesPolicyRetry {
		t.Errorf("pass 1, with no policy: requeue = %v, want %v", requeue, unattendedWritesPolicyRetry)
	}
	g.wantMarks(t, "pass 1, with no policy", unchecked)
	if record := g.record(t); record.Policy != nil || record.Binding != nil {
		t.Errorf("pass 1, with no policy: the record holds a version: %+v", record)
	}

	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	for _, pass := range []string{"pass 2", "pass 3", "pass 4"} {
		cond, requeue := g.pass(t)
		wantUnattendedWriteNamed(t, pass, cond, unattendedUncheckedText(unattendedPolicyRowFirst))
		if requeue != unattendedNotSettledRequeue {
			t.Errorf("%s: requeue = %v, want %v", pass, requeue, unattendedNotSettledRequeue)
		}
		g.wantMarks(t, pass, unchecked)
		g.wantWrites(t, pass, unattendedPolicyRowFirst)
	}

	g.set(t)
	if cond, _ := g.pass(t); cond != nil {
		t.Errorf("the entry removed: condition = %+v, want none", cond)
	}
	g.wantMarks(t, "the entry removed", map[string]agentv1alpha1.UnattendedWriteMark{})
	g.settle(t)
	g.set(t, g.first())
	if cond, _ := g.pass(t); cond != nil {
		t.Errorf("the entry set again: condition = %+v, want none", cond)
	}
	g.wantMarks(t, "the entry set again", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the entry set again", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// Test 4 and test 14: the policy is deleted and made again between two
// passes, so it has another uid. Each mark becomes unchecked, also the mark
// of an entry that was checked, and the copy of that entry is removed at the
// same pass.
func TestUnattendedWritesRecord04And14APolicyMadeAgainUnchecksEachMarkAndTheCopyGoes(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-4", true)
	g.startWithACheckedEntry(t)
	policy, _ := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
	deleted := policy.UID
	if err := g.admin.Delete(g.ctx, policy); err != nil {
		t.Fatal(err)
	}
	g.makeAgain(t, policy)
	g.set(t, g.first(), g.second())

	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "the policy made again", cond,
		unattendedPolicyRowFirst+", "+unattendedPolicyRowSecond+": "+unattendedWritesUnusedNotSeenText, "set it again")
	if requeue != unattendedNotSettledRequeue {
		t.Errorf("the policy made again: requeue = %v, want %v", requeue, unattendedNotSettledRequeue)
	}
	g.wantMarks(t, "the policy made again", map[string]agentv1alpha1.UnattendedWriteMark{
		unattendedPolicyRowFirst:  agentv1alpha1.UnattendedWriteMarkUnchecked,
		unattendedPolicyRowSecond: agentv1alpha1.UnattendedWriteMarkUnchecked,
	})
	g.wantWrites(t, "the policy made again", unattendedPolicyRowFirst)
	g.wantWrites(t, "the policy made again", unattendedPolicyRowSecond)
	if record := g.record(t); record.Policy == nil || record.Policy.UID != string(policy.UID) || policy.UID == deleted {
		t.Errorf("the policy made again: the record's policy version = %+v, want the uid of the new policy %s, which is not %s", record.Policy, policy.UID, deleted)
	}
}

// Test 5 and test 13: the binding is changed to Warn and changed back, and
// one expression of the policy is changed and changed back, between two
// passes. Each one gives the object a later generation, and each mark becomes
// unchecked.
func TestUnattendedWritesRecord05And13AChangeAndTheChangeBackUncheckEachMark(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-5", true)
	g.startWithACheckedEntry(t)
	checked := map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked}
	unchecked := map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked}
	update := func(object client.Object) {
		t.Helper()
		if err := g.admin.Update(g.ctx, object); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name            string
		changeAndChange func()
	}{
		{"test 5, the binding to Warn and back", func() {
			_, binding := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
			shipped := binding.Spec.ValidationActions
			binding.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
			update(binding)
			binding.Spec.ValidationActions = shipped
			update(binding)
		}},
		{"test 13, one expression of the policy and back", func() {
			policy, _ := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
			shipped := policy.Spec.Validations[1].Expression
			policy.Spec.Validations[1].Expression = "true"
			update(policy)
			policy.Spec.Validations[1].Expression = shipped
			update(policy)
		}},
	} {
		before := g.record(t)
		tc.changeAndChange()
		cond, requeue := g.pass(t)
		wantUnattendedWriteNamed(t, tc.name, cond, unattendedPolicyRowFirst+": "+unattendedWritesUnusedNotSeenText, "set it again")
		if requeue != unattendedNotSettledRequeue {
			t.Errorf("%s: requeue = %v, want %v", tc.name, requeue, unattendedNotSettledRequeue)
		}
		g.wantMarks(t, tc.name, unchecked)
		g.wantWrites(t, tc.name, unattendedPolicyRowFirst)
		after := g.record(t)
		if after.Policy == nil || after.Binding == nil || after.Policy.UID != before.Policy.UID || after.Binding.UID != before.Binding.UID ||
			after.Policy.Generation+after.Binding.Generation <= before.Policy.Generation+before.Binding.Generation {
			t.Errorf("%s: the record's versions are %+v and %+v after %+v and %+v, want the same uids and a later generation", tc.name, after.Policy, after.Binding, before.Policy, before.Binding)
		}
		// The next pass names the entry as one from before, and still does not use it.
		cond, _ = g.pass(t)
		wantUnattendedWriteNamed(t, tc.name+", the next pass", cond, unattendedUncheckedText(unattendedPolicyRowFirst))
		g.wantMarks(t, tc.name+", the next pass", unchecked)

		// Removed, one pass, and set again, for the next case.
		g.set(t)
		g.settle(t)
		g.set(t, g.first())
		g.pass(t)
		g.wantMarks(t, tc.name+", the entry set again", checked)
		g.wantWrites(t, tc.name+", the entry set again", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	}
}

// Test 6: a status update that drops the record, as the write of an operator
// from before the record does: at the next pass each entry is unchecked.
func TestUnattendedWritesRecord06AStatusWithoutTheRecordUnchecksEachEntry(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-6", true)
	g.startWithACheckedEntry(t)
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Status.UnattendedWrites = nil
	if err := g.admin.Status().Update(g.ctx, agent); err != nil {
		t.Fatal(err)
	}
	if record := g.record(t); record != nil {
		t.Fatalf("the status update kept the record: %+v", record)
	}

	cond, _ := g.pass(t)
	wantUnattendedWriteNamed(t, "after the record is dropped", cond, unattendedUncheckedText(unattendedPolicyRowFirst), "set it again")
	g.wantMarks(t, "after the record is dropped", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
	g.wantWrites(t, "after the record is dropped", unattendedPolicyRowFirst)
	if record := g.record(t); record.Policy == nil || record.Binding == nil {
		t.Errorf("after the record is dropped: the new record holds no version: %+v", record)
	}
}

// Test 7: the spec of the policy in the cluster differs from the shipped one
// in one expression: no entry is used, and the condition says why.
func TestUnattendedWritesRecord07APolicyThatDiffersFromTheShippedOneGivesNothing(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-7", true)
	g.startWithACheckedEntry(t)
	policy, _ := storedUnattendedWritesPolicy(g.ctx, t, g.admin)
	policy.Spec.Validations[1].Expression = "true"
	if err := g.admin.Update(g.ctx, policy); err != nil {
		t.Fatal(err)
	}

	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "the policy differs", cond, unattendedPolicyRowFirst+": the spec of the "+unattendedWritesPolicyKind+" "+unattendedWritesPolicyName, "differs from the spec that the operator ships")
	if requeue != unattendedWritesPolicyRetry {
		t.Errorf("the policy differs: requeue = %v, want %v", requeue, unattendedWritesPolicyRetry)
	}
	g.wantMarks(t, "the policy differs", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
	g.wantWrites(t, "the policy differs", unattendedPolicyRowFirst)
	if record := g.record(t); record.Policy != nil || record.Binding != nil {
		t.Errorf("the policy differs: the record holds a version: %+v", record)
	}
}

// Test 10: the policy is deleted, an entry is written, and the policy is made
// again, inside one pass. Case 1: between the read of the PlatformAgent and
// the read of the policy. Case 2: between the read of the policy and the
// status write. In each case the API server refuses the status write, no
// entry gets checked, no copy is in spec.writes, and the next pass gives the
// entry the mark unchecked.
func TestUnattendedWritesRecord10APolicyThatGoesAndComesBackInsideOnePass(t *testing.T) {
	t.Run("case 1, between the two reads", func(t *testing.T) {
		g := newUnattendedRecordRig(t, "unattended-record-10a", true)
		g.create(t)
		g.pass(t)
		// The stored record is settled: an entry that arrives in a covered
		// interval would get checked.
		g.settle(t)
		before := g.record(t)
		stepped := false
		g.stepped.onceBeforeTheReadOf(unattendedWritesPolicyKind, func() error {
			stepped = true
			g.policyGoesAndComesBack(t, g.first())
			return nil
		})
		cond, requeue := g.pass(t)
		if !stepped {
			t.Fatal("the step between the two reads did not run")
		}
		// The list of this pass's read had no entry, so the condition names none.
		if cond != nil || requeue != unattendedWritesRecordRetry {
			t.Errorf("the pass: condition = %+v, requeue = %v, want no condition and a pass again in %v: the status write is refused", cond, requeue, unattendedWritesRecordRetry)
		}
		if after := g.record(t); !reflect.DeepEqual(before, after) {
			t.Errorf("the pass stored a record: %+v, then %+v", before, after)
		}
		g.wantWrites(t, "the pass", unattendedPolicyRowFirst)

		cond, _ = g.pass(t)
		wantUnattendedWriteNamed(t, "the next pass", cond, unattendedPolicyRowFirst, "set it again")
		g.wantMarks(t, "the next pass", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
		g.wantWrites(t, "the next pass", unattendedPolicyRowFirst)
		if list := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites; len(list) != 1 || list[0].SetBy != g.username(unattendedPolicyAdmin) {
			t.Errorf("the stored list = %+v, want the entry written in between, which names an account that did not write it", list)
		}
	})
	t.Run("case 2, between the read of the policy and the status write", func(t *testing.T) {
		g := newUnattendedRecordRig(t, "unattended-record-10b", true)
		g.create(t)
		g.pass(t)
		g.settle(t)
		// An entry arrives, so the pass has a record to write.
		g.set(t, g.first())
		before := g.record(t)
		stepped := false
		g.stepped.onceBeforeTheStatusUpdate(func() error {
			stepped = true
			g.policyGoesAndComesBack(t, g.first(), g.second())
			return nil
		})
		cond, requeue := g.pass(t)
		if !stepped {
			t.Fatal("the step before the status write did not run")
		}
		wantUnattendedWriteNamed(t, "the pass", cond, "did not store its record")
		if requeue != unattendedWritesRecordRetry {
			t.Errorf("the pass: requeue = %v, want %v", requeue, unattendedWritesRecordRetry)
		}
		if cond != nil && !strings.Contains(cond.Message, "the object has been modified") {
			t.Errorf("the pass: the condition does not hold the API server's refusal: %s", cond.Message)
		}
		if after := g.record(t); !reflect.DeepEqual(before, after) {
			t.Errorf("the pass stored a record: %+v, then %+v", before, after)
		}
		g.wantWrites(t, "the pass", unattendedPolicyRowFirst)
		g.wantWrites(t, "the pass", unattendedPolicyRowSecond)

		unchecked := map[string]agentv1alpha1.UnattendedWriteMark{
			unattendedPolicyRowFirst:  agentv1alpha1.UnattendedWriteMarkUnchecked,
			unattendedPolicyRowSecond: agentv1alpha1.UnattendedWriteMarkUnchecked,
		}
		cond, _ = g.pass(t)
		wantUnattendedWriteNamed(t, "the next pass", cond, unattendedPolicyRowFirst, unattendedPolicyRowSecond, "set it again")
		g.wantMarks(t, "the next pass", unchecked)
		g.wantWrites(t, "the next pass", unattendedPolicyRowFirst)
		g.wantWrites(t, "the next pass", unattendedPolicyRowSecond)
	})
}

// Test 11: the status write fails. No entry is used at that pass, each copy
// in spec.writes is removed, also the copy of an earlier pass, and the stored
// record is the old one. The next pass, with no fault, repeats the work.
func TestUnattendedWritesRecord11AFailedStatusWrite(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-11", true)
	g.startWithACheckedEntry(t)
	before := g.record(t)
	g.set(t, g.first(), g.second())
	failure := apierrors.NewServiceUnavailable("the API server is busy")
	g.stepped.onceBeforeTheStatusUpdate(func() error { return failure })

	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "the pass with the failed write", cond, "did not store its record", failure.Error(), "It tries again")
	if requeue != unattendedWritesRecordRetry {
		t.Errorf("the pass with the failed write: requeue = %v, want %v", requeue, unattendedWritesRecordRetry)
	}
	g.wantWrites(t, "the pass with the failed write", unattendedPolicyRowFirst)
	g.wantWrites(t, "the pass with the failed write", unattendedPolicyRowSecond)
	if after := g.record(t); !reflect.DeepEqual(before, after) {
		t.Errorf("the pass with the failed write changed the stored record: %+v, then %+v", before, after)
	}

	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the next pass: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	g.wantMarks(t, "the next pass", map[string]agentv1alpha1.UnattendedWriteMark{
		unattendedPolicyRowFirst:  agentv1alpha1.UnattendedWriteMarkChecked,
		unattendedPolicyRowSecond: agentv1alpha1.UnattendedWriteMarkChecked,
	})
	g.wantWrites(t, "the next pass", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	g.wantWrites(t, "the next pass", unattendedPolicyRowSecond, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// Test 12: two operators. Operator A reads the PlatformAgent and the policy
// and stops before its write. Operator B does a whole pass and writes its
// record. Then the API server refuses the write of A, and the record of B
// stays as B wrote it.
func TestUnattendedWritesRecord12TwoOperators(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-12", true)
	g.create(t)
	g.pass(t)
	g.settle(t)
	// An entry arrives, so operator A has a record to write.
	g.set(t, g.first())
	operatorB := g.operator(g.admin)
	var ofB *agentv1alpha1.UnattendedWritesStatus
	g.stepped.onceBeforeTheStatusUpdate(func() error {
		// A second entry arrives after the read of A, and B sees it.
		g.set(t, g.first(), g.second())
		if cond, requeue := g.passOf(t, operatorB); cond != nil || requeue != 0 {
			t.Errorf("the pass of operator B: condition = %+v, requeue = %v, want none", cond, requeue)
		}
		ofB = g.record(t)
		return nil
	})

	cond, requeue := g.pass(t)
	if ofB == nil || len(ofB.Entries) != 2 {
		t.Fatalf("operator B stored the record %+v, want an item for each of the two entries", ofB)
	}
	wantUnattendedWriteNamed(t, "the pass of operator A", cond, "did not store its record", "the object has been modified")
	if requeue != unattendedWritesRecordRetry {
		t.Errorf("the pass of operator A: requeue = %v, want %v", requeue, unattendedWritesRecordRetry)
	}
	if after := g.record(t); !reflect.DeepEqual(ofB, after) {
		t.Errorf("the record after the pass of operator A = %+v, want the record of operator B: %+v", after, ofB)
	}
	// Operator A used no entry at its pass.
	g.wantWrites(t, "the pass of operator A", unattendedPolicyRowFirst)
	g.wantWrites(t, "the pass of operator A", unattendedPolicyRowSecond)

	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the next pass of operator A: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if after := g.record(t); !reflect.DeepEqual(ofB, after) {
		t.Errorf("the record after the next pass of operator A = %+v, want the record of operator B: %+v", after, ofB)
	}
	g.wantWrites(t, "the next pass of operator A", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	g.wantWrites(t, "the next pass of operator A", unattendedPolicyRowSecond, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// A read of the binding that fails shows nothing of the policy: at that pass
// no entry is used and the copy is removed, the stored record and its marks
// stay, and the condition names the read. The next pass, with the policy
// unchanged, uses the checked entry again.
func TestUnattendedWritesRecordAFailedReadOfTheBindingKeepsTheMarks(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-failed-read", true)
	g.startWithACheckedEntry(t)
	before := g.stored(t, unattendedPolicyAgent)
	failure := apierrors.NewServiceUnavailable("the API server is busy")
	g.stepped.onceBeforeTheReadOf(unattendedWritesBindingKind, func() error { return failure })

	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "the pass with the failed read", cond, unattendedPolicyRowFirst+": the read of the "+unattendedWritesBindingKind+" ", failure.Error(), "reads again")
	if cond != nil && strings.Contains(cond.Message, "set it again") {
		t.Errorf("the pass with the failed read: the condition says to set the entry again: %s", cond.Message)
	}
	if requeue != unattendedWritesPolicyRetry {
		t.Errorf("the pass with the failed read: requeue = %v, want %v", requeue, unattendedWritesPolicyRetry)
	}
	g.wantWrites(t, "the pass with the failed read", unattendedPolicyRowFirst)
	after := g.stored(t, unattendedPolicyAgent)
	if after.ResourceVersion != before.ResourceVersion || !reflect.DeepEqual(before.Status.UnattendedWrites, after.Status.UnattendedWrites) {
		t.Errorf("the pass with the failed read wrote the PlatformAgent: the record %+v, then %+v", before.Status.UnattendedWrites, after.Status.UnattendedWrites)
	}

	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("the next pass: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	g.wantMarks(t, "the next pass", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the next pass", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// A served CRD with no status.unattendedWrites, as a CRD from before the
// record: the API server drops the record from the pass's status write. The
// operator then uses no entry, and a pass does not change the PlatformAgent,
// so the status write of the reconcile after it gets no conflict.
func TestUnattendedWritesRecordUnderACRDWithoutTheRecordNoEntryIsUsed(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-older-crd", true)
	g.create(t)
	served := &unstructured.Unstructured{}
	served.SetGroupVersionKind(crdGVK)
	if err := g.admin.Get(g.ctx, client.ObjectKey{Name: platformAgentCRDName}, served); err != nil {
		t.Fatal(err)
	}
	versions, _, err := unstructured.NestedSlice(served.Object, "spec", "versions")
	if err != nil || len(versions) == 0 {
		t.Fatalf("the served CRD has no version: %v", err)
	}
	for _, version := range versions {
		unstructured.RemoveNestedField(version.(map[string]any), "schema", "openAPIV3Schema", "properties", "status", "properties", "unattendedWrites")
	}
	if err := unstructured.SetNestedSlice(served.Object, versions, "spec", "versions"); err != nil {
		t.Fatal(err)
	}
	if err := g.admin.Update(g.ctx, served); err != nil {
		t.Fatal(err)
	}
	// The CRD is served once a status write of a record comes back with none.
	deadline := time.Now().Add(crdSettleTimeout)
	for {
		agent := g.stored(t, unattendedPolicyAgent)
		agent.Status.UnattendedWrites = &agentv1alpha1.UnattendedWritesStatus{Entries: []agentv1alpha1.UnattendedWriteEntryStatus{{Digest: "probe", Mark: agentv1alpha1.UnattendedWriteMarkUnchecked}}}
		if err := g.admin.Status().Update(g.ctx, agent); err != nil {
			t.Fatal(err)
		}
		if g.record(t) == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s the API server still stores the record: the CRD without it is not served", crdSettleTimeout)
		}
		time.Sleep(crdSettlePoll)
	}

	// The first pass can rewrite an object that an earlier probe stored.
	g.pass(t)
	g.set(t, g.first())
	// The record never gets settled here. The last pass is after the settle
	// time: no time is left, and the pass still comes again only after one
	// more settle time.
	for _, pass := range []string{"the pass after the entry arrived", "the next pass", "the pass after the settle time"} {
		if pass == "the pass after the settle time" {
			g.clock.pastTheSettleTime()
		}
		version := g.stored(t, unattendedPolicyAgent).ResourceVersion
		cond, requeue := g.pass(t)
		wantUnattendedWriteNamed(t, pass, cond, unattendedPolicyRowFirst)
		if requeue != unattendedNotSettledRequeue {
			t.Errorf("%s: requeue = %v, want %v", pass, requeue, unattendedNotSettledRequeue)
		}
		after := g.stored(t, unattendedPolicyAgent)
		if after.Status.UnattendedWrites != nil {
			t.Errorf("%s: the API server stored the record %+v; the fixture does not show the case", pass, after.Status.UnattendedWrites)
		}
		if after.ResourceVersion != version {
			t.Errorf("%s: the pass changed the PlatformAgent: resourceVersion %s, then %s", pass, version, after.ResourceVersion)
		}
		g.wantWrites(t, pass, unattendedPolicyRowFirst)
	}
}

// The settle time. The policy and its binding are made, and one pass stores
// their versions: the record is not settled. An entry that is set then is
// unchecked, at a pass before the settle time is over and at each pass after
// it. An entry that is set after the record is settled is checked.
func TestUnattendedWritesRecordANewEntryIsCheckedOnlyAfterTheRecordIsSettled(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-settle", true)
	g.create(t)
	if cond, requeue := g.pass(t); cond != nil || requeue != unattendedNotSettledRequeue {
		t.Fatalf("the first pass: condition = %+v, requeue = %v, want no condition and a pass again in %v", cond, requeue, unattendedNotSettledRequeue)
	}
	if record := g.record(t); record == nil || record.Policy == nil || record.Binding == nil || record.Settled {
		t.Fatalf("the first pass: the record = %+v, want the two versions, not settled", record)
	}

	// An entry is set at once, and a pass runs before the settle time is over.
	g.set(t, g.first())
	early := unattendedWritesSettle / 2
	g.clock.now = g.clock.now.Add(early)
	unchecked := map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked}
	cond, requeue := g.pass(t)
	wantUnattendedWriteNamed(t, "before the settle time is over", cond,
		unattendedPolicyRowFirst+": "+unattendedWritesUnusedBeforeSettledText, "status.unattendedWrites.settled is true, and set it again")
	if want := unattendedWritesSettle - early + unattendedWritesSettleMargin; requeue != want {
		t.Errorf("before the settle time is over: requeue = %v, want the time that is left, %v", requeue, want)
	}
	g.wantMarks(t, "before the settle time is over", unchecked)
	g.wantWrites(t, "before the settle time is over", unattendedPolicyRowFirst)
	if record := g.record(t); record.Settled {
		t.Errorf("before the settle time is over: the record is settled: %+v", record)
	}

	// The settle time is over: the record is settled, and the entry stays unchecked.
	g.clock.pastTheSettleTime()
	cond, requeue = g.pass(t)
	wantUnattendedWriteNamed(t, "after the settle time", cond, unattendedUncheckedText(unattendedPolicyRowFirst))
	if requeue != 0 {
		t.Errorf("after the settle time: requeue = %v, want none", requeue)
	}
	if record := g.record(t); !record.Settled {
		t.Errorf("after the settle time: the record is not settled: %+v", record)
	}
	g.wantMarks(t, "after the settle time", unchecked)
	g.wantWrites(t, "after the settle time", unattendedPolicyRowFirst)

	// A second entry is set now: it is checked, and the first stays unchecked.
	g.set(t, g.first(), g.second())
	cond, _ = g.pass(t)
	wantUnattendedWriteNamed(t, "a second entry after the record is settled", cond, unattendedUncheckedText(unattendedPolicyRowFirst))
	if cond != nil && strings.Contains(cond.Message, unattendedPolicyRowSecond) {
		t.Errorf("a second entry after the record is settled: the condition names it: %s", cond.Message)
	}
	g.wantMarks(t, "a second entry after the record is settled", map[string]agentv1alpha1.UnattendedWriteMark{
		unattendedPolicyRowFirst:  agentv1alpha1.UnattendedWriteMarkUnchecked,
		unattendedPolicyRowSecond: agentv1alpha1.UnattendedWriteMarkChecked,
	})
	g.wantWrites(t, "a second entry after the record is settled", unattendedPolicyRowFirst)
	g.wantWrites(t, "a second entry after the record is settled", unattendedPolicyRowSecond, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}

// Two processes. The first operator stores the versions, and the record is
// not settled. A second operator, with a memory and a clock of its own that
// is far ahead of the first one's, runs a pass on that record: it does not
// write settled, and a new entry is unchecked. After its own clock moves by
// the settle time, its pass writes settled.
func TestUnattendedWritesRecordASecondProcessCountsItsOwnTime(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-two-processes", true)
	g.create(t)
	g.pass(t)
	second := g.operator(g.admin)
	secondClock := unattendedTestClockOf(second, g.clock.now.Add(24*time.Hour))

	g.set(t, g.first())
	cond, requeue := g.passOf(t, second)
	wantUnattendedWriteNamed(t, "the first pass of the second process", cond, unattendedPolicyRowFirst+": "+unattendedWritesUnusedBeforeSettledText)
	if requeue != unattendedNotSettledRequeue {
		t.Errorf("the first pass of the second process: requeue = %v, want %v", requeue, unattendedNotSettledRequeue)
	}
	if record := g.record(t); record.Settled {
		t.Errorf("the first pass of the second process wrote settled: %+v", record)
	}
	g.wantMarks(t, "the first pass of the second process", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
	g.wantWrites(t, "the first pass of the second process", unattendedPolicyRowFirst)

	secondClock.pastTheSettleTime()
	g.passOf(t, second)
	if record := g.record(t); !record.Settled {
		t.Errorf("the second process, after the settle time of its own clock: the record is not settled: %+v", record)
	}
	g.wantMarks(t, "the second process, after the settle time of its own clock", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkUnchecked})
}

// A restart. A new operator process, with an empty memory, runs on a stored
// record that is settled, with the same versions: the stored flag counts, and
// a new entry is checked at its first pass.
func TestUnattendedWritesRecordARestartKeepsASettledRecord(t *testing.T) {
	g := newUnattendedRecordRig(t, "unattended-record-restart", true)
	g.create(t)
	g.pass(t)
	g.settle(t)
	before := g.record(t)

	restarted := g.operator(g.admin)
	unattendedTestClockOf(restarted, time.Unix(1, 0))
	g.set(t, g.first())
	if cond, requeue := g.passOf(t, restarted); cond != nil || requeue != 0 {
		t.Errorf("the first pass after the restart: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	record := g.record(t)
	if !record.Settled || *record.Policy != *before.Policy || *record.Binding != *before.Binding {
		t.Errorf("the first pass after the restart: the record = %+v, want it settled with the versions of %+v", record, before)
	}
	g.wantMarks(t, "the first pass after the restart", map[string]agentv1alpha1.UnattendedWriteMark{unattendedPolicyRowFirst: agentv1alpha1.UnattendedWriteMarkChecked})
	g.wantWrites(t, "the first pass after the restart", unattendedPolicyRowFirst, agentv1alpha1.AgentScheduleWriteFamilyProposal)
}
