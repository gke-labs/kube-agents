package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	testTeamsTenant    = "759d68f0-65ed-44cd-8487-ce6221b72b2a"
	testTeamsUser      = "05e62547-5ee7-41be-9639-155d9212be8f"
	testTeamsBot       = "28:6736b7e8-31ec-41b1-816f-8abb333b26cb"
	testTeamsChannel   = "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2;messageid=1794603936403"
	testTeamsDM        = "a:1UxxASmI_WSV5PQj3K0Nd3K292l62BfKLXmPpH6cQlZN7Ogxu7L_EoFVo9EhRcJ4ybzI"
	testTeamsServiceCA = "https://smba.trafficmanager.net/ca/" + testTeamsTenant + "/"
)

// testTeamsActivity is a channel message that mentions the bot.
func testTeamsActivity(id, text string) map[string]any {
	return map[string]any{
		"type": "message", "id": id, "text": text, "serviceUrl": testTeamsServiceCA,
		"conversation": map[string]any{"id": testTeamsChannel, "conversationType": "channel", "tenantId": testTeamsTenant},
		"from":         map[string]any{"id": "29:1abc", "aadObjectId": testTeamsUser, "name": "hangdng"},
		"recipient":    map[string]any{"id": testTeamsBot, "name": "Kage"},
		"entities": []map[string]any{{
			"type": "mention", "text": "<at>Kage</at>", "mentioned": map[string]any{"id": testTeamsBot, "name": "Kage"},
		}},
		"channelData": map[string]any{"tenant": map[string]any{"id": testTeamsTenant}},
	}
}

func decodeTeamsActivity(t *testing.T, m map[string]any) *teamsActivity {
	t.Helper()
	raw, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	var act teamsActivity
	if err := json.Unmarshal(raw, &act); err != nil {
		t.Fatal(err)
	}
	return &act
}

func newTestTeamsAdapter(t *testing.T, relayURL, tenant string) *TeamsAdapter {
	t.Helper()
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("projected-token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	a, err := NewTeamsAdapter(relayURL, tokenPath, tenant, true, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func TestTeamsConversationIDRoundTrip(t *testing.T) {
	key := teamsConversationID(testTeamsChannel)
	if !strings.HasPrefix(key, "teams:") {
		t.Fatalf("key %q lacks the backend prefix", key)
	}
	if got := teamsConversationFromID(key); got != testTeamsChannel {
		t.Fatalf("round trip: got %q", got)
	}
	if got := teamsConversationFromID("gchat:space/x"); got != "" {
		t.Fatalf("another backend's key resolved to %q", got)
	}
}

func TestTeamsServiceURLAllowed(t *testing.T) {
	for url, want := range map[string]bool{
		testTeamsServiceCA:                              true,
		"https://smba.trafficmanager.net/teams/":        true,
		"https://europe.api.botframework.com/":          true,
		"http://smba.trafficmanager.net/teams/":         false,
		"https://evil.example/smba.trafficmanager.net/": false,
		"https://smba.trafficmanager.net/?x=1":          false,
		// An IP literal is not a name under the domain, whatever its zone
		// or its text ends with.
		"https://[::1%25.botframework.com]/":                 false,
		"https://[fe80::1%25x.botframework.com]:8443/teams/": false,
		"https://[v1.botframework.com]/":                     false,
		"https://[::1]/":                                     false,
		"https://amer%25.botframework.com/":                  false,
		"":                                                   false,
	} {
		if got := teamsServiceURLAllowed(url); got != want {
			t.Errorf("%q: got %v, want %v", url, got, want)
		}
	}
}

func TestTeamsStripBotMentions(t *testing.T) {
	act := decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> what clusters do you manage?"))
	if got := teamsStripBotMentions(act); got != "what clusters do you manage?" {
		t.Fatalf("got %q", got)
	}
	// A mention of someone else stays.
	other := testTeamsActivity("f:2", "<at>Kage</at> ask <at>Dana</at> too")
	other["entities"] = append(other["entities"].([]map[string]any), map[string]any{
		"type": "mention", "text": "<at>Dana</at>", "mentioned": map[string]any{"id": "29:dana"},
	})
	if got := teamsStripBotMentions(decodeTeamsActivity(t, other)); got != "ask <at>Dana</at> too" {
		t.Fatalf("got %q", got)
	}
	// The rest of the text keeps its shape: a pasted manifest arrives with
	// its line breaks and indentation.
	pasted := "<at>Kage</at> apply this:\n```yaml\nkind: Pod\nmetadata:\n  name: x\n```"
	if got := teamsStripBotMentions(decodeTeamsActivity(t, testTeamsActivity("f:3", pasted))); got != "apply this:\n```yaml\nkind: Pod\nmetadata:\n  name: x\n```" {
		t.Fatalf("got %q", got)
	}
}

func TestTeamsClassify(t *testing.T) {
	a := newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	msg, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hello")))
	if reason != "" {
		t.Fatalf("refused: %s", reason)
	}
	if msg.Conversation != "teams:"+testTeamsChannel || msg.Kind != sessionKindGroup || msg.AuthorID != testTeamsUser ||
		msg.MessageID != "f:1" || msg.Text != "hello" {
		t.Fatalf("message: %+v", msg)
	}
	if got := a.serviceURLFor(testTeamsChannel); got != testTeamsServiceCA {
		t.Fatalf("serviceUrl not remembered: %q", got)
	}
	// The same activity again is a duplicate.
	if _, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hello"))); !strings.HasPrefix(reason, "duplicate") {
		t.Fatalf("duplicate not refused: %q", reason)
	}
	// A personal chat is a DM.
	dm := testTeamsActivity("f:2", "hello")
	dm["conversation"] = map[string]any{"id": testTeamsDM, "conversationType": "personal", "tenantId": testTeamsTenant}
	dm["entities"] = nil
	msg, reason = a.classify(decodeTeamsActivity(t, dm))
	if reason != "" || msg.Kind != sessionKindDM || msg.Conversation != "teams:"+testTeamsDM {
		t.Fatalf("dm: %+v %q", msg, reason)
	}
	// Another tenant, a bare mention, a non-message and an untrusted
	// serviceUrl are not turns.
	foreign := testTeamsActivity("f:3", "<at>Kage</at> hi")
	foreign["channelData"] = map[string]any{"tenant": map[string]any{"id": "other"}}
	foreign["conversation"].(map[string]any)["tenantId"] = "other"
	for name, m := range map[string]map[string]any{
		"tenant": foreign,
		"bare":   testTeamsActivity("f:4", "<at>Kage</at>"),
		"typing": {"type": "typing", "conversation": map[string]any{"id": testTeamsChannel}},
		"serviceUrl": func() map[string]any {
			m := testTeamsActivity("f:5", "x")
			m["serviceUrl"] = "https://evil.example/"
			return m
		}(),
	} {
		if _, reason := a.classify(decodeTeamsActivity(t, m)); reason == "" {
			t.Errorf("%s: accepted as a turn", name)
		}
	}
	// With no tenant configured, any tenant is served.
	open := newTestTeamsAdapter(t, "http://relay.invalid", "")
	if _, reason := open.classify(decodeTeamsActivity(t, foreign)); reason != "" {
		t.Fatalf("open tenant refused: %s", reason)
	}
}

