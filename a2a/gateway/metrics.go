package gateway

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"golang.org/x/net/netutil"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The gateway's Prometheus surface: a metrics-only TCP listener of its own,
// copied from the credential broker's (CREDENTIAL_PROXY_METRICS_PORT in
// agents/platform/scripts/credential_proxy.py), so that the collector
// scraping it, and the operator's usage poller, are admitted to a port that
// serves counters (MetricsPath) and a readiness line for the kubelet
// (ReadyzPath) and nothing else.
// The doors keep their own loopback listeners and never serve these series.
// The operator renders A2A_METRICS_PORT from the constant that also declares
// the container port and the collector's ingress rule
// (a2aGatewayMetricsPort in platformagent_a2a_manifests.go); unset means no
// listener, which is what an older operator that declares no port gets.
const (
	// MetricsPath is the counters' path on the metrics listener.
	MetricsPath = "/metrics"

	// ReadyzPath is the readiness path on the same listener: 200 once the
	// gateway has bound its event relay, 503 with the reason until then. The
	// operator's readinessProbe reads it (a2aGatewayReadyzPath).
	ReadyzPath = "/readyz"

	// metricsNamespace and metricsSubsystem prefix every series, so the
	// gateway's sit beside the broker's kubeagents_* names and cannot be
	// mistaken for them.
	metricsNamespace = "kubeagents"
	metricsSubsystem = "a2a_gateway"

	// taskTerminalsName counts every task terminal by state and source; the
	// operator's usage poller reads it under failed and rejected as the
	// next-mode half of status.usage's chatTurnsErroredTotal
	// (docs/designs/usage-counters-producer.md).
	taskTerminalsName       = "task_terminals_total"
	gchatEventsReceivedName = "gchat_events_received_total"
	gchatPullsName          = "gchat_pulls_total"
	// gchatAPIDurationName times each Chat API call the Google Chat adapter
	// makes through the credential proxy's relay, by method and outcome, and
	// gchatRateLimitedName counts the ones answered 429. The event pull and
	// its ack are relay routes, not Chat API calls, and are not timed; the
	// pull is a long poll gchatPullsName already counts.
	gchatAPIDurationName = "gchat_api_request_duration_seconds"
	gchatRateLimitedName = "gchat_api_rate_limited_total"
	// The Teams backend's equivalents: each pull of the broker's Teams queue
	// by outcome and the events it carried; each Bot Framework call the
	// adapter makes through the broker's passthrough, by operation and
	// outcome, and the ones Microsoft answered 429; and how long an activity
	// it takes as a turn took from its own timestamp to the gateway's receipt.
	teamsEventsReceivedName = "teams_events_received_total"
	teamsPullsName          = "teams_pulls_total"
	teamsAPIDurationName    = "teams_api_request_duration_seconds"
	teamsRateLimitedName    = "teams_api_rate_limited_total"
	teamsIngressLagName     = "teams_ingress_lag_seconds"
	chatMessagesName        = "chat_messages_total"
	notifyMarksDroppedName  = "notify_marks_dropped_total"
	// runStepsWriteFailuresName counts the run steps records (#10231) the
	// gateway could not write, by reason (run_steps.go).
	runStepsWriteFailuresName = "run_steps_write_failures_total"
	// childResultsScrubbedName counts the child results the gateway's own
	// scrub changed on their way to a parent (#9807), by path.
	childResultsScrubbedName = "child_results_scrubbed_total"
	// scrubPathChildResult, scrubPathWake, scrubPathFanOut and
	// scrubPathPrimer are the scrub counter's path label: a profile
	// parent's .in (publishChildResult), a session parent's wake
	// (wakeSession), a fan-out's wake (batchChildEnded) and a re-spawned
	// parent's rehydration primer (buildRehydrationPrimer).
	scrubPathChildResult = "child_result"
	scrubPathWake        = "wake"
	scrubPathFanOut      = "fanout"
	scrubPathPrimer      = "primer"
	// capEntriesSignedName is the gateway's own statement of how it mints
	// capability entries (#9150 step 2): 1 when the capability signing seed
	// is configured, so every mint is signed or fails and none is unsigned;
	// 0 when it isn't, so mints are unsigned. The operator records the
	// signed-since gate only while every gateway replica reports 1. A
	// gateway older than this exports no such series.
	capEntriesSignedName = "cap_entries_signed"
	// messagesInboundName counts the chat messages the gateway accepted as
	// turns, by platform: the next-mode half of status.usage's
	// chatMessagesInboundTotal, which the chat_metrics plugin counts for the
	// Hermes-side ingress (docs/designs/usage-counters-producer.md).
	messagesInboundName = "messages_inbound_total"
	// answerFeedbackName counts the ratings chat users gave answers, by
	// platform, rating and answer (feedback.go): the dashboard's 👍/👎
	// series.
	answerFeedbackName = "answer_feedback_total"
	// postFeedbackName counts the ratings chat users gave the posts the agent
	// made on its own (alerts and reports on the chat.notify route), by
	// platform, rating and kind (feedback.go): apart from answer_feedback_total,
	// so a 👎 on a noisy alert reads as noise rather than as a bad answer.
	postFeedbackName = "post_feedback_total"
	// sessionsName counts the conversations the gateway minted a session
	// record for, by platform: the next-mode chat half of status.usage's
	// sessionsTotal, beside the watcher's triage sessions and the
	// session_store plugin's count for the Hermes-side ingress
	// (docs/designs/usage-counters-producer.md).
	sessionsName = "sessions_total"
	// eventReportsName counts event trigger reports settled by the gateway, by
	// trigger and status, at most once per settled outcome after this process
	// wins its record write (a gateway that stops between the store write and
	// the increment, or recovers a lost write ack via read-back, does not count
	// that outcome, so totals can undercount slightly and never overcount);
	// the operator's usage poller folds trigger="event-watcher/ccc-stockout"
	// into status.usage's stockoutReportsPostedTotal and
	// stockoutReportsStoredNoHomeTotal (docs/designs/usage-counters-producer.md).
	eventReportsName = "event_reports_total"
	// processStartTimeName is the gauge the operator's usage poller reads to
	// tell a gateway that restarted in place from a counter that fell for
	// another reason: the Go process collector's name, but captured once at
	// start and never re-derived, as the broker, the event watcher and the
	// chat_metrics plugin serve it (docs/designs/usage-counters-producer.md,
	// "Resets"). Unprefixed: it is the process's, not the gateway's.
	processStartTimeName = "process_start_time_seconds"
	// peopleSeenName is the gauge of distinct chat people seen in each
	// window (people.go); it serves no sample until the people map holds
	// the bucket.
	peopleSeenName = "people_seen"
	// peopleSeenHelp is peopleSeenName's help text.
	peopleSeenHelp = "Distinct people whose last verified chat turn, within an hour, is inside the window."
	// slackConnectedName is the gauge of the Slack adapter's Socket Mode
	// connection, 1 while the websocket is up and 0 from a drop or a
	// reconnect until it is up again; slackLastEventName is when the adapter
	// last received an event or a click from Slack. Neither serves a sample
	// unless a Slack adapter runs (slackCollector): a gateway on another
	// backend never arms them, and a replica whose adapter stopped with its
	// context, as on losing the lease, disarms them, so neither adds to a max
	// over the install.
	slackConnectedName = "slack_connected"
	slackConnectedHelp = "1 while the Slack adapter's Socket Mode connection is up, 0 from a drop or a reconnect until it is up again; no sample unless a Slack adapter runs."
	slackLastEventName = "slack_last_event_timestamp_seconds"
	slackLastEventHelp = "When the Slack adapter last received an event or an interactive payload from Slack, in seconds since the unix epoch; no sample until the first."
	// slackIngressLagName is how long a Slack message or click took to reach
	// the gateway: its arrival time less the event's own timestamp (a
	// message's event_ts, a click's action_ts), so a slow Socket Mode leg
	// shows apart from the agent's own time. slackAPIDurationName times each
	// Slack Web API call the adapter makes, by method and outcome, and
	// slackRateLimitedName counts the ones Slack answered 429.
	slackIngressLagName  = "slack_ingress_lag_seconds"
	slackAPIDurationName = "slack_api_request_duration_seconds"
	slackRateLimitedName = "slack_api_rate_limited_total"
	// slackFirstAckName is how long a Slack ask waited for its first receipt:
	// from the adapter receiving the message to its arrival reaction landing
	// (the reactions call succeeded). Ingress lag before it
	// and the agent's own time after it are measured apart.
	slackFirstAckName = "slack_first_ack_seconds"
	// The profile supervisor gate a reader runs with (#5301), so it shows
	// outside the log line: the cutoff as a timestamp, by where it came from
	// (lib.CutoffSource*), 0 when unset; whether the operator's profile
	// names are loaded, and when they were last read; and the five-token
	// messages the gate refused.
	profileCutoffName      = "profile_supervisor_cutoff_timestamp_seconds"
	profileCutoffHelp      = "The profile supervisor cutoff this gateway runs with, in seconds since the unix epoch, 0 when unset; source is env (the operator's value), malformed (a value that did not parse, read as the unix epoch, so every five-token terminal on a profile task is refused) or unset."
	profileNamesName       = "profile_names_loaded"
	profileNamesHelp       = "1 when the operator's profile names file is loaded, 0 when it is not; with a cutoff set and no names loaded, every addressee reads as a profile."
	profileNamesLoadedName = "profile_names_last_load_timestamp_seconds"
	profileNamesLoadedHelp = "When this gateway last read the operator's profile names file, changed or not, in seconds since the unix epoch, 0 when never; it is re-read every 30 seconds, so a value that stops moving is reads failing and the names last read kept."
	profileDropsName       = "profile_supervisor_drops_total"
	profileDropsHelp       = "Five-token supervisor messages this gateway's reads refused as a profile task's terminal; one message read three times counts three."

	// The label names. Every value under them comes from a closed list
	// below, never from a task, a conversation or an executor's text, so
	// nothing a chat user or an executor sends can grow the series set.
	labelState    = "state"
	labelSource   = "source"
	labelOutcome  = "outcome"
	labelPlatform = "platform"
	labelRating   = "rating"
	labelAnswer   = "answer"
	labelKind     = "kind"
	labelWindow   = "window"
	labelMethod   = "method"
	labelReason   = "reason"
	labelTrigger  = "trigger"
	labelStatus   = "status"
	// The trigger label's closed allowlist on event_reports_total: the
	// built-in watcher event triggers, never a cluster, ComputeClass,
	// webhook sender or session value. Any other event trigger (including
	// alert-webhook/<sender>) lands under metricsLabelOther.
	eventTriggerCCCStockout = "event-watcher/ccc-stockout"
	eventTriggerK8sEvent    = "event-watcher/k8s-event"
	eventTriggerGitopsDrift = "drift-detector/gitops-drift"
	// The Slack API outcomes: ok (a 2xx), rate_limited (a 429) and error
	// (any other status, or no response at all). Slack answers most API
	// errors 200 with ok false; those read ok here, as the call's latency
	// is what this series is for.
	slackAPIOK          = "ok"
	slackAPIRateLimited = "rate_limited"
	slackAPIError       = "error"
	// The Chat API outcomes, under the Slack ones' names: ok (the relay
	// answered 200 with the API's response), rate_limited (the Chat API's 429,
	// as the relay carries it) and error (any other status, the relay's own
	// 429 included, or no response at all).
	gchatCallOK          = "ok"
	gchatCallRateLimited = "rate_limited"
	gchatCallError       = "error"
	// The Teams passthrough's call outcomes: the same three words, spelled
	// on their own so a change to one backend's cannot move the other's.
	teamsCallOK          = "ok"
	teamsCallRateLimited = "rate_limited"
	teamsCallError       = "error"
	// The platform label's values: the chat backends, under the names the
	// operator's activeInterfaces vocabulary and the chat_metrics plugin use
	// for the ones they share, so one series name reads the same on either
	// ingress. The doors (inject, a2a, a2a-google, a2a-entra) carry programs' turns, not
	// chat, and are not counted.
	platformGoogleChat = "googlechat"
	platformSlack      = "slack"
	platformTeams      = "teams"
	platformDiscord    = "discord"
	platformConsole    = "console"
	// The answer label's values: what the rated message answered with, the
	// chain's own reply or a card's report that settled the ask (TaskRef.CardsAnswer).
	// A rating no session record names the rated task for (unreadable, reaped,
	// or the root aged out of its history) is counted as other.
	answerReply = "reply"
	answerCard  = "card"
	// The kind label's values: what the rated post was, an alert (a keyed
	// home post, whose thread its triage edits) or a report (any other home
	// post: a scheduled or audit report, a digest).
	postKindAlert  = "alert"
	postKindReport = "report"
	// The window label's values: peopleWindowShort and peopleWindowLong.
	peopleWindowShortLabel = "7d"
	peopleWindowLongLabel  = "30d"

	// metricsLabelOther is the bucket for a value outside a closed list.
	// observeTaskTerminal sees only the four final states and the four
	// TerminalSources today; a state or source added later lands here
	// rather than minting a series nobody documented.
	metricsLabelOther = "other"

	// The gchat pull outcomes: a pull that returned an event, one that
	// returned nothing, and one that failed (the relay refused or did not
	// answer, or the pull was never made or could not be read).
	gchatPullEvents = "events"
	gchatPullEmpty  = "empty"
	gchatPullFailed = "failed"
	// The Teams queue's pull outcomes, the same three words spelled on
	// their own.
	teamsPullEvents = "events"
	teamsPullEmpty  = "empty"
	teamsPullFailed = "failed"

	// The chat-message outcomes (spec-a2a-payloads.md, "Chat messages"):
	// rendered, laid out by the backend; text-only, a backend that renders
	// none posted the fallback; refused, a backend that renders them could
	// not hold this one or its API refused it, and the fallback posted;
	// invalid, the message broke a rule and was dropped whole (or, for a
	// mark alone, the mark was), the fallback standing.
	chatRendered = "rendered"
	chatTextOnly = "text_only"
	chatRefused  = "refused"
	chatInvalid  = "invalid"

	// metricsMaxConnections is the broker's METRICS_MAX_CONNECTIONS: at
	// most this many connections are open at once, so a peer that reaches
	// the port cannot spend the gateway's memory one idle connection at a
	// time. A connection past it waits in the kernel's accept queue until
	// one closes. metricsMaxRequestsInFlight holds concurrent renders to the
	// same number, so it cannot fire while the listener caps connections at
	// 16 (each connection serves one request at a time); it is kept so the
	// handler stays bounded if it is ever served without that listener.
	metricsMaxConnections      = 16
	metricsMaxRequestsInFlight = metricsMaxConnections
	// metricsConnectionDeadline is the broker's
	// METRICS_CONNECTION_DEADLINE_SECONDS: how long a peer may take to send
	// a request, and how long the reply may take to write, so no
	// connection holds one of the slots above for longer whatever the peer
	// sends. metricsScrapeTimeout bounds one render inside it; the registry
	// holds a few dozen series, so a render that takes that long is a stuck
	// process.
	metricsConnectionDeadline = 10 * time.Second
	metricsScrapeTimeout      = 5 * time.Second
	// metricsIdleTimeout closes a kept-alive connection between scrapes,
	// which frees its slot; the collector scrapes every 30s and reconnects
	// for free.
	metricsIdleTimeout = 10 * time.Second
	// metricsShutdownGrace is how long the listener waits for an in-flight
	// scrape once the gateway is stopping.
	metricsShutdownGrace = 5 * time.Second
)

