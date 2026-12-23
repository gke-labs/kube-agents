package gateway

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// The inject backend: an HTTP door into handleInbound, for a harness that has
// to drive the gateway the way a chat user does. It is the next-stack
// analogue of the eval harness's POST to the agent's own /v1/responses -- the
// same idea as the Discord test backend in spec-chatops-gateway.md, with the
// eval as the consumer rather than a human.
//
// DEV AND EVAL ONLY. Five things confine it, and the first is the only one
// inside this file.
//
// Every request carries a bearer token (A2A_INJECT_TOKEN, which the operator
// renders into a Secret under its eval flag and the gateway refuses to arm
// the door without). The other four are the operator's: the door renders
// only under that flag, it listens on the gateway pod's loopback rather than
// every interface, its Service is a ClusterIP that exists to give `kubectl
// port-forward` a name and routes nothing, and while it is armed a
// NetworkPolicy fences the gateway pod against every pod on the cluster
// network.
//
// The token is not belt-and-braces over the bind and the fence, it is the
// control, and those are the secondary. The eval runner reaches the door
// through `kubectl port-forward`, which the kubelet serves from inside the
// pod's network namespace and is not pod-network traffic -- so neither the
// loopback bind nor the fence governs the door's own caller. Without a
// token, the population that can drive the platform persona with the
// install's cluster and GitHub credentials would be everyone holding
// pods/portforward in the namespace, rather than the holders of the agent's
// API key the door stands in for. (A hostNetwork pod on the gateway's node
// is in the node's network namespace, not the pod's, so the loopback bind
// is not reachable from it either; the token is what any caller that does
// reach the listener still has to hold.)
//
// What the token is not is an identity. It says the caller may use the door;
// the author in the request body says who they claim to be, and the door's
// own principal map (Gateway.resolveInjectPrincipal) is what decides whether
// that claim resolves to anything -- to an eval identity, never a cloud one.
// The design section in spec-chatops-gateway.md states the same in the place
// a reader looks for posture.

const (
	// injectBackend names the backend in authority blocks and config, the
	// way gchatBackend does for Google Chat.
	injectBackend = "inject"

	// injectVerifiedBy is what the authority block records as the mechanism
	// that checked the requester. Deliberately not "principal-map", which is
	// what discord records, and deliberately not anything a real backend
	// stamps: on Discord an authenticated websocket vouches for the sender,
	// on Google Chat an IAM-locked topic does, and here it is this door's
	// bearer token. A consumer that treats the three alike is the thing this
	// value exists to stop.
	injectVerifiedBy = "inject-bearer"

	// injectPrincipalPrefix qualifies every key in the door's own principal
	// map, and injectEvalPrincipalPrefix every value. Together they are what
	// makes the door structurally incapable of asserting a principal a real
	// backend's sender could hold: the lookup cannot reach an unprefixed
	// entry, and a value outside the eval namespace is refused rather than
	// honoured (Gateway.resolveInjectPrincipal).
	injectPrincipalPrefix     = "inject:"
	injectEvalPrincipalPrefix = "eval:"

	// injectKeyPrefix marks every conversation key this backend handles, so
	// a synthetic conversation can never be mistaken for a real one in the
	// session registry, the ingress log or an authority block's audience.
	injectKeyPrefix = "inject:"

	// injectDMKeyPrefix is OpenDirect's answer: the DM-switch primitive
	// exists on every backend, and on this one a "DM" is just another
	// synthetic conversation.
	injectDMKeyPrefix = "inject:dm/"

	// injectMessageIDPrefix marks the synthetic backend message ids this
	// adapter mints, so a message id in a transcript is visibly not a
	// Discord snowflake or a Chat message resource name.
	// injectInboundIDPrefix is the same for the id minted for an inbound
	// message a caller did not name, which lands in the ingress log where a
	// Discord message id would.
	injectMessageIDPrefix = "inj-"
	injectInboundIDPrefix = "inj-msg-"

	// injectConversationKind is what every synthetic conversation reports as
	// its Kind, which rides into the authority block's audience. "dm" rather
	// than "group" because that is the truth: one participant, the caller.
	injectConversationKind = "dm"

	// The three endpoints. /inject takes a message; /conversations/<key>
	// returns what the relay has posted on that conversation and, asked
	// with ?probe=1, what the gateway's session record holds; and
	// /conversations/<key>/cancel stops the task running on it.
	injectPath        = "/inject"
	conversationsPath = "/conversations/"
	cancelSuffix      = "/cancel"
	memoryResetPath   = "/memory/reset"

	injectMemoryScopeSep          = ":"
	injectMemoryScopeErr          = "memoryScope must match ^[a-z0-9][a-z0-9_-]{0,47}$"
	injectMemoryResetTimeout      = 10 * time.Second
	injectMemoryResetMethodErr    = "POST only"
	injectMemoryResetMalformedPfx = "malformed body: "
	injectMemoryResetTrailingErr  = "malformed body: trailing data"
	injectMemoryResetAuthorReqErr = "author is required; it is resolved through the principal map"
	injectMemoryResetAuthorField  = "author"
	injectMemoryResetUnavailErr   = "the gateway is not running the inject backend yet"
	injectMemoryResetFailedErr    = "memory reset failed"

	// probeParam asks the read route to run the gateway's ConversationProbe
	// before answering, and probeTimeout bounds that call: one KV read and
	// one replay of the task's stream, which is what a turn's stream read
	// costs, so it gets a turn's bound.
	probeParam   = "probe"
	probeTimeout = turnTimeout
	// usageParam=usageChain asks a probed read for the chain read: the front
	// door's usage (ConversationState.Usage) and, from the same stream
	// reads, each child's state and text (ConversationState.Children). The
	// per-poll probe leaves it out because the chain read reads one stream
	// per link; a caller asks once, after the terminal.
	usageParam = "usage"
	usageChain = "chain"

	// injectSeenCap bounds the dedupe memory for accepted POSTs, keyed by
	// the caller's backend message id -- the same shape and size as the
	// gchat adapter's redelivery set. A harness retries an opening POST
	// whose connection dropped with the same body, and startTask has by
	// then written the active task, so the retry would otherwise be routed
	// as a steer; the id is what says it is the same message.
	injectSeenCap = 4096

	// injectFloorCap bounds the memory of where evicted conversations stopped
	// (InjectAdapter.floors): their sequence, and the turn they had handed
	// over that had not ended. A key re-minted after this many further
	// evictions starts over, which is the cost of the bound; a poller or a
	// turn that old belongs to a conversation evicted thousands of
	// conversations ago.
	injectFloorCap = 4096

	// injectMaxMessageIDRunes bounds a caller-supplied backend message id,
	// which is the dedupe key and rides into the ingress log; bounded and
	// checked like the key and the author.
	injectMaxMessageIDRunes = 256

	// The bearer credential, spelled once. The scheme is compared
	// case-insensitively (RFC 7235 makes it a case-insensitive token) and
	// the credential in constant time.
	authorizationHeader = "Authorization"
	bearerScheme        = "bearer "

	// injectMaxBodyBytes bounds one request body. A prompt is a few
	// kilobytes; this is generous enough for any case's opening turn and
	// small enough that one request, from a caller the token admitted,
	// cannot fill the gateway's heap.
	injectMaxBodyBytes = 1 << 20

	// injectMaxTextRunes bounds the text of one injected message, and
	// injectMaxKeyRunes the caller-supplied conversation key. The key bound
	// matters twice: it rides into a JetStream KV key (registry.kvKey) and
	// into every log line for the conversation.
	injectMaxTextRunes = 64 * 1024
	injectMaxKeyRunes  = 128

	// injectMaxAuthorRunes bounds the author a request names. A real one is
	// short (it is resolved through the principal map), and it rides into the
	// drop notice, the ingress log and directOf, so it is bounded and checked
	// for control characters the way the key is.
	injectMaxAuthorRunes = 256

	// injectMaxDirectAuthors bounds InjectAdapter.directOf. An eviction drops
	// the authors mapped to the evicted conversation, but a token holder can
	// name a fresh author on every request to one live conversation, which
	// nothing on that side ever evicts; the cap does, oldest author first.
	injectMaxDirectAuthors = 4096

	// injectMaxEntryBytes bounds one stored transcript entry, in BYTES: it is
	// handed to truncateRunes, which despite its name bounds a byte length at
	// a rune boundary. A separate name from the rune bound above because one
	// name for two units is how a bound comes to be misread -- the request
	// check counts characters a caller typed, this one counts memory the pod
	// holds. It applies to what the GATEWAY posts, never to the prompt: the
	// inbound text goes to the bus, not into this transcript.
	injectMaxEntryBytes = 64 * 1024
	// injectMaxEntryToolBytes and injectMaxEntryFieldBytes bound an activity
	// entry's fields beside its input when the entry is over the bound.
	injectMaxEntryToolBytes  = 256
	injectMaxEntryFieldBytes = 128
	// injectMaxNestedCallBytes is how much of a nested call beside its name
	// (and of anything else inside the wrapper's input) an over-size
	// wrapper keeps verbatim before it becomes a stand-in.
	injectMaxNestedCallBytes = 128
	// injectWrapperTool is hermes's tool_call wrapper, the one entry whose
	// input the probe's cap reads into rather than replaces whole.
	injectWrapperTool = "tool_call"
	// injectMaxDroppedKeys is how many of an over-size entry's extra keys
	// are named in droppedKeys; the rest are a count, so the list that says
	// what was cut is itself bounded and the input is never charged for it.
	injectMaxDroppedKeys = 32
	// injectMaxActivityEntries bounds the trace a probe carries: the read
	// route runs before and after every wait on the harness's hot loop, and
	// a long run's trace would otherwise ride every poll whole. The newest
	// entries are kept, since a caller reading a live run wants what it is
	// doing now; ActivityDropped says how many older ones the cap cut.
	injectMaxActivityEntries = 1000

	// injectMaxEntries bounds one conversation's retained transcript and
	// injectMaxConversations how many conversations are retained at once.
	// Both evict oldest-first: this is an eval and debugging surface, not a
	// record -- the stream is the record -- so bounded memory beats complete
	// history on a long-lived pod.
	injectMaxEntries       = 1024
	injectMaxConversations = 256

	// injectReadHeaderTimeout bounds how long a client may take to send its
	// headers, and injectShutdownGrace how long Run waits for in-flight
	// requests once the context is done. A write timeout is deliberately
	// absent: a GET may block for the caller's requested wait, which
	// injectMaxWait bounds instead.
	injectReadHeaderTimeout = 10 * time.Second
	injectShutdownGrace     = 5 * time.Second

	// injectSubmitWait bounds how long POST /inject waits for the gateway to
	// say what it did with the message. It is the turn timeout plus a
	// margin: handleInbound runs under turnTimeout, so a turn that is going
	// to answer at all has answered by then, and a POST that waited longer
	// would be waiting on a gateway that has already given up.
	injectSubmitWait = turnTimeout + 10*time.Second

	// injectMaxWait bounds the wait a GET may ask for. A reader awaiting a
	// terminal re-issues the GET; an unbounded wait would let one caller
	// hold a connection for the life of the pod.
	injectMaxWait = 5 * time.Minute

	// injectPollInterval is how often a waiting request re-checks the
	// transcript. The notify channel below is what actually wakes it; this
	// is the backstop that bounds a missed wakeup to one interval.
	injectPollInterval = 250 * time.Millisecond
)