// TestTeamsMarkdownTableRules: the table scanner follows GitHub Markdown. A
// table starts only where a header row is followed by a delimiter row, so a
// lone "|x| + |y|" line is text; a delimiter cell may be one dash; an escaped
// pipe stays inside its cell; an empty edge cell keeps its column.
func TestTeamsMarkdownTableRules(t *testing.T) {
	body := func(text string) []map[string]any { return teamsMarkdownToCard(text)["body"].([]map[string]any) }
	if b := body("|x| + |y| = 1"); len(b) != 1 || b[0]["type"] != teamsCardTextBlock || b[0]["text"] != "|x| + |y| = 1" {
		t.Fatalf("a lone pipe line became %v", b)
	}
	if b := body("| a | b |\n| - | - |\n| 1 | 2 |"); len(b) != 1 || b[0]["type"] != teamsCardTable || len(b[0]["rows"].([]map[string]any)) != 2 {
		t.Fatalf("one-dash delimiter: %v", b)
	}
	// Every row after the delimiter is data: a body row of dashes, an empty
	// entry, stays (GitHub's rule, as Slack's scanner reads it).
	if b := body("| pod | restarts |\n|---|---|\n| a | 3 |\n| - | - |\n| --- | --- |"); len(b) != 1 || len(b[0]["rows"].([]map[string]any)) != 4 {
		t.Fatalf("dash body rows dropped: %v", b)
	}
	if got := teamsTableCells(`| kubectl get pods \| grep x | c |`); len(got) != 2 || got[0] != "kubectl get pods | grep x" || got[1] != "c" {
		t.Fatalf("escaped pipe split: %q", got)
	}
	if got := teamsTableCells("|| node-1 | Running |"); len(got) != 3 || got[0] != "" || got[1] != "node-1" {
		t.Fatalf("empty first cell: %q", got)
	}
	if got := teamsTableCells(`| a\b | c |`); len(got) != 2 || got[0] != `a\b` {
		t.Fatalf("a backslash not before a pipe must stay: %q", got)
	}
	if got := teamsTableCells(`| a | b \|`); len(got) != 2 || got[1] != "b |" {
		t.Fatalf("a trailing escaped pipe is content: %q", got)
	}
	// A header with no delimiter row after it is text, line by line; so is
	// a pipe-led line followed by a thematic break; a delimiter row with a
	// different cell count opens no table.
	if b := body("| a | b |\n| 1 | 2 |"); len(b) != 2 || b[0]["type"] != teamsCardTextBlock {
		t.Fatalf("no delimiter row: %v", b)
	}
	if b := body("| a | b |\n---\nrule"); len(b) != 3 || b[0]["type"] != teamsCardTextBlock {
		t.Fatalf("thematic break read as a table: %v", b)
	}
	// Prose with an escaped pipe, or a one-cell pipe line, followed by a
	// rule: text, not a one-column table.
	if b := body(`Run cmd_a \| cmd_b` + "\n---\nnext"); len(b) != 3 || b[0]["type"] != teamsCardTextBlock {
		t.Fatalf("escaped pipe + rule read as a table: %v", b)
	}
	if b := body("| note |\n---"); b[0]["type"] != teamsCardTextBlock {
		t.Fatalf("one-cell line + rule read as a table: %v", b)
	}
	// A fence is a line of backticks with no backtick after it: an inline
	// triple-backtick span at the start of a line is text, and a fence
	// whose info string carries a pipe, right after a table, is a fence.
	if b := body("```kubectl get pods``` lists the pods\nnext line"); len(b) != 2 || b[0]["type"] != teamsCardTextBlock || b[0]["text"] != "```kubectl get pods``` lists the pods" {
		t.Fatalf("inline triple-backtick span opened a block: %v", b)
	}
	if b := body("| a | b |\n|--|--|\n| 1 | 2 |\n```sh | head\nls\n```\nafter"); len(b) != 3 || b[0]["type"] != teamsCardTable || b[1]["fontType"] != teamsCardMonospace || b[1]["text"] != "ls" || b[2]["text"] != "after" {
		t.Fatalf("fence after a table: %v", b)
	}
	if b := body("| a | b |\n| - |\n| 1 | 2 |"); b[0]["type"] != teamsCardTextBlock {
		t.Fatalf("cell-count mismatch read as a table: %v", b)
	}
	// GitHub needs no border pipes: a table the gateway's chunker carries
	// across a cut arrives as "a | b" rows.
	if b := body("a | b\n--|--\n1 | 2"); len(b) != 1 || b[0]["type"] != teamsCardTable || len(b[0]["rows"].([]map[string]any)) != 2 {
		t.Fatalf("borderless table: %v", b)
	}
}

