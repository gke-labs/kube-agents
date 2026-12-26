package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
)

// toolLogHarness is a toolLog over a buffer and a clock the test moves, fed
// with a harness's lines through its driver's decoder: the path a profile
// task's tool events take: core-agent-harness lines.
type toolLogHarness struct {
	t       *testing.T
	log     *toolLog
	buf     *bytes.Buffer
	now     time.Time
	decoder Decoder
}

// testPathRoots are the harness's workspace and persona directories.
var testPathRoots = []string{"/w", "/opt/data/persona"}

// newToolLogHarness is the harness over the core-agent decoder, after the
// init line that opens a turn: the decoder ignores a line before it.
func newToolLogHarness(t *testing.T, skills ...string) *toolLogHarness {
	t.Helper()
	h := &toolLogHarness{t: t, buf: &bytes.Buffer{}, now: time.Unix(1_700_000_000, 0), decoder: coreAgentDriver{}.NewDecoder()}
	h.log = newToolLog(withTaskKey(slog.New(slog.NewJSONHandler(h.buf, nil)), "task-1"), &ToolLines{Skills: skills, PathRoots: testPathRoots})
	h.feed(`{"type":"init","session":"s1","model":"m"}`)
	return h
}

// feed decodes one harness line, stamps its events with the test's clock as
// the adapter's stdout scanner stamps them with the real one, and hands the
// tool events to the log, as the adapter's event loop does.
func (h *toolLogHarness) feed(line string) {
	h.t.Helper()
	evs, err := h.decoder.Decode([]byte(line))
	if err != nil {
		h.t.Fatalf("decode %s: %v", line, err)
	}
	for _, ev := range evs {
		ev.At = h.now
		switch ev.Kind {
		case EventActivity:
			h.log.started(ev)
		case EventToolResult:
			h.log.ended(ev)
		}
	}
}

func (h *toolLogHarness) advance(d time.Duration) { h.now = h.now.Add(d) }

// lines is the log so far as decoded JSON objects, without slog's own time
// and level keys.
func (h *toolLogHarness) lines() []map[string]any {
	h.t.Helper()
	return toolLines(h.t, h.buf.String())
}

// toolLines is the per-tool lines of a JSON log, each without slog's own
// time and level keys.
func toolLines(t *testing.T, log string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, raw := range strings.Split(strings.TrimSpace(log), "\n") {
		if raw == "" {
			continue
		}
		var line map[string]any
		if err := json.Unmarshal([]byte(raw), &line); err != nil {
			t.Fatalf("log line %q: %v", raw, err)
		}
		if msg := line["msg"]; msg != toolCallStartedMsg && msg != toolCallEndedMsg {
			continue
		}
		delete(line, "time")
		delete(line, "level")
		out = append(out, line)
	}
	return out
}

// wantLines compares whole lines, so a key the line must not have (the
// tool's input, its result, audit_event) fails as an unexpected key.
func wantLines(t *testing.T, got []map[string]any, want ...map[string]any) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("%d lines, want %d: %v", len(got), len(want), got)
	}
	for i := range want {
		if !maps.Equal(got[i], want[i]) {
			t.Errorf("line %d\n got %v\nwant %v", i, got[i], want[i])
		}
	}
}

// caCall and caAnswer are core-agent-harness's lines for a
// tool call and its result.
func caCall(id, tool, input string) string {
	return fmt.Sprintf(`{"type":"tool_call","id":%q,"tool":%q,"input":%s}`, id, tool, input)
}

func caAnswer(id, content string, failed bool) string {
	return fmt.Sprintf(`{"type":"tool_result","id":%q,"text":%q,"failed":%t}`, id, content, failed)
}

// A tool call that succeeds leaves a start line and an end line with the
// same call id, the status from the error flag and the duration the adapter
// measured, and nothing of the input or the result.
func TestAToolCallLeavesAStartLineAndAnEndLine(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(caCall("toolu_1", "Bash", `{"command":"echo INPUT-MARKER"}`))
	h.advance(1500 * time.Millisecond)
	h.feed(caAnswer("toolu_1", "RESULT-MARKER", false))

	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "toolu_1", "tool": "Bash", "status": "started"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "toolu_1", "tool": "Bash", "status": "ok", "durationMs": float64(1500)},
	)
	for _, marker := range []string{"INPUT-MARKER", "RESULT-MARKER", "audit_event"} {
		if strings.Contains(h.buf.String(), marker) {
			t.Errorf("the log holds %q:\n%s", marker, h.buf.String())
		}
	}
}

