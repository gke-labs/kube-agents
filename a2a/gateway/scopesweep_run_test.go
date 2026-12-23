package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// startSweepRig is a trigger rig whose resolved scope lists n clusters in
// member-a (and nothing else), with the setting's width at 3 (a script run
// is held to the script width instead) and fleet-audit delegating.
func startSweepRig(t *testing.T, n int, cfg func(*Config)) *triggerRig {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(scTestScope), 0o600); err != nil {
		t.Fatal(err)
	}
	tr := startTriggerRig(t, func(c *Config) {
		c.ScopeFile = scope
		c.ManagementProject = scTestManagement
		c.DelegationWidthMax = 3
		c.ScriptDelegationRoundsMax = lib.DelegateRoundsCeiling
		if cfg != nil {
			cfg(c)
		}
	})
	decl := scopeFrom(t, scTestScope)
	now := time.Now().UTC().Format(time.RFC3339)
	pairs := make([][]string, n)
	for i := range pairs {
		pairs[i] = []string{"us-central1", fmt.Sprintf("c%03d", i)}
	}
	doc, err := json.Marshal(map[string]any{
		"v": 1, "resolvedAt": now, "memberHash": memberHash(decl), "state": "ok", "excludedProjects": []string{},
		"projects": []any{map[string]any{"id": "member-a", "via": []string{"folders/123"}, "outcome": "ok", "confirmedAt": now}},
		"clusters": map[string]any{"member-a": map[string]any{"at": now, "clusters": pairs}},
	})
	if err != nil {
		t.Fatal(err)
	}
	armResolvedScope(t, tr.g, "kubeagents-system", scTestConfigMap, string(doc))
	return tr
}

func sweepOn(t *testing.T, env *lib.Envelope) (lib.ScopeClustersSweep, bool) {
	t.Helper()
	s, ok, err := lib.ScopeClustersSweepOf(messageParts(t, env))
	if err != nil {
		t.Fatalf("sweep part: %v", err)
	}
	return s, ok
}

// A script run carries the sweep of every accepted cluster, and is offered
// and held to ceil(listed / width) rounds: the page is the sweep's first
// entries, and the run's recorded entry carries the same rounds the targets
// part advertises.
func TestAScriptRunCarriesItsSweepAndTheRoundsItCovers(t *testing.T) {
	t.Parallel()
	tr := startSweepRig(t, 25, nil)
	origin, _ := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	sweep, ok := sweepOn(t, &origin)
	if !ok {
		t.Fatal("a script run carries no sweep part")
	}
	page := scopeClustersOn(t, &origin)
	if len(sweep.Clusters) < len(page.Clusters) || sweep.Count != page.Count {
		t.Fatalf("sweep %d of %d, page %d of %d", len(sweep.Clusters), sweep.Count, len(page.Clusters), page.Count)
	}
	for i, c := range page.Clusters {
		if sweep.Clusters[i] != c {
			t.Fatalf("page entry %d is %v, sweep's %v: the page must be the sweep's first entries", i, c, sweep.Clusters[i])
		}
	}
	if len(sweep.Clusters) == 0 {
		t.Fatal("the sweep lists no cluster")
	}
	// The script width, not the setting's 3 (widthFor).
	want := (len(sweep.Clusters) + scriptDelegationWidth - 1) / scriptDelegationWidth
	if got := targetsOn(t, &origin); got.RoundsMax != want {
		t.Fatalf("targets advertise %d rounds, want %d", got.RoundsMax, want)
	}
	rec, err := tr.g.reg.Get(context.Background(), scriptRunKey)
	if err != nil || rec == nil {
		t.Fatalf("the run's record: %v", err)
	}
	entry, _ := rec.TaskRefFor(origin.TaskID)
	if entry.ScriptRounds != want || tr.g.roundsFor(entry) != want {
		t.Fatalf("the recorded entry holds %d rounds (roundsFor %d), want %d", entry.ScriptRounds, tr.g.roundsFor(entry), want)
	}
}

// Past the setting's rounds, the listed clusters a run won't reach are
// counted on its targets part, never dropped silently.
func TestAScriptRunPastItsRoundsCountsWhatItLeavesOut(t *testing.T) {
	t.Parallel()
	tr := startSweepRig(t, 3*scriptDelegationWidth, func(c *Config) { c.ScriptDelegationRoundsMax = 2 })
	origin, _ := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	sweep, _ := sweepOn(t, &origin)
	got := targetsOn(t, &origin)
	if got.RoundsMax != 2 {
		t.Fatalf("rounds %d, want the setting's 2", got.RoundsMax)
	}
	if want := len(sweep.Clusters) - 2*scriptDelegationWidth + sweep.NotListed; got.LeftOut == nil || got.LeftOut.Count != want {
		t.Fatalf("left out = %+v, want %d", got.LeftOut, want)
	}
}

