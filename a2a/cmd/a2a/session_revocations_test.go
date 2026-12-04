package main

import (
	"strings"
	"testing"
)

// The subcommand refuses to start without the bus, with an unusable lifetime
// ceiling, or without its token, rather than serving answers it cannot back.
func TestSessionRevocationsRefusesAnIncompleteEnvironment(t *testing.T) {
	t.Setenv("NATS_URL", "")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "NATS_URL") {
		t.Fatalf("no NATS_URL: %v", err)
	}
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv("A2A_TASK_CREDENTIAL_MAX_LIFETIME", "forever")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "A2A_TASK_CREDENTIAL_MAX_LIFETIME") {
		t.Fatalf("bad ceiling: %v", err)
	}
	t.Setenv("A2A_TASK_CREDENTIAL_MAX_LIFETIME", "")
	t.Setenv("A2A_BUS_TOKEN_FILE", t.TempDir()+"/missing")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "bus token") {
		t.Fatalf("no token: %v", err)
	}
	if err := run([]string{"session-revocations", "extra"}); err == nil {
		t.Fatal("an extra argument was accepted")
	}
}
