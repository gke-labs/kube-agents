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
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	authenticationv1 "k8s.io/client-go/kubernetes/typed/authentication/v1"
	authorizationv1 "k8s.io/client-go/kubernetes/typed/authorization/v1"
	corev1 "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
	"k8s.io/client-go/util/flowcontrol"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/memlimit"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/triagesubmit"
)

const (
	// componentName prefixes the profile scan's log lines, as the binary's
	// name, and skipConsequence finishes their "its cluster will NOT be ...".
	componentName   = "k8s-event-watcher"
	skipConsequence = "watched"
	// kindPod is the involved object kind whose name workloadOf folds.
	kindPod = "Pod"
	// memoryLimitEnv carries the container's memory limit in bytes. The
	// operator sets it through the Downward API from the agent-api-auth
	// container's limits.memory (see buildAgentAPIAuthSidecar), so the watcher
	// learns the ceiling it shares without a flag that could drift from it.
	// An explicit GOMEMLIMIT takes precedence (internal/memlimit).
	memoryLimitEnv = "EVENT_WATCHER_MEMORY_LIMIT_BYTES"
	// memoryLimitFraction is the share of the container limit the watcher
	// claims as its soft limit. The Python API authenticator lives in the same
	// container, so the whole limit is not the watcher's to spend; half leaves
	// the collector working well before the kernel's OOM killer is the only
	// thing enforcing the ceiling. A soft limit makes GC more aggressive as
	// the heap approaches it; it does not cap live heap.
	memoryLimitFraction = 0.5
	// defaultGatewayWait outlasts two of the agent container's startup probe
	// budgets (905s: agentAPIProbeInitialDelaySeconds plus the agentAPIStartupProbe* constants in platformagent_manifests.go)
	// plus the kill grace period and restart backoff between them. A boot
	// that overruns one budget is restarted, and the restarted entrypoint
	// redoes its profile steps before the gateway binds, so a single budget
	// would give up on exactly the slowest boots.
	defaultGatewayWait = 35 * time.Minute

	// defaultQuietAfter is how long an alerted incident's object goes
	// unsighted before the daemon is told: three times kubelet's 5m restart
	// back-off ceiling, so a crash loop still going is never reported quiet
	// between two of its back-offs, with a margin for a slow recorder; the
	// stall watch's tick is the same length.
	defaultQuietAfter = 15 * time.Minute
	// sweepInterval is how often each cluster's dispatcher ages its settle
	// holds and looks for quiet incidents: the dedup snapshot's cadence, so a
	// follow-up lands within half a minute of its period.
	sweepInterval = 30 * time.Second
	// settleClearedFloor is the least time a cleared key's tombstone is kept
	// (settleClearedTTL): the API server's default event TTL.
	settleClearedFloor = time.Hour
	// followupResumeGrace is how long after the informer becomes delivering
	// the sweep waits before sending follow-ups: the relist that follows a
	// returned watch re-delivers every event still inside the API server's
	// TTL within seconds, and the grace puts the sweep behind it.
	followupResumeGrace = 2 * time.Minute
	// followupMessage is the Message of a k8s-event-followup payload: what
	// the watcher knows, and no more.
	followupMessage = "no new events for this object since the last sighting"
	// The outcomes of k8s_event_watcher_followups_total: the daemon accepted
	// the line (for a session with a thread it posts after answering, so a
	// chat failure past that point is invisible here, as for the alert; for
	// one with a card but no thread the card line was already written), it
	// had neither a thread nor a card it could find within the hour to post
	// into, or the inject failed,
	// which includes the daemon's 503 for a card still to come, retried each
	// sweep for an hour.
	followupOutcomeSent     = "sent"
	followupOutcomeUnrouted = "unrouted"
	followupOutcomeError    = "error"

	// wireContentType and wireAcceptContentTypes are what every config this
	// binary builds asks the API server for (see preferProtobuf): protobuf
	// first, JSON when the server cannot. The initial Event list of a large
	// cluster is the biggest body this process ever receives, and protobuf
	// is a fraction of the JSON size on the wire and in the decoder.
	// client-go's generated Event client asks for the same pair on its own
	// when a config names no content type (gentype.PrefersProtobuf), so this
	// is the default made explicit: a config that names one, or a client-go
	// default that moves, cannot put the list back in JSON unnoticed.
	wireContentType        = k8sruntime.ContentTypeProtobuf
	wireAcceptContentTypes = k8sruntime.ContentTypeProtobuf + "," + k8sruntime.ContentTypeJSON

	// defaultInitialListConcurrency is how many clusters may receive their
	// initial Event state at once (see listGate). Four keeps the startup burst
	// to a handful of backlogs in flight while a fleet of thirty still syncs
	// in a few minutes; the gate costs the queued clusters time, not events.
	defaultInitialListConcurrency = 4
	// defaultProfilesRescan is how often the profiles directory is read again
	// after boot (see runWatchSetReload): a minute is well inside the two in
	// which a newly onboarded cluster is expected to be watched, and far above
	// the cost of a directory read plus a describe per new profile.
	defaultProfilesRescan = time.Minute

	// maxSharedHTTPClients bounds the shared *http.Client cache so distinct
	// token files, timeouts, or test http.DefaultTransport swaps cannot grow
	// the map without bound. A broker-routed fleet occupies two entries
	// (list and watch).
	maxSharedHTTPClients = 64

	// Dispatch log formats. Settle holds, scale-up marks, and dedup
	// suppressions log via logDispatch with per-pod repeat throttling; settle
	// releases explain a forwarded alert and log unthrottled.
	dispatchLogSettleHoldFormat    = "held %s pod=%s/%s (count=%d, lasted %s of the %s settle period); not forwarded yet"
	dispatchLogScaleUpMarkFormat   = "recorded %s pod=%s/%s as scale-up %s (%s); not forwarded"
	dispatchLogSettleReleaseFormat = "settled %s pod=%s/%s (count=%d, lasted %s); forwarding"
	dispatchLogDedupSuppressFormat = "dedup %s pod=%s/%s (count=%d, window active)"
)

// namedWorkloadKinds are the non-Pod kinds whose object name workloadOf keeps
// for the suppressed counter's workload label: the ones an operator names once
// and that outlive a rollout, a run or a node. Every other kind gets the
// empty string, because its names are minted per instance and would each be
// a counter child that lives until the process restarts: a Node on an
// autoscaled or Autopilot cluster (NodeNotReady and FailedToDrainNode are on
// the shipped --reason lists), a ReplicaSet per rollout, a Job per CronJob
// run, and any kind a --reason an operator adds brings in.
var namedWorkloadKinds = map[string]struct{}{
	"deployment":  {},
	"statefulset": {},
	"daemonset":   {},
	"cronjob":     {},
}

// flags holds the CLI-based configurations parsed once during startup.
type flags struct {
	daemonURL         string
	tokenEnv          string
	mode              string
	targetSession     string
	owner             string
	reasons           string
	namespaces        string
	excludeNamespaces string
	// alertExclude is the --alert-exclude JSON; see alertexclude.go.
	alertExclude string
	// alertExcludeFile names a file holding the same JSON, read again every
	// --profiles-rescan so a change applies without a restart.
	alertExcludeFile  string
	dedupWindow       time.Duration
	dedupPersist      string
	unhealthyMinCount int
	backoffMinCount   int
	// imagePullTransientMinCount gates only the self-clearing half of the
	// image-pull family; see filter.go.
	imagePullTransientMinCount int
	// failedSchedulingMinCount is the FailedScheduling backstop when
	// cluster-autoscaler has said nothing about the pod, and
	// failedSchedulingMinSpan how long such an event must have lasted on top;
	// scaleUpHold is how long its TriggeredScaleUp holds the pod's events.
	// See filter.go.
	failedSchedulingMinCount int
	failedSchedulingMinSpan  time.Duration
	scaleUpHold              time.Duration
	// autopilotScaleToZeroHold holds the FailedScheduling an Autopilot cluster
	// emits for GKE's own system pods once it has scaled to zero nodes. On by
	// default, so the flag exists to turn it off; see filter.go.
	autopilotScaleToZeroHold bool
	// settle is the settle period for the settle family, and quietAfter how
	// long an alerted incident's object goes unsighted before the daemon is
	// told. See filter.go for the first and dispatcher.Sweep for the second.
	settle     time.Duration
	quietAfter time.Duration

	inCluster   bool
	kubeconfig  string
	profilesDir string
	// Scope ConfigMap discovery flags (all three set together, or all empty).
	// Empty by default so today's installs remain byte-identical.
	scopeFile         string
	resolvedScopeFile string
	scopeClustersFile string
	// managementProject and clusterLocation identify the install's management
	// project (for scope.json evaluation) and, together with --cluster-name,
	// give the direct --in-cluster/--kubeconfig watch an exact identity triple.
	managementProject string
	clusterLocation   string
	// scopeReader supplies validated scope snapshots when scope discovery is
	// enabled. Populated once at startup via NewFileScopeReader in realMain()
	// when the three scope file flags are set, or injected directly in tests.
	scopeReader clusterprofiles.ScopeReader
	// profilesRescan is how often --profiles-dir (and the scope ConfigMap
	// files, when set) are read again after boot, to start watchers for
	// clusters added since and stop those removed or excluded; 0 reads once.
	profilesRescan time.Duration
	// initialListConcurrency is the slot count of the process-wide listGate;
	// 0 is ungated.
	initialListConcurrency int
	clusterName            string
	logLevel               string
	dryRun                 bool
	metricsAddr            string
	dataVolume             string
	snapshotInterval       time.Duration
	gatewayURL             string
	gatewayWait            time.Duration
	// fleetShapeInterval is how often the fleet's shape (nodes, controllers,
	// pods) is measured and published as the fleet gauges (fleetshape.go);
	// 0 measures nothing and leaves the gauges at 0.
	fleetShapeInterval time.Duration
	// cccWatchInterval is how often Cloud Monitoring is polled for sustained
	// ComputeClass unable_to_provision stockouts (cccwatch.go); 0 disables the
	// loop. cccWatchConfigFile holds ccc-watch.json (default off when absent or
	// malformed) and holdFile holds hold.json (<agent>-hold).
	cccWatchInterval   time.Duration
	cccWatchConfigFile string
	holdFile           string
}

