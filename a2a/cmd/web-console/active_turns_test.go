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
	script := `const inflight = {};
let serverActiveTurns = {
  s1: { session_id: "s1", status: "Running tool", prompt: "hi", started_at: 100, updated_at: 101 },
};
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
serverActiveTurns = {};
tickInflight();
const afterDone = { hidden: pill.hidden, sid: pill.dataset.sessionId };
console.log(JSON.stringify({ whileActive, afterDone }));`
	want := `{"whileActive":{"hidden":false,"sid":"s1","text":"1 turn running · Running tool · 10 s"},"afterDone":{"hidden":true,"sid":""}}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("tickInflight:\n got %s\nwant %s", got, want)
	}
}
