package main

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// rawDoorGateway answers each turn frame with raw JSON frames, so a test can
// send the gateway's exact wire shape, fields this console doesn't decode
// included.
func rawDoorGateway(t *testing.T, url string, answer func(in consoleInFrame) []string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	if _, err := nc.Subscribe("chat.console.*.in", func(m *nats.Msg) {
		var in consoleInFrame
		if err := json.Unmarshal(m.Data, &in); err != nil {
			return
		}
		for _, f := range answer(in) {
			_ = nc.Publish(in.ReplySubject, []byte(f))
		}
	}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
}

// doorStep is a step frame for the turn in, as the gateway sends one.
func doorStep(in consoleInFrame, tool, text string, notShown int) consoleOutFrame {
	return consoleOutFrame{MessageID: "s-" + tool, Kind: "step", InReplyTo: in.MessageID, Step: &consoleFrameStep{Kind: "tool", Tool: tool, Text: text}, StepsNotShown: notShown}
}

// stepsOf runs one door turn against answer and returns its reply and the
// step rows it sent.
func stepsOf(t *testing.T, answer func(in consoleInFrame) []consoleOutFrame) (string, []stepEvent, []string) {
	t.Helper()
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), answer)
	d := testDoor(t, s.ClientURL())
	var steps []stepEvent
	var lines []string
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "check pods", "", func(l string) { lines = append(lines, l) }, func(st stepEvent) { steps = append(steps, st) }, nil)
	if err != nil {
		t.Fatalf("turn: %v", err)
	}
	return reply, steps, lines
}

// A step frame in the gateway's wire shape becomes one SSE step: the tool
// is the title, the scrubbed text the detail, and the state is done (no
// callId pairs a start with a finish). The reply that follows still ends the
// turn.
func TestADoorStepFrameIsOneStepEvent(t *testing.T) {
	s := startDoorServer(t)
	rawDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []string {
		return []string{
			`{"messageId":"c-1","text":"⏳ checking"}`,
			fmt.Sprintf(`{"kind":"step","messageId":"s-1","inReplyTo":%q,"step":{"kind":"tool","tool":"kubectl_get","text":"List pods in kube-system","truncated":false,"at":"2026-12-18T10:00:00Z"},"stepsNotShown":0}`, in.MessageID),
			fmt.Sprintf(`{"kind":"result","messageId":"r-1","taskId":"task-1","inReplyTo":%q,"text":"all good"}`, in.MessageID),
		}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	rec := serve(srv.routes(), streamReq(`{"message":"check pods"}`))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	events := readRelay(t, rec.Body.String())
	var names []string
	var step map[string]any
	for _, e := range events {
		names = append(names, e.name)
		if e.name == eventStep {
			step = e.data
		}
	}
	if got := strings.Join(names, ","); got != "status,status,step,reply" {
		t.Fatalf("events = %s", got)
	}
	want := map[string]any{"id": "door#1", "kind": "tool", "title": "kubectl_get", "detail": "List pods in kube-system", "state": "done", "tool": "kubectl_get", "door": true}
	if fmt.Sprint(step) != fmt.Sprint(want) {
		t.Fatalf("step = %v, want %v", step, want)
	}
	if last := events[len(events)-1]; last.data["reply"] != "all good" {
		t.Fatalf("reply = %+v", last)
	}
}

// A step naming another turn's frame, or none, is not this turn's: the
// gateway names the turn's frame on every step frame. Its detail is cut to a
// status line's length.
func TestADoorStepForAnotherTurnIsDropped(t *testing.T) {
	long := strings.Repeat("x", statusLineRunes+40)
	_, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		other := doorStep(in, "not_yours", "another turn's step", 0)
		other.InReplyTo = "someone-elses-frame"
		unnamed := doorStep(in, "unnamed", "a step naming no frame", 0)
		unnamed.InReplyTo = ""
		return []consoleOutFrame{
			other,
			unnamed,
			doorStep(in, "kubectl_logs", long, 0),
			{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"},
		}
	})
	if len(steps) != 1 || steps[0].Tool != "kubectl_logs" || steps[0].ID != "door#1" {
		t.Fatalf("steps = %+v", steps)
	}
	if steps[0].Detail != clip(long, statusLineRunes) || !strings.HasSuffix(steps[0].Detail, ellipsis) {
		t.Fatalf("detail = %q, want it cut to %d runes", steps[0].Detail, statusLineRunes)
	}
}

