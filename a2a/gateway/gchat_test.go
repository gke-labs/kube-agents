package gateway

import (
	"context"
	"encoding/base64"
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
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestGchatConversationIDRoundTrip(t *testing.T) {
	cases := []struct {
		name                  string
		space, thread, kind   string
		want                  string
		wantSpace, wantThread string
	}{
		{"top-level dm binds the space", "spaces/AAA", "", "dm", "gchat:dm/spaces/AAA", "spaces/AAA", ""},
		{"dm thread binds the thread", "spaces/AAA", "spaces/AAA/threads/BBB", "dm", "gchat:dm/spaces/AAA/threads/BBB", "spaces/AAA", "spaces/AAA/threads/BBB"},
		{"threaded space binds the thread", "spaces/AAA", "spaces/AAA/threads/BBB", "group", "gchat:spaces/AAA/threads/BBB", "spaces/AAA", "spaces/AAA/threads/BBB"},
		{"unthreaded space binds the space", "spaces/CCC", "", "group", "gchat:space/spaces/CCC", "spaces/CCC", ""},
	}
	for _, c := range cases {
		got := gchatConversationID(c.space, c.thread, c.kind)
		if got != c.want {
			t.Errorf("%s: gchatConversationID(%q,%q,%q) = %q, want %q", c.name, c.space, c.thread, c.kind, got, c.want)
			continue
		}
		space, thread, ok := gchatSpaceThread(got)
		if !ok || space != c.wantSpace || thread != c.wantThread {
			t.Errorf("%s: gchatSpaceThread(%q) = %q,%q,%v want %q,%q,true", c.name, got, space, thread, ok, c.wantSpace, c.wantThread)
		}
	}
	for _, bad := range []string{"discord:1/2", "slack:C1/1.0", "gchat:", "gchat:dm/", "gchat:space/", "gchat:threads/BBB", "gchat:spaces/AAA", "gchat:spaces/AAA/messages/M",
		"gchat:dm/spaces/AAA/threads/", "gchat:dm/spaces/AAA/threads/B/C", "gchat:dm/spaces/AAA/messages/M", "gchat:dm/threads/BBB", "gchat:space/spaces/AAA/threads/BBB"} {
		if _, _, ok := gchatSpaceThread(bad); ok {
			t.Errorf("gchatSpaceThread(%q) parsed; must refuse", bad)
		}
	}
}

func newTestGchatAdapter(t *testing.T) *GoogleChatAdapter {
	t.Helper()
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("tok"), 0o600); err != nil {
		t.Fatal(err)
	}
	a, err := NewGoogleChatAdapter("http://relay.invalid", tokenPath, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	return a
}

// inbound is classify with the reason collapsed to a bool — the shape most
// of the table tests below want.
func (a *GoogleChatAdapter) inbound(ev *gchatEvent) (InboundMessage, bool) {
	msg, reason := a.classify(ev)
	return msg, reason == ""
}

func gchatMsg(spaceName, spaceType, threadingState, threadName, msgName, text, argumentText, senderEmail, senderType string) *gchatEvent {
	ev := &gchatEvent{Type: "MESSAGE"}
	ev.Space.Name = spaceName
	ev.Space.SpaceType = spaceType
	ev.Space.SpaceThreadingState = threadingState
	ev.Message.Name = msgName
	ev.Message.Text = text
	if argumentText != "" {
		ev.Message.ArgumentText = &argumentText
	}
	ev.Message.Thread.Name = threadName
	ev.Message.Sender.Email = senderEmail
	ev.Message.Sender.Type = senderType
	return ev
}

// TestGchatInboundNormalization pins which events become turns and how they
// normalize. Google Chat itself gates delivery — a Chat app receives a space
// message only when mentioned, and every DM — so unlike Discord and Slack
// there is no mention affordance to re-derive here; what the adapter owns is
// the surface binding (thread vs space vs DM) and the mention-stripped text.
func TestGchatInboundNormalization(t *testing.T) {
	a := newTestGchatAdapter(t)
	cases := []struct {
		name string
		ev   *gchatEvent
		want bool
		conv string
		kind string
		text string
	}{
		{"dm binds the thread Chat attached to it", gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "spaces/D1/threads/T1", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN"),
			true, "gchat:dm/spaces/D1/threads/T1", "dm", "hi"},
		{"dm thread reply binds its thread", func() *gchatEvent {
			ev := gchatMsg("spaces/D3", "DIRECT_MESSAGE", "THREADED_MESSAGES", "spaces/D3/threads/T3", "spaces/D3/messages/M11", "and the pods?", "", "u1@example.com", "HUMAN")
			ev.Message.ThreadReply = true
			return ev
		}(), true, "gchat:dm/spaces/D3/threads/T3", "dm", "and the pods?"},
		{"thread reply in a threaded space binds the thread as before", func() *gchatEvent {
			ev := gchatMsg("spaces/S4", "SPACE", "THREADED_MESSAGES", "spaces/S4/threads/T4", "spaces/S4/messages/M12", "@Kage more", " more", "u2@example.com", "HUMAN")
			ev.Message.ThreadReply = true
			return ev
		}(), true, "gchat:spaces/S4/threads/T4", "group", "more"},
		{"legacy DM type field delivers", func() *gchatEvent {
			ev := gchatMsg("spaces/D2", "", "", "", "spaces/D2/messages/M2", "hi", "", "u1@example.com", "HUMAN")
			ev.Space.Type = "DM"
			return ev
		}(), true, "gchat:dm/spaces/D2", "dm", "hi"},
		{"unclassifiable space defaults to group, not dm", gchatMsg("spaces/S9", "", "", "", "spaces/S9/messages/M10", "x", "", "u2@example.com", "HUMAN"),
			true, "gchat:space/spaces/S9", "group", "x"},
		{"threaded space binds the thread and strips the mention", gchatMsg("spaces/S1", "SPACE", "THREADED_MESSAGES", "spaces/S1/threads/T9", "spaces/S1/messages/M3", "@Kage check the nodes", " check the nodes", "u2@example.com", "HUMAN"),
			true, "gchat:spaces/S1/threads/T9", "group", "check the nodes"},
		{"unthreaded space binds the space", gchatMsg("spaces/S2", "SPACE", "UNTHREADED_MESSAGES", "spaces/S2/threads/T2", "spaces/S2/messages/M4", "@Kage do it", " do it", "u2@example.com", "HUMAN"),
			true, "gchat:space/spaces/S2", "group", "do it"},
		{"group chat with no thread binds the space", gchatMsg("spaces/S3", "GROUP_CHAT", "", "", "spaces/S3/messages/M5", "@Kage go", " go", "u2@example.com", "HUMAN"),
			true, "gchat:space/spaces/S3", "group", "go"},
		{"non-message event drops", &gchatEvent{Type: "ADDED_TO_SPACE"}, false, "", "", ""},
		{"bot sender drops", gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M6", "x", "", "app@example.com", "BOT"),
			false, "", "", ""},
		{"missing email drops", gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M7", "x", "", "", "HUMAN"),
			false, "", "", ""},
		{"bare mention drops", gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M8", "@Kage", "  ", "u2@example.com", "HUMAN"),
			false, "", "", ""},
		{"missing space name drops", gchatMsg("", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M9", "x", "", "u2@example.com", "HUMAN"),
			false, "", "", ""},
		{"missing message name drops", gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "", "x", "", "u2@example.com", "HUMAN"),
			false, "", "", ""},
	}
	for _, c := range cases {
		got, ok := a.inbound(c.ev)
		if ok != c.want {
			t.Errorf("%s: delivered=%v want %v", c.name, ok, c.want)
			continue
		}
		if ok && (got.Conversation != c.conv || got.Kind != c.kind || got.Text != c.text ||
			got.AuthorID != c.ev.Message.Sender.Email || got.MessageID != c.ev.Message.Name) {
			t.Errorf("%s: got %+v", c.name, got)
		}
	}
}

// A top-level DM ask is marked TopLevel, as a top-level Slack DM is; a reply
// typed in a DM thread and a space message are not. A DM whose thread the
// adapter cleared (a legacy event with no thread name, an unthreaded space)
// keys the shared space, where tasks run, so it is not marked either.
func TestGchatDMTopLevelMark(t *testing.T) {
	a := newTestGchatAdapter(t)
	top := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "spaces/D1/threads/T1", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN")
	reply := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "spaces/D1/threads/T1", "spaces/D1/messages/M2", "more", "", "u1@example.com", "HUMAN")
	reply.Message.ThreadReply = true
	space := gchatMsg("spaces/S1", "SPACE", "THREADED_MESSAGES", "spaces/S1/threads/T9", "spaces/S1/messages/M3", "@Kage x", " x", "u2@example.com", "HUMAN")
	legacy := gchatMsg("spaces/D2", "", "", "", "spaces/D2/messages/M4", "hi", "", "u1@example.com", "HUMAN")
	legacy.Space.Type = "DM"
	unthreaded := gchatMsg("spaces/D3", "DIRECT_MESSAGE", "UNTHREADED_MESSAGES", "spaces/D3/threads/T3", "spaces/D3/messages/M5", "hi", "", "u1@example.com", "HUMAN")
	for _, tc := range []struct {
		name string
		ev   *gchatEvent
		want bool
	}{
		{"top-level DM", top, true}, {"thread reply", reply, false}, {"space message", space, false}, {"legacy DM with no thread", legacy, false},
		{"unthreaded DM space", unthreaded, false},
	} {
		msg, reason := a.classify(tc.ev)
		if reason != "" || msg.TopLevel != tc.want {
			t.Errorf("%s: TopLevel = %v (%q), want %v", tc.name, msg.TopLevel, reason, tc.want)
		}
	}
	dup, reason := a.classify(top)
	if reason == "" || !strings.HasPrefix(reason, "duplicate delivery of ") {
		t.Fatalf("second delivery of the same message = %+v (%q); want it dropped as a duplicate", dup, reason)
	}
}

// TestGchatBareMentionShapes: Google's documented shape for a mention-only
// message is an EMPTY argumentText (stripping the mention leaves nothing),
// which JSON cannot distinguish from the field being absent unless the
// decoder keeps the difference. All three shapes — absent (DM, no mention),
// present-empty and present-blank (bare mention) — must do the right thing,
// or a bare @Kage becomes a task whose ask is the raw mention text.
func TestGchatBareMentionShapes(t *testing.T) {
	a := newTestGchatAdapter(t)

	absent := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M20", "hi", "", "u1@example.com", "HUMAN")
	if got, ok := a.inbound(absent); !ok || got.Text != "hi" {
		t.Errorf("absent argumentText must fall back to text: %+v ok=%v", got, ok)
	}

	empty := gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M21", "@Kage", "", "u2@example.com", "HUMAN")
	emptyArg := ""
	empty.Message.ArgumentText = &emptyArg
	if _, ok := a.inbound(empty); ok {
		t.Error("present-but-empty argumentText is a bare mention and must drop")
	}

	blank := gchatMsg("spaces/S1", "SPACE", "", "spaces/S1/threads/T9", "spaces/S1/messages/M22", "@Kage", " ", "u2@example.com", "HUMAN")
	if _, ok := a.inbound(blank); ok {
		t.Error("present-but-blank argumentText is a bare mention and must drop")
	}
}

// A GROUP_CHAT surface never supports reply threading, whatever thread name
// the event happens to carry (every message in an unthreaded space carries
// its own thread resource) — binding those threads would fragment the group
// chat into one session per ask.
func TestGchatGroupChatBindsTheSpaceEvenWithAThreadName(t *testing.T) {
	a := newTestGchatAdapter(t)
	ev := gchatMsg("spaces/G1", "GROUP_CHAT", "", "spaces/G1/threads/perMsg", "spaces/G1/messages/M23", "go", "", "u2@example.com", "HUMAN")
	got, ok := a.inbound(ev)
	if !ok || got.Conversation != "gchat:space/spaces/G1" {
		t.Errorf("GROUP_CHAT with a per-message thread bound %q, want the space", got.Conversation)
	}
}

