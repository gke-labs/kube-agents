package gateway

import (
	"context"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// sessionPageFor is the page a session turn by everyone (the requester first)
// carries under tr's gateway, built from the delegate-targets list the same
// turn gets, as the submission builds it.
func sessionPageFor(tr *triggerRig, everyone ...TaskRequester) lib.ScopeClusters {
	targets := tr.g.delegateTargetsFor("", everyone[0], everyone[1:], false, tr.g.profiles)
	return tr.g.sessionScopeClusters(everyone, targets)
}

var (
	scU1 = TaskRequester{Backend: "discord", Subject: "u1"}
	scU2 = TaskRequester{Backend: "discord", Subject: "u2"}
)

// TestASessionTurnsScopeClustersAreTheScheduledRunsPage: with nothing but the
// install's scope narrowing it, a session turn's page is the page a
// delegating profile task gets (#6789): the same clusters, count, truncation
// and projects named as listed elsewhere (#7877).
func TestASessionTurnsScopeClustersAreTheScheduledRunsPage(t *testing.T) {
	t.Parallel()
	tr := startScopeClustersRig(t, true)
	got := sessionPageFor(tr, scU1)
	want := lib.ScopeClusters{Count: 4, Truncated: true,
		Clusters: []lib.ScopeCluster{
			{Project: "member-a", Location: "europe-west1", Cluster: "a3"},
			{Project: "member-a", Location: "us-central1", Cluster: "a1"},
			{Project: "member-a", Location: "us-central1", Cluster: "a2"},
		},
		UnlistedProjects: []string{"explicit-a", "member-c", scTestManagement}, UnlistedCount: 3,
		OldestListing: got.OldestListing}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("the session turn's scope clusters =\n%+v\nwant\n%+v", got, want)
	}
	// Each cluster on it is one a session's delegation resolves a route for.
	for _, c := range got.Clusters {
		params := map[string]string{paramProject: c.Project, paramLocation: c.Location, paramCluster: c.Cluster}
		if _, err := tr.g.profileRouteWith("cluster", params, "read", lib.SubmitKindChild, true, routeAuthors{}); err != nil {
			t.Errorf("%+v is on the page but its route is refused: %v", c, err)
		}
	}
}

// TestASessionTurnsScopeClustersOfferNothingTheAuthorsAreRefused: the page is
// held to the people the delegation holds (#7877, offer within accept). A
// requester off the cluster profile's list gets no page; so does a turn whose
// session holds an off-list author, even when handed a list that names the
// profile; and so does an A2A door caller, which delegates only under a list
// of its own.
func TestASessionTurnsScopeClustersOfferNothingTheAuthorsAreRefused(t *testing.T) {
	t.Parallel()
	tr := startScopeClustersRig(t, true)
	tr.g.targetAllowed = map[string]map[string]map[string]bool{"cluster": {"discord": {"u2": true}}}

	if got := sessionPageFor(tr, scU2); got.Count != 4 {
		t.Fatalf("u2, on the list: count %d, want 4", got.Count)
	}
	empty := lib.ScopeClusters{Clusters: []lib.ScopeCluster{}}
	if got := sessionPageFor(tr, scU1); !reflect.DeepEqual(got, empty) {
		t.Fatalf("u1, off the list: %+v, want an empty page", got)
	}
	// The list u2 alone would get names the cluster profile; a session that
	// also holds u1's text is refused it, and so is its page.
	u2Targets := tr.g.delegateTargetsFor("", scU2, nil, false, tr.g.profiles)
	if got := tr.g.sessionScopeClusters([]TaskRequester{scU2, scU1}, u2Targets); !reflect.DeepEqual(got, empty) {
		t.Fatalf("u2 with off-list u1 in the session: %+v, want an empty page", got)
	}
	if parts := tr.g.sessionScopeClustersParts([]TaskRequester{scU1}, tr.g.delegateTargetsFor("", scU1, nil, false, tr.g.profiles), "t1"); parts != nil {
		t.Fatalf("u1's turn carries %d scope clusters part(s), want none", len(parts))
	}
	door := TaskRequester{Backend: a2aBackend, Subject: "u2"}
	if got := tr.g.sessionScopeClusters([]TaskRequester{door}, u2Targets); !reflect.DeepEqual(got, empty) {
		t.Fatalf("an A2A door caller: %+v, want an empty page", got)
	}
}

