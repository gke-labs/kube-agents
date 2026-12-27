// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/url"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// scrapeTestFleetClusters and scrapeTestFleetNamespaces size the fleet-sized
// body: clusters times namespaces times reasons, per family, is the product
// the design says cannot be bounded, and the body is folded within a memory
// bound of one line whatever its size.
const (
	scrapeTestFleetClusters   = 40
	scrapeTestFleetNamespaces = 30
	scrapeTestStartTime       = 1759400000.25
	// scrapeTestStallTimeout is the client timeout the stalled-body case
	// shortens the scrape to, so the test does not wait the real one.
	scrapeTestStallTimeout = 300 * time.Millisecond
	// scrapeTestIdleCloseWait bounds how long the closed-idle case holds the
	// request back waiting for the transport to close the connection on its
	// own; the peer closes on accept, so the wait is a scheduler's, and the
	// bound only keeps a transport that never closes from hanging the test.
	scrapeTestIdleCloseWait = 5 * time.Second
)

var scrapeTestReasons = []string{"BackOff", "Failed", "Unhealthy", "FailedScheduling", "OOMKilling"}

// fleetBody renders a watcher exposition the size of a fleet: every family
// the watcher exports over the label product, with the injected family
// summing to a known value and the observed family far larger.
func fleetBody(t *testing.T) (body string, injected int64) {
	t.Helper()
	var b strings.Builder
	b.WriteString("# HELP k8s_event_watcher_events_seen_total Total k8s events observed by the informer, before filter.\n# TYPE k8s_event_watcher_events_seen_total counter\n")
	for c := 0; c < scrapeTestFleetClusters; c++ {
		for _, reason := range scrapeTestReasons {
			fmt.Fprintf(&b, "k8s_event_watcher_events_seen_total{cluster=\"c%d\",location=\"us-central1\",project=\"p\",reason=%q} %d\n", c, reason, 100000+c)
		}
	}
	for _, family := range []string{"k8s_event_watcher_events_deduped_total", "k8s_event_watcher_events_policy_filtered_total", "k8s_event_watcher_events_injected_total"} {
		fmt.Fprintf(&b, "# TYPE %s counter\n", family)
		for c := 0; c < scrapeTestFleetClusters; c++ {
			for n := 0; n < scrapeTestFleetNamespaces; n++ {
				for _, reason := range scrapeTestReasons {
					value := int64(c + n + 1)
					fmt.Fprintf(&b, "%s{cluster=\"c%d\",location=\"us-central1\",namespace=\"ns%d\",project=\"p\",reason=%q} %d\n", family, c, n, reason, value)
					if family == eventsInjectedSeries {
						injected += value
					}
				}
			}
		}
	}
	fmt.Fprintf(&b, "# TYPE %s gauge\n%s %v\n", processStartTimeSeries, processStartTimeSeries, scrapeTestStartTime)
	return b.String(), injected
}

// sample is the one counter a single-counter scrape yielded.
func (r usageReading) sample() int64 {
	if len(r.Samples) != 1 {
		panic(fmt.Sprintf("sample() on a reading with %d counters", len(r.Samples)))
	}
	for _, v := range r.Samples {
		return v
	}
	return 0
}

func serveBody(t *testing.T, status int, body string) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(srv.Close)
	return strings.TrimPrefix(srv.URL, "http://")
}

// acceptThenClose returns the address of a listener that accepts one
// connection and closes it without writing a byte.
func acceptThenClose(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		conn.Close()
	}()
	return ln.Addr().String()
}

// closeSignallingConn is a net.Conn whose Close also sends on closed, so a
// test can tell when the transport closed the connection itself.
type closeSignallingConn struct {
	net.Conn
	closed chan struct{}
}

func (c *closeSignallingConn) Close() error {
	select {
	case c.closed <- struct{}{}:
	default:
	}
	return c.Conn.Close()
}

func scrapeKind(t *testing.T, err error) string {
	t.Helper()
	var scrape *usageScrapeError
	if !errors.As(err, &scrape) {
		t.Fatalf("error %v is not a usageScrapeError", err)
	}
	return scrape.Kind
}

// A fleet-sized body, of the wanted family and of other families alike, is
// summed correctly: the injected series over every label set and not the
// observed one, with the start time read off the gauge.
func TestPodUsageSource_FoldsAFleetSizedBody(t *testing.T) {
	body, injected := fleetBody(t)
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != injected {
		t.Errorf("sample = %d, want the injected sum %d", reading.sample(), injected)
	}
	if reading.StartTime == nil || *reading.StartTime != scrapeTestStartTime {
		t.Errorf("start time = %v, want %v", reading.StartTime, scrapeTestStartTime)
	}
}

// The broker's series: status values success and error summed over tool and
// subcommand; blocked, busy and abandoned excluded.
func TestPodUsageSource_SumsTheBrokersCountedStatuses(t *testing.T) {
	body := strings.Join([]string{
		"# HELP kubeagents_tool_invocations_total CLI tool executions brokered, by tool, subcommand and outcome.",
		"# TYPE kubeagents_tool_invocations_total counter",
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="success"} 40`,
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="error"} 2`,
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="delete",status="blocked"} 7`,
		`kubeagents_tool_invocations_total{tool="gcloud",subcommand="other",status="busy"} 3`,
		`kubeagents_tool_invocations_total{tool="gcloud",subcommand="other",status="abandoned"} 1`,
		`kubeagents_tool_invocations_total{tool="gcloud",subcommand="other",status="success"} 5`,
		"# TYPE kubeagents_tool_execution_duration_seconds histogram",
		`kubeagents_tool_execution_duration_seconds_bucket{tool="kubectl",le="+Inf"} 42`,
		`kubeagents_tool_execution_duration_seconds_sum{tool="kubectl"} 12.5`,
		`kubeagents_tool_execution_duration_seconds_count{tool="kubectl"} 42`,
		`kubeagents_credential_proxy_requests_total{endpoint="/v1/exec",status_code="200"} 42`,
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterToolExecutions}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != 47 {
		t.Errorf("sample = %d, want 47 (success and error only)", reading.sample())
	}
	if reading.StartTime != nil {
		t.Errorf("a body without the gauge yielded a start time %v", *reading.StartTime)
	}
}

// The watcher's body also carries k8s_event_watcher_cluster_up, one series per
// cluster the watcher built a client for: the count of series is the clusters
// registered and the count at 1 the clusters monitored. A broker body yields
// no cluster reading at all, so the poller can tell "none" from "zero".
func TestPodUsageSource_CountsTheWatchersClusterGauge(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE k8s_event_watcher_events_injected_total counter",
		`k8s_event_watcher_events_injected_total{cluster="a",location="l",namespace="n",project="p",reason="BackOff"} 7`,
		"# HELP k8s_event_watcher_cluster_up 1 once this cluster's informer has completed its initial list.",
		"# TYPE k8s_event_watcher_cluster_up gauge",
		`k8s_event_watcher_cluster_up{cluster="a",location="l",project="p"} 1`,
		`k8s_event_watcher_cluster_up{cluster="b",location="l",project="p"} 0`,
		`k8s_event_watcher_cluster_up{cluster="c",location="l2",project="p"} 1`,
		"# TYPE k8s_event_watcher_cluster_discovery_errors_total counter",
		`k8s_event_watcher_cluster_discovery_errors_total{profile="broken"} 1`,
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != 7 {
		t.Errorf("sample = %d, want 7", reading.sample())
	}
	if reading.Clusters == nil || reading.Clusters.Registered != 3 || reading.Clusters.Monitored != 2 {
		t.Fatalf("clusters = %+v, want 3 registered and 2 monitored", reading.Clusters)
	}
	// The series' labels ride along as the triples, in body order, for the
	// ScopeUndeclared condition.
	wantRefs := []usageClusterRef{{Name: "a", Project: "p", Location: "l"}, {Name: "b", Project: "p", Location: "l"}, {Name: "c", Project: "p", Location: "l2"}}
	if !slices.Equal(reading.Clusters.Refs, wantRefs) {
		t.Fatalf("cluster refs = %+v, want %+v", reading.Clusters.Refs, wantRefs)
	}

	empty := serveBody(t, http.StatusOK, "# TYPE k8s_event_watcher_events_injected_total counter\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), empty, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape of a watcher body without the gauge: %v", err)
	}
	if reading.Clusters == nil || reading.Clusters.Registered != 0 || reading.Clusters.Monitored != 0 {
		t.Fatalf("a watcher body without the gauge = %+v, want a zero reading, not none", reading.Clusters)
	}

	broker := serveBody(t, http.StatusOK, "# TYPE kubeagents_tool_invocations_total counter\nkubeagents_tool_invocations_total{status=\"success\"} 1\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), broker, usageMetricsPath, []string{usageCounterToolExecutions}, nil)
	if err != nil {
		t.Fatalf("Scrape of the broker: %v", err)
	}
	if reading.Clusters != nil {
		t.Errorf("the broker's body yielded a cluster reading: %+v", reading.Clusters)
	}

	bad := serveBody(t, http.StatusOK, "# TYPE k8s_event_watcher_cluster_up gauge\nk8s_event_watcher_cluster_up{cluster=\"a\"} NaN\n")
	if _, err := newPodUsageSource().Scrape(context.Background(), bad, usageMetricsPath, []string{usageCounterEventsIngested}, nil); scrapeKind(t, err) != usageScrapeKindSample {
		t.Errorf("a NaN cluster_up sample: %v, want kind %q", err, usageScrapeKindSample)
	}
}

// A watcher body serving watch_set_ready=0 is still building its watch set, so
// Clusters and DataVolume read as nil (missing reading) while counters and start
// time still parse. At watch_set_ready=1, 0 cluster_up series reads as a
// genuine empty fleet.
func TestPodUsageSource_WatchSetReadyGatesClusterAndDataVolumeReadings(t *testing.T) {
	starting := strings.Join([]string{
		"# TYPE k8s_event_watcher_events_injected_total counter",
		`k8s_event_watcher_events_injected_total{cluster="a",location="l",namespace="n",project="p",reason="BackOff"} 7`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 100",
		"# TYPE k8s_event_watcher_watch_set_ready gauge",
		"k8s_event_watcher_watch_set_ready 0",
		"# TYPE kubeagents_data_volume_bytes gauge",
		`kubeagents_data_volume_bytes{kind="free"} 100`,
		`kubeagents_data_volume_bytes{kind="total"} 1000`,
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, starting)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape starting watcher: %v", err)
	}
	if reading.Clusters != nil {
		t.Errorf("watch_set_ready=0 yielded Clusters = %+v, want nil (no reading)", reading.Clusters)
	}
	if reading.DataVolume != nil {
		t.Errorf("watch_set_ready=0 yielded DataVolume = %+v, want nil (no reading)", reading.DataVolume)
	}
	if reading.sample() != 7 || reading.StartTime == nil || *reading.StartTime != 100 {
		t.Errorf("watch_set_ready=0 lost sample or start time: sample=%d, start=%v", reading.sample(), reading.StartTime)
	}

	emptyReady := strings.Join([]string{
		"# TYPE k8s_event_watcher_events_injected_total counter",
		"# TYPE k8s_event_watcher_watch_set_ready gauge",
		"k8s_event_watcher_watch_set_ready 1",
		"# TYPE kubeagents_data_volume_bytes gauge",
		`kubeagents_data_volume_bytes{kind="free"} 100`,
		`kubeagents_data_volume_bytes{kind="total"} 1000`,
		"",
	}, "\n")
	addr = serveBody(t, http.StatusOK, emptyReady)
	reading, err = newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape ready empty watcher: %v", err)
	}
	if reading.Clusters == nil || reading.Clusters.Registered != 0 || reading.Clusters.Monitored != 0 {
		t.Fatalf("watch_set_ready=1 with 0 clusters = %+v, want known zero fleet", reading.Clusters)
	}
	if reading.DataVolume == nil || reading.DataVolume.Free != 100 || reading.DataVolume.Total != 1000 {
		t.Fatalf("watch_set_ready=1 DataVolume = %+v, want 100/1000", reading.DataVolume)
	}
}

// A watcher body with more cluster_up series than any fleet has is refused
// whole, so a body on the port cannot set the gauges past the ceiling.
func TestPodUsageSource_RefusesAClusterGaugePastTheCeiling(t *testing.T) {
	var b strings.Builder
	b.WriteString("# TYPE k8s_event_watcher_cluster_up gauge\n")
	for i := int64(0); i <= usageClusterGaugeCeiling; i++ {
		fmt.Fprintf(&b, "k8s_event_watcher_cluster_up{cluster=\"c%d\",location=\"l\",project=\"p\"} 1\n", i)
	}
	addr := serveBody(t, http.StatusOK, b.String())
	if _, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil); scrapeKind(t, err) != usageScrapeKindSample {
		t.Errorf("a body past the gauge ceiling: %v, want kind %q", err, usageScrapeKindSample)
	}
	at := strings.TrimSuffix(b.String(), fmt.Sprintf("k8s_event_watcher_cluster_up{cluster=\"c%d\",location=\"l\",project=\"p\"} 1\n", usageClusterGaugeCeiling))
	addr = serveBody(t, http.StatusOK, at)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil || reading.Clusters == nil || reading.Clusters.Registered != usageClusterGaugeCeiling {
		t.Fatalf("a body at the ceiling: %+v, %v; want %d registered", reading.Clusters, err, usageClusterGaugeCeiling)
	}
}

// One broker body yields every counter the broker feeds: the tool invocations
// summed over the counted statuses, the same series summed over the refused
// statuses (blocked, busy and abandoned) into the blocked counter, the two
// sums distinct so that an arm handed the wrong filter cannot pass, the
// proposals opened, which is the version-control counter under verb
// proposal-create and status success alone.
func TestPodUsageSource_CountsTheBrokersProposals(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_tool_invocations_total counter",
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="success"} 4`,
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="error"} 2`,
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="delete",status="blocked"} 3`,
		`kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="busy"} 5`,
		`kubeagents_tool_invocations_total{tool="gcloud",subcommand="container",status="abandoned"} 1`,
		"# TYPE kubeagents_vcs_requests_total counter",
		`kubeagents_vcs_requests_total{verb="proposal-create",status="success",provider="github"} 2`,
		`kubeagents_vcs_requests_total{verb="proposal-create",status="success",provider="gitlab"} 1`,
		`kubeagents_vcs_requests_total{verb="proposal-create",status="error",provider="github"} 2`,
		`kubeagents_vcs_requests_total{verb="proposal-create",status="blocked",provider="github"} 1`,
		`kubeagents_vcs_requests_total{verb="proposal-list",status="success"} 9`,
		`kubeagents_vcs_requests_total{verb="issue-create",status="success"} 5`,
		"# TYPE kubeagents_broker_execution_failures_total counter",
		`kubeagents_broker_execution_failures_total{kind="exec_timeout",tool="kubectl"} 3`,
		`kubeagents_broker_execution_failures_total{kind="vcs_failed",tool="none"} 1`,
		"# TYPE kubeagents_decision_memory_prs_scanned_total counter",
		"kubeagents_decision_memory_prs_scanned_total 42",
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.Samples[usageCounterToolExecutions] != 6 || reading.Samples[usageCounterToolExecutionsBlocked] != 9 || reading.Samples[usageCounterRemediationsProposed] != 3 || reading.Samples[usageCounterBrokerFailures] != 4 || reading.Samples[usageCounterPRsScannedForMemory] != 42 {
		t.Fatalf("samples = %v, want 6 tool executions, 9 refused, 3 proposals, 4 broker failures and 42 scanned PRs", reading.Samples)
	}
	if reading.StartTime == nil || *reading.StartTime != 1759400000.25 {
		t.Errorf("start time = %v", reading.StartTime)
	}
	if reading.Clusters != nil {
		t.Errorf("a broker body yielded a cluster reading: %+v", reading.Clusters)
	}
}

