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
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The opt-in list of unattended writes
// (docs/designs/unattended-write-permit.md; the list of its own is the security
// approver's answer of 2026-12-14 on #6526):
// spec.schedules.unattendedWrites names, for a built-in AgentSchedule, the
// write families its unattended runs ask for. The operator cuts each entry to
// the ceiling its row names (builtinSchedule.WriteCeiling) and copies what is
// left to spec.writes of the AgentSchedule, where the registered job shows it.
// It reports the rest on the BuiltinSchedules condition. The list never sets
// spec.suspend: overrideFor and desiredBuiltinSpec's switch do not read it.
//
// The operator uses the list only while the admission policy that holds an
// entry's setBy to the requester's user name, and its binding, are in the
// cluster (config/admission/unattended-writes-policy.yaml). It reads both by
// name at each pass that has an entry, and keeps no record: with one of them
// gone it copies nothing and, in a pass that can write the schedules, takes an
// earlier copy out of spec.writes; with both back it uses each entry as it is
// stored. It reads that the two objects are there, not what is in them.
const (
	// unattendedWritesPolicyName names the admission policy and its binding.
	unattendedWritesPolicyName = "kube-agents-unattended-writes"
	// unattendedWriteFamilyFormat names one family of an entry in the
	// condition's message: the schedule, then the family.
	unattendedWriteFamilyFormat = "%s (%s)"
	// builtinSchedulesReasonUnattendedWriteNotHonoured: an entry of
	// spec.schedules.unattendedWrites, or one of its families, is not copied
	// to the schedule's spec.writes, or the list is not in use.
	builtinSchedulesReasonUnattendedWriteNotHonoured = "UnattendedWriteNotHonoured"
	// unattendedWritesPolicyRetry is how soon a PlatformAgent whose list is
	// not in use is looked at again: nothing watches the admission policy, and
	// Helm may apply it after the operator rolls.
	unattendedWritesPolicyRetry = 2 * time.Minute
)

// `get` on the unattended writes admission policy and its binding, by name:
// the read of unattendedWritesNotInUse. No list, watch or write.
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-unattended-writes,verbs=get

// unattendedWriteProblems is what the BuiltinSchedules condition reports
// about spec.schedules.unattendedWrites: the entries, or the families of one,
// that give the schedule nothing.
type unattendedWriteProblems struct {
	// unknown names no built-in AgentSchedule and no roster job.
	unknown []string
	// roster names a job id in the Platform Agent's cron roster, which takes
	// no entry.
	roster []string
	// canary names a canary row, whose ceiling is empty.
	canary []string
	// cut is "<name> (<family>)" for a family above the ceiling of its row.
	cut []string
	// notInUse is why the operator uses no entry at this pass, or "": the
	// admission policy or its binding is not in the cluster, or a read of
	// one failed.
	notInUse string
}

// any reports whether there is anything to say.
func (p unattendedWriteProblems) any() bool {
	return len(p.unknown)+len(p.roster)+len(p.canary)+len(p.cut) > 0 || p.notInUse != ""
}

// message is the condition's text for the problems.
func (p unattendedWriteProblems) message() string {
	if p.notInUse != "" {
		return "spec.schedules.unattendedWrites is not in use, and the operator copies no family to a schedule's spec.writes: " + p.notInUse
	}
	var parts []string
	say := func(names []string, what string) {
		if len(names) > 0 {
			parts = append(parts, what+": "+strings.Join(names, ", "))
		}
	}
	say(p.unknown, "unattended write entr(ies) naming no built-in schedule")
	say(p.roster, "unattended write entr(ies) naming a job in the Platform Agent's cron roster, which takes none")
	say(p.canary, "unattended write entr(ies) naming a canary, which takes no write family")
	say(p.cut, "write famil(ies) above the ceiling of the schedule's row")
	if len(parts) == 0 {
		return ""
	}
	return strings.Join(parts, "; ") + ". An entry or a family named here is not copied to the schedule's spec.writes"
}

// onto adds the problems to the BuiltinSchedules condition of the pass (nil:
// none). The reason of a condition that already holds stays, since it is the
// more serious one; the message lists both.
func (p unattendedWriteProblems) onto(agent *agentv1alpha1.PlatformAgent, condition *metav1.Condition) *metav1.Condition {
	if !p.any() {
		return condition
	}
	if condition == nil {
		return &metav1.Condition{
			Type:               builtinSchedulesConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             builtinSchedulesReasonUnattendedWriteNotHonoured,
			Message:            p.message(),
			ObservedGeneration: agent.Generation,
		}
	}
	condition.Message += "; " + p.message()
	return condition
}

