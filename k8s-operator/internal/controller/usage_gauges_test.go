package controller

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func gaugeTestAgent() *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	agent.Status.Phase = "Ready"
	agent.Status.Usage = agentv1alpha1.AgentUsageStatus{
		ToolExecutionsTotal:               5,
		ChatMessagesInboundTotal:          2,
		NegativeFeedbackTotal:             1,
		PositiveFeedbackTotal:             6,
		AutonomousNegativeFeedbackTotal:   4,
		AutonomousPositiveFeedbackTotal:   3,
		StockoutReportsPostedTotal:        11,
		StockoutReportsStoredNoHomeTotal:  12,
		ClustersRegistered:                ptr.To(int64(3)),
		ClustersMonitored:                 ptr.To(int64(1)),
		FleetNodes:                        ptr.To(int64(120)),
		FleetNodePools:                    ptr.To(int64(12)),
		FleetControllers:                  ptr.To(int64(80)),
		FleetPods:                         ptr.To(int64(900)),
		FleetMaxClusterPods:               ptr.To(int64(450)),
		RepositoriesCount:                 ptr.To(int64(4)),
		PRsScannedForMemoryTotal:          12,
		RemediationsMergedTotal:           ptr.To(int64(4)),
		RemediationsVerifiedDeployedTotal: ptr.To(int64(3)),
		RemediationsDeployFailedTotal:     ptr.To(int64(1)),
		RemediationsOpen:                  ptr.To(int64(2)),
		ProposalsAuthored:                 ptr.To(int64(7)),
		RemediationsClosedUnmergedTotal:   ptr.To(int64(1)),
		ProposalHumanTouches:              ptr.To(int64(9)),
		ProposalsMergedUntouched:          ptr.To(int64(0)),
		PeopleSeen7d:                      ptr.To(int64(6)),
		PeopleSeen30d:                     ptr.To(int64(8)),
		ProposalsFromChat:                 ptr.To(int64(7)),
		ProposalsFromConsole:              ptr.To(int64(1)),
		ProposalsFromApi:                  ptr.To(int64(0)),
		ProposalsFromEvent:                ptr.To(int64(5)),
		ProposalsFromDrift:                ptr.To(int64(2)),
		ProposalsFromAudit:                ptr.To(int64(6)),
		ProposalsFromScheduled:            ptr.To(int64(8)),
		ProposalsFromIssue:                ptr.To(int64(9)),
		ProposalsFromOther:                ptr.To(int64(10)),
		StockoutProposalsAuthored:         ptr.To(int64(5)),
		StockoutProposalsOpen:             ptr.To(int64(1)),
		StockoutProposalsMerged:           ptr.To(int64(3)),
		StockoutProposalsClosed:           ptr.To(int64(1)),
		LastActiveTime:                    &metav1.Time{Time: usageClock(10)},
	}
	return agent
}

// The six proposal readings are pointer rows: a reading at zero publishes a
// zero sample and makes the block non-empty, an absent one publishes none,
// and the one pruning record the poller keeps for them holds back all six.
func TestUsageGauges_PointerRowsForTheSixReadings(t *testing.T) {
	readings := []string{"remediationsMergedTotal", "remediationsOpen", "proposalsAuthored", "remediationsClosedUnmergedTotal", "proposalHumanTouches", "proposalsMergedUntouched"}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range readings {
		if f, ok := rows[name]; !ok || !f.pointer {
			t.Errorf("%s: row %+v, want a pointer row", name, f)
		}
	}
	if got := usageExportFieldsOfRecord(usageNewerFieldReadings); !slices.Equal(got, readings) {
		t.Errorf("the readings record covers %v, want %v", got, readings)
	}

	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	agent.Status.Usage.ProposalsMergedUntouched = ptr.To(int64(0))
	if usageBlockEmpty(&agent.Status.Usage) {
		t.Error("a block holding a reading at zero reads as empty")
	}
	g.publishUsage(agent)
	if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", "proposalsMergedUntouched")); got != 0 {
		t.Errorf("proposalsMergedUntouched = %v, want 0", got)
	}
	g.usage.Reset()
	g.publishUsage(agent)
	// One pointer row present: the counters' int rows always publish, the
	// remaining pointer rows publish nothing.
	if want := len(usageExportFields) - usageExportPointerCount() + 1; testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an absent reading has no sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}
}