// A step never ends the turn and is never its answer: after steps, the
// result is the reply, and a text-less turn end answers with the last status
// line, not a step's text.
func TestDoorStepsNeverEndTheTurn(t *testing.T) {
	reply, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			doorStep(in, "a", "first", 0),
			doorStep(in, "b", "second", 0),
			{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "the answer"},
		}
	})
	if reply != "the answer" || len(steps) != 2 {
		t.Fatalf("reply = %q, steps = %+v", reply, steps)
	}
	reply, _, lines := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			{MessageID: "c-1", Text: "🤷 nothing is running"},
			doorStep(in, "a", "a step's text", 0),
			{MessageID: "x-1", Kind: "notice", InReplyTo: in.MessageID},
		}
	})
	if reply != "🤷 nothing is running" || strings.Join(lines, "|") != "🤷 nothing is running" {
		t.Fatalf("reply = %q, lines = %q; a step's text is neither", reply, lines)
	}
}

// The console caps a turn's step rows at maxStepsPerTurn whatever the
// gateway sends: later frames are dropped, and one note row counts them.
func TestDoorStepsOverTheCapAreDroppedAndCounted(t *testing.T) {
	const extra = 5
	reply, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		var out []consoleOutFrame
		for i := range maxStepsPerTurn + extra {
			out = append(out, doorStep(in, fmt.Sprintf("tool_%d", i), "step", 0))
		}
		return append(out, consoleOutFrame{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"})
	})
	if reply != "done" {
		t.Fatalf("reply = %q", reply)
	}
	var rows, notes []stepEvent
	for _, st := range steps {
		if st.Kind == stepKindNote {
			notes = append(notes, st)
		} else {
			rows = append(rows, st)
		}
	}
	if len(rows) != maxStepsPerTurn || rows[len(rows)-1].ID != fmt.Sprintf("door#%d", maxStepsPerTurn) {
		t.Fatalf("%d rows (%+v), want %d", len(rows), rows, maxStepsPerTurn)
	}
	if len(notes) == 0 || len(notes) > 2 {
		t.Fatalf("%d note updates over the cap, want the first drop and the final count", len(notes))
	}
	if last := notes[len(notes)-1]; last.ID != doorStepNoteID || last.Title != "5 more steps not shown" {
		t.Fatalf("final note = %+v", last)
	}
}

// The gateway's count of steps it coalesced away is carried to the page: one
// note row, updated in place, with the running total. A frame with no step,
// such as an over-cap marker, adds only its count.
func TestDoorStepsNotShownIsCarried(t *testing.T) {
	_, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			doorStep(in, "a", "first", 0),
			doorStep(in, "b", "after a burst", 3),
			{MessageID: "m-1", Kind: "step", InReplyTo: in.MessageID, StepsNotShown: 1},
			doorStep(in, "c", "", 0),
			{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"},
		}
	})
	var got []string
	for _, st := range steps {
		got = append(got, st.ID+"="+st.Title)
	}
	// The count-only frame changes the count after the note for row b went
	// out, so its update waits for the next row's note or the turn's end.
	want := "door#1=a|door#2=b|" + doorStepNoteID + "=3 more steps not shown|door#3=c|" + doorStepNoteID + "=4 more steps not shown"
	if strings.Join(got, "|") != want {
		t.Fatalf("steps = %q\nwant %q", strings.Join(got, "|"), want)
	}
	one := doorSteps{}
	one.notShown = 1
	if title := one.noteTitle(); title != "1 more step not shown" {
		t.Fatalf("one step: %q", title)
	}
}

// A frame of a kind this console doesn't know is ignored: no status line, no
// step, and the turn keeps waiting for its answer.
func TestADoorFrameOfAnUnknownKindIsIgnored(t *testing.T) {
	reply, steps, lines := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			{MessageID: "u-1", Kind: "thinking", InReplyTo: in.MessageID, Text: "hmm"},
			{MessageID: "u-2", Kind: "wobble", InReplyTo: in.MessageID, Text: "?", Step: &consoleFrameStep{Kind: "tool", Tool: "x", Text: "y"}},
			{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"},
		}
	})
	if reply != "done" || len(steps) != 0 || len(lines) != 0 {
		t.Fatalf("reply = %q, steps = %+v, lines = %q", reply, steps, lines)
	}
}

