package lib

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

func TestSessionToolSubjectsAndIsolation(t *testing.T) {
	t.Parallel()

	if got := SessionToolAskSubject("sess-1"); got != "tools.session.ask.sess-1" {
		t.Fatalf("ask subject = %q", got)
	}
	if got := SessionToolReplySubject("sess-1", "req42"); got != "tools.session.reply.sess-1.req42" {
		t.Fatalf("reply subject = %q", got)
	}
	for _, s := range []string{
		SessionToolAskWildcard,
		SessionToolReplyWildcard,
		SessionToolAskSubject("p"),
		SessionToolReplySubject("p", "r1"),
	} {
		if strings.HasPrefix(s, "a2a.") || strings.HasPrefix(s, "_INBOX.") {
			t.Errorf("subject %q must stay outside a2a.* and _INBOX", s)
		}
	}

	pod, ok := ParseSessionToolAskSubject("tools.session.ask.sess-1")
	if !ok || pod != "sess-1" {
		t.Fatalf("ParseSessionToolAskSubject = (%q, %v), want (sess-1, true)", pod, ok)
	}
	for _, bad := range []string{
		"tools.session.ask.",
		"tools.session.ask.a.b",
		"tools.session.ask.*",
		"tools.session.ask.>",
		"tools.session.ask.a b",
		"a2a.tools.session.ask.sess-1",
	} {
		if got, ok := ParseSessionToolAskSubject(bad); ok {
			t.Errorf("ParseSessionToolAskSubject(%q) = %q, want rejected", bad, got)
		}
	}

	if !ValidSessionToolReplySubject("sess-1", "tools.session.reply.sess-1.r1") {
		t.Fatal("valid reply subject rejected")
	}
	for _, bad := range []string{
		"tools.session.reply.sess-2.r1",
		"tools.session.reply.sess-1.",
		"tools.session.reply.sess-1.r1.r2",
		"tools.session.reply.sess-1.*",
		"tools.session.reply.sess-1.>",
		"_INBOX.sess-1.r1",
		"",
	} {
		if ValidSessionToolReplySubject("sess-1", bad) {
			t.Errorf("ValidSessionToolReplySubject(sess-1, %q) = true, want false", bad)
		}
	}
	if ValidSessionToolReplySubject("a.b", "tools.session.reply.a.b.r1") {
		t.Error("multi-token pod accepted")
	}
}

func TestSessionToolNameValidation(t *testing.T) {
	t.Parallel()

	for _, good := range []string{"a", "memory_search", "tool_2_v1", "a" + strings.Repeat("b", 63)} {
		if !ValidSessionToolName(good) {
			t.Errorf("ValidSessionToolName(%q) = false, want true", good)
		}
	}
	for _, bad := range []string{"", "A", "0tool", "_tool", "a-b", "a.b", "a b", "a\n", "a" + strings.Repeat("b", 64)} {
		if ValidSessionToolName(bad) {
			t.Errorf("ValidSessionToolName(%q) = true, want false", bad)
		}
	}
}

