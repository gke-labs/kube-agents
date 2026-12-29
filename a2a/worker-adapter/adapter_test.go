package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// replayTimeout bounds one replayEvents read of a task's committed events.
// replayPullExpiry and replayPullHeartbeat configure sub-second missing-
// heartbeat detection on the ordered consumer's pull subscription so a
// transient cross-route 503 triggers ErrNoHeartbeat and consumer reset in 1s
// instead of waiting 2*5s past replayTimeout.
const (
	replayTimeout       = 10 * time.Second
	replayPullExpiry    = time.Second
	replayPullHeartbeat = 500 * time.Millisecond
)

// replayStreamHorizonHook, when set by a test, supplies the committed subject
// count and sequence horizon in place of stream.Info so a test can hold the
// consumer's replica behind the leader's horizon until the pull is parked.
var replayStreamHorizonHook func(subject string) (want int, lastSeq uint64, ok bool)

// The suite proves the adapter's half of the lifecycle conformance
// assertions against a real embedded JetStream server and a stub harness
// that speaks the stream-json contract: 9 (first event submitted), 10 (one
// final, nothing after it), 12 (follow-up during working delivered, no
// state change), 13 (cancel always ends in a terminal), 14/15 (correlation
// verbatim), 18 (completed carries result), and 21 (a steer reaches the
// harness stdin exactly once, including under redelivery - the assertion
// whose executable test the payload spec assigns to the worker adapter).

var testPort atomic.Int64

func init() { testPort.Store(26222) }

// The steer tests' stub keeps its first turn open until the test has
// published the steer, then for a quiet spell.
//
// steerArrivalWait is how long it waits for the test's mark. It is a
// ceiling, not a window: a passing run moves on the moment the mark lands, so
// the value only decides how long a genuine loss takes to report. A fixed
// window measured from the opening prompt flaked on slow runners.
//
// steerDuplicateDrain is the quiet spell after the mark, during which every
// delivery of the steer (a duplicate, or one behind a consumer rebuild in
// TestSteerSurvivesTheInConsumerBeingDropped) reaches the adapter while the
// turn runs, so a duplicate would start a turn of its own and be counted.
// That is what lets "turns=2 steers=1" mean exactly once.
//
// steerTaskDeadline replaces adapterConfig's TaskDeadline in those tests: the
// stub may legitimately run for steerArrivalWait plus steerDuplicateDrain,
// and a deadline under that would kill it before it reports.
const (
	steerArrivalWait    = 30 * time.Second
	steerDuplicateDrain = 5 * time.Second
	steerTaskDeadline   = steerArrivalWait + steerDuplicateDrain + 15*time.Second
)

func startServerOpt(t *testing.T, withVerifier bool) string {
	t.Helper()
	return startServerSized(t, withVerifier, 0)
}

// startServerSized is startServerOpt with the bus's max message size set
// (0 keeps the server's default).
func startServerSized(t *testing.T, withVerifier bool, maxPayload int32) string {
	t.Helper()
	opts := &server.Options{
		Host:       "127.0.0.1",
		Port:       int(testPort.Add(1)),
		JetStream:  true,
		StoreDir:   t.TempDir(),
		NoLog:      true,
		NoSigs:     true,
		MaxPayload: maxPayload,
	}
	s, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)

	url := fmt.Sprintf("nats://127.0.0.1:%d", opts.Port)
	provisionBus(t, url, withVerifier)
	return url
}

// provisionBus makes the streams and buckets the operator provisions on the
// server at url, and starts the verifier when withVerifier is set.
func provisionBus(t *testing.T, url string, withVerifier bool) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("provision connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("provision jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{
		Name:      lib.TasksStream,
		Subjects:  []string{"a2a.tasks.>"},
		Retention: jetstream.LimitsPolicy,
		MaxAge:    72 * time.Hour,
	}); err != nil {
		t.Fatalf("provision TASKS: %v", err)
	}
	// `nats kv add cap`, history 1, the way the operator's provision Job
	// makes it. Every test in this package now runs against a real
	// capability: the executor's check is on by default here because it is
	// on by default in the pod, and a suite that switched it off would
	// prove the harness works and nothing about the control.
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1}); err != nil {
		t.Fatalf("provision cap: %v", err)
	}
	if withVerifier {
		startVerifier(t, url)
	}
}

// startServer is the harness every test uses: a bus with the streams and
// buckets the operator provisions, and the verifier running.
func startServer(t *testing.T) string { return startServerOpt(t, true) }

// startServerNoVerifier is the outage: everything provisioned, nothing
// answering on the verify subject.
func startServerNoVerifier(t *testing.T) string { return startServerOpt(t, false) }

