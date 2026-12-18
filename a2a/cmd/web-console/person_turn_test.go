package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// headerLog records, per upstream request, the method, path and the value of
// personTurnHeader, then hands the request to the fake gateway.
type headerLog struct {
	next   http.Handler
	mu     sync.Mutex
	seen   []string
	relays []string
}

func (l *headerLog) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	l.mu.Lock()
	l.seen = append(l.seen, r.Method+" "+r.URL.Path+" "+r.Header.Get(personTurnHeader))
	if relay := r.Header.Get(relayHeader); relay != "" {
		l.relays = append(l.relays, r.Method+" "+r.URL.Path+" "+relay)
	}
	l.mu.Unlock()
	l.next.ServeHTTP(w, r)
}

func (l *headerLog) lines() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.seen...)
}

func (l *headerLog) relayed() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.relays...)
}

func setupHeaderLog(t *testing.T) (*fakeHermes, *headerLog, http.Handler) {
	t.Helper()
	fake := newFakeHermes()
	log := &headerLog{next: fake}
	upstream := httptest.NewServer(log)
	t.Cleanup(upstream.Close)
	s := newServer(config{HermesURL: upstream.URL, APIServerKey: testKey, ClusterName: "c1"})
	return fake, log, s.routes()
}

// assertOnlyTurnsMarked checks every upstream request: a turn post (a POST
// ending in one of turnSuffixes) carries the person-turn header and nothing
// else does.
func assertOnlyTurnsMarked(t *testing.T, lines []string, turnSuffixes ...string) {
	t.Helper()
	turns := 0
	for _, line := range lines {
		fields := strings.SplitN(line, " ", 3)
		method, path, value := fields[0], fields[1], fields[2]
		isTurn := false
		for _, suffix := range turnSuffixes {
			isTurn = isTurn || (method == http.MethodPost && strings.HasSuffix(path, suffix))
		}
		switch {
		case isTurn && value != personTurnSource:
			t.Errorf("turn %s %s carries %s=%q, want %q", method, path, personTurnHeader, value, personTurnSource)
		case !isTurn && value != "":
			t.Errorf("non-turn request %s %s carries %s=%q", method, path, personTurnHeader, value)
		}
		if isTurn {
			turns++
		}
	}
	if turns == 0 {
		t.Fatalf("no turn reached the gateway: %v", lines)
	}
}

func TestChatMarksOnlyThePersonTurn(t *testing.T) {
	_, log, h := setupHeaderLog(t)
	if rec := serve(h, chatReq(`{"message":"check pods"}`)); rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	assertOnlyTurnsMarked(t, log.lines(), "/chat")
}

func TestChatStreamMarksOnlyThePersonTurn(t *testing.T) {
	fake, log, h := setupHeaderLog(t)
	fake.mu.Lock()
	fake.stream = hermesTurnStream
	fake.mu.Unlock()
	if rec := serve(h, streamReq(`{"message":"check pods"}`)); rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	assertOnlyTurnsMarked(t, log.lines(), "/chat/stream")
}

func TestAPersonTurnCarriesNoRelayMark(t *testing.T) {
	_, log, h := setupHeaderLog(t)
	serve(h, chatReq(`{"message":"check pods"}`))
	if got := log.relayed(); len(got) != 0 {
		t.Errorf("a person's turn reached the gateway with a relay mark: %v", got)
	}
}

// A scripted caller (the CI deploy's probe) marks its turn as a machine's; the
// console passes the mark on, so the gateway does not count it.
func TestACallersRelayMarkReachesTheGateway(t *testing.T) {
	fake, log, h := setupHeaderLog(t)
	fake.mu.Lock()
	fake.stream = hermesTurnStream
	fake.mu.Unlock()
	for _, req := range []*http.Request{chatReq(`{"message":"pong"}`), streamReq(`{"message":"pong"}`)} {
		req.Header.Set(relayHeader, " ci-deploy ")
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %s", req.URL.Path, rec.Code, rec.Body.String())
		}
	}
	got := log.relayed()
	if len(got) != 2 {
		t.Fatalf("relay marks upstream = %v, want one on each turn post", got)
	}
	for _, line := range got {
		if !strings.HasPrefix(line, http.MethodPost+" /api/sessions/") || !strings.HasSuffix(line, " ci-deploy") {
			t.Errorf("relay mark %q: want the turn post carrying the trimmed value", line)
		}
	}
	assertOnlyTurnsMarked(t, log.lines(), "/chat", "/chat/stream")
}