func TestSessionToolsPartRoundTripAndValidation(t *testing.T) {
	t.Parallel()

	want := SessionToolsPayload{
		Tools: []SessionToolDecl{
			{
				Name:        "search_notes",
				Description: "Search user notes",
				Parameters:  json.RawMessage(`{"type":"object","properties":{"q":{"type":"string"}}}`),
				ReadOnly:    true,
			},
			{
				Name:        "save_note",
				Description: "Save a note",
			},
		},
	}
	part, err := SessionToolsPart(want)
	if err != nil {
		t.Fatalf("SessionToolsPart: %v", err)
	}
	got, found, err := SessionToolsOf([]Part{{Kind: "text", Text: "hi"}, part})
	if err != nil || !found {
		t.Fatalf("SessionToolsOf = (%+v, %v, %v)", got, found, err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("round trip mismatch:\n got: %+v\nwant: %+v", got, want)
	}

	// Empty list is valid; absent part returns found=false, err=nil.
	emptyPart, err := SessionToolsPart(SessionToolsPayload{Tools: []SessionToolDecl{}})
	if err != nil {
		t.Fatalf("empty tools list: %v", err)
	}
	gotEmpty, found, err := SessionToolsOf([]Part{emptyPart})
	if err != nil || !found || gotEmpty.Tools == nil || len(gotEmpty.Tools) != 0 {
		t.Fatalf("empty round trip = (%+v, %v, %v)", gotEmpty, found, err)
	}
	if _, found, err := SessionToolsOf([]Part{{Kind: "text", Text: "hi"}}); err != nil || found {
		t.Fatalf("absent part = (%v, %v), want (false, nil)", found, err)
	}

	// Oversized unrelated data part is skipped without error.
	otherBig := Part{Kind: "data", Data: json.RawMessage(`{"other":"` + strings.Repeat("x", SessionToolsPartMaxBytes+100) + `"}`)}
	if _, found, err := SessionToolsOf([]Part{otherBig}); err != nil || found {
		t.Fatalf("unrelated big part = (%v, %v), want (false, nil)", found, err)
	}

	tooMany := make([]SessionToolDecl, SessionToolsMaxTools+1)
	for i := range tooMany {
		tooMany[i] = SessionToolDecl{Name: fmt.Sprintf("t_%d", i), Description: "ok"}
	}
	oversized := make([]SessionToolDecl, 20)
	for i := range oversized {
		oversized[i] = SessionToolDecl{Name: fmt.Sprintf("big_%d", i), Description: strings.Repeat("d", SessionToolDescMaxBytes)}
	}
	for name, bad := range map[string]SessionToolsPayload{
		"nil tools":       {},
		"too many":        {Tools: tooMany},
		"invalid name":    {Tools: []SessionToolDecl{{Name: "Bad-Name", Description: "d"}}},
		"duplicate name":  {Tools: []SessionToolDecl{{Name: "dup", Description: "a"}, {Name: "dup", Description: "b"}}},
		"empty desc":      {Tools: []SessionToolDecl{{Name: "ok", Description: ""}}},
		"long desc":       {Tools: []SessionToolDecl{{Name: "ok", Description: strings.Repeat("a", SessionToolDescMaxBytes+1)}}},
		"params array":    {Tools: []SessionToolDecl{{Name: "ok", Description: "d", Parameters: json.RawMessage(`[]`)}}},
		"params null":     {Tools: []SessionToolDecl{{Name: "ok", Description: "d", Parameters: json.RawMessage(`null`)}}},
		"params too big":  {Tools: []SessionToolDecl{{Name: "ok", Description: "d", Parameters: json.RawMessage(`{"x":"` + strings.Repeat("a", SessionToolParamsMaxBytes) + `"}`)}}},
		"params escaped":  {Tools: []SessionToolDecl{{Name: "ok", Description: "d", Parameters: json.RawMessage(`{"x":"` + strings.Repeat("<>&", 500) + `"}`)}}},
		"part over limit": {Tools: oversized},
	} {
		if _, err := SessionToolsPart(bad); err == nil {
			t.Errorf("%s: SessionToolsPart accepted invalid payload", name)
		}
	}

	// HTML-escaped characters (<, >, &) that still fit within SessionToolParamsMaxBytes
	// after json.Marshal must round-trip cleanly through SessionToolsOf.
	escapedFit := SessionToolsPayload{
		Tools: []SessionToolDecl{{
			Name:        "html_fit",
			Description: "near cap with HTML chars",
			Parameters:  json.RawMessage(`{"x":"` + strings.Repeat("<>&", 450) + `"}`),
		}},
	}
	escapedPart, err := SessionToolsPart(escapedFit)
	if err != nil {
		t.Fatalf("SessionToolsPart(escapedFit): %v", err)
	}
	if _, found, err := SessionToolsOf([]Part{escapedPart}); err != nil || !found {
		t.Fatalf("SessionToolsOf(escapedFit) = (found=%v, err=%v), want (true, nil)", found, err)
	}

	for name, parts := range map[string][]Part{
		"two parts":      {emptyPart, emptyPart},
		"extra wrap key": {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[]},"extra":1}`)}},
		"unknown field":  {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[],"x":1}}`)}},
		"unknown decl":   {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[{"name":"a","description":"d","x":1}]}}`)}},
		"null payload":   {{Kind: "data", Data: json.RawMessage(`{"sessionTools":null}`)}},
		"null tools":     {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":null}}`)}},
		"null params":    {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[{"name":"a","description":"d","parameters":null}]}}`)}},
		"over max bytes": {{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[{"name":"a","description":"` + strings.Repeat(" ", SessionToolsPartMaxBytes) + `"}]}}`)}},
	} {
		if _, found, err := SessionToolsOf(parts); err == nil || !found {
			t.Errorf("%s: SessionToolsOf = (found=%v, err=%v), want (true, error)", name, found, err)
		}
	}
}

