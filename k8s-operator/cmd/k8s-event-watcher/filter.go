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
	"fmt"
	"log"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// configConnectorReasons are the Event.Reason values Config Connector's
// controller records against a managed resource whose reconcile did not
// succeed, as its monitoring guide lists them
// (docs.cloud.google.com/config-connector/docs/how-to/monitoring-your-resources).
// They are on the shipped reason lists, here and in the entrypoint's --reason,
// because a managed resource that cannot apply is otherwise silent: the
// controller does not crash, logs only on the object, and the resource's
// Ready=False stands until an audit reads it. Updating, UpToDate, Deleting and
// Deleted are the controller's normal states and stay off the list. Two of
// them, configConnectorSettleReasons, are transient by the guide's own
// account and sit in the settle family; the rest are verdicts and fire on
// their first sighting (settleApplies).
var configConnectorReasons = []string{
	"UpdateFailed",
	"DeleteFailed",
	"DependencyNotReady",
	"DependencyNotFound",
	"DependencyInvalid",
	"ManagementConflict",
	"Unmanaged",
	"PreActuationTransformFailed",
	"PostActuationTransformFailed",
}

// configConnectorSettleReasons are the two Config Connector reasons that are
// the normal state of an ordered apply for a while: DependencyNotReady while
// a referenced resource is still being created, and Unmanaged, which the guide
// says can appear transiently when a resource and its namespace's
// ConfigConnectorContext are created together. Held for the settle period, so
// one that clears on the next reconcile is not forwarded. The other seven are
// verdicts (an API refused the change, a reference is missing or malformed,
// another resource owns the Google Cloud resource) and fire at once: a settle
// period measured on one Event object's stamps would otherwise hold a failure
// whose message changes between reconciles forever, since each sighting is
// then a new object with no span.
var configConnectorSettleReasons = stringSet([]string{
	"DependencyNotReady",
	"Unmanaged",
})

// defaultReasons lists the standard Event.Reason values that trigger investigations.
// These cover typical Kubernetes workload and node failures and Config
// Connector's reconcile failures, but operators can override this list via
// the --reason flag.
var defaultReasons = append([]string{
	"CrashLoopBackOff",
	"ImagePullBackOff",
	"ErrImagePull",
	"OOMKilled",
	"FailedMount",
	"FailedScheduling",
	"BackOff",
	"Unhealthy",
	"NetworkNotReady",
	"NodeNotReady",
	"Evicted",
}, configConnectorReasons...)

// filterConfig holds the configuration for event filtering rules.
// Loaded from command-line flags and injected to allow independent unit testing.
type filterConfig struct {
	// allowedReasons specifies which event Reasons to watch.
	// Matches are case-sensitive to match Kubernetes CamelCase conventions.
	allowedReasons map[string]struct{}
	// allowedNamespaces restricts event monitoring to specific namespaces.
	// An empty set matches all namespaces.
	allowedNamespaces map[string]struct{}
	// excludedNamespaces suppresses events from these namespaces.
	// Exclude rules take precedence over allowedNamespaces rules.
	excludedNamespaces map[string]struct{}
	// alertExclude holds the alert-exclude rules in force at start: an event
	// any of them matches opens no incident (gateAlertExcluded). Set after
	// newFilterConfig, from parseAlertExclude. The filter holds its own copy,
	// which --alert-exclude-file replaces (see filter.alertExclude).
	alertExclude []alertExcludeRule
	// unhealthyMinCount specifies the minimum repeat threshold count for "Unhealthy"
	// events before they pass. This prevents transient probe failures from triggering alerts.
	unhealthyMinCount int
	// backoffMinCount is the same leading-edge debounce for the crash-loop family
	// (any event canonicalizing to "CrashLoopBackOff"). A genuine crash loop climbs
	// Event.Count past the threshold within seconds; a startup race that resolves on
	// its own — an image warming on a fresh Autopilot node, a dependency that is not
	// listening yet — typically never gets there. Without this, a single transient
	// BackOff opens a session and alerts before the pod has had a chance to recover.
	//
	// Deliberately scoped to the crash-loop family. The image-pull family is exempt:
	// the common cause there is a bad tag, which is persistent and should fire fast.
	// (That exemption is too coarse — registry 429s and 5xx land in the same family
	// and do self-clear — but splitting it needs error-class classification rather
	// than a reason match, and is tracked separately.)
	backoffMinCount int
	// imagePullTransientMinCount is the same debounce again, for the half of the
	// image-pull family that self-clears. The exemption noted above is too coarse:
	// registry rate limits, 5xx and connection timeouts canonicalize to exactly the
	// same ImagePullBackOff as a bad tag, and kubelet resolves them on its own retry
	// schedule. Gates pullClassRetryable only — terminal and unclassified causes
	// still fire on event #1, so the failure modes this does not recognize behave
	// exactly as they did before it existed.
	imagePullTransientMinCount int
	// failedSchedulingMinCount is the backstop for FailedScheduling when
	// cluster-autoscaler has said nothing about the pod (no autoscaler, or one
	// that has not evaluated it yet). The scheduler retries a pod it cannot
	// place on every cluster change and at least every five minutes, so the
	// count is a number of failed attempts, not a duration: it climbs within
	// seconds while nodes join and every few minutes on a quiet cluster. The
	// count alone is a delay, not a discriminator, which is why the
	// autoscaler's own verdicts take precedence over it below.
	failedSchedulingMinCount int
	// scaleUpHold is how long a TriggeredScaleUp holds the pod's
	// FailedScheduling events, measured from the pod's first TriggeredScaleUp
	// (scaleUpMark.FirstAt) to the event's own last sighting rather than to
	// the wall clock (see failedSchedulingGate for why the two differ after a
	// restart). From the first, not the latest: cluster-autoscaler retries a
	// scale-up that has not delivered, each retry a fresh TriggeredScaleUp,
	// and a hold that restarted on each one would hold a pod in a retry loop
	// for as long as the loop lasts. A ceiling on the hold, not a floor on the
	// alert: it is cluster-autoscaler's own node-provision timeout, past which
	// a pod still pending is stuck whatever the autoscaler last said, and the
	// event is forwarded without the count backstop or the minimum span.
	scaleUpHold time.Duration
	// failedSchedulingMinSpan is how long, by its own first and last
	// sighting, a FailedScheduling with no autoscaler verdict must have
	// lasted before the count backstop passes it. Zero turns the check off.
	// See defaultFailedSchedulingMinSpan.
	failedSchedulingMinSpan time.Duration
	// autopilotScaleToZeroHold enables the hold on an Autopilot cluster that has
	// scaled itself to zero nodes, where GKE's own system pods stay Pending by
	// design and no autoscaler verdict is ever recorded against them. On by
	// default; see autopilotScaleToZero for what it matches and why.
	autopilotScaleToZeroHold bool
	// settle is how long a failure in the settle family has to have lasted,
	// by the event's own first and last sighting, before it is forwarded. Zero
	// turns the gate off. See settleApplies for the family (the reasons that
	// are re-emitted while they last; a one-shot event has no span) and Decide
	// for why the span, not the clock, is what is measured.
	settle time.Duration
}

// filterThresholds carries the count debounces as a named group. They are all
// small positive ints with the same default, so as positional arguments they were
// one transposition away from silently gating the wrong family — a bug no test
// would catch, since every value is individually plausible.
type filterThresholds struct {
	unhealthyMinCount          int
	backoffMinCount            int
	imagePullTransientMinCount int
	failedSchedulingMinCount   int
	// scaleUpHold is the one duration in the group. It rides here rather than
	// as a fifth positional argument for the same reason the counts do, and
	// zero means "the default", as it does for them.
	scaleUpHold time.Duration
	// failedSchedulingMinSpan is --failedscheduling-min-span, on the same
	// terms as settle below: zero means the default, negative turns it off.
	failedSchedulingMinSpan time.Duration
	// disableAutopilotScaleToZeroHold switches the Autopilot scale-to-zero hold
	// off. Phrased as a disable, against the grain of the flag that sets it, so
	// that the zero value is the shipped default here as it is for every count
	// above: a caller that fills in nothing gets the hold, not silence from a
	// gate it never asked to turn off. newFilterConfig does the one negation.
	disableAutopilotScaleToZeroHold bool
	// settle is the settle period (--settle). Zero means the default here as
	// it does for the counts; a negative value turns the gate off, which is
	// how parseFlags passes --settle=0 through (flags.filterThresholds).
	settle time.Duration
}

