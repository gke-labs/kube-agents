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
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Test 8: the rule of one pass (nextUnattendedWritesRecord), the digest of an
// entry, and the compare of a stored spec with the shipped one, with no API
// server.

const (
	recordTestPolicyUID  = "policy-uid"
	recordTestBindingUID = "binding-uid"
	recordTestNotInForce = "the ValidatingAdmissionPolicy is not in the cluster"
)

var (
	recordChecked   = agentv1alpha1.UnattendedWriteMarkChecked
	recordUnchecked = agentv1alpha1.UnattendedWriteMarkUnchecked
)

// recordTestInForce is a read of the policy and of its binding in force, in
// their first version.
func recordTestInForce() unattendedWritesPolicyRead {
	return unattendedWritesPolicyRead{
		policy:  agentv1alpha1.UnattendedWritesObjectVersion{UID: recordTestPolicyUID, Generation: 1},
		binding: agentv1alpha1.UnattendedWritesObjectVersion{UID: recordTestBindingUID, Generation: 1},
	}
}

// recordTestMarks is the marks of record, by the name of the entry.
func recordTestMarks(t *testing.T, record *agentv1alpha1.UnattendedWritesStatus, entries []agentv1alpha1.AgentScheduleUnattendedWrite) map[string]agentv1alpha1.UnattendedWriteMark {
	t.Helper()
	marks := map[string]agentv1alpha1.UnattendedWriteMark{}
	for _, entry := range entries {
		digest := unattendedWriteDigest(entry)
		i := slices.IndexFunc(record.Entries, func(item agentv1alpha1.UnattendedWriteEntryStatus) bool { return item.Digest == digest })
		if i < 0 {
			t.Fatalf("the record has no item for the entry %s", entry.Name)
		}
		marks[entry.Name] = record.Entries[i].Mark
	}
	return marks
}

func recordTestNames(entries []agentv1alpha1.AgentScheduleUnattendedWrite) []string {
	var names []string
	for _, entry := range entries {
		names = append(names, entry.Name)
	}
	return names
}

// Step 3 and step 4: an entry is checked only when it is new in a covered
// interval. Each case is one pass.
func TestTheRuleOfOnePassOfTheUnattendedWritesRecord(t *testing.T) {
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	old, arrived := unattendedEntry("old", proposal), unattendedEntry("arrived", proposal)
	inForce := recordTestInForce()
	versions := func(read unattendedWritesPolicyRead, items ...agentv1alpha1.UnattendedWriteEntryStatus) *agentv1alpha1.UnattendedWritesStatus {
		return &agentv1alpha1.UnattendedWritesStatus{Policy: &read.policy, Binding: &read.binding, Settled: true, Entries: items}
	}
	item := func(entry agentv1alpha1.AgentScheduleUnattendedWrite, mark agentv1alpha1.UnattendedWriteMark) agentv1alpha1.UnattendedWriteEntryStatus {
		return agentv1alpha1.UnattendedWriteEntryStatus{Digest: unattendedWriteDigest(entry), Mark: mark}
	}
	otherPolicy, otherBinding, laterPolicy, laterBinding := inForce, inForce, inForce, inForce
	otherPolicy.policy.UID = "another-policy-uid"
	otherBinding.binding.UID = "another-binding-uid"
	laterPolicy.policy.Generation++
	laterBinding.binding.Generation++
	notInForce := unattendedWritesPolicyRead{notInForce: recordTestNotInForce}

	for _, tc := range []struct {
		name   string
		stored *agentv1alpha1.UnattendedWritesStatus
		read   unattendedWritesPolicyRead
		// The marks of old and of arrived in the new record, and the reason
		// for each one that is not used.
		wantOld, wantArrived agentv1alpha1.UnattendedWriteMark
		whyOld, whyArrived   unattendedWriteUnusedReason
		wantVersions         bool
	}{
		{name: "no record, in force: each entry was there before the operator looked",
			stored: nil, read: inForce,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedBeforeInForce, whyArrived: unattendedWriteUnusedBeforeInForce, wantVersions: true},
		{name: "no record, not in force",
			stored: nil, read: notInForce,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedNotInForce, whyArrived: unattendedWriteUnusedNotInForce},
		{name: "a record with no version, in force now",
			stored: &agentv1alpha1.UnattendedWritesStatus{Entries: []agentv1alpha1.UnattendedWriteEntryStatus{item(old, recordUnchecked)}}, read: inForce,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedBeforeInForce, whyArrived: unattendedWriteUnusedBeforeInForce, wantVersions: true},
		{name: "covered: a checked entry keeps its mark and a new entry is checked",
			stored: versions(inForce, item(old, recordChecked)), read: inForce,
			wantOld: recordChecked, wantArrived: recordChecked, wantVersions: true},
		{name: "covered: an unchecked entry keeps its mark and a new entry is checked",
			stored: versions(inForce, item(old, recordUnchecked)), read: inForce,
			wantOld: recordUnchecked, wantArrived: recordChecked,
			whyOld: unattendedWriteUnusedBeforeInForce, wantVersions: true},
		{name: "covered: a mark that is no known value is unchecked",
			stored: versions(inForce, item(old, "seen")), read: inForce,
			wantOld: recordUnchecked, wantArrived: recordChecked,
			whyOld: unattendedWriteUnusedBeforeInForce, wantVersions: true},
		{name: "the policy has another uid",
			stored: versions(inForce, item(old, recordChecked)), read: otherPolicy,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedPolicyChanged, whyArrived: unattendedWriteUnusedPolicyChanged, wantVersions: true},
		{name: "the binding has another uid",
			stored: versions(inForce, item(old, recordChecked)), read: otherBinding,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedPolicyChanged, whyArrived: unattendedWriteUnusedPolicyChanged, wantVersions: true},
		{name: "the policy has another generation",
			stored: versions(inForce, item(old, recordChecked)), read: laterPolicy,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedPolicyChanged, whyArrived: unattendedWriteUnusedPolicyChanged, wantVersions: true},
		{name: "the binding has another generation",
			stored: versions(inForce, item(old, recordChecked)), read: laterBinding,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedPolicyChanged, whyArrived: unattendedWriteUnusedPolicyChanged, wantVersions: true},
		{name: "a record with a version, not in force now",
			stored: versions(inForce, item(old, recordChecked)), read: notInForce,
			wantOld: recordUnchecked, wantArrived: recordUnchecked,
			whyOld: unattendedWriteUnusedNotInForce, whyArrived: unattendedWriteUnusedNotInForce},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entries := []agentv1alpha1.AgentScheduleUnattendedWrite{old, arrived}
			record, use, unused := nextUnattendedWritesRecord(tc.stored, entries, tc.read, false)
			marks := recordTestMarks(t, record, entries)
			if marks[old.Name] != tc.wantOld || marks[arrived.Name] != tc.wantArrived {
				t.Errorf("marks = %v, want %s for the stored entry and %s for the new one", marks, tc.wantOld, tc.wantArrived)
			}
			if len(record.Entries) != len(entries) {
				t.Errorf("the record has %d items, want one for each of the %d entries", len(record.Entries), len(entries))
			}
			var wantUse []string
			var wantUnused []unattendedWriteUnused
			for _, want := range []struct {
				entry agentv1alpha1.AgentScheduleUnattendedWrite
				mark  agentv1alpha1.UnattendedWriteMark
				why   unattendedWriteUnusedReason
			}{{old, tc.wantOld, tc.whyOld}, {arrived, tc.wantArrived, tc.whyArrived}} {
				if want.mark == recordChecked {
					wantUse = append(wantUse, want.entry.Name)
				} else {
					wantUnused = append(wantUnused, unattendedWriteUnused{name: want.entry.Name, why: want.why})
				}
			}
			if got := recordTestNames(use); !slices.Equal(got, wantUse) {
				t.Errorf("the entries to use = %v, want %v", got, wantUse)
			}
			if !slices.Equal(unused, wantUnused) {
				t.Errorf("the entries that are not used = %+v, want %+v", unused, wantUnused)
			}
			if got := record.Policy != nil && record.Binding != nil; got != tc.wantVersions {
				t.Errorf("the record holds the two versions = %v, want %v", got, tc.wantVersions)
			}
			if tc.wantVersions && (*record.Policy != tc.read.policy || *record.Binding != tc.read.binding) {
				t.Errorf("the record's versions = %+v and %+v, want the ones of the read", *record.Policy, *record.Binding)
			}
			if !tc.wantVersions && (record.Policy != nil || record.Binding != nil) {
				t.Errorf("the record holds a version (%+v, %+v) while the two are not in force", record.Policy, record.Binding)
			}
		})
	}
}

