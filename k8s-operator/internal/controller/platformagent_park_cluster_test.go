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
	"fmt"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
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
	if res.RequeueAfter != parkWindDownRequeue {
		t.Errorf("RequeueAfter = %v, want %v (the settle period)", res.RequeueAfter, parkWindDownRequeue)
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

// clusterParkObjects are one agent's workloads, RBAC, fences and quota, as
// its normal passes left them, for the cross-namespace wind-down tests.
type clusterParkObjects struct {
	gateway                                 *appsv1.Deployment
	job                                     *batchv1.Job
	pod                                     *corev1.Pod
	crb, minimalCRB, callout                *rbacv1.ClusterRoleBinding
	minimalRole                             *rbacv1.ClusterRole
	role                                    *rbacv1.Role
	local                                   *rbacv1.RoleBinding
	sessionFence, profileFence, egressFence *networkingv1.NetworkPolicy
	quota                                   *corev1.ResourceQuota
}

func clusterParkObjectsOf(a *agentv1alpha1.PlatformAgent, replicas int32) clusterParkObjects {
	key := a.Namespace + ":" + a.Name
	agentLabels := map[string]string{"kubeagents.x-k8s.io/agent-name": a.Name, "kubeagents.x-k8s.io/agent-namespace": a.Namespace}
	instance := map[string]string{"app.kubernetes.io/instance": instanceLabel(a.Namespace, a.Name), "app.kubernetes.io/part-of": "kube-agents"}
	gw := ownedDeployment(a, a.Name+"-gateway", replicas)
	return clusterParkObjects{
		gateway: gw,
		job:     &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: a.Name + "-bus-pin-1-1700000000", Namespace: a.Namespace, OwnerReferences: ownedBy(a)}},
		pod: &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: a.Name + "-gateway-abc", Namespace: a.Namespace,
			Labels: gw.Spec.Selector.MatchLabels}},
		crb:         &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:platform:" + key, Labels: agentLabels}},
		minimalCRB:  &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:minimal:" + key, Labels: instance}},
		minimalRole: &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:minimal:" + key, Labels: instance}},
		callout:     &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutClusterRoleBindingName(a), Labels: a2aLabels(a, "callout")}},
		role:        &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: a.Name + "-a2a-gateway", Namespace: a.Namespace, OwnerReferences: ownedBy(a)}},
		local: &rbacv1.RoleBinding{
			ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:local:" + key, Namespace: a.Namespace},
			Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: a.Name, Namespace: a.Namespace}},
		},
		sessionFence: &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aSessionNetpolName(a), Namespace: a.Namespace, OwnerReferences: ownedBy(a)}},
		profileFence: &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{
			Name: profileNetpolName(a), Namespace: profileNamespaceName(a),
			Labels: map[string]string{labelInstance: instanceLabel(a.Namespace, a.Name), a2aComponentLabel: profileNetpolComponent},
		}},
		egressFence: &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: agentEgressPolicyName(a), Namespace: a.Namespace, OwnerReferences: ownedBy(a)}},
		quota: &corev1.ResourceQuota{ObjectMeta: metav1.ObjectMeta{
			Name: profileQuotaName(a), Namespace: profileNamespaceName(a),
			Labels: map[string]string{labelInstance: instanceLabel(a.Namespace, a.Name), a2aComponentLabel: profileQuotaComponent},
		}},
	}
}

func (o clusterParkObjects) all() []client.Object {
	return []client.Object{o.gateway, o.job, o.pod, o.crb, o.minimalCRB, o.minimalRole, o.callout, o.role, o.local, o.sessionFence, o.profileFence, o.egressFence, o.quota}
}

// rbac is what a cross-namespace park removes once the pods are gone.
func (o clusterParkObjects) rbac() []client.Object {
	return []client.Object{o.crb, o.minimalCRB, o.minimalRole, o.callout, o.role, o.local}
}

// kept is what a cross-namespace park leaves: its namespaces' fences and
// quota.
func (o clusterParkObjects) kept() []client.Object {
	return []client.Object{o.sessionFence, o.profileFence, o.egressFence, o.quota}
}

func objectExists(t *testing.T, cl client.Client, obj client.Object) bool {
	t.Helper()
	fresh := obj.DeepCopyObject().(client.Object)
	return parkObjExists(t, cl, client.ObjectKeyFromObject(obj), fresh)
}

