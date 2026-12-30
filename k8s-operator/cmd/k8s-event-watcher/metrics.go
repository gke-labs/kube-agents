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

package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	dto "github.com/prometheus/client_model/go"
)

// processStartTimeMetric is the gauge the operator's usage poller reads to
// tell a watcher that restarted from one whose counter fell for another
// reason: the same name the Go process collector would export, but captured
// once at start and never re-derived, because that collector recomputes it
// from /proc/stat's btime on every scrape and a stepped wall clock moves it by
// a second under an unchanged process, which the poller would read as a
// restart. docs/designs/usage-counters-producer.md, "Resets".
const processStartTimeMetric = "process_start_time_seconds"

// watchSetReadyMetric is 0 while buildWatchSet is assembling the initial
// watch set and 1 once cluster_up has been published for every initial
// cluster. The operator's usage poller treats 0 as "still starting" so a
// scrape during startup reads as no fleet reading rather than an empty fleet.
const watchSetReadyMetric = "k8s_event_watcher_watch_set_ready"

// metrics holds the Prometheus counters and gauges for the event watcher.
//
// Every CounterVec carries cluster, project and location labels, sourced from
// the event rather than from process config. All three, because a GKE cluster
// name is unique only within a project and location — labelling on the name
// alone would silently merge "prod" in us-central1 with "prod" in
// europe-west1 into one series. project and location are functionally
// dependent on the cluster, so they cost no real cardinality.
//
// The labels are unconditional: a CounterVec is registered once with a fixed
// label set and WithLabelValues panics on an arity mismatch, so they cannot be
// added only when more than one cluster is watched. The direct
// --in-cluster cluster reports both as empty, having no cluster_identity.
//
// activeIncidents is a GaugeVec for a different reason: it reports
// dedupCache.Len(), and each watched cluster has its own cache. As a scalar
// gauge, whichever dispatcher wrote last would clobber the others and the
// value would oscillate between clusters rather than mean anything.
type metrics struct {
	registry            *prometheus.Registry
	eventsSeen          *prometheus.CounterVec
	eventsFiltered      *prometheus.CounterVec
	eventsInjected      *prometheus.CounterVec
	eventsDedupSuppress *prometheus.CounterVec
	// eventsQuotaSuppress is the far side of the same wall as
	// eventsDedupSuppress, and kept separate because the two mean opposite
	// things operationally. A dedup suppression is the watcher working: the
	// incident is already open and someone has been told. A quota suppression
	// is an alert nobody received, dropped by the daemon's per-severity daily
	// ceiling. Without its own counter such an event increments nothing —
	// neither injected nor an error — and the drop is invisible.
	eventsQuotaSuppress *prometheus.CounterVec
	// eventsPolicyFiltered is the third way an accepted event reaches nobody,
	// and the only one of the three that is not a problem: the daemon graded
	// it Info and recorded it for the daily recap. Separate from
	// eventsQuotaSuppress because the dedup entry survives this one — a rate
	// on this counter is the watcher's routine-churn volume, while any rate at
	// all on the quota counter means alerts are being lost.
	eventsPolicyFiltered *prometheus.CounterVec
	// eventsFolded counts events the daemon recorded against an incident
	// already open for the same workload (injectStatusFolded). Kept out of
	// eventsInjected and triageSessions because no triage started for them;
	// counted in either, one broken three-replica Deployment reads as three
	// triage sessions.
	eventsFolded *prometheus.CounterVec
	// eventsPolicyReopened counts the escape hatch out of the above: a
	// higher-severity member of the same canonical family arriving behind a
	// policy-filtered event and re-opening the incident it was holding. A rate
	// here is healthy — these are alerts that would otherwise have been
	// swallowed by the family's Info member. See ReopenIfPolicyFiltered.
	eventsPolicyReopened *prometheus.CounterVec
	// settleOutcomes counts what became of each key the settle gate held, and
	// followups the quiet follow-ups sent for incidents whose object went
	// unsighted after the alert.
	settleOutcomes *prometheus.CounterVec
	followups      *prometheus.CounterVec
	injectErrors   *prometheus.CounterVec
	sessionCreates *prometheus.CounterVec
	// sessionCreatesSuppressed counts the per-incident creates the
	// dispatcher did not attempt because the session breaker was open
	// (sessionBreaker in injector.go). Not a sessionCreates outcome: that
	// series counts POSTs that were made, by what they got back
	// (docs/designs/usage-counters-producer.md), and nothing was POSTed.
	// Each one is an incident whose alert waits for its next sighting after
	// the cooldown, so the labels name the workload it held, where the
	// breaker itself, one per process, cannot.
	sessionCreatesSuppressed *prometheus.CounterVec
	// triageSessions counts the sessions this process opened whose event the
	// daemon then delivered: one per injected event in per-incident mode,
	// incremented after the inject returns delivered and never on the
	// filtered, suppressed or failed paths, which leave a session nobody was
	// told about. On the triage gate it counts each ledger row once, so a
	// replayed allow adds one only for a row this process has not counted
	// (countsTriage). The operator reads it into status.usage.sessionsTotal
	// (docs/designs/usage-counters-producer.md); sessionCreates stays the
	// operational view of every create attempt by outcome.
	triageSessions  *prometheus.CounterVec
	activeIncidents *prometheus.GaugeVec
	// clusterDiscoveryErrors and clusterUp are the two halves of "is this
	// cluster actually being watched". Discovery skips profiles it cannot load
	// and counts them here; everything after discovery — the dedup cache, the
	// informer and its initial sync — is covered by clusterUp instead. A
	// cluster can drop out at either stage, and the stages fail for different
	// reasons (malformed files vs. RBAC, unreachable control planes, expired
	// CAs), so watching only one of them leaves half the surface dark.
	clusterDiscoveryErrors *prometheus.CounterVec
	clusterUp              *prometheus.GaugeVec
	// relists counts the backlog re-reads a cluster's reflector made after its
	// initial delivery, paged lists and watch-list streams alike; before it
	// nothing distinguished a relist loop from a quiet cluster.
	relists *prometheus.CounterVec
	// processStart is processStartTimeMetric, set once in newMetrics, which
	// runs at process start, and constant for the life of the process by
	// construction.
	processStart prometheus.Gauge
	// The fleet's shape, set by the fleet-shape probe (fleetshape.go) every
	// --fleet-shape-interval and read between probes: plain gauges rather
	// than per-cluster ones, because what they exist to answer is the size
	// of the whole fleet (the operator projects them into status.usage,
	// where the automatic sizing profile reads them), and
	// per-cluster series would be one more family that grows with the
	// fleet. fleetShapeClusters{outcome} says how many clusters the totals
	// hold (counted) and how many they leave out (failed), so a total read
	// beside a failed count above zero is read as partial. All of them are 0
	// until the first probe finishes, which counted=0 says.
	fleetNodes           prometheus.Gauge
	fleetNodePools       prometheus.Gauge
	fleetMaxClusterNodes prometheus.Gauge
	fleetControllers     prometheus.Gauge
	fleetPods            prometheus.Gauge
	fleetMaxClusterPods  prometheus.Gauge
	fleetShapeClusters   *prometheus.GaugeVec
	// alertExcludeRules is the number of alert-exclude rules in force, and
	// alertExcludeRefused is 1 when --alert-exclude, or the last change to
	// --alert-exclude-file, was refused, which an alert can read where the
	// ALERT log line cannot be. loadAlertExclude sets both at start, and
	// reloadAlertExcludeFile again on each change to the file.
	alertExcludeRules   prometheus.Gauge
	alertExcludeRefused prometheus.Gauge
	// watchSetReady is 0 at boot until buildWatchSet returns and cluster_up
	// is seeded for every initial cluster, then 1 for the life of the process.
	// watchSetMu serializes that initial publish against scrapes so both
	// families are collected from the same state.
	watchSetReady prometheus.Gauge
	watchSetMu    sync.RWMutex
	// cccPolls and cccAlerts report the ComputeClass capacity-metrics poll
	// loop (cccwatch.go): per-project Cloud Monitoring poll batch outcomes and
	// per-cluster detection/suppression outcomes.
	cccPolls  *prometheus.CounterVec
	cccAlerts *prometheus.CounterVec
}

