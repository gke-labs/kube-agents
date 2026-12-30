package gateway

import (
	"cmp"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"go.opentelemetry.io/otel/trace"
)

// sessionProfile is the AgentProfile a /session conversation runs as - the
// conversation front door of spec-subagent-profiles.md (k8s-operator/examples/agentprofile-chat.yaml).
const sessionProfile = "chat"

// sessionKindDM is the SessionRecord.Kind of a direct message, the one Slack
// surface that carries every message without a mention.
const sessionKindDM = "dm"

// sessionKindGroup is the other kind: a channel, a space, a group chat.
const sessionKindGroup = "group"

// logKeyOtherTask is the log key of the id of a task that is not the task
// of the line; the message of the line says which id it is. A line takes
// it through otherTaskAttr.
const logKeyOtherTask = "otherTask"

// topLevelNothingRunningNotice answers a "stop" or a status question typed
// in a message the adapter marked TopLevel: one that roots a conversation of
// its own (a top-level Slack or Google Chat DM), so nothing is running in it
// and the task the user means is in another thread. The notice says where to
// send it. A thread with nothing running gets one of the in-thread replies
// below (nothingRunningNotice or nothingRunningCardNotice): the user is
// already in the right place.
const topLevelNothingRunningNotice = "🤷 nothing is running here — each question runs in its own thread, so reply in that question's thread"

// feedbackCommandNotice answers a bare "/feedback", the gateway's second slash
// command (docs/designs/chat-feedback-command.md; a typed "/sethome" on Slack
// is the Slack adapter's own, answered before the turn reaches here): where a report about
// kube-agents itself goes, what one needs, and how to have the agent write
// one up. Deterministic and model-free, like every gateway affordance; the
// two links are chattext's, shared with the personas. "/feedback <text>" is
// not answered here: it is the agent's turn, passed through as typed.
var feedbackCommandNotice = fmt.Sprintf(`📝 To report a problem with kube-agents itself:
• Open an issue: %s
• Or use the feedback form, which needs no account: %s
A report needs a one-line summary, the kind (Bug, Feature request, Question or Other) and what happened. A submission becomes a public issue, so keep cluster names, project ids and anything read from a Secret out of it.
To have it written up and filed for you, send `+"`/feedback <what happened>`"+` — I'll show you the exact text and ask before anything is filed.
For a usage summary of this install you can paste into a report, send `+"`/feedback summary`"+`.`,
	chattext.FeedbackTrackerURL, chattext.FeedbackFormURL)

// promptFresh answers "/new" on the session route by asking first, as the
// platform front door does: one prompt with a yes and a no, whose asker
// alone can answer it (answerFresh), kept on the record until it is
// answered or lapses. A session task running is refused at once, and a
// second "/new" while a prompt is open points at that one.
func (g *Gateway) promptFresh(rec *SessionRecord, asker TaskRequester) {
	if rec.ActiveTask != nil && !rec.ActiveTask.Detached {
		g.post(rec.Key, noticeFreshWhileRunning)
		return
	}
	if p := rec.FreshPrompt; p != nil {
		if time.Since(p.At) < freshPromptTTL {
			g.post(rec.Key, noticeFreshAlreadyAsked)
			return
		}
		g.editLine(rec.Key, p.MessageID, noticeFreshExpired, "")
	}
	m := freshPromptMessage()
	id, err := g.adapter.PostMessage(rec.Key, m)
	if err != nil {
		// A backend that draws no buttons, or refused these, gets the
		// prompt as its text, which names the two typed answers.
		id, err = g.adapter.Post(rec.Key, m.Text)
	}
	if err != nil {
		g.log.Error("fresh conversation: prompt post failed", "conversation", rec.Key, "err", err)
		return
	}
	rec.FreshPrompt = &FreshPrompt{Requester: asker, At: time.Now().UTC(), MessageID: id}
}

// freshPromptMessage is the "/new" prompt: one line naming the two answers,
// and the same two as buttons the gateway owns (chatmsg.Choice.Gateway on
// each, #8959). A press reaches the gateway as the presser's yes or no, and
// no chat adapter settles the message: the gateway's own checks decide
// (answerFresh), and the gateway edits the prompt to the outcome, which
// also takes the buttons off. A typed yes or no answers it the same way.
func freshPromptMessage() OutMessage {
	return OutMessage{Text: noticeFreshPrompt, Chat: &chatmsg.Message{
		Schema:   chatmsg.Schema,
		Headline: noticeFreshPromptButtons,
		Choices: []chatmsg.Choice{
			{Text: freshYesLabel, Reply: freshYes, Gateway: true},
			{Text: freshNoLabel, Reply: freshNo, Gateway: true},
		},
	}}
}

// freshYes and freshNo answer a "/new" prompt, typed or sent by its buttons;
// freshYesLabel and freshNoLabel are those buttons.
const (
	freshYes      = "yes"
	freshNo       = "no"
	freshYesLabel = "Start fresh"
	freshNoLabel  = "Keep this conversation"
)

// freshAnswer reads a message as an answer to a "/new" prompt: 1 for yes,
// -1 for no, 0 for anything else.
func freshAnswer(text string) int {
	switch chattext.Normalize(text) {
	case freshYes:
		return 1
	case freshNo:
		return -1
	}
	return 0
}

// answerFresh takes an answer to the open "/new" prompt. A lapsed prompt
// says so and does nothing; an answer from anyone but the asker is refused
// and leaves the prompt open; the asker's no keeps the conversation, and
// their yes starts fresh (startFresh). The prompt is edited to the outcome.
// It reports whether the record is gone.
func (g *Gateway) answerFresh(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend string, author TaskRequester, yes bool) bool {
	p := rec.FreshPrompt
	if time.Since(p.At) >= freshPromptTTL {
		rec.FreshPrompt = nil
		g.editLine(rec.Key, p.MessageID, noticeFreshExpired, "")
		return false
	}
	if author != p.Requester {
		g.refuseFreshAnswer(rec.Key, msg, backend)
		return false
	}
	rec.FreshPrompt = nil
	if !yes {
		g.editLine(rec.Key, p.MessageID, noticeFreshKept, "")
		return false
	}
	return g.startFresh(ctx, rec, p.MessageID)
}

// refuseFreshAnswer tells someone other than the asker that the "/new"
// prompt isn't theirs to answer, leaving the prompt as it is. A press on
// Google Chat, whose click names its presser, is told to the presser alone
// (tellsRefusedPresser, PrivatePoster), as a refused Stop press is; anything
// else, a typed answer or a press on a backend with no private post, is told
// in the thread.
func (g *Gateway) refuseFreshAnswer(conversation string, msg InboundMessage, backend string) {
	if msg.Click && tellsRefusedPresser(msg, backend) {
		if poster, ok := g.adapter.(PrivatePoster); ok {
			err := poster.PostPrivate(conversation, msg.Viewer, noticeFreshNotYours)
			if err == nil {
				return
			}
			g.log.Warn("fresh conversation: the refused presser's notice was not posted privately; posting it in the thread", "conversation", conversation, "err", err)
		}
	}
	g.post(conversation, noticeFreshNotYours)
}

// setAsideFresh closes an open "/new" prompt when a message starts a task
// instead: the prompt's line says so, and nothing else changes.
func (g *Gateway) setAsideFresh(rec *SessionRecord) {
	g.closeFresh(rec, noticeFreshSetAside)
}

// closeFresh closes an open "/new" prompt with notice: the line is edited to
// it, which takes the buttons off, and the record forgets the prompt.
func (g *Gateway) closeFresh(rec *SessionRecord, notice string) {
	p := rec.FreshPrompt
	if p == nil {
		return
	}
	rec.FreshPrompt = nil
	g.editLine(rec.Key, p.MessageID, notice, "")
}

// expireFreshPrompt closes a "/new" prompt nobody answered in time (the
// reaper's pass): the prompt is edited to say so and nothing else changes.
func (g *Gateway) expireFreshPrompt(ctx context.Context, key string) {
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()
	rec, err := g.reg.Get(ctx, key)
	if err != nil || rec == nil || rec.FreshPrompt == nil || time.Since(rec.FreshPrompt.At) < freshPromptTTL {
		return
	}
	id := rec.FreshPrompt.MessageID
	rec.FreshPrompt = nil
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Warn("fresh conversation: expired prompt not cleared", "conversation", key, "err", err)
		return
	}
	g.editLine(key, id, noticeFreshExpired, "")
}

// startFresh ends the conversation's session once the "/new" prompt's asker
// says yes: with no session task running, it retires the pod (as /session
// off does) and the record (as the reaper does for an expired one), so the
// next message mints a fresh record, with a new context and no history for
// the next pod's primer. The prompt at promptID is edited to the outcome. It
// reports whether the record is gone; a task started meanwhile is refused
// and nothing changes.
func (g *Gateway) startFresh(ctx context.Context, rec *SessionRecord, promptID string) bool {
	say := func(text string) {
		if promptID == "" || !g.editLine(rec.Key, promptID, text, "") {
			g.post(rec.Key, text)
		}
	}
	if rec.ActiveTask != nil && !rec.ActiveTask.Detached {
		say(noticeFreshWhileRunning)
		return false
	}
	if !g.retireIncarnation(ctx, rec, "new", "") {
		say(noticeFreshFailed)
		return false
	}
	if err := g.reg.DeleteSession(ctx, rec.Key); err != nil {
		g.log.Error("fresh conversation: session record delete failed", "conversation", rec.Key, "err", err)
		say(noticeFreshFailed)
		return false
	}
	if err := g.reg.DropDoorTasks(ctx, rec); err != nil {
		g.log.Warn("fresh conversation: door task index cleanup failed", "conversation", rec.Key, "err", err)
	}
	// A fresh conversation withdraws any change still waiting for a confirm.
	g.voidProposals(ctx, rec.Key, nil)
	// A detached task's routing goes with the record, as the reaper drops it:
	// its stragglers would find no record to land on.
	if rec.ActiveTask != nil {
		_ = g.reg.DropTask(ctx, rec.ActiveTask.TaskID)
		g.mu.Lock()
		delete(g.relays, rec.ActiveTask.TaskID)
		delete(g.taskSessions, rec.ActiveTask.TaskID)
		g.mu.Unlock()
	}
	g.keepOptIn(ctx, rec)
	g.log.Info("fresh conversation", "conversation", rec.Key)
	say(noticeFreshConversation)
	return true
}

// keepOptIn re-creates what startFresh's delete took with the record and the
// next message's mint would not put back: a "/session" opt-in where the default
// route is not the session route, and a console conversation's owner (#9208),
// whatever the route. The fresh record carries those and a new context, and
// nothing else; without an owner kept, the next verified turn on the key, by
// anyone, would own it. A record a racing message minted first is left as it
// is.
func (g *Gateway) keepOptIn(ctx context.Context, old *SessionRecord) {
	keepRoute := old.SessionRouted && !(g.spawner != nil && g.cfg.DefaultAddressee == RouteSession)
	if !keepRoute && old.Owner == nil {
		return
	}
	rec := &SessionRecord{
		Key:          old.Key,
		ContextID:    "ctx-" + randHex(contextIDHexWidth),
		Addressee:    g.cfg.DefaultAddressee,
		Kind:         old.Kind,
		LastActivity: time.Now().UTC(),
		Owner:        old.Owner,
	}
	switch {
	case keepRoute:
		rec.Addressee, rec.SessionRouted, rec.Profile = old.Addressee, true, old.Profile
		if rec.Profile == "" {
			rec.Profile = sessionProfile
		}
	case g.spawner != nil && rec.Addressee == RouteSession:
		// What mintSession would give the next message.
		rec.SessionRouted, rec.Profile = true, sessionProfile
	}
	if err := g.reg.Create(ctx, rec); err != nil {
		g.log.Warn("fresh conversation: session route opt-in or owner not kept", "conversation", old.Key, "err", err)
	}
}

// noticeFreshConversation answers "/new" (alias "/reset") on the session
// route, once the conversation's session and its history are gone: the
// gateway's own command there, as it is the platform front door's on the
// platform route. noticeFreshWhileRunning refuses it while a session task
// runs, saying what works instead.
const (
	noticeFreshConversation = "🆕 fresh conversation — the next message here starts with no history"
	noticeFreshWhileRunning = "⚠️ a task is still running — `stop` it first, then `/new`"
	noticeFreshFailed       = "⚠️ couldn't start a fresh conversation; nothing changed — send `/new` again in a moment"
	// The prompt "/new" posts first, and what it is edited to.
	noticeFreshPrompt   = "🆕 start a fresh conversation? reply yes to start fresh with no history here, or no to keep this one"
	noticeFreshKept     = "↩️ kept this conversation; nothing changed"
	noticeFreshExpired  = "⌛ `/new` wasn't confirmed within 5 minutes; nothing changed"
	noticeFreshNotYours = "ℹ️ only the person who sent `/new` can answer this one — ask them to answer it"
	// The prompt's headline where its two answers are buttons; the text
	// fallback (noticeFreshPrompt) names the typed answers instead.
	noticeFreshPromptButtons = "🆕 start a fresh conversation here? it ends this conversation's session and its history"
	noticeFreshAlreadyAsked  = "ℹ️ the `/new` above is still waiting for an answer"
	noticeFreshSetAside      = "↩️ `/new` set aside: a new message started a task; nothing changed"
	noticeFreshRouteOff      = "↩️ `/new` set aside: the session route is off; nothing changed"
)

// freshPromptTTL is how long a "/new" prompt waits for its asker's answer
// (noticeFreshExpired names it).
const freshPromptTTL = 5 * time.Minute

// nothingRunningNotice answers a "stop" in a conversation with no active
// task. nothingRunningCardNotice is the same answer for a conversation that
// has run a task before: its turn may have filed a kanban card (the gateway
// cannot tell whether it did, so the reply says "if"; nor where the card's
// answer lands, which a console conversation never receives), which ends the
// turn within seconds but is not a task the gateway holds or can cancel. The
// card keeps working, so the reply must not read as "nothing is happening"
// (gke-labs#3263); stopping the card is the follow-up there. A
// conversation that never ran a task (a first message, or one refused at the
// session cap) has no card of its own to mention. Both start with the same
// text, so readers matching "nothing is running" still do.
const (
	nothingRunningNotice     = "🤷 nothing is running"
	nothingRunningCardNotice = "🤷 nothing is running in this conversation. If the agent filed a card for it, that card keeps working until it finishes; stopping a card from chat isn't supported yet."
)

// What retireIncarnation posts when the previous task cannot be closed on
// the bus, by what the caller was about to do: three callers start a task,
// one leaves the route, and the user needs to hear which did not happen.
const (
	retireRefusalNotStarted = "⚠️ not started: could not close the previous task on the bus; try again in a moment"
	retireRefusalStillOn    = "⚠️ could not close the previous task on the bus; the session route is still on and its pod still there — try `/session off` again in a moment"
)

// A term start waits for the session-state bucket rather than failing: on a
// fresh install the provision Job creates it, and can trail the gateway's
// start. termWaitRetry spaces the attempts, and termWaitLogEvery the log
// lines while the wait lasts.
const (
	termWaitRetry    = 2 * time.Second
	termWaitLogEvery = 30 * time.Second

	// jetstreamTemporarilyUnavailable is the JetStream API's error code for
	// "JetStream system temporarily unavailable", while its meta leader is
	// being elected.
	jetstreamTemporarilyUnavailable = jetstream.ErrorCode(10008)
)

// termWaitBusMax bounds a wait on the bus (not on the bucket): a fault local
// to this pod's path to NATS would otherwise keep the Lease here while a
// standby whose bus works stands idle. Past it the term start fails with
// errTermBusGaveUp, the lease is released, and the standby takes it; this
// replica campaigns again in the same process (Election.Run). A missing
// bucket is the same for every replica, so that wait has no bound. A var so
// tests can shorten it.
var termWaitBusMax = 60 * time.Second

// busWatchEvery is how often a run with a BusDownLimit looks at the
// connection. A var so tests can shorten it.
var busWatchEvery = time.Second

// errTermBusGaveUp is a term start that waited termWaitBusMax on the bus.
var errTermBusGaveUp = errors.New("the bus didn't answer")

// ErrTermBusLost is a term under way whose connection was down for
// termWaitBusMax (RunOptions.BusDownLimit). It is a lost leadership, not a
// term-start give-up: the campaign releases the lease, and the process exits
// as on a lost lease, so the restarted container stands by with fresh
// adapters and doors (a gateway's run closes them for good when it stops).
var ErrTermBusLost = fmt.Errorf("%w: its connection to the bus was down mid-term", ErrLeadershipLost)

// noticeBusUnreachable says a task's publish failed: on its rolling line, or
// posted when the backend keeps none (StatusShower) or the line is a session
// turn's there (sessionTurnKeepsLine).
const noticeBusUnreachable = "❌ could not reach the bus; try again"

// turnTimeout bounds one handler turn — an inbound message or a relay
// batch — so a stuck bus or backend call frees the conversation's queue
// slot instead of holding it forever. Where the clock starts relative to
// the wait for the conversation's session lock depends on who is waiting
// for the answer; handleInbound says which and why.
const turnTimeout = 60 * time.Second

// relayDurable is the event relay's durable consumer name; see
// Options.RelayDurable for the one caller that may not share it.
const relayDurable = "gateway-relay"

// neverStartedNotice is what the conversation sees when the heal releases a
// task that produced no first event inside FirstEventGrace: the task id,
// the grace, and what happens to the message that triggered it. It states
// the evidence (nothing on the stream in that long), not the inference.
// cancelSentNotice is the gateway's answer to a stop with a task running:
// posted for a typed stop, and edited onto the task's line for a Google
// Chat Stop press or a stop typed on Google Chat (chat_stop_press.go).
// cancelAlreadySentNotice answers a stop on a task whose cancel is already
// on the bus: a second stop while the terminal is pending, posted or on the
// line, and a named cancel of a task this conversation has already
// cancelled (cancelNamedTask). cancelNotSentNotice is the answer when the
// cancel did not reach the bus.
const (
	cancelSentNotice        = "🛑 cancel sent — the task ends when the executor confirms"
	cancelAlreadySentNotice = "🛑 cancel already sent — the task ends when the executor confirms"
	cancelNotSentNotice     = "⚠️ could not send the stop; the task is still running — try again"
)

const neverStartedNotice = "⚠️ task `%s` has produced nothing on its event stream in %s, so this conversation is released and this message is handled as a new turn"

// steerNoFirstEventAck is the steer acknowledgement for a task with nothing
// on its event stream yet: the steer is on the stream, but no executor has
// shown it holds the task (a session pod may still be starting, or nothing
// took it), so the line promises no reply. When the task has
// an age, steerNoFirstEventRelease follows it and says when the conversation
// is released instead (the grace the heal judges by).
const (
	steerNoFirstEventAck     = "✏️ steering sent — task `%s` has shown nothing on its event stream yet, so no reply is promised: it may still be starting, or nothing may have taken it"
	steerNoFirstEventRelease = "; if it is still silent %s after it was submitted, your next message here starts a new task"
)

// Hex-suffix widths for the ids the gateway mints. Context and correlation
// ids are wider than task and message ids: they outlive one task and join
// records across surfaces, so a collision costs more.
const (
	// droppedNoticesCap bounds the once-per-sender drop-notice memory; one
	// entry per unverified sender, evicted wholesale rather than leaked.
	// droppedNoticeKeySep joins the backend and the author in its key.
	droppedNoticesCap     = 4096
	droppedNoticeKeySep   = "/"
	taskIDHexWidth        = 8
	messageIDHexWidth     = 8
	contextIDHexWidth     = 12
	correlationIDHexWidth = 12
)

// JetStream storage capacity error codes and patterns.
const (
	// jsErrCodeStorageResourcesExceeded is nats-server's JSStorageResourcesExceededErr (10047),
	// returned when account or server storage resources are exhausted.
	jsErrCodeStorageResourcesExceeded jetstream.ErrorCode = 10047
	maxBytesErrPattern                                    = "max bytes"
	maximumBytesErrPattern                                = "maximum bytes"
)

// gatewayParty is the gateway's own identity in from. Never the source of
// authority: what makes a supervisor terminal the supervisor's is the subject
// it is published on (`…supervisor`, which only the gateway's grant reaches),
// and from is checked for agreement with that subject by every consumer -
// a terminal on `…supervisor` whose from is not this party (or the profile
// dispatcher, SupervisorAgreement) is a protocol error, and so is one on an
// executor's `…events` wearing it. That is how
// replay distinguishes "the worker said failed" from "the supervisor declared
// it dead" without trusting a field the publisher writes.
var gatewayParty = lib.Party{Session: "gateway", AgentType: "a2a-gateway"}

// SupervisorAgreement is the envelope-subject agreement policy for the
// gateway's own consumers, and the one main hands the bus client so that
// tasks/get replay and the relay agree about who the supervisor is. The
// gateway is the supervisor for every session it spawned, so the
// `…supervisor` writer check is exact rather than the negative form. The
// profile dispatcher is named beside it: it writes the terminal of a profile
// task it refuses or fails on that task's `…supervisor`, a subject its grant
// reaches only for the profiles it dispatches.
//
// The strict flag is config, not code, on purpose. The `…events` writer-class
// check ships advisory because for one TASKS retention window after an
// install takes the supervisor split the stream still holds legitimate
// supervisor terminals on `…events`. Tightening it is then a Deployment env
// change (A2A_STRICT_EVENTS_WRITER=true) an operator can make - and revert -
// without an image, which is what makes "flip it 72h later" an instruction
// someone can actually carry out.
func SupervisorAgreement(cfg *Config) lib.AgreementPolicy {
	return lib.AgreementPolicy{
		Supervisor:         gatewayParty.Session,
		OtherSupervisors:   []string{lib.DispatcherSession},
		StrictEventsWriter: cfg != nil && cfg.StrictEventsWriter,
	}
}

// Gateway wires the adapter, the session manager, and the bus client.
type Gateway struct {
	// profiles is the AgentProfiles this gateway can address, kept from
	// their cards on DIRECTORY (startProfileDirectory).
	profiles *profileDirectory
	// beforeProfileFullCount and profileFullDone are test hooks around the
	// at-limit check (noticeProfileFull): called with the task id before
	// its count and when it returns. Nil in production.
	beforeProfileFullCount func(taskID string)
	profileFullDone        func(taskID string)
	// triggerLimits is the trigger ingress's per-trigger rate cap, made on
	// first use (triggerLimiter).
	triggerLimiterOnce sync.Once
	triggerLimits      *triggerRateLimiter
	// triggerEventLimits is the same for event sources' kinds (#6572).
	triggerEventLimiterOnce sync.Once
	triggerEventLimits      *triggerRateLimiter
	// triggerMint, when set, mints trigger run grants in place of the cap
	// bucket's minter (tests: a mint that fails).
	triggerMint func(ctx context.Context, taskID string, e capability.Entry) (capability.Ref, error)
	// homeReporters post a schedule trigger's report to the install's home
	// channel or the schedule's destination (reportRoute,
	// schedule_destinations.go), the chat.notify routes of this term
	// (SetHomeReporters); guarded by homeReportersMu.
	homeReportersMu sync.Mutex
	homeReporters   []homeReporter
	// scheduleDestinationsFile is the operator's table of schedule
	// destinations (schedule_destinations.go): ScheduleDestinationsFile
	// when empty, unless a test points it at its own.
	scheduleDestinationsFile string
	// scheduledRetry is how long a terminal whose scheduled report failed
	// to post waits before it is redelivered: scheduledPostRetryDelay, per
	// gateway so a test can shorten it on its own.
	scheduledRetry time.Duration
	// scheduleClock is a scheduled run's finish time, which names its
	// thread's day (schedule_threads.go): time.Now, unless a test steps it.
	scheduleClock func() time.Time
	// claimClock is what a day's thread claim is aged by against the time
	// the server stored it: time.Now, unless a test skews it.
	claimClock func() time.Time
	// scheduledKVHook, when a test sets it, runs before each scheduled
	// record or thread operation, with the context the store works in and
	// the bucket's name: a slow store, a read held until the store's time
	// ends, or a look at the time a store has.
	scheduledKVHook func(ctx context.Context, bucket string)
	// runSteps counts the run steps writes in flight (recordRunSteps),
	// which a stop waits for; each ends within runStepsBudget.
	// runStepsEvents, when a test sets it, reads a run's events in place
	// of TASKS (lib.Client.TasksGetEvents).
	runSteps       runStepsWrites
	runStepsEvents func(ctx context.Context, addressee, taskID string) (*lib.Task, []*lib.Envelope, error)
	// runStepsReadWarned holds each run steps bucket a failed read has
	// been logged at Warn for (runStepsReadLevel).
	runStepsReadWarned sync.Map
	// reportIncidents keeps each posted report against the thread it
	// landed in, for a reply there to be answered with it
	// (schedule_threads.go); nil keeps nothing.
	reportIncidents reportIncidentWriter
	// proposals is the registered kinds of a change a person confirms
	// first (confirm.go), proposalKV the proposals bucket when a test
	// sets it (else bound per call), and proposalClock what a proposal's
	// expiry is read against: time.Now, unless a test steps it.
	proposals     proposalKinds
	proposalKV    jetstream.KeyValue
	proposalClock func() time.Time
	// reportStore reads a builtin audit run's report from the report store
	// through the broker (report_store.go); nil reads nothing, and every
	// report is the run's result.
	reportStore reportStoreReader
	// reports keeps the notify route's posts into conversations for the
	// replies under them (reports.go).
	reports pushedReports
	// planted holds the reports the inject door's eval-only plant route
	// kept (inject_plant.go), apart from reports so a plant can never evict
	// a report the notify route kept for a real conversation; a turn naming
	// a planted root reads it here alone (relayedReport).
	planted pushedReports
	// resolvedScope reads the scope publisher's ConfigMap (SetResolvedScope);
	// nil when none is configured.
	resolvedScope resolvedScopeSource
	// noListingWarned is the resolvedAt of the last resolved scope
	// warnNoListing warned about, so it warns once per document.
	noListingMu     sync.Mutex
	noListingWarned string
	// projectQueryFn, managedReposFn, projectReposFn and repoShadowsFn stand
	// in for the curator round trip, the two repository lists and their
	// entries' shadows in tests (project_recall.go); nil uses the bus,
	// /etc/gitops/managed_repos and /etc/gitops/project_repos.
	projectQueryFn func(context.Context, memory.ProjectQueryRequest) (memory.MemoryQueryResponse, error)
	managedReposFn func() ([]string, error)
	projectReposFn func() ([]string, error)
	repoShadowsFn  func() ([]memory.RepoShadow, error)
	// projectRecallPausedUntil is when the project recall may run again
	// (UnixNano), after a round trip that timed out or found no curator.
	projectRecallPausedUntil atomic.Int64
	// userMemoryStore serves pre-turn conversational memory recall and the
	// "memory" sessionToolProvider (usermemory_recall.go, usermemory_tools.go);
	// nil when A2A_MEMORY_MODE is off or unconfigured. The duration fields are
	// test hooks; zero uses the package defaults.
	userMemoryStore          usermemory.Store
	userMemoryPausedUntil    atomic.Int64
	userMemoryRecallTimeout  time.Duration
	userMemoryRecallCooldown time.Duration
	// schedules is the AgentSchedule watch the schedule check reads
	// (SetScheduleSource, Config.ScheduleCheck); nil until armed, which
	// answers every schedule submission unavailable while the check is on.
	schedules scheduleSource
	// scheduleStore is the AgentSchedules the schedule tool's writer acts on
	// (schedule_writer.go); nil until SetScheduleSource, and then the tool
	// answers not available.
	scheduleStore scheduleStore
	// scheduleCommitLocks serialize one requester's confirmed creates, so
	// the per-person cap is counted and the schedule written as one step
	// (schedule_confirm.go). The elected gateway alone commits.
	scheduleCommitLocks sync.Map // requester key -> *sync.Mutex
	// scheduleKindGeneration counts schedule-kind registrations, under
	// proposals.mu, so a lease's end unregisters only its own.
	scheduleKindGeneration uint64
	// schedulePub is the session-signing seed's public half, derived once
	// per version of the seed file (sessionPubCache).
	schedulePub sessionPubCache
	// relayInFlight counts the relay batches rendering (relayBatch), which a
	// stop waits for.
	relayInFlight inFlight
	cfg           *Config
	client        *lib.Client
	reg           *Registry
	adapter       Adapter
	pm            *PrincipalMap
	ps            *Pseudonymizer
	// consoleIdentity checks the login token a console read ask carries
	// (#9208); nil refuses every ask.
	consoleIdentity *identitytoken.Verifier
	// consoleReplies takes an admitted console turn's reply subject
	// (SetConsoleReplySink); nil sends console output to .out alone.
	consoleReplies ConsoleReplySink
	log            *slog.Logger
	spawner        spawner // nil until SpawnSessions arms (W4)
	// usage reads what "/feedback summary" prints (feedback_summary.go);
	// nil where the gateway has no cluster credentials, and the command then
	// answers that the summary is unavailable.
	usage usageSource
	// metrics is the gateway's counters (metrics.go); never nil after New.
	metrics *Metrics
	// feedback is the answer-feedback recorder, set by Run once the
	// feedback bucket is found (startFeedback); nil leaves answers unmarked.
	feedback atomic.Pointer[feedbackDesk]
	// peopleKeyer derives the people bucket's keys (people.go), and people
	// is the people desk, set by Run once the people bucket is found
	// (startPeople); nil notes nobody.
	peopleKeyer *peopleKeyer
	people      atomic.Pointer[peopleDesk]
	// peoplePurgeRetry is how long purgePeople waits between two attempts,
	// and peoplePurgeList lists the bucket's keys for one attempt
	// (listPeopleKeys); tests replace both.
	peoplePurgeRetry time.Duration
	// feedbackRetry and peopleRetry space the looks for a feedback or people
	// bucket not found at start (retryFeedback, retryPeople):
	// feedbackRetryInterval and peopleRetryInterval, per gateway so a test
	// can shorten them on its own.
	feedbackRetry   time.Duration
	peopleRetry     time.Duration
	peoplePurgeList func(ctx context.Context, kv jetstream.KeyValue) ([]string, error)
	// consoleResults holds a console chain end's deliverable from
	// observeTaskDelivered to the observeTaskTerminal that follows it
	// (consoleFrame).
	consoleResults consoleResultStash
	// beforeBatchChild, when set, runs before each child of a batch is
	// minted, with the entry's index; true stops the mint there, as a
	// gateway that died partway through a batch would (tests only).
	beforeBatchChild func(i int) bool
	// childResultFails, when set, runs before each childResult publish;
	// true fails that publish, as a bus fault would (tests only).
	childResultFails func() bool

	// runCtx is Run's context; queue workers derive their timeouts from it.
	runCtx context.Context
	// turnBudget is the clock handleInbound mints for a turn: turnTimeout,
	// unless a test shortens it to hold a session lock past a whole turn
	// without waiting a real one. The door's own bounds (injectSubmitWait,
	// claimTurn) read the constant, which is what production runs.
	turnBudget time.Duration

	// inbox orders inbound messages per conversation (the backend delivers
	// events on unordered goroutines) and events orders relay work per
	// session, so no conversation can block another.
	inbox  *keyedQueue[InboundMessage]
	events *keyedQueue[relayItem]

	mu sync.Mutex
	// sessionLocks serializes work per conversation; tasks serialize per
	// session by construction (a message during a running task is a steer,
	// never a second task). Entries are refcounted and pruned when idle.
	sessionLocks map[string]*sessionLockEntry
	// capCheck lets one session cap check run at a time (refuseAtSessionCap,
	// #6033): the count, the eviction and the slot's reservation happen as
	// one, so a burst of conversations can't all pass on the same count. It
	// is a channel so a wait can give up with its turn's context. capHolds,
	// guarded by capMu, are the slots granted whose pod isn't created yet,
	// by conversation key.
	capOnce  sync.Once
	capCheck chan struct{}
	capMu    sync.Mutex
	capHolds map[string]capHold
	// warmMu guards warmClaiming and warmDeleting, the warm pods a turn is
	// claiming and the pool is deleting right now, so neither acts on a pod
	// the other has in hand (warm_pool.go). It is held only to read and mark
	// them, never across an API call.
	warmMu       sync.Mutex
	warmClaiming map[string]bool
	warmDeleting map[string]bool
	// warmKick queues one pass of the pool when a turn claims a warm pod
	// (kickWarmPool), so the replacement starts then rather than on the
	// next tick. It holds one, so a burst of claims is one pass.
	warmKickOnce sync.Once
	warmKick     chan struct{}
	// warmMint, when set, mints the warm pool's pod names in place of
	// mintSessionName: a test hook, so a name TASKS holds can be minted on
	// purpose.
	warmMint func(profile string) string
	// warmUsedErr, when set, fails warmPodUsed for the pods it returns an
	// error for: a test hook for a TASKS read that fails on one pod.
	warmUsedErr func(pod string) error
	// capQueue, guarded by capMu, is the line of turns waiting at the cap
	// (session_cap_queue.go), oldest first; capTicket numbers the head's tries.
	// capKick nudges the line's loop when a slot may have freed.
	// capAdmitted, guarded by capMu, holds an admitted waiter's follow-ups
	// by its try's id until that turn ends and replays them (capRetryDone).
	// capWaitOverride and capPollOverride, when positive, stand in for
	// sessionCapWaitMax and sessionCapQueuePoll (tests only).
	capQueue  []*capWaiter
	capTicket uint64
	// capStopped, guarded by capMu, is set once the stop has refused the
	// line (refuseParkedAtStop); no turn parks after it.
	capStopped  bool
	capAdmitted map[uint64][]InboundMessage
	// capEndedRetries, guarded by capMu, holds the tries in flight (by id)
	// of console waiters the line let go of and ended the turns of (a stop
	// in line, the gateway's stop), so the try's own return doesn't end the
	// same turn again (capLineEndsRetry). The try's turn removes its id.
	capEndedRetries map[uint64]bool
	capKick         chan struct{}
	capWaitOverride atomic.Int64
	capPollOverride atomic.Int64
	// consoleStepInterval, when positive, stands in for
	// consoleStepFrameInterval (tests only); set before Run.
	consoleStepInterval time.Duration
	// consoleStepNow and consoleStepAfter, when set, stand in for the
	// pacers' clock and window timer (tests only); set before Run.
	consoleStepNow   func() time.Time
	consoleStepAfter func(time.Duration, func()) stepTimer
	// consoleSteps, guarded by mu, paces each console turn's step frames,
	// by task id (console_step_frames.go).
	consoleSteps map[string]*consoleStepPacer
	// reapCursor tracks the scan position in session-state across reap passes,
	// so a scan that hits reapPassTimeout resumes from where it left off
	// rather than restarting from the beginning.
	reapCursor string
	// waitingPass caches the reap pass's waiting-children counts by profile
	// and tier (waitingChildren, #7015); reapOnce starts each pass with a
	// fresh one.
	waitingPass map[string]int
	// reapScanHook is an optional test hook invoked during reap passes on each visited record.
	// Returning false halts the reap scan early.
	reapScanHook func(rec *SessionRecord) bool
	// noticeStreamReadHook is an optional test hook invoked with the task ID
	// each time firstEventOverdue gets past its age and prune bounds and
	// reads the stream, so a test can show the notice's read was reached
	// rather than answered by a bound.
	noticeStreamReadHook func(taskID string)
	// terminalReplayHook is an optional test hook: a non-nil error from it
	// fails relayTerminal's replay of the task's stream, as a transport
	// error would.
	terminalReplayHook func(taskID string) error
	// fanOutReplayHook is an optional test hook, called with the task id each
	// time a fan-out path replays a task's stream in full (fanOutReplay),
	// so a test can tell those reads from the direct gets that open no
	// consumer, but for a profile's five-token supervisor subject on a reader
	// with a cutoff (lib.Client.LastEnvelopeOn) (#6646). Read under mu.
	fanOutReplayHook func(taskID string)
	// routeAuthorsHook is an optional test hook, called with the addressee,
	// the kind and the authors of each route a call site asks for
	// (profileRouteRunning), so a test can show which authors a call site
	// passed.
	routeAuthorsHook func(addressee, kind string, authors routeAuthors)
	// fanOutSpotChecks is, per fan-out parent, the running child the heal
	// replayed in full last (nextFanOutSpotCheck). Read under mu; in memory,
	// so a restart starts each fan-out's turn over, and dropped once the
	// parent has no running child.
	fanOutSpotChecks map[string]string
	// taskSessions caches taskId -> session key; the KV task index is the
	// durable copy a restart falls back to. Entries retire with the task.
	taskSessions map[string]string
	// relays holds per-task render state for the rolling progress line.
	relays map[string]*relayState
	// namesHolds counts the relay's holds of a five-token supervisor event
	// while the profile names are not loaded (relay.go).
	namesHolds namesHolds
	// cardStopTimers holds each in-flight card-stop control's timeout, by
	// task id, under mu (cardstop.go). Memory only: a restart loses them,
	// and the next turn on the conversation expires a control past its
	// bound instead (expireCardStop).
	cardStopTimers map[string]*time.Timer
	// consoleDeadlineTimers holds each console turn's client-deadline timer,
	// by its conversation and frame id (consoleDeadlineKey,
	// armConsoleDeadline, #10021). Guarded by mu.
	consoleDeadlineTimers map[string]*time.Timer
	// steerNoticesFrom is each addressee this gateway has heard a steer
	// notice from since it started, under mu: the relay's evidence that the
	// executor answers follow-ups at all (postSteerShortfall).
	steerNoticesFrom map[string]bool
	// steersRefusedBy is each addressee whose newest steer notice to this
	// gateway was a no-resume refusal - an executor that cannot continue a
	// session, the bridge's cli executor - under mu, and cleared by a
	// queued notice from it. routeTurn gives such an addressee the wide
	// status matcher (chattext.IsStatusQuery says why). The gateway cannot see the
	// executor, so the first follow-up to one is acknowledged and refused
	// before this is learned.
	steersRefusedBy map[string]bool

	// backend names the gateway's configured chat backend, which is what a
	// message that names none is attributed to (backendFor). Behind the mux
	// every chat message is stamped with its adapter's key, so empty means a
	// hand-built single-adapter gateway with no mux.
	backend string
	// injectAudience is injectPM's inject: section with the prefix removed
	// and only eval: values kept -- the shape BuildAuthority and hashRoster
	// resolve a roster's raw author ids through. Without it the requester's
	// roster entry hashes the raw author id while Requester.Principal
	// hashes the resolved principal, and "is the requester in the audience"
	// answers no on the one backend where the roster is exactly the
	// requester.
	injectAudience *PrincipalMap
	// injectPM is the side door's own principal map, loaded only when the
	// door is armed and never consulted for a message from a real backend.
	// Separate from pm on purpose: see Config.InjectPrincipalMapPath.
	injectPM *PrincipalMap
	// a2aPM and a2aAudience are the A2A door's, built the same way from its
	// own file (Config.A2ADoorPrincipalMapPath).
	a2aPM       *PrincipalMap
	a2aAudience *PrincipalMap
	// gchatAllowed and gchatAllowAll gate the gchat backend's identity
	// resolution (Config.GchatAllowedUsers, lowercased at build).
	gchatAllowed  map[string]bool
	gchatAllowAll bool
	// targetAllowed is Config.TargetAllowedUsers compiled for lookup: the
	// platform agent's own lists, checked when a session asks to delegate.
	targetAllowed targetAllowed
	// tierMembers is the tier each listed person's AgentProfile tasks run
	// at, by requester (tier_membership.go, #3659 Tier 2c).
	tierMembers map[TaskRequester]capability.Tier
	// slackAllowed and slackAllowAll gate the slack backend's identity
	// resolution ahead of the principal map (Config.SlackAllowedUsers,
	// case preserved: Slack member ids compare exactly).
	slackAllowed  map[string]bool
	slackAllowAll bool
	// teamsAllowed and teamsAllowAll gate the teams backend's identity the
	// way gchatAllowed does Chat's: the Entra object id is the principal,
	// compared lowercased, and the allowlist is the whole verification config.
	teamsAllowed  map[string]bool
	teamsAllowAll bool
	// a2aGoogleAllowed gates the A2A door's Google-verified callers
	// (Config.A2ADoorAllowedUsers, lowercased at build). Empty admits
	// nobody; there is no allow-all.
	a2aGoogleAllowed map[string]bool
	// a2aEntraAllowed gates the A2A door's Entra-verified callers
	// (Config.A2ADoorEntraAllowedUsers, lowercased at build), on the same
	// terms.
	a2aEntraAllowed map[string]bool
	// droppedNotices records which unverifiable senders have been told so —
	// the drop is visible once per sender, not once per message. Per
	// sender, NOT per conversation: a channel mention mints a fresh
	// conversation every time, so a conversation-scoped key would be no
	// bound at all. Bounded by droppedNoticesCap, so an unverified sender
	// cannot grow it without bound either.
	droppedNotices map[string]bool
	// relayDurable is the event relay's durable name (Options.RelayDurable).
	relayDurable string
	// relayPrecreated is Config.RelayPrecreated, for the default durable
	// only: a live test's own durable (Options.RelayDurable) isn't one the
	// provision Job made, so that relay still creates it.
	relayPrecreated bool
	// relayBound is set once the event relay has bound; Readiness answers
	// from it. relayHeldBack is set while a start after a crash holds the
	// bind back (RunOptions.RelayBindDelay), so Readiness names that wait
	// rather than the stream's.
	relayBound    atomic.Bool
	relayHeldBack atomic.Bool
	// termWaiting is set while BeginTerm waits out a term start that can
	// clear on its own, and termWaitBus says the wait is for the bus rather
	// than the session-state bucket, so Readiness names the right one.
	termWaitBus atomic.Bool
	// which the provision Job creates, so Readiness names that wait.
	termWaiting atomic.Bool
	// heartbeatEvery paces the session turn end heartbeat
	// (sessionTurnEndHeartbeatLoop); zero is
	// lib.SessionTurnEndHeartbeatInterval. Tests shorten it.
	heartbeatEvery time.Duration
	// reportPruneFirst is how long after the start the first report prune
	// pass runs (reportPruneLoop); zero is reportPruneFirstDelay, and below
	// zero there is no early pass, only the interval's. Tests set it.
	reportPruneFirst time.Duration
	// sessionTools are the gateway-executed session tool providers projected
	// into session turns and authorized on tools.session.ask.<pod>
	// (session_tools.go). Registered before RunWith.
	sessionTools []sessionToolProvider
}

