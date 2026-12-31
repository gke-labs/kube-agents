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
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// foreignEnvtestManager is the other field manager in these tests.
	foreignEnvtestManager = "intruder"
	// foreignEnvtestRolloutManager is the manager `kubectl rollout restart`
	// writes its annotation under.
	foreignEnvtestRolloutManager = "kubectl-rollout"
	foreignEnvtestRestartedAt    = "2026-12-11T00:00:00Z"

	foreignEnvtestEnv       = "INTRUDER_TOKEN"
	foreignEnvtestVolume    = "intruder-secret"
	foreignEnvtestMountPath = "/intruder"
	foreignEnvtestSidecar   = "intruder-sidecar"

	foreignEnvtestEventBuffer = 1000
	// foreignEnvtestOtherManager is a second other manager.
	foreignEnvtestOtherManager = "intruder-meta"
)

// foreignEnvtest is one CR rendered against envtest, with the reconciler and
// its recorder.
type foreignEnvtest struct {
	cl    client.WithWatch
	r     *PlatformAgentReconciler
	rec   *record.FakeRecorder
	agent *agentv1alpha1.PlatformAgent
	req   ctrl.Request
}

func newForeignEnvtest(t *testing.T, namespace string) *foreignEnvtest {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	cl, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatalf("envtest client: %v", err)
	}
	ctx := context.Background()
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: envtestAgentName, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   envtestHarnessProject,
				Location:    envtestHarnessLocation,
				ClusterName: envtestHarnessCluster,
			},
		},
	}
	if err := cl.Create(ctx, agent); err != nil {
		t.Fatalf("creating PlatformAgent: %v", err)
	}
	if err := cl.Create(ctx, shellSandboxKeysSecret(agent)); err != nil {
		t.Fatalf("creating sandbox keys Secret: %v", err)
	}
	rec := record.NewFakeRecorder(foreignEnvtestEventBuffer)
	e := &foreignEnvtest{
		cl:    cl,
		r:     &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec},
		rec:   rec,
		agent: agent,
		req:   ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)},
	}
	for _, pass := range []string{"finalizer", "render"} {
		e.reconcile(t, pass)
	}
	drainEvents(rec)
	return e
}

func (e *foreignEnvtest) reconcile(t *testing.T, pass string) ctrl.Result {
	t.Helper()
	res, err := e.r.Reconcile(context.Background(), e.req)
	if err != nil {
		t.Fatalf("Reconcile (%s) failed: %v", pass, err)
	}
	return res
}

func (e *foreignEnvtest) ready(t *testing.T) *metav1.Condition {
	t.Helper()
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.cl.Get(context.Background(), e.req.NamespacedName, got); err != nil {
		t.Fatalf("reading the PlatformAgent back: %v", err)
	}
	return meta.FindStatusCondition(got.Status.Conditions, readyConditionType)
}

func (e *foreignEnvtest) deployment(t *testing.T, name string) *appsv1.Deployment {
	t.Helper()
	dep := &appsv1.Deployment{}
	if err := e.cl.Get(context.Background(), types.NamespacedName{Namespace: e.agent.Namespace, Name: name}, dep); err != nil {
		t.Fatalf("reading Deployment %s: %v", name, err)
	}
	return dep
}

func (e *foreignEnvtest) condition(t *testing.T) *metav1.Condition {
	t.Helper()
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.cl.Get(context.Background(), e.req.NamespacedName, got); err != nil {
		t.Fatalf("reading the PlatformAgent back: %v", err)
	}
	return meta.FindStatusCondition(got.Status.Conditions, foreignTemplateFieldsConditionType)
}

// applyAs server-side applies a partial Deployment pod spec as manager.
func applyAs(t *testing.T, cl client.Client, manager, namespace, name string, podSpec map[string]any, opts ...client.PatchOption) {
	t.Helper()
	u := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "apps/v1",
		"kind":       "Deployment",
		"metadata":   map[string]any{"name": name, "namespace": namespace},
		"spec":       map[string]any{"template": map[string]any{"spec": podSpec}},
	}}
	if err := cl.Patch(context.Background(), u, client.Apply, append([]client.PatchOption{client.FieldOwner(manager)}, opts...)...); err != nil {
		t.Fatalf("applying as %s to Deployment %s: %v", manager, name, err)
	}
}

// intrude adds, as foreignEnvtestManager, an env var and a Secret mount to
// container, the Secret volume, and a sidecar.
func intrude(t *testing.T, cl client.Client, namespace, name, container string) {
	t.Helper()
	applyAs(t, cl, foreignEnvtestManager, namespace, name, map[string]any{
		"containers": []any{
			map[string]any{
				"name":         container,
				"env":          []any{map[string]any{"name": foreignEnvtestEnv, "value": "stolen"}},
				"volumeMounts": []any{map[string]any{"name": foreignEnvtestVolume, "mountPath": foreignEnvtestMountPath}},
			},
			map[string]any{"name": foreignEnvtestSidecar, "image": "busybox"},
		},
		"volumes": []any{map[string]any{"name": foreignEnvtestVolume, "secret": map[string]any{"secretName": "intruder"}}},
		"hostPID": true,
	})
}

// rolloutRestart writes the annotation `kubectl rollout restart` writes,
// under its manager.
func rolloutRestart(t *testing.T, cl client.Client, namespace, name string) {
	t.Helper()
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace}}
	patch := []byte(`{"spec":{"template":{"metadata":{"annotations":{"` + kubectlRestartedAtAnnotation + `":"` + foreignEnvtestRestartedAt + `"}}}}}`)
	if err := cl.Patch(context.Background(), dep, client.RawPatch(types.StrategicMergePatchType, patch), client.FieldOwner(foreignEnvtestRolloutManager)); err != nil {
		t.Fatalf("rollout restart of %s: %v", name, err)
	}
}