// newMetrics instantiates and registers all watcher metrics using a custom registry.
func newMetrics() *metrics {
	reg := prometheus.NewRegistry()
	m := &metrics{
		registry: reg,
		// No namespace label, unlike the post-filter counters below. This one
		// counts pre-filter, so its reason and namespace are whatever any
		// controller in the cluster emits — both unbounded. Under fan-in that
		// product is multiplied by the cluster count, so namespace is dropped
		// to keep the series count sane.
		eventsSeen: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_seen_total",
			Help: "Total k8s events observed by the informer, before filter.",
		}, []string{"cluster", "project", "location", "reason"}),
		// Labeled by which filter rule rejected the event, not by reason or
		// namespace: this counts pre-filter traffic, so both of those are
		// unbounded here for the same reason eventsSeen drops namespace. The
		// gate set is closed (see filterGate), so it adds a fixed handful of
		// series per cluster.
		//
		// The counter earns its place because two of those gates are count
		// debounces that drop events on purpose. Silence downstream is
		// otherwise ambiguous — a threshold set too high and an informer that
		// died look identical from the injected-events counter alone.
		eventsFiltered: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_filtered_total",
			Help: "Total events rejected by the filter, labeled by the rule that rejected them.",
		}, []string{"cluster", "project", "location", "gate"}),
		eventsInjected: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_injected_total",
			Help: "Total events that survived filter + dedup and were POSTed to the daemon.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		eventsDedupSuppress: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_deduped_total",
			Help: "Total events suppressed by the rolling-window dedup cache.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		eventsQuotaSuppress: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_quota_suppressed_total",
			Help: "Total events the daemon accepted and then dropped against its per-severity daily alert ceiling. These reached nobody; the watcher rolls back the dedup entry so the next sighting is re-offered.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		eventsPolicyFiltered: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_policy_filtered_total",
			Help: "Total events the daemon accepted and then held back from chat as informational. These reached nobody either, but by design: they are counted in the daily recap and the dedup entry is kept, so the workload is not re-offered.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		eventsFolded: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_folded_total",
			Help: "Total events the daemon recorded as another sighting of an incident already open for the same workload. No triage session started for them; the dedup entry is kept.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		eventsPolicyReopened: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_events_policy_reopened_total",
			Help: "Total events that escaped deduplication because the entry holding their key was left behind by a policy-filtered event of the same canonical family. Each one is an alert that would otherwise have been silenced by an informational sibling.",
		}, []string{"cluster", "project", "location", "reason", "namespace"}),
		settleOutcomes: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_settle_outcomes_total",
			Help: "Settle-family keys a gate stopped (the settle gate or a count gate), by what became of them: forwarded once a later sighting in the family was accepted, or self_resolved once the key went unsighted for the settle period plus the slack. Settle-held sightings themselves are events_filtered_total{gate=\"settle\"}.",
		}, []string{"cluster", "project", "location", "reason", "outcome"}),
		followups: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_followups_total",
			Help: "Quiet follow-ups for incidents whose alert went out and whose object was then unsighted for --quiet-after, by outcome: sent (the daemon accepted it: for a session with a thread it posts after answering, so a chat failure past that is invisible here; for one with a card but no thread the card line was already written), unrouted (the session had neither a thread nor a card the daemon could find within the hour, so it posted nothing), error (the inject failed, which includes the daemon's 503 for a card still to come on a session with no thread, retried each sweep for an hour).",
		}, []string{"cluster", "project", "location", "reason", "outcome"}),
		injectErrors: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_inject_errors_total",
			Help: "Total inject (or session-create) attempts that returned a non-2xx response or transport error.",
		}, []string{"cluster", "project", "location", "reason", "http_code"}),
		sessionCreates: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_session_creates_total",
			Help: "Total POST /sessions attempts, labeled by outcome.",
		}, []string{"cluster", "project", "location", "outcome"}),
		// namespace, kind and workload line up with the daemon's own
		// incident key (workloadOf: a Deployment's pod on its Deployment as
		// the daemon's _fold_key does, a Deployment, StatefulSet, DaemonSet
		// or CronJob on its name, everything else empty), so a hold's rows
		// line up with the incidents it delayed. The only watcher series with
		// an object name in its labels: a child is minted the first time a
		// workload is held and, like any counter child, lives until the
		// process restarts, so the distinct values are the named workloads
		// that failed during a hold over the process's life, not a snapshot
		// of the current hold. A name minted per instance is never a value:
		// a CronJob or Job pod is a new name per run, a Node a new name per
		// node, and naming either would grow the vector by one child per run
		// or per node for as long as the process lives.
		sessionCreatesSuppressed: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_session_creates_suppressed_total",
			Help: "Total per-incident session creates the watcher did not attempt because the daemon had answered POST /sessions with 429 or 5xx three times running and the cooldown breaker was open. No HTTP call was made; the dedup entry is rolled back so the next sighting after the cooldown opens the incident. workload is the Deployment's name for a Deployment's pod, the object's own name for a Deployment, StatefulSet, DaemonSet or CronJob, and empty for everything else (a StatefulSet ordinal, a Job's, CronJob run's, DaemonSet's or bare pod, a Node, a ReplicaSet, a Job), which share one child per namespace and kind.",
		}, []string{"cluster", "project", "location", "namespace", "kind", "workload"}),
		triageSessions: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_triage_sessions_total",
			Help: "Total triage sessions opened: sessions this watcher created whose event the daemon then delivered (per-incident mode, one per injected event). A session whose inject was filtered, suppressed or failed is not counted. On the triage gate, one per ledger row.",
		}, []string{"cluster", "project", "location"}),
		activeIncidents: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_active_incidents",
			Help: "Current number of incidents in a cluster's dedup cache.",
		}, []string{"cluster", "project", "location"}),
		// Labeled by profile directory, not cluster: a profile too broken to
		// yield a cluster_identity has no cluster name to report. Bounded by
		// the number of profiles on disk.
		clusterDiscoveryErrors: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_cluster_discovery_errors_total",
			Help: "Cluster Agent profiles that could not be turned into a watched cluster. Non-zero means a cluster is not being monitored.",
		}, []string{"profile"}),
		// 1 once the initial list has completed and events are flowing; 0
		// before that, while a 403 Forbidden holds the informer between
		// attempts (watcher.go, handleWatchError), and again once the
		// informer stops. Deliberately not goroutine liveness: WaitForCacheSync
		// has no timeout and the reflector retries forever, so an informer that
		// cannot reach its cluster stays blocked and alive indefinitely. This
		// gauge is the only thing that tells that apart from a working one.
		//
		// 0 is therefore the normal state during startup, which inverts the
		// obvious alert: it wants a "for" comfortably longer than a healthy
		// initial list, not a short one.
		clusterUp: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_cluster_up",
			Help: "1 once this cluster's informer has completed its initial list and is delivering events; 0 while it has not synced (including a stuck informer retrying an unreachable API server), while the API server refuses its events list or watch with 403 Forbidden and the informer is held between attempts, or once it has stopped.",
		}, []string{"cluster", "project", "location"}),
		relists: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_relists_total",
			Help: "Full re-reads of a cluster's Event backlog after its initial sync, as a paged list or a new watch-list stream: the watch could not be resumed or the stream failed.",
		}, []string{"cluster", "project", "location"}),
		processStart: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: processStartTimeMetric,
			Help: "Start time of the process since unix epoch in seconds, captured once at start.",
		}),
		watchSetReady: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: watchSetReadyMetric,
			Help: "1 once buildWatchSet has assembled the initial watch set and published k8s_event_watcher_cluster_up for every initial cluster; 0 while startup is still building it.",
		}),
		fleetNodes: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_nodes",
			Help: "Nodes across the clusters counted in the last fleet-shape probe: each cluster's currentNodeCount from its GKE description, summed. The direct cluster contributes 0 until a profile names it. 0 until the first probe finishes.",
		}),
		fleetNodePools: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_node_pools",
			Help: "Node pools across the clusters counted in the last fleet-shape probe: len(nodePools) from each cluster's GKE description, summed. 0 until the first probe finishes or when descriptions omit nodePools.",
		}),
		fleetMaxClusterNodes: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_max_cluster_nodes",
			Help: "The largest single cluster's node count in the last fleet-shape probe.",
		}),
		fleetControllers: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_controllers",
			Help: "Deployments, StatefulSets, DaemonSets and CronJobs across the clusters counted in the last fleet-shape probe, read as one-item metadata-only lists plus the server's remainingItemCount.",
		}),
		fleetPods: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_pods",
			Help: "Pods across the clusters counted in the last fleet-shape probe, read the same way.",
		}),
		fleetMaxClusterPods: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_max_cluster_pods",
			Help: "The largest single cluster's pod count in the last fleet-shape probe.",
		}),
		alertExcludeRules: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_alert_exclude_rules",
			Help: "Alert-exclude rules in force, from --alert-exclude or --alert-exclude-file: events they match open no incident. 0 with no rules and when the list at startup was refused.",
		}),
		alertExcludeRefused: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_alert_exclude_refused",
			Help: "1 when --alert-exclude, or the last change to --alert-exclude-file, was refused as malformed: the watcher runs with no rules, or with the file's rules from before that change. 0 otherwise.",
		}),
		fleetShapeClusters: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "k8s_event_watcher_fleet_shape_clusters",
			Help: "Clusters in the last fleet-shape probe by outcome: counted (every read answered; in the totals) or failed (a describe or a list failed or timed out; left out of the totals, so a failed count above 0 means the totals are partial). counted=0 and failed=0 is no probe finished yet.",
		}, []string{"outcome"}),
		cccPolls: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_ccc_polls_total",
			Help: "Total Cloud Monitoring ComputeClass pending-pod poll batches, labeled by project and outcome: ok, truncated, 404_unsupported, 403_iam, 403_policy, 429_quota, skipped_no_identity, or error.",
		}, []string{"project", "outcome"}),
		cccAlerts: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "k8s_event_watcher_ccc_alerts_total",
			Help: "Total ComputeClass stockout detection outcomes, labeled by cluster, project, location, and outcome (metrics-only: detected_dry_run and cleared_dry_run count once per open episode per watcher process, using an in-memory marker kept separate from persisted alert state so upgrading to live alerting still alerts on already-stuck classes and cleared_dry_run never exceeds detected_dry_run across restarts; matching an alert-exclude rule ends active tracking without emitting cleared_dry_run, including if the class recovers while excluded, and removing the rule while still stuck counts a new detected_dry_run once the threshold is met again; suppressed_excluded, suppressed_cooldown, and suppressed_cap count per poll while the condition persists; alert submission is wired separately).",
		}, []string{"cluster", "project", "location", "outcome"}),
	}
	m.processStart.Set(processStartSeconds(time.Now()))
	// Seeded to 0 from the first scrape so a reader sees an unready startup
	// rather than an omitted gauge before buildWatchSet finishes.
	m.watchSetReady.Set(0)
	// Both children from the first scrape, so a reader finds counted=0
	// before the first probe rather than an absent series.
	m.fleetShapeClusters.WithLabelValues(fleetShapeOutcomeCounted).Set(0)
	m.fleetShapeClusters.WithLabelValues(fleetShapeOutcomeFailed).Set(0)
	reg.MustRegister(
		m.eventsSeen,
		m.eventsFiltered,
		m.eventsInjected,
		m.eventsDedupSuppress,
		m.eventsQuotaSuppress,
		m.eventsPolicyFiltered,
		m.eventsFolded,
		m.eventsPolicyReopened,
		m.settleOutcomes,
		m.followups,
		m.injectErrors,
		m.sessionCreates,
		m.sessionCreatesSuppressed,
		m.triageSessions,
		m.activeIncidents,
		m.clusterDiscoveryErrors,
		watchSetCollector{m: m},
		m.relists,
		m.processStart,
		m.fleetNodes,
		m.fleetNodePools,
		m.fleetMaxClusterNodes,
		m.fleetControllers,
		m.fleetPods,
		m.fleetMaxClusterPods,
		m.fleetShapeClusters,
		m.alertExcludeRules,
		m.alertExcludeRefused,
		m.cccPolls,
		m.cccAlerts,
	)
	return m
}

