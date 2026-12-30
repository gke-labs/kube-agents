package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// The chat.notify route: proactive posts (alerts, cron findings, audit
// reports) from the platform agent to the install's home channel, with no
// inbound message to answer. Under spec.mode next the Hermes chat platform
// that used to carry them is off, and the gateway is the one process holding
// the chat credential.
//
// A notify is not a task. It mints no capability, starts no executor, opens no
// session and carries no authority block: it is text the agent could already
// post through `hermes send` on a today install, now posted by the process
// that owns the backend. What bounds it is where it may land - the configured
// home space (a new thread there or a reply on one of that space's threads),
// or a conversation the gateway holds a live session record for, named with
// that record's context id - and who may send it, which is the bus grant: the agent principal
// publishes chat.notify.<backend>, the gateway alone subscribes, and the answer
// travels on chat.notify.reply.agent.>, which only the gateway may publish and
// only the agent may read (platformagent_a2a_identities.go). The answer does
// not go to the requester's _INBOX for the reason the verifier's does not: the
// agent reads its JetStream replies there, and a gateway able to publish into
// it could forge them.
const (
	// notifyMaxBody bounds a request. A relayed audit report is the largest
	// thing sent here; this is several of them.
	notifyMaxBody = 256 << 10
	// notifyQueueDepth bounds the requests waiting for the worker. Proactive
	// posts arrive a few at a time; a full queue is a sender in a loop, and
	// is refused at once rather than left to time out.
	notifyQueueDepth = 32
	// notifyStopGrace bounds how long Stop waits, in all, for the worker to
	// finish the post in flight and refuse the rest and for a refused-post
	// keep in flight to land, inside the pod's 30s termination grace period.
	notifyStopGrace = 20 * time.Second
	// notifyStoppingRefusal is the answer to a request the gateway will not
	// post because it is stopping. A refusal marked Retry (route-unavailable,
	// exit 4 at the CLI, which a sender waits out), never silence: silence
	// reads as "may have posted" and is not retried.
	notifyStoppingRefusal = "the gateway is stopping; not posted"
	// notifyRecordUnreadable answers a conversation request whose session
	// record couldn't be read in time. Transient, like the stopping refusal,
	// and says nothing about whether the conversation exists.
	notifyRecordUnreadable = "the conversation's record couldn't be read in time; not posted"
	// notifyEmptyText answers an empty request: nothing to post.
	notifyEmptyText = "text is empty"
	// The backoff between attempts to bind the route when the first fails
	// (a flush that timed out on a connection that had just dialled). Run
	// keeps trying for the life of the process: a route left unbound would
	// answer every notify with no responders while the agent is told the
	// route exists.
	notifyStartRetryMin = time.Second
	notifyStartRetryMax = 30 * time.Second
	// notifyLostLineMax bounds how much of a lost request's text the error
	// log carries: enough to find the post it was, not the whole report.
	notifyLostLineMax = 120
	// notifyLookupTimeout bounds the session-record read a conversation
	// request is checked against.
	notifyLookupTimeout = 5 * time.Second
	// notifyNoHome refuses a home-channel post on an install that names no
	// home channel: the route then serves conversation requests only.
	notifyNoHome = "no home channel is configured; only a request naming a conversation is posted"
	// notifyNoHomeKept is the same refusal on a route that keeps refused
	// home posts (notify_refused.go), answered by the keeper once the store
	// has the post; the reply also carries Kept, which the a2a CLI turns
	// into its own exit status so a sender that re-sends on failure (the
	// drift digest, the data-volume warning) treats the post as handled.
	notifyNoHomeKept = "no home channel is configured; the gateway keeps the post for one digest once a home channel is set; only a request naming a conversation is posted now"
	// notifyHomeRefused answers a home post whose channel Slack refuses now
	// (homeVerify): the word is one the operator matches.
	notifyHomeRefused = "home channel refused: %s"
	// notifyHomeCheckTimeout bounds the one conversations.info a home post
	// costs before it goes out.
	notifyHomeCheckTimeout = 5 * time.Second
	// notifyNoConversations refuses a conversation request on a notifier
	// armed without the gateway's conversations.
	notifyNoConversations = "this route does not post into conversations"
	// notifyConversationRefused is the one refusal for a conversation the
	// request may not post into, whatever the reason: no session record, a
	// context id that does not match, or a record that doesn't decode. A
	// record that couldn't be read in time gets notifyRecordUnreadable.
	notifyConversationRefused = "not a live conversation with that context"
	// notifyUpdateKeysMax is the spec's cap on a conversation's, or a home
	// thread's, live update keys (spec-a2a-payloads.md, "Card work after
	// the task ends"): past it the least recently used key is forgotten,
	// and a later request with it posts anew. notifyUpdateConversationsMax
	// bounds the conversations and home threads together that the keys are
	// kept for, the least recently used forgotten first, so the store is
	// bounded however many conversations the agent works in and alerts it
	// raises (a storm of alerts evicts a conversation's keys, and its next
	// keyed request posts anew, as the spec allows).
	notifyUpdateKeysMax          = 16
	notifyUpdateConversationsMax = 1024
	// notifyUpdateKeyMax bounds an update key, which the sender picks.
	notifyUpdateKeyMax = 128
	// notifyHomeKeyPrefix fronts a home thread's entry in the update table,
	// where conversations are keyed by their own prefixed ids, so a home
	// thread's keys and a conversation's never share an entry.
	notifyHomeKeyPrefix = "home:"
)

// notifyMentionPattern and notifyMentionElements are what blocksMention
// refuses: the mrkdwn spellings that ping (<!channel>, <!here>, <!everyone>,
// <!subteam^…>, <@U…> or <@W…>), the bare broadcast words a mrkdwn text
// object without verbatim may parse into one, matched as whole words in any
// case (so @channel-ops, oncall@here.example and <!date^…> pass), and the
// rich_text element types that ping.
var (
	notifyMentionPattern  = regexp.MustCompile(`(?i)<!(?:channel|here|everyone)(?:\|[^>]*)?>|<!subteam\^[^>]*>|<@[UW][A-Z0-9]+(?:\|[^>]*)?>|(?:^|[^\w@.-])@(?:here|channel|everyone)(?:$|[^\w@.-])`)
	notifyMentionElements = []string{"broadcast", "user", "usergroup"}
)

// NotifyConversations is the gateway's side of a request aimed at a
// conversation rather than the home channel: the context id of the
// conversation's session record ("" when it has none), and a post into it,
// or an edit of a post the route made there, with the gateway's own adapter.
type NotifyConversations interface {
	ConversationContext(ctx context.Context, key string) (string, error)
	Post(conversation, text string) (messageID string, err error)
	PostMessage(conversation string, m OutMessage) (messageID string, err error)
	EditMessage(conversation, messageID string, m OutMessage) error
}

// notifyFeedbackTarget is the optional extension NotifyConversations
// implements to name the task an answer posted on the route is rated under
// (answer feedback, feedback.go): the root of the ask the plan key answerTo
// is bound to, or "" when feedback is off or no ask holds the key.
type notifyFeedbackTarget interface {
	AnswerFeedbackTarget(conversation, answerTo string) string
}

// notifyReportKeeper is the optional extension NotifyConversations
// implements to keep the text of a report the route posted into a
// conversation (Gateway.reports): under the root of the task it reported
// on for a console post, under the key alone (root "") for a post into a
// chat thread, so a reply under it can carry the report to the executor.
// message is the id of the post the report landed as, which a click on one
// of that post's buttons names. incidentSource is the incident source of
// the run that posted the report (lib.PushedReport.IncidentSource), or the
// card relay's source of a kanban card's report (lib.CardReportSource,
// lib.PushedReport.CardSource); "" for each other report.
type notifyReportKeeper interface {
	KeepReport(conversation, root, message, text, incidentSource string)
}

// notifyMemoryReportKeeper is the optional extension a notifyReportKeeper
// implements when keeping a report has a durable bucket write that can run
// after the notify reply is sent: KeepReportMemory records the report in
// memory at once and returns the bucket write to run after job.answer along
// with a rollback closure that undoes the memory write if emitting the post
// fails. incidentSource is notifyReportKeeper's.
type notifyMemoryReportKeeper interface {
	KeepReportMemory(conversation, root, message, text, incidentSource string) (store, rollback func())
}

// notifyPostFeedback is the optional extension NotifyConversations
// implements to rate the home posts the agent makes on its own: the id a post
// of kind with update key (empty for none) is rated under, or "" when answer
// feedback is off (Gateway.postFeedbackTarget).
type notifyPostFeedback interface {
	PostFeedbackTarget(kind, key string) string
}

// notifyPoster is the backend half: post text into a space, new thread or
// reply, and say where it landed. GoogleChatAdapter, SlackAdapter and
// TeamsAdapter implement it; the Notifier, not the poster, holds the home-only bound.
type notifyPoster interface {
	PostNotify(space, thread, text string) (message, landed string, err error)
}

// notifyBlocksPoster is the optional half a backend that renders Block Kit
// adds: one message, blocks with text as the fallback, and the rating
// controls for feedback when it is set. SlackAdapter is the one
// implementation; a request with blocks to any other backend is refused.
type notifyBlocksPoster interface {
	PostNotifyBlocks(home, thread, text string, blocks json.RawMessage, feedback string) (message, landed string, err error)
}

// notifyChatPoster is the optional half a backend that lays out a chat
// message in the home channel adds: one message, the chat message laid out
// with its text as the fallback. SlackAdapter, GoogleChatAdapter and
// TeamsAdapter implement it; a home request with a chat message to any
// other backend posts its text.
type notifyChatPoster interface {
	PostNotifyMessage(home, thread string, m OutMessage) (message, landed string, err error)
}

