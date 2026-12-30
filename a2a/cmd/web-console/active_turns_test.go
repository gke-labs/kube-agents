package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/nats-io/nats.go"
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

func TestActiveTurnForSessionSetsStatus(t *testing.T) {
	script := `const inflight = {};
let serverActiveTurns = {
  s1: {
    session_id: "s1",
    status: "Running kubectl_get: pods",
    prompt: "check pods",
    started_at: 100,
    updated_at: 105,
  },
  s2: {
    session_id: "s2",
    prompt: "empty status",
    started_at: 100,
    updated_at: 100,
  },
  s3: {
    session_id: "s3",
    status: "Server step",
    prompt: "server prompt",
    started_at: 100,
    updated_at: 101,
  },
};
inflight.s3 = { text: "local prompt", status: "Local step", startedAt: 102, lastEventAt: 108 };
const gatewayDoor = () => false;
const nowSeconds = () => 112;
` + pageJS(t, "activeTurnForSession", "formatStatusWithTimer") + `
const t1 = activeTurnForSession("s1");
const t2 = activeTurnForSession("s2");
const t3 = activeTurnForSession("s3");
console.log(JSON.stringify({
  s1: { text: t1.text, status: t1.status, prompt: t1.prompt, fromServer: t1.fromServer, label: formatStatusWithTimer(t1, 112) },
  s2: { status: t2.status, label: formatStatusWithTimer(t2, 112) },
  s3: { status: t3.status, label: formatStatusWithTimer(t3, 112) },
}));`
	want := `{"s1":{"text":"check pods","status":"Running kubectl_get: pods","prompt":"check pods","fromServer":true,"label":"Running kubectl_get: pods · 12 s"},` +
		`"s2":{"status":"Working on it…","label":"Working on it… · 12 s"},` +
		`"s3":{"status":"Local step","label":"Local step · 10 s"}}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("activeTurnForSession:\n got %s\nwant %s", got, want)
	}
}

func TestJumpToRunningSessionPassesPostID(t *testing.T) {
	script := `const CHANNEL_NAMES = ["alerts", "scheduled"];
const calls = [];
const channelPosts = {
  alerts: [{ id: "k8s-evt-1", title: "Pod crash" }],
  scheduled: [],
};
const findThread = (id) => (id === "web-1" ? { id: "web-1" } : null);
const selectThread = (id) => calls.push(["thread", typeof id, id]);
const selectChannel = (ch) => calls.push(["channel", ch]);
const openPost = (id) => calls.push(["post", typeof id, id]);
const openRoster = () => calls.push(["roster"]);
` + pageJS(t, "jumpToRunningSession") + `
jumpToRunningSession("k8s-evt-1");
jumpToRunningSession("web-1");
jumpToRunningSession("missing");
console.log(JSON.stringify(calls));`
	want := `[["channel","alerts"],["post","string","k8s-evt-1"],["thread","string","web-1"],["roster"]]`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("jumpToRunningSession:\n got %s\nwant %s", got, want)
	}
}

func TestActiveTurnsPillSingleClickListener(t *testing.T) {
	snippet := pageSnippet(t, `window.addEventListener("storage", (e) => {`, `loadPinned();
      applyDensity`)
	// Drop the trailing boot lines after the pill registration.
	cut := strings.LastIndex(snippet, "\n      loadPinned();")
	if cut < 0 {
		t.Fatalf("storage/pill snippet missing trailing loadPinned(): %s", snippet)
	}
	snippet = snippet[:cut]
	script := `const winListeners = {};
const pillListeners = [];
const window = { addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); } };
const pill = {
  dataset: { sessionId: "k8s-evt-1" },
  addEventListener: (ev, fn) => { if (ev === "click") pillListeners.push(fn); },
};
const $ = (id) => (id === "active-turns-pill" ? pill : null);
const THREADS_KEY = "t", SEEN_KEY = "s", PINNED_KEY = "p", DISMISSED_KEY = "d";
const mergeStoredThreads = () => {};
const loadSeen = () => {};
const recountChannels = () => {};
const renderRail = () => {};
const loadPinned = () => {};
const loadDismissed = () => {};
const jumpCalls = [];
const jumpToRunningSession = (sid) => jumpCalls.push(sid);
` + snippet + `
for (let i = 0; i < 3; i++) {
  winListeners.storage.forEach((fn) => fn({ key: PINNED_KEY }));
}
pillListeners.forEach((fn) => fn());
console.log(JSON.stringify({ listeners: pillListeners.length, jumpCalls }));`
	want := `{"listeners":1,"jumpCalls":["k8s-evt-1"]}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("active-turns-pill click listeners:\n got %s\nwant %s", got, want)
	}
}