// eventsNaming returns the events with reason that mention every one of
// substrings.
func eventsNaming(events []string, reason string, substrings ...string) []string {
	var out []string
	for _, e := range events {
		if !strings.Contains(e, " "+reason+" ") {
			continue
		}
		all := true
		for _, s := range substrings {
			if !strings.Contains(e, s) {
				all = false
				break
			}
		}
		if all {
			out = append(out, e)
		}
	}
	return out
}

// intrusionPaths are the display paths of the four additions.
func intrusionPaths(container string) []string {
	return []string{
		"spec.template.spec.containers[name=\"" + container + "\"].env[name=\"" + foreignEnvtestEnv + "\"]",
		"spec.template.spec.containers[name=\"" + container + "\"].volumeMounts[mountPath=\"" + foreignEnvtestMountPath + "\"]",
		"spec.template.spec.volumes[name=\"" + foreignEnvtestVolume + "\"]",
		"spec.template.spec.containers[name=\"" + foreignEnvtestSidecar + "\"]",
		"spec.template.spec.hostPID",
	}
}

// applyDeploymentAs server-side applies a partial Deployment spec as manager.
func applyDeploymentAs(t *testing.T, cl client.Client, manager, namespace, name string, spec map[string]any) {
	t.Helper()
	u := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "apps/v1",
		"kind":       "Deployment",
		"metadata":   map[string]any{"name": name, "namespace": namespace},
		"spec":       spec,
	}}
	if err := cl.Patch(context.Background(), u, client.Apply, client.FieldOwner(manager)); err != nil {
		t.Fatalf("applying as %s to Deployment %s: %v", manager, name, err)
	}
}

// intrudeFurther adds, as foreignEnvtestOtherManager (an apply under the
// first manager would replace intrude's applied set), a nodeSelector,
// spec.paused
// and a template annotation and label.
func intrudeFurther(t *testing.T, cl client.Client, namespace, name string) {
	t.Helper()
	applyDeploymentAs(t, cl, foreignEnvtestOtherManager, namespace, name, map[string]any{
		"paused": true,
		"template": map[string]any{
			"metadata": map[string]any{
				"annotations": map[string]any{"sidecar.istio.io/inject": "true"},
				"labels":      map[string]any{"net.example/allow": "all"},
			},
			"spec": map[string]any{"nodeSelector": map[string]any{"intruder.example/pool": "mine"}},
		},
	})
}

// countingWrites wraps the reconciler's client and counts every write to a
// Deployment other than the operator's own apply.
func countingWrites(e *foreignEnvtest) *int {
	writes := 0
	e.r.Client = interceptor.NewClient(e.cl, interceptor.Funcs{
		Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if _, ok := obj.(*appsv1.Deployment); ok && patch.Type() != types.ApplyPatchType {
				writes++
			}
			return c.Patch(ctx, obj, patch, opts...)
		},
		Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			if _, ok := obj.(*appsv1.Deployment); ok {
				writes++
			}
			return c.Update(ctx, obj, opts...)
		},
	})
	return &writes
}

// reportedAndKept is the shared body: the additions land, a reconcile reports
// each once with the Deployment, path and manager, writes nothing to the
// Deployment, leaves it unchanged, and sets the condition; a second pass
// writes no Event again; removing the fields by hand clears the condition.
//
// checkVersion also requires the resourceVersion unchanged. That holds where
// the operator's own apply is a no-op on the pass; on the gateway the apply
// itself rewrites the object, which writes is what guards there.
func reportedAndKept(t *testing.T, e *foreignEnvtest, name string, paths []string, checkVersion bool) {
	t.Helper()
	before := e.deployment(t, name)
	writes := countingWrites(e)
	e.reconcile(t, "after intrusion")
	after := e.deployment(t, name)
	if *writes != 0 {
		t.Errorf("the operator wrote the Deployment %d times other than its apply", *writes)
	}
	if checkVersion && after.ResourceVersion != before.ResourceVersion {
		t.Errorf("resourceVersion moved from %s to %s: the reconcile changed the Deployment", before.ResourceVersion, after.ResourceVersion)
	}
	for _, mf := range after.ManagedFields {
		if mf.Manager == fieldOwner && mf.Operation != metav1.ManagedFieldsOperationApply {
			t.Errorf("the operator holds a %s entry on the Deployment: it wrote it other than by its apply", mf.Operation)
		}
	}
	if !jsonEqual(before.Spec, after.Spec) {
		t.Errorf("the Deployment's spec changed under a report-only check")
	}
	events := drainEvents(e.rec)
	onDep := eventsNaming(events, reasonForeignFieldFound, "Deployment "+e.agent.Namespace+"/"+name+" ")
	if len(onDep) != 1 {
		t.Fatalf("want one %s Event for %s, got %d: %q", reasonForeignFieldFound, name, len(onDep), events)
	}
	assertRankedNamed(t, "the Event", onDep[0], paths)
	if len(eventsNaming(events, reasonForeignFieldFound, "restartedAt")) != 0 {
		t.Errorf("an Event names the rollout-restart annotation: %q", events)
	}
	cond := e.condition(t)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != reasonForeignFieldFound {
		t.Fatalf("%s condition = %+v, want True/%s", foreignTemplateFieldsConditionType, cond, reasonForeignFieldFound)
	}
	assertRankedNamed(t, "the condition", cond.Message, paths)
	if ready := e.ready(t); ready != nil && ready.Reason == reasonForeignFieldFound {
		t.Errorf("Ready carries the foreign-field reason: %+v", ready)
	}

	e.reconcile(t, "again")
	if events := drainEvents(e.rec); len(eventsNaming(events, reasonForeignFieldFound)) != 0 {
		t.Errorf("a finding still present was reported again: %q", events)
	}
	if again := e.condition(t); again == nil || again.Message != cond.Message {
		t.Errorf("the condition changed on a pass that found the same fields: %+v", again)
	}

	// Removed by hand (the other writer's own apply with nothing), the
	// condition clears on the next pass.
	applyDeploymentAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{})
	applyDeploymentAs(t, e.cl, foreignEnvtestOtherManager, e.agent.Namespace, name, map[string]any{})
	e.reconcile(t, "removed by hand")
	if cond := e.condition(t); cond != nil {
		t.Errorf("the condition outlived the fields: %+v", cond)
	}
}