// assertUntouched fails for each of the active agent's objects that is gone
// or was written.
func assertUntouched(t *testing.T, cl client.Client, objs []client.Object, before map[string]string) {
	t.Helper()
	for _, obj := range objs {
		fresh := obj.DeepCopyObject().(client.Object)
		key := client.ObjectKeyFromObject(obj)
		if err := cl.Get(context.Background(), key, fresh); err != nil {
			t.Errorf("the active agent's %T %s is gone: %v", obj, key, err)
			continue
		}
		if rv := before[fmt.Sprintf("%T/%s", obj, key)]; rv != "" && fresh.GetResourceVersion() != rv {
			t.Errorf("the parked agent wrote the active agent's %T %s", obj, key)
		}
	}
}

func resourceVersions(t *testing.T, cl client.Client, objs []client.Object) map[string]string {
	t.Helper()
	rvs := map[string]string{}
	for _, obj := range objs {
		fresh := obj.DeepCopyObject().(client.Object)
		key := client.ObjectKeyFromObject(obj)
		if err := cl.Get(context.Background(), key, fresh); err != nil {
			t.Fatalf("seed %T %s: %v", obj, key, err)
		}
		rvs[fmt.Sprintf("%T/%s", obj, key)] = fresh.GetResourceVersion()
	}
	return rvs
}

// A newer agent parked by an older one in another namespace winds down: after
// the settle period it scales its workloads to zero and deletes its Jobs, and
// once its pods are gone its RBAC goes. Its namespace's fences and its profile
// quota stay. The older agent's workloads, RBAC, fences and quota, in its own
// namespace and cluster-wide, are untouched, though both agents share a name
// (the same agent-name label on their ClusterRoleBindings).
func TestAnAgentParkedInTheClusterWindsDownOnlyItsOwnObjects(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	mine, theirs := clusterParkObjectsOf(newer, 2), clusterParkObjectsOf(older, 1)
	objs := append([]client.Object{older}, append(mine.all(), theirs.all()...)...)
	r, cl := newSplitReconciler(t, newer, objs...)
	ctx := context.Background()
	activeBefore := resourceVersions(t, cl, theirs.all())
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }

	// The first parked pass writes the status and the guardrails alone.
	res, err := reconcileAgent(t, r, newer)
	if err != nil {
		t.Fatal(err)
	}
	if res.RequeueAfter != parkWindDownRequeue {
		t.Errorf("RequeueAfter = %v during the settle, want %v", res.RequeueAfter, parkWindDownRequeue)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, mine.gateway.Name); n != 2 {
		t.Fatalf("the first parked pass scaled before the settle period: %d", n)
	}

	now = now.Add(parkSettle + time.Second)
	if _, err := reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if n, d := deploymentReplicas(t, cl, newer.Namespace, mine.gateway.Name); n != 0 {
		t.Errorf("the parked agent's gateway is at %d replicas, want 0", n)
	} else if len(d.Spec.Template.Spec.Containers) != 1 {
		t.Error("the scale-down replaced the Deployment's template: it must patch spec.replicas alone")
	}
	if objectExists(t, cl, mine.job) {
		t.Error("the parked agent's Job is still there")
	}
	for _, obj := range mine.rbac() {
		if !objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %s went while its pods were still running", obj.GetName())
		}
	}
	if c := readyOf(t, cl, newer); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster || !strings.Contains(c.Message, "still terminating") {
		t.Errorf("Ready = %+v, want the cluster park saying pods are still terminating", c)
	}

	if err := cl.Delete(ctx, mine.pod); err != nil {
		t.Fatal(err)
	}
	if res, err = reconcileAgent(t, r, newer); err != nil {
		t.Fatal(err)
	}
	if res.RequeueAfter != parkRequeue {
		t.Errorf("RequeueAfter = %v once wound down, want %v", res.RequeueAfter, parkRequeue)
	}
	for _, obj := range mine.rbac() {
		if objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %T %s is still there", obj, obj.GetName())
		}
	}
	for _, obj := range mine.kept() {
		if !objectExists(t, cl, obj) {
			t.Errorf("the parked agent removed %T %s/%s: a cross-namespace park keeps its namespaces fenced", obj, obj.GetNamespace(), obj.GetName())
		}
	}
	assertUntouched(t, cl, theirs.all(), activeBefore)
	if c := readyOf(t, cl, newer); c == nil || !strings.Contains(c.Message, "keeps its network fences and profile quota") {
		t.Errorf("Ready doesn't say what the park keeps: %+v", c)
	}
}