// homePostChannelErrors are Slack's answers to a post into a channel the
// home channel names but the bot cannot post in; the post's log line then
// says where the value came from (homePostHint).
var homePostChannelErrors = []string{"channel_not_found", "is_archived", "not_in_channel"}

// homePostCredentialErrors are Slack's answers to a post whose token it
// refuses, whatever the channel: the token is missing, invalid, revoked or
// expired, its user or workspace is deactivated, its type may not call the
// method, or it lacks the scope to post. A scheduled report that fails with
// one is classed credential_refused (scheduledPostReason).
var homePostCredentialErrors = []string{
	"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired",
	"not_allowed_token_type", "missing_scope",
}

// errNotifyNoTextEdit is editKeyedWith's answer when the layout did not
// land and no text edit was allowed (the text does not fit one message):
// the message is left as it was and the caller posts the text in chunks.
var errNotifyNoTextEdit = errors.New("the layout did not land and the text does not fit one message")

// notifyChatEditor is the optional half a backend that edits a home-channel
// message in place adds: the message a keyed home request last posted on a
// thread, laid out or as text. SlackAdapter, GoogleChatAdapter and
// TeamsAdapter implement it; a keyed home request to any other backend posts anew.
type notifyChatEditor interface {
	EditNotifyMessage(home, thread, message string, m OutMessage) error
}

// Notifier answers chat.notify requests for one backend.
type Notifier struct {
	subject string
	// home is the channel home requests post into, "" for none, fixed at
	// construction from the CR. homeSource, when set, answers instead while
	// home is empty: the backend's read of the home channel the
	// operator projects into the pod as a file (home_channel.go), so a
	// learned channel is read where it is mounted and never copied here.
	// Each job takes one snapshot of it in validate and posts with that.
	home       string
	homeSource func() (home string, present bool)
	// homeVerify, when set, checks a file-sourced home once per job before
	// the post (SlackAdapter.VerifyHomeForPost): a channel Slack refuses now
	// is written to the record as refused and the post is answered with the
	// word, so a home shared or archived after it was learned receives no
	// post; a check that cannot be made posts as before.
	homeVerify func(ctx context.Context, home string) (refused string, err error)
	// destinationVerify, when set, checks a schedule's destination before
	// each post to it (schedule_destinations.go, checkDestination), and
	// destinationUnchecked marks a backend with no such check (Teams). A
	// route with neither posts to no destination.
	destinationVerify    func(ctx context.Context, channel string) (refused string, err error)
	destinationUnchecked bool
	poster               notifyPoster
	// backend names the route's backend on the posts it keeps
	// (notify_refused.go): lib's NotifyPlatform name.
	backend string
	// threadOK is the backend's test that a requested thread may be
	// replied on. The home channel is the bound either way: Chat's thread
	// names its space, so it is checked against the home space (inHome);
	// Slack's is "<channel>/<ts>", checked against the home channel, or a
	// bare ts, which names no channel and is always posted into home
	// (slackThreadOK).
	threadOK func(thread, home string) bool
	// threadTS turns an admitted thread into the one the poster takes (Slack's
	// channel-qualified thread to its bare ts); nil leaves it as it is.
	threadTS func(string) string
	// threadRecorder, when set, is told the thread every keyed home post
	// that named no thread opened: the gateway's record of the threads it
	// opened, which a thread delivery must name (notify_threads.go). Set
	// before Start.
	threadRecorder func(platform, chatID, thread string)
	// convPrefix is the conversation-key prefix of this backend, and conv
	// the gateway's conversations; nil leaves conversation requests refused.
	convPrefix string
	conv       NotifyConversations
	// frames, set on the console and inject notifiers only, posts each
	// conversation request as one notify frame (postConsole).
	frames consoleFramePoster
	log    *slog.Logger
	jobs   chan notifyJob
	done   chan struct{}

	// mu orders handle's enqueue against Stop's close of jobs: a request that
	// arrives while Stop runs is refused under the lock rather than sent on a
	// closed channel, which would panic.
	mu       sync.Mutex
	stopping bool

	// updates is where a conversation request's, or a home thread's, update
	// key last posted (notifyUpdates). Only the worker reads or writes it.
	updates notifyUpdates
	// metrics counts the chat messages conversation requests carry; nil
	// counts nothing (a Notifier armed without the gateway's
	// conversations).
	metrics *Metrics
	// marks carries conversation marks to their own worker (queueMark),
	// started on the first one: drawing takes the conversation's session
	// lock, which a turn or a relay batch can hold for a minute, and the
	// route's one worker must not wait behind it. One worker, so a
	// conversation's marks draw in the order their posts landed.
	marks     chan notifyMarkJob
	marksOnce sync.Once

	// kept keeps the home posts refused for want of a home channel
	// (notify_refused.go). storeMu orders the store's read-modify-writes
	// (a keep against the digest's clear) and is held across store I/O, so
	// only the keeper and the digest goroutines take it; keptMu guards the
	// flags alone and is never held across I/O, so the delivery goroutine
	// reads them without waiting on the store (lock order storeMu, then
	// keptMu). keptWG counts the goroutines for Stop. keptPrimed says the
	// count left by an earlier process has been read, keptPriming that the
	// read is in flight; keptPending that a digest is owed to the next home
	// channel this route sees, keptDigesting that one is on its way.
	kept          refusedStore
	storeMu       sync.Mutex
	keptMu        sync.Mutex
	keptWG        sync.WaitGroup
	keptPrimed    bool
	keptPriming   bool
	keptPending   bool
	keptDigesting bool
	// keeps queues the refused home posts for the one keeper goroutine
	// (keepWork), bounded like jobs; keepDone closes when it has drained.
	keeps    chan keepJob
	keepDone chan struct{}
}

// notifyMarkJob is one conversation mark waiting to be drawn.
type notifyMarkJob struct {
	conversation string
	update       string
	mark         MarkState
	marker       notifyMarker
}

// NewGchatNotifier builds the Google Chat notifier. home is the configured
// home space ("spaces/AAA"), or "" when there is none, which leaves the route
// serving conversation requests only; anything else is refused here, at
// start, rather than on the first alert.
func NewGchatNotifier(poster notifyPoster, home string, log *slog.Logger) (*Notifier, error) {
	if home != "" && !gchatIsSpaceName(home) {
		return nil, fmt.Errorf("notify: home channel %q is not a Chat space name (spaces/<id>)", home)
	}
	if log == nil {
		log = slog.Default()
	}
	n := &Notifier{subject: lib.NotifySubjectGchat, home: home, poster: poster, log: log,
		convPrefix: gchatKeyPrefix, backend: lib.NotifyPlatformGchat}
	n.threadOK = inHome
	return n, nil
}

// NewTeamsNotifier builds the Teams route. home is a Teams conversation id
// (a channel's "19:…@thread.tacv2" or a chat's) or "", for conversation
// requests only; a thread under the home is the home with its
// ";messageid=" suffix, which is how Teams names a channel thread.
// pieceSize is the most runes one post or edit carries on this backend
// (PieceSizer, discordChunk otherwise): the split and the truncations below
// follow it, so a Teams report's table is not cut at Discord's cap.
func (n *Notifier) pieceSize(conversation string) int { return pieceSizeOf(n.poster, conversation) }

func NewTeamsNotifier(poster notifyPoster, home string, log *slog.Logger) (*Notifier, error) {
	if home != "" && !teamsIsHomeConversationID(home) {
		return nil, fmt.Errorf("notify: home channel %q is not a Teams channel, group or personal chat id", home)
	}
	if log == nil {
		log = slog.Default()
	}
	n := &Notifier{subject: lib.NotifySubjectTeams, home: home, poster: poster, log: log,
		convPrefix: teamsKeyPrefix, backend: lib.NotifyPlatformTeams, destinationUnchecked: true}
	n.threadOK = teamsThreadInHome
	return n, nil
}

// NewSlackNotifier builds the Slack notifier. home is the configured home
// channel's id ("C0123" or a private channel's "G0123"), or "" when there is
// none, which leaves the route serving conversation requests only; anything
// else is refused here, at start. A reply thread is a thread root's ts and
// names no channel, so the notifier posts every home request into home: the
// channel is the whole authority bound, and a ts from some other channel can
// only ever thread (or fail to thread) inside home.
func NewSlackNotifier(poster notifyPoster, home string, log *slog.Logger) (*Notifier, error) {
	if home != "" && !slackIsHomeChannelID(home) {
		return nil, fmt.Errorf("notify: home channel %q is not a Slack channel id (C... or G...)", home)
	}
	if log == nil {
		log = slog.Default()
	}
	n := &Notifier{subject: lib.NotifySubjectSlack, home: home, poster: poster, log: log,
		convPrefix: slackKeyPrefix, backend: lib.NotifyPlatformSlack}
	n.threadOK, n.threadTS = slackThreadOK, slackThreadTS
	return n, nil
}

// replyToRooter maps a report's reply_to to the task a console client knows
// it by (gatewayConversations.ReplyToRoot). Optional: conversations without
// it pass reply_to through.
type replyToRooter interface {
	ReplyToRoot(ctx context.Context, conversation, taskID string) string
}

// consoleFramePoster is what the console notifier posts through: one frame
// per request, a keyed request's later post editing it, with the task the
// post reports on and whether the post is a card's report. The console
// adapter implements it (PostNotifyFrame).
type consoleFramePoster interface {
	PostNotifyFrame(conversation, messageID, text, replyTo string, report, edit bool) (string, error)
}

// NewConsoleNotifier builds the console door's notifier. The console has no
// home channel, so it serves conversation requests only, and each is one
// notify frame on the conversation's .out subject (postConsole) rather than
// a chunked or laid-out chat post: a console client reads text, and a frame
// carries a whole report.
func NewConsoleNotifier(frames consoleFramePoster, log *slog.Logger) *Notifier {
	if log == nil {
		log = slog.Default()
	}
	return &Notifier{subject: lib.NotifySubjectConsole, frames: frames, log: log, convPrefix: consoleKeyPrefix}
}

