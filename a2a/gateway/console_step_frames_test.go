package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// fakeStepClock drives a consoleStepPacer's clock and timers by hand, so the
// coalescing tests don't sleep.
type fakeStepClock struct {
	mu     sync.Mutex
	now    time.Time
	timers []*fakeStepTimer
	// fireOnStop makes Stop lose the race with a timer already falling due,
	// as a real one can: the timer's func starts on its own goroutine and
	// Stop reports false.
	fireOnStop bool
}

type fakeStepTimer struct {
	clock          *fakeStepClock
	at             time.Time
	f              func()
	fired, stopped bool
}

func newFakeStepClock() *fakeStepClock {
	return &fakeStepClock{now: time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)}
}

func (c *fakeStepClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *fakeStepClock) after(d time.Duration, f func()) stepTimer {
	c.mu.Lock()
	defer c.mu.Unlock()
	t := &fakeStepTimer{clock: c, at: c.now.Add(d), f: f}
	c.timers = append(c.timers, t)
	return t
}

func (t *fakeStepTimer) Stop() bool {
	t.clock.mu.Lock()
	defer t.clock.mu.Unlock()
	if t.fired || t.stopped {
		return false
	}
	if t.clock.fireOnStop {
		t.fired = true
		go t.f()
		return false
	}
	t.stopped = true
	return true
}

// advance moves the clock on by d, firing each timer that falls due on the
// caller's goroutine with the clock at its due time, as a real timer would.
func (c *fakeStepClock) advance(d time.Duration) {
	c.mu.Lock()
	target := c.now.Add(d)
	c.mu.Unlock()
	for {
		c.mu.Lock()
		var next *fakeStepTimer
		for _, t := range c.timers {
			if !t.fired && !t.stopped && !t.at.After(target) && (next == nil || t.at.Before(next.at)) {
				next = t
			}
		}
		if next == nil {
			c.now = target
			c.mu.Unlock()
			return
		}
		next.fired = true
		if next.at.After(c.now) {
			c.now = next.at
		}
		c.mu.Unlock()
		next.f()
	}
}

// sentStep is one frame a pacer emitted.
type sentStep struct {
	step     *lib.ConsoleStep
	notShown int
}

type stepSink struct {
	mu   sync.Mutex
	sent []sentStep
}

func (s *stepSink) emit(step *lib.ConsoleStep, notShown int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.sent = append(s.sent, sentStep{step, notShown})
}

func (s *stepSink) got() []sentStep {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]sentStep(nil), s.sent...)
}

func fakePacer(clock *fakeStepClock, sink *stepSink) *consoleStepPacer {
	p := newConsoleStepPacer(consoleStepFrameInterval, consoleStepFramesPerTurnMax, sink.emit)
	p.now, p.after = clock.Now, clock.after
	return p
}

func toolStep(i int) lib.ConsoleStep {
	return lib.ConsoleStep{Kind: lib.ConsoleStepTool, Tool: "terminal", Text: "step " + string(rune('a'+i%26))}
}

// tally is how many frames carried a step, and the stepsNotShown the frames
// carried, summed.
func tally(sent []sentStep) (shown, notShown int) {
	for _, s := range sent {
		if s.step != nil {
			shown++
		}
		notShown += s.notShown
	}
	return shown, notShown
}

// The constants are the plan's (#9350 addendum): 50 frames a turn, one per
// 250 ms.
func TestConsoleStepFrameBoundsAreThePlans(t *testing.T) {
	if consoleStepFramesPerTurnMax != 50 || consoleStepFrameInterval != 250*time.Millisecond {
		t.Fatalf("bounds = %d frames, %v; want 50, 250ms", consoleStepFramesPerTurnMax, consoleStepFrameInterval)
	}
}

// Coalescing never hides a count: in a burst, every step is either shown or
// counted on a frame's stepsNotShown, and the frame that goes out at the
// window's end is the latest step.
func TestABurstOfStepsIsShownOrCountedEveryOne(t *testing.T) {
	clock, sink := newFakeStepClock(), &stepSink{}
	p := fakePacer(clock, sink)
	const burst = 30
	received := 0
	for round := 0; round < 3; round++ {
		for i := 0; i < burst; i++ {
			p.add(toolStep(i))
			received++
			clock.advance(consoleStepFrameInterval / 100)
		}
		clock.advance(2 * consoleStepFrameInterval)
	}
	p.close(true)
	sent := sink.got()
	shown, notShown := tally(sent)
	if shown+notShown != received {
		t.Fatalf("shown %d + stepsNotShown %d = %d, want the %d received; frames %+v", shown, notShown, shown+notShown, received, sent)
	}
	if shown >= received || shown < 3 {
		t.Fatalf("shown %d of %d: the burst was not coalesced", shown, received)
	}
	// Frames are at least an interval apart: a burst of 30 inside 0.3 of a
	// window shows its first step and then its latest.
	if len(sent) != 6 {
		t.Fatalf("frames = %d, want two per burst (the first, then the latest at the window's end): %+v", len(sent), sent)
	}
	last := toolStep(burst - 1)
	if sent[1].step == nil || *sent[1].step != last || sent[1].notShown != burst-2 {
		t.Fatalf("the window's frame = %+v, want the burst's latest step with %d not shown", sent[1], burst-2)
	}
}