func TestSendFromSideRespectsServerActiveTurns(t *testing.T) {
	script := `const inflight = {};
let serverActiveTurns = {
  "k8s-evt-1": { session_id: "k8s-evt-1", status: "Running kubectl_get" },
};
let pane = { mode: "post", id: "k8s-evt-1" };
const input = { value: "follow up" };
const sideBody = { rows: [] };
const $ = (id) => (id === "side-input" ? input : id === "side-body" ? sideBody : null);
const calls = [];
const isLocalSlashCommand = (text) => text === "/help";
const handleSlashCommand = (text, where) => { calls.push(["slash", text, where]); return text === "/help"; };
const updateSideComposer = () => calls.push(["updateSideComposer"]);
const startInflight = (id, text) => { calls.push(["startInflight", id, text]); return { startedAt: 1, steps: [] }; };
const appendTo = (body, role, text) => { calls.push(["append", role, text]); return { dataset: {} }; };
const showPending = () => calls.push(["showPending"]);
const removePending = () => calls.push(["removePending"]);
const runTurn = async (id, text) => { calls.push(["runTurn", id, text]); return { reply: "ok" }; };
const refreshPane = async () => true;
const pollChannels = () => {};
const pending = {};
const lastTurnMeta = {};
const nowSeconds = () => 2;
` + pageJS(t, "sendFromSide") + `
(async () => {
  await sendFromSide();
  const afterBlocked = { value: input.value, calls: calls.slice() };
  input.value = "/help";
  await sendFromSide();
  const afterSlash = { value: input.value, calls: calls.slice() };
  serverActiveTurns = {};
  input.value = "now idle";
  await sendFromSide();
  console.log(JSON.stringify({ afterBlocked, afterSlash, afterIdleCalls: calls.slice(afterSlash.calls.length) }));
})();`
	want := `{"afterBlocked":{"value":"follow up","calls":[]},` +
		`"afterSlash":{"value":"","calls":[["updateSideComposer"],["slash","/help","side"]]},` +
		`"afterIdleCalls":[["slash","now idle","side"],["startInflight","k8s-evt-1","now idle"],["append","user","now idle"],["showPending"],["updateSideComposer"],["runTurn","k8s-evt-1","now idle"],["updateSideComposer"]]}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("sendFromSide:\n got %s\nwant %s", got, want)
	}
}

func TestTickInflightHidesPillAfterLastLocalTurnFinishes(t *testing.T) {
	script := `const inflight = {
  s1: { text: "check pods", status: "Running kubectl_get", startedAt: 100, lastEventAt: 101 },
};
let serverActiveTurns = {};
let activeId = "";
const pane = { mode: "", id: "" };
const pill = { hidden: true, dataset: { sessionId: "" } };
const pillText = { innerText: "" };
const banner = { hidden: true, innerHTML: "" };
const sideBanner = { hidden: true, innerHTML: "" };
const elems = {
  "active-turns-pill": pill,
  "active-turns-text": pillText,
  "active-turn-banner": banner,
  "side-active-turn-banner": sideBanner,
};
const $ = (id) => elems[id] || null;
const statusChanged = () => {};
const gatewayDoor = () => false;
const nowSeconds = () => 110;
const escapeHtml = (s) => String(s);
` + pageJS(t, "activeTurnForSession", "allRunningTurnEntries", "renderActiveTurnsUI", "renderSessionTurnBanner", "formatStatusWithTimer", "tickInflight") + `
tickInflight();
const whileActive = { hidden: pill.hidden, sid: pill.dataset.sessionId, text: pillText.innerText };
delete inflight.s1;
tickInflight();
const afterDone = { hidden: pill.hidden, sid: pill.dataset.sessionId };
console.log(JSON.stringify({ whileActive, afterDone }));`
	want := `{"whileActive":{"hidden":false,"sid":"s1","text":"1 turn running · Running kubectl_get · 10 s"},"afterDone":{"hidden":true,"sid":""}}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("tickInflight:\n got %s\nwant %s", got, want)
	}
}