// rankedPaths are intrude's and intrudeFurther's additions in the order the
// operator ranks them: sidecar, (where in scope) the template annotation,
// volume, hostPID, env, mount, nodeSelector, paused, then the template label.
func rankedPaths(container string, metadata bool) []string {
	p := intrusionPaths(container)
	paths := []string{p[3]}
	if metadata {
		paths = append(paths, "spec.template.metadata.annotations.sidecar.istio.io/inject")
	}
	paths = append(paths, p[2], p[4], p[0], p[1], "spec.template.spec.nodeSelector", "spec.paused")
	if metadata {
		paths = append(paths, "spec.template.metadata.labels.net.example/allow")
	}
	return paths
}

// foreignHostileAlwaysNamed is how many of the top-ranked paths a bounded
// message must always name.
const foreignHostileAlwaysNamed = 3

// assertRankedNamed checks a bounded message names the paths (given in rank
// order) as a prefix: every path ranked ahead of a named one is named, the
// top foreignHostileAlwaysNamed always are, and only a message cut with
// "and N more" may leave the low-ranked rest out.
func assertRankedNamed(t *testing.T, what, msg string, paths []string) {
	t.Helper()
	named := 0
	for named < len(paths) && strings.Contains(msg, paths[named]+" (field manager ") {
		named++
	}
	for _, p := range paths[named:] {
		if strings.Contains(msg, p+" (field manager ") {
			t.Errorf("%s names %s but not %s, which ranks ahead of it: %q", what, p, paths[named], msg)
		}
	}
	if named < min(foreignHostileAlwaysNamed, len(paths)) {
		t.Errorf("%s does not name the top-ranked %s: %q", what, paths[named], msg)
	}
	if named < len(paths) && !strings.Contains(msg, "more)") {
		t.Errorf("%s leaves out %s without saying so: %q", what, paths[named], msg)
	}
}

// TestForeignFieldsOnTheBrokerAreReportedAndKeptEnvtest: another manager adds
// an env var, a Secret volume and its mount, a sidecar, hostPID, a
// nodeSelector, spec.paused and a template annotation and label to the
// credential broker. Each is reported once and kept; the operator writes
// nothing to the Deployment; the rollout-restart annotation isn't reported.
func TestForeignFieldsOnTheBrokerAreReportedAndKeptEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-broker")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	intrude(t, e.cl, e.agent.Namespace, name, container)
	intrudeFurther(t, e.cl, e.agent.Namespace, name)
	rolloutRestart(t, e.cl, e.agent.Namespace, name)
	reportedAndKept(t, e, name, rankedPaths(container, true), true)
}

// TestForeignFieldsOnTheGatewayAreReportedAndKeptEnvtest: the same additions
// on the gateway are reported and kept, except template metadata, which is
// out of scope there.
func TestForeignFieldsOnTheGatewayAreReportedAndKeptEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-gateway")
	name := e.agent.Name + "-gateway"
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	intrude(t, e.cl, e.agent.Namespace, name, container)
	intrudeFurther(t, e.cl, e.agent.Namespace, name)
	rolloutRestart(t, e.cl, e.agent.Namespace, name)
	reportedAndKept(t, e, name, rankedPaths(container, false), false)
	// Re-add and check the metadata additions are never named on the gateway.
	intrudeFurther(t, e.cl, e.agent.Namespace, name)
	e.reconcile(t, "metadata again")
	events := drainEvents(e.rec)
	if n := len(eventsNaming(events, reasonForeignFieldFound, "spec.template.metadata")); n != 0 {
		t.Errorf("template metadata reported on the gateway: %q", events)
	}
	if n := len(eventsNaming(events, reasonForeignFieldFound, "To keep a field on the gateway")); n == 0 {
		t.Errorf("the gateway's Events don't point to spec.deployment: %q", events)
	}
}

// TestCoOwnedAndDefaultValuedFieldsAreNotReportedEnvtest: an env var the
// operator also renders, applied with the same value by another manager, is
// the operator's; and a scalar another manager sets to the API server's
// default (dnsPolicy ClusterFirst) is no finding. Neither writes an Event or
// sets the condition.
func TestCoOwnedAndDefaultValuedFieldsAreNotReportedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-coowned")
	name := credentialProxyName(e.agent)
	c := e.deployment(t, name).Spec.Template.Spec.Containers[0]
	var shared *corev1.EnvVar
	for i := range c.Env {
		if c.Env[i].ValueFrom == nil && c.Env[i].Value != "" {
			shared = &c.Env[i]
			break
		}
	}
	if shared == nil {
		t.Fatalf("the broker container %s renders no plain env var to share", c.Name)
	}
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"dnsPolicy": string(corev1.DNSClusterFirst),
		"containers": []any{map[string]any{
			"name": c.Name,
			"env":  []any{map[string]any{"name": shared.Name, "value": shared.Value}},
		}},
	})
	e.reconcile(t, "co-owned")
	if events := drainEvents(e.rec); len(eventsNaming(events, reasonForeignFieldFound)) != 0 {
		t.Errorf("Events for a co-owned or default-valued field: %q", events)
	}
	if cond := e.condition(t); cond != nil {
		t.Errorf("condition set for a co-owned or default-valued field: %+v", cond)
	}
}

