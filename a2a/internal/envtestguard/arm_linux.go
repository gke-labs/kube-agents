//go:build linux

package envtestguard

import (
	"fmt"
	"syscall"
)

// armParentDeath asks for SIGKILL when the parent dies. The caller then
// checks the parent is still the one that started this server.
func armParentDeath() error {
	if _, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_SET_PDEATHSIG, uintptr(syscall.SIGKILL), 0); errno != 0 {
		return fmt.Errorf("prctl(PR_SET_PDEATHSIG): %w", errno)
	}
	return nil
}
