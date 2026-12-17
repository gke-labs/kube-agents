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
	"fmt"
	"slices"
	"strings"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The opt-in list of unattended writes
// (docs/designs/unattended-write-permit.md; the list of its own is the security
// approver's answer of 2026-12-14 on #6526):
// spec.schedules.unattendedWrites names, for a built-in AgentSchedule, the
// write families its unattended runs ask for. The operator cuts each entry to
// the ceiling its row names (builtinSchedule.WriteCeiling) and copies what is
// left to spec.writes of the AgentSchedule, where the registered job shows it.
// It reports the rest on the BuiltinSchedules condition. It also reports each
// repository of a used entry that does not resolve against spec.integration;
// that report changes no copy. The list never sets spec.suspend: overrideFor
// and desiredBuiltinSpec's switch do not read it.
//
// The operator uses an entry only when it saw the entry arrive while the
// admission policy that holds an entry's setBy to the requester's user name,
// and its binding, were in force (config/admission/unattended-writes-policy.yaml).
// In force: the two objects are in the cluster, and the spec of each one is
// the spec of that file (platformagent_unattended_writes_policy.go). The
// operator keeps a record of each entry in status.unattendedWrites
// (platformagent_unattended_writes_record.go). It reads the PlatformAgent, the
// policy and the binding at each pass, also with an empty list, and it uses
// the entries that the record marks checked. Each other entry gives nothing:
// in a pass that can write the schedules, an earlier copy goes out of
// spec.writes. An entry that is not used stays so until it is removed and
// set again.
const (
	// unattendedWritesPolicyName names the admission policy and its binding.
	unattendedWritesPolicyName = "kube-agents-unattended-writes"
	// unattendedWriteFamilyFormat names one family of an entry in the
	// condition's message: the schedule, then the family.
	unattendedWriteFamilyFormat = "%s (%s)"
	// builtinSchedulesReasonUnattendedWriteNotHonoured: an entry of
	// spec.schedules.unattendedWrites, or one of its families, is not copied
	// to the schedule's spec.writes, the operator does not use the entry, or
	// a repository of a used entry does not resolve against spec.integration.
	builtinSchedulesReasonUnattendedWriteNotHonoured = "UnattendedWriteNotHonoured"
	// unattendedWritesPolicyRetry is how soon a PlatformAgent with an entry
	// is looked at again while the operator does not read the admission policy
	// and its binding in force: nothing watches the two, and Helm may apply
	// them after the operator rolls.
	unattendedWritesPolicyRetry = 2 * time.Minute
	// unattendedWritesNotCopiedText ends the condition's text for the entries
	// and the families that a row does not take.
	unattendedWritesNotCopiedText = ". An entry or a family named here is not copied to the schedule's spec.writes"
	// The parts of the condition's text for the entries and the families that a
	// row does not take: what is wrong, then the names behind
	// unattendedWritesProblemFormat.
	unattendedWritesUnknownText   = "unattended write entr(ies) naming no built-in schedule"
	unattendedWritesRosterText    = "unattended write entr(ies) naming a job in the Platform Agent's cron roster, which takes none"
	unattendedWritesCanaryText    = "unattended write entr(ies) naming a canary, which takes no write family"
	unattendedWritesCutText       = "write famil(ies) above the ceiling of the schedule's row"
	unattendedWritesProblemFormat = "%s: %s"
	// The part of the condition's text for the repositories of an entry that
	// do not resolve against spec.integration
	// (ResolvedIntegration.UnattendedRepository): the entry, the repository,
	// its forge, its host, and the reason.
	unattendedWritesNoRowText   = "repositor(ies) of an unattended write entry that do not resolve against spec.integration"
	unattendedWritesNoRowFormat = "%s: %s on the forge %s at %s (%s)"
	// unattendedWritesNoRowMaxNamed is how many such repositories the text
	// names; unattendedWritesNoRowMoreFormat counts the rest. A list holds up
	// to 64 entries of 32 repositories, and a condition's message has a limit.
	unattendedWritesNoRowMaxNamed   = 10
	unattendedWritesNoRowMoreFormat = ", and %d more"
	// unattendedWritesIntegrationErrorFormat is the reason of each repository
	// when spec.integration itself does not resolve.
	unattendedWritesIntegrationErrorFormat = "spec.integration does not resolve: %v"
)

// `get` on the unattended writes admission policy and its binding, by name:
// the read of readUnattendedWritesPolicy. No list, watch or write.
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-unattended-writes,verbs=get

