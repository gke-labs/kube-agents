package gateway

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// relayedSeqCap bounds TaskRef.RelayedSeqs. Only an event rendered and not
// yet acked can come again: a recent batch's, or one whose ack is still
// being retried, which a burst of progress events can make long.
const relayedSeqCap = 256

const (
	// termKey holds the current gateway term's epoch: the election raises it
	// on each acquisition, before the new leader starts work, so a deposed
	// leader's write is refused on records the new leader hasn't written too,
	// except one whose counter read came before the new term began
	// (docs/designs/gateway-replicas.md, "Fencing"). One token, outside the
	// "sessions." and "tasks." listings.
	termKey = "gateway-term"
	// fencedWriteAttempts bounds a fenced write's revision races: each loss
	// re-reads and re-checks the epoch, and only a write landing every time
	// in between exhausts it.
	fencedWriteAttempts = 5
)

// ActiveTask is the task currently serializing a session's conversation.
type ActiveTask struct {
	TaskID        string `json:"taskId"`
	CorrelationID string `json:"correlationId"`
	// Ask is the task's instruction, truncated, for status rendering only -
	// "working on: <ask>" beats "it's working" and the fold cannot supply it
	// (the submission is a message part, not folded status). This is user
	// CONTENT at rest on the bus, deliberately: the same text already rides
	// the TASKS stream in the submission envelope for the whole retention
	// window, the gateway is the only user granted $KV.session-state.>, the
	// bucket keeps one revision, and the copy dies with ActiveTask at the
	// terminal event. The pseudonymization rule covers identifiers, not
	// content (spec-chatops-gateway.md states the distinction, ratified
	// 8/31) — and because the terminal event is not guaranteed on every
	// path, the copy also carries an independent age bound (AskTTL,
	// enforced by the reap scan), so it can never outlive the stream copy
	// its justification rests on.
	Ask string `json:"ask,omitempty"`
	// SubmittedAt feeds the elapsed clock in status answers.
	SubmittedAt time.Time `json:"submittedAt,omitempty"`
	// StatusMsgID is the backend message the relay edits — the rolling
	// progress line.
	StatusMsgID string `json:"statusMsgId,omitempty"`
	// LineClosed marks a live message a stop closed on a backend whose
	// Stop button is on the line (Google Chat, Teams), a Stop press or a
	// typed stop (chat_stop_press.go): it reads "cancel sent" with no Stop
	// control, and the relay leaves it so until the terminal edit
	// (updateRollingLine, showBusy). False for every other stop: one typed
	// on another backend, or on such a backend on a task with no line or
	// when the armed card stop answers it (cardStopWanted); such a line
	// keeps moving until the terminal.
	LineClosed bool `json:"lineClosed,omitempty"`
	// Capability pins this task's root entry in the `cap` bucket: the key
	// and the revision the mint returned. Every envelope the gateway sends
	// toward this task carries it, and it is on the record rather than in
	// memory so a gateway restart does not orphan a running task from its
	// own authority.
	Capability *capability.Ref `json:"capability,omitempty"`
	// Detached means the user said stop but no terminal event has arrived
	// (the executor may be dead and platform tasks have no janitor yet, W3
	// retarget). A detached task no longer serializes the session, and
	// nothing it writes afterwards reaches the room (applyCanceledEvent).
	Detached bool `json:"detached,omitempty"`
	// NoFirstEventNoticeAt is when the reap scan told the conversation that
	// this task had produced nothing past FirstEventGrace. Zero until then.
	// On the record rather than in memory so the notice is posted once per
	// task across gateway restarts; it goes with ActiveTask when the task is
	// released or ends.
	NoFirstEventNoticeAt time.Time `json:"noFirstEventNoticeAt,omitempty"`
	// WaitingNoticeAt is when the waiting notice was first shown on this
	// child's line (noticeChildWaiting, #7015), and WaitingNoticeOthers the
	// count it last showed, so the line is edited only when that changes.
	WaitingNoticeAt     time.Time `json:"waitingNoticeAt,omitzero"`
	WaitingNoticeOthers int       `json:"waitingNoticeOthers,omitempty"`
	// ProfileFullAt is when the at-limit notice was put on this profile
	// task's line (noticeProfileFull, #8830). While it is set the waiting
	// notice leaves the line alone, so a task gets one notice; the grace
	// still closes the line (closeWaitingLine).
	ProfileFullAt time.Time `json:"profileFullAt,omitzero"`
	// LineNote suffixes every render of the rolling line (taskStart.LineNote);
	// on the record so a gateway restart keeps rendering it.
	LineNote string `json:"lineNote,omitempty"`
}

// SessionRecord is one conversation's durable state in the session-state KV
// bucket: contextId, current pod, bus session name, last activity, roster.
// Runtime state is not git and not pod annotations; KV is the house answer.
type SessionRecord struct {
	// rev is the bucket revision the record was read at or last written
	// as, zero for a record built here and never stored. Put writes a
	// record that has one only over that revision (ErrRecordChanged).
	// Never serialized.
	rev uint64
	// revEpoch is the term the stored record carried at rev: the epoch of
	// the record a write over rev replaces, checked by Put above term 0.
	revEpoch uint64
	Key      string `json:"key"`
	// Epoch is the gateway term that last wrote the record
	// (docs/designs/gateway-replicas.md, "Fencing"). Put, Create, IndexTask,
	// DropTask and DeleteSession refuse a write from an older term. Zero
	// until the election exists.
	Epoch        uint64    `json:"epoch,omitempty"`
	ContextID    string    `json:"contextId"`
	BusSession   string    `json:"busSession,omitempty"`
	PodName      string    `json:"podName,omitempty"`
	Addressee    string    `json:"addressee"`
	Kind         string    `json:"kind"`
	LastActivity time.Time `json:"lastActivity"`
	// PrevActivity is LastActivity as it stood before an update moved it
	// into a later UTC hour (touch), zero before any such update and on a
	// record written by a gateway without the field. With it the console
	// read route's chats op knows a direct conversation's last activity
	// before the current hour even once it is active again this hour
	// (consoleChatBeforeHour).
	PrevActivity time.Time `json:"prevActivity,omitzero"`
	// CreatedAt is when the record was first written (mintSession), carried
	// by "/new" (keepOptIn); zero on a record from before the field. The
	// chats op counts a direct conversation only from the hour after it.
	CreatedAt time.Time `json:"createdAt,omitzero"`
	// LastUserMessage is when someone in the conversation last wrote to it:
	// every verified turn, and nothing an executor or the gateway does. It
	// is the idle clock the reap and the cap eviction read (idleSince),
	// which the design of record counts from the last user message; zero on
	// records written before the field existed.
	LastUserMessage time.Time `json:"lastUserMessage,omitzero"`
	// SteeredSession is the BusSession a human last steered a running task
	// on: a follow-up sent before the answer, which goes to the running task
	// rather than starting one, so it adds no TaskRef. singleTurnDM reads it
	// as a second turn for that pod (#2371). Empty on records written before
	// the field existed, and on a conversation never steered.
	SteeredSession string `json:"steeredSession,omitempty"`
	// PodReuse marks PodName as a pod spawned to serve every turn of the
	// conversation (Config.SessionReuse at spawn). Only such a pod is
	// handed a later task, and only such a pod's running task is held to
	// the reap scan's overdue bound; a one-task pod has its own deadline.
	PodReuse bool `json:"podReuse,omitempty"`
	// PodClaimedAt is when PodName was claimed from the warm pool, zero for
	// a pod spawned for the conversation. A warm pod was started before its
	// claim, so its reuse window counts from here, ending when a fresh
	// spawn's would (reuseLivePod). An older gateway ignores it.
	PodClaimedAt time.Time `json:"podClaimedAt,omitzero"`
	// warmClaim is the warm pod this turn claimed as the conversation's
	// next incarnation (claimOrMint), for ensureSessionPod to record in
	// place of a spawn. The turn's own: never stored, since the record's
	// PodName and the claim index are what persist.
	warmClaim string
	// LastTaskActivity is when a task last started or, from an executor's
	// terminal, ended in this session. It is what the Slack adapter's
	// session-thread rule bounds on (Gateway.hasSession), separately from
	// LastActivity, which every verified turn moves: a "@bot stop" with
	// nothing running is activity (and, for the reap, a user message) but
	// must not re-admit a thread whose last task ended hours ago. Zero on records written before
	// the field existed, which reads as "no task activity": such a thread
	// needs a fresh mention after the upgrade, once.
	LastTaskActivity time.Time   `json:"lastTaskActivity,omitempty"`
	Roster           []string    `json:"roster,omitempty"`
	ActiveTask       *ActiveTask `json:"activeTask,omitempty"`
	// SessionRouted marks a conversation on the session-pod route: the
	// addressee is a bus session name minted fresh per incarnation, and
	// Profile names the AgentProfile the incarnations run as.
	SessionRouted bool   `json:"sessionRouted,omitempty"`
	Profile       string `json:"profile,omitempty"`
	// Tasks is the context's task history, newest last — what rehydration
	// replays. Each entry keeps the addressee its subjects carried, because
	// session-routed addressees rotate per incarnation. Bounded; the
	// stream's retention is the real horizon.
	Tasks []TaskRef `json:"tasks,omitempty"`
	// Owner is the person a console conversation belongs to (#9208): the
	// verified requester of its first turn, written once and never changed.
	// Only the owner's turns are taken on it, and only the owner reads it
	// through the console read route. Nil on every other conversation and
	// on a console conversation opened without a verified login, which the
	// read route lists to nobody.
	Owner *TaskRequester `json:"owner,omitempty"`
	// Title is a channel chat conversation's title (#10221): its first ask
	// that started a task, through chatTitleOf (an ask the answer scrubber
	// touches gives none), written once per record and
	// not changed by later asks (titleChatConversation). A record "/new" or
	// the reap removes takes its title again from the next qualifying ask,
	// as does a conversation from before the field. Empty on a DM or group
	// DM (Channel false), on a channel that may not carry one (chatTitled),
	// on a console, trigger or door conversation, and on one whose asks so
	// far sanitized to nothing. The console read route's chats op lists it;
	// the record already keeps the ask itself (TaskRef.Request) for longer.
	Title string `json:"title,omitempty"`
	// Channel says a turn's adapter placed the conversation in a channel
	// or space (InboundMessage.Channel). Set by such a turn and cleared
	// only by a later turn that reads it as a group DM (noteChannel), which
	// undoes a wrong guess; false on a DM, a group DM, a conversation no
	// adapter placed, and a record from before the field. Open is the adapter's word, at the last turn that placed the
	// conversation, that the channel is open (InboundMessage.Open). Which
	// of them may be titled is chatTitled's.
	// OpenAt is when a placing turn last set Open: the chats op takes the
	// newest of a channel's records as that channel's state
	// (chatChannelStates), so a channel made private, seen on a turn in any
	// of its threads, hides every thread's title.
	// GroupDM says a turn's adapter read the conversation as a group
	// direct conversation (InboundMessage.GroupDM), set by such a turn and
	// cleared by a later turn that reads it as a channel (noteChannel). A record with none of Channel, GroupDM and
	// Kind "dm" is unplaced: the chats op lists it in no row and counts it
	// in no aggregate until a turn places it.
	Channel bool      `json:"channel,omitempty"`
	Open    bool      `json:"open,omitempty"`
	OpenAt  time.Time `json:"openAt,omitzero"`
	GroupDM bool      `json:"groupDM,omitempty"`
	// SessionAuthors is everyone whose text was published to the
	// incarnation SessionAuthorsFor names: each turn's requester and each
	// steer author, stored as TaskRequester (hashed, never the id),
	// deduplicated, at most sessionAuthorCap. An incarnation's pod keeps what
	// it was told, so a delegation from it is checked against all of them,
	// not only the delegating turn's people. The set belongs to one
	// BusSession: once BusSession moves on (any rotation or retirement), it
	// is stale and the next add starts the new incarnation's (addSessionAuthor),
	// which is the one place the reset happens. SessionAuthorsUnknown marks
	// a set that no longer lists everyone (past the cap, or cleared by the
	// ask bound); the incarnation's delegations are refused until a fresh
	// one. SessionAuthorsSince is when the set's oldest entry was added,
	// what the ask bound ages it by.
	SessionAuthors        []TaskRequester `json:"sessionAuthors,omitempty"`
	SessionAuthorsFor     string          `json:"sessionAuthorsFor,omitempty"`
	SessionAuthorsUnknown bool            `json:"sessionAuthorsUnknown,omitempty"`
	SessionAuthorsSince   time.Time       `json:"sessionAuthorsSince,omitzero"`
	// SessionTier is what the incarnation named by SessionTierFor holds
	// working state from, stamped while the tier-identity switch is on
	// (Config.TierIdentity, #9693): a person's turn stamps its tier, or
	// sessionTierUncredentialed for a turn without a session turn
	// credential, and a wake keeps its parent's (startWake carries it to a
	// fresh incarnation). A pod keeps its working state from one turn to
	// the next, so a turn that would stamp anything else, or one on an
	// unstamped incarnation, starts a fresh pod rather than reuse it
	// (sessionPodTierFits). A turn while the switch is off clears it.
	// Older gateways ignore both fields.
	SessionTier    string `json:"sessionTier,omitempty"`
	SessionTierFor string `json:"sessionTierFor,omitempty"`
	// CardStop is the card-stop control in flight on this conversation, nil
	// when there is none (cardstop.go). Not ActiveTask and not in Tasks: the
	// control is the gateway's own errand for a stop, not a turn, so it
	// serializes nothing, steers nothing, is no status ask's subject, and
	// never counts as a task the conversation ran.
	CardStop *CardStopRun `json:"cardStop,omitempty"`
	// FreshPrompt is the "/new" prompt waiting for its asker's yes or no on
	// the session route, nil when none is (startFresh). An older gateway
	// reads the record without it, and a yes there is an ordinary turn.
	FreshPrompt *FreshPrompt `json:"freshPrompt,omitempty"`
	// RetiredCardStops are the last controls that ended, newest last, at most
	// cardStopRetiredKept, kept so a late event for one is dropped even when
	// its task index outlived the route's retirement (a failed DropTask):
	// read as an ordinary task, its terminal would post the executor's raw
	// text. More than one, because a follow-up ends seconds after the control
	// it follows.
	RetiredCardStops []string `json:"retiredCardStops,omitempty"`
	// Delivery is where an unattended run's result goes, recorded by the
	// trigger ingress on a trigger's own conversation
	// (trigger:<source>/<ns>/<name>) for the relay to route (#4685 Track 3).
	// nil everywhere else.
	Delivery *lib.ScheduleDelivery `json:"delivery,omitempty"`
	// TriggerRuns are the recent runs the trigger ingress started on this
	// conversation, oldest first, at most triggerRunsKept: each run's
	// idempotency key and task. A repeat of any of them is answered with its
	// task and starts nothing, since a second mint would overwrite the grant
	// revision the first task's envelope pins.
	TriggerRuns []TriggerRun `json:"triggerRuns,omitempty"`
	// TriggerPending holds, per idempotency key, the mint attempt a
	// submission is on before its run is recorded: written before each mint,
	// so a record-write failure or a restart resumes at that attempt rather
	// than deriving task ids again from the first (#5923). An entry leaves
	// once its run is recorded in TriggerRuns. An older gateway doesn't read
	// it, so it never takes one for a run.
	TriggerPending map[string]TriggerPendingRun `json:"triggerPending,omitempty"`
	// TriggerKeys answers a published run's key with its task for 24 hours
	// (triggerKeyTTL), after the run has left TriggerRuns, so a late repeat
	// never starts a second task (#5617).
	TriggerKeys map[string]TriggerKeyRecord `json:"triggerKeys,omitempty"`
}