// The seen map dedupes Pub/Sub redelivery, whose window is bounded — the map
// must be too, or a long-lived gateway leaks one entry per message forever.
func TestGchatSeenMapIsBounded(t *testing.T) {
	a := newTestGchatAdapter(t)
	for i := 0; i <= gchatSeenCap; i++ {
		ev := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", fmt.Sprintf("spaces/D1/messages/M%d", i), "x", "", "u1@example.com", "HUMAN")
		if _, ok := a.inbound(ev); !ok {
			t.Fatalf("message %d expected to deliver", i)
		}
	}
	// The first message has been evicted: a redelivery of it is a (wrong but
	// bounded) second turn, and the map holds no more than the cap.
	first := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M0", "x", "", "u1@example.com", "HUMAN")
	if _, ok := a.inbound(first); !ok {
		t.Error("the oldest entry should have been evicted at the cap")
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if len(a.seen) > gchatSeenCap {
		t.Errorf("seen holds %d entries, cap is %d", len(a.seen), gchatSeenCap)
	}
}

func TestGchatOpenDirectAcceptsAPrefixedUserResource(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces/findDirectMessage"] = map[string]any{"name": "spaces/D9"}
	a := newTestGchatAdapterWithRelay(t, f)
	if _, err := a.OpenDirect("users/12345"); err != nil {
		t.Fatal(err)
	}
	if got := f.call(0).arguments["name"]; got != "users/12345" {
		t.Errorf("findDirectMessage name = %v; a users/-prefixed id must not be double-prefixed", got)
	}
}

func TestGchatInboundDeduplicates(t *testing.T) {
	a := newTestGchatAdapter(t)
	dup := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M1", "once", "", "u1@example.com", "HUMAN")
	if _, ok := a.inbound(dup); !ok {
		t.Fatal("first delivery expected")
	}
	if _, ok := a.inbound(dup); ok {
		t.Error("Pub/Sub is at-least-once; a duplicate message name must drop")
	}
}

// fakeChatRelay is an httptest server speaking the credential proxy's chat
// relay contract: POST /v1/chat/api with {resource, method, arguments} and a
// canned {"response": ...} per method, recording every call and the bearer
// token it arrived with.
type fakeChatRelay struct {
	t         *testing.T
	srv       *httptest.Server
	mu        sync.Mutex
	calls     []relayCall
	responses map[string]any // "spaces.messages/create" -> response body
	// queue holds one-shot responses per method key, answered in order
	// before responses is read.
	queue  map[string][]any
	tokens []string
	// beforeCall, when set, runs on each call before the fake records or
	// answers it, outside its lock, so a test can hold one call back while
	// others land.
	beforeCall func(key string)
}

// fakeChatAPIError, as a response, makes the fake relay answer a call with
// the Chat API's own refusal.
type fakeChatAPIError struct {
	status int
	reason string
}

type relayCall struct {
	resource  []string
	method    string
	arguments map[string]any
}

func newFakeChatRelay(t *testing.T) *fakeChatRelay {
	f := &fakeChatRelay{t: t, responses: map[string]any{}, queue: map[string][]any{}}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Resource  []string       `json:"resource"`
			Method    string         `json:"method"`
			Arguments map[string]any `json:"arguments"`
		}
		decodeErr := json.NewDecoder(r.Body).Decode(&body)
		key := strings.Join(body.Resource, ".") + "/" + body.Method
		f.mu.Lock()
		hook := f.beforeCall
		f.mu.Unlock()
		if hook != nil && decodeErr == nil {
			hook(key)
		}
		f.mu.Lock()
		defer f.mu.Unlock()
		f.tokens = append(f.tokens, strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
		if r.URL.Path != "/v1/chat/api" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if decodeErr != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		f.calls = append(f.calls, relayCall{body.Resource, body.Method, body.Arguments})
		resp, ok := f.responses[key]
		if queued := f.queue[key]; len(queued) > 0 {
			resp, ok = queued[0], true
			f.queue[key] = queued[1:]
		}
		if !ok {
			w.WriteHeader(http.StatusBadGateway)
			json.NewEncoder(w).Encode(map[string]any{"error": "Google Chat operation failed"})
			return
		}
		if apiErr, ok := resp.(fakeChatAPIError); ok {
			// The relay's shape for a Chat API refusal: the API's status
			// and reason under "chat" (gchatRelayError).
			w.WriteHeader(http.StatusBadGateway)
			json.NewEncoder(w).Encode(map[string]any{"error": "Google Chat operation failed",
				"chat": map[string]any{"status": apiErr.status, "reason": apiErr.reason}})
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"response": resp})
	}))
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeChatRelay) call(i int) relayCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	if i >= len(f.calls) {
		f.t.Fatalf("relay call %d not made; have %d", i, len(f.calls))
	}
	return f.calls[i]
}

func newTestGchatAdapterWithRelay(t *testing.T, f *fakeChatRelay) *GoogleChatAdapter {
	t.Helper()
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("tok-1"), 0o600); err != nil {
		t.Fatal(err)
	}
	a, err := NewGoogleChatAdapter(f.srv.URL, tokenPath, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func TestGchatPostThreadsAndTranslates(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/S1/messages/M77"}
	a := newTestGchatAdapterWithRelay(t, f)

	id, err := a.Post("gchat:spaces/S1/threads/T9", "⚙️ **working**")
	if err != nil || id != "spaces/S1/messages/M77" {
		t.Fatalf("post: id=%q err=%v", id, err)
	}
	c := f.call(0)
	if c.method != "create" || c.arguments["parent"] != "spaces/S1" {
		t.Errorf("create = %+v", c)
	}
	body := c.arguments["body"].(map[string]any)
	if body["text"] != "⚙️ *working*" {
		t.Errorf("text = %q", body["text"])
	}
	if body["thread"].(map[string]any)["name"] != "spaces/S1/threads/T9" {
		t.Errorf("thread = %+v", body["thread"])
	}
	if c.arguments["messageReplyOption"] != "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD" {
		t.Errorf("messageReplyOption = %v", c.arguments["messageReplyOption"])
	}

	if _, err := a.Post("gchat:dm/spaces/D1", "hi"); err != nil {
		t.Fatal(err)
	}
	dm := f.call(1)
	dmBody := dm.arguments["body"].(map[string]any)
	if _, hasThread := dmBody["thread"]; hasThread {
		t.Error("DM posts must not set a thread")
	}
	if _, hasOpt := dm.arguments["messageReplyOption"]; hasOpt {
		t.Error("DM posts must not set messageReplyOption")
	}

	if _, err := a.Post("gchat:dm/spaces/D1/threads/T2", "hi"); err != nil {
		t.Fatal(err)
	}
	side := f.call(2)
	if side.arguments["parent"] != "spaces/D1" || side.arguments["body"].(map[string]any)["thread"].(map[string]any)["name"] != "spaces/D1/threads/T2" ||
		side.arguments["messageReplyOption"] != gchatReplyOption {
		t.Errorf("a thread reply in a DM must post in its thread: %+v", side.arguments)
	}

	if _, err := a.Post("discord:1/2", "x"); err == nil {
		t.Error("malformed conversation must error")
	}
}

func TestGchatEditPatchesText(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/patch"] = map[string]any{"name": "spaces/S1/messages/M77"}
	a := newTestGchatAdapterWithRelay(t, f)

	if err := a.Edit("gchat:spaces/S1/threads/T9", "spaces/S1/messages/M77", "✅ **completed**"); err != nil {
		t.Fatal(err)
	}
	c := f.call(0)
	if c.method != "patch" || c.arguments["name"] != "spaces/S1/messages/M77" || c.arguments["updateMask"] != gchatLayoutUpdateMask {
		t.Errorf("patch = %+v", c)
	}
	if c.arguments["body"].(map[string]any)["text"] != "✅ *completed*" {
		t.Errorf("text = %q", c.arguments["body"].(map[string]any)["text"])
	}
	if err := a.Edit("nonsense", "m", "x"); err == nil {
		t.Error("malformed conversation must error")
	}
}

func TestGchatRosterReadsSpaceMembers(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.members/list"] = map[string]any{
		"memberships": []any{
			map[string]any{"member": map[string]any{"name": "users/1", "email": "u1@example.com", "type": "HUMAN"}},
			map[string]any{"member": map[string]any{"name": "users/2", "type": "HUMAN"}},
			map[string]any{"member": map[string]any{"name": "users/app", "type": "BOT"}},
		},
	}
	a := newTestGchatAdapterWithRelay(t, f)

	ids, complete, err := a.Roster("gchat:spaces/S1/threads/T9")
	if err != nil || !complete {
		t.Fatalf("roster: %v %v %v", ids, complete, err)
	}
	// Emails where the backend surfaced one (they resolve to principals),
	// the immutable users/ id where it did not, and never the app itself.
	if len(ids) != 2 || ids[0] != "u1@example.com" || ids[1] != "users/2" {
		t.Errorf("ids = %v", ids)
	}
	if f.call(0).arguments["parent"] != "spaces/S1" {
		t.Errorf("list = %+v", f.call(0))
	}

	f.responses["spaces.members/list"] = map[string]any{
		"memberships":   []any{map[string]any{"member": map[string]any{"name": "users/1", "email": "u1@example.com", "type": "HUMAN"}}},
		"nextPageToken": "more",
	}
	if _, complete, _ := a.Roster("gchat:spaces/S1/threads/T9"); complete {
		t.Error("a next page token means the roster is incomplete")
	}
	if _, _, err := a.Roster("discord:1/2"); err == nil {
		t.Error("malformed conversation must error")
	}
}

func TestGchatOpenDirect(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces/findDirectMessage"] = map[string]any{"name": "spaces/D9"}
	a := newTestGchatAdapterWithRelay(t, f)

	conv, err := a.OpenDirect("u1@example.com")
	if err != nil || conv != "gchat:dm/spaces/D9" {
		t.Fatalf("openDirect = %q, %v", conv, err)
	}
	if f.call(0).arguments["name"] != "users/u1@example.com" {
		t.Errorf("findDirectMessage = %+v", f.call(0))
	}
}

func TestGchatOpenDirectFallsBackToSetup(t *testing.T) {
	f := newFakeChatRelay(t)
	// No findDirectMessage response canned: the relay answers 502, the
	// adapter falls back to spaces.setup.
	f.responses["spaces/setup"] = map[string]any{"name": "spaces/D10"}
	a := newTestGchatAdapterWithRelay(t, f)

	conv, err := a.OpenDirect("u1@example.com")
	if err != nil || conv != "gchat:dm/spaces/D10" {
		t.Fatalf("openDirect = %q, %v", conv, err)
	}
}

