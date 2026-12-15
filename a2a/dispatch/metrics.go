package dispatch

import (
	"net/http"
	"slices"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The dispatcher's task metrics (docs/designs/profile-pod-telemetry.md, the
// rows "Metrics" and "Health rules"): one count and one duration for each
// task end, by profile, tier, kind and end. The chart's health rule reads
// the dispatcher's own failures from them. The gateway's task counter is
// unchanged: it counts a delegation chain once, under its root, so a profile
// task has no count of its own there.
const (
	// metricsNamespace and metricsSubsystem prefix every series, beside the
	// gateway's kubeagents_a2a_gateway_* names.
	metricsNamespace = "kubeagents"
	metricsSubsystem = "a2a_dispatcher"

	taskEndsName     = "task_ends_total"
	taskDurationName = "task_duration_seconds"
	// workerStatesName counts the state a worker's final renewal named,
	// for the tasks that ended finished: the worker's own word, labelled
	// worker_state so a reader cannot mistake it for an end the dispatcher
	// decided. No health rule, gate or breaker reads it (the approver's
	// condition on the split, docs/designs/profile-pod-telemetry.md).
	workerStatesName = "task_worker_states_total"

	// metricsMaxRequestsInFlight caps concurrent scrapes, as the gateway's
	// listener does (metricsMaxConnections in a2a/gateway/metrics.go).
	metricsMaxRequestsInFlight = 16

	// metricsLabelOther stands in for a kind or a worker state outside the
	// closed list.
	metricsLabelOther = "other"
	// workerStateUnstated is a final renewal that named no state: a worker
	// that predates the field.
	workerStateUnstated = "unstated"
)

// metricsWorkerStateLabels is every value of the worker_state label, for
// seed: the terminal states (lib.TaskState.Terminal), other and unstated.
var metricsWorkerStateLabels = []string{string(lib.StateCompleted), string(lib.StateFailed), string(lib.StateCanceled), string(lib.StateRejected), metricsLabelOther, workerStateUnstated}

// The values of the end label. finished is the worker's final renewal: the
// end label says the task ended and not how, and the state the renewal names
// is the worker's own word, counted apart (workerStatesName). Every
// other end is one the dispatcher decided and wrote itself: a failure, by
// its reason, a cancel (a stop, or an administrator ending the tier), or a
// refusal at admission. A task that waited past its queue timeout is a
// failure, though its terminal is rejected: no slot or ready worker took it,
// which is how a profile whose pods never get Ready shows. The health rule
// reads the failed_ values only.
const (
	EndFinished       = "finished"
	EndFailedDeadline = "failed_deadline"
	EndFailedLease    = "failed_lease"
	EndFailedNoWorker = "failed_no_worker"
	EndFailedQueue    = "failed_queue_timeout"
	EndFailedOther    = "failed_other"
	EndCanceled       = "canceled"
	EndRejected       = "rejected"
)

// metricsKinds is the kind label's closed list: the kinds the operator makes
// a durable for.
var metricsKinds = lib.DispatcherSubmitKinds()

// metricsEnds is every value of the end label, for seed.
var metricsEnds = []string{EndFinished, EndFailedDeadline, EndFailedLease, EndFailedNoWorker, EndFailedQueue, EndFailedOther, EndCanceled, EndRejected}

// taskDurationBuckets spans a quick lookup to the longest profile deadline
// in practice: one second to two hours.
var taskDurationBuckets = []float64{1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200}

// Metrics holds the dispatcher's series on a registry of its own, so a test
// builds as many as it likes and the listener serves only these.
type Metrics struct {
	registry     *prometheus.Registry
	taskEnds     *prometheus.CounterVec
	taskDuration *prometheus.HistogramVec
	workerStates *prometheus.CounterVec
}

// NewMetrics registers the dispatcher's series.
func NewMetrics() *Metrics {
	labels := []string{"profile", "tier", "kind", "end"}
	m := &Metrics{
		registry: prometheus.NewRegistry(),
		taskEnds: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Subsystem: metricsSubsystem, Name: taskEndsName,
			Help: "Profile tasks ended by this dispatcher process, by profile, tier, kind and end. " +
				"finished is the worker's final renewal, whose stated outcome is task_worker_states_total; " +
				"every failed_, canceled and rejected end is the dispatcher's own.",
		}, labels),
		taskDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace, Subsystem: metricsSubsystem, Name: taskDurationName,
			Help: "Seconds from a worker's confirm of a profile task to its end, by profile, tier, kind and end. " +
				"A task that never started (rejected, or canceled before a worker held it) has no duration.",
			Buckets: taskDurationBuckets,
		}, labels),
	}
	m.workerStates = prometheus.NewCounterVec(prometheus.CounterOpts{
		Namespace: metricsNamespace, Subsystem: metricsSubsystem, Name: workerStatesName,
		Help: "The terminal state a worker's final renewal named, for profile tasks that ended finished. " +
			"This is the worker's own word, not checked by the dispatcher; no alert or gate reads it. " +
			"unstated is a final renewal that named none.",
	}, []string{"profile", "tier", "kind", "worker_state"})
	m.registry.MustRegister(m.taskEnds, m.taskDuration, m.workerStates)
	return m
}

