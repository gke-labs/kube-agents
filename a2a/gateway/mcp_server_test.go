package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/mcpproto"
)

type fakeSessionMCPProvider struct {
	name    string
	toolsFn func(rec *SessionRecord, ref *TaskRef) []sessionMCPTool
}

func (f *fakeSessionMCPProvider) Name() string { return f.name }
func (f *fakeSessionMCPProvider) Tools(rec *SessionRecord, ref *TaskRef) []sessionMCPTool {
	return f.toolsFn(rec, ref)
}

type mcpRig struct {
	g   *Gateway
	url string
	nc  *nats.Conn
}

func startMCPRig(t *testing.T, providers ...sessionMCPProvider) *mcpRig {
	t.Helper()
	url := startServer(t).ClientURL()
	provision(t, url)
	mapFile := filepath.Join(t.TempDir(), "principal-map")
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := connectClientTest(ctx, url, lib.WithName("gateway-mcp-test"), lib.WithAgreementPolicy(SupervisorAgreement(nil)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	g, err := New(Options{
		Client: client, Adapter: newFakeAdapter(), Backend: "discord", Spawner: &fakeSpawner{},
		Logger: slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelError})),
		Config: &Config{NATSURL: url, PrincipalMapPath: mapFile, DefaultAddressee: RouteSession, IdleTTL: 30 * time.Minute, AttributionSalt: []byte("test-salt")},
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range providers {
		g.registerSessionMCPProvider(p)
	}
	stop, err := g.startSessionMCPAsks(ctx)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(stop)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	return &mcpRig{g: g, url: url, nc: nc}
}

func (m *mcpRig) submitRec(t *testing.T, rec *SessionRecord, ts taskStart) (string, []lib.Part) {
	t.Helper()
	if err := m.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	taskID, ok := m.g.startTaskWith(context.Background(), rec, ts)
	if !ok {
		t.Fatal("startTaskWith refused turn")
	}
	addressee := rec.Addressee
	if ts.Addressee != "" {
		addressee = ts.Addressee
	}
	for _, e := range streamEnvelopes(t, m.url, submissionSubject(addressee, taskID, ts.Route)) {
		if e.env.Kind == lib.KindMessage {
			return taskID, messageParts(t, e.env)
		}
	}
	t.Fatal("submission message not found on bus")
	return "", nil
}

func (m *mcpRig) liveTurn(t *testing.T, key, pod string, ts taskStart) (string, []lib.Part) {
	t.Helper()
	return m.submitRec(t, &SessionRecord{
		Key: key, ContextID: "ctx-" + pod, Kind: "group", Profile: sessionProfile,
		SessionRouted: true, BusSession: pod, Addressee: pod, PodName: pod, PodReuse: true,
	}, ts)
}

func (m *mcpRig) askNATS(t *testing.T, pod, taskID, server, rpcJSON string) lib.SessionMCPResponse {
	t.Helper()
	reqBytes, err := lib.MarshalSessionMCPRequest(lib.SessionMCPRequest{TaskID: taskID, Server: server, Payload: json.RawMessage(rpcJSON)})
	if err != nil {
		t.Fatal(err)
	}
	return m.askRawNATS(t, pod, reqBytes)
}

func (m *mcpRig) askRawNATS(t *testing.T, pod string, raw []byte) lib.SessionMCPResponse {
	t.Helper()
	reply := lib.SessionMCPReplySubject(pod, "r-"+randHex(4))
	sub, err := m.nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := m.nc.PublishRequest(lib.SessionMCPAskSubject(pod), reply, raw); err != nil {
		t.Fatal(err)
	}
	msg, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("no NATS reply for %s: %v", pod, err)
	}
	out, err := lib.ParseSessionMCPResponse(msg.Data)
	if err != nil {
		t.Fatalf("parse response: %v", err)
	}
	return out
}

func parseRPC(t *testing.T, resp lib.SessionMCPResponse) mcpproto.Response {
	t.Helper()
	if resp.Error != "" {
		t.Fatalf("unexpected envelope error: %q", resp.Error)
	}
	var out mcpproto.Response
	if err := json.Unmarshal(resp.Payload, &out); err != nil {
		t.Fatalf("unmarshal RPC response: %v", err)
	}
	return out
}

