package hermesbridge

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	lib "github.com/gke-labs/kube-agents/a2a/lib"
)

// The card wait reads the board through the session-kv server in the agent
// container (kanbanCardsPath). These helpers give a test that server's
// endpoint over a fixture kanban.db: a stand-in process that answers each poll
// with the shipped query, agents/platform/scripts/kanban_session_cards.py,
// the module the real endpoint calls. So a bridge test still exercises the
// real query on a real SQLite file, through the bridge's real HTTP client.

const (
	// kanbanQueryModuleDir is the shipped query's directory, from this package.
	kanbanQueryModuleDir = "../../agents/platform/scripts"
	fixtureBoardKey      = "fixture-board-key"
	// fixtureBoardStartTimeout bounds the stand-in's start: one Python start
	// per test, paid before the test's own deadlines begin.
	fixtureBoardStartTimeout = 60 * time.Second
	// cardPollTestTick is the poll interval of a test that watches the wait's
	// failure accounting (fastCardPolls).
	cardPollTestTick = 10 * time.Millisecond
	// fixtureBoardScript serves kanbanCardsPath with the shipped handler,
	// kanban_session_cards.answer, which session_kv_server.py's route calls
	// too: the status and body of every answer are the module's, so a change
	// to either reaches these tests. What the script adds is what FastAPI
	// adds around the route: the bearer check and the 404 for another path.
	// It asks for every session's cards to be answerable, which the route
	// refuses, for the tests of that query. It prints its port and serves
	// until it is killed or its parent is gone. One process for the whole
	// test, as the real endpoint is one server: a process per poll put a
	// Python start inside every poll, which a test with a two-second
	// deadline lost on a loaded machine.
	fixtureBoardScript = `
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, sys.argv[1])
import kanban_session_cards
BOARD, KEY, ROUTE = sys.argv[2], sys.argv[3], sys.argv[4]

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != ROUTE:
            return self.answer(404, {"detail": "Not Found"})
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.answer(401, {"detail": "unauthorized"})
        self.answer(*kanban_session_cards.answer(BOARD, json.loads(raw), allow_all_sessions=True))

def exit_with_parent(parent):
    # A test binary that is killed runs no cleanup; do not outlive it.
    while os.getppid() == parent:
        time.sleep(1)
    os._exit(0)

threading.Thread(target=exit_with_parent, args=(os.getppid(),), daemon=True).start()
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.serve_forever()
`
)

// fixtureBoardServer serves kanbanCardsPath over the kanban.db at db and
// returns its URL. Skips without python3, as the fixtures that build the
// database do.
func fixtureBoardServer(t *testing.T, db string) string {
	t.Helper()
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 not on PATH; the kanban fixture needs it")
	}
	moduleDir, err := filepath.Abs(kanbanQueryModuleDir)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(moduleDir, "kanban_session_cards.py")); err != nil {
		t.Fatalf("the shipped card query is not where this package expects it: %v", err)
	}
	cmd := exec.Command("python3", "-c", fixtureBoardScript, moduleDir, db, fixtureBoardKey, kanbanCardsPath)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatalf("starting the fixture board server: %v", err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	})
	port := make(chan string, 1)
	go func() {
		line, _ := bufio.NewReader(stdout).ReadString('\n')
		port <- strings.TrimSpace(line)
	}()
	select {
	case p := <-port:
		if p == "" {
			t.Fatalf("the fixture board server did not start: %s", stderr.String())
		}
		return "http://127.0.0.1:" + p
	case <-time.After(fixtureBoardStartTimeout):
		t.Fatalf("the fixture board server did not print its port within %s: %s", fixtureBoardStartTimeout, stderr.String())
		return ""
	}
}

// fixtureBoardReader is a bridge with nothing but a session store to ask: the
// fixture board's.
func fixtureBoardReader(t *testing.T, db string) *Bridge {
	t.Helper()
	return &Bridge{cfg: Config{RouteURL: fixtureBoardServer(t, db), RouteKey: fixtureBoardKey, Logger: discardLogger()}, routeClient: newAPIClient()}
}