// metricsTerminalStates and metricsTerminalSources are the closed lists the
// task-terminal counter's labels are drawn from. Every combination, other
// included, is created at zero, so a dashboard's rate() over a state that
// has never happened reads 0 rather than no data.
var (
	metricsTerminalStates = []lib.TaskState{
		lib.StateCompleted, lib.StateFailed, lib.StateCanceled, lib.StateRejected,
	}
	metricsTerminalSources = []TerminalSource{TerminalFromExecutor, TerminalFromSupervisor, TerminalFromGateway, TerminalNeverStarted}
	metricsGchatOutcomes   = []string{gchatPullEvents, gchatPullEmpty, gchatPullFailed}
	metricsTeamsOutcomes   = []string{teamsPullEvents, teamsPullEmpty, teamsPullFailed}
	metricsChatOutcomes    = []string{chatRendered, chatTextOnly, chatRefused, chatInvalid}
	metricsPlatforms       = []string{platformGoogleChat, platformSlack, platformTeams, platformDiscord, platformConsole}
	metricsRatings         = []string{FeedbackUp, FeedbackDown}
	metricsAnswers         = []string{answerReply, answerCard}
	metricsPostKinds       = []string{postKindAlert, postKindReport}
	metricsScrubPaths      = []string{scrubPathChildResult, scrubPathWake, scrubPathFanOut, scrubPathPrimer}
	// metricsEventReportTriggers and metricsEventReportStatuses are the closed
	// lists for event_reports_total. Every combination (other included) is
	// initialized at zero; non-settled statuses (posting, scheduled_delivery)
	// are never counted on this series.
	metricsEventReportTriggers = []string{eventTriggerCCCStockout, eventTriggerK8sEvent, eventTriggerGitopsDrift}
	metricsEventReportStatuses = []string{
		scheduledPosted, scheduledLocal, scheduledStoredNoHome,
		scheduledPostFailed, scheduledPostUnknown, scheduledSilent, scheduledNoDelivery,
	}
	// metricsRatedPlatforms are the backends that draw rating controls on
	// the posts the agent makes on its own, each given a zero
	// post_feedback_total series per rating and kind;
	// metricsAnswerRatedPlatforms are the ones that draw them on an answer,
	// each given a zero answer_feedback_total series per rating and answer.
	metricsRatedPlatforms       = []string{platformGoogleChat, platformSlack, platformTeams}
	metricsAnswerRatedPlatforms = []string{platformGoogleChat, platformSlack, platformTeams}
	// metricsBackendPlatforms maps each chat backend to its platform label; a
	// backend outside it is a door and is not counted.
	metricsBackendPlatforms = map[string]string{
		gchatBackend:   platformGoogleChat,
		slackBackend:   platformSlack,
		teamsBackend:   platformTeams,
		discordBackend: platformDiscord,
		consoleBackend: platformConsole,
	}
	// metricsSlackAPIMethods are the Slack Web API methods the method label
	// names; a call to any other (a method added later) is counted as other.
	// A shortcut's response_url post goes through its own client and is not
	// timed.
	metricsSlackAPIMethods = []string{
		"chat.postMessage", "chat.update", "chat.postEphemeral",
		"reactions.add", "reactions.remove",
		"views.publish", "views.open",
		"users.info", "conversations.info", "conversations.members", "conversations.open",
		"conversations.replies", "conversations.history",
		"auth.test", "apps.connections.open", "assistant.threads.setSuggestedPrompts",
		slackSessionsSetStatusMethod, slackSessionsRenameMethod,
	}
	// metricsGchatAPIMethods are the Chat API methods the method label names,
	// each its resource path and method joined by dots as the Chat API
	// reference writes it; a call to any other (a method added later) is
	// counted as other.
	metricsGchatAPIMethods = []string{
		"spaces.messages.create", "spaces.messages.patch", "spaces.messages.get",
		"spaces.members.list", "spaces.findDirectMessage", "spaces.setup",
	}
	// metricsSlackIngressBuckets reach from a Socket Mode delivery that is
	// near instant to one a minute late; metricsSlackAPIBuckets from a fast
	// Web API call to the client's 30-second bound (slackAPITimeout).
	metricsSlackIngressBuckets = []float64{0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60}
	metricsSlackAPIBuckets     = []float64{0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30}
	// metricsGchatAPIBuckets are the Slack API buckets, reaching on to the
	// relay client's 45-second bound (gchatRelayTimeout).
	metricsGchatAPIBuckets = []float64{0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 45}
)