// pageStepsHarness is the page's live turn render with the DOM stubbed:
// one pending row "p" for turn "s1", and the console door on.
func pageStepsHarness(t *testing.T) string {
	t.Helper()
	return `const inflight = {}; let door = true; const gatewayDoor = () => door;
const nowSeconds = () => 100; const renderMarkdown = (s) => s; const skillPillHtml = () => "";
const el = () => ({ hidden: true, innerHTML: "", innerText: "", offsetWidth: 0, classList: { add() {}, remove() {} } });
const p = { id: "s1", line: el(), stepsEl: el(), logEl: el(), streamEl: el(), lastStatus: "", lastStepsSig: "", lastLogSig: "", lastDelta: "" };
const pending = { centre: p, side: null }; const noteSkills = () => {}; const refreshSkillsBars = () => {};
` + pageJS(t, "escapeHtml", "renderStepsHtml", "formatStatusWithTimer", "statusChanged", "addStep")
}

// Under the console door the page shows a turn's steps again, beside its
// progress log, and a step's text is never markup.
func TestPageDoorTurnShowsItsSteps(t *testing.T) {
	script := pageStepsHarness(t) + `
inflight.s1 = { status: "working", startedAt: 90, lastEventAt: 99, deltaText: "", log: ["⏳ checking"], steps: [] };
addStep("s1", { id: "door#1", kind: "tool", title: "kubectl_get", detail: "<img src=x onerror=alert(1)>", state: "done", door: true });
addStep("s1", { id: "door#2", kind: "tool", title: "<img src=y onerror=alert(2)>", state: "done", door: true });
console.log(JSON.stringify([p.stepsEl.hidden, p.logEl.hidden, p.stepsEl.innerHTML.includes("kubectl_get"),
  p.stepsEl.innerHTML.includes("<img"), p.stepsEl.innerHTML.includes("&lt;img src=x"), p.stepsEl.innerHTML.includes("&lt;img src=y")]));`
	if got, want := runPageJS(t, script), "[false,false,true,false,true,true]"; got != want {
		t.Fatalf("[steps hidden, log hidden, tool shown, raw markup, detail escaped, tool escaped] = %s, want %s", got, want)
	}
	// With the console door on, a turn on an agent session still runs on the
	// agent API door: its Hermes step rows stay hidden, as before #9350.
	script = pageStepsHarness(t) + `
inflight.s1 = { status: "working", startedAt: 90, lastEventAt: 99, deltaText: "", log: ["Running kubectl_get"], steps: [] };
addStep("s1", { id: "kubectl_get#1", kind: "tool", title: "Running kubectl_get", state: "running", tool: "kubectl_get" });
// A Hermes tool named "door" numbers its rows door#1 too.
addStep("s1", { id: "door#1", kind: "tool", title: "Running door", state: "running", tool: "door" });
console.log(JSON.stringify([p.stepsEl.hidden, p.stepsEl.innerHTML.includes("kubectl_get")]));`
	if got, want := runPageJS(t, script), "[true,false]"; got != want {
		t.Fatalf("agent session under the door: [steps hidden, rows rendered] = %s, want %s", got, want)
	}
	// Off the door, the steps show as before and there is no log.
	script = pageStepsHarness(t) + `door = false;
inflight.s1 = { status: "working", startedAt: 90, lastEventAt: 99, deltaText: "", log: ["x"],
  steps: [{ id: "kubectl_get#1", kind: "tool", title: "Running kubectl_get", state: "running" }] };
statusChanged("s1");
console.log(JSON.stringify([p.stepsEl.hidden, p.logEl.hidden]));`
	if got, want := runPageJS(t, script), "[false,true]"; got != want {
		t.Fatalf("off the door: [steps hidden, log hidden] = %s, want %s", got, want)
	}
	// The steps sit above the progress log in the working row.
	if snip := pageSnippet(t, "bubble.appendChild(stepsEl);", "bubble.appendChild(logEl);"); strings.Count(snip, "appendChild") != 2 {
		t.Fatalf("the steps block is not just above the log: %q", snip)
	}
}

