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
	"sync"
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
// the same version as the record of the pass before, and that record is
// settled: the operator read the two in those versions for
// unattendedWritesSettle. A mark never goes from unchecked to checked.
//
// The order of one pass (unattendedWritesOfThisPass), at each pass, also with
// an empty list:
//
//  0. Read the clock of this process.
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
//  6. Resolve the repositories of the checked entries against the
//     spec.integration of step 1 (unattendedRepositoriesWithNoRow).
const (
	// unattendedWritesRecordMaxEntries is the most items the record holds: the
	// CRD's MaxItems of status.unattendedWrites.entries, and of the list.
	unattendedWritesRecordMaxEntries = 64
	// unattendedWritesRecordRetry is how soon a pass that did not store its
	// record runs again.
	unattendedWritesRecordRetry = 5 * time.Second
	// unattendedWritesSettle is how long this process reads the policy and its
	// binding in the versions of the record before the record is settled. A
	// new entry gets the mark checked only when the stored record is settled.
	unattendedWritesSettle = time.Minute
	// unattendedWritesSettleMargin is added to the time that is left of
	// unattendedWritesSettle, for the requeue of a pass that leaves a record
	// that is not settled.
	unattendedWritesSettleMargin = time.Second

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
	// unattendedWriteUnusedPastTheLimit: the list has more entries than the
	// record holds. No entry of such a list is used.
	unattendedWriteUnusedPastTheLimit unattendedWriteUnusedReason = "PastTheLimit"
	// unattendedWriteUnusedBeforeSettled: the entry is new at a pass whose
	// stored record is not settled.
	unattendedWriteUnusedBeforeSettled unattendedWriteUnusedReason = "BeforeSettled"

	// The condition's text for the entries that the operator does not use:
	// the names, then the reason.
	unattendedWritesUnusedFormat = "the operator does not use the unattended write entr(ies) %s: %s"
	// unattendedWritesNameSeparator is between two names, and
	// unattendedWritesPartSeparator is between two parts of the text.
	unattendedWritesNameSeparator = ", "
	unattendedWritesPartSeparator = "; "
	// unattendedWritesUnusedAct says what the operator checks, and what a user
	// does to have an entry used.
	unattendedWritesUnusedAct = ". The operator uses an entry only when it saw the entry arrive while the admission policy " + unattendedWritesPolicyName +
		" and its binding were in force. To use an entry named here: remove it, wait until this condition does not name it and status.unattendedWrites.settled is true, and set it again"
	// unattendedWritesReadFailedAct ends the text of a pass with a failed read.
	unattendedWritesReadFailedAct = ". The operator keeps its record of the list and reads again"
	// unattendedWritesUnusedNotSeenText is the one text for an entry whose
	// mark is unchecked from an earlier pass, and for an entry of a pass that
	// reads another version of the policy or of its binding. The text of the
	// pass that gives an entry its mark is not always stored, and the next
	// pass sees the entry only as unchecked, so this text names each cause.
	unattendedWritesUnusedNotSeenText = "it did not see each one arrive while the admission policy " + unattendedWritesPolicyName +
		" and its binding were in force as they are now: the entry is older, the policy or its binding changed since, or the entry was set before status.unattendedWrites.settled was true"
	// unattendedWritesUnusedBeforeSettledText is the text for a new entry of a
	// pass whose stored record is not settled.
	unattendedWritesUnusedBeforeSettledText = "each one was set before status.unattendedWrites.settled was true; set an entry after it is true"
	// unattendedWritesUnusedPastTheLimitFormat is the text for a list with more
	// entries than the record holds, with that number two times.
	unattendedWritesUnusedPastTheLimitFormat = "the list has more than %d entries, which is the most that the operator's record holds. Each entry must be removed and set again after the list has at most %d entries"
	// unattendedWritesRecordNotStoredFormat is the condition's text for a pass
	// that did not store the record, with the error.
	unattendedWritesRecordNotStoredFormat = "the operator uses no entry of spec.schedules.unattendedWrites at this pass: it did not store its record of the list in status.unattendedWrites (%v). It tries again"
	// unattendedWritesAgentReadErrorFormat is the error of a pass whose read
	// of the PlatformAgent failed.
	unattendedWritesAgentReadErrorFormat = "read the PlatformAgent for its record of the unattended writes list: %w"
	// unattendedWritesRecordNotStoredLog is the log line of a pass that did
	// not store the record.
	unattendedWritesRecordNotStoredLog = "did not store the record of the unattended writes list; no entry is used at this pass"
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
	unattendedWriteUnusedBeforeSettled,
	unattendedWriteUnusedPastTheLimit,
}

