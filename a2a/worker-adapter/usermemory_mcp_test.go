package workeradapter

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
)

type fakeUserMemoryCaller struct {
	mu    sync.Mutex
	calls []lib.UserMemoryAsk
	fn    func(ctx context.Context, ask lib.UserMemoryAsk) (lib.UserMemoryAnswer, error)
}

func (f *fakeUserMemoryCaller) Call(ctx context.Context, ask lib.UserMemoryAsk) (lib.UserMemoryAnswer, error) {
	f.mu.Lock()
	f.calls = append(f.calls, ask)
	fn := f.fn
	f.mu.Unlock()
	if fn != nil {
		return fn(ctx, ask)
	}
	return lib.UserMemoryAnswer{OK: true}, nil
}

func (f *fakeUserMemoryCaller) last() lib.UserMemoryAsk {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls[len(f.calls)-1]
}

func (f *fakeUserMemoryCaller) count() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.calls)
}

func userMemorySock(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "m")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	return filepath.Join(dir, "m.sock")
}

func userMemoryTemplate(sock string) *persona.MCPServer {
	return &persona.MCPServer{
		Name:    UserMemoryMCPServer,
		Command: "/usr/local/bin/worker-adapter",
		Args:    []string{UserMemoryMCPCommand},
		Env:     map[string]string{EnvUserMemorySocket: sock},
		Tools:   UserMemoryTools(),
	}
}

func mcpRoundTrip(t *testing.T, w io.Writer, r *bufio.Reader, req any) rpcResponse {
	t.Helper()
	line, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := w.Write(append(line, '\n')); err != nil {
		t.Fatal(err)
	}
	raw, err := r.ReadBytes('\n')
	if err != nil {
		t.Fatalf("read mcp response: %v", err)
	}
	var resp rpcResponse
	if err := json.Unmarshal(raw, &resp); err != nil {
		t.Fatalf("unmarshal mcp response: %v (raw=%q)", err, string(raw))
	}
	return resp
}