// NewInjectNotifier builds the inject door's notifier: the console route's
// code path (postConsole) on the inject door's own subject and conversation
// prefix. A card filed from an eval turn reports back into its inject
// conversation as one transcript entry (InjectAdapter.PostNotifyFrame), and
// a report is kept by the root of the task its reply_to names, exactly as on
// the console, so the eval harness reads it back through the door's read
// route. The caller builds it only when the inject door is armed: on any
// other gateway nothing subscribes to chat.notify.inject.
func NewInjectNotifier(frames consoleFramePoster, log *slog.Logger) *Notifier {
	if log == nil {
		log = slog.Default()
	}
	return &Notifier{subject: lib.NotifySubjectInject, frames: frames, log: log, convPrefix: injectKeyPrefix}
}

// SetConversations arms requests aimed at a conversation the gateway holds.
// Call it before Start.
func (n *Notifier) SetConversations(c NotifyConversations) {
	n.conv = c
	if gc, ok := c.(gatewayConversations); ok {
		n.metrics = gc.g.metrics
	}
}

// ServesConversations reports whether conversation requests are armed.
func (n *Notifier) ServesConversations() bool {
	return n.conv != nil
}

// SetHomeSource points home requests at the home channel the operator
// projects into the pod (the backend's file, home_channel.go),
// read on every request while the CR names no home channel. Called before
// Start, read-only after.
func (n *Notifier) SetHomeSource(source func() (home string, present bool)) {
	n.homeSource = source
}

// SetHomeVerifier installs the check a file-sourced home passes before each
// home post. Called before Start, read-only after.
func (n *Notifier) SetHomeVerifier(verify func(ctx context.Context, home string) (refused string, err error)) {
	n.homeVerify = verify
}

// homeState is the home channel as it stands, "" for none (the CR's when
// set, else the projected file's), plus where an empty answer came from, for the
// logs: "cr" (none configured and no source), "file" (the projection names
// none) or "absent" (no projection is mounted: an operator older than it).
func (n *Notifier) homeState() (home, source string) {
	if n.home != "" || n.homeSource == nil {
		return n.home, "cr"
	}
	home, present := n.homeSource()
	if !present {
		return "", "absent"
	}
	return home, "file"
}

// Start subscribes the notifier on client and starts the worker that posts.
// The subscription survives connection rebuilds (lib.Client.SubscribeCore);
// stopping it also stops the worker once the queue drains.
func (n *Notifier) Start(client *lib.Client) (lib.Subscription, error) {
	n.jobs = make(chan notifyJob, notifyQueueDepth)
	n.done = make(chan struct{})
	n.startKeeper()
	sub, err := client.SubscribeCore(n.subject, n.handle)
	if err != nil {
		return nil, fmt.Errorf("notify: %w", err)
	}
	go n.work()
	home, source := n.homeState()
	n.log.Info("chat.notify route armed", "subject", n.subject, "home", home, "homeSource", source, "conversations", n.ServesConversations())
	// What an earlier process refused is read now, and digested at once
	// when this start already has a home channel (the CR's, or a projected
	// one), else at the first home request that finds one.
	n.primeKept()
	return &notifierSub{sub: sub, n: n}, nil
}

// notifyJob is one validated request waiting for the worker.
type notifyJob struct {
	req    lib.NotifyRequest
	answer func(lib.NotifyReply)
	// home is the home channel validate saw, the one this job posts into:
	// a projection that changes while the job waits or posts does not split
	// a report across two channels.
	home string
	// deadline is when the requester stops waiting for the answer; zero
	// when the request did not say.
	deadline time.Time
	// mark is the mark a conversation request's chat message carried, nil
	// when it carried none; reply draws it once the request is answered
	// with a post, and never for a request that posted nothing.
	mark *MarkState
	// dropLate drops the job unposted once its deadline has passed, rather
	// than posting it for a requester that stopped waiting: a scheduled
	// report's (postHomeReport), whose caller records a late post as one
	// whose outcome is unknown. A chat.notify request posts late, as before.
	dropLate bool
	// rootTask is the root of the task the request's reply_to named, as
	// postConsole resolved it for the frame; "" when it named none. reply
	// keeps the post under it.
	rootTask string
	// destination marks a scheduled report's post to its schedule's
	// destination (postDestinationReport): home is then that channel, which
	// passes checkDestination and not the home channel's check.
	destination bool
	// reportKept says the job's report was already kept in memory before
	// postConsole emitted the notify frame; storeReport, when non-nil, is
	// the durable bucket write to run after job.answer.
	reportKept  bool
	storeReport func()
	// failed, when set, is handed the error behind a refusal just before the
	// job is answered, so a requester in this process (postHomeReport) can
	// read the error's type; the answer itself carries only its text.
	failed func(error)
}

// fail hands err to the job's failed hook, when it has one.
func (j notifyJob) fail(err error) {
	if j.failed != nil {
		j.failed(err)
	}
}

// keepReport records a report in memory at once, with source (the
// request's card source, notifyCardSource), and returns the durable bucket
// write to run after job.answer (nil when there is none).
func (n *Notifier) keepReport(conversation, root, message, text, source string) func() {
	if keeper, ok := n.conv.(notifyMemoryReportKeeper); ok {
		store, _ := keeper.KeepReportMemory(conversation, root, message, text, source)
		return store
	}
	if keeper, ok := n.conv.(notifyReportKeeper); ok {
		keeper.KeepReport(conversation, root, message, text, source)
	}
	return nil
}

// notifyCardSource is the source a request's report is kept with: its
// Source when the request is a card's report (Report) and the source is on
// lib.CardReportSources, else "". Any other value is kept as no source,
// and the post goes out as it would with none. A sender from before the
// field sends none, so its card's report is kept with no source.
func notifyCardSource(req lib.NotifyRequest) string {
	if !req.Report {
		return ""
	}
	return lib.CardReportSource(req.Source)
}

// reply answers the job. When the answer says nothing was posted and the
// requester has already stopped waiting, nobody hears it and the requester
// has recorded the text as possibly posted ("outcome unknown"), so the loss
// is logged as an error naming the text, the one place it shows.
func (n *Notifier) reply(job notifyJob, r lib.NotifyReply) {
	if r.MessageID == "" && r.Error != "" && !job.deadline.IsZero() && time.Now().After(job.deadline) {
		n.log.Error("notify lost: not posted after its requester stopped waiting, which records it as possibly posted",
			"reason", r.Error, "thread", job.req.Thread, "conversation", job.req.Conversation,
			"text", firstLine(job.req.Text, notifyLostLineMax))
	}
	// A report that landed is kept for the reply under it: a post the
	// kanban notifier marked as a card's report (report, set on the settled
	// card's report post alone). Into a console conversation it is kept
	// under the task it reports on (reply_to, which the notifier puts on
	// every post into a console thread, progress notes included, so
	// reply_to alone cannot tell them apart); into a chat thread
	// (lib.ThreadKeyedConversation), under the key alone, for the next
	// human turn there to take once, since a thread reply names no task.
	// It is kept with the id of the post it landed as, for a click on one
	// of that post's buttons, which is under that report alone.
	// Kept in memory before answering so a caller acting as soon as the
	// reply arrives finds the report already recorded, while the durable
	// bucket write runs after job.answer so the requester never waits on KV.
	if r.Error == "" && r.MessageID != "" && job.req.Report && (job.rootTask != "" || lib.ThreadKeyedConversation(job.req.Conversation)) {
		if !job.reportKept {
			job.storeReport = n.keepReport(job.req.Conversation, job.rootTask, r.MessageID, job.req.Text, job.req.Source)
		}
	}
	job.answer(r)
	if r.Error == "" && job.storeReport != nil {
		job.storeReport()
	}
	// After the answer, so the requester does not wait on the session lock,
	// and only for a post that landed, so the ask's reaction comes off when
	// the answer is in the thread and not when it failed to be.
	if r.Error == "" && job.mark != nil {
		if marker, ok := n.conv.(notifyMarker); ok {
			n.queueMark(notifyMarkJob{conversation: job.req.Conversation, update: job.req.Update, mark: *job.mark, marker: marker})
		}
	}
}

// queueMark hands a mark to the mark worker without waiting. A full queue
// drops it, logged: a mark is state, so the conversation's next one restores
// it, and the route's worker never blocks on a session lock.
func (n *Notifier) queueMark(job notifyMarkJob) {
	n.marksOnce.Do(func() {
		n.marks = make(chan notifyMarkJob, notifyQueueDepth)
		go func() {
			for j := range n.marks {
				j.marker.MarkConversation(j.conversation, j.update, j.mark)
			}
		}()
	})
	select {
	case n.marks <- job:
	default:
		n.log.Warn("notify: mark dropped; the mark queue is full", "conversation", job.conversation)
	}
}

// firstLine is text's first line, cut to max runes.
func firstLine(text string, max int) string {
	line, _, _ := strings.Cut(strings.TrimSpace(text), "\n")
	if r := []rune(line); len(r) > max {
		return string(r[:max]) + "…"
	}
	return line
}

// notifierSub stops the subscription, closes the queue under the notifier's
// lock, and waits for the worker: it finishes the post in flight and refuses
// what is still queued, so every accepted request gets an answer while the
// connection is still open. In cmd/gateway this Stop is deferred after the
// client's Close, so it runs first.
type notifierSub struct {
	sub  lib.Subscription
	n    *Notifier
	once sync.Once
}

