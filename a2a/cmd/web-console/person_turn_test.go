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
	next http.Handler
	mu   sync.Mutex
	seen []string
}

func (l *headerLog) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	l.mu.Lock()
	l.seen = append(l.seen, r.Method+" "+r.URL.Path+" "+r.Header.Get(personTurnHeader))
	l.mu.Unlock()
	l.next.ServeHTTP(w, r)
}

func (l *headerLog) lines() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.seen...)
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

// assertOnlyTurnsMarked checks every upstream request: the turn post carries
// the person-turn header and nothing else does.
func assertOnlyTurnsMarked(t *testing.T, lines []string, turnSuffix string) {
	t.Helper()
	turns := 0
	for _, line := range lines {
		fields := strings.SplitN(line, " ", 3)
		method, path, value := fields[0], fields[1], fields[2]
		isTurn := method == http.MethodPost && strings.HasSuffix(path, turnSuffix)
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
