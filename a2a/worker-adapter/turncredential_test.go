package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	turnTokenA = "aaaa.bbbb.cccc"
	turnTokenB = "dddd.eeee.ffff"
)

// submitTurn is submit with the turn's sessionTurnCredential part beside its
// text when token is set, and the authority block the caller chose (nil mints
// one for the task).
func submitTurn(t *testing.T, c *lib.Client, addressee, taskID, text, token string, authority json.RawMessage) {
	t.Helper()
	if authority == nil {
		authority = authorityFor(t, mintFor(t, c, taskID, addressee))
	}
	parts := []lib.Part{{Kind: "text", Text: text}}
	if token != "" {
		p, err := lib.SessionTurnCredentialPart(lib.SessionTurnCredential{Token: token})
		if err != nil {
			t.Fatal(err)
		}
		parts = append(parts, p)
	}
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: parts, MessageID: "msg-" + taskID, TaskID: taskID, ContextID: "ctx-" + taskID})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, "ctx-"+taskID, "corr-"+taskID, payload,
		lib.WithTo(lib.Party{Session: addressee}), lib.WithAuthority(authority))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Publish(ctx, lib.TaskInSubject(addressee, taskID), env); err != nil {
		t.Fatal(err)
	}
}

// credStub is recordingStub that also writes, per run, what it found at the
// turn credential path (cred.<n>: "absent", or "present <mode> <token>") and
// the CREDENTIAL_PROXY_SESSION_TOKEN_FILE its environment named (env.<n>, or
// "unset"). A file do.<n> makes run n fail ("fail") or wait to be stopped
// ("sleep").
func credStub(t *testing.T, dir, path string) []string {
	t.Helper()
	return recordingStub(t, dir, fmt.Sprintf(`
f=%q
if [ -e "$f" ]; then
  mode=$(stat -c %%a "$f" 2>/dev/null || stat -f %%Lp "$f")
  printf 'present %%s %%s' "$mode" "$(cat "$f")" > "$dir/cred.$n"
else
  echo absent > "$dir/cred.$n"
fi
printf '%%s' "${CREDENTIAL_PROXY_SESSION_TOKEN_FILE-unset}" > "$dir/env.$n"
case "$(cat "$dir/do.$n" 2>/dev/null)" in
  fail) exit 3 ;;
  sleep) exec sleep 60 ;;
esac`, path))
}

