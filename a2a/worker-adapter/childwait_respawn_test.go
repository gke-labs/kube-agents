package workeradapter

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A profile task on a harness that takes one turn per process (core-agent,
// respawn mode) that delegates (#7894): its hand-off process exits at its
// result while the children run, and their delivery starts a fresh process
// that resumes the conversation. These run the toy driver in that mode
// against respawnWaitStub.

// respawnWaitStub is a toy-dialect harness for one turn per process. Each run,
// n counting from 1, records its argv in $dir/argv.<n> and its whole prompt
// (every line it reads within a moment of the first) in $dir/prompt.<n>, says
// "S conv-t", then acts on $dir/mode.<n>:
//   - handoff: marks $dir/mid.<n>, waits for $dir/delegated.<n> (the test
//     delegates on the adapter's socket meanwhile), then ends its turn with
//     a clean result;
//   - handoff-nosession: the same, without saying its session first, so
//     there is no conversation for a later process to resume;
//   - handoff-linger: the same, then it stays up reading stdin until it
//     closes, so only the adapter's close ends it;
//   - handoff-noresult: the same wait, then it exits 0 with no result;
//   - anything else: a clean result naming its run, "answer <n>".
//
// Every mode but handoff-nosession says "S conv-t" first. It exits right
// after its result, with $dir/exit.<n> (0 if none), without
// waiting for its stdin to close: one turn per process.
func respawnWaitStub(t *testing.T, dir string) []string {
	t.Helper()
	return stub(t, fmt.Sprintf(`
dir=%q
n=$(( $(cat "$dir/runs" 2>/dev/null || echo 0) + 1 )); echo $n > "$dir/runs"
echo "$*" > "$dir/argv.$n"
read -r first || exit 1
printf '%%s' "$first" > "$dir/prompt.$n"
while IFS= read -r -t 0.3 more; do printf '\n%%s' "$more" >> "$dir/prompt.$n"; done
mode=$(cat "$dir/mode.$n" 2>/dev/null)
[ "$mode" = handoff-nosession ] || echo 'S conv-t'
case "$mode" in
handoff|handoff-nosession|handoff-linger|handoff-noresult)
  echo 1 > "$dir/mid.$n"
  i=0; while [ ! -e "$dir/delegated.$n" ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i+1)); done
  [ "$mode" = handoff-noresult ] && exit 0
  echo "OK handed off $n"
  [ "$mode" = handoff-linger ] && while read -r more; do :; done ;;
*) echo "OK answer $n" ;;
esac
exit $(cat "$dir/exit.$n" 2>/dev/null || echo 0)
`, dir))
}

// respawnWait is one respawn-mode profile task under respawnWaitStub.
type respawnWait struct {
	t               *testing.T
	dir, sock       string
	url             string
	c               *lib.Client
	addressee, task string
	origin          *lib.Envelope
	done            <-chan runOutcome
	driver          *toyDriver
}

// startRespawnWait submits a task (with parts), sets each run's mode, and
// starts the dispatched adapter with the toy driver in respawn mode. tune,
// if set, adjusts the config first; it gets the stub's directory, so a hook
// it installs never reads a variable the test sets after the run starts.
func startRespawnWait(t *testing.T, addressee, taskID string, modes map[int]string, parts []lib.Part, tune func(cfg *Config, d *toyDriver, dir string)) *respawnWait {
	t.Helper()
	url := startServer(t)
	c := testClient(t, url)
	origin := submitWithParts(t, c, addressee, taskID, "audit prod", parts...)
	dir := t.TempDir()
	for n, mode := range modes {
		if err := os.WriteFile(filepath.Join(dir, fmt.Sprintf("mode.%d", n)), []byte(mode), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	sock := delegateSock(t)
	cfg := adapterConfig(url, taskID, addressee, respawnWaitStub(t, dir))
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	d := &toyDriver{hold: true, restart: true}
	cfg.Driver = d
	useRespawnScope(t)
	if tune != nil {
		tune(&cfg, d, dir)
	}
	return &respawnWait{t: t, dir: dir, sock: sock, url: url, c: c, addressee: addressee, task: taskID, origin: origin,
		done: runDispatched(context.Background(), cfg), driver: d}
}

func (r *respawnWait) path(name string, n int) string {
	return filepath.Join(r.dir, fmt.Sprintf("%s.%d", name, n))
}

// handOff delegates req during run n's turn and lets the turn end, then
// waits until that process has exited and the task says it is waiting.
func (r *respawnWait) handOff(n int, req lib.DelegateRequest, waiting string) {
	r.t.Helper()
	waitFileFor(r.t, r.path("mid", n), 20*time.Second)
	if reply := askDelegate(r.t, r.sock, req); !reply.OK {
		r.t.Fatalf("run %d's delegate reply = %+v", n, reply)
	}
	if err := os.WriteFile(r.path("delegated", n), nil, 0o600); err != nil {
		r.t.Fatal(err)
	}
	waitWorkingNote(r.t, r.url, r.addressee, r.task, waiting)
	r.waitRuns(n)
	r.waitExited()
}

// waitRuns waits until exactly n runs have started.
func (r *respawnWait) waitRuns(n int) {
	r.t.Helper()
	deadline := time.Now().Add(20 * time.Second)
	for time.Now().Before(deadline) {
		if r.runs() == n {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	r.t.Fatalf("runs = %d, want %d", r.runs(), n)
}

// waitExited waits until no harness process is alive: the hand-off process
// has exited, and nothing has replaced it.
func (r *respawnWait) waitExited() {
	r.t.Helper()
	runs := r.runs()
	time.Sleep(childWaitPause)
	if got := r.runs(); got != runs {
		r.t.Fatalf("a process started (runs %d -> %d) before the children's results were in", runs, got)
	}
}

func (r *respawnWait) runs() int {
	raw, _ := os.ReadFile(filepath.Join(r.dir, "runs"))
	var n int
	fmt.Sscanf(strings.TrimSpace(string(raw)), "%d", &n)
	return n
}

func (r *respawnWait) read(name string, n int) string {
	r.t.Helper()
	raw, err := os.ReadFile(r.path(name, n))
	if err != nil {
		r.t.Fatalf("run %d's %s: %v", n, name, err)
	}
	return string(raw)
}

func (r *respawnWait) childEnd(child, text string, entry int) {
	r.t.Helper()
	sendChildEnd(r.t, r.c, r.addressee, r.task, childPart(r.t, lib.ChildResult{
		ChildTaskID: child, Addressee: "cluster", State: lib.StateCompleted, Text: text, Entry: entry,
	}))
}

func (r *respawnWait) outcome() runOutcome {
	r.t.Helper()
	return waitOutcome(r.t, r.done, 60*time.Second)
}

func (r *respawnWait) result() string {
	return artifactText(foldTask(r.t, r.c, r.addressee, r.task), lib.ArtifactResult)
}

// steerRefusals counts the non-final statuses that refuse a steer.
func (r *respawnWait) steerRefusals() int {
	r.t.Helper()
	n := 0
	for _, env := range replayEvents(r.t, r.url, r.addressee, r.task) {
		if env.Kind != lib.KindStatusUpdate {
			continue
		}
		if s := statusOf(r.t, env); !s.Final && s.Status.Message != nil && strings.HasPrefix(joinParts(s.Status.Message.Parts), "steer refused:") {
			n++
		}
	}
	return n
}

// The hand-off process exits at its turn's result and the task stays open
// with no process alive. The child's end starts a fresh process that resumes
// the conversation (the toy driver's --again <session>) with the delivery as
// its prompt, and that turn's result is the deliverable: the one completed
// final.
func TestAOneTurnPerProcessProfileTaskGetsItsChildsResultOnAFreshProcess(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw1", "task-rw-1", map[int]string{1: "handoff"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	if got := finalStatuses(t, r.url, r.addressee, r.task); len(got) != 0 {
		t.Fatalf("the hand-off process's exit published a final: %+v", got)
	}

	r.childEnd("child-1", "prod has 3 nodes, all Ready.", 0)
	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 2 {
		t.Fatalf("runs = %d, want the hand-off's and the delivery's", n)
	}
	if argv := r.read("argv", 2); !strings.Contains(argv, "--again conv-t") {
		t.Errorf("the delivery's process argv %q doesn't resume the conversation", argv)
	}
	prompt := r.read("prompt", 2)
	for _, want := range []string{"TOY " + strings.SplitN(childDeliveryLead, "\n", 2)[0], "> prod has 3 nodes, all Ready."} {
		if !strings.Contains(prompt, want) {
			t.Errorf("the delivery's prompt lacks %q:\n%s", want, prompt)
		}
	}
	if res := r.result(); res != "answer 2" {
		t.Errorf("result = %q, want the delivery turn's answer", res)
	}
	if f := finalStatuses(t, r.url, r.addressee, r.task); len(f) != 1 || f[0].Status.State != lib.StateCompleted {
		t.Errorf("finals = %+v, want one completed", f)
	}
	if n := r.steerRefusals(); n != 0 {
		t.Errorf("%d steer refusals, want none: the delivery is nobody's steer", n)
	}
}

// Cancel while the task waits with no process alive ends it canceled, and no
// process starts: a child's end after it reaches nothing.
func TestCancelWhileAOneTurnTaskWaitsStartsNoProcess(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw2", "task-rw-2", map[int]string{1: "handoff"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")

	env, err := lib.NewCancelEnvelope(gatewayParty, r.task, r.origin.ContextID, r.origin.CorrelationID, lib.WithTo(lib.Party{Session: r.addressee}))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := r.c.Publish(ctx, lib.TaskInSubject(r.addressee, r.task), env); err != nil {
		t.Fatal(err)
	}
	out := r.outcome()
	if out.res.State != lib.StateCanceled {
		t.Fatalf("run: state=%q err=%v, want canceled", out.res.State, out.err)
	}
	r.childEnd("child-1", "late", 0)
	time.Sleep(childWaitPause)
	if n := r.runs(); n != 1 {
		t.Errorf("runs = %d, want only the hand-off's", n)
	}
}

// The deadline reserve fires while no process is alive: what has arrived (here
// nothing) is delivered on a fresh process ahead of the deadline, naming the
// child that never reported, and that turn's answer is the deliverable.
func TestTheReserveDeliversToAFreshProcessWhileNoneIsAlive(t *testing.T) {
	var deadline time.Duration
	r := startRespawnWait(t, "auditor-rw3", "task-rw-3", map[int]string{1: "handoff"}, nil, func(cfg *Config, _ *toyDriver, _ string) {
		// A budget under twice the reserve's floor: the reserve is half of it.
		cfg.TaskDeadline = 12 * time.Second
		deadline = cfg.TaskDeadline
	})
	start := time.Now()
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")

	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if took := time.Since(start); took >= deadline {
		t.Errorf("the task took %s, past its %s deadline", took, deadline)
	}
	if n := r.runs(); n != 2 {
		t.Fatalf("runs = %d, want the hand-off's and the reserve's delivery", n)
	}
	if prompt := r.read("prompt", 2); !strings.Contains(prompt, "cluster") || !strings.Contains(prompt, "TOY ") {
		t.Errorf("the reserve's delivery prompt %q doesn't name the missing child", prompt)
	}
	if res := r.result(); res != "answer 2" {
		t.Errorf("result = %q, want the delivery turn's answer", res)
	}
}

// A steer that arrives while no process is alive is held, not refused: the
// delivery runs first on a fresh process, then the steer on the next, whose
// result is the deliverable. Neither is refused.
func TestASteerWhileAOneTurnTaskWaitsRunsAfterTheDelivery(t *testing.T) {
	const steer = "also check the staging cluster"
	r := startRespawnWait(t, "auditor-rw4", "task-rw-4", map[int]string{1: "handoff"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")

	publishSteerFor(t, r.c, r.origin, r.addressee, steer)
	time.Sleep(childWaitPause)
	if n := r.runs(); n != 1 {
		t.Fatalf("the steer started a process (runs %d) before the children's results were in", n)
	}
	r.childEnd("child-1", "prod is healthy", 0)
	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 3 {
		t.Fatalf("runs = %d, want the hand-off's, the delivery's and the steer's", n)
	}
	if p := r.read("prompt", 2); !strings.Contains(p, "> prod is healthy") {
		t.Errorf("run 2's prompt %q isn't the delivery", p)
	}
	if p := r.read("prompt", 3); p != "TOY "+steer {
		t.Errorf("run 3's prompt = %q, want the held steer", p)
	}
	if res := r.result(); res != "answer 3" {
		t.Errorf("result = %q, want the steer turn's answer", res)
	}
	if n := r.steerRefusals(); n != 0 {
		t.Errorf("%d steer refusals, want none", n)
	}
}

// With two rounds advertised, the delivery's process delegates again: its
// process exits at its result, the second round's end starts a third process,
// and that answer is the deliverable.
func TestAOneTurnTaskStartsASecondRoundFromItsDeliveryProcess(t *testing.T) {
	part, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "cluster"}}, RoundsMax: 2})
	if err != nil {
		t.Fatal(err)
	}
	r := startRespawnWait(t, "auditor-rw5", "task-rw-5", map[int]string{1: "handoff", 2: "handoff"}, []lib.Part{part}, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	r.childEnd("child-1", "round one", 0)

	waitFileFor(t, r.path("mid", 2), 20*time.Second)
	if reply := askDelegate(t, r.sock, lib.DelegateRequest{Addressee: "cluster", Text: "look closer"}); !reply.OK {
		t.Fatalf("the second round's delegate reply = %+v", reply)
	}
	if err := os.WriteFile(r.path("delegated", 2), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	r.waitRuns(2)
	r.waitExited()
	sendChildEnd(t, r.c, r.addressee, r.task, childPart(t, lib.ChildResult{
		ChildTaskID: "child-2", Addressee: "cluster", State: lib.StateCompleted, Text: "round two", Round: 2,
	}))
	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 3 {
		t.Fatalf("runs = %d, want three", n)
	}
	if p := r.read("prompt", 3); !strings.Contains(p, "> round two") {
		t.Errorf("run 3's prompt %q isn't round two's delivery", p)
	}
	if res := r.result(); res != "answer 3" {
		t.Errorf("result = %q, want the last delivery turn's answer", res)
	}
}

// A delivery turn that can't be prepared ends the task failed, and the
// delivery isn't refused as a steer (it is nobody's message).
func TestAOneTurnDeliveryThatCantBePreparedFailsTheTaskWithNoSteerRefusal(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw6", "task-rw-6", map[int]string{1: "handoff"}, nil, func(cfg *Config, d *toyDriver, dir string) {
		d.prepare = func(int, TurnDirs) error {
			if _, err := os.Stat(filepath.Join(dir, "delegated.1")); err == nil {
				return fmt.Errorf("the turn's directories are gone")
			}
			return nil
		}
	})
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	r.childEnd("child-1", "prod is healthy", 0)
	out := r.outcome()
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v, want failed", out.res.State, out.err)
	}
	if n := r.runs(); n != 1 {
		t.Errorf("runs = %d, want no process for the unprepared turn", n)
	}
	if n := r.steerRefusals(); n != 0 {
		t.Errorf("%d steer refusals, want none: the delivery is nobody's steer", n)
	}
}

