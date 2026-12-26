/*
Copyright 2026 Google LLC.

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
	"strings"
	"testing"
	"time"

	"github.com/go-logr/logr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func singleEnvtestAgent(ns, name string) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster}},
	}
}

func singleCondition(t *testing.T, c client.Client, key client.ObjectKey) *metav1.Condition {
	t.Helper()
	got := &agentv1alpha1.PlatformAgent{}
	if err := c.Get(context.Background(), key, got); err != nil {
		t.Fatalf("reading %s back: %v", key, err)
	}
	return meta.FindStatusCondition(got.Status.Conditions, singlePlatformAgentConditionType)
}

// Two PlatformAgents in two namespaces each name the other and the same
// oldest. The oldest renders its workloads; the newer one is parked in the
// cluster (AnotherPlatformAgentInCluster) and renders none, yet still sets
// the condition. An agent that starts deleting no longer counts.
func TestTwoPlatformAgentsNameEachOtherAndTheNewerIsParkedEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	a, b := singleEnvtestAgent("single-a", "first"), singleEnvtestAgent("single-b", "second")
	for _, agent := range []*agentv1alpha1.PlatformAgent{a, b} {
		if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}}); err != nil {
			t.Fatal(err)
		}
		if err := cl.Create(ctx, agent); err != nil {
			t.Fatal(err)
		}
		// The sandbox keypair lets the pass reach the full status write.
		if err := cl.Create(ctx, shellSandboxKeysSecret(agent)); err != nil {
			t.Fatal(err)
		}
	}
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	reconcile := func(agent *agentv1alpha1.PlatformAgent) {
		t.Helper()
		if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err != nil {
			t.Fatalf("reconcile %s: %v", agent.Name, err)
		}
	}
	for _, agent := range []*agentv1alpha1.PlatformAgent{a, b, a, b} {
		reconcile(agent)
	}
	// a was created first, and on a tie single-a/first sorts first, so it is
	// the oldest either way.
	for _, c := range []struct {
		agent        *agentv1alpha1.PlatformAgent
		names, which string
	}{
		{a, ": single-b/second. ", "is single-a/first, this one. "},
		{b, ": single-a/first. ", "is single-a/first. "},
	} {
		cond := singleCondition(t, cl, client.ObjectKeyFromObject(c.agent))
		if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != singlePlatformAgentReasonOthers ||
			!strings.Contains(cond.Message, c.names) || !strings.Contains(cond.Message, c.which) {
			t.Fatalf("%s: %+v, want False %s naming the other (%q) and the oldest (%q)", c.agent.Name, cond, singlePlatformAgentReasonOthers, c.names, c.which)
		}
		var deps appsv1.DeploymentList
		if err := cl.List(ctx, &deps, client.InNamespace(c.agent.Namespace)); err != nil {
			t.Fatal(err)
		}
		// The oldest renders in full; the newer one, in another namespace, is
		// parked in the cluster and renders nothing.
		if c.agent == a && len(deps.Items) == 0 {
			t.Fatalf("%s rendered no Deployment: the active agent stopped reconciling", c.agent.Name)
		}
		if c.agent == b {
			if len(deps.Items) != 0 {
				t.Fatalf("%s rendered %d Deployments, want none: it is parked in the cluster", c.agent.Name, len(deps.Items))
			}
			var got agentv1alpha1.PlatformAgent
			if err := cl.Get(ctx, client.ObjectKeyFromObject(b), &got); err != nil {
				t.Fatal(err)
			}
			if ready := meta.FindStatusCondition(got.Status.Conditions, "Ready"); ready == nil || ready.Reason != reasonAnotherPlatformAgentInCluster {
				t.Fatalf("%s Ready: %+v, want reason %s", c.agent.Name, ready, reasonAnotherPlatformAgentInCluster)
			}
		}
	}
	if err := cl.Delete(ctx, b); err != nil {
		t.Fatal(err)
	}
	reconcile(a)
	if cond := singleCondition(t, cl, client.ObjectKeyFromObject(a)); cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != singlePlatformAgentReasonSingle {
		t.Fatalf("after the other starts deleting: %+v, want True %s", cond, singlePlatformAgentReasonSingle)
	}
}

// Under a running manager, the other agent's condition follows a create and
// a delete through the PlatformAgent watch alone. Both agents park (no
// sandbox keypair), so nothing but the watch reconciles either inside the
// park's 30s requeue, and the park's status write carries the condition.
func TestTheOtherAgentsConditionFollowsACreateAndADeleteEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	logf.SetLogger(logr.Discard())
	mgr, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsserver.Options{BindAddress: metricsDisabledBindAddress},
		HealthProbeBindAddress: metricsDisabledBindAddress,
		Controller:             config.Controller{SkipNameValidation: ptr.To(true)},
	})
	if err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: mgr.GetClient(), APIReader: mgr.GetAPIReader(), Scheme: scheme}
	if err := r.SetupWithManager(mgr); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	done := make(chan error, 1)
	go func() { done <- mgr.Start(ctx) }()
	t.Cleanup(func() {
		cancel()
		if err := <-done; err != nil {
			t.Errorf("manager stopped with: %v", err)
		}
	})
	if !mgr.GetCache().WaitForCacheSync(ctx) {
		t.Fatal("caches did not sync")
	}
	direct, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	a, b := singleEnvtestAgent("single-w-a", "first"), singleEnvtestAgent("single-w-b", "second")
	for _, agent := range []*agentv1alpha1.PlatformAgent{a, b} {
		if err := direct.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}}); err != nil {
			t.Fatal(err)
		}
	}
	waitFor := func(step string, within time.Duration, key client.ObjectKey, status metav1.ConditionStatus) {
		t.Helper()
		deadline := time.Now().Add(within)
		for {
			if c := singleCondition(t, direct, key); c != nil && c.Status == status {
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("%s: %s's condition %+v, want %s within %s", step, key, singleCondition(t, direct, key), status, within)
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	// settled waits until key's resourceVersion has held for 2s: its own
	// passes have stopped, and its next requeue is the park's, 30s out, so
	// what moves it next is the watch.
	settled := func(key client.ObjectKey) {
		t.Helper()
		deadline := time.Now().Add(20 * time.Second)
		last, since := "", time.Now()
		for {
			got := &agentv1alpha1.PlatformAgent{}
			if err := direct.Get(ctx, key, got); err != nil {
				t.Fatal(err)
			}
			if got.ResourceVersion != last {
				last, since = got.ResourceVersion, time.Now()
			} else if time.Since(since) >= 2*time.Second {
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("%s did not settle within 20s", key)
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	if err := direct.Create(ctx, a); err != nil {
		t.Fatal(err)
	}
	waitFor("alone", 20*time.Second, client.ObjectKeyFromObject(a), metav1.ConditionTrue)
	settled(client.ObjectKeyFromObject(a))
	if err := direct.Create(ctx, b); err != nil {
		t.Fatal(err)
	}
	waitFor("after another is created", 10*time.Second, client.ObjectKeyFromObject(a), metav1.ConditionFalse)
	waitFor("the created one", 20*time.Second, client.ObjectKeyFromObject(b), metav1.ConditionFalse)
	settled(client.ObjectKeyFromObject(a))
	if err := direct.Delete(ctx, b); err != nil {
		t.Fatal(err)
	}
	waitFor("after the other is deleted", 10*time.Second, client.ObjectKeyFromObject(a), metav1.ConditionTrue)
}
