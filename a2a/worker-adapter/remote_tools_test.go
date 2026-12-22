package workeradapter

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

func askRemoteToolErr(sock, raw string) (lib.SessionToolResponse, error) {
	c, err := net.DialTimeout("unix", sock, 5*time.Second)
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("dial %s: %w", sock, err)
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := c.Write([]byte(raw + "\n")); err != nil {
		return lib.SessionToolResponse{}, err
	}
	line, err := bufio.NewReader(c).ReadBytes('\n')
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("read reply: %w", err)
	}
	resp, err := lib.ParseSessionToolResponse(line)
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("parse reply %q: %w", line, err)
	}
	return resp, nil
}

func askRemoteTool(t *testing.T, sock, raw string) lib.SessionToolResponse {
	t.Helper()
	resp, err := askRemoteToolErr(sock, raw)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

type blockingToolCaller struct{ started chan struct{} }

func (b blockingToolCaller) Call(ctx context.Context, _ lib.SessionToolRequest) (lib.SessionToolResponse, error) {
	close(b.started)
	<-ctx.Done()
	return lib.SessionToolResponse{}, ctx.Err()
}

func TestSessionToolsSocketAndNATSRoundTrip(t *testing.T) {
	url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)

	const pod, taskID = "chat-rt-1", "task-rt-1"
	var natsCalls atomic.Int32
	sub, err := nc.Subscribe(lib.SessionToolAskSubject(pod), func(msg *nats.Msg) {
		natsCalls.Add(1)
		if !lib.ValidSessionToolReplySubject(pod, msg.Reply) {
			t.Errorf("unexpected reply subject %q", msg.Reply)
			return
		}
		req, err := lib.ParseSessionToolRequest(msg.Data)
		if err != nil || req.TaskID != taskID {
			t.Errorf("NATS request = (%+v, %v), want taskID %q", req, err, taskID)
			return
		}
		if req.Tool == "notes_slow" {
			return
		}
		out, _ := lib.MarshalSessionToolResponse(lib.SessionToolResponse{Result: "ok:" + req.Tool + ":" + string(req.Args)})
		_ = msg.Respond(out)
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
	_ = nc.Flush()

	sock := delegateSock(t)
	caller := natsSessionToolCaller{nc: nc, pod: pod, timeout: 150 * time.Millisecond}
	stop, err := startSessionToolsListener(context.Background(), sock, taskID, map[string]bool{"notes_search": true, "notes_slow": true}, caller, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	defer stop()

	if info, err := os.Stat(sock); err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("socket mode = %v (err %v), want 0600", info, err)
	}
	if resp := askRemoteTool(t, sock, `{"tool":"notes_search","args":{"q":"pods"}}`); resp.Error != "" || resp.Result != `ok:notes_search:{"q":"pods"}` {
		t.Fatalf("notes_search = %+v", resp)
	}

	// Spoofed taskId, unprojected tool, and boundary oversize (pushed past cap by taskId) never touch NATS.
	before := natsCalls.Load()
	if r := askRemoteTool(t, sock, `{"taskId":"spoofed","tool":"notes_search","args":{}}`); r.Error != remoteToolErrUnreadable {
		t.Fatalf("spoofed taskId = %+v", r)
	}
	if r := askRemoteTool(t, sock, `{"tool":"other_tool","args":{}}`); r.Error != remoteToolErrNotAllowed {
		t.Fatalf("unprojected = %+v", r)
	}
	const overhead = len(`{"tool":"notes_search","args":{"q":""}}`)
	boundary := `{"tool":"notes_search","args":{"q":"` + strings.Repeat("x", lib.SessionToolRequestMaxBytes-overhead-4) + `"}}`
	if r := askRemoteTool(t, sock, boundary); r.Error != remoteToolErrArgsTooBig {
		t.Fatalf("boundary oversize = %+v, want %q", r, remoteToolErrArgsTooBig)
	}
	if natsCalls.Load() != before {
		t.Fatalf("rejected calls touched NATS: %d -> %d", before, natsCalls.Load())
	}
	if r := askRemoteTool(t, sock, `{"tool":"notes_slow","args":{}}`); r.Error != remoteToolErrUnavailable {
		t.Fatalf("timeout = %+v", r)
	}

	sock2 := delegateSock(t)
	blk := blockingToolCaller{started: make(chan struct{})}
	stop2, err := startSessionToolsListener(context.Background(), sock2, taskID, map[string]bool{"notes_search": true}, blk, nil)
	if err != nil {
		t.Fatal(err)
	}
	type askOutcome struct {
		resp lib.SessionToolResponse
		err  error
	}
	gotCh := make(chan askOutcome, 1)
	go func() {
		resp, err := askRemoteToolErr(sock2, `{"tool":"notes_search","args":{}}`)
		gotCh <- askOutcome{resp: resp, err: err}
	}()
	select {
	case <-blk.started:
	case got := <-gotCh:
		t.Fatalf("call returned before handler started: resp=%+v err=%v", got.resp, got.err)
	}
	stop2()
	if got := <-gotCh; got.err != nil || got.resp.Error != remoteToolErrTurnEnded {
		t.Fatalf("canceled call = (%+v, %v), want %q", got.resp, got.err, remoteToolErrTurnEnded)
	}
	if _, err := os.Stat(sock2); !os.IsNotExist(err) {
		t.Fatalf("socket still exists after stop: %v", err)
	}
}

func TestStartTurnRemoteToolsFilteringEncodingAndGuards(t *testing.T) {
	part, err := lib.SessionToolsPart(lib.SessionToolsPayload{Tools: []lib.SessionToolDecl{
		{Name: "notes_search", Description: "Search notes", Parameters: json.RawMessage(`{"type":"object"}`), ReadOnly: true},
		{Name: "read_file", Description: "builtin"},
		{Name: "load_skill", Description: "skill"},
		{Name: "load_memory", Description: "model"},
		{Name: "transfer_to_agent", Description: "model"},
		{Name: "a2a_delegate", Description: "delegate"},
		{Name: "srv_ping", Description: "persona MCP"},
	}})
	if err != nil {
		t.Fatal(err)
	}
	payload, _ := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "hi"}, part}})
	origin := &lib.Envelope{TaskID: "task-f-1", Payload: payload}
	baseDrv := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
	sock := delegateSock(t)
	a := &adapter{
		cfg: Config{
			Session: "chat-f-1", RemoteToolsEnabled: true, RemoteToolsSocket: sock,
			PersonaMCP: []persona.MCPServer{{Name: "srv", Tools: []string{"ping"}}},
		},
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), taskID: "task-f-1",
	}
	projected, turnSock, stop := a.startTurnRemoteTools(context.Background(), origin, baseDrv)
	defer stop()
	if len(projected) != 1 || projected[0].Name != "notes_search" || !projected[0].ReadOnly || turnSock == "" || turnSock == sock {
		t.Fatalf("projected = %+v sock = %q", projected, turnSock)
	}

	// Schema containing <, >, & at the encoded cap must not be HTML-escaped by EncodeUser.
	const schemaWrap = len(`{"type":"object","description":""}`)
	const htmlSample = `<>&<>&`
	const htmlEscapedOverhead = len(htmlSample) * 5
	rawHTML := json.RawMessage(`{"type":"object","description":"` + strings.Repeat("a", lib.SessionToolParamsMaxBytes-schemaWrap-len(htmlSample)-htmlEscapedOverhead) + htmlSample + `"}`)
	raw, err := withRemoteTools(baseDrv, []lib.SessionToolDecl{{Name: "notes_search", Description: "d", Parameters: rawHTML}}, turnSock).EncodeUser("hello")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), `\u003c`) {
		t.Fatal("EncodeUser HTML-escaped <, >, & in parameters")
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(raw, &env); err != nil || len(env.RemoteTools) != 1 || len(env.RemoteTools[0].Parameters) != len(rawHTML) || env.RemoteToolSocket != turnSock {
		t.Fatalf("encoded envelope = %+v (err %v)", env, err)
	}
	if err := lib.ValidateSessionTools(env.RemoteTools); err != nil {
		t.Fatalf("ValidateSessionTools on unescaped schema: %v", err)
	}
	if baseRaw, _ := baseDrv.EncodeUser("next"); strings.Contains(string(baseRaw), "remote_tool_socket") {
		t.Fatalf("base driver mutated: %s", baseRaw)
	}

	badPayload, _ := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "data", Data: json.RawMessage(`{"sessionTools":{"tools":[{"name":"BAD"}]}}`)}}})
	for name, tc := range map[string]struct {
		a    *adapter
		orig *lib.Envelope
		drv  Driver
	}{
		"disabled":         {&adapter{cfg: Config{RemoteToolsEnabled: false, RemoteToolsSocket: sock}, log: a.log}, origin, baseDrv},
		"profile executor": {&adapter{cfg: Config{RemoteToolsEnabled: true, ProfileExecutor: true, RemoteToolsSocket: sock}, log: a.log}, origin, baseDrv},
		"dispatched":       {&adapter{cfg: Config{RemoteToolsEnabled: true, RemoteToolsSocket: sock}, dispatched: true, log: a.log}, origin, baseDrv},
		"agy driver":       {a, origin, agyDriver{}},
		"malformed part":   {a, &lib.Envelope{TaskID: "t", Payload: badPayload}, baseDrv},
	} {
		tools, s, st := tc.a.startTurnRemoteTools(context.Background(), tc.orig, tc.drv)
		st()
		if len(tools) != 0 || s != "" {
			t.Errorf("%s: got tools=%v sock=%q, want inert", name, tools, s)
		}
	}
}

