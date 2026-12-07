package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// toyDriver speaks a made-up dialect, so a task it runs through Run shows the
// adapter assumes nothing of Claude's stream-json. stdin lines are "TOY
// <text>"; stdout lines are "S <session>", "T <thinking>", "P <prose>",
// "A <tool>", "OK <text>" and "ERR <token> <text>".
type toyDriver struct {
	hold bool
	// restart makes it a driver that takes one user turn per process
	// (turnRestarter), and budget one with a wall-clock bound
	// (turnBudgeter, as --left <duration>).
	restart, budget bool
	// prepare, if set, runs for each PrepareTurn call, numbered from 1.
	prepare func(n int, dirs TurnDirs) error

	mu    sync.Mutex
	calls int
	dirs  []TurnDirs
}

func (*toyDriver) Harness() persona.Harness { return "toy" }

func (*toyDriver) EncodeUser(text string) ([]byte, error) { return []byte("TOY " + text), nil }

func (*toyDriver) NewDecoder() Decoder { return toyDecoder{} }

func (*toyDriver) WithResume(argv []string, id string) []string {
	if id == "" {
		return argv
	}
	return append(append([]string(nil), argv...), "--again", id)
}

func (*toyDriver) WithDelegateServerEnv(argv []string, _, _ string) ([]string, bool) {
	return argv, false
}

func (*toyDriver) ConfiguresMCP([]string) bool { return false }

func (*toyDriver) ConfigDirEnv(dir string) string { return "TOY_HOME=" + dir }

func (d *toyDriver) PrepareTurn(_ context.Context, dirs TurnDirs) error {
	d.mu.Lock()
	d.calls++
	n := d.calls
	d.dirs = append(d.dirs, dirs)
	d.mu.Unlock()
	if d.prepare != nil {
		return d.prepare(n, dirs)
	}
	return nil
}

func (d *toyDriver) HoldsSteers() bool { return d.hold }

func (d *toyDriver) RestartsPerTurn() bool { return d.restart }

func (d *toyDriver) WithTurnBudget(argv []string, left time.Duration) []string {
	if !d.budget {
		return argv
	}
	return append(append([]string(nil), argv...), "--left", left.Round(time.Second).String())
}

func (d *toyDriver) prepared() (int, []TurnDirs) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.calls, append([]TurnDirs(nil), d.dirs...)
}

type toyDecoder struct{}

func (toyDecoder) Decode(line []byte) ([]Event, error) {
	kind, rest, _ := strings.Cut(string(line), " ")
	switch kind {
	case "S":
		return []Event{{Kind: EventInit, Session: rest, Model: "toy-model"}}, nil
	case "T":
		return []Event{{Kind: EventThinking, Text: rest}}, nil
	case "P":
		return []Event{{Kind: EventProgress, Text: rest}}, nil
	case "A":
		return []Event{{Kind: EventActivity, Tool: rest, Input: json.RawMessage(`{}`)}}, nil
	case "R":
		// "R" alone is a result with no content; "R <json>" carries one.
		var content json.RawMessage
		if rest != "" {
			content = json.RawMessage(rest)
		}
		return []Event{{Kind: EventToolResult, ToolResult: content}}, nil
	case "OK":
		return []Event{{Kind: EventResult, Text: rest}}, nil
	case "ERR":
		token, text, _ := strings.Cut(rest, " ")
		return []Event{{Kind: EventResult, Failed: true, Token: token, Text: text}}, nil
	}
	return nil, errors.New("not a toy line")
}

