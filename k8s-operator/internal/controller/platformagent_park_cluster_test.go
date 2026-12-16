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

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// clusterParkPair is an older active agent ("test-agent" in "test-ns") and a
// newer one of the same name in another namespace, which the operator parks.
func clusterParkPair(newerNamespace string) (*agentv1alpha1.PlatformAgent, *agentv1alpha1.PlatformAgent) {
	older := brokerPodAgent()
	older.CreationTimestamp = metav1.NewTime(parkT0)
	newer := brokerPodAgent()
	newer.Namespace = newerNamespace
	newer.UID = types.UID("uid-" + newerNamespace)
	newer.CreationTimestamp = metav1.NewTime(parkT0.Add(10 * time.Minute))
	return older, newer
}

// A newer agent in another namespace is parked under its own reason, naming
// the active agent as namespace/name. It renders nothing new, keeps its
// network guardrails, and the older agent is untouched and renders.
func TestANewerPlatformAgentInAnotherNamespaceIsParked(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	r, cl := newSplitReconciler(t, newer, older, shellSandboxKeysSecret(older))
	before := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(older), before); err != nil {
		t.Fatal(err)
	}

	res, err := reconcileAgent(t, r, newer)
	if err != nil {
		t.Fatalf("a park is a status, not an error: %v", err)
	}
	if res.RequeueAfter != parkRequeue {
		t.Errorf("RequeueAfter = %v, want %v", res.RequeueAfter, parkRequeue)
	}
	ready := readyOf(t, cl, newer)
	if ready == nil || ready.Reason != reasonAnotherPlatformAgentInCluster || !strings.Contains(ready.Message, "PlatformAgent test-ns/test-agent is the cluster's active agent") {
		t.Fatalf("Ready = %+v, want %s naming test-ns/test-agent", ready, reasonAnotherPlatformAgentInCluster)
	}
	var deployments appsv1.DeploymentList
	if err := cl.List(context.Background(), &deployments, client.InNamespace(newer.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(deployments.Items) != 0 {
		t.Errorf("a parked agent rendered %d Deployments", len(deployments.Items))
	}
	for _, key := range []types.NamespacedName{
		{Namespace: newer.Namespace, Name: newer.Name},
		{Namespace: newer.Namespace, Name: gatewayServiceAccountName(newer)},
	} {
		if parkObjExists(t, cl, key, &corev1.ServiceAccount{}) {
			t.Errorf("a parked agent created ServiceAccount %s", key.Name)
		}
	}
	var crbs rbacv1.ClusterRoleBindingList
	if err := cl.List(context.Background(), &crbs); err != nil {
		t.Fatal(err)
	}
	if len(crbs.Items) != 0 {
		t.Errorf("a parked agent created %d ClusterRoleBindings", len(crbs.Items))
	}
	var fences networkingv1.NetworkPolicyList
	if err := cl.List(context.Background(), &fences, client.InNamespace(newer.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(fences.Items) == 0 {
		t.Error("a parked agent dropped its network guardrails")
	}
	after := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(older), after); err != nil {
		t.Fatal(err)
	}
	if after.ResourceVersion != before.ResourceVersion {
		t.Error("parking the newer agent wrote the active one")
	}

	if _, err := reconcileAgent(t, r, older); err != nil {
		t.Fatalf("the active agent's pass: %v", err)
	}
	if c := readyOf(t, cl, older); c != nil && (c.Reason == reasonAnotherPlatformAgentInCluster || c.Reason == reasonAnotherPlatformAgent) {
		t.Fatalf("the older agent was parked: %+v", c)
	}
	if !parkObjExists(t, cl, types.NamespacedName{Namespace: older.Namespace, Name: older.Name + "-credential-proxy"}, &appsv1.Deployment{}) {
		t.Error("the active agent didn't render its broker beside a parked agent")
	}
}

// What a parked agent already runs stays as it is, past the namespace park's
// settle period: this is holdParkedInCluster's behaviour.
func TestAnAgentParkedInTheClusterLeavesWhatItRunsAsItIs(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	gateway := ownedDeployment(newer, newer.Name+"-gateway", 2)
	r, cl := newSplitReconciler(t, newer, older, gateway)
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	for range 2 {
		if _, err := reconcileAgent(t, r, newer); err != nil {
			t.Fatal(err)
		}
		now = now.Add(2 * parkSettle)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, gateway.Name); n != 2 {
		t.Fatalf("the parked agent's gateway is at %d replicas, want the 2 it ran", n)
	}
	if c := readyOf(t, cl, newer); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster {
		t.Fatalf("Ready = %+v, want the park", c)
	}
}

// A timestamp tie goes to the lower namespace/name across namespaces.
func TestATimestampTieAcrossNamespacesParksTheHigherNamespace(t *testing.T) {
	older, newer := clusterParkPair("aaa-ns")
	newer.CreationTimestamp = older.CreationTimestamp
	r, cl := newSplitReconciler(t, older, newer, shellSandboxKeysSecret(newer))
	if _, err := reconcileAgent(t, r, older); err != nil {
		t.Fatal(err)
	}
	if c := readyOf(t, cl, older); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster || !strings.Contains(c.Message, "aaa-ns/test-agent") {
		t.Fatalf("test-ns/test-agent ties with aaa-ns/test-agent and sorts after it, so it is parked: %+v", c)
	}
}

// A newer agent beside an older one in its namespace is parked by the
// namespace rule, under that rule's reason, even with an older agent
// elsewhere; the oldest of its namespace is parked by the cluster rule.
func TestTheNamespaceRuleParksFirst(t *testing.T) {
	oldest, nsOldest := clusterParkPair("team-b")
	nsNewer := nsOldest.DeepCopy()
	nsNewer.Name, nsNewer.UID = "b-agent", "uid-b-agent"
	nsNewer.CreationTimestamp = metav1.NewTime(parkT0.Add(20 * time.Minute))
	r, cl := newSplitReconciler(t, nsNewer, oldest, nsOldest, shellSandboxKeysSecret(nsOldest))
	if _, err := reconcileAgent(t, r, nsNewer); err != nil {
		t.Fatal(err)
	}
	if c := readyOf(t, cl, nsNewer); c == nil || c.Reason != reasonAnotherPlatformAgent {
		t.Fatalf("the newer of team-b: Ready = %+v, want %s", c, reasonAnotherPlatformAgent)
	}
	if _, err := reconcileAgent(t, r, nsOldest); err != nil {
		t.Fatal(err)
	}
	if c := readyOf(t, cl, nsOldest); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster {
		t.Fatalf("the oldest of team-b: Ready = %+v, want %s", c, reasonAnotherPlatformAgentInCluster)
	}
}

// A terminating older agent keeps the newer one parked, and the message names
// its finalizers; once it is gone the newer one renders.
func TestATerminatingOlderAgentElsewhereKeepsTheNewerParkedAndNamedUntilItIsGone(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	older.Finalizers = []string{platformAgentFinalizer, "example.com/stuck"}
	older.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0.Add(time.Hour)))
	r, cl := newSplitReconciler(t, newer, older)
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	ready := readyOf(t, cl, newer)
	if ready == nil || ready.Reason != reasonAnotherPlatformAgentInCluster || !strings.Contains(ready.Message, "example.com/stuck") {
		t.Fatalf("Ready = %+v, want parked naming the stuck finalizer", ready)
	}
	parked := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(newer), parked); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(parked.Status.Conditions, singlePlatformAgentConditionType); c == nil || c.Status != metav1.ConditionFalse ||
		!strings.Contains(c.Message, "1 other PlatformAgent(s): test-ns/test-agent. ") || !strings.Contains(c.Message, "is test-ns/test-agent, being deleted. ") {
		t.Fatalf("SinglePlatformAgent on the parked agent = %+v, want False naming test-ns/test-agent, being deleted", c)
	}

	gone := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(older), gone); err != nil {
		t.Fatal(err)
	}
	gone.Finalizers = nil
	if err := cl.Update(context.Background(), gone); err != nil {
		t.Fatal(err)
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatalf("the promoted agent's pass: %v", err)
	}
	if c := readyOf(t, cl, newer); c != nil && c.Reason == reasonAnotherPlatformAgentInCluster {
		t.Fatalf("the newer agent stayed parked after the older one left: %+v", c)
	}
	if !parkObjExists(t, cl, types.NamespacedName{Namespace: newer.Namespace, Name: newer.Name + "-credential-proxy"}, &appsv1.Deployment{}) {
		t.Error("the promoted agent didn't render its broker")
	}
	promoted := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(newer), promoted); err != nil {
		t.Fatal(err)
	}
	if c := meta.FindStatusCondition(promoted.Status.Conditions, singlePlatformAgentConditionType); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("SinglePlatformAgent on the promoted agent = %+v, want True", c)
	}
}