func usageExportPointerCount() int {
	n := 0
	for _, f := range usageExportFields {
		if f.pointer {
			n++
		}
	}
	return n
}

// The two people readings are pointer rows under one pruning record: a
// reading at zero is a sample, an absent one publishes none.
func TestUsageGauges_PointerRowsForTheTwoPeopleReadings(t *testing.T) {
	got := usageExportFieldsOfRecord(usageNewerFieldPeople)
	if !reflect.DeepEqual(got, []string{usageExportPeopleSeen7d, usageExportPeopleSeen30d}) {
		t.Fatalf("record fields = %v", got)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range got {
		if f, ok := rows[name]; !ok || !f.pointer {
			t.Errorf("%s: row %+v, want a pointer row", name, f)
		}
	}

	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	agent.Status.Usage.PeopleSeen7d = ptr.To(int64(3))
	agent.Status.Usage.PeopleSeen30d = ptr.To(int64(0))
	g.publishUsage(agent)
	if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", "peopleSeen7d")); got != 3 {
		t.Errorf("peopleSeen7d = %v, want 3", got)
	}
	if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", "peopleSeen30d")); got != 0 {
		t.Errorf("peopleSeen30d = %v, want 0", got)
	}
	// Both people rows present, the remaining pointer rows absent.
	if want := len(usageExportFields) - usageExportPointerCount() + 2; testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: a people reading at 0 is a sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}

	g.usage.Reset()
	agent.Status.Usage.PeopleSeen7d = nil
	agent.Status.Usage.PeopleSeen30d = nil
	g.publishUsage(agent)
	if want := len(usageExportFields) - usageExportPointerCount(); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an absent people reading has no sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}
}

// The nine origin readings are pointer rows under one pruning record of
// their own: a reading at zero is a sample, an absent one publishes none.
func TestUsageGauges_PointerRowsForTheNineOriginReadings(t *testing.T) {
	origins := []string{
		"proposalsFromChat", "proposalsFromConsole", "proposalsFromApi", "proposalsFromEvent", "proposalsFromDrift",
		"proposalsFromAudit", "proposalsFromScheduled", "proposalsFromIssue", "proposalsFromOther",
	}
	if got := usageExportFieldsOfRecord(usageNewerFieldOrigins); !slices.Equal(got, origins) {
		t.Fatalf("the origins record covers %v, want %v", got, origins)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range origins {
		if f, ok := rows[name]; !ok || !f.pointer {
			t.Errorf("%s: row %+v, want a pointer row", name, f)
		}
	}

	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	for i, name := range origins {
		*usageReadingStatusField(&agent.Status.Usage, name) = ptr.To(int64(i))
	}
	if usageBlockEmpty(&agent.Status.Usage) {
		t.Error("a block holding the origin readings reads as empty")
	}
	g.publishUsage(agent)
	for i, name := range origins {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", name)); got != float64(i) {
			t.Errorf("%s = %v, want %d", name, got, i)
		}
	}
	// The nine origin rows present, the remaining pointer rows absent.
	if want := len(usageExportFields) - usageExportPointerCount() + len(origins); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an origin reading at 0 is a sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}

	g.usage.Reset()
	for _, name := range origins {
		*usageReadingStatusField(&agent.Status.Usage, name) = nil
	}
	g.publishUsage(agent)
	if want := len(usageExportFields) - usageExportPointerCount(); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an absent origin reading has no sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}
}

