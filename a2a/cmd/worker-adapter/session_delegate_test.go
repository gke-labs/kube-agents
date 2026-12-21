package main

import (
	"io"
	"log/slog"
	"slices"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// A core-agent session pod with a delegate socket gets the delegate server
// template (this binary's own mcp subcommand at the pod's socket, the one
// tool) and the delegate prompt together; agy, a missing socket, and a
// profile worker get neither.
func TestSessionDelegateServerAndPromptComeTogether(t *testing.T) {
	ca, err := workeradapter.DriverFor(persona.CoreAgent)
	if err != nil {
		t.Fatal(err)
	}
	agy, err := workeradapter.DriverFor(persona.Antigravity)
	if err != nil {
		t.Fatal(err)
	}
	s := sessionDelegateMCP(ca, "/run/d.sock")
	if s == nil || s.Name != persona.ReservedServer || s.Command != selfPath() ||
		!slices.Equal(s.Args, []string{delegateMCPSubcommand}) ||
		s.Env[workeradapter.EnvDelegateSocket] != "/run/d.sock" ||
		!slices.Equal(s.Tools, []string{workeradapter.DelegateToolName}) {
		t.Fatalf("core-agent's delegate server = %+v", s)
	}
	if got := sessionDelegateInstructions(ca, "/run/d.sock"); !slices.Equal(got, []string{delegatePrompt}) {
		t.Errorf("core-agent's delegate instructions = %q, want the delegate prompt", got)
	}
	for name, c := range map[string]struct {
		d    workeradapter.Driver
		sock string
	}{"agy": {agy, "/run/d.sock"}, "no socket": {ca, ""}, "no driver": {nil, "/run/d.sock"}} {
		if sessionDelegateMCP(c.d, c.sock) != nil || sessionDelegateInstructions(c.d, c.sock) != nil {
			t.Errorf("%s got a delegate server or prompt", name)
		}
	}

	cfg := profileModeConfig(workeradapter.Config{
		Driver:               ca,
		DelegateMCP:          s,
		DelegateInstructions: []string{delegatePrompt},
		SessionMCPCommand:    selfPath(),
		SessionMCPSocket:     "/run/mcp.sock",
	})
	if cfg.DelegateMCP != nil || cfg.DelegateInstructions != nil {
		t.Errorf("a profile worker kept the session's delegate: %+v %q", cfg.DelegateMCP, cfg.DelegateInstructions)
	}
	if cfg.SessionMCPCommand != "" || cfg.SessionMCPSocket != "" {
		t.Errorf("a profile worker kept session MCP: cmd=%q sock=%q", cfg.SessionMCPCommand, cfg.SessionMCPSocket)
	}

	t.Setenv(lib.EnvProfileDelegates, "true")
	t.Setenv(lib.EnvDelegateTool, "")
	// A delegating profile (its socket kept) on core-agent gets the same
	// per-turn delegate server a session does, at its own socket, and no
	// session-worded prompt. On any other harness its persona render carries
	// the tool, so it gets no server here.
	for name, c := range map[string]struct {
		d      workeradapter.Driver
		server bool
	}{"core-agent": {ca, true}, "agy": {agy, false}} {
		got := profileModeConfig(workeradapter.Config{
			Driver:               c.d,
			DelegateSocket:       "/run/profile-d.sock",
			DelegateMCP:          s,
			DelegateInstructions: []string{delegatePrompt},
		})
		if got.DelegateInstructions != nil {
			t.Errorf("%s: a profile turn got the session's delegate prompt %q", name, got.DelegateInstructions)
		}
		if (got.DelegateMCP != nil) != c.server {
			t.Fatalf("%s: delegate server = %+v, want one: %v", name, got.DelegateMCP, c.server)
		}
		if c.server && (got.DelegateMCP.Name != persona.ReservedServer || got.DelegateMCP.Env[workeradapter.EnvDelegateSocket] != "/run/profile-d.sock" ||
			!slices.Equal(got.DelegateMCP.Tools, []string{workeradapter.DelegateToolName})) {
			t.Errorf("%s: delegate server = %+v, want the reserved server at the profile's socket with the one delegate tool", name, got.DelegateMCP)
		}
	}
}

func TestSessionMCPConfigFromEnv(t *testing.T) {
	keepActiveHarness(t)
	t.Setenv("TASK_ID", "task-1")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv(lib.EnvHarness, "")
	t.Setenv("A2A_HARNESS_PATH", "/bin/true")
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	cfg, ok := configFromEnv(log)
	if !ok || cfg.SessionMCPCommand == "" {
		t.Fatalf("session configFromEnv = (ok=%v, cmd=%q), want SessionMCPCommand set", ok, cfg.SessionMCPCommand)
	}
	t.Setenv(lib.EnvProfileWorker, "true")
	cfg, ok = configFromEnv(log)
	if !ok || cfg.SessionMCPCommand != "" {
		t.Fatalf("profile worker configFromEnv = (ok=%v, cmd=%q), want SessionMCPCommand empty", ok, cfg.SessionMCPCommand)
	}
	t.Setenv(lib.EnvProfileWorker, "")
	t.Setenv(lib.EnvProfileExecutor, "true")
	cfg, ok = configFromEnv(log)
	if !ok || cfg.SessionMCPCommand != "" {
		t.Fatalf("profile executor configFromEnv = (ok=%v, cmd=%q), want SessionMCPCommand empty", ok, cfg.SessionMCPCommand)
	}
	t.Setenv(lib.EnvProfileExecutor, "")
	useTestHarness(t)
	cfg, ok = configFromEnv(log)
	if !ok || cfg.SessionMCPCommand != "" {
		t.Fatalf("non-core-agent configFromEnv = (ok=%v, cmd=%q), want SessionMCPCommand empty", ok, cfg.SessionMCPCommand)
	}
}