// startVerifier runs the real verifier service against the test server: the
// same Service the verifier Deployment runs, resolving out of the same bucket.
// Not a stub — a stub would answer "allowed" for chains that do not exist.
func startVerifier(t *testing.T, url string) {
	t.Helper()
	nc, err := nats.Connect(url, nats.Name("cap-verifier-test"))
	if err != nil {
		t.Fatalf("verifier connect: %v", err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("verifier jetstream: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	store, err := capability.NewStore(ctx, js)
	if err != nil {
		t.Fatalf("verifier store: %v", err)
	}
	svc := &capability.Service{Resolver: &capability.Resolver{Store: store}, Log: slog.Default()}
	sub, err := svc.Subscribe(ctx, nc)
	if err != nil {
		t.Fatalf("verifier subscribe: %v", err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
}

// mintFor writes the root capability the gateway would have minted for this
// task, naming the addressee as its delegate, and returns the reference.
func mintFor(t *testing.T, c *lib.Client, taskID, addressee string) capability.Ref {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	ref, err := capability.NewMinter(c.JetStream()).Mint(ctx, taskID, capability.Entry{
		Tier:     capability.TierDeveloperTeam,
		Scope:    capability.NamespaceScope(""),
		Delegate: addressee,
	})
	if err != nil {
		t.Fatalf("mint %s for %s: %v", taskID, addressee, err)
	}
	return ref
}

// authorityFor renders the authority block the gateway puts on a submission.
// Only `grants` matters to the executor; the advisory halves are omitted
// because nothing in this package reads them.
func authorityFor(t *testing.T, ref capability.Ref) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(map[string]any{
		"grants": map[string]any{"capability": ref},
	})
	if err != nil {
		t.Fatalf("authority: %v", err)
	}
	return raw
}

func testClient(t *testing.T, url string) *lib.Client {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, err := lib.Connect(ctx, url)
	if err != nil {
		t.Fatalf("test client: %v", err)
	}
	t.Cleanup(c.Close)
	return c
}

// stub writes a shell script standing in for the harness binary and returns
// the argv to run it.
// stub writes a fake harness. BASH, not sh, and the difference is not
// cosmetic: the steer stub below paces itself with `read -t`, which is a bash
// extension POSIX does not have. macOS /bin/sh is bash and accepts it; Ubuntu
// /bin/sh is dash and answers "read: Illegal option -t", so on CI the read
// returned instantly instead of waiting.
//
// That did not fail loudly. It made the task race through `working` to
// terminal before waitState's poller could observe the transition, so the test
// failed as "task never reached working" -- a state machine complaint about a
// shell portability bug. Raising the deadline only made it fail slower, which
// is how it was misdiagnosed as a slow-runner flake first time round.
func stub(t *testing.T, body string) []string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "stub.sh")
	if err := os.WriteFile(path, []byte("#!/bin/bash\n"+body), 0o755); err != nil {
		t.Fatalf("write stub: %v", err)
	}
	return []string{"/bin/bash", path}
}

// steerCounterStub is a core-agent harness for the steer tests, one turn per
// process, with the directory the test marks once it has published its steer
// (markSteered). Run 1 reads its envelope and keeps its turn open until that
// mark, up to steerArrivalWait, then for steerDuplicateDrain more, so every
// delivery of the steer reaches the adapter while the turn runs (core-agent
// holds it until the turn ends); it answers "turns=1 steers=0". Each later
// run is a held steer's turn: it answers "turns=<n> steers=<STEERWORD count
// in its message>". A steer delivered twice would show as a third run.
func steerCounterStub(t *testing.T, sessionID string) ([]string, string) {
	t.Helper()
	dir := t.TempDir()
	return stub(t, fmt.Sprintf(`
dir=%q
n=$(( $(cat "$dir/n" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$dir/n"
read -r first || exit 1
echo '{"type":"init","session":"%s","model":"m"}'
if [ "$n" = 1 ]; then
  i=0
  while [ ! -f "$dir/steered" ] && [ "$i" -lt %d ]; do sleep 0.1; i=$((i+1)); done
  sleep %d
  echo '{"type":"result","text":"turns=1 steers=0"}'
  exit 0
fi
msg=$(printf '%%s' "$first" | sed -n 's/.*"message":"\([^"]*\)".*/\1/p')
steers=$(printf '%%s' "$msg" | grep -o STEERWORD | wc -l | tr -d ' ')
printf '{"type":"result","text":"turns=%%s steers=%%s"}\n' "$n" "$steers"
`, dir, sessionID, int(steerArrivalWait/(100*time.Millisecond)), int(steerDuplicateDrain/time.Second))), dir
}

// markSteered tells steerCounterStub's first turn that the steer is out.
func markSteered(t *testing.T, dir string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, "steered"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
}

var gatewayParty = lib.Party{Session: "gateway", AgentType: "a2a-gateway"}

// submit publishes a task submission the way the gateway does — including the
// capability it minted for this task — and returns the origin envelope.
func submit(t *testing.T, c *lib.Client, addressee, taskID, text string) *lib.Envelope {
	t.Helper()
	return submitWithAuthority(t, c, addressee, taskID, text,
		authorityFor(t, mintFor(t, c, taskID, addressee)))
}

// submitWithAuthority is submit with the authority block chosen by the
// caller, which is how the attacker tests forge one.
func submitWithAuthority(t *testing.T, c *lib.Client, addressee, taskID, text string, authority json.RawMessage) *lib.Envelope {
	t.Helper()
	parts := []lib.Part{{Kind: "text", Text: text}}
	if text == "" {
		parts = []lib.Part{{Kind: "data", Data: json.RawMessage(`{"structured":"only"}`)}}
	}
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: parts, MessageID: "msg-" + taskID,
		TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatalf("marshal message: %v", err)
	}
	opts := []lib.EnvelopeOption{lib.WithTo(lib.Party{Session: addressee})}
	if len(authority) > 0 {
		opts = append(opts, lib.WithAuthority(authority))
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-"+taskID, "corr-"+taskID,
		payload, opts...)
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(addressee, taskID), env); err != nil {
		t.Fatalf("publish submission: %v", err)
	}
	return env
}

