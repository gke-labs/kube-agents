package dispatch

import (
	"encoding/json"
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
	if !unattendedChainChild(lib.SubmitKindChild, chainEnv(t, capability.TriggerRequesterBackend)) {
		t.Error("a child whose requester is the trigger's read as an interactive chain's")
	}
}

func TestAPersonsChildAndEveryTopLevelTaskAreNot(t *testing.T) {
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
	backend, err := capability.RequesterBackendFromAuthority(chainEnv(t, capability.TriggerRequesterBackend).Authority)
	if err != nil || backend != "trigger" {
		t.Errorf("backend %q, err %v", backend, err)
	}
}

// The stall line names the cap that holds each durable and counts the slot
// holders by kind and side, and claims no cycle.
func TestTheOverCapReportNamesTheCapAndTheHolders(t *testing.T) {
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
