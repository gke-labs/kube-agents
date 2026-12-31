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

// The gateway's switch from a scaled-out rolling update back to one replica
// on Recreate, against a real API server (#9399). The Deployment controller
// never rolls out a write that sets Recreate and changes the replica count
// while a rolling update has two ReplicaSets active, so the operator writes
// the count alone first and the switch once the controller has observed it.
//
// envtest runs no Deployment controller, so these tests read the writes the
// operator sends, through a client that records the gateway Deployment before
// and after each one, and report the controller's observedGeneration by hand.

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// gwRecreateTestAnnotation stands for the pod template the scaled-out gateway
// ran (the election's env): the switch's template drops it.
const gwRecreateTestAnnotation = "test.kubeagents.x-k8s.io/scaled-out"

// gatewayWrite is one write that reached the gateway Deployment: the object
// before it and after it.
type gatewayWrite struct {
	before, after appsv1.Deployment
}

// gatewayWriteRecorder records every write to one Deployment.
type gatewayWriteRecorder struct {
	client.Client
	key    types.NamespacedName
	writes []gatewayWrite
}

func (c *gatewayWriteRecorder) record(ctx context.Context, obj client.Object, write func() error) error {
	dep, ok := obj.(*appsv1.Deployment)
	if !ok || dep.Name != c.key.Name || dep.Namespace != c.key.Namespace {
		return write()
	}
	var before appsv1.Deployment
	_ = c.Client.Get(ctx, c.key, &before)
	if err := write(); err != nil {
		return err
	}
	var after appsv1.Deployment
	if err := c.Client.Get(ctx, c.key, &after); err != nil {
		return err
	}
	c.writes = append(c.writes, gatewayWrite{before: before, after: after})
	return nil
}

func (c *gatewayWriteRecorder) Patch(ctx context.Context, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
	return c.record(ctx, obj, func() error { return c.Client.Patch(ctx, obj, patch, opts...) })
}

func (c *gatewayWriteRecorder) Update(ctx context.Context, obj client.Object, opts ...client.UpdateOption) error {
	return c.record(ctx, obj, func() error { return c.Client.Update(ctx, obj, opts...) })
}

func (c *gatewayWriteRecorder) Create(ctx context.Context, obj client.Object, opts ...client.CreateOption) error {
	return c.record(ctx, obj, func() error { return c.Client.Create(ctx, obj, opts...) })
}

// take returns the writes recorded since the last take.
func (c *gatewayWriteRecorder) take() []gatewayWrite {
	w := c.writes
	c.writes = nil
	return w
}

// assertNoStallingWrite fails on any write that switched the gateway to
// Recreate and changed its replica count together: the write the Deployment
// controller never rolls out with a rolling update in flight.
func assertNoStallingWrite(t *testing.T, step string, writes []gatewayWrite) {
	t.Helper()
	for i, w := range writes {
		switched := w.before.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType && w.after.Spec.Strategy.Type == appsv1.RecreateDeploymentStrategyType
		scaled := ptr.Deref(w.before.Spec.Replicas, 1) != ptr.Deref(w.after.Spec.Replicas, 1)
		if switched && scaled {
			t.Errorf("%s: write %d switched the gateway to Recreate and changed replicas %d → %d together",
				step, i, ptr.Deref(w.before.Spec.Replicas, 1), ptr.Deref(w.after.Spec.Replicas, 1))
		}
	}
}

// recreateRig is a gatewayRig whose reconciler writes through a recorder.
func newRecreateRig(t *testing.T, namespace string) (*gatewayRig, *gatewayWriteRecorder) {
	t.Helper()
	g := newGatewayRig(t, namespace, nil)
	g.settle()
	rec := &gatewayWriteRecorder{Client: g.cl, key: g.gatewayKey()}
	g.r = &PlatformAgentReconciler{Client: rec, APIReader: g.cl, Scheme: g.r.Scheme}
	return g, rec
}

// scaleOutLikeAnElectedPass applies the gateway as a pass that saw an
// elected gateway renders it: the CR's two replicas on a rolling update, with
// a template the switch back changes. Then the Deployment controller is
// reported as having observed it.
func (g *gatewayRig) scaleOutLikeAnElectedPass() {
	g.t.Helper()
	dep := buildA2AGatewayDeployment(g.agent)
	if err := ctrl.SetControllerReference(g.agent, dep, g.r.Scheme); err != nil {
		g.t.Fatal(err)
	}
	scaleOutA2AGateway(dep, g.agent, "elected:image")
	if dep.Spec.Template.Annotations == nil {
		dep.Spec.Template.Annotations = map[string]string{}
	}
	dep.Spec.Template.Annotations[gwRecreateTestAnnotation] = "true"
	if err := g.r.stampSecretEnvHash(g.ctx, g.agent, dep, &dep.Spec.Template); err != nil {
		g.t.Fatal(err)
	}
	if err := g.r.applyManaged(g.ctx, g.agent, dep); err != nil {
		g.t.Fatalf("scaling the gateway out: %v", err)
	}
	g.reportObserved()
}

