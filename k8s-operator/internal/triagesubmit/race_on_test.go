//go:build race

package triagesubmit

// raceEnabled reports a -race build, whose instrumentation slows tight loops
// by an order of magnitude; the view's time budget is skipped under it.
const raceEnabled = true
