package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestUserMemoryRPCSubjects(t *testing.T) {
	t.Parallel()
	const pod = "chat-otter-a001"
	askSubj := UserMemoryAskSubject(pod)
	if askSubj != "memory.session.ask."+pod {
		t.Fatalf("UserMemoryAskSubject = %q", askSubj)
	}
	if strings.HasPrefix(askSubj, "a2a.") {
		t.Fatalf("ask subject %q must live outside a2a.*", askSubj)
	}
	gotPod, err := ParseUserMemoryAskSubject(askSubj)
	if err != nil || gotPod != pod {
		t.Fatalf("ParseUserMemoryAskSubject(%q) = (%q, %v), want %q", askSubj, gotPod, err, pod)
	}
	for _, bad := range []string{
		"", "memory.session.ask.", "memory.session.ask.*", "memory.session.ask.>",
		"memory.session.ask.a.b", "credential.session.turn.a", "memory.session.ask.a b",
	} {
		if p, err := ParseUserMemoryAskSubject(bad); err == nil {
			t.Errorf("ParseUserMemoryAskSubject(%q) accepted %q", bad, p)
		}
	}

	replySubj := UserMemoryReplySubject(pod, "r123")
	if replySubj != "memory.session.reply."+pod+".r123" {
		t.Fatalf("UserMemoryReplySubject = %q", replySubj)
	}
	if strings.HasPrefix(replySubj, "a2a.") {
		t.Fatalf("reply subject %q must live outside a2a.*", replySubj)
	}
	if !ValidUserMemoryReplySubject(pod, replySubj) {
		t.Fatalf("ValidUserMemoryReplySubject(%q, %q) = false, want true", pod, replySubj)
	}
	for _, bad := range []string{
		"", UserMemoryReplySubject("other-pod", "r123"),
		"memory.session.reply." + pod + ".",
		"memory.session.reply." + pod + ".a.b",
		"memory.session.reply." + pod + ".*",
		"_INBOX.gateway.1",
	} {
		if ValidUserMemoryReplySubject(pod, bad) {
			t.Errorf("ValidUserMemoryReplySubject(%q, %q) = true, want false", pod, bad)
		}
	}
}

func TestUserMemoryEnabledPartRoundTripAndValidation(t *testing.T) {
	t.Parallel()
	for _, state := range []string{
		UserMemoryStateAttributed,
		UserMemoryStateSharedSpace,
		UserMemoryStateUnattributable,
		UserMemoryStateUnattended,
	} {
		part, err := UserMemoryEnabledPart(UserMemoryEnabled{State: state})
		if err != nil {
			t.Fatalf("UserMemoryEnabledPart(%q): %v", state, err)
		}
		got, found, err := UserMemoryEnabledOf([]Part{part})
		if err != nil || !found || got.State != state {
			t.Fatalf("UserMemoryEnabledOf(%q) = (%+v, %v, %v)", state, got, found, err)
		}
		payload, _ := json.Marshal(Message{Role: "user", Parts: []Part{{Kind: "text", Text: "hi"}, part}})
		ext, found, err := ExtractUserMemoryEnabled(payload)
		if err != nil || !found || ext == nil || ext.State != state {
			t.Fatalf("ExtractUserMemoryEnabled(%q) = (%+v, %v, %v)", state, ext, found, err)
		}
	}

	// Absent returns found=false, nil error.
	if _, found, err := UserMemoryEnabledOf([]Part{{Kind: "text", Text: "hi"}}); err != nil || found {
		t.Fatalf("absent part: found=%v err=%v", found, err)
	}

	// Invalid states, unknown fields, duplicate parts, and extra keys are refused.
	for _, state := range []string{"", UserMemoryStateOff, UserMemoryStateUnavailable, "custom"} {
		if _, err := UserMemoryEnabledPart(UserMemoryEnabled{State: state}); err == nil {
			t.Errorf("UserMemoryEnabledPart(%q) accepted invalid state", state)
		}
	}
	validPart, _ := UserMemoryEnabledPart(UserMemoryEnabled{State: UserMemoryStateAttributed})
	if _, _, err := UserMemoryEnabledOf([]Part{validPart, validPart}); err == nil {
		t.Error("duplicate userMemoryEnabled parts accepted")
	}
	for _, raw := range []string{
		`{"userMemoryEnabled":{"state":"attributed","extra":true}}`,
		`{"userMemoryEnabled":{"state":"attributed"},"other":1}`,
		`{"userMemoryEnabled":{"state":"off"}}`,
		`{"userMemoryEnabled":{"state":"unknown"}}`,
	} {
		if _, _, err := UserMemoryEnabledOf([]Part{{Kind: "data", Data: json.RawMessage(raw)}}); err == nil {
			t.Errorf("malformed userMemoryEnabled accepted: %s", raw)
		}
	}
	// Trailing tokens/braces on the outer part JSON are malformed and ignored
	// as non-matching wrapper objects rather than accepted.
	for _, raw := range []string{
		`{"userMemoryEnabled":{"state":"attributed"}}}`,
		`{"userMemoryEnabled":{"state":"attributed"}}{}`,
		`{"userMemoryEnabled":{"state":"attributed"}} trailing`,
	} {
		if got, found, err := UserMemoryEnabledOf([]Part{{Kind: "data", Data: json.RawMessage(raw)}}); found || err != nil {
			t.Errorf("UserMemoryEnabledOf(%q) = (%+v, %v, %v), want not found on malformed JSON", raw, got, found, err)
		}
	}
}

