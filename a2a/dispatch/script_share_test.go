package dispatch

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// scriptSnapshot is capsSnapshot(ceiling) with a helpers profile and the
// given script share (#9351).
func scriptSnapshot(ceiling, scriptReserve, helpersConcurrency int) lib.DispatchConfig {
	snap := testDispatchConfig(ceiling, testProfile("chat", 100, "read", "unattended"), testProfile("helpers", helpersConcurrency, "unattended"))
	snap.ScriptReserve = scriptReserve
	return snap
}

// reserveScript reserves one top-level script run of helpers, or says why
// not.
func reserveScript(d *Dispatcher, snap lib.DispatchConfig, id string) (*holding, string) {
	p, _ := profileOf(snap, "helpers")
	return d.reserve(snap, p, "unattended", lib.SubmitKindTop, id, false, false, true, 1)
}

// With the share at 2, two script runs start even with every shared slot
// taken by scheduled model runs, and the third waits for the share: it
// never falls back to a shared slot, which is the starvation the share
// exists to stop, even when one is free.
func TestScriptRunsTakeTheScriptShareAndNeverTheSharedSlots(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 2, 10)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	for i := range 2 {
		if h, why := reserveScript(d, snap, fmt.Sprintf("script-%d", i)); h == nil {
			t.Fatalf("script run %d, shared slots full: %s", i, why)
		}
	}
	if h, why := reserveScript(d, snap, "script-2"); h != nil || why != "the script share" {
		t.Fatalf("a third script run: %v, %q; want refused for the script share", h != nil, why)
	}

	d = bareDispatcher()
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	for i := range 2 {
		if h, why := reserveScript(d, snap, fmt.Sprintf("script-%d", i)); h == nil {
			t.Fatalf("script run %d: %s", i, why)
		}
	}
	if h, why := reserveScript(d, snap, "script-2"); h != nil || why != "the script share" {
		t.Fatalf("a third script run with a shared slot free: %v, %q; want it to wait for the share", h != nil, why)
	}
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
}

// Script runs in the share are outside the ceiling: the whole ceiling stays
// for model work, every kind of it, as without the share.
func TestTheScriptShareLeavesTheWholeCeilingToModelWork(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 2, 10)
	for i := range 2 {
		if h, why := reserveScript(d, snap, fmt.Sprintf("script-%d", i)); h == nil {
			t.Fatalf("script run %d: %s", i, why)
		}
	}
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 2)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 2)
	if why := refused(d, snap, "chat", "read", lib.SubmitKindTop); why != "install ceiling" {
		t.Fatalf("past the ceiling: %q", why)
	}
	if got := len(d.active); got != 8 {
		t.Fatalf("held %d, want the ceiling's 6 plus the share's 2", got)
	}
}

// No model task takes the script share: at the ceiling, an empty share
// leaves a scheduled model run queued on the ceiling, as before.
func TestAModelRunNeverTakesTheScriptShare(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 2, 10)
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 2)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 2)
	p, _ := profileOf(snap, "helpers")
	if h, why := d.reserve(snap, p, "unattended", lib.SubmitKindTop, "model", false, false, false, 1); h != nil || why != "install ceiling" {
		t.Fatalf("a model run of helpers at the ceiling: %v, %q; want the ceiling", h != nil, why)
	}
	if h, why := d.reserve(snap, p, "unattended", lib.SubmitKindChild, "child", false, true, false, 1); h != nil || why != "install ceiling" {
		t.Fatalf("a script child at the ceiling: %v, %q; want the ceiling", h != nil, why)
	}
}

// The profile's concurrency still caps its script runs, inside the share.
func TestTheProfilesConcurrencyStillCapsItsScriptRuns(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 2, 1)
	if h, why := reserveScript(d, snap, "script-0"); h == nil {
		t.Fatalf("the first script run: %s", why)
	}
	if h, why := reserveScript(d, snap, "script-1"); h != nil || why != "profile concurrency" {
		t.Fatalf("a second script run at concurrency 1: %v, %q", h != nil, why)
	}
}

// With no share (0, or an older operator's config without the key), a
// script run is unattended top-level work on the shared slots, as before.
func TestWithoutAScriptShareAScriptRunTakesTheSharedSlots(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 0, 10)
	for i := range 2 {
		if h, why := reserveScript(d, snap, fmt.Sprintf("script-%d", i)); h == nil {
			t.Fatalf("script run %d: %s", i, why)
		}
	}
	if h, why := reserveScript(d, snap, "script-2"); h != nil || why != "the free slots are reserved for other kinds" {
		t.Fatalf("a third script run with the shared slots full: %v, %q", h != nil, why)
	}
	if why := refused(d, snap, "chat", "unattended", lib.SubmitKindTop); why == "" {
		t.Fatal("a scheduled model run found a shared slot the script runs hold")
	}
}

// Only a top-level script run is one: a model task, and a script child
// (#8282), are placed as they always were.
func TestOnlyATopLevelScriptRunTakesTheScriptShare(t *testing.T) {
	sc := &lib.DispatchScript{Name: "stall-scan", Path: "/opt/scripts/stall_scan.py"}
	for _, tc := range []struct {
		kind   string
		script *lib.DispatchScript
		want   bool
	}{{lib.SubmitKindTop, sc, true}, {lib.SubmitKindTop, nil, false}, {lib.SubmitKindChild, sc, false}, {lib.SubmitKindChild, nil, false}} {
		if got := takesScriptShare(tc.kind, tc.script); got != tc.want {
			t.Errorf("takesScriptShare(%s, script=%v) = %v, want %v", tc.kind, tc.script != nil, got, tc.want)
		}
	}
}

