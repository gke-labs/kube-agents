package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func newTestServer(t *testing.T) (*Server, *httptest.Server) {
	t.Helper()
	srv := NewServer("test-workspace", slog.New(slog.NewTextHandler(io.Discard, nil)))
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	return srv, ts
}

func slackJSONCall(t *testing.T, baseURL, method, bearer string, body any) map[string]any {
	t.Helper()
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatalf("marshal %s: %v", method, err)
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(http.MethodPost, baseURL+"/api/"+method, reader)
	if err != nil {
		t.Fatalf("build request %s: %v", method, err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /api/%s: %v", method, err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(resp.Body)
		t.Fatalf("POST /api/%s: status %d: %s", method, resp.StatusCode, string(b))
	}
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatalf("decode /api/%s: %v", method, err)
	}
	return out
}

func slackGetCall(t *testing.T, baseURL, method string, q url.Values) map[string]any {
	t.Helper()
	u := baseURL + "/api/" + method
	if len(q) > 0 {
		u += "?" + q.Encode()
	}
	resp, err := http.Get(u)
	if err != nil {
		t.Fatalf("GET %s: %v", u, err)
	}
	defer func() { _ = resp.Body.Close() }()
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatalf("decode %s: %v", u, err)
	}
	return out
}

func TestSlackWebAPIBotAndUserPostsHistoryReplies(t *testing.T) {
	_, ts := newTestServer(t)

	botAuth := slackJSONCall(t, ts.URL, "auth.test", "xoxb-mock-dev", nil)
	if botAuth["ok"] != true || botAuth["user_id"] != botUserID || botAuth["team_id"] != defaultWorkspaceID {
		t.Fatalf("unexpected bot auth.test: %#v", botAuth)
	}
	userAuth := slackJSONCall(t, ts.URL, "auth.test", "xoxp-"+seedUserAliceID, nil)
	if userAuth["ok"] != true || userAuth["user_id"] != seedUserAliceID || userAuth["user"] != "alice" {
		t.Fatalf("unexpected user auth.test: %#v", userAuth)
	}

	connOpen := slackJSONCall(t, ts.URL, "apps.connections.open", "xapp-mock-dev", nil)
	wsURL, _ := connOpen["url"].(string)
	if connOpen["ok"] != true || !strings.HasPrefix(wsURL, "ws://") || !strings.HasSuffix(wsURL, "/socket") {
		t.Fatalf("unexpected apps.connections.open: %#v", connOpen)
	}

	// Bot posts an alert, updates it, adds a reaction, and sets session status/title.
	posted := slackJSONCall(t, ts.URL, "chat.postMessage", "xoxb-mock-dev", map[string]any{
		"channel": seedChannelOpsID,
		"text":    "Initial alert",
		"blocks":  []map[string]any{{"type": "section", "text": map[string]any{"type": "mrkdwn", "text": "Initial alert"}}},
	})
	if posted["ok"] != true {
		t.Fatalf("chat.postMessage failed: %#v", posted)
	}
	rootTS, _ := posted["ts"].(string)
	if rootTS == "" {
		t.Fatalf("chat.postMessage returned empty ts: %#v", posted)
	}

	updated := slackJSONCall(t, ts.URL, "chat.update", "xoxb-mock-dev", map[string]any{
		"channel": seedChannelOpsID,
		"ts":      rootTS,
		"text":    "Updated alert",
	})
	if updated["ok"] != true {
		t.Fatalf("chat.update failed: %#v", updated)
	}

	// User replies in thread via standard chat.postMessage with xoxp- token.
	reply := slackJSONCall(t, ts.URL, "chat.postMessage", "xoxp-"+seedUserJustinID, map[string]any{
		"channel":   seedChannelOpsID,
		"thread_ts": rootTS,
		"text":      "Looking into this now",
	})
	if reply["ok"] != true {
		t.Fatalf("user thread reply failed: %#v", reply)
	}

	slackJSONCall(t, ts.URL, "reactions.add", "xoxb-mock-dev", map[string]any{
		"channel":   seedChannelOpsID,
		"timestamp": rootTS,
		"name":      "eyes",
	})
	slackJSONCall(t, ts.URL, "agents.sessions.setStatus", "xoxb-mock-dev", map[string]any{
		"channel_id": seedChannelOpsID,
		"thread_ts":  rootTS,
		"status":     "processing",
	})
	slackJSONCall(t, ts.URL, "agents.sessions.rename", "xoxb-mock-dev", map[string]any{
		"channel_id": seedChannelOpsID,
		"thread_ts":  rootTS,
		"title":      "Investigate alert",
	})

	// Read back via standard conversations.history (root with reply_count, edited object, reactions).
	hist := slackGetCall(t, ts.URL, "conversations.history", url.Values{"channel": {seedChannelOpsID}})
	if hist["ok"] != true {
		t.Fatalf("conversations.history failed: %#v", hist)
	}
	histMsgs := hist["messages"].([]any)
	if len(histMsgs) != 1 {
		t.Fatalf("expected 1 top-level message in history, got %d", len(histMsgs))
	}
	rootObj := histMsgs[0].(map[string]any)
	if rootObj["text"] != "Updated alert" || rootObj["reply_count"] != float64(1) {
		t.Fatalf("unexpected history root message: %#v", rootObj)
	}
	editedObj, ok := rootObj["edited"].(map[string]any)
	if !ok || editedObj["user"] != botUserID || editedObj["ts"] == "" {
		t.Fatalf("expected Slack edited object {user, ts}, got %#v", rootObj["edited"])
	}
	reactions := rootObj["reactions"].([]any)
	if len(reactions) != 1 || reactions[0].(map[string]any)["name"] != "eyes" || reactions[0].(map[string]any)["count"] != float64(1) {
		t.Fatalf("unexpected reactions: %#v", reactions)
	}

	// Read back via standard conversations.replies (root + chronological reply).
	repliesRes := slackGetCall(t, ts.URL, "conversations.replies", url.Values{
		"channel": {seedChannelOpsID},
		"ts":      {rootTS},
	})
	if repliesRes["ok"] != true {
		t.Fatalf("conversations.replies failed: %#v", repliesRes)
	}
	threadMsgs := repliesRes["messages"].([]any)
	if len(threadMsgs) != 2 {
		t.Fatalf("expected 2 messages in replies (root + 1 reply), got %d", len(threadMsgs))
	}
	if threadMsgs[1].(map[string]any)["user"] != seedUserJustinID {
		t.Fatalf("expected reply author %s, got %#v", seedUserJustinID, threadMsgs[1])
	}

	// Verify mock.status exposes thread status and title, then clears on closed.
	statusRes := slackGetCall(t, ts.URL, "mock.status", nil)
	tsMap := statusRes["thread_status"].(map[string]any)
	ttMap := statusRes["thread_titles"].(map[string]any)
	if tsMap[seedChannelOpsID+"/"+rootTS] != "processing" || ttMap[seedChannelOpsID+"/"+rootTS] != "Investigate alert" {
		t.Fatalf("unexpected mock.status thread metadata: %#v", statusRes)
	}

	slackJSONCall(t, ts.URL, "agents.sessions.setStatus", "xoxb-mock-dev", map[string]any{
		"channel_id": seedChannelOpsID,
		"thread_ts":  rootTS,
		"status":     "closed",
	})
	slackJSONCall(t, ts.URL, "reactions.remove", "xoxb-mock-dev", map[string]any{
		"channel":   seedChannelOpsID,
		"timestamp": rootTS,
		"name":      "eyes",
	})
	statusRes2 := slackGetCall(t, ts.URL, "mock.status", nil)
	if _, exists := statusRes2["thread_status"].(map[string]any)[seedChannelOpsID+"/"+rootTS]; exists {
		t.Fatalf("expected closed status to be removed")
	}
}

