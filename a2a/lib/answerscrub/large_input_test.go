package answerscrub

import "testing"

// largeInput marks a test that is one CPU-heavy scan on one goroutine: a
// large input, or a large corpus of short ones. The race detector has
// nothing to find there and multiplies the scan's CPU time by ten to twenty.
// On 2026-12-14, on four cores, this package's -race run alone took about
// 770 seconds with these tests and about 80 without. They run in the pass
// without -race (a2a-test.yml, "Run Tests"), and are skipped in the pass
// with it.
func largeInput(t *testing.T) {
	t.Helper()
	if raceEnabled {
		t.Skip("a CPU-heavy scan on one goroutine; it runs in the pass without -race")
	}
}