func gatewayAuthGet(token string) *http.Request {
	req := gatewayGet(listedHostName, podPeer)
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	return req
}

func gatewayAuthPost(path, token, body string) *http.Request {
	req := httptest.NewRequest(http.MethodPost, "http://"+listedHostName+path, strings.NewReader(body))
	req.RemoteAddr = podPeer
	req.Header.Set(headerForwardedProto, "https")
	req.Header.Set("Origin", "https://"+listedHostName)
	req.Header.Set("Content-Type", contentTypeJSON)
	req.Header.Set(consoleHeader, consoleHeaderValue)
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	return req
}

func TestActiveTurnsScopedToOwnerOnConsoleDoor(t *testing.T) {
	keys := newIdentityKeys(t)
	aliceTok := keys.rs256(t, testRSAKid, with(validClaims(), "sub", "alice"))
	bobTok := keys.rs256(t, testRSAKid, with(validClaims(), "sub", "bob"))
	emptySubTok := keys.rs256(t, testRSAKid, with(validClaims(), "sub", ""))

	_, s := setupServer(t)
	s.cfg.GatewayHosts = map[string]bool{listedHostName: true}
	s.identity = writtenInVerifier(t, keys, nil)
	s.door = &consoleDoor{}
	h := s.routes()

	const sidA = "web-console-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const sidNoSub = "web-console-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	const secretPrompt = "rotate prod secret for billing"
	const secretStatus = "Running kubectl_get: secret billing-key"

	s.claimWithOwner(sidA, secretPrompt, "alice")
	s.updateTurnStatus(sidA, secretStatus)
	s.claimWithOwner(sidNoSub, "no-sub prompt", "")
	s.updateTurnStatus(sidNoSub, "no-sub status")

	// (a) User B calling GET /api/status does not see User A's active turn.
	rec := serve(h, gatewayAuthGet(bobTok))
	if rec.Code != http.StatusOK {
		t.Fatalf("bob status = %d: %s", rec.Code, rec.Body.String())
	}
	var st statusResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode bob status: %v", err)
	}
	if len(st.ActiveTurns) != 0 {
		t.Fatalf("bob saw active_turns = %+v, want empty", st.ActiveTurns)
	}
	if strings.Contains(rec.Body.String(), secretPrompt) || strings.Contains(rec.Body.String(), secretStatus) {
		t.Fatalf("bob status leaked alice turn: %s", rec.Body.String())
	}

	// (b) Unauthenticated callers on s.door != nil (loopback bypass without verified
	// subject, token with empty sub, and s.door != nil with s.identity == nil) see
	// empty active_turns and generic 409 without status.
	loopbackReq := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	loopbackReq.RemoteAddr = "127.0.0.1:41000"
	rec = serve(h, loopbackReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("loopback status = %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "active_turns") {
		t.Fatalf("loopback unauth caller saw active_turns: %s", rec.Body.String())
	}

	rec = serve(h, gatewayAuthGet(emptySubTok))
	if rec.Code != http.StatusOK {
		t.Fatalf("empty-sub status = %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "active_turns") {
		t.Fatalf("empty-sub caller saw active_turns: %s", rec.Body.String())
	}

	rec = serve(h, gatewayAuthPost("/api/chat", emptySubTok, `{"session_id":"`+sidNoSub+`","message":"again"}`))
	if rec.Code != http.StatusConflict {
		t.Fatalf("empty-sub 409 status = %d, want 409: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "no-sub status") {
		t.Fatalf("empty-sub 409 leaked status: %s", rec.Body.String())
	}

	// Also verify s.door != nil with s.identity == nil fails closed.
	_, sNoID := setupServer(t)
	sNoID.door = &consoleDoor{}
	sNoID.claimWithOwner(sidA, secretPrompt, "")
	sNoID.updateTurnStatus(sidA, secretStatus)
	rec = httptest.NewRecorder()
	sNoID.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), "active_turns") {
		t.Fatalf("s.door!=nil, s.identity==nil status = %d %s, want 200 with no active_turns", rec.Code, rec.Body.String())
	}
	rec = httptest.NewRecorder()
	sNoID.handleChat(rec, httptest.NewRequest(http.MethodPost, "/api/chat", strings.NewReader(`{"session_id":"`+sidA+`","message":"hi"}`)))
	if rec.Code != http.StatusConflict || strings.Contains(rec.Body.String(), secretStatus) {
		t.Fatalf("s.door!=nil, s.identity==nil 409 = %d %s, want 409 without status", rec.Code, rec.Body.String())
	}

	// (c) User B POSTing to User A's running session gets 409 without existing.Status.
	rec = serve(h, gatewayAuthPost("/api/chat", bobTok, `{"session_id":"`+sidA+`","message":"hi"}`))
	if rec.Code != http.StatusConflict {
		t.Fatalf("bob POST status = %d, want 409: %s", rec.Code, rec.Body.String())
	}
	var errResp errorResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode bob 409: %v", err)
	}
	if errResp.Error != "turn_in_progress" {
		t.Fatalf("bob 409 error = %q, want turn_in_progress", errResp.Error)
	}
	if strings.Contains(errResp.Detail, secretStatus) || strings.Contains(errResp.Detail, secretPrompt) {
		t.Fatalf("bob 409 leaked alice turn: %q", errResp.Detail)
	}

	// (d) User A sees their own turn and status (and JSON omits owner), and gets
	// status in 409 when posting again.
	rec = serve(h, gatewayAuthGet(aliceTok))
	if rec.Code != http.StatusOK {
		t.Fatalf("alice status = %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), `"owner"`) {
		t.Fatalf("status JSON exposed owner field: %s", rec.Body.String())
	}
	st = statusResponse{}
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode alice status: %v", err)
	}
	if len(st.ActiveTurns) != 1 || st.ActiveTurns[0].SessionID != sidA || st.ActiveTurns[0].Status != secretStatus || st.ActiveTurns[0].Prompt != secretPrompt {
		t.Fatalf("alice active_turns = %+v, want only %s", st.ActiveTurns, sidA)
	}
	rec = serve(h, gatewayAuthPost("/api/chat", aliceTok, `{"session_id":"`+sidA+`","message":"again"}`))
	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), secretStatus) {
		t.Fatalf("alice 409 = %d %s, want 409 containing status", rec.Code, rec.Body.String())
	}

	// (e) Non-door mode (s.door == nil) continues returning active_turns.
	_, sNoDoor := setupServer(t)
	sNoDoor.claimWithOwner(sidA, secretPrompt, "alice")
	sNoDoor.updateTurnStatus(sidA, secretStatus)
	rec = httptest.NewRecorder()
	sNoDoor.handleStatus(rec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	st = statusResponse{}
	if err := json.Unmarshal(rec.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode non-door status: %v", err)
	}
	if len(st.ActiveTurns) != 1 || st.ActiveTurns[0].SessionID != sidA {
		t.Fatalf("non-door active_turns = %+v, want %s", st.ActiveTurns, sidA)
	}
}