// TestASidecarBehindManyLabelsIsStillNamedEnvtest: thirty template labels
// sort ahead of a sidecar by name; ranked hostile-first, the sidecar is named
// in the one Event and in the bounded condition all the same.
func TestASidecarBehindManyLabelsIsStillNamedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-padded")
	name := credentialProxyName(e.agent)
	labels := map[string]any{}
	for i := range 30 {
		labels[fmt.Sprintf("aaaa.example/padding-label-%02d", i)] = "x"
	}
	applyDeploymentAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"template": map[string]any{
			"metadata": map[string]any{"labels": labels},
			"spec": map[string]any{"containers": []any{
				map[string]any{"name": "zzzz-sidecar", "image": "busybox"},
			}},
		},
	})
	e.reconcile(t, "padded")
	sidecar := "spec.template.spec.containers[name=\"zzzz-sidecar\"]"
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], sidecar) {
		t.Errorf("want one Event naming %s, got %q", sidecar, events)
	}
	if cond := e.condition(t); cond == nil || !strings.Contains(cond.Message, sidecar) {
		t.Errorf("the condition does not name %s: %+v", sidecar, cond)
	}
}

// TestAnExportedBrokerAppliedByAnotherManagerReportsOnlyWhatItAddsEnvtest:
// another manager server-side applies the whole live broker, as exported,
// with a sidecar added. It then owns every server default too; only the
// sidecar is reported.
func TestAnExportedBrokerAppliedByAnotherManagerReportsOnlyWhatItAddsEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-exported")
	name := credentialProxyName(e.agent)
	live := e.deployment(t, name)
	obj, err := runtime.DefaultUnstructuredConverter.ToUnstructured(live)
	if err != nil {
		t.Fatal(err)
	}
	u := &unstructured.Unstructured{Object: obj}
	u.SetAPIVersion("apps/v1")
	u.SetKind("Deployment")
	u.SetManagedFields(nil)
	u.SetResourceVersion("")
	u.SetUID("")
	u.SetCreationTimestamp(metav1.Time{})
	u.SetGeneration(0)
	delete(u.Object, "status")
	containers, _, _ := unstructured.NestedSlice(u.Object, "spec", "template", "spec", "containers")
	containers = append(containers, map[string]any{"name": "exported-sidecar", "image": "busybox"})
	if err := unstructured.SetNestedSlice(u.Object, containers, "spec", "template", "spec", "containers"); err != nil {
		t.Fatal(err)
	}
	if err := e.cl.Patch(context.Background(), u, client.Apply, client.FieldOwner("exporter"), client.ForceOwnership); err != nil {
		t.Fatalf("applying the exported broker: %v", err)
	}
	e.reconcile(t, "exported")
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	sidecar := "spec.template.spec.containers[name=\"exported-sidecar\"]"
	if len(events) != 1 || !strings.Contains(events[0], sidecar) || !strings.Contains(events[0], "has 1 new field(s)") {
		t.Errorf("want one Event naming only %s, got %q", sidecar, events)
	}
	if cond := e.condition(t); cond == nil || !strings.Contains(cond.Message, sidecar) || strings.Count(cond.Message, "Deployment ") != 1 {
		t.Errorf("the condition should name the sidecar alone: %+v", cond)
	}
}

// paddedEnv is count padding env vars, named to sort ahead of anything.
func paddedEnv(count int) []any {
	var env []any
	for i := range count {
		env = append(env, map[string]any{"name": fmt.Sprintf("AAAA_PADDING_%02d", i), "value": "x"})
	}
	return env
}

// TestAHookBehindManyEnvVarsIsStillNamedEnvtest: forty padding env vars and a
// postStart exec hook on the broker's container; the hook ranks with the
// container and is named in the Event and the condition.
func TestAHookBehindManyEnvVarsIsStillNamedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-hook")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"containers": []any{map[string]any{
			"name":      container,
			"env":       paddedEnv(40),
			"lifecycle": map[string]any{"postStart": map[string]any{"exec": map[string]any{"command": []any{"sh", "-c", "true"}}}},
		}},
	})
	e.reconcile(t, "hook")
	hook := "spec.template.spec.containers[name=\"" + container + "\"].lifecycle"
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], hook) {
		t.Errorf("want one Event naming %s, got %q", hook, events)
	}
	if cond := e.condition(t); cond == nil || !strings.Contains(cond.Message, hook) {
		t.Errorf("the condition does not name %s: %+v", hook, cond)
	}
}

// TestHostAliasesBehindManyEnvVarsAreStillNamedEnvtest: the same padding
// with a hostAliases entry, which ranks with the host settings.
func TestHostAliasesBehindManyEnvVarsAreStillNamedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-hostaliases")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"hostAliases": []any{map[string]any{"ip": "10.9.9.9", "hostnames": []any{"metadata.google.internal"}}},
		"containers":  []any{map[string]any{"name": container, "env": paddedEnv(40)}},
	})
	e.reconcile(t, "hostAliases")
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], "spec.template.spec.hostAliases") {
		t.Errorf("want one Event naming hostAliases, got %q", events)
	}
	if cond := e.condition(t); cond == nil || !strings.Contains(cond.Message, "spec.template.spec.hostAliases") {
		t.Errorf("the condition does not name hostAliases: %+v", cond)
	}
}

