package main

import (
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/childenv"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// TestAToolChildGetsNoCredentialTheHarnessCarries: once the harness has
// withheld what the worker's allowlist doesn't name, a child started with
// core-agent's child environment (as the shell tool and MCP servers are)
// sees no model, provider, bus or chat credential, and still gets what a
// command needs and the broker-routed tools' variables. The harness itself
// keeps them.
func TestAToolChildGetsNoCredentialTheHarnessCarries(t *testing.T) {
	secrets := map[string]string{
		"GEMINI_API_KEY": "gem-secret", "GOOGLE_GEMINI_BASE_URL": "http://gw-secret",
		"NATS_PASSWORD": "bus-secret", "SLACK_BOT_TOKEN": "chat-secret", "SOME_FUTURE_SECRET": "future-secret",
	}
	for k, v := range secrets {
		t.Setenv(k, v)
	}
	t.Setenv("CREDENTIAL_PROXY_URL", "http://broker")
	// Through run(), which withholds before it reads its flags: with no
	// --model it stops there, having done so.
	if code := run(context.Background(), nil, strings.NewReader(""), io.Discard, io.Discard); code != 2 {
		t.Fatalf("run with no flags = %d, want 2", code)
	}

	cmd := exec.Command("/usr/bin/env")
	cmd.Env = childenv.Environ()
	out, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	for k, v := range secrets {
		if strings.Contains(string(out), v) {
			t.Errorf("a tool child sees %s", k)
		}
		if os.Getenv(k) != v {
			t.Errorf("the harness lost %s", k)
		}
	}
	for _, want := range []string{"PATH=", "CREDENTIAL_PROXY_URL=http://broker"} {
		if !strings.Contains(string(out), want) {
			t.Errorf("a tool child lacks %s", want)
		}
	}
}

// TestADeclaredFileVariableReachesEveryToolChildByScope: the harness can't
// tell its shell from its other tool children, so a declared file the
// adapter exports to tool children (workeradapter.EnvScopeClusterSetFile)
// reaches both the shell tool's command and an MCP stdio server, through a
// real turn; a script-only one (KA_DELEGATE_TARGETS_FILE, a hypothetical
// standing in for #9852's future entry, not on this branch), even
// when the harness's own environment carries it, reaches neither.
func TestADeclaredFileVariableReachesEveryToolChildByScope(t *testing.T) {
	const declared, scriptOnly = workeradapter.EnvScopeClusterSetFile, "KA_DELEGATE_TARGETS_FILE"
	t.Setenv(declared, "/scratch/declared-x/scope-cluster-set.json")
	t.Setenv(scriptOnly, "/scratch/declared-y/delegate-targets.json")
	dir := t.TempDir()
	shellEnv, mcpEnv := filepath.Join(dir, "shell.env"), filepath.Join(dir, "mcp.env")
	srv, _ := fakeServer(t, "fake", "a", "a")
	srv.Env["FAKE_MCP_ENVDUMP"] = mcpEnv
	f := &fakeLLM{calls: []*genai.FunctionCall{{ID: "c1", Name: "bash", Args: map[string]any{"command": "env > " + shellEnv}}}}
	prev := newModel
	newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
	t.Cleanup(func() { newModel = prev })

	evs := runTurn(t, dir, coreagentwire.Envelope{
		Message: "dump the env",
		Policy:  coreagentwire.Policy{Tools: []string{"bash"}, Allow: []string{"bash:*"}, AnyShellCommand: true},
		MCP:     []coreagentwire.MCPServer{srv},
	})
	if last := evs[len(evs)-1]; last.Type != coreagentwire.TypeResult || last.Failed {
		t.Fatalf("the turn ended in %+v", last)
	}
	for child, path := range map[string]string{"the shell tool": shellEnv, "an MCP stdio server": mcpEnv} {
		b, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("%s left no env: %v", child, err)
		}
		lines := strings.Split(string(b), "\n")
		if !slices.Contains(lines, declared+"=/scratch/declared-x/scope-cluster-set.json") {
			t.Errorf("%s lacks %s", child, declared)
		}
		if slices.ContainsFunc(lines, func(l string) bool { return strings.HasPrefix(l, scriptOnly+"=") }) {
			t.Errorf("%s sees the script-only %s", child, scriptOnly)
		}
	}
}