// A prompt run of the same profile gets no sweep, and stays at one round.
func TestAPromptRunGetsNoSweepAndOneRound(t *testing.T) {
	t.Parallel()
	tr := startSweepRig(t, 25, nil)
	origin, _ := startScriptRun(t, tr, "fleet-audit", "", nil)
	if _, ok := sweepOn(t, &origin); ok {
		t.Fatal("a prompt run carries a sweep part")
	}
	if got := targetsOn(t, &origin); got.RoundsMax > 1 || got.LeftOut != nil {
		t.Fatalf("a prompt run is offered %d rounds and left out %+v", got.RoundsMax, got.LeftOut)
	}
}

// markScriptRun records the profile parent origin as a script run held to
// rounds rounds (TriggerScript, ScriptRounds), as scriptSweepParts does for a
// trigger's run. The gateway writes the record too, so a write over a
// revision it moved is read again and retried.
func markScriptRun(t *testing.T, r *rig, conv, taskID string, rounds int) {
	t.Helper()
	ctx := context.Background()
	waitFor(t, "the script run marked on the record", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		if err != nil || rec == nil {
			t.Fatalf("record: %v", err)
		}
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == taskID {
				rec.Tasks[i].TriggerScript, rec.Tasks[i].ScriptRounds = "leeway-watch", rounds
			}
		}
		err = r.g.reg.Put(ctx, rec)
		if err != nil && !errors.Is(err, ErrRecordChanged) {
			t.Fatal(err)
		}
		return err == nil
	})
}

// The delegation's own checks hold a script run to its recorded rounds, not
// DelegationRoundsMax: with the setting at one, a parent recorded as a script
// run with two rounds takes its second round, and its third request is
// refused under delegation.rounds, tagged round 3, with nothing minted.
func TestTheRoundsChecksHoldAScriptRunToItsRecordedRounds(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	ctx := context.Background()
	conv := "console:tab-script-rounds"
	parent, origin, first := profileBatchParent(t, r, conv, "a", "b")
	if r.g.cfg.DelegationRoundsMax != 1 {
		t.Fatalf("DelegationRoundsMax = %d, want 1", r.g.cfg.DelegationRoundsMax)
	}
	markScriptRun(t, r, conv, origin.TaskID, 2)
	completeChild(t, r, first[0], "a is fine")
	completeChild(t, r, first[1], "b is fine")
	waitFor(t, "round one's two ends", func() bool { return len(childResultsOn(t, r, "chat", origin.TaskID)) == 2 })
	if err := parent.PublishArtifact(ctx, twoClusterBatch(t, "c", "d")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "round two's children submitted", func() bool { return len(clusterSubmissions(t, r)) == 4 })
	for _, k := range clusterSubmissions(t, r)[2:] {
		completeChild(t, r, k, "done")
	}
	waitFor(t, "round two's two ends", func() bool { return len(childResultsOn(t, r, "chat", origin.TaskID)) == 4 })
	if err := parent.PublishArtifact(ctx, twoClusterBatch(t, "e", "f")); err != nil {
		t.Fatal(err)
	}
	var got []lib.DelegationRefusal
	waitFor(t, "round three refused to the parent", func() bool {
		got = refusalsOn(t, r, "chat", origin.TaskID)
		return len(got) > 0
	})
	if len(got) != 1 || got[0].Round != 3 || got[0].Busy || got[0].Text != roundsRefusal(2, false) {
		t.Fatalf("refusals = %+v, want one round-3 refusal %q", got, roundsRefusal(2, false))
	}
	if n := len(clusterSubmissions(t, r)); n != 4 {
		t.Fatalf("%d child submissions after round three, want the two rounds' 4", n)
	}
}