func (s *notifierSub) Stop() {
	s.once.Do(func() {
		s.sub.Stop()
		s.n.mu.Lock()
		s.n.stopping = true
		s.n.mu.Unlock()
		// Refuse what is queued now, not after the post in flight returns:
		// that post can outlast the grace (one relay call per chunk), and a
		// request still queued when the process exits gets no answer at all.
		s.n.drainRefusing()
		s.n.mu.Lock()
		close(s.n.jobs)
		// The keeper drains what is queued and exits; a later Start arms a
		// new one, so the closed queue is let go of here.
		keepDone := s.n.keepDone
		if s.n.keeps != nil {
			close(s.n.keeps)
			s.n.keeps = nil
		}
		s.n.mu.Unlock()
		// One grace for both waits, inside the pod's termination grace: an
		// instant, not a one-shot channel, so the second wait keeps whatever
		// the first left.
		end := time.Now().Add(notifyStopGrace)
		select {
		case <-s.n.done:
		case <-time.After(time.Until(end)):
			s.n.log.Warn("chat.notify worker did not finish before shutdown", "grace", notifyStopGrace)
		}
		// A keep or a digest in flight finishes inside its own store
		// timeout; wait for it so a refused post is not lost to the exit.
		kept := make(chan struct{})
		go func() {
			s.n.keptWG.Wait()
			if keepDone != nil {
				<-keepDone
			}
			close(kept)
		}()
		select {
		case <-kept:
		case <-time.After(time.Until(end)):
			s.n.log.Warn("a refused-post keep did not finish before shutdown", "grace", notifyStopGrace)
		}
	})
}

// handle runs on the subscription's goroutine. It answers shape, syntax, and
// queue-full refusals at once and queues accepted requests for the worker, which
// validates conversation records and answers either a refusal or success once the
// first post has landed. Posting here instead would hold every later request
// behind the relay calls of a long report.
func (n *Notifier) handle(m *nats.Msg) {
	if !strings.HasPrefix(m.Reply, lib.NotifyReplyPrefix) || len(m.Reply) == len(lib.NotifyReplyPrefix) {
		n.log.Warn("notify dropped: reply subject outside the notify reply namespace", "reply", m.Reply)
		return
	}
	answer := func(reply lib.NotifyReply) {
		body, err := json.Marshal(reply)
		if err != nil {
			n.log.Error("notify: encoding the reply", "err", err)
			return
		}
		if err := m.Respond(body); err != nil {
			n.log.Error("notify: replying", "reply", m.Reply, "err", err)
		}
	}
	req, home, refusal := n.validate(m.Data)
	if refusal != nil {
		if refusal.Kept {
			n.keepRefused(req, answer)
			return
		}
		answer(*refusal)
		return
	}
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.stopping {
		answer(n.refuseRetry(notifyStoppingRefusal))
		return
	}
	job := notifyJob{req: req, answer: answer, home: home}
	if req.WaitMillis > 0 {
		job.deadline = time.Now().Add(time.Duration(req.WaitMillis) * time.Millisecond)
	}
	select {
	case n.jobs <- job:
	default:
		answer(n.refuse(fmt.Sprintf("%d notifies are already waiting to post", notifyQueueDepth)))
	}
}

func (n *Notifier) work() {
	defer close(n.done)
	for job := range n.jobs {
		if n.isStopping() {
			n.reply(job, n.refuseRetry(notifyStoppingRefusal))
			continue
		}
		if job.dropLate && !job.deadline.IsZero() && time.Now().After(job.deadline) {
			job.answer(lib.NotifyReply{Error: "dropped unposted: its requester stopped waiting"})
			continue
		}
		n.post(job)
	}
}

// drainRefusing answers every request still in the queue with the stopping
// refusal. The worker may take one concurrently; it refuses it too.
func (n *Notifier) drainRefusing() {
	for {
		select {
		case job := <-n.jobs:
			n.reply(job, n.refuseRetry(notifyStoppingRefusal))
		default:
			return
		}
	}
}

// Run binds the route, retrying a failed bind with a capped backoff until it
// succeeds or ctx ends, then holds it until ctx ends and stops it. A bind
// that fails once is not a route that stays down for the life of the pod.
func (n *Notifier) Run(ctx context.Context, client *lib.Client) {
	wait := notifyStartRetryMin
	for {
		sub, err := n.Start(client)
		if err == nil {
			<-ctx.Done()
			sub.Stop()
			return
		}
		n.log.Error("chat.notify route not armed; retrying", "err", err, "in", wait)
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
		wait = min(wait*2, notifyStartRetryMax)
	}
}

func (n *Notifier) isStopping() bool {
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.stopping
}

// validate decodes one request and refuses what may not be posted.
// The home channel is read once here, a local file read when the operator
// projects it, and travels on the job; the worker posts with that value and
// reads the state again only to name the source in a refused-post log line.
func (n *Notifier) validate(data []byte) (lib.NotifyRequest, string, *lib.NotifyReply) {
	var req lib.NotifyRequest
	refuse := func(reason string) (lib.NotifyRequest, string, *lib.NotifyReply) {
		r := n.refuse(reason)
		return req, "", &r
	}
	if len(data) > notifyMaxBody {
		return refuse(fmt.Sprintf("request is %d bytes; the limit is %d", len(data), notifyMaxBody))
	}
	if err := json.Unmarshal(data, &req); err != nil {
		return refuse("request is not JSON: " + err.Error())
	}
	if source := notifyCardSource(req); source != req.Source {
		// Kept as no source, never refused: the post goes out as it would
		// with none.
		n.log.Debug("notify: source kept as none: not a card report's listed source",
			"conversation", req.Conversation, "report", req.Report, "bytes", len(req.Source))
		req.Source = source
	}
	if strings.TrimSpace(req.Text) == "" {
		// An empty request is how the kanban notifier's stand-in probes
		// whether the route is armed (any answer means it is), every few
		// minutes while any card subscribes to a home-space thread: refused,
		// but not worth a warning.
		n.log.Debug("notify: empty request (route probe) answered")
		r := lib.NotifyReply{Error: notifyEmptyText}
		return req, "", &r
	}
	if req.Conversation != "" || req.ContextID != "" {
		req, r := n.validateConversation(req)
		return req, "", r
	}
	home, source := n.homeState()
	if home == "" {
		n.log.Debug("notify refused: no home channel", "homeSource", source)
		if n.kept != nil && req.Thread == "" {
			// Answered by handle from the keep itself (keepRefused): Kept is
			// a promise the store has to have made good on first. Only a
			// top-level post is kept: a reply into a thread of the channel
			// (a follow-up, a card's note) is not a proactive post the digest
			// should count, and its thread is gone with the channel.
			r := lib.NotifyReply{Error: notifyNoHomeKept, Kept: true}
			return req, "", &r
		}
		return refuse(notifyNoHome)
	}
	// A home channel this route has: the digest owed to it posts beside
	// this request (the projected file arriving is seen here, not by an
	// event).
	n.digestKept(home)
	if req.Thread != "" && !n.threadOK(req.Thread, home) {
		return refuse(fmt.Sprintf("thread %q is not a thread of the home channel", req.Thread))
	}
	if req.Thread != "" && n.threadTS != nil {
		req.Thread = n.threadTS(req.Thread)
	}
	if utf8.RuneCountInString(req.Update) > notifyUpdateKeyMax {
		return refuse(fmt.Sprintf("the update key is longer than %d characters", notifyUpdateKeyMax))
	}
	if len(req.Blocks) > 0 {
		if _, ok := n.poster.(notifyBlocksPoster); !ok {
			return refuse("this backend posts text only; send the request without blocks")
		}
		var blocks []any
		if err := json.Unmarshal(req.Blocks, &blocks); err != nil || len(blocks) == 0 {
			return refuse("blocks must be a non-empty JSON array of Block Kit blocks")
		}
		if why := blocksMention(blocks); why != "" {
			return refuse("blocks carry a mention (" + why + "); the notify route posts no mentions, send them as text")
		}
		if kind := blocksInteractive(blocks); kind != "" {
			return refuse("blocks carry an interactive element (type " + kind + "); the gateway answers clicks only on the buttons it draws, so strip it")
		}
		if req.Update != "" {
			return refuse("a request with blocks takes no update key; the gateway edits chat messages and text by key, not Block Kit")
		}
	}
	return req, home, nil
}

// validateConversation checks the request's shape before queueing it for
// the worker. The session record check (ConversationContext) runs in post on
// the worker goroutine so a slow JetStream KV read does not hold the NATS
// subscription's delivery goroutine. Note that because the record check is
// deferred to the worker, invalid or unmatched conversation requests are
// refused only when the worker processes them, queuing behind earlier jobs
// and subject to the requester's deadline.
func (n *Notifier) validateConversation(req lib.NotifyRequest) (lib.NotifyRequest, *lib.NotifyReply) {
	refuse := func(reason string) (lib.NotifyRequest, *lib.NotifyReply) {
		r := n.refuse(reason)
		return req, &r
	}
	if n.conv == nil {
		return refuse(notifyNoConversations)
	}
	if req.Thread != "" {
		return refuse("a request names a thread or a conversation, not both")
	}
	if req.Conversation == "" || req.ContextID == "" {
		return refuse("a conversation request needs both the conversation and its context id")
	}
	if len(req.Blocks) > 0 {
		// Raw blocks are for home-channel posts; a conversation post carries
		// its layout in the request's chat field, which the gateway renders.
		return refuse("a conversation request carries no blocks")
	}
	if utf8.RuneCountInString(req.Update) > notifyUpdateKeyMax {
		return refuse(fmt.Sprintf("the update key is longer than %d characters", notifyUpdateKeyMax))
	}
	if !strings.HasPrefix(req.Conversation, n.convPrefix) || len(req.Conversation) == len(n.convPrefix) {
		return refuse(fmt.Sprintf("conversation %q is not on this route's backend", req.Conversation))
	}
	return req, nil
}

