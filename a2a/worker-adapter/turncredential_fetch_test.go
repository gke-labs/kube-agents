package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// fakeFetcher answers token or err, and counts the asks.
type fakeFetcher struct {
	token string
	err   error
	asks  atomic.Int32
	task  atomic.Value
}

func (f *fakeFetcher) Fetch(_ context.Context, task string) (string, error) {
	f.asks.Add(1)
	f.task.Store(task)
	return f.token, f.err
}

// dueOrigin is a turn whose submission carries the due marker and no credential.
func dueOrigin(t *testing.T) *lib.Envelope {
	t.Helper()
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "q"}, lib.SessionTurnCredentialDuePart()},
		MessageID: "m", TaskID: "t-due", ContextID: "c"})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{TaskID: "t-due", Payload: payload}
}

func plainOrigin(t *testing.T) *lib.Envelope {
	t.Helper()
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "q"}}, MessageID: "m", TaskID: "t-plain", ContextID: "c"})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{TaskID: "t-plain", Payload: payload}
}

func credAdapter(t *testing.T, f turnCredentialFetcher) (*adapter, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "token")
	return &adapter{cfg: Config{Logger: slog.New(slog.NewTextHandler(io.Discard, nil)), TurnCredentialFile: path}, credFetcher: f}, path
}

func namesPath(a *adapter, path string) bool {
	return slices.Contains(a.cfg.HarnessEnv, EnvCredentialProxySessionToken+"="+path)
}

// A due turn asks for its credential, writes what it gets, names it in the
// harness's environment, and removes it at the end.
func TestADueTurnFetchesWritesAndRemovesItsCredential(t *testing.T) {
	f := &fakeFetcher{token: turnTokenA}
	a, path := credAdapter(t, f)
	end := a.beginTurnCredential(context.Background(), dueOrigin(t))
	if f.asks.Load() != 1 || f.task.Load() != "t-due" {
		t.Fatalf("asks %d for task %v; want one, for the turn's task", f.asks.Load(), f.task.Load())
	}
	b, err := os.ReadFile(path)
	if err != nil || string(b) != turnTokenA {
		t.Fatalf("file = %q, %v; want the fetched token", b, err)
	}
	if info, _ := os.Stat(path); info.Mode().Perm() != turnCredentialMode {
		t.Errorf("mode %v, want %v", info.Mode().Perm(), turnCredentialMode)
	}
	if !namesPath(a, path) {
		t.Errorf("harness env %q doesn't name the credential", a.cfg.HarnessEnv)
	}
	end()
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Errorf("the credential outlived its turn: %v", err)
	}
}

// Only a due turn asks: a turn that carries its credential, or one with
// neither (an older gateway's), never does.
func TestOnlyADueTurnAsks(t *testing.T) {
	for name, origin := range map[string]*lib.Envelope{"carries one": credentialOrigin(t, turnTokenA), "neither": plainOrigin(t)} {
		t.Run(name, func(t *testing.T) {
			f := &fakeFetcher{token: turnTokenB}
			a, _ := credAdapter(t, f)
			a.beginTurnCredential(context.Background(), origin)()
			if f.asks.Load() != 0 {
				t.Fatalf("a turn that is not due asked %d times", f.asks.Load())
			}
		})
	}
}

// No answer, a refusal or a token that isn't one leaves the turn without a
// credential: no file, no variable.
func TestADueTurnWithNoCredentialToBeHadRunsWithoutOne(t *testing.T) {
	for name, f := range map[string]*fakeFetcher{
		"no answer":   {err: context.DeadlineExceeded},
		"a refusal":   {err: errTurnCredentialRefused},
		"not a token": {token: "not-a-jwt"},
		"empty":       {},
	} {
		t.Run(name, func(t *testing.T) {
			a, path := credAdapter(t, f)
			a.beginTurnCredential(context.Background(), dueOrigin(t))()
			if _, err := os.Lstat(path); !os.IsNotExist(err) {
				t.Errorf("a file was written: %v", err)
			}
			if namesPath(a, path) {
				t.Errorf("the turn names a credential it doesn't have: %q", a.cfg.HarnessEnv)
			}
		})
	}
}

