package workeradapter

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// submitWithParts is submit with extra parts on the message, beside the text.
func submitWithParts(t *testing.T, c *lib.Client, addressee, taskID, text string, extra ...lib.Part) *lib.Envelope {
	t.Helper()
	parts := append([]lib.Part{{Kind: "text", Text: text}}, extra...)
	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: parts, MessageID: "msg-" + taskID,
		TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatalf("marshal message: %v", err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-"+taskID, "corr-"+taskID, payload,
		lib.WithTo(lib.Party{Session: addressee}),
		lib.WithAuthority(authorityFor(t, mintFor(t, c, taskID, addressee))))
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

// delegateServerEnv is the delegate server's env in a harness run's
// recorded envelope, or nil when the turn had none.
func delegateServerEnv(t *testing.T, envelope string) map[string]string {
	t.Helper()
	var env coreagentwire.Envelope
	if err := json.Unmarshal([]byte(envelope), &env); err != nil {
		t.Fatalf("the run's envelope doesn't parse: %v\n%s", err, envelope)
	}
	for _, s := range env.MCP {
		if s.Name == DelegateMCPServer {
			return s.Env
		}
	}
	return nil
}

// Through the adapter's own run (not the helper alone): a reused session
// pod's turn that carries a delegateTargets part hands it to that turn's
// delegate server, in the turn's envelope; the next turn, with no part, gets
// no list, so it reads as platform only rather than keeping the earlier
// turn's agents.
func TestEachReusedTurnHandsItsOwnDelegateTargetsToItsHarness(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-t5u6"
	dir := t.TempDir()
	sock := delegateSock(t)
	harness := recordingStub(t, dir, "")

	targets := lib.DelegateTargets{Targets: []lib.DelegateTarget{
		{Name: "platform", Description: "the platform agent"},
		{Name: "e2e5", Description: "reads one cluster", Parameters: []lib.ProfileParameter{{Name: "cluster", Required: true}}},
	}}
	part, err := lib.DelegateTargetsPart(targets)
	if err != nil {
		t.Fatal(err)
	}
	submitWithParts(t, c, session, "task-d-1", "use e2e5", part)
	cfg := reuseConfig(url, "task-d-1", session, harness)
	cfg.DelegateSocket = sock
	cfg.DelegateMCP = delegateTemplate(sock)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-d-1", lib.StateCompleted)

	env := delegateServerEnv(t, readRun(t, dir, "prompt", 1))
	raw, ok := env[EnvDelegateTargets]
	if !ok {
		t.Fatalf("the first turn's delegate server env %v has no %s", env, EnvDelegateTargets)
	}
	t.Setenv(EnvDelegateTargets, raw)
	got := DelegateTargetsFromEnv(slog.New(slog.NewTextHandler(io.Discard, nil)))
	if got == nil || len(got.Targets) != 2 || got.Targets[1].Name != "e2e5" || len(got.Targets[1].Parameters) != 1 {
		t.Fatalf("the first turn's server would read %+v, want the turn's two targets", got)
	}

	submit(t, c, session, "task-d-2", "and now?")
	waitRun(t, dir, "argv", 2)
	waitState(t, c, session, "task-d-2", lib.StateCompleted)
	if env := delegateServerEnv(t, readRun(t, dir, "prompt", 2)); env[EnvDelegateTargets] != "" {
		t.Fatalf("a turn with no part kept a list: %s", env[EnvDelegateTargets])
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
}
