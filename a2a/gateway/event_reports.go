package gateway

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Event run records (#9345): every finished top-level run of an event
// trigger, any trigger source but schedule, is kept in EVENT_REPORTS, the
// same record SCHEDULED_REPORTS holds for a schedule's runs, so a reader
// (the web console's #alerts) has one place to list them. It is its own
// bucket because both are discard=new: a burst of event runs fills this one
// and refuses only its own later records, never the schedule record that
// goes before a schedule's post. A full bucket keeps its oldest records and
// refuses new ones until those age out, at most its 14-day max age.
//
// Nothing is posted from here and nothing waits on the record: an event
// run's delivery, if it named one, is deliverScheduledReport's as before.
// So the write is best effort. It is a create, so a redelivered terminal
// meets its own record and stops, and a write that fails is logged and
// dropped, never handed back to the relay.
//
// One event run has no record written from here: an alert route's chat
// delivery (alertChatRun). Its delivery record, which deliverScheduledReport
// writes before the post and updates with its outcome, is kept in this
// bucket (deliveryStore) and is the run's event record, so alert runs
// never fill SCHEDULED_REPORTS.

// isEventConversation reports whether key is an event trigger's own
// conversation: trigger:<source>/... for any source but schedule.
func isEventConversation(key string) bool {
	rest, ok := strings.CutPrefix(key, triggerConversationPrefix)
	return ok && rest != "" && !isScheduleConversation(key)
}

// eventStore is the store for EVENT_REPORTS: scheduledStore's reads and
// writes, on that bucket, each a single try inside eventKVTimeout. The write
// runs on the relay's terminal path, ahead of the run's own chat post, and
// nothing waits on it, so a KV outage, a full bucket, a bucket an older
// operator never made, or a bus server not yet rolled onto the grant costs
// the terminal one short try, not scheduledStore's retries.
func (g *Gateway) eventStore(ctx context.Context) (scheduledStore, context.CancelFunc) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), eventKVTimeout)
	return scheduledStore{g: g, ctx: ctx, bucket: lib.EventReportsBucket, once: true}, cancel
}

// eventKVTimeout bounds an event record's write.
const eventKVTimeout = 2 * time.Second

// recordsEventRun reports whether a run's end is written to EVENT_REPORTS
// by recordEventReport: a top-level run on an event trigger's conversation
// that the gateway did not cancel. A canceled run posts nothing anywhere,
// and its stop is its record, as for a schedule's run. An alert route's
// chat delivery is not written from here: its delivery record is in the
// bucket already (deliveryStore), and a second write under the same key
// would read as that record to a redelivered terminal.
func recordsEventRun(rec *SessionRecord, ref TaskRef, muted bool) bool {
	return isEventConversation(rec.Key) && ref.Role != taskRoleChild && !muted && !alertChatRun(rec, ref)
}

// eventRecordedElsewhere is an event record's Status when the run's
// delivery is the scheduled delivery's with its record in SCHEDULED_REPORTS
// (a thread delivery): the post, and its outcome, are on the run's record
// there under the same key.
const eventRecordedElsewhere = "scheduled_delivery"

// recordEventReport writes an event trigger's finished run to EVENT_REPORTS,
// keyed <jobKey>.<taskID> as a schedule's run is (scheduledRunJobKey). The
// record has the run's report as the conversation would have read it
// (scheduledReportFrom), no delivery fields, and the status local (kept,
// never posted from here), or eventRecordedElsewhere for a thread delivery,
// whose post is recorded in SCHEDULED_REPORTS.
func (g *Gateway) recordEventReport(ctx context.Context, rec *SessionRecord, ref TaskRef, taskID string, s lib.StatusUpdate, result string) {
	reason := ""
	if s.Status.Message != nil {
		reason = joinTextParts(s.Status.Message.Parts)
	}
	text, silent := scheduledReportFrom(s.Status.State, result, reason)
	report := ScheduledReport{
		TaskID: taskID, Profile: ref.Addressee, FinishedAt: g.scheduleClock().UTC(),
		State: s.Status.State, Silent: silent, Text: truncateReport(text),
		TriggerName: scheduledRunTriggerName(ref), Status: scheduledLocal,
	}
	if deliversRunReport(rec, ref) {
		// A thread delivery: recordsEventRun leaves an alert route's chat
		// delivery, the other event run that is delivered, out of here.
		report.Status = eventRecordedElsewhere
	}
	report.setRunOwner(ref)
	report.JobKey = scheduledRunJobKey(rec, taskID)
	key := scheduledReportKey(report.JobKey, taskID)
	store, cancel := g.eventStore(ctx)
	defer cancel()
	_, created, err := store.putChecked(key, report, 0)
	switch {
	case err == nil:
		if report.Status == scheduledLocal && created {
			g.metrics.eventReportSettled(report.TriggerName, report.Status)
		}
	case errors.Is(err, jetstream.ErrKeyExists) || isMintedAlready(err):
		// A redelivered terminal: the run is already on record.
		g.log.Debug("event report already recorded", "jobKey", report.JobKey, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID))
	default:
		g.log.Warn("event report not recorded", "jobKey", report.JobKey, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "conversation", rec.Key, "err", err)
	}
}
