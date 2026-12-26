package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A built-in schedule's destination (docs/designs/scheduling-on-profiles.md,
// "A destination override per schedule"): the channel its reports post to
// instead of the home channel. The channel comes from one place, the table
// the operator projects into this pod (lib.ReadScheduleDestinations), looked
// up by the schedule name in the run's trigger, which the gateway recorded on
// the run's entry at ingress from the operator's attested submission. The
// run's delivery, its result and its stored report are never read for a
// channel.

const (
	// ScheduleDestinationsDir is where the operator mounts the table in the
	// gateway pod (its a2aGatewayScheduleDestinationsDir).
	ScheduleDestinationsDir = "/etc/a2a/schedule-destinations"
	// ScheduleDestinationsFile is the table's file there, read on each post.
	ScheduleDestinationsFile = ScheduleDestinationsDir + "/" + lib.ScheduleDestinationsFileName
	// scheduleTriggerPrefix opens a schedule trigger's name: schedule/<name>.
	scheduleTriggerPrefix = lib.TriggerSourceSchedule + "/"
	// scheduleDestinationDigestHex is how many hex characters of the digest of
	// a destination's platform and channel its thread key ends with.
	scheduleDestinationDigestHex = 16
	// scheduleDestinationDigestSep parts the platform from the channel under
	// the digest; neither holds it.
	scheduleDestinationDigestSep = "\x00"
	// notifyDestinationRefused answers a destination post whose channel the
	// platform's check refuses: the word is checkHomeChannel's or
	// checkHomeSpace's.
	notifyDestinationRefused = "schedule destination refused: %s"
	// notifyDestinationUnchecked answers a destination post whose channel
	// could not be checked: nothing is posted.
	notifyDestinationUnchecked = "schedule destination not checked: %s"
	// notifyDestinationNoCheck is the reason on a route that should check a
	// destination and was given no check.
	notifyDestinationNoCheck = "the route has no destination check"
	// scheduleNameSep parts a trigger's name; a schedule's name holds none.
	scheduleNameSep = "/"
	// reportThreadNotHome and reportThreadNotDestination refuse a report's
	// thread that is not a thread of the channel the report posts to.
	reportThreadNotHome        = "thread %q is not a thread of the home channel"
	reportThreadNotDestination = "thread %q is not a thread of the schedule's destination"
)

// errDestinationNotChecked marks a destination post the platform's check did
// not pass for want of an answer: the check could not be made, or the route
// holds none. Nothing was posted.
var errDestinationNotChecked = errors.New("the schedule destination was not checked")

// destinationCheckFailed reports a post the destination's check stopped
// before anything was posted: a refusal, or a check that was not made. A
// post into another thread or as a new message would meet the same check.
func destinationCheckFailed(err error) bool {
	return errors.Is(err, errHomeChannelRefused) || errors.Is(err, errDestinationNotChecked)
}

// The real route posts to a destination: without this, reportRoute would
// skip it and the report would go to the home channel.
var _ destinationReporter = (*Notifier)(nil)

// scheduleDestinationShapes is, per route platform, the table key its
// destination sits under and the shape check a value passes on every read,
// the home channel's.
var scheduleDestinationShapes = map[string]struct {
	key   string
	valid func(string) bool
}{
	lib.NotifyPlatformSlack: {lib.ScheduleDestinationKeySlack, slackIsHomeChannelID},
	lib.NotifyPlatformGchat: {lib.ScheduleDestinationKeyGchat, gchatIsSpaceName},
	lib.NotifyPlatformTeams: {lib.ScheduleDestinationKeyTeams, teamsIsHomeConversationID},
}

// destinationReporter is a route that also posts to a schedule's
// destination: its Backend names it for the table, and postDestinationReport posts text to channel after the platform's check
// of it, which fails closed. incidentSource is as postHomeReport's.
type destinationReporter interface {
	homeReporter
	postDestinationReport(ctx context.Context, channel, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error)
}

// reportRoute is where one scheduled report posts: the route and the channel,
// its home channel or, with destination set, the schedule's destination.
// The zero route is no route: no route of the gateway has a channel for the
// run.
type reportRoute struct {
	reporter    homeReporter
	destination destinationReporter
	channel     string
}

// none reports a route that posts nowhere.
func (rt reportRoute) none() bool { return rt.reporter == nil && rt.destination == nil }