// A due marker that can't be read is treated as none: no ask.
func TestAnUnreadableDueMarkerAsksNothing(t *testing.T) {
	origin := dueOrigin(t)
	var m lib.Message
	_ = json.Unmarshal(origin.Payload, &m)
	m.Parts = append(m.Parts, lib.SessionTurnCredentialDuePart()) // two markers
	origin.Payload, _ = json.Marshal(m)
	f := &fakeFetcher{token: turnTokenA}
	a, _ := credAdapter(t, f)
	var logs strings.Builder
	a.cfg.Logger = slog.New(slog.NewTextHandler(&logs, nil))
	a.beginTurnCredential(context.Background(), origin)()
	if f.asks.Load() != 0 {
		t.Fatal("an unreadable marker asked for a credential")
	}
	if !strings.Contains(logs.String(), "due marker can't be read") {
		t.Errorf("an unreadable marker went unlogged: %q", logs.String())
	}
}

// The fetched token is never logged.
func TestAFetchedCredentialIsNeverLogged(t *testing.T) {
	var logs strings.Builder
	f := &fakeFetcher{token: turnTokenA}
	a, _ := credAdapter(t, f)
	a.cfg.Logger = slog.New(slog.NewTextHandler(&logs, nil))
	a.beginTurnCredential(context.Background(), dueOrigin(t))()
	f2 := &fakeFetcher{err: errors.New("refused: " + "reason")}
	b, _ := credAdapter(t, f2)
	b.cfg.Logger = a.cfg.Logger
	b.beginTurnCredential(context.Background(), dueOrigin(t))()
	if strings.Contains(logs.String(), turnTokenA) {
		t.Fatal("the log carries the fetched credential")
	}
}

