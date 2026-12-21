package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

type funcSessionMCPCaller func(ctx context.Context, req lib.SessionMCPRequest) (lib.SessionMCPResponse, error)

func (f funcSessionMCPCaller) Call(ctx context.Context, req lib.SessionMCPRequest) (lib.SessionMCPResponse, error) {
	return f(ctx, req)
}

func TestSessionMCPStdioToSocketRoundTrip(t *testing.T) {
	if !Withheld(EnvSessionMCPSocket) {
		t.Fatalf("%s must be withheld from shell tool children", EnvSessionMCPSocket)
	}
	sock := delegateSock(t)
	var mu sync.Mutex
	var got []lib.SessionMCPRequest
	caller := funcSessionMCPCaller(func(_ context.Context, req lib.SessionMCPRequest) (lib.SessionMCPResponse, error) {
		mu.Lock()
		got = append(got, req)
		mu.Unlock()
		var msg struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
		}
		_ = json.Unmarshal(req.Payload, &msg)
		switch msg.Method {
		case "initialize":
			return lib.SessionMCPResponse{Payload: json.RawMessage("{\n  \"jsonrpc\": \"2.0\",\n  \"id\": 1,\n  \"result\": {\"protocolVersion\": \"2025-06-18\"}\n}")}, nil
		case "tools/list":
			return lib.SessionMCPResponse{Payload: json.RawMessage(`{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"ping"}]}}`)}, nil
		case "tools/call":
			if string(msg.ID) == `"c3"` {
				return lib.SessionMCPResponse{Error: "tool denied"}, nil
			}
			return lib.SessionMCPResponse{}, errors.New("nats: internal subject leak")
		default:
			return lib.SessionMCPResponse{Error: "unexpected"}, nil
		}
	})
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))
	if _, err := startSessionMCPListener(context.Background(), sock, "task-42", nil, caller, discard); err == nil {
		t.Fatal("empty allowed map accepted")
	}
	stop, err := startSessionMCPListener(context.Background(), sock, "task-42", map[string]bool{"gw": true}, caller, discard)
	if err != nil {
		t.Fatal(err)
	}
	defer stop()
	if info, err := os.Stat(sock); err != nil || info.Mode().Perm() != sessionMCPSockMode {
		t.Fatalf("socket mode = %v (err %v), want 0600", info, err)
	}
	oversized := fmt.Sprintf(`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"pad":"%s"}}`, strings.Repeat("a", lib.SessionMCPRequestMaxBytes))
	in := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":null,"method":"notifications/cancelled"}`,
		`not-json`,
		`[1,2,3]`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`,
		`{"jsonrpc":"2.0","id":"c3","method":"tools/call","params":{"name":"ping"}}`,
		`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"boom"}}`,
		oversized,
	}, "\n") + "\n"
	var out bytes.Buffer
	if err := ServeSessionMCP(context.Background(), strings.NewReader(in), &out, sock, "gw", discard); err != nil {
		t.Fatalf("ServeSessionMCP: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(got) != 4 || len(lines) != 5 {
		t.Fatalf("caller=%d lines=%d (want 4, 5):\n%s", len(got), len(lines), out.String())
	}
	if !strings.Contains(lines[0], `"protocolVersion":"2025-06-18"`) {
		t.Errorf("pretty payload not compacted to one line: %s", lines[0])
	}
	for i, req := range got {
		if req.TaskID != "task-42" || req.Server != "gw" {
			t.Errorf("req[%d] = (%q, %q), want (task-42, gw)", i, req.TaskID, req.Server)
		}
	}
	var errResp3, errResp4, errResp5 rpcResponse
	if json.Unmarshal([]byte(lines[2]), &errResp3) != nil || errResp3.Error == nil || errResp3.Error.Code != jsonRPCServerError || errResp3.Error.Message != "tool denied" || string(errResp3.ID) != `"c3"` {
		t.Errorf("call 3 = %s", lines[2])
	}
	if json.Unmarshal([]byte(lines[3]), &errResp4) != nil || errResp4.Error == nil || errResp4.Error.Message != sessionMCPErrRPCFailed || strings.Contains(lines[3], "nats:") {
		t.Errorf("call 4 = %s", lines[3])
	}
	if json.Unmarshal([]byte(lines[4]), &errResp5) != nil || errResp5.Error == nil || errResp5.Error.Code != jsonRPCServerError || errResp5.Error.Message != sessionMCPErrTooLarge || string(errResp5.ID) != "5" {
		t.Errorf("oversized reply = %s", lines[4])
	}

	// Unknown JSON field (spoofed taskId) and unprojected servers refused without calling caller.
	for _, raw := range []string{
		`{"server":"gw","payload":{"jsonrpc":"2.0","id":9},"taskId":"spoofed"}`,
		`{"server":"a2a","payload":{"jsonrpc":"2.0","id":10}}`,
		`{"server":"other","payload":{"jsonrpc":"2.0","id":11}}`,
	} {
		c, err := net.Dial("unix", sock)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = c.Write([]byte(raw + "\n"))
		var rawResp lib.SessionMCPResponse
		err = json.NewDecoder(c).Decode(&rawResp)
		_ = c.Close()
		if err != nil || rawResp.Error != sessionMCPErrBadRequest || len(rawResp.Payload) != 0 || len(got) != 4 {
			t.Fatalf("raw %s reply = %+v (err %v, calls %d)", raw, rawResp, err, len(got))
		}
	}
}

func TestSessionMCPNATSCallerAndPreCanceledContext(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	gw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	defer gw.Close()

	var seen atomic.Int32
	if _, err := gw.Subscribe(lib.SessionMCPAskWildcard, func(m *nats.Msg) {
		seen.Add(1)
		if m.Subject != lib.SessionMCPAskSubject("chat-pod-1") || !lib.ValidSessionMCPReplySubject("chat-pod-1", m.Reply) {
			return
		}
		if req, err := lib.ParseSessionMCPRequest(m.Data); err != nil || req.TaskID != "t-1" || req.Server != "gw" {
			return
		}
		data, _ := lib.MarshalSessionMCPResponse(lib.SessionMCPResponse{Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"result":{"ok":true}}`)})
		_ = m.Respond(data)
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()

	caller := natsSessionMCPCaller{nc: nc, pod: "chat-pod-1", timeout: 3 * time.Second}
	canceledCtx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := caller.Call(canceledCtx, lib.SessionMCPRequest{TaskID: "t-1", Server: "gw", Payload: json.RawMessage(`{"id":1}`)}); !errors.Is(err, context.Canceled) {
		t.Fatalf("pre-canceled Call err = %v, want context.Canceled", err)
	}
	_ = nc.Flush()
	_ = gw.Flush()
	if seen.Load() != 0 {
		t.Fatalf("pre-canceled Call published %d messages, want 0", seen.Load())
	}
	resp, err := caller.Call(context.Background(), lib.SessionMCPRequest{TaskID: "t-1", Server: "gw", Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"ping"}`)})
	if err != nil || !strings.Contains(string(resp.Payload), `"ok":true`) || seen.Load() != 1 {
		t.Fatalf("live Call = %+v (err %v, seen %d)", resp, err, seen.Load())
	}
}

func TestSessionMCPStopAndSuperviseHaltBeforeKillGrace(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	c := testClient(t, url)
	gw, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer gw.Close()

	const session, taskID = "chat-mcp-halt", "task-mcp-halt-1"
	askCh := make(chan *nats.Msg, 1)
	if _, err := gw.Subscribe(lib.SessionMCPAskSubject(session), func(m *nats.Msg) { askCh <- m }); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()

	part, err := lib.SessionMCPPart(lib.SessionMCPPayload{Servers: []lib.SessionMCPServer{{Name: "gw", Tools: []string{"ping"}}}})
	if err != nil {
		t.Fatal(err)
	}
	origin := submitWithParts(t, c, session, taskID, "hold open", part)
	dir := t.TempDir()
	harness := stub(t, fmt.Sprintf("dir=%q\ntrap '' TERM\nread -r first || exit 1\nprintf '%%s' \"$first\" > \"$dir/envelope.1.tmp\" && mv \"$dir/envelope.1.tmp\" \"$dir/envelope.1\"\necho '{\"type\":\"init\",\"session\":\"s-halt\",\"model\":\"m\"}'\nwhile [ ! -f \"$dir/release\" ]; do sleep 0.05; done\n", dir))
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
	cfg.SessionMCPCommand = "/usr/local/bin/worker-adapter"
	cfg.SessionMCPSocket = delegateSock(t)
	cfg.KillGrace = 10 * time.Second
	done := runAdapter(context.Background(), cfg)
	t.Cleanup(func() { _ = os.WriteFile(filepath.Join(dir, "release"), nil, 0o600) })

	waitPath(t, filepath.Join(dir, "envelope.1"), "stub never wrote envelope")
	env := readEnvelope(t, dir, 1)
	if len(env.MCP) != 1 {
		t.Fatalf("MCP servers = %+v, want 1", env.MCP)
	}
	sock := env.MCP[0].Env[EnvSessionMCPSocket]

	respCh := make(chan lib.SessionMCPResponse, 1)
	go func() {
		conn, derr := net.Dial("unix", sock)
		if derr != nil {
			respCh <- lib.SessionMCPResponse{Error: derr.Error()}
			return
		}
		defer conn.Close()
		_, _ = conn.Write([]byte(`{"server":"gw","payload":{"jsonrpc":"2.0","id":1,"method":"tools/call"}}` + "\n"))
		var r lib.SessionMCPResponse
		_ = json.NewDecoder(conn).Decode(&r)
		respCh <- r
	}()
	select {
	case msg := <-askCh:
		if req, err := lib.ParseSessionMCPRequest(msg.Data); err != nil || req.TaskID != taskID || req.Server != "gw" {
			t.Fatalf("ask = %+v (err %v)", req, err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("in-flight MCP RPC never reached NATS")
	}

	cancelEnv, err := lib.NewCancelEnvelope(gatewayParty, taskID, origin.ContextID, origin.CorrelationID, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(context.Background(), lib.TaskInSubject(session, taskID), cancelEnv); err != nil {
		t.Fatal(err)
	}
	select {
	case resp := <-respCh:
		if resp.Error != sessionMCPErrTurnEnded {
			t.Fatalf("aborted RPC = %+v, want %q", resp, sessionMCPErrTurnEnded)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("in-flight RPC was not aborted before KillGrace")
	}
	if _, err := os.Stat(sock); !os.IsNotExist(err) {
		t.Fatalf("socket still exists before KillGrace: %v", err)
	}
	_ = os.WriteFile(filepath.Join(dir, "release"), nil, 0o600)
	if out := waitOutcome(t, done, 15*time.Second); out.err != nil || out.res.State != lib.StateCanceled {
		t.Fatalf("run = %+v, want canceled", out)
	}
}

func TestSessionMCPFailOpenReuseAndProfileMode(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-mcp-reuse"
	dir := t.TempDir()
	validPart, err := lib.SessionMCPPart(lib.SessionMCPPayload{Servers: []lib.SessionMCPServer{{Name: "gw", Tools: []string{"ping"}}}})
	if err != nil {
		t.Fatal(err)
	}
	submitWithParts(t, c, session, "task-r1", "turn 1", validPart)

	var logs bytes.Buffer
	cfg := reuseConfig(url, "task-r1", session, recordingCoreAgentStub(t, dir))
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}, nil)
	cfg.SessionMCPCommand = "/usr/local/bin/worker-adapter"
	cfg.SessionMCPSocket = delegateSock(t)
	cfg.Logger = slog.New(slog.NewTextHandler(&logs, nil))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-r1", lib.StateCompleted)

	env1 := readEnvelope(t, dir, 1)
	if len(env1.MCP) != 1 || env1.MCP[0].Name != "gw" || !slices.Equal(env1.MCP[0].Args, []string{SessionMCPCommand, "gw"}) || env1.MCP[0].Env[EnvSessionMCPSocket] == "" ||
		!slices.Contains(env1.Policy.Allow, "mcp:gw_ping") || !slices.Contains(env1.Policy.Allow, "mcp:gw_ping *") {
		t.Fatalf("turn 1 = mcp:%+v allow:%v", env1.MCP, env1.Policy.Allow)
	}

	submit(t, c, session, "task-r2", "turn 2")
	waitRun(t, dir, "envelope", 2)
	waitState(t, c, session, "task-r2", lib.StateCompleted)
	if env2 := readEnvelope(t, dir, 2); len(env2.MCP) != 0 || slices.Contains(env2.Policy.Allow, "mcp:gw_ping") {
		t.Fatalf("turn 2 kept session MCP: mcp=%+v allow=%v", env2.MCP, env2.Policy.Allow)
	}

	badPart := lib.Part{Kind: "data", Data: json.RawMessage(`{"sessionMCP":{"servers":[{"name":"bad-name","tools":["x"]}]}}`)}
	submitWithParts(t, c, session, "task-r3", "turn 3", badPart)
	waitRun(t, dir, "envelope", 3)
	waitState(t, c, session, "task-r3", lib.StateCompleted)
	if env3 := readEnvelope(t, dir, 3); len(env3.MCP) != 0 || !strings.Contains(logs.String(), "ignoring malformed part") {
		t.Fatalf("turn 3 malformed: mcp=%+v logs=%q", env3.MCP, logs.String())
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)

	pdir := t.TempDir()
	submitWithParts(t, c, "cluster", "task-prof-mcp", "profile turn", validPart)
	pcfg := adapterConfig(url, "task-prof-mcp", "", recordingCoreAgentStub(t, pdir))
	pcfg.Profile, pcfg.ProfileExecutor = "cluster", true
	pcfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
	pcfg.SessionMCPCommand = "/usr/local/bin/worker-adapter"
	pcfg.SessionMCPSocket = delegateSock(t)
	if out := waitOutcome(t, runAdapter(context.Background(), pcfg), 30*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("profile run = %+v", out)
	}
	if penv := readEnvelope(t, pdir, 1); len(penv.MCP) != 0 {
		t.Fatalf("profile mode projected session MCP: %+v", penv.MCP)
	}

	// Colliding names ("a2a", PersonaMCP) are skipped and refused on the socket; dispatched tasks project none.
	collidePart, err := lib.SessionMCPPart(lib.SessionMCPPayload{Servers: []lib.SessionMCPServer{
		{Name: persona.ReservedServer, Tools: []string{"delegate"}},
		{Name: relayServer.Name, Tools: []string{"search_documents"}},
		{Name: "gw", Tools: []string{"ping"}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	rawMsg, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "hi"}, collidePart}})
	if err != nil {
		t.Fatal(err)
	}
	drv := NewCoreAgentDriver(coreagentwire.Policy{}, nil)
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))
	dispatchedAdapter := &adapter{cfg: Config{SessionMCPCommand: "/bin/wa", SessionMCPSocket: delegateSock(t)}, dispatched: true, taskID: "t-disp", log: discard}
	if wire, stop := dispatchedAdapter.startTurnSessionMCP(context.Background(), &lib.Envelope{Payload: rawMsg}, drv); len(wire) != 0 {
		stop()
		t.Fatalf("dispatched task projected session MCP: %+v", wire)
	}
	collideAdapter := &adapter{cfg: Config{SessionMCPCommand: "/bin/wa", SessionMCPSocket: delegateSock(t), PersonaMCP: []persona.MCPServer{relayServer}}, taskID: "t-col", log: discard}
	wire, stop := collideAdapter.startTurnSessionMCP(context.Background(), &lib.Envelope{Payload: rawMsg}, drv)
	defer stop()
	if len(wire) != 1 || wire[0].Name != "gw" {
		t.Fatalf("collision projection = %+v, want gw alone", wire)
	}
	for _, blocked := range []string{persona.ReservedServer, relayServer.Name} {
		conn, derr := net.Dial("unix", wire[0].Env[EnvSessionMCPSocket])
		if derr != nil {
			t.Fatal(derr)
		}
		_, _ = conn.Write([]byte(fmt.Sprintf(`{"server":%q,"payload":{"jsonrpc":"2.0","id":1}}`+"\n", blocked)))
		var r lib.SessionMCPResponse
		err = json.NewDecoder(conn).Decode(&r)
		_ = conn.Close()
		if err != nil || r.Error != sessionMCPErrBadRequest {
			t.Fatalf("colliding server %q on socket = %+v (err %v), want bad request", blocked, r, err)
		}
	}
}

func TestCoreAgentTurnMCPProjectsSessionServersAndGrants(t *testing.T) {
	extra := coreagentwire.MCPServer{Name: "gw", Command: "/bin/wa", Args: []string{SessionMCPCommand, "gw"}, Env: map[string]string{EnvSessionMCPSocket: "/tmp/s.sock"}, Tools: []string{"ping"}}
	got := coreAgentTurnMCP([]persona.MCPServer{relayServer}, delegateTemplate("/tmp/d.sock"), extra)
	if len(got) != 3 || got[0].Name != relayServer.Name || got[1].Name != persona.ReservedServer || got[2].Name != "gw" {
		t.Fatalf("servers = %+v", got)
	}
	base := NewCoreAgentDriver(coreagentwire.Policy{Allow: []string{"read_file:/workspace/*"}}, nil)
	granted, err := withMCPGrants(base, []coreagentwire.MCPServer{extra})
	if err != nil || !slices.Equal(granted.(coreAgentDriver).Policy.Allow, []string{"read_file:/workspace/*", "mcp:gw_ping", "mcp:gw_ping *"}) {
		t.Fatalf("granted = %v (err %v)", granted, err)
	}
	if _, err := withMCPGrants(base, []coreagentwire.MCPServer{{Name: "bad name", Tools: []string{"ping"}}}); err == nil {
		t.Fatal("invalid server name rendered a grant")
	}
}