// The note counting the steps not shown is the last row, carries no done
// mark, and is not counted as a step in the turn's summary.
func TestPageDoorStepNoteIsLastAndNotAStep(t *testing.T) {
	script := `const skillPillHtml = () => "";
` + pageJS(t, "escapeHtml", "renderStepsHtml", "renderStepsSummaryHtml") + `
const steps = [
  { id: "door#1", kind: "tool", title: "a", state: "done" },
  { id: "door#more", kind: "note", title: "3 more steps not shown", state: "done" },
  { id: "door#2", kind: "tool", title: "b", state: "done" },
];
const html = renderStepsHtml(steps);
console.log(JSON.stringify([html.indexOf("3 more") > html.indexOf(">b<"), /step-row[^>]*step-note/.test(html),
  (html.match(/✓/g) || []).length, renderStepsSummaryHtml({ steps, elapsed: 4 }).includes("2 steps")]));`
	if got, want := runPageJS(t, script), "[true,true,2,true]"; got != want {
		t.Fatalf("[note last, note styled, done marks, summary counts steps] = %s, want %s", got, want)
	}
	// A note's text is escaped too, and a turn with only a note has no
	// "Worked for" summary.
	script = `const skillPillHtml = () => "";
` + pageJS(t, "escapeHtml", "renderStepsHtml", "renderStepsSummaryHtml") + `
const only = [{ id: "door#more", kind: "note", title: "<b>3</b> more steps not shown" }];
console.log(JSON.stringify([renderStepsHtml(only).includes("&lt;b&gt;3"), renderStepsSummaryHtml({ steps: only, elapsed: 4 })]));`
	if got, want := runPageJS(t, script), `[true,""]`; got != want {
		t.Fatalf("[note escaped, note-only summary] = %s, want %s", got, want)
	}
}

// stepsOfRaw runs one door turn against raw wire frames, bounded by timeout.
func stepsOfRaw(t *testing.T, timeout time.Duration, answer func(in consoleInFrame) []string) (string, error, []stepEvent, []string) {
	t.Helper()
	s := startDoorServer(t)
	rawDoorGateway(t, s.ClientURL(), answer)
	d := testDoor(t, s.ClientURL())
	var steps []stepEvent
	var lines []string
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	reply, err := d.turn(ctx, "0123456789abcdef0123456789abcdef", "check pods", "", func(l string) { lines = append(lines, l) }, func(st stepEvent) { steps = append(steps, st) }, nil)
	return reply, err, steps, lines
}

// A mistyped step field drops only the step: the frame's other fields still
// count, so a result carrying one still ends the turn, and a step frame with
// a bad count still shows its step.
func TestADoorFrameWithAMistypedStepFieldKeepsTheRest(t *testing.T) {
	reply, err, steps, _ := stepsOfRaw(t, 3*time.Second, func(in consoleInFrame) []string {
		return []string{
			fmt.Sprintf(`{"kind":"step","inReplyTo":%q,"step":{"kind":"tool","tool":"a","text":"t"},"stepsNotShown":2.5}`, in.MessageID),
			fmt.Sprintf(`{"kind":"step","inReplyTo":%q,"step":"oops","stepsNotShown":99999999999999999999999}`, in.MessageID),
			fmt.Sprintf(`{"kind":"result","inReplyTo":%q,"text":"the answer","step":"oops","stepsNotShown":"many"}`, in.MessageID),
		}
	})
	if err != nil || reply != "the answer" {
		t.Fatalf("turn = %q, %v; a bad step field dropped the result", reply, err)
	}
	if len(steps) != 1 || steps[0].Tool != "a" {
		t.Fatalf("steps = %+v", steps)
	}
	for _, raw := range []string{`{"kind":"notice","inReplyTo":"x","text":"n","step":[1]}`, `{"kind":"refused","inReplyTo":"x","text":"r","stepsNotShown":{}}`} {
		var f consoleOutFrame
		if err := json.Unmarshal([]byte(raw), &f); err != nil || f.Text == "" || f.Step != nil || f.StepsNotShown != 0 {
			t.Fatalf("%s: frame %+v, err %v", raw, f, err)
		}
	}
}