func TestUserMemoryMCP_InitializeListAndCallAllFourTools(t *testing.T) {
	t.Parallel()
	sock := userMemorySock(t)
	caller := &fakeUserMemoryCaller{
		fn: func(_ context.Context, ask lib.UserMemoryAsk) (lib.UserMemoryAnswer, error) {
			switch ask.Op {
			case lib.UserMemoryOpRemember:
				scope := ask.Scope
				if scope == "" {
					scope = lib.UserMemoryScopePersonal
				}
				return lib.UserMemoryAnswer{
					OK:   true,
					Note: &lib.UserMemoryEntry{ID: "n-42", Scope: scope, Text: ask.Text},
				}, nil
			case lib.UserMemoryOpList:
				return lib.UserMemoryAnswer{
					OK: true,
					Entries: []lib.UserMemoryEntry{
						{ID: "n-42", Scope: lib.UserMemoryScopePersonal, Text: "default cluster is prod-east"},
					},
				}, nil
			case lib.UserMemoryOpForget:
				return lib.UserMemoryAnswer{OK: true, Removed: 1}, nil
			case lib.UserMemoryOpForgetAll:
				return lib.UserMemoryAnswer{OK: true}, nil
			default:
				return lib.UserMemoryAnswer{Error: "unexpected op"}, nil
			}
		},
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stop, err := startUserMemoryListener(ctx, sock, "task-bound-99", caller, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatalf("startUserMemoryListener: %v", err)
	}
	defer stop()

	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	go func() {
		_ = ServeUserMemoryMCP(ctx, inR, outW, sock, lib.UserMemoryStateSharedSpace, slog.New(slog.NewTextHandler(io.Discard, nil)))
	}()
	defer func() {
		_ = inW.Close()
		_ = outR.Close()
	}()
	reader := bufio.NewReader(outR)

	initResp := mcpRoundTrip(t, inW, reader, map[string]any{"jsonrpc": "2.0", "id": 1, "method": "initialize"})
	if initResp.Error != nil {
		t.Fatalf("initialize error: %+v", initResp.Error)
	}

	// tools/list must match UserMemoryTools() 1:1 (required by core-agent-harness checkStarted).
	listResp := mcpRoundTrip(t, inW, reader, map[string]any{"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
	listResult, _ := listResp.Result.(map[string]any)
	rawTools, _ := listResult["tools"].([]any)
	gotNames := make([]string, 0, len(rawTools))
	var rememberDesc string
	for _, item := range rawTools {
		m, _ := item.(map[string]any)
		name, _ := m["name"].(string)
		gotNames = append(gotNames, name)
		if name == UserMemoryToolRemember {
			rememberDesc, _ = m["description"].(string)
		}
	}
	wantNames := UserMemoryTools()
	slices.Sort(gotNames)
	slices.Sort(wantNames)
	if !slices.Equal(gotNames, wantNames) {
		t.Fatalf("tools/list = %v, want %v", gotNames, wantNames)
	}
	if !strings.Contains(rememberDesc, `scope="shared"`) {
		t.Errorf("shared-space remember description missing shared tip: %q", rememberDesc)
	}

	// Call remember -> adapter binds Task = "task-bound-99".
	callAndReadText := func(id int, name string, args map[string]any) (string, bool) {
		t.Helper()
		resp := mcpRoundTrip(t, inW, reader, map[string]any{
			"jsonrpc": "2.0",
			"id":      id,
			"method":  "tools/call",
			"params":  map[string]any{"name": name, "arguments": args},
		})
		res, _ := resp.Result.(map[string]any)
		isErr, _ := res["isError"].(bool)
		content, _ := res["content"].([]any)
		if len(content) == 0 {
			t.Fatalf("empty tool content for %s: %+v", name, resp)
		}
		first, _ := content[0].(map[string]any)
		text, _ := first["text"].(string)
		return text, isErr
	}

	txt, isErr := callAndReadText(3, UserMemoryToolRemember, map[string]any{"text": "default cluster is prod-east"})
	if isErr || txt != "Saved personal memory." || strings.Contains(txt, "n-42") {
		t.Fatalf("remember = (%q, err=%v), want %q with no internal id", txt, isErr, "Saved personal memory.")
	}
	if got := caller.last(); got.Task != "task-bound-99" || got.Op != lib.UserMemoryOpRemember || got.Text != "default cluster is prod-east" {
		t.Fatalf("remember ask = %+v", got)
	}

	txt, isErr = callAndReadText(4, UserMemoryToolList, map[string]any{})
	if isErr || !strings.Contains(txt, "[n-42] default cluster is prod-east") {
		t.Fatalf("list_memories = (%q, err=%v)", txt, isErr)
	}

	txt, isErr = callAndReadText(5, UserMemoryToolForget, map[string]any{"id": "n-42"})
	if isErr || txt != userMemoryMsgForgotOne {
		t.Fatalf("forget = (%q, err=%v), want %q", txt, isErr, userMemoryMsgForgotOne)
	}

	// forget_all with unexpected arguments (e.g. scope=shared or id) must be
	// refused locally and NEVER forward a personal wipe to the gateway!
	callsBefore := caller.count()
	txt, isErr = callAndReadText(60, UserMemoryToolForgetAll, map[string]any{"scope": lib.UserMemoryScopeShared})
	if !isErr || txt != userMemoryErrForgetAllScope {
		t.Fatalf("forget_all(scope=shared) = (%q, err=%v), want %q", txt, isErr, userMemoryErrForgetAllScope)
	}
	txt, isErr = callAndReadText(61, UserMemoryToolForgetAll, map[string]any{"id": "n-42"})
	if !isErr || txt != userMemoryErrForgetAllArgs {
		t.Fatalf("forget_all(id=n-42) = (%q, err=%v), want %q", txt, isErr, userMemoryErrForgetAllArgs)
	}
	if caller.count() != callsBefore {
		t.Fatalf("rejected forget_all calls forwarded %d requests to gateway, want 0", caller.count()-callsBefore)
	}

	txt, isErr = callAndReadText(6, UserMemoryToolForgetAll, map[string]any{})
	if isErr || txt != userMemoryMsgForgotAll {
		t.Fatalf("forget_all = (%q, err=%v), want %q", txt, isErr, userMemoryMsgForgotAll)
	}
	if got := caller.last(); got.Task != "task-bound-99" || got.Op != lib.UserMemoryOpForgetAll {
		t.Fatalf("forget_all ask = %+v", got)
	}

	// Gateway refusal propagates cleanly as tool error without leaking internals.
	caller.mu.Lock()
	caller.fn = func(context.Context, lib.UserMemoryAsk) (lib.UserMemoryAnswer, error) {
		return lib.UserMemoryAnswer{OK: false, Error: "personal memory is unavailable in a shared group conversation"}, nil
	}
	caller.mu.Unlock()
	txt, isErr = callAndReadText(7, UserMemoryToolRemember, map[string]any{"text": "private fact"})
	if !isErr || !strings.Contains(txt, "shared group conversation") {
		t.Fatalf("refusal = (%q, err=%v), want tool error", txt, isErr)
	}

	// Transport failure reports unavailable without crashing.
	caller.mu.Lock()
	caller.fn = func(context.Context, lib.UserMemoryAsk) (lib.UserMemoryAnswer, error) {
		return lib.UserMemoryAnswer{}, errors.New("nats timeout")
	}
	caller.mu.Unlock()
	txt, isErr = callAndReadText(8, UserMemoryToolList, map[string]any{})
	if !isErr || txt != userMemoryMsgUnavailable {
		t.Fatalf("transport error = (%q, err=%v), want %q", txt, isErr, userMemoryMsgUnavailable)
	}
}

func TestUserMemoryMCP_ValidationAndMissingSocket(t *testing.T) {
	t.Parallel()
	absent := filepath.Join(t.TempDir(), "absent.sock")
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		_ = ServeUserMemoryMCP(ctx, inR, outW, absent, "", slog.New(slog.NewTextHandler(io.Discard, nil)))
	}()
	defer func() {
		_ = inW.Close()
		_ = outR.Close()
	}()
	reader := bufio.NewReader(outR)

	cases := []struct {
		name    string
		tool    string
		args    map[string]any
		wantSub string
	}{
		{"empty text", UserMemoryToolRemember, map[string]any{"text": "   "}, userMemoryErrTextRequired},
		{"too long text", UserMemoryToolRemember, map[string]any{"text": strings.Repeat("a", lib.UserMemoryMaxEntryBytes+1)}, userMemoryErrTextTooLong},
		{"bad scope", UserMemoryToolRemember, map[string]any{"text": "ok", "scope": "global"}, userMemoryErrInvalidScope},
		{"unknown arg on remember", UserMemoryToolRemember, map[string]any{"text": "ok", "user_id": "victim"}, userMemoryErrBadArgs},
		{"empty id", UserMemoryToolForget, map[string]any{"id": ""}, userMemoryErrIDRequired},
		{"too long id", UserMemoryToolForget, map[string]any{"id": strings.Repeat("q", lib.UserMemoryForgetQueryMaxBytes+1)}, userMemoryErrIDTooLong},
		{"forget_all shared scope", UserMemoryToolForgetAll, map[string]any{"scope": lib.UserMemoryScopeShared}, userMemoryErrForgetAllScope},
		{"forget_all extra arg", UserMemoryToolForgetAll, map[string]any{"foo": "bar"}, userMemoryErrForgetAllArgs},
		{"unknown tool", "delete_database", map[string]any{}, userMemoryErrUnknownTool},
		{"missing socket", UserMemoryToolList, map[string]any{}, userMemoryMsgUnavailable},
	}
	for i, tc := range cases {
		resp := mcpRoundTrip(t, inW, reader, map[string]any{
			"jsonrpc": "2.0",
			"id":      i + 1,
			"method":  "tools/call",
			"params":  map[string]any{"name": tc.tool, "arguments": tc.args},
		})
		res, _ := resp.Result.(map[string]any)
		isErr, _ := res["isError"].(bool)
		content, _ := res["content"].([]any)
		first, _ := content[0].(map[string]any)
		text, _ := first["text"].(string)
		if !isErr || !strings.Contains(text, tc.wantSub) {
			t.Errorf("%s: got (%q, err=%v), want err containing %q", tc.name, text, isErr, tc.wantSub)
		}
		if strings.Contains(text, absent) {
			t.Errorf("%s: tool error leaked internal socket path %q: %q", tc.name, absent, text)
		}
	}
}

func TestUserMemoryMCP_CoreAgentGrantsAndCheckMCPNames(t *testing.T) {
	t.Parallel()
	del := delegateTemplate("/scratch/d.sock")
	mem := userMemoryTemplate("/scratch/m.sock")
	if err := toolgrant.CheckMCPNames(map[string][]string{
		del.Name: del.Tools,
		mem.Name: mem.Tools,
	}); err != nil {
		t.Fatalf("CheckMCPNames(a2a + memory) failed: %v", err)
	}

	if got := turnUserMemoryServer(mem, false, "/scratch/m.sock", lib.UserMemoryStateAttributed); got != nil {
		t.Fatalf("disabled turnUserMemoryServer = %+v, want nil", got)
	}
	if got := turnUserMemoryServer(mem, true, "", lib.UserMemoryStateAttributed); got != nil {
		t.Fatalf("empty socket turnUserMemoryServer = %+v, want nil", got)
	}

	turn := turnUserMemoryServer(mem, true, "/scratch/m-turn1.sock", lib.UserMemoryStateAttributed)
	if turn == nil || turn.Env[EnvUserMemorySocket] != "/scratch/m-turn1.sock" || turn.Env[EnvUserMemoryState] != lib.UserMemoryStateAttributed {
		t.Fatalf("turnUserMemoryServer = %+v", turn)
	}
	if mem.Env[EnvUserMemorySocket] != "/scratch/m.sock" {
		t.Fatalf("turnUserMemoryServer mutated template: %+v", mem.Env)
	}

	base := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}, nil)
	d, err := withMCPGrant(base, turn)
	if err != nil {
		t.Fatalf("withMCPGrant: %v", err)
	}
	line, err := turnDriver(d, nil, del, turn).EncodeUser("hello")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(line, &env); err != nil {
		t.Fatal(err)
	}
	for _, tool := range UserMemoryTools() {
		rule := "mcp:" + UserMemoryMCPServer + "_" + tool
		if !slices.Contains(env.Policy.Allow, rule) || !slices.Contains(env.Policy.Allow, rule+" *") {
			t.Errorf("policy allow missing %q: %v", rule, env.Policy.Allow)
		}
	}
}