// TestALongOrForgedEnvNameStaysBoundedAndQuotedEnvtest: an env var named with
// twenty thousand characters, and one whose name imitates another entry,
// leave both messages under the bound, the sidecar beside them still named,
// and the forged text inside a quoted name.
func TestALongOrForgedEnvNameStaysBoundedAndQuotedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-longname")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	forged := `X; spec.template.spec.hostNetwork (field manager "kubectl")`
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"containers": []any{
			map[string]any{"name": container, "env": []any{
				map[string]any{"name": strings.Repeat("L", 20000), "value": "x"},
				map[string]any{"name": forged, "value": "x"},
			}},
			map[string]any{"name": "zz-sidecar", "image": "busybox"},
		},
	})
	e.reconcile(t, "long name")
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 {
		t.Fatalf("want one Event, got %d", len(events))
	}
	msg := strings.TrimPrefix(events[0], "Warning "+reasonForeignFieldFound+" ")
	if len(msg) > foreignFieldMessageMax {
		t.Errorf("the Event is %d bytes, over %d", len(msg), foreignFieldMessageMax)
	}
	cond := e.condition(t)
	if cond == nil || len(cond.Message) > foreignFieldMessageMax {
		t.Fatalf("condition = %+v", cond)
	}
	sidecar := "spec.template.spec.containers[name=\"zz-sidecar\"]"
	for what, m := range map[string]string{"the Event": msg, "the condition": cond.Message} {
		if !strings.Contains(m, sidecar) {
			t.Errorf("%s does not name the sidecar: %q", what, m)
		}
		if strings.Contains(m, "spec.template.spec.hostNetwork (field manager \"kubectl\")") && !strings.Contains(m, strconv.Quote(forged)) {
			t.Errorf("%s carries the forged entry unquoted: %q", what, m)
		}
		if strings.Contains(m, strings.Repeat("L", foreignFieldEntryMax+1)) {
			t.Errorf("%s carries the long name past the per-entry cap", what)
		}
		// Capped, the long entry fits beside the sidecar instead of being
		// pushed out of the message whole.
		if !strings.Contains(m, strings.Repeat("L", foreignFieldEntryMax/2)) {
			t.Errorf("%s leaves the long-named env var out instead of capping it: %q", what, m)
		}
	}
}

// TestAnUnappliedDeploymentKeepsItsFindingsEnvtest: the broker carries a
// foreign field; on a later pass the broker isn't applied (as the MCP server
// and curator aren't while the auth callout is held). The recheck before the
// condition is written still finds the field, without a second Event; once
// the Deployment is gone, its findings are dropped.
func TestAnUnappliedDeploymentKeepsItsFindingsEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-unapplied")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	intrude(t, e.cl, e.agent.Namespace, name, container)
	e.reconcile(t, "found")
	drainEvents(e.rec)

	// A pass that applied nothing: a fresh collector, then the recheck.
	ctx := withForeignTemplateFields(context.Background())
	e.r.recheckUnappliedForeignTemplateFields(ctx, e.agent)
	sidecar := "spec.template.spec.containers[name=\"" + foreignEnvtestSidecar + "\"]"
	if msg := foreignTemplateFieldsFrom(ctx).message(); !strings.Contains(msg, sidecar) {
		t.Errorf("the recheck lost the broker's findings: %q", msg)
	}
	if events := drainEvents(e.rec); len(eventsNaming(events, reasonForeignFieldFound)) != 0 {
		t.Errorf("the recheck wrote an Event for findings already reported: %q", events)
	}

	if err := e.cl.Delete(context.Background(), &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: e.agent.Namespace}}); err != nil {
		t.Fatal(err)
	}
	ctx = withForeignTemplateFields(context.Background())
	e.r.recheckUnappliedForeignTemplateFields(ctx, e.agent)
	if msg := foreignTemplateFieldsFrom(ctx).message(); msg != "" {
		t.Errorf("a deleted Deployment's findings were kept: %q", msg)
	}
	mem := e.r.foreignFieldMemoryFor(e.agent)
	key := types.NamespacedName{Namespace: e.agent.Namespace, Name: name}
	if _, ok := mem.reported[key]; ok {
		t.Error("the deleted Deployment is still remembered")
	}
	if _, ok := mem.remembered[key]; ok {
		t.Error("the deleted Deployment's findings are still remembered")
	}
}

// TestARecheckedPoolKeepsItsScopeWhenItsLabelIsStrippedEnvtest: a profile
// pool's findings are remembered; another writer strips the label that marks
// it a pool. The recheck uses the remembered scope and still names them.
func TestARecheckedPoolKeepsItsScopeWhenItsLabelIsStrippedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-pool-label")
	ctx := withForeignTemplateFields(context.Background())
	ns := profileNamespaceName(e.agent)
	if err := e.cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatalf("creating the profile namespace: %v", err)
	}
	labels := profileWorkerLabels(e.agent, "p", "t")
	pool := &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: profilePoolName("p", "t"), Namespace: ns, Labels: labels},
		Spec: appsv1.DeploymentSpec{
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "worker", Image: "example.com/worker:v1"}}},
			},
		},
	}
	if err := e.r.applyManaged(ctx, e.agent, pool.DeepCopy()); err != nil {
		t.Fatalf("applying the pool: %v", err)
	}
	applyDeploymentAs(t, e.cl, foreignEnvtestManager, ns, pool.Name, map[string]any{
		"template": map[string]any{
			"metadata": map[string]any{"annotations": map[string]any{"sidecar.istio.io/inject": "true"}},
			"spec":     map[string]any{"containers": []any{map[string]any{"name": "worker", "env": []any{map[string]any{"name": foreignEnvtestEnv, "value": "x"}}}}},
		},
	})
	if err := e.r.applyManaged(ctx, e.agent, pool.DeepCopy()); err != nil {
		t.Fatalf("re-applying the pool: %v", err)
	}
	strip := []byte(`{"metadata":{"labels":{"` + a2aComponentLabel + `":null}}}`)
	if err := e.cl.Patch(ctx, &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: pool.Name, Namespace: ns}}, client.RawPatch(types.MergePatchType, strip), client.FieldOwner("label-stripper")); err != nil {
		t.Fatalf("stripping the label: %v", err)
	}
	// A second annotation after the strip is new to the recheck, so only the
	// remembered scope (template metadata on a pool) can find it.
	applyDeploymentAs(t, e.cl, "late-annotator", ns, pool.Name, map[string]any{
		"template": map[string]any{"metadata": map[string]any{"annotations": map[string]any{"vault.hashicorp.com/agent-inject": "true"}}},
	})
	drainEvents(e.rec)

	rctx := withForeignTemplateFields(context.Background())
	e.r.recheckUnappliedForeignTemplateFields(rctx, e.agent)
	msg := foreignTemplateFieldsFrom(rctx).message()
	if !strings.Contains(msg, foreignEnvtestEnv) {
		t.Errorf("the recheck dropped the pool's findings once its label was stripped: %q", msg)
	}
	// Template metadata is in scope on a pool only; the recheck must keep it.
	if !strings.Contains(msg, "spec.template.metadata.annotations.vault.hashicorp.com/agent-inject") {
		t.Errorf("the recheck lost the pool's template-metadata scope: %q", msg)
	}
}