// TriggerPendingRun is a submission's mint attempt before its run is
// recorded: the attempt, and the task id it derives.
type TriggerPendingRun struct {
	Attempt int    `json:"attempt"`
	Task    string `json:"task"`
	// At is when the attempt was recorded: an entry a reconciler gave up on
	// is dropped after triggerKeyTTL.
	At time.Time `json:"at"`
}

// TriggerKeyRecord is a published run's task under its key, and when it was
// published.
type TriggerKeyRecord struct {
	Task string    `json:"task"`
	At   time.Time `json:"at"`
}

// TriggerRun is one run the trigger ingress started: its idempotency key and
// its task (SessionRecord.TriggerRuns).
type TriggerRun struct {
	Key  string `json:"key"`
	Task string `json:"task"`
	// Capability is the run's grant, pinned when it was minted, and
	// CorrelationID its envelope's: a run recorded but not yet published is
	// published again with both, never minted again.
	Capability    *capability.Ref `json:"capability,omitempty"`
	CorrelationID string          `json:"correlationId,omitempty"`
	// Trigger is the trigger the grant was minted with, which a pending
	// run's publish writes into authority.trigger rather than rebuilding it
	// from the retry: a retry may name another script, and the verifier
	// refuses an authority that doesn't equal its grant. Nil on a user
	// schedule's run, which binds no trigger, and on runs recorded before
	// the field existed, which have no Request either and are not
	// published again.
	Trigger *capability.Trigger `json:"trigger,omitempty"`
	// Delivery is the first submission's delivery, pinned like Trigger: a
	// pending run is published again with it, whatever delivery the retry
	// carries. Nil on runs recorded before the field existed, whose retry
	// takes ingress's delivery checks and publishes its own.
	Delivery *lib.ScheduleDelivery `json:"delivery,omitempty"`
	// Request is what the first submission asked for, and the route its
	// grant was minted for, pinned like Trigger: a pending run is published
	// again with them, so the task, and the record that holds its children
	// to a scope, are the grant's whatever the retry carries. Dropped once
	// the run is published, whose retry is answered with its task. Nil on
	// runs recorded before the field existed, which are not published again.
	Request *TriggerRunRequest `json:"request,omitempty"`
	// Published says the run's submission is on the bus.
	Published bool `json:"published,omitempty"`
	// Tier, Creator, ScheduledRun and RunClaims are a user schedule's run's
	// (#5624, Track 7), pinned at mint like Trigger so a pending run is
	// published again exactly as minted: the creator's tier it runs at, the
	// creator as its requester, the schedule it belongs to (<ns>/<name>),
	// and the run claims its grant binds, which its authority must equal.
	// Empty on a built-in schedule's run at the built-in unattended tier; a
	// built-in run at a Tier resource of the unattended mode (#9769) records
	// that tier alone.
	Tier         string              `json:"tier,omitempty"`
	Creator      *TaskRequester      `json:"creator,omitempty"`
	ScheduledRun string              `json:"scheduledRun,omitempty"`
	RunClaims    *AuthorityRunClaims `json:"runClaims,omitempty"`
}

// TriggerRunRequest is a trigger run's first submission's request and the
// route its grant was minted for (TriggerRun.Request).
type TriggerRunRequest struct {
	// Profile and Scope are the route the grant was minted for.
	Profile string `json:"profile"`
	Scope   string `json:"scope"`
	// The rest is the submission's request, as it named it.
	Prompt                string            `json:"prompt,omitempty"`
	Skills                []string          `json:"skills,omitempty"`
	Parameters            map[string]string `json:"parameters,omitempty"`
	ActiveDeadlineSeconds int64             `json:"activeDeadlineSeconds,omitempty"`
	MaxTurns              int32             `json:"maxTurns,omitempty"`
	Stream                string            `json:"stream,omitempty"`
}

// triggerRunRequest pins s's request and the route its grant is minted for.
func triggerRunRequest(s lib.TriggerSubmit, route *profileRoute) *TriggerRunRequest {
	return &TriggerRunRequest{
		Profile: route.Profile, Scope: string(route.Scope),
		Prompt: s.Prompt, Skills: slices.Clone(s.Skills), Parameters: maps.Clone(s.Parameters),
		ActiveDeadlineSeconds: s.ActiveDeadlineSeconds, MaxTurns: s.MaxTurns,
		Stream: s.Trigger.Stream,
	}
}

// apply returns s asking for the pinned request in place of its own. The
// origin is not replaced: a retry from another origin is refused.
func (r *TriggerRunRequest) apply(s lib.TriggerSubmit) lib.TriggerSubmit {
	s.Prompt, s.Skills, s.Parameters = r.Prompt, slices.Clone(r.Skills), maps.Clone(r.Parameters)
	s.ActiveDeadlineSeconds, s.MaxTurns = r.ActiveDeadlineSeconds, r.MaxTurns
	s.Trigger.Stream = r.Stream
	return s
}

// touch sets LastActivity to now, keeping the old value in PrevActivity
// when now is in a later UTC hour than it.
func (rec *SessionRecord) touch(now time.Time) {
	now = now.UTC()
	if !rec.LastActivity.IsZero() && now.Truncate(time.Hour).After(rec.LastActivity.UTC().Truncate(time.Hour)) {
		rec.PrevActivity = rec.LastActivity
	}
	rec.LastActivity = now
}

// idleSince is when the conversation went quiet: its last user message, or,
// on a record from before that was kept, its last activity.
func (rec *SessionRecord) idleSince() time.Time {
	if !rec.LastUserMessage.IsZero() {
		return rec.LastUserMessage
	}
	return rec.LastActivity
}

// sessionAuthorCap bounds SessionRecord.SessionAuthors. It holds a turn's
// requester and a full steer list (1 + steerAuthorCap) with room for what a
// wake carries over; past it the set is marked and the incarnation refuses
// to delegate rather than drop an author.
const sessionAuthorCap = 2 * steerAuthorCap

// currentSessionAuthors makes the set the current incarnation's: a set
// recorded for an earlier BusSession is dropped. This is the reset, and the
// only one; every rotation or retirement moves BusSession, so none needs its
// own.
func (rec *SessionRecord) currentSessionAuthors() {
	if rec.SessionAuthorsFor == rec.BusSession {
		return
	}
	rec.SessionAuthors, rec.SessionAuthorsUnknown, rec.SessionAuthorsSince = nil, false, time.Time{}
	rec.SessionAuthorsFor = rec.BusSession
}

// addSessionAuthor adds an author to the current incarnation's set: not
// twice, and past the cap only as the mark.
func (rec *SessionRecord) addSessionAuthor(a TaskRequester) {
	if rec.BusSession == "" {
		return
	}
	rec.currentSessionAuthors()
	for _, have := range rec.SessionAuthors {
		if have == a {
			return
		}
	}
	if len(rec.SessionAuthors) >= sessionAuthorCap {
		rec.SessionAuthorsUnknown = true
		return
	}
	if rec.SessionAuthorsSince.IsZero() {
		rec.SessionAuthorsSince = time.Now().UTC()
	}
	rec.SessionAuthors = append(rec.SessionAuthors, a)
}

// addTurnToSession adds the people behind text published to the current
// incarnation: the turn's requester and the steer authors its entry carries
// (TaskRef.SteerAuthors), the mark if those overflowed.
func (rec *SessionRecord) addTurnToSession(requester TaskRequester, steer []TaskRequester, steerOverflow bool) {
	if rec.BusSession == "" {
		return
	}
	rec.addSessionAuthor(requester)
	for _, a := range steer {
		rec.addSessionAuthor(a)
	}
	if steerOverflow {
		rec.SessionAuthorsUnknown = true
	}
}

// sessionAuthorsOf returns the current incarnation's set, with its mark and
// age, for a caller about to rotate the incarnation (the wake).
func (rec *SessionRecord) sessionAuthorsOf() (authors []TaskRequester, unknown bool, since time.Time) {
	if rec.BusSession == "" || rec.SessionAuthorsFor != rec.BusSession {
		return nil, false, time.Time{}
	}
	return append([]TaskRequester(nil), rec.SessionAuthors...), rec.SessionAuthorsUnknown, rec.SessionAuthorsSince
}

// seedSessionAuthors starts the current incarnation's set from another's.
// The age carried is the older of the two, so nothing outlives the bound.
func (rec *SessionRecord) seedSessionAuthors(authors []TaskRequester, unknown bool, since time.Time) {
	if rec.BusSession == "" {
		return
	}
	rec.currentSessionAuthors()
	for _, a := range authors {
		rec.addSessionAuthor(a)
	}
	rec.SessionAuthorsUnknown = rec.SessionAuthorsUnknown || unknown
	if !since.IsZero() && (rec.SessionAuthorsSince.IsZero() || since.Before(rec.SessionAuthorsSince)) {
		rec.SessionAuthorsSince = since
	}
}

// TaskRequester is the turn's requester as the target's allowlist is checked
// against it when this turn asks the gateway to mint a child task: the
// backend it came in on and its Subject, the author id normalized for that
// backend and HMAC'd under the install salt (requesterSubject). No plaintext
// id is stored; the allowlist entries are hashed the same way, so the check
// compares pseudonyms. On Google Chat it is the lowercased email's hash, so it
// can differ from Attribution's requester.subject (the raw id's hash, which
// the cross-surface audit join keys on); the two are not meant to join.
// It lives in the session-state KV and never reaches the
// bus; the bus carries Attribution. Cleared by the ask bound past AskTTL.
type TaskRequester struct {
	Backend string `json:"backend"`
	Subject string `json:"subject"`
}

// FreshPrompt is an open "/new" prompt: who sent the command (only their
// answer counts), when (it lapses after freshPromptTTL), and the prompt's
// message, edited in place to the outcome.
type FreshPrompt struct {
	Requester TaskRequester `json:"requester"`
	At        time.Time     `json:"at"`
	MessageID string        `json:"messageId,omitempty"`
}

