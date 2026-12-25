package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// Driver is everything the adapter knows about one harness's headless
// contract: how a user message goes onto its stdin, how its stdout lines map
// onto the adapter's events, how a session is resumed, which environment
// entry points it at a config directory, what it prepares before a turn,
// and whether it holds a steer until the turn ends. The supervision around
// it (the process group, the stdout ceiling, steering, cancel, the deadline,
// the terminal) is the adapter's and is the same for every harness.
//
// Drivers live in this package: the events they produce carry the adapter's
// own telemetry type: core-agent's (coreAgentDriver) and agy's (agyDriver).
// A nil Config.Driver means core-agent (applyDefaults).
type Driver interface {
	// Harness names the harness. It is also the AgentType on every message
	// the adapter publishes.
	Harness() persona.Harness
	// EncodeUser is one stdin line, without its newline, carrying text as a
	// user message: the opening prompt and every steer alike.
	EncodeUser(text string) ([]byte, error)
	// NewDecoder returns the stdout decoder for one harness process. A
	// decoder may keep state across lines (a harness that streams a turn in
	// pieces), so each process gets its own.
	NewDecoder() Decoder
	// WithResume is argv continuing harness session id, or argv unchanged
	// for "". It must not modify argv in place: argv is the pod's shared
	// Config value.
	WithResume(argv []string, id string) []string
	// ConfigDirEnv is the environment entry pointing the harness at a
	// per-task configuration directory.
	ConfigDirEnv(dir string) string
	// PrepareTurn runs before the harness starts and again at each turn
	// boundary that another turn follows: after a result line, before the
	// next user message is written. An error fails the task, and the next
	// turn does not run.
	PrepareTurn(ctx context.Context, dirs TurnDirs) error
	// HoldsSteers reports whether a steer that arrives while a turn is
	// running is held in the adapter until the turn's result and
	// PrepareTurn, rather than written onto stdin at once for the harness
	// to queue.
	HoldsSteers() bool
}

// TurnDirs are the directories a turn runs against, for Driver.PrepareTurn.
type TurnDirs struct {
	// Workspace is the harness's working directory.
	Workspace string
	// Home is HOME in the harness's environment, or "" when it sets none.
	Home string
}

// Decoder maps one harness stdout line onto zero or more events. An error
// is a line that is not the harness's output format at all: it is logged
// and skipped, never fatal, since the harness owns its stdout and the
// contract owns only the lines it can read.
type Decoder interface {
	Decode(line []byte) ([]Event, error)
}

// EventKind is what a harness event means to the adapter.
type EventKind int

const (
	// EventInit names the harness session (Event.Session) and its model
	// (Event.Model).
	EventInit EventKind = iota + 1
	// EventThinking is a piece of the model's thinking (Event.Text).
	EventThinking
	// EventProgress is a piece of the model's own prose (Event.Text).
	EventProgress
	// EventActivity is a tool invocation (Event.Tool, Event.Input), with the
	// harness's id for the call when the driver reads one (Event.CallID),
	// for the harness's skill tool, the skill it asks for (Event.SkillCall,
	// Event.Skill), and for read_file, the path it asks for (Event.ReadPath).
	EventActivity
	// EventToolResult marks that one tool step's result is in, so the call
	// that ran it has exited. A driver emits exactly one per tool step.
	// From the event the adapter reads the call's id (Event.CallID),
	// whether the harness reported the result as an error (Event.Failed)
	// and the tool's name (Event.Tool), each where the driver sets it, for
	// the per-tool log line (toollog.go). It reads the write-refusal record
	// on the event (refusal.go). Its Event.ToolResult, when the harness
	// reported content, is the result as the answer's scrub reads it: the
	// adapter feeds it into the task's seen-values set (answerscrub.Seen) and
	// never publishes it.
	EventToolResult
	// EventResult ends a turn: Event.Text is the deliverable, Event.Failed
	// and Event.Token whether it failed and the reason token, and
	// Event.Telemetry what the turn cost.
	EventResult
)

