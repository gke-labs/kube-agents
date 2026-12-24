//go:build !unix

package envtestguard

// processAlive assumes a process is alive where it cannot check, so no links
// directory is removed out from under a running test.
func processAlive(int) bool { return true }