// unattendedWriteEntries is spec.schedules.unattendedWrites.
func unattendedWriteEntries(agent *agentv1alpha1.PlatformAgent) []agentv1alpha1.AgentScheduleUnattendedWrite {
	if agent.Spec.Schedules == nil {
		return nil
	}
	return agent.Spec.Schedules.UnattendedWrites
}

// unattendedWrites is what the operator copies to spec.writes for
// spec.schedules.unattendedWrites, schedule name to families, and what it
// leaves out. shipped is the built-in table as it renders with schedules on,
// as for scheduleDestinations. notInUse is unattendedWritesNotInUse's: when
// it says why, no entry is used. A schedule with no family left is not in the
// result.
func unattendedWrites(agent *agentv1alpha1.PlatformAgent, shipped []builtinSchedule, notInUse string) (map[string][]agentv1alpha1.AgentScheduleWriteFamily, unattendedWriteProblems) {
	var problems unattendedWriteProblems
	entries := unattendedWriteEntries(agent)
	if len(entries) == 0 {
		return nil, problems
	}
	if notInUse != "" {
		problems.notInUse = notInUse
		return nil, problems
	}
	rows := map[string]builtinSchedule{}
	for _, row := range shipped {
		rows[row.Name] = row
	}
	writes := map[string][]agentv1alpha1.AgentScheduleWriteFamily{}
	for _, entry := range entries {
		row, ok := rows[entry.Name]
		switch {
		case !ok && imageCronJob(entry.Name):
			problems.roster = append(problems.roster, entry.Name)
			continue
		case !ok:
			problems.unknown = append(problems.unknown, entry.Name)
			continue
		case row.Canary:
			problems.canary = append(problems.canary, entry.Name)
			continue
		}
		var kept []agentv1alpha1.AgentScheduleWriteFamily
		for _, family := range entry.Families {
			switch {
			case slices.Contains(kept, family):
			case !slices.Contains(row.WriteCeiling, family):
				problems.cut = append(problems.cut, fmt.Sprintf(unattendedWriteFamilyFormat, entry.Name, family))
			default:
				kept = append(kept, family)
			}
		}
		if len(kept) > 0 {
			writes[entry.Name] = kept
		}
	}
	return writes, problems
}

// rowsWithUnattendedWrites is rows with each row's spec.writes set to its
// families in writes, and to none for a row writes does not name, so that
// desiredBuiltinSpec renders the copy and takes an earlier one out. rows is
// not changed.
func rowsWithUnattendedWrites(rows []builtinSchedule, writes map[string][]agentv1alpha1.AgentScheduleWriteFamily) []builtinSchedule {
	out := make([]builtinSchedule, 0, len(rows))
	for _, row := range rows {
		row.Spec.Writes = writes[row.Name]
		out = append(out, row)
	}
	return out
}

// unattendedWritesNotInUse says why the operator uses no entry of
// spec.schedules.unattendedWrites at this pass, or "" when it uses them: the
// admission policy that holds setBy and its binding are both in the cluster.
// It reads the two by name, uncached, and only for a PlatformAgent that has
// an entry. Gone (NotFound), unreadable for want of the grant (Forbidden) and
// any other failed read all mean no entry is used: an entry gives nothing
// while the operator cannot see the policy.
func (r *PlatformAgentReconciler) unattendedWritesNotInUse(ctx context.Context, agent *agentv1alpha1.PlatformAgent) string {
	if len(unattendedWriteEntries(agent)) == 0 {
		return ""
	}
	for _, object := range []struct {
		kind string
		into client.Object
	}{
		{"ValidatingAdmissionPolicy", &admissionregistrationv1.ValidatingAdmissionPolicy{}},
		{"ValidatingAdmissionPolicyBinding", &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}},
	} {
		err := r.a2aReader().Get(ctx, types.NamespacedName{Name: unattendedWritesPolicyName}, object.into)
		switch {
		case err == nil:
		case apierrors.IsNotFound(err):
			return fmt.Sprintf("the %s %s is not in the cluster", object.kind, unattendedWritesPolicyName)
		case apierrors.IsForbidden(err):
			return fmt.Sprintf("the operator can't read the %s %s (its role lacks the get grant)", object.kind, unattendedWritesPolicyName)
		default:
			return fmt.Sprintf("the read of the %s %s failed: %v", object.kind, unattendedWritesPolicyName, err)
		}
	}
	return ""
}
