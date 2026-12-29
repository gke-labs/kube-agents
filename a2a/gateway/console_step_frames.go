package gateway

import (
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A console turn's tool steps go out live as step frames (#9350): the tool's
// name and its scrubbed title, as the run read shows them (consoleStepOf),
// nothing else of the activity entry.
const (
	// consoleStepFramesPerTurnMax bounds the step frames one turn's task
	// sends with a step; past it one count-only marker says how many steps
	// weren't shown since the last frame, and nothing more goes out until
	// the turn's end, when one last count-only marker carries the steps
	// received after the first, if any.
	consoleStepFramesPerTurnMax = 50
	// consoleStepFrameInterval is the least time between two step frames of
	// one turn. A step inside it replaces the one waiting, which is counted
	// on the frame that goes out at the window's end (stepsNotShown).
	consoleStepFrameInterval = 250 * time.Millisecond
	// consoleStepIDPrefix starts a step frame's messageId; the rest is the
	// adapter's boot id and a counter, as a notice's is.
	consoleStepIDPrefix = "s-"
)

// ConsoleStepOut is one step frame as the relay hands it to the adapter:
// the step, or nil on a count-only marker past the cap, and the steps not
// shown since the previous frame (never a running total: a reader adds them
// up).
type ConsoleStepOut struct {
	TaskID    string
	InReplyTo string
	Step      *lib.ConsoleStep
	NotShown  int
}

// ConsoleStepPoster publishes a console turn's step frames. The mux and the
// side door forward it to the backend that owns the conversation; a backend
// that takes none answers errNoTerminalFrames.
type ConsoleStepPoster interface {
	PostStep(conversation string, s ConsoleStepOut) error
}

// The console adapter takes step frames, and the mux and the side door in
// front of it forward them.
var (
	_ ConsoleStepPoster = (*ConsoleAdapter)(nil)
	_ ConsoleStepPoster = (*MultiAdapter)(nil)
)

// PostStep publishes a step frame (ConsoleStepPoster) on .out and the
// conversation's current reply subject, as every other frame goes. It
// carries no text, so a reader that ignores kinds renders nothing, and it is
// never a turn's end.
func (a *ConsoleAdapter) PostStep(conversation string, s ConsoleStepOut) error {
	a.mu.Lock()
	a.nextID++
	id := fmt.Sprintf("%s%s-%d", consoleStepIDPrefix, a.bootID, a.nextID)
	a.mu.Unlock()
	return a.publishFrame(conversation, ConsoleOutFrame{
		MessageID: id, Kind: consoleFrameKindStep, Step: s.Step, StepsNotShown: s.NotShown,
		TaskID: s.TaskID, InReplyTo: s.InReplyTo,
	})
}

// consoleStepTurn reports whether taskID's steps go out as step frames, and
// the inbound frame they answer: the task a console frame started itself,
// wherever it went (the platform agent, a profile, the conversation's
// session pod). A delegated child's and a wake's are not (only the turn's
// own task, #9350), nor one the gateway canceled, or one no console frame
// started (a scheduled run, a click that continued no ask), which has no
// frame to name.
func consoleStepTurn(rec *SessionRecord, taskID string) (string, bool) {
	if rec == nil || !isConsoleConversation(rec.Key) {
		return "", false
	}
	ref, ok := rec.TaskRefFor(taskID)
	// AskMessageID is what leaves a child and a wake out: only a task with
	// no role is ever given one (startTaskWith). The Role check is belt and
	// braces.
	if !ok || ref.Role != "" || ref.Canceled || ref.AskMessageID == "" {
		return "", false
	}
	return ref.AskMessageID, true
}

// relayConsoleSteps sends an activity artifact's tool steps as step frames,
// for a console turn's own task (consoleStepTurn), paced per task.
func (g *Gateway) relayConsoleSteps(rec *SessionRecord, taskID string, parts []lib.Part) {
	inReplyTo, ok := consoleStepTurn(rec, taskID)
	if !ok {
		return
	}
	poster, ok := g.adapter.(ConsoleStepPoster)
	if !ok {
		return
	}
	var pacer *consoleStepPacer
	for _, p := range parts {
		step, ok := consoleStepOf(lib.ArtifactActivity, p)
		if !ok || step.Kind != lib.ConsoleStepTool {
			continue
		}
		if pacer == nil {
			if pacer = g.consoleStepPacerFor(rec.Key, taskID, rec.correlationFor(taskID), inReplyTo, poster); pacer == nil {
				return
			}
		}
		pacer.add(step)
	}
}

// consoleStepPacerFor is taskID's pacer, made on first use while the task's
// route is live (a retired task's straggler makes none, so nothing is left
// that the retire would have deleted), or nil. Once the turn's terminal frame
// is out its entry stays, closed, until the route retires, so a later step
// starts no fresh one.
func (g *Gateway) consoleStepPacerFor(conversation, taskID, correlationID, inReplyTo string, poster ConsoleStepPoster) *consoleStepPacer {
	g.mu.Lock()
	defer g.mu.Unlock()
	if p, ok := g.consoleSteps[taskID]; ok {
		return p
	}
	// Defence in depth: the relay's own route check (applyEvent's
	// sessionForTask) drops a retired task's straggler before it gets here,
	// so this holds for any other caller (TestAStragglerAfterRetireLeaves-
	// NoPacer calls relayConsoleSteps directly).
	if g.taskSessions[taskID] != conversation {
		return nil
	}
	interval := consoleStepFrameInterval
	if g.consoleStepInterval > 0 {
		interval = g.consoleStepInterval
	}
	p := newConsoleStepPacer(interval, consoleStepFramesPerTurnMax, func(step *lib.ConsoleStep, notShown int) {
		if err := poster.PostStep(conversation, ConsoleStepOut{TaskID: taskID, InReplyTo: inReplyTo, Step: step, NotShown: notShown}); err != nil && !errors.Is(err, errNoTerminalFrames) {
			g.log.Warn("console step frame failed", "conversation", conversation, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		}
	})
	if g.consoleStepNow != nil {
		p.now = g.consoleStepNow
	}
	if g.consoleStepAfter != nil {
		p.after = g.consoleStepAfter
	}
	if g.consoleSteps == nil {
		g.consoleSteps = map[string]*consoleStepPacer{}
	}
	g.consoleSteps[taskID] = p
	return p
}

// closeConsoleSteps ends taskID's step frames at the turn's end: a step
// still waiting goes out now when flush is set (before the terminal frame),
// and is dropped otherwise. A task with no pacer and a live route gets a
// closed one, so no step of it goes out after its end while the route stays
// (the heal, a chain's end under its root); the retire deletes it. A retired
// task gets none, since nothing would delete it and a straggler makes no
// pacer anyway. Once it returns, no step frame of the task goes out.
func (g *Gateway) closeConsoleSteps(taskID string, flush bool) {
	g.mu.Lock()
	p, ok := g.consoleSteps[taskID]
	if !ok && g.taskSessions[taskID] == "" {
		g.mu.Unlock()
		return
	}
	if !ok {
		p = newConsoleStepPacer(0, 0, nil)
		p.closed = true
		if g.consoleSteps == nil {
			g.consoleSteps = map[string]*consoleStepPacer{}
		}
		g.consoleSteps[taskID] = p
	}
	g.mu.Unlock()
	p.close(flush)
}

// dropConsoleSteps drops the step taskID's pacer holds, if it has one, when
// the gateway cancels the task: nothing a canceled task wrote reaches the
// conversation. The entry stays, closed, until the route retires.
func (g *Gateway) dropConsoleSteps(taskID string) {
	g.mu.Lock()
	p := g.consoleSteps[taskID]
	g.mu.Unlock()
	if p != nil {
		p.close(false)
	}
}

// forgetConsoleSteps closes taskID's pacer, dropping what it holds, and
// deletes it, once the task's route is retired. A turn's own end has closed
// it already (relayTerminal, consoleFrame), flushing or not as its end says;
// any other retire is a cancel, a withdrawal or a cleanup, which drops.
func (g *Gateway) forgetConsoleSteps(taskID string) {
	g.mu.Lock()
	p := g.consoleSteps[taskID]
	delete(g.consoleSteps, taskID)
	g.mu.Unlock()
	if p != nil {
		p.close(false)
	}
}

// drainConsoleSteps closes every pacer, dropping what each holds, as the
// gateway stops: no window timer publishes after Run returns.
func (g *Gateway) drainConsoleSteps() {
	g.mu.Lock()
	pacers := g.consoleSteps
	g.consoleSteps = nil
	g.mu.Unlock()
	for _, p := range pacers {
		p.close(false)
	}
}

// stepTimer is the window's timer, a *time.Timer outside tests.
type stepTimer interface{ Stop() bool }

// consoleStepPacer coalesces one turn's steps: at most one frame per
// interval, the latest step at a window's end with the count it replaced,
// at most max frames with a step, then one count-only marker, and at a
// flushing close one more count-only marker for the steps since. Each
// frame's count is the steps skipped since the frame before it, so once a
// flushing close returns, shown + the frames' stepsNotShown == received.
//
// Its one goroutine is the window timer's, which close stops or waits for.
type consoleStepPacer struct {
	interval time.Duration
	max      int
	emit     func(step *lib.ConsoleStep, notShown int)
	now      func() time.Time
	after    func(time.Duration, func()) stepTimer

	mu       sync.Mutex
	received int
	shown    int
	// skipped counts the steps replaced since the last frame.
	skipped  int
	pending  *lib.ConsoleStep
	lastSent time.Time
	timer    stepTimer
	// markerOwed is set by the first step past max; markerSent once the
	// marker is out, after which steps are only counted, for close.
	markerOwed bool
	markerSent bool
	closed     bool
	fires      sync.WaitGroup
}

func newConsoleStepPacer(interval time.Duration, max int, emit func(*lib.ConsoleStep, int)) *consoleStepPacer {
	return &consoleStepPacer{
		interval: interval, max: max, emit: emit, now: time.Now,
		after: func(d time.Duration, f func()) stepTimer { return time.AfterFunc(d, f) },
	}
}

// add takes one step: sent now when the window is open, else held until it
// ends, replacing (and counting) the one held before it.
func (p *consoleStepPacer) add(step lib.ConsoleStep) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return
	}
	p.received++
	if p.markerSent {
		p.skipped++
		return
	}
	if p.shown >= p.max {
		// Past the cap: the marker goes out at the window's end, carrying
		// the steps skipped since the last frame, this one included.
		p.skipped++
		p.markerOwed = true
	} else if p.pending != nil {
		p.skipped++
		p.pending = &step
		return
	} else {
		p.pending = &step
	}
	if p.lastSent.IsZero() || p.now().Sub(p.lastSent) >= p.interval {
		p.flushLocked()
		return
	}
	p.armLocked()
}

