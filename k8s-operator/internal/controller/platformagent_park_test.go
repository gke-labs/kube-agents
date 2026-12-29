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
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var parkT0 = time.Unix(1_700_000_000, 0)

// parkPair is an older active agent ("test-agent") and a newer one, which
// the operator parks.
func parkPair(newerName string) (*agentv1alpha1.PlatformAgent, *agentv1alpha1.PlatformAgent) {
	older := brokerPodAgent()
	older.CreationTimestamp = metav1.NewTime(parkT0)
	newer := brokerPodAgent()
	newer.Name = newerName
	newer.UID = types.UID("uid-" + newerName)
	newer.CreationTimestamp = metav1.NewTime(parkT0.Add(10 * time.Minute))
	return older, newer
}

func reconcileAgent(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) (ctrl.Result, error) {
	t.Helper()
	return r.Reconcile(context.Background(), ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}})
}

func readyOf(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
	t.Helper()
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatalf("re-reading %s: %v", agent.Name, err)
	}
	return meta.FindStatusCondition(got.Status.Conditions, "Ready")
}

func ownedBy(agent *agentv1alpha1.PlatformAgent) []metav1.OwnerReference {
	return []metav1.OwnerReference{{
		APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
		Name: agent.Name, UID: agent.UID, Controller: ptr.To(true),
	}}
}

func ownedDeployment(agent *agentv1alpha1.PlatformAgent, name string, replicas int32) *appsv1.Deployment {
	labels := map[string]string{"app": name}
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, OwnerReferences: ownedBy(agent)},
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(replicas),
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "c", Image: "img"}}},
			},
		},
	}
}

func deploymentReplicas(t *testing.T, cl client.Client, ns, name string) (int32, *appsv1.Deployment) {
	t.Helper()
	d := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: name}, d); err != nil {
		t.Fatalf("get Deployment %s: %v", name, err)
	}
	if d.Spec.Replicas == nil {
		return 1, d
	}
	return *d.Spec.Replicas, d
}

func parkObjExists(t *testing.T, cl client.Client, key types.NamespacedName, obj client.Object) bool {
	t.Helper()
	err := cl.Get(context.Background(), key, obj)
	if apierrors.IsNotFound(err) {
		return false
	}
	if err != nil {
		t.Fatalf("get %s: %v", key, err)
	}
	return true
}

func TestTheOldestPlatformAgentIsActiveByTimestampThenName(t *testing.T) {
	a := agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "zeta", CreationTimestamp: metav1.NewTime(parkT0)}}
	b := agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "alpha", CreationTimestamp: metav1.NewTime(parkT0.Add(time.Second))}}
	if got := activeAgentOf([]agentv1alpha1.PlatformAgent{b, a}); got.Name != "zeta" {
		t.Errorf("the earlier timestamp wins whatever the name: got %s", got.Name)
	}
	b.CreationTimestamp = a.CreationTimestamp
	if got := activeAgentOf([]agentv1alpha1.PlatformAgent{a, b}); got.Name != "alpha" {
		t.Errorf("a timestamp tie goes to the lower name: got %s", got.Name)
	}
	if activeAgentOf(nil) != nil {
		t.Error("no agent, no active agent")
	}
	// A terminating agent is still the active one.
	a.CreationTimestamp = metav1.NewTime(parkT0.Add(-time.Hour))
	a.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0))
	if got := activeAgentOf([]agentv1alpha1.PlatformAgent{a, b}); got.Name != "zeta" {
		t.Errorf("a terminating older agent stays active until it is gone: got %s", got.Name)
	}
	other := agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "elsewhere", Namespace: "team-b", CreationTimestamp: metav1.NewTime(parkT0.Add(time.Hour))}}
	keys := activeAgentKeys([]agentv1alpha1.PlatformAgent{a, b, other})
	if len(keys) != 1 || !keys[types.NamespacedName{Name: "zeta"}] {
		t.Errorf("one active agent per cluster, the oldest across namespaces: %v", keys)
	}
}

// A newer agent beside an older one is parked: Ready says why, it renders
// nothing, and the older agent and its objects are untouched.
func TestANewerPlatformAgentIsParkedAndRendersNothing(t *testing.T) {
	older, newer := parkPair("b-agent")
	r, cl := newSplitReconciler(t, newer, older, shellSandboxKeysSecret(older))
	before := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(older), before); err != nil {
		t.Fatal(err)
	}

	res, err := reconcileAgent(t, r, newer)
	if err != nil {
		t.Fatalf("a park is a status, not an error: %v", err)
	}
	if res.RequeueAfter == 0 {
		t.Error("a parked agent must look again")
	}
	ready := readyOf(t, cl, newer)
	if ready == nil || ready.Reason != reasonAnotherPlatformAgent || !strings.Contains(ready.Message, older.Name) {
		t.Fatalf("Ready = %+v, want %s naming %s", ready, reasonAnotherPlatformAgent, older.Name)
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
	after := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(older), after); err != nil {
		t.Fatal(err)
	}
	if after.ResourceVersion != before.ResourceVersion {
		t.Error("parking the newer agent wrote the active one")
	}

	// The older agent renders, whichever of the two reconciled first.
	if _, err := reconcileAgent(t, r, older); err != nil {
		t.Fatalf("the active agent's pass: %v", err)
	}
	if c := readyOf(t, cl, older); c != nil && c.Reason == reasonAnotherPlatformAgent {
		t.Fatalf("the older agent was parked: %+v", c)
	}
	if !parkObjExists(t, cl, types.NamespacedName{Namespace: older.Namespace, Name: older.Name + "-credential-proxy"}, &appsv1.Deployment{}) {
		t.Error("the active agent didn't render its broker beside a parked agent")
	}
}

// A timestamp tie goes to the lower name, the same way on every pass.
func TestATimestampTieParksTheHigherName(t *testing.T) {
	older, newer := parkPair("aaa-agent")
	newer.CreationTimestamp = older.CreationTimestamp
	r, cl := newSplitReconciler(t, older, newer, shellSandboxKeysSecret(newer))
	if _, err := reconcileAgent(t, r, older); err != nil {
		t.Fatal(err)
	}
	if c := readyOf(t, cl, older); c == nil || c.Reason != reasonAnotherPlatformAgent {
		t.Fatalf("test-agent ties with aaa-agent and sorts after it, so it is parked: %+v", c)
	}
}

