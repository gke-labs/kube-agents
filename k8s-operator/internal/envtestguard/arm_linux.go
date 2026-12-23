//go:build linux

package envtestguard

import (
	"fmt"
	"os"
	"syscall"
)

// armParentDeath asks for SIGKILL when the parent dies, and fails if the
// parent is already gone (reparented to pid 1) by the time the request lands.
func armParentDeath() error {
	if _, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_SET_PDEATHSIG, uintptr(syscall.SIGKILL), 0); errno != 0 {
		return fmt.Errorf("prctl(PR_SET_PDEATHSIG): %w", errno)
	}
	if os.Getppid() == 1 {
		return fmt.Errorf("the test process that started this server is already gone")
	}
	return nil
}