// parseFlags reads command-line arguments into the flags struct.
func parseFlags(args []string) (*flags, error) {
	fs := flag.NewFlagSet("k8s-event-watcher", flag.ContinueOnError)
	f := &flags{}

	// Required.
	fs.StringVar(&f.daemonURL, "daemon-url", "", "Base URL of the core-agent daemon (http://... or https://...). Required.")
	fs.StringVar(&f.tokenEnv, "token-env", "", "Env var name holding the bearer token for the daemon. Required.")

	// Session routing.
	fs.StringVar(&f.mode, "mode", "per-incident", "Session routing mode: per-incident (create per (uid,reason)) or shared (all to --target-session).")
	fs.StringVar(&f.targetSession, "target-session", "", "Required when --mode=shared: SessionID to post all injects to.")
	fs.StringVar(&f.owner, "owner", "", "X-Asserted-Caller value for POST /sessions in per-incident mode. Sidecar must be in daemon's proxy_identities.")

	// Event filtering.
	fs.StringVar(&f.reasons, "reason", "", "Comma-separated allow-list of Event.Reason values. Empty = shipped default set.")
	fs.StringVar(&f.namespaces, "namespace", "", "Comma-separated allow-list of namespaces. Empty = all namespaces.")
	fs.StringVar(&f.excludeNamespaces, "exclude-namespace", "", "Comma-separated deny-list of namespaces.")
	fs.StringVar(&f.alertExclude, "alert-exclude", "", `JSON list of alert-exclude rules. An event any rule matches opens no incident; its cluster stays in scope for reads. Each rule sets one or more of cluster ({"projectId","location","clusterName"}, clusterName required), namespace, reason (the event's or its canonical reason), kind, and name (a trailing "*" is a prefix match); a rule matches when every part it sets matches. Empty = none.`)
	fs.StringVar(&f.alertExcludeFile, "alert-exclude-file", "", "File holding the --alert-exclude JSON, read at startup and again every --profiles-rescan; a change applies to the events decided after it is read, and a malformed or unreadable change leaves the rules in force. Not set with --alert-exclude. Empty = no file.")

	// Dedup.
	fs.DurationVar(&f.dedupWindow, "dedup-window", 5*time.Minute, "Rolling window for (uid,reason) dedup.")
	fs.StringVar(&f.dedupPersist, "dedup-persist", "", "Optional path to persist dedup cache across sidecar restart.")
	fs.IntVar(&f.unhealthyMinCount, "unhealthy-min-count", 3, "Require this many consecutive Unhealthy events before firing.")
	fs.IntVar(&f.backoffMinCount, "backoff-min-count", 3, "Require this many consecutive crash-loop (BackOff/CrashLoopBackOff) events before firing. Suppresses startup races that resolve on their own. 1, with --settle=0, = fire on the first event.")
	fs.IntVar(&f.imagePullTransientMinCount, "imagepull-transient-min-count", 3, "Require this many consecutive image-pull failures before firing, when the error looks self-clearing (registry 429/5xx, timeouts). Terminal causes such as a bad tag, and any cause the classifier does not recognize, always fire on the first event. 1 = fire on the first event.")
	fs.IntVar(&f.failedSchedulingMinCount, "failedscheduling-min-count", defaultFailedSchedulingMinCount, "Require this many consecutive FailedScheduling events before firing, when cluster-autoscaler has recorded no verdict on the pod. A NotTriggerScaleUp on the pod fires at any count; a TriggeredScaleUp holds at any count for --scaleup-hold. Both need their reason in --reason. 1, with --failedscheduling-min-span=0, = fire on the first event.")
	fs.DurationVar(&f.failedSchedulingMinSpan, "failedscheduling-min-span", defaultFailedSchedulingMinSpan, "How long a FailedScheduling with no cluster-autoscaler verdict has to have lasted, by the event's own first and last sighting, before it fires, on top of --failedscheduling-min-count. Holds the burst a node scale-down drives the count through for a pod placed seconds later. 0 = off.")
	fs.DurationVar(&f.scaleUpHold, "scaleup-hold", defaultScaleUpHold, "How long a TriggeredScaleUp on a pod holds its FailedScheduling events, measured from the pod's first TriggeredScaleUp to the FailedScheduling's own last sighting, so the autoscaler's retries do not extend it. Past it the FailedScheduling is forwarded without the count or span thresholds. Cluster-autoscaler's default node-provision timeout.")
	fs.DurationVar(&f.settle, "settle", defaultSettle, "How long a failure in the settle family (the crash-loop family, FailedMount, Unhealthy, a Failed saying \"host IP unknown\" or that a deleted pod's etc-hosts is missing; the reasons kubelet re-emits while they last; and Config Connector's DependencyNotReady and Unmanaged) has to have lasted, by the event's own first and last sighting, before it is forwarded; a failure that clears inside it is not forwarded, and a repeat blip on the same event object is measured from its own start while the in-process memo remembers the first. Applied after the count thresholds, never to OOMKilled, the image-pull family or FailedScheduling. 0 = off.")
	fs.DurationVar(&f.quietAfter, "quiet-after", defaultQuietAfter, "How long after its last sighting an incident whose alert went out is reported quiet: the daemon gets one k8s-event-followup inject for it, which it posts into the alert's thread and onto its card (the card alone where no thread is routed). Silence is read off the events alone; no object is read back. 0 = off.")
	fs.BoolVar(&f.autopilotScaleToZeroHold, "autopilot-scale-to-zero-hold", true, "Hold FailedScheduling saying 'no nodes available to schedule pods' on an Autopilot cluster with no cluster-autoscaler verdict on the pod: an Autopilot cluster with no user workloads scales to zero and leaves GKE's own system pods Pending by design. =false reports them, on the count backstop as before. Zero nodes on a GKE Standard cluster is a fault and still fires. Requires both TriggeredScaleUp and NotTriggerScaleUp in --reason, without which no verdict can be recorded and 'no verdict' would not distinguish an abandoned pod from a declined one; the hold turns itself off and logs when either is missing, which includes the shipped --reason default.")

	// Kubernetes client.
	fs.BoolVar(&f.inCluster, "in-cluster", false, "Use in-cluster service account credentials. Auto-detected inside a pod.")
	fs.StringVar(&f.kubeconfig, "kubeconfig", "", "Explicit kubeconfig path (single cluster). Used outside a pod.")
	fs.StringVar(&f.profilesDir, "profiles-dir", "", "Hermes profiles directory (normally /opt/data/profiles). Enables multi-cluster fan-in: every Cluster Agent profile found becomes a watched cluster, addressed by asking the GKE API about that profile's cluster_identity. Combines with --in-cluster / --kubeconfig, which add one directly-reachable cluster on top; that combination also requires --cluster-name to name it.")
	fs.StringVar(&f.scopeFile, "scope-file", "", "Path to the operator-rendered scope.json ConfigMap file (e.g. /etc/kube-agents/scope/scope.json). Must be set together with --resolved-scope-file and --scope-clusters-file to enable scope ConfigMap cluster discovery.")
	fs.StringVar(&f.resolvedScopeFile, "resolved-scope-file", "", "Path to the scope publisher's resolved-scope.json ConfigMap file (e.g. /etc/kube-agents-resolved/resolved-scope.json). Must be set together with --scope-file and --scope-clusters-file.")
	fs.StringVar(&f.scopeClustersFile, "scope-clusters-file", "", "Path to the scope publisher's gzipped scope-clusters.json.gz ConfigMap file (e.g. /etc/kube-agents-scope-clusters/scope-clusters.json.gz). Must be set together with --scope-file and --resolved-scope-file.")
	fs.StringVar(&f.managementProject, "management-project", "", "Optional management project ID for scope evaluation (always in scope and exempt from exclude.projects) and, with --cluster-location and --cluster-name, exact direct-cluster identity matching.")
	fs.StringVar(&f.clusterLocation, "cluster-location", "", "Optional GKE location (region or zone) of the directly-watched cluster. Requires --management-project and --cluster-name.")
	fs.DurationVar(&f.profilesRescan, "profiles-rescan", defaultProfilesRescan, "How often --profiles-dir and the scope ConfigMap files are read again after startup. A cluster added since the last read starts a watcher, one skipped on an earlier read (a GKE lookup refused with 429 or 5xx) is tried again, and one removed or excluded stops its watcher and snapshots its dedup cache. --alert-exclude-file is read again on the same interval. 0 = read once, at startup.")
	fs.IntVar(&f.initialListConcurrency, "initial-list-concurrency", defaultInitialListConcurrency, "How many clusters may receive their initial Event state at once: the reflector's first list (every page of it, on a control plane without watch-list), or the initial events of its watch-list stream, and the relist after a 410 or a hold. Bounds the startup burst a fleet of large clusters makes on this container's memory; the rest wait their turn. 0 = no bound.")
	fs.StringVar(&f.clusterName, "cluster-name", "", "Human-readable cluster name included in every inject payload (required in single-cluster mode and when combining --in-cluster or --kubeconfig with --profiles-dir or scope ConfigMap discovery).")

	// Operational.
	fs.StringVar(&f.logLevel, "log-level", "info", "One of: debug, info, warn, error.")
	fs.BoolVar(&f.dryRun, "dry-run", false, "Print inject payloads to stdout without calling the daemon.")
	fs.StringVar(&f.metricsAddr, "metrics-addr", "", "Prometheus /metrics + /healthz listener address (host:port). Empty = disabled.")
	fs.StringVar(&f.dataVolume, "data-volume", "", "Path on the agent's data volume (normally /opt/data). When set, /metrics also exports the volume's size and free space, read at each scrape. Empty = not exported.")
	fs.DurationVar(&f.snapshotInterval, "snapshot-interval", 30*time.Second, "How often to persist the dedup cache when --dedup-persist is set. 0 = only on shutdown.")
	fs.StringVar(&f.gatewayURL, "gateway-url", "", "Base URL of the agent gateway the daemon starts triage turns on. When set, events are not watched until it answers or --gateway-wait passes. Empty = do not wait.")
	fs.DurationVar(&f.gatewayWait, "gateway-wait", defaultGatewayWait, "Longest time to wait for --gateway-url to answer before watching events anyway.")
	fs.DurationVar(&f.fleetShapeInterval, "fleet-shape-interval", defaultFleetShapeInterval, "How often the fleet's shape is measured and published as the k8s_event_watcher_fleet_* gauges: every watched cluster's node count from its GKE description, and its pods, Deployments, StatefulSets, DaemonSets and CronJobs counted as one-item metadata-only lists (limit=1, Accept PartialObjectMetadataList) plus the server's remainingItemCount. Eight clusters at a time, 5s per call. 0 = off (the gauges stay at 0).")
	fs.DurationVar(&f.cccWatchInterval, "ccc-watch-interval", defaultCCCWatchInterval, "How often to poll Cloud Monitoring for sustained GKE ComputeClass unable_to_provision pending-pod stockouts (cccwatch.go) when enabled via --ccc-watch-config-file. 0 = off.")
	fs.StringVar(&f.cccWatchConfigFile, "ccc-watch-config-file", "", "Path to the hot-reloaded ccc-watch.json config file written by the operator. Missing, empty, or malformed files default to disabled (off).")
	fs.StringVar(&f.holdFile, "hold-file", "", "Path to the hot-reloaded hold.json file (<agent>-hold ConfigMap) written by the operator. When set, held clusters and spec.hold.all are skipped without ticking recovery, and an unreadable or malformed file fails closed.")

	if err := fs.Parse(args); err != nil {
		return nil, err
	}
	return f, nil
}

// filterThresholds maps the parsed flags onto the filter's threshold group. A
// method rather than a literal at the one call site because of the sign flip
// it carries: --autopilot-scale-to-zero-hold reads positively and the group's
// field negatively (filterThresholds explains why), and a stray edit to that
// one "!" ships a binary with the hold off by default — the exact behaviour
// the hold exists to prevent, and invisible, since every other test builds its
// own filterThresholds and would stay green. Inlined at the call site that
// negation sat inside realMain, which no test calls; here it is the unit
// TestFlagsFilterThresholds covers.
func (f *flags) filterThresholds() filterThresholds {
	return filterThresholds{
		unhealthyMinCount:               f.unhealthyMinCount,
		backoffMinCount:                 f.backoffMinCount,
		imagePullTransientMinCount:      f.imagePullTransientMinCount,
		failedSchedulingMinCount:        f.failedSchedulingMinCount,
		failedSchedulingMinSpan:         offThreshold(f.failedSchedulingMinSpan),
		scaleUpHold:                     f.scaleUpHold,
		disableAutopilotScaleToZeroHold: !f.autopilotScaleToZeroHold,
		settle:                          offThreshold(f.settle),
	}
}

// settleClearedTTL is how long the settle memo keeps a cleared key's
// tombstone: the dedup window, past which a repeat is a new incident anyway,
// but never less than settleClearedFloor, the API server's default event
// TTL, inside which kubelet's recorder still holds the blip's event object
// and a repeat arrives with the old first sighting. The binary's own 5m
// window default would otherwise forget a blip twelve minutes after it
// cleared and forward its repeat at once.
func settleClearedTTL(dedupWindow time.Duration) time.Duration {
	if dedupWindow > settleClearedFloor {
		return dedupWindow
	}
	return settleClearedFloor
}

// offThreshold turns a duration flag's reading into the config's, for
// --settle and --failedscheduling-min-span: on the flag 0 is off and the
// default is the flag's own; in filterThresholds 0 is the default, as it is
// for every count, so off travels as a negative.
func offThreshold(flagValue time.Duration) time.Duration {
	if flagValue == 0 {
		return -1
	}
	return flagValue
}

// validate checks for invalid or missing flag combinations before starting services.
func (f *flags) validate() error {
	if !f.dryRun && f.daemonURL == "" {
		return errors.New("--daemon-url is required (unless --dry-run)")
	}
	if !f.dryRun && f.tokenEnv == "" {
		return errors.New("--token-env is required (unless --dry-run)")
	}
	if strings.HasSuffix(f.daemonURL, "/") {
		return fmt.Errorf("--daemon-url must not end with '/' (got %q)", f.daemonURL)
	}
	switch f.mode {
	case "per-incident":
		// --owner only ever becomes the X-Asserted-Caller header on requests
		// to the daemon. --dry-run makes none, so it is not required there.
		// Note this is the only check --dry-run exempts: everything below
		// still applies, since bad flag combinations are worth catching in a
		// dry run too — a dry run is where they are most likely to be tripped.
		if !f.dryRun && f.owner == "" {
			return errors.New("--owner is required in per-incident mode (must match a proxy identity in the daemon config)")
		}
	case "shared":
		if f.targetSession == "" {
			return errors.New("--target-session is required in shared mode")
		}
		if !sessionIDPattern.MatchString(f.targetSession) {
			return fmt.Errorf("--target-session %q is not a session id the daemon issues (%s)", f.targetSession, sessionIDPattern)
		}
	default:
		return fmt.Errorf("--mode must be per-incident or shared (got %q)", f.mode)
	}
	if f.dedupWindow <= 0 {
		return errors.New("--dedup-window must be > 0")
	}
	if f.snapshotInterval < 0 {
		return errors.New("--snapshot-interval must be >= 0")
	}
	if f.settle < 0 {
		return errors.New("--settle must be >= 0 (0 = off)")
	}
	if f.failedSchedulingMinSpan < 0 {
		return errors.New("--failedscheduling-min-span must be >= 0 (0 = off)")
	}
	if f.quietAfter < 0 {
		return errors.New("--quiet-after must be >= 0 (0 = off)")
	}
	if f.gatewayURL != "" && f.gatewayWait <= 0 {
		return errors.New("--gateway-wait must be > 0 when --gateway-url is set")
	}
	if f.profilesRescan < 0 {
		return errors.New("--profiles-rescan must be >= 0 (0 = read the directory once)")
	}
	if f.alertExclude != "" && f.alertExcludeFile != "" {
		return errors.New("set --alert-exclude or --alert-exclude-file, not both")
	}
	if f.initialListConcurrency < 0 {
		return errors.New("--initial-list-concurrency must be >= 0 (0 = no bound)")
	}
	if f.fleetShapeInterval < 0 {
		return errors.New("--fleet-shape-interval must be >= 0 (0 = off)")
	}
	if f.cccWatchInterval < 0 {
		return errors.New("--ccc-watch-interval must be >= 0 (0 = off)")
	}
	if strings.HasSuffix(f.gatewayURL, "/") {
		return fmt.Errorf("--gateway-url must not end with '/' (got %q)", f.gatewayURL)
	}
	// Checked here because a URL the probe cannot use fails every attempt the
	// way a gateway that is not up yet does, and would hold the informers for
	// the whole wait.
	if f.gatewayURL != "" {
		if u, err := url.Parse(f.gatewayURL); err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
			return fmt.Errorf("--gateway-url must be an http:// or https:// URL with a host (got %q)", f.gatewayURL)
		}
	}
	// Scope ConfigMap discovery flags must be supplied as a complete triple or
	// all left empty, so a partial mount never silently degrades to no scope.
	scopeSet := 0
	for _, v := range []string{f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile} {
		if v != "" {
			scopeSet++
		}
	}
	if scopeSet > 0 && scopeSet < 3 {
		return errors.New("--scope-file, --resolved-scope-file, and --scope-clusters-file must all be set together")
	}
	if f.clusterLocation != "" {
		if f.managementProject == "" {
			return errors.New("--cluster-location requires --management-project")
		}
		if f.clusterName == "" {
			return errors.New("--cluster-location requires --cluster-name")
		}
	}

	// Cluster sources are additive, not exclusive: --profiles-dir and/or the
	// scope ConfigMaps contribute remote clusters, and --in-cluster /
	// --kubeconfig contributes one directly-reachable cluster on top.
	//
	// The one thing the combination needs is a name for that direct cluster:
	// discovered clusters are named by their identity, so an unnamed peer
	// alongside them would report an empty cluster label on every payload and
	// metric.
	if f.profilesDir != "" && (f.inCluster || f.kubeconfig != "") && f.clusterName == "" {
		return errors.New("--cluster-name is required when combining --profiles-dir with --in-cluster or --kubeconfig (it names the directly-watched cluster; profile clusters are named by their cluster_identity)")
	}
	if f.scopeEnabled() && (f.inCluster || f.kubeconfig != "") && f.clusterName == "" {
		return errors.New("--cluster-name is required when combining --scope-file with --in-cluster or --kubeconfig (it names the directly-watched cluster)")
	}
	// With neither profiles nor scope ConfigMaps there is no discovered
	// identity to fall back on, so the name is the only source of cluster
	// identity the watcher has.
	if !f.multiClusterEnabled() && f.clusterName == "" {
		return errors.New("--cluster-name is required (it labels every inject payload and metric series)")
	}
	return nil
}