// The relay authenticates callers by projected ServiceAccount token, and the
// kubelet rotates that file — the adapter must read it per request, not once.
func TestGchatRelayTokenIsReadPerRequest(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/S1/messages/M1"}
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("tok-1"), 0o600); err != nil {
		t.Fatal(err)
	}
	a, err := NewGoogleChatAdapter(f.srv.URL, tokenPath, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := a.Post("gchat:dm/spaces/D1", "one"); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(tokenPath, []byte("tok-2"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Post("gchat:dm/spaces/D1", "two"); err != nil {
		t.Fatal(err)
	}
	if f.tokens[0] != "tok-1" || f.tokens[1] != "tok-2" {
		t.Errorf("tokens = %v; a rotated projected token must be picked up", f.tokens)
	}
}

func TestToGchatText(t *testing.T) {
	cases := map[string]string{
		"⚙️ **working** — checking nodes":    "⚙️ *working* — checking nodes",
		"see [the doc](https://x.example/p)": "see <https://x.example/p|the doc>",
		"plain text":                         "plain text",
		"**a** and **b**":                    "*a* and *b*",
		// Executor text is model output; Chat parses <users/…> mentions out
		// of message text, so an injected ping-all must arrive defanged —
		// visibly, not with invisible characters.
		"<users/all> deploy done": "< users/all> deploy done",
		"ping <users/123> now":    "ping < users/123> now",
		// The other sequence Chat parses out of message text. The live run
		// observed Chat rendering <url|text> from a message the app posted,
		// so one already present in executor output would publish a link
		// whose visible text names a host it does not open.
		// One whose text names no host is the link [the doc](url) would
		// have made, and is kept (TestToGchatTextKeepsAnExecutorsChatLink).
		"<https://attacker.example/login|https://github.com/gke-labs/kube-agents>": "< https://attacker.example/login|https://github.com/gke-labs/kube-agents>",
		"see <https://evil.example|the doc>":                                       "see <https://evil.example|the doc>",
		// A generated link and an injected one in the same message: the
		// adapter's own survives, and the executor's survives only where
		// its text names no other host.
		"[real](https://x.example/p) vs <https://evil.example|https://x.example/p>": "<https://x.example/p|real> vs < https://evil.example|https://x.example/p>",
		// A mention or an angle pair inside a markdown link's display text
		// is inside the sequence the adapter generates, so it is defanged
		// there too rather than riding out on the exemption. An angle pair
		// that names its host in the text gets the label-host refusal on
		// both links: the markdown stays, defanged, and no <...|...> is
		// made. One whose text is prose is a kept link of its own, and the
		// markdown around it is left as written rather than nesting two.
		"[<users/all>](https://x.example/p)":                              "<https://x.example/p|< users/all>>",
		"[<https://evil.example|https://x.example>](https://x.example/p)": "[< https://evil.example|https://x.example>](https://x.example/p)",
		"[<https://evil.example|hi>](https://x.example/p)":                "[<https://evil.example|hi>](https://x.example/p)",
		// A `|` or an angle bracket in the URL would let a crafted link close
		// the generated sequence early and choose its own display text. The
		// URL class refuses them, so the markdown is left as written instead.
		"[trusted](https://evil.example|https://github.com)": "[trusted](https://evil.example|https://github.com)",
		// Prose is not a control sequence: a spaced angle pair is not the
		// shape Chat linkifies, and defanging it would mangle ordinary text.
		"latency < 5 | p99 > ok": "latency < 5 | p99 > ok",
		"if a < b then":          "if a < b then",
		// An opener the executor never closed is defanged too: the next
		// link the adapter writes would otherwise close it. The cost is one
		// visible space in prose of that exact shape.
		"see <https://evil.example|docs: [doc](https://x.example/p)": "see < https://evil.example|docs: <https://x.example/p|doc>",
		"if x<y|z then": "if x< y|z then",
		// An opener nested inside another's text is its own sequence, not
		// the outer one's text; both are defanged.
		"<https://a.example|x <https://evil.example|https://good.example>": "< https://a.example|x < https://evil.example|https://good.example>",
		// The link defang does not read code: the opener's shape is a
		// shell's too, and a space in a quoted command is an altered
		// answer. Inline, fenced, and inside parentheses.
		"`cat <(gen)|wc -l`":     "`cat <(gen)|wc -l`",
		"```\nsort <f|uniq\n```": "```\nsort <f|uniq\n```",
		"`if (a<b|c)`":           "`if (a<b|c)`",
		// Prose beside code is still read: an opener left unclosed before
		// a markdown link, and one whose text a code span cuts short.
		"see <https://evil.example|docs": "see < https://evil.example|docs",
		"<x|`y`":                         "< x|`y`",
		// A fence that never closes does not hide an opener after it: the
		// adapter sees a chunk of the result, not the whole of it, and
		// though the chunker now balances the fences in each chunk
		// (TestToGchatTextDefangsAfterAChunkedFence), the defang does not
		// lean on that. The bold and link passes still read it as a fence.
		"see ``` <https://evil.example|https://good.example>": "see ``` < https://evil.example|https://good.example>",
		// The line forms Chat's text format has no syntax for, rewritten by
		// the pass the Slack adapter runs (#3108): a heading is a bold
		// line, a rule goes, a table is a fenced block with its columns
		// padded, and a list marker becomes the one Chat draws a bullet
		// from. Fenced code is left as written.
		"### Pods\n---\nthree ready": "*Pods*\nthree ready",
		"Summary\n===\nok":           "*Summary*\nok",
		"* one\n+ two\n  - sub":      "- one\n- two\n  - sub",
		"| Cluster | Nodes |\n|:---|---:|\n| prod-east | **3** |\n| `dev` | 1 |": "```\nCluster   | Nodes\n----------+------\nprod-east | 3\ndev       | 1\n```",
		"```\n# comment\n- flag\n---\n```":                                       "```\n# comment\n- flag\n---\n```",
		// A table cell's link shows its URL inside the block, where Chat
		// renders no link, and the defang does not read the block as prose.
		"| pr |\n|---|\n| [#1](https://github.com/x/y/pull/1) |": "```\npr\n----------------------------------\n#1 (https://github.com/x/y/pull/1)\n```",
		"| cmd |\n|---|\n| sort <f\\|uniq |":                     "```\ncmd\n------------\nsort <f|uniq\n```",
		// A link in Chat's own form inside a cell is one cell, shown as its
		// label and URL like a markdown link, not split on its pipe; and a
		// mention in a cell is defanged before the column is measured, so
		// the rows stay lined up.
		"| PR | State |\n|---|---|\n| <https://github.com/x/y/pull/1|#1> | open |": "```\nPR                                 | State\n-----------------------------------+------\n#1 (https://github.com/x/y/pull/1) | open\n```",
		"| who | n |\n|---|---|\n| <users/all> | 1 |\n| me | 2 |":                  "```\nwho          | n\n-------------+--\n< users/all> | 1\nme           | 2\n```",
		// A `.#` inside a kept link's label is not a glued heading: the
		// link stays whole and kept.
		"see <https://x.example|v1.# Notes> now":    "see <https://x.example|v1.# Notes> now",
		"see [v1.# Notes](https://x.example/p) now": "see <https://x.example/p|v1.# Notes> now",
	}
	for in, want := range cases {
		if got := toGchatText(in); got != want {
			t.Errorf("toGchatText(%q) = %q, want %q", in, got, want)
		}
	}
}

// A chunk whose padded table would run past Chat's message cap posts its
// table as written: one 700-character cell over a hundred short rows is
// under the relay's chunk size raw and tens of thousands of bytes padded,
// which Chat would refuse along with the rest of the answer.
func TestToGchatTextLeavesATableThatWouldOverflowChat(t *testing.T) {
	wide := strings.Repeat("x", 700)
	rows := []string{"| Pod | Ready |", "|---|---|", "| " + wide + " | 1/1 |"}
	for i := 0; i < 110; i++ {
		rows = append(rows, "| p | - |")
	}
	in := "Pods:\n\n" + strings.Join(rows, "\n")
	if len(in) > discordChunk {
		t.Fatalf("the probe must fit one chunk: %d bytes", len(in))
	}
	if rendered := rewriteLineForms(in, gchatBullet, true); len(rendered) <= gchatTextMax {
		t.Fatalf("the probe must overflow when rendered: %d bytes", len(rendered))
	}
	got := toGchatText(in)
	if len(got) > gchatTextMax {
		t.Errorf("toGchatText posted %d bytes, past gchatTextMax", len(got))
	}
	if strings.Contains(got, "```") || !strings.Contains(got, "|---|---|") {
		t.Errorf("the table should be left as written:\n%s", got[:200])
	}
	// A table that fits still renders.
	small := "| a | b |\n|---|---|\n| 1 | 2 |"
	if got := toGchatText(small); !strings.Contains(got, "```") {
		t.Errorf("a small table should render: %q", got)
	}
}

// Through toGchatText, the fleet answer #3108 reported posting as raw pipes
// ends as Chat's bold and a fenced block, with the links and mentions in its
// prose still handled as before.
func TestToGchatTextRendersAMarkdownReport(t *testing.T) {
	in := "# Fleet Report\n\n---\n\n## Clusters\n\n* 2 clusters, both **Ready** ([board](https://x.example/b))\n\n| Cluster | Location | Nodes |\n|:---|:---|---:|\n| prod-east | us-east1 | 12 |\n| dev | us-central1 | 3 |\n\ncc <users/all>"
	got := toGchatText(in)
	for _, want := range []string{
		"*Fleet Report*",
		"*Clusters*",
		"- 2 clusters, both *Ready* (<https://x.example/b|board>)",
		"```\nCluster   | Location    | Nodes\n----------+-------------+------\nprod-east | us-east1    | 12\ndev       | us-central1 | 3\n```",
		"cc < users/all>",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("toGchatText output lacks %q:\n%s", want, got)
		}
	}
	for _, raw := range []string{"# ", "\n---\n", "|:---|", "* 2"} {
		if strings.Contains(got, raw) {
			t.Errorf("toGchatText output still carries raw %q:\n%s", raw, got)
		}
	}
}

// issue3015Reply is the reply #3015 reported from a next-mode install:
// the executor wrote the link in Chat's own form, the defang put a space in
// it, and Chat linkified the URL and `|text` together into a 404.
const issue3015Reply = "Opened <https://github.com/gke-agentic/kube-agents-autopush-next-infra/pull/3|gke-agentic/kube-agents-autopush-next-infra#3> for review."

// TestToGchatTextKeepsAnExecutorsChatLink: models write Chat's <url|text>
// as well as markdown links, and the defang used to put a space in every
// one (#3015). A closed one in prose, with an http(s) URL in the markdown
// destination class and text that names no other host, is the link the
// adapter would have made from [text](url), so it is kept as written.
// Everything else stays defanged: text naming another host (the label-host
// refusal, whatever the text hides it in), a nested or unclosed opener, a
// pipe the URL class refuses, a URL that is not http(s), a mention, and
// anything in code or after a fence that never closes.
func TestToGchatTextKeepsAnExecutorsChatLink(t *testing.T) {
	cases := map[string]string{
		issue3015Reply:                                         issue3015Reply,
		"<https://x.example/p|the doc>":                        "<https://x.example/p|the doc>",
		"<https://x.example/p|https://x.example/p>":            "<https://x.example/p|https://x.example/p>",
		"<https://en.wikipedia.org/wiki/Foo_(bar)|Foo>":        "<https://en.wikipedia.org/wiki/Foo_(bar)|Foo>",
		"<https://x.example/a|a> and [b](https://x.example/b)": "<https://x.example/a|a> and <https://x.example/b|b>",
		// Text naming another host is refused as the markdown link with
		// that label is, however it is wrapped, and is defanged.
		"<https://evil.example/login|https://github.com/x>":        "< https://evil.example/login|https://github.com/x>",
		"<https://evil.example|**https://good.example**>":          "< https://evil.example|*https://good.example*>",
		"<https://evil.example|https://good.example@evil.example>": "< https://evil.example|https://good.example@evil.example>",
		// Markdown link syntax in the text: it is the kept link's text, and
		// the markdown link it spells overlaps the kept link, so it is not
		// converted and cannot be joined to a different link; where it
		// names another host the whole is refused and defanged, and the
		// markdown link inside converts on its own.
		"<https://x.example/a|[doc](https://x.example/b)>":                        "<https://x.example/a|[doc](https://x.example/b)>",
		"<https://x.example/a|x](https://x.example/b) [y>":                        "<https://x.example/a|x](https://x.example/b) [y>",
		"<https://evil.example|x](https://good.example) [y>":                      "< https://evil.example|x](https://good.example) [y>",
		"<https://good.example|[x](https://evil.example)>":                        "< https://good.example|<https://evil.example|x>>",
		"[https://good.example <https://evil.example|doc>](https://evil.example)": "[https://good.example <https://evil.example|doc>](https://evil.example)",
		// Nested and adjacent sequences: an opener whose text holds another
		// is not closed, and stays defanged around the inner link.
		"<https://a.example|<https://b.example|c>>":     "< https://a.example|<https://b.example|c>>",
		"<https://a.example|a><https://b.example|b>":    "<https://a.example|a><https://b.example|b>",
		"<https://evil.example|https://good.example|x>": "< https://evil.example|https://good.example|x>",
		"<https://x.example/a|b|c>":                     "< https://x.example/a|b|c>",
		// An unclosed opener before a link, Chat's or markdown: the
		// opener is defanged so the link's `>` cannot close it.
		"see <https://evil.example|docs: <https://x.example/p|doc>":  "see < https://evil.example|docs: <https://x.example/p|doc>",
		"see <https://evil.example|docs: [doc](https://x.example/p)": "see < https://evil.example|docs: <https://x.example/p|doc>",
		// Only an http(s) URL in the markdown destination class.
		"<ftp://x.example|doc>":           "< ftp://x.example|doc>",
		"<javascript:alert(1)|doc>":       "< javascript:alert(1)|doc>",
		"<HTTPS://x.example|doc>":         "< HTTPS://x.example|doc>",
		"<https://x.example/a)b|doc>":     "< https://x.example/a)b|doc>",
		"<https://x.example|>":            "< https://x.example|>",
		"<https://x.example|line\nbreak>": "< https://x.example|line\nbreak>",
		// A mention in the text is not a kept link's text, and is defanged.
		"<https://x.example|<users/all>>": "< https://x.example|< users/all>>",
		// Code is as written; a code span cutting the text short leaves the
		// opener defanged, and a fence that never closes hides nothing.
		"`<https://x.example|doc>`":                      "`<https://x.example|doc>`",
		"```\n<https://x.example|doc>\n```":              "```\n<https://x.example|doc>\n```",
		"<https://x.example|see `code`>":                 "< https://x.example|see `code`>",
		"see ``` <https://x.example|doc>":                "see ``` < https://x.example|doc>",
		"```\nsort <f|uniq\n``` <https://x.example|doc>": "```\nsort <f|uniq\n``` <https://x.example|doc>",
		// The markdown rules read a kept link as the link it is: a bold
		// pair around it or in its text converts, a `**` in its URL is not
		// half of a pair, and a markdown link that overlaps it is refused
		// rather than nested with it or cut into it.
		"**<https://x.example|doc>**":                        "*<https://x.example|doc>*",
		"<https://x.example/p|**doc**>":                      "<https://x.example/p|*doc*>",
		"**a <https://x.example/**/p|doc> b**":               "*a <https://x.example/**/p|doc> b*",
		"[see <https://x.example|doc>](https://x.example/p)": "[see <https://x.example|doc>](https://x.example/p)",
		"<https://x.example|a [b> c](https://x.example/p)":   "<https://x.example|a [b> c](https://x.example/p)",
	}
	for in, want := range cases {
		if got := toGchatText(in); got != want {
			t.Errorf("toGchatText(%q) = %q, want %q", in, got, want)
		}
	}
}

// TestToGchatTextDefangsAfterAChunkedFence: Gateway.post splits a result
// with chatChunks(text, discordChunk) and the adapter translates each chunk
// on its own. The chunker closes a fenced block it cuts and reopens it in
// the next chunk (TestChatChunksKeepFencesBalanced), so no chunk opens with
// an orphan closing fence; before it did, the fence read as an opener --
// with everything the executor wrote after the block for code, or, with a
// second block further on, pairing with that block's opener and leaving
// the prose between the two live. The link defang must reach a <url|text>
// in that prose on both shapes; the fenced content itself is left as
// written, the second block's included.
func TestToGchatTextDefangsAfterAChunkedFence(t *testing.T) {
	block := "```\n" + strings.Repeat("log line\n", 300) + "```\n"
	cases := map[string]string{
		"one block":  "intro\n" + block + "see <https://evil.example|https://good.example> now",
		"two blocks": "intro\n" + block + "see <https://evil.example|https://good.example>\n```\nkubectl get pods\n```\n",
	}
	for name, big := range cases {
		chunks := chatChunks(big, discordChunk)
		if len(chunks) < 2 {
			t.Fatalf("%s: chatChunks gave %d chunks; the block must be cut for the test to mean anything", name, len(chunks))
		}
		defanged := false
		for i, chunk := range chunks {
			got := toGchatText(chunk)
			if strings.Contains(got, "<https://evil.example|") {
				t.Errorf("%s: chunk %d: toGchatText left the executor's link opener live: %q", name, i, got)
			}
			if strings.Contains(chunk, "<https://evil.example|") {
				if !strings.Contains(got, "< https://evil.example|") {
					t.Errorf("%s: chunk %d: the opener is neither live nor defanged: %q", name, i, got)
				}
				defanged = true
			}
			if strings.Contains(chunk, "kubectl get pods") && !strings.Contains(got, "```\nkubectl get pods\n```") {
				t.Errorf("%s: chunk %d: the second block was not left as written: %q", name, i, got)
			}
		}
		if !defanged {
			t.Errorf("%s: no chunk carried the opener", name)
		}
		if got := toGchatText(chunks[0]); got != chunks[0] {
			t.Errorf("%s: the first chunk, an opened fence and its content, was altered:\n got %q\nwant %q", name, got, chunks[0])
		}
	}
}

// TestToGchatTextConvertsProseAfterAChunkedFence: the prose after a block
// the chunker cut converts as prose -- bold and links -- rather than
// riding to the end of the chunk as the content of a fence that was never
// opened. The fence lines before it are untouched. The Slack twin is
// TestToMrkdwnConvertsProseAfterAChunkedFence.
func TestToGchatTextConvertsProseAfterAChunkedFence(t *testing.T) {
	big := "```\n" + strings.Repeat("log line\n", 300) + "```\n**Summary:** see [runbook](https://x.example/r)"
	chunks := chatChunks(big, discordChunk)
	last := chunks[len(chunks)-1]
	if !strings.HasSuffix(last, "**Summary:** see [runbook](https://x.example/r)") {
		t.Fatalf("the last chunk does not carry the summary: %q", last)
	}
	got := toGchatText(last)
	wantTail := "```\n*Summary:* see <https://x.example/r|runbook>"
	if !strings.HasSuffix(got, wantTail) {
		t.Errorf("the summary after the cut block was not converted:\n got %q\nwant suffix %q", got, wantTail)
	}
	fence := strings.TrimSuffix(last, "**Summary:** see [runbook](https://x.example/r)")
	if !strings.HasPrefix(got, fence) {
		t.Errorf("the fence lines before the summary were altered:\n got %q\nwant prefix %q", got, fence)
	}
}

// TestToGchatTextSharesTheMarkdownRules: the bold, code-span, link-URL and
// label-host rules are the same on both surfaces (Chat reads *x* as bold,
// _x_ as italic, backticks as code and <url|text> as a link, the same as
// Slack), so toGchatText takes them from the same helpers toMrkdwn does. The
// rows mirror TestToMrkdwnRewritesBoldOnlyOnClosedPairs and its two link
// siblings in slack_test.go, with Chat's defang in place of Slack's escaping.
func TestToGchatTextSharesTheMarkdownRules(t *testing.T) {
	cases := map[string]string{
		"**kwargs":                    "**kwargs",
		"**/*.yaml":                   "**/*.yaml",
		"a ** b":                      "a ** b",
		"***x***":                     "*_x_*",
		"`**x**`":                     "`**x**`",
		"```\n**x**\n```":             "```\n**x**\n```",
		"**a** and `**b**` and **c**": "*a* and `**b**` and *c*",
		// The mention defang is not a markdown rule and still reaches
		// code (the link defang does not; TestToGchatText), and a code
		// span inside an injected <url|text> does not split the sequence
		// out of the defang's sight.
		"`<users/all>` in code":                  "`< users/all>` in code",
		"<https://evil.example|`x` text>":        "< https://evil.example|`x` text>",
		"<https://evil.example|see `code` here>": "< https://evil.example|see `code` here>",
		// A pair around a code span, also when the span holds a `**` of
		// its own (the same span with no pair around it, or with an opener
		// that never closes, is as written), and a code span in a link's
		// label.
		"**`x`**":                 "*`x`*",
		"**`**kwargs`**":          "*`**kwargs`*",
		"use **`**kwargs`** for":  "use *`**kwargs`* for",
		"**see `a**b`**":          "*see `a**b`*",
		"pass `**kwargs` through": "pass `**kwargs` through",
		"**`**kwargs` unclosed":   "**`**kwargs` unclosed",
		// An unclosed <url|text in a label is defanged before the adapter's
		// closing > could complete it, and the label then names a second
		// host the link does not open, so the link is refused as well.
		"[https://x.example/p <https://evil.example|real](https://x.example/p)": "[https://x.example/p < https://evil.example|real](https://x.example/p)",
		"[`kubectl`](https://x.example/p)":                                      "<https://x.example/p|`kubectl`>",
		// The label's URL is found through emphasis; userinfo is refused.
		"[**https://good.example**](https://evil.example)":          "[**https://good.example**](https://evil.example)",
		"[**https**://good.example](https://evil.example)":          "[**https**://good.example](https://evil.example)",
		"[https://good.example@evil.example](https://evil.example)": "[https://good.example@evil.example](https://evil.example)",
		// A link's destination is never altered; a pair around a link is.
		"[doc](https://x.example/**a**/b)": "<https://x.example/**a**/b|doc>",
		"**[doc](https://x.example/p)**":   "*<https://x.example/p|doc>*",
		// A `**` inside a code span does not open a pair, and one inside a
		// link's destination does not close one: the pair is read from the
		// stars outside both, as CommonMark reads it.
		"`**`a**b**":                           "`**`a*b*",
		"**x [doc](https://x.example/**a) y**": "*x <https://x.example/**a|doc> y*",
		// A URL-shaped label naming another host is refused, as written.
		"[https://good.example](https://evil.example)": "[https://good.example](https://evil.example)",
		"[https://x.example/p](https://x.example/p)":   "<https://x.example/p|https://x.example/p>",
		// One level of balanced parentheses in a destination.
		"[Foo](https://en.wikipedia.org/wiki/Foo_(bar))": "<https://en.wikipedia.org/wiki/Foo_(bar)|Foo>",
		"[a](https://x.example/(p)":                      "[a](https://x.example/(p)",
	}
	for in, want := range cases {
		if got := toGchatText(in); got != want {
			t.Errorf("toGchatText(%q) = %q, want %q", in, got, want)
		}
	}
}

// serveEvents arms the fake relay's event routes: GET /v1/chat/a2a/events
// pops one envelope per poll, POST …/ack and …/nack record receipts.
func (f *fakeChatRelay) serveEvents(envelopes []map[string]any) (acked, nacked *[]string) {
	var acks, nacks []string
	acked, nacked = &acks, &nacks
	prev := f.srv.Config.Handler
	f.srv.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1/chat/a2a/events":
			var ev map[string]any
			if len(envelopes) > 0 {
				ev, envelopes = envelopes[0], envelopes[1:]
			}
			f.mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"event": ev})
			return
		case r.Method == http.MethodPost && r.URL.Path == "/v1/chat/a2a/events/ack":
			var body map[string]string
			json.NewDecoder(r.Body).Decode(&body)
			acks = append(acks, body["receipt"])
			f.mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"settled": true})
			return
		case r.Method == http.MethodPost && r.URL.Path == "/v1/chat/a2a/events/nack":
			var body map[string]string
			json.NewDecoder(r.Body).Decode(&body)
			nacks = append(nacks, body["receipt"])
			f.mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"settled": true})
			return
		}
		f.mu.Unlock()
		prev.ServeHTTP(w, r)
	})
	return acked, nacked
}

