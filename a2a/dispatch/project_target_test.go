package dispatch

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// A profile that declares project and neither location nor cluster takes a
// project target (#6667, docs/designs/profile-reads-with-no-cluster.md row
// 3): a submission naming a location or a cluster for it is refused, so the
// verifier is never asked about a cluster for it. Every other profile's
// target shape is the submission's, as before, and so is a pinned
// profile's.
func TestAProjectShapedProfileTakesNoClusterFromTheSubmission(t *testing.T) {
	t.Parallel()
	projectOnly := testProfile("gce", 2)
	projectOnly.Parameters = []lib.ProfileParameter{{Name: paramProject, Required: true}}
	clusterShaped := testProfile("tse", 2)
	clusterShaped.Parameters = []lib.ProfileParameter{{Name: paramProject}, {Name: paramLocation}, {Name: paramCluster}}
	pinned := projectOnly
	pinned.Name, pinned.Pinned = "prod-agent", true
	full := map[string]string{paramProject: "p1", paramLocation: "us-east1", paramCluster: "prod"}
	for _, tc := range []struct {
		name   string
		prof   lib.DispatchProfile
		params map[string]string
		target string // "" when refused
		bad    string
	}{
		{"a full cluster for a project-shaped profile", projectOnly, full, "", "takes a project target"},
		{"a location for a project-shaped profile", projectOnly, map[string]string{paramProject: "p1", paramLocation: "us-east1"}, "", "takes a project target"},
		{"a cluster for a project-shaped profile", projectOnly, map[string]string{paramProject: "p1", paramCluster: "prod"}, "", "takes a project target"},
		// Nothing mints a project target in this release: the submission
		// that names a project alone is refused as before.
		{"a project alone, not yet minted", projectOnly, map[string]string{paramProject: "p1"}, "", "needs all of project, location and cluster"},
		{"a full cluster for a cluster-shaped profile", clusterShaped, full, "project/p1/location/us-east1/cluster/prod", ""},
		// A pinned profile keeps its cluster target (row 4): the gateway
		// sets the three parameters from its pin whatever its card declares.
		{"a pinned profile that declares project alone", pinned, full, "project/p1/location/us-east1/cluster/prod", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			target, cluster, _, bad := taskTarget(submissionEnv(t, tc.prof.Name, "task-1", "cap-ok", tc.params), tc.prof, recheckNS)
			if string(target) != tc.target || (bad == "") != (tc.bad == "") || !strings.Contains(bad, tc.bad) {
				t.Fatalf("target %q, bad %q; want target %q, bad naming %q", target, bad, tc.target, tc.bad)
			}
			if tc.target == "" && cluster != nil {
				t.Fatalf("a refused submission carried cluster %+v", cluster)
			}
		})
	}
}

// An explicit empty project, location or cluster names nothing: the
// parameter reader refuses it before a target is built, so it never reaches
// the verifier as a scope with an empty segment, for a project-shaped profile
// or any other.
func TestAnEmptyTargetFieldIsRefusedBeforeATargetIsBuilt(t *testing.T) {
	t.Parallel()
	prof := testProfile("gce", 2)
	prof.Parameters = []lib.ProfileParameter{{Name: paramProject, Required: true}}
	for _, params := range []string{
		`{"project":"p1","location":"","cluster":""}`,
		`{"project":"p1","location":"us-east1","cluster":""}`,
		`{"project":"","location":"us-east1","cluster":"prod"}`,
		`{"project":""}`,
	} {
		msg := `{"role":"user","messageId":"m-1","parts":[{"kind":"text","text":"x"},` +
			`{"kind":"data","data":{"taskParameters":{"parameters":` + params + `}}}]}`
		env, err := lib.NewMessageEnvelope(lib.Party{Session: "gateway", AgentType: "a2a-gateway"}, "task-1", "ctx-1", "corr-1", json.RawMessage(msg))
		if err != nil {
			t.Fatal(err)
		}
		target, cluster, _, bad := taskTarget(env, prof, recheckNS)
		if target != "" || cluster != nil || !strings.Contains(bad, "not one token") {
			t.Errorf("%s: target %q, cluster %+v, bad %q; want a refusal of the empty value", params, target, cluster, bad)
		}
	}
}

// The permit rule tests for a cluster target (#6667, row 10): a project
// target never carries a permit, whatever changeRequested says, and so
// neither the mint nor the Job rule reads one off it.
func TestAProjectTargetNeverCarriesAPermit(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name   string
		target *taskcred.Target
		change bool
		want   bool
	}{
		{"a cluster with a change", &taskcred.Target{Project: "p1", Location: "us-east1", Cluster: "prod"}, true, true},
		{"a cluster without one", &taskcred.Target{Project: "p1", Location: "us-east1", Cluster: "prod"}, false, false},
		{"a project with a change", &taskcred.Target{Project: "p1"}, true, false},
		{"no target with a change", nil, true, false},
	} {
		if got := carriesPermit(tc.change, tc.target); got != tc.want {
			t.Errorf("%s: carriesPermit = %v, want %v", tc.name, got, tc.want)
		}
	}
}
