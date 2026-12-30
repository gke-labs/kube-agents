package gateway

import (
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// scopeSweepAllMax bounds how many accepted clusters the sweep's build walks
// into memory: far past any window, so the window and its rotation see every
// cluster an install could hold.
const scopeSweepAllMax = 1 << 20

// scopeSweepDay is the period of the sweep's window rotation: a window per
// UTC day (scopeSweepWindow).
const scopeSweepDay = 24 * time.Hour

// scopeSweepWindow is a script run's sweep from the ordered accepted list
// (all, Count of count, unknown when count is a lower bound): every cluster
// when they fit the window, else a window of the constant width
// lib.ScopeClustersSweepMaxNames starting at (k × W) mod N, wrapping, where k
// is at's day index. Consecutive days' windows start where the last ended, so
// a daily run lists every cluster within ceil(N / W) runs. at is the run's
// task start (TaskRef.StartedAt): a retry of the run returns the existing
// task, so a run's window is computed once. A daily slot a few seconds before
// 00:00 UTC can land on one day index twice or skip one through the publish
// delay; the skipped window's clusters come round on the next cycle, and
// NotListed reports them on every run. The clusters a window leaves out are
// counted (NotListed, Truncated), never dropped silently.
func scopeSweepWindow(all []lib.ScopeCluster, count int, unknown bool, at time.Time) lib.ScopeClustersSweep {
	n := len(all)
	out := lib.ScopeClustersSweep{Count: count, Clusters: []lib.ScopeCluster{}, Unknown: unknown}
	if out.Count < n {
		out.Count = n
	}
	w := min(n, lib.ScopeClustersSweepMaxNames)
	if w > 0 {
		k := int(at.Unix() / int64(scopeSweepDay/time.Second))
		if w < n {
			out.Offset = int((int64(k) * int64(w)) % int64(n))
		}
		out.Clusters = make([]lib.ScopeCluster, 0, w)
		for i := range w {
			out.Clusters = append(out.Clusters, all[(out.Offset+i)%n])
		}
	}
	// Under an unknown count this is a lower bound, never more than is
	// known to be left out.
	out.NotListed = out.Count - w
	out.Truncated = unknown || out.NotListed > 0
	return out
}

// scriptRoundsFor is the delegation rounds a script run whose sweep lists
// listed clusters may take: enough rounds of its width (widthFor, the script
// width) to cover them, at least one, held to ScriptDelegationRoundsMax.
func (g *Gateway) scriptRoundsFor(parent TaskRef, listed int) int {
	width := max(1, g.widthFor(parent))
	rounds := (listed + width - 1) / width
	return max(1, min(rounds, g.cfg.ScriptDelegationRoundsMax))
}

// roundsFor is the delegation rounds parent may take, at the checks in
// handleDelegateRequest and on its delegateTargets part (advertisedRounds): a
// script run (TaskRef.TriggerScript, which only the gateway sets, from the
// trigger bound into the run's minted grant) its recorded ScriptRounds, and
// every other parent DelegationRoundsMax, clamped to one.
func (g *Gateway) roundsFor(parent TaskRef) int {
	if parent.TriggerScript != "" && parent.ScriptRounds > 0 {
		return parent.ScriptRounds
	}
	return g.cfg.DelegationRoundsMax
}

// scriptScopeSweep is a script run's sweep and the rounds it may take, from
// one build of its scope: the accepted clusters through the page's own
// verdict and order (profileScopeClustersUpTo), windowed by the run's start
// (scopeSweepWindow). The page is built from a second read of the resolved
// scope within the same publish (profileTargetsPartsWithPage), by the same
// verdict and order, so it is the sweep's first entries unless the resolved
// scope changed between the two reads. ok is false for any parent that isn't
// a script run, which gets no sweep and keeps DelegationRoundsMax. leftOut
// counts what this run won't reach (sweepLeftOut). It names none: which
// listed clusters a run checks is the script's choice (least recently checked
// first), so the gateway can't say which are left, only how many.
func (g *Gateway) scriptScopeSweep(parent TaskRef, taskID string, at time.Time) (sweep lib.ScopeClustersSweep, rounds int, leftOut *lib.DelegateLeftOut, ok bool) {
	if parent.TriggerScript == "" {
		return lib.ScopeClustersSweep{}, 0, nil, false
	}
	all := g.profileScopeClustersUpTo(parent, taskID, scopeSweepAllMax)
	sweep = scopeSweepWindow(all.Clusters, all.Count, all.Unknown, at)
	rounds = g.scriptRoundsFor(parent, len(sweep.Clusters))
	return sweep, rounds, sweepLeftOut(sweep, rounds, g.widthFor(parent)), true
}

// sweepLeftOut counts what a run of rounds rounds of width won't reach of
// sweep: its NotListed plus the listed clusters beyond rounds × width. It is
// nil when that is none and the sweep's count is known; under an unknown
// count it is always set, the count a lower bound (possibly 0), so the
// targets part never says nothing is left out when the sweep can't know.
func sweepLeftOut(sweep lib.ScopeClustersSweep, rounds, width int) *lib.DelegateLeftOut {
	reach := min(len(sweep.Clusters), rounds*max(1, width))
	beyond := len(sweep.Clusters) - reach
	if !sweep.Unknown && sweep.NotListed == 0 && beyond == 0 {
		return nil
	}
	return &lib.DelegateLeftOut{Count: sweep.NotListed + beyond}
}

// scriptSweepParts is the scopeClustersSweep part a script run's submission
// carries, when its profile delegates, built once: it records the rounds the
// run may take and what it leaves out on ref, for its delegateTargets part
// (profileDelegateTargets) and the delegation's checks (roundsFor). Any other
// run gets none, and a sweep that can't be built is logged and left off: the
// run then has the page and one round.
func (g *Gateway) scriptSweepParts(ref *TaskRef, taskID string) []lib.Part {
	if !g.profileDelegates(ref.Addressee) {
		return nil
	}
	sweep, rounds, leftOut, ok := g.scriptScopeSweep(*ref, taskID, ref.StartedAt)
	if !ok {
		return nil
	}
	part, err := lib.ScopeClustersSweepPart(sweep)
	if err != nil {
		g.log.Warn("scope sweep not attached to a script run; it sweeps the page in one round", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "err", err)
		return nil
	}
	ref.ScriptRounds, ref.scriptLeftOut = rounds, leftOut
	return []lib.Part{part}
}
