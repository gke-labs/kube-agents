package workeradapter

import (
	"os"
	"os/exec"
	"syscall"
	"testing"
	"time"
)

// killLeftovers always ends the harness's own process group, and runs the
// namespace-wide kill and the reap only when the adapter is the container's
// init: an adapter that isn't (agy under its waiver, a run by hand) must
// never reach processes it doesn't own.
func TestKillLeftoversReachesTheNamespaceOnlyAsInit(t *testing.T) {
	for _, asInit := range []bool{false, true} {
		cmd := exec.Command("sleep", "60")
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		prevPID, prevKill, prevReap := adapterPID, killEveryoneButMe, reapKilledChildren
		var kills, reaps int
		adapterPID = os.Getpid
		if asInit {
			adapterPID = func() int { return containerInitPID }
		}
		killEveryoneButMe = func() { kills++ }
		reapKilledChildren = func(time.Duration) { reaps++ }
		(&harnessProc{cmd: cmd}).killLeftovers()
		adapterPID, killEveryoneButMe, reapKilledChildren = prevPID, prevKill, prevReap

		done := make(chan error, 1)
		go func() { done <- cmd.Wait() }()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			_ = cmd.Process.Kill()
			t.Fatalf("as init %v: the harness's process group outlived killLeftovers", asInit)
		}
		want := 0
		if asInit {
			want = 1
		}
		if kills != want || reaps != want {
			t.Errorf("as init %v: namespace kills %d, reaps %d; want %d of each", asInit, kills, reaps, want)
		}
	}
}