// A hand-off process that exits with an error doesn't leave the task waiting:
// it ends failed, as a crashed process ends any task, and no process starts
// for the children's results.
func TestAOneTurnHandOffThatExitsWithAnErrorEndsTheTask(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw7", "task-rw-7", map[int]string{1: "handoff"}, nil, nil)
	if err := os.WriteFile(r.path("exit", 1), []byte("3"), 0o600); err != nil {
		t.Fatal(err)
	}
	waitFileFor(t, r.path("mid", 1), 20*time.Second)
	if reply := askDelegate(t, r.sock, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}); !reply.OK {
		t.Fatalf("delegate reply = %+v", reply)
	}
	if err := os.WriteFile(r.path("delegated", 1), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	out := r.outcome()
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v, want failed", out.res.State, out.err)
	}
	// At once, not after waiting out the children or the reserve.
	if took := time.Since(start); took > 15*time.Second {
		t.Errorf("the task ended %s after its hand-off process failed; it waited on its children", took)
	}
	r.childEnd("child-1", "late", 0)
	time.Sleep(childWaitPause)
	if n := r.runs(); n != 1 {
		t.Errorf("runs = %d, want only the hand-off's", n)
	}
}

// A delivery whose process can't be started (here, the hand-off process
// reported no session to resume) ends the task failed, and the delivery
// isn't refused as a steer.
func TestAOneTurnDeliveryWhoseProcessCantStartFailsTheTaskWithNoSteerRefusal(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw8", "task-rw-8", map[int]string{1: "handoff-nosession"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	r.childEnd("child-1", "prod is healthy", 0)
	out := r.outcome()
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v, want failed", out.res.State, out.err)
	}
	if n := r.runs(); n != 1 {
		t.Errorf("runs = %d, want no second process", n)
	}
	if n := r.steerRefusals(); n != 0 {
		t.Errorf("%d steer refusals, want none: the delivery is nobody's steer", n)
	}
}