// useKanbanBoard has every bridge in the test read its card wait from the
// kanban.db at db, whatever session store the bridge is configured with.
func useKanbanBoard(t *testing.T, db string) {
	t.Helper()
	reader := fixtureBoardReader(t, db)
	prev := kanbanCardsReader
	kanbanCardsReader = func(_ *Bridge, ctx context.Context, sessionID string, sinceUnix int64, trackedIDs []string) ([]kanbanCardRow, error) {
		return reader.readSessionKanbanCards(ctx, sessionID, sinceUnix, trackedIDs)
	}
	t.Cleanup(func() { kanbanCardsReader = prev })
}

// queryFixtureCards is one poll of the kanban.db at db.
func queryFixtureCards(t *testing.T, ctx context.Context, db, sessionID string, sinceUnix int64, trackedIDs []string) ([]kanbanCardRow, error) {
	t.Helper()
	return fixtureBoardReader(t, db).readSessionKanbanCards(ctx, sessionID, sinceUnix, trackedIDs)
}

// answeredNoBoard answers a card poll the way a session store whose agent has
// no kanban.db does, and reports whether r was one. The stores that stand in
// for session-kv in other tests call it first: a console, MCP or door turn
// polls the board once before it ends, and those tests are about the
// store's other routes.
func answeredNoBoard(w http.ResponseWriter, r *http.Request) bool {
	if r.Method != http.MethodPost || r.URL.Path != kanbanCardsPath {
		return false
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, `{"board":false,"cards":[]}`)
	return true
}

// cardsStore is a session store that answers kanbanCardsPath with a fixed
// status and body, and records what it was asked.
type cardsStore struct {
	srv   *httptest.Server
	polls atomic.Int32
	auth  atomic.Value
	body  atomic.Value
}

func newCardsStore(t *testing.T, status int, answer string) *cardsStore {
	t.Helper()
	s := &cardsStore{}
	s.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != kanbanCardsPath {
			http.NotFound(w, r)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		s.auth.Store(r.Header.Get("Authorization"))
		s.body.Store(string(raw))
		s.polls.Add(1)
		w.WriteHeader(status)
		_, _ = io.WriteString(w, answer)
	}))
	t.Cleanup(s.srv.Close)
	return s
}

func cardsBridge(url string) *Bridge {
	return &Bridge{cfg: Config{RouteURL: url, RouteKey: "kv-key", APIConnectRetry: time.Minute, Logger: discardLogger()}, routeClient: newAPIClient()}
}

// A poll asks the session store, under its bearer, for the session's cards
// since the task began and the ones the wait tracks.
func TestACardPollAsksTheSessionStore(t *testing.T) {
	store := newCardsStore(t, http.StatusOK, `{"board":true,"cards":[{"id":"t_1","title":"Check prod-a","status":"blocked","block_payload":"{}","block_event_id":7}]}`)
	rows, err := cardsBridge(store.srv.URL+"/").readSessionKanbanCards(context.Background(), "a2a-ctx-1", 1234, []string{"t_0", "t_1"})
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 || rows[0].ID != "t_1" || rows[0].Status != "blocked" || rows[0].BlockEventID != 7 {
		t.Fatalf("rows = %+v, want the store's one card", rows)
	}
	if got := store.auth.Load(); got != "Bearer kv-key" {
		t.Errorf("Authorization = %q, want the session-kv bearer", got)
	}
	var asked kanbanCardsRequest
	if err := json.Unmarshal([]byte(store.body.Load().(string)), &asked); err != nil {
		t.Fatal(err)
	}
	if asked.SessionID != "a2a-ctx-1" || asked.Since != 1234 || strings.Join(asked.Tracked, ",") != "t_0,t_1" {
		t.Errorf("request = %+v, want the session, the task's start and the tracked ids", asked)
	}
}

