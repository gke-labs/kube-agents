package workeradapter

import (
	"os"
	"testing"
	"time"
)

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