// armLocked starts the window's timer, if it isn't running.
func (p *consoleStepPacer) armLocked() {
	if p.timer != nil {
		return
	}
	p.fires.Add(1)
	p.timer = p.after(p.lastSent.Add(p.interval).Sub(p.now()), p.fire)
}

// fire is the window's end.
func (p *consoleStepPacer) fire() {
	defer p.fires.Done()
	p.mu.Lock()
	defer p.mu.Unlock()
	p.timer = nil
	if p.closed {
		return
	}
	p.flushLocked()
}

// flushLocked sends the step held, or the marker owed.
func (p *consoleStepPacer) flushLocked() {
	switch {
	case p.pending != nil:
		step := p.pending
		p.pending = nil
		p.emit(step, p.skipped)
		p.shown++
		p.skipped = 0
	case p.markerOwed && !p.markerSent:
		p.emit(nil, p.skipped)
		p.skipped = 0
		p.markerSent = true
	default:
		return
	}
	p.lastSent = p.now()
}

// close ends the pacer: the step held (or the marker owed), then a last
// count-only marker for the steps counted after the marker, go out first
// when flush is set, and are dropped otherwise. It returns once the window's
// timer is stopped or has run, so nothing goes out after it.
func (p *consoleStepPacer) close(flush bool) {
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		return
	}
	if p.timer != nil && p.timer.Stop() {
		// It will never run, so it never marks itself done.
		p.fires.Done()
	}
	p.timer = nil
	if flush {
		p.flushLocked()
		if p.markerSent && p.skipped > 0 {
			p.emit(nil, p.skipped)
			p.skipped = 0
		}
	}
	p.closed = true
	p.mu.Unlock()
	p.fires.Wait()
}