// What each answer of the store is to the wait.
func TestACardPollReadsEachAnswerOfTheStore(t *testing.T) {
	for name, tc := range map[string]struct {
		status int
		body   string
		want   error
		reason string
	}{
		"no board yet":                         {status: http.StatusOK, body: `{"board":false,"cards":[]}`, want: errKanbanNoBoard},
		"an answer without the board field":    {status: http.StatusOK, body: `{}`, want: errKanbanNoBoard},
		"an agent that predates the endpoint":  {status: http.StatusNotFound, body: `{"detail":"Not Found"}`, want: errKanbanReadUnsupported},
		"an agent that serves the path as GET": {status: http.StatusMethodNotAllowed, body: `{"detail":"Method Not Allowed"}`, want: errKanbanReadUnsupported},
		"an unreadable board":                  {status: http.StatusServiceUnavailable, body: `{"detail":"the kanban board could not be read: file is not a database"}`, reason: "file is not a database"},
		"a refused key":                        {status: http.StatusUnauthorized, body: `{"detail":"unauthorized"}`, reason: "HTTP 401"},
		"an answer that is not JSON":           {status: http.StatusOK, body: `Traceback`, reason: "invalid character"},
	} {
		t.Run(name, func(t *testing.T) {
			store := newCardsStore(t, tc.status, tc.body)
			_, err := cardsBridge(store.srv.URL).readSessionKanbanCards(context.Background(), "a2a-ctx-1", 0, nil)
			switch {
			case err == nil:
				t.Fatal("err = nil, want the poll to fail")
			case tc.want != nil && !errors.Is(err, tc.want):
				t.Fatalf("err = %v, want %v", err, tc.want)
			case tc.want == nil && (errors.Is(err, errKanbanNoBoard) || errors.Is(err, errKanbanReadUnsupported) || !strings.Contains(err.Error(), tc.reason)):
				t.Fatalf("err = %v, want a failed poll naming %q", err, tc.reason)
			}
		})
	}
}

// A bridge with no session store to ask has no board to wait on, and says so
// once, at Error, naming the key: the read of kanban.db this replaced needed
// none, so a sidecar declared without it used to wait and no turn fails now.
func TestACardPollWithoutASessionStoreHasNoBoard(t *testing.T) {
	for name, cfg := range map[string]Config{
		"no URL": {RouteKey: "kv-key"},
		"no key": {RouteURL: "http://127.0.0.1:1"},
	} {
		var logs bytes.Buffer
		cfg.Logger = slog.New(slog.NewJSONHandler(&logs, nil))
		b := &Bridge{cfg: cfg, routeClient: newAPIClient()}
		for range 3 {
			_, err := b.readSessionKanbanCards(context.Background(), "a2a-ctx-1", 0, nil)
			if !errors.Is(err, errKanbanNoBoard) || !errors.Is(err, errKanbanNoStore) {
				t.Errorf("%s: err = %v, want errKanbanNoStore, which is errKanbanNoBoard", name, err)
			}
		}
		if n := strings.Count(logs.String(), `"level":"ERROR"`); n != 1 {
			t.Errorf("%s: %d error lines over three polls, want one:\n%s", name, n, logs.String())
		}
		for _, want := range []string{"the card wait is off", RouteKeyEnv, DefaultRouteURL} {
			if !strings.Contains(logs.String(), want) {
				t.Errorf("%s: the log line does not name %q:\n%s", name, want, logs.String())
			}
		}
	}
}