func TestActiveTurnsSnapshotOrderClipAndBlankStatus(t *testing.T) {
	s := newServer(config{})

	// claimWithPrompt clips multi-byte prompts to 100 runes (+ ellipsis).
	longPrompt := strings.Repeat("é", activeTurnPromptRunes+20)
	if _, ok := s.claimWithPrompt("web-console-1", longPrompt); !ok {
		t.Fatal("claim failed")
	}
	gotPrompt := s.inflight["web-console-1"].Prompt
	wantPrompt := strings.Repeat("é", activeTurnPromptRunes) + ellipsis
	if gotPrompt != wantPrompt || !utf8.ValidString(gotPrompt) {
		t.Fatalf("clipped prompt len=%d valid=%v, want %d runes + ellipsis", utf8.RuneCountInString(gotPrompt), utf8.ValidString(gotPrompt), activeTurnPromptRunes)
	}

	// updateTurnStatus ignores empty and whitespace-only strings without bumping UpdatedAt.
	s.updateTurnStatus("web-console-1", "Running kubectl_get: pods")
	s.mu.Lock()
	s.inflight["web-console-1"].UpdatedAt = 1234
	s.mu.Unlock()
	s.updateTurnStatus("web-console-1", "")
	s.updateTurnStatus("web-console-1", "   \t\n  ")
	s.mu.Lock()
	cur := *s.inflight["web-console-1"]
	s.mu.Unlock()
	if cur.Status != "Running kubectl_get: pods" || cur.UpdatedAt != 1234 {
		t.Fatalf("blank updateTurnStatus mutated turn: %+v", cur)
	}

	// activeTurnsSnapshot orders by (StartedAt, SessionID).
	s.claimWithPrompt("web-console-c", "c")
	s.claimWithPrompt("web-console-b", "b")
	s.claimWithPrompt("web-console-a", "a")
	s.mu.Lock()
	s.inflight["web-console-1"].StartedAt = 300
	s.inflight["web-console-c"].StartedAt = 200
	s.inflight["web-console-b"].StartedAt = 200
	s.inflight["web-console-a"].StartedAt = 100
	s.mu.Unlock()

	snap := s.activeTurnsSnapshot("")
	var order []string
	for _, turn := range snap {
		order = append(order, turn.SessionID)
	}
	wantOrder := "web-console-a,web-console-b,web-console-c,web-console-1"
	if strings.Join(order, ",") != wantOrder {
		t.Fatalf("snapshot order = %s, want %s", strings.Join(order, ","), wantOrder)
	}
}

