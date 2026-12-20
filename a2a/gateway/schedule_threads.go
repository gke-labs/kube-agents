package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// One thread per schedule per UTC day of the run's finish (docs/designs/scheduling-on-profiles.md
// section 4, item 3): the first report of a job key on a UTC day opens a new
// message in the run's channel (the home channel, or its schedule's
// destination), and the day's later reports reply under it. Which thread is
// the day's lives in SCHEDULE_THREADS, keyed <jobKey>.<YYYY-MM-DD>, with a
// digest of the platform and channel after it for a destination
// (reportRoute.threadKey), so it survives a gateway failover. The first post of a day claims the key
// with a create before it posts, so two replicas overlapping on the same
// first post don't open two threads: the one whose create loses waits for
// the winner's thread and replies under it.
//
// An alert route's chat delivery (section 4, item 6) keeps its thread the
// same way under the job key alone, with no date, so the posts of one job
// key share one thread (deliverScheduledReport).

const (
	// scheduleThreadDay is the UTC date layout of a thread key's second half.
	scheduleThreadDay = "2006-01-02"
	// scheduleThreadWait is how often a post that lost the day's claim reads
	// the key again for the winner's thread, while its own post's time lasts.
	scheduleThreadWait = 200 * time.Millisecond
	// scheduleThreadShare divides a post's time: the day's thread is read
	// in at most a third of it, and the post keeps the rest.
	scheduleThreadShare = 3
	// scheduleClaimSkew is how far this gateway's clock may run ahead of
	// the server's before a live claim reads as stale.
	scheduleClaimSkew = 30 * time.Second
	// incidentNotKeptLog is the warning for a posted report the incident
	// store did not keep; the post stands.
	incidentNotKeptLog = "posted report not kept for replies in its thread"
)

// ScheduleThread is a day's thread in SCHEDULE_THREADS. A claim (Claim set,
// ThreadID empty) is the first post of the day in flight.
type ScheduleThread struct {
	Platform  string    `json:"platform,omitempty"`
	ChatID    string    `json:"chatId,omitempty"`
	ThreadID  string    `json:"threadId,omitempty"`
	CreatedAt time.Time `json:"createdAt"`
	// Claim is the task whose post is opening the thread.
	Claim string `json:"claim,omitempty"`
	// IncidentSource is the incident source the thread's reports are first
	// kept under: lib.IncidentSourceAlert for a thread the post of an alert
	// route's run opened. Empty is a scheduled report's: a schedule's
	// thread, and a thread recorded before the field, whose row a
	// scheduled report's source wrote.
	IncidentSource string `json:"incidentSource,omitempty"`
}

// reportIncidentWriter keeps a posted report against the thread it landed in
// (the incident store a reply in that thread is answered from, read by
// a2a/hermes-bridge/incident.go as <untrusted_report>). Called on every
// post with the stored, truncated report.
type reportIncidentWriter interface {
	// source names the writer on the row; "" is a scheduled report's.
	keepReportIncident(ctx context.Context, platform, chatID, threadID, report, source string) error
}

// scheduleThreadKey is jobKey's thread key for the UTC day of at.
func scheduleThreadKey(jobKey string, at time.Time) string {
	return jobKey + scheduledKeySeparator + at.UTC().Format(scheduleThreadDay)
}

// threadStore is the SCHEDULE_THREADS store, every operation inside ctx.
func (g *Gateway) threadStore(ctx context.Context) scheduledStore {
	return scheduledStore{g: g, ctx: ctx, bucket: lib.ScheduleThreadsBucket}
}

// errThreadClaimBusy is a day's first post still in flight on another run:
// this post waits, as a failed post, for the redelivery that finds the
// thread, rather than open a second one.
var errThreadClaimBusy = errors.New("the day's first post is still opening its thread")