// Two agents in namespaces "team" (agent "a-x") and "team-a" (agent "x")
// share an instance label ("team-a-x"). Parking the newer across namespaces
// deletes none of the older's ClusterRoles or ClusterRoleBindings, which the
// label sweeps select: each is deleted only under the parked agent's own
// namespace and name.
func TestAClusterParkSparesTheActiveAgentsRBACUnderASharedInstanceLabel(t *testing.T) {
	older := brokerPodAgent()
	older.Namespace, older.Name, older.UID = "team", "a-x", "uid-team-a-x"
	older.CreationTimestamp = metav1.NewTime(parkT0)
	newer := brokerPodAgent()
	newer.Namespace, newer.Name, newer.UID = "team-a", "x", "uid-team-a-x-newer"
	newer.CreationTimestamp = metav1.NewTime(parkT0.Add(10 * time.Minute))
	if instanceLabel(older.Namespace, older.Name) != instanceLabel(newer.Namespace, newer.Name) {
		t.Fatal("test setup: the two agents' instance labels differ")
	}
	mine, theirs := clusterParkObjectsOf(newer, 1), clusterParkObjectsOf(older, 1)
	objs := append([]client.Object{older}, append(mine.all(), theirs.all()...)...)
	r, cl := newSplitReconciler(t, newer, objs...)
	activeBefore := resourceVersions(t, cl, theirs.all())
	if err := cl.Delete(context.Background(), mine.pod); err != nil {
		t.Fatal(err)
	}
	windDownPasses(t, r, newer, 2)
	if c := readyOf(t, cl, newer); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster {
		t.Fatalf("Ready = %+v, want the cluster park", c)
	}
	for _, obj := range []client.Object{mine.minimalCRB, mine.minimalRole} {
		if objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %T %s is still there", obj, obj.GetName())
		}
	}
	assertUntouched(t, cl, theirs.all(), activeBefore)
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

// A namespace whose agent is parked by an older one in another namespace has
// no active agent: activeAgent answers nil there and the older agent in its
// own namespace, the schedule submitter finds no agent there, and the pollers
// poll the cluster's active agent alone.
func TestANamespaceParkedAcrossTheClusterHasNoActiveAgent(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	// The older agent's gateway is rendered, so a runner rule that skipped
	// the namespace check would list it in the parked namespace.
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append([]client.Object{newer, older}, renderedGateway(older)...)...).Build()
	ctx := context.Background()
	if got, err := activeAgent(ctx, reader, newer.Namespace); err != nil || got != nil {
		t.Errorf("activeAgent(%s) = %v, %v; want none: its agent is parked", newer.Namespace, got, err)
	}
	if got, err := activeAgent(ctx, reader, older.Namespace); err != nil || got == nil || got.UID != older.UID {
		t.Errorf("activeAgent(%s) = %v, %v; want the older agent", older.Namespace, got, err)
	}
	if got, err := newNATSScheduleSubmitter(nil, reader).agentFor(ctx, newer.Namespace); err == nil && got != nil {
		t.Errorf("the schedule submitter found agent %s/%s in a parked namespace", got.Namespace, got.Name)
	}
	keys := activeAgentKeys([]agentv1alpha1.PlatformAgent{*newer, *older})
	if len(keys) != 1 || !keys[client.ObjectKeyFromObject(older)] {
		t.Errorf("activeAgentKeys = %v, want the older agent alone", keys)
	}
	if !isClusterActiveAgent(older, []agentv1alpha1.PlatformAgent{*newer, *older}) || isClusterActiveAgent(newer, []agentv1alpha1.PlatformAgent{*newer, *older}) {
		t.Error("isClusterActiveAgent doesn't pick the older agent alone")
	}
	usernames, _, err := scheduleRunnersFor(ctx, reader, newer.Namespace)
	if err != nil || len(usernames) != 0 {
		t.Errorf("scheduleRunnersFor(%s) = %v, %v; want no runner in a parked namespace", newer.Namespace, usernames, err)
	}
}