// Options are the injectable pieces; tests provide fakes.
type Options struct {
	Client  *lib.Client
	Adapter Adapter
	Config  *Config
	Logger  *slog.Logger
	Backend string
	// Spawner overrides the k8s-backed pod spawner - test injection only.
	Spawner spawner
	// Metrics is where the gateway counts what it relays, shared with the
	// metrics listener and the chat adapter that counts its own pulls. Nil
	// means a private set nobody serves, which is what a test gets.
	Metrics *Metrics
	// RelayDurable overrides the event relay's durable consumer name (the
	// default relayDurable). Two gateways bound to one durable SPLIT the
	// event deliveries - and this relay acks what it cannot route - so an
	// in-process gateway pointed at an install with a running gateway pod
	// (the live tests) must bind its own durable or the two starve each
	// other probabilistically. The deployed binary never sets this.
	RelayDurable string
}

// New assembles a gateway.
func New(o Options) (*Gateway, error) {
	if o.Client == nil || o.Adapter == nil || o.Config == nil {
		return nil, fmt.Errorf("gateway needs a client, an adapter, and a config")
	}
	log := o.Logger
	if log == nil {
		log = slog.Default()
	}
	pm, err := LoadPrincipalMap(o.Config.PrincipalMapPath)
	if err != nil {
		return nil, err
	}
	backend := o.Backend
	if backend == "" {
		// Derived from the same config that selects the adapter, so a
		// caller that sets one and not the other cannot pair a gchat
		// relay with principal-map resolution.
		backend = o.Config.Backend()
	}
	if backend == "" && o.Config.InjectArmed() {
		// No real backend and the door armed: the door is the whole of the
		// ingress, so it is also the default attribution. Every message it
		// delivers stamps this anyway; what this decides is what an empty
		// Backend would mean, and "" in an authority block is worse than
		// the truth.
		backend = injectBackend
	} else if backend == "" && o.Config.A2ADoorArmed() {
		// The A2A door alone, likewise. With both doors and no real
		// backend the inject door wins the default, and every message
		// through either stamps its own.
		backend = a2aBackend
	} else if backend == "" && o.Config.ConsoleDoor {
		// The console door alone (A2A_CONSOLE_DOOR): every message through
		// it stamps console itself, and the default says the same.
		backend = consoleBackend
	}
	if backend == injectBackend {
		// Said out loud, and repeated on the door's read route
		// (ConversationState.InjectOnly): an eval install is meant to look
		// like this, but a `mode: next` install whose relay URL failed to
		// render looks exactly the same, and the difference between the
		// two must not be silence.
		if o.Config.A2ADoorArmed() {
			log.Warn("the gateway is running on the inject and A2A doors alone: no Discord token, Slack pair, Chat relay or Teams relay is armed, " +
				"so nothing but the two doors and the console can reach this install (the read route still reports inject-only)")
		} else {
			log.Warn("the gateway is running on the inject door alone: no Discord token, Slack pair, Chat relay or Teams relay is armed, " +
				"so nothing but the eval door can reach this install (inject-only)")
		}
	} else if backend == a2aBackend {
		log.Warn("the gateway is running on the A2A door alone: no Discord token, Slack pair, Chat relay or Teams relay is armed, " +
			"so nothing but the A2A door and the console can reach this install")
	}
	// gchat resolves identity from the Google-asserted email, not from the
	// map — an empty map is a lockout only on Discord, whose test table is
	// its whole identity join. On Slack the map is an optional override (the
	// allowlist admits, and an unmapped sender is attributed by member id),
	// so an empty one is noted, not warned. The console does not use one
	// either: its grant is the mechanism, since only the console's
	// credentials (console and console-mcp, the MCP server's) may publish on
	// the console subject. And a gateway whose only ingress
	// is the side door uses the door's map below instead of this one.
	// Naming the backend matters, because the other ingresses beside it
	// keep working. Each armed backend gets its own line, so both can fire.
	if o.Config.DiscordToken != "" && pm.Len() == 0 {
		log.Warn("principal map is empty; every discord message will be dropped at verification",
			"path", o.Config.PrincipalMapPath)
	}
	if o.Config.SlackBotToken != "" && pm.Len() == 0 {
		// Not a warning since the map became an override: every listed
		// sender is admitted and attributed by member id.
		log.Info("the Slack principal map is empty; listed senders are attributed by their Slack member id",
			"path", o.Config.PrincipalMapPath)
	}
	// The side door's map, which is a different file and not a section of
	// the one above: a colon is not a legal ConfigMap key, so the prefixed
	// entries cannot live in the directory-shaped map a chat backend mounts.
	var injectPM, injectAudience *PrincipalMap
	if o.Config.InjectArmed() {
		injectPM, err = LoadPrincipalMap(o.Config.InjectPrincipalMapPath)
		if err != nil {
			return nil, err
		}
		injectAudience = injectPM.Section(injectPrincipalPrefix, injectEvalPrincipalPrefix)
		if injectPM.Len() == 0 {
			log.Warn("the inject door's principal map is empty; every injected message will be dropped at verification",
				"path", o.Config.InjectPrincipalMapPath)
		}
	}
	var a2aPM, a2aAudience *PrincipalMap
	if o.Config.A2ADoorArmed() {
		a2aPM, err = LoadPrincipalMap(o.Config.A2ADoorPrincipalMapPath)
		if err != nil {
			return nil, err
		}
		a2aAudience = a2aPM.Section(a2aPrincipalPrefix, injectEvalPrincipalPrefix)
		// Counted on the section the door honours, not the raw file: a map
		// whose lines forgot the a2a: prefix or point outside eval: has
		// entries and admits nobody.
		if a2aAudience.Len() == 0 {
			log.Warn("the A2A door's principal map carries no a2a: entry mapped to an eval: identity; every static-token message through it will be dropped at verification (Google-verified callers are gated by the allowlist instead)",
				"path", o.Config.A2ADoorPrincipalMapPath, "entries", a2aPM.Len())
		}
	}
	gchatAllowed := map[string]bool{}
	for _, u := range o.Config.GchatAllowedUsers {
		if u = strings.TrimSpace(u); u != "" {
			gchatAllowed[strings.ToLower(u)] = true
		}
	}
	a2aGoogleAllowed := doorAllowlist(o.Config.A2ADoorAllowedUsers)
	if o.Config.A2ADoorGoogleClientID != "" && len(a2aGoogleAllowed) == 0 {
		log.Warn("the A2A door's Google sign-in is armed but A2A_DOOR_ALLOWED_USERS is empty; the door refuses every Google-verified caller")
	}
	a2aEntraAllowed := doorAllowlist(o.Config.A2ADoorEntraAllowedUsers)
	if o.Config.A2ADoorEntraTenantID != "" && len(a2aEntraAllowed) == 0 {
		log.Warn("the A2A door's Microsoft Entra sign-in is armed but " + envA2ADoorEntraAllowedUsers + " is empty; the door refuses every Entra-verified caller")
	}
	if o.Config.GchatRelayURL != "" && len(gchatAllowed) == 0 && !o.Config.GchatAllowAllUsers {
		log.Warn("gchat allowlist is empty and allow-all is off; every inbound message will be dropped at verification")
	}
	// Said once, by the variable's name and never its value: the list of
	// unattended-write schedules could not be read, so the shared recall
	// treats each schedule's run as one of them (unattendedWriteSchedule).
	if o.Config.UnattendedWriteSchedulesUnreadable {
		log.Warn(envUnattendedWriteSchedules + " is not a JSON array of valid schedule names; no run of a schedule gets the shared memory recall")
	}
	ps := NewPseudonymizer(o.Config.AttributionSalt)
	peopleKeys, err := newPeopleKeyer(o.Config.AttributionSalt)
	if err != nil {
		return nil, fmt.Errorf("people keyer: %w", err)
	}
	consoleIdentity := consoleIdentityOrNone(o.Config, log)
	targetAllowed := buildTargetAllowed(o.Config, ps)
	// Console members are keyed under the check's own issuer, the only one
	// a token is verified from; with no usable check there is none, and
	// buildTierMembers leaves them out.
	consoleIssuer := ""
	if consoleIdentity != nil {
		consoleIssuer = consoleIdentity.Issuer()
	}
	tierMembers := buildTierMembers(o.Config.TierMembership, ps, consoleIssuer)
	if consoleIssuer == "" {
		if n := countConsoleMembers(o.Config.TierMembership); n > 0 {
			log.Warn("console tier members left out: no console login check, so no console turn is verified as anyone", "entries", n)
		}
	}
	if len(tierMembers) > 0 {
		log.Info("tier membership loaded", "entries", len(tierMembers))
	}
	for target, byBackend := range targetAllowed {
		for b, set := range byBackend {
			log.Info("target allowlist loaded", "target", target, "backend", b, "entries", len(set))
		}
	}
	teamsAllowed := map[string]bool{}
	for _, u := range o.Config.TeamsAllowedUsers {
		if u = strings.TrimSpace(u); u != "" {
			teamsAllowed[strings.ToLower(u)] = true
		}
	}
	if o.Config.TeamsRelayURL != "" && len(teamsAllowed) == 0 && !o.Config.TeamsAllowAllUsers {
		log.Warn("teams allowlist is empty and allow-all is off; every inbound Teams message will be dropped at verification")
	}
	slackAllowed := map[string]bool{}
	for _, u := range o.Config.SlackAllowedUsers {
		if u = strings.TrimSpace(u); u != "" {
			slackAllowed[u] = true
		}
	}
	if o.Config.SlackBotToken != "" && len(slackAllowed) == 0 && !o.Config.SlackAllowAllUsers {
		log.Warn("slack allowlist is empty and allow-all is off; every inbound message will be dropped at verification")
	}
	if o.RelayDurable == "" {
		o.RelayDurable = relayDurable
	}
	// Tests and embedders build Config directly, bypassing FromEnv's
	// parse-and-validate; unset means the default there too.
	if o.Config.MaxSessions <= 0 {
		o.Config.MaxSessions = defaultMaxSessions
	}
	if o.Config.DelegationDepthMax <= 0 {
		o.Config.DelegationDepthMax = defaultDelegationDepthMax
	}
	if o.Config.DelegationWidthMax <= 0 {
		o.Config.DelegationWidthMax = defaultDelegationWidthMax
	}
	// FromEnv refuses a width past the writers' ceiling; a Config built
	// directly is held to it here, so no part offers a batch the readers of
	// the release before may refuse.
	if o.Config.DelegationWidthMax > lib.DelegateBatchMax {
		log.Warn("delegation width past the writers' ceiling; clamped", "set", o.Config.DelegationWidthMax, "using", lib.DelegateBatchMax)
		o.Config.DelegationWidthMax = lib.DelegateBatchMax
	}
	o.Config.DelegationRoundsMax = clampDelegationRounds(o.Config.DelegationRoundsMax, log)
	// A script run's rounds are held to the wire's ceiling; unset is the
	// ceiling (FromEnv's default).
	if o.Config.ScriptDelegationRoundsMax < 1 {
		o.Config.ScriptDelegationRoundsMax = defaultScriptDelegationRoundsMax
	}
	o.Config.ScriptDelegationRoundsMax = min(o.Config.ScriptDelegationRoundsMax, lib.DelegateRoundsCeiling)
	if o.Config.TaskDeadline <= 0 {
		o.Config.TaskDeadline = defaultTaskDeadline
	}
	if o.Config.AskTTL <= 0 {
		o.Config.AskTTL = defaultAskTTL
	}
	if o.Config.FirstEventGrace <= 0 {
		o.Config.FirstEventGrace = defaultFirstEventGrace
	}
	if o.Config.CardStopTimeout <= 0 {
		o.Config.CardStopTimeout = defaultCardStopTimeout
	}
	if o.Config.SessionTTL <= 0 {
		o.Config.SessionTTL = defaultSessionTTL
	}
	o.Config.defaultCapabilityCeiling()
	if err := o.Config.validateCapabilityCeiling(); err != nil {
		return nil, err
	}
	g := &Gateway{
		turnBudget:            turnTimeout,
		cfg:                   o.Config,
		client:                o.Client,
		reg:                   NewRegistry(o.Client),
		adapter:               o.Adapter,
		pm:                    pm,
		ps:                    ps,
		consoleIdentity:       consoleIdentity,
		peopleKeyer:           peopleKeys,
		peoplePurgeRetry:      peopleRetryInterval,
		feedbackRetry:         feedbackRetryInterval,
		scheduledRetry:        scheduledPostRetryDelay,
		scheduleClock:         time.Now,
		claimClock:            time.Now,
		peopleRetry:           peopleRetryInterval,
		peoplePurgeList:       listPeopleKeys,
		log:                   log,
		runCtx:                context.Background(),
		sessionLocks:          map[string]*sessionLockEntry{},
		capHolds:              map[string]capHold{},
		profiles:              newProfileDirectory(),
		taskSessions:          map[string]string{},
		relays:                map[string]*relayState{},
		cardStopTimers:        map[string]*time.Timer{},
		consoleDeadlineTimers: map[string]*time.Timer{},
		steerNoticesFrom:      map[string]bool{},
		steersRefusedBy:       map[string]bool{},
		backend:               backend,
		injectPM:              injectPM,
		injectAudience:        injectAudience,
		a2aPM:                 a2aPM,
		a2aAudience:           a2aAudience,
		gchatAllowed:          gchatAllowed,
		gchatAllowAll:         o.Config.GchatAllowAllUsers,
		targetAllowed:         targetAllowed,
		tierMembers:           tierMembers,
		slackAllowed:          slackAllowed,
		slackAllowAll:         o.Config.SlackAllowAllUsers,
		teamsAllowed:          teamsAllowed,
		teamsAllowAll:         o.Config.TeamsAllowAllUsers,
		a2aGoogleAllowed:      a2aGoogleAllowed,
		a2aEntraAllowed:       a2aEntraAllowed,
		droppedNotices:        map[string]bool{},
		relayDurable:          o.RelayDurable,
		relayPrecreated:       o.Config.RelayPrecreated && o.RelayDurable == relayDurable,
	}
	// The relay's reports are also stored in the session-state bucket, so a
	// reply under one outlives a restart (reports.go, reportstore.go).
	g.reports.log = log
	if o.Client != nil {
		g.reports.durable = gatewayReports{g: g}
	}
	g.inbox = newKeyedQueue(func(_ string, batch []InboundMessage) {
		for _, msg := range batch {
			g.handleInbound(msg)
		}
	})
	// The read route's probe, for an adapter whose caller is a program (the
	// inject door, and the side door composite in front of it). A chat
	// backend does not implement ProbeSink and is offered nothing.
	if sink, ok := o.Adapter.(ProbeSink); ok {
		sink.SetProbe(g.probeConversation)
	}
	// The door task index, for a door that must answer for a task it didn't
	// see start (a handover): see TaskLocator.
	if sink, ok := o.Adapter.(TaskLocatorSink); ok {
		sink.SetTaskLocator(g.reg.LocateDoorTask)
	}
	// The record's task list, for a door that rebuilds a conversation it
	// didn't hold (a handover): see ConversationTasks.
	if sink, ok := o.Adapter.(ConversationTasksSink); ok {
		sink.SetConversationTasks(g.conversationTasks)
	}
	// The session registry as a read, for an adapter that has to decide on
	// its own goroutine whether a conversation is one the gateway is in (the
	// Slack adapter's session-thread rule, and the side door composite in
	// front of it), with the idle TTL the read is bounded by so the adapter
	// can expire its own positive cache on the same bound. See
	// SessionLookup.
	if sink, ok := o.Adapter.(SessionLookupSink); ok {
		sink.SetSessionLookup(g.hasSession, o.Config.IdleTTL)
	}
	// The admission gate as a read, for an adapter that has to decide
	// before the hand-over whether a sender is one it may post to (the
	// Google Chat adapter's line on a quote it could not read). See
	// SenderAdmission.
	if sink, ok := o.Adapter.(SenderAdmissionSink); ok {
		sink.SetSenderAdmission(func(backend, author string) bool {
			return g.resolvePrincipal(backend, author) != ""
		})
	}
	// The Home tab: the allowlist an inbound message is admitted by, and the
	// agent pod's board read over the bus (slack_home.go, board.go).
	if sink, ok := o.Adapter.(HomeSink); ok {
		sink.SetHome(func(member string) (bool, bool) {
			return g.slackRosterPrincipal(member) != "", g.slackAllowAll && !g.slackAllowed[member]
		}, busBoardReader(o.Client))
	}
	// A posted scheduled report, kept against its thread by the bridge over
	// the incident route (report_incident.go).
	if o.Client != nil {
		g.reportIncidents = busIncidentWriter{client: o.Client}
	}
	// A builtin audit run's report, read through the broker's a2a-reports
	// role when the operator renders it (report_store.go).
	g.reportStore = newBrokerReportStore(o.Config.ReportStoreURL, o.Config.ReportStoreTokenFile)
	// The board-health card's Retry and Drop, over the same route
	// (slack_board.go); the adapter admits the presser by the Home tab's rule.
	if sink, ok := o.Adapter.(BoardActSink); ok {
		sink.SetBoardActor(busBoardActor(o.Client))
	}
	// On a backend with no Home tab (Google Chat, Microsoft Teams), a tap is
	// admitted by the rule an inbound message is (gchat_board.go,
	// teams_board.go).
	if sink, ok := o.Adapter.(BoardAdmitSink); ok {
		sink.SetBoardAdmits(func(backend, author string) bool { return g.resolvePrincipal(backend, author) != "" })
	}
	g.events = newKeyedQueue(g.relayBatch)
	if o.Spawner != nil {
		g.spawner = o.Spawner
	} else if o.Config.SpawnSessions {
		s, err := newPodSpawner(o.Config, log)
		if err != nil {
			return nil, fmt.Errorf("session-pod spawning is enabled but the k8s client failed: %w", err)
		}
		g.spawner = s
	}
	// Tests set g.usage directly; there is no option for it.
	if src, err := newK8sUsageSource(o.Config); err == nil {
		g.usage = src
	} else {
		log.Info("feedback summary: no in-cluster reader; /feedback summary will answer unavailable", "reason", err)
	}
	if o.Config.DefaultAddressee == RouteSession && g.spawner == nil {
		return nil, fmt.Errorf("A2A_DEFAULT_ADDRESSEE=%s requires A2A_SPAWN_SESSIONS=true: without a spawner the sentinel would publish tasks to a literal %q addressee no executor owns", RouteSession, RouteSession)
	}
	if o.Config.SessionClusterView && o.Config.CredentialProxyURL == "" {
		return nil, fmt.Errorf("A2A_SESSION_CLUSTER_VIEW=true requires A2A_CREDENTIAL_PROXY_URL: a session pod with the view and no broker address would have wrappers that dial nothing")
	}
	g.userMemoryStore = newUserMemoryStore(o.Config, o.Client)
	if o.Config.MemoryMode == MemoryModeHindsight && g.userMemoryStore == nil {
		log.Warn("conversational memory mode hindsight has no HINDSIGHT_API_URL configured; conversational memory is off")
	}
	if g.userMemoryStore != nil {
		g.registerSessionToolProvider(newUserMemoryToolProvider(g))
	}
	g.metrics = o.Metrics
	if g.metrics == nil {
		g.metrics = NewMetrics()
	}
	// The same test capMinter makes: a configured seed signs every mint.
	g.metrics.setCapEntriesSigned(o.Config.CapSigningSeedFile != "")
	return g, nil
}

// Metrics is the gateway's counters, for the metrics listener to serve.
func (g *Gateway) Metrics() *Metrics { return g.metrics }

// Readiness reports whether Run has bound the event relay, and why not. The
// adapters and doors start only after the bind, so until then the gateway
// takes no turns (its chat.notify routes are already up). The metrics
// listener answers ReadyzPath from it. The bind latches, and a later loss of
// TASKS is the rebuild path's to recover, as before; but a bound relay whose
// NATS connection is down delivers nothing, so readiness also needs the
// connection. Off the bus for longer than termWaitBusMax, an elected gateway
// gives its term up (RunOptions.BusDownLimit).
func (g *Gateway) Readiness() (bool, string) {
	if g.termWaiting.Load() {
		if g.termWaitBus.Load() {
			return false, "waiting for the bus: the gateway's term can't start while JetStream isn't answering"
		}
		return false, fmt.Sprintf("waiting for bucket %s: the gateway's term can't start until the provision Job creates it", lib.SessionStateBucket)
	}
	if g.relayBound.Load() {
		if g.client != nil && !g.client.Connected() {
			return false, fmt.Sprintf("waiting for the bus: the NATS connection is down, so the bound event relay durable %s can't deliver", g.relayDurable)
		}
		return true, "ready"
	}
	if g.relayHeldBack.Load() {
		return false, fmt.Sprintf("the event relay durable %s is held back after a crash start, so the previous process's held events render first", g.relayDurable)
	}
	if g.client != nil && !g.client.Connected() {
		// The relay's wait cannot tell whether the stream exists while the
		// bus is unreachable, so this, not the stream, is the reason.
		return false, fmt.Sprintf("waiting for the bus: the NATS connection is down, so the event relay durable %s cannot bind", g.relayDurable)
	}
	return false, fmt.Sprintf("waiting for stream %s: the event relay durable %s has not bound yet", lib.TasksStream, g.relayDurable)
}

// relaySubscribeConfig is the event relay's durable subscription.
func (g *Gateway) relaySubscribeConfig() lib.SubscribeConfig {
	// Both task-event subjects, one durable: the executors' events and the
	// terminals this gateway synthesizes as supervisor, which it relays to
	// the requester and retires the task on exactly like an executor's own.
	// On a deployed install the provision Job creates this durable with
	// both filters, and the gateway binds it with Precreated and never
	// creates it (#4173). A live test's own durable, and a gateway run
	// without the operator, still creates it: two filter subjects put the
	// filter in the request body, and rebinding a single-filter durable to
	// the pair is an update the server accepts (lib's rebind test).
	agreement := SupervisorAgreement(g.cfg)
	// WaitForStream: the provision Job creates TASKS, and on a three-server
	// bus that can trail the gateway's start by more than lib's bind window.
	// Exiting then only restarted the pod into the same wait (two restarts at
	// install in CI). The gateway waits instead, reporting not ready
	// (Readiness), and lib logs the wait and warns while it lasts.
	return lib.SubscribeConfig{
		Stream:        lib.TasksStream,
		Subjects:      []string{"a2a.tasks.*.*." + lib.TaskClassEvents, "a2a.tasks.*.*." + lib.TaskClassSupervisor},
		Durable:       g.relayDurable,
		Session:       gatewayParty.Session,
		Agreement:     &agreement,
		MaxAckPending: relayMaxAckPending,
		WaitForStream: true,
		Precreated:    g.relayPrecreated,
		// The operator moves the relay durable to read the profile
		// supervisor form too (#5301); either set binds meanwhile.
		AcceptFilterSets: [][]string{{"a2a.tasks.*.*." + lib.TaskClassEvents, "a2a.tasks.*.*." + lib.TaskClassSupervisor,
			"a2a.tasks." + lib.TaskProfileSupervisorToken + ".*.*." + lib.TaskClassSupervisor}},
	}
}

// Run subscribes the event relay, starts the reap and sweep loops, and runs
// the adapter until ctx is done.
func (g *Gateway) Run(ctx context.Context) error {
	return g.RunWith(ctx, RunOptions{})
}

// RunOptions are what an elected gateway changes about Run (election.go).
// The zero value is Run.
type RunOptions struct {
	// RelayBindDelay holds the relay's bind back this long while ingress
	// and the loops start at once. After a start that follows a crash, the
	// dead process's held events come back only when their AckWait runs
	// out, and they have to render before newer ones.
	RelayBindDelay time.Duration
	// StopDrain is read once the stop begins and bounds the wait for the
	// relay batches still rendering; nil means relayStopDrainTimeout. A
	// lost lease has less time than SIGTERM.
	StopDrain func() time.Duration
	// BusDownLimit, when positive, ends the run with ErrTermBusLost once
	// the NATS connection has been down that long without a break, so an
	// elected gateway whose own path to the bus failed mid-term gives the
	// lease to a replica whose bus may answer, as a term start already does
	// (BeginTerm). A reconnect starts the count again. The election sets it
	// to termWaitBusMax; zero, the default, never gives up.
	BusDownLimit time.Duration
}

// watchBus ends the run with ErrTermBusLost, through cancel, once the
// connection has been down for limit without a break. It returns when ctx
// ends or it has given up, and reports the error it ended the run with.
func (g *Gateway) watchBus(ctx context.Context, limit time.Duration, cancel context.CancelCauseFunc) error {
	t := time.NewTicker(busWatchEvery)
	defer t.Stop()
	var tracker busDownTracker
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-t.C:
		}
		if down, giveUp := tracker.observe(g.client.Connected(), time.Now(), limit); giveUp {
			// Once per give-up, at Info: during a full outage the lease
			// cycles between replicas, and each cycle logs this once.
			g.log.Info("gateway term: the bus has been down mid-term; giving the lease up so a replica whose bus answers can lead", "down", down.Round(time.Second).String(), "giveUpAfter", limit.String())
			err := fmt.Errorf("%w for %s, so the lease goes to a replica whose bus may", ErrTermBusLost, down.Round(time.Second))
			cancel(err)
			return err
		}
	}
}

// busDownTracker is watchBus's count of how long the connection has been
// down without a break, separate from the ticker and the client so the
// count itself can be tested on a clock the test steps.
type busDownTracker struct {
	downSince time.Time
}

// observe takes one look at the connection at now. A connected look starts
// the count again; the first disconnected look starts it. It reports how
// long the connection has been down and whether that reaches limit.
func (b *busDownTracker) observe(connected bool, now time.Time, limit time.Duration) (time.Duration, bool) {
	if connected {
		b.downSince = time.Time{}
		return 0, false
	}
	if b.downSince.IsZero() {
		b.downSince = now
		return 0, false
	}
	down := now.Sub(b.downSince)
	return down, down >= limit
}