func (f *flags) scopeEnabled() bool {
	return f.scopeReader != nil || (f.scopeFile != "" && f.resolvedScopeFile != "" && f.scopeClustersFile != "")
}

func (f *flags) resolvedScopeReader() clusterprofiles.ScopeReader {
	if f == nil {
		return nil
	}
	if f.scopeReader != nil {
		return f.scopeReader
	}
	if f.scopeFile != "" && f.resolvedScopeFile != "" && f.scopeClustersFile != "" {
		return clusterprofiles.NewFileScopeReader(f.scopeFiles(scopeClock))
	}
	return nil
}

func (f *flags) multiClusterEnabled() bool {
	return f.profilesDir != "" || f.scopeEnabled()
}

func (f *flags) hasExplicitDirectIdentity() bool {
	return f.managementProject != "" && !isAllDigits(f.managementProject) && f.clusterLocation != "" && f.clusterName != ""
}

// isAllDigits reports whether s is a numeric project number (all ASCII digits).
// spec.harness.projectId accepts project numbers, whereas cluster_identity and
// scope-clusters.json.gz carry project IDs, so a project number must not be
// stamped as ProjectID or used for exact-triple direct matching.
func isAllDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func (f *flags) directTriple() clusterprofiles.Identity {
	return clusterprofiles.Identity{
		Project:  f.managementProject,
		Location: f.clusterLocation,
		Cluster:  f.clusterName,
	}
}

func (f *flags) scopeFiles(now func() time.Time) clusterprofiles.ScopeFiles {
	return clusterprofiles.ScopeFiles{
		ScopeFile:         f.scopeFile,
		ResolvedScopeFile: f.resolvedScopeFile,
		ScopeClustersFile: f.scopeClustersFile,
		ManagementProject: f.managementProject,
		Now:               now,
	}
}

// splitCSV parses a comma-separated string slice, trimming whitespace and ignoring empty items.
func splitCSV(s string) []string {
	if s == "" {
		return nil
	}
	parts := strings.Split(s, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p != "" {
			out = append(out, p)
		}
	}
	return out
}

// buildKubeClient creates a Kubernetes client interface, prioritizing explicit
// kubeconfig flags, then in-cluster settings, and falling back to default contexts.
func buildKubeClient(f *flags) (clusterClient, error) {
	var (
		cfg *rest.Config
		err error
	)
	switch {
	case f.kubeconfig != "":
		if _, statErr := os.Stat(f.kubeconfig); statErr == nil {
			cfg, err = clientcmd.BuildConfigFromFlags("", f.kubeconfig)
			if err != nil {
				return nil, fmt.Errorf("kubeconfig %s: %w", f.kubeconfig, err)
			}
			break
		} else if !errors.Is(statErr, os.ErrNotExist) {
			return nil, fmt.Errorf("kubeconfig %s stat: %w", f.kubeconfig, statErr)
		}
		// Fallback to in-cluster config if explicit kubeconfig file does not exist
		log.Printf("kubeconfig file %s not found, falling back to in-cluster config", f.kubeconfig)
		fallthrough
	case f.inCluster || os.Getenv("KUBERNETES_SERVICE_HOST") != "":
		cfg, err = rest.InClusterConfig()
		if err != nil {
			return nil, fmt.Errorf("in-cluster config: %w", err)
		}
	default:
		// Fallback to default kubeconfig search (KUBECONFIG env,
		// then $HOME/.kube/config). Fine for local dev; a real
		// deployment always sets --in-cluster or --kubeconfig.
		loader := clientcmd.NewDefaultClientConfigLoadingRules()
		cfg, err = clientcmd.NewNonInteractiveDeferredLoadingClientConfig(loader, &clientcmd.ConfigOverrides{}).ClientConfig()
		if err != nil {
			return nil, fmt.Errorf("default kubeconfig: %w", err)
		}
	}
	return newClusterClient(cfg)
}

// preferProtobuf makes cfg ask for protobuf and fall back to JSON, which is
// what client-go's typed Event client already asks for when cfg names no
// content type; setting it pins that against a config that does. Done here,
// in the one binary whose traffic is dominated by the Event list, rather than
// in clusterprofiles: the drift detector builds a dynamic client from the same
// configs, and the unstructured types it reads carry no protobuf. The
// credential proxy forwards the Accept header on its Kubernetes route, so the
// negotiation reaches the control plane through it unchanged.
func preferProtobuf(cfg *rest.Config) {
	cfg.ContentType = wireContentType
	cfg.AcceptContentTypes = wireAcceptContentTypes
}

// coreV1Client is the CoreV1-only subset of kubernetes.Interface needed by
// callers that only access CoreV1 resources (such as ownerResolver,
// fleet-shape count lists, and the non-pooled Events watch client).
type coreV1Client interface {
	CoreV1() corev1.CoreV1Interface
}

// clusterClient is the narrow subset of kubernetes.Interface that
// k8s-event-watcher calls on a cluster's list and preflight client. Narrowing
// the type makes any call to an unimplemented API group a compile-time error
// rather than a nil-interface panic at runtime. Both *kubernetes.Clientset and
// *fake.Clientset satisfy it.
type clusterClient interface {
	coreV1Client
	AuthorizationV1() authorizationv1.AuthorizationV1Interface
	AuthenticationV1() authenticationv1.AuthenticationV1Interface
}

// newClusterClient builds the minimal client (see minimalKubeClient) every
// watched cluster is read with, from a config preferring protobuf (see
// preferProtobuf).
func newClusterClient(cfg *rest.Config) (clusterClient, error) {
	client, _, err := newClusterClients(cfg)
	return client, err
}

type sharedHTTPClientKey struct {
	transport       *http.Transport
	bearerTokenFile string
	userAgent       string
	timeout         time.Duration
}

var (
	sharedHTTPClientsMu sync.Mutex
	sharedHTTPClients   = make(map[sharedHTTPClientKey]*http.Client)
)

// canShareClusterHTTPClient reports whether cfg carries no per-cluster TLS,
// CA, client certificate, static or plugin authentication, impersonation,
// proxy, dialer, compression, or transport-wrapping configuration, so its
// *http.Client can be reused safely across clusters that differ only in Host
// (such as clusters addressed through the credential broker with the same
// projected token file).
//
// Implemented as a fail-closed allowlist over rest.Config: only fields ignored
// by rest.HTTPClientFor or explicitly keyed/verified by sharedClusterHTTPClient
// are cleared, and every remaining field must be its zero value. If a future
// client-go upgrade adds a new TLS, credential, or transport field to
// rest.Config, any config populating it automatically falls back to an isolated
// client.
func canShareClusterHTTPClient(cfg *rest.Config) bool {
	if cfg == nil {
		return false
	}
	stripped := *cfg
	stripped.Host = ""
	stripped.APIPath = ""
	stripped.ContentConfig = rest.ContentConfig{}
	stripped.BearerTokenFile = ""
	stripped.UserAgent = ""
	stripped.Transport = nil
	stripped.QPS = 0
	stripped.Burst = 0
	stripped.RateLimiter = nil
	stripped.WarningHandler = nil
	stripped.WarningHandlerWithContext = nil
	stripped.Timeout = 0
	return reflect.ValueOf(stripped).IsZero()
}

// sharedClusterHTTPClient returns a cached *http.Client for qualifying configs
// whose Transport is either nil (http.DefaultTransport) or the process-wide
// shared watch transport derived from the current http.DefaultTransport. Any
// config with custom TLS, auth, transport, or a swapped non-*http.Transport
// DefaultTransport bypasses the cache and calls rest.HTTPClientFor directly.
func sharedClusterHTTPClient(cfg *rest.Config) (*http.Client, error) {
	if !canShareClusterHTTPClient(cfg) {
		return rest.HTTPClientFor(cfg)
	}
	base, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		return rest.HTTPClientFor(cfg)
	}
	transport := base
	if cfg.Transport != nil {
		watchTr, matched := matchSharedWatchTransport(cfg.Transport, base)
		if !matched {
			return rest.HTTPClientFor(cfg)
		}
		transport = watchTr
	}
	key := sharedHTTPClientKey{
		transport:       transport,
		bearerTokenFile: cfg.BearerTokenFile,
		userAgent:       cfg.UserAgent,
		timeout:         cfg.Timeout,
	}
	sharedHTTPClientsMu.Lock()
	if c, ok := sharedHTTPClients[key]; ok {
		sharedHTTPClientsMu.Unlock()
		return c, nil
	}
	sharedHTTPClientsMu.Unlock()

	// Build against the captured transport pointer so a concurrent swap of
	// http.DefaultTransport between key construction and rest.HTTPClientFor
	// cannot populate key with a client bound to a different transport.
	buildCfg := *cfg
	buildCfg.Transport = transport
	c, err := rest.HTTPClientFor(&buildCfg)
	if err != nil {
		return nil, err
	}
	sharedHTTPClientsMu.Lock()
	if existing, ok := sharedHTTPClients[key]; ok {
		sharedHTTPClientsMu.Unlock()
		return existing, nil
	}
	if len(sharedHTTPClients) >= maxSharedHTTPClients {
		clear(sharedHTTPClients)
	}
	sharedHTTPClients[key] = c
	sharedHTTPClientsMu.Unlock()
	return c, nil
}

// minimalKubeClient implements clusterClient with only the API groups
// k8s-event-watcher uses: CoreV1 in steady state, plus on-demand
// AuthorizationV1 and AuthenticationV1 for startup preflight checks so unused
// API-group RESTClients are not retained across large fleets in live heap.
type minimalKubeClient struct {
	coreV1     *corev1.CoreV1Client
	cfg        *rest.Config
	httpClient *http.Client
}

func (c *minimalKubeClient) CoreV1() corev1.CoreV1Interface {
	return c.coreV1
}

func (c *minimalKubeClient) AuthorizationV1() authorizationv1.AuthorizationV1Interface {
	client, err := authorizationv1.NewForConfigAndClient(c.cfg, c.httpClient)
	if err != nil {
		return authorizationv1.New(nil)
	}
	return client
}

func (c *minimalKubeClient) AuthenticationV1() authenticationv1.AuthenticationV1Interface {
	client, err := authenticationv1.NewForConfigAndClient(c.cfg, c.httpClient)
	if err != nil {
		return authenticationv1.New(nil)
	}
	return client
}

// watchKubeClient implements coreV1Client for the non-pooled Events watch
// client (see watchConfig), retaining no rest.Config copy.
type watchKubeClient struct {
	coreV1 *corev1.CoreV1Client
}

func (c *watchKubeClient) CoreV1() corev1.CoreV1Interface {
	return c.coreV1
}

func newMinimalKubeClient(cfg *rest.Config) (*minimalKubeClient, error) {
	httpClient, err := sharedClusterHTTPClient(cfg)
	if err != nil {
		return nil, err
	}
	coreClient, err := corev1.NewForConfigAndClient(cfg, httpClient)
	if err != nil {
		return nil, err
	}
	return &minimalKubeClient{
		coreV1:     coreClient,
		cfg:        cfg,
		httpClient: httpClient,
	}, nil
}

func newWatchKubeClient(cfg *rest.Config) (*watchKubeClient, error) {
	httpClient, err := sharedClusterHTTPClient(cfg)
	if err != nil {
		return nil, err
	}
	coreClient, err := corev1.NewForConfigAndClient(cfg, httpClient)
	if err != nil {
		return nil, err
	}
	return &watchKubeClient{coreV1: coreClient}, nil
}

// newClusterClients is newClusterClient plus the client the Events watch is
// opened with, whose connections are never reused (see watchConfig). Where cfg
// doesn't qualify for that, the second is the first.
func newClusterClients(cfg *rest.Config) (client clusterClient, watchClient coreV1Client, err error) {
	preferProtobuf(cfg)
	baseCfg := rest.CopyConfig(cfg)
	if baseCfg.UserAgent == "" {
		baseCfg.UserAgent = rest.DefaultKubernetesUserAgent()
	}
	// Derive watchCfg before populating baseCfg.RateLimiter so the watch client
	// keeps its own client-go rate limiter and never queues behind list pages.
	watchCfg, separate := watchConfig(baseCfg)

	if baseCfg.RateLimiter == nil && baseCfg.QPS >= 0 {
		if baseCfg.QPS > 0 && baseCfg.Burst <= 0 {
			return nil, nil, fmt.Errorf("kubernetes client: burst is required to be greater than 0 when RateLimiter is not set and QPS is set to greater than 0")
		}
		qps := baseCfg.QPS
		if qps == 0 {
			qps = rest.DefaultQPS
		}
		burst := baseCfg.Burst
		if burst == 0 {
			burst = rest.DefaultBurst
		}
		if burst <= 0 {
			return nil, nil, fmt.Errorf("kubernetes client: burst must be greater than 0 when RateLimiter is not set")
		}
		baseCfg.RateLimiter = flowcontrol.NewTokenBucketRateLimiter(qps, burst)
	}
	minClient, err := newMinimalKubeClient(baseCfg)
	if err != nil {
		return nil, nil, fmt.Errorf("kubernetes client: %w", err)
	}
	if !separate {
		return minClient, minClient, nil
	}
	minWatchClient, err := newWatchKubeClient(watchCfg)
	if err != nil {
		return nil, nil, fmt.Errorf("kubernetes watch client: %w", err)
	}
	return minClient, minWatchClient, nil
}

