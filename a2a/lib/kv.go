package lib

import (
	"context"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// SessionStateBucket is the KV bucket holding the gateway's session registry
// (provisioned by the deployment; the gateway's user is the only writer).
const SessionStateBucket = "session-state"

// FeedbackBucket is the KV bucket holding the 👍 and 👎 ratings chat users gave the
// gateway's answers, with the exchange each one rated (provisioned by the
// deployment with a max age, which is the retention; the gateway's user is
// the only reader and writer).
const FeedbackBucket = "feedback"

// PeopleBucket is the KV bucket holding one record per chat user the gateway
// has seen, keyed by a pseudonym derived for this bucket alone (provisioned by
// the deployment with a max age, which is the retention; the gateway's user
// is the only reader and writer; provision and seed list its keys).
const PeopleBucket = "people"

// ScheduledReportsBucket is the KV bucket holding one record per finished
// unattended run on a schedule trigger: the report, whether it was posted,
// and where (docs/designs/scheduling-on-profiles.md section 4). Provisioned by
// the deployment with a long max age (90 days): it is the durable record a
// later reader (the console's #scheduled channel, onboarding) enumerates, and
// the age keeps a bucket that refuses new writes when full (KV is
// discard=new) from filling and stalling every later run. The gateway's user
// is the only writer.
const ScheduledReportsBucket = "SCHEDULED_REPORTS"

// ScheduleThreadsBucket is the KV bucket holding the thread each schedule
// posts into for one UTC day, keyed <jobKey>.<YYYY-MM-DD> in the home channel
// and, in a schedule's destination, the same with a digest of the platform
// and channel after it
// (docs/designs/scheduling-on-profiles.md section 4, item 3), and the thread
// of an alert route's run, keyed <jobKey> alone (item 6). Provisioned by
// the deployment with a 48-hour max age, so a day's entry outlives its day
// and then goes; kept in the bucket rather than in memory so a gateway
// failover keeps posting into the same thread. The gateway's user is the
// only reader and writer.
const ScheduleThreadsBucket = "SCHEDULE_THREADS"

// NotifyThreadsBucket is the KV bucket holding one entry per home-channel
// thread the gateway opened with a keyed chat.notify post (an alert's), keyed
// <platform>.<chat>.<thread> hashed (a2a/gateway/notify_threads.go). It is the
// gateway's own record of the threads it posted, which a thread delivery
// (ScheduleDeliveryThread) must name: a trigger can't steer a post into a
// thread the gateway never opened. Provisioned by the deployment with a
// 7-day max age; the gateway's user is the only reader and writer.
const NotifyThreadsBucket = "NOTIFY_THREADS"

// ScheduleProposalsBucket is the KV bucket the gateway alone reads and
// writes, for a schedule change awaiting the confirm of the person who asked
// for it. History 1 and a 1h max age, so nothing it holds outlives an hour.
const ScheduleProposalsBucket = "SCHEDULE_PROPOSALS"

// EventReportsBucket is the KV bucket holding one record per finished run of
// an event trigger (every trigger source but schedule), keyed
// <jobKey>.<taskID> like ScheduledReportsBucket and holding the same record
// (a2a/gateway/event_reports.go). It is its own bucket so a burst of event
// runs can fill it without refusing a schedule's record: both are
// discard=new. The delivery record of an alert route's chat delivery is kept
// here too, for the same reason, and the delivery updates it in place.
// Provisioned by the deployment with a 14-day max age; the
// gateway's user is the only reader and writer.
const EventReportsBucket = "EVENT_REPORTS"

// ScheduledRunStepsBucket is the KV bucket holding one record per finished
// run of a schedule trigger: the run's steps (progress and tool titles, never
// thinking) and its result, keyed <jobKey>.<taskID> like
// ScheduledReportsBucket, so the console can show a run after TASKS has aged
// its events out. Its own bucket so the steps never eat the reports' byte
// budget, and an older gateway that re-puts a report it read back never drops
// them. Provisioned by the deployment with ScheduledReportsBucket's 90-day
// max age; the gateway's user is the only reader and writer.
const ScheduledRunStepsBucket = "SCHEDULED_RUN_STEPS"

// EventRunStepsBucket is ScheduledRunStepsBucket for an event trigger's
// finished runs, keyed like EventReportsBucket and provisioned with its
// 14-day max age, so a burst of event runs fills it and never refuses a
// schedule's steps. The gateway's user is the only reader and writer.
const EventRunStepsBucket = "EVENT_RUN_STEPS"

// UserMemoryBucket is the KV bucket holding per-user and shared conversational
// memory notes for the gateway's file-mode memory store (a2a/usermemory).
// Provisioned by the deployment with no max age (memory persists until a user
// forgets it), a 64KiB value cap and a 64MiB bucket cap. The gateway's user is
// the only reader and writer; session pods and profile workers hold no grant on
// it.
const (
	UserMemoryBucket         = "user-memory"
	UserMemoryMaxBucketBytes = 64 * 1024 * 1024
	UserMemoryMaxValueBytes  = 64 * 1024
)

// KV returns a handle to the named KV bucket on the client's current
// connection. Handles bind to that connection and do not survive a terminal
// rebuild (NR-2), so callers fetch one per operation rather than caching it;
// an operation that fails after a rebuild is retried through a fresh handle.
func (c *Client) KV(ctx context.Context, bucket string) (jetstream.KeyValue, error) {
	_, js := c.conn()
	return js.KeyValue(ctx, bucket)
}

// JetStream hands out the live JetStream handle. Like KV above it does not
// survive a terminal rebuild (NR-2), so callers fetch one per operation rather
// than caching it. Exported for the capability path, which publishes to the KV
// bucket's own subject directly rather than binding the bucket — binding would
// require a stream-info read, and 09 §4's rule is that no writer reads the
// capability store at all.
func (c *Client) JetStream() jetstream.JetStream {
	_, js := c.conn()
	return js
}

// Conn hands out the live core connection, for the request/reply paths that
// are not JetStream. Same rebuild caveat.
func (c *Client) Conn() *nats.Conn {
	nc, _ := c.conn()
	return nc
}