// post writes one accepted request, chunked, and answers it exactly once:
// after the first chunk lands, with where it landed, or with the reason it did
// not. The remaining chunks follow into the same thread; a failure among them
// is logged, since the caller already holds its answer and the start of the
// text is in the channel.
//
// For conversation requests, the session record lookup (ConversationContext)
// executes here on the worker rather than on the subscription delivery
// goroutine. If the JetStream KV read is slow, this worker (and any subsequent
// queued posts, including home alerts) is held for up to notifyLookupTimeout (5s).
// However, request acceptance and queue-full refusals remain non-blocking.
// If the gateway begins stopping while the session record lookup is in flight,
// post re-checks isStopping() after the lookup and answers with the stopping
// refusal rather than initiating new relay calls.
func (n *Notifier) post(job notifyJob) {
	if job.req.Conversation != "" {
		ctx, cancel := context.WithTimeout(context.Background(), notifyLookupTimeout)
		defer cancel()
		have, err := n.conv.ConversationContext(ctx, job.req.Conversation)
		if err != nil {
			n.log.Warn("notify: session record unreadable", "conversation", job.req.Conversation, "err", err)
			if errors.Is(err, errRecordUndecodable) {
				// One key's fault, which waiting won't fix and which the
				// sender learns nothing from: the one refusal.
				n.reply(job, n.refuse(notifyConversationRefused))
				return
			}
			n.reply(job, n.refuseRetry(notifyRecordUnreadable))
			return
		}
		if have == "" || have != job.req.ContextID {
			n.log.Warn("notify refused: no live conversation with that context", "conversation", job.req.Conversation)
			n.reply(job, n.refuse(notifyConversationRefused))
			return
		}
		if n.isStopping() {
			n.reply(job, n.refuseRetry(notifyStoppingRefusal))
			return
		}
	}
	if job.destination && !n.checkDestination(job) {
		return
	}
	if !job.destination && job.req.Conversation == "" && n.home == "" && job.home != "" && n.homeVerify != nil {
		// One check per job, on the worker, for a home the file named: the
		// CR's value is the install's word and is not checked.
		ctx, cancel := context.WithTimeout(context.Background(), notifyHomeCheckTimeout)
		refused, err := n.homeVerify(ctx, job.home)
		cancel()
		switch {
		case err != nil:
			n.log.Warn("notify: the home channel could not be checked; posting as it stands", "home", job.home, "err", err)
		case refused != "":
			n.log.Warn("notify refused", "home", job.home, "reason", refused)
			job.fail(errHomeChannelRefused)
			n.reply(job, n.refuse(fmt.Sprintf(notifyHomeRefused, refused)))
			return
		}
	}
	if n.frames != nil {
		n.postConsole(job)
		return
	}
	// A conversation request never carries blocks (validateConversation),
	// and postBlocks posts only into home, so the conversation test goes
	// first: the order is a second guard, not the only one.
	if len(job.req.Blocks) > 0 && job.req.Conversation == "" {
		n.postBlocks(job)
		return
	}
	if job.req.Conversation == "" && (len(job.req.Chat) > 0 || job.req.Update != "") && n.postHome(job) {
		return
	}
	if job.req.Conversation != "" && len(job.req.Chat) > 0 {
		// A bad mark drops alone (postConversation logs the rules broken).
		if mark := chatmsg.ReadNotify(job.req.Text, job.req.Chat).Mark; mark != nil {
			job.mark = &MarkState{Ask: mark.Ask, Settle: mark.Settle}
		}
	}
	if job.req.Conversation != "" && (len(job.req.Chat) > 0 || job.req.Update != "" || job.req.AnswerTo != "") && n.postConversation(job) {
		return
	}
	thread := job.req.Thread
	// chat is the channel a home post landed in, named in the answer
	// (lib.NotifyReply.ChatID); a conversation's answer names none.
	chat := job.home
	if job.req.Conversation != "" {
		thread = job.req.Conversation
		chat = ""
	}
	var first string
	answered := false
	// A home post the agent made on its own carries the rating controls on
	// its last chunk (postHomeText), as a rated answer's text does.
	feedback := ""
	// Only a post that opens a thread: a keyed edit that fell through to
	// chunks here is a reply under its alert, which keeps the controls.
	if job.req.Conversation == "" && job.req.Thread == "" {
		feedback = n.homeFeedback(job.req.Update, "")
	}
	chunks := chatChunks(job.req.Text, n.pieceSize(job.req.Thread))
	for i, chunk := range chunks {
		var message, landed string
		var err error
		switch {
		case job.req.Conversation != "":
			message, err = n.conv.Post(job.req.Conversation, chunk)
		case i == len(chunks)-1:
			message, landed, err = n.postHomeText(job.home, thread, OutMessage{Text: chunk, Feedback: feedback})
		default:
			message, landed, err = n.poster.PostNotify(job.home, thread, chunk)
		}
		if err != nil {
			hint := ""
			if job.req.Conversation == "" && !job.destination {
				hint = n.homePostHint(err)
			}
			n.log.Error("notify post failed", "home", job.home, "thread", thread, "chunk", i+1, "err", err, "hint", hint)
			if !answered {
				job.fail(&homePosterError{err: err})
				n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
			}
			return
		}
		if landed != "" {
			thread = landed
		}
		if !answered {
			answered = true
			first = message
			if job.req.Conversation == "" && job.req.Update != "" && job.req.Thread == "" && thread != "" && n.threadRecorder != nil {
				// A keyed home post too long for postHome opened its
				// thread with this first chunk: its record write starts
				// before the reply, as postHome's does, so a later chunk's
				// failure can't leave a thread the caller was told of
				// unrecorded. The write itself lands in the background.
				n.threadRecorder(n.backend, job.home, thread)
			}
			n.reply(job, lib.NotifyReply{MessageID: first, ThreadID: thread, ChatID: chat})
		}
	}
	n.log.Info("notify posted", "home", job.home, "thread", thread, "message", first)
}

// postConsole answers a console conversation's request with one notify
// frame: the text whole (the chat message's text is its fallback, and the
// console renders text), an Update key editing the frame its key last posted
// here, ReplyTo passed on when it is a task id's shape, and the report mark
// passed on as the frame's Report. The notifier puts reply_to on every post
// into a console thread, progress notes included, so a client gathers a
// turn's posts by it; the mark is what tells the one post the gateway keeps
// a report under, and the console page offers a reply under that frame alone.
func (n *Notifier) postConsole(job notifyJob) {
	conversation, key := job.req.Conversation, job.req.Update
	messageID, edit := "", false
	if key != "" {
		if message, ok := n.updates.get(conversation, key); ok {
			messageID, edit = message, true
		}
	}
	replyTo := job.req.ReplyTo
	if replyTo != "" && !lib.ValidSubjectToken(replyTo) {
		n.log.Warn("notify: reply_to dropped: not a task id", "conversation", conversation, "bytes", len(replyTo))
		replyTo = ""
	}
	// A card filed in a delegated child's turn names the child, which the
	// console client was never told of; it knows the chain by its root.
	if rooter, ok := n.conv.(replyToRooter); ok && replyTo != "" {
		ctx, cancel := context.WithTimeout(context.Background(), notifyLookupTimeout)
		replyTo = rooter.ReplyToRoot(ctx, conversation, replyTo)
		cancel()
	}
	job.rootTask = replyTo
	var rollbackReport func()
	if job.req.Report && job.rootTask != "" {
		// Kept in memory before the frame goes out, as handlePlantReport
		// does, so a reader woken by the frame finds the report at once;
		// the durable bucket write runs in reply after job.answer, and a
		// failed frame rolls the memory entry back.
		if keeper, ok := n.conv.(notifyMemoryReportKeeper); ok {
			job.storeReport, rollbackReport = keeper.KeepReportMemory(conversation, job.rootTask, messageID, job.req.Text, job.req.Source)
			job.reportKept = true
		}
	}
	message, err := n.frames.PostNotifyFrame(conversation, messageID, job.req.Text, replyTo, job.req.Report, edit)
	if err != nil {
		if rollbackReport != nil {
			rollbackReport()
		}
		n.log.Error("notify post failed", "conversation", conversation, "update", key, "err", err)
		n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
		return
	}
	if key != "" {
		n.updates.put(conversation, key, message)
	}
	n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: conversation})
	n.log.Info("notify posted", "conversation", conversation, "message", message, "update", key, "replyTo", replyTo)
}

