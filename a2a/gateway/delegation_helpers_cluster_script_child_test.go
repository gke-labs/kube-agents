package gateway

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// helpers-cluster's card as the chart renders it: read and unattended, always
// scriptsOnly, its cluster target as required parameters, and an allowlist.
// The chart ships the allowlist empty; a helper's port adds its script.
func helpersClusterCard(tiers ...string) *lib.AgentCard {
	return &lib.AgentCard{Name: "helpers-cluster", Tiers: tiers, ScriptsOnly: true, Parameters: clusterParams,
		Scripts: []string{scriptChildStallScan}}
}

// The helpers scripts the parent cases run: the stall watch, stall-scan's
// one parent (scriptChildParents), and another helper.
const (
	stallWatchScript  = "stall-watch"
	otherHelperScript = "sa-role-watch"
)

// helpersParentCards are the cards a helpers script run's cases need: helpers
// as the chart renders it (scriptsOnly, delegating, read and unattended, no
// required parameters) naming both helpers scripts, and fleet-audit, a
// delegating profile outside helpers.
func helpersParentCards() []*lib.AgentCard {
	return []*lib.AgentCard{
		{Name: "helpers", Tiers: []string{"read", "unattended"}, ScriptsOnly: true, Delegates: true,
			Scripts: []string{stallWatchScript, otherHelperScript}},
		{Name: "fleet-audit", Tiers: []string{"read", "unattended"}, Delegates: true},
	}
}

// A scheduled script run's script child for a script helpers-cluster lists is
// admitted, at read, with the script on its grant and block. unattended on the
// card is what lets a scheduled run's child reach it: the same card at read
// alone, as before, is refused by the unattended-card rule. A script the card
// doesn't list is refused either way.
func TestAScriptRunsScriptChildForAnAllowlistedScriptIsAdmittedToHelpersCluster(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name         string
		tiers        []string
		script       string
		wantChild    string
		wantRefusing string
	}{
		{name: "an allowlisted script is admitted", tiers: []string{"read", "unattended"}, script: scriptChildStallScan,
			wantChild: "helpers-cluster/read/grant=stall-scan/block=stall-scan"},
		{name: "a script the card doesn't list is refused", tiers: []string{"read", "unattended"}, script: scriptChildDriftRecord,
			wantRefusing: fmt.Sprintf(noticeUnknownScript, "helpers-cluster", scriptChildDriftRecord)},
		{name: "without unattended, as before, the child is refused", tiers: []string{"read"}, script: scriptChildStallScan,
			wantRefusing: fmt.Sprintf(noticeUnattendedChild, "helpers-cluster")},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			origin, parent := startScriptRunWith(t, tr, helpersParentCards(), "helpers", stallWatchScript, nil)
			tr.g.profiles.put("helpers-cluster", helpersClusterCard(tc.tiers...))
			artifact := delegateBatchArtifact(t, scriptEntry("helpers-cluster", tc.script, "p1", "us-east1", "prod"))
			want := 0
			if tc.wantChild != "" {
				want = 1
			}
			children, end, _ := delegateOutcome(t, tr, parent, "helpers", origin.TaskID, artifact, want)
			if tc.wantChild != "" {
				if len(children) != 1 || children[0].String() != tc.wantChild {
					t.Fatalf("children %v, want [%s]", children, tc.wantChild)
				}
				return
			}
			if len(children) != 0 || !strings.Contains(end, tc.wantRefusing) {
				t.Fatalf("children %v, end %q; want none, refused naming %q", children, end, tc.wantRefusing)
			}
		})
	}
}

// stall-scan on helpers-cluster runs only for helpers' stall-watch
// (scriptChildParents). Another helpers script, the same script name on
// another profile, and a script run outside helpers are each refused with
// the reservation's notice, and none is minted a child. Removing the table's
// entry or its check in delegateEntryCheck fails every refusal case here.
func TestStallScanIsStartedOnlyByTheStallWatch(t *testing.T) {
	t.Parallel()
	refused := fmt.Sprintf(noticeScriptChildReserved, "helpers-cluster", scriptChildStallScan)
	cases := []struct {
		name, profile, script string
		wantChild             bool
	}{
		{name: "helpers' stall-watch is admitted", profile: "helpers", script: stallWatchScript, wantChild: true},
		{name: "another helpers script is refused", profile: "helpers", script: otherHelperScript},
		{name: "a stall-watch script on another profile is refused", profile: "fleet-audit", script: stallWatchScript},
		{name: "a script run outside helpers is refused", profile: "fleet-audit", script: scriptRunScript},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			origin, parent := startScriptRunWith(t, tr, helpersParentCards(), tc.profile, tc.script, nil)
			tr.g.profiles.put("helpers-cluster", helpersClusterCard("read", "unattended"))
			artifact := delegateBatchArtifact(t, scriptEntry("helpers-cluster", scriptChildStallScan, "p1", "us-east1", "prod"))
			want := 0
			if tc.wantChild {
				want = 1
			}
			children, end, refusals := delegateOutcome(t, tr, parent, tc.profile, origin.TaskID, artifact, want)
			if tc.wantChild {
				if len(children) != 1 || children[0].String() != "helpers-cluster/read/grant=stall-scan/block=stall-scan" {
					t.Fatalf("children %v, end %q; want the stall-scan child", children, end)
				}
				return
			}
			if len(children) != 0 || !strings.Contains(end, refused) || !strings.Contains(refusals, refused) {
				t.Fatalf("children %v, end %q, told %q; want none, refused naming %q", children, end, refusals, refused)
			}
		})
	}
}

// The list a script run is offered agrees: helpers' stall-watch sees
// helpers-cluster with stall-scan, and any other script run, which would be
// refused it, doesn't see helpers-cluster at all (scriptsOnly, it has no other
// script to offer). The list runs the same check (offeredScripts), so
// removing the table's entry or the check fails the left-off cases here.
func TestOnlyTheStallWatchIsOfferedStallScan(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name, profile, script string
		wantOffered           bool
	}{
		{name: "helpers' stall-watch", profile: "helpers", script: stallWatchScript, wantOffered: true},
		{name: "another helpers script", profile: "helpers", script: otherHelperScript},
		{name: "stall-watch on another profile", profile: "fleet-audit", script: stallWatchScript},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
			tr.g.profiles.put("helpers-cluster", helpersClusterCard("read", "unattended"))
			origin, _ := startScriptRunWith(t, tr, helpersParentCards(), tc.profile, tc.script, nil)
			got := targetsOn(t, &origin)
			var hc *lib.DelegateTarget
			for i := range got.Targets {
				if got.Targets[i].Name == "helpers-cluster" {
					hc = &got.Targets[i]
				}
			}
			switch {
			case tc.wantOffered && (hc == nil || !hc.ScriptsOnly || !slices.Equal(hc.Scripts, []string{scriptChildStallScan})):
				t.Fatalf("helpers-cluster is listed as %+v, want scripts only with stall-scan", hc)
			case !tc.wantOffered && hc != nil:
				t.Fatalf("helpers-cluster is listed as %+v, want it left off", *hc)
			}
		})
	}
}