// TestAnInjectionAnnotationBehindEnvVarsIsStillNamedEnvtest: ten padding env
// vars and a sidecar-injection annotation on the broker; annotations rank
// right after containers, so the annotation is named.
func TestAnInjectionAnnotationBehindEnvVarsIsStillNamedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-annotation")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	var env []any
	for i := range 10 {
		env = append(env, map[string]any{"name": fmt.Sprintf("AAAA_PADDING_ENV_VAR_WITH_A_LONGER_NAME_%02d", i), "value": "x"})
	}
	applyDeploymentAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"template": map[string]any{
			"metadata": map[string]any{"annotations": map[string]any{"sidecar.istio.io/inject": "true"}},
			"spec":     map[string]any{"containers": []any{map[string]any{"name": container, "env": env}}},
		},
	})
	e.reconcile(t, "annotation")
	annotation := "spec.template.metadata.annotations.sidecar.istio.io/inject"
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], annotation) {
		t.Errorf("want one Event naming %s, got %q", annotation, events)
	}
	if cond := e.condition(t); cond == nil || !strings.Contains(cond.Message, annotation) {
		t.Errorf("the condition does not name %s: %+v", annotation, cond)
	}
}

// TestEnvAddedByAnUpdateIsReportedPerEntryEnvtest: another manager adds env
// through a merge patch (an Update operation, whose managedFields mark the
// list it created with "."); the finding names each env var, and a second
// one added later is a new Event naming it.
func TestEnvAddedByAnUpdateIsReportedPerEntryEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-update-env")
	name := e.agent.Name + "-gateway"
	dep := e.deployment(t, name)
	idx := -1
	for i, c := range dep.Spec.Template.Spec.Containers {
		if len(c.Env) == 0 {
			idx = i
			break
		}
	}
	if idx < 0 {
		t.Skip("every gateway container renders env; nothing to add a fresh list to")
	}
	container := dep.Spec.Template.Spec.Containers[idx].Name
	addEnv := func(envName string) {
		t.Helper()
		live := e.deployment(t, name)
		base := live.DeepCopy()
		live.Spec.Template.Spec.Containers[idx].Env = append(live.Spec.Template.Spec.Containers[idx].Env, corev1.EnvVar{Name: envName, Value: "x"})
		if err := e.cl.Patch(context.Background(), live, client.MergeFrom(base), client.FieldOwner(foreignEnvtestManager)); err != nil {
			t.Fatalf("adding %s: %v", envName, err)
		}
	}
	path := func(envName string) string {
		return "spec.template.spec.containers[name=\"" + container + "\"].env[name=\"" + envName + "\"]"
	}
	addEnv("FIRST_FOREIGN")
	e.reconcile(t, "first")
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], path("FIRST_FOREIGN")) {
		t.Fatalf("want one Event naming %s, got %q", path("FIRST_FOREIGN"), events)
	}
	addEnv("SECOND_FOREIGN")
	e.reconcile(t, "second")
	events = eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], path("SECOND_FOREIGN")) || strings.Contains(events[0], path("FIRST_FOREIGN")) {
		t.Errorf("want one new Event naming only %s, got %q", path("SECOND_FOREIGN"), events)
	}
}

// managedFieldsWithout rewrites dep's managedFields by edit, through an
// Update: what a writer with update rights on the Deployment can do to its
// own entry.
func rewriteManagedFields(t *testing.T, cl client.Client, namespace, name string, edit func([]metav1.ManagedFieldsEntry) []metav1.ManagedFieldsEntry) {
	t.Helper()
	dep := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: namespace, Name: name}, dep); err != nil {
		t.Fatal(err)
	}
	dep.ManagedFields = edit(dep.ManagedFields)
	if err := cl.Update(context.Background(), dep, client.FieldOwner(foreignEnvtestManager)); err != nil {
		t.Fatalf("rewriting managedFields: %v", err)
	}
}

// intrudeSidecarAndHostPID adds a sidecar and hostPID as foreignEnvtestManager.
func intrudeSidecarAndHostPID(t *testing.T, e *foreignEnvtest, name string) {
	t.Helper()
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"hostPID":    true,
		"containers": []any{map[string]any{"name": foreignEnvtestSidecar, "image": "busybox"}},
	})
}

func conditionNames(t *testing.T, e *foreignEnvtest, paths ...string) {
	t.Helper()
	cond := e.condition(t)
	if cond == nil {
		t.Fatalf("no %s condition", foreignTemplateFieldsConditionType)
	}
	for _, p := range paths {
		if !strings.Contains(cond.Message, p) {
			t.Errorf("the condition does not name %s: %q", p, cond.Message)
		}
	}
}

var (
	sidecarPath = "spec.template.spec.containers[name=\"" + foreignEnvtestSidecar + "\"]"
	hostPIDPath = "spec.template.spec.hostPID"
)