const (
	// defaultMinCount applies to every debounce that was left unset. Three is the
	// count at which kubelet's retry schedule has visibly failed to resolve something
	// on its own, and is the value --unhealthy-min-count has always used.
	defaultMinCount = 3
	// defaultSettle is how long a failure in the settle family has to have
	// lasted before it is forwarded: the issue's proposal, long enough for
	// kubelet's object-cache warm-up on a fresh node (a BackOff that cleared
	// in 110s is the motivating case) and short against the 5m ceiling of
	// kubelet's own restart back-off, so a real crash loop crosses it on its
	// fourth or fifth back-off.
	defaultSettle = 2 * time.Minute
	// settleQuietSlack is how long past the settle period a held key may go
	// unsighted before the dispatcher counts it self-resolved: kubelet's
	// restart back-off caps at five minutes, so a failure still going is
	// sighted again inside it.
	settleQuietSlack = 5 * time.Minute
	// defaultFailedSchedulingMinCount is five failed scheduling attempts, and
	// deliberately not a time. On a cluster with cluster-autoscaler the
	// verdict on a new pod arrives seconds after its first attempt (measured
	// on Autopilot: TriggeredScaleUp two seconds after the pod, the count at
	// five fourteen seconds after), so the backstop covers the gap before the
	// verdict and the pods the autoscaler never rules on; on a cluster without
	// one, a pod that has failed five attempts is stuck unless capacity frees
	// on its own. The value is the issue's decision, chosen over three
	// (defaultMinCount) to sit past a normal scale-up's first attempts.
	defaultFailedSchedulingMinCount = 5
	// defaultFailedSchedulingMinSpan is how long, by its own first and last
	// sighting, a FailedScheduling with no autoscaler verdict must have lasted
	// before the count backstop passes it (--failedscheduling-min-span). The count alone climbs in seconds whenever the
	// cluster churns: a node scale-down cordons and taints a node and deletes
	// its pods, the scheduler retries the evicted pod's replacement on each
	// change, and no verdict is ever recorded against it (measured live: count
	// five three seconds after the first attempt, the pod placed five seconds
	// later). On the core/v1 recorder (GKE's own schedulers) a pod still stuck
	// is re-sighted at least every five minutes, the scheduler's
	// unschedulable-queue flush, so this delays its card to that sighting and
	// never silences it; on an events.k8s.io/v1 recorder the next sighting is
	// the series refresh, which at the default count already gates the count
	// (failedSchedulingStaleAfter). Measured over 30 days on six clusters,
	// 182 pods with no verdict were Pending for 4s at the median and 65s at
	// the longest, and every one of the 40 the count alone passed scheduled
	// inside 65s; two minutes holds all of them with twice the margin. Any
	// value up to the five-minute flush gives a stuck pod the same worst case.
	defaultFailedSchedulingMinSpan = 2 * time.Minute
	// defaultScaleUpHold is cluster-autoscaler's default max-node-provision-time.
	// A scale-up the autoscaler has not delivered by then is one it has given
	// up on, so a pod still pending past it is forwarded without the count or
	// span backstops.
	defaultScaleUpHold = 15 * time.Minute
	// failedSchedulingStaleAfter is how long the scheduler can go without
	// re-emitting a pod's FailedScheduling before the event describes a pod
	// that is no longer pending. kube-scheduler retries every unschedulable
	// pod at least every five minutes (its unschedulable-queue flush), each
	// retry bumping the event's count and LastTimestamp, so on the core/v1
	// recorder a pod still stuck always has a sighting fresher than this. An
	// events.k8s.io/v1 recorder (upstream kube-scheduler, so GKE Standard)
	// writes a continuing series back to the API server on a 30-minute
	// refresh, so there a stuck pod's sighting can read up to 30 minutes old
	// and this check delays its card to the next refresh (observed live: a
	// declined pod held at "25m13s ago", fired at the refresh six minutes
	// later); it never silences it. The check exists for the
	// informer's initial list: after a restart it replays every event still
	// inside the API server's TTL, and a FailedScheduling whose pod scheduled
	// while the watcher was down arrives with a count past the backstop and a
	// TriggeredScaleUp mark that may by then be older than scaleUpHold. The
	// watcher defers the list's FailedScheduling events until the marks are
	// recorded (watcher.go); this check is the other half, for the events
	// whose mark has aged out of the hold. Three flush intervals, so a slow
	// retry is not mistaken for a stale event.
	failedSchedulingStaleAfter = 15 * time.Minute
	// failedSchedulingLogEvery is how long one FailedScheduling decision's log
	// line stands for a pod before the same decision is logged again. The
	// scheduler bumps the Event's count on every retry of every Pending pod,
	// and each bump is a sighting the gate decides, so a line per sighting is
	// the fleet's Pending pod count times the scheduler's retry rate: seen at
	// about 12,000 lines in four minutes on a 29-cluster fleet, which was
	// enough to OOM-kill the node's logging agent. The gate therefore logs a
	// pod on its first decision, on every change of decision, and again each
	// time this interval has passed with the decision unchanged, so a pod held
	// for an hour is in the log every quarter of it; the per-sighting count
	// stays on k8s_event_watcher_events_filtered_total. The same length as
	// failedSchedulingStaleAfter: a pod unsighted that long is held as no
	// longer pending, so the entry that outlives it has nothing to suppress.
	failedSchedulingLogEvery = failedSchedulingStaleAfter
	// maxFailedSchedulingLogEntries caps the memo behind that: one entry per
	// Pending pod across the fleet, about 250 bytes each with its key, so
	// the cap is about 12 MiB at worst against the watcher's soft memory
	// limit of half a container (memoryLimitFraction). A full memo keeps
	// what it holds and remembers nothing new: a pod it has no room for is
	// logged on every sighting, as every pod was before the memo existed,
	// until a sweep (below) has made room. It never evicts a live entry,
	// because under a working set larger than the cap that would re-log
	// every pod on every sighting and scan the whole memo under the
	// fleet-wide lock each time, which is the flood this memo exists to
	// stop, with a scan added. The cost of a fleet over the cap is therefore
	// one line per sighting for the pods over it, and nothing else; the cap
	// is set well above the Pending count of the fleets seen so far, since
	// the protection ends a few hundred pods above it.
	maxFailedSchedulingLogEntries = 50_000
	// failedSchedulingLogSweepEvery is the least time between two sweeps of
	// expired entries out of a full memo. lookup reclaims an expired entry
	// only when its pod is sighted again, and a pod that scheduled or was
	// deleted never is, so a full memo sweeps the map once; the interval
	// bounds that scan to one a minute however many sightings arrive over
	// the cap. See logFailedSchedulingDecision.
	failedSchedulingLogSweepEvery = time.Minute
	// failedSchedulingLogKeySep joins the project, location, cluster,
	// namespace and UID of a memo key: the cluster's identity rather than
	// its name, because a GKE name is unique only within its project and
	// location and a fleet can watch two clusters named alike. A byte no
	// name can carry, so no field can forge another's boundary.
	failedSchedulingLogKeySep = "\x00"
	// noNodesAvailableMessage is kube-scheduler's ErrNoNodesAvailable text,
	// which it emits only when the cluster has no nodes at all. Every other
	// FailedScheduling carries a fit error naming the nodes it rejected
	// ("0/3 nodes are available: ..."), so this exact string is what separates
	// an empty cluster from a full one. Compared whole rather than as a
	// substring: the scheduler writes it as its own constant with nothing
	// around it, and a substring match would also hold an event from some
	// other writer that quoted it.
	noNodesAvailableMessage = "no nodes available to schedule pods"
	// reasonFailed is kubelet's reason for a container it could not create
	// and for one it created but could not start (events.FailedToCreateContainer
	// and events.FailedToStartContainer are both "Failed").
	reasonFailed = "Failed"
	// reasonCrashLoopBackOff and reasonImagePullBackOff are canonical reason
	// names returned by canonicalizeReason.
	reasonCrashLoopBackOff = "CrashLoopBackOff"
	reasonImagePullBackOff = "ImagePullBackOff"
	// dispatchLogThrottleEvery is the repeat-suppression and per-cluster summary
	// window for hold and suppression logs (settle holds, scale-up marks, dedup
	// suppressions, and FailedScheduling holds). Independent of
	// failedSchedulingStaleAfter so tuning staleness does not change the log
	// throttle window for unrelated gates.
	dispatchLogThrottleEvery           = 15 * time.Minute
	maxDispatchLogEntries              = 50_000
	dispatchLogSuppressedFormat        = "%s [suppressed=%d]"
	dispatchLogClusterSuppressedFormat = "%s [cluster=%s suppressed=%d]"
	dispatchLogStateSettle             = "settle"
	dispatchLogStateDedup              = "dedup"
	dispatchLogKindSettleKey           = "settle"
	dispatchLogKindScaleUpKey          = "scaleup"
	dispatchLogKindDedupKey            = "dedup"
	dispatchLogKindFailedSchedulingKey = "fs"
	// FailedScheduling gate log formats used by failedSchedulingGate.
	fsLogStaleFormat            = "held %s pod=%s/%s (count=%d): last sighting %s ago, the pod is no longer pending"
	fsLogDeclinedFallbackFormat = "%s pod=%s/%s (count=%d): cluster-autoscaler declined to scale up %s ago, %s after this sighting; the scheduler has not retried since, falling back to the count backstop"
	fsLogDeclinedAcceptFormat   = "pass %s pod=%s/%s (count=%d): cluster-autoscaler declined to scale up %s ago, short-circuiting the count backstop"
	fsLogScaleUpHoldFormat      = "held %s pod=%s/%s (count=%d): cluster-autoscaler first triggered a scale-up %s ago, %s before this sighting, holding up to %s"
	fsLogScaleUpExpiredFormat   = "pass %s pod=%s/%s (count=%d): cluster-autoscaler first triggered a scale-up %s ago, %s before this sighting, past the %s hold; bypassing the count and span backstops"
	fsLogAutopilotZeroFormat    = "held %s pod=%s/%s (count=%d): %q on Autopilot cluster %s with no autoscaler verdict — scaled to zero nodes, not a stuck pod"
	fsLogMinCountFormat         = "held %s pod=%s/%s (count=%d < %d, no autoscaler verdict on record)"
	fsLogMinSpanFormat          = "held %s pod=%s/%s (count=%d, lasted %s < %s, no autoscaler verdict on record)"
	// hostIPUnknownMessage opens kubelet's event when building a container's
	// config needs the node's IP (a status.hostIP env var) and the Node
	// carries no InternalIP or ExternalIP: "Error: " (kuberuntime's
	// startContainer) around pkg/util/node's GetNodeHostIPs error. A node the
	// autoscaler is deleting loses its addresses while its DaemonSet pods are
	// still being started. Matched as a prefix so another writer that quotes
	// the text mid-message does not match.
	hostIPUnknownMessage = "Error: host IP unknown; known addresses:"
	// podEtcHostsOpenPrefix and podEtcHostsMissingSuffix bound kubelet's event
	// when building a container's config writes the pod's managed hosts file
	// (makeHostsMount, <root-dir>/pods/<uid>/etc-hosts) after the pod's
	// directory has been removed: os.WriteFile's PathError, "open <path>: no
	// such file or directory", inside startContainer's "Error: ". A pod deleted
	// while kubelet is still starting it, as Autopilot's balloon pods are. The
	// path between is left open because kubelet's --root-dir moves it; the
	// suffix names the pod's etc-hosts, not a host-network pod's /etc/hosts.
	podEtcHostsOpenPrefix    = "Error: open "
	podEtcHostsMissingSuffix = "/etc-hosts: no such file or directory"
)

