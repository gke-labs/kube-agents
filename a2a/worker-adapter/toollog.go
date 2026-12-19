package workeradapter

// The per-tool log line of a profile task: one line on the adapter's log when
// a tool call starts and one when its result is in, with the task, the
// harness's id for the call, the tool's name, the status and, on the second,
// the time between the two as the adapter measured it. Both carry the label
// reportedBy: worker. A call of the
// harness's skill tool also names its skill. A failed read_file call's second
// line also names the path it asked for and why it failed, as the harness
// classed it (#9028). The path is bounded to the persona's and the
// workspace's directories: it is written only when, cleaned, it lies under
// one of them, and is "other" anywhere else, so the key holds no text from
// outside those roots. It is cut to the field budget, and written for no successful read
// and no other tool. Beyond that the lines hold no tool
// input and no result, and they are not audit records: they are what the harness
// reported, which a process in the worker can omit or forge
// (docs/designs/profile-worker-hooks.md, "The per-tool record").
//
// A call does not always leave both lines. A call with no result event (the
// harness was stopped, canceled or timed out) leaves the first only. Events
// the adapter drains without handling, after an abandon or after it stops
// the harness at a write refusal, leave none.

import (
	"encoding/json"
	"log/slog"
	"path/filepath"
	"strings"
	"time"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

const (
	// The two lines' messages. A reader finds the lines by these.
	toolCallStartedMsg = "tool call started"
	toolCallEndedMsg   = "tool call ended"

	// The values of the status key: the first line's, then the second
	// line's, from the result's error flag and never from its content.
	toolStatusStarted = "started"
	toolStatusOK      = "ok"
	toolStatusError   = "error"

	// The lines' keys. The task keys are not among them: the lines get them
	// from the task's logger (tasklog.go). The call key is the one the
	// refused-call line uses (refusal_log.go).
	toolLineCallKey     = "call"
	toolLineToolKey     = "tool"
	toolLineStatusKey   = "status"
	toolLineDurationKey = "durationMs"
	toolLineSkillKey    = "skill"
	// A failed read_file call's keys (#9028).
	toolLinePathKey       = "path"
	toolLineErrorClassKey = "errorClass"
	// The label of both lines: the line is the worker's own word. No reader
	// may trust it, and no alert and no gate reads it.
	toolLineReportedByKey    = "reportedBy"
	toolLineReportedByWorker = "worker"

	// toolLineOtherSkill is the skill key's value for a skill call that
	// names no skill of the task's persona, so the key holds no free text.
	toolLineOtherSkill = "other"
	// toolLineFieldMax is the byte budget of the call id and of the tool's
	// name on a line: both are the harness's text, and a stdout line can be
	// megabytes long. A longer one is cut on a rune boundary inside the
	// budget and marked (truncate).
	toolLineFieldMax = 200
	// toolLogOpenMax bounds the calls waiting for a result. A call past it
	// still gets both lines; its second line has no duration.
	toolLogOpenMax = 1024
)

// ToolLines turns on the per-tool log line for a task (Config.ToolLines).
type ToolLines struct {
	// Skills are the names of the skills of the task's persona: the only
	// names the skill key carries.
	Skills []string
	// PathRoots are the persona's and the workspace's directories: the only
	// places a failed read's path key names. Workdir, the first, is also what
	// a relative path is read against, as the harness reads it.
	PathRoots []string
}

// toolLineOtherPath is the path key's value for a failed read of a path
// outside every root, so the key holds no free text.
const toolLineOtherPath = "other"

// toolLog writes one task's per-tool lines. A nil toolLog writes nothing.
// It is used from the adapter's event loop only.
type toolLog struct {
	log    *slog.Logger
	skills map[string]bool
	roots  []string
	// workdir is what a relative path is read against: PathRoots' first, or
	// "" when it isn't a usable root.
	workdir string
	// scrub is the task's answer scrub (adapter.scrub): the task's seen
	// values and the shape rules. A path it changes holds a value it
	// redacts and is written as other. Nil (a test's log) skips it.
	scrub func(string) string
	// open is the calls whose result is not in yet, by call id.
	open map[string]openToolCall
}

type openToolCall struct {
	tool    string
	skill   string // the skill key's value, or "" for a tool that is not the skill tool
	path    string // a read_file call's path, cleaned and cut; written only if it fails
	started time.Time
}

// newToolLog is the per-tool log of the task whose logger log is, or nil
// when lines is nil.
func newToolLog(log *slog.Logger, lines *ToolLines) *toolLog {
	if lines == nil {
		return nil
	}
	skills := make(map[string]bool, len(lines.Skills))
	for _, name := range lines.Skills {
		skills[name] = true
	}
	var roots []string
	workdir := ""
	for i, root := range lines.PathRoots {
		// Not "/": a root there would bound nothing.
		if root == "" || !filepath.IsAbs(root) || filepath.Clean(root) == string(filepath.Separator) {
			continue
		}
		roots = append(roots, filepath.Clean(root))
		if i == 0 {
			workdir = filepath.Clean(root)
		}
	}
	return &toolLog{log: log, skills: skills, roots: roots, workdir: workdir, open: map[string]openToolCall{}}
}

// started writes the first line of a tool call (EventActivity) and keeps the
// call for its result. Only an id that fits the line uncut is kept: two
// longer ids can share the part that is left.
func (l *toolLog) started(ev Event) {
	if l == nil {
		return
	}
	call := openToolCall{tool: truncate(ev.Tool, toolLineFieldMax), started: ev.At}
	if ev.Tool == coreAgentReadTool {
		call.path = truncate(l.boundedPath(ev.ReadPath), toolLineFieldMax)
	}
	if ev.SkillCall {
		call.skill = toolLineOtherSkill
		if l.skills[ev.Skill] {
			call.skill = ev.Skill
		}
	}
	id := truncate(ev.CallID, toolLineFieldMax)
	if id != "" && id == ev.CallID && len(l.open) < toolLogOpenMax {
		l.open[id] = call
	}
	attrs := l.attrs(id, call, toolStatusStarted)
	// DO NOT MERGE: twin-only for #9757's retro top-up. The fleet-audit
	// script command line a bash call runs (commands only, never output),
	// scrubbed and cut, so a parent that ends without finish can be read.
	if ev.Tool == "bash" {
		var in struct {
			Command string `json:"command"`
		}
		if json.Unmarshal(ev.Input, &in) == nil && strings.Contains(in.Command, "/opt/kube-agents/scripts/fleet-audit/") {
			full, _, _ := strings.Cut(in.Command, "\n")
			cmd := truncate(full, 600)
			// The whole first line and the cut written from it must both pass
			// the scrubber and logSafe unchanged, or nothing of it is logged.
			clean := func(t string) bool { return l.scrub(t) == t && logSafe(t) == t }
			if l.scrub == nil || !clean(full) || !clean(cmd) {
				cmd = "(withheld)"
			}
			attrs = append(attrs, "twinScript", cmd)
		}
	}
	l.log.Info(toolCallStartedMsg, attrs...)
}

// ended writes the second line of a tool call (EventToolResult). A result
// whose call was not kept (no id, a cut id, an id that never started, a call
// past toolLogOpenMax) gets its line with no duration and with the tool's
// name only where the driver puts it on the result. A duration needs the
// read time of both events (Event.At).
func (l *toolLog) ended(ev Event) {
	if l == nil {
		return
	}
	// By the whole id: a kept id was never cut (started).
	call, known := l.open[ev.CallID]
	delete(l.open, ev.CallID)
	if !known {
		call = openToolCall{tool: truncate(ev.Tool, toolLineFieldMax)}
	}
	status := toolStatusOK
	if ev.Failed {
		status = toolStatusError
	}
	attrs := l.attrs(truncate(ev.CallID, toolLineFieldMax), call, status)
	if known && !call.started.IsZero() && !ev.At.IsZero() {
		attrs = append(attrs, toolLineDurationKey, ev.At.Sub(call.started).Milliseconds())
	}
	if ev.Failed && call.tool == coreAgentReadTool {
		// The path only from the kept call: a result carries none.
		if known && call.path != "" {
			attrs = append(attrs, toolLinePathKey, call.path)
		}
		if class := readErrorClass(ev.ErrorClass); class != "" {
			attrs = append(attrs, toolLineErrorClassKey, class)
		}
	}
	// DO NOT MERGE: twin-only, the bash call's exit code (no output).
	if call.tool == "bash" {
		var out struct {
			ExitCode *int `json:"exit_code"`
		}
		if json.Unmarshal(ev.ToolResult, &out) == nil && out.ExitCode != nil {
			attrs = append(attrs, "twinExit", *out.ExitCode)
		}
	}
	l.log.Info(toolCallEndedMsg, attrs...)
}

// boundedPath is a read's path as the line writes it: cleaned, and read
// against the workdir when relative, if it lies under a root; "other"
// when it doesn't, or carries a rune logSafe would drop; "" for none.
func (l *toolLog) boundedPath(path string) string {
	if path == "" {
		return ""
	}
	// A leading "~" is the harness's home, which no root is: written as
	// a workspace path it would name a file that was never read.
	if logSafe(path) != path || strings.HasPrefix(path, "~") {
		return toolLineOtherPath
	}
	// The roots bound where a path points, not what its text holds: a
	// relative path is joined to the workdir whatever it says, so a
	// credential handed to read_file as a path would pass the bound. The
	// scrub runs on the raw text, before the join and Clean reshape it.
	if l.scrub != nil && l.scrub(path) != path {
		return toolLineOtherPath
	}
	if !filepath.IsAbs(path) {
		if l.workdir == "" {
			return toolLineOtherPath
		}
		path = filepath.Join(l.workdir, path)
	}
	path = filepath.Clean(path)
	for _, root := range l.roots {
		if path == root || strings.HasPrefix(path, root+string(filepath.Separator)) {
			return path
		}
	}
	return toolLineOtherPath
}

// readErrorClass is a failed read's class as the line writes it: one of the
// harness's values, "other" for a value it doesn't know (so the key holds no
// free text), and "" for none, from a harness that classes none.
func readErrorClass(class string) string {
	switch class {
	case "":
		return ""
	case coreagentwire.ErrorClassMissing, coreagentwire.ErrorClassRefused, coreagentwire.ErrorClassOther:
		return class
	default:
		return coreagentwire.ErrorClassOther
	}
}

// logSafe drops every rune of s that could break or disguise a log line: the
// control characters (newlines and escapes among them), the line and
// paragraph separators, and the format characters (bidirectional overrides
// among them).
func logSafe(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || unicode.In(r, unicode.Zl, unicode.Zp, unicode.Cf) {
			return -1
		}
		return r
	}, s)
}

func (l *toolLog) attrs(id string, call openToolCall, status string) []any {
	attrs := []any{toolLineCallKey, id, toolLineToolKey, call.tool, toolLineStatusKey, status}
	if call.skill != "" {
		attrs = append(attrs, toolLineSkillKey, call.skill)
	}
	return append(attrs, toolLineReportedByKey, toolLineReportedByWorker)
}
