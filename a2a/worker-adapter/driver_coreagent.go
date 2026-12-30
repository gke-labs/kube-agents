package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

const (
	// coreAgentSkillTool is the tool core-agent loads a skill with (ADK's
	// skilltoolset, one of toolgrant.CoreAgentSkillTools), and
	// coreAgentSkillInputKey the key of its input that names the skill.
	coreAgentSkillTool     = "load_skill"
	coreAgentSkillInputKey = "name"
	// coreAgentReadTool is core-agent's file-read built-in, and
	// coreAgentReadInputKey the key of its input that names the path.
	coreAgentReadTool        = "read_file"
	coreAgentReadInputKey    = "path"
	coreAgentEnvelopeNewline = "\n"
)

// coreAgentDriver drives core-agent-harness (a2a/cmd/core-agent-harness),
// the worker's core-agent runner, one process per turn. The turn's input is
// one coreagentwire.Envelope on stdin, which carries the tool policy and MCP
// servers with the user message: nothing that decides what a turn may do is
// a file the harness's own commands could rewrite. Its output is one
// coreagentwire.Event per line.
//
// The driver holds each conversation's history, in memory: the harness
// keeps no session file, so nothing a turn's commands write can change what
// the next turn resumes. The decoder keeps the event lines a turn emits,
// starting over at each compaction summary, and the next turn's envelope
// carries them back.
type coreAgentDriver struct {
	// Policy is the turn's tool policy, set by NewCoreAgentDriver from the
	// worker's grant: the session allowlist on a session pod, the persona's on
	// a profile worker (WithPolicy). A session turn that may delegate adds the
	// delegate tool's allow rules to its own copy (WithAllow,
	// withDelegateGrant). MCP is the turn's MCP servers, set each turn by
	// WithMCP from the persona's (adapter.run, turnDriver); the pod's driver
	// carries none.
	Policy coreagentwire.Policy
	MCP    []coreagentwire.MCPServer
	// RemoteTools are the turn's gateway-backed session tools, served over
	// RemoteToolSocket (remote_tools.go). Set per turn by WithRemoteTools;
	// the pod's driver carries none.
	RemoteTools      []lib.SessionToolDecl
	RemoteToolSocket string
	// Instructions are the session pod's system-prompt lines, sent in each
	// turn's envelope (WithInstructions). A profile worker has none: its
	// persona is its instruction layer.
	Instructions []string
	// MaxTurns is the turn budget sent in each turn's envelope: the
	// worker's (WithMaxTurns), or for one task the lower of that and the
	// task's own cap (taskTurnBudget). The harness refuses the model call
	// past it. Zero is no cap.
	MaxTurns int

	conv *coreAgentConversations
}

// coreAgentConversations is each conversation's history and the id the
// next turn resumes.
type coreAgentConversations struct {
	mu              sync.Mutex
	history         map[string][]json.RawMessage
	resume          string
	deadlineSeconds int
}

func newCoreAgentDriver() coreAgentDriver {
	return coreAgentDriver{conv: &coreAgentConversations{history: map[string][]json.RawMessage{}}}
}

// coreAgentErrorToken is a failed turn's reason token.
const coreAgentErrorToken = "error_during_execution" // #nosec G101 -- a failure reason token, not a credential

// coreAgentMaxTurnsToken is the reason token of a turn that used its turn
// budget (coreagentwire.ReasonMaxTurns), the one the gateway words for the
// person.
const coreAgentMaxTurnsToken = "error_max_turns" // #nosec G101 -- a failure reason token, not a credential

// coreAgentSkillName is the skill a load_skill call's input names, or ""
// when the input names none as a string.
func coreAgentSkillName(input json.RawMessage) string {
	return coreAgentInputString(input, coreAgentSkillInputKey)
}

// coreAgentInputString is the string value of key in a tool call's input,
// or "" when the input has no string there.
func coreAgentInputString(input json.RawMessage, key string) string {
	var fields map[string]json.RawMessage
	var value string
	if len(input) == 0 || json.Unmarshal(input, &fields) != nil || json.Unmarshal(fields[key], &value) != nil {
		return ""
	}
	return value
}

func (coreAgentDriver) Harness() persona.Harness { return persona.CoreAgent }

// WithPolicy is the driver with p in its envelopes; the conversation history
// it holds is shared.
func (d coreAgentDriver) WithPolicy(p coreagentwire.Policy) Driver {
	d.Policy = p
	return d
}