// A board that is simply not there yet is not the bridge's misconfiguration:
// nothing is logged for it.
func TestAnAbsentBoardIsNotLoggedAsAMissingStore(t *testing.T) {
	store := newCardsStore(t, http.StatusOK, `{"board":false,"cards":[]}`)
	var logs bytes.Buffer
	b := cardsBridge(store.srv.URL)
	b.cfg.Logger = slog.New(slog.NewJSONHandler(&logs, nil))
	if _, err := b.readSessionKanbanCards(context.Background(), "a2a-ctx-1", 0, nil); !errors.Is(err, errKanbanNoBoard) || errors.Is(err, errKanbanNoStore) {
		t.Fatalf("err = %v, want errKanbanNoBoard and not errKanbanNoStore", err)
	}
	if logs.Len() != 0 {
		t.Errorf("an absent board logged: %s", logs.String())
	}
}

// waitOnCards runs waitForKanbanCards for a turn that filed cards, against
// the bridge's own session store, and returns its result.
func waitOnCards(t *testing.T, b *Bridge, within time.Duration) (string, bool) {
	t.Helper()
	sessionID := "a2a-ctx-1"
	run := &taskRun{origin: &lib.Envelope{TaskID: "task-cards", ContextID: "ctx-1", CorrelationID: "corr-task-cards"}, state: stateRunning, answerHeld: true}
	act := newSessionActivityState(sessionID, false)
	act.cardsFiled.Store(true)
	close(act.done)
	run.act.Store(act)
	type result struct {
		text string
		ok   bool
	}
	out := make(chan result, 1)
	go func() {
		text, _, ok := b.waitForKanbanCards(run, context.Background(), act, sessionID, time.Now().Unix()-60, 1, "The turn's own answer.")
		out <- result{text, ok}
	}()
	select {
	case r := <-out:
		return r.text, r.ok
	case <-time.After(within):
		t.Fatalf("the wait did not end within %v", within)
		return "", false
	}
}

// With no board the wait ends at once with the turn's own text, as it did
// when the bridge found no kanban.db.
func TestACardWaitWithNoBoardEndsWithTheTurnsAnswer(t *testing.T) {
	store := newCardsStore(t, http.StatusOK, `{"board":false,"cards":[]}`)
	text, ok := waitOnCards(t, cardsBridge(store.srv.URL), 5*time.Second)
	if text != "The turn's own answer." || !ok {
		t.Fatalf("wait = (%q, %v), want the turn's answer", text, ok)
	}
	if n := store.polls.Load(); n != 1 {
		t.Errorf("polls = %d, want one: there is nothing to wait on", n)
	}
}

// A bridge rolled ahead of its agent container (the store has no card
// endpoint) ends the wait on the first poll with the turn's own text, rather
// than failing the task or polling a path that will never answer.
func TestACardWaitAgainstAnOlderAgentEndsWithTheTurnsAnswer(t *testing.T) {
	store := newCardsStore(t, http.StatusNotFound, `{"detail":"Not Found"}`)
	text, ok := waitOnCards(t, cardsBridge(store.srv.URL), 5*time.Second)
	if text != "The turn's own answer." || !ok {
		t.Fatalf("wait = (%q, %v), want the turn's answer", text, ok)
	}
	if n := store.polls.Load(); n != 1 {
		t.Errorf("polls = %d, want one: no later poll can do better", n)
	}
}

// fastCardPolls runs the card wait's polls every few milliseconds for the
// test, so its failure accounting can be watched over hundreds of polls.
func fastCardPolls(t *testing.T) {
	t.Helper()
	prev := kanbanPollEvery
	kanbanPollEvery = cardPollTestTick
	t.Cleanup(func() { kanbanPollEvery = prev })
}

// cardWait is one run of waitForKanbanCards over a bridge, for the tests of
// what the wait does with a store that refuses.
type cardWait struct {
	text  string
	ok    bool
	took  time.Duration
	polls int
	// filedAfter is whether the turn's cards are still marked filed when
	// the wait ends: what makes the terminal say they are pending.
	filedAfter bool
	// settled is the wait's report that a board read found no card left
	// running.
	settled bool
}

