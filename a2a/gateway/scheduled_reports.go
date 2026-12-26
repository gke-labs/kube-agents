package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"
	"github.com/slack-go/slack"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Unattended delivery (#5618, Track 3; docs/designs/scheduling-on-profiles.md
// section 4): when a schedule trigger's top-level task ends, the relay
// records the run in SCHEDULED_REPORTS and, per the delivery the trigger
// ingress recorded on the run's entry (TaskRef.Delivery), posts the
// report to the install's home channel, or to the schedule's destination
// when the operator's table names one (schedule_destinations.go), or keeps
// it. The record is written
// before any post, so a run that never posts is still on record, and a
// redelivered terminal reads it back rather than posting twice.

// The statuses a scheduled report's record carries.
const (
	// scheduledNoDelivery: the conversation recorded no delivery (a record
	// from before the field), so nothing is posted, as before.
	scheduledNoDelivery = "no_delivery"
	// scheduledLocal: the schedule's delivery mode is local; kept, never posted.
	scheduledLocal = "local"
	// scheduledSilent: a clean run of a silent-when-clean schedule.
	scheduledSilent = "silent"
	// scheduledStoredNoHome: chat delivery when no route of the gateway has
	// a channel for the run: no home channel (the chat.notify route's
	// notifyNoHome), and no destination for the schedule. Kept for a reader
	// to find once one is set, and the task is not failed for it.
	scheduledStoredNoHome = "stored_no_home"
	// scheduledPosting: the post is being tried, or will be again when the
	// terminal is redelivered.
	scheduledPosting = "posting"
	// scheduledPosted: the report is in the channel it was posted to (the
	// record's ChatID).
	scheduledPosted = "posted"
	// scheduledPostFailed: every attempt failed; nothing more is tried.
	scheduledPostFailed = "post_failed"
	// scheduledPostUnknown: a post was started and its outcome never came
	// back (it timed out, or the gateway stopped mid-post); it may be in
	// the channel, so it is not tried again.
	scheduledPostUnknown = "post_unknown"
)

const (
	// alertTriggerPrefix opens the name of an alert route's trigger,
	// alert-webhook/<sender> (docs/designs/inbound-alert-webhook.md, section 7).
	alertTriggerPrefix = "alert-webhook/"
	// scheduledSilentMarker is the whole report of a run that found nothing.
	scheduledSilentMarker = "[SILENT]"
	// scheduledPostAttempts bounds the posts one run makes: a failed post
	// hands the terminal back to the relay (redeliver), and the attempt that
	// reaches this count is the last, which marks the record post_failed.
	// The relay durable itself has no MaxDeliver (lib refuses to bind one
	// that stops redelivering), so the count is the record's own, which
	// survives a gateway failover.
	scheduledPostAttempts = 5
	// scheduledPostRetryDelay is how long a terminal whose post failed waits
	// before it is redelivered: a chat backend's outage outlasts the relay's
	// requeueDelay, and five tries a few seconds apart would all land in it.
	scheduledPostRetryDelay = 30 * time.Second
	// scheduledRecordAttempts bounds the deliveries of a terminal whose
	// record could not be written (no bucket, a KV outage): the record goes
	// before any post, so nothing is posted until it lands, and past this
	// many deliveries the run is given up on, logged.
	scheduledRecordAttempts = 5
	// scheduledKeySeparator joins a record's job key and task id. A KV key
	// is the tail of the subject $KV.SCHEDULED_REPORTS.<key>, so '.' splits
	// it into subject tokens: with each half one token, `<jobKey>.>` lists
	// one schedule's runs. A job key is a DNS-1123 label and a task id is
	// task-<hex>, so neither carries a '.'; one derived from a trigger name
	// has its '.' and '/' replaced (scheduledJobKeyFromTrigger).
	scheduledKeySeparator = "."
	// scheduledPostTimeout bounds one post: the wait for the notify route's
	// answer, and the age past which a post started with no outcome
	// recorded is read as post_unknown. It is cut shorter when the relay
	// batch's own budget (turnTimeout) has less left, less
	// scheduledKVReserve for the outcome's write.
	scheduledPostTimeout = 20 * time.Second
	// scheduledPostStale is the age past which a post started with no
	// outcome recorded, or a day's thread claim never filled in, is read
	// as dead: the post's own time, plus the reserve its thread and
	// outcome writes run in.
	scheduledPostStale = scheduledPostTimeout + scheduledKVReserve
	// scheduledStatusStale is the age past which the status reader
	// (scheduledReportStatus) answers post_unknown for a record still
	// posting. The operator keeps the first final answer it reads, so this
	// waits longer than scheduledPostStale: past a writer whose outcome
	// write is still retrying (each try scheduledKVTimeout, then the
	// read-back), and past another replica's clock running ahead
	// (scheduleClaimSkew).
	scheduledStatusStale = scheduledPostStale + scheduleClaimSkew
	// scheduledKVReserve is what a post leaves of the batch's budget for
	// the record writes after it.
	scheduledKVReserve = 10 * time.Second
	// scheduledKVTimeout bounds each record read or write. The writes run
	// off the batch's context (WithoutCancel), so a post that used up the
	// batch's time still records its outcome.
	scheduledKVTimeout = 5 * time.Second
	// scheduledTextMax bounds a record's report, in bytes: the report is
	// model output, and a record over the bucket's max value size would
	// fail every write and leave the run unrecorded. 24KiB holds a fleet
	// audit's report; past it the text is cut at a rune boundary and
	// scheduledTruncatedNote says so. JSON escaping can grow the stored
	// value (control characters six-fold), which the bucket's
	// --max-value-size allows for.
	scheduledTextMax = 24 << 10
	// scheduledTruncatedNote ends a cut report.
	scheduledTruncatedNote = "\n\n[report truncated: %d bytes not shown; the task's full result is on its stream]"
	// scheduledNoTimeToPost is a record's lastError when its batch had no
	// time left to post and its try could not go back for another.
	scheduledNoTimeToPost = "no time left in the batch to post"
	// scheduledStoredTruncatedNote ends a cut report read from the report
	// store, where the whole report stays.
	scheduledStoredTruncatedNote = "\n\n[report truncated: %d bytes not shown; the full report is in the fleet audit's report store]"
	// scheduledJobKeyFill replaces the characters of a trigger's name that
	// can't stand in one key token. '_' is in no DNS-1123 name, so a derived
	// key can't collide with a schedule's own job key.
	scheduledJobKeyFill = "_"
	// scheduledSourceStore marks a report read from the report store.
	scheduledSourceStore = "store"
	// scheduledCauseNoStoredReport is a record's Cause, and its run's status
	// reason, when the run's schedule stores its report (expectsStoredReport),
	// the run completed, and the report store holds no envelope that run
	// wrote (storedReportFor's miss).
	// It fits the AgentSchedule's run reason pattern. The operator warns on
	// both causes by name (#9934), so they are held, as its constants are, to
	// a2a/lib/testdata/schedule-run-causes.json.
	scheduledCauseNoStoredReport = "no-stored-report"
	// scheduledCauseNoClusterInScope is the Cause in scheduledCauseNoStoredReport's
	// place when the install's scope, as the gateway resolves it for the run's
	// parent, holds no cluster at all (scopeHoldsNoCluster): there was nothing
	// to audit, and the findings document refuses an empty cluster scope, so
	// the run could store nothing (#9372). Decided from the scope, never from
	// what the run said. It fits the same run reason pattern.
	scheduledCauseNoClusterInScope = "no-cluster-in-scope"
	// scheduledCauseScopeListingUnavailable is the Cause in
	// scheduledCauseNoStoredReport's place when the scope is not known to be
	// empty but the run's cluster listing was unavailable: the page of
	// clusters its delegate tool was given at submit listed none, and said it
	// couldn't list them all (TaskRef.ScopeListingUnavailable, #9652): the
	// tool listed no cluster for the run to delegate to. Decided from that
	// page, never from what the run said. It fits the same run reason
	// pattern.
	scheduledCauseScopeListingUnavailable = "scope-listing-unavailable"
	// scheduledOutcomeLostNote is the LastError of a record left saying a
	// post started (lib.ScheduleReportOutcomeLost): the earlier attempt's
	// error, if any, is not why this one's outcome is unknown.
	scheduledOutcomeLostNote = "a post started and its outcome was never recorded; it may be in the channel"
)

// ScheduledReport is one finished run's record in SCHEDULED_REPORTS.
type ScheduledReport struct {
	JobKey      string        `json:"jobKey"`
	TriggerName string        `json:"triggerName,omitempty"`
	Profile     string        `json:"profile,omitempty"`
	TaskID      string        `json:"taskId"`
	FinishedAt  time.Time     `json:"finishedAt"`
	State       lib.TaskState `json:"state"`
	Silent      bool          `json:"silent,omitempty"`
	Text        string        `json:"text"`
	// Chat is the run's kube-agents.chat/v1 card from the report store, laid
	// out by a backend that renders it with Text as its fallback; empty
	// when the report is the run's result (report_store.go).
	Chat json.RawMessage `json:"chat,omitempty"`
	// Source is where the report came from: "store", or empty for the
	// run's result.
	Source string `json:"source,omitempty"`
	// Cause is why a run that completed is failed all the same:
	// scheduledCauseNoStoredReport, scheduledCauseNoClusterInScope when the
	// install's scope holds no cluster, scheduledCauseScopeListingUnavailable
	// when the run's cluster listing was unavailable, or empty. The task's own terminal stays
	// completed; the trigger status reply answers failed with Cause as its
	// reason (handleTriggerStatus). A gateway from before the field ignores
	// it.
	Cause  string `json:"cause,omitempty"`
	Status string `json:"status"`
	// Where the post landed, once posted.
	Platform string `json:"platform,omitempty"`
	ChatID   string `json:"chatId,omitempty"`
	ThreadID string `json:"threadId,omitempty"`
	// LastError and Attempts are the post's failures so far.
	LastError string `json:"lastError,omitempty"`
	Attempts  int    `json:"attempts,omitempty"`
	// DeliveryReason is LastError's class: a lib.ScheduleReport* reason
	// token, set and cleared with LastError (scheduledOutcomeLostNote is
	// the text beside outcome_lost). It is the only part of the failure a
	// trigger status reply carries.
	DeliveryReason string `json:"deliveryReason,omitempty"`
	// PostStartedAt is when the post in flight began, written before it
	// and cleared with its outcome: a record still posting with one older
	// than scheduledPostStale lost its outcome, and is post_unknown.
	PostStartedAt time.Time `json:"postStartedAt,omitzero"`
	// Origin, Creator and Tier say whose run it was, for the readers that
	// decide who may see it (#9345): Origin is the trigger's origin,
	// lib.TriggerOriginBuiltin, lib.TriggerOriginMigrated or
	// lib.TriggerOriginUser, and a user
	// schedule's run (TaskRef.ScheduledRun) carries its creator, the
	// pseudonymous requester its turn ran as, and the creator's tier, both
	// as pinned on its entry at mint. Empty on a record from before the
	// fields, which the console's report read shows to no one: without its
	// origin it can't be told from a user schedule's. A gateway from before
	// the fields ignores them.
	Origin  string         `json:"origin,omitempty"`
	Creator *TaskRequester `json:"creator,omitempty"`
	Tier    string         `json:"tier,omitempty"`
}

// setRunOwner fills the record's Origin, Creator and Tier from the run's
// entry: a user schedule's run is user origin with its creator and tier;
// any other trigger run takes its trigger's origin and names no creator.
func (r *ScheduledReport) setRunOwner(ref TaskRef) {
	if ref.ScheduledRun != "" {
		r.Origin = lib.TriggerOriginUser
		if ref.Requester != nil {
			c := *ref.Requester
			r.Creator = &c
		}
		r.Tier = ref.Tier
		return
	}
	r.Origin = ref.TriggerOrigin
}

// truncateReport cuts text to scheduledTextMax bytes at a rune boundary and
// says how much was cut.
func truncateReport(text string) string {
	return truncateReportWith(text, scheduledTruncatedNote)
}

// truncateStoredReport is truncateReport for a report read from the report
// store, whose cut note points there rather than at the task's stream.
func truncateStoredReport(text string) string {
	return truncateReportWith(text, scheduledStoredTruncatedNote)
}

func truncateReportWith(text, note string) string {
	if len(text) <= scheduledTextMax {
		return text
	}
	cut := scheduledTextMax
	for cut > 0 && !utf8.RuneStart(text[cut]) {
		cut--
	}
	return text[:cut] + fmt.Sprintf(note, len(text)-cut)
}

// settled reports whether the record's status is final: a redelivered
// terminal leaves it as it is and posts nothing.
func (r *ScheduledReport) settled() bool {
	return r.Status != scheduledPosting
}

// scheduledReportKey is the record's KV key: <jobKey>.<taskID>.
func scheduledReportKey(jobKey, taskID string) string {
	return jobKey + scheduledKeySeparator + taskID
}

// scheduledJobKeyFromTrigger is the job key of a run whose conversation
// recorded no delivery: the trigger's name without its source, its '.' and
// '/' replaced so it stays one key token (scheduledKeySeparator).
func scheduledJobKeyFromTrigger(name string) string {
	_, rest, ok := strings.Cut(name, "/")
	if !ok {
		rest = name
	}
	return strings.NewReplacer(".", scheduledJobKeyFill, "/", scheduledJobKeyFill).Replace(rest)
}

// isScheduleConversation reports whether key is a schedule trigger's own
// conversation: trigger:schedule/<ns>/<name>.
func isScheduleConversation(key string) bool {
	return strings.HasPrefix(key, triggerConversationPrefix+lib.TriggerSourceSchedule+"/")
}

// deliversRunReport reports whether a top-level run's terminal goes through
// the scheduled delivery (deliverScheduledReport): every run of a schedule
// trigger, an event trigger's run that named a thread delivery, and an alert
// route's run that named a chat delivery (alertChatRun). An event run's
// conversation is its own (trigger:<source>/<kind>/<token>) and posts
// nothing by the ordinary paths (unpostableTrigger).
func deliversRunReport(rec *SessionRecord, ref TaskRef) bool {
	if isScheduleConversation(rec.Key) {
		return true
	}
	if !strings.HasPrefix(rec.Key, triggerConversationPrefix) {
		return false
	}
	d := ref.Delivery
	if d == nil {
		d = rec.Delivery
	}
	return (d != nil && d.Mode == lib.ScheduleDeliveryThread) || alertChatRun(rec, ref)
}

// alertChatRun reports whether ref is an alert route's run that named a chat
// delivery (docs/designs/alert-route-chat-cards.md, "The thread of an
// incident"): a run on an event trigger's own conversation whose trigger, as
// the ingress recorded it on the run's entry, is alert-webhook/<sender>, and
// whose delivery mode is chat. The run of another event kind with a chat
// delivery is recorded and posts nothing, as before. The post is the text
// of the result, in one thread for the job key (deliverScheduledReport),
// and the delivery's record is kept in EVENT_REPORTS (deliveryStore).
func alertChatRun(rec *SessionRecord, ref TaskRef) bool {
	if !isEventConversation(rec.Key) || !strings.HasPrefix(scheduledRunTriggerName(ref), alertTriggerPrefix) {
		return false
	}
	d := ref.Delivery
	if d == nil {
		d = rec.Delivery
	}
	return d != nil && d.Mode == lib.ScheduleDeliveryChat
}

// scheduledStatusFor is a new record's status for delivery d and whether the
// run was clean.
func scheduledStatusFor(d *lib.ScheduleDelivery, silent bool) string {
	switch {
	case d == nil:
		return scheduledNoDelivery
	case d.Mode == lib.ScheduleDeliveryLocal:
		return scheduledLocal
	case d.SilentWhenClean && silent:
		return scheduledSilent
	default:
		return scheduledPosting
	}
}

// scheduledReportFrom is the seam a run's report comes from: today the
// task's result text (or, for a run that did not complete, the notice the
// conversation would have read), clean when it is exactly [SILENT]. A
// builtin audit's completed run reads its kube-agents.report/v1 report from
// the report store ahead of this (storedReportFor).
func scheduledReportFrom(state lib.TaskState, result, reason string) (text string, silent bool) {
	if state != lib.StateCompleted {
		return terminalNotice(state, reason), false
	}
	if strings.TrimSpace(result) == scheduledSilentMarker {
		return result, true
	}
	if result == "" {
		return completedNonTextResult, false
	}
	return result, false
}

// homePost is where a post to the home channel, or to a schedule's
// destination, landed.
type homePost struct {
	Platform  string
	ChatID    string
	ThreadID  string
	MessageID string
}

// homeReporter posts a report to the install's home channel through the
// chat.notify route (Notifier): homeChannel is the channel a home post goes
// to now, "" for none (the route's notifyNoHome), and postHomeReport posts
// text there. thread is "" for a new message, or the schedule's thread for
// the UTC day (postScheduledReport, schedule_threads.go). incidentSource is
// the incident source of the run that posted the report, which the post is
// kept with for the reply under it (lib.PushedReport.IncidentSource): "" for
// each post that is not an alert route's run.
type homeReporter interface {
	homeChannel() string
	postHomeReport(ctx context.Context, home, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error)
	// Backend is the route's platform, lib's NotifyPlatform name.
	Backend() string
}

// SetHomeReporters points scheduled reports at this term's chat.notify
// routes, in the gateway's order: the first whose platform the schedule's
// destination names takes the post, else the first with a home channel
// (reportRoute, schedule_destinations.go). Call it before RunWith, and again
// each term.
func (g *Gateway) SetHomeReporters(routes ...*Notifier) {
	reporters := make([]homeReporter, 0, len(routes))
	for _, n := range routes {
		if n != nil && n.poster != nil {
			reporters = append(reporters, n)
			// The threads its keyed home posts open, for a thread
			// delivery to name (notify_threads.go): only on an install
			// that takes the mode from some source, so the rest write
			// nothing and need no bucket.
			if len(g.cfg.TriggerThreadSources) > 0 {
				n.setThreadRecorder(g.recordNotifyThread)
			}
		}
	}
	g.setHomeReporters(reporters...)
}

func (g *Gateway) setHomeReporters(reporters ...homeReporter) {
	g.homeReportersMu.Lock()
	defer g.homeReportersMu.Unlock()
	g.homeReporters = reporters
}

// homeReporterFor is the route serving platform and its home channel, or
// nil when no route serves it or it has no home channel. A thread delivery
// names its platform, so it posts through that platform's route whatever
// route a plain report would take first (reportRoute).
func (g *Gateway) homeReporterFor(platform string) (homeReporter, string) {
	g.homeReportersMu.Lock()
	reporters := append([]homeReporter(nil), g.homeReporters...)
	g.homeReportersMu.Unlock()
	for _, r := range reporters {
		if r.Backend() != platform {
			continue
		}
		if home := r.homeChannel(); home != "" {
			return r, home
		}
	}
	return nil, ""
}

// terminalTry is what relayTerminal knows of the delivery that brought the
// terminal: whether it can be handed back for a later try (only one off the
// relay durable, whose server counts its deliveries; not one requeued in
// memory, nor the heal's), and which delivery of the event this is.
type terminalTry struct {
	redeliverable bool
	delivery      uint64
}

// deliverScheduledReport records a schedule trigger's finished top-level run
// and delivers it per the run's Delivery. It reports true when the terminal
// should be handed back to the relay for another try: the record could not
// be written, or the post failed short of its last attempt. The caller then
// ends the terminal there, so its redelivery runs it again.
//
// The post and the record writes have their own clocks: the post at most
// scheduledPostTimeout and never past the batch's budget less
// scheduledKVReserve, the writes off the batch's context. A post that timed
// out may still land (its job can be in the route's worker), so it is
// recorded post_unknown and never handed back.
func (g *Gateway) deliverScheduledReport(ctx context.Context, rec *SessionRecord, ref TaskRef, taskID string, s lib.StatusUpdate, result string, try terminalTry) (redeliver bool) {
	reason := ""
	if s.Status.Message != nil {
		reason = joinTextParts(s.Status.Message.Parts)
	}
	text, silent := scheduledReportFrom(s.Status.State, result, reason)
	report := ScheduledReport{
		TaskID: taskID, Profile: ref.Addressee, FinishedAt: g.scheduleClock().UTC(),
		State: s.Status.State, Silent: silent, Text: truncateReport(text),
	}
	report.TriggerName = scheduledRunTriggerName(ref)
	report.setRunOwner(ref)
	// The run's own delivery, recorded on its entry at submit; the
	// conversation's is the newest submission's, read only for an entry
	// from before the field.
	d := ref.Delivery
	if d == nil {
		d = rec.Delivery
	}
	report.Status = scheduledStatusFor(d, silent)
	// One resolution for the writer here and the status reader
	// (scheduledRunStatus), so the reader finds this record.
	report.JobKey = scheduledRunJobKey(rec, taskID)
	key := scheduledReportKey(report.JobKey, taskID)
	logArgs := []any{"jobKey", report.JobKey, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "conversation", rec.Key}
	isEvent := isEventConversation(rec.Key)
	store := g.deliveryStore(ctx, rec, ref)

	have, rev, err := store.get(key)
	if err != nil {
		return g.scheduledRecordFailed(store, key, try, err, logArgs, report.Status, isEvent)
	}
	if have != nil && have.settled() {
		// A redelivered terminal whose run is already settled: posted,
		// kept, or given up on. Nothing is posted again.
		g.log.Debug("scheduled report already settled", append(logArgs, "status", have.Status)...)
		return false
	}
	if have != nil {
		report = *have
		if !report.PostStartedAt.IsZero() {
			// A post began and its outcome never came back.
			if g.scheduleClock().Sub(report.PostStartedAt) < scheduledPostStale && try.redeliverable {
				// It may still be in flight: look again later.
				return true
			}
			report.Status, report.PostStartedAt = scheduledPostUnknown, time.Time{}
			report.LastError, report.DeliveryReason = scheduledOutcomeLostNote, lib.ScheduleReportOutcomeLost
			if _, created, err := store.putChecked(key, report, rev); err != nil {
				g.log.Error("scheduled report outcome not recorded", append(logArgs, "status", report.Status, "err", err)...)
			} else if isEvent && created {
				g.metrics.eventReportSettled(report.TriggerName, report.Status)
			}
			g.log.Warn("scheduled report post outcome unknown; not posting again", logArgs...)
			return false
		}
	}
	if s.Status.State == lib.StateCompleted && report.Source == "" && report.Attempts == 0 && report.PostStartedAt.IsZero() {
		// A builtin audit's completed run reads its report from the store,
		// ahead of the result text, until a try has posted: a try that went
		// back untried (no time left) reads it again, and a retried post
		// keeps the report its first post had. Anything short of this
		// run's falls back.
		//
		// A run whose schedule stores its report (expectsStoredReport) and
		// that the store definitely holds none of is recorded with
		// scheduledCauseNoStoredReport: it ended without doing its job
		// (#7966: a parent that answered in text without delegating or
		// reporting). A failed store read is not an absence and records
		// nothing. The cause is decided again on every read, so a try that
		// went back untried and finds the report on its next drops it.
		report.Cause = ""
		stored, miss := g.storedReportFor(ctx, ref, logArgs)
		switch {
		case stored != nil:
			report.Text, report.Silent, report.Chat, report.Source = truncateStoredReport(stored.Text), stored.Silent, stored.Card, scheduledSourceStore
			report.Status = scheduledStatusFor(d, stored.Silent)
		case miss != "" && g.expectsStoredReport(rec, ref):
			switch {
			case g.scopeHoldsNoCluster():
				report.Cause = scheduledCauseNoClusterInScope
			case ref.ScopeListingUnavailable:
				report.Cause = scheduledCauseScopeListingUnavailable
			default:
				report.Cause = scheduledCauseNoStoredReport
			}
			g.log.Warn("scheduled run ended without its report", append(logArgs, "cause", report.Cause, "why", miss)...)
		}
	}
	// The route and its channel: the schedule's destination when the
	// operator's table names one for a route of this gateway, else the home
	// channel (schedule_destinations.go).
	var route reportRoute
	if report.Status == scheduledPosting {
		if d.Mode == lib.ScheduleDeliveryThread {
			// A thread delivery posts into the thread it names, in the home
			// channel of its platform: no destination is looked up for it.
			route.reporter, route.channel = g.homeReporterFor(d.Platform)
		} else {
			route = g.reportRoute(rec, ref, logArgs)
		}
		if route.none() {
			report.Status = scheduledStoredNoHome
		}
	}
	if report.Status != scheduledPosting {
		_, created, err := store.putChecked(key, report, rev)
		if err != nil {
			return g.scheduledRecordFailed(store, key, try, err, logArgs, report.Status, isEvent)
		}
		if isEvent && created {
			g.metrics.eventReportSettled(report.TriggerName, report.Status)
		}
		g.log.Info("scheduled report recorded", append(logArgs, "status", report.Status)...)
		return false
	}

	postTimeout := scheduledPostTimeout
	if dl, ok := ctx.Deadline(); ok {
		postTimeout = min(postTimeout, time.Until(dl)-scheduledKVReserve)
	}
	if postTimeout <= 0 {
		// No time left in this batch to post and record the outcome: the
		// record goes first, then the terminal goes back untried. A try
		// that can't go back is given up on: no post started, so
		// post_failed is what happened.
		if !try.redeliverable {
			report.Status, report.LastError, report.DeliveryReason = scheduledPostFailed, scheduledNoTimeToPost, lib.ScheduleReportNoTime
			g.log.Warn("scheduled report not posted: "+scheduledNoTimeToPost, logArgs...)
		}
		_, created, err := store.putChecked(key, report, rev)
		if err != nil {
			return g.scheduledRecordFailed(store, key, try, err, logArgs, report.Status, isEvent)
		}
		if isEvent && !try.redeliverable && created {
			g.metrics.eventReportSettled(report.TriggerName, report.Status)
		}
		return try.redeliverable
	}
	// The record first, saying a post is starting.
	report.PostStartedAt = g.scheduleClock().UTC()
	if rev, err = store.put(key, report, rev); err != nil {
		return g.scheduledRecordFailed(store, key, try, err, logArgs, report.Status, isEvent)
	}

	// Into the schedule's thread for the UTC day, or a new one
	// (schedule_threads.go); a thread delivery into the thread it names
	// (notify_threads.go).
	postCtx, cancel := context.WithTimeout(ctx, postTimeout)
	var post homePost
	var postErr error
	if d.Mode == lib.ScheduleDeliveryThread {
		post, postErr = g.postThreadDelivery(postCtx, route.reporter, route.channel, *d, report, ref.CorrelationID)
	} else {
		canWait := try.redeliverable && report.Attempts+1 < scheduledPostAttempts && try.delivery < scheduledPostAttempts
		threadKey := route.threadKey(report.JobKey, report.FinishedAt)
		if alertChatRun(rec, ref) {
			// An alert route's chat delivery: one thread for the job key
			// alone, with no date, so the posts of one incident share it.
			threadKey = report.JobKey
		}
		post, postErr = g.postScheduledReport(postCtx, route, threadKey, report, ref.CorrelationID, canWait)
	}
	cancel()
	report.Attempts++
	report.PostStartedAt = time.Time{}
	switch {
	case postErr == nil:
		report.Status, report.LastError, report.DeliveryReason = scheduledPosted, "", ""
		report.Platform, report.ChatID, report.ThreadID = post.Platform, post.ChatID, post.ThreadID
		if report.ThreadID == "" {
			report.ThreadID = post.MessageID
		}
	case errors.Is(postErr, errPostOutcomeUnknown):
		report.Status, report.LastError, report.DeliveryReason = scheduledPostUnknown, postErr.Error(), scheduledPostReason(postErr)
		g.log.Warn("scheduled report post outcome unknown; not posting again", append(logArgs, "err", postErr)...)
	case !try.redeliverable || report.Attempts >= scheduledPostAttempts || try.delivery >= scheduledPostAttempts:
		report.Status, report.LastError, report.DeliveryReason = scheduledPostFailed, postErr.Error(), scheduledPostReason(postErr)
		g.log.Warn("scheduled report not posted; giving up", append(logArgs, "attempts", report.Attempts, "err", postErr)...)
	default:
		report.LastError, report.DeliveryReason = postErr.Error(), scheduledPostReason(postErr)
		redeliver = true
		g.log.Info("scheduled report post failed; the terminal goes back for another try",
			append(logArgs, "attempts", report.Attempts, "err", postErr)...)
	}
	_, created, err := store.putChecked(key, report, rev)
	if err != nil {
		// The record still says a post started. The terminal goes back
		// when it can, and its redelivery reads the record as post_unknown
		// once scheduledPostStale has passed, posting nothing; without
		// one, the status reader does the same (scheduledReportStatus).
		g.log.Error("scheduled report outcome not recorded", append(logArgs, "status", report.Status, "err", err)...)
		return try.redeliverable
	}
	if isEvent && !redeliver && created {
		g.metrics.eventReportSettled(report.TriggerName, report.Status)
	}
	if report.Status == scheduledPosted {
		g.log.Info("scheduled report posted", append(logArgs, "platform", report.Platform, "chatId", report.ChatID, "threadId", report.ThreadID)...)
	}
	return redeliver
}

// scheduledRecordFailed decides a terminal whose record could not be read or
// written: nothing is posted without one, so the terminal goes back while it
// has deliveries left (only one off the relay durable can go back). Past
// them it is given up on, logged, with a best-effort post_failed on a record
// left posting. A run with no delivery has nothing to post and is not
// handed back.
func (g *Gateway) scheduledRecordFailed(store scheduledStore, key string, try terminalTry, err error, logArgs []any, status string, isEvent bool) bool {
	if status != scheduledNoDelivery && try.redeliverable && try.delivery < scheduledRecordAttempts {
		g.log.Warn("scheduled report record unavailable; the terminal goes back for another try", append(logArgs, "delivery", try.delivery, "err", err)...)
		return true
	}
	g.log.Error("scheduled report not recorded; nothing posted", append(logArgs, "status", status, "err", err)...)
	if have, rev, gerr := store.get(key); gerr == nil && have != nil && have.Status == scheduledPosting {
		// A post that started and recorded no outcome may have landed.
		have.Status, have.LastError, have.DeliveryReason = scheduledPostFailed, err.Error(), lib.ScheduleReportRecordUnavailable
		if !have.PostStartedAt.IsZero() {
			have.Status, have.PostStartedAt = scheduledPostUnknown, time.Time{}
			have.LastError, have.DeliveryReason = scheduledOutcomeLostNote, lib.ScheduleReportOutcomeLost
		}
		if _, created, perr := store.putChecked(key, *have, rev); perr == nil && created && isEvent {
			g.metrics.eventReportSettled(have.TriggerName, have.Status)
		}
	}
	return false
}

// scheduledStore reads and writes a bucket's records, each operation on its
// own scheduledKVTimeout inside ctx, retried as the relay's record writes
// are while ctx lasts. The records' store takes ctx's values without its
// cancellation, so an outcome is written after the post used the batch's
// time; a thread store's ctx is the slice of the post's budget it may spend.
type scheduledStore struct {
	g      *Gateway
	ctx    context.Context
	bucket string
	// once makes each operation a single try: the event records' store,
	// whose writes nothing waits on (eventStore).
	once bool
}

func (g *Gateway) scheduledStore(ctx context.Context) scheduledStore {
	return scheduledStore{g: g, ctx: context.WithoutCancel(ctx), bucket: lib.ScheduledReportsBucket}
}

// deliveryStore is the store of a run's delivery record: SCHEDULED_REPORTS,
// or, for an alert route's chat delivery (alertChatRun), EVENT_REPORTS with
// the same retries. An alert run so takes no room in the schedules' bucket
// and no place in the scan of the console's #scheduled page, and its
// delivery record is its event record (recordsEventRun).
func (g *Gateway) deliveryStore(ctx context.Context, rec *SessionRecord, ref TaskRef) scheduledStore {
	store := g.scheduledStore(ctx)
	if alertChatRun(rec, ref) {
		store.bucket = lib.EventReportsBucket
	}
	return store
}

func (st scheduledStore) do(f func(ctx context.Context, kv jetstream.KeyValue) error) error {
	var err error
	attempts := kvRetryAttempts
	if st.once {
		attempts = 1
	}
	for attempt := 0; attempt < attempts; attempt++ {
		if attempt > 0 {
			// withRetry's linear backoff, cut short by the store's own
			// deadline when it has one.
			select {
			case <-st.ctx.Done():
				return err
			case <-time.After(time.Duration(attempt) * kvRetryPause):
			}
		}
		if st.g.scheduledKVHook != nil {
			st.g.scheduledKVHook(st.ctx, st.bucket)
		}
		ctx, cancel := context.WithTimeout(st.ctx, scheduledKVTimeout)
		var kv jetstream.KeyValue
		if kv, err = st.g.client.KV(ctx, st.bucket); err == nil {
			err = f(ctx, kv)
		}
		cancel()
		// A create on a key that exists and an update of a revision that
		// moved are answers, not outages: trying again changes nothing. A
		// fenced write is withRetry's one stop, kept here.
		if err == nil || errors.Is(err, ErrFenced) || errors.Is(err, jetstream.ErrKeyExists) || isMintedAlready(err) {
			return err
		}
		if st.ctx.Err() != nil {
			return err
		}
	}
	return err
}

// get reads key's record and its revision, nil when there is none.
func (st scheduledStore) get(key string) (r *ScheduledReport, rev uint64, err error) {
	err = st.do(func(ctx context.Context, kv jetstream.KeyValue) error {
		var e error
		r, rev, e = getScheduledReport(ctx, kv, key)
		return e
	})
	return r, rev, err
}

// put writes r at key over revision rev (0: a create). For a retrying store
// (once == false), a write that meets an existing key or a moved revision may
// be its own earlier try that landed with its answer lost: the record is read
// back, and when it holds the exact bytes sent, the write is taken as landed at
// the stored revision. A single-try store (once == true, eventStore) skips the
// read-back so a redelivered terminal always sees ErrKeyExists.
func (st scheduledStore) put(key string, r ScheduledReport, rev uint64) (next uint64, err error) {
	next, _, err = st.putChecked(key, r, rev)
	return next, err
}

// putChecked is put, plus whether this call's own write won the revision
// (created == true). A write recovered via the identical-bytes read-back
// returns (rev, false, nil): delivery callers keep their idempotent success
// semantics, while settled-outcome counters increment only when created is
// true so two replicas racing on the same revision never both count it.
func (st scheduledStore) putChecked(key string, r ScheduledReport, rev uint64) (next uint64, created bool, err error) {
	data, err := encodeScheduledReport(r)
	if err != nil {
		return 0, false, err
	}
	err = st.do(func(ctx context.Context, kv jetstream.KeyValue) error {
		var e error
		next, e = writeScheduledReport(ctx, kv, key, data, rev)
		return e
	})
	if err == nil {
		return next, true, nil
	}
	if st.once || (!errors.Is(err, jetstream.ErrKeyExists) && !isMintedAlready(err)) {
		return 0, false, err
	}
	var stored jetstream.KeyValueEntry
	if rerr := st.do(func(ctx context.Context, kv jetstream.KeyValue) error {
		var e error
		stored, e = kv.Get(ctx, key)
		return e
	}); rerr == nil && bytes.Equal(stored.Value(), data) {
		return stored.Revision(), false, nil
	}
	return 0, false, err
}

// getScheduledReport reads key's record and its revision, nil when there is
// none.
func getScheduledReport(ctx context.Context, kv jetstream.KeyValue, key string) (*ScheduledReport, uint64, error) {
	e, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, 0, nil
	}
	if err != nil {
		return nil, 0, err
	}
	var r ScheduledReport
	if err := json.Unmarshal(e.Value(), &r); err != nil {
		return nil, 0, fmt.Errorf("scheduled report %s does not decode: %w", key, err)
	}
	return &r, e.Revision(), nil
}