// TaskRef names one historical task and the authority it ran under: the
// addressee, the correlation id that threads its envelopes, and the
// capability it was minted with. A cancel is rebuilt from these.
type TaskRef struct {
	ID        string `json:"id"`
	Addressee string `json:"addressee"`
	// Delivery is a schedule trigger's run's delivery, recorded at submit
	// (publishTriggerRun): the conversation's own Delivery is the newest
	// submission's, and a later run's must not route this one's report.
	// nil on every other task.
	Delivery *lib.ScheduleDelivery `json:"delivery,omitempty"`
	// TriggerStream and TriggerOrigin are a schedule trigger's run's
	// stream and origin, recorded at submit from the validated submission:
	// a builtin audit's stream is its audit id, by which the relay reads the
	// run's report from the report store (report_store.go). Empty on every
	// other task.
	TriggerStream string `json:"triggerStream,omitempty"`
	TriggerOrigin string `json:"triggerOrigin,omitempty"`
	// TriggerScript is a script run's script (#8282): the Script of the
	// trigger its grant binds, recorded at submit (publishTriggerRun). It is
	// what makes the task a script run, the one parent whose delegation may
	// ask for a script child (delegateEntryCheck) and whose delegate targets
	// list scripts (profileDelegateTargets). Empty on every other task, and
	// on a run recorded by a gateway from before the field, which then asks
	// for no script child.
	TriggerScript string `json:"triggerScript,omitempty"`
	// ScopeListingUnavailable records, on a scheduled run, that the
	// scopeClusters page its delegate tool was given at submit
	// (publishTriggerRun) listed no cluster and said it couldn't list them
	// all (scopeListingUnavailable, #9652). A run that then stores no report
	// is failed with scheduledCauseScopeListingUnavailable. False on every
	// other task, and on a run recorded or rewritten by a gateway from before
	// the field, which then keeps scheduledCauseNoStoredReport.
	ScopeListingUnavailable bool `json:"scopeListingUnavailable,omitempty"`
	// ScriptRounds is the delegation rounds a script run's parent was
	// advertised and is held to (Gateway.roundsFor): ceil(listed clusters /
	// width) under ScriptDelegationRoundsMax, from the scope sweep built when
	// the run was published, so the cap and the list it sweeps are one
	// snapshot. Zero on every other task.
	ScriptRounds int `json:"scriptRounds,omitempty"`
	// scriptLeftOut is what the run's sweep won't reach this run, carried
	// from publishTriggerRun's one build of the scope (scriptSweepParts) to
	// its delegateTargets part; it is never stored.
	scriptLeftOut *lib.DelegateLeftOut
	// SubmissionKey is the door's hash of the caller, the messageId and the
	// text of the turn that started this task (InboundMessage.SubmissionKey),
	// on a chain's root only. A repeat of it on the conversation is answered with
	// this task (matchSubmission). An older gateway drops it when it
	// rewrites the record, and a repeat then starts the task again.
	SubmissionKey string `json:"submissionKey,omitempty"`
	// RelayedSeqs are the stream sequences of this task's most recent
	// events the relay rendered (at most relayedSeqCap), written with the
	// render. A redelivered event found here was rendered by a gateway that
	// stopped or died before its ack landed, and is not rendered again.
	RelayedSeqs []uint64 `json:"relayedSeqs,omitempty"`
	// Tier is the tier a task addressed to an AgentProfile runs at; empty
	// for a task addressed to platform or a session. A profile task's child
	// runs at its tier (at read below an unattended task, #6744), and the child's end reaches it as a childResult on
	// its .in rather than as a wake (deliverChildResult).
	Tier string `json:"tier,omitempty"`
	// Scope is a profile task's scope, recorded at mint: its target's
	// cluster path, or the install's namespace scope for a task with no
	// target. Never empty on a profile task this gateway minted, so an
	// empty one on a profile parent means the scope and chain weren't
	// recorded, and its delegation is refused (#5686).
	Scope string `json:"scope,omitempty"`
	// ProfileChain is the profiles of the waiting profile tasks above a
	// profile task, nearest last, recorded at mint. A top submission, and
	// a profile task delegated from a session turn or a wake, heads its
	// chain and has none: neither a session nor a wake's ended child is a
	// profile task waiting open. Carried rather than walked, because the
	// bounded history can evict an ancestor and a walk would then miss it.
	ProfileChain []string `json:"profileChain,omitempty"`
	// Scheduled marks a profile task below a scheduled run (#6744): a child
	// of an unattended task, or of one marked. Carried down the chain at
	// mint, like ProfileChain, so a grandchild's profile is held to the
	// same card check as a child's even though both run at read.
	Scheduled bool `json:"scheduled,omitempty"`
	// ScheduledRun is the user schedule (<ns>/<name>) a task's chain runs
	// for (#5624, Track 7): set on a user schedule's run and carried down to
	// every task below it, so each mints the schedule's run claims
	// (runClaimsFor). Empty on every other task.
	ScheduledRun string `json:"scheduledRun,omitempty"`
	// CorrelationID is the task's, kept past ActiveTask so a cancel for a
	// task the record has released can still ride the task's own chain.
	// Empty on entries written before it was recorded.
	CorrelationID string `json:"correlationId,omitempty"`
	// Capability is the task's, kept past ActiveTask for the same reason
	// CorrelationID is: a cancel for a task the record has released still
	// carries the task's own authority rather than none. Nil on entries
	// written before the mint existed, which render `grants: null` — the
	// same block a pre-mint gateway sent, and no executor checks a cancel.
	Capability *capability.Ref `json:"capability,omitempty"`
	// ChangeRequested is the value the task was submitted with
	// (TaskParameters.ChangeRequested): true only for a turn that arrived
	// with IntentConfirm, and for the children and wakes of its chain,
	// which copy it from here rather than from anything the session wrote.
	// False on entries written before it existed.
	ChangeRequested bool `json:"changeRequested,omitempty"`
	// Interactive records that the task's grant carries the interactive run
	// claim (runClaimsFor), or that it is a session turn that qualifies for a
	// session turn credential, which claims the same (credentialed:
	// mintsSessionTurnCredential at a person's tier), whether or not the mint
	// itself succeeded: it is a person's own turn, which may do what only that
	// person's turn may
	// (#6791's schedule writes). A steer from anyone
	// but its requester is refused (steerTask), so no one else's text rides
	// that grant. Never copied to a child or a wake. False on entries written
	// before it existed, and on every task while the mint is off.
	Interactive bool `json:"interactive,omitempty"`
	// SessionCredential is the jti and expiry of the session turn credential
	// this task's submission carried (sessionTurnCredential), or its pod
	// fetched on a due turn (handleSessionCredentialAsk), kept until its
	// end is published (publishSessionTurnEnd), which clears it. Nil on every
	// other task, on a turn whose mint failed, and on entries written before
	// it existed; an older gateway drops it when it rewrites the record, and
	// that turn's credential then lasts until it expires.
	SessionCredential *SessionCredentialRef `json:"sessionCredential,omitempty"`
	// SessionCredentialDue marks a qualifying turn whose session pod was
	// started after its submission, so it carried the due marker rather than
	// a credential (#7878). The gateway mints that turn's credential once,
	// when its pod asks (handleSessionCredentialAsk), and clears the mark.
	// False on every other task and on entries written before it existed; an
	// older gateway drops it when it rewrites the record, and the pod's ask
	// is then refused: the turn runs without a credential, as before.
	SessionCredentialDue bool `json:"sessionCredentialDue,omitempty"`
	// InjectEvalAttributed marks a human session turn admitted through an
	// armed eval-only inject door with a verified eval: principal from
	// A2A_INJECT_PRINCIPAL_MAP and a non-empty memoryScope so in-turn
	// user-memory tool calls classify its scope identically to pre-turn recall
	// without storing plaintext principals.
	InjectEvalAttributed bool `json:"injectEvalAttributed,omitempty"`
	// InjectMemoryPrincipal, when set beside InjectEvalAttributed, holds the
	// HMAC'd scoped eval principal (g.ps.Hash(rawPrincipal + ":" + memoryScope))
	// so in-turn tool calls hit the same isolated bucket as pre-turn recall.
	InjectMemoryPrincipal string `json:"injectMemoryPrincipal,omitempty"`
	// InteractiveBelow marks a task minted below a turn whose grant carries
	// the interactive claim, and InteractiveOwner is that turn's requester:
	// the one person who may steer it (steerTask). Both are copied down the
	// chain when each task is minted, so the rule holds even once the turn's
	// own entry has left the history. The owner is a requester copy, so the
	// ask bound clears it past AskTTL like the others; the mark stays, so
	// the task then refuses every steer, as its turn's entry does once its
	// Requester is cleared. Neither marks anything on the task's grant.
	InteractiveBelow bool           `json:"interactiveBelow,omitempty"`
	InteractiveOwner *TaskRequester `json:"interactiveOwner,omitempty"`
	// WakeDelegate marks a wake the gateway let delegate again
	// (wakeMayDelegate): its pod is started with the delegate tool on
	// (delegateToolFor), and its submission's via says so to a reused pod's
	// adapter. False on every other entry, and on wakes written before it
	// existed, which ran without the tool.
	WakeDelegate bool `json:"wakeDelegate,omitempty"`
	// Canceled records that the gateway published a cancel for this task —
	// for the task holding the conversation, set only after the publish
	// succeeded. It is what lets a supervisor path reached long
	// after ActiveTask moved on (Sweep, routinely) tell "finishing a cancel
	// the requester asked for" (terminal `canceled`) from "the executor
	// died mid-work" (terminal `failed`) — assertion 13's distinction.
	// Two writers set it whether or not the cancel went out: a withdrawn
	// batch child (withdrawBatch) and a task the tree-wide stop reached
	// (stopTree), so its writes are dropped either way; CancelUnsent says
	// which. Either way the task counts as running until it ends.
	Canceled bool `json:"canceled,omitempty"`
	// CancelUnsent marks a task the gateway marked Canceled whose cancel
	// never reached the bus (a withdrawn batch child, a task the tree-wide
	// stop reached). Its writes are dropped as any canceled task's are, and
	// a later stop (stopTree), or the next turn's heal (healStoppedTasks),
	// re-sends its cancel, which clears the mark, as its terminal does. The
	// history cap never evicts it (trimHistory).
	CancelUnsent bool `json:"cancelUnsent,omitempty"`
	// StopPending marks a task the tree-wide stop canceled (stopTree), or
	// whose re-sent cancel went out, whose
	// terminal the relay hasn't delivered: relayTerminal clears it, and the
	// heal ends a task still marked once its terminal is on the stream or it
	// has produced nothing past FirstEventGrace (healStoppedTasks).
	StopPending bool `json:"stopPending,omitempty"`
	// QuietCancel marks a cancel that answers for itself (cancelTaskVoiced):
	// Slack's Stop button with one reply of its own, Google Chat's button
	// and typed stop on the task's line (chat_stop_press.go), so the relay
	// posts no "canceled" line for the task's terminal.
	QuietCancel bool `json:"quietCancel,omitempty"`
	// TerminalObserved marks that observeTaskTerminal has already been called
	// for this task (e.g. by healActiveTask when recovering a stale terminal
	// from the stream), so a queued or redelivered relayTerminal does not
	// double-count in task_terminals_total.
	TerminalObserved bool `json:"terminalObserved,omitempty"`
	// endedUnread marks, for one heal pass and never in the store (it is
	// unexported, so JSON skips it), a profile parent whose own terminal the
	// heal found on its stream before handling it (healActiveTask): its
	// batch's ends are booked but none is sent to it (profileParentListens).
	// TerminalObserved isn't used for that, since its delivery path reads
	// the mark as "observed earlier".
	endedUnread bool
	// Requester, Attribution and StartedAt are what a child task minted on
	// this turn's behalf, or the wake-up turn after it, inherits: the
	// allowlist is checked against Requester, the child's authority block is
	// Attribution with fresh grants, and StartedAt is what the AskTTL pass
	// ages them by. Nil/zero on entries written before the fields existed.
	Requester   *TaskRequester  `json:"requester,omitempty"`
	Attribution json.RawMessage `json:"attribution,omitempty"`
	StartedAt   time.Time       `json:"startedAt,omitzero"`
	// SteerAuthors are the humans who steered this turn other than its
	// requester, stored as Requester is (backend and requesterSubject: hashed,
	// never the id), deduplicated, at most steerAuthorCap. Anyone in the room
	// can steer a running turn, so a delegation from it is checked against
	// each of them as well as the requester. A child carries its parent's, a
	// wake its parent's and its child's, so a later delegation in the chain
	// is checked against everyone who shaped it. SteerAuthorsOverflow marks a
	// turn steered by more people than the cap holds; its delegation is
	// refused rather than checked against a list that dropped someone.
	// Cleared with Requester by the ask bound.
	SteerAuthors         []TaskRequester `json:"steerAuthors,omitempty"`
	SteerAuthorsOverflow bool            `json:"steerAuthorsOverflow,omitempty"`
	// Role, ParentTaskID, Children and Depth are the delegation chain. A
	// child is minted on a session turn's request and names it as parent; a
	// wake turn is started on the child's terminal and names the child. Depth
	// counts delegations: a child's is its parent's plus one, a wake inherits
	// its child's, and a turn at the bound may not delegate again. Children
	// holds every child the turn's request minted: one, or each of a batch
	// (mintBatch). Role, ParentTaskID and
	// Depth are empty on a human turn, and Children is empty on one that did
	// not delegate; all four are empty on entries written before they
	// existed.
	// StatusMsgID is the rolling-line message of a turn that delegated:
	// the child takes ActiveTask, and with it the only other copy, so the
	// parent's line is kept here to close on the parent's terminal
	// (relayTerminal) or return to the active task (deliverChildResult).
	// A batch child, which never takes ActiveTask, keeps its own line here too.
	StatusMsgID string `json:"statusMsgId,omitempty"`
	// Lineless marks a task started with no rolling line at all: its
	// backend shows task status itself (startTaskWith). A canceled one has
	// no line to close at 🛑, so its terminal posts its one "🛑 canceled"
	// (relayTerminal). Entries written before it read false, as before.
	Lineless bool `json:"lineless,omitempty"`
	// SessionLine marks a session turn that keeps its rolling line on a
	// backend that shows task status itself (sessionTurnKeepsLine): the
	// line shows the turn's state alone and ends on the end's glyph
	// (fixedStatusLine). Recorded at start, so the relay never re-derives it.
	SessionLine bool `json:"sessionLine,omitempty"`
	// LineNote is the task's "(delegated to <addressee>)" note, kept on
	// the entry so a batch child, an ending parent (relayTerminal), or a
	// profile parent restored after its child ends (deliverChildResult)
	// keeps its line note.
	LineNote     string   `json:"lineNote,omitempty"`
	Role         string   `json:"role,omitempty"`
	ParentTaskID string   `json:"parentTaskId,omitempty"`
	Children     []string `json:"children,omitempty"`
	Depth        int      `json:"depth,omitempty"`
	// RootTaskID is the human (or door) turn a delegation chain started
	// from: a human turn's own id, copied to its child and the wake after
	// it, and down a longer chain unchanged. The adapter's observers know
	// the whole chain by it (observedAs). Empty on entries written before
	// it existed, which read as their own root.
	RootTaskID string `json:"rootTaskId,omitempty"`
	// Request is the human's text that started the chain, capped at
	// wakeAskCap: a human turn's own message, and a wake's copy of its
	// delegating turn's, so a wake of a wake still reads the human's
	// question rather than the gateway-authored text of the wake before
	// it. The wake opens with it (wakeText), because its pod starts with
	// no memory. This is user CONTENT at rest on the bus, deliberately,
	// under the same posture as ActiveTask.Ask: the same text already rides
	// the TASKS stream in the submission envelope for the whole retention
	// window, the gateway is the only user granted $KV.session-state.>, and
	// the bucket keeps one revision. It outlives the terminal event (the
	// wake needs it after the turn ends), so the independent age bound is
	// the whole bound: AskTTL clears it with the requester copy
	// (boundAskCopyAt). Empty on entries written before it existed, on a
	// child, and once cleared.
	Request string `json:"request,omitempty"`
	// ChainEnd is set on a child whose end started no wake: the root
	// terminal observeChildEnd announced, kept so the read route reports
	// the same end for a settled chain (probeConversation). Nil otherwise.
	ChainEnd *ChainEnd `json:"chainEnd,omitempty"`
	// DelegationEnd is the reason a session turn that asked to delegate
	// minted no child: `reason: delegation-refused - <the room's notice>`
	// for a refusal, `reason: delegation-not-started - <why>` otherwise
	// (the child could not reach the bus, the turn was stopped, the request
	// was malformed, lost or unreadable). Written when the outcome is known
	// (handleDelegateRequest, settleHandOff). The turn's own `completed` is
	// then only the hand-off line, which is never a deliverable: toward an
	// observer the turn ends failed with this reason and delivers nothing
	// (handOffEnd), and the read route reports the same. Empty otherwise.
	DelegationEnd string `json:"delegationEnd,omitempty"`
	// CardsAnswer, on a chain's root entry, records that a task of the chain
	// handed the ask to kanban cards (cardsPending or handedOff at its
	// terminal): a card's report answers the ask, so no relay answer in the
	// chain, the wake's included, carries rating controls (answer feedback).
	CardsAnswer bool `json:"cardsAnswer,omitempty"`
	// AskMessageID is the backend id of the human message that started the
	// chain, on its root entry only: the message the chain's mark is drawn
	// on (spec-a2a-payloads.md, "mark"). Mark is the reaction state last
	// drawn there, so the next mark draws only the difference, across a
	// restart too. Both empty on a child, a wake, an entry written before
	// they existed, and a chain whose root was evicted from the history cap
	// (whose marks then draw nothing).
	AskMessageID string     `json:"askMessageId,omitempty"`
	Mark         *MarkState `json:"mark,omitempty"`
	// NotifyKeys are the update keys of the conversation notifies whose
	// marks belong to this chain, on its root entry only: a key is bound to
	// the conversation's latest chain the first time a notify carrying it
	// and a mark arrives, and every later mark with that key marks this
	// chain's ask, whatever chain has started since (applyNotifyMark). At
	// most notifyUpdateKeysMax, the least recently used dropped first, as
	// the notifier keeps its keys. MarkedAt is when Mark was last drawn,
	// what bounds an older ask's hold on the Agent Session (sessionMark).
	NotifyKeys []string  `json:"notifyKeys,omitempty"`
	MarkedAt   time.Time `json:"markedAt,omitzero"`
	// CardsPending, on the root entry of a console chain or of one whose
	// backend takes the mark (HandOffObserver, the inject door), records
	// that a task of the chain handed work to kanban cards
	// (lib.ArtifactHandoff) and the chain's end has not been told yet: the
	// console's terminal frame tells its client to wait for the cards'
	// reports (consoleFrame), the inject door marks the terminal entry
	// (observeTaskTerminal), and either takes the mark. On the record,
	// beside CardsAnswer, so several children can set it, the chain's end
	// takes it once, and a gateway restarted in between still tells the end
	// with it. False otherwise.
	CardsPending bool `json:"cardsPending,omitempty"`
	// BatchSize, on a turn whose delegate request was a batch of two or
	// more, is how many children the batch asked for. It is written in one
	// record write before any child is published (mintBatch), so a record
	// with fewer children than this is a batch a gateway stopped partway
	// through, which the request's redelivery, or the heal's read of it from
	// the stream, finishes or withdraws (handleDelegateRequest's resuming case). Zero on every other
	// turn, a batch of one included.
	BatchSize int `json:"batchSize,omitempty"`
	// BatchIndex, Target and BatchEnd are a batch child's, for a batch of
	// two or more: its entry's place in the batch, from 1; its parameters as
	// the wake and a status name it (cluster=web-1, ...), empty for a child
	// with none; and how it ended, written when it ends, which the wake
	// reads once every sibling has one (batchChildEnded). Zero and nil on
	// every other entry.
	BatchIndex int       `json:"batchIndex,omitempty"`
	Target     string    `json:"target,omitempty"`
	BatchEnd   *BatchEnd `json:"batchEnd,omitempty"`
	// BatchRound is, on a profile parent's child (single or batch), the
	// delegation round whose request minted it, from 1; 0 is read as 1, and
	// is all a record holds outside a script run's later rounds. Its ends carry
	// it (lib.ChildResult.Round), and batchChildren reads a parent's current
	// round's children by it.
	BatchRound int `json:"batchRound,omitempty"`
	// DelegationRound is, on a profile parent, the round of the latest
	// delegate request the gateway handled for it, from 1: every request
	// that passes the round checks uses one, minted or refused
	// (handleDelegateRequest). 0 on a task that hasn't delegated, and on a
	// record written before rounds, whose count roundsUsed reads from the
	// request's marks instead. A refusal for having used every round stores
	// nothing, so repeated asks past the cap don't grow it.
	//
	// Children, BatchSize, DelegationEnd and the fan-out spot check mean the
	// current round; a new round moves Children to EarlierChildren and
	// clears the rest (startDelegationRound), so every batch path reads one
	// round. EarlierChildren holds the finished rounds' children, at most
	// roundsFor(parent) x widthFor(parent) ids, for the stop walks
	// (taskChildren). Only a script run's parent (ScriptRounds) takes more
	// than one round, so only its record carries either field past its
	// first request. A gateway before rounds drops both on a rewrite: the
	// run falls back to one round, and that gateway's stop walk no longer
	// reaches the earlier rounds' children.
	DelegationRound int      `json:"delegationRound,omitempty"`
	EarlierChildren []string `json:"earlierChildren,omitempty"`
	// WaitClosedRound is, on a profile parent, the latest delegation round
	// whose wait its executor said it closed (lib.ChildWait.Closed): its
	// children's results were delivered, or its deadline reserve delivered
	// without some. A child of that round or an earlier one ending later is
	// one the parent drops, so its answer posts to the room
	// (profileParentWaitsOn, #7904). 0 while no wait has closed, and on a
	// worker too old to say.
	WaitClosedRound int `json:"waitClosedRound,omitempty"`
}