func TestUserMemoryRPC_NATSRoundTrip(t *testing.T) {
	t.Parallel()
	natsURL := startServer(t)
	nc, err := nats.Connect(natsURL)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()

	const pod = "chat-otter-mem1"
	sub, err := nc.Subscribe(lib.UserMemoryAskSubject(pod), func(m *nats.Msg) {
		ask, err := lib.ParseUserMemoryAsk(m.Data)
		if err != nil {
			t.Errorf("ParseUserMemoryAsk: %v", err)
			return
		}
		if !lib.ValidUserMemoryReplySubject(pod, m.Reply) {
			t.Errorf("invalid reply subject %q for pod %q", m.Reply, pod)
			return
		}
		raw, _ := lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{
			OK:   true,
			Note: &lib.UserMemoryEntry{ID: "n-1", Scope: lib.UserMemoryScopePersonal, Text: ask.Text},
		})
		_ = m.Respond(raw)
	})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}

	caller := natsUserMemoryCaller{nc: nc, pod: pod, timeout: 3 * time.Second}
	ans, err := caller.Call(context.Background(), lib.UserMemoryAsk{
		Op:   lib.UserMemoryOpRemember,
		Task: "task-nats-1",
		Text: "prefer yaml output",
	})
	if err != nil || !ans.OK || ans.Note == nil || ans.Note.ID != "n-1" {
		t.Fatalf("natsUserMemoryCaller.Call = %+v, err=%v", ans, err)
	}
}