func TestUserMemoryAskRoundTripAndValidation(t *testing.T) {
	t.Parallel()
	valid := []UserMemoryAsk{
		{Op: UserMemoryOpRemember, Task: "t-1", Text: "primary cluster is prod-a"},
		{Op: UserMemoryOpRemember, Task: "t-1", Text: "freeze on fridays", Scope: UserMemoryScopeShared},
		{Op: UserMemoryOpForget, Task: "t-1", ID: "n-0123456789abcdef"},
		{Op: UserMemoryOpForget, Task: "t-1", ID: "freeze", Scope: UserMemoryScopeShared},
		{Op: UserMemoryOpForgetAll, Task: "t-1"},
		{Op: UserMemoryOpForgetAll, Task: "t-1", Scope: UserMemoryScopePersonal},
		{Op: UserMemoryOpList, Task: "t-1"},
		{Op: UserMemoryOpList, Task: "t-1", Scope: UserMemoryScopeShared},
	}
	for _, tc := range valid {
		raw, err := MarshalUserMemoryAsk(tc)
		if err != nil {
			t.Fatalf("MarshalUserMemoryAsk(%+v): %v", tc, err)
		}
		got, err := ParseUserMemoryAsk(raw)
		if err != nil || got != tc {
			t.Fatalf("ParseUserMemoryAsk(%s) = (%+v, %v), want %+v", raw, got, err, tc)
		}
	}

	invalid := []UserMemoryAsk{
		{Op: UserMemoryOpRemember, Task: "", Text: "x"},
		{Op: UserMemoryOpRemember, Task: "bad.task", Text: "x"},
		{Op: UserMemoryOpRemember, Task: "t-1", Text: "   "},
		{Op: UserMemoryOpRemember, Task: "t-1", Text: strings.Repeat("x", UserMemoryMaxEntryBytes+1)},
		{Op: UserMemoryOpRemember, Task: "t-1", Text: "x", ID: "n-1"},
		{Op: UserMemoryOpRemember, Task: "t-1", Text: "x", Scope: "global"},
		{Op: UserMemoryOpForget, Task: "t-1", ID: "  "},
		{Op: UserMemoryOpForget, Task: "t-1", ID: strings.Repeat("a", UserMemoryForgetQueryMaxBytes+1)},
		{Op: UserMemoryOpForget, Task: "t-1", ID: "n-1", Text: "x"},
		{Op: UserMemoryOpForgetAll, Task: "t-1", Scope: UserMemoryScopeShared},
		{Op: UserMemoryOpForgetAll, Task: "t-1", Text: "x"},
		{Op: UserMemoryOpList, Task: "t-1", ID: "n-1"},
		{Op: "delete_bank", Task: "t-1"},
	}
	for _, tc := range invalid {
		if _, err := MarshalUserMemoryAsk(tc); err == nil {
			t.Errorf("MarshalUserMemoryAsk accepted invalid ask: %+v", tc)
		}
	}

	// Unknown fields (such as a spoofed user_id!) and trailing tokens must be rejected strictly.
	for _, raw := range []string{
		`{"op":"remember","task":"t-1","text":"hi","user_id":"alice"}`,
		`{"op":"list_memories","task":"t-1"} trailing`,
		`{"op":"list_memories","task":"t-1"}}`,
		`{"op":"list_memories","task":"t-1"}{"op":"list_memories","task":"t-1"}`,
		strings.Repeat(" ", UserMemoryAskMaxBytes+1),
	} {
		if _, err := ParseUserMemoryAsk([]byte(raw)); err == nil {
			t.Errorf("ParseUserMemoryAsk accepted invalid raw: %q", raw[:min(len(raw), 64)])
		}
	}
}

