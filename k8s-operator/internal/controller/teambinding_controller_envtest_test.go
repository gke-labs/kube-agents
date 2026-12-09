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
	"testing"
	"time"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/metrics"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// teamBindingWatchWait is a far backstop for a watch that never fires: a
	// pass takes well under a second here, and no assertion reads the time.
	teamBindingWatchWait = 60 * time.Second
	teamBindingWatchPoll = 100 * time.Millisecond
)

// teamBindingReconcileTotal is controller-runtime's count of the passes of
// the TeamBinding controller that ended.
func teamBindingReconcileTotal(t *testing.T) float64 {
	t.Helper()
	families, err := metrics.Registry.Gather()
	if err != nil {
		t.Fatalf("gathering controller-runtime metrics: %v", err)
	}
	total := 0.0
	for _, family := range families {
		if family.GetName() != reconcileTotalMetric {
			continue
		}
		for _, m := range family.GetMetric() {
			if metricHasLabel(m, reconcileTotalControllerLabel, teamBindingControllerName) {
				total += m.GetCounter().GetValue()
			}
		}
	}
	return total
}

// The PlatformAgent controller and this controller both write the status of a
// PlatformAgent, each with a full Status().Update. Against an API server,
// with the real PlatformAgent reconciler: a pass of either keeps the
// condition of the other (Ready, TeamBindings), also across a spec edit; the
// condition goes only when this controller removes it; and a status write
// from a copy that is older than the other's write is a conflict, so neither
// can put back or drop the other's condition from an old read.
func TestThePlatformAgentReconcilerKeepsTheTeamBindingsConditionEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	const ns = "teambinding-two-writers"
	mustCreate(ctx, t, cl, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, cl, agent)
	// Without the sandbox keypair the PlatformAgent pass parks before it
	// writes Ready (see TestObservedGenerationFollowsMetadataGenerationEnvtest).
	mustCreate(ctx, t, cl, shellSandboxKeysSecret(agent))

	agents := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	bindings := &TeamBindingReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	agentPass := func(step string) {
		t.Helper()
		if _, err := agents.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err != nil {
			t.Fatalf("the PlatformAgent pass (%s): %v", step, err)
		}
	}
	bindingPass := func(step string) {
		t.Helper()
		if _, err := bindings.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKey{Namespace: ns}}); err != nil {
			t.Fatalf("the TeamBinding pass (%s): %v", step, err)
		}
	}
	fetch := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		return got
	}
	want := func(step string, ready, teamBindings bool) *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := fetch()
		if has := meta.FindStatusCondition(got.Status.Conditions, readyConditionType) != nil; has != ready {
			t.Fatalf("%s: has Ready = %v, want %v", step, has, ready)
		}
		if has := meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType) != nil; has != teamBindings {
			t.Fatalf("%s: has TeamBindings = %v, want %v", step, has, teamBindings)
		}
		return got
	}

	// The first pass adds the finalizer and returns; the second writes Ready.
	agentPass("finalizer")
	agentPass("first full pass")
	want("after the first PlatformAgent pass", true, false)

	binding := teamBindingWith(ns, "team-b", []agentv1alpha1.TeamBindingNamespace{ns})
	mustCreate(ctx, t, cl, binding)
	bindingPass("a refused binding")
	beforeAgentPass := want("this controller's write keeps Ready", true, true)

	agentPass("with the TeamBindings condition there")
	want("a PlatformAgent pass keeps TeamBindings", true, true)

	// A status write from the copy of before that pass is a conflict when the
	// pass wrote, and a no-op of the same content when it did not: in neither
	// case does an old read replace what the other controller wrote since.
	if afterAgentPass := fetch(); afterAgentPass.ResourceVersion != beforeAgentPass.ResourceVersion {
		if err := cl.Status().Update(ctx, beforeAgentPass); !apierrors.IsConflict(err) {
			t.Fatalf("a status write from an older copy: %v, want a conflict", err)
		}
	}

	// A spec edit: the PlatformAgent controller writes the status of the new
	// generation, and the condition is still there.
	edited := fetch()
	edited.Spec.Deployment = &agentv1alpha1.DeploymentSpec{PodAnnotations: map[string]string{envtestSpecEditAnnotation: "1"}}
	if err := cl.Update(ctx, edited); err != nil {
		t.Fatal(err)
	}
	agentPass("after a spec edit")
	if got := want("a PlatformAgent pass of a new generation keeps TeamBindings", true, true); got.Status.ObservedGeneration != got.Generation {
		t.Fatalf("status.observedGeneration = %d, want %d: the PlatformAgent pass did not write the status", got.Status.ObservedGeneration, got.Generation)
	}
	stale := fetch()
	bindingPass("after the spec edit")
	got := want("this controller's write of the new generation keeps Ready", true, true)
	if cond := meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType); cond.ObservedGeneration != got.Generation {
		t.Fatalf("TeamBindings observedGeneration = %d, want %d", cond.ObservedGeneration, got.Generation)
	}
	// This controller wrote since `stale` was read, so a full status write
	// from that copy, the form of each PlatformAgent status write, conflicts.
	if err := cl.Status().Update(ctx, stale); !apierrors.IsConflict(err) {
		t.Fatalf("a status write from the copy of before this controller's write: %v, want a conflict", err)
	}

	// The condition goes when this controller removes it, and a PlatformAgent
	// pass does not bring it back.
	if err := cl.Delete(ctx, binding); err != nil {
		t.Fatal(err)
	}
	bindingPass("the binding is deleted")
	want("this controller removed the condition", true, false)
	agentPass("after the removal")
	want("a PlatformAgent pass does not bring TeamBindings back", true, false)
}