func TestSessionToolsLifecycleRespawnAndHalt(t *testing.T) {
	part, err := lib.SessionToolsPart(lib.SessionToolsPayload{Tools: []lib.SessionToolDecl{{Name: "notes_search", Description: "Search", ReadOnly: true}}})
	if err != nil {
		t.Fatal(err)
	}

	t.Run("held steer respawn keeps socket live for proc2", func(t *testing.T) {
		url := startServer(t)
		c := testClient(t, url)
		nc, err := nats.Connect(url)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(nc.Close)
		const session, taskID = "chat-rt-respawn", "task-rt-respawn"
		sub, err := nc.Subscribe(lib.SessionToolAskSubject(session), func(msg *nats.Msg) {
			out, _ := lib.MarshalSessionToolResponse(lib.SessionToolResponse{Result: "respawn-ok"})
			_ = msg.Respond(out)
		})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = sub.Unsubscribe() })
		_ = nc.Flush()

		origin := submitWithParts(t, c, session, taskID, "first", part)
		baseSock := delegateSock(t)
		dir := filepath.Dir(baseSock)
		harness := stub(t, `
n=$(( $(cat `+dir+`/runs 2>/dev/null || echo 0) + 1 )); echo "$n" > `+dir+`/runs
read -r envline || exit 1
printf '%s' "$envline" | sed -n 's/.*"remote_tool_socket":"\([^"]*\)".*/\1/p' > `+dir+`/sock.$n.tmp && mv `+dir+`/sock.$n.tmp `+dir+`/sock.$n
echo '{"type":"init","session":"s1","model":"m"}'
touch `+dir+`/run$n
gate=`+dir+`/probed; [ "$n" = "1" ] && gate=`+dir+`/steered
i=0; while [ ! -e "$gate" ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done
echo "{\"type\":\"result\",\"text\":\"turn$n\"}"
`)
		cfg := adapterConfig(url, taskID, session, harness)
		cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
		cfg.RemoteToolsEnabled, cfg.RemoteToolsSocket = true, baseSock
		steerHeld := make(chan struct{}, 1)
		cfg.Logger = slog.New(logWatchHandler{onMsg: func(msg string) {
			if msg == "steer held until the turn boundary" {
				select {
				case steerHeld <- struct{}{}:
				default:
				}
			}
		}})
		useRespawnScope(t)
		done := runAdapter(context.Background(), cfg)
		waitPath(t, filepath.Join(dir, "run1"), "proc1 never started")
		publishSteerFor(t, c, origin, session, "second")
		select {
		case <-steerHeld:
		case <-time.After(15 * time.Second):
			t.Fatal("adapter never held steer")
		}
		_ = os.WriteFile(filepath.Join(dir, "steered"), nil, 0o600)
		waitPath(t, filepath.Join(dir, "run2"), "proc2 never started")
		waitPath(t, filepath.Join(dir, "sock.2"), "proc2 never wrote socket")
		sock2 := strings.TrimSpace(mustReadFile(t, filepath.Join(dir, "sock.2")))
		if resp := askRemoteTool(t, sock2, `{"tool":"notes_search","args":{}}`); resp.Error != "" || resp.Result != "respawn-ok" {
			t.Fatalf("proc2 call = %+v, want respawn-ok", resp)
		}
		_ = os.WriteFile(filepath.Join(dir, "probed"), nil, 0o600)
		if out := waitOutcome(t, done, 20*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
			t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
		}
		if _, err := os.Stat(sock2); !os.IsNotExist(err) {
			t.Fatalf("socket %q still exists after completion: %v", sock2, err)
		}
	})

	t.Run("cancel halt unlinks socket before KillGrace", func(t *testing.T) {
		url := startServer(t)
		c := testClient(t, url)
		const session, taskID = "chat-rt-halt", "task-rt-halt"
		origin := submitWithParts(t, c, session, taskID, "search", part)
		baseSock := delegateSock(t)
		dir := filepath.Dir(baseSock)
		sockRecord, termed, armed := filepath.Join(dir, "sockpath"), filepath.Join(dir, "termed"), filepath.Join(dir, "armed")
		harness := stub(t, `
trap 'touch `+termed+`' TERM; touch `+armed+`
read -r envline || exit 1
printf '%s' "$envline" | sed -n 's/.*"remote_tool_socket":"\([^"]*\)".*/\1/p' > `+sockRecord+`.tmp && mv `+sockRecord+`.tmp `+sockRecord+`
echo '{"type":"init","session":"stub-1","model":"m"}'
while true; do sleep 1; done
`)
		cfg := adapterConfig(url, taskID, session, harness)
		cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
		cfg.RemoteToolsEnabled, cfg.RemoteToolsSocket = true, baseSock
		cfg.TaskDeadline, cfg.KillGrace = time.Minute, 4*time.Second
		useRespawnScope(t)
		done := runAdapter(context.Background(), cfg)
		waitPath(t, armed, "stub never armed TERM trap")
		waitPath(t, sockRecord, "stub never recorded remote_tool_socket")
		turnSock := strings.TrimSpace(mustReadFile(t, sockRecord))
		if turnSock == "" {
			t.Fatal("stub recorded empty remote_tool_socket")
		}
		if _, err := os.Stat(turnSock); err != nil {
			t.Fatalf("socket %q missing before cancel: %v", turnSock, err)
		}
		cancelEnv, _ := lib.NewCancelEnvelope(gatewayParty, taskID, origin.ContextID, origin.CorrelationID, lib.WithTo(lib.Party{Session: session}))
		if err := c.Publish(context.Background(), lib.TaskInSubject(session, taskID), cancelEnv); err != nil {
			t.Fatal(err)
		}
		waitPath(t, termed, "stub never received SIGTERM")
		if _, err := os.Stat(turnSock); !os.IsNotExist(err) {
			t.Fatalf("socket %q still exists after halt/SIGTERM: %v", turnSock, err)
		}
		if out := waitOutcome(t, done, 20*time.Second); out.err != nil || out.res.State != lib.StateCanceled {
			t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
		}
	})
}

func mustReadFile(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

type logWatchHandler struct{ onMsg func(string) }

func (h logWatchHandler) Enabled(context.Context, slog.Level) bool { return true }
func (h logWatchHandler) Handle(_ context.Context, r slog.Record) error {
	h.onMsg(r.Message)
	return nil
}
func (h logWatchHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h logWatchHandler) WithGroup(string) slog.Handler      { return h }