// One broker body with every family of the proposal readings yields the six
// reading fields, each through its own filter and with distinct values so an
// arm handed the wrong filter cannot pass, and marks both readings present.
// The failures counter is in the body and read by nothing.
func TestPodUsageSource_ReadsTheBrokersReadings(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_vcs_requests_total counter",
		`kubeagents_vcs_requests_total{verb="proposal-create",status="success",provider="github"} 2`,
		"# TYPE kubeagents_vcs_proposals gauge",
		`kubeagents_vcs_proposals{state="open"} 2`,
		`kubeagents_vcs_proposals{state="merged"} 5`,
		`kubeagents_vcs_proposals{state="closed"} 7`,
		"# TYPE kubeagents_vcs_proposals_closed_by gauge",
		`kubeagents_vcs_proposals_closed_by{actor="install"} 4`,
		`kubeagents_vcs_proposals_closed_by{actor="human"} 1`,
		`kubeagents_vcs_proposals_closed_by{actor="bot"} 2`,
		"# TYPE kubeagents_vcs_proposal_touches gauge",
		`kubeagents_vcs_proposal_touches{kind="comment",actor="human"} 4`,
		`kubeagents_vcs_proposal_touches{kind="comment",actor="bot"} 9`,
		`kubeagents_vcs_proposal_touches{kind="review_approved",actor="human"} 3`,
		"# TYPE kubeagents_vcs_proposal_touches_per_proposal gauge",
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="0"} 2`,
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="1"} 4`,
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="+Inf"} 5`,
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="closed",le="0"} 6`,
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="closed",le="+Inf"} 7`,
		"# TYPE kubeagents_vcs_proposals_ignored gauge",
		"kubeagents_vcs_proposals_ignored 1",
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="outcomes"} 12.500`,
		`kubeagents_vcs_readings_age_seconds{reading="details"} 340.000`,
		"# TYPE kubeagents_vcs_readings_failures_total counter",
		`kubeagents_vcs_readings_failures_total{reason="forge"} 3`,
		// The chat plugin's ledger age, stale, which the broker's readings
		// do not read.
		"# TYPE kubeagents_proposals_opened_read_age_seconds gauge",
		"kubeagents_proposals_opened_read_age_seconds 99999",
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := map[string]int64{
		"remediationsMergedTotal":         5,
		"remediationsOpen":                2,
		"proposalsAuthored":               14,
		"remediationsClosedUnmergedTotal": 3,
		"proposalHumanTouches":            7,
		"proposalsMergedUntouched":        2,
	}
	if len(reading.Readings) != len(want) {
		t.Fatalf("readings = %v, want %v", reading.Readings, want)
	}
	for field, value := range want {
		if got, ok := reading.Readings[field]; !ok || got != value {
			t.Errorf("%s = %d (present %v), want %d", field, got, ok, value)
		}
	}
	if !reading.ReadingsPresent[usageReadingOutcomes] || !reading.ReadingsPresent[usageReadingDetails] {
		t.Errorf("present = %v, want both readings", reading.ReadingsPresent)
	}
	if reading.Samples[usageCounterRemediationsProposed] != 2 {
		t.Errorf("the proposals counter beside the readings = %d, want 2", reading.Samples[usageCounterRemediationsProposed])
	}
}