// markWaitClosed records that a profile parent's executor closed its wait
// on round (lib.ChildWait.Closed). It never moves the mark back.
func (rec *SessionRecord) markWaitClosed(taskID string, round int) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID && round > rec.Tasks[i].WaitClosedRound {
			rec.Tasks[i].WaitClosedRound = round
		}
	}
}

// roundOf is a round as the record holds it: 0 (unset) is round one.
func roundOf(r int) int {
	if r < 1 {
		return 1
	}
	return r
}

// roundsUsed is how many delegation rounds a profile parent has used. The
// stored count when there is one (DelegationRound); otherwise, on a record
// written before rounds, one once its request ended (DelegationEnd) or minted
// its child or whole batch, and none before. A batch cut short and being
// finished is still its round.
func roundsUsed(parent TaskRef) int {
	if parent.DelegationRound > 0 {
		return parent.DelegationRound
	}
	if parent.DelegationEnd != "" || (len(parent.Children) > 0 && parent.batchComplete()) {
		return 1
	}
	return 0
}

// currentRoundOf is the delegation round a parent on the record is in: its
// DelegationRound, read as one when unset or when the parent isn't on the
// record.
func currentRoundOf(rec *SessionRecord, parentID string) int {
	if parent, ok := rec.TaskRefFor(parentID); ok {
		return roundOf(parent.DelegationRound)
	}
	return 1
}

// taskChildren is every child a task has minted, every round's: the stop
// walks reach a finished round's children too.
func (ref TaskRef) taskChildren() []string {
	if len(ref.EarlierChildren) == 0 {
		return ref.Children
	}
	return append(slices.Clone(ref.EarlierChildren), ref.Children...)
}

// startDelegationRound begins a profile parent's next delegation round:
// round is the round number it now holds. The finished round's children move
// to EarlierChildren, and the round-scoped fields (BatchSize, DelegationEnd)
// clear, so the batch paths read the new round alone.
func (rec *SessionRecord) startDelegationRound(taskID string, round int) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID != taskID {
			continue
		}
		t := &rec.Tasks[i]
		t.EarlierChildren = append(t.EarlierChildren, t.Children...)
		t.Children, t.BatchSize, t.DelegationEnd = nil, 0, ""
		t.DelegationRound = round
		return
	}
}

// BatchEnd is how a fan-out child ended, kept on its entry until the wake
// that carries every sibling's (batchChildEnded). Text is the child's result
// for completed, its question for input-required, and its reason otherwise,
// already cut to the child's share of the wake (batchShare) and marked when
// cut, so the record holds at most one wake's worth across the batch. Text
// is a content copy: it is cleared once the wake is on the bus (wakeBatch),
// or at AskTTL from the child's start for a wake that hasn't run
// (boundAskCopyAt), since the record outlives the stream copy; the rest of
// the end stays for the batch's accounting.
// Stopped is a child the gateway had sent a cancel to before it ended, which
// does not wake the session on its own. Unposted is a result the room was
// not shown whole (the heal found it), and Cards a child that handed work to
// kanban cards, both read by the wake as a single child's are.
type BatchEnd struct {
	State    lib.TaskState  `json:"state"`
	Text     string         `json:"text,omitempty"`
	Source   TerminalSource `json:"source,omitempty"`
	Stopped  bool           `json:"stopped,omitempty"`
	Unposted bool           `json:"unposted,omitempty"`
	Cards    bool           `json:"cards,omitempty"`
	// Unsent marks a profile parent's batch child whose end couldn't be
	// published to the parent: Text is kept, and the heal sends it again
	// (healProfileBatch) and clears this, or the ask bound drops the end
	// with its text past AskTTL (TaskRef.clearBatchText).
	Unsent bool `json:"unsent,omitempty"`
}

