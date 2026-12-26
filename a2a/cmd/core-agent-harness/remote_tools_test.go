package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	adkagent "google.golang.org/adk/v2/agent"
	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/agent"
	"github.com/go-steer/core-agent/v3/pkg/permissions"
	"github.com/go-steer/core-agent/v3/pkg/tools"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

func remoteToolSock(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "rt")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	return filepath.Join(dir, "t.sock")
}

type stubAgentCtx struct {
	adkagent.Context
	ctx context.Context
}

func (s stubAgentCtx) Deadline() (time.Time, bool) { return s.ctx.Deadline() }
func (s stubAgentCtx) Done() <-chan struct{}       { return s.ctx.Done() }
func (s stubAgentCtx) Err() error                  { return s.ctx.Err() }
func (s stubAgentCtx) Value(key any) any           { return s.ctx.Value(key) }

func startFakeRemoteSocket(t *testing.T, sock string, fn func(lib.SessionToolCall, net.Conn)) {
	t.Helper()
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				if line, err := bufio.NewReader(conn).ReadBytes('\n'); err == nil {
					if call, err := lib.ParseSessionToolCall(line); err == nil {
						fn(call, conn)
					}
				}
			}(c)
		}
	}()
}

func TestRemoteToolBuildPackHintsAndRun(t *testing.T) {
	if sets, err := buildRemoteTools(nil, ""); err != nil || sets != nil {
		t.Fatalf("empty decls = %v, %v", sets, err)
	}
	if _, err := buildRemoteTools([]lib.SessionToolDecl{{Name: "notes_get", Description: "get"}}, ""); err == nil {
		t.Fatal("missing socket path accepted")
	}

	sock := remoteToolSock(t)
	var mu sync.Mutex
	var calls []lib.SessionToolCall
	hang := make(chan struct{})
	t.Cleanup(func() { close(hang) })
	startFakeRemoteSocket(t, sock, func(call lib.SessionToolCall, conn net.Conn) {
		mu.Lock()
		calls = append(calls, call)
		mu.Unlock()
		switch call.Tool {
		case "notes_get":
			_ = json.NewEncoder(conn).Encode(lib.SessionToolResponse{Result: "note-body"})
		case "notes_write":
			_ = json.NewEncoder(conn).Encode(lib.SessionToolResponse{Error: "quota exceeded"})
		case "notes_hang":
			<-hang
		case "notes_bad":
			_, _ = conn.Write([]byte("{\"unknown\":1}\n"))
		}
	})

	decls := []lib.SessionToolDecl{
		{Name: "notes_get", Description: "Read a note", Parameters: json.RawMessage(`{"type":"object","properties":{"id":{"type":"string"}}}`), ReadOnly: true},
		{Name: "notes_write", Description: "Write a note", Parameters: json.RawMessage(`{}`)},
		{Name: "notes_hang", Description: "Hang", ReadOnly: true},
		{Name: "notes_bad", Description: "Bad reply", ReadOnly: true},
	}
	sets, err := buildRemoteTools(decls, sock)
	if err != nil {
		t.Fatal(err)
	}
	ts, err := sets[0].Tools(nil)
	if err != nil || len(ts) != len(decls) {
		t.Fatalf("Tools() = %d, err %v", len(ts), err)
	}
	req := &adkmodel.LLMRequest{}
	for i, tl := range ts {
		if h, ok := tl.(tools.ReadOnlyHinter); !ok || h.ReadOnlyHint() != decls[i].ReadOnly {
			t.Fatalf("%s: ReadOnlyHinter ok=%v hint=%v, want %v", tl.Name(), ok, ok && h.ReadOnlyHint(), decls[i].ReadOnly)
		}
		if err := tl.(remoteTool).ProcessRequest(nil, req); err != nil {
			t.Fatalf("PackTool(%s): %v", tl.Name(), err)
		}
	}
	for _, idx := range []int{1, 2} {
		if schema, ok := req.Config.Tools[0].FunctionDeclarations[idx].ParametersJsonSchema.(map[string]any); !ok || schema["type"] != "object" {
			t.Fatalf("decl[%d] schema = %#v, want object", idx, req.Config.Tools[0].FunctionDeclarations[idx].ParametersJsonSchema)
		}
	}

	bg := stubAgentCtx{ctx: context.Background()}
	var nilArgs map[string]any
	if out, err := ts[0].(remoteTool).Run(bg, map[string]any{"id": "n1"}); err != nil || out["output"] != "note-body" {
		t.Fatalf("notes_get = %v, %v", out, err)
	}
	if out, err := ts[0].(remoteTool).Run(bg, nilArgs); err != nil || out["output"] != "note-body" {
		t.Fatalf("notes_get(nil map) = %v, %v", out, err)
	}
	if _, err := ts[1].(remoteTool).Run(bg, nil); err == nil || err.Error() != "quota exceeded" {
		t.Fatalf("notes_write err = %v", err)
	}
	if _, err := ts[3].(remoteTool).Run(bg, nil); err == nil || err.Error() != remoteToolErrUnavailable || strings.Contains(err.Error(), sock) {
		t.Fatalf("notes_bad err = %v", err)
	}
	dead := ts[0].(remoteTool)
	dead.socketPath = filepath.Join(filepath.Dir(sock), "missing.sock")
	if _, err := dead.Run(bg, nil); err == nil || err.Error() != remoteToolErrUnavailable || strings.Contains(err.Error(), "missing.sock") {
		t.Fatalf("dead socket err = %v", err)
	}
	if _, err := ts[0].(remoteTool).Run(bg, map[string]any{"body": strings.Repeat("x", lib.SessionToolRequestMaxBytes)}); err == nil || err.Error() != remoteToolErrArgsTooBig {
		t.Fatalf("oversize args err = %v", err)
	}
	cctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	start := time.Now()
	if _, err := ts[2].(remoteTool).Run(stubAgentCtx{ctx: cctx}, nil); err == nil || time.Since(start) > 5*time.Second {
		t.Fatalf("hang cancel: err=%v elapsed=%v", err, time.Since(start))
	}
	mu.Lock()
	defer mu.Unlock()
	if len(calls) < 2 || string(calls[1].Args) != "{}" {
		t.Fatalf("recorded calls = %+v, want nil map normalized to {}", calls)
	}
}