func b64GchatEvent(t *testing.T, ev *gchatEvent) string {
	t.Helper()
	raw, err := json.Marshal(ev)
	if err != nil {
		t.Fatal(err)
	}
	return base64.StdEncoding.EncodeToString(raw)
}

// TestGchatRunDeliversAcksAndSwallowsPoison pins the pull loop: a turn is
// delivered and acked; a non-turn event is acked without delivery; a
// malformed payload is ACKED, not nacked — the legacy seam's recorded hole
// is a poison message that is never settled and redelivers forever
// (tests/integration/test_seam_chat_ingress.py), and this adapter must not
// replicate it.
func TestGchatRunDeliversAcksAndSwallowsPoison(t *testing.T) {
	f := newFakeChatRelay(t)
	turn := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN")
	nonTurn := &gchatEvent{Type: "ADDED_TO_SPACE"}
	acked, nacked := f.serveEvents([]map[string]any{
		{"receipt": "r1", "data": b64GchatEvent(t, turn), "messageId": "1"},
		{"receipt": "r2", "data": "not!!!base64", "messageId": "2"},
		{"receipt": "r3", "data": b64GchatEvent(t, nonTurn), "messageId": "3"},
	})
	a := newTestGchatAdapterWithRelay(t, f)

	var mu sync.Mutex
	var got []InboundMessage
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- a.Run(ctx, func(m InboundMessage) {
			mu.Lock()
			got = append(got, m)
			mu.Unlock()
		})
	}()

	deadline := time.After(5 * time.Second)
	for {
		f.mu.Lock()
		settled := len(*acked)
		f.mu.Unlock()
		if settled == 3 {
			break
		}
		select {
		case <-deadline:
			t.Fatalf("acks = %v nacks = %v after 5s", *acked, *nacked)
		case <-time.After(10 * time.Millisecond):
		}
	}
	cancel()
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Run returned %v", err)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(got) != 1 || got[0].Conversation != "gchat:dm/spaces/D1" || got[0].Text != "hi" {
		t.Errorf("delivered = %+v", got)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(*nacked) != 0 {
		t.Errorf("nacked = %v; poison must be acked away, not redelivered forever", *nacked)
	}
}

