package dispatch

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// chainEnv is a child submission whose authority block is the gateway's own
// render for a requester that came in through backend: a person's door, or
// the trigger ingress, whose requester every task below a schedule's run
// copies (#8864).
func chainEnv(t *testing.T, backend string) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, "tse", "task-1", "cap-ok", clusterParams)
	auth := gateway.BuildAuthority(gateway.NewPseudonymizer([]byte("salt")), func(string) string { return "" },
		"test:bnaylor", backend, "U1001", "slack-member", "slack:C1/1", "group", []string{"U1001"}, true)
	env.Authority = auth.Render(&capability.Ref{Key: "cap-ok", Revision: 1})
	return env
}

func TestAChildBelowATriggersRunIsAnUnattendedChains(t *testing.T) {
	t.Parallel()
	if !unattendedChainChild(lib.SubmitKindChild, chainEnv(t, capability.TriggerRequesterBackend)) {
		t.Error("a child whose requester is the trigger's read as an interactive chain's")
	}
}

func TestAPersonsChildAndEveryTopLevelTaskAreNot(t *testing.T) {
	t.Parallel()
	if unattendedChainChild(lib.SubmitKindChild, chainEnv(t, "slack")) {
		t.Error("a person's child read as an unattended chain's")
	}
	// A top-level task's side is its tier's (unattendedFor), never this.
	if unattendedChainChild(lib.SubmitKindTop, chainEnv(t, capability.TriggerRequesterBackend)) {
		t.Error("a top-level submission was marked as a chain's child")
	}
	for name, raw := range map[string]string{"no block": "", "no requester": `{"grants":null}`, "not json": `{`} {
		env := chainEnv(t, "slack")
		env.Authority = json.RawMessage(raw)
		if unattendedChainChild(lib.SubmitKindChild, env) {
			t.Errorf("%s: read as an unattended chain's child", name)
		}
	}
	if unattendedChainChild(lib.SubmitKindChild, nil) {
		t.Error("no envelope read as an unattended chain's child")
	}
}

// The gateway's trigger ingress writes the constant the dispatcher reads.
func TestTheTriggerBackendIsTheGatewaysOwn(t *testing.T) {
	t.Parallel()
	backend, err := capability.RequesterBackendFromAuthority(chainEnv(t, capability.TriggerRequesterBackend).Authority)
	if err != nil || backend != "trigger" {
		t.Errorf("backend %q, err %v", backend, err)
	}
}

// The stall line names the cap that holds each durable and counts the slot
// holders by kind and side, and claims no cycle.
func TestTheOverCapReportNamesTheCapAndTheHolders(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 3)
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 1)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	hk := holdKey{"tse", "read", lib.SubmitKindChild, "waiting-1"}
	d.noteWaiting(hk, time.Now(), "install ceiling")
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindChild)
	caps, held := d.overCapReport([]string{durable})
	if caps[durable] != "install ceiling" {
		t.Errorf("caps %v", caps)
	}
	want := map[string]int{holdingChildUnattended: 3, holdingChildInteractive: 1, holdingUnattended: 1}
	for k, v := range want {
		if held[k] != v {
			t.Errorf("held %v, want %v", held, want)
			break
		}
	}
}

// Any order of reservations and releases, at every ceiling and reserve split
// the config allows: the total never passes the ceiling, and unattended work
// (top-level, and a trigger's chain's children past the child reserve) never
// reaches into the interactive reserve, and those children never hold the
// last shared slot.
func TestTheReserveInvariantsHoldUnderAnyOrder(t *testing.T) {
	t.Parallel()
	type shape struct {
		tier, kind      string
		unattendedChain bool
	}
	shapes := []shape{
		{"read", lib.SubmitKindTop, false},
		{"unattended", lib.SubmitKindTop, false},
		{"read", lib.SubmitKindChild, false},
		{"read", lib.SubmitKindChild, true},
	}
	rnd := rand.New(rand.NewSource(8864))
	for ceiling := 1; ceiling <= 8; ceiling++ {
		for childRes := 0; childRes < ceiling; childRes++ {
			for interRes := 0; childRes+interRes <= ceiling-1; interRes++ {
				snap := capsSnapshot(ceiling)
				snap.ChildReserve, snap.InteractiveReserve = childRes, interRes
				p, _ := profileOf(snap, "chat")
				d := bareDispatcher()
				var held []*holding
				for step := 0; step < 400; step++ {
					if len(held) > 0 && rnd.Intn(3) == 0 {
						i := rnd.Intn(len(held))
						d.release(held[i], false)
						held = append(held[:i], held[i+1:]...)
					} else {
						s := shapes[rnd.Intn(len(shapes))]
						if h, _ := d.reserve(snap, p, s.tier, s.kind, fmt.Sprintf("t-%d", step), false, s.unattendedChain, false, 1); h != nil {
							held = append(held, h)
						}
					}
					var unattendedTop, unattendedChildren int
					for _, h := range d.active {
						switch {
						case h.kind == lib.SubmitKindChild && h.unattendedChain:
							unattendedChildren++
						case h.kind != lib.SubmitKindChild && h.unattended:
							unattendedTop++
						}
					}
					if len(d.active) > ceiling {
						t.Fatalf("ceiling %d (child %d, interactive %d): %d held", ceiling, childRes, interRes, len(d.active))
					}
					// A fan-out never holds the last shared slot (#9355).
					if shared := ceiling - childRes - interRes; max(0, unattendedChildren-childRes) > max(0, shared-1) {
						t.Fatalf("ceiling %d (child %d, interactive %d): %d unattended children hold every shared slot",
							ceiling, childRes, interRes, unattendedChildren)
					}
					if unattendedTop+max(0, unattendedChildren-childRes) > ceiling-childRes-interRes {
						t.Fatalf("ceiling %d (child %d, interactive %d): unattended work reached a reserve: %d top, %d children",
							ceiling, childRes, interRes, unattendedTop, unattendedChildren)
					}
				}
			}
		}
	}
}