// The controller runs on its two watches against an API server: a
// PlatformAgent made after a refused binding gets the condition (the agent
// watch), and a binding that is corrected, made wrong again and deleted moves
// the condition each time (the binding watch). The API server takes the
// refused binding: no rule of the CRD can name the install's namespace.
func TestTheTeamBindingControllerFollowsBindingsAndAgentsEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	logf.SetLogger(logr.Discard())
	mgr, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsserver.Options{BindAddress: metricsDisabledBindAddress},
		HealthProbeBindAddress: metricsDisabledBindAddress,
		Controller:             config.Controller{SkipNameValidation: ptr.To(true)},
	})
	if err != nil {
		t.Fatalf("building the manager: %v", err)
	}
	if err := (&TeamBindingReconciler{Client: mgr.GetClient(), Scheme: scheme}).SetupWithManager(mgr); err != nil {
		t.Fatalf("SetupWithManager: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	managerDone := make(chan error, 1)
	go func() { managerDone <- mgr.Start(ctx) }()
	t.Cleanup(func() {
		cancel()
		if err := <-managerDone; err != nil {
			t.Errorf("manager stopped with: %v", err)
		}
	})
	if !mgr.GetCache().WaitForCacheSync(ctx) {
		t.Fatal("the manager's caches did not sync")
	}
	direct, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}

	const ns = "teambinding-watch"
	mustCreate(ctx, t, direct, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	passes := teamBindingReconcileTotal(t)
	binding := teamBindingWith(ns, "team-b", []agentv1alpha1.TeamBindingNamespace{"payments", ns})
	mustCreate(ctx, t, direct, binding)
	// The pass for the binding ends before the agent is made, so that only
	// the agent watch can give the agent its condition.
	for deadline := time.Now().Add(teamBindingWatchWait); teamBindingReconcileTotal(t) == passes; time.Sleep(teamBindingWatchPoll) {
		if time.Now().After(deadline) {
			t.Fatal("the binding gave no pass of the controller")
		}
	}
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, direct, agent)

	// waitForCondition waits until the agent has the condition (want) or has
	// it no longer.
	waitForCondition := func(step string, want bool) {
		t.Helper()
		var cond *metav1.Condition
		for deadline := time.Now().Add(teamBindingWatchWait); time.Now().Before(deadline); time.Sleep(teamBindingWatchPoll) {
			var got agentv1alpha1.PlatformAgent
			if err := direct.Get(ctx, client.ObjectKeyFromObject(agent), &got); err != nil {
				t.Fatal(err)
			}
			cond = meta.FindStatusCondition(got.Status.Conditions, teamBindingsConditionType)
			if (cond != nil) == want {
				if want && (cond.Status != metav1.ConditionFalse || cond.Reason != teamBindingsReasonRefused) {
					t.Fatalf("%s: condition = %+v, want False with the reason BindingsRefused", step, cond)
				}
				return
			}
		}
		t.Fatalf("%s: the TeamBindings condition is %+v, want present = %v", step, cond, want)
	}
	setNamespaces := func(namespaces ...agentv1alpha1.TeamBindingNamespace) {
		t.Helper()
		var stored agentv1alpha1.TeamBinding
		if err := direct.Get(ctx, client.ObjectKeyFromObject(binding), &stored); err != nil {
			t.Fatal(err)
		}
		stored.Spec.Clusters[0].Namespaces = namespaces
		if err := direct.Update(ctx, &stored); err != nil {
			t.Fatal(err)
		}
	}

	waitForCondition("an agent made after a refused binding", true)
	setNamespaces("payments")
	waitForCondition("the binding no longer lists the install's namespace", false)
	setNamespaces("payments", ns)
	waitForCondition("the binding lists the install's namespace again", true)
	if err := direct.Delete(ctx, binding); err != nil {
		t.Fatal(err)
	}
	waitForCondition("the refused binding is deleted", false)

	// The controller wrote nothing to a binding: a binding made now and read
	// back after a pass still has its first version and no status key.
	kept := teamBindingWith(ns, "team-c", []agentv1alpha1.TeamBindingNamespace{ns})
	mustCreate(ctx, t, direct, kept)
	created := kept.ResourceVersion
	waitForCondition("a second refused binding", true)
	var stored agentv1alpha1.TeamBinding
	if err := direct.Get(ctx, client.ObjectKeyFromObject(kept), &stored); err != nil {
		t.Fatal(err)
	}
	if stored.ResourceVersion != created {
		t.Errorf("the binding moved from version %s to %s: something wrote to it", created, stored.ResourceVersion)
	}
}