// Metrics is the gateway's counters and the private registry that serves
// them. Private rather than prometheus.DefaultRegisterer: a test builds as
// many gateways as it likes, each with counters that start at zero, and the
// listener serves these series and no process or runtime collector nobody
// asked for. A nil *Metrics is valid and counts nothing, so an adapter built
// without one (a test, an embedder) needs no guard at each call.
type Metrics struct {
	registry             *prometheus.Registry
	taskTerminals        *prometheus.CounterVec
	gchatEventsReceived  prometheus.Counter
	gchatPulls           *prometheus.CounterVec
	gchatAPIDuration     *prometheus.HistogramVec
	gchatRateLimited     *prometheus.CounterVec
	teamsEventsReceived  prometheus.Counter
	teamsPulls           *prometheus.CounterVec
	teamsAPIDuration     *prometheus.HistogramVec
	teamsRateLimited     *prometheus.CounterVec
	teamsIngressLag      *prometheus.HistogramVec
	chatMessages         *prometheus.CounterVec
	notifyMarksDropped   prometheus.Counter
	childResultsScrubbed *prometheus.CounterVec
	runStepsFailures     *prometheus.CounterVec
	messagesInbound      *prometheus.CounterVec
	answerFeedback       *prometheus.CounterVec
	postFeedback         *prometheus.CounterVec
	sessions             *prometheus.CounterVec
	eventReports         *prometheus.CounterVec
	slackIngressLag      *prometheus.HistogramVec
	slackAPIDuration     *prometheus.HistogramVec
	slackFirstAckSecs    *prometheus.HistogramVec
	slackRateLimited     *prometheus.CounterVec
	// processStart is processStartTimeName, set once in NewMetrics and constant
	// for the life of the process by construction.
	processStart prometheus.Gauge
	// capSigned is capEntriesSignedName's value plus one: 0 until New
	// records it, so the series serves no sample before then rather than a
	// false 0; 1 for unsigned mints; 2 for signed ones.
	capSigned atomic.Int32
	// peopleSource is the people desk's count, set once the count is on;
	// unset, the people gauge serves no sample.
	peopleSource atomic.Pointer[peopleCount]
	// slack is the Slack adapter's connection, which the slack gauges serve.
	slack slackConn
	// profileGate is the profile supervisor gate, which the gate series
	// serve once SetProfileSupervisorGate has run.
	profileGate atomic.Pointer[profileGateSource]
}

