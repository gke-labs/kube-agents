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

// emptyScopeTest is an install whose scope names one explicit project and a
// folder, whose one member the publisher lists.
const emptyScopeTest = `{"present":true,"projects":["explicit-a"],"folders":["123"]}`

// scopeDoc describes a resolved document for emptyScopeTest: by default
// current, fresh, member-b confirmed ok, and every project in scope listed
// with no cluster. Each field spoils one part of that.
type scopeDoc struct {
	staleHash     bool // the publisher hasn't caught up with an edited scope
	resolvedAgo   time.Duration
	memberOutcome string   // member-b's row outcome, "ok" when empty
	memberCluster []string // a cluster member-b's listing holds
	memberMissing bool     // member-b's listing is absent
	noMap         bool     // the `clusters` map was left out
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
	doc := map[string]any{
		"v": 1, "resolvedAt": resolved, "memberHash": hash, "state": "ok", "excludedProjects": []string{},
		"projects": []any{map[string]any{"id": "member-b", "via": []string{"folders/123"}, "outcome": outcome, "confirmedAt": stamp}},
	}
	if !o.noMap {
		member := [][]string{}
		if o.memberCluster != nil {
			member = append(member, o.memberCluster)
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
			clusters["member-b"] = map[string]any{"at": listed, "clusters": member}
		}
		doc["clusters"] = clusters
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
// case short of certain keeps no-stored-report: a scope with a cluster, a
// listing that is missing, stale, not current or unreadable, a member no
// probe listed. A run's own narrower scope plays no part.
func TestARunWithNoClusterInScopeIsFailedForThat(t *testing.T) {
	t.Parallel()
	// The scope with the management project excluded, and with a cap the
	// three projects in scope reach or stay under.
	mgmtExcluded := `{"present":true,"projects":["explicit-a"],"folders":["123"],"exclude":{"projects":["` + scTestManagement + `"]}}`
	atCap := `{"present":true,"projects":["explicit-a"],"folders":["123"],"maxProjects":3}`
	underCap := `{"present":true,"projects":["explicit-a"],"folders":["123"],"maxProjects":4}`
	cases := map[string]struct {
		scope string
		doc   scopeDoc
		tweak func(*SessionRecord)
		want  string
	}{
		"no cluster in scope":                 {want: scheduledCauseNoClusterInScope},
		"no cluster in scope, a narrower run": {tweak: narrowRunScope, want: scheduledCauseNoClusterInScope},
		"a member holds a cluster":            {doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, want: scheduledCauseNoStoredReport},
		"the scope edited since the listing":  {doc: scopeDoc{staleHash: true}, want: scheduledCauseNoStoredReport},
		"the listing two days old":            {doc: scopeDoc{resolvedAgo: 48 * time.Hour}, want: scheduledCauseNoStoredReport},
		"a member that can't be read":         {doc: scopeDoc{memberOutcome: "denied"}, want: scheduledCauseNoStoredReport},
		"a member no probe has listed":        {doc: scopeDoc{memberMissing: true}, want: scheduledCauseNoStoredReport},
		"no cluster listing":                  {doc: scopeDoc{noMap: true}, want: scheduledCauseNoStoredReport},
		"a member's listing two days old":     {doc: scopeDoc{listingAgo: 48 * time.Hour}, want: scheduledCauseNoStoredReport},
		"an unnamed member carried":           {doc: scopeDoc{carried: []string{"123456789"}}, want: scheduledCauseNoStoredReport},
		"a carried key that doesn't read":     {doc: scopeDoc{carriedBad: true}, want: scheduledCauseNoStoredReport},
		"an explicit project carried":         {doc: scopeDoc{carried: []string{"explicit-a"}}, want: scheduledCauseNoClusterInScope},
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
// listing, so a delegation from it would be refused everywhere else.
func narrowRunScope(rec *SessionRecord) {
	for i := range rec.Tasks {
		rec.Tasks[i].Scope = "projects/other-proj/locations/us-east1/clusters/elsewhere"
	}
}