// A terminating older agent keeps the newer one parked, and the message names
// its finalizers; once it is gone the newer one renders.
func TestATerminatingOlderAgentKeepsTheNewerParkedUntilItIsGone(t *testing.T) {
	older, newer := parkPair("b-agent")
	older.Finalizers = []string{platformAgentFinalizer, "example.com/stuck"}
	older.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0.Add(time.Hour)))
	r, cl := newSplitReconciler(t, newer, older)
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	ready := readyOf(t, cl, newer)
	if ready == nil || ready.Reason != reasonAnotherPlatformAgent || !strings.Contains(ready.Message, "example.com/stuck") {
		t.Fatalf("Ready = %+v, want parked naming the stuck finalizer", ready)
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
	if c := readyOf(t, cl, newer); c != nil && c.Reason == reasonAnotherPlatformAgent {
		t.Fatalf("the newer agent stayed parked after the older one left: %+v", c)
	}
	if !parkObjExists(t, cl, types.NamespacedName{Namespace: newer.Namespace, Name: newer.Name + "-credential-proxy"}, &appsv1.Deployment{}) {
		t.Error("the promoted agent didn't render its broker")
	}
}

// A failed list is an error: no park status, no wind-down, nothing rendered.
func TestAFailedPlatformAgentListIsAnErrorNotAPark(t *testing.T) {
	older, newer := parkPair("b-agent")
	r, cl := newSplitReconciler(t, newer, older, ownedDeployment(newer, "b-agent-gateway", 1))
	r.APIReader = interceptor.NewClient(cl.(client.WithWatch), interceptor.Funcs{
		List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
			if _, ok := list.(*agentv1alpha1.PlatformAgentList); ok {
				return errors.New("the API server is unavailable")
			}
			return c.List(ctx, list, opts...)
		},
	})
	r.nowFn = func() time.Time { return parkT0.Add(24 * time.Hour) }
	if _, err := reconcileAgent(t, r, newer); err == nil {
		t.Fatal("a failed list must fail the pass")
	}
	if c := readyOf(t, cl, newer); c != nil && c.Reason == reasonAnotherPlatformAgent {
		t.Errorf("a failed list parked the agent: %+v", c)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, "b-agent-gateway"); n != 1 {
		t.Errorf("a failed list scaled a workload to %d", n)
	}
	if parkObjExists(t, cl, types.NamespacedName{Namespace: newer.Namespace, Name: newer.Name + "-credential-proxy"}, &appsv1.Deployment{}) {
		t.Error("a failed list let the pass render on")
	}
}

// The upgrade from an install that ran two agents in one namespace: the newer
// one rendered before this release. Parked, it waits out the settle period,
// then scales its own workloads to zero with a merge patch (the template
// survives), deletes its Jobs, and once its pods are gone removes its own
// grants and fences. Nothing of the active agent's is touched.
func TestAParkedAgentWindsDownOnlyItsOwnObjects(t *testing.T) {
	older, newer := parkPair("b-agent")
	newerGateway := ownedDeployment(newer, "b-agent-gateway", 2)
	newerNATS := &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: "b-agent-a2a-nats", Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)},
		Spec: appsv1.StatefulSetSpec{
			Replicas: ptr.To(int32(3)),
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": "b-agent-a2a-nats"}},
		},
	}
	newerJob := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: "b-agent-bus-pin-1-1700000000", Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)}}
	newerPod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "b-agent-gateway-abc", Namespace: newer.Namespace, Labels: map[string]string{"app": "b-agent-gateway"}}}
	newerCRB := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:b-agent",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	newerRole := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: "b-agent-a2a-gateway", Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)}}
	newerLocal := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:local:test-ns:b-agent", Namespace: newer.Namespace}}
	newerFence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aSessionNetpolName(newer), Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)}}
	newerProfileFence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
		Name: profileNetpolName(newer), Namespace: profileNamespaceName(newer),
		Labels: map[string]string{labelInstance: instanceLabel(newer.Namespace, newer.Name)},
	}}
	olderGateway := ownedDeployment(older, "test-agent-gateway", 1)
	olderProfileFence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
		Name: profileNetpolName(older), Namespace: profileNamespaceName(older),
		Labels: map[string]string{labelInstance: instanceLabel(older.Namespace, older.Name)},
	}}
	// Named like the parked agent's own, but not controlled by it: one the
	// active agent controls, and one nobody does. Neither is touched.
	foreignNamed := ownedDeployment(older, "b-agent-foreign", 1)
	handMade := ownedDeployment(newer, "b-agent-handmade", 1)
	handMade.OwnerReferences = nil
	olderFence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aSessionNetpolName(older), Namespace: older.Namespace, OwnerReferences: ownedBy(older)}}
	olderCRB := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:test-agent",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      older.Name,
			"kubeagents.x-k8s.io/agent-namespace": older.Namespace,
		},
	}}

	r, cl := newSplitReconciler(t, newer, older, newerGateway, newerNATS, newerJob, newerPod, newerCRB, newerRole, newerLocal,
		newerFence, newerProfileFence, olderGateway, olderFence, olderCRB, olderProfileFence, foreignNamed, handMade)
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	ctx := context.Background()

	// The first parked pass writes the status alone.
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, "b-agent-gateway"); n != 2 {
		t.Fatalf("the first parked pass scaled before the settle period: %d", n)
	}

	now = now.Add(parkSettle + time.Second)
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	n, d := deploymentReplicas(t, cl, newer.Namespace, "b-agent-gateway")
	if n != 0 {
		t.Errorf("the parked agent's Deployment is at %d replicas, want 0", n)
	}
	if len(d.Spec.Template.Spec.Containers) != 1 {
		t.Error("the scale-down replaced the Deployment's template: it must patch spec.replicas alone")
	}
	sts := &appsv1.StatefulSet{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(newerNATS), sts); err != nil || sts.Spec.Replicas == nil || *sts.Spec.Replicas != 0 {
		t.Errorf("the parked agent's StatefulSet wasn't scaled to zero: %v %v", err, sts.Spec.Replicas)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(newerJob), &batchv1.Job{}) {
		t.Error("the parked agent's Job (an interrupted bus migration) is still there")
	}
	// Its pod is still terminating: the grants stay until it's gone.
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(newerCRB), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants went while the parked agent's pods were still running")
	}
	if c := readyOf(t, cl, newer); c == nil || !strings.Contains(c.Message, "still terminating") {
		t.Errorf("Ready doesn't say pods are still terminating: %+v", c)
	}

	if err := cl.Delete(ctx, newerPod); err != nil {
		t.Fatal(err)
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	for _, gone := range []struct {
		obj client.Object
		key types.NamespacedName
	}{
		{&rbacv1.ClusterRoleBinding{}, client.ObjectKeyFromObject(newerCRB)},
		{&rbacv1.Role{}, client.ObjectKeyFromObject(newerRole)},
		{&rbacv1.RoleBinding{}, client.ObjectKeyFromObject(newerLocal)},
		{&networkingv1.NetworkPolicy{}, client.ObjectKeyFromObject(newerFence)},
		{&networkingv1.NetworkPolicy{}, client.ObjectKeyFromObject(newerProfileFence)},
	} {
		if parkObjExists(t, cl, gone.key, gone.obj) {
			t.Errorf("the parked agent's %s is still there", gone.key.Name)
		}
	}
	// The active agent's objects, and any it doesn't control, are as they were.
	for _, name := range []string{"b-agent-foreign", "b-agent-handmade"} {
		if n, _ := deploymentReplicas(t, cl, newer.Namespace, name); n != 1 {
			t.Errorf("the parked agent scaled %s, which it doesn't control, to %d", name, n)
		}
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(olderProfileFence), &networkingv1.NetworkPolicy{}) {
		t.Error("the parked agent deleted the active agent's profile fence")
	}
	if n, _ := deploymentReplicas(t, cl, older.Namespace, "test-agent-gateway"); n != 1 {
		t.Errorf("the parked agent scaled the active agent's Deployment to %d", n)
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(olderFence), &networkingv1.NetworkPolicy{}) {
		t.Error("the parked agent deleted the active agent's session fence")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(olderCRB), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the parked agent deleted the active agent's ClusterRoleBinding")
	}

	// Promotion: the older agent is deleted, and the parked one's normal
	// pass takes its replicas back.
	if err := cl.Delete(ctx, older); err != nil {
		t.Fatal(err)
	}
	gone := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(older), gone); err == nil {
		gone.Finalizers = nil
		if err := cl.Update(ctx, gone); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatalf("the promoted agent's pass: %v", err)
	}
	broker := newer.Name + "-credential-proxy"
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, broker); n == 0 {
		t.Error("the promoted agent's broker came back at zero replicas")
	}
	// The Deployment the park scaled to zero is its own agent Deployment,
	// which the promoted pass applies again from its spec.
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, "b-agent-gateway"); n == 0 {
		t.Error("the Deployment the park scaled to zero stayed at zero after promotion")
	}
}