// reportObserved writes the observedGeneration the Deployment controller
// would once it has synced the current spec.
func (g *gatewayRig) reportObserved() {
	g.t.Helper()
	dep := g.gateway()
	dep.Status.ObservedGeneration = dep.Generation
	if err := g.cl.Status().Update(g.ctx, dep); err != nil {
		g.t.Fatalf("reporting observedGeneration: %v", err)
	}
}

// replicasManagers lists the field managers, with their operation, that own
// the gateway Deployment's spec.replicas.
func (g *gatewayRig) replicasManagers() []string {
	g.t.Helper()
	var owners []string
	for _, mf := range g.gateway().ManagedFields {
		if mf.FieldsV1 == nil {
			continue
		}
		var fields map[string]any
		if err := json.Unmarshal(mf.FieldsV1.GetRawBytes(), &fields); err != nil {
			g.t.Fatal(err)
		}
		if spec, ok := fields["f:spec"].(map[string]any); ok {
			if _, ok := spec["f:replicas"]; ok {
				owners = append(owners, mf.Manager+"/"+string(mf.Operation))
			}
		}
	}
	return owners
}

// TestTheGatewayScalesBeforeItSwitchesToRecreateEnvtest: a gateway scaled out
// on a rolling update, then rendered at one replica on Recreate (an image
// outside the release, no election yet). The first pass writes the count
// alone; passes before the Deployment controller has observed it write
// nothing, across an operator restart too; the next pass switches the
// strategy and template with the count unchanged. The result is the render:
// a further pass writes nothing, and the operator's apply owns the count.
func TestTheGatewayScalesBeforeItSwitchesToRecreateEnvtest(t *testing.T) {
	g, rec := newRecreateRig(t, "gw-recreate")
	if got := g.gateway().Spec.Strategy.Type; got != appsv1.RecreateDeploymentStrategyType {
		t.Fatalf("a gateway with no election renders %s, want Recreate", got)
	}
	g.scaleOutLikeAnElectedPass()
	rec.take()
	if dep := g.gateway(); ptr.Deref(dep.Spec.Replicas, 0) != 2 || dep.Spec.Strategy.Type != appsv1.RollingUpdateDeploymentStrategyType {
		t.Fatalf("set-up: %d replicas on %s, want 2 on RollingUpdate", ptr.Deref(dep.Spec.Replicas, 0), dep.Spec.Strategy.Type)
	}

	// The count alone.
	res := g.pass()
	writes := rec.take()
	assertNoStallingWrite(t, "first pass", writes)
	if len(writes) != 1 {
		t.Fatalf("first pass: %d writes to the gateway Deployment, want the replica count alone", len(writes))
	}
	after := writes[0].after
	if ptr.Deref(after.Spec.Replicas, 0) != 1 || after.Spec.Strategy.Type != appsv1.RollingUpdateDeploymentStrategyType || after.Spec.Template.Annotations[gwRecreateTestAnnotation] != "true" {
		t.Errorf("first pass wrote %d replicas on %s with the scaled-out template=%v, want 1 replica, the strategy and template unchanged",
			ptr.Deref(after.Spec.Replicas, 0), after.Spec.Strategy.Type, after.Spec.Template.Annotations[gwRecreateTestAnnotation] == "true")
	}
	if res.RequeueAfter <= 0 || res.RequeueAfter > a2aGatewayScaleSettleRecheck {
		t.Errorf("first pass requeues after %s, want at most %s for the switch", res.RequeueAfter, a2aGatewayScaleSettleRecheck)
	}

	// Not yet observed: nothing, and the same after a restart.
	g.pass()
	if writes := rec.take(); len(writes) != 0 {
		t.Errorf("a pass before the controller observed the scale wrote the gateway Deployment %d times, want none", len(writes))
	}
	g.r = &PlatformAgentReconciler{Client: rec, APIReader: g.cl, Scheme: g.r.Scheme}
	g.pass()
	if writes := rec.take(); len(writes) != 0 {
		t.Errorf("after a restart, a pass before the controller observed the scale wrote the gateway Deployment %d times, want none", len(writes))
	}

	// Observed: the switch, with the count unchanged.
	g.reportObserved()
	g.pass()
	writes = rec.take()
	assertNoStallingWrite(t, "switch pass", writes)
	if len(writes) == 0 {
		t.Fatal("once the scale was observed, the pass didn't switch the gateway")
	}
	dep := g.gateway()
	if dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType || dep.Spec.Strategy.RollingUpdate != nil || ptr.Deref(dep.Spec.Replicas, 0) != 1 {
		t.Errorf("after the switch: %d replicas on %s (rollingUpdate %v), want 1 on Recreate with no rollingUpdate",
			ptr.Deref(dep.Spec.Replicas, 0), dep.Spec.Strategy.Type, dep.Spec.Strategy.RollingUpdate)
	}
	if _, ok := dep.Spec.Template.Annotations[gwRecreateTestAnnotation]; ok {
		t.Error("after the switch the gateway still runs the scaled-out template")
	}

	// The render, settled: a further pass leaves the object as it is.
	g.reportObserved()
	generation := g.gateway().Generation
	g.pass()
	rec.take()
	if got := g.gateway().Generation; got != generation {
		t.Errorf("a pass after the switch moved the gateway Deployment from generation %d to %d; the switch left it short of the render", generation, got)
	}
	// The scale's merge patch and the apply set the same value, so both of
	// the operator's entries hold the count; the apply must be one of them,
	// and nothing else may, so the next apply that changes it conflicts with
	// no one.
	owners := g.replicasManagers()
	applied := false
	for _, owner := range owners {
		if !strings.HasPrefix(owner, fieldOwner+"/") {
			t.Errorf("spec.replicas is owned by %s after the switch, a manager other than the operator", owner)
		}
		applied = applied || owner == fieldOwner+"/Apply"
	}
	if !applied {
		t.Errorf("spec.replicas owners %v after the switch don't include the operator's apply", owners)
	}
}