// A body whose details reading is stale, its age series served and its values
// omitted, marks the outcomes reading alone present and yields only its three
// fields; a body with the values and no age series marks neither, since the
// broker serves the age from a reading's first taking on; and a body that is
// not the broker's carries no reading slot at all.
func TestPodUsageSource_ADetailsLessBodyMarksOnlyOutcomesPresent(t *testing.T) {
	outcomes := []string{
		"# TYPE kubeagents_vcs_proposals gauge",
		`kubeagents_vcs_proposals{state="open"} 1`,
		`kubeagents_vcs_proposals{state="merged"} 0`,
		`kubeagents_vcs_proposals{state="closed"} 0`,
	}
	ages := []string{
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="outcomes"} 30.000`,
		`kubeagents_vcs_readings_age_seconds{reading="details"} 4000.000`,
	}
	addr := serveBody(t, http.StatusOK, strings.Join(append(append(outcomes, ages...), ""), "\n"))
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if !reading.ReadingsPresent[usageReadingOutcomes] || reading.ReadingsPresent[usageReadingDetails] {
		t.Fatalf("present = %v, want outcomes alone", reading.ReadingsPresent)
	}
	want := map[string]int64{"remediationsMergedTotal": 0, "remediationsOpen": 1, "proposalsAuthored": 1}
	if len(reading.Readings) != len(want) {
		t.Fatalf("readings = %v, want the outcomes fields alone: %v", reading.Readings, want)
	}
	for field, value := range want {
		if got, ok := reading.Readings[field]; !ok || got != value {
			t.Errorf("%s = %d (present %v), want %d; a zero is a reading", field, got, ok, value)
		}
	}

	addr = serveBody(t, http.StatusOK, strings.Join(append(outcomes, ""), "\n"))
	reading, err = newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.ReadingsPresent[usageReadingOutcomes] || len(reading.Readings) != 0 {
		t.Errorf("a body without the age series: present %v, readings %v; want neither", reading.ReadingsPresent, reading.Readings)
	}

	addr = serveBody(t, http.StatusOK, strings.Join(append(append(outcomes, ages...), ""), "\n"))
	reading, err = newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageGatewayCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.Readings != nil || reading.ReadingsPresent != nil {
		t.Errorf("a watcher's scrape carried a reading slot: %v, %v", reading.Readings, reading.ReadingsPresent)
	}
}

// The A2A gateway's body carries the chat counter under its own family name:
// the fold names it as the chat counter's sibling and sums it the same way,
// and a body carrying neither family yields zero, not a failure.
func TestPodUsageSource_ReadsTheA2AGatewaysInboundFamilyAsTheChatCounter(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_a2a_gateway_messages_inbound_total counter",
		`kubeagents_a2a_gateway_messages_inbound_total{platform="discord"} 5`,
		`kubeagents_a2a_gateway_messages_inbound_total{platform="slack"} 2`,
		`kubeagents_a2a_gateway_messages_inbound_total{platform="other"} 0`,
		"# TYPE kubeagents_a2a_gateway_task_terminals_total counter",
		`kubeagents_a2a_gateway_task_terminals_total{state="completed",source="executor"} 9`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400100.5",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageA2AChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 7 {
		t.Fatalf("samples = %v, want 7 inbound messages from the A2A gateway's family alone", reading.Samples)
	}
	if reading.StartTime == nil || *reading.StartTime != 1759400100.5 {
		t.Fatalf("start time = %v, want the gateway's", reading.StartTime)
	}
	empty := serveBody(t, http.StatusOK, "# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 1\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), empty, usageMetricsPath, usageA2AChatCounters, nil)
	if err != nil || reading.Samples[usageCounterChatMessagesInbound] != 0 {
		t.Fatalf("a body with neither family: %v, %v; want 0 and no error", reading.Samples, err)
	}
}

// usagePeopleBody is the A2A gateway's text exposition: the three chat
// counters' families and the start time, with people appended.
func usagePeopleBody(people ...string) string {
	lines := []string{
		"# TYPE kubeagents_a2a_gateway_messages_inbound_total counter",
		`kubeagents_a2a_gateway_messages_inbound_total{platform="slack"} 5`,
		"# TYPE kubeagents_a2a_gateway_sessions_total counter",
		`kubeagents_a2a_gateway_sessions_total{platform="slack"} 2`,
		"# TYPE kubeagents_a2a_gateway_task_terminals_total counter",
		`kubeagents_a2a_gateway_task_terminals_total{state="failed",source="executor"} 1`,
		`kubeagents_a2a_gateway_task_terminals_total{state="completed",source="executor"} 9`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400100.5",
	}
	if len(people) > 0 {
		lines = append(lines, "# TYPE kubeagents_a2a_gateway_people_seen gauge")
		lines = append(lines, people...)
	}
	return strings.Join(append(lines, ""), "\n")
}

// usageCheckA2AChatSamples asserts the chat counters read beside the people
// reading are the body's, as without it.
func usageCheckA2AChatSamples(t *testing.T, reading usageReading) {
	t.Helper()
	want := map[string]int64{usageCounterChatMessagesInbound: 5, usageCounterSessionsChat: 2, usageCounterChatTurnsErrored: 1}
	for counter, value := range want {
		if got := reading.Samples[counter]; got != value {
			t.Errorf("sample %s = %d, want %d", counter, got, value)
		}
	}
	if reading.StartTime == nil || *reading.StartTime != 1759400100.5 {
		t.Errorf("start time = %v, want the gateway's", reading.StartTime)
	}
}

// The A2A gateway's people gauge, by window, lands in the two people fields,
// each window in its own, and marks the people reading present, with no age
// series: the gateway serves both windows together or neither. No broker
// reading is present in its body.
func TestPodUsageSource_ReadsThePeopleReadingFromTheA2AGateway(t *testing.T) {
	addr := serveBody(t, http.StatusOK, usagePeopleBody(
		`kubeagents_a2a_gateway_people_seen{window="7d"} 3`,
		`kubeagents_a2a_gateway_people_seen{window="30d"} 11`,
	))
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := map[string]int64{"peopleSeen7d": 3, "peopleSeen30d": 11}
	if len(reading.Readings) != len(want) {
		t.Fatalf("readings = %v, want %v", reading.Readings, want)
	}
	for field, value := range want {
		if got, ok := reading.Readings[field]; !ok || got != value {
			t.Errorf("%s = %d (present %v), want %d", field, got, ok, value)
		}
	}
	if !reading.ReadingsPresent[usageReadingPeople] {
		t.Errorf("present = %v, want the people reading", reading.ReadingsPresent)
	}
	for _, kind := range []usageReadingKind{usageReadingOutcomes, usageReadingDetails} {
		if _, ok := reading.ReadingsPresent[kind]; ok {
			t.Errorf("present = %v, names the broker reading %s", reading.ReadingsPresent, kind)
		}
	}
	usageCheckA2AChatSamples(t, reading)
}

// A gateway body without the people gauge, one whose people count is off or
// that predates it, is a scrape that read the counters and no people reading.
func TestPodUsageSource_APeopleBodyWithoutASampleIsNotPresent(t *testing.T) {
	addr := serveBody(t, http.StatusOK, usagePeopleBody())
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.ReadingsPresent[usageReadingPeople] || len(reading.Readings) != 0 {
		t.Errorf("present %v, readings %v; want no people reading", reading.ReadingsPresent, reading.Readings)
	}
	usageCheckA2AChatSamples(t, reading)
}

// One window alone is not the people reading: the gateway serves both or
// neither, so half of it is no reading. A window outside 7d and 30d resolves
// neither field, beside the 7d sample or alone.
func TestPodUsageSource_OneWindowAloneIsNotPresent(t *testing.T) {
	for _, tc := range []struct {
		name  string
		lines []string
	}{
		{"the 7d window alone", []string{`kubeagents_a2a_gateway_people_seen{window="7d"} 3`}},
		{"the 7d window beside a 90d one", []string{
			`kubeagents_a2a_gateway_people_seen{window="7d"} 3`,
			`kubeagents_a2a_gateway_people_seen{window="90d"} 11`,
		}},
		{"a 90d window alone", []string{`kubeagents_a2a_gateway_people_seen{window="90d"} 11`}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			addr := serveBody(t, http.StatusOK, usagePeopleBody(tc.lines...))
			reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
			if err != nil {
				t.Fatalf("Scrape: %v", err)
			}
			if reading.ReadingsPresent[usageReadingPeople] || len(reading.Readings) != 0 {
				t.Errorf("present %v, readings %v; want no people reading", reading.ReadingsPresent, reading.Readings)
			}
			for _, field := range []string{usageExportPeopleSeen7d, usageExportPeopleSeen30d} {
				if v, ok := reading.Readings[field]; ok {
					t.Errorf("%s = %d, want it absent", field, v)
				}
			}
			usageCheckA2AChatSamples(t, reading)
		})
	}
}

// The watcher's body feeds two counters: the injected events, and the triage
// sessions it opened whose event was delivered, summed over every cluster; its
// session-create attempts by outcome are not read.
func TestPodUsageSource_SumsTheWatchersTriageSessions(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE k8s_event_watcher_events_injected_total counter",
		`k8s_event_watcher_events_injected_total{cluster="a",location="l",namespace="n",project="p",reason="BackOff"} 7`,
		"# TYPE k8s_event_watcher_triage_sessions_total counter",
		`k8s_event_watcher_triage_sessions_total{cluster="a",location="l",project="p"} 2`,
		`k8s_event_watcher_triage_sessions_total{cluster="b",location="l",project="p"} 1`,
		"# TYPE k8s_event_watcher_session_creates_total counter",
		`k8s_event_watcher_session_creates_total{cluster="b",location="l",outcome="ok",project="p"} 40`,
		"# TYPE k8s_event_watcher_cluster_up gauge",
		`k8s_event_watcher_cluster_up{cluster="a",location="l",project="p"} 1`,
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageGatewayCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.Samples[usageCounterEventsIngested] != 7 || reading.Samples[usageCounterSessionsTriage] != 3 {
		t.Fatalf("samples = %v, want 7 events and 3 triage sessions (not the 40 create attempts)", reading.Samples)
	}
	if reading.Clusters == nil || reading.Clusters.Registered != 1 {
		t.Fatalf("clusters = %+v, want the gauge read from the same body", reading.Clusters)
	}
}

// The chat listener serves the session_store plugin's sessions beside the
// plugin's messages, and the A2A gateway's body carries its own sessions
// family in their place; both fold into the chat half of sessionsTotal,
// summed over the platform label.
func TestPodUsageSource_ReadsTheSessionsFamiliesIntoTheChatSessions(t *testing.T) {
	chat := strings.Join([]string{
		"# TYPE kubeagents_chat_messages_inbound_total counter",
		`kubeagents_chat_messages_inbound_total{platform="googlechat"} 9`,
		"# TYPE kubeagents_chat_sessions_total counter",
		`kubeagents_chat_sessions_total{platform="googlechat"} 2`,
		`kubeagents_chat_sessions_total{platform="slack"} 1`,
		"# TYPE kubeagents_chat_turns_errored_total counter",
		`kubeagents_chat_turns_errored_total{platform="slack"} 2`,
		`kubeagents_chat_turns_errored_total{platform="googlechat"} 1`,
		"# TYPE kubeagents_kanban_tasks_gave_up_total counter",
		"kubeagents_kanban_tasks_gave_up_total 2",
		"# TYPE kubeagents_chat_feedback_negative_total counter",
		`kubeagents_chat_feedback_negative_total{platform="slack"} 2`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	reading, err := newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, chat), usageMetricsPath, usageChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape of the chat listener: %v", err)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 9 || reading.Samples[usageCounterSessionsChat] != 3 || reading.Samples[usageCounterChatTurnsErrored] != 3 || reading.Samples[usageCounterBackgroundTasksGaveUp] != 2 || reading.Samples[usageCounterNegativeFeedback] != 2 {
		t.Fatalf("chat samples = %v, want 9 messages, 3 sessions, 3 turns errored, 2 cards given up and 2 thumbs-downs", reading.Samples)
	}
	// The reaction hook counts no thumbs-up, so the chat listener is not
	// asked for the positive counter.
	if _, asked := reading.Samples[usageCounterPositiveFeedback]; asked {
		t.Fatalf("the chat listener was asked for the thumbs-ups it never serves: %v", reading.Samples)
	}
	// Nor for the post ratings or stockout report counters, which only the A2A gateway counts.
	for _, counter := range []string{usageCounterAutonomousNegativeFeedback, usageCounterAutonomousPositiveFeedback, usageCounterStockoutReportsPosted, usageCounterStockoutReportsStoredNoHome} {
		if _, asked := reading.Samples[counter]; asked {
			t.Fatalf("the chat listener was asked for %s, which it never serves: %v", counter, reading.Samples)
		}
	}
	a2a := strings.Join([]string{
		"# TYPE kubeagents_a2a_gateway_messages_inbound_total counter",
		`kubeagents_a2a_gateway_messages_inbound_total{platform="discord"} 5`,
		"# TYPE kubeagents_a2a_gateway_sessions_total counter",
		`kubeagents_a2a_gateway_sessions_total{platform="discord"} 4`,
		`kubeagents_a2a_gateway_sessions_total{platform="console"} 1`,
		`kubeagents_a2a_gateway_sessions_total{platform="other"} 0`,
		"# TYPE kubeagents_a2a_gateway_task_terminals_total counter",
		`kubeagents_a2a_gateway_task_terminals_total{state="completed",source="executor"} 9`,
		`kubeagents_a2a_gateway_task_terminals_total{state="failed",source="executor"} 2`,
		`kubeagents_a2a_gateway_task_terminals_total{state="failed",source="supervisor"} 1`,
		`kubeagents_a2a_gateway_task_terminals_total{state="rejected",source="gateway"} 1`,
		`kubeagents_a2a_gateway_task_terminals_total{state="canceled",source="gateway"} 4`,
		"# TYPE kubeagents_a2a_gateway_answer_feedback_total counter",
		`kubeagents_a2a_gateway_answer_feedback_total{platform="slack",rating="up"} 6`,
		`kubeagents_a2a_gateway_answer_feedback_total{platform="slack",rating="down"} 2`,
		`kubeagents_a2a_gateway_answer_feedback_total{platform="other",rating="down"} 1`,
		`kubeagents_a2a_gateway_answer_feedback_total{platform="slack",rating="other"} 3`,
		"# TYPE kubeagents_a2a_gateway_post_feedback_total counter",
		`kubeagents_a2a_gateway_post_feedback_total{platform="slack",rating="up",kind="alert"} 4`,
		`kubeagents_a2a_gateway_post_feedback_total{platform="slack",rating="up",kind="report"} 1`,
		`kubeagents_a2a_gateway_post_feedback_total{platform="slack",rating="down",kind="alert"} 7`,
		`kubeagents_a2a_gateway_post_feedback_total{platform="googlechat",rating="down",kind="other"} 2`,
		`kubeagents_a2a_gateway_post_feedback_total{platform="slack",rating="other",kind="alert"} 5`,
		"",
	}, "\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, a2a), usageMetricsPath, usageA2AChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape of the A2A gateway: %v", err)
	}
	// The terminals family is the errored counter's sibling on this pod, read
	// through its own filter: failed and rejected, over every source; not
	// completed, not canceled.
	if reading.Samples[usageCounterChatTurnsErrored] != 4 {
		t.Fatalf("a2a samples = %v, want 4 turns errored (2 + 1 failed, 1 rejected)", reading.Samples)
	}
	if _, asked := reading.Samples[usageCounterBackgroundTasksGaveUp]; asked {
		t.Fatalf("the A2A gateway was asked for the board's counter it never serves: %v", reading.Samples)
	}
	// The answer ratings are the feedback counters' family on this pod: down
	// into the thumbs-downs, up into the thumbs-ups, each over every
	// platform; a rating outside the two counts into neither.
	if reading.Samples[usageCounterNegativeFeedback] != 3 || reading.Samples[usageCounterPositiveFeedback] != 6 {
		t.Fatalf("a2a samples = %v, want 3 thumbs-downs (2 + 1) and 6 thumbs-ups", reading.Samples)
	}
	// The post ratings are their own family: down and up into the autonomous
	// pair, each over every platform and kind, and never into the answer
	// counters above; a rating outside the two counts into neither.
	if reading.Samples[usageCounterAutonomousNegativeFeedback] != 9 || reading.Samples[usageCounterAutonomousPositiveFeedback] != 5 {
		t.Fatalf("a2a samples = %v, want 9 thumbs-downs on posts (7 + 2) and 5 thumbs-ups (4 + 1)", reading.Samples)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 5 || reading.Samples[usageCounterSessionsChat] != 5 {
		t.Fatalf("A2A samples = %v, want 5 messages and 5 sessions", reading.Samples)
	}
	if reading.Clusters != nil {
		t.Errorf("a chat body yielded a cluster reading: %+v", reading.Clusters)
	}
}

// Every (trigger, status) pair of kubeagents_a2a_gateway_event_reports_total
// is given a distinct power-of-two weight so any leaked trigger or status
// changes the sum: stockoutReportsPostedTotal takes only
// trigger="event-watcher/ccc-stockout" with status="posted",
// stockoutReportsStoredNoHomeTotal takes only trigger="event-watcher/ccc-stockout"
// with status in {"local", "stored_no_home"}, and every other trigger or
// status (post_failed, post_unknown, silent, no_delivery, other) counts in
// neither. An older A2A gateway body without the series reads 0 for both.
func TestPodUsageSource_FiltersStockoutReportsByTriggerAndStatus(t *testing.T) {
	triggers := []string{"event-watcher/ccc-stockout", "event-watcher/k8s-event", "drift-detector/gitops-drift", "other"}
	statuses := []string{"posted", "local", "stored_no_home", "post_failed", "post_unknown", "silent", "no_delivery", "other"}
	lines := []string{
		"# TYPE kubeagents_a2a_gateway_event_reports_total counter",
	}
	var wantPosted, wantStored int64
	weight := int64(1)
	for _, trigger := range triggers {
		for _, status := range statuses {
			lines = append(lines, fmt.Sprintf(`kubeagents_a2a_gateway_event_reports_total{trigger=%q,status=%q} %d`, trigger, status, weight))
			if trigger == "event-watcher/ccc-stockout" {
				switch status {
				case "posted":
					wantPosted += weight
				case "local", "stored_no_home":
					wantStored += weight
				}
			}
			weight <<= 1
		}
	}
	lines = append(lines, "# TYPE process_start_time_seconds gauge", "process_start_time_seconds 1759400000.5", "")
	reading, err := newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, strings.Join(lines, "\n")), usageMetricsPath, usageA2AChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape of the A2A gateway: %v", err)
	}
	if reading.Samples[usageCounterStockoutReportsPosted] != wantPosted {
		t.Fatalf("stockoutReportsPostedTotal = %d, want %d (trigger=event-watcher/ccc-stockout, status=posted only)", reading.Samples[usageCounterStockoutReportsPosted], wantPosted)
	}
	if reading.Samples[usageCounterStockoutReportsStoredNoHome] != wantStored {
		t.Fatalf("stockoutReportsStoredNoHomeTotal = %d, want %d (trigger=event-watcher/ccc-stockout, status in local+stored_no_home only)", reading.Samples[usageCounterStockoutReportsStoredNoHome], wantStored)
	}

	// An older A2A gateway that does not export event_reports_total still
	// scrapes cleanly with 0 for both stockout report counters.
	older := strings.Join([]string{
		"# TYPE kubeagents_a2a_gateway_messages_inbound_total counter",
		`kubeagents_a2a_gateway_messages_inbound_total{platform="slack"} 3`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.5",
		"",
	}, "\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, older), usageMetricsPath, usageA2AChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape of older A2A gateway: %v", err)
	}
	if reading.Samples[usageCounterStockoutReportsPosted] != 0 || reading.Samples[usageCounterStockoutReportsStoredNoHome] != 0 {
		t.Fatalf("older gateway stockout samples = %v, want 0 and 0", reading.Samples)
	}
}

// The gateway's chat listener serves one family, summed over its platform
// label, and no cluster gauge: the chat body is the platform-agent container's,
// not the watcher's.
func TestPodUsageSource_SumsTheChatListenerOverPlatforms(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_chat_messages_inbound_total counter",
		`kubeagents_chat_messages_inbound_total{platform="googlechat"} 4`,
		`kubeagents_chat_messages_inbound_total{platform="slack"} 2`,
		`kubeagents_chat_messages_inbound_total{platform="other"} 1`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageChatCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 7 {
		t.Fatalf("samples = %v, want 7 inbound messages", reading.Samples)
	}
	if reading.Clusters != nil {
		t.Errorf("the chat body yielded a cluster reading: %+v", reading.Clusters)
	}
}

// Each scrape that produces no body to count: a connection that failed, a
// 3xx answer (not followed), a line past its bound, a wanted line expfmt
// cannot parse, a sample that is negative or not finite.
func TestPodUsageSource_FailedScrapes(t *testing.T) {
	longLine := eventsInjectedSeries + `{cluster="c",namespace="` + strings.Repeat("n", usageScrapeMaxLineBytes) + `"} 1` + "\n"
	cases := []struct {
		name   string
		status int
		body   string
		kind   string
	}{
		{"a 302 answer, which the client does not follow (TestPodUsageSource_DoesNotFollowRedirects covers the guard)", http.StatusFound, "", usageScrapeKindStatus},
		{"a server error", http.StatusInternalServerError, "", usageScrapeKindStatus},
		{"a line past the bound", http.StatusOK, longLine, usageScrapeKindLine},
		{"a wanted line that does not parse", http.StatusOK, eventsInjectedSeries + `{cluster="c"} not-a-number` + "\n", usageScrapeKindParse},
		{"a bare wanted name with no value", http.StatusOK, eventsInjectedSeries + "\n", usageScrapeKindParse},
		{"a negative sample", http.StatusOK, eventsInjectedSeries + `{cluster="c"} -3` + "\n", usageScrapeKindSample},
		{"a NaN sample", http.StatusOK, eventsInjectedSeries + `{cluster="c"} NaN` + "\n", usageScrapeKindSample},
		{"an infinite sample", http.StatusOK, eventsInjectedSeries + `{cluster="c"} +Inf` + "\n", usageScrapeKindSample},
		{"a negative start time", http.StatusOK, processStartTimeSeries + " -1\n", usageScrapeKindSample},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			addr := serveBody(t, tc.status, tc.body)
			_, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
			if err == nil {
				t.Fatal("Scrape succeeded")
			}
			if got := scrapeKind(t, err); got != tc.kind {
				t.Errorf("kind = %q, want %q (%v)", got, tc.kind, err)
			}
		})
	}
	t.Run("a connection that failed", func(t *testing.T) {
		// Port 1 has no listener, so the connection is refused, and the kind
		// says so without quoting anything a peer sent.
		_, err := newPodUsageSource().Scrape(context.Background(), "127.0.0.1:1", usageMetricsPath, []string{usageCounterEventsIngested}, nil)
		if err == nil || scrapeKind(t, err) != usageScrapeKindRefused {
			t.Errorf("a refused connection: %v, want kind %q", err, usageScrapeKindRefused)
		}
		if err != nil && strings.Contains(err.Error(), "127.0.0.1") {
			t.Errorf("the error text carries the address: %q", err.Error())
		}
	})
	t.Run("a peer that is not HTTP", func(t *testing.T) {
		// What answers on the port is input: the error kind names no byte of
		// the junk status line.
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer ln.Close()
		go func() {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			_, _ = conn.Write([]byte("JUNK SECRET-STATUS-LINE\r\n\r\n"))
			conn.Close()
		}()
		_, err = newPodUsageSource().Scrape(context.Background(), ln.Addr().String(), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
		if err == nil {
			t.Fatal("a non-HTTP peer scraped successfully")
		}
		if strings.Contains(err.Error(), "SECRET") || strings.Contains(err.Error(), "JUNK") {
			t.Errorf("the error text carries the peer's bytes: %q", err.Error())
		}
		if got := scrapeKind(t, err); got != usageScrapeKindMalformed {
			t.Errorf("kind = %q, want %q: the connection succeeded and the peer answered junk", got, usageScrapeKindMalformed)
		}
	})
	t.Run("a peer that accepts then closes before a byte", func(t *testing.T) {
		// Accept and drop the connection without answering -- a reset, a broken
		// pipe, or a clean EOF, never a status line. Nothing answered, so the
		// kind is connect (the NetworkPolicy/listener guidance), not the
		// malformed-response kind that says the listener answered.
		_, err := newPodUsageSource().Scrape(context.Background(), acceptThenClose(t), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
		if err == nil {
			t.Fatal("a peer that answered nothing scraped successfully")
		}
		if got := scrapeKind(t, err); got != usageScrapeKindConnect {
			t.Errorf("kind = %q, want %q: the peer accepted and closed without answering", got, usageScrapeKindConnect)
		}
	})
	t.Run("a peer that accepts then closes before the request is registered", func(t *testing.T) {
		// The same close, reported the transport's other way. The transport
		// starts its read loop as soon as the connection is dialled, and
		// fires the request trace's GotConn in the caller before it registers
		// the request with that loop; a close the loop sees with no request
		// registered makes it close the connection itself with the closed-idle
		// sentinel, neither an EOF nor a net error. The case above reaches
		// that shape about once in 150 scrapes; holding GotConn until the
		// transport has closed the dialled connection reaches it every time,
		// so a classifier that handles only the common shape -- or a Go
		// release that rewords the sentinel -- fails here rather than once in
		// a hundred runs. Still nothing answered, still connect.
		source := newPodUsageSource()
		transport := source.client.Transport.(*http.Transport)
		dial := transport.DialContext
		closed := make(chan struct{}, 1)
		transport.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
			conn, err := dial(ctx, network, addr)
			if err != nil {
				return nil, err
			}
			return &closeSignallingConn{Conn: conn, closed: closed}, nil
		}
		ctx := httptrace.WithClientTrace(context.Background(), &httptrace.ClientTrace{
			GotConn: func(httptrace.GotConnInfo) {
				select {
				case <-closed:
				case <-time.After(scrapeTestIdleCloseWait):
					t.Error("the transport did not close the connection the peer dropped")
				}
			},
		})
		_, err := source.Scrape(ctx, acceptThenClose(t), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
		if err == nil {
			t.Fatal("a peer that answered nothing scraped successfully")
		}
		if got := scrapeKind(t, err); got != usageScrapeKindConnect {
			t.Errorf("kind = %q, want %q: the peer accepted and closed before the request was registered", got, usageScrapeKindConnect)
		}
	})
	t.Run("a listener that stalls mid-body", func(t *testing.T) {
		// Headers promptly, then nothing: the client's timeout fires on the
		// body read, and the kind says it was the body's -- not a dial timeout,
		// and not a read.
		release := make(chan struct{})
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(eventsInjectedSeries + " 1\n"))
			w.(http.Flusher).Flush()
			<-release
		}))
		defer srv.Close()
		defer close(release)
		source := newPodUsageSource()
		source.client.Timeout = scrapeTestStallTimeout
		_, err := source.Scrape(context.Background(), strings.TrimPrefix(srv.URL, "http://"), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
		if err == nil || scrapeKind(t, err) != usageScrapeKindBodyTimeout {
			t.Errorf("a stalled body: %v, want kind %q", err, usageScrapeKindBodyTimeout)
		}
	})
}

// The accept-then-close case above reaches the classifier two ways, by a race
// inside the transport: as an EOF wrapped in a net error, or -- when the close
// reaches the transport's read loop before the request is registered with it
// -- as the plain closed-idle sentinel. The second is matched on the innermost
// cause's text, by equality: a wrapper's text that quotes the sentinel around
// bytes a peer chose is a malformed response, not a connection the peer never
// answered on.
func TestUsageConnectKind_TheClosedIdleSentinelIsConnect(t *testing.T) {
	cases := []struct {
		name string
		err  error
		kind string
	}{
		{
			"the transport's closed-idle sentinel, as client.Do wraps it",
			&url.Error{Op: "Get", URL: "http://10.0.0.1:9090" + usageMetricsPath, Err: errors.New(usageClosedIdleErrorText)},
			usageScrapeKindConnect,
		},
		{
			"a malformed status line whose quoted bytes are the sentinel's text",
			&url.Error{Op: "Get", URL: "http://10.0.0.1:9090" + usageMetricsPath, Err: fmt.Errorf("malformed HTTP response %q", usageClosedIdleErrorText)},
			usageScrapeKindMalformed,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := usageConnectKind(tc.err); got != tc.kind {
				t.Errorf("usageConnectKind(%v) = %q, want %q", tc.err, got, tc.kind)
			}
		})
	}
}

// A line past the bound in a family the poller does not read is skipped, not a
// failed scrape, so a wanted line after it is still counted: the watcher's
// events_seen_total carries a reason label copied verbatim from whatever posted
// the Event, which nothing bounds, and one such line must not freeze the counter.
// An over-long *wanted* line is still a failed scrape; TestPodUsageSource_FailedScrapes
// pins that.
func TestPodUsageSource_SkipsAnOverLongLineOfAnotherFamily(t *testing.T) {
	overLongOther := `k8s_event_watcher_events_seen_total{reason="` + strings.Repeat("x", usageScrapeMaxLineBytes) + `"} 1`
	body := strings.Join([]string{
		overLongOther,
		eventsInjectedSeries + `{cluster="c"} 5`,
		processStartTimeSeries + " 1700000000",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != 5 {
		t.Errorf("sample = %d, want 5 (the wanted line after the skipped over-long one)", reading.sample())
	}
	if reading.StartTime == nil || *reading.StartTime != 1700000000 {
		t.Errorf("start time = %v, want 1700000000 (the gauge after the skipped over-long line)", reading.StartTime)
	}
}

// An over-long line of an unwanted family is skipped even when its label value
// spells a wanted series' name. The watcher copies events_seen_total's reason
// label verbatim from whatever posted the Event, so the reason is attacker
// input; deciding an over-long line on a substring would let one such line, with
// a wanted name in its reason, fail the scrape and freeze the counter -- the
// round-12 denial the skip closes, by a route the substring left open. The
// wanted line after it is still folded.
func TestPodUsageSource_SkipsAnOverLongLineWhoseLabelNamesAWantedSeries(t *testing.T) {
	hostileReason := processStartTimeSeries + " " + eventsInjectedSeries + " " + strings.Repeat("x", usageScrapeMaxLineBytes)
	overLongHostile := `k8s_event_watcher_events_seen_total{reason="` + hostileReason + `"} 1`
	body := strings.Join([]string{
		overLongHostile,
		eventsInjectedSeries + `{cluster="c"} 5`,
		processStartTimeSeries + " 1700000000",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v (an over-long line of another family must be skipped, not fail, however its labels read)", err)
	}
	if reading.sample() != 5 {
		t.Errorf("sample = %d, want 5 (the wanted line after the skipped hostile one)", reading.sample())
	}
	if reading.StartTime == nil || *reading.StartTime != 1700000000 {
		t.Errorf("start time = %v, want 1700000000", reading.StartTime)
	}
}

// A redirect is not followed: the target that would answer 200 with a huge
// sample is never reached.
func TestPodUsageSource_DoesNotFollowRedirects(t *testing.T) {
	reached := false
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		reached = true
		_, _ = fmt.Fprintf(w, "%s 1000000\n", eventsInjectedSeries)
	}))
	t.Cleanup(target.Close)
	redirecting := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+usageMetricsPath, http.StatusFound)
	}))
	t.Cleanup(redirecting.Close)
	_, err := newPodUsageSource().Scrape(context.Background(), strings.TrimPrefix(redirecting.URL, "http://"), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err == nil || scrapeKind(t, err) != usageScrapeKindStatus {
		t.Fatalf("redirect: err=%v, want kind %q", err, usageScrapeKindStatus)
	}
	if reached {
		t.Error("the redirect target was reached")
	}
}

// Other lines are skipped unread: a line of another family that would not
// parse is not a failed scrape, and only the wanted families are folded.
func TestPodUsageSource_SkipsOtherLinesUnread(t *testing.T) {
	body := strings.Join([]string{
		"garbage line that is not a sample",
		`k8s_event_watcher_events_seen_total{cluster="c"} not-a-number`,
		`k8s_event_watcher_events_injected_total_created{cluster="c"} 1700000000`,
		eventsInjectedSeries + `{cluster="c",namespace="a"} 3`,
		eventsInjectedSeries + "\t4",
		eventsInjectedSeries + " 5",
		"  " + eventsInjectedSeries + `{cluster="d"} 6`,
		"\t" + eventsInjectedSeries + " 7",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != 25 {
		t.Errorf("sample = %d, want 25: leading blanks are skipped as expfmt skips them", reading.sample())
	}
}

// A line in the UTF-8 name-in-braces form the parser is configured to accept is
// counted, not dropped. The prefilter matches the name as a substring and the
// parser names the metric; the hand-rolled name read it replaced returned "" for
// a line that opens with a brace and skipped it, under-counting the sample.
func TestPodUsageSource_CountsAUTF8NamedLine(t *testing.T) {
	body := strings.Join([]string{
		`{"` + eventsInjectedSeries + `",cluster="c"} 9`,
		eventsInjectedSeries + " 5",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.sample() != 14 {
		t.Errorf("sample = %d, want 14: the UTF-8 named line (9) plus the classic line (5)", reading.sample())
	}
}

// The transport is built by hand: no proxy function at all, so an HTTP_PROXY
// in the operator's environment cannot take a pod-network GET; bounded
// response headers; and a client that stops at the first redirect. Asserted
// on the transport rather than through a scrape under HTTP_PROXY, because a
// test server is loopback and Go never proxies loopback, so that scrape
// would pass with the guard removed.
func TestPodUsageSource_TransportUsesNoProxyAndBoundsHeaders(t *testing.T) {
	source := newPodUsageSource()
	transport, ok := source.client.Transport.(*http.Transport)
	if !ok {
		t.Fatalf("the client's transport is a %T, want *http.Transport", source.client.Transport)
	}
	if transport.Proxy != nil {
		t.Error("the transport has a proxy function; a pod-network scrape must have none")
	}
	if transport.MaxResponseHeaderBytes != usageScrapeMaxHeaderBytes {
		t.Errorf("MaxResponseHeaderBytes = %d, want %d", transport.MaxResponseHeaderBytes, usageScrapeMaxHeaderBytes)
	}
	if source.client.CheckRedirect == nil {
		t.Fatal("the client follows redirects")
	}
	if err := source.client.CheckRedirect(nil, nil); !errors.Is(err, http.ErrUseLastResponse) {
		t.Errorf("CheckRedirect = %v, want ErrUseLastResponse", err)
	}
	if source.client.Timeout != usageScrapeTimeout {
		t.Errorf("client timeout = %v, want %v", source.client.Timeout, usageScrapeTimeout)
	}
}

// The watcher's body also carries its data volume reading, total and free,
// which the poller projects to status.storageStatus. A body carrying one kind
// or neither yields no reading and is not a failure, and neither is one whose
// free space exceeds the total, which no statfs produces.
func TestPodUsageSource_ReadsTheWatchersDataVolume(t *testing.T) {
	watcher := func(volume ...string) string {
		return strings.Join(append([]string{
			"# TYPE k8s_event_watcher_events_injected_total counter",
			`k8s_event_watcher_events_injected_total{cluster="a",location="l",namespace="n",project="p",reason="BackOff"} 7`,
			"# TYPE kubeagents_data_volume_bytes gauge",
		}, append(volume, "")...), "\n")
	}
	scrape := func(body string) (usageReading, error) {
		return newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, body), usageMetricsPath, []string{usageCounterEventsIngested}, nil)
	}

	reading, err := scrape(watcher(`kubeagents_data_volume_bytes{kind="free"} 1.073741824e+09`, `kubeagents_data_volume_bytes{kind="total"} 1.073741824e+10`))
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if reading.DataVolume == nil || reading.DataVolume.Total != 10737418240 || reading.DataVolume.Free != 1073741824 {
		t.Fatalf("data volume = %+v, want 10 GiB total and 1 GiB free", reading.DataVolume)
	}
	if reading.sample() != 7 {
		t.Errorf("sample = %d, want 7", reading.sample())
	}

	for name, body := range map[string]string{
		"neither kind": watcher(),
		"total alone":  watcher(`kubeagents_data_volume_bytes{kind="total"} 100`),
		"another kind": watcher(`kubeagents_data_volume_bytes{kind="used"} 1`, `kubeagents_data_volume_bytes{kind="total"} 100`),
	} {
		reading, err := scrape(body)
		if err != nil {
			t.Errorf("%s: %v", name, err)
			continue
		}
		if reading.DataVolume != nil {
			t.Errorf("%s: data volume = %+v, want none", name, reading.DataVolume)
		}
	}

	// A pair no statfs produces drops the volume reading and keeps the rest
	// of the body: the injected counter still counts.
	reading, err = scrape(watcher(`kubeagents_data_volume_bytes{kind="free"} 200`, `kubeagents_data_volume_bytes{kind="total"} 100`))
	if err != nil || reading.DataVolume != nil || reading.sample() != 7 {
		t.Errorf("free past total: reading %+v, err %v; want no volume reading and the sample kept", reading, err)
	}

	broker := serveBody(t, http.StatusOK, "kubeagents_tool_invocations_total{status=\"success\"} 1\nkubeagents_data_volume_bytes{kind=\"free\"} 1\nkubeagents_data_volume_bytes{kind=\"total\"} 2\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), broker, usageMetricsPath, []string{usageCounterToolExecutions}, nil)
	if err != nil {
		t.Fatalf("Scrape of the broker: %v", err)
	}
	if reading.DataVolume != nil {
		t.Errorf("a body other than the watcher's yielded a data volume reading: %+v", reading.DataVolume)
	}
}

func TestPodUsageSource_ASingleSampleReadingTakesTheLargestOfARepeatedLabelSet(t *testing.T) {
	// A body that repeats a label set is not one the broker renders; a summed
	// field adds every sample, a single-sample field must not double.
	body := strings.Join([]string{
		"# TYPE kubeagents_vcs_proposals gauge",
		`kubeagents_vcs_proposals{state="open"} 2`,
		`kubeagents_vcs_proposals{state="merged"} 5`,
		`kubeagents_vcs_proposals{state="merged"} 5`,
		`kubeagents_vcs_proposals{state="closed"} 7`,
		"# TYPE kubeagents_vcs_proposals_closed_by gauge",
		`kubeagents_vcs_proposals_closed_by{actor="human"} 1`,
		`kubeagents_vcs_proposals_closed_by{actor="bot"} 2`,
		"# TYPE kubeagents_vcs_proposal_touches gauge",
		`kubeagents_vcs_proposal_touches{kind="comment",actor="human"} 4`,
		"# TYPE kubeagents_vcs_proposal_touches_per_proposal gauge",
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="0"} 2`,
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="0"} 2`,
		"# TYPE kubeagents_vcs_proposals_ignored gauge",
		"kubeagents_vcs_proposals_ignored 0",
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="outcomes"} 1`,
		`kubeagents_vcs_readings_age_seconds{reading="details"} 1`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	for field, want := range map[string]int64{"remediationsMergedTotal": 5, "proposalsMergedUntouched": 2, "proposalsAuthored": 19} {
		if got := reading.Readings[field]; got != want {
			t.Errorf("%s = %d, want %d", field, got, want)
		}
	}
}