// putScheduledReport writes r at key: a create when rev is 0, else an update
// of that revision, so a second writer's record is never overwritten blind.
// HTML escaping is off: it would grow a report's '<', '>' and '&' six-fold.
func putScheduledReport(ctx context.Context, kv jetstream.KeyValue, key string, r ScheduledReport, rev uint64) (uint64, error) {
	data, err := encodeScheduledReport(r)
	if err != nil {
		return 0, err
	}
	return writeScheduledReport(ctx, kv, key, data, rev)
}

// encodeScheduledReport is r's stored JSON.
func encodeScheduledReport(r ScheduledReport) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(r); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
}

// writeScheduledReport writes data at key: a create when rev is 0, else an
// update of that revision.
func writeScheduledReport(ctx context.Context, kv jetstream.KeyValue, key string, data []byte, rev uint64) (uint64, error) {
	if rev == 0 {
		return kv.Create(ctx, key, data)
	}
	return kv.Update(ctx, key, data, rev)
}

// scheduledReportStatus is the status of jobKey's run taskID in
// SCHEDULED_REPORTS, "" when there is no record yet, and the reason token
// beside a post_failed or post_unknown: what a trigger status reply carries
// as the run's delivery and delivery reason. The record's error text is
// never returned.
func (g *Gateway) scheduledReportStatus(ctx context.Context, jobKey, taskID string) (status, reason string, err error) {
	v, err := g.scheduledReportView(ctx, jobKey, taskID)
	if err != nil || v == nil {
		return "", "", err
	}
	return v.Status, v.Reason, nil
}