// A parked agent's namespace binds no AgentProfile, however many it holds.
func TestAnAgentParkedInTheClusterBindsNoProfiles(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	profile := testAgentProfile(newer.Namespace, "helpers")
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(newer, older, &profile).Build()
	got, err := boundAgentProfiles(context.Background(), reader, newer, false)
	if err != nil || len(got) != 0 {
		t.Errorf("boundAgentProfiles = %d profiles, %v; want none for a parked agent", len(got), err)
	}
}

// Promotion re-binds without a resync: a PlatformAgent event in one namespace
// re-queues the profiles and schedules of every namespace holding an agent,
// since any agent's create or delete can move the cluster's active agent.
func TestAPlatformAgentEventRequeuesEveryAgentNamespace(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	sched := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: "nightly", Namespace: newer.Namespace}}
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(newer, older, sched).Build()
	ctx := context.Background()
	got := platformAgentNamespaces(ctx, cl, older.Namespace)
	if len(got) != 2 || got[0] != older.Namespace || got[1] != newer.Namespace {
		t.Errorf("platformAgentNamespaces = %v, want [%s %s]", got, older.Namespace, newer.Namespace)
	}
	// The older agent is deleted: its event re-queues the parked agent's
	// schedules, in another namespace.
	r := &AgentScheduleReconciler{Client: cl}
	reqs := r.schedulesInNamespace(ctx, older)
	found := false
	for _, req := range reqs {
		if req.Namespace == newer.Namespace && req.Name == sched.Name {
			found = true
		}
	}
	if !found {
		t.Errorf("an event on %s/%s re-queued %v; want %s/%s too", older.Namespace, older.Name, reqs, newer.Namespace, sched.Name)
	}
	// A deleted agent's namespace is still re-queued, though the list no
	// longer holds it.
	if err := cl.Delete(ctx, older); err != nil {
		t.Fatal(err)
	}
	if got := platformAgentNamespaces(ctx, cl, older.Namespace); len(got) != 2 || got[0] != older.Namespace {
		t.Errorf("after the delete, platformAgentNamespaces = %v; want the event's namespace first", got)
	}
}

// A Tier event re-queues the schedules of its own namespace alone: only a
// PlatformAgent's create or delete can move the cluster's active agent.
func TestATierEventRequeuesOnlyItsNamespacesSchedules(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	mine := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: "nightly", Namespace: older.Namespace}}
	other := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: "nightly", Namespace: newer.Namespace}}
	tier := &agentv1alpha1.Tier{ObjectMeta: metav1.ObjectMeta{Name: "unattended", Namespace: older.Namespace}}
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(newer, older, mine, other, tier).Build()
	r := &AgentScheduleReconciler{Client: cl}
	reqs := r.schedulesInNamespace(context.Background(), tier)
	if len(reqs) != 1 || reqs[0].Namespace != mine.Namespace || reqs[0].Name != mine.Name {
		t.Errorf("a Tier event in %s re-queued %v; want %s/%s alone", tier.Namespace, reqs, mine.Namespace, mine.Name)
	}
}

// An agent parked across the cluster leaves alone an object it controls whose
// name a newer agent in its own namespace also renders (agents "x" and
// "x-a2a" both render "x-a2a-gateway"), as a park in its own namespace does:
// the shared-name guard (parkedAgentMayTouch) covers the agents parked behind
// it. Its other workloads still wind down.
func TestAClusterParkKeepsTheSharedNameGuardForItsNamespace(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	sibling := brokerPodAgent()
	sibling.Namespace, sibling.Name, sibling.UID = newer.Namespace, newer.Name+"-a2a", "uid-team-b-sibling"
	sibling.CreationTimestamp = metav1.NewTime(parkT0.Add(20 * time.Minute))
	shared := ownedDeployment(newer, newer.Name+"-a2a-gateway", 1)
	if !agentRendersName(newer, shared.Name) || !agentRendersName(sibling, shared.Name) {
		t.Fatalf("test setup: %s isn't a name both agents render", shared.Name)
	}
	mine := clusterParkObjectsOf(newer, 2)
	objs := append([]client.Object{older, sibling, shared}, mine.all()...)
	r, cl := newSplitReconciler(t, newer, objs...)
	if err := cl.Delete(context.Background(), mine.pod); err != nil {
		t.Fatal(err)
	}
	windDownPasses(t, r, newer, 2)
	if c := readyOf(t, cl, newer); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster {
		t.Fatalf("Ready = %+v, want the cluster park", c)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, mine.gateway.Name); n != 0 {
		t.Errorf("the parked agent's own gateway is at %d replicas, want 0", n)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, shared.Name); n != 1 {
		t.Errorf("the shared-name Deployment %s is at %d replicas: the guard must leave it alone", shared.Name, n)
	}
}