// fanOut reports a turn whose request was a batch of two or more children.
func (ref TaskRef) fanOut() bool {
	return ref.BatchSize >= 2
}

// batchChildren is the record's entries for the children of a fan-out
// parent, in the order they are on the record.
func (rec *SessionRecord) batchChildren(parentID string) []TaskRef {
	// The parent's current round only: an earlier round's children are
	// that round's, ended before this one began.
	round := currentRoundOf(rec, parentID)
	var out []TaskRef
	for _, ref := range rec.Tasks {
		if ref.Role == taskRoleChild && ref.ParentTaskID == parentID && ref.BatchIndex > 0 && roundOf(ref.BatchRound) == round {
			out = append(out, ref)
		}
	}
	return out
}

// batchLeft is how many of a fan-out parent's planned children have not
// ended: those still to be minted and those on record with no BatchEnd. A
// withdrawn batch (DelegationEnd) mints nothing more, so only the children
// it kept on the record count: the last of them to end ends the chain.
func (rec *SessionRecord) batchLeft(parent TaskRef) int {
	left := parent.BatchSize
	if parent.DelegationEnd != "" {
		left = len(rec.batchChildren(parent.ID))
	}
	for _, k := range rec.batchChildren(parent.ID) {
		if k.BatchEnd != nil {
			left--
		}
	}
	return max(left, 0)
}

// fanOutPending reports a fan-out parent whose batch is still running: a
// batch of two or more, not withdrawn (DelegationEnd), with a child still to
// end or to mint. Its parent holds the conversation's active slot until the
// last child ends (relayTerminal, batchChildEnded).
func (rec *SessionRecord) fanOutPending(taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ref.fanOut() && ref.DelegationEnd == "" && rec.batchLeft(ref) > 0
}

// endedBatchEntries is the recorded end of each entry of taskID's batch whose
// child has ended, read before a withdrawal drops those children from the
// record: an end already sent gets nothing more, and an end recorded Unsent
// is sent as recorded (endWithdrawnProfileBatch).
func (rec *SessionRecord) endedBatchEntries(taskID string) map[int]TaskRef {
	ended := map[int]TaskRef{}
	for _, k := range rec.batchChildren(taskID) {
		if k.BatchEnd != nil {
			ended[k.BatchIndex] = k
		}
	}
	return ended
}

// profileTask reports a task addressed to an AgentProfile, which waits open
// for its children rather than being woken (it has a tier).
func (rec *SessionRecord) profileTask(taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ref.Tier != ""
}

// batchComplete reports a turn whose batch has every planned child on the
// record: true for any turn that did not ask for a batch of two or more.
func (ref TaskRef) batchComplete() bool {
	return !ref.fanOut() || len(ref.Children) >= ref.BatchSize
}

// setBatchEnd records how the batch child taskID ended.
func (rec *SessionRecord) setBatchEnd(taskID string, end *BatchEnd) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].BatchEnd = end
		}
	}
}

// clearBatchText clears the result text from every ended child of the
// fan-out parent parentID, keeping the rest of each end (BatchEnd).
func (rec *SessionRecord) clearBatchText(parentID string) {
	for i := range rec.Tasks {
		ref := &rec.Tasks[i]
		if ref.ParentTaskID == parentID && ref.BatchEnd != nil && ref.BatchEnd.Text != "" {
			ref.clearBatchText()
		}
	}
}

// clearBatchText clears the entry's result text, on a copy of its end, so
// an end shared with a caller's TaskRef is left as it was.
func (ref *TaskRef) clearBatchText() {
	end := *ref.BatchEnd
	end.Text = ""
	// An end not sent yet is dropped with its text: past AskTTL it can't be
	// sent any more (the same bound clears the parent's attribution, which a
	// send needs), and a resend of what is left would read as a result. The
	// parent's own deadline bounds its wait, as for an end a restart drops.
	end.Unsent = false
	ref.BatchEnd = &end
}

// markCardsPending marks a chain's root (CardsPending): a console chain's,
// or one whose backend takes the mark (Gateway.observesHandOffs).
func (rec *SessionRecord) markCardsPending(rootID string) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == rootID {
			rec.Tasks[i].CardsPending = true
		}
	}
}

// takeCardsPending reports the root's CardsPending mark and clears it, so
// the chain's end frames it once.
func (rec *SessionRecord) takeCardsPending(rootID string) bool {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == rootID && rec.Tasks[i].CardsPending {
			rec.Tasks[i].CardsPending = false
			return true
		}
	}
	return false
}

// trimHistory holds rec.Tasks to taskHistoryCap, dropping the oldest entries
// first, but never a live node of a fan-out still running, withdrawn or
// not, while a child it counts (batchLeft) has yet to end: its parent, the
// chain's root and every child, ended or not, since the wake reads each
// child's end and the root carries the chain's mark. Nor the active task's
// entry, nor a stopped task not yet seen to end (CancelUnsent, or Canceled
// with StopPending), which may still run. A history whose live nodes alone
// pass the cap keeps them all; a batch holds at most lib.DelegateBatchReadMax
// children, so that is bounded. It returns the ids it dropped, whose door
// task entries go with them (doorTaskPrefix).
func (rec *SessionRecord) trimHistory() []string {
	over := len(rec.Tasks) - taskHistoryCap
	if over <= 0 {
		return nil
	}
	live := map[string]bool{}
	if rec.ActiveTask != nil {
		live[rec.ActiveTask.TaskID] = true
		// The active task's ancestors too: a one-child round hands the active
		// slot to the child, and its parent, which a script run's earlier
		// rounds can leave as the oldest entry, takes the child's end back.
		for id, seen := rec.ActiveTask.TaskID, 0; seen <= len(rec.Tasks); seen++ {
			ref, ok := rec.TaskRefFor(id)
			if !ok {
				break
			}
			if ref.RootTaskID != "" {
				live[ref.RootTaskID] = true
			}
			if ref.ParentTaskID == "" {
				break
			}
			live[ref.ParentTaskID] = true
			id = ref.ParentTaskID
		}
	}
	for _, ref := range rec.Tasks {
		// A stopped task not yet seen to end may still run: its cancel to
		// re-send (CancelUnsent), or its end to heal (StopPending).
		if ref.CancelUnsent || (ref.Canceled && ref.StopPending) {
			live[ref.ID] = true
		}
		// Not fanOutPending: a withdrawn batch (DelegationEnd) whose kept
		// child still runs is live too, since that child's end is the
		// chain's (batchLeft counts it).
		if !ref.fanOut() || rec.batchLeft(ref) == 0 {
			continue
		}
		live[ref.ID], live[ref.rootID()] = true, true
		for _, k := range rec.batchChildren(ref.ID) {
			live[k.ID] = true
		}
	}
	kept := make([]TaskRef, 0, len(rec.Tasks)-over)
	var dropped []string
	for _, ref := range rec.Tasks {
		if over > 0 && !live[ref.ID] {
			over--
			dropped = append(dropped, ref.ID)
			continue
		}
		kept = append(kept, ref)
	}
	rec.Tasks = kept
	return dropped
}

// handOffEnd is the one rule for a session turn's own end when it asked to
// delegate: the hand-off line ("delegated to <addressee>") is never a
// deliverable. For a turn with a DelegationEnd and no child, a `completed`
// is replaced by failed with that reason, and nothing is delivered (the
// caller skips the deliverable when ok). Any other state stands, and a turn
// that minted a child ends quietly as the chain's parent (observedAs).
// relayTerminal, the heal and the read route all decide through it, after
// settleHandOff has written what the stream shows.
//
// Not for a task submitted to an AgentProfile (Tier set): a refused
// delegation doesn't end it, and its `completed` is a real result of its own.
// Not for a wake either: a wake the gateway let delegate again (#6861) writes
// the person's answer from what came back, so a refused second step leaves
// that answer standing, with the refusal notice beside it, rather than
// failing the turn with nothing delivered.
func (rec *SessionRecord) handOffEnd(taskID string, state lib.TaskState) (lib.TaskState, string, bool) {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok || ref.Tier != "" || ref.Role == taskRoleWake || ref.DelegationEnd == "" || len(ref.Children) > 0 || state != lib.StateCompleted {
		return state, "", false
	}
	return lib.StateFailed, ref.DelegationEnd, true
}

// handOffOnly reports whether a completed turn's result is only its hand-off
// line, already said elsewhere in the room: the turn minted children, each
// child has a status line in the room (which names the delegation, "(delegated
// to platform)"), and the turn's text is what the worker writes when a turn
// ends on a delegation ("delegated to <addressee>", or "delegated N tasks to
// …" for a batch). The room doesn't get that line as an answer (#8908). A
// turn that wrote anything else keeps its post, and so does one with a child
// that has no line: a Lineless child (a backend that shows task status itself
// gives it none) is minted with no line id, and so is one whose placeholder
// post failed; there the hand-off line is the room's only sign of the
// delegation.
func (rec *SessionRecord) handOffOnly(taskID, result string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok || ref.Tier != "" || len(ref.Children) == 0 || !handOffLine.MatchString(strings.TrimSpace(result)) {
		return false
	}
	for _, id := range ref.Children {
		child, ok := rec.TaskRefFor(id)
		if !ok {
			return false
		}
		// The child's line id: the active task's for a single child, the
		// child's own entry's for a batch child (started KeepActive, which
		// never holds the active slot). None means its placeholder post failed
		// or the child gave up the slot before this terminal, so the room may
		// have seen nothing of it, and the hand-off line posts.
		line := child.StatusMsgID
		if rec.ActiveTask != nil && rec.ActiveTask.TaskID == id {
			line = rec.ActiveTask.StatusMsgID
		}
		if line == "" {
			return false
		}
	}
	return true
}

// refusedHandOff reports whether a completed turn ended on a request the
// gateway refused: the turn minted no child and its entry carries the refusal
// (refusedEnd). When its result is only the refused request's hand-off line
// (heldRefusalLine), nothing was delegated, so the room doesn't get that line
// as an answer; the refusal's notice is the turn's one post. A turn whose
// request ended for any other reason keeps its post: it has no notice to post
// in its place.
func (rec *SessionRecord) refusedHandOff(taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ref.Tier == "" && len(ref.Children) == 0 &&
		strings.HasPrefix(ref.DelegationEnd, refusedEnd(""))
}

// handOffLine is the worker's hand-off text exactly (worker-adapter
// delegatedTo): one addressee, or a count and the distinct addressees.
var handOffLine = regexp.MustCompile(`^delegated (?:to [A-Za-z0-9._-]+|[0-9]+ tasks to [A-Za-z0-9._-]+(?:, [A-Za-z0-9._-]+)*)$`)

// markDelegationEnd records why the task's delegate request minted no child,
// keeping the first reason recorded.
func (rec *SessionRecord) markDelegationEnd(taskID, reason string) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID && rec.Tasks[i].DelegationEnd == "" {
			rec.Tasks[i].DelegationEnd = reason
		}
	}
}

// ChainEnd is a delegation chain's root terminal as the gateway announced it
// when no wake followed the child.
type ChainEnd struct {
	State  lib.TaskState  `json:"state"`
	Source TerminalSource `json:"source"`
	Reason string         `json:"reason,omitempty"`
}

// rootID is the id the entry's chain is known by outside the gateway.
func (ref TaskRef) rootID() string {
	if ref.RootTaskID != "" {
		return ref.RootTaskID
	}
	return ref.ID
}

// Task roles on TaskRef.Role; the empty role is a human turn.
const (
	taskRoleChild = "child"
	taskRoleWake  = "wake"
)

// steerAuthorCap bounds TaskRef.SteerAuthors. Past it the entry is marked
// (SteerAuthorsOverflow) and its delegation refused: dropping an author
// silently would let the one it dropped through the check.
const steerAuthorCap = 8

// addSteerAuthor records a steer author on the entry: not the requester, not
// twice, and past the cap only as the overflow mark.
func (ref *TaskRef) addSteerAuthor(a TaskRequester) {
	if ref.Requester != nil && *ref.Requester == a {
		return
	}
	for _, have := range ref.SteerAuthors {
		if have == a {
			return
		}
	}
	if len(ref.SteerAuthors) >= steerAuthorCap {
		ref.SteerAuthorsOverflow = true
		return
	}
	ref.SteerAuthors = append(ref.SteerAuthors, a)
}

// carrySteerAuthors adds every steer author of from (and its overflow mark)
// to ref: how a child takes its parent's and a wake its parent's and child's.
func (ref *TaskRef) carrySteerAuthors(from TaskRef) {
	for _, a := range from.SteerAuthors {
		ref.addSteerAuthor(a)
	}
	ref.SteerAuthorsOverflow = ref.SteerAuthorsOverflow || from.SteerAuthorsOverflow
}

