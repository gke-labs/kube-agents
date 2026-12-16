package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// startSweepRig is a trigger rig whose resolved scope lists n clusters in
// member-a (and nothing else), at width 3, with fleet-audit delegating.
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
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: string(doc)},
	})
	tr.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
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
	want := (len(sweep.Clusters) + 2) / 3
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
	tr := startSweepRig(t, 25, func(c *Config) { c.ScriptDelegationRoundsMax = 2 })
	origin, _ := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	sweep, _ := sweepOn(t, &origin)
	got := targetsOn(t, &origin)
	if got.RoundsMax != 2 {
		t.Fatalf("rounds %d, want the setting's 2", got.RoundsMax)
	}
	if got.LeftOut == nil || got.LeftOut.Count != len(sweep.Clusters)-2*3+sweep.NotListed {
		t.Fatalf("left out = %+v, want %d", got.LeftOut, len(sweep.Clusters)-2*3+sweep.NotListed)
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

// The delegation's own checks hold a script run to its recorded rounds, not
// DelegationRoundsMax: with the setting at one, a parent recorded as a script
// run with two rounds takes its second round.
func TestTheRoundsChecksHoldAScriptRunToItsRecordedRounds(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	ctx := context.Background()
	conv := "console:tab-script-rounds"
	parent, origin, first := profileBatchParent(t, r, conv, "a", "b")
	if r.g.cfg.DelegationRoundsMax != 1 {
		t.Fatalf("DelegationRoundsMax = %d, want 1", r.g.cfg.DelegationRoundsMax)
	}
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == origin.TaskID {
			rec.Tasks[i].TriggerScript, rec.Tasks[i].ScriptRounds = "leeway-watch", 2
		}
	}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	completeChild(t, r, first[0], "a is fine")
	completeChild(t, r, first[1], "b is fine")
	waitFor(t, "round one's two ends", func() bool { return len(childResultsOn(t, r, "chat", origin.TaskID)) == 2 })
	if err := parent.PublishArtifact(ctx, twoClusterBatch(t, "c", "d")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "round two's children submitted", func() bool { return len(clusterSubmissions(t, r)) == 4 })
}