// dispatchLogKind identifies a repeat-throttled hold or suppression log
// category on filter. Forwarded-alert explanation lines (settle releases and
// FailedScheduling pass lines) are intentionally excluded and stay unthrottled.
type dispatchLogKind uint8

const (
	dispatchLogSettleHold dispatchLogKind = iota
	dispatchLogScaleUpMark
	dispatchLogDedupSuppress
	dispatchLogFailedScheduling
)

func (k dispatchLogKind) keyPrefix() string {
	switch k {
	case dispatchLogSettleHold:
		return dispatchLogKindSettleKey
	case dispatchLogScaleUpMark:
		return dispatchLogKindScaleUpKey
	case dispatchLogDedupSuppress:
		return dispatchLogKindDedupKey
	default:
		return dispatchLogKindFailedSchedulingKey
	}
}

// newFilterConfig creates a new filterConfig, applying defaults for missing values.
func newFilterConfig(reasons []string, allowNamespaces, excludeNamespaces []string, th filterThresholds) filterConfig {
	if len(reasons) == 0 {
		reasons = defaultReasons
	}
	orDefault := func(n int) int {
		if n <= 0 {
			return defaultMinCount
		}
		return n
	}
	failedSchedulingMinCount := th.failedSchedulingMinCount
	if failedSchedulingMinCount <= 0 {
		failedSchedulingMinCount = defaultFailedSchedulingMinCount
	}
	scaleUpHold := th.scaleUpHold
	if scaleUpHold <= 0 {
		scaleUpHold = defaultScaleUpHold
	}
	failedSchedulingMinSpan := th.failedSchedulingMinSpan
	switch {
	case failedSchedulingMinSpan == 0:
		failedSchedulingMinSpan = defaultFailedSchedulingMinSpan
	case failedSchedulingMinSpan < 0:
		failedSchedulingMinSpan = 0
	}
	settle := th.settle
	switch {
	case settle == 0:
		settle = defaultSettle
	case settle < 0:
		settle = 0
	}
	allowedReasons := stringSet(reasons)
	// The Autopilot hold reads "cluster-autoscaler has said nothing about this
	// pod" off the absence of a mark, and a mark is only ever recorded for an
	// event whose reason is allowed: RecordScaleUpMark admits an event only
	// when Decide returns gateScaleUpMark, and Decide stops a reason off the
	// list at gateReason first. With either autoscaler reason missing the
	// watcher cannot hear a verdict at all, so "no verdict" stops meaning what
	// the hold reads it as, and the hold would sit on a pod the autoscaler had
	// actually declined — forever, since it has no count or deadline to fall
	// through to. Every other branch degrades the safe way when a mark is
	// missing, to the count backstop, which fires; this one does not, so it
	// switches itself off instead. The shipped entrypoint passes both reasons;
	// defaultReasons, which applies when --reason is unset, carries neither.
	autopilotScaleToZeroHold := !th.disableAutopilotScaleToZeroHold
	if autopilotScaleToZeroHold && !allowsScaleUpMarks(allowedReasons) {
		log.Printf("k8s-event-watcher: the Autopilot scale-to-zero hold is OFF because --reason does not carry both %s and %s, so the watcher cannot hear every cluster-autoscaler verdict and the hold could not tell an abandoned system pod from a declined one; add both reasons to enable it (--reason is currently %s)",
			reasonTriggeredScaleUp, reasonNotTriggerScaleUp, sortedReasons(allowedReasons))
		autopilotScaleToZeroHold = false
	}
	return filterConfig{
		allowedReasons:             allowedReasons,
		allowedNamespaces:          stringSet(allowNamespaces),
		excludedNamespaces:         stringSet(excludeNamespaces),
		unhealthyMinCount:          orDefault(th.unhealthyMinCount),
		backoffMinCount:            orDefault(th.backoffMinCount),
		imagePullTransientMinCount: orDefault(th.imagePullTransientMinCount),
		failedSchedulingMinCount:   failedSchedulingMinCount,
		scaleUpHold:                scaleUpHold,
		failedSchedulingMinSpan:    failedSchedulingMinSpan,
		autopilotScaleToZeroHold:   autopilotScaleToZeroHold,
		settle:                     settle,
	}
}