// Past the cap one count-only marker goes out, with no step and the steps
// skipped since the last frame. Nothing follows it until the turn's end,
// where one last count-only marker carries the steps since, so every step is
// still shown or counted.
func TestPastTheCapAMarkerCountsWhatWasSkippedAndTheEndCountsTheRest(t *testing.T) {
	clock, sink := newFakeStepClock(), &stepSink{}
	p := fakePacer(clock, sink)
	// The first window: one shown at once, one replaced (not shown), the
	// latest shown at the window's end.
	p.add(toolStep(0))
	p.add(toolStep(1))
	p.add(toolStep(2))
	clock.advance(consoleStepFrameInterval)
	received := 3
	// One a window up to the cap.
	for shown, _ := tally(sink.got()); shown < consoleStepFramesPerTurnMax; shown, _ = tally(sink.got()) {
		clock.advance(consoleStepFrameInterval)
		p.add(toolStep(received))
		received++
	}
	// Four past it inside one window: the marker goes out at its end.
	for i := 0; i < 4; i++ {
		p.add(toolStep(i))
		received++
	}
	clock.advance(consoleStepFrameInterval)
	// Nothing after the marker until the close.
	for i := 0; i < 3; i++ {
		p.add(toolStep(i))
		received++
		clock.advance(consoleStepFrameInterval)
	}
	sent := sink.got()
	if len(sent) != consoleStepFramesPerTurnMax+1 {
		t.Fatalf("frames = %d before the close, want %d and one marker", len(sent), consoleStepFramesPerTurnMax+1)
	}
	if shown, _ := tally(sent); shown != consoleStepFramesPerTurnMax {
		t.Fatalf("shown %d, want the cap, %d", shown, consoleStepFramesPerTurnMax)
	}
	if marker := sent[len(sent)-1]; marker.step != nil || marker.notShown != 4 {
		t.Fatalf("marker = %+v, want no step and the 4 skipped since the last frame", marker)
	}
	p.close(true)
	sent = sink.got()
	if len(sent) != consoleStepFramesPerTurnMax+2 {
		t.Fatalf("frames = %d after the close, want one more marker", len(sent))
	}
	if last := sent[len(sent)-1]; last.step != nil || last.notShown != 3 {
		t.Fatalf("the close's marker = %+v, want no step and the 3 since the marker", last)
	}
	if shown, notShown := tally(sent); shown+notShown != received {
		t.Fatalf("shown %d + stepsNotShown %d != %d received", shown, notShown, received)
	}
}

// A step still pending when the turn ends goes out before the turn's end,
// with its count; after the close nothing more is sent, and the window's
// timer is stopped.
func TestAPendingStepIsFlushedBeforeTheTurnEnds(t *testing.T) {
	clock, sink := newFakeStepClock(), &stepSink{}
	p := fakePacer(clock, sink)
	p.add(toolStep(0))
	p.add(toolStep(1))
	p.add(toolStep(2))
	p.close(true)
	sent := sink.got()
	if len(sent) != 2 || sent[1].step == nil || *sent[1].step != toolStep(2) || sent[1].notShown != 1 {
		t.Fatalf("frames = %+v, want the first step, then the pending latest with 1 not shown", sent)
	}
	p.add(toolStep(3))
	clock.advance(consoleStepFrameInterval * 2)
	if got := sink.got(); len(got) != 2 {
		t.Fatalf("a closed pacer sent %+v", got[2:])
	}
	for _, tm := range clock.timers {
		if tm.fired {
			t.Fatal("the window's timer fired after the close")
		}
	}
}

// A close that drops (a canceled task) sends nothing it held.
func TestADroppingCloseSendsNothingPending(t *testing.T) {
	clock, sink := newFakeStepClock(), &stepSink{}
	p := fakePacer(clock, sink)
	p.add(toolStep(0))
	p.add(toolStep(1))
	p.close(false)
	clock.advance(consoleStepFrameInterval * 2)
	if got := sink.got(); len(got) != 1 {
		t.Fatalf("frames = %+v, want the first step alone", got)
	}
}