// recordSteerAuthor adds a steer author to the history entry of taskID.
func (rec *SessionRecord) recordSteerAuthor(taskID string, a TaskRequester) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].addSteerAuthor(a)
			return
		}
	}
}

// MarkCanceled records a published cancel against the task's history entry.
func (rec *SessionRecord) MarkCanceled(taskID string) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].Canceled = true
			return
		}
	}
}

// markQuietCancel records that taskID's cancel answers for itself: a Stop
// button on Slack, Google Chat or Teams, or a stop typed on Google Chat or
// Teams (TaskRef.QuietCancel).
func (rec *SessionRecord) markQuietCancel(taskID string) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].QuietCancel = true
			return
		}
	}
}

// MarkTerminalObserved records that observeTaskTerminal has been called
// for the task, preventing double-counting if a queued relay terminal follows.
func (rec *SessionRecord) MarkTerminalObserved(taskID string) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].TerminalObserved = true
			return
		}
	}
}

// setEndedUnread sets the task entry's endedUnread mark (TaskRef).
func (rec *SessionRecord) setEndedUnread(taskID string, ended bool) {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].endedUnread = ended
			return
		}
	}
}

// TaskRefFor returns the history entry for a task this conversation has
// held, active or not.
func (rec *SessionRecord) TaskRefFor(taskID string) (TaskRef, bool) {
	for _, ref := range rec.Tasks {
		if ref.ID == taskID {
			return ref, true
		}
	}
	return TaskRef{}, false
}

// correlationFor is the correlation id the record holds for taskID, for a
// log line: the card-stop control's, the active task's or the history
// entry's. It is "" for a task the record does not hold, and for an entry
// written before the id was recorded. The value is the gateway's own, never
// one an inbound envelope carried.
func (rec *SessionRecord) correlationFor(taskID string) string {
	if run := rec.CardStop; run != nil && run.TaskID == taskID {
		return run.CorrelationID
	}
	if active := rec.ActiveTask; active != nil && active.TaskID == taskID {
		return active.CorrelationID
	}
	return correlationIn(rec.Tasks, taskID)
}

// correlationIn is the correlation id entries holds for taskID, or "".
func correlationIn(entries []TaskRef, taskID string) string {
	for _, ref := range entries {
		if ref.ID == taskID {
			return ref.CorrelationID
		}
	}
	return ""
}

// observedAs is the task id the adapter's observers know taskID by, and
// whether taskID's own end is the end they are told. A delegation chain is
// one task to them, its root (TaskRef.RootTaskID): a child is never named,
// and neither is a turn that delegated, whose end is not the chain's. Every
// other turn's end is its root's - a human turn is its own root, and a
// wake that did not delegate ends the chain it continues. A turn addressed
// to an AgentProfile ends its chain even when it delegated: it waits open
// for its children and ends after them. An id the record does not hold is
// passed through as it is.
func (rec *SessionRecord) observedAs(taskID string) (id string, ends bool) {
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		return taskID, true
	}
	return ref.rootID(), ref.Role != taskRoleChild && (len(ref.Children) == 0 || ref.Tier != "")
}

// delegationHandled reports whether the task's history entry shows a
// delegate request of its was handled: a child linked, or a reason it
// minted none (DelegationEnd). Both are written to the record when they are
// made (startTaskWith's write for a mint, handleDelegateRequest's for the
// rest), so the record holds either from the moment the request is decided.
//
// A batch is handled once every child it planned is on the record
// (BatchSize): one a gateway stopped partway through is still to finish, so
// its request is read again (handleDelegateRequest's resuming case).
func (rec *SessionRecord) delegationHandled(taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ((len(ref.Children) > 0 && ref.batchComplete()) || ref.DelegationEnd != "")
}

// mayHaveUnhandledDelegate reports whether the task is a session turn - not
// a child, addressed to the record's own bus session - whose entry shows no
// delegate request handled: the only kind of task whose fold can carry a
// delegate request still to run, a batch cut short by a restart included.
func (rec *SessionRecord) mayHaveUnhandledDelegate(taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ref.Role != taskRoleChild && rec.BusSession != "" && ref.Addressee == rec.BusSession &&
		!rec.delegationHandled(taskID)
}

// chainLast follows a delegation chain from the turn that started it to its
// last task: down each turn's last child to the wake that child started, until
// a turn that did not delegate (the wake that ends the chain) or a child no
// wake followed. false when root did not delegate, is a profile task (its
// own end, as observedAs has it), or a link has fallen off the history cap.
//
// A fan-out turn's children share one wake, started by whichever ended last,
// so its step is that wake; with none yet, the child carrying the chain's
// end (observeChainEnd) when the chain ended without one, or else a child
// still running.
func (rec *SessionRecord) chainLast(root TaskRef) (TaskRef, bool) {
	// A profile task is the end of its own chain, children or not
	// (observedAs): it waits open for them and ends after them, so its own
	// stream is the chain's end, and nothing below it wakes it.
	if root.Tier != "" {
		return TaskRef{}, false
	}
	cur := root
	for steps := 0; len(cur.Children) > 0 && steps <= taskHistoryCap; steps++ {
		if cur.fanOut() {
			next, wake, ok := rec.fanOutStep(cur)
			if !ok {
				return TaskRef{}, false
			}
			if !wake {
				return next, true
			}
			cur = next
			continue
		}
		child, ok := rec.TaskRefFor(cur.Children[len(cur.Children)-1])
		if !ok {
			return TaskRef{}, false
		}
		wake, ok := rec.wakeOf(child.ID)
		if !ok {
			return child, true
		}
		cur = wake
	}
	return cur, cur.ID != root.ID
}

// fanOutStep is chainLast's step from a fan-out turn: the wake one of its
// children started (wake true), or else the child to report, the one with
// the chain's end or the last still running. false when a child has fallen
// off the history cap.
func (rec *SessionRecord) fanOutStep(parent TaskRef) (TaskRef, bool, bool) {
	var running TaskRef
	for _, id := range parent.Children {
		child, ok := rec.TaskRefFor(id)
		if !ok {
			return TaskRef{}, false, false
		}
		if wake, ok := rec.wakeOf(id); ok {
			return wake, true, true
		}
		if child.ChainEnd != nil {
			return child, false, true
		}
		if child.BatchEnd == nil || running.ID == "" {
			running = child
		}
	}
	return running, false, true
}

// wakeOf is the wake a child's end started, if any.
func (rec *SessionRecord) wakeOf(childID string) (TaskRef, bool) {
	for _, ref := range rec.Tasks {
		if ref.Role == taskRoleWake && ref.ParentTaskID == childID {
			return ref, true
		}
	}
	return TaskRef{}, false
}

// TaskCanceled reports whether a cancel for the task is on the stream (see
// TaskRef.Canceled).
func (rec *SessionRecord) TaskCanceled(taskID string) bool {
	for _, ref := range rec.Tasks {
		if ref.ID == taskID {
			return ref.Canceled
		}
	}
	return false
}

// AddressedToOwnSession reports whether tasks currently go to the
// conversation's own bus session (an incarnation the gateway spawns)
// rather than a fixed executor — true on the standing session route AND
// during a one-shot Delegate from a fixed-route conversation, which is why
// it is not the SessionRouted field: the two executors differ on steers
// (the fixed executor queues and answers them as further turns, a session
// worker absorbs them at its next turn boundary), so the steer
// acknowledgement conditions on where the task actually runs, not on the
// standing route.
func (rec *SessionRecord) AddressedToOwnSession() bool {
	return rec.BusSession != "" && rec.Addressee == rec.BusSession
}

// AddresseeFor returns the addressee a task was published to. Session
// addressees rotate per incarnation and Delegate re-homes the record, so
// rec.Addressee only says where the LATEST task went; a straggler's replay
// must use the addressee its own subjects carried. Unknown tasks fall back
// to the record's current addressee.
func (rec *SessionRecord) AddresseeFor(taskID string) string {
	for _, ref := range rec.Tasks {
		if ref.ID == taskID {
			return ref.Addressee
		}
	}
	return rec.Addressee
}

const taskHistoryCap = 50

// Registry is the KV-backed session registry. A gateway restart rediscovers
// its sessions from here, so a gateway crash strands nothing.
type Registry struct {
	c *lib.Client
	// epoch is this gateway's term, stamped on every record it writes and
	// checked against the stored one and the term marker. BeginTerm sets it
	// on each acquisition; until the election exists it stays 0, and every
	// write passes.
	epoch atomic.Uint64
	// afterCheck, when set, runs between a fenced write's epoch check and
	// the write itself: tests use it to land a newer leader's write there.
	afterCheck func()
	// afterTermRead, when set, runs between a fenced write's counter read
	// and its record read (tests).
	afterTermRead func()
	// beforePut, when set, runs at the start of each Put, and an error it
	// returns is Put's (tests: a record write that fails).
	beforePut func(*SessionRecord) error
	// beforeRead, when set, runs at the start of each Get and
	// SessionForTask, and an error it returns is theirs (tests: a record or
	// task index read that fails). what is "get" or "task".
	beforeRead func(what string) error
	// onFenced, when set, runs each time a write is refused because a newer
	// term has started; SetOnFenced says which refusals don't run it.
	onFenced atomic.Pointer[func()]
	// wrapKV, when set, wraps the bucket each call reads and writes
	// (tests: a replica whose reads lag the writes).
	wrapKV func(jetstream.KeyValue) jetstream.KeyValue
	// written is the revision this process last wrote for each session
	// key (kvKey). A read waits for it (Get): the bucket is replicated,
	// any replica answers a direct get, and one that has not applied this
	// process's write yet would hand back the record from before it.
	// Empty after a restart or a failover, when a read may briefly see an
	// older copy; Put's revision check keeps a write from that copy from
	// landing.
	written sync.Map
}

// recordReadAttempts and recordReadPause bound Get's wait for a replica to
// catch up with this process's last write: four pauses of 10, 20, 30 and
// 40 ms, 100 ms in all, far past a healthy replica's lag.
const (
	recordReadAttempts = 5
	recordReadPause    = 10 * time.Millisecond
)

// noteWritten records rev as the newest revision this process wrote for
// key, never lowering it.
func (r *Registry) noteWritten(key string, rev uint64) {
	for {
		old, loaded := r.written.LoadOrStore(key, rev)
		if !loaded {
			return
		}
		if old.(uint64) >= rev || r.written.CompareAndSwap(key, old, rev) {
			return
		}
	}
}

// lastWritten is the newest revision this process wrote for key, 0 for
// none.
func (r *Registry) lastWritten(key string) uint64 {
	if v, ok := r.written.Load(key); ok {
		return v.(uint64)
	}
	return 0
}

// SetOnFenced sets what runs each time a write is refused because a newer
// term has started, before the error goes back to the writer. The election
// steps down there: this gateway has been deposed, whether or not it has
// noticed the lease move yet. A write refused by a counter reset below the
// records (by hand) doesn't run it: no newer term exists, and stepping down
// would only hand the same refusal to the next replica.
func (r *Registry) SetOnFenced(f func()) {
	r.onFenced.Store(&f)
}

// fenced runs the onFenced hook and returns err, an ErrFenced.
func (r *Registry) fenced(err error) error {
	if f := r.onFenced.Load(); f != nil {
		(*f)()
	}
	return err
}

// ErrFenced reports a write refused because the term marker or the stored
// record carries a later term than this gateway's: a newer leader owns
// it, and this replica has been deposed.
var ErrFenced = errors.New("session record belongs to a newer gateway term")

// ErrRecordChanged is Put's refusal of a record written from a copy older
// than the stored one: another write landed after the copy was read, and
// writing it would erase that write. The writer's change is not stored.
var ErrRecordChanged = errors.New("session record changed since it was read")

// ErrRecordBehind is Get's failure when every read it tried answered with a
// revision older than the one this process last wrote for the key: the
// replica answering had not caught up, and a caller writes from what it
// reads.
var ErrRecordBehind = errors.New("session record read is behind this gateway's last write")

// setEpoch sets the term this registry writes under without touching the
// counter. Tests only: a term above the counter would stamp records no
// BeginTerm hands out yet. BeginTerm is how a leader takes a term.
func (r *Registry) setEpoch(epoch uint64) {
	r.epoch.Store(epoch)
}

// Epoch is the term this registry writes under.
func (r *Registry) Epoch() uint64 {
	return r.epoch.Load()
}