// The broker's tool counter is also read by tool and subcommand into the
// top-tools table, under the closed vocabularies: a listed pair under its own
// words summed over the statuses the row carries, a bare tool under none, a
// subcommand outside its tool's vocabulary (and any word under the broker's
// other tool) under other, a sample whose tool or status is not in the
// vocabulary left out, and the same samples still summed into the two
// counters. A body not asked for the reading carries no table.
func TestPodUsageSource_ReadsTheBrokersToolPairs(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_tool_invocations_total counter",
		`kubeagents_tool_invocations_total{status="success",subcommand="get",tool="kubectl"} 14500`,
		`kubeagents_tool_invocations_total{status="error",subcommand="get",tool="kubectl"} 400`,
		`kubeagents_tool_invocations_total{status="blocked",subcommand="delete",tool="kubectl"} 12`,
		`kubeagents_tool_invocations_total{status="busy",subcommand="delete",tool="kubectl"} 2`,
		`kubeagents_tool_invocations_total{status="abandoned",subcommand="delete",tool="kubectl"} 1`,
		`kubeagents_tool_invocations_total{status="success",subcommand="none",tool="feedback"} 5`,
		`kubeagents_tool_invocations_total{status="success",subcommand="prod-eu-1",tool="gcloud"} 7`,
		`kubeagents_tool_invocations_total{status="success",subcommand="other",tool="gcloud"} 3`,
		`kubeagents_tool_invocations_total{status="success",subcommand="other",tool="other"} 9`,
		`kubeagents_tool_invocations_total{status="success",subcommand="get",tool="acme-cli"} 100`,
		`kubeagents_tool_invocations_total{status="exploded",subcommand="get",tool="kubectl"} 100`,
		`kubeagents_tool_invocations_total{status="success",tool="git"} 2`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails, usageReadingTopTools})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := map[usageToolPair]usageToolCounts{
		{Tool: "kubectl", Subcommand: "get"}:    {"success": 14500, "error": 400},
		{Tool: "kubectl", Subcommand: "delete"}: {"blocked": 12, "busy": 2, "abandoned": 1},
		{Tool: "feedback", Subcommand: "none"}:  {"success": 5},
		{Tool: "gcloud", Subcommand: "other"}:   {"success": 10},
		{Tool: "other", Subcommand: "other"}:    {"success": 9},
		{Tool: "git", Subcommand: "none"}:       {"success": 2},
	}
	if len(reading.ToolPairs) != len(want) {
		t.Fatalf("pairs = %v, want %v", reading.ToolPairs, want)
	}
	for pair, counts := range want {
		got := reading.ToolPairs[pair]
		if len(got) != len(counts) {
			t.Errorf("%v = %v, want %v", pair, got, counts)
			continue
		}
		for status, n := range counts {
			if got[status] != n {
				t.Errorf("%v %s = %d, want %d", pair, status, got[status], n)
			}
		}
	}
	if !reading.ReadingsPresent[usageReadingTopTools] {
		t.Errorf("present = %v, want the top tools present", reading.ReadingsPresent)
	}
	if reading.ReadingsPresent[usageReadingOutcomes] {
		t.Errorf("present = %v, want no outcomes reading from a body without the age series", reading.ReadingsPresent)
	}
	// The same lines still feed the counters, the unlisted tool and status
	// included: the counters' filter is the status alone.
	if got := reading.Samples[usageCounterToolExecutions]; got != 15026 {
		t.Errorf("toolExecutionsTotal = %d, want 15026", got)
	}
	if got := reading.Samples[usageCounterToolExecutionsBlocked]; got != 15 {
		t.Errorf("toolExecutionsBlockedTotal = %d, want 15", got)
	}

	plain, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails})
	if err != nil {
		t.Fatalf("Scrape without the reading: %v", err)
	}
	if plain.ToolPairs != nil || plain.ReadingsPresent[usageReadingTopTools] {
		t.Errorf("a body not asked for the top tools carried %v (present %v)", plain.ToolPairs, plain.ReadingsPresent[usageReadingTopTools])
	}
}