// scheduledRunView is what a trigger status reply reads of a run's record:
// its delivery status and reason token (scheduledReportStatus), and its
// Cause.
type scheduledRunView struct {
	Status, Reason, Cause string
	// Undecided is a record a try that went back for want of time left:
	// posting, no attempt made and no post started. That try read the
	// store, and its Cause may already be set, but the next try reads the
	// store again and may change it, so the Cause is not yet the run's.
	Undecided bool
}

// scheduledReportView is the run's scheduledRunView, nil when no record
// exists yet.
func (g *Gateway) scheduledReportView(ctx context.Context, jobKey, taskID string) (*scheduledRunView, error) {
	kv, err := g.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		return nil, err
	}
	r, _, err := getScheduledReport(ctx, kv, scheduledReportKey(jobKey, taskID))
	if err != nil || r == nil {
		return nil, err
	}
	if r.Status == scheduledPosting && !r.PostStartedAt.IsZero() && g.scheduleClock().Sub(r.PostStartedAt) >= scheduledStatusStale {
		// A post that started and recorded no outcome in time: what a
		// redelivery would record. The stored record is left as it is.
		return &scheduledRunView{Status: scheduledPostUnknown, Reason: lib.ScheduleReportOutcomeLost, Cause: r.Cause}, nil
	}
	undecided := r.Status == scheduledPosting && r.Attempts == 0 && r.PostStartedAt.IsZero()
	return &scheduledRunView{Status: r.Status, Reason: r.replyReason(), Cause: r.Cause, Undecided: undecided}, nil
}