// runCardWait runs waitForKanbanCards under ctx, for a turn that filed cards
// or one that filed none, counting the polls it makes.
func runCardWait(t *testing.T, b *Bridge, ctx context.Context, filed bool) cardWait {
	t.Helper()
	sessionID := "a2a-ctx-1"
	run := &taskRun{origin: &lib.Envelope{TaskID: "task-cards", ContextID: "ctx-1", CorrelationID: "corr-task-cards"}, state: stateRunning, answerHeld: true}
	act := newSessionActivityState(sessionID, false)
	act.cardsFiled.Store(filed)
	close(act.done)
	run.act.Store(act)
	var w cardWait
	read := kanbanCardsReader
	kanbanCardsReader = func(b *Bridge, ctx context.Context, sessionID string, sinceUnix int64, trackedIDs []string) ([]kanbanCardRow, error) {
		w.polls++
		return read(b, ctx, sessionID, sinceUnix, trackedIDs)
	}
	defer func() { kanbanCardsReader = read }()
	start := time.Now()
	w.text, w.settled, w.ok = b.waitForKanbanCards(run, ctx, act, sessionID, time.Now().Unix()-60, 1, "The turn's own answer.")
	w.took = time.Since(start)
	w.filedAfter = act.cardsFiled.Load()
	return w
}

// refusingURL is a URL nothing listens at.
func refusingURL(t *testing.T) string {
	t.Helper()
	return "http://" + freeLoopbackAddr(t)
}

// answeringAPI is an API server URL that accepts connections: the agent
// container's API server, up.
func answeringAPI(t *testing.T) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	t.Cleanup(srv.Close)
	return srv.URL + "/v1/chat/completions"
}

// storeBridge is a bridge whose session store is at storeURL and whose API
// server is at apiURL, logging to the returned buffer.
func storeBridge(storeURL, apiURL string) (*Bridge, *bytes.Buffer) {
	var logs bytes.Buffer
	b := cardsBridge(storeURL)
	b.cfg.APIURL = apiURL
	b.cfg.Logger = slog.New(slog.NewJSONHandler(&logs, nil))
	return b, &logs
}

// errRefused is what a dial to a closed port returns.
func errRefused() error {
	return &net.OpError{Op: "dial", Net: "tcp", Err: os.NewSyscallError("connect", syscall.ECONNREFUSED)}
}

// readCardsWith has every poll of the test answered by read.
func readCardsWith(t *testing.T, read func(poll int) ([]kanbanCardRow, error)) {
	t.Helper()
	prev := kanbanCardsReader
	poll := 0
	kanbanCardsReader = func(_ *Bridge, _ context.Context, _ string, _ int64, _ []string) ([]kanbanCardRow, error) {
		poll++
		return read(poll)
	}
	t.Cleanup(func() { kanbanCardsReader = prev })
}

// State (a), the agent container restarting: the session store and the API
// server both refuse. For a turn that filed cards the refused polls are not
// failed reads inside the restart window: the wait goes on past any number
// of them, until the task's deadline ends it with the turn's answer.
// Counting them would end it after kanbanMaxQueryFailures polls, a fraction
// of this test's deadline.
func TestACardWaitRidesOutARestartingContainer(t *testing.T) {
	fastCardPolls(t)
	b, logs := storeBridge(refusingURL(t), refusingURL(t)+"/v1/chat/completions")
	b.cfg.CardWaitStoreRestart = time.Hour
	const deadline = 2 * time.Second
	ctx, cancel := context.WithTimeout(context.Background(), deadline)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if w.text != "The turn's own answer." || !w.ok {
		t.Fatalf("wait = (%q, %v), want the turn's answer at the deadline", w.text, w.ok)
	}
	if ctx.Err() == nil || w.took < deadline-cardPollTestTick || w.polls <= kanbanMaxQueryFailures {
		t.Fatalf("the wait ended after %s and %d polls, before its %s deadline: refused polls inside the window were counted as failed reads", w.took, w.polls, deadline)
	}
	if b.storeDown.Load() {
		t.Error("a restarting container marked the session store down")
	}
	// The deadline's own line aside, a restart inside its window is not a
	// failed read and not a dead store.
	for _, unwanted := range []string{"can't read the kanban board", "its process is gone", `"level":"ERROR"`} {
		if strings.Contains(logs.String(), unwanted) {
			t.Errorf("a restart inside its window logged %q:\n%s", unwanted, logs.String())
		}
	}
}