// profileGateSource is what the profile supervisor gate series read.
type profileGateSource struct {
	gate  lib.ProfileSupervisorGate
	drops func() int64
}

// profileGateCollector serves the profile supervisor gate series: nothing
// until SetProfileSupervisorGate has run.
type profileGateCollector struct {
	m           *Metrics
	cutoff      *prometheus.Desc
	names       *prometheus.Desc
	namesLoaded *prometheus.Desc
	drops       *prometheus.Desc
}

// Describe sends the gate series' Descs.
func (c *profileGateCollector) Describe(ch chan<- *prometheus.Desc) {
	ch <- c.cutoff
	ch <- c.names
	ch <- c.namesLoaded
	ch <- c.drops
}

// Collect emits the cutoff by source, the names' load state and the drops.
func (c *profileGateCollector) Collect(ch chan<- prometheus.Metric) {
	src := c.m.profileGate.Load()
	if src == nil {
		return
	}
	at := 0.0
	if !src.gate.Cutoff.IsZero() {
		at = float64(src.gate.Cutoff.UnixNano()) / float64(time.Second)
	}
	ch <- prometheus.MustNewConstMetric(c.cutoff, prometheus.GaugeValue, at, src.gate.Source)
	loaded := 0.0
	if src.gate.Names.Loaded() {
		loaded = 1
	}
	ch <- prometheus.MustNewConstMetric(c.names, prometheus.GaugeValue, loaded)
	loadedAt := 0.0
	if at := src.gate.Names.LoadedAt(); !at.IsZero() {
		loadedAt = float64(at.UnixNano()) / float64(time.Second)
	}
	ch <- prometheus.MustNewConstMetric(c.namesLoaded, prometheus.GaugeValue, loadedAt)
	var drops int64
	if src.drops != nil {
		drops = src.drops()
	}
	ch <- prometheus.MustNewConstMetric(c.drops, prometheus.CounterValue, float64(drops))
}

// SetProfileSupervisorGate makes gate, and drops (the client's
// ProfileSupervisorDrops), the gate series' source.
func (m *Metrics) SetProfileSupervisorGate(gate lib.ProfileSupervisorGate, drops func() int64) {
	if m == nil {
		return
	}
	m.profileGate.Store(&profileGateSource{gate: gate, drops: drops})
}

// slackConn is the Slack adapter's Socket Mode connection as the adapter last
// reported it, under mu. armed is set while a Slack adapter runs; up is
// whether its socket is connected; lastEvent is when the last event arrived,
// zero before the first.
type slackConn struct {
	mu        sync.Mutex
	armed     bool
	up        bool
	lastEvent time.Time
}

// slackCollector serves slackConnectedName and slackLastEventName from the
// Metrics' slackConn: nothing until a Slack adapter runs.
type slackCollector struct {
	m         *Metrics
	connected *prometheus.Desc
	lastEvent *prometheus.Desc
}

// Describe sends the two Slack gauges' Descs.
func (c *slackCollector) Describe(ch chan<- *prometheus.Desc) {
	ch <- c.connected
	ch <- c.lastEvent
}

// Collect emits the connection gauge while a Slack adapter runs, and the last
// event's time once one has arrived.
func (c *slackCollector) Collect(ch chan<- prometheus.Metric) {
	sc := &c.m.slack
	sc.mu.Lock()
	armed, up, last := sc.armed, sc.up, sc.lastEvent
	sc.mu.Unlock()
	if !armed {
		return
	}
	connected := 0.0
	if up {
		connected = 1
	}
	ch <- prometheus.MustNewConstMetric(c.connected, prometheus.GaugeValue, connected)
	if !last.IsZero() {
		ch <- prometheus.MustNewConstMetric(c.lastEvent, prometheus.GaugeValue, float64(last.UnixNano())/float64(time.Second))
	}
}