// Names two agents both render (agents "x" and "x-a2a" both render
// "x-a2a-gateway") are left alone by the parked one, whichever is parked and
// whoever controls the object now.
func TestAParkedAgentLeavesANameAnotherAgentAlsoRenders(t *testing.T) {
	for _, tc := range []struct {
		name, olderName, newerName string
		shared, own                string
	}{
		{"the parked agent's name extends the active one's", "x", "x-a2a", "x-a2a-gateway", "x-a2a-credential-proxy"},
		{"the active agent's name extends the parked one's", "x-a2a", "x", "x-a2a-gateway", "x-gateway"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			older, newer := parkPair(tc.newerName)
			older.Name, older.UID = tc.olderName, types.UID("uid-"+tc.olderName)
			objs := []client.Object{older, ownedDeployment(newer, tc.shared, 1)}
			if tc.own != "" {
				objs = append(objs, ownedDeployment(newer, tc.own, 1))
			}
			r, cl := newSplitReconciler(t, newer, objs...)
			now := parkT0.Add(24 * time.Hour)
			r.nowFn = func() time.Time { return now }
			if _, err := reconcileAgent(t, r, newer); err != nil {
				t.Fatal(err)
			}
			now = now.Add(parkSettle + time.Second)
			if _, err := reconcileAgent(t, r, newer); err != nil {
				t.Fatal(err)
			}
			if n, _ := deploymentReplicas(t, cl, newer.Namespace, tc.shared); n != 1 {
				t.Errorf("the parked agent scaled %s, a name the active agent also renders, to %d", tc.shared, n)
			}
			if tc.own != "" {
				if n, _ := deploymentReplicas(t, cl, newer.Namespace, tc.own); n != 0 {
					t.Errorf("the parked agent left its own %s at %d replicas", tc.own, n)
				}
			}
		})
	}
}

// The gateway fence step fences only an A2A gateway Deployment this agent
// controls: "x-a2a-gateway" can be agent "x-a2a"'s own agent Deployment.
func TestTheGatewayFenceSkipsADeploymentAnotherAgentControls(t *testing.T) {
	x := a2aTestAgent()
	x.Name, x.UID = "x", "uid-x"
	other := a2aTestAgent()
	other.Name, other.UID = "x-a2a", "uid-x-a2a"
	foreign := ownedDeployment(other, a2aGatewayName(x), 1)
	r, _ := newSplitReconciler(t, x, foreign)
	gatewayFenced, _, _, err := r.reconcileA2ANetworkFencesNow(context.Background(), x)
	if err != nil {
		t.Fatal(err)
	}
	if gatewayFenced {
		t.Error("agent x fenced a Deployment named for its A2A gateway that agent x-a2a controls")
	}

	own := ownedDeployment(x, a2aGatewayName(x), 1)
	r, _ = newSplitReconciler(t, x, own)
	if gatewayFenced, _, _, err = r.reconcileA2ANetworkFencesNow(context.Background(), x); err != nil || !gatewayFenced {
		t.Errorf("its own gateway isn't fenced: %v %v", gatewayFenced, err)
	}
}

