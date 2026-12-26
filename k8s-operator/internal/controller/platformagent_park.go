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

// The operator runs one PlatformAgent per cluster (active_agent.go), and the
// namespace rule (#9261) parks first: a newer agent in a namespace that
// already holds an older one is parked here: it renders nothing,
// nothing else in the operator sees it (activeAgentOf), and it winds down what
// it already runs, acting on its own objects alone. It never writes to, or
// acts on, the active agent or its objects. When the older agent is gone, the
// parked one is the active agent and its normal pass renders it again.

const (
	// reasonAnotherPlatformAgent is Ready's reason on a parked agent, one of
	// agentv1alpha1.PlatformAgentParkedReasons(), which the MCP bridge's copy
	// is checked against.
	reasonAnotherPlatformAgent = agentv1alpha1.PlatformAgentParkedInNamespace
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
// namespace, or, failing that, when an older one exists anywhere in the
// cluster (parkInCluster), and reports whether it did. The list is read
// uncached, across the cluster. A failed list is an error, not a park: no
// Degraded status, no wind-down, nothing deleted; the guardrails are
// reconciled first only when the cached list says this agent is the active
// one of its namespace, so a parked agent's guardrail pass, which can write
// names the active agent also renders, never runs on a guess.
func (r *PlatformAgentReconciler) parkIfNotActive(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, ctrl.Result, error) {
	var all agentv1alpha1.PlatformAgentList
	if err := r.a2aReader().List(ctx, &all); err != nil {
		var cached agentv1alpha1.PlatformAgentList
		if cerr := r.List(ctx, &cached, client.InNamespace(agent.Namespace)); cerr == nil && isActiveAgent(agent, cached.Items) {
			if gerr := r.reconcileAgentNetworkGuardrails(ctx, agent); gerr != nil {
				logf.FromContext(ctx).Error(gerr, "could not reconcile the network guardrails after a failed PlatformAgent list")
			}
		}
		return true, ctrl.Result{}, fmt.Errorf("list the cluster's PlatformAgents to find the active one: %w", err)
	}
	var agents agentv1alpha1.PlatformAgentList
	for i := range all.Items {
		if all.Items[i].Namespace == agent.Namespace {
			agents.Items = append(agents.Items, all.Items[i])
		}
	}
	if isActiveAgent(agent, agents.Items) {
		r.removeStaleProfileFences(ctx, agent, agents.Items)
		if active := clusterActiveAgentOf(all.Items); active != nil && !sameAgent(active, agent) {
			// Agents parked behind this one in its namespace, for the
			// shared-name guard of its wind-down.
			var inNamespace []agentv1alpha1.PlatformAgent
			for i := range agents.Items {
				if !sameAgent(&agents.Items[i], agent) {
					inNamespace = append(inNamespace, agents.Items[i])
				}
			}
			return r.parkInCluster(ctx, agent, active, inNamespace)
		}
		r.forgetParked(agent.UID)
		return false, ctrl.Result{}, nil
	}
	active := activeAgentOf(agents.Items)
	if active == nil {
		// The uncached list doesn't hold this agent: it was deleted after
		// the cached read that started this pass. Nothing to park.
		return false, ctrl.Result{}, nil
	}
	others := make([]agentv1alpha1.PlatformAgent, 0, len(agents.Items))
	for i := range agents.Items {
		if agents.Items[i].UID != agent.UID || agents.Items[i].Name != agent.Name {
			others = append(others, agents.Items[i])
		}
	}
	msg := parkedMessage(agent, active, clusterActiveAgentOf(all.Items))
	logf.FromContext(ctx).Info(msg)

	// The wind-down waits parkSettle from the first pass that found this
	// agent parked, so that pass writes the status and nothing else.
	settled := r.clockNow().Sub(r.markParked(agent.UID)) >= parkSettle
	podsLeft := 0
	var windErr error
	if settled {
		// Its profile quota caps the whole profile namespace, the active
		// agent's profiles included: removed on park, by its own name and
		// labels.
		if parkedAgentOwnsName(profileQuotaName(agent), agent, others) {
			windErr = r.deleteProfileQuota(ctx, agent)
		}
	}
	if settled && windErr == nil {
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
//
// When the namespace's oldest agent is itself parked by the cluster's active
// agent, clusterActive, in another namespace, it says so: deleting the
// namespace's oldest then leaves this one parked in the cluster, not active.
func parkedMessage(agent, active, clusterActive *agentv1alpha1.PlatformAgent) string {
	becomes := fmt.Sprintf("It becomes the active agent when %s is deleted.", active.Name)
	if clusterActive != nil && !sameAgent(clusterActive, active) {
		becomes = fmt.Sprintf("%s is itself parked behind the cluster's active agent %s, so this one stays parked when %s is deleted, unless no older agent remains.",
			active.Name, platformAgentKey(clusterActive), active.Name)
	}
	msg := fmt.Sprintf("PlatformAgent %s is the oldest agent in namespace %s, created before this one; the operator runs one PlatformAgent per cluster and parks a newer one beside an older one in its namespace, so this one renders nothing and scales what it already runs to zero. %s Deleting this one is also safe unless the two agents' namespace-and-name strings share their first 63 characters (#9512).",
		active.Name, agent.Namespace, becomes)
	if !active.DeletionTimestamp.IsZero() {
		msg += fmt.Sprintf(" %s is being deleted and is waiting on finalizers %s.", active.Name, strings.Join(active.Finalizers, ", "))
	}
	return msg
}

// parkedAgentMayTouch reports whether a parked agent may act on obj: it
// controls obj (controller owner reference, by UID), and no other agent in
// the namespace renders that exact name (agentRendersName: agents "x" and "x-a2a" both
// render "x-a2a-gateway"; agents "kube-agents" and "kube-agents-2" share no
// name). An object another agent also renders is left alone, whoever
// controls it now.
func parkedAgentMayTouch(obj metav1.Object, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) bool {
	if !metav1.IsControlledBy(obj, agent) {
		return false
	}
	// Controlled by UID is ownership. No prefix test on the name: some
	// helpers shorten the agent's name to fit 63 characters
	// (a2aKVCompactJobName, busMigrationWorkloadName), and their objects are
	// still this agent's. A name another agent also renders stays skipped.
	return !anotherAgentRendersName(obj.GetName(), others)
}

// anotherAgentRendersName reports whether any of others renders name.
func anotherAgentRendersName(name string, others []agentv1alpha1.PlatformAgent) bool {
	for i := range others {
		if agentRendersName(&others[i], name) {
			return true
		}
	}
	return false
}

// parkedAgentOwnsName reports whether name is one of agent's own names that no
// other agent in the namespace also renders.
func parkedAgentOwnsName(name string, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) bool {
	if name != agent.Name && !strings.HasPrefix(name, agent.Name+"-") {
		return false
	}
	return !anotherAgentRendersName(name, others)
}

// agentRendersName reports whether the operator renders an object named name
// for agent: its own name, or its name followed by one of the suffixes the
// operator's per-agent names use (renderedNameSuffixes). The suffixes come
// from the name helpers themselves, applied to a probe agent, so the set
// follows them.
func agentRendersName(agent *agentv1alpha1.PlatformAgent, name string) bool {
	if name == agent.Name {
		return true
	}
	rest, ok := strings.CutPrefix(name, agent.Name)
	if !ok {
		return false
	}
	_, rendered := renderedNameSuffixes()[rest]
	return rendered
}

// renderedNameSuffixes is the set of suffixes the operator's per-agent object
// names add to the agent's name, read off the name helpers applied to a probe
// agent.
func renderedNameSuffixes() map[string]struct{} {
	probe := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: renderedNameProbe, Namespace: renderedNameProbe}}
	names := []string{
		probe.Name + "-gateway", // the agent's own Deployment (buildDeployment)
		holdConfigMapName(probe),
		gatewayServiceAccountName(probe),
		agentEgressPolicyName(probe),
		credentialBrokerName(probe),
		credentialBrokerPodReadName(probe),
		credentialProxyName(probe),
		credentialProxyExecTierName(probe),
		credentialProxyLeaseName(probe),
		credentialProxyControlSecretName(probe),
		kubeProxyName(probe),
		kubeProxyPodReadName(probe),
		kubeProxyTLSSecretName(probe),
		kubeProxyCABundleName(probe),
		shellSandboxName(probe),
		shellSandboxServiceAccountName(probe),
		shellSandboxDataClaimName(probe),
		shellSandboxAuthorizedKeysSecretName(probe),
		a2aNATSName(probe),
		a2aNATSRoutesName(probe),
		a2aNATSNetpolName(probe),
		a2aNATSConfigSecretName(probe),
		a2aNATSCABundleName(probe),
		a2aCredsSecretName(probe),
		a2aCalloutName(probe),
		a2aCalloutKeysName(probe),
		a2aAuthMapName(probe),
		a2aTaskSigningKeyName(probe),
		a2aSessionSigningKeyName(probe),
		a2aGatewayName(probe),
		a2aGatewayNetpolName(probe),
		a2aGatewayEgressName(probe),
		a2aGatewayLeaseName(probe),
		a2aInjectName(probe),
		a2aDoorName(probe),
		a2aVerifierName(probe),
		a2aVerifierNetpolName(probe),
		a2aSessionNetpolName(probe),
		a2aSessionServiceAccountName(probe),
		a2aSessionQuotaName(probe),
		a2aProvisionServiceAccountName(probe),
		a2aKVCompactServiceAccountName(probe),
		a2aDispatcherName(probe),
		a2aDispatcherJobsRoleName(probe),
		a2aDispatchConfigName(probe),
		a2aCuratorName(probe),
		a2aCuratorNetpolName(probe),
		a2aMCPName(probe),
		a2aMCPNetpolName(probe),
		a2aMCPAccessName(probe),
		a2aMCPServiceAccountName(probe),
		a2aTiersName(probe),
		a2aProfileNamesName(probe),
		a2aHomeChannelRecordName(probe),
		a2aHomeChannelProjectionName(probe),
		teamsInboundName(probe),
		teamsInboundNetpolName(probe),
		scopePublisherName(probe),
		scopeResolvedConfigMapName(probe),
		settingsConfigMapName(probe),
		usageCountersConfigMapName(probe),
		scheduleDestinationsName(probe),
		profileIdentitiesSecretName(probe),
		profileGitopsStateName(probe),
		profileNetpolName(probe),
		profileQuotaName(probe),
	}
	suffixes := make(map[string]struct{}, len(names))
	for _, n := range names {
		if rest, ok := strings.CutPrefix(n, probe.Name); ok && rest != "" {
			suffixes[rest] = struct{}{}
		}
	}
	return suffixes
}

// renderedNameProbe names the probe agent renderedNameSuffixes applies the
// helpers to.
const renderedNameProbe = "probe"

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
	// Jobs are read uncached: Job isn't a kind this controller watches, and
	// a cached list would start a cluster-wide informer for it.
	var jobs batchv1.JobList
	if err := r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace)); err != nil {
		return 0, fmt.Errorf("list Jobs to wind down parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range jobs.Items {
		j := &jobs.Items[i]
		if !parkedAgentMayTouch(j, agent, others) {
			continue
		}
		n, err := r.podsSelectedBy(ctx, agent.Namespace, j.Spec.Selector)
		if err != nil {
			return 0, err
		}
		pods += n
		if !j.DeletionTimestamp.IsZero() {
			continue
		}
		// Foreground: the Job object stays, marked for deletion, until its pods
		// are gone, so its selector above keeps counting them and the agent's
		// grants outlive them. A Background delete would drop the Job at once
		// and leave its terminating pods uncounted.
		if err := client.IgnoreNotFound(r.Delete(ctx, j, client.PropagationPolicy(metav1.DeletePropagationForeground))); err != nil {
			return 0, fmt.Errorf("delete Job %s of parked PlatformAgent %s: %w", j.Name, agent.Name, err)
		}
	}
	// The bus migration's bare pods (its snapshot, hash, clear, restore and
	// rollback steps: buildBusHashPod, buildBusStreamPod), which the agent
	// controls directly and no workload above selects. Deleted, and counted
	// until they're gone, so its grants outlive them.
	n, err := r.windDownBusMigrationPods(ctx, agent, others)
	if err != nil {
		return 0, err
	}
	pods += n
	// The session pods its A2A gateway spawned: the gateway Deployment owns
	// them (a2a/gateway/spawn.go), so they go when it's scaled down only
	// as their tasks end. Counted until they're gone.
	n, err = r.ownedSessionPods(ctx, agent, deployments.Items, others)
	if err != nil {
		return 0, err
	}
	return pods + n, nil
}