// State (a) past the window: a container still refusing is a failed read
// like any other. The wait counts kanbanMaxQueryFailures of them and ends
// with the turn's own text, rather than holding the turn to its deadline.
func TestACardWaitGivesUpOnAContainerRestartingPastTheWindow(t *testing.T) {
	fastCardPolls(t)
	b, _ := storeBridge(refusingURL(t), refusingURL(t)+"/v1/chat/completions")
	const window = 300 * time.Millisecond
	b.cfg.CardWaitStoreRestart = window
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if w.text != "The turn's own answer." || !w.ok {
		t.Fatalf("wait = (%q, %v), want the turn's answer", w.text, w.ok)
	}
	if ctx.Err() != nil {
		t.Fatalf("the wait ran to its deadline (%s): a store refusing past the window never ended it", w.took)
	}
	if w.took < window {
		t.Fatalf("the wait ended after %s, inside the %s window", w.took, window)
	}
}

// State (a), a turn that filed no cards: there is nothing on the board to
// wait for, so the turn ends at once with its own text, restart or not.
func TestACardWaitForATurnWithoutCardsDoesNotWaitOnARestartingContainer(t *testing.T) {
	fastCardPolls(t)
	b, logs := storeBridge(refusingURL(t), refusingURL(t)+"/v1/chat/completions")
	b.cfg.CardWaitStoreRestart = time.Hour
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	w := runCardWait(t, b, ctx, false)
	if w.text != "The turn's own answer." || !w.ok || w.polls != 1 || ctx.Err() != nil {
		t.Fatalf("wait = (%q, %v) after %d polls and %s, want the turn's answer after one poll", w.text, w.ok, w.polls, w.took)
	}
	if logs.Len() != 0 {
		t.Errorf("a turn with no cards logged on a restarting container:\n%s", logs.String())
	}
}

// State (b), the session store's process gone while the container runs on:
// the store refuses and the API server answers. A turn that filed no cards
// ends at once with its own text, on one poll, however long the restart
// window is. The store is marked down, and that is logged once: three such
// turns leave one line, not three.
func TestACardWaitForATurnWithoutCardsEndsAtOnceOnADeadStore(t *testing.T) {
	fastCardPolls(t)
	b, logs := storeBridge(refusingURL(t), answeringAPI(t))
	b.cfg.CardWaitStoreRestart = time.Hour
	for turn := range 3 {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		w := runCardWait(t, b, ctx, false)
		expired := ctx.Err() != nil
		cancel()
		if w.text != "The turn's own answer." || !w.ok || w.polls != 1 || expired {
			t.Fatalf("turn %d: wait = (%q, %v) after %d polls and %s, want the turn's answer after one poll", turn, w.text, w.ok, w.polls, w.took)
		}
	}
	if !b.storeDown.Load() {
		t.Error("a store that refuses while the API server answers was not marked down")
	}
	if n := strings.Count(logs.String(), `"level":"WARN"`); n != 1 || !strings.Contains(logs.String(), "its process is gone") {
		t.Errorf("%d warnings over three turns, want the one that the store is down:\n%s", n, logs.String())
	}
	if strings.Contains(logs.String(), "can't read the kanban board") || strings.Contains(logs.String(), `"level":"ERROR"`) {
		t.Errorf("a turn with no cards logged an unreadable board:\n%s", logs.String())
	}
}