// The schedule submitter and accept path take the active agent, never the
// list's first item.
func TestTheScheduleSubmitterTakesTheActiveAgent(t *testing.T) {
	older, newer := parkPair("aaa-newer")
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(newer, older).Build()
	s := newNATSScheduleSubmitter(nil, reader)
	got, err := s.agentFor(context.Background(), older.Namespace)
	if err != nil || got.Name != older.Name {
		t.Fatalf("agentFor = %v, %v; want %s", got, err, older.Name)
	}
}

// Inference keys are written for the active agent and refused for a parked
// one, by UID.
func TestOnlyTheActiveAgentIsActive(t *testing.T) {
	older, newer := parkPair("aaa-newer")
	list := []agentv1alpha1.PlatformAgent{*newer, *older}
	if !isActiveAgent(older, list) || isActiveAgent(newer, list) {
		t.Fatal("the older agent is the active one, the newer isn't")
	}
}

// Creating a parked agent beside a running one changes nothing of the running
// one's: every object it rendered keeps its resourceVersion through the
// parked agent's passes, wind-down included.
func TestCreatingAParkedAgentChangesNothingOfTheActiveOnes(t *testing.T) {
	older, newer := parkPair("b-agent")
	r, cl := newSplitReconciler(t, older)
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	for pass := 0; pass < 2; pass++ {
		if _, err := reconcileAgent(t, r, older); err != nil {
			t.Fatalf("the active agent's pass %d: %v", pass, err)
		}
	}
	snapshot := func() map[string]string {
		ctx := context.Background()
		versions := map[string]string{}
		lists := map[string]client.ObjectList{
			"Deployment": &appsv1.DeploymentList{}, "StatefulSet": &appsv1.StatefulSetList{},
			"ServiceAccount": &corev1.ServiceAccountList{}, "NetworkPolicy": &networkingv1.NetworkPolicyList{},
			"Role": &rbacv1.RoleList{}, "RoleBinding": &rbacv1.RoleBindingList{},
			"ClusterRole": &rbacv1.ClusterRoleList{}, "ClusterRoleBinding": &rbacv1.ClusterRoleBindingList{},
			"ConfigMap": &corev1.ConfigMapList{},
		}
		for kind, list := range lists {
			if err := cl.List(ctx, list); err != nil {
				t.Fatal(err)
			}
			items, err := meta.ExtractList(list)
			if err != nil {
				t.Fatal(err)
			}
			for _, item := range items {
				obj := item.(client.Object)
				versions[kind+"/"+obj.GetNamespace()+"/"+obj.GetName()] = obj.GetResourceVersion()
			}
		}
		return versions
	}
	before := snapshot()
	if len(before) == 0 {
		t.Fatal("precondition: the active agent rendered nothing")
	}
	if err := cl.Create(context.Background(), newer); err != nil {
		t.Fatal(err)
	}
	for pass := 0; pass < 3; pass++ {
		if _, err := reconcileAgent(t, r, newer); err != nil {
			t.Fatalf("the parked agent's pass %d: %v", pass, err)
		}
		now = now.Add(parkSettle + time.Second)
	}
	after := snapshot()
	for key, version := range before {
		if strings.HasPrefix(key, "ConfigMap/") && strings.HasSuffix(key, "/"+newer.Name+"-hold") {
			continue
		}
		if got, ok := after[key]; !ok {
			t.Errorf("%s was deleted by the parked agent's passes", key)
		} else if got != version {
			t.Errorf("%s was written by the parked agent's passes (%s → %s)", key, version, got)
		}
	}
	if c := readyOf(t, cl, older); c != nil && c.Reason == reasonAnotherPlatformAgent {
		t.Errorf("the active agent reads as parked: %+v", c)
	}
}

// A parked agent's session and profile fences go only while the active
// agent's matching fence is in place: absent, being deleted, or unreadable,
// the parked one's is kept (NetworkPolicy is default-allow).
func TestAParkedAgentKeepsItsFencesUntilTheActiveAgentsAreInPlace(t *testing.T) {
	for _, tc := range []struct {
		name       string
		activeHas  bool
		terminates bool
		readFails  bool
		wantGone   bool
	}{
		{"the active agent's fences are in place", true, false, false, true},
		{"the active agent has none", false, false, false, false},
		{"the active agent's are being deleted", true, true, false, false},
		{"the active agent's can't be read", true, false, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			older, newer := parkPair("b-agent")
			newerSession := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aSessionNetpolName(newer), Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)}}
			newerProfile := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
				Name: profileNetpolName(newer), Namespace: profileNamespaceName(newer),
				Labels: map[string]string{labelInstance: instanceLabel(newer.Namespace, newer.Name)},
			}}
			objs := []client.Object{older, newerSession, newerProfile}
			activeFences := []*networkingv1.NetworkPolicy{
				{ObjectMeta: metav1.ObjectMeta{Name: a2aSessionNetpolName(older), Namespace: older.Namespace, OwnerReferences: ownedBy(older)}},
				{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(older), Namespace: profileNamespaceName(older)}},
			}
			if tc.activeHas {
				for _, f := range activeFences {
					if tc.terminates {
						f.Finalizers = []string{"example.com/hold"}
						f.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0))
					}
					objs = append(objs, f)
				}
			}
			r, cl := newSplitReconciler(t, newer, objs...)
			if tc.readFails {
				failing := map[string]bool{activeFences[0].Name: true, activeFences[1].Name: true}
				r.Client = interceptor.NewClient(cl.(client.WithWatch), interceptor.Funcs{
					Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
						if _, ok := obj.(*networkingv1.NetworkPolicy); ok && failing[key.Name] {
							return errors.New("the API server is unavailable")
						}
						return c.Get(ctx, key, obj, opts...)
					},
				})
			}
			now := parkT0.Add(24 * time.Hour)
			r.nowFn = func() time.Time { return now }
			for pass := 0; pass < 2; pass++ {
				if _, err := reconcileAgent(t, r, newer); err != nil {
					t.Fatalf("pass %d: %v", pass, err)
				}
				now = now.Add(parkSettle + time.Second)
			}
			for _, f := range []*networkingv1.NetworkPolicy{newerSession, newerProfile} {
				if gone := !parkObjExists(t, cl, client.ObjectKeyFromObject(f), &networkingv1.NetworkPolicy{}); gone != tc.wantGone {
					t.Errorf("%s gone = %v, want %v", f.Name, gone, tc.wantGone)
				}
			}
		})
	}
}

