//go:build unix

package envtestguard

import (
	"errors"
	"syscall"
)

// processAlive reports whether pid names a running process (or one this
// process may not signal, which is alive all the same).
func processAlive(pid int) bool {
	err := syscall.Kill(pid, 0)
	return err == nil || errors.Is(err, syscall.EPERM)
}