// A result the harness flags as an error ends the call with status error.
func TestAToolCallThatFailsEndsWithStatusError(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(caCall("toolu_1", "Bash", `{"command":"false"}`))
	h.advance(20 * time.Millisecond)
	h.feed(caAnswer("toolu_1", "exit status 1", true))

	lines := h.lines()
	if len(lines) != 2 || lines[1]["status"] != "error" || lines[1]["durationMs"] != float64(20) {
		t.Fatalf("lines %v, want an end line with status error after 20 ms", lines)
	}
}

// Two calls that run at the same time, answered in the other order, each
// end with their own call id, tool and duration.
func TestTwoParallelToolCallsEachEndWithTheirOwnIDAndDuration(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(caCall("toolu_a", "read_file", `{"path":"a"}`))
	h.feed(caCall("toolu_b", "grep", `{"pattern":"b"}`))
	h.advance(300 * time.Millisecond)
	h.feed(caAnswer("toolu_b", "b", false))
	h.advance(900 * time.Millisecond)
	h.feed(caAnswer("toolu_a", "a", true))

	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "toolu_a", "tool": "read_file", "status": "started"},
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "toolu_b", "tool": "grep", "status": "started"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "toolu_b", "tool": "grep", "status": "ok", "durationMs": float64(300)},
		// A failed read_file names its path (#9028); this harness line
		// classes nothing, so there is no class key.
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "toolu_a", "tool": "read_file", "status": "error", "durationMs": float64(1200), "path": "/w/a"},
	)
}

func coreAgentCall(id, tool, input string) string {
	return fmt.Sprintf(`{"type":"tool_call","id":%q,"tool":%q,"input":%s}`, id, tool, input)
}

func coreAgentAnswer(id, tool, text string, failed bool) string {
	return fmt.Sprintf(`{"type":"tool_result","id":%q,"tool":%q,"text":%q,"failed":%t}`, id, tool, text, failed)
}

// A core-agent result the harness flags as failed ends the call with status
// error.
func TestACoreAgentToolCallThatFailsEndsWithStatusError(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(coreAgentCall("call-1", "bash", `{"command":"false"}`))
	h.advance(20 * time.Millisecond)
	h.feed(coreAgentAnswer("call-1", "bash", `{"error":"exit status 1"}`, true))

	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "call-1", "tool": "bash", "status": "started"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "call-1", "tool": "bash", "status": "error", "durationMs": float64(20)},
	)
}

// Two core-agent calls that run at the same time, answered in the other
// order, each end with their own call id, tool and duration.
func TestTwoParallelCoreAgentToolCallsEachEndWithTheirOwnIDAndDuration(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(coreAgentCall("call-a", "bash", `{"command":"a"}`))
	h.feed(coreAgentCall("call-b", "list_skills", `{}`))
	h.advance(300 * time.Millisecond)
	h.feed(coreAgentAnswer("call-b", "list_skills", `{"skills":[]}`, false))
	h.advance(900 * time.Millisecond)
	h.feed(coreAgentAnswer("call-a", "bash", `{"error":"a"}`, true))

	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "call-a", "tool": "bash", "status": "started"},
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "call-b", "tool": "list_skills", "status": "started"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "call-b", "tool": "list_skills", "status": "ok", "durationMs": float64(300)},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "call-a", "tool": "bash", "status": "error", "durationMs": float64(1200)},
	)
}

// The skill key is on both lines of a core-agent load_skill call and on no
// other tool's, by the same rule as for Claude Code's Skill tool.
func TestTheSkillKeyOfACoreAgentCallHoldsOnlyASkillOfThePersona(t *testing.T) {
	for _, tc := range []struct {
		name, tool, input string
		want              any // the skill key's value, or nil for no key
	}{
		{"a skill of the persona", "load_skill", `{"name":"triage"}`, "triage"},
		{"a skill the persona does not have", "load_skill", `{"name":"free text INPUT-MARKER"}`, "other"},
		{"a skill call with no name", "load_skill", `{"args":"INPUT-MARKER"}`, "other"},
		{"a skill call whose name is not a string", "load_skill", `{"name":7}`, "other"},
		{"a skill call whose key has another case", "load_skill", `{"Name":"triage"}`, "other"},
		{"a skill call with no input object", "load_skill", `"INPUT-MARKER"`, "other"},
		{"the tool that reads a file of a skill", "load_skill_resource", `{"skill_name":"triage","resource_path":"a"}`, nil},
		{"another tool with a name key in its input", "bash", `{"name":"triage"}`, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := newToolLogHarness(t, "notes", "triage")
			h.feed(coreAgentCall("call-1", tc.tool, tc.input))
			h.feed(coreAgentAnswer("call-1", tc.tool, `{"result":"loaded"}`, false))
			lines := h.lines()
			if len(lines) != 2 {
				t.Fatalf("%d lines, want 2: %v", len(lines), lines)
			}
			for i, line := range lines {
				if got, has := line["skill"]; got != tc.want || has != (tc.want != nil) {
					t.Errorf("line %d: skill %v (present %t), want %v", i, got, has, tc.want)
				}
			}
			if strings.Contains(h.buf.String(), "INPUT-MARKER") {
				t.Errorf("the log holds the input:\n%s", h.buf.String())
			}
		})
	}
}