// State (c), a dead store under a turn that did file cards: the cards exist
// and cannot be read. The wait gets no restart window, since nothing is
// restarting; it counts kanbanMaxQueryFailures refused polls, in case the
// store comes back, and ends with the turn's own text and its cards still
// marked filed, which is what makes the terminal say they are pending.
func TestACardWaitOnADeadStoreCountsItsPollsOutAndLeavesTheCardsPending(t *testing.T) {
	fastCardPolls(t)
	b, logs := storeBridge(refusingURL(t), answeringAPI(t))
	b.cfg.CardWaitStoreRestart = time.Hour
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if w.text != "The turn's own answer." || !w.ok {
		t.Fatalf("wait = (%q, %v), want the turn's answer", w.text, w.ok)
	}
	if ctx.Err() != nil {
		t.Fatalf("the wait ran to its deadline (%s, %d polls): a dead store was given the restart window", w.took, w.polls)
	}
	if w.polls != kanbanMaxQueryFailures {
		t.Fatalf("polls = %d, want %d: the bounded wait a store that may come back is given", w.polls, kanbanMaxQueryFailures)
	}
	if !w.filedAfter {
		t.Error("the turn's cards are no longer marked filed, so its terminal would not say they are pending")
	}
	if !b.storeDown.Load() {
		t.Error("the dead store was not marked down")
	}
	for _, want := range []string{"its process is gone", "the kanban board stayed unreadable"} {
		if !strings.Contains(logs.String(), want) {
			t.Errorf("the log does not say %q:\n%s", want, logs.String())
		}
	}
}

// State (d), the store back mid-wait: a dead store that answers again inside
// the bounded wait is read as if it had never gone, and the card that
// settles is the task's answer.
func TestACardWaitReadsAStoreThatComesBack(t *testing.T) {
	fastCardPolls(t)
	const refusedPolls = kanbanMaxQueryFailures / 2
	readCardsWith(t, func(poll int) ([]kanbanCardRow, error) {
		if poll <= refusedPolls {
			return nil, errRefused()
		}
		return []kanbanCardRow{{ID: "t_1", Title: "Check prod-a", Status: "done", SessionID: "a2a-ctx-1", Result: "prod-a is healthy."}}, nil
	})
	_, url := startServer(t)
	b := startAPIBridge(t, url, newAPIStub(t, nil), nil) // its API stub answers: the store alone is down
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if !w.ok || !strings.Contains(w.text, "prod-a is healthy.") || w.polls != refusedPolls+1 {
		t.Fatalf("wait = (%q, %v) after %d polls, want the settled card's report on poll %d", w.text, w.ok, w.polls, refusedPolls+1)
	}
}

// A poll the store answers clears the down mark, as any other session-store
// request does, and says so once.
func TestACardPollTheStoreAnswersClearsItsDownMark(t *testing.T) {
	store := newCardsStore(t, http.StatusOK, `{"board":true,"cards":[]}`)
	b, logs := storeBridge(store.srv.URL, "")
	b.storeDown.Store(true)
	for range 2 {
		if _, err := b.readSessionKanbanCards(context.Background(), "a2a-ctx-1", 0, nil); err != nil {
			t.Fatal(err)
		}
	}
	if b.storeDown.Load() {
		t.Error("the store answered and is still marked down")
	}
	if n := strings.Count(logs.String(), "the session store is answering again"); n != 1 {
		t.Errorf("%d \"answering again\" lines over two polls, want one:\n%s", n, logs.String())
	}
}