func TestConversationsListCreateOpenAndUsersList(t *testing.T) {
	_, ts := newTestServer(t)

	// conversations.list filters by types (public_channel vs im).
	pubOnly := slackGetCall(t, ts.URL, "conversations.list", url.Values{"types": {"public_channel"}})
	for _, item := range pubOnly["channels"].([]any) {
		if item.(map[string]any)["is_im"] == true {
			t.Fatalf("public_channel list returned IM: %#v", item)
		}
	}
	allList := slackGetCall(t, ts.URL, "conversations.list", url.Values{"types": {"public_channel,im"}})
	if len(allList["channels"].([]any)) < 5 {
		t.Fatalf("expected seeded public channels + DMs, got %d", len(allList["channels"].([]any)))
	}

	// conversations.create + conversations.setTopic.
	created := slackJSONCall(t, ts.URL, "conversations.create", "xoxp-"+seedUserJustinID, map[string]any{
		"name": "#kops-dev",
	})
	chObj := created["channel"].(map[string]any)
	chID, _ := chObj["id"].(string)
	if !strings.HasPrefix(chID, "C01") || strings.Contains(chID, "_") {
		t.Fatalf("channel ID %q is not Slack-alphanumeric", chID)
	}
	slackJSONCall(t, ts.URL, "conversations.setTopic", "xoxp-"+seedUserJustinID, map[string]any{
		"channel": chID,
		"topic":   "kOps discussion",
	})
	info := slackGetCall(t, ts.URL, "conversations.info", url.Values{"channel": {chID}})
	if info["channel"].(map[string]any)["topic"].(map[string]any)["value"] != "kOps discussion" {
		t.Fatalf("topic not updated: %#v", info)
	}

	// Unknown channel returns channel_not_found.
	missing := slackGetCall(t, ts.URL, "conversations.info", url.Values{"channel": {"C99MISSING"}})
	if missing["ok"] != false || missing["error"] != errChannelNotFound {
		t.Fatalf("expected channel_not_found, got %#v", missing)
	}

	// conversations.open resolves user's DM with the caller (bot or another user).
	openAlice := slackJSONCall(t, ts.URL, "conversations.open", "xoxb-mock-dev", map[string]any{"users": seedUserAliceID})
	if openAlice["channel"].(map[string]any)["id"] != seedDMAliceID {
		t.Fatalf("expected Alice DM %s, got %#v", seedDMAliceID, openAlice)
	}

	// Each human sees only their own 1:1 DMs (kube-agents + other humans).
	justinDMs := slackJSONCall(t, ts.URL, "conversations.list", "xoxp-"+seedUserJustinID, map[string]any{"types": "im"})
	justinPeers := map[string]string{}
	for _, item := range justinDMs["channels"].([]any) {
		m := item.(map[string]any)
		justinPeers[m["user"].(string)] = m["id"].(string)
	}
	if len(justinPeers) != 3 || justinPeers[botUserID] != seedDMJustinID || justinPeers[seedUserAliceID] == "" || justinPeers[seedUserBobID] == "" {
		t.Fatalf("unexpected Justin DMs: %#v", justinPeers)
	}

	aliceDMs := slackJSONCall(t, ts.URL, "conversations.list", "xoxp-"+seedUserAliceID, map[string]any{"types": "im"})
	alicePeers := map[string]string{}
	for _, item := range aliceDMs["channels"].([]any) {
		m := item.(map[string]any)
		alicePeers[m["user"].(string)] = m["id"].(string)
	}
	if alicePeers[seedUserJustinID] != justinPeers[seedUserAliceID] {
		t.Fatalf("expected shared Justin<->Alice DM ID, got %q vs %q", justinPeers[seedUserAliceID], alicePeers[seedUserJustinID])
	}

	// Human-to-human DM does not deliver to the bot's Socket Mode connection.
	p2p := slackJSONCall(t, ts.URL, "chat.postMessage", "xoxp-"+seedUserJustinID, map[string]any{
		"channel": justinPeers[seedUserAliceID],
		"text":    "hey Alice",
	})
	if p2p["delivered"] != float64(0) {
		t.Fatalf("expected human-to-human DM not to deliver to bot, got %#v", p2p)
	}

	// users.list + mock.createUser.
	slackJSONCall(t, ts.URL, "mock.createUser", "xoxp-"+seedUserJustinID, map[string]any{"display_name": "Carol"})
	ul := slackGetCall(t, ts.URL, "users.list", nil)
	if ul["ok"] != true || len(ul["members"].([]any)) < 5 {
		t.Fatalf("unexpected users.list response: %#v", ul)
	}
}