// The four stockout proposal readings are pointer rows under one pruning
// record of their own: a reading at zero is a sample, an absent one publishes none.
func TestUsageGauges_PointerRowsForTheFourStockoutProposalReadings(t *testing.T) {
	stockout := []string{
		"stockoutProposalsAuthored", "stockoutProposalsOpen",
		"stockoutProposalsMerged", "stockoutProposalsClosed",
	}
	if got := usageExportFieldsOfRecord(usageNewerFieldStockoutProposals); !slices.Equal(got, stockout) {
		t.Fatalf("the stockout proposals record covers %v, want %v", got, stockout)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range stockout {
		if f, ok := rows[name]; !ok || !f.pointer {
			t.Errorf("%s: row %+v, want a pointer row", name, f)
		}
	}

	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	for i, name := range stockout {
		*usageReadingStatusField(&agent.Status.Usage, name) = ptr.To(int64(i))
	}
	if usageBlockEmpty(&agent.Status.Usage) {
		t.Error("a block holding the stockout proposal readings reads as empty")
	}
	g.publishUsage(agent)
	for i, name := range stockout {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", name)); got != float64(i) {
			t.Errorf("%s = %v, want %d", name, got, i)
		}
	}
	// The four stockout proposal rows present, the remaining pointer rows absent.
	if want := len(usageExportFields) - usageExportPointerCount() + len(stockout); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: a stockout proposal reading at 0 is a sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}

	g.usage.Reset()
	for _, name := range stockout {
		*usageReadingStatusField(&agent.Status.Usage, name) = nil
	}
	g.publishUsage(agent)
	if want := len(usageExportFields) - usageExportPointerCount(); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an absent stockout proposal reading has no sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}
}

// The two post-merge outcome readings are pointer rows under one pruning record
// of their own: a reading at zero is a sample, an absent one publishes none.
func TestUsageGauges_PointerRowsForTheTwoPostMergeOutcomeReadings(t *testing.T) {
	outcomes := []string{
		"remediationsVerifiedDeployedTotal", "remediationsDeployFailedTotal",
	}
	if got := usageExportFieldsOfRecord(usageNewerFieldPostMergeOutcomes); !slices.Equal(got, outcomes) {
		t.Fatalf("the post-merge outcomes record covers %v, want %v", got, outcomes)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range outcomes {
		if f, ok := rows[name]; !ok || !f.pointer {
			t.Errorf("%s: row %+v, want a pointer row", name, f)
		}
	}

	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	for i, name := range outcomes {
		*usageReadingStatusField(&agent.Status.Usage, name) = ptr.To(int64(i))
	}
	if usageBlockEmpty(&agent.Status.Usage) {
		t.Error("a block holding the post-merge outcome readings reads as empty")
	}
	g.publishUsage(agent)
	for i, name := range outcomes {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", name)); got != float64(i) {
			t.Errorf("%s = %v, want %d", name, got, i)
		}
	}
	// The two post-merge outcome rows present, the remaining pointer rows absent.
	if want := len(usageExportFields) - usageExportPointerCount() + len(outcomes); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: a post-merge outcome reading at 0 is a sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}

	g.usage.Reset()
	for _, name := range outcomes {
		*usageReadingStatusField(&agent.Status.Usage, name) = nil
	}
	g.publishUsage(agent)
	if want := len(usageExportFields) - usageExportPointerCount(); testutil.CollectAndCount(g.usage, usageGaugeName) != want {
		t.Errorf("%d usage samples, want %d: an absent post-merge outcome reading has no sample", testutil.CollectAndCount(g.usage, usageGaugeName), want)
	}
}

// The three inference totals share one pruning record, and each is a counter
// row published as the status holds it, zero included.
func TestUsageGauges_CounterRowsForTheThreeInferenceTotals(t *testing.T) {
	got := usageExportFieldsOfRecord(usageNewerFieldInference)
	if !reflect.DeepEqual(got, []string{"inputTokensTotal", "outputTokensTotal", "spendMicrosUSDTotal"}) {
		t.Fatalf("record fields = %v", got)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range got {
		if f, ok := rows[name]; !ok || f.pointer {
			t.Errorf("%s: row %+v, want a counter row", name, f)
		}
	}
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	agent.Status.Usage.InputTokensTotal = 1200100
	agent.Status.Usage.SpendMicrosUSDTotal = 3030457
	g.publishUsage(agent)
	for field, want := range map[string]float64{"inputTokensTotal": 1200100, "outputTokensTotal": 0, "spendMicrosUSDTotal": 3030457} {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", field)); got != want {
			t.Errorf("%s = %v, want %v", field, got, want)
		}
	}
}