// On deletion, an agent's profile fence goes when another agent remains whose
// own profile fence is in place, and stays for a lone agent (the chart's
// uninstall removes it) or while the other agent has none.
func TestADeletedAgentsProfileFenceGoesOnlyBesideAnotherAgentsFence(t *testing.T) {
	for _, tc := range []struct {
		name          string
		otherAgent    bool
		otherHasFence bool
		wantFenceGone bool
	}{
		{"beside an agent with its own fence", true, true, true},
		{"beside an agent without one", true, false, false},
		{"a lone agent", false, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			older, newer := parkPair("b-agent")
			newer.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0.Add(time.Hour)))
			fence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
				Name: profileNetpolName(newer), Namespace: profileNamespaceName(newer),
				Labels: map[string]string{labelInstance: instanceLabel(newer.Namespace, newer.Name)},
			}}
			objs := []client.Object{fence}
			if tc.otherAgent {
				objs = append(objs, older)
			}
			if tc.otherHasFence {
				objs = append(objs, &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(older), Namespace: profileNamespaceName(older)}})
			}
			r, cl := newSplitReconciler(t, newer, objs...)
			if err := r.deleteProfileFenceBesideAnotherAgent(context.Background(), newer); err != nil {
				t.Fatal(err)
			}
			if gone := !parkObjExists(t, cl, client.ObjectKeyFromObject(fence), &networkingv1.NetworkPolicy{}); gone != tc.wantFenceGone {
				t.Errorf("fence gone = %v, want %v", gone, tc.wantFenceGone)
			}
		})
	}
}

// A parked agent whose name extends the active one's by more than a rendered
// suffix ("kube-agents-2" beside "kube-agents") shares no name with it, so it
// winds down every object of its own: its Deployments reach zero, and only
// once its pods are gone are its grants and its profile-namespace RBAC and
// quota removed. The shared-name guard compares exact rendered names, never a
// prefix.
func TestAParkedAgentWhoseNameExtendsTheActiveOnesStillWindsDown(t *testing.T) {
	older, newer := parkPair("kube-agents-2")
	older.Name, older.UID = "kube-agents", "uid-kube-agents"
	gateway := ownedDeployment(newer, "kube-agents-2-gateway", 1)
	broker := ownedDeployment(newer, "kube-agents-2-credential-proxy", 2)
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "kube-agents-2-gateway-abc", Namespace: newer.Namespace, Labels: map[string]string{"app": "kube-agents-2-gateway"}}}
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:kube-agents-2",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	profileNS := profileNamespaceName(newer)
	dispatcherRole := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(newer), Namespace: profileNS, Labels: a2aLabels(newer, "dispatcher")}}
	dispatcherBinding := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(newer), Namespace: profileNS, Labels: a2aLabels(newer, "dispatcher")}}
	brokerRole := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: credentialBrokerPodReadName(newer), Namespace: profileNS, Labels: a2aLabels(newer, credentialBrokerPodReadComponent)}}
	kubeProxyBinding := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: kubeProxyPodReadName(newer), Namespace: profileNS, Labels: a2aLabels(newer, kubeProxyProfilePodReadComponent)}}
	quota := &corev1.ResourceQuota{ObjectMeta: metav1.ObjectMeta{Name: profileQuotaName(newer), Namespace: profileNS, Labels: a2aLabels(newer, profileQuotaComponent)}}
	olderQuota := &corev1.ResourceQuota{ObjectMeta: metav1.ObjectMeta{Name: profileQuotaName(older), Namespace: profileNS, Labels: a2aLabels(older, profileQuotaComponent)}}

	r, cl := newSplitReconciler(t, newer, older, gateway, broker, pod, crb, dispatcherRole, dispatcherBinding, brokerRole, kubeProxyBinding, quota, olderQuota)
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	ctx := context.Background()
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	now = now.Add(parkSettle + time.Second)
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"kube-agents-2-gateway", "kube-agents-2-credential-proxy"} {
		if n, _ := deploymentReplicas(t, cl, newer.Namespace, name); n != 0 {
			t.Errorf("the parked agent left its own %s at %d replicas", name, n)
		}
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(quota), &corev1.ResourceQuota{}) {
		t.Error("the parked agent's profile quota still caps the profile namespace")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(olderQuota), &corev1.ResourceQuota{}) {
		t.Error("the parked agent deleted the active agent's profile quota")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Fatal("the grants went before the parked agent's pods were gone")
	}
	if err := cl.Delete(ctx, pod); err != nil {
		t.Fatal(err)
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	for _, gone := range []struct {
		obj client.Object
		key types.NamespacedName
	}{
		{&rbacv1.ClusterRoleBinding{}, client.ObjectKeyFromObject(crb)},
		{&rbacv1.Role{}, client.ObjectKeyFromObject(dispatcherRole)},
		{&rbacv1.RoleBinding{}, client.ObjectKeyFromObject(dispatcherBinding)},
		{&rbacv1.Role{}, client.ObjectKeyFromObject(brokerRole)},
		{&rbacv1.RoleBinding{}, client.ObjectKeyFromObject(kubeProxyBinding)},
	} {
		if parkObjExists(t, cl, gone.key, gone.obj) {
			t.Errorf("the parked agent's %T %s is still there", gone.obj, gone.key)
		}
	}
}

// The suffixes the rendered-name check uses come from the name helpers, and
// a name that merely starts with another agent's name is not that agent's.
func TestAgentRendersNameMatchesExactRenderedNames(t *testing.T) {
	x := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "x", Namespace: "ns"}}
	for name, want := range map[string]bool{
		"x":                  true,
		"x-gateway":          true,
		"x-a2a-gateway":      true,
		"x-credential-proxy": true,
		"x-2-gateway":        false,
		"x-a2a-a2a-gateway":  false,
		"xy-gateway":         false,
	} {
		if got := agentRendersName(x, name); got != want {
			t.Errorf("agentRendersName(x, %q) = %v, want %v", name, got, want)
		}
	}
}