func TestUserMemoryAnswerRoundTripAndValidation(t *testing.T) {
	t.Parallel()
	// Verify answer caps are decoupled from pre-turn recall caps
	// (UserMemoryMaxEntries=50, UserMemoryMaxTotalBytes=16 KiB): 60 entries and
	// >16 KiB total text both fit within UserMemoryAnswerMax*.
	sixtyEntries := make([]UserMemoryEntry, UserMemoryMaxEntries+10)
	for i := range sixtyEntries {
		sixtyEntries[i] = UserMemoryEntry{Scope: UserMemoryScopePersonal, Text: "note"}
	}
	aboveRecallTotal := make([]UserMemoryEntry, 10)
	for i := range aboveRecallTotal {
		aboveRecallTotal[i] = UserMemoryEntry{Scope: UserMemoryScopePersonal, Text: strings.Repeat("a", UserMemoryMaxEntryBytes)}
	}
	valid := []UserMemoryAnswer{
		{OK: true, Note: &UserMemoryEntry{ID: "n-1", Scope: UserMemoryScopePersonal, Text: "prefers short answers", UpdatedAt: "2026-12-19T12:00:00Z"}},
		{OK: true, Entries: []UserMemoryEntry{{ID: "n-1", Scope: UserMemoryScopeShared, Text: "freeze on fridays"}}},
		{OK: true, Entries: []UserMemoryEntry{{ID: "n-2", Scope: UserMemoryScopePersonal, Text: "truncated listing"}}, Truncated: true},
		{OK: true, Entries: sixtyEntries},
		{OK: true, Entries: aboveRecallTotal},
		{OK: true, Removed: 2},
		{Error: "personal memory is unavailable in a shared group"},
	}
	for _, tc := range valid {
		raw, err := MarshalUserMemoryAnswer(tc)
		if err != nil {
			t.Fatalf("MarshalUserMemoryAnswer(%+v): %v", tc, err)
		}
		got, err := ParseUserMemoryAnswer(raw)
		if err != nil {
			t.Fatalf("ParseUserMemoryAnswer(%s): %v", raw, err)
		}
		if got.OK != tc.OK || got.Error != tc.Error || got.Removed != tc.Removed || got.Truncated != tc.Truncated || len(got.Entries) != len(tc.Entries) {
			t.Fatalf("round-trip mismatch: got %+v, want %+v", got, tc)
		}
	}

	tooMany := make([]UserMemoryEntry, UserMemoryAnswerMaxEntries+1)
	for i := range tooMany {
		tooMany[i] = UserMemoryEntry{Scope: UserMemoryScopePersonal, Text: "x"}
	}
	overTotal := make([]UserMemoryEntry, 0, UserMemoryAnswerMaxTotalBytes/UserMemoryMaxEntryBytes+1)
	chunk := strings.Repeat("a", UserMemoryMaxEntryBytes)
	for len(overTotal)*UserMemoryMaxEntryBytes <= UserMemoryAnswerMaxTotalBytes {
		overTotal = append(overTotal, UserMemoryEntry{Scope: UserMemoryScopePersonal, Text: chunk})
	}
	// Heavy JSON escaping: "<" encodes to "\u003c" (6 bytes), so 17000 bytes of
	// "<" stays well under UserMemoryAnswerMaxTotalBytes (60 KiB) while
	// exceeding UserMemoryAnswerMaxBytes (96 KiB).
	escapedChunk := strings.Repeat("<", UserMemoryMaxEntryBytes)
	overEncoded := make([]UserMemoryEntry, 9)
	for i := range overEncoded {
		overEncoded[i] = UserMemoryEntry{Scope: UserMemoryScopeShared, Text: escapedChunk}
	}

	invalid := []UserMemoryAnswer{
		{},
		{OK: true, Error: "both"},
		{Error: strings.Repeat("e", UserMemoryErrorMaxBytes+1)},
		{Error: "nope", Removed: 1},
		{Error: "nope", Truncated: true},
		{OK: true, Removed: -1},
		{OK: true, Note: &UserMemoryEntry{Scope: "global", Text: "x"}},
		{OK: true, Entries: []UserMemoryEntry{{Scope: UserMemoryScopePersonal, Text: "   "}}},
		{OK: true, Entries: tooMany},
		{OK: true, Entries: overTotal},
		{OK: true, Entries: overEncoded},
	}
	for _, tc := range invalid {
		if _, err := MarshalUserMemoryAnswer(tc); err == nil {
			t.Errorf("MarshalUserMemoryAnswer accepted invalid answer: %+v", tc)
		}
	}

	for _, raw := range []string{
		`{"ok":true}}`,
		`{"ok":true} trailing`,
		`{"ok":true,"extra":1}`,
		`{"ok":true` + strings.Repeat(" ", UserMemoryAnswerMaxBytes) + `}`,
	} {
		if _, err := ParseUserMemoryAnswer([]byte(raw)); err == nil {
			t.Errorf("ParseUserMemoryAnswer accepted invalid raw: %q", raw[:min(len(raw), 64)])
		}
	}
}