// A script run whose first request ended with no child (DelegationEnd, here
// a target outside the scope) has rounds left under its recorded
// ScriptRounds, though DelegationRoundsMax is one: its next request mints
// round two.
func TestAScriptRunsRefusedFirstRoundLeavesItsSecond(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	if r.g.cfg.DelegationRoundsMax != 1 {
		t.Fatalf("DelegationRoundsMax = %d, want 1", r.g.cfg.DelegationRoundsMax)
	}
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	ctx := context.Background()
	conv := "console:tab-script-refused-first"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- turn
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	markScriptRun(t, r, conv, origin.TaskID, 2)
	outside := delegateBatchArtifact(t,
		lib.DelegateTask{Addressee: "cluster", Text: "look at x", Parameters: targetParams("p2", "us-east1", "x")},
		lib.DelegateTask{Addressee: "cluster", Text: "look at y", Parameters: targetParams("p2", "us-east1", "y")})
	if err := parent.PublishArtifact(ctx, outside); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "round one refused", func() bool { return len(refusalsOn(t, r, "chat", origin.TaskID)) == 1 })
	rec, _ := r.g.reg.Get(ctx, conv)
	if p, _ := rec.TaskRefFor(origin.TaskID); p.DelegationEnd == "" || len(p.Children) != 0 || roundsUsed(p) != 1 {
		t.Fatalf("parent after round one = end %q children %v rounds used %d, want an end, no child, one round", p.DelegationEnd, p.Children, roundsUsed(p))
	}
	if err := parent.PublishArtifact(ctx, twoClusterBatch(t, "c", "d")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "round two minted", func() bool { return len(clusterSubmissions(t, r)) == 2 })
	rec, _ = r.g.reg.Get(ctx, conv)
	if p, _ := rec.TaskRefFor(origin.TaskID); p.DelegationRound != 2 || p.DelegationEnd != "" || len(p.Children) != 2 {
		t.Fatalf("parent after round two = round %d end %q children %v", p.DelegationRound, p.DelegationEnd, p.Children)
	}
}

// A script run's parent stays on the record through every round it may
// take: after four rounds of scriptDelegationWidth children fill the task
// history, a fifth round of one child still finds its parent, so the
// child's end reaches the parent and the parent's entry keeps its rounds.
func TestAScriptRunsParentSurvivesAOneChildRoundAfterFullRounds(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	ctx := context.Background()
	conv := "console:tab-script-one-child-round"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- turn
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	const fullRounds = 4
	markScriptRun(t, r, conv, origin.TaskID, fullRounds+1)
	for round := range fullRounds {
		tasks := make([]lib.DelegateTask, scriptDelegationWidth)
		for i := range tasks {
			c := fmt.Sprintf("r%d-c%d", round, i)
			tasks[i] = lib.DelegateTask{Addressee: "cluster", Text: "look at " + c, Parameters: targetParams("p1", "us-east1", c)}
		}
		if err := parent.PublishArtifact(ctx, delegateBatchArtifact(t, tasks...)); err != nil {
			t.Fatal(err)
		}
		minted := (round + 1) * scriptDelegationWidth
		waitFor(t, fmt.Sprintf("round %d's children submitted", round+1), func() bool { return len(clusterSubmissions(t, r)) == minted })
		for _, k := range clusterSubmissions(t, r)[minted-scriptDelegationWidth:] {
			completeChild(t, r, k, "done")
		}
		waitFor(t, fmt.Sprintf("round %d's ends", round+1), func() bool { return len(childResultsOn(t, r, "chat", origin.TaskID)) == minted })
	}
	if rec, _ := r.g.reg.Get(ctx, conv); len(rec.Tasks) != taskHistoryCap {
		t.Fatalf("history after %d full rounds = %d entries, want the cap %d", fullRounds, len(rec.Tasks), taskHistoryCap)
	}
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "cluster", "look at last", targetParams("p1", "us-east1", "last"))); err != nil {
		t.Fatal(err)
	}
	last := fullRounds*scriptDelegationWidth + 1
	waitFor(t, "the one-child round submitted", func() bool { return len(clusterSubmissions(t, r)) == last })
	rec, _ := r.g.reg.Get(ctx, conv)
	if p, ok := rec.TaskRefFor(origin.TaskID); !ok || p.ScriptRounds != fullRounds+1 {
		t.Fatalf("parent on the record after the one-child round = %v (rounds %d), want it kept with %d rounds", ok, p.ScriptRounds, fullRounds+1)
	}
	completeChild(t, r, clusterSubmissions(t, r)[last-1], "last is fine")
	waitFor(t, "the one-child round's end at the parent", func() bool { return len(childResultsOn(t, r, "chat", origin.TaskID)) == last })
}