// postConversation answers a conversation request that carries a chat
// message or an update key (spec-a2a-payloads.md, "Card work after the task
// ends"), and reports whether it did. The chat message is read and
// validated as on the bus; one that breaks a rule is dropped whole, logged
// and counted, and its text stands. A keyed request edits the message its
// key last posted in this conversation, laid out or as text, and posts one
// message when the key has none here (another conversation's, one
// forgotten, one lost to a restart) or the edit fails, so the key is one
// message per conversation: its text goes as one message, cut to one
// chunk, since an edit reaches one message only. An unkeyed request whose
// chat message the adapter lays out is one message; otherwise it is not
// answered here, and post sends its text in chunks as it always has. The
// mark a chat message carries is drawn on the ask of the chain its update
// key is bound to once a post answers the request (reply, applyNotifyMark).
func (n *Notifier) postConversation(job notifyJob) bool {
	conversation := job.req.Conversation
	reading := chatmsg.ReadNotify(job.req.Text, job.req.Chat)
	if len(reading.Problems) > 0 {
		n.metrics.chatMessage(chatInvalid)
		what := "notify: " + chatDroppedWhat(chatmsg.Notify, reading)
		for _, p := range reading.Problems {
			n.log.Warn(what, "conversation", conversation, "rule", truncateRunes(p.Error(), chatProblemMax))
		}
	}
	m := OutMessage{Text: job.req.Text, Chat: layoutOf(reading)}
	key := job.req.Update
	if key == "" {
		// The card report that settles an ask's plan is that ask's answer
		// (the sender says so, naming the plan), and the one post on the
		// route that is rated, laid out or as text.
		if ft, ok := n.conv.(notifyFeedbackTarget); ok && job.req.AnswerTo != "" {
			m.Feedback = ft.AnswerFeedbackTarget(conversation, job.req.AnswerTo)
		}
		if m.Chat == nil {
			if m.Feedback == "" {
				return false
			}
			return n.postRatedText(job, m)
		}
		message, err := n.conv.PostMessage(conversation, m)
		if !n.chatOutcome(conversation, err) {
			if m.Feedback != "" {
				// The text fallback keeps the rating, as the relay's does.
				return n.postRatedText(job, m)
			}
			return false
		}
		n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: conversation})
		n.log.Info("notify posted", "conversation", conversation, "message", message, ratedAttr(m.Feedback), "chat", true)
		return true
	}
	text := OutMessage{Text: truncateRunes(m.Text, n.pieceSize(conversation))}
	if message, ok := n.updates.get(conversation, key); ok {
		edited, err := n.editKeyed(conversation, message, m, text)
		if err != nil {
			n.reply(job, lib.NotifyReply{Error: "edit failed: " + err.Error()})
			return true
		}
		if edited {
			n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: conversation})
			n.log.Info("notify edited", "conversation", conversation, "message", message, "update", key)
			return true
		}
	}
	var message string
	var err error
	if m.Chat != nil {
		message, err = n.conv.PostMessage(conversation, m)
		if !n.chatOutcome(conversation, err) {
			message, err = n.conv.PostMessage(conversation, text)
		}
	} else {
		message, err = n.conv.PostMessage(conversation, text)
	}
	if err != nil {
		n.log.Error("notify post failed", "conversation", conversation, "update", key, "err", err)
		n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
		return true
	}
	n.updates.put(conversation, key, message)
	n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: conversation})
	n.log.Info("notify posted", "conversation", conversation, "message", message, "update", key)
	return true
}

// postRatedText posts an answer as its text, chunked under the cap, the
// rating controls on its last chunk (Gateway.postMessage does the same for
// the relay's answers), and reports whether it answered the request. As the
// plain text post does, it answers once the first chunk lands, so a later
// chunk that fails is logged rather than reposting the whole report. A last
// chunk the backend will not draw the controls on posts as plain text.
func (n *Notifier) postRatedText(job notifyJob, m OutMessage) bool {
	conversation := job.req.Conversation
	chunks := chatChunks(m.Text, n.pieceSize(conversation))
	if len(chunks) == 0 {
		return false
	}
	// rated is the marked post accepted; a backend that draws no controls
	// accepts it as text.
	first, rated := "", false
	for i, chunk := range chunks {
		var message string
		var err error
		if i == len(chunks)-1 {
			message, err = n.conv.PostMessage(conversation, OutMessage{Text: chunk, Feedback: m.Feedback})
			if err == nil {
				rated = true
			} else {
				n.log.Warn("notify: the rated post failed; posting it without rating controls", "conversation", conversation, ratedAttr(m.Feedback), "err", err)
				message, err = n.conv.Post(conversation, chunk)
			}
		} else {
			message, err = n.conv.Post(conversation, chunk)
		}
		if err != nil {
			n.log.Error("notify post failed", "conversation", conversation, ratedAttr(m.Feedback), "err", err)
			if i == 0 {
				n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
			}
			return true
		}
		if i == 0 {
			first = message
			n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: conversation})
		}
	}
	n.log.Info("notify posted", "conversation", conversation, "message", first, ratedAttr(m.Feedback), "rated", rated)
	return true
}

// postHome answers a home-channel request that carries a chat message (the
// cron relay's fleet-audit card, the first inventory's, a triage card's plan)
// or an update key (the event watcher's alert, the triage that edits it), and
// reports whether it did. The chat message is read and validated as a
// conversation request's is; one that breaks a rule is dropped whole, logged
// and counted, and so is one the backend refuses, and the text stands. A key
// is one message per home thread, as it is per conversation
// (spec-a2a-payloads.md, "Card work after the task ends"), in the same table
// and under the same bounds: a keyed request edits the message its key last
// posted on the thread, laid out or as text, and posts one message when the
// key has none there (another thread's, one forgotten, one lost to a
// restart, a backend that does not edit) or the message can no longer be
// edited. A keyed message is one message, so its text goes as text only
// when it fits one chunk: a keyed request whose text is longer and whose
// layout does not land (none, refused, or a backend without one) is not
// answered here, and post sends the text in chunks, unkeyed, as it did
// before this route read keys. A keyed request with no thread starts one
// and binds its key to it, so the request that edits it names that thread.
// An unkeyed request whose chat message the backend lays out is one
// message; otherwise it is not answered here either. The mark is not read
// on a home post: it is drawn on an ask's plan, which a home thread has
// none of.
func (n *Notifier) postHome(job notifyJob) bool {
	home, thread, key := job.home, job.req.Thread, job.req.Update
	m := OutMessage{Text: job.req.Text, Feedback: n.homeFeedback(key, thread)}
	if len(job.req.Chat) > 0 {
		reading := chatmsg.ReadNotify(job.req.Text, job.req.Chat)
		if len(reading.Problems) > 0 {
			n.metrics.chatMessage(chatInvalid)
			for _, p := range reading.Problems {
				n.log.Warn("notify: "+chatDroppedWhat(chatmsg.Notify, reading),
					"home", home, "rule", truncateRunes(p.Error(), chatProblemMax))
			}
		}
		m.Chat = layoutOf(reading)
	}
	poster, lays := n.poster.(notifyChatPoster)
	if m.Chat != nil && !lays {
		n.metrics.chatMessage(chatTextOnly)
		m.Chat = nil
	}
	if key == "" {
		if m.Chat == nil {
			return false
		}
		message, landed, err := poster.PostNotifyMessage(home, thread, m)
		if !n.chatOutcome(home, err) {
			return false
		}
		n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: landed, ChatID: home})
		n.log.Info("notify posted", "home", home, "thread", landed, "message", message, "chat", true)
		return true
	}
	text := OutMessage{Text: m.Text, Feedback: m.Feedback}
	fits := utf8.RuneCountInString(m.Text) <= n.pieceSize(thread)
	if m.Chat == nil && !fits {
		return false
	}
	var textEdit *OutMessage
	if fits {
		textEdit = &text
	}
	if editor, edits := n.poster.(notifyChatEditor); edits && thread != "" {
		if message, ok := n.updates.get(notifyHomeKeyPrefix+thread, key); ok {
			edit := func(m OutMessage) error { return editor.EditNotifyMessage(home, thread, message, m) }
			edited, err := n.editKeyedWith(edit, home, []any{"home", home, "thread", thread, "message", message}, m, textEdit)
			if errors.Is(err, errNotifyNoTextEdit) {
				return false
			}
			if err != nil {
				n.reply(job, lib.NotifyReply{Error: "edit failed: " + err.Error()})
				return true
			}
			if edited {
				n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: thread, ChatID: home})
				n.log.Info("notify edited", "home", home, "thread", thread, "message", message, "update", key)
				return true
			}
		}
	}
	var message, landed string
	var err error
	if m.Chat != nil {
		message, landed, err = poster.PostNotifyMessage(home, thread, m)
		if !n.chatOutcome(home, err) {
			if !fits {
				return false
			}
			message, landed, err = n.postHomeText(home, thread, text)
		}
	} else {
		message, landed, err = n.postHomeText(home, thread, text)
	}
	if err != nil {
		n.log.Error("notify post failed", "home", home, "thread", thread, "update", key, "err", err, "hint", n.homePostHint(err))
		n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
		return true
	}
	if landed == "" {
		landed = thread
	}
	if landed != "" {
		if n.threadRecorder != nil && thread == "" {
			// Only a thread this post opened: a reply into a thread the
			// request named puts nothing on the record, so no notify
			// caller can add an existing thread to it.
			n.threadRecorder(n.backend, home, landed)
		}
		n.updates.put(notifyHomeKeyPrefix+landed, key, message)
		if m.Feedback != "" {
			// The thread's opening post was rated: its key's later edit
			// keeps the controls (homeFeedback).
			n.updates.markRated(notifyHomeKeyPrefix+landed, key)
		}
	}
	n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: landed, ChatID: home})
	n.log.Info("notify posted", "home", home, "thread", landed, "message", message, "update", key, "chat", m.Chat != nil)
	return true
}

// postHomeText posts m's text as one home message: with its rating controls
// when it is marked for rating and the backend draws them on a home post
// (notifyChatPoster), and as plain text otherwise or when the backend
// refuses the controls. Any other failure is returned as it is: the post
// may have landed, and a second one would post it twice.
func (n *Notifier) postHomeText(home, thread string, m OutMessage) (message, landed string, err error) {
	if poster, lays := n.poster.(notifyChatPoster); lays && m.Feedback != "" {
		message, landed, err = poster.PostNotifyMessage(home, thread, OutMessage{Text: m.Text, Feedback: m.Feedback})
		if !errors.Is(err, ErrLayoutRefused) {
			return message, landed, err
		}
		n.log.Warn("notify: the rated home post was refused; posting it without rating controls", "home", home, "thread", thread, "err", err)
	}
	return n.poster.PostNotify(home, thread, m.Text)
}

// editKeyed edits a keyed message to m, laid out when the adapter lays it
// out and as text otherwise, and reports whether an edit landed.
func (n *Notifier) editKeyed(conversation, message string, m, text OutMessage) (bool, error) {
	edit := func(m OutMessage) error { return n.conv.EditMessage(conversation, message, m) }
	return n.editKeyedWith(edit, conversation, []any{"conversation", conversation}, m, &text)
}