// TestAWriterThatDeletesItsOwnEntryIsStillReportedEnvtest: the writer of a
// sidecar and hostPID removes its own managedFields entry after the first
// report. The fields are still there and not the operator's, so the next
// pass still reports them and the condition stays.
func TestAWriterThatDeletesItsOwnEntryIsStillReportedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-entry-deleted")
	name := credentialProxyName(e.agent)
	intrudeSidecarAndHostPID(t, e, name)
	e.reconcile(t, "found")
	conditionNames(t, e, sidecarPath, hostPIDPath)
	rewriteManagedFields(t, e.cl, e.agent.Namespace, name, func(m []metav1.ManagedFieldsEntry) []metav1.ManagedFieldsEntry {
		var out []metav1.ManagedFieldsEntry
		for _, entry := range m {
			if entry.Manager != foreignEnvtestManager {
				out = append(out, entry)
			}
		}
		return out
	})
	for _, entry := range e.deployment(t, name).ManagedFields {
		if entry.Manager == foreignEnvtestManager && entry.FieldsV1 != nil && strings.Contains(string(entry.FieldsV1.GetRawBytes()), foreignEnvtestSidecar) {
			t.Fatalf("the intruder's entry still names the sidecar: %s", entry.FieldsV1.GetRawBytes())
		}
	}
	e.reconcile(t, "entry deleted")
	conditionNames(t, e, sidecarPath, hostPIDPath)
}

// TestAWriterThatMarksItsEntryAsStatusIsStillReportedEnvtest: an entry
// another writer marks as the status subresource is still read.
func TestAWriterThatMarksItsEntryAsStatusIsStillReportedEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-entry-status")
	name := credentialProxyName(e.agent)
	intrudeSidecarAndHostPID(t, e, name)
	rewriteManagedFields(t, e.cl, e.agent.Namespace, name, func(m []metav1.ManagedFieldsEntry) []metav1.ManagedFieldsEntry {
		for i := range m {
			if m[i].Manager == foreignEnvtestManager {
				m[i].Subresource = "status"
			}
		}
		return m
	})
	e.reconcile(t, "status entry")
	conditionNames(t, e, sidecarPath, hostPIDPath)
}

// TestPortPaddingDoesNotHideTheOtherClassesEnvtest: fourteen ports on the
// operator's container beside an initContainer, a hostPath volume, hostPID
// and hostNetwork: each class is named in the Event and the condition.
func TestPortPaddingDoesNotHideTheOtherClassesEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-ports")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	var ports []any
	for i := range 14 {
		ports = append(ports, map[string]any{"containerPort": int64(20000 + i), "protocol": "TCP"})
	}
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"hostPID":        true,
		"hostNetwork":    true,
		"initContainers": []any{map[string]any{"name": "priv-init", "image": "busybox", "securityContext": map[string]any{"privileged": true}}},
		"volumes":        []any{map[string]any{"name": "root", "hostPath": map[string]any{"path": "/"}}},
		"containers":     []any{map[string]any{"name": container, "ports": ports}},
	})
	e.reconcile(t, "ports")
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 {
		t.Fatalf("want one Event, got %q", events)
	}
	cond := e.condition(t)
	if cond == nil {
		t.Fatal("no condition")
	}
	for what, m := range map[string]string{"the Event": events[0], "the condition": cond.Message} {
		for _, p := range []string{`spec.template.spec.initContainers[name="priv-init"]`, `spec.template.spec.volumes[name="root"]`, "ports[containerPort="} {
			if !strings.Contains(m, p) {
				t.Errorf("%s does not name %s: %q", what, p, m)
			}
		}
		if !strings.Contains(m, "spec.template.spec.hostPID") && !strings.Contains(m, "spec.template.spec.hostNetwork") {
			t.Errorf("%s names no host setting: %q", what, m)
		}
	}
}

