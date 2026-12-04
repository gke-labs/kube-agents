package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

func foundMemory() UserMemory {
	return UserMemory{
		Version: UserMemoryVersion,
		Status:  UserMemoryFound,
		Scope:   UserMemoryScopePersonal,
		Items: []UserMemoryItem{
			{ID: "m1", Scope: UserMemoryItemYou, Saved: "2026-11-30", Standing: true, Text: "Prefers short answers."},
			{ID: "m2", Scope: UserMemoryItemTeam, Text: "Prod is us-east4."},
		},
	}
}

// The part round-trips beside other parts, and a turn without one reads as
// carrying no memory.
func TestTheUserMemoryPartRoundTrips(t *testing.T) {
	part, err := UserMemoryPart(foundMemory())
	if err != nil {
		t.Fatal(err)
	}
	reply, err := ReplyToPart(ReplyTo{TaskID: "t1"})
	if err != nil {
		t.Fatal(err)
	}
	got, ok, err := UserMemoryOf([]Part{{Kind: "text", Text: "hi"}, reply, part})
	if err != nil || !ok {
		t.Fatalf("UserMemoryOf = ok %v err %v", ok, err)
	}
	if len(got.Items) != 2 || got.Items[0].Text != "Prefers short answers." || !got.Items[0].Standing {
		t.Fatalf("round trip = %+v", got)
	}
	if _, ok, err := UserMemoryOf([]Part{{Kind: "text", Text: "hi"}, reply}); ok || err != nil {
		t.Fatalf("no part: ok %v err %v", ok, err)
	}
}

func TestTheUserMemoryPartRefusesWhatAReaderMustNotActOn(t *testing.T) {
	for _, tc := range []struct {
		name string
		edit func(*UserMemory)
	}{
		{"another version", func(m *UserMemory) { m.Version = 2 }},
		{"an unknown scope", func(m *UserMemory) { m.Scope = "all" }},
		{"an unknown status", func(m *UserMemory) { m.Status = "maybe" }},
		{"found with no items", func(m *UserMemory) { m.Items = nil }},
		{"no match with items", func(m *UserMemory) { m.Status = UserMemoryNoMatch }},
		{"unreachable with items", func(m *UserMemory) { m.Status = UserMemoryUnreachable }},
		{"a personal note on a shared turn", func(m *UserMemory) { m.Scope = UserMemoryScopeShared }},
		{"an item with no id", func(m *UserMemory) { m.Items[1].ID = "" }},
		{"a repeated id", func(m *UserMemory) { m.Items[1].ID = "m1" }},
		{"an item scope it doesn't know", func(m *UserMemory) { m.Items[1].Scope = "org" }},
		{"an empty note", func(m *UserMemory) { m.Items[1].Text = "" }},
		{"notes past the text cap", func(m *UserMemory) {
			m.Items = nil
			for i := 0; i*UserMemoryItemTextCap <= UserMemoryTextCap; i++ {
				m.Items = append(m.Items, UserMemoryItem{ID: string(rune('A' + i)), Scope: UserMemoryItemTeam, Text: strings.Repeat("x", UserMemoryItemTextCap)})
			}
		}},
		{"a note past the item cap", func(m *UserMemory) { m.Items[1].Text = strings.Repeat("x", UserMemoryItemTextCap+1) }},
		{"an id a reader can't write as it is", func(m *UserMemory) { m.Items[1].ID = "a b>" }},
		{"an id past its cap", func(m *UserMemory) { m.Items[1].ID = strings.Repeat("a", UserMemoryItemIDMax+1) }},
		{"a saved date that isn't one", func(m *UserMemory) { m.Items[1].Saved = "yesterday" }},
		{"items past the cap", func(m *UserMemory) {
			m.Items = nil
			for i := 0; i <= UserMemoryMaxItems; i++ {
				m.Items = append(m.Items, UserMemoryItem{ID: string(rune('A' + i)), Scope: UserMemoryItemTeam, Text: "x"})
			}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := foundMemory()
			tc.edit(&m)
			if _, err := UserMemoryPart(m); err == nil {
				t.Fatal("UserMemoryPart accepted it")
			}
			// A reader refuses it too, whatever wrote the part.
			raw := mustWrap(t, m)
			if _, ok, err := UserMemoryOf([]Part{raw}); !ok || err == nil {
				t.Fatalf("UserMemoryOf = ok %v err %v, want refused", ok, err)
			}
		})
	}
}

func TestTheUserMemoryPartAcceptsTheEmptyStatuses(t *testing.T) {
	for _, status := range []string{UserMemoryNoMatch, UserMemoryUnreachable} {
		for _, scope := range []string{UserMemoryScopePersonal, UserMemoryScopeShared} {
			if _, err := UserMemoryPart(UserMemory{Version: UserMemoryVersion, Status: status, Scope: scope}); err != nil {
				t.Errorf("%s/%s: %v", status, scope, err)
			}
		}
	}
}

func TestASecondUserMemoryPartIsRefused(t *testing.T) {
	part, err := UserMemoryPart(foundMemory())
	if err != nil {
		t.Fatal(err)
	}
	if _, ok, err := UserMemoryOf([]Part{part, part}); !ok || err == nil {
		t.Fatalf("two parts: ok %v err %v", ok, err)
	}
}

func mustWrap(t *testing.T, m UserMemory) Part {
	t.Helper()
	data, err := json.Marshal(map[string]UserMemory{userMemoryKey: m})
	if err != nil {
		t.Fatal(err)
	}
	return Part{Kind: "data", Data: data}
}