// TestAGatewayAlreadyAtTheCountSwitchesInOneWriteEnvtest: a rolling update
// already at one replica, observed (an earlier pass's scale, or one written
// before a restart), switches to Recreate in one write with no scale. And a
// gateway already on Recreate takes its render in one write, so a pass never
// adds a write where the Deployment controller rolls one out.
func TestAGatewayAlreadyAtTheCountSwitchesInOneWriteEnvtest(t *testing.T) {
	g, rec := newRecreateRig(t, "gw-recreate-one")
	g.scaleOutLikeAnElectedPass()
	scale := client.RawPatch(types.MergePatchType, []byte(`{"spec":{"replicas":1}}`))
	if err := g.cl.Patch(g.ctx, g.gateway(), scale, client.FieldOwner(fieldOwner)); err != nil {
		t.Fatal(err)
	}
	g.reportObserved()
	rec.take()

	g.pass()
	writes := rec.take()
	assertNoStallingWrite(t, "one-replica rolling update", writes)
	for i, w := range writes {
		if ptr.Deref(w.before.Spec.Replicas, 1) != ptr.Deref(w.after.Spec.Replicas, 1) {
			t.Errorf("write %d changed replicas %d → %d; the count was already the render's", i, ptr.Deref(w.before.Spec.Replicas, 1), ptr.Deref(w.after.Spec.Replicas, 1))
		}
	}
	if dep := g.gateway(); dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType {
		t.Fatalf("a one-replica rolling update, observed, wasn't switched in one pass: %s", dep.Spec.Strategy.Type)
	}

	// On Recreate already: a pass takes the render in one write, whether or
	// not the controller has caught up.
	stale := buildA2AGatewayDeployment(g.agent)
	if err := ctrl.SetControllerReference(g.agent, stale, g.r.Scheme); err != nil {
		t.Fatal(err)
	}
	stale.Spec.Template.Annotations = map[string]string{gwRecreateTestAnnotation: "true"}
	if err := g.r.stampSecretEnvHash(g.ctx, g.agent, stale, &stale.Spec.Template); err != nil {
		t.Fatal(err)
	}
	if err := g.r.applyManaged(g.ctx, g.agent, stale); err != nil {
		t.Fatal(err)
	}
	rec.take()
	g.pass()
	writes = rec.take()
	if len(writes) == 0 {
		t.Fatal("a gateway on Recreate with a changed template wasn't written; it waited on a scale it doesn't need")
	}
	if _, ok := g.gateway().Spec.Template.Annotations[gwRecreateTestAnnotation]; ok {
		t.Error("a gateway already on Recreate kept its stale template")
	}
}