// On the real clock, a pending step goes out at the window's end from the
// timer's goroutine, and close waits for that goroutine: nothing is sent
// after close returns. Run under -race.
func TestThePacersTimerSendsAndCloseOutlivesIt(t *testing.T) {
	sink := &stepSink{}
	p := newConsoleStepPacer(5*time.Millisecond, consoleStepFramesPerTurnMax, sink.emit)
	p.add(toolStep(0))
	p.add(toolStep(1))
	waitFor(t, "the window's frame", func() bool { return len(sink.got()) == 2 })
	for i := 0; i < 20; i++ {
		p.add(toolStep(i))
		time.Sleep(time.Millisecond)
	}
	p.close(true)
	n := len(sink.got())
	time.Sleep(20 * time.Millisecond)
	if got := sink.got(); len(got) != n {
		t.Fatalf("frames after close: %+v", got[n:])
	}
	shown, notShown := tally(sink.got())
	if shown+notShown != 22 {
		t.Fatalf("shown %d + not shown %d, want 22", shown, notShown)
	}
}

// hermesActivityEntry is an entry with every field hermes-bridge's
// ActivityEntry carries set, so a field that leaked into a frame would show.
func hermesActivityEntry(t *testing.T, title string) lib.Part {
	t.Helper()
	data, err := json.Marshal(map[string]any{
		"tool": "terminal", "input": map[string]string{"command": "kubectl get pods --token=hunter2"},
		"callId": "call-123", "status": "error", "errorType": "tool_error", "errorMessage": "boom: hunter2",
		"resultPreview": "pod-a Running hunter2", "sessionId": "sess-1", "worker": "w-1", "title": title,
		"cardId": "card-9", "durationMs": 42, "at": "2026-12-18T09:00:00Z", "dropped": 3,
	})
	if err != nil {
		t.Fatal(err)
	}
	return lib.Part{Kind: "data", Data: data}
}

// stepFrameOnWire publishes step through the console adapter and returns the
// frame as .out carried it, decoded generically.
func stepFrameOnWire(t *testing.T, step lib.ConsoleStep) (raw []byte, frame map[string]any, stepObj map[string]any) {
	t.Helper()
	r := startConsoleRig(t)
	sub, err := r.browser.SubscribeSync("chat.console.tab-s.out")
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	if err := r.adapter.PostStep("console:tab-s", ConsoleStepOut{TaskID: "task-1", InReplyTo: "m1", Step: &step}); err != nil {
		t.Fatal(err)
	}
	m, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(m.Data, &frame); err != nil {
		t.Fatal(err)
	}
	stepObj, _ = frame["step"].(map[string]any)
	return m.Data, frame, stepObj
}

// A tool step on the wire is {kind:"tool", tool, text} and nothing else of
// the activity entry: no input, result preview, error, call id or any other
// field hermes-bridge's ActivityEntry carries. The frame is a step frame,
// with no text, and never a report or cards-pending frame.
func TestAStepFrameCarriesOnlyTheToolAndItsTitle(t *testing.T) {
	step, ok := consoleStepOf(lib.ArtifactActivity, hermesActivityEntry(t, "kubectl get pods"))
	if !ok {
		t.Fatal("the activity entry made no step")
	}
	raw, frame, got := stepFrameOnWire(t, step)
	want := map[string]any{"kind": "tool", "tool": "terminal", "text": "kubectl get pods"}
	if len(got) != len(want) {
		t.Fatalf("step = %v, want exactly %v", got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Fatalf("step[%s] = %v, want %v (frame %s)", k, got[k], v, raw)
		}
	}
	for _, leaked := range []string{"input", "callId", "status", "errorType", "errorMessage", "resultPreview", "sessionId", "worker", "title", "cardId", "durationMs", "at", "dropped", "hunter2", "call-123"} {
		if strings.Contains(string(raw), leaked) {
			t.Errorf("the frame carries %q: %s", leaked, raw)
		}
	}
	if frame["kind"] != "step" || frame["text"] != "" || frame["inReplyTo"] != "m1" || frame["taskId"] != "task-1" {
		t.Fatalf("frame = %s, want a step frame with no text answering m1", raw)
	}
	for _, field := range []string{"report", "cardsPending", "state", "edit", "stepsNotShown"} {
		if _, ok := frame[field]; ok {
			t.Errorf("a step frame carries %q: %s", field, raw)
		}
	}
}