// The children report while the hand-off turn is still running: the delivery
// is held for that turn's result, then starts the next process. The hand-off
// process lingers on stdin, so only the adapter's close of it lets the next
// process start.
func TestAOneTurnDeliveryHeldThroughTheHandOffTurnStartsTheNextProcess(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw9", "task-rw-9", map[int]string{1: "handoff-linger"}, nil, nil)
	waitFileFor(t, r.path("mid", 1), 20*time.Second)
	if reply := askDelegate(t, r.sock, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}); !reply.OK {
		t.Fatalf("delegate reply = %+v", reply)
	}
	// The child reports before the hand-off turn ends.
	r.childEnd("child-1", "prod is healthy", 0)
	time.Sleep(childWaitPause)
	if err := os.WriteFile(r.path("delegated", 1), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 2 {
		t.Fatalf("runs = %d, want the hand-off's and the delivery's", n)
	}
	if p := r.read("prompt", 2); !strings.Contains(p, "> prod is healthy") {
		t.Errorf("run 2's prompt %q isn't the delivery", p)
	}
	if res := r.result(); res != "answer 2" {
		t.Errorf("result = %q, want the delivery turn's answer", res)
	}
}

// A refusal of the delegation (nothing was minted) while no process is alive
// ends the wait: the refusal is delivered on a fresh process, whose answer is
// the deliverable.
func TestARefusalWhileAOneTurnTaskWaitsIsDeliveredOnAFreshProcess(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw10", "task-rw-10", map[int]string{1: "handoff"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	part, err := lib.DelegationRefusalPart(lib.DelegationRefusal{Text: "cluster isn't reachable from here"})
	if err != nil {
		t.Fatal(err)
	}
	sendChildEnd(t, r.c, r.addressee, r.task, part)
	out := r.outcome()
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 2 {
		t.Fatalf("runs = %d, want two", n)
	}
	if p := r.read("prompt", 2); !strings.Contains(p, "cluster isn't reachable from here") {
		t.Errorf("run 2's prompt %q doesn't carry the refusal", p)
	}
}