// A broker that has run nothing serves the family with no sample, or not at
// all: the reading is present and the table empty, which the poll projects as
// an absent field, not as a miss.
func TestPodUsageSource_AnIdleBrokerCarriesAnEmptyToolTable(t *testing.T) {
	addr := serveBody(t, http.StatusOK, "# TYPE kubeagents_tool_invocations_total counter\n# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 1759400000.25\n")
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingTopTools})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if !reading.ReadingsPresent[usageReadingTopTools] {
		t.Fatalf("present = %v, want the top tools present on an idle broker", reading.ReadingsPresent)
	}
	if reading.ToolPairs == nil || len(reading.ToolPairs) != 0 {
		t.Fatalf("pairs = %v, want an empty table", reading.ToolPairs)
	}
}

// The vocabulary the fold reads the tool counter under is closed on every
// label: the tools are the broker's, the status order is the two status sets
// together, and the broker's other tool lists no subcommand.
func TestToolInvocationsVocabularyIsClosed(t *testing.T) {
	statuses := map[string]bool{}
	for _, status := range toolInvocationsStatusOrder {
		statuses[status] = true
	}
	for status := range toolInvocationsCountedStatuses {
		if !statuses[status] {
			t.Errorf("counted status %s is not in the status order", status)
		}
	}
	for status := range toolInvocationsRefusedStatuses {
		if !statuses[status] {
			t.Errorf("refused status %s is not in the status order", status)
		}
	}
	if len(statuses) != len(toolInvocationsCountedStatuses)+len(toolInvocationsRefusedStatuses) {
		t.Errorf("status order %v is not the two sets together", toolInvocationsStatusOrder)
	}
	if subcommands, ok := toolInvocationsSubcommands[toolLabelOther]; !ok || len(subcommands) != 0 {
		t.Errorf("the other tool lists %v, want an empty vocabulary", subcommands)
	}
	for tool, subcommands := range toolInvocationsSubcommands {
		if slices.Contains(subcommands, toolSubcommandNone) || slices.Contains(subcommands, toolLabelOther) {
			t.Errorf("%s lists a fallback word among its subcommands: %v", tool, subcommands)
		}
	}
}

