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
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	"k8s.io/apimachinery/pkg/api/equality"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator's record of spec.schedules.unattendedWrites
// (status.unattendedWrites). The record holds the version of the admission
// policy and of its binding that a pass read, and one item for each entry of
// the list at that pass: the digest of the entry and a mark. The operator
// uses an entry only when its mark is checked. An entry gets that mark only
// when it is new at a pass that reads the policy and its binding in force, in
// the same version as the record of the pass before. A mark never goes from
// unchecked to checked.
//
// The order of one pass (unattendedWritesOfThisPass), at each pass, also with
// an empty list:
//
//  1. Read the PlatformAgent with no cache. The list and the stored record of
//     the pass are the ones of this read.
//  2. Then read the policy and its binding (readUnattendedWritesPolicy).
//  3. Make the new record (nextUnattendedWritesRecord).
//  4. If the new record differs from the stored one, write it first, with a
//     status update that carries the resourceVersion of step 1. The API
//     server refuses the update when the object changed after step 1, so a
//     stored record is one picture: the list of step 1 with the policy of
//     step 2.
//  5. Only then give the checked entries to the built-in schedules. A pass
//     that did not store its record uses no entry.
const (
	// unattendedWritesRecordMaxEntries is the most items the record holds: the
	// CRD's MaxItems of status.unattendedWrites.entries, and of the list.
	unattendedWritesRecordMaxEntries = 64
	// unattendedWritesRecordRetry is how soon a pass that did not store its
	// record runs again.
	unattendedWritesRecordRetry = 5 * time.Second

	// Why the operator does not use an entry at a pass.
	//
	// unattendedWriteUnusedBeforeInForce: the entry was in the list before the
	// operator saw the policy and its binding in force.
	unattendedWriteUnusedBeforeInForce unattendedWriteUnusedReason = "BeforeInForce"
	// unattendedWriteUnusedPolicyChanged: the policy or its binding is another
	// version than the one of the record.
	unattendedWriteUnusedPolicyChanged unattendedWriteUnusedReason = "PolicyChanged"
	// unattendedWriteUnusedNotInForce: the policy and its binding are not in
	// force at this pass.
	unattendedWriteUnusedNotInForce unattendedWriteUnusedReason = "NotInForce"
	// unattendedWriteUnusedReadFailed: a read of the policy or of its binding
	// failed at this pass. The entry keeps its mark.
	unattendedWriteUnusedReadFailed unattendedWriteUnusedReason = "ReadFailed"
	// unattendedWriteUnusedPastTheLimit: the entry is past the most items the
	// record holds.
	unattendedWriteUnusedPastTheLimit unattendedWriteUnusedReason = "PastTheLimit"

	// The condition's text for the entries that the operator does not use:
	// the names, then the reason.
	unattendedWritesUnusedFormat = "the operator does not use the unattended write entr(ies) %s: %s"
	// unattendedWritesUnusedAct says what the operator checks, and what a user
	// does to have an entry used.
	unattendedWritesUnusedAct = ". The operator uses an entry only when it saw the entry arrive while the admission policy " + unattendedWritesPolicyName +
		" and its binding were in force. To use an entry named here: remove it, wait until this condition does not name it, and set it again"
	// unattendedWritesReadFailedAct ends the text of a pass with a failed read.
	unattendedWritesReadFailedAct           = ". The operator keeps its record of the list and reads again"
	unattendedWritesUnusedBeforeInForceText = "each one was in the list before the operator saw the admission policy " + unattendedWritesPolicyName + " and its binding in force"
	unattendedWritesUnusedPolicyChangedText = "the admission policy " + unattendedWritesPolicyName + " or its binding changed since the operator last looked"
	unattendedWritesUnusedPastTheLimitText  = "the list has more entries than the operator's record holds"
	// unattendedWritesRecordNotStoredFormat is the condition's text for a pass
	// that did not store the record, with the error.
	unattendedWritesRecordNotStoredFormat = "the operator uses no entry of spec.schedules.unattendedWrites at this pass: it did not store its record of the list in status.unattendedWrites (%v). It tries again"
)

// unattendedWriteUnusedReason is why the operator does not use an entry.
type unattendedWriteUnusedReason string

// unattendedWriteUnusedReasons is each reason, in the order of the
// condition's text.
var unattendedWriteUnusedReasons = []unattendedWriteUnusedReason{
	unattendedWriteUnusedReadFailed,
	unattendedWriteUnusedNotInForce,
	unattendedWriteUnusedPolicyChanged,
	unattendedWriteUnusedBeforeInForce,
	unattendedWriteUnusedPastTheLimit,
}

