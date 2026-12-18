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

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The newer-to-older tests for the opt-in of a built-in schedule
// (docs/designs/unattended-write-permit.md, row 3: "a rollback must not
// un-suspend anything"). The opt-in is decided as a list of its own beside
// spec.schedules.overrides, the form of spec.schedules.destinations (the
// security approver's answer of 2026-12-14 on #6526), and a later release
// adds that list. This release's operator does not know it. The tests serve a
// CRD that has such a list, store objects that use it, and run this release's
// operator on them.

const (
	// laterListField is the list of the later release. The name is the
	// fixture's: this release has no field of that name, which is the point.
	laterListField = "laterReleaseList"
	// laterWritesField is the AgentSchedule field the later release copies an
	// entry to (row 3 of the design).
	laterWritesField = "writes"

	agentScheduleCRDFile = "kubeagents.x-k8s.io_agentschedules.yaml"
	laterListAgent       = "platform-agent"
	laterListEventBuffer = 256
	laterListReconciles  = 3
	// laterListPolicyRuleText is in the message of the console policy's rule
	// for spec (config/admission/web-console-cr-policy.yaml).
	laterListPolicyRuleText = "may change only spec.integration on"

	laterRowDefaultOff  = "held-by-its-row"
	laterRowDirectEdit  = "held-by-a-direct-edit"
	laterRowOverrideOff = "held-by-an-override"
	laterRowRunNowOnly  = "run-now-only"
	laterRowRunning     = "running"
)

var agentScheduleGVK = schema.GroupVersionKind{Group: "kubeagents.x-k8s.io", Version: "v1alpha1", Kind: "AgentSchedule"}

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

// laterReleaseCRDDir is this release's CRDs with the two fields of the later
// release added: the list beside overrides in the PlatformAgent, whose entries
// keep each key they are given, and spec.writes in the AgentSchedule. It also
// returns the PlatformAgent CRD of this release and of the later one.
func laterReleaseCRDDir(t *testing.T) (dir string, release, later map[string]any) {
	t.Helper()
	dir = t.TempDir()
	files, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatalf("reading the CRD directory: %v", err)
	}
	for _, file := range files {
		raw, err := os.ReadFile(filepath.Join(envtestCRDDir, file.Name()))
		if err != nil {
			t.Fatal(err)
		}
		switch file.Name() {
		case platformAgentCRDFile:
			release, later = parseCRD(t, raw), parseCRD(t, raw)
			for _, spec := range crdSpecSchemas(t, later) {
				schedules := spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)
				if _, ok := schedules[laterListField]; ok {
					t.Fatalf("spec.schedules.%s is in this release's CRD; the fixture would not be a skew", laterListField)
				}
				schedules[laterListField] = map[string]any{
					"type": "array",
					"items": map[string]any{
						"type":                                 "object",
						"required":                             []any{"name"},
						"properties":                           map[string]any{"name": map[string]any{"type": "string"}},
						"x-kubernetes-preserve-unknown-fields": true,
					},
					"x-kubernetes-list-type":     "map",
					"x-kubernetes-list-map-keys": []any{"name"},
				}
			}
			if raw, err = yaml.Marshal(later); err != nil {
				t.Fatal(err)
			}
		case agentScheduleCRDFile:
			doc := parseCRD(t, raw)
			for _, spec := range crdSpecSchemas(t, doc) {
				properties := spec["properties"].(map[string]any)
				if _, ok := properties[laterWritesField]; ok {
					t.Fatalf("spec.%s is in this release's AgentSchedule CRD; the fixture would not be a skew", laterWritesField)
				}
				properties[laterWritesField] = map[string]any{"type": "array", "items": map[string]any{"type": "string"}}
			}
			if raw, err = yaml.Marshal(doc); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(dir, file.Name()), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if release == nil {
		t.Fatalf("%s is not in %s", platformAgentCRDFile, envtestCRDDir)
	}
	return dir, release, later
}

// laterListEntries is one entry of the later release's list for each name.
// The operator under test reads none of the keys.
func laterListEntries(names ...string) []any {
	entries := make([]any, 0, len(names))
	for _, name := range names {
		entries = append(entries, map[string]any{"name": name, "families": []any{"proposal"}, "note": "admin@example.com"})
	}
	return entries
}