// replyReason is the reason token a status reply carries for the record:
// none unless the post failed or its outcome is unknown, the record's own
// when it is one of the fixed set, and other for a record with none (one
// written before the field) or with anything else.
func (r *ScheduledReport) replyReason() string {
	if r.Status != scheduledPostFailed && r.Status != scheduledPostUnknown {
		return ""
	}
	if slices.Contains(lib.ScheduleReportReasons(), r.DeliveryReason) {
		return r.DeliveryReason
	}
	return lib.ScheduleReportOther
}

// scheduledPostReason classes a failed post's error as one of the fixed
// lib.ScheduleReport* reason tokens, by the error's type or code and never by
// its text: the notify route's own refusals (errHomeChannelRefused,
// errNotifyRouteUnavailable, errPostOutcomeUnknown), Slack's error code
// (homePostChannelErrors, homePostCredentialErrors),
// rate limit and HTTP status, the Chat API's and Microsoft's status as their
// relays carry it, and a transport error. Anything else is other.
//
// A transport error or a deadline says the platform is unavailable only when
// the route's poster returned it (homePosterError, set where the worker's
// post fails): a deadline has no type of its own that names the platform,
// and the gateway's own waits end in the same error. So a post error that
// is not the platform's (a record read that ran out of time, a claim that
// is busy) is other unless it carries a sentinel of this file and a case
// here; it never becomes platform_unavailable by its shape.
func scheduledPostReason(err error) string {
	var (
		fromPoster   *homePosterError
		slackRefusal slack.SlackErrorResponse
		slackLimit   *slack.RateLimitedError
		slackStatus  slack.StatusCodeError
		gchatStatus  *gchatAPIError
		teamsStatus  *teamsUpstreamError
		transport    net.Error
	)
	switch {
	case errors.Is(err, errPostOutcomeUnknown):
		return lib.ScheduleReportNoAnswer
	case errors.Is(err, errHomeChannelRefused):
		return lib.ScheduleReportChannelRefused
	case errors.Is(err, errNotifyRouteUnavailable):
		return lib.ScheduleReportRouteUnavailable
	case errors.As(err, &slackLimit):
		return lib.ScheduleReportRateLimited
	case errors.As(err, &slackRefusal):
		switch {
		case slices.Contains(homePostChannelErrors, slackRefusal.Err):
			return lib.ScheduleReportChannelRefused
		case slices.Contains(homePostCredentialErrors, slackRefusal.Err):
			return lib.ScheduleReportCredentialRefused
		}
		return lib.ScheduleReportOther
	case errors.As(err, &slackStatus):
		// Slack's HTTP status says nothing of the channel or the token: its
		// refusal of either is an error code on a 200.
		switch reason := platformStatusReason(slackStatus.Code); reason {
		case lib.ScheduleReportChannelRefused, lib.ScheduleReportCredentialRefused:
			return lib.ScheduleReportOther
		default:
			return reason
		}
	case errors.As(err, &gchatStatus):
		return platformStatusReason(gchatStatus.Status)
	case errors.As(err, &teamsStatus):
		return platformStatusReason(teamsStatus.Status)
	case errors.As(err, &fromPoster) && (errors.As(err, &transport) || errors.Is(err, context.DeadlineExceeded)):
		return lib.ScheduleReportPlatformUnavailable
	}
	return lib.ScheduleReportOther
}