func TestSessionMCP_ProjectionAndEndToEndNATS(t *testing.T) {
	t.Parallel()
	var sawAuthors atomic.Bool
	provider := &fakeSessionMCPProvider{
		name: "notes",
		toolsFn: func(rec *SessionRecord, ref *TaskRef) []sessionMCPTool {
			if rec.Key == "discord:g1/none" {
				return nil
			}
			if ref.Requester != nil && slices.Contains(rec.SessionAuthors, *ref.Requester) {
				sawAuthors.Store(true)
			}
			tools := []sessionMCPTool{
				{Name: "echo", Description: "echo args", Call: func(_ context.Context, args json.RawMessage) (string, bool, error) {
					return "echo:" + string(args), false, nil
				}},
				{Name: "soft_err", Description: "tool error", Call: func(_ context.Context, _ json.RawMessage) (string, bool, error) { return "safe user error", true, nil }},
			}
			if ref.ChangeRequested {
				tools = append(tools, sessionMCPTool{Name: "write", Description: "write note", Call: func(_ context.Context, _ json.RawMessage) (string, bool, error) { return "written", false, nil }})
			}
			return tools
		},
	}
	// Duplicate provider registration replaces the existing entry rather than duplicating servers.
	stale := &fakeSessionMCPProvider{name: "notes", toolsFn: func(*SessionRecord, *TaskRef) []sessionMCPTool { return nil }}
	r := startMCPRig(t, stale, provider)

	// Nil provider result and non-eligible turns (wake, profile route, non-ownSession) omit projection.
	for _, tc := range []struct {
		name string
		rec  *SessionRecord
		ts   taskStart
	}{
		{"nil tools", &SessionRecord{Key: "discord:g1/none", ContextID: "ctx-n", Kind: "group", Profile: sessionProfile, SessionRouted: true, BusSession: "chat-n", Addressee: "chat-n", PodName: "chat-n"}, humanSessionTurn()},
		{"wake turn", &SessionRecord{Key: "discord:g1/wake", ContextID: "ctx-w", Kind: "group", Profile: sessionProfile, SessionRouted: true, BusSession: "chat-w", Addressee: "chat-w", PodName: "chat-w"}, func() taskStart { ts := humanSessionTurn(); ts.Role = taskRoleWake; return ts }()},
		{"profile route", &SessionRecord{Key: "discord:g1/prof", ContextID: "ctx-p", Kind: "group", Profile: sessionProfile, SessionRouted: true, BusSession: "chat", Addressee: "chat", PodName: "chat"}, func() taskStart {
			ts := humanSessionTurn()
			ts.Route = &profileRoute{Profile: "chat", Tier: capability.TierRead, Kind: lib.SubmitKindTop, Scope: "project/p1/location/us-east1/cluster/prod"}
			return ts
		}()},
		{"not ownSession", &SessionRecord{Key: "discord:g1/plat", ContextID: "ctx-pl", Kind: "group", Addressee: "platform"}, humanSessionTurn()},
	} {
		_, parts := r.submitRec(t, tc.rec, tc.ts)
		if _, found, err := lib.SessionMCPOf(parts); err != nil || found {
			t.Fatalf("%s projected found=%v err=%v; want omitted", tc.name, found, err)
		}
	}

	ts := humanSessionTurn()
	ts.ChangeRequested = true
	taskID, parts := r.liveTurn(t, "discord:g1/rw", "chat-mcp-rw", ts)
	proj, found, err := lib.SessionMCPOf(parts)
	if err != nil || !found || len(proj.Servers) != 1 || proj.Servers[0].Name != "notes" || !slices.Equal(proj.Servers[0].Tools, []string{"echo", "soft_err", "write"}) {
		t.Fatalf("projection = %+v found=%v err=%v", proj, found, err)
	}
	if !sawAuthors.Load() {
		t.Fatal("projection did not see turn requester in SessionAuthors")
	}

	initResp := parseRPC(t, r.askNATS(t, "chat-mcp-rw", taskID, "notes", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}`))
	if b, _ := json.Marshal(initResp.Result); initResp.Error != nil || !strings.Contains(string(b), `"protocolVersion":"2024-11-05"`) || !strings.Contains(string(b), `"name":"notes"`) {
		t.Fatalf("initialize = %+v (%s)", initResp, b)
	}
	if ping := parseRPC(t, r.askNATS(t, "chat-mcp-rw", taskID, "notes", `{"jsonrpc":"2.0","id":"p1","method":"ping"}`)); ping.Error != nil {
		t.Fatalf("ping error: %+v", ping.Error)
	}
	listResp := parseRPC(t, r.askNATS(t, "chat-mcp-rw", taskID, "notes", `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`))
	var listed struct{ Tools []mcpproto.ToolDefinition }
	b, _ := json.Marshal(listResp.Result)
	_ = json.Unmarshal(b, &listed)
	gotNames := make([]string, len(listed.Tools))
	for i, d := range listed.Tools {
		gotNames[i] = d.Name
	}
	if !slices.Equal(gotNames, proj.Servers[0].Tools) {
		t.Fatalf("tools/list %v != projection %v", gotNames, proj.Servers[0].Tools)
	}

	// Authorized tools/call: object args, null args normalized to {}, and isErr=true/err=nil text preserved.
	for _, tc := range []struct {
		rpc, wantText string
		wantErr       bool
	}{
		{`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":{"k":"v"}}}`, `echo:{"k":"v"}`, false},
		{`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"echo","arguments":null}}`, `echo:{}`, false},
		{`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"soft_err"}}`, `safe user error`, true},
	} {
		var res mcpproto.CallToolResult
		b, _ := json.Marshal(parseRPC(t, r.askNATS(t, "chat-mcp-rw", taskID, "notes", tc.rpc)).Result)
		_ = json.Unmarshal(b, &res)
		if res.IsError != tc.wantErr || len(res.Content) != 1 || res.Content[0].Text != tc.wantText {
			t.Fatalf("call %s = %+v; want (%q, isErr=%v)", tc.rpc, res, tc.wantText, tc.wantErr)
		}
	}
	if bad := parseRPC(t, r.askNATS(t, "chat-mcp-rw", taskID, "notes", `{"jsonrpc":"2.0","id":6,"method":"resources/read"}`)); bad.Error == nil || bad.Error.Code != mcpproto.ErrMethodNotFound {
		t.Fatalf("unknown method = %+v; want -32601", bad)
	}

	// Foreign reply subject is dropped unanswered.
	reqBytes, _ := lib.MarshalSessionMCPRequest(lib.SessionMCPRequest{TaskID: taskID, Server: "notes", Payload: json.RawMessage(`{"jsonrpc":"2.0","id":7,"method":"ping"}`)})
	foreignSub, _ := r.nc.SubscribeSync(lib.SessionMCPReplySubject("chat-mcp-other", "r1"))
	defer func() { _ = foreignSub.Unsubscribe() }()
	_ = r.nc.PublishRequest(lib.SessionMCPAskSubject("chat-mcp-rw"), foreignSub.Subject, reqBytes)
	_ = r.nc.Flush()
	if m, err := foreignSub.NextMsg(200 * time.Millisecond); err == nil {
		t.Fatalf("answered foreign reply subject: %s", m.Data)
	}
}