// usageOriginsAge is the ledger read age line the chat plugin serves beside
// its rows, at age seconds.
func usageOriginsAge(age string) []string {
	return []string{
		"# TYPE kubeagents_proposals_opened_read_age_seconds gauge",
		"kubeagents_proposals_opened_read_age_seconds " + age,
	}
}

// usageOriginsFresh is the nine origins' rows with a fresh read age.
func usageOriginsFresh(rows ...string) []string {
	return append(slices.Clone(rows), usageOriginsAge("0.000")...)
}

// usageOriginsBody is the chat metrics listener's text exposition: the chat
// counters' families and the start time, with the proposals ledger's rows
// appended.
func usageOriginsBody(rows ...string) string {
	lines := []string{
		"# TYPE kubeagents_chat_messages_inbound_total counter",
		`kubeagents_chat_messages_inbound_total{platform="googlechat"} 9`,
		"# TYPE kubeagents_chat_sessions_total counter",
		`kubeagents_chat_sessions_total{platform="googlechat"} 2`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
	}
	if len(rows) > 0 {
		lines = append(lines, "# TYPE kubeagents_proposals_opened gauge")
		lines = append(lines, rows...)
	}
	return strings.Join(append(lines, ""), "\n")
}

// usageOriginsRows is one ledger row per origin, chat split over two
// platforms, every other origin under the empty platform, and a row for an
// origin outside the nine, which resolves no field.
var usageOriginsRows = []string{
	`kubeagents_proposals_opened{origin="chat",platform="googlechat"} 4`,
	`kubeagents_proposals_opened{origin="chat",platform="slack"} 3`,
	`kubeagents_proposals_opened{origin="console",platform=""} 1`,
	`kubeagents_proposals_opened{origin="robot",platform=""} 40`,
	`kubeagents_proposals_opened{origin="api",platform=""} 0`,
	`kubeagents_proposals_opened{origin="event",platform=""} 5`,
	`kubeagents_proposals_opened{origin="drift",platform=""} 2`,
	`kubeagents_proposals_opened{origin="audit",platform=""} 6`,
	`kubeagents_proposals_opened{origin="scheduled",platform=""} 8`,
	`kubeagents_proposals_opened{origin="issue",platform=""} 9`,
	`kubeagents_proposals_opened{origin="other",platform=""} 10`,
}

// The chat listener's ledger series lands in the nine origin fields, chat
// summed over its platforms, a zero as a zero, an unknown origin ignored, and
// marks the origins reading present beside a read age of 0. The chat
// counters read beside it are the body's, as without it.
func TestPodUsageSource_ReadsTheNineOriginReadingsFromTheChatBody(t *testing.T) {
	addr := serveBody(t, http.StatusOK, usageOriginsBody(usageOriginsFresh(usageOriginsRows...)...))
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageChatCounters, []usageReadingKind{usageReadingOrigins})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := map[string]int64{
		"proposalsFromChat": 7, "proposalsFromConsole": 1, "proposalsFromApi": 0,
		"proposalsFromEvent": 5, "proposalsFromDrift": 2, "proposalsFromAudit": 6,
		"proposalsFromScheduled": 8, "proposalsFromIssue": 9, "proposalsFromOther": 10,
	}
	if len(reading.Readings) != len(want) {
		t.Fatalf("readings = %v, want %v", reading.Readings, want)
	}
	for field, value := range want {
		if got, ok := reading.Readings[field]; !ok || got != value {
			t.Errorf("%s = %d (present %v), want %d", field, got, ok, value)
		}
	}
	if !reading.ReadingsPresent[usageReadingOrigins] || len(reading.ReadingsPresent) != 1 {
		t.Errorf("present = %v, want the origins reading alone", reading.ReadingsPresent)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 9 || reading.Samples[usageCounterSessionsChat] != 2 {
		t.Errorf("chat samples = %v, want 9 messages and 2 sessions", reading.Samples)
	}
	if reading.StartTime == nil || *reading.StartTime != 1759400000.25 {
		t.Errorf("start time = %v, want the listener's", reading.StartTime)
	}
}

// The listener serves no ledger family before its first ledger read, and a
// row per origin after; a body missing an origin, or without the family, is
// no origins reading, and an origin outside the nine resolves no field. Each
// body but the first carries a fresh read age, so the origins alone decide.
func TestPodUsageSource_AMissingOriginIsNotPresent(t *testing.T) {
	for _, tc := range []struct {
		name string
		rows []string
	}{
		{"no ledger family", nil},
		{"the other origin missing", usageOriginsFresh(usageOriginsRows[:len(usageOriginsRows)-1]...)},
		{"the chat origin missing", usageOriginsFresh(usageOriginsRows[2:]...)},
		{"an unknown origin in place of other", usageOriginsFresh(append(slices.Clone(usageOriginsRows[:len(usageOriginsRows)-1]), `kubeagents_proposals_opened{origin="robot",platform=""} 10`)...)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			addr := serveBody(t, http.StatusOK, usageOriginsBody(tc.rows...))
			reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageChatCounters, []usageReadingKind{usageReadingOrigins})
			if err != nil {
				t.Fatalf("Scrape: %v", err)
			}
			if reading.ReadingsPresent[usageReadingOrigins] || len(reading.Readings) != 0 {
				t.Errorf("present %v, readings %v; want no origins reading", reading.ReadingsPresent, reading.Readings)
			}
			if reading.Samples[usageCounterChatMessagesInbound] != 9 {
				t.Errorf("chat samples = %v, want the counters read beside it", reading.Samples)
			}
		})
	}
}

// The origins reading is present only beside a read age at or below
// proposalsReadAgeLimit: the plugin keeps serving its last counts while its
// ledger reads fail, and a plugin from before the age serves the counts with
// no age at all. The age alone, with no counts, is no reading either.
func TestPodUsageSource_TheOriginsReadingNeedsAFreshReadAge(t *testing.T) {
	limit := strconv.FormatFloat(proposalsReadAgeLimit.Seconds(), 'f', 3, 64)
	if limit != "600.000" {
		t.Fatalf("the limit is %s seconds, want two five-minute poll intervals", limit)
	}
	for _, tc := range []struct {
		name    string
		rows    []string
		present bool
	}{
		{"an age at the limit", append(slices.Clone(usageOriginsRows), usageOriginsAge(limit)...), true},
		{"an age past the limit", append(slices.Clone(usageOriginsRows), usageOriginsAge("600.001")...), false},
		{"a repeated age, one sample past the limit", append(append(slices.Clone(usageOriginsRows), usageOriginsAge("600.001")...), usageOriginsAge("0.000")[1]), false},
		{"the counts with no age series keep the old rule", usageOriginsRows, true},
		{"the age series with no counts", usageOriginsAge("0.000"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			addr := serveBody(t, http.StatusOK, usageOriginsBody(tc.rows...))
			reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageChatCounters, []usageReadingKind{usageReadingOrigins})
			if err != nil {
				t.Fatalf("Scrape: %v", err)
			}
			if got := reading.ReadingsPresent[usageReadingOrigins]; got != tc.present {
				t.Fatalf("present = %v, want %v (readings %v)", got, tc.present, reading.Readings)
			}
			if tc.present && (len(reading.Readings) != 9 || reading.Readings[usageExportProposalsFromChat] != 7) {
				t.Errorf("readings = %v, want the nine origins, chat 7", reading.Readings)
			}
			if !tc.present && len(reading.Readings) != 0 {
				t.Errorf("readings = %v, want none", reading.Readings)
			}
			if reading.Samples[usageCounterChatMessagesInbound] != 9 {
				t.Errorf("chat samples = %v, want the counters read beside it", reading.Samples)
			}
		})
	}
}