var (
	injectMemoryScopePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,47}$`)
	errInjectAuthorUnknown   = errors.New("unknown eval author")
)

// Entry kinds in a conversation's transcript. A reader reconstructs what the
// conversation looks like from these: posts are messages the gateway sent,
// edits are the rolling progress line being rewritten in place, and the two
// task entries are the lifecycle bracket that makes "the reply to task X" a
// well-defined range rather than a guess about which post belongs to what.
const (
	InjectEntryPost     = "post"
	InjectEntryEdit     = "edit"
	InjectEntryTask     = "task"
	InjectEntryTerminal = "terminal"
	// InjectEntryChat is the chat message a post was laid out with on a
	// backend that renders one (spec-a2a-payloads.md, "Chat messages"),
	// recorded just ahead of the text posts it falls back to, with that text
	// whole. It is a record for a reader that grades the layout, not a
	// message: the posts after it are the reply, as they always were.
	InjectEntryChat = "chat"
)

// Why a POST was answered with no task id. The note beside it is prose for a
// log; these are what a caller branches on, because a program classifying a
// run must not have to match on a sentence this file is free to rewrite. A
// refusal is the whole answer to that POST: nothing was started, nothing is
// on any subject, and a repeat of the same backend message id is answered
// with the same code.
const (
	// injectRefusalUnverifiedAuthor: the door's principal map does not carry
	// the author, so the gateway dropped the message. The notice naming the
	// author is in the entries on the first drop and nowhere on a later one
	// (it is posted once per sender), which is why this code rather than the
	// transcript is the answer.
	injectRefusalUnverifiedAuthor = "unverified-author"
	// injectRefusalPublishFailed: the gateway minted the task and could not
	// put it on the bus. It has already edited the placeholder to say so and
	// released the conversation; no executor can ever see the ask.
	injectRefusalPublishFailed = "publish-failed"
	// injectRefusalNoTask: the turn was answered without minting a task -- a
	// steer onto a running task, a status answer, a stop, or an option click
	// that the gateway refused. The reply the conversation received is in
	// the entries.
	injectRefusalNoTask = "no-task"
	// injectRefusalQueued: the turn waits in the session-cap line (#6882):
	// every session worker was busy, the gateway posted its queued notice
	// (in the entries) and keeps the message. Nothing has started yet, and
	// unlike the other codes something may: when a slot frees, the gateway
	// runs the turn again and the task it starts lands on this conversation
	// as a task entry, its answer and its terminal after it, which a caller
	// reads off the read route. Past the line's wait bound the conversation
	// gets the cap's refusal instead, and no task entry.
	injectRefusalQueued = "queued"
	// injectRefusalNoAnswer: the bound expired with the gateway having done
	// nothing this door could see. Distinct from the three above because it
	// is the absence of an answer rather than one.
	injectRefusalNoAnswer = "no-answer"

	// injectRefusalNoCancel is the cancel route's: the turn ended without
	// the gateway putting a cancel on the bus. Its own code rather than
	// no-answer, because the turn did answer -- the conversation carries
	// the gateway's line saying why -- and because what it tells a caller
	// is specific: the stray run it meant to bound is still running.
	injectRefusalNoCancel = "cancel-not-published"
)

// InjectEntry is one line of a conversation's transcript.
//
// Seq is per conversation and only rises, so a reader polls with the last
// sequence it saw and can neither miss an entry nor re-read one. It is a
// cursor, not a count: a conversation minted while the door serves starts
// at the door's serving start in Unix milliseconds (InjectAdapter.seqBase),
// so a cursor a caller carries across a gateway handover stays below
// everything the next gateway writes (#7456). MessageID is
// the synthetic backend message id: minted on a post, and on an edit it names
// the post being rewritten. TaskID and State are set on the two task entries
// only.
type InjectEntry struct {
	Seq       int    `json:"seq"`
	Kind      string `json:"kind"`
	Text      string `json:"text,omitempty"`
	MessageID string `json:"messageId,omitempty"`
	TaskID    string `json:"taskId,omitempty"`
	State     string `json:"state,omitempty"`
	// Source is set on a terminal entry only: who declared it (TerminalSource).
	// A caller that treats every `failed` alike scores a bus outage as the
	// agent answering badly.
	Source string `json:"source,omitempty"`
	// Reason is set on a terminal entry only: the executor's terminal status
	// message, verbatim (`reason: <token>[ - detail]` from the bridge and
	// the worker adapter). Empty when the terminal carried none. A caller
	// reads the token to tell the executor's own failure (bridge-shutdown,
	// spawn-failed) from the persona's (hermes-exited-nonzero).
	Reason string `json:"reason,omitempty"`
	// ReplyTo and Report are set on a post or edit the chat.notify route
	// made (PostNotifyFrame) only: the root of the task the post reports on,
	// as the console's notify frame carries it, and Report on every such
	// entry, a card's settled report and its progress lines alike. Report
	// marks what was relayed onto the conversation, never a turn's own
	// reply: a reader (the eval harness) sets these entries apart by it.
	ReplyTo string `json:"replyTo,omitempty"`
	Report  bool   `json:"report,omitempty"`
	// Cards is set on a terminal entry only, when the chain's turn handed
	// the ask to kanban cards (HandOffObserver): the turn's own posts are
	// the hand-off acknowledgement, and a card's report, relayed later as a
	// Report entry, is the answer. The conversation reads as it always did;
	// a reader grading the answer (the eval harness) reads the mark. A
	// gateway older than the field sets none.
	Cards bool `json:"cards,omitempty"`
	// Kept is set on the one relayed post the gateway keeps under its root
	// for the next human turn (the card's settled report, the request's
	// `report`), never on a progress line: a reader waiting for that report
	// waits on it.
	Kept bool `json:"kept,omitempty"`
	// Recovered marks an entry the door rebuilt from the session record
	// and the task's stream, for a conversation it didn't hold (#7456),
	// rather than one it saw happen.
	Recovered bool `json:"recovered,omitempty"`
	// Chat is set on a chat entry only (InjectEntryChat): the
	// kube-agents.chat/v1 message the gateway would have drawn, already read
	// and validated for its carrier. Text holds its whole text fallback.
	Chat *chatmsg.Message `json:"chat,omitempty"`
	// AnswerTo is set on a chat entry that lays out a chain's final answer
	// (OutMessage.AnswerTo): the chain root's task id, which is the task the
	// door's caller submitted. A question, a notice or an earlier turn's
	// answer carries none, so a reader grading the answer's layout reads
	// only the entry tagged with its task.
	AnswerTo string `json:"answerTo,omitempty"`
	TS       string `json:"ts"`
	// Continues marks a post that continues the message posted just before
	// it: a chunk after the first of one long message (#9076). A reader
	// joins such a post onto the one before with nothing between, and keeps
	// separate messages on separate lines.
	Continues bool `json:"continues,omitempty"`
}

// injectRequest is the POST /inject body.
type injectRequest struct {
	// Conversation is the caller's own key for the conversation. The
	// adapter prefixes it; two requests with the same key are two turns of
	// one conversation, which is how a follow-up reaches the same session
	// record.
	Conversation string `json:"conversation"`
	// Author is the sender id, resolved through the principal map exactly
	// as a Discord snowflake is. An author with no entry is dropped at
	// verification, like any other unverifiable sender.
	Author string `json:"author"`
	// Text is the message.
	Text string `json:"text"`
	// MessageID is the caller's own id for this message, recorded against
	// the correlationId in the ingress log the way a backend message id is.
	// Optional; the adapter mints one when it is absent. When present it is
	// also the dedupe key: a second POST carrying an id this door has
	// already accepted is answered with the first one's task id and starts
	// nothing (injectResponse.Deduplicated), which is what makes a retry of
	// a dropped POST safe.
	MessageID string `json:"messageId,omitempty"`
	// Intent is empty for a typed message, or "confirm" (IntentConfirm)
	// for the click on a confirm button that a chat backend would send:
	// the turn's task is submitted with a change requested. Anything else
	// is refused.
	Intent string `json:"intent,omitempty"`
	// Profile, when set, addresses the turn to that AgentProfile as a new
	// top task, as the console's frame can (#5945): the turn takes the one
	// shared profile path every door takes (handleInbound), with its card,
	// tier, parameter and scope checks. Held to a subject token's shape here,
	// since it becomes one. Empty sends the turn as any other.
	Profile string `json:"profile,omitempty"`
	// Parameters are the profile task's parameters (its target's project,
	// location and cluster, and any the profile declares), checked where the
	// turn is routed (resolveProfile). Only with Profile: platform takes none.
	Parameters map[string]string `json:"parameters,omitempty"`
	// ReplyTo, when set, names the task a relayed report was on (the
	// transcript entry's ReplyTo, the root the gateway kept the report
	// under): this turn answers that report, as the console frame's replyTo
	// does (ConsoleInFrame.ReplyTo), and the gateway puts the task and the
	// report it kept under that root on the submission. An inject
	// conversation is not thread-keyed, so a turn naming no task carries no
	// kept report. The report is looked up in this conversation's own kept
	// reports alone (pushedReports.byRoot, keyed by the conversation), so a
	// root kept under another conversation attaches nothing. Held to a task
	// id's shape here, the one check the console's replyTo meets on its way
	// out (lib.ReplyToPart); a malformed one is refused rather than dropped,
	// as the door refuses a malformed profile.
	ReplyTo string `json:"replyTo,omitempty"`
	// Clicked, when set, makes the turn a click on a choice button. It is
	// the messageId of a report that the plant route planted on this
	// conversation (plantReportResponse.MessageID). The door then sets the
	// click mark, names Clicked as the clicked message, and sets the turn's
	// replyTo to the root of that plant, which it reads from its own record
	// (injectConversation.plants). Text stays as it came, and it is a fixed
	// option reply (chattext.IsOptionReply). The door refuses Clicked with
	// ReplyTo, Intent, Profile or Parameters, and a Clicked that names no
	// plant of this conversation (clickedRoot). Held to the bounds of
	// MessageID.
	Clicked string `json:"clicked,omitempty"`
	// MemoryScope, when set on an armed eval-only inject door, isolates the
	// eval author's personal conversational memory under a per-invocation
	// scope token (^[a-z0-9][a-z0-9_-]{0,47}$), so concurrent or repeated
	// multi-conversation eval runs do not share notes under one eval author.
	MemoryScope string `json:"memoryScope,omitempty"`
}

type injectMemoryResetRequest struct {
	Author      string `json:"author"`
	MemoryScope string `json:"memoryScope,omitempty"`
}

type injectMemoryResetResponse struct {
	OK      bool `json:"ok"`
	Deleted int  `json:"deleted"`
}

// injectResponse is the POST /inject reply.
//
// TaskID is the task the message started, and Accepted says whether it
// started one at all: a message that steers a running task, asks for its
// status or stops it is a turn the gateway answered without minting a task,
// and so is a message from an author the principal map does not know. The
// reply the conversation received is in Entries, and Refusal says why there
// is no task, as a code; a caller branches on the code rather than on the
// prose or on a status code. Entries can be empty with a Refusal set: the
// gateway tells an unverifiable sender once, so that sender's later
// messages are dropped with no new entry (injectRefusalUnverifiedAuthor).
type injectResponse struct {
	Conversation string        `json:"conversation"`
	TaskID       string        `json:"taskId,omitempty"`
	Accepted     bool          `json:"accepted"`
	MessageID    string        `json:"messageId"`
	Entries      []InjectEntry `json:"entries"`
	Note         string        `json:"note,omitempty"`
	// FirstEventGraceSeconds is the gateway's A2A_FIRST_EVENT_GRACE: how
	// long a task with nothing on its events subject may hold this
	// conversation before the never-started heal releases it.
	//
	// Reported so that the caller does not run a second clock. "Nobody took
	// this task" is a window the gateway already owns, and a harness that
	// invents its own would disagree with the gateway about when a task is
	// abandoned -- cancelling inside the grace, which reaches no executor
	// and is answered by nothing. A caller reads this and sets its own
	// deadline above it, and reads the window off the read route
	// (probeReport) rather than off a clock of its own.
	FirstEventGraceSeconds int `json:"firstEventGraceSeconds"`
	// Refusal is why no task id is in this reply, as one of the codes above
	// (injectRefusalUnverifiedAuthor and the rest). Empty when TaskID is
	// set. A caller branches on it rather than on Note, which is prose.
	Refusal string `json:"refusal,omitempty"`

	// CancelPublished is the cancel route's answer: a kind:cancel envelope
	// for the task is on the bus. False with a Refusal when the gateway
	// refused it or could not send it; the conversation's entries carry the
	// line it posted saying which.
	CancelPublished bool `json:"cancelPublished,omitempty"`
	// Deduplicated is true when this POST's message id had already been
	// accepted: TaskID, Note and Refusal are the first POST's, and nothing
	// was started or routed for this one.
	Deduplicated bool `json:"deduplicated,omitempty"`
}

// cancelRequest is the POST /conversations/<key>/cancel body. The
// conversation is in the path; the author is here, because a cancel is an
// authority-bearing action on the conversation and goes through the same
// verification an ordinary message does.
type cancelRequest struct {
	Author    string `json:"author"`
	MessageID string `json:"messageId,omitempty"`
	// TaskID names the task the cancel is for: the id the POST answered
	// with. Given, the cancel reaches the bus whether or not the record
	// still holds the task as active (see Gateway.cancelNamedTask); empty
	// stops whatever the conversation is running, as the stop text would.
	TaskID string `json:"taskId,omitempty"`
}

// conversationResponse is the GET /conversations/<key> reply.
type conversationResponse struct {
	Conversation string        `json:"conversation"`
	Entries      []InjectEntry `json:"entries"`
	// LastSeq is the sequence of the last entry on the conversation, which
	// the caller passes back as the after parameter on its next GET.
	// Present even when Entries is empty, so a poll that timed out advances
	// nothing rather than rewinding.
	LastSeq int `json:"lastSeq"`
	// Terminal, when set, is the state of the task named by the request's
	// task parameter -- the whole of what "await terminal of task id X"
	// needs. Empty means that task has not terminated inside this GET's
	// wait.
	Terminal string `json:"terminal,omitempty"`
	// Probe is present when the request asked for one (?probe=1): the
	// gateway's session record and the task's stream state, read with
	// nothing changed (ConversationProbe). The caller classifies from it.
	Probe *probeReport `json:"probe,omitempty"`
}

// probeReport is ConversationState on the wire, plus the door's own two
// additions: the conversation's last post, which the gateway's record does
// not hold and this transcript does, and an error for "could not look".
// Beside the record and the terminal it carries the tool-call trace
// (activity), which the relay never posts, and the progress line, which
// the relay renders into the chat and this returns as the stream holds it
// at the read.
//
// Nothing here is a verdict. A caller decides "nobody took this task" from
// active, executorState "" and ageSeconds past graceSeconds; "queued and
// never run" from executorState submitted at its own deadline; "running
// past my budget" from working. The read reports and the caller classifies,
// which is what keeps the read pure.
type probeReport struct {
	Backend      string `json:"backend"`
	InjectOnly   bool   `json:"injectOnly"`
	GraceSeconds int    `json:"graceSeconds"`
	Active       bool   `json:"active"`
	TaskID       string `json:"taskId,omitempty"`
	SubmittedAt  string `json:"submittedAt,omitempty"`
	AgeSeconds   int    `json:"ageSeconds,omitempty"`
	Detached     bool   `json:"detached,omitempty"`
	// ContextID is the conversation's A2A contextId, from its session
	// record; absent when there is no record. An executor keys its state on
	// it (the bridge's api executor runs every task of the conversation in
	// the Hermes session derived from it), which is how a harness finds the
	// kanban cards a turn filed without asking the agent.
	ContextID string `json:"contextId,omitempty"`
	// ExecutorState is "" when the stream holds no event for the task.
	ExecutorState string `json:"executorState,omitempty"`
	Final         bool   `json:"final,omitempty"`
	// ReachedWorking is whether the stream ever showed working, whatever
	// executorState shows now; the states a caller saw across its reads
	// can skip one, and this is the one that says a model ran.
	ReachedWorking bool `json:"reachedWorking,omitempty"`
	// The fold's terminal, when Final: whose word it is ("executor" for a
	// terminal on the task's events subject, "supervisor" for one on the
	// supervisor subject), the result artifact's text, and the terminal's status
	// message. A caller that finds the record still holding a finished
	// task -- the relay acked the terminal and lost the record write --
	// grades from these, and only when the source is the executor's.
	TerminalSource string `json:"terminalSource,omitempty"`
	Result         string `json:"result,omitempty"`
	Reason         string `json:"reason,omitempty"`
	// Activity is the task's tool-call trace as its stream holds it, final
	// or not: the data part of every part of the activity artifact, in
	// arrival order (stream order for an executor that appends to one
	// artifact id), each the executor's own JSON record of one invocation
	// (tool, input, callId, status, durationMs, at). The relay never posts
	// it, so this is the one place a caller sees what a run called. The
	// key is present -- as [] when the executor called nothing -- whenever
	// the task's stream was read, and absent when it was not (no active
	// task, or the read failed) and on a door older than the field. A
	// pointer to a slice rather than a slice because that is the only
	// encoding in which those two are different things on the wire in a
	// way every consumer keeps: a plain slice without omitempty writes
	// null for "not read", and null and absent both decode to a nil slice
	// in Go and to None under a Python .get, which would leave a harness
	// unable to tell "this door cannot show calls" from "nobody called".
	Activity *[]json.RawMessage `json:"activity,omitempty"`
	// ActivityDropped is how many of the oldest entries injectMaxActivityEntries
	// cut from Activity; zero, and absent, when the whole trace fits.
	ActivityDropped int `json:"activityDropped,omitempty"`
	// Progress is the last text part of the progress artifact -- the line
	// the relay's rolling edit shows -- at the instant of the read.
	Progress string `json:"progress,omitempty"`
	// Usage is what the front door's own turns cost at the read
	// (ConversationState.Usage): the task's usage parts summed with, for a
	// delegation chain's root, every wake's that continued it, and never a
	// child's. Present only on a read that asked for it (usageParam), and
	// absent then when no turn published usage, when a stream could not be
	// read, and on a door older than the field. A read after the terminal
	// carries every turn's, since each executor publishes a turn's usage
	// before its terminal.
	Usage *lib.Usage `json:"usage,omitempty"`
	// ChildUsage is the same sum over the chain's child tasks, the
	// addressees the front door delegated to, and UsagePartial says a
	// link's stream could not be read, so both sums are short of that link
	// (ConversationState). Present, like Usage, only on a read that asked.
	ChildUsage   *lib.Usage `json:"childUsage,omitempty"`
	UsagePartial bool       `json:"usagePartial,omitempty"`
	// ChildAddressees names whom the chain delegated to, each child's
	// addressee once in the order delegated: the profile its address
	// resolved to (a pinned profile's own name, when a cluster target picked
	// it) or platform, never a task id (ConversationState). On every read,
	// since it comes from the record: [] when the chain delegated nothing,
	// null when the read had no task to look at (no record, no task, or a
	// read that failed), and absent only on a door older than
	// the field, so a harness can tell "none" from "can't say". The inject
	// door's alone: no chat surface or the console reports it.
	ChildAddressees []string `json:"childAddressees"`
	// ChildCount is how many child tasks the chain minted, every
	// delegation counted, so a chain that delegated to platform twice
	// reads 2 where ChildAddressees names platform once
	// (ConversationState). On every read, like ChildAddressees: 0 when the
	// chain delegated nothing, null when the read had no task to look at,
	// and absent only on a door older than the field.
	ChildCount *int `json:"childCount"`
	// Route is the install's front door ("session" or "platform"), and
	// SessionPod the session pod that ran the read's task
	// (ConversationState): its name, "" when the task ran on no session pod,
	// null when the read had no task to look at, and absent only on a door
	// older than the field. The inject door's alone, an eval install's: no
	// chat surface, the console or the A2A door reports a pod name.
	Route      string  `json:"route,omitempty"`
	SessionPod *string `json:"sessionPod"`
	// Children is each child task the chain delegated, in the order
	// delegated, as its stream read at the probe (ConversationState.
	// Children): its id and addressee, its state, and the result it
	// returned or the question it paused on. Present only on a read that
	// asked for the chain's usage (usageParam), which reads those streams
	// anyway: [] when the chain delegated nothing, and absent on every
	// other read, on a read of a task that is not a chain's root, and on a
	// door older than the field. A pointer for the same reason as
	// Activity. A harness folds a child's text into what it grades only
	// where the room was shown it; this field says what the child returned,
	// not what anyone saw.
	Children *[]probeChild `json:"children,omitempty"`
	// LastPost is the newest post entry on this conversation, if any: the
	// last thing the relay said, for a caller deciding what a stalled task
	// was doing.
	LastPost *InjectEntry `json:"lastPost,omitempty"`
	// Error is set when the gateway could not look -- no probe was offered
	// (a door run outside a gateway) or the stream read failed. The other
	// fields are then whatever was learned before the failure and must not
	// be read as "nothing there".
	Error string `json:"error,omitempty"`
}

// probeChild is one delegated child on the probe's wire (probeReport.Children,
// ChildState). Each text is bounded like an entry, as the root's Result is.
type probeChild struct {
	TaskID        string `json:"taskId"`
	Addressee     string `json:"addressee,omitempty"`
	ExecutorState string `json:"executorState,omitempty"`
	Final         bool   `json:"final,omitempty"`
	Unread        bool   `json:"unread,omitempty"`
	Result        string `json:"result,omitempty"`
	Reason        string `json:"reason,omitempty"`
	Question      string `json:"question,omitempty"`
	// TerminalSource is whose word a final child's end is, "executor" or
	// "supervisor" (ChildState.TerminalSource); absent until it is final.
	TerminalSource string `json:"terminalSource,omitempty"`
}

// injectSubmission is one accepted POST, kept by its backend message id so
// a retry carrying the same id is answered the same way and starts nothing.
// done is closed once the original turn has answered; a duplicate that
// arrives while the original is still in flight waits on it.
type injectSubmission struct {
	conversation string
	done         chan struct{}
	completed    bool
	taskID       string
	note         string
	refusal      string
}

// injectIDLog is an append-only log of task ids that a waiting request
// indexes by absolute position: it records the counts before its message is
// routed and then asks what appeared after them. Bounded like everything
// else on this door, and the total is kept because the slice is not the
// history -- without it, an eviction would shift every index and a waiter
// would be handed the wrong task's id.
type injectIDLog struct {
	ids []string
	// total is how many ids have ever been added, evictions included.
	total int
}

func (l *injectIDLog) add(id string) {
	l.ids = append(l.ids, id)
	l.total++
	if len(l.ids) > injectMaxEntries {
		l.ids = l.ids[len(l.ids)-injectMaxEntries:]
	}
}

// at answers what a waiter sitting at position prior should be told: the id
// that landed there, whether the log has not reached it yet, and whether it
// has been evicted past -- which is not "nothing happened" and must not be
// answered as though it were.
func (l *injectIDLog) at(prior int) (id string, evicted bool) {
	if l.total <= prior {
		return "", false
	}
	idx := prior - (l.total - len(l.ids))
	if idx < 0 {
		return "", true
	}
	return l.ids[idx], false
}

// injectConversation is one synthetic conversation's state.
type injectConversation struct {
	entries []InjectEntry
	// nextSeq is monotonic across evictions -- of entries, and of the
	// conversation itself (InjectAdapter.floors): a reader polling with a
	// sequence must never see one it has already consumed, even once the
	// oldest entries have been dropped or the conversation was evicted and
	// minted again under it.
	nextSeq int
	// relayed counts the entries the chat.notify route appended
	// (PostNotifyFrame), so a turn's "answered without a task" reading
	// counts only the turn's own entries.
	relayed int
	// terminals records the terminal state of every task that has ended on
	// this conversation, so a reader that arrives after the event still
	// learns the answer rather than waiting for one that has been and gone.
	terminals map[string]string
	// handedOff holds the tasks the gateway said handed the ask to cards
	// (TaskHandedOff) whose terminal entry has not been written yet; that
	// entry takes the mark (InjectEntry.Cards) and the id.
	handedOff map[string]bool
	// started records the tasks handleInbound minted on this conversation,
	// and accepted the ones whose submission then reached the bus, which is
	// what POST /inject waits for. Two logs rather than one: a task is
	// announced before the publish, and a publish that fails leaves an id
	// that never reached an executor (TaskObserver.TaskAccepted).
	started  injectIDLog
	accepted injectIDLog
	// publishFailed records the tasks the gateway declared a terminal for
	// without ever reaching the bus -- the other end of the wait above.
	publishFailed injectIDLog
	// drops counts the messages the gateway dropped here for an
	// unverifiable sender. A counter rather than a transcript entry: the
	// transcript is what the conversation received, and a drop the gateway
	// chose not to post a second notice for is not something it received.
	drops int
	// turns counts the inbound turns that have finished here, and handed the
	// messages this door has handed to the gateway. The inbox worker runs a
	// conversation's turns one at a time, so a waiter that read the counts
	// with no earlier turn still running knows its own turn is over when
	// turns moves; claimTurn is what guarantees "no earlier turn still
	// running", because a POST is answered at the accept, before its turn
	// has ended, and a second POST arriving in that gap would otherwise
	// read counts one turn short and classify from the first turn's work.
	turns  int
	handed int
	// queued counts the turns that ended waiting in the session-cap line
	// (CapLineObserver.TurnQueued): read against the end of the turn, a
	// turn that moved it is queued rather than one that started nothing.
	queued int
	// cancelsPublished counts the cancels the gateway put on the bus here
	// (TaskObserver.CancelPublished). Read against the end of the turn: a
	// cancel turn that ended without this moving did not publish one.
	cancelsPublished int
	// gen is which minting of this key the state belongs to. The door evicts
	// a conversation wholesale at its cap and mints it again on the next
	// touch with every counter at zero, so a waiter that read its counts
	// before the eviction would otherwise classify from the new incarnation
	// as though nothing had moved. It compares this instead, and says so.
	gen int
	// requester is the author of the last message injected here, which is
	// the whole membership of a synthetic conversation. Roster returns it.
	requester string
	// matched records the tasks the gateway answered a turn with because
	// the turn repeated a submission the record holds (SubmissionMatched):
	// the turn started nothing, and the POST waiting on it answers with the
	// first attempt's task.
	matched injectIDLog
	// recovered is whether the door has rebuilt this conversation from the
	// session record (recoverConversation), or minted it on a POST that
	// had just done so. Once per minting.
	recovered bool
	// plants records the reports that the plant route planted here, oldest
	// first (notePlant). A click names one by the id of its post
	// (injectRequest.Clicked), and the door reads the root from this record.
	// The record lives and ends with this minting of the conversation: an
	// eviction drops it, and no rebuild restores it. It holds
	// injectMaxEntries plants, the bound of the transcript, so it holds each
	// plant whose entry the transcript can still show.
	plants []injectPlant
}

// InjectAdapter is the inject backend: an HTTP listener whose POST is an
// inbound chat message and whose GET is the conversation the relay has been
// posting into. It implements Adapter, so the gateway drives it exactly as it
// drives Discord, and TaskObserver, so it can answer about the task a POST
// started rather than making the caller parse chat text for it.
//
// Everything it holds is in memory and bounded. A restart drops the posts
// and edits the relay made and keeps the sessions: the session record is in
// the KV bucket and the task's events are on the stream, which is where a
// conversation's history actually lives. A conversation the door doesn't
// hold is rebuilt from those two (recoverConversation): a task entry for
// each task, and for each that has ended, its result and its terminal. A
// retried POST is answered through its submission key on the record
// (#7456).
type InjectAdapter struct {
	listen string
	token  string
	// allowConfirm is whether the door takes intent "confirm"
	// (Config.InjectConfirm); set once by AllowConfirm before Start.
	allowConfirm bool
	// keeper arms the plant route (inject_plant.go): the gateway's report
	// keeper, handed over by realMain for an armed door alone. Under mu.
	keeper ReportKeeper
	// firstEventGrace is the gateway's, reported to callers and never
	// enforced here; see injectResponse.FirstEventGraceSeconds.
	firstEventGrace time.Duration
	log             *slog.Logger

	mu            sync.Mutex
	conversations map[string]*injectConversation
	// mints counts every conversation minted, and stamps each with its
	// generation (injectConversation.gen).
	mints int
	// order is the conversation keys in first-seen order, for the eviction
	// the map cannot do on its own.
	order []string
	// floors is where an evicted conversation stopped, by key, so a re-mint
	// of the same key carries on from it: its sequence, or a poller following
	// `after` across an eviction under its running task would have the
	// relay's later posts, renumbered from the serving base, filtered out as already read;
	// and the turn it had handed over that had not ended, or that turn's end
	// would count on the new incarnation as a turn it never handed over and
	// the one-turn-at-a-time guard would admit two messages at once.
	// floorOrder bounds it at injectFloorCap, oldest eviction first.
	floors     map[string]injectFloor
	floorOrder []string
	// directOf maps an author to the conversation they last spoke on, which
	// is what OpenDirect answers with. Bounded twice: an entry is dropped
	// when its conversation is evicted, and directOrder caps the map at
	// injectMaxDirectAuthors by first-seen order, because a token holder can
	// name a fresh author on every request to one conversation.
	directOf    map[string]string
	directOrder []string
	// submissions dedupes accepted POSTs by backend message id, and
	// submissionOrder is its eviction queue, bounded at injectSeenCap.
	submissions     map[string]*injectSubmission
	submissionOrder []string
	nextID          int
	// notify is closed and replaced whenever anything changes, so a waiting
	// request wakes at once instead of at its poll interval. One channel for
	// the whole adapter rather than one per conversation: a wakeup is cheap
	// and a waiter re-checks its own conversation before returning.
	notify chan struct{}

	// handler is the gateway's inbound handler, set for the duration of Run.
	// A POST that arrives before Run (or after it returns) is refused rather
	// than silently dropped.
	handlerMu sync.RWMutex
	handler   func(InboundMessage)
	// probe is the gateway's ConversationProbe, handed over in New through
	// ProbeSink. Nil on a door run outside a gateway, where the read route
	// reports that it could not look.
	probe ConversationProbe
	// memoryReset clears an eval author's personal conversational memory via
	// POST /memory/reset, handed over in New through UserMemoryResetSink.
	memoryReset UserMemoryResetter
	// tasks is the gateway's ConversationTasks, handed over in New through
	// ConversationTasksSink, read like probe. Nil outside a gateway, where
	// nothing is rebuilt.
	tasks ConversationTasks
	// recovering holds a channel per key whose rebuild is under way, closed
	// when it ends, so two requests racing on one key don't both rebuild.
	recovering map[string]chan struct{}
	// settled is the keys a rebuild found nothing for (no record, or no
	// task it could show), so a poll loop on one doesn't read the bus on
	// every request; settledOrder bounds it at injectFloorCap.
	settled      map[string]struct{}
	settledOrder []string
	// seqBase is the sequence a conversation minted with no floor starts
	// at: the door's serving start in Unix milliseconds, set by Run and
	// never lowered (InjectEntry.Seq). Zero before Run, so a door outside a
	// gateway numbers from 1. Run starts nextID's count there too. A cursor
	// from an earlier gateway stays below it while that gateway wrote fewer
	// entries on the conversation than the milliseconds between the two
	// serving starts, and the pods' clocks agree to well within that: a
	// handover takes seconds, and one conversation's entries arrive far
	// slower than one a millisecond.
	seqBase int

	// listener, when set, is an already-bound listener Run serves on instead
	// of binding listen. Test injection only; the deployed adapter always
	// binds its configured address.
	listener net.Listener
}

// NewInjectAdapter builds the door for a listen address (host:port; the
// operator renders the pod's loopback, a test binds an ephemeral loopback
// port), the bearer token every request must carry, and the gateway's
// first-event grace to report to callers.
//
// The token is required here as well as in FromEnv, because this constructor
// is also what a test and an embedder reach: a door that could be built
// without one would make "unauthenticated" a thing a caller can choose.
func NewInjectAdapter(listen, token string, firstEventGrace time.Duration, log *slog.Logger) (*InjectAdapter, error) {
	if strings.TrimSpace(listen) == "" {
		return nil, fmt.Errorf("the inject door needs a listen address")
	}
	if strings.TrimSpace(token) == "" {
		return nil, fmt.Errorf("the inject door needs a bearer token: it authenticates every request, and the NetworkPolicy in front of it does not govern the port-forward path its caller uses")
	}
	if log == nil {
		log = slog.Default()
	}
	return &InjectAdapter{
		listen:          listen,
		token:           token,
		firstEventGrace: firstEventGrace,
		log:             log,
		conversations:   map[string]*injectConversation{},
		directOf:        map[string]string{},
		floors:          map[string]injectFloor{},
		submissions:     map[string]*injectSubmission{},
		recovering:      map[string]chan struct{}{},
		settled:         map[string]struct{}{},
		notify:          make(chan struct{}),
	}, nil
}

// injectConfirmOffError is the 400 for intent "confirm" on a door not armed
// to take it.
const injectConfirmOffError = `intent "confirm" is not enabled on this inject door: it requests a change, and only an install armed for evals (A2A_INJECT_CONFIRM=true) takes it`

// AllowConfirm lets the door take intent "confirm" (Config.InjectConfirm).
// Call it before Start; without it the door refuses that intent with a 400.
func (a *InjectAdapter) AllowConfirm() { a.allowConfirm = true }

// ConfirmAllowed reports whether AllowConfirm was called, so the binary's
// config-to-door wiring can be tested without serving a request.
func (a *InjectAdapter) ConfirmAllowed() bool { return a.allowConfirm }

// authorized reports whether one request carries the door's bearer token,
// answering 401 itself when it does not.
//
// Constant-time on the credential: the door is reachable by anything that
// reaches the listener, and a byte-at-a-time comparison there is a token
// oracle for a caller who can time it. The scheme is matched
// case-insensitively, as RFC 7235 requires.
func (a *InjectAdapter) authorized(w http.ResponseWriter, r *http.Request) bool {
	return bearerAuthorized(w, r, a.token, "the inject door requires a bearer token")
}

// bearerAuthorized is the one bearer-token check both doors run: constant
// time on the credential, case-insensitive on the scheme, and a 401 whose
// body says a token is required and never whether one was presented or how
// it was wrong.
func bearerAuthorized(w http.ResponseWriter, r *http.Request, token, refusal string) bool {
	if presented, ok := bearerOf(r); ok && subtle.ConstantTimeCompare([]byte(presented), []byte(token)) == 1 {
		return true
	}
	w.Header().Set("WWW-Authenticate", "Bearer")
	injectError(w, http.StatusUnauthorized, refusal)
	return false
}

// SetProbe receives the gateway's ConversationProbe (ProbeSink). Called once
// from New, before Run; the read route reads it without a lock for the same
// reason handler is read under one -- it is set before any request can
// arrive and never changes after.
func (a *InjectAdapter) SetProbe(probe ConversationProbe) {
	a.probe = probe
}

// SetUserMemoryResetter receives the gateway's eval memory reset handler
// (UserMemoryResetSink). Called once from New before Run.
func (a *InjectAdapter) SetUserMemoryResetter(reset UserMemoryResetter) {
	a.memoryReset = reset
}

// Run serves the endpoints until ctx is done.
func (a *InjectAdapter) Run(ctx context.Context, handler func(InboundMessage)) error {
	a.mu.Lock()
	a.seqBase = max(a.seqBase, int(time.Now().UnixMilli()))
	// Message ids count on from the same base, so a post this gateway
	// makes never reuses an id an earlier gateway minted on the same
	// conversation: a caller that saw that id edited would take the new
	// post for the rolling line and miss the answer (#7456).
	a.nextID = max(a.nextID, a.seqBase)
	a.mu.Unlock()
	a.handlerMu.Lock()
	a.handler = handler
	a.handlerMu.Unlock()
	defer func() {
		a.handlerMu.Lock()
		a.handler = nil
		a.handlerMu.Unlock()
	}()

	mux := http.NewServeMux()
	mux.HandleFunc(injectPath, a.handleInject)
	mux.HandleFunc(conversationsPath, a.handleConversation)
	mux.HandleFunc(memoryResetPath, a.handleMemoryReset)
	srv := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: injectReadHeaderTimeout,
	}

	ln := a.listener
	if ln == nil {
		var err error
		ln, err = net.Listen("tcp", a.listen)
		if err != nil {
			return fmt.Errorf("inject backend listen on %s: %w", a.listen, err)
		}
	}
	a.log.Warn("the inject door is armed: a bearer-token holder that reaches this listener can "+
		"submit tasks as a mapped eval principal and read every reply on every conversation. "+
		"Dev and eval installs only.",
		"address", ln.Addr().String())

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
		shutdownCtx, cancel := context.WithTimeout(context.Background(), injectShutdownGrace)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
		return nil
	}
}

// Post records a message the gateway sent to a conversation.
func (a *InjectAdapter) Post(conversation, text string) (string, error) {
	return a.postEntry(conversation, text, false)
}

// PostContinuation records a post that continues the message posted just
// before it (ContinuationPoster): a chunk after the first of one long
// message, marked so a reader joins it onto the one before (#9076).
func (a *InjectAdapter) PostContinuation(conversation, text string) (string, error) {
	return a.postEntry(conversation, text, true)
}

func (a *InjectAdapter) postEntry(conversation, text string, continues bool) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	a.nextID = a.nextID + 1
	messageID := injectMessageIDPrefix + strconv.Itoa(a.nextID)
	a.appendLocked(conv, InjectEntry{Kind: InjectEntryPost, Text: text, MessageID: messageID, Continues: continues})
	return messageID, nil
}

// Edit rewrites a previously posted message -- the rolling progress line. The
// edit is appended as its own entry rather than mutating the post: a reader
// polling for what is new must see the change, and the sequence of edits is
// exactly the progress narration a chat user watches.
func (a *InjectAdapter) Edit(conversation, messageID, text string) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	a.appendLocked(conv, InjectEntry{Kind: InjectEntryEdit, Text: text, MessageID: messageID})
	return nil
}

// PostNotifyFrame records a chat.notify post aimed at the conversation (the
// inject notifier's consoleFramePoster, NewInjectNotifier): a post entry, or
// an edit entry naming messageID for a keyed post the route made before,
// carrying the task the post reports on and its report mark, as the
// console's notify frame does. An empty messageID mints a new one.
func (a *InjectAdapter) PostNotifyFrame(conversation, messageID, text, replyTo string, report, edit bool) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	if messageID == "" {
		a.nextID = a.nextID + 1
		messageID = injectMessageIDPrefix + strconv.Itoa(a.nextID)
	}
	kind := InjectEntryPost
	if edit {
		kind = InjectEntryEdit
	}
	// Every relayed entry is marked Report, the settled report or not: none
	// is the turn's reply, and a turn's own reply carries no mark. Kept says
	// which one is the settled report the gateway keeps (`report`).
	a.appendLocked(conv, InjectEntry{Kind: kind, Text: text, MessageID: messageID, ReplyTo: replyTo, Report: true, Kept: report})
	conv.relayed++
	return messageID, nil
}

// PostMessage and EditMessage post text only: a chat message falls back to
// its text (ErrTextOnly), so the posts read as they did before chat messages
// existed. PostMessage first records the chat message it declines as a chat
// entry (InjectEntryChat), with its text fallback whole and, for a chain's
// final answer, the task it answers (AnswerTo), so an eval can grade the
// layout a chat user would have seen; the text posts follow it as before.
// An edit's chat message (a running task's plan) is not recorded.
func (a *InjectAdapter) PostMessage(conversation string, m OutMessage) (string, error) {
	if m.Chat != nil {
		a.mu.Lock()
		a.appendLocked(a.conversationLocked(conversation), InjectEntry{Kind: InjectEntryChat, Text: m.Text, Chat: m.Chat, AnswerTo: m.AnswerTo})
		a.mu.Unlock()
	}
	post := a.Post
	if m.Continues {
		post = a.PostContinuation
	}
	return postTextOnly(post, conversation, m)
}

func (a *InjectAdapter) EditMessage(conversation, messageID string, m OutMessage) error {
	return editTextOnly(a.Edit, conversation, messageID, m)
}

// Roster is the requester alone, complete. A synthetic conversation has
// exactly one participant -- the author who injected into it -- and
// reporting it complete is the truth rather than a degradation: there is no
// membership API behind this door to be incomplete about, and no second
// member for the audience snapshot to be missing.
func (a *InjectAdapter) Roster(conversation string) ([]string, bool, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv, ok := a.conversations[conversation]
	if !ok || conv.requester == "" {
		// A conversation nothing has been injected into yet. Empty and
		// complete: handleInbound adds the requester itself, so the audience
		// snapshot is the same either way.
		return nil, true, nil
	}
	return []string{conv.requester}, true, nil
}

// React and RemoveReaction: a program reads no reactions, so the door draws
// no mark (Adapter).
func (a *InjectAdapter) React(string, string, string) error          { return nil }
func (a *InjectAdapter) RemoveReaction(string, string, string) error { return nil }

// OpenDirect is the DM-switch primitive, and on this door it returns the
// conversation the user is already in. Every synthetic conversation has one
// participant, so the direct conversation with that participant is the
// conversation -- there is no second surface to switch to, and minting one
// would strand a reply on a key its caller never polls.
//
// A user the door has not seen gets the key their first message would land
// on, so the primitive still answers rather than failing.
func (a *InjectAdapter) OpenDirect(userID string) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if conversation, ok := a.directOf[userID]; ok {
		return conversation, nil
	}
	return injectDMKeyPrefix + userID, nil
}

// TaskStarted records the task handleInbound minted for a conversation. See
// TaskObserver for why the gateway tells the adapter rather than the adapter
// reading it out of chat text.
func (a *InjectAdapter) TaskStarted(conversation, taskID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.started.add(taskID)
	a.appendLocked(conv, InjectEntry{Kind: InjectEntryTask, TaskID: taskID})
}

// ObservesHandOffs is the HandOffObserver answer: the door's caller grades
// the answer, so every conversation it holds takes the mark.
func (a *InjectAdapter) ObservesHandOffs(string) bool { return true }

// TaskHandedOff keeps the mark for the task's terminal entry, which
// TaskTerminal writes next.
func (a *InjectAdapter) TaskHandedOff(conversation, taskID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	if conv.handedOff == nil || len(conv.handedOff) >= injectMaxEntries {
		conv.handedOff = map[string]bool{}
	}
	conv.handedOff[taskID] = true
}

// TaskTerminal records a task's terminal state, which is what a reader
// awaits. It lands AFTER the relay has posted the deliverable (relayTerminal
// posts, then edits the rolling line, then announces), so a caller that sees
// the terminal has already seen the answer.
func (a *InjectAdapter) TaskTerminal(conversation, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	if conv.terminals == nil {
		conv.terminals = map[string]string{}
	}
	if len(conv.terminals) >= injectMaxEntries {
		conv.terminals = map[string]string{}
	}
	conv.terminals[taskID] = string(state)
	if source == TerminalFromGateway {
		// The gateway's own word about a task that never reached the bus,
		// which is startTask's publish failure and nothing else on this
		// path: the relay reports executors, and the heal reports
		// TerminalNeverStarted. A POST still waiting on this task is
		// answered with the publish-failed refusal.
		conv.publishFailed.add(taskID)
	}
	cards := conv.handedOff[taskID] && state == lib.StateCompleted
	delete(conv.handedOff, taskID)
	a.appendLocked(conv, InjectEntry{
		Kind: InjectEntryTerminal, TaskID: taskID, State: string(state), Source: string(source),
		Reason: truncateRunes(reason, injectMaxEntryBytes), Cards: cards,
	})
}

// TaskAccepted records that a task's submission reached the bus, which is
// what POST /inject answers with a task id. See TaskObserver.TaskAccepted for
// why the start alone is not that answer.
func (a *InjectAdapter) TaskAccepted(conversation, taskID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.accepted.add(taskID)
	// No transcript entry: the placeholder the relay posted is what the
	// conversation received, and this is the door's own bookkeeping. The
	// wake-up is what a waiting POST needs.
	close(a.notify)
	a.notify = make(chan struct{})
}

// CancelPublished records that a cancel for taskID reached the bus, which is
// what the cancel route answers with. See TaskObserver.CancelPublished: the
// refusals are not signalled, so the cancel's wait reads this against the end
// of the turn.
func (a *InjectAdapter) CancelPublished(conversation, taskID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.cancelsPublished++
	// No transcript entry: the gateway's own post is what the conversation
	// received. The wake-up is what a waiting cancel needs.
	close(a.notify)
	a.notify = make(chan struct{})
}

// MessageDropped records that the gateway dropped a message here for a sender
// it could not verify. See InboundObserver: the notice is posted once per
// sender, so on a second drop this counter is the only thing that moves.
func (a *InjectAdapter) MessageDropped(conversation, authorID string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.drops++
	a.log.Warn("inject: the gateway dropped a message from an author its principal map does not carry",
		"conversation", conversation, "author", authorID)
	close(a.notify)
	a.notify = make(chan struct{})
}

// TurnQueued records that the turn now ending on this conversation waits in
// the session-cap line. See CapLineObserver.
func (a *InjectAdapter) TurnQueued(conversation string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.queued++
	close(a.notify)
	a.notify = make(chan struct{})
}

// ClaimRedelivery counts n messages the session-cap line puts back on this
// conversation's inbox as handed to the gateway, as claimTurn counts a POST's,
// so the n turns they end in neither let a later POST claim the conversation
// while they run nor pass for that POST's own turn. False, counting nothing,
// while a turn this door handed over has not ended: a POST waiting on its
// turn would otherwise read a redelivered turn's task as its own. See
// CapLineObserver.
func (a *InjectAdapter) ClaimRedelivery(conversation string, n int) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	if conv.handed > conv.turns {
		return false
	}
	conv.handed += n
	return true
}

// ClaimReplay counts n replayed follow-ups of an admitted session-cap turn as
// handed to the gateway, unconditionally: they run as that turn ends, which
// ClaimRedelivery counted, so no POST's turn is running, and a POST that
// arrives meanwhile waits in claimTurn until they have ended too. See
// CapLineObserver.
func (a *InjectAdapter) ClaimReplay(conversation string, n int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.conversationLocked(conversation).handed += n
}

// TurnFinished records that a turn on this conversation has ended, which is
// what tells a waiting POST that what it can see is all there is going to be.
// See InboundObserver.
func (a *InjectAdapter) TurnFinished(conversation string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(conversation)
	conv.turns++
	close(a.notify)
	a.notify = make(chan struct{})
}

// lastPost is the newest post entry on a conversation, or nil.
func (a *InjectAdapter) lastPost(key string) *InjectEntry {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv, ok := a.conversations[key]
	if !ok {
		return nil
	}
	for i := len(conv.entries) - 1; i >= 0; i-- {
		if conv.entries[i].Kind == InjectEntryPost {
			entry := conv.entries[i]
			return &entry
		}
	}
	return nil
}

// claimSubmission records a POST's message id before its turn runs. It
// returns the existing submission and true when the id has been seen, so
// the caller answers from it instead of routing; otherwise a fresh one the
// caller completes with completeSubmission once the turn has answered.
// Oldest-first eviction at injectSeenCap: a retry arrives within seconds of
// its original, never thousands of accepted messages later.
func (a *InjectAdapter) claimSubmission(messageID, conversation string) (*injectSubmission, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if sub, ok := a.submissions[messageID]; ok {
		return sub, true
	}
	sub := &injectSubmission{conversation: conversation, done: make(chan struct{})}
	a.submissions[messageID] = sub
	a.submissionOrder = append(a.submissionOrder, messageID)
	if len(a.submissionOrder) > injectSeenCap {
		delete(a.submissions, a.submissionOrder[0])
		a.submissionOrder = a.submissionOrder[1:]
	}
	return sub, false
}

// completeSubmission publishes what a claimed POST's turn produced to any
// duplicate waiting on it.
func (a *InjectAdapter) completeSubmission(sub *injectSubmission, taskID, note, refusal string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if sub.completed {
		return
	}
	sub.completed = true
	sub.taskID = taskID
	sub.note = note
	sub.refusal = refusal
	close(sub.done)
}

// answerDuplicate is the reply to a POST whose message id was already
// accepted: the original's task id and note once its turn has answered,
// bounded by the same wait the original had. Nothing is routed.
func (a *InjectAdapter) answerDuplicate(ctx context.Context, w http.ResponseWriter, key, messageID string, sub *injectSubmission) {
	if sub.conversation != key {
		injectError(w, http.StatusConflict, fmt.Sprintf(
			"message id %q was already accepted on conversation %q; a backend message id names one message on one conversation",
			messageID, sub.conversation))
		return
	}
	timer := time.NewTimer(injectSubmitWait)
	defer timer.Stop()
	select {
	case <-sub.done:
	case <-timer.C:
	case <-ctx.Done():
		return
	}
	// Read the first submission's answer under the lock and prefer it
	// whichever arm fired: the timer and the completion can be ready
	// together, and answering "the first POST has not been answered" beside
	// the task id it just answered with would contradict the Refusal
	// contract and tell the caller nothing was started when something was.
	a.mu.Lock()
	completed, taskID, note, refusal := sub.completed, sub.taskID, sub.note, sub.refusal
	a.mu.Unlock()
	if !completed {
		taskID, refusal = "", injectRefusalNoAnswer
		note = fmt.Sprintf("the first POST with this message id has not been answered within %s; nothing was started for this one", injectSubmitWait)
	}
	entries, _, _ := a.snapshot(key, 0, "")
	a.log.Info("inject: duplicate message id answered from the first submission",
		"conversation", key, "messageId", messageID, lib.LogKeyTask, taskID)
	writeJSON(w, http.StatusOK, injectResponse{
		Conversation:           key,
		TaskID:                 taskID,
		Accepted:               taskID != "",
		MessageID:              messageID,
		Entries:                entries,
		Note:                   note,
		Refusal:                refusal,
		FirstEventGraceSeconds: int(a.firstEventGrace / time.Second),
		Deduplicated:           true,
	})
}

// conversationLocked returns the conversation's state, minting it on first
// use and evicting the oldest conversation at the cap. Caller holds a.mu.
func (a *InjectAdapter) conversationLocked(key string) *injectConversation {
	if conv, ok := a.conversations[key]; ok {
		return conv
	}
	if len(a.order) >= injectMaxConversations {
		oldest := a.order[0]
		a.order = a.order[1:]
		// Every author still mapped here, not only the last to speak: earlier
		// speakers on the same conversation map to it too, and leaving them
		// would grow directOf past the cap by one entry per author. An author
		// who has spoken on a newer conversation since maps there, and that
		// mapping is the live one.
		for author, conversation := range a.directOf {
			if conversation == oldest {
				a.forgetDirectLocked(author)
			}
		}
		if evicted := a.conversations[oldest]; evicted != nil {
			a.rememberFloorLocked(oldest, injectFloor{
				nextSeq:     evicted.nextSeq,
				outstanding: max(0, evicted.handed-evicted.turns),
				relayed:     evicted.relayed,
				recovered:   evicted.recovered,
			})
		}
		delete(a.conversations, oldest)
	}
	a.mints++
	floor := a.floorLocked(key)
	conv := &injectConversation{nextSeq: floor.nextSeq, handed: floor.outstanding, relayed: floor.relayed, terminals: map[string]string{}, gen: a.mints, recovered: floor.recovered}
	a.conversations[key] = conv
	a.order = append(a.order, key)
	return conv
}

// injectFloor is where an evicted conversation stopped: the sequence its next
// entry would have carried, and the turns it had handed to the gateway that
// had not ended (by the claim's guard, one POST's turn or the messages one
// session-cap redelivery put back, ClaimRedelivery). A re-mint of the key
// starts from both.
type injectFloor struct {
	nextSeq     int
	outstanding int
	// relayed is the relayed entries among the sequence's first nextSeq-1.
	relayed int
	// recovered carries injectConversation.recovered, so a re-mint isn't
	// rebuilt again: its old tasks would replay above the floor.
	recovered bool
}

// rememberFloorLocked records where an evicted conversation stopped, bounded
// at injectFloorCap by eviction order. Caller holds a.mu.
func (a *InjectAdapter) rememberFloorLocked(key string, floor injectFloor) {
	if _, ok := a.floors[key]; !ok {
		a.floorOrder = append(a.floorOrder, key)
	}
	a.floors[key] = floor
	for len(a.floorOrder) > injectFloorCap {
		delete(a.floors, a.floorOrder[0])
		a.floorOrder = a.floorOrder[1:]
	}
}

// floorLocked is where a conversation minted under key starts: where its
// evicted predecessor stopped, or at the serving base (seqBase, 1 before Run)
// with nothing handed over. The
// floor is left in place rather than consumed, so the bound above stays by
// eviction order; the next eviction of the key overwrites it. Caller holds
// a.mu.
func (a *InjectAdapter) floorLocked(key string) injectFloor {
	if floor, ok := a.floors[key]; ok {
		return floor
	}
	return injectFloor{nextSeq: max(1, a.seqBase)}
}

// appendLocked stamps and stores one entry, then wakes every waiting reader.
// Caller holds a.mu.
func (a *InjectAdapter) appendLocked(conv *injectConversation, entry InjectEntry) {
	entry.Seq = conv.nextSeq
	conv.nextSeq = conv.nextSeq + 1
	entry.TS = time.Now().UTC().Format(time.RFC3339Nano)
	entry.Text = truncateRunes(entry.Text, injectMaxEntryBytes)
	conv.entries = append(conv.entries, entry)
	if len(conv.entries) > injectMaxEntries {
		conv.entries = conv.entries[len(conv.entries)-injectMaxEntries:]
	}
	close(a.notify)
	a.notify = make(chan struct{})
}

// snapshot returns a conversation's entries after seq, its last sequence, and
// the terminal state of taskID if it has one.
func (a *InjectAdapter) snapshot(key string, after int, taskID string) ([]InjectEntry, int, string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv, ok := a.conversations[key]
	if !ok {
		return nil, 0, ""
	}
	var out []InjectEntry
	for _, entry := range conv.entries {
		if entry.Seq > after {
			out = append(out, entry)
		}
	}
	terminal := ""
	if taskID != "" {
		terminal = conv.terminals[taskID]
	}
	return out, conv.nextSeq - 1, terminal
}

// injectCounts is what a waiting request records before handing a message
// over, so it can tell this turn's work from the last one's.
type injectCounts struct {
	starts        int
	accepted      int
	publishFailed int
	// entries counts the conversation's entries the turns made, the
	// relayed ones (PostNotifyFrame) left out, so a wait comparing it with a
	// later reading wakes on a turn's own entries alone. Numbering starts at
	// the serving base (seqBase). It is not a cursor: see lastSeq.
	entries int
	// lastSeq is the conversation's last sequence, relayed entries
	// included: the cursor a reply reads the entries after (snapshot), so
	// a relayed entry before a POST doesn't pull earlier entries into it.
	lastSeq          int
	drops            int
	turns            int
	cancelsPublished int
	queued           int
	matched          int
	// gen is the conversation's mint generation; see injectConversation.gen.
	// Zero when the conversation did not exist when the counts were read.
	gen int
}

// countsOf reads a conversation's counts. Caller holds a.mu.
func countsOf(conv *injectConversation) injectCounts {
	return injectCounts{
		starts:           conv.started.total,
		accepted:         conv.accepted.total,
		publishFailed:    conv.publishFailed.total,
		entries:          conv.nextSeq - 1 - conv.relayed,
		lastSeq:          conv.nextSeq - 1,
		drops:            conv.drops,
		turns:            conv.turns,
		cancelsPublished: conv.cancelsPublished,
		queued:           conv.queued,
		matched:          conv.matched.total,
		gen:              conv.gen,
	}
}

// counts is the conversation's state as a waiting request sees it.
func (a *InjectAdapter) counts(key string) injectCounts {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv, ok := a.conversations[key]
	if !ok {
		return injectCounts{}
	}
	return countsOf(conv)
}

// injectTurn is one reading of what a conversation has done since a waiter's
// prior counts: the counts as they now stand, and the answers to the "first
// since" questions the wait asks of the id logs.
//
// One reading under one lock, and not several. The gateway's inbox worker
// records the accept (or the publish failure) and then, on its way out of
// handleInbound, the end of the turn, each under this mutex; a wait that read
// the logs in one acquisition and the counts in another could be descheduled
// between the two for the length of that gap -- the end-of-turn record write
// sits in it -- and see the turn over without the accept that happened
// before it, refusing a submission that is on the bus. Read together, a turn
// count that has moved carries with it everything that turn recorded.
type injectTurn struct {
	now injectCounts
	// remade reports that the conversation the counts came from is not the
	// one prior was read from: it was evicted at the conversation cap and
	// minted again, so nothing in now is comparable to prior.
	remade bool
	// accepted, failed and started are the first task past prior's count in
	// each log, or "" when none yet; acceptedGone and failedGone report that
	// the position has been evicted from the log (injectIDLog.at).
	accepted, failed, started string
	acceptedGone, failedGone  bool
	// matched is the first task past prior's count that the gateway
	// answered a repeated submission with (SubmissionMatched), or "".
	matched string
}

// turnSince is the conversation's state since prior, read at once.
func (a *InjectAdapter) turnSince(key string, prior injectCounts) injectTurn {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv, ok := a.conversations[key]
	if !ok {
		return injectTurn{remade: prior.gen != 0}
	}
	turn := injectTurn{now: countsOf(conv), remade: conv.gen != prior.gen}
	if turn.remade {
		return turn
	}
	turn.accepted, turn.acceptedGone = conv.accepted.at(prior.accepted)
	turn.failed, turn.failedGone = conv.publishFailed.at(prior.publishFailed)
	turn.started, _ = conv.started.at(prior.starts)
	turn.matched, _ = conv.matched.at(prior.matched)
	return turn
}

// claimTurn counts a message as handed to the gateway and returns the
// conversation's counts as they stand, once no earlier turn this door handed
// over is still running. The two happen under one lock, so two POSTs cannot
// both find the conversation quiet. False when the earlier turn did not end
// in time -- by the deadline, or with less than a turn (turnTimeout) of it
// left, so a turn that is handed over always has the time handleInbound runs
// under -- or the caller went away.
//
// The deadline is the caller's, shared with the wait that follows, so a
// request answers within one submit bound of its arrival however the bound
// is split between waiting for the earlier turn and waiting for its own. A
// duplicate of the request (answerDuplicate) waits one bound from its own,
// later, arrival for the first request's answer; were the claim and the wait
// each given a whole bound, the first request could answer after the
// duplicate had given up, and the duplicate's caller would have been told
// nothing started for a submission that then reached the bus.
func (a *InjectAdapter) claimTurn(ctx context.Context, key string, deadline time.Time) (injectCounts, bool) {
	for {
		a.mu.Lock()
		conv := a.conversationLocked(key)
		if conv.handed <= conv.turns {
			if time.Until(deadline) < turnTimeout {
				// The earlier turn ended, but too late: handed over now, this
				// turn would have less than the turnTimeout handleInbound runs
				// under, and the wait's deadline would fall while the turn was
				// still legitimately running -- a `no-answer` refusal, pinned
				// for every retry of the message id, for a message the gateway
				// goes on to act on. A refusal has to mean nothing started, so
				// the message is not handed over at all.
				a.mu.Unlock()
				return injectCounts{}, false
			}
			conv.handed++
			prior := countsOf(conv)
			a.mu.Unlock()
			return prior, true
		}
		woken := a.notify
		a.mu.Unlock()
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return injectCounts{}, false
		}
		timer := time.NewTimer(min(remaining, injectPollInterval))
		select {
		case <-ctx.Done():
			timer.Stop()
			return injectCounts{}, false
		case <-woken:
		case <-timer.C:
		}
		timer.Stop()
	}
}

// earlierTurnNote is the refusal note for a message the door did not hand
// over because the conversation's previous turn never ended.
func earlierTurnNote() string {
	return fmt.Sprintf("an earlier turn on this conversation did not finish in time (a message is "+
		"handed over only with a whole turn, %s, left of the %s bound), so this message was not "+
		"handed to the gateway", turnTimeout, injectSubmitWait)
}

// remadeNote is the refusal note for a conversation evicted under a waiter.
func remadeNote() string {
	return fmt.Sprintf("the door evicted this conversation while its turn ran (more than %d "+
		"conversations were minted in the meantime), so what became of the message is no longer "+
		"retained", injectMaxConversations)
}

// waitCh returns the channel closed on the next change to any conversation.
func (a *InjectAdapter) waitCh() <-chan struct{} {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.notify
}

// handleInject is POST /inject: one inbound chat message. A turn answering a
// report relayed onto its conversation names that report's task in replyTo
// (injectRequest.ReplyTo); with none, it carries no kept report. A click
// names the clicked message (injectRequest.Clicked), and the door sets the
// root of that planted report as the turn's replyTo.
func (a *InjectAdapter) handleInject(w http.ResponseWriter, r *http.Request) {
	// First, before the method and before the body: an unauthenticated
	// caller learns nothing from this door, not which methods it takes and
	// not which bodies it parses.
	if !a.authorized(w, r) {
		return
	}
	if r.Method != http.MethodPost {
		injectError(w, http.StatusMethodNotAllowed, "POST only")
		return
	}
	var req injectRequest
	body := http.MaxBytesReader(w, r.Body, injectMaxBodyBytes)
	if err := json.NewDecoder(body).Decode(&req); err != nil {
		injectError(w, http.StatusBadRequest, "malformed body: "+err.Error())
		return
	}
	key, err := injectConversationKey(req.Conversation)
	if err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if strings.TrimSpace(req.Author) == "" {
		injectError(w, http.StatusBadRequest, "author is required; it is resolved through the principal map")
		return
	}
	if err := injectFieldWellFormed("author", req.Author, injectMaxAuthorRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := injectFieldWellFormed("messageId", req.MessageID, injectMaxMessageIDRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := injectFieldWellFormed("clicked", req.Clicked, injectMaxMessageIDRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if strings.TrimSpace(req.Text) == "" {
		injectError(w, http.StatusBadRequest, "text is required")
		return
	}
	if len([]rune(req.Text)) > injectMaxTextRunes {
		injectError(w, http.StatusRequestEntityTooLarge,
			fmt.Sprintf("text is longer than %d runes", injectMaxTextRunes))
		return
	}
	if req.Clicked != "" {
		// A click names its report by the clicked message. The door reads
		// the root of that plant, and the turn carries it as its replyTo.
		root, refusal := a.clickedRoot(key, req)
		if refusal != "" {
			injectError(w, http.StatusBadRequest, refusal)
			return
		}
		req.ReplyTo = root
	}
	if req.Intent != "" && req.Intent != IntentConfirm {
		injectError(w, http.StatusBadRequest, fmt.Sprintf("intent is empty or %q", IntentConfirm))
		return
	}
	if req.Intent == IntentConfirm && !a.allowConfirm {
		injectError(w, http.StatusBadRequest, injectConfirmOffError)
		return
	}
	if req.Profile != "" && !lib.ValidSubjectToken(req.Profile) {
		injectError(w, http.StatusBadRequest, "profile is not an agent profile's name")
		return
	}
	if req.Profile == "" && len(req.Parameters) > 0 {
		injectError(w, http.StatusBadRequest, "parameters go with a profile; platform takes none")
		return
	}
	if req.ReplyTo != "" && !lib.ValidSubjectToken(req.ReplyTo) {
		injectError(w, http.StatusBadRequest, "replyTo is not a task id")
		return
	}
	if req.MemoryScope != "" && !injectMemoryScopePattern.MatchString(req.MemoryScope) {
		injectError(w, http.StatusBadRequest, injectMemoryScopeErr)
		return
	}

	a.handlerMu.RLock()
	handler := a.handler
	a.handlerMu.RUnlock()
	if handler == nil {
		injectError(w, http.StatusServiceUnavailable, "the gateway is not running the inject backend yet")
		return
	}

	messageID := req.MessageID
	// A caller-supplied id is the dedupe key; a minted one cannot repeat, so
	// there is nothing to dedupe on and nothing is recorded.
	var sub *injectSubmission
	// The wait for the turn's answer. A claimed POST waits on a context the
	// caller's disconnect does not cancel: the turn runs regardless once
	// handed over, and the whole point of the claim is that a retry arriving
	// after a dropped connection is answered with the task that turn
	// started -- which it cannot be if the original gave up on the turn the
	// moment its client went away. injectSubmitWait still bounds it.
	turnCtx := r.Context()
	if messageID == "" {
		messageID = injectInboundIDPrefix + randHex(messageIDHexWidth)
	} else {
		var seen bool
		sub, seen = a.claimSubmission(messageID, key)
		if seen {
			a.answerDuplicate(r.Context(), w, key, messageID, sub)
			return
		}
		turnCtx = context.WithoutCancel(r.Context())
		// Completed on every exit, whatever happens below (completeSubmission
		// is idempotent, so the normal completion wins and this is a no-op):
		// a submission whose done channel never closes would hold every
		// duplicate for the full wait and then answer it with nothing.
		defer a.completeSubmission(sub, "",
			"the first POST with this message id aborted before its turn answered", injectRefusalNoAnswer)
	}
	// A conversation an earlier gateway held is rebuilt first, so the turn
	// lands on its history and a repeat of a submission it holds is
	// answered with a task this door can show.
	recovered := a.recoverConversation(turnCtx, key)
	// Recorded before the turn, so Roster answers for this conversation even
	// if the gateway reads it inside handleInbound. It also mints the
	// conversation, which is why it comes before the counts: read from a
	// conversation that exists, they carry its generation, and the wait can
	// tell an eviction under it from a turn that did nothing.
	a.noteRequester(key, req.Author, recovered)
	// Read the counters BEFORE handing the message over, and only once no
	// earlier turn is still running, so the wait below cannot mistake a
	// previous turn's task or reply for this one's.
	deadline := time.Now().Add(injectSubmitWait)
	prior, ok := a.claimTurn(turnCtx, key, deadline)
	if !ok {
		note := earlierTurnNote()
		if sub != nil {
			a.completeSubmission(sub, "", note, injectRefusalNoAnswer)
		}
		a.log.Warn("inject: a POST was not handed over", "conversation", key, "messageId", messageID, "note", note)
		writeJSON(w, http.StatusOK, injectResponse{
			Conversation:           key,
			MessageID:              messageID,
			Note:                   note,
			Refusal:                injectRefusalNoAnswer,
			FirstEventGraceSeconds: int(a.firstEventGrace / time.Second),
		})
		return
	}

	handler(InboundMessage{
		Conversation: key,
		Kind:         injectConversationKind,
		AuthorID:     req.Author,
		MessageID:    messageID,
		Text:         req.Text,
		Intent:       req.Intent,
		Profile:      req.Profile,
		Parameters:   req.Parameters,
		ReplyTo:      req.ReplyTo,
		Click:        req.Clicked != "",
		Clicked:      req.Clicked,
		// The durable dedupe's key, over the caller's own id only: a minted
		// id can't repeat (injectSubmissionKey). The key does not hold
		// Clicked: a caller that reuses one id for a click on another plant,
		// with the same option reply, is answered with the task that the
		// first click started, as the in-memory dedupe answers it
		// (answerDuplicate).
		SubmissionKey: injectSubmissionKey(key, req.MessageID, req.Intent, req.Profile, req.Text),
		// Stamped rather than inferred: this door can be armed beside a real
		// backend, and the authority block has to name the door the message
		// came through rather than the backend the process was configured
		// with.
		Backend:     injectBackend,
		MemoryScope: req.MemoryScope,
	})

	taskID, note, refusal := a.awaitTurn(turnCtx, key, prior, deadline)
	if sub != nil {
		a.completeSubmission(sub, taskID, note, refusal)
	}
	if refusal != "" {
		a.log.Info("inject: the door started nothing for a POST",
			"conversation", key, "messageId", messageID, "refusal", refusal, "note", note)
	}
	matched := note == injectMatchedNote
	since := prior.lastSeq
	if matched {
		// The answer is an earlier attempt's, so the whole transcript, as an
		// in-memory duplicate is answered (answerDuplicate).
		since = 0
	}
	entries, _, _ := a.snapshot(key, since, "")
	writeJSON(w, http.StatusOK, injectResponse{
		Conversation:           key,
		TaskID:                 taskID,
		Accepted:               taskID != "",
		MessageID:              messageID,
		Entries:                entries,
		Note:                   note,
		Refusal:                refusal,
		FirstEventGraceSeconds: int(a.firstEventGrace / time.Second),
		Deduplicated:           matched,
	})
}

// noteRequester records who is talking on a conversation, for Roster and
// OpenDirect. recovered is whether the request has just rebuilt the
// conversation from its record (or found nothing to rebuild), so the mint
// here needn't be rebuilt again.
func (a *InjectAdapter) noteRequester(key, author string, recovered bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(key)
	conv.requester = author
	if recovered {
		conv.recovered = true
	}
	a.noteDirectLocked(author, key)
}

// noteDirectLocked records the conversation an author last spoke on, bounded
// at injectMaxDirectAuthors by first-seen order. Caller holds a.mu.
func (a *InjectAdapter) noteDirectLocked(author, key string) {
	if _, ok := a.directOf[author]; !ok {
		a.directOrder = append(a.directOrder, author)
	}
	a.directOf[author] = key
	for len(a.directOrder) > injectMaxDirectAuthors {
		delete(a.directOf, a.directOrder[0])
		a.directOrder = a.directOrder[1:]
	}
}

// forgetDirectLocked drops an author's mapping and its place in the order, so
// an author noted again later is counted once. Caller holds a.mu.
func (a *InjectAdapter) forgetDirectLocked(author string) {
	delete(a.directOf, author)
	for i, candidate := range a.directOrder {
		if candidate == author {
			a.directOrder = append(a.directOrder[:i], a.directOrder[i+1:]...)
			return
		}
	}
}

// handleCancel is POST /conversations/<key>/cancel: stop whatever is running
// on the conversation.
//
// A route rather than the text path. The gateway reaches cancel from a
// message whose whole text is "stop" (chattext.IsStop), which is the right
// affordance for a human and the wrong one for a program: it makes a control
// action depend on a phrase list, it cannot be told apart from a user asking
// the agent to stop something in the world, and a caller that means "cancel"
// would be sending an ask that the gateway has to classify back into an
// intent. The message this delivers carries IntentCancel, and handleInbound
// takes the same branch it takes for the text -- so what lands on the bus is
// the same kind: cancel envelope, with nothing forked between the two paths.
func (a *InjectAdapter) handleCancel(w http.ResponseWriter, r *http.Request, key string) {
	if r.Method != http.MethodPost {
		injectError(w, http.StatusMethodNotAllowed, "POST only")
		return
	}
	var req cancelRequest
	body := http.MaxBytesReader(w, r.Body, injectMaxBodyBytes)
	if err := json.NewDecoder(body).Decode(&req); err != nil {
		injectError(w, http.StatusBadRequest, "malformed body: "+err.Error())
		return
	}
	if strings.TrimSpace(req.Author) == "" {
		injectError(w, http.StatusBadRequest,
			"author is required: a cancel is verified like any other message on the conversation")
		return
	}
	if err := injectFieldWellFormed("author", req.Author, injectMaxAuthorRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if err := injectFieldWellFormed("messageId", req.MessageID, injectMaxMessageIDRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}

	a.handlerMu.RLock()
	handler := a.handler
	a.handlerMu.RUnlock()
	if handler == nil {
		injectError(w, http.StatusServiceUnavailable, "the gateway is not running the inject door yet")
		return
	}

	messageID := req.MessageID
	if messageID == "" {
		messageID = injectInboundIDPrefix + randHex(messageIDHexWidth)
	}
	// Requester first, then the claim, for the reasons handleInject gives.
	a.noteRequester(key, req.Author, false)
	deadline := time.Now().Add(injectSubmitWait)
	// The claim is taken on a context the client cannot end: a caller that
	// gives up while an earlier turn is still running has still asked for
	// the stop, and a cancel that is never handed over leaves the stray
	// running with nobody to stop it. The bound alone ends the claim. The
	// wait below stays on the request's context; once the message is
	// handed over there is nothing left to do for a client that has gone.
	prior, ok := a.claimTurn(context.WithoutCancel(r.Context()), key, deadline)
	if !ok {
		writeJSON(w, http.StatusOK, injectResponse{
			Conversation:           key,
			MessageID:              messageID,
			Note:                   earlierTurnNote(),
			Refusal:                injectRefusalNoAnswer,
			FirstEventGraceSeconds: int(a.firstEventGrace / time.Second),
		})
		return
	}
	handler(InboundMessage{
		Conversation: key,
		Kind:         injectConversationKind,
		AuthorID:     req.Author,
		MessageID:    messageID,
		Backend:      injectBackend,
		Intent:       IntentCancel,
		TaskID:       strings.TrimSpace(req.TaskID),
	})

	published, note, refusal := a.awaitCancel(r.Context(), key, prior, deadline)
	if refusal != "" {
		a.log.Info("inject: the door published no cancel for a cancel request",
			"conversation", key, "messageId", messageID, "refusal", refusal, "note", note)
	}
	entries, _, _ := a.snapshot(key, prior.lastSeq, "")
	writeJSON(w, http.StatusOK, injectResponse{
		Conversation:           key,
		MessageID:              messageID,
		Entries:                entries,
		Note:                   note,
		Refusal:                refusal,
		CancelPublished:        published,
		FirstEventGraceSeconds: int(a.firstEventGrace / time.Second),
	})
}

// awaitCancel waits for the gateway to deal with a cancel and says whether a
// cancel envelope reached the bus.
//
// Read off the end of the turn, for the reason awaitTurn gives and one of its
// own: every path answers the conversation with a post, so an entry is not
// evidence the cancel went -- "🤷 this conversation never held task", "task
// predates this record's correlation ids" and "⚠️ could not send the stop"
// are posts too. A caller telling those from a success would be matching the
// gateway's prose, which is what the POST route's refusal codes exist to
// avoid. So the door watches the publish (TaskObserver.CancelPublished) and
// reads its absence at the end of the turn as the refusal.
func (a *InjectAdapter) awaitCancel(ctx context.Context, key string, prior injectCounts,
	deadline time.Time) (bool, string, string) {
	for {
		now := a.counts(key)
		switch {
		case now.gen != prior.gen:
			return false, remadeNote(), injectRefusalNoCancel
		case now.cancelsPublished > prior.cancelsPublished:
			return true, "", ""
		case now.drops > prior.drops:
			return false, "the gateway dropped this cancel: its principal map does not carry the " +
				"author, so nothing was cancelled", injectRefusalUnverifiedAuthor
		case now.turns > prior.turns:
			return false, "the turn ended without the gateway putting a cancel on the bus; its " +
				"reply on the conversation says why, and whatever the task was doing it is still " +
				"doing", injectRefusalNoCancel
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return false, fmt.Sprintf("the gateway did not finish this cancel's turn within %s",
				injectSubmitWait), injectRefusalNoAnswer
		}
		woken := a.waitCh()
		timer := time.NewTimer(min(remaining, injectPollInterval))
		select {
		case <-ctx.Done():
			timer.Stop()
			return false, "the caller went away before the gateway answered", injectRefusalNoAnswer
		case <-woken:
		case <-timer.C:
		}
		timer.Stop()
	}
}

// awaitTurn waits for the gateway to say what it did with a message, and
// returns the task id it started, or a note and one of the refusal codes.
//
// The answer is a task whose submission reached the bus, and not merely one
// the gateway minted. startTask announces the id, posts the placeholder,
// writes the record and then publishes; if the publish fails it edits the
// placeholder to say so, clears the active task and returns, and nothing is
// on any subject. Answering at the announcement would hand a caller an id
// for a task no executor can ever see, and it would wait out its whole
// budget for a terminal that cannot come. So the wait ends on the accept
// (TaskObserver.TaskAccepted) or on the gateway's own terminal for the same
// task, which is the publish-failed refusal.
//
// The other endings are read off the end of the turn rather than guessed
// from the transcript (InboundObserver.TurnFinished). A post is not proof the
// turn started nothing: handleInbound posts BEFORE startTask on the heal
// paths (a stale task's status card, the never-started notice), so a door
// concluding "answered without a task" from entries alone can answer a caller
// that nothing started while the turn goes on to mint a task -- which then
// runs with nobody watching it and nobody to cancel it. Once the turn is
// over, what the door can see is all there is, and the refusal is a fact: a
// drop, a reply with no task, or nothing at all.
//
// The drop is a signal rather than a post for a related reason: the gateway's
// notice is posted once per sender, so the second drop from the same author
// posts nothing at all.
//
// Each look is one reading under the lock (injectTurn), and a conversation
// evicted and minted again under the wait is refused as such rather than
// classified from the new incarnation's counters. The deadline is the
// request's, set at its arrival and already partly spent by claimTurn; see
// there for why the two do not each get a whole bound.
func (a *InjectAdapter) awaitTurn(ctx context.Context, key string, prior injectCounts, deadline time.Time) (string, string, string) {
	for {
		// Everything below is classified from this one reading; see
		// injectTurn for why it is not several.
		turn := a.turnSince(key, prior)
		if turn.remade {
			// The conversation under this wait was evicted and minted again,
			// and none of its counters answer for prior any more. Said
			// rather than read off the new incarnation, whose zeroes would
			// pass for a turn that did nothing.
			return "", remadeNote(), injectRefusalNoAnswer
		}
		if turn.accepted != "" {
			return turn.accepted, "", ""
		}
		if turn.matched != "" {
			// The turn repeated a submission the record holds, and the
			// gateway started nothing: the first attempt's task is the
			// answer, as an in-memory duplicate's is (answerDuplicate).
			return turn.matched, injectMatchedNote, ""
		}
		if turn.failed != "" {
			return "", fmt.Sprintf("the gateway minted task %s and could not put it on the bus; "+
				"it has released the conversation and nothing is running", turn.failed), injectRefusalPublishFailed
		}
		if turn.acceptedGone || turn.failedGone {
			// More than this door retains has happened on the conversation
			// since the message was handed over, so the answer to this POST
			// has scrolled off. Said rather than guessed: the id at the
			// nearest position it still holds would be another task's.
			return "", fmt.Sprintf("more than %d tasks have started on this conversation since "+
				"this message was routed, so what became of it is no longer retained",
				injectMaxEntries), injectRefusalNoAnswer
		}
		now := turn.now
		if now.turns > prior.turns {
			// The turn is over and no task of it reached the bus. Which
			// refusal it is follows from what the turn did, in the order the
			// gateway could have done them.
			switch {
			case now.drops > prior.drops:
				return "", "the gateway dropped this message: its principal map does not carry the " +
					"author, so nothing was started (the notice naming the author is posted once per " +
					"sender, so it may not be in the entries)", injectRefusalUnverifiedAuthor
			case now.queued > prior.queued:
				// Parked at the session cap: the queued notice is in the
				// entries, and the task, if a slot frees inside the line's
				// bound, is a later task entry on this conversation.
				return "", "every session worker is busy, so this turn waits in the gateway's line; " +
					"the queued notice is in entries, and the task it starts when a worker frees " +
					"appears on this conversation (a task entry, then its answer and terminal)", injectRefusalQueued
			case now.starts > prior.starts:
				// Announced, and the turn ended without the publish either
				// succeeding or failing. startTask's own paths all end in one
				// or the other, so this is a turn that unwound past it.
				return "", fmt.Sprintf("the gateway minted task %s and the turn ended without putting "+
					"it on the bus or saying it could not", turn.started), injectRefusalNoAnswer
			case now.entries > prior.entries:
				return "", "the gateway answered this turn without starting a task (a steer, a status " +
					"answer, a stop, or a refused option click); the reply is in entries", injectRefusalNoTask
			default:
				return "", "the turn ended with the gateway neither starting a task nor posting a reply",
					injectRefusalNoAnswer
			}
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			// The turn never ended, which is the gateway itself being stuck:
			// handleInbound runs under its own turn timeout, below this
			// bound, so reaching here means it has not returned at all.
			if turn.started != "" {
				return "", fmt.Sprintf("the gateway minted task %s and within %s neither put it on the "+
					"bus nor said it could not", turn.started, injectSubmitWait), injectRefusalNoAnswer
			}
			return "", fmt.Sprintf("the gateway did not finish this turn within %s",
				injectSubmitWait), injectRefusalNoAnswer
		}
		woken := a.waitCh()
		timer := time.NewTimer(min(remaining, injectPollInterval))
		select {
		case <-ctx.Done():
			timer.Stop()
			return "", "the caller went away before the gateway answered", injectRefusalNoAnswer
		case <-woken:
		case <-timer.C:
		}
		timer.Stop()
	}
}

// handleConversation is GET /conversations/<key>: what the relay has posted,
// and on request what the gateway's session record is doing.
//
// Query parameters: after returns only entries past that sequence, task names
// the task whose terminal state the reply should carry, and wait is how many
// seconds to block for something new (or for that task's terminal) before
// answering. The three together are the whole of "await terminal of task id
// X": poll with the last sequence and the task id, and each reply carries
// both the new chat lines and the answer to whether it is over.
//
// probe=1 adds the thing a program needs and the transcript cannot give it:
// the gateway's session record for the conversation and the state of its
// task's stream, read with nothing changed (ConversationProbe). It is how a
// caller learns, without sending a message that would itself become a turn,
// whether any executor has touched its task, whether the task has sat queued
// (submitted) or run (working), how old it is against the gateway's grace,
// and what the run has called so far (the activity artifact, which the relay
// never posts) -- and classifies for itself. With task=, the probe reads that
// task's stream whether or not the record still holds it as active: the
// relay clears the active task when it posts the terminal, so this is how a
// caller reads a finished run's trace after the relay has released it;
// without task= the probe reads the record's active task, and a released
// conversation reads as no stream at all. The probe runs before the wait, so a
// caller that reads a terminal on the stream does not wait on the relay for
// it, and again after any wait that blocked, so the probe in the reply
// describes the same instant as the entries beside it: a caller classifying
// "nothing on the stream past the grace" off a probe taken thirty seconds
// before the entry that woke the wait would call a task that has just started
// one that nobody took.
func (a *InjectAdapter) handleConversation(w http.ResponseWriter, r *http.Request) {
	if !a.authorized(w, r) {
		return
	}
	raw := strings.TrimPrefix(r.URL.Path, conversationsPath)
	// The cancel and plant routes live under the conversation they act on,
	// so one pattern serves all three and the key is parsed once.
	cancel := strings.HasSuffix(raw, cancelSuffix)
	if cancel {
		raw = strings.TrimSuffix(raw, cancelSuffix)
	}
	plantReport := !cancel && strings.HasSuffix(raw, plantReportSuffix)
	if plantReport {
		raw = strings.TrimSuffix(raw, plantReportSuffix)
	}
	if raw == "" {
		injectError(w, http.StatusBadRequest, "no conversation in the path")
		return
	}
	// The path may carry the whole key, prefix included: it is the key the
	// POST reply handed back, and asking a caller to strip and re-add the
	// prefix is how the two ends come to disagree about what a key is. The
	// same bound and character check as the POST, because the cancel route
	// hands the key to handleInbound, where it becomes a session record's
	// key and an ingress log line exactly as a POST's does; the path is
	// percent-decoded by the time it is read, so a newline arrives as one.
	key, err := injectConversationKey(raw)
	if err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if cancel {
		a.handleCancel(w, r, key)
		return
	}
	if plantReport {
		a.handlePlantReport(w, r, key)
		return
	}
	if r.Method != http.MethodGet {
		injectError(w, http.StatusMethodNotAllowed, "GET only")
		return
	}
	after, err := intParam(r, "after")
	if err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	waitSeconds, err := intParam(r, "wait")
	if err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	wait := time.Duration(waitSeconds) * time.Second
	if wait > injectMaxWait {
		wait = injectMaxWait
	}
	taskID := r.URL.Query().Get("task")
	chainUsage := r.URL.Query().Get(usageParam) == usageChain
	probeAsked, err := intParam(r, probeParam)
	if err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	// A conversation an earlier gateway held is rebuilt before it is read,
	// so a caller following `after` from that gateway reads on.
	a.recoverConversation(r.Context(), key)
	var probed *probeReport
	if probeAsked != 0 {
		probed = a.runProbe(r.Context(), key, taskID, chainUsage)
		probed.LastPost = a.lastPost(key)
		if probed.Final {
			// A terminal on the stream is the answer; nothing the relay
			// posts after it changes the classification, so the wait is
			// not owed.
			wait = 0
		}
	}

	deadline := time.Now().Add(wait)
	waited := false
	for {
		entries, lastSeq, terminal := a.snapshot(key, after, taskID)
		if len(entries) > 0 || terminal != "" || !time.Now().Before(deadline) {
			if probeAsked != 0 && waited {
				// Time moved on under the wait; the probe has to describe
				// where the stream is now, beside the entries that are.
				probed = a.runProbe(r.Context(), key, taskID, chainUsage)
				probed.LastPost = a.lastPost(key)
			}
			writeJSON(w, http.StatusOK, conversationResponse{
				Conversation: key,
				Entries:      entries,
				LastSeq:      lastSeq,
				Terminal:     terminal,
				Probe:        probed,
			})
			return
		}
		waited = true
		woken := a.waitCh()
		timer := time.NewTimer(min(time.Until(deadline), injectPollInterval))
		select {
		case <-r.Context().Done():
			timer.Stop()
			return
		case <-woken:
		case <-timer.C:
		}
		timer.Stop()
	}
}

// runProbe asks the gateway about a conversation -- the task taskID names,
// or its active task when taskID is "" -- and puts the answer on the wire.
// Never a failure status: the transcript half of the reply is good whatever
// the probe found, and a caller reads "could not look" out of the report's
// error rather than out of a 5xx it would retry the whole poll for.
func (a *InjectAdapter) runProbe(ctx context.Context, key, taskID string, chainUsage bool) *probeReport {
	if a.probe == nil {
		return &probeReport{Error: "the gateway offered this door no probe"}
	}
	if chainUsage {
		ctx = withChainUsage(ctx)
	}
	ctx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	state, err := a.probe(ctx, key, taskID)
	report := &probeReport{
		Backend:        state.Backend,
		InjectOnly:     state.InjectOnly,
		GraceSeconds:   int(state.Grace / time.Second),
		ContextID:      state.ContextID,
		Active:         state.Active,
		TaskID:         state.TaskID,
		AgeSeconds:     int(state.Age / time.Second),
		Detached:       state.Detached,
		ExecutorState:  string(state.ExecutorState),
		Final:          state.Final,
		ReachedWorking: state.ReachedWorking,
		// Bounded like an entry: a result is an agent's report and rides
		// the same in-memory transcript budget.
		TerminalSource:  string(state.TerminalSource),
		Result:          truncateRunes(state.Result, injectMaxEntryBytes),
		Reason:          truncateRunes(state.Reason, injectMaxEntryBytes),
		Progress:        truncateRunes(state.Progress, injectMaxEntryBytes),
		Usage:           state.Usage,
		ChildUsage:      state.ChildUsage,
		UsagePartial:    state.UsagePartial,
		ChildAddressees: state.ChildAddressees,
		ChildCount:      state.ChildCount,
		Route:           state.Route,
		SessionPod:      state.SessionPod,
	}
	if state.Children != nil {
		kids := make([]probeChild, 0, len(state.Children))
		for _, c := range state.Children {
			kids = append(kids, probeChild{
				TaskID:         c.TaskID,
				Addressee:      c.Addressee,
				ExecutorState:  string(c.State),
				Final:          c.Final,
				Unread:         c.Unread,
				Result:         truncateRunes(c.Result, injectMaxEntryBytes),
				Reason:         truncateRunes(c.Reason, injectMaxEntryBytes),
				Question:       truncateRunes(c.Question, injectMaxEntryBytes),
				TerminalSource: string(c.TerminalSource),
			})
		}
		report.Children = &kids
	}
	// Non-nil is the fact that the stream was read (ConversationState.
	// Activity), and the pointer carries that fact onto the wire.
	if state.Activity != nil {
		trace := state.Activity
		if len(trace) > injectMaxActivityEntries {
			report.ActivityDropped = len(trace) - injectMaxActivityEntries
			trace = trace[len(trace)-injectMaxActivityEntries:]
		}
		// Each entry is bounded like every other probe string: the bridge
		// caps its inputs, the worker adapter does not, and the trace rides
		// every poll.
		for i := range trace {
			if len(trace[i]) > injectMaxEntryBytes {
				trace[i] = capActivityEntry(trace[i])
			}
		}
		report.Activity = &trace
	}
	if !state.SubmittedAt.IsZero() {
		report.SubmittedAt = state.SubmittedAt.UTC().Format(time.RFC3339Nano)
	}
	if err != nil {
		if state.TaskID != "" {
			// The probe was about this task: the one that the request names, or the active one.
			a.log.Warn("the read route could not probe a conversation", "conversation", key, lib.LogKeyTask, state.TaskID, "err", err)
		} else {
			// No record says a task: the probe is about none, or the read
			// of the conversation failed. The id that the request names is
			// the caller's word, and the line does not carry it.
			a.log.Warn("the read route could not probe a conversation", "conversation", key, "err", err)
		}
		report.Error = err.Error()
	}
	return report
}

// activityEntryKeys are the keys of an activity entry as both executors
// publish it (ActivityEntry in the bridge, the worker adapter's record);
// anything else on an over-size entry is dropped before the input is.
var activityEntryKeys = map[string]bool{"tool": true, "input": true, "callId": true, "status": true, "errorType": true, "durationMs": true, "at": true, "dropped": true}

// activityEntryNumberKeys are the entry keys whose value is a number; one
// carrying anything else is outside the entry's shape and is dropped and
// named like an extra key, so its bulk is never charged to the input.
var activityEntryNumberKeys = map[string]bool{"durationMs": true, "dropped": true}

// capActivityEntry replaces an over-size activity entry with a stand-in that
// keeps what a grader reads (the tool, and a tool_call wrapper's nested
// names) and says what was cut, in the bridge's own stand-in shape: the
// whole input for an ordinary entry, each call's arguments for a wrapper,
// where a call whose arguments are small is kept whole.
func capActivityEntry(raw json.RawMessage) json.RawMessage {
	var entry map[string]any
	if err := json.Unmarshal(raw, &entry); err != nil {
		return json.RawMessage(`{"tool":"","input":{"truncated":true,"bytes":` + strconv.Itoa(len(raw)) + `,"head":""}}`)
	}
	// First the fields beside the input, each to a small bound: an entry
	// whose bulk is a callId or a timestamp keeps its input untouched and
	// claims no cut of it.
	for key, limit := range map[string]int{"tool": injectMaxEntryToolBytes, "callId": injectMaxEntryFieldBytes, "status": injectMaxEntryFieldBytes, "errorType": injectMaxEntryFieldBytes, "at": injectMaxEntryFieldBytes} {
		if v, ok := entry[key].(string); ok {
			entry[key] = truncateRunes(v, limit)
		}
	}
	if out, err := json.Marshal(entry); err == nil && len(out) <= injectMaxEntryBytes {
		return out
	}
	// Then any key outside the entry's shape (an executor's extra field, a
	// result some adapter attached): dropped, and named, so a cut there is
	// not charged to the input. The names are bounded too (the first
	// injectMaxDroppedKeys, each to a field's length, then a count), so an
	// entry whose bulk is many small extra keys ends here with its input
	// whole and claims no cut of it.
	var dropped []string
	for key, v := range entry {
		_, number := v.(float64)
		if !activityEntryKeys[key] || (activityEntryNumberKeys[key] && !number) {
			dropped = append(dropped, key)
		}
	}
	if len(dropped) > 0 {
		sort.Strings(dropped)
		for _, key := range dropped {
			delete(entry, key)
		}
		named := make([]string, 0, min(len(dropped), injectMaxDroppedKeys+1))
		for _, key := range dropped[:min(len(dropped), injectMaxDroppedKeys)] {
			named = append(named, truncateRunes(key, injectMaxEntryFieldBytes))
		}
		if rest := len(dropped) - injectMaxDroppedKeys; rest > 0 {
			named = append(named, "+"+strconv.Itoa(rest)+" more")
		}
		entry["droppedKeys"] = named
		if out, err := json.Marshal(entry); err == nil && len(out) <= injectMaxEntryBytes {
			return out
		}
	}
	// The input is the bulk. The tool_call wrapper keeps its nested names,
	// each call's arguments replaced by the bridge's own stand-in shape with
	// that call's size, and everything else inside it (a key beside calls,
	// an element that is not a named call) kept when small and a stand-in
	// of its own size otherwise, so every cut is said; any other input
	// becomes the stand-in with the input's own size.
	rawInput := entry["input"]
	stand := map[string]any{"truncated": true, "bytes": marshalLen(rawInput), "head": ""}
	entry["input"] = stand
	tool, _ := entry["tool"].(string)
	if in, ok := rawInput.(map[string]any); ok && tool == injectWrapperTool {
		if calls, ok := in["calls"].([]any); ok {
			kept := make(map[string]any, len(in))
			for k, v := range in {
				if k != "calls" {
					kept[k] = smallOrStandIn(v)
				}
			}
			names := make([]any, 0, len(calls))
			for _, c := range calls {
				m, isObject := c.(map[string]any)
				n, named := m["name"].(string)
				if !isObject || !named {
					names = append(names, smallOrStandIn(c))
					continue
				}
				// Everything of the call but its name is cut, under
				// whatever key it sat, and the stand-in says how much;
				// a call whose other keys are small (an empty
				// arguments object, an id) keeps them, since there is
				// nothing to cut.
				call := map[string]any{"name": n}
				size := 0
				for k, v := range m {
					if k != "name" {
						size += marshalLen(v)
					}
				}
				if size > injectMaxNestedCallBytes {
					call["arguments"] = map[string]any{"truncated": true, "bytes": size, "head": ""}
				} else {
					for k, v := range m {
						call[k] = v
					}
				}
				names = append(names, call)
			}
			kept["calls"] = names
			entry["input"] = kept
		}
	}
	if out, err := json.Marshal(entry); err == nil && len(out) <= injectMaxEntryBytes {
		return out
	}
	// Still over (very many nested names): the tool and the stand-in alone.
	out, err := json.Marshal(map[string]any{"tool": tool, "input": stand})
	if err != nil {
		return raw[:0]
	}
	return out
}

// marshalLen is the JSON size of v, 0 when it does not marshal.
func marshalLen(v any) int {
	b, err := json.Marshal(v)
	if err != nil {
		return 0
	}
	return len(b)
}

// smallOrStandIn keeps v when its JSON is at most injectMaxNestedCallBytes
// and replaces it with a stand-in of its size otherwise.
func smallOrStandIn(v any) any {
	if n := marshalLen(v); n > injectMaxNestedCallBytes {
		return map[string]any{"truncated": true, "bytes": n, "head": ""}
	}
	return v
}

// injectConversationKey validates a caller's conversation id and prefixes it.
//
// The prefix is not decoration: the key becomes the session registry's key
// and the audience's conversation in every authority block, and a synthetic
// conversation that could spell itself as a Google Chat thread resource name
// would be indistinguishable from a real one in the audit record. A caller
// that supplies the prefix itself is accepted unchanged, so the key from a
// POST reply can be handed straight back.
func injectConversationKey(raw string) (string, error) {
	key := strings.TrimSpace(raw)
	if key == "" {
		return "", fmt.Errorf("conversation is required")
	}
	for _, r := range key {
		// A control character would ride into the ingress log and the KV
		// key; neither has any business carrying a newline.
		if unicode.IsControl(r) {
			return "", fmt.Errorf("conversation contains a control character")
		}
	}
	if !strings.HasPrefix(key, injectKeyPrefix) {
		if strings.Contains(key, ":") {
			return "", fmt.Errorf("conversation must not contain a colon unless it starts with %q: "+
				"the prefix is what keeps a synthetic conversation distinguishable from a real backend's",
				injectKeyPrefix)
		}
		key = injectKeyPrefix + key
	}
	if key == injectKeyPrefix {
		// The prefix alone is an empty conversation id wearing the prefix,
		// and would otherwise pass every check the bare empty string fails.
		return "", fmt.Errorf("conversation is required after the %q prefix", injectKeyPrefix)
	}
	// Bounded once the prefix is settled, so the key a POST answers with is a
	// key the read and cancel routes accept: the prefix is part of what rides
	// into the KV key and the log line either way, and measuring the raw value
	// on the POST and the prefixed one on the GET would accept a key on the
	// way in that it refuses on the way back.
	if len([]rune(key)) > injectMaxKeyRunes {
		return "", fmt.Errorf("conversation is longer than %d runes", injectMaxKeyRunes)
	}
	return key, nil
}

// injectFieldWellFormed bounds a caller-supplied string the way
// injectConversationKey bounds the key, for the same reasons: the author and
// the message id ride into the drop notice, the ingress log and the door's
// own memory (directOf, the dedupe set). Blankness is the caller's check,
// because each route says its own thing about why a field is required, and
// an absent message id is minted rather than refused.
func injectFieldWellFormed(field, value string, maxRunes int) error {
	if len([]rune(value)) > maxRunes {
		return fmt.Errorf("%s is longer than %d runes", field, maxRunes)
	}
	for _, r := range value {
		if unicode.IsControl(r) {
			return fmt.Errorf("%s contains a control character", field)
		}
	}
	return nil
}

// intParam reads a non-negative integer query parameter, absent meaning zero.
func intParam(r *http.Request, name string) (int, error) {
	raw := r.URL.Query().Get(name)
	if raw == "" {
		return 0, nil
	}
	value, err := strconv.Atoi(raw)
	if err != nil || value < 0 {
		return 0, fmt.Errorf("%s must be a non-negative integer, got %q", name, raw)
	}
	return value, nil
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func injectError(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"error": message})
}

// handleMemoryReset serves POST /memory/reset on the dev/eval-only inject door,
// clearing personal conversational memory notes for a mapped eval author
// (optionally scoped by memoryScope) so repeated eval runs leave zero residue.
func (a *InjectAdapter) handleMemoryReset(w http.ResponseWriter, r *http.Request) {
	if !a.authorized(w, r) {
		return
	}
	if r.Method != http.MethodPost {
		injectError(w, http.StatusMethodNotAllowed, injectMemoryResetMethodErr)
		return
	}
	var req injectMemoryResetRequest
	body := http.MaxBytesReader(w, r.Body, injectMaxBodyBytes)
	dec := json.NewDecoder(body)
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		injectError(w, http.StatusBadRequest, injectMemoryResetMalformedPfx+err.Error())
		return
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		injectError(w, http.StatusBadRequest, injectMemoryResetTrailingErr)
		return
	}
	if strings.TrimSpace(req.Author) == "" {
		injectError(w, http.StatusBadRequest, injectMemoryResetAuthorReqErr)
		return
	}
	if err := injectFieldWellFormed(injectMemoryResetAuthorField, req.Author, injectMaxAuthorRunes); err != nil {
		injectError(w, http.StatusBadRequest, err.Error())
		return
	}
	if req.MemoryScope != "" && !injectMemoryScopePattern.MatchString(req.MemoryScope) {
		injectError(w, http.StatusBadRequest, injectMemoryScopeErr)
		return
	}
	if a.memoryReset == nil {
		injectError(w, http.StatusServiceUnavailable, injectMemoryResetUnavailErr)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), injectMemoryResetTimeout)
	defer cancel()
	deleted, err := a.memoryReset(ctx, req.Author, req.MemoryScope)
	if err != nil {
		if errors.Is(err, errInjectAuthorUnknown) {
			injectError(w, http.StatusBadRequest, errInjectAuthorUnknown.Error())
			return
		}
		injectError(w, http.StatusInternalServerError, injectMemoryResetFailedErr)
		return
	}
	writeJSON(w, http.StatusOK, injectMemoryResetResponse{OK: true, Deleted: deleted})
}