// A guardrail write that keeps failing doesn't hold the wind-down back: the
// parked agent still scales to zero and, once its pods are gone, loses its
// RBAC, and each pass returns the guardrail error with a zero Result.
func TestAClusterParkWindsDownThroughAFailingGuardrailWrite(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	mine := clusterParkObjectsOf(newer, 2)
	scheme := setupScheme()
	ssa := ssaApplyInterceptor()
	refused := func(obj client.Object) error {
		if _, ok := obj.(*networkingv1.NetworkPolicy); ok && obj.GetNamespace() == newer.Namespace {
			return fmt.Errorf("admission refused NetworkPolicy %s", obj.GetName())
		}
		return nil
	}
	all := append([]client.Object{newer, older, shellSandboxKeysSecret(newer)}, mine.all()...)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(all...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{
			Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
				if err := refused(obj); err != nil {
					return err
				}
				return c.Create(ctx, obj, opts...)
			},
			Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
				if err := refused(obj); err != nil {
					return err
				}
				return c.Update(ctx, obj, opts...)
			},
			Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
				if err := refused(obj); err != nil {
					return err
				}
				return ssa.Patch(ctx, c, obj, patch, opts...)
			},
		}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := cl.Delete(context.Background(), mine.pod); err != nil {
		t.Fatal(err)
	}
	now := parkT0.Add(24 * time.Hour)
	r.nowFn = func() time.Time { return now }
	var lastErr error
	for pass := 0; pass < 3; pass++ {
		var res ctrl.Result
		res, lastErr = reconcileAgent(t, r, newer)
		if lastErr != nil && !res.IsZero() {
			t.Errorf("pass %d returned %+v with its error; controller-runtime ignores a Result returned with an error", pass, res)
		}
		now = now.Add(parkSettle + time.Second)
	}
	if lastErr == nil || !strings.Contains(lastErr.Error(), "admission refused") {
		t.Errorf("the pass returned %v, want the guardrail error", lastErr)
	}
	if n, _ := deploymentReplicas(t, cl, newer.Namespace, mine.gateway.Name); n != 0 {
		t.Errorf("the parked agent's gateway is at %d replicas behind a failing guardrail write, want 0", n)
	}
	for _, obj := range mine.rbac() {
		if objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %T %s is still there behind a failing guardrail write", obj, obj.GetName())
		}
	}
}

// The namespace park's message says so when the namespace's oldest agent is
// itself parked in the cluster: deleting it leaves this one parked, not
// active.
func TestTheNamespaceParkMessageNamesAClusterPark(t *testing.T) {
	older, nsOldest := clusterParkPair("team-b")
	newest := nsOldest.DeepCopy()
	newest.Name, newest.UID = "later", "uid-later"
	newest.CreationTimestamp = metav1.NewTime(parkT0.Add(time.Hour))
	if msg := parkedMessage(newest, nsOldest, nsOldest); !strings.Contains(msg, "It becomes the active agent when "+nsOldest.Name+" is deleted.") {
		t.Errorf("with the namespace's oldest the cluster's active agent: %q", msg)
	}
	msg := parkedMessage(newest, nsOldest, older)
	if strings.Contains(msg, "It becomes the active agent") || !strings.Contains(msg, "is itself parked behind the cluster's active agent "+platformAgentKey(older)) {
		t.Errorf("with the namespace's oldest parked in the cluster: %q", msg)
	}
}

// warmPool is a warm-pool Deployment of agent's in its profile namespace, as
// the pool render leaves it: no owner reference, the agent's labels and the
// worker component, and one running pod.
func warmPool(agent *agentv1alpha1.PlatformAgent, name string, replicas int32) (*appsv1.Deployment, *corev1.Pod) {
	d := ownedDeployment(agent, name, replicas)
	d.Namespace, d.OwnerReferences = profileNamespaceName(agent), nil
	d.Labels = a2aLabels(agent, agentProfileWorkerComponent)
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name + "-abc", Namespace: d.Namespace, Labels: d.Spec.Selector.MatchLabels}}
	return d, pod
}

