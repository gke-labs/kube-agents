package gateway

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// emptyScopeTest is an install whose scope names two explicit projects and
// no selector, the only shape whose listing can account for every project.
const emptyScopeTest = `{"present":true,"projects":["explicit-a","explicit-b"]}`

// folderScopeTest names a folder beside an explicit project. Its one member,
// member-b, the publisher lists, but a member it left out or failed to
// resolve leaves no trace in the document, so it never reads as empty.
const folderScopeTest = `{"present":true,"projects":["explicit-a"],"folders":["123"]}`

// scopeDoc describes a resolved document for a scope: by default current,
// fresh, every project in scope listed with no cluster, and under a folder
// its member, member-b, confirmed ok. "The member" is member-b under a folder
// and explicit-b otherwise. Each field spoils one part of that.
type scopeDoc struct {
	staleHash     bool // the publisher hasn't caught up with an edited scope
	resolvedAgo   time.Duration
	memberOutcome string   // member-b's row outcome, "ok" when empty
	memberCluster []string // a cluster the member's listing holds
	memberMissing bool     // the member's listing is absent
	noMap         bool     // the `clusters` map was left out
	omittedMark   bool     // the publisher's clustersOmitted mark, as when it drops the map for size
	emptyMap      bool     // the `clusters` map is there but empty, as when it went over the document's budget
	listingAgo    time.Duration
	carried       []string // IDs in the publisher's `carried` key
	carriedBad    bool     // `carried` isn't a list of rows
	mgmtCluster   []string // a cluster the management project's listing holds
}

func (o scopeDoc) render(t *testing.T, decl *scopeDeclaration, now time.Time) string {
	t.Helper()
	resolved := now.Add(-o.resolvedAgo).UTC().Format(time.RFC3339)
	stamp := now.UTC().Format(time.RFC3339)
	listed := now.Add(-o.listingAgo).UTC().Format(time.RFC3339)
	outcome := o.memberOutcome
	if outcome == "" {
		outcome = "ok"
	}
	hash := memberHash(decl)
	if o.staleHash {
		hash = "stale"
	}
	member, rows := "explicit-b", []any{}
	if len(decl.Folders) > 0 {
		member = "member-b"
		rows = append(rows, map[string]any{"id": member, "via": []string{"folders/123"}, "outcome": outcome, "confirmedAt": stamp})
	}
	doc := map[string]any{
		"v": 1, "resolvedAt": resolved, "memberHash": hash, "state": "ok", "excludedProjects": []string{},
		"projects": rows,
	}
	if !o.noMap {
		memberClusters := [][]string{}
		if o.memberCluster != nil {
			memberClusters = append(memberClusters, o.memberCluster)
		}
		mgmt := [][]string{}
		if o.mgmtCluster != nil {
			mgmt = append(mgmt, o.mgmtCluster)
		}
		clusters := map[string]any{
			"explicit-a":     map[string]any{"at": stamp, "clusters": [][]string{}},
			scTestManagement: map[string]any{"at": stamp, "clusters": mgmt},
		}
		if !o.memberMissing {
			clusters[member] = map[string]any{"at": listed, "clusters": memberClusters}
		}
		doc["clusters"] = clusters
		if o.emptyMap {
			doc["clusters"] = map[string]any{}
		}
	}
	if o.omittedMark {
		doc["clustersOmitted"] = 2
	}
	if o.carried != nil {
		carried := []any{}
		for _, id := range o.carried {
			carried = append(carried, map[string]any{"id": id, "via": []string{"folders/123"}, "outcome": "ok"})
		}
		doc["carried"] = carried
	}
	if o.carriedBad {
		doc["carried"] = 5
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// startScopedReportRig is the trigger rig under scope, reading doc as the
// resolved scope, with a built-in schedule that stores its report and a
// store that holds none.
func startScopedReportRig(t *testing.T, scope string, doc func(*scopeDeclaration) string) *triggerRig {
	t.Helper()
	path := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(path, []byte(scope), 0o600); err != nil {
		t.Fatal(err)
	}
	tr := startTriggerRig(t, func(c *Config) {
		c.ScopeFile = path
		c.ManagementProject = scTestManagement
		c.DelegationWidthMax = scTestWidth
	})
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: doc(scopeFrom(t, scope))},
	})
	tr.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
	tr.g.schedules = settledSource(storedReportSchedule())
	tr.g.reportStore = &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing }}
	return tr
}

