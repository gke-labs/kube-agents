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
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The newer-to-older tests for the opt-in of a built-in schedule
// (docs/designs/unattended-write-permit.md, row 3: "a rollback must not
// un-suspend anything"). The opt-in is spec.schedules.unattendedWrites, a list
// of its own beside spec.schedules.overrides in the form of
// spec.schedules.destinations (the security approver's answer of 2026-12-14 on
// #6526). The tests hold that an entry changes no spec.suspend under this
// operator, what the API server does with a stored list when the CRD of the
// release before the list is applied over it, and which writes keep the list.

const (
	// unattendedListField is the list's key in spec.schedules.
	unattendedListField = "unattendedWrites"

	unattendedListAgent       = "platform-agent"
	unattendedListEventBuffer = 256
	unattendedListReconciles  = 3
	// unattendedListConsoleRuleText is in the message of the console policy's
	// rule for spec (config/admission/web-console-cr-policy.yaml).
	unattendedListConsoleRuleText = "may change only spec.integration on"

	unattendedRowDefaultOff  = "held-by-its-row"
	unattendedRowDirectEdit  = "held-by-a-direct-edit"
	unattendedRowOverrideOff = "held-by-an-override"
	unattendedRowRunNowOnly  = "run-now-only"
	unattendedRowRunning     = "running"
)

// crdSpecSchemas is the schema of spec in each version of the CRD in doc.
func crdSpecSchemas(t *testing.T, doc map[string]any) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
		out = append(out, version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)["properties"].(map[string]any)["spec"].(map[string]any))
	}
	if len(out) == 0 {
		t.Fatal("the CRD has no version")
	}
	return out
}

func parseCRD(t *testing.T, raw []byte) map[string]any {
	t.Helper()
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing a CRD: %v", err)
	}
	return doc
}

// platformAgentCRDBeforeTheList is this release's PlatformAgent CRD, and the
// same CRD with the list taken out of spec.schedules: the CRD of the release
// before the list, as a rollback applies it.
func platformAgentCRDBeforeTheList(t *testing.T) (release, older map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatal(err)
	}
	release, older = parseCRD(t, raw), parseCRD(t, raw)
	for _, spec := range crdSpecSchemas(t, older) {
		schedules := spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)
		if _, ok := schedules[unattendedListField]; !ok {
			t.Fatalf("spec.schedules.%s is not in this release's CRD; the fixture would not be a skew", unattendedListField)
		}
		delete(schedules, unattendedListField)
	}
	return release, older
}

// unattendedListRows is one row for each way the operator holds a built-in
// off, and one that runs. Each takes the proposal family, so an entry that
// the operator uses gives its built-in that family.
func unattendedListRows() []builtinSchedule {
	ceiling := []agentv1alpha1.AgentScheduleWriteFamily{agentv1alpha1.AgentScheduleWriteFamilyProposal}
	rows := []builtinSchedule{
		builtinTestRow(unattendedRowDefaultOff, func(row *builtinSchedule) { row.Spec.Suspend = true }),
		builtinTestRow(unattendedRowDirectEdit, nil),
		builtinTestRow(unattendedRowOverrideOff, nil),
		builtinTestRow(unattendedRowRunNowOnly, func(row *builtinSchedule) { row.RunNowOnly = true }),
		builtinTestRow(unattendedRowRunning, nil),
	}
	for i := range rows {
		rows[i].WriteCeiling = ceiling
	}
	return rows
}

// unattendedListEntries is one entry for each name, set by account.
func unattendedListEntries(account string, names ...string) []agentv1alpha1.AgentScheduleUnattendedWrite {
	entries := make([]agentv1alpha1.AgentScheduleUnattendedWrite, 0, len(names))
	for _, name := range names {
		entries = append(entries, agentv1alpha1.AgentScheduleUnattendedWrite{
			Name: name, Families: []agentv1alpha1.AgentScheduleWriteFamily{agentv1alpha1.AgentScheduleWriteFamilyProposal}, SetBy: account,
		})
	}
	return entries
}

