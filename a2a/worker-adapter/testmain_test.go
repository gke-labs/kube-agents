package workeradapter

import (
	"os"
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

// TestMain stands the adapter in as the container's init for the whole
// package, with no other process to sweep: core-agent, the default harness,
// checks that before every turn (checkTurnBoundary), and a test process is
// not pid 1. A test that has processes of its own to sweep, or that checks
// the boundary itself, sets its own scope (useRespawnScope), which replaces
// this one for that test.
func TestMain(m *testing.M) {
	adapterPID = func() int { return containerInitPID }
	killEveryoneButMe = func() {}
	reapKilledChildren = func(time.Duration) {}
	otherProcesses = func() ([]int, error) { return nil, nil }
	sweepSettle = 0
	os.Exit(m.Run())
}