// post posts report's text to the route's channel: thread is "" for a new
// message. The post is kept for the reply under it with the incident source
// of the run that posted report (postedIncidentSource), whatever source the
// thread's record names: the relay's row has no writer to replace by source,
// as the stored incident row has (threadIncidentSource).
func (rt reportRoute) post(ctx context.Context, thread string, report ScheduledReport) (homePost, error) {
	source := postedIncidentSource(report)
	if rt.destination != nil {
		return rt.destination.postDestinationReport(ctx, rt.channel, thread, report.Text, report.Chat, source)
	}
	return rt.reporter.postHomeReport(ctx, rt.channel, thread, report.Text, report.Chat, source)
}

// threadKey is the day's thread key for a report of jobKey that finished at
// at: the home channel's <jobKey>.<UTC date>, and for a destination the same
// with a digest of the platform and channel after it, so a thread is only
// ever looked up for the channel it is in. The digest is hex with no '-',
// so it is never a date and a destination's key is never a home key.
func (rt reportRoute) threadKey(jobKey string, at time.Time) string {
	key := scheduleThreadKey(jobKey, at)
	if rt.destination == nil {
		return key
	}
	sum := sha256.Sum256([]byte(rt.destination.Backend() + scheduleDestinationDigestSep + rt.channel))
	return key + scheduledKeySeparator + hex.EncodeToString(sum[:])[:scheduleDestinationDigestHex]
}

// builtinScheduleName is the schedule a run's destination is looked up by,
// "" for a run that gets the home channel: only a top-level task on a
// schedule trigger's own conversation whose recorded trigger is a built-in's
// is looked up. A child task, a user schedule's run, and a run recorded
// before the gateway kept a trigger origin on its entry are not.
func builtinScheduleName(rec *SessionRecord, ref TaskRef) string {
	if rec == nil || !isScheduleConversation(rec.Key) || ref.Role == taskRoleChild {
		return ""
	}
	if ref.TriggerOrigin != lib.TriggerOriginBuiltin || ref.ScheduledRun != "" {
		return ""
	}
	if ref.Requester == nil || ref.Requester.Backend != triggerRequesterBackend {
		return ""
	}
	name, ok := strings.CutPrefix(ref.Requester.Subject, scheduleTriggerPrefix)
	if !ok || name == "" || strings.Contains(name, scheduleNameSep) {
		return ""
	}
	return name
}

// scheduleDestinationsPath is the table file this gateway reads.
func (g *Gateway) scheduleDestinationsPath() string {
	if g.scheduleDestinationsFile != "" {
		return g.scheduleDestinationsFile
	}
	return ScheduleDestinationsFile
}

// scheduleDestinationEntry is schedule's entry in the table as the file
// holds it now, nil for none. A table that is missing or does not parse
// reads as empty and is logged: a missing one is an operator older than the
// table, or one that has not written it yet (the volume is optional).
func (g *Gateway) scheduleDestinationEntry(schedule string, logArgs []any) map[string]string {
	path := g.scheduleDestinationsPath()
	table, err := lib.ReadScheduleDestinations(path)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		g.log.Info("no schedule destinations table; the report posts to the home channel", append(logArgs, "file", path)...)
		return nil
	case err != nil:
		g.log.Warn("schedule destinations table not read; the report posts to the home channel", append(logArgs, "file", path, "err", err)...)
		return nil
	}
	return table[schedule]
}

// reportRoute chooses where the report of rec's run ref posts, in two
// passes. The first route, in the gateway's order, whose platform the
// schedule's destination entry names takes the post, to that destination.
// Only when the entry names no platform the gateway has a route for does the
// first route with a home channel take it, as with no entry. A value that
// fails its platform's shape check is absent, and logged.
func (g *Gateway) reportRoute(rec *SessionRecord, ref TaskRef, logArgs []any) reportRoute {
	g.homeReportersMu.Lock()
	reporters := append([]homeReporter(nil), g.homeReporters...)
	g.homeReportersMu.Unlock()
	if schedule := builtinScheduleName(rec, ref); schedule != "" && len(reporters) > 0 {
		entry := g.scheduleDestinationEntry(schedule, logArgs)
		for _, r := range reporters {
			dr, ok := r.(destinationReporter)
			if !ok {
				continue
			}
			shape, known := scheduleDestinationShapes[dr.Backend()]
			if !known {
				continue
			}
			channel, named := entry[shape.key]
			if !named {
				continue
			}
			if !shape.valid(channel) {
				g.log.Warn("schedule destination ignored: not the shape of a home channel on its platform",
					append(logArgs, "schedule", schedule, "platform", shape.key, "channel", channel)...)
				continue
			}
			return reportRoute{destination: dr, channel: channel}
		}
	}
	for _, r := range reporters {
		if home := r.homeChannel(); home != "" {
			return reportRoute{reporter: r, channel: home}
		}
	}
	return reportRoute{}
}