// TestTeamsEditNotifyMessageEditsInPlace: a keyed home post (an alert its
// triage updates) is one activity edited through the relay's PUT, in the
// thread when one is named and in home otherwise, never a new post.
func TestTeamsEditNotifyMessageEditsInPlace(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	var editor notifyChatEditor = a
	home := "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2"
	if err := editor.EditNotifyMessage(home, home+";messageid=1794603936403", "act-9", OutMessage{Text: "triage: resolved"}); err != nil {
		t.Fatalf("edit in thread: %v", err)
	}
	if err := editor.EditNotifyMessage(home, "", "act-7", OutMessage{Text: "still looking"}); err != nil {
		t.Fatalf("edit in home: %v", err)
	}
	if err := editor.EditNotifyMessage("spaces/AAA", "", "act-1", OutMessage{Text: "x"}); err == nil {
		t.Fatal("a non-Teams home accepted")
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 2 || relay.apiCall[0]["method"] != http.MethodPut || relay.apiCall[0]["endpoint"] != "v3/conversations/"+home+";messageid=1794603936403/activities/act-9" || relay.apiCall[1]["endpoint"] != "v3/conversations/"+home+"/activities/act-7" {
		t.Fatalf("api calls %v", relay.apiCall)
	}
	// An update carries the card and no summary: with one, Teams renders the
	// summary's text in a plain bubble and drops the card (the 11-17 live test).
	for i, call := range relay.apiCall {
		payload, _ := call["payload"].(map[string]any)
		if _, has := payload["summary"]; has {
			t.Fatalf("update %d carries a summary: %v", i, payload)
		}
		if _, has := payload["attachments"]; !has {
			t.Fatalf("update %d carries no card: %v", i, payload)
		}
	}
}

// TestTeamsAnswersOnItsLine: with no reaction and no Working… status the
// task's line is the ask's one receipt, so the adapter answers on it as
// Chat does (LineAnswerer).
func TestTeamsAnswersOnItsLine(t *testing.T) {
	var a Adapter = newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	answerer, ok := a.(LineAnswerer)
	if !ok || !answerer.AnswersOnLine("teams:"+testTeamsChannel) {
		t.Fatal("the Teams adapter must answer on its line")
	}
}

func TestTeamsMarkdownToCard(t *testing.T) {
	text := "# Title\nSome text\n- one\n- two\n```\ncode here\n```\n| Name | Count |\n|---|---|\n| a | 1 |"
	card := teamsMarkdownToCard(text)
	if card["version"] != "1.5" {
		t.Fatalf("version %v", card["version"])
	}
	if width := card["msteams"].(map[string]any)["width"]; width != "Full" {
		t.Fatalf("card width %v, want Full", width)
	}
	body := card["body"].([]map[string]any)
	types := []string{}
	for _, b := range body {
		types = append(types, b["type"].(string))
	}
	want := []string{"TextBlock", "TextBlock", "TextBlock", "TextBlock", "TextBlock", "Table"}
	if strings.Join(types, ",") != strings.Join(want, ",") {
		t.Fatalf("blocks %v", types)
	}
	if body[0]["weight"] != "Bolder" || body[0]["size"] != "Large" {
		t.Fatalf("heading %v", body[0])
	}
	if !strings.HasPrefix(body[2]["text"].(string), "• ") {
		t.Fatalf("bullet %v", body[2])
	}
	if body[4]["fontType"] != "Monospace" {
		t.Fatalf("code %v", body[4])
	}
	table := body[5]
	rows := table["rows"].([]map[string]any)
	if table["firstRowAsHeader"] != true || len(rows) != 2 {
		t.Fatalf("table %v", table)
	}
	header := rows[0]["cells"].([]map[string]any)[0]["items"].([]map[string]any)[0]
	if header["text"] != "Name" || header["weight"] != "Bolder" {
		t.Fatalf("header %v", header)
	}
}

func TestTeamsFitActivity(t *testing.T) {
	short := teamsFitActivity("hello", true, teamsMaxActivityBytes)
	if short["summary"] != "hello" || short["attachments"] == nil {
		t.Fatalf("short: %v", short)
	}
	plain := teamsFitActivity("hello", false, teamsMaxActivityBytes)
	if plain["text"] != "hello" || plain["attachments"] != nil {
		t.Fatalf("plain: %v", plain)
	}
	// Many short lines inflate a card past a small cap; the text still fits.
	lines := strings.Repeat("x\n", 200)
	fitted := teamsFitActivity(lines, true, 1500)
	if fitted["attachments"] != nil || fitted["text"] != lines {
		t.Fatalf("card over the cap should post as text: %v", fitted)
	}
	// Text over the cap is cut with the marker and measured under it.
	long := strings.Repeat("y", 5000)
	cut := teamsFitActivity(long, false, 1000)
	raw, _ := json.Marshal(cut)
	if len(raw) > 1000 || !strings.HasSuffix(cut["text"].(string), teamsTruncationMarker) {
		t.Fatalf("truncation: %d bytes, text ends %q", len(raw), cut["text"].(string)[len(cut["text"].(string))-20:])
	}
}

func TestTeamsActivitySummary(t *testing.T) {
	if got := teamsActivitySummary("| **Cluster** | `x` |\n|---|---|"); got != "Cluster x" {
		t.Fatalf("got %q", got)
	}
	// Nothing but marks: the preview is the text's first line as written,
	// never a sentence the renderer composed.
	if got := teamsActivitySummary("|---|"); got != "|---|" {
		t.Fatalf("got %q", got)
	}
	if got := teamsActivitySummary("pod_name is **ready**"); got != "pod_name is ready" {
		t.Fatalf("an underscore is part of a name: %q", got)
	}
	if got := teamsActivitySummary(strings.Repeat("word ", 100)); len([]rune(got)) > teamsSummaryMax {
		t.Fatalf("summary not bounded: %d", len([]rune(got)))
	}
}

func TestTeamsRelayError(t *testing.T) {
	err := teamsRelayError("teams: relay answered 502", []byte(`{"error":"Teams operation failed","detail":"401 invalid_client AADSTS7000215: Invalid client secret provided."}`))
	if !strings.Contains(err.Error(), "Teams operation failed") || !strings.Contains(err.Error(), "AADSTS7000215") {
		t.Fatalf("the broker's error and detail missing: %v", err)
	}
	err = teamsRelayError("teams: relay answered 403", []byte(`{"error":"caller role not admitted"}`))
	if !strings.Contains(err.Error(), "caller role not admitted") {
		t.Fatalf("broker's error missing: %v", err)
	}
	if err := teamsRelayError("teams: relay answered 500", nil); err.Error() != "teams: relay answered 500" {
		t.Fatalf("bare: %v", err)
	}
}

// fakeTeamsRelay speaks the credential proxy's Teams relay: one event is
// handed out on the first pull, every later pull is empty, and every ack,
// nack and api call is recorded. A test that sets pullStatus or apiStatus
// has that route refuse instead, with apiBody as the refusal's body.
type fakeTeamsRelay struct {
	srv *httptest.Server
	mu  sync.Mutex

	event   map[string]any
	pulled  bool
	acks    []string
	apiCall []map[string]any
	// typing holds the typing-indicator posts, apart from apiCall, so a
	// test that counts the adapter's messages is not moved by them.
	typing     []map[string]any
	tokens     []string
	pullStatus int
	apiStatus  int
	apiBody    map[string]any
	// opened, when set, is the id the relay answers a Create Conversation
	// call with, in place of an activity's.
	opened string
	// members, when set, is the relay's answer to a members read.
	members map[string]any
	// membersStall, when set, holds every members read until it is closed.
	membersStall chan struct{}
	// membersHook, when set, is called with the endpoint of each members
	// read before it is answered, with mu held: it may set members.
	membersHook func(endpoint string)
	// member, when set, answers a read of one member of a conversation
	// (teams_tenant.go) by its endpoint: the status, 0 for 200, and the
	// response, which is the whole body of an answer with a status, as the
	// broker's refusal is. Unset, such a read is answered as a post is.
	member func(endpoint string) (int, map[string]any)
	// memberStall, when set, holds every such read until it is closed.
	memberStall chan struct{}
}

func newFakeTeamsRelay(t *testing.T, event map[string]any) *fakeTeamsRelay {
	f := &fakeTeamsRelay{event: event}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.tokens = append(f.tokens, strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
		var body map[string]any
		if r.Body != nil {
			_ = json.NewDecoder(r.Body).Decode(&body)
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case teamsRelayEventsPath:
			if f.pullStatus != 0 {
				w.WriteHeader(f.pullStatus)
				return
			}
			if f.pulled || f.event == nil {
				_ = json.NewEncoder(w).Encode(map[string]any{"event": nil})
				return
			}
			f.pulled = true
			_ = json.NewEncoder(w).Encode(map[string]any{"event": map[string]any{"receipt": "r-1", "event": f.event}})
		case teamsRelayAckPath:
			f.acks = append(f.acks, body["receipt"].(string))
			_ = json.NewEncoder(w).Encode(map[string]any{"settled": true})
		case teamsRelayAPIPath:
			if payload, _ := body["payload"].(map[string]any); payload["type"] == teamsTypingActivityType {
				f.typing = append(f.typing, body)
				if f.apiStatus != 0 {
					w.WriteHeader(f.apiStatus)
					_ = json.NewEncoder(w).Encode(f.apiBody)
					return
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"response": map[string]any{}})
				return
			}
			f.apiCall = append(f.apiCall, body)
			if f.apiStatus != 0 {
				w.WriteHeader(f.apiStatus)
				_ = json.NewEncoder(w).Encode(f.apiBody)
				return
			}
			if body["endpoint"] == teamsCreateConversationPath {
				_ = json.NewEncoder(w).Encode(map[string]any{"response": map[string]any{"id": f.opened}})
				return
			}
			if endpoint, _ := body["endpoint"].(string); strings.Contains(endpoint, teamsMemberSegment) {
				if stall := f.memberStall; stall != nil {
					f.mu.Unlock()
					<-stall
					f.mu.Lock()
				}
				if f.member != nil {
					status, response := f.member(endpoint)
					if status != 0 {
						w.WriteHeader(status)
						_ = json.NewEncoder(w).Encode(response)
						return
					}
					_ = json.NewEncoder(w).Encode(map[string]any{"response": response})
					return
				}
			}
			if endpoint, _ := body["endpoint"].(string); f.membersStall != nil && strings.HasSuffix(endpoint, teamsMembersSuffix) {
				stall := f.membersStall
				f.mu.Unlock()
				<-stall
				f.mu.Lock()
			}
			if endpoint, _ := body["endpoint"].(string); f.membersHook != nil && strings.HasSuffix(endpoint, teamsMembersSuffix) {
				f.membersHook(endpoint)
			}
			if endpoint, _ := body["endpoint"].(string); f.members != nil && strings.HasSuffix(endpoint, teamsMembersSuffix) {
				_ = json.NewEncoder(w).Encode(map[string]any{"response": f.members})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"response": map[string]any{"id": "1794603936403-reply"}})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(f.srv.Close)
	return f
}

func TestTeamsRunPullsAcksAndHandsOver(t *testing.T) {
	event := testTeamsActivity("f:9", "<at>Kage</at> how many nodes?")
	event["timestamp"] = time.Now().Add(-1500 * time.Millisecond).UTC().Format(time.RFC3339Nano)
	relay := newFakeTeamsRelay(t, event)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	m := NewMetrics()
	a.SetMetrics(m)
	ctx, cancel := context.WithCancel(context.Background())
	got := make(chan InboundMessage, 1)
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx, func(m InboundMessage) { got <- m }) }()
	select {
	case m := <-got:
		if m.Text != "how many nodes?" || m.AuthorID != testTeamsUser || m.Conversation != "teams:"+testTeamsChannel {
			t.Fatalf("handed over: %+v", m)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no turn handed over")
	}
	// Every pull after the one that carried the activity comes back empty,
	// and each is counted: the series an idle install shows rising.
	deadline := time.Now().Add(5 * time.Second)
	for counterValue(t, m.teamsPulls.WithLabelValues(teamsPullEmpty)) < 1 {
		if time.Now().After(deadline) {
			t.Fatal("no empty pull counted")
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	if err := <-done; err == nil {
		t.Fatal("Run returned nil after cancel")
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.acks) != 1 || relay.acks[0] != "r-1" {
		t.Fatalf("acks %v", relay.acks)
	}
	for _, tok := range relay.tokens {
		if tok != "projected-token" {
			t.Fatalf("relay saw token %q", tok)
		}
	}
	// The pull that carried the activity is counted under events, and the
	// turn's lag from the activity's own timestamp is observed once.
	if got := counterValue(t, m.teamsPulls.WithLabelValues(teamsPullEvents)); got != 1 {
		t.Errorf("events pulls %v, want 1", got)
	}
	if got := counterValue(t, m.teamsEventsReceived); got != 1 {
		t.Errorf("events received %v, want 1", got)
	}
	if got := histogramCount(t, m.teamsIngressLag.WithLabelValues()); got != 1 {
		t.Errorf("ingress lag observations %d, want 1", got)
	}
}

// runTeamsOnce runs the adapter against a relay holding one activity until
// the activity is acked, and returns the turns handed over.
func runTeamsOnce(t *testing.T, event map[string]any, m *Metrics) []InboundMessage {
	t.Helper()
	relay := newFakeTeamsRelay(t, event)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.SetMetrics(m)
	ctx, cancel := context.WithCancel(context.Background())
	var mu sync.Mutex
	var turns []InboundMessage
	done := make(chan error, 1)
	go func() {
		done <- a.Run(ctx, func(msg InboundMessage) {
			mu.Lock()
			defer mu.Unlock()
			turns = append(turns, msg)
		})
	}()
	// An empty pull after the activity's means the activity was acked and
	// either handed over or passed by.
	deadline := time.Now().Add(5 * time.Second)
	for counterValue(t, m.teamsPulls.WithLabelValues(teamsPullEmpty)) < 1 {
		if time.Now().After(deadline) {
			t.Fatal("the activity was never passed")
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	return turns
}

// The lag is a turn's: an activity the adapter does not take as a turn is
// not observed, whatever its timestamp.
func TestTeamsIngressLagSkipsAnActivityThatIsNotATurn(t *testing.T) {
	event := testTeamsActivity("f:10", "<at>Kage</at> hi")
	event["type"] = "conversationUpdate"
	event["timestamp"] = time.Now().Add(-time.Second).UTC().Format(time.RFC3339Nano)
	m := NewMetrics()
	if turns := runTeamsOnce(t, event, m); len(turns) != 0 {
		t.Fatalf("a conversationUpdate was handed over: %+v", turns)
	}
	if got := histogramCount(t, m.teamsIngressLag.WithLabelValues()); got != 0 {
		t.Errorf("ingress lag observations %d, want 0", got)
	}
}

// The timestamp is telemetry only: one that is not a string is not observed
// and the message is still a turn.
func TestTeamsATimestampOfAnotherTypeStillHandsTheTurnOver(t *testing.T) {
	event := testTeamsActivity("f:11", "<at>Kage</at> how many nodes?")
	event["timestamp"] = 1794603936
	m := NewMetrics()
	turns := runTeamsOnce(t, event, m)
	if len(turns) != 1 || turns[0].Text != "how many nodes?" {
		t.Fatalf("handed over: %+v", turns)
	}
	if got := histogramCount(t, m.teamsIngressLag.WithLabelValues()); got != 0 {
		t.Errorf("ingress lag observations %d, want 0", got)
	}
}

func TestTeamsPostIsTimedUnderTheCreateOperation(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	m := NewMetrics()
	a.SetMetrics(m)
	if _, err := a.Post("teams:"+testTeamsChannel, "hello"); err != nil {
		t.Fatal(err)
	}
	if err := a.Edit("teams:"+testTeamsChannel, "1794603936403-reply", "hello again"); err != nil {
		t.Fatal(err)
	}
	if got := histogramCount(t, m.teamsAPIDuration.WithLabelValues(teamsAPIMethodCreate, teamsCallOK)); got != 1 {
		t.Errorf("create ok observations %d, want 1", got)
	}
	if got := histogramCount(t, m.teamsAPIDuration.WithLabelValues(teamsAPIMethodUpdate, teamsCallOK)); got != 1 {
		t.Errorf("update ok observations %d, want 1", got)
	}
}

// A 429 Microsoft answered reaches the gateway as the broker's 502 with the
// status under teams.status; through Post it reads rate_limited and counts,
// while a 429 the broker answered itself is an error and does not.
func TestTeamsPostReadsMicrosofts429ThroughTheBroker(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.apiStatus = http.StatusBadGateway
	relay.apiBody = map[string]any{"error": "upstream", "teams": map[string]any{"status": 429}}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	m := NewMetrics()
	a.SetMetrics(m)
	if _, err := a.Post("teams:"+testTeamsChannel, "hello"); err == nil {
		t.Fatal("a post Microsoft refused 429 succeeded")
	}
	if got := counterValue(t, m.teamsRateLimited.WithLabelValues(teamsAPIMethodCreate)); got != 1 {
		t.Errorf("rate-limited creates = %v, want 1", got)
	}
	if got := histogramCount(t, m.teamsAPIDuration.WithLabelValues(teamsAPIMethodCreate, teamsCallRateLimited)); got != 1 {
		t.Errorf("create/rate_limited observations = %d, want 1", got)
	}

	relay.mu.Lock()
	relay.apiStatus = http.StatusTooManyRequests
	relay.apiBody = map[string]any{"error": "slow down"}
	relay.mu.Unlock()
	if err := a.Edit("teams:"+testTeamsChannel, "1794603936403-reply", "hello again"); err == nil {
		t.Fatal("an edit the broker refused 429 succeeded")
	}
	if got := counterValue(t, m.teamsRateLimited.WithLabelValues(teamsAPIMethodUpdate)); got != 0 {
		t.Errorf("rate-limited updates = %v, want 0", got)
	}
	if got := histogramCount(t, m.teamsAPIDuration.WithLabelValues(teamsAPIMethodUpdate, teamsCallError)); got != 1 {
		t.Errorf("update/error observations = %d, want 1", got)
	}
}

// A pull the broker refuses counts under failed and the loop keeps going.
func TestTeamsRunCountsARefusedPullAsFailed(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.pullStatus = http.StatusInternalServerError
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	m := NewMetrics()
	a.SetMetrics(m)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx, func(InboundMessage) { t.Error("a refused pull handed over a turn") }) }()
	deadline := time.Now().Add(5 * time.Second)
	for counterValue(t, m.teamsPulls.WithLabelValues(teamsPullFailed)) < 1 {
		if time.Now().After(deadline) {
			t.Fatal("no failed pull counted")
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	if err := <-done; err == nil {
		t.Fatal("Run returned nil after cancel")
	}
	if got := counterValue(t, m.teamsPulls.WithLabelValues(teamsPullEvents)); got != 0 {
		t.Errorf("events pulls %v, want 0", got)
	}
}

func TestTeamsPostRepliesThroughTheRelay(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	// The conversation's regional serviceUrl, learned from an inbound
	// activity, is where the reply goes; an unknown conversation uses the
	// global default.
	a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hi")))
	id, err := a.Post("teams:"+testTeamsChannel, "| a | b |\n|---|---|\n| 1 | 2 |")
	if err != nil || id != "1794603936403-reply" {
		t.Fatalf("post: %v %q", err, id)
	}
	if _, err := a.Post("teams:"+testTeamsDM, "hello"); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Post("slack:C1", "hello"); err == nil {
		t.Fatal("another backend's key accepted")
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 2 {
		t.Fatalf("api calls %d", len(relay.apiCall))
	}
	first := relay.apiCall[0]
	if first["serviceUrl"] != testTeamsServiceCA || first["method"] != "POST" ||
		first["endpoint"] != "v3/conversations/"+testTeamsChannel+"/activities" {
		t.Fatalf("first call %v", first)
	}
	payload := first["payload"].(map[string]any)
	if payload["attachments"] == nil || payload["summary"] == nil {
		t.Fatalf("not a card activity: %v", payload)
	}
	if relay.apiCall[1]["serviceUrl"] != teamsDefaultServiceURL {
		t.Fatalf("unknown conversation did not use the default serviceUrl: %v", relay.apiCall[1]["serviceUrl"])
	}
}

func TestTeamsEditUpdatesTheActivityThroughTheRelay(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	if err := a.Edit("teams:"+testTeamsChannel, "1794603936403-reply", "⏳ **running** step 2 of 3"); err != nil {
		t.Fatal(err)
	}
	if err := a.Edit("teams:"+testTeamsChannel, "", "x"); err == nil {
		t.Fatal("an edit naming no activity was sent")
	}
	if err := a.Edit("slack:C1", "m", "x"); err == nil {
		t.Fatal("another backend's key accepted")
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 1 {
		t.Fatalf("api calls %d", len(relay.apiCall))
	}
	call := relay.apiCall[0]
	if call["method"] != "PUT" || call["endpoint"] != "v3/conversations/"+testTeamsChannel+"/activities/1794603936403-reply" {
		t.Fatalf("update call %v", call)
	}
	if payload := call["payload"].(map[string]any); payload["id"] != "1794603936403-reply" || payload["attachments"] == nil {
		t.Fatalf("update payload %v", payload)
	}
}

// Roster reads the conversation's members with one GET on the paged members
// path and no payload, and names each as an inbound message would name its
// author: the Entra object id, or the Bot Framework id when the allowlist
// names that one or the member has no other. The bot and a member with no
// id are left out.
func TestTeamsRosterReadsTheConversationMembers(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{
		"members": []map[string]any{
			{"id": "29:1abc", "aadObjectId": testTeamsUser},
			{"id": "29:2def", "aadObjectId": "9b2f0c1e-7a44-4a53-9d0b-3a1c2e4f5a6b"},
			{"id": "29:3ghi"},
			{"id": testTeamsBot},
			{"id": testTeamsBot, "aadObjectId": "6736b7e8-31ec-41b1-816f-8abb333b26cb"},
			{},
		},
		"more": false,
	}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.SetAllowedUsers([]string{"29:2def"}, false)
	a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hello")))
	ids, complete, err := a.Roster(teamsConversationID(testTeamsDM))
	if err != nil || !complete {
		t.Fatalf("roster: %v complete=%v err=%v", ids, complete, err)
	}
	if want := []string{testTeamsUser, "29:2def", "29:3ghi"}; !slices.Equal(ids, want) {
		t.Fatalf("roster %v, want %v", ids, want)
	}
	// The author of an inbound message is in the roster under the same id.
	msg, _ := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:2", "<at>Kage</at> hello")))
	if !slices.Contains(ids, msg.AuthorID) {
		t.Fatalf("author %q is not in the roster %v", msg.AuthorID, ids)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 1 {
		t.Fatalf("api calls %d", len(relay.apiCall))
	}
	call := relay.apiCall[0]
	if call["method"] != http.MethodGet || call["endpoint"] != "v3/conversations/"+testTeamsDM+"/pagedmembers" ||
		call["serviceUrl"] != teamsDefaultServiceURL {
		t.Fatalf("members call %v", call)
	}
	if _, sent := call["payload"]; sent || len(call) != 3 {
		t.Fatalf("members call carries more than its address: %v", call)
	}
}

// A further page at Microsoft makes the roster incomplete: one page is read.
func TestTeamsRosterIsIncompleteWhenThereAreMoreMembers(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{"members": []map[string]any{{"id": "29:1abc", "aadObjectId": testTeamsUser}}, "more": true}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	ids, complete, err := a.Roster(teamsConversationID(testTeamsDM))
	if err != nil || complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("roster: %v complete=%v err=%v", ids, complete, err)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 1 {
		t.Fatalf("api calls %d, want one page read", len(relay.apiCall))
	}
}

// A relay answer that names members and carries no more flag is not known to
// be the whole list: the members are returned and the roster is incomplete.
func TestTeamsRosterWithoutTheMoreFlagIsIncomplete(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{"members": []map[string]any{{"id": "29:1abc", "aadObjectId": testTeamsUser}}}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	ids, complete, err := a.Roster(teamsConversationID(testTeamsDM))
	if err != nil || complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("roster: %v complete=%v err=%v", ids, complete, err)
	}
}

// A channel thread's key names the channel's members: the thread token is
// not in the path, and the call goes to the service URL the thread's
// activities named.
func TestTeamsRosterOfAChannelThreadReadsTheChannel(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{"members": []map[string]any{{"id": "29:1abc", "aadObjectId": testTeamsUser}}, "more": false}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hello")))
	ids, complete, err := a.Roster(teamsConversationID(testTeamsChannel))
	if err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("roster: %v complete=%v err=%v", ids, complete, err)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	call := relay.apiCall[0]
	if call["endpoint"] != "v3/conversations/19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2/pagedmembers" {
		t.Fatalf("members endpoint %v", call["endpoint"])
	}
	if call["serviceUrl"] != testTeamsServiceCA {
		t.Fatalf("members call went to %v", call["serviceUrl"])
	}
}

// A thread suffix in Microsoft's other spelling (";messageId=") is cut like
// Bot Framework's: the members read goes to the channel's id.
func TestTeamsRosterCutsAThreadSuffixInAnySpelling(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{"members": []map[string]any{{"id": "29:1abc", "aadObjectId": testTeamsUser}}, "more": false}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	ids, complete, err := a.Roster(teamsConversationID(testTeamsChannelID + ";messageId=1794603936403"))
	if err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("roster: %v complete=%v err=%v", ids, complete, err)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 1 || relay.apiCall[0]["endpoint"] != "v3/conversations/"+testTeamsChannelID+"/pagedmembers" {
		t.Fatalf("members calls %v, want one on the channel", relay.apiCall)
	}
}

// teamsThreadTokenIndex answers where the first thread suffix starts, in any
// spelling, as an index into the id itself: "İ" (U+0130) is two bytes and
// its lower case is one, so an index into a lowered copy cuts one byte short.
func TestTeamsThreadTokenIndex(t *testing.T) {
	for _, tc := range []struct {
		name, id string
		want     int
		head     string
	}{
		{name: "no marker", id: "19:abc@thread.tacv2", want: -1},
		{name: "empty id", id: "", want: -1},
		{name: "lower-case marker", id: "19:abc@thread.tacv2;messageid=17", want: 19, head: "19:abc@thread.tacv2"},
		{name: "mixed-case marker", id: "19:abc@thread.tacv2;MessageId=17", want: 19, head: "19:abc@thread.tacv2"},
		{name: "two markers", id: "19:a;messageId=1;messageid=2", want: 4, head: "19:a"},
		{name: "marker at the very end", id: "19:abc;messageid=", want: 6, head: "19:abc"},
		{name: "marker only", id: ";messageid=", want: 0, head: ""},
		{name: "a rune before the marker whose lower case is shorter", id: "19:İ@thread.tacv2;messageId=17", want: 18, head: "19:İ@thread.tacv2"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			at := teamsThreadTokenIndex(tc.id)
			if at != tc.want {
				t.Fatalf("teamsThreadTokenIndex(%q) = %d, want %d", tc.id, at, tc.want)
			}
			if at >= 0 && tc.id[:at] != tc.head {
				t.Fatalf("%q cut at %d is %q, want %q", tc.id, at, tc.id[:at], tc.head)
			}
		})
	}
}

// The relay's refusal, with Microsoft's status when it carried one, and an
// answer with no member list are errors, never an empty membership.
func TestTeamsRosterReturnsTheRelaysError(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	// No canned members: the fake answers as it does a post, with no list.
	if ids, complete, err := a.Roster(teamsConversationID(testTeamsDM)); !errors.Is(err, errTeamsRosterNoMembers) || complete || ids != nil {
		t.Fatalf("no member list: %v complete=%v err=%v", ids, complete, err)
	}
	relay.mu.Lock()
	relay.apiStatus = http.StatusBadGateway
	relay.apiBody = map[string]any{"error": "Teams operation failed", "detail": "HTTP 403: BotNotInConversationRoster", "teams": map[string]any{"status": http.StatusForbidden}}
	relay.mu.Unlock()
	ids, complete, err := a.Roster(teamsConversationID(testTeamsDM))
	var upstream *teamsUpstreamError
	if !errors.As(err, &upstream) || upstream.Status != http.StatusForbidden || complete || ids != nil {
		t.Fatalf("a refused read answered %v complete=%v err=%v", ids, complete, err)
	}
	relay.mu.Lock()
	relay.apiStatus = http.StatusBadRequest
	relay.apiBody = map[string]any{"error": "Teams relay refuses HTTP method: GET"}
	relay.mu.Unlock()
	if ids, complete, err := a.Roster(teamsConversationID(testTeamsDM)); err == nil || complete || ids != nil {
		t.Fatalf("a relay that refuses the read answered %v complete=%v err=%v", ids, complete, err)
	}
}

// A members read the relay never answers is given up at the adapter's own
// limit, long before the relay client's, so the turn it precedes goes on.
func TestTeamsRosterGivesUpOnAStalledMembersRead(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.membersStall = make(chan struct{})
	// Registered after the server's Close, so it runs first and frees the
	// stalled handler Close would otherwise wait on.
	t.Cleanup(func() { close(relay.membersStall) })
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.rosterTimeout = 50 * time.Millisecond
	start := time.Now()
	ids, complete, err := a.Roster(teamsConversationID(testTeamsDM))
	if !errors.Is(err, context.DeadlineExceeded) || complete || ids != nil {
		t.Fatalf("a stalled read answered %v complete=%v err=%v", ids, complete, err)
	}
	if took := time.Since(start); took >= teamsRosterTimeout {
		t.Fatalf("a stalled read took %v, the adapter's limit was %v", took, a.rosterTimeout)
	}
}

// teamsRosterCalls is how many calls the relay has taken.
func teamsRosterCalls(relay *fakeTeamsRelay) int {
	relay.mu.Lock()
	defer relay.mu.Unlock()
	return len(relay.apiCall)
}

// setTeamsRosterMembers has the relay answer the next members read with one
// member and the more flag.
func setTeamsRosterMembers(relay *fakeTeamsRelay, member string, more bool) {
	relay.mu.Lock()
	defer relay.mu.Unlock()
	relay.members = map[string]any{"members": []map[string]any{{"id": "29:x", "aadObjectId": member}}, "more": more}
}

// A second read of a conversation within teamsRosterCacheTTL makes no relay
// call and answers the same members and flag, though Microsoft's answer has
// changed; a read after it calls the relay again and answers the new one.
func TestTeamsRosterIsKeptForTheCacheTTL(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	setTeamsRosterMembers(relay, testTeamsUser, false)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	now := time.Now()
	a.now = func() time.Time { return now }
	key := teamsConversationID(testTeamsDM)
	if ids, complete, err := a.Roster(key); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("first read: %v complete=%v err=%v", ids, complete, err)
	}
	setTeamsRosterMembers(relay, "someone-else", true)
	now = now.Add(teamsRosterCacheTTL - time.Second)
	if ids, complete, err := a.Roster(key); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("read within the TTL: %v complete=%v err=%v", ids, complete, err)
	}
	if n := teamsRosterCalls(relay); n != 1 {
		t.Fatalf("api calls %d within the TTL, want 1", n)
	}
	now = now.Add(time.Second)
	if ids, complete, err := a.Roster(key); err != nil || complete || !slices.Equal(ids, []string{"someone-else"}) {
		t.Fatalf("read after the TTL: %v complete=%v err=%v", ids, complete, err)
	}
	if n := teamsRosterCalls(relay); n != 2 {
		t.Fatalf("api calls %d after the TTL, want 2", n)
	}
	// The new answer is kept from its own read, not from the first.
	now = now.Add(teamsRosterCacheTTL - time.Second)
	if ids, _, err := a.Roster(key); err != nil || !slices.Equal(ids, []string{"someone-else"}) || teamsRosterCalls(relay) != 2 {
		t.Fatalf("the replaced entry: %v err=%v calls=%d", ids, err, teamsRosterCalls(relay))
	}
}

// A failed read is not kept: the next read calls the relay again. It is not
// answered from an expired entry either, and it leaves another
// conversation's kept answer, and the next success, as they were.
func TestTeamsRosterDoesNotKeepAFailedRead(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	now := time.Now()
	a.now = func() time.Time { return now }
	key, other := teamsConversationID(testTeamsDM), teamsConversationID("19:meeting_abc@thread.v2")
	setTeamsRosterMembers(relay, "other-member", false)
	if _, _, err := a.Roster(other); err != nil {
		t.Fatal(err)
	}
	relay.mu.Lock()
	relay.apiStatus = http.StatusBadGateway
	relay.apiBody = map[string]any{"error": "Teams operation failed", "teams": map[string]any{"status": http.StatusForbidden}}
	relay.mu.Unlock()
	for want := 2; want <= 3; want++ {
		if ids, complete, err := a.Roster(key); err == nil || complete || ids != nil {
			t.Fatalf("a refused read answered %v complete=%v err=%v", ids, complete, err)
		}
		if n := teamsRosterCalls(relay); n != want {
			t.Fatalf("api calls %d, want %d: a failed read was kept", n, want)
		}
	}
	if ids, complete, err := a.Roster(other); err != nil || !complete || !slices.Equal(ids, []string{"other-member"}) || teamsRosterCalls(relay) != 3 {
		t.Fatalf("the other conversation after a failure: %v complete=%v err=%v calls=%d", ids, complete, err, teamsRosterCalls(relay))
	}
	relay.mu.Lock()
	relay.apiStatus = 0
	relay.mu.Unlock()
	setTeamsRosterMembers(relay, testTeamsUser, false)
	for range 2 {
		if ids, complete, err := a.Roster(key); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
			t.Fatalf("the read after the failures: %v complete=%v err=%v", ids, complete, err)
		}
	}
	if n := teamsRosterCalls(relay); n != 4 {
		t.Fatalf("api calls %d, want 4: the success after a failure was not kept", n)
	}
	// Past the TTL a failure is the answer, never the expired entry.
	now = now.Add(teamsRosterCacheTTL)
	relay.mu.Lock()
	relay.apiStatus = http.StatusBadGateway
	relay.mu.Unlock()
	if ids, complete, err := a.Roster(key); err == nil || complete || ids != nil {
		t.Fatalf("a failed read past the TTL answered %v complete=%v err=%v", ids, complete, err)
	}
}

// Two conversations are kept apart: each is read once and answered its own
// members.
func TestTeamsRosterKeepsEachConversationApart(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	key, other := teamsConversationID(testTeamsDM), teamsConversationID("19:meeting_abc@thread.v2")
	setTeamsRosterMembers(relay, testTeamsUser, false)
	if _, _, err := a.Roster(key); err != nil {
		t.Fatal(err)
	}
	setTeamsRosterMembers(relay, "other-member", true)
	if ids, complete, err := a.Roster(other); err != nil || complete || !slices.Equal(ids, []string{"other-member"}) {
		t.Fatalf("the second conversation: %v complete=%v err=%v", ids, complete, err)
	}
	if ids, complete, err := a.Roster(key); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("the first conversation again: %v complete=%v err=%v", ids, complete, err)
	}
	if n := teamsRosterCalls(relay); n != 2 {
		t.Fatalf("api calls %d, want one per conversation", n)
	}
}

// A channel's threads and the channel itself share one entry: the members
// path names the channel, so one read serves them all.
func TestTeamsRosterOfAChannelThreadSharesTheChannelsEntry(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	setTeamsRosterMembers(relay, testTeamsUser, false)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	channel, _, _ := strings.Cut(testTeamsChannel, teamsThreadToken)
	for _, conversation := range []string{testTeamsChannel, channel, channel + teamsThreadToken + "1794603999999"} {
		if ids, complete, err := a.Roster(teamsConversationID(conversation)); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
			t.Fatalf("%s: %v complete=%v err=%v", conversation, ids, complete, err)
		}
	}
	if n := teamsRosterCalls(relay); n != 1 {
		t.Fatalf("api calls %d, want one for the channel and its threads", n)
	}
}