// Event is one harness event in the adapter's own terms. Only the fields
// its Kind names are set.
type Event struct {
	Kind EventKind
	// At is when the adapter read the event's line from the harness's
	// stdout. The adapter's stdout scanner sets it on every event
	// (startHarnessWith), ahead of the adapter's event loop, which a slow
	// publish can hold; a decoder leaves it zero. It is the adapter's time,
	// not the harness's. While harnessEventDepth lines already wait for the
	// loop the scanner itself waits, and a line is then read late.
	At time.Time

	Session string
	Model   string

	Text string
	// Delta marks an EventProgress whose Text is a piece of a text block
	// streamed in parts (agy's text deltas), not a whole block: a line may
	// run on into the next one, so the adapter holds a step line still open
	// at its end (chatanswer.HeldStepTail).
	Delta bool

	Tool  string
	Input json.RawMessage
	// CallID is the harness's id for a tool call, when the driver reads one:
	// on the call (EventActivity), where the activity entry carries it and a
	// refused-call log record names it, and the same value on the call's
	// result (EventToolResult), which is how the per-tool log line joins the
	// two (toollog.go). The core-agent driver reads it on both events.
	CallID string
	// SkillCall marks a call of the harness's skill tool, and Skill is the
	// name its input asks for, or "" when the input names none the driver
	// can read. The name is the model's text: the per-tool log line writes it
	// only when the task's persona has a skill of that name.
	SkillCall bool
	Skill     string
	// ReadPath is the path a read_file call asks for (EventActivity), as
	// the model wrote it: the per-tool log line writes it, cleaned and cut,
	// only when the call fails (#9028). The core-agent driver reads it.
	ReadPath string
	// ErrorClass is why a failed read_file call failed (EventToolResult), as
	// the harness classed it (coreagentwire.ErrorClass*), or "" from a
	// harness that classes none.
	ErrorClass string

	// ToolResult is a tool result's content as answerscrub.Seen's
	// CollectToolResult reads it: a JSON string, or a JSON list of strings
	// for a result made of several text pieces. Empty for a result with no
	// content.
	ToolResult json.RawMessage

	// Failed is a turn the harness reported as failed, or a tool result it
	// reported as an error (EventToolResult). Token is the reason
	// token a failed terminal carries (`reason: <token>`); an empty Token on
	// a failed result completes the task with its text, as it always has.
	Failed    bool
	Token     string
	Telemetry resultTelemetry
}

// driver is cfg's harness driver: Config.Driver, which applyDefaults sets to
// core-agent, the image's harness, when it is unset. A Config that skipped
// applyDefaults gets a fresh core-agent driver, with no history.
func (cfg Config) driver() Driver {
	if cfg.Driver != nil {
		return cfg.Driver
	}
	return newCoreAgentDriver()
}

// prepareFailedToken is the reason token of a task whose driver could not
// prepare its next turn (Driver.PrepareTurn).
const prepareFailedToken = "harness-prepare-failed"

// turnDirs is what a turn runs against, for Driver.PrepareTurn: the
// adapter's working directory, which the harness inherits, resolved to an
// absolute path with symlinks evaluated so a driver can compare paths under
// it; and HOME from env, the harness's environment (nil inherits the
// adapter's own). Either is "" when it cannot be found out.
func (a *adapter) turnDirs(env []string) TurnDirs {
	var dirs TurnDirs
	if wd, err := os.Getwd(); err == nil {
		if resolved, err := filepath.EvalSymlinks(wd); err == nil {
			dirs.Workspace = resolved
		}
	}
	if env == nil {
		dirs.Home = os.Getenv("HOME")
		return dirs
	}
	// The last entry wins, as it does for the process exec starts.
	for _, kv := range env {
		if v, ok := strings.CutPrefix(kv, "HOME="); ok {
			dirs.Home = v
		}
	}
	return dirs
}

// ErrHarnessRemoved is DriverFor's answer for claude-code, the prototype
// harness removed from the worker image (#6707). A pod or an older image tag
// that still names it is refused rather than started.
var ErrHarnessRemoved = errors.New("the claude-code harness was removed from the worker image")

// DriverFor is the driver for harness h, the value of the worker's harness
// selector. Empty and core-agent are coreAgentDriver, the image's harness;
// Antigravity is agyDriver, which the worker refuses without its isolation
// waiver (cmd/worker-adapter's selectHarness). claude-code is
// ErrHarnessRemoved. Anything else is refused as unknown, never a fall back
// to another harness: a typo would otherwise run the wrong harness without a
// word.
func DriverFor(h persona.Harness) (Driver, error) {
	switch h {
	case "":
		// Absent is the image's harness, core-agent.
		return newCoreAgentDriver(), nil
	case persona.ClaudeCode:
		return nil, ErrHarnessRemoved
	case persona.Antigravity:
		return agyDriver{}, nil
	case persona.CoreAgent:
		return newCoreAgentDriver(), nil
	}
	return nil, fmt.Errorf("unknown harness %q (want %q or %q)", h, persona.Antigravity, persona.CoreAgent)
}

// turnRestarter is implemented by a driver whose harness takes one user
// turn per process: the adapter ends the process at each turn boundary and
// starts the next turn on a fresh one that resumes the conversation, so
// nothing the last turn started is still running when the driver prepares
// the next (Driver.PrepareTurn).
type turnRestarter interface {
	RestartsPerTurn() bool
}

func restartsPerTurn(d Driver) bool {
	r, ok := d.(turnRestarter)
	return ok && r.RestartsPerTurn()
}

// turnBudgeter is implemented by a driver whose argv carries a wall-clock
// bound for the harness, so a fresh process for a later turn gets the time
// left on the task rather than the whole of it.
type turnBudgeter interface {
	WithTurnBudget(argv []string, left time.Duration) []string
}

// resultTelemetry is one result line's figures for the usage artifact, read
// field by field so one off-shape field costs that field alone: the
// per-turn usage (model from the init line, the token counts, the web search
// count; zero where the line had nothing), and the names of the fields that were present but did
// not decode, for the one warning the adapter logs per line.
type resultTelemetry struct {
	usage   lib.Usage
	dropped []string
}