// unattendedWritesProcess is what one operator process keeps in its memory
// for unattendedWritesSettle: its clock, and the versions of the policy and
// of its binding that its last good read saw in force, with the time of its
// own clock at which it first saw them. No time is in the stored record: a
// process counts only the time for which it read the two itself.
type unattendedWritesProcess struct {
	// now is the clock. nil means time.Now. A test sets it.
	now func() time.Time

	mu sync.Mutex
	// seen says whether the last read that did not fail saw the two in force.
	seen bool
	// policy and binding are the versions of that read.
	policy, binding agentv1alpha1.UnattendedWritesObjectVersion
	// since is when this process first saw those versions.
	since time.Time
}

// unattendedWritesProcesses holds the unattendedWritesProcess of each
// reconciler value: one in the operator, and one for each reconciler of a
// test, which stands for a process of its own.
var unattendedWritesProcesses sync.Map

// unattendedWritesProcess is the memory of this reconciler.
func (r *PlatformAgentReconciler) unattendedWritesProcess() *unattendedWritesProcess {
	process, _ := unattendedWritesProcesses.LoadOrStore(r, &unattendedWritesProcess{})
	return process.(*unattendedWritesProcess)
}

// clock is the time of this process's clock.
func (p *unattendedWritesProcess) clock() time.Time {
	if p.now != nil {
		return p.now()
	}
	return time.Now()
}