func adapterConfig(url, taskID, session string, harness []string) Config {
	return Config{
		NATSURL:        url,
		TaskID:         taskID,
		Profile:        "chat",
		Session:        session,
		HarnessCommand: harness,
		HarnessEnv:     os.Environ(),
		TaskDeadline:   20 * time.Second,
		KillGrace:      500 * time.Millisecond,
	}
}

type runOutcome struct {
	res Result
	err error
}

func runAdapter(ctx context.Context, cfg Config) <-chan runOutcome {
	done := make(chan runOutcome, 1)
	go func() {
		res, err := Run(ctx, cfg)
		done <- runOutcome{res, err}
	}()
	return done
}

func waitOutcome(t *testing.T, done <-chan runOutcome, within time.Duration) runOutcome {
	t.Helper()
	select {
	case out := <-done:
		return out
	case <-time.After(within):
		t.Fatal("adapter did not finish in time")
		return runOutcome{}
	}
}

// waitState polls the fold until the task reaches the given state.
// waitDeadline bounds the polling helpers below. It is deliberately generous:
// every one of them returns the moment the condition holds, so the value costs
// a passing run nothing and only decides how long a genuine failure takes to
// report. 15s was not generous enough -- TestAssertion21_SteerReachesStdinExactlyOnce
// failed CI at 15.12s while taking 3.5s locally, because the shared runner is
// slower under -race and these tests drive a real embedded JetStream server and
// a shell harness. A flake here reads as a product defect, which is worse than
// a slow failure.
const waitDeadline = 90 * time.Second

// waitPath polls until path exists, bounded by waitDeadline. The adapter
// publishes Working before it starts the harness (Run subscribes to the
// task's input, publishes Working, then spawns), so a test that publishes a
// cancel straight after waitState(Working) can deliver the SIGTERM before
// the stub has run its first line; on a loaded runner it does. A test that
// needs the stub set up waits for a file the stub writes once it is.
func waitPath(t *testing.T, path, otherwise string) {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for {
		if _, err := os.Stat(path); err == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s (%s never appeared)", otherwise, path)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func waitState(t *testing.T, c *lib.Client, addressee, taskID string, state lib.TaskState) {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for time.Now().Before(deadline) {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		task, err := c.TasksGet(ctx, addressee, taskID)
		cancel()
		if err == nil && task.State == state {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("task %s never reached %s", taskID, state)
}

func foldTask(t *testing.T, c *lib.Client, addressee, taskID string) *lib.Task {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	task, err := c.TasksGet(ctx, addressee, taskID)
	if err != nil {
		t.Fatalf("tasks/get %s: %v", taskID, err)
	}
	return task
}

// replayEvents reads the raw event envelopes in stream order, snapshotting
// the TASKS leader's committed count and sequence horizon first so an ordered
// consumer placed on a lagging replica waits for committed entries instead of
// returning short on a non-blocking fetch or transient cross-route 503.
func replayEvents(t *testing.T, url, addressee, taskID string) []*lib.Envelope {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), replayTimeout)
	defer cancel()
	return replayEventsWith(t, ctx, url, addressee, taskID)
}

func replayEventsWith(t *testing.T, ctx context.Context, url, addressee, taskID string, natsOpts ...nats.Option) []*lib.Envelope {
	t.Helper()
	events, err := tryReplayEvents(ctx, url, addressee, taskID, natsOpts...)
	if err != nil {
		t.Fatal(err)
	}
	return events
}