// RunWith is Run with the elected gateway's options.
func (g *Gateway) RunWith(ctx context.Context, o RunOptions) error {
	// A relay bind that fails after the delay ends the run, as one that
	// fails before ingress starts does.
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	g.runCtx = ctx
	// busErr is the bus watchdog's give-up, read once watched is closed.
	var busErr error
	watched := make(chan struct{})
	if o.BusDownLimit > 0 && g.client != nil {
		go func() {
			defer close(watched)
			busErr = g.watchBus(ctx, o.BusDownLimit, cancel)
		}()
	} else {
		close(watched)
	}
	// Its first try before the relay starts, so on an install with the
	// bucket every answer the relay posts is marked alike. Their retries
	// start once the relay binds (afterBind): the provision Job creates both
	// buckets with TASKS, and a relay that waited for TASKS longer than the
	// retries last would otherwise come up with both given up on for good.
	feedbackSettled := g.startFeedback(ctx)
	peopleSettled := g.startPeople(ctx)
	afterBind := func() {
		if !feedbackSettled {
			g.retryFeedback(ctx)
		}
		if !peopleSettled {
			g.retryPeople(ctx)
		}
	}

	var sub lib.Subscription
	// bindErr is a held-back bind's failure, which ends the run.
	var bindErr error
	bound := make(chan struct{})
	if o.RelayBindDelay <= 0 {
		var err error
		if sub, err = g.bindRelay(ctx); err != nil {
			// A bind still waiting when the watchdog gave up fails on the
			// cancel; the give-up is the reason.
			cancel(nil)
			<-watched
			if busErr != nil {
				return busErr
			}
			return err
		}
		afterBind()
		close(bound)
	} else {
		g.log.Info("relay bind held back: this start follows a crash, so the dead process's held events render first", "delay", o.RelayBindDelay.String())
		g.relayHeldBack.Store(true)
		go func() {
			defer close(bound)
			select {
			case <-ctx.Done():
				return
			case <-time.After(o.RelayBindDelay):
			}
			g.relayHeldBack.Store(false)
			s, err := g.bindRelay(ctx)
			if err != nil {
				bindErr = err
				cancel(err)
				return
			}
			sub = s
			afterBind()
		}()
	}
	// The batches already rendering finish first, then the subscription's
	// stop gives every event not yet rendered back to the stream.
	// Only then do the adapters close their connections: ingress stopped
	// when ctx ended, but a batch rendering past its stop check posts
	// through them.
	defer func() {
		<-bound
		drain := relayStopDrainTimeout
		if o.StopDrain != nil {
			drain = o.StopDrain()
		}
		// A run that gave up on the bus can't ack what it renders anyway,
		// and the lease is waiting: the lost-lease bound.
		if errors.Is(context.Cause(ctx), ErrTermBusLost) {
			drain = min(drain, lostLeaseRelayDrain)
		}
		// The turns waiting at the session cap are memory; each is told it
		// was not started while the adapter can still post.
		g.refuseParkedAtStop()
		g.relayInFlight.drain(drain)
		// No batch renders past the drain, so no pacer starts after it.
		g.drainConsoleSteps()
		if sub != nil {
			sub.Stop()
		}
		// The run steps writes the rendered terminals started, each on its
		// own budget: waited for as long as the batches were, except on a
		// lost lease (stopRunSteps), and after the give-back above, which
		// they must not hold up.
		g.stopRunSteps(context.Cause(ctx), drain)
		closeAdapter(g.adapter)
	}()

	g.startProfileDirectory(ctx)
	g.startTriggerIngress(ctx)
	// Session pods' asks for the credential their turn's submission could
	// not carry (#7878), answered by the elected gateway alone.
	g.startSessionCredentialAsks(ctx)
	g.startScheduleAsks(ctx)
	// Session pods' asks for gateway-executed session tools (session_tools.go);
	// inert when no provider is registered.
	g.startSessionToolAsks(ctx)
	// The web console's read asks (#9208), behind A2A_CONSOLE_READ.
	if g.cfg.ConsoleRead {
		g.startConsoleReads(ctx)
	}
	go g.reapLoop(ctx)
	if g.reports.durable != nil {
		go g.reportPruneLoop(ctx)
	}
	go g.sweepDoorTasks(ctx)
	if g.spawner != nil {
		go g.sweepLoop(ctx)
		go g.capQueueLoop(ctx)
	}
	if g.warmPoolOn() {
		go g.warmPoolLoop(ctx)
	}
	// The heartbeat stops with the run, before RunWith returns, so a
	// replica that lost its lease has published its last one by then.
	heartbeatStopped := make(chan struct{})
	if g.heartbeatsSessionTurnEnds() {
		go func() {
			defer close(heartbeatStopped)
			g.sessionTurnEndHeartbeatLoop(ctx)
		}()
	} else {
		close(heartbeatStopped)
	}

	// The adapter's delivery goroutines only enqueue (or refuse a console
	// turn whose queue is full); per-conversation order is the queue's job,
	// not the backend's.
	err := g.adapter.Run(ctx, g.enqueueInbound)
	// Ingress has stopped, so a bind still held back won't happen; once the
	// bind goroutine is done, bindErr is safe to read, and busErr once the
	// watchdog is.
	cancel(nil)
	<-bound
	<-watched
	<-heartbeatStopped
	// The adapter's own failure wins over a give-up that raced it.
	if busErr != nil && (err == nil || errors.Is(err, context.Canceled)) {
		return busErr
	}
	if bindErr != nil {
		return bindErr
	}
	return err
}

// bindRelay subscribes the event relay. Attributed: the subject each envelope
// arrived on rides with it, because it is the only thing that tells a
// supervisor terminal from an executor's, and the relay owes the adapter that
// distinction (TerminalSource) the same way the heal and the read route give
// it. Deferred-ack: each event is acked once it has been rendered, not when it
// is queued, and stopping gives every unrendered one back to the stream, so a
// gateway that stops with events queued loses none of them.
func (g *Gateway) bindRelay(ctx context.Context) (lib.Subscription, error) {
	sub, err := g.client.SubscribeDurableDeferred(ctx, g.relaySubscribeConfig(), func(d lib.DeferredDelivery) { g.relayDelivery(ctx, d) })
	if err != nil {
		return nil, fmt.Errorf("event relay subscription: %w", err)
	}
	g.relayBound.Store(true)
	g.log.Info("event relay bound", "durable", g.relayDurable)
	return sub, nil
}

// BeginTerm starts a new gateway term on the registry every write goes
// through (Registry.BeginTerm). The election calls it on acquiring the
// lease, before Run.
//
// A missing session-state bucket is waited out rather than returned: every
// replica meets the same wait. A bus that is down is waited out for
// termWaitBusMax, then returned so the lease can move (Election.Run).
// Readiness names the wait meanwhile.
func (g *Gateway) BeginTerm(ctx context.Context) (uint64, error) {
	defer g.termWaiting.Store(false)
	var loggedAt, busSince time.Time
	for {
		term, err := g.reg.BeginTerm(ctx)
		if err == nil || !g.termCanWait(err) {
			return term, err
		}
		bus := !errors.Is(err, jetstream.ErrBucketNotFound)
		if !bus {
			busSince = time.Time{}
		} else if busSince.IsZero() {
			busSince = time.Now()
		} else if time.Since(busSince) >= termWaitBusMax {
			return 0, fmt.Errorf("%w for %s, so the lease goes to a replica whose bus may: %w", errTermBusGaveUp, termWaitBusMax, err)
		}
		g.termWaitBus.Store(bus)
		g.termWaiting.Store(true)
		if time.Since(loggedAt) >= termWaitLogEvery {
			if bus {
				g.log.Warn("gateway term: waiting for the bus", "err", err, "giveUpAfter", termWaitBusMax)
			} else {
				g.log.Warn("gateway term: waiting for the session-state bucket", "bucket", lib.SessionStateBucket, "err", err)
			}
			loggedAt = time.Now()
		}
		select {
		case <-ctx.Done():
			return 0, err
		case <-time.After(termWaitRetry):
		}
	}
}

// termCanWait reports whether a term start's error is one that clears on its
// own: the bucket not created yet, the bus unreachable, or JetStream not
// answering while the connection is up (no responders, an API timeout, or
// the cluster's meta leader moving, as when a drain takes a NATS server with
// the gateway's leader). The relay's bind waits on the same class.
func (g *Gateway) termCanWait(err error) bool {
	if errors.Is(err, jetstream.ErrBucketNotFound) || (g.client != nil && !g.client.Connected()) {
		return true
	}
	if errors.Is(err, nats.ErrNoResponders) || errors.Is(err, nats.ErrTimeout) || errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, jetstream.ErrJetStreamNotEnabled) {
		return true
	}
	var apiErr *jetstream.APIError
	return errors.As(err, &apiErr) && apiErr.ErrorCode == jetstreamTemporarilyUnavailable
}

// OnFenced sets what runs when a registry write is refused because a newer
// term has started (Registry.SetOnFenced).
func (g *Gateway) OnFenced(f func()) {
	g.reg.SetOnFenced(f)
}

// enqueueInbound queues a turn for its conversation. Console turns are
// bounded per conversation (consoleQueueCap), because the console is the
// one ingress whose rate the sender sets.
func (g *Gateway) enqueueInbound(msg InboundMessage) {
	if msg.Backend != consoleBackend {
		g.inbox.enqueue(msg.Conversation, msg)
		return
	}
	accepted, first := g.inbox.enqueueBounded(msg.Conversation, msg, consoleQueueCap)
	if accepted || !first {
		return
	}
	// Once per fill: a tab publishing in a loop would otherwise get a log
	// line and a post for every frame it loses.
	g.log.Warn("console frame dropped", "reason", "queue full", "conversation", msg.Conversation, "messageId", msg.MessageID, "queued", consoleQueueCap)
	g.postConsoleRefusal(msg, fmt.Sprintf(consoleQueueFullNotice, consoleQueueCap))
}

type sessionLockEntry struct {
	mu       sync.Mutex
	refcount int
}

// sessionLockHandle pairs a session lock with its release hook, refcounting
// the entry so idle locks are pruned from memory when no longer referenced.
type sessionLockHandle struct {
	g        *Gateway
	key      string
	entry    *sessionLockEntry
	unlocked bool
}

func (h *sessionLockHandle) Lock() {
	h.entry.mu.Lock()
}

// TryLock takes the lock only if it is free. On false the handle is spent:
// its reference is released and a later Unlock is a no-op, so a caller can
// defer Unlock either way.
func (h *sessionLockHandle) TryLock() bool {
	if h.entry.mu.TryLock() {
		return true
	}
	h.unlocked = true
	h.release()
	return false
}

func (h *sessionLockHandle) Unlock() {
	if h.unlocked {
		return
	}
	h.unlocked = true
	h.entry.mu.Unlock()
	h.release()
}

// release drops the handle's reference, pruning the entry with the last one.
func (h *sessionLockHandle) release() {
	h.g.mu.Lock()
	h.entry.refcount--
	if h.entry.refcount <= 0 {
		delete(h.g.sessionLocks, h.key)
	}
	h.g.mu.Unlock()
}

// lockSession returns the per-conversation mutex handle, refcounting the entry
// so idle locks are pruned from memory when no longer referenced.
func (g *Gateway) lockSession(key string) *sessionLockHandle {
	g.mu.Lock()
	defer g.mu.Unlock()
	entry, ok := g.sessionLocks[key]
	if !ok {
		entry = &sessionLockEntry{}
		g.sessionLocks[key] = entry
	}
	entry.refcount++
	return &sessionLockHandle{g: g, key: key, entry: entry}
}

// handleInbound is one user turn: verify the sender, resolve the session,
// and route the message — status query by replay, stop, steer, or a new
// task. Runs on the conversation's inbox worker, in arrival order.
func (g *Gateway) handleInbound(msg InboundMessage) {
	// First, and before the verification below, which returns early for a
	// sender it cannot place: whatever this turn does and however it
	// returns, the adapter is told it is over. See
	// InboundObserver.TurnFinished -- it is what lets a door whose caller is
	// a program say "the gateway answered without starting a task" as a fact
	// rather than as a guess about timing.
	defer g.observeTurnFinished(msg.Conversation)
	// The head of the session-cap line trying again: however this turn
	// ends, the line must not stall behind it (capRetryDone). A console
	// turn leaves the line before its end is posted (below), so the queued
	// notice's last edit comes before the end frame; its follow-ups are
	// replayed here either way, with the session lock released.
	retryLeft := false
	if msg.capRetry != 0 {
		defer func() {
			g.forgetCapEndedRetry(msg.capRetry)
			if !retryLeft {
				g.capRetryLeave(msg)
			}
			g.replayFollowUps(msg)
		}()
	}

	if g.droppedAtStop(msg) {
		return
	}

	// Counted before the sender is verified, as the chat_metrics plugin
	// counts the Hermes-side ingress before its allowlist, so the two halves
	// of chatMessagesInboundTotal mean the same thing: a message a person
	// sent, whether or not the gateway went on to answer it.
	if platform, ok := metricsPlatformLabel(g.backendFor(msg)); ok && !msg.capReplay {
		g.metrics.messageInbound(platform)
	}

	backend, principal, ok := g.verifySender(msg)
	// A verified click on an incident option runs no turn when it finds a
	// task running (routeTurn refuses it), when its turn would run on a
	// session pod with no report kept for the clicked message (routeTurn
	// refuses that too), when it carries the mark of a card held to its
	// thread's newest report and the clicked message is not that report's
	// post (routeTurn, heldClickRefusal), or when the session cap refuses
	// its turn, and then the adapter must hear that it does not go on, as
	// for a dropped one, so the clicked message is not rewritten as answered
	// and keeps its buttons. Only routeTurn knows, under the session lock
	// and after its heal and the cap's decision, so the word on such a click
	// is held back for it; a turn that ends before routeTurn decides ran
	// nothing, and says so here.
	verdict := g.heldOptionClickVerdict(msg, ok)
	if verdict == nil {
		g.observeInboundVerified(msg, ok)
	}
	defer verdict.settle(false)
	if !ok {
		return
	}
	g.peopleNote(backend, principal)

	// Where the turn's clock starts depends on who is waiting for the
	// answer. The relay, the reap and the sweep each hold the conversation's
	// session lock, the relay for as long as its chat posts take (a Post or
	// Edit to a slow chat API is not bound by the relay's own context), so
	// a turn can queue behind the lock for a minute or more.
	//
	// A door turn's caller is a program waiting on a bound: the door hands
	// a message over only with a whole turnTimeout of its submit bound left
	// and reads a bound that expires with the turn unfinished as "nothing
	// started", which has to be true (InjectAdapter.claimTurn, awaitTurn).
	// So its clock starts before the lock wait, and a turn whose clock ran
	// out waiting does nothing. The door's own conversations are relayed
	// into memory, so on them the lock is held for the bus calls alone.
	//
	// A chat turn's caller is a person, for whom a late answer beats none:
	// the lock first, then a whole turn, as before the door existed.
	if backend == injectBackend || backend == a2aBackend || backend == a2aGoogleBackend || backend == a2aEntraBackend {
		ctx, cancel := context.WithTimeout(g.runCtx, g.turnBudget)
		defer cancel()
		g.runTurn(withOptionClickVerdict(ctx, verdict), msg, backend, principal)
		return
	}
	l := g.lockSession(msg.Conversation)
	l.Lock()
	defer l.Unlock()
	// A cap slot this turn took ends with the turn, whatever happened between
	// the grant and the spawn (#6033).
	defer g.releaseCapHold(msg.Conversation)
	// The stop may have begun while this turn waited for the lock.
	if g.droppedAtStop(msg) {
		return
	}
	ctx, cancel := context.WithTimeout(g.runCtx, g.turnBudget)
	defer cancel()
	if backend != consoleBackend {
		g.routeTurn(withOptionClickVerdict(ctx, verdict), msg, backend, principal)
		return
	}
	turn := &consoleTurnEnd{messageID: msg.MessageID, replySubject: msg.ConsoleReplySubject}
	g.routeTurn(withConsoleTurnEnd(withOptionClickVerdict(ctx, verdict), turn), msg, backend, principal)
	if msg.capRetry != 0 {
		g.capRetryLeave(msg)
		retryLeft = true
	}
	g.endConsoleTurn(msg, turn)
}

// droppedAtStop drops a turn the gateway took but hasn't started once it is
// stopping (SIGTERM or a lost lease): ingress has closed, and the turn would
// otherwise run on a context that has already ended. Its backend acked it,
// so this is a loss, bounded by what was queued.
func (g *Gateway) droppedAtStop(msg InboundMessage) bool {
	if g.runCtx.Err() == nil {
		return false
	}
	g.log.Warn("turn dropped: the gateway is stopping", "conversation", msg.Conversation, "messageId", msg.MessageID)
	return true
}

// runTurn is a door turn under a clock already running: take the session
// lock, and route only if the clock has not run out in the wait. The
// ordering it exists for -- the clock before the lock -- is handleInbound's,
// and the rig test that pins it drives handleInbound with turnBudget
// shortened rather than this function with a clock of its own.
func (g *Gateway) runTurn(ctx context.Context, msg InboundMessage, backend, principal string) {
	l := g.lockSession(msg.Conversation)
	l.Lock()
	defer l.Unlock()
	defer g.releaseCapHold(msg.Conversation)
	if g.droppedAtStop(msg) {
		return
	}
	if err := ctx.Err(); err != nil {
		// The whole turn went on waiting for the lock. Every call below
		// would fail on the expired context anyway; said once, and plainly,
		// rather than as a session lookup failure.
		g.log.Warn("turn skipped: the conversation's session lock was held for the whole turn",
			"conversation", msg.Conversation, "messageId", msg.MessageID, "err", err)
		return
	}
	if ref, ok := g.matchSubmission(ctx, msg); ok {
		// The door answers with the task only if it can read it back; if it
		// can't, the turn goes on as a new one, as before the key existed,
		// rather than ending with nothing a retry could change.
		if g.observeSubmissionMatched(ctx, msg.Conversation, ref.ID) {
			g.log.Info("turn repeats a submission the record holds; answered with its task",
				"conversation", msg.Conversation, "messageId", msg.MessageID, lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID))
			return
		}
		g.log.Info("turn repeats a submission the door can't read back; taking it as a new turn",
			"conversation", msg.Conversation, "messageId", msg.MessageID, lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID))
	}
	g.routeTurn(ctx, msg, backend, principal)
}

// matchSubmission is the entry of the task the conversation's record holds
// for the turn's submission key, or false: the dedupe that survives a handover. Run
// under the session lock, so a repeat racing its first attempt waits for
// that attempt's record write and finds its entry.
//
// A match counts only when the gateway can answer for the task: a terminal
// on its stream, or still the record's active task. A task whose publish
// failed has neither, nor has one whose end has left the stream. Such an
// entry is skipped, not the end of the search: a retry of it was taken as a
// new turn and stamped with the same key, so the newest entry the gateway can
// answer for is the one a further retry is answered with. With none, the turn
// goes on as a new one, as it did before the key existed. A record or stream
// that can't be read is no match either. (The door can also answer from an
// end it holds that the stream lacks; the gateway doesn't see those, and
// takes such a retry as new.)
func (g *Gateway) matchSubmission(ctx context.Context, msg InboundMessage) (TaskRef, bool) {
	if msg.SubmissionKey == "" {
		return TaskRef{}, false
	}
	rec, err := g.reg.Get(ctx, msg.Conversation)
	if err != nil || rec == nil {
		return TaskRef{}, false
	}
	for i := len(rec.Tasks) - 1; i >= 0; i-- {
		ref := rec.Tasks[i]
		if ref.SubmissionKey != msg.SubmissionKey || ref.rootID() != ref.ID {
			continue
		}
		st, err := g.probeConversation(ctx, msg.Conversation, ref.ID)
		// An active task nothing has taken past the grace is not one to
		// answer with: the heal in routeTurn ends it as never started, and
		// the retry runs.
		neverStarted := st.Active && st.ExecutorState == "" && st.Age > st.Grace
		if err != nil || neverStarted || !(st.Final || (st.Active && st.TaskID == ref.ID)) {
			g.log.Info("turn repeats a submission whose task can't be answered; looking further",
				"conversation", msg.Conversation, lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "err", err)
			continue
		}
		return ref, true
	}
	return TaskRef{}, false
}

// conversationTasks is the ConversationTasks the gateway offers a door: the
// chain roots a door session's record lists, oldest first, read with
// nothing changed. A key that isn't a door session's reads as nothing, as
// does a record filed under another key, so what a door rebuilds from is
// only ever its own conversation's.
func (g *Gateway) conversationTasks(ctx context.Context, conversation string) ([]string, error) {
	if !isDoorSession(conversation) {
		return nil, nil
	}
	rec, err := g.reg.Get(ctx, conversation)
	if err != nil {
		return nil, err
	}
	if rec == nil || rec.Key != conversation {
		return nil, nil
	}
	var ids []string
	for _, ref := range rec.Tasks {
		if rec.doorVisible(ref.ID) {
			ids = append(ids, ref.ID)
		}
	}
	return ids, nil
}

// observeSubmissionMatched tells a SubmissionObserver that a turn repeated a
// submission the record holds, and reports whether it answered the turn with
// the task. No observer answers nothing.
func (g *Gateway) observeSubmissionMatched(ctx context.Context, conversation, taskID string) bool {
	if observer, ok := g.adapter.(SubmissionObserver); ok {
		return observer.SubmissionMatched(ctx, conversation, taskID)
	}
	return false
}

// droppedNoticeKey is the once-per-sender memory's key: the backend the
// message came through and the author's id, case-folded.
func droppedNoticeKey(backend, authorID string) string {
	return backend + droppedNoticeKeySep + strings.ToLower(authorID)
}

// verifySender resolves the sender to a principal, or drops the message and
// says so. Returns the backend the message came through, the principal, and
// whether the turn goes on.
func (g *Gateway) verifySender(msg InboundMessage) (backend, principal string, ok bool) {
	// Verify against the backend's identity mechanism — the mapping table
	// on Discord, the Google-asserted email gated by the allowlist on gchat
	// — and drop the message if we can't (gateway design, turns-and-tasks
	// step 1). The drop is visible once per sender: a silent drop of a real
	// user is a support burden. The notice names the sender's own
	// backend-asserted id — their own identity, in their own conversation,
	// which is what the admin needs to add and is not an oracle over
	// anything the sender does not already see.
	// The backend is the message's, not the process's: one gateway now has
	// several ingresses at once - a chat backend, the console, and the
	// inject door - and each of the latter two stamps its own on what it
	// delivers, so which mechanism has to check this sender is a property
	// of the message.
	backend = g.backendFor(msg)
	principal = g.resolvePrincipal(backend, msg.AuthorID)
	if principal == "" {
		if msg.Unaddressed {
			// Someone off the list talking under one of the bot's posts, to a
			// colleague as often as not: routine, so Info rather than a Warn per
			// message. Not Debug: the gateway's handler drops Debug, and this
			// line is the only trace the drop leaves.
			g.log.Info("dropping unaddressed message from unverified sender",
				"backend", backend, "author", msg.AuthorID, "conversation", msg.Conversation, "unaddressed", true)
		} else {
			g.log.Warn("dropping message from unverified sender",
				"backend", backend, "author", msg.AuthorID, "conversation", msg.Conversation)
		}
		// Keyed by backend and case-folded author: one gateway has several
		// ingresses, and the same id on two of them is not the same sender,
		// so a notice on one must not silence the other. Case-folded because
		// an asserted address that varies in case is one person. Bounded the
		// way the adapters bound their own maps: wholesale eviction at the
		// cap, which at worst repeats a notice.
		//
		// Not for a message that addressed nobody (Unaddressed): a member off
		// the list talking to a colleague under an alert would otherwise get
		// a public refusal in a thread the channel is reading. Nor is it
		// counted as notified, so their first real ask still gets the notice.
		//
		// Nor for a shortcut: the conversation is a thread under someone
		// else's message. The Slack adapter tells the clicker privately;
		// a Teams clicker has the receiver's confirmation and no more
		// (InboundMessage.Shortcut).
		//
		// Nor for a press of a Stop button, Slack's, Google Chat's or
		// Teams's: it asked the bot for nothing, and the notice, which
		// names the presser, would land in a thread the channel reads.
		notified := msg.Unaddressed || msg.Shortcut || isSlackStop(msg, backend) || isChatStopPress(msg, backend)
		if !notified {
			key := droppedNoticeKey(backend, msg.AuthorID)
			g.mu.Lock()
			if len(g.droppedNotices) >= droppedNoticesCap {
				g.droppedNotices = map[string]bool{}
			}
			notified = g.droppedNotices[key]
			g.droppedNotices[key] = true
			g.mu.Unlock()
		}
		if !notified {
			g.post(msg.Conversation, unverifiedNotice(backend, msg.AuthorID))
		}
		// After the notice, and whether or not one was posted: an adapter
		// whose caller is a program has to learn about the drop it is not
		// being told about a second time (InboundObserver). Ordered after,
		// because this wakes a waiting request, and a waiter that answered
		// between the signal and the post would hand its caller a reply with
		// the notice missing from the transcript.
		g.observeMessageDropped(msg.Conversation, msg.AuthorID)
		return "", "", false
	}
	return backend, principal, true
}