// unattendedListPlatformAgent is a PlatformAgent with spec.schedules as given
// (nil: none). With finalizer it is one a reconcile has already seen.
func unattendedListPlatformAgent(namespace, name string, finalizer bool, schedules *agentv1alpha1.PlatformAgentSchedulesSpec) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
			},
			Schedules: schedules,
		},
	}
	if finalizer {
		agent.Finalizers = []string{platformAgentFinalizer}
	}
	return agent
}

// storedUnattendedList is the list as the API server returns it, read without
// the operator's types; nil when the object has none.
func storedUnattendedList(ctx context.Context, t *testing.T, c client.Client, key types.NamespacedName) []any {
	t.Helper()
	obj := &unstructured.Unstructured{}
	obj.SetGroupVersionKind(platformAgentGVK)
	if err := c.Get(ctx, key, obj); err != nil {
		t.Fatalf("reading %s: %v", key, err)
	}
	list, _, err := unstructured.NestedSlice(obj.Object, "spec", "schedules", unattendedListField)
	if err != nil {
		t.Fatal(err)
	}
	return list
}

func unattendedListReconciler(c client.Client, scheme *runtime.Scheme, rows []builtinSchedule) *PlatformAgentReconciler {
	return &PlatformAgentReconciler{
		Client: c, APIReader: c, Scheme: scheme, Recorder: record.NewFakeRecorder(unattendedListEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows },
	}
}

// builtinPass is one pass of the operator's built-in schedule reconciler on
// the stored PlatformAgent.
func builtinPass(ctx context.Context, t *testing.T, r *PlatformAgentReconciler, key types.NamespacedName) {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := r.Get(ctx, key, agent); err != nil {
		t.Fatalf("reading %s: %v", key, err)
	}
	if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
		t.Fatalf("reconciling the built-in schedules of %s: %v", key, err)
	}
}

// requesterUsername is the user name the API server authenticates c's
// requests as: what an entry c writes names in setBy.
func requesterUsername(ctx context.Context, t *testing.T, c client.Client) string {
	t.Helper()
	review := &authenticationv1.SelfSubjectReview{}
	if err := c.Create(ctx, review); err != nil {
		t.Fatalf("asking the API server who the requester is: %v", err)
	}
	if review.Status.UserInfo.Username == "" {
		t.Fatal("the API server reported no user name")
	}
	return review.Status.UserInfo.Username
}

