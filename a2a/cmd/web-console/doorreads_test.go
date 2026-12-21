package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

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
	id0, id1 := doorAsked.UnixMilli()*4, doorAsked.Add(time.Minute).UnixMilli()*4
	if len(got.Messages) != 3 || got.LatestID != id1+1 {
		t.Fatalf("messages = %+v latest %d; want the first turn's two and the running turn's ask", got.Messages, got.LatestID)
	}
	want := []struct {
		id      int64
		role    string
		content string
	}{{id0 + 1, "user", "how are the pods"}, {id0 + 2, "assistant", "all running"}, {id1 + 1, "user", "and the nodes"}}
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
	got = decode[sessionMessagesResponse](t, serve(srv.routes(), doorGet(fmt.Sprintf("/api/sessions/%s/messages?after=%d", defaultTestSessionID, id1+1), "Bearer tok")))
	if len(got.Messages) != 1 || got.Messages[0].ID != id1+2 || got.Messages[0].Content != "two nodes" || got.LatestID != id1+2 {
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
	at := func(m int) time.Time { return doorAsked.Add(time.Duration(m) * time.Minute) }
	msgs, latest := doorTurnMessages([]lib.ConsoleTranscriptEntry{
		{Asked: at(0), Expired: true},
		{Asked: at(1), Answer: "done", State: "completed"},
		{Asked: at(2), Ask: "x", State: "failed"},
		{Asked: at(3), Ask: "y", State: "canceled"},
		// A turn that asked for input has its answer; a stuck one before the
		// last reads as having none, and the turns after it still show.
		{Asked: at(4), Ask: "z", Answer: "which namespace?", State: "input-required"},
		{Asked: at(5), Ask: "stuck", State: "working"},
		{Asked: at(6), Ask: "kube-system", Answer: "all fine", State: "completed"},
	}, 0)
	if latest != at(6).UnixMilli()*4+2 || len(msgs) != 14 {
		t.Fatalf("latest %d, %d messages", latest, len(msgs))
	}
	for i, want := range []string{doorExpiredText, doorExpiredText, doorAskGoneText, "done", "x", "⚠️ This turn failed.", "y", "This turn was stopped.",
		"z", "which namespace?", "stuck", doorNoAnswerText, "kube-system", "all fine"} {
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

// With the door on, #scheduled is the gateway's reports: each a post titled
// by its job, with the report attached for the pane and its first line as
// the latest, and more passed on; the agent API door's sessions aren't
// listed.
func TestAChannelIsTheGatewaysReportsWithTheDoorOn(t *testing.T) {
	s := startDoorServer(t)
	var gotOp string
	var gotAsk lib.ConsoleReadAsk
	fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		gotOp, gotAsk = op, ask
		return lib.ConsoleReadAnswer{More: true, Reports: []lib.ConsoleReport{
			{JobKey: "daily-audit", TriggerName: "Daily audit", TaskID: "task-9", FinishedAt: doorAsked, State: "completed", Origin: "builtin", Text: "All clear.\nNothing changed.", Truncated: true},
		}}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
	rec := serve(srv.routes(), doorGet("/api/channels/scheduled/posts", "Bearer tok"))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	var got struct {
		Channel string          `json:"channel"`
		Posts   []recentSession `json:"posts"`
		More    bool            `json:"more"`
	}
	got = decode[struct {
		Channel string          `json:"channel"`
		Posts   []recentSession `json:"posts"`
		More    bool            `json:"more"`
	}](t, rec)
	if gotOp != lib.ConsoleReadScheduled || gotAsk.Token != "Bearer tok" {
		t.Fatalf("route got op %q ask %+v", gotOp, gotAsk)
	}
	if got.Channel != "scheduled" || !got.More || len(got.Posts) != 1 {
		t.Fatalf("answer = %+v", got)
	}
	p := got.Posts[0]
	if p.ID != "task-9" || p.Title != "Daily audit" || p.Kind != kindScheduled || p.Summary == nil || p.Summary.Latest != "All clear." ||
		p.Report == nil || p.Report.JobKey != "daily-audit" || p.Report.Text != "All clear.\nNothing changed." || !p.Report.Truncated || p.LastActive == nil {
		t.Fatalf("post = %+v report %+v summary %+v", p, p.Report, p.Summary)
	}

	if rec := serve(srv.routes(), doorGet("/api/channels/alerts/posts", "")); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "history_needs_login") {
		t.Fatalf("no login: %d %s", rec.Code, rec.Body.String())
	}
}

// With the door on, the recent list is the asker's console conversations
// from the gateway, as this console's session ids; another client's
// conversation keys are left out.
func TestTheRecentListIsTheAskersConversationsWithTheDoorOn(t *testing.T) {
	s := startDoorServer(t)
	fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op != lib.ConsoleReadConversations || ask.Token != "Bearer tok" {
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed}
		}
		return lib.ConsoleReadAnswer{Conversations: []lib.ConsoleConversation{
			{Key: "console:0123456789abcdef0123456789abcdef", LastActivity: doorAsked, Turns: 3},
			{Key: "console:mcp-tab", LastActivity: doorAsked, Turns: 1},
		}}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
	got := decode[struct {
		Sessions []recentSession `json:"sessions"`
	}](t, serve(srv.routes(), doorGet("/api/sessions/recent", "Bearer tok")))
	if len(got.Sessions) != 1 {
		t.Fatalf("sessions = %+v", got.Sessions)
	}
	g := got.Sessions[0]
	if g.ID != defaultTestSessionID || g.Kind != kindConsole || !g.Console || g.MessageCount == nil || *g.MessageCount != 3 || g.LastActive == nil {
		t.Fatalf("session = %+v", g)
	}
}