// routeTurn is the turn proper: resolve the session, heal a stale task, and
// route the message. The caller holds the conversation's session lock and
// owns the context's clock.
func (g *Gateway) routeTurn(ctx context.Context, msg InboundMessage, backend, principal string) {
	// The turn as it arrived, for the session-cap line to park and deliver
	// again whole (session_cap_queue.go), before anything below rewrites it.
	if g.spawner != nil && parksAtCap(backend) && !g.unpostableTrigger(msg.Conversation) {
		ctx = withParkableTurn(ctx, msg)
	}
	// A press of a proposal's Confirm or Cancel (confirm.go) is the
	// gateway's whatever the conversation is doing, and never a turn: the
	// stored proposal decides who may answer and what is applied, and the
	// session record is neither read nor written, so a press on a card
	// after "/new" does not bring back the record "/new" removed. Answered
	// before the session-cap line, which would otherwise queue it.
	if id, confirm, ok := parseProposalAnswer(msg.Text); ok && msg.Intent == "" {
		presser := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
		g.answerProposal(ctx, msg.Conversation, presser, msg, backend, id, confirm)
		markConsoleTurnAnswered(ctx)
		return
	}
	rec, err := g.reg.Get(ctx, msg.Conversation)
	if err != nil {
		g.log.Error("session lookup failed", "conversation", msg.Conversation, "err", err)
		return
	}
	// A press on a choice the gateway owns answers the prompt it was drawn
	// on, and past a confirm card's (answered above) the "/new" prompt is
	// the only such prompt. With none open (it was answered, lapsed, set
	// aside, or its record went with a fresh start), the press is dropped:
	// nobody typed it, so it is no turn, and a double click or a late press
	// must not start a task reading "yes".
	if msg.GatewayPressOn != "" && (rec == nil || rec.FreshPrompt == nil) {
		g.log.Info("dropping a press on a gateway prompt that is no longer open", "conversation", msg.Conversation, "backend", backend)
		return
	}
	if rec == nil {
		rec, err = g.mintSession(ctx, msg)
		if err != nil {
			if isMaxBytes(err) {
				g.log.Error("session mint failed: session-state bucket is full (max bytes reached)",
					"conversation", msg.Conversation, "err", err)
			} else {
				g.log.Error("session mint failed", "conversation", msg.Conversation, "err", err)
			}
			return
		}
	}
	if backend == consoleBackend {
		hadOwner := rec.Owner != nil
		if notice, ok := g.consoleOwnerCheck(rec, msg); !ok {
			markConsoleTurnRefused(ctx)
			g.postConsoleRefusal(msg, notice)
			return
		}
		g.takeConsoleReply(rec, msg, !hadOwner && rec.Owner != nil)
		markConsoleTurnAdmitted(ctx)
	}
	rec.LastActivity = time.Now().UTC()
	rec.LastUserMessage = rec.LastActivity

	rosterIDs, rosterComplete, err := g.adapter.Roster(msg.Conversation)
	if err != nil {
		g.log.Warn("roster read failed; snapshotting requester only",
			"conversation", msg.Conversation, "err", err)
		rosterIDs, rosterComplete = nil, false
	}
	// The audience snapshot always contains at least the requester — an
	// empty roster would erase exactly the person the classifier's "who
	// could have read this" starts from.
	if !slices.Contains(rosterIDs, msg.AuthorID) {
		rosterIDs = append(rosterIDs, msg.AuthorID)
	}
	resolveRoster := g.rosterResolver(backend)
	authority := BuildAuthority(g.ps, resolveRoster, principal, backend, msg.AuthorID,
		g.verifiedByOf(backend, principal), msg.Conversation, rec.Kind, rosterIDs, rosterComplete)
	rec.Roster = hashRoster(g.ps, resolveRoster, rosterIDs)

	// Heal a stale ActiveTask before routing: if the task is already
	// terminal on the stream (the relay's ack raced a transient failure, or
	// the gateway was down when the terminal fired and the redelivery
	// hasn't landed), release the serialization instead of steering the
	// user into a finished task. Only the serialization: the task index
	// stays until the relay retires it, so a queued terminal event still
	// posts its result. Healing at all means the render was probably lost
	// (an acked event is never redelivered), so post the replayed status
	// card rather than clearing silently — the same deterministic template
	// the status ask uses. In the relay-lag case this duplicates the
	// rolling-line edit that follows; redundant beats swallowed.
	// MarkTerminalObserved on the record dedupes the relay's observeTaskTerminal
	// call so metrics are not double-counted.
	//
	// The other stale shape has no terminal to find: a task with NO events
	// at all (TasksGet answers TaskNotFound) because its executor never
	// came up — nothing for the fold to see, nothing for Sweep to watch,
	// and reap never clears ActiveTask. Past FirstEventGrace that is a
	// task that never started, and the serialization is released the same
	// way, with a plain line instead of a status card (there is no status
	// to replay). Only TaskNotFound qualifies: a transport failure cannot
	// rule out events, so it heals nothing, as everywhere else the
	// supervisor paths consult the stream. No terminal is published here:
	// age alone is not evidence, a first event that is merely late could
	// still arrive, and no supervisor path ever sees a task with no pod —
	// so a task released here ages out with the stream's retention, the
	// residue Session lifecycle names. The task index stays, as in the
	// terminal case, so a late start still renders; its key is retired
	// only if the task ever terminates. A delegated child is the exception
	// in both shapes: its index is the one-live-child rule's liveness, so
	// the heal retires it (healActiveTask says why).
	//
	// This is the heal's only caller. The inject door's read route
	// (probeConversation) reports the same facts and heals nothing: the
	// heal writes the record under this conversation's lock, and a read
	// that also wrote would be a second writer racing the next turn.
	// A wake the heal starts checks the cap for itself, never parking this
	// turn: the turn meets the cap on its own route below.
	g.healActiveTask(withoutParking(ctx), rec)
	// A card-stop control past its bound whose timer this process never
	// held (it started before a restart) is given up here, before the stop
	// switch reads it as in flight.
	g.expireCardStop(ctx, rec, authority)
	// A console turn whose client has stopped waiting is cancelled before
	// this turn is routed, so this turn is never steered into it (#10021).
	g.expireConsoleDeadline(ctx, rec, authority)

	active := rec.ActiveTask
	// The status matcher's wide rule only where a stolen steer costs
	// nothing: a running task whose executor refuses follow-ups
	// (steersRefusedBy). A detached task gets the exact phrases: after a
	// stop, the wide reading of "any update on the rollout" would steal a
	// NEW task to replay a dead one.
	wideStatus := active != nil && !active.Detached && g.refusesFollowUps(rec.AddresseeFor(active.TaskID))
	// A slash command resolves before everything else (architecture 02,
	// "Chat entrypoints"): it is not a status ask, not a stop, and never a
	// steer. Text only - a programmatic cancel keeps its intent whatever
	// its text says.
	sessionRest, sessionCmd := chattext.IsSessionCommand(msg.Text)
	if sessionCmd && g.spawner != nil && g.cfg.DefaultAddressee == RouteSession &&
		sessionRest != "" && !chattext.IsSessionOff(sessionRest) {
		// Post-flip, every conversation is a session already, so
		// "/session <text>" is <text>: the ordinary turn it would have been
		// without the prefix, not a confirmation that drops the ask.
		msg, sessionCmd = wordsAfter(msg, sessionRest), false
	}
	// The bare "/feedback" and "/feedback summary" are answered in place
	// whatever the conversation's route or task state; any other text after
	// the word makes the message the agent's and nothing here changes
	// (chattext.IsFeedbackCommand, IsFeedbackSummaryCommand).
	feedbackRest, feedbackCmd := chattext.IsFeedbackCommand(msg.Text)
	bareFeedback := feedbackCmd && feedbackRest == ""
	// "/new" (alias "/reset") on the session route is the gateway's: it ends
	// the conversation's session and history (startFresh). Off it, the text
	// reaches the platform front door, whose own command it is.
	newCmd := chattext.IsNewCommand(msg.Text)
	summaryFeedback := feedbackCmd && chattext.IsFeedbackSummaryCommand(msg.Text)
	// An explicit cancel from a backend that can express one is read before
	// the text is read at all: it is not an ask, and a program must never
	// have to spell "stop" to reach a control path. Read after the strip
	// above, so a post-flip "/session stop" is the stop it unwraps to. Any
	// other intent keeps its own meaning whatever its text says.
	stopping := msg.Intent == IntentCancel || (msg.Intent == "" && chattext.IsStop(msg.Text))
	// A console client's cancel of a turn it gave up on names that turn's
	// frame, never the conversation (#10021): the running chain's task if
	// the turn started it, the turn itself if the session cap's line holds
	// it, or nothing at all.
	consoleCancelHandled, consoleCancelMiss := false, false
	if stopping && msg.ConsoleCancelTurn != "" {
		consoleCancelHandled, consoleCancelMiss = g.resolveConsoleCancel(rec, &msg)
	}
	// A program holds a delegation chain's root id only (observedAs), so a
	// cancel naming the root while the chain runs is a cancel of the task
	// that is running: the child, or the wake. Published at the root's own
	// task, it would land on a turn that has already ended. With nothing of
	// the chain active - the heal above may just have released a child no
	// executor took, on this very turn (cancelNamedTask's case) - it is a
	// cancel of the chain's last task, whose submission may still be on its
	// in subject.
	if stopping && msg.TaskID != "" && (active == nil || active.TaskID != msg.TaskID) {
		var activeRef TaskRef
		if active != nil {
			activeRef, _ = rec.TaskRefFor(active.TaskID)
		}
		if active != nil && activeRef.ID != "" && activeRef.rootID() == msg.TaskID {
			msg.TaskID = active.TaskID
		} else if root, ok := rec.TaskRefFor(msg.TaskID); ok && root.rootID() == root.ID {
			if last, ok := rec.chainLast(root); ok {
				msg.TaskID = last.ID
			}
		} else if ok && isChatStopPress(msg, backend) && activeRef.ID != "" &&
			root.rootID() == activeRef.rootID() && g.liveNode(ctx, rec, root) {
			// Google Chat's Stop button on a fan-out child's line: once the
			// delegating turn's line has closed, the children's lines carry the
			// only Stop buttons. A press on a child still live in the running
			// tree is a stop of that tree, so it takes the active task's stop
			// path (stopTree). A press on a child that has ended stays a stale
			// button below.
			msg.TaskID = active.TaskID
		}
	}
	// Google Chat's Stop button with the card stop armed: a press on the
	// running task is the typed stop, cards and replies included, which
	// reads a stop that names no task (cardStopWanted).
	if stopping && isChatStopPress(msg, backend) && active != nil && active.TaskID == msg.TaskID &&
		g.cfg.CardStop && g.cardStopRoute(rec) {
		msg.TaskID = ""
	}
	// A conversation with a turn waiting at the session cap: what a later
	// message does waits behind that turn, but a stop or a status ask is
	// answered now (routeParked).
	if stopWithdrawsProposals(msg, stopping) {
		// The stopper's own change still waiting for a confirm is withdrawn.
		g.voidProposals(ctx, rec.Key, &TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)})
	}
	// A click on an incident option (isOptionClick) is never a
	// follow-up: with a task running here, or a turn of this conversation
	// waiting at the session cap (which the click would be replayed into as
	// a steer), it is refused, no turn runs, and the clicked message keeps
	// its buttons (handleInbound). The parked turn's own retry is that turn,
	// not a follow-up to it, so its own place in the line does not refuse
	// it; a retry that meets a running task is refused as each other click
	// is. A retry whose waiter a stop took out of the line is not refused
	// here: it is dropped (routeParked), not told that a task it never met
	// is running.
	// A press on the "/new" prompt's buttons answers that prompt or nothing:
	// nobody typed its bare yes or no, so a press the answer case below won't
	// take (the route turned off, a task running) is dropped, before it can
	// be queued, steer a task or start one. A press behind a turn parked at
	// the session cap takes the line as a typed yes or no does, and answers
	// the prompt when it is replayed, unless a task it meets has set it aside.
	answersFresh := msg.Intent == "" && rec.FreshPrompt != nil && rec.SessionRouted &&
		(active == nil || active.Detached) && freshAnswer(msg.Text) != 0
	dropPress := msg.GatewayPressOn != "" && !answersFresh
	// An option click that carries the mark of a card held to its thread's
	// newest report (InboundMessage.NewestOnly) is refused when a newer
	// report is in the thread, or when the gateway can tie the click to no
	// report (heldClickRefusal): no turn runs and nothing is queued. The
	// message of a direct click keeps its buttons; a retry from the session
	// cap's line lost its buttons when the click took its place in the line.
	// It is decided ahead of the two refusals below, on either route: the
	// no-report refusal does not say that a newer report is in the thread,
	// and "click the option again" is no answer to a click on an older card.
	// A click with no mark is not read here at all.
	heldNotice := ""
	if !dropPress && !g.leftCapLine(rec.Key, msg) {
		heldNotice = g.heldClickRefusal(rec, msg)
	}
	heldClick := heldNotice != ""
	// An option click whose turn would run on a session pod with no report
	// kept for the clicked message is refused as well (unreportedOptionClick):
	// no turn runs, nothing is queued, and the clicked message keeps its
	// buttons. It is decided ahead of the running-task refusal, whose "click
	// the option again" such a click cannot follow, and ahead of the session
	// cap, so the click takes no slot and no place in the line.
	unreportedClick := !dropPress && !heldClick && !g.leftCapLine(rec.Key, msg) && g.unreportedOptionClick(rec, msg)
	refusedClick := !dropPress && !heldClick && !unreportedClick && isOptionClick(msg) && !g.leftCapLine(rec.Key, msg) &&
		((active != nil && !active.Detached) || (msg.capRetry == 0 && g.parkedAtCap(rec.Key)))
	parked := !dropPress && !heldClick && !unreportedClick && !refusedClick && !consoleCancelHandled && !consoleCancelMiss &&
		g.routeParked(rec, msg, backend, stopping, consoleTurnEndFrom(ctx))
	switch {
	case consoleCancelHandled:
	case consoleCancelMiss:
		g.log.Info("console cancel: the turn it names isn't running; nothing stopped", "conversation", rec.Key)
		g.post(rec.Key, consoleTurnCancelMissNotice)
	case dropPress:
		g.log.Info("dropping a press on a gateway prompt it can't answer", "conversation", msg.Conversation, "backend", backend)
	case heldClick:
		g.log.Info("option click refused: its card is not the post of the thread's newest report", "conversation", msg.Conversation)
		// A retry from the session cap's line has its queued notice, which
		// carries the refusal (capRetryDone): one line for the click, not
		// two.
		if !g.noteHeldRetry(rec.Key, msg, heldNotice) {
			g.post(rec.Key, noticeTurnNotStarted+heldNotice)
		}
	case unreportedClick:
		g.log.Info("option click refused: no report is kept for its message on the session route", "conversation", msg.Conversation)
		// A retry from the session cap's line has its queued notice, which
		// carries the refusal (capRetryDone): one line for the click, not
		// two.
		if !g.noteUnreportedRetry(rec.Key, msg) {
			g.post(rec.Key, noticeTurnNotStarted+noticeOptionClickNoReport)
		}
	case refusedClick:
		g.log.Info("option click refused: it would join another turn", "conversation", msg.Conversation)
		// A retry from the session cap's line lost its buttons when it was
		// queued, so "click the option again" is not for it: its queued
		// notice names the reply to type (capRetryDone).
		if !g.noteRefusedRetry(rec.Key, msg) {
			g.post(rec.Key, noticeTurnNotStarted+noticeOptionClickWhileRunning)
		}
	case parked:
	case msg.Intent == "" && newCmd && rec.SessionRouted:
		g.promptFresh(rec, TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)})
	case answersFresh:
		if g.answerFresh(ctx, rec, msg, backend, TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}, freshAnswer(msg.Text) > 0) {
			// The record is gone; writing it below would bring it back.
			return
		}
	case msg.Intent == "" && bareFeedback:
		// Answered without touching the record's task state: not a steer,
		// not a stop, not a new task.
		g.log.Info("feedback notice", "conversation", rec.Key)
		g.post(rec.Key, feedbackCommandNotice)
	case msg.Intent == "" && summaryFeedback:
		// The same contract as the bare form: the gateway's own answer, the
		// usage summary block (feedback_summary.go), and no task.
		g.feedbackSummary(ctx, rec)
	case msg.Intent == "" && sessionCmd:
		if !g.sessionCommand(ctx, rec, msg, backend, sessionRest, principal, authority) {
			return
		}
	case msg.Intent == "" && active != nil && chattext.IsStatusQuery(msg.Text, wideStatus) && rec.fanOutPending(active.TaskID):
		// A turn whose batch runs answers from the tree: each child still
		// running, by addressee and target, with its state.
		parent, _ := rec.TaskRefFor(active.TaskID)
		g.answerFanOutStatus(ctx, rec, parent)
	case msg.Intent == "" && active != nil && chattext.IsStatusQuery(msg.Text, wideStatus):
		g.answerStatusByReplay(ctx, rec)
	case msg.Intent == "" && msg.TopLevel && active == nil && chattext.IsStatusQuery(msg.Text, false):
		// A status question that roots its own conversation has no task to
		// report on and must not become one that reads "any update?".
		// chattext.IsStatusQuery is a phrase set, so a real question such
		// as "how is the deploy doing" still starts a task.
		g.post(rec.Key, topLevelNothingRunningNotice)
	case stopping && isChatStopPress(msg, backend) && msg.TaskID != "" && (active == nil || active.TaskID != msg.TaskID):
		// Google Chat's Stop button and Teams's name their task
		// (gchat_stop.go, teams_press.go): a
		// press on a task that is not the running one is a stale button,
		// answered on its own line, and cancels nothing. Read before the
		// requester gate below: it cancels nothing, so anyone may heal a
		// dead line.
		g.chatStopStale(rec, msg)
	case stopping && isStopPress(msg, backend) &&
		!mayStop(rec, backend, TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}):
		// Only the people who asked for work in a thread may press its Stop
		// button, Slack's native one or the one drawn on Google Chat or
		// on Teams (stopgate.go). Anyone else's press cancels nothing; on
		// Google Chat, in a space, the presser alone is told so, and on
		// Teams the running task's line says so. A typed `stop` keeps the
		// rule below.
		g.log.Info("stop press refused: not a requester in this conversation", "backend", backend, "conversation", rec.Key)
		// A task a requester has already asked to stop (Detached) is
		// settling: its line reads "cancel sent", and a line telling the
		// presser to type stop would be stale advice, so nothing is said.
		if active := rec.ActiveTask; active == nil || !active.Detached {
			g.tellRefusedPresser(rec.Key, msg, backend)
			g.tellRefusedOnLine(rec, msg, backend)
		}
	case stopping && isSlackStop(msg, backend) && g.cardStopWanted(rec, msg):
		g.slackStop(ctx, rec, authority, backend)
	case stopping && isChatStopPress(msg, backend) && msg.TaskID != "":
		// A press on the running task answers on that task's own line, and
		// posts nothing (chat_stop_press.go). With the card stop armed the
		// press was made a typed stop above, and takes that path below.
		g.chatStopPress(ctx, rec, msg, authority)
	case stopping && isChatTypedStop(msg, backend) && active != nil && active.StatusMsgID != "" && !g.cardStopWanted(rec, msg):
		// A stop typed on Google Chat or Teams with a line to answer on answers
		// as a press does, on the line, and posts nothing (chat_stop_press.go):
		// the cancel, or "cancel already sent" while its terminal is
		// pending. With the card stop armed, or no line, it takes the typed
		// stop's path below, posts and all.
		g.chatTypedStop(ctx, rec, authority)
	case stopping && msg.TaskID != "" && (active == nil || active.TaskID != msg.TaskID):
		// A cancel that names a task the conversation no longer holds as
		// active -- the heal a few lines up may just have released it.
		g.cancelNamedTask(ctx, rec, msg.TaskID, authority)
	case active != nil && !active.Detached && stopping:
		// The turn may already have filed a card, so an armed stop that
		// names no task stops the conversation's cards too, after the
		// cancel: the control waits for the turn it cancels to end
		// (cardStopWanted says which stops send one).
		// A control already in flight may have passed this turn's cards
		// by, so it is marked for one follow-up (markCardStopAgain).
		if g.cancelTask(ctx, rec, authority) && g.cardStopWanted(rec, msg) {
			if rec.CardStop == nil {
				g.stopCards(ctx, rec, authority, backend, false)
			} else {
				markCardStopAgain(rec, authority)
			}
		}
	case stopping:
		// A stop with nothing to stop must not fall through and become a
		// task that literally reads "stop": the impatient second "stop"
		// (cancel sent, terminal pending) and a bare "stop" with nothing
		// running both land here, answered deterministically. Armed, the
		// card stop answers both instead: the cards are what may still be
		// running (gke-labs#3263), and one control at a time.
		cardStop := g.cardStopWanted(rec, msg)
		switch {
		case cardStop && rec.CardStop != nil:
			// The control in flight is the stop on the bus: the inject
			// door's cancel reports it, rather than a cancel never sent.
			// The notice promises an answer, which a quiet follow-up would
			// otherwise keep to itself when it finds nothing (Promised).
			markCardStopAgain(rec, authority)
			rec.CardStop.Promised = true
			g.observeCancelPublished(rec.Key, rec.CardStop.TaskID)
			g.post(rec.Key, cardStopAlreadyNotice)
		case active != nil && cardStop:
			g.stopCards(ctx, rec, authority, backend, false)
		case active != nil:
			g.post(rec.Key, cancelAlreadySentNotice)
		case msg.TopLevel:
			g.post(rec.Key, topLevelNothingRunningNotice)
		case len(rec.Tasks) > 0 && cardStop:
			g.stopCards(ctx, rec, authority, backend, false)
		case len(rec.Tasks) > 0:
			g.post(rec.Key, nothingRunningCardNotice)
		default:
			g.post(rec.Key, nothingRunningNotice)
		}
	case active != nil && !active.Detached && msg.Profile != "":
		// A turn naming an AgentProfile is a new task for it, never a
		// follow-up to whatever runs here; steering it in would drop the
		// profile and its parameters without a word.
		g.post(rec.Key, noticeTurnNotStarted+noticeProfileWhileRunning)
	case active != nil && !active.Detached && msg.Intent == IntentConfirm:
		// A confirm is a new task's grant, and a steer cannot widen what
		// the running task was granted: refused rather than steered in as
		// text that asks for a change the task has no permit to make.
		g.post(rec.Key, noticeTurnNotStarted+noticeConfirmWhileRunning)
	case active != nil && !active.Detached && rec.fanOutPending(active.TaskID):
		// Text while a batch runs steers nothing: a session's turn that
		// asked has ended, a profile parent is waiting on its children,
		// and which task the text was meant for isn't for the gateway to
		// guess.
		parent, _ := rec.TaskRefFor(active.TaskID)
		g.refuseFanOutSteer(rec, parent)
	case active != nil && !active.Detached:
		// The one routing decision with no other log line: a new task logs
		// "ingress", a heal logs itself, but a steer used to be silent, and
		// a conversation wedged on a stale record was undiagnosable from
		// the gateway's logs (#1318).
		g.log.Info("routing as steer", "conversation", msg.Conversation, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID),
			"addressee", rec.Addressee, "taskAge", time.Since(active.SubmittedAt).Round(time.Second))
		g.steerTask(ctx, rec, msg, backend, authority)
	default:
		// A turn a client addressed to an AgentProfile (the console's frame
		// can name one) is resolved, scoped and minted for it
		// before anything about the conversation's route moves, so a refusal
		// leaves the record as it was.
		var route *profileRoute
		if msg.Profile != "" {
			requester := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
			// Every author whose text reaches the task, this one included:
			// a thread runs at its authors' common tier (tierFor).
			authors, unknown, approximate := delegateAuthors(rec, requester)
			tier, err := g.tierFor(authors, unknown)
			if err == nil {
				route, err = g.profileRouteFor(msg.Profile, msg.Parameters, tier, lib.SubmitKindTop,
					routeAuthors{Authors: authors, Unknown: unknown, Approximate: approximate})
			}
			if err != nil {
				g.log.Warn("profile task refused", "conversation", rec.Key, "profile", truncateRunes(msg.Profile, delegateAddresseeLogCap), "err", err)
				g.post(rec.Key, refusalNotice(noticeTurnNotStarted, err))
				return
			}
		}
		// A session thread runs at one tier once tiers have their own
		// identities (sessionTierRefusal). Each branch below that starts a
		// session turn asks first, for the pod the turn will run on, before
		// anything about the route moves, as a profile task's tier is
		// checked above: a refused turn leaves an open "/new" prompt, a
		// clicked option and the pod as they were.
		gate := g.sessionTurnGateFor(rec, msg, backend)
		if route != nil {
			// Steers and a stop reach the task on its own .in, under the
			// profile it resolved to; the next plain ask re-homes as after a
			// delegated task.
			rec.Addressee = route.Profile
		} else if rest, ok := chattext.IsDelegate(msg.Text); ok && g.spawner != nil {
			// The Delegate flow (W4 amendment): this ONE task goes to a
			// freshly spawned session worker - the addressee is the new
			// session name, the rest of the text is the task. On a
			// fixed-route conversation the next plain ask below re-homes to
			// the default addressee; on a session-routed one the delegate
			// incarnation becomes the next standing incarnation, which is
			// inside the session route's contract (incarnations rotate).
			//
			// The cap check precedes every route mutation, so a refused turn
			// leaves the record exactly as it was — on first contact that is
			// the bare identity record the mint just Created (contextId,
			// default route, no task): the early return skips the Put below,
			// so nothing the refused turn did persists. The tier check
			// comes first: a delegate always gets a fresh pod.
			if gate.refused(true) || g.refuseAtSessionCap(ctx, rec, rec.PodName != "") {
				return
			}
			// A lingering previous incarnation is not this task's executor,
			// and its task is already closed (healed or detached). Delete
			// the pod rather than just untrack it: once PodName clears,
			// reap can never find it again, and the sweep takes a live pod
			// only when it is a reused one its record no longer names
			// (sweepUntracked) - a wedged Running one-task pod would hold
			// its bus credential until its deadline. If the task is detached, the gateway is its
			// supervisor and owes its terminal `canceled` BEFORE the delete
			// (the one deletion rule in Session lifecycle); a refusal here
			// precedes every route mutation, so the record is untouched.
			if !g.retireIncarnation(ctx, rec, "delegate", retireRefusalNotStarted) {
				return
			}
			if rec.Profile == "" {
				rec.Profile = sessionProfile
			}
			// Always minted, never a warm pod: a one-shot Delegate on a
			// fixed-route conversation must not inherit a reused pod's
			// lifetime (warmClaimEligible).
			rec.BusSession = mintSessionName(rec.Profile)
			rec.Addressee = rec.BusSession
			msg = wordsAfter(msg, rest)
		} else if rec.SessionRouted {
			// A new task on the session route goes to the conversation's
			// live pod when it can take it, and to a fresh incarnation
			// otherwise; nextIncarnation says when, and the fresh path
			// holds the cap.
			if !g.nextIncarnation(ctx, rec, gate) {
				return
			}
		} else {
			// Re-home after a delegated task: a plain ask on a fixed-route
			// conversation always goes to the configured addressee, never
			// to a dead delegate session.
			rec.Addressee = g.cfg.DefaultAddressee
			if g.spawner != nil && rec.Addressee == RouteSession {
				// A record minted before the W4 flip: upgrade it the way
				// first contact would. The sentinel is a route, never an
				// addressee - written literally it publishes the task to a
				// subject no executor owns (the exact failure New()'s
				// config guard describes). The upgrade spawns, so it pays
				// the same cap toll as first contact, after the tier check
				// a fresh pod's turn meets.
				if gate.refused(true) || g.refuseAtSessionCap(ctx, rec, rec.PodName != "") {
					return
				}
				// A lingering pre-flip incarnation gets the Delegate
				// branch's delete-and-clear: left set, the stale PodName
				// turns ensureSessionPod into a no-op and the task
				// publishes to an addressee with no executor, while the
				// old pod holds a cap slot sweep can never reclaim. Same
				// supervisor rule as the Delegate branch: a detached
				// task's terminal is published before its pod goes.
				if !g.retireIncarnation(ctx, rec, "pre-flip upgrade", retireRefusalNotStarted) {
					return
				}
				rec.SessionRouted = true
				rec.Profile = sessionProfile
				g.claimOrMint(ctx, rec)
			}
		}
		// An option click that reaches here opens its own turn: the adapter
		// hears that it goes on, before the task starts, as it hears every
		// other message's word before the turn (handleInbound). The word
		// comes after each refusal above, the session cap's included, so a
		// click that a refusal ends keeps its buttons; a click that takes a
		// place in the cap's line has had its word there (refuseAtSessionCap).
		optionClickVerdictFrom(ctx).settle(true)
		// The busy notice: counted once the task is on the bus, leaving the
		// task itself out, and shown on the task's status line (showBusy).
		// fixedRouteAhead answers false off the fixed route. Informational:
		// the turn has already started either way.
		// A message that starts a task sets an open "/new" prompt aside: the
		// person moved on, and a later yes or no is for the task.
		g.setAsideFresh(rec)
		if taskID := g.startTask(ctx, rec, msg, backend, principal, authority, route); taskID != "" {
			if ahead, busy := g.fixedRouteAhead(ctx, rec, backend, taskID); busy {
				g.showBusy(rec, taskID, ahead)
			}
		}
	}

	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		g.log.Error("session record write failed", "conversation", rec.Key, "err", err)
	}
}

// agentText is the text a turn puts to an agent: the quoted ask the adapter
// composed beside the member's words, when the message quoted one
// (InboundMessage.Quoted), and the words otherwise. It is read at the two
// sinks a turn's text leaves through, startTask and steerTask, and nowhere
// before: every matcher routeTurn and sessionCommand run on the way there
// reads Text, the words as typed, so a quote-reply "stop" on a running task
// stops it, a quote-reply status ask is answered as one where routeTurn
// answers a status ask at all (a running task; a DM's top level with none),
// and a bare "delegate" stays the one word IsDelegate refuses; whatever
// those matchers hand to an agent carries the quote, the same words
// elsewhere ("status" in a space with nothing running) included. A bare
// quote has empty Text and a Quoted ask, and no matcher reads "" as its
// command, so it reaches an agent whole.
func agentText(msg InboundMessage) string {
	if msg.Quoted != "" {
		return msg.Quoted
	}
	return msg.Text
}

// wordsAfter is the turn with rest, what a matcher left of the member's
// words after taking its command word off them ("/session <text>" is
// <text>, "delegate <task>" is <task>), in Text's place. A quoted ask opens
// with the words as typed (InboundMessage.Quoted, "the member's words
// followed by the message they quoted"), so the command word comes off its
// head the same way and an agent reads the task and the quote, not the
// command. A turn with no quote is the rest alone.
func wordsAfter(msg InboundMessage, rest string) InboundMessage {
	if msg.Quoted != "" && strings.HasPrefix(msg.Quoted, msg.Text) {
		msg.Quoted = rest + strings.TrimPrefix(msg.Quoted, msg.Text)
	}
	msg.Text = rest
	return msg
}

// noteUnreadQuote posts the one line a member is owed when the message they
// quoted could not be read (InboundMessage.QuotedUnread), in the
// conversation, ahead of the turn that now reads their words alone. It runs
// at the two sinks that hand words to an agent, startTask and steerTask,
// and nowhere else: a "stop" or a status ask the router answers itself never
// needed the quote, so no line says it was not read.
func (g *Gateway) noteUnreadQuote(conversation string, msg InboundMessage) {
	if msg.QuotedUnread {
		g.post(conversation, gchatQuotedUnreadWords)
	}
}

// backendFor names the ingress one message arrived through. Behind the mux
// every chat message is stamped with its adapter's key, and the inject door
// stamps its own; a message that names none comes from a hand-built
// single-adapter gateway with no mux and is the configured backend's. The
// authority block says which door a task came in through rather than which
// backend the process was configured with.
func (g *Gateway) backendFor(msg InboundMessage) string {
	if msg.Backend != "" {
		return msg.Backend
	}
	return g.backend
}

// principalMapFor is the map that backend's identities live in. The side
// door's is its own and is never a fallback to the chat map, nor the chat
// map's a fallback to it: an id that resolves in the wrong map would be an
// identity asserted by a door that is not allowed to assert it. The console
// is not an arm here because it has no map to name - its grant is the
// mechanism (resolvePrincipal), and rosterResolver sends it down that path
// before it ever reaches this one.
func (g *Gateway) principalMapFor(backend string) *PrincipalMap {
	if backend == injectBackend && g.injectAudience != nil {
		return g.injectAudience
	}
	if backend == a2aBackend && g.a2aAudience != nil {
		return g.a2aAudience
	}
	return g.pm
}

// healActiveTask is the stale-task heal handleInbound runs before routing,
// and it runs nowhere else: it writes the record, so it belongs under the
// per-conversation lock inside the keyed queue with the rest of a turn. It
// looks at the active task's stream once and, when the task is already
// terminal or has produced nothing past FirstEventGrace, releases the
// conversation and writes the record. The exception is a delegating turn
// whose delegate request the relay has not run: inside the relay-lag grace
// it is left to the relay, untouched; past it the heal runs the request and
// relays the terminal itself (relayUnrelayedDelegation).
//
// A record with no active task, or a detached one, is left alone: there is
// nothing to heal and, for a detached task, the cancel already published is
// the answer the conversation is waiting on.
func (g *Gateway) healActiveTask(ctx context.Context, rec *SessionRecord) {
	// Tasks a stop canceled whose terminal never came are ended first,
	// whatever holds the conversation now (healStoppedTasks).
	if g.healStoppedTasks(ctx, rec) {
		if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
			g.log.Error("healed record write failed", "conversation", rec.Key, "err", err)
		}
	}
	active := rec.ActiveTask
	if active == nil || active.Detached {
		return
	}
	// A turn whose batch is on the record whole and still running holds the
	// conversation for its children: they are what is healed, not its own
	// hand-off line (healFanOut). A batch cut short heals below, where its
	// request is read back from the stream and finished (delegationHandled).
	if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.Tier == "" && ref.batchComplete() && rec.fanOutPending(active.TaskID) {
		g.healFanOut(ctx, rec, active, ref)
		return
	}
	// The addressee the task's own subjects carry, as probeConversation
	// reads it. For a non-detached active task it equals rec.Addressee
	// today, because every write to rec.Addressee sits in the routing
	// switch's default branch, which only a nil or detached active task
	// reaches; reading it off the ref keeps the heal from depending on that.
	addressee := rec.AddresseeFor(active.TaskID)
	task, terminalSubject, storedAt, err := g.client.TasksGetTerminal(ctx, addressee, active.TaskID)
	// A profile parent still waiting on its batch has its children healed
	// first, an end the relay missed or couldn't send going to it now
	// (healProfileBatch), and is then healed below as any task is: its own
	// terminal is its end. One whose own terminal is already on the stream
	// (the relay missed it) has ended: its children's ends are still booked
	// (a child that completed is recorded completed, not cancelled as live
	// below), but none is sent to it: for that pass it is marked endedUnread,
	// in memory only, which profileParentListens reads. Its own terminal is
	// then handled below as always (TerminalObserved, its result's delivery).
	// A read that failed leaves it unmarked, and the batch heal sends as
	// before.
	if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.Tier != "" && ref.fanOut() && ref.batchComplete() {
		ended := err == nil && task.Final
		if ended {
			rec.setEndedUnread(active.TaskID, true)
		}
		g.healProfileBatch(ctx, rec, ref)
		if ended {
			rec.setEndedUnread(active.TaskID, false)
		}
	}
	healed := false
	var healedSource TerminalSource
	var healedTask *lib.Task // the terminal the heal found, shape (a) only
	var healedTerminal chatmsg.Reading
	switch {
	case err == nil && task.Final && task.Artifact(lib.ArtifactDelegate) != nil && !rec.delegationHandled(active.TaskID):
		// A turn that asked to delegate, whose request the relay has not
		// reached: the stream holds the delegate artifact and the turn's
		// own terminal ("delegated to platform"), and the record shows the
		// request neither minted nor refused (both are written when they
		// are made, so a relay whose own write was lost after a refusal
		// does not have its refusal run again here; that turn heals below
		// as any lost terminal). That terminal is not the root's end, and the request still
		// has to be minted or refused. Inside relayLagGrace of the
		// terminal the relay is the one to settle it - it delivers the
		// artifact and the terminal in order from its durable - and the
		// heal leaves it alone (probeConversation reads the same fold as the
		// chain running). Past it, the relay's delivery is taken as lost
		// (a failed end-of-batch write after the render was acked),
		// and the heal does the relay's work itself rather than leave the
		// conversation wedged on a turn nothing will release.
		if since := time.Since(g.relayLagStart(active.TaskID, storedAt, time.Now())); since <= g.relayLagGrace() {
			g.log.Info("active task's delegate request not relayed yet; leaving it to the relay",
				"conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "state", task.State,
				"sinceTerminal", since.Round(time.Second), "grace", g.relayLagGrace())
			return
		}
		g.log.Info("healing an active task whose delegate request the relay never delivered",
			"conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "state", task.State, "grace", g.relayLagGrace())
		g.relayUnrelayedDelegation(ctx, rec, active.TaskID, addressee, task, terminalSubject)
		if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
			g.log.Error("healed record write failed", "conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		}
		return
	case err == nil && task.Final:
		g.log.Info("healing stale active task", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "state", task.State)
		// The hand-off rule decides the turn's end as the relay's would
		// (handOffEnd), from what this fold shows.
		ev := delegateAbsent
		if task.Artifact(lib.ArtifactDelegate) != nil {
			ev = delegateSeen
		}
		g.settleHandOff(rec, active.TaskID, ev)
		g.post(rec.Key, formatTaskStatus(task, active.Ask, active.SubmittedAt))
		// The terminal the relay should have delivered, delivered to the
		// adapter now, with whose word it is: the fold reads both of the
		// task's subjects, and a terminal off the supervisor subject is the
		// supervisor's (an executor that died or never ran, the install's)
		// where one off the events subject is the executor's -- the same
		// attribution probeConversation makes, because a caller grades the
		// executor's terminal and not the supervisor's, whichever route the
		// terminal reached it by. A chat backend is told nothing
		// (TaskObserver); the inject door records it, and a program
		// awaiting the task ends its wait on it rather than on a status
		// card it would have to parse. With the reason the fold carries,
		// because the two deliveries of one terminal must not disagree: a
		// caller classifying a bridge's own failure by its reason token
		// would grade it as the persona's for the one that came this way.
		source := TerminalFromExecutor
		if lib.IsTaskSupervisorSubject(terminalSubject, addressee, active.TaskID) {
			source = TerminalFromSupervisor
		}
		// The deliverable too, from the stream, for the same program: the
		// status card posted above never carries the result's text, and
		// a door that inferred its artifact from the last post would hand
		// the card over as the answer.
		if task.State == lib.StateCompleted {
			if art := task.Artifact(lib.ArtifactResult); art != nil {
				if result := joinTextParts(art.Parts); result != "" {
					g.observeDelivered(rec, active.TaskID, result)
				}
			}
		}
		// A canceled task's card-stop result, the one part of a canceled
		// result a program's caller is handed (CardStopObserver).
		if task.State == lib.StateCanceled {
			if art := task.Artifact(lib.ArtifactResult); art != nil {
				g.observeCardStop(rec, active.TaskID, art.Parts)
			}
		}
		g.logTaskTerminal(rec, addressee, active.TaskID, task.State, source, finalMessageText(task))
		// A console client is told the task handed work to cards, as the
		// relay tells it (relayTerminal): the fold read here carries the
		// handoff too, so a heal-found end is not the one path without it.
		// The terminal's mark, or the default, as relayTerminal draws it.
		var terminal chatmsg.Reading
		if task.FinalMessage != nil {
			terminal = g.readChat(rec, active.TaskID, chatmsg.Terminal, task.FinalMessage.Parts)
		}
		if isConsoleConversation(rec.Key) && handedOff(task.State, foldHandedOff(task)) {
			root, _ := rec.observedAs(active.TaskID)
			rec.markCardsPending(root)
		}
		// A HandOffObserver (the inject door) takes the mark for either sign
		// of cards, the hand-off artifact or a terminal mark that leaves
		// them running, as the relay does.
		if !isConsoleConversation(rec.Key) && g.observesHandOffs(rec.Key) &&
			(cardsPending(task.State, terminal) || handedOff(task.State, foldHandedOff(task))) {
			root, _ := rec.observedAs(active.TaskID)
			rec.markCardsPending(root)
		}
		// Under the chain's root, and not at all for a child: its result
		// is the wake's to digest, not the root's deliverable, and the
		// root's end comes from the wake below or, with no wake, from
		// observeChildEnd.
		g.observeEnded(rec, active.TaskID, task.State, source, finalMessageText(task))
		rec.MarkTerminalObserved(active.TaskID)
		g.terminalMark(rec, active.TaskID, task.State, terminal)
		healed, healedSource, healedTask, healedTerminal = true, source, task, terminal
	case noFirstEventPastGrace(active, isTaskNotFound(err), g.cfg.FirstEventGrace, time.Now()):
		g.log.Info("healing an active task with no first event inside the grace",
			"conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "addressee", addressee,
			"age", time.Since(active.SubmittedAt).Round(time.Second), "grace", g.cfg.FirstEventGrace)
		g.post(rec.Key, fmt.Sprintf(neverStartedNotice, active.TaskID, g.cfg.FirstEventGrace))
		// And tell the adapter, for the caller that is a program. The
		// notice above is the answer for a human; a program reading the
		// conversation would have to match its prose to learn that its
		// task was never taken, and the difference between that and a
		// failed answer decides whether a run is the agent's fault or
		// the install's. Nothing is published: as handleInbound's comment
		// says, age is not evidence.
		g.logTaskTerminal(rec, addressee, active.TaskID, lib.StateFailed, TerminalNeverStarted, "")
		g.observeEnded(rec, active.TaskID, lib.StateFailed, TerminalNeverStarted, "")
		g.applyTerminalMark(rec, active.TaskID, lib.StateFailed)
		healed, healedSource = true, TerminalNeverStarted
		// One thing is published, for a task submitted to an AgentProfile:
		// its stop record. The dispatcher may still hold the submission
		// queued (over a cap, or with no free worker), and would run it
		// later into a conversation that has moved on, or for a parent
		// that was told its child never started. The record drops it
		// there; a worker that had taken it would have produced a first
		// event. No cancel goes on .in, which nothing reads before a
		// worker takes the task.
		if ref, ok := rec.TaskRefFor(active.TaskID); ok {
			g.publishDispatchStop(ctx, ref)
		}
		// A pod that never started this task is not handed the next one:
		// it may yet run the abandoned task first, after the person has
		// moved on, or never run anything. Unmarked, the next turn retires
		// it and spawns fresh, as before reuse (reuseLivePod).
		if addressee == rec.BusSession && rec.PodName == rec.BusSession {
			rec.PodReuse = false
		}
	}
	if healed {
		// Notices held for the task's terminal (a delegation refusal)
		// follow the answer the heal just posted, as relayTerminal posts
		// them after the deliverable.
		g.mu.Lock()
		rs := g.relays[active.TaskID]
		g.mu.Unlock()
		if rs != nil {
			g.flushNotices(rec.Key, rs)
		}
		// A delegated child's route is retired here, as relayTerminal
		// retires it: its index is the liveness the one-live-child rule
		// reads (liveChild), so a healed child left indexed would refuse
		// every later delegation in the conversation until the reap. It is
		// also what keeps the wake below to one: a duplicate of the
		// terminal the heal found finds no route and is dropped, so it
		// neither posts nor wakes. A never-started child's late events are
		// dropped the same way. A human turn keeps its index, so its late
		// result still posts; MarkTerminalObserved on the record prevents
		// double-counting in metrics when the relay arrives.
		ref, known := rec.TaskRefFor(active.TaskID)
		child := known && ref.Role == taskRoleChild
		if child {
			g.retireTaskRoute(ctx, active.TaskID, active.CorrelationID)
		}
		unmarkOnSupervisorTerminal(rec, active.TaskID, healedSource)
		// The task's live message ends with the task, as relayTerminal
		// ends it: the terminal line for the state the heal found, or
		// failed for a task that never started, and no Stop control on it
		// (OutMessage.Stop). Without this the line read working, with a
		// Stop button on Google Chat, for a task that had ended.
		if active.StatusMsgID != "" {
			state := lib.StateFailed
			if healedTask != nil {
				state = healedTask.State
			}
			// The bare mark for a completed task on a backend that shows task
			// status itself, as the relay closes the line there; a session
			// turn's line there (fixedStatusLine) closes to the glyph alone,
			// beside the card or notice posted above, and to the reap's
			// lineNotStartedMark for a task that never started.
			fixed := g.fixedStatusLine(rec, active.TaskID)
			line := lineEndText(state, "", g.showsTaskStatus(rec.Key), fixed)
			if fixed && healedSource == TerminalNeverStarted {
				line = lineNotStartedMark
			}
			g.editLine(rec.Key, active.StatusMsgID, withLineNote(line, active.LineNote), "")
		}
		g.releaseEndedTask(ctx, rec, active)
		// The same rule as relayTerminal's, for the same terminal reaching
		// the record by the other route: an executor's end of the task is
		// activity, and the session-thread window opens at the answer (the
		// reap's opens at the last user message). Without this a
		// healed thread went quiet the moment its lost answer was posted.
		if healedSource == TerminalFromExecutor {
			now := time.Now().UTC()
			rec.LastActivity = now
			rec.LastTaskActivity = now
		}
		// A child's terminal found on the stream wakes the session as the
		// relay would have, with the same guards and text, after
		// the card, the end's announcement and the route's retirement. A
		// child that never started does not: the room has the never-started
		// notice, and there is no outcome to hand the session. The turn
		// that ran the heal then routes against the wake as its active task.
		// As the relay does: a task, a human turn or a child, that handed
		// the ask to cards leaves the answer, and its rating, to the card's
		// report (AnswerFeedbackTarget rates only such a chain).
		toCards := healedTask != nil &&
			(cardsPending(healedTask.State, healedTerminal) || handedOff(healedTask.State, foldHandedOff(healedTask)))
		if toCards {
			rec.markCardsAnswer(active.TaskID)
		}
		switch {
		case child && healedTask != nil:
			turns, result, reason := healedChildOutcome(healedTask)
			// A parent addressed to an AgentProfile waits open for this.
			if g.deliverChildResult(ctx, rec, ref, healedTask.State, result, reason) {
				break
			}
			// false: the heal's status card above carries no result text.
			if woken, why := g.wakeSession(ctx, rec, ref, healedTask.State, turns, result, reason, false, toCards); !woken {
				g.observeChildEnd(rec, ref, healedTask.State, healedSource, reason, why)
			}
		case child:
			if g.deliverChildResult(ctx, rec, ref, lib.StateFailed, "", childNeverStarted) {
				break
			}
			g.observeChildEnd(rec, ref, lib.StateFailed, TerminalNeverStarted, "", childNeverStarted)
		}
		// Write the release now, not at the end of the turn: a turn that
		// returns early — a cap refusal, on exactly the Delegate that
		// follows a wedge — would otherwise announce a release it never
		// wrote and announce it again on the next turn.
		if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
			g.log.Error("healed record write failed", "conversation", rec.Key, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		}
	}
}

// relayLagGrace is how long after a delegating turn's terminal reached the
// stream the heal leaves its delegate request to the relay
// (healActiveTask), timed from relayLagStart. It reuses FirstEventGrace
// (10 minutes by default): both bound how long the gateway waits on a
// delivery it expects before acting on the stream itself, and a relay that
// is that far behind on one conversation is as broken as an executor that
// has not started in that long. One knob, so an install that shortens one
// for a fast eval loop shortens both.
func (g *Gateway) relayLagGrace() time.Duration {
	return g.cfg.FirstEventGrace
}

// relayLagStart is when the relay-lag grace for a delegating turn's
// unrelayed terminal starts, by clocks the gateway trusts: the server's
// timestamp on the stream message that carried the terminal
// (lib.Client.TasksGetTerminal), never the envelope's own `ts`, which the
// session wrote and could set to anything. A stored time after now (a
// server clock ahead of this one) counts as now, so the grace cannot be
// stretched past its length. With no stored time, the start is the first
// time this gateway saw the turn in that state, kept on the task's relay
// state: the grace still runs, rather than reading as already over.
func (g *Gateway) relayLagStart(taskID string, storedAt, now time.Time) time.Time {
	if !storedAt.IsZero() {
		if storedAt.After(now) {
			return now
		}
		return storedAt
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	rs, ok := g.relays[taskID]
	if !ok {
		rs = &relayState{}
		g.relays[taskID] = rs
	}
	if rs.lagSeen.IsZero() {
		rs.lagSeen = now
	}
	return rs.lagSeen
}

// relayUnrelayedDelegation does for a delegating turn what the relay would
// have done with its two lost events, from the stream's fold: the delegate
// request through runFoldedDelegate - minting the child or refusing, every
// check applying - then the turn's terminal through relayTerminal, which
// gives the room, the rolling line and the observers what the relay would
// have (a turn that minted ends quietly; a
// refused one ends the root failed). Called under the session lock; the
// caller writes the record. A relay that delivers the two events late finds
// the request busy or stale and the terminal's route retired, so neither
// acts twice.
func (g *Gateway) relayUnrelayedDelegation(ctx context.Context, rec *SessionRecord, taskID, addressee string, task *lib.Task, terminalSubject string) {
	source := TerminalFromExecutor
	if lib.IsTaskSupervisorSubject(terminalSubject, addressee, taskID) {
		source = TerminalFromSupervisor
	}
	rs := g.relayFor(taskID)
	g.runFoldedDelegate(ctx, rec, rs, taskID, addressee, task)
	status := lib.StatusUpdate{TaskID: taskID, ContextID: task.ContextID,
		Status: lib.TaskStatus{State: task.State, Message: task.FinalMessage}, Final: true}
	// The heal has no delivery to hand back: a scheduled report's failed post
	// is its last (terminalTry zero).
	g.relayTerminal(ctx, rec, rs, taskID, status, source, terminalTry{})
}

// runFoldedDelegate runs the delegate request a task's fold carries, if any,
// through handleDelegateRequest, as applyArtifact would have run the event:
// for the relay's terminal and the heal, when the event's own delivery was
// lost. Marks it run on rs, so it runs once.
func (g *Gateway) runFoldedDelegate(ctx context.Context, rec *SessionRecord, rs *relayState, taskID, addressee string, task *lib.Task) {
	art := task.Artifact(lib.ArtifactDelegate)
	if art == nil {
		return
	}
	rs.sawDelegate = true
	g.log.Info("running a delegate request read from the stream", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)))
	g.handleDelegateRequest(ctx, rec, lib.TaskEventsSubject(addressee, taskID), taskID, art.Parts)
}