// A mark never goes from unchecked to checked: an entry that is unchecked
// stays so in each later pass, with the policy in force or not, changed or
// not. It is used only after it is removed, a pass runs, and it is set again.
func TestAnUncheckedEntryIsNotUsedUntilItIsRemovedAndSetAgain(t *testing.T) {
	entry := unattendedEntry("first", agentv1alpha1.AgentScheduleWriteFamilyProposal)
	list := []agentv1alpha1.AgentScheduleUnattendedWrite{entry}
	inForce := recordTestInForce()
	changed := inForce
	changed.binding.Generation++
	notInForce := unattendedWritesPolicyRead{notInForce: recordTestNotInForce}

	var record *agentv1alpha1.UnattendedWritesStatus
	var use []agentv1alpha1.AgentScheduleUnattendedWrite
	for i, read := range []unattendedWritesPolicyRead{notInForce, inForce, inForce, changed, changed, notInForce, inForce, inForce} {
		record, use, _ = nextUnattendedWritesRecord(record, list, read, true)
		if len(use) != 0 || recordTestMarks(t, record, list)[entry.Name] != recordUnchecked {
			t.Fatalf("pass %d: the entry is used (%v) or its mark is %v, want unchecked and not used", i, recordTestNames(use), record.Entries)
		}
	}
	// Step 5: the entry is removed, and its item with it.
	record, use, unused := nextUnattendedWritesRecord(record, nil, inForce, true)
	if len(record.Entries) != 0 || len(use) != 0 || len(unused) != 0 {
		t.Fatalf("after the removal: record = %+v, use = %v, unused = %v, want no item and nothing to say", record.Entries, use, unused)
	}
	record, use, unused = nextUnattendedWritesRecord(record, list, inForce, true)
	if got := recordTestNames(use); !slices.Equal(got, []string{entry.Name}) || len(unused) != 0 || recordTestMarks(t, record, list)[entry.Name] != recordChecked {
		t.Errorf("set again: use = %v, unused = %v, record = %+v, want the entry checked and used", got, unused, record.Entries)
	}
}

// Step 5, and an entry with a changed field: the item of an entry that is not
// in the list is dropped, and a changed entry is a new entry.
func TestTheRecordDropsTheItemOfAnEntryThatIsGone(t *testing.T) {
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	stays, goes := unattendedEntry("stays"), unattendedEntry("goes", proposal)
	inForce := recordTestInForce()
	stored := &agentv1alpha1.UnattendedWritesStatus{Policy: &inForce.policy, Binding: &inForce.binding, Settled: true, Entries: []agentv1alpha1.UnattendedWriteEntryStatus{
		{Digest: unattendedWriteDigest(stays), Mark: recordUnchecked},
		{Digest: unattendedWriteDigest(goes), Mark: recordChecked},
	}}
	// stays gets a family: its digest changes, so it is a new entry.
	changed := unattendedEntry("stays", proposal)
	record, use, unused := nextUnattendedWritesRecord(stored, []agentv1alpha1.AgentScheduleUnattendedWrite{changed}, inForce, true)
	want := []agentv1alpha1.UnattendedWriteEntryStatus{{Digest: unattendedWriteDigest(changed), Mark: recordChecked}}
	if !slices.Equal(record.Entries, want) {
		t.Errorf("the record's items = %+v, want only the changed entry, checked: %+v", record.Entries, want)
	}
	if got := recordTestNames(use); !slices.Equal(got, []string{"stays"}) || len(unused) != 0 {
		t.Errorf("use = %v, unused = %+v, want the changed entry used", got, unused)
	}
}