// peopleCount reports the distinct people seen in the short and long windows,
// on the source's own clock, and whether the count holds the bucket (ok).
type peopleCount func() (short, long int, ok bool)

// peopleCollector serves peopleSeenName from the Metrics' people source: two
// samples, one per window, while the source reports ok, and none otherwise.
type peopleCollector struct {
	m    *Metrics
	desc *prometheus.Desc
}

// Describe sends the people gauge's one Desc.
func (c *peopleCollector) Describe(ch chan<- *prometheus.Desc) {
	ch <- c.desc
}

// Collect emits the two window samples when a source is set and reports ok.
func (c *peopleCollector) Collect(ch chan<- prometheus.Metric) {
	fn := c.m.peopleSource.Load()
	if fn == nil {
		return
	}
	short, long, ok := (*fn)()
	if !ok {
		return
	}
	ch <- prometheus.MustNewConstMetric(c.desc, prometheus.GaugeValue, float64(short), peopleWindowShortLabel)
	ch <- prometheus.MustNewConstMetric(c.desc, prometheus.GaugeValue, float64(long), peopleWindowLongLabel)
}

// NewMetrics builds the counters on a fresh registry.
func NewMetrics() *Metrics {
	m := &Metrics{
		registry: prometheus.NewRegistry(),
		taskTerminals: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      taskTerminalsName,
			Help:      "Task terminals the gateway delivered to a conversation, by final state and by whose word it was (executor, supervisor, gateway for a task that never reached the bus, gateway-never-started for one no executor took inside the first-event grace).",
		}, []string{labelState, labelSource}),
		gchatEventsReceived: prometheus.NewCounter(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      gchatEventsReceivedName,
			Help:      "Google Chat events the gateway pulled from the credential broker's relay, before parsing or classification.",
		}),
		gchatPulls: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      gchatPullsName,
			Help:      "Pulls of the Google Chat relay, by outcome: events (one arrived), empty (none did), failed (the relay refused or did not answer, or the pull was never made or could not be read).",
		}, []string{labelOutcome}),
		gchatAPIDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      gchatAPIDurationName,
			Help:      "Seconds each Google Chat API call the Google Chat adapter made through the credential broker's relay took, by method (spaces.messages.create, spaces.messages.patch, spaces.members.list, ..., other) and outcome (ok, the relay returned the API's response; rate_limited, a 429 from the Chat API; error, any other status or no response).",
			Buckets:   metricsGchatAPIBuckets,
		}, []string{labelMethod, labelOutcome}),
		gchatRateLimited: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      gchatRateLimitedName,
			Help:      "Google Chat API calls answered 429 (rate limited), by the Chat API as the relay carries its status, by method (spaces.messages.create, spaces.messages.patch, spaces.members.list, ..., other).",
		}, []string{labelMethod}),
		teamsEventsReceived: prometheus.NewCounter(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      teamsEventsReceivedName,
			Help:      "Microsoft Teams activities the gateway pulled from the credential broker's Teams queue, before parsing or classification.",
		}),
		teamsPulls: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      teamsPullsName,
			Help:      "Pulls of the credential broker's Teams queue, by outcome: events (one arrived), empty (none did), failed (the broker refused or did not answer, or the pull could not be read).",
		}, []string{labelOutcome}),
		teamsAPIDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      teamsAPIDurationName,
			Help:      "Seconds each Bot Framework call the Teams adapter made through the credential broker's passthrough took, by method (conversations.activities.create, conversations.activities.update, conversations.activities.reactions.add, conversations.activities.reactions.remove, conversations.create, conversations.members.list, conversations.members.get, other) and outcome (ok, the broker returned Microsoft's response; rate_limited, a 429 from Microsoft; error, any other status or no response).",
			Buckets:   metricsGchatAPIBuckets,
		}, []string{labelMethod, labelOutcome}),
		teamsRateLimited: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      teamsRateLimitedName,
			Help:      "Bot Framework calls Microsoft answered 429 (rate limited), as the credential broker carries its status, by method (conversations.activities.create, conversations.activities.update, conversations.activities.reactions.add, conversations.activities.reactions.remove, conversations.create, conversations.members.list, conversations.members.get, other).",
		}, []string{labelMethod}),
		teamsIngressLag: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      teamsIngressLagName,
			Help:      "Seconds from a Teams activity's own timestamp to the gateway's receipt of it, for an activity it takes as a turn: Microsoft's delivery, the receiver in front of the broker and the broker's queue together; a negative lag (clock skew) is observed as 0 and an activity with no readable timestamp is not observed. No sample until the first.",
			Buckets:   metricsSlackIngressBuckets,
		}, []string{}),
		chatMessages: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      chatMessagesName,
			Help:      "kube-agents.chat/v1 messages the gateway handed a chat adapter or dropped, counted per hand-over, by outcome: rendered (laid out by the backend), text_only (a backend that renders none posted the fallback), refused (the backend could not hold it or its API refused it; the fallback posted), invalid (it broke a rule and was dropped; the fallback posted, or for a bad mark alone the mark was dropped).",
		}, []string{labelOutcome}),
		notifyMarksDropped: prometheus.NewCounter(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      notifyMarksDroppedName,
			Help:      "Conversation notify marks dropped because no chain could be named for them (the notify carried no update key bound to one) while a chain was running in the conversation.",
		}),
		childResultsScrubbed: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      childResultsScrubbedName,
			Help:      "Times the gateway's scrub changed a child's text on its way to a parent, by path: child_result (a profile parent's .in), wake (a session parent's wake), fanout (a fan-out's wake) or primer (a re-spawned parent's rehydration primer). Each scrub counts, so a resend, a heal or a replay of the same text counts again; a non-zero rate means an executor's own scrub let something through, or the two sides disagree on a rule.",
		}, []string{"path"}),
		runStepsFailures: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      runStepsWriteFailuresName,
			Help:      "Finished unattended runs whose steps record (SCHEDULED_RUN_STEPS or EVENT_RUN_STEPS) the gateway could not write, by reason: tasks_read (TASKS did not give the run's events), missing_bucket, refused (the bus's nats.conf lacks the gateway's grant on the bucket, as when the gateway rolled ahead of the operator), full (the bucket is full), timeout, too_large, other. missing_bucket and refused both mean the operator that provisions the buckets and their grants has not rolled out yet. The run's report is written either way.",
		}, []string{labelReason}),
		messagesInbound: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      messagesInboundName,
			Help:      "Chat messages the gateway accepted as turns, by platform (googlechat, slack, teams, discord, console, other), counted before the sender is verified; a door's turns are not chat and are not counted.",
		}, []string{labelPlatform}),
		answerFeedback: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      answerFeedbackName,
			Help:      "Ratings verified chat users gave the gateway's answers, by platform (googlechat, slack, teams, discord, console, other), rating (up, down, other) and answer (reply, the chain's own; card, a card's report that settled the ask; other, no session record names the rated task); counted once per rating change, so a repeated rating and one the gateway did not keep are not counted.",
		}, []string{labelPlatform, labelRating, labelAnswer}),
		postFeedback: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      postFeedbackName,
			Help:      "Ratings verified chat users gave the posts the agent made on its own, by platform (googlechat, slack, teams, discord, console, other), rating (up, down, other) and kind (alert, a keyed home post its triage edits; report, any other home post; other); counted once per rating change, apart from answer_feedback_total.",
		}, []string{labelPlatform, labelRating, labelKind}),
		sessions: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      sessionsName,
			Help:      "Conversations the gateway minted a session for, by the platform of the first message (googlechat, slack, teams, discord, console, other); a conversation is counted once, and a door's are not chat and are not counted.",
		}, []string{labelPlatform}),
		eventReports: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      eventReportsName,
			Help:      "Event trigger reports settled by the gateway, counted at most once per settled outcome after this process wins its record write (a stop between write and increment or a lost write ack can undercount slightly, never overcount), by trigger (event-watcher/ccc-stockout, event-watcher/k8s-event, drift-detector/gitops-drift, other) and status (posted, local, stored_no_home, post_failed, post_unknown, silent, no_delivery, other).",
		}, []string{labelTrigger, labelStatus}),
		slackIngressLag: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      slackIngressLagName,
			Help:      "Seconds from a Slack message's event_ts, or a click's action_ts, to the gateway receiving it over Socket Mode; a negative lag (clock skew) is observed as 0. No sample until the first.",
			Buckets:   metricsSlackIngressBuckets,
			// No labels; a vec so the series appears with the first
			// observation, and a gateway on another backend serves none.
		}, nil),
		slackAPIDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      slackAPIDurationName,
			Help:      "Seconds each Slack Web API call the Slack adapter made took, by method (chat.postMessage, chat.update, reactions.add, ..., other) and outcome (ok, a 2xx including Slack's ok:false answers; rate_limited, a 429; error, any other status or no response).",
			Buckets:   metricsSlackAPIBuckets,
		}, []string{labelMethod, labelOutcome}),
		slackFirstAckSecs: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      slackFirstAckName,
			Help:      "Seconds from the Slack adapter receiving an ask to its arrival reaction landing (the reactions call succeeded); a click, an answer or a steer draws none, and a refused reaction is not counted. No sample until the first.",
			Buckets:   metricsSlackIngressBuckets,
		}, nil),
		slackRateLimited: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace,
			Subsystem: metricsSubsystem,
			Name:      slackRateLimitedName,
			Help:      "Slack Web API calls Slack answered 429 (rate limited), by method (chat.postMessage, chat.update, reactions.add, ..., other).",
		}, []string{labelMethod}),
		processStart: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: processStartTimeName,
			Help: "Start time of the process since unix epoch in seconds, captured once at start.",
		}),
	}
	m.processStart.Set(float64(time.Now().UnixNano()) / float64(time.Second))
	people := &peopleCollector{
		m:    m,
		desc: prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, peopleSeenName), peopleSeenHelp, []string{labelWindow}, nil),
	}
	slackGauges := &slackCollector{
		m:         m,
		connected: prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, slackConnectedName), slackConnectedHelp, nil, nil),
		lastEvent: prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, slackLastEventName), slackLastEventHelp, nil, nil),
	}
	gate := &profileGateCollector{
		m:           m,
		cutoff:      prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, profileCutoffName), profileCutoffHelp, []string{labelSource}, nil),
		names:       prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, profileNamesName), profileNamesHelp, nil, nil),
		namesLoaded: prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, profileNamesLoadedName), profileNamesLoadedHelp, nil, nil),
		drops:       prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, profileDropsName), profileDropsHelp, nil, nil),
	}
	capSigned := &capSignedCollector{
		m:    m,
		desc: prometheus.NewDesc(prometheus.BuildFQName(metricsNamespace, metricsSubsystem, capEntriesSignedName), "1 when every capability entry this gateway mints is signed (the capability signing seed is configured; a mint that can't sign fails), 0 when its mints are unsigned.", nil, nil),
	}
	m.registry.MustRegister(capSigned)
	m.registry.MustRegister(m.taskTerminals, m.gchatEventsReceived, m.gchatPulls, m.gchatAPIDuration, m.gchatRateLimited, m.teamsEventsReceived, m.teamsPulls, m.teamsAPIDuration, m.teamsRateLimited, m.teamsIngressLag, m.chatMessages, m.notifyMarksDropped, m.childResultsScrubbed, m.runStepsFailures, m.messagesInbound, m.answerFeedback, m.postFeedback, m.sessions, m.eventReports, m.slackIngressLag, m.slackAPIDuration, m.slackFirstAckSecs, m.slackRateLimited, m.processStart, people, slackGauges, gate)
	for _, outcome := range metricsChatOutcomes {
		m.chatMessages.WithLabelValues(outcome)
	}
	for _, path := range metricsScrubPaths {
		m.childResultsScrubbed.WithLabelValues(path)
	}
	for _, reason := range metricsRunStepsReasons {
		m.runStepsFailures.WithLabelValues(reason)
	}
	for _, platform := range append(append([]string(nil), metricsPlatforms...), metricsLabelOther) {
		m.messagesInbound.WithLabelValues(platform)
		m.sessions.WithLabelValues(platform)
	}
	for _, state := range append(append([]lib.TaskState(nil), metricsTerminalStates...), metricsLabelOther) {
		for _, source := range append(append([]TerminalSource(nil), metricsTerminalSources...), metricsLabelOther) {
			m.taskTerminals.WithLabelValues(string(state), string(source))
		}
	}
	for _, outcome := range metricsGchatOutcomes {
		m.gchatPulls.WithLabelValues(outcome)
	}
	for _, outcome := range metricsTeamsOutcomes {
		m.teamsPulls.WithLabelValues(outcome)
	}
	for _, platform := range metricsAnswerRatedPlatforms {
		for _, rating := range metricsRatings {
			for _, answer := range metricsAnswers {
				m.answerFeedback.WithLabelValues(platform, rating, answer)
			}
		}
	}
	for _, platform := range metricsRatedPlatforms {
		for _, rating := range metricsRatings {
			for _, kind := range metricsPostKinds {
				m.postFeedback.WithLabelValues(platform, rating, kind)
			}
		}
	}
	for _, trigger := range append(append([]string(nil), metricsEventReportTriggers...), metricsLabelOther) {
		for _, status := range append(append([]string(nil), metricsEventReportStatuses...), metricsLabelOther) {
			m.eventReports.WithLabelValues(trigger, status)
		}
	}
	return m
}