func TestStreamAndDoorUpdateTurnStatusAfterDisconnect(t *testing.T) {
	t.Run("handleChatStream", func(t *testing.T) {
		sendStep := make(chan struct{})
		finish := make(chan struct{})
		hermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch {
			case r.Method == http.MethodGet && r.URL.Path == "/health":
				w.WriteHeader(http.StatusOK)
			case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/messages"):
				w.Header().Set("Content-Type", contentTypeJSON)
				_, _ = w.Write([]byte(`{"data":[]}`))
			case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/chat/stream"):
				w.Header().Set("Content-Type", contentTypeEventStream)
				w.WriteHeader(http.StatusOK)
				flusher := w.(http.Flusher)
				_, _ = w.Write([]byte("event: run.started\ndata: {}\n\n"))
				flusher.Flush()
				<-sendStep
				_, _ = w.Write([]byte("event: tool.started\ndata: {\"tool_name\":\"kubectl_get\",\"preview\":\"pods\"}\n\n"))
				flusher.Flush()
				<-finish
				_, _ = w.Write([]byte("event: assistant.completed\ndata: {\"content\":\"done\"}\n\nevent: done\ndata: {}\n\n"))
				flusher.Flush()
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}))
		defer hermes.Close()

		s := newServer(config{HermesURL: hermes.URL})
		console := httptest.NewServer(s.routes())
		defer console.Close()

		const sid = "web-console-cccccccccccccccccccccccccccccccc"
		ctx, leave := context.WithCancel(context.Background())
		req, _ := http.NewRequestWithContext(ctx, http.MethodPost, console.URL+"/api/chat/stream",
			strings.NewReader(`{"message":"check pods","session_id":"`+sid+`"}`))
		req.Header.Set("Content-Type", contentTypeJSON)
		req.Header.Set(consoleHeader, consoleHeaderValue)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		lines := bufio.NewScanner(resp.Body)
		for lines.Scan() && !strings.Contains(lines.Text(), statusStarted) {
		}
		leave()
		_ = resp.Body.Close()

		close(sendStep)
		waitFor(t, "stream status updated after disconnect", func() bool {
			snap := s.activeTurnsSnapshot("")
			return len(snap) == 1 && snap[0].Status == "Running kubectl_get: pods"
		})
		close(finish)
		waitFor(t, "stream claim released", func() bool {
			return len(s.activeTurnsSnapshot("")) == 0
		})
	})

	t.Run("doorTurnStream", func(t *testing.T) {
		ns := startDoorServer(t)
		nc, err := nats.Connect(ns.ClientURL())
		if err != nil {
			t.Fatal(err)
		}
		defer nc.Close()

		sendStep := make(chan struct{})
		finish := make(chan struct{})
		if _, err := nc.Subscribe("chat.console.*.in", func(m *nats.Msg) {
			var in consoleInFrame
			if json.Unmarshal(m.Data, &in) != nil {
				return
			}
			pub := func(f consoleOutFrame) {
				b, _ := json.Marshal(f)
				_ = nc.Publish(in.ReplySubject, b)
				_ = nc.Flush()
			}
			pub(consoleOutFrame{MessageID: "c-1", Text: "⏳ step one"})
			go func() {
				<-sendStep
				pub(consoleOutFrame{MessageID: "c-2", Text: "⏳ step two"})
				<-finish
				pub(consoleOutFrame{MessageID: "r-1", Kind: "result", TaskID: "t-1", InReplyTo: in.MessageID, Text: "done"})
			}()
		}); err != nil {
			t.Fatal(err)
		}
		_ = nc.Flush()

		keys := newIdentityKeys(t)
		aliceTok := keys.rs256(t, testRSAKid, with(validClaims(), "sub", "alice"))
		_, s := setupServer(t)
		s.cfg.GatewayHosts = map[string]bool{listedHostName: true}
		s.identity = writtenInVerifier(t, keys, nil)
		s.door = testDoor(t, ns.ClientURL())
		h := s.routes()

		// Use a cancelable request context through httptest.ResponseRecorder directly on h.
		const sid = "web-console-dddddddddddddddddddddddddddddddd"
		ctx, leave := context.WithCancel(context.Background())
		req := gatewayAuthPost("/api/chat/stream", aliceTok, `{"message":"check","session_id":"`+sid+`"}`).WithContext(ctx)
		done := make(chan struct{})
		go func() {
			defer close(done)
			h.ServeHTTP(httptest.NewRecorder(), req)
		}()

		waitFor(t, "door first status recorded", func() bool {
			snap := s.activeTurnsSnapshot("alice")
			return len(snap) == 1 && snap[0].Status == "⏳ step one"
		})
		leave()
		close(sendStep)
		waitFor(t, "door status updated after disconnect", func() bool {
			snap := s.activeTurnsSnapshot("alice")
			return len(snap) == 1 && snap[0].Status == "⏳ step two"
		})
		close(finish)
		<-done
		if snap := s.activeTurnsSnapshot("alice"); len(snap) != 0 {
			t.Fatalf("door claim not released: %+v", snap)
		}
	})
}