// The core-agent driver reads exactly one tool of the persona's skills
// toolset as a skill call (coreAgentSkillTool). With that name apart from
// the toolset's names, a skill call logs no skill key.
func TestTheCoreAgentDriverReadsOneSkillToolAsASkillCall(t *testing.T) {
	var read []string
	for _, tool := range toolgrant.CoreAgentSkillTools {
		d := coreAgentDriver{}.NewDecoder()
		if _, err := d.Decode([]byte(`{"type":"init","session":"s1","model":"m"}`)); err != nil {
			t.Fatal(err)
		}
		evs, err := d.Decode([]byte(coreAgentCall("call-1", tool, `{"name":"triage"}`)))
		if err != nil || len(evs) != 1 {
			t.Fatalf("a call of the skills tool %q decodes to %v, %v; want one event", tool, evs, err)
		}
		if evs[0].SkillCall {
			read = append(read, tool)
		}
	}
	if !slices.Equal(read, []string{coreAgentSkillTool}) {
		t.Errorf("the driver reads %v of the skills toolset %v as a skill call, want only %q", read, toolgrant.CoreAgentSkillTools, coreAgentSkillTool)
	}
}

// A result with no start line on record still gets its end line, without a
// duration: a result with no id, one whose id was never started, and a call
// past the bound on calls waiting for a result.
func TestAResultWithNoStartOnRecordEndsWithNoDuration(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(`{"type":"tool_result","text":"x"}`)
	h.feed(caAnswer("toolu_unknown", "x", true))
	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "", "tool": "", "status": "ok"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "toolu_unknown", "tool": "", "status": "error"},
	)

	h = newToolLogHarness(t)
	for i := range toolLogOpenMax + 1 {
		h.feed(caCall(fmt.Sprintf("toolu_%d", i), "Bash", `{}`))
	}
	h.advance(time.Second)
	h.feed(caAnswer("toolu_0", "x", false))
	h.feed(caAnswer(fmt.Sprintf("toolu_%d", toolLogOpenMax), "x", false))
	lines := h.lines()
	kept, past := lines[len(lines)-2], lines[len(lines)-1]
	if kept["durationMs"] != float64(1000) {
		t.Errorf("a call inside the bound ended as %v, want a duration of 1000 ms", kept)
	}
	if _, has := past["durationMs"]; has || past["status"] != "ok" {
		t.Errorf("the call past the bound ended as %v, want status ok and no duration", past)
	}
	if len(h.log.open) != toolLogOpenMax-1 {
		t.Errorf("%d calls still wait for a result, want %d", len(h.log.open), toolLogOpenMax-1)
	}
}

// A core-agent result with no start line on record ends with the tool's
// name, which the core-agent driver puts on the result event, and with no
// duration: a result whose id was never started, and a result with no id.
func TestACoreAgentResultWithNoStartOnRecordEndsWithTheToolsName(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(coreAgentAnswer("call-unknown", "bash", `{"error":"exit status 1"}`, true))
	h.feed(coreAgentAnswer("", "list_skills", `{"skills":[]}`, false))
	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "call-unknown", "tool": "bash", "status": "error"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "", "tool": "list_skills", "status": "ok"},
	)
}