// The record holds at most unattendedWritesRecordMaxEntries items. A list
// with more entries is never covered: no entry of it is checked, also in an
// interval that is covered for a shorter list. When the list gets shorter,
// the entry that the record had no item for is not used: it is not new.
func TestAListAboveTheLimitGivesNoCheckedEntry(t *testing.T) {
	var list []agentv1alpha1.AgentScheduleUnattendedWrite
	for i := range unattendedWritesRecordMaxEntries + 1 {
		list = append(list, unattendedEntry(fmt.Sprintf("schedule-%d", i)))
	}
	inForce := recordTestInForce()
	// The interval is covered, and one entry is checked from before.
	covered := &agentv1alpha1.UnattendedWritesStatus{Policy: &inForce.policy, Binding: &inForce.binding, Settled: true, Entries: []agentv1alpha1.UnattendedWriteEntryStatus{
		{Digest: unattendedWriteDigest(list[1]), Mark: recordChecked},
	}}
	record, use, unused := nextUnattendedWritesRecord(covered, list, inForce, true)
	if len(use) != 0 {
		t.Errorf("a list above the limit: %d entries are used, want none", len(use))
	}
	if len(unused) != len(list) || slices.ContainsFunc(unused, func(entry unattendedWriteUnused) bool { return entry.why != unattendedWriteUnusedPastTheLimit }) {
		t.Errorf("a list above the limit: unused = %+v, want each of the %d entries, past the limit", unused, len(list))
	}
	if len(record.Entries) != unattendedWritesRecordMaxEntries ||
		slices.ContainsFunc(record.Entries, func(item agentv1alpha1.UnattendedWriteEntryStatus) bool { return item.Mark != recordUnchecked }) {
		t.Errorf("a list above the limit: the record's items = %+v, want the first %d entries, each unchecked", record.Entries, unattendedWritesRecordMaxEntries)
	}
	if record.Policy != nil || record.Binding != nil {
		t.Errorf("a list above the limit: the record holds a version (%+v, %+v), want none: the next pass must not be covered", record.Policy, record.Binding)
	}

	// The first entry is removed: the entry that was past the limit is now
	// below it, and the record has no item for it.
	shorter := list[1:]
	moved := shorter[len(shorter)-1]
	record, use, unused = nextUnattendedWritesRecord(record, shorter, inForce, true)
	if len(use) != 0 {
		t.Errorf("the list at the limit again: the entries %v are used, want none", recordTestNames(use))
	}
	if marks := recordTestMarks(t, record, shorter); marks[moved.Name] != recordUnchecked || marks[list[1].Name] != recordUnchecked {
		t.Errorf("the list at the limit again: the entry that moved below the limit has the mark %q and the one that was checked has %q, want unchecked for both", marks[moved.Name], marks[list[1].Name])
	}
	if len(unused) != len(shorter) || record.Policy == nil || record.Binding == nil {
		t.Errorf("the list at the limit again: %d entries are named and the record's versions are %+v and %+v, want each of the %d entries named and the two versions", len(unused), record.Policy, record.Binding, len(shorter))
	}
	// The same at each later pass, until the entry is removed and set again.
	record, use, _ = nextUnattendedWritesRecord(record, shorter, inForce, true)
	if len(use) != 0 {
		t.Errorf("the next pass: the entries %v are used, want none", recordTestNames(use))
	}
	record, _, _ = nextUnattendedWritesRecord(record, shorter[:len(shorter)-1], inForce, true)
	if _, use, _ = nextUnattendedWritesRecord(record, shorter, inForce, true); !slices.Equal(recordTestNames(use), []string{moved.Name}) {
		t.Errorf("the entry removed and set again: use = %v, want only %s", recordTestNames(use), moved.Name)
	}
	if unattendedWritesRecordMaxEntries != unattendedListMaxEntries {
		t.Errorf("the record's limit is %d, want the list's limit %d", unattendedWritesRecordMaxEntries, unattendedListMaxEntries)
	}
}

// unattendedWritesShippedSpecsDigest is the SHA-256 of the JSON of the spec of
// the policy and of the binding in the shipped file.
const unattendedWritesShippedSpecsDigest = "c7dc070ae411d42e2cc7d499c69dd03b492d47484b1f6d87f41da8ccfa79ce1e"

// The spec of the shipped policy and of its binding is pinned: a change of it
// gives the two objects another version on each install.
func TestTheShippedSpecsOfThePolicyAndOfItsBindingArePinned(t *testing.T) {
	specs, err := shippedUnattendedWritesSpecs()
	if err != nil {
		t.Fatal(err)
	}
	// The JSON of a map has its keys in order, so it is the same for the same specs.
	raw, err := json.Marshal(specs)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	if got := hex.EncodeToString(sum[:]); got != unattendedWritesShippedSpecsDigest {
		t.Errorf("the spec of the policy file changed (digest %s, pinned %s). A change of the spec of the policy file makes each entry of each install unchecked at the upgrade. "+
			"Add the upgrade note (a file below docs/upgrade-pending that tells the user to remove each entry and set it again), then change the digest here",
			got, unattendedWritesShippedSpecsDigest)
	}
}