// The chat listener's body carries the kanban dispatcher's failing boards; the
// reading is empty, not nil, for a chat body with none, and nil for every
// other body. A body past the board ceiling fails the scrape.
func TestPodUsageSource_ReadsTheDispatchersFailingBoards(t *testing.T) {
	chat := func(series ...string) string {
		return strings.Join(append([]string{
			"# TYPE kubeagents_chat_messages_inbound_total counter",
			`kubeagents_chat_messages_inbound_total{platform="slack"} 4`,
			"# TYPE kubeagents_kanban_tasks_gave_up_total counter",
			"kubeagents_kanban_tasks_gave_up_total 0",
			"# TYPE kubeagents_kanban_dispatcher_failed_ticks gauge",
		}, append(series, "")...), "\n")
	}
	scrape := func(body string, counters []string) (usageReading, error) {
		return newPodUsageSource().Scrape(context.Background(), serveBody(t, http.StatusOK, body), usageMetricsPath, counters, nil)
	}

	reading, err := scrape(chat(
		`kubeagents_kanban_dispatcher_failed_ticks{board="default",error="OperationalError"} 61`,
		`kubeagents_kanban_dispatcher_failed_ticks{board="o\"ps",error="DatabaseError"} 3`,
	), usageChatCounters)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := []usageDispatcherFailure{{Board: "default", Error: "OperationalError", Ticks: 61}, {Board: `o"ps`, Error: "DatabaseError", Ticks: 3}}
	if reading.Dispatcher == nil || !reflect.DeepEqual(reading.Dispatcher.Failing, want) {
		t.Fatalf("dispatcher = %+v, want %+v", reading.Dispatcher, want)
	}
	if reading.Samples[usageCounterChatMessagesInbound] != 4 {
		t.Errorf("samples = %v, want the messages counted from the same body", reading.Samples)
	}

	reading, err = scrape(chat(), usageChatCounters)
	if err != nil || reading.Dispatcher == nil || len(reading.Dispatcher.Failing) != 0 {
		t.Fatalf("idle dispatcher: reading %+v, err %v; want an empty reading", reading.Dispatcher, err)
	}

	reading, err = scrape(chat(`kubeagents_kanban_dispatcher_failed_ticks{board="default",error="OSError"} 9`), usageA2AChatCounters)
	if err != nil || reading.Dispatcher != nil {
		t.Fatalf("A2A gateway body: reading %+v, err %v; want none", reading.Dispatcher, err)
	}

	_, err = scrape(chat(`kubeagents_kanban_dispatcher_failed_ticks{board="default",error="OSError"} 1e20`), usageChatCounters)
	var hugeErr *usageScrapeError
	if !errors.As(err, &hugeErr) || hugeErr.Kind != usageScrapeKindSample {
		t.Fatalf("a streak past int64: err %v, want a sample error", err)
	}

	reading, err = scrape(chat(
		`kubeagents_kanban_dispatcher_failed_ticks{board="default",error="OperationalError"} 3`,
		"# TYPE kubeagents_kanban_dispatcher_failing_seconds gauge",
		`kubeagents_kanban_dispatcher_failing_seconds{board="default",error="OperationalError"} 375`,
		`kubeagents_kanban_dispatcher_failing_seconds{board="gone",error="OSError"} 900`,
	), usageChatCounters)
	if err != nil {
		t.Fatalf("Scrape with ages: %v", err)
	}
	wantAged := []usageDispatcherFailure{{Board: "default", Error: "OperationalError", Ticks: 3, Seconds: 375, HasAge: true}}
	if !reflect.DeepEqual(reading.Dispatcher.Failing, wantAged) {
		t.Fatalf("aged dispatcher = %+v, want %+v (an age with no ticks ignored)", reading.Dispatcher.Failing, wantAged)
	}
	_, err = scrape(chat(`kubeagents_kanban_dispatcher_failing_seconds{board="default",error="OSError"} 1e20`), usageChatCounters)
	var ageErr *usageScrapeError
	if !errors.As(err, &ageErr) || ageErr.Kind != usageScrapeKindSample {
		t.Fatalf("an age past int64: err %v, want a sample error", err)
	}

	// A stuck board needs no failed tick.
	reading, err = scrape(chat(
		"# TYPE kubeagents_kanban_dispatcher_stuck_seconds gauge",
		`kubeagents_kanban_dispatcher_stuck_seconds{board="default"} 250`,
	), usageChatCounters)
	if err != nil {
		t.Fatalf("Scrape with a stuck board: %v", err)
	}
	wantStuck := []usageDispatcherStuck{{Board: "default", Seconds: 250}}
	if reading.Dispatcher == nil || len(reading.Dispatcher.Failing) != 0 || !reflect.DeepEqual(reading.Dispatcher.Stuck, wantStuck) {
		t.Fatalf("stuck dispatcher = %+v, want %+v and no failing boards", reading.Dispatcher, wantStuck)
	}
	// More stuck boards than the ceiling is a broken body, as it is for streaks.
	manyStuck := make([]string, 0, usageDispatcherBoardCeiling+1)
	for i := 0; i <= usageDispatcherBoardCeiling; i++ {
		manyStuck = append(manyStuck, fmt.Sprintf(`kubeagents_kanban_dispatcher_stuck_seconds{board="b%d"} 400`, i))
	}
	_, err = scrape(chat(manyStuck...), usageChatCounters)
	var stuckCeilingErr *usageScrapeError
	if !errors.As(err, &stuckCeilingErr) || stuckCeilingErr.Kind != usageScrapeKindSample {
		t.Fatalf("past the stuck-board ceiling: err %v, want a sample error", err)
	}
	_, err = scrape(chat(`kubeagents_kanban_dispatcher_stuck_seconds{board="default"} 1e20`), usageChatCounters)
	var stuckErr *usageScrapeError
	if !errors.As(err, &stuckErr) || stuckErr.Kind != usageScrapeKindSample {
		t.Fatalf("a stuck age past a time.Duration: err %v, want a sample error", err)
	}

	many := make([]string, 0, usageDispatcherBoardCeiling+1)
	for i := 0; i <= usageDispatcherBoardCeiling; i++ {
		many = append(many, fmt.Sprintf(`kubeagents_kanban_dispatcher_failed_ticks{board="b%d",error="OSError"} 1`, i))
	}
	_, err = scrape(chat(many...), usageChatCounters)
	var scrapeErr *usageScrapeError
	if !errors.As(err, &scrapeErr) || scrapeErr.Kind != usageScrapeKindSample {
		t.Fatalf("past the board ceiling: err %v, want a sample error", err)
	}
}

// usageLiteLLMBody is LiteLLM's text exposition as the chart's pods serve
// it: the three families over several label sets, the _created gauges the
// Python client emits beside each counter, a latency histogram the poller
// never asks for, and the start time.
func usageLiteLLMBody() string {
	return strings.Join([]string{
		"# HELP litellm_spend_metric_total Total spend on LLM requests",
		"# TYPE litellm_spend_metric_total counter",
		`litellm_spend_metric_total{api_provider="vertex_ai",model="claude-opus-5",requested_model="model-default",team="",user="agent"} 2.907`,
		`litellm_spend_metric_total{api_provider="vertex_ai",model="gemini-3-flash",requested_model="model-fast",team="",user="agent"} 0.1234567`,
		`litellm_spend_metric_created{api_provider="vertex_ai",model="claude-opus-5",requested_model="model-default",team="",user="agent"} 1.7594e+09`,
		"# TYPE litellm_input_tokens_metric_total counter",
		`litellm_input_tokens_metric_total{api_provider="vertex_ai",model="claude-opus-5",requested_model="model-default"} 1200000`,
		`litellm_input_tokens_metric_total{api_provider="vertex_ai",model="gemini-3-flash",requested_model="model-fast"} 100`,
		`litellm_input_tokens_metric_created{api_provider="vertex_ai",model="claude-opus-5",requested_model="model-default"} 1.7594e+09`,
		"# TYPE litellm_output_tokens_metric_total counter",
		`litellm_output_tokens_metric_total{api_provider="vertex_ai",model="claude-opus-5",requested_model="model-default"} 34000`,
		"# TYPE litellm_request_total_latency_metric histogram",
		`litellm_request_total_latency_metric_bucket{le="1.0",model="claude-opus-5"} 3`,
		`litellm_request_total_latency_metric_bucket{le="+Inf",model="claude-opus-5"} 10`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400200.5",
		"",
	}, "\n")
}

// usageServeLiteLLM serves body as LiteLLM's router does: the exposition at
// /metrics/, and a 307 to it from the bare path.
func usageServeLiteLLM(t *testing.T, body string) (addr string, bareHits *int) {
	t.Helper()
	hits := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case usageLiteLLMMetricsPath:
			_, _ = w.Write([]byte(body))
		case usageMetricsPath:
			hits++
			http.Redirect(w, r, usageLiteLLMMetricsPath, http.StatusTemporaryRedirect)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(srv.Close)
	return strings.TrimPrefix(srv.URL, "http://"), &hits
}

// The three inference totals are each family summed over every label set,
// the spend scaled to micro-dollars and rounded once over the body, the
// _created gauges and the histogram left unread, and the start time read.
func TestPodUsageSource_SumsTheLiteLLMFamiliesIntoTheInferenceTotals(t *testing.T) {
	addr, _ := usageServeLiteLLM(t, usageLiteLLMBody())
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageLiteLLMMetricsPath, usageLiteLLMCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	want := map[string]int64{usageCounterInputTokens: 1200100, usageCounterOutputTokens: 34000, usageCounterSpendMicros: 3030457}
	for counter, value := range want {
		if got := reading.Samples[counter]; got != value {
			t.Errorf("sample %s = %d, want %d", counter, got, value)
		}
	}
	if reading.StartTime == nil || *reading.StartTime != 1759400200.5 {
		t.Errorf("start time = %v, want LiteLLM's", reading.StartTime)
	}
	if reading.Clusters != nil || reading.Readings != nil || reading.DataVolume != nil {
		t.Errorf("a LiteLLM body yielded a watcher's or broker's reading: %+v", reading)
	}
}

// A LiteLLM release that names the families without the counter suffix feeds
// the same three totals through each counter's sibling; a body with neither
// spelling reads zero, not an error.
func TestPodUsageSource_ReadsTheBareLiteLLMFamiliesAsSiblings(t *testing.T) {
	bare := strings.Join([]string{
		`litellm_input_tokens_metric{model="a"} 7`,
		`litellm_input_tokens_metric{model="b"} 3`,
		`litellm_output_tokens_metric{model="a"} 5`,
		`litellm_spend_metric{model="a"} 0.5`,
		`litellm_spend_metric{model="b"} 0.0000004`,
		"",
	}, "\n")
	addr, _ := usageServeLiteLLM(t, bare)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageLiteLLMMetricsPath, usageLiteLLMCounters, nil)
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	// Half a dollar is 500000 micros; four tenths of a micro rounds away.
	want := map[string]int64{usageCounterInputTokens: 10, usageCounterOutputTokens: 5, usageCounterSpendMicros: 500000}
	for counter, value := range want {
		if got := reading.Samples[counter]; got != value {
			t.Errorf("sample %s = %d, want %d", counter, got, value)
		}
	}
	empty, _ := usageServeLiteLLM(t, "# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 1\n")
	reading, err = newPodUsageSource().Scrape(context.Background(), empty, usageLiteLLMMetricsPath, usageLiteLLMCounters, nil)
	if err != nil || reading.Samples[usageCounterInputTokens] != 0 || reading.Samples[usageCounterSpendMicros] != 0 {
		t.Fatalf("a body with neither spelling: %v, %v; want zeros and no error", reading.Samples, err)
	}
}

// LiteLLM answers the bare path with a 307 to the slashed one. The target
// names the slashed path, so the scrape reads the body without touching the
// bare path; a scrape of the bare path is the status failure it always was,
// since the client follows no redirect.
func TestPodUsageSource_ReadsLiteLLMAtTheSlashedPathAndFollowsNoRedirect(t *testing.T) {
	addr, bareHits := usageServeLiteLLM(t, usageLiteLLMBody())
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageLiteLLMMetricsPath, usageLiteLLMCounters, nil)
	if err != nil || reading.Samples[usageCounterOutputTokens] != 34000 {
		t.Fatalf("the slashed path: %v, %v; want the body's samples", reading.Samples, err)
	}
	if *bareHits != 0 {
		t.Fatalf("the bare path was requested %d times reading the slashed one", *bareHits)
	}
	_, err = newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageLiteLLMCounters, nil)
	if err == nil || scrapeKind(t, err) != usageScrapeKindStatus || err.Error() != "status: HTTP 307" {
		t.Fatalf("the bare path: err=%v, want the 307 as a status failure", err)
	}
	if *bareHits != 1 {
		t.Fatalf("the bare path was requested %d times, want once: the redirect was followed or retried", *bareHits)
	}
}