// The call id and the tool's name are the harness's text: each is cut. A cut
// id joins no result to a call, so two long ids that share their first bytes
// are not taken for one call.
func TestALongCallIDAndToolNameAreCut(t *testing.T) {
	h := newToolLogHarness(t)
	long := strings.Repeat("x", 3*toolLineFieldMax)
	h.feed(caCall(long+"-a", long, `{}`))
	h.feed(caCall(long+"-b", "Bash", `{}`))
	h.advance(time.Second)
	h.feed(caAnswer(long+"-a", "x", false))
	h.feed(caAnswer(long+"-b", "x", false))
	lines := h.lines()
	if len(lines) != 4 {
		t.Fatalf("%d lines, want 4", len(lines))
	}
	cut := func(line map[string]any, key string) {
		t.Helper()
		if got := line[key].(string); len(got) > toolLineFieldMax+len("…") || !strings.HasSuffix(got, "…") || !strings.HasPrefix(long, strings.TrimSuffix(got, "…")) {
			t.Errorf("%s is %q (%d bytes), want a cut and marked value inside %d bytes", key, got, len(got), toolLineFieldMax)
		}
	}
	cut(lines[0], "tool")
	for i, line := range lines {
		cut(line, "call")
		if _, has := line["durationMs"]; has {
			t.Errorf("line %d joined a cut id to a call: %v", i, line)
		}
	}
	if lines[2]["tool"] != "" || lines[3]["tool"] != "" {
		t.Errorf("an end line took the tool of a call that it was not joined to: %v, %v", lines[2], lines[3])
	}
	if len(h.log.open) != 0 {
		t.Errorf("%d calls with a cut id were kept", len(h.log.open))
	}
}

// The cut of the tool's name holds on the result path too. A core-agent
// result whose call is not on record takes the name from the result event,
// so a long name there is cut and marked like the name of a start line: a
// result whose id was never started, and a result with no id.
func TestALongToolNameOnACoreAgentResultWithNoStartOnRecordIsCut(t *testing.T) {
	h := newToolLogHarness(t)
	long := strings.Repeat("x", 3*toolLineFieldMax)
	h.feed(coreAgentAnswer("call-unknown", long, `{}`, false))
	h.feed(coreAgentAnswer("", long, `{}`, false))
	lines := h.lines()
	if len(lines) != 2 {
		t.Fatalf("%d lines, want 2", len(lines))
	}
	want := strings.Repeat("x", toolLineFieldMax) + "…"
	for i, line := range lines {
		if got, _ := line["tool"].(string); got != want {
			t.Errorf("line %d: tool is %q (%d bytes), want the first %d bytes and the mark", i, got, len(got), toolLineFieldMax)
		}
	}
}

// A duration needs the read time of both events: with one missing the end
// line has none, never a duration from a zero time.
func TestAnEventWithNoReadTimeGivesNoDuration(t *testing.T) {
	var buf bytes.Buffer
	l := newToolLog(withTaskKey(slog.New(slog.NewJSONHandler(&buf, nil)), "task-1"), &ToolLines{})
	at := time.Unix(1_700_000_000, 0)
	l.started(Event{Kind: EventActivity, Tool: "Bash", CallID: "no-start-time"})
	l.ended(Event{Kind: EventToolResult, CallID: "no-start-time", At: at})
	l.started(Event{Kind: EventActivity, Tool: "Bash", CallID: "no-end-time", At: at})
	l.ended(Event{Kind: EventToolResult, CallID: "no-end-time"})
	lines := toolLines(t, buf.String())
	if len(lines) != 4 {
		t.Fatalf("%d lines, want 4", len(lines))
	}
	for _, i := range []int{1, 3} {
		if _, has := lines[i]["durationMs"]; has || lines[i]["tool"] != "Bash" {
			t.Errorf("line %d is %v, want the call's tool and no duration", i, lines[i])
		}
	}
}