// WithMCP is the driver with servers in its envelopes; the conversation
// history it holds is shared, as every turn of the pod's needs it.
func (d coreAgentDriver) WithMCP(servers []coreagentwire.MCPServer) Driver {
	d.MCP = servers
	return d
}

// WithRemoteTools is the driver with tools and socket in its envelopes; the
// conversation history it holds is shared.
func (d coreAgentDriver) WithRemoteTools(tools []lib.SessionToolDecl, socket string) Driver {
	d.RemoteTools = slices.Clone(tools)
	d.RemoteToolSocket = socket
	return d
}

// WithAllow is the driver with patterns added to its policy's allow rules,
// each once. The receiver's policy is not modified.
func (d coreAgentDriver) WithAllow(patterns []string) Driver {
	allow := slices.Clone(d.Policy.Allow)
	for _, p := range patterns {
		if !slices.Contains(allow, p) {
			allow = append(allow, p)
		}
	}
	d.Policy.Allow = allow
	return d
}

// withTurnInstructions is d with lines added after its system-prompt lines,
// for one turn (a core-agent driver), else d unchanged. The receiver's lines
// are not modified.
func withTurnInstructions(d Driver, lines []string) Driver {
	if c, ok := d.(coreAgentDriver); ok && len(lines) > 0 {
		c.Instructions = append(slices.Clone(c.Instructions), lines...)
		return c
	}
	return d
}

// WithInstructions is d with the worker's system-prompt lines for core-agent,
// which reads them from each turn's envelope; any other driver is returned as
// it is.
func WithInstructions(d Driver, lines []string) Driver {
	if c, ok := d.(coreAgentDriver); ok {
		c.Instructions = append([]string(nil), lines...)
		return c
	}
	return d
}

// WithMaxTurns is d carrying the worker's turn budget for every turn's
// envelope, on a core-agent driver; any other driver is returned as it is.
func WithMaxTurns(d Driver, n int) Driver {
	if c, ok := d.(coreAgentDriver); ok {
		c.MaxTurns = n
		return c
	}
	return d
}

// taskTurnBudget is d running one task whose submission asked for at most
// asked model calls in each of its turns (a schedule's spec.maxTurns, #8121),
// as the worker's own budget counts them: the lower of asked and that
// budget, so a task can lower the profile's cap and
// never raise it. Asked zero is none, and leaves d as it is, so the budget
// never becomes zero (which the envelope reads as no cap). A worker with no
// budget takes the task's. A task asking more than the budget keeps the
// budget, which is logged. Any driver but core-agent's is returned as it
// is. The copy carries the budget into every envelope of the task: each
// turn's process, a respawn's and a held steer's, is encoded by it.
func taskTurnBudget(d Driver, asked int32, log *slog.Logger) Driver {
	c, ok := d.(coreAgentDriver)
	if !ok || asked <= 0 {
		return d
	}
	switch n := int(asked); {
	case c.MaxTurns == 0 || n < c.MaxTurns:
		c.MaxTurns = n
	case n > c.MaxTurns:
		if log != nil {
			log.Info("the task asked for more model turns than the worker's budget; the budget stands",
				"asked", n, "budget", c.MaxTurns)
		}
	}
	return c
}