// The digest is of the whole entry: a change of any field of the type gives
// another digest. A field that a later change adds to the type is in the loop.
func TestTheDigestIsOfTheWholeEntry(t *testing.T) {
	base := unattendedEntryWithRepositories("first", unattendedRepository("github", "github.com", "example/fleet"))
	digest := unattendedWriteDigest(base)
	if len(digest) != 64 || strings.Trim(digest, "0123456789abcdef") != "" {
		t.Errorf("the digest = %q, want the 64 hex characters of a SHA-256", digest)
	}
	if again := unattendedWriteDigest(*base.DeepCopy()); again != digest {
		t.Errorf("the same entry gives %q and %q", digest, again)
	}
	entryType := reflect.TypeFor[agentv1alpha1.AgentScheduleUnattendedWrite]()
	for i := range entryType.NumField() {
		changed := *base.DeepCopy()
		field := reflect.ValueOf(&changed).Elem().Field(i)
		switch field.Kind() {
		case reflect.String:
			field.SetString(field.String() + "-changed")
		case reflect.Slice:
			if field.Type().Elem().Kind() == reflect.Struct {
				// A list of items: one more item, and then a change of each
				// field of the first item, one by one.
				field.Set(reflect.Append(field, reflect.Zero(field.Type().Elem())))
				for j := range field.Type().Elem().NumField() {
					oneField := *base.DeepCopy()
					itemField := reflect.ValueOf(&oneField).Elem().Field(i).Index(0).Field(j)
					if itemField.Kind() != reflect.String {
						t.Fatalf("the field %s of an item of %s has the kind %s: add a change of it to this test",
							field.Type().Elem().Field(j).Name, entryType.Field(i).Name, itemField.Kind())
					}
					itemField.SetString(itemField.String() + "-changed")
					if unattendedWriteDigest(oneField) == digest {
						t.Errorf("a change of the field %s of an item of %s gives the same digest", field.Type().Elem().Field(j).Name, entryType.Field(i).Name)
					}
				}
				break
			}
			field.Set(reflect.Append(field, reflect.ValueOf("another").Convert(field.Type().Elem())))
		default:
			t.Fatalf("the field %s has the kind %s: add a change of it to this test", entryType.Field(i).Name, field.Kind())
		}
		if unattendedWriteDigest(changed) == digest {
			t.Errorf("a change of the field %s gives the same digest", entryType.Field(i).Name)
		}
	}
	// The digest is of the JSON of the type, so a key that the type gets is in it.
	raw, err := json.Marshal(base)
	if err != nil {
		t.Fatal(err)
	}
	var keys map[string]any
	if err := json.Unmarshal(raw, &keys); err != nil {
		t.Fatal(err)
	}
	if len(keys) != entryType.NumField() {
		t.Errorf("the JSON of an entry with each field set has %d keys, want one for each of the %d fields of the type", len(keys), entryType.NumField())
	}
}

// Two entries that the admission policy takes as equal have one digest: the
// policy compares the name, setBy and the families as a set, with an absent
// families list as the empty set, and the repositories as one list, with an
// absent list as the empty list. A change of the name, of setBy, of the set
// of families or of the list of repositories gives another digest; the order
// of the repositories counts, as it does for the policy.
func TestEntriesThatThePolicyTakesAsEqualHaveOneDigest(t *testing.T) {
	two := unattendedEntry("first", "a", "b")
	fleet, apps := unattendedRepository("github", "github.com", "example/fleet"), unattendedRepository("github", "github.com", "example/apps")
	withTwo := unattendedEntryWithRepositories("first", fleet, apps)
	noRepositories := unattendedEntryWithRepositories("first")
	emptyRepositories := unattendedEntryWithRepositories("first")
	emptyRepositories.Repositories = []agentv1alpha1.AgentScheduleUnattendedRepository{}
	for name, equal := range map[string][2]agentv1alpha1.AgentScheduleUnattendedWrite{
		"another order of the families": {two, unattendedEntry("first", "b", "a")},
		"a family two times":            {two, unattendedEntry("first", "a", "b", "a")},
		"no families list and an empty one": {
			unattendedEntry("first"),
			{Name: "first", SetBy: unattendedTestAccount, Families: []agentv1alpha1.AgentScheduleWriteFamily{}},
		},
		"no repositories list and an empty one":   {noRepositories, emptyRepositories},
		"the same repositories in the same order": {withTwo, unattendedEntryWithRepositories("first", fleet, apps)},
	} {
		if unattendedWriteDigest(equal[0]) != unattendedWriteDigest(equal[1]) {
			t.Errorf("%s: two digests for %+v and %+v", name, equal[0], equal[1])
		}
	}
	swapped := unattendedEntry("first", "b", "a", "b")
	unattendedWriteDigest(swapped)
	if !slices.Equal(swapped.Families, []agentv1alpha1.AgentScheduleWriteFamily{"b", "a", "b"}) {
		t.Errorf("the digest changed the entry's families: %v", swapped.Families)
	}
	otherAccount := two
	otherAccount.SetBy = "another@example.com"
	for name, other := range map[string]agentv1alpha1.AgentScheduleUnattendedWrite{
		"another name":         unattendedEntry("second", "a", "b"),
		"another setBy":        otherAccount,
		"one family less":      unattendedEntry("first", "a"),
		"one family more":      unattendedEntry("first", "a", "b", "c"),
		"another family":       unattendedEntry("first", "a", "c"),
		"no family at all":     unattendedEntry("first"),
		"the families as name": unattendedEntry("a", "first", "b"),
	} {
		if unattendedWriteDigest(other) == unattendedWriteDigest(two) {
			t.Errorf("%s: one digest for %+v and %+v", name, other, two)
		}
	}
	for name, other := range map[string]agentv1alpha1.AgentScheduleUnattendedWrite{
		"no repository at all": noRepositories,
		"one repository less":  unattendedEntryWithRepositories("first", fleet),
		"one repository more":  unattendedEntryWithRepositories("first", fleet, apps, unattendedRepository("github", "github.com", "example/more")),
		"another order":        unattendedEntryWithRepositories("first", apps, fleet),
		"another forge":        unattendedEntryWithRepositories("first", unattendedRepository("other", "github.com", "example/fleet"), apps),
		"another host":         unattendedEntryWithRepositories("first", unattendedRepository("github", "git.example.com", "example/fleet"), apps),
		"another path":         unattendedEntryWithRepositories("first", unattendedRepository("github", "github.com", "example/other"), apps),
		"another path on the second repository only": unattendedEntryWithRepositories("first", fleet, unattendedRepository("github", "github.com", "example/other")),
		"a repository two times":                     unattendedEntryWithRepositories("first", fleet, apps, fleet),
	} {
		if unattendedWriteDigest(other) == unattendedWriteDigest(withTwo) {
			t.Errorf("%s: one digest for %+v and %+v", name, other, withTwo)
		}
	}
	reordered := unattendedEntryWithRepositories("first", apps, fleet)
	unattendedWriteDigest(reordered)
	if !slices.Equal(reordered.Repositories, []agentv1alpha1.AgentScheduleUnattendedRepository{apps, fleet}) {
		t.Errorf("the digest changed the entry's repositories: %v", reordered.Repositories)
	}
}

