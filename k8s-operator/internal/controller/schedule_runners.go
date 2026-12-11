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
	"slices"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The AgentSchedule creator admission policy's param (#9233). Each namespace
// that holds a PlatformAgent carries one ScheduleRunners object, named
// agentv1alpha1.ScheduleRunnersName, listing that namespace's A2A gateway
// ServiceAccounts. The policy (from the release after this one) lets those
// usernames set a creator's schedule's run-now, so a person's run from chat,
// which the gateway relays as its own ServiceAccount, is admitted there and
// nowhere else. The operator writes it first, before any schedule reconcile
// reads it, and is the only writer: no aggregated role grants the kind, so a
// namespace admin can't list another identity.
//
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=schedulerunners,verbs=get;list;watch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=schedulerunners,verbs=create;update;patch;delete,namespace=kubeagents-system

// scheduleRunnersUsername is the API server's username for the gateway
// ServiceAccount of agent.
func scheduleRunnersUsername(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("system:serviceaccount:%s:%s", agent.Namespace, gatewayServiceAccountName(agent))
}

// scheduleRunnersFor is the sorted set of gateway usernames of the
// PlatformAgents in namespace, read uncached, and those agents. An agent on
// its way out (a deletion timestamp) is left out, so its gateway stops being
// listed the moment it starts to go.
func scheduleRunnersFor(ctx context.Context, reader client.Reader, namespace string) ([]string, []agentv1alpha1.PlatformAgent, error) {
	var agents agentv1alpha1.PlatformAgentList
	if err := reader.List(ctx, &agents, client.InNamespace(namespace)); err != nil {
		return nil, nil, fmt.Errorf("list the PlatformAgents in namespace %s: %w", namespace, err)
	}
	var live []agentv1alpha1.PlatformAgent
	var usernames []string
	for i := range agents.Items {
		agent := &agents.Items[i]
		if !agent.DeletionTimestamp.IsZero() {
			continue
		}
		live = append(live, *agent)
		usernames = append(usernames, scheduleRunnersUsername(agent))
	}
	slices.Sort(usernames)
	return slices.Compact(usernames), live, nil
}

// reconcileScheduleRunners writes namespace's ScheduleRunners from the
// PlatformAgents there: their gateway usernames, and an owner reference to
// each (none a controller), so garbage collection removes the object once the
// last of them is gone. With no live agent it deletes it. Run first on every
// pass and on deletion, so a schedule reconcile never reads a list that names
// a gateway whose agent left.
func (r *PlatformAgentReconciler) reconcileScheduleRunners(ctx context.Context, namespace string) error {
	err := r.writeScheduleRunners(ctx, namespace)
	if meta.IsNoMatchError(err) {
		// The ScheduleRunners CRD isn't served yet: a chart upgrade that left
		// crds/ unapplied. Nothing reads the param in this release, and the
		// creator policy's check reads a missing one as not in place, so the
		// pass goes on; upgrade.sh applies crds/ first.
		logf.FromContext(ctx).Info("the ScheduleRunners CRD is not served; apply charts/kube-agents/crds/", "namespace", namespace)
		return nil
	}
	return err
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
// exactly the gateway usernames of the PlatformAgents there, or "". Missing,
// unreadable or naming any other set is not in place: the creator policy's
// run-now exemption reads it, so a list a namespace admin could have edited
// must never be trusted.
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
