package gateway

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// The adapter asks Hindsight under the scope's own recall tags, with the
// gateway's query and token hint, and maps each result to a store-neutral
// note: its id, whose it is from the tag it was filed under, its date.
func TestHindsightRecallSendsTheScopeAndMapsNotes(t *testing.T) {
	scope := usermemory.Scope{State: usermemory.StateAttributed, UserTag: "user:abc"}
	var got memory.RecallQuery
	var bank string
	h := hindsightUserMemory{c: recallerFunc(func(b string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
		bank, got = b, q
		return []memory.HindsightRecallResult{
			{ID: "p1", Text: "Prefers terse answers.", Tags: []string{"user:abc"}, MentionedAt: "2026-11-30T10:00:00Z"},
			{ID: "s1", Text: "Prod is in us-east4.", Tags: []string{usermemory.SharedTag}},
			{ID: "o1", Text: "someone else's", Tags: []string{"user:other"}},
		}, nil
	})}
	notes, err := h.Recall(context.Background(), scope, "where is prod?", 700)
	if err != nil {
		t.Fatal(err)
	}
	if bank != userMemoryBank || got.Query != "where is prod?" || got.MaxTokens != 700 || !reflect.DeepEqual(got.Tags, scope.RecallTags()) {
		t.Errorf("asked bank %q with %+v", bank, got)
	}
	want := []usermemory.Note{
		{ID: "p1", Shared: false, Saved: time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC), Text: "Prefers terse answers."},
		{ID: "s1", Shared: true, Text: "Prod is in us-east4."},
	}
	if !reflect.DeepEqual(notes, want) {
		t.Errorf("notes = %+v\nwant    %+v", notes, want)
	}
}

// A bank that doesn't exist yet is empty, not an error; any other failure
// is passed up for the gateway to count.
func TestHindsightRecallBeforeTheBankExistsIsEmpty(t *testing.T) {
	for _, tc := range []struct {
		name    string
		err     error
		wantErr bool
	}{
		{"missing bank", fmt.Errorf("hindsight POST /memories/recall returned 404: %w", memory.ErrBankNotFound), false},
		{"any other failure", errors.New("hindsight POST /memories/recall returned 500"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := hindsightUserMemory{c: recallerFunc(func(string, memory.RecallQuery) ([]memory.HindsightRecallResult, error) { return nil, tc.err })}
			notes, err := h.Recall(context.Background(), usermemory.Scope{State: usermemory.StateSharedSpace}, "q", 100)
			if (err != nil) != tc.wantErr || notes != nil {
				t.Fatalf("notes %v err %v, want nil notes and error %v", notes, err, tc.wantErr)
			}
		})
	}
}

// Whose a note is: the person's tag on a personal scope, the team's tag
// otherwise; a note with neither, or a person's note on a team-only scope,
// is not this turn's to read.
func TestHindsightNoteShared(t *testing.T) {
	personal := usermemory.Scope{State: usermemory.StateAttributed, UserTag: "user:abc"}
	team := usermemory.Scope{State: usermemory.StateSharedSpace}
	for _, tc := range []struct {
		name       string
		scope      usermemory.Scope
		tags       []string
		shared, ok bool
	}{
		{"the person's", personal, []string{"user:abc"}, false, true},
		{"both tags reads as the person's", personal, []string{usermemory.SharedTag, "user:abc"}, false, true},
		{"the team's", personal, []string{usermemory.SharedTag}, true, true},
		{"another person's", personal, []string{"user:other"}, false, false},
		{"untagged", personal, nil, false, false},
		{"a person's tag on a team-only turn", team, []string{"user:abc"}, false, false},
		{"the team's on a team-only turn", team, []string{usermemory.SharedTag}, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			shared, ok := hindsightNoteShared(tc.scope, tc.tags)
			if shared != tc.shared || ok != tc.ok {
				t.Errorf("= %v %v, want %v %v", shared, ok, tc.shared, tc.ok)
			}
		})
	}
}

func TestHindsightSaved(t *testing.T) {
	for in, want := range map[string]time.Time{
		"2026-11-30T10:00:00Z": time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC),
		"2026-11-30":           time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC),
		"":                     {},
		"yesterday":            {},
		"2026-13-01":           {},
	} {
		if got := hindsightSaved(in); !got.Equal(want) {
			t.Errorf("hindsightSaved(%q) = %v, want %v", in, got, want)
		}
	}
}

// recallerFunc answers RecallScoped from fn.
type recallerFunc func(bank string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error)

func (f recallerFunc) RecallScoped(_ context.Context, bank string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
	return f(bank, q)
}
