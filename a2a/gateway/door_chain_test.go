package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// startA2AListedRig is the door under the shipped composite, with
// a2aTestCaller on the door's delegation list, and the spawner the /session
// route reaches.
func startA2AListedRig(t *testing.T) (*a2aRig, *fakeSpawner) {
	t.Helper()
	spawn := &fakeSpawner{}
	rig := startA2ARigOpts(t, func(d *A2ADoor) Adapter {
		return WithSideDoors(newFakeAdapter(), []DoorSpec{A2ADoorSpec(d)}, nil)
	}, spawn, func(c *Config) {
		c.DoorDelegateAllowedUsers = map[string][]string{a2aBackend: {a2aTestCaller}}
	})
	return rig, spawn
}

// runDelegatingTurn sends a session turn whose root delegates once to the
// platform agent, completes the root, the child and the wake the child's end
// starts, and waits for the door's terminal. It returns the root task's id.
func runDelegatingTurn(t *testing.T, rig *a2aRig, spawn *fakeSpawner, messageID string) string {
	t.Helper()
	ctx := context.Background()
	root := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("/session how is the fleet?", messageID, "", false)))
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	origin := rig.awaitTask(t, session)
	exec := rig.execFor(t, origin, session)
	_ = exec.PublishStatus(ctx, lib.StateWorking, false)
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, "platform", "report fleet health")); err != nil {
		t.Fatal(err)
	}
	child := rig.awaitTask(t, targetPlatform)
	completeTask(t, exec, "delegated to platform")
	completeTask(t, rig.execFor(t, child, targetPlatform), "the fleet is healthy")
	// The child's end wakes the session, on a fresh pod; the wake's end is
	// the turn's.
	waitFor(t, "the wake's spawn", func() bool { return len(spawn.calls()) == 2 })
	wakeSession := spawn.calls()[1].Session
	completeTask(t, rig.execFor(t, rig.awaitTask(t, wakeSession), wakeSession), "the fleet is healthy, says platform")
	rig.getUntil(t, a2aTestCaller, root.ID, "the root's terminal", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCompleted
	})
	return root.ID
}

// chainOf reads childAddressees and childCount back from a task's metadata
// as the wire carries them; ok is false when either key is absent.
func chainOf(t *testing.T, task a2aTaskObject) (addressees []string, count int, ok bool) {
	t.Helper()
	rawNames, hasNames := task.Metadata["childAddressees"]
	rawCount, hasCount := task.Metadata["childCount"]
	if !hasNames || !hasCount {
		if hasNames || hasCount {
			t.Fatalf("metadata %v carries one of childAddressees and childCount, want both or neither", task.Metadata)
		}
		return nil, 0, false
	}
	raw, err := json.Marshal(rawNames)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &addressees); err != nil {
		t.Fatalf("childAddressees %s: %v", raw, err)
	}
	n, isNumber := rawCount.(float64)
	if !isNumber {
		t.Fatalf("childCount = %#v, want a number", rawCount)
	}
	return addressees, int(n), true
}

// A listed door caller's turn that delegated reads back, on tasks/get once it
// has ended, whom it delegated to and how many child tasks it minted: what a
// bench case grades a door turn's choice of agent by (#2478).
func TestADoorTasksGetNamesWhomTheChainDelegatedTo(t *testing.T) {
	t.Parallel()
	rig, spawn := startA2AListedRig(t)
	rootID := runDelegatingTurn(t, rig, spawn, "m-chain-names")

	got := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": rootID}))
	names, count, ok := chainOf(t, got)
	if !ok || !reflect.DeepEqual(names, []string{targetPlatform}) || count != 1 {
		t.Fatalf("metadata = %v, want childAddressees [%s] and childCount 1", got.Metadata, targetPlatform)
	}
	// Names and a count only: the metadata adds nothing else of the chain,
	// no child task ids, results or errors. (The child's result reaching the
	// history as a post is the relay's, before and after this change.)
	if meta, _ := json.Marshal(got.Metadata); strings.Contains(string(meta), "task-") {
		t.Errorf("metadata %s names a task id", meta)
	}
	for k := range got.Metadata {
		switch k {
		case "backend", "terminalSource", "recovered", "resultTruncatedFrom", "childAddressees", "childCount":
		default:
			t.Errorf("metadata carries %q, a key this change did not add", k)
		}
	}
}