// TestARunWithNoClusterInScopeIsFailedForThat (#9372): a built-in run that
// stored no report on an install whose scope definitely holds no cluster is
// failed with the no-cluster-in-scope cause, decided from the scope. Every
// case short of certain keeps another cause: a scope with a cluster, a
// listing that is stale, not current or unreadable, and any scope naming a
// folder, organization, Shared VPC host or Metrics Scope, whose members the
// publisher may have left out or failed to resolve without a trace, keep
// no-stored-report; a listing that is missing or leaves a project in scope
// unlisted reads scope-listing-unavailable (#9652, its own test). A run's own
// narrower scope plays no part.
func TestARunWithNoClusterInScopeIsFailedForThat(t *testing.T) {
	t.Parallel()
	// The scope with the management project excluded, and with a cap the
	// three projects in scope reach or stay under.
	mgmtExcluded := `{"present":true,"projects":["explicit-a","explicit-b"],"exclude":{"projects":["` + scTestManagement + `"]}}`
	atCap := `{"present":true,"projects":["explicit-a","explicit-b"],"maxProjects":3}`
	underCap := `{"present":true,"projects":["explicit-a","explicit-b"],"maxProjects":4}`
	cases := map[string]struct {
		scope string
		doc   scopeDoc
		tweak func(*SessionRecord)
		want  string
	}{
		"no cluster in scope":                 {want: scheduledCauseNoClusterInScope},
		"no cluster in scope, a narrower run": {tweak: narrowRunScope, want: scheduledCauseNoClusterInScope},
		"a member holds a cluster":            {doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, want: scheduledCauseNoStoredReport},
		// The run's page, narrowed to one cluster outside the listing, lists
		// nothing; the scope still holds a cluster.
		"a member holds a cluster, a narrower run": {doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, tweak: narrowRunScope, want: scheduledCauseNoStoredReport},
		"the scope edited since the listing":       {doc: scopeDoc{staleHash: true}, want: scheduledCauseNoStoredReport},
		"the listing two days old":                 {doc: scopeDoc{resolvedAgo: 48 * time.Hour}, want: scheduledCauseNoStoredReport},
		"a folder's member that can't be read":     {scope: folderScopeTest, doc: scopeDoc{memberOutcome: "denied"}, want: scheduledCauseNoStoredReport},
		// Every project listed and empty, but a selector's members may be
		// missing without a trace: a folder left out whole for the cap, or a
		// source denied beside one that answered.
		"a folder, every member listed empty": {scope: folderScopeTest, want: scheduledCauseNoStoredReport},
		"an organization":                     {scope: `{"present":true,"projects":["explicit-a","explicit-b"],"organizations":["456"]}`, want: scheduledCauseNoStoredReport},
		"a Shared VPC host":                   {scope: `{"present":true,"projects":["explicit-a","explicit-b"],"sharedVpcHosts":["host-p"]}`, want: scheduledCauseNoStoredReport},
		"a Metrics Scope":                     {scope: `{"present":true,"projects":["explicit-a","explicit-b"],"metricsScopes":["scoping-p"]}`, want: scheduledCauseNoStoredReport},
		"a member no probe has listed":        {doc: scopeDoc{memberMissing: true}, want: scheduledCauseScopeListingUnavailable},
		"no cluster listing":                  {doc: scopeDoc{noMap: true}, want: scheduledCauseScopeListingUnavailable},
		// The publisher, over its document budget, drops the listing and still
		// writes ok (#9649); whether the map goes or is left empty, no project
		// in scope is listed. Not knowing the listing is its own cause (#9652).
		"an empty cluster listing":        {doc: scopeDoc{emptyMap: true}, want: scheduledCauseScopeListingUnavailable},
		"a member's listing two days old": {doc: scopeDoc{listingAgo: 48 * time.Hour}, want: scheduledCauseNoStoredReport},
		"an unnamed member carried":       {doc: scopeDoc{carried: []string{"123456789"}}, want: scheduledCauseNoStoredReport},
		"a carried key that doesn't read": {doc: scopeDoc{carriedBad: true}, want: scheduledCauseNoStoredReport},
		"an explicit project carried":     {doc: scopeDoc{carried: []string{"explicit-a"}}, want: scheduledCauseNoClusterInScope},
		"the management project, excluded, holds a cluster": {
			scope: mgmtExcluded, doc: scopeDoc{mgmtCluster: []string{"us-east1", "ops"}}, want: scheduledCauseNoStoredReport,
		},
		"the management project, excluded, holds none": {scope: mgmtExcluded, want: scheduledCauseNoClusterInScope},
		"the projects in scope reach the cap":          {scope: atCap, want: scheduledCauseNoStoredReport},
		"the projects in scope under the cap":          {scope: underCap, want: scheduledCauseNoClusterInScope},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			scope := tc.scope
			if scope == "" {
				scope = emptyScopeTest
			}
			tr := startScopedReportRig(t, scope, func(d *scopeDeclaration) string { return tc.doc.render(t, d, time.Now()) })
			s := goodScheduleSubmit()
			taskID := runScheduled(t, tr, s, "There was nothing to audit.", tc.tweak)
			rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the record", func(*ScheduledReport) bool { return true })
			if rep.Cause != tc.want || rep.State != lib.StateCompleted {
				t.Fatalf("record = %+v, want cause %s", rep, tc.want)
			}
			var got lib.TriggerStatusReply
			waitFor(t, "the delivery in the status", func() bool {
				got = tr.status(t, s, taskID)
				return got.Delivery != ""
			})
			if !got.Terminal || got.State != lib.StateFailed || got.Reason != tc.want {
				t.Fatalf("status = %+v, want terminal, failed, reason %s", got, tc.want)
			}
		})
	}
}

// narrowRunScope records the run's scope as one cluster outside the scope's
// listing, in the gateway's own scope form (scopeCluster), so a delegation
// from it would be refused everywhere else.
func narrowRunScope(rec *SessionRecord) {
	for i := range rec.Tasks {
		rec.Tasks[i].Scope = "project/other-proj/location/us-east1/cluster/elsewhere"
	}
}
