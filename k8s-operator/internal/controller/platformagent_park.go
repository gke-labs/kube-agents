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
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator runs one PlatformAgent per namespace (#9261). A newer agent in
// a namespace that already holds an older one is parked: it renders nothing,
// nothing else in the operator sees it (activeAgentOf), and it winds down what
// it already runs, acting on its own objects alone. It never writes to, or
// acts on, the active agent or its objects. When the older agent is gone, the
// parked one is the active agent and its normal pass renders it again.

const (
	// reasonAnotherPlatformAgent is Ready's reason on a parked agent.
	reasonAnotherPlatformAgent = "AnotherPlatformAgentInNamespace"
	// parkRequeue is how often a parked agent looks again. A PlatformAgent
	// deletion also enqueues every agent in its namespace
	// (enqueueAgentsInNamespace), so promotion doesn't wait for it.
	parkRequeue = 30 * time.Second
	// parkWindDownRequeue is the look-again while its pods are terminating.
	parkWindDownRequeue = 10 * time.Second
	// parkSettle is how long a newly parked agent waits before it scales or
	// deletes anything. Two agents that both rendered before this release can
	// each have applied a name the other also renders, and the controller
	// owner reference on such an object is whichever applied last. The active
	// agent's own passes in this window re-apply every name it renders and
	// take those back, so the parked agent doesn't wind down an object the
	// active agent runs. The shared-name guard (parkedAgentMayTouch) is the
	// second check.
	parkSettle = 60 * time.Second
)

// parkIfNotActive parks agent when an older PlatformAgent shares its
// namespace, and reports whether it did. The list is read uncached. A failed
// list is an error, not a park: no Degraded status, no wind-down, nothing
// deleted; the guardrails are reconciled first only when the cached list says
// this agent is the active one, so a parked agent's guardrail pass, which can
// write names the active agent also renders, never runs on a guess.
func (r *PlatformAgentReconciler) parkIfNotActive(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, ctrl.Result, error) {
	var agents agentv1alpha1.PlatformAgentList
	if err := r.a2aReader().List(ctx, &agents, client.InNamespace(agent.Namespace)); err != nil {
		var cached agentv1alpha1.PlatformAgentList
		if cerr := r.List(ctx, &cached, client.InNamespace(agent.Namespace)); cerr == nil && isActiveAgent(agent, cached.Items) {
			if gerr := r.reconcileAgentNetworkGuardrails(ctx, agent); gerr != nil {
				logf.FromContext(ctx).Error(gerr, "could not reconcile the network guardrails after a failed PlatformAgent list")
			}
		}
		return true, ctrl.Result{}, fmt.Errorf("list the PlatformAgents in namespace %s to find the active one: %w", agent.Namespace, err)
	}
	if isActiveAgent(agent, agents.Items) {
		r.forgetParked(agent.UID)
		return false, ctrl.Result{}, nil
	}
	active := activeAgentOf(agents.Items)
	others := make([]agentv1alpha1.PlatformAgent, 0, len(agents.Items))
	for i := range agents.Items {
		if agents.Items[i].UID != agent.UID || agents.Items[i].Name != agent.Name {
			others = append(others, agents.Items[i])
		}
	}
	msg := parkedMessage(agent, active)
	logf.FromContext(ctx).Info(msg)

	// The wind-down waits parkSettle from the first pass that found this
	// agent parked, so that pass writes the status and nothing else.
	settled := r.clockNow().Sub(r.markParked(agent.UID)) >= parkSettle
	podsLeft := 0
	var windErr error
	if settled {
		podsLeft, windErr = r.windDownParkedAgent(ctx, agent, others)
		if windErr == nil && podsLeft == 0 {
			windErr = r.removeParkedAgentGrants(ctx, agent, active, others)
		}
	}
	if podsLeft > 0 {
		msg += fmt.Sprintf(" %d of its pods are still terminating.", podsLeft)
	}
	if err := r.updateStatusDegraded(ctx, agent, reasonAnotherPlatformAgent, msg, brokerNotReconciled); err != nil {
		return true, ctrl.Result{}, err
	}
	if windErr != nil {
		return true, ctrl.Result{}, windErr
	}
	if !settled || podsLeft > 0 {
		return true, ctrl.Result{RequeueAfter: parkWindDownRequeue}, nil
	}
	return true, ctrl.Result{RequeueAfter: parkRequeue}, nil
}

// parkedMessage says which agent is active and what this one does, and names
// a terminating active agent's finalizers: until they clear, this one stays
// parked and the namespace's profiles and schedules stall with the active one.
func parkedMessage(agent, active *agentv1alpha1.PlatformAgent) string {
	msg := fmt.Sprintf("PlatformAgent %s is the active agent in namespace %s, created before this one; the operator runs one PlatformAgent per namespace, so this one renders nothing and scales what it already runs to zero. It becomes the active agent when %s is deleted, or delete this one.",
		active.Name, agent.Namespace, active.Name)
	if !active.DeletionTimestamp.IsZero() {
		msg += fmt.Sprintf(" %s is being deleted and is waiting on finalizers %s.", active.Name, strings.Join(active.Finalizers, ", "))
	}
	return msg
}

// parkedAgentMayTouch reports whether a parked agent may act on obj: it
// controls obj (controller owner reference, by UID), obj's name is one of its
// own (its name, or its name and a dash), and no other agent in the namespace
// could render that name too (another agent's name, or that name and a dash,
// as a prefix: agents "x" and "x-a2a" both render "x-a2a-gateway"). An object
// another agent also renders is left alone, whoever controls it now.
func parkedAgentMayTouch(obj metav1.Object, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) bool {
	if !metav1.IsControlledBy(obj, agent) {
		return false
	}
	name := obj.GetName()
	if name != agent.Name && !strings.HasPrefix(name, agent.Name+"-") {
		return false
	}
	for i := range others {
		if name == others[i].Name || strings.HasPrefix(name, others[i].Name+"-") {
			return false
		}
	}
	return true
}

// windDownParkedAgent scales to zero every Deployment and StatefulSet the
// parked agent may touch, deletes its Jobs, and returns how many pods of
// those workloads are left. The scale is a merge patch of spec.replicas
// alone, never a server-side apply under the operator's field manager, which
// would drop every other field that manager owns. When the agent is the active
// one again its normal apply, which owns replicas, takes them back.
func (r *PlatformAgentReconciler) windDownParkedAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) (int, error) {
	pods := 0
	var deployments appsv1.DeploymentList
	if err := r.List(ctx, &deployments, client.InNamespace(agent.Namespace)); err != nil {
		return 0, fmt.Errorf("list Deployments to wind down parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range deployments.Items {
		d := &deployments.Items[i]
		if !parkedAgentMayTouch(d, agent, others) {
			continue
		}
		if err := r.scaleToZero(ctx, d, d.Spec.Replicas); err != nil {
			return 0, err
		}
		n, err := r.podsSelectedBy(ctx, agent.Namespace, d.Spec.Selector)
		if err != nil {
			return 0, err
		}
		pods += n
	}
	var statefulSets appsv1.StatefulSetList
	if err := r.List(ctx, &statefulSets, client.InNamespace(agent.Namespace)); err != nil {
		return 0, fmt.Errorf("list StatefulSets to wind down parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range statefulSets.Items {
		s := &statefulSets.Items[i]
		if !parkedAgentMayTouch(s, agent, others) {
			continue
		}
		if err := r.scaleToZero(ctx, s, s.Spec.Replicas); err != nil {
			return 0, err
		}
		n, err := r.podsSelectedBy(ctx, agent.Namespace, s.Spec.Selector)
		if err != nil {
			return 0, err
		}
		pods += n
	}
	var jobs batchv1.JobList
	if err := r.List(ctx, &jobs, client.InNamespace(agent.Namespace)); err != nil {
		return 0, fmt.Errorf("list Jobs to wind down parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range jobs.Items {
		j := &jobs.Items[i]
		if !parkedAgentMayTouch(j, agent, others) || !j.DeletionTimestamp.IsZero() {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, j, client.PropagationPolicy(metav1.DeletePropagationBackground))); err != nil {
			return 0, fmt.Errorf("delete Job %s of parked PlatformAgent %s: %w", j.Name, agent.Name, err)
		}
	}
	return pods, nil
}

// scaleToZero merge-patches obj's spec.replicas to 0 when it isn't already.
func (r *PlatformAgentReconciler) scaleToZero(ctx context.Context, obj client.Object, replicas *int32) error {
	if replicas != nil && *replicas == 0 {
		return nil
	}
	patch := client.RawPatch(types.MergePatchType, []byte(`{"spec":{"replicas":0}}`))
	if err := client.IgnoreNotFound(r.Patch(ctx, obj, patch)); err != nil {
		return fmt.Errorf("scale %s to zero: %w", obj.GetName(), err)
	}
	return nil
}

// podsSelectedBy counts the pods selector matches in namespace.
func (r *PlatformAgentReconciler) podsSelectedBy(ctx context.Context, namespace string, selector *metav1.LabelSelector) (int, error) {
	if selector == nil {
		return 0, nil
	}
	sel, err := metav1.LabelSelectorAsSelector(selector)
	if err != nil || sel.Empty() {
		return 0, nil
	}
	var pods corev1.PodList
	if err := r.podReader().List(ctx, &pods, client.InNamespace(namespace), client.MatchingLabelsSelector{Selector: sel}); err != nil {
		return 0, fmt.Errorf("list pods to wind down: %w", err)
	}
	return len(pods.Items), nil
}

// removeParkedAgentGrants deletes, once its pods are gone, the grants and
// fences the parked agent rendered before it was parked: its cluster RBAC and
// its kubeagents:local and kubeagents:leader pairs (cleanupAgentRBAC, which
// matches each by this agent's full name), every other Role and RoleBinding it
// controls, its session fence, and its profile fence. Each is its own: matched
// by owner UID and a name only it renders, or by its full name. The active
// agent keeps its own grants and fences, which are separate objects.
func (r *PlatformAgentReconciler) removeParkedAgentGrants(ctx context.Context, agent, active *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) error {
	if err := r.cleanupAgentRBAC(ctx, agent, true); err != nil {
		return err
	}
	var roles rbacv1.RoleList
	if err := r.List(ctx, &roles, client.InNamespace(agent.Namespace)); err != nil {
		return fmt.Errorf("list Roles of parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range roles.Items {
		if parkedAgentMayTouch(&roles.Items[i], agent, others) {
			if err := client.IgnoreNotFound(r.Delete(ctx, &roles.Items[i])); err != nil {
				return fmt.Errorf("delete Role %s of parked PlatformAgent %s: %w", roles.Items[i].Name, agent.Name, err)
			}
		}
	}
	var bindings rbacv1.RoleBindingList
	if err := r.List(ctx, &bindings, client.InNamespace(agent.Namespace)); err != nil {
		return fmt.Errorf("list RoleBindings of parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range bindings.Items {
		if parkedAgentMayTouch(&bindings.Items[i], agent, others) {
			if err := client.IgnoreNotFound(r.Delete(ctx, &bindings.Items[i])); err != nil {
				return fmt.Errorf("delete RoleBinding %s of parked PlatformAgent %s: %w", bindings.Items[i].Name, agent.Name, err)
			}
		}
	}
	// The session fence selects every session pod in the namespace, so a
	// parked agent's widens the active agent's: removed once its own session
	// pods are gone, and only while the active agent's own session fence is
	// in place. NetworkPolicy is default-allow, so removing the only policy
	// selecting the namespace's session pods would leave them unfenced.
	activeSessionFence := types.NamespacedName{Namespace: active.Namespace, Name: a2aSessionNetpolName(active)}
	if r.fenceInPlace(ctx, activeSessionFence) {
		var fence networkingv1.NetworkPolicy
		key := types.NamespacedName{Namespace: agent.Namespace, Name: a2aSessionNetpolName(agent)}
		if err := r.Get(ctx, key, &fence); err == nil {
			if parkedAgentMayTouch(&fence, agent, others) {
				if err := client.IgnoreNotFound(r.Delete(ctx, &fence)); err != nil {
					return fmt.Errorf("delete session fence %s of parked PlatformAgent %s: %w", key.Name, agent.Name, err)
				}
			}
		} else if !apierrors.IsNotFound(err) {
			return fmt.Errorf("read session fence %s: %w", key, err)
		}
	}
	return r.deleteParkedProfileFence(ctx, agent, active, others)
}

// fenceInPlace reports whether the NetworkPolicy at key exists and isn't
// being deleted. Any read error reads as not in place, so the caller keeps
// the policy it would have removed (fail closed) and tries again next pass.
func (r *PlatformAgentReconciler) fenceInPlace(ctx context.Context, key types.NamespacedName) bool {
	var np networkingv1.NetworkPolicy
	if err := r.Get(ctx, key, &np); err != nil {
		return false
	}
	return np.DeletionTimestamp.IsZero()
}

// deleteParkedProfileFence deletes the agent's profile fence, which selects
// every pod in the profile namespace and so widens the active agent's. It
// carries no owner reference (the profile namespace is a different
// namespace), so it is matched by its name and this agent's own labels. On
// a lone agent's deletion the fence is left for the chart's uninstall
// (removeProfileQuotaOnDeletion); here it goes only while the active agent's
// own profile fence is in place in the profile namespace, so the namespace is
// never left with no fence. On any doubt it is kept.
func (r *PlatformAgentReconciler) deleteParkedProfileFence(ctx context.Context, agent, active *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) error {
	if len(others) == 0 || active == nil {
		return nil
	}
	if !r.fenceInPlace(ctx, types.NamespacedName{Namespace: profileNamespaceName(active), Name: profileNetpolName(active)}) {
		return nil
	}
	var fence networkingv1.NetworkPolicy
	key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}
	if err := r.Get(ctx, key, &fence); err != nil {
		if apierrors.IsNotFound(err) || meta.IsNoMatchError(err) {
			return nil
		}
		return fmt.Errorf("read profile fence %s: %w", key, err)
	}
	for i := range others {
		if key.Name == profileNetpolName(&others[i]) {
			return nil
		}
	}
	if fence.Labels[labelInstance] != instanceLabel(agent.Namespace, agent.Name) {
		return nil
	}
	if err := client.IgnoreNotFound(r.Delete(ctx, &fence)); err != nil {
		return fmt.Errorf("delete profile fence %s of parked PlatformAgent %s: %w", key, agent.Name, err)
	}
	return nil
}

// markParked records the first time agent was found parked and returns it.
func (r *PlatformAgentReconciler) markParked(uid types.UID) time.Time {
	r.parkedMu.Lock()
	defer r.parkedMu.Unlock()
	if r.parkedSince == nil {
		r.parkedSince = map[types.UID]time.Time{}
	}
	since, ok := r.parkedSince[uid]
	if !ok {
		since = r.clockNow()
		r.parkedSince[uid] = since
	}
	return since
}

// forgetParked drops agent's park record: it is the active one, or gone.
func (r *PlatformAgentReconciler) forgetParked(uid types.UID) {
	r.parkedMu.Lock()
	defer r.parkedMu.Unlock()
	delete(r.parkedSince, uid)
}

// deleteProfileFenceBesideAnotherAgent deletes agent's profile fence on its
// deletion when another PlatformAgent remains in the namespace and that
// agent's own profile fence is in place (deleteParkedProfileFence's terms).
// A failed list keeps the fence.
func (r *PlatformAgentReconciler) deleteProfileFenceBesideAnotherAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	var agents agentv1alpha1.PlatformAgentList
	if err := r.a2aReader().List(ctx, &agents, client.InNamespace(agent.Namespace)); err != nil {
		logf.FromContext(ctx).Info("could not list the namespace's PlatformAgents; keeping this agent's profile fence", "error", err.Error())
		return nil
	}
	others := make([]agentv1alpha1.PlatformAgent, 0, len(agents.Items))
	for i := range agents.Items {
		if agents.Items[i].UID != agent.UID || agents.Items[i].Name != agent.Name {
			others = append(others, agents.Items[i])
		}
	}
	return r.deleteParkedProfileFence(ctx, agent, activeAgentOf(others), others)
}