// laterListPlatformAgent is a PlatformAgent as the later release stores it:
// spec.schedules as given, which may hold the list this release's types drop.
func laterListPlatformAgent(t *testing.T, namespace, name string, finalizer bool, schedules map[string]any) *unstructured.Unstructured {
	t.Helper()
	typed := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	if finalizer {
		typed.Finalizers = []string{platformAgentFinalizer}
	}
	content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(typed)
	if err != nil {
		t.Fatal(err)
	}
	obj := &unstructured.Unstructured{Object: content}
	obj.SetGroupVersionKind(platformAgentGVK)
	if schedules != nil {
		if err := unstructured.SetNestedMap(obj.Object, schedules, "spec", "schedules"); err != nil {
			t.Fatal(err)
		}
	}
	return obj
}

// storedLaterList is the list as the API server returns it, read without this
// release's types; nil when the object has none.
func storedLaterList(ctx context.Context, t *testing.T, c client.Client, key types.NamespacedName) []any {
	t.Helper()
	obj := &unstructured.Unstructured{}
	obj.SetGroupVersionKind(platformAgentGVK)
	if err := c.Get(ctx, key, obj); err != nil {
		t.Fatalf("reading %s: %v", key, err)
	}
	list, _, err := unstructured.NestedSlice(obj.Object, "spec", "schedules", laterListField)
	if err != nil {
		t.Fatal(err)
	}
	return list
}

func laterListRows() []builtinSchedule {
	return []builtinSchedule{
		builtinTestRow(laterRowDefaultOff, func(row *builtinSchedule) { row.Spec.Suspend = true }),
		builtinTestRow(laterRowDirectEdit, nil),
		builtinTestRow(laterRowOverrideOff, nil),
		builtinTestRow(laterRowRunNowOnly, func(row *builtinSchedule) { row.RunNowOnly = true }),
		builtinTestRow(laterRowRunning, nil),
	}
}

func laterListReconciler(c client.Client, scheme *runtime.Scheme, rows []builtinSchedule) *PlatformAgentReconciler {
	return &PlatformAgentReconciler{
		Client: c, APIReader: c, Scheme: scheme, Recorder: record.NewFakeRecorder(laterListEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows },
	}
}

// builtinPass is one pass of the operator's built-in schedule reconciler on
// the stored PlatformAgent, read into this release's types as a reconcile does.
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