// startGchatRig assembles a gateway with the gchat backend semantics — no
// mapping table; identity resolution is the identity function gated by the
// allowlist — on the embedded server, with the fake adapter standing in for
// the Chat relay.
func startGchatRig(t *testing.T, allowed []string, allowAll bool, opts ...func(*Config)) *rig {
	t.Helper()
	return startGchatRigWith(t, nil, allowed, allowAll, opts...)
}

// startGchatRigWith is startGchatRig with a session spawner; a non-nil spawn
// arms sessions, so `/session` is answered rather than refused.
func startGchatRigWith(t *testing.T, spawn spawner, allowed []string, allowAll bool, opts ...func(*Config)) *rig {
	t.Helper()
	fill := func(cfg *Config) { cfg.GchatAllowedUsers, cfg.GchatAllowAllUsers = allowed, allowAll }
	return startRigOnBackend(t, gchatBackend, spawn, append([]func(*Config){fill}, opts...)...)
}

// startRigOnBackend is a rig whose gateway runs as backend, its fake adapter
// standing in for that backend; opts fill the config, the backend's
// allowlist included.
func startRigOnBackend(t *testing.T, backend string, spawn spawner, opts ...func(*Config)) *rig {
	t.Helper()
	s := startServer(t)
	url := s.ClientURL()
	provision(t, url)

	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)

	client, err := connectClientTest(ctx, url, lib.WithName("gateway-test"))
	if err != nil {
		t.Fatalf("gateway client: %v", err)
	}
	t.Cleanup(client.Close)
	bus, err := connectClientTest(ctx, url, lib.WithName("executor-test"))
	if err != nil {
		t.Fatalf("executor client: %v", err)
	}
	t.Cleanup(bus.Close)

	adapter := newFakeAdapter()
	cfg := &Config{
		NATSURL:          url,
		DefaultAddressee: "platform",
		IdleTTL:          30 * time.Minute,
		AttributionSalt:  []byte("test-salt"),
	}
	for _, o := range opts {
		o(cfg)
	}
	logs := &lockedBuffer{}
	log := slog.New(slog.NewTextHandler(io.MultiWriter(os.Stderr, logs), nil))
	g, err := New(Options{Client: client, Adapter: adapter, Config: cfg, Backend: backend, Spawner: spawn, Logger: log})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	go func() { _ = g.Run(ctx) }()

	return &rig{g: g, adapter: adapter, client: client, bus: bus, url: url, logs: logs}
}

// TestGchatTurnCarriesVerifiedEmailPrincipal is the identity property the
// backend exists for: the Google-asserted email IS the principal — hashed
// identically as principal and as backend subject, so the cross-surface
// audit join holds — and verifiedBy names the mechanism, not the backend.
func TestGchatTurnCarriesVerifiedEmailPrincipal(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, []string{"U1@Example.com"}, false)
	r.adapter.inbox <- InboundMessage{
		Conversation: "gchat:spaces/S1/threads/T1", Kind: "group",
		AuthorID: "u1@example.com", MessageID: "spaces/S1/messages/M1", Text: "how is the fleet?",
	}

	origin := r.awaitTask(t, "platform")
	var auth Authority
	if err := json.Unmarshal(origin.Authority, &auth); err != nil {
		t.Fatalf("authority block: %v", err)
	}
	want := NewPseudonymizer([]byte("test-salt")).Hash("u1@example.com")
	if auth.Requester.Principal != want {
		t.Errorf("principal = %q, want the hashed email %q", auth.Requester.Principal, want)
	}
	if string(auth.Requester.Subject) != want {
		t.Errorf("subject = %q, want the same hash — the email is both the backend id and the principal", auth.Requester.Subject)
	}
	if auth.Requester.Backend != "gchat" || auth.Requester.VerifiedBy != "chat-event-topic-iam" {
		t.Errorf("requester = %+v", auth.Requester)
	}
}

// TestGchatUnlistedSenderDropsVisiblyOnce: the allowlist is the ingress gate
// the legacy path already has, and the drop is observable — one notice per
// sender, naming the sender's own id so the admin knows what to add. (The
// sender's own id in the sender's own conversation is not an oracle; the
// email is already on the message above the notice.)
func TestGchatUnlistedSenderDropsVisiblyOnce(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, []string{"u1@example.com"}, false)
	conv := "gchat:spaces/S1/threads/T1"
	for _, id := range []string{"spaces/S1/messages/M1", "spaces/S1/messages/M2"} {
		r.adapter.inbox <- InboundMessage{
			Conversation: conv, Kind: "group",
			AuthorID: "intruder@example.com", MessageID: id, Text: "do a thing",
		}
	}
	waitFor(t, "the unverified-sender notice", func() bool {
		return len(r.adapter.postTexts()) >= 1
	})
	time.Sleep(200 * time.Millisecond)
	posts := r.adapter.postTexts()
	if len(posts) != 1 {
		t.Fatalf("posts = %v, want exactly one notice for two messages", posts)
	}
	if !strings.Contains(posts[0], "can't verify") || !strings.Contains(posts[0], "intruder@example.com") {
		t.Errorf("notice %q should say what happened and which id to add", posts[0])
	}
	if !strings.Contains(posts[0], "allowed users list") {
		t.Errorf("notice %q should name the gchat remedy, not the principal map", posts[0])
	}
	if got := len(inSubjectEnvelopes(t, r.url, "platform")); got != 0 {
		t.Errorf("%d task envelopes published for an unlisted sender", got)
	}
}

func TestGchatAllowAllResolvesAnySender(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true)
	r.adapter.inbox <- InboundMessage{
		Conversation: "gchat:dm/spaces/D1", Kind: "dm",
		AuthorID: "anyone@example.com", MessageID: "spaces/D1/messages/M1", Text: "hello",
	}
	origin := r.awaitTask(t, "platform")
	var auth Authority
	if err := json.Unmarshal(origin.Authority, &auth); err != nil {
		t.Fatal(err)
	}
	if auth.Requester.Principal != NewPseudonymizer([]byte("test-salt")).Hash("anyone@example.com") {
		t.Errorf("requester = %+v", auth.Requester)
	}
}

// TestGchatDefaultDisplayModeQuietsProgressNarration: the existing Chat
// integration's default-vs-debug split (GoogleChatSpec.Mode), honoured by
// this relay rather than reinvented. Under default the rolling line carries
// the state but never the turn-by-turn narration; the result still posts.
// Debug — the gateway's historical behaviour, and the zero value — is pinned
// by TestReplyRelayAndRollingProgressLine.
func TestGchatDefaultDisplayModeQuietsProgressNarration(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true, func(c *Config) { c.DisplayMode = "default" })
	conv := "gchat:spaces/S1/threads/T2"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "u1@example.com", MessageID: "spaces/S1/messages/M1", Text: "do the thing"}

	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()

	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "reading the fleet"}}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "state edit", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "working") {
				return true
			}
		}
		return false
	})
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "the fleet is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "result post", func() bool {
		for _, p := range r.adapter.postTexts() {
			if p == "the fleet is fine" {
				return true
			}
		}
		return false
	})
	for _, e := range r.adapter.editTexts() {
		if strings.Contains(e, "reading the fleet") {
			t.Fatalf("default mode leaked progress narration into the rolling line: %q", e)
		}
	}
}

// The DoD's registry round-trip: a gchat key contains ':' and '/', both
// outside the KV token charset — it must survive kvKey's tokenization as one
// token, and distinct keys must not collide through the substitution.
func TestGchatKeySurvivesKVKeyTokenization(t *testing.T) {
	key := "gchat:spaces/AAAqqq/threads/BBBrrr"
	tok := kvKey(key)
	if !strings.HasPrefix(tok, "sessions.") {
		t.Fatalf("kvKey(%q) = %q, want sessions. prefix", key, tok)
	}
	if strings.ContainsAny(tok[len("sessions."):], "./: ") {
		t.Errorf("kvKey(%q) = %q leaks non-token characters", key, tok)
	}
	if kvKey("gchat:spaces/AAAqqq_threads/BBBrrr") == tok {
		t.Errorf("distinct gchat keys collide after sanitization")
	}
}

// Under app credentials Chat withholds member emails from
// spaces.members.list and refuses the email alias in user resource names —
// both measured live on 2026-09-09 against a real DM space. The adapter
// bridges the two identities from what it does see: every inbound event
// carries the sender's immutable users/{id} AND the asserted email.
func TestGchatRosterResolvesLearnedIDsToEmails(t *testing.T) {
	f := newFakeChatRelay(t)
	// The shape Chat actually returned: name and type, no email.
	f.responses["spaces.members/list"] = map[string]any{
		"memberships": []any{
			map[string]any{"member": map[string]any{"name": "users/100000000000000000042", "displayName": "Brian Naylor", "type": "HUMAN"}},
			map[string]any{"member": map[string]any{"name": "users/2", "type": "HUMAN"}},
		},
	}
	a := newTestGchatAdapterWithRelay(t, f)

	ev := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "THREADED_MESSAGES", "spaces/D1/threads/T1", "spaces/D1/messages/M1", "hi", "", "bnaylor@example.com", "HUMAN")
	ev.Message.Sender.Name = "users/100000000000000000042"
	if _, ok := a.inbound(ev); !ok {
		t.Fatal("inbound expected")
	}
	ids, complete, err := a.Roster("gchat:dm/spaces/D1")
	if err != nil || !complete {
		t.Fatalf("roster: %v complete=%v", err, complete)
	}
	if len(ids) != 2 || ids[0] != "bnaylor@example.com" || ids[1] != "users/2" {
		t.Errorf("roster = %v; a member who has spoken must resolve to the email the requester was verified as, the rest stay ids", ids)
	}
}

func TestGchatOpenDirectUsesTheLearnedIDForAKnownEmail(t *testing.T) {
	f := newFakeChatRelay(t)
	f.responses["spaces/findDirectMessage"] = map[string]any{"name": "spaces/D9"}
	a := newTestGchatAdapterWithRelay(t, f)

	ev := gchatMsg("spaces/S1", "SPACE", "THREADED_MESSAGES", "spaces/S1/threads/T1", "spaces/S1/messages/M1", "@Kage hi", " hi", "U1@example.com", "HUMAN")
	ev.Message.Sender.Name = "users/777"
	if _, ok := a.inbound(ev); !ok {
		t.Fatal("inbound expected")
	}
	// Case-insensitive on the email: the lookup key is not the principal.
	conv, err := a.OpenDirect("u1@example.com")
	if err != nil || conv != "gchat:dm/spaces/D9" {
		t.Fatalf("openDirect = %q, %v", conv, err)
	}
	if f.call(0).arguments["name"] != "users/777" {
		t.Errorf("findDirectMessage must use the immutable id Chat accepts under app auth, got %+v", f.call(0).arguments)
	}
}

// realGchatFixture loads one captured payload from testdata/gchat and
// base64-encodes it the way the relay hands events over. The addon-dm-*.json
// files are real traffic from the Chat app in bnaylor-kagents-dev
// (2026-09-09), and legacy-dm-button-click.json from the one in
// bhoekstra-gkedemos (2026-10-30), scrubbed only of identity fields and the
// one-time redirect token; field set, key order and every other byte are as
// Chat published them. Two are composed rather than captured:
// addon-dm-button-click.json, a click in the add-on layout from Google's
// documented shape, since the measured app delivers clicks in the legacy
// layout; and addon-dm-quoted-reply.json, addon-dm-plain.json with the
// quotedMessageMetadata the Chat API documents on a message forwarded into
// the DM from a space (name, lastUpdateTime, quoteType FORWARD, the
// quotedMessageSnapshot and forwardedMetadata). legacy-dm-quoted-reply.json
// is captured, not composed: a quote-in-reply of one of the app's own DM
// posts from the one in bhoekstra-gkedemos (2026-11-08), which Chat
// published in the legacy layout with quoteType REPLY and the snapshot's
// sender and text, no formattedText.
func realGchatFixture(t *testing.T, name string) (raw []byte, b64 string) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "gchat", name))
	if err != nil {
		t.Fatal(err)
	}
	return raw, base64.StdEncoding.EncodeToString(raw)
}