// unattendedWriteUnused is one entry that the operator does not use at a
// pass.
type unattendedWriteUnused struct {
	// name is the entry's name.
	name string
	// why is the reason.
	why unattendedWriteUnusedReason
}

// unattendedWriteDigest is the SHA-256, in hex, of the JSON of the whole
// entry as the operator's type holds it, so each field of the type is in it.
//
// The rule: two entries that the admission policy takes as equal have one
// digest. The policy takes an entry as unchanged when the name, setBy and the
// families as a set are equal, and an absent families list is the empty set.
// So the families are sorted, each duplicate is taken out, and a list with no
// family is the same as no list. Otherwise a write that the policy lets each
// account make would give an entry a new digest.
func unattendedWriteDigest(entry agentv1alpha1.AgentScheduleUnattendedWrite) string {
	entry.Families = slices.Compact(slices.Sorted(slices.Values(entry.Families)))
	// The JSON of a struct of strings and of lists of strings does not fail.
	raw, _ := json.Marshal(entry)
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// nextUnattendedWritesRecord is the rule of one pass. stored is the record of
// the pass before (nil: none), entries is the list, and read is what the pass
// read of the policy and of its binding, after it read stored and entries.
//
// A failed read is no picture of the policy: the record stays as stored, and
// no entry is used at this pass.
//
// The interval since the pass before is covered only when stored holds a
// version of the policy and of its binding, the two are in force now, and
// their versions are the ones of stored. In a covered interval an entry whose
// digest is in stored keeps its mark, and a new entry is checked. In an
// interval that is not covered each entry is unchecked. An item of stored
// whose entry is not in the list is not in the new record.
//
// It returns the new record, the entries to use (the checked ones), and each
// entry that is not used with the reason.
func nextUnattendedWritesRecord(stored *agentv1alpha1.UnattendedWritesStatus, entries []agentv1alpha1.AgentScheduleUnattendedWrite, read unattendedWritesPolicyRead) (*agentv1alpha1.UnattendedWritesStatus, []agentv1alpha1.AgentScheduleUnattendedWrite, []unattendedWriteUnused) {
	var unused []unattendedWriteUnused
	if read.failed != "" {
		for _, entry := range entries {
			unused = append(unused, unattendedWriteUnused{name: entry.Name, why: unattendedWriteUnusedReadFailed})
		}
		return stored, nil, unused
	}
	if stored == nil {
		stored = &agentv1alpha1.UnattendedWritesStatus{}
	}
	record := &agentv1alpha1.UnattendedWritesStatus{}
	// uncovered is why the interval is not covered, for an entry that this
	// pass marks.
	uncovered := unattendedWriteUnusedNotInForce
	if read.inForce() {
		record.Policy, record.Binding = &read.policy, &read.binding
		switch {
		case stored.Policy == nil || stored.Binding == nil:
			uncovered = unattendedWriteUnusedBeforeInForce
		case *stored.Policy != read.policy || *stored.Binding != read.binding:
			uncovered = unattendedWriteUnusedPolicyChanged
		default:
			uncovered = ""
		}
	}
	marks := map[string]agentv1alpha1.UnattendedWriteMark{}
	for _, item := range stored.Entries {
		marks[item.Digest] = item.Mark
	}
	var use []agentv1alpha1.AgentScheduleUnattendedWrite
	for i, entry := range entries {
		if i >= unattendedWritesRecordMaxEntries {
			unused = append(unused, unattendedWriteUnused{name: entry.Name, why: unattendedWriteUnusedPastTheLimit})
			continue
		}
		digest := unattendedWriteDigest(entry)
		mark, known := marks[digest]
		why := uncovered
		switch {
		case uncovered != "":
		case !known:
			mark = agentv1alpha1.UnattendedWriteMarkChecked
		case mark != agentv1alpha1.UnattendedWriteMarkChecked:
			why = unattendedWriteUnusedBeforeInForce
		}
		if why != "" {
			mark = agentv1alpha1.UnattendedWriteMarkUnchecked
			unused = append(unused, unattendedWriteUnused{name: entry.Name, why: why})
		} else {
			use = append(use, entry)
		}
		record.Entries = append(record.Entries, agentv1alpha1.UnattendedWriteEntryStatus{Digest: digest, Mark: mark})
	}
	return record, use, unused
}

// unattendedWritesRecordsEqual reports whether two records are the same. No
// record is the same as a record with no version and no item.
func unattendedWritesRecordsEqual(a, b *agentv1alpha1.UnattendedWritesStatus) bool {
	if a == nil {
		a = &agentv1alpha1.UnattendedWritesStatus{}
	}
	if b == nil {
		b = &agentv1alpha1.UnattendedWritesStatus{}
	}
	return equality.Semantic.DeepEqual(a, b)
}

// unattendedWritesUnusedMessage is the condition's text for the entries that
// the operator does not use, or "" for none. policy is the pass's reason that
// it did not read the policy and its binding in force.
func unattendedWritesUnusedMessage(unused []unattendedWriteUnused, policy string) string {
	texts := map[unattendedWriteUnusedReason]string{
		unattendedWriteUnusedReadFailed:    policy,
		unattendedWriteUnusedNotInForce:    policy,
		unattendedWriteUnusedPolicyChanged: unattendedWritesUnusedPolicyChangedText,
		unattendedWriteUnusedBeforeInForce: unattendedWritesUnusedBeforeInForceText,
		unattendedWriteUnusedPastTheLimit:  unattendedWritesUnusedPastTheLimitText,
	}
	var parts []string
	for _, why := range unattendedWriteUnusedReasons {
		var names []string
		for _, entry := range unused {
			if entry.why == why {
				names = append(names, entry.name)
			}
		}
		if len(names) > 0 {
			parts = append(parts, fmt.Sprintf(unattendedWritesUnusedFormat, strings.Join(names, ", "), texts[why]))
		}
	}
	if len(parts) == 0 {
		return ""
	}
	// A pass with a failed read gives each entry that one reason, and its
	// marks stay: a user has nothing to set again.
	if unused[0].why == unattendedWriteUnusedReadFailed {
		return strings.Join(parts, "; ") + unattendedWritesReadFailedAct
	}
	return strings.Join(parts, "; ") + unattendedWritesUnusedAct
}

// unattendedWritesOfThisPass is what spec.schedules.unattendedWrites gives the
// built-in schedules at this pass, schedule name to families, and what it
// leaves out. It keeps the operator's record (the order of one pass, above)
// and uses only the entries that the record marks checked. shipped is
// unattendedWrites'. requeue is how soon to look again (zero: no need).
//
// The list and the stored record are the ones of its own read of the
// PlatformAgent, not agent's. A read of the PlatformAgent that fails is the
// returned error. A status write that the API server refuses, or that fails,
// means that no entry is used at this pass: the result names no family, so
// each earlier copy goes, and the pass runs again soon.
func (r *PlatformAgentReconciler) unattendedWritesOfThisPass(ctx context.Context, agent *agentv1alpha1.PlatformAgent, shipped []builtinSchedule) (writes map[string][]agentv1alpha1.AgentScheduleWriteFamily, problems unattendedWriteProblems, requeue time.Duration, err error) {
	fresh := &agentv1alpha1.PlatformAgent{}
	if err := r.a2aReader().Get(ctx, client.ObjectKeyFromObject(agent), fresh); err != nil {
		return nil, problems, 0, fmt.Errorf("read the PlatformAgent for its record of the unattended writes list: %w", err)
	}
	entries := unattendedWriteEntries(fresh)
	stored := fresh.Status.UnattendedWrites
	read := r.readUnattendedWritesPolicy(ctx)
	record, use, unused := nextUnattendedWritesRecord(stored, entries, read)
	if !unattendedWritesRecordsEqual(stored, record) {
		fresh.Status.UnattendedWrites = record
		if err := r.Status().Update(ctx, fresh); err != nil {
			logf.FromContext(ctx).Info("did not store the record of the unattended writes list; no entry is used at this pass", "err", err)
			if len(entries) > 0 {
				problems.notStored = err.Error()
			}
			return nil, problems, unattendedWritesRecordRetry, nil
		}
		// The reconcile's object gets the new record and keeps its
		// resourceVersion: its later status write then gets a conflict, which
		// Reconcile turns into a clean requeue (isPlatformAgentConflict), and
		// a write of it that does pass carries the record.
		agent.Status.UnattendedWrites = record.DeepCopy()
	}
	writes, problems = unattendedWrites(use, shipped)
	problems.unused, problems.policy = unused, read.why()
	if len(unused) > 0 && !read.inForce() {
		// Nothing watches the admission policy: look again for it.
		requeue = unattendedWritesPolicyRetry
	}
	return writes, problems, requeue, nil
}