// watchSetCollector collects clusterUp and watchSetReady together under
// watchSetMu.RLock so Gather never observes watch_set_ready=1 while the initial
// cluster_up series are still being registered.
type watchSetCollector struct {
	m *metrics
}

func (c watchSetCollector) Describe(ch chan<- *prometheus.Desc) {
	c.m.clusterUp.Describe(ch)
	c.m.watchSetReady.Describe(ch)
}

func (c watchSetCollector) Collect(ch chan<- prometheus.Metric) {
	c.m.watchSetMu.RLock()
	defer c.m.watchSetMu.RUnlock()
	c.m.clusterUp.Collect(ch)
	// Emit an immutable snapshot captured under watchSetMu.RLock instead of
	// delegating to watchSetReady.Collect: Registry.Gather calls Metric.Write
	// after Collect returns and RUnlock has run, which would otherwise read 1
	// from a concurrent publishWatchSet alongside 0 cluster_up series.
	var snap dto.Metric
	if err := c.m.watchSetReady.Write(&snap); err != nil {
		ch <- prometheus.NewInvalidMetric(c.m.watchSetReady.Desc(), err)
		return
	}
	ch <- prometheus.MustNewConstMetric(c.m.watchSetReady.Desc(), prometheus.GaugeValue, snap.GetGauge().GetValue())
}