func tryReplayEvents(ctx context.Context, url, addressee, taskID string, natsOpts ...nats.Option) ([]*lib.Envelope, error) {
	nc, err := nats.Connect(url, natsOpts...)
	if err != nil {
		return nil, fmt.Errorf("replay connect: %w", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		return nil, fmt.Errorf("replay jetstream: %w", err)
	}
	subject := lib.TaskEventsSubject(addressee, taskID)
	var (
		want    int
		lastSeq uint64
		hooked  bool
	)
	if hook := replayStreamHorizonHook; hook != nil {
		want, lastSeq, hooked = hook(subject)
	}
	if !hooked {
		stream, err := js.Stream(ctx, lib.TasksStream)
		if err != nil {
			return nil, fmt.Errorf("replay stream: %w", err)
		}
		info, err := stream.Info(ctx, jetstream.WithSubjectFilter(subject))
		if err != nil {
			return nil, fmt.Errorf("replay stream info: %w", err)
		}
		want = int(info.State.Subjects[subject])
		lastSeq = info.State.LastSeq
	}
	if want == 0 {
		return nil, nil
	}
	cons, err := js.OrderedConsumer(ctx, lib.TasksStream, jetstream.OrderedConsumerConfig{
		FilterSubjects:    []string{subject},
		DeliverPolicy:     jetstream.DeliverAllPolicy,
		InactiveThreshold: lib.EphemeralConsumerInactiveThreshold,
	})
	if err != nil {
		return nil, fmt.Errorf("replay consumer: %w", err)
	}
	it, err := cons.Messages(
		jetstream.PullExpiry(replayPullExpiry),
		jetstream.PullHeartbeat(replayPullHeartbeat),
	)
	if err != nil {
		return nil, fmt.Errorf("replay messages: %w", err)
	}
	defer it.Stop()
	stopWatch := context.AfterFunc(ctx, it.Stop)
	defer stopWatch()
	events := make([]*lib.Envelope, 0, want)
	for len(events) < want {
		msg, err := it.Next()
		if err != nil {
			if ctx.Err() != nil {
				return nil, fmt.Errorf("replay events on %s (%d of %d): %w", subject, len(events), want, ctx.Err())
			}
			return nil, fmt.Errorf("replay next: %w", err)
		}
		meta, err := msg.Metadata()
		if err != nil {
			return nil, fmt.Errorf("replay metadata: %w", err)
		}
		if meta.Sequence.Stream > lastSeq {
			break
		}
		env, err := lib.ParseEnvelope(msg.Data())
		if err != nil {
			return nil, fmt.Errorf("replay parse: %w", err)
		}
		events = append(events, env)
	}
	return events, nil
}

func statusOf(t *testing.T, env *lib.Envelope) lib.StatusUpdate {
	t.Helper()
	var s lib.StatusUpdate
	if err := json.Unmarshal(env.Payload, &s); err != nil {
		t.Fatalf("status payload: %v", err)
	}
	return s
}

func artifactText(task *lib.Task, name string) string {
	a := task.Artifact(name)
	if a == nil {
		return ""
	}
	var b strings.Builder
	for _, p := range a.Parts {
		b.WriteString(p.Text)
	}
	return b.String()
}

// TestLifecycle_HappyPath: assertions 9, 10, 14, 15, 18, plus the artifact
// mapping - thinking to thinking, tool_use to activity, prose to progress,
// deliverable to result.
func TestLifecycle_HappyPath(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-otter-a1b2", "task-happy-1"
	origin := submit(t, c, session, taskID, "write a haiku about message buses")

	harness := stub(t, `
echo '{"type":"init","session":"stub-1","model":"m"}'
read first || exit 1
echo '{"type":"thinking","text":"pondering buses"}'
echo '{"type":"text","text":"drafting the haiku now"}'
echo '{"type":"tool_call","id":"c1","tool":"write_file","input":{"path":"haiku.txt"}}'
echo '{"type":"result","text":"buses hum softly / envelopes drift downstream / an ack, then silence"}'
`)
	out := waitOutcome(t, runAdapter(context.Background(), adapterConfig(url, taskID, session, harness)), 30*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}

	events := replayEvents(t, url, session, taskID)
	if len(events) == 0 {
		t.Fatal("no events")
	}
	// Assertion 9: the first event is status-update submitted.
	first := events[0]
	if first.Kind != lib.KindStatusUpdate {
		t.Fatalf("first event kind %q", first.Kind)
	}
	if s := statusOf(t, first); s.Status.State != lib.StateSubmitted || s.Final {
		t.Fatalf("first event %+v", s)
	}
	// Assertion 10: exactly one final, it is terminal, and it is last.
	finals := 0
	for i, env := range events {
		if env.Kind != lib.KindStatusUpdate {
			continue
		}
		if s := statusOf(t, env); s.Final {
			finals++
			if !s.Status.State.Terminal() {
				t.Fatalf("final event state %q not terminal", s.Status.State)
			}
			if i != len(events)-1 {
				t.Fatalf("final event at %d of %d", i, len(events))
			}
		}
	}
	if finals != 1 {
		t.Fatalf("finals = %d", finals)
	}
	// Assertions 14/15: every event carries the origin's identifiers
	// verbatim.
	for _, env := range events {
		if env.TaskID != origin.TaskID || env.ContextID != origin.ContextID ||
			env.CorrelationID != origin.CorrelationID {
			t.Fatalf("identifier drift on %s: %+v", env.Kind, env)
		}
	}
	// Assertion 18 and the artifact mapping.
	task := foldTask(t, c, session, taskID)
	if err := task.ValidateArtifacts(); err != nil {
		t.Fatalf("artifacts: %v", err)
	}
	if got := artifactText(task, lib.ArtifactResult); !strings.Contains(got, "buses hum softly") {
		t.Fatalf("result artifact %q", got)
	}
	if got := artifactText(task, lib.ArtifactProgress); !strings.Contains(got, "drafting the haiku") {
		t.Fatalf("progress artifact %q", got)
	}
	if got := artifactText(task, lib.ArtifactThinking); !strings.Contains(got, "pondering") {
		t.Fatalf("thinking artifact %q", got)
	}
	activity := task.Artifact(lib.ArtifactActivity)
	if activity == nil || len(activity.Parts) == 0 || !strings.Contains(string(activity.Parts[0].Data), "write_file") {
		t.Fatalf("activity artifact %+v", activity)
	}
}

// TestAssertion21_SteerReachesStdinExactlyOnce: the adapter half of
// assertion 21, against a stub that echoes its stdin - a steer published
// while the task runs reaches the harness stdin exactly once even when the
// envelope is redelivered, and the follow-up implies no state change
// (assertion 12's second half).
func TestAssertion21_SteerReachesStdinExactlyOnce(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-lynx-c3d4", "task-steer-1"
	origin := submit(t, c, session, taskID, "opening prompt")

	// The stub's first turn stays up for the steer, which core-agent holds
	// until that turn ends; the steer's own turn counts its STEERWORDs.
	harness, steerDir := steerCounterStub(t, "stub-steer")
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.TaskDeadline = steerTaskDeadline
	done := runAdapter(context.Background(), cfg)
	waitState(t, c, session, taskID, lib.StateWorking)

	// Build one steer envelope and publish it twice with distinct JetStream
	// message ids: a redelivery in the only place the library's dedup can't
	// see for us (the adapter's own raw consumer).
	steerPayload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: "STEERWORD make it about NATS"}},
		MessageID: "msg-steer-1", TaskID: taskID, ContextID: origin.ContextID,
	})
	if err != nil {
		t.Fatalf("steer payload: %v", err)
	}
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty, steerPayload,
		lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("steer envelope: %v", err)
	}
	raw, err := json.Marshal(steer)
	if err != nil {
		t.Fatalf("steer marshal: %v", err)
	}
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("steer connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("steer jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	subject := lib.TaskInSubject(session, taskID)
	for i := 0; i < 2; i++ {
		if _, err := js.Publish(ctx, subject, raw,
			jetstream.WithMsgID(fmt.Sprintf("dup-%d-%s", i, steer.EnvelopeID))); err != nil {
			t.Fatalf("steer publish %d: %v", i, err)
		}
	}
	markSteered(t, steerDir)

	out := waitOutcome(t, done, waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	// Exactly once: the steer started one more turn, whose message carried
	// exactly one STEERWORD, despite two publishes.
	if got := artifactText(task, lib.ArtifactResult); got != "turns=2 steers=1" {
		t.Fatalf("steer delivery: result artifact %q", got)
	}
	// Assertion 12: the follow-up did not by itself change task state - the
	// history is submitted, working, completed, nothing else.
	want := []lib.TaskState{lib.StateSubmitted, lib.StateWorking, lib.StateCompleted}
	if fmt.Sprint(task.StatusHistory) != fmt.Sprint(want) {
		t.Fatalf("status history %v", task.StatusHistory)
	}
	if task.PostFinalDropped != 0 {
		t.Fatalf("post-final events: %d", task.PostFinalDropped)
	}
}

// TestSteerAfterDeliverableIsRefusedVisibly: a steer that loses the race with
// the adapter's choice of deliverable cannot be absorbed, and the payload
// spec requires that refusal be on the stream rather than in a log line -
// nothing else marks this window, because the choice of deliverable is
// adapter-internal. The refusal is a non-final status-update carrying the
// task's current state, published before the terminal event.
func TestSteerAfterDeliverableIsRefusedVisibly(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-ibis-g7h8", "task-late-steer-1"
	const deliverable = "the pre-steer answer"
	origin := submit(t, c, session, taskID, "opening prompt")

	// The stub answers its one turn, touches a marker file so the test knows
	// the deliverable is out, then lingers - holding the supervise loop open
	// so the late steer lands while the adapter is still running.
	marker := filepath.Join(t.TempDir(), "deliverable-emitted")
	harness := stub(t, fmt.Sprintf(`
echo '{"type":"init","session":"stub-late-steer","model":"m"}'
read first || exit 1
printf '{"type":"result","text":"%s"}\n' %q
: > %q
sleep 10
`, deliverable, deliverable, marker))
	done := runAdapter(context.Background(), adapterConfig(url, taskID, session, harness))
	waitState(t, c, session, taskID, lib.StateWorking)

	waitPath(t, marker, "harness never emitted its deliverable")
	// The marker says the result is on the harness's stdout; give the adapter
	// a beat to read it, so the steer below is genuinely late. If it were not
	// late the harness would take another turn and the assertions fail - this
	// test cannot pass by racing the wrong way.
	time.Sleep(500 * time.Millisecond)

	const steerText = "STEERWORD actually make it about NATS"
	steerPayload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: steerText}},
		MessageID: "msg-late-steer-1", TaskID: taskID, ContextID: origin.ContextID,
	})
	if err != nil {
		t.Fatalf("steer payload: %v", err)
	}
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty, steerPayload,
		lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("steer envelope: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(session, taskID), steer); err != nil {
		t.Fatalf("steer publish: %v", err)
	}

	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}

	// The refusal is on the stream, before the terminal, and it is the only
	// one: one refused message, one refusal.
	events := replayEvents(t, url, session, taskID)
	refusals, refusalAt, terminalAt := 0, -1, -1
	for i, env := range events {
		if env.Kind != lib.KindStatusUpdate {
			continue
		}
		s := statusOf(t, env)
		if s.Final {
			terminalAt = i
			continue
		}
		if s.Status.Message == nil {
			continue
		}
		text := joinParts(s.Status.Message.Parts)
		if !strings.Contains(text, "steer refused") {
			continue
		}
		refusals++
		refusalAt = i
		if s.Status.State != lib.StateWorking {
			t.Errorf("refusal carries state %q, want the task's current state %q",
				s.Status.State, lib.StateWorking)
		}
		if !strings.Contains(text, steerText) {
			t.Errorf("refusal does not identify the refused message: %q", text)
		}
	}
	if refusals != 1 {
		t.Fatalf("refusal events on the stream: %d, want 1", refusals)
	}
	if terminalAt < 0 {
		t.Fatal("no terminal event")
	}
	if refusalAt > terminalAt {
		t.Errorf("refusal published after the terminal (refusal %d, terminal %d)", refusalAt, terminalAt)
	}

	// The refusal did not steal the turn: the deliverable is still the answer
	// the harness chose before the steer arrived.
	task := foldTask(t, c, session, taskID)
	if got := artifactText(task, lib.ArtifactResult); got != deliverable {
		t.Errorf("result artifact %q, want %q", got, deliverable)
	}
	// Assertion 12: no state CHANGE came from the follow-up. The refusal
	// re-states working, which is why it appears in the history twice.
	want := []lib.TaskState{lib.StateSubmitted, lib.StateWorking, lib.StateWorking, lib.StateCompleted}
	if fmt.Sprint(task.StatusHistory) != fmt.Sprint(want) {
		t.Errorf("status history %v, want %v", task.StatusHistory, want)
	}
	if task.PostFinalDropped != 0 {
		t.Errorf("post-final events: %d", task.PostFinalDropped)
	}
}

