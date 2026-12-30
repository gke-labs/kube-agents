package main

import (
	"errors"
	"testing"

	"google.golang.org/adk/v2/model"
	"google.golang.org/adk/v2/session"
	"google.golang.org/genai"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

func ev(partial bool, parts ...*genai.Part) *session.Event {
	return &session.Event{LLMResponse: model.LLMResponse{Partial: partial, Content: &genai.Content{Role: genai.RoleModel, Parts: parts}}}
}

func types(evs []coreagentwire.Event) []string {
	var out []string
	for _, e := range evs {
		out = append(out, e.Type)
	}
	return out
}

// A tool turn as core-agent streams it (partial then whole per model
// response) maps to one call, one result and the streamed text once.
func TestTheMapperEmitsEachCallResultAndDeltaOnce(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	call := &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash", Args: map[string]any{"command": "echo hi"}}}
	m.observe(ev(true, call))
	m.observe(ev(false, call))
	m.observe(&session.Event{LLMResponse: model.LLMResponse{Content: &genai.Content{Role: genai.RoleUser, Parts: []*genai.Part{
		{FunctionResponse: &genai.FunctionResponse{ID: "c1", Name: "bash", Response: map[string]any{"stdout": "hi"}}}}}}})
	m.observe(ev(true, &genai.Part{Text: "all "}))
	m.observe(ev(true, &genai.Part{Text: "done"}))
	m.observe(ev(false, &genai.Part{Text: "all done"}))
	m.finish(nil)
	want := []string{"tool_call", "tool_result", "text", "text", "result"}
	if g := types(got); len(g) != len(want) {
		t.Fatalf("events %v, want %v", g, want)
	} else {
		for i := range want {
			if g[i] != want[i] {
				t.Fatalf("events %v, want %v", g, want)
			}
		}
	}
	if r := got[len(got)-1]; r.Failed || r.Text != "all done" {
		t.Errorf("result %+v", r)
	}
}

// A tool call the turn never answered still gets its one tool result,
// failed, before a failed result.
func TestAnUnansweredCallGetsAFailedResult(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(false, &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash"}}))
	m.finish(errors.New("context deadline exceeded"))
	if g := types(got); len(g) != 3 || g[1] != "tool_result" || !got[1].Failed || g[2] != "result" || !got[2].Failed {
		t.Fatalf("events %+v", got)
	}
}

// An erroring step with no output still yields its one tool result, failed.
func TestAnErroringStepYieldsOneFailedResult(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(false, &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash"}}))
	m.observe(&session.Event{LLMResponse: model.LLMResponse{Content: &genai.Content{Parts: []*genai.Part{
		{FunctionResponse: &genai.FunctionResponse{ID: "c1", Name: "bash", Response: map[string]any{"error": "refused"}}}}}}})
	m.finish(nil)
	n := 0
	for _, e := range got {
		if e.Type == coreagentwire.TypeToolResult {
			n++
			if !e.Failed {
				t.Errorf("tool result not failed: %+v", e)
			}
		}
	}
	if n != 1 {
		t.Errorf("%d tool results, want 1: %+v", n, got)
	}
}

// A final message in several text parts is the result's whole text.
func TestTheResultJoinsTheFinalTextParts(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(false, &genai.Part{Text: "one, "}, &genai.Part{Text: "two"}))
	m.finish(nil)
	if r := got[len(got)-1]; r.Text != "one, two" {
		t.Errorf("result text %q", r.Text)
	}
}

// A tool-only last response clears an earlier preamble: the result is the
// model's last whole response, not text from before its tool call.
func TestATextlessLastResponseLeavesNoPreambleAsTheResult(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(false, &genai.Part{Text: "Let me check the pods"}))
	m.observe(ev(false, &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash"}}))
	m.finish(nil)
	if r := got[len(got)-1]; r.Text != "" {
		t.Errorf("result text %q, want none: the last response had no text", r.Text)
	}
}

// Text from a whole event, which the mapper sends only when no partial carried
// it, is marked whole on the wire; streamed pieces are not. The adapter holds
// a step line open at the end of a piece for the next one to finish, and a
// whole text has no next piece.
func TestOnlyTextFromAWholeEventIsMarkedWhole(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(false, &genai.Part{Text: "Up.\n\n[next: a]"}))
	m.observe(ev(true, &genai.Part{Text: "More "}))
	m.observe(ev(true, &genai.Part{Text: "text."}))
	m.observe(ev(false, &genai.Part{Text: "More text."}))
	m.observe(ev(false, &genai.Part{Text: "thinking", Thought: true}))
	want := []coreagentwire.Event{
		{Type: coreagentwire.TypeText, Text: "Up.\n\n[next: a]", Whole: true},
		{Type: coreagentwire.TypeText, Text: "More "},
		{Type: coreagentwire.TypeText, Text: "text."},
		{Type: coreagentwire.TypeThinking, Text: "thinking", Whole: true},
	}
	if len(got) != len(want) {
		t.Fatalf("events %+v, want %+v", got, want)
	}
	for i := range want {
		if got[i].Type != want[i].Type || got[i].Text != want[i].Text || got[i].Whole != want[i].Whole {
			t.Errorf("event %d: %+v, want %+v", i, got[i], want[i])
		}
	}
}

// A whole event's run of text parts goes out as one whole line, so a step
// line split across two parts arrives in one piece; a tool call between two
// runs keeps them apart and in order, and a thinking run is its own line.
func TestAWholeEventsTextPartsGoOutAsOneLine(t *testing.T) {
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	call := &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash", Args: map[string]any{"command": "echo hi"}}}
	m.observe(ev(false,
		&genai.Part{Text: "thinking ", Thought: true},
		&genai.Part{Text: "more", Thought: true},
		&genai.Part{Text: "Up.\n\n[next: raise its"},
		&genai.Part{Text: " memory limit]"},
		call,
		&genai.Part{Text: "After."},
	))
	want := []coreagentwire.Event{
		{Type: coreagentwire.TypeThinking, Text: "thinking more", Whole: true},
		{Type: coreagentwire.TypeText, Text: "Up.\n\n[next: raise its memory limit]", Whole: true},
		{Type: coreagentwire.TypeToolCall, ID: "c1", Tool: "bash"},
		{Type: coreagentwire.TypeText, Text: "After.", Whole: true},
	}
	if len(got) != len(want) {
		t.Fatalf("events %+v, want %+v", got, want)
	}
	for i := range want {
		if got[i].Type != want[i].Type || got[i].Text != want[i].Text || got[i].Whole != want[i].Whole || got[i].ID != want[i].ID {
			t.Errorf("event %d: %+v, want %+v", i, got[i], want[i])
		}
	}
}

// A bash call that timed out comes back from core-agent v3.3.1 as a result
// (timed_out, exit -1), not an error. Its tool_result is still failed, so
// the tool-call log doesn't count it as ok; a call that finished isn't.
func TestATimedOutBashResultIsFailed(t *testing.T) {
	for name, c := range map[string]struct {
		response map[string]any
		failed   bool
	}{
		"timed out": {map[string]any{"stdout": "partial", "exit_code": -1, "timed_out": true}, true},
		"finished":  {map[string]any{"stdout": "hi", "exit_code": 0, "timed_out": false}, false},
		"no field":  {map[string]any{"stdout": "hi", "exit_code": 0}, false},
	} {
		var got []coreagentwire.Event
		m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
		m.observe(ev(false, &genai.Part{FunctionCall: &genai.FunctionCall{ID: "c1", Name: "bash"}}))
		m.observe(&session.Event{LLMResponse: model.LLMResponse{Content: &genai.Content{Role: genai.RoleUser, Parts: []*genai.Part{
			{FunctionResponse: &genai.FunctionResponse{ID: "c1", Name: "bash", Response: c.response}}}}}})
		if len(got) < 2 || got[1].Type != coreagentwire.TypeToolResult {
			t.Fatalf("%s: events %v, want a call then its result", name, types(got))
		}
		if got[1].Failed != c.failed {
			t.Errorf("%s: tool_result failed=%v, want %v", name, got[1].Failed, c.failed)
		}
	}
}
