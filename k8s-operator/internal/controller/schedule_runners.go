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
	"fmt"
	"slices"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The AgentSchedule creator admission policy's param (#9233). Each namespace
// that holds a PlatformAgent carries one ScheduleRunners object, named
// agentv1alpha1.ScheduleRunnersName, listing that namespace's active agent's
// A2A gateway ServiceAccount (scheduleRunnersFor). The policy lets that
// username run a creator's schedule now, stamp a creator on create, and
// change a creator's schedule's spec with its creator unchanged, so the
// schedule tool's writes, which the gateway makes as its own ServiceAccount
// for a person whose credential it verified, are admitted there and nowhere
// else. The operator writes it first, before any schedule reconcile reads it,
// and is the only writer: no aggregated role grants the kind, so a namespace
// admin can't list another identity.
//
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=schedulerunners,verbs=get;list;watch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=schedulerunners,verbs=create;update;patch;delete,namespace=kubeagents-system

// scheduleRunnersUsername is the API server's username for agent's A2A
// gateway ServiceAccount, a2aGatewayName(agent): the identity that relays a
// person's run from chat in the schedule writer (buildA2AGatewayRole). Never
// gatewayServiceAccountName(agent), the main agent pod's account, where the
// model runs.
func scheduleRunnersUsername(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("system:serviceaccount:%s:%s", agent.Namespace, a2aGatewayName(agent))
}

// a2aGatewayRendered is whether agent's A2A gateway is in the cluster as the
// operator renders it: its Deployment and its ServiceAccount, both named
// a2aGatewayName(agent) and both controlled by agent. Only then does the list
// name its account. An account of that name that isn't the agent's (a
// namespace admin's, or another agent's broker through
// spec.security.serviceAccountName) is never listed.
func a2aGatewayRendered(ctx context.Context, reader client.Reader, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	key := types.NamespacedName{Namespace: agent.Namespace, Name: a2aGatewayName(agent)}
	var dep appsv1.Deployment
	if err := reader.Get(ctx, key, &dep); err != nil {
		if apierrors.IsNotFound(err) {
			return false, nil
		}
		return false, fmt.Errorf("read the A2A gateway Deployment %s: %w", key, err)
	}
	if !metav1.IsControlledBy(&dep, agent) || dep.Spec.Template.Spec.ServiceAccountName != key.Name {
		return false, nil
	}
	var sa corev1.ServiceAccount
	if err := reader.Get(ctx, key, &sa); err != nil {
		if apierrors.IsNotFound(err) {
			return false, nil
		}
		return false, fmt.Errorf("read the A2A gateway ServiceAccount %s: %w", key, err)
	}
	return metav1.IsControlledBy(&sa, agent), nil
}

// scheduleRunnersFor is the A2A gateway username of the namespace's active
// PlatformAgent, if its gateway is rendered (a2aGatewayRendered), read
// uncached, and every PlatformAgent there, a terminating one included (the
// list's owners). The active agent is the oldest (creationTimestamp, then
// name, a terminating one included), the rule for one PlatformAgent per
// namespace (#9261): a newer agent is parked and its gateway is never listed,
// so no gateway can stamp, change or run another agent's schedules. The list
// names one gateway at most. While the active agent is on its way out (a
// deletion timestamp) it names none: its gateway stops being listed the
// moment it starts to go, and a newer agent's isn't listed until the older
// one is gone. The set is empty with no rendered active gateway: the list
// then names no one, and the gateway alternatives have no runner.
func scheduleRunnersFor(ctx context.Context, reader client.Reader, namespace string) ([]string, []agentv1alpha1.PlatformAgent, error) {
	var agents agentv1alpha1.PlatformAgentList
	if err := reader.List(ctx, &agents, client.InNamespace(namespace)); err != nil {
		return nil, nil, fmt.Errorf("list the PlatformAgents in namespace %s: %w", namespace, err)
	}
	var active *agentv1alpha1.PlatformAgent
	for i := range agents.Items {
		agent := &agents.Items[i]
		if active == nil || runnersAgentIsOlder(agent, active) {
			active = agent
		}
	}
	usernames := []string{}
	if active != nil && active.DeletionTimestamp.IsZero() {
		rendered, err := a2aGatewayRendered(ctx, reader, active)
		if err != nil {
			return nil, nil, err
		}
		if rendered {
			usernames = append(usernames, scheduleRunnersUsername(active))
		}
	}
	return usernames, agents.Items, nil
}

// runnersAgentIsOlder is whether a was created before b: the earlier
// creationTimestamp, then the lower name. #9434 carries the same rule for the
// operator's one-agent-per-namespace park under its own name; the two agree,
// and either may be folded into the other once both are on main.
func runnersAgentIsOlder(a, b *agentv1alpha1.PlatformAgent) bool {
	if !a.CreationTimestamp.Equal(&b.CreationTimestamp) {
		return a.CreationTimestamp.Before(&b.CreationTimestamp)
	}
	return a.Name < b.Name
}