func joinParts(parts []lib.Part) string {
	var b strings.Builder
	for _, p := range parts {
		b.WriteString(p.Text)
	}
	return b.String()
}

// TestLifecycle_Cancel: assertion 13 - cancel produces terminal canceled and
// the harness process is actually dead.
func TestLifecycle_Cancel(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-wren-e5f6", "task-cancel-1"
	origin := submit(t, c, session, taskID, "run forever")

	pidFile := filepath.Join(t.TempDir(), "pid")
	harness := stub(t, `
echo '{"type":"init","session":"stub-cancel","model":"m"}'
echo "$$" > `+pidFile+`.tmp && mv `+pidFile+`.tmp `+pidFile+`
exec sleep 60
`)
	done := runAdapter(context.Background(), adapterConfig(url, taskID, session, harness))
	waitState(t, c, session, taskID, lib.StateWorking)
	waitPath(t, pidFile, "the stub never wrote its pid")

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

	out := waitOutcome(t, done, 30*time.Second)
	if out.err != nil || out.res.State != lib.StateCanceled {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	pidRaw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("pid file: %v", err)
	}
	var pid int
	fmt.Sscanf(strings.TrimSpace(string(pidRaw)), "%d", &pid)
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if syscall.Kill(pid, 0) != nil {
			return // dead, as required
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("harness pid %d still alive after cancel", pid)
}

// TestLifecycle_FailedWithEvidence: a harness that dies without a result
// yields terminal failed carrying the exit status and the stderr tail.
func TestLifecycle_FailedWithEvidence(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-tapir-a7b8", "task-fail-1"
	submit(t, c, session, taskID, "explode please")

	harness := stub(t, `
echo '{"type":"init","session":"stub-fail","model":"m"}'
read first || exit 1
echo "stub exploded spectacularly" >&2
exit 3
`)
	out := waitOutcome(t, runAdapter(context.Background(), adapterConfig(url, taskID, session, harness)), 30*time.Second)
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q", out.res.State)
	}
	task := foldTask(t, c, session, taskID)
	if task.State != lib.StateFailed || !task.Final {
		t.Fatalf("folded %+v", task)
	}
	events := replayEvents(t, url, session, taskID)
	last := statusOf(t, events[len(events)-1])
	text := last.Status.Message.Parts[0].Text
	if !strings.Contains(text, "exit status 3") || !strings.Contains(text, "stub exploded spectacularly") {
		t.Fatalf("failure evidence missing: %q", text)
	}
}