// healedChildOutcome is a healed child's turns, result and reason as
// relayTerminal hands them to wakeSession: the turn answers in turn order,
// the result artifact's text (the stand-in line for a completed task with
// none) and the terminal message.
func healedChildOutcome(task *lib.Task) (turns []string, result, reason string) {
	if art := task.Artifact(lib.ArtifactResult); art != nil {
		result = joinTextParts(art.Parts)
	}
	if result == "" && task.State == lib.StateCompleted {
		result = completedNonTextResult
	}
	return turnAnswers(task), result, finalMessageText(task)
}

// turnAnswers is the text of a replayed task's turn artifacts, ordered by
// the N in their artifact-<taskId>-turn-<N> ids; one without a readable N
// keeps its stream place after those with one.
func turnAnswers(task *lib.Task) []string {
	type turn struct {
		n    int
		text string
	}
	var turns []turn
	for _, a := range task.Artifacts {
		if a.Name != lib.ArtifactTurn {
			continue
		}
		n := math.MaxInt
		if i := strings.LastIndex(a.ArtifactID, "-turn-"); i >= 0 {
			if v, err := strconv.Atoi(a.ArtifactID[i+len("-turn-"):]); err == nil {
				n = v
			}
		}
		turns = append(turns, turn{n, joinTextParts(a.Parts)})
	}
	slices.SortStableFunc(turns, func(a, b turn) int { return cmp.Compare(a.n, b.n) })
	texts := make([]string, len(turns))
	for i, t := range turns {
		texts[i] = t.text
	}
	return texts
}

// probeConversation is the ConversationProbe the gateway offers a ProbeSink:
// the session record for one conversation and the state of one task's
// stream, as they stand. A pure read, as ConversationProbe requires:
// no lock, no heal, no post, no publish, no write. It does not take the
// session lock because it needs nothing the lock protects -- the KV read is
// atomic and the stream replay is its own snapshot -- and holding it would
// let a slow read delay the turn the caller is waiting on.
//
// Which task: the one taskID names when the caller gives one, else the
// record's active task. A caller names the task it is grading, and the
// record stops holding that task the moment the relay posts its terminal
// (relayTerminal clears ActiveTask) -- which is exactly when an eval
// harness assembles its record -- so a read of the active task alone
// answers a finished run with no stream at all. The record's task history
// still knows the addressee the task's subjects carried (AddresseeFor, the
// relay's own replay choice) and the stream is durable, so the named read
// is the same read the active one is. Active and the fields beside it
// describe the record's active task only when it is the task being read; a
// named task the record no longer holds reports Active false with zero
// SubmittedAt and Age, and its stream. A task the record never held, active
// or in its history, is not read at all: the door's token admits its holder
// to conversations, not to every task on a shared addressee, and an id that
// is not the record's is never formatted into a subject. A conversation with no record has
// had no turn, so no task of it was ever published: the empty state, not a
// read against the configured default addressee, which may be the
// RouteSession sentinel -- a route, never a subject.
func (g *Gateway) probeConversation(ctx context.Context, key, taskID string) (ConversationState, error) {
	state := g.baseConversationState()
	rec, err := g.reg.Get(ctx, key)
	if err != nil {
		return state, fmt.Errorf("session lookup: %w", err)
	}
	if rec == nil {
		return state, nil
	}
	return g.probeRecord(ctx, rec, taskID, state)
}

// baseConversationState is what every read of a conversation carries before
// the record is read.
func (g *Gateway) baseConversationState() ConversationState {
	state := ConversationState{
		Backend:    g.backend,
		InjectOnly: g.backend == injectBackend,
		Grace:      g.cfg.FirstEventGrace,
		Route:      "platform",
	}
	if g.cfg.DefaultAddressee == RouteSession {
		state.Route = RouteSession
	}
	return state
}

// probeRecord is probeConversation on a record already read: the one place a
// turn's state is settled (a chain's running task, the end announced for a
// child no wake followed, the hand-off rule, no events read as not started).
// The read route and the console transcript both answer through it (#9208),
// so neither can drift from the other.
func (g *Gateway) probeRecord(ctx context.Context, rec *SessionRecord, taskID string, state ConversationState) (ConversationState, error) {
	state.ContextID = rec.ContextID
	active := rec.ActiveTask
	if taskID == "" {
		if active == nil {
			return state, nil
		}
		taskID = active.TaskID
	}
	state.TaskID = taskID
	// A named task is read only when this conversation owns it: the active
	// task, or one in the record's own history. The door's token admits a
	// caller to conversations under its prefix, not to every task on the
	// addressee, and AddresseeFor's fallback for an unknown id is the
	// record's addressee - on a fixed-addressee install the same `platform`
	// every conversation shares - so an unowned id must never reach the
	// bus. It also keeps the query string off the subject builder: an id
	// that is not in the record is never formatted into a NATS subject, so
	// a wildcard is a miss, not a replay of the whole addressee. A task
	// older than the history cap reads as unknown, which is the price.
	var addressee string
	// chainEnd, for a settled chain whose last task is a child no wake
	// followed, is the root end the gateway announced for it; its zero
	// value is a chain whose end has not been announced yet.
	var chainEnd *ChainEnd
	// The stream read: taskID's own, except that a delegation chain's root
	// reads as the chain's running task while one runs - the root is the
	// one id a program holds (observedAs), and the root's own stream is a
	// turn that ended when it delegated.
	read := taskID
	if active != nil && active.TaskID != taskID {
		if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.rootID() == taskID {
			read = active.TaskID
		}
	}
	if ref, ok := rec.TaskRefFor(taskID); ok {
		state.Canceled = ref.Canceled
	}
	switch {
	case active != nil && active.TaskID == read:
		state.Active = true
		state.SubmittedAt = active.SubmittedAt
		state.Detached = active.Detached
		state.StatusMsgID = active.StatusMsgID
		if !active.SubmittedAt.IsZero() {
			state.Age = time.Since(active.SubmittedAt)
		}
		// Against the addressee the task's own subjects carried: after a
		// Delegate re-home rec.Addressee is not it (the relay's terminal
		// replay makes the same choice).
		addressee = rec.AddresseeFor(read)
	default:
		ref, owned := rec.TaskRefFor(taskID)
		if !owned {
			return state, nil
		}
		addressee = ref.Addressee
		// A settled chain: the root's own stream is the turn that handed
		// off ("delegated to platform"). Its end is the chain's last task's
		// - the wake that ended it, or the child no wake followed, whose
		// end is the one observeChildEnd announced (chainEnd, below).
		if last, ok := rec.chainLast(ref); ok {
			read, addressee = last.ID, last.Addressee
			if last.Role == taskRoleChild {
				chainEnd = last.ChainEnd
				if chainEnd == nil {
					chainEnd = &ChainEnd{} // not announced yet: running
				}
			}
		}
	}
	// The cancel on the task the read folds, too: a cancel naming a
	// delegating root while a child or a wake runs lands on that running
	// task (routeTurn), so the root's own entry doesn't carry it.
	if ref, ok := rec.TaskRefFor(read); ok && ref.Canceled {
		state.Canceled = true
	}
	task, terminalSubject, terr := g.client.TasksGetAttributed(ctx, addressee, read)
	// What the fold shows about a delegate request, for the hand-off rule
	// below; nil when the read found nothing to fold.
	var foldEvidence *delegateEvidence
	switch {
	case terr == nil:
		ev := delegateAbsent
		if task.Artifact(lib.ArtifactDelegate) != nil {
			ev = delegateSeen
		}
		foldEvidence = &ev
		state.ExecutorState = task.State
		state.Final = task.Final
		state.ReachedWorking = slices.Contains(task.StatusHistory, lib.StateWorking)
		// A chain task's terminal is never the root's end, and the stored
		// record can be a step behind the stream: the relay writes it once
		// per batch, after the batch's events. So a read in between can find
		// a child whose terminal is on the stream still active (its wake is
		// being started), or the delegating turn still active with its
		// delegate artifact and its own terminal on the stream before the
		// record names the child it minted. Either is reported as the chain
		// running, with nothing to adopt; the root's end reaches the caller
		// from the relay. The second shape also holds open a turn whose
		// delegation was refused, only until the relay writes the record
		// that releases it.
		_, ends := rec.observedAs(read)
		chainTask := (read != taskID && !ends) ||
			(state.Active && task.Artifact(lib.ArtifactDelegate) != nil)
		if chainTask && task.Final {
			state.ExecutorState, state.Final, state.ReachedWorking = lib.StateWorking, false, true
		}
		// The trace and the progress line as they stand, final or not: a
		// caller watching a running task reads what it has called so far.
		// Non-nil from here on even when empty, because "read and found
		// nothing" is a fact about the executor and nil is not.
		state.Activity = make([]json.RawMessage, 0)
		for _, p := range artifactParts(task, lib.ArtifactActivity) {
			if p.Kind == "data" && len(p.Data) != 0 {
				state.Activity = append(state.Activity, p.Data)
			}
		}
		state.Progress = lastTextPart(artifactParts(task, lib.ArtifactProgress))
		if state.Final {
			// The fold's terminal, with whose word it is: the events
			// subject is the executor's, the supervisor subject the
			// supervisor's. A caller grading an answer off this read takes
			// only the executor's; a supervisor terminal says an executor
			// died or never ran, which is the install's.
			state.TerminalSource = TerminalFromExecutor
			if lib.IsTaskSupervisorSubject(terminalSubject, addressee, read) {
				state.TerminalSource = TerminalFromSupervisor
			}
			if art := task.Artifact(lib.ArtifactResult); art != nil {
				state.Result = joinTextParts(art.Parts)
				if res, ok := cardStopResultOf(art.Parts); ok {
					if part, err := lib.CardStopPart(lib.CardStop{CardStopResult: res}); err == nil {
						state.CardStopText, state.CardStop = canceledCardStopText(res), &part
					}
				}
			}
			if task.FinalMessage != nil {
				state.Reason = joinTextParts(task.FinalMessage.Parts)
			}
		}
	case isTaskNotFound(terr):
		// No events at all: no executor has touched the task. Reported as
		// the empty state, which is the fact; whether the task's age makes
		// that "nobody took it" is the caller's to decide against Grace.
	default:
		// A transport failure cannot rule out events, so it is not "no
		// executor": the caller learns that the gateway could not look,
		// never that nothing is there.
		return state, fmt.Errorf("reading task %s on %s: %w", read, addressee, terr)
	}
	if chainUsageAsked(ctx) {
		readTask := task
		if terr != nil {
			readTask = nil
		}
		// terminalSubject is "" when the read found nothing (a transport
		// failure returned above).
		state.Usage, state.ChildUsage, state.UsagePartial, state.Children = g.chainUsage(ctx, rec, taskID, read, readTask, terminalSubject)
	}
	state.ChildAddressees = chainChildAddressees(rec, taskID)
	state.SessionPod = turnSessionPod(rec, taskID)
	state.ChildCount = chainChildCount(rec, taskID)
	// A session turn whose request minted no child: its own completed is
	// the hand-off line, and the observers were told the root failed with
	// the reason (observeEnded). Report the same, by the same rule, on a
	// copy of the record this read never writes.
	if chainEnd == nil && state.Final && foldEvidence != nil {
		g.settleHandOff(rec, read, *foldEvidence)
		if replaced, why, handOff := rec.handOffEnd(read, state.ExecutorState); handOff {
			state.ExecutorState, state.Result, state.Reason = replaced, "", why
		}
	}
	if chainEnd != nil {
		// The child's own stream is not the root's end: the wake that
		// would have digested it never ran. Report what the observers
		// were told, or running until they are.
		state.Final, state.Result = chainEnd.State != "", ""
		state.TerminalSource, state.Reason = chainEnd.Source, chainEnd.Reason
		if state.Final {
			state.ExecutorState = chainEnd.State
		} else if state.ExecutorState != "" {
			state.ExecutorState = lib.StateWorking
		}
	}
	return state, nil
}

// chainUsage is what taskID's turns cost, from the usage artifact's parts
// summed (lib.UsageTotal) per tier. front is the front door's own turns:
// taskID's stream and, when taskID is a delegation chain's root, every wake
// that continued it. children is the chain's child tasks, the addressees the
// front door delegated to (the platform router that files the cards among
// them). Either is nil when none of its turns published usage. partial
// reports that a link's stream could not be read, so the sums leave out
// whatever that link cost. The stream the probe already folded (read,
// readTask, and the subject its terminal arrived on, readSubject; nil and ""
// when it found no events) is not read twice. kids is each
// child link as its stream reads (ConversationState.Children), from the same
// reads: empty when the chain minted no child, and nil only when taskID is
// not a chain's root (a child or wake read as itself has no children of its
// own here).
func (g *Gateway) chainUsage(ctx context.Context, rec *SessionRecord, taskID, read string, readTask *lib.Task, readSubject string) (front, children *lib.Usage, partial bool, kids []ChildState) {
	links := []TaskRef{{ID: taskID}}
	if ref, ok := rec.TaskRefFor(taskID); ok {
		links[0] = ref
		if ref.Role != taskRoleChild && ref.rootID() == taskID {
			kids = []ChildState{}
			for _, other := range rec.Tasks {
				if other.ID != taskID && other.rootID() == taskID {
					links = append(links, other)
				}
			}
		}
	}
	var frontTurns, childTurns []lib.Usage
	for i, link := range links {
		folded, subject := readTask, readSubject
		if link.ID != read {
			t, s, err := g.client.TasksGetAttributed(ctx, link.Addressee, link.ID)
			switch {
			case err == nil:
				folded, subject = t, s
			case isTaskNotFound(err):
				folded = nil
			default:
				partial = true
				if i > 0 && link.Role == taskRoleChild {
					kids = append(kids, ChildState{TaskID: link.ID, Addressee: link.Addressee, Unread: true})
				}
				continue
			}
		}
		if i > 0 && link.Role == taskRoleChild {
			kids = append(kids, childStateOf(link, folded, subject))
		}
		if folded == nil {
			continue
		}
		for _, p := range artifactParts(folded, lib.ArtifactUsage) {
			u, ok := lib.UsageOf(p)
			if !ok {
				continue
			}
			if i > 0 && link.Role == taskRoleChild {
				childTurns = append(childTurns, u)
			} else {
				frontTurns = append(frontTurns, u)
			}
		}
	}
	return usageSum(frontTurns), usageSum(childTurns), partial, kids
}

// childStateOf is a child link as its folded stream reads (ChildState):
// folded nil is a stream with no events yet. subject is the one its terminal
// arrived on, which says whose word the end is, as the root's read says it
// (TerminalSource).
func childStateOf(link TaskRef, folded *lib.Task, subject string) ChildState {
	kid := ChildState{TaskID: link.ID, Addressee: link.Addressee}
	if folded == nil {
		return kid
	}
	kid.State, kid.Final = folded.State, folded.Final
	if folded.Final {
		kid.TerminalSource = TerminalFromExecutor
		if lib.IsTaskSupervisorSubject(subject, link.Addressee, link.ID) {
			kid.TerminalSource = TerminalFromSupervisor
		}
	}
	if art := folded.Artifact(lib.ArtifactResult); art != nil {
		kid.Result = joinTextParts(art.Parts)
	}
	if folded.FinalMessage != nil {
		kid.Reason = joinTextParts(folded.FinalMessage.Parts)
	}
	if folded.State == lib.StateInputRequired && folded.AskMessage != nil {
		kid.Question = joinTextParts(folded.AskMessage.Parts)
	}
	return kid
}

// chainChildAddressees is whom the delegation chain rooted at taskID's root
// delegated to: the addressee each child task was minted for (the profile the
// delegation resolved to, which for a cluster target may be a pinned
// profile's own name, or platform), once each, in the record's order, which is the order
// they were delegated. Empty, not nil, when the chain delegated nothing, so
// the wire tells "none" from "unknown"; nil only when taskID is unknown.
// turnSessionPod is the session pod that ran taskID, a task rec owns: the
// record's pod when the turn's latest front-door task was published to it,
// "" when it went elsewhere (the platform, or a pod the conversation has
// since replaced), and nil for a task rec doesn't own, so a read never yields
// a pod for another conversation's task (#7653).
//
// A delegation chain's root is read for the whole turn, and its wake can run
// on a fresh pod when it can't reuse the live one (startWake,
// freshIncarnation): the root stays addressed to the old pod. So for a root
// the front-door task is its chain's last wake when there is one, as the
// probe's own stream read follows the chain (chainLast); a child never runs
// on the session pod, and is compared as itself.
func turnSessionPod(rec *SessionRecord, taskID string) *string {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		return nil
	}
	front := ref
	if ref.rootID() == ref.ID {
		for _, t := range rec.Tasks {
			if t.Role == taskRoleWake && t.rootID() == ref.ID {
				front = t
			}
		}
	}
	pod := ""
	if rec.PodName != "" && front.Addressee == rec.PodName {
		pod = rec.PodName
	}
	return &pod
}

func chainChildAddressees(rec *SessionRecord, taskID string) []string {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		return nil
	}
	root := ref.rootID()
	out := []string{}
	for _, t := range rec.Tasks {
		if t.Role != taskRoleChild || t.rootID() != root || t.Addressee == "" || slices.Contains(out, t.Addressee) {
			continue
		}
		out = append(out, t.Addressee)
	}
	return out
}

// chainChildCount is how many child tasks the delegation chain rooted at
// taskID's root minted: every delegation, so two to the same addressee count
// two where chainChildAddressees names it once. A child minted without an
// addressee still counts, since it is a delegation whomever it went to. Zero
// when the chain delegated nothing; nil only when taskID is unknown, so the
// wire tells "none" from "unknown" as the addressees do. It counts the
// children the record still holds: a long-lived conversation whose history
// trim (trimHistory) dropped old child entries under a live root counts
// fewer, which a fresh bench conversation never reaches.
func chainChildCount(rec *SessionRecord, taskID string) *int {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		return nil
	}
	root := ref.rootID()
	n := 0
	for _, t := range rec.Tasks {
		if t.Role == taskRoleChild && t.rootID() == root {
			n++
		}
	}
	return &n
}

// usageSum is turns folded by lib.UsageTotal, or nil when there are none.
func usageSum(turns []lib.Usage) *lib.Usage {
	if len(turns) == 0 {
		return nil
	}
	total := lib.UsageTotal(turns)
	return &total
}

// retireIncarnation deletes the record's lingering session pod before a
// successor is minted or the route is left. Delete rather than just untrack:
// once PodName clears, reap can never find the pod again, and the sweep takes
// a live pod only when it is a reused one its record no longer names
// (sweepUntracked) - a wedged Running one-task pod would hold its bus
// credential until its deadline. A detached task's supervisor terminal is owed BEFORE the delete
// (the one deletion rule in Session lifecycle); false means that terminal
// could not be published, a post has said so, and nothing was touched.
// Spawner-nil is the W4-rollback shape: the record names a pod nothing can
// manage, so the binding is cleared and the path degrades as it always did.
func (g *Gateway) retireIncarnation(ctx context.Context, rec *SessionRecord, why, refusal string) bool {
	if rec.PodName == "" {
		return true
	}
	if !g.closeDetachedBeforeDelete(ctx, rec) {
		// An empty refusal leaves the saying to the caller (startFresh edits
		// its prompt line instead).
		if refusal != "" {
			g.post(rec.Key, refusal)
		}
		return false
	}
	if g.spawner != nil {
		if err := g.spawner.Delete(ctx, rec.PodName); err != nil {
			g.log.Warn(why+": incarnation delete failed; pod may linger", "pod", rec.PodName, "err", err)
		}
		g.kickCapQueue()
	}
	rec.PodName = ""
	return true
}

// freshIncarnation retires the previous session pod, if any, and mints the
// next incarnation's name as the record's addressee. It is the path for a
// conversation whose pod cannot take the next task (reuseLivePod): none is
// live, it was spawned to serve one task only, or a stopped task is still
// finishing on it. Publishing toward such a pod wedges the conversation (S9
// review finding), so it is retired the way Delegate does: supervisor
// terminal for a detached task first, then the delete, then the successor.
// The cap holds here too, or Delegate refusals just push the flood one
// affordance over.
//
// False means the turn was refused - at the cap, or because the previous
// task could not be closed on the bus - and a post has already said so.
// Nothing below the last refusal has run, so the caller returns without a
// Put and whatever it set in memory beforehand never persists.
func (g *Gateway) freshIncarnation(ctx context.Context, rec *SessionRecord) bool {
	if g.refuseAtSessionCap(ctx, rec, rec.PodName != "") {
		return false
	}
	if !g.retireIncarnation(ctx, rec, "session route", retireRefusalNotStarted) {
		return false
	}
	// A new conversation's first turn may be handed a warm pod instead of a
	// fresh name (warm_pool.go); everything else mints, as before.
	g.claimOrMint(ctx, rec)
	return true
}

// sessionCommand resolves the first of the two slash commands the gateway
// owns (the other, a bare /feedback, is answered inline in routeTurn; a
// typed /sethome on Slack never reaches the gateway, the Slack adapter
// answers it):
// "/session" marks the conversation session-routed, "/session <text>" marks
// it and runs <text> as the first turn, "/session off" releases the
// incarnation and re-homes to the default addressee. Deterministic, like
// every other affordance here; it names a route, not a handle, and it is
// resolved before status, stop and steer (spec-chatops-gateway, "Sessions by
// default"). It reports whether the record is to be written back: true for
// every answered turn, including the informational replies (a turn is a turn,
// and the idle clock moves as it does for "nothing is running"); false only
// when the turn was refused part-way (the cap, or a previous task that could
// not be closed) and the in-memory route change must not persist.
func (g *Gateway) sessionCommand(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend, rest, principal string, authority Authority) bool {
	off := chattext.IsSessionOff(rest)
	// The way back is answered even with no spawner: a record left
	// session-routed after A2A_SPAWN_SESSIONS was disarmed (the W4-rollback
	// shape) would otherwise publish every ask to an addressee nothing
	// serves, with no user-reachable way out. retireIncarnation tolerates a
	// nil spawner; only the on-forms need one.
	if g.spawner == nil && !(off && rec.SessionRouted) {
		g.post(rec.Key, "🤷 sessions are not enabled on this install")
		return true
	}
	if g.cfg.DefaultAddressee == RouteSession {
		// Post-flip: every conversation is a session already.
		if off {
			g.post(rec.Key, "ℹ️ sessions are the default on this install; there is nothing to turn off")
		} else {
			g.post(rec.Key, "ℹ️ this conversation is already a session")
		}
		return true
	}
	running := rec.ActiveTask != nil && !rec.ActiveTask.Detached
	if off {
		// A top-level message in a Slack or Google Chat DM roots a
		// conversation of its own, so a top-level /session off cannot reach
		// the thread the user routed.
		// Say where it goes instead of answering for the fresh conversation.
		if msg.TopLevel && !rec.SessionRouted {
			g.post(rec.Key, topLevelSessionOffNotice)
			return true
		}
		if !rec.SessionRouted {
			g.post(rec.Key, "ℹ️ not on the session route; nothing to turn off")
			return true
		}
		if running && rec.AddressedToOwnSession() {
			// The refusal protects a running SESSION task's pod: retiring it
			// would delete the pod out from under the task. A platform task
			// running on a record that was marked mid-task has no pod to
			// lose and keeps its addressee, so the way back goes through.
			g.post(rec.Key, "⚠️ a session task is still running — `stop` it first, then `/session off`")
			return true
		}
		if !g.retireIncarnation(ctx, rec, "session off", retireRefusalStillOn) {
			return false
		}
		rec.SessionRouted = false
		rec.Profile = ""
		rec.BusSession = ""
		rec.Addressee = g.cfg.DefaultAddressee
		// An open "/new" prompt answers only on the session route, so it is
		// closed with it, its buttons taken off (closeFresh).
		g.closeFresh(rec, noticeFreshRouteOff)
		g.log.Info("session route off", "conversation", rec.Key, "addressee", rec.Addressee)
		g.post(rec.Key, "↩️ session route off — back to `"+g.cfg.DefaultAddressee+"`")
		return true
	}
	if rec.SessionRouted && rest == "" {
		g.post(rec.Key, "ℹ️ already on the session route")
		return true
	}
	if chattext.IsStop(rest) {
		// "/session stop" is almost certainly the way back misspelled. It
		// must never become a task whose text reads "stop" - the same rule
		// the stopping case below enforces for a bare "stop".
		g.post(rec.Key, "ℹ️ to leave the session route say `/session off`; to stop a running task say `stop`")
		return true
	}
	rec.SessionRouted = true
	if rec.Profile == "" {
		rec.Profile = sessionProfile
	}
	g.log.Info("session route on", "conversation", rec.Key, "firstTurn", rest != "", "taskRunning", running)
	fanOutRunning := running && rec.fanOutPending(rec.ActiveTask.TaskID)
	switch {
	case rest == "" && fanOutRunning:
		// A message while the batch runs is refused, not a steer, so the
		// running-task promise below would be false.
		parent, _ := rec.TaskRefFor(rec.ActiveTask.TaskID)
		g.post(rec.Key, fmt.Sprintf(noticeSessionOnDuringFanOut, rec.batchLeft(parent), g.cfg.DefaultAddressee))
		return true
	case rest == "" && running:
		// Truthful about the order: the next message steers the running
		// task (the steer case below), so it is the one after the task
		// ends that opens the pod.
		g.post(rec.Key, "🧵 session route on — the running task finishes first; the message after it opens a session pod; `/session off` returns to `"+g.cfg.DefaultAddressee+"`")
		return true
	case rest == "":
		g.post(rec.Key, sessionOnAck(backend, rec.Kind, conversationIsOwnThread(backend, rec.Key), g.cfg.DefaultAddressee))
		return true
	case fanOutRunning && rec.AddressedToOwnSession():
		// The steer case's text during a batch: refused as a plain message
		// is (routeTurn), never steered into the parent's ended turn.
		parent, _ := rec.TaskRefFor(rec.ActiveTask.TaskID)
		g.refuseFanOutSteer(rec, parent)
		return true
	case running && rec.AddressedToOwnSession():
		// Already on the route with its own task running: the text is what
		// a plain message would have been, a steer into that task.
		msg = wordsAfter(msg, rest)
		g.steerTask(ctx, rec, msg, backend, authority)
		return true
	case running:
		g.post(rec.Key, "🧵 session route on — a task is still running, so that message was not sent; send it again when the task finishes")
		return true
	}
	msg = wordsAfter(msg, rest)
	if !g.nextIncarnation(ctx, rec, g.sessionTurnGateFor(rec, msg, backend)) {
		return false
	}
	g.setAsideFresh(rec)
	g.startTask(ctx, rec, msg, backend, principal, authority, nil)
	return true
}

// sessionTurnGate is what a person's own session turn from one message is
// checked against, by tier, before the route moves: whether it may reuse
// the live pod (podFits) and whether it is refused (refused).
type sessionTurnGate struct {
	g         *Gateway
	rec       *SessionRecord
	requester TaskRequester
}

func (g *Gateway) sessionTurnGateFor(rec *SessionRecord, msg InboundMessage, backend string) *sessionTurnGate {
	return &sessionTurnGate{g: g, rec: rec, requester: TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}}
}

// podFits is whether the turn may reuse the live pod at its tier
// (sessionPodTierFits).
func (s *sessionTurnGate) podFits() bool {
	return s.g.sessionPodTierFits(s.rec, s.requester)
}

// refused is the tier check the turn meets before the route moves
// (sessionTierRefusalAhead), given whether it is bound for a fresh pod:
// true, with the refusal posted and logged, refuses the turn.
func (s *sessionTurnGate) refused(fresh bool) bool {
	if s.g.spawner == nil {
		return false
	}
	notice := s.g.sessionTierRefusalAhead(s.rec, s.requester, fresh)
	if notice == "" {
		return false
	}
	s.g.log.Info("session turn refused: the thread's authors are at different tiers", "conversation", s.rec.Key, "freshPod", fresh)
	s.g.post(s.rec.Key, noticeTurnNotStarted+notice)
	return true
}

// topLevelSessionOffNotice answers a /session off typed at the top of a
// Slack or Google Chat DM, where it roots a fresh conversation rather than
// reaching the thread whose session the user means.
const topLevelSessionOffNotice = "ℹ️ `/session off` acts on the thread it's typed in — reply `/session off` in that question's thread"

// sessionOnAck is the reply to a bare /session. It promises what the backend
// will deliver: the Slack adapter forwards an unmentioned channel-thread
// reply only once the gateway has started a task in that thread, and a
// /session binding starts none, so in a Slack channel the next message needs
// the mention. A Slack or Google Chat DM carries every message, but each
// top-level DM is a conversation of its own, so the binding holds only for
// replies in the thread the /session was typed in. ownThread says the record
// is keyed by such a thread. A DM record with no thread (a Google Chat DM
// keyed by the whole space, a legacy Slack DM key) is the exception: every
// later message shares its key, so it gets the generic wording. The other
// backends route the next message on their own rules.
func sessionOnAck(backend, kind string, ownThread bool, defaultAddressee string) string {
	if kind == sessionKindDM && ownThread {
		return "🧵 session route on — reply in this thread to open a session pod; `/session off` returns to `" + defaultAddressee + "`"
	}
	if backend == slackBackend && kind != sessionKindDM {
		return "🧵 session route on — mention me in your next message to open a session pod (a Slack thread carries unmentioned replies only once a task has started); `/session off` returns to `" + defaultAddressee + "`"
	}
	return "🧵 session route on — your next message opens a session pod; `/session off` returns to `" + defaultAddressee + "`"
}