// postScheduledReport posts report through route, to its channel, into the
// thread recorded under key there, opening the thread when the key has none, then keeps the
// report against the thread it landed in. key is the day's thread key of
// the report's job key (reportRoute.threadKey), the day being the run's finish time
// in UTC, so a retry after midnight stays in its own day; for an alert
// route's chat delivery it is the job key alone (deliverScheduledReport). A thread that
// can't be read or kept costs the thread, never the report: it posts as a
// new message, except behind a live claim (canWait, below). The thread's reads spend at most scheduleThreadShare of the
// post's time, and its writes after the post run in scheduledKVReserve.
//
// canWait says whether the run's terminal can come back for another try. A
// run that finds another's live claim on the day waits for it only then;
// one that can't come back posts as a new message past the claim.
// correlationID is the run's task's, for the log lines.
func (g *Gateway) postScheduledReport(ctx context.Context, route reportRoute, key string, report ScheduledReport, correlationID string, canWait bool) (homePost, error) {
	home := route.channel
	logArgs := []any{"jobKey", report.JobKey, lib.LogKeyTask, report.TaskID, correlationAttr(correlationID), "threadKey", key}

	lookupCtx, cancel := context.WithTimeout(ctx, threadLookupBudget(ctx))
	thread, rev, owned, err := g.dayThread(lookupCtx, g.threadStore(lookupCtx), key, report.TaskID)
	cancel()
	if errors.Is(err, errThreadClaimBusy) {
		if canWait {
			return homePost{}, fmt.Errorf("%s: %w", key, err)
		}
		g.log.Warn("schedule thread still opening and this try can't come back; posting as a new message", logArgs...)
		post, err := route.post(ctx, "", report)
		if err != nil {
			return post, err
		}
		// Kept against the message it landed as, as every other post is.
		g.keepIncident(ctx, post, report, logArgs)
		return post, nil
	}
	if ctx.Err() != nil {
		// The thread's reads used the post's time and nothing was queued:
		// a failed post, tried again, and never one whose outcome is unknown.
		return homePost{}, fmt.Errorf("the day's thread on %s was not read in time: %w", key, ctx.Err())
	}
	// The writes after the post, each bounded from when it starts, after the
	// post returned, so a slow post never spends their time and the post's
	// outcome is still recorded inside scheduledPostStale.
	afterPost := func() (scheduledStore, context.CancelFunc) {
		writeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduledKVReserve/2)
		return g.threadStore(writeCtx), cancel
	}

	// A new message is kept under the run's own incident source; a reply in
	// the recorded thread under the source of its record, so it replaces
	// the row the thread's earlier reports wrote (threadIncidentSource;
	// keepPostedIncident has the one exception).
	source := postedIncidentSource(report)
	kept := source
	var post homePost
	switch {
	case err != nil:
		g.log.Warn("schedule thread unavailable; posting as a new message", append(logArgs, "err", err)...)
		post, err = route.post(ctx, "", report)
	case thread != nil && thread.ThreadID != "" && thread.ChatID == home:
		kept = threadIncidentSource(thread, source)
		post, err = route.post(ctx, thread.ThreadID, report)
		if err != nil && !errors.Is(err, errPostOutcomeUnknown) && ctx.Err() == nil && !(route.destination != nil && destinationCheckFailed(err)) {
			// A destination its check stopped is not tried again here: a new
			// message would meet the same check, and one that passed on the
			// second ask would take the day's thread from the first.
			// The thread refused (no longer a thread of the channel, or
			// the platform turned the reply down): once as a new message,
			// which becomes the day's thread.
			g.log.Warn("schedule thread refused the reply; opening a new one", append(logArgs, "thread", thread.ThreadID, "err", err)...)
			if post, err = route.post(ctx, "", report); err == nil {
				kept = source
				threads, done := afterPost()
				g.keepDayThread(threads, key, post, rev, source, logArgs)
				done()
			}
		}
	case owned:
		post, err = route.post(ctx, "", report)
		switch {
		case errors.Is(err, errPostOutcomeUnknown):
			// It may yet land: the claim stays, and goes stale.
		case err != nil:
			// Unclaimed, so the day's next report opens the thread.
			threads, done := afterPost()
			if derr := threads.do(func(ctx context.Context, kv jetstream.KeyValue) error {
				return kv.Delete(ctx, key, jetstream.LastRevision(rev))
			}); derr != nil {
				g.log.Warn("schedule thread claim not released", append(logArgs, "err", derr)...)
			}
			done()
		default:
			threads, done := afterPost()
			g.keepDayThread(threads, key, post, rev, source, logArgs)
			done()
		}
	default:
		// A thread in another channel: the home channel changed today. A
		// new message, kept nowhere, so the day's thread stays as it was.
		g.log.Info("schedule thread is in another channel; posting as a new message", append(logArgs, "threadChat", thread.ChatID)...)
		post, err = route.post(ctx, "", report)
	}
	if err != nil {
		return post, err
	}
	if err := g.keepPostedIncident(ctx, post, report, kept, logArgs); err != nil {
		g.log.Warn(incidentNotKeptLog, append(logArgs, "err", err)...)
	}
	return post, nil
}

