package workeradapter

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// A submission's userMemory part reaches the core-agent harness on that
// turn's envelope, as the gateway wrote it; a submission with none, or one
// that doesn't validate, sends none.
func TestTheSubmissionsUserMemoryReachesTheCoreAgentEnvelope(t *testing.T) {
	found := lib.UserMemory{Version: lib.UserMemoryVersion, Status: lib.UserMemoryFound, Scope: lib.UserMemoryScopePersonal,
		Items: []lib.UserMemoryItem{{ID: "aaaaaaaa", Scope: lib.UserMemoryItemYou, Text: "Prefers terse answers."}}}
	run := func(t *testing.T, taskID string, parts ...lib.Part) coreagentwire.Envelope {
		t.Helper()
		url := startServer(t)
		c := testClient(t, url)
		const profile = "chat"
		dir := t.TempDir()
		submitWithParts(t, c, profile, taskID, "how is prod?", parts...)
		cfg := adapterConfig(url, taskID, profile, recordingCoreAgentStub(t, dir))
		cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
		useRespawnScope(t)
		waitOutcome(t, runAdapter(context.Background(), cfg), 60*time.Second)
		return readEnvelope(t, dir, 1)
	}

	t.Run("carried", func(t *testing.T) {
		part, err := lib.UserMemoryPart(found)
		if err != nil {
			t.Fatal(err)
		}
		env := run(t, "task-mem-1", part)
		if env.Memory == nil || env.Memory.Status != lib.UserMemoryFound || len(env.Memory.Items) != 1 || env.Memory.Items[0].Text != "Prefers terse answers." {
			t.Fatalf("envelope memory = %+v, want the submission's", env.Memory)
		}
		if env.Message != "how is prod?" {
			t.Fatalf("message = %q: the notes must not enter the text", env.Message)
		}
	})
	t.Run("none", func(t *testing.T) {
		if env := run(t, "task-mem-2"); env.Memory != nil {
			t.Fatalf("envelope memory = %+v on a turn with none", env.Memory)
		}
	})
	t.Run("refused", func(t *testing.T) {
		bad := found
		bad.Scope = lib.UserMemoryScopeShared // a personal note on a shared turn
		raw, err := json.Marshal(map[string]lib.UserMemory{"userMemory": bad})
		if err != nil {
			t.Fatal(err)
		}
		if env := run(t, "task-mem-3", lib.Part{Kind: "data", Data: raw}); env.Memory != nil {
			t.Fatalf("envelope memory = %+v from a part that doesn't validate", env.Memory)
		}
	})
}

// withTurnMemory leaves any other driver, and the pod's own driver, as they
// were.
func TestWithTurnMemoryIsPerTurn(t *testing.T) {
	um := &lib.UserMemory{Version: lib.UserMemoryVersion, Status: lib.UserMemoryNoMatch, Scope: lib.UserMemoryScopeShared}
	base := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
	turn := withTurnMemory(base, um)
	if turn.(coreAgentDriver).Memory != um {
		t.Fatal("the turn's driver lacks the memory")
	}
	if base.(coreAgentDriver).Memory != nil {
		t.Fatal("the pod's driver kept a turn's memory")
	}
	if got := withTurnMemory(base, nil); got.(coreAgentDriver).Memory != nil {
		t.Fatal("a nil memory set one")
	}
}
