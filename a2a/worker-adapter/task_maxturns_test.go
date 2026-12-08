package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// envelopeBudget is the max_turns of the envelope d writes.
func envelopeBudget(t *testing.T, d Driver) int {
	t.Helper()
	b, err := d.EncodeUser("hi")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	return env.MaxTurns
}

// A task's own cap is applied below the worker's budget and never above it,
// and a cap of zero is none: it never makes the budget zero, which the
// envelope reads as no cap (#8121).
func TestATasksMaxTurnsLowersTheWorkersBudgetAndNeverRaisesIt(t *testing.T) {
	budget20 := WithMaxTurns(newCoreAgentDriver(), 20)
	for _, c := range []struct {
		name  string
		d     Driver
		asked int32
		want  int
	}{
		{"lower", budget20, 5, 5},
		{"equal", budget20, 20, 20},
		{"higher keeps the budget", budget20, 50, 20},
		{"none keeps the budget", budget20, 0, 20},
		{"a negative is none", budget20, -3, 20},
		{"no worker budget takes the task's", newCoreAgentDriver(), 7, 7},
		{"neither is none", newCoreAgentDriver(), 0, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := envelopeBudget(t, taskTurnBudget(c.d, c.asked, nil, "task-x")); got != c.want {
				t.Errorf("max_turns %d, want %d", got, c.want)
			}
		})
	}
	// The worker's own driver is left as it was: the cap is the task's copy.
	_ = taskTurnBudget(budget20, 5, nil, "task-x")
	if got := envelopeBudget(t, budget20); got != 20 {
		t.Errorf("the worker's driver became %d after a task's cap", got)
	}
	if got := taskTurnBudget(agyDriver{}, 5, nil, "task-x"); got != (agyDriver{}) {
		t.Errorf("a non-core-agent driver changed: %#v", got)
	}
}

// maxTurnsSubmission is a profile submission whose taskParameters part
// carries maxTurns n and no parameters, as the gateway writes a schedule's.
func maxTurnsSubmission(t *testing.T, task string, n int32) *lib.Envelope {
	t.Helper()
	parts := []lib.Part{{Kind: "text", Text: "look"}}
	if n != 0 {
		p, err := lib.TaskParametersPart(lib.TaskParameters{MaxTurns: n})
		if err != nil {
			t.Fatal(err)
		}
		parts = append(parts, p)
	}
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: parts, MessageID: "msg-" + task, TaskID: task, ContextID: "ctx-" + task})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, task, "ctx-"+task, "corr-"+task, payload, lib.WithTo(lib.Party{Session: pwProfile}))
	if err != nil {
		t.Fatal(err)
	}
	return env
}

func TestTaskMaxTurnsReadsTheSubmissionsPart(t *testing.T) {
	if got := taskMaxTurns(maxTurnsSubmission(t, "task-m1", 9)); got != 9 {
		t.Errorf("taskMaxTurns = %d, want 9", got)
	}
	if got := taskMaxTurns(maxTurnsSubmission(t, "task-m2", 0)); got != 0 {
		t.Errorf("a submission without the part gave %d", got)
	}
	if got := taskMaxTurns(profileSubmission(t, "task-m3", "look", map[string]string{"cluster": "c1"})); got != 0 {
		t.Errorf("a part without maxTurns gave %d", got)
	}
}

// End to end, on a core-agent profile worker whose budget is 20: each
// dispatched task's envelope carries that task's cap, applied below the
// budget, and the next task starts again from the budget, so one task's cap
// never carries into the next.
func TestADispatchedTasksMaxTurnsReachesItsEnvelope(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	root := t.TempDir()
	harness := stub(t, fmt.Sprintf(`
root=%q
n=$(( $(cat "$root/runs" 2>/dev/null || echo 0) + 1 )); echo $n > "$root/runs"
read first || exit 1
printf '%%s\n' "$first" > "$root/envelope.$n"
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"result","text":"ok"}'
`, root))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, url, harness)
	cfg.Driver = WithMaxTurns(NewCoreAgentDriver(coreagentwire.Policy{}, nil), 20)
	ln, addr := readyListener(t)
	go func() {
		_ = RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
			Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
			PersonaDir: "../../agents/cluster/persona", Harness: persona.CoreAgent,
			Relay: parityRelay, Workdir: "/scratch",
		})
	}()
	waitReady(t, addr)

	for i, c := range []struct {
		asked int32
		want  int
	}{{5, 5}, {50, 20}, {0, 20}} {
		task := fmt.Sprintf("task-maxturns-%d", i+1)
		d.offer(task, maxTurnsSubmission(t, task, c.asked), 5)
		if a := d.nextAccept(5 * time.Second); a.TaskID != task || !a.Accepted {
			t.Fatalf("%s: answer %+v, want an accept", task, a)
		}
		d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
		if _, final := drainLeases(d, task, 20*time.Second); !final {
			t.Fatalf("%s: no final renewal", task)
		}
		raw, err := os.ReadFile(filepath.Join(root, fmt.Sprintf("envelope.%d", i+1)))
		if err != nil {
			t.Fatal(err)
		}
		var env coreagentwire.Envelope
		if err := json.Unmarshal(raw, &env); err != nil {
			t.Fatalf("envelope %q: %v", raw, err)
		}
		if env.MaxTurns != c.want {
			t.Errorf("%s (asked %d): max_turns %d, want %d", task, c.asked, env.MaxTurns, c.want)
		}
	}
}