// waitNoFile waits for path to be gone: the file is removed as the run
// returns, just after the terminal the test waited for.
func waitNoFile(t *testing.T, path, after string) {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for {
		if _, err := os.Lstat(path); os.IsNotExist(err) {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the turn credential file is still there after %s", after)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// A reused session pod writes a turn's credential only for the turn whose
// submission carries it, mode 0400, names it to that turn's harness only, and
// removes it however the turn ends: completed, failed or stopped. A turn
// without the part, a turn after a stale file was left, and a wake after a
// credentialed turn all run with no file and no variable, though the pod's
// own environment names the path.
func TestASessionTurnCredentialIsWrittenForItsTurnOnlyAndRemovedAtEveryEnd(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-c7d8"
	dir := t.TempDir()
	path := filepath.Join(t.TempDir(), "token")

	cfg := reuseConfig(url, "task-k-1", session, credStub(t, dir, path))
	cfg.TurnCredentialFile = path
	cfg.HarnessEnv = append(slices.Clone(cfg.HarnessEnv), EnvCredentialProxySessionToken+"="+path)
	// A file an earlier process left goes before the first turn.
	if err := os.WriteFile(path, []byte("stale.stale.stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "do.3"), []byte("fail"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "do.4"), []byte("sleep"), 0o600); err != nil {
		t.Fatal(err)
	}

	submitTurn(t, c, session, "task-k-1", "first, credentialed", turnTokenA, nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)

	// 1: credentialed, completes.
	waitState(t, c, session, "task-k-1", lib.StateCompleted)
	waitNoFile(t, path, "a completed turn")

	// 2: no part, with a stale file planted while the pod was idle.
	if err := os.WriteFile(path, []byte("stale.stale.stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	submitTurn(t, c, session, "task-k-2", "second, none", "", nil)
	waitState(t, c, session, "task-k-2", lib.StateCompleted)
	waitNoFile(t, path, "a turn without the part")

	// 3: credentialed, the harness fails.
	submitTurn(t, c, session, "task-k-3", "third, credentialed, fails", turnTokenB, nil)
	waitState(t, c, session, "task-k-3", lib.StateFailed)
	waitNoFile(t, path, "a failed turn")

	// 4: credentialed, stopped.
	submitTurn(t, c, session, "task-k-4", "fourth, credentialed, stopped", turnTokenA, nil)
	waitState(t, c, session, "task-k-4", lib.StateWorking)
	waitRun(t, dir, "env", 4)
	publishIn(t, c, session, "task-k-4", "")
	waitState(t, c, session, "task-k-4", lib.StateCanceled)
	waitNoFile(t, path, "a canceled turn")

	// 5: a wake after the credentialed turn, carrying none.
	submitTurn(t, c, session, "task-k-5", "the delegation came back", "", authorityWithVia(t, c, "task-k-5", session))
	waitState(t, c, session, "task-k-5", lib.StateCompleted)
	waitNoFile(t, path, "a wake")

	for n, want := range map[int]struct{ cred, env string }{
		1: {"present 400 " + turnTokenA, path},
		2: {"absent", "unset"},
		3: {"present 400 " + turnTokenB, path},
		4: {"present 400 " + turnTokenA, path},
		5: {"absent", "unset"},
	} {
		if got := strings.TrimSpace(readRun(t, dir, "cred", n)); got != want.cred {
			t.Errorf("run %d found %q at the credential path, want %q", n, got, want.cred)
		}
		if got := readRun(t, dir, "env", n); got != want.env {
			t.Errorf("run %d had CREDENTIAL_PROXY_SESSION_TOKEN_FILE %q, want %q", n, got, want.env)
		}
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
}

// A pod with no credential path (a profile pod, or a session pod rendered
// without the mount) touches no file and leaves the harness environment as
// it was, whatever the submission carries.
func TestNoTurnCredentialPathLeavesTheTurnAsItWas(t *testing.T) {
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte("left.by.profile"), 0o600); err != nil {
		t.Fatal(err)
	}
	env := []string{"A=1", EnvCredentialProxySessionToken + "=" + path}
	a := &adapter{cfg: Config{Logger: slog.New(slog.NewTextHandler(io.Discard, nil)), HarnessEnv: env}}
	a.beginTurnCredential(context.Background(), credentialOrigin(t, turnTokenA))()
	if !slices.Equal(a.cfg.HarnessEnv, env) {
		t.Errorf("harness env = %q, want it untouched", a.cfg.HarnessEnv)
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != "left.by.profile" {
		t.Errorf("the file at the path = %q %v, want it untouched", b, err)
	}
	b := &adapter{cfg: Config{Logger: a.cfg.Logger}}
	b.beginTurnCredential(context.Background(), credentialOrigin(t, turnTokenA))()
	if b.cfg.HarnessEnv != nil {
		t.Errorf("a nil harness env became %q, want it nil", b.cfg.HarnessEnv)
	}
}

// A part that can't be read, or a token that can't be written, leaves the
// turn with no file and no variable, and a stale file is still removed.
func TestAnUnusableTurnCredentialRunsTheTurnWithoutOne(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	path := filepath.Join(t.TempDir(), "token")
	bad := credentialOrigin(t, turnTokenA)
	var m lib.Message
	if err := json.Unmarshal(bad.Payload, &m); err != nil {
		t.Fatal(err)
	}
	m.Parts = append(m.Parts, m.Parts[1]) // two credential parts
	bad.Payload, _ = json.Marshal(m)
	if err := os.WriteFile(path, []byte("stale.stale.stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	a := &adapter{cfg: Config{Logger: log, TurnCredentialFile: path, HarnessEnv: []string{EnvCredentialProxySessionToken + "=" + path}}}
	end := a.beginTurnCredential(context.Background(), bad)
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Errorf("a refused part left a file at the path: %v", err)
	}
	if slices.ContainsFunc(a.cfg.HarnessEnv, func(kv string) bool { return strings.HasPrefix(kv, EnvCredentialProxySessionToken+"=") }) {
		t.Errorf("a refused part's turn names the path: %q", a.cfg.HarnessEnv)
	}
	end()

	// The path's directory is gone: nothing can be written.
	missing := filepath.Join(t.TempDir(), "gone", "token")
	w := &adapter{cfg: Config{Logger: log, TurnCredentialFile: missing}}
	w.beginTurnCredential(context.Background(), credentialOrigin(t, turnTokenA))()
	if slices.ContainsFunc(w.cfg.HarnessEnv, func(kv string) bool { return strings.HasPrefix(kv, EnvCredentialProxySessionToken+"=") }) {
		t.Errorf("an unwritten credential's turn names the path: %q", w.cfg.HarnessEnv)
	}
}

// A panic in the turn still removes its credential: execute's guard recovers
// it and the removal runs after.
func TestAPanickedTurnRemovesItsCredential(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-panic-k1", "task-pk-1"
	dir := t.TempDir()
	path := filepath.Join(t.TempDir(), "token")
	submitTurn(t, c, session, taskID, "a question", turnTokenA, nil)
	cfg := adapterConfig(url, taskID, session, credStub(t, dir, path))
	cfg.TurnCredentialFile = path
	cfg.panicSeam = panicOn(seamResult, taskID)
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v, want failed", out.res.State, out.err)
	}
	if got := strings.TrimSpace(readRun(t, dir, "cred", 1)); got != "present 400 "+turnTokenA {
		t.Fatalf("the harness found %q, want the turn's credential", got)
	}
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Errorf("a panicked turn left its credential: %v", err)
	}
}

// A warm pod removes a file an earlier process of the pod left before it
// waits for its first task.
func TestAWarmPodRemovesAStaleTurnCredentialAtStart(t *testing.T) {
	url := startServer(t)
	dir := t.TempDir()
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte("stale.stale.stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	addr := freeLoopbackAddr(t)
	cfg := warmConfig(url, "chat-warm-k1", credStub(t, dir, path), addr)
	cfg.TurnCredentialFile = path
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitWarmReady(t, addr)
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Errorf("a warm pod kept a stale credential while waiting: %v", err)
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
}

// credentialOrigin is a submission carrying token's credential part.
func credentialOrigin(t *testing.T, token string) *lib.Envelope {
	t.Helper()
	p, err := lib.SessionTurnCredentialPart(lib.SessionTurnCredential{Token: token})
	if err != nil {
		t.Fatal(err)
	}
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "q"}, p}, MessageID: "m", TaskID: "t", ContextID: "c"})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{TaskID: "t", Payload: payload}
}

// A session turn's credential is named CREDENTIAL_PROXY_SESSION_TOKEN_FILE,
// never the profile task token's CREDENTIAL_PROXY_TASK_TOKEN_FILE, which the
// broker client reads as a profile task: a credentialed session turn keeps
// the session's KUBECONFIG handling, and a stray profile variable in the
// pod's environment is withheld from every session turn.
func TestASessionTurnNeverCarriesTheProfileTaskTokenVariable(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	path := filepath.Join(t.TempDir(), "token")
	a := &adapter{cfg: Config{Logger: log, TurnCredentialFile: path, HarnessEnv: []string{EnvCredentialProxyTaskToken + "=/stray"}}}
	end := a.beginTurnCredential(context.Background(), credentialOrigin(t, turnTokenA))
	defer end()
	if slices.ContainsFunc(a.cfg.HarnessEnv, func(kv string) bool { return strings.HasPrefix(kv, EnvCredentialProxyTaskToken+"=") }) {
		t.Errorf("a credentialed session turn names the profile task variable: %q", a.cfg.HarnessEnv)
	}
	if !slices.Contains(a.cfg.HarnessEnv, EnvCredentialProxySessionToken+"="+path) {
		t.Errorf("a credentialed session turn doesn't name its credential: %q", a.cfg.HarnessEnv)
	}
}

// A pod that starts with a task removes a turn credential file that an
// earlier process of the pod left, before it fetches the task. The line of a
// remove that fails is on that task's logger: it carries the task id, and no
// correlationId yet, which the envelope gives after the fetch.
func TestTheLineOfAFailedTurnCredentialRemoveAtAPodsStartCarriesTheTask(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-otter-rm5t", "task-rm-1"
	submit(t, c, session, taskID, "a question")
	// A folder with an entry is no file that the adapter can remove.
	path := filepath.Join(t.TempDir(), "token")
	if err := os.MkdirAll(filepath.Join(path, "kept"), 0o700); err != nil {
		t.Fatal(err)
	}
	var logBuf syncBuffer
	cfg := adapterConfig(url, taskID, session, recordingStub(t, t.TempDir(), ""))
	cfg.Logger = slog.New(slog.NewJSONHandler(&logBuf, nil))
	cfg.TurnCredentialFile = path
	waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)

	const failed = "could not remove the turn credential file"
	var lines []map[string]any
	for _, line := range jsonLogLines(logBuf.String()) {
		if keys := lineKeys(t, line); keys["msg"] == failed {
			lines = append(lines, keys)
		}
	}
	if len(lines) == 0 {
		t.Fatalf("no line %q:\n%s", failed, logBuf.String())
	}
	// The first line is the one of the pod's start.
	if lines[0][lib.LogKeyTask] != taskID || lines[0][lib.LogKeyCorrelationID] != nil {
		t.Errorf("the line of the pod's start = %v, want %s %s and no %s", lines[0], lib.LogKeyTask, taskID, lib.LogKeyCorrelationID)
	}
}