// A secret-shaped title is scrubbed on its way into the frame, and one past
// 4 KiB is cut with the note.
func TestAStepFramesTitleIsScrubbedAndCut(t *testing.T) {
	const token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"
	step, ok := consoleStepOf(lib.ArtifactActivity, hermesActivityEntry(t, "curl -H 'Authorization: token "+token+"'"))
	if !ok {
		t.Fatal("no step")
	}
	raw, _, got := stepFrameOnWire(t, step)
	if strings.Contains(string(raw), token) || !strings.Contains(got["text"].(string), "[redacted]") {
		t.Fatalf("the title was not scrubbed: %s", raw)
	}

	// The tool name is scrubbed the same way.
	data, err := json.Marshal(map[string]string{"tool": token, "title": "x"})
	if err != nil {
		t.Fatal(err)
	}
	step, ok = consoleStepOf(lib.ArtifactActivity, lib.Part{Kind: "data", Data: data})
	if !ok {
		t.Fatal("no step")
	}
	raw, _, got = stepFrameOnWire(t, step)
	if strings.Contains(string(raw), token) || !strings.Contains(got["tool"].(string), "[redacted]") {
		t.Fatalf("the tool name was not scrubbed: %s", raw)
	}

	long := strings.Repeat("x", lib.ConsoleReadRunStepTextMax+1)
	step, ok = consoleStepOf(lib.ArtifactActivity, hermesActivityEntry(t, long))
	if !ok {
		t.Fatal("no step")
	}
	_, _, got = stepFrameOnWire(t, step)
	text, _ := got["text"].(string)
	if len(text) > lib.ConsoleReadRunStepTextMax || !strings.HasSuffix(text, consoleRunTruncatedNote) || got["truncated"] != true {
		t.Fatalf("a %d-byte title came out %d bytes, truncated=%v", len(long), len(text), got["truncated"])
	}
}

// The over-cap marker on the wire is a step frame with no step and the
// count, on .out and the turn's reply subject alike.
func TestTheMarkerFrameGoesOutLikeEveryOtherFrame(t *testing.T) {
	r := startConsoleRig(t)
	out, err := r.browser.SubscribeSync("chat.console.tab-m.out")
	if err != nil {
		t.Fatal(err)
	}
	reply, err := r.browser.SubscribeSync(lib.ConsoleTurnReplySubject(crReplyToken))
	if err != nil {
		t.Fatal(err)
	}
	_ = r.browser.Flush()
	r.adapter.AcceptReply("console:tab-m", lib.ConsoleTurnReplySubject(crReplyToken))
	if err := r.adapter.PostStep("console:tab-m", ConsoleStepOut{TaskID: "task-1", InReplyTo: "m1", NotShown: 12}); err != nil {
		t.Fatal(err)
	}
	for _, s := range []*nats.Subscription{out, reply} {
		m, err := s.NextMsg(5 * time.Second)
		if err != nil {
			t.Fatal(err)
		}
		var f ConsoleOutFrame
		if err := json.Unmarshal(m.Data, &f); err != nil {
			t.Fatal(err)
		}
		if f.Kind != consoleFrameKindStep || f.Step != nil || f.StepsNotShown != 12 || f.Text != "" {
			t.Fatalf("marker = %s", m.Data)
		}
	}
}

// startStepRig is a rig whose gateway paces step frames at interval and
// whose fake adapter takes terminal frames.
func startStepRig(t *testing.T, interval time.Duration) *rig {
	t.Helper()
	r := startRigOn(t, startServer(t).ClientURL(), nil, nil, func(g *Gateway) { g.consoleStepInterval = interval })
	r.adapter.setTakesTerminals()
	r.adapter.roster = []string{consoleAuthor}
	return r
}

func activityArtifact(t *testing.T, tool, title string) lib.Artifact {
	t.Helper()
	data, err := json.Marshal(map[string]string{"tool": tool, "title": title, "callId": "call-1"})
	if err != nil {
		t.Fatal(err)
	}
	return lib.Artifact{Name: lib.ArtifactActivity, Parts: []lib.Part{{Kind: "data", Data: data}}}
}