// The window is for one run of refusals: a container that answers again
// starts it afresh. Two restarts, each inside the window but longer than it
// together, do not end the wait, and the card that settles after them is the
// task's answer.
func TestACardWaitsRestartWindowBeginsAgainOnceTheStoreAnswers(t *testing.T) {
	fastCardPolls(t)
	const (
		window      = 3 * time.Second
		firstOutage = 1500 * time.Millisecond
		answering   = 300 * time.Millisecond
		// Ends past the first window by more than kanbanMaxQueryFailures
		// polls, so a window that did not begin again would count it out.
		secondOutage = 2 * time.Second
	)
	card := func(status, result string) []kanbanCardRow {
		return []kanbanCardRow{{ID: "t_1", Title: "Check prod-a", Status: status, SessionID: "a2a-ctx-1", Result: result}}
	}
	start := time.Now()
	readCardsWith(t, func(int) ([]kanbanCardRow, error) {
		switch at := time.Since(start); {
		case at < firstOutage:
			return nil, errRefused()
		case at < firstOutage+answering:
			return card("running", ""), nil
		case at < firstOutage+answering+secondOutage:
			return nil, errRefused()
		default:
			return card("done", "prod-a is healthy."), nil
		}
	})

	_, url := startServer(t)
	b := startAPIBridge(t, url, newAPIStub(t, nil), func(c *Config) { c.CardWaitStoreRestart = window })
	// The container is restarting: the API server refuses along with the store.
	b.cfg.APIURL = refusingURL(t) + "/v1/chat/completions"
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if !w.ok || !strings.Contains(w.text, "prod-a is healthy.") {
		t.Fatalf("wait = (%q, %v) after %s, want the settled card's report: the second outage was counted from the first one's start", w.text, w.ok, w.took)
	}
}

// No board, learned on a later poll because the first one was refused, ends
// the wait at once and is not logged: the same ordinary answer as on a first
// poll. Counted as a failed read it would hold the turn for
// kanbanMaxQueryFailures polls and log an unreadable board.
func TestACardWaitEndsOnALaterPollThatFindsNoBoard(t *testing.T) {
	fastCardPolls(t)
	readCardsWith(t, func(poll int) ([]kanbanCardRow, error) {
		if poll == 1 {
			return nil, errRefused()
		}
		return nil, errKanbanNoBoard
	})
	b, logs := storeBridge(refusingURL(t), refusingURL(t)+"/v1/chat/completions")
	b.cfg.CardWaitStoreRestart = time.Hour
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	w := runCardWait(t, b, ctx, true)
	if w.text != "The turn's own answer." || !w.ok || w.polls != 2 || ctx.Err() != nil {
		t.Fatalf("wait = (%q, %v) after %d polls and %s, want the turn's answer on the second poll", w.text, w.ok, w.polls, w.took)
	}
	if strings.Contains(logs.String(), `"level":"WARN"`) || strings.Contains(logs.String(), `"level":"ERROR"`) {
		t.Errorf("an absent board was logged above info:\n%s", logs.String())
	}
}

// A board the store cannot read is a failed poll that carries the store's
// status and its fixed text. The cause stays in the agent container's log:
// the text of the exception does not reach the bridge.
func TestAFailedBoardReadCarriesTheStoresAnswerNotItsException(t *testing.T) {
	db := filepath.Join(t.TempDir(), "kanban.db")
	if err := os.WriteFile(db, []byte(strings.Repeat("not a sqlite database\n", 16)), 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := queryFixtureCards(t, context.Background(), db, "a2a-ctx-1", 0, nil)
	if err == nil || errors.Is(err, errKanbanNoBoard) || !strings.Contains(err.Error(), "HTTP 503") || !strings.Contains(err.Error(), "the kanban board could not be read") {
		t.Fatalf("err = %v, want a failed poll with the store's 503 and its text", err)
	}
	if strings.Contains(err.Error(), "not a database") || strings.Contains(err.Error(), db) {
		t.Fatalf("err = %v, which carries the store's exception text", err)
	}
}

// A fixture path with no file is a board the agent has not created.
func TestAFixtureWithNoFileHasNoBoard(t *testing.T) {
	_, err := queryFixtureCards(t, context.Background(), filepath.Join(t.TempDir(), "kanban.db"), "a2a-ctx-1", 0, nil)
	if !errors.Is(err, errKanbanNoBoard) {
		t.Fatalf("err = %v, want errKanbanNoBoard", err)
	}
}
