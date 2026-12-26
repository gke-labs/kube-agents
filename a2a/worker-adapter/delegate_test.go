package workeradapter

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// delegateSock is a socket path short enough for macOS's 104-byte sun_path:
// t.TempDir() under $TMPDIR plus a test name is over it.
func delegateSock(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "d")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	return filepath.Join(dir, "d.sock")
}

// askDelegate plays the MCP subcommand's half: dial, one request, one reply.
// It retries the dial because the listener comes up inside Run.
func askDelegate(t *testing.T, sock string, req lib.DelegateRequest) delegateReply {
	t.Helper()
	var c net.Conn
	var err error
	deadline := time.Now().Add(waitDeadline)
	for {
		c, err = net.Dial("unix", sock)
		if err == nil || time.Now().After(deadline) {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("dial %s: %v", sock, err)
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(delegateExchangeTimeout))
	if err := json.NewEncoder(c).Encode(req); err != nil {
		t.Fatal(err)
	}
	var reply delegateReply
	if err := json.NewDecoder(c).Decode(&reply); err != nil {
		t.Fatalf("reading the adapter's reply: %v", err)
	}
	return reply
}

// TestADelegateCallPublishesTheArtifactAndEndsTheTurn: while the harness is
// still mid-turn, a request on the socket produces the reserved artifact with
// one data part and the turn completes with the one-line result. The harness
// prints a result of its own after the call, and it is not the deliverable.
//
// The stub ignores SIGTERM, so it lives until the SIGKILL KillGrace after the
// delegation: that keeps the supervise loop open for the second request, and
// a TaskDeadline well past the wait proves the turn ended on the kill, not on
// the deadline.
func TestADelegateCallPublishesTheArtifactAndEndsTheTurn(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del", "task-del-1"
	submit(t, c, session, taskID, "find out how the fleet is")
	sock := delegateSock(t)
	armed := filepath.Join(filepath.Dir(sock), "armed")
	harness := stub(t, `
trap '' TERM
touch `+armed+`
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
echo '{"type":"text","text":"I will ask the platform agent."}'
read -t 30 line || true
echo '{"type":"result","text":"late result nobody should see"}'
sleep 60
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	cfg.KillGrace = 5 * time.Second
	done := runAdapter(context.Background(), cfg)
	// The reply path ends the harness with SIGTERM; the first request waits
	// for the stub to have ignored it (waitPath says why).
	waitPath(t, armed, "the stub never armed its TERM trap")

	reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "how is the fleet?"})
	if !reply.OK {
		t.Fatalf("refused: %+v", reply)
	}
	second := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "again"})
	if second.OK || !strings.Contains(second.Message, "already delegated") {
		t.Fatalf("a second request in one turn: %+v", second)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	del := task.Artifact(lib.ArtifactDelegate)
	if del == nil || len(del.Parts) != 1 || del.Parts[0].Kind != "data" {
		t.Fatalf("delegate artifact = %+v", del)
	}
	var got lib.DelegateRequest
	if err := json.Unmarshal(del.Parts[0].Data, &got); err != nil || got.Addressee != "platform" || got.Text != "how is the fleet?" {
		t.Fatalf("data part = %s (%v)", del.Parts[0].Data, err)
	}
	if r := artifactText(task, lib.ArtifactResult); r != "delegated to platform" {
		t.Fatalf("result = %q", r)
	}
}

func TestADelegateCallIsRefusedOverTheTextCap(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del2", "task-del-2"
	submit(t, c, session, taskID, "x")
	sock := delegateSock(t)
	harness := stub(t, `
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
read -t 8 line || true
echo '{"type":"result","text":"normal result"}'
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	done := runAdapter(context.Background(), cfg)

	reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: strings.Repeat("x", lib.DelegateTextCap+1)})
	if reply.OK || !strings.Contains(reply.Message, "too long") {
		t.Fatalf("reply = %+v", reply)
	}
	if empty := askDelegate(t, sock, lib.DelegateRequest{Addressee: " ", Text: "y"}); empty.OK {
		t.Fatalf("empty addressee accepted: %+v", empty)
	}
	if empty := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: ""}); empty.OK {
		t.Fatalf("empty text accepted: %+v", empty)
	}
	// The turn continues: the harness's own result is the deliverable.
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if task.Artifact(lib.ArtifactDelegate) != nil {
		t.Fatal("a refused request published an artifact")
	}
	if r := artifactText(task, lib.ArtifactResult); r != "normal result" {
		t.Fatalf("result = %q", r)
	}
}