// unattendedWriteProblems is what the BuiltinSchedules condition reports
// about spec.schedules.unattendedWrites: the entries, or the families of one,
// that give the schedule nothing, and the repositories of one that do not
// resolve.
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
	// noRow is each repository of an entry that the operator uses and that
	// does not resolve against spec.integration, with the entry and the
	// reason (unattendedRepositoriesWithNoRow).
	noRow []string
	// unused is each entry that the operator does not use at this pass, with
	// the reason (nextUnattendedWritesRecord).
	unused []unattendedWriteUnused
	// policy is why the pass did not read the admission policy and its
	// binding in force, or "".
	policy string
	// notStored is the error of the status write of the operator's record,
	// or "". A pass that did not store its record uses no entry.
	notStored string
}

// any reports whether there is anything to say.
func (p unattendedWriteProblems) any() bool {
	return len(p.unknown)+len(p.roster)+len(p.canary)+len(p.cut)+len(p.noRow)+len(p.unused) > 0 || p.notStored != ""
}

// message is the condition's text for the problems.
func (p unattendedWriteProblems) message() string {
	if p.notStored != "" {
		return fmt.Sprintf(unattendedWritesRecordNotStoredFormat, p.notStored)
	}
	unused := unattendedWritesUnusedMessage(p.unused, p.policy)
	var parts []string
	say := func(names []string, what string) {
		if len(names) > 0 {
			parts = append(parts, fmt.Sprintf(unattendedWritesProblemFormat, what, strings.Join(names, unattendedWritesNameSeparator)))
		}
	}
	say(p.unknown, unattendedWritesUnknownText)
	say(p.roster, unattendedWritesRosterText)
	say(p.canary, unattendedWritesCanaryText)
	say(p.cut, unattendedWritesCutText)
	var texts []string
	if len(parts) > 0 {
		texts = append(texts, strings.Join(parts, unattendedWritesPartSeparator)+unattendedWritesNotCopiedText)
	}
	if len(p.noRow) > 0 {
		named, more := p.noRow, ""
		if len(named) > unattendedWritesNoRowMaxNamed {
			more = fmt.Sprintf(unattendedWritesNoRowMoreFormat, len(named)-unattendedWritesNoRowMaxNamed)
			named = named[:unattendedWritesNoRowMaxNamed]
		}
		texts = append(texts, fmt.Sprintf(unattendedWritesProblemFormat, unattendedWritesNoRowText, strings.Join(named, unattendedWritesNameSeparator)+more))
	}
	if unused != "" {
		texts = append(texts, unused)
	}
	return strings.Join(texts, unattendedWritesPartSeparator)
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

// unattendedWrites is what the operator copies to spec.writes for entries,
// schedule name to families, and what it leaves out. entries is the entries
// of spec.schedules.unattendedWrites that the operator uses at this pass
// (unattendedWritesOfThisPass). shipped is the built-in table as it renders
// with schedules on, as for scheduleDestinations. A schedule with no family
// left is not in the result.
func unattendedWrites(entries []agentv1alpha1.AgentScheduleUnattendedWrite, shipped []builtinSchedule) (map[string][]agentv1alpha1.AgentScheduleWriteFamily, unattendedWriteProblems) {
	var problems unattendedWriteProblems
	if len(entries) == 0 {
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

// unattendedRepositoriesWithNoRow is each repository of entries that does not
// resolve against integration, as the condition's text names it: the entry,
// the repository and the reason. entries is the entries that the operator
// uses at this pass. A repository resolves by the name of its forge
// (ResolvedIntegration.UnattendedRepository). The result changes no copy to
// spec.writes.
func unattendedRepositoriesWithNoRow(entries []agentv1alpha1.AgentScheduleUnattendedWrite, integration *agentv1alpha1.PlatformAgentIntegrationSpec) []string {
	var resolved *agentv1alpha1.ResolvedIntegration
	var resolveErr error
	if integration != nil {
		resolved, resolveErr = integration.ResolveGit()
	}
	var noRow []string
	for _, entry := range entries {
		for _, repository := range entry.Repositories {
			var err error
			if resolveErr != nil {
				err = fmt.Errorf(unattendedWritesIntegrationErrorFormat, resolveErr)
			} else {
				_, err = resolved.UnattendedRepository(repository.Forge, repository.Host, repository.Path)
			}
			if err != nil {
				noRow = append(noRow, fmt.Sprintf(unattendedWritesNoRowFormat, entry.Name, repository.Path, repository.Forge, repository.Host, err))
			}
		}
	}
	return noRow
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