// threadLookupBudget is the share of ctx's time the day's thread may be read
// in: scheduleThreadShare of what is left, so the post keeps the rest.
func threadLookupBudget(ctx context.Context) time.Duration {
	left := scheduledPostTimeout
	if dl, ok := ctx.Deadline(); ok {
		left = time.Until(dl)
	}
	return left / scheduleThreadShare
}

// keepDayThread writes post's thread as the day's, over revision rev, with
// the incident source its reports are kept under.
func (g *Gateway) keepDayThread(threads scheduledStore, key string, post homePost, rev uint64, source string, logArgs []any) {
	landed := post.ThreadID
	if landed == "" {
		landed = post.MessageID
	}
	day := ScheduleThread{Platform: post.Platform, ChatID: post.ChatID, ThreadID: landed, CreatedAt: g.scheduleClock().UTC(), IncidentSource: source}
	if _, err := putScheduleThread(threads, key, day, rev); err != nil {
		g.log.Warn("schedule thread not kept; the day's next report opens another", append(logArgs, "err", err)...)
	}
}

// dayThread reads key's thread, or claims key for taskID when it has none
// (owned true, rev the claim's revision). A key another post has claimed is
// read again until that post records its thread, for as long as ctx lasts,
// and is errThreadClaimBusy after, also when ctx ends inside one of those
// reads: a claim seen live is not then read as a store that is down. A
// claim the server stored longer ago than scheduledPostStale plus
// scheduleClaimSkew is taken over.
func (g *Gateway) dayThread(ctx context.Context, threads scheduledStore, key, taskID string) (thread *ScheduleThread, rev uint64, owned bool, err error) {
	// The last live claim a read found, and its revision.
	var live *ScheduleThread
	var liveRev uint64
	for {
		var stored time.Time
		thread, rev, stored, err = getScheduleThread(threads, key)
		if err != nil {
			if live != nil && ctx.Err() != nil {
				// The wait's time ran out inside the read: the claim is
				// still the last thing known of the day.
				return live, liveRev, false, errThreadClaimBusy
			}
			return nil, 0, false, err
		}
		if thread == nil {
			claim := ScheduleThread{Claim: taskID, CreatedAt: g.scheduleClock().UTC()}
			rev, err = putScheduleThread(threads, key, claim, 0)
			if err == nil {
				return &claim, rev, true, nil
			}
			if !errors.Is(err, jetstream.ErrKeyExists) {
				return nil, 0, false, err
			}
			continue // another post claimed it first
		}
		if thread.ThreadID != "" {
			return thread, rev, false, nil
		}
		if thread.Claim == taskID {
			// This run's own claim: a create retried after it landed, or
			// a redelivery of a post that failed before releasing it.
			return thread, rev, true, nil
		}
		if g.claimClock().Sub(stored) > scheduledPostStale+scheduleClaimSkew {
			// A claim older than any post, by the time the server stored
			// it: its post died without recording a thread or releasing
			// the claim. Taken over, by revision, so two posts can't both.
			claim := ScheduleThread{Claim: taskID, CreatedAt: g.scheduleClock().UTC()}
			if next, err := putScheduleThread(threads, key, claim, rev); err == nil {
				return &claim, next, true, nil
			} else if !isMintedAlready(err) {
				return nil, 0, false, err
			}
			continue // another post took it over first
		}
		live, liveRev = thread, rev
		select {
		case <-ctx.Done():
			return thread, rev, false, errThreadClaimBusy
		case <-time.After(scheduleThreadWait):
		}
	}
}

// keepIncident writes the posted report against where it landed, logged
// when it fails: the post stands either way. Only a Slack or Google Chat
// post is written: the bridge keeps no Teams incident, so a Teams reply has
// the gateway's in-memory copy alone (keepHomeReport), which a restart loses.
func (g *Gateway) keepIncident(ctx context.Context, post homePost, report ScheduledReport, logArgs []any) {
	g.keepIncidentAs(ctx, post, report, postedIncidentSource(report), logArgs)
}

// postedIncidentSource is the incident source of the run that posted
// report: the alert runs' own for an alert route's run (its trigger is
// alert-webhook/<sender>), and "" (a scheduled report's) for each other. A
// new message is kept under it; a reply in a recorded thread under the
// source of the thread's record (threadIncidentSource).
func postedIncidentSource(report ScheduledReport) string {
	if strings.HasPrefix(report.TriggerName, alertTriggerPrefix) {
		return lib.IncidentSourceAlert
	}
	return ""
}