// A model's turn is the only one this adapter serves a delegation for, and a
// model names an agent and text: a request naming a script (#8282), with
// text or without, is refused here and publishes nothing, before the gateway
// would refuse it too.
func TestADelegateCallNamingAScriptIsRefusedAndPublishesNothing(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del-script", "task-del-script"
	submit(t, c, session, taskID, "x")
	sock := delegateSock(t)
	harness := stub(t, `
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
read -t 8 line || true
echo '{"type":"result","text":"normal result"}'
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	done := runAdapter(context.Background(), cfg)

	for _, req := range []lib.DelegateRequest{
		{Addressee: "cluster", Text: "scan it", Script: "stall-scan"},
		{Addressee: "cluster", Script: "stall-scan"},
	} {
		if reply := askDelegate(t, sock, req); reply.OK || reply.Message != refuseDelegateScript {
			t.Fatalf("request %+v: reply %+v, want refused %q", req, reply, refuseDelegateScript)
		}
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if task.Artifact(lib.ArtifactDelegate) != nil {
		t.Fatal("a request naming a script published an artifact")
	}
}

// TestTheListenerCreatesTheSocketsDirectory: a host running the adapter by
// hand has no /scratch, and the default socket lives there. The listener
// creates the missing directory, private, rather than failing the turn.
// Kept under delegateSock's short root for macOS's sun_path limit.
func TestTheListenerCreatesTheSocketsDirectory(t *testing.T) {
	sock := filepath.Join(filepath.Dir(delegateSock(t)), "missing", "d.sock")
	ch, stop, err := startDelegateListener(sock, nil)
	if err != nil {
		t.Fatalf("listen under a directory that did not exist: %v", err)
	}
	defer stop()
	if ch == nil {
		t.Fatal("no ask channel")
	}
	info, err := os.Stat(filepath.Dir(sock))
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0o700 {
		t.Fatalf("socket directory: %v %v", info, err)
	}
	c, err := net.Dial("unix", sock)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	_ = c.Close()
}

func TestNoSocketConfiguredMeansNoListener(t *testing.T) {
	ch, stop, err := startDelegateListener(Config{}.DelegateSocket, nil)
	if err != nil || ch != nil || stop == nil {
		t.Fatalf("empty path: ch=%v err=%v", ch, err)
	}
	stop()
}

// TestADelegateCallAfterCancelIsRefused: once cancel has reached supervise,
// the turn is over even though the harness is still dying. A delegate call in
// that window must not publish a child request, nor turn the canceled task
// into a completed one. The stub traps TERM and records it, so the test knows
// cancel has been acted on, and lives until the SIGKILL KillGrace later.
func TestADelegateCallAfterCancelIsRefused(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del3", "task-del-3"
	origin := submit(t, c, session, taskID, "find out how the fleet is")
	sock := delegateSock(t)
	marker := filepath.Join(filepath.Dir(sock), "termed")
	armed := filepath.Join(filepath.Dir(sock), "armed")
	harness := stub(t, `
trap 'touch `+marker+`' TERM
touch `+armed+`
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
while true; do sleep 1; done
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	cfg.KillGrace = 10 * time.Second
	done := runAdapter(context.Background(), cfg)
	waitState(t, c, session, taskID, lib.StateWorking)
	waitPath(t, armed, "the stub never armed its TERM trap")

	env, err := lib.NewCancelEnvelope(gatewayParty, taskID, origin.ContextID, origin.CorrelationID,
		lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("cancel envelope: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(session, taskID), env); err != nil {
		t.Fatalf("publish cancel: %v", err)
	}
	waitPath(t, marker, "harness never received SIGTERM")

	reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "how is the fleet?"})
	if reply.OK || !strings.Contains(reply.Message, "already ended") {
		t.Fatalf("delegate after cancel: %+v", reply)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCanceled {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	assertNoDelegateArtifact(t, url, session, taskID)
}

// assertNoDelegateArtifact fails if the task's stream carries a delegate
// artifact.
func assertNoDelegateArtifact(t *testing.T, url, session, taskID string) {
	t.Helper()
	for _, ev := range replayEvents(t, url, session, taskID) {
		if ev.Kind != lib.KindArtifactUpdate {
			continue
		}
		var u lib.ArtifactUpdate
		if err := json.Unmarshal(ev.Payload, &u); err != nil {
			t.Fatalf("artifact payload: %v", err)
		}
		if u.Artifact.Name == lib.ArtifactDelegate {
			t.Fatalf("a delegate artifact was published after the turn ended: %s", ev.Payload)
		}
	}
}

// TestADelegateCallAfterTheDeadlineIsRefused: the deadline ends the turn when
// it fires, as cancel does, even though the harness is still dying. A
// delegate call in that window must not publish a child request, nor turn
// the deadline-exceeded task into a completed one. The stub traps TERM and
// records it, so the test knows the deadline has been acted on, and lives
// until the SIGKILL KillGrace later.
func TestADelegateCallAfterTheDeadlineIsRefused(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del5", "task-del-5"
	submit(t, c, session, taskID, "find out how the fleet is")
	sock := delegateSock(t)
	marker := filepath.Join(filepath.Dir(sock), "termed")
	harness := stub(t, `
trap 'touch `+marker+`' TERM
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
while true; do sleep 1; done
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Second
	cfg.KillGrace = 10 * time.Second
	done := runAdapter(context.Background(), cfg)

	waitPath(t, marker, "harness never received SIGTERM from the deadline")

	reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "how is the fleet?"})
	if reply.OK || !strings.Contains(reply.Message, "already ended") {
		t.Fatalf("delegate after the deadline: %+v", reply)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if task.State != lib.StateFailed || finalText(task) != "reason: deadline-exceeded" {
		t.Fatalf("terminal = %q (%s), want failed with reason: deadline-exceeded", task.State, finalText(task))
	}
	assertNoDelegateArtifact(t, url, session, taskID)
}

// TestAnEvictionAfterADelegateCallCompletesTheTurn: once a delegate request is
// published the turn's deliverable is decided, and the pod can be taken away
// before the harness has died -- the gateway retires the delegating
// incarnation when a fast child (one the executor refuses on receipt) wakes
// the session. The kubelet's SIGTERM then lands in supervise while the stub,
// which ignores TERM, is still inside KillGrace. The turn ends completed
// with the delegated result, not failed worker-evicted.
func TestAnEvictionAfterADelegateCallCompletesTheTurn(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-del4", "task-del-4"
	submit(t, c, session, taskID, "find out how the fleet is")
	sock := delegateSock(t)
	armed := filepath.Join(filepath.Dir(sock), "armed")
	harness := stub(t, `
trap '' TERM
touch `+armed+`
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
sleep 120
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	cfg.KillGrace = time.Minute
	ctx, evict := context.WithCancel(context.Background())
	defer evict()
	done := runAdapter(ctx, cfg)
	// The delegation's SIGTERM must find the trap armed, or the stub dies and
	// the turn completes without ever reaching the eviction branch under test.
	waitPath(t, armed, "the stub never armed its TERM trap")

	if reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "how is the fleet?"}); !reply.OK {
		t.Fatalf("refused: %+v", reply)
	}
	evict()
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted || out.res.Evicted {
		t.Fatalf("run: %+v err=%v", out.res, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if task.State != lib.StateCompleted {
		t.Fatalf("terminal = %q (%s)", task.State, finalText(task))
	}
	if r := artifactText(task, lib.ArtifactResult); r != "delegated to platform" {
		t.Fatalf("result = %q", r)
	}
}

func finalText(task *lib.Task) string {
	if task.FinalMessage == nil || len(task.FinalMessage.Parts) == 0 {
		return ""
	}
	return task.FinalMessage.Parts[0].Text
}

// The gateway reads a delegate request's parameters and holds them to the
// target profile's card, so the adapter passes them on, refusing only a set
// that breaks the bounds every reader holds (lib.ValidateTaskParameters).
func TestValidateDelegatePassesParametersWithinTheBounds(t *testing.T) {
	plain := lib.DelegateRequest{Addressee: "cluster", Text: "check web-1"}
	if got := validateDelegate(plain); got != "" {
		t.Fatalf("a request without parameters was refused: %s", got)
	}
	with := plain
	with.Parameters = map[string]string{"project": "p1", "location": "us-east1", "cluster": "web-1"}
	if got := validateDelegate(with); got != "" {
		t.Fatalf("a request with parameters was refused: %s", got)
	}
	for _, bad := range []map[string]string{
		{"cluster": "a/b"},    // would split the verifier's resource path
		{"Cluster": "web-1"},  // not a lower-case identifier
		{"cluster": "--kube"}, // reads as a flag
	} {
		req := plain
		req.Parameters = bad
		if got := validateDelegate(req); got == "" {
			t.Fatalf("parameters %v passed the adapter", bad)
		}
	}
}

// platform takes its target from the text and the gateway carries parameters
// only on a profile route, so a set sent to platform is refused in the turn
// rather than dropped.
func TestValidateDelegateRefusesParametersForPlatform(t *testing.T) {
	req := lib.DelegateRequest{Addressee: "platform", Text: "check web-1", Parameters: map[string]string{"cluster": "web-1"}}
	if got := validateDelegate(req); !strings.Contains(got, "platform takes no parameters") {
		t.Fatalf("parameters for platform: %q, want a refusal naming why", got)
	}
	req.Parameters = nil
	if got := validateDelegate(req); got != "" {
		t.Fatalf("a plain platform delegation was refused: %s", got)
	}
}

// A batch is checked against the width the turn advertised, and each entry
// as a single request is; the single shape is checked as it always was,
// whatever the width.
func TestValidateDelegateForHoldsABatchToTheWidth(t *testing.T) {
	entry := lib.DelegateTask{Addressee: "cluster", Text: "look", Parameters: map[string]string{"cluster": "dev"}}
	batch := func(n int) lib.DelegateRequest {
		r := lib.DelegateRequest{Tasks: make([]lib.DelegateTask, n)}
		for i := range r.Tasks {
			r.Tasks[i] = entry
		}
		return r
	}
	for name, tc := range map[string]struct {
		req   lib.DelegateRequest
		width int
		want  string
	}{
		"single at width one":              {req: lib.DelegateRequest{Addressee: "platform", Text: "x"}, width: 1},
		"single at width four":             {req: lib.DelegateRequest{Addressee: "platform", Text: "x"}, width: 4},
		"a batch at the width":             {req: batch(4), width: 4},
		"a batch of one":                   {req: batch(1), width: 4},
		"a batch over the width":           {req: batch(5), width: 4, want: "5 tasks; this conversation may hand out at most 4"},
		"a batch with no width":            {req: batch(2), width: 1, want: "one task per call"},
		"both shapes":                      {req: lib.DelegateRequest{Addressee: "platform", Text: "x", Tasks: []lib.DelegateTask{entry}}, width: 4, want: "not both"},
		"an empty batch":                   {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{}}, width: 4, want: "empty"},
		"an entry over the text cap":       {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{entry, {Addressee: "cluster", Text: strings.Repeat("x", lib.DelegateTextCap+1)}}}, width: 4, want: "task 2: text is too long"},
		"an entry with no addressee":       {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{entry, {Text: "y"}}}, width: 4, want: "task 2: addressee is required"},
		"platform parameters inside":       {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{entry, {Addressee: "platform", Text: "y", Parameters: map[string]string{"cluster": "dev"}}}}, width: 4, want: "task 2: platform takes no parameters"},
		"a batch no reader takes":          {req: batch(lib.DelegateBatchReadMax + 1), width: 4, want: "at most 4"},
		"an entry naming a script":         {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{entry, {Addressee: "cluster", Text: "y", Script: "stall-scan"}}}, width: 4, want: "task 2: " + refuseDelegateScript},
		"a script entry with no text":      {req: lib.DelegateRequest{Tasks: []lib.DelegateTask{{Addressee: "cluster", Script: "stall-scan"}}}, width: 4, want: "task 1: " + refuseDelegateScript},
		"a script beside the tasks":        {req: lib.DelegateRequest{Script: "stall-scan", Tasks: []lib.DelegateTask{entry}}, width: 4, want: "not both"},
		"a single request naming a script": {req: lib.DelegateRequest{Addressee: "cluster", Text: "y", Script: "stall-scan"}, width: 4, want: refuseDelegateScript},
	} {
		t.Run(name, func(t *testing.T) {
			got := validateDelegateFor(tc.req, tc.width)
			if tc.want == "" {
				if got != "" {
					t.Fatalf("refused: %s", got)
				}
				return
			}
			if !strings.Contains(got, tc.want) {
				t.Fatalf("refusal %q, want one containing %q", got, tc.want)
			}
		})
	}
}