// Each answer is the caller's own slice: writing to one, or appending to it
// as the gateway does, changes neither the kept entry nor another answer,
// the first read's included.
func TestTeamsRosterAnswersACopy(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{
		"members": []map[string]any{{"id": "29:1", "aadObjectId": "m1"}, {"id": "29:2", "aadObjectId": "m2"}, {"id": "29:3", "aadObjectId": "m3"}},
		"more":    false,
	}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	key, want := teamsConversationID(testTeamsDM), []string{"m1", "m2", "m3"}
	var held [][]string
	for read := range 3 {
		ids, _, err := a.Roster(key)
		if err != nil || !slices.Equal(ids, want) {
			t.Fatalf("read %d: %v err=%v", read, ids, err)
		}
		ids[0] = "overwritten"
		held = append(held, append(ids, fmt.Sprintf("requester-%d", read)))
	}
	for read, got := range held {
		if wantHeld := []string{"overwritten", "m2", "m3", fmt.Sprintf("requester-%d", read)}; !slices.Equal(got, wantHeld) {
			t.Fatalf("read %d's slice is %v, want %v: answers share an array", read, got, wantHeld)
		}
	}
	if n := teamsRosterCalls(relay); n != 1 {
		t.Fatalf("api calls %d, want 1", n)
	}
}

