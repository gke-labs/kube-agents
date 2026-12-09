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
	"strings"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// teamBindingControllerName is the controller's name in the manager.
	teamBindingControllerName = "teambinding"

	// teamBindingsConditionType is the one condition type for the bindings
	// of a PlatformAgent's namespace. It is on the PlatformAgent: the
	// operator writes nothing to a TeamBinding.
	teamBindingsConditionType = "TeamBindings"

	// teamBindingsReasonRefused is the reason while the operator refuses a
	// binding. The message names each refused binding and the cause.
	teamBindingsReasonRefused = "BindingsRefused"

	// teamBindingRefusedNamesLimit is how many refused bindings the message
	// names. A name has 253 bytes at most and a condition message 32768, so
	// 100 names fit; the message counts the rest.
	teamBindingRefusedNamesLimit = 100
)

// TeamBindingReconciler reads the TeamBindings of a PlatformAgent's namespace
// and reports the ones it refuses in the TeamBindings condition of each
// PlatformAgent there (docs/designs/profile-namespace-bound.md, "The profile
// and the binding"). It reads bindings and writes that condition, nothing
// else: no component gets a binding from it yet.
type TeamBindingReconciler struct {
	client.Client
	Scheme *runtime.Scheme
	// APIReader reads the PlatformAgents past the cache. The cache can hold
	// the status from before this controller's last write, and a pass that
	// compares with that status skips a write the live object needs.
	// SetupWithManager fills it from the manager when it is nil.
	APIReader client.Reader
}

// teamBindingRefused says if the operator refuses a binding in an install's
// namespace. The one cause is a rule the CRD cannot hold, since it cannot
// name the namespace: a binding that lists the install's own namespace as a
// team's, on any of its clusters.
func teamBindingRefused(binding *agentv1alpha1.TeamBinding, installNamespace string) bool {
	for _, cluster := range binding.Spec.Clusters {
		if slices.Contains(cluster.Namespaces, agentv1alpha1.TeamBindingNamespace(installNamespace)) {
			return true
		}
	}
	return false
}

// refusedTeamBindings is the names of the bindings the operator refuses, in
// name order.
func refusedTeamBindings(bindings []agentv1alpha1.TeamBinding, installNamespace string) []string {
	var refused []string
	for i := range bindings {
		if teamBindingRefused(&bindings[i], installNamespace) {
			refused = append(refused, bindings[i].Name)
		}
	}
	slices.Sort(refused)
	return refused
}

// teamBindingsRefusedMessage names the refused bindings and the cause.
func teamBindingsRefusedMessage(refused []string, installNamespace string) string {
	named := refused
	rest := ""
	if len(named) > teamBindingRefusedNamesLimit {
		named = named[:teamBindingRefusedNamesLimit]
		rest = fmt.Sprintf(" and %d more", len(refused)-teamBindingRefusedNamesLimit)
	}
	return fmt.Sprintf("the operator refuses %d TeamBindings (%s%s): each lists %q, the namespace of the install, which no team can get. Remove that namespace from the binding",
		len(refused), strings.Join(named, ", "), rest, installNamespace)
}

// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=teambindings,verbs=get;list;watch

// Reconcile works by namespace: the request's name is not read. A namespace
// with no PlatformAgent has no reader of its bindings and gets no write.
func (r *TeamBindingReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var agents agentv1alpha1.PlatformAgentList
	if err := r.APIReader.List(ctx, &agents, client.InNamespace(req.Namespace)); err != nil {
		return ctrl.Result{}, err
	}
	if len(agents.Items) == 0 {
		return ctrl.Result{}, nil
	}
	var bindings agentv1alpha1.TeamBindingList
	if err := r.List(ctx, &bindings, client.InNamespace(req.Namespace)); err != nil {
		return ctrl.Result{}, err
	}
	refused := refusedTeamBindings(bindings.Items, req.Namespace)
	for i := range agents.Items {
		agent := &agents.Items[i]
		var changed bool
		if len(refused) == 0 {
			changed = meta.RemoveStatusCondition(&agent.Status.Conditions, teamBindingsConditionType)
		} else {
			changed = meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
				Type:               teamBindingsConditionType,
				Status:             metav1.ConditionFalse,
				Reason:             teamBindingsReasonRefused,
				Message:            teamBindingsRefusedMessage(refused, req.Namespace),
				ObservedGeneration: agent.Generation,
			})
		}
		if !changed {
			continue
		}
		// An Update, so a status the PlatformAgent reconciler wrote since
		// this read is a conflict and a retry, not a lost write.
		if err := r.Status().Update(ctx, agent); err != nil {
			return ctrl.Result{}, err
		}
	}
	return ctrl.Result{}, nil
}

func (r *TeamBindingReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.APIReader == nil {
		r.APIReader = mgr.GetAPIReader()
	}
	byNamespace := handler.EnqueueRequestsFromMapFunc(func(_ context.Context, obj client.Object) []reconcile.Request {
		return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: obj.GetNamespace()}}}
	})
	return ctrl.NewControllerManagedBy(mgr).
		Named(teamBindingControllerName).
		Watches(&agentv1alpha1.TeamBinding{}, byNamespace).
		// A new PlatformAgent gets the condition of the bindings that were
		// there before it. Status writes change no generation, so the
		// condition this controller writes does not start it again.
		Watches(&agentv1alpha1.PlatformAgent{}, byNamespace, builder.WithPredicates(predicate.GenerationChangedPredicate{})).
		Complete(r)
}