// unattendedListSuspends stores a PlatformAgent whose built-ins are held off
// in each way the operator knows, runs the operator on it, with or without an
// entry of the list for each built-in set after the operator's first pass,
// and returns spec.suspend of each built-in. With the list, it also holds
// that the entries are in use: each built-in carries its families in
// spec.writes.
func unattendedListSuspends(ctx context.Context, t *testing.T, c client.Client, scheme *runtime.Scheme, namespace string, suspendAll, withList bool) map[string]bool {
	t.Helper()
	rows := unattendedListRows()
	names := builtinScheduleNames(rows)
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	profile := testAgentProfile(namespace, rows[0].Spec.ProfileRef.Name)
	mustCreate(ctx, t, c, &profile)
	schedules := &agentv1alpha1.PlatformAgentSchedulesSpec{
		SuspendAll: suspendAll,
		Overrides:  []agentv1alpha1.AgentScheduleOverride{{Name: unattendedRowOverrideOff, Suspend: true}},
	}
	mustCreate(ctx, t, c, unattendedListPlatformAgent(namespace, unattendedListAgent, true, schedules))
	key := types.NamespacedName{Namespace: namespace, Name: unattendedListAgent}
	r := unattendedListReconciler(c, scheme, rows)
	clock := unattendedTestClockOf(r, time.Unix(1000, 0))

	builtinPass(ctx, t, r, key)
	if withList {
		// The operator uses an entry only when it saw the entry arrive with a
		// settled record, so the list is set after the operator's first pass
		// and a pass after the settle time.
		clock.pastTheSettleTime()
		builtinPass(ctx, t, r, key)
		stored := &agentv1alpha1.PlatformAgent{}
		if err := c.Get(ctx, key, stored); err != nil {
			t.Fatal(err)
		}
		stored.Spec.Schedules.UnattendedWrites = unattendedListEntries(requesterUsername(ctx, t, c), names...)
		if err := c.Update(ctx, stored); err != nil {
			t.Fatalf("%s: setting the list: %v", namespace, err)
		}
		builtinPass(ctx, t, r, key)
	}
	// Someone suspends one built-in directly, after the operator rendered it.
	direct := &agentv1alpha1.AgentSchedule{}
	if err := c.Get(ctx, types.NamespacedName{Namespace: namespace, Name: unattendedRowDirectEdit}, direct); err != nil {
		t.Fatal(err)
	}
	direct.Spec.Suspend = true
	if err := c.Update(ctx, direct); err != nil {
		t.Fatalf("suspending %s directly: %v", unattendedRowDirectEdit, err)
	}
	// The whole reconcile, three times: its status writes and its patches of
	// the PlatformAgent are the operator's own code, and it runs the built-in
	// schedule pass again.
	typed := &agentv1alpha1.PlatformAgent{}
	if err := c.Get(ctx, key, typed); err != nil {
		t.Fatal(err)
	}
	mustCreate(ctx, t, c, shellSandboxKeysSecret(typed))
	for pass := range unattendedListReconciles {
		if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
			t.Fatalf("%s: reconcile %d: %v", namespace, pass, err)
		}
	}
	if err := c.Get(ctx, key, typed); err != nil {
		t.Fatal(err)
	}
	if typed.Status.ObservedGeneration != typed.Generation {
		t.Fatalf("%s: status.observedGeneration = %d at generation %d: the reconcile wrote no status, so it does not show what its writes do to the list",
			namespace, typed.Status.ObservedGeneration, typed.Generation)
	}

	want := 0
	if withList {
		want = len(names)
	}
	if got := len(storedUnattendedList(ctx, t, c, key)); got != want {
		t.Errorf("%s: the stored list has %d entries after the operator's passes, want %d", namespace, got, want)
	}
	suspends := map[string]bool{}
	for _, name := range names {
		sched := &agentv1alpha1.AgentSchedule{}
		if err := c.Get(ctx, types.NamespacedName{Namespace: namespace, Name: name}, sched); err != nil {
			t.Fatalf("%s: reading the built-in %s: %v", namespace, name, err)
		}
		suspends[name] = sched.Spec.Suspend
		if got := len(sched.Spec.Writes); got != want/len(names) {
			t.Errorf("%s: the built-in %s has %d families in spec.writes, want %d: the entries are in use exactly where the list has them", namespace, name, got, want/len(names))
		}
	}
	return suspends
}

// TestTheUnattendedWritesListChangesNoSuspendEnvtest: with the admission
// policy in the cluster and each entry set after the operator's first pass,
// so that it is in use, each built-in that its row, a
// direct edit, an override, suspendAll or the run-now-only rule holds off
// stays off, with and without an entry for it in the list, and the list stays
// stored under the operator's whole reconcile.
func TestTheUnattendedWritesListChangesNoSuspendEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	applyAdmissionPolicyFile(ctx, t, c, unattendedWritesPolicyFile)
	for _, tc := range []struct {
		name       string
		suspendAll bool
		want       map[string]bool
	}{
		{"each-rule", false, map[string]bool{
			unattendedRowDefaultOff: true, unattendedRowDirectEdit: true, unattendedRowOverrideOff: true, unattendedRowRunNowOnly: true, unattendedRowRunning: false,
		}},
		{"suspend-all", true, map[string]bool{
			unattendedRowDefaultOff: true, unattendedRowDirectEdit: true, unattendedRowOverrideOff: true, unattendedRowRunNowOnly: true, unattendedRowRunning: true,
		}},
	} {
		without := unattendedListSuspends(ctx, t, c, scheme, "unattended-list-"+tc.name+"-control", tc.suspendAll, false)
		with := unattendedListSuspends(ctx, t, c, scheme, "unattended-list-"+tc.name, tc.suspendAll, true)
		if !maps.Equal(without, tc.want) {
			t.Errorf("%s, no list: spec.suspend of the built-ins = %v, want %v", tc.name, without, tc.want)
		}
		if !maps.Equal(with, without) {
			t.Errorf("%s: spec.suspend of the built-ins = %v with the list and %v without it; the list must change none", tc.name, with, without)
		}
	}
}