// A parked agent's session pods (owned by its A2A gateway Deployment) and its
// Jobs' pods hold its grants in place until they're gone.
func TestAParkedAgentWaitsForItsSessionAndJobPods(t *testing.T) {
	older, newer := parkPair("b-agent")
	gw := ownedDeployment(newer, a2aGatewayName(newer), 1)
	gw.UID = "uid-b-gateway"
	session := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: "session-1", Namespace: newer.Namespace, Labels: a2aSessionPodSelector(),
		OwnerReferences: []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "Deployment", Name: gw.Name, UID: gw.UID}},
	}}
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:b-agent",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	r, cl := newSplitReconciler(t, newer, older, gw, session, crb)
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	for pass := 0; pass < 2; pass++ {
		if _, err := reconcileAgent(t, r, newer); err != nil {
			t.Fatal(err)
		}
		now = now.Add(parkSettle + time.Second)
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Fatal("the grants went while a session pod of the parked agent's gateway was still running")
	}
	if err := cl.Delete(context.Background(), session); err != nil {
		t.Fatal(err)
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants stayed after the session pod was gone")
	}
}

// The bus stream poller and the usage poller skip a parked agent: its status
// is never written by them.
func TestThePollersSkipAParkedAgent(t *testing.T) {
	// Parked by an older agent in its own namespace, or in another.
	for name, elsewhere := range map[string]string{"in its namespace": "", "in another": "team-b"} {
		t.Run(name, func(t *testing.T) {
			older, newer := parkPair("b-agent")
			if elsewhere != "" {
				newer.Namespace = elsewhere
			}
			stale := metav1.Condition{Type: busStreamsPresentConditionType, Status: metav1.ConditionTrue, Reason: "Present", LastTransitionTime: metav1.NewTime(parkT0)}
			older.Status.Conditions = []metav1.Condition{stale}
			newer.Status.Conditions = []metav1.Condition{stale}
			r, cl := newSplitReconciler(t, newer, older)
			p := &BusStreamPoller{r: r, now: func() time.Time { return parkT0 }, streaks: map[types.UID]*busStreamStreak{}}
			p.pollOnce(context.Background())
			got := func(a *agentv1alpha1.PlatformAgent) *metav1.Condition {
				live := &agentv1alpha1.PlatformAgent{}
				if err := cl.Get(context.Background(), client.ObjectKeyFromObject(a), live); err != nil {
					t.Fatal(err)
				}
				return meta.FindStatusCondition(live.Status.Conditions, busStreamsPresentConditionType)
			}
			if got(older) != nil {
				t.Fatal("precondition: the poller didn't reach the active agent (its unprovisioned bus's condition stayed)")
			}
			if got(newer) == nil {
				t.Error("the bus stream poller wrote the parked agent's status")
			}
			// The usage poller itself: a poll writes each polled agent's usage
			// ConfigMap, so the parked agent must end up with none.
			up := &UsageCounterPoller{
				r:          r,
				source:     &stubUsageSource{},
				now:        func() time.Time { return parkT0 },
				pollBudget: func() time.Duration { return usageCountersPollInterval },
				streaks:    map[usageStreakKey]*usageScrapeStreak{},
			}
			up.pollOnce(context.Background())
			usageCM := func(a *agentv1alpha1.PlatformAgent) bool {
				return parkObjExists(t, cl, types.NamespacedName{Namespace: a.Namespace, Name: a.Name + usageCountersConfigMapSuffix}, &corev1.ConfigMap{})
			}
			if !usageCM(older) {
				t.Fatal("precondition: the usage poller didn't write the active agent's ConfigMap")
			}
			if usageCM(newer) {
				t.Error("the usage poller polled the parked agent")
			}
		})
	}
}

// handleDeletion removes the deleted agent's profile fence beside another
// agent whose own fence is in place.
func TestHandleDeletionRemovesTheProfileFenceBesideAnotherAgent(t *testing.T) {
	older, newer := parkPair("b-agent")
	newer.DeletionTimestamp = ptr.To(metav1.NewTime(parkT0.Add(time.Hour)))
	fence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
		Name: profileNetpolName(newer), Namespace: profileNamespaceName(newer),
		Labels: map[string]string{labelInstance: instanceLabel(newer.Namespace, newer.Name)},
	}}
	olderFence := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(older), Namespace: profileNamespaceName(older)}}
	r, cl := newSplitReconciler(t, newer, older, fence, olderFence)
	if _, err := r.handleDeletion(context.Background(), newer); err != nil {
		t.Fatal(err)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(fence), &networkingv1.NetworkPolicy{}) {
		t.Error("the deleted agent's profile fence outlived it beside another agent's")
	}
}

// After a promotion, the active agent removes an ownerless profile fence left
// by an agent that's gone, once its own fence is in place, and never one of
// a live agent.
func TestTheActiveAgentRemovesAGoneAgentsStaleProfileFence(t *testing.T) {
	agent := brokerPodAgent()
	gone := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "gone", Namespace: agent.Namespace}}
	ns := profileNamespaceName(agent)
	own := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(agent), Namespace: ns, Labels: a2aLabels(agent, profileNetpolComponent)}}
	stale := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(gone), Namespace: ns, Labels: a2aLabels(gone, profileNetpolComponent)}}
	r, cl := newSplitReconciler(t, agent, own, stale)
	if parked, _, err := r.parkIfNotActive(context.Background(), agent); parked || err != nil {
		t.Fatalf("the lone agent was parked (%v) or failed: %v", parked, err)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(stale), &networkingv1.NetworkPolicy{}) {
		t.Error("a gone agent's ownerless profile fence stayed")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(own), &networkingv1.NetworkPolicy{}) {
		t.Error("the active agent deleted its own profile fence")
	}
}

// windDownPasses runs the parked agent's first pass (which starts its settle
// period) and then n more passes, each past the settle period.
func windDownPasses(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, n int) {
	t.Helper()
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	for pass := 0; pass <= n; pass++ {
		if _, err := reconcileAgent(t, r, agent); err != nil {
			t.Fatal(err)
		}
		now = now.Add(parkSettle + time.Second)
	}
}