// The read time of an event is taken where the adapter reads the harness's
// stdout, ahead of whatever takes the events: a duration must not include
// the time the event loop is held by a publish. The test takes no event
// until the scanner has read every line, so a read time that is missing, or
// later than that moment, was not taken at the read. The wait is a backstop
// for a scanner that never ends, far above the milliseconds a run takes.
func TestEachEventCarriesWhenTheAdapterReadItsLine(t *testing.T) {
	stream := filepath.Join(t.TempDir(), "stream.jsonl")
	if err := os.WriteFile(stream, []byte(`{"type":"init","session":"s1","model":"m"}`+"\n"+caCall("toolu_1", "bash", `{}`)+"\n"+caAnswer("toolu_1", "x", false)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	harness := stub(t, fmt.Sprintf("read first || exit 1\ncat %s\n", stream))
	p, err := startHarnessWith(newCoreAgentDriver(), harness, os.Environ(), "go", reapBoundForTest, slog.New(slog.NewJSONHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		p.kill(0)
		_ = p.cmd.Wait()
		p.reaped()
	})
	select {
	case <-p.scanDone:
	case <-time.After(30 * time.Second):
		t.Fatal("the stdout scanner did not reach the end of a two-line stream")
	}
	taken := time.Now()
	var kinds []EventKind
	for evs := range p.events {
		for _, ev := range evs {
			kinds = append(kinds, ev.Kind)
			if ev.At.IsZero() || ev.At.After(taken) {
				t.Errorf("event %v was read at %v, want a time at or before %v, when the test took the first event", ev.Kind, ev.At, taken)
			}
		}
	}
	if !slices.Equal(kinds, []EventKind{EventInit, EventActivity, EventToolResult}) {
		t.Errorf("events %v, want the init, one tool call and its result", kinds)
	}
}

// With no ToolLines the adapter writes no per-tool line.
func TestNoToolLinesWritesNoLine(t *testing.T) {
	var buf bytes.Buffer
	l := newToolLog(withTaskKey(slog.New(slog.NewJSONHandler(&buf, nil)), "task-1"), nil)
	l.started(Event{Kind: EventActivity, Tool: "Bash", CallID: "toolu_1"})
	l.ended(Event{Kind: EventToolResult, CallID: "toolu_1"})
	if l != nil || buf.Len() != 0 {
		t.Errorf("a log with no ToolLines wrote %q", buf.String())
	}
}

// End to end: a profile worker's task leaves the two lines on the worker's
// log, with the task's id and the persona's skill name, and with nothing of
// the tool's input or result. The activity entry on the bus keeps the tool,
// its scrubbed title and the call's id, and none of the tool's input, as it
// does for each driver that reads a call id.
func TestAProfileTaskLeavesItsToolLinesOnTheWorkersLog(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	root := t.TempDir()
	stream := filepath.Join(root, "stream.jsonl")
	if err := os.WriteFile(stream, []byte(strings.Join([]string{
		`{"type":"init","session":"s-e2e","model":"m"}`,
		`{"type":"tool_call","id":"call_e2e","tool":"load_skill","input":{"name":"fleet-audit","args":"INPUT-MARKER"}}`,
		`{"type":"tool_result","id":"call_e2e","tool":"load_skill","text":"RESULT-MARKER"}`,
		`{"type":"result","text":"done"}`,
	}, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	harness := stub(t, fmt.Sprintf("read first || exit 1\ncat %s\n", stream))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, url, harness)
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
	var logBuf syncBuffer
	cfg.Logger = slog.New(slog.NewJSONHandler(&logBuf, nil))
	ln, addr := readyListener(t)
	go func() {
		_ = RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
			Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
			PersonaDir: fleetAuditPersona, Harness: persona.CoreAgent, Workdir: "/scratch",
		})
	}()
	waitReady(t, addr)

	const task = "task-tool-lines"
	d.offer(task, profileSubmission(t, task, "do the thing", nil), 5)
	d.nextAccept(5 * time.Second)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	if _, final := drainLeases(d, task, 20*time.Second); !final {
		t.Fatal("no final renewal")
	}

	lines := toolLines(t, logBuf.String())
	if len(lines) != 2 {
		t.Fatalf("%d per-tool lines, want 2:\n%s", len(lines), logBuf.String())
	}
	// The duration is the real clock's here, so only its presence is held:
	// it is there when the stdout scanner stamped both events (Event.At).
	// Its value is the pure tests'.
	if _, has := lines[1]["durationMs"]; !has {
		t.Errorf("the end line has no duration: %v", lines[1])
	}
	delete(lines[1], "durationMs")
	// The task keys are the task logger's: the worker's profile and tier,
	// and the task id and the correlationId of the submission.
	wantLines(t, lines,
		map[string]any{"msg": "tool call started", "profile": pwProfile, "tier": pwTier, "task": task, "correlationId": "corr-" + task, "reportedBy": "worker", "call": "call_e2e", "tool": "load_skill", "status": "started", "skill": "fleet-audit"},
		map[string]any{"msg": "tool call ended", "profile": pwProfile, "tier": pwTier, "task": task, "correlationId": "corr-" + task, "reportedBy": "worker", "call": "call_e2e", "tool": "load_skill", "status": "ok", "skill": "fleet-audit"},
	)
	for _, marker := range []string{"INPUT-MARKER", "RESULT-MARKER"} {
		if strings.Contains(logBuf.String(), marker) {
			t.Errorf("the worker's log holds %q:\n%s", marker, logBuf.String())
		}
	}

	activity := foldTask(t, testClient(t, url), pwProfile, task).Artifact(lib.ArtifactActivity)
	if activity == nil || len(activity.Parts) != 1 {
		t.Fatalf("the activity artifact is %+v, want one entry", activity)
	}
	var entry map[string]json.RawMessage
	if err := json.Unmarshal(activity.Parts[0].Data, &entry); err != nil {
		t.Fatal(err)
	}
	if keys := slices.Sorted(maps.Keys(entry)); !slices.Equal(keys, []string{"callId", "title", "tool"}) ||
		string(entry["tool"]) != `"load_skill"` || strings.Contains(string(activity.Parts[0].Data), "INPUT-MARKER") ||
		string(entry["callId"]) != `"call_e2e"` {
		t.Errorf("the activity entry is %s, want the tool, its title and the call's id, and none of its input", activity.Parts[0].Data)
	}
}

func coreAgentReadAnswer(id, text, class string) string {
	return fmt.Sprintf(`{"type":"tool_result","id":%q,"tool":"read_file","text":%q,"failed":true,"errorClass":%q}`, id, text, class)
}

// A failed core-agent read_file call's end line names the path it asked for
// and the harness's class for the failure; its start line names neither.
// A read that works, and a failed call of another tool whose input names a
// path, name none.
func TestAFailedReadFileNamesItsPathAndNothingElse(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(coreAgentCall("r-miss", "read_file", `{"path":"/opt/data/persona/missing.md","limit":20}`))
	h.feed(coreAgentCall("r-ok", "read_file", `{"path":"/opt/data/persona/AGENTS.md"}`))
	h.feed(coreAgentCall("w-fail", "write_file", `{"path":"/etc/secret","content":"token-abc"}`))
	h.feed(coreAgentCall("b-fail", "bash", `{"command":"cat /etc/secret","path":"/etc/secret"}`))
	h.advance(10 * time.Millisecond)
	h.feed(coreAgentReadAnswer("r-miss", `{"error":"read_file: open /opt/data/persona/missing.md: no such file or directory"}`, "missing"))
	h.feed(coreAgentAnswer("r-ok", "read_file", `{"content":"hello"}`, false))
	h.feed(coreAgentAnswer("w-fail", "write_file", `{"error":"write_file denied"}`, true))
	h.feed(coreAgentAnswer("b-fail", "bash", `{"error":"bash denied"}`, true))

	wantLines(t, h.lines(),
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "r-miss", "tool": "read_file", "status": "started"},
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "r-ok", "tool": "read_file", "status": "started"},
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "w-fail", "tool": "write_file", "status": "started"},
		map[string]any{"msg": "tool call started", "task": "task-1", "reportedBy": "worker", "call": "b-fail", "tool": "bash", "status": "started"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "r-miss", "tool": "read_file", "status": "error", "durationMs": float64(10),
			"path": "/opt/data/persona/missing.md", "errorClass": "missing"},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "r-ok", "tool": "read_file", "status": "ok", "durationMs": float64(10)},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "w-fail", "tool": "write_file", "status": "error", "durationMs": float64(10)},
		map[string]any{"msg": "tool call ended", "task": "task-1", "reportedBy": "worker", "call": "b-fail", "tool": "bash", "status": "error", "durationMs": float64(10)},
	)
}