// Deny: another door caller asking after that task gets the not-found an id
// no door minted gets, and nothing of the chain. The read is the task's own
// caller's, under the same check as its artifacts.
func TestAnotherDoorCallerSeesNoneOfATasksChain(t *testing.T) {
	t.Parallel()
	rig, spawn := startA2AListedRig(t)
	rootID := runDelegatingTurn(t, rig, spawn, "m-chain-deny")

	resp := rig.rpc(t, a2aTestOtherCaller, a2aMethodGet, map[string]any{"id": rootID})
	other := notHeldData(t, resp)
	unknown := notHeldData(t, rig.rpc(t, a2aTestOtherCaller, a2aMethodGet, map[string]any{"id": "task-0000000000000000"}))
	if other != unknown {
		t.Errorf("another caller reads %+v, an unknown id %+v: want them alike", other, unknown)
	}
	raw, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	for _, leak := range []string{"childAddressees", "childCount", targetPlatform + `"`} {
		if strings.Contains(string(raw), leak) {
			t.Errorf("another caller's answer carries %q: %s", leak, raw)
		}
	}
	// And the owner still reads it: the denial was the caller, not the read.
	if _, _, ok := chainOf(t, taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": rootID}))); !ok {
		t.Error("the owner reads no chain after another caller's miss")
	}
}

// A turn that delegated nothing says so: no names and a count of zero, which
// is how a case where the caller may not delegate reads.
func TestADoorTaskThatDelegatedNothingReadsZero(t *testing.T) {
	t.Parallel()
	rig := startA2ADoorRig(t)
	task := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("just answer", "m-chain-none", "", false)))
	rig.complete(t, rig.awaitTask(t, "platform"), "an answer")
	got := rig.getUntil(t, a2aTestCaller, task.ID, "the terminal", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCompleted
	})
	names, count, ok := chainOf(t, got)
	if !ok || len(names) != 0 || count != 0 {
		t.Fatalf("metadata = %v, want childAddressees [] and childCount 0", got.Metadata)
	}
}

// A running task carries neither key: the chain is read once the task ends,
// so a client polling a running task costs no probe.
func TestARunningDoorTaskCarriesNoChain(t *testing.T) {
	t.Parallel()
	rig := startA2ADoorRig(t)
	task := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("still going", "m-chain-run", "", false)))
	origin := rig.awaitTask(t, "platform")
	if err := rig.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	got := rig.getUntil(t, a2aTestCaller, task.ID, "working", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateWorking
	})
	if _, _, ok := chainOf(t, got); ok {
		t.Errorf("a running task's metadata = %v, want no chain keys", got.Metadata)
	}
}

// A finished delegating task read on the next gateway, through the record,
// names its chain as the first gateway did.
func TestARecoveredDoorTaskNamesItsChain(t *testing.T) {
	t.Parallel()
	before, spawn := startA2AListedRig(t)
	rootID := runDelegatingTurn(t, before, spawn, "m-chain-recover")

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": rootID}))
	names, count, ok := chainOf(t, got)
	if !ok || !reflect.DeepEqual(names, []string{targetPlatform}) || count != 1 || got.Metadata["recovered"] != true {
		t.Fatalf("metadata = %v, want recovered with childAddressees [%s] and childCount 1", got.Metadata, targetPlatform)
	}
}

// countingChain is a ChainReader that counts its calls and answers what it
// is set to, an error included.
type countingChain struct {
	mu    sync.Mutex
	calls int
	err   error
}

func (c *countingChain) read(context.Context, string, string) ([]string, *int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.calls++
	if c.err != nil {
		return nil, nil, c.err
	}
	one := 1
	return []string{"a-profile"}, &one, nil
}

func (c *countingChain) set(err error) (calls int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.err = err
	return c.calls
}

// The chain is read once a task has ended and kept: polling a running task
// reads nothing, re-reading a finished one reads once, and a failed read is
// not kept, so the next tasks/get tries again.
func TestTheDoorReadsAChainOnceAfterTheEndAndRetriesAFailedRead(t *testing.T) {
	t.Parallel()
	rig := startA2ADoorRig(t)
	chain := &countingChain{err: errors.New("the store is down")}
	rig.door.SetChainReader(chain.read)

	task := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("count my reads", "m-chain-count", "", false)))
	origin := rig.awaitTask(t, "platform")
	exec := rig.execFor(t, origin, "platform")
	if err := exec.PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	rig.getUntil(t, a2aTestCaller, task.ID, "working", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
	for range 3 {
		taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	}
	if n := chain.set(errors.New("the store is down")); n != 0 {
		t.Fatalf("a running task read the chain %d times, want none", n)
	}

	completeTask(t, exec, "done")
	ended := rig.getUntil(t, a2aTestCaller, task.ID, "the terminal", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCompleted })
	if _, _, ok := chainOf(t, ended); ok {
		t.Fatalf("a failed read rendered %v, want neither key", ended.Metadata)
	}
	failed := chain.set(nil)
	if failed == 0 {
		t.Fatal("the ended task's tasks/get never read the chain")
	}
	got := taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	if names, count, ok := chainOf(t, got); !ok || !reflect.DeepEqual(names, []string{"a-profile"}) || count != 1 {
		t.Fatalf("after the store came back, metadata = %v, want the read's names and count", got.Metadata)
	}
	for range 3 {
		taskOf(t, rig.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	}
	if n := chain.set(nil); n != failed+1 {
		t.Errorf("reads = %d after the retry and three more gets, want %d: a kept read is not read again", n, failed+1)
	}
}
