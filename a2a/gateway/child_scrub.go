package gateway

import (
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// The gateway's scrub of a child's words on every route they reach a parent
// (#9807): a profile parent's .in (publishChildResult), a session parent's
// wake (wakeSession), a fan-out's wake (batchChildEnded) and a re-spawned
// parent's rehydration primer (buildRehydrationPrimer).
const (
	// childResultScrubMargin is the most text past a route's cap the scrub
	// reads, so a credential shape the cap would split is read whole.
	childResultScrubMargin = 16 << 10
	// childResultScrubMarginMin is the least: a cap smaller than it (the
	// primer's) is read with this much past it, which holds a PEM block.
	childResultScrubMarginMin = 4 << 10
	// childScrubbedWarning is the Warn a changed text logs. It names the
	// child, its profile, the parent, the state and the route, never the text.
	childScrubbedWarning = "child result scrubbed at the gateway: the executor's own scrub let a credential shape through"
)

// gatewayScrub is the gateway's pass over a child's words: the executors' own
// two steps (answerscrub.Scrub with no seen values is ScrubInline, then
// ScrubMarkerBracketRuns), so a text an executor scrubbed passes unchanged,
// and a second pass changes nothing (answerscrub's contract tests).
func gatewayScrub(s string) string {
	return answerscrub.ScrubMarkerBracketRuns(answerscrub.ScrubInline(s))
}

// scrubMargin is how far past capBytes the scrub reads: as far as the cap
// itself, between childResultScrubMarginMin and childResultScrubMargin.
func scrubMargin(capBytes int) int {
	return min(childResultScrubMargin, max(childResultScrubMarginMin, capBytes))
}

// scrubWindow is text scrubbed over the part of it that can survive a cut to
// capBytes, whether the scrub changed it, and whether the window cut it.
func scrubWindow(text string, capBytes int) (out string, changed, cut bool) {
	return scrubWindowWith(text, capBytes, gatewayScrub)
}

// scrubWindowWith is scrubWindow with the scrub passed in, for tests. The
// window is capBytes plus scrubMargin. When it cut the text, the scrubbed
// window drops its last scrubMargin bytes, so a scrub that shortened it can't
// bring the window's edge, which may split a credential shape, inside the cap.
func scrubWindowWith(text string, capBytes int, scrub func(string) string) (out string, changed, cut bool) {
	margin := scrubMargin(capBytes)
	window := truncateBytes(text, capBytes+margin)
	out = scrub(window)
	changed = out != window
	cut = len(window) < len(text)
	if cut {
		out = truncateBytes(out, max(0, len(out)-margin))
	}
	return out, changed, cut
}

// capWithNote is out cut to capBytes, ending in note, when the window cut it
// or it is still longer than capBytes; otherwise out as it is.
func capWithNote(out string, cut bool, capBytes int, note string) string {
	if cut || len(out) > capBytes {
		return truncateBytes(out, max(0, capBytes-len(note))) + note
	}
	return out
}

// noteChildScrubbed logs childScrubbedWarning for a child's text the scrub
// changed on route path, and counts it there.
func (g *Gateway) noteChildScrubbed(path string, child TaskRef, parentID string, state lib.TaskState) {
	g.log.Warn(childScrubbedWarning,
		"child", child.ID, "profile", child.Addressee, "parent", parentID, "state", string(state), "path", path)
	g.metrics.childResultScrubbed(path)
}