// conversationIsOwnThread reports a conversation key that names one thread:
// a Google Chat key with a thread, or a Slack key with a thread ts. A
// whole-space Google Chat key, the thread-less legacy Slack DM key, a key
// that does not parse and every other backend report false.
func conversationIsOwnThread(backend, conversation string) bool {
	switch backend {
	case gchatBackend:
		_, thread, ok := gchatSpaceThread(conversation)
		return ok && thread != ""
	case slackBackend:
		_, threadTS, ok := slackChannelThread(conversation)
		return ok && threadTS != ""
	case teamsBackend:
		// A channel thread carries its ;messageid= suffix. A bare channel id
		// names the whole channel, and a personal or group chat has no
		// threads: every message there shares one key, so the generic
		// wording (sessionOnAck) is the true one.
		id, ok := strings.CutPrefix(conversation, teamsKeyPrefix)
		return ok && strings.Contains(id, teamsThreadToken)
	}
	return false
}

// hasSession is the SessionLookup the gateway offers a SessionLookupSink:
// whether the gateway has started a task in the conversation and the
// session is not idle past the idle TTL, read from the registry and
// reported with nothing changed, plus the moment that answer stops being
// trustworthy. A pure read, as SessionLookup requires -- no lock, no heal,
// no post, no publish, no write.
//
// A record alone is not the answer. mintSession creates one for ANY verified
// turn before the text is dispatched, so a mapped user's "@bot stop" with
// nothing running, or an ask refused at the session cap, leaves a record
// behind and starts nothing; answering true on that would adopt the thread
// the way TaskStarted never did, and the two sources would disagree. A
// started task is what startTask writes -- ActiveTask while it runs, and a
// TaskRef in Tasks for the record's life -- so that is what this reads.
//
// Nor is a record with a past task the answer forever. A running task keeps
// the conversation a session however long it runs (reapOnce never touches a
// pod under one, and a thread whose task is still working must carry the
// "stop"). Running is the reap's own predicate -- an ActiveTask that is not
// Detached -- so this read and the reap share one definition of it: a task
// the user has stopped, whose terminal never arrived (cancelTask sets
// Detached and leaves ActiveTask in place), is not running here any more
// than it exempts the pod there. Otherwise the conversation is a session
// only while it has had activity within the idle TTL: LastTaskActivity is
// written by routeTurn on every turn and persisted, and the TTL is the same
// g.cfg.IdleTTL reapOnce reads. The record itself is not the bound --
// reapOnce deletes the pod and keeps the record, Tasks and all, and nothing
// else deletes it -- so a read keyed on the record's existence would answer
// true for any thread a task ever started in, for good. Activity is the
// bound; the record merely carries it.
//
// The until returned with a true is the registry's own bound, not the
// adapter's: for the idle case it is LastTaskActivity + IdleTTL, the instant the
// registry itself would start answering false, so a cache that expires on
// it cannot outlive the answer it was given (a message the gateway refuses,
// an unmapped sender's, moves nothing, and a cache stamped from its own
// clock would hold a true the registry had already withdrawn). For a
// running task there is no bound to hand over, so it is now + IdleTTL: the
// adapter asks again then, and a task still running is answered again.
//
// A conversation whose turn waits in the session-cap line is a session too,
// though nothing has started in it yet: its stop, its status ask and its
// later messages are what routeParked answers, and an adapter that dropped
// them as replies to a thread the gateway is not in would leave the person
// unable to reach their place in line. The line is memory, not the
// registry, so it is read first, under capMu alone, and its true comes with
// an until of now: the adapter asks again on the next reply, so a thread
// whose turn has left the line (stopped, refused, or started, when
// TaskStarted marks it anyway) carries no unmentioned reply on the line's
// word after that.
func (g *Gateway) hasSession(ctx context.Context, conversation string) (bool, time.Time, error) {
	if g.parkedAtCap(conversation) {
		return true, time.Now(), nil
	}
	rec, err := g.reg.Get(ctx, conversation)
	if err != nil || rec == nil {
		return false, time.Time{}, err
	}
	now := time.Now()
	if rec.ActiveTask != nil && !rec.ActiveTask.Detached {
		return true, now.Add(g.cfg.IdleTTL), nil
	}
	if len(rec.Tasks) > 0 {
		// The last TASK's activity, not the record's: LastActivity moves on
		// every verified turn, a "@bot stop" with nothing running included,
		// and a turn that starts nothing must not re-admit a thread whose
		// last task ended hours ago. LastTaskActivity moves only when a task
		// starts (startTask) or an executor ends a live one (relayTerminal).
		if until := rec.LastTaskActivity.Add(g.cfg.IdleTTL); now.Before(until) {
			return true, until, nil
		}
	}
	return false, time.Time{}, nil
}

// artifactParts is every part under one reserved artifact name, artifact by
// artifact in first-appearance order and each artifact's parts in arrival
// order (which is stream order for an executor that appends to one
// artifact id, as both executors do), across every artifact the fold holds under it -- not the first
// alone (Task.Artifact). The fold keys on artifactId when an update carries
// one, so an executor that gives each activity update its own id leaves the
// fold holding several artifacts named activity, and the trace is all of
// them; an executor that appends onto one id leaves one, and this reads the
// same.
func artifactParts(task *lib.Task, name string) []lib.Part {
	var parts []lib.Part
	for i := range task.Artifacts {
		if task.Artifacts[i].Name == name {
			parts = append(parts, task.Artifacts[i].Parts...)
		}
	}
	return parts
}

// showsTaskStatus reports whether the backend that owns conversation shows
// a task's status itself (StatusShower), and so wants no rolling line.
func (g *Gateway) showsTaskStatus(conversation string) bool {
	shower, ok := g.adapter.(StatusShower)
	return ok && shower.ShowsTaskStatus(conversation)
}

// tellRefusedPresser posts refusedPressNotice to the presser of msg alone,
// in conversation, where tellsRefusedPresser says so (stopgate.go), through
// the backend's private post (PrivatePoster). A post that fails is logged
// and nothing more: the press cancelled nothing either way, and the typed
// stop the notice names still works.
func (g *Gateway) tellRefusedPresser(conversation string, msg InboundMessage, backend string) {
	if !tellsRefusedPresser(msg, backend) {
		return
	}
	poster, ok := g.adapter.(PrivatePoster)
	if !ok {
		g.log.Warn("refused stop press: the adapter posts no private message", "backend", backend, "conversation", conversation)
		return
	}
	if err := poster.PostPrivate(conversation, msg.Viewer, refusedPressNotice); err != nil {
		g.log.Warn("refused stop press: the presser's notice was not posted", "backend", backend, "conversation", conversation, "err", err)
		return
	}
	g.log.Info("refused stop press: the presser was told privately", "backend", backend, "conversation", conversation)
}

// observeTaskStarted and observeTaskTerminal tell an adapter that implements
// TaskObserver about a task's two ends. Both are no-ops for an adapter that
// does not implement the interface -- Discord and gchat, for which a human
// reads the chat and the rendered text is the whole interface. The Slack
// adapter implements it for TaskStarted and TaskTerminal: a task starting in a thread is
// what makes that thread a session thread, and the adapter learns it here
// rather than inferring it from a mention it has not yet seen verified.
func (g *Gateway) observeTaskStarted(conversation, taskID string) {
	if observer, ok := g.adapter.(TaskObserver); ok {
		observer.TaskStarted(conversation, taskID)
	}
}

// observeTaskTerminal is also where the task-terminal counter counts
// (metrics.go), whatever the adapter: it is the funnel every terminal path
// ends in, once per path -- relayTerminal, the heal (stale terminal or never
// started), observeChildEnd, and the publish that never reached the bus -- so
// the failures the gateway itself declares are counted beside the executor's,
// and a terminal is counted as often as an adapter is told of it.
// A delegation chain is counted once under its root: observedAs keeps both
// the turn that delegated and its child from reaching observeTaskTerminal
// separately, and a session turn that asked to delegate but started no child
// is counted as failed (handOffEnd) even when the executor reported completed.
//
// A console conversation is told the same end as a terminal frame on .out
// (consoleFrame), so a console client learns each chain's end once, under
// the task its turn started, without reading TASKS.
func (g *Gateway) observeTaskTerminal(rec *SessionRecord, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	g.metrics.taskTerminal(state, source)
	// The task's pod is idle now, so the cap can evict it, or it is
	// exiting: a slot for the session-cap line, maybe.
	if g.spawner != nil {
		g.kickCapQueue()
	}
	// A console chain's mark is the console frame's (consoleFrame takes it);
	// any other conversation's goes to a HandOffObserver, the inject door,
	// ahead of the terminal it rides on, and is taken here once.
	if !isConsoleConversation(rec.Key) && g.observesHandOffs(rec.Key) && rec.takeCardsPending(taskID) {
		if observer, ok := g.adapter.(HandOffObserver); ok {
			observer.TaskHandedOff(rec.Key, taskID)
		}
	}
	if observer, ok := g.adapter.(TaskObserver); ok {
		observer.TaskTerminal(rec.Key, taskID, state, source, reason)
	}
	g.consoleFrame(rec, taskID, state, source, reason)
}

// observesHandOffs is whether conversation's backend is a HandOffObserver
// that takes the hand-off mark.
func (g *Gateway) observesHandOffs(conversation string) bool {
	observer, ok := g.adapter.(HandOffObserver)
	return ok && observer.ObservesHandOffs(conversation)
}

// consoleFrame publishes a console conversation's terminal frame for the end
// observeTaskTerminal was just told. A completed task's text is the
// deliverable observeTaskDelivered held for it, or the non-text stand-in;
// any other end's is the relay's notice. The relay posts its notices as it
// always has, so a frame that cannot go out costs the console client the end
// and costs the page nothing.
func (g *Gateway) consoleFrame(rec *SessionRecord, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	if !isConsoleConversation(rec.Key) {
		return
	}
	// The task's last step frame goes out before its end, and none after;
	// a canceled task's is dropped, as everything else it wrote is.
	g.closeConsoleSteps(taskID, state != lib.StateCanceled)
	delivered, ok := g.consoleResults.take(taskID)
	// The chain's mark is on its root's entry (TaskRef.CardsPending), taken
	// here once; the caller writes the record.
	cardsPending := rec.takeCardsPending(taskID)
	text := terminalNotice(state, reason)
	// An end the gateway declared itself carries no executor reason; its
	// frame says what the page's notice says rather than the bare line.
	if state == lib.StateFailed && reason == "" {
		switch source {
		case TerminalFromGateway:
			text = noticeBusUnreachable
		case TerminalNeverStarted:
			text = consoleNeverStartedText
		}
	}
	if state == lib.StateCompleted {
		text = completedNonTextResult
		if ok {
			text = delivered
		}
	}
	poster, isPoster := g.adapter.(TerminalPoster)
	if !isPoster {
		return
	}
	// A backend that takes no frames (errNoTerminalFrames, the test rig's
	// default) is told nothing, as MarkChanged is told nothing by one
	// without a mark; only a frame that failed to go out is logged.
	// The inbound frame the chain answers: the root's ask, as the gateway
	// recorded it from the frame it received (startTaskWith).
	root, _ := rec.TaskRefFor(taskID)
	if err := poster.PostTerminal(rec.Key, ConsoleTerminal{
		TaskID: taskID, Addressee: rec.AddresseeFor(taskID), State: state, Text: text,
		CardsPending: cardsPending && state == lib.StateCompleted,
		InReplyTo:    root.AskMessageID,
	}); err != nil && !errors.Is(err, errNoTerminalFrames) {
		g.log.Error("console terminal frame failed", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "err", err)
	}
}

// logTaskTerminal logs a task's terminal, at each place one is handled: the
// relay's, the heal's (a final the relay missed, a task no executor took)
// and the gateway's own for a submission that never reached the bus. The
// line is the outcome side of "ingress": the same keys, so one task's two
// ends join on task. It is logged by the task's own id, for every task
// that wrote an ingress line - a delegated child and a wake included - and
// not from observeTaskTerminal, which names a chain by its root and is
// called only for the task whose end is the chain's (observedAs). The one
// line under a task's id that is not that task's own terminal is a chain's
// wake-not-started end, logged under its root with its own source
// (observeChainEnd, terminalLogChainEnd).
// The addressee is the one the task was published to, which is what ingress
// logged; after a Delegate re-home rec.Addressee is not it, so each caller
// passes the one it holds. Chat already showed the user the reason; the log
// keeps its token (reasonToken), and for an executor's failed terminal a
// cause classified from its detail (terminalCause): fixed words and a status
// code only, never the executor's text. Without it a failure whose token
// says nothing on its own (a harness's API error reads "success", #7966)
// can only be explained from the task store, which a torn-down install
// doesn't keep.
//
// The state and reason are the ones the adapter and the read route report:
// a session turn whose delegate request minted no child ends failed with
// the delegation reason, not on its hand-off line's `completed`
// (SessionRecord.handOffEnd, the same guard observeEnded applies). The
// rewrite is here rather than at each caller so no path can log the raw
// end; it reads the record, so a caller logs after settleHandOff.
func (g *Gateway) logTaskTerminal(rec *SessionRecord, addressee, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	// Every terminal path logs the task's own end here, so this is where a
	// session turn's credential is ended too.
	g.publishSessionTurnEnd(rec, taskID)
	if replaced, why, handOff := rec.handOffEnd(taskID, state); handOff {
		state, reason = replaced, why
	}
	// The entry of the task, for the keys that the ingress line has too.
	ref, _ := rec.TaskRefFor(taskID)
	attrs := []any{
		lib.LogKeyTask, taskID,
		correlationAttr(ref.CorrelationID),
		"conversation", rec.Key,
		"addressee", addressee,
		"state", state,
		"source", source,
		"reason", reasonToken(reason),
	}
	if ref.Tier != "" {
		// A task that went to a profile: its entry's addressee is the profile.
		attrs = append(attrs, lib.LogKeyProfile, ref.Addressee, lib.LogKeyTier, ref.Tier)
	}
	if ref.TriggerOrigin != "" {
		// A trigger's run: the origin its entry recorded at submit, and the
		// trigger's name while the entry still says it.
		attrs = append(attrs, lib.LogKeyTriggerOrigin, ref.TriggerOrigin)
		if name := scheduledRunTriggerName(ref); name != "" {
			attrs = append(attrs, lib.LogKeyTrigger, name)
		}
	}
	if state == lib.StateFailed && source == TerminalFromExecutor {
		if c := terminalCause(reason); c != "" {
			attrs = append(attrs, "cause", c)
		}
	}
	g.log.Info("task terminal", attrs...)
}

// correlationAttr is the log attribute of the correlation id that the
// gateway holds for a task. Each line, each list of keys and values and
// each With logger of the gateway takes its correlationId through it, and
// none passes lib.LogKeyCorrelationID itself. The gateway may hold no id (a
// lookup that misses, an entry from before the id was recorded, a pod with
// no annotation): an empty id gives the empty attribute, which a slog
// handler leaves off the line, so a line never carries the key with no
// value. The attribute stands alone in a call or a list: it is one
// argument, not a key and a value.
func correlationAttr(id string) slog.Attr {
	if id == "" {
		return slog.Attr{}
	}
	return slog.String(lib.LogKeyCorrelationID, id)
}

// otherTaskAttr is the log attribute of the id of a task that is not the
// task of the line (logKeyOtherTask). As with correlationAttr, an empty id
// gives the empty attribute, which leaves the key off the line.
func otherTaskAttr(id string) slog.Attr {
	if id == "" {
		return slog.Attr{}
	}
	return slog.String(logKeyOtherTask, id)
}

// taskAttr is the log attribute of the task of the line (lib.LogKeyTask),
// for a place that holds the id only on a condition. As with
// correlationAttr, an empty id gives the empty attribute, which leaves the
// key off the line.
func taskAttr(id string) slog.Attr {
	if id == "" {
		return slog.Attr{}
	}
	return slog.String(lib.LogKeyTask, id)
}

// ratedAttr is taskAttr for the id that a rating names. Its key is
// ratedLogKey's: lib.LogKeyTask for a task, logKeyPost for a post the agent
// made on its own.
func ratedAttr(id string) slog.Attr {
	if id == "" {
		return slog.Attr{}
	}
	return slog.String(ratedLogKey(id), id)
}

// childLineTask is the task of a log line on a child's event: the child,
// or its parent when the line has no child task to name. A caller that
// has no child passes the empty entry, and a batch entry that never became
// a task has no id.
func childLineTask(child, parent TaskRef) TaskRef {
	if child.ID == "" {
		return parent
	}
	return child
}

var (
	// claudeAPIErrorStatus is Claude Code's API error result line with a
	// status code: "API Error: 529 ...".
	claudeAPIErrorStatus = regexp.MustCompile(`^API Error: ([1-5][0-9]{2})\b`)
	// genaiErrorStatus is a genai.APIError as core-models surfaces it in
	// core-agent's error detail: "Error 500, Message: ...".
	genaiErrorStatus = regexp.MustCompile(`\bError ([1-5][0-9]{2}), Message:`)
	// providerErrorTypes are the error type words a harness's API error may
	// carry (an Anthropic-format error event, a mid-stream one included,
	// names one and no status code). Only these reach a cause.
	providerErrorTypes = []string{"overloaded_error", "rate_limit_error", "api_error", "invalid_request_error",
		"authentication_error", "permission_error", "not_found_error", "request_too_large", "timeout_error"}
)

// terminalCause classifies a failed executor terminal's message into a short
// cause made only of fixed words and a status code, so the "task terminal"
// line can say why a task failed (#7966: a harness's API error reads
// "success" as its token) without copying executor text into a log CI
// collects as public. It reads two shapes:
//   - The token error_during_execution (core-agent's, and agy's) with its
//     error on the reason line: core-models' cut stream gives
//     "incomplete-stream" (core-models v0.17.0 and later),
//     a genai.APIError gives "api-error-<status>", and an expired
//     deadline or core-models' header timeout gives "timeout". So that a
//     late failure in a long turn names its kind (#7966), these come first:
//     "context-length" (a refusal of an over-long request), "max-tokens",
//     "empty-response" (llm.ErrEmptyResponse), "compaction" (ADK's
//     compaction failing mid-turn), "panic" (core-agent's recovered panic)
//     and "blocked" (a content finish reason, after the status code); a
//     failing connection gives "transport". The adapter collapses the
//     detail's whitespace and cuts it at 200 runes before it reaches the
//     reason line, so a marker that comes late in a long chain of wrapped
//     errors is cut off and reads "unknown". Otherwise the next shape is
//     tried, since Claude Code uses the token too.
//   - Claude Code (the worker adapter puts the result text after a
//     "partial output:" heading): if the first non-blank line after the
//     reason line starts "API Error", the cause is "api-error", then the
//     status code if one follows, then the known error type word that
//     comes first on the line; "Request timed out" and "Connection error"
//     give "api-error-timeout" and "api-error-connection".
//
// Anything else under error_during_execution (core-agent's token, which
// Claude Code also uses) gives "unknown" (#7966). A failed turn whose detail
// matches no shape here still says so: no cause at all would read the same
// as a line from before the cause existed. Any other token with no match
// gives no cause.
func terminalCause(message string) string {
	if c := knownTerminalCause(message); c != "" {
		return c
	}
	first, _, _ := strings.Cut(message, "\n")
	if reasonToken(first) == coreAgentFailedReason {
		return unknownTerminalCause
	}
	return ""
}

var (
	// contextLengthWords are the phrases a model API uses to refuse a
	// request longer than its context window (Gemini's 400, and the
	// OpenAI- and Anthropic-shaped servers core-models also speaks to).
	contextLengthWords = []string{"exceeds the maximum number of tokens", "input token count",
		"context length", "context_length_exceeded", "prompt is too long", "too many tokens"}
	// blockedFinishReason matches a Gemini finish reason that stops an
	// answer for its content, as core-models and core-agent name them, as a
	// whole word.
	blockedFinishReason = regexp.MustCompile(`\b(SAFETY|RECITATION|PROHIBITED_CONTENT|BLOCKLIST|SPII)\b`)
	// transportErrorWords are a connection failing under a model call.
	transportErrorWords = []string{"connection reset by peer", "unexpected EOF", "broken pipe",
		"TLS handshake timeout", "no such host", "connection refused", "http2: ", "i/o timeout"}
)

// containsAny is whether s contains one of words.
func containsAny(s string, words []string) bool {
	for _, w := range words {
		if strings.Contains(s, w) {
			return true
		}
	}
	return false
}

// unknownTerminalCause is terminalCause's answer for an error_during_execution
// detail that matches none of knownTerminalCause's shapes.
const unknownTerminalCause = "unknown"

// knownTerminalCause is terminalCause's classification of the shapes it
// knows, and "" for anything else.
func knownTerminalCause(message string) string {
	first, rest, _ := strings.Cut(message, "\n")
	if reasonToken(first) == coreAgentFailedReason {
		switch {
		case strings.Contains(first, "streamed answer ended before the model finished it"):
			return "incomplete-stream"
		// Before the status code: Gemini answers an over-long request with
		// a 400 whose message says so, and the bucket names more than the
		// code does.
		case containsAny(first, contextLengthWords):
			return "context-length"
		case strings.Contains(first, "MAX_TOKENS"):
			return "max-tokens"
		// llm.ErrEmptyResponse, which core-models' gemini dialect wraps.
		case strings.Contains(first, "model returned no usable content"):
			return "empty-response"
		// ADK's compaction.ErrCompaction, from a summary run mid-turn.
		case strings.Contains(first, "context compaction failed"):
			return "compaction"
		// core-agent's recovered panic in a turn.
		case strings.Contains(first, "panic in agent turn"):
			return "panic"
		case genaiErrorStatus.MatchString(first):
			return "api-error-" + genaiErrorStatus.FindStringSubmatch(first)[1]
		// After the status code: a 400's message may name a safety
		// setting, and the status says more than "blocked" would. Whole
		// words only, so a word that merely contains one doesn't count.
		case blockedFinishReason.MatchString(first):
			return "blocked"
		case strings.Contains(first, "context deadline exceeded"),
			strings.Contains(first, "no response headers within the header timeout"):
			return "timeout"
		case containsAny(first, transportErrorWords):
			return "transport"
		}
		// Claude Code also ends a turn with this token; its error, if any,
		// is after the heading as below.
	}
	for _, line := range strings.Split(rest, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || line == "partial output:" {
			continue
		}
		if !strings.HasPrefix(line, "API Error") {
			return ""
		}
		switch {
		case strings.HasPrefix(line, "API Error: Request timed out"):
			return "api-error-timeout"
		case strings.HasPrefix(line, "API Error: Connection error"):
			return "api-error-connection"
		}
		cause := "api-error"
		if m := claudeAPIErrorStatus.FindStringSubmatch(line); m != nil {
			cause += "-" + m[1]
		}
		at, kind := -1, ""
		for _, t := range providerErrorTypes {
			if i := strings.Index(line, t); i >= 0 && (at < 0 || i < at) {
				at, kind = i, t
			}
		}
		if kind != "" {
			cause += "-" + kind
		}
		return cause
	}
	return ""
}

// coreAgentFailedReason is the worker adapter's reason token for a core-agent
// turn that failed (driver_coreagent.go), whose detail follows on the same
// line.
const coreAgentFailedReason = "error_during_execution"

// observeDelivered, observeEnded and observeCancel are the three above as a
// task of the record is announced: under its chain's root, and only for the
// task whose end is the chain's (SessionRecord.observedAs). A program behind
// a door submitted one task, so a delegation it never asked for must not
// hand it a second task's start, an early "delegated to platform" as its
// answer, or the end of a task it never heard of.
// A session turn whose request minted no child delivers nothing: its answer
// is the hand-off line, not a result (SessionRecord.handOffEnd).
func (g *Gateway) observeDelivered(rec *SessionRecord, taskID, result string) {
	if _, _, handOff := rec.handOffEnd(taskID, lib.StateCompleted); handOff {
		return
	}
	if id, ends := rec.observedAs(taskID); ends {
		// The console's stash is taken by the observeTaskTerminal that
		// follows; a task whose terminal was already observed (the heal got
		// there first, and the relay's terminal arrives after) gets no
		// second one, so nothing is put that nothing would take.
		ref, known := rec.TaskRefFor(taskID)
		g.observeTaskDelivered(rec, id, result, !known || !ref.TerminalObserved)
	}
}

// A session turn whose request minted no child ends failed with the reason
// recorded, where its own terminal says completed (SessionRecord.handOffEnd).
func (g *Gateway) observeEnded(rec *SessionRecord, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	if id, ends := rec.observedAs(taskID); ends {
		if replaced, why, handOff := rec.handOffEnd(taskID, state); handOff {
			state, reason = replaced, why
		}
		g.observeTaskTerminal(rec, id, state, source, reason)
	}
}

func (g *Gateway) observeCancel(rec *SessionRecord, taskID string) {
	id, _ := rec.observedAs(taskID)
	g.observeCancelPublished(rec.Key, id)
}

// observeTaskDelivered hands a DeliverableObserver the completed task's
// result whole, before the relay posts it in chunks. See the interface.
func (g *Gateway) observeTaskDelivered(rec *SessionRecord, taskID, result string, stash bool) {
	if observer, ok := g.adapter.(DeliverableObserver); ok {
		observer.TaskDelivered(rec.Key, taskID, result)
	}
	if stash && isConsoleConversation(rec.Key) {
		g.consoleResults.put(taskID, result)
	}
}

// observeCardStop hands a CardStopObserver a canceled task's card-stop
// result, read from the result's cardStop part (the result form only). The
// gateway writes both halves itself: the text in its own wording
// (canceledCardStopText) and the part re-encoded from the parsed result
// (lib.CardStopPart), so none of the executor's text and no field the
// schema doesn't name reaches a door's caller: a canceled turn's partial
// answer, chunked into the same artifact, stays unrendered. A result with
// no such part hands over nothing. Announced under the chain's root, and
// only for the task whose end is the chain's, as observeDelivered.
func (g *Gateway) observeCardStop(rec *SessionRecord, taskID string, parts []lib.Part) {
	res, ok := cardStopResultOf(parts)
	if !ok {
		return
	}
	id, ends := rec.observedAs(taskID)
	if !ends {
		return
	}
	part, err := lib.CardStopPart(lib.CardStop{CardStopResult: res})
	if err != nil {
		return
	}
	if observer, ok := g.adapter.(CardStopObserver); ok {
		observer.TaskCardStop(rec.Key, id, canceledCardStopText(res), part)
	}
}

// canceledCardStopText is a canceled task's card-stop result as a door's
// caller reads it: "canceled; " and the gateway's own reply for the result
// (cardStopReply, titles cleaned as there).
func canceledCardStopText(r *lib.CardStopResult) string {
	return "canceled; " + cardStopReply(r, false)
}

// finalMessageText is the text of a folded task's terminal status message,
// which is where an executor writes `reason: <token>[ - detail]`. Empty when
// the terminal carried no message.
func finalMessageText(task *lib.Task) string {
	if task == nil || task.FinalMessage == nil {
		return ""
	}
	return joinTextParts(task.FinalMessage.Parts)
}

// observeTaskAccepted tells a TaskObserver that a task's submission reached
// the bus. Separate from observeTaskStarted because the two answer different
// questions and only the second is evidence an executor can ever see the ask.
func (g *Gateway) observeTaskAccepted(conversation, taskID string) {
	if observer, ok := g.adapter.(TaskObserver); ok {
		observer.TaskAccepted(conversation, taskID)
	}
}

// observeCancelPublished tells a TaskObserver that a cancel reached the bus.
// Only the publish is announced; see TaskObserver.CancelPublished for why the
// refusals are not.
func (g *Gateway) observeCancelPublished(conversation, taskID string) {
	if observer, ok := g.adapter.(TaskObserver); ok {
		observer.CancelPublished(conversation, taskID)
	}
}

// observeMessageDropped tells an InboundObserver that a message was dropped
// for an unverifiable sender. Called on every drop, not only on the ones the
// gateway posts a notice for. See InboundObserver.
func (g *Gateway) observeMessageDropped(conversation, authorID string) {
	if observer, ok := g.adapter.(InboundObserver); ok {
		observer.MessageDropped(conversation, authorID)
	}
}

// observeInboundVerified tells a VerifiedObserver whether a message passed
// sender verification. A shortcut's turn goes to a ShortcutVerifiedObserver
// when the adapter is one. See VerifiedObserver.
func (g *Gateway) observeInboundVerified(msg InboundMessage, verified bool) {
	if msg.Shortcut {
		shortcutVerified(g.adapter, msg, verified)
		return
	}
	if observer, ok := g.adapter.(VerifiedObserver); ok {
		observer.InboundVerified(msg.Conversation, msg.MessageID, verified)
	}
}

// isOptionClick reports whether msg is a click whose reply is a fixed option
// reply: an incident option's, the one reply that names its option by a
// letter alone and holds no other text (chattext.IsOptionReply).
func isOptionClick(msg InboundMessage) bool {
	return msg.Click && chattext.IsOptionReply(msg.Text)
}

// unreportedOptionClick reports whether msg is an option click whose turn
// would run on a session pod and carry no report: the conversation is on
// the session-pod route, or the turn this message opens would move it there
// (opensOnSessionRoute), and the gateway holds no report for the click
// (relayedReport). A click in a chat thread is looked up by the clicked
// message, in memory alone. A click through the inject door carries the root
// of its plant as its replyTo (clickedRoot) and is looked up by that root,
// in the plant cache alone. A turn with no report would carry the fixed
// option reply alone, and a session pod has no lookup for the report, so
// routeTurn refuses the click. On the platform route the click goes on: for
// a click in a chat thread, the executor's own lookup reads the report
// stored for the thread (a2a/docs/hermes-bridge.md).
func (g *Gateway) unreportedOptionClick(rec *SessionRecord, msg InboundMessage) bool {
	if !isOptionClick(msg) || !g.opensOnSessionRoute(rec) {
		return false
	}
	_, _, kept := g.relayedReport(rec, msg.ReplyTo, true, msg.Clicked)
	return !kept
}

// heldClickRefusal is the fixed line that refuses msg, or "" when msg goes
// on. It reads only an option click that carries the mark of a card held to
// its thread's newest report (InboundMessage.NewestOnly, which the adapter
// read from the clicked button); every other message, each click with no
// mark among them, gets "" with no store read. For a marked click the
// gateway asks where the report posted as the clicked message stands among
// the reports of the conversation (clickedStanding: memory first, then the
// thread's stored row):
//
//   - it is the newest: "" (the click goes on to the rule of each click);
//   - a newer report is in the thread: noticeOptionClickNewerReport;
//   - the click is tied to no report: noticeOptionClickCardUntied.
//
// The report that the turn of a click carries is not chosen here
// (relayedReport).
func (g *Gateway) heldClickRefusal(rec *SessionRecord, msg InboundMessage) string {
	if !msg.NewestOnly || !isOptionClick(msg) {
		return ""
	}
	switch g.reports.clickedStanding(rec.Key, msg.Clicked) {
	case standingNewest:
		return ""
	case standingOlder:
		return noticeOptionClickNewerReport
	default:
		return noticeOptionClickCardUntied
	}
}

// opensOnSessionRoute reports whether a plain turn that opens on rec runs on
// a session pod: rec is on the session-pod route, or it is a fixed-route
// record on an install whose default route is the session route, which
// routeTurn moves there as it opens the turn (the pre-flip upgrade).
func (g *Gateway) opensOnSessionRoute(rec *SessionRecord) bool {
	return rec.SessionRouted || (g.spawner != nil && g.cfg.DefaultAddressee == RouteSession)
}

// optionClickVerdict is the word a VerifiedObserver is owed on a verified
// option click, held back until the turn knows it: true once routeTurn is
// about to start the click's own turn or the turn takes a place in the
// session cap's line, false when the click was refused, by the cap too, or
// its turn ended before that. It is settled once, on the inbox worker.
type optionClickVerdict struct {
	g    *Gateway
	msg  InboundMessage
	told bool
}

// optionClickVerdictKey carries a turn's optionClickVerdict on its context.
type optionClickVerdictKey struct{}

// heldOptionClickVerdict is the verdict handleInbound holds back for msg,
// or nil when msg is not a verified option click and its word goes out at
// once. A click's retry from the session cap's line is not held: the click
// had its word when it took its place in the line (refuseAtSessionCap).
func (g *Gateway) heldOptionClickVerdict(msg InboundMessage, verified bool) *optionClickVerdict {
	if !verified || !isOptionClick(msg) || msg.capRetry != 0 {
		return nil
	}
	return &optionClickVerdict{g: g, msg: msg}
}

// settle tells the adapter whether the click goes on as a turn, the first
// time it is called; a nil verdict holds nothing back.
func (v *optionClickVerdict) settle(goesOn bool) {
	if v == nil || v.told {
		return
	}
	v.told = true
	v.g.observeInboundVerified(v.msg, goesOn)
}

func withOptionClickVerdict(ctx context.Context, v *optionClickVerdict) context.Context {
	if v == nil {
		return ctx
	}
	return context.WithValue(ctx, optionClickVerdictKey{}, v)
}

func optionClickVerdictFrom(ctx context.Context) *optionClickVerdict {
	v, _ := ctx.Value(optionClickVerdictKey{}).(*optionClickVerdict)
	return v
}

// observeTurnFinished tells an InboundObserver that a turn on a conversation
// has ended. Deferred in handleInbound, so an early return announces it too.
func (g *Gateway) observeTurnFinished(conversation string) {
	if observer, ok := g.adapter.(InboundObserver); ok {
		observer.TurnFinished(conversation)
	}
}

// mintSession is first contact with a conversation: contextId is minted
// here and never changes — the durable name of the conversation on the bus,
// across every pod incarnation. The mint is create-only (KV Create,
// compare-and-swap; the spec's MUST), so two replicas or a rehydrate racing
// first contact cannot fork the conversation's identity: the loser reads
// and adopts the winner's record before the contextId reaches any envelope.
func (g *Gateway) mintSession(ctx context.Context, msg InboundMessage) (*SessionRecord, error) {
	rec := &SessionRecord{
		Key:          msg.Conversation,
		ContextID:    "ctx-" + randHex(contextIDHexWidth),
		Addressee:    g.cfg.DefaultAddressee,
		Kind:         msg.Kind,
		LastActivity: time.Now().UTC(),
	}
	// The W4 switch: with spawning armed and the route set to "session",
	// the conversation gets its own executor. The bus session name is
	// minted per incarnation (spawn time), not here — reaping and
	// respawning changes the pod and the bus session name; contextId
	// persists (gateway design).
	if g.spawner != nil && rec.Addressee == RouteSession {
		rec.SessionRouted = true
		rec.Profile = "chat"
	}
	err := g.reg.Create(ctx, rec)
	if err == nil {
		// One session per conversation, counted on the create that won,
		// under the platform of the message that opened it; a door's
		// conversations are not chat and are not counted, as handleInbound
		// does not count their messages.
		if platform, ok := metricsPlatformLabel(g.backendFor(msg)); ok {
			g.metrics.sessionMinted(platform)
		}
		return rec, nil
	}
	if !errors.Is(err, ErrSessionExists) {
		return nil, err
	}
	winner, gerr := g.reg.Get(ctx, msg.Conversation)
	if gerr != nil {
		return nil, fmt.Errorf("lost the mint race but cannot read the winner: %w", gerr)
	}
	if winner == nil {
		return nil, errors.New("lost the mint race but no record for this conversation could be read")
	}
	return winner, nil
}