// platformStatusReason classes the HTTP status a chat platform answered a
// post with: 401 is the platform refusing the gateway's credential, 403 and
// 404 are the platform refusing the channel (the app is not in it, or it is
// gone), 429 its rate limit, and 5xx its own failure.
func platformStatusReason(status int) string {
	switch {
	case status == http.StatusUnauthorized:
		return lib.ScheduleReportCredentialRefused
	case status == http.StatusForbidden, status == http.StatusNotFound:
		return lib.ScheduleReportChannelRefused
	case status == http.StatusTooManyRequests:
		return lib.ScheduleReportRateLimited
	case status >= http.StatusInternalServerError:
		return lib.ScheduleReportPlatformUnavailable
	}
	return lib.ScheduleReportOther
}

// scheduledRunJobKey is the job key a run of rec's schedule is recorded
// under: the run's own delivery (TaskRef.Delivery, set at submit), else the
// conversation's for an entry from before that field, else the trigger name.
// The same resolution deliverScheduledReport uses, so a status reader finds
// the record the relay wrote.
func scheduledRunJobKey(rec *SessionRecord, taskID string) string {
	ref, _ := rec.TaskRefFor(taskID)
	d := ref.Delivery
	if d == nil {
		d = rec.Delivery
	}
	if d != nil && d.JobKey != "" {
		return d.JobKey
	}
	if name := scheduledRunTriggerName(ref); name != "" {
		return scheduledJobKeyFromTrigger(name)
	}
	return scheduledJobKeyFromTrigger(strings.TrimPrefix(rec.Key, triggerConversationPrefix))
}