func TestSessionMCP_ServerSideAuthzEnforcement(t *testing.T) {
	t.Parallel()
	var called atomic.Int32
	var revoked atomic.Bool
	r := startMCPRig(t, &fakeSessionMCPProvider{
		name: "notes",
		toolsFn: func(_ *SessionRecord, _ *TaskRef) []sessionMCPTool {
			if revoked.Load() {
				return nil
			}
			return []sessionMCPTool{
				{Name: "echo", Call: func(_ context.Context, _ json.RawMessage) (string, bool, error) {
					called.Add(1)
					return "ok", false, nil
				}},
				{Name: "fail", Call: func(_ context.Context, _ json.RawMessage) (string, bool, error) {
					return "", false, errors.New("internal-db-detail")
				}},
				{Name: "huge", Call: func(_ context.Context, _ json.RawMessage) (string, bool, error) {
					return strings.Repeat("x", lib.SessionMCPResponseMaxBytes), false, nil
				}},
			}
		},
	})
	taskID, _ := r.liveTurn(t, "discord:g1/authz", "chat-mcp-a", humanSessionTurn())

	// Malformed outer envelope, invalid JSON-RPC frames, smuggled tool, and bad call params.
	if resp := r.askRawNATS(t, "chat-mcp-a", []byte(`{not-json`)); resp.Error != sessionMCPErrMalformed {
		t.Fatalf("malformed outer = %+v; want malformed", resp)
	}
	for _, tc := range []struct {
		rpc, wantMsg string
		wantCode     int
	}{
		{`{"jsonrpc":"2.0","id":null,"method":"ping"}`, sessionMCPErrInvalidRequest, mcpproto.ErrInvalidRequest},
		{`{"jsonrpc":"2.0","method":"ping"}`, sessionMCPErrInvalidRequest, mcpproto.ErrInvalidRequest},
		{`{"jsonrpc":"1.0","id":1,"method":"ping"}`, sessionMCPErrInvalidRequest, mcpproto.ErrInvalidRequest},
		{`{"jsonrpc":"2.0","id":1,"method":""}`, sessionMCPErrInvalidRequest, mcpproto.ErrInvalidRequest},
		{`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"write","arguments":{}}}`, sessionMCPErrToolDenied, mcpproto.ErrInvalidParams},
		{`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","extra":true}}`, sessionMCPErrInvalidParams, mcpproto.ErrInvalidParams},
		{`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":[1]}}`, sessionMCPErrInvalidParams, mcpproto.ErrInvalidParams},
	} {
		if resp := parseRPC(t, r.askNATS(t, "chat-mcp-a", taskID, "notes", tc.rpc)); resp.Error == nil || resp.Error.Code != tc.wantCode || resp.Error.Message != tc.wantMsg {
			t.Fatalf("%s: got %+v, want %d %q", tc.rpc, resp, tc.wantCode, tc.wantMsg)
		}
	}
	fail := parseRPC(t, r.askNATS(t, "chat-mcp-a", taskID, "notes", `{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"fail"}}`))
	if b, _ := json.Marshal(fail.Result); strings.Contains(string(b), "internal-db-detail") || !strings.Contains(string(b), `"isError":true`) {
		t.Fatalf("fail leaked internal error or missed isError: %s", b)
	}
	if huge := r.askNATS(t, "chat-mcp-a", taskID, "notes", `{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"huge"}}`); huge.Error != sessionMCPErrResponseTooBig {
		t.Fatalf("oversized = %+v; want bounded error", huge)
	}

	// Snapshot the valid record so every authz denial predicate is tested in isolation.
	baseRec, err := r.g.reg.Get(context.Background(), "discord:g1/authz")
	if err != nil || baseRec == nil {
		t.Fatalf("get base rec: %v", err)
	}
	baseJSON, _ := json.Marshal(baseRec)
	echoCall := `{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"echo"}}`
	for _, tc := range []struct {
		name, pod, server string
		mutate            func(*SessionRecord)
	}{
		{"unknown server", "chat-mcp-a", "unknown", nil},
		{"wrong pod", "chat-mcp-b", "notes", nil},
		{"empty PodName", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.PodName = "" }},
		{"detached", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.ActiveTask.Detached = true }},
		{"active mismatch", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.ActiveTask.TaskID = "task-other" }},
		{"canceled", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.Tasks[0].Canceled = true }},
		{"addressee mismatch", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.Tasks[0].Addressee = "chat-mcp-other" }},
		{"non-empty Role", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.Tasks[0].Role = taskRoleWake }},
		{"non-empty Tier", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.Tasks[0].Tier = "read" }},
		{"completed task", "chat-mcp-a", "notes", func(rec *SessionRecord) { rec.MarkTerminalObserved(taskID) }},
		{"mid-turn revoked", "chat-mcp-a", "notes", func(*SessionRecord) { revoked.Store(true) }},
	} {
		cur, _ := r.g.reg.Get(context.Background(), "discord:g1/authz")
		var next SessionRecord
		_ = json.Unmarshal(baseJSON, &next)
		next.rev, next.revEpoch = cur.rev, cur.revEpoch
		revoked.Store(false)
		if tc.mutate != nil {
			tc.mutate(&next)
		}
		if err := r.g.reg.Put(context.Background(), &next); err != nil {
			t.Fatal(err)
		}
		if resp := r.askNATS(t, tc.pod, taskID, tc.server, echoCall); resp.Error != sessionMCPErrUnauthorized {
			t.Fatalf("%s = %+v; want unauthorized", tc.name, resp)
		}
	}
	if called.Load() != 0 {
		t.Fatalf("echo handler ran %d times across denied calls; want 0", called.Load())
	}
}