// A failed read's path is written only under the workspace or the persona,
// as the skill key holds only the persona's skill names: anywhere else, or
// escaping a root with "..", or a root that isn't absolute or is "/", it is
// "other". A relative path is read against the workspace, as the harness
// reads it.
func TestAFailedReadFilesPathIsBoundedToTheRoots(t *testing.T) {
	cases := []struct{ path, want string }{
		{"/opt/data/persona/missing.md", "/opt/data/persona/missing.md"},
		{"/w/notes/../a.txt", "/w/a.txt"},
		{"notes/a.txt", "/w/notes/a.txt"},
		{"/w", "/w"},
		{"/etc/secret", "other"},
		{"/w/../etc/secret", "other"},
		{"../etc/secret", "other"},
		{"/wx/a", "other"},
		{"/opt/data/personal/a", "other"},
		// The harness reads "~" as its home, which is under no root.
		{"~/.config/gcloud/credentials.db", "other"},
		{"~", "other"},
	}
	h := newToolLogHarness(t)
	for i, c := range cases {
		input, err := json.Marshal(map[string]string{"path": c.path})
		if err != nil {
			t.Fatal(err)
		}
		id := fmt.Sprintf("r-%d", i)
		h.feed(coreAgentCall(id, "read_file", string(input)))
		h.feed(coreAgentReadAnswer(id, `{"error":"x"}`, "missing"))
	}
	lines := h.lines()
	for i, c := range cases {
		if got := lines[2*i+1]["path"]; got != c.want {
			t.Errorf("path %q is written as %v, want %q", c.path, got, c.want)
		}
	}
	for _, roots := range [][]string{nil, {"/"}, {"w", ""}} {
		var buf bytes.Buffer
		l := newToolLog(withTaskKey(slog.New(slog.NewJSONHandler(&buf, nil)), "task-1"), &ToolLines{PathRoots: roots})
		for _, p := range []string{"/etc/secret", "etc/secret", "/"} {
			if got := l.boundedPath(p); got != toolLineOtherPath {
				t.Errorf("roots %q: path %q is %q, want other", roots, p, got)
			}
		}
	}
}

