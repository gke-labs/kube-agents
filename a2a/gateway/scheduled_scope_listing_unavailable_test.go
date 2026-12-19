package gateway

import (
	"encoding/json"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// triggerRigScope is the scope startTriggerRig writes.
const triggerRigScope = `{"present":true,"projects":["p1"]}`

// listAClusterFor gives tr a resolved document, current and fresh, that
// lists one cluster in p1, the project triggerRigScope names, so a run's
// scope page counts a cluster: a run that then stores nothing had a target,
// and its cause is no-stored-report, never scope-listing-unavailable.
func listAClusterFor(t *testing.T, tr *triggerRig) {
	t.Helper()
	stamp := time.Now().UTC().Format(time.RFC3339)
	raw, err := json.Marshal(map[string]any{
		"v": 1, "resolvedAt": stamp, "memberHash": memberHash(scopeFrom(t, triggerRigScope)), "state": "ok",
		"excludedProjects": []string{}, "projects": []any{},
		"clusters": map[string]any{"p1": map[string]any{"at": stamp, "clusters": [][]string{{"us-east1", "prod"}}}},
	})
	if err != nil {
		t.Fatal(err)
	}
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: string(raw)},
	})
	tr.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
}

// TestARunWhoseClusterListingWasUnavailableIsFailedForThat (#9652): a
// built-in run that stored no report, on a scope not known to be empty, whose
// scope page (the clusters its delegate tool was given at submit) listed no
// cluster and said it couldn't list them all, is failed with
// scope-listing-unavailable. The shapes: a resolved document that doesn't
// read, one whose clusters map the publisher dropped for size (its page
// Unknown and Truncated), one with no map, an empty map, a map that leaves a
// project in scope unlisted, and a scope that declares no boundary. A scope
// known to hold no cluster is still no-cluster-in-scope, and a page that
// counts any cluster and a profile that doesn't delegate (it is given no
// page) keep no-stored-report. It is the run's own page that decides: a
// listing published or dropped between submit and the run's end changes
// nothing.
func TestARunWhoseClusterListingWasUnavailableIsFailedForThat(t *testing.T) {
	t.Parallel()
	unbounded := `{"present":false}`
	unreadable := func(*scopeDeclaration) string { return "{not json" }
	cases := map[string]struct {
		scope    string
		doc      scopeDoc
		rawDoc   func(*scopeDeclaration) string
		then     *scopeDoc // the document published after submit, before the run ends
		nonDeleg bool
		want     string
	}{
		"a resolved document that doesn't read": {rawDoc: unreadable, want: scheduledCauseScopeListingUnavailable},
		"the map dropped for size":              {doc: scopeDoc{noMap: true, omittedMark: true}, want: scheduledCauseScopeListingUnavailable},
		"no map":                                {doc: scopeDoc{noMap: true}, want: scheduledCauseScopeListingUnavailable},
		"an empty map":                          {doc: scopeDoc{emptyMap: true}, want: scheduledCauseScopeListingUnavailable},
		"a project in scope unlisted":           {doc: scopeDoc{memberMissing: true}, want: scheduledCauseScopeListingUnavailable},
		"no boundary, no cluster listed":        {scope: unbounded, want: scheduledCauseScopeListingUnavailable},

		"no cluster in scope":                           {want: scheduledCauseNoClusterInScope},
		"a member holds a cluster":                      {doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, want: scheduledCauseNoStoredReport},
		"a cluster listed, a project in scope unlisted": {doc: scopeDoc{memberMissing: true, mgmtCluster: []string{"us-east1", "ops"}}, want: scheduledCauseNoStoredReport},
		"no boundary, a cluster listed":                 {scope: unbounded, doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, want: scheduledCauseNoStoredReport},
		"no map at submit, a cluster listed before the end": {
			doc: scopeDoc{noMap: true}, then: &scopeDoc{memberCluster: []string{"us-east1", "prod"}}, want: scheduledCauseScopeListingUnavailable,
		},
		"a cluster at submit, the map dropped before the end": {
			doc: scopeDoc{memberCluster: []string{"us-east1", "prod"}}, then: &scopeDoc{noMap: true}, want: scheduledCauseNoStoredReport,
		},
		"no map, a profile that doesn't delegate": {doc: scopeDoc{noMap: true}, nonDeleg: true, want: scheduledCauseNoStoredReport},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			scope := tc.scope
			if scope == "" {
				scope = emptyScopeTest
			}
			doc := tc.rawDoc
			if doc == nil {
				doc = func(d *scopeDeclaration) string { return tc.doc.render(t, d, time.Now()) }
			}
			tr := startScopedReportRig(t, scope, doc)
			if tc.nonDeleg {
				tr.g.profiles.put("fleet-audit", &lib.AgentCard{Name: "fleet-audit", Tiers: []string{"read", "unattended"}})
			}
			var between func(*SessionRecord)
			if tc.then != nil {
				between = func(*SessionRecord) { publishScopeDoc(t, tr, scope, *tc.then) }
			}
			s := goodScheduleSubmit()
			taskID := runScheduled(t, tr, s, "There was nothing to audit.", between)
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

// publishScopeDoc replaces tr's resolved document with doc for scope, read
// through a new source so nothing cached from the old one is served.
func publishScopeDoc(t *testing.T, tr *triggerRig, scope string, doc scopeDoc) {
	t.Helper()
	client := fake.NewSimpleClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: scTestConfigMap},
		Data:       map[string]string{resolvedScopeDataKey: doc.render(t, scopeFrom(t, scope), time.Now())},
	})
	tr.g.SetResolvedScope(client, "kubeagents-system", scTestConfigMap)
}