// TestAnOlderCRDAndAStoredListBesideOverridesEnvtest is the rollback of the
// CRD: the object was stored under this release's CRD, and then the CRD of the
// release before the list is applied over it, as the rollback runbook does. It
// holds what the API server does with the stored list: no read under the older
// CRD returns it, a write of the object under the older CRD drops it for good,
// and without such a write it is back when this release's CRD is applied
// again.
func TestAnOlderCRDAndAStoredListBesideOverridesEnvtest(t *testing.T) {
	release, older := platformAgentCRDBeforeTheList(t)
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const namespace = "unattended-list-older-crd"
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	schedules := func() *agentv1alpha1.PlatformAgentSchedulesSpec {
		return &agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: unattendedListEntries("admin@example.com", unattendedRowRunning)}
	}
	untouched := types.NamespacedName{Namespace: namespace, Name: "not-written-under-the-older-crd"}
	written := types.NamespacedName{Namespace: namespace, Name: "written-under-the-older-crd"}
	statusWritten := types.NamespacedName{Namespace: namespace, Name: "status-written-under-the-older-crd"}
	for _, key := range []types.NamespacedName{untouched, written, statusWritten} {
		mustCreate(ctx, t, c, unattendedListPlatformAgent(namespace, key.Name, true, schedules()))
		if got := len(storedUnattendedList(ctx, t, c, key)); got != 1 {
			t.Fatalf("%s: this release's CRD stored %d entries of the list, want 1", key.Name, got)
		}
	}

	probes := 0
	// keepsTheList reports whether the CRD the API server serves now stores the
	// list of a new object.
	keepsTheList := func() bool {
		t.Helper()
		probes++
		key := types.NamespacedName{Namespace: namespace, Name: fmt.Sprintf("probe-%d", probes)}
		probe := unattendedListPlatformAgent(namespace, key.Name, false, schedules())
		mustCreate(ctx, t, c, probe)
		kept := len(storedUnattendedList(ctx, t, c, key)) == 1
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatal(err)
		}
		return kept
	}
	serve := func(crd map[string]any, wantKept bool) {
		t.Helper()
		live := &unstructured.Unstructured{}
		live.SetGroupVersionKind(crdGVK)
		if err := c.Get(ctx, client.ObjectKey{Name: platformAgentCRDName}, live); err != nil {
			t.Fatalf("reading the served CRD: %v", err)
		}
		live.Object["spec"] = crd["spec"]
		if err := c.Update(ctx, live); err != nil {
			t.Fatalf("applying a CRD: %v", err)
		}
		deadline := time.Now().Add(crdSettleTimeout)
		for keepsTheList() != wantKept {
			if time.Now().After(deadline) {
				t.Fatalf("after %s a new object keeps the list = %v, want %v: the applied CRD is not served yet, or the API server treats the list in another way", crdSettleTimeout, !wantKept, wantKept)
			}
			time.Sleep(crdSettlePoll)
		}
	}
	untyped := func(key types.NamespacedName) *unstructured.Unstructured {
		obj := &unstructured.Unstructured{}
		obj.SetGroupVersionKind(platformAgentGVK)
		obj.SetNamespace(key.Namespace)
		obj.SetName(key.Name)
		return obj
	}
	annotate := func(key types.NamespacedName) {
		t.Helper()
		if err := c.Patch(ctx, untyped(key), client.RawPatch(types.MergePatchType, []byte(`{"metadata":{"annotations":{"example.com/touched":"1"}}}`))); err != nil {
			t.Fatalf("writing %s: %v", key.Name, err)
		}
	}
	setStatus := func(key types.NamespacedName) {
		t.Helper()
		if err := c.Status().Patch(ctx, untyped(key), client.RawPatch(types.MergePatchType, []byte(`{"status":{"phase":"Provisioning"}}`))); err != nil {
			t.Fatalf("writing the status of %s: %v", key.Name, err)
		}
	}
	entries := func(when string, want map[types.NamespacedName]int) {
		t.Helper()
		for key, n := range want {
			if got := len(storedUnattendedList(ctx, t, c, key)); got != n {
				t.Errorf("%s, %s: the list has %d entries, want %d", when, key.Name, got, n)
			}
		}
	}

	// Under the older CRD no read returns the list.
	serve(older, false)
	entries("under the older CRD", map[types.NamespacedName]int{untouched: 0, written: 0, statusWritten: 0})
	annotate(written)
	setStatus(statusWritten)
	entries("under the older CRD, after the writes", map[types.NamespacedName]int{untouched: 0, written: 0, statusWritten: 0})

	// The API server prunes what it reads and what it writes, and it rewrites
	// no stored object by itself. So a write under the older CRD, the
	// operator's status write among them, drops the list for good, and the list
	// of an object that nothing wrote is back once this release's CRD is served.
	serve(release, true)
	entries("under this release's CRD again", map[types.NamespacedName]int{untouched: 1, written: 0, statusWritten: 0})
}