// A path the model wrote to forge or disguise a log line is "other": a rune
// logSafe would drop puts it outside the bound whatever root it names. A
// long path under a root is cut to the field budget, on a rune boundary.
func TestAFailedReadFilesPathCannotForgeALogLine(t *testing.T) {
	forged := "/w/a\n{\"msg\":\"tool call ended\",\"status\":\"ok\"}\r\x1b[2K  \u202ex\u2028\u0000\t"
	long := "/w/" + strings.Repeat("é", 300)
	h := newToolLogHarness(t)
	for i, p := range []string{forged, long} {
		input, err := json.Marshal(map[string]string{"path": p})
		if err != nil {
			t.Fatal(err)
		}
		id := fmt.Sprintf("r-%d", i)
		h.feed(coreAgentCall(id, "read_file", string(input)))
		h.feed(coreAgentReadAnswer(id, `{"error":"x"}`, "other"))
	}
	lines := h.lines()
	if len(lines) != 4 {
		t.Fatalf("lines %v, want four", lines)
	}
	if got := lines[1]["path"]; got != toolLineOtherPath {
		t.Fatalf("forged path written as %v, want other", got)
	}
	path, _ := lines[3]["path"].(string)
	if !strings.HasPrefix(path, "/w/é") || len(path) > toolLineFieldMax+len("…") || !strings.HasSuffix(path, "…") {
		t.Fatalf("path is %d bytes (%q), want it cut to %d and marked", len(path), path, toolLineFieldMax)
	}
	if !utf8.ValidString(path) {
		t.Fatalf("path %q is cut inside a rune", path)
	}
}

// A harness that classes no failure (one from before the class) still gets
// the path on the line, with no class key. A class value the adapter doesn't
// know is written as other, so the key holds no free text. A failed result
// for a call the log never kept gets the class but no path.
func TestAFailedReadFilesClassIsOneOfTheKnownValues(t *testing.T) {
	h := newToolLogHarness(t)
	h.feed(coreAgentCall("old", "read_file", `{"path":"/w/a"}`))
	h.feed(coreAgentAnswer("old", "read_file", `{"error":"x"}`, true))
	h.feed(coreAgentCall("odd", "read_file", `{"path":"/w/b"}`))
	h.feed(coreAgentReadAnswer("odd", `{"error":"x"}`, "free text from a harness"))
	h.feed(coreAgentReadAnswer("never-started", `{"error":"x"}`, "refused"))

	lines := h.lines()
	if len(lines) != 5 {
		t.Fatalf("lines %v, want five", lines)
	}
	if l := lines[1]; l["path"] != "/w/a" || l["errorClass"] != nil {
		t.Errorf("an unclassed failure's line %v, want the path and no class", l)
	}
	if l := lines[3]; l["path"] != "/w/b" || l["errorClass"] != "other" {
		t.Errorf("an unknown class's line %v, want the path and class other", l)
	}
	if l := lines[4]; l["path"] != nil || l["errorClass"] != "refused" {
		t.Errorf("a never-started call's line %v, want the class and no path", l)
	}
}

// A profile task's tool lines carry the workspace as the first root (what a
// relative path is read against), then the rendered persona the harness
// reads, whose paths the persona's text gives the model, and the persona
// mount: a failed read of a persona file the model was told about names it.
func TestAProfileTasksToolLinesBoundPathsToTheWorkspaceAndPersona(t *testing.T) {
	w := &profileWorker{pw: ProfileWorkerConfig{Workdir: "/scratch", PersonaDir: "/persona", HarnessPersonaDir: "/var/lib/agent-persona"}, skills: []string{"fleet-audit"}}
	lines := w.toolLines()
	if len(lines.Skills) != 1 || lines.Skills[0] != "fleet-audit" {
		t.Errorf("skills %v, want the worker's", lines.Skills)
	}
	l := newToolLog(withTaskKey(slog.New(slog.NewJSONHandler(&bytes.Buffer{}, nil)), "task-1"), lines)
	for path, want := range map[string]string{
		"/var/lib/agent-persona/skills/fleet-audit/references/findings-document.md": "/var/lib/agent-persona/skills/fleet-audit/references/findings-document.md",
		"/persona/AGENTS.md":     "/persona/AGENTS.md",
		"references/findings.md": "/scratch/references/findings.md",
		"/home/node/.config/x":   toolLineOtherPath,
	} {
		if got := l.boundedPath(path); got != want {
			t.Errorf("path %q is %q, want %q", path, got, want)
		}
	}
}