// Through the adapter's run: a turn whose targets advertise width 2 refuses a
// batch of 3 without publishing and stays open, then takes a batch of 2 as
// one artifact and ends the turn on it.
func TestADelegateBatchIsHeldToTheTurnsWidth(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-test-batch", "task-batch-1"
	part, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "platform"}, {Name: "cluster"}}, WidthMax: 2})
	if err != nil {
		t.Fatal(err)
	}
	submitWithParts(t, c, session, taskID, "check three clusters", part)
	sock := delegateSock(t)
	armed := filepath.Join(filepath.Dir(sock), "armed")
	harness := stub(t, `
trap '' TERM
touch `+armed+`
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
read -t 30 line || true
sleep 60
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	cfg.KillGrace = 5 * time.Second
	done := runAdapter(context.Background(), cfg)
	waitPath(t, armed, "the stub never armed its TERM trap")

	entry := func(cluster string) lib.DelegateTask {
		return lib.DelegateTask{Addressee: "cluster", Text: "look at " + cluster, Parameters: map[string]string{"cluster": cluster}}
	}
	wide := askDelegate(t, sock, lib.DelegateRequest{Tasks: []lib.DelegateTask{entry("a"), entry("b"), entry("c")}})
	if wide.OK || !strings.Contains(wide.Message, "at most 2") {
		t.Fatalf("a batch over the width: %+v", wide)
	}
	reply := askDelegate(t, sock, lib.DelegateRequest{Tasks: []lib.DelegateTask{entry("a"), entry("b")}})
	if !reply.OK || !strings.Contains(reply.Message, "2 tasks") {
		t.Fatalf("a batch at the width: %+v", reply)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	del := task.Artifact(lib.ArtifactDelegate)
	if del == nil || len(del.Parts) != 1 {
		t.Fatalf("delegate artifact = %+v", del)
	}
	var got lib.DelegateRequest
	if err := json.Unmarshal(del.Parts[0].Data, &got); err != nil || len(got.Tasks) != 2 || got.Tasks[1].Parameters["cluster"] != "b" {
		t.Fatalf("data part = %s (%v)", del.Parts[0].Data, err)
	}
	if r := artifactText(task, lib.ArtifactResult); !strings.HasPrefix(r, "delegated 2 tasks") {
		t.Fatalf("result = %q", r)
	}
}

// TestTheHandOffLineNamesTheTrimmedAddressee: the hand-off text names each
// addressee as the gateway dispatches it, trimmed, so the gateway's exact
// match that holds the bare line back (#8908) holds for a padded one too.
func TestTheHandOffLineNamesTheTrimmedAddressee(t *testing.T) {
	if got := delegatedTo(lib.DelegateRequest{Addressee: " platform ", Text: "x"}); got != "delegated to platform" {
		t.Errorf("single: %q", got)
	}
	batch := lib.DelegateRequest{Tasks: []lib.DelegateTask{{Addressee: " cluster ", Text: "a"}, {Addressee: "cluster", Text: "b"}, {Addressee: "tse ", Text: "c"}}}
	if got := delegatedTo(batch); got != "delegated 3 tasks to cluster, tse" {
		t.Errorf("batch: %q", got)
	}
}