// Message ids come from each turn's asked time, so trimming the oldest turn
// doesn't move a later turn's ids below the page's mark.
func TestDoorTurnIDsHoldWhenTheOldestTurnIsTrimmed(t *testing.T) {
	entries := []lib.ConsoleTranscriptEntry{
		{Asked: doorAsked, Ask: "a", Answer: "1", State: "completed"},
		{Asked: doorAsked.Add(time.Minute), Ask: "b", Answer: "2", State: "completed"},
	}
	_, mark := doorTurnMessages(entries, 0)
	trimmed := append(entries[1:], lib.ConsoleTranscriptEntry{Asked: doorAsked.Add(2 * time.Minute), Ask: "c", Answer: "3", State: "completed"})
	msgs, _ := doorTurnMessages(trimmed, mark)
	if len(msgs) != 2 || msgs[0].Content != "c" || msgs[1].Content != "3" {
		t.Fatalf("after the oldest turn was trimmed, the new turn read as %+v", msgs)
	}
}

// With the door on and no login token, the recent list isn't asked for;
// a session id that isn't the console's own still reads from the agent API
// door's transcript, not the route.
func TestDoorRecentWithoutALoginAndANonConsoleTranscript(t *testing.T) {
	s := startDoorServer(t)
	var asked atomic.Int32
	fakeReadRoute(t, s.ClientURL(), func(string, lib.ConsoleReadAsk) lib.ConsoleReadAnswer { asked.Add(1); return lib.ConsoleReadAnswer{} })
	fake, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	if rec := serve(srv.routes(), doorGet("/api/sessions/recent", "")); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "history_needs_login") {
		t.Fatalf("no login: %d %s", rec.Code, rec.Body.String())
	}
	fake.seed("k8s-evt-0000000a", "api_server", "Triage k8s-evt-0000000a")
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
	if rec := serve(srv.routes(), doorGet("/api/sessions/k8s-evt-0000000a/transcript", "Bearer tok")); rec.Code != 200 {
		t.Fatalf("agent session transcript: %d %s", rec.Code, rec.Body.String())
	}
	if n := asked.Load(); n != 0 {
		t.Fatalf("the route was asked %d times", n)
	}
}

func TestADoorReportPostIsTitledByItsTriggerElseItsJobAndCarriesTheJobKey(t *testing.T) {
	named := doorReportPost(lib.ConsoleReport{JobKey: "job-1", TriggerName: "Weekly audit", TaskID: "t1"}, kindScheduled)
	if named.Title != "Weekly audit" || named.Report.JobKey != "job-1" {
		t.Fatalf("named: title %q jobKey %q", named.Title, named.Report.JobKey)
	}
	bare := doorReportPost(lib.ConsoleReport{JobKey: "job-2", TaskID: "t2"}, kindEventTriage)
	if bare.Title != "job-2" || bare.Report.JobKey != "job-2" {
		t.Fatalf("bare: title %q jobKey %q", bare.Title, bare.Report.JobKey)
	}
}