// The two stockout report totals share one pruning record, and each is a
// counter row published as the status holds it, zero included.
func TestUsageGauges_CounterRowsForTheTwoStockoutReportTotals(t *testing.T) {
	got := usageExportFieldsOfRecord(usageNewerFieldStockoutReports)
	if !reflect.DeepEqual(got, []string{"stockoutReportsPostedTotal", "stockoutReportsStoredNoHomeTotal"}) {
		t.Fatalf("record fields = %v", got)
	}
	rows := map[string]usageExportField{}
	for _, f := range usageExportFields {
		rows[f.name] = f
	}
	for _, name := range got {
		if f, ok := rows[name]; !ok || f.pointer {
			t.Errorf("%s: row %+v, want a counter row", name, f)
		}
	}
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := &agentv1alpha1.PlatformAgent{}
	agent.Name = "pa"
	agent.Namespace = "ns"
	agent.Status.Usage.StockoutReportsPostedTotal = 7
	agent.Status.Usage.StockoutReportsStoredNoHomeTotal = 0
	g.publishUsage(agent)
	for field, want := range map[string]float64{"stockoutReportsPostedTotal": 7, "stockoutReportsStoredNoHomeTotal": 0} {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", field)); got != want {
			t.Errorf("%s = %v, want %v", field, got, want)
		}
	}
}

// Every counter and gauge of status.usage lands as one sample of the usage
// family, labelled by the field's JSON name; the times land as unix seconds in
// the time family; an absent pointer or time has no sample.
func TestUsageGauges_PublishEveryFieldOfTheStatus(t *testing.T) {
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := gaugeTestAgent()
	g.publishUsage(agent)
	for field, want := range map[string]float64{"toolExecutionsTotal": 5, "chatMessagesInboundTotal": 2, "negativeFeedbackTotal": 1, "positiveFeedbackTotal": 6, "autonomousNegativeFeedbackTotal": 4, "autonomousPositiveFeedbackTotal": 3, "eventsIngestedTotal": 0, "clustersRegistered": 3, "clustersMonitored": 1, "repositoriesCount": 4, "prsScannedForMemoryTotal": 12} {
		if got := testutil.ToFloat64(g.usage.WithLabelValues("ns", "pa", field)); got != want {
			t.Errorf("%s = %v, want %v", field, got, want)
		}
	}
	if got := testutil.ToFloat64(g.times.WithLabelValues("ns", "pa", "lastActiveTime")); got != float64(usageClock(10).Unix()) {
		t.Errorf("lastActiveTime = %v, want %v", got, usageClock(10).Unix())
	}
	if n := testutil.CollectAndCount(g.times, usageTimeGaugeName); n != 1 {
		t.Errorf("%d time samples, want 1: the absent human time has none", n)
	}
	if n := testutil.CollectAndCount(g.usage, usageGaugeName); n != len(usageExportFields) {
		t.Errorf("%d usage samples, want one per field (%d)", n, len(usageExportFields))
	}
}

func TestUsageGauges_AnAbsentGaugeOrTimeLosesItsSample(t *testing.T) {
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := gaugeTestAgent()
	g.publishUsage(agent)
	agent.Status.Usage.ClustersRegistered = nil
	agent.Status.Usage.ClustersMonitored = nil
	agent.Status.Usage.LastActiveTime = nil
	g.publishUsage(agent)
	if n := testutil.CollectAndCount(g.usage, usageGaugeName); n != len(usageExportFields)-2 {
		t.Errorf("%d usage samples after the gauges went absent, want %d", n, len(usageExportFields)-2)
	}
	if n := testutil.CollectAndCount(g.times, usageTimeGaugeName); n != 0 {
		t.Errorf("%d time samples after the time went absent, want 0", n)
	}
}