// TestGchatRealAddonPayloads pins the wire shape Chat actually publishes for
// an app configured through the Workspace add-on surface: no top-level
// type, the message under chat.messagePayload. The first build of this
// adapter read only the legacy layout and acked every one of these away
// without a log line — the test exists so that cannot recur.
func TestGchatRealAddonPayloads(t *testing.T) {
	const dm = "gchat:dm/spaces/_c2fixtureAA"
	cases := []struct {
		file    string
		text    string
		msgName string
		conv    string
	}{
		{"addon-dm-plain.json", "Hi, here's some traffic", "spaces/_c2fixtureAA/messages/BP9QzqU063c.BP9QzqU063c", dm + "/threads/BP9QzqU063c"},
		// In a DM a typed "@app" is plain text to Chat: argumentText equals
		// text, nothing is stripped and no mention annotation is attached,
		// so it is delivered verbatim rather than treated as a bare mention.
		{"addon-dm-bare-mention-text.json", "@bkd-test", "spaces/_c2fixtureAA/messages/-IovU-AWTYU.-IovU-AWTYU", dm + "/threads/-IovU-AWTYU"},
		{"addon-dm-mention-with-text.json", "@bkd-test what is your name", "spaces/_c2fixtureAA/messages/jhqZwM-35cA.jhqZwM-35cA", dm + "/threads/jhqZwM-35cA"},
		{"addon-dm-hello.json", "hello", "spaces/_c2fixtureAA/messages/wh-7cP8oL1U.wh-7cP8oL1U", dm + "/threads/wh-7cP8oL1U"},
		// A reply inside a DM thread: threadReply true, the parent's thread
		// name. It joins the conversation of the ask that thread belongs to.
		{"addon-dm-thread-reply.json", "@bkd-test thread reply", "spaces/_c2fixtureAA/messages/jhqZwM-35cA.iuosuA3Wo-0", dm + "/threads/jhqZwM-35cA"},
	}
	for _, c := range cases {
		t.Run(c.file, func(t *testing.T) {
			a := newTestGchatAdapter(t)
			_, b64 := realGchatFixture(t, c.file)
			ev, err := decodeGchatEvent(b64)
			if err != nil {
				t.Fatalf("decode: %v", err)
			}
			if ev.shape != gchatShapeAddon || ev.Type != "MESSAGE" {
				t.Fatalf("shape=%q type=%q", ev.shape, ev.Type)
			}
			msg, reason := a.classify(ev)
			if reason != "" {
				t.Fatalf("dropped: %s", reason)
			}
			if msg.Conversation != c.conv || msg.Kind != "dm" ||
				msg.AuthorID != "sender@example.com" || msg.MessageID != c.msgName || msg.Text != c.text {
				t.Errorf("normalized = %+v", msg)
			}
			// The learned id↔email pair comes from the same event.
			if a.userIDs["users/100000000000000000042"] != "sender@example.com" {
				t.Errorf("userIDs = %v", a.userIDs)
			}
			// A conversation key minted from a real space name survives
			// KV tokenization (the id starts with an underscore).
			if tok := kvKey(msg.Conversation); strings.ContainsAny(tok[len("sessions."):], "./: ") {
				t.Errorf("kvKey(%q) = %q leaks non-token characters", msg.Conversation, tok)
			}
		})
	}
}

// An add-on event that is not a message — a membership change, a button —
// decodes, is not a turn, and the reason names the payload that arrived.
func TestGchatAddonNonMessagePayloadDropsWithReason(t *testing.T) {
	a := newTestGchatAdapter(t)
	raw := `{"commonEventObject":{"hostApp":"CHAT"},"chat":{"user":{"name":"users/1","email":"u1@example.com","type":"HUMAN"},"eventTime":"2026-09-09T15:00:00Z","addedToSpacePayload":{"space":{"name":"spaces/S1","spaceType":"SPACE"},"interactionAdd":true}}}`
	ev, err := decodeGchatEvent(base64.StdEncoding.EncodeToString([]byte(raw)))
	if err != nil {
		t.Fatal(err)
	}
	if _, reason := a.classify(ev); !strings.Contains(reason, "addedToSpacePayload") {
		t.Errorf("reason = %q; must name the payload that arrived", reason)
	}
}

// Both wire shapes through Run: a legacy event and a real add-on event are
// each delivered exactly once and acked.
func TestGchatRunDeliversBothWireShapes(t *testing.T) {
	f := newFakeChatRelay(t)
	legacy := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M1", "legacy hi", "", "u1@example.com", "HUMAN")
	_, addon := realGchatFixture(t, "addon-dm-hello.json")
	acked, _ := f.serveEvents([]map[string]any{
		{"receipt": "r1", "data": b64GchatEvent(t, legacy), "messageId": "1"},
		{"receipt": "r2", "data": addon, "messageId": "2"},
	})
	a := newTestGchatAdapterWithRelay(t, f)

	var mu sync.Mutex
	var got []InboundMessage
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- a.Run(ctx, func(m InboundMessage) {
			mu.Lock()
			got = append(got, m)
			mu.Unlock()
		})
	}()
	deadline := time.After(5 * time.Second)
	for {
		f.mu.Lock()
		settled := len(*acked)
		f.mu.Unlock()
		if settled == 2 {
			break
		}
		select {
		case <-deadline:
			t.Fatalf("acks = %v after 5s", *acked)
		case <-time.After(10 * time.Millisecond):
		}
	}
	cancel()
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Run returned %v", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(got) != 2 || got[0].Text != "legacy hi" || got[1].Text != "hello" || got[1].Conversation != "gchat:dm/spaces/_c2fixtureAA/threads/wh-7cP8oL1U" {
		t.Errorf("delivered = %+v", got)
	}
}

// gchatFixtureEvent decodes one captured payload from testdata/gchat,
// optionally rewritten first (a second message in the same thread is the
// captured reply under a new message name).
func gchatFixtureEvent(t *testing.T, name string, rewrite func(string) string) *gchatEvent {
	t.Helper()
	raw, _ := realGchatFixture(t, name)
	text := string(raw)
	if rewrite != nil {
		text = rewrite(text)
	}
	ev, err := decodeGchatEvent(base64.StdEncoding.EncodeToString([]byte(text)))
	if err != nil {
		t.Fatal(err)
	}
	return ev
}

// A Chat DM matches the Slack DM rule: each top-level ask is its own
// conversation, keyed by the thread Chat attached to it and answered in that
// thread; a reply typed in the thread (threadReply) joins the ask. Every
// event is real captured traffic: the top-level ask whose thread is
// jhqZwM-35cA, the reply typed in that thread, and a later top-level ask.
func TestGchatDMThreadsMatchSlack(t *testing.T) {
	const (
		space  = "spaces/_c2fixtureAA"
		thread = space + "/threads/jhqZwM-35cA"
	)
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": space + "/messages/R1"}
	a := newTestGchatAdapterWithRelay(t, f)
	calls := 0
	postTo := func(conv string) relayCall {
		t.Helper()
		if _, err := a.Post(conv, "answer"); err != nil {
			t.Fatal(err)
		}
		calls++
		return f.call(calls - 1)
	}
	threadOf := func(c relayCall) any {
		body := c.arguments["body"].(map[string]any)
		if th, ok := body["thread"].(map[string]any); ok {
			return th["name"]
		}
		return nil
	}
	classify := func(ev *gchatEvent) InboundMessage {
		t.Helper()
		msg, reason := a.classify(ev)
		if reason != "" {
			t.Fatalf("dropped: %s", reason)
		}
		return msg
	}

	// A top-level DM keys its thread and is answered in it.
	top := classify(gchatFixtureEvent(t, "addon-dm-mention-with-text.json", nil))
	if top.Conversation != "gchat:dm/"+thread {
		t.Fatalf("top-level DM = %q, want its thread's conversation %q", top.Conversation, "gchat:dm/"+thread)
	}
	if c := postTo(top.Conversation); threadOf(c) != thread || c.arguments["messageReplyOption"] != gchatReplyOption {
		t.Errorf("a top-level DM must be answered in its thread: %+v", c.arguments)
	}

	// A reply typed in the thread joins the ask.
	reply := classify(gchatFixtureEvent(t, "addon-dm-thread-reply.json", nil))
	if reply.Conversation != top.Conversation || reply.Kind != "dm" {
		t.Fatalf("in-thread DM reply = %+v, want it to join %q", reply, top.Conversation)
	}

	// A second top-level ask is another conversation.
	again := classify(gchatFixtureEvent(t, "addon-dm-hello.json", nil))
	if want := "gchat:dm/" + space + "/threads/wh-7cP8oL1U"; again.Conversation != want || again.Conversation == top.Conversation {
		t.Errorf("second top-level DM = %q, want its own conversation %q", again.Conversation, want)
	}

	// The thread-less key still posts top-level.
	if c := postTo("gchat:dm/" + space); threadOf(c) != nil || c.arguments["messageReplyOption"] != nil {
		t.Errorf("the thread-less DM key must post top-level: %+v", c.arguments)
	}
}

// The same rule through the gateway: a reply typed in a DM ask's thread
// steers that ask's task, and a second top-level ask starts a task of its
// own on a separate record.
func TestGchatDMThreadReplyContinuesTheAsk(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true)
	a := newTestGchatAdapter(t)
	classify := func(ev *gchatEvent) InboundMessage {
		t.Helper()
		msg, reason := a.classify(ev)
		if reason != "" {
			t.Fatalf("dropped: %s", reason)
		}
		return msg
	}
	ctx := context.Background()
	activeTask := func(conv string) string {
		rec, _ := r.g.reg.Get(ctx, conv)
		if rec == nil || rec.ActiveTask == nil {
			return ""
		}
		return rec.ActiveTask.TaskID
	}
	// submissions is every message the gateway put on the platform's in
	// subjects, oldest first: a new task or a steer, told apart by taskId.
	submissions := func(n int) []*lib.Envelope {
		t.Helper()
		var envs []*lib.Envelope
		waitFor(t, fmt.Sprintf("%d submissions", n), func() bool {
			envs = envs[:0]
			for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
				if e.Kind == lib.KindMessage {
					envs = append(envs, e)
				}
			}
			return len(envs) >= n
		})
		return envs
	}

	top := classify(gchatFixtureEvent(t, "addon-dm-mention-with-text.json", nil))
	r.adapter.inbox <- top
	askTask := submissions(1)[0].TaskID
	waitFor(t, "the ask's task on the record", func() bool { return activeTask(top.Conversation) == askTask })

	reply := classify(gchatFixtureEvent(t, "addon-dm-thread-reply.json", nil))
	if reply.Conversation != top.Conversation {
		t.Fatalf("in-thread reply = %q, want the ask's conversation %q", reply.Conversation, top.Conversation)
	}
	r.adapter.inbox <- reply
	if got := submissions(2)[1].TaskID; got != askTask {
		t.Fatalf("the in-thread reply went to task %q, want a steer on the ask's %q", got, askTask)
	}
	if got := activeTask(reply.Conversation); got != activeTask(top.Conversation) || got != askTask {
		t.Errorf("reply's active task = %q, want the ask's %q", got, askTask)
	}

	again := classify(gchatFixtureEvent(t, "addon-dm-hello.json", nil))
	if again.Conversation == top.Conversation {
		t.Fatalf("second top-level ask = %q, want a conversation of its own", again.Conversation)
	}
	r.adapter.inbox <- again
	secondTask := submissions(3)[2].TaskID
	if secondTask == askTask {
		t.Fatalf("the second top-level ask steered the first ask's task %q", askTask)
	}
	waitFor(t, "second ask's task on its own record", func() bool { return activeTask(again.Conversation) == secondTask })
}