// The over-cap report names a script run in the share as its own kind.
func TestTheOverCapReportCountsTheScriptShare(t *testing.T) {
	d := bareDispatcher()
	snap := scriptSnapshot(6, 2, 10)
	if h, why := reserveScript(d, snap, "script-0"); h == nil {
		t.Fatal(why)
	}
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	_, held := d.overCapReport(nil)
	if held[holdingScriptShare] != 1 || held[holdingUnattended] != 1 {
		t.Fatalf("held = %v", held)
	}
}

// Skew, both ways. An older operator's config has no scriptReserve and
// decodes to 0, today's placement. A newer operator's is decoded with
// json.Unmarshal, which ignores keys a dispatcher doesn't know, so an older
// dispatcher reads it as it reads today's (it keeps script runs on the
// shared slots); the store here takes an unknown key the same way.
func TestTheScriptShareConfigIsSafeAcrossVersions(t *testing.T) {
	base := testDispatchConfig(6, testProfile("helpers", 2, "unattended"))
	raw, err := json.Marshal(base)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "scriptReserve") {
		t.Fatalf("a config with no share renders the key: %s", raw)
	}
	s := NewConfigStore(nil)
	if err := s.Update(raw); err != nil || s.Config().ScriptReserve != 0 {
		t.Fatalf("a config without the key: %v, share %d", err, s.Config().ScriptReserve)
	}
	withShare := strings.Replace(string(raw), `"ceiling":6`, `"ceiling":6,"scriptReserve":2,"someLaterKey":{"x":1}`, 1)
	if withShare == string(raw) {
		t.Fatalf("the test config has no ceiling key to edit: %s", raw)
	}
	if err := s.Update([]byte(withShare)); err != nil || s.Config().ScriptReserve != 2 {
		t.Fatalf("a config with the share and a key this dispatcher doesn't know: %v, share %d", err, s.Config().ScriptReserve)
	}
	for _, bad := range []int{-1, lib.MaxScriptReserve + 1} {
		c := base
		c.ScriptReserve = bad
		if c.Validate() == nil {
			t.Errorf("scriptReserve %d validated", bad)
		}
	}
}

// A script run re-adopted after a restart goes back into the share when its
// lease record says it held a slot there and the config still has one, so
// a rollout doesn't move the share's runs onto the shared slots. A record
// from an older dispatcher has no bit, and its task counts on the ceiling.
func TestAReadoptedScriptRunGoesBackIntoTheShare(t *testing.T) {
	withShare, noShare := scriptSnapshot(6, 2, 10), scriptSnapshot(6, 0, 10)
	for _, tc := range []struct {
		name string
		rec  lib.LeaseRecord
		kind string
		snap lib.DispatchConfig
		want bool
	}{
		{"its record says so", lib.LeaseRecord{ScriptShare: true}, lib.SubmitKindTop, withShare, true},
		{"an older record", lib.LeaseRecord{}, lib.SubmitKindTop, withShare, false},
		{"no share now", lib.LeaseRecord{ScriptShare: true}, lib.SubmitKindTop, noShare, false},
		{"a child", lib.LeaseRecord{ScriptShare: true}, lib.SubmitKindChild, withShare, false},
	} {
		if got := adoptedInScriptShare(tc.rec, tc.kind, tc.snap); got != tc.want {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
	raw, err := json.Marshal(lib.LeaseRecord{TaskID: "t"})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "scriptShare") {
		t.Fatalf("a record outside the share writes the key: %s", raw)
	}
	var back lib.LeaseRecord
	if err := json.Unmarshal([]byte(`{"taskId":"t","scriptShare":true}`), &back); err != nil || !back.ScriptShare {
		t.Fatalf("the bit doesn't read back: %v %+v", err, back)
	}
}

// Through the bus and handle: with every shared slot held by scheduled model
// runs, a delivered script-run trigger runs in the script share, and a
// delivered model run of the same profile stays queued, never taking the
// share. So handle hands reserve whether the submission is a script run.
func TestADeliveredScriptRunTakesTheShareAndAModelRunDoesNot(t *testing.T) {
	b := newBus(t, "job-task-script", "job-task-model")
	b.ensure("inv", 4, 0, "unattended")
	w := b.worker("inv", "unattended", "job-task-script", answerAccept, 200*time.Millisecond)
	wm := b.worker("inv", "unattended", "job-task-model", answerAccept, 200*time.Millisecond)
	script := lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "stall_watch.py", TimeoutSeconds: 30}
	ti := unattendedInstall(10, func(c *lib.DispatchConfig) {
		c.Profiles[0].Scripts = []lib.DispatchScript{script}
		c.ScriptReserve = 2
	})
	d, _ := b.runDispatcherWith(testConfig(), ti, &fakeVerifier{}, newFakeJobs(100*time.Millisecond))
	snap := ti.src.Config()
	fill(t, d, snap, "inv", "unattended", lib.SubmitKindTop, snap.Ceiling-snap.ChildReserve-snap.InteractiveReserve)

	env := triggeredEnv(t, "inv", "task-script", "cap-ok", `{"name":"schedule/stall-watch","origin":"builtin","script":"stall-watch"}`, map[string]string{})
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("inv", "unattended", lib.SubmitKindTop, "task-script"), env); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-script", 15*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("the script run with the shared slots full: terminal %+v, want completed in the share", ts)
	}
	if !w.startedTask("task-script") {
		t.Fatal("the script run completed without its worker starting it")
	}
	b.submit("inv", "unattended", lib.SubmitKindTop, "task-model")
	time.Sleep(3 * time.Second)
	if wm.startedTask("task-model") || len(b.terminalsOf("task-model")) != 0 {
		t.Fatal("a model run took the script share with the shared slots full")
	}
}
