//go:build !linux

package envtestguard

// armParentDeath does nothing outside Linux, which has no parent-death
// signal: the server runs as it did without the guard.
func armParentDeath() error { return nil }