func TestFoldUsageBody_ParsesA2ASlackConnectedGauge(t *testing.T) {
	body := func(extra string) string {
		return "# TYPE process_start_time_seconds gauge\nprocess_start_time_seconds 10\n" + extra
	}

	reading, err := foldUsageBody(strings.NewReader(body("kubeagents_a2a_gateway_slack_connected 0\n")), usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
	if err != nil {
		t.Fatalf("scrape with gauge 0: %v", err)
	}
	if reading.SlackConnected == nil || *reading.SlackConnected {
		t.Fatalf("SlackConnected = %v, want false", reading.SlackConnected)
	}

	reading, err = foldUsageBody(strings.NewReader(body("kubeagents_a2a_gateway_slack_connected 1\n")), usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
	if err != nil {
		t.Fatalf("scrape with gauge 1: %v", err)
	}
	if reading.SlackConnected == nil || !*reading.SlackConnected {
		t.Fatalf("SlackConnected = %v, want true", reading.SlackConnected)
	}

	// Standby replica or Slack unarmed: gauge absent -> nil.
	reading, err = foldUsageBody(strings.NewReader(body("")), usageA2AChatCounters, []usageReadingKind{usageReadingPeople})
	if err != nil {
		t.Fatalf("scrape without gauge: %v", err)
	}
	if reading.SlackConnected != nil {
		t.Fatalf("SlackConnected = %v, want nil when gauge is absent", *reading.SlackConnected)
	}

	// Non-A2A targets (broker and Hermes chat_metrics) ignore the gauge even
	// though usageChatCounters pulls a2aAnswerFeedbackSeries in as a sibling.
	reading, err = foldUsageBody(strings.NewReader(body("kubeagents_a2a_gateway_slack_connected 0\n")), usageBrokerCounters, []usageReadingKind{usageReadingOutcomes})
	if err != nil {
		t.Fatalf("broker scrape: %v", err)
	}
	if reading.SlackConnected != nil {
		t.Fatalf("broker scrape parsed SlackConnected = %v, want nil", *reading.SlackConnected)
	}
	reading, err = foldUsageBody(strings.NewReader(body("kubeagents_a2a_gateway_slack_connected 1\n")), usageChatCounters, []usageReadingKind{usageReadingOrigins})
	if err != nil {
		t.Fatalf("chat_metrics scrape: %v", err)
	}
	if reading.SlackConnected != nil {
		t.Fatalf("chat_metrics scrape parsed SlackConnected = %v, want nil", *reading.SlackConnected)
	}

	// Negative sample fails the scrape as any wanted metric does.
	if _, err := foldUsageBody(strings.NewReader(body("kubeagents_a2a_gateway_slack_connected -1\n")), usageA2AChatCounters, []usageReadingKind{usageReadingPeople}); err == nil {
		t.Fatal("negative slack_connected sample succeeded, want scrape error")
	}
}

// The broker's stockout proposal gauge lands in the four stockout fields
// alongside the details reading, ignores unknown states, handles all-zero
// readings, and resolves even when stockoutProposals is requested on its own.
func TestPodUsageSource_ReadsTheFourStockoutProposalReadingsFromTheBrokerBody(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_vcs_proposals_closed_by gauge",
		`kubeagents_vcs_proposals_closed_by{actor="human"} 1`,
		"# TYPE kubeagents_vcs_proposal_touches_per_proposal gauge",
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="0"} 2`,
		"# TYPE kubeagents_vcs_stockout_proposals gauge",
		`kubeagents_vcs_stockout_proposals{state="open"} 1`,
		`kubeagents_vcs_stockout_proposals{state="merged"} 3`,
		`kubeagents_vcs_stockout_proposals{state="closed"} 2`,
		`kubeagents_vcs_stockout_proposals{state="bogus"} 99`,
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="details"} 45.000`,
		"# TYPE process_start_time_seconds gauge",
		"process_start_time_seconds 1759400000.25",
		"",
	}, "\n")
	addr := serveBody(t, http.StatusOK, body)
	reading, err := newPodUsageSource().Scrape(context.Background(), addr, usageMetricsPath, usageBrokerCounters, []usageReadingKind{usageReadingDetails, usageReadingStockoutProposals})
	if err != nil {
		t.Fatalf("Scrape: %v", err)
	}
	if !reading.ReadingsPresent[usageReadingDetails] || !reading.ReadingsPresent[usageReadingStockoutProposals] {
		t.Fatalf("present = %v, want both details and stockoutProposals", reading.ReadingsPresent)
	}
	want := map[string]int64{
		usageExportStockoutProposalsAuthored: 6,
		usageExportStockoutProposalsOpen:     1,
		usageExportStockoutProposalsMerged:   3,
		usageExportStockoutProposalsClosed:   2,
	}
	for field, expected := range want {
		if got, ok := reading.Readings[field]; !ok || got != expected {
			t.Errorf("%s = %d (present %v), want %d", field, got, ok, expected)
		}
	}

	// Requesting usageReadingStockoutProposals alone still reads details age
	// via usageReadingAgeKey, and all-zero counts remain a valid reading.
	zeros := strings.Join([]string{
		"# TYPE kubeagents_vcs_stockout_proposals gauge",
		`kubeagents_vcs_stockout_proposals{state="open"} 0`,
		`kubeagents_vcs_stockout_proposals{state="merged"} 0`,
		`kubeagents_vcs_stockout_proposals{state="closed"} 0`,
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="details"} 10.000`,
		"",
	}, "\n")
	zeroReading, err := foldUsageBody(strings.NewReader(zeros), usageBrokerCounters, []usageReadingKind{usageReadingStockoutProposals})
	if err != nil {
		t.Fatalf("foldUsageBody zeros: %v", err)
	}
	if !zeroReading.ReadingsPresent[usageReadingStockoutProposals] {
		t.Fatalf("all-zero stockout reading marked absent: %v", zeroReading.ReadingsPresent)
	}
	for field := range want {
		if got, ok := zeroReading.Readings[field]; !ok || got != 0 {
			t.Errorf("zero %s = %d (present %v), want 0", field, got, ok)
		}
	}
}

// An older broker serving outcomes and details without kubeagents_vcs_stockout_proposals
// keeps outcomes and details present while leaving stockoutProposals absent.
func TestPodUsageSource_OlderBrokerWithoutStockoutLeavesDetailsPresent(t *testing.T) {
	body := strings.Join([]string{
		"# TYPE kubeagents_vcs_proposals gauge",
		`kubeagents_vcs_proposals{state="open"} 1`,
		`kubeagents_vcs_proposals{state="merged"} 4`,
		`kubeagents_vcs_proposals{state="closed"} 2`,
		"# TYPE kubeagents_vcs_proposals_closed_by gauge",
		`kubeagents_vcs_proposals_closed_by{actor="human"} 2`,
		"# TYPE kubeagents_vcs_proposal_touches gauge",
		`kubeagents_vcs_proposal_touches{kind="comment",actor="human"} 3`,
		"# TYPE kubeagents_vcs_proposal_touches_per_proposal gauge",
		`kubeagents_vcs_proposal_touches_per_proposal{outcome="merged",le="0"} 1`,
		"# TYPE kubeagents_vcs_readings_age_seconds gauge",
		`kubeagents_vcs_readings_age_seconds{reading="outcomes"} 12.000`,
		`kubeagents_vcs_readings_age_seconds{reading="details"} 24.000`,
		"",
	}, "\n")
	reading, err := foldUsageBody(strings.NewReader(body), usageBrokerCounters, []usageReadingKind{usageReadingOutcomes, usageReadingDetails, usageReadingStockoutProposals})
	if err != nil {
		t.Fatalf("foldUsageBody: %v", err)
	}
	if !reading.ReadingsPresent[usageReadingOutcomes] || !reading.ReadingsPresent[usageReadingDetails] {
		t.Fatalf("present = %v, want outcomes and details present", reading.ReadingsPresent)
	}
	if reading.ReadingsPresent[usageReadingStockoutProposals] {
		t.Fatalf("present = %v, want stockoutProposals absent on older broker", reading.ReadingsPresent)
	}
	if reading.Readings[usageExportRemediationsClosedUnmerged] != 2 || reading.Readings[usageExportProposalHumanTouches] != 3 || reading.Readings[usageExportProposalsMergedUntouched] != 1 {
		t.Errorf("details readings = %v, want intact values", reading.Readings)
	}
	for _, spec := range usageReadingKindsOf(usageReadingSpecs, usageReadingStockoutProposals) {
		if _, ok := reading.Readings[spec.field]; ok {
			t.Errorf("older broker body yielded %s: %v", spec.field, reading.Readings)
		}
	}
}

// Stockout proposals require the details age series and all three states;
// missing the age series, carrying only the outcomes age, or dropping any of
// open/merged/closed makes the reading absent.
func TestPodUsageSource_StockoutProposalsRequireDetailsAgeAndAllThreeStates(t *testing.T) {
	for _, tc := range []struct {
		name string
		rows []string
	}{
		{
			name: "missing details age series",
			rows: []string{
				`kubeagents_vcs_stockout_proposals{state="open"} 1`,
				`kubeagents_vcs_stockout_proposals{state="merged"} 2`,
				`kubeagents_vcs_stockout_proposals{state="closed"} 3`,
			},
		},
		{
			name: "only outcomes age series",
			rows: []string{
				`kubeagents_vcs_stockout_proposals{state="open"} 1`,
				`kubeagents_vcs_stockout_proposals{state="merged"} 2`,
				`kubeagents_vcs_stockout_proposals{state="closed"} 3`,
				`kubeagents_vcs_readings_age_seconds{reading="outcomes"} 5.000`,
			},
		},
		{
			name: "missing closed state",
			rows: []string{
				`kubeagents_vcs_stockout_proposals{state="open"} 1`,
				`kubeagents_vcs_stockout_proposals{state="merged"} 2`,
				`kubeagents_vcs_readings_age_seconds{reading="details"} 5.000`,
			},
		},
		{
			name: "missing open state",
			rows: []string{
				`kubeagents_vcs_stockout_proposals{state="merged"} 2`,
				`kubeagents_vcs_stockout_proposals{state="closed"} 3`,
				`kubeagents_vcs_readings_age_seconds{reading="details"} 5.000`,
			},
		},
		{
			name: "missing merged state",
			rows: []string{
				`kubeagents_vcs_stockout_proposals{state="open"} 1`,
				`kubeagents_vcs_stockout_proposals{state="closed"} 3`,
				`kubeagents_vcs_readings_age_seconds{reading="details"} 5.000`,
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reading, err := foldUsageBody(strings.NewReader(strings.Join(tc.rows, "\n")+"\n"), usageBrokerCounters, []usageReadingKind{usageReadingStockoutProposals})
			if err != nil {
				t.Fatalf("foldUsageBody: %v", err)
			}
			if reading.ReadingsPresent[usageReadingStockoutProposals] || len(reading.Readings) != 0 {
				t.Fatalf("present = %v, readings = %v; want stockoutProposals absent", reading.ReadingsPresent, reading.Readings)
			}
		})
	}
}

func TestUsageScrape_PostMergeOutcomes(t *testing.T) {
	fresh := strings.Join([]string{
		`kubeagents_remediations_post_merge_outcomes{outcome="verified_deployed"} 7`,
		`kubeagents_remediations_post_merge_outcomes{outcome="deploy_failed"} 2`,
		`kubeagents_remediations_post_merge_outcomes_read_age_seconds 0.000`,
	}, "\n") + "\n"
	reading, err := foldUsageBody(strings.NewReader(fresh), usageChatCounters, []usageReadingKind{usageReadingPostMergeOutcomes})
	if err != nil {
		t.Fatalf("foldUsageBody fresh: %v", err)
	}
	if !reading.ReadingsPresent[usageReadingPostMergeOutcomes] {
		t.Fatalf("expected postMergeOutcomes present, got %v", reading.ReadingsPresent)
	}
	if reading.Readings[usageExportRemediationsVerifiedDeployed] != 7 || reading.Readings[usageExportRemediationsDeployFailed] != 2 {
		t.Fatalf("unexpected readings: %v", reading.Readings)
	}

	stale := strings.Join([]string{
		`kubeagents_remediations_post_merge_outcomes{outcome="verified_deployed"} 7`,
		`kubeagents_remediations_post_merge_outcomes{outcome="deploy_failed"} 2`,
		fmt.Sprintf(`kubeagents_remediations_post_merge_outcomes_read_age_seconds %.1f`, proposalsReadAgeLimit.Seconds()+60),
	}, "\n") + "\n"
	reading, err = foldUsageBody(strings.NewReader(stale), usageChatCounters, []usageReadingKind{usageReadingPostMergeOutcomes})
	if err != nil {
		t.Fatalf("foldUsageBody stale: %v", err)
	}
	if reading.ReadingsPresent[usageReadingPostMergeOutcomes] || len(reading.Readings) != 0 {
		t.Fatalf("expected stale postMergeOutcomes absent, got present=%v readings=%v", reading.ReadingsPresent, reading.Readings)
	}
}