// A console turn's own task's tool steps become step frames naming the turn
// and the task, and never a post. A step-only turn (no result) still ends on
// its terminal frame, after every step: the window here is an hour, so the
// steps held in it go out only because the turn's end flushes them first.
func TestAConsoleTurnsToolStepsBecomeStepFramesBeforeItsEnd(t *testing.T) {
	r := startStepRig(t, time.Hour)
	conv := "console:tab-steps"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "how is the fleet"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	for _, title := range []string{"kubectl get pods", "kubectl describe pod a", "kubectl logs a"} {
		if err := exec.PublishArtifact(ctx, activityArtifact(t, "terminal", title)); err != nil {
			t.Fatal(err)
		}
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the terminal frame", func() bool { return len(r.adapter.terminalPosts()) == 1 })
	steps := r.adapter.stepPosts()
	if len(steps) == 0 {
		t.Fatal("no step frames")
	}
	shown, notShown := 0, 0
	for _, s := range steps {
		if s.Conversation != conv || s.InReplyTo != "m1" || s.TaskID != origin.TaskID {
			t.Fatalf("step frame %+v does not name the turn and its task", s)
		}
		if s.TerminalsBefore != 0 {
			t.Fatalf("a step frame went out after the turn's end: %+v", s)
		}
		if s.Step != nil {
			shown++
			if s.Step.Kind != lib.ConsoleStepTool || s.Step.Tool != "terminal" {
				t.Fatalf("step = %+v", s.Step)
			}
		}
		notShown += s.NotShown
	}
	if shown+notShown != 3 {
		t.Fatalf("shown %d + not shown %d, want the 3 steps", shown, notShown)
	}
	if len(steps) != 2 || steps[0].Step == nil || steps[0].Step.Text != "kubectl get pods" {
		t.Fatalf("step frames = %+v, want the first step at once and the latest flushed at the end", steps)
	}
	if last := steps[1]; last.Step == nil || last.Step.Text != "kubectl logs a" || last.NotShown != 1 {
		t.Fatalf("the last step frame = %+v, want the last step with the one it replaced counted", last)
	}
	end := r.adapter.terminalPosts()[0]
	if end.TaskID != origin.TaskID || end.InReplyTo != "m1" || end.State != lib.StateCompleted || end.CardsPending {
		t.Fatalf("terminal = %+v, want the turn's end", end)
	}
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, "kubectl") {
			t.Fatalf("a step was posted as a notice: %q", p)
		}
	}
	time.Sleep(30 * time.Millisecond)
	if got := r.adapter.stepPosts(); len(got) != len(steps) {
		t.Fatalf("step frames after the turn's end: %+v", got[len(steps):])
	}
}

// A conversation that isn't a console's publishes no step frame.
func TestANonConsoleTurnPublishesNoStepFrames(t *testing.T) {
	r := startStepRig(t, 5*time.Millisecond)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/steps", Kind: "group", AuthorID: "1001", MessageID: "d-1", Text: "how is the fleet"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishArtifact(context.Background(), activityArtifact(t, "terminal", "kubectl get pods")); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "fine")
	// The answer comes after the step on the stream, so once it is posted
	// the step has been relayed.
	waitFor(t, "the answer", func() bool {
		return slices.ContainsFunc(append(r.adapter.postTexts(), r.adapter.editTexts()...), func(p string) bool { return strings.Contains(p, "fine") })
	})
	time.Sleep(30 * time.Millisecond)
	if got := r.adapter.stepPosts(); len(got) != 0 {
		t.Fatalf("a chat turn published step frames: %+v", got)
	}
}

// Only a console turn's own task gets step frames, whether it went to the
// platform agent, a profile or the conversation's session pod: not a
// delegated child's or a wake's, not a task the gateway canceled, and not
// one no console frame started (a scheduled run).
func TestOnlyAConsoleTurnsOwnTaskGetsStepFrames(t *testing.T) {
	const conv = "console:tab-own"
	rec := &SessionRecord{Key: conv, Addressee: "platform", BusSession: "sess-abc", Tasks: []TaskRef{
		{ID: "t-top", Addressee: "platform", AskMessageID: "m1"},
		{ID: "t-profile", Addressee: "kube-helper", Tier: "read", AskMessageID: "m2"},
		{ID: "t-child", Addressee: "kube-helper", Tier: "read", Role: taskRoleChild, ParentTaskID: "t-top"},
		{ID: "t-wake", Addressee: "platform", Role: taskRoleWake, ParentTaskID: "t-child"},
		{ID: "t-session", Addressee: "sess-abc", AskMessageID: "m3"},
		{ID: "t-canceled", Addressee: "platform", AskMessageID: "m4", Canceled: true},
		{ID: "t-scheduled", Addressee: "platform"},
	}}
	want := map[string]string{"t-top": "m1", "t-profile": "m2", "t-session": "m3"}
	for _, ref := range rec.Tasks {
		ask, ok := consoleStepTurn(rec, ref.ID)
		if w, should := want[ref.ID]; ok != should || ask != w {
			t.Errorf("%s: step frames = %v (answering %q), want %v (%q)", ref.ID, ok, ask, should, w)
		}
	}
	if _, ok := consoleStepTurn(rec, "t-unknown"); ok {
		t.Error("a task not on record gets step frames")
	}
	chat := &SessionRecord{Key: "discord:g1/t", Addressee: "platform", Tasks: []TaskRef{{ID: "t-top", Addressee: "platform", AskMessageID: "m1"}}}
	if _, ok := consoleStepTurn(chat, "t-top"); ok {
		t.Error("a chat conversation's task gets step frames")
	}
}