// The cache holds teamsRosterCacheCap conversations: one more evicts the
// oldest, which is read again, and the others are still answered from it.
func TestTeamsRosterCacheEvictsTheOldestConversation(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	setTeamsRosterMembers(relay, testTeamsUser, false)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	key := func(i int) string { return teamsConversationID(fmt.Sprintf("19:meeting_%d@thread.v2", i)) }
	for i := range teamsRosterCacheCap + 1 {
		if _, _, err := a.Roster(key(i)); err != nil {
			t.Fatal(err)
		}
	}
	if n := teamsRosterCalls(relay); n != teamsRosterCacheCap+1 {
		t.Fatalf("api calls %d, want %d", n, teamsRosterCacheCap+1)
	}
	a.mu.Lock()
	kept, queued := len(a.rosters), len(a.rosterOrder)
	a.mu.Unlock()
	if kept != teamsRosterCacheCap || queued != teamsRosterCacheCap {
		t.Fatalf("cache holds %d entries, %d queued, want %d", kept, queued, teamsRosterCacheCap)
	}
	if _, _, err := a.Roster(key(1)); err != nil || teamsRosterCalls(relay) != teamsRosterCacheCap+1 {
		t.Fatalf("the second-oldest was read again: err=%v calls=%d", err, teamsRosterCalls(relay))
	}
	if _, _, err := a.Roster(key(0)); err != nil || teamsRosterCalls(relay) != teamsRosterCacheCap+2 {
		t.Fatalf("the oldest was not evicted: err=%v calls=%d", err, teamsRosterCalls(relay))
	}
}