// TestADriverOfAnotherDialectRunsATask: a whole task through Run with the toy
// driver. The prompt reaches the harness in the toy's encoding, each event
// lands on its artifact, the result is the deliverable, and the messages
// name the toy as their agent type.
func TestADriverOfAnotherDialectRunsATask(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-a1", "task-toy-1"
	submit(t, c, session, taskID, "count the buses")

	harness := stub(t, `
echo 'S toy-1'
read first || exit 1
case "$first" in "TOY "*) ;; *) echo "OK wrong encoding: $first"; exit 0 ;; esac
echo 'not a toy line'
echo 'T mulling it over'
echo 'P counting now'
echo 'A Count'
echo "OK done: ${first#TOY }"
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = &toyDriver{}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if got := artifactText(task, lib.ArtifactResult); !strings.Contains(got, "done: ") || !strings.Contains(got, "count the buses") {
		t.Errorf("result artifact %q", got)
	}
	if got := artifactText(task, lib.ArtifactThinking); got != "mulling it over" {
		t.Errorf("thinking artifact %q", got)
	}
	if got := artifactText(task, lib.ArtifactProgress); got != "counting now" {
		t.Errorf("progress artifact %q", got)
	}
	if a := task.Artifact(lib.ArtifactActivity); a == nil || len(a.Parts) == 0 || !strings.Contains(string(a.Parts[0].Data), `"tool":"Count"`) {
		t.Errorf("activity artifact %+v", a)
	}
	for _, env := range replayEvents(t, url, session, taskID) {
		if env.From.Session == session && env.From.AgentType != "toy" {
			t.Errorf("%s from %+v, want agent type toy", env.Kind, env.From)
		}
	}
}

// TestADriversFailedResultCarriesItsToken: the toy's failure token is the
// terminal's reason token, as Claude's subtype is.
func TestADriversFailedResultCarriesItsToken(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-b2", "task-toy-2"
	submit(t, c, session, taskID, "try it")

	harness := stub(t, `
echo 'S toy-2'
read first || exit 1
echo 'ERR toy_limit ran out of road'
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = &toyDriver{}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q err %v", out.res.State, out.err)
	}
	events := replayEvents(t, url, session, taskID)
	last := statusOf(t, events[len(events)-1])
	if text := joinParts(last.Status.Message.Parts); !strings.HasPrefix(text, "reason: toy_limit") {
		t.Fatalf("reason %q", text)
	}
}

// holdStub is the harness for the steer-gate tests. It reads the opening
// prompt, touches started, and waits up to five seconds for a second line:
// a steer the adapter wrote mid-turn arrives here. Without one it answers
// turn one, then reads the next line and answers with what it saw:
// "during=none prepared=<yes if the prepared file exists> second=<line>".
// With one it answers both turns at once, "during=early".
func holdStub(t *testing.T, started, prepared, got string) []string {
	t.Helper()
	return stub(t, fmt.Sprintf(`
echo 'S toy-hold'
read first || exit 1
: > %q
if read -t 5 early; then
  echo 'OK turn one'
  echo "OK during=early"
  exit 0
fi
echo 'OK turn one'
read second || exit 0
: > %q
[ -e %q ] && prep=yes || prep=no
echo "OK during=none prepared=$prep second=${second#TOY }"
`, started, got, prepared))
}

// publishSteerFor publishes one steer onto the running task.
func publishSteerFor(t *testing.T, c *lib.Client, origin *lib.Envelope, session, text string) {
	t.Helper()
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: text}},
		MessageID: "msg-" + strings.ReplaceAll(text, " ", "-"), TaskID: origin.TaskID, ContextID: origin.ContextID,
	})
	if err != nil {
		t.Fatalf("steer payload: %v", err)
	}
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty, payload, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("steer envelope: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(session, origin.TaskID), steer); err != nil {
		t.Fatalf("steer publish: %v", err)
	}
}