// The way back of a change of the policy: an entry that was checked under one
// version of the policy is unchecked at the first pass that reads another
// version, and it stays unchecked when the first version is back. It is used
// again only after it is removed and set again.
func TestACheckedEntryStaysUncheckedWhenThePolicyChangesAndChangesBack(t *testing.T) {
	entry := unattendedEntryWithRepositories("first", unattendedRepository("github", "github.com", "example/fleet"))
	list := []agentv1alpha1.AgentScheduleUnattendedWrite{entry}
	first := recordTestInForce()
	second := first
	second.policy.Generation++
	record := &agentv1alpha1.UnattendedWritesStatus{Policy: &first.policy, Binding: &first.binding, Settled: true}
	record, use, _ := nextUnattendedWritesRecord(record, list, first, true)
	if got := recordTestNames(use); !slices.Equal(got, []string{entry.Name}) || recordTestMarks(t, record, list)[entry.Name] != recordChecked {
		t.Fatalf("under the first version: use = %v, record = %+v, want the entry checked and used; the fixture would not show the case", got, record.Entries)
	}
	for i, read := range []unattendedWritesPolicyRead{second, second, first, first} {
		var unused []unattendedWriteUnused
		record, use, unused = nextUnattendedWritesRecord(record, list, read, true)
		if len(use) != 0 || len(unused) != 1 || recordTestMarks(t, record, list)[entry.Name] != recordUnchecked {
			t.Fatalf("pass %d: use = %v, unused = %+v, record = %+v, want the entry unchecked and not used", i, recordTestNames(use), unused, record.Entries)
		}
	}
	record, _, _ = nextUnattendedWritesRecord(record, nil, first, true)
	if _, use, _ = nextUnattendedWritesRecord(record, list, first, true); !slices.Equal(recordTestNames(use), []string{entry.Name}) {
		t.Errorf("removed and set again under the first version: use = %v, want the entry", recordTestNames(use))
	}
}

// A failed read of the policy or of its binding is no picture of the two: the
// record stays as it is stored, also its marks, and no entry is used at that
// pass. The next pass with a good read decides against the stored record.
func TestAFailedReadKeepsTheRecordAndUsesNoEntry(t *testing.T) {
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	checked, arrived := unattendedEntry("checked", proposal), unattendedEntry("arrived", proposal)
	inForce := recordTestInForce()
	stored := &agentv1alpha1.UnattendedWritesStatus{Policy: &inForce.policy, Binding: &inForce.binding, Settled: true, Entries: []agentv1alpha1.UnattendedWriteEntryStatus{
		{Digest: unattendedWriteDigest(checked), Mark: recordChecked},
	}}
	before := stored.DeepCopy()
	list := []agentv1alpha1.AgentScheduleUnattendedWrite{checked, arrived}
	failed := unattendedWritesPolicyRead{failed: "the read of the ValidatingAdmissionPolicy failed"}
	if failed.inForce() {
		t.Fatalf("a failed read counts as in force")
	}
	record, use, unused := nextUnattendedWritesRecord(stored, list, failed, false)
	if record != stored || !reflect.DeepEqual(stored, before) {
		t.Errorf("the record after a failed read = %+v, want the stored one as it was: %+v", record, before)
	}
	want := []unattendedWriteUnused{{name: "checked", why: unattendedWriteUnusedReadFailed}, {name: "arrived", why: unattendedWriteUnusedReadFailed}}
	if len(use) != 0 || !slices.Equal(unused, want) {
		t.Errorf("use = %v, unused = %+v, want no entry used and %+v", recordTestNames(use), unused, want)
	}
	if record, _, _ := nextUnattendedWritesRecord(nil, list, failed, false); record != nil {
		t.Errorf("a failed read with no record gives the record %+v, want none", record)
	}
	// The next pass, with the policy unchanged: the checked entry is used
	// again, and the entry that arrived in between is new in a covered interval.
	record, use, unused = nextUnattendedWritesRecord(record, list, inForce, false)
	if got := recordTestNames(use); !slices.Equal(got, []string{"checked", "arrived"}) || len(unused) != 0 {
		t.Errorf("after the failed read: use = %v, unused = %+v, want the two entries used", got, unused)
	}
	if marks := recordTestMarks(t, record, list); marks["checked"] != recordChecked || marks["arrived"] != recordChecked {
		t.Errorf("after the failed read: marks = %v, want the two checked", marks)
	}
	// The next pass, with the policy changed in between: each mark is unchecked.
	changed := inForce
	changed.policy.Generation++
	record, use, _ = nextUnattendedWritesRecord(stored, list, changed, false)
	if marks := recordTestMarks(t, record, list); len(use) != 0 || marks["checked"] != recordUnchecked || marks["arrived"] != recordUnchecked {
		t.Errorf("after the failed read and a changed policy: use = %v, marks = %v, want no entry used and the two unchecked", recordTestNames(use), marks)
	}
}

// No record is the same as an empty record, so a pass with no entry and no
// policy writes nothing.
func TestNoRecordEqualsAnEmptyRecord(t *testing.T) {
	record, _, _ := nextUnattendedWritesRecord(nil, nil, unattendedWritesPolicyRead{notInForce: recordTestNotInForce}, false)
	if !unattendedWritesRecordsEqual(nil, record) {
		t.Errorf("no entry and not in force: the new record %+v differs from no record", record)
	}
	inForce := recordTestInForce()
	record, _, _ = nextUnattendedWritesRecord(nil, nil, inForce, false)
	if unattendedWritesRecordsEqual(nil, record) {
		t.Errorf("no entry and in force: the new record equals no record, want the two versions in it")
	}
	again, _, _ := nextUnattendedWritesRecord(record, nil, inForce, false)
	if !unattendedWritesRecordsEqual(record, again) {
		t.Errorf("a second pass with nothing changed gives another record: %+v, then %+v", record, again)
	}
}