// TestTheOperatorsWritesKeepTheUnattendedWritesListEnvtest holds that each
// form of write the operator makes to a PlatformAgent keeps the stored list: a
// status update, its merge patch of spec.mode, a merge patch from its types,
// and the whole-object update with which a reconcile adds the finalizer. It
// also holds that spec.writes of a built-in AgentSchedule is the operator's: a
// value no entry in use gives is taken out at the next pass.
func TestTheOperatorsWritesKeepTheUnattendedWritesListEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const namespace = "unattended-list-writes"
	rows := []builtinSchedule{builtinTestRow(unattendedRowRunning, nil)}
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	profile := testAgentProfile(namespace, rows[0].Spec.ProfileRef.Name)
	mustCreate(ctx, t, c, &profile)
	key := types.NamespacedName{Namespace: namespace, Name: unattendedListAgent}
	// No finalizer: an object no reconcile has seen yet.
	agent := unattendedListPlatformAgent(namespace, unattendedListAgent, false,
		&agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: unattendedListEntries("admin@example.com", unattendedRowRunning)})
	agent.Spec.Mode = ptr.To("today")
	mustCreate(ctx, t, c, agent)
	r := unattendedListReconciler(c, scheme, rows)
	typed := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := c.Get(ctx, key, got); err != nil {
			t.Fatal(err)
		}
		return got
	}
	kept := func(after string) {
		t.Helper()
		if got := len(storedUnattendedList(ctx, t, c, key)); got != 1 {
			t.Fatalf("the stored list has %d entries after %s, want 1", got, after)
		}
	}

	status := typed()
	status.Status.Phase = "Provisioning"
	if err := r.Status().Update(ctx, status); err != nil {
		t.Fatalf("the status write: %v", err)
	}
	kept("a status write")

	if migrated, err := r.migrateRetiredMode(ctx, typed()); err != nil || !migrated {
		t.Fatalf("the mode patch: migrated=%v, err=%v", migrated, err)
	}
	kept("the raw merge patch of spec.mode")

	annotated := typed()
	base := annotated.DeepCopy()
	annotated.Annotations = map[string]string{"example.com/operator-note": "1"}
	if err := r.Patch(ctx, annotated, client.MergeFrom(base)); err != nil {
		t.Fatalf("the annotation patch: %v", err)
	}
	kept("a merge patch from the operator's types")

	// The first pass of a reconcile adds the finalizer with a whole-object
	// update from the operator's types, and returns.
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
		t.Fatalf("the reconcile that adds the finalizer: %v", err)
	}
	if got := typed(); !slices.Contains(got.Finalizers, platformAgentFinalizer) {
		t.Fatalf("the reconcile added no finalizer: %v", got.Finalizers)
	}
	kept("the whole-object update that adds the finalizer")

	// The row names no ceiling and the admission policy is not in the cluster,
	// so no entry is in use and spec.writes of the built-in is none.
	builtinPass(ctx, t, r, key)
	schedKey := types.NamespacedName{Namespace: namespace, Name: unattendedRowRunning}
	writes := func() []agentv1alpha1.AgentScheduleWriteFamily {
		t.Helper()
		sched := &agentv1alpha1.AgentSchedule{}
		if err := c.Get(ctx, schedKey, sched); err != nil {
			t.Fatal(err)
		}
		return sched.Spec.Writes
	}
	if got := writes(); len(got) != 0 {
		t.Fatalf("spec.writes = %v with no entry in use, want none", got)
	}
	sched := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Namespace: schedKey.Namespace, Name: schedKey.Name}}
	if err := c.Patch(ctx, sched, client.RawPatch(types.MergePatchType, []byte(`{"spec":{"writes":["proposal"]}}`))); err != nil {
		t.Fatalf("writing spec.writes directly: %v", err)
	}
	if got := writes(); len(got) != 1 {
		t.Fatalf("spec.writes = %v after the direct write, want it stored", got)
	}
	builtinPass(ctx, t, r, key)
	if got := writes(); len(got) != 0 {
		t.Errorf("spec.writes = %v after the operator's next pass, want the value no entry gives taken out", got)
	}
}