// targetCluster is one cluster the watcher should monitor, discovered from a
// Cluster Agent profile on the shared PVC.
type targetCluster struct {
	// Name, ProjectID and Location come from the profile's cluster_identity
	// block, which the Platform Agent writes as machine-readable metadata.
	// Deliberately not derived from the profile directory name: that name is
	// sanitized and hash-truncated past 63 chars, so it is lossy.
	Name      string
	ProjectID string
	Location  string
	// Profile is the directory name. Unique by construction — the Python side
	// derives it from the whole triple — so it doubles as the per-cluster
	// filename for dedup snapshots, where the bare name would collide.
	Profile string
	// Source is the profile or scope key the direct entry was absorbed from,
	// set by buildWatchSet at boot and by clusterSet.restartDirect on a rescan,
	// and empty on every other entry. clusterSet records it as the owner of
	// the direct cluster's identity, so a later copy of that profile is
	// reported against the one that was absorbed rather than the first in
	// directory order, which boot need not have chosen (a refused describe
	// skips it). SourceFromScope records whether Source came from scope
	// ConfigMap discovery rather than --profiles-dir.
	Source          string
	SourceFromScope bool
	Client          clusterClient
	// WatchClient is the client the Events watch is opened with: Client's
	// twin with no pooled connections where Client shares the process's
	// default transport (see watchConfig), else Client itself. Nil means
	// Client, which is what a test's fake and the direct cluster leave.
	WatchClient coreV1Client
	// Autopilot says this is a GKE Autopilot cluster, read off the describe
	// call discovery already makes (clusterprofiles.Cluster.Autopilot). The
	// FailedScheduling gate is the only reader: an Autopilot cluster with no
	// user workloads scales itself to zero nodes, which looks from inside
	// exactly like a Standard cluster whose nodes have gone, and means the
	// opposite thing.
	//
	// The direct --in-cluster/--kubeconfig cluster has no cluster_identity of
	// its own and so no describe behind it. Where a profile covers that same
	// cluster — the ordinary install — buildWatchSet carries the bit over from
	// the profile it absorbs, so only an uncovered direct cluster reads false.
	// Uncovered and --in-cluster is fail-open and costs nothing: the agent's
	// own pod runs there, so the cluster always has a node and can never emit
	// the message the gate reads. Uncovered and --kubeconfig can be any
	// cluster at all, including an Autopilot one at zero nodes, where the hold
	// would then not apply; that combination is not a deployed path, since the
	// entrypoint passes --in-cluster with --profiles-dir.
	Autopilot bool
	// FromScope records explicitly that this entry was discovered from the
	// scope ConfigMaps (discoverScopeClustersWanting) rather than from
	// --profiles-dir. Watch lifecycle rules, dedup snapshot pairing, and
	// duplicate-owner checks read this provenance directly instead of
	// inferring it from Profile's string prefix.
	FromScope bool
	// ScopeBacked records that the scope ConfigMaps positively listed this
	// cluster at boot (or that it was discovered from scope ConfigMaps), so
	// dual-source rescans distinguish scope-backed clusters from profile-only
	// clusters when a profile directory is deleted.
	ScopeBacked bool
}

// identity names this cluster in logs and in the startup line, in the form
// that tells two clusters apart. A GKE cluster name is unique only within a
// project and location, so a fleet can legitimately run "prod" in us-central1
// and "prod" in europe-west1, and a line naming only "prod" says nothing about
// which one it means.
//
// Not the deduplication key, despite the matching format: profile clusters are
// deduplicated inside clusterprofiles.Discover, on Identity.String(), before
// they ever become a targetCluster. Changing the format here changes what the
// logs say and nothing else.
//
// ProjectID and Location are empty for the direct --in-cluster/--kubeconfig
// cluster, which has no cluster_identity to read; the bare name still
// distinguishes it from the profile clusters.
func (tc targetCluster) identity() string {
	return tc.ProjectID + "/" + tc.Location + "/" + tc.Name
}

// discovery is the profile scan discoverClusterProfiles runs. Its zero value
// reaches the real GKE API with this pod's own credentials, or through the
// credential proxy when clusterprofiles.BrokerFromEnv names one; the tests replace
// its Describe and TokenSource fields so the scan needs neither.
var discovery clusterprofiles.Discoverer

// scopeClock is the clock buildWatchSet uses when validating scope ConfigMaps;
// nil uses time.Now. Replaced only in tests.
var scopeClock func() time.Time

// isReservedProfileName reports whether name is reserved by the watcher itself
// (directProfile always, and the ScopeProfilePrefix namespace when scope
// discovery is enabled) and therefore cannot be admitted from --profiles-dir.
func isReservedProfileName(name string, reserveScopePrefix bool) bool {
	return name == directProfile || (reserveScopePrefix && strings.HasPrefix(name, clusterprofiles.ScopeProfilePrefix))
}

// validateProfileName returns a Discoverer.ValidateProfile check that rejects
// reserved profile directory names before Want, duplicate tracking, or GKE
// describe runs.
func validateProfileName(reserveScopePrefix bool) func(string) error {
	return func(profile string) error {
		if profile == directProfile {
			return fmt.Errorf("the profile directory name %q is reserved for the directly reached cluster; rename the profile", directProfile)
		}
		if reserveScopePrefix && strings.HasPrefix(profile, clusterprofiles.ScopeProfilePrefix) {
			return fmt.Errorf("the profile directory name %q uses the reserved %q prefix for scope-discovered clusters; rename the profile", profile, clusterprofiles.ScopeProfilePrefix)
		}
		return nil
	}
}

func buildTargetCluster(c clusterprofiles.Cluster) (targetCluster, error) {
	// Defense-in-depth alongside Discoverer.ValidateProfile: the running set
	// is keyed by profile and the direct entry's key is directProfile, so a
	// profile directory of that name would share the key, and the snapshot
	// file, with the direct cluster.
	if err := validateProfileName(false)(c.Profile); err != nil {
		return targetCluster{}, err
	}
	client, watchClient, err := newClusterClients(c.Config)
	if err != nil {
		return targetCluster{}, err
	}
	return targetCluster{
		Name:        c.Identity.Cluster,
		ProjectID:   c.Identity.Project,
		Location:    c.Identity.Location,
		Profile:     c.Profile,
		Client:      client,
		WatchClient: watchClient,
		Autopilot:   c.Autopilot,
	}, nil
}

func buildProfileTargetCluster(reserveScopePrefix bool) func(clusterprofiles.Cluster) (targetCluster, error) {
	validate := validateProfileName(reserveScopePrefix)
	return func(c clusterprofiles.Cluster) (targetCluster, error) {
		// Defense-in-depth alongside Discoverer.ValidateProfile: when scope
		// discovery is enabled, synthetic scope- keys share the running set
		// and dedup snapshot namespace with --profiles-dir.
		if err := validate(c.Profile); err != nil {
			return targetCluster{}, err
		}
		return buildTargetCluster(c)
	}
}

func buildScopeTargetCluster(c clusterprofiles.Cluster) (targetCluster, error) {
	tc, err := buildTargetCluster(c)
	if err != nil {
		return targetCluster{}, err
	}
	tc.FromScope = true
	tc.ScopeBacked = true
	return tc, nil
}

// discoverClusterProfiles scans a Hermes profiles directory (normally
// /opt/data/profiles) and returns one targetCluster per Cluster Agent profile
// found. clusterprofiles.DiscoverAndBuild does the scanning, the addressing and
// the failure policy — read its doc comment for which failures are fatal — and
// this function adds the two things that are the watcher's rather than the
// package's: an informer-backed Kubernetes client per cluster, and a
// clusterDiscoveryErrors{profile} increment per skip.
//
// A profile that looks like a cluster profile but fails to load is skipped, not
// fatal. Dropping one cluster is bad; the alternative is worse, because these
// errors would propagate out of buildWatchSet before it has even built the
// direct client, so a single unparseable config.yaml would stop the watcher
// monitoring anything at all — including the management cluster, whose client
// would have been fine. Every skip, the unreadable directory included under
// clusterprofiles.NoProfile, increments clusterDiscoveryErrors{profile}, so
// "this cluster is not being watched" stays visible and alertable without
// being fatal.
func discoverClusterProfiles(ctx context.Context, dir string, m *metrics) ([]targetCluster, error) {
	return discoverClusterProfilesWanting(ctx, dir, m, false, nil)
}

// discoverClusterProfilesWanting is discoverClusterProfiles with a Want: the
// rescan (reconcileProfiles / reconcileWatchSet) passes one that excludes every
// cluster already watched, so a profile it has already turned into a watcher
// costs no describe on the next read and is never started twice. nil wants
// every cluster, which is the boot scan. When reserveScopePrefix is true
// (scope discovery enabled), profile directories starting with
// ScopeProfilePrefix are skipped like directProfile so they cannot collide
// with synthetic scope keys or snapshot filenames.
func discoverClusterProfilesWanting(ctx context.Context, dir string, m *metrics, reserveScopePrefix bool, want func(clusterprofiles.Identity) bool) ([]targetCluster, error) {
	d := discovery
	d.ValidateProfile = validateProfileName(reserveScopePrefix)
	d.Want = want
	scan, err := clusterprofiles.DiscoverAndBuild(ctx, d, dir, clusterprofiles.ScanOptions{
		Component:   componentName,
		Consequence: skipConsequence,
		OnSkip: func(profile string, _ error) {
			m.clusterDiscoveryErrors.WithLabelValues(profile).Inc()
		},
	}, buildProfileTargetCluster(reserveScopePrefix))
	if err != nil {
		return nil, err
	}
	return scan.Built, nil
}

// discoverScopeClustersWanting turns validated scope ConfigMap cluster
// identities into targetCluster entries through the exact same GKE describe,
// broker, and client-build pipeline as discoverClusterProfilesWanting, tagging
// every built entry with FromScope=true and ScopeBacked=true.
func discoverScopeClustersWanting(ctx context.Context, candidates []clusterprofiles.ProfileIdentity, m *metrics, want func(clusterprofiles.Identity) bool) ([]targetCluster, error) {
	d := discovery
	d.Want = want
	scan, err := clusterprofiles.DiscoverIdentitiesAndBuild(ctx, d, candidates, clusterprofiles.ScanOptions{
		Component:   componentName,
		Consequence: skipConsequence,
		OnSkip: func(profile string, _ error) {
			m.clusterDiscoveryErrors.WithLabelValues(profile).Inc()
		},
	}, buildScopeTargetCluster)
	if err != nil {
		return nil, err
	}
	return scan.Built, nil
}

// initialSyncGrace is how long the process will run with nothing synced before
// giving up and letting its supervisor restart it. Generous on purpose: it has
// to cover a cold API server, a slow first list on a large cluster, and token
// minting, and the cost of being wrong is a restart loop. It is not a per
// cluster deadline — individual informers keep retrying indefinitely, and one
// cluster syncing is enough to satisfy it.
const initialSyncGrace = 2 * time.Minute

// dispatcher coordinates the filter, deduplication, HTTP injector, and metrics for streamed events.
// One dispatcher is built per watched cluster, each owning that cluster's dedup
// cache and memos; filter, injector, and metrics are shared across all of them.
// An event's payload reads its cluster off the TriageEvent; the dispatcher also
// keeps the cluster (set by main) for the sweep, which has no event in hand.
//
// Dispatch holds no dispatcher-wide lock, and does not need one. Each
// cluster's watcher delivers from a single goroutine of its own (see Run in
// watcher.go), so Dispatch is only ever entered by its own cluster's watcher,
// one event at a time; the sweep (runSweepLoop) is the one other goroutine
// that enters a dispatcher, and everything the two share — the dedup cache,
// the memos, the metrics — carries its own lock. Across clusters the
// dispatchers share nothing mutable. A lock here would have served only to make
// one cluster's slow daemon round-trip stall every other cluster.
type dispatcher struct {
	filter *filter
	dedup  *dedupCache
	// pullClasses carries the cause of an image-pull failure from the event that
	// names it to the causeless back-off event that follows. Per-cluster like
	// dedup, so one cluster churning through pods cannot evict another's entries
	// out of the shared bound.
	pullClasses *pullClassMemo
	// scaleUps carries cluster-autoscaler's verdict on a pod from the event that
	// records it to the FailedScheduling events it qualifies. Per-cluster for
	// the same reason; pod UIDs are unique across clusters regardless.
	scaleUps *scaleUpMemo
	settles  *settleMemo
	// owners fills an admitted Pod event's controller_ref from the Pod's
	// owner (ownerResolver); nil sends the field empty, as before.
	owners    *ownerResolver
	injector  *injector
	metrics   *metrics
	mode      string // "per-incident" or "shared"
	targetSid string // for shared mode
	dryRun    bool
	// quietAfter is --quiet-after; zero sends no follow-ups. cluster labels
	// the sweep's log lines and metrics, since no event is in hand there.
	quietAfter time.Duration
	cluster    targetCluster
	// now is the sweep's clock, overridable in tests.
	now func() time.Time
	// readyAt is the watcher's clock at which the cluster's informer last
	// became delivering (main's onWatching: set once the first list has
	// completed and again when a watch returns after a failure, zero while a
	// 403 holds the watch or any other list or watch error stands). While it
	// is zero, and for followupResumeGrace after it is set, the sweep sends
	// no follow-up: an entry's LastSeen moves only on a sighting the informer
	// delivers, so a watcher that is not listening would call every open
	// incident quiet, and a watch that has just returned re-delivers every
	// live entry's events in the relist that follows, which the grace lets
	// land first.
	readyAt atomic.Int64
	// lastDelivery is the watcher's clock at the last event the informer
	// delivered to this dispatcher, any event, admitted or not. The 403 hold
	// is the one outage the watcher reports; a control-plane outage, a bad
	// credential or a partition keeps the reflector in its own backoff and
	// says nothing, so the sweep also wants to have seen the cluster speak
	// inside the quiet period before it calls anything on it quiet.
	lastDelivery atomic.Int64
	// noFollowupLogged keeps the "daemon serves no follow-ups" line to one
	// per change of answer.
	noFollowupLogged atomic.Bool

	// excluded sends the events alert-exclude rules hold back to the daemon,
	// for the daily recap's count; nil in a dry run.
	excluded *excludedRecorder

	// triage is the submit path (triageRoute); nil keeps every event on
	// /inject.
	triage *triageRoute
}

