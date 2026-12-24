package workeradapter

import (
	"encoding/json"
	"io"
	"log/slog"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestWithUserMemory(t *testing.T) {
	t.Parallel()
	quiet := slog.New(slog.NewTextHandler(io.Discard, nil))
	part, err := lib.UserMemoryPart(lib.UserMemoryPayload{
		State:   lib.UserMemoryStateAttributed,
		Entries: []lib.UserMemoryEntry{{Scope: lib.UserMemoryScopePersonal, Text: "Cluster is canary-west-7"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	envWith := func(parts ...lib.Part) *lib.Envelope {
		b, err := json.Marshal(lib.Message{Role: "user", Parts: parts})
		if err != nil {
			t.Fatal(err)
		}
		return &lib.Envelope{Payload: b}
	}

	sess := &adapter{log: quiet}
	got := sess.withUserMemory(envWith(lib.Part{Kind: "text", Text: "status?"}, part), "status?")
	if !strings.Contains(got, "<untrusted_user_memory state=\"attributed\">") || !strings.Contains(got, "canary-west-7") || !strings.HasSuffix(got, "\n\nstatus?") {
		t.Fatalf("session framing unexpected:\n%s", got)
	}

	// Malformed/duplicate userMemory parts fail open to the plain user prompt.
	if got := sess.withUserMemory(envWith(part, part), "status?"); got != "status?" {
		t.Fatalf("duplicate part = %q, want plain prompt", got)
	}

	// Profile executors never frame userMemory parts.
	prof := &adapter{cfg: Config{ProfileExecutor: true}, log: quiet}
	if got := prof.withUserMemory(envWith(part), "status?"); got != "status?" {
		t.Fatalf("profile executor framed memory: %q", got)
	}
}