// Handler serves the registry's series in the Prometheus exposition format.
func (m *Metrics) Handler() http.Handler {
	return promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{MaxRequestsInFlight: metricsMaxRequestsInFlight})
}

// taskEnded counts one end, and its duration when ran is known (a task a
// worker held). Profile and tier come from the install config, which bounds
// them; a kind outside the closed list counts as other.
func (m *Metrics) taskEnded(profile, tier, kind, end string, ran time.Duration, known bool) {
	if m == nil {
		return
	}
	if !slices.Contains(metricsKinds, kind) {
		kind = metricsLabelOther
	}
	m.taskEnds.WithLabelValues(profile, tier, kind, end).Inc()
	if known {
		m.taskDuration.WithLabelValues(profile, tier, kind, end).Observe(max(ran, 0).Seconds())
	}
}

// seed creates the counter's series for every end of one profile, tier and
// kind at zero. A series that first appears at 1 has no earlier sample, so
// increase() over it misses that first end; a series scraped at zero first
// does not. The dispatcher runs as one pod, and a new pod starts every series
// again, so ends between its start and its first scrape can still be missed.
// That is 16 series per profile and tier, and the worker states 12 more. Durations are not seeded: the health
// rule reads the counter only, and a histogram series is 15 (12 buckets, +Inf,
// sum, count), up to 150 per profile and tier once each held end has occurred.
func (m *Metrics) seed(profile, tier, kind string) {
	if m == nil || !slices.Contains(metricsKinds, kind) {
		return
	}
	for _, end := range metricsEnds {
		m.taskEnds.WithLabelValues(profile, tier, kind, end)
	}
	for _, state := range metricsWorkerStateLabels {
		m.workerStates.WithLabelValues(profile, tier, kind, state)
	}
}

// workerStateOf bounds a worker's stated state to the label's closed list:
// a terminal state as itself, any other text as other, none as none. The
// dispatcher applies it where it reads the renewal, so a worker's text never
// reaches a log line or a map unbounded.
func workerStateOf(state lib.TaskState) lib.TaskState {
	switch {
	case state == "", state.Terminal():
		return state
	}
	return lib.TaskState(metricsLabelOther)
}

// workerStated counts the state a finished task's worker named. A state
// outside the closed list counts as other, none as unstated.
func (m *Metrics) workerStated(profile, tier, kind string, state lib.TaskState) {
	if m == nil {
		return
	}
	if !slices.Contains(metricsKinds, kind) {
		kind = metricsLabelOther
	}
	label := string(state)
	switch {
	case state == "":
		label = workerStateUnstated
	case !state.Terminal():
		label = metricsLabelOther
	}
	m.workerStates.WithLabelValues(profile, tier, kind, label).Inc()
}

// endOf names the end of a terminal the dispatcher wrote, in state with
// reason.
func endOf(state lib.TaskState, reason string) string {
	if reason == ReasonQueueTimeout {
		return EndFailedQueue
	}
	switch state {
	case lib.StateCanceled:
		return EndCanceled
	case lib.StateRejected:
		return EndRejected
	}
	switch reason {
	case ReasonDeadlineExceeded:
		return EndFailedDeadline
	case ReasonLeaseExpired:
		return EndFailedLease
	case ReasonNoWorker:
		return EndFailedNoWorker
	}
	return EndFailedOther
}

// recordStart is when the worker confirmed the task, else its first
// renewal, as deadlineLimit reads it; zero when the record says neither.
func recordStart(rec lib.LeaseRecord) time.Time {
	if !rec.ConfirmedAt.IsZero() {
		return rec.ConfirmedAt
	}
	return rec.RenewedAt
}

// countSettled counts a held task once it is settled. The end the dispatcher
// decided is on the holding (publishTerminalRetry), whether its terminal
// landed or was given up on; a holding with none ended on its worker's final
// renewal.
func (d *Dispatcher) countSettled(h *holding, rec lib.LeaseRecord) {
	end := h.end
	if end == "" {
		end = EndFinished
	}
	start := recordStart(rec)
	d.metrics.taskEnded(h.profile, h.tier, h.kind, end, d.now().Sub(start), !start.IsZero())
	d.recordTaskSpan(h, start, end)
	if end == EndFinished {
		d.metrics.workerStated(h.profile, h.tier, h.kind, h.workerState)
	}
}

// Metrics is the dispatcher's series, for its metrics listener.
func (d *Dispatcher) Metrics() *Metrics { return d.metrics }