// scheduledRunTriggerName is a trigger run's trigger name: a built-in run's
// requester names it, and a user schedule's run (#5624), whose requester is
// its creator, is `schedule/<name>` from the schedule it belongs to. "" when
// neither says.
func scheduledRunTriggerName(ref TaskRef) string {
	if ref.Requester != nil && ref.Requester.Backend == triggerRequesterBackend && ref.Requester.Subject != "" {
		return ref.Requester.Subject
	}
	if _, name, ok := strings.Cut(ref.ScheduledRun, "/"); ok && name != "" {
		return lib.TriggerSourceSchedule + "/" + name
	}
	return ""
}

// expectsStoredReport reports whether ref, a run on rec's schedule
// conversation, is one whose schedule stores its report: a built-in run
// (origin and stream recorded at submit) of an AgentSchedule the watch sees
// as a built-in carrying the stored-report annotation
// (scheduleView.StoredReportRequired). A user schedule never is, annotated
// or not. When the watch is absent, unsynced, or no longer holds the
// schedule, nothing is known and the answer is false: the run is handled as
// before the annotation.
func (g *Gateway) expectsStoredReport(rec *SessionRecord, ref TaskRef) bool {
	if rec == nil || ref.TriggerOrigin != lib.TriggerOriginBuiltin || ref.TriggerStream == "" {
		return false
	}
	if g.schedules == nil || !g.schedules.synced() {
		return false
	}
	name, ok := scheduleNameOfConversation(rec.Key, g.cfg.Namespace)
	if !ok {
		return false
	}
	sched, ok := g.schedules.get(name)
	return ok && sched.Builtin && sched.StoredReportRequired
}

