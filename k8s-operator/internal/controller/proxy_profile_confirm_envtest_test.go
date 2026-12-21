// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
)

// The restart's Eviction against a real API server, the one place that
// enforces the PodDisruptionBudget and the UID precondition: the fake client
// evicts with a plain delete. Each case restarts its own pod, which a
// ReplicaSet of the broker's Deployment controls, as the restart requires.
func TestTheStragglerRestartEvictsThroughTheAPIServerEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	agent := a2aTestAgent()
	target := proxyProfileTargets(agent)[1]
	mustCreate(ctx, t, cl, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}})
	template := corev1.PodTemplateSpec{ObjectMeta: metav1.ObjectMeta{Labels: target.selector},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "proxy", Image: "proxy"}}}}
	selector := &metav1.LabelSelector{MatchLabels: target.selector}
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: target.deployment, Namespace: agent.Namespace},
		Spec: appsv1.DeploymentSpec{Selector: selector, Template: template}}
	mustCreate(ctx, t, cl, dep)
	rs := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: dep.Name + "-abc", Namespace: agent.Namespace},
		Spec: appsv1.ReplicaSetSpec{Selector: selector, Template: template}}
	if err := controllerutil.SetControllerReference(dep, rs, scheme); err != nil {
		t.Fatal(err)
	}
	mustCreate(ctx, t, cl, rs)

	// replica is a running, Ready pod rs controls, with labels: a straggler
	// reports its map, so it runs, and only a Ready pod counts against a
	// budget that lets an unhealthy one go (AlwaysAllow).
	replica := func(t *testing.T, name string, labels map[string]string) *corev1.Pod {
		t.Helper()
		pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: labels}, Spec: template.Spec}
		if err := controllerutil.SetControllerReference(rs, pod, scheme); err != nil {
			t.Fatal(err)
		}
		mustCreate(ctx, t, cl, pod)
		pod.Status = corev1.PodStatus{Phase: corev1.PodRunning, Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}}
		if err := cl.Status().Update(ctx, pod); err != nil {
			t.Fatal(err)
		}
		return pod
	}
	// restart restarts pod and reports whether the live pod named so is
	// still there, whether the restart's Event was recorded, and why the
	// eviction did not go through.
	restart := func(t *testing.T, pod *corev1.Pod) (bool, bool, string) {
		t.Helper()
		recorder := record.NewFakeRecorder(8)
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
		p := proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: "old", Reported: true, pod: pod}
		why, err := r.restartProxyProfileMapStraggler(ctx, agent, target, p, "want")
		if err != nil {
			t.Fatalf("restart: %v", err)
		}
		err = cl.Get(ctx, client.ObjectKeyFromObject(pod), &corev1.Pod{})
		if err != nil && !apierrors.IsNotFound(err) {
			t.Fatal(err)
		}
		return err == nil, strings.Contains(strings.Join(drainEvents(recorder), "\n"), reasonProxyProfileMapRestarted), why
	}

	t.Run("no budget: evicted", func(t *testing.T) {
		if left, event, why := restart(t, replica(t, "cp-free", map[string]string{"replica": "free"})); left || !event || why != "" {
			t.Errorf("pod left %v, %s Event %v, refusal %q; want it evicted, with the Event", left, reasonProxyProfileMapRestarted, event, why)
		}
	})
	t.Run("refused by its budget: left for a later pass", func(t *testing.T) {
		pod := replica(t, "cp-held", target.selector)
		// The broker's own budget (maxUnavailable 1, AlwaysAllow), its status
		// spent: no disruption controller runs under envtest to write one.
		pdb := buildCredentialProxyPDB(agent)
		mustCreate(ctx, t, cl, pdb)
		pdb.Status.ObservedGeneration, pdb.Status.DisruptionsAllowed = pdb.Generation, 0
		if err := cl.Status().Update(ctx, pdb); err != nil {
			t.Fatal(err)
		}
		if left, event, why := restart(t, pod); !left || event || !strings.Contains(why, "disruption budget") {
			t.Errorf("pod left %v, %s Event %v, refusal %q; want it left, with no Event, and the budget's refusal", left, reasonProxyProfileMapRestarted, event, why)
		}
	})
	// A budget whose status lags its spec answers 429 with a Retry-After of
	// 10 seconds, and client-go retries after it: the bound has to outlast
	// that wait for the retry to land.
	t.Run("a budget that catches up during the Retry-After: evicted by the retry", func(t *testing.T) {
		labels := map[string]string{"replica": "lagging"}
		pod := replica(t, "cp-lagging", labels)
		pdb := &policyv1.PodDisruptionBudget{ObjectMeta: metav1.ObjectMeta{Name: "cp-lagging", Namespace: agent.Namespace},
			Spec: policyv1.PodDisruptionBudgetSpec{MaxUnavailable: ptr.To(intstr.FromInt32(1)), Selector: &metav1.LabelSelector{MatchLabels: labels}}}
		mustCreate(ctx, t, cl, pdb)
		caughtUp := make(chan error, 1)
		go func() {
			time.Sleep(3 * time.Second)
			live := &policyv1.PodDisruptionBudget{}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(pdb), live); err != nil {
				caughtUp <- err
				return
			}
			live.Status = policyv1.PodDisruptionBudgetStatus{ObservedGeneration: live.Generation, DisruptionsAllowed: 1, CurrentHealthy: 1, ExpectedPods: 1}
			caughtUp <- cl.Status().Update(ctx, live)
		}()
		left, event, why := restart(t, pod)
		if err := <-caughtUp; err != nil {
			t.Fatalf("writing the budget's status: %v", err)
		}
		if left || !event || why != "" {
			t.Errorf("pod left %v, %s Event %v, refusal %q; want it evicted by client-go's retry, with the Event", left, reasonProxyProfileMapRestarted, event, why)
		}
	})
	t.Run("a stale UID: the live pod is left", func(t *testing.T) {
		stale := replica(t, "cp-replaced", map[string]string{"replica": "replaced"}).DeepCopy()
		stale.UID = "an-earlier-pod-under-this-name"
		if left, event, why := restart(t, stale); !left || event || why != "" {
			t.Errorf("pod left %v, %s Event %v, refusal %q; want it left, with no Event and no refusal", left, reasonProxyProfileMapRestarted, event, why)
		}
	})
}
