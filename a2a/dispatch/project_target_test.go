package dispatch

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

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
	optionalProject := testProfile("gce-optional", 2)
	optionalProject.Parameters = []lib.ProfileParameter{{Name: paramProject}}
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
		// A project alone is the project target (#6667, P5): scope
		// project/<id>, and taskcred.Mint writes {project} only for a
		// built-in schedule's own run.
		{"a project alone", projectOnly, map[string]string{paramProject: "p1"}, "project/p1", ""},
		// A cluster-shaped profile given a project alone is refused as
		// before: only a project-shaped profile takes a project target.
		{"a project alone for a cluster-shaped profile", clusterShaped, map[string]string{paramProject: "p1"}, "", "needs all of project, location and cluster"},
		// A card whose project is optional isn't the project-shaped card the
		// gateway resolves: no project target for it.
		{"a project alone for an optional-project profile", optionalProject, map[string]string{paramProject: "p1"}, "", "needs all of project, location and cluster"},
		{"a full cluster for a cluster-shaped profile", clusterShaped, full, "project/p1/location/us-east1/cluster/prod", ""},
		// A pinned profile keeps its cluster target (row 4): the gateway
		// sets the three parameters from its pin whatever its card declares.
		{"a pinned profile that declares project alone", pinned, full, "project/p1/location/us-east1/cluster/prod", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			target, cluster, _, _, bad := taskTarget(submissionEnv(t, tc.prof.Name, "task-1", "cap-ok", tc.params), tc.prof, recheckNS)
			if string(target) != tc.target || (bad == "") != (tc.bad == "") || !strings.Contains(bad, tc.bad) {
				t.Fatalf("target %q, bad %q; want target %q, bad naming %q", target, bad, tc.target, tc.bad)
			}
			if tc.target == "" && cluster != nil {
				t.Fatalf("a refused submission carried cluster %+v", cluster)
			}
			if tc.target == "project/p1" && (cluster == nil || *cluster != (taskcred.Target{Project: "p1"})) {
				t.Fatalf("the project target carried %+v, want {project: p1}", cluster)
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
		target, cluster, _, _, bad := taskTarget(env, prof, recheckNS)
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

// projectRun publishes one task for a project-shaped profile, with trigger
// (JSON, "" for none) and the project alone, and returns the worker's
// confirms, the key's public half and the terminal state.
func projectRun(t *testing.T, tier, trigger string) ([]lib.DispatchMessage, string, lib.TaskState) {
	t.Helper()
	confirms, pub, ts := projectRunKind(t, tier, trigger, lib.SubmitKindTop)
	return confirms, pub, ts.state
}

// projectRunKind is projectRun for a submission of kind, returning the
// terminal whole.
func projectRunKind(t *testing.T, tier, trigger, kind string) ([]lib.DispatchMessage, string, terminalSeen) {
	t.Helper()
	b := newBus(t, "gce-1")
	tiers := []string{"read", "unattended"}
	b.ensure("gce", 2, 0, tiers...)
	w := b.worker("gce", tier, "gce-1", answerAccept, time.Second)
	ti := oneProfile("gce", 2)
	ti.update(func(c *lib.DispatchConfig) {
		p := testProfile("gce", 2, tiers...)
		p.Parameters = []lib.ProfileParameter{{Name: paramProject, Required: true}}
		c.Profiles[0] = p
	})
	ti.pool.Set("gce", tier, "gce-1")
	ti.pool.SetUID("gce", tier, "gce-1", "uid-gce-1")
	kp, pub := signingKey(t)
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, nil)
	params := map[string]string{paramProject: "p1"}
	env := submissionEnv(t, "gce", "task-1", "cap-ok", params)
	if trigger != "" {
		env = triggeredEnv(t, "gce", "task-1", "cap-ok", trigger, params)
	}
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("gce", tier, kind, "task-1"), env); err != nil {
		t.Fatal(err)
	}
	ts := b.waitTerminal("task-1", 10*time.Second)
	return confirmsOf(w), pub, ts
}

// A built-in schedule's own run on a project-shaped profile (#6667, P5) gets
// a credential-proxy token whose target is the project alone, with the
// schedule's trigger and no permit; the bus credential stays bare.
func TestABuiltinScheduleRunIsMintedAProjectCredential(t *testing.T) {
	t.Parallel()
	confirms, pub, state := projectRun(t, "unattended", scheduleTriggerJSON)
	if state != lib.StateCompleted || len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("terminal %q, %d confirms; want one completed run carrying a proxy token", state, len(confirms))
	}
	proxyC := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if proxyC.Target == nil || *proxyC.Target != (taskcred.Target{Project: "p1"}) {
		t.Errorf("proxy token target %+v, want {project: p1}", proxyC.Target)
	}
	if proxyC.Trigger == nil || proxyC.Trigger.Name != "schedule/compliance-audit" || len(proxyC.Permits) != 0 {
		t.Errorf("proxy token trigger %+v, permits %v; want the schedule's trigger and none", proxyC.Trigger, proxyC.Permits)
	}
	checkBusCredentialIsBare(t, confirms[0], pub)
}

// A project task that isn't a built-in schedule's own top task is refused at
// admission, with the dispatcher's own reason, before anything is minted: no
// trigger (a person's turn, or a user schedule's run, which carries a
// scheduled-run claim and no trigger: an authority's trigger is builtin or
// malformed), an event trigger, or a child kind under a built-in schedule's
// trigger.
func TestAProjectTaskThatIsNotABuiltinScheduleRunIsRefusedAtAdmission(t *testing.T) {
	t.Parallel()
	for name, tc := range map[string]struct{ tier, trigger, kind string }{
		"no trigger":                        {"read", "", lib.SubmitKindTop},
		"an event trigger":                  {"unattended", `{"name":"event-watcher/k8s-event","origin":"builtin"}`, lib.SubmitKindTop},
		"a child under a built-in schedule": {"read", scheduleTriggerJSON, lib.SubmitKindChild},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			confirms, _, ts := projectRunKind(t, tc.tier, tc.trigger, tc.kind)
			if len(confirms) != 0 {
				t.Fatalf("%d confirms; want the submission refused before any worker", len(confirms))
			}
			if ts.state != lib.StateRejected || !strings.Contains(ts.text, "built-in schedule's own run alone") {
				t.Fatalf("terminal %q %q; want rejected with the project-target refusal", ts.state, ts.text)
			}
		})
	}
}