func TestSessionToolRequestCodec(t *testing.T) {
	t.Parallel()

	for _, want := range []SessionToolRequest{
		{TaskID: "task-1", Tool: "search_notes", Args: json.RawMessage(`{"q":"hello"}`)},
		{TaskID: "task-2", Tool: "ping"},
		{TaskID: "task-3", Tool: "ping", Args: json.RawMessage(`{}`)},
	} {
		data, err := MarshalSessionToolRequest(want)
		if err != nil {
			t.Fatalf("marshal %+v: %v", want, err)
		}
		got, err := ParseSessionToolRequest(data)
		if err != nil {
			t.Fatalf("parse %s: %v", data, err)
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("round trip = %+v, want %+v", got, want)
		}
	}

	for name, bad := range map[string]string{
		"empty":        ``,
		"null":         `null`,
		"array":        `[]`,
		"bad taskId":   `{"taskId":"a.b","tool":"ok"}`,
		"empty taskId": `{"taskId":"","tool":"ok"}`,
		"bad tool":     `{"taskId":"t1","tool":"Bad"}`,
		"args array":   `{"taskId":"t1","tool":"ok","args":[]}`,
		"args null":    `{"taskId":"t1","tool":"ok","args":null}`,
		"unknown":      `{"taskId":"t1","tool":"ok","x":1}`,
		"trailing":     `{"taskId":"t1","tool":"ok"}{}`,
		"trailing tok": `{"taskId":"t1","tool":"ok"}]`,
		"too large":    `{"taskId":"t1","tool":"ok","args":{"x":"` + strings.Repeat("a", SessionToolRequestMaxBytes) + `"}}`,
	} {
		if _, err := ParseSessionToolRequest([]byte(bad)); err == nil {
			t.Errorf("%s: ParseSessionToolRequest accepted %q", name, bad)
		}
	}
	if _, err := MarshalSessionToolRequest(SessionToolRequest{TaskID: "t1", Tool: "ok", Args: json.RawMessage(`[]`)}); err == nil {
		t.Error("marshal accepted non-object args")
	}
}

func TestSessionToolResponseCodec(t *testing.T) {
	t.Parallel()

	for _, want := range []SessionToolResponse{
		{},
		{Result: "found 2 notes"},
		{Error: "permission denied"},
	} {
		data, err := MarshalSessionToolResponse(want)
		if err != nil {
			t.Fatalf("marshal %+v: %v", want, err)
		}
		got, err := ParseSessionToolResponse(data)
		if err != nil || got != want {
			t.Fatalf("round trip = (%+v, %v), want %+v", got, err, want)
		}
	}

	for name, bad := range map[string]string{
		"empty":      ``,
		"null":       `null`,
		"both set":   `{"result":"ok","error":"boom"}`,
		"unknown":    `{"result":"ok","extra":1}`,
		"trailing":   `{"result":"ok"}{}`,
		"long error": `{"error":"` + strings.Repeat("e", SessionToolErrorMaxBytes+1) + `"}`,
		"oversized":  `{"result":"` + strings.Repeat("r", SessionToolResponseMaxBytes) + `"}`,
	} {
		if _, err := ParseSessionToolResponse([]byte(bad)); err == nil {
			t.Errorf("%s: ParseSessionToolResponse accepted", name)
		}
	}
	if _, err := MarshalSessionToolResponse(SessionToolResponse{Result: "ok", Error: "no"}); err == nil {
		t.Error("marshal accepted both result and error")
	}
	if _, err := MarshalSessionToolResponse(SessionToolResponse{Result: strings.Repeat("r", SessionToolResponseMaxBytes)}); err == nil {
		t.Error("marshal accepted oversized response")
	}
}

func TestSessionToolCallAndValidate(t *testing.T) {
	t.Parallel()

	got, err := ParseSessionToolCall([]byte(`{"tool":"search_notes","args":{"q":"hi"}}`))
	if err != nil || got.Tool != "search_notes" || string(got.Args) != `{"q":"hi"}` {
		t.Fatalf("ParseSessionToolCall = (%+v, %v)", got, err)
	}
	for name, bad := range map[string]string{
		"spoofed taskId": `{"taskId":"t1","tool":"ok"}`,
		"bad tool":       `{"tool":"Bad"}`,
		"args array":     `{"tool":"ok","args":[]}`,
		"trailing":       `{"tool":"ok"}{}`,
	} {
		if _, err := ParseSessionToolCall([]byte(bad)); err == nil {
			t.Errorf("%s: ParseSessionToolCall accepted %q", name, bad)
		}
	}
	oversize := []byte(`{"tool":"ok","args":{"x":"` + strings.Repeat("a", SessionToolRequestMaxBytes) + `"}}`)
	if _, err := ParseSessionToolCall(oversize); !errors.Is(err, ErrSessionToolTooLarge) {
		t.Fatalf("oversize call err = %v, want ErrSessionToolTooLarge", err)
	}
	if _, err := MarshalSessionToolRequest(SessionToolRequest{TaskID: "t1", Tool: "ok", Args: json.RawMessage(`{"x":"` + strings.Repeat("a", SessionToolRequestMaxBytes) + `"}`)}); !errors.Is(err, ErrSessionToolTooLarge) {
		t.Fatalf("oversize request err = %v, want ErrSessionToolTooLarge", err)
	}
	if err := ValidateSessionTools(nil); err != nil {
		t.Fatalf("ValidateSessionTools(nil) = %v", err)
	}
	if err := ValidateSessionTools([]SessionToolDecl{{Name: "Bad", Description: "d"}}); err == nil {
		t.Fatal("ValidateSessionTools accepted invalid name")
	}
}