// allowsScaleUpMarks reports whether both cluster-autoscaler reasons are on the
// allow-list, so a verdict can reach the memo. Both, not either: a watcher that
// hears only TriggeredScaleUp never learns of a decline, and one that hears
// only NotTriggerScaleUp reads a pod mid-scale-up as unruled. A nil set is the
// "match every reason" case, which no caller produces — newFilterConfig
// substitutes defaultReasons for an empty list before building the set — but
// which answers true rather than panicking if one ever does.
// sortedReasons renders an allow-list for a log line, in a stable order so two
// runs of the same configuration read alike. Only the disable notice above
// uses it: knowing the hold is off because a reason is missing does not say
// which one, and an operator comparing the message against their own --reason
// should not have to guess at the half that is absent.
func sortedReasons(allowedReasons map[string]struct{}) string {
	if len(allowedReasons) == 0 {
		return "empty"
	}
	reasons := make([]string, 0, len(allowedReasons))
	for reason := range allowedReasons {
		reasons = append(reasons, reason)
	}
	sort.Strings(reasons)
	return strings.Join(reasons, ",")
}

func allowsScaleUpMarks(allowedReasons map[string]struct{}) bool {
	if allowedReasons == nil {
		return true
	}
	for _, reason := range []string{reasonTriggeredScaleUp, reasonNotTriggerScaleUp} {
		if _, ok := allowedReasons[reason]; !ok {
			return false
		}
	}
	return true
}

// stringSet converts a slice of strings to a lookup map for fast O(1) checks.
func stringSet(xs []string) map[string]struct{} {
	if len(xs) == 0 {
		return nil
	}
	out := make(map[string]struct{}, len(xs))
	for _, x := range xs {
		if x == "" {
			continue
		}
		out[x] = struct{}{}
	}
	return out
}

// clusterLogKey scopes repeat-suppression summary counters to one watched
// cluster identity and one log category so a burst on one cluster never
// silences or misattributes counts on another.
type clusterLogKey struct {
	project  string
	location string
	cluster  string
	kind     dispatchLogKind
}

// dispatchLogSlot tracks suppressed repeat log counts and a monotonic
// dispatchLogThrottleEvery summary window for one (cluster, category).
// Storing time.Time and comparing with time.Time.Sub preserves Go's monotonic
// clock reading when present so wall-clock step-backs do not silence logs.
type dispatchLogSlot struct {
	mu         sync.Mutex
	active     bool
	last       time.Time
	suppressed int64
}

func (s *dispatchLogSlot) recordSuppressed(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.active || now.Sub(s.last) < 0 {
		s.active = true
		s.last = now
	}
	s.suppressed++
}

func (s *dispatchLogSlot) takeSuppressed(now time.Time) int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.active {
		s.active = true
		s.last = now
		return 0
	}
	elapsed := now.Sub(s.last)
	if elapsed < 0 {
		// Non-monotonic wall clock stepped backward: re-anchor to now so the
		// window recovers within dispatchLogThrottleEvery instead of staying
		// silent for the duration of the backward jump.
		s.last = now
		return 0
	}
	if elapsed < dispatchLogThrottleEvery {
		return 0
	}
	n := s.suppressed
	s.suppressed = 0
	s.last = now
	return n
}

func logDispatch(cluster string, suppressed int64, format string, args ...any) {
	if suppressed > 0 {
		msg := fmt.Sprintf(format, args...)
		if cluster != "" {
			log.Printf(dispatchLogClusterSuppressedFormat, msg, cluster, suppressed)
			return
		}
		log.Printf(dispatchLogSuppressedFormat, msg, suppressed)
		return
	}
	log.Printf(format, args...)
}

// filter evaluates triage events using a filterConfig. One instance serves
// every cluster's dispatcher. The decisions themselves read nothing but the
// event and, for the FailedScheduling gate, the clock; the only state is the
// bounded per-pod log memos (fsLogged for FailedScheduling holds, dispatchLogged
// for settle holds, scale-up marks, and dedup suppressions) and the per-cluster
// repeat-suppression summary slots (clusterSlots), which decide whether a repeat
// decision is written to the log and never what the decision is.
type filter struct {
	cfg filterConfig
	// now is the clock the FailedScheduling gate ages marks and events
	// against. nil means time.Now; tests set it.
	now func() time.Time
	// fsLogged is the per-pod FailedScheduling hold memo used by both Decide
	// and Dispatch (logFailedSchedulingDecision), keyed by cluster identity,
	// namespace, and UID; fsLastSweep tracks expired-entry sweeps. Safe for
	// concurrent callers via fsLogMu.
	fsLogMu     sync.Mutex
	fsLogged    boundedEntries[filterGate]
	fsLastSweep time.Time
	// dispatchLogged extends the same bounded per-pod memo pattern to settle
	// holds, recorded scale-up marks, and dedup suppressions so every pod's
	// first decision and every state change are logged while unchanged repeats
	// within dispatchLogThrottleEvery are suppressed.
	dispatchLogMu     sync.Mutex
	dispatchLogged    boundedEntries[string]
	dispatchLastSweep time.Time
	// clusterSlots tracks suppressed repeat counts per (cluster identity, kind)
	// so summary suffixes carry the cluster name and stay isolated across
	// clusters.
	clusterSlotsMu sync.Mutex
	clusterSlots   map[clusterLogKey]*dispatchLogSlot
	// alertExclude is the alert-exclude rules in force: cfg.alertExclude at
	// start, replaced whole when --alert-exclude-file changes (see
	// reloadAlertExcludeFile). Read from every cluster's delivery goroutine.
	alertExclude atomic.Pointer[[]alertExcludeRule]
}

func (f *filter) clusterSlot(kind dispatchLogKind, ev TriageEvent) *dispatchLogSlot {
	key := clusterLogKey{
		project:  ev.Project,
		location: ev.Location,
		cluster:  ev.Cluster,
		kind:     kind,
	}
	f.clusterSlotsMu.Lock()
	defer f.clusterSlotsMu.Unlock()
	if f.clusterSlots == nil {
		f.clusterSlots = make(map[clusterLogKey]*dispatchLogSlot)
	}
	slot := f.clusterSlots[key]
	if slot == nil {
		slot = &dispatchLogSlot{}
		f.clusterSlots[key] = slot
	}
	return slot
}

func (f *filter) recordSuppressedDispatchLog(kind dispatchLogKind, ev TriageEvent, now time.Time) {
	f.clusterSlot(kind, ev).recordSuppressed(now)
}

func (f *filter) takeSuppressedDispatchLog(kind dispatchLogKind, ev TriageEvent, now time.Time) int64 {
	return f.clusterSlot(kind, ev).takeSuppressed(now)
}

func dispatchLogKey(kind dispatchLogKind, ev TriageEvent, scope string) string {
	return strings.Join([]string{kind.keyPrefix(), ev.Project, ev.Location, ev.Cluster, ev.Namespace, ev.Key.UID, scope}, failedSchedulingLogKeySep)
}

