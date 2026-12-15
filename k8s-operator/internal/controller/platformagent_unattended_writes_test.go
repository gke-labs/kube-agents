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

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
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

func unattendedTestAgent(entries ...agentv1alpha1.AgentScheduleUnattendedWrite) *agentv1alpha1.PlatformAgent {
	agent := builtinTestAgent()
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: entries}
	return agent
}

// unattendedPolicyObjects is the admission policy and its binding, as the
// operator reads them: by name.
func unattendedPolicyObjects() (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	return &admissionregistrationv1.ValidatingAdmissionPolicy{ObjectMeta: metav1.ObjectMeta{Name: unattendedWritesPolicyName}},
		&admissionregistrationv1.ValidatingAdmissionPolicyBinding{ObjectMeta: metav1.ObjectMeta{Name: unattendedWritesPolicyName}}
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
	writes, problems := unattendedWrites(agent, unattendedTestRows(), "")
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
		writes, problems := unattendedWrites(agent, unattendedTestRows(), "")
		if len(writes) != 0 || problems.any() {
			t.Errorf("%s: writes = %v, problems = %+v, want none", name, writes, problems)
		}
	}
	// With no entry, a reason the list is not in use is not a problem either.
	if _, problems := unattendedWrites(builtinTestAgent(), unattendedTestRows(), "the policy is gone"); problems.any() {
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
	if writes, _ := unattendedWrites(unattendedTestAgent(entries...), rows, ""); len(writes) != 0 {
		t.Errorf("an entry for each shipped row gives %v, want nothing", writes)
	}
}

// The operator copies an entry to spec.writes only while the admission policy
// and its binding are both in the cluster. With one of them gone it takes the
// copy out and says so; with both back the copy is back. spec.suspend is the
// same in each state.
func TestTheListIsInUseOnlyWhileThePolicyAndItsBindingAreThere(t *testing.T) {
	ctx := context.Background()
	agent := unattendedTestAgent(unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal))
	policy, binding := unattendedPolicyObjects()
	g := newBuiltinRig(t, agent, unattendedTestRows(), policy, binding)
	writes := func() []agentv1alpha1.AgentScheduleWriteFamily {
		t.Helper()
		sched, ok := g.get(t, unattendedRowCeiling)
		if !ok {
			t.Fatalf("%s is not rendered", unattendedRowCeiling)
		}
		if sched.Spec.Suspend {
			t.Errorf("%s is suspended; the list sets no spec.suspend", unattendedRowCeiling)
		}
		return sched.Spec.Writes
	}

	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Fatalf("both in the cluster: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if got := writes(); !slices.Equal(got, unattendedProposal()) {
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
			!strings.Contains(cond.Message, "not in use") || !strings.Contains(cond.Message, gone.kind) {
			t.Errorf("without the %s: condition = %+v, want %s naming it", gone.kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		}
		if requeue != unattendedWritesPolicyRetry {
			t.Errorf("without the %s: requeue = %v, want %v", gone.kind, requeue, unattendedWritesPolicyRetry)
		}
		if got := writes(); len(got) != 0 {
			t.Errorf("without the %s: spec.writes = %v, want the earlier copy taken out", gone.kind, got)
		}
		gone.object.SetResourceVersion("")
		if err := g.c.Create(ctx, gone.object); err != nil {
			t.Fatal(err)
		}
		if cond, _ := g.pass(t); cond != nil {
			t.Errorf("with the %s back: condition = %+v, want none", gone.kind, cond)
		}
		if got := writes(); !slices.Equal(got, unattendedProposal()) {
			t.Errorf("with the %s back: spec.writes = %v, want %v", gone.kind, got, unattendedProposal())
		}
	}
}

// newUnattendedRigWithPolicyRead is newBuiltinRig whose client calls read,
// with the kind, before each read of the admission policy or of its binding,
// and fails that read with the error read returns.
func newUnattendedRigWithPolicyRead(t *testing.T, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, read func(kind string) error, objs ...client.Object) *builtinRig {
	t.Helper()
	base := []client.Object{agent, &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: rows[0].Spec.ProfileRef.Name, Namespace: agent.Namespace}}}
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append(base, objs...)...).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			kind := ""
			switch obj.(type) {
			case *admissionregistrationv1.ValidatingAdmissionPolicy:
				kind = "ValidatingAdmissionPolicy"
			case *admissionregistrationv1.ValidatingAdmissionPolicyBinding:
				kind = "ValidatingAdmissionPolicyBinding"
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

// A PlatformAgent with no entry makes no read of the policy: an install that
// lacks it, as every install before this list, gets no condition for it. One
// with an entry reads the policy and its binding, one time each.
func TestAPlatformAgentWithNoEntryMakesNoReadOfThePolicy(t *testing.T) {
	reads := 0
	count := func(string) error { reads++; return nil }
	policy, binding := unattendedPolicyObjects()
	g := newUnattendedRigWithPolicyRead(t, builtinTestAgent(), unattendedTestRows(), count, policy, binding)
	if cond, requeue := g.pass(t); cond != nil || requeue != 0 {
		t.Errorf("no entry: condition = %+v, requeue = %v, want none", cond, requeue)
	}
	if reads != 0 {
		t.Errorf("no entry: %d reads of the policy and its binding, want 0", reads)
	}
	policy, binding = unattendedPolicyObjects()
	withEntry := unattendedTestAgent(unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal))
	g = newUnattendedRigWithPolicyRead(t, withEntry, unattendedTestRows(), count, policy, binding)
	g.pass(t)
	if reads != len(unattendedPolicyKinds) {
		t.Errorf("an entry: %d reads of the policy and its binding, want %d", reads, len(unattendedPolicyKinds))
	}
}

// A read of the policy or of its binding that the API server refuses, or that
// fails in another way, means no entry is used, as a missing object does: the
// copy is taken out, the condition says which read, and the pass looks again.
func TestAReadOfThePolicyThatFailsMeansNoEntryIsUsed(t *testing.T) {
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
			agent := unattendedTestAgent(unattendedEntry(unattendedRowCeiling, agentv1alpha1.AgentScheduleWriteFamilyProposal))
			policy, binding := unattendedPolicyObjects()
			g := newUnattendedRigWithPolicyRead(t, agent, unattendedTestRows(), read, policy, binding)
			if cond, _ := g.pass(t); cond != nil {
				t.Fatalf("%s, %s: before the failure: condition = %+v, want none", name, kind, cond)
			}
			if sched, _ := g.get(t, unattendedRowCeiling); !slices.Equal(sched.Spec.Writes, unattendedProposal()) {
				t.Fatalf("%s, %s: before the failure: spec.writes = %v, want %v", name, kind, sched.Spec.Writes, unattendedProposal())
			}
			failing = true
			cond, requeue := g.pass(t)
			if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
				!strings.Contains(cond.Message, "not in use") || !strings.Contains(cond.Message, kind+" ") {
				t.Errorf("%s, %s: condition = %+v, want %s naming the read", name, kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
			}
			if requeue != unattendedWritesPolicyRetry {
				t.Errorf("%s, %s: requeue = %v, want %v", name, kind, requeue, unattendedWritesPolicyRetry)
			}
			if sched, _ := g.get(t, unattendedRowCeiling); len(sched.Spec.Writes) != 0 {
				t.Errorf("%s, %s: spec.writes = %v, want the copy taken out", name, kind, sched.Spec.Writes)
			}
		}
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
		if !slices.Equal(keys, []string{"families", "name", "setBy"}) {
			t.Errorf("version %d: an entry has the keys %v, want [families name setBy]: a new key needs a comparison in the policy's unchecked variable, and then this list", i, keys)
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