// The mux forwards a step frame to the backend that owns the conversation,
// and answers errNoTerminalFrames for one that takes none; the side door
// forwards for the primary's conversations and takes none for a door's. In
// production the console adapter sits behind both.
func TestTheMuxAndTheSideDoorForwardAStepFrame(t *testing.T) {
	console := newFakeAdapter()
	mux, err := NewMultiAdapter("gchat", "console", map[string]Adapter{
		"gchat":   noPrivateAdapter{newFakeAdapter()},
		"console": console,
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	var poster Adapter = &sideDoorAdapter{primary: mux, doors: []DoorSpec{{Name: "inject", Prefix: "inject:", Door: stubDoor{}}}}
	sp, ok := poster.(ConsoleStepPoster)
	if !ok {
		t.Fatal("the side door is no ConsoleStepPoster")
	}
	step := toolStep(0)
	if err := sp.PostStep("console:abc", ConsoleStepOut{TaskID: "t1", InReplyTo: "m1", Step: &step}); err != nil {
		t.Fatal(err)
	}
	if got := console.stepPosts(); len(got) != 1 || got[0].Conversation != "console:abc" || got[0].TaskID != "t1" {
		t.Fatalf("console got %+v", got)
	}
	if err := sp.PostStep("gchat:spaces/S1/threads/T1", ConsoleStepOut{Step: &step}); !errors.Is(err, errNoTerminalFrames) {
		t.Errorf("a backend with no step frames: %v", err)
	}
	if err := sp.PostStep("inject:x", ConsoleStepOut{Step: &step}); !errors.Is(err, errNoTerminalFrames) {
		t.Errorf("a door's conversation: %v", err)
	}
}

// On the session route (defaultRoute: session) a console turn's task goes to
// the conversation's own session pod, and is still the turn's own task: its
// tool steps become step frames naming the turn.
func TestAConsoleTurnOnASessionPodGetsStepFrames(t *testing.T) {
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.adapter.setTakesTerminals()
	r.adapter.roster = []string{consoleAuthor}
	conv := "console:tab-session"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "how is the fleet"}
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) > 0 })
	session := spawn.calls()[0].Session
	origin := r.awaitTask(t, session)
	exec := r.execFor(t, origin, session)
	if err := exec.PublishArtifact(context.Background(), activityArtifact(t, "terminal", "kubectl get pods")); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "fine")
	waitFor(t, "the terminal frame", func() bool { return len(r.adapter.terminalPosts()) == 1 })
	steps := r.adapter.stepPosts()
	if len(steps) != 1 || steps[0].Step == nil || steps[0].Step.Text != "kubectl get pods" ||
		steps[0].InReplyTo != "m1" || steps[0].TaskID != origin.TaskID || steps[0].TerminalsBefore != 0 {
		t.Fatalf("step frames = %+v, want the session pod's one step, naming the turn, before its end", steps)
	}
}

// A close that drops, racing a window timer that already fell due and waits
// on the pacer's lock, sends nothing: the timer finds the pacer closed.
func TestADroppingCloseBeatsATimerAlreadyFiring(t *testing.T) {
	clock, sink := newFakeStepClock(), &stepSink{}
	p := fakePacer(clock, sink)
	p.add(toolStep(0))
	p.add(toolStep(1))
	clock.mu.Lock()
	clock.fireOnStop = true
	clock.mu.Unlock()
	p.close(false)
	if got := sink.got(); len(got) != 1 {
		t.Fatalf("frames = %+v, want the first step alone", got)
	}
}

// liveRoute gives taskID a route to conv, as starting the task does.
func liveRoute(r *rig, taskID, conv string) {
	r.g.mu.Lock()
	r.g.taskSessions[taskID] = conv
	r.g.mu.Unlock()
}

func pacerLeft(r *rig, taskID string) bool {
	r.g.mu.Lock()
	defer r.g.mu.Unlock()
	_, ok := r.g.consoleSteps[taskID]
	return ok
}

// A turn's terminal frame sends the step it held first; a canceled turn's
// drops it. Either way no later step goes out, the route still live.
func TestATurnsEndFrameFlushesItsHeldStepOrDropsACanceledOne(t *testing.T) {
	for _, state := range []lib.TaskState{lib.StateCompleted, lib.StateCanceled} {
		t.Run(string(state), func(t *testing.T) {
			r := startStepRig(t, time.Hour)
			conv := "console:tab-end"
			rec := &SessionRecord{Key: conv, Addressee: "platform", Tasks: []TaskRef{{ID: "t-1", Addressee: "platform", AskMessageID: "m1"}}}
			liveRoute(r, "t-1", conv)
			r.g.relayConsoleSteps(rec, "t-1", activityArtifact(t, "terminal", "first").Parts)
			r.g.relayConsoleSteps(rec, "t-1", activityArtifact(t, "terminal", "held").Parts)
			r.g.consoleFrame(rec, "t-1", state, TerminalFromExecutor, "")
			r.g.relayConsoleSteps(rec, "t-1", activityArtifact(t, "terminal", "late").Parts)
			steps := r.adapter.stepPosts()
			want := []string{"first", "held"}
			if state == lib.StateCanceled {
				want = want[:1]
			}
			if len(steps) != len(want) {
				t.Fatalf("step frames = %+v, want %v", steps, want)
			}
			for i, s := range steps {
				if s.Step == nil || s.Step.Text != want[i] || s.TerminalsBefore != 0 {
					t.Fatalf("step frame %d = %+v, want %q before the end", i, s, want[i])
				}
			}
		})
	}
}