func TestUsageGauges_PhaseIsOneHotOverTheVocabulary(t *testing.T) {
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := gaugeTestAgent()
	g.publishPhase(agent)
	for _, phase := range usagePhases {
		want := 0.0
		if phase == "Ready" {
			want = 1
		}
		if got := testutil.ToFloat64(g.phase.WithLabelValues("ns", "pa", phase)); got != want {
			t.Errorf("phase %s = %v, want %v", phase, got, want)
		}
	}
	agent.Status.Phase = "Degraded"
	g.publishPhase(agent)
	if testutil.ToFloat64(g.phase.WithLabelValues("ns", "pa", "Ready")) != 0 || testutil.ToFloat64(g.phase.WithLabelValues("ns", "pa", "Degraded")) != 1 {
		t.Error("the phase did not move from Ready to Degraded")
	}
	agent.Status.Phase = "Elsewhere"
	g.publishPhase(agent)
	if n := testutil.CollectAndCount(g.phase, usagePhaseGaugeName); n != len(usagePhases) {
		t.Errorf("%d phase samples after an unknown phase, want %d: the vocabulary is closed", n, len(usagePhases))
	}
	if testutil.ToFloat64(g.phase.WithLabelValues("ns", "pa", "Degraded")) != 0 {
		t.Error("an unknown phase left Degraded at 1")
	}
}

func TestUsageGauges_ForgetDropsEveryFamilyOfTheAgent(t *testing.T) {
	reg := prometheus.NewRegistry()
	g := newUsageGauges(reg)
	agent := gaugeTestAgent()
	other := gaugeTestAgent()
	other.Name = "other"
	g.publishUsage(agent)
	g.publishPhase(agent)
	g.publishUsage(other)
	g.publishPhase(other)
	g.forget("ns", "pa")
	if n := testutil.CollectAndCount(g.usage, usageGaugeName); n != len(usageExportFields) {
		t.Errorf("%d usage samples after forgetting one agent, want the other agent's %d", n, len(usageExportFields))
	}
	// The other agent's lastActiveTime and its createdTime.
	if n := testutil.CollectAndCount(g.times, usageTimeGaugeName); n != 2 {
		t.Errorf("%d time samples after forgetting one agent, want the other agent's 2", n)
	}
	if n := testutil.CollectAndCount(g.phase, usagePhaseGaugeName); n != len(usagePhases) {
		t.Errorf("%d phase samples after forgetting one agent, want %d", n, len(usagePhases))
	}
}

// The exporter's field lists are a second copy of AgentUsageStatus: a counter
// or gauge added to the struct without a row here would be missing from the
// scrape with nothing failing.
func TestUsageGauges_CoverEveryNumericAndTimeFieldOfTheStatus(t *testing.T) {
	named := map[string]bool{}
	for _, f := range usageExportFields {
		named[f.name] = true
	}
	for _, f := range usageExportTimeFields {
		named[f.name] = true
	}
	typ := reflect.TypeOf(agentv1alpha1.AgentUsageStatus{})
	for i := 0; i < typ.NumField(); i++ {
		field := typ.Field(i)
		tag := strings.Split(field.Tag.Get("json"), ",")[0]
		// The non-numeric fields are not gauges: the interfaces are words,
		// sizingTier is a string tier name, sizingCappedByQuota is a boolean,
		// and topTools are rows the summary block prints from the status.
		if tag == "" || tag == "activeInterfaces" || tag == "topTools" || tag == "sizingTier" || tag == "sizingCappedByQuota" {
			continue
		}
		if !named[tag] {
			t.Errorf("status.usage.%s has no gauge row", tag)
		}
		delete(named, tag)
	}
	if len(named) != 0 {
		t.Errorf("gauge rows name fields the status does not have: %v", named)
	}
}