// isMaxBytes reports whether err represents a NATS JetStream max_bytes limit
// or storage capacity refusal (e.g. JSStorageResourcesExceededErr, ErrMaxBytesExceeded,
// or maximum bytes exceeded). It checks typed jetstream.APIError fields and the
// innermost unwrapped root error to ensure conversation keys (which may embed arbitrary
// digit sequences like Discord snowflakes) cannot trigger false positives.
func isMaxBytes(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, jetstream.ErrMaxBytesExceeded) {
		return true
	}
	var apiErr *jetstream.APIError
	if errors.As(err, &apiErr) {
		if apiErr.ErrorCode == jsErrCodeStorageResourcesExceeded {
			return true
		}
		desc := strings.ToLower(apiErr.Description)
		if strings.Contains(desc, maxBytesErrPattern) || strings.Contains(desc, maximumBytesErrPattern) {
			return true
		}
	}
	root := err
	for {
		if unwrapped := errors.Unwrap(root); unwrapped != nil {
			root = unwrapped
		} else {
			break
		}
	}
	msg := strings.ToLower(root.Error())
	return strings.Contains(msg, maxBytesErrPattern) || strings.Contains(msg, maximumBytesErrPattern)
}

// taskStart is what startTaskWith needs to open a turn, whoever asked for
// it: a human message (startTask), a child minted on a session turn's
// request, or the wake turn started on that child's terminal.
type taskStart struct {
	// Text is the turn's ask.
	Text string
	// ClientDeadline is InboundMessage.ConsoleDeadline: when the console
	// client stops waiting for this turn (#10021). Zero elsewhere.
	ClientDeadline time.Time
	// ReplyTo is InboundMessage's: the task whose report the turn answers,
	// put on the submission as a replyTo part. Empty on a turn the gateway
	// starts on its own.
	ReplyTo string
	// MessageID and Principal feed only the ingress log: the backend message
	// id the audit chain joins on, and the plaintext principal. A turn the
	// gateway starts on its own (a child, a wake) has no backend message.
	MessageID string
	Principal string
	// SubmissionKey is InboundMessage's, stamped on the task's history entry.
	SubmissionKey string
	// Click and Answer are InboundMessage's: the turn continues the
	// conversation's previous ask, whose message its chain marks. A click
	// names no message of its own; an answer with no earlier chain marks
	// itself.
	Click, Answer bool
	// Clicked is InboundMessage's: the message a click was made on, which in
	// a chat thread names the kept report the click's turn is under
	// (relayedReport).
	Clicked string
	// ArrivedAt is InboundMessage's: when the adapter received the turn, the
	// start of the first-ack time; zero where the adapter does not set it.
	ArrivedAt time.Time
	// Requester is stored on the history entry as given — backend and the
	// already-pseudonymized subject. startTask hashes a human's author id;
	// a child copies its parent turn's entry.
	Requester TaskRequester
	// Authority renders the envelope's authority block; its Attribution is
	// what the history entry keeps.
	Authority Authority
	// CorrelationID empty mints a fresh one, which is a human turn: the
	// originating user interaction. A child rides its parent's.
	CorrelationID string
	// ProfileChain goes onto a profile task's history entry (TaskRef):
	// the waiting profile tasks above it, set only by a profile parent's
	// child mint.
	ProfileChain []string
	// Scheduled goes onto the task's history entry (TaskRef.Scheduled): a
	// profile task's below a scheduled run, or a wake's continuing one.
	Scheduled bool
	// ScheduledRun is the user schedule the task's chain runs for, copied
	// from the parent's entry (TaskRef.ScheduledRun).
	ScheduledRun string
	// Role, ParentTaskID and Depth go onto the history entry as the
	// delegation chain; all zero for a human turn.
	Role         string
	ParentTaskID string
	Depth        int
	// LineNote suffixes the turn's rolling line for as long as it renders;
	// a child says it was delegated. Empty for a human turn.
	LineNote string
	// SteerAuthors and SteerAuthorsOverflow seed the entry's
	// (TaskRef.SteerAuthors): a child's are its parent's, a wake's its
	// parent's and its child's. Empty for a human turn.
	SteerAuthors         []TaskRequester
	SteerAuthorsOverflow bool
	// RootTaskID is the chain's root (TaskRef.RootTaskID): a child's is its
	// parent's, a wake's its child's. Empty for a human turn, which is its
	// own.
	RootTaskID string
	// Request is the entry's request copy (TaskRef.Request) for a wake: its
	// delegating turn's. A human turn's is its own Text; a child stores none.
	Request string
	// LinkParent appends the new task's id to the Children of the entry
	// ParentTaskID names, before the record is written: a child's link
	// reaches the KV in the same write as the child's own entry, so no
	// stored record holds the child without its parent's link (observedAs
	// and chainLast read the link). Set for a child only.
	LinkParent bool
	// Addressee, when set, is where the task goes instead of rec.Addressee,
	// which is left as it is: a batch child's (mintBatch). Empty for every
	// other task, which goes to rec.Addressee.
	Addressee string
	// KeepActive mints the task beside the conversation's active task
	// rather than in its place: rec.ActiveTask is left alone, and the
	// task's rolling line is kept on its own entry (TaskRef.StatusMsgID),
	// where the relay closes it on the task's terminal. Set for a batch
	// child only.
	KeepActive bool
	// BatchIndex and Target are a batch child's place in its batch, from 1,
	// and its parameters as the wake names them (TaskRef.BatchIndex). Set
	// for a child of a batch of two or more only.
	BatchIndex int
	Target     string
	// BatchRound is the delegation round a profile parent's child is minted
	// in (TaskRef.BatchRound), 0 for round one.
	BatchRound int
	// Route, when set, addresses the task to an AgentProfile: the grant is
	// minted against the resolved profile at the requester's tier with the
	// target in scope, and the submission goes on the profile's submission
	// subject with the parameters as a part (spec-profiles-dispatch.md,
	// "Addressing"). rec.Addressee is the resolved profile. Nil for every
	// task addressed to platform or a session.
	Route *profileRoute
	// ChangeRequested goes onto the entry and, for a profile task, onto
	// its submission (TaskParameters.ChangeRequested). True for a human
	// turn only when it arrived with IntentConfirm; a child or a wake
	// copies its chain's entry, never anything the session wrote.
	ChangeRequested bool
	// WakeDelegate goes onto a wake's entry (TaskRef.WakeDelegate). Set
	// only by startWake, from wakeMayDelegate.
	WakeDelegate bool
	// MemoryScope is the optional dev/eval-only per-invocation scope from
	// POST /inject (InboundMessage.MemoryScope), isolating eval repetitions
	// sharing one mapped eval author. Always empty on customer doors.
	MemoryScope string
}

// scheduledChild reports whether the task is delegated below a schedule: it
// has a parent task (ParentTaskID), and its chain runs below a built-in
// schedule's run or an event's (Scheduled) or a user schedule's
// (ScheduledRun). A schedule's own run is its chain's root and never one.
func (ts taskStart) scheduledChild() bool {
	return ts.ParentTaskID != "" && (ts.Scheduled || ts.ScheduledRun != "")
}

// childKeepsLine reports whether a task keeps its rolling line on a backend
// that shows task status itself (StatusShower): a single child delegated to
// an AgentProfile by a session turn (#6532). The backend's own status says
// the chain is running, but none of it carries a profile worker's progress:
// the plan rows come from the platform agent's notices, and the worker's
// working and progress events render only on a line. Without one the room
// sees "delegated to <profile>" and then nothing until the answer. A child
// to platform keeps the platform's own status; a batch child (KeepActive)
// is left as it is, since the relay doesn't edit its line yet; and a child
// of a profile task is left lineless, so the room never holds two live
// lines, its parent's and its own.
func childKeepsLine(rec *SessionRecord, ts taskStart) bool {
	if ts.Role != taskRoleChild || ts.Route == nil || ts.KeepActive {
		return false
	}
	parent, ok := rec.TaskRefFor(ts.ParentTaskID)
	return ok && parent.Tier == ""
}

// sessionTurnKeepsLine reports whether a task keeps its rolling line on a
// backend that shows task status itself (StatusShower): a top-level turn on
// the conversation's own session pod (ownSession), neither a child nor a
// wake (#10339). The backend's own status is all such a turn shows, and the
// session posts nothing until its turn ends: an opening turn that reads
// before it delegates left the room with no reply for most of a minute. A
// turn to the platform agent keeps the platform's own status, and a wake is
// left lineless: it follows a child whose line the room has just watched.
func sessionTurnKeepsLine(ts taskStart, ownSession bool) bool {
	return ownSession && ts.Role == "" && ts.Route == nil
}

// startTask opens a turn for a human message, and returns its task id once
// the submission is on the bus, "" otherwise (startTaskWith).
func (g *Gateway) startTask(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend, principal string, authority Authority, route *profileRoute) string {
	g.noteUnreadQuote(rec.Key, msg)
	taskID, _ := g.startTaskWith(ctx, rec, taskStart{
		Route:          route,
		Text:           agentText(msg),
		ReplyTo:        msg.ReplyTo,
		MessageID:      msg.MessageID,
		ClientDeadline: msg.ConsoleDeadline,
		SubmissionKey:  msg.SubmissionKey,
		Click:          msg.Click,
		Clicked:        msg.Clicked,
		Answer:         msg.Answer,
		ArrivedAt:      msg.ArrivedAt,
		Principal:      principal,
		Requester:      TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)},
		Authority:      authority,
		// A structured confirm action only: free text never sets it.
		ChangeRequested: msg.Intent == IntentConfirm,
		MemoryScope:     msg.MemoryScope,
	})
	return taskID
}