// A turn ended before any step arrived (the heal, a chain's end under its
// root) takes no step after its terminal frame, the route still live.
func TestATurnEndedBeforeAnyStepTakesNoLaterStep(t *testing.T) {
	r := startStepRig(t, time.Millisecond)
	conv := "console:tab-heal"
	rec := &SessionRecord{Key: conv, Addressee: "platform", Tasks: []TaskRef{{ID: "t-1", Addressee: "platform", AskMessageID: "m1"}}}
	liveRoute(r, "t-1", conv)
	r.g.consoleFrame(rec, "t-1", lib.StateFailed, TerminalFromGateway, "")
	r.g.relayConsoleSteps(rec, "t-1", activityArtifact(t, "terminal", "late").Parts)
	if steps := r.adapter.stepPosts(); len(steps) != 0 {
		t.Fatalf("step frames after the turn's end: %+v", steps)
	}
	r.g.retireTaskRoute(context.Background(), "t-1", "")
	if pacerLeft(r, "t-1") {
		t.Fatal("the ended turn's entry outlived its route")
	}
}

// A task's pacer goes with its route, and a straggler after the retire makes
// none.
func TestAStragglerAfterRetireLeavesNoPacer(t *testing.T) {
	r := startStepRig(t, time.Millisecond)
	conv := "console:tab-ret"
	rec := &SessionRecord{Key: conv, Addressee: "platform", Tasks: []TaskRef{{ID: "t-2", Addressee: "platform", AskMessageID: "m1"}}}
	liveRoute(r, "t-2", conv)
	r.g.relayConsoleSteps(rec, "t-2", activityArtifact(t, "terminal", "x").Parts)
	if !pacerLeft(r, "t-2") {
		t.Fatal("no pacer for a live turn's step")
	}
	r.g.retireTaskRoute(context.Background(), "t-2", "")
	if pacerLeft(r, "t-2") {
		t.Fatal("the pacer outlived the route")
	}
	r.g.relayConsoleSteps(rec, "t-2", activityArtifact(t, "terminal", "y").Parts)
	if pacerLeft(r, "t-2") {
		t.Fatal("a retired task's straggler made a pacer that nothing deletes")
	}
	if steps := r.adapter.stepPosts(); len(steps) != 1 {
		t.Fatalf("step frames = %+v, want the one before the retire", steps)
	}
}

// A turn the gateway stops drops the step it held: nothing of it goes out
// after the cancel, its terminal included.
func TestAStoppedConsoleTurnsHeldStepNeverGoesOut(t *testing.T) {
	r := startStepRig(t, time.Hour)
	conv := "console:tab-cancel"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "go"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	for _, title := range []string{"a", "b", "c-held"} {
		if err := exec.PublishArtifact(ctx, activityArtifact(t, "terminal", title)); err != nil {
			t.Fatal(err)
		}
	}
	// A marker after the steps: once its line shows, the relay has taken them.
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "steps taken"}}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the steps relayed", func() bool {
		return slices.ContainsFunc(r.adapter.editTexts(), func(s string) bool { return strings.Contains(s, "steps taken") }) && len(r.adapter.stepPosts()) == 1
	})
	l := r.g.lockSession(conv)
	l.Lock()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatal(err)
	}
	r.g.cancelTask(ctx, rec, Authority{})
	_ = r.g.reg.Put(ctx, rec)
	l.Unlock()
	if err := exec.PublishStatus(ctx, lib.StateCanceled, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the terminal frame", func() bool { return len(r.adapter.terminalPosts()) == 1 })
	if steps := r.adapter.stepPosts(); len(steps) != 1 {
		t.Fatalf("step frames = %+v, want the first alone: the held step went out after the stop", steps)
	}
	if pacerLeft(r, origin.TaskID) {
		t.Fatal("the stopped turn's pacer outlived its route")
	}
}

