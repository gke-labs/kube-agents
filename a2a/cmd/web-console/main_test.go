/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
)

const testKey = "test-api-key"

// callerAuthHookPath is the inference gateway's auth hook, which names the
// caller classes the page explains.
const callerAuthHookPath = "../../../charts/kube-agents/files/litellm_caller_auth.py"

// fakeHermes models the parts of the Hermes gateway API the console calls, in
// the shapes hermes-agent v2026.9.14 (tags.env) returns them from
// gateway/platforms/api_server.py: POST /api/sessions answers 201 with
// {"object":"hermes.session","session":{...}} or 409 when the ID exists;
// POST /api/sessions/{id}/chat takes {"message": ...}, answers 404 for an
// unknown session and otherwise
// {"object":"hermes.session.chat.completion","message":{"role":"assistant","content":...}};
// GET /api/sessions/{id}/messages answers 404 for an unknown session and
// otherwise {"object":"list","data":[{"id":<int>,"role":...,"content":...}]}
// in insertion order; errors are OpenAI-shaped {"error":{"message":...}}.
// Every route requires the bearer key, as the agent's auth sidecar does.
type fakeHermes struct {
	mu        sync.Mutex
	sessions  map[string]bool
	messages  map[string][]map[string]any
	nextID    int64
	lastQuery string
	// lastListQuery is the query of the latest GET /api/sessions.
	lastListQuery string
	chats         []map[string]any
	reply         string
	chatDelay     time.Duration
	chatCode      int
	// seeded holds sessions the console did not open, by ID, with their
	// source and title, as the event watcher or a chat platform creates them.
	seeded map[string]map[string]any
	// messageGets counts GET .../messages calls per session.
	messageGets map[string]int
	// stream is the raw SSE body POST .../chat/stream answers with.
	stream string
	// streamCode, when set, is the status the stream route answers with
	// instead of a stream.
	streamCode int
	streams    int
	// creates counts POST /api/sessions calls.
	creates int
	// streamGate, when set, holds the stream after `stream` is written;
	// streamTail is written once it closes. streamEnd records how the
	// stream ended: "finished" when the tail was written to a reader still
	// there, "abandoned" when the reader left first.
	streamGate   chan struct{}
	streamTail   string
	streamEnd    string
	postTurnWake string
	chatEntered  chan struct{}
	chatGate     chan struct{}
	// createDelay holds POST /api/sessions; dropSessionOnFirst forgets the
	// session on the next chat, as a replaced agent pod would.
	createDelay        time.Duration
	dropSessionOnFirst bool
	// toolName and toolContent, when set, replace the default tool row
	// written during POST .../chat. onChat, when set, is called after the
	// initial turn rows are recorded.
	toolName    string
	toolContent string
	onChat      func(sid string)
}

func newFakeHermes() *fakeHermes {
	return &fakeHermes{
		sessions: map[string]bool{}, messages: map[string][]map[string]any{}, reply: "pods are healthy",
		seeded: map[string]map[string]any{}, messageGets: map[string]int{},
	}
}

// seed adds a session another caller opened.
func (f *fakeHermes) seed(id, source, title string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sessions[id] = true
	f.seeded[id] = map[string]any{"id": id, "source": source, "title": title}
}

// post appends a message to a session, as a turn or a card's wake does.
// Callers hold f.mu. A nil content models a tool-call-only assistant row.
func (f *fakeHermes) post(sid, role string, content any) int64 {
	return f.postTool(sid, role, "", content)
}

func (f *fakeHermes) postTool(sid, role, toolName string, content any) int64 {
	f.nextID++
	row := map[string]any{"id": f.nextID, "session_id": sid, "role": role, "content": content}
	if toolName != "" {
		row["tool_name"] = toolName
	}
	f.messages[sid] = append(f.messages[sid], row)
	return f.nextID
}

// deliver models a delegated card's result landing on a session after the
// turn that filed it has returned.
func (f *fakeHermes) deliver(sid, content string) int64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.post(sid, "user", "[kanban] card completed")
	return f.post(sid, "assistant", content)
}

func (f *fakeHermes) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Authorization") != "Bearer "+testKey {
		hermesError(w, http.StatusUnauthorized, "unauthorized")
		return
	}
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/health":
		_ = json.NewEncoder(w).Encode(map[string]string{"status": "ok"})
	case r.Method == http.MethodGet && r.URL.Path == "/api/sessions":
		f.mu.Lock()
		f.lastListQuery = r.URL.RawQuery
		data := []map[string]any{{"id": "k8s-evt-00000abc", "title": "Triage k8s-evt-00000abc", "source": "api_server", "preview": "secret text"}}
		for id := range f.sessions {
			row := map[string]any{"id": id, "title": "Web console", "source": "api_server", "message_count": len(f.messages[id])}
			for k, v := range f.seeded[id] {
				row[k] = v
			}
			// Hermes filters on source when asked, as list_sessions_rich does.
			if want := r.URL.Query().Get("source"); want != "" && row["source"] != want {
				continue
			}
			data = append(data, row)
		}
		f.mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"object": "list", "data": data})
	case r.Method == http.MethodPost && r.URL.Path == "/api/sessions":
		var body map[string]string
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.mu.Lock()
		createDelay := f.createDelay
		f.mu.Unlock()
		if createDelay > 0 {
			time.Sleep(createDelay)
		}
		f.mu.Lock()
		defer f.mu.Unlock()
		f.creates++
		if f.sessions[body["session_id"]] {
			hermesError(w, http.StatusConflict, "Session already exists")
			return
		}
		f.sessions[body["session_id"]] = true
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(map[string]any{"object": "hermes.session", "session": map[string]any{"id": body["session_id"]}})
	case r.Method == http.MethodPost && strings.HasPrefix(r.URL.Path, "/api/sessions/") && strings.HasSuffix(r.URL.Path, "/chat/stream"):
		sid := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/api/sessions/"), "/chat/stream")
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.mu.Lock()
		known := f.sessions[sid]
		f.streams++
		stream, code, delay := f.stream, f.streamCode, f.chatDelay
		f.mu.Unlock()
		if !known {
			hermesError(w, http.StatusNotFound, "Session not found: "+sid)
			return
		}
		if code != 0 {
			hermesError(w, code, "upstream refused")
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		time.Sleep(delay)
		f.mu.Lock()
		if f.onChat != nil {
			f.onChat(sid)
		}
		f.mu.Unlock()
		_, _ = w.Write([]byte(stream))
		f.mu.Lock()
		gate, tail := f.streamGate, f.streamTail
		f.mu.Unlock()
		if gate == nil {
			return
		}
		w.(http.Flusher).Flush()
		end := "abandoned"
		select {
		case <-gate:
			if _, err := w.Write([]byte(tail)); err == nil && r.Context().Err() == nil {
				w.(http.Flusher).Flush()
				end = "finished"
			}
		case <-r.Context().Done():
		}
		f.mu.Lock()
		f.streamEnd = end
		f.mu.Unlock()
	case r.Method == http.MethodPost && strings.HasPrefix(r.URL.Path, "/api/sessions/") && strings.HasSuffix(r.URL.Path, "/chat"):
		sid := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/api/sessions/"), "/chat")
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.mu.Lock()
		if f.dropSessionOnFirst {
			f.dropSessionOnFirst = false
			delete(f.sessions, sid)
		}
		known := f.sessions[sid]
		f.chats = append(f.chats, body)
		delay, code, reply := f.chatDelay, f.chatCode, f.reply
		entered, gate := f.chatEntered, f.chatGate
		f.chatEntered, f.chatGate = nil, nil
		f.mu.Unlock()
		if entered != nil {
			close(entered)
		}
		if gate != nil {
			<-gate
		}
		if !known {
			hermesError(w, http.StatusNotFound, "Session not found")
			return
		}
		if _, ok := body["message"].(string); !ok {
			hermesError(w, http.StatusBadRequest, "Missing 'message' field")
			return
		}
		time.Sleep(delay)
		if code != 0 {
			hermesError(w, code, "upstream refused")
			return
		}
		f.mu.Lock()
		f.post(sid, "user", body["message"])
		f.post(sid, "assistant", nil)
		toolName, toolContent, onChat := f.toolName, f.toolContent, f.onChat
		if toolContent == "" {
			toolContent = "pod list"
		}
		f.postTool(sid, "tool", toolName, toolContent)
		f.post(sid, "assistant", reply)
		if f.postTurnWake != "" {
			f.post(sid, "user", "[kanban] card completed")
			f.post(sid, "assistant", f.postTurnWake)
		}
		f.mu.Unlock()
		if onChat != nil {
			onChat(sid)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"object":     "hermes.session.chat.completion",
			"session_id": sid,
			"message":    map[string]string{"role": "assistant", "content": reply},
		})
	case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/api/sessions/") && strings.HasSuffix(r.URL.Path, "/messages"):
		sid := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/api/sessions/"), "/messages")
		f.mu.Lock()
		defer f.mu.Unlock()
		f.lastQuery = r.URL.RawQuery
		f.messageGets[sid]++
		if !f.sessions[sid] {
			hermesError(w, http.StatusNotFound, "Session not found: "+sid)
			return
		}
		// Same paging as Hermes. With order=latest, offset counts back from
		// the newest message; with order=oldest, forward from the first.
		// Either way the page comes back oldest first.
		all := f.messages[sid]
		limit, offset := len(all), 0
		if v, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil {
			limit = v
		}
		if v, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil {
			offset = v
		}
		var page []map[string]any
		if r.URL.Query().Get("order") == "oldest" {
			start := min(offset, len(all))
			page = all[start:min(start+limit, len(all))]
		} else {
			end := max(len(all)-offset, 0)
			page = all[max(end-limit, 0):end]
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"object": "list", "session_id": sid, "data": page})
	case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/api/sessions/") && !strings.Contains(strings.TrimPrefix(r.URL.Path, "/api/sessions/"), "/"):
		sid := strings.TrimPrefix(r.URL.Path, "/api/sessions/")
		f.mu.Lock()
		defer f.mu.Unlock()
		if !f.sessions[sid] {
			hermesError(w, http.StatusNotFound, "Session not found: "+sid)
			return
		}
		session := map[string]any{"id": sid, "source": "api_server", "title": "Web console"}
		for k, v := range f.seeded[sid] {
			session[k] = v
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"object": "hermes.session", "session": session})
	default:
		hermesError(w, http.StatusNotFound, "no route")
	}
}

// createCount returns how many sessions callers asked the fake to create.
func (f *fakeHermes) createCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.creates
}

// gets returns how many message reads a session has had.
func (f *fakeHermes) gets(sid string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.messageGets[sid]
}

// state returns copies of what the fake has recorded, under its lock.
func (f *fakeHermes) state() (map[string]bool, []map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	sessions := map[string]bool{}
	for k, v := range f.sessions {
		sessions[k] = v
	}
	return sessions, append([]map[string]any(nil), f.chats...)
}

func hermesError(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"message": msg}})
}

func setup(t *testing.T) (*fakeHermes, http.Handler) {
	t.Helper()
	fake, s := setupServer(t)
	return fake, s.routes()
}

// setupServer is setup for a test that changes a server field first.
func setupServer(t *testing.T) (*fakeHermes, *server) {
	t.Helper()
	fake := newFakeHermes()
	upstream := httptest.NewServer(fake)
	t.Cleanup(upstream.Close)
	cfg := config{
		HermesURL:    upstream.URL,
		APIServerKey: testKey,
		ClusterName:  "c1",
	}
	return fake, newServer(cfg)
}

// defaultTestSessionID is the page-minted ID chatReq adds to a body that
// names no session, since the console no longer mints one.
const defaultTestSessionID = "web-console-0123456789abcdef0123456789abcdef"