// The bus fetcher: asks on the pod's own subject, reads the answer on its
// own reply namespace, sends the ask again until something answers within the
// window, and gives up at the window's end.
func TestTheBusFetcherAsksOnThePodsSubjectAndRetriesWithinItsWindow(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	gw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer gw.Close()

	var seen atomic.Int32
	if _, err := gw.Subscribe(lib.SessionTurnCredentialAskWildcard, func(m *nats.Msg) {
		n := seen.Add(1)
		if m.Subject != lib.SessionTurnCredentialAskSubject("chat-otter-0001") ||
			!lib.ValidSessionTurnCredentialReplySubject("chat-otter-0001", m.Reply) {
			return
		}
		if n == 1 {
			return // the first ask goes unanswered, as when the gateway's subscription was not up yet
		}
		ask, err := lib.ParseSessionTurnCredentialAsk(m.Data)
		if err != nil || ask.Task != "t-1" {
			return
		}
		data, _ := lib.MarshalSessionTurnCredentialAnswer(lib.SessionTurnCredentialAnswer{Token: turnTokenA})
		_ = m.Respond(data)
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()

	f := natsTurnCredentialFetcher{nc: nc, pod: "chat-otter-0001", window: 5 * time.Second, attempt: 300 * time.Millisecond}
	token, err := f.Fetch(context.Background(), "t-1")
	if err != nil || token != turnTokenA {
		t.Fatalf("fetch = %q, %v; want the token after a retry", token, err)
	}
	if seen.Load() < 2 {
		t.Fatalf("asked %d times; want a retry", seen.Load())
	}

	// A refusal is an error and no token.
	refuser, _ := nats.Connect(url)
	defer refuser.Close()
	_, _ = refuser.Subscribe(lib.SessionTurnCredentialAskSubject("chat-otter-0002"), func(m *nats.Msg) {
		data, _ := lib.MarshalSessionTurnCredentialAnswer(lib.SessionTurnCredentialAnswer{Refused: "not due"})
		_ = m.Respond(data)
	})
	_ = refuser.Flush()
	if token, err := (natsTurnCredentialFetcher{nc: nc, pod: "chat-otter-0002", window: 2 * time.Second, attempt: 300 * time.Millisecond}).Fetch(context.Background(), "t-2"); token != "" || !errors.Is(err, errTurnCredentialRefused) {
		t.Fatalf("fetch = %q, %v; want a refusal", token, err)
	}

	// No one answers: the window bounds the wait.
	start := time.Now()
	token, err = natsTurnCredentialFetcher{nc: nc, pod: "chat-otter-0003", window: 700 * time.Millisecond, attempt: 200 * time.Millisecond}.Fetch(context.Background(), "t-3")
	if token != "" || err == nil {
		t.Fatalf("fetch = %q, %v; want none", token, err)
	}
	if took := time.Since(start); took > 3*time.Second {
		t.Fatalf("the wait took %v, past its window", took)
	}
}

// A refusal marked retry leaves the turn due: the fetcher asks again within
// its window and takes the token a later ask gets. A final refusal is not
// asked again, and a window that ends on a retryable refusal reports it.
func TestTheBusFetcherAsksAgainAfterARetryableRefusalOnly(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	gw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer gw.Close()

	answer := func(pod string, reply func(n int32) lib.SessionTurnCredentialAnswer) *atomic.Int32 {
		var n atomic.Int32
		if _, err := gw.Subscribe(lib.SessionTurnCredentialAskSubject(pod), func(m *nats.Msg) {
			data, _ := lib.MarshalSessionTurnCredentialAnswer(reply(n.Add(1)))
			_ = m.Respond(data)
		}); err != nil {
			t.Fatal(err)
		}
		return &n
	}
	notYet := lib.SessionTurnCredentialAnswer{Refused: "not running yet", Retry: true}
	later := answer("chat-otter-0004", func(n int32) lib.SessionTurnCredentialAnswer {
		if n == 1 {
			return notYet
		}
		return lib.SessionTurnCredentialAnswer{Token: turnTokenA}
	})
	final := answer("chat-otter-0005", func(int32) lib.SessionTurnCredentialAnswer {
		return lib.SessionTurnCredentialAnswer{Refused: "not due"}
	})
	never := answer("chat-otter-0006", func(int32) lib.SessionTurnCredentialAnswer { return notYet })
	_ = gw.Flush()

	fetch := func(pod string, window time.Duration) (string, error) {
		return natsTurnCredentialFetcher{nc: nc, pod: pod, window: window, attempt: 200 * time.Millisecond}.Fetch(context.Background(), "t-r")
	}
	if token, err := fetch("chat-otter-0004", 3*time.Second); err != nil || token != turnTokenA || later.Load() != 2 {
		t.Fatalf("fetch = %q, %v after %d asks; want the token on the second ask", token, err, later.Load())
	}
	if token, err := fetch("chat-otter-0005", 2*time.Second); token != "" || !errors.Is(err, errTurnCredentialRefused) || final.Load() != 1 {
		t.Fatalf("fetch = %q, %v after %d asks; want one ask and the refusal", token, err, final.Load())
	}
	if token, err := fetch("chat-otter-0006", 700*time.Millisecond); token != "" || !errors.Is(err, errTurnCredentialRefused) || never.Load() < 2 {
		t.Fatalf("fetch = %q, %v after %d asks; want asks until the window ends, then the refusal", token, err, never.Load())
	}
}

// A token that follows a retryable refusal within the same attempt is taken
// at once, on the one ask: the fetcher keeps reading while it waits.
func TestTheBusFetcherTakesATokenBehindARetryableRefusal(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	gw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer gw.Close()
	var asks atomic.Int32
	if _, err := gw.Subscribe(lib.SessionTurnCredentialAskSubject("chat-otter-0007"), func(m *nats.Msg) {
		asks.Add(1)
		notYet, _ := lib.MarshalSessionTurnCredentialAnswer(lib.SessionTurnCredentialAnswer{Refused: "not running yet", Retry: true})
		token, _ := lib.MarshalSessionTurnCredentialAnswer(lib.SessionTurnCredentialAnswer{Token: turnTokenA})
		_ = gw.Publish(m.Reply, notYet)
		_ = gw.Publish(m.Reply, token)
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	start := time.Now()
	token, err := natsTurnCredentialFetcher{nc: nc, pod: "chat-otter-0007", window: 5 * time.Second, attempt: 2 * time.Second}.Fetch(context.Background(), "t-b")
	if err != nil || token != turnTokenA {
		t.Fatalf("fetch = %q, %v; want the token", token, err)
	}
	took := time.Since(start)
	// A second ask, had there been one, is in flight: let it land.
	_ = nc.Flush()
	_ = gw.Flush()
	time.Sleep(300 * time.Millisecond)
	if asks.Load() != 1 || took > time.Second {
		t.Fatalf("%d asks in %v; want the token from the first ask, without waiting out the attempt", asks.Load(), took)
	}
}

// The turn's own context ending (the turn cancelled before it ran) ends the
// wait at once, whatever is left of the window.
func TestTheBusFetcherStopsWhenTheTurnsContextEnds(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(200*time.Millisecond, cancel)
	start := time.Now()
	token, err := natsTurnCredentialFetcher{nc: nc, pod: "chat-otter-0008", window: 10 * time.Second, attempt: 2 * time.Second}.Fetch(ctx, "t-c")
	if token != "" || err == nil {
		t.Fatalf("fetch = %q, %v; want none", token, err)
	}
	if took := time.Since(start); took > 2*time.Second {
		t.Fatalf("the fetch took %v after its turn was cancelled", took)
	}
}
