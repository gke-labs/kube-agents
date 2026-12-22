package gateway

import (
	"encoding/json"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A project target (#6667, docs/designs/profile-reads-with-no-cluster.md rows
// 3, 4 and 10): a project-shaped profile's target, the project alone,
// resolved for a built-in schedule's own run and refused to every other
// source.

func projectShapedCard(name string) *lib.AgentCard {
	return &lib.AgentCard{Name: name, Tiers: []string{"read", "unattended"},
		Parameters: []lib.ProfileParameter{{Name: paramProject, Required: true}}}
}

func TestResolveAProjectTargetOnlyForABuiltinScheduleRun(t *testing.T) {
	dir := newProfileDirectory()
	dir.put("gce", projectShapedCard("gce"))
	dir.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	pinned := projectShapedCard("prod-agent")
	pinned.ClusterRef = &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
	dir.put("prod-agent", pinned)
	builtin := routeAuthors{BuiltinScheduleRun: true}

	profile, target, err := resolveProfile(dir, "gce", map[string]string{paramProject: "p1"}, builtin)
	if err != nil || profile != "gce" || target == nil || !target.isProject() || target.Project != "p1" {
		t.Fatalf("a built-in run's project target: %q %+v %v", profile, target, err)
	}
	if got := target.scope(); got != capability.Scope("project/p1") {
		t.Errorf("scope = %q, want project/p1", got)
	}
	for name, tc := range map[string]struct {
		params  map[string]string
		authors routeAuthors
		notice  string
	}{
		"any other source": {map[string]string{paramProject: "p1"}, routeAuthors{}, "only a built-in schedule's own run"},
		"no project":       {map[string]string{}, builtin, "needs a target project"},
		"a location":       {map[string]string{paramProject: "p1", paramLocation: "us-east1"}, builtin, "names no location or cluster"},
		"a cluster":        {map[string]string{paramProject: "p1", paramCluster: "prod"}, builtin, "names no location or cluster"},
	} {
		t.Run(name, func(t *testing.T) {
			_, target, err := resolveProfile(dir, "gce", tc.params, tc.authors)
			if err == nil || target != nil || !strings.Contains(err.Error(), tc.notice) {
				t.Fatalf("got %+v, %v; want a refusal naming %q", target, err, tc.notice)
			}
		})
	}
	// A pinned profile keeps its cluster target (row 4), whatever its card
	// declares; a cluster-shaped profile is unchanged.
	if _, target, err := resolveProfile(dir, "prod-agent", map[string]string{}, builtin); err != nil || target == nil || target.isProject() {
		t.Errorf("a pinned project-declaring profile: %+v, %v; want its cluster", target, err)
	}
	if _, _, err := resolveProfile(dir, "cluster", map[string]string{paramProject: "p1"}, builtin); err == nil {
		t.Error("a cluster-shaped profile given a project alone resolved; want the partial-target refusal")
	}
}

// A person's turn goes through profileRouteFor with no BuiltinScheduleRun, so
// a project-shaped profile is refused there before anything is minted.
func TestAPersonsTurnToAProjectShapedProfileIsRefused(t *testing.T) {
	g := &Gateway{profiles: newProfileDirectory(), cfg: &Config{}, log: slog.Default()}
	g.profiles.put("gce", projectShapedCard("gce"))
	route, err := g.profileRouteFor("gce", map[string]string{paramProject: "p1"}, capability.TierRead, lib.SubmitKindTop, routeAuthors{})
	if err == nil || route != nil || !strings.Contains(err.Error(), "only a built-in schedule's own run") {
		t.Fatalf("a person's turn to a project-shaped profile: %+v, %v; want refused for its source", route, err)
	}
}

func TestABuiltinScheduleRunIsTheOnlyProjectSource(t *testing.T) {
	for name, tc := range map[string]struct {
		trigger lib.TriggerClaim
		want    bool
	}{
		"a built-in schedule":  {lib.TriggerClaim{Name: "schedule/gce-audit", Origin: lib.TriggerOriginBuiltin}, true},
		"a user schedule":      {lib.TriggerClaim{Name: "schedule/mine", Origin: lib.TriggerOriginUser}, false},
		"a builtin event":      {lib.TriggerClaim{Name: "event-watcher", Origin: lib.TriggerOriginBuiltin}, false},
		"a builtin event path": {lib.TriggerClaim{Name: "event-watcher/k8s-event", Origin: lib.TriggerOriginBuiltin}, false},
		"no origin":            {lib.TriggerClaim{Name: "schedule/gce-audit"}, false},
	} {
		if got := builtinScheduleRun(tc.trigger); got != tc.want {
			t.Errorf("%s: %v, want %v", name, got, tc.want)
		}
	}
}

// The scope check holds a project target to a cluster target's rules on its
// project, and admits the management project alone where no scope is
// declared (row 4). Its refusals name the project as a project.
func TestAProjectTargetsScopeCheck(t *testing.T) {
	p := func(id string) clusterTarget { return clusterTarget{Project: id} }
	undeclared := &scopeDeclaration{}
	if err := checkTargetScope(undeclared, "mgmt", p("mgmt")); err != nil {
		t.Errorf("the management project with no scope declared: %v", err)
	}
	if err := checkTargetScope(undeclared, "mgmt", p("p1")); err == nil || !strings.Contains(err.Error(), "declares no scope") {
		t.Errorf("another project with no scope declared: %v, want refused", err)
	}
	// A cluster target there is admitted, as before.
	if err := checkTargetScope(undeclared, "mgmt", clusterTarget{Project: "p1", Location: "l", Cluster: "c"}); err != nil {
		t.Errorf("a cluster target with no scope declared: %v", err)
	}
	decl := &scopeDeclaration{Present: true, Projects: []string{"p1", "p2"}}
	decl.Exclude.Projects = []string{"p2"}
	if err := checkTargetScope(decl, "mgmt", p("p1")); err != nil {
		t.Errorf("a declared project: %v", err)
	}
	if err := checkTargetScope(decl, "mgmt", p("p2")); err == nil || !strings.Contains(err.Error(), "project p2 is excluded") {
		t.Errorf("an excluded project: %v, want refused as a project", err)
	}
	if err := checkTargetScope(decl, "mgmt", p("p3")); err == nil || !strings.Contains(err.Error(), "project p3 is outside") {
		t.Errorf("an undeclared project: %v, want refused as a project", err)
	}
	glob := &scopeDeclaration{Present: true, Projects: []string{"pay-prod"}}
	glob.Exclude.Projects = []string{"pay-*"}
	if err := checkTargetScope(glob, "mgmt", p("pay-prod")); err == nil {
		t.Error("a project a glob excludes was admitted")
	}
	// An excluded cluster doesn't exclude its project (row 8).
	clusters := &scopeDeclaration{Present: true, Projects: []string{"p1"}}
	clusters.Exclude.Clusters = append(clusters.Exclude.Clusters, struct {
		ProjectID   string `json:"projectId"`
		Location    string `json:"location"`
		ClusterName string `json:"clusterName"`
	}{"p1", "us-east1", "prod"})
	if err := checkTargetScope(clusters, "mgmt", p("p1")); err != nil {
		t.Errorf("a project with an excluded cluster: %v, want admitted", err)
	}
}

// A pin's tiers cap a project task too: a project task is refused at a tier
// that a pin of any cluster in its project refuses.
func TestAPinInTheProjectCapsAProjectTasksTier(t *testing.T) {
	g := &Gateway{profiles: newProfileDirectory(), cfg: &Config{}}
	g.profiles.put("gce", projectShapedCard("gce"))
	g.profiles.put("prod-agent", &lib.AgentCard{Name: "prod-agent", Tiers: []string{"read"},
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
	target := &clusterTarget{Project: "p1"}
	if err := g.checkPinnedTiers("gce", target, capability.TierUnattended); err == nil || !strings.Contains(err.Error(), "prod-agent") {
		t.Errorf("a project task at a tier a pin in its project refuses: %v, want refused", err)
	}
	if err := g.checkPinnedTiers("gce", target, capability.TierRead); err != nil {
		t.Errorf("a project task at a tier the pin allows: %v", err)
	}
	if err := g.checkPinnedTiers("gce", &clusterTarget{Project: "p2"}, capability.TierUnattended); err != nil {
		t.Errorf("a project with no pin: %v", err)
	}
}

// On the bus: a built-in schedule's run of a project-shaped profile is
// granted project/<id> and names its project alone; an event trigger's run of
// the same profile is refused.
func TestABuiltinScheduleRunOfAProjectShapedProfileIsGrantedItsProject(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerEventKinds = []string{"event-watcher/k8s-event"} })
	tr.g.profiles.put("gce", projectShapedCard("gce"))
	s := goodScheduleSubmit()
	s.Profile = "gce"
	s.Parameters = map[string]string{paramProject: "p1"}
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var env lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &env); err != nil {
		t.Fatal(err)
	}
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		t.Fatalf("authority grant: %+v, %v, %v", ref, present, err)
	}
	if entry := readCapEntry(t, tr.url, ref); entry.Scope != capability.Scope("project/p1") || entry.Profile != "gce" {
		t.Errorf("grant = %+v, want scope project/p1 on gce", entry)
	}
	params, _, err := lib.TaskParametersOf(messageParts(t, &env))
	if err != nil || len(params.Parameters) != 1 || params.Parameters[paramProject] != "p1" {
		t.Errorf("task parameters = %+v, %v; want project p1 alone", params.Parameters, err)
	}

	event := goodEventSubmit("k8s-event", "tok-1")
	event.Profile = "gce"
	event.Parameters = map[string]string{paramProject: "p1"}
	if reply := tr.submit(t, "event-watcher", event); reply.Refused == nil || !strings.Contains(reply.Refused.Detail, "only a built-in schedule's own run") {
		t.Errorf("an event trigger's run of a project-shaped profile: %+v, want refused for its source", reply.Refused)
	}
	time.Sleep(100 * time.Millisecond)
	if n := len(tr.submissions()); n != 1 {
		t.Errorf("%d submissions, want the built-in run's alone", n)
	}
}