func (d *dispatcher) clock() time.Time {
	if d.now != nil {
		return d.now()
	}
	return time.Now()
}

// newDispatcher builds a dispatcher around one cluster's dedup cache. filter,
// injector, and metrics are shared across every cluster — they are stateless
// or goroutine-safe — while dedup and the two memos are per-cluster. The
// scale-up memo lives as long as the dedup window, and at least as long as a
// mark can still be consulted (scaleUpMemoTTL): past that the pod's next
// FailedScheduling is a new incident, and a verdict that old no longer
// describes a scale-up anyone is waiting on. The hold is read off the
// filter's config rather than the flag so the default applies when the flag
// was left at zero.
func newDispatcher(f *flags, filter *filter, dedup *dedupCache, inj *injector, m *metrics) *dispatcher {
	var excluded *excludedRecorder
	var triage *triageRoute
	if inj != nil && !f.dryRun {
		excluded = newExcludedRecorder((&excludedPoster{inj: inj}).Post)
		triage = inj.triage
	}
	return &dispatcher{
		triage:      triage,
		excluded:    excluded,
		filter:      filter,
		dedup:       dedup,
		pullClasses: newPullClassMemo(defaultPullClassTTL, defaultPullClassEntries),
		scaleUps:    newScaleUpMemo(scaleUpMemoTTL(f.dedupWindow, filter.cfg.scaleUpHold), defaultScaleUpEntries),
		settles:     newSettleMemo(defaultSettleEntries, settleClearedTTL(f.dedupWindow)),
		injector:    inj,
		metrics:     m,
		mode:        f.mode,
		targetSid:   f.targetSession,
		dryRun:      f.dryRun,
		quietAfter:  f.quietAfter,
	}
}

// dedupPersistPath derives a per-cluster snapshot path from the --dedup-persist
// base, since each cluster keeps its own cache and they cannot all write the
// same file: "/var/lib/w/dedup.json" + "prod-us" → "/var/lib/w/dedup-prod-us.json".
// Returns "" (persistence disabled) when base is empty. cluster is a GKE
// cluster name, so it never contains a path separator.
func dedupPersistPath(base, cluster string) string {
	if base == "" {
		return ""
	}
	ext := filepath.Ext(base)
	return strings.TrimSuffix(base, ext) + "-" + cluster + ext
}

const eventTypeWarning = "Warning"

// daemonWouldAlert reports whether session_kv_server would grade an event of
// this Event.Type above Info — that is, post it to chat rather than record it
// for the daily recap.
//
// Two lines decide that, and reading only the second gets it wrong.
// inject_message coerces the type before grading it:
//
//	event_type = payload.get("type") or "Warning"
//	... event_lower == "warning" ? Warning/Critical : Info
//
// So an absent or empty type is graded *Warning*, not Info. `InjectPayload.Type`
// carries no omitempty, so an empty Go string reaches the daemon as `"type": ""`,
// which is falsy in Python and takes that coercion. get_severity_details read on
// its own says the opposite, and a guard written against it alone withholds the
// reopen from an event the daemon goes on to alert on — the silence this whole
// path exists to prevent.
//
// EqualFold because the daemon lowercases before comparing. One function so the
// rule has one home: the fake daemon in dispatcher_test.go is written against
// these same two lines, and a fixture that mirrors the wrong one turns a
// regression into a passing test.
func daemonWouldAlert(eventType string) bool {
	return eventType == "" || strings.EqualFold(eventType, eventTypeWarning)
}

// reopenPolicyFiltered reports whether a deduplicated event should escape
// suppression because the entry holding its key was left behind by an event the
// daemon policy-filtered. Only an event the daemon would alert on gets that
// chance.
//
// Admitting anything wider spends a budget that does not come back. The reopen
// is bounded at one firing per window by the sticky Reopened flag, so an event
// this guard admits and the daemon then grades Info takes the family's only
// reopen and returns an entry that no later Warning can reopen, while Observe's
// Case 3 slides LastSeen on every sighting so it never expires either. Barring
// only a literal "Normal" admitted exactly those events: an empty or lowercase
// Type passed and came back Info. Hence daemonWouldAlert rather than a test
// against one string.
//
// The mirror is not load-bearing on its own. Grading lives in another language
// on another image and can drift, so MarkPolicyFiltered drops a reopened entry
// whose own inject comes back filtered rather than leaving it held — the next
// sighting then opens a fresh incident instead of the family going quiet.
//
// The dedupResult it returns is the one the caller must go on to inject with,
// and it counts from 1 like any other new incident. The result Observe handed
// back describes the entry that has just been replaced: its Count is every
// sighting in the canonical family, almost all of which reached nobody. Putting
// that number on the wire would write it to `occurrences` in the ledger, and
// the recap sums that column to report how many events were forwarded.
func (d *dispatcher) reopenPolicyFiltered(ev TriageEvent, replay bool) (dedupResult, bool) {
	// An informer rotation re-delivers events whose LastTimestamp has not
	// moved. Alerting on one costs a stale page and the family's one firing;
	// an ongoing failure reopens on its next real sighting instead.
	if replay {
		return dedupResult{}, false
	}
	if !daemonWouldAlert(ev.Type) {
		return dedupResult{}, false
	}
	if !d.dedup.ReopenIfPolicyFiltered(ev.Key, ev.Message, ev.LastSeen) {
		return dedupResult{}, false
	}
	d.metrics.eventsPolicyReopened.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
	log.Printf("reopening %s pod=%s/%s — type=%q outranks the policy-filtered event holding its dedup key",
		ev.Key.Reason, ev.Namespace, ev.Name, ev.Type)
	return dedupResult{Kind: dedupNewIncident, Count: 1}, true
}

// RecordScaleUpMark puts a cluster-autoscaler verdict on record and nothing
// else: no metric, no log line, no dedup entry. The watcher calls it for the
// marks a list or watch-list stream carries before the informer delivers
// that batch (watcher.go, recordMark), and the same event comes through
// Dispatch when the batch is delivered, where it is counted once and logged
// through the rate-limited scale-up mark slot.
// The filter decides admission here as it does there, so the --reason list
// and the namespace rules still say which verdicts are remembered, and the
// mark is filed under the event's own namespace with the UID, so it is found
// only by a FailedScheduling on a pod in that namespace (scaleup.go).
func (d *dispatcher) RecordScaleUpMark(ev TriageEvent) bool {
	d.lastDelivery.Store(d.clock().UnixNano())
	if d.filter.Decide(ev) != gateScaleUpMark {
		return false
	}
	d.scaleUps.RecordWithFirst(ev.Namespace, ev.Key.UID, scaleUpVerdictFor(ev.Key.Reason), ev.FirstSeen, ev.LastSeen)
	return true
}

// podTemplateHashPodPattern is the shape of a Deployment's pod name,
// `<deployment>-<pod-template-hash>-<5 random>`: the hash is 8 to 10
// characters of the alphabet Kubernetes' SafeEncodeString uses, and a
// StatefulSet's `web-0`, a Job's or a CronJob run's pod, or a bare pod does
// not match. The same expression as the daemon's POD_TEMPLATE_HASH_POD_RE
// (session_kv_server.py, _fold_key), which is the incident key the
// suppressed counter's workload label is meant to line up with.
var podTemplateHashPodPattern = regexp.MustCompile(`^(.*?)-[4-9bcdf]{8,10}-[a-z0-9]{5}$`)

// workloadOf names the workload an event belongs to for the suppressed
// counter: a Deployment's pod on its Deployment, through the daemon's own
// fold (_fold_key), a Deployment, StatefulSet, DaemonSet or CronJob on its
// own name (namedWorkloadKinds), and the empty string for everything else.
// The label is the one place in the watcher an object name becomes a series,
// on a vector whose children live until the process restarts, so only a name
// that is one workload's for the process's life is kept: a StatefulSet's
// ordinal, a Job's or a CronJob run's pod, a DaemonSet's or a bare pod does
// not fold and is a new name per run or per restart, and a Node, ReplicaSet
// or Job is a new name per node, rollout or run. Empty, those share the
// {namespace,kind} child, so the label's distinct values are bounded by the
// named workloads held, whoever creates objects on the watched cluster. The
// daemon keys every non-Pod object by its exact name because its row is a
// database row, not a series; the label departs from it there and nowhere
// else. The label is set before the owner lookup (ownerResolver), so it
// folds by name only.
func workloadOf(ev TriageEvent) string {
	if !strings.EqualFold(ev.KindOfObject, kindPod) {
		if _, ok := namedWorkloadKinds[strings.ToLower(ev.KindOfObject)]; ok {
			return ev.Name
		}
		return ""
	}
	if m := podTemplateHashPodPattern.FindStringSubmatch(ev.Name); m != nil {
		return m[1]
	}
	return ""
}

// forgetIncident rolls back the dedup entry Observe wrote for an event the
// daemon did not accept, or that the watcher did not offer it, and re-reads
// the gauge Dispatch set after Observe, so a rolled-back entry is not
// counted as an open incident until the next dispatch. See dedupCache.Forget.
func (d *dispatcher) forgetIncident(ev TriageEvent) {
	d.dedup.Forget(ev.Key, ev.Message)
	d.metrics.activeIncidents.WithLabelValues(ev.Cluster, ev.Project, ev.Location).Set(float64(d.dedup.Len()))
}