// A bus migration's bare pod (its hash or stream steps), which the agent
// controls directly and no workload selects, is deleted at the park and
// holds the agent's grants until it is gone.
func TestAParkedAgentDeletesAndWaitsForItsBareBusMigrationPod(t *testing.T) {
	older, newer := parkPair("b-agent")
	migration := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: newer.Name + "-bus-hash-1-abc", Namespace: newer.Namespace,
		Labels: a2aLabels(newer, busMigrationComponent), OwnerReferences: ownedBy(newer),
	}}
	foreign := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: older.Name + "-bus-hash-1-abc", Namespace: older.Namespace,
		Labels: a2aLabels(older, busMigrationComponent), OwnerReferences: ownedBy(older),
	}}
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:b-agent",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	r, cl := newSplitReconciler(t, newer, older, migration, foreign, crb)
	windDownPasses(t, r, newer, 1)
	if parkObjExists(t, cl, client.ObjectKeyFromObject(migration), &corev1.Pod{}) {
		t.Error("the parked agent's bare bus migration pod stayed")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants went in the same pass that found the migration pod still running")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(foreign), &corev1.Pod{}) {
		t.Error("the parked agent deleted the active agent's migration pod")
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants stayed after the migration pod was gone")
	}
}

// The callout's TokenReview ClusterRoleBinding, which cleanupAgentRBAC's
// sweeps don't reach, goes with the parked agent's other grants. The active
// agent's own stays.
func TestAParkedAgentRemovesItsCalloutTokenReviewBinding(t *testing.T) {
	older, newer := parkPair("b-agent")
	callout := func(a *agentv1alpha1.PlatformAgent) *rbacv1.ClusterRoleBinding {
		return &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
			Name: a2aCalloutClusterRoleBindingName(a), Labels: a2aLabels(a, "callout"),
		}}
	}
	own, active := callout(newer), callout(older)
	r, cl := newSplitReconciler(t, newer, older, own, active)
	windDownPasses(t, r, newer, 1)
	if parkObjExists(t, cl, client.ObjectKeyFromObject(own), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the parked agent's callout TokenReview ClusterRoleBinding stayed")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(active), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the parked agent deleted the active agent's callout binding")
	}
}

// Two agents whose namespace-and-name strings share their first 63
// characters have the same instance label but different profile fences. A
// gone agent's fence is stale by its name, whatever its label.
func TestAStaleProfileFenceIsFoundByNameNotByTheCutInstanceLabel(t *testing.T) {
	stem := strings.Repeat("a", 60)
	agent := brokerPodAgent()
	agent.Name = stem + "-live"
	gone := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: stem + "-gone", Namespace: agent.Namespace}}
	if instanceLabel(agent.Namespace, agent.Name) != instanceLabel(gone.Namespace, gone.Name) {
		t.Fatal("precondition: the two agents' instance labels differ")
	}
	ns := profileNamespaceName(agent)
	own := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(agent), Namespace: ns, Labels: a2aLabels(agent, profileNetpolComponent)}}
	stale := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(gone), Namespace: ns, Labels: a2aLabels(gone, profileNetpolComponent)}}
	r, cl := newSplitReconciler(t, agent, own, stale)
	r.removeStaleProfileFences(context.Background(), agent, []agentv1alpha1.PlatformAgent{*agent})
	if parkObjExists(t, cl, client.ObjectKeyFromObject(stale), &networkingv1.NetworkPolicy{}) {
		t.Error("a gone agent's fence stayed because its cut instance label matched a live agent's")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(own), &networkingv1.NetworkPolicy{}) {
		t.Error("the live agent's own fence was deleted")
	}
}

// A long-named agent's KV compaction Job has a shortened name that doesn't
// start with the agent's name. It is still the agent's (controlled by UID),
// so the park deletes it and waits for its pod.
func TestAParkedAgentWindsDownAJobWhoseNameTheHelperShortened(t *testing.T) {
	older, newer := parkPair(strings.Repeat("b", 50))
	name := a2aKVCompactJobName(newer, parkT0)
	if strings.HasPrefix(name, newer.Name+"-") {
		t.Fatalf("precondition: %q isn't shortened", name)
	}
	sel := map[string]string{"job-name": name}
	job := &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)},
		Spec:       batchv1.JobSpec{Selector: &metav1.LabelSelector{MatchLabels: sel}},
	}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name + "-x", Namespace: newer.Namespace, Labels: sel}}
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:" + newer.Name,
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	r, cl := newSplitReconciler(t, newer, older, job, pod, crb)
	windDownPasses(t, r, newer, 1)
	if parkObjExists(t, cl, client.ObjectKeyFromObject(job), &batchv1.Job{}) {
		t.Error("the parked agent left its shortened-name Job")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants went while the shortened-name Job's pod was still running")
	}
}

// The parked agent deletes its Jobs in Foreground, so a Job stays, marked
// for deletion, until its pods are gone, and its selector keeps counting
// them: the grants outlast the Job's last pod. The fake client models a
// Foreground delete the way the API server does, with the foregroundDeletion
// finalizer holding the object; a Background delete removes it at once.
func TestAForegroundDeletedJobsPodKeepsTheParkedAgentsGrants(t *testing.T) {
	older, newer := parkPair("b-agent")
	sel := map[string]string{"job-name": "b-agent-a2a-kv-compact-x"}
	job := &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{Name: "b-agent-a2a-kv-compact-x", Namespace: newer.Namespace, OwnerReferences: ownedBy(newer)},
		Spec:       batchv1.JobSpec{Selector: &metav1.LabelSelector{MatchLabels: sel}},
	}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "b-agent-a2a-kv-compact-x-1", Namespace: newer.Namespace, Labels: sel}}
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{
		Name: "kubeagents:platform:test-ns:b-agent",
		Labels: map[string]string{
			"kubeagents.x-k8s.io/agent-name":      newer.Name,
			"kubeagents.x-k8s.io/agent-namespace": newer.Namespace,
		},
	}}
	funcs := ssaApplyInterceptor()
	funcs.Delete = func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
		if j, ok := obj.(*batchv1.Job); ok {
			do := &client.DeleteOptions{}
			do.ApplyOptions(opts)
			if do.PropagationPolicy != nil && *do.PropagationPolicy == metav1.DeletePropagationForeground {
				live := &batchv1.Job{}
				if err := c.Get(ctx, client.ObjectKeyFromObject(j), live); err != nil {
					return err
				}
				live.Finalizers = append(live.Finalizers, metav1.FinalizerDeleteDependents)
				if err := c.Update(ctx, live); err != nil {
					return err
				}
			}
		}
		return c.Delete(ctx, obj, opts...)
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(newer, shellSandboxKeysSecret(newer), older, job, pod, crb).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(funcs).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	windDownPasses(t, r, newer, 2)
	live := &batchv1.Job{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(job), live); err != nil {
		t.Fatalf("the Job went at once (not a Foreground delete): %v", err)
	}
	if live.DeletionTimestamp.IsZero() {
		t.Fatal("the parked agent didn't delete its Job")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Fatal("the grants went while the deleted Job's pod was still running")
	}
	// The garbage collector removes the pod, then the Job's finalizer.
	if err := cl.Delete(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	live.Finalizers = nil
	if err := cl.Update(context.Background(), live); err != nil {
		t.Fatal(err)
	}
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(crb), &rbacv1.ClusterRoleBinding{}) {
		t.Error("the grants stayed after the Job's pod was gone")
	}
}