// A reconcile publishes the agent as it read it, before any writer runs, so
// an operator restart serves every agent's samples on its first pass over
// the fleet and a status write by any writer is published on the reconcile
// it re-enqueues. The finalizer path returns before every status writer.
func TestReconcile_PublishesTheAgentItRead(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "gauged", Namespace: "reconcile-publishes"},
		Status: agentv1alpha1.AgentStatus{
			Phase: "Degraded",
			Usage: agentv1alpha1.AgentUsageStatus{ChatTurnsErroredTotal: 4},
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	if got := testutil.ToFloat64(usageMetrics.phase.WithLabelValues(agent.Namespace, agent.Name, "Degraded")); got != 1 {
		t.Errorf("phase Degraded = %v after a reconcile that wrote no status, want 1", got)
	}
	if got := testutil.ToFloat64(usageMetrics.usage.WithLabelValues(agent.Namespace, agent.Name, "chatTurnsErroredTotal")); got != 4 {
		t.Errorf("chatTurnsErroredTotal = %v after a reconcile that wrote no status, want 4", got)
	}

	// Gone: the next reconcile drops every sample of the agent. The first
	// reconcile added the finalizer, which the fake client honours.
	if err := cl.Get(context.Background(), req.NamespacedName, agent); err != nil {
		t.Fatalf("Get: %v", err)
	}
	agent.Finalizers = nil
	if err := cl.Update(context.Background(), agent); err != nil {
		t.Fatalf("Update: %v", err)
	}
	if err := cl.Delete(context.Background(), agent); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile after delete: %v", err)
	}
	if n := samplesOfAgent(t, usageMetrics.phase, agent.Namespace); n != 0 {
		t.Errorf("%d phase samples after the agent was deleted, want 0", n)
	}
	if n := samplesOfAgent(t, usageMetrics.usage, agent.Namespace); n != 0 {
		t.Errorf("%d usage samples after the agent was deleted, want 0", n)
	}
}

// samplesOfAgent counts a family's samples in one namespace; the process-wide
// exporter also carries what other tests in the package published.
func samplesOfAgent(t *testing.T, vec *prometheus.GaugeVec, namespace string) int {
	t.Helper()
	reg := prometheus.NewPedanticRegistry()
	reg.MustRegister(vec)
	families, err := reg.Gather()
	if err != nil {
		t.Fatalf("Gather: %v", err)
	}
	n := 0
	for _, f := range families {
		for _, m := range f.GetMetric() {
			for _, l := range m.GetLabel() {
				if l.GetName() == usageGaugeNamespaceLabel && l.GetValue() == namespace {
					n++
				}
			}
		}
	}
	return n
}

// The phase vocabulary is the writers' own constants. The guard is on the
// assignment forms the package writes a phase through, a Status.Phase field,
// newPhase or phase, in any file, the AgentPlugin writer included since it
// shares degradedPhase: a new phase has to be a constant, and every
// PlatformAgent writer constant is in usagePhases. A literal returned or
// compared elsewhere is outside it.
func TestUsageGauges_PhasesAreConstantsTheVocabularyCarries(t *testing.T) {
	for _, p := range []string{provisioningPhase, readyPhase, pausedPhase, degradedPhase} {
		if !slices.Contains(usagePhases, p) {
			t.Errorf("usagePhases lacks the writer constant %q", p)
		}
	}
	literal := regexp.MustCompile(`(\.Phase|\bnewPhase|\bphase)\s*:?=\s*"[A-Za-z]+"`)
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range files {
		if strings.HasSuffix(f, "_test.go") {
			continue
		}
		src, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range literal.FindAllString(string(src), -1) {
			t.Errorf("%s assigns a phase from a literal (%s); use a phase constant so usagePhases carries it", f, m)
		}
	}
}