// The condition's text names each entry that is not used, says why, and says
// what to do.
func TestTheTextNamesEachEntryThatIsNotUsed(t *testing.T) {
	if got := unattendedWritesUnusedMessage(nil, ""); got != "" {
		t.Errorf("nothing unused: %q, want no text", got)
	}
	message := unattendedWritesUnusedMessage([]unattendedWriteUnused{
		{name: "before", why: unattendedWriteUnusedBeforeInForce},
		{name: "changed", why: unattendedWriteUnusedPolicyChanged},
		{name: "absent", why: unattendedWriteUnusedNotInForce},
		{name: "last", why: unattendedWriteUnusedPastTheLimit},
	}, recordTestNotInForce)
	for _, want := range []string{
		// The two reasons with one text name their entries together.
		"changed, before: " + unattendedWritesUnusedNotSeenText,
		"absent: " + recordTestNotInForce,
		fmt.Sprintf("last: the list has more than %d entries", unattendedWritesRecordMaxEntries),
		fmt.Sprintf("removed and set again after the list has at most %d entries", unattendedWritesRecordMaxEntries),
		"remove it, wait until this condition does not name it and status.unattendedWrites.settled is true, and set it again",
	} {
		if !strings.Contains(message, want) {
			t.Errorf("the text does not hold %q: %s", want, message)
		}
	}
	// An entry that a change of the policy unchecks at this pass, and the same
	// entry at the next pass, which sees it only as unchecked, get one text:
	// the text of the first pass is not always stored.
	atTheChange := unattendedWritesUnusedMessage([]unattendedWriteUnused{{name: "only", why: unattendedWriteUnusedPolicyChanged}}, "")
	atTheNextPass := unattendedWritesUnusedMessage([]unattendedWriteUnused{{name: "only", why: unattendedWriteUnusedBeforeInForce}}, "")
	if atTheChange != atTheNextPass {
		t.Errorf("two texts for an entry that a version change unchecked: %q at the pass of the change, %q at the next pass", atTheChange, atTheNextPass)
	}
	for _, cause := range []string{"the entry is older", "the policy or its binding changed since", "the entry was set before status.unattendedWrites.settled was true"} {
		if !strings.Contains(atTheNextPass, cause) {
			t.Errorf("the text does not name the cause %q: %s", cause, atTheNextPass)
		}
	}
	for _, why := range unattendedWriteUnusedReasons {
		got := unattendedWritesUnusedMessage([]unattendedWriteUnused{{name: "only", why: why}}, recordTestNotInForce)
		if !strings.Contains(got, "only: ") {
			t.Errorf("the reason %s gives no text that names the entry: %q", why, got)
		}
		// After a failed read the marks stay: there is nothing to set again.
		if failed := why == unattendedWriteUnusedReadFailed; strings.Contains(got, "set it again") == failed {
			t.Errorf("the reason %s: the text says to set the entry again = %v, want %v: %q", why, !failed, !failed, got)
		}
	}
}

// The compare of a stored spec with the shipped one: a field that the shipped
// spec sets is equal, and a field that it does not set is empty or a default
// of the list.
func TestTheCompareOfAStoredSpecWithTheShippedOne(t *testing.T) {
	shipped := func() map[string]any {
		return map[string]any{
			"failurePolicy": "Fail",
			"matchConstraints": map[string]any{
				"resourceRules": []any{map[string]any{"resources": []any{"platformagents"}, "operations": []any{"CREATE", "UPDATE"}}},
			},
			"validations": []any{map[string]any{"expression": "size(variables.unchecked) == 0"}},
		}
	}
	defaults := unattendedWritesPolicyDefaults
	constraints := func(spec map[string]any) map[string]any { return spec["matchConstraints"].(map[string]any) }
	rule := func(spec map[string]any) map[string]any {
		return constraints(spec)["resourceRules"].([]any)[0].(map[string]any)
	}
	for _, tc := range []struct {
		name   string
		change func(stored map[string]any)
		want   bool
	}{
		{"the shipped spec as it is", func(map[string]any) {}, true},
		{"each default of the list, and each empty value", func(stored map[string]any) {
			constraints(stored)["matchPolicy"] = "Equivalent"
			constraints(stored)["namespaceSelector"] = map[string]any{}
			constraints(stored)["objectSelector"] = map[string]any{"matchLabels": map[string]any{}}
			constraints(stored)["excludeResourceRules"] = []any{}
			rule(stored)["scope"] = "*"
			stored["matchConditions"] = nil
		}, true},
		{"a default field with another value", func(stored map[string]any) { constraints(stored)["matchPolicy"] = "Exact" }, false},
		{"a scope that is no default", func(stored map[string]any) { rule(stored)["scope"] = "Namespaced" }, false},
		{"a default value at another path", func(stored map[string]any) { stored["matchPolicy"] = "Equivalent" }, false},
		{"a changed expression", func(stored map[string]any) {
			stored["validations"].([]any)[0].(map[string]any)["expression"] = "true"
		}, false},
		{"a changed field of the shipped spec", func(stored map[string]any) { stored["failurePolicy"] = "Ignore" }, false},
		{"a field of the shipped spec that is gone", func(stored map[string]any) { delete(stored, "validations") }, false},
		{"one item less in a list", func(stored map[string]any) { rule(stored)["operations"] = []any{"CREATE"} }, false},
		{"a field that the shipped spec does not set", func(stored map[string]any) {
			stored["matchConditions"] = []any{map[string]any{"name": "skip", "expression": "false"}}
		}, false},
		{"a selector that is not empty", func(stored map[string]any) {
			constraints(stored)["namespaceSelector"] = map[string]any{"matchLabels": map[string]any{"team": "a"}}
		}, false},
		{"a field that the operator does not know", func(stored map[string]any) { stored["aLaterField"] = "set" }, false},
	} {
		stored := shipped()
		tc.change(stored)
		if got := admissionSpecAsShipped(stored, shipped(), defaults); got != tc.want {
			t.Errorf("%s: the stored spec is the shipped one = %v, want %v", tc.name, got, tc.want)
		}
	}
	// A default is accepted only for a field that the shipped spec does not set.
	exact := shipped()
	constraints(exact)["matchPolicy"] = "Exact"
	stored := shipped()
	constraints(stored)["matchPolicy"] = "Equivalent"
	if admissionSpecAsShipped(stored, exact, defaults) {
		t.Errorf("the shipped spec sets a field, and the stored spec has the default there: the compare accepts it")
	}
	// The compare changes neither spec.
	before := shipped()
	constraints(before)["matchPolicy"] = "Equivalent"
	after := shipped()
	constraints(after)["matchPolicy"] = "Equivalent"
	admissionSpecAsShipped(after, shipped(), defaults)
	if !reflect.DeepEqual(before, after) {
		t.Errorf("the compare changed the stored spec: %v", after)
	}
	if admissionSpecAsShipped(nil, shipped(), defaults) {
		t.Errorf("an object with no spec is the shipped one")
	}
}