// reconcileScheduleRunners writes namespace's ScheduleRunners from the
// PlatformAgents there: the active agent's gateway username
// (scheduleRunnersFor), and an owner reference to every PlatformAgent object
// there, a terminating one included (none a controller), so garbage
// collection removes the list once the last of them is gone. While any
// PlatformAgent object exists the list stays, empty when none is live: the
// creator policy's binding refuses every AgentSchedule write in a namespace
// with no list, the garbage collector's owner-reference patch of an orphaned
// built-in schedule and the operator's own writes included, so deleting it
// under a terminating agent would leave that agent stuck. With no
// PlatformAgent object left it deletes the list. Run first on every pass and
// on deletion, so a schedule reconcile never reads a list that names a
// gateway whose agent left.
func (r *PlatformAgentReconciler) reconcileScheduleRunners(ctx context.Context, namespace string) error {
	err := r.writeScheduleRunners(ctx, namespace)
	if reason, message := scheduleRunnersBlocked(err, namespace); reason != "" {
		return &scheduleRunnersBlockedError{reason: reason, message: message, err: err}
	}
	return err
}

// scheduleRunnersBlockedError is a list write the operator can't make for a
// reason a person must fix: the kind isn't served (its CRD not applied) or
// the operator's role lacks the grant. Reconcile reports it on the
// ScheduleRunnersWritten condition and carries on; deletion logs it and
// carries on, so neither blocks a pass.
type scheduleRunnersBlockedError struct {
	reason, message string
	err             error
}

func (e *scheduleRunnersBlockedError) Error() string { return e.message + ": " + e.err.Error() }
func (e *scheduleRunnersBlockedError) Unwrap() error { return e.err }

const (
	// scheduleRunnersCondition is False while the operator can't write the
	// namespace's ScheduleRunners, removed once it can.
	scheduleRunnersCondition = "ScheduleRunnersWritten"
	// scheduleRunnersReasonCRDNotServed: the ScheduleRunners kind isn't
	// served (charts/kube-agents/crds/ not applied; Helm never upgrades it).
	scheduleRunnersReasonCRDNotServed = "CRDNotServed"
	// scheduleRunnersReasonForbidden: the operator's role may not read or
	// write ScheduleRunners (its ClusterRole behind this image).
	scheduleRunnersReasonForbidden = "Forbidden"
)

// scheduleRunnersBlocked is the condition reason and message for err, a list
// write's error, or "" when err is nil or another failure (an error for a
// requeue).
func scheduleRunnersBlocked(err error, namespace string) (string, string) {
	switch {
	case err == nil:
		return "", ""
	case meta.IsNoMatchError(err):
		return scheduleRunnersReasonCRDNotServed, "the ScheduleRunners CRD is not served, so the operator can't write namespace " + namespace +
			"'s kube-agents-schedule-runners: apply charts/kube-agents/crds/ (upgrade.sh does; a plain helm upgrade never upgrades crds/). " +
			"Until then the chart renders the AgentSchedule creator policy without its param, so running a schedule from chat and stamping a confirmed schedule's creator are off"
	case apierrors.IsForbidden(err):
		return scheduleRunnersReasonForbidden, "the operator's role may not read or write ScheduleRunners in namespace " + namespace +
			" (its ClusterRole is behind this image; apply the chart's RBAC, or upgrade.sh): the creator policy reads no list here as not in place, so no user schedule is admitted and the A2A gateway's schedule writes are refused"
	}
	return "", ""
}

// syncScheduleRunners runs reconcileScheduleRunners for agent's namespace and
// writes the ScheduleRunnersWritten condition from it: False with the reason
// while the list can't be written for want of the CRD or the grant (a
// Warning event once it is first stored), removed once it is written. Any
// other failure is returned, for a requeue.
func (r *PlatformAgentReconciler) syncScheduleRunners(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	err := r.reconcileScheduleRunners(ctx, agent.Namespace)
	var blocked *scheduleRunnersBlockedError
	if !errors.As(err, &blocked) {
		if err != nil {
			return err
		}
		if meta.RemoveStatusCondition(&agent.Status.Conditions, scheduleRunnersCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	prior := meta.FindStatusCondition(agent.Status.Conditions, scheduleRunnersCondition)
	first := prior == nil || prior.Reason != blocked.reason || prior.Message != blocked.message
	if !meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: scheduleRunnersCondition, Status: metav1.ConditionFalse, Reason: blocked.reason,
		Message: blocked.message, ObservedGeneration: agent.Generation,
	}) {
		return nil
	}
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if first {
		r.recordEvent(agent, "Warning", blocked.reason, blocked.message)
	}
	return nil
}