// scopeHoldsNoCluster reports whether the install's scope definitely holds
// no cluster (#9372): the scope names projects only, every one has been
// listed, and none holds a cluster. A scope naming a folder, organization,
// Shared VPC host or Metrics Scope never does: the publisher can leave a
// selector's members out (a container over the cap is skipped whole) or fail
// to resolve one source while another answers, and its document says neither,
// so an empty listing there isn't an empty scope. It asks what the scope holds, not what a delegation would accept
// (profileScopeClusters' page, which leaves a refused project out unseen), so
// the run's own scope plays no part. Anything less than certain is false and
// keeps scheduledCauseNoStoredReport: a scope file that doesn't read or
// declares no boundary; a resolved document that is missing, not ok, not
// current for the declaration or older than its bound; a member row whose
// outcome isn't ok or whose confirmation is stale; a carried member that is
// not otherwise a project in scope (a Metrics Scope number no run named); a
// count of projects that reaches the cap, where the publisher may have left
// over-cap members out; no cluster listing; a project in scope the listing
// doesn't carry or carries from a listing older than the bound; or any
// listed cluster in a project in scope that exclude.clusters doesn't name.
// The management project is in scope whatever exclude.projects says
// (checkTargetScope), so an exclusion never skips it.
func (g *Gateway) scopeHoldsNoCluster() bool {
	decl, err := loadScope(g.cfg.ScopeFile)
	if err != nil || decl == nil || !decl.Present {
		return false
	}
	if len(decl.Folders)+len(decl.Organizations)+len(decl.SharedVpcHosts)+len(decl.MetricsScopes) > 0 {
		return false
	}
	doc, err := g.loadResolvedScope()
	if err != nil || doc == nil || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK {
		return false
	}
	now := time.Now()
	idx := newResolvedIndex(doc, decl)
	if !idx.current || !freshWithin(doc.ResolvedAt, now, idx.bound) {
		return false
	}
	listing, known, _ := g.resolvedClusters(doc)
	if !known {
		return false
	}
	candidates := slices.Clone(decl.Projects)
	if g.cfg.ManagementProject != "" {
		candidates = append(candidates, g.cfg.ManagementProject)
	}
	for _, r := range doc.Projects {
		if r.Outcome != resolvedOutcomeOK || !freshWithin(r.ConfirmedAt, now, idx.bound) {
			return false
		}
		candidates = append(candidates, r.ID)
	}
	slices.Sort(candidates)
	candidates = slices.Compact(candidates)
	if len(doc.Carried) > 0 {
		var carried []struct {
			ID string `json:"id"`
		}
		if json.Unmarshal(doc.Carried, &carried) != nil {
			return false
		}
		for _, c := range carried {
			if _, found := slices.BinarySearch(candidates, c.ID); !found {
				return false
			}
		}
	}
	// Explicit projects past the cap are dropped without a trace too; with no
	// management project named its slot is still reserved.
	counted := len(candidates)
	if g.cfg.ManagementProject == "" {
		counted++
	}
	if counted >= scopeMaxProjects(decl) {
		return false
	}
	for _, project := range candidates {
		excluded, err := projectExcluded(project, decl.Exclude.Projects)
		if err != nil {
			return false
		}
		if project != g.cfg.ManagementProject && (excluded || idx.excluded[project]) {
			continue
		}
		entry, listed := listing[project]
		if !listed || !freshWithin(entry.At, now, idx.bound) {
			return false
		}
		for _, pair := range entry.Clusters {
			if len(pair) != 2 || !clusterExcluded(decl, clusterTarget{Project: project, Location: pair[0], Cluster: pair[1]}) {
				return false
			}
		}
	}
	return true
}

// scopeListingUnavailable reports whether a scopeClusters page says its
// listing was unavailable (#9652): it lists no cluster, and it is Unknown (no
// resolved document, one with no cluster listing served, as when the
// publisher wrote none or it couldn't be read (#10680), or a scope that
// declares no boundary, which no listing can cover) or names projects in
// scope as unlisted (an empty map among them). With no cluster counted a page is Truncated only when it is
// Unknown, so Truncated needs no test of its own. A page with any cluster is
// not this: the run had a target. Nor is a page that is known and empty with
// nothing unlisted (a parent scoped to a cluster out of scope, or a scope
// file that doesn't read). publishTriggerRun records it for the page a run's
// delegate tool is given (TaskRef.ScopeListingUnavailable); a scope known to
// be empty (scopeHoldsNoCluster) is still that, whatever its page said.
func scopeListingUnavailable(page lib.ScopeClusters) bool {
	return page.Count == 0 && (page.Unknown || page.UnlistedCount > 0)
}

// scheduleNameOfConversation is the AgentSchedule a schedule trigger's
// conversation key names (triggerConversationKey), when it is one in
// namespace.
func scheduleNameOfConversation(key, namespace string) (string, bool) {
	prefix := triggerConversationPrefix + lib.TriggerSourceSchedule + "/" + namespace + "/"
	if namespace == "" || !strings.HasPrefix(key, prefix) {
		return "", false
	}
	name := strings.TrimPrefix(key, prefix)
	if name == "" || strings.Contains(name, "/") {
		return "", false
	}
	return name, true
}