// editKeyedWith is editKeyed through edit, the backend's edit of the one
// message. where names the conversation or home channel for the outcome
// count, scope is what the log says of the message's place, and text is the
// edit made when the layout does not land, or nil when none may be (the
// text does not fit one message): then a refused layout leaves the message
// as it was and the answer is errNotifyNoTextEdit, and a gone message
// reports no edit, as a failed text edit does, so the caller posts anew.
func (n *Notifier) editKeyedWith(edit func(OutMessage) error, where string, scope []any, m OutMessage, text *OutMessage) (bool, error) {
	var layoutErr error
	if m.Chat != nil {
		layoutErr = edit(m)
		if isTransientEdit(layoutErr) {
			// Neither a refusal nor a gone message: a rate limit or an
			// outage. A text edit now would strip the card's layout and
			// close an open question's buttons, so the layout is tried
			// once more and, failing again, the message is left as it is
			// and the request answered with the error; the key stays, so
			// the sender's next request edits it.
			layoutErr = edit(m)
			if isTransientEdit(layoutErr) {
				n.log.Warn("notify: the keyed edit failed twice; the message is left as it was", append(scope, "err", layoutErr)...)
				return false, layoutErr
			}
		}
		if layoutErr == nil || errors.Is(layoutErr, ErrTextOnly) {
			if n.chatOutcome(where, layoutErr) {
				return true, nil
			}
		}
	}
	if errors.Is(layoutErr, ErrMessageGone) {
		// The message itself is gone: the layout was not what failed, so
		// nothing is counted refused, no text edit is tried on it, and the
		// request posts anew.
		n.log.Warn("notify: editing the keyed message failed; posting a new one", append(scope, "err", layoutErr)...)
		return false, nil
	}
	if text == nil {
		if layoutErr != nil && !errors.Is(layoutErr, ErrTextOnly) {
			n.chatOutcome(where, layoutErr)
		}
		return false, errNotifyNoTextEdit
	}
	if err := edit(*text); err != nil {
		// The message itself cannot be edited (gone, or the API failing):
		// the layout was not what failed, so nothing is counted refused,
		// and the request posts anew.
		n.log.Warn("notify: editing the keyed message failed; posting a new one", append(scope, "err", err)...)
		return false, nil
	}
	if layoutErr != nil && !errors.Is(layoutErr, ErrTextOnly) {
		// The text edit landed where the layout did not.
		n.chatOutcome(where, layoutErr)
	}
	return true, nil
}

// isTransientEdit reports an edit error that says nothing about the layout
// or the message: not a refusal, not a gone message, not text-only.
func isTransientEdit(err error) bool {
	return err != nil && !errors.Is(err, ErrTextOnly) && !errors.Is(err, ErrLayoutRefused) && !errors.Is(err, ErrMessageGone)
}

// chatOutcome is Gateway.chatOutcome for the route: it counts what became
// of a chat message the adapter was handed and reports whether it was laid
// out.
func (n *Notifier) chatOutcome(conversation string, err error) bool {
	switch {
	case err == nil:
		n.metrics.chatMessage(chatRendered)
		return true
	case errors.Is(err, ErrTextOnly):
		n.metrics.chatMessage(chatTextOnly)
	case errors.Is(err, ErrLayoutRefused):
		n.metrics.chatMessage(chatRefused)
		n.log.Warn("notify: chat message not rendered; posting its text fallback", "conversation", conversation, "err", err)
	default:
		n.log.Warn("notify: chat message post or edit failed; trying its text", "conversation", conversation, "err", err)
	}
	return false
}

// notifyUpdates remembers, per conversation or home thread (keyed
// notifyHomeKeyPrefix+thread), the message each update key last posted: at
// most notifyUpdateKeysMax keys an entry and notifyUpdateConversationsMax
// entries, the least recently used forgotten first, so a plan edited all
// along outlives the questions filed after it.
// Process memory, so a restart forgets every key and the next request with
// one posts anew, as the spec allows. Only the notifier's one worker uses
// it, so it takes no lock.
type notifyUpdates struct {
	byConversation map[string]*notifyKeys
	order          []string
}

type notifyKeys struct {
	messages map[string]string
	order    []string
	// ratedKeys are the keys whose message was posted with rating controls
	// (markRated), forgotten with the key.
	ratedKeys map[string]bool
}

// markRated records that key's message on conversation carries rating
// controls, so the edit that rewrites it keeps them. A key not in the
// table records nothing.
func (u *notifyUpdates) markRated(conversation, key string) {
	keys := u.byConversation[conversation]
	if keys == nil {
		return
	}
	if _, ok := keys.messages[key]; !ok {
		return
	}
	if keys.ratedKeys == nil {
		keys.ratedKeys = map[string]bool{}
	}
	keys.ratedKeys[key] = true
}

// rated reports whether key's message on conversation carries rating
// controls.
func (u *notifyUpdates) rated(conversation, key string) bool {
	keys := u.byConversation[conversation]
	return keys != nil && keys.ratedKeys[key]
}

func (u *notifyUpdates) get(conversation, key string) (string, bool) {
	keys := u.byConversation[conversation]
	if keys == nil {
		return "", false
	}
	message, ok := keys.messages[key]
	if ok {
		u.order = moveToEnd(u.order, conversation)
		keys.order = moveToEnd(keys.order, key)
	}
	return message, ok
}

// moveToEnd moves item to the end of order, the most recently used place.
func moveToEnd(order []string, item string) []string {
	for i, v := range order {
		if v == item {
			return append(append(order[:i:i], order[i+1:]...), item)
		}
	}
	return order
}

func (u *notifyUpdates) put(conversation, key, message string) {
	if u.byConversation == nil {
		u.byConversation = map[string]*notifyKeys{}
	}
	keys := u.byConversation[conversation]
	if keys == nil {
		keys = &notifyKeys{messages: map[string]string{}}
		u.byConversation[conversation] = keys
		u.order = append(u.order, conversation)
		if len(u.order) > notifyUpdateConversationsMax {
			delete(u.byConversation, u.order[0])
			u.order = u.order[1:]
		}
	}
	u.order = moveToEnd(u.order, conversation)
	if _, ok := keys.messages[key]; ok {
		keys.order = moveToEnd(keys.order, key)
	} else {
		keys.order = append(keys.order, key)
		if len(keys.order) > notifyUpdateKeysMax {
			delete(keys.messages, keys.order[0])
			delete(keys.ratedKeys, keys.order[0])
			keys.order = keys.order[1:]
		}
	}
	keys.messages[key] = message
}

// blocksMention reports a mention anywhere in decoded Block Kit, or "": a
// mrkdwn token that pings (<!channel>, <!here>, <!everyone>, <!subteam^…>,
// <@U…>) in any string, or a rich_text element that does (broadcast, user,
// usergroup). The text path escapes < and > so none of these can render
// (toMrkdwn); blocks are posted as Block Kit, so the same bound is a refusal
// instead, and the caller falls back to the escaped text. A link (<https://…>)
// is not a mention and passes.
func blocksMention(v any) string {
	switch node := v.(type) {
	case string:
		if m := notifyMentionPattern.FindString(node); m != "" {
			return strings.TrimSpace(m)
		}
	case []any:
		for _, item := range node {
			if why := blocksMention(item); why != "" {
				return why
			}
		}
	case map[string]any:
		if kind, _ := node["type"].(string); slices.Contains(notifyMentionElements, kind) {
			return "a " + kind + " element"
		}
		for _, item := range node {
			if why := blocksMention(item); why != "" {
				return why
			}
		}
	}
	return ""
}

// notifyInteractiveTypes are the block and element types a click or an
// entry arrives from. The gateway answers clicks only on the choice buttons
// and rating controls it draws itself, so a click on one of these would do
// nothing for the user, or, on a rating block a sender wrote, rate under a
// task id the sender chose; validate refuses them rather than trusting the
// sender to strip them.
var notifyInteractiveTypes = []string{
	"actions", "input", "button", "overflow", "checkboxes", "radio_buttons",
	slackContextActionsBlock, slackFeedbackButtons, "icon_button",
	"datepicker", "timepicker", "datetimepicker", "plain_text_input",
	"static_select", "external_select", "users_select", "conversations_select", "channels_select",
	"multi_static_select", "multi_external_select", "multi_users_select",
	"multi_conversations_select", "multi_channels_select",
}

// blocksInteractive is the first interactive block or element type in v, or
// "" when there is none.
func blocksInteractive(v any) string {
	switch node := v.(type) {
	case []any:
		for _, item := range node {
			if kind := blocksInteractive(item); kind != "" {
				return kind
			}
		}
	case map[string]any:
		if kind, _ := node["type"].(string); slices.Contains(notifyInteractiveTypes, kind) {
			return kind
		}
		for _, item := range node {
			if kind := blocksInteractive(item); kind != "" {
				return kind
			}
		}
	}
	return ""
}

// slackThreadOK admits a Slack reply thread: "<channel>/<ts>" when channel
// is home, or a bare ts. A bare ts names no channel, so it can only ever
// thread (or fail to thread) inside home; the qualified form is what a sender
// that knows the thread's channel sends, so a thread from a DM or another
// channel is refused rather than posted into home.
func slackThreadOK(thread, home string) bool {
	channel, ts, qualified := strings.Cut(thread, "/")
	if !qualified {
		return slackIsTS(thread)
	}
	return channel == home && slackIsTS(ts)
}

// slackThreadTS is the ts of an admitted Slack thread, qualified or bare.
func slackThreadTS(thread string) string {
	if _, ts, qualified := strings.Cut(thread, "/"); qualified {
		return ts
	}
	return thread
}

