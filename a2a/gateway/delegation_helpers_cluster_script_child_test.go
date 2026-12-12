package gateway

import (
	"fmt"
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
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			tr.g.profiles.put("helpers-cluster", helpersClusterCard(tc.tiers...))
			artifact := delegateBatchArtifact(t, scriptEntry("helpers-cluster", tc.script, "p1", "us-east1", "prod"))
			want := 0
			if tc.wantChild != "" {
				want = 1
			}
			children, end, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, artifact, want)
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