// TestADriverThatHoldsSteersGetsThemAfterPrepareTurn: with the gate on, a
// steer sent during turn one is not written until turn one's result, and
// PrepareTurn runs before it is. With the gate off, the same steer reaches
// the harness during turn one: the control that shows the stub can tell.
func TestADriverThatHoldsSteersGetsThemAfterPrepareTurn(t *testing.T) {
	for _, hold := range []bool{true, false} {
		t.Run(fmt.Sprintf("hold=%v", hold), func(t *testing.T) {
			url := startServer(t)
			c := testClient(t, url)
			session, taskID := "chat-toy-c3", fmt.Sprintf("task-toy-hold-%v", hold)
			origin := submit(t, c, session, taskID, "opening")
			dir := t.TempDir()
			started, prepared, got := filepath.Join(dir, "started"), filepath.Join(dir, "prepared"), filepath.Join(dir, "got")

			d := &toyDriver{hold: hold, prepare: func(n int, _ TurnDirs) error {
				if n == 2 {
					return os.WriteFile(prepared, nil, 0o600)
				}
				return nil
			}}
			cfg := adapterConfig(url, taskID, session, holdStub(t, started, prepared, got))
			cfg.Driver = d
			cfg.HarnessEnv = append(os.Environ(), "HOME=/toy-home")
			done := runAdapter(context.Background(), cfg)
			waitPath(t, started, "the harness never started its first turn")
			publishSteerFor(t, c, origin, session, "STEERWORD again")

			out := waitOutcome(t, done, waitDeadline)
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
			}
			result := artifactText(foldTask(t, c, session, taskID), lib.ArtifactResult)
			calls, dirs := d.prepared()
			if !hold {
				if result != "during=early" {
					t.Fatalf("result %q: with the gate off the steer should reach turn one", result)
				}
				if calls != 1 {
					t.Errorf("PrepareTurn ran %d times, want once, before the spawn", calls)
				}
				return
			}
			if result != "during=none prepared=yes second=STEERWORD again" {
				t.Fatalf("result %q: the held steer should be written after turn one and PrepareTurn", result)
			}
			if calls != 2 {
				t.Fatalf("PrepareTurn ran %d times, want 2 (spawn, boundary)", calls)
			}
			wd, err := os.Getwd()
			if err != nil {
				t.Fatal(err)
			}
			wd, err = filepath.EvalSymlinks(wd)
			if err != nil {
				t.Fatal(err)
			}
			for i, dd := range dirs {
				if dd.Workspace != wd || dd.Home != "/toy-home" {
					t.Errorf("PrepareTurn %d dirs %+v, want workspace %s home /toy-home", i+1, dd, wd)
				}
			}
		})
	}
}

// TestAPrepareTurnErrorFailsTheTask: PrepareTurn's error fails the task with
// harness-prepare-failed and its text. Before the spawn, nothing runs; at a
// boundary, the held steer is never written.
func TestAPrepareTurnErrorFailsTheTask(t *testing.T) {
	for _, at := range []int{1, 2} {
		t.Run(fmt.Sprintf("call=%d", at), func(t *testing.T) {
			url := startServer(t)
			c := testClient(t, url)
			session, taskID := "chat-toy-d4", fmt.Sprintf("task-toy-prep-%d", at)
			origin := submit(t, c, session, taskID, "opening")
			dir := t.TempDir()
			started, prepared, got := filepath.Join(dir, "started"), filepath.Join(dir, "prepared"), filepath.Join(dir, "got")

			cfg := adapterConfig(url, taskID, session, holdStub(t, started, prepared, got))
			cfg.Driver = &toyDriver{hold: true, prepare: func(n int, _ TurnDirs) error {
				if n == at {
					return errors.New("the workspace would not scrub")
				}
				return nil
			}}
			done := runAdapter(context.Background(), cfg)
			if at == 2 {
				waitPath(t, started, "the harness never started its first turn")
				publishSteerFor(t, c, origin, session, "STEERWORD again")
			}
			out := waitOutcome(t, done, waitDeadline)
			if out.res.State != lib.StateFailed {
				t.Fatalf("state %q err %v", out.res.State, out.err)
			}
			events := replayEvents(t, url, session, taskID)
			last := statusOf(t, events[len(events)-1])
			want := "reason: harness-prepare-failed - the workspace would not scrub"
			if text := joinParts(last.Status.Message.Parts); text != want {
				t.Errorf("reason %q, want %q", text, want)
			}
			if _, err := os.Stat(started); at == 1 && err == nil {
				t.Error("the harness ran after the first PrepareTurn failed")
			}
			if _, err := os.Stat(got); err == nil {
				t.Error("the held steer was written after PrepareTurn failed")
			}
			if at == 2 && refusalBeforeTerminal(t, url, session, taskID) < 0 {
				t.Error("the held steer was not refused after PrepareTurn failed")
			}
		})
	}
}