// With the door on, the recent list adds the install's chat conversations
// from the route's chats op (#10221), at the op's page bound: kind chat,
// the op's id, the backend as the source, the chat kind and a platform's
// direct-conversation count, merged newest first with the console's own;
// a row without a time goes last and carries none, and more is passed on.
func TestTheRecentListAddsTheInstallsChatConversationsWithTheDoorOn(t *testing.T) {
	s := startDoorServer(t)
	var mu sync.Mutex
	var chatsAsk *lib.ConsoleReadAsk
	fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		switch op {
		case lib.ConsoleReadConversations:
			return lib.ConsoleReadAnswer{Conversations: []lib.ConsoleConversation{
				{Key: "console:0123456789abcdef0123456789abcdef", LastActivity: doorAsked, Turns: 3},
			}}
		case lib.ConsoleReadChats:
			mu.Lock()
			chatsAsk = &ask
			mu.Unlock()
			return lib.ConsoleReadAnswer{More: true, Chats: []lib.ConsoleChat{
				{ID: "c-new", Backend: "slack", Kind: "group", LastActivity: doorAsked.Add(time.Hour)},
				{ID: "c-old", Backend: "gchat", Kind: "group", LastActivity: doorAsked.Add(-time.Hour)},
				{ID: "d-slack", Backend: "slack", Kind: "dm", Count: 4, LastActivity: doorAsked.Add(-2 * time.Hour)},
				{ID: "d-teams", Backend: "teams", Kind: "dm", Count: 2},
			}}
		}
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
	rec := serve(srv.routes(), doorGet("/api/sessions/recent", "Bearer tok"))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	got := decode[struct {
		Sessions  []recentSession `json:"sessions"`
		ChatsMore bool            `json:"chats_more"`
	}](t, rec)
	mu.Lock()
	ask := chatsAsk
	mu.Unlock()
	if ask == nil || ask.Token != "Bearer tok" || ask.Limit != lib.ConsoleReadListMax || ask.Conversation != "" {
		t.Fatalf("chats ask = %+v", ask)
	}
	var ids []string
	for _, g := range got.Sessions {
		ids = append(ids, g.ID)
	}
	if strings.Join(ids, ",") != "c-new,"+defaultTestSessionID+",c-old,d-slack,d-teams" || !got.ChatsMore {
		t.Fatalf("rows = %v more %v", ids, got.ChatsMore)
	}
	c := got.Sessions[0]
	if c.Kind != kindChat || c.Console || c.Source != "slack" || c.ChatKind != "group" || c.Title != "" || c.ChatCount != 0 ||
		c.LastActive == nil || *c.LastActive != float64(doorAsked.Add(time.Hour).Unix()) || c.MessageCount != nil || c.Report != nil {
		t.Fatalf("channel row = %+v", c)
	}
	if d := got.Sessions[3]; d.Kind != kindChat || d.ChatKind != "dm" || d.ChatCount != 4 || d.Source != "slack" || d.LastActive == nil {
		t.Fatalf("direct row = %+v", d)
	}
	if d := got.Sessions[4]; d.ChatKind != "dm" || d.ChatCount != 2 || d.LastActive != nil {
		t.Fatalf("direct row without a time = %+v", d)
	}
	if strings.Contains(rec.Body.String(), "0001-01-01") {
		t.Fatalf("a zero time reached the page: %s", rec.Body.String())
	}
}