func (r *PlatformAgentReconciler) writeScheduleRunners(ctx context.Context, namespace string) error {
	usernames, agents, err := scheduleRunnersFor(ctx, r.a2aReader(), namespace)
	if err != nil {
		return err
	}
	key := types.NamespacedName{Namespace: namespace, Name: agentv1alpha1.ScheduleRunnersName}
	var existing agentv1alpha1.ScheduleRunners
	getErr := r.a2aReader().Get(ctx, key, &existing)
	if getErr != nil && !apierrors.IsNotFound(getErr) {
		return fmt.Errorf("read ScheduleRunners %s: %w", key, getErr)
	}
	if len(agents) == 0 {
		// No PlatformAgent object left in the namespace: nothing here can
		// write a schedule the operator runs, so the list goes.
		if getErr == nil {
			return client.IgnoreNotFound(r.Delete(ctx, &existing))
		}
		return nil
	}
	owners := make([]metav1.OwnerReference, 0, len(agents))
	for i := range agents {
		owners = append(owners, metav1.OwnerReference{
			APIVersion: agentv1alpha1.GroupVersion.String(),
			Kind:       "PlatformAgent",
			Name:       agents[i].Name,
			UID:        agents[i].UID,
		})
	}
	// Sorted by name, so the list's order (not stable across API servers)
	// never makes an unchanged set of owners look changed.
	slices.SortFunc(owners, func(x, y metav1.OwnerReference) int { return strings.Compare(x.Name, y.Name) })
	if apierrors.IsNotFound(getErr) {
		obj := &agentv1alpha1.ScheduleRunners{
			ObjectMeta: metav1.ObjectMeta{Namespace: namespace, Name: agentv1alpha1.ScheduleRunnersName, OwnerReferences: owners},
			Spec:       agentv1alpha1.ScheduleRunnersSpec{Usernames: usernames},
		}
		if err := r.Create(ctx, obj); err != nil && !apierrors.IsAlreadyExists(err) {
			return fmt.Errorf("create ScheduleRunners %s: %w", key, err)
		}
		return nil
	}
	if slices.Equal(existing.Spec.Usernames, usernames) && ownersEqual(existing.OwnerReferences, owners) {
		return nil
	}
	existing.Spec.Usernames = usernames
	existing.OwnerReferences = owners
	if err := r.Update(ctx, &existing); err != nil {
		return fmt.Errorf("update ScheduleRunners %s: %w", key, err)
	}
	return nil
}

// ownersEqual is whether a and b name the same owners, in order.
func ownersEqual(a, b []metav1.OwnerReference) bool {
	return slices.EqualFunc(a, b, func(x, y metav1.OwnerReference) bool {
		return x.APIVersion == y.APIVersion && x.Kind == y.Kind && x.Name == y.Name && x.UID == y.UID &&
			x.Controller == nil && y.Controller == nil
	})
}

// scheduleRunnersInPlace is why namespace's ScheduleRunners doesn't list
// exactly the active agent's gateway username there (scheduleRunnersFor), or
// "". Missing, unreadable or naming anyone else is not in place: the creator
// policy's gateway alternatives read it, so a list a namespace admin could
// have edited must never be trusted.
func scheduleRunnersInPlace(ctx context.Context, reader client.Reader, namespace string) (string, error) {
	want, _, err := scheduleRunnersFor(ctx, reader, namespace)
	if err != nil {
		return "", err
	}
	var got agentv1alpha1.ScheduleRunners
	if err := reader.Get(ctx, types.NamespacedName{Namespace: namespace, Name: agentv1alpha1.ScheduleRunnersName}, &got); err != nil {
		switch {
		case apierrors.IsNotFound(err):
			return fmt.Sprintf("its param ScheduleRunners %s/%s is not in the cluster", namespace, agentv1alpha1.ScheduleRunnersName), nil
		case apierrors.IsForbidden(err):
			return fmt.Sprintf("the operator can't read its param ScheduleRunners %s/%s", namespace, agentv1alpha1.ScheduleRunnersName), nil
		case meta.IsNoMatchError(err):
			return "its param kind ScheduleRunners is not served (apply charts/kube-agents/crds/)", nil
		}
		return "", fmt.Errorf("read ScheduleRunners %s/%s: %w", namespace, agentv1alpha1.ScheduleRunnersName, err)
	}
	have := slices.Clone(got.Spec.Usernames)
	slices.Sort(have)
	if !slices.Equal(have, want) {
		return fmt.Sprintf("its param ScheduleRunners %s/%s lists %v, not this namespace's gateways %v", namespace, agentv1alpha1.ScheduleRunnersName, got.Spec.Usernames, want), nil
	}
	return "", nil
}