// TestAHeldSteerWithNoTurnToJoinIsRefusedVisibly: a steer held during a turn
// whose result fails has no turn to join. It is refused on the stream before
// the terminal, like a steer that arrives after the deliverable.
func TestAHeldSteerWithNoTurnToJoinIsRefusedVisibly(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-e5", "task-toy-refuse"
	origin := submit(t, c, session, taskID, "opening")
	started := filepath.Join(t.TempDir(), "started")
	harness := stub(t, fmt.Sprintf(`
echo 'S toy-refuse'
read first || exit 1
: > %q
sleep 3
echo 'ERR toy_broke it broke'
`, started))
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = &toyDriver{hold: true}
	done := runAdapter(context.Background(), cfg)
	waitPath(t, started, "the harness never started its first turn")
	publishSteerFor(t, c, origin, session, "STEERWORD too late")

	out := waitOutcome(t, done, waitDeadline)
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q err %v", out.res.State, out.err)
	}
	if refusalBeforeTerminal(t, url, session, taskID) < 0 {
		t.Fatal("want a steer refusal before the terminal")
	}
}

// refusalBeforeTerminal is the index of the last steer refusal on the task's
// stream if it comes before the terminal, else -1.
func refusalBeforeTerminal(t *testing.T, url, session, taskID string) int {
	t.Helper()
	refusalAt, terminalAt := -1, -1
	for i, env := range replayEvents(t, url, session, taskID) {
		if env.Kind != lib.KindStatusUpdate {
			continue
		}
		s := statusOf(t, env)
		if s.Final {
			terminalAt = i
			continue
		}
		if s.Status.Message != nil && strings.Contains(joinParts(s.Status.Message.Parts), "steer refused") {
			refusalAt = i
		}
	}
	if refusalAt < 0 || terminalAt < 0 || refusalAt > terminalAt {
		return -1
	}
	return refusalAt
}