// startTaskWith mints the identifiers, publishes the submission, and posts
// the placeholder the relay will edit. It reports the task id and true once
// the submission is on the bus, and "" and false on every path that refused
// or failed before that.
func (g *Gateway) startTaskWith(ctx context.Context, rec *SessionRecord, ts taskStart) (string, bool) {
	taskID := "task-" + randHex(taskIDHexWidth)
	// The task's addressee: the record's, unless the caller names its own
	// and leaves the record's in place (a batch child).
	addressee := rec.Addressee
	if ts.Addressee != "" {
		addressee = ts.Addressee
	}
	ownSession := rec.BusSession != "" && addressee == rec.BusSession
	// A session thread runs at one tier once tiers have their own identities
	// (sessionTierRefusal). routeTurn refuses a plain turn before the route
	// moves; this holds every other way into a credentialed session turn to
	// the same rule, before anything is minted or published.
	if notice := g.sessionTierRefusal(rec, ts, ownSession); notice != "" {
		g.log.Info("session turn refused: the thread's authors are at different tiers", "conversation", rec.Key)
		g.post(rec.Key, noticeTurnNotStarted+notice)
		return "", false
	}
	// correlationId is minted here and nowhere else — the originating user
	// interaction (payload spec field rule). A turn opened on another
	// turn's behalf carries that turn's instead.
	correlationID := ts.CorrelationID
	if correlationID == "" {
		correlationID = "corr-" + randHex(correlationIDHexWidth)
	}

	// The ingress log is the plaintext join: backend message id against
	// correlationId, so the audit chain runs chat message -> correlationId ->
	// every hop -> change. Plaintext stays local; the bus gets pseudonyms.
	ingress := []any{
		correlationAttr(correlationID),
		lib.LogKeyTask, taskID,
		"backendMessageId", ts.MessageID,
		"principal", ts.Principal,
		"conversation", rec.Key,
		"addressee", addressee,
		// Whether a human's structured confirm asked for a change: the
		// audit record of what this task's submission may mint a permit for.
		"changeRequested", ts.ChangeRequested,
	}
	if ts.Route != nil {
		ingress = append(ingress, lib.LogKeyProfile, ts.Route.Profile, lib.LogKeyTier, string(ts.Route.Tier))
	}
	g.log.Info("ingress", ingress...)

	// The root capability, minted before anything is published. The
	// gateway allocates the taskId and the addressee in the same breath, so
	// the entry can name the principal that will serve the request before
	// that principal's credential exists — which is the property 09 §5 says
	// both delegate rules need and nothing in the design set provided.
	//
	// A mint that fails refuses the turn. The alternative is a submission
	// with no capability, which the executor refuses anyway, one round trip
	// and a pod later, with the reason in a different component's log.
	//
	// A profile task's run claims are worked out once, here, and go both
	// into its grant and onto its submission's authority block, which the
	// verifier holds equal both ways. Whatever block the caller handed in
	// is overwritten, so none is ever carried from another task.
	// A child's depth (#9355) is overwritten too, from the record's chain,
	// which the caller read off the parent's entry: never a value the block
	// or the submitting task brought.
	ts.Authority.Depth = submissionDepth(ts)
	// A script child's script (#8282) goes the same way, from the route
	// alone: the block gets the value the grant is minted with, and a block
	// handed in with another (a batch's shared one) is overwritten per task.
	ts.Authority.ChildScript = routeChildScript(ts.Route)
	claims := g.runClaimsFor(ts)
	ts.Authority.RunClaims = authorityRunClaims(claims)
	capRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)
	if err != nil {
		g.log.Error("capability mint failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "addressee", addressee, "err", err)
		// A profile task never goes without its grant, whatever the switch
		// says: the grant carries the tier and the target the dispatcher
		// admits it on.
		if ts.Route != nil {
			g.post(rec.Key, noticeProfileNoCapability)
			return "", false
		}
		if !g.cfg.CapabilityOptional {
			g.post(rec.Key, "⚠️ not started: could not mint this task's capability")
			return "", false
		}
		// The mixed-version window, and the only path that reaches an
		// executor with grants null. Loud: an install left here has the
		// control switched off on both sides at once.
		g.log.Warn("A2A_CAPABILITY_REQUIRED=false; sending this task with no capability",
			lib.LogKeyTask, taskID, correlationAttr(correlationID), "addressee", addressee)
		capRef = nil
	}
	// Below a user schedule's run (#5624), a profile task that would carry no
	// scheduledRun claim isn't started (checked after the mint, so nothing runs between
	// runClaimsFor and the mint but the block's rendering; its unused grant
	// is left to expire): the claim is the marker the broker's
	// scheduled-work rule reads, so a task that dropped it (the switch turned
	// off mid-run, or a requester that no longer validates) would run
	// unmarked. Refused, whatever the switch says.
	if ts.ScheduledRun != "" && ts.Route != nil && claims.ScheduledRun == nil {
		g.log.Error("a task below a user schedule's run would carry no scheduledRun claim; not started",
			lib.LogKeyTask, taskID, correlationAttr(correlationID), "addressee", addressee, "scheduledRun", ts.ScheduledRun)
		g.post(rec.Key, noticeProfileNoCapability)
		return "", false
	}

	// A turn for the conversation's own session pod carries the agents its
	// requester may delegate to, which the pod's delegate tool names. Per
	// turn, so a reused pod sees profiles as they come and go.
	// A wake the gateway didn't let delegate again runs without the tool, so
	// it carries none; one it did (WakeDelegate, #6861) carries the list a
	// human turn by its requester would, checked against the same authors,
	// without platform (delegateTargetsFor: a wake delegates only to a profile).
	var extra []lib.Part
	if ts.Route == nil && (ts.Role != taskRoleWake || ts.WakeDelegate) && ownSession {
		authors, unknown, approximate := delegateAuthors(rec, ts.Requester)
		// A wake carries its child's steer authors (startWake), which the
		// delegation checks (delegateEntryCheck) but the record's session set
		// doesn't hold yet, so the list is built for them too.
		for _, a := range ts.SteerAuthors {
			if !slices.Contains(authors, a) {
				authors = append(authors, a)
			}
		}
		unknown = unknown || ts.SteerAuthorsOverflow || len(authors) > sessionAuthorCap
		if unknown && approximate {
			// The record's people overflow the cap, but the pod's seeded set
			// (the primer's turns) may not: no list, so the tool falls back
			// to platform rather than being told there is no one. A wake
			// can't use that fallback (it delegates only to a profile), so
			// it is told there is no one instead.
			g.log.Info("delegate targets not attached: the record's people pass the author cap before the primer's turns are known", lib.LogKeyTask, taskID, correlationAttr(correlationID))
			extra = appendWakeNoTargets(extra, ts.Role)
		} else if part, err := lib.DelegateTargetsPart(g.delegateTargetsFor(ts.Role, ts.Requester, authors, unknown, g.profiles)); err != nil {
			g.log.Warn("delegate targets not attached; the session's delegate tool falls back to platform (a wake is told there is no one)", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
			extra = appendWakeNoTargets(extra, ts.Role)
		} else {
			extra = append(extra, part)
		}
	}
	// A person's own turn on the conversation's own session pod carries a
	// claims-only credential for the broker (#5624, Track 7) when every
	// condition holds (mintsSessionTurnCredential) and the mint succeeds
	// (sessionTurnCredential); otherwise it runs without one, as before.
	// A turn that qualifies is marked Interactive below whether or not the
	// mint succeeds, so the steer rule holds it to its requester's text
	// alone and doesn't vary with a transient failure (a cold pod, an
	// unreadable seed).
	credentialed := false
	var sessionCredential *SessionCredentialRef
	if g.credentialsSessionTurn(ts, ownSession) {
		credentialed = true
		if part, cred, ok := g.sessionTurnCredential(ctx, rec, ts, taskID, correlationID, addressee, time.Now()); ok {
			extra = append(extra, part)
			sessionCredential = &cred
		}
	}
	// The pod now holds this turn's state: stamp the tier it ran at, or,
	// with the switch off, clear the stamp (stampSessionTier), so the next
	// person's turn reuses the pod only at the same tier (sessionPodTierFits).
	// A wake continues the turn that delegated, at its tier, and keeps that
	// turn's stamp (startWake carries it to a fresh incarnation).
	if ownSession && (ts.Role != taskRoleWake || !g.cfg.TierIdentity) {
		g.stampSessionTier(rec, ts.Requester, credentialed)
	}
	// A qualifying turn whose pod is started after its submission had no pod
	// UID to bind (#7878). It carries the due marker instead, and its worker
	// asks for the credential once the pod runs
	// (handleSessionCredentialAsk). Only that case: a turn whose mint failed
	// for any other reason runs without one, as before.
	credentialDue := false
	if credentialed && sessionCredential == nil && sessionTurnCredentialPod(rec, addressee) == "" {
		extra = append(extra, lib.SessionTurnCredentialDuePart())
		credentialDue = true
	}
	// A profile task submitted on its own, neither a child nor a wake (no
	// via), of a profile whose card says it delegates, carries the profiles
	// it may delegate to and the width, which its worker's delegate tool
	// names (#6789): what the delegation will accept from it
	// (profileDelegateTargets). Every other profile submission is as it was.
	if ts.Route != nil && ts.Role == "" && ts.Authority.Via == nil {
		// The entry startTaskWith writes below, as far as the delegation's
		// checks read it.
		requester := ts.Requester
		parent := TaskRef{Addressee: addressee, CorrelationID: correlationID, Requester: &requester, Attribution: ts.Authority.Attribution(),
			Depth: ts.Depth, Tier: string(ts.Route.Tier), Scope: string(ts.Route.Scope), ProfileChain: ts.ProfileChain}
		parent.carrySteerAuthors(TaskRef{SteerAuthors: ts.SteerAuthors, SteerAuthorsOverflow: ts.SteerAuthorsOverflow})
		extra = append(extra, g.profileTargetsParts(rec, parent, taskID)...)
	}
	// A turn answering a report its client named carries the task that
	// filed it, so the executor can read the report stored for that turn.
	// One that is not a task id's shape is dropped here, the one check on
	// the way out, and the turn still starts: the report is a help to the
	// answer, not a condition of it.
	if ts.ReplyTo != "" {
		// The value is sender-chosen, so the line carries it bounded, as the
		// console door logs its other frame fields; the error quotes it whole.
		if part, err := lib.ReplyToPart(lib.ReplyTo{TaskID: ts.ReplyTo}); err != nil {
			g.log.Warn("replyTo dropped: not a task id; the turn runs without the report it answers",
				lib.LogKeyTask, taskID, correlationAttr(correlationID), "replyTo", truncateRunes(ts.ReplyTo, consoleMessageIDCap), "bytes", len(ts.ReplyTo))
		} else {
			extra = append(extra, part)
		}
	}
	// A human turn under a report the notify route posted carries that
	// report, on every route (pushedReports); the replyTo part above stays
	// its fallback. Every executor a human turn reaches ignores a data part
	// it does not know: the hermes-bridge (attachPushedReport) and the
	// a2a-worker (withPushedReport) frame this one ahead of the turn's text
	// (lib.FrameReport); the dispatcher reads taskParameters alone
	// (dispatch/admission.go).
	// A chat thread's kept reports are forgotten once this turn is on the
	// bus (below), not here: a publish that fails leaves them for the retry.
	// A session-routed thread's are not forgotten at all (relayedReport
	// returns no number): every opening typed turn there carries the newest,
	// and a click the report of its message.
	var threadReportRead uint64
	if ts.Role == "" {
		if report, seq, ok := g.relayedReport(rec, ts.ReplyTo, ts.Click, ts.Clicked); ok {
			if part, err := lib.PushedReportPart(report); err != nil {
				g.log.Warn("pushed report not attached; the turn runs without it", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
			} else {
				extra = append(extra, part)
				threadReportRead = seq
			}
		}
	}
	// A task to the project planner carries the project records its
	// question recalls, kept to those whose sources its asker could already
	// see (project_recall.go). Only a profile task the gateway holds a grant
	// for qualifies, and no child delegated below a schedule; every miss
	// attaches nothing.
	if ts.Route != nil {
		extra = append(extra, g.projectRecallParts(ctx, taskID, correlationID, ts.Route.Profile, ts.Route.Scope, ts.Route.Tier, ts.Text, capRef != nil, ts.scheduledChild())...)
		// A task to the profile the shared recall names carries the shared
		// decision records its question recalls (shared_recall.go), under the
		// same conditions, and never a task whose change was requested. A
		// schedule's own run starts at the trigger ingress, so no task here
		// is a run of an unattended-write schedule.
		extra = append(extra, g.sharedRecallParts(ctx, taskID, correlationID, ts.Route.Profile, ts.Text, capRef != nil, ts.scheduledChild(), ts.ChangeRequested, false)...)
	}
	// A script child delegated below a schedule's run carries the run's root
	// row's install settings (#10787): taken from the row the record names,
	// never from the parent, whose delegate request can carry no part.
	if ts.Route != nil && ts.Route.ChildScript != "" && ts.scheduledChild() {
		extra = append(extra, g.scheduleSettingsParts(rec, taskID, correlationID)...)
	}
	ownHumanTurn := ownSession && ts.Route == nil && ts.Role == ""
	injectEvalAttr := ownHumanTurn && g.injectEvalMemoryAllowed(ts)
	var injectMemPrincipal string
	if injectEvalAttr {
		injectMemPrincipal = g.userMemoryPrincipalFor(ts.Authority.Requester.Principal, ts.Principal, ts.MemoryScope, true)
	}
	memProj := sessionToolMemoryProjection{
		injectEvalAttributed:  injectEvalAttr,
		injectMemoryPrincipal: injectMemPrincipal,
	}
	if part, ok, err := g.sessionToolsPartForTurn(rec, ts, taskID, addressee, correlationID, ownSession, capRef, claims.Interactive || credentialed, sessionCredential, credentialDue, memProj); err != nil {
		g.log.Warn("session tools not attached; the turn runs without them", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
	} else if ok {
		extra = append(extra, part)
	}
	if ownHumanTurn && !ts.ChangeRequested {
		if part, ok := g.userMemoryRecallPart(ctx, rec, ts, ownSession, taskID, correlationID); ok {
			extra = append(extra, part)
		}
	}
	payload, err := submissionPayload(ts.Text, taskID, rec.ContextID, ts.Route, ts.ChangeRequested, extra...)
	if err != nil {
		g.log.Error("message payload build failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return "", false
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, rec.ContextID, correlationID, payload,
		lib.WithTo(lib.Party{Session: addressee}),
		lib.WithAuthority(ts.Authority.Render(capRef)))
	if err != nil {
		g.log.Error("envelope build failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return "", false
	}

	// Announced before the placeholder below, deliberately: an adapter that
	// has to correlate its caller's submission with a task (the inject
	// backend) then learns the id first and never has to decide whether a
	// post belongs to the task it just submitted. Announced after the two
	// build steps above and before the publish, so the only way to be told
	// about a task that never reaches the bus is the publish failure, which
	// announces its own terminal below. See TaskObserver. A child or a
	// wake is not announced at all: the observers know the chain by its
	// root (SessionRecord.observedAs), and a second start would replace
	// or displace the task the caller holds.
	if ts.Role == "" {
		g.observeTaskStarted(rec.Key, taskID)
	}

	// Placeholder first, so the rolling line exists before the first event
	// can arrive (the demo posts one while the pod cold-starts; same idea).
	// None on a backend that shows the task's status itself (StatusShower),
	// except for a task delegated to a profile (childKeepsLine) and a turn
	// on the conversation's own session pod (sessionTurnKeepsLine).
	showsStatus := g.showsTaskStatus(rec.Key)
	sessionLine := showsStatus && sessionTurnKeepsLine(ts, ownSession)
	statusMsgID, lineless := "", showsStatus && !childKeepsLine(rec, ts) && !sessionLine
	// A trigger's conversation has no chat backend: no placeholder there
	// (unpostableTrigger), for a child or a wake started on its record.
	if !lineless && !g.unpostableTrigger(rec.Key) {
		var err error
		statusMsgID, err = g.adapter.PostMessage(rec.Key, OutMessage{Text: withLineNote("⏳ submitted…", ts.LineNote), Stop: taskID, Profile: lineProfile(ts.Route), InReplyTo: topInReplyTo(ts), ParentTaskID: lineParent(ts)})
		if err != nil {
			g.log.Error("placeholder post failed", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		}
	}

	// A detached task this turn supersedes (a stop whose terminal has not
	// arrived, or never will) would keep its line as it was: the relay's
	// terminal edit finds the active task or a delegating parent, and after
	// this write the task is neither. Its line closes here, as the record
	// already counts the task (MarkCanceled), with no Stop control on it.
	if old := rec.ActiveTask; !ts.KeepActive && old != nil && old.Detached && old.StatusMsgID != "" {
		g.editLine(rec.Key, old.StatusMsgID, withLineNote(terminalLine(lib.StateCanceled, ""), old.LineNote), "")
	}
	// A detached task superseded here may never send its terminal: its ask
	// takes the canceled end's mark, so no reaction is left on it.
	if old := rec.ActiveTask; old != nil && old.Detached {
		g.applyTerminalMark(rec, old.TaskID, lib.StateCanceled)
	}
	// Register the task everywhere the relay looks BEFORE publishing: a fast
	// executor's submitted event must never race the mapping, because the
	// relay acks what it cannot route and the durable won't redeliver it.
	if !ts.KeepActive {
		rec.ActiveTask = &ActiveTask{TaskID: taskID, CorrelationID: correlationID, StatusMsgID: statusMsgID,
			Ask: truncateRunes(ts.Text, askCap), SubmittedAt: time.Now(), Capability: capRef, LineNote: ts.LineNote}
	}
	requester := ts.Requester
	ref := TaskRef{
		ID: taskID, Addressee: addressee, CorrelationID: correlationID, Capability: capRef,
		Requester:    &requester,
		Attribution:  ts.Authority.Attribution(),
		StartedAt:    time.Now().UTC(),
		Role:         ts.Role,
		ParentTaskID: ts.ParentTaskID,
		Depth:        ts.Depth,
		RootTaskID:   ts.RootTaskID,
		Request:      ts.Request,
		LineNote:     ts.LineNote,
		// What a child of this task inherits (handleDelegateRequest).
		ChangeRequested: ts.ChangeRequested,
		WakeDelegate:    ts.WakeDelegate,
		// The grant's own claim, from the block startTaskWith rendered it
		// onto, or a qualifying session turn's (with or without its
		// credential): only this task's, never inherited.
		Interactive: (ts.Authority.RunClaims != nil && ts.Authority.RunClaims.Interactive) || credentialed,
		// The credential the submission carries, whose end the turn's
		// terminal publishes (publishSessionTurnEnd).
		SessionCredential:     sessionCredential,
		SessionCredentialDue:  credentialDue,
		InjectEvalAttributed:  injectEvalAttr,
		InjectMemoryPrincipal: injectMemPrincipal,
	}
	if ref.RootTaskID == "" {
		ref.RootTaskID = taskID
	}
	if ts.ParentTaskID != "" {
		if owner, ok := interactiveOwner(rec, ts.ParentTaskID); ok {
			ref.InteractiveBelow = true
			if owner != nil {
				o := *owner
				ref.InteractiveOwner = &o
			}
		}
	}
	if ts.KeepActive {
		ref.StatusMsgID = statusMsgID
	}
	ref.BatchIndex, ref.Target, ref.BatchRound = ts.BatchIndex, ts.Target, ts.BatchRound
	ref.Lineless = lineless
	ref.SessionLine = sessionLine
	if ts.Role == "" {
		ref.Request = capAsk(strings.TrimSpace(ts.Text))
		// The message the chain's mark is drawn on (mark.go).
		ref.AskMessageID = ts.MessageID
		if !ts.ClientDeadline.IsZero() && ts.MessageID != "" {
			d := ts.ClientDeadline
			ref.ClientDeadline = &d
		}
		if ts.Click || ts.Answer {
			if ask, mark := rec.continuedAskMessage(); ask != "" {
				ref.AskMessageID, ref.Mark = ask, mark
			} else if ts.Click {
				ref.AskMessageID = ""
			}
		}
	}
	ref.carrySteerAuthors(TaskRef{SteerAuthors: ts.SteerAuthors, SteerAuthorsOverflow: ts.SteerAuthorsOverflow})
	if ts.Route != nil {
		ref.Tier = string(ts.Route.Tier)
		ref.Scope = string(ts.Route.Scope)
		ref.ProfileChain = ts.ProfileChain
	}
	// The schedule mark goes on whatever carries it: a profile task below a
	// scheduled run, and a wake continuing such a chain, which has no route
	// (startWake), so a delegation from it is refused as one below a schedule.
	ref.Scheduled = ts.Scheduled
	ref.ScheduledRun = ts.ScheduledRun
	if ts.SubmissionKey != "" && ref.rootID() == taskID {
		ref.SubmissionKey = ts.SubmissionKey
	}
	rec.Tasks = append(rec.Tasks, ref)
	if turn := consoleTurnEndFrom(ctx); turn != nil && ref.rootID() == taskID {
		turn.started = true
	}
	if ts.LinkParent {
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == ts.ParentTaskID {
				rec.Tasks[i].Children = append(rec.Tasks[i].Children, taskID)
			}
		}
	}
	// Text published to the conversation's own incarnation joins its author
	// set; a child to platform does not reach the incarnation.
	if ownSession {
		rec.addTurnToSession(requester, ref.SteerAuthors, ref.SteerAuthorsOverflow)
	}
	rec.LastTaskActivity = time.Now().UTC()
	held := sessionCredentialsHeld(rec)
	untrimmed := rec.Tasks
	trimmed := rec.trimHistory()
	trimmed = rec.keepUnpublished(untrimmed, trimmed, g.publishTrimmedSessionTurnEnds(held, untrimmed, trimmed, time.Now()))
	g.mu.Lock()
	g.taskSessions[taskID] = rec.Key
	g.relays[taskID] = &relayState{local: true}
	g.mu.Unlock()
	if err := g.reg.IndexTask(ctx, taskID, rec.Key); err != nil {
		g.log.Error("task index write failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
	}
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("session record write failed", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
	} else if isDoorSession(rec.Key) {
		// The door task entry, once the record lists the task: written
		// before, a term-start sweep reading between the two would take it
		// for an orphan. Only a chain's root, the one task the door knows
		// (doorVisible): a child or a wake would be an entry nothing reads.
		if ref.rootID() == taskID {
			if err := g.reg.IndexDoorTask(ctx, taskID, rec.Key); err != nil {
				g.log.Error("door task index write failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
			}
		}
		// The trimmed tasks left the record with this write, so their door
		// entries would lead nowhere: dropped now rather than on a read.
		for _, id := range trimmed {
			if err := g.reg.DropDoorTask(ctx, id); err != nil {
				g.log.Warn("door task index cleanup failed", lib.LogKeyTask, id, correlationAttr(correlationIn(untrimmed, id)), "err", err)
			}
		}
	}

	// PublishSeq rather than Publish: the sequence the server assigns is the
	// only thing that lets the session pod name THIS message as its
	// submission. Its `…in` subject collects every steer after it under one
	// per-subject cap, and past that cap a worker scanning the subject
	// cannot tell the evicted submission's replacement from the real thing
	// (lib.EnvOriginSeq).
	pubCtx := ctx
	var submitSpan trace.Span
	if ts.Route != nil {
		pubCtx, submitSpan = startSubmitSpan(ctx, env, ts.Route.Profile, string(ts.Route.Tier), ts.Route.Kind, nil)
	}
	originSeq, err := g.client.PublishSeq(pubCtx, submissionSubject(addressee, taskID, ts.Route), env)
	if submitSpan != nil {
		endSubmitSpan(submitSpan, err)
	}
	if err != nil {
		g.log.Error("task publish failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		switch {
		case sessionLine:
			// A session turn's line on a backend that shows task status
			// itself closes to the glyph, and the notice posts on its own,
			// so it notifies, as the turn's other ends do there; it posts
			// whether or not the line was.
			if statusMsgID != "" {
				g.editLine(rec.Key, statusMsgID, terminalGlyph(lib.StateFailed), "")
			}
			g.post(rec.Key, noticeBusUnreachable)
		case statusMsgID != "":
			_ = g.adapter.Edit(rec.Key, statusMsgID, noticeBusUnreachable)
		case lineless:
			// No line to put it on, and nothing else would say the ask
			// went nowhere.
			g.post(rec.Key, noticeBusUnreachable)
		}
		if !ts.KeepActive {
			rec.ActiveTask = nil
		}
		g.mu.Lock()
		delete(g.taskSessions, taskID)
		delete(g.relays, taskID)
		g.mu.Unlock()
		// The task was announced a moment ago and is now over before it
		// existed: nothing is on the bus, so no executor will ever publish
		// its terminal and no supervisor path will either. An observer told
		// about the start is owed the end, or it waits out its own deadline
		// for an answer that cannot come. Nothing is published here — this
		// is the gateway telling its own adapter, not a terminal on the
		// stream, which would be a claim about a task the stream has never
		// heard of. A child or a wake was never announced; its caller says
		// what the chain's root is owed (handleDelegateRequest leaves the
		// parent to end as itself, wakeSession ends the root). Every task
		// is logged, though: each wrote its ingress line above.
		g.logTaskTerminal(rec, addressee, taskID, lib.StateFailed, TerminalFromGateway, "")
		if ts.Role == "" {
			g.observeTaskTerminal(rec, taskID, lib.StateFailed, TerminalFromGateway, "")
			// Observed, and over: marked so, the at-limit count doesn't
			// take it for a request still waiting (profileOutstanding).
			rec.MarkTerminalObserved(taskID)
		}
		return "", false
	}
	if ts.Role == "" && !ts.ClientDeadline.IsZero() && ts.MessageID != "" {
		// On the bus: the chain can now outlive its console client (#10021).
		g.armConsoleDeadline(rec.Key, ts.MessageID, ts.ClientDeadline, ts.Authority)
	}
	if threadReportRead > 0 {
		// The turn under a report kept for the thread (the newest for a
		// typed turn, the clicked message's for a click) is on the bus: the
		// reports through the one it read are forgotten, older ones no turn
		// read included, so the next turn there is not under a report it
		// was not about; one kept since (during the publish, or after the
		// report a click read) stays, at the cap too.
		g.reports.forgetThrough(rec.Key, threadReportRead)
	}

	// The submission is on the subject now, which is the first moment
	// anything can be said to have been handed to an executor. An observer
	// told only about the start above would have to treat a task that never
	// reached the bus as one that did. See TaskObserver.TaskAccepted. Not
	// for a child or a wake, as above: a door waiting on an accept would
	// otherwise answer a later turn with an id it will never see end.
	if ts.Role == "" {
		g.observeTaskAccepted(rec.Key, taskID)
	}
	// A profile already running as many tasks as it takes says so on the
	// line, from a count that runs off this path (#8830).
	g.queueProfileFullCheck(rec, taskID)

	// Session-addressed routes get an incarnation; fixed addressees (the
	// Hermes-first "platform") have their own executor and spawn nothing.
	// A task addressed to the conversation's own bus session - the standing
	// session route or a one-shot Delegate - is what needs a pod.
	//
	// The publish above precedes this by more than convention: the pod is
	// told the submission's sequence, so the submission has to exist and
	// have one before the pod is created. The spec's ordering rule ("the pod
	// exists because the message is already durable") is now load-bearing
	// rather than an optimisation.
	if g.spawner != nil && ownSession {
		g.ensureSessionPod(ctx, rec, taskID, originSeq)
	}
	// The ask's reaction, drawn now rather than at the executor's first
	// heartbeat (mark.go, drawArrivalMark), after the pod is asked for so a
	// slow reactions call never delays it. A click or an answer continues an
	// earlier ask, whose mark is the executor's to redraw.
	if ts.Role == "" && !ts.Click && !ts.Answer {
		drawn, landed := g.drawArrivalMark(rec, taskID, ts.Text)
		if drawn && landed {
			// The ask's first receipt is on Slack: the reactions call succeeded.
			g.metrics.slackFirstAck(ts.ArrivedAt, time.Now())
		}
		if !drawn {
			return taskID, true
		}
		if err := g.reg.Put(ctx, rec); err != nil {
			g.log.Error("session record write failed", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		}
	}
	return taskID, true
}

// noticeSteerNotSent tells the room a steer did not reach the running task.
const noticeSteerNotSent = "⚠️ could not send that to the running task; it is still working on the original instruction"

// The steer acknowledgements, one per route (spec-chatops-gateway.md,
// "Gateway-authored posts"). The fixed-route wording is a product decision:
// the platform agent queues a follow-up and answers it next, and a
// refusal follows as its own notice on the stream, so this is the one place
// it is spelled.
const (
	ackSteerQueued  = "✏️ got it, I'll take that next"
	ackSteerSession = "✏️ steering sent — the worker picks it up at its next turn boundary if the task is still running"
)

// The relay's posts about follow-ups on the fixed route, from the
// executor's steer notices and from what the relay counted at the terminal.
const (
	noticeSteerNotTaken = "⚠️ not taken: %s. Send it again after the answer."
	noticeSteersUnrun   = "⚠️ %d queued follow-up(s) did not run before the task ended; send them again if they still matter"
	noticeSteerMissed   = "⚠️ %d follow-up(s) arrived as the task finished and were not taken; send them again"
)

// steerRefusalWhy words an executor's refusal reason token for the room.
// task-ended is absent on purpose: it is counted into noticeSteersUnrun at
// the terminal. no-resume is the bridge's cli executor refusing a follow-up
// as it arrives, since follow-ups run on the api executor only; it posts at
// once, like the others. capability is
// worded for both of its causes, because the bridge sends the one token for
// a refusal and for a verifier it could not reach.
var steerRefusalWhy = map[string]string{
	lib.SteerReasonQueueFull:  "the task has already taken as many follow-ups as it runs",
	lib.SteerReasonTaskEnding: "the task was already finishing",
	lib.SteerReasonNoText:     "it had no text",
	lib.SteerReasonCapability: "the task's capability check did not pass (refused, or the verifier could not be reached)",
	lib.SteerReasonNoResume:   "this agent's executor can't continue a session, so follow-ups run on the api executor only",
}

// ruleSteerChangeRequested names the refusal of a steer into a task that
// holds ChangeRequested (steerTask), and noticeSteerChangeRequested is what
// its conversation is told. ruleSteerNotRequester and noticeSteerNotRequester
// are the same for a steer into a task whose grant carries the interactive
// claim, or any task below such a turn, from someone other than that turn's
// requester. noticeSteerOwnerCleared replaces the latter once the ask bound has
// cleared who the requester was, when every steer is refused.
const (
	ruleSteerNotRequester      = "steer-not-requester"
	noticeSteerNotRequester    = "⚠️ not sent: the running task was asked for by someone else, and only they can add to it while it runs. Ask for what you need in a new message once it's done."
	noticeSteerOwnerCleared    = "⚠️ not sent: the running task has been going long enough that it no longer takes more input. Ask for what you need in a new message once it's done."
	ruleSteerChangeRequested   = "steer-change-requested"
	noticeSteerChangeRequested = "⚠️ not sent: the running task is making a confirmed change, and what it's asked to do can't change while it runs. Stop it, then send what you want as a new confirm."
)

// interactiveOwner reports whether taskID is, or sits below, a turn whose
// grant carries the interactive run claim, and if so whose turn it is: the
// task's own requester, the owner copied onto it when it was minted
// (TaskRef.InteractiveOwner), or its chain root's requester (nil when the
// entry records none, which refuses every steer).
func interactiveOwner(rec *SessionRecord, taskID string) (*TaskRequester, bool) {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		return nil, false
	}
	if ref.Interactive {
		return ref.Requester, true
	}
	if ref.InteractiveBelow || ref.InteractiveOwner != nil {
		return ref.InteractiveOwner, true
	}
	if ref.RootTaskID != "" && ref.RootTaskID != ref.ID {
		if root, ok := rec.TaskRefFor(ref.RootTaskID); ok && root.Interactive {
			return root.Requester, true
		}
	}
	return nil, false
}

// steerTask forwards a message that arrived while the task runs as a
// follow-up on the same taskId — injected, absorbed at the executor's next
// turn boundary (decided 8/24). It reuses the task's correlationId; the
// steer is attributed by its own envelope and authority block.
func (g *Gateway) steerTask(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend string, authority Authority) {
	active := rec.ActiveTask
	// The steer's author is written to the record before the steer is
	// published, as startTaskWith writes a turn's requester before its
	// submission: a crash between the two must not leave steer text in the
	// session with its author off the record, where a delegation would not
	// check them. A write that fails sends nothing (fail closed). The author
	// stays recorded if the publish then fails: a lost ack does not prove
	// the steer never arrived, and an author recorded for nothing costs at
	// most a refused delegation.
	author := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
	// A delegated child runs on the target's executor, which acts on a steer,
	// so its author is checked against the target's list as a
	// delegation's are (gke-labs#2531 item 5). Before the author is recorded
	// and before anything is published: a refused steer leaves no trace but
	// the audit line and the target-only notice.
	if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.Role == taskRoleChild {
		if rule := g.authorRefusal(rec.Addressee, author, ruleDelegationChildSteer); rule != "" {
			g.log.Warn("steer refused", "rule", rule, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key,
				"addressee", rec.Addressee, "steerBackend", author.Backend, "steerAuthor", author.Subject)
			g.post(rec.Key, fmt.Sprintf(noticeDelegationNotAllowed, rec.Addressee))
			return
		}
	}
	// A task that holds ChangeRequested was started by a person's
	// structured confirm and may write. A steer would change what it is
	// asked to do while it runs, and the gateway can't tell who on a door
	// sent it (the console's human and its MCP server share one author), so
	// no steer reaches it from any door: the requester stops the task and
	// confirms again (#5884). A confirm is already refused while a task
	// runs (noticeConfirmWhileRunning). Before the author is recorded, as
	// for the checks below.
	if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.ChangeRequested {
		g.log.Warn("steer refused", "rule", ruleSteerChangeRequested, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key,
			"steerBackend", author.Backend, "steerAuthor", author.Subject)
		g.post(rec.Key, noticeSteerChangeRequested)
		return
	}
	// A task whose grant carries the interactive claim is its requester's
	// own turn, and may do what only that person's turn may. A steer from
	// anyone else would put their text under that grant, so it is refused,
	// before the author is recorded, whatever their tier. The same holds for
	// a task below such a turn: its grant lacks the claim, but what it
	// reports goes back to the turn that holds it.
	if owner, ok := interactiveOwner(rec, active.TaskID); ok && (owner == nil || *owner != author) {
		g.log.Warn("steer refused", "rule", ruleSteerNotRequester, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key,
			"steerBackend", author.Backend, "steerAuthor", author.Subject, "ownerCleared", owner == nil)
		// Past AskTTL the ask bound has cleared who the requester was, so
		// even their own steer is refused; the notice says that rather than
		// naming someone else.
		if owner == nil {
			g.post(rec.Key, noticeSteerOwnerCleared)
		} else {
			g.post(rec.Key, noticeSteerNotRequester)
		}
		return
	}
	// A profile task's grant was minted once, at its authors' tier: a steer
	// from someone at another tier is refused, before the author is
	// recorded, rather than left to reach a task that runs at a tier its
	// author doesn't have (#3659, Tier 2c).
	if ref, ok := rec.TaskRefFor(active.TaskID); ok && ref.Tier != "" {
		if at := g.tierOf(author); string(at) != ref.Tier {
			g.log.Warn("steer refused", "rule", ruleSteerTier, lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key,
				"taskTier", ref.Tier, "steerTier", at, "steerBackend", author.Backend, "steerAuthor", author.Subject)
			g.post(rec.Key, fmt.Sprintf(noticeSteerTierDiffers, ref.Tier, at))
			return
		}
	}
	rec.recordSteerAuthor(active.TaskID, author)
	rec.SteeredSession = rec.BusSession
	if rec.AddressedToOwnSession() {
		rec.addSessionAuthor(author)
	}
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		g.log.Error("steer author record write failed; steer not sent", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "conversation", rec.Key, "err", err)
		g.post(rec.Key, noticeSteerNotSent)
		return
	}
	g.noteUnreadQuote(rec.Key, msg)
	// A steer carries no replyTo: the executor attaches a stored report on
	// an opening turn only, so a reply that names one while the turn still
	// runs is steered into it without the report.
	if msg.ReplyTo != "" {
		g.log.Warn("replyTo not carried: the turn is still running and the message is steered into it; a report is attached on an opening turn only",
			lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "replyTo", truncateRunes(msg.ReplyTo, consoleMessageIDCap), "bytes", len(msg.ReplyTo), "conversation", rec.Key)
	}
	payload, err := messagePayload(agentText(msg), active.TaskID, rec.ContextID)
	if err != nil {
		g.log.Error("steer payload build failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return
	}
	// One task, one capability: the steer rides the reference minted at
	// submission rather than a fresh one. A second root for the same request
	// would be a second thing to revoke.
	env, err := lib.NewMessageEnvelope(gatewayParty, active.TaskID, rec.ContextID, active.CorrelationID, payload,
		lib.WithTo(lib.Party{Session: rec.Addressee}),
		lib.WithAuthority(authority.Render(active.Capability)))
	if err != nil {
		g.log.Error("steer envelope build failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return
	}
	if err := g.client.Publish(ctx, lib.TaskInSubject(rec.Addressee, active.TaskID), env); err != nil {
		g.log.Error("steer publish failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		g.post(rec.Key, noticeSteerNotSent)
		return
	}
	// A message steered into a chat thread's running task is the human
	// talking in the thread to the session already at work there: the
	// thread's kept reports are forgotten, so they do not ride a later,
	// unrelated opening turn (pushedReports). A report kept since that task
	// opened is not carried either; the executor's own lookup serves it.
	// A session-routed thread keeps them: its every opening typed turn
	// carries the newest, and the pod frames one it was already shown only
	// once.
	if lib.ThreadKeyedConversation(rec.Key) && !rec.SessionRouted {
		g.reports.forget(rec.Key)
	}
	// The steer is on the stream, and what happens next is the route's
	// contract (spec: gateway-authored posts): a session worker absorbs it at
	// its next turn boundary if the task is still running; the fixed-route
	// executor queues it and answers it as a further turn after the current
	// one, and a follow-up it does not take (queue full, the task already
	// ending) is corrected by its own notice on the stream. A task with
	// nothing on its stream gets neither line: no executor has shown it took
	// the task, which is a pod still starting or nothing at all, so no reply
	// is promised. A read that fails keeps the route's line. The read is
	// direct gets (taskStreamEmpty), not a replay, so a steer opens no
	// consumer, but for the one taskStreamEmpty names.
	empty, emptyErr := g.taskStreamEmpty(ctx, rec.AddresseeFor(active.TaskID), active.TaskID)
	noFirstEvent := emptyErr == nil && empty
	if noFirstEvent {
		ack := fmt.Sprintf(steerNoFirstEventAck, active.TaskID)
		if !active.SubmittedAt.IsZero() {
			ack += fmt.Sprintf(steerNoFirstEventRelease, g.cfg.FirstEventGrace)
		}
		g.post(rec.Key, ack)
	}
	if rec.AddressedToOwnSession() {
		if !noFirstEvent {
			g.post(rec.Key, ackSteerSession)
		}
		return
	}
	// The executor answers each follow-up with a steer notice; the relay
	// counts what it was sent against what it heard, to tell the room about
	// one it never answered.
	rs := g.relayFor(active.TaskID)
	g.mu.Lock()
	rs.steersSent++
	g.mu.Unlock()
	if !noFirstEvent {
		g.post(rec.Key, ackSteerQueued)
	}
}

// cancelTask publishes kind:cancel — the hard interrupt — and detaches the
// session. Detaching matters in the Hermes-first world: platform tasks have
// no janitor yet (the dispatcher arrives at stage 3), so a dead executor
// would otherwise wedge the conversation forever. The gateway never forges a
// terminal event for a task it doesn't supervise; it just stops letting that
// task serialize new ones. It reports whether the cancel reached the bus.
func (g *Gateway) cancelTask(ctx context.Context, rec *SessionRecord, authority Authority) bool {
	return g.cancelTaskVoiced(ctx, rec, authority, false)
}

// cancelTaskVoiced is cancelTask, and quiet posts neither of its lines: the
// Slack Stop button's path (slack_stop.go) answers with one reply of its own,
// Google Chat's button and typed stop on the task's line (chat_stop_press.go),
// and all mark the task so the relay posts no "canceled" for it either
// (TaskRef.QuietCancel).
func (g *Gateway) cancelTaskVoiced(ctx context.Context, rec *SessionRecord, authority Authority, quiet bool) bool {
	active := rec.ActiveTask
	env, err := lib.NewCancelEnvelope(gatewayParty, active.TaskID, rec.ContextID, active.CorrelationID,
		lib.WithTo(lib.Party{Session: rec.Addressee}),
		lib.WithAuthority(authority.Render(active.Capability)))
	if err != nil {
		g.log.Error("cancel envelope build failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return false
	}
	if err := g.client.Publish(ctx, lib.TaskInSubject(rec.Addressee, active.TaskID), env); err != nil {
		g.log.Error("cancel publish failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		if !quiet {
			g.post(rec.Key, cancelNotSentNotice)
		}
		return false
	}
	active.Detached = true
	// Detached outlives ActiveTask (a new turn overwrites it), so the
	// cancel is also recorded on the task's history entry — the evidence
	// Sweep reads when it must choose `canceled` over `failed`. It rides
	// the end-of-turn record write, so a sustained KV failure at exactly
	// this moment can lose the mark while the cancel stands, and a later
	// sweep would then say `failed` for a task the user stopped. Known
	// residue; replaying the in subject for the cancel envelope is the
	// close if it ever bites.
	rec.MarkCanceled(active.TaskID)
	g.dropConsoleSteps(active.TaskID)
	if quiet {
		rec.markQuietCancel(active.TaskID)
	} else {
		// The post before the signal: a waiter woken by the signal snapshots
		// the conversation's entries, and the line saying the cancel went
		// belongs in what it reads.
		g.post(rec.Key, cancelSentNotice)
	}
	g.observeCancel(rec, active.TaskID)
	if ref, ok := rec.TaskRefFor(active.TaskID); ok {
		g.publishDispatchStop(ctx, ref)
	}
	g.cancelWaitingProfileParents(ctx, rec, active.TaskID, authority)
	// And down: every other live task of the tree, a fan-out's children
	// included, so one stop stops them all, with this one notice.
	g.stopTree(ctx, rec, active.TaskID, authority, quiet)
	return true
}

// cancelNamedTask publishes kind:cancel for a task this conversation has
// held but no longer holds as active. Only a backend that was answered with
// a task id can ask for it (InboundMessage.TaskID), and the case it exists
// for is the inject door's: a submission no executor took is released by the
// never-started heal on the conversation's next turn, which is the cancel
// turn itself, so a cancel routed on the active task alone would find
// nothing to stop -- while the submission is still on the in subject, and the
// bridge's durable consumer delivers from the start of the stream, so a
// bridge that binds later within retention would run the stale prompt. The
// cancel bounds that run. It rides the task's own chain and its own authority
// (the history entry keeps the correlation id, the addressee and the
// capability), is recorded on the history
// entry like any published cancel, and detaches nothing, because nothing is
// active. A task this conversation never held is refused: the gateway does
// not publish cancels for tasks it did not start.
func (g *Gateway) cancelNamedTask(ctx context.Context, rec *SessionRecord, taskID string, authority Authority) {
	ref, held := rec.TaskRefFor(taskID)
	if !held {
		g.post(rec.Key, fmt.Sprintf("🤷 this conversation never held task `%s`; nothing sent", taskID))
		return
	}
	if ref.Canceled {
		g.post(rec.Key, cancelAlreadySentNotice)
		return
	}
	if ref.CorrelationID == "" {
		// A history entry written before the correlation id was recorded on
		// it. The envelope needs one, and inventing a fresh chain for a
		// cancel would break the audit join; say so rather than fail the
		// build silently and leave the caller waiting on an entry.
		g.post(rec.Key, fmt.Sprintf("🤷 task `%s` predates this record's correlation ids; nothing sent", taskID))
		return
	}
	env, err := lib.NewCancelEnvelope(gatewayParty, taskID, rec.ContextID, ref.CorrelationID,
		lib.WithTo(lib.Party{Session: ref.Addressee}),
		lib.WithAuthority(authority.Render(ref.Capability)))
	if err != nil {
		g.log.Error("cancel envelope build failed", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "err", err)
		return
	}
	if err := g.client.Publish(ctx, lib.TaskInSubject(ref.Addressee, taskID), env); err != nil {
		g.log.Error("cancel publish failed", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "err", err)
		g.post(rec.Key, "⚠️ could not send the stop; try again")
		return
	}
	rec.MarkCanceled(taskID)
	g.dropConsoleSteps(taskID)
	// And its stop record, for a task submitted to an AgentProfile: the
	// heal released it, so the dispatcher may still hold the submission
	// queued, and the cancel on .in is not something it reads.
	g.publishDispatchStop(ctx, ref)
	g.log.Info("cancel published for a task the conversation no longer holds",
		"conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "addressee", ref.Addressee)
	// The post before the signal, as in cancelTask.
	g.post(rec.Key, fmt.Sprintf("🛑 cancel sent for task `%s`, which this conversation no longer holds — "+
		"it ends when an executor confirms, if one ever took it", taskID))
	g.observeCancel(rec, taskID)
}

// answerStatusByReplay answers "what is it doing" from the stream, not from
// a live connection — tasks/get materialized by replay is the durability
// payoff the payload spec's replay rule promises.
func (g *Gateway) answerStatusByReplay(ctx context.Context, rec *SessionRecord) {
	active := rec.ActiveTask
	task, err := g.client.TasksGet(ctx, rec.Addressee, active.TaskID)
	if err != nil {
		if _, ok := err.(*lib.A2AError); ok {
			g.post(rec.Key, "📭 no events on the stream for this task yet")
			return
		}
		g.log.Error("status replay failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		g.post(rec.Key, "⚠️ replay failed; see gateway logs")
		return
	}
	g.post(rec.Key, formatTaskStatus(task, active.Ask, active.SubmittedAt))
}

// messagePayload builds the A2A Message for one chat turn.
func messagePayload(text, taskID, contextID string) ([]byte, error) {
	return messagePayloadParts([]lib.Part{{Kind: "text", Text: text}}, taskID, contextID)
}

// messagePayloadParts builds the A2A Message for one submission or steer
// from its parts. A chat turn's are its text, then any data parts the gateway
// adds (submissionPayload); the card-stop control's are the cardStop data
// part alone (cardStopPayload), which no text a person types can produce.
func messagePayloadParts(parts []lib.Part, taskID, contextID string) ([]byte, error) {
	return marshalMessage(lib.Message{
		Role:      "user",
		Parts:     parts,
		MessageID: "msg-" + randHex(messageIDHexWidth),
		TaskID:    taskID,
		ContextID: contextID,
	})
}

// verifiedByOf is the mechanism the authority block records for one
// requester. Per backend everywhere but Slack, whose principal came either
// from the map's join or from the member id alone (slackVerifiedByFor).
func (g *Gateway) verifiedByOf(backend, principal string) string {
	if backend == slackBackend {
		return slackVerifiedByFor(principal)
	}
	return verifiedByFor(backend)
}

// rosterResolver picks the principal resolution to apply to one backend's
// roster ids, and two things decide it.
//
// Roster ids arrive in AuthorID vocabulary, so the console's fixed author
// has to resolve the way its requester does: resolvePrincipal maps "console"
// to "nats:console", while a principal map knows nothing about it and would
// leave H("console") in a snapshot whose requester.principal is
// H("nats:console") - the requester missing from its own audience.
//
// Slack goes the same way for a different reason: its requester passes the
// allowlist before the map (resolveSlackPrincipal), and a roster read under
// the map alone would name a mapped member the allowlist refuses by the
// principal the gateway just declined to grant them. Through
// resolvePrincipal that member is recorded by raw backend id instead, and a
// listed member the map does not name by slack:<member id>, which is the
// principal they get as a requester.
//
// Every other backend resolves in its OWN map rather than in whichever one
// the gateway happens to hold, which is principalMapFor: the roster has to
// be read under the same map the requester's principal was read under, and
// one backend's map is never a fallback for another's.
func (g *Gateway) rosterResolver(backend string) func(string) string {
	// The console's grant, the Google class's verified email and the Entra
	// class's verified object id are the mechanism. Neither door class may
	// fall through to principalMapFor, whose default is the chat map, or a
	// door caller's id would resolve as a chat identity.
	if backend == consoleBackend || backend == a2aGoogleBackend || backend == a2aEntraBackend {
		return func(id string) string { return g.resolvePrincipal(backend, id) }
	}
	if backend == slackBackend {
		return g.slackRosterPrincipal
	}
	return g.principalMapFor(backend).Resolve
}

func hashRoster(ps *Pseudonymizer, resolve func(string) string, ids []string) []string {
	out := make([]string, 0, min(len(ids), rosterCap))
	for _, id := range ids {
		if len(out) >= rosterCap {
			break
		}
		entry := id
		if p := resolve(id); p != "" {
			entry = p
		}
		out = append(out, ps.Hash(entry))
	}
	return out
}

func randHex(n int) string {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		panic(fmt.Sprintf("crypto/rand: %v", err)) // process entropy failure; nothing sane to do
	}
	return hex.EncodeToString(b)
}

// ConsoleRefusalPoster posts a refused console frame's notice to .out and to
// that frame's own reply subject alone (ConsoleAdapter.PostRefusal).
type ConsoleRefusalPoster interface {
	PostRefusal(conversation, text, replySubject, inReplyTo string) (string, error)
}

// ConsoleReplySink takes the reply subject an admitted console turn named
// (ConsoleAdapter.AcceptReply).
type ConsoleReplySink interface {
	AcceptReply(conversation, subject string)
}

// takeConsoleReply hands an admitted console turn's reply subject to the
// console adapter (#9346): the turn's output also goes where it asked, and a
// turn that names no reply subject stops the last one's. On an owned
// conversation only the owner gets here, so no one else can redirect the
// owner's output. An unowned one is the shared read-tier principal's, whose
// output any console reader already sees on .out; a reply subject there is a
// mirror, .out still gets every frame, so it hides nothing, and it is what a
// turn with no login token (a port-forward) gets its answer on.
//
// A turn retried from the session cap's line named its subject when it first
// arrived, and a turn admitted since may have named a newer one, so a retry
// leaves it be, unless the retry just made the conversation its own
// (claimed): then whatever an unowned conversation's later message named is
// replaced by the owner's, so a subject set before the claim never carries
// over into the owned conversation.
//
// While a conversation's opening turn waits at the session cap and the
// conversation has no owner yet, a later message doesn't replace the
// opener's subject either: the opener's queued, given-up and stopped notices
// go out with no retry to re-take it, and they must reach the opener.
func (g *Gateway) takeConsoleReply(rec *SessionRecord, msg InboundMessage, claimed bool) {
	if g.consoleReplies == nil || (msg.capRetry != 0 && !claimed) {
		return
	}
	if msg.capRetry == 0 && rec.Owner == nil && g.parkedAtCap(rec.Key) {
		return
	}
	g.consoleReplies.AcceptReply(rec.Key, msg.ConsoleReplySubject)
}

// postConsoleRefusal posts the notice for a console frame the gateway
// refused: to .out and that frame's own reply subject, never the
// conversation's current one, which another turn named
// (ConsoleRefusalPoster). Any other backend takes a plain notice.
func (g *Gateway) postConsoleRefusal(msg InboundMessage, notice string) {
	if p, ok := g.adapter.(ConsoleRefusalPoster); ok && isConsoleConversation(msg.Conversation) {
		_, _ = p.PostRefusal(msg.Conversation, notice, msg.ConsoleReplySubject, msg.MessageID)
		return
	}
	g.post(msg.Conversation, notice)
}

// SetConsoleReplySink wires the console adapter that mirrors a turn's
// output to its reply subject. Call it before Run.
func (g *Gateway) SetConsoleReplySink(s ConsoleReplySink) { g.consoleReplies = s }

// consoleOwnerNotice is what a console turn on someone else's conversation is
// told. It names no one.
const consoleOwnerNotice = "⚠️ this conversation belongs to someone else, so this message was not sent; start a new conversation"

// consoleOwnerCheck holds a console turn to its conversation's owner (#9208),
// and writes the owner on a conversation's first turn. A conversation with an
// owner takes turns from that verified person alone: another person, or a
// frame with no verified login, is refused and nothing is appended, so the
// owner's transcript never carries someone else's turns. A conversation with
// no owner gets one only from a verified first turn; one that already has
// turns stays unowned (listed to nobody) and takes turns as before.
func (g *Gateway) consoleOwnerCheck(rec *SessionRecord, msg InboundMessage) (string, bool) {
	var person *TaskRequester
	if msg.ConsolePerson != "" {
		person = &TaskRequester{Backend: consoleBackend, Subject: requesterSubject(g.ps, consoleBackend, msg.AuthorID)}
	}
	if rec.Owner != nil {
		if person == nil || *person != *rec.Owner {
			g.log.Warn("console turn refused: not the conversation's owner", "conversation", rec.Key, "verified", person != nil)
			return consoleOwnerNotice, false
		}
		return "", true
	}
	// While the conversation's opening turn waits in the session cap's
	// line, its record isn't written, so a later message (a follow-up, a
	// stop, a status ask, anyone's) must not claim it: that message's write
	// would make its sender the owner and refuse the opener's turn when it
	// runs. The waiting turn's own retry (capRetry) claims it.
	if person != nil && len(rec.Tasks) == 0 && rec.ActiveTask == nil && (msg.capRetry != 0 || !g.parkedAtCap(rec.Key)) {
		owner := *person
		rec.Owner = &owner
	}
	return "", true
}

// consoleTurnEnd is what routeTurn did with one console frame, read as it
// returns (endConsoleTurn): whether the frame started a chain, whose
// terminal frame names it, or was refused, whose notice names it.
type consoleTurnEnd struct {
	// messageID and replySubject are the frame's, for a turn ended later
	// than routeTurn's return (a card stop's answer, endCardStop).
	messageID, replySubject string
	// admitted is set once the conversation's owner check admits the
	// frame: only an admitted frame's turn is ended, so a frame that never
	// reached the check can't end anyone else's turn. A session-cap retry
	// is the frame the check admitted before it was parked, and is ended
	// even if its retry returns before the check, unless the check refuses
	// it this time (refused), whose notice names it.
	admitted bool
	refused  bool
	// started: the frame started a chain, whose terminal frame names it.
	started bool
	// parked: the session cap's line holds the frame, as its waiting turn
	// or a waiter's follow-up; it is ended where it leaves the line
	// (endHeldConsoleTurns) or handled again.
	parked bool
	// deferred: the frame's answer comes later, and so does its end (a card
	// stop's control, endCardStop).
	deferred bool
	// answered: the frame was a proposal's Confirm or Cancel, answered
	// before the owner check (answerProposal). Its turn is ended on its own
	// reply subject alone: unchecked, its id may be anyone's, the owner's
	// included, so naming it on .out would let any token holder end the
	// owner's turn there.
	answered bool
}

type consoleTurnEndKey struct{}

func withConsoleTurnEnd(ctx context.Context, turn *consoleTurnEnd) context.Context {
	return context.WithValue(ctx, consoleTurnEndKey{}, turn)
}

func consoleTurnEndFrom(ctx context.Context) *consoleTurnEnd {
	turn, _ := ctx.Value(consoleTurnEndKey{}).(*consoleTurnEnd)
	return turn
}

// markConsoleTurnAdmitted records that the conversation's owner check
// admitted the console frame.
func markConsoleTurnAdmitted(ctx context.Context) {
	if turn := consoleTurnEndFrom(ctx); turn != nil {
		turn.admitted = true
	}
}

// markConsoleTurnAnswered records that routeTurn answered the console frame
// as a proposal's Confirm or Cancel, ahead of the owner check.
func markConsoleTurnAnswered(ctx context.Context) {
	if turn := consoleTurnEndFrom(ctx); turn != nil {
		turn.answered = true
	}
}

// markConsoleTurnRefused records that the owner check refused the frame.
func markConsoleTurnRefused(ctx context.Context) {
	if turn := consoleTurnEndFrom(ctx); turn != nil {
		turn.refused = true
	}
}

// markConsoleTurnParked records that the session cap's line holds the
// console frame.
func markConsoleTurnParked(ctx context.Context) {
	if turn := consoleTurnEndFrom(ctx); turn != nil {
		turn.parked = true
	}
}

// ConsoleTurnEnder ends a console frame's turn that got no frame of its own
// to end on (ConsoleAdapter.PostTurnEnd, #9982).
type ConsoleTurnEnder interface {
	PostTurnEnd(conversation, inReplyTo, replySubject string, onOut bool) error
}

// endConsoleTurn tells a console client its frame's turn is over when
// routeTurn handled the frame without a chain or a refusal to say so: a
// stop, a status ask, a command, a steer into the running task, a notice. The
// frame (kind notice, naming the frame) follows the branch's own notices on
// the same connection, so a client sees them first. It goes to .out and to
// the frame's own reply subject, which an admitted turn's notices went to,
// never to another turn's. Only a frame the owner check admitted is ended.
// A frame that started a chain ends on its terminal frame; one the session
// cap's line holds is ended where it leaves the line, or handled again; a
// card stop's is ended with its answer. A session-cap retry whose waiter
// the line itself let go, or will at the gateway's stop, is ended there
// (capLineEndsRetry). A proposal's answer, which no owner check admits, is
// ended on its own reply subject alone.
func (g *Gateway) endConsoleTurn(msg InboundMessage, turn *consoleTurnEnd) {
	if turn.started || turn.parked || turn.deferred {
		return
	}
	if turn.answered {
		g.postConsoleTurnEnd(msg.Conversation, msg.MessageID, msg.ConsoleReplySubject, false)
		return
	}
	admitted := turn.admitted || (msg.capRetry != 0 && !turn.refused)
	if !admitted || (msg.capRetry != 0 && g.capLineEndsRetry(msg)) {
		return
	}
	g.postConsoleTurnEnd(msg.Conversation, msg.MessageID, msg.ConsoleReplySubject, true)
}

// endHeldConsoleTurns ends the turns of console frames the session cap's
// line held and let go without handling them (a stop, the wait bound, the
// gateway stopping), after the notice that says so. Each was admitted
// before it was held.
func (g *Gateway) endHeldConsoleTurns(msgs ...InboundMessage) {
	for _, m := range msgs {
		if isConsoleConversation(m.Conversation) {
			g.postConsoleTurnEnd(m.Conversation, m.MessageID, m.ConsoleReplySubject, true)
		}
	}
}

func (g *Gateway) postConsoleTurnEnd(conversation, messageID, replySubject string, onOut bool) {
	if messageID == "" {
		return
	}
	e, ok := g.adapter.(ConsoleTurnEnder)
	if !ok {
		return
	}
	if err := e.PostTurnEnd(conversation, messageID, replySubject, onOut); err != nil {
		g.log.Warn("console turn end not published", "conversation", conversation, "messageId", messageID, "err", err)
	}
}