func chatReq(body string) *http.Request {
	var parsed map[string]any
	if err := json.Unmarshal([]byte(body), &parsed); err == nil {
		if _, has := parsed["session_id"]; !has {
			parsed["session_id"] = defaultTestSessionID
			if b, err := json.Marshal(parsed); err == nil {
				body = string(b)
			}
		}
	}
	req := httptest.NewRequest(http.MethodPost, "http://localhost:8080/api/chat", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(consoleHeader, consoleHeaderValue)
	return req
}

func serve(h http.Handler, req *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func decode[T any](t *testing.T, rec *httptest.ResponseRecorder) T {
	t.Helper()
	var v T
	if err := json.Unmarshal(rec.Body.Bytes(), &v); err != nil {
		t.Fatalf("decode %q: %v", rec.Body.String(), err)
	}
	return v
}

func TestChatUsesHermesContract(t *testing.T) {
	fake, h := setup(t)
	rec := serve(h, chatReq(`{"message":"check pods"}`))
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	got := decode[chatResponse](t, rec)
	if got.Reply != "pods are healthy" {
		t.Errorf("reply = %q, want the assistant message content", got.Reply)
	}
	if !sessionIDPattern.MatchString(got.SessionID) {
		t.Errorf("session id %q does not carry the console prefix", got.SessionID)
	}
	if got.BeforeID != 0 || got.ReplyID != 4 {
		t.Errorf("turn IDs = (before=%d, reply=%d), want (0, 4)", got.BeforeID, got.ReplyID)
	}
	second := decode[chatResponse](t, serve(h, chatReq(`{"message":"again","session_id":"`+got.SessionID+`"}`)))
	if second.BeforeID != 4 || second.ReplyID != 8 {
		t.Errorf("second turn IDs = (before=%d, reply=%d), want (4, 8)", second.BeforeID, second.ReplyID)
	}
	// When a delegated wake lands between the turn's assistant row (12) and
	// the post-turn replyMessageID read (rows 13 and 14), ReplyID still names
	// the turn's own assistant row (12) so the page shows row 14 as an update.
	fake.mu.Lock()
	fake.postTurnWake = "delegated card finished right after turn"
	fake.mu.Unlock()
	third := decode[chatResponse](t, serve(h, chatReq(`{"message":"third","session_id":"`+got.SessionID+`"}`)))
	if third.BeforeID != 8 || third.ReplyID != 12 {
		t.Errorf("third turn IDs with post-turn wake = (before=%d, reply=%d), want (8, 12)", third.BeforeID, third.ReplyID)
	}
	_, chats := fake.state()
	if len(chats) != 3 || chats[0]["message"] != "check pods" {
		t.Fatalf("upstream chat body = %v, want {\"message\": \"check pods\"}", chats)
	}
	if _, has := chats[0]["content"]; has {
		t.Errorf("upstream chat body still sends a content field: %v", chats[0])
	}
}

func TestEachNewChatGetsItsOwnSession(t *testing.T) {
	_, h := setup(t)
	sidA := "web-console-" + strings.Repeat("a", 32)
	sidB := "web-console-" + strings.Repeat("b", 32)
	a := decode[chatResponse](t, serve(h, chatReq(`{"message":"one","session_id":"`+sidA+`"}`)))
	b := decode[chatResponse](t, serve(h, chatReq(`{"message":"two","session_id":"`+sidB+`"}`)))
	if a.SessionID != sidA || b.SessionID != sidB || a.SessionID == b.SessionID {
		t.Fatalf("two browser tabs with distinct client-minted IDs were not kept distinct: a=%q b=%q", a.SessionID, b.SessionID)
	}
	c := decode[chatResponse](t, serve(h, chatReq(`{"message":"three","session_id":"`+a.SessionID+`"}`)))
	if c.SessionID != a.SessionID || c.BeforeID != a.ReplyID {
		t.Errorf("a named console session was not reused: got session=%q before=%d, want %q before=%d", c.SessionID, c.BeforeID, a.SessionID, a.ReplyID)
	}
}

func TestChatRefusesForeignSessionIDs(t *testing.T) {
	fake, h := setup(t)
	for _, sid := range []string{"", "web-console-../../x", "web-console-ABC", "../api/sessions"} {
		raw := `{"message":"hi","session_id":` + strconv.Quote(sid) + `}`
		rec := serve(h, chatReq(raw))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("session %q: status %d, want 400", sid, rec.Code)
		}
	}
	if _, chats := fake.state(); len(chats) != 0 {
		t.Errorf("a refused session still reached Hermes: %v", chats)
	}
	if fake.createCount() != 0 {
		t.Errorf("a refused session created %d sessions", fake.createCount())
	}
}

func TestChatRepliesIntoAnAgentSession(t *testing.T) {
	fake, h := setup(t)
	fake.seed("k8s-evt-0000000a", "api_server", "Triage k8s-evt-0000000a")
	fake.seed("cron-daily-report-20261006", "api_server", "Triage cron-daily-report-20261006")
	for _, sid := range []string{"k8s-evt-0000000a", "cron-daily-report-20261006"} {
		rec := serve(h, chatReq(`{"message":"is it fixed?","session_id":"`+sid+`"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %s", sid, rec.Code, rec.Body.String())
		}
		if got := decode[chatResponse](t, rec); got.SessionID != sid {
			t.Errorf("reply went to %q, want %q", got.SessionID, sid)
		}
	}
	if fake.createCount() != 0 {
		t.Errorf("a reply into an agent session created %d sessions", fake.createCount())
	}
}

func TestChatRefusesAgentSessionRepliesWhenChatPlatformIsEnabled(t *testing.T) {
	fake, s := setupServer(t)
	s.cfg.ChatPlatform = "Slack"
	h := s.routes()
	fake.seed("k8s-evt-0000000a", "api_server", "Triage k8s-evt-0000000a")
	fake.seed("cron-daily-report-20261006", "api_server", "Triage cron-daily-report-20261006")
	fake.mu.Lock()
	fake.post("k8s-evt-0000000a", "user", "triage this")
	fake.mu.Unlock()

	status := decode[statusResponse](t, serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)))
	if status.ChatPlatform != "Slack" {
		t.Errorf("status.ChatPlatform = %q, want Slack", status.ChatPlatform)
	}
	tr := decode[transcriptResponse](t, serve(h, transcriptReq("k8s-evt-0000000a")))
	if tr.ChatPlatform != "Slack" {
		t.Errorf("transcript.ChatPlatform = %q, want Slack", tr.ChatPlatform)
	}
	for _, sid := range []string{"k8s-evt-0000000a", "cron-daily-report-20261006"} {
		for _, req := range []*http.Request{
			chatReq(`{"message":"is it fixed?","session_id":"` + sid + `"}`),
			streamReq(`{"message":"is it fixed?","session_id":"` + sid + `"}`),
		} {
			rec := serve(h, req)
			if rec.Code != http.StatusForbidden {
				t.Fatalf("%s on %s: status %d, want 403: %s", req.URL.Path, sid, rec.Code, rec.Body.String())
			}
			got := decode[errorResponse](t, rec)
			if got.Error != "session_not_allowed" || !strings.Contains(got.Detail, "reply in Slack") {
				t.Errorf("%s on %s: error = %+v, want session_not_allowed naming Slack", req.URL.Path, sid, got)
			}
		}
	}
	if _, chats := fake.state(); len(chats) != 0 {
		t.Errorf("a refused agent-session reply still reached Hermes: %v", chats)
	}
	// Console's own threads remain writable when Slack is enabled.
	own := serve(h, chatReq(`{"message":"check pods"}`))
	if own.Code != http.StatusOK {
		t.Errorf("console thread turn with ChatPlatform set: status %d: %s", own.Code, own.Body.String())
	}
}

func TestChatRefusesChatPlatformAndUnknownSessions(t *testing.T) {
	fake, h := setup(t)
	fake.seed("slack-thread-1", "slack", "Triage k8s-evt-0000000b")
	fake.seed("api-other", "api_server", "Something else")
	cases := map[string]int{
		"slack-thread-1":   http.StatusForbidden,
		"api-other":        http.StatusForbidden,
		"k8s-evt-0000dead": http.StatusNotFound,
	}
	for sid, want := range cases {
		rec := serve(h, chatReq(`{"message":"hi","session_id":"`+sid+`"}`))
		if rec.Code != want {
			t.Errorf("%s: status %d, want %d: %s", sid, rec.Code, want, rec.Body.String())
		}
	}
	if _, chats := fake.state(); len(chats) != 0 {
		t.Errorf("a refused session still reached Hermes: %v", chats)
	}
	if fake.createCount() != 0 {
		t.Errorf("a refused session created %d sessions", fake.createCount())
	}
}

func TestChatDoesNotRecreateAnAgentSession(t *testing.T) {
	fake, h := setup(t)
	fake.seed("k8s-evt-0000000a", "api_server", "Triage k8s-evt-0000000a")
	// The session vanishes between the lookup and the turn, as when the
	// agent pod is replaced mid-request: the lookup still sees it.
	fake.mu.Lock()
	fake.chatCode = http.StatusNotFound
	fake.mu.Unlock()
	rec := serve(h, chatReq(`{"message":"hi","session_id":"k8s-evt-0000000a"}`))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status %d, want 404: %s", rec.Code, rec.Body.String())
	}
	if got := decode[errorResponse](t, rec); got.Error != "session_not_found" || got.SessionID != "k8s-evt-0000000a" {
		t.Errorf("error body = %+v", got)
	}
	if fake.createCount() != 0 {
		t.Errorf("an agent session was recreated (%d creates)", fake.createCount())
	}
}

func TestChatRecreatesAMissingSession(t *testing.T) {
	fake, h := setup(t)
	sid := "web-console-" + strings.Repeat("a", 32)
	// First turn on a fresh tab creates the session before runTurn when
	// latestMessageID sees 404, so runTurn succeeds in one call and reports created=true.
	rec := serve(h, chatReq(`{"message":"hi","session_id":"`+sid+`"}`))
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	if got := decode[chatResponse](t, rec); !got.Created {
		t.Errorf("first turn on fresh session: Created=false, want true")
	}
	if sessions, chats := fake.state(); !sessions[sid] || len(chats) != 1 {
		t.Errorf("want the fresh session created ahead of runTurn; sessions=%v chats=%d", sessions, len(chats))
	}
	// Normal turn on an existing session reports created=false.
	recExisting := serve(h, chatReq(`{"message":"follow up","session_id":"`+sid+`"}`))
	if recExisting.Code != http.StatusOK {
		t.Fatalf("status %d: %s", recExisting.Code, recExisting.Body.String())
	}
	if got := decode[chatResponse](t, recExisting); got.Created {
		t.Errorf("turn on existing session: Created=true, want false")
	}
	// If the agent pod's session store loses the session right before runTurn,
	// the 404 retry recreates the session, retries the turn once, and reports created=true.
	fake.mu.Lock()
	fake.dropSessionOnFirst = true
	fake.mu.Unlock()
	rec2 := serve(h, chatReq(`{"message":"again","session_id":"`+sid+`"}`))
	if rec2.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec2.Code, rec2.Body.String())
	}
	if got := decode[chatResponse](t, rec2); !got.Created {
		t.Errorf("recreated session after 404: Created=false, want true")
	}
	if sessions, chats := fake.state(); !sessions[sid] || len(chats) != 4 {
		t.Errorf("want the lost session recreated and the turn retried once; sessions=%v chats=%d", sessions, len(chats))
	}
}

func TestChatSessionCreateTimeoutReports502Not504(t *testing.T) {
	fake, srv := setupServer(t)
	srv.createTimeout = 40 * time.Millisecond
	h := srv.routes()

	sid := "web-console-" + strings.Repeat("d", 32)
	fake.mu.Lock()
	fake.sessions[sid] = true
	fake.dropSessionOnFirst = true
	fake.createDelay = 120 * time.Millisecond
	fake.mu.Unlock()

	rec := serve(h, chatReq(`{"message":"hi","session_id":"`+sid+`"}`))
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("session-create timeout inside 404 retry: status %d, want 502 (not 504): %s", rec.Code, rec.Body.String())
	}
	got := decode[errorResponse](t, rec)
	if got.Error != "session_create_failed" {
		t.Errorf("error code = %q, want session_create_failed", got.Error)
	}
}

func TestChatSurfacesUpstreamErrorsWithoutAFallback(t *testing.T) {
	fake, h := setup(t)
	fake.mu.Lock()
	fake.chatCode = http.StatusInternalServerError
	fake.mu.Unlock()
	rec := serve(h, chatReq(`{"message":"hi"}`))
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("status %d, want 502", rec.Code)
	}
	got := decode[errorResponse](t, rec)
	if !strings.Contains(got.Detail, "upstream refused") {
		t.Errorf("detail %q does not carry the gateway's message", got.Detail)
	}
	if got.SessionID == "" {
		t.Errorf("error response dropped the session id, so the page would open a new session next turn")
	}

	fake.mu.Lock()
	fake.chatCode = http.StatusTooManyRequests
	fake.mu.Unlock()
	if rec := serve(h, chatReq(`{"message":"hi"}`)); rec.Code != http.StatusServiceUnavailable {
		t.Errorf("a rate-limited gateway answered %d, want 503", rec.Code)
	}
}

func TestChatRefusesAConcurrentTurnOnOneSession(t *testing.T) {
	fake, h := setup(t)
	first := decode[chatResponse](t, serve(h, chatReq(`{"message":"start"}`)))
	entered := make(chan struct{})
	gate := make(chan struct{})
	fake.mu.Lock()
	fake.chatEntered = entered
	fake.chatGate = gate
	fake.mu.Unlock()

	body := `{"message":"x","session_id":"` + first.SessionID + `"}`
	done := make(chan int)
	go func() { done <- serve(h, chatReq(body)).Code }()
	<-entered
	if code := serve(h, chatReq(body)).Code; code != http.StatusConflict {
		t.Errorf("second turn while one is in flight: status %d, want 409", code)
	}
	close(gate)
	if code := <-done; code != http.StatusOK {
		t.Errorf("first turn: status %d", code)
	}
}

func TestChatBoundsTheRequestBody(t *testing.T) {
	_, h := setup(t)
	big := `{"message":"` + strings.Repeat("a", maxRequestBodyBytes+1) + `"}`
	if rec := serve(h, chatReq(big)); rec.Code != http.StatusRequestEntityTooLarge {
		t.Errorf("oversized body: status %d, want 413", rec.Code)
	}
}

func TestChatRequiresTheConsoleRequestShape(t *testing.T) {
	fake, h := setup(t)

	noHeader := chatReq(`{"message":"hi"}`)
	noHeader.Header.Del(consoleHeader)
	if rec := serve(h, noHeader); rec.Code != http.StatusForbidden {
		t.Errorf("missing console header: status %d, want 403", rec.Code)
	}

	form := chatReq(`{"message":"hi"}`)
	form.Header.Set("Content-Type", "text/plain")
	if rec := serve(h, form); rec.Code != http.StatusUnsupportedMediaType {
		t.Errorf("text/plain body: status %d, want 415", rec.Code)
	}

	crossOrigin := chatReq(`{"message":"hi"}`)
	crossOrigin.Header.Set("Origin", "https://evil.example")
	if rec := serve(h, crossOrigin); rec.Code != http.StatusForbidden {
		t.Errorf("cross-origin request: status %d, want 403", rec.Code)
	}

	get := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/chat", nil)
	if rec := serve(h, get); rec.Code == http.StatusOK {
		t.Errorf("GET /api/chat answered 200")
	}
	if _, chats := fake.state(); len(chats) != 0 {
		t.Errorf("a refused request reached Hermes: %v", chats)
	}
}

func TestNonLoopbackHostIsRefused(t *testing.T) {
	_, h := setup(t)
	for _, path := range []string{
		"/", "/api/status", "/api/sessions/recent", "/api/insights",
		"/api/sessions/" + sessionIDPrefix + strings.Repeat("a", 32) + "/messages",
		"/api/sessions/k8s-evt-00000abc/transcript", "/api/channels/alerts/posts",
	} {
		req := httptest.NewRequest(http.MethodGet, "http://rebind.attacker.example:8080"+path, nil)
		if rec := serve(h, req); rec.Code != http.StatusForbidden {
			t.Errorf("%s via a foreign Host: status %d, want 403", path, rec.Code)
		}
	}
	rebind := chatReq(`{"message":"hi"}`)
	rebind.Host = "rebind.attacker.example:8080"
	if rec := serve(h, rebind); rec.Code != http.StatusForbidden {
		t.Errorf("chat via a foreign Host: status %d, want 403", rec.Code)
	}
	for _, host := range []string{"localhost:8080", "127.0.0.1:8080", "[::1]:8080"} {
		req := httptest.NewRequest(http.MethodGet, "http://"+host+"/api/status", nil)
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Errorf("Host %s: status %d, want 200", host, rec.Code)
		}
	}
}

// registeredRoutes reads the method and pattern of every route routes() in
// main.go registers, so the guard tests below cover routes added later
// without anyone updating a list here.
func registeredRoutes(t *testing.T) [][2]string {
	t.Helper()
	src, err := os.ReadFile("main.go")
	if err != nil {
		t.Fatal(err)
	}
	// Any registration counts: a route with another method, or none, fails
	// here rather than being skipped by the guard checks.
	pattern := regexp.MustCompile(`mux\.Handle(?:Func)?\("(?:([A-Z]+) )?([^"]+)"`)
	var routes [][2]string
	for _, m := range pattern.FindAllStringSubmatch(string(src), -1) {
		if m[1] != http.MethodGet && m[1] != http.MethodPost {
			t.Errorf("route %q registers method %q; the guard checks cover GET and POST only", m[2], m[1])
			continue
		}
		routes = append(routes, [2]string{m[1], m[2]})
	}
	if len(routes) < 10 {
		t.Fatalf("found %d routes in main.go; the pattern no longer matches routes()", len(routes))
	}
	return routes
}

// routePath fills a route pattern's {wildcards} with a value each guard
// runs before the handler sees.
func routePath(pattern string) string {
	return regexp.MustCompile(`\{[^}]+\}`).ReplaceAllString(pattern, "x")
}

// Every route but /healthz refuses a foreign Host, and every POST route
// also refuses a request without the console header, a non-JSON body, or a
// foreign Origin. The lists come from main.go, so a route that drops
// requireLocalHost or requireConsoleRequest fails here.
func TestEveryRouteHasItsGuards(t *testing.T) {
	_, h := setup(t)
	for _, r := range registeredRoutes(t) {
		method, path := r[0], routePath(r[1])
		if path == "/healthz" || path == gatewayReadyPath {
			continue
		}
		foreign := httptest.NewRequest(method, "http://rebind.attacker.example:8080"+path, strings.NewReader(`{}`))
		foreign.Header.Set("Content-Type", "application/json")
		foreign.Header.Set(consoleHeader, consoleHeaderValue)
		if rec := serve(h, foreign); rec.Code != http.StatusForbidden {
			t.Errorf("%s %s via a foreign Host: status %d, want 403", method, path, rec.Code)
		}
		if method != http.MethodPost {
			continue
		}
		noHeader := httptest.NewRequest(method, "http://localhost:8080"+path, strings.NewReader(`{}`))
		noHeader.Header.Set("Content-Type", "application/json")
		if rec := serve(h, noHeader); rec.Code != http.StatusForbidden {
			t.Errorf("%s %s without the console header: status %d, want 403", method, path, rec.Code)
		}
		plain := httptest.NewRequest(method, "http://localhost:8080"+path, strings.NewReader(`{}`))
		plain.Header.Set("Content-Type", "text/plain")
		plain.Header.Set(consoleHeader, consoleHeaderValue)
		if rec := serve(h, plain); rec.Code != http.StatusUnsupportedMediaType {
			t.Errorf("%s %s with a text/plain body: status %d, want 415", method, path, rec.Code)
		}
		crossOrigin := httptest.NewRequest(method, "http://localhost:8080"+path, strings.NewReader(`{}`))
		crossOrigin.Header.Set("Content-Type", "application/json")
		crossOrigin.Header.Set(consoleHeader, consoleHeaderValue)
		crossOrigin.Header.Set("Origin", "https://evil.example")
		if rec := serve(h, crossOrigin); rec.Code != http.StatusForbidden {
			t.Errorf("%s %s from a foreign Origin: status %d, want 403", method, path, rec.Code)
		}
	}
}

func TestHealthzAnswersAnyHost(t *testing.T) {
	_, h := setup(t)
	req := httptest.NewRequest(http.MethodGet, "http://10.0.0.5:8080/healthz", nil)
	if rec := serve(h, req); rec.Code != http.StatusOK {
		t.Errorf("kubelet probe by pod IP: status %d, want 200", rec.Code)
	}
}

func TestStatusReportsTheAgentGateway(t *testing.T) {
	_, h := setup(t)
	rec := serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil))
	got := decode[statusResponse](t, rec)
	if !got.Agent.Healthy || got.Cluster != "c1" {
		t.Errorf("status = %+v", got)
	}
}

func TestRecentSessionsOmitsPreviewsAndMarksConsoleSessions(t *testing.T) {
	_, h := setup(t)
	mine := decode[chatResponse](t, serve(h, chatReq(`{"message":"hi"}`)))
	rec := serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/sessions/recent", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "secret text") {
		t.Errorf("session list leaked a message preview: %s", rec.Body.String())
	}
	got := decode[struct {
		Sessions []recentSession `json:"sessions"`
	}](t, rec)
	marked := map[string]bool{}
	for _, s := range got.Sessions {
		marked[s.ID] = s.Console
	}
	if !marked[mine.SessionID] || marked["k8s-evt-00000abc"] {
		t.Errorf("console flags wrong: %v", marked)
	}
}

func TestRecentSessionsReportsAnUnreachableGateway(t *testing.T) {
	cfg := config{HermesURL: "http://127.0.0.1:1"}
	h := newServer(cfg).routes()
	rec := serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/sessions/recent", nil))
	if rec.Code != http.StatusBadGateway {
		t.Errorf("unreachable gateway: status %d, want 502 so the page shows an error, not an empty list", rec.Code)
	}
}

func TestIndexIsServed(t *testing.T) {
	_, h := setup(t)
	rec := serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/", nil))
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "<html") {
		t.Errorf("index: status %d", rec.Code)
	}
}

func TestHostOnly(t *testing.T) {
	for in, want := range map[string]string{
		"localhost:8080": "localhost", "LOCALHOST": "localhost", "[::1]:8080": "::1", "127.0.0.1": "127.0.0.1",
	} {
		if got := hostOnly(in); got != want {
			t.Errorf("hostOnly(%q) = %q, want %q", in, got, want)
		}
	}
}

func messagesReq(sid, after string) *http.Request {
	target := "http://localhost:8080/api/sessions/" + sid + "/messages"
	if after != "" {
		target += "?after=" + after
	}
	return httptest.NewRequest(http.MethodGet, target, nil)
}

func TestMessagesReturnsADelegatedResultAfterTheTurnsReply(t *testing.T) {
	fake, h := setup(t)
	turn := decode[chatResponse](t, serve(h, chatReq(`{"message":"audit the fleet"}`)))

	// The page's first poll after a reply sees the turn's own messages.
	first := decode[sessionMessagesResponse](t, serve(h, messagesReq(turn.SessionID, "")))
	if len(first.Messages) != 2 ||
		first.Messages[0].Role != roleUser || first.Messages[0].Content != "audit the fleet" ||
		first.Messages[1].Role != roleAssistant || first.Messages[1].Content != turn.Reply {
		t.Fatalf("first poll = %+v, want the typed message then the reply (no tool or empty assistant rows)", first)
	}
	if first.LatestID != first.Messages[1].ID {
		t.Errorf("latest_id = %d, want the reply's ID %d", first.LatestID, first.Messages[1].ID)
	}
	if fake.lastQuery != "order=latest&limit=50&offset=0" {
		t.Errorf("upstream query = %q, want the newest page", fake.lastQuery)
	}

	resultID := fake.deliver(turn.SessionID, "audit finished: 2 findings")
	next := decode[sessionMessagesResponse](t, serve(h, messagesReq(turn.SessionID, strconv.FormatInt(first.LatestID, 10))))
	if len(next.Messages) != 2 || next.Messages[0].Role != roleUser ||
		next.Messages[1].Content != "audit finished: 2 findings" || next.Messages[1].ID != resultID {
		t.Fatalf("poll after the mark = %+v, want the wake and the delegated result", next)
	}
	if next.LatestID != resultID {
		t.Errorf("latest_id = %d, want %d", next.LatestID, resultID)
	}

	idle := decode[sessionMessagesResponse](t, serve(h, messagesReq(turn.SessionID, strconv.FormatInt(next.LatestID, 10))))
	if len(idle.Messages) != 0 || idle.LatestID != next.LatestID {
		t.Errorf("poll with nothing new = %+v, want no messages and the same mark", idle)
	}
}

func TestMessagesPagesBackPastALongTurnToTheMark(t *testing.T) {
	fake, h := setup(t)
	turn := decode[chatResponse](t, serve(h, chatReq(`{"message":"audit the fleet"}`)))
	mark := decode[sessionMessagesResponse](t, serve(h, messagesReq(turn.SessionID, ""))).LatestID

	// A result lands, then a tool-heavy turn writes more rows than one page.
	resultID := fake.deliver(turn.SessionID, "audit finished: 2 findings")
	fake.mu.Lock()
	for i := 0; i < 3*messagesPageLimit; i++ {
		fake.post(turn.SessionID, "tool", "pod list")
	}
	fake.mu.Unlock()

	got := decode[sessionMessagesResponse](t, serve(h, messagesReq(turn.SessionID, strconv.FormatInt(mark, 10))))
	if len(got.Messages) != 2 || got.Messages[1].ID != resultID {
		t.Fatalf("poll = %+v, want the result written before the long turn", got.Messages)
	}
	if got.LatestID <= resultID {
		t.Errorf("latest_id = %d, want past the turn's rows", got.LatestID)
	}
}

func TestMessagesRefusesForeignSessionIDs(t *testing.T) {
	fake, h := setup(t)
	for _, sid := range []string{"k8s-evt-00000abc", sessionIDPrefix + "xyz", sessionIDPrefix + strings.Repeat("A", 32)} {
		if rec := serve(h, messagesReq(sid, "")); rec.Code != http.StatusBadRequest {
			t.Errorf("session %q: status %d, want 400", sid, rec.Code)
		}
	}
	if fake.lastQuery != "" {
		t.Errorf("a refused poll reached Hermes")
	}
}

func TestMessagesRefusesABadMark(t *testing.T) {
	_, h := setup(t)
	sid := sessionIDPrefix + strings.Repeat("b", 32)
	for _, after := range []string{"-1", "abc", "1.5"} {
		if rec := serve(h, messagesReq(sid, after)); rec.Code != http.StatusBadRequest {
			t.Errorf("after=%q: status %d, want 400", after, rec.Code)
		}
	}
}

func TestMessagesReportsAMissingSession(t *testing.T) {
	_, h := setup(t)
	rec := serve(h, messagesReq(sessionIDPrefix+strings.Repeat("c", 32), ""))
	if rec.Code != http.StatusNotFound {
		t.Errorf("unknown session: status %d, want 404", rec.Code)
	}
}

func TestEveryResponseForbidsFraming(t *testing.T) {
	_, h := setup(t)
	reqs := []*http.Request{
		httptest.NewRequest(http.MethodGet, "http://localhost:8080/", nil),
		httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil),
		httptest.NewRequest(http.MethodGet, "http://10.0.0.5:8080/healthz", nil),
		httptest.NewRequest(http.MethodGet, "http://rebind.attacker.example:8080/", nil),
		chatReq(`{"message":"hi"}`),
	}
	for _, req := range reqs {
		rec := serve(h, req)
		if got := rec.Header().Get("Content-Security-Policy"); got != cspFrameAncestorsNone {
			t.Errorf("%s %s: Content-Security-Policy = %q", req.Method, req.URL, got)
		}
		if got := rec.Header().Get("X-Frame-Options"); got != xFrameOptionsDeny {
			t.Errorf("%s %s: X-Frame-Options = %q", req.Method, req.URL, got)
		}
	}
}

// The page's grid row must not grow with the session list. When it did, a
// long list pushed the message box below the window with no way to scroll to
// it.
func TestPageKeepsTheMessageBoxInTheWindow(t *testing.T) {
	page, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	// Each grid's one row is bounded by the window, and every column, pane
	// and list down to the scrolling element has min-height: 0, so a long
	// feed or transcript scrolls inside its pane instead of pushing either
	// message box off the bottom of the page. The rail, top bar and banner
	// keep their height.
	for selector, rules := range map[string][]string{
		".app":         {"min-height: 0;", "grid-template-rows: minmax(0, 1fr);"},
		".rail":        {"min-height: 0;"},
		".rail-scroll": {"flex: 1 1 auto;", "min-height: 0;", "overflow-y: auto;"},
		".workspace":   {"min-height: 0;"},
		".topbar":      {"flex-shrink: 0;"},
		".insights":    {"flex-shrink: 0;"},
		".panes":       {"flex: 1;", "min-height: 0;", "grid-template-rows: minmax(0, 1fr);"},
		".centre":      {"min-height: 0;"},
		".view":        {"min-height: 0;"},
		".feed":        {"flex: 1 1 auto;", "min-height: 0;", "overflow-y: auto;"},
		".chat-stream": {"flex: 1 1 auto;", "min-height: 0;", "overflow-y: auto;"},
		".side-pane":   {"min-height: 0;"},
		".side-body":   {"flex: 1 1 auto;", "min-height: 0;", "overflow-y: auto;"},
		".about":       {"flex: 1 1 auto;", "min-height: 0;", "overflow-y: auto;"},
		".composer":    {"flex-shrink: 0;"},
	} {
		block := cssBlock(t, string(page), selector)
		for _, rule := range rules {
			if !strings.Contains(block, rule) {
				t.Errorf("%s is missing %q", selector, rule)
			}
		}
	}
}

func TestPageNeverAsksForNotificationsOnLoad(t *testing.T) {
	page, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	// The one permission request sits in the handler of the rail button.
	if n := strings.Count(string(page), "Notification.requestPermission("); n != 1 {
		t.Fatalf("index.html requests notification permission %d times, want once", n)
	}
	toggle := string(page)[strings.Index(string(page), "async function toggleNotifications()"):]
	endIdx := strings.Index(toggle, "\n      }\n")
	if endIdx < 0 {
		endIdx = strings.Index(toggle, "\n    }\n")
	}
	toggle = toggle[:endIdx]
	if !strings.Contains(toggle, "Notification.requestPermission(") {
		t.Errorf("the permission request is not inside toggleNotifications")
	}
	if !strings.Contains(string(page), `$("btn-notify").addEventListener("click", toggleNotifications)`) {
		t.Errorf("toggleNotifications is not bound to the button's click")
	}
	for _, call := range []string{"toggleNotifications();", "toggleNotifications()\n"} {
		if strings.Contains(string(page), call) {
			t.Errorf("toggleNotifications is called outside a click handler")
		}
	}
}

// cssBlock returns the declarations of the first rule whose selector is
// exactly selector.
func cssBlock(t *testing.T, page, selector string) string {
	t.Helper()
	start := strings.Index(page, "      "+selector+" {")
	if start < 0 {
		start = strings.Index(page, "    "+selector+" {")
	}
	if start < 0 {
		t.Fatalf("index.html has no %s rule", selector)
	}
	end := strings.Index(page[start:], "}")
	return page[start : start+end]
}

func TestReplyIntoABusyAgentSessionIsRefused(t *testing.T) {
	recent := float64(time.Now().Add(-time.Minute).Unix())
	stale := float64(time.Now().Add(-agentBusyWindow - time.Minute).Unix())
	for _, tc := range []struct {
		name       string
		lastActive float64
		rows       [][2]any // role, content
		want       int
	}{
		{"unanswered user row", recent, [][2]any{{"user", "Pod crashlooping"}}, http.StatusConflict},
		{"mid-turn tool row", recent, [][2]any{{"user", "x"}, {"assistant", nil}, {"tool", "pods"}}, http.StatusConflict},
		{"answered", recent, [][2]any{{"user", "x"}, {"assistant", "Filed card t_1."}}, http.StatusOK},
		{"unanswered but stale", stale, [][2]any{{"user", "x"}}, http.StatusOK},
		{"no messages yet", recent, nil, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake, h := setup(t)
			sid := "k8s-evt-0000000a"
			fake.seed(sid, "api_server", "Triage "+sid)
			fake.mu.Lock()
			fake.seeded[sid]["last_active"] = tc.lastActive
			for _, r := range tc.rows {
				fake.post(sid, r[0].(string), r[1])
			}
			fake.mu.Unlock()
			for _, req := range []*http.Request{
				chatReq(`{"message":"hi","session_id":"` + sid + `"}`),
				streamReq(`{"message":"hi","session_id":"` + sid + `"}`),
			} {
				rec := serve(h, req)
				if rec.Code != tc.want {
					t.Fatalf("%s: status %d, want %d: %s", req.URL.Path, rec.Code, tc.want, rec.Body.String())
				}
				if tc.want == http.StatusConflict {
					if got := decode[errorResponse](t, rec); got.Error != "agent_busy" || got.Detail != agentBusyDetail {
						t.Errorf("busy body = %+v", got)
					}
				}
			}
			if _, chats := fake.state(); tc.want == http.StatusConflict && len(chats) != 0 {
				t.Errorf("a busy session still got a turn: %v", chats)
			}
		})
	}
}