// A namespace selector that keeps the namespace of the PlatformAgent in and
// only leaves out other namespaces by name is taken out before the compare.
// Each other selector stays, and the spec is not changed.
func TestTheCompareTakesOutANamespaceSelectorThatOnlyLeavesOutOtherNamespaces(t *testing.T) {
	const namespace = "kubeagents-system"
	leftOut := func(names ...any) map[string]any {
		return map[string]any{"matchExpressions": []any{map[string]any{"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": names}}}
	}
	for _, tc := range []struct {
		name     string
		selector any
		takenOut bool
	}{
		{"the form of GKE Autopilot", leftOut("kube-system", "gke-gmp-system"), true},
		{"two expressions that leave out by name", map[string]any{"matchExpressions": []any{
			leftOut("kube-system")["matchExpressions"].([]any)[0], leftOut("gke-gmp-system")["matchExpressions"].([]any)[0],
		}}, true},
		{"an empty selector", map[string]any{}, true},
		{"it leaves out the namespace of the PlatformAgent", leftOut("kube-system", namespace), false},
		{"it takes namespaces in by name", map[string]any{"matchExpressions": []any{map[string]any{"key": "kubernetes.io/metadata.name", "operator": "In", "values": []any{namespace}}}}, false},
		{"it leaves out by another label", map[string]any{"matchExpressions": []any{map[string]any{"key": "team", "operator": "NotIn", "values": []any{"a"}}}}, false},
		{"it has a label beside the expression", map[string]any{"matchLabels": map[string]any{"team": "a"}, "matchExpressions": leftOut("kube-system")["matchExpressions"]}, false},
		{"it has a key that a selector does not have", map[string]any{"matchExpressions": leftOut("kube-system")["matchExpressions"], "aLaterField": "set"}, false},
		{"it is no selector", "kube-system", false},
	} {
		for _, field := range []string{admissionMatchConstraintsField, admissionMatchResourcesField} {
			spec := map[string]any{"failurePolicy": "Fail", field: map[string]any{"matchPolicy": "Equivalent", "namespaceSelector": tc.selector}}
			before := map[string]any{"failurePolicy": "Fail", field: map[string]any{"matchPolicy": "Equivalent", "namespaceSelector": tc.selector}}
			got := withoutNamespaceExclusions(spec, field, namespace)
			if _, kept := got[field].(map[string]any)["namespaceSelector"]; kept == tc.takenOut {
				t.Errorf("%s, in %s: the selector is taken out = %v, want %v", tc.name, field, !kept, tc.takenOut)
			}
			if got[field].(map[string]any)["matchPolicy"] != "Equivalent" || got["failurePolicy"] != "Fail" {
				t.Errorf("%s, in %s: another field changed: %v", tc.name, field, got)
			}
			if !reflect.DeepEqual(spec, before) {
				t.Errorf("%s, in %s: the stored spec changed: %v", tc.name, field, spec)
			}
		}
	}
	// A spec with no such field, and no spec, stay as they are.
	if got := withoutNamespaceExclusions(map[string]any{"policyName": "a"}, admissionMatchResourcesField, namespace); !reflect.DeepEqual(got, map[string]any{"policyName": "a"}) {
		t.Errorf("a spec with no matchResources: %v", got)
	}
	if got := withoutNamespaceExclusions(nil, admissionMatchResourcesField, namespace); got != nil {
		t.Errorf("no spec: %v", got)
	}
}

// The operator's own copy of the policy file holds the spec of the policy and
// of the binding, and it is the file of config/admission.
func TestTheOperatorEmbedsTheShippedPolicyFile(t *testing.T) {
	specs, err := shippedUnattendedWritesSpecs()
	if err != nil {
		t.Fatal(err)
	}
	policy, binding := loadAdmissionPolicyFile(t, unattendedWritesPolicyFile)
	for kind, typed := range map[string]any{unattendedWritesPolicyKind: policy.Spec, unattendedWritesBindingKind: binding.Spec} {
		want, err := json.Marshal(typed)
		if err != nil {
			t.Fatal(err)
		}
		var wantSpec map[string]any
		if err := json.Unmarshal(want, &wantSpec); err != nil {
			t.Fatal(err)
		}
		if !admissionSpecAsShipped(wantSpec, specs[kind], nil) {
			t.Errorf("the embedded spec of the %s is not the one of %s", kind, unattendedWritesPolicyFile)
		}
	}
	for _, d := range unattendedWritesPolicyDefaults {
		if len(d.path) == 0 || d.path[len(d.path)-1] == admissionSpecEachItem || d.value == "" {
			t.Errorf("the default %+v names no field or no value", d)
		}
	}
}