// sawSince takes read, a read of the policy and of its binding, into the
// memory, and returns when this process first saw the versions of read in
// force (ok is false when read is not in force). A read that is not in force
// clears the memory, a failed read leaves it as it is, and other versions
// start again at the time of the clock now, after the read.
func (p *unattendedWritesProcess) sawSince(read unattendedWritesPolicyRead) (since time.Time, ok bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	switch {
	case read.failed != "":
		return time.Time{}, false
	case !read.inForce():
		p.seen = false
		return time.Time{}, false
	case !p.seen || p.policy != read.policy || p.binding != read.binding:
		p.seen, p.policy, p.binding, p.since = true, read.policy, read.binding, p.clock()
	}
	return p.since, true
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
// digest. The policy takes an entry as unchanged when the name, setBy, the
// families as a set and the repositories as one list are equal; an absent
// families list is the empty set, and an absent repositories list is the
// empty list. So the families are sorted, each duplicate is taken out, and a
// list with no family is the same as no list. Otherwise a write that the
// policy lets each account make would give an entry a new digest. The
// repositories stay as they are: the JSON holds them in their order, and it
// has no key for an empty list.
func unattendedWriteDigest(entry agentv1alpha1.AgentScheduleUnattendedWrite) string {
	entry.Families = slices.Compact(slices.Sorted(slices.Values(entry.Families)))
	// The JSON of a struct of strings and of lists of strings and of structs
	// of strings does not fail.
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
// A list with more entries than the record holds is never covered: each entry
// is unchecked, the record holds the first ones, and it holds no version, so
// the pass after it is not covered either. An entry that the record has no
// item for is then not taken as new when the list gets shorter.
//
// The record is settled when stored holds the versions of read and either
// stored is settled or sawForSettle is set: this process read the two in
// these versions for unattendedWritesSettle. A record with other versions
// than stored, or with none, is not settled. A new entry is checked only when
// the interval is covered and stored is settled: the flag of stored counts,
// not the flag that this pass writes.
//
// It returns the new record, the entries to use (the checked ones), and each
// entry that is not used with the reason.
func nextUnattendedWritesRecord(stored *agentv1alpha1.UnattendedWritesStatus, entries []agentv1alpha1.AgentScheduleUnattendedWrite, read unattendedWritesPolicyRead, sawForSettle bool) (*agentv1alpha1.UnattendedWritesStatus, []agentv1alpha1.AgentScheduleUnattendedWrite, []unattendedWriteUnused) {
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
	switch {
	case len(entries) > unattendedWritesRecordMaxEntries:
		uncovered = unattendedWriteUnusedPastTheLimit
	case read.inForce():
		record.Policy, record.Binding = &read.policy, &read.binding
		switch {
		case stored.Policy == nil || stored.Binding == nil:
			uncovered = unattendedWriteUnusedBeforeInForce
		case *stored.Policy != read.policy || *stored.Binding != read.binding:
			uncovered = unattendedWriteUnusedPolicyChanged
		default:
			uncovered = ""
			record.Settled = stored.Settled || sawForSettle
		}
	}
	marks := map[string]agentv1alpha1.UnattendedWriteMark{}
	for _, item := range stored.Entries {
		marks[item.Digest] = item.Mark
	}
	var use []agentv1alpha1.AgentScheduleUnattendedWrite
	for i, entry := range entries {
		digest := unattendedWriteDigest(entry)
		mark, known := marks[digest]
		why := uncovered
		switch {
		case uncovered != "":
		case !known && !stored.Settled:
			why = unattendedWriteUnusedBeforeSettled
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
		if i < unattendedWritesRecordMaxEntries {
			record.Entries = append(record.Entries, agentv1alpha1.UnattendedWriteEntryStatus{Digest: digest, Mark: mark})
		}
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
		unattendedWriteUnusedPolicyChanged: unattendedWritesUnusedNotSeenText,
		unattendedWriteUnusedBeforeInForce: unattendedWritesUnusedNotSeenText,
		unattendedWriteUnusedBeforeSettled: unattendedWritesUnusedBeforeSettledText,
		unattendedWriteUnusedPastTheLimit:  fmt.Sprintf(unattendedWritesUnusedPastTheLimitFormat, unattendedWritesRecordMaxEntries, unattendedWritesRecordMaxEntries),
	}
	// One part for each text: two reasons with the same text name their
	// entries together.
	var said []string
	names := map[string][]string{}
	for _, why := range unattendedWriteUnusedReasons {
		for _, entry := range unused {
			if entry.why != why {
				continue
			}
			if _, ok := names[texts[why]]; !ok {
				said = append(said, texts[why])
			}
			names[texts[why]] = append(names[texts[why]], entry.name)
		}
	}
	if len(said) == 0 {
		return ""
	}
	parts := make([]string, 0, len(said))
	for _, text := range said {
		parts = append(parts, fmt.Sprintf(unattendedWritesUnusedFormat, strings.Join(names[text], unattendedWritesNameSeparator), text))
	}
	// A pass with a failed read gives each entry that one reason, and its
	// marks stay: a user has nothing to set again.
	if unused[0].why == unattendedWriteUnusedReadFailed {
		return strings.Join(parts, unattendedWritesPartSeparator) + unattendedWritesReadFailedAct
	}
	return strings.Join(parts, unattendedWritesPartSeparator) + unattendedWritesUnusedAct
}

// unattendedWritesOfThisPass is what spec.schedules.unattendedWrites gives the
// built-in schedules at this pass, schedule name to families, and what it
// leaves out, with the repositories of the used entries that do not resolve.
// It keeps the operator's record (the order of one pass, above) and uses only
// the entries that the record marks checked. shipped is unattendedWrites'.
// requeue is how soon to look again (zero: no need).
//
// The list, the stored record and spec.integration are the ones of its own
// read of the PlatformAgent, not agent's. A read of the PlatformAgent that fails is the
// returned error. A status write that the API server refuses, or that fails,
// means that no entry is used at this pass: the result names no family, so
// each earlier copy goes, and the pass runs again soon.
func (r *PlatformAgentReconciler) unattendedWritesOfThisPass(ctx context.Context, agent *agentv1alpha1.PlatformAgent, shipped []builtinSchedule) (writes map[string][]agentv1alpha1.AgentScheduleWriteFamily, problems unattendedWriteProblems, requeue time.Duration, err error) {
	process := r.unattendedWritesProcess()
	start := process.clock()
	fresh := &agentv1alpha1.PlatformAgent{}
	if err := r.a2aReader().Get(ctx, client.ObjectKeyFromObject(agent), fresh); err != nil {
		return nil, problems, 0, fmt.Errorf(unattendedWritesAgentReadErrorFormat, err)
	}
	entries := unattendedWriteEntries(fresh)
	stored := fresh.Status.UnattendedWrites
	read := r.readUnattendedWritesPolicy(ctx, fresh.Namespace)
	// saw is for how long, before the start of this pass, this process read
	// the two in the versions of read.
	since, inForce := process.sawSince(read)
	saw := start.Sub(since)
	record, use, unused := nextUnattendedWritesRecord(stored, entries, read, inForce && saw >= unattendedWritesSettle)
	if !unattendedWritesRecordsEqual(stored, record) {
		fresh.Status.UnattendedWrites = record
		if err := r.Status().Update(ctx, fresh); err != nil {
			logf.FromContext(ctx).Info(unattendedWritesRecordNotStoredLog, "err", err)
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
	problems.noRow = unattendedRepositoriesWithNoRow(use, fresh.Spec.Integration)
	problems.unused, problems.policy = unused, read.why()
	if (len(unused) > 0 || (record != nil && record.Policy != nil && !record.Settled)) && !read.inForce() {
		// Nothing watches the admission policy: look again for it, also with
		// an empty list when a failed read kept a record that is not settled.
		requeue = unattendedWritesPolicyRetry
	}
	if inForce && record.Policy != nil && !record.Settled {
		// A record with the versions of this read that is not settled: look
		// again when the time that is left is over, also with an empty list.
		// With no time left, the stored record did not hold these versions:
		// look again after one more settle time, so that a served CRD that
		// drops the record does not bring a pass each second.
		left := unattendedWritesSettle - saw
		if left <= 0 {
			left = unattendedWritesSettle
		}
		requeue = left + unattendedWritesSettleMargin
	}
	return writes, problems, requeue, nil
}