// BeginTerm starts a new gateway term: it increments the term marker and
// writes under the result from then on. The election calls it on each
// acquisition, before the new leader starts work. The epoch lives in the
// same bucket as the records it fences, so a Lease that is deleted and
// recreated, or an install restored around a kept bus volume, can't hand a
// new leader a number older than the records. Deleting or corrupting the
// counter key by hand can: a counter that won't parse refuses every write
// above term 0 and BeginTerm itself, and the error names the key.
func (r *Registry) BeginTerm(ctx context.Context) (uint64, error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return 0, err
	}
	for attempt := 0; ; attempt++ {
		current, rev, err := readTerm(ctx, kv)
		if err != nil {
			return 0, err
		}
		if current == math.MaxUint64 {
			return 0, fmt.Errorf("term counter %s is at its maximum; incrementing it would wrap to term 0, which fences nothing", termKey)
		}
		next := current + 1
		value := []byte(strconv.FormatUint(next, 10))
		if rev == 0 {
			_, err = kv.Create(ctx, termKey, value)
		} else {
			_, err = kv.Update(ctx, termKey, value, rev)
		}
		if err == nil {
			r.epoch.Store(next)
			return next, nil
		}
		if !isRevisionConflict(err) || attempt+1 >= fencedWriteAttempts {
			return 0, fmt.Errorf("term marker %s: %w", termKey, err)
		}
	}
}

// readTerm returns the term marker's epoch and revision, 0 and 0 when it
// has never been raised.
func readTerm(ctx context.Context, kv jetstream.KeyValue) (uint64, uint64, error) {
	entry, err := kv.Get(ctx, termKey)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		// Get reports a deleted key as missing too. A counter that was
		// deleted would restart terms at 1, beneath every record a later
		// term stamped, so it's refused rather than read as never raised.
		history, herr := kv.History(ctx, termKey)
		if errors.Is(herr, jetstream.ErrKeyNotFound) {
			return 0, 0, nil
		}
		if herr != nil {
			// Unread history can't tell a deleted counter from one never
			// raised, and taking it as never raised restarts terms at 1.
			return 0, 0, fmt.Errorf("term counter %s: reading its history: %w", termKey, herr)
		}
		if len(history) > 0 {
			if op := history[len(history)-1].Operation(); op == jetstream.KeyValueDelete || op == jetstream.KeyValuePurge {
				return 0, 0, fmt.Errorf("term counter %s was deleted: restore it to at least the highest term a record carries", termKey)
			}
		}
		return 0, 0, nil
	}
	if err != nil {
		return 0, 0, fmt.Errorf("term marker %s: %w", termKey, err)
	}
	epoch, err := strconv.ParseUint(string(entry.Value()), 10, 64)
	if err != nil {
		return 0, 0, fmt.Errorf("term marker %s holds %q, not an epoch: %w", termKey, entry.Value(), err)
	}
	return epoch, entry.Revision(), nil
}

// fencedRecord reads a session's stored record for a fenced write at epoch
// mine: its KV revision (0 when absent), and ErrFenced when the term marker
// or the record itself carries a later epoch. The marker fences records the
// new leader hasn't written yet. The record's own epoch closes the gap
// between reading the marker and writing, for any record the new leader has
// written. A record that doesn't parse carries no epoch to check, so the
// conditional write goes ahead and replaces it, as an unfenced Put did.
//
// Callers at term 0 don't call it: term 0 writes exactly as an unfenced
// registry did (unfenced).
func (r *Registry) fencedRecord(ctx context.Context, kv jetstream.KeyValue, sessionKey string, mine uint64) (uint64, error) {
	_, rev, err := r.fencedKey(ctx, kv, kvKey(sessionKey), "session "+sessionKey, mine)
	return rev, err
}

// fencedKey is fencedRecord for any key in the bucket whose value carries
// the writer's term as "epoch": the stored entry (nil when absent), its
// revision, and ErrFenced as fencedRecord says. label names the key in an
// error. The report rows (reportstore.go) are fenced through it too.
func (r *Registry) fencedKey(ctx context.Context, kv jetstream.KeyValue, key, label string, mine uint64) (jetstream.KeyValueEntry, uint64, error) {
	term, _, err := readTerm(ctx, kv)
	if err != nil {
		return nil, 0, err
	}
	if term > mine {
		return nil, 0, r.fenced(fmt.Errorf("%s: term counter %s at %d is past this gateway's term %d: %w", label, termKey, term, mine, ErrFenced))
	}
	if r.afterTermRead != nil {
		r.afterTermRead()
	}
	entry, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, 0, nil
	}
	if err != nil {
		return nil, 0, fmt.Errorf("%s: %w", label, err)
	}
	var stored struct {
		Epoch uint64 `json:"epoch"`
	}
	if err := json.Unmarshal(entry.Value(), &stored); err != nil {
		return entry, entry.Revision(), nil
	}
	if stored.Epoch > mine {
		if stored.Epoch > term {
			// A record above the counter read a moment ago is usually a new
			// term that began in between. Read the counter again: only a
			// record above the counter as it stands now means the counter
			// went backwards, by hand.
			now, _, rerr := readTerm(ctx, kv)
			if rerr != nil {
				// Unsettled: a new term or a reset. Not a step-down, since a
				// reset would hand the same refusal to the next replica.
				return nil, 0, fmt.Errorf("%s carries term %d, above the term counter %s read a moment ago at %d, and reading the counter again failed (%v): %w",
					label, stored.Epoch, termKey, term, rerr, ErrFenced)
			}
			if stored.Epoch > now {
				// Not a newer term, so not a step-down: every replica would
				// start a term under this record, be refused, and step down
				// in turn. The write fails, naming the counter to fix.
				return nil, 0, fmt.Errorf("%s carries term %d, above the term counter %s at %d (the counter was reset): %w",
					label, stored.Epoch, termKey, now, ErrFenced)
			}
		}
		return nil, 0, r.fenced(fmt.Errorf("%s: %w", label, ErrFenced))
	}
	return entry, entry.Revision(), nil
}

// NewRegistry binds a registry to the client's session-state bucket.
func NewRegistry(c *lib.Client) *Registry {
	return &Registry{c: c}
}

// kvKey maps a session key onto one KV token: KV keys tokenize on '.' like
// subjects, so the whole session key must collapse to a single dot-free
// token for the "sessions.>" listing filter to see every session. Characters
// outside the token charset become '_', with a short content hash appended
// so distinct keys cannot collide through the substitution. The record
// stores the original key, so the mapping never needs inverting. Get reads a
// record whose stored key is not the requested one as absent.
func kvKey(sessionKey string) string {
	sanitized := strings.Map(func(r rune) rune {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '-', r == '_':
			return r
		}
		return '_'
	}, sessionKey)
	sum := sha256.Sum256([]byte(sessionKey))
	return "sessions." + sanitized + "-" + hex.EncodeToString(sum[:4])
}

// taskKey is one token by construction: taskIds are dot-free DNS-1123 labels
// (payload spec assertion 2).
func taskKey(taskID string) string {
	return "tasks." + taskID
}

func (r *Registry) kv(ctx context.Context) (jetstream.KeyValue, error) {
	kv, err := r.c.KV(ctx, lib.SessionStateBucket)
	if err != nil || r.wrapKV == nil {
		return kv, err
	}
	return r.wrapKV(kv), nil
}

// Get returns the record for a session key, or nil if none exists. A
// record whose stored key is empty or differs from sessionKey reads as nil.
func (r *Registry) Get(ctx context.Context, sessionKey string) (*SessionRecord, error) {
	if r.beforeRead != nil {
		if err := r.beforeRead("get"); err != nil {
			return nil, err
		}
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return nil, err
	}
	key := kvKey(sessionKey)
	want := r.lastWritten(key)
	for attempt := 1; ; attempt++ {
		entry, err := kv.Get(ctx, key)
		absent := errors.Is(err, jetstream.ErrKeyNotFound)
		if err != nil && !absent {
			return nil, fmt.Errorf("session %s: %w", sessionKey, err)
		}
		var rev uint64
		if !absent {
			rev = entry.Revision()
		}
		if rev < want {
			// The replica that answered is behind this process's last
			// write: wait for it rather than hand back the older record.
			if attempt >= recordReadAttempts {
				if absent {
					// Absent this long after this process wrote it: deleted
					// some other way (by hand), not a replica catching up.
					// Fail this read; the next waits for nothing.
					r.written.CompareAndDelete(key, want)
				}
				return nil, fmt.Errorf("session %s: read revision %d, last written %d: %w", sessionKey, rev, want, ErrRecordBehind)
			}
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(time.Duration(attempt) * recordReadPause):
			}
			continue
		}
		if absent {
			return nil, nil
		}
		var rec SessionRecord
		if err := json.Unmarshal(entry.Value(), &rec); err != nil {
			return nil, fmt.Errorf("session %s: %w: %w", sessionKey, errRecordUndecodable, err)
		}
		if rec.Key == "" || rec.Key != sessionKey {
			// The record at this bucket key names another session key, or
			// none: it is not this session's record, and reads as absent.
			slog.Warn("session record names a different session key; read as absent", "conversation", sessionKey)
			return nil, nil
		}
		rec.rev, rec.revEpoch = rev, rec.Epoch
		return &rec, nil
	}
}

// errRecordUndecodable marks a session record that exists and doesn't decode:
// a fault in one key, unlike an unreachable bucket or a timeout, which no
// retry fixes.
var errRecordUndecodable = errors.New("session record doesn't decode")

// ErrSessionExists reports a Create that lost the first-contact race: a
// record for the key already exists, and the caller adopts it.
var ErrSessionExists = errors.New("session record already exists")

// Create writes a record only if none exists for its key — KV Create,
// compare-and-swap semantics. contextId minting MUST ride this rather than
// Put (gateway design): two replicas or a rehydrate racing first contact
// would otherwise each mint a contextId and the last Put would fork the
// conversation's identity; with Create, the loser gets ErrSessionExists and
// reads the winner's value.
func (r *Registry) Create(ctx context.Context, rec *SessionRecord) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	mine := r.epoch.Load()
	if mine != 0 {
		term, _, err := readTerm(ctx, kv)
		if err != nil {
			return err
		}
		if term > mine {
			return r.fenced(fmt.Errorf("session %s: term counter %s at %d is past this gateway's term %d: %w", rec.Key, termKey, term, mine, ErrFenced))
		}
	}
	rec.Epoch = mine
	data, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	rev, err := kv.Create(ctx, kvKey(rec.Key), data)
	if err != nil {
		if errors.Is(err, jetstream.ErrKeyExists) {
			return ErrSessionExists
		}
		return fmt.Errorf("session %s: %w", rec.Key, err)
	}
	rec.rev, rec.revEpoch = rev, mine
	r.noteWritten(kvKey(rec.Key), rev)
	return nil
}