// The roots bound where a path points, not what its text says: a relative
// path is joined to the workspace whatever it holds. So the path runs
// through the task's scrub first, on its raw text, and one the scrub changes
// is "other": a credential handed to read_file never reaches the line. A
// plain relative path still passes.
func TestAFailedReadFilesPathThatTheScrubChangesIsOther(t *testing.T) {
	const v = "Zq8vR3mT1pXw7LkN2bYd" // a synthetic secret the task has seen
	var seen answerscrub.Seen
	seen.Add(v)
	defer seen.Clear()
	h := newToolLogHarness(t)
	h.log.scrub = func(text string) string { return answerscrub.Scrub(text, &seen) }
	cases := []struct{ path, want string }{
		{"https://alice:" + v + "@example.test/repo.git", "other"},
		{"password=" + v, "other"},
		{"Authorization: Bearer " + v, "other"},
		{"tmp/" + v, "other"},
		{v, "other"},
		{"/w/" + v + ".txt", "other"},
		{"notes/a.txt", "/w/notes/a.txt"},
		{"/opt/data/persona/missing.md", "/opt/data/persona/missing.md"},
	}
	for i, c := range cases {
		input, err := json.Marshal(map[string]string{"path": c.path})
		if err != nil {
			t.Fatal(err)
		}
		id := fmt.Sprintf("r-%d", i)
		h.feed(coreAgentCall(id, "read_file", string(input)))
		h.feed(coreAgentReadAnswer(id, `{"error":"x"}`, "missing"))
	}
	lines := h.lines()
	for i, c := range cases {
		if got := lines[2*i+1]["path"]; got != c.want {
			t.Errorf("path case %d is written as %v, want %q", i, got, c.want)
		}
	}
	if strings.Contains(h.buf.String(), v) {
		t.Fatal("the seen value reached the log")
	}
}

// The task adapter hands its own scrub, seen values included, to the tool
// log, so the bound above runs in a real task and not only in a test.
func TestATaskAdaptersToolLogScrubsWithTheTasksSeenValues(t *testing.T) {
	const v = "Zq8vR3mT1pXw7LkN2bYd"
	a := newTaskAdapter(Config{Logger: slog.New(slog.NewJSONHandler(&bytes.Buffer{}, nil)), TaskID: "task-1",
		ToolLines: &ToolLines{PathRoots: testPathRoots}}, &busConns{})
	if a.tools == nil || a.tools.scrub == nil {
		t.Fatal("the task's tool log has no scrub")
	}
	defer a.clearSeen()
	if got := a.tools.boundedPath("notes/" + v); got != "/w/notes/"+v {
		t.Fatalf("before the value is seen: %q", got)
	}
	a.seen.Add(v)
	if got := a.tools.boundedPath("notes/" + v); got != toolLineOtherPath {
		t.Fatalf("a path holding a seen value is %q, want other", got)
	}
}

// Format characters and line or paragraph separators make a path "other",
// as control characters do: each can hide or split what a reader sees.
func TestAFailedReadFilesPathWithAFormatOrSeparatorRuneIsOther(t *testing.T) {
	h := newToolLogHarness(t)
	for _, p := range []string{"/w/a\u200bb", "/w/a\u202eb", "/w/a\ufeffb", "/w/a\u2028b", "/w/a\u2029b"} {
		if got := h.log.boundedPath(p); got != toolLineOtherPath {
			t.Errorf("path %q is %q, want other", p, got)
		}
	}
}

// Only a read_file call gets the path and class keys. Another tool's event
// carrying a path or a class (a harness, or a process in the worker, can
// say anything) gets neither.
func TestOnlyAReadFileCallGetsThePathAndClassKeys(t *testing.T) {
	h := newToolLogHarness(t)
	at := h.now
	h.log.started(Event{Kind: EventActivity, CallID: "b-1", Tool: "bash", ReadPath: "/w/a", At: at})
	if kept := h.log.open["b-1"]; kept.path != "" {
		t.Errorf("a bash call kept path %q", kept.path)
	}
	h.log.ended(Event{Kind: EventToolResult, CallID: "b-1", Tool: "bash", Failed: true, ErrorClass: "missing", At: at})
	h.log.ended(Event{Kind: EventToolResult, CallID: "b-2", Tool: "bash", Failed: true, ErrorClass: "refused", At: at})
	for _, l := range h.lines() {
		if l["path"] != nil || l["errorClass"] != nil {
			t.Errorf("a bash line carries a read key: %v", l)
		}
	}
}