// A task's cap is in every envelope of the task, not only the first: core-agent
// runs one turn per process, and a held steer's turn runs on a fresh process
// started from the task's driver, so its envelope carries the cap too.
func TestATasksMaxTurnsIsInARespawnedProcesssEnvelope(t *testing.T) {
	dir := t.TempDir()
	harness := stub(t, fmt.Sprintf(`
dir=%q
n=$(( $(cat "$dir/runs" 2>/dev/null || echo 0) + 1 )); echo $n > "$dir/runs"
read -r envelope || exit 1
printf '%%s\n' "$envelope" > "$dir/envelope.$n"
echo '{"type":"init","session":"ca-1","model":"m"}'
echo "{\"type\":\"event\",\"event\":{\"turn\":$n}}"
echo 1 > "$dir/turn.$n"
i=0; while [ ! -e "$dir/steer-sent" ] && [ $i -lt 400 ]; do sleep 0.05; i=$((i+1)); done
echo "{\"type\":\"result\",\"text\":\"done $n\"}"
while read -r more; do :; done
exit 0
`, dir))
	url := startServer(t)
	c := testClient(t, url)
	session, taskID := "chat-ca-maxturns", "task-ca-maxturns"
	origin := submit(t, c, session, taskID, "start")
	cfg := adapterConfig(url, taskID, session, harness)
	// As profileWorker.start sets it for a task that asked for 5 on a
	// worker whose budget is 20.
	cfg.Driver = taskTurnBudget(WithMaxTurns(newCoreAgentDriver(), 20), 5, nil, taskID)
	useRespawnScope(t)
	done := runAdapter(context.Background(), cfg)
	waitFileFor(t, filepath.Join(dir, "turn.1"), 10*time.Second)
	publishSteerFor(t, c, origin, session, respawnSteer)
	time.Sleep(300 * time.Millisecond)
	if err := os.WriteFile(filepath.Join(dir, "steer-sent"), []byte("1"), 0o644); err != nil {
		t.Fatal(err)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	if b, _ := os.ReadFile(filepath.Join(dir, "runs")); strings.TrimSpace(string(b)) != "2" {
		t.Fatalf("%s processes ran; want 2", strings.TrimSpace(string(b)))
	}
	for n := 1; n <= 2; n++ {
		raw, _ := os.ReadFile(filepath.Join(dir, fmt.Sprintf("envelope.%d", n)))
		var env coreagentwire.Envelope
		if err := json.Unmarshal(raw, &env); err != nil {
			t.Fatalf("envelope %d %q: %v", n, raw, err)
		}
		if env.MaxTurns != 5 {
			t.Errorf("process %d's envelope carries max_turns %d, want the task's 5", n, env.MaxTurns)
		}
	}
}

// A task asking for more than the worker's budget keeps the budget, and the
// worker says so on its log with the task, what it asked and the budget;
// a task asking for less, or for none, says nothing (#8659).
func TestATasksCapAboveTheBudgetIsLogged(t *testing.T) {
	var buf bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&buf, nil))
	budget20 := WithMaxTurns(newCoreAgentDriver(), 20)

	_ = taskTurnBudget(budget20, 50, log, "task-over")
	var line map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(buf.Bytes()), &line); err != nil {
		t.Fatalf("log %q: %v", buf.String(), err)
	}
	if line["msg"] != "the task asked for more model turns than the worker's budget; the budget stands" ||
		line["task"] != "task-over" || line["asked"] != float64(50) || line["budget"] != float64(20) || line["level"] != "INFO" {
		t.Errorf("log line %v", line)
	}

	buf.Reset()
	_ = taskTurnBudget(budget20, 5, log, "task-under")
	_ = taskTurnBudget(budget20, 0, log, "task-none")
	_ = taskTurnBudget(budget20, 20, log, "task-equal")
	if buf.Len() != 0 {
		t.Errorf("a cap at or below the budget, or none, logged %q", buf.String())
	}
}