// A chats read that fails, refused, unavailable or unanswered, leaves the
// recent list the asker's console conversations, with no chat rows and no
// error.
func TestAFailedChatsReadKeepsTheConsoleConversations(t *testing.T) {
	conversations := lib.ConsoleReadAnswer{Conversations: []lib.ConsoleConversation{
		{Key: "console:0123456789abcdef0123456789abcdef", LastActivity: doorAsked, Turns: 1},
	}}
	check := func(t *testing.T, srv *server) {
		t.Helper()
		rec := serve(srv.routes(), doorGet("/api/sessions/recent", "Bearer tok"))
		if rec.Code != 200 {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		got := decode[struct {
			Sessions []recentSession `json:"sessions"`
		}](t, rec)
		if len(got.Sessions) != 1 || got.Sessions[0].ID != defaultTestSessionID || strings.Contains(rec.Body.String(), "chats_more") {
			t.Fatalf("body = %s", rec.Body.String())
		}
	}
	for _, code := range []lib.ConsoleReadCode{lib.ConsoleReadUnavailable, lib.ConsoleReadRefused, lib.ConsoleReadUnchecked} {
		t.Run(string(code), func(t *testing.T) {
			s := startDoorServer(t)
			fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
				if op == lib.ConsoleReadChats {
					return lib.ConsoleReadAnswer{Code: code}
				}
				return conversations
			})
			_, srv := setupServer(t)
			srv.door = testDoor(t, s.ClientURL())
			srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
			check(t, srv)
		})
	}
	t.Run("unanswered", func(t *testing.T) {
		// A gateway older than the op drops the chats ask.
		saved := doorChatsReadTimeout
		doorChatsReadTimeout = 200 * time.Millisecond
		t.Cleanup(func() { doorChatsReadTimeout = saved })
		s := startDoorServer(t)
		nc, err := nats.Connect(s.ClientURL())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(nc.Close)
		data, _ := json.Marshal(conversations)
		if _, err := nc.Subscribe(lib.ConsoleReadPrefix+lib.ConsoleReadConversations, func(m *nats.Msg) { _ = nc.Publish(m.Reply, data) }); err != nil {
			t.Fatal(err)
		}
		_ = nc.Flush()
		_, srv := setupServer(t)
		srv.door = testDoor(t, s.ClientURL())
		srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
		check(t, srv)
	})
}

// With the door off, the recent list is still the agent API door's, chat
// sessions included as it lists them, and the route isn't asked.
func TestTheRecentListWithTheDoorOffIsUnchanged(t *testing.T) {
	s := startDoorServer(t)
	var asked atomic.Int32
	fakeReadRoute(t, s.ClientURL(), func(string, lib.ConsoleReadAsk) lib.ConsoleReadAnswer { asked.Add(1); return lib.ConsoleReadAnswer{} })
	fake, srv := setupServer(t)
	fake.seed("20260101_x", "slack", "Why is web-7 crashlooping?")
	rec := serve(srv.routes(), doorGet("/api/sessions/recent", "Bearer tok"))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	got := decode[struct {
		Sessions []recentSession `json:"sessions"`
	}](t, rec)
	var chat *recentSession
	for i := range got.Sessions {
		if got.Sessions[i].ID == "20260101_x" {
			chat = &got.Sessions[i]
		}
	}
	if chat == nil || chat.Kind != kindChat || chat.Title != "Why is web-7 crashlooping?" || chat.ChatKind != "" ||
		strings.Contains(rec.Body.String(), "chat_kind") || strings.Contains(rec.Body.String(), "chats_more") {
		t.Fatalf("body = %s", rec.Body.String())
	}
	if n := asked.Load(); n != 0 {
		t.Fatalf("the route was asked %d times", n)
	}
}

// chatPageStubs is enough DOM for the Chat section's functions.
const chatPageStubs = `
const els = {};
const $ = (id) => (els[id] = els[id] || { hidden: true, innerHTML: "" });
`

// The page labels a gateway chat row by its title, else its platform and
// kind; a platform's direct conversations read as a count and the latest
// hour, or the count alone with no time. A row from the agent API door
// keeps its title.
func TestThePageLabelsChatRows(t *testing.T) {
	at := float64(doorAsked.Unix())
	script := pageJS(t, "CHAT_PLATFORMS", "chatRowLabel") + fmt.Sprintf(`
const at = %v;
const hour = new Date(at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const out = [
  chatRowLabel({ kind: "chat", source: "slack", chat_kind: "group", title: "", last_active: at }),
  chatRowLabel({ kind: "chat", source: "gchat", chat_kind: "group", last_active: at }),
  chatRowLabel({ kind: "chat", source: "slack", chat_kind: "group", title: "#ops" }),
  chatRowLabel({ kind: "chat", source: "teams", chat_kind: "dm", chat_count: 3, last_active: at }) === "Teams: 3 direct conversations, latest at " + hour,
  chatRowLabel({ kind: "chat", source: "discord", chat_kind: "dm", chat_count: 1 }),
  chatRowLabel({ kind: "chat", source: "slack", chat_kind: "dm", last_active: at }),
  chatRowLabel({ kind: "chat", source: "slack", title: "Why is web-7 crashlooping?" }),
  chatRowLabel({ kind: "chat", source: "slack" }),
];
console.log(JSON.stringify(out));`, at)
	want := `["Slack channel","Google Chat space","#ops",true,"Discord: 1 direct conversation","Slack direct conversation","Why is web-7 crashlooping?","Chat session"]`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}

