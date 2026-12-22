// Package coreagentwire is the wire between the worker adapter and
// core-agent-harness, the worker's core-agent runner (a2a/cmd/core-agent-harness):
// one Envelope in on stdin per turn, Event lines out on stdout.
//
// Everything that decides what a turn may do (its tool policy, MCP servers,
// and remote tools) travels in the Envelope, never in a file: the harness's
// commands run as the same UID, and a file they can reach could be rewritten
// during one turn to widen the next.
//
// The conversation's history is the adapter's, by design, for the same
// reason: the harness keeps no session file. Each turn's Envelope carries
// the history so far, the harness runs on an in-memory session seeded from
// it, and every event the turn adds comes back as an event line for the
// adapter to keep. Nothing on disk records the conversation, so nothing a
// turn's commands can write changes what the next turn sees.
package coreagentwire

import (
	"encoding/json"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// MaxEnvelopeBytes bounds one turn's Envelope, its trailing newline aside.
// The harness refuses a larger one, failing the turn. The harness compacts
// the history before a turn once it passes --compact-over-bytes (512 KiB by
// default, a thirty-second of this), and the adapter keeps only the events
// from the latest summary on (IsHistoryBoundary).
const MaxEnvelopeBytes = 16 << 20

// Envelope is one turn's input, a single JSON object on stdin.
type Envelope struct {
	// Message is the user message for the turn.
	Message string `json:"message"`
	// Session is the conversation's id; empty starts a new one, whose id the
	// init event reports.
	Session string `json:"session,omitempty"`
	// History is the conversation's events from its latest summary or
	// checkpoint on (all of them before the first), each as an event line's
	// Event carried it, oldest first.
	History []json.RawMessage `json:"history,omitempty"`
	// Policy is the turn's tool policy.
	Policy Policy `json:"policy"`
	// MCP lists the MCP servers the turn may use, built at the start of the
	// process and closed at its exit.
	MCP []MCPServer `json:"mcp,omitempty"`
	// RemoteTools lists gateway-backed session tools exposed to the turn over
	// RemoteToolSocket.
	RemoteTools []lib.SessionToolDecl `json:"remote_tools,omitempty"`
	// RemoteToolSocket is the adapter's per-turn Unix socket serving RemoteTools.
	RemoteToolSocket string `json:"remote_tool_socket,omitempty"`
	// Instructions are the worker's own system-prompt lines for the turn
	// (a session pod's cluster-access lines),
	// added to the agent's instruction, never to the conversation's history.
	Instructions []string `json:"instructions,omitempty"`
	// MaxTurns caps the turn's model calls: the worker's turn budget (an
	// AgentProfile's spec.harness.maxTurns, A2A_MAX_TURNS), or the task's
	// own cap when it is lower (a schedule's spec.maxTurns, carried on the
	// task's taskParameters part, #8121). The call past it is refused and
	// the turn ends failed with ReasonMaxTurns. Zero (an older worker) is no
	// cap.
	MaxTurns int `json:"max_turns,omitempty"`
}

// Policy is a turn's tool policy: the tools the model is offered and the
// rules a call is checked against before it runs. The worker adapter fills
// it from the worker's grant (a2a/lib/persona/toolgrant; a session pod's
// allowlist today).
type Policy struct {
	// Tools names the built-in tools the model is offered. Beside them it is
	// offered only the MCP tools MCP grants, the declared remote tools, and the
	// persona's read-only skill tools.
	Tools []string `json:"tools,omitempty"`
	// Allow and Deny are core-agent permission patterns (`tool:key` globs).
	// A call no Allow pattern matches is refused, never prompted, unless
	// AnyShellCommand is set; then, of the patterns, only Deny refuses.
	Allow []string `json:"allow,omitempty"`
	Deny  []string `json:"deny,omitempty"`
	// WebSearch turns on the model's server-side Google Search, the one
	// server-side built-in a policy may turn on. The model provider runs
	// it, so no gate or plugin sees its calls.
	WebSearch bool `json:"web_search,omitempty"`
	// AnyShellCommand lets the shell run any command, compound ones
	// (pipes, chains, redirections, expansions) included: the harness runs
	// the turn in core-agent's mode that refuses no unmatched call, which
	// keeps the deny rules, the built-in shell denylist and the gate's
	// best-effort write-target and search checks, and drops the read tools'
	// workspace scope. The policy may not carry a file write, which no
	// persona's shell grant does. Only a persona's shell grant sets it; a
	// session's shell is its command prefixes.
	AnyShellCommand bool `json:"any_shell_command,omitempty"`
}

// MCPServer is one MCP server a turn may use; the harness runs it for the
// turn, and the persona grant decides which of its tools are offered.
type MCPServer struct {
	Name    string            `json:"name"`
	Command string            `json:"command,omitempty"`
	Args    []string          `json:"args,omitempty"`
	Env     map[string]string `json:"env,omitempty"`
	URL     string            `json:"url,omitempty"`
	Tools   []string          `json:"tools,omitempty"`
}

// ReasonMaxTurns is a result's Reason when the turn used its MaxTurns model
// calls and the next was refused.
const ReasonMaxTurns = "max_turns"

// The values of a failed read_file result's ErrorClass.
const (
	// ErrorClassMissing is a path that doesn't exist.
	ErrorClassMissing = "missing"
	// ErrorClassRefused is a read the file system's permissions, the tool
	// policy or core-agent's permission gate refused, where the error says
	// so in a form the harness can test (a sentinel, not its text).
	ErrorClassRefused = "refused"
	// ErrorClassOther is any other failure, a gate refusal with no
	// sentinel included.
	ErrorClassOther = "other"
)

// Event types, one JSON object per stdout line.
const (
	TypeInit       = "init"
	TypeThinking   = "thinking"
	TypeText       = "text"
	TypeToolCall   = "tool_call"
	TypeToolResult = "tool_result"
	TypeResult     = "result"
	// TypeEvent carries one event the turn added to the conversation, for
	// the adapter to keep and send back in the next turn's History (from
	// the latest summary on).
	TypeEvent = "event"
)

// Event is one line of the harness's output.
type Event struct {
	Type string `json:"type"`
	// Session and Model are set on init.
	Session string `json:"session,omitempty"`
	Model   string `json:"model,omitempty"`
	// Text is a thinking or text delta (or a whole block, marked Whole), a
	// tool result's output, or the result's final text.
	Text string `json:"text,omitempty"`
	// Whole marks a text or thinking line that carries a whole block, sent
	// when no streamed piece carried it, rather than a piece of one. A
	// harness that predates it never sets it, and every text line then
	// reads as a piece.
	Whole bool `json:"whole,omitempty"`
	// ID, Tool and Input identify a tool call; a tool result carries the
	// call's ID and Tool. Every tool call gets exactly one tool result, an
	// erroring step included.
	ID    string          `json:"id,omitempty"`
	Tool  string          `json:"tool,omitempty"`
	Input json.RawMessage `json:"input,omitempty"`
	// Failed marks a tool result that errored or was refused, or a result
	// whose turn failed; Error says why.
	Failed bool   `json:"failed,omitempty"`
	Error  string `json:"error,omitempty"`
	// Reason names why a failed result failed, when the harness knows a
	// reason the worker reports on its own (ReasonMaxTurns); empty for any
	// other failure.
	Reason string `json:"reason,omitempty"`
	// ErrorClass is why a failed read_file result failed, as the harness
	// read it from the tool's error (ErrorClassMissing, ErrorClassRefused,
	// ErrorClassOther), for the worker's per-tool log line. Set on a failed
	// read_file result alone; an older harness sets none.
	ErrorClass string `json:"errorClass,omitempty"`
	// Usage is set on the result: the turn's token counts.
	Usage *Usage `json:"usage,omitempty"`
	// Event is an event line's conversation event, opaque to the adapter.
	Event json.RawMessage `json:"event,omitempty"`
}

// Usage is one turn's token counts, summed over its model responses in
// int64 so a long turn's total can't wrap, and its web search count.
type Usage struct {
	Input    int64 `json:"input"`
	Output   int64 `json:"output"`
	Cached   int64 `json:"cached,omitempty"`
	Thoughts int64 `json:"thoughts,omitempty"`
	// WebSearches is how many search queries the model's server-side Google
	// Search ran in the turn, as the model's responses report them (the
	// grounding metadata's query list). The model provider runs the
	// searches, so this is the harness's reading of the responses, not a
	// record of calls it made.
	WebSearches int64 `json:"web_searches,omitempty"`
}

// RefusalLogPrefix starts the one line the harness writes to its stderr for
// each refused tool call: the prefix, the tool's name as a Go-quoted
// string, and the reason in parentheses, never the call's arguments. The
// worker forwards only such lines to its own log.
const RefusalLogPrefix = "tool refused: "

// ModelCutRetryLogPrefix starts the one line the harness writes to its
// stderr when a streamed model call is cut before any of its answer arrived
// and the harness sends it again (#9058): the prefix, the milliseconds the
// call ran before the cut, and " ms; retrying once". It carries no request or
// answer text. The worker forwards such lines to its own log, so a run's log
// counts the retries as well as the cuts.
const ModelCutRetryLogPrefix = "model stream cut before any content after "

// ModelStreamErrorLogPrefix starts the one line the harness writes to its
// stderr when an attempt at a streamed model call ends in an error (#9504):
// the prefix, the milliseconds the attempt ran, then "; text <n> B, thought
// <n> B, function call <true|false>, silent <n> ms, finish <reason>". The
// counts are bytes of visible text and of thought the attempt yielded before
// the error, whether a function-call part had begun, and how long it had been
// since the last piece arrived; the reason is the last finish reason a chunk
// carried (Gemini's enum, such as STOP), "none" for none, or "other". It
// carries no request or answer text. The worker forwards
// such lines to its own log, so a failed stream says what it had emitted.
const ModelStreamErrorLogPrefix = "model stream ended in an error after "

// WebSearchRefusedLogLine is the one line the harness writes to its stderr,
// once a turn, when the route behind the model alias refuses a request that
// carried Google Search and the harness sends that request, and the rest of
// the turn's, without it. The whole line is fixed: it carries no request or
// answer text. The worker forwards it to its own log.
const WebSearchRefusedLogLine = "web search refused by the model route; sending the turn's model calls without it"

// IsHistoryBoundary reports whether a conversation event is a compaction
// summary or a checkpoint. core-agent marks one in its custom metadata and
// starts every later request from the latest, so the adapter keeps only the
// events from the latest one on (core-agent's CompactionMetadataKey,
// CompactionEventTag and CheckpointEventTag).
func IsHistoryBoundary(event json.RawMessage) bool {
	var ev struct {
		CustomMetadata map[string]any `json:"customMetadata"`
	}
	if json.Unmarshal(event, &ev) != nil {
		return false
	}
	tag, _ := ev.CustomMetadata["compaction"].(string)
	return tag == "summary" || tag == "checkpoint"
}
