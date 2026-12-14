package answerscrub

import "testing"

// largeInput marks a test that scrubs megabytes of text on one goroutine.
// The race detector has nothing to find there and multiplies the scan's CPU
// time by ten to twenty, which made this package the largest consumer of CPU
// in the module's -race run. These tests run in the pass without -race
// (a2a-test.yml, "Run Tests"), and are skipped in the pass with it.
func largeInput(t *testing.T) {
	t.Helper()
	if raceEnabled {
		t.Skip("a single-goroutine scan of a large input; it runs in the pass without -race")
	}
}