// The count of steps not shown can't overflow: each frame's count is capped
// and the total saturates.
func TestDoorStepsNotShownSaturates(t *testing.T) {
	_, err, steps, _ := stepsOfRaw(t, 3*time.Second, func(in consoleInFrame) []string {
		return []string{
			fmt.Sprintf(`{"kind":"step","inReplyTo":%q,"stepsNotShown":%d}`, in.MessageID, int64(math.MaxInt64)),
			fmt.Sprintf(`{"kind":"step","inReplyTo":%q,"stepsNotShown":%d}`, in.MessageID, int64(math.MaxInt64)),
			fmt.Sprintf(`{"kind":"result","inReplyTo":%q,"text":"ok"}`, in.MessageID),
		}
	})
	if err != nil || len(steps) == 0 {
		t.Fatalf("err = %v, steps = %+v", err, steps)
	}
	want := fmt.Sprintf(doorStepNoteMany, 2*doorStepsNotShownFrameMax)
	if last := steps[len(steps)-1]; last.Title != want {
		t.Fatalf("note = %q, want %q", last.Title, want)
	}
	s := doorSteps{notShown: doorStepsNotShownMax - 1}
	s.take(consoleOutFrame{StepsNotShown: doorStepsNotShownFrameMax})
	if s.notShown != doorStepsNotShownMax {
		t.Fatalf("total = %d, want it saturated at %d", s.notShown, doorStepsNotShownMax)
	}
}

// Count-only frames can't flood the page: the note is sent at most once per
// shown row, plus the turn's final count.
func TestDoorStepNotesAreBoundedUnderTheCap(t *testing.T) {
	const markers = 2000
	_, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		out := []consoleOutFrame{doorStep(in, "a", "first", 0)}
		for range markers {
			out = append(out, consoleOutFrame{MessageID: "m", Kind: "step", InReplyTo: in.MessageID, StepsNotShown: 1})
		}
		return append(out, consoleOutFrame{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"})
	})
	var notes []stepEvent
	for _, st := range steps {
		if st.Kind == stepKindNote {
			notes = append(notes, st)
		}
	}
	if len(notes) > 2 || len(notes) == 0 || notes[len(notes)-1].Title != fmt.Sprintf(doorStepNoteMany, markers) {
		t.Fatalf("%d note events, last %+v; want at most 2 ending at %d", len(notes), notes[len(notes)-1], markers)
	}
}

// A negative count is ignored, a step of another kind is never a row, and a
// tool name is cut to a status fragment.
func TestDoorStepFieldsAreBounded(t *testing.T) {
	longTool := strings.Repeat("t", statusFragmentRunes+30)
	_, steps, _ := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		thinking := doorStep(in, "x", "a private thought", 0)
		thinking.Step.Kind = "thinking"
		return []consoleOutFrame{
			doorStep(in, "a", "t", -5),
			thinking,
			doorStep(in, longTool, "t", 0),
			{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"},
		}
	})
	var got []string
	for _, st := range steps {
		got = append(got, st.ID+"="+st.Tool)
	}
	if want := "door#1=a|door#2=" + clip(longTool, statusFragmentRunes); strings.Join(got, "|") != want {
		t.Fatalf("steps = %q, want %q", strings.Join(got, "|"), want)
	}
	if !strings.HasSuffix(steps[1].Title, ellipsis) {
		t.Fatalf("title = %q, want it cut", steps[1].Title)
	}
}

// A step frame's own text is never a status line.
func TestADoorStepFramesTextIsNotAStatusLine(t *testing.T) {
	_, steps, lines := stepsOf(t, func(in consoleInFrame) []consoleOutFrame {
		st := doorStep(in, "a", "t", 0)
		st.Text = "a step frame's text"
		return []consoleOutFrame{st, {MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "done"}}
	})
	if len(steps) != 1 || len(lines) != 0 {
		t.Fatalf("steps = %+v, lines = %q", steps, lines)
	}
}

// The non-streamed door turn has no page to send steps to: step frames are
// read and dropped, and its reply comes back.
func TestAPlainDoorTurnWithStepsAnswers(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		var out []consoleOutFrame
		for i := range maxStepsPerTurn + 2 {
			out = append(out, doorStep(in, fmt.Sprintf("t%d", i), "x", 1))
		}
		return append(out, consoleOutFrame{MessageID: "r-1", Kind: "result", InReplyTo: in.MessageID, Text: "all good"})
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	if got := decode[chatResponse](t, serve(srv.routes(), chatReq(`{"message":"check pods"}`))); got.Reply != "all good" {
		t.Fatalf("reply = %+v", got)
	}
}