// A stopping gateway drops every held step: nothing goes out after Run
// returns.
func TestAStoppingGatewayDropsHeldSteps(t *testing.T) {
	// The rig returns once the relay is bound, so the run is up. The pacer runs
	// on a hand-driven clock, set before the first step (the steps are relayed
	// on this goroutine), so only the run's teardown can drop the held step:
	// no real timer can send it first on a loaded runner.
	r, _ := startRigWithSpawnerRoute(t, "platform")
	clock := newFakeStepClock()
	r.g.consoleStepNow, r.g.consoleStepAfter = clock.Now, clock.after
	conv := "console:tab-stop"
	rec := &SessionRecord{Key: conv, Addressee: "platform", Tasks: []TaskRef{{ID: "t-3", Addressee: "platform", AskMessageID: "m1"}}}
	liveRoute(r, "t-3", conv)
	r.g.relayConsoleSteps(rec, "t-3", activityArtifact(t, "terminal", "first").Parts)
	r.g.relayConsoleSteps(rec, "t-3", activityArtifact(t, "terminal", "held").Parts)
	r.stop()
	<-r.ran
	if pacerLeft(r, "t-3") {
		t.Fatal("a pacer outlived the run")
	}
	clock.advance(2 * consoleStepFrameInterval)
	if steps := r.adapter.stepPosts(); len(steps) != 1 || steps[0].Step == nil || steps[0].Step.Text != "first" {
		t.Fatalf("step frames = %+v, want the first alone: the held step went out after Run returned", steps)
	}
}

// Each way the gateway cancels a console turn's task drops the step its
// pacer holds at once: the window's end, which comes before the executor's
// canceled terminal, sends nothing.
func TestEveryCancelOfAConsoleTurnDropsItsHeldStep(t *testing.T) {
	for _, c := range []struct {
		name   string
		cancel func(g *Gateway, ctx context.Context, rec *SessionRecord, taskID string)
	}{
		{"cancelTaskVoiced", func(g *Gateway, ctx context.Context, rec *SessionRecord, taskID string) {
			if !g.cancelTaskVoiced(ctx, rec, Authority{}, false) {
				t.Fatal("the cancel was not sent")
			}
		}},
		{"cancelNamedTask", func(g *Gateway, ctx context.Context, rec *SessionRecord, taskID string) {
			g.cancelNamedTask(ctx, rec, taskID, Authority{})
		}},
		{"cancelTreeNode", func(g *Gateway, ctx context.Context, rec *SessionRecord, taskID string) {
			ref, _ := rec.TaskRefFor(taskID)
			g.cancelTreeNode(ctx, rec, ref, Authority{}, false)
		}},
		{"cancelWaitingProfileParents", func(g *Gateway, ctx context.Context, rec *SessionRecord, taskID string) {
			// The turn's task as a profile task waiting on a child.
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == taskID {
					rec.Tasks[i].Tier = "read"
				}
			}
			rec.Tasks = append(rec.Tasks, TaskRef{ID: "t-child", Addressee: "kube-helper", Tier: "read", Role: taskRoleChild, ParentTaskID: taskID})
			g.cancelWaitingProfileParents(ctx, rec, "t-child", Authority{})
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			clock := newFakeStepClock()
			r := startRigOn(t, startServer(t).ClientURL(), nil, nil, func(g *Gateway) {
				g.consoleStepNow, g.consoleStepAfter = clock.Now, clock.after
			})
			r.adapter.setTakesTerminals()
			r.adapter.roster = []string{consoleAuthor}
			conv := "console:tab-" + strings.ToLower(c.name)
			r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "go"}
			origin := r.awaitTask(t, "platform")
			exec := r.execFor(t, origin, "platform")
			ctx := context.Background()
			for _, title := range []string{"shown", "held"} {
				if err := exec.PublishArtifact(ctx, activityArtifact(t, "terminal", title)); err != nil {
					t.Fatal(err)
				}
			}
			waitFor(t, "the held step", func() bool {
				r.g.mu.Lock()
				p := r.g.consoleSteps[origin.TaskID]
				r.g.mu.Unlock()
				if p == nil {
					return false
				}
				p.mu.Lock()
				defer p.mu.Unlock()
				return p.pending != nil
			})
			l := r.g.lockSession(conv)
			l.Lock()
			rec, err := r.g.reg.Get(ctx, conv)
			if err != nil || rec == nil {
				l.Unlock()
				t.Fatal(err)
			}
			c.cancel(r.g, ctx, rec, origin.TaskID)
			if ref, _ := rec.TaskRefFor(origin.TaskID); !ref.Canceled {
				l.Unlock()
				t.Fatal("the task is not marked canceled")
			}
			l.Unlock()
			clock.advance(2 * consoleStepFrameInterval)
			if steps := r.adapter.stepPosts(); len(steps) != 1 || steps[0].Step == nil || steps[0].Step.Text != "shown" {
				t.Fatalf("step frames = %+v, want the first alone: the held step went out after the stop", steps)
			}
		})
	}
}