// Dispatch is the entry point that runs an event through filtering, deduplication, and HTTP injection.
func (d *dispatcher) Dispatch(ctx context.Context, ev TriageEvent) {
	d.metrics.eventsSeen.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason).Inc()
	now := d.clock()
	d.lastDelivery.Store(now.UnixNano())
	canonical := canonicalizeReason(ev.Key.Reason, ev.Message)
	// Resolved before the filter, deliberately. kubelet splits an image-pull
	// incident across four events and only one of them names the cause; that one is
	// reason=Failed, which the shipped default --reason list does not carry. The
	// informer applies no reason pre-filter, so the cause-bearing event still
	// reaches this line even when the allow-list is about to drop it — and the
	// memo is what lets the causeless back-off that follows inherit its class and
	// its error text. Classifying inside the filter would see only the events that
	// got that far, and would run after the gate that needs the answer.
	if canonical == reasonImagePullBackOff {
		res := d.pullClasses.Resolve(ev.Key.UID, ev.Message)
		ev.PullClass = res.Class
		if res.Cause != ev.Message {
			ev.PullCause = res.Cause
		}
	}
	// Stamped before the filter for the same reason PullClass is: the gate
	// that reads the verdict runs inside decideWithCanonical, and the verdict arrived on a
	// different event. Only FailedScheduling carries it; the marks themselves
	// are recorded below, once the filter has admitted them, so the --reason
	// list and the namespace rules decide which verdicts are remembered. The
	// memo is keyed on the namespace with the UID, so a mark written in one
	// namespace is not found by a pod in another whose UID it named.
	if ev.Key.Reason == reasonFailedScheduling {
		ev.ScaleUp = d.scaleUps.Lookup(ev.Namespace, ev.Key.UID)
	}
	appliesSettle := d.filter.cfg.settle > 0 && settleApplies(canonical, ev.Message)
	// A repeat blip on an event object kubelet kept from an earlier one
	// carries that one's first sighting; the memo knows where this blip
	// began, and the gate measures the span from there (settleMemo.BlipStart).
	if appliesSettle {
		if start, ok := d.settles.BlipStart(ev, canonical, now); ok && start.After(ev.FirstSeen) {
			ev.FirstSeen = start
		}
	}
	if gate := d.filter.decideWithCanonical(ev, canonical, appliesSettle, now); gate != gateAccepted {
		if gate == gateSettle {
			d.settles.Hold(ev, canonical, now)
			if allowed, suppressed := d.filter.allowPodDispatchLog(dispatchLogSettleHold, ev, canonical, dispatchLogStateSettle, now); allowed {
				logDispatch(ev.Cluster, suppressed, dispatchLogSettleHoldFormat,
					ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, ev.LastSeen.Sub(ev.FirstSeen).Round(time.Second), d.filter.cfg.settle)
			}
		}
		// A settle-family sighting the count gate stopped is a blip the memo
		// has to remember too: one that clears at two sightings and repeats
		// inside the event's TTL would otherwise arrive at count three with
		// the object's old first sighting and no tombstone to measure from.
		if (gate == gateBackoffMinCount || gate == gateUnhealthyMinCount) && appliesSettle {
			d.settles.Hold(ev, canonical, now)
		}
		if gate == gateScaleUpMark {
			verdict := scaleUpVerdictFor(ev.Key.Reason)
			d.scaleUps.RecordWithFirst(ev.Namespace, ev.Key.UID, verdict, ev.FirstSeen, ev.LastSeen)
			if allowed, suppressed := d.filter.allowPodDispatchLog(dispatchLogScaleUpMark, ev, "", verdict.String(), now); allowed {
				logDispatch(ev.Cluster, suppressed, dispatchLogScaleUpMarkFormat,
					ev.Key.Reason, ev.Namespace, ev.Name, verdict, ev.Message)
			}
		}
		if gate == gateScaleUpMarkReporter {
			log.Printf("ignored %s pod=%s/%s reported by %q, not %s; no verdict recorded, not forwarded",
				ev.Key.Reason, ev.Namespace, ev.Name, ev.Reporter, scaleUpReporter)
		}
		if gate == gateAlertExcluded && d.excluded != nil {
			d.excluded.Note(ev)
		}
		// A sighting a gate stopped is still a sighting: an alerted object
		// the scale-up hold keeps from Observe is not quiet.
		d.dedup.Sighted(ev.Key, ev.Message, ev.LastSeen)
		d.metrics.eventsFiltered.WithLabelValues(ev.Cluster, ev.Project, ev.Location, string(gate)).Inc()
		return
	}
	// Only a sighting in the family releases a hold: every Failed on a pod
	// shares one key, and a start error accepted on its first sighting is
	// not the held config error lasting the period. Settle releases explain a
	// forwarded alert and stay unthrottled; forgetting the settle-hold memo
	// entry lets a subsequent repeat blip log its hold as a state change.
	if appliesSettle && d.settles.Release(ev, canonical) {
		d.metrics.settleOutcomes.WithLabelValues(ev.Cluster, ev.Project, ev.Location, canonical, settleOutcomeForwarded).Inc()
		d.filter.forgetDispatchDecision(dispatchLogSettleHold, ev, canonical)
		log.Printf(dispatchLogSettleReleaseFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, ev.LastSeen.Sub(ev.FirstSeen).Round(time.Second))
	}
	result := d.dedup.Observe(ev.Key, ev.Message, ev.LastSeen)
	d.metrics.activeIncidents.WithLabelValues(ev.Cluster, ev.Project, ev.Location).Set(float64(d.dedup.Len()))
	if result.Kind == dedupDuplicate {
		reopened, ok := d.reopenPolicyFiltered(ev, result.Replay)
		if !ok {
			d.metrics.eventsDedupSuppress.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
			if allowed, suppressed := d.filter.allowPodDispatchLog(dispatchLogDedupSuppress, ev, canonical, dispatchLogStateDedup, now); allowed {
				logDispatch(ev.Cluster, suppressed, dispatchLogDedupSuppressFormat,
					ev.Key.Reason, ev.Namespace, ev.Name, result.Count)
			}
			return
		}
		// Overwritten, not merged: the entry this event now owns was created
		// by the reopen and counts from 1, and everything downstream of the
		// payload treats Count as the number of sightings this row stands for.
		d.filter.forgetDispatchDecision(dispatchLogDedupSuppress, ev, canonical)
		result = reopened
	} else {
		d.filter.forgetDispatchDecision(dispatchLogDedupSuppress, ev, canonical)
	}
	// Create or reuse a troubleshooter session, then inject event telemetry.
	// opened says this dispatch created the session, which is what
	// triageSessions counts once the inject below is delivered.
	sid := d.targetSid
	opened := false
	if d.mode == "per-incident" && !d.dryRun {
		if _, held := d.injector.SessionCreatesSuppressedUntil(); held {
			// The daemon answered POST /sessions with 429 or 5xx three
			// times running and the breaker is holding creates until
			// the cooldown ends (sessionBreaker). Same rollback as a
			// failed create below, for the same reason: nobody was
			// told, so the first sighting after the cooldown must open
			// the incident. No log line per held event: the breaker
			// logs once on open and once on close, with the number of
			// creates it held, and the counter below carries the
			// per-workload record.
			d.forgetIncident(ev)
			d.metrics.sessionCreatesSuppressed.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Namespace, ev.KindOfObject, workloadOf(ev)).Inc()
			return
		}
		newSid, err := d.injector.CreateSession(ctx)
		if err != nil {
			// Roll back the entry Observe just wrote. Nobody was told
			// about this failure, so the next sighting must be free to
			// open the incident rather than be suppressed against an
			// alert that never went out. See dedupCache.Forget.
			d.forgetIncident(ev)
			log.Printf("dispatcher: create session for %s/%s: %v", ev.Namespace, ev.Name, err)
			d.metrics.sessionCreates.WithLabelValues(ev.Cluster, ev.Project, ev.Location, "error").Inc()
			d.metrics.injectErrors.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, "session_create").Inc()
			return
		}
		sid = newSid
		opened = true
		d.metrics.sessionCreates.WithLabelValues(ev.Cluster, ev.Project, ev.Location, "ok").Inc()
		d.dedup.BindSession(ev.Key, ev.Message, sid)
		d.dedup.BindObject(ev.Key, ev.Message, ev.Namespace, ev.KindOfObject, ev.Name, ev.FirstSeen, ev.Count)
	}
	// Looked up only for an event the filter and dedup admitted, so a
	// cluster's event stream costs one Pod read per incident, not per event.
	if ev.ControllerRef == "" && ev.KindOfObject == kindPod {
		ev.ControllerRef = d.owners.ControllerRef(ctx, ev.Namespace, ev.Name, ev.Key.UID)
	}
	payload := InjectPayload{
		Kind:         injectKindEvent,
		Reason:       ev.Key.Reason,
		Namespace:    ev.Namespace,
		KindOfObject: ev.KindOfObject,
		Name:         ev.Name,
		Container:    ev.Container,
		UID:          ev.Key.UID,
		Message:      ev.Message,
		PullCause:    ev.PullCause,
		Count:        result.Count,
		FirstSeen:    ev.FirstSeen,
		LastSeen:     ev.LastSeen,
		Cluster:      ev.Cluster,
		Project:      ev.Project,
		Location:     ev.Location,
		Type:         ev.Type,
		Context: PayloadContext{
			ControllerRef: ev.ControllerRef,
			Node:          ev.Node,
			Labels:        ev.Labels,
		},
	}
	if d.dryRun {
		out, _ := json.MarshalIndent(payload, "", "  ")
		fmt.Printf("--- dry-run payload for session %q ---\n%s\n", sid, string(out))
		d.metrics.eventsInjected.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
		log.Printf("would-fire %s pod=%s/%s (sid=%s, mode=%s, dry-run)",
			ev.Key.Reason, ev.Namespace, ev.Name, sid, d.mode)
		return
	}
	// Per-incident only: a shared session would give every incident one
	// idempotency key, and the gateway would answer each later alert with the
	// first alert's run.
	if features, ok := d.triage.activeFor(ctx, opened); ok {
		ans, err := d.triage.gate.Gate(ctx, sid, payload)
		if err != nil {
			d.gateFailed(ev, sid, err)
			return
		}
		if d.injector != nil {
			d.injector.breaker.gateDecided()
		}
		if ans.Decision == triagesubmit.DecisionAllow {
			// A replayed allow names the pending row's session, which is the
			// incident's from here on: its follow-ups go where its alert went.
			if ans.SessionID != sid {
				d.dedup.BindSession(ev.Key, ev.Message, ans.SessionID)
				sid = ans.SessionID
			}
			// triageSessions counts each row once (countsTriage).
			opened = d.triage.countsTriage(ans)
		}
		// The gate's folded, filtered and suppressed are /inject's statuses
		// and take their branches below; an allow takes the delivered tail,
		// then starts the run.
		if d.afterInject(ev, sid, opened, injectResponse{Status: ans.Decision, Features: features}) {
			d.triage.submit(ctx, ev, payload, ans)
		}
		return
	}
	answer, err := d.injector.InjectDetailed(ctx, sid, payload)
	if err != nil {
		// Same rollback as the CreateSession path above. A session may
		// have been created for this attempt and is now orphaned; it
		// ages out on the daemon's own TTL, and leaving the failure
		// permanently unreportable would be the worse trade.
		d.forgetIncident(ev)
		log.Printf("dispatcher: inject for %s/%s (sid=%s): %v", ev.Namespace, ev.Name, sid, err)
		d.metrics.injectErrors.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, "inject").Inc()
		return
	}
	d.afterInject(ev, sid, opened, answer)
}

// afterInject takes the daemon's answer for an admitted event, from /inject
// or the triage gate: filtered and folded keep the dedup entry, suppressed
// rolls it back, and anything else is delivered. It reports delivered.
func (d *dispatcher) afterInject(ev TriageEvent, sid string, opened bool, answer injectResponse) bool {
	status := answer.Status
	if status == injectStatusFiltered {
		// 2xx, and nobody was told — but by policy rather than by
		// exhaustion, so the dedup entry stays. The daemon graded the
		// event Info and will report it as a count in the daily recap.
		// Nothing about the next sighting would grade differently, so
		// rolling back here would re-offer the same routine churn every
		// time the workload re-emits, each round trip costing a session
		// row and a ledger row for an alert nobody was ever going to get.
		//
		// Flagged rather than merely kept, because the key it holds belongs
		// to a whole canonical family and the rest of that family may well
		// grade Warning. See dedupCache.ReopenIfPolicyFiltered.
		d.dedup.MarkPolicyFiltered(ev.Key, ev.Message)
		d.metrics.eventsPolicyFiltered.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
		log.Printf("policy-filtered %s pod=%s/%s (sid=%s) — daemon graded it Info; counted in the daily recap",
			ev.Key.Reason, ev.Namespace, ev.Name, sid)
		return false
	}
	if status == injectStatusFolded {
		// 2xx, and the daemon recorded it against an incident already
		// admitted for this workload. Kept rather than rolled back, and not
		// flagged: see injectStatusFolded.
		d.metrics.eventsFolded.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
		log.Printf("folded %s pod=%s/%s (sid=%s) — the workload's incident is already open",
			ev.Key.Reason, ev.Namespace, ev.Name, sid)
		return false
	}
	if status == injectStatusSuppressed {
		// 2xx, and nobody was told: the daemon spent the day's ceiling
		// for this severity and dropped the alert. Rolled back for the
		// same reason as an error — the dedup entry exists to stop a
		// second copy of a delivered alert, and nothing was delivered.
		// The ceiling resets at 00:00 UTC while this entry would
		// otherwise outlive the reset by most of a day.
		d.forgetIncident(ev)
		d.metrics.eventsQuotaSuppress.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
		log.Printf("quota-suppressed %s pod=%s/%s (sid=%s) — daemon dropped the alert, incident reopened",
			ev.Key.Reason, ev.Namespace, ev.Name, sid)
		return false
	}
	d.metrics.eventsInjected.WithLabelValues(ev.Cluster, ev.Project, ev.Location, ev.Key.Reason, ev.Namespace).Inc()
	if answer.Supports(injectFeatureFollowup) {
		d.dedup.MarkFollowupSupported(ev.Key, ev.Message)
	}
	if opened {
		d.metrics.triageSessions.WithLabelValues(ev.Cluster, ev.Project, ev.Location).Inc()
	}
	log.Printf("fire %s pod=%s/%s → sid=%s (mode=%s)",
		ev.Key.Reason, ev.Namespace, ev.Name, sid, d.mode)
	return true
}

// Sweep ages the settle holds and sends the quiet follow-ups, as of now. It
// runs every sweepInterval per cluster (runSweepLoop) and is safe to call
// from tests with a fixed clock.
//
// A held key unsighted for the settle period plus settleQuietSlack cleared on
// its own: counted self_resolved and forgotten, which is the one reading of
// the gate's suppression rate the counter gives. An incident whose alert
// went out and whose object has been unsighted for quietAfter gets one
// k8s-event-followup inject on its own session, which the daemon posts into
// the alert's thread and onto its card, the card alone where no thread is
// routed (session_kv_server, _inject_followup). What the watcher
// knows is silence, and the payload says so: the object was not read back,
// since the broker's watcher route serves of a pod only its owner, never its
// state, and a deleted pod and a recovered one both go quiet. One per incident, held on the dedup entry so
// it survives a restart with the entry; an inject that fails is retried on
// the next sweep. Dry-run prints the payload as Dispatch does.
func (d *dispatcher) Sweep(ctx context.Context) {
	// Last, after the settle expiry and the follow-ups, whichever way the
	// rest returns: they are what a reader sees, and the excluded records
	// only feed the daily recap.
	if d.excluded != nil {
		defer d.excluded.Sweep(ctx)
	}
	now := d.clock()
	quiet := d.filter.cfg.settle + settleQuietSlack
	for _, h := range d.settles.Expire(now, quiet) {
		d.metrics.settleOutcomes.WithLabelValues(h.Cluster, h.Project, h.Location, h.Reason, settleOutcomeSelfResolved).Inc()
	}
	if d.quietAfter <= 0 || d.mode != "per-incident" {
		return
	}
	readyAt := d.readyAt.Load()
	if readyAt == 0 || now.Sub(time.Unix(0, readyAt)) < followupResumeGrace {
		return
	}
	// The cluster has to have spoken inside the quiet period: a watch down
	// for any reason the watcher does not report keeps LastSeen from moving
	// just as a quiet object does, and the two cannot be told apart.
	if last := d.lastDelivery.Load(); last == 0 || now.Sub(time.Unix(0, last)) >= d.quietAfter {
		return
	}
	candidates := d.dedup.QuietIncidents(now, d.quietAfter)
	if len(candidates) == 0 {
		return
	}
	if d.dryRun || d.injector == nil {
		// Dry-run builds no injector. A candidate reaches it only through a
		// snapshot a live run wrote; print it as Dispatch prints payloads.
		for _, q := range candidates {
			out, _ := json.MarshalIndent(d.followupPayload(q), "", "  ")
			fmt.Printf("--- dry-run follow-up for session %q ---\n%s\n", q.SessionID, string(out))
			d.dedup.MarkQuietNotified(q.Key)
		}
		return
	}
	// The daemon of this moment, not the one that answered the alert: an
	// agent image rolled back to a build without the follow-up branch would
	// take the kind down the event path and post a second alert.
	features, err := d.injector.Features(ctx)
	if err != nil {
		log.Printf("dispatcher: follow-ups held, daemon health unreadable: %v", err)
		return
	}
	if !hasFeature(features, injectFeatureFollowup) {
		if !d.noFollowupLogged.Swap(true) {
			log.Printf("dispatcher: follow-ups held, the daemon lists no %q under %s (an older session server); they go out once it does", injectFeatureFollowup, injectFeaturesKey)
		}
		return
	}
	d.noFollowupLogged.Store(false)
	for _, q := range candidates {
		answer, err := d.injector.InjectDetailed(ctx, q.SessionID, d.followupPayload(q))
		if err != nil {
			d.metrics.followups.WithLabelValues(d.cluster.Name, d.cluster.ProjectID, d.cluster.Location, q.Key.Reason, followupOutcomeError).Inc()
			log.Printf("dispatcher: follow-up for %s/%s (sid=%s): %v", q.Namespace, q.Name, q.SessionID, err)
			continue
		}
		// Marked, then written out at once: the snapshot loop's next tick is
		// up to 30s away, and a process killed before it would restore the
		// entry unmarked and post the line a second time.
		d.dedup.MarkQuietNotified(q.Key)
		if err := d.dedup.Snapshot(); err != nil {
			log.Printf("dedup snapshot after follow-up: %v", err)
		}
		outcome := followupOutcomeSent
		if answer.Status == injectStatusUnrouted {
			// The daemon had neither a thread nor a card it could find within
			// its hour for the session (the alert never reached chat, and its
			// card never came), so it posted nothing; there is nothing to retry.
			outcome = followupOutcomeUnrouted
		}
		d.metrics.followups.WithLabelValues(d.cluster.Name, d.cluster.ProjectID, d.cluster.Location, q.Key.Reason, outcome).Inc()
		log.Printf("followup %s pod=%s/%s → sid=%s %s (quiet since %s, %s ago)",
			q.Key.Reason, q.Namespace, q.Name, q.SessionID, outcome, q.LastSeen.UTC().Format(time.RFC3339), now.Sub(q.LastSeen).Round(time.Second))
	}
}