// While the served CRD prunes status.usage, the CR as read carries zeros that
// mean unknown, not idle: the usage and time families are dropped for the agent
// and the phase stays. The hold is a pruned record of any age (the fresh test
// is the writers' reprobe gate, not this one) or a usage block that reads
// entirely empty, which is what a pruned status looks like before the first
// write of this process records it, and what a new agent looks like before its
// first poll.
func TestReconcile_HoldsTheUsageFamiliesBackWhileTheServedCRDPrunesThem(t *testing.T) {
	cases := []struct {
		name   string
		record func(r *PlatformAgentReconciler, key types.NamespacedName)
	}{
		{"a fresh pruned record", func(r *PlatformAgentReconciler, key types.NamespacedName) { r.prunedUsageStatus.Store(key, time.Now()) }},
		{"a pruned record older than the reprobe interval", func(r *PlatformAgentReconciler, key types.NamespacedName) {
			r.prunedUsageStatus.Store(key, time.Now().Add(-2*usageStatusReprobeInterval))
		}},
		{"no record yet and an empty usage block", func(*PlatformAgentReconciler, types.NamespacedName) {}},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			scheme := setupScheme()
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "pruned", Namespace: fmt.Sprintf("reconcile-pruned-%d", i)},
				Status:     agentv1alpha1.AgentStatus{Phase: degradedPhase},
			}
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
			// A series from before the skew.
			usageMetrics.usage.WithLabelValues(agent.Namespace, agent.Name, "chatTurnsErroredTotal").Set(4)
			tc.record(r, req.NamespacedName)
			if _, err := r.Reconcile(context.Background(), req); err != nil {
				t.Fatalf("Reconcile: %v", err)
			}
			if n := samplesOfAgent(t, usageMetrics.usage, agent.Namespace); n != 0 {
				t.Errorf("%d usage samples, want 0: a zero here would read as idle", n)
			}
			if got := testutil.ToFloat64(usageMetrics.phase.WithLabelValues(agent.Namespace, agent.Name, degradedPhase)); got != 1 {
				t.Errorf("phase Degraded = %v, want 1: the phase is not pruned", got)
			}
		})
	}
}

// A usage block with any value in it is published, zeros and all: a counter at
// 0 beside one that moved is idle, not unknown.
func TestReconcile_PublishesAUsageBlockThatHoldsAnyValue(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "held", Namespace: "reconcile-held"},
		Status:     agentv1alpha1.AgentStatus{Phase: readyPhase, Usage: agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](0)}},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	// Every int row publishes, and of the pointer rows the one gauge present.
	pointers := 0
	for _, f := range usageExportFields {
		if f.pointer {
			pointers++
		}
	}
	if n := samplesOfAgent(t, usageMetrics.usage, agent.Namespace); n != len(usageExportFields)-pointers+1 {
		t.Errorf("%d usage samples, want %d: a block with a gauge in it is published", n, len(usageExportFields)-pointers+1)
	}
}

// A usage block whose only content is topTools is a poll that landed, not an
// unpolled or pruned status: the first poll baselines a broker that already
// ran commands without moving a counter, while it projects that broker's tool
// table. Its zero counters publish as idle.
func TestReconcile_PublishesAUsageBlockThatHoldsOnlyTopTools(t *testing.T) {
	usage := agentv1alpha1.AgentUsageStatus{TopTools: []agentv1alpha1.ToolUsageSummary{{Tool: "kubectl", Subcommand: "get", Total: 6, Blocked: 6}}}
	if usageBlockEmpty(&usage) {
		t.Fatal("a block holding only topTools reads as empty")
	}
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "tools-only", Namespace: "reconcile-tools-only"},
		Status:     agentv1alpha1.AgentStatus{Phase: readyPhase, Usage: usage},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	if held := r.heldUsageFields(agent); held != nil {
		t.Errorf("held fields %v, want none for a block holding topTools", held)
	}
	// Every int row publishes; the pointer rows are all absent.
	pointers := 0
	for _, f := range usageExportFields {
		if f.pointer {
			pointers++
		}
	}
	if n := samplesOfAgent(t, usageMetrics.usage, agent.Namespace); n != len(usageExportFields)-pointers {
		t.Errorf("%d usage samples, want %d: a block with topTools in it is published", n, len(usageExportFields)-pointers)
	}
}

