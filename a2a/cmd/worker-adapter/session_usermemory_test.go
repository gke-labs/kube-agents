package main

import (
	"io"
	"log/slog"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

func TestSessionUserMemoryMCPConfiguredForSessionAndStrippedForProfile(t *testing.T) {
	t.Setenv("TASK_ID", "task-mem-cfg")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://localhost:4222")
	t.Setenv(lib.EnvProfileWorker, "")
	t.Setenv(lib.EnvProfileExecutor, "")
	t.Setenv("A2A_HARNESS_CMD", "")
	t.Setenv("A2A_ALLOWED_TOOLS", "")
	t.Setenv(lib.EnvHarness, "core-agent")
	t.Setenv(lib.EnvHarnessUnisolated, lib.HarnessUnisolatedAllow)
	t.Setenv(workeradapter.EnvUserMemorySocket, "")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	keepActiveHarness(t)

	cfg, ok := configFromEnv(log)
	if !ok {
		t.Fatal("configFromEnv refused core-agent session")
	}
	if cfg.UserMemorySocket != workeradapter.DefaultUserMemorySocket {
		t.Fatalf("UserMemorySocket = %q, want %q", cfg.UserMemorySocket, workeradapter.DefaultUserMemorySocket)
	}
	if cfg.UserMemoryMCP == nil || cfg.UserMemoryMCP.Name != workeradapter.UserMemoryMCPServer {
		t.Fatalf("UserMemoryMCP = %+v, want server %q", cfg.UserMemoryMCP, workeradapter.UserMemoryMCPServer)
	}
	if !slices.Equal(cfg.UserMemoryMCP.Args, []string{workeradapter.UserMemoryMCPCommand}) {
		t.Fatalf("UserMemoryMCP.Args = %q, want [%q]", cfg.UserMemoryMCP.Args, workeradapter.UserMemoryMCPCommand)
	}
	if !slices.Equal(cfg.UserMemoryMCP.Tools, workeradapter.UserMemoryTools()) {
		t.Fatalf("UserMemoryMCP.Tools = %q, want %q", cfg.UserMemoryMCP.Tools, workeradapter.UserMemoryTools())
	}
	if !slices.Equal(cfg.UserMemoryInstructions, []string{userMemoryPrompt}) {
		t.Fatalf("UserMemoryInstructions = %q, want [%q]", cfg.UserMemoryInstructions, userMemoryPrompt)
	}
	if !strings.Contains(userMemoryPrompt, "read-only") || strings.Contains(userMemoryPrompt, "removing a shared note") {
		t.Fatalf("userMemoryPrompt must describe shared notes as read-only: %q", userMemoryPrompt)
	}
	if !strings.Contains(userMemoryPrompt, "memory_forget_all") || !strings.Contains(userMemoryPrompt, "explicit confirmation") {
		t.Fatalf("userMemoryPrompt must require explicit confirmation before memory_forget_all: %q", userMemoryPrompt)
	}
	if !strings.Contains(userMemoryPrompt, "speaker identity cannot be verified") || !strings.Contains(userMemoryPrompt, "do not suggest a direct message") {
		t.Fatalf("userMemoryPrompt must distinguish unverified/unattended sessions from shared conversations: %q", userMemoryPrompt)
	}

	// profileModeConfig must strip all conversational memory wiring.
	prof := profileModeConfig(cfg)
	if prof.UserMemorySocket != "" || prof.UserMemoryMCP != nil || prof.UserMemoryInstructions != nil {
		t.Fatalf("profileModeConfig kept user memory wiring: socket=%q mcp=%+v instructions=%q",
			prof.UserMemorySocket, prof.UserMemoryMCP, prof.UserMemoryInstructions)
	}

	// ProfileExecutor session env also gets no conversational memory wiring.
	t.Setenv(lib.EnvProfileExecutor, "true")
	execCfg, ok := configFromEnv(log)
	if !ok {
		t.Fatal("configFromEnv refused profile executor")
	}
	if execCfg.UserMemorySocket != "" || execCfg.UserMemoryMCP != nil || execCfg.UserMemoryInstructions != nil {
		t.Fatalf("profile executor kept user memory wiring: socket=%q mcp=%+v instructions=%q",
			execCfg.UserMemorySocket, execCfg.UserMemoryMCP, execCfg.UserMemoryInstructions)
	}
}