// With the door on, the page puts chat rows in the Chat section as rows
// that don't open: no link, no click handler, no session id to open, so no
// transcript read starts from one. The console's own conversations go to
// the thread list as before. A failed list leaves the section empty and
// hidden, and the console rows are untouched.
func TestThePageListsChatRowsThatDoNotOpen(t *testing.T) {
	script := chatPageStubs + pageJS(t, "escapeHtml", "relativeTime", "CHAT_PLATFORMS", "chatRowLabel", "renderChatList", "fetchChatList") + `
let merged = null;
const mergeRecentConversations = (s) => { merged = s; };
const gatewayDoor = () => true;
const readBody = async (r) => r.body;
const fetched = [];
let answer;
const fetch = async (url) => { fetched.push(url); return answer; };
(async () => {
  const at = Date.now() / 1000 - 120;
  answer = { ok: true, status: 200, body: { chats_more: true, sessions: [
    { id: "web-console-0123456789abcdef0123456789abcdef", kind: "console", console: true, last_active: at },
    { id: "c-1", kind: "chat", source: "slack", chat_kind: "group", last_active: at },
    { id: "d-1", kind: "chat", source: "slack", chat_kind: "dm", chat_count: 2 },
    { id: "d-2", kind: "chat", source: "gchat", chat_kind: "dm", chat_count: 4, last_active: Date.now() / 1000 - 5 * 86400 },
  ] } };
  await fetchChatList();
  const html = $("chat-list").innerHTML;
  const out = [
    merged.length, $("chat-section").hidden,
    (html.match(/class="rail-item static"/g) || []).length,
    /<a\b|onclick|data-id|href|c-1|d-1/.test(html),
    html.includes("Slack channel"), html.includes("Slack: 2 direct conversations"),
    html.includes("2 min ago"), html.includes("Older chat conversations"),
    // A direct row shows how old its latest hour is, so one five days
    // old doesn't read as today.
    html.includes("5 d ago"),
  ];
  answer = { ok: false, status: 503, body: { error: "gateway_unavailable" } };
  merged = null;
  await fetchChatList();
  out.push(merged === null, $("chat-section").hidden, $("chat-list").innerHTML === "", fetched.every((u) => u === "/api/sessions/recent"));
  console.log(JSON.stringify(out));
})();`
	want := `[4,false,3,false,true,true,true,true,true,true,true,true,true]`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}

// With the door off, the Chat section is the agent API door's chat
// sessions by title, as before.
func TestThePageChatSectionWithTheDoorOffIsUnchanged(t *testing.T) {
	script := chatPageStubs + pageJS(t, "escapeHtml", "relativeTime", "CHAT_PLATFORMS", "chatRowLabel", "renderChatList", "fetchChatList") + `
const mergeRecentConversations = () => { throw new Error("merged with the door off"); };
const gatewayDoor = () => false;
const fetch = async () => ({ ok: true, status: 200, json: async () => ({ sessions: [
  { id: "20260101_x", kind: "chat", source: "slack", title: "Why is web-7 crashlooping?" },
  { id: "20260101_y", kind: "chat", source: "google_chat" },
  { id: "k8s-evt-1", kind: "event_triage", source: "api_server", title: "Triage" },
] }) });
(async () => {
  await fetchChatList();
  const html = $("chat-list").innerHTML;
  console.log(JSON.stringify([$("chat-section").hidden, (html.match(/class="rail-item static"/g) || []).length,
    html.includes("Why is web-7 crashlooping?"), html.includes("Chat session"), html.includes("Triage"), html.includes("rail-note")]));
})();`
	want := `[false,2,true,true,false,false]`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}
