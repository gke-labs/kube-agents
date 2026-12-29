package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func startNotifyServer(t *testing.T) *server.Server {
	t.Helper()
	s, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	return s
}

// answerNotify stands in for the gateway: it records what arrived and on
// which reply subject, and answers with reply.
func answerNotify(t *testing.T, url string, reply lib.NotifyReply) (got chan lib.NotifyRequest, replies chan string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	got, replies = make(chan lib.NotifyRequest, 1), make(chan string, 1)
	_, err = nc.Subscribe(lib.NotifySubjectGchat, func(m *nats.Msg) {
		var req lib.NotifyRequest
		_ = json.Unmarshal(m.Data, &req)
		got <- req
		replies <- m.Reply
		body, _ := json.Marshal(reply)
		_ = m.Respond(body)
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return got, replies
}

func notifyEnv(t *testing.T, url string) {
	t.Setenv("NATS_URL", url)
	t.Setenv(lib.EnvBusUser, "agent")
	t.Setenv(lib.EnvBusTokenFile, "")
}

// The request goes out on the platform's notify subject with its reply in the
// notify reply namespace, never the client's _INBOX, carrying the text and
// thread it was given.
func TestNotifySendsOnTheSubjectWithAReplyInTheNamespace(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	got, replies := answerNotify(t, s.ClientURL(), lib.NotifyReply{MessageID: "spaces/H/messages/1", ThreadID: "spaces/H/threads/1"})

	if err := run([]string{"notify", "--platform", "google_chat", "--thread", "spaces/H/threads/1", "the drift report"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	req := <-got
	if req.Text != "the drift report" || req.Thread != "spaces/H/threads/1" {
		t.Errorf("request = %+v", req)
	}
	if reply := <-replies; !strings.HasPrefix(reply, lib.NotifyReplyPrefix) || reply == lib.NotifyReplyPrefix {
		t.Errorf("reply subject = %q, want one under %s", reply, lib.NotifyReplyPrefix)
	}
}

func TestNotifyFailsWhenTheGatewayPostedNothing(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	answerNotify(t, s.ClientURL(), lib.NotifyReply{Error: "thread is not a thread of the home channel"})
	err := run([]string{"notify", "--platform", "google_chat", "x"})
	if err == nil || !strings.Contains(err.Error(), "posted nothing") || errors.Is(err, errNotifyRouteUnavailable) {
		t.Errorf("err = %v, want the gateway's refusal", err)
	}
}

// A refusal the gateway marks Retry (stopping, a record it couldn't read) is
// route-unavailable, which a sender waits out instead of counting against
// the destination; a plain refusal is not.
func TestNotifyARetryRefusalIsRouteUnavailable(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	answerNotify(t, s.ClientURL(), lib.NotifyReply{Error: "the gateway is stopping; not posted", Retry: true})
	err := run([]string{"notify", "--platform", "google_chat", "x"})
	if !errors.Is(err, errNotifyRouteUnavailable) {
		t.Errorf("err = %v, want route-unavailable", err)
	}
}

func TestNotifyTimesOutWithNoGateway(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	// No gateway at all is "no responders": route unavailable, exit 4. Only
	// a request that someone received and did not answer is outcome-unknown.
	err := run([]string{"notify", "--platform", "google_chat", "--timeout", "200ms", "x"})
	if !errors.Is(err, errNotifyRouteUnavailable) || errors.Is(err, errNotifyOutcomeUnknown) {
		t.Errorf("err = %v, want route-unavailable (nothing posted), not outcome-unknown", err)
	}
}

// Report text that looks like a flag is text once "--" ends the flags: a
// markdown bullet, a rule, a negative number, and a message that is exactly a
// valid flag, which would otherwise redirect the post or read stdin.
func TestNotifyTextThatLooksLikeAFlag(t *testing.T) {
	for _, text := range []string{"- pod crashlooping\n- node lost", "--- Daily report", "-1 nodes down", "--thread=spaces/H/threads/X", "-"} {
		s := startNotifyServer(t)
		notifyEnv(t, s.ClientURL())
		got, _ := answerNotify(t, s.ClientURL(), lib.NotifyReply{MessageID: "m", ThreadID: "t"})
		if err := run([]string{"notify", "--platform", "google_chat", "--", text}); err != nil {
			t.Errorf("%q: %v", text, err)
			continue
		}
		if req := <-got; req.Text != text || req.Thread != "" {
			t.Errorf("%q arrived as %+v", text, req)
		}
	}
}

// A request someone received and did not answer is outcome-unknown: the post
// may still land, and main exits notifyExitOutcomeUnknown so the caller does
// not send it again.
func TestNotifyWithNoAnswerIsOutcomeUnknown(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	if _, err := nc.Subscribe(lib.NotifySubjectGchat, func(*nats.Msg) {}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	err = run([]string{"notify", "--platform", "google_chat", "--timeout", "200ms", "x"})
	if !errors.Is(err, errNotifyOutcomeUnknown) {
		t.Errorf("err = %v, want outcome-unknown", err)
	}
}

// A home post the gateway refused and kept answers with kept set, and main
// exits notifyExitKept so a sender that re-sends on failure stops.
func TestNotifyAKeptRefusalExitsKept(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	if _, err := nc.Subscribe(lib.NotifySubjectGchat, func(m *nats.Msg) {
		_ = m.Respond([]byte(`{"error":"no home channel is configured","kept":true}`))
	}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	err = run([]string{"notify", "--platform", "google_chat", "x"})
	if !errors.Is(err, errNotifyKept) {
		t.Errorf("err = %v, want kept", err)
	}
}

// An unreachable bus is route-unavailable, like an unarmed route: nothing was
// posted, and nothing about the destination is known.
func TestNotifyWithNoBusIsRouteUnavailable(t *testing.T) {
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv(lib.EnvBusUser, "agent")
	t.Setenv(lib.EnvBusTokenFile, "")
	err := run([]string{"notify", "--platform", "google_chat", "x"})
	if !errors.Is(err, errNotifyRouteUnavailable) {
		t.Errorf("err = %v, want route-unavailable", err)
	}
}

// A refused login is a refusal, not route-unavailable: waiting will not fix it.
func TestNotifyARefusedLoginIsNotRouteUnavailable(t *testing.T) {
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		Users: []*server.User{{Username: "agent", Password: "right"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	notifyEnv(t, s.ClientURL())
	t.Setenv("NATS_PASSWORD", "wrong")
	err = run([]string{"notify", "--platform", "google_chat", "x"})
	if err == nil || errors.Is(err, errNotifyRouteUnavailable) {
		t.Errorf("err = %v, want a refusal that is not route-unavailable", err)
	}
}

func TestNotifyRefusesAnUnknownPlatform(t *testing.T) {
	err := run([]string{"notify", "--platform", "telegram", "x"})
	if err == nil || !strings.Contains(err.Error(), "--platform must be one of") {
		t.Errorf("err = %v", err)
	}
}

func TestNotifyTextFromArgumentOrStdin(t *testing.T) {
	if got, _ := notifyText([]string{"hello"}, false, strings.NewReader("ignored")); got != "hello" {
		t.Errorf("argument: %q", got)
	}
	for _, args := range [][]string{nil, {"-"}} {
		if got, _ := notifyText(args, false, strings.NewReader("from stdin")); got != "from stdin" {
			t.Errorf("args %v: %q, want stdin", args, got)
		}
	}
	if got, _ := notifyText([]string{"-"}, true, strings.NewReader("stdin")); got != "-" {
		t.Errorf(`"-" after "--" = %q, want the literal text`, got)
	}
	if _, err := notifyText([]string{"a", "b"}, false, strings.NewReader("")); err == nil {
		t.Error("two arguments accepted")
	}
}

// A publish the principal is not granted is dropped by the server and shows
// up only as the connection's async error. The command must report it as a
// refusal (exit 1) promptly, not wait out the timeout and exit 3, which the
// alert path would record as sent.
func TestNotifyARefusedPublishIsARefusalNotAnUnknown(t *testing.T) {
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		Users: []*server.User{{
			Username: "agent", Password: "pw",
			Permissions: &server.Permissions{
				Publish:   &server.SubjectPermission{Allow: []string{"_INBOX.>"}, Deny: []string{lib.NotifySubjectGchat}},
				Subscribe: &server.SubjectPermission{Allow: []string{">"}},
			},
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	notifyEnv(t, s.ClientURL())
	t.Setenv("NATS_PASSWORD", "pw")

	started := time.Now()
	err = run([]string{"notify", "--platform", "google_chat", "--timeout", "10s", "x"})
	if err == nil || errors.Is(err, errNotifyOutcomeUnknown) || errors.Is(err, errNotifyRouteUnavailable) ||
		!strings.Contains(err.Error(), "refused") {
		t.Fatalf("err = %v, want a bus refusal: not outcome-unknown, not route-unavailable", err)
	}
	if elapsed := time.Since(started); elapsed > 5*time.Second {
		t.Errorf("took %s; a refusal should not wait out the timeout", elapsed)
	}
}

// TestNotifyBlocksFileMustBeReadableJSON: --blocks-file is refused before
// anything reaches the bus when it is missing or is not JSON.
func TestNotifyBlocksFileMustBeReadableJSON(t *testing.T) {
	dir := t.TempDir()
	bad := filepath.Join(dir, "bad.json")
	if err := os.WriteFile(bad, []byte("[{not json"), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, path := range map[string]string{"missing": filepath.Join(dir, "none.json"), "not JSON": bad} {
		err := runNotify([]string{"--platform", "slack", "--blocks-file", path, "--", "x"})
		if err == nil || !strings.Contains(err.Error(), "--blocks-file") && !strings.Contains(err.Error(), "not JSON") {
			t.Errorf("%s: err = %v, want a --blocks-file refusal", name, err)
		}
	}
}

// A refused reply subscription is caught before the request is published: the
// gateway would otherwise post a text whose answer this client cannot hear,
// and the caller, told "nothing was posted", would send it again.
func TestNotifyARefusedSubscribeSendsNothing(t *testing.T) {
	s, err := server.NewServer(&server.Options{
		Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		Users: []*server.User{
			{
				Username: "agent", Password: "pw",
				Permissions: &server.Permissions{
					Publish:   &server.SubjectPermission{Allow: []string{">"}},
					Subscribe: &server.SubjectPermission{Allow: []string{">"}, Deny: []string{lib.NotifyReplyPrefix + ">"}},
				},
			},
			{Username: "gateway", Password: "pw"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	gw, err := nats.Connect(s.ClientURL(), nats.UserInfo("gateway", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(gw.Close)
	requests, err := gw.SubscribeSync(lib.NotifySubjectGchat)
	if err != nil {
		t.Fatal(err)
	}
	if err := gw.Flush(); err != nil {
		t.Fatal(err)
	}
	notifyEnv(t, s.ClientURL())
	t.Setenv("NATS_PASSWORD", "pw")

	err = run([]string{"notify", "--platform", "google_chat", "--timeout", "10s", "x"})
	if err == nil || errors.Is(err, errNotifyOutcomeUnknown) || errors.Is(err, errNotifyRouteUnavailable) ||
		!strings.Contains(err.Error(), "nothing was sent") {
		t.Fatalf("err = %v, want a refusal before the publish", err)
	}
	if msg, err := requests.NextMsg(500 * time.Millisecond); err == nil {
		t.Fatalf("the gateway received %q; a refused subscribe must not publish", msg.Data)
	}
}

// --conversation and --context aim the request at a conversation: both go
// out on the wire, and each without the other, or beside --thread, is refused
// before anything is sent.
func TestNotifyAimsAtAConversation(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	got, _ := answerNotify(t, s.ClientURL(), lib.NotifyReply{MessageID: "m", ThreadID: "gchat:spaces/A/threads/B"})
	if err := run([]string{"notify", "--platform", "google_chat", "--conversation", "gchat:spaces/A/threads/B",
		"--context", "ctx-1", "--", "3 nodes"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	if req := <-got; req.Conversation != "gchat:spaces/A/threads/B" || req.ContextID != "ctx-1" || req.Thread != "" {
		t.Fatalf("request = %+v", req)
	}
	for _, args := range [][]string{
		{"--conversation", "gchat:spaces/A/threads/B"},
		{"--context", "ctx-1"},
		{"--conversation", "gchat:spaces/A/threads/B", "--context", "ctx-1", "--thread", "spaces/A/threads/B"},
	} {
		argv := append([]string{"notify", "--platform", "google_chat"}, append(args, "x")...)
		if err := run(argv); err == nil || errors.Is(err, errNotifyRouteUnavailable) {
			t.Errorf("%v: err = %v, want a usage refusal", args, err)
		}
	}
}

// --chat-file and --update ride the request as chat and update, the chat
// object as written; a chat file that is not a JSON object, one beside
// --blocks-file, or an update key with surrounding space is refused before
// anything is sent.
func TestNotifyCarriesAChatMessageAndAnUpdateKey(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	got, _ := answerNotify(t, s.ClientURL(), lib.NotifyReply{MessageID: "m"})
	dir := t.TempDir()
	chat := filepath.Join(dir, "chat.json")
	body := `{"schema":"kube-agents.chat/v1","headline":"3 nodes"}`
	if err := os.WriteFile(chat, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"notify", "--platform", "google_chat", "--chat-file", chat, "--update", "plan-t_1", "--", "3 nodes"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	req := <-got
	if string(req.Chat) != body || req.Update != "plan-t_1" || req.Text != "3 nodes" {
		t.Fatalf("request = %+v", req)
	}
	array := filepath.Join(dir, "array.json")
	if err := os.WriteFile(array, []byte(`[1]`), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, args := range map[string][]string{
		"not an object": {"--chat-file", array},
		"missing":       {"--chat-file", filepath.Join(dir, "none.json")},
		"both layouts":  {"--chat-file", chat, "--blocks-file", chat},
		"spaced key":    {"--update", " plan"},
		"long key":      {"--update", strings.Repeat("k", notifyUpdateMax+1)},
	} {
		// A request that is not refused goes out and, unanswered here, times out as
		// outcome-unknown; the short timeout keeps that a quick failure.
		argv := append([]string{"notify", "--platform", "google_chat", "--timeout", "200ms"}, append(args, "--", "x")...)
		if err := run(argv); err == nil || errors.Is(err, errNotifyRouteUnavailable) || errors.Is(err, errNotifyOutcomeUnknown) {
			t.Errorf("%s: err = %v, want a usage refusal", name, err)
		}
	}
	// --answer-to rides a conversation post only, and is held to an update key's shape.
	for name, args := range map[string][]string{
		"answer without conversation": {"--answer-to", "plan-1"},
		"spaced answer key":           {"--answer-to", " plan-1", "--conversation", "slack:C1/1.0", "--context", "x"},
		"long answer key":             {"--answer-to", strings.Repeat("k", notifyUpdateMax+1), "--conversation", "slack:C1/1.0", "--context", "x"},
	} {
		argv := append([]string{"notify", "--platform", "slack", "--timeout", "200ms"}, append(args, "--", "x")...)
		if err := run(argv); err == nil || !strings.Contains(err.Error(), "--answer-to") {
			t.Errorf("%s: err = %v, want a refusal naming --answer-to", name, err)
		}
	}
}

// --reply-to rides a conversation request to the console's subject; it is
// refused without --conversation, or when it is no task id.
func TestNotifyCarriesReplyToOnAConsoleConversation(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	got := make(chan lib.NotifyRequest, 1)
	if _, err := nc.Subscribe(lib.NotifySubjectConsole, func(m *nats.Msg) {
		var req lib.NotifyRequest
		_ = json.Unmarshal(m.Data, &req)
		got <- req
		body, _ := json.Marshal(lib.NotifyReply{MessageID: "n-1", ThreadID: req.Conversation})
		_ = m.Respond(body)
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"notify", "--platform", "console", "--conversation", "console:tab-1", "--context", "ctx-1",
		"--reply-to", "task-7", "--report", "the report"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	if req := <-got; req.ReplyTo != "task-7" || req.Conversation != "console:tab-1" || !req.Report {
		t.Errorf("request = %+v, want reply_to task-7 and report into console:tab-1", req)
	}
	for _, args := range [][]string{
		{"notify", "--platform", "console", "--reply-to", "task-7", "x"},
		{"notify", "--platform", "console", "--conversation", "console:tab-1", "--context", "ctx-1", "--reply-to", "task 7", "x"},
	} {
		if err := run(args); err == nil || !strings.Contains(err.Error(), "--reply-to") {
			t.Errorf("%v: err = %v, want a --reply-to refusal", args, err)
		}
	}
	if err := run([]string{"notify", "--platform", "console", "--report", "x"}); err == nil || !strings.Contains(err.Error(), "--report") {
		t.Errorf("--report without --conversation: err = %v, want a refusal", err)
	}
}

// --source rides a card's report as the request's source, and is absent from
// a report sent without it; it is refused without --report, before anything
// is sent.
func TestNotifyCarriesSourceOnACardsReportAlone(t *testing.T) {
	s := startNotifyServer(t)
	notifyEnv(t, s.ClientURL())
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	got := make(chan []byte, 4)
	if _, err := nc.Subscribe(lib.NotifySubjectConsole, func(m *nats.Msg) {
		got <- m.Data
		body, _ := json.Marshal(lib.NotifyReply{MessageID: "n-1", ThreadID: "console:tab-1"})
		_ = m.Respond(body)
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"notify", "--platform", "console", "--conversation", "console:tab-1", "--context", "ctx-1",
		"--reply-to", "task-7", "--report", "--source", lib.IncidentSourceKanbanTriage, "the report"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	var req lib.NotifyRequest
	if err := json.Unmarshal(<-got, &req); err != nil || !req.Report || req.Source != lib.IncidentSourceKanbanTriage {
		t.Fatalf("request = %+v (%v), want a report with source %q", req, err, lib.IncidentSourceKanbanTriage)
	}
	if err := run([]string{"notify", "--platform", "console", "--conversation", "console:tab-1", "--context", "ctx-1",
		"--reply-to", "task-7", "--report", "the report"}); err != nil {
		t.Fatalf("notify: %v", err)
	}
	if raw := <-got; strings.Contains(string(raw), `"source"`) {
		t.Fatalf("a report sent without --source carries a source: %s", raw)
	}
	for _, args := range [][]string{
		{"notify", "--platform", "console", "--conversation", "console:tab-1", "--context", "ctx-1", "--source", lib.IncidentSourceKanbanTriage, "x"},
		{"notify", "--platform", "slack", "--source", lib.IncidentSourceKanbanTriage, "x"},
	} {
		if err := run(args); err == nil || !strings.Contains(err.Error(), "--source goes with --report") {
			t.Errorf("%v: err = %v, want a --source refusal", args, err)
		}
	}
	select {
	case raw := <-got:
		t.Fatalf("a refused --source sent a request: %s", raw)
	default:
	}
}

// An inject conversation's card goes out on chat.notify.inject. Where the
// agent holds no grant on it, which is every install the operator rendered
// without its eval flag, the bus refuses the publish and the CLI says so as
// a refusal: not outcome-unknown (which a sender records as sent) and not
// route-unavailable (which a sender waits out), the same answer as any other
// refused notify.
func TestNotifyOnAnInjectConversationIsRefusedWithoutTheGrant(t *testing.T) {
	for _, tc := range []struct {
		name    string
		allowed []string
	}{
		{"no grant", []string{lib.NotifySubjectGchat, lib.NotifySubjectSlack, lib.NotifySubjectTeams, lib.NotifySubjectConsole, "_INBOX.>"}},
		{"the eval grant", []string{lib.NotifySubjectGchat, lib.NotifySubjectSlack, lib.NotifySubjectTeams, lib.NotifySubjectConsole, lib.NotifySubjectInject, "_INBOX.>"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, err := server.NewServer(&server.Options{
				Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
				Users: []*server.User{
					{Username: "agent", Password: "pw", Permissions: &server.Permissions{
						Publish:   &server.SubjectPermission{Allow: tc.allowed},
						Subscribe: &server.SubjectPermission{Allow: []string{lib.NotifyReplyPrefix + ">", "_INBOX.>"}},
					}},
					{Username: "gateway", Password: "gw"},
				},
			})
			if err != nil {
				t.Fatal(err)
			}
			go s.Start()
			if !s.ReadyForConnections(10 * time.Second) {
				t.Fatal("nats-server not ready")
			}
			t.Cleanup(s.Shutdown)
			gw, err := nats.Connect(s.ClientURL(), nats.UserInfo("gateway", "gw"))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(gw.Close)
			got := make(chan lib.NotifyRequest, 1)
			if _, err := gw.Subscribe(lib.NotifySubjectInject, func(m *nats.Msg) {
				var req lib.NotifyRequest
				_ = json.Unmarshal(m.Data, &req)
				got <- req
				body, _ := json.Marshal(lib.NotifyReply{MessageID: "inject-1", ThreadID: req.Conversation})
				_ = m.Respond(body)
			}); err != nil {
				t.Fatal(err)
			}
			if err := gw.Flush(); err != nil {
				t.Fatal(err)
			}
			notifyEnv(t, s.ClientURL())
			t.Setenv("NATS_PASSWORD", "pw")

			err = run([]string{"notify", "--platform", lib.NotifyPlatformInject, "--timeout", "10s",
				"--conversation", "inject:eval-1", "--context", "ctx-1", "--reply-to", "task-7", "--report", "the report"})
			if tc.name == "no grant" {
				if err == nil || errors.Is(err, errNotifyOutcomeUnknown) || errors.Is(err, errNotifyRouteUnavailable) ||
					!strings.Contains(err.Error(), "refused") {
					t.Fatalf("err = %v, want a bus refusal: not outcome-unknown, not route-unavailable", err)
				}
				select {
				case req := <-got:
					t.Fatalf("the refused notify reached the gateway: %+v", req)
				default:
				}
				return
			}
			if err != nil {
				t.Fatalf("notify: %v", err)
			}
			if req := <-got; req.Conversation != "inject:eval-1" || req.ReplyTo != "task-7" || !req.Report {
				t.Errorf("request = %+v, want a report into inject:eval-1 naming task-7", req)
			}
		})
	}
}