// laterListSuspends stores a PlatformAgent whose built-ins are held off in
// each way the operator knows, runs the operator on it, and returns
// spec.suspend of each built-in. The object has the finalizer, as one that the
// later release's operator reconciled before the rollback has.
func laterListSuspends(ctx context.Context, t *testing.T, c client.Client, scheme *runtime.Scheme, namespace string, suspendAll, withList bool) map[string]bool {
	t.Helper()
	rows := laterListRows()
	names := builtinScheduleNames(rows)
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	profile := testAgentProfile(namespace, rows[0].Spec.ProfileRef.Name)
	mustCreate(ctx, t, c, &profile)
	schedules := map[string]any{"overrides": []any{map[string]any{"name": laterRowOverrideOff, "suspend": true}}}
	if suspendAll {
		schedules["suspendAll"] = true
	}
	if withList {
		schedules[laterListField] = laterListEntries(names...)
	}
	mustCreate(ctx, t, c, laterListPlatformAgent(t, namespace, laterListAgent, true, schedules))
	key := types.NamespacedName{Namespace: namespace, Name: laterListAgent}
	r := laterListReconciler(c, scheme, rows)

	builtinPass(ctx, t, r, key)
	// Someone suspends one built-in directly, after the operator rendered it.
	direct := &agentv1alpha1.AgentSchedule{}
	if err := c.Get(ctx, types.NamespacedName{Namespace: namespace, Name: laterRowDirectEdit}, direct); err != nil {
		t.Fatal(err)
	}
	direct.Spec.Suspend = true
	if err := c.Update(ctx, direct); err != nil {
		t.Fatalf("suspending %s directly: %v", laterRowDirectEdit, err)
	}
	// The whole reconcile, three times: its status writes and its patches of
	// the PlatformAgent are the operator's own code, and it runs the built-in
	// schedule pass again.
	typed := &agentv1alpha1.PlatformAgent{}
	if err := c.Get(ctx, key, typed); err != nil {
		t.Fatal(err)
	}
	mustCreate(ctx, t, c, shellSandboxKeysSecret(typed))
	for pass := range laterListReconciles {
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
	if got := len(storedLaterList(ctx, t, c, key)); got != want {
		t.Errorf("%s: the stored list has %d entries after the operator's passes, want %d", namespace, got, want)
	}
	suspends := map[string]bool{}
	for _, name := range names {
		sched := &unstructured.Unstructured{}
		sched.SetGroupVersionKind(agentScheduleGVK)
		if err := c.Get(ctx, types.NamespacedName{Namespace: namespace, Name: name}, sched); err != nil {
			t.Fatalf("%s: reading the built-in %s: %v", namespace, name, err)
		}
		suspends[name], _, _ = unstructured.NestedBool(sched.Object, "spec", "suspend")
		if _, found, _ := unstructured.NestedFieldNoCopy(sched.Object, "spec", laterWritesField); found {
			t.Errorf("%s: the built-in %s has spec.%s, which this operator never writes", namespace, name, laterWritesField)
		}
	}
	return suspends
}

// TestALaterReleasesListBesideOverridesChangesNoSuspendEnvtest is the rollback
// of the operator alone: the CRD and the stored object are the later
// release's, the operator is this one. Each built-in that its row, a direct
// edit, an override, suspendAll or the run-now-only rule holds off stays off,
// with and without an entry for it in the list, and the list stays stored
// under the operator's whole reconcile.
func TestALaterReleasesListBesideOverridesChangesNoSuspendEnvtest(t *testing.T) {
	dir, _, _ := laterReleaseCRDDir(t)
	cfg, scheme := startEnvtestConfigWithCRDs(t, dir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	for _, tc := range []struct {
		name       string
		suspendAll bool
		want       map[string]bool
	}{
		{"each-rule", false, map[string]bool{
			laterRowDefaultOff: true, laterRowDirectEdit: true, laterRowOverrideOff: true, laterRowRunNowOnly: true, laterRowRunning: false,
		}},
		{"suspend-all", true, map[string]bool{
			laterRowDefaultOff: true, laterRowDirectEdit: true, laterRowOverrideOff: true, laterRowRunNowOnly: true, laterRowRunning: true,
		}},
	} {
		without := laterListSuspends(ctx, t, c, scheme, "later-list-"+tc.name+"-control", tc.suspendAll, false)
		with := laterListSuspends(ctx, t, c, scheme, "later-list-"+tc.name, tc.suspendAll, true)
		if !maps.Equal(without, tc.want) {
			t.Errorf("%s, no list: spec.suspend of the built-ins = %v, want %v", tc.name, without, tc.want)
		}
		if !maps.Equal(with, without) {
			t.Errorf("%s: spec.suspend of the built-ins = %v with the list and %v without it; the list must change none", tc.name, with, without)
		}
	}
}

// TestAnOlderCRDAndAStoredListBesideOverridesEnvtest is the rollback of the
// CRD: the object was stored under the later release's CRD, and then this
// release's CRD, which has no such list, is applied over it, as the rollback
// runbook does. It holds what the API server does with the stored list: no
// read under the older CRD returns it, a write of the object under the older
// CRD drops it for good, and without such a write it is back when the later
// CRD is applied again.
func TestAnOlderCRDAndAStoredListBesideOverridesEnvtest(t *testing.T) {
	dir, release, later := laterReleaseCRDDir(t)
	cfg, scheme := startEnvtestConfigWithCRDs(t, dir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const namespace = "later-list-older-crd"
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	schedules := func() map[string]any {
		return map[string]any{laterListField: laterListEntries(laterRowRunning)}
	}
	untouched := types.NamespacedName{Namespace: namespace, Name: "not-written-under-the-older-crd"}
	written := types.NamespacedName{Namespace: namespace, Name: "written-under-the-older-crd"}
	statusWritten := types.NamespacedName{Namespace: namespace, Name: "status-written-under-the-older-crd"}
	for _, key := range []types.NamespacedName{untouched, written, statusWritten} {
		mustCreate(ctx, t, c, laterListPlatformAgent(t, namespace, key.Name, true, schedules()))
		if got := len(storedLaterList(ctx, t, c, key)); got != 1 {
			t.Fatalf("%s: the later release's CRD stored %d entries of the list, want 1; the fixture is not a skew", key.Name, got)
		}
	}

	probes := 0
	// keepsTheList reports whether the CRD the API server serves now stores the
	// list of a new object.
	keepsTheList := func() bool {
		t.Helper()
		probes++
		key := types.NamespacedName{Namespace: namespace, Name: fmt.Sprintf("probe-%d", probes)}
		probe := laterListPlatformAgent(t, namespace, key.Name, false, schedules())
		mustCreate(ctx, t, c, probe)
		kept := len(storedLaterList(ctx, t, c, key)) == 1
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
	annotate := func(key types.NamespacedName) {
		t.Helper()
		obj := &unstructured.Unstructured{}
		obj.SetGroupVersionKind(platformAgentGVK)
		obj.SetNamespace(key.Namespace)
		obj.SetName(key.Name)
		if err := c.Patch(ctx, obj, client.RawPatch(types.MergePatchType, []byte(`{"metadata":{"annotations":{"example.com/touched":"1"}}}`))); err != nil {
			t.Fatalf("writing %s: %v", key.Name, err)
		}
	}

	setStatus := func(key types.NamespacedName) {
		t.Helper()
		obj := &unstructured.Unstructured{}
		obj.SetGroupVersionKind(platformAgentGVK)
		obj.SetNamespace(key.Namespace)
		obj.SetName(key.Name)
		if err := c.Status().Patch(ctx, obj, client.RawPatch(types.MergePatchType, []byte(`{"status":{"phase":"Provisioning"}}`))); err != nil {
			t.Fatalf("writing the status of %s: %v", key.Name, err)
		}
	}
	entries := func(when string, want map[types.NamespacedName]int) {
		t.Helper()
		for key, n := range want {
			if got := len(storedLaterList(ctx, t, c, key)); got != n {
				t.Errorf("%s, %s: the list has %d entries, want %d", when, key.Name, got, n)
			}
		}
	}

	// Under the older CRD no read returns the list.
	serve(release, false)
	entries("under the older CRD", map[types.NamespacedName]int{untouched: 0, written: 0, statusWritten: 0})
	annotate(written)
	setStatus(statusWritten)
	entries("under the older CRD, after the writes", map[types.NamespacedName]int{untouched: 0, written: 0, statusWritten: 0})

	// The API server prunes what it reads and what it writes, and it rewrites
	// no stored object by itself. So a write under the older CRD, the
	// operator's status write among them, drops the list for good, and the list
	// of an object that nothing wrote is back once the later CRD is served.
	serve(later, true)
	entries("under the later CRD again", map[types.NamespacedName]int{untouched: 1, written: 0, statusWritten: 0})
}

// TestThisOperatorsWritesAndALaterReleasesListEnvtest holds which forms of
// write of a PlatformAgent keep a list the operator's types do not know, and
// which drop it. A status update and a merge patch from the operator's types,
// made here in the forms the operator uses, and the operator's merge patch of
// spec.mode keep it. The whole-object update with which a reconcile adds the
// finalizer drops it. The same holds for spec.writes of a built-in
// AgentSchedule: it stays until the operator next updates that schedule.
func TestThisOperatorsWritesAndALaterReleasesListEnvtest(t *testing.T) {
	dir, _, _ := laterReleaseCRDDir(t)
	cfg, scheme := startEnvtestConfigWithCRDs(t, dir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const namespace = "later-list-writes"
	rows := []builtinSchedule{builtinTestRow(laterRowRunning, nil)}
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	profile := testAgentProfile(namespace, rows[0].Spec.ProfileRef.Name)
	mustCreate(ctx, t, c, &profile)
	key := types.NamespacedName{Namespace: namespace, Name: laterListAgent}
	// No finalizer: an object created while this operator runs.
	agent := laterListPlatformAgent(t, namespace, laterListAgent, false, map[string]any{laterListField: laterListEntries(laterRowRunning)})
	if err := unstructured.SetNestedField(agent.Object, "today", "spec", "mode"); err != nil {
		t.Fatal(err)
	}
	mustCreate(ctx, t, c, agent)
	r := laterListReconciler(c, scheme, rows)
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
		if got := len(storedLaterList(ctx, t, c, key)); got != 1 {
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
	if got := len(storedLaterList(ctx, t, c, key)); got != 0 {
		t.Errorf("the stored list has %d entries after the whole-object update that adds the finalizer, want 0", got)
	}

	builtinPass(ctx, t, r, key)
	schedKey := types.NamespacedName{Namespace: namespace, Name: laterRowRunning}
	writes := func() []string {
		t.Helper()
		sched := &unstructured.Unstructured{}
		sched.SetGroupVersionKind(agentScheduleGVK)
		if err := c.Get(ctx, schedKey, sched); err != nil {
			t.Fatal(err)
		}
		got, _, _ := unstructured.NestedStringSlice(sched.Object, "spec", laterWritesField)
		return got
	}
	sched := &unstructured.Unstructured{}
	sched.SetGroupVersionKind(agentScheduleGVK)
	sched.SetNamespace(schedKey.Namespace)
	sched.SetName(schedKey.Name)
	if err := c.Patch(ctx, sched, client.RawPatch(types.MergePatchType, []byte(`{"spec":{"`+laterWritesField+`":["proposal"]}}`))); err != nil {
		t.Fatalf("writing spec.%s as the later release does: %v", laterWritesField, err)
	}
	builtinPass(ctx, t, r, key)
	if got := writes(); !slices.Equal(got, []string{"proposal"}) {
		t.Fatalf("spec.%s = %v after a pass that changes nothing, want it kept", laterWritesField, got)
	}
	// An override makes the operator update the schedule.
	override := &unstructured.Unstructured{}
	override.SetGroupVersionKind(platformAgentGVK)
	override.SetNamespace(key.Namespace)
	override.SetName(key.Name)
	if err := c.Patch(ctx, override, client.RawPatch(types.MergePatchType, []byte(`{"spec":{"schedules":{"overrides":[{"name":"`+laterRowRunning+`","suspend":true}]}}}`))); err != nil {
		t.Fatal(err)
	}
	builtinPass(ctx, t, r, key)
	if got := writes(); len(got) != 0 {
		t.Errorf("spec.%s = %v after the operator updated the schedule, want none", laterWritesField, got)
	}
}

// TestTheWebConsoleCannotWriteALaterReleasesListEnvtest holds the console's
// admission policy to a list it was not written for: the policy compares each
// spec field but integration as a whole, so the console's ServiceAccount can
// neither add an entry nor change one. The CRD is the later release's, because
// this release's would prune the list before the policy reads the object.
func TestTheWebConsoleCannotWriteALaterReleasesListEnvtest(t *testing.T) {
	dir, _, _ := laterReleaseCRDDir(t)
	cfg, scheme := startEnvtestConfigWithCRDs(t, dir)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	applyAdmissionPolicyFile(ctx, t, admin, webConsoleCRPolicyFile)
	const namespace = "later-list-console"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: webConsoleCRPolicyConsole, Namespace: namespace}})
	mustCreate(ctx, t, admin, &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-patch", Namespace: namespace},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{platformAgentGVK.Group}, Resources: []string{"platformagents"},
			ResourceNames: []string{laterListAgent}, Verbs: []string{"get", "patch"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-patch", Namespace: namespace},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "cr-patch"},
		Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: webConsoleCRPolicyConsole, Namespace: namespace}},
	})
	key := types.NamespacedName{Namespace: namespace, Name: laterListAgent}
	mustCreate(ctx, t, admin, laterListPlatformAgent(t, namespace, laterListAgent, true, map[string]any{laterListField: laterListEntries(laterRowRunning)}))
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
		return (apierrors.IsForbidden(err) || apierrors.IsInvalid(err)) && strings.Contains(err.Error(), laterListPolicyRuleText)
	}

	const (
		added   = `{"spec":{"schedules":{"` + laterListField + `":[{"name":"` + laterRowRunning + `","families":["proposal"],"note":"admin@example.com"},{"name":"` + laterRowDefaultOff + `","families":["proposal"]}]}}}`
		changed = `{"spec":{"schedules":{"` + laterListField + `":[{"name":"` + laterRowRunning + `","families":["proposal"],"note":"someone@example.com"}]}}}`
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
			t.Errorf("the console, %s: err=%v, want the policy's refusal (%q)", tc.name, err, laterListPolicyRuleText)
		}
	}
	if got := storedLaterList(ctx, t, admin, key); len(got) != 1 || got[0].(map[string]any)["note"] != "admin@example.com" {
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
		// The keys of spec.schedules: when a release adds the list for which
		// the fixture of this file stands, the tests above take the real field.
		// hermesCron (#5625) is a scalar switch, not that list: it acts only on
		// the agent image's Hermes cron and suspends or resumes no
		// AgentSchedule, and its rollback tests are TestAnOlderCRDPrunesHermesCronEnvtest
		// and the cases in platformagent_hermes_cron_test.go.
		schedules := slices.Sorted(maps.Keys(spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)))
		if !slices.Equal(schedules, []string{"destinations", "hermesCron", "overrides", "suspendAll"}) {
			t.Errorf("version %d: spec.schedules has the keys %v, want [destinations hermesCron overrides suspendAll]: a new key needs the rollback tests of this file, with the real field in place of %s", i, schedules, laterListField)
		}
	}
}
