package main

import (
	"context"
	"iter"
	"strings"
	"sync"
	"testing"

	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/memory"
	"github.com/go-steer/core-agent/v3/pkg/memory/memtools"
	"github.com/go-steer/core-models/llm"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// requestModel records the first request's system instruction, its last
// user content and its tool names, and answers.
type requestModel struct {
	mu     sync.Mutex
	got    bool
	system string
	user   string
	tools  []string
}

func (m *requestModel) Name() string { return "gemini-2.5-flash" }

func (m *requestModel) GenerateContent(_ context.Context, req *llm.Request, _ bool) iter.Seq2[*llm.Response, error] {
	m.mu.Lock()
	if !m.got {
		m.got = true
		var b strings.Builder
		if req.Config != nil && req.Config.SystemInstruction != nil {
			for _, p := range req.Config.SystemInstruction.Parts {
				b.WriteString(p.Text)
			}
		}
		m.system = b.String()
		for _, c := range req.Contents {
			if c.Role != genai.RoleUser {
				continue
			}
			var u strings.Builder
			for _, p := range c.Parts {
				u.WriteString(p.Text)
			}
			m.user = u.String()
		}
		if req.Config != nil {
			for _, tool := range req.Config.Tools {
				for _, fd := range tool.FunctionDeclarations {
					m.tools = append(m.tools, fd.Name)
				}
			}
		}
	}
	m.mu.Unlock()
	return func(yield func(*llm.Response, error) bool) {
		yield(&llm.Response{Content: genai.NewContentFromText("reply", genai.RoleModel), TurnComplete: true}, nil)
	}
}

func foundUserMemory() *lib.UserMemory {
	return &lib.UserMemory{
		Version: lib.UserMemoryVersion,
		Status:  lib.UserMemoryFound,
		Scope:   lib.UserMemoryScopePersonal,
		Items: []lib.UserMemoryItem{
			{ID: "aaaaaaaa", Scope: lib.UserMemoryItemYou, Saved: "2026-11-30", Text: "Prefers terse answers."},
			{ID: "bbbbbbbb", Scope: lib.UserMemoryItemTeam, Text: "Prod runs in us-east4."},
		},
	}
}

// The recalled notes reach the model in core-agent's memory block on the
// user message, ahead of the person's text, each saying whose it is and
// when it was saved; never in the system instruction. The model can search
// them, never write or drop one.
func TestRecalledNotesArePreloadedOntoTheUserMessage(t *testing.T) {
	m := &requestModel{}
	withModel(t, m)
	runTurn(t, t.TempDir(), coreagentwire.Envelope{Message: "how is prod?", Memory: foundUserMemory()})

	m.mu.Lock()
	defer m.mu.Unlock()
	block := strings.Index(m.user, memory.ContextOpenTag)
	ask := strings.Index(m.user, "how is prod?")
	if block < 0 || ask < block {
		t.Fatalf("user message %q: want the memory block ahead of the ask", m.user)
	}
	for _, want := range []string{"(this person's note, saved 2026-11-30) Prefers terse answers.", "(team note) Prod runs in us-east4.", "id=aaaaaaaa"} {
		if !strings.Contains(m.user, want) {
			t.Errorf("user message lacks %q:\n%s", want, m.user)
		}
	}
	if strings.Contains(m.system, "terse") || strings.Contains(m.system, memory.ContextOpenTag) {
		t.Errorf("recalled notes reached the system instruction: %q", m.system)
	}
	has := func(name string) bool {
		for _, n := range m.tools {
			if n == name {
				return true
			}
		}
		return false
	}
	if !has(memtools.RecallToolName) {
		t.Errorf("tools %v: want %s over the turn's notes", m.tools, memtools.RecallToolName)
	}
	if has(memtools.PersistToolName) || has(memtools.ForgetToolName) {
		t.Errorf("tools %v: a turn's notes are read-only here", m.tools)
	}
}

// A recall that found nothing to preload says which, ahead of the message,
// so the model can tell "memory is down" from "nothing matched".
func TestAnEmptyRecallSaysWhyOnTheUserMessage(t *testing.T) {
	for _, tc := range []struct {
		status string
		note   string
	}{
		{lib.UserMemoryUnreachable, userMemoryUnreachableNote},
		{lib.UserMemoryNoMatch, userMemoryNoMatchNote},
	} {
		t.Run(tc.status, func(t *testing.T) {
			m := &requestModel{}
			withModel(t, m)
			runTurn(t, t.TempDir(), coreagentwire.Envelope{Message: "what do you remember about me?",
				Memory: &lib.UserMemory{Version: lib.UserMemoryVersion, Status: tc.status, Scope: lib.UserMemoryScopePersonal}})
			m.mu.Lock()
			defer m.mu.Unlock()
			if !strings.HasPrefix(m.user, tc.note) || !strings.Contains(m.user, "what do you remember about me?") {
				t.Fatalf("user message %q: want it to start with %q", m.user, tc.note)
			}
			if strings.Contains(m.user, memory.ContextOpenTag) {
				t.Fatalf("an empty recall drew a memory block: %q", m.user)
			}
		})
	}
}

// A turn with no memory, or with a part that doesn't validate, runs on the
// message alone with no memory tools.
func TestATurnWithoutUsableMemoryRunsOnTheMessageAlone(t *testing.T) {
	bad := foundUserMemory()
	bad.Scope = lib.UserMemoryScopeShared // carries a personal note
	for name, um := range map[string]*lib.UserMemory{"none": nil, "invalid": bad} {
		t.Run(name, func(t *testing.T) {
			m := &requestModel{}
			withModel(t, m)
			runTurn(t, t.TempDir(), coreagentwire.Envelope{Message: "how is prod?", Memory: um})
			m.mu.Lock()
			defer m.mu.Unlock()
			if strings.Contains(m.user, memory.ContextOpenTag) || strings.Contains(m.user, "terse") || strings.Contains(m.user, "Long-term memory") {
				t.Fatalf("user message %q: want the message alone", m.user)
			}
			for _, n := range m.tools {
				if n == memtools.RecallToolName {
					t.Fatalf("tools %v: no memory tools without memory", m.tools)
				}
			}
		})
	}
}