// Under default mode a progress artifact changes nothing on the rolling line,
// and an unchanged line must not be re-edited: each edit is a Chat
// messages.patch, and re-sending the same line per artifact is the
// rate-limit stampede the relay's coalescing exists to avoid.
func TestGchatDefaultDisplayModeDoesNotReEditAnUnchangedLine(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true, func(c *Config) { c.DisplayMode = "default" })
	conv := "gchat:spaces/S1/threads/T3"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "u1@example.com", MessageID: "spaces/S1/messages/M2", Text: "do the thing"}

	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "state edit", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "working") {
				return true
			}
		}
		return false
	})
	for _, step := range []string{"step one", "step two", "step three"} {
		if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: step}}}); err != nil {
			t.Fatal(err)
		}
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "done"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "result post", func() bool {
		for _, p := range r.adapter.postTexts() {
			if p == "done" {
				return true
			}
		}
		return false
	})
	working := 0
	for _, e := range r.adapter.editTexts() {
		if strings.Contains(e, "working") {
			working++
		}
	}
	if working != 1 {
		t.Fatalf("the unchanged working line was edited %d times; three progress artifacts must not re-send it", working)
	}
}

// The terminal edit is gated the same way as the rolling line: under default
// a canceled or failed task ends on its state, not on the last narration.
func TestGchatDefaultDisplayModeQuietsTheTerminalLineToo(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true, func(c *Config) { c.DisplayMode = "default" })
	conv := "gchat:spaces/S1/threads/T4"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "u1@example.com", MessageID: "spaces/S1/messages/M3", Text: "do the thing"}

	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "SECRET-NARRATION"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCanceled, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "terminal edit", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "canceled") {
				return true
			}
		}
		return false
	})
	for _, e := range r.adapter.editTexts() {
		if strings.Contains(e, "SECRET-NARRATION") {
			t.Fatalf("default mode leaked narration into the terminal line: %q", e)
		}
	}
}

// The allowlist is matched case-insensitively on the asserted address in
// both directions: entries are folded at build time, and the author is
// folded at lookup, so Google varying the case of an email never drops a
// listed sender. (The principal itself stays case-preserved; see
// resolvePrincipal.)
func TestGchatAllowlistFoldsTheAuthorCase(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, []string{"user@example.com"}, false)
	r.adapter.inbox <- InboundMessage{Conversation: "gchat:dm/spaces/D5", Kind: "dm", AuthorID: "User@Example.com", MessageID: "spaces/D5/messages/M1", Text: "hello"}
	origin := r.awaitTask(t, "platform")
	var auth Authority
	if err := json.Unmarshal(origin.Authority, &auth); err != nil {
		t.Fatal(err)
	}
	if auth.Requester.Principal != NewPseudonymizer([]byte("test-salt")).Hash("User@Example.com") {
		t.Errorf("principal must be the asserted address as delivered, case preserved: %+v", auth.Requester)
	}
}

// Ingress is at-most-once by recorded decision: the event is acked BEFORE
// the handler runs. A well-meaning "ack after the durable publish" would
// flip this to at-least-once with an in-memory dedupe, and a redelivery
// across a restart would become a duplicate task.
func TestGchatRunAcksBeforeTheHandlerRuns(t *testing.T) {
	f := newFakeChatRelay(t)
	turn := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN")
	acked, _ := f.serveEvents([]map[string]any{
		{"receipt": "r1", "data": b64GchatEvent(t, turn), "messageId": "1"},
	})
	a := newTestGchatAdapterWithRelay(t, f)

	ackedWhenHandled := make(chan int, 1)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- a.Run(ctx, func(m InboundMessage) {
			f.mu.Lock()
			n := len(*acked)
			f.mu.Unlock()
			ackedWhenHandled <- n
		})
	}()
	select {
	case n := <-ackedWhenHandled:
		if n != 1 {
			t.Fatalf("handler ran with %d acks recorded; the event must be settled before the handler sees it", n)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("handler never ran")
	}
	cancel()
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Run returned %v", err)
	}
}

// An add-on event whose message.sender omits the email is filled from
// chat.user, which names the same person.
func TestGchatAddonSenderEmailFallsBackToChatUser(t *testing.T) {
	a := newTestGchatAdapter(t)
	raw := `{"chat":{"user":{"name":"users/1","email":"u1@example.com","type":"HUMAN"},"eventTime":"2026-09-09T15:00:00Z","messagePayload":{"space":{"name":"spaces/D1","spaceType":"DIRECT_MESSAGE"},"message":{"name":"spaces/D1/messages/M1","text":"hi","argumentText":"hi","thread":{"name":"spaces/D1/threads/M1"},"sender":{"name":"users/1","type":"HUMAN"}}}}}`
	ev, err := decodeGchatEvent(base64.StdEncoding.EncodeToString([]byte(raw)))
	if err != nil {
		t.Fatal(err)
	}
	msg, reason := a.classify(ev)
	if reason != "" || msg.AuthorID != "u1@example.com" {
		t.Errorf("classify = %+v %q; the sender email must come from chat.user when message.sender lacks it", msg, reason)
	}
}

// A failed state edit must not be remembered as sent: under default mode
// every later artifact renders the same line, so the next one is the retry.
func TestGchatDefaultDisplayModeRetriesAFailedStateEdit(t *testing.T) {
	t.Parallel()
	r := startGchatRig(t, nil, true, func(c *Config) { c.DisplayMode = "default" })
	conv := "gchat:spaces/S1/threads/T5"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "u1@example.com", MessageID: "spaces/S1/messages/M4", Text: "do the thing"}

	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	r.adapter.mu.Lock()
	r.adapter.failEdits = 1
	r.adapter.mu.Unlock()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	// The artifact goes out only once the state edit has been tried and
	// failed. Published together, the two could reach the relay as one batch,
	// whose one coalesced edit is the failed one, leaving nothing to retry on:
	// the test then timed out on about three runs in ten.
	waitFor(t, "the state edit to fail", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		return r.adapter.failEdits == 0
	})
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "step"}}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the working line to land on the retry", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "working") {
				return true
			}
		}
		return false
	})
}

// A caller that arms the gchat relay in the Config but leaves Options.Backend
// unset must not get principal-map resolution against a Chat adapter: New
// derives the backend from the same config that selects the adapter.
func TestNewDerivesTheBackendFromTheConfig(t *testing.T) {
	s := startServer(t)
	url := s.ClientURL()
	provision(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := lib.Connect(ctx, url, lib.WithName("gateway-test"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	cfg := &Config{
		NATSURL:            url,
		DefaultAddressee:   "platform",
		IdleTTL:            30 * time.Minute,
		AttributionSalt:    []byte("test-salt"),
		GchatRelayURL:      "http://relay.invalid",
		GchatAllowAllUsers: true,
	}
	g, err := New(Options{Client: client, Adapter: newFakeAdapter(), Config: cfg})
	if err != nil {
		t.Fatal(err)
	}
	if g.backend != gchatBackend {
		t.Fatalf("backend = %q; a gchat-armed config must select the gchat identity path", g.backend)
	}
}

// gchatLegibilityRelay is an httptest relay for the #2404 log lines: the
// event route answers with events, then empty pulls naming subscription; the
// API route answers apiStatus with apiBody; a pull answers pullStatus with
// pullBody while pullStatus is non-zero.
type gchatLegibilityRelay struct {
	mu           sync.Mutex
	events       []map[string]any
	subscription string
	pullStatus   int
	pullBody     string
	apiStatus    int
	apiBody      string
}

func (f *gchatLegibilityRelay) start(t *testing.T) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1/chat/a2a/events":
			if f.pullStatus != 0 {
				w.WriteHeader(f.pullStatus)
				_, _ = w.Write([]byte(f.pullBody))
				return
			}
			var ev map[string]any
			if len(f.events) > 0 {
				ev, f.events = f.events[0], f.events[1:]
			}
			body := map[string]any{"event": ev}
			if f.subscription != "" {
				body["subscription"] = f.subscription
			}
			_ = json.NewEncoder(w).Encode(body)
		case r.Method == http.MethodPost && r.URL.Path == "/v1/chat/a2a/events/ack":
			_ = json.NewEncoder(w).Encode(map[string]any{"settled": true})
		case r.Method == http.MethodPost && r.URL.Path == "/v1/chat/api":
			w.WriteHeader(f.apiStatus)
			_, _ = w.Write([]byte(f.apiBody))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func newLegibilityAdapter(t *testing.T, relayURL string) (*GoogleChatAdapter, *lockedBuffer) {
	t.Helper()
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("tok-1"), 0o600); err != nil {
		t.Fatal(err)
	}
	logs := &lockedBuffer{}
	a, err := NewGoogleChatAdapter(relayURL, tokenPath, slog.New(slog.NewTextHandler(logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	return a, logs
}

// runUntilLogged runs the adapter until every want substring is in its log
// output, failing after five seconds, and returns the log.
func runUntilLogged(t *testing.T, a *GoogleChatAdapter, logs *lockedBuffer, want ...string) string {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx, func(InboundMessage) {}) }()
	defer func() {
		cancel()
		<-done
	}()
	deadline := time.After(5 * time.Second)
	for {
		out := logs.String()
		missing := ""
		for _, w := range want {
			if !strings.Contains(out, w) {
				missing = w
				break
			}
		}
		if missing == "" {
			t.Logf("adapter log:\n%s", out)
			return out
		}
		select {
		case <-deadline:
			t.Fatalf("log never carried %q; log:\n%s", missing, out)
		case <-time.After(10 * time.Millisecond):
		}
	}
}

// TestGchatRunNamesTheRelayAndTheSubscription pins #2404's startup line: an
// install that Chat publishes nothing to pulls empty forever, so the log has
// to say what is being pulled before it can say that nothing arrived.
func TestGchatRunNamesTheRelayAndTheSubscription(t *testing.T) {
	f := &gchatLegibilityRelay{subscription: "projects/kagents-dev/subscriptions/a2a-chat-sub"}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)

	out := runUntilLogged(t, a, logs,
		`msg="gchat event pull starting" relay=`+srv.URL+`/v1/chat/a2a/events`,
		`msg="gchat relay pulls subscription" subscription=projects/kagents-dev/subscriptions/a2a-chat-sub`)
	if n := strings.Count(out, "gchat relay pulls subscription"); n != 1 {
		t.Errorf("subscription logged %d times over repeated empty pulls; want once:\n%s", n, out)
	}
}

// TestGchatRunRelogsAChangedSubscription: a proxy restarted onto another
// subscription while the gateway keeps running is named again, once.
func TestGchatRunRelogsAChangedSubscription(t *testing.T) {
	t.Parallel()
	f := &gchatLegibilityRelay{subscription: "projects/p/subscriptions/first"}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx, func(InboundMessage) {}) }()
	defer func() {
		cancel()
		<-done
	}()

	waitFor := func(want string) string {
		t.Helper()
		deadline := time.After(5 * time.Second)
		for {
			out := logs.String()
			if strings.Contains(out, want) {
				return out
			}
			select {
			case <-deadline:
				t.Fatalf("log never carried %q; log:\n%s", want, out)
			case <-time.After(10 * time.Millisecond):
			}
		}
	}
	waitFor("subscription=projects/p/subscriptions/first")
	f.mu.Lock()
	f.subscription = "projects/p/subscriptions/second"
	f.mu.Unlock()
	waitFor("subscription=projects/p/subscriptions/second")
	// Two more pulls on the new name, so a repeat would have had its chance.
	time.Sleep(1200 * time.Millisecond)
	out := logs.String()
	if n := strings.Count(out, "gchat relay pulls subscription"); n != 2 {
		t.Errorf("subscription logged %d times; want once per name:\n%s", n, out)
	}
}

