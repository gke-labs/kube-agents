package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestActiveTurnsInStatusAndConflictDetail(t *testing.T) {
	hermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/health":
			w.WriteHeader(http.StatusOK)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer hermes.Close()

	s := newServer(config{
		HermesURL:   hermes.URL,
		ClusterName: "test-cluster",
	})

	const sid = "web-console-0123456789abcdef0123456789abcdef"

	// Before any turn is claimed, active_turns is omitted/empty.
	rec := httptest.NewRecorder()
	s.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status before claim = %d, want 200", rec.Code)
	}
	var st statusResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode status: %v", err)
	}
	if len(st.ActiveTurns) != 0 {
		t.Fatalf("active_turns before claim = %+v, want empty", st.ActiveTurns)
	}

	// Claim a turn and update its live status.
	if existing, ok := s.claimWithPrompt(sid, "where is the PR for this issue"); !ok || existing != nil {
		t.Fatalf("first claim failed: ok=%v existing=%+v", ok, existing)
	}
	s.updateTurnStatus(sid, "Running kanban_list: status=running")

	// /api/status reports the active turn and what it is doing.
	rec = httptest.NewRecorder()
	s.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status during claim = %d, want 200", rec.Code)
	}
	st = statusResponse{}
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode status during claim: %v", err)
	}
	if len(st.ActiveTurns) != 1 {
		t.Fatalf("active_turns len = %d, want 1", len(st.ActiveTurns))
	}
	if got := st.ActiveTurns[0]; got.SessionID != sid || got.Status != "Running kanban_list: status=running" || got.Prompt != "where is the PR for this issue" {
		t.Fatalf("unexpected active turn: %+v", got)
	}

	// Second concurrent turn on the same session returns 409 with the live step in detail.
	body, _ := json.Marshal(chatRequest{SessionID: sid, Message: "second message"})
	rec = httptest.NewRecorder()
	s.handleChat(rec, httptest.NewRequest(http.MethodPost, "/api/chat", bytes.NewReader(body)))
	if rec.Code != http.StatusConflict {
		t.Fatalf("second turn status = %d, want 409", rec.Code)
	}
	var errResp errorResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode 409 response: %v", err)
	}
	if errResp.Error != "turn_in_progress" {
		t.Fatalf("409 error = %q, want turn_in_progress", errResp.Error)
	}
	if !strings.Contains(errResp.Detail, "Running kanban_list: status=running") {
		t.Fatalf("409 detail = %q, want live step included", errResp.Detail)
	}

	// After release, active_turns is empty again.
	s.release(sid)
	rec = httptest.NewRecorder()
	s.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	st = statusResponse{}
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode status after release: %v", err)
	}
	if len(st.ActiveTurns) != 0 {
		t.Fatalf("active_turns after release = %+v, want empty", st.ActiveTurns)
	}
}