func TestSessionMCP_ConcurrencyLimitsLockFreedomAndCancel(t *testing.T) {
	t.Parallel()
	// Unit check: per-pod cap, global cap, release, and NATS permission-refusal matcher.
	lim := newSessionMCPLimiter(3, 2)
	if !lim.take("pod-a") || !lim.take("pod-a") || lim.take("pod-a") || !lim.take("pod-b") || lim.take("pod-b") {
		t.Fatal("limiter did not enforce per-pod and global bounds")
	}
	lim.release("pod-a")
	if !lim.take("pod-b") || lim.take("pod-c") {
		t.Fatal("limiter release did not free slot cleanly")
	}
	if !isSessionMCPAskRefusal(errors.New(`nats: Permissions Violation for Subscription to "mcp.session.ask.*"`)) ||
		isSessionMCPAskRefusal(errors.New(`nats: Permissions Violation for Subscription to "other.*"`)) {
		t.Fatal("isSessionMCPAskRefusal misclassified NATS error")
	}

	// End-to-end: sessionMCPMaxPerPod concurrent calls run outside lockSession; extra call gets busy.
	entered, release := make(chan struct{}, sessionMCPMaxPerPod), make(chan struct{})
	var lockFree atomic.Bool
	var r *mcpRig
	r = startMCPRig(t, &fakeSessionMCPProvider{
		name: "notes",
		toolsFn: func(rec *SessionRecord, _ *TaskRef) []sessionMCPTool {
			key := rec.Key
			return []sessionMCPTool{
				{Name: "slow", Call: func(ctx context.Context, _ json.RawMessage) (string, bool, error) {
					if l := r.g.lockSession(key); l.TryLock() {
						lockFree.Store(true)
						l.Unlock()
					}
					entered <- struct{}{}
					select {
					case <-release:
						return "done", false, nil
					case <-ctx.Done():
						return "", false, ctx.Err()
					}
				}},
				{Name: "hang", Call: func(ctx context.Context, _ json.RawMessage) (string, bool, error) {
					<-ctx.Done()
					return "", false, ctx.Err()
				}},
			}
		},
	})
	taskID, _ := r.liveTurn(t, "discord:g1/conc", "chat-mcp-c", humanSessionTurn())

	slowCall := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"slow"}}`
	resCh := make(chan lib.SessionMCPResponse, sessionMCPMaxPerPod)
	for range sessionMCPMaxPerPod {
		go func() { resCh <- r.askNATS(t, "chat-mcp-c", taskID, "notes", slowCall) }()
	}
	for range sessionMCPMaxPerPod {
		select {
		case <-entered:
		case <-time.After(3 * time.Second):
			t.Fatal("concurrent calls deadlocked on session lock")
		}
	}
	if busy := r.askNATS(t, "chat-mcp-c", taskID, "notes", slowCall); busy.Error != sessionMCPErrBusy {
		t.Fatalf("over per-pod cap = %+v; want %q", busy, sessionMCPErrBusy)
	}
	close(release)
	for range sessionMCPMaxPerPod {
		if resp := parseRPC(t, <-resCh); resp.Error != nil {
			t.Fatalf("concurrent call error: %+v", resp.Error)
		}
	}
	if !lockFree.Load() {
		t.Fatal("session lock was held during tool.Call")
	}

	reqBytes, _ := lib.MarshalSessionMCPRequest(lib.SessionMCPRequest{TaskID: taskID, Server: "notes", Payload: json.RawMessage(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"hang"}}`)})
	shortCtx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	rpc := parseRPC(t, r.g.handleSessionMCPAsk(shortCtx, "chat-mcp-c", reqBytes))
	if b, _ := json.Marshal(rpc.Result); !strings.Contains(string(b), `"isError":true`) {
		t.Fatalf("canceled call did not return isError: %s", b)
	}
}
