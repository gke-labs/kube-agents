package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"google.golang.org/adk/v2/session"
	"google.golang.org/genai"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// mapper turns core-agent's events into coreagentwire events.
//
// A model response arrives as streamed partial events, then once more
// whole: text is emitted from the partials, and from a whole event only
// when no partial carried it, one Whole line per run of its text parts.
// A tool call is emitted the first time its id is seen. Every tool call
// gets exactly one tool result: its function response, or, when the turn
// ends without one, a failed result.
type mapper struct {
	emit     func(coreagentwire.Event)
	streamed bool // a partial text delta since the last whole event
	calls    []string
	tools    map[string]string // call id -> tool name, for unanswered calls
	answered map[string]bool
	usage    coreagentwire.Usage
	final    string
	// reads is the class of each failed read_file call, which the
	// read-failure plugin records before the call's result reaches here.
	reads *readFailures
}

func newMapper(emit func(coreagentwire.Event)) *mapper {
	return &mapper{emit: emit, tools: map[string]string{}, answered: map[string]bool{}}
}

func (m *mapper) observe(ev *session.Event) {
	if ev == nil {
		return
	}
	if u := ev.UsageMetadata; u != nil && !ev.Partial {
		m.usage.Input += int64(u.PromptTokenCount)
		m.usage.Output += int64(u.CandidatesTokenCount)
		m.usage.Cached += int64(u.CachedContentTokenCount)
		m.usage.Thoughts += int64(u.ThoughtsTokenCount)
	}
	// The searches of a response are its grounding metadata's queries. A
	// streamed response carries that metadata on its last partial event and
	// again on the whole one, so only the whole event counts.
	if g := ev.GroundingMetadata; g != nil && !ev.Partial {
		m.usage.WebSearches += int64(len(g.WebSearchQueries))
	}
	if ev.Content == nil {
		return
	}
	var whole []string
	// A whole event's run of text parts, or of thinking parts, is one block
	// (m.final joins them the same way), so it goes out as one line: a step
	// line split across two parts arrives whole, as streamed pieces arrive
	// in a delta the adapter rejoins.
	var block strings.Builder
	blockKind := ""
	flush := func() {
		if block.Len() > 0 {
			m.emit(coreagentwire.Event{Type: blockKind, Text: block.String(), Whole: true})
			block.Reset()
		}
	}
	for _, p := range ev.Content.Parts {
		if p.Text == "" || p.FunctionCall != nil || p.FunctionResponse != nil {
			flush()
		}
		switch {
		case p.FunctionCall != nil:
			id := p.FunctionCall.ID
			if _, seen := m.tools[id]; seen {
				continue
			}
			m.tools[id] = p.FunctionCall.Name
			m.calls = append(m.calls, id)
			input, _ := json.Marshal(p.FunctionCall.Args)
			m.emit(coreagentwire.Event{Type: coreagentwire.TypeToolCall, ID: id, Tool: p.FunctionCall.Name, Input: input})
		case p.FunctionResponse != nil:
			id := p.FunctionResponse.ID
			if m.answered[id] {
				continue
			}
			m.answered[id] = true
			out, _ := json.Marshal(p.FunctionResponse.Response)
			_, failed := p.FunctionResponse.Response["error"]
			// A bash call that hit its timeout is a result since core-agent
			// v3.3.1 (timed_out, exit -1, the output so far), not an error.
			// It still didn't finish, so it counts as failed.
			if timedOut, _ := p.FunctionResponse.Response["timed_out"].(bool); timedOut {
				failed = true
			}
			// Taken whatever the result, so a class never outlives its call.
			class := m.reads.take(id)
			ev := coreagentwire.Event{Type: coreagentwire.TypeToolResult, ID: id, Tool: p.FunctionResponse.Name, Text: string(out), Failed: failed}
			if failed && p.FunctionResponse.Name == readFileTool {
				ev.ErrorClass = class
			}
			m.emit(ev)
		case p.Text != "":
			kind := coreagentwire.TypeText
			if p.Thought {
				kind = coreagentwire.TypeThinking
			}
			if ev.Partial {
				m.streamed = true
				m.emit(coreagentwire.Event{Type: kind, Text: p.Text})
			} else if !m.streamed {
				if kind != blockKind {
					flush()
					blockKind = kind
				}
				block.WriteString(p.Text)
			}
			if kind == coreagentwire.TypeText && !ev.Partial {
				whole = append(whole, p.Text)
			}
		}
	}
	flush()
	// The result is the model's last whole response: one with no text (a
	// tool call alone, or an empty stop) clears an earlier preamble rather
	// than leave it standing as the answer.
	if !ev.Partial && ev.Content.Role == genai.RoleModel {
		m.final = strings.Join(whole, "")
	}
	if !ev.Partial {
		m.streamed = false
	}
}

// finish closes the turn: a failed result for every unanswered tool call,
// then the result itself, failed when err is set.
func (m *mapper) finish(err error) {
	reason := "the turn ended before the tool ran"
	if err != nil {
		reason = err.Error()
	}
	for _, id := range m.calls {
		if !m.answered[id] {
			m.emit(coreagentwire.Event{Type: coreagentwire.TypeToolResult, ID: id, Tool: m.tools[id], Failed: true, Error: reason})
		}
	}
	res := coreagentwire.Event{Type: coreagentwire.TypeResult, Text: m.final, Usage: &m.usage}
	if err != nil {
		res.Failed, res.Error = true, err.Error()
		switch {
		case errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded):
			res.Error = "interrupted: " + err.Error()
		case errors.Is(err, errMaxTurns):
			res.Reason = coreagentwire.ReasonMaxTurns
		}
	}
	m.emit(res)
}