// Two agents whose namespace-and-name strings share their first 63
// characters carry the same cut instance label, so a label-matched sweep of
// the profile namespace can't tell their objects apart. The park therefore
// removes only the parked agent's Roles and RoleBindings there, by its own
// names, and leaves every dispatcher Job, budget and template, the active
// agent's and its own, to deletion (I-584 B).
func TestAParkedAgentLeavesTheProfileNamespacesJobsAndTemplates(t *testing.T) {
	stem := strings.Repeat("c", 60)
	older := brokerPodAgent()
	older.Name = stem + "-aaaa"
	older.UID = types.UID("uid-older")
	older.CreationTimestamp = metav1.NewTime(parkT0)
	newer := brokerPodAgent()
	newer.Name = stem + "-bbbb"
	newer.UID = types.UID("uid-newer")
	newer.CreationTimestamp = metav1.NewTime(parkT0.Add(10 * time.Minute))
	if instanceLabel(older.Namespace, older.Name) != instanceLabel(newer.Namespace, newer.Name) {
		t.Fatal("precondition: the two agents' instance labels differ")
	}
	ns := profileNamespaceName(newer)
	var objs []client.Object
	var kept []client.Object
	for _, a := range []struct {
		agent   *agentv1alpha1.PlatformAgent
		profile string
	}{{older, "pa"}, {newer, "pb"}} {
		job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: a.profile + "-read-task-1", Namespace: ns, Labels: dispatchJobLabels(a.agent)}}
		pdbLabels := a2aLabels(a.agent, "dispatcher")
		pdbLabels[dispatchJobBudgetLabel] = "true"
		pdbLabels[agentProfileNameLabel] = a.profile
		pdbLabels[agentProfileTierLabel] = "read"
		pdb := &policyv1.PodDisruptionBudget{ObjectMeta: metav1.ObjectMeta{Name: dispatchJobBudgetName(a.profile, "read"), Namespace: ns, Labels: pdbLabels}}
		tmpl := &agentv1alpha1.DispatchJobTemplate{ObjectMeta: metav1.ObjectMeta{Name: dispatchJobTierTemplatePrefix + a.profile + ".read", Namespace: ns, Labels: dispatchJobParamLabels(a.agent)}}
		kept = append(kept, job, pdb, tmpl)
	}
	// The one shared index carries the (common) cut label too.
	index := &agentv1alpha1.DispatchJobTemplate{ObjectMeta: metav1.ObjectMeta{Name: dispatchJobIndexName, Namespace: ns, Labels: dispatchJobParamLabels(older)}}
	kept = append(kept, index)
	role := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherJobsRoleName(newer), Namespace: ns, Labels: a2aLabels(newer, "dispatcher")}}
	binding := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherJobsRoleName(newer), Namespace: ns, Labels: a2aLabels(newer, "dispatcher")}}
	activeRole := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherJobsRoleName(older), Namespace: ns, Labels: a2aLabels(older, "dispatcher")}}
	objs = append(objs, older)
	objs = append(objs, kept...)
	objs = append(objs, role, binding, activeRole)
	r, cl := newSplitReconciler(t, newer, objs...)
	windDownPasses(t, r, newer, 2)
	for _, obj := range kept {
		if !parkObjExists(t, cl, client.ObjectKeyFromObject(obj), obj.DeepCopyObject().(client.Object)) {
			t.Errorf("the park deleted %T %s from the profile namespace", obj, obj.GetName())
		}
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(role), &rbacv1.Role{}) {
		t.Error("the parked agent's Jobs Role stayed")
	}
	if parkObjExists(t, cl, client.ObjectKeyFromObject(binding), &rbacv1.RoleBinding{}) {
		t.Error("the parked agent's Jobs RoleBinding stayed")
	}
	if !parkObjExists(t, cl, client.ObjectKeyFromObject(activeRole), &rbacv1.Role{}) {
		t.Error("the parked agent deleted the active agent's Jobs Role")
	}
}

// A parked agent's pass still sets SinglePlatformAgent from the pass's read
// of the cluster's agents, so its status names the active agent among its
// peers rather than keeping whatever it said before the park.
func TestAParkedAgentsStatusNamesItsPeers(t *testing.T) {
	older, newer := parkPair("b-agent")
	r, cl := newSplitReconciler(t, newer, older, shellSandboxKeysSecret(older))
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatalf("a park is a status, not an error: %v", err)
	}
	if ready := readyOf(t, cl, newer); ready == nil || ready.Reason != reasonAnotherPlatformAgent {
		t.Fatalf("Ready = %+v, want the park", ready)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(newer), got); err != nil {
		t.Fatal(err)
	}
	c := meta.FindStatusCondition(got.Status.Conditions, singlePlatformAgentConditionType)
	if c == nil || c.Status != metav1.ConditionFalse || !strings.Contains(c.Message, older.Name) {
		t.Fatalf("SinglePlatformAgent on the parked agent = %+v, want False naming %s", c, older.Name)
	}
}