// capSignedCollector serves capEntriesSignedName once it is recorded.
type capSignedCollector struct {
	m    *Metrics
	desc *prometheus.Desc
}

// Describe sends the series' one Desc.
func (c *capSignedCollector) Describe(ch chan<- *prometheus.Desc) {
	ch <- c.desc
}

// Collect emits the series once setCapEntriesSigned has run.
func (c *capSignedCollector) Collect(ch chan<- prometheus.Metric) {
	v := c.m.capSigned.Load()
	if v == 0 {
		return
	}
	ch <- prometheus.MustNewConstMetric(c.desc, prometheus.GaugeValue, float64(v-1))
}

// setCapEntriesSigned records whether this gateway's capability mints are
// signed.
func (m *Metrics) setCapEntriesSigned(signed bool) {
	if m == nil {
		return
	}
	if signed {
		m.capSigned.Store(2)
		return
	}
	m.capSigned.Store(1)
}

// setPeopleSource makes fn the people gauge's source.
func (m *Metrics) setPeopleSource(fn peopleCount) {
	if m == nil {
		return
	}
	m.peopleSource.Store(&fn)
}

// slackDown records the Slack connection as down: the adapter has started and
// not yet connected, Socket Mode is reconnecting, or the adapter's Run failed.
func (m *Metrics) slackDown() {
	m.slackSet(true, false)
}