// TestASessionTurnsScopeClustersLeaveOutAClusterItsPinRefuses: a profile
// pinned to one cluster narrows that cluster for a session's delegation (the
// generic profile yields to it, and a pin's tiers cap the cluster), so the
// page leaves that cluster out when the pin's list or tiers refuse the turn,
// and keeps the rest.
func TestASessionTurnsScopeClustersLeaveOutAClusterItsPinRefuses(t *testing.T) {
	t.Parallel()
	pin := &lib.ClusterRef{ProjectID: "member-a", Location: "us-central1", Cluster: "a1"}
	without := []lib.ScopeCluster{
		{Project: "member-a", Location: "europe-west1", Cluster: "a3"},
		{Project: "member-a", Location: "us-central1", Cluster: "a2"},
		{Project: "member-b", Location: "us-east1", Cluster: "keep"},
	}
	for _, tc := range []struct {
		name string
		set  func(tr *triggerRig)
	}{
		{"the pin's list", func(tr *triggerRig) {
			tr.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "unattended"}, Parameters: clusterParams, YieldToPinned: true})
			tr.g.profiles.put("a1-pinned", &lib.AgentCard{Name: "a1-pinned", Tiers: []string{"read"}, Parameters: clusterParams, ClusterRef: pin})
			tr.g.targetAllowed = map[string]map[string]map[string]bool{"a1-pinned": {"discord": {"u2": true}}}
		}},
		{"the pin's tiers", func(tr *triggerRig) {
			tr.g.profiles.put("a1-pinned", &lib.AgentCard{Name: "a1-pinned", Tiers: []string{"write"}, Parameters: clusterParams, ClusterRef: pin})
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tr := startScopeClustersRig(t, true)
			tc.set(tr)
			got := sessionPageFor(tr, scU1)
			if got.Count != len(without) || !reflect.DeepEqual(got.Clusters, without) {
				t.Fatalf("page = %d %+v, want %d %+v (a1 left out)", got.Count, got.Clusters, len(without), without)
			}
		})
	}
}

// TestASessionTurnWithNoTargetTakingProfileCarriesNoPage: a turn whose list
// holds no profile that takes a cluster target has no clusters to offer, and
// its submission is unchanged.
func TestASessionTurnWithNoTargetTakingProfileCarriesNoPage(t *testing.T) {
	t.Parallel()
	tr := startScopeClustersRig(t, true)
	targets := lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: targetPlatform}, {Name: "readonly"}}}
	if got := tr.g.sessionScopeClusters([]TaskRequester{scU1}, targets); got.Count != 0 || len(got.Clusters) != 0 {
		t.Fatalf("page = %+v, want empty", got)
	}
	if parts := tr.g.sessionScopeClustersParts([]TaskRequester{scU1}, targets, "t1"); parts != nil {
		t.Fatalf("%d part(s), want none", len(parts))
	}
}

// TestASessionTurnCarriesItsScopeClusters: the submission to a conversation's
// own session pod carries the page beside its delegate-targets list, and
// its delegate tool names it (worker-adapter, scopeClustersDescription).
func TestASessionTurnCarriesItsScopeClusters(t *testing.T) {
	t.Parallel()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(scTestScope), 0o600); err != nil {
		t.Fatal(err)
	}
	r, spawn := startRigWithSpawnerCap(t, RouteSession, 0, func(c *Config) {
		c.Namespace = "kubeagents-system"
		c.ScopeFile = scope
		c.ManagementProject = scTestManagement
		c.DelegationWidthMax = scTestWidth
	})
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: scTestDocument(t, scopeFrom(t, scTestScope), time.Now(), true)},
	})
	r.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/t-sc", Kind: "group", AuthorID: "1001", MessageID: "sc-1", Text: "why is payments-api restarting somewhere in the fleet?"}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	origin := r.awaitTask(t, spawn.calls()[0].Session)
	got := scopeClustersOn(t, origin)
	if got.Count != 4 || len(got.Clusters) != scTestWidth || !got.Truncated {
		t.Fatalf("the session turn's page = %+v, want 4 clusters, a page of %d, truncated", got, scTestWidth)
	}
	if _, found, err := lib.DelegateTargetsOf(messageParts(t, origin)); err != nil || !found {
		t.Fatalf("delegateTargets part beside it: found=%v err=%v", found, err)
	}
}