// A served CRD at an intermediate schema serves the first-schema fields and
// prunes the newer ones, which the poller records per field. The publish reads
// those records and holds back the pruned fields' samples alone, so a block
// that is otherwise live publishes what the server serves and nothing it
// pruned as zero.
func TestReconcile_HoldsBackTheFieldsTheServedCRDPrunesAndPublishesTheRest(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "partial", Namespace: "reconcile-partial"},
		Status: agentv1alpha1.AgentStatus{Phase: readyPhase, Usage: agentv1alpha1.AgentUsageStatus{
			ActiveInterfaces:    []string{"dashboard"},
			ToolExecutionsTotal: 7,
			PeopleSeen7d:        ptr.To(int64(4)),
			PeopleSeen30d:       ptr.To(int64(0)),
		}},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	p := NewUsageCounterPoller(r)
	ctx := context.Background()
	p.noteNewerFieldEcho(ctx, agent, usageCounterChatMessagesInbound, false)
	p.noteNewerFieldEcho(ctx, agent, usageNewerFieldGauges, false)
	p.noteNewerFieldEcho(ctx, agent, usageNewerFieldLastHumanActive, false)
	p.noteNewerFieldEcho(ctx, agent, usageStatusFieldChatSessions, false)
	p.noteNewerFieldEcho(ctx, agent, usageNewerFieldPeople, false)
	// Samples from before the records, as a restart's first pass leaves them.
	usageMetrics.usage.WithLabelValues(agent.Namespace, agent.Name, usageCounterChatMessagesInbound).Set(0)
	usageMetrics.usage.WithLabelValues(agent.Namespace, agent.Name, "clustersMonitored").Set(0)
	usageMetrics.usage.WithLabelValues(agent.Namespace, agent.Name, usageStatusFieldChatSessions).Set(0)
	usageMetrics.times.WithLabelValues(agent.Namespace, agent.Name, usageNewerFieldLastHumanActive).Set(1)
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	reg := prometheus.NewPedanticRegistry()
	reg.MustRegister(usageMetrics.usage, usageMetrics.times)
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]float64{}
	for _, f := range families {
		for _, m := range f.GetMetric() {
			labels := map[string]string{}
			for _, l := range m.GetLabel() {
				labels[l.GetName()] = l.GetValue()
			}
			if labels[usageGaugeNamespaceLabel] == agent.Namespace {
				got[labels[usageGaugeFieldLabel]] = m.GetGauge().GetValue()
			}
		}
	}
	for _, held := range []string{usageCounterChatMessagesInbound, "clustersRegistered", "clustersMonitored", usageNewerFieldLastHumanActive, usageStatusFieldChatSessions, "peopleSeen7d", "peopleSeen30d"} {
		if _, ok := got[held]; ok {
			t.Errorf("%s has a sample while the served CRD prunes it; a zero here reads as idle", held)
		}
	}
	if got[usageCounterToolExecutions] != 7 {
		t.Errorf("toolExecutionsTotal = %v, want 7: a field the server serves is published", got[usageCounterToolExecutions])
	}
	if _, ok := got[usageCounterBrokerFailures]; !ok {
		t.Errorf("brokerFailuresTotal has no sample; a field with no record is published, zero included")
	}
}

// The agent's creation time rides in the time family as createdTime, from the
// CR's own timestamp rather than from status.usage: the stalled-onboarding
// rule needs an install's age even when nobody has spoken to it, and the hold
// on a pruned status.usage does not touch it.
func TestReconcile_PublishesTheAgentsCreationTime(t *testing.T) {
	scheme := setupScheme()
	created := metav1.NewTime(time.Unix(1_700_000_000, 0))
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "aged", Namespace: "reconcile-created", CreationTimestamp: created},
		Status:     agentv1alpha1.AgentStatus{Phase: readyPhase},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	// The whole block is held: an empty status.usage. createdTime is not part of it.
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	if got := testutil.ToFloat64(usageMetrics.times.WithLabelValues(agent.Namespace, agent.Name, usageCreatedTimeField)); got != float64(created.Unix()) {
		t.Errorf("createdTime = %v, want %v, the CR's creation timestamp, held back by nothing", got, created.Unix())
	}
	if n := samplesOfAgent(t, usageMetrics.usage, agent.Namespace); n != 0 {
		t.Errorf("%d usage samples on an empty block, want 0", n)
	}
	if err := cl.Get(context.Background(), req.NamespacedName, agent); err != nil {
		t.Fatal(err)
	}
	agent.Finalizers = nil
	if err := cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if err := cl.Delete(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile after delete: %v", err)
	}
	if n := samplesOfAgent(t, usageMetrics.times, agent.Namespace); n != 0 {
		t.Errorf("%d time samples after the agent was deleted, want 0", n)
	}
}