// slackUp records the Slack connection as up.
func (m *Metrics) slackUp() {
	m.slackSet(true, true)
}

// slackStopped disarms the Slack gauges: the adapter's Run ended because its
// context did, a replica that lost the lease or a gateway shutting down, so
// the replica holds no socket and is not the one to report it. The next Run
// arms them again from down.
func (m *Metrics) slackStopped() {
	if m == nil {
		return
	}
	m.slack.mu.Lock()
	defer m.slack.mu.Unlock()
	m.slack.armed, m.slack.up, m.slack.lastEvent = false, false, time.Time{}
}

// slackSet records whether a Slack adapter runs and whether its socket is up.
func (m *Metrics) slackSet(armed, up bool) {
	if m == nil {
		return
	}
	m.slack.mu.Lock()
	defer m.slack.mu.Unlock()
	m.slack.armed, m.slack.up = armed, up
}

// slackEvent records an event or an interactive payload received from Slack.
func (m *Metrics) slackEvent(now time.Time) {
	if m == nil {
		return
	}
	m.slack.mu.Lock()
	defer m.slack.mu.Unlock()
	m.slack.lastEvent = now
}

// Handler serves the registry in the Prometheus text format.
func (m *Metrics) Handler() http.Handler {
	return promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{
		MaxRequestsInFlight: metricsMaxRequestsInFlight,
		Timeout:             metricsScrapeTimeout,
	})
}

// taskTerminal counts one terminal. Its one caller is observeTaskTerminal,
// which every terminal path reaches once, relayed or declared by the gateway.
func (m *Metrics) taskTerminal(state lib.TaskState, source TerminalSource) {
	if m == nil {
		return
	}
	m.taskTerminals.WithLabelValues(metricsTerminalStateLabel(state), metricsTerminalSourceLabel(source)).Inc()
}

// gchatPull counts one pull of the Chat relay under its outcome, and the
// event it carried when it carried one.
func (m *Metrics) gchatPull(outcome string) {
	if m == nil {
		return
	}
	if outcome == gchatPullEvents {
		m.gchatEventsReceived.Inc()
	}
	m.gchatPulls.WithLabelValues(outcome).Inc()
}

// teamsPull counts one pull of the broker's Teams queue under its outcome,
// and the activity it carried when it carried one.
func (m *Metrics) teamsPull(outcome string) {
	if m == nil {
		return
	}
	if outcome == teamsPullEvents {
		m.teamsEventsReceived.Inc()
	}
	m.teamsPulls.WithLabelValues(outcome).Inc()
}

// chatMessage counts one chat message under its outcome, one of
// metricsChatOutcomes; the callers pass only those constants.
func (m *Metrics) chatMessage(outcome string) {
	if m == nil {
		return
	}
	m.chatMessages.WithLabelValues(outcome).Inc()
}

// notifyMarkDropped counts one conversation notify mark dropped for want of
// a chain to name (applyNotifyMark).
func (m *Metrics) notifyMarkDropped() {
	if m == nil {
		return
	}
	m.notifyMarksDropped.Inc()
}

// runStepsWriteFailed counts one run steps record not written, under its
// reason, one of metricsRunStepsReasons.
func (m *Metrics) runStepsWriteFailed(reason string) {
	if m == nil {
		return
	}
	m.runStepsFailures.WithLabelValues(reason).Inc()
}

// childResultScrubbed counts one scrub that changed a child's text, under its
// route: one of metricsScrubPaths.
func (m *Metrics) childResultScrubbed(path string) {
	if m == nil {
		return
	}
	m.childResultsScrubbed.WithLabelValues(path).Inc()
}

// messageInbound counts one accepted chat message under its platform.
func (m *Metrics) messageInbound(platform string) {
	if m == nil {
		return
	}
	m.messagesInbound.WithLabelValues(platform).Inc()
}

// sessionMinted counts one conversation whose session record this gateway
// created, under its platform. Its one caller is mintSession, on the create
// that won; the loser of a mint race adopts the winner's record and counts
// nothing, so two replicas racing first contact count one session.
func (m *Metrics) sessionMinted(platform string) {
	if m == nil {
		return
	}
	m.sessions.WithLabelValues(platform).Inc()
}