// threadIncidentSource is the source a report posted as a reply in thread is
// kept under: source, the run's own, when the thread's record names it, and
// "" (a scheduled report's) when it does not. A thread recorded before the
// record named a source holds a row a scheduled report's source wrote, and
// session-kv replaces only a row of the same source, so the reply is kept
// as that row was and a reply under it reads the newest report.
func threadIncidentSource(thread *ScheduleThread, source string) string {
	if thread.IncidentSource == source {
		return source
	}
	return ""
}

// keepIncidentAs is keepIncident with the row's source named; "" is a
// scheduled report's.
func (g *Gateway) keepIncidentAs(ctx context.Context, post homePost, report ScheduledReport, source string, logArgs []any) {
	if err := g.askIncidentKeep(ctx, post, report, source, logArgs); err != nil {
		g.log.Warn(incidentNotKeptLog, append(logArgs, "err", err)...)
	}
}

// keepPostedIncident keeps a report postScheduledReport posted, under
// source, with one repair, and returns the error of its last keep. When the
// writer answers that the thread holds a row another source wrote
// (errIncidentRowKept) and source is the alert runs' own, the report is kept
// once more with no source: a scheduled report's write, which replaces a
// row that source wrote, so a reply in the thread reads this report. Such a
// row is most often one a bridge from before the keep's source stored. One
// more keep and never a third; a thread delivery has none (keepIncidentAs).
// Each keep is bounded by incidentKeepTimeout, so the two take at most half
// of scheduledKVReserve, and the write of the post's outcome has the other
// half.
func (g *Gateway) keepPostedIncident(ctx context.Context, post homePost, report ScheduledReport, source string, logArgs []any) error {
	err := g.askIncidentKeep(ctx, post, report, source, logArgs)
	if source == lib.IncidentSourceAlert && errors.Is(err, errIncidentRowKept) {
		g.log.Info("the thread's row is another source's; keeping the posted report once more as a scheduled report's", append(logArgs, "err", err)...)
		err = g.askIncidentKeep(ctx, post, report, "", logArgs)
	}
	return err
}

// askIncidentKeep asks the incident writer to keep report against where
// post landed, under source. It returns the writer's error, and nil where
// no write is asked for: no writer, or a platform the bridge keeps no
// incident on.
func (g *Gateway) askIncidentKeep(ctx context.Context, post homePost, report ScheduledReport, source string, logArgs []any) error {
	if g.reportIncidents == nil {
		g.log.Debug("no incident writer; the posted report is not kept for replies", logArgs...)
		return nil
	}
	if post.Platform != lib.NotifyPlatformSlack && post.Platform != lib.NotifyPlatformGchat {
		g.log.Debug("the bridge keeps no incident on this platform; the posted report is not kept for replies", append(logArgs, "platform", post.Platform)...)
		return nil
	}
	thread := post.ThreadID
	if thread == "" {
		thread = post.MessageID
	}
	return g.reportIncidents.keepReportIncident(context.WithoutCancel(ctx), post.Platform, post.ChatID, thread, report.Text, source)
}

// getScheduleThread reads key's thread, its revision and when the server
// stored it, nil when none.
func getScheduleThread(threads scheduledStore, key string) (t *ScheduleThread, rev uint64, stored time.Time, err error) {
	err = threads.do(func(ctx context.Context, kv jetstream.KeyValue) error {
		e, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			t, rev, stored = nil, 0, time.Time{}
			return nil
		}
		if err != nil {
			return err
		}
		var v ScheduleThread
		if err := json.Unmarshal(e.Value(), &v); err != nil {
			return fmt.Errorf("schedule thread %s does not decode: %w", key, err)
		}
		t, rev, stored = &v, e.Revision(), e.Created()
		return nil
	})
	return t, rev, stored, err
}

// putScheduleThread writes t at key: a create when rev is 0, else an update
// of that revision.
func putScheduleThread(threads scheduledStore, key string, t ScheduleThread, rev uint64) (next uint64, err error) {
	data, err := json.Marshal(t)
	if err != nil {
		return 0, err
	}
	err = threads.do(func(ctx context.Context, kv jetstream.KeyValue) error {
		var e error
		if rev == 0 {
			next, e = kv.Create(ctx, key, data)
		} else {
			next, e = kv.Update(ctx, key, data, rev)
		}
		return e
	})
	return next, err
}