// An entry's five minutes are counted from when its read was sent, not from
// when the answer was stored: the time Microsoft took is part of its age.
func TestTeamsRosterEntryIsTimedFromWhenTheReadWasSent(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	setTeamsRosterMembers(relay, testTeamsUser, false)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	var clock sync.Mutex
	now := time.Now()
	advance := func(d time.Duration) {
		clock.Lock()
		defer clock.Unlock()
		now = now.Add(d)
	}
	a.now = func() time.Time {
		clock.Lock()
		defer clock.Unlock()
		return now
	}
	// The first read takes four seconds to answer; later ones answer at once.
	const answerTook = 4 * time.Second
	relay.mu.Lock()
	relay.membersHook = func(string) {
		relay.membersHook = nil
		advance(answerTook)
	}
	relay.mu.Unlock()
	key := teamsConversationID(testTeamsDM)
	if ids, complete, err := a.Roster(key); err != nil || !complete || !slices.Equal(ids, []string{testTeamsUser}) {
		t.Fatalf("first read: %v complete=%v err=%v", ids, complete, err)
	}
	// One second short of five minutes after the send: still kept.
	advance(teamsRosterCacheTTL - answerTook - time.Second)
	if _, _, err := a.Roster(key); err != nil || teamsRosterCalls(relay) != 1 {
		t.Fatalf("read before five minutes from the send: err=%v calls=%d, want 1", err, teamsRosterCalls(relay))
	}
	// Five minutes after the send, four seconds short of it after the store.
	advance(time.Second)
	if _, _, err := a.Roster(key); err != nil || teamsRosterCalls(relay) != 2 {
		t.Fatalf("read five minutes after the send: err=%v calls=%d, want 2: the entry was timed from its store", err, teamsRosterCalls(relay))
	}
}