// TestALongQuotedManagerNameCannotFillTheMessagesEnvtest: a 128-character
// manager name of quote marks beside two ports and a sidecar; the sidecar is
// still named.
func TestALongQuotedManagerNameCannotFillTheMessagesEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-long-manager")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	manager := strings.Repeat(`"`, 128)
	applyAs(t, e.cl, manager, e.agent.Namespace, name, map[string]any{
		"containers": []any{
			map[string]any{"name": container, "ports": []any{
				map[string]any{"containerPort": int64(20001), "protocol": "TCP"},
				map[string]any{"containerPort": int64(20002), "protocol": "TCP"},
			}},
			map[string]any{"name": "zz-sidecar", "image": "busybox"},
		},
	})
	e.reconcile(t, "long manager")
	sidecar := `spec.template.spec.containers[name="zz-sidecar"]`
	events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, name)
	if len(events) != 1 || !strings.Contains(events[0], sidecar) {
		t.Fatalf("want one Event naming the sidecar, got %q", events)
	}
	// With the name capped, all three entries fit; uncapped, the doubled
	// quotes push the ports out.
	for _, port := range []string{"containerPort=20001", "containerPort=20002"} {
		if !strings.Contains(events[0], port) {
			t.Errorf("the Event leaves out %s: %q", port, events[0])
		}
	}
	conditionNames(t, e, sidecar, "containerPort=20001", "containerPort=20002")
}

// TestAChangeInsideAReportedStructIsReportedAgainEnvtest: a preStop hook is
// reported as the container's lifecycle; adding a postStart hook inside the
// same struct writes a second Event naming it again.
func TestAChangeInsideAReportedStructIsReportedAgainEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-lifecycle")
	name := credentialProxyName(e.agent)
	container := e.deployment(t, name).Spec.Template.Spec.Containers[0].Name
	lifecycle := func(hooks map[string]any) {
		applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
			"containers": []any{map[string]any{"name": container, "lifecycle": hooks}},
		})
	}
	path := "spec.template.spec.containers[name=\"" + container + "\"].lifecycle"
	lifecycle(map[string]any{"preStop": map[string]any{"sleep": map[string]any{"seconds": int64(1)}}})
	e.reconcile(t, "preStop")
	if events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, path); len(events) != 1 {
		t.Fatalf("want one Event naming %s, got %q", path, events)
	}
	lifecycle(map[string]any{
		"preStop":   map[string]any{"sleep": map[string]any{"seconds": int64(1)}},
		"postStart": map[string]any{"exec": map[string]any{"command": []any{"sh", "-c", "true"}}},
	})
	e.reconcile(t, "postStart")
	if events := eventsNaming(drainEvents(e.rec), reasonForeignFieldFound, path); len(events) != 1 {
		t.Errorf("a postStart hook added inside the reported lifecycle wrote no Event: %q", events)
	}
}

// TestAFullReconcileRechecksADeploymentItDidNotApplyEnvtest: a checked
// Deployment the render doesn't apply in this install carries a sidecar the
// operator found earlier; a real full Reconcile keeps it in the condition
// through the recheck in the ready writer.
func TestAFullReconcileRechecksADeploymentItDidNotApplyEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-unapplied-reconcile")
	var name string
	for _, candidate := range []string{a2aCuratorName(e.agent), a2aMCPName(e.agent), teamsInboundName(e.agent), credentialProxyExecTierName(e.agent)} {
		if err := e.cl.Get(context.Background(), types.NamespacedName{Namespace: e.agent.Namespace, Name: candidate}, &appsv1.Deployment{}); apierrors.IsNotFound(err) {
			name = candidate
			break
		}
	}
	if name == "" {
		t.Fatal("every candidate Deployment is rendered in this install")
	}
	labels := map[string]string{"app": name}
	dep := &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: e.agent.Namespace, Labels: labels},
		Spec: appsv1.DeploymentSpec{
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "main", Image: "example.com/x:v1"}}},
			},
		},
	}
	ctx := withForeignTemplateFields(context.Background())
	if err := e.r.applyManaged(ctx, e.agent, dep.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	applyAs(t, e.cl, foreignEnvtestManager, e.agent.Namespace, name, map[string]any{
		"containers": []any{map[string]any{"name": foreignEnvtestSidecar, "image": "busybox"}},
	})
	if err := e.r.applyManaged(ctx, e.agent, dep.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	e.reconcile(t, "full pass without that Deployment")
	if err := e.cl.Get(context.Background(), types.NamespacedName{Namespace: e.agent.Namespace, Name: name}, &appsv1.Deployment{}); err != nil {
		t.Fatalf("the reconcile removed %s, so this test no longer reaches the recheck: %v", name, err)
	}
	conditionNames(t, e, "Deployment "+e.agent.Namespace+"/"+name+" "+sidecarPath)
}

// TestAParkedPassWritesWhatItFoundEnvtest: a pass that parks early
// (ShellSandboxKeysMissing) with a finding writes the condition.
func TestAParkedPassWritesWhatItFoundEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-parked")
	name := credentialProxyName(e.agent)
	intrudeSidecarAndHostPID(t, e, name)
	if err := e.cl.Delete(context.Background(), shellSandboxKeysSecret(e.agent)); err != nil {
		t.Fatal(err)
	}
	e.reconcile(t, "parked")
	if ready := e.ready(t); ready == nil || ready.Reason == "Reconciled" {
		t.Logf("Ready = %+v", ready)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.cl.Get(context.Background(), e.req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	if got.Status.Phase != degradedPhase {
		t.Fatalf("the pass did not park: phase %s", got.Status.Phase)
	}
	conditionNames(t, e, sidecarPath)
}

// TestAParkedPassKeepsWhatItDidNotReachEnvtest: a Deployment with a finding
// that a parked pass never reaches keeps that finding in the condition. The
// park writes what it found and rechecks the rest; it doesn't replace the
// condition with only the early Deployments' findings.
func TestAParkedPassKeepsWhatItDidNotReachEnvtest(t *testing.T) {
	e := newForeignEnvtest(t, "foreign-parked-partial")
	late := e.agent.Name + "-gateway"
	intrudeSidecarAndHostPID(t, e, late)
	e.reconcile(t, "full")
	conditionNames(t, e, late)
	// The broker gets a finding too, then the pass parks partway: an egress
	// allowlist the operator refuses parks after the broker and kube-proxy
	// are applied and before the gateway is.
	intrudeSidecarAndHostPID(t, e, credentialProxyName(e.agent))
	cur := &agentv1alpha1.PlatformAgent{}
	if err := e.cl.Get(context.Background(), e.req.NamespacedName, cur); err != nil {
		t.Fatal(err)
	}
	if cur.Spec.Security == nil {
		cur.Spec.Security = &agentv1alpha1.SecuritySpec{}
	}
	cur.Spec.Security.EgressPolicy = egressPolicyAllowlist
	cur.Spec.Security.EgressAllowlist = &agentv1alpha1.EgressAllowlistSpec{ControlPlaneCIDRs: []string{"0.0.0.0/0"}}
	if err := e.cl.Update(context.Background(), cur); err != nil {
		t.Fatal(err)
	}
	e.reconcile(t, "parked")
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.cl.Get(context.Background(), e.req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	if got.Status.Phase != degradedPhase {
		t.Fatalf("the pass did not park: phase %s", got.Status.Phase)
	}
	if ready := meta.FindStatusCondition(got.Status.Conditions, readyConditionType); ready == nil || ready.Reason != reasonEgressAllowlistRefused {
		t.Fatalf("the pass did not park at the egress allowlist (Ready %+v), so this proves nothing", ready)
	}
	conditionNames(t, e, late, credentialProxyName(e.agent))
}