// allowPodDispatchLog checks the per-pod memo for a dispatch-level hold or
// suppression log (settle hold, scale-up mark, or dedup suppression). It returns
// (true, suppressed) for a pod's first sighting, any state change, after
// dispatchLogThrottleEvery elapses, for keyless events, or when the memo is full;
// otherwise it counts one suppressed repeat for the event's cluster and returns
// (false, 0).
func (f *filter) allowPodDispatchLog(kind dispatchLogKind, ev TriageEvent, scope, state string, now time.Time) (bool, int64) {
	now = f.clockOr(now)
	if ev.Key.UID != "" && ev.Namespace != "" && !f.rememberDispatchDecision(kind, ev, scope, state, now) {
		f.recordSuppressedDispatchLog(kind, ev, now)
		return false, 0
	}
	return true, f.takeSuppressedDispatchLog(kind, ev, now)
}

func (f *filter) rememberDispatchDecision(kind dispatchLogKind, ev TriageEvent, scope, state string, now time.Time) bool {
	key := dispatchLogKey(kind, ev, scope)
	f.dispatchLogMu.Lock()
	defer f.dispatchLogMu.Unlock()
	if f.dispatchLogged.max == 0 {
		f.dispatchLogged = newBoundedEntries[string](dispatchLogThrottleEvery, maxDispatchLogEntries)
	}
	return rememberPodDecision(&f.dispatchLogged, &f.dispatchLastSweep, key, state, now)
}

// forgetDispatchDecision clears a pod's remembered state for (kind, scope) when
// the pod transitions out of that hold/suppression (for example on settle
// release or incident open/reopen), so a subsequent hold or dedup logs as a
// state change.
func (f *filter) forgetDispatchDecision(kind dispatchLogKind, ev TriageEvent, scope string) {
	if ev.Key.UID == "" || ev.Namespace == "" {
		return
	}
	key := dispatchLogKey(kind, ev, scope)
	f.dispatchLogMu.Lock()
	defer f.dispatchLogMu.Unlock()
	if f.dispatchLogged.entries != nil {
		delete(f.dispatchLogged.entries, key)
	}
}

func (f *filter) clockOr(fallback time.Time) time.Time {
	if f.now != nil {
		return f.now()
	}
	return fallback
}

func newFilter(cfg filterConfig) *filter {
	f := &filter{
		cfg:            cfg,
		fsLogged:       newBoundedEntries[filterGate](failedSchedulingLogEvery, maxFailedSchedulingLogEntries),
		dispatchLogged: newBoundedEntries[string](dispatchLogThrottleEvery, maxDispatchLogEntries),
		clusterSlots:   make(map[clusterLogKey]*dispatchLogSlot),
	}
	f.setAlertExclude(cfg.alertExclude)
	return f
}

// alertExcludeRules is the alert-exclude rules in force.
func (f *filter) alertExcludeRules() []alertExcludeRule {
	return *f.alertExclude.Load()
}

// setAlertExclude puts rules in force for every event decided after it.
func (f *filter) setAlertExclude(rules []alertExcludeRule) {
	f.alertExclude.Store(&rules)
}

func (f *filter) clock() time.Time {
	if f.now != nil {
		return f.now()
	}
	return time.Now()
}

// filterGate names the rule that rejected an event, or gateAccepted when none did.
// Reported as the "gate" label on k8s_event_watcher_events_filtered_total: the count
// debounces below deliberately swallow events, and without a per-rule counter a
// threshold tuned too tight is indistinguishable from a watcher that has stopped
// receiving anything. The set is closed and small, so it is safe as a metric label.
type filterGate string

const (
	gateAccepted            filterGate = ""
	gateReason              filterGate = "reason"
	gateNamespaceExcluded   filterGate = "namespace_excluded"
	gateNamespaceNotAllowed filterGate = "namespace_not_allowed"
	gateUnhealthyMinCount   filterGate = "unhealthy_min_count"
	gateBackoffMinCount     filterGate = "backoff_min_count"
	gateImagePullTransient  filterGate = "imagepull_transient_min_count"
	// gateSettle is a settle-family event whose own sightings do not yet span
	// the settle period: held, and counted by the dispatcher as forwarded or
	// self-resolved once it is known which (settleMemo).
	gateSettle filterGate = "settle"
	// gateScaleUpMark is a TriggeredScaleUp or NotTriggerScaleUp event: admitted
	// so the dispatcher records the verdict, never forwarded. Counted as filtered
	// because it is; the dispatcher's rate-limited log line says what it was recorded as.
	gateScaleUpMark filterGate = "scaleup_mark"
	// gateScaleUpMarkReporter is a TriggeredScaleUp or NotTriggerScaleUp whose
	// reporter is not cluster-autoscaler (scaleUpReporter): dropped, so it is
	// neither recorded as a verdict nor forwarded. The dispatcher's log line
	// names the reporter it came from.
	gateScaleUpMarkReporter filterGate = "scaleup_mark_reporter"
	// gateScaleUpHold is a FailedScheduling held because cluster-autoscaler is
	// provisioning a node for the pod.
	gateScaleUpHold filterGate = "scaleup_hold"
	// gateFailedSchedulingMinCount is a FailedScheduling held on the count
	// backstop, with no autoscaler verdict on record.
	gateFailedSchedulingMinCount filterGate = "failedscheduling_min_count"
	// gateFailedSchedulingMinSpan is a FailedScheduling past the count
	// backstop whose sightings do not yet span --failedscheduling-min-span,
	// with no autoscaler verdict on record.
	gateFailedSchedulingMinSpan filterGate = "failedscheduling_min_span"
	// gateFailedSchedulingStale is a FailedScheduling the scheduler stopped
	// re-emitting long enough ago that the pod is no longer pending; see
	// failedSchedulingStaleAfter.
	gateFailedSchedulingStale filterGate = "failedscheduling_stale"
	// gateAutopilotScaleToZero is a FailedScheduling on an Autopilot cluster
	// that has no nodes, for a pod NAP has not ruled on: the product scaled
	// the cluster to zero and left its own system pods Pending, which is not
	// an incident. Not keyed on which scheduler reported it — Autopilot runs
	// two and the kube-system addons use the ordinary one. See
	// autopilotScaleToZero.
	gateAutopilotScaleToZero filterGate = "autopilot_scale_to_zero"
	// gateAlertExcluded is an event an --alert-exclude rule matches: its
	// cluster stays in scope for reads, but it opens no incident.
	gateAlertExcluded filterGate = "alert_excluded"
)

// Decide applies the filtering rules in order and returns the first gate that
// rejected the event, or gateAccepted if it passed all of them:
//  1. Reason is allowed.
//  2. Namespace is not explicitly excluded (exclude wins).
//  3. Namespace is in the allowed list (or allowed list is empty), and no
//     --alert-exclude rule matches (gateAlertExcluded). The two
//     cluster-autoscaler verdicts are not checked against the rules: a rule
//     whose reason names one would drop the verdict while leaving the pod's
//     FailedScheduling, which carries another reason, to rule 6 without it.
//  4. Repeat count threshold is met, for the families that flap: "Unhealthy"
//     probe warnings, the crash-loop family, and retryable image pulls.
//  5. The settle family (settleApplies) has lasted the settle period by the
//     event's own first and last sighting, so a failure that clears on its
//     own inside it is not forwarded (gateSettle); the dispatcher measures a
//     repeat blip from its own start while its memo remembers the first.
//     Off at --settle=0.
//  6. FailedScheduling is a stuck pod rather than a scale-up in progress,
//     read from cluster-autoscaler's verdict on the pod when there is one and
//     from the repeat count when there is not (failedSchedulingGate). The two
//     autoscaler verdicts themselves stop here as gateScaleUpMark: they are
//     admitted so the dispatcher can record them, and are never forwarded.
//     One that names a reporter other than cluster-autoscaler stops as
//     gateScaleUpMarkReporter instead and is not recorded: the reason alone
//     would let any event writer that reused the two names hold or release
//     a pod's FailedScheduling.
func (f *filter) Decide(ev TriageEvent) filterGate {
	canonical := canonicalizeReason(ev.Key.Reason, ev.Message)
	appliesSettle := f.cfg.settle > 0 && settleApplies(canonical, ev.Message)
	return f.decideWithCanonical(ev, canonical, appliesSettle, f.clock())
}

