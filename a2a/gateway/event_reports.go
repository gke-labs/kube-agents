package gateway

import (
	"context"
	"errors"
	"strings"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Event run records (#9345): every finished top-level run of an event
// trigger, any trigger source but schedule, is kept in EVENT_REPORTS, the
// same record SCHEDULED_REPORTS holds for a schedule's runs, so a reader
// (the web console's #alerts) has one place to list them. It is its own
// bucket because both are discard=new: a burst of event runs fills this one
// and refuses only its own later records, never the schedule record that
// goes before a schedule's post.
//
// Nothing is posted from here and nothing waits on the record: an event
// run's delivery, if it named one, is deliverScheduledReport's as before.
// So the write is best effort. It is a create, so a redelivered terminal
// meets its own record and stops, and a write that fails is logged and
// dropped, never handed back to the relay.

// isEventConversation reports whether key is an event trigger's own
// conversation: trigger:<source>/... for any source but schedule.
func isEventConversation(key string) bool {
	rest, ok := strings.CutPrefix(key, triggerConversationPrefix)
	return ok && rest != "" && !isScheduleConversation(key)
}

// eventStore is the store for EVENT_REPORTS: scheduledStore's reads and
// writes, on that bucket, all of them inside one scheduledKVTimeout. The
// write runs on the relay's terminal path and nothing waits on it, so a KV
// outage or a bucket an older operator never made costs the batch that
// long at most, not scheduledStore's full retries.
func (g *Gateway) eventStore(ctx context.Context) (scheduledStore, context.CancelFunc) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduledKVTimeout)
	return scheduledStore{g: g, ctx: ctx, bucket: lib.EventReportsBucket}, cancel
}

// recordEventReport writes an event trigger's finished run to EVENT_REPORTS,
// keyed <jobKey>.<taskID> as a schedule's run is (scheduledRunJobKey). The
// record has the run's report as the conversation would have read it
// (scheduledReportFrom), no delivery fields, and the status local: kept,
// never posted from here.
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
	report.setRunOwner(ref)
	report.JobKey = scheduledRunJobKey(rec, taskID)
	key := scheduledReportKey(report.JobKey, taskID)
	store, cancel := g.eventStore(ctx)
	defer cancel()
	_, err := store.put(key, report, 0)
	switch {
	case err == nil:
	case errors.Is(err, jetstream.ErrKeyExists) || isMintedAlready(err):
		// A redelivered terminal: the run is already on record.
		g.log.Debug("event report already recorded", "jobKey", report.JobKey, "taskId", taskID)
	default:
		g.log.Warn("event report not recorded", "jobKey", report.JobKey, "taskId", taskID, "conversation", rec.Key, "err", err)
	}
}