// A read that names no usable member (a bot, a member with no id) is a
// successful read of nobody: it is kept, and answered again without a call.
func TestTeamsRosterKeepsAReadWithNoUsableMember(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.members = map[string]any{"members": []map[string]any{{"id": testTeamsBot}, {"id": ""}, {}}, "more": false}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	now := time.Now()
	a.now = func() time.Time { return now }
	key := teamsConversationID(testTeamsDM)
	for read := range 2 {
		if ids, complete, err := a.Roster(key); err != nil || !complete || len(ids) != 0 {
			t.Fatalf("read %d: %v complete=%v err=%v", read, ids, complete, err)
		}
		if n := teamsRosterCalls(relay); n != 1 {
			t.Fatalf("api calls %d after read %d, want 1", n, read)
		}
		now = now.Add(teamsRosterCacheTTL - time.Second)
	}
}

// Many goroutines read several conversations on one adapter at once: each
// is answered its own conversation's members (run under -race, this covers
// the entry map and its eviction queue).
func TestTeamsRosterIsSafeFromManyGoroutines(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.membersHook = func(endpoint string) {
		relay.members = map[string]any{"members": []map[string]any{{"id": "29:x", "aadObjectId": "member-of-" + endpoint}}, "more": false}
	}
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	const goroutines, conversations, rounds = 16, 4, 3
	var wg sync.WaitGroup
	for g := range goroutines {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range rounds * conversations {
				conv := fmt.Sprintf("19:meeting_%d@thread.v2", (g+i)%conversations)
				want := []string{"member-of-" + teamsConversationsPath + conv + teamsMembersSuffix}
				if ids, complete, err := a.Roster(teamsConversationID(conv)); err != nil || !complete || !slices.Equal(ids, want) {
					t.Errorf("goroutine %d, %s: %v complete=%v err=%v, want %v", g, conv, ids, complete, err, want)
				}
			}
		}()
	}
	wg.Wait()
}