func TestSocketModeDeliveryDrivenBySlackAPI(t *testing.T) {
	_, ts := newTestServer(t)

	connOpen := slackJSONCall(t, ts.URL, "apps.connections.open", "xapp-mock-dev", nil)
	wsURL, _ := connOpen["url"].(string)

	conn, _, err := websocket.DefaultDialer.Dial(wsURL, nil)
	if err != nil {
		t.Fatalf("dial socket mode: %v", err)
	}
	defer func() { _ = conn.Close() }()

	var hello map[string]any
	if err := conn.ReadJSON(&hello); err != nil {
		t.Fatalf("read hello: %v", err)
	}
	if hello["type"] != "hello" {
		t.Fatalf("expected hello frame, got %#v", hello)
	}

	// User posts via standard chat.postMessage with xoxp- token -> delivered over Socket Mode.
	sent := slackJSONCall(t, ts.URL, "chat.postMessage", "xoxp-"+seedUserJustinID, map[string]any{
		"channel": seedChannelOpsID,
		"text":    "@kube-agents check pods && status <prod>",
	})
	if sent["delivered"] != float64(1) {
		t.Fatalf("expected delivered=1, got %#v", sent)
	}
	rootTS, _ := sent["ts"].(string)

	var env map[string]any
	if err := conn.ReadJSON(&env); err != nil {
		t.Fatalf("read events_api envelope: %v", err)
	}
	ev := env["payload"].(map[string]any)["event"].(map[string]any)
	wantText := "<@" + botUserID + "> check pods &amp;&amp; status &lt;prod&gt;"
	if ev["text"] != wantText || ev["user"] != seedUserJustinID {
		t.Fatalf("unexpected event: %#v", ev)
	}

	// Reply in thread with reply_broadcast=true -> parent_user_id + thread_broadcast subtype.
	slackJSONCall(t, ts.URL, "chat.postMessage", "xoxp-"+seedUserAliceID, map[string]any{
		"channel":         seedChannelOpsID,
		"thread_ts":       rootTS,
		"text":            "Following up in thread",
		"reply_broadcast": true,
	})
	var replyEnv map[string]any
	if err := conn.ReadJSON(&replyEnv); err != nil {
		t.Fatalf("read thread reply envelope: %v", err)
	}
	replyEv := replyEnv["payload"].(map[string]any)["event"].(map[string]any)
	if replyEv["parent_user_id"] != seedUserJustinID || replyEv["subtype"] != subtypeThreadBroadcast {
		t.Fatalf("unexpected thread reply event: %#v", replyEv)
	}

	// Feedback button click -> interactive block_actions with feedback_buttons.
	slackJSONCall(t, ts.URL, "mock.blockAction", "xoxp-"+seedUserJustinID, map[string]any{
		"channel":     seedChannelOpsID,
		"message_ts":  rootTS,
		"action_type": actionTypeFeedback,
		"action_id":   "kage.feedback",
		"block_id":    "kage.feedback.task-1",
		"value":       "up",
		"text":        "Good answer",
	})
	var actEnv map[string]any
	if err := conn.ReadJSON(&actEnv); err != nil {
		t.Fatalf("read interactive envelope: %v", err)
	}
	firstAct := actEnv["payload"].(map[string]any)["actions"].([]any)[0].(map[string]any)
	if actEnv["type"] != "interactive" || firstAct["type"] != actionTypeFeedback || firstAct["value"] != "up" {
		t.Fatalf("unexpected feedback action payload: %#v", actEnv)
	}

	// Stop button -> agent_session_stopped.
	slackJSONCall(t, ts.URL, "mock.stopSession", "xoxp-"+seedUserJustinID, map[string]any{
		"channel":   seedChannelOpsID,
		"thread_ts": rootTS,
	})
	var stopEnv map[string]any
	if err := conn.ReadJSON(&stopEnv); err != nil {
		t.Fatalf("read stop envelope: %v", err)
	}
	stopEv := stopEnv["payload"].(map[string]any)["event"].(map[string]any)
	if stopEv["type"] != "agent_session_stopped" || stopEv["thread_ts"] != rootTS || stopEv["user_id"] != seedUserJustinID {
		t.Fatalf("unexpected stop event: %#v", stopEv)
	}
}