// decideWithCanonical runs the exact same gates and per-pod log memo as Decide,
// reusing canonical, appliesSettle, and now that (*dispatcher).Dispatch has
// already computed.
func (f *filter) decideWithCanonical(ev TriageEvent, canonical string, appliesSettle bool, now time.Time) filterGate {
	if gate := f.decideCommon(ev, canonical, appliesSettle); gate != gateAccepted {
		return gate
	}
	if ev.Key.Reason == reasonFailedScheduling {
		return f.failedSchedulingGate(ev, f.clockOr(now))
	}
	return gateAccepted
}

func (f *filter) decideCommon(ev TriageEvent, canonical string, appliesSettle bool) filterGate {
	if f.cfg.allowedReasons != nil {
		if _, ok := f.cfg.allowedReasons[ev.Key.Reason]; !ok {
			return gateReason
		}
	}
	if len(f.cfg.excludedNamespaces) > 0 {
		if _, excluded := f.cfg.excludedNamespaces[ev.Namespace]; excluded {
			return gateNamespaceExcluded
		}
	}
	if len(f.cfg.allowedNamespaces) > 0 {
		if _, allowed := f.cfg.allowedNamespaces[ev.Namespace]; !allowed {
			return gateNamespaceNotAllowed
		}
	}
	if scaleUpVerdictFor(ev.Key.Reason) == scaleUpNone && alertExcluded(f.alertExcludeRules(), ev) {
		return gateAlertExcluded
	}
	if ev.Key.Reason == "Unhealthy" && belowMinCount(ev.Count, f.cfg.unhealthyMinCount) {
		return gateUnhealthyMinCount
	}
	// Matched on the canonical reason, not the wire reason: kubelet's repeating
	// crash-loop signal is Reason=BackOff ("Back-off restarting failed container"),
	// while Reason=CrashLoopBackOff is normally a container waiting-state reason
	// rather than an Event.Reason. Both have to hit this gate, and the same
	// Reason=BackOff must NOT hit it when the message says the back-off is an image
	// pull — canonicalizeReason splits those two apart on exactly that distinction.
	if canonical == reasonCrashLoopBackOff && belowMinCount(ev.Count, f.cfg.backoffMinCount) {
		return gateBackoffMinCount
	}
	// Keyed on the class the dispatcher resolved, not on the message in hand: the
	// event carrying "429 Too Many Requests" and the event that actually backs off
	// are two different events. Only pullClassRetryable is gated — a bad tag and
	// anything unrecognized still fire on event #1.
	if ev.PullClass == pullClassRetryable && belowMinCount(ev.Count, f.cfg.imagePullTransientMinCount) {
		return gateImagePullTransient
	}
	// The settle period, after the counts: a failure has to have repeated AND
	// lasted. Measured on the event's own first and last sighting rather than
	// held on a timer, so a replayed event after a restart reads the same as
	// it did live, and no object is read back: the watcher reaches fleet
	// clusters through the broker's watcher route, which serves no pods. A
	// failure that clears inside the period simply stops being sighted and
	// its span never reaches it; one that keeps going is sighted again, with
	// the same first sighting and a later last one, and is forwarded with
	// both and the count intact. The cost is the next sighting after the
	// period, up to kubelet's 5m back-off ceiling on a long-running crash
	// loop. Zero timestamps fail open, as an unknown count does.
	if appliesSettle && !settled(ev, f.cfg.settle) {
		return gateSettle
	}
	if scaleUpVerdictFor(ev.Key.Reason) != scaleUpNone {
		if ev.Reporter != scaleUpReporter {
			return gateScaleUpMarkReporter
		}
		return gateScaleUpMark
	}
	return gateAccepted
}