func TestRemoteToolEndToEndAndPolicySetup(t *testing.T) {
	sock := remoteToolSock(t)
	startFakeRemoteSocket(t, sock, func(call lib.SessionToolCall, conn net.Conn) {
		_ = json.NewEncoder(conn).Encode(lib.SessionToolResponse{Result: "hit:" + call.Tool})
	})
	good := lib.SessionToolDecl{Name: "notes_search", Description: "Search notes", ReadOnly: true}
	mcp := []coreagentwire.MCPServer{{Name: "srv", Tools: []string{"ping"}}}
	_, opts, plugins, err := policySetup(coreagentwire.Policy{Tools: []string{"read_file"}}, mcp, "/scratch", good)
	if err != nil {
		t.Fatal(err)
	}
	cb := plugins[0].BeforeToolCallback()
	if _, err := cb(nil, fakeTool("undeclared_tool"), nil); !errors.Is(err, errNotInGrant) {
		t.Fatalf("undeclared tool err = %v, want errNotInGrant", err)
	}
	sets, err := buildRemoteTools([]lib.SessionToolDecl{good}, sock)
	if err != nil {
		t.Fatal(err)
	}
	a, err := agent.New(&fakeLLM{calls: []*genai.FunctionCall{{Name: "notes_search", Args: map[string]any{"q": "gke"}}}},
		agent.WithMode(agent.ModeAutonomous), agent.WithGate(permissions.New(opts)), agent.WithToolsets(sets), agent.WithPlugins(plugins...))
	if err != nil {
		t.Fatal(err)
	}
	var got string
	for ev, err := range a.Run(context.Background(), "find notes") {
		if err != nil {
			t.Fatal(err)
		}
		if ev != nil && ev.Content != nil {
			for _, p := range ev.Content.Parts {
				if p.FunctionResponse != nil && p.FunctionResponse.Name == "notes_search" {
					got, _ = p.FunctionResponse.Response["output"].(string)
				}
			}
		}
	}
	if got != "hit:notes_search" {
		t.Fatalf("function response output = %q", got)
	}
	for name, remote := range map[string][]lib.SessionToolDecl{
		"bad name":          {{Name: "Bad-Name", Description: "x"}},
		"empty desc":        {{Name: "notes_a", Description: ""}},
		"non-object params": {{Name: "notes_a", Description: "x", Parameters: json.RawMessage(`[]`)}},
		"duplicate":         {good, good},
		"builtin":           {{Name: "edit_file", Description: "x"}},
		"skill tool":        {{Name: "load_skill", Description: "x"}},
		"model load_memory": {{Name: "load_memory", Description: "x"}},
		"model transfer":    {{Name: "transfer_to_agent", Description: "x"}},
		"mcp tool":          {{Name: "srv_ping", Description: "x"}},
	} {
		if _, _, _, err := policySetup(coreagentwire.Policy{Tools: []string{"read_file"}}, mcp, "/scratch", remote...); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