// TestASessionTurnCarriesAPageOnlyWhereItMayDelegate: a turn whose people are
// unknown, one below a schedule and one at the depth bound carry no page; any
// other turn does.
func TestASessionTurnCarriesAPageOnlyWhereItMayDelegate(t *testing.T) {
	const depthMax = 3
	for _, tc := range []struct {
		name    string
		ts      taskStart
		unknown bool
		want    bool
	}{
		{"a human turn", taskStart{}, false, true},
		{"a granted wake under the bound", taskStart{Role: taskRoleWake, WakeDelegate: true, Depth: depthMax - 1}, false, true},
		{"people unknown", taskStart{}, true, false},
		{"below a schedule", taskStart{Scheduled: true}, false, false},
		{"at the depth bound", taskStart{Depth: depthMax}, false, false},
	} {
		if got := sessionTurnCarriesScopePage(tc.ts, tc.unknown, depthMax); got != tc.want {
			t.Errorf("%s: carries a page = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// TestAGrantedWakesPageCountsItsChildsSteerAuthors: a wake the gateway let
// delegate again carries the page for its child's steer authors too, as the
// delegation checks them: with the steerer off the cluster profile's list,
// the wake is offered no cluster.
func TestAGrantedWakesPageCountsItsChildsSteerAuthors(t *testing.T) {
	t.Parallel()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(scTestScope), 0o600); err != nil {
		t.Fatal(err)
	}
	r, spawn := startRigWithSpawnerCap(t, RouteSession, 0, func(c *Config) {
		c.Namespace = "kubeagents-system"
		c.ScopeFile = scope
		c.ManagementProject = scTestManagement
		c.DelegationWidthMax = scTestWidth
	})
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: scTestDocument(t, scopeFrom(t, scTestScope), time.Now(), true)},
	})
	r.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
	key := "discord:g1/t-sc-wake"
	r.adapter.inbox <- InboundMessage{Conversation: key, Kind: "group", AuthorID: "1001", MessageID: "scw-1", Text: "hello"}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	r.awaitTask(t, session)
	rec := waitForRecord(t, r, key, "the record", func(rec *SessionRecord) bool { return rec.BusSession == session })
	// cluster admits everyone already in the session and the requester, so
	// only u3, the child's steerer, can take it out.
	listed := map[string]bool{}
	present, _, _ := delegateAuthors(rec, scU1)
	for _, a := range present {
		listed[a.Subject] = true
	}
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	r.g.targetAllowed = map[string]map[string]map[string]bool{"cluster": {"discord": listed}}
	wakeParts := func(steer []TaskRequester) []lib.Part {
		taskID, ok := r.g.startTaskWith(context.Background(), rec, taskStart{Text: "the child came back", Role: taskRoleWake,
			Requester: scU1, WakeDelegate: true, SteerAuthors: steer})
		if !ok {
			t.Fatal("the wake wasn't submitted")
		}
		var wake *lib.Envelope
		waitFor(t, "the wake on the bus", func() bool {
			for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject(session, taskID)) {
				wake = e.env
			}
			return wake != nil
		})
		return messageParts(t, wake)
	}
	if got, found, err := lib.ScopeClustersOf(wakeParts(nil)); err != nil || !found || got.Count != 4 {
		t.Fatalf("a granted wake nobody else steered: page found=%v err=%v %+v, want 4 clusters", found, err, got)
	}
	if _, found, _ := lib.ScopeClustersOf(wakeParts([]TaskRequester{{Backend: "discord", Subject: "u3"}})); found {
		t.Fatal("a granted wake whose child off-list u3 steered carries a page, want none")
	}
}