// TestTheWebConsoleCannotWriteTheUnattendedWritesListEnvtest holds the
// console's own admission policy to the list: the policy compares each spec
// field but integration as a whole, so the console's ServiceAccount can
// neither add an entry nor change one. The unattended writes policy holds the
// console a second time; its own test covers that.
func TestTheWebConsoleCannotWriteTheUnattendedWritesListEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	applyAdmissionPolicyFile(ctx, t, admin, webConsoleCRPolicyFile)
	const namespace = "unattended-list-console"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: webConsoleCRPolicyConsole, Namespace: namespace}})
	mustCreate(ctx, t, admin, &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-patch", Namespace: namespace},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{platformAgentGVK.Group}, Resources: []string{"platformagents"},
			ResourceNames: []string{unattendedListAgent}, Verbs: []string{"get", "patch"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-patch", Namespace: namespace},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "cr-patch"},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: webConsoleCRPolicyConsole, Namespace: namespace}},
	})
	key := types.NamespacedName{Namespace: namespace, Name: unattendedListAgent}
	mustCreate(ctx, t, admin, unattendedListPlatformAgent(namespace, unattendedListAgent, true,
		&agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: unattendedListEntries("admin@example.com", unattendedRowRunning)}))
	console := impersonatedClient(t, cfg, namespace, webConsoleCRPolicyConsole)
	patch := func(c client.Client, body string) error {
		obj := &unstructured.Unstructured{}
		obj.SetGroupVersionKind(platformAgentGVK)
		obj.SetNamespace(key.Namespace)
		obj.SetName(key.Name)
		return c.Patch(ctx, obj, client.RawPatch(types.MergePatchType, []byte(body)))
	}
	// refusedByThePolicy is a refusal with the text of the policy's rule for
	// spec, so a refusal of RBAC or of the CRD does not count.
	refusedByThePolicy := func(err error) bool {
		return (apierrors.IsForbidden(err) || apierrors.IsInvalid(err)) && strings.Contains(err.Error(), unattendedListConsoleRuleText)
	}

	const (
		added   = `{"spec":{"schedules":{"` + unattendedListField + `":[{"name":"` + unattendedRowRunning + `","families":["proposal"],"setBy":"admin@example.com"},{"name":"` + unattendedRowDefaultOff + `","families":["proposal"],"setBy":"admin@example.com"}]}}}`
		changed = `{"spec":{"schedules":{"` + unattendedListField + `":[{"name":"` + unattendedRowRunning + `","families":["proposal"],"setBy":"someone@example.com"}]}}}`
	)
	// The policy is stored before it is enforced; wait until the console's
	// change of another field, the one the policy's own test waits on, is
	// refused. The writes of the list are not the probe.
	const envPatch = `{"spec":{"deployment":{"env":[{"name":"WATCHER_ALERT_EXCLUDE","value":"*"}]}}}`
	deadline := time.Now().Add(webConsoleCRPolicyActivation)
	for {
		err := patch(console, envPatch)
		if refusedByThePolicy(err) {
			break
		}
		if err == nil {
			if err := patch(admin, `{"spec":{"deployment":null}}`); err != nil {
				t.Fatal(err)
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last patch: %v)", webConsoleCRPolicyActivation, err)
		}
		time.Sleep(time.Second)
	}
	for _, tc := range []struct{ name, body string }{{"an added entry", added}, {"a changed entry", changed}} {
		if err := patch(console, tc.body); !refusedByThePolicy(err) {
			t.Errorf("the console, %s: err=%v, want the policy's refusal (%q)", tc.name, err, unattendedListConsoleRuleText)
		}
	}
	if got := storedUnattendedList(ctx, t, admin, key); len(got) != 1 || got[0].(map[string]any)["setBy"] != "admin@example.com" {
		t.Errorf("the stored list changed under the console's refused writes: %v", got)
	}
	// The controls: the admin's same write is admitted, and so is the console's
	// write of its own field.
	if err := patch(admin, changed); err != nil {
		t.Errorf("the admin, a changed entry: refused, want admitted: %v", err)
	}
	if err := patch(console, `{"metadata":{"annotations":{"kubeagents.x-k8s.io/active-model":"claude"}}}`); err != nil {
		t.Errorf("the console, its own annotation: refused, want admitted: %v", err)
	}
}