func TestHistoryChronologicalOrderAndSSEEvents(t *testing.T) {
	srv, ts := newTestServer(t)

	now := time.Now().UTC()
	srv.mu.Lock()
	srv.messages[seedChannelOpsID] = []Message{
		{TS: "200.000001", Channel: seedChannelOpsID, User: seedUserJustinID, Text: "newer", CreatedAt: now},
		{TS: "100.000001", Channel: seedChannelOpsID, User: seedUserAliceID, Text: "older", CreatedAt: now.Add(-24 * time.Hour)},
	}
	srv.mu.Unlock()

	// conversations.history returns newest-first (Slack convention), and oldest filter works.
	hist := slackGetCall(t, ts.URL, "conversations.history", url.Values{"channel": {seedChannelOpsID}})
	msgs := hist["messages"].([]any)
	if len(msgs) != 2 || msgs[0].(map[string]any)["text"] != "newer" || msgs[1].(map[string]any)["text"] != "older" {
		t.Fatalf("unexpected history ordering: %#v", msgs)
	}
	filtered := slackGetCall(t, ts.URL, "conversations.history", url.Values{"channel": {seedChannelOpsID}, "oldest": {"150.000000"}})
	if len(filtered["messages"].([]any)) != 1 || filtered["messages"].([]any)[0].(map[string]any)["text"] != "newer" {
		t.Fatalf("oldest filter failed: %#v", filtered)
	}

	// SSE stream emits initial seq tick.
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, ts.URL+"/api/mock.events", nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET /api/mock.events: %v", err)
	}
	defer func() { _ = resp.Body.Close() }()

	scanner := bufio.NewScanner(resp.Body)
	if !scanner.Scan() {
		t.Fatalf("expected initial SSE line, err=%v", scanner.Err())
	}
	line := scanner.Text()
	if !strings.HasPrefix(line, "data: {\"seq\":") {
		t.Fatalf("unexpected SSE tick line: %q", line)
	}
}