// postBlocks writes a Block Kit request as one message: blocks are not
// chunked, so the text is only the notification and fallback, cut to one
// chunk. validate has already refused blocks to a backend without them.
func (n *Notifier) postBlocks(job notifyJob) {
	poster := n.poster.(notifyBlocksPoster)
	message, landed, err := poster.PostNotifyBlocks(job.home, job.req.Thread, truncateRunes(job.req.Text, n.pieceSize(job.req.Thread)), job.req.Blocks,
		n.homeFeedback("", job.req.Thread))
	if err != nil {
		n.log.Error("notify blocks post failed", "home", job.home, "thread", job.req.Thread, "err", err, "hint", n.homePostHint(err))
		n.reply(job, lib.NotifyReply{Error: "post failed: " + err.Error()})
		return
	}
	n.reply(job, lib.NotifyReply{MessageID: message, ThreadID: landed, ChatID: job.home})
	n.log.Info("notify posted", "home", job.home, "thread", landed, "message", message, "blocks", true)
}

// homeFeedback is the id a home post with update key (empty for none) on
// thread (empty: it opens one) is rated under, or "" when it is not rated:
// answer feedback is off, the route has no conversations to ask, or the post
// is a reply in a thread. A thread's opening post is what the agent posted
// on its own: a keyed one is an alert, whose thread its triage edits under
// the same key, and any other a report. A reply (a triage card's plan or
// progress under the alert) is not rated, except the edit of an opening post
// that was, which keeps its controls.
func (n *Notifier) homeFeedback(key, thread string) string {
	pf, ok := n.conv.(notifyPostFeedback)
	if !ok {
		return ""
	}
	if thread != "" && (key == "" || !n.updates.rated(notifyHomeKeyPrefix+thread, key)) {
		return ""
	}
	kind := postKindReport
	if key != "" {
		kind = postKindAlert
	}
	return pf.PostFeedbackTarget(kind, key)
}

// inHome reports whether thread is a thread resource of the home space
// ("spaces/AAA/threads/BBB", nothing nested further).
func inHome(thread, home string) bool {
	id, ok := strings.CutPrefix(thread, home+gchatThreadsToken)
	return ok && id != "" && !strings.Contains(id, "/")
}

// homePostHint names where a home channel Slack refused came from, so an
// admin finds a bad record edit or CR value from the log; "" for any other
// error. The projection is the operator's; the record or the CR is the fix.
func (n *Notifier) homePostHint(err error) string {
	if err == nil {
		return ""
	}
	msg := err.Error()
	for _, code := range homePostChannelErrors {
		if strings.Contains(msg, code) {
			_, source := n.homeState()
			return fmt.Sprintf("Slack refused the home channel (%s); it came from the %s: fix the record or spec.integration.slack.homeChannel", code, source)
		}
	}
	return ""
}

func (n *Notifier) refuse(reason string) lib.NotifyReply {
	n.log.Warn("notify refused", "reason", reason)
	return lib.NotifyReply{Error: reason}
}

// refuseRetry is a refusal the sender should wait out rather than count
// against the destination (lib.NotifyReply.Retry).
func (n *Notifier) refuseRetry(reason string) lib.NotifyReply {
	r := n.refuse(reason)
	r.Retry = true
	return r
}

// gatewayConversations is the gateway's NotifyConversations: session records
// from its registry, posts through the backend adapter.
type gatewayConversations struct {
	g      *Gateway
	poster Adapter
}

func (c gatewayConversations) ConversationContext(ctx context.Context, key string) (string, error) {
	rec, err := c.g.reg.Get(ctx, key)
	if err != nil || rec == nil {
		return "", err
	}
	return rec.ContextID, nil
}

// AnswerFeedbackTarget is the root task of the ask the plan key answerTo is
// bound to, when answer feedback is on (notifyFeedbackTarget). A key no ask
// holds (a plan that never carried a mark, or one evicted) rates nothing
// rather than guessing at the conversation's latest ask. So does a chain
// that did not hand its ask to cards (TaskRef.CardsAnswer), which a key
// bound after a restart can name, and a chain whose card answer was
// already rated: an ask's follow-up cards can settle a second plan.
func (c gatewayConversations) AnswerFeedbackTarget(conversation, answerTo string) string {
	g := c.g
	desk := g.feedback.Load()
	if desk == nil {
		return ""
	}
	// The notify worker's lookup bound, as post's own read of the record.
	ctx, cancel := context.WithTimeout(g.runCtx, notifyLookupTimeout)
	defer cancel()
	rec, err := g.reg.Get(ctx, conversation)
	if err != nil {
		g.log.Warn("answer feedback: the session record could not be read; the card answer posts unrated", "conversation", conversation, "err", err)
		return ""
	}
	if rec == nil {
		return ""
	}
	i := rec.notifyChainIndex(answerTo)
	if i < 0 {
		return ""
	}
	root := rec.Tasks[i].rootID()
	if ref, ok := rec.TaskRefFor(root); !ok || !ref.CardsAnswer {
		return ""
	}
	if !desk.claimCardAnswer(root) {
		return ""
	}
	return root
}

// ReplyToRoot is the task a console client knows taskID by: the root of its
// delegation chain (observedAs), since a client is told of a chain only
// under its root. A task the conversation's record does not hold, or a
// record that cannot be read, gives taskID back unchanged.
func (c gatewayConversations) ReplyToRoot(ctx context.Context, conversation, taskID string) string {
	rec, err := c.g.reg.Get(ctx, conversation)
	if err != nil || rec == nil {
		return taskID
	}
	if _, ok := rec.TaskRefFor(taskID); !ok {
		return taskID
	}
	root, _ := rec.observedAs(taskID)
	return root
}

// KeepReport keeps a report the route posted into a conversation as
// message, under the root of the task it reported on, or under the
// conversation alone when root is "" (notifyReportKeeper), with the incident
// source of the run that posted it.
func (c gatewayConversations) KeepReport(conversation, root, message, text, incidentSource string) {
	c.g.reports.putAs(conversation, root, message, text, incidentSource)
}

// KeepReportMemory records a report in memory at once, with incidentSource,
// and returns the durable bucket write to run after job.answer along with a
// rollback closure if emitting the post fails (notifyMemoryReportKeeper).
func (c gatewayConversations) KeepReportMemory(conversation, root, message, text, incidentSource string) (func(), func()) {
	return c.g.reports.keepMemoryAs(conversation, root, message, text, incidentSource)
}

// KeepPlantedReport keeps a report the inject door's plant route planted,
// under the root it minted, in the plant route's own cache (ReportKeeper).
// A plant that the door marked as the post of an alert route's run
// (alertRun) is kept with the alert runs' incident source, and each other
// plant with none. That cache has no stored rows (a durable plant's row is
// written apart from it, KeepDurablePlantedReport), so the source of a plant
// stays in memory with its text.
func (c gatewayConversations) KeepPlantedReport(conversation, root, text string, alertRun bool) {
	incidentSource := ""
	if alertRun {
		incidentSource = lib.IncidentSourceAlert
	}
	// A planted report is kept with no message id. A click through the inject
	// door names the clicked message in its request, and the door sets the
	// root of that report as the turn's replyTo (InjectAdapter.clickedRoot):
	// the gateway reads the report by the root.
	c.g.planted.putAs(conversation, root, "", text, incidentSource)
}

// KeepDurablePlantedReport is a durable plant of the inject door's plant
// route (DurableReportKeeper): the report is stored at conversation's
// inject thread address (pushedReports.storePlanted), then kept in the plant
// route's cache with source, as KeepPlantedReport keeps one. A refused or
// failed store keeps nothing.
func (c gatewayConversations) KeepDurablePlantedReport(conversation, root, text, source string) error {
	if err := c.g.reports.storePlanted(conversation, root, text, source); err != nil {
		return err
	}
	c.g.planted.putAs(conversation, root, "", text, source)
	return nil
}

func (c gatewayConversations) Post(conversation, text string) (string, error) {
	return c.poster.Post(conversation, text)
}

func (c gatewayConversations) PostMessage(conversation string, m OutMessage) (string, error) {
	return c.poster.PostMessage(conversation, m)
}

func (c gatewayConversations) EditMessage(conversation, messageID string, m OutMessage) error {
	return c.poster.EditMessage(conversation, messageID, m)
}

// notifyMarker is the optional half of NotifyConversations that draws the
// mark a conversation notify carried; gatewayConversations implements it.
type notifyMarker interface {
	MarkConversation(conversation, update string, mark MarkState)
}

// MarkConversation draws a conversation notify's mark under the
// conversation's session lock, as the relay draws a task's (mark.go,
// applyNotifyMark), and writes the record when the drawn state changed.
func (c gatewayConversations) MarkConversation(conversation, update string, mark MarkState) {
	g := c.g
	l := g.lockSession(conversation)
	l.Lock()
	defer l.Unlock()
	ctx, cancel := context.WithTimeout(g.runCtx, turnTimeout)
	defer cancel()
	rec, err := g.reg.Get(ctx, conversation)
	if err != nil {
		g.log.Warn("notify: mark not drawn; session record unreadable", "conversation", conversation, "err", err)
		return
	}
	if rec == nil {
		g.log.Warn("notify: mark not drawn; no session record", "conversation", conversation)
		return
	}
	if !g.applyNotifyMark(rec, update, mark) {
		return
	}
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		g.log.Error("notify: session record write failed after a mark", "conversation", conversation, "err", err)
	}
}

// PostFeedbackTarget is the id a home post the agent made on its own is
// rated under (notifyPostFeedback).
func (c gatewayConversations) PostFeedbackTarget(kind, key string) string {
	return c.g.postFeedbackTarget(kind, key)
}

// Conversations is what Notifier.SetConversations takes: the gateway's
// session records, and poster (the backend adapter, not the composite) to post
// with.
func (g *Gateway) Conversations(poster Adapter) NotifyConversations {
	return gatewayConversations{g: g, poster: poster}
}