// followupPayload is the k8s-event-followup inject for a quiet incident: the
// object and the alerted event's own first sighting and count, the last real
// sighting, and the dispatcher's cluster.
func (d *dispatcher) followupPayload(q quietIncident) InjectPayload {
	return InjectPayload{
		Kind:         injectKindFollowup,
		Reason:       q.Key.Reason,
		Namespace:    q.Namespace,
		KindOfObject: q.Kind,
		Name:         q.Name,
		UID:          q.Key.UID,
		Message:      followupMessage,
		Count:        q.Count,
		FirstSeen:    q.FirstSeen,
		LastSeen:     q.LastSeen,
		Cluster:      d.cluster.Name,
		Project:      d.cluster.ProjectID,
		Location:     d.cluster.Location,
		Type:         eventTypeWarning,
	}
}

// runSweepLoop calls Sweep every interval until ctx ends.
func runSweepLoop(ctx context.Context, d *dispatcher, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			d.Sweep(ctx)
		}
	}
}

// applyMemoryLimit sets the Go runtime's soft memory limit to
// memoryLimitFraction of the container's, when the operator has told the
// watcher what that is and nothing else has set a limit (memlimit.Apply, the
// derivation the manager shares; its input classes are tested there). Doing
// it here rather than in the entrypoint keeps the call under test. One line
// either way, so the startup log says which limit the process is running
// under.
func applyMemoryLimit() {
	limitBytes, applied, reason := memlimit.Apply(memoryLimitEnv, memoryLimitFraction)
	if !applied {
		log.Printf("k8s-event-watcher: memory limit not derived: %s", reason)
		return
	}
	log.Printf("k8s-event-watcher: Go soft memory limit set to %d bytes (%s=%s × %g)",
		limitBytes, memoryLimitEnv, os.Getenv(memoryLimitEnv), memoryLimitFraction)
}

func main() {
	if err := realMain(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "k8s-event-watcher:", err)
		os.Exit(1)
	}
}

func realMain(argv []string) error {
	f, err := parseFlags(argv)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if err := f.validate(); err != nil {
		return err
	}

	applyMemoryLimit()

	// Resolve bearer token from env (unless dry-run).
	var token string
	if !f.dryRun {
		token = os.Getenv(f.tokenEnv)
		if token == "" {
			return fmt.Errorf("bearer token env var %s is empty", f.tokenEnv)
		}
	}

	// Build components.
	filterCfg := newFilterConfig(splitCSV(f.reasons), splitCSV(f.namespaces), splitCSV(f.excludeNamespaces), f.filterThresholds())
	m := newMetrics()
	// A malformed list fails open; see loadAlertExclude.
	filterCfg.alertExclude = loadAlertExclude(f.alertExclude, m)
	filter := newFilter(filterCfg)

	if f.dataVolume != "" {
		m.registry.MustRegister(newDataVolumeCollector(f.dataVolume, dataVolumeStatfs))
	}

	var inj *injector
	if !f.dryRun {
		inj, err = newInjector(injectorConfig{
			daemonURL:      f.daemonURL,
			bearerToken:    token,
			assertedCaller: f.owner,
		})
		if err != nil {
			return fmt.Errorf("injector: %w", err)
		}
		// The submit path. Off, or on with the pod's environment incomplete,
		// keeps every event on /inject; the second is logged, not fatal, so
		// a mis-rendered pod still triages the way it did.
		triage, err := newTriageRoute(os.Getenv, inj)
		if err != nil {
			log.Printf("k8s-event-watcher: ALERT %v; triage stays on /inject", err)
		}
		inj.triage = triage
		if triage != nil {
			if f.mode == "per-incident" {
				log.Printf("k8s-event-watcher: triage submit on; used while the store lists %s", triagesubmit.GateFeature)
			} else {
				log.Printf("k8s-event-watcher: triage submit on but unused: --mode=%s keeps /inject", f.mode)
			}
		}
	}

	// The dedup cache and its dispatcher are built per cluster further down —
	// see the two run paths below. Everything constructed here (filter,
	// metrics, injector) is stateless or goroutine-safe and is shared.

	// A metrics listener that cannot bind costs the watcher its /metrics, not
	// its job: the events it exists to triage are still watched. Exiting here
	// would hand the process to the entrypoint's supervisor, which retries with
	// backoff and after three short exits reports that NO cluster events are
	// being watched — true of a port conflict only if this line makes it so.
	// The ALERT line is the signal instead: it names the consequence and stays
	// greppable beside the supervisor's own. startMetrics returns a nil server
	// on failure, which Run treats as "no listener".
	metricsSrv, err := startMetrics(f.metricsAddr, m)
	if err != nil {
		log.Printf("k8s-event-watcher: ALERT %v — running without a /metrics listener; cluster events are still watched", err)
	}
	if metricsSrv != nil {
		// The bound address, so a scrape target that is down can be read
		// against what the process opened: the entrypoint forwards whatever
		// port it was given, and a port other than the declared one binds fine.
		log.Printf("k8s-event-watcher: /metrics listening on %s", metricsSrv.ln.Addr())
	}

	// Set up context cancellation on SIGINT/SIGTERM for clean shutdown.
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()

	// Start the background Prometheus metrics server.
	go func() {
		if err := metricsSrv.Run(ctx); err != nil {
			log.Printf("metrics server: %v", err)
		}
	}()

	// The rules file, read now, before any cluster starts, and again every
	// --profiles-rescan: the operator's way to change the rules without a
	// restart.
	if f.alertExcludeFile != "" {
		startAlertExcludeFile(ctx, f.alertExcludeFile, f.profilesRescan, filter, m)
	}

	if f.scopeEnabled() && f.scopeReader == nil {
		f.scopeReader = clusterprofiles.NewFileScopeReader(f.scopeFiles(scopeClock))
	}

	clusters, err := buildWatchSet(ctx, f, m)
	if err != nil {
		return err
	}

	// Publish cluster_up at 0 and flip watch_set_ready to 1 atomically, so any
	// scrape that sees watch_set_ready=1 already sees every initial cluster's
	// series even when waiting on --gateway-url or running under --dry-run.
	m.publishWatchSet(clusters)

	// After buildWatchSet, so a watch set that cannot be built still exits
	// at once and counts as a failed start to the entrypoint's supervisor;
	// before any dedup cache, so nothing is restored or snapshotted while
	// the process may yet be a standby.
	if f.gatewayURL != "" && !f.dryRun {
		waitForGateway(ctx, f.gatewayURL, f.gatewayWait, gatewayProbeInterval)
		if ctx.Err() != nil {
			return nil
		}
	}
	if f.dryRun {
		log.Printf("k8s-event-watcher: running in --dry-run mode; watching %d cluster(s) without calling the daemon", len(clusters))
	}
	log.Printf("k8s-event-watcher: watching %d cluster(s) → daemon %s (mode=%s, owner=%s)",
		len(clusters), f.daemonURL, f.mode, f.owner)

	// One watcher goroutine per cluster, each with its own dedup cache and
	// dispatcher so a noisy cluster cannot evict a quiet one's incidents; the
	// set holds them so the reload loop below can add and remove clusters
	// through the same start. The gate is one per process: it bounds the
	// heap, not any one cluster.
	gate := newListGate(f.initialListConcurrency)
	if gate != nil {
		log.Printf("k8s-event-watcher: initial Event lists are gated to %d cluster(s) at a time (--initial-list-concurrency)", gate.size())
	} else {
		log.Printf("k8s-event-watcher: initial Event lists are not gated (--initial-list-concurrency=0)")
	}
	set := newClusterSet(f, filter, inj, m, gate)
	// started counts clusters that got as far as launching an informer; the
	// set's synced counts those whose initial list actually completed. The gap
	// between them is the whole problem: an informer that never syncs never
	// returns either, so "still running" says nothing about whether a cluster
	// is being watched. Only synced does.
	started := 0
	for _, tc := range clusters {
		if err := set.start(ctx, tc); err != nil {
			// Same reasoning as profile discovery: one cluster failing to start
			// must not take the fleet down with it. Each cluster has its own
			// snapshot file, so an unreadable one is a per-cluster problem.
			log.Printf("k8s-event-watcher: [%s] %v, this cluster will NOT be watched", tc.Name, err)
			m.clusterUp.WithLabelValues(tc.Name, tc.ProjectID, tc.Location).Set(0)
			continue
		}
		started++
	}
	if started == 0 {
		// Every cluster failed before its informer began. Exiting non-zero
		// matters because the alternative is a process with nothing to wait
		// for reporting success while watching nothing.
		return fmt.Errorf("no clusters could be started: all %d failed to build a dedup cache", len(clusters))
	}

	// The cluster sources were read once above; from here they are read again
	// every --profiles-rescan, so a cluster added after boot, or one whose GKE
	// lookup was refused at boot, is watched without a restart, and one removed
	// or excluded stops being watched (see reconcileWatchSet / reconcileProfiles).
	if f.multiClusterEnabled() && f.profilesRescan > 0 {
		switch {
		case f.profilesDir != "" && f.scopeEnabled():
			log.Printf("k8s-event-watcher: re-reading %s and scope ConfigMaps every %s for clusters added, retried, removed or excluded (--profiles-rescan)", f.profilesDir, f.profilesRescan)
		case f.scopeEnabled():
			log.Printf("k8s-event-watcher: re-reading scope ConfigMaps every %s for clusters added, retried, removed or excluded (--profiles-rescan)", f.profilesRescan)
		default:
			log.Printf("k8s-event-watcher: re-reading %s every %s for profiles added, retried or removed (--profiles-rescan)", f.profilesDir, f.profilesRescan)
		}
		go runWatchSetReload(ctx, set, f.profilesRescan)
	}

	// The fleet's shape, measured now and every --fleet-shape-interval over
	// the running set, so a cluster a rescan adds or removes is in or out of
	// the next reading (see fleetshape.go). After the clusters are started
	// and not before the gateway wait: the gauges are a reading of the fleet,
	// not of the watcher's readiness, and a standby's reading is as true as
	// the leader's.
	if f.fleetShapeInterval > 0 {
		log.Printf("k8s-event-watcher: measuring the fleet's shape now and every %s (--fleet-shape-interval)", f.fleetShapeInterval)
		go runFleetShapeLoop(ctx, newFleetShapeProbe(set.clusters, m), f.fleetShapeInterval)
	}

	// ComputeClass capacity-metrics poll loop (cccwatch.go): reads
	// --ccc-watch-config-file on every tick and defaults off when absent or
	// malformed, so enabling or disabling spec.harness.eventWatcher.capacityMetricsEnabled
	// takes effect without restarting the pod.
	startCCCWatchIfEnabled(ctx, f, set.clusters, filter.alertExcludeRules, m, func(ctx context.Context, w *cccWatcher, interval time.Duration) {
		go runCCCWatchLoop(ctx, w, interval)
	})

	// Refuse to sit there watching nothing. Individual informers deliberately
	// never give up — the reflector retries a failed list forever, so a cluster
	// that comes back recovers on its own without a restart — but that same
	// patience means a process where *nothing* ever syncs looks identical to a
	// healthy one: goroutines alive, no errors returned, exit 0 on SIGTERM.
	// Cross-cluster RBAC missing on first rollout is exactly that state.
	//
	// So bound it once, at the level where it is unambiguous: if no cluster at
	// all has synced within the grace period, the run is not working and the
	// supervisor should restart it. A cluster that syncs late still counts, and
	// partial failure is left alone — one unreachable cluster out of seven is a
	// per-cluster problem, reported by cluster_up, not grounds for tearing down
	// the six that work.
	syncFailed := make(chan struct{})
	go func() {
		t := time.NewTimer(initialSyncGrace)
		defer t.Stop()
		select {
		case <-ctx.Done():
		case <-t.C:
			if set.synced.Load() == 0 {
				log.Printf("k8s-event-watcher: no cluster synced within %s — check cross-cluster RBAC and API server reachability; exiting so the supervisor retries", initialSyncGrace)
				close(syncFailed)
				cancel()
			}
		}
	}()

	set.wait(ctx)
	set.snapshotAll()
	select {
	case <-syncFailed:
		return fmt.Errorf("no cluster synced within %s; %d cluster(s) started but none completed an initial list (a cluster denied at preflight never attempts one; see its preflight line)", initialSyncGrace, started)
	default:
	}
	return nil
}