// publishWatchSet seeds cluster_up=0 for every initial cluster and marks
// watch_set_ready=1 atomically under watchSetMu.
func (m *metrics) publishWatchSet(clusters []targetCluster) {
	m.watchSetMu.Lock()
	defer m.watchSetMu.Unlock()
	for _, tc := range clusters {
		m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
	}
	m.watchSetReady.Set(1)
}

// publishFleetShape sets the fleet gauges from one probe's reading.
func (m *metrics) publishFleetShape(shape fleetShape) {
	m.fleetNodes.Set(float64(shape.nodes))
	m.fleetNodePools.Set(float64(shape.nodePools))
	m.fleetMaxClusterNodes.Set(float64(shape.maxClusterNodes))
	m.fleetControllers.Set(float64(shape.controllers))
	m.fleetPods.Set(float64(shape.pods))
	m.fleetMaxClusterPods.Set(float64(shape.maxClusterPods))
	m.fleetShapeClusters.WithLabelValues(fleetShapeOutcomeCounted).Set(float64(shape.counted))
	m.fleetShapeClusters.WithLabelValues(fleetShapeOutcomeFailed).Set(float64(shape.failed))
}

// deleteClusterGauges drops the two gauge series labelled with one cluster's
// triple, cluster_up and active_incidents, when the cluster's profile is
// removed (clusterSet.stop) or the direct entry is restarted under its
// profile's triple (clusterSet.restartDirect). Without it a torn-down cluster
// would read as a cluster at cluster_up=0 for the life of the process, and the
// operator's count of clustersRegistered, which is the number of cluster_up
// series, would keep it.
//
// The cluster's counter series stay. The operator's usage poller sums the
// pod's injected and triage families over every label set and refuses a sum
// that falls under an unchanged process start time (usageBranch in
// internal/controller/usage_counters_fold.go: a counter cannot fall inside
// one process), advancing its baseline to the fallen sample. Deleting a
// counter series would make the pod's sum fall by the cluster's lifetime
// count on the next poll and lose up to a poll window of every other
// cluster's increments. An idle counter series for a removed cluster costs
// memory only, and no more than the cluster cost while it ran.
// clusterDiscoveryErrors is labelled by profile, not cluster, and is a
// counter too: what it counted happened.
func (m *metrics) deleteClusterGauges(cluster, project, location string) {
	labels := prometheus.Labels{"cluster": cluster, "project": project, "location": location}
	m.activeIncidents.DeletePartialMatch(labels)
	m.clusterUp.DeletePartialMatch(labels)
}

// processStartSeconds is t as the gauge exports it: seconds since the epoch,
// with the sub-second part kept.
func processStartSeconds(t time.Time) float64 {
	return float64(t.UnixNano()) / float64(time.Second)
}

type metricsServer struct {
	server *http.Server
	ln     net.Listener
}

// startMetrics binds to the TCP address synchronously and registers endpoints.
func startMetrics(addr string, m *metrics) (*metricsServer, error) {
	if addr == "" {
		return nil, nil
	}
	mux := http.NewServeMux()
	mux.Handle("/metrics", promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{}))
	// Simple liveness probe endpoint.
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok\n"))
	})
	server := &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("metrics: listen %s: %w", addr, err)
	}
	return &metricsServer{server: server, ln: ln}, nil
}

// Run executes the server event loop, blocking until context cancellation.
func (s *metricsServer) Run(ctx context.Context) error {
	if s == nil {
		<-ctx.Done()
		return nil
	}
	errCh := make(chan error, 1)
	go func() { errCh <- s.server.Serve(s.ln) }()
	select {
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = s.server.Shutdown(shutdownCtx)
		return nil
	case err := <-errCh:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	}
}
