package workeradapter

import (
	"fmt"
	"os"
	"reflect"
	"testing"
	"time"
)

// realProcessScope is the adapter's process sweep as shipped: the real pid,
// kill, reap and process listing. Package variables are initialized before
// TestMain runs, so these are the real ones, captured before TestMain stubs
// them; useRealProcessScope puts them back for a test that runs as a
// container's init and must exercise the sweep itself (the isolation canary's
// guarded leg, #10542).
var realProcessScope = struct {
	pid    func() int
	kill   func()
	reap   func(time.Duration)
	others func() ([]int, error)
	settle time.Duration
}{adapterPID, killEveryoneButMe, reapKilledChildren, otherProcesses, sweepSettle}

// useRealProcessScope restores the shipped sweep for t, and TestMain's stubs
// when t ends. Only for a test that is pid 1 in its own container: the real
// kill signals every other process the test can see.
func useRealProcessScope(t *testing.T) {
	t.Helper()
	prevPID, prevKill, prevReap, prevOthers, prevSettle := adapterPID, killEveryoneButMe, reapKilledChildren, otherProcesses, sweepSettle
	t.Cleanup(func() {
		adapterPID, killEveryoneButMe, reapKilledChildren, otherProcesses, sweepSettle = prevPID, prevKill, prevReap, prevOthers, prevSettle
	})
	r := realProcessScope
	adapterPID, killEveryoneButMe, reapKilledChildren, otherProcesses, sweepSettle = r.pid, r.kill, r.reap, r.others, r.settle
}

// processScopeIsReal reports how the sweep in place differs from the shipped
// one, or "": the function values must be realProcessScope's, and those must
// be the shipped ones (the real pid is this process's, never TestMain's pid 1,
// and the real settle is the shipped bound, never TestMain's 0).
func processScopeIsReal() string {
	r := realProcessScope
	same := func(a, b any) bool { return reflect.ValueOf(a).Pointer() == reflect.ValueOf(b).Pointer() }
	switch {
	case os.Getpid() != containerInitPID && r.pid() != os.Getpid():
		return fmt.Sprintf("realProcessScope.pid reads %d, not this process (%d): it captured a stub", r.pid(), os.Getpid())
	case r.settle == 0:
		return "realProcessScope.settle is 0: it captured TestMain's stub"
	case !same(adapterPID, r.pid), !same(killEveryoneButMe, r.kill), !same(reapKilledChildren, r.reap), !same(otherProcesses, r.others), sweepSettle != r.settle:
		return "the sweep in place is not realProcessScope's"
	}
	return ""
}

// TestMain stands the adapter in as the container's init for the whole
// package, with no other process to sweep: core-agent, the default harness,
// checks that before every turn (checkTurnBoundary), and a test process is
// not pid 1. A test that has processes of its own to sweep, or that checks
// the boundary itself, sets its own scope (useRespawnScope), which replaces
// this one for that test.
func TestMain(m *testing.M) {
	// The test binary also stands in for a script that talks to its delegate
	// socket (scriptdelegate_test.go): run so, it plays its plan and exits.
	if plan := os.Getenv(scriptDelegateHelperEnv); plan != "" {
		os.Exit(scriptDelegateHelper(plan))
	}
	adapterPID = func() int { return containerInitPID }
	killEveryoneButMe = func() {}
	reapKilledChildren = func(time.Duration) {}
	otherProcesses = func() ([]int, error) { return nil, nil }
	sweepSettle = 0
	os.Exit(m.Run())
}

// The isolation canary's guarded leg checks the shipped sweep, not TestMain's
// stubs (#10542): realProcessScope holds the shipped functions, captured
// before TestMain stubbed them, and useRealProcessScope puts exactly those in
// place. It runs in the package's normal tests, not only as pid 1, so a
// change that hands the canary the stubs again fails here. It never calls the
// real kill.
func TestTheCanaryGetsTheShippedSweep(t *testing.T) {
	if why := processScopeIsReal(); why == "" {
		t.Fatal("before useRealProcessScope, the sweep in place already reads as real: TestMain's stubs are not in place")
	}
	useRealProcessScope(t)
	if why := processScopeIsReal(); why != "" {
		t.Fatal(why)
	}
}