// A project task runs no child (row 10): its delegate list and its
// scopeClusters page are empty, and its delegation is refused, whatever its
// card says about delegating, though its project scope path-contains every
// cluster of its project.
func TestAProjectTasksDelegateListAndPageAreEmpty(t *testing.T) {
	g := targetsGateway()
	g.profiles = newProfileDirectory()
	g.cfg.DelegationWidthMax = 10
	g.cfg.DelegationDepthMax = 3
	g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "unattended"}, Parameters: clusterParams})
	g.profiles.put("prod-agent", &lib.AgentCard{Name: "prod-agent", Tiers: []string{"read"},
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
	requester := TaskRequester{Backend: consoleBackend, Subject: "hmac:00"}
	parent := TaskRef{Addressee: "gce", Tier: string(capability.TierUnattended), Scope: "project/p1", Requester: &requester}
	if rule, _ := profileParentRefusal(parent); rule != ruleDelegationProjectParent {
		t.Fatalf("profileParentRefusal = %q, want %q", rule, ruleDelegationProjectParent)
	}
	if got := g.profileDelegateTargets(nil, parent).Targets; len(got) != 0 {
		t.Errorf("a project task's delegate list = %v, want empty", got)
	}
	if got := g.profileScopeClusters(parent, "task-1"); len(got.Clusters) != 0 {
		t.Errorf("a project task's scopeClusters page = %+v, want empty", got.Clusters)
	}
	// A cluster task's parent is unaffected.
	if rule, _ := profileParentRefusal(TaskRef{Scope: "project/p1/location/us-east1/cluster/prod"}); rule != "" {
		t.Errorf("a cluster parent refused: %q", rule)
	}
}

// A pin with an empty field names no cluster, and is refused rather than read
// as a project target that skipped its source check.
func TestAPinWithAnEmptyFieldIsRefused(t *testing.T) {
	dir := newProfileDirectory()
	for name, ref := range map[string]*lib.ClusterRef{
		"no location or cluster": {ProjectID: "p1"},
		"no cluster":             {ProjectID: "p1", Location: "us-east1"},
		"no project":             {Location: "us-east1", Cluster: "prod"},
	} {
		card := projectShapedCard("pinned")
		card.ClusterRef = ref
		dir.put("pinned", card)
		if _, target, err := resolveProfile(dir, "pinned", map[string]string{}, routeAuthors{BuiltinScheduleRun: true}); err == nil || target != nil {
			t.Errorf("%s: resolved %+v, %v; want refused", name, target, err)
		}
	}
}