// The record is settled when the stored record holds the versions of the
// read and is settled, or this process read those versions for the settle
// time. Other versions, no version and "not in force" clear the flag. A new
// entry is checked only when the stored record is settled: the flag that the
// pass writes does not count for that pass.
func TestTheRecordIsSettledAndANewEntryIsCheckedOnlyAfterIt(t *testing.T) {
	entry := unattendedEntry("first", agentv1alpha1.AgentScheduleWriteFamilyProposal)
	list := []agentv1alpha1.AgentScheduleUnattendedWrite{entry}
	inForce := recordTestInForce()
	changed := inForce
	changed.binding.Generation++
	notInForce := unattendedWritesPolicyRead{notInForce: recordTestNotInForce}
	stored := func(settled bool) *agentv1alpha1.UnattendedWritesStatus {
		return &agentv1alpha1.UnattendedWritesStatus{Policy: &inForce.policy, Binding: &inForce.binding, Settled: settled}
	}
	for _, tc := range []struct {
		name         string
		stored       *agentv1alpha1.UnattendedWritesStatus
		read         unattendedWritesPolicyRead
		sawForSettle bool
		wantSettled  bool
		wantMark     agentv1alpha1.UnattendedWriteMark
		wantWhy      unattendedWriteUnusedReason
	}{
		{name: "not settled, and not seen for the settle time: the flag stays off",
			stored: stored(false), read: inForce, wantMark: recordUnchecked, wantWhy: unattendedWriteUnusedBeforeSettled},
		{name: "not settled, and seen for the settle time: the flag is set, and the new entry of this pass is unchecked",
			stored: stored(false), read: inForce, sawForSettle: true, wantSettled: true, wantMark: recordUnchecked, wantWhy: unattendedWriteUnusedBeforeSettled},
		{name: "settled: the flag is kept, also by a process that did not see the versions for the settle time, and a new entry is checked",
			stored: stored(true), read: inForce, wantSettled: true, wantMark: recordChecked},
		{name: "settled, and another version: the flag is cleared",
			stored: stored(true), read: changed, sawForSettle: true, wantMark: recordUnchecked, wantWhy: unattendedWriteUnusedPolicyChanged},
		{name: "settled, and not in force: the flag is cleared",
			stored: stored(true), read: notInForce, sawForSettle: true, wantMark: recordUnchecked, wantWhy: unattendedWriteUnusedNotInForce},
		{name: "no record: the flag is off, also when the process saw the versions for the settle time",
			stored: nil, read: inForce, sawForSettle: true, wantMark: recordUnchecked, wantWhy: unattendedWriteUnusedBeforeInForce},
	} {
		record, use, unused := nextUnattendedWritesRecord(tc.stored, list, tc.read, tc.sawForSettle)
		if record.Settled != tc.wantSettled {
			t.Errorf("%s: settled = %v, want %v", tc.name, record.Settled, tc.wantSettled)
		}
		if mark := recordTestMarks(t, record, list)[entry.Name]; mark != tc.wantMark || (len(use) == 1) != (tc.wantMark == recordChecked) {
			t.Errorf("%s: the new entry has the mark %q and %d entries are used, want %q", tc.name, mark, len(use), tc.wantMark)
		}
		var wantUnused []unattendedWriteUnused
		if tc.wantWhy != "" {
			wantUnused = []unattendedWriteUnused{{name: entry.Name, why: tc.wantWhy}}
		}
		if !slices.Equal(unused, wantUnused) {
			t.Errorf("%s: unused = %+v, want %+v", tc.name, unused, wantUnused)
		}
	}

	// A known digest keeps its mark with a record that is not settled.
	known := stored(false)
	known.Entries = []agentv1alpha1.UnattendedWriteEntryStatus{{Digest: unattendedWriteDigest(entry), Mark: recordChecked}}
	if _, use, unused := nextUnattendedWritesRecord(known, list, inForce, false); len(use) != 1 || len(unused) != 0 {
		t.Errorf("a checked entry with a record that is not settled: use = %v, unused = %+v, want the entry used", recordTestNames(use), unused)
	}
	// The text of the new reason says when to set an entry.
	text := unattendedWritesUnusedMessage([]unattendedWriteUnused{{name: entry.Name, why: unattendedWriteUnusedBeforeSettled}}, "")
	for _, want := range []string{entry.Name + ": each one was set before status.unattendedWrites.settled was true; set an entry after it is true", "status.unattendedWrites.settled is true, and set it again"} {
		if !strings.Contains(text, want) {
			t.Errorf("the text does not hold %q: %s", want, text)
		}
	}
}

// unattendedTestClock is a clock that a test moves. It stands for the clock
// of one operator process.
type unattendedTestClock struct {
	now time.Time
}

// unattendedTestClockOf gives r, which stands for one operator process, a
// clock of its own that starts at start.
func unattendedTestClockOf(r *PlatformAgentReconciler, start time.Time) *unattendedTestClock {
	clock := &unattendedTestClock{now: start}
	r.unattendedWritesProcess().now = func() time.Time { return clock.now }
	return clock
}

// pastTheSettleTime moves the clock by more than the settle time.
func (c *unattendedTestClock) pastTheSettleTime() {
	c.now = c.now.Add(unattendedWritesSettle + unattendedWritesSettleMargin)
}

// The memory of one process: the first sight of a pair of versions starts the
// time, the same versions keep it, another pair starts it again, a read that
// is not in force clears it, and a failed read leaves it as it is.
func TestAProcessRemembersSinceWhenItSawTheVersions(t *testing.T) {
	clock := &unattendedTestClock{now: time.Unix(1000, 0)}
	process := &unattendedWritesProcess{now: func() time.Time { return clock.now }}
	inForce := recordTestInForce()
	changed := inForce
	changed.policy.UID = "another-policy-uid"
	first := clock.now
	if since, ok := process.sawSince(inForce); !ok || !since.Equal(first) {
		t.Errorf("the first sight: since %v, ok %v, want %v", since, ok, first)
	}
	clock.pastTheSettleTime()
	if since, ok := process.sawSince(inForce); !ok || !since.Equal(first) {
		t.Errorf("the same versions later: since %v, ok %v, want the first sight %v", since, ok, first)
	}
	if since, ok := process.sawSince(unattendedWritesPolicyRead{failed: "the read failed"}); ok || !since.IsZero() {
		t.Errorf("a failed read: since %v, ok %v, want no time", since, ok)
	}
	if since, ok := process.sawSince(inForce); !ok || !since.Equal(first) {
		t.Errorf("after a failed read: since %v, ok %v, want the first sight %v", since, ok, first)
	}
	if since, ok := process.sawSince(changed); !ok || !since.Equal(clock.now) {
		t.Errorf("another pair of versions: since %v, ok %v, want the time of this read %v", since, ok, clock.now)
	}
	if _, ok := process.sawSince(unattendedWritesPolicyRead{notInForce: recordTestNotInForce}); ok {
		t.Errorf("a read that is not in force gives a time")
	}
	clock.pastTheSettleTime()
	if since, ok := process.sawSince(changed); !ok || !since.Equal(clock.now) {
		t.Errorf("in force again: since %v, ok %v, want the time of this read %v: the read that was not in force cleared the memory", since, ok, clock.now)
	}
}