// TestLifecycle_HarnessErrorResult: a result with an error subtype maps to
// terminal failed with that subtype as the reason.
func TestLifecycle_HarnessErrorResult(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-vole-c9d0", "task-errres-1"
	submit(t, c, session, taskID, "hit the turn limit")

	harness := stub(t, `
echo '{"type":"init","session":"stub-err","model":"m"}'
read first || exit 1
echo '{"type":"result","failed":true,"reason":"max_turns","error":"ran out of turns"}'
`)
	out := waitOutcome(t, runAdapter(context.Background(), adapterConfig(url, taskID, session, harness)), 30*time.Second)
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q", out.res.State)
	}
	events := replayEvents(t, url, session, taskID)
	last := statusOf(t, events[len(events)-1])
	if !last.Final || last.Status.State != lib.StateFailed {
		t.Fatalf("last event %+v", last)
	}
	if text := last.Status.Message.Parts[0].Text; !strings.Contains(text, "error_max_turns") {
		t.Fatalf("reason %q", text)
	}
}

// TestLifecycle_RejectedNoTextParts: a submission with no text parts is
// refused before any harness spawn - terminal rejected, with the reason
// token the bridge writes for the same refusal (`no-text-parts`). The token
// is the first word after `reason: `, which is all the gateway's terminal
// log line and the eval harness keep, so a prose reason would log as `no`.
func TestLifecycle_RejectedNoTextParts(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-ibex-e1f2", "task-reject-1"
	submit(t, c, session, taskID, "") // data-only parts

	// A harness path that cannot exist proves nothing was spawned.
	out := waitOutcome(t, runAdapter(context.Background(),
		adapterConfig(url, taskID, session, []string{"/nonexistent/harness"})), 30*time.Second)
	if out.res.State != lib.StateRejected {
		t.Fatalf("state %q err %v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if task.State != lib.StateRejected || !task.Final {
		t.Fatalf("folded %+v", task)
	}
	if text := terminalText(t, url, session, taskID); !strings.HasPrefix(text, "reason: no-text-parts ") {
		t.Fatalf("terminal message %q, want the token `reason: no-text-parts` then detail", text)
	}
}

// TestAlreadyTerminal: a respawned pod finding its task terminal publishes
// nothing and exits cleanly (the dispatcher rule, worn by the executor).
func TestAlreadyTerminal(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-newt-a3b4", "task-done-1"
	origin := submit(t, c, session, taskID, "already handled")

	// A dead predecessor ran the whole lifecycle.
	prev, err := c.NewTaskExecution(origin, lib.Party{Session: session, AgentType: "claude-code"}, session)
	if err != nil {
		t.Fatalf("predecessor execution: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := prev.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatalf("predecessor submitted: %v", err)
	}
	if err := prev.PublishArtifact(ctx, lib.Artifact{
		ArtifactID: "artifact-" + taskID + "-result", Name: lib.ArtifactResult,
		Parts: []lib.Part{{Kind: "text", Text: "the old answer"}},
	}); err != nil {
		t.Fatalf("predecessor result: %v", err)
	}
	if err := prev.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatalf("predecessor terminal: %v", err)
	}
	before := len(replayEvents(t, url, session, taskID))

	out := waitOutcome(t, runAdapter(context.Background(),
		adapterConfig(url, taskID, session, []string{"/nonexistent/harness"})), 30*time.Second)
	if out.err != nil || out.res.State != "" {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if after := len(replayEvents(t, url, session, taskID)); after != before {
		t.Fatalf("events grew %d -> %d", before, after)
	}
}

// TestEviction: context cancellation (the SIGTERM path) yields terminal
// failed reason worker-evicted and the evicted exit contract.
func TestEviction(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-mole-c5d6", "task-evict-1"
	submit(t, c, session, taskID, "long haul")

	harness := stub(t, `
echo '{"type":"init","session":"stub-evict","model":"m"}'
exec sleep 60
`)
	ctx, cancel := context.WithCancel(context.Background())
	done := runAdapter(ctx, adapterConfig(url, taskID, session, harness))
	waitState(t, c, session, taskID, lib.StateWorking)
	cancel()

	out := waitOutcome(t, done, 30*time.Second)
	if !out.res.Evicted || out.res.State != lib.StateFailed {
		t.Fatalf("run: %+v err=%v", out.res, out.err)
	}
	events := replayEvents(t, url, session, taskID)
	last := statusOf(t, events[len(events)-1])
	if !last.Final || last.Status.State != lib.StateFailed ||
		!strings.Contains(last.Status.Message.Parts[0].Text, "worker-evicted") {
		t.Fatalf("terminal %+v", last)
	}
}

// TestSteerSurvivesTheInConsumerBeingDropped is the run the review round of
// 2026-09-14 asked for and could not perform: kill the steer/cancel consumer
// mid-task, then steer.
//
// It is a regression test for a defect this branch introduced. The adapter
// used ordered consumers, which nats.go resets by itself on
// ErrConsumerDeleted, ErrNoHeartbeat and reconnect. Per-session credentials
// made named consumers necessary -- an ordered consumer's <prefix>_<serial>
// name cannot be pinned by an exact MSG.NEXT grant, see sessionConsumer -- and
// named consumers get the opposite treatment from the library: pull.go
// classifies ErrConsumerDeleted as terminal, and with no ConsumeErrHandler it
// stops the subscription and returns without logging anything. The task then
// runs to its deadline with every steer and every cancel unread on a stream
// that is holding them perfectly well.
//
// Deleting the consumer is how the test provokes it, because it is the exact
// signal the two real causes produce and it is deterministic: these consumers
// are MemoryStorage with Replicas 1, so a nats-server restart destroys them,
// and InactiveThreshold is five seconds, so any longer disconnect reaps them.
//
// The assertion is that the steer still reaches the harness. Before the
// supervisor in consumeIn, the stub read nothing after the prompt and the task
// completed with turns=1 -- green-looking, and wrong.
func TestSteerSurvivesTheInConsumerBeingDropped(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-lynx-e5f6", "task-steer-recreate"
	origin := submit(t, c, session, taskID, "opening prompt")

	harness, steerDir := steerCounterStub(t, "stub-recreate")
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.TaskDeadline = steerTaskDeadline
	done := runAdapter(context.Background(), cfg)
	waitState(t, c, session, taskID, lib.StateWorking)

	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	// The consumer has to exist before deleting it means anything; without
	// this the test could race the adapter's own creation and pass for the
	// wrong reason.
	name := lib.SessionConsumerName(session, lib.SessionConsumerIn)
	var seen bool
	for range 100 {
		if _, err := js.Consumer(ctx, lib.TasksStream, name); err == nil {
			seen = true
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if !seen {
		t.Fatalf("in consumer %q never appeared; the test cannot drop what was never created", name)
	}
	if err := js.DeleteConsumer(ctx, lib.TasksStream, name); err != nil {
		t.Fatalf("delete in consumer: %v", err)
	}

	// Publish the steer only after the delete has landed, so it is genuinely
	// addressed to a consumer that does not exist -- the message sits in
	// TASKS with nothing reading it until the supervisor rebuilds.
	steerPayload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: "STEERWORD make it about NATS"}},
		MessageID: "msg-steer-recreate", TaskID: taskID, ContextID: origin.ContextID,
	})
	if err != nil {
		t.Fatalf("steer payload: %v", err)
	}
	steer, err := lib.NewFollowUpEnvelope(origin, gatewayParty, steerPayload,
		lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatalf("steer envelope: %v", err)
	}
	raw, err := json.Marshal(steer)
	if err != nil {
		t.Fatalf("steer marshal: %v", err)
	}
	if _, err := js.Publish(ctx, lib.TaskInSubject(session, taskID), raw,
		jetstream.WithMsgID(steer.EnvelopeID)); err != nil {
		t.Fatalf("steer publish: %v", err)
	}
	markSteered(t, steerDir)

	out := waitOutcome(t, done, 90*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	task := foldTask(t, c, session, taskID)
	if got := artifactText(task, lib.ArtifactResult); got != "turns=2 steers=1" {
		t.Fatalf("the steer did not survive the consumer being dropped: result artifact %q, want %q.\n"+
			"turns=1 means the recreated consumer never delivered it, which is the silent-death defect.",
			got, "turns=2 steers=1")
	}
}