// A delegate call that reaches the socket while no process is alive (a
// late one) is refused: the task is waiting on its children.
func TestALateDelegateCallWhileAOneTurnTaskWaitsIsRefused(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw11", "task-rw-11", map[int]string{1: "handoff"}, nil, nil)
	r.handOff(1, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}, "waiting on 1 delegated task")
	if reply := askDelegate(t, r.sock, lib.DelegateRequest{Addressee: "cluster", Text: "again"}); reply.OK {
		t.Fatalf("a delegate call with no process alive was accepted: %+v", reply)
	}
	r.childEnd("child-1", "prod is healthy", 0)
	if out := r.outcome(); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := r.runs(); n != 2 {
		t.Errorf("runs = %d, want two", n)
	}
}

// A hand-off process that exits cleanly without its turn's result doesn't
// leave the task waiting on its children: it ends failed at once, as a
// process that stops before answering ends any task.
func TestAOneTurnHandOffThatExitsWithNoResultEndsTheTaskAtOnce(t *testing.T) {
	r := startRespawnWait(t, "auditor-rw12", "task-rw-12", map[int]string{1: "handoff-noresult"}, nil, nil)
	waitFileFor(t, r.path("mid", 1), 20*time.Second)
	if reply := askDelegate(t, r.sock, lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}); !reply.OK {
		t.Fatalf("delegate reply = %+v", reply)
	}
	if err := os.WriteFile(r.path("delegated", 1), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	out := r.outcome()
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v, want failed", out.res.State, out.err)
	}
	if took := time.Since(start); took > 15*time.Second {
		t.Errorf("the task ended %s after its hand-off process stopped with no result; it waited on its children", took)
	}
	if n := r.runs(); n != 1 {
		t.Errorf("runs = %d, want only the hand-off's", n)
	}
}