func TestUserMemoryMCP_AdapterTurnGatingAcrossReusedTurns(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-memturn"
	dir := t.TempDir()
	memSock := userMemorySock(t)
	const memPromptMarker = "USER-MEMORY-PROMPT-MARKER"

	enabledPart, err := lib.UserMemoryEnabledPart(lib.UserMemoryEnabled{State: lib.UserMemoryStateAttributed})
	if err != nil {
		t.Fatal(err)
	}
	submitWithParts(t, c, session, "task-mem-1", "remember my cluster is staging-9", enabledPart)

	cfg := reuseConfig(url, "task-mem-1", session, recordingCoreAgentStub(t, dir))
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}, nil)
	cfg.UserMemorySocket = memSock
	cfg.UserMemoryMCP = userMemoryTemplate(memSock)
	cfg.UserMemoryInstructions = []string{memPromptMarker}
	useRespawnScope(t)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-mem-1", lib.StateCompleted)

	// Turn 1 had userMemoryEnabled: gets memory server with randomized socket,
	// allow rules, and memory instructions; socket is cleaned up once turn ends.
	first := readEnvelope(t, dir, 1)
	var foundServer *coreagentwire.MCPServer
	for i := range first.MCP {
		if first.MCP[i].Name == UserMemoryMCPServer {
			foundServer = &first.MCP[i]
		}
	}
	if foundServer == nil {
		t.Fatalf("turn 1 missing %q MCP server: %+v", UserMemoryMCPServer, first.MCP)
	}
	turnSock := foundServer.Env[EnvUserMemorySocket]
	if turnSock == "" || turnSock == memSock {
		t.Errorf("reused pod turn 1 memory socket = %q, want randomized path distinct from %q", turnSock, memSock)
	}
	if foundServer.Env[EnvUserMemoryState] != lib.UserMemoryStateAttributed {
		t.Errorf("turn 1 memory state = %q, want %q", foundServer.Env[EnvUserMemoryState], lib.UserMemoryStateAttributed)
	}
	if !slices.Contains(first.Instructions, memPromptMarker) {
		t.Errorf("turn 1 missing memory instructions: %q", first.Instructions)
	}
	if !slices.Contains(first.Policy.Allow, "mcp:memory_remember") {
		t.Errorf("turn 1 missing mcp:memory_remember allow rule: %v", first.Policy.Allow)
	}
	if _, err := os.Stat(turnSock); !os.IsNotExist(err) {
		t.Errorf("turn 1 memory socket %q outlived the turn (err=%v)", turnSock, err)
	}

	// Turn 2 has NO userMemoryEnabled part (memory off or wake): zero memory
	// server, zero memory allow rules, zero memory instructions.
	submitWithParts(t, c, session, "task-mem-2", "follow-up with memory off")
	waitRun(t, dir, "envelope", 2)
	waitState(t, c, session, "task-mem-2", lib.StateCompleted)

	second := readEnvelope(t, dir, 2)
	for _, s := range second.MCP {
		if s.Name == UserMemoryMCPServer {
			t.Errorf("turn 2 without userMemoryEnabled carried memory MCP server: %+v", s)
		}
	}
	if slices.Contains(second.Instructions, memPromptMarker) {
		t.Errorf("turn 2 without userMemoryEnabled carried memory instructions: %q", second.Instructions)
	}
	if slices.Contains(second.Policy.Allow, "mcp:memory_remember") {
		t.Errorf("turn 2 without userMemoryEnabled carried memory allow rule: %v", second.Policy.Allow)
	}

	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("adapter did not exit after cancel")
	}
}