func TestSQLitePersistenceAcrossRestart(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "nested", "mock-slack.db")
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))

	srv1, err := NewServerWithDB("persisted-ws", dbPath, logger)
	if err != nil {
		t.Fatalf("NewServerWithDB(1): %v", err)
	}
	ts1 := httptest.NewServer(srv1.Handler())

	// Create a user, a channel + topic, post a root message + reply, update it,
	// add a reaction, and set thread status + title.
	userRes := slackJSONCall(t, ts1.URL, "mock.createUser", "xoxp-"+seedUserJustinID, map[string]any{
		"display_name": "Charlie",
	})
	charlieID := userRes["user"].(map[string]any)["id"].(string)

	chRes := slackJSONCall(t, ts1.URL, "conversations.create", "xoxp-"+charlieID, map[string]any{
		"name":  "persisted-chan",
		"topic": "initial topic",
	})
	chID := chRes["channel"].(map[string]any)["id"].(string)
	slackJSONCall(t, ts1.URL, "conversations.setTopic", "xoxp-"+charlieID, map[string]any{
		"channel": chID,
		"topic":   "updated topic",
	})

	postRes := slackJSONCall(t, ts1.URL, "chat.postMessage", "xoxp-"+charlieID, map[string]any{
		"channel": chID,
		"text":    "hello before restart",
	})
	rootTS := postRes["ts"].(string)
	slackJSONCall(t, ts1.URL, "chat.update", "xoxp-"+charlieID, map[string]any{
		"channel": chID,
		"ts":      rootTS,
		"text":    "edited before restart",
	})
	slackJSONCall(t, ts1.URL, "chat.postMessage", "xoxb-mock-dev", map[string]any{
		"channel":   chID,
		"thread_ts": rootTS,
		"text":      "bot reply before restart",
	})
	slackJSONCall(t, ts1.URL, "reactions.add", "xoxb-mock-dev", map[string]any{
		"channel":   chID,
		"timestamp": rootTS,
		"name":      "eyes",
	})
	slackJSONCall(t, ts1.URL, "agents.sessions.setStatus", "xoxb-mock-dev", map[string]any{
		"channel_id": chID,
		"thread_ts":  rootTS,
		"status":     "Investigating",
	})
	slackJSONCall(t, ts1.URL, "agents.sessions.rename", "xoxb-mock-dev", map[string]any{
		"channel_id": chID,
		"thread_ts":  rootTS,
		"title":      "Persisted thread title",
	})

	ts1.Close()
	if err := srv1.Close(); err != nil {
		t.Fatalf("srv1.Close(): %v", err)
	}

	// Reopen against the same SQLite file and verify all state survived.
	srv2, err := NewServerWithDB("persisted-ws", dbPath, logger)
	if err != nil {
		t.Fatalf("NewServerWithDB(2): %v", err)
	}
	defer func() { _ = srv2.Close() }()
	ts2 := httptest.NewServer(srv2.Handler())
	defer ts2.Close()

	usersRes := slackGetCall(t, ts2.URL, "users.list", nil)
	foundCharlie := false
	for _, item := range usersRes["members"].([]any) {
		if item.(map[string]any)["id"] == charlieID {
			foundCharlie = true
			break
		}
	}
	if !foundCharlie {
		t.Fatalf("persisted user %s not found after restart", charlieID)
	}

	infoRes := slackGetCall(t, ts2.URL, "conversations.info", url.Values{"channel": {chID}})
	if infoRes["channel"].(map[string]any)["topic"].(map[string]any)["value"] != "updated topic" {
		t.Fatalf("persisted topic mismatch: %#v", infoRes)
	}

	histRes := slackGetCall(t, ts2.URL, "conversations.history", url.Values{"channel": {chID}})
	msgs := histRes["messages"].([]any)
	if len(msgs) != 1 {
		t.Fatalf("expected 1 root message after restart, got %d", len(msgs))
	}
	root := msgs[0].(map[string]any)
	if root["text"] != "edited before restart" || root["edited"] == nil {
		t.Fatalf("edited message did not persist: %#v", root)
	}
	if root["reply_count"] != float64(1) {
		t.Fatalf("reply_count did not persist: %#v", root)
	}
	reactions := root["reactions"].([]any)
	if len(reactions) != 1 || reactions[0].(map[string]any)["name"] != "eyes" {
		t.Fatalf("reactions did not persist: %#v", root)
	}

	repliesRes := slackGetCall(t, ts2.URL, "conversations.replies", url.Values{"channel": {chID}, "ts": {rootTS}})
	if len(repliesRes["messages"].([]any)) != 2 {
		t.Fatalf("expected root + reply after restart, got %#v", repliesRes)
	}

	statusRes := slackGetCall(t, ts2.URL, "mock.status", nil)
	key := chID + "/" + rootTS
	if statusRes["thread_status"].(map[string]any)[key] != "Investigating" {
		t.Fatalf("thread status did not persist: %#v", statusRes)
	}
	if statusRes["thread_titles"].(map[string]any)[key] != "Persisted thread title" {
		t.Fatalf("thread title did not persist: %#v", statusRes)
	}

	// Posting immediately after restart should get a unique TS.
	post2 := slackJSONCall(t, ts2.URL, "chat.postMessage", "xoxp-"+charlieID, map[string]any{
		"channel": chID,
		"text":    "hello after restart",
	})
	if post2["ts"].(string) == rootTS {
		t.Fatalf("post after restart collided with rootTS %s", rootTS)
	}
}
