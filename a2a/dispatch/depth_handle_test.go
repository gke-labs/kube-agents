package dispatch

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// stampedChildEnv is a child submission of a scheduled chain whose authority
// block carries the depth the gateway stamped (#9355), as it arrives on the
// bus.
func stampedChildEnv(t *testing.T, taskID string, depth int) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, "tse", taskID, "cap-ok", map[string]string{})
	auth := gateway.BuildAuthority(gateway.NewPseudonymizer([]byte("salt")), func(string) string { return "" },
		"test:bnaylor", capability.TriggerRequesterBackend, "U1001", "slack-member", "slack:C1/1", "group", []string{"U1001"}, true)
	var block map[string]any
	if err := json.Unmarshal(auth.Render(&capability.Ref{Key: "cap-ok", Revision: 1}), &block); err != nil {
		t.Fatal(err)
	}
	block["depth"] = depth
	raw, err := json.Marshal(block)
	if err != nil {
		t.Fatal(err)
	}
	env.Authority = raw
	return env
}

// The depth the dispatcher places a child by is the one stamped on the
// submission it was delivered, not a fixed one: at ceiling 6 with the child
// reserve full and the last shared slot free, a delivered depth-1 child of a
// scheduled chain stays queued and a delivered depth-2 one runs.
func TestADeliveredChildIsPlacedByItsStampedDepth(t *testing.T) {
	b := newBus(t, "tse-0")
	b.ensure("tse", 4, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, 300*time.Millisecond)
	ti := oneProfile("tse", 20, "tse-0")
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	snap := ti.src.Config()
	// One shared slot of two held (a third interactive top-level task past
	// the interactive reserve), and the child reserve full of a scheduled
	// chain's children.
	fill(t, d, snap, "tse", "read", lib.SubmitKindTop, 3)
	fillChain(t, d, snap, "tse", "read", lib.SubmitKindChild, true, 2)

	publish := func(taskID string, depth int) {
		if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, taskID), stampedChildEnv(t, taskID, depth)); err != nil {
			t.Fatalf("submit %s: %v", taskID, err)
		}
	}
	publish("task-depth-1", 1)
	time.Sleep(3 * time.Second)
	if w.startedTask("task-depth-1") || len(b.terminalsOf("task-depth-1")) != 0 {
		t.Fatal("a depth-1 child of a scheduled chain took the last free shared slot")
	}
	publish("task-depth-2", 2)
	waitFor(t, 15*time.Second, "the depth-2 child started", func() bool { return w.startedTask("task-depth-2") })
	if w.startedTask("task-depth-1") {
		t.Error("the depth-1 child started alongside the depth-2 one")
	}
	if ts := b.waitTerminal("task-depth-2", 15*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("the depth-2 child: terminal %+v, want completed", ts)
	}
}