// windDownBusMigrationPods deletes the bus migration pods the parked agent
// controls and returns how many are left, terminating ones included.
func (r *PlatformAgentReconciler) windDownBusMigrationPods(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) (int, error) {
	var pods corev1.PodList
	if err := r.podReader().List(ctx, &pods, client.InNamespace(agent.Namespace), client.MatchingLabels{a2aComponentLabel: busMigrationComponent}); err != nil {
		return 0, fmt.Errorf("list bus migration pods to wind down: %w", err)
	}
	n := 0
	for i := range pods.Items {
		p := &pods.Items[i]
		if !parkedAgentMayTouch(p, agent, others) {
			continue
		}
		n++
		if !p.DeletionTimestamp.IsZero() {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, p)); err != nil {
			return 0, fmt.Errorf("delete bus migration pod %s of parked PlatformAgent %s: %w", p.Name, agent.Name, err)
		}
	}
	return n, nil
}

// ownedSessionPods counts the session pods in agent's namespace owned by one
// of the Deployments the parked agent may touch.
func (r *PlatformAgentReconciler) ownedSessionPods(ctx context.Context, agent *agentv1alpha1.PlatformAgent, deployments []appsv1.Deployment, others []agentv1alpha1.PlatformAgent) (int, error) {
	owners := map[types.UID]bool{}
	for i := range deployments {
		if parkedAgentMayTouch(&deployments[i], agent, others) {
			owners[deployments[i].UID] = true
		}
	}
	if len(owners) == 0 {
		return 0, nil
	}
	var pods corev1.PodList
	if err := r.podReader().List(ctx, &pods, client.InNamespace(agent.Namespace), client.MatchingLabels(a2aSessionPodSelector())); err != nil {
		return 0, fmt.Errorf("list session pods to wind down: %w", err)
	}
	n := 0
	for i := range pods.Items {
		for _, ref := range pods.Items[i].OwnerReferences {
			if owners[ref.UID] {
				n++
				break
			}
		}
	}
	return n, nil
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
	if err := r.removeParkedAgentRBAC(ctx, agent, others); err != nil {
		return err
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

// removeParkedAgentRBAC deletes, once its pods are gone, the RBAC the parked
// agent rendered before it was parked: its cluster RBAC and its
// kubeagents:local and kubeagents:leader pairs (cleanupAgentRBAC, which
// matches each by this agent's full name, namespace included), the callout's
// TokenReview ClusterRoleBinding (its name carries the namespace and the
// agent's full name), every other Role and RoleBinding it controls in its
// namespace, and its Roles and RoleBindings in its profile namespace
// (deleteParkedProfileRBAC). Nothing here acts in another agent's namespace
// or on a cluster-scoped object another agent's name selects.
func (r *PlatformAgentReconciler) removeParkedAgentRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) error {
	if err := r.cleanupAgentRBAC(ctx, agent, true); err != nil {
		return err
	}
	// The callout's TokenReview ClusterRoleBinding, which cleanupAgentRBAC's
	// sweeps don't reach (handleDeletion removes it the same way). Its name
	// carries the namespace and the agent's full name.
	if err := r.deleteA2ACalloutClusterRoleBinding(ctx, agent); err != nil {
		return fmt.Errorf("delete callout ClusterRoleBinding of parked PlatformAgent %s: %w", agent.Name, err)
	}
	// Roles and RoleBindings are read uncached, as everywhere else: the
	// controller watches neither kind.
	var roles rbacv1.RoleList
	if err := r.a2aReader().List(ctx, &roles, client.InNamespace(agent.Namespace)); err != nil {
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
	if err := r.a2aReader().List(ctx, &bindings, client.InNamespace(agent.Namespace)); err != nil {
		return fmt.Errorf("list RoleBindings of parked PlatformAgent %s: %w", agent.Name, err)
	}
	for i := range bindings.Items {
		if parkedAgentMayTouch(&bindings.Items[i], agent, others) {
			if err := client.IgnoreNotFound(r.Delete(ctx, &bindings.Items[i])); err != nil {
				return fmt.Errorf("delete RoleBinding %s of parked PlatformAgent %s: %w", bindings.Items[i].Name, agent.Name, err)
			}
		}
	}
	return r.deleteParkedProfileRBAC(ctx, agent, others)
}

// deleteParkedProfileRBAC removes the parked agent's Roles and RoleBindings in
// the profile namespace, and nothing else there: the dispatcher's pod-read and Jobs pairs and the
// broker's and kube-proxy's pod-read pairs. They can't carry an owner
// reference (another namespace), so each existing helper matches them by this
// agent's name and labels; a name another agent also renders is skipped.
func (r *PlatformAgentReconciler) deleteParkedProfileRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent, others []agentv1alpha1.PlatformAgent) error {
	steps := []struct {
		name string
		run  func() error
	}{
		{a2aDispatcherName(agent), func() error { return r.deleteDispatcherPodReadRBAC(ctx, agent) }},
		// The Jobs Role and binding only, by this agent's full name. The
		// dispatcher's Jobs, budgets and templates in the profile namespace are
		// left for handleDeletion: they are found by the instance label, which
		// is cut at 63 characters and so can name another agent's too. Left
		// behind, they take no new work: the parked agent's dispatcher is at
		// zero, each Job runs one task, and the active dispatcher uses a
		// template only while it carries its own reference's hash.
		{a2aDispatcherJobsRoleName(agent), func() error { return r.revokeDispatcherJobsRole(ctx, agent) }},
		{credentialBrokerPodReadName(agent), func() error { return r.deleteCredentialBrokerProfilePodRead(ctx, agent) }},
		{kubeProxyPodReadName(agent), func() error { return r.deleteKubeProxyProfileNamespace(ctx, agent, false) }},
	}
	for _, step := range steps {
		if !parkedAgentOwnsName(step.name, agent, others) {
			continue
		}
		if err := step.run(); err != nil {
			return fmt.Errorf("parked PlatformAgent %s, profile namespace %s: %w", agent.Name, step.name, err)
		}
	}
	return nil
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

// removeStaleProfileFences deletes, on the active agent's pass, a profile
// fence in its profile namespace left by an agent that no longer exists (an
// older agent deleted while this one was parked, whose fence was kept because
// this one had none yet). It carries no owner reference, so garbage
// collection never takes it, and it selects every pod there, widening this
// agent's fence. Only while this agent's own fence is in place; a fence named
// as a live agent's profile fence in the namespace is never touched. A
// failed read leaves everything as it is.
func (r *PlatformAgentReconciler) removeStaleProfileFences(ctx context.Context, agent *agentv1alpha1.PlatformAgent, agents []agentv1alpha1.PlatformAgent) {
	ns := profileNamespaceName(agent)
	if !r.fenceInPlace(ctx, types.NamespacedName{Namespace: ns, Name: profileNetpolName(agent)}) {
		return
	}
	// Keyed by fence name, not by instance label: the label is cut at 63
	// characters, so two agents' labels can match while their fences don't.
	live := map[string]bool{}
	for i := range agents {
		live[profileNetpolName(&agents[i])] = true
	}
	var fences networkingv1.NetworkPolicyList
	if err := r.a2aReader().List(ctx, &fences, client.InNamespace(ns), client.MatchingLabels{a2aComponentLabel: profileNetpolComponent}); err != nil {
		return
	}
	for i := range fences.Items {
		f := &fences.Items[i]
		if live[f.Name] || len(f.OwnerReferences) > 0 || !f.DeletionTimestamp.IsZero() {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, f)); err != nil {
			logf.FromContext(ctx).Info("could not delete a stale profile fence", "networkpolicy", client.ObjectKeyFromObject(f), "error", err.Error())
		}
	}
}
