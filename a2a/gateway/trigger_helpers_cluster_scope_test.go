package gateway

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// helpers-cluster lists unattended beside read, so a built-in schedule's run
// (or an event's) can go to it directly, not only as a scheduled run's child.
// Such a run names its target as parameters and is held to the install's
// scope as a child naming the same target is: an excluded cluster and a
// project outside the scope are refused, and nothing is published.
func TestATopLevelHelpersClusterRunMeetsTheScopeChecksAChildDoes(t *testing.T) {
	const scope = `{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-east1","clusterName":"dropped"}]}}`
	cases := []struct {
		name              string
		project, cluster  string
		wantRefusedNaming string
	}{
		{name: "an in-scope target is admitted", project: "p1", cluster: "prod"},
		{name: "an excluded cluster is refused", project: "p1", cluster: "dropped", wantRefusedNaming: "dropped"},
		{name: "a target outside the scope's projects is refused", project: "p2", cluster: "prod", wantRefusedNaming: "p2"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// The top-level run.
			tr := startTriggerRig(t, func(c *Config) {
				path := filepath.Join(t.TempDir(), "scope.json")
				if err := os.WriteFile(path, []byte(scope), 0o600); err != nil {
					t.Fatal(err)
				}
				c.ScopeFile = path
			})
			tr.g.profiles.put("helpers-cluster", &lib.AgentCard{Name: "helpers-cluster", Tiers: []string{"read", "unattended"},
				ScriptsOnly: true, Parameters: clusterParams})
			s := goodScheduleSubmit()
			s.Profile, s.Skills = "helpers-cluster", nil
			s.Trigger.Script = "compliance-audit"
			s.Parameters = targetParams(tc.project, "us-east1", tc.cluster)
			reply := tr.submit(t, "schedule", s)

			// The same target as a scheduled run's child of fleet-audit.
			child := runScriptParentCase(t, "", scriptParentCase{scope: scope,
				artifacts: func(t *testing.T) []lib.Artifact {
					return []lib.Artifact{delegateBatchArtifact(t, scriptChildTask(tc.project, "us-east1", tc.cluster))}
				},
				wantChildren: map[bool]int{true: 0, false: 1}[tc.wantRefusedNaming != ""]})

			if tc.wantRefusedNaming == "" {
				if reply.Refused != nil || reply.TaskID == "" {
					t.Fatalf("an in-scope run: reply %+v refused %+v", reply, reply.Refused)
				}
				if len(child.children) != 1 {
					t.Fatalf("the in-scope child: children %v, want 1", child.children)
				}
				return
			}
			if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid || !strings.Contains(reply.Refused.Detail, tc.wantRefusedNaming) {
				t.Fatalf("reply %+v (refused %+v), want refused %s naming %q", reply, reply.Refused, lib.TriggerRefusedInvalid, tc.wantRefusedNaming)
			}
			if got := len(tr.submissions()); got != 0 {
				t.Fatalf("a refused run published %d submission(s)", got)
			}
			if len(child.children) != 0 || !strings.Contains(child.end, tc.wantRefusedNaming) {
				t.Fatalf("the child with the same target: children %v, end %q; want refused naming %q", child.children, child.end, tc.wantRefusedNaming)
			}
		})
	}
}