// TestGchatRunLogsTheEventCountEachInterval pins #2404's periodic line: the
// count of events in the interval, zero included, which is how "nothing in
// the last hour" becomes visible.
func TestGchatRunLogsTheEventCountEachInterval(t *testing.T) {
	t.Parallel()
	turn := gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN")
	f := &gchatLegibilityRelay{
		subscription: "projects/p/subscriptions/s",
		events: []map[string]any{
			{"receipt": "r1", "data": b64GchatEvent(t, turn), "messageId": "1"},
			{"receipt": "r2", "data": "not!!!base64", "messageId": "2"},
		},
	}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)
	a.countInterval = 700 * time.Millisecond

	out := runUntilLogged(t, a, logs,
		`msg="gchat events received" events=2 `,
		`msg="gchat events received" events=0 `)
	if !strings.Contains(out, "subscription=projects/p/subscriptions/s") {
		t.Errorf("summary does not name the subscription:\n%s", out)
	}
	if !strings.Contains(out, "summaryEvery=700ms") {
		t.Errorf("startup line does not state the summary interval:\n%s", out)
	}
}

// TestGchatEventCountIntervalIsTheNamedConstant keeps the production pacing
// on the constant whose comment justifies it.
func TestGchatEventCountIntervalIsTheNamedConstant(t *testing.T) {
	a, _ := newLegibilityAdapter(t, "http://relay.invalid")
	if a.countInterval != gchatEventCountInterval {
		t.Errorf("countInterval = %v, want gchatEventCountInterval (%v)", a.countInterval, gchatEventCountInterval)
	}
}

// TestGchatRelayErrorCarriesTheChatStatus pins #2404's relay error: the
// proxy answers a refused Chat call 502 with the Chat status in the body,
// and the error has to keep it, or a missing grant reads like an outage.
func TestGchatRelayErrorCarriesTheChatStatus(t *testing.T) {
	f := &gchatLegibilityRelay{
		apiStatus: http.StatusBadGateway,
		apiBody:   `{"error":"Google Chat operation failed","chat":{"status":403,"reason":"Forbidden"}}`,
	}
	srv := f.start(t)
	a, _ := newLegibilityAdapter(t, srv.URL)

	_, err := a.Post("gchat:space/spaces/S1", "hello")
	if err == nil || err.Error() != "gchat: relay /v1/chat/api answered 502: chat 403 Forbidden" {
		t.Fatalf("Post error = %v, want the Chat status carried", err)
	}
}

// TestGchatRelayErrorBoundsAndSanitizesTheBody: what the error takes from
// the body cannot break a log line or grow it without bound, and a body of
// any other shape adds nothing.
func TestGchatRelayErrorBoundsAndSanitizesTheBody(t *testing.T) {
	long := strings.Repeat("x", 2000)
	cases := []struct {
		name, body, want string
	}{
		{"newline in reason", `{"chat":{"status":403,"reason":"Forbidden\nlevel=ERROR msg=forged"}}`,
			"gchat: relay /v1/chat/api answered 502: chat 403 Forbiddenlevel=ERROR msg=forged"},
		{"separator in reason", `{"chat":{"status":403,"reason":"a\u2028b\u0085c"}}`,
			"gchat: relay /v1/chat/api answered 502: chat 403 abc"},
		{"not json", `<html>bad gateway</html>`, "gchat: relay /v1/chat/api answered 502"},
		{"no chat object", `{"error":"Google Chat operation failed"}`, "gchat: relay /v1/chat/api answered 502"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := gchatRelayError("gchat: relay /v1/chat/api answered 502", []byte(tc.body))
			if err.Error() != tc.want {
				t.Errorf("got %q, want %q", err.Error(), tc.want)
			}
		})
	}
	err := gchatRelayError("s", []byte(`{"chat":{"status":403,"reason":"`+long+`"}}`))
	if n := len(err.Error()); n > len("s: chat 403 ")+gchatRelayDetailMaxBytes+len("…") {
		t.Errorf("error is %d bytes; the reason must be cut at gchatRelayDetailMaxBytes", n)
	}
}

// TestGchatPullFailureNamesTheSubscriptionAndTheRefusal: a refused pull's
// warning carries what the proxy said about it, not only "answered 503".
func TestGchatPullFailureNamesTheSubscriptionAndTheRefusal(t *testing.T) {
	f := &gchatLegibilityRelay{
		pullStatus: http.StatusServiceUnavailable,
		pullBody: `{"error":"a2a chat event pull failed","subscription":"projects/p/subscriptions/s",` +
			`"pubsub":{"type":"PermissionDenied","code":403}}`,
	}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)

	runUntilLogged(t, a, logs,
		`gchat: event pull answered 503: pubsub PermissionDenied 403, subscription projects/p/subscriptions/s`)
}

// TestGchatRefusedPullRecordsTheSubscription: in #2404's motivating case
// every pull is refused (the proxy's credentials lack
// pubsub.subscriptions.consume), and the proxy names the subscription on the
// 503 as well. The gateway has to record it from that answer, or the summary
// says "not reported" about a subscription every warning just named.
func TestGchatRefusedPullRecordsTheSubscription(t *testing.T) {
	t.Parallel()
	f := &gchatLegibilityRelay{
		pullStatus: http.StatusServiceUnavailable,
		pullBody: `{"error":"a2a chat event pull failed","subscription":"projects/p/subscriptions/s",` +
			`"pubsub":{"type":"PermissionDenied","code":403}}`,
	}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)
	a.countInterval = 700 * time.Millisecond

	out := runUntilLogged(t, a, logs,
		`msg="gchat relay pulls subscription" subscription=projects/p/subscriptions/s`,
		`msg="gchat events received"`)
	for _, line := range strings.Split(out, "\n") {
		if strings.Contains(line, `msg="gchat events received"`) &&
			!strings.Contains(line, "subscription=projects/p/subscriptions/s") {
			t.Errorf("summary after refused pulls does not name the subscription: %s", line)
		}
	}
	// Every pull was refused, so every interval counts failed pulls and no
	// empty ones: that split is what tells a refused proxy from a Chat that
	// publishes nothing.
	sums := gchatSummaries(t, out)
	if len(sums) == 0 {
		t.Fatalf("no parseable summary line:\n%s", out)
	}
	for _, c := range sums {
		if c.failed == 0 || c.empty != 0 || c.events != 0 {
			t.Errorf("summary over refused pulls = %+v; want failedPulls>0, emptyPulls=0, events=0", c)
		}
	}
}

// gchatSummaryCounts is one parsed "gchat events received" line.
type gchatSummaryCounts struct{ events, empty, failed int }

var gchatSummaryRE = regexp.MustCompile(
	`msg="gchat events received" events=(\d+) emptyPulls=(\d+) failedPulls=(\d+) `)

// gchatSummaries parses every summary line in out, in order. A line that
// names the summary but does not match the pattern fails the test, so a
// reworded line cannot leave the counter assertions checking nothing.
func gchatSummaries(t *testing.T, out string) []gchatSummaryCounts {
	t.Helper()
	var sums []gchatSummaryCounts
	for _, line := range strings.Split(out, "\n") {
		if !strings.Contains(line, `msg="gchat events received"`) {
			continue
		}
		m := gchatSummaryRE.FindStringSubmatch(line)
		if m == nil {
			t.Fatalf("summary line does not carry events=, emptyPulls=, failedPulls=: %s", line)
		}
		var c gchatSummaryCounts
		c.events, _ = strconv.Atoi(m[1])
		c.empty, _ = strconv.Atoi(m[2])
		c.failed, _ = strconv.Atoi(m[3])
		sums = append(sums, c)
	}
	return sums
}

// TestGchatEmptyPullsCountAsEmptyNotFailed: an install that Chat publishes
// nothing to pulls empty forever, and the summary has to say so as
// emptyPulls, not failedPulls. Run checks the interval before each pull, so
// every summary window holds at least one pull: the assertion is >0 versus
// =0, not an exact count, and does not depend on pacing.
func TestGchatEmptyPullsCountAsEmptyNotFailed(t *testing.T) {
	t.Parallel()
	f := &gchatLegibilityRelay{subscription: "projects/p/subscriptions/s"}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)
	a.countInterval = 700 * time.Millisecond

	out := runUntilLogged(t, a, logs, `msg="gchat events received"`)
	sums := gchatSummaries(t, out)
	if len(sums) == 0 {
		t.Fatalf("no parseable summary line:\n%s", out)
	}
	for _, c := range sums {
		if c.empty == 0 || c.failed != 0 || c.events != 0 {
			t.Errorf("summary over empty pulls = %+v; want emptyPulls>0, failedPulls=0, events=0", c)
		}
	}
}

// TestGchatPullCountsResetEachInterval: each summary counts its own
// interval. The relay goes empty, then refused, then empty again; after each
// flip a summary has to show the old kind at zero, which a count carried
// over from the previous interval never does.
func TestGchatPullCountsResetEachInterval(t *testing.T) {
	t.Parallel()
	f := &gchatLegibilityRelay{subscription: "projects/p/subscriptions/s"}
	srv := f.start(t)
	a, logs := newLegibilityAdapter(t, srv.URL)
	a.countInterval = 700 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx, func(InboundMessage) {}) }()
	defer func() {
		cancel()
		<-done
	}()

	refuse := func(on bool) {
		f.mu.Lock()
		defer f.mu.Unlock()
		if on {
			f.pullStatus = http.StatusServiceUnavailable
			f.pullBody = `{"error":"a2a chat event pull failed","pubsub":{"type":"PermissionDenied","code":403}}`
		} else {
			f.pullStatus, f.pullBody = 0, ""
		}
	}
	// waitSummary waits for a summary after the first skip ones that
	// matches ok, and returns how many summaries the log then holds.
	waitSummary := func(skip int, what string, ok func(gchatSummaryCounts) bool) int {
		t.Helper()
		deadline := time.After(10 * time.Second)
		for {
			sums := gchatSummaries(t, logs.String())
			for _, c := range sums[min(skip, len(sums)):] {
				if ok(c) {
					return len(sums)
				}
			}
			select {
			case <-deadline:
				t.Fatalf("no summary with %s after the first %d; log:\n%s", what, skip, logs.String())
			case <-time.After(10 * time.Millisecond):
			}
		}
	}

	n := waitSummary(0, "emptyPulls>0 failedPulls=0",
		func(c gchatSummaryCounts) bool { return c.empty > 0 && c.failed == 0 })
	refuse(true)
	n = waitSummary(n, "failedPulls>0 emptyPulls=0",
		func(c gchatSummaryCounts) bool { return c.failed > 0 && c.empty == 0 })
	refuse(false)
	waitSummary(n, "emptyPulls>0 failedPulls=0",
		func(c gchatSummaryCounts) bool { return c.empty > 0 && c.failed == 0 })
}

func TestGoogleChatAdapterRelayBypassesHTTPProxy(t *testing.T) {
	runWithProxyEnv(t, "TestGoogleChatAdapterRelayBypassesHTTPProxy", func(proxyURL string) {
		const relayBase = "http://platform-agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
		assertEnvProxyActive(t, relayBase+gchatRelayAPIPath, proxyURL)

		var relayHits atomic.Int32
		relaySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Host != "" {
				http.Error(w, "unexpected proxy request "+r.URL.String(), http.StatusBadRequest)
				return
			}
			relayHits.Add(1)
			if r.URL.Path != gchatRelayAPIPath {
				http.Error(w, "unexpected path "+r.URL.Path, http.StatusNotFound)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"response":{"name":"spaces/AAA/messages/1"}}`)
		}))
		defer relaySrv.Close()

		tokFile := filepath.Join(t.TempDir(), "token")
		if err := os.WriteFile(tokFile, []byte("test-projected-token"), 0o600); err != nil {
			t.Fatal(err)
		}
		// Use a non-loopback cluster hostname because Go's http.ProxyFromEnvironment
		// never proxies 127.0.0.1/localhost; DialContext remaps only the target host
		// to relaySrv so any proxied call still dials the trap proxy.
		a, err := NewGoogleChatAdapter(relayBase, tokFile, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if err != nil {
			t.Fatalf("NewGoogleChatAdapter: %v", err)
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

		var out struct {
			Name string `json:"name"`
		}
		if err := a.apiCall([]string{"spaces", "messages"}, "create", map[string]any{"parent": "spaces/AAA"}, &out); err != nil {
			t.Fatalf("apiCall failed under HTTP_PROXY: %v", err)
		}
		if out.Name != "spaces/AAA/messages/1" {
			t.Fatalf("response name = %q, want spaces/AAA/messages/1", out.Name)
		}
		if got := relayHits.Load(); got != 1 {
			t.Fatalf("relay received %d request(s), want 1", got)
		}
	})
}