// EncodeUser is the turn's envelope: the message, the policy, MCP servers,
// remote tools, and the history of the conversation WithResume named.
func (d coreAgentDriver) EncodeUser(text string) ([]byte, error) {
	env := coreagentwire.Envelope{
		Message:          text,
		Policy:           d.Policy,
		MCP:              d.MCP,
		RemoteTools:      d.RemoteTools,
		RemoteToolSocket: d.RemoteToolSocket,
		Instructions:     d.Instructions,
		MaxTurns:         d.MaxTurns,
	}
	if d.conv != nil {
		d.conv.mu.Lock()
		env.Session = d.conv.resume
		env.History = append([]json.RawMessage(nil), d.conv.history[d.conv.resume]...)
		env.DeadlineSeconds = d.conv.deadlineSeconds
		d.conv.mu.Unlock()
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(env); err != nil {
		return nil, err
	}
	b := bytes.TrimSuffix(buf.Bytes(), []byte(coreAgentEnvelopeNewline))
	if len(b) > coreagentwire.MaxEnvelopeBytes {
		return nil, fmt.Errorf("the turn's envelope (its message, policy, MCP servers, remote tools, instructions and the conversation's history) is over %d bytes", coreagentwire.MaxEnvelopeBytes)
	}
	return b, nil
}

func (d coreAgentDriver) NewDecoder() Decoder { return &coreAgentDecoder{conv: d.conv} }

// WithResume names the conversation the next turn resumes; its history goes
// in the envelope, not the argv. It is the only history kept: every other
// conversation's is dropped, since a turn that resumes none (a profile
// worker's every task) or another one will never send it, and a long-lived
// worker would otherwise hold every task's history it ever ran.
func (d coreAgentDriver) WithResume(argv []string, id string) []string {
	if d.conv != nil {
		d.conv.mu.Lock()
		d.conv.resume = id
		for k := range d.conv.history {
			if k != id {
				delete(d.conv.history, k)
			}
		}
		d.conv.mu.Unlock()
	}
	return argv
}

// WithTurnBudget records the remaining wall-clock budget for the next turn's
// envelope (DeadlineSeconds). core-agent-harness reads turn parameters from
// stdin rather than argv, so argv is returned unchanged.
func (d coreAgentDriver) WithTurnBudget(argv []string, left time.Duration) []string {
	if d.conv != nil {
		secs := int(left.Seconds())
		if secs < 0 {
			secs = 0
		}
		d.conv.mu.Lock()
		d.conv.deadlineSeconds = secs
		d.conv.mu.Unlock()
	}
	return argv
}

// ConfigDirEnv is empty: the harness reads no config directory.
func (coreAgentDriver) ConfigDirEnv(string) string { return "" }

// PrepareTurn runs before every core-agent process starts, the first
// included: the adapter is the container's init and nothing an earlier turn
// started is still alive (checkTurnBoundary). Each process exits at its
// turn's end and killLeftovers ends whatever it left, so a process still
// alive here is one that kill could not reach.
func (coreAgentDriver) PrepareTurn(context.Context, TurnDirs) error { return checkTurnBoundary() }

// RestartsPerTurn is true: core-agent runs one user turn per process. A
// steer held during a turn, or a profile task's delegated results, start a
// fresh process that resumes the conversation from the history the adapter
// holds, after the last process and everything it started are gone.
func (coreAgentDriver) RestartsPerTurn() bool { return true }

// HoldsSteers: a steer waits for the turn to end; core-agent has no way in
// mid-turn short of interrupting it.
func (coreAgentDriver) HoldsSteers() bool { return true }

// OneTurnPerProcess: the harness reads one envelope and ends with its turn,
// so a held steer written at the turn boundary is refused rather than left
// unread in the pipe (processEncoder). The per-turn restart work runs held
// steers, and a profile task's delegated results, in a fresh process.
func (coreAgentDriver) OneTurnPerProcess() {}

// KeepsOnlyCompletedTurns: a turn's events join the conversation's history
// only at a completed result (coreAgentDecoder), so the session loop keeps
// the primer until a turn completes (runSessionLoop).
func (coreAgentDriver) KeepsOnlyCompletedTurns() {}

// coreAgentDecoder maps the harness's event lines onto Events: one
// EventToolResult per tool call, an erroring step included.
type coreAgentDecoder struct {
	conv    *coreAgentConversations
	model   string
	session string
	// inited and ended bound the turn: one init, then events, then one
	// result. Every line outside that order (a second init, an init after
	// the result, any other line before init or after the result, except a
	// failed result that ends a turn that never started) is ignored, so
	// nothing written into the stream out of order reaches the adapter or
	// the conversation's history.
	inited, ended bool
	// pending is the turn's event lines, kept until its result: a turn's
	// events join the conversation's history only when it completes, so a
	// turn that was stopped (no result) or failed (perhaps a call with no
	// answer) leaves the history as it was.
	pending []json.RawMessage
}

func (d *coreAgentDecoder) Decode(line []byte) ([]Event, error) {
	var ln coreagentwire.Event
	if err := json.Unmarshal(line, &ln); err != nil {
		return nil, fmt.Errorf("core-agent-harness line: %w", err)
	}
	if ln.Type == coreagentwire.TypeInit {
		if d.inited || d.ended {
			return nil, nil
		}
		d.inited = true
		d.model, d.session = ln.Model, ln.Session
		return []Event{{Kind: EventInit, Session: ln.Session, Model: ln.Model}}, nil
	}
	// The one line allowed before init is a failed result: the harness
	// writes it when the turn fails to start (the envelope, the model, a
	// required persona), and it ends the turn.
	startFailure := ln.Type == coreagentwire.TypeResult && ln.Failed && !d.inited
	if (!d.inited && !startFailure) || d.ended {
		return nil, nil
	}
	switch ln.Type {
	case coreagentwire.TypeEvent:
		if len(ln.Event) > 0 {
			d.pending = append(d.pending, ln.Event)
		}
		return nil, nil
	case coreagentwire.TypeThinking:
		return []Event{{Kind: EventThinking, Text: ln.Text}}, nil
	case coreagentwire.TypeText:
		// The harness streams the model's text as it arrives, a piece per
		// line (core-agent-harness observe, a partial event), so a line can
		// stop partway into the next: Delta lets the adapter hold a step line
		// still open at its end (chatanswer.HeldStepTail). A line marked
		// Whole is a whole block, sent when no piece carried it, and nothing
		// follows it to finish a step line.
		return []Event{{Kind: EventProgress, Text: ln.Text, Delta: !ln.Whole}}, nil
	case coreagentwire.TypeToolCall:
		ev := Event{Kind: EventActivity, Tool: ln.Tool, Input: ln.Input, CallID: ln.ID}
		switch ln.Tool {
		case coreAgentSkillTool:
			ev.SkillCall, ev.Skill = true, coreAgentSkillName(ln.Input)
		case coreAgentReadTool:
			ev.ReadPath = coreAgentInputString(ln.Input, coreAgentReadInputKey)
		}
		return []Event{ev}, nil
	case coreagentwire.TypeToolResult:
		ev := Event{Kind: EventToolResult, Tool: ln.Tool, CallID: ln.ID, Text: ln.Text, Failed: ln.Failed, ErrorClass: ln.ErrorClass}
		if ln.Text != "" {
			// The tool's function response for the answer's scrub, never
			// published. As core-agent returns it, a JSON object, it goes in
			// raw: CollectToolResult reads each string value (stdout, stderr)
			// as a text of its own, so a Secret a command printed reads
			// whole. Anything else goes in as one JSON string. Uncapped: the
			// harness caps a tool's output, and the scrub caps what it reads.
			if json.Valid([]byte(ln.Text)) {
				ev.ToolResult = json.RawMessage(ln.Text)
			} else {
				ev.ToolResult, _ = json.Marshal(ln.Text)
			}
		}
		return []Event{ev}, nil
	case coreagentwire.TypeResult:
		d.ended = true
		if !ln.Failed && d.conv != nil && d.session != "" {
			d.conv.mu.Lock()
			h := d.conv.history[d.session]
			for _, e := range d.pending {
				if coreagentwire.IsHistoryBoundary(e) {
					// A compaction summary: core-agent starts its next
					// request from it, so nothing before it is sent again.
					h = nil
				}
				h = append(h, e)
			}
			d.conv.history[d.session] = h
			d.conv.mu.Unlock()
		}
		d.pending = nil
		ev := Event{Kind: EventResult, Text: ln.Text, Telemetry: resultTelemetry{usage: lib.Usage{Model: d.model}}}
		if ln.Usage != nil {
			// Each count passes lib.UsageFigure, as the other drivers'
			// do: a bad one is that field dropped and named, and the
			// other still reaches the bus.
			var ok bool
			if ev.Telemetry.usage.InputTokens, ok = lib.UsageFigure(float64(ln.Usage.Input)); !ok {
				ev.Telemetry.dropped = append(ev.Telemetry.dropped, "usage.input")
			}
			if ev.Telemetry.usage.OutputTokens, ok = lib.UsageFigure(float64(ln.Usage.Output)); !ok {
				ev.Telemetry.dropped = append(ev.Telemetry.dropped, "usage.output")
			}
		}
		if ln.Failed {
			token := coreAgentErrorToken
			if ln.Reason == coreagentwire.ReasonMaxTurns {
				token = coreAgentMaxTurnsToken
			}
			ev.Failed, ev.Token = true, withDetail(token, ln.Error)
		}
		return []Event{ev}, nil
	}
	// An event type this decoder doesn't know is skipped, so a newer
	// harness can add one.
	return nil, nil
}

// NewCoreAgentDriver is the core-agent driver carrying the worker's tool
// policy, which every turn's envelope sends to the harness. Each turn sets
// its MCP servers itself (adapter.run, WithMCP), so mcp here is only a
// starting value. DriverFor's driver carries no policy: no built-in tool is
// offered (the persona's MCP and read-only skill tools still are).
func NewCoreAgentDriver(p coreagentwire.Policy, mcp []coreagentwire.MCPServer) Driver {
	// Built from newCoreAgentDriver, so the conversation history store is
	// there: a driver without it would drop history between turns.
	d := newCoreAgentDriver()
	d.Policy, d.MCP = p, mcp
	return d
}