// A cluster park scales the parked agent's warm pools in its profile
// namespace to zero, and its RBAC stays until their pods are gone too: the
// workers hold bus and broker credentials. A pool there without its labels,
// and the active agent's pool in its own profile namespace, keep their
// replicas.
func TestAClusterParkScalesItsWarmPoolsAndWaitsForTheirPods(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	mine, theirs := clusterParkObjectsOf(newer, 1), clusterParkObjectsOf(older, 1)
	pool, poolPod := warmPool(newer, "test-agent-pool-helpers", 2)
	activePool, activePoolPod := warmPool(older, "test-agent-pool-helpers", 3)
	stranger, _ := warmPool(newer, "someone-elses-pool", 1)
	stranger.Labels = map[string]string{a2aComponentLabel: agentProfileWorkerComponent}
	objs := append([]client.Object{older, pool, poolPod, activePool, activePoolPod, stranger}, append(mine.all(), theirs.all()...)...)
	r, cl := newSplitReconciler(t, newer, objs...)
	activeBefore := resourceVersions(t, cl, append(theirs.all(), activePool, activePoolPod))
	if err := cl.Delete(context.Background(), mine.pod); err != nil {
		t.Fatal(err)
	}
	windDownPasses(t, r, newer, 2)
	if n, _ := deploymentReplicas(t, cl, pool.Namespace, pool.Name); n != 0 {
		t.Errorf("the parked agent's warm pool is at %d replicas, want 0", n)
	}
	if n, _ := deploymentReplicas(t, cl, stranger.Namespace, stranger.Name); n != 1 {
		t.Errorf("a pool without the parked agent's labels was scaled to %d", n)
	}
	for _, obj := range mine.rbac() {
		if !objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %T %s went while a warm-pool pod was still running", obj, obj.GetName())
		}
	}
	if c := readyOf(t, cl, newer); c == nil || !strings.Contains(c.Message, "1 of its pods are still terminating") {
		t.Errorf("Ready = %+v, want the warm-pool pod counted as still terminating", c)
	}

	if err := cl.Delete(context.Background(), poolPod); err != nil {
		t.Fatal(err)
	}
	windDownPasses(t, r, newer, 1)
	for _, obj := range mine.rbac() {
		if objectExists(t, cl, obj) {
			t.Errorf("the parked agent's %T %s is still there once its warm pool is gone", obj, obj.GetName())
		}
	}
	assertUntouched(t, cl, append(theirs.all(), activePool, activePoolPod), activeBefore)
}

// A sibling parked behind a cluster-parked agent in its namespace, whose
// namespace-and-name string shares its first 63 characters, carries the same
// instance label: the cluster-parked agent leaves a pool either could own.
func TestAClusterParkLeavesAPoolASiblingsLabelsAlsoMatch(t *testing.T) {
	older, newer := clusterParkPair("team-b")
	long := strings.Repeat("a", 60)
	newer.Name = long + "-x"
	sibling := newer.DeepCopy()
	sibling.Name, sibling.UID = long+"-y", "uid-team-b-sibling"
	sibling.CreationTimestamp = metav1.NewTime(parkT0.Add(20 * time.Minute))
	if instanceLabel(newer.Namespace, newer.Name) != instanceLabel(sibling.Namespace, sibling.Name) {
		t.Fatal("test setup: the two agents' instance labels differ")
	}
	pool, poolPod := warmPool(sibling, "agentprofile-helpers-standard", 2)
	r, cl := newSplitReconciler(t, newer, older, sibling, pool, poolPod)
	windDownPasses(t, r, newer, 2)
	if c := readyOf(t, cl, newer); c == nil || c.Reason != reasonAnotherPlatformAgentInCluster {
		t.Fatalf("Ready = %+v, want the cluster park", c)
	}
	if n, _ := deploymentReplicas(t, cl, pool.Namespace, pool.Name); n != 2 {
		t.Errorf("the cluster-parked agent scaled a pool its labels can't tell from its sibling's to %d", n)
	}
}
