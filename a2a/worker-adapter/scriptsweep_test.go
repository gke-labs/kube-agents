package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// runScriptAndReadTargets runs a script that copies its targets file out,
// on a submission with parts, and returns what the file held.
func runScriptAndReadTargets(t *testing.T, name string, parts ...lib.Part) lib.ScriptDelegateTargets {
	t.Helper()
	r := newScriptDelegateRig(t, name)
	origin := r.submit(t, nil, parts...)
	sr := r.script(t, origin, `#!/bin/sh
cat "$KA_DELEGATE_TARGETS_FILE" > '`+r.path("targets")+`'
echo swept
`, 0o755, 30*time.Second)
	out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	raw, err := os.ReadFile(r.path("targets"))
	if err != nil {
		t.Fatal(err)
	}
	var held lib.ScriptDelegateTargets
	if err := json.Unmarshal(raw, &held); err != nil {
		t.Fatalf("targets file %s: %v", raw, err)
	}
	return held
}

// A script run's sweep part is written into its targets file beside the
// page, as the gateway sent it.
func TestAScriptRunsSweepIsInItsTargetsFile(t *testing.T) {
	sweep := lib.ScopeClustersSweep{Count: 30, Offset: 0, NotListed: 0}
	for i := range 30 {
		sweep.Clusters = append(sweep.Clusters, lib.ScopeCluster{Project: fmt.Sprintf("p%d", i), Location: "us-east1", Cluster: "prod"})
	}
	sweepPart, err := lib.ScopeClustersSweepPart(sweep)
	if err != nil {
		t.Fatal(err)
	}
	scopePart, err := lib.ScopeClustersPart(lib.ScopeClusters{Count: 30, Clusters: sweep.Clusters[:4], Truncated: true})
	if err != nil {
		t.Fatal(err)
	}
	held := runScriptAndReadTargets(t, "sweep1", targetsPart(t, helpersClusterTargets(4, 3)), scopePart, sweepPart)
	if held.ScopeClustersSweep == nil || !reflect.DeepEqual(*held.ScopeClustersSweep, sweep) {
		t.Fatalf("the targets file's sweep = %+v, want the submission's", held.ScopeClustersSweep)
	}
	if held.ScopeClusters == nil || len(held.ScopeClusters.Clusters) != 4 {
		t.Fatalf("the page = %+v, want the submission's four", held.ScopeClusters)
	}
}

// With no sweep part (a gateway from before it, or a run that isn't a
// script's), the targets file has none, and the script sweeps the page.
func TestATargetsFileWithoutASweepPartHasNone(t *testing.T) {
	held := runScriptAndReadTargets(t, "sweep2", targetsPart(t, helpersClusterTargets(4, 1)))
	if held.ScopeClustersSweep != nil {
		t.Fatalf("a submission with no sweep part wrote %+v", held.ScopeClustersSweep)
	}
}

// A data part under a key this worker doesn't know is passed over on every
// path to the script: the run completes, and the targets file carries only
// what it does know. This is the case of an older worker given a part a
// newer gateway sends.
func TestAnUnknownDataKeyIsPassedOverAndTheRunCompletes(t *testing.T) {
	unknown := lib.Part{Kind: "data", Data: json.RawMessage(`{"aPartFromALaterRelease":{"clusters":[]}}`)}
	held := runScriptAndReadTargets(t, "sweep3", targetsPart(t, helpersClusterTargets(4, 1)), unknown)
	if held.DelegateTargets == nil || held.ScopeClustersSweep != nil {
		t.Fatalf("targets file = %+v, want the targets and nothing from the unknown part", held)
	}
}