// scheduledRunStatus is rec's run taskID's record as a status reply reads it
// (scheduledReportView), nil when no record exists yet: the delivery status
// and reason token the operator records on the AgentSchedule's recent runs,
// and the record's Cause.
func (g *Gateway) scheduledRunStatus(ctx context.Context, rec *SessionRecord, taskID string) (*scheduledRunView, error) {
	return g.scheduledReportView(ctx, scheduledRunJobKey(rec, taskID), taskID)
}

// homeChannel is the channel a home post goes to now, "" for none: the
// check validate refuses a home request with notifyNoHome on.
func (n *Notifier) homeChannel() string {
	home, _ := n.homeState()
	return home
}

// postHomeReport posts text to home through the route's worker, as a
// chat.notify home request would be posted (post: the home check, chunking,
// the rating controls), and waits for the answer: after the first chunk
// lands, with where it landed, or with why it did not. Queued behind the
// route's other requests rather than posted here, since the worker alone
// owns the route's state.
func (n *Notifier) postHomeReport(ctx context.Context, home, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error) {
	return n.postReport(ctx, home, thread, text, chat, incidentSource, false)
}

// postReport is postHomeReport for home, or, with destination set, for a
// schedule's destination, which the worker checks with the platform before
// it posts (checkDestination). Either way the thread is held to the channel
// being posted to, and the post that lands is kept with incidentSource
// (keepHomeReport).
func (n *Notifier) postReport(ctx context.Context, home, thread, text string, chat json.RawMessage, incidentSource string, destination bool) (homePost, error) {
	answers := make(chan lib.NotifyReply, 1)
	// A thread is held to the channel being posted to and put in the form the
	// poster takes, as validate does for a chat.notify request's.
	if thread != "" && n.threadOK != nil && !n.threadOK(thread, home) {
		refusal := reportThreadNotHome
		if destination {
			refusal = reportThreadNotDestination
		}
		return homePost{}, fmt.Errorf(refusal, thread)
	}
	if thread != "" && n.threadTS != nil {
		thread = n.threadTS(thread)
	}
	// cause is the error behind a refusal, written by the route's worker
	// before it answers and read here only after the answer arrives.
	var cause error
	job := notifyJob{req: lib.NotifyRequest{Text: text, Thread: thread, Chat: chat}, home: home, dropLate: true, destination: destination,
		answer: func(r lib.NotifyReply) { answers <- r },
		failed: func(err error) { cause = err }}
	if dl, ok := ctx.Deadline(); ok {
		job.deadline = dl
	}
	if err := n.enqueue(job); err != nil {
		return homePost{}, &homePostError{text: err.Error(), cause: errNotifyRouteUnavailable}
	}
	select {
	case r := <-answers:
		if r.Error != "" {
			if cause == nil && r.Retry {
				// A refusal that says nothing of the post: the route is
				// stopping.
				cause = errNotifyRouteUnavailable
			}
			return homePost{}, &homePostError{text: r.Error, cause: cause}
		}
		n.keepHomeReport(home, r, text, incidentSource)
		return homePost{Platform: n.backend, ChatID: home, ThreadID: r.ThreadID, MessageID: r.MessageID}, nil
	case <-ctx.Done():
		return homePost{}, fmt.Errorf("%w: %w", errPostOutcomeUnknown, ctx.Err())
	}
}

// homePostError is a home post the notify route refused: its text is the
// route's answer, as before, and it unwraps to the error behind the answer
// (the poster's own, or one of this file's sentinels), so scheduledPostReason
// reads the failure's type rather than its text. cause is nil for a refusal
// that carried none.
type homePostError struct {
	text  string
	cause error
}

func (e *homePostError) Error() string { return e.text }
func (e *homePostError) Unwrap() error { return e.cause }

// homePosterError marks an error the route's poster returned for a post: the
// chat platform's answer, or the failure to reach it. Its text is the
// poster's.
type homePosterError struct{ err error }

func (e *homePosterError) Error() string { return e.err.Error() }
func (e *homePosterError) Unwrap() error { return e.err }

// errHomeChannelRefused marks a post the route's own check of the channel
// refused before posting: a home channel's (Notifier.homeVerify) or a
// schedule destination's (Notifier.checkDestination).
var errHomeChannelRefused = errors.New("the home channel check refused the channel")

// errNotifyRouteUnavailable marks a post the notify route did not take: it is
// stopping, not started, or its queue is full, or it holds no check for a
// schedule's destination.
var errNotifyRouteUnavailable = errors.New("the notify route did not take the post")

// keepHomeReport keeps a scheduled report that landed for the reply under it,
// as the notify route keeps a card's report (reply, Report): under the thread
// it landed in, with no root, for the next human turn that opens a task there
// to carry once as a pushedReport part. A reply in the thread names no task, so
// the thread's key is what finds it. Which executor reads the part is the
// route's business (the hermes-bridge frames it; spec-chatops-gateway.md).
// incidentSource is the incident source of the run that posted the report,
// which the part then carries (lib.PushedReport.IncidentSource).
func (n *Notifier) keepHomeReport(home string, r lib.NotifyReply, text, incidentSource string) {
	if r.MessageID == "" {
		return
	}
	conversation := n.homeThreadConversation(home, r.ThreadID)
	if conversation == "" || !lib.ThreadKeyedConversation(conversation) {
		return
	}
	if keeper, ok := n.conv.(notifyReportKeeper); ok {
		keeper.KeepReport(conversation, "", r.MessageID, text, incidentSource)
	}
}

// homeThreadConversation is the session key a reply in the home thread a post
// landed in arrives under (landed: the poster's thread), or "" when there is
// none to name. On Teams the poster answers a channel post with the thread's
// conversation id (teamsNotifyLanded: the channel and ";messageid=" the root),
// which is the key a reply there joins; a chat with no threads keeps nothing.
func (n *Notifier) homeThreadConversation(home, landed string) string {
	if home == "" || landed == "" {
		return ""
	}
	switch n.backend {
	case lib.NotifyPlatformSlack:
		return slackConversationID("", home, landed)
	case lib.NotifyPlatformGchat:
		// A threaded space's reply key. An unthreaded space or a group chat
		// has no thread to reply in, so a report kept here is never taken.
		return gchatConversationID(home, landed, sessionKindGroup)
	case lib.NotifyPlatformTeams:
		if teamsThreadInHome(landed, home) && landed != home {
			return teamsConversationID(landed)
		}
	}
	return ""
}

// errPostOutcomeUnknown is postHomeReport's answer when it stopped waiting:
// the job may yet be posted by the route's worker (one already posting runs
// to its end), so whether the report is in the channel is not known.
var errPostOutcomeUnknown = errors.New("no answer from the notify route in time; the post may still land")

// enqueue hands job to the worker without waiting, or says why it can't:
// the route is stopping, not started, or full.
func (n *Notifier) enqueue(job notifyJob) error {
	n.mu.Lock()
	defer n.mu.Unlock()
	switch {
	case n.stopping:
		return errors.New(notifyStoppingRefusal)
	case n.jobs == nil:
		return errors.New("the notify route is not armed")
	}
	select {
	case n.jobs <- job:
		return nil
	default:
		return fmt.Errorf("%d notifies are already waiting to post", notifyQueueDepth)
	}
}