// A key that names no Teams conversation is refused before any call.
func TestTeamsRosterRefusesAKeyThatIsNotATeamsConversation(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	for _, key := range []string{"slack:C1/100.1", "teams:", "teams:x", "teams:19:abc/pagedmembers", "teams:;messageid=1", testTeamsDM} {
		if ids, complete, err := a.Roster(key); err == nil || complete || ids != nil {
			t.Errorf("key %q: %v complete=%v err=%v", key, ids, complete, err)
		}
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 0 {
		t.Fatalf("%d calls for keys that are not Teams conversations", len(relay.apiCall))
	}
}

func TestTeamsBackendIsArmedByTheRelayURL(t *testing.T) {
	cfg := &Config{TeamsRelayURL: "http://relay"}
	backends := cfg.Backends()
	if len(backends) != 1 || backends[0] != BackendTeams {
		t.Fatalf("backends %v", backends)
	}
	if !knownBackendName(teamsBackend) {
		t.Fatal("teams is not a known backend name")
	}
	if metricsBackendPlatforms[teamsBackend] != platformTeams {
		t.Fatal("teams has no platform label")
	}
}

func TestTeamsAllowlistAdmitsEitherID(t *testing.T) {
	// Allow-all reads the sender's member record (teams_tenant.go).
	relay := newFakeTeamsRelay(t, nil)
	relay.member = teamsMemberOfTenant(true)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	act := func(id string) *teamsActivity {
		return decodeTeamsActivity(t, testTeamsActivity(id, "<at>Kage</at> hi"))
	}
	// No list: the object id is the author (the gateway refuses it).
	if msg, _ := a.classify(act("f:1")); msg.AuthorID != testTeamsUser {
		t.Fatalf("no list: author %q", msg.AuthorID)
	}
	// Listed by the object id, in another case: the object id.
	a.SetAllowedUsers([]string{strings.ToUpper(testTeamsUser)}, false)
	if msg, _ := a.classify(act("f:2")); msg.AuthorID != testTeamsUser {
		t.Fatalf("aad listed: author %q", msg.AuthorID)
	}
	// Listed by the Bot Framework id only: that id is handed over, so the
	// gateway's check against the same list admits the sender.
	a.SetAllowedUsers([]string{"29:1abc"}, false)
	if msg, _ := a.classify(act("f:3")); msg.AuthorID != "29:1abc" {
		t.Fatalf("bf id listed: author %q", msg.AuthorID)
	}
	// Allow-all: the object id.
	a.SetAllowedUsers(nil, true)
	if msg, _ := a.classify(act("f:4")); msg.AuthorID != testTeamsUser {
		t.Fatalf("allow-all: author %q", msg.AuthorID)
	}
	// A sender with no object id is keyed on the Bot Framework id.
	m := testTeamsActivity("f:5", "<at>Kage</at> hi")
	m["from"] = map[string]any{"id": "29:guest"}
	if msg, _ := a.classify(decodeTeamsActivity(t, m)); msg.AuthorID != "29:guest" {
		t.Fatalf("no aad: author %q", msg.AuthorID)
	}
}

// TestTeamsPrincipalFollowsTheAllowlist: the gateway's verification of a
// Teams sender (resolvePrincipal) is the allowlist alone, compared
// lowercased, with allow-all admitting anyone; a sender off the list has no
// principal and is refused before any session is touched.
func TestTeamsPrincipalFollowsTheAllowlist(t *testing.T) {
	build := func(allowed []string, allowAll bool) *Gateway {
		t.Helper()
		g, err := New(Options{
			Client:  &lib.Client{},
			Adapter: newFakeAdapter(),
			Backend: teamsBackend,
			Config: &Config{
				NATSURL:            "nats://127.0.0.1:4222",
				TeamsRelayURL:      "http://relay.invalid",
				TeamsAllowedUsers:  allowed,
				TeamsAllowAllUsers: allowAll,
				DefaultAddressee:   "platform",
				AttributionSalt:    []byte("test-salt"),
			},
		})
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		return g
	}
	g := build([]string{strings.ToUpper(testTeamsUser), " 29:1abc "}, false)
	if got := g.resolvePrincipal(teamsBackend, testTeamsUser); got != testTeamsUser {
		t.Fatalf("listed object id resolved to %q", got)
	}
	if got := g.resolvePrincipal(teamsBackend, "29:1ABC"); got != "29:1ABC" {
		t.Fatalf("listed Bot Framework id resolved to %q", got)
	}
	if got := g.resolvePrincipal(teamsBackend, "29:guest"); got != "" {
		t.Fatalf("an unlisted sender resolved to %q", got)
	}
	if got := build(nil, false).resolvePrincipal(teamsBackend, testTeamsUser); got != "" {
		t.Fatalf("an empty list with allow-all off resolved %q", got)
	}
	if got := build(nil, true).resolvePrincipal(teamsBackend, "29:guest"); got != "29:guest" {
		t.Fatalf("allow-all resolved %q", got)
	}
}

func TestTeamsNotifyRoutePostsIntoTheConversation(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	home := "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2"
	n, err := NewTeamsNotifier(a, home, nil)
	if err != nil {
		t.Fatal(err)
	}
	if n.subject != "chat.notify.teams" || n.convPrefix != "teams:" {
		t.Fatalf("notifier %q %q", n.subject, n.convPrefix)
	}
	if _, err := NewTeamsNotifier(a, "not a conversation id", nil); err == nil {
		t.Fatal("a home with whitespace accepted")
	}
	// The home must be a Teams conversation id: another backend's key or a
	// URL is refused at start, not at every post.
	for _, bad := range []string{"spaces/AAA", "C0123ABCD", "https://teams.microsoft.com/l/channel/x", "gchat:spaces/AAA", "19:", "a:", "19:abc@thread.tacv2/General?groupId=1", "19:a\u00a0b@thread.tacv2", `19:abc\x@thread.tacv2`, home + ";messageid=1794603936403", home + ";messageId=1794603936403"} {
		if _, err := NewTeamsNotifier(a, bad, nil); err == nil {
			t.Fatalf("home %q accepted", bad)
		}
	}
	for _, good := range []string{home, "19:abc@thread.v2", testTeamsDM} {
		if _, err := NewTeamsNotifier(a, good, nil); err != nil {
			t.Fatalf("home %q refused: %v", good, err)
		}
	}
	if !teamsThreadInHome(home+";messageid=1794603936403", home) || teamsThreadInHome("a:other", home) || !teamsThreadInHome(home, home) {
		t.Fatal("thread-in-home rule")
	}
	// The shape is checked where the request arrives: a padded, malformed
	// or doubled suffix, or a thread suffix on a chat Teams does not
	// thread, is refused rather than queued and keyed wrong.
	for _, bad := range []struct{ thread, home string }{
		{home + ";messageid=123 ", home},
		{home + ";messageid=1 2", home},
		{home + ";messageid=123/../x", home},
		{home + ";messageid=123;messageid=4", home},
		{testTeamsDM + ";messageid=123", testTeamsDM},
		{"19:group@thread.v2;messageid=123", "19:group@thread.v2"},
	} {
		if teamsThreadInHome(bad.thread, bad.home) {
			t.Fatalf("thread %q accepted in home %q", bad.thread, bad.home)
		}
	}
	// A top-level home post in a channel lands in the thread it starts, so
	// later chunks and a person's reply key that thread; a thread post lands
	// in its thread.
	message, landed, err := a.PostNotify(home, "", "fleet audit done")
	if err != nil || message == "" || landed != home+";messageid="+message {
		t.Fatalf("home post: %v %q %q", err, message, landed)
	}
	if !teamsThreadInHome(landed, home) {
		t.Fatalf("the notifier would refuse where the home post landed: %q", landed)
	}
	// A personal chat is not threaded: the post lands in the chat itself.
	_, landed, err = a.PostNotify(testTeamsDM, "", "a word in the chat")
	if err != nil || landed != testTeamsDM {
		t.Fatalf("dm post: %v %q", err, landed)
	}
	_, landed, err = a.PostNotify(home, home+";messageid=1794603936403", "and the thread")
	if err != nil || landed != home+";messageid=1794603936403" {
		t.Fatalf("thread post: %v %q", err, landed)
	}
	// A home that is itself a thread, and a group chat (not threaded): the
	// post lands where it was sent, with no second suffix.
	_, landed, err = a.PostNotify(home+";messageid=1794603936403", "", "into the thread home")
	if err != nil || landed != home+";messageid=1794603936403" {
		t.Fatalf("thread-home post: %v %q", err, landed)
	}
	_, landed, err = a.PostNotify("19:groupchat@thread.v2", "", "in the group chat")
	if err != nil || landed != "19:groupchat@thread.v2" {
		t.Fatalf("group chat post: %v %q", err, landed)
	}
	relay.mu.Lock()
	defer relay.mu.Unlock()
	if len(relay.apiCall) != 5 || relay.apiCall[2]["endpoint"] != "v3/conversations/"+home+";messageid=1794603936403/activities" {
		t.Fatalf("api calls %v", relay.apiCall)
	}
}

// The Teams adapter takes a fitting direct answer whole on the task's line
// and names a piece size far above Discord's, under its activity cap.
func TestTeamsAnswersWholeOnTheLineWithItsOwnPieceSize(t *testing.T) {
	a := &TeamsAdapter{}
	if !a.AnswersWholeOnLine("teams:19:abc@thread.tacv2") || !a.AnswersOnLine("teams:a:1") {
		t.Fatal("want the whole answer on the line for every Teams conversation")
	}
	if got := a.PieceSize("teams:19:abc@thread.tacv2"); got != teamsPieceBytes || got <= discordChunk || got >= teamsMaxActivityBytes {
		t.Fatalf("PieceSize = %d, want %d: above discordChunk (%d), under the activity cap (%d)", got, teamsPieceBytes, discordChunk, teamsMaxActivityBytes)
	}
	var _ WholeLineAnswerer = a
	var _ PieceSizer = a
}

// Fences follow CommonMark: an info-string fence inside an open block is
// content, not its close, and a four-backtick block ends only on four.
func TestTeamsCardFencesNestAndCloseOnTheirOwnLength(t *testing.T) {
	body := func(text string) []map[string]any {
		b, _ := teamsMarkdownToCard(text)["body"].([]map[string]any)
		return b
	}
	// An info-string fence inside the block does not close it: the table
	// lines stay code, one monospace block, no Table.
	if b := body("```\n```yaml\n| a | b |\n|--|--|\n```\nafter"); len(b) != 2 || b[0]["fontType"] != teamsCardMonospace || !strings.Contains(b[0]["text"].(string), "| a | b |") || b[1]["text"] != "after" {
		t.Fatalf("info-string fence inside a block: %v", b)
	}
	// A four-backtick block holds a three-backtick pair as content and ends
	// on the four-backtick line.
	if b := body("````markdown\n```yaml\nk: v\n```\n````\nafter"); len(b) != 2 || b[0]["fontType"] != teamsCardMonospace || !strings.Contains(b[0]["text"].(string), "```yaml") || b[1]["text"] != "after" {
		t.Fatalf("four-backtick block: %v", b)
	}
	// A longer closing run still closes a shorter block; an inline span is
	// still no fence.
	if b := body("```\nx\n`````\nafter"); len(b) != 2 || b[0]["fontType"] != teamsCardMonospace || b[1]["text"] != "after" {
		t.Fatalf("longer closing run: %v", b)
	}
	if teamsOpensFence("```kubectl get pods```") != 0 || teamsOpensFence("```bash") != 3 || teamsOpensFence("````") != 4 || !teamsClosesFence("```", 3) || teamsClosesFence("```yaml", 3) || teamsClosesFence("```", 4) {
		t.Fatal("fence helpers")
	}
}

func TestTeamsAdapterRelayBypassesHTTPProxy(t *testing.T) {
	runWithProxyEnv(t, "TestTeamsAdapterRelayBypassesHTTPProxy", func(proxyURL string) {
		const relayBase = "http://platform-agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
		assertEnvProxyActive(t, relayBase+teamsRelayEventsPath, proxyURL)

		var relayHits atomic.Int32
		relaySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Host != "" {
				http.Error(w, "unexpected proxy request "+r.URL.String(), http.StatusBadRequest)
				return
			}
			relayHits.Add(1)
			if r.URL.Path != teamsRelayEventsPath {
				http.Error(w, "unexpected path "+r.URL.Path, http.StatusNotFound)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"event":null}`)
		}))
		defer relaySrv.Close()

		tokFile := filepath.Join(t.TempDir(), "token")
		if err := os.WriteFile(tokFile, []byte("test-projected-token"), 0o600); err != nil {
			t.Fatal(err)
		}
		a, err := NewTeamsAdapter(relayBase, tokFile, testTeamsTenant, true, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if err != nil {
			t.Fatalf("NewTeamsAdapter: %v", err)
		}
		transport, ok := a.client.Transport.(*http.Transport)
		if !ok {
			t.Fatalf("client.Transport = %T, want *http.Transport", a.client.Transport)
		}
		if transport.Proxy != nil {
			t.Fatal("client.Transport.Proxy != nil; in-cluster relay client must ignore proxy env vars")
		}
		relayAddr := relaySrv.Listener.Addr().String()
		dialer := &net.Dialer{Timeout: 5 * time.Second}
		transport.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
			if addr == "platform-agent-credential-proxy.kubeagents-system.svc.cluster.local:8765" {
				return dialer.DialContext(ctx, network, relayAddr)
			}
			return dialer.DialContext(ctx, network, addr)
		}

		env, err := a.pullEvent(context.Background())
		if err != nil {
			t.Fatalf("pullEvent failed under HTTP_PROXY: %v", err)
		}
		if env != nil {
			t.Fatalf("event = %+v, want nil", env)
		}
		if got := relayHits.Load(); got != 1 {
			t.Fatalf("relay received %d request(s), want 1", got)
		}
	})
}