// postDestinationReport posts text to a schedule's destination through the
// route's worker, as postHomeReport posts to the home channel, after the
// platform's check of the channel (checkDestination).
func (n *Notifier) postDestinationReport(ctx context.Context, channel, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error) {
	return n.postReport(ctx, channel, thread, text, chat, incidentSource, true)
}

// SetDestinationVerifier installs the check a schedule's destination passes
// before each post to it (SlackAdapter.CheckDestination,
// GoogleChatAdapter.CheckDestination). Called before Start, read-only after.
func (n *Notifier) SetDestinationVerifier(verify func(ctx context.Context, channel string) (refused string, err error)) {
	n.destinationVerify = verify
}

// TakesDestinations reports whether the route can post to a schedule's
// destination: it holds the platform's check, or its backend has none.
func (n *Notifier) TakesDestinations() bool {
	return n.destinationVerify != nil || n.destinationUnchecked
}

// checkDestination is the platform's check of a destination job's channel,
// on the route's worker, before anything is posted. A destination never
// passed the check a learned home channel passed once, so it fails closed:
// a refusal, a check that could not be made, and a route given no check
// each answer the job unposted and report false. Teams has no such check
// (destinationUnchecked), so a Teams destination is whatever the
// administrator names. It writes nothing to the home-channel record.
func (n *Notifier) checkDestination(job notifyJob) bool {
	if n.destinationUnchecked {
		return true
	}
	if n.destinationVerify == nil {
		n.log.Warn("notify refused: "+notifyDestinationNoCheck, "destination", job.home)
		job.fail(fmt.Errorf("%w: %w", errDestinationNotChecked, errNotifyRouteUnavailable))
		n.reply(job, n.refuse(fmt.Sprintf(notifyDestinationUnchecked, notifyDestinationNoCheck)))
		return false
	}
	// Inside the check's own bound and never past the requester's wait.
	until := time.Now().Add(notifyHomeCheckTimeout)
	if !job.deadline.IsZero() && job.deadline.Before(until) {
		until = job.deadline
	}
	ctx, cancel := context.WithDeadline(context.Background(), until)
	refused, err := n.destinationVerify(ctx, job.home)
	cancel()
	switch {
	case err != nil:
		n.log.Warn("notify: the schedule destination could not be checked; not posting", "destination", job.home, "err", err)
		// The platform's own failure, typed for the reason token.
		job.fail(fmt.Errorf("%w: %w", errDestinationNotChecked, &homePosterError{err: err}))
		n.reply(job, lib.NotifyReply{Error: fmt.Sprintf(notifyDestinationUnchecked, err.Error())})
		return false
	case refused != "":
		n.log.Warn("notify refused", "destination", job.home, "reason", refused)
		job.fail(errHomeChannelRefused)
		n.reply(job, n.refuse(fmt.Sprintf(notifyDestinationRefused, refused)))
		return false
	}
	return true
}

// CheckDestination is the check a schedule's destination passes before each
// post to it (Notifier.SetDestinationVerifier): the conversations.info a
// candidate home channel passes. It writes nothing to the home-channel
// record.
func (s *SlackAdapter) CheckDestination(ctx context.Context, channel string) (refused string, err error) {
	return s.checkHomeChannel(ctx, channel)
}

// CheckDestination is the check a schedule's destination passes before each
// post to it (Notifier.SetDestinationVerifier): the spaces.get a candidate
// home space passes. It writes nothing to the home-channel record.
func (a *GoogleChatAdapter) CheckDestination(ctx context.Context, space string) (refused string, err error) {
	return a.checkHomeSpace(ctx, space)
}
