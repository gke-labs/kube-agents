package main

import (
	"io"
	"log/slog"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The env contract for a reused session pod: the spawner's flag reaches
// Config only as the literal "true".
func TestConfigFromEnvCarriesTheReuseFlag(t *testing.T) {
	useTestHarness(t)
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvClusterView, lib.EnvPrimerFile} {
		t.Setenv(key, "")
	}
	t.Setenv("TASK_ID", "task-env-contract")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	log := slog.New(slog.NewTextHandler(io.Discard, nil))

	for value, want := range map[string]bool{"": false, "false": false, "TRUE": false, "1": false, "true": true} {
		t.Setenv(lib.EnvSessionReuse, value)
		cfg, ok := configFromEnv(log)
		if !ok {
			t.Fatal("configFromEnv refused the minimal env")
		}
		if cfg.SessionReuse != want {
			t.Errorf("%s=%q: SessionReuse = %v, want %v", lib.EnvSessionReuse, value, cfg.SessionReuse, want)
		}
	}
}