// failedSchedulingGate decides whether a FailedScheduling event is a stuck
// pod or the scheduler's normal output while capacity arrives. In order:
//
//   - An event the scheduler stopped re-emitting more than
//     failedSchedulingStaleAfter ago is held whatever else is known: the pod
//     it describes has scheduled or gone, and a pod still pending will be
//     sighted again within minutes with a fresh timestamp. Unknown timestamps
//     fail open, as unknown counts do.
//   - A NotTriggerScaleUp mark passes the event at any count, provided the
//     event was sighted later than the verdict. The autoscaler has ruled it
//     cannot help, so waiting for more repeats only delays the incident. A
//     sighting that does not postdate the verdict is the scheduler's last
//     attempt before the autoscaler ruled: live it was judged when it
//     arrived and is bumped again only on the next retry, after the verdict,
//     but an informer replay after a restart brings it back as it was, and
//     for a pod that was placed or deleted before that retry it is the only
//     object there is. It falls through to the count backstop, as it was
//     judged live, rather than opening a card for a pod that is Running or
//     gone. Later, not at-or-later: the core/v1 recorder stamps to the
//     second, the decline follows the attempt that drew it, and on a fast
//     autoscaler both land in the same second (seen live, both at
//     01:53:25Z, and the replay opened a card for a pod deleted two seconds
//     later), so a sighting in the verdict's own second is read as the
//     attempt that drew it. A retry in that same second waits for the next.
//     Both stamps are read to the second before they are compared: an
//     events.k8s.io/v1 sighting (eventTime, series.lastObservedTime) carries
//     microseconds while the autoscaler's core/v1 stamp is whole seconds, so
//     compared as they are a sighting at 25.400 would read as later than a
//     decline stamped 25 and the replay would pass it on GKE Standard, where
//     upstream kube-scheduler records through the new API.
//   - A TriggeredScaleUp mark holds the event at any count while the event's
//     last sighting is within scaleUpHold of the pod's first TriggeredScaleUp
//     (FirstAt). A node is on its way;
//     the scheduler retries the pod on every cluster change while it joins,
//     and the count reaches any threshold before the node is Ready. The hold
//     runs from the first attempt and not the latest because
//     cluster-autoscaler retries a scale-up that has not delivered and
//     records a fresh TriggeredScaleUp each time: from the latest, a pod in a
//     retry loop (GKE reports it as provisioning in progress, so the
//     ComputeClass metrics miss it too) would be held for as long as the
//     loop lasted. The
//     mark is aged against the sighting and not against the clock because the two
//     differ after a restart: the scheduler stops re-emitting the event when
//     the pod schedules, so a replayed event's sighting is fixed at the end
//     of its scale-up while the clock keeps moving. Aged against the clock,
//     the mark would expire fifteen minutes after the scale-up triggered
//     while the sighting stayed under the staleness check for as long again
//     as the scale-up took, and a restart in that window would open a card
//     for a pod that had been Running for up to fifteen minutes. For a live
//     event the sighting is the present, so the two readings are the same.
//     A pod still pending past the hold is sighted again with a fresh
//     timestamp and is forwarded at any count and any span: it has waited
//     out the autoscaler's own provision timeout since its first attempt,
//     and the count backstop, which restarts at one each time the
//     scheduler's message changes, would only delay it further.
//   - An Autopilot cluster that has scaled itself to zero nodes is held, on
//     three things: the cluster is Autopilot, the message is kube-scheduler's
//     no-nodes text, and no autoscaler verdict is on record
//     (autopilotScaleToZero). Before the count backstop because the count is
//     what it defeats — the scheduler retries these pods forever, so every GKE
//     system pod on such a cluster crosses any threshold and reopens a
//     Critical card on every master upgrade, which renames their UIDs. It
//     runs where it always has, after the scale-up hold and before the pass
//     past it, though a pod with a TriggeredScaleUp on record never matches
//     it: it reads the absence of a verdict.
//   - Otherwise, with no verdict on record or a decline the sighting does not
//     postdate, the count backstop applies, with the same fail-open on zero
//     as the other debounces. The count is one event object's: both recorders
//     start a new object at count 1 when the scheduler's message changes, so
//     a pod whose message churns reaches the threshold later than one whose
//     message holds still. Summing a pod's objects was tried and withdrawn:
//     on the live install it reached five across two objects eight seconds
//     after the pod was created, one second before cluster-autoscaler's
//     TriggeredScaleUp, and opened a card for a pod that scheduled 37 seconds
//     later, while no single object had passed four. The per-object count
//     damps that burst; the price is a slower card on a cluster without an
//     autoscaler while the message keeps changing.
//   - Past the count, the event's own sightings must span
//     --failedscheduling-min-span. A scale-down drain records no verdict and
//     drives the count to five in seconds, for a pod placed seconds later.
//     Zero timestamps fail open, as the settle gate's do; zero turns it off.
//
// The scale-up hold and the span are measured on the event's own stamps,
// never on the watcher's clock, so a replay after a restart reads as it did
// live; the span is the only hold on an event's age with no verdict on record.
// Both Decide and Dispatch run through this gate and logFailedSchedulingDecision:
// every pod's first hold and every hold transition are logged, unchanged repeats
// within failedSchedulingLogEvery are suppressed and counted per cluster, and
// accepted-alert explanations (such as a declined scale-up pass) are always
// logged unthrottled. The gate labels on k8s_event_watcher_events_filtered_total
// always count every sighting.
func (f *filter) failedSchedulingGate(ev TriageEvent, now time.Time) (gate filterGate) {
	// Noted, not formatted: repeated holds for the same pod are dropped by
	// logFailedSchedulingDecision, so formatting waits for the lines that emit.
	var lines []notedLine
	note := func(format string, args ...any) {
		lines = append(lines, notedLine{format: format, args: args})
	}
	defer func() { f.logFailedSchedulingDecision(ev, gate, now, lines) }()
	if !ev.LastSeen.IsZero() && now.Sub(ev.LastSeen) > failedSchedulingStaleAfter {
		note(fsLogStaleFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, now.Sub(ev.LastSeen).Round(time.Second))
		return gateFailedSchedulingStale
	}
	// Kept as a flag instead of returning inside case scaleUpTriggered so
	// autopilotScaleToZero stays ahead of the pass-through if its
	// Verdict == scaleUpNone precondition is ever relaxed; the two are mutually
	// exclusive today.
	pastScaleUpHold := false
	var firstAt time.Time
	var sinceFirst time.Duration
	switch ev.ScaleUp.Verdict {
	case scaleUpDeclined:
		if !ev.LastSeen.IsZero() && !ev.LastSeen.Truncate(time.Second).After(ev.ScaleUp.At.Truncate(time.Second)) {
			note(fsLogDeclinedFallbackFormat,
				ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, now.Sub(ev.ScaleUp.At).Round(time.Second), ev.ScaleUp.At.Sub(ev.LastSeen).Round(time.Second))
			break
		}
		note(fsLogDeclinedAcceptFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, now.Sub(ev.ScaleUp.At).Round(time.Second))
		return gateAccepted
	case scaleUpTriggered:
		// An event with no timestamp is aged as a live one, as the staleness
		// check treats it: the present is the only sighting it can claim.
		sighting := ev.LastSeen
		if sighting.IsZero() {
			sighting = now
		}
		// FirstAt is set on every mark the memo returns with this verdict;
		// a mark with none (built by hand) is aged from its own stamp, the
		// latest, which holds longer rather than shorter.
		firstAt = ev.ScaleUp.FirstAt
		if firstAt.IsZero() {
			firstAt = ev.ScaleUp.At
		}
		sinceFirst = sighting.Sub(firstAt)
		if sinceFirst <= f.cfg.scaleUpHold {
			note(fsLogScaleUpHoldFormat,
				ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, now.Sub(firstAt).Round(time.Second), max(sinceFirst, 0).Round(time.Second), f.cfg.scaleUpHold)
			return gateScaleUpHold
		}
		pastScaleUpHold = true
	}
	if f.cfg.autopilotScaleToZeroHold && autopilotScaleToZero(ev) {
		note(fsLogAutopilotZeroFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, ev.Message, ev.Cluster)
		return gateAutopilotScaleToZero
	}
	if pastScaleUpHold {
		note(fsLogScaleUpExpiredFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, now.Sub(firstAt).Round(time.Second), sinceFirst.Round(time.Second), f.cfg.scaleUpHold)
		return gateAccepted
	}
	if belowMinCount(ev.Count, f.cfg.failedSchedulingMinCount) {
		note(fsLogMinCountFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, f.cfg.failedSchedulingMinCount)
		return gateFailedSchedulingMinCount
	}
	if f.cfg.failedSchedulingMinSpan > 0 && !settled(ev, f.cfg.failedSchedulingMinSpan) {
		note(fsLogMinSpanFormat,
			ev.Key.Reason, ev.Namespace, ev.Name, ev.Count, ev.LastSeen.Sub(ev.FirstSeen).Round(time.Second), f.cfg.failedSchedulingMinSpan)
		return gateFailedSchedulingMinSpan
	}
	return gateAccepted
}

// logFailedSchedulingDecision writes the lines failedSchedulingGate noted for
// a sighting when the decision is worth a line: accepted-alert explanations
// (such as a declined scale-up pass) always log unthrottled and clear any prior
// hold state for the pod; holds log on the pod's first decision, on every
// change of decision, and again once failedSchedulingLogEvery has passed with
// the decision unchanged, attributing suppressed repeat counts to the event's
// cluster on line 0 when the summary window elapses.
//
// An event with no involvedObject UID or namespace names no one pod and is
// not memoised, so every such sighting is logged; filing two hand-made
// events under one key would lose the second's line, and the scale-up memo
// refuses the same key for the same reason (scaleUpMemoKey). A full memo
// remembers no new pod (see maxFailedSchedulingLogEntries): it sweeps its
// expired entries at most once per failedSchedulingLogSweepEvery and, if that
// made no room, writes the lines and keeps nothing.
//
// The lines are written after the lock is released so stderr writes never run
// while fsLogMu is held.
func (f *filter) logFailedSchedulingDecision(ev TriageEvent, gate filterGate, now time.Time, lines []notedLine) {
	if gate == gateAccepted {
		if ev.Key.UID != "" && ev.Namespace != "" {
			f.forgetFailedSchedulingDecision(ev)
		}
		for _, line := range lines {
			log.Printf(line.format, line.args...)
		}
		return
	}
	if ev.Key.UID != "" && ev.Namespace != "" && !f.rememberFailedSchedulingDecision(ev, gate, now) {
		f.recordSuppressedDispatchLog(dispatchLogFailedScheduling, ev, now)
		return
	}
	suppressed := f.takeSuppressedDispatchLog(dispatchLogFailedScheduling, ev, now)
	for i, line := range lines {
		if i == 0 {
			logDispatch(ev.Cluster, suppressed, line.format, line.args...)
			continue
		}
		log.Printf(line.format, line.args...)
	}
}

func failedSchedulingLogKey(ev TriageEvent) string {
	return strings.Join([]string{ev.Project, ev.Location, ev.Cluster, ev.Namespace, ev.Key.UID}, failedSchedulingLogKeySep)
}

func (f *filter) forgetFailedSchedulingDecision(ev TriageEvent) {
	key := failedSchedulingLogKey(ev)
	f.fsLogMu.Lock()
	defer f.fsLogMu.Unlock()
	if f.fsLogged.entries != nil {
		delete(f.fsLogged.entries, key)
	}
}

// rememberFailedSchedulingDecision records gate as the decision last logged
// for the event's pod and reports whether that is worth a line: false when
// the memo already holds this decision for the pod inside its life, true
// otherwise, whether or not the memo had room to remember it.
func (f *filter) rememberFailedSchedulingDecision(ev TriageEvent, gate filterGate, now time.Time) bool {
	key := failedSchedulingLogKey(ev)
	f.fsLogMu.Lock()
	defer f.fsLogMu.Unlock()
	return rememberPodDecision(&f.fsLogged, &f.fsLastSweep, key, gate, now)
}