// TestAnOverrideEntryRequiresSuspend holds the premise of the tests above. An
// override entry is {name, suspend} with suspend required, so no stored entry
// leaves suspension to an older operator's reading of an absent value.
func TestAnOverrideEntryRequiresSuspend(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatal(err)
	}
	for i, spec := range crdSpecSchemas(t, parseCRD(t, raw)) {
		item := spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)["overrides"].(map[string]any)["items"].(map[string]any)
		var required []string
		for _, name := range item["required"].([]any) {
			required = append(required, name.(string))
		}
		slices.Sort(required)
		if !slices.Equal(required, []string{"name", "suspend"}) {
			t.Errorf("version %d: an override entry requires %v, want [name suspend]", i, required)
		}
		properties := slices.Sorted(maps.Keys(item["properties"].(map[string]any)))
		if !slices.Equal(properties, []string{"name", "suspend"}) {
			t.Errorf("version %d: an override entry has the keys %v, want [name suspend]: a new key needs the rollback tests of this file", i, properties)
		}
		// The keys of spec.schedules: a new one needs the rollback tests of
		// this file too. hermesCron (#5625) is a scalar switch, not a list of
		// this kind: it acts only on the agent image's Hermes cron and suspends
		// or resumes no AgentSchedule, and its rollback tests are
		// TestAnOlderCRDPrunesHermesCronEnvtest and the cases in
		// platformagent_hermes_cron_test.go.
		schedules := slices.Sorted(maps.Keys(spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)))
		if !slices.Equal(schedules, []string{"destinations", "hermesCron", "overrides", "suspendAll", unattendedListField}) {
			t.Errorf("version %d: spec.schedules has the keys %v, want [destinations hermesCron overrides suspendAll %s]: a new key needs the rollback tests of this file", i, schedules, unattendedListField)
		}
	}
}