// buildWatchSet assembles every cluster this process should watch. Sources are
// additive rather than exclusive:
//
//   - --profiles-dir contributes one entry per Cluster Agent profile.
//   - The scope ConfigMap triple (--scope-file, --resolved-scope-file,
//     --scope-clusters-file, or an injected ScopeReader) contributes one entry
//     per admitted cluster in the validated scope snapshot, deduplicated by
//     (project, location, cluster) against --profiles-dir; when enabled, an
//     absent --profiles-dir does not fail startup and profile directories using
//     the reserved scope- prefix are skipped like direct.
//   - --in-cluster / --kubeconfig contributes one directly-reachable cluster.
//     Absent --profiles-dir and scope discovery this is the only source, which
//     is the original single-cluster behavior.
//
// The operator passes --in-cluster alongside --profiles-dir (and/or scope
// ConfigMaps), so the management cluster is covered by the direct source from
// the first second of a fresh install and also appears in discovery once
// reconciled or published.
//
// Which means the direct and discovered sources overlap, and the overlap has
// to be resolved here. Each watched cluster gets its OWN dedup cache (see
// clusterSet.start), and EventKey is (UID, reason) with no cluster in it, so
// two entries for one cluster are not deduplicated anywhere downstream: the
// same pod crash would raise two alerts, open two sessions, and burn two slots
// of the daily ceiling.
//
// The two entries are not interchangeable, so which one survives matters. The
// discovered entry carries the project/location/cluster identity (and
// Autopilot bit) that stamps the payload and labels every metric; the direct
// entry knows only a name unless --management-project and --cluster-location
// are given. But the discovered entry also carries a credential that can be
// refused: it authenticates as a GSA (the broker's, through the credential
// proxy, or the pod's without one), so a permission set without
// roles/container.viewer, or master authorized networks that exclude that
// identity's egress, denies it. The direct entry uses the pod's own service
// account against kubernetes.default.svc and never leaves the cluster.
//
// Nothing here would notice the difference. Discovery contacts the GKE API for
// the control plane's address, but nothing exercises that address until the
// informer's initial list — so a discovered entry still displaces on the
// strength of an answer that says where the cluster is rather than one that
// says the cluster will talk to us, and by the time it will not, the entry it
// displaced is gone. On a single-cluster install that leaves a watch set of
// one, and a watch set of one that never syncs trips the initialSyncGrace
// check in realMain: the process exits and the pod crashloops watching
// nothing. On a fleet it is quieter and worse — the peers sync, nothing
// restarts, and the one cluster whose failure breaks everything else is
// silently unmonitored.
//
// So the direct entry wins and takes the discovered entry's identity triple
// and Autopilot bit with it. Reachability is the half that cannot be
// reconstructed; project and location are the half that can.
//
// When both --management-project (non-numeric) and --cluster-location are set
// (explicit direct identity), buildWatchSet stamps the full triple onto the
// direct entry at boot and matches/absorbs only that exact triple, avoiding
// bare-name collisions across projects or locations. Otherwise matching falls
// back to the bare --cluster-name (narrowed to --management-project when a
// non-numeric project ID is given), and if two candidates or an excluded
// same-name cluster make the match ambiguous, the watch set keeps the
// discovered entries and drops the direct entry instead.
func buildWatchSet(ctx context.Context, f *flags, m *metrics) ([]targetCluster, error) {
	var clusters []targetCluster
	// Cluster name -> every discovered cluster with that name. A slice because
	// the name is not unique: GKE names are unique per (project, location), so
	// one project with two regions is enough to collide.
	profilesNamed := make(map[string][]targetCluster)
	seenIdentities := make(map[string]bool)

	scopeReader := f.resolvedScopeReader()
	var scopeSnap clusterprofiles.ScopeSnapshot
	if scopeReader != nil {
		scopeSnap = scopeReader.Read(ctx)
		if len(scopeSnap.MalformedExcludeGlobs) > 0 {
			log.Printf("k8s-event-watcher: scope.json contains malformed exclude.projects glob(s) %q (%v); skipping invalid patterns when checking exclusions and failing closed on new non-management admissions", scopeSnap.MalformedExcludeGlobs, scopeSnap.MalformedExcludeGlobErr)
		}
		if !scopeSnap.Usable {
			log.Printf("k8s-event-watcher: scope ConfigMaps not usable at boot (%s); watching no scope-discovered clusters yet", scopeSnap.DegradedReason)
		}
	}

	var excludedProfilesNamed []clusterprofiles.Identity
	refusedByGlob := make(map[string]bool)
	if f.profilesDir != "" {
		skipProfiles := false
		if scopeReader != nil {
			if _, statErr := os.Stat(f.profilesDir); errors.Is(statErr, os.ErrNotExist) {
				// When scope ConfigMaps are configured, an absent profiles
				// directory (for example after Hermes removal) is expected and
				// must not crashloop the watcher.
				log.Printf("k8s-event-watcher: profiles dir %s does not exist; continuing with scope ConfigMap discovery", f.profilesDir)
				skipProfiles = true
			}
		}
		if !skipProfiles {
			var want func(clusterprofiles.Identity) bool
			if scopeReader != nil {
				var profByID map[string]string
				if scopeSnap.MalformedExcludeGlobErr != nil {
					if ids, err := clusterprofiles.ReadIdentities(f.profilesDir, nil); err == nil {
						profByID = make(map[string]string, len(ids))
						for _, pi := range ids {
							if isReservedProfileName(pi.Profile, true) {
								continue
							}
							if _, exists := profByID[pi.Identity.String()]; !exists {
								profByID[pi.Identity.String()] = pi.Profile
							}
						}
					}
				}
				want = func(id clusterprofiles.Identity) bool {
					if ok, reason := scopeSnap.ProfileAdmissible(id); !ok {
						log.Printf("k8s-event-watcher: skipping profile cluster %s: %s", id, reason)
						if excluded, _ := scopeSnap.IsExcluded(id); excluded {
							if id.Cluster == f.clusterName {
								excludedProfilesNamed = append(excludedProfilesNamed, id)
							}
						} else if scopeSnap.MalformedExcludeGlobErr != nil {
							prof := profByID[id.String()]
							if prof == "" {
								prof = clusterprofiles.ScopeProfileName(id)
							}
							m.clusterDiscoveryErrors.WithLabelValues(prof).Inc()
							refusedByGlob[id.String()] = true
						}
						return false
					}
					return true
				}
			}
			discovered, err := discoverClusterProfilesWanting(ctx, f.profilesDir, m, scopeReader != nil, want)
			if err != nil {
				return nil, err
			}
			if len(discovered) == 0 {
				// Normal before the first reconcile tick of a fresh install, and
				// the reason --in-cluster is still passed at all.
				log.Printf("k8s-event-watcher: no Cluster Agent profiles in %s (nothing to fan out to yet)", f.profilesDir)
			}
			for i := range discovered {
				id := clusterprofiles.Identity{Project: discovered[i].ProjectID, Location: discovered[i].Location, Cluster: discovered[i].Name}
				if scopeReader != nil && scopeSnap.Lists(id) {
					discovered[i].ScopeBacked = true
				}
				profilesNamed[discovered[i].Name] = append(profilesNamed[discovered[i].Name], discovered[i])
				seenIdentities[id.String()] = true
			}
			clusters = append(clusters, discovered...)
		}
	}

	if scopeReader != nil && scopeSnap.Usable {
		for _, pi := range scopeSnap.MalformedGlobRefused {
			if !seenIdentities[pi.Identity.String()] && !refusedByGlob[pi.Identity.String()] {
				m.clusterDiscoveryErrors.WithLabelValues(pi.Profile).Inc()
			}
		}
		if len(scopeSnap.Clusters) == 0 {
			log.Printf("k8s-event-watcher: scope ConfigMaps list no clusters (nothing to fan out to yet)")
		} else {
			discovered, err := discoverScopeClustersWanting(ctx, scopeSnap.Clusters, m, func(id clusterprofiles.Identity) bool {
				return !seenIdentities[id.String()]
			})
			if err != nil {
				return nil, err
			}
			for i := range discovered {
				discovered[i].ScopeBacked = true
				profilesNamed[discovered[i].Name] = append(profilesNamed[discovered[i].Name], discovered[i])
				seenIdentities[clusterprofiles.Identity{Project: discovered[i].ProjectID, Location: discovered[i].Location, Cluster: discovered[i].Name}.String()] = true
			}
			clusters = append(clusters, discovered...)
		}
	}

	// Add the directly-reachable cluster when asked for explicitly, or when
	// neither --profiles-dir nor scope discovery was given (single-cluster default).
	if !f.multiClusterEnabled() || f.inCluster || f.kubeconfig != "" {
		if f.hasExplicitDirectIdentity() {
			wantTriple := f.directTriple()
			direct := targetCluster{
				Name:      f.clusterName,
				ProjectID: f.managementProject,
				Location:  f.clusterLocation,
				Profile:   directProfile,
			}
			for _, tc := range profilesNamed[f.clusterName] {
				if tc.ProjectID == wantTriple.Project && tc.Location == wantTriple.Location && tc.Name == wantTriple.Cluster {
					clusters = removeProfile(clusters, tc.Profile)
					direct.Autopilot = tc.Autopilot
					direct.Source = tc.Profile
					direct.SourceFromScope = tc.FromScope
					log.Printf("k8s-event-watcher: %s is covered by %s and by the direct client; watching it once, directly, as %s (the pod's own credential cannot be denied by IAM or by master authorized networks)",
						f.clusterName, tc.Profile, direct.identity())
					break
				}
			}
			client, err := buildKubeClient(f)
			if err != nil {
				return nil, err
			}
			direct.Client = client
			clusters = append(clusters, direct)
		} else {
			// Matched on the bare name (narrowed to --management-project when
			// a non-numeric management project ID is known, so the host watch
			// can never take over a same-named peer in another project).
			candidates := profilesNamed[f.clusterName]
			if f.managementProject != "" && !isAllDigits(f.managementProject) {
				filtered := make([]targetCluster, 0, len(candidates))
				for _, tc := range candidates {
					if tc.ProjectID == f.managementProject {
						filtered = append(filtered, tc)
					}
				}
				candidates = filtered
			}
			excludedConflict := scopeReader != nil && scopeSnap.HasExcludedClusterNamed(f.clusterName)
			if !excludedConflict {
				filterProject := ""
				if f.managementProject != "" && !isAllDigits(f.managementProject) {
					filterProject = f.managementProject
				}
				for _, exID := range excludedProfilesNamed {
					if filterProject != "" && exID.Project != "" && exID.Project != filterProject {
						continue
					}
					excludedConflict = true
					break
				}
			}
			if len(candidates) > 1 || (len(candidates) == 1 && excludedConflict) {
				// Ambiguous, so absorb nothing and add no direct entry. Picking one
				// would unwatch the other cluster and stamp this one with its
				// location, and keeping an unlabelled direct entry beside a
				// same-named candidate would watch the host twice (raising two
				// alerts per event). Safe only here: at least one discovered
				// candidate stays in clusters, or for len>1 multiple entries do.
				if len(candidates) > 1 {
					log.Printf("k8s-event-watcher: %d discovered clusters are named %q (%s) and the in-cluster client cannot say which one it is; watching them through their discovered clients and adding no direct entry",
						len(candidates), f.clusterName, identities(candidates))
				} else {
					log.Printf("k8s-event-watcher: %q matches both %s and an excluded cluster and the in-cluster client cannot say which one it is; watching %s through %s and adding no direct entry",
						f.clusterName, candidates[0].identity(), candidates[0].identity(), candidates[0].Profile)
				}
			} else {
				// Profile stays "direct" whether or not a discovered entry was
				// absorbed: it is the per-cluster filename for dedup snapshots,
				// and every install already on disk has this cluster's cache
				// under that name. Renaming it would silently resume from an
				// empty cache after an upgrade.
				direct := targetCluster{Name: f.clusterName, Profile: directProfile}
				if len(candidates) == 1 {
					covered := candidates[0]
					clusters = removeProfile(clusters, covered.Profile)
					// Autopilot travels with the identity: the absorbed entry's
					// describe call already answered it, and dropping it here
					// would leave the one cluster the watcher knows most about
					// reading as Standard.
					direct.ProjectID, direct.Location = covered.ProjectID, covered.Location
					direct.Autopilot = covered.Autopilot
					direct.Source = covered.Profile
					direct.SourceFromScope = covered.FromScope
					log.Printf("k8s-event-watcher: %s is covered by profile %s and by the direct client; watching it once, directly, as %s (the pod's own credential cannot be denied by IAM or by master authorized networks)",
						f.clusterName, covered.Profile, direct.identity())
				}
				client, err := buildKubeClient(f)
				if err != nil {
					return nil, err
				}
				direct.Client = client
				clusters = append(clusters, direct)
			}
		}
	}

	if len(clusters) == 0 {
		switch {
		case f.profilesDir != "" && f.scopeEnabled():
			return nil, fmt.Errorf("no clusters to watch: neither %s nor the scope ConfigMaps yielded any clusters and neither --in-cluster nor --kubeconfig was given", f.profilesDir)
		case f.scopeEnabled():
			return nil, errors.New("no clusters to watch: the scope ConfigMaps yielded no clusters and neither --in-cluster nor --kubeconfig was given")
		default:
			return nil, fmt.Errorf("no clusters to watch: %s contained no Cluster Agent profiles and neither --in-cluster nor --kubeconfig was given", f.profilesDir)
		}
	}
	return clusters, nil
}

// identities renders clusters as "profile=project/location/name" for a log line.
func identities(clusters []targetCluster) string {
	parts := make([]string, 0, len(clusters))
	for _, tc := range clusters {
		parts = append(parts, tc.Profile+"="+tc.identity())
	}
	return strings.Join(parts, ", ")
}

// removeProfile drops the entry discovered from profile, preserving the order of
// the rest. Profile directory names are unique by construction (the Python side
// derives them from the whole project/location/cluster triple), so this removes
// exactly one entry.
func removeProfile(clusters []targetCluster, profile string) []targetCluster {
	kept := make([]targetCluster, 0, len(clusters))
	for _, tc := range clusters {
		if tc.Profile != profile {
			kept = append(kept, tc)
		}
	}
	return kept
}

// runSnapshotLoop periodically triggers a cache persistence snapshot.
func runSnapshotLoop(ctx context.Context, cache *dedupCache, interval time.Duration) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if err := cache.Snapshot(); err != nil {
				log.Printf("dedup snapshot: %v", err)
			}
		}
	}
}