// TestEachHeldSteerGetsATurnOfItsOwn: two steers held during one turn go
// onto stdin one per boundary, each after its own PrepareTurn, so every turn
// the harness runs was prepared. Written together after one PrepareTurn, the
// third line would arrive before the third PrepareTurn ran.
func TestEachHeldSteerGetsATurnOfItsOwn(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-f6", "task-toy-two-held"
	origin := submit(t, c, session, taskID, "opening")
	dir := t.TempDir()
	started := filepath.Join(dir, "started")
	harness := stub(t, fmt.Sprintf(`
dir=%q
echo 'S toy-two'
read first || exit 1
: > "$dir/started"
sleep 3
echo 'OK turn one'
read second || exit 1
[ -e "$dir/prepared-2" ] && p2=yes || p2=no
sleep 1
echo 'OK turn two'
read third || exit 1
[ -e "$dir/prepared-3" ] && p3=yes || p3=no
echo "OK second=${second#TOY } p2=$p2 third=${third#TOY } p3=$p3"
`, dir))
	d := &toyDriver{hold: true, prepare: func(n int, _ TurnDirs) error {
		return os.WriteFile(filepath.Join(dir, fmt.Sprintf("prepared-%d", n)), nil, 0o600)
	}}
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = d
	done := runAdapter(context.Background(), cfg)
	waitPath(t, started, "the harness never started its first turn")
	publishSteerFor(t, c, origin, session, "STEERWORD one")
	publishSteerFor(t, c, origin, session, "STEERWORD two")

	out := waitOutcome(t, done, waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	want := "second=STEERWORD one p2=yes third=STEERWORD two p3=yes"
	if got := artifactText(foldTask(t, c, session, taskID), lib.ArtifactResult); got != want {
		t.Fatalf("result %q, want %q", got, want)
	}
	if calls, _ := d.prepared(); calls != 3 {
		t.Errorf("PrepareTurn ran %d times, want 3 (spawn and two boundaries)", calls)
	}
}

// TestAHeldSteerAfterTheDeadlineStartsNoTurn: once the deadline has fired, a
// clean result does not prepare another turn for a harness being killed. The
// held steer is refused, and the result still wins, as it does against a
// cancel it raced.
func TestAHeldSteerAfterTheDeadlineStartsNoTurn(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-g7", "task-toy-deadline"
	origin := submit(t, c, session, taskID, "opening")
	started := filepath.Join(t.TempDir(), "started")
	harness := stub(t, fmt.Sprintf(`
trap 'echo "OK answered at the deadline"; exit 0' TERM
echo 'S toy-deadline'
read first || exit 1
: > %q
sleep 30 &
wait
`, started))
	d := &toyDriver{hold: true}
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = d
	cfg.TaskDeadline = 4 * time.Second
	cfg.KillGrace = 3 * time.Second
	done := runAdapter(context.Background(), cfg)
	waitPath(t, started, "the harness never started its first turn")
	publishSteerFor(t, c, origin, session, "STEERWORD late")

	out := waitOutcome(t, done, waitDeadline)
	if out.res.State != lib.StateCompleted {
		t.Fatalf("state %q err %v: the result raced the deadline and should win", out.res.State, out.err)
	}
	if calls, _ := d.prepared(); calls != 1 {
		t.Errorf("PrepareTurn ran %d times, want once: no turn after the deadline", calls)
	}
	if refusalBeforeTerminal(t, url, session, taskID) < 0 {
		t.Error("the held steer was not refused")
	}
}

// TestAHeldSteerIsRefusedOnEviction: a steer held when the pod is evicted is
// refused on the stream before the evicted terminal.
func TestAHeldSteerIsRefusedOnEviction(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-h8", "task-toy-evict"
	origin := submit(t, c, session, taskID, "opening")
	started := filepath.Join(t.TempDir(), "started")
	harness := stub(t, fmt.Sprintf(`
echo 'S toy-evict'
read first || exit 1
: > %q
sleep 30
`, started))
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = &toyDriver{hold: true}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitPath(t, started, "the harness never started its first turn")
	publishSteerFor(t, c, origin, session, "STEERWORD evicted")
	// The steer has to be held before the eviction lands.
	time.Sleep(time.Second)
	cancel()

	out := waitOutcome(t, done, waitDeadline)
	if !out.res.Evicted {
		t.Fatalf("result %+v err %v, want evicted", out.res, out.err)
	}
	if refusalBeforeTerminal(t, url, session, taskID) < 0 {
		t.Error("the held steer was not refused before the evicted terminal")
	}
}

// productionDriverToolSteps is, for each driver a task can run on, a
// recorded stream of known tool steps. A driver added to the registry adds
// its row here (the agy driver with #6745, core-agent with its driver), so
// the write-refusal stop, which runs on EventToolResult, applies to it, and
// so does the answer's scrub, which reads the event's content. contents is,
// step by step, a piece of text the step's event must carry for the scrub,
// or "" for a step that reported no content.
var productionDriverToolSteps = []struct {
	name     string
	driver   Driver
	lines    []string
	steps    int
	contents []string
}{
	// agy 1.5.13 as recorded: one shell step that ends DONE, across two
	// turns, and one that ends ERROR when headless approval was refused.
	{"agy done", agyDriver{}, agyFixtureLines("tool"), 1, []string{"slept"}},
	{"agy error", agyDriver{}, agyFixtureLines("deny"), 1, []string{""}},
	// core-agent-harness as recorded (testdata/coreagent/README.md): a
	// step that succeeds, one whose command exits nonzero, one the policy
	// refuses, a call to a tool the turn wasn't offered, and a turn with
	// no tool at all.
	{"core-agent tool-step", newCoreAgentDriver(), fixtureLines("coreagent", "tool-step"), 1, []string{"hi"}},
	{"core-agent tool-error", newCoreAgentDriver(), fixtureLines("coreagent", "tool-error"), 1, []string{"exit_code"}},
	{"core-agent tool-refused", newCoreAgentDriver(), fixtureLines("coreagent", "tool-refused"), 1, []string{"allowlist entry"}},
	{"core-agent unknown-tool", newCoreAgentDriver(), fixtureLines("coreagent", "unknown-tool"), 1, []string{"write_file"}},
	{"core-agent text-only", newCoreAgentDriver(), fixtureLines("coreagent", "text-only"), 0, nil},
}

// agyFixtureLines is testdata/agy/<name>.jsonl's lines, read when the table
// is built.
func agyFixtureLines(name string) []string { return fixtureLines("agy", name) }

// fixtureLines is testdata/<dir>/<name>.jsonl's lines, read when the table
// is built.
func fixtureLines(dir, name string) []string {
	raw, err := os.ReadFile(filepath.Join("testdata", dir, name+".jsonl"))
	if err != nil {
		panic(err)
	}
	var lines []string
	for _, l := range strings.Split(string(raw), "\n") {
		if strings.TrimSpace(l) != "" {
			lines = append(lines, l)
		}
	}
	return lines
}

// TestEveryDriverEmitsOneToolResultPerToolStep: the write-refusal stop reads
// its record on EventToolResult, so a driver that emits none would never
// stop a task, and nothing would say so. Each production driver emits
// exactly one per recorded tool step, and that one event carries the step's
// content for the answer's scrub, or none when the step reported none (a
// refused step, which the stop still needs).
func TestEveryDriverEmitsOneToolResultPerToolStep(t *testing.T) {
	for _, tc := range productionDriverToolSteps {
		t.Run(tc.name, func(t *testing.T) {
			dec := tc.driver.NewDecoder()
			var got []Event
			for _, line := range tc.lines {
				evs, err := dec.Decode([]byte(line))
				if err != nil {
					t.Fatalf("decode %q: %v", line, err)
				}
				for _, ev := range evs {
					if ev.Kind == EventToolResult {
						got = append(got, ev)
					}
				}
			}
			if len(got) != tc.steps {
				t.Fatalf("%d EventToolResult for %d tool steps", len(got), tc.steps)
			}
			for i, want := range tc.contents {
				content := string(got[i].ToolResult)
				if want == "" && content != "" || !strings.Contains(content, want) {
					t.Errorf("step %d's content %q, want it to carry %q", i, content, want)
				}
			}
		})
	}
}

// oneTurnToyDriver is toyDriver for a harness that runs one turn per process.
type oneTurnToyDriver struct{ *toyDriver }

func (oneTurnToyDriver) OneTurnPerProcess() {}

// A steer held during the only turn a one-turn process runs is refused, and
// the turn's result is the task's: the steer is not written into a pipe the
// harness never reads again, which used to count a turn that never ran and
// end the task stream-ended-without-result.
func TestAOneTurnProcessRefusesAHeldSteerAndKeepsItsResult(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-toy-g7", "task-toy-oneturn"
	origin := submit(t, c, session, taskID, "opening")
	dir := t.TempDir()
	started, steered := filepath.Join(dir, "started"), filepath.Join(dir, "steered")
	// Like core-agent-harness: one message read, the result written while
	// stdin is still open, then a moment's cleanup and a clean exit.
	harness := stub(t, fmt.Sprintf(`
echo 'S toy-oneturn'
read first || exit 1
: > %q
for i in $(seq 1 50); do [ -e %q ] && break; sleep 0.1; done
sleep 0.5
echo 'OK turn one'
sleep 1
exit 0
`, started, steered))
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = oneTurnToyDriver{&toyDriver{hold: true}}
	done := runAdapter(context.Background(), cfg)
	waitPath(t, started, "the harness never started its turn")
	publishSteerFor(t, c, origin, session, "STEERWORD late")
	if err := os.WriteFile(steered, nil, 0o600); err != nil {
		t.Fatal(err)
	}

	out := waitOutcome(t, done, waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if got := artifactText(foldTask(t, c, session, taskID), lib.ArtifactResult); got != "turn one" {
		t.Errorf("result %q, want the turn's own", got)
	}
	if refusalBeforeTerminal(t, url, session, taskID) < 0 {
		t.Error("the held steer was not refused")
	}
}

// DriverFor reads an unset harness as core-agent, the harness the worker
// image carries, and refuses claude-code, which it no longer carries. Every
// layer that reads "absent" (the worker's selector, the operator, the
// gateway) relies on this one answer for the worker side.
func TestDriverForReadsAnUnsetHarnessAsCoreAgentAndRefusesClaudeCode(t *testing.T) {
	for _, h := range []persona.Harness{"", persona.CoreAgent} {
		d, err := DriverFor(h)
		if err != nil {
			t.Fatalf("DriverFor(%q): %v", h, err)
		}
		if d.Harness() != persona.CoreAgent {
			t.Errorf("DriverFor(%q) is %q's driver, want core-agent's", h, d.Harness())
		}
	}
	if _, err := DriverFor(persona.ClaudeCode); !errors.Is(err, ErrHarnessRemoved) {
		t.Errorf("DriverFor(claude-code) err = %v, want ErrHarnessRemoved", err)
	}
}