func TestRunTurnWithoutDelegationReturnsImmediately(t *testing.T) {
	fake, s := setupServer(t)
	s.delegationPollInterval = 500 * time.Millisecond
	h := s.routes()

	start := time.Now()
	rec := serve(h, chatReq(`{"message":"what is your agent role?"}`))
	elapsed := time.Since(start)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	got := decode[chatResponse](t, rec)
	if got.Reply != "pods are healthy" {
		t.Errorf("reply = %q, want direct reply", got.Reply)
	}
	if elapsed >= 250*time.Millisecond {
		t.Errorf("direct turn without kanban_create waited %s, want no polling delay", elapsed)
	}
	// Four message reads and no poll: handleChat's existence check on the
	// page-minted ID, runTurn's beforeID read, the post-turn delegation
	// check, and replyMessageID.
	if gets := fake.gets(got.SessionID); gets != 4 {
		t.Errorf("message gets = %d, want 4 (existence + beforeID + post-turn check + reply ID)", gets)
	}
}

func TestRunTurnAwaitsDelegatedKanbanCardResult(t *testing.T) {
	t.Run("returns card summary when wake is silent", func(t *testing.T) {
		fake, s := setupServer(t)
		s.delegationPollInterval = 5 * time.Millisecond
		h := s.routes()

		fake.mu.Lock()
		fake.reply = "checking pods in kubeagents-system."
		fake.toolName = toolKanbanCreate
		fake.toolContent = `{"ok": true, "task_id": "t_1122aabb", "status": "ready"}`
		fake.onChat = func(sid string) {
			go func() {
				time.Sleep(15 * time.Millisecond)
				fake.mu.Lock()
				defer fake.mu.Unlock()
				fake.post(sid, roleUser, "[kanban] Task t_1122aabb completed.\n"+
					"Title: Check running pods in kubeagents-system\n"+
					"Assignee: @cluster-kube-agents-demo-platform-agent-host-us-central1\n"+
					"Board: default\n\n"+
					"Check the result or decide the next step.\n"+
					"Result: All 6 pods in kubeagents-system are Running (1/1 Ready) with 0 restarts.\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleAssistant, "[SILENT]")
			}()
		}
		fake.mu.Unlock()

		rec := serve(h, chatReq(`{"message":"what pods are running in kubeagents-system?"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[chatResponse](t, rec)
		want := "All 6 pods in kubeagents-system are Running (1/1 Ready) with 0 restarts."
		if got.Reply != want {
			t.Errorf("reply = %q, want %q", got.Reply, want)
		}
		if fake.gets(got.SessionID) < 3 {
			t.Errorf("message gets = %d, want >= 3 showing polling occurred", fake.gets(got.SessionID))
		}
	})

	t.Run("prefers subsequent assistant synthesis over raw card summary", func(t *testing.T) {
		fake, s := setupServer(t)
		s.delegationPollInterval = 5 * time.Millisecond
		h := s.routes()

		fake.mu.Lock()
		fake.reply = "delegating node check."
		fake.toolName = toolKanbanCreate
		fake.toolContent = `{"ok": true, "task_id": "t_3344ccdd", "status": "ready"}`
		fake.onChat = func(sid string) {
			go func() {
				time.Sleep(15 * time.Millisecond)
				fake.mu.Lock()
				defer fake.mu.Unlock()
				fake.post(sid, roleUser, "[kanban] Task t_3344ccdd completed.\n"+
					"Title: Inspect nodes\n"+
					"Result: raw node output\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleAssistant, "All 3 nodes in platform-agent-host are Ready on v1.33.5-gke.1308000.")
			}()
		}
		fake.mu.Unlock()

		rec := serve(h, chatReq(`{"message":"what nodes are in this cluster?"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[chatResponse](t, rec)
		want := "All 3 nodes in platform-agent-host are Ready on v1.33.5-gke.1308000."
		if got.Reply != want {
			t.Errorf("reply = %q, want %q", got.Reply, want)
		}
	})

	t.Run("returns explanation when card is blocked with subsequent assistant synthesis", func(t *testing.T) {
		fake, s := setupServer(t)
		s.delegationPollInterval = 5 * time.Millisecond
		h := s.routes()

		fake.mu.Lock()
		fake.reply = "checking container logs."
		fake.toolName = toolKanbanCreate
		fake.toolContent = `{"ok": true, "task_id": "t_5566eeff", "status": "ready"}`
		fake.onChat = func(sid string) {
			go func() {
				time.Sleep(15 * time.Millisecond)
				fake.mu.Lock()
				defer fake.mu.Unlock()
				fake.post(sid, roleUser, "[kanban] Task t_5566eeff blocked; needs attention.\n"+
					"Title: Get last 5 logs from platform-agent-gateway\n"+
					"Assignee: @cluster-gca-gke-test-ka-webconsole-pr2321-us-central1\n"+
					"Reason: The caller lacks container.pods.getLogs permission.\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleAssistant, "I couldn't fetch the logs from the platform-agent-gateway container because the service account lacks the container.pods.getLogs permission.")
			}()
		}
		fake.mu.Unlock()

		rec := serve(h, chatReq(`{"message":"show the last 5 log lines from platform-agent-gateway"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[chatResponse](t, rec)
		want := "I couldn't fetch the logs from the platform-agent-gateway container because the service account lacks the container.pods.getLogs permission."
		if got.Reply != want {
			t.Errorf("reply = %q, want %q", got.Reply, want)
		}
	})
}

func TestResolveDelegatedTurnHandlesMultipleCardsAndSynthesisGrace(t *testing.T) {
	t.Run("waits until all delegated cards reach a terminal status", func(t *testing.T) {
		fake, s := setupServer(t)
		s.delegationPollInterval = 5 * time.Millisecond
		h := s.routes()

		fake.mu.Lock()
		fake.reply = "delegating two checks."
		fake.toolName = toolKanbanCreate
		fake.toolContent = `{"ok": true, "task_id": "t_card_1", "status": "ready"}`
		fake.onChat = func(sid string) {
			// Record a second kanban_create during the same turn.
			fake.postTool(sid, roleTool, toolKanbanCreate, `{"ok": true, "task_id": "t_card_2", "status": "ready"}`)
			go func() {
				time.Sleep(10 * time.Millisecond)
				fake.mu.Lock()
				// First card completes while second is still pending; an interim
				// assistant message after card 1 must not settle the turn early.
				fake.post(sid, roleUser, "[kanban] Task t_card_1 completed.\n"+
					"Title: Check nodes\n"+
					"Result: 3 nodes Ready.\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleAssistant, "Interim note after card 1.")
				fake.mu.Unlock()

				time.Sleep(25 * time.Millisecond)
				fake.mu.Lock()
				defer fake.mu.Unlock()
				fake.post(sid, roleUser, "[kanban] Task t_card_2 completed.\n"+
					"Title: Check pods\n"+
					"Result: 12 pods Running.\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleAssistant, "Combined synthesis: 3 nodes Ready and 12 pods Running.")
			}()
		}
		fake.mu.Unlock()

		rec := serve(h, chatReq(`{"message":"check nodes and pods"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[chatResponse](t, rec)
		want := "Combined synthesis: 3 nodes Ready and 12 pods Running."
		if got.Reply != want {
			t.Errorf("reply = %q, want %q", got.Reply, want)
		}
	})

	t.Run("falls back to joined card summaries after synthesis grace window expires", func(t *testing.T) {
		fake, s := setupServer(t)
		s.delegationPollInterval = 5 * time.Millisecond
		h := s.routes()

		fake.mu.Lock()
		fake.reply = "delegating two checks."
		fake.toolName = toolKanbanCreate
		fake.toolContent = `{"ok": true, "task_id": "t_grace_1", "status": "ready"}`
		fake.onChat = func(sid string) {
			fake.postTool(sid, roleTool, toolKanbanCreate, `{"ok": true, "task_id": "t_grace_2", "status": "ready"}`)
			go func() {
				time.Sleep(10 * time.Millisecond)
				fake.mu.Lock()
				defer fake.mu.Unlock()
				// Both cards reach terminal status, and no assistant synthesis or
				// [SILENT] message is ever posted afterwards.
				fake.post(sid, roleUser, "[kanban] Task t_grace_1 completed.\n"+
					"Title: Check nodes\n"+
					"Result: Node summary 1\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
				fake.post(sid, roleUser, "[kanban] Task t_grace_2 completed.\n"+
					"Title: Check pods\n"+
					"Result: Pod summary 2\n\n"+
					"This is an automatic task-status notification, not a request to decompose the task again.")
			}()
		}
		fake.mu.Unlock()

		rec := serve(h, chatReq(`{"message":"check nodes and pods without synthesis"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[chatResponse](t, rec)
		want := "Node summary 1\n\nPod summary 2"
		if got.Reply != want {
			t.Errorf("reply = %q, want %q", got.Reply, want)
		}
	})
}

// ---- Page behaviour, run under Node ----
//
// The page's script is one inline <script>. pageJS pulls named top-level
// functions and single-line declarations out of it, and runPageJS runs them
// with stubs under node, so a test exercises the shipped code rather than a
// copy. Tests skip when node is not on PATH.

func pageSource(t *testing.T) string {
	t.Helper()
	page, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	return string(page)
}

// pageJS returns the source of each named top-level function (four-space
// indent, ending at the first closing brace at that indent) or one-line
// const/let declaration.
func pageJS(t *testing.T, names ...string) string {
	t.Helper()
	page := pageSource(t)
	var out strings.Builder
	for _, name := range names {
		found := false
		for _, indent := range []string{"    ", "      "} {
			for _, head := range []string{"\n" + indent + "function " + name + "(", "\n" + indent + "async function " + name + "("} {
				start := strings.Index(page, head)
				if start < 0 {
					continue
				}
				closeTok := "\n" + indent + "}\n"
				end := strings.Index(page[start+1:], closeTok)
				if end < 0 {
					t.Fatalf("function %s has no closing brace", name)
				}
				out.WriteString(page[start+1 : start+1+end+len(closeTok)])
				found = true
				break
			}
			if found {
				break
			}
		}
		if found {
			continue
		}
		for _, indent := range []string{"    ", "      "} {
			for _, head := range []string{"\n" + indent + "const " + name + " =", "\n" + indent + "let " + name + " ="} {
				start := strings.Index(page, head)
				if start < 0 {
					continue
				}
				end := strings.Index(page[start+1:], ";\n")
				if end < 0 {
					end = strings.Index(page[start+1:], "\n")
					out.WriteString(page[start+1:start+1+end] + "\n")
				} else {
					out.WriteString(page[start+1 : start+1+end+len(";\n")])
				}
				found = true
				break
			}
			if found {
				break
			}
		}
		if !found {
			t.Fatalf("index.html has no top-level %s", name)
		}
	}
	return out.String()
}

// runPageJS runs script under node and returns its trimmed stdout.
func runPageJS(t *testing.T, script string) string {
	t.Helper()
	node, err := exec.LookPath("node")
	if err != nil {
		t.Skip("node is not on PATH")
	}
	out, err := exec.Command(node, "-e", script).CombinedOutput()
	if err != nil {
		t.Fatalf("node: %v\n%s", err, out)
	}
	return strings.TrimSpace(string(out))
}

// pageSnippet returns page text from the first occurrence of start up to
// and including the first end after it.
func pageSnippet(t *testing.T, start, end string) string {
	t.Helper()
	page := pageSource(t)
	i := strings.Index(page, start)
	if i < 0 {
		t.Fatalf("index.html has no %q", start)
	}
	j := strings.Index(page[i:], end)
	if j < 0 {
		t.Fatalf("index.html has no %q after %q", end, start)
	}
	return page[i : i+j+len(end)]
}

// TestPageDismissedConversationsSyncAcrossTabs: with the console door on, a
// conversation one tab removes stays removed in another tab open at the same
// time (its recent-list merge skips what dismissedRecent holds), a removal in
// the other tab keeps the first tab's rather than overwriting it, and a tab
// that missed the event still adds to what is stored. Each tab runs the
// shipped dismissal code and storage listener in its own context over one
// shared localStorage that fires storage events at the other tabs, as a
// browser does.
func TestPageDismissedConversationsSyncAcrossTabs(t *testing.T) {
	code := pageSnippet(t, "const DISMISSED_KEY", "// With the console door on, folds") + "\n" +
		pageSnippet(t, `window.addEventListener("storage", (e) => {`, "\n      });\n")
	script := `const vm = require("vm");
const code = ` + strconv.Quote(code) + `;
const store = new Map();
const tabs = [];
function tab(hears) {
  const t = { handlers: [] };
  t.ctx = vm.createContext({
    JSON, Array, Set,
    gatewayDoor: () => true,
    THREADS_KEY: "threads", SEEN_KEY: "seen", PINNED_KEY: "pinned",
    mergeStoredThreads() {}, loadSeen() {}, recountChannels() {}, renderRail() {}, loadPinned() {},
    window: { addEventListener: (type, fn) => { if (type === "storage" && hears) t.handlers.push(fn); } },
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => {
        store.set(k, String(v));
        tabs.filter((o) => o !== t).forEach((o) => o.handlers.forEach((fn) => fn({ key: k, newValue: String(v) })));
      },
    },
  });
  vm.runInContext(code, t.ctx);
  t.run = (src) => vm.runInContext(src, t.ctx);
  tabs.push(t);
  return t;
}
const a = tab(true), b = tab(true), deaf = tab(false);
const out = {};
a.run('dismissRecent("x")');
out.bHasX = b.run('dismissedRecent.has("x")');
b.run('dismissRecent("y")');
out.afterB = JSON.parse(store.get("kube-agents-web-console-dismissed"));
out.aHasY = a.run('dismissedRecent.has("y")');
deaf.run('dismissRecent("z")');
out.afterDeaf = JSON.parse(store.get("kube-agents-web-console-dismissed"));
b.handlers.forEach((fn) => fn({ key: "kube-agents-web-console-dismissed", newValue: "not json" }));
out.garbage = b.run("[...dismissedRecent]");
b.handlers.forEach((fn) => fn({ key: "kube-agents-web-console-dismissed", newValue: null }));
out.cleared = b.run("[...dismissedRecent]");
console.log(JSON.stringify(out));`
	var got struct {
		BHasX     bool     `json:"bHasX"`
		AfterB    []string `json:"afterB"`
		AHasY     bool     `json:"aHasY"`
		AfterDeaf []string `json:"afterDeaf"`
		Garbage   []string `json:"garbage"`
		Cleared   []string `json:"cleared"`
	}
	raw := runPageJS(t, script)
	if err := json.Unmarshal([]byte(raw), &got); err != nil {
		t.Fatalf("node output %q: %v", raw, err)
	}
	if !got.BHasX {
		t.Errorf("tab B doesn't know tab A removed x, so its recent merge would bring it back: %s", raw)
	}
	if !slices.Equal(got.AfterB, []string{"x", "y"}) || !got.AHasY {
		t.Errorf("after tab B removed y, stored = %v (tab A has y: %v); want [x y] with tab A knowing y", got.AfterB, got.AHasY)
	}
	if !slices.Equal(got.AfterDeaf, []string{"x", "y", "z"}) {
		t.Errorf("a tab that missed the events stored %v on removing z; want [x y z]", got.AfterDeaf)
	}
	if len(got.Garbage) != 0 || len(got.Cleared) != 0 {
		t.Errorf("garbage or cleared storage left %v / %v; want none", got.Garbage, got.Cleared)
	}
}

func TestPageSkillPillsNeedAKnownSkill(t *testing.T) {
	script := `const SKILL_BY_NAME = { "gke-cost-analysis": { name: "gke-cost-analysis", cat: "fleet", desc: "" } };
const skillUsage = new Map([["custom-skill", {}]]);
` + pageJS(t, "LABEL_IGNORABLE", "escapeHtml", "skillInfo", "linkLabelMisnamesHost", "renderInline") + `
const pills = s => (renderInline(s).match(/class="skill-pill/g) || []).length;
console.log(JSON.stringify([pills("costs $120/month"), pills("set $pod_name first"), pills("use $gke-cost-analysis now"), pills("ran $custom-skill")]));`
	if got, want := runPageJS(t, script), "[0,0,1,1]"; got != want {
		t.Errorf("skill pills for [dollar amount, shell variable, catalog skill, reported skill] = %s, want %s", got, want)
	}
}

func TestPageRenderInlineMarkdownTablesHeadingsAndNextChips(t *testing.T) {
	script := `const SKILL_BY_NAME = {};
const skillUsage = new Map();
` + pageJS(t, "LABEL_IGNORABLE", "escapeHtml", "skillInfo", "linkLabelMisnamesHost", "renderInline", "cleanPreviewText") + `
const headingSingleNL = renderInline("### Status\nAll pods Ready.");
const headingH5 = renderInline("##### Details");
const bt = String.fromCharCode(96);
const tableWithCodePipe = renderInline("Summary:\n| Cmd | State |\n| --- | --- |\n| " + bt + "kubectl get po | wc -l" + bt + " | OK |");
const tableBoldAndEscaped = renderInline("| A | B |\n| :---: | ---: |\n| **a \\| b** | c \\| d |");
const tableBoldUnescaped = renderInline("| A | B | C |\n| --- | --- | --- |\n| **a | b** | c |");
const dashlessNotTable = renderInline("| a |\n| |\n| : |");
const chip = renderInline("[next: check pod logs]");
const t0 = Date.now();
renderInline("[next:" + " ".repeat(50000) + "x");
cleanPreviewText("[".repeat(50000));
const elapsedMs = Date.now() - t0;
const parenLink = cleanPreviewText("[logs](https://console.cloud.google.com/logs/query;query=severity%3D(ERROR))");
const spoofLink = cleanPreviewText("[https://trusted.example/x](https://other.example/y)");
const adjItalic = cleanPreviewText("_a_ _b_");
console.log(JSON.stringify({
  headingOK: headingSingleNL.includes('<h4 class="md-heading">Status</h4><p>All pods Ready.</p>'),
  headingH5OK: headingH5.includes('<h4 class="md-heading">Details</h4>'),
  tableHasTwoCells: (tableWithCodePipe.match(/<td>/g) || []).length === 2 && tableWithCodePipe.includes('<code>kubectl get po | wc -l</code>'),
  tableHasIntro: tableWithCodePipe.includes('<p>Summary:</p><div class="md-table-wrap">'),
  tableBoldAndEscapedOK: tableBoldAndEscaped.includes('<td><strong>a | b</strong></td><td>c | d</td>'),
  tableBoldUnescapedNoMisnest: !tableBoldUnescaped.includes('<strong>') && (tableBoldUnescaped.match(/<td>/g) || []).length === 3,
  dashlessNotTableOK: !dashlessNotTable.includes('<table'),
  chipOK: chip.includes('class="next-step-chip"') && chip.includes('data-next-prompt="check pod logs"'),
  linearTimeOK: elapsedMs < 2000,
  parenLinkOK: parenLink === "logs",
  spoofLinkOK: spoofLink === "[https://trusted.example/x](https://other.example/y)",
  adjItalicOK: adjItalic === "a b",
}));`
	want := `{"headingOK":true,"headingH5OK":true,"tableHasTwoCells":true,"tableHasIntro":true,"tableBoldAndEscapedOK":true,"tableBoldUnescapedNoMisnest":true,"dashlessNotTableOK":true,"chipOK":true,"linearTimeOK":true,"parenLinkOK":true,"spoofLinkOK":true,"adjItalicOK":true}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("renderInline markdown/table/chip check = %s, want %s", got, want)
	}
}

func TestPageShortTitleSilentAndDismissedThreads(t *testing.T) {
	dismissedSnippet := pageSnippet(t, "const DISMISSED_THREADS_KEY", "// Removes a thread from this list only.") + "\n" +
		pageJS(t, "removeThread") + "\n" +
		pageSnippet(t, `window.addEventListener("storage", (e) => {`, "\n      });\n")
	script := `const vm = require("vm");
` + pageJS(t, "shortThreadTitle") + `
// 1. shortThreadTitle
const titles = [
  shortThreadTitle(""),
  shortThreadTitle("Please check pods"),
  shortThreadTitle("Open a GitOps pull request in org/repo to bump nginx"),
];

// 2. [SILENT] filter in appendTo
const appended = [];
const container = { appendChild: (r) => appended.push(r), scrollHeight: 0, scrollTop: 0 };
const silentCtx = {
  $: () => null,
  recordSpecialistFromCard() {},
  nowSeconds: () => 1000,
  dayLabel: () => "",
  nearBottom: () => true,
  messageRow: (role, text, tag, at, card) => ({ role, text, tag, card: Boolean(card) }),
  centreLastDay: "",
};
const appendFn = vm.runInNewContext(
  "let centreLastDay = '';\n" + ` + strconv.Quote(pageJS(t, "appendTo")) + ` + "\nappendTo;",
  silentCtx,
);
const silentResults = [
  appendFn(container, "assistant", "[SILENT]", "", 0, null, null, null),
  appendFn(container, "agent", "  [silent]  ", "", 0, null, null, null),
  appendFn(container, "assistant", "", "loading", 0, null, null, null) !== null,
  appendFn(container, "user", "[SILENT]", "", 0, null, null, null) !== null,
  appendFn(container, "assistant", "[SILENT]", "", 0, { id: "t1" }, null, null) !== null,
];

// 3. removeThread + DISMISSED_THREADS_KEY cross-tab sync
const store = new Map();
const tabs = [];
function makeTab() {
  const tab = { handlers: [] };
  const localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => {
      store.set(k, String(v));
      tabs.filter((o) => o !== tab).forEach((o) => o.handlers.forEach((fn) => fn({ key: k, newValue: String(v) })));
    },
  };
  tab.ctx = vm.createContext({
    JSON, Array, Set, String,
    threads: [{ id: "web-console-00000000000000000000000000000001", title: "Alpha", updated: 100 }],
    inflight: {},
    notices: {},
    activeId: "",
    isThreadBusy: () => false,
    findThread: (id) => tab.ctx.threads.find((x) => x.id === id) || null,
    dismissRecent() {},
    saveThreads() {},
    threadsChanged() {},
    THREADS_KEY: "threads", SEEN_KEY: "seen", PINNED_KEY: "pinned", DISMISSED_KEY: "recent",
    mergeStoredThreads() {}, loadSeen() {}, recountChannels() {}, renderRail() {}, loadPinned() {}, loadDismissed() {},
    window: { addEventListener: (type, fn) => { if (type === "storage") tab.handlers.push(fn); } },
    localStorage,
  });
  vm.runInContext(` + strconv.Quote(dismissedSnippet) + `, tab.ctx);
  tabs.push(tab);
  return tab;
}
const tabA = makeTab();
const tabB = makeTab();
const removed = tabA.ctx.removeThread("web-console-00000000000000000000000000000001");
const tabBSynced = vm.runInContext('dismissedThreads.has("web-console-00000000000000000000000000000001")', tabB.ctx);

// 4. fetchChatList generic title stripping + no 30s churn past MAX_THREADS
const sessions = [];
for (let i = 1; i <= 15; i++) {
  const hex = i.toString(16).padStart(32, "0");
  sessions.push({
    kind: "console",
    id: "web-console-" + hex,
    title: "Web console " + hex,
    summary: i === 15 ? { subject: "CrashLoop in billing" } : null,
    last_active: 1000 + i,
  });
}
let saves = 0;
let renders = 0;
const hydCtx = vm.createContext({
  JSON, Array, Set, String, Math, Date,
  MAX_THREADS: 12,
  SESSION_ID_RE: /^web-console-[0-9a-f]{32}$/,
  threads: [],
  inflight: {},
  activeId: "",
  pinnedIds: new Set(),
  dismissedThreads: new Set(["web-console-" + (14).toString(16).padStart(32, "0")]),
  gatewayDoor: () => false,
  fetch: async () => ({ ok: true, json: async () => ({ sessions }) }),
  $: () => ({ hidden: false, innerHTML: "" }),
  escapeHtml: (s) => String(s),
  relativeTime: () => "",
  cleanThread: (x) => x,
  findThread: (id) => hydCtx.threads.find((x) => x.id === id) || null,
  saveThreads: () => { saves++; },
  renderThreads: () => { renders++; },
});
vm.runInContext(` + strconv.Quote(pageJS(t, "LABEL_IGNORABLE", "linkLabelMisnamesHost", "cleanPreviewText", "capThreads", "fetchChatList")) + `, hydCtx);
(async () => {
  await hydCtx.fetchChatList();
  const afterFirst = { count: hydCtx.threads.length, saves, renders, topTitle: hydCtx.threads[0].title, genericStripped: hydCtx.threads[1].title };
  const hasDismissed = hydCtx.threads.some((x) => x.id === "web-console-" + (14).toString(16).padStart(32, "0"));
  await hydCtx.fetchChatList();
  const afterSecond = { saves, renders };
  console.log(JSON.stringify({ titles, silentResults, removed, tabBSynced, afterFirst, hasDismissed, afterSecond }));
})();`
	got := runPageJS(t, script)
	want := `{"titles":["New chat","check pods","PR: bump nginx"],"silentResults":[null,null,true,true,true],"removed":true,"tabBSynced":true,"afterFirst":{"count":12,"saves":1,"renders":1,"topTitle":"CrashLoop in billing","genericStripped":""},"hasDismissed":false,"afterSecond":{"saves":1,"renders":1}}`
	if got != want {
		t.Errorf("shortTitle/silent/dismissed/hydration check = %s, want %s", got, want)
	}
}

// TestPageLabelHostCheckMatchesTheGoRule: the page's linkLabelMisnamesHost
// answers every case in the vector the Go rule is held to
// (a2a/lib/chattext/testdata/label-host-cases.json), so a label that draws
// one host and links another stays text in the console as in chat, a
// character that draws nothing included (#9316).
// TestPageIgnorableSetMatchesTheGoRule: the page's LABEL_IGNORABLE and
// chattext.LabelIgnorable drop the same code points, every one of them, so a
// Go or Node upgrade that moves one reader's Unicode tables can't let the two
// drift apart unseen (#9316).
func TestPageIgnorableSetMatchesTheGoRule(t *testing.T) {
	var goSet []int
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if (r < 0xD800 || r > 0xDFFF) && (r == '*' || r == '_' || r == '`' || chattext.LabelIgnorable(r)) {
			goSet = append(goSet, int(r))
		}
	}
	script := pageJS(t, "LABEL_IGNORABLE") + `
const out = [];
for (let r = 0; r <= 0x10ffff; r++) {
  if (r >= 0xd800 && r <= 0xdfff) continue;
  LABEL_IGNORABLE.lastIndex = 0;
  if (LABEL_IGNORABLE.test(String.fromCodePoint(r))) out.push(r);
}
console.log(JSON.stringify(out));`
	var jsSet []int
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &jsSet); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if !slices.Equal(goSet, jsSet) {
		goOnly, jsOnly := diffSorted(goSet, jsSet), diffSorted(jsSet, goSet)
		t.Errorf("the sets differ: Go only %U, page only %U (first 10 each)", firstRunes(goOnly), firstRunes(jsOnly))
	}
}

func diffSorted(a, b []int) []int {
	var out []int
	for _, x := range a {
		if _, found := slices.BinarySearch(b, x); !found {
			out = append(out, x)
		}
	}
	return out
}

func firstRunes(xs []int) []rune {
	var out []rune
	for i, x := range xs {
		if i == 10 {
			break
		}
		out = append(out, rune(x))
	}
	return out
}

// TestPageLabelIgnorableIsWrittenAsRanges: the page's LABEL_IGNORABLE names
// its characters as code-point ranges with the u flag, never as Unicode
// properties or with the v flag: a property reads the reader's browser's
// Unicode tables, and the v flag is a syntax error in older browsers that
// stops the page's whole script. The set comparison runs in Node and can't
// see either (#9316).
func TestPageLabelIgnorableIsWrittenAsRanges(t *testing.T) {
	decl := pageJS(t, "LABEL_IGNORABLE")
	if strings.Contains(decl, `\p{`) || !strings.HasSuffix(strings.TrimSpace(decl), "/gu;") {
		t.Errorf("LABEL_IGNORABLE = %s, want code-point ranges with the u flag", strings.TrimSpace(decl))
	}
}

func TestPageLabelHostCheckMatchesTheGoRule(t *testing.T) {
	raw, err := os.ReadFile("../../lib/chattext/testdata/label-host-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	script := pageJS(t, "LABEL_IGNORABLE", "linkLabelMisnamesHost") + `
const cases = ` + string(raw) + `;
console.log(JSON.stringify(cases.map((c) => ({ name: c.name, want: c.misnames, got: linkLabelMisnamesHost(c.label, c.dest) }))));`
	var got []struct {
		Name      string `json:"name"`
		Want, Got bool
	}
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if len(got) < 10 {
		t.Fatalf("the page answered %d cases", len(got))
	}
	for _, c := range got {
		if c.Got != c.Want {
			t.Errorf("%s: linkLabelMisnamesHost = %v, want %v (the Go rule's answer)", c.Name, c.Got, c.Want)
		}
	}
}

// A markdown link renders as an anchor, inside bold too (#8867), and only
// for an http(s) URL. Code spans keep a link written inside them literal, and
// the neighbours a link rule could break stay as they were: inline code
// inside bold, bold alone, and pills next to a link.
func TestPageRendersMarkdownLinksInsideAndOutsideBold(t *testing.T) {
	script := `const SKILL_BY_NAME = { "gke-cost-analysis": { name: "gke-cost-analysis", cat: "fleet", desc: "" } };
const skillUsage = new Map();
` + pageJS(t, "LABEL_IGNORABLE", "escapeHtml", "skillInfo", "linkLabelMisnamesHost", "renderInline") + `
const cases = {
  boldLink: "**No pods in ` + "`kube-system`" + ` on [seeded-a](https://console.cloud.google.com/k/seeded-a?project=p&x=1) restarted.**",
  plainLink: "see [seeded-a](https://example.com/a) now",
  italicLink: "*[seeded-a](https://example.com/a)*",
  scriptLink: "[click](javascript:alert(1))",
  linkInCode: "run ` + "`[a](https://example.com/a)`" + ` as text",
  codeInBold: "**use ` + "`kubectl get pods`" + ` first**",
  boldOnly: "**bold** text",
  quoteInUrl: "[x](https://example.com/a\"onmouseover=\"y)",
  pillsAround: "@alice see [docs](https://example.com/@bob/$gke-cost-analysis) and $gke-cost-analysis",
  starsInUrl: "**a [b](https://example.com/**y)**",
  starsInLabel: "**a [b**](https://example.com/c)**",
  codeInUrl: "[a](https://example.com/` + "`q`" + `)",
  codeInLabel: "[` + "`x`" + `](https://example.com/x)",
  pillInLabel: "[ask $gke-cost-analysis](https://example.com/x)",
  boldInLabel: "[**seeded-a**](https://example.com/a)",
  outerBracket: "[see [seeded-a](https://example.com/a)]",
  parenURL: "[logs](https://console.cloud.google.com/logs/query;query=severity%3D(ERROR))",
  misnamedHost: "[https://console.cloud.google.com/x](https://evil.example/y)",
  sameHost: "[https://example.com/a](https://example.com/b)",
  backtickLabel: "[` + "`https://good.example/x`" + `](https://evil.example/y)",
  userInfoLabel: "[https://user@example.com/a](https://example.com/b)",
  unreadableTarget: "[https://example.com/a](https://[bad/x)",
  caseAndPort: "[https://Example.COM:8443/a](https://example.com/b)",
  forgedPlaceholder: "\u00000\u0000 and \u00010\u0001 and ` + "`c`" + ` and [d](https://example.com/d)",
};
const out = {};
for (const [k, v] of Object.entries(cases)) out[k] = renderInline(v);
const dots = "[https://" + ".".repeat(40000) + "x](https://example.com/)";
const t0 = Date.now();
renderInline(dots);
out.dotsMs = String(Date.now() - t0);
console.log(JSON.stringify(out));`
	var got map[string]string
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	anchor := func(href, label string) string {
		return `<a class="msg-link" href="` + href + `" target="_blank" rel="noopener noreferrer">` + label + `</a>`
	}
	for name, want := range map[string][]string{
		"boldLink":          {"<strong>No pods in <code>kube-system</code> on " + anchor("https://console.cloud.google.com/k/seeded-a?project=p&amp;x=1", "seeded-a") + " restarted.</strong>"},
		"plainLink":         {"see " + anchor("https://example.com/a", "seeded-a") + " now"},
		"italicLink":        {"*" + anchor("https://example.com/a", "seeded-a") + "*"},
		"linkInCode":        {"run <code>[a](https://example.com/a)</code> as text"},
		"codeInBold":        {"<strong>use <code>kubectl get pods</code> first</strong>"},
		"boldOnly":          {"<strong>bold</strong> text"},
		"pillsAround":       {`<span class="mention-pill">@alice</span>`, anchor("https://example.com/@bob/$gke-cost-analysis", "docs"), `data-skill="gke-cost-analysis"`},
		"starsInUrl":        {"<strong>a " + anchor("https://example.com/**y", "b") + "</strong>"},
		"starsInLabel":      {"<strong>a " + anchor("https://example.com/c", "b**") + "</strong>"},
		"codeInLabel":       {anchor("https://example.com/x", "<code>x</code>")},
		"pillInLabel":       {anchor("https://example.com/x", "ask $gke-cost-analysis")},
		"boldInLabel":       {anchor("https://example.com/a", "<strong>seeded-a</strong>")},
		"outerBracket":      {"[see " + anchor("https://example.com/a", "seeded-a") + "]"},
		"parenURL":          {anchor("https://console.cloud.google.com/logs/query;query=severity%3D(ERROR)", "logs") + "</p>"},
		"sameHost":          {anchor("https://example.com/b", "https://example.com/a")},
		"caseAndPort":       {anchor("https://example.com/b", "https://Example.COM:8443/a")},
		"forgedPlaceholder": {"<p>0 and 0 and <code>c</code> and " + anchor("https://example.com/d", "d") + "</p>"},
	} {
		for _, w := range want {
			if !strings.Contains(got[name], w) {
				t.Errorf("%s: renderInline = %s\nwant it to contain %s", name, got[name], w)
			}
		}
	}
	if strings.Contains(got["scriptLink"], "<a ") {
		t.Errorf("a javascript: link became an anchor: %s", got["scriptLink"])
	}
	if strings.Contains(got["quoteInUrl"], `onmouseover="`) {
		t.Errorf("a quote in a link's URL left the href: %s", got["quoteInUrl"])
	}
	// A label naming another host than its target stays text, as the chat
	// renderers leave it (chattext.LinkLabelMisnamesHost).
	// So do a URL in backticks, user info, and a target whose host can't be
	// read; a host differing only in case or by a port is the same host.
	for _, k := range []string{"misnamedHost", "backtickLabel", "userInfoLabel", "unreadableTarget"} {
		if strings.Contains(got[k], "<a ") {
			t.Errorf("%s: a label naming another host became a link: %s", k, got[k])
		}
	}
	// A long run of punctuation in a label's URL renders in linear time.
	if ms, err := strconv.Atoi(got["dotsMs"]); err != nil || ms > 250 {
		t.Errorf("a label of 40,000 dots took %s ms to render, want under 250", got["dotsMs"])
	}
	if strings.Contains(got["codeInUrl"], "<a ") {
		t.Errorf("a link whose URL holds a code span became an anchor: %s", got["codeInUrl"])
	}
	if strings.Count(got["pillsAround"], "skill-pill") != 1 {
		t.Errorf("a $name inside a link's URL became a skill pill: %s", got["pillsAround"])
	}
}

func TestPageCountsEachSkillAndCardOnce(t *testing.T) {
	script := `const sessionSkills = {}; const skillUsage = new Map(); const seenSpecialists = new Map();
const nowSeconds = () => 1;
` + pageJS(t, "countedSkillKeys", "noteSkills", "recordSpecialistFromCard") + `
noteSkills("s1", ["a"], "m1"); noteSkills("s1", ["a"], "m1"); noteSkills("s1", ["a"], "summary"); noteSkills("s1", ["a"], "summary");
noteSkills("s1", ["a"], "m2");
const card = { assignee: "Cluster agent (x)", task_id: "t_1", status: "completed" };
recordSpecialistFromCard(card); recordSpecialistFromCard(card);
recordSpecialistFromCard({ assignee: "Cluster agent (x)", task_id: "t_2" });
console.log(JSON.stringify([skillUsage.get("a").count, seenSpecialists.get("Cluster agent (x)").count]));`
	if got, want := runPageJS(t, script), "[3,2]"; got != want {
		t.Errorf("[skill count, specialist count] after repeated notes = %s, want %s", got, want)
	}
}

// Step ids restart at skill_view#1 on every turn (stream.go numbers them per
// turn), so the same skill read on two turns of one thread counts twice,
// while a repeated event for one step counts once.
func TestPageSkillStepsCountOncePerTurn(t *testing.T) {
	script := `const sessionSkills = {}; const skillUsage = new Map(); const inflight = {};
let clock = 100; const nowSeconds = () => clock;
const refreshSkillsBars = () => {}; const statusChanged = () => {};
` + pageJS(t, "countedSkillKeys", "noteSkills", "startInflight", "addStep") + `
const STATUS_SENDING = "sending";
startInflight("s1", "first");
addStep("s1", { id: "skill_view#1", skill: "a" }); addStep("s1", { id: "skill_view#1", skill: "a", state: "done" });
delete inflight.s1; clock = 200;
startInflight("s1", "second");
addStep("s1", { id: "skill_view#1", skill: "a" });
console.log(skillUsage.get("a").count);`
	if got, want := runPageJS(t, script), "2"; got != want {
		t.Errorf("skill count after one read on each of two turns = %s, want %s", got, want)
	}
}

func TestPageFeedbackFormKeepsTheTitle(t *testing.T) {
	script := `const FEEDBACK_KINDS = { bug: {}, feature: {}, usage: {}, question: {} };
` + pageJS(t, "isFeedbackKind", "feedbackFormArgs") + `
console.log(JSON.stringify([
  feedbackFormArgs(["form", "Login", "button", "is", "dead"]),
  feedbackFormArgs(["form", "Feature", "Dark", "mode"]),
  feedbackFormArgs(["form", "constructor"]),
  feedbackFormArgs(["form"])]));`
	want := `[["bug","Login button is dead"],["feature","Dark mode"],["bug","constructor"],["bug",""]]`
	if got := runPageJS(t, script); got != want {
		t.Errorf("feedbackFormArgs = %s, want %s", got, want)
	}
	// Switching the kind keeps a body the operator typed:
	// renderFeedbackPreview replaces only a template body.
	handler := pageSnippet(t, `$("feedback-kind-bar").addEventListener("click"`, "\n      });\n")
	if strings.Contains(handler, `.value = ""`) || strings.Contains(handler, `template = "1"`) {
		t.Errorf("the feedback kind bar resets the Details body:\n%s", handler)
	}
}

func TestPageMergeOfStoredThreadsKeepsTheLiveObjects(t *testing.T) {
	script := `let threads = [], activeId = "", view = "alerts"; const inflight = {}; const calls = [];
const parseThreads = raw => JSON.parse(raw);
const onScreen = id => view === "thread" && activeId === id;
const threadsChanged = () => {}; const selectThread = id => calls.push("select:" + id); const selectChannel = n => calls.push("channel:" + n);
` + pageJS(t, "findThread", "mergeStoredThreads") + `
const x = { id: "x", title: "", mark: 5, markKnown: true, updated: 1, unread: false, started: true };
threads = [x];
mergeStoredThreads(JSON.stringify([{ id: "x", title: "T", mark: 7, markKnown: true, updated: 2, unread: false, started: true }]));
const kept = threads[0] === x && x.mark === 7 && x.title === "T";
const busy = { id: "b", mark: 0, updated: 1 };
threads = [busy, x]; inflight.b = {};
mergeStoredThreads(JSON.stringify([{ id: "x", mark: 7, updated: 2 }]));
const busyKept = threads.includes(busy);
delete inflight.b; threads = [x]; activeId = "x"; view = "thread";
mergeStoredThreads(JSON.stringify([{ id: "y", mark: 0, updated: 3 }]));
console.log(JSON.stringify([kept, busyKept, activeId, calls]));`
	if got, want := runPageJS(t, script), `[true,true,"y",["select:y"]]`; got != want {
		t.Errorf("[same object kept, running thread kept, activeId, pane calls] = %s, want %s", got, want)
	}
}

func TestPageCapThreadsKeepsPinnedThreads(t *testing.T) {
	script := `const MAX_THREADS = 2; const inflight = {}; let activeId = ""; let pinnedIds = new Set(["old"]);
let threads = [{ id: "a", updated: 3 }, { id: "b", updated: 2 }, { id: "old", updated: 1 }];
` + pageJS(t, "capThreads") + `
capThreads();
console.log(threads.map(t => t.id).join(","));`
	if got, want := runPageJS(t, script), "a,old"; got != want {
		t.Errorf("threads after capThreads = %s, want %s", got, want)
	}
}

func TestPageOpeningAnUnreadThreadMarksNewMessages(t *testing.T) {
	script := `let activeId = "", view = ""; const shown = [];
const stream = { appendChild: el => shown.push(el) };
const $ = () => stream; const unreadSepRow = () => "SEP";
const clearStream = () => {}; const threadTitle = s => s; const noteMessageActivity = () => {};
const appendMessage = (role, text) => shown.push(text); const refreshSkillsBars = () => {};
const advanceMark = () => {}; const saveThreads = () => {}; const threadsChanged = () => {};
` + pageJS(t, "consoleDoor", "gatewayDoor", "activateThread") + `
const t = { id: "s", title: "x" };
const transcript = { latest_id: 3, messages: [1, 2, 3].map(id => ({ id, role: "assistant", content: "m" + id })) };
activateThread(t, transcript, 1);
const withMark = shown.join(",");
shown.length = 0;
activateThread(t, transcript, 0);
console.log(withMark + "|" + shown.join(","));`
	if got, want := runPageJS(t, script), "m1,SEP,m2,m3|m1,m2,m3"; got != want {
		t.Errorf("rows shown = %s, want %s", got, want)
	}
}

// The poll delivers an off-screen message and moves the mark past it in the
// same pass, so the divider has to come from where unread began, not from
// the mark at the time the thread is opened.
func TestPageUnreadStartSurvivesThePollMovingTheMark(t *testing.T) {
	script := `const onScreen = () => false; const noteMessageActivity = () => {};
const saveThreads = () => {}; const nowSeconds = () => 1; const refreshDelegationPills = () => {};
` + pageJS(t, "advanceMark", "deliver", "showUpdates") + `
const t = { id: "s", mark: 1, markKnown: true, unread: false };
showUpdates(t, [2, 3].map(id => ({ id, role: "assistant", content: "m" + id })));
console.log(JSON.stringify([t.unread, t.mark, t.unreadFrom]));`
	if got, want := runPageJS(t, script), "[true,3,1]"; got != want {
		t.Errorf("[unread, mark, unreadFrom] after an off-screen poll = %s, want %s", got, want)
	}
	sel := pageSnippet(t, "async function selectThread(id) {", "activeId = id;")
	if !strings.Contains(sel, "const prevMark = t.unreadFrom || 0;") {
		t.Errorf("selectThread does not open the divider from t.unreadFrom:\n%s", sel)
	}
}

func TestPageTranscriptFollowsOnlyFromTheBottomAndLabelsLocalRows(t *testing.T) {
	script := `const rows = [];
const stream = { scrollTop: 100, scrollHeight: 1000, clientHeight: 200, appendChild: el => rows.push(el) };
const $ = () => stream; let centreLastDay = "";
const recordSpecialistFromCard = () => {}; const nowSeconds = () => 86400;
const dayLabel = s => "day" + Math.floor(s / 86400); const daySepRow = l => "sep:" + l;
const messageRow = (role, text) => role + ":" + text;
` + pageJS(t, "NEAR_BOTTOM_PX", "nearBottom", "appendTo") + `
appendTo(stream, "agent", "report");
const stayed = stream.scrollTop;
appendTo(stream, "user", "mine");
centreLastDay = "";
appendTo(stream, "agent", "old", "", undefined, null, null, { id: 7 });
console.log(JSON.stringify([stayed, stream.scrollTop, rows]));`
	if got, want := runPageJS(t, script), `[100,1000,["sep:day1","agent:report","user:mine","agent:old"]]`; got != want {
		t.Errorf("[scrollTop after agent row, after own row, rows] = %s, want %s", got, want)
	}
}

func TestPageCardOutcomeReadsMultiWordWakeHeads(t *testing.T) {
	script := pageJS(t, "CARD_DONE_STATUS", "CARD_BLOCKED_STATUS", "cardOutcomeState") + `
console.log(["completed", "gave up (retries exhausted)", "blocked; needs attention", "crashed (worker exited); dispatcher will retry", "timed out; dispatcher will retry", "in_progress"].map(cardOutcomeState).join(","));`
	if got, want := runPageJS(t, script), "done,done,blocked,running,running,running"; got != want {
		t.Errorf("card states = %s, want %s", got, want)
	}
}

func TestPageBrowserFamilyReportsEdge(t *testing.T) {
	fn := pageJS(t, "browserFamily")
	script := `const family = ua => (function () { const navigator = { userAgent: ua }; ` + fn + ` return browserFamily(); })();
console.log([
  family("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.2210.91"),
  family("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
  family("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15")].join("|"));`
	if got, want := runPageJS(t, script), "Edge 120 on Windows|Chrome 120 on Linux|Safari 17 on macOS"; got != want {
		t.Errorf("browserFamily = %s, want %s", got, want)
	}
}

func TestPageReleaseStatusLabelShowsBehindWhenPatched(t *testing.T) {
	script := pageJS(t, "releaseStatusLabel", "safeHttpUrl") + `
const behindPatched = releaseStatusLabel({ status: "behind", latest: "0.13.0", is_patched: true, applied_prs: [{ pr: 1 }] });
const latestPatched = releaseStatusLabel({ status: "latest", latest: "0.12.0", is_patched: true, applied_prs: [{ pr: 1 }] });
const safe1 = safeHttpUrl("javascript:alert(1)", "https://github.com/gke-labs/kube-agents/pull/42");
const safe2 = safeHttpUrl("https://github.com/gke-labs/kube-agents/pull/42", "#");
console.log(JSON.stringify([behindPatched.text, latestPatched.text, safe1, safe2]));`
	if got, want := runPageJS(t, script), `["0.13.0 available","1 PR applied","https://github.com/gke-labs/kube-agents/pull/42","https://github.com/gke-labs/kube-agents/pull/42"]`; got != want {
		t.Errorf("releaseStatusLabel / safeHttpUrl = %s, want %s", got, want)
	}
}

func TestPageResolveForgeNamePreservesNamedForge(t *testing.T) {
	script := `let lastRepos = { forges: [{ name: "in-cluster-gitea", provider: "gitea" }, { name: "ghe", provider: "github" }] };
` + pageJS(t, "resolveForgeName") + `
console.log(JSON.stringify([
  resolveForgeName("gitea", "in-cluster-gitea", "gitea"),
  resolveForgeName("github", "in-cluster-gitea", "gitea"),
  resolveForgeName("gitea", "", "")
]));`
	if got, want := runPageJS(t, script), `["in-cluster-gitea","ghe","in-cluster-gitea"]`; got != want {
		t.Errorf("resolveForgeName = %s, want %s", got, want)
	}
}

// A provider select with no option for a repository's provider shows GitHub,
// and the next save moves the repository onto a GitHub forge.
func TestPageProviderSelectsListEveryAllowedProvider(t *testing.T) {
	for _, start := range []string{
		`id="repo-split-infra-provider"`,
		`id="repo-split-iam-provider"`,
		`id="repo-split-workloads-provider"`,
		`id="repo-mono-provider"`,
		`class="input-box custom-repo-provider"`,
	} {
		sel := pageSnippet(t, start, "</select>")
		for provider := range allowedForgeProviders {
			if !strings.Contains(sel, `<option value="`+provider+`"`) {
				t.Errorf("select %s has no option for provider %q", start, provider)
			}
		}
	}
}

func TestPageStreamedRepliesDoNotPileUpArtifacts(t *testing.T) {
	script := `const SKILL_BY_NAME = {}; const skillUsage = new Map();
` + pageJS(t, "escapeHtml", "skillInfo", "renderInline", "artifactSeq", "artifactStore", "artifactIdByKey", "registerArtifact", "renderMarkdown") + "\n" +
		"const fence = \"```yaml\\na: 1\\n```\";\n" + `
const live = renderMarkdown(fence, { live: true });
const afterLive = Object.keys(artifactStore).length;
renderMarkdown(fence); renderMarkdown(fence);
console.log(JSON.stringify([live.includes("data-copy-art"), afterLive, Object.keys(artifactStore).length]));`
	if got, want := runPageJS(t, script), "[false,0,1]"; got != want {
		t.Errorf("[live render has artifact buttons, artifacts after live, after two final renders] = %s, want %s", got, want)
	}
}

func TestPageUpgradeCommandsUseDocumentedUpgradeScriptAndBundle(t *testing.T) {
	fn := pageJS(t, "UPGRADE_SCRIPT_URL", "UPGRADE_BUNDLE_URL", "upgradeCommands")
	if !strings.Contains(fn, "upgrade.sh --non-interactive") || !strings.Contains(fn, "kube-agents-{version}.tar.gz") || strings.Contains(fn, "helm upgrade") {
		t.Errorf("upgradeCommands should use the release-pinned upgrade.sh and release bundle rather than raw helm upgrade:\n%s", fn)
	}
}

// Entry points that send into or write to the centre stream must make it
// visible and must not hand a request to a thread that has a turn running.
func TestPageEntryPointsReachAVisibleIdleThread(t *testing.T) {
	ask := pageSnippet(t, `ask.addEventListener("click"`, "\n          });\n")
	if !strings.Contains(ask, `isThreadBusy(findThread(activeId))`) || !strings.Contains(ask, "newChat();") {
		t.Errorf("Ask the agent can send into a busy thread:\n%s", ask)
	}
	propose := pageJS(t, "sendPRProposalToAgent")
	if !strings.Contains(propose, `isThreadBusy(findThread(activeId))`) || !strings.Contains(propose, "newChat();") {
		t.Errorf("sendPRProposalToAgent can send into a busy or non-thread view:\n%s", propose)
	}
	palette := pageSnippet(t, `sub: c.local ? "Action" : "Prompt",`, "handleSlashCommand(c.token, \"centre\");")
	for _, want := range []string{"else newChat();", "PALETTE_STREAM_COMMANDS.has(c.local)", `view !== "thread"`} {
		if !strings.Contains(palette, want) {
			t.Errorf("palette command run is missing %q:\n%s", want, palette)
		}
	}
	escape := pageSnippet(t, "function wireAutocomplete(", `if (e.key === "Escape") {`)
	escapeArm := pageSnippet(t, escape[len(escape)-len(`if (e.key === "Escape") {`):], "return;")
	if !strings.Contains(escapeArm, "e.stopPropagation();") {
		t.Errorf("Escape in the autocomplete popup reaches the document handler:\n%s", escapeArm)
	}
}

func TestIsTerminalKanbanStatus(t *testing.T) {
	for _, s := range []string{"completed", "done", "failed", "blocked", "cancelled", "canceled", "aborted", "gave_up", "gave up (retries exhausted)"} {
		if !isTerminalKanbanStatus(s) {
			t.Errorf("isTerminalKanbanStatus(%q) = false, want true", s)
		}
	}
	for _, s := range []string{"in_progress", "ready", "timed out; dispatcher will retry", "timed_out", "crashed (worker exited); dispatcher will retry"} {
		if isTerminalKanbanStatus(s) {
			t.Errorf("isTerminalKanbanStatus(%q) = true, want false", s)
		}
	}
}

func TestPageTopbarActionsWrapInsteadOfClipping(t *testing.T) {
	page := pageSource(t)
	actions := cssBlock(t, page, ".header-actions")
	for _, rule := range []string{"flex-wrap: wrap;", "min-width: 0;", "flex-shrink: 1;"} {
		if !strings.Contains(actions, rule) {
			t.Errorf(".header-actions is missing %q", rule)
		}
	}
	topbar := cssBlock(t, page, ".topbar")
	if regexp.MustCompile(`(?m)^\s*height:`).MatchString(topbar) || !strings.Contains(topbar, "min-height: 52px;") {
		t.Errorf(".topbar must grow with wrapped actions:\n%s", topbar)
	}
}

// The split by caller class always covers LiteLLM's counters since each
// replica last restarted. Its caption has to say so, name the figure the rows
// add up to when the banner counts since install, and keep the calls with no
// class in a row of their own.
func TestPageSpendByClassSaysWhatTheRowsCover(t *testing.T) {
	script := pageJS(t, "formatCount", "formatUSD", "spendByClass") + `
const rows = [
  { class: "agent", total_tokens: 1500, spend_usd: 4 },
  { class: "", kind: ` + strconv.Quote(usageClassKindUnlabelled) + `, total_tokens: 21, spend_usd: 0.004 },
  { class: "", kind: ` + strconv.Quote(usageClassKindOther) + `, classes: 3, total_tokens: 3, spend_usd: 0 },
];
const keyless = [{ class: "keyless", total_tokens: 10, spend_usd: 1 }];
const sinceInstall = spendByClass({ source: "platformagent", spend_usd: 40, live: { spend_usd: 4.004 }, replicas_read: 1, replicas_found: 2, by_class: rows });
const live = spendByClass({ source: "litellm", spend_usd: 4, replicas_read: 2, replicas_found: 2, by_class: rows.slice(0, 1) });
console.log(JSON.stringify([
  sinceInstall.rows,
  sinceInstall.caption,
  live.caption,
  spendByClass({ source: "platformagent", spend_usd: 40, replicas_read: 0, replicas_found: 0 }),
  spendByClass({ source: "litellm", replicas_read: 1, replicas_found: 1 }),
  spendByClass(undefined),
  spendByClass({ replicas_read: 0, replicas_found: 0, error: ` + strconv.Quote(errUsageDisabled) + ` }),
  spendByClass({ source: "litellm", replicas_read: 1, replicas_found: 2, error: "1 of 2 replicas did not answer" }),
  spendByClass({ source: "litellm", replicas_read: 32, replicas_found: 40, by_class: rows.slice(0, 1) }).caption,
  spendByClass({ source: "litellm", replicas_read: 1, replicas_found: 1, by_class: rows.slice(1, 2) }).caption,
  spendByClass({ source: "litellm", replicas_read: 1, replicas_found: 1, by_class: keyless }).caption,
  spendByClass({ source: "litellm", replicas_read: 0, replicas_found: 2 }).caption,
  spendByClass({ source: "platformagent", spend_usd: 4.1, live: { spend_usd: 4.1 }, replicas_read: 1, replicas_found: 1, by_class: rows.slice(0, 1) }).caption,
  spendByClass({ source: "platformagent", spend_usd: 0.004, live: { spend_usd: 0.002 }, replicas_read: 1, replicas_found: 1, by_class: rows.slice(0, 1) }).caption,
]));`
	classes := "Each named row is one of the inference gateway's caller classes."
	keyless := "keyless holds the calls that sent no key or a placeholder: callers that are given no key today, and keyed callers until the gateway serves their key."
	noClass := "No caller class holds the calls LiteLLM recorded without one."
	want, err := json.Marshal([]any{
		[]map[string]string{
			{"label": "agent", "value": "$4.00 · 1.5k tokens"},
			{"label": "No caller class", "value": "< $0.01 · 21 tokens"},
			{"label": "Other classes (3)", "value": "$0.00 · 3 tokens"},
		},
		"Since LiteLLM last restarted, from 1 of 2 replicas. These rows add up to $4.00, not to the banner's $40.00, which counts since install. Replicas that were not read are not counted. " + classes + " " + noClass,
		"Since LiteLLM last restarted, from 2 of 2 replicas. " + classes,
		map[string]any{"rows": []string{}, "caption": "No LiteLLM replica answered, so there is no split to show."},
		map[string]any{"rows": []string{}, "caption": "LiteLLM has counted no model calls since it last restarted."},
		map[string]any{"rows": []string{}, "caption": "The console has no usage figures, so there is no split to show."},
		map[string]any{"rows": []string{}, "caption": errUsageDisabled},
		map[string]any{"rows": []string{}, "caption": "LiteLLM has counted no model calls since it last restarted. Replicas that were not read are not counted."},
		"Since LiteLLM last restarted, from 32 of 40 replicas. Replicas that were not read are not counted. " + classes,
		"Since LiteLLM last restarted, from 1 of 1 replicas. " + noClass,
		"Since LiteLLM last restarted, from 1 of 1 replicas. " + classes + " " + keyless,
		"No LiteLLM replica answered, so there is no split to show.",
		"Since LiteLLM last restarted, from 1 of 1 replicas. " + classes,
		"Since LiteLLM last restarted, from 1 of 1 replicas. " + classes,
	})
	if err != nil {
		t.Fatal(err)
	}
	var got, wanted any
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(want, &wanted); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, wanted) {
		t.Errorf("spendByClass gave\n%v\nwant\n%v", got, wanted)
	}
	page := pageSource(t)
	// The page's keyless class is the auth hook's, or its sentence stops
	// printing when the hook renames the class.
	hook, err := os.ReadFile(callerAuthHookPath)
	if err != nil {
		t.Fatal(err)
	}
	hookClass := regexp.MustCompile(`(?m)^KEYLESS_CLASS = "([^"]+)"$`).FindSubmatch(hook)
	pageClass := regexp.MustCompile(`const KEYLESS_CLASS = "([^"]+)";`).FindStringSubmatch(page)
	if hookClass == nil || pageClass == nil {
		t.Fatalf("KEYLESS_CLASS not found: hook %v, page %v", hookClass != nil, pageClass != nil)
	}
	if string(hookClass[1]) != pageClass[1] {
		t.Errorf("index.html names the keyless class %q; the auth hook names it %q", pageClass[1], hookClass[1])
	}
	for _, id := range []string{`id="about-spend-classes"`, `id="about-spend-caption"`, "renderSpendByClass();"} {
		if !strings.Contains(page, id) {
			t.Errorf("index.html has no %s", id)
		}
	}
}

func TestPageUsageEmailDoesNotAskForAMissingJob(t *testing.T) {
	page := pageSource(t)
	for _, text := range []string{"run the usage-report cron job", "reports/kube-agents-usage-"} {
		if strings.Contains(page, text) {
			t.Errorf("index.html still mentions %q, which this release does not ship", text)
		}
	}
}

// Every catalog entry's SKILL.md link and "Lives at" line must point at a
// file in the tree, and SKILL_CATALOG must stay in parity with knownPlatformSkills.
func TestSkillCatalogPointsAtSkillsInTheTree(t *testing.T) {
	entry := regexp.MustCompile(`\{\s*name:\s*"([a-z0-9-]+)",\s*cat:\s*"[a-z]+",\s*(?:agent:\s*"(cluster|tse)",\s*)?desc:`)
	matches := entry.FindAllStringSubmatch(pageSource(t), -1)
	if len(matches) < 40 {
		t.Fatalf("found %d SKILL_CATALOG entries; the pattern no longer matches the catalog", len(matches))
	}
	inCatalog := make(map[string]bool, len(matches))
	for _, m := range matches {
		inCatalog[m[1]] = true
		dir := "platform"
		if m[2] != "" {
			dir = m[2]
		}
		path := "../../../agents/" + dir + "/skills/" + m[1] + "/SKILL.md"
		if _, err := os.Stat(path); err != nil {
			t.Errorf("catalog skill %s: %v", m[1], err)
		}
	}
	knownSet := make(map[string]bool, len(knownPlatformSkills))
	for _, name := range knownPlatformSkills {
		knownSet[name] = true
		if !inCatalog[name] {
			t.Errorf("knownPlatformSkills entry %q is missing from SKILL_CATALOG", name)
		}
	}
	for name := range inCatalog {
		if !knownSet[name] {
			t.Errorf("SKILL_CATALOG entry %q is missing from knownPlatformSkills", name)
		}
	}
}

// Opening the Upgrade dialog before About or Feedback must still fetch the
// environment, or the ownership line reads "owned by not readable from this
// console".
func TestPageUpgradeDialogFetchesTheEnvironment(t *testing.T) {
	open := pageJS(t, "openUpgrade")
	for _, want := range []string{"if (!lastEnvironment)", "fetchEnvironment().then(", "renderUpgradeModal();"} {
		if !strings.Contains(open, want) {
			t.Errorf("openUpgrade is missing %q:\n%s", want, open)
		}
	}
}

// feedbackSummaryPage is the script prelude the "/feedback summary" tests
// share: the page's own command handler, summary read, row replacement,
// artifact registry and Markdown renderer, over a stubbed fetch and stubbed
// rows. respond is the JavaScript expression fetch resolves to, called with
// the request's count from 1. A stubbed row has the three nodes messageRow
// gives a real one, which TestPageFeedbackSummaryRowSelectorsMatchMessageRow
// holds to the page.
func feedbackSummaryPage(t *testing.T, respond string) string {
	t.Helper()
	return `const SKILL_BY_NAME = {}; const skillUsage = new Map();
const pending = { centre: null, side: null };
const calls = [];
const fetched = [];
const reply = (status, body) => ({ ok: status >= 200 && status < 300, status, statusText: "", text: async () => body });
const respond = ` + respond + `;
const fetch = async url => { fetched.push(url); return respond(fetched.length); };
const makeContainer = id => ({
  id, rows: [], scrollTop: 0, scrollHeight: 100,
  querySelectorAll: () => [],
  insertBefore(row, ref) {
    this.rows.splice(this.rows.indexOf(row), 1);
    this.rows.splice(this.rows.indexOf(ref), 0, row);
  },
});
const containers = { "chat-stream": makeContainer("chat-stream"), "side-body": makeContainer("side-body") };
const elems = { ...containers };
const $ = id => elems[id];
const pane = { mode: "post", id: "p1", lastMsgId: 0 };
const inflight = {};
const nearBottom = () => true;
const postFeedbackDraft = (where, kindKey, title) => calls.push(["draft", where, kindKey, title]);
const openFeedback = (kind, title) => calls.push(["form", kind, title]);
const feedbackFormArgs = words => ["bug", words.slice(1).join(" ")];
` + pageJS(t,
		"SLASH_COMMANDS", "FEEDBACK_EMAIL", "FEEDBACK_SUMMARY_WORD", "FEEDBACK_SUMMARY_PATH",
		"FEEDBACK_SUMMARY_TAG", "FEEDBACK_SUMMARY_PENDING", "FEEDBACK_SUMMARY_UNAVAILABLE",
		"artifactSeq", "artifactStore", "artifactIdByKey", "registerArtifact", "updateArtifactText",
		"escapeHtml", "skillInfo", "renderInline", "renderMarkdown", "renderStepsSummaryHtml",
		"renderAuthorBody", "replaceRowText", "readBody", "fetchFeedbackSummary", "postFeedbackSummary",
		"markSideLocalRow", "findSlashCommand", "isLocalSlashCommand", "handleSlashCommand",
	) + `
const appendTo = (container, role, text, tag) => {
  const artId = text ? registerArtifact("Platform Agent (12:00 PM)", text, false, "markdown") : "";
  const copyBtn = { dataset: { copyArt: artId } };
  const openBtn = { dataset: { openArt: artId } };
  const bubble = { innerHTML: renderAuthorBody(role, text) };
  const nodes = {
    ".message-bubble": bubble,
    ".msg-actions [data-copy-art]": copyBtn,
    ".msg-actions [data-open-art]": openBtn,
  };
  const row = {
    role, tag: tag || "", dataset: {}, isConnected: true, parentNode: container, bubble, copyBtn, openBtn,
    querySelector: sel => nodes[sel] || null,
  };
  container.rows.push(row);
  return row;
};
const settle = () => new Promise(resolve => setImmediate(resolve));
const rows = () => [...containers["chat-stream"].rows, ...containers["side-body"].rows];
const copyText = row => (artifactStore[row.copyBtn.dataset.copyArt] || {}).rawText;
const openText = row => (artifactStore[row.openBtn.dataset.openArt] || {}).rawText;
const artifactsHolding = text => Object.values(artifactStore).filter(a => a.rawText === text).length;
`
}

// feedbackSummaryFenced is a summary as the endpoint returns it: the block
// inside its own code fence. feedbackSummaryFencedBody is what is inside.
const (
	feedbackSummaryFencedBody = `kube-agents usage & feedback summary (2026-01-02)\nenvironment: v1.2.3`
	feedbackSummaryFenced     = "```\\n" + feedbackSummaryFencedBody + "\\n```"
	feedbackSummaryFallback   = "The usage summary is not available right now."
	feedbackHelpOpening       = "**/feedback** drafts an email"
)

// "/feedback summary" prints the block GET /api/feedback-summary returns, as
// chat does for the same command, in the pane it was typed in: one row, whose
// placeholder is replaced in place, with the fence drawn as a code block that
// has its own Copy, and the row's Copy and Expand acting on the final text.
func TestPageFeedbackSummaryPrintsTheEndpointText(t *testing.T) {
	script := feedbackSummaryPage(t, `() => reply(200, JSON.stringify({ text: "`+feedbackSummaryFenced+`", available: true }))`) + `
(async () => {
  const text = "` + feedbackSummaryFenced + `";
  const handled = [handleSlashCommand("/feedback summary", "centre"), handleSlashCommand("/feedback summary", "side")];
  const placeholders = rows().map(r => r.bubble.innerHTML.includes(FEEDBACK_SUMMARY_PENDING));
  await settle();
  const codeIds = rows().map(r => (r.bubble.innerHTML.match(/class="btn-code-act" data-copy-art="([^"]+)"/) || [])[1]);
  console.log(JSON.stringify({
    handled, fetched, placeholders,
    rowsPerPane: [containers["chat-stream"].rows.length, containers["side-body"].rows.length],
    tags: rows().map(r => r.tag),
    local: rows().map(r => r.dataset.localRow),
    codeBlock: rows().map(r => r.bubble.innerHTML.includes('<div class="code-wrap">')),
    summaryShown: rows().map(r => r.bubble.innerHTML.includes("kube-agents usage &amp; feedback summary (2026-01-02)")),
    placeholderLeft: rows().map(r => r.bubble.innerHTML.includes(FEEDBACK_SUMMARY_PENDING)),
    helpShown: rows().map(r => r.bubble.innerHTML.includes("drafts an email")),
    codeCopy: codeIds.map(id => (artifactStore[id] || {}).rawText === "` + feedbackSummaryFencedBody + `"),
    rowCopy: rows().map(r => copyText(r) === text),
    rowOpen: rows().map(r => openText(r) === text),
    finalArtifacts: artifactsHolding(text),
    placeholderArtifacts: artifactsHolding(FEEDBACK_SUMMARY_PENDING),
    artifacts: Object.keys(artifactStore).length,
    calls,
  }));
})();`
	want := `{"handled":[true,true],"fetched":["/api/feedback-summary","/api/feedback-summary"],"placeholders":[true,true],` +
		`"rowsPerPane":[1,1],"tags":["feedback summary","feedback summary"],"local":["1","1"],"codeBlock":[true,true],` +
		`"summaryShown":[true,true],"placeholderLeft":[false,false],"helpShown":[false,false],"codeCopy":[true,true],` +
		`"rowCopy":[true,true],"rowOpen":[true,true],"finalArtifacts":1,"placeholderArtifacts":0,"artifacts":2,"calls":[]}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("/feedback summary in the centre and side panes:\n got %s\nwant %s", got, want)
	}
}

// The notice the server sends when no summary is available prints as it is;
// a read that fails, or a body with no usable text, prints the one fixed line.
func TestPageFeedbackSummaryNoticeAndFallback(t *testing.T) {
	const notice = "No usage has been recorded on this install yet."
	for _, tc := range []struct {
		name, respond, want string
	}{
		{"not available", `() => reply(200, JSON.stringify({ text: "` + notice + `", available: false }))`, notice},
		{"server error", `() => reply(500, JSON.stringify({ text: "must not print", error: "boom" }))`, feedbackSummaryFallback},
		{"rejected fetch", `() => { throw new Error("network down"); }`, feedbackSummaryFallback},
		{"body without text", `() => reply(200, JSON.stringify({ available: true }))`, feedbackSummaryFallback},
		{"text is not a string", `() => reply(200, JSON.stringify({ text: { a: 1 }, available: true }))`, feedbackSummaryFallback},
		{"empty text", `() => reply(200, JSON.stringify({ text: "  ", available: true }))`, feedbackSummaryFallback},
		{"body is not JSON", `() => reply(200, "<html>sign in</html>")`, feedbackSummaryFallback},
	} {
		t.Run(tc.name, func(t *testing.T) {
			script := feedbackSummaryPage(t, tc.respond) + `
(async () => {
  handleSlashCommand("/feedback summary", "centre");
  await settle();
  const row = rows()[0];
  console.log(JSON.stringify({
    rows: rows().length,
    shown: row.bubble.innerHTML.replace(/<[^>]+>/g, ""),
    copy: copyText(row),
    open: openText(row),
    artifacts: Object.values(artifactStore).map(a => a.rawText),
  }));
})();`
			text := strconv.Quote(tc.want)
			want := `{"rows":1,"shown":` + text + `,"copy":` + text + `,"open":` + text + `,"artifacts":[` + text + `]}`
			if got := runPageJS(t, script); got != want {
				t.Errorf("/feedback summary when %s:\n got %s\nwant %s", tc.name, got, want)
			}
		})
	}
}

// The command is exactly the word "summary" after /feedback, in any case, as
// IsFeedbackSummaryCommand reads it in chat. More words after it are not the
// command: the console answers them as it answers any /feedback text that
// names no kind, with the /feedback help. The kinds and the form are as before.
func TestPageFeedbackSummaryMatchesTheWordAlone(t *testing.T) {
	script := feedbackSummaryPage(t, `() => reply(200, JSON.stringify({ text: "SUMMARY-TEXT", available: true }))`) + `
(async () => {
  const out = {};
  for (const typed of [
    "/feedback summary", "/feedback SUMMARY", "  /FeedBack   Summary  ",
    "/feedback summary extra words", "/feedback summar", "/feedback summaries",
    "/feedback", "/feedback usage", "/feedback bug it broke", "/feedback form",
  ]) {
    const before = [fetched.length, rows().length, calls.length];
    handleSlashCommand(typed, "centre");
    await settle();
    const row = rows().length > before[1] ? rows()[rows().length - 1] : null;
    out[typed] = fetched.length > before[0]
      ? "summary:" + copyText(row)
      : row
        ? (copyText(row).startsWith("` + feedbackHelpOpening + `") ? "help" : "row:" + copyText(row))
        : calls.slice(before[2]).map(c => c.join("|")).join(",");
  }
  console.log(JSON.stringify(out));
})();`
	want := `{"/feedback summary":"summary:SUMMARY-TEXT","/feedback SUMMARY":"summary:SUMMARY-TEXT","  /FeedBack   Summary  ":"summary:SUMMARY-TEXT",` +
		`"/feedback summary extra words":"help","/feedback summar":"help","/feedback summaries":"help","/feedback":"help",` +
		`"/feedback usage":"draft|centre|usage|","/feedback bug it broke":"draft|centre|bug|it broke","/feedback form":"form|bug|"}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("what each /feedback text ran:\n got %s\nwant %s", got, want)
	}
}

// Two summaries typed in the same minute start from one shared placeholder
// artifact. Each row ends with its own text behind its Copy and Expand, and a
// row that left the page before its summary arrived is not written to.
func TestPageFeedbackSummaryRowsKeepTheirOwnText(t *testing.T) {
	script := feedbackSummaryPage(t, `n => reply(200, JSON.stringify({ text: "SUMMARY-" + n, available: true }))`) + `
(async () => {
  handleSlashCommand("/feedback summary", "centre");
  handleSlashCommand("/feedback summary", "side");
  handleSlashCommand("/feedback summary", "centre");
  const shared = new Set(rows().map(r => r.copyBtn.dataset.copyArt)).size;
  containers["chat-stream"].rows[1].isConnected = false;
  await settle();
  console.log(JSON.stringify({
    shared,
    shown: rows().map(r => r.bubble.innerHTML.replace(/<[^>]+>/g, "")),
    copy: rows().map(copyText),
    open: rows().map(openText),
    placeholderArtifacts: artifactsHolding(FEEDBACK_SUMMARY_PENDING),
  }));
})();`
	want := `{"shared":1,"shown":["SUMMARY-1","Reading the usage summary…","SUMMARY-2"],"copy":["SUMMARY-1","SUMMARY-1","SUMMARY-2"],` +
		`"open":["SUMMARY-1","SUMMARY-1","SUMMARY-2"],"placeholderArtifacts":0}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("three summaries sharing a placeholder:\n got %s\nwant %s", got, want)
	}
}

// replaceRowText reads a row through three selectors; the stubbed rows above
// answer them, so this holds them to the markup messageRow builds.
func TestPageFeedbackSummaryRowSelectorsMatchMessageRow(t *testing.T) {
	row := pageJS(t, "messageRow")
	for _, markup := range []string{
		`<span class="msg-actions">`,
		`class="btn-msg-act" data-copy-art="${msgArtId}"`,
		`class="btn-msg-act" data-open-art="${msgArtId}"`,
		`<div class="message-bubble">`,
	} {
		if !strings.Contains(row, markup) {
			t.Errorf("messageRow no longer builds %s, which replaceRowText selects", markup)
		}
	}
	replace := pageJS(t, "replaceRowText")
	for _, sel := range []string{`".message-bubble"`, `".msg-actions [data-copy-art]"`, `".msg-actions [data-open-art]"`} {
		if !strings.Contains(replace, sel) {
			t.Errorf("replaceRowText no longer selects %s, which the stubbed rows answer", sel)
		}
	}
}

// /help, the bare /feedback help and the autocomplete entry each name the
// command.
func TestPageHelpListsFeedbackSummary(t *testing.T) {
	script := feedbackSummaryPage(t, `() => reply(500, "")`) + `
(async () => {
  handleSlashCommand("/help", "centre");
  handleSlashCommand("/feedback", "centre");
  await settle();
  console.log(JSON.stringify({
    help: rows().map(r => copyText(r).includes("` + "- `/feedback summary` — " + `")),
    autocomplete: SLASH_COMMANDS.find(c => c.token === "/feedback").desc.includes("/feedback summary"),
    fetched: fetched.length,
  }));
})();`
	want := `{"help":[true,true],"autocomplete":true,"fetched":0}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("where /feedback summary is listed:\n got %s\nwant %s", got, want)
	}
}

// "/feedback summary" is a local command: both composers keep Send enabled
// for it and run it while a turn is in flight, and the row lands above the
// working row rather than starting a turn.
func TestPageFeedbackSummaryRunsWhileTheThreadIsBusy(t *testing.T) {
	script := feedbackSummaryPage(t, `() => reply(200, JSON.stringify({ text: "SUMMARY-TEXT", available: true }))`) + `
const inputs = { "prompt-input": { value: "" }, "side-input": { value: "" }, "btn-send": {}, "side-send": {} };
Object.assign(elems, inputs);
` + pageJS(t, "updateComposer", "updateSideComposer", "sendFromInput", "sendFromSide") + `
const document = { querySelectorAll: () => [] };
const activeId = "t1";
inflight.p1 = { text: "fix it" };
const findThread = id => ({ id });
const isThreadBusy = () => true;
const submitMessage = text => calls.push(["submit", text]);
const startInflight = (id, text) => { calls.push(["turn", id, text]); return {}; };
(async () => {
  pending.centre = { row: appendTo(containers["chat-stream"], "agent", "", "working"), id: "t1" };
  pending.side = { row: appendTo(containers["side-body"], "agent", "", "working"), id: "p1" };
  const typed = "/feedback summary";
  inputs["prompt-input"].value = typed;
  updateComposer();
  const centreSend = inputs["btn-send"].disabled;
  sendFromInput();
  inputs["side-input"].value = typed;
  updateSideComposer();
  const sideSend = inputs["side-send"].disabled;
  await sendFromSide();
  await settle();
  inputs["prompt-input"].value = "/status";
  updateComposer();
  console.log(JSON.stringify({
    centreSend, sideSend, promptCommandSend: inputs["btn-send"].disabled,
    cleared: [inputs["prompt-input"].value === "/status", inputs["side-input"].value],
    centre: containers["chat-stream"].rows.map(r => r.tag + ":" + (copyText(r) || "")),
    side: containers["side-body"].rows.map(r => r.tag + ":" + (copyText(r) || "")),
    fetched: fetched.length,
    calls,
  }));
})();`
	want := `{"centreSend":false,"sideSend":false,"promptCommandSend":true,"cleared":[true,""],` +
		`"centre":["feedback summary:SUMMARY-TEXT","working:"],"side":["feedback summary:SUMMARY-TEXT","working:"],` +
		`"fetched":2,"calls":[]}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("/feedback summary while a turn is in flight:\n got %s\nwant %s", got, want)
	}
}

// Local slash commands such as /feedback and /help must still run from the
// centre and side composers when the active thread has a turn in flight,
// while prompt commands and regular messages remain blocked until idle, and
// side-pane local cards stay anchored to the transcript message they followed.
func TestPageLocalSlashCommandsBypassBusyGuard(t *testing.T) {
	fns := []string{
		"consoleDoor", "gatewayDoor",
		"SLASH_COMMANDS", "FEEDBACK_SUMMARY_WORD", "updateComposer", "updateSideComposer", "refreshPane",
		"postFeedbackDraft", "handleSlashCommand", "insideCodeFence",
		"wireAutocomplete", "useSkillInChat", "sendFromInput", "sendFromSide",
	}
	page := pageSource(t)
	for _, opt := range []string{"findSlashCommand", "isLocalSlashCommand", "syncComposerButton", "markSideLocalRow", "sideLocalRows"} {
		if strings.Contains(page, "function "+opt+"(") {
			fns = append(fns, opt)
		}
	}
	script := `const makeInput = id => {
  const listeners = {};
  return {
    id, value: "", selectionStart: 0,
    setSelectionRange(s) { this.selectionStart = s; },
    focus() {},
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    fire(ev, e = {}) { (listeners[ev] || []).forEach(fn => fn(e)); },
  };
};
const makePopup = () => ({ hidden: true, innerHTML: "", addEventListener() {}, querySelector() { return null; } });
const promptInput = makeInput("prompt-input");
const sideInput = makeInput("side-input");
const centreAc = makePopup();
const sideAc = makePopup();
const btnSend = { disabled: false };
const sideSend = { disabled: false };
const chatChildren = [];
const sideChildren = [];
const matchesAttr = (el, attr) => {
  const d = el && el.dataset;
  if (!d) return false;
  if (attr === '[data-local-row="1"]' || attr === "[data-local-row]") return d.localRow === "1";
  if (attr === "[data-msg-id]") return !!d.msgId;
  if (attr === "[data-inflight-user]") return !!d.inflightUser;
  if (attr === "[data-fallback-reply]") return !!d.fallbackReply;
  return false;
};
const makeStream = arr => {
  const stream = {
    scrollTop: 0, scrollHeight: 100, clientHeight: 100,
    querySelectorAll(sel) {
      const parts = sel.split(",").map(s => s.trim());
      return arr.filter(c => parts.some(p => matchesAttr(c, p)));
    },
    replaceChildren(...els) {
      arr.forEach(c => { if (c) c.parentNode = null; });
      arr.length = 0;
      els.forEach(el => stream.appendChild(el));
    },
    appendChild(el) {
      const prev = arr.indexOf(el);
      if (prev >= 0) arr.splice(prev, 1);
      el.parentNode = stream;
      arr.push(el);
      return el;
    },
    insertBefore(el, ref) {
      const prev = arr.indexOf(el);
      if (prev >= 0) arr.splice(prev, 1);
      el.parentNode = stream;
      const idx = arr.indexOf(ref);
      if (idx >= 0) arr.splice(idx, 0, el);
      else arr.push(el);
      return el;
    },
  };
  return stream;
};
const chatStream = makeStream(chatChildren);
const sideBody = makeStream(sideChildren);
const elems = {
  "prompt-input": promptInput, "side-input": sideInput,
  "centre-ac": centreAc, "side-ac": sideAc,
  "btn-send": btnSend, "side-send": sideSend,
  "chat-stream": chatStream, "side-body": sideBody,
};
const $ = id => elems[id];
const document = { querySelectorAll: () => [] };
let activeId = "t1", view = "thread", paneToken = 0;
const pane = { mode: "post", id: "p1", latestId: null, lastMsgId: 0 };
const pending = { centre: null, side: null };
const inflight = {};
const lastTurnMeta = {};
const FEEDBACK_EMAIL = "kube-agents-feedback@google.com";
const FEEDBACK_KINDS = { bug: { body: "bug body" } };
const findThread = id => ({ id });
const isThreadBusy = () => true;
const startInflight = (id, text) => {
  inflight[id] = { text, startedAt: 0, steps: [] };
  return inflight[id];
};
const removePending = where => {
  const p = pending[where];
  if (p && p.row && p.row.parentNode) {
    const c = where === "side" ? sideChildren : chatChildren;
    const i = c.indexOf(p.row);
    if (i >= 0) c.splice(i, 1);
    p.row.parentNode = null;
  }
  pending[where] = null;
};
const pollChannels = () => {};
let runTurnResult = null;
const calls = [];
const submitMessage = text => calls.push(["submit", text]);
const runTurn = async (id, text) => {
  if (runTurnResult) return runTurnResult;
  calls.push(["turn", id, text]);
  return {};
};
let nextTranscript = { data: { latest_id: 1, messages: [{ id: 1, role: "assistant", content: "initial", timestamp: 100 }] } };
const fetchTranscript = async () => nextTranscript;
const fetchEnvironment = async () => {};
const feedbackContextMarkdown = () => "env";
const feedbackEmailText = (k, t, b) => k + ":" + t + ":" + b;
const feedbackMailtoHref = () => "mailto:x";
const escapeHtml = s => String(s);
const registerArtifact = () => "art1";
const artifactStore = { art1: {} };
const nearBottom = () => true;
const recordSpecialistFromCard = () => {};
const noteMessageActivity = () => {};
const dayLabel = () => "";
const messageRow = (role, text, tag, _at, _card, _meta, msg) => ({
  role, text, tag: tag || "", msgId: msg && msg.id ? msg.id : 0,
  dataset: {}, parentNode: null, scrolled: false,
  scrollIntoView() { this.scrolled = true; },
  querySelector: () => ({ innerHTML: "", querySelector: () => null }),
});
const appendTo = (container, role, text, tag, at, card, meta, msg) => {
  const r = messageRow(role, text, tag, at, card, meta, msg);
  container.appendChild(r);
  return r;
};
const showPending = (where, id) => {
  const container = where === "side" ? sideBody : chatStream;
  const row = appendTo(container, "agent", "", "working");
  pending[where] = { row, id };
};
const refreshSkillsBars = () => {};
const closeSkillModal = () => {};
const rowSlots = arr => arr.map(c => c.dataset && c.dataset.localRow === "1"
  ? "local:" + c.tag
  : c.tag ? "tag:" + c.tag
  : c.msgId ? "msg:" + c.msgId
  : c.role + ":" + c.text);
` + pageJS(t, fns...) + `
(async () => {
  wireAutocomplete(promptInput, "centre-ac", sendFromInput);
  wireAutocomplete(sideInput, "side-ac", sendFromSide);

  promptInput.value = "";
  updateComposer();
  const btnBusyEmpty = btnSend.disabled;

  // Typing /feedback and pressing Enter accepts autocomplete; button enables immediately.
  promptInput.value = "/feedback";
  promptInput.selectionStart = 9;
  promptInput.fire("input");
  promptInput.fire("keydown", { key: "Enter", shiftKey: false, preventDefault() {} });
  const afterAcVal = promptInput.value;
  const btnBusyAfterAc = btnSend.disabled;

  // Clicking Send (or pressing Enter again) runs /feedback before pending.centre.row, scrolls it into view, and re-disables the button.
  showPending("centre", "t1");
  sendFromInput();
  const feedbackVal = promptInput.value;
  const btnAfterFeedback = btnSend.disabled;
  const chatSlots = rowSlots(chatChildren);
  const chatScrolled = !!(chatChildren[0] && chatChildren[0].scrolled);

  // useSkillInChat replaces a local command with a non-local prompt and disables the button.
  promptInput.value = "/help";
  promptInput.selectionStart = 5;
  promptInput.fire("input");
  const btnBeforeSkill = btnSend.disabled;
  pane.mode = "closed";
  useSkillInChat("gke-audit");
  const btnAfterSkill = btnSend.disabled;
  pane.mode = "post";

  // Prompt commands stay blocked while busy.
  promptInput.value = "/status";
  promptInput.selectionStart = 7;
  promptInput.fire("input");
  const btnBusyStatus = btnSend.disabled;
  sendFromInput();
  const statusVal = promptInput.value;

  // Side pane: load initial message (id=1), start an in-flight reply ("fix it"),
  // then run /help while busy. /help lands before the working spinner and stays
  // anchored between "fix it" (id=2) and the agent reply (id=3) once completed.
  await refreshPane(true);
  inflight.p1 = { text: "fix it" };
  await refreshPane(true);
  updateSideComposer();

  sideInput.value = "/help";
  sideInput.selectionStart = 5;
  sideInput.fire("input");
  const sideBtnBusyHelp = sideSend.disabled;
  await sendFromSide();
  const sideHelpVal = sideInput.value;
  const sideBtnAfterHelp = sideSend.disabled;
  const slotsWhileBusy = rowSlots(sideChildren);

  delete inflight.p1;
  nextTranscript = {
    data: {
      latest_id: 3,
      messages: [
        { id: 1, role: "assistant", content: "initial", timestamp: 100 },
        { id: 2, role: "user", content: "fix it", timestamp: 101 },
        { id: 3, role: "assistant", content: "Done.", timestamp: 102 },
      ],
    },
  };
  await refreshPane(true);
  const slotsAfterTurn = rowSlots(sideChildren);

  // Run /feedback while idle after id=3, then simulate pollPane seeing id=4:
  // neither local card migrates below id=4.
  sideInput.value = "/feedback bug broken";
  sideInput.selectionStart = sideInput.value.length;
  sideInput.fire("input");
  await sendFromSide();

  const pollTranscript = {
    data: {
      latest_id: 4,
      messages: [
        { id: 1, role: "assistant", content: "initial", timestamp: 100 },
        { id: 2, role: "user", content: "fix it", timestamp: 101 },
        { id: 3, role: "assistant", content: "Done.", timestamp: 102 },
        { id: 4, role: "assistant", content: "later update", timestamp: 103 },
      ],
    },
  };
  nextTranscript = pollTranscript;
  await refreshPane(false);
  const slotsAfterPoll = rowSlots(sideChildren);

  // Forced error refresh preserves local rows, anchors any new local command run
  // during the error to pane.lastMsgId (4), and restores exact positions on recovery.
  nextTranscript = { error: "upstream 502" };
  await refreshPane(true);
  const slotsDuringError = rowSlots(sideChildren);
  sideInput.value = "/help";
  sideInput.selectionStart = 5;
  sideInput.fire("input");
  await sendFromSide();
  nextTranscript = pollTranscript;
  await refreshPane(true);
  const slotsAfterRecovery = rowSlots(sideChildren);

  // Once the 200-row transcript window advances past anchor IDs, old local cards age out.
  nextTranscript = {
    data: {
      latest_id: 210,
      messages: [{ id: 205, role: "assistant", content: "window moved", timestamp: 300 }],
    },
  };
  await refreshPane(false);
  const slotsAfterWindowAdvance = rowSlots(sideChildren);

  // Zero-text session with non-zero latest_id (tool-only rows) anchors at 0 so the first text row keeps the card.
  pane.id = "p2";
  pane.latestId = null;
  pane.lastMsgId = 0;
  sideBody.replaceChildren();
  nextTranscript = { data: { latest_id: 2, messages: [] } };
  await refreshPane(true);
  sideInput.value = "/help";
  sideInput.selectionStart = 5;
  sideInput.fire("input");
  await sendFromSide();
  nextTranscript = {
    data: {
      latest_id: 3,
      messages: [{ id: 3, role: "assistant", content: "first text", timestamp: 400 }],
    },
  };
  await refreshPane(false);
  const slotsZeroTextThenFirst = rowSlots(sideChildren);

  // When post-turn refreshPane(true) fails and sendFromSide renders the fallback reply row,
  // a local command run below it anchors after the turn's assistant reply on poll recovery.
  runTurnResult = { reply: "fallback ok" };
  nextTranscript = { error: "upstream 502" };
  sideInput.value = "fix2";
  await sendFromSide();
  runTurnResult = null;
  sideInput.value = "/help";
  sideInput.selectionStart = 5;
  sideInput.fire("input");
  await sendFromSide();
  nextTranscript = {
    data: {
      latest_id: 5,
      messages: [
        { id: 3, role: "assistant", content: "first text", timestamp: 400 },
        { id: 4, role: "user", content: "fix2", timestamp: 401 },
        { id: 5, role: "assistant", content: "fallback ok", timestamp: 402 },
      ],
    },
  };
  await refreshPane(false);
  const slotsAfterFallbackRecovery = rowSlots(sideChildren);

  inflight.p2 = { text: "busy again" };
  sideInput.value = "/status";
  sideInput.selectionStart = 7;
  sideInput.fire("input");
  const sideBtnBusyStatus = sideSend.disabled;
  await sendFromSide();
  const sideStatusVal = sideInput.value;

  console.log(JSON.stringify({
    btnBusyEmpty, afterAcVal, btnBusyAfterAc, feedbackVal, btnAfterFeedback,
    btnBeforeSkill, btnAfterSkill, btnBusyStatus, statusVal,
    sideBtnBusyHelp, sideHelpVal, sideBtnAfterHelp,
    slotsWhileBusy, slotsAfterTurn, slotsAfterPoll,
    slotsDuringError, slotsAfterRecovery, slotsAfterWindowAdvance, slotsZeroTextThenFirst,
    slotsAfterFallbackRecovery,
    sideBtnBusyStatus, sideStatusVal,
    chatSlots, chatScrolled,
    calls,
  }));
})();`
	want := `{"btnBusyEmpty":true,"afterAcVal":"/feedback ","btnBusyAfterAc":false,"feedbackVal":"","btnAfterFeedback":true,"btnBeforeSkill":false,"btnAfterSkill":true,"btnBusyStatus":true,"statusVal":"/status","sideBtnBusyHelp":false,"sideHelpVal":"","sideBtnAfterHelp":true,"slotsWhileBusy":["msg:1","user:fix it","local:help","tag:working"],"slotsAfterTurn":["msg:1","msg:2","local:help","msg:3"],"slotsAfterPoll":["msg:1","msg:2","local:help","msg:3","local:feedback draft","msg:4"],"slotsDuringError":["tag:error","local:help","local:feedback draft"],"slotsAfterRecovery":["msg:1","msg:2","local:help","msg:3","local:feedback draft","msg:4","local:help"],"slotsAfterWindowAdvance":["msg:205"],"slotsZeroTextThenFirst":["local:help","msg:3"],"slotsAfterFallbackRecovery":["local:help","msg:3","msg:4","msg:5","local:help"],"sideBtnBusyStatus":true,"sideStatusVal":"/status","chatSlots":["local:help","tag:working"],"chatScrolled":true,"calls":[]}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("local slash command busy-guard result = %s, want %s", got, want)
	}
}

func TestPageScopeRosterRendersConnectivityOutcomesAndRemediation(t *testing.T) {
	cCount := 1
	pendingCount := 2
	zeroCount := 0
	resp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			Present:  true,
			Boundary: true,
			Projects: []upstreamScopeProject{
				{ID: "proj-a", Via: []string{"management"}, Outcome: "ok", State: "in-scope", Clusters: &cCount},
				{ID: "proj-b", Via: []string{"explicit"}, Outcome: "denied", State: "in-scope"},
				{ID: "proj-c", Via: []string{"folders/123"}, Outcome: "api-disabled", State: "in-scope"},
				{ID: "proj-d", Via: []string{"explicit"}, Outcome: "unreachable", State: "in-scope"},
				{ID: "proj-e", Via: []string{"explicit"}, Outcome: "over-cap", State: "in-scope", Clusters: &zeroCount},
				{ID: "proj-pending", Via: []string{"explicit"}, Outcome: "ok", State: "in-scope", Clusters: &pendingCount},
			},
			Containers: []upstreamScopeContainer{
				{ID: "folders/123", Outcome: "denied", Projects: 0},
				{ID: "folders/999", Outcome: "ok", Projects: 2},
			},
			Profiles: map[string]string{
				"cluster-proj-a-prod-a-us-central1": "proj-a",
			},
			ProfileIdentities: []upstreamProfileIdentity{
				{
					Profile:  "cluster-proj-a-prod-a-us-central1",
					Project:  "proj-a",
					Cluster:  "prod-a",
					Location: "us-central1",
					Ready:    true,
				},
			},
			EventWatcher: &upstreamEventWatcher{
				Enabled:       true,
				Reachable:     true,
				WatchSetReady: true,
				ClustersUp:    1,
				ClustersTotal: 1,
				Clusters: []upstreamEventWatcherTarget{
					{Cluster: "prod-a", Project: "proj-a", Location: "us-central1", Up: true},
				},
			},
		},
		true,
		true,
		"",
		time.Date(2026, 11, 26, 5, 20, 0, 0, time.UTC),
	)
	fallbackResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{},
		false,
		true,
		"",
		time.Date(2026, 11, 26, 5, 20, 0, 0, time.UTC),
	)
	wireJSON, err := json.Marshal(resp)
	if err != nil {
		t.Fatalf("marshal scopeResponse: %v", err)
	}
	fallbackJSON, err := json.Marshal(fallbackResp)
	if err != nil {
		t.Fatalf("marshal fallbackResp: %v", err)
	}

	script := pageJS(t,
		"escapeHtml",
		"lastInsights",
		"lastScope",
		"scopeOutcomeBadgeHtml",
		"renderScopeRosterHtml",
	) + "\nlastInsights = {cluster: {name: 'prod-a', project: 'proj-a', location: 'us-central1'}};\nconst payload = " + string(wireJSON) + ";\nconst html = renderScopeRosterHtml(payload);\nconst fallbackHtml = renderScopeRosterHtml(" + string(fallbackJSON) + ");\nconst loadingHtml = renderScopeRosterHtml(null);\n" + `
console.log(JSON.stringify({
  hasProjA: html.includes("Project: proj-a"),
  hasClusterProdA: html.includes("proj-a / us-central1 / prod-a"),
  hasProfileSlug: html.includes("Profile: cluster-proj-a-prod-a-us-central1 · via management"),
  hasWatcherActive: html.includes("Event watcher active"),
  hasOverCapBadge: html.includes("over-cap") && html.includes("spec.scope.maxProjects"),
  hasDeniedHint: html.includes("roles/container.viewer"),
  hasApiDisabledHint: html.includes("container.googleapis.com"),
  hasUnreachableHint: html.includes("VPC egress"),
  hasFailedContainer: html.includes("Container: folders/123") && html.includes("roles/cloudasset.viewer") && !html.includes("Container: folders/999"),
  hasEmptyProjectStatus: html.includes("No clusters active in this project (denied)."),
  hasPendingClustersStatus: html.includes("2 clusters discovered, profiles pending (ok)."),
  hasNoneYetProfile: fallbackHtml.includes("Profile: none yet · via management") && !fallbackHtml.includes("cluster-prod-a"),
  loadingNotGreenOK: loadingHtml.includes("loading") && loadingHtml.includes("badge-grey") && !loadingHtml.includes("badge-green"),
  noBogusPlaceholderProfile: !html.includes("cluster-("),
}));
`
	want := `{"hasProjA":true,"hasClusterProdA":true,"hasProfileSlug":true,"hasWatcherActive":true,"hasOverCapBadge":true,"hasDeniedHint":true,"hasApiDisabledHint":true,"hasUnreachableHint":true,"hasFailedContainer":true,"hasEmptyProjectStatus":true,"hasPendingClustersStatus":true,"hasNoneYetProfile":true,"loadingNotGreenOK":true,"noBogusPlaceholderProfile":true}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("renderScopeRosterHtml output checks = %s, want %s", got, want)
	}
}

func TestPageAlertsEmptyStateRendersWatcherAndScheduleBanner(t *testing.T) {
	watchingResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			EventWatcher: &upstreamEventWatcher{
				Enabled:       true,
				Reachable:     true,
				WatchSetReady: true,
				ClustersUp:    2,
				ClustersTotal: 2,
			},
		},
		true,
		true,
		"",
		time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC),
	)
	startingResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			EventWatcher: &upstreamEventWatcher{
				Enabled:       true,
				Reachable:     true,
				WatchSetReady: false,
				ClustersUp:    0,
				ClustersTotal: 2,
			},
		},
		true,
		true,
		"",
		time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC),
	)
	degradedResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			EventWatcher: &upstreamEventWatcher{
				Enabled:       true,
				Reachable:     true,
				WatchSetReady: true,
				ClustersUp:    0,
				ClustersTotal: 2,
			},
		},
		true,
		true,
		"",
		time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC),
	)
	unreachableResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			EventWatcher: &upstreamEventWatcher{
				Enabled:   true,
				Reachable: false,
				Error:     "k8s-event-watcher metrics unreachable: ConnectionRefusedError",
			},
		},
		true,
		true,
		"",
		time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC),
	)
	disabledResp := buildScopeResponse(
		config{ProjectID: "proj-a", Location: "us-central1", ClusterName: "prod-a"},
		upstreamScopePayload{
			EventWatcher: &upstreamEventWatcher{
				Enabled: false,
			},
		},
		true,
		true,
		"",
		time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC),
	)
	watchingJSON, err := json.Marshal(watchingResp)
	if err != nil {
		t.Fatalf("marshal watchingResp: %v", err)
	}
	startingJSON, err := json.Marshal(startingResp)
	if err != nil {
		t.Fatalf("marshal startingResp: %v", err)
	}
	degradedJSON, err := json.Marshal(degradedResp)
	if err != nil {
		t.Fatalf("marshal degradedResp: %v", err)
	}
	unreachableJSON, err := json.Marshal(unreachableResp)
	if err != nil {
		t.Fatalf("marshal unreachableResp: %v", err)
	}
	disabledJSON, err := json.Marshal(disabledResp)
	if err != nil {
		t.Fatalf("marshal disabledResp: %v", err)
	}

	script := pageJS(t,
		"escapeHtml",
		"CHANNELS",
		"renderAlertsEmptyStateHtml",
	) + "\nconst htmlWatching = renderAlertsEmptyStateHtml(" + string(watchingJSON) + ");\nconst htmlStarting = renderAlertsEmptyStateHtml(" + string(startingJSON) + ");\nconst htmlDegraded = renderAlertsEmptyStateHtml(" + string(degradedJSON) + ");\nconst htmlUnreachable = renderAlertsEmptyStateHtml(" + string(unreachableJSON) + ");\nconst htmlDisabled = renderAlertsEmptyStateHtml(" + string(disabledJSON) + ");\nconst htmlNull = renderAlertsEmptyStateHtml(null);\n" + `
const activeClaim = "Proactive fleet monitoring is active.";
const allHtmls = [htmlWatching, htmlStarting, htmlDegraded, htmlUnreachable, htmlDisabled, htmlNull];
console.log(JSON.stringify({
  hasEmptyHeadline: htmlWatching.includes(CHANNELS.alerts.empty),
  hasWatcherDetail: htmlWatching.includes("Watching 2 of 2 clusters for Kubernetes Warning events"),
  hasWatchingBadge: htmlWatching.includes("Watching") && htmlWatching.includes("badge-green"),
  hasWatchingLead: htmlWatching.includes(activeClaim),
  hasStartingBadge: htmlStarting.includes("Starting") && htmlStarting.includes("badge-amber"),
  hasStartingLead: !htmlStarting.includes(activeClaim) && htmlStarting.includes("starting up") && htmlStarting.includes("UTC schedule"),
  hasDegradedBadge: htmlDegraded.includes("Degraded") && htmlDegraded.includes("badge-amber") && !htmlDegraded.includes("badge-green"),
  hasDegradedLead: !htmlDegraded.includes(activeClaim) && htmlDegraded.includes("degraded") && htmlDegraded.includes("UTC schedule"),
  hasUnreachableBadge: htmlUnreachable.includes("Unreachable") && htmlUnreachable.includes("badge-amber"),
  hasUnreachableLead: !htmlUnreachable.includes(activeClaim) && htmlUnreachable.includes("unreachable") && htmlUnreachable.includes("UTC schedule"),
  hasDisabledBadge: htmlDisabled.includes("Disabled") && htmlDisabled.includes("badge-grey"),
  hasDisabledLead: !htmlDisabled.includes(activeClaim) && htmlDisabled.includes("disabled") && htmlDisabled.includes("UTC schedule"),
  hasLoadingBadge: htmlNull.includes("Loading") && htmlNull.includes("badge-grey") && !htmlNull.includes("Disabled"),
  hasLoadingLead: !htmlNull.includes(activeClaim) && htmlNull.includes("Checking Kubernetes Event Watcher status") && htmlNull.includes("UTC schedule"),
  noFalseAuditPostHereClaim: allHtmls.every((h) => !h.includes("post anomaly reports")),
  hasNextAudit: htmlWatching.includes("Security &amp; RBAC Posture Audit at 2099-03-15T06:20:00Z"),
  hasStarterPrompt: htmlWatching.includes("data-starter-prompt="),
}));
`
	want := `{"hasEmptyHeadline":true,"hasWatcherDetail":true,"hasWatchingBadge":true,"hasWatchingLead":true,"hasStartingBadge":true,"hasStartingLead":true,"hasDegradedBadge":true,"hasDegradedLead":true,"hasUnreachableBadge":true,"hasUnreachableLead":true,"hasDisabledBadge":true,"hasDisabledLead":true,"hasLoadingBadge":true,"hasLoadingLead":true,"noFalseAuditPostHereClaim":true,"hasNextAudit":true,"hasStarterPrompt":true}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("renderAlertsEmptyStateHtml output checks = %s, want %s", got, want)
	}
}

func TestPagePRLinksAndInlineRendering(t *testing.T) {
	script := pageJS(t,
		"escapeHtml",
		"SKILL_CATALOG",
		"SKILL_BY_NAME",
		"skillInfo",
		"renderInline",
		"extractPRLinks",
		"renderPRLinkPills",
		"renderPRLinksBar",
		"renderSummaryPRLinks",
		"BLOCKED_NO_RESULT_TEXT",
		"BLOCKED_NO_PR_TEXT",
		"PR_INTENT_RE",
		"BLOCKED_STATUS_RE",
		"blockedWithoutResultNote",
		"renderPRBanner",
	) + `
const skillUsage = new Set();
const codeWithLink = renderInline("Use ` + "`[PR #2](https://github.com/acme/infra/pull/2)`" + ` here");
const linkWithCode = renderInline("[` + "`PR #2`" + `](https://github.com/acme/infra/pull/2)");
const angleUrl = renderInline("See <https://github.com/acme/infra/pull/42>");
const boldUrl = renderInline("Review **https://github.com/acme/infra/pull/42** now.");
const ampUrl = renderInline("Query https://example.com/?a=1&b=2&");
const xssLink = renderInline("[bad](javascript:alert(1))");
const refs = extractPRLinks("Opened **https://github.com/acme/infra/pull/42** and https://gitlab.example.com/acme/sub/repo/-/merge_requests/7.");
const banner = renderPRBanner("Opened https://gitea.example.com/platform-ops/fleet-gitops/pulls/5");
const bar = renderPRLinksBar("Opened https://gitea.example.com/platform-ops/fleet-gitops/pulls/5");
const summaryPills = renderSummaryPRLinks([{kind:"PR",number:"5",url:"https://gitea.example.com/platform-ops/fleet-gitops/pulls/5",repo_name:"platform-ops/fleet-gitops",repo_url:"https://gitea.example.com/platform-ops/fleet-gitops"}]);
const blockedPR = blockedWithoutResultNote("blocked", "Open PR for fix");
const blockedOther = blockedWithoutResultNote("blocked", "Investigate pod");
const doneNote = blockedWithoutResultNote("completed", "Open PR for fix");
console.log(JSON.stringify({
  codeKeepsLiteralLink: codeWithLink.includes("<code>[PR #2](https://github.com/acme/infra/pull/2)</code>") && !codeWithLink.includes("\u0000"),
  linkKeepsInlineCode: linkWithCode.includes("<a class=\"msg-link\" href=\"https://github.com/acme/infra/pull/2\"") && linkWithCode.includes("<code>PR #2</code>"),
  angleUrlLinkified: angleUrl.includes("&lt;<a class=\"msg-link\" href=\"https://github.com/acme/infra/pull/42\"") && angleUrl.includes("&gt;"),
  boldUrlLinkified: boldUrl.includes("<strong><a class=\"msg-link\" href=\"https://github.com/acme/infra/pull/42\""),
  ampUrlIntact: ampUrl.includes("href=\"https://example.com/?a=1&amp;b=2&amp;\""),
  xssBlocked: !xssLink.includes("<a ") && !xssLink.includes("href="),
  extractedTwoRefs: refs.length === 2 && refs[0].number === "42" && refs[1].kind === "MR" && refs[1].number === "7",
  bannerHasReviewButton: banner.includes("pr-banner-link") && banner.includes("#5 in platform-ops/fleet-gitops") && banner.includes("Open to review and merge"),
  barHasRepoPill: bar.includes("pr-links-bar") && bar.includes("Repo: platform-ops/fleet-gitops"),
  summaryHasPostPills: summaryPills.includes("post-pr-links") && summaryPills.includes("PR #5") && summaryPills.includes("Repo: platform-ops/fleet-gitops"),
  blockedPRNote: blockedPR.includes(BLOCKED_NO_PR_TEXT) && blockedPR.includes(BLOCKED_NO_RESULT_TEXT),
  blockedOtherNote: !blockedOther.includes(BLOCKED_NO_PR_TEXT) && blockedOther.includes(BLOCKED_NO_RESULT_TEXT),
  doneNoNote: doneNote === "",
}));
`
	want := `{"codeKeepsLiteralLink":true,"linkKeepsInlineCode":true,"angleUrlLinkified":true,"boldUrlLinkified":true,"ampUrlIntact":true,"xssBlocked":true,"extractedTwoRefs":true,"bannerHasReviewButton":true,"barHasRepoPill":true,"summaryHasPostPills":true,"blockedPRNote":true,"blockedOtherNote":true,"doneNoNote":true}`
	if got := runPageJS(t, script); got != want {
		t.Errorf("PR links & inline rendering checks = %s, want %s", got, want)
	}
}

func TestPageAgentDefinitionsMergesProfilesAndSeenSpecialists(t *testing.T) {
	srv := newServer(config{ProjectID: "proj-b", Location: "us-central1", ClusterName: "prod-a"})
	shortenedProdA := srv.shortenAssignee("cluster-prod-a", "")
	shortenedProdC := srv.shortenAssignee("cluster-proj-b-prod-c-us-central1", "")
	shortenedProdD := srv.shortenAssignee("cluster-proj-payments-prod-d-us-central1", "Investigate OOMKilled pods")
	shortenedProdE := srv.shortenAssignee("cluster-proj-b-prod-e-europe-west1", "Check node readiness")
	shortenedDup := srv.shortenAssignee("cluster-proj-a-dup-us-central1", "Triage ns/Pod/p on dup")

	script := `const makeInput = id => {
  const listeners = {};
  return {
    id, value: "", selectionStart: 0,
    setSelectionRange(s) { this.selectionStart = s; },
    focus() {},
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    fire(ev, e = {}) { (listeners[ev] || []).forEach(fn => fn(e)); },
  };
};
const promptInput = makeInput("prompt-input");
const centreAc = { hidden: true, innerHTML: "", addEventListener() {}, querySelector() { return null; } };
const elems = {
  "prompt-input": promptInput,
  "centre-ac": centreAc,
  "roster-default": { innerHTML: "" },
  "roster-specialists": { innerHTML: "" },
  "side-title": { innerText: "" },
  "side-sub": { innerText: "" },
};
const $ = id => elems[id] || null;
const inflight = {};
const CHANNEL_NAMES = ["alerts", "scheduled"];
const CHANNELS = { alerts: { title: "# alerts", sub: "incidents" }, scheduled: { title: "# scheduled", sub: "checks" } };
const channelPosts = { alerts: [], scheduled: [] };
const threads = [], artifactStore = {}, skillUsage = new Map(), PALETTE_STREAM_COMMANDS = new Set();
let lastInsights = { cluster: { name: "prod-a" }, repositories: [] };
let paneToken = 0;
const pane = { mode: "closed", id: "" };
const openSide = mode => { pane.mode = mode; };
const renderFeed = () => {};
const renderScopeSection = () => {};
const formatStatusWithTimer = () => "Working";
const activeId = "t1", view = "thread", sessionSkills = {};
const findThread = () => ({ id: "t1" });
const isLocalSlashCommand = () => false;
const updateComposer = () => {};
const syncComposerButton = () => {};
const newChat = () => {}, selectChannel = () => {}, selectThread = () => {}, openPost = () => {};
const openSkillModal = () => {}, openAbout = () => {}, openArtifactModal = () => {}, handleSlashCommand = () => {};
const postSubject = () => "", relativeTime = () => "now";
const SLASH_COMMANDS = [], SKILL_CATALOG = [], SKILL_CATEGORIES = {};
let envPayload = { agent_profiles: [] };
let fetchCalls = 0;
const fetch = async url => {
  if (url === "/api/environment") fetchCalls++;
  return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(envPayload) };
};
` + pageJS(t,
		"ENVIRONMENT_POLL_MS",
		"seenSpecialists",
		"lastEnvironment",
		"escapeHtml",
		"readBody",
		"insideCodeFence",
		"recordSpecialistFromCard",
		"fetchEnvironment",
		"consoleDoor",
		"gatewayDoor",
		"getAgentDefinitions",
		"renderRoster",
		"openRoster",
		"wireAutocomplete",
		"buildPaletteItems",
	) + `
(async () => {
  // 1. Null and empty agent_profiles fallback cleanly to the four built-in entries.
  const emptyHandles = getAgentDefinitions().map(a => a.handle);
  lastEnvironment = { agent_profiles: [] };
  const zeroHandles = getAgentDefinitions().map(a => a.handle);

  // 2. Deployed AgentProfiles merge without duplicating hardcoded handles, and
  // seenSpecialists enriches task status (including cluster-* cards shortened
  // by activity.go:shortenAssignee) while keeping AgentProfile descriptions.
  envPayload = {
    agent_profiles: [
      { name: "auditor", description: "Pinned prod-c security auditor", cluster: "prod-c", ready: true },
      { name: "auditor-install", description: "Pinned prod-a security auditor", cluster: "prod-a", ready: true },
      { name: "platform", description: "duplicate hardcoded default", ready: true },
      { name: "cluster-prod-a", description: "duplicate install cluster", ready: true },
      { name: "event-watcher", description: "duplicate watcher", ready: true },
      { name: "scheduler", description: "duplicate scheduler", ready: true },
      { name: "cluster", description: "Generic cluster diagnostics", ready: true },
      { name: "cluster-prod-b", description: "Pinned cluster diagnostics", cluster: "prod-b", ready: false },
      { name: "cluster-proj-a-dup-us-central1", description: "Pinned dup specialist A", cluster: "dup", ready: true },
      { name: "cluster-proj-b-dup-us-central1", description: "Pinned dup specialist B", cluster: "dup", ready: true },
      { name: "cluster-proj-b-prod-c-us-central1", description: "Pinned prod-c specialist", cluster: "prod-c", ready: true },
      { name: "cluster-proj-b-prod-e-europe-west1", description: "Pinned prod-e specialist", cluster: "prod-e", ready: true },
      { name: "cluster-proj-payments-prod-d-us-central1", description: "Cross-project prod-d specialist", cluster: "prod-d", ready: true },
      { name: "security-auditor", description: "Audits RBAC and NetworkPolicies", ready: true },
      { name: "security-auditor", description: "duplicate profile entry", ready: true },
      { name: "tse", description: "GKE Support diagnostics", ready: true },
    ],
  };
  recordSpecialistFromCard({ assignee: ` + strconv.Quote(shortenedProdA) + `, task_id: "task-a", status: "completed" });
  recordSpecialistFromCard({ assignee: ` + strconv.Quote(shortenedProdC) + `, task_id: "task-c", status: "in_progress" });
  recordSpecialistFromCard({ assignee: ` + strconv.Quote(shortenedProdD) + `, task_id: "task-d", status: "in_progress" });
  recordSpecialistFromCard({ assignee: ` + strconv.Quote(shortenedProdE) + `, task_id: "task-e", status: "completed" });
  recordSpecialistFromCard({ assignee: ` + strconv.Quote(shortenedDup) + `, task_id: "task-dup", status: "in_progress" });
  recordSpecialistFromCard({ assignee: "security-auditor", task_id: "task-7", status: "in_progress" });
  recordSpecialistFromCard({ assignee: "db-triage", task_id: "task-9", status: "completed" });

  // openRoster calls fetchEnvironment() and refreshes the open roster when it resolves.
  openRoster();
  await new Promise(resolve => setImmediate(resolve));

  const defs = getAgentDefinitions();
  const byHandle = Object.fromEntries(defs.map(a => [a.handle, a]));

  wireAutocomplete(promptInput, "centre-ac", () => {});
  promptInput.value = "@sec";
  promptInput.selectionStart = 4;
  promptInput.fire("input");
  const acSecHtml = centreAc.innerHTML;

  promptInput.value = "@prod-b";
  promptInput.selectionStart = 7;
  promptInput.fire("input");
  const acPinnedHtml = centreAc.innerHTML;

  promptInput.value = "@tse";
  promptInput.selectionStart = 4;
  promptInput.fire("input");
  const acTseHtml = centreAc.innerHTML;

  const paletteAgents = Object.fromEntries(
    buildPaletteItems("").filter(it => it.group === "Agents").map(it => [it.label, it.sub]),
  );
  const paletteProdBQuery = buildPaletteItems("prod-b").map(it => it.label);
  const initialRosterHtml = elems["roster-specialists"].innerHTML;

  // 3. Degraded /api/environment refreshes (timeout or transient 429/5xx) preserve
  // previously discovered AgentProfile entries while still recording unavailable,
  // whereas a healthy empty refresh clears removed profiles.
  envPayload = {
    agent_profiles: [],
    unavailable: { agent_profiles: "agentprofiles: context deadline exceeded" },
  };
  await fetchEnvironment();
  envPayload = {
    agent_profiles: [],
    unavailable: { agent_profiles: "agentprofiles: HTTP 503" },
  };
  await fetchEnvironment();
  const degradedHandles = getAgentDefinitions().map(a => a.handle);
  const degradedUnavailable =
    lastEnvironment && lastEnvironment.unavailable
      ? lastEnvironment.unavailable.agent_profiles
      : "";
  const degradedRosterHasTse = elems["roster-specialists"].innerHTML.includes("@tse");
  promptInput.value = "@tse";
  promptInput.selectionStart = 4;
  promptInput.fire("input");
  const degradedAcHasTse = centreAc.innerHTML.includes("@tse");
  const degradedPaletteHasTse = buildPaletteItems("tse").some(it => it.label.includes("@tse"));

  envPayload = { agent_profiles: [] };
  await fetchEnvironment();
  const clearedProfileHandles = getAgentDefinitions().filter(a => a.fromProfile).map(a => a.handle);
  const clearedRosterHasTse = elems["roster-specialists"].innerHTML.includes("@tse");

  console.log(JSON.stringify({
    pollMs: ENVIRONMENT_POLL_MS,
    emptyHandles,
    zeroHandles,
    handles: defs.map(a => a.handle),
    fetchCalls,
    auditorBusy: byHandle["@auditor"].busy,
    auditorSeen: byHandle["@auditor"].seenInKanban,
    auditorStatus: byHandle["@auditor"].statusText,
    auditorInstallBusy: byHandle["@auditor-install"].busy,
    auditorInstallSeen: byHandle["@auditor-install"].seenInKanban,
    secRole: byHandle["@security-auditor"].role,
    secBusy: byHandle["@security-auditor"].busy,
    secStatus: byHandle["@security-auditor"].statusText,
    prodCRole: byHandle["@cluster-proj-b-prod-c-us-central1"].role,
    prodCBusy: byHandle["@cluster-proj-b-prod-c-us-central1"].busy,
    prodCStatus: byHandle["@cluster-proj-b-prod-c-us-central1"].statusText,
    prodDRole: byHandle["@cluster-proj-payments-prod-d-us-central1"].role,
    prodDBusy: byHandle["@cluster-proj-payments-prod-d-us-central1"].busy,
    prodDStatus: byHandle["@cluster-proj-payments-prod-d-us-central1"].statusText,
    prodEStatus: byHandle["@cluster-proj-b-prod-e-europe-west1"].statusText,
    dupASeen: byHandle["@cluster-proj-a-dup-us-central1"].seenInKanban,
    dupBSeen: byHandle["@cluster-proj-b-dup-us-central1"].seenInKanban,
    pinnedName: byHandle["@cluster-prod-b"].name,
    pinnedReady: byHandle["@cluster-prod-b"].ready,
    pinnedStatus: byHandle["@cluster-prod-b"].statusText,
    tseStatus: byHandle["@tse"].statusText,
    dbRole: byHandle["@db-triage"].role,
    rosterHasTsePublished: initialRosterHtml.includes("@tse") && initialRosterHtml.includes("Card published"),
    rosterShowsWorkingForSec: initialRosterHtml.includes("Working") && initialRosterHtml.includes("badge-amber"),
    rosterShowsPendingForUnpublished: initialRosterHtml.includes("Card pending") && initialRosterHtml.includes("badge-grey"),
    acSecMatches: acSecHtml.includes("@security-auditor") && acSecHtml.includes("Audits RBAC and NetworkPolicies") && acSecHtml.includes("working"),
    acPinnedMatches: acPinnedHtml.includes("@cluster-prod-b") && acPinnedHtml.includes("pending"),
    acTsePublished: acTseHtml.includes("@tse") && acTseHtml.includes("published"),
    paletteAgents,
    paletteProdBQuery,
    degradedHandles,
    degradedUnavailable,
    degradedRosterHasTse,
    degradedAcHasTse,
    degradedPaletteHasTse,
    clearedProfileHandles,
    clearedRosterHasTse,
  }));
})();`
	var got struct {
		PollMs                           int               `json:"pollMs"`
		EmptyHandles                     []string          `json:"emptyHandles"`
		ZeroHandles                      []string          `json:"zeroHandles"`
		Handles                          []string          `json:"handles"`
		FetchCalls                       int               `json:"fetchCalls"`
		AuditorBusy                      bool              `json:"auditorBusy"`
		AuditorSeen                      bool              `json:"auditorSeen"`
		AuditorStatus                    string            `json:"auditorStatus"`
		AuditorInstallBusy               bool              `json:"auditorInstallBusy"`
		AuditorInstallSeen               bool              `json:"auditorInstallSeen"`
		SecRole                          string            `json:"secRole"`
		SecBusy                          bool              `json:"secBusy"`
		SecStatus                        string            `json:"secStatus"`
		ProdCRole                        string            `json:"prodCRole"`
		ProdCBusy                        bool              `json:"prodCBusy"`
		ProdCStatus                      string            `json:"prodCStatus"`
		ProdDRole                        string            `json:"prodDRole"`
		ProdDBusy                        bool              `json:"prodDBusy"`
		ProdDStatus                      string            `json:"prodDStatus"`
		ProdEStatus                      string            `json:"prodEStatus"`
		DupASeen                         bool              `json:"dupASeen"`
		DupBSeen                         bool              `json:"dupBSeen"`
		PinnedName                       string            `json:"pinnedName"`
		PinnedReady                      bool              `json:"pinnedReady"`
		PinnedStatus                     string            `json:"pinnedStatus"`
		TseStatus                        string            `json:"tseStatus"`
		DbRole                           string            `json:"dbRole"`
		RosterHasTsePublished            bool              `json:"rosterHasTsePublished"`
		RosterShowsWorkingForSec         bool              `json:"rosterShowsWorkingForSec"`
		RosterShowsPendingForUnpublished bool              `json:"rosterShowsPendingForUnpublished"`
		AcSecMatches                     bool              `json:"acSecMatches"`
		AcPinnedMatches                  bool              `json:"acPinnedMatches"`
		AcTsePublished                   bool              `json:"acTsePublished"`
		PaletteAgents                    map[string]string `json:"paletteAgents"`
		PaletteProdBQuery                []string          `json:"paletteProdBQuery"`
		DegradedHandles                  []string          `json:"degradedHandles"`
		DegradedUnavailable              string            `json:"degradedUnavailable"`
		DegradedRosterHasTse             bool              `json:"degradedRosterHasTse"`
		DegradedAcHasTse                 bool              `json:"degradedAcHasTse"`
		DegradedPaletteHasTse            bool              `json:"degradedPaletteHasTse"`
		ClearedProfileHandles            []string          `json:"clearedProfileHandles"`
		ClearedRosterHasTse              bool              `json:"clearedRosterHasTse"`
	}
	raw := runPageJS(t, script)
	if err := json.Unmarshal([]byte(raw), &got); err != nil {
		t.Fatalf("decode %q: %v", raw, err)
	}
	wantEmpty := []string{"@platform", "@cluster-prod-a", "@event-watcher", "@scheduler"}
	if !slices.Equal(got.EmptyHandles, wantEmpty) || !slices.Equal(got.ZeroHandles, wantEmpty) {
		t.Errorf("empty fallback handles = %v / %v, want %v", got.EmptyHandles, got.ZeroHandles, wantEmpty)
	}
	wantHandles := []string{
		"@platform", "@cluster-prod-a", "@event-watcher", "@scheduler",
		"@auditor", "@auditor-install", "@cluster", "@cluster-prod-b",
		"@cluster-proj-a-dup-us-central1", "@cluster-proj-b-dup-us-central1",
		"@cluster-proj-b-prod-c-us-central1", "@cluster-proj-b-prod-e-europe-west1",
		"@cluster-proj-payments-prod-d-us-central1",
		"@security-auditor", "@tse", "@db-triage",
	}
	if !slices.Equal(got.Handles, wantHandles) {
		t.Errorf("merged handles = %v, want %v", got.Handles, wantHandles)
	}
	if got.PollMs != 60000 || got.FetchCalls != 4 {
		t.Errorf("pollMs=%d fetchCalls=%d, want 60000 and 4", got.PollMs, got.FetchCalls)
	}
	if !slices.Equal(got.DegradedHandles, wantHandles) ||
		got.DegradedUnavailable != "agentprofiles: HTTP 503" ||
		!got.DegradedRosterHasTse ||
		!got.DegradedAcHasTse ||
		!got.DegradedPaletteHasTse {
		t.Errorf("degraded poll wiped AgentProfiles: handles=%v unavailable=%q roster=%v ac=%v palette=%v",
			got.DegradedHandles, got.DegradedUnavailable, got.DegradedRosterHasTse, got.DegradedAcHasTse, got.DegradedPaletteHasTse)
	}
	if len(got.ClearedProfileHandles) != 0 || got.ClearedRosterHasTse {
		t.Errorf("healthy empty poll kept stale AgentProfiles: profiles=%v rosterHasTse=%v", got.ClearedProfileHandles, got.ClearedRosterHasTse)
	}
	if got.AuditorBusy || got.AuditorSeen || got.AuditorStatus != "AgentProfile · pinned to prod-c · card published · routed via Planning Agent" {
		t.Errorf("non-cluster-* auditor misattributed from Cluster agent · prod-c: busy=%v seen=%v status=%q", got.AuditorBusy, got.AuditorSeen, got.AuditorStatus)
	}
	if got.AuditorInstallBusy || got.AuditorInstallSeen {
		t.Errorf("non-cluster-* auditor-install misattributed from Cluster agent · prod-a: busy=%v seen=%v", got.AuditorInstallBusy, got.AuditorInstallSeen)
	}
	if got.SecRole != "Audits RBAC and NetworkPolicies" || !got.SecBusy || got.SecStatus != "Last task task-7 (in_progress)" {
		t.Errorf("security-auditor merged = role=%q busy=%v status=%q", got.SecRole, got.SecBusy, got.SecStatus)
	}
	if got.ProdCRole != "Pinned prod-c specialist" || !got.ProdCBusy || got.ProdCStatus != "Last task task-c (in_progress)" {
		t.Errorf("shortenAssignee cluster-* merged = role=%q busy=%v status=%q", got.ProdCRole, got.ProdCBusy, got.ProdCStatus)
	}
	if got.ProdDRole != "Cross-project prod-d specialist" || !got.ProdDBusy || got.ProdDStatus != "Last task task-d (in_progress)" {
		t.Errorf("cross-project cluster-* merged = role=%q busy=%v status=%q", got.ProdDRole, got.ProdDBusy, got.ProdDStatus)
	}
	if got.ProdEStatus != "Last task task-e (completed)" {
		t.Errorf("cross-region same-project cluster-* status = %q", got.ProdEStatus)
	}
	if got.DupASeen || got.DupBSeen {
		t.Errorf("ambiguous duplicate-named cluster-* profiles falsely matched: dupA=%v dupB=%v", got.DupASeen, got.DupBSeen)
	}
	if got.PinnedName != "cluster-prod-b (prod-b)" || got.PinnedReady || got.PinnedStatus != "AgentProfile · pinned to prod-b · card pending · routed via Planning Agent" {
		t.Errorf("pinned profile = name=%q ready=%v status=%q", got.PinnedName, got.PinnedReady, got.PinnedStatus)
	}
	if got.TseStatus != "AgentProfile · card published · routed via Planning Agent" {
		t.Errorf("unworked published profile status = %q", got.TseStatus)
	}
	if got.DbRole != "Kanban specialist (1 report)" {
		t.Errorf("db-triage role = %q", got.DbRole)
	}
	if !got.RosterHasTsePublished || !got.RosterShowsWorkingForSec || !got.RosterShowsPendingForUnpublished || !got.AcSecMatches || !got.AcPinnedMatches || !got.AcTsePublished {
		t.Errorf("roster/autocomplete flags = %+v", got)
	}
	if got.PaletteAgents["@security-auditor — security-auditor"] != "Working" ||
		got.PaletteAgents["@auditor — auditor (prod-c)"] != "Card published · Message agent" ||
		got.PaletteAgents["@cluster-proj-payments-prod-d-us-central1 — cluster-proj-payments-prod-d-us-central1 (prod-d)"] != "Working" ||
		got.PaletteAgents["@cluster-prod-b — cluster-prod-b (prod-b)"] != "Card pending · Message agent" ||
		got.PaletteAgents["@tse — tse"] != "Card published · Message agent" ||
		!slices.Equal(got.PaletteProdBQuery, []string{"@cluster-prod-b — cluster-prod-b (prod-b)"}) {
		t.Errorf("palette agents = %v query=%v", got.PaletteAgents, got.PaletteProdBQuery)
	}
	if !strings.Contains(pageSource(t), "setInterval(fetchEnvironment, ENVIRONMENT_POLL_MS);") {
		t.Errorf("index.html does not schedule periodic fetchEnvironment polling")
	}
}

func TestPageFeedbackContextOmitsAgentProfiles(t *testing.T) {
	script := `const CHANNEL_NAMES = ["alerts", "scheduled"];
const channelPosts = { alerts: [], scheduled: [] };
const sessionSkills = {}, bgWork = {};
const view = "thread", activeId = "t1", pane = { mode: "closed", id: "" };
const lastInsights = { model: { name: "gemini-4-argon", provider: "gemini" }, cluster: { name: "acme-secret-cluster", location: "us-central1" } };
const lastRelease = null;
const releaseText = () => "0.60.0";
const fmtDate = s => s || "unknown";
const browserFamily = () => "Chrome 130 on Linux";
const $ = () => ({ innerText: "Connected" });
const navigator = { userAgent: "" };
` + pageJS(t,
		"seenSpecialists",
		"lastEnvironment",
		"knownClusterAgents",
		"feedbackContextMarkdown",
	) + `
lastEnvironment = {
  versions: { kubernetes: "v1.33.4", platform: "linux/amd64", helm_revision: "2", hermes: "2026.9.14", image_tag: "0.60.0", chart_version: "0.60.0" },
  install: { installed_at: "2026-10-06", last_rollout_at: "2026-10-07", phase: "Ready", generation: 2, helm_release: "acme-internal-rel", argocd_app: "acme-argo-app" },
  counts: { nodes: 4, namespaces: 9, deployments: 12, statefulsets: 1, daemonsets: 5, cronjobs: 2, pods: 38 },
  unavailable: { agent_profiles: "agentprofiles: HTTP 403" },
  agent_profiles: [
    { name: "acme-sec-auditor", description: "Audits acme-corp Vault policies", cluster: "acme-pci-cluster", ready: true },
  ],
};
console.log(feedbackContextMarkdown());`
	md := runPageJS(t, script)
	for _, decoy := range []string{"acme-sec-auditor", "acme-corp", "Vault", "acme-pci-cluster", "acme-secret-cluster", "acme-internal-rel", "acme-argo-app"} {
		if strings.Contains(md, decoy) {
			t.Errorf("feedbackContextMarkdown leaked %q:\n%s", decoy, md)
		}
	}
	for _, want := range []string{
		"Nodes: 4 · Namespaces: 9",
		"- Not readable by the console: agent_profiles",
	} {
		if !strings.Contains(md, want) {
			t.Errorf("feedbackContextMarkdown missing %q:\n%s", want, md)
		}
	}
}

// TestPageReadErrorTextIgnoresPrototypeNames: a non-2xx body whose error names
// an Object.prototype property (from a proxy in front of the console) shows
// the body's own text, never an inherited function.
func TestPageReadErrorTextIgnoresPrototypeNames(t *testing.T) {
	table := pageSnippet(t, "const DOOR_READ_ERRORS = {", "};")
	fn := pageSnippet(t, "function readErrorText(", "\n      }")
	script := "const gatewayDoor = () => true;\n" + table + "\n" + fn + `
const out = [
  readErrorText(502, {error: "constructor"}),
  readErrorText(502, {error: "toString", detail: "proxy said no"}),
  readErrorText(503, {error: "bus_not_connected"}),
];
console.log(JSON.stringify(out.map((v) => typeof v + ":" + v)));
`
	got := runPageJS(t, script)
	want := `["string:constructor","string:proxy said no","string:The console isn't connected to the A2A gateway right now; try again in a moment."]`
	if got != want {
		t.Fatalf("readErrorText = %s, want %s", got, want)
	}
}