// metricsPlatformLabel is the platform label for a message that arrived
// through backend, and false for a door, whose turns are not chat. A chat
// backend added later without a row lands under other rather than minting
// a series nobody documented.
func metricsPlatformLabel(backend string) (string, bool) {
	if platform, ok := metricsBackendPlatforms[backend]; ok {
		return platform, true
	}
	switch backend {
	case injectBackend, a2aBackend, a2aGoogleBackend, a2aEntraBackend:
		return "", false
	}
	return metricsLabelOther, true
}

// metricsTerminalStateLabel is state if the closed list has it, else other.
func metricsTerminalStateLabel(state lib.TaskState) string {
	for _, known := range metricsTerminalStates {
		if state == known {
			return string(state)
		}
	}
	return metricsLabelOther
}

// metricsTerminalSourceLabel is source if the closed list has it, else other.
func metricsTerminalSourceLabel(source TerminalSource) string {
	for _, known := range metricsTerminalSources {
		if source == known {
			return string(source)
		}
	}
	return metricsLabelOther
}

// MetricsServer is the metrics-only listener: MetricsPath, plus ReadyzPath
// for the kubelet, on its own port, so the NetworkPolicy rule that admits the
// collector to it admits the collector and the operator to counters and a
// readiness line (whether the relay has bound) and nothing else.
type MetricsServer struct {
	listen  string
	metrics *Metrics
	log     *slog.Logger

	// listener, when set, is an already-bound listener Run serves on
	// instead of binding listen. Test injection only.
	listener net.Listener

	// readiness answers ReadyzPath; nil answers ready (SetReadiness).
	readiness func() (bool, string)
}

// SetReadiness sets what ReadyzPath reports: the gateway's Readiness. Call
// before Run.
func (s *MetricsServer) SetReadiness(readiness func() (bool, string)) { s.readiness = readiness }

// serveReadyz answers ReadyzPath: 200 or 503, with the reason as the body so
// a probe failure in `kubectl describe` and a curl both say what it waits on.
func (s *MetricsServer) serveReadyz(w http.ResponseWriter, _ *http.Request) {
	ready, reason := true, "ready"
	if s.readiness != nil {
		ready, reason = s.readiness()
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	if !ready {
		w.WriteHeader(http.StatusServiceUnavailable)
	}
	fmt.Fprintln(w, reason)
}

// NewMetricsServer builds the listener for a port. It binds every interface,
// unlike the doors' loopback binds, because its callers, the collector and
// the operator's poller, are on the pod network; what keeps anyone else off
// it is the NetworkPolicy, and
// what it serves is counters and a readiness line.
func NewMetricsServer(port int, metrics *Metrics, log *slog.Logger) (*MetricsServer, error) {
	if port < metricsPortMin || port > metricsPortMax {
		return nil, fmt.Errorf("metrics listener port %d is not in %d-%d", port, metricsPortMin, metricsPortMax)
	}
	if metrics == nil {
		return nil, fmt.Errorf("metrics listener needs the gateway's metrics")
	}
	if log == nil {
		log = slog.Default()
	}
	return &MetricsServer{listen: fmt.Sprintf(":%d", port), metrics: metrics, log: log}, nil
}

// Run serves MetricsPath and ReadyzPath until ctx is done. Every other path is 404, and
// every method on it but GET (and the HEAD the mux answers with it) 405.
func (s *MetricsServer) Run(ctx context.Context) error {
	mux := http.NewServeMux()
	mux.Handle(http.MethodGet+" "+MetricsPath, s.metrics.Handler())
	mux.HandleFunc(http.MethodGet+" "+ReadyzPath, s.serveReadyz)
	srv := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: metricsConnectionDeadline,
		ReadTimeout:       metricsConnectionDeadline,
		WriteTimeout:      metricsConnectionDeadline,
		IdleTimeout:       metricsIdleTimeout,
	}

	ln := s.listener
	if ln == nil {
		var err error
		ln, err = net.Listen("tcp", s.listen)
		if err != nil {
			return fmt.Errorf("metrics listener on %s: %w", s.listen, err)
		}
	}
	ln = netutil.LimitListener(ln, metricsMaxConnections)
	s.log.Info("metrics listening", "address", ln.Addr().String(), "path", MetricsPath)

	errs := make(chan error, 1)
	go func() {
		err := srv.Serve(ln)
		if errors.Is(err, http.ErrServerClosed) {
			err = nil
		}
		errs <- err
	}()

	select {
	case err := <-errs:
		return err
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), metricsShutdownGrace)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
		return nil
	}
}

// answerRated counts one rating. Every label comes from a closed list: a
// platform, rating or answer outside them is counted as other.
func (m *Metrics) answerRated(platform, rating, answer string) {
	if m == nil {
		return
	}
	if !slices.Contains(metricsPlatforms, platform) {
		platform = metricsLabelOther
	}
	if !slices.Contains(metricsRatings, rating) {
		rating = metricsLabelOther
	}
	if !slices.Contains(metricsAnswers, answer) {
		answer = metricsLabelOther
	}
	m.answerFeedback.WithLabelValues(platform, rating, answer).Inc()
}

// postRated counts one rating of a post the agent made on its own. Every
// label comes from a closed list: a platform, rating or kind outside them is
// counted as other.
func (m *Metrics) postRated(platform, rating, kind string) {
	if m == nil {
		return
	}
	if !slices.Contains(metricsPlatforms, platform) {
		platform = metricsLabelOther
	}
	if !slices.Contains(metricsRatings, rating) {
		rating = metricsLabelOther
	}
	if !slices.Contains(metricsPostKinds, kind) {
		kind = metricsLabelOther
	}
	m.postFeedback.WithLabelValues(platform, rating, kind).Inc()
}

// eventReportSettled counts one event trigger report after this process wins
// the store write for its settled outcome (at most once; a stop before the
// increment or a lost write ack undercounts rather than overcounts). Both
// labels come from closed lists; anything outside them lands under other so no
// cluster, ComputeClass, sender or session value can become a label value.
func (m *Metrics) eventReportSettled(trigger, status string) {
	if m == nil {
		return
	}
	m.eventReports.WithLabelValues(metricsEventReportTriggerLabel(trigger), metricsEventReportStatusLabel(status)).Inc()
}

// metricsEventReportTriggerLabel is trigger if the closed list has it, else other.
func metricsEventReportTriggerLabel(trigger string) string {
	if slices.Contains(metricsEventReportTriggers, trigger) {
		return trigger
	}
	return metricsLabelOther
}

// metricsEventReportStatusLabel is status if the closed list has it, else other.
func metricsEventReportStatusLabel(status string) string {
	if slices.Contains(metricsEventReportStatuses, status) {
		return status
	}
	return metricsLabelOther
}