// rememberPodDecision records state for key inside entries (caller holds its
// mutex) and reports whether the event should log: false when the memo already
// holds the same state for key inside its TTL without backward clock skew,
// true on a pod's first sighting, any state change, after the TTL elapses, or
// when a full memo has no room after sweeping expired entries.
func rememberPodDecision[V comparable](entries *boundedEntries[V], lastSweep *time.Time, key string, state V, now time.Time) bool {
	last, at, known := entries.lookup(key, now)
	if known && last == state && now.Sub(at) >= 0 {
		return false
	}
	if !known && entries.full() {
		if now.Sub(*lastSweep) >= failedSchedulingLogSweepEvery || now.Sub(*lastSweep) < 0 {
			entries.expire(now)
			*lastSweep = now
		}
		if entries.full() {
			return true
		}
	}
	entries.store(key, state, now, now)
	return true
}

// notedLine is a log line failedSchedulingGate decided to write, held
// unformatted until logFailedSchedulingDecision knows whether it will be.
type notedLine struct {
	format string
	args   []any
}

// autopilotScaleToZero reports whether a FailedScheduling is the one an
// Autopilot cluster emits for GKE's own system pods once it has scaled itself
// to zero nodes. Three conditions, none of them needing a pod lookup or any
// state the filter does not already hold:
//
//   - the cluster is Autopilot, which the watcher knows from the describe call
//     discovery already makes for every profile cluster. This is the condition
//     that keeps the hold off a Standard cluster with no nodes, where zero
//     nodes is a fault rather than the product working as designed;
//
//   - the message is kube-scheduler's no-nodes text, which it emits only with
//     no nodes at all — a pod that does not fit the nodes there are gets a fit
//     error instead and is unaffected;
//
//   - cluster-autoscaler has said nothing about the pod. This is the condition
//     that bounds the hold, and it is deliberately a state rather than a count
//     or a deadline: the scheduler retries these pods forever, so any ceiling
//     would re-open the same card on a longer timescale. Node auto-provisioning
//     rules on a real workload within seconds — measured on a zero-node
//     Autopilot cluster, a user pod drew the same no-nodes message at one
//     second and a TriggeredScaleUp at twenty-eight, had a node at sixty and
//     was Running at ninety — so the pods it has said nothing about are the
//     ones GKE itself has given up placing. A later NotTriggerScaleUp still
//     passes the event at any count and a TriggeredScaleUp still holds it on
//     its own terms: both reach this function with a verdict, and both miss
//     it. The same measurement showed the system pods picking up verdicts of
//     their own as soon as that node was on its way, so they leave this gate
//     the moment the cluster stops being at zero.
//
//     What this does not cover is a restart: the verdict memo is in-process,
//     so until the autoscaler re-emits, a pod whose verdict the watcher has
//     forgotten reads as unruled and is held. That window is the autoscaler's
//     scan interval, and it is the one direction this gate fails in that the
//     others do not — losing a mark sends every other branch to the count
//     backstop, which fires.
//
// Deliberately not keyed on the reporter, which is what the issue proposed and
// what a first cut did. Autopilot runs two schedulers and the split does not
// fall where the name suggests: measured on a real zero-node Autopilot cluster,
// twelve of its fifteen pending system pods — kube-dns, metrics-server,
// event-exporter-gke, l7-default-backend among them — are pinned to
// "default-scheduler", and only the three outside kube-system report
// "gke.io/optimize-utilization-scheduler". A reporter match would have held
// three of the fifteen and left the rest opening a card each.
//
// Together the three are the product working as designed. The cost of being
// wrong is bounded on the other side too: a user workload scheduled onto such
// a cluster is exactly what makes NAP rule on a pod, so the first real pod to
// arrive leaves this signature.
func autopilotScaleToZero(ev TriageEvent) bool {
	return ev.ScaleUp.Verdict == scaleUpNone &&
		ev.Autopilot &&
		strings.TrimSpace(ev.Message) == noNodesAvailableMessage
}

// settleApplies reports whether the canonical reason, and for Failed the
// message, is in the settle family:
// the reasons Autopilot's node churn emits routinely, that clear on their own
// more often than not, and that are re-emitted while they last. The
// crash-loop family is the motivating one (a kubelet object-cache warm-up on
// a fresh node backs a container off for a minute or two); FailedMount and
// Unhealthy are the same shape, retried and re-recorded every few minutes.
// Not in it: NodeNotReady, which the node lifecycle controller records once
// per transition against each pod and never again, so a span measured on
// its own sightings is always zero and the gate would silence it outright;
// OOMKilled and Evicted, which are verdicts rather than retries; the
// image-pull family, whose transient half has its own gate and whose
// terminal half (a bad tag) should fire at once; FailedScheduling, which the
// autoscaler gate reads with a better signal than time; and FailedToDrainNode.
// Of Config Connector's reconcile failures only configConnectorSettleReasons
// are in it: a DependencyNotReady during an ordinary apply of several
// resources clears inside the period, while UpdateFailed and the other
// verdicts fire at once. The family is read on the canonical reason so
// kubelet's Reason=BackOff crash loop is in it and its image-pull BackOff is
// not.
//
// A plain Failed joins it only when the message is one of kubelet's config
// errors (retriedConfigError). A start error stays out because a container
// that was created and failed to start is retried only as its pod's
// restartPolicy allows, so under Never it fails once and a span would never
// reach the period; the other config errors stay out only because the list
// holds the messages seen as noise, and kubelet would retry them too.
func settleApplies(canonicalReason, message string) bool {
	switch canonicalReason {
	case "CrashLoopBackOff", "FailedMount", "Unhealthy":
		return true
	case reasonFailed:
		return retriedConfigError(message)
	}
	_, configConnector := configConnectorSettleReasons[canonicalReason]
	return configConnector
}

// retriedConfigError reports whether a Failed event's message is a config
// error kubelet raises before any container exists. ShouldContainerBeRestarted
// starts a container with no status whatever the restartPolicy, so kubelet
// retries such an error on every pod sync while it lasts and stops only when
// the pod is deleted: a lasting one crosses the settle period, and one whose
// pod went with its node, or was deleted before it started, is never sighted
// again. A list of known messages rather than "every Failed but the start
// errors", so a message not on it still fires on its first sighting.
func retriedConfigError(message string) bool {
	return strings.HasPrefix(message, hostIPUnknownMessage) ||
		(strings.HasPrefix(message, podEtcHostsOpenPrefix) && strings.HasSuffix(message, podEtcHostsMissingSuffix))
}

// settled reports whether the event's own sightings span the settle period.
// An event missing either stamp settles at once: the gate fails open on an
// emitter that stamps nothing, as the counts do on a zero count.
func settled(ev TriageEvent, settle time.Duration) bool {
	if ev.FirstSeen.IsZero() || ev.LastSeen.IsZero() {
		return true
	}
	return ev.LastSeen.Sub(ev.FirstSeen) >= settle
}

// belowMinCount reports whether an event's repeat count falls short of a debounce
// threshold, treating a non-positive count as "this emitter does not populate
// Event.Count" and passing it through.
//
// Failing open matters because these gates are purely subtractive: they exist to
// delay a signal that is expected to arrive again, so the worst case for firing too
// early is one noisy alert, while the worst case for holding is a crash loop nobody
// is ever told about. kubelet populates Count on the events this watcher forwards,
// but the core/v1 Event shape also carries events.k8s.io series events, whose count
// lives on a different field and can surface here as zero. A blind spot on the
// primary failure signal is not an acceptable price for suppressing noise.
func belowMinCount(count, min int) bool {
	return count > 0 && count < min
}
