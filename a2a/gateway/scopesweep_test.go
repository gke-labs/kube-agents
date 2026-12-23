package gateway

import (
	"fmt"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func sweepClusters(n int) []lib.ScopeCluster {
	out := make([]lib.ScopeCluster, n)
	for i := range out {
		out[i] = lib.ScopeCluster{Project: fmt.Sprintf("p%05d", i), Location: "us-central1", Cluster: "c"}
	}
	return out
}

func dayAt(k int) time.Time { return time.Unix(int64(k)*86400+6*3600, 0).UTC() }

// Below the window cap the whole accepted list is listed every run, and
// nothing is left out.
func TestASweepUnderTheCapListsEveryCluster(t *testing.T) {
	s := scopeSweepWindow(sweepClusters(300), 300, false, dayAt(7))
	if len(s.Clusters) != 300 || s.NotListed != 0 || s.Truncated || s.Offset != 0 {
		t.Fatalf("window = %d listed, %d not, truncated %t, offset %d", len(s.Clusters), s.NotListed, s.Truncated, s.Offset)
	}
	if _, err := lib.ScopeClustersSweepPart(s); err != nil {
		t.Fatal(err)
	}
}

// Over the cap the window is a constant 1,024, rotating by day, flagged and
// counted, never a silent cut.
func TestASweepOverTheCapIsAFlaggedRotatingWindow(t *testing.T) {
	all := sweepClusters(2500)
	s := scopeSweepWindow(all, 2500, false, dayAt(1))
	if len(s.Clusters) != lib.ScopeClustersSweepMaxNames || s.NotListed != 2500-lib.ScopeClustersSweepMaxNames || !s.Truncated {
		t.Fatalf("window = %d listed, %d not, truncated %t", len(s.Clusters), s.NotListed, s.Truncated)
	}
	if s.Offset != lib.ScopeClustersSweepMaxNames%2500 || s.Clusters[0] != all[s.Offset] {
		t.Fatalf("day 1 starts at %d (%v), want %d", s.Offset, s.Clusters[0], lib.ScopeClustersSweepMaxNames)
	}
	if _, err := lib.ScopeClustersSweepPart(s); err != nil {
		t.Fatal(err)
	}
}

// A cluster past position 1,024 is listed on a later run, and across
// ceil(N/W) consecutive days every cluster is listed at least once.
func TestEveryClusterIsListedWithinCeilNOverWRuns(t *testing.T) {
	for _, n := range []int{1025, 2048, 2500, 5000} {
		all := sweepClusters(n)
		seen := map[lib.ScopeCluster]bool{}
		w := lib.ScopeClustersSweepMaxNames
		runs := (n + w - 1) / w
		for k := 100; k < 100+runs; k++ {
			for _, c := range scopeSweepWindow(all, n, false, dayAt(k)).Clusters {
				seen[c] = true
			}
		}
		if len(seen) != n {
			t.Errorf("n=%d: %d of %d listed across %d runs", n, len(seen), n, runs)
		}
	}
}

// The same run's time gives the same window, so a retry lists what the
// first attempt did.
func TestTheSameRunTimeGivesTheSameWindow(t *testing.T) {
	all := sweepClusters(3000)
	a := scopeSweepWindow(all, 3000, false, dayAt(42))
	b := scopeSweepWindow(all, 3000, false, dayAt(42).Add(3*time.Hour))
	if a.Offset != b.Offset {
		t.Fatalf("same day, offsets %d and %d", a.Offset, b.Offset)
	}
}

// An unknown count is a lower bound: the window lists what is known and is
// flagged truncated, and no count is guessed.
func TestAnUnknownCountSweepIsFlagged(t *testing.T) {
	s := scopeSweepWindow(sweepClusters(40), 40, true, dayAt(3))
	if !s.Unknown || !s.Truncated || len(s.Clusters) != 40 || s.Count != 40 {
		t.Fatalf("unknown sweep = %+v", s)
	}
	if _, err := lib.ScopeClustersSweepPart(s); err != nil {
		t.Fatal(err)
	}
}

// Only a script run gets more than one round: ceil(listed / width), held to
// the script ceiling, where the width is the script width (widthFor), not
// the setting. Every other parent keeps DelegationRoundsMax.
func TestRoundsForSplitsScriptRunsFromEveryOtherParent(t *testing.T) {
	g := &Gateway{cfg: &Config{DelegationWidthMax: 10, DelegationRoundsMax: 1, ScriptDelegationRoundsMax: 16}}
	sweeper := TaskRef{TriggerScript: "leeway-watch"}
	for _, tc := range []struct {
		listed int
		want   int
	}{{0, 1}, {1, 1}, {scriptDelegationWidth, 1}, {scriptDelegationWidth + 1, 2}, {25, 2}, {100, 7}, {1024, 16}} {
		if got := g.scriptRoundsFor(sweeper, tc.listed); got != tc.want {
			t.Errorf("listed %d: rounds %d, want %d", tc.listed, got, tc.want)
		}
	}
	script := TaskRef{TriggerScript: "leeway-watch", ScriptRounds: 7}
	if got := g.roundsFor(script); got != 7 {
		t.Errorf("script run: %d, want its recorded 7", got)
	}
	for name, p := range map[string]TaskRef{
		"model run":                          {ScriptRounds: 7},
		"script run with no recorded rounds": {TriggerScript: "leeway-watch"},
		"session parent":                     {},
	} {
		if got := g.roundsFor(p); got != 1 {
			t.Errorf("%s: %d, want DelegationRoundsMax 1", name, got)
		}
	}
	g.cfg.ScriptDelegationRoundsMax = 4
	if got := g.scriptRoundsFor(sweeper, 1024); got != 4 {
		t.Errorf("held to the setting: %d, want 4", got)
	}
}

// Two publishes either side of 00:00 UTC are on consecutive days, so their
// windows are consecutive: the second starts where the first ended.
func TestPublishesEitherSideOfMidnightGiveConsecutiveWindows(t *testing.T) {
	all := sweepClusters(5000)
	midnight := time.Unix(200*86400, 0).UTC()
	before := scopeSweepWindow(all, 5000, false, midnight.Add(-5*time.Second))
	after := scopeSweepWindow(all, 5000, false, midnight.Add(5*time.Second))
	w := lib.ScopeClustersSweepMaxNames
	if after.Offset != (before.Offset+w)%5000 {
		t.Fatalf("before %d, after %d: want consecutive windows", before.Offset, after.Offset)
	}
}

// Under an unknown count, NotListed is still what the window is known to
// leave out, so a run never reports fewer clusters unchecked than that.
func TestAnUnknownCountSweepCountsWhatItKnowsIsLeftOut(t *testing.T) {
	s := scopeSweepWindow(sweepClusters(1500), 1500, true, dayAt(2))
	if s.NotListed != 1500-lib.ScopeClustersSweepMaxNames || !s.Truncated || !s.Unknown {
		t.Fatalf("unknown sweep = %d not listed, truncated %t; want %d", s.NotListed, s.Truncated, 1500-lib.ScopeClustersSweepMaxNames)
	}
	if _, err := lib.ScopeClustersSweepPart(s); err != nil {
		t.Fatal(err)
	}
}

// Over the window cap, leftOut counts the clusters the window doesn't list
// as well as the listed ones past rounds × width, and the unlisted ones
// alone when the rounds reach every listed cluster.
func TestLeftOutCountsTheClustersTheWindowDoesNotList(t *testing.T) {
	t.Parallel()
	const n = 2000
	s := scopeSweepWindow(sweepClusters(n), n, false, dayAt(5))
	notListed := n - lib.ScopeClustersSweepMaxNames
	if s.NotListed != notListed {
		t.Fatalf("window leaves out %d, want %d", s.NotListed, notListed)
	}
	if got := sweepLeftOut(s, 16, scriptDelegationWidth); got == nil || got.Count != notListed+lib.ScopeClustersSweepMaxNames-16*scriptDelegationWidth {
		t.Fatalf("left out past 16 rounds = %+v, want %d", got, notListed+lib.ScopeClustersSweepMaxNames-16*scriptDelegationWidth)
	}
	if got := sweepLeftOut(s, lib.ScopeClustersSweepMaxNames, 1); got == nil || got.Count != notListed {
		t.Fatalf("left out with every listed cluster reached = %+v, want the %d unlisted", got, notListed)
	}
}

// Under an unknown count leftOut is always set, its count the lower bound,
// even when nothing known is left out, and a delegateTargets part carries it;
// under a known count with nothing left out there is none.
func TestAnUnknownCountSweepAlwaysSetsLeftOut(t *testing.T) {
	t.Parallel()
	s := scopeSweepWindow(sweepClusters(40), 40, true, dayAt(3))
	got := sweepLeftOut(s, 3, scriptDelegationWidth)
	if got == nil || got.Count != 0 {
		t.Fatalf("left out under an unknown count = %+v, want a count of 0", got)
	}
	if _, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{}, RoundsMax: 3, LeftOut: got}); err != nil {
		t.Fatalf("targets part with that leftOut: %v", err)
	}
	known := scopeSweepWindow(sweepClusters(40), 40, false, dayAt(3))
	if got := sweepLeftOut(known, 3, scriptDelegationWidth); got != nil {
		t.Fatalf("left out under a known count with every cluster reached = %+v, want none", got)
	}
}