func TestRunTurnCompletionClearsServerActiveTurn(t *testing.T) {
	script := `const inflight = {};
let serverActiveTurns = {};
let activeId = "t1";
const threads = [{ id: "t1", title: "T", started: true, updated: 1, busyUntil: 0 }];
const calls = [];
let nextOutcome = { reply: "ok" };
const handleSlashCommand = () => false;
const findThread = (id) => threads.find((t) => t.id === id) || null;
const addThread = (id) => ({ id });
const newSessionId = () => "new";
const sessionStorage = { setItem: () => {} };
const clearStream = () => {};
const isThreadBusy = () => false;
const threadTitle = (s) => s;
const nowSeconds = () => 10;
const startInflight = (id, text) => { inflight[id] = { text, startedAt: 10, steps: [] }; return inflight[id]; };
const saveThreads = () => {};
const appendMessage = () => {};
const showPending = () => {};
const removePending = () => {};
const pending = {};
const onScreen = () => true;
const playChime = () => {};
const deliver = () => {};
const settleAfterReply = async () => {};
const notices = {};
const reconcileTurnErrorMark = async () => {};
const threadsChanged = () => {};
const renderActiveTurnsUI = () => calls.push("renderActiveTurnsUI");
const runTurn = async () => nextOutcome;
` + pageJS(t, "submitMessage") + `
(async () => {
  // submitMessage: 409 error keeps serverActiveTurns[t1].
  serverActiveTurns = { t1: { session_id: "t1", status: "Running" } };
  nextOutcome = { error: "Request failed (HTTP 409): busy" };
  await submitMessage("first");
  const centreAfterErr = !!serverActiveTurns.t1;

  // submitMessage: empty reply still clears serverActiveTurns[t1] and re-renders.
  calls.length = 0;
  nextOutcome = { reply: "" };
  await submitMessage("second");
  const centreAfterReply = { present: !!serverActiveTurns.t1, renders: calls.length };

  console.log(JSON.stringify({ centreAfterErr, centreAfterReply }));
})();`
	want := `{"centreAfterErr":true,"centreAfterReply":{"present":false,"renders":1}}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("submitMessage serverActiveTurns cleanup:\n got %s\nwant %s", got, want)
	}

	sideScript := `const inflight = {};
let serverActiveTurns = {};
const pane = { mode: "post", id: "p1" };
const sideInput = { value: "hi" };
const sideBody = {};
const $ = (id) => (id === "side-input" ? sideInput : id === "side-body" ? sideBody : null);
const calls = [];
let nextOutcome = { reply: "ok" };
const isLocalSlashCommand = () => false;
const handleSlashCommand = () => false;
const nowSeconds = () => 10;
const startInflight = (id, text) => { inflight[id] = { text, startedAt: 10, steps: [] }; return inflight[id]; };
const appendTo = () => ({ dataset: {} });
const showPending = () => {};
const removePending = () => {};
const pending = {};
const lastTurnMeta = {};
const refreshPane = async () => true;
const pollChannels = () => {};
const updateSideComposer = () => {};
const renderActiveTurnsUI = () => calls.push("renderActiveTurnsUI");
const runTurn = async () => {
  serverActiveTurns = { p1: { session_id: "p1", status: "Running" } };
  return nextOutcome;
};
` + pageJS(t, "sendFromSide") + `
(async () => {
  nextOutcome = { error: "Request failed (HTTP 409): busy" };
  sideInput.value = "side err";
  await sendFromSide();
  const sideAfterErr = !!serverActiveTurns.p1;

  calls.length = 0;
  serverActiveTurns = {};
  nextOutcome = { reply: "done" };
  sideInput.value = "side ok";
  await sendFromSide();
  const sideAfterReply = { present: !!serverActiveTurns.p1, renders: calls.length };
  console.log(JSON.stringify({ sideAfterErr, sideAfterReply }));
})();`
	sideWant := `{"sideAfterErr":true,"sideAfterReply":{"present":false,"renders":1}}`
	if got := runPageJS(t, sideScript); got != sideWant {
		t.Fatalf("sendFromSide serverActiveTurns cleanup:\n got %s\nwant %s", got, sideWant)
	}
}

func TestCapThreadsKeepsServerActiveTurns(t *testing.T) {
	script := `const MAX_THREADS = 2;
const inflight = {};
let serverActiveTurns = { busy: { session_id: "busy", status: "Running" } };
let activeId = "";
let pinnedIds = new Set();
const nowSeconds = () => 100;
let threads = [
  { id: "a", updated: 30 },
  { id: "b", updated: 20 },
  { id: "busy", updated: 1 },
];
` + pageJS(t, "isThreadBusy", "capThreads") + `
capThreads();
console.log(threads.map(t => t.id).join(","));`
	if got, want := runPageJS(t, script), "a,busy"; got != want {
		t.Fatalf("capThreads with serverActiveTurns = %s, want %s", got, want)
	}
}

func TestCheckStatusClearsServerActiveTurnsOnAuthFailure(t *testing.T) {
	script := `let serverActiveTurns = { s1: { session_id: "s1", status: "Running" } };
const badge = { className: "", title: "" };
const label = { innerText: "" };
const $ = (id) => (id === "agent-badge" ? badge : id === "agent-status-text" ? label : null);
const setConsoleDoor = () => {};
const showSignOut = () => {};
let renders = 0;
const renderActiveTurnsUI = () => { renders++; };
const updateComposer = () => {};
const updateSideComposer = () => {};
const renderRail = () => {};
let mockFetch;
const fetch = (...args) => mockFetch(...args);
` + pageJS(t, "readBody", "checkStatus") + `
(async () => {
  // Transient network failure keeps serverActiveTurns.
  mockFetch = async () => { throw new Error("offline"); };
  await checkStatus();
  const afterOffline = !!serverActiveTurns.s1;

  // 401 clears serverActiveTurns and re-renders.
  renders = 0;
  mockFetch = async () => ({ ok: false, status: 401, statusText: "Unauthorized", text: async () => '{"detail":"expired"}' });
  await checkStatus();
  const after401 = { present: !!serverActiveTurns.s1, renders };

  // 403 clears serverActiveTurns and re-renders.
  serverActiveTurns = { s2: { session_id: "s2", status: "Running" } };
  renders = 0;
  mockFetch = async () => ({ ok: false, status: 403, statusText: "Forbidden", text: async () => '{"detail":"refused"}' });
  await checkStatus();
  const after403 = { present: !!serverActiveTurns.s2, renders };

  console.log(JSON.stringify({ afterOffline, after401, after403 }));
})();`
	want := `{"afterOffline":true,"after401":{"present":false,"renders":1},"after403":{"present":false,"renders":1}}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("checkStatus auth failure cleanup:\n got %s\nwant %s", got, want)
	}
}
