package controller

import (
	"encoding/json"
	"flag"
	"os"
	"path/filepath"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var updateProfileWorkerGolden = flag.Bool("update-profile-worker-golden", false, "rewrite testdata/profile-worker-templates.json from the current render")

// profileWorkerGoldenCases are the profiles the golden renders: the test
// profile as is, without model or turns, and with a tools image, mounted as
// an image volume or, where image volumes are off, staged by the operator's
// copier (#9327).
var profileWorkerGoldenCases = []struct {
	Name   string
	Mutate func(*agentv1alpha1.AgentProfile)
	// Staged renders without image volumes, with the stager's image set.
	Staged bool
}{
	{Name: "default"},
	{Name: "no model or turns", Mutate: func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Model, p.Spec.Harness.MaxTurns = "", 0 }},
	{Name: "tools", Mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "kubectl", Image: "registry.example/tools-kubectl:1"}}
	}},
	{Name: "tools staged by the copier", Mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "kubectl", Image: "registry.example/tools-kubectl:1"}}
	}, Staged: true},
}

type profileWorkerGolden struct {
	Name        string
	Pool        any
	JobTemplate any
}

func renderProfileWorkerGolden(t *testing.T) []profileWorkerGolden {
	t.Helper()
	agent := a2aTestAgent()
	t.Cleanup(func() { SetStagerImage("") })
	var out []profileWorkerGolden
	for _, c := range profileWorkerGoldenCases {
		var mutate []func(*agentv1alpha1.AgentProfile)
		if c.Mutate != nil {
			mutate = append(mutate, c.Mutate)
		}
		p := testAgentProfile(agent.Namespace, "auditor", mutate...)
		if c.Staged {
			SetStagerImage(testStagerImage)
		}
		out = append(out, profileWorkerGolden{
			Name:        c.Name,
			Pool:        buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), !c.Staged),
			JobTemplate: buildProfileJobTemplateAt(agent, &p, "read", !c.Staged, ""),
		})
		SetStagerImage("")
	}
	return out
}

// TestAProfileWithoutAHarnessTypeRendersAsBefore: a profile's warm pool and
// Job template for a profile that doesn't set the harness type
// (testdata/profile-worker-templates.json), so a change to that render is
// seen. It was last regenerated when every worker pod gained
// A2A_ROUTE_PROVIDER and A2A_ROUTE_MODEL (empty here: the test agent's status
// states no route), which rolls each warm pool once at upgrade; before that,
// when every worker pod gained A2A_PROFILE_SCRIPTS_ONLY (empty for these
// profiles), and when the default became core-agent, which added core-agent's
// persona render. Regenerate only for an intended change, with
// -update-profile-worker-golden.
func TestAProfileWithoutAHarnessTypeRendersAsBefore(t *testing.T) {
	got, err := json.MarshalIndent(renderProfileWorkerGolden(t), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	got = append(got, '\n')
	path := filepath.Join("testdata", "profile-worker-templates.json")
	if *updateProfileWorkerGolden {
		if err := os.WriteFile(path, got, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Errorf("the profile worker render changed for a profile with no harness type; rerun with -update-profile-worker-golden only if that is intended")
	}
}