// Put writes a record, fenced: it refuses with ErrFenced when the stored
// record was written by a later term.
//
// A record read from the bucket (Get, ScanSessions) or written by Put
// carries its revision, and is written only over that revision, at any
// term: when another write has landed since, Put refuses with
// ErrRecordChanged (ErrFenced when a later term made it) and stores
// nothing, rather than erase that write with an older copy. A successful
// write moves the record to its new revision, so the same copy can be
// written again. The bucket's leader checks the revision, so a copy a
// lagging replica handed out can't be written over a newer record either.
//
// A record built here and never stored has none: above term 0 its write is
// conditional on the revision the fence check read, re-checking on a lost
// race, and at term 0 it's the unconditional put it always was.
func (r *Registry) Put(ctx context.Context, rec *SessionRecord) error {
	if r.beforePut != nil {
		if err := r.beforePut(rec); err != nil {
			return err
		}
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	mine := r.epoch.Load()
	rec.Epoch = mine
	data, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	key := kvKey(rec.Key)
	stored := func(rev uint64) error {
		rec.rev, rec.revEpoch = rev, mine
		r.noteWritten(key, rev)
		return nil
	}
	// landed reports a conflict that is this very write: an earlier try
	// stored it and its reply was lost, so the stored record is these
	// bytes. The copy takes that revision rather than read as stale.
	landed := func() (uint64, bool) {
		entry, err := kv.Get(ctx, key)
		if err != nil || !bytes.Equal(entry.Value(), data) {
			return 0, false
		}
		return entry.Revision(), true
	}
	if mine == 0 {
		if rec.rev != 0 {
			rev, err := kv.Update(ctx, key, data, rec.rev)
			if err == nil {
				return stored(rev)
			}
			if isRevisionConflict(err) {
				if rev, ok := landed(); ok {
					return stored(rev)
				}
				return fmt.Errorf("session %s: written over revision %d: %w", rec.Key, rec.rev, ErrRecordChanged)
			}
			return fmt.Errorf("session %s: %w", rec.Key, err)
		}
		rev, err := kv.Put(ctx, key, data)
		if err != nil {
			return fmt.Errorf("session %s: %w", rec.Key, err)
		}
		return stored(rev)
	}
	for attempt := 0; ; attempt++ {
		rev, err := r.fencedRecord(ctx, kv, rec.Key, mine)
		if err != nil {
			return err
		}
		if rec.rev != 0 {
			// The write replaces the record at the copy's revision, whose
			// term the copy carries: a fence check that read a replica
			// still behind it can't vouch for it.
			if rec.revEpoch > mine {
				return r.fenced(fmt.Errorf("session %s: the copy at revision %d is term %d's, past this gateway's term %d: %w", rec.Key, rec.rev, rec.revEpoch, mine, ErrFenced))
			}
			rev = rec.rev
		}
		if r.afterCheck != nil {
			r.afterCheck()
		}
		var wrote uint64
		if rev == 0 {
			wrote, err = kv.Create(ctx, key, data)
		} else {
			wrote, err = kv.Update(ctx, key, data, rev)
		}
		if err == nil {
			return stored(wrote)
		}
		if isRevisionConflict(err) && rec.rev != 0 {
			if rev, ok := landed(); ok {
				return stored(rev)
			}
			// Another write landed after this copy was read. A later term's
			// is the stronger refusal; otherwise the copy is just stale.
			if _, ferr := r.fencedRecord(ctx, kv, rec.Key, mine); ferr != nil {
				return ferr
			}
			return fmt.Errorf("session %s: written over revision %d: %w", rec.Key, rec.rev, ErrRecordChanged)
		}
		if !isRevisionConflict(err) || attempt+1 >= fencedWriteAttempts {
			return fmt.Errorf("session %s: %w", rec.Key, err)
		}
	}
}

// isRevisionConflict reports a conditional KV write that lost to another
// writer: Update's conflict (which nats.go wraps as ErrKeyRevisionMismatch),
// Create's on a live key (ErrKeyExists), and the wrong-last-sequence codes
// themselves, which Create over a deleted key returns unwrapped: 10071 on R1,
// 10164 on a replicated stream, as production runs the bus.
func isRevisionConflict(err error) bool {
	if errors.Is(err, jetstream.ErrKeyRevisionMismatch) || errors.Is(err, jetstream.ErrKeyExists) {
		return true
	}
	var apiErr *jetstream.APIError
	return errors.As(err, &apiErr) && (apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequence ||
		apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequenceConstant)
}

// IndexTask records taskId -> session key so the relay can route an event to
// its conversation after a gateway restart.
//
// The index value stays the bare session key, so an older gateway can still
// read it after a rollback; the write is fenced by the session record's
// epoch instead. That check and the index write are two keys, so the index
// write isn't conditional on the record revision checked: a newer leader's
// record write landing between them doesn't stop it (unlike Put). At term 0
// it's the unconditional put it always was.
func (r *Registry) IndexTask(ctx context.Context, taskID, sessionKey string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if mine := r.epoch.Load(); mine != 0 {
		if _, err := r.fencedRecord(ctx, kv, sessionKey, mine); err != nil {
			return err
		}
	}
	if _, err := kv.Put(ctx, taskKey(taskID), []byte(sessionKey)); err != nil {
		return fmt.Errorf("task index %s: %w", taskID, err)
	}
	return nil
}

// DropTask retires a task's index entry once its terminal event has been
// rendered — the stream is the durable record; the index only routes live
// events, and one key per task forever is unbounded growth. A door task
// keeps a separate entry the relay never reads (IndexDoorTask), so the door
// can still find a finished task's record after a handover.
//
// Fenced by the indexed session's record, as IndexTask is, and conditional
// on the index entry's revision, not the record's. At term 0 it's the plain
// delete it always was.
func (r *Registry) DropTask(ctx context.Context, taskID string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if r.epoch.Load() == 0 {
		return kv.Delete(ctx, taskKey(taskID))
	}
	entry, err := kv.Get(ctx, taskKey(taskID))
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("task index %s: %w", taskID, err)
	}
	if _, err := r.fencedRecord(ctx, kv, string(entry.Value()), r.epoch.Load()); err != nil {
		return err
	}
	if r.afterCheck != nil {
		r.afterCheck()
	}
	return kv.Delete(ctx, taskKey(taskID), jetstream.LastRevision(entry.Revision()))
}

// DeleteSession retires a session record once its retention horizon has passed.
// In JetStream KV under --history=1, kv.Delete publishes a KV-Operation: DEL
// marker that displaces the record value while retaining a ~100-byte tombstone
// on the key's subject. This bounds bucket growth to a marker per conversation
// rather than accumulating full records, rosters, and task histories.
//
// Fenced like Put: a record a later epoch wrote isn't deleted, and the delete
// is conditional on the revision checked. At term 0 it's the plain delete it
// always was.
func (r *Registry) DeleteSession(ctx context.Context, sessionKey string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if r.epoch.Load() == 0 {
		if err := kv.Delete(ctx, kvKey(sessionKey)); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
			return fmt.Errorf("session %s: %w", sessionKey, err)
		}
		r.written.Delete(kvKey(sessionKey))
		return nil
	}
	rev, err := r.fencedRecord(ctx, kv, sessionKey, r.epoch.Load())
	if err != nil {
		return err
	}
	if rev == 0 {
		return nil
	}
	if r.afterCheck != nil {
		r.afterCheck()
	}
	if err := kv.Delete(ctx, kvKey(sessionKey), jetstream.LastRevision(rev)); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
		return fmt.Errorf("session %s: %w", sessionKey, err)
	}
	// The delete marker's revision isn't returned: a read waits for no
	// revision now, and a copy of the deleted record can't be written back
	// (Put's revision check).
	r.written.Delete(kvKey(sessionKey))
	return nil
}

// SessionForTask resolves the task index, or "" if the task is unknown.
func (r *Registry) SessionForTask(ctx context.Context, taskID string) (string, error) {
	if r.beforeRead != nil {
		if err := r.beforeRead("task"); err != nil {
			return "", err
		}
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return "", err
	}
	entry, err := kv.Get(ctx, taskKey(taskID))
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	return string(entry.Value()), nil
}

// warmClaimPrefix keys the warm pod claim index: warm.<pod> holds the session
// key of the conversation that claimed that warm pod. Pod names are dot-free
// DNS-1123 labels, so the key is one token past the prefix.
const warmClaimPrefix = "warm."

func warmClaimKey(pod string) string { return warmClaimPrefix + pod }

// ClaimWarmPod records that the conversation sessionKey has claimed the warm
// pod pod (warm_pool.go). It stands in for the conversation annotations a
// spawned pod carries and a warm pod can't be given (the gateway holds no
// patch on pods): the cap count, the cap eviction and both sweeps read the
// pod's conversation from here. A create, so a pod is claimed once: a second
// claim of the same pod fails with jetstream.ErrKeyExists. Fenced by the
// claiming session's record, as IndexTask is.
func (r *Registry) ClaimWarmPod(ctx context.Context, pod, sessionKey string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if mine := r.epoch.Load(); mine != 0 {
		if _, err := r.fencedRecord(ctx, kv, sessionKey, mine); err != nil {
			return err
		}
	}
	if _, err := kv.Create(ctx, warmClaimKey(pod), []byte(sessionKey)); err != nil {
		return fmt.Errorf("warm claim %s: %w", pod, err)
	}
	return nil
}

// WarmClaims is the claim index: warm pod name to the session key that
// claimed it.
func (r *Registry) WarmClaims(ctx context.Context) (map[string]string, error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return nil, err
	}
	lister, err := kv.ListKeysFiltered(ctx, warmClaimPrefix+">")
	if err != nil {
		return nil, err
	}
	defer func() { _ = lister.Stop() }()
	var keys []string
	for key := range lister.Keys() {
		keys = append(keys, key)
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	claims := make(map[string]string, len(keys))
	for _, key := range keys {
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			return nil, err
		}
		claims[strings.TrimPrefix(key, warmClaimPrefix)] = string(entry.Value())
	}
	return claims, nil
}

// StillLeading reports whether this gateway's term is still the newest: no
// later term has begun on the counter. At term 0 (no election) it always is.
// A read that fails is not leading: the caller is about to delete, and a
// delete a deposed leader should not make waits for the next pass.
func (r *Registry) StillLeading(ctx context.Context) bool {
	mine := r.epoch.Load()
	if mine == 0 {
		return ctx.Err() == nil
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return false
	}
	term, _, err := readTerm(ctx, kv)
	return err == nil && term <= mine
}

// DropWarmClaim removes a claim whose pod is gone (the pool's pass). Not
// fenced: a claim names a pod, and once the pod no longer exists the entry
// says nothing anyone can act on, whoever removes it.
func (r *Registry) DropWarmClaim(ctx context.Context, pod string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if err := kv.Delete(ctx, warmClaimKey(pod)); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
		return fmt.Errorf("warm claim %s: %w", pod, err)
	}
	return nil
}

// SessionCallback is invoked for each session record in a scan.
// Returning false halts the scan early without error.
type SessionCallback func(rec *SessionRecord) (bool, error)

// listSessionKeys reads every session record's key (listKeysDrained).
func listSessionKeys(ctx context.Context, kv jetstream.KeyValue) ([]string, error) {
	return listKeysDrained(ctx, func(lctx context.Context) (jetstream.KeyLister, error) {
		return kv.ListKeysFiltered(lctx, sessionRecordKeys)
	})
}

// listKeysDrained reads every key list starts listing. The listing runs under
// a child context, cancelled when the read stops, and the channel is drained
// to its close. The bucket's key lister checks the context before each send on
// its buffered channel (256), but not during the send, so a read that stopped
// with more keys to come than the channel holds would leave that goroutine
// blocked on the send for the life of the process (#8810). Stop only
// unsubscribes the watcher, so it does not free it. listReportKeys does the
// same for the report prune's capped read.
func listKeysDrained(ctx context.Context, list func(context.Context) (jetstream.KeyLister, error)) ([]string, error) {
	lctx, cancel := context.WithCancel(ctx)
	defer cancel()
	lister, err := list(lctx)
	if err != nil {
		return nil, err
	}
	var keys []string
	for key := range lister.Keys() {
		if ctx.Err() != nil {
			break
		}
		keys = append(keys, key)
	}
	cancel()
	_ = lister.Stop()
	for range lister.Keys() {
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return keys, nil
}

// ScanSessions streams session records via a callback, starting from the given cursor.
// It supports cursor resumption across passes: keys are sorted lexicographically,
// and when cursor is non-empty, records with keys <= cursor are skipped.
// If the scan reaches the end of the bucket, it returns nextCursor="", done=true, err=nil.
// If the scan is interrupted (by timeout, context cancellation, or callback returning false),
// it returns the last successfully visited key as nextCursor, done=false, and any error.
func (r *Registry) ScanSessions(ctx context.Context, cursor string, cb SessionCallback) (nextCursor string, done bool, err error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return "", false, err
	}
	keys, err := listSessionKeys(ctx, kv)
	if err != nil {
		if ctx.Err() != nil {
			return cursor, false, ctx.Err()
		}
		return "", false, err
	}
	sort.Strings(keys)

	lastVisited := cursor
	for _, key := range keys {
		if cursor != "" && key <= cursor {
			continue
		}
		if ctx.Err() != nil {
			return lastVisited, false, ctx.Err()
		}
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			return lastVisited, false, err
		}
		var rec SessionRecord
		if err := json.Unmarshal(entry.Value(), &rec); err != nil {
			continue // a malformed record must not kill the reaper
		}
		rec.rev, rec.revEpoch = entry.Revision(), rec.Epoch
		cont, err := cb(&rec)
		if err != nil {
			return lastVisited, false, err
		}
		if ctx.Err() != nil {
			return lastVisited, false, ctx.Err()
		}
		lastVisited = key
		if !cont {
			return lastVisited, false, nil
		}
	}
	return "", true, nil
}

// Sessions lists every session record.
func (r *Registry) Sessions(ctx context.Context) ([]*SessionRecord, error) {
	var recs []*SessionRecord
	_, _, err := r.ScanSessions(ctx, "", func(rec *SessionRecord) (bool, error) {
		recs = append(recs, rec)
		return true, nil
	})
	if err != nil {
		return nil, err
	}
	return recs, nil
}

// relayed reports whether taskID's event at stream sequence seq was already
// rendered. A sequence of 0 (no metadata) is never taken as rendered.
func (rec *SessionRecord) relayed(taskID string, seq uint64) bool {
	if seq == 0 {
		return false
	}
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			return slices.Contains(rec.Tasks[i].RelayedSeqs, seq)
		}
	}
	return false
}

// markRelayed records that taskID's event at seq was rendered.
func (rec *SessionRecord) markRelayed(taskID string, seq uint64) {
	if seq == 0 {
		return
	}
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			seqs := append(rec.Tasks[i].RelayedSeqs, seq)
			if len(seqs) > relayedSeqCap {
				seqs = seqs[len(seqs)-relayedSeqCap:]
			}
			rec.Tasks[i].RelayedSeqs = seqs
			return
		}
	}
}
