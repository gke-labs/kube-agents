package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func doorGet(path, token string) *http.Request {
	req := httptest.NewRequest(http.MethodGet, "http://localhost:8080"+path, nil)
	if token != "" {
		req.Header.Set("Authorization", token)
	}
	return req
}

// A route answering transcript asks with entries, recording what it got.
func transcriptRoute(t *testing.T, url string, entries []lib.ConsoleTranscriptEntry, code lib.ConsoleReadCode) *[]lib.ConsoleReadAsk {
	t.Helper()
	asks := &[]lib.ConsoleReadAsk{}
	fakeReadRoute(t, url, func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op != lib.ConsoleReadTranscript {
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed}
		}
		*asks = append(*asks, ask)
		if code != "" {
			return lib.ConsoleReadAnswer{Code: code}
		}
		return lib.ConsoleReadAnswer{Transcript: entries}
	})
	return asks
}

var doorAsked = time.Date(2026, 12, 17, 9, 0, 0, 0, time.UTC)

// With the console door on, a console thread's messages are the gateway's
// transcript: each turn its ask and its answer under ids that hold across
// polls, a running turn's answer left for a later poll, and the agent API
// door not asked.
func TestAConsoleThreadReadsThroughTheGatewayWithTheDoorOn(t *testing.T) {
	s := startDoorServer(t)
	entries := []lib.ConsoleTranscriptEntry{
		{TaskID: "task-1", Asked: doorAsked, Ask: "how are the pods", Answer: "all running", State: "completed"},
		{TaskID: "task-2", Asked: doorAsked.Add(time.Minute), Ask: "and the nodes", State: "working"},
	}
	asks := transcriptRoute(t, s.ClientURL(), entries, "")
	fake, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)

	rec := serve(srv.routes(), doorGet("/api/sessions/"+defaultTestSessionID+"/messages", "Bearer tok"))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	got := decode[sessionMessagesResponse](t, rec)
	if len(got.Messages) != 3 || got.LatestID != 3 {
		t.Fatalf("messages = %+v latest %d; want the first turn's two and the running turn's ask", got.Messages, got.LatestID)
	}
	want := []struct {
		id      int64
		role    string
		content string
	}{{1, "user", "how are the pods"}, {2, "assistant", "all running"}, {3, "user", "and the nodes"}}
	for i, w := range want {
		m := got.Messages[i]
		if m.ID != w.id || m.Role != w.role || m.Content != w.content || m.Timestamp == nil {
			t.Fatalf("message %d = %+v, want %+v", i, m, w)
		}
	}
	if len(*asks) != 1 || (*asks)[0].Token != "Bearer tok" || (*asks)[0].Conversation != "console:0123456789abcdef0123456789abcdef" {
		t.Fatalf("asks = %+v", *asks)
	}

	// The running turn ends: a poll after the mark gets its answer alone.
	entries[1].Answer, entries[1].State = "two nodes", "completed"
	got = decode[sessionMessagesResponse](t, serve(srv.routes(), doorGet("/api/sessions/"+defaultTestSessionID+"/messages?after=3", "Bearer tok")))
	if len(got.Messages) != 1 || got.Messages[0].ID != 4 || got.Messages[0].Content != "two nodes" || got.LatestID != 4 {
		t.Fatalf("after the mark: %+v latest %d", got.Messages, got.LatestID)
	}

	tr := decode[transcriptResponse](t, serve(srv.routes(), doorGet("/api/sessions/"+defaultTestSessionID+"/transcript", "Bearer tok")))
	if tr.Kind != kindConsole || tr.Title != "how are the pods" || len(tr.Messages) != 4 {
		t.Fatalf("transcript = %+v", tr)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if n := len(fake.messageGets); n != 0 {
		t.Fatalf("the agent API door was read for %d sessions: %v", n, fake.messageGets)
	}
}

// An expired turn, a question no longer kept, and a failed or stopped turn
// with no answer each read as the page should say them.
func TestDoorTurnMessagesSayExpiredGoneFailedAndStopped(t *testing.T) {
	msgs, latest := doorTurnMessages([]lib.ConsoleTranscriptEntry{
		{Asked: doorAsked, Expired: true},
		{Asked: doorAsked, Answer: "done", State: "completed"},
		{Asked: doorAsked, Ask: "x", State: "failed"},
		{Asked: doorAsked, Ask: "y", State: "canceled"},
	}, 0)
	if latest != 8 || len(msgs) != 8 {
		t.Fatalf("latest %d, %d messages", latest, len(msgs))
	}
	for i, want := range []string{doorExpiredText, doorExpiredText, doorAskGoneText, "done", "x", "⚠️ This turn failed.", "y", "This turn was stopped."} {
		if msgs[i].Content != want {
			t.Fatalf("message %d = %q, want %q", i, msgs[i].Content, want)
		}
	}
}

// A read with no login token isn't sent: the page is told history needs
// the ingress login. A route's refusals map to the page's errors.
func TestADoorReadWithoutALoginAndTheRoutesRefusals(t *testing.T) {
	s := startDoorServer(t)
	asks := transcriptRoute(t, s.ClientURL(), nil, "")
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	rec := serve(srv.routes(), doorGet("/api/sessions/"+defaultTestSessionID+"/messages", ""))
	if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "history_needs_login") || len(*asks) != 0 {
		t.Fatalf("no login: %d %s, %d asks", rec.Code, rec.Body.String(), len(*asks))
	}

	for code, want := range map[lib.ConsoleReadCode]struct {
		status int
		code   string
	}{
		lib.ConsoleReadRefused:     {http.StatusUnauthorized, "login_refused"},
		lib.ConsoleReadNotFound:    {http.StatusNotFound, "session_not_found"},
		lib.ConsoleReadUnavailable: {http.StatusServiceUnavailable, "gateway_unavailable"},
		lib.ConsoleReadUnchecked:   {http.StatusServiceUnavailable, "gateway_unavailable"},
		lib.ConsoleReadMalformed:   {http.StatusInternalServerError, "read_malformed"},
	} {
		bus := startDoorServer(t)
		transcriptRoute(t, bus.ClientURL(), nil, code)
		_, srv := setupServer(t)
		srv.door = testDoor(t, bus.ClientURL())
		srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
		rec := serve(srv.routes(), doorGet("/api/sessions/"+defaultTestSessionID+"/messages", "Bearer tok"))
		if rec.Code != want.status || !strings.Contains(rec.Body.String(), want.code) {
			t.Errorf("%s: %d %s, want %d %s", code, rec.Code, rec.Body.String(), want.status, want.code)
		}
	}
}
