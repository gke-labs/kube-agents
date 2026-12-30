package gateway

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

// The console backend: the web console's chat door, over core NATS.
//
// A browser holding the `console` credential publishes ConsoleInFrame JSON
// to chat.console.<token>.in; this adapter turns each into one InboundMessage
// and the gateway handles it like any DM. The gateway's own notices (the
// placeholder while a pod comes up, the rolling progress line, drop notices)
// go back as ConsoleOutFrame JSON on chat.console.<token>.out. So does each
// task's end, as one frame naming the task (PostTerminal, from the gateway's
// consoleFrame): one per delegation chain, under the task the turn started,
// as every observer is told. The page renders answers from TASKS and skips
// those frames, so for the page a lost .out frame still costs a notice and
// never an answer. A console client such as the MCP server reads each end
// here as it happens; .out is core NATS, so a frame missed across a restart
// is recovered from TASKS, which the console identity can read.
//
// A confirm (IntentConfirm) has a subject of its own,
// chat.console.<token>.confirm, which only the human console user may
// publish on: the console MCP server holds a separate identity
// (console-mcp) with the same frame door on .in and no grant on .confirm,
// so a model driving it cannot confirm a change. A frame on .in never
// carries the intent, whatever its kind says.
//
// Identity is the grant. Only the `console` user may publish on
// chat.console.*.confirm, and only `console` and `console-mcp` on
// chat.console.*.in (the operator's consoleIdentity and
// consoleMCPIdentity), so the sender IS
// consoleAuthor and resolves to consolePrincipal with no mapping table in
// between - the same subject-derived identity every other writer on this bus
// has. One shared principal is the posture until the account split.
const (
	consoleBackend    = "console"
	consoleAuthor     = "console"
	consolePrincipal  = "nats:console"
	consoleVerifiedBy = "nats-grant"
	consoleKeyPrefix  = "console:"

	consoleInSubjectWildcard = "chat.console.*.in"
	// consoleConfirmSubjectWildcard is the confirm door: a frame here is
	// the same ask as one on .in, sent with IntentConfirm. It is the
	// operator's a2aConsoleConfirmSubject (platformagent_a2a_identities.go),
	// spelled again because the modules cannot import each other.
	consoleConfirmSubjectWildcard = "chat.console.*.confirm"
	// consoleInSuffix and consoleConfirmSuffix are the last subject token
	// of each door, which is how inbound tells them apart.
	consoleInSuffix      = "in"
	consoleConfirmSuffix = "confirm"
	// consoleSubjectRoot and consoleSubjectFamily are the first two subject
	// tokens every console door carries; inbound checks them before it
	// reads the door, so a frame on any other subject is not a console turn.
	consoleSubjectRoot   = "chat"
	consoleSubjectFamily = "console"
	// consoleSubjectTokens is the token count of a console door subject.
	consoleSubjectTokens = 4

	// consoleConnName is the adapter's NATS connection name, and the
	// "console" field on its connection-state log lines.
	consoleConnName = "a2a-gateway-console"

	// consoleBootIDBytes is the random prefix on notice ids, per adapter:
	// 4 bytes (8 hex characters) keeps ids from repeating across restarts.
	consoleBootIDBytes = 4

	// bytesPerKiB names the unit consoleTextCap is expressed in, so the
	// oversize notice's "N KiB" can be derived from the cap rather than
	// hardcoded and left free to drift from it.
	bytesPerKiB = 1024

	// consoleTextCap bounds one frame's text. A browser can publish up to
	// the server's max_payload (1 MiB by default), which is far more ask
	// than the gateway should forward as a task; the ask echo in the
	// session record is truncated anyway. 16 KiB is roomy for a chat turn.
	consoleTextCap = 16 * bytesPerKiB

	// consoleMessageIDCap bounds a frame's messageId. Unlike Discord's and
	// Google Chat's, this id is chosen by the sender, and it reaches a log
	// line on every drop path and the task ingress line on every accepted
	// frame. Without a cap the only bound is the server's max_payload -- 1
	// MiB by default, and the operator's render sets none -- so one frame
	// could write a megabyte of log. An id is an identifier, not content;
	// 256 bytes is far past any the page has reason to mint.
	consoleMessageIDCap = 256

	// consoleQueueCap bounds the turns waiting behind one console
	// conversation. The chat backends are paced by their platforms and the
	// inject door holds one turn per conversation, but a console frame
	// arrives as fast as the credential holder publishes, and the inbox
	// never pushes back, so without a cap one tab could grow the gateway's
	// memory until the pod is killed. A person typing never has more than a
	// couple of turns waiting.
	consoleQueueCap = 8

	// consoleFrameKindResult marks a frame carrying a task's terminal: its
	// answer, or the failed, canceled or rejected notice. A notice about a
	// turn (the placeholder, a status answer) carries no kind, so a client
	// waiting on a turn can tell the two apart.
	consoleFrameKindResult = "result"
	// consoleFrameKindRefused marks the notice for a frame the gateway
	// refused, naming that frame (InReplyTo, #9982), on the frame's own
	// reply subject: the frame's turn ends there, with no task and no result
	// frame to wait for. Its copy on .out has no kind (PostRefusal).
	consoleFrameKindRefused = "refused"
	// consoleFrameKindNotice marks the end of a frame's turn that started no
	// task (a stop, a status ask, a command, a steer), naming that frame
	// (InReplyTo, #9982). It carries no text: the turn's answer is the
	// notice the gateway posted before it.
	consoleFrameKindNotice = "notice"
	// consoleFrameKindNotify marks a frame carrying a chat.notify post aimed
	// at the conversation (a kanban card's report), as distinct from a
	// notice about a turn and from a task's terminal.
	consoleFrameKindNotify = "notify"
	// consoleFrameKindStep marks one tool step of a turn's own task, live
	// (console_step_frames.go): never a turn's end, a result or a report.
	consoleFrameKindStep = "step"
	// consoleNotifyIDPrefix starts a notify frame's messageId; the rest is
	// the adapter's boot id and a counter, as a notice's is.
	consoleNotifyIDPrefix = "n-"
	// consoleResultIDPrefix starts a terminal frame's messageId, which is
	// r-<taskId>-<state>: a redelivered end repeats its id and a client can
	// drop the repeat, while a different end of the same task (a
	// never-started heal, then the task's late completion) is a new frame.
	consoleResultIDPrefix = "r-"
	// consoleNeverStartedText is a terminal frame's text for a task the
	// heal released because it produced nothing (TerminalNeverStarted).
	consoleNeverStartedText = "⚠️ the task produced nothing on its event stream and was released"
	// consoleResultTextCap bounds a terminal frame's text. The frame goes out
	// whole, under the server's max_payload (1 MiB by default; the render
	// sets none); PostTerminal cuts again if escaping still takes it past.
	// An answer past the cap is cut and says so; the task's result artifact
	// keeps it whole on TASKS.
	consoleResultTextCap = 256 * bytesPerKiB
	// consoleResultStashCap bounds the deliverables consoleResultStash
	// holds. Each is taken by the terminal that follows it on the same
	// worker (observeDelivered puts only when one will follow), so the
	// stash holds about one per conversation mid-terminal; past the cap one
	// entry is evicted, and a terminal whose deliverable went says the
	// result is on the stream (completedNonTextResult).
	consoleResultStashCap = 1024
	// consoleResultShrinkNum/Den is the extra cut (nine tenths of the share
	// that fits) PostTerminal takes when an encoded frame is still too big.
	consoleResultShrinkNum = 9
	consoleResultShrinkDen = 10
	// consoleResultCutNote ends a cut answer: a terminal frame's text is the
	// task's result, which TASKS keeps whole.
	consoleResultCutNote = "\n\n(cut here: the full answer is the task's result on the bus)"
	// consoleNotifyCutNote ends a cut notify frame. A card's report is not
	// on TASKS, so it points nowhere else.
	consoleNotifyCutNote = "\n\n(cut here: the report was longer than a console frame carries)"
	// consoleQueueFullNotice is posted once per fill when consoleQueueCap
	// refuses a turn; %d is the cap.
	consoleQueueFullNotice = "⚠️ %d messages are already waiting in this conversation, so new ones are dropped until it catches up"
)

// ConsoleInFrame is what a console client (the browser, the MCP server)
// publishes, on chat.console.<token>.in for a typed message, or (the
// browser only) on chat.console.<token>.confirm for a click on a confirm
// button: the same ask, sent with IntentConfirm, so its task may make the
// change it confirms. The subject, never the frame, carries the confirm.
// Kind is empty or "text" on either; it is the seam for gateway-side
// commands later, and a frame of any other kind (including "confirm") is
// dropped (logged, no notice) rather than forwarded as an ask.
type ConsoleInFrame struct {
	MessageID string `json:"messageId"`
	Text      string `json:"text"`
	Kind      string `json:"kind,omitempty"`
	// Addressee, when set, names the AgentProfile the turn is for, and
	// Parameters are its task parameters (InboundMessage.Profile). Absent,
	// the turn goes to the conversation's route, as every page turn does.
	Addressee  string            `json:"addressee,omitempty"`
	Parameters map[string]string `json:"parameters,omitempty"`
	// ReplyTo, when set, names the task a notify frame reported on
	// (ConsoleOutFrame.ReplyTo): this turn answers that report, and the
	// gateway puts the task on the submission so the agent's turn starts
	// with the report in front of it. A reply while the turn is still
	// running is steered into it and carries no replyTo; the report is
	// attached on an opening turn only.
	ReplyTo string `json:"replyTo,omitempty"`
	// Token is the ingress gateway's login token the web console read for
	// the person typing (#9208). With A2A_CONSOLE_IDENTITY_TOKEN set the
	// gateway verifies it and attributes the turn to that person; a token
	// it refuses drops the frame with a notice. Without the setting it is
	// ignored. Never logged.
	Token string `json:"token,omitempty"`
	// ReplySubject, when set, names where this turn's output also goes
	// (#9346): once the gateway admits the turn (on an owned conversation,
	// only the owner's; an unowned one is the shared read-tier principal's,
	// whose output any console reader already sees, so a no-token turn gets
	// its answer this way), every frame it publishes on the conversation's
	// .out is published there too, until the next admitted turn names another or
	// none (a stop or a status ask included), or consoleReplyTTL passes; a
	// session-cap retry leaves it unless the retry claims the conversation.
	// A frame the gateway refuses gets its notice on .out and its own reply
	// subject alone (PostRefusal), never on the current one.
	// Only a2a.console.reply.<32 hex> is taken
	// (lib.ValidConsoleTurnReplySubject); anything else is ignored, logged,
	// and the output goes to .out alone. The mapping is the leader's, in
	// memory: a restart or a lease handover drops it, and output then goes
	// to .out alone. The web console, which can't read .out, names a random
	// one on every frame, and reads what it missed through the read route.
	ReplySubject string `json:"replySubject,omitempty"`
	// Cancel, on a frame of kind "cancel", names the messageId of a turn
	// this client gave up waiting on (#10021): the gateway cancels the chain
	// that turn started, if it is still the running one, or takes the turn
	// out of the session cap's line if it is parked there, and does nothing
	// else (no card stop, no other task). A cancel frame carries no text.
	// Only on .in; a .confirm frame of kind "cancel" is dropped.
	Cancel string `json:"cancel,omitempty"`
	// Deadline, on a turn frame, is the time this client stops waiting for
	// the turn's answer, in Unix milliseconds (#10021). The gateway records
	// it on the chain the turn starts and cancels that chain itself once it
	// passes, in case the client's cancel frame is lost. One in the past, or
	// further ahead than consoleDeadlineMax, is ignored.
	Deadline int64 `json:"deadline,omitempty"`
}

// consoleFrameKindCancel is ConsoleInFrame.Kind for a cancel of a turn the
// client gave up on (ConsoleInFrame.Cancel).
const consoleFrameKindCancel = "cancel"

// consoleDeadlineMax bounds how far ahead a turn frame's Deadline may be:
// the reply subject's lifetime, past which the client hears nothing anyway.
const consoleDeadlineMax = consoleReplyTTL

// consoleReplyTTL bounds how long a turn's reply subject keeps receiving the
// conversation's output. A turn configured to run longer, or a card's report
// that arrives later, lands on .out alone past it; the read route still has
// it.
const consoleReplyTTL = 2 * time.Hour

// consoleReply is the reply subject a conversation's latest turn named.
type consoleReply struct {
	subject string
	until   time.Time
}

// consolePersonPrefix marks a console AuthorID that names a verified person,
// apart from the shared consoleAuthor.
const consolePersonPrefix = "console-person:"

// consolePersonID is a verified console person's id: the token's issuer and
// subject, which is unique only within its issuer, so the same subject from
// another issuer is another person (#9346). An issuer holds no whitespace
// (the CRD's https pattern), so one space separates the two.
func consolePersonID(issuer, subject string) string {
	return issuer + " " + subject
}

// consoleSubjectUsable reports whether a verified token's subject can name a
// person: non-empty, with no whitespace or control characters, so no two
// subjects read as one person and a membership entry, which can't hold
// them, names it exactly.
func consoleSubjectUsable(subject string) bool {
	if subject == "" {
		return false
	}
	for _, r := range subject {
		if unicode.IsSpace(r) || unicode.IsControl(r) {
			return false
		}
	}
	return true
}

// consoleIdentityTimeout bounds one token check, a key fetch included.
const consoleIdentityTimeout = 15 * time.Second

// ConsoleOutFrame is what the gateway publishes back. Edit true means
// MessageID names a frame already shown and Text replaces it.
//
// A terminal frame (Kind "result") also names its task (Addressee, TaskID)
// and the state it ended in. The console client (the MCP server) reads it
// here, and from TASKS for a frame it missed. A profile task's status line
// names its task too (Addressee, TaskID), since a console client cannot see
// the profile's submission. A top-level task's line also names the inbound
// frame whose turn started it (InReplyTo); a delegated child's line doesn't,
// so a line with TaskID and no InReplyTo is a child's (#9238), and is never
// the turn's own task. A child's line names the task that delegated it
// instead (ParentTaskID, #9395). A step frame (Kind "step") carries Step
// and StepsNotShown, its task (TaskID) and its turn (InReplyTo), and no
// text.
//
// Two kinds end a turn that gets no terminal frame, each naming the frame
// it answers (InReplyTo, #9982), on that frame's own reply subject: a
// refusal's notice (Kind "refused", with its text), and the end of a turn
// the gateway handled without starting a task (Kind "notice", no text), which
// also goes to .out. A refusal's copy on .out is a plain notice (no kind, no
// InReplyTo), the shape a client that predates these kinds reads as the
// turn's answer. Every other field is absent on a notice.
type ConsoleOutFrame struct {
	MessageID string        `json:"messageId"`
	Text      string        `json:"text"`
	Edit      bool          `json:"edit,omitempty"`
	Kind      string        `json:"kind,omitempty"`
	State     lib.TaskState `json:"state,omitempty"`
	Addressee string        `json:"addressee,omitempty"`
	TaskID    string        `json:"taskId,omitempty"`
	// ReplyTo, on a notify frame, is the task whose turn filed the work the
	// post reports on, when its sender knew it: a card's report and its
	// progress notes and plan lines alike, which is how a client gathers a
	// turn's posts.
	ReplyTo string `json:"replyTo,omitempty"`
	// Report, on a notify frame, marks the post as a card's report (the
	// notifier's mark, lib.NotifyRequest.Report): the one post under which
	// the gateway keeps a report for a reply, so the console page offers a
	// reply under that frame alone and never under a progress note. (The MCP
	// server does not read it: it labels every gathered notify frame a report,
	// and a result frame the chain's result.)
	Report bool `json:"report,omitempty"`
	// CardsPending, on a completed terminal frame, says the task handed
	// work to kanban cards, whose reports follow as notify frames naming it
	// (ReplyTo). Absent, no handoff was seen, so a client need not wait.
	CardsPending bool `json:"cardsPending,omitempty"`
	// InReplyTo is the messageId of the inbound frame a frame answers: on a
	// top-level profile task's status line and on a chain's terminal result
	// frame, the frame whose turn started the task (#9346,
	// ConsoleTerminal.InReplyTo); on a turn end (Kind "notice"), the frame
	// whose turn it ends; on a refusal's copy on the refused frame's own
	// reply subject (Kind "refused"), the frame refused (#9982). So a client
	// takes only its own turn's line and answer. Absent on every other
	// frame, a delegated child's line and a refusal's copy on .out included.
	InReplyTo string `json:"inReplyTo,omitempty"`
	// ParentTaskID, on a delegated profile child's status line, is the task
	// that delegated it, so a client can tie the child to the turn whose tree
	// it is in (#9395). Absent on every other frame, a top-level line
	// included; an older client ignores it.
	ParentTaskID string `json:"parentTaskId,omitempty"`
	// Step, on a step frame (Kind "step", #9350), is one tool step of the
	// task the turn named in InReplyTo started: the tool and its scrubbed
	// title, as the run read shows them (consoleStepOf). Nil on a
	// count-only marker past the cap. Text stays empty on a step frame, so
	// a reader that ignores kinds renders nothing, and a step frame never
	// ends a turn.
	Step *lib.ConsoleStep `json:"step,omitempty"`
	// StepsNotShown, on a step frame, counts the steps not shown since the
	// previous step frame, never a running total: a reader adds them up.
	// Past the cap a marker carries it alone, with no Step.
	StepsNotShown int `json:"stepsNotShown,omitempty"`
}

// ConsoleTerminal is one task's end as a console conversation is told it.
type ConsoleTerminal struct {
	TaskID       string
	Addressee    string
	State        lib.TaskState
	Text         string
	CardsPending bool
	// InReplyTo is the messageId of the inbound frame whose turn started the
	// chain (#9346): its root's AskMessageID, which the gateway took from
	// the frame it received. One chain, one terminal frame, so a client
	// takes the one result frame that answers its own frame, whatever the
	// chain's shape (a delegation, a wake, cards). Empty when the root's
	// entry has none (a click that continued no ask, an evicted root).
	InReplyTo string
}

// consoleResultStash carries a completed task's deliverable from the
// observer call that hands it over (TaskDelivered's) to the terminal that
// ends it, so the console's one frame per end carries both.
type consoleResultStash struct {
	mu sync.Mutex
	m  map[string]string
}

func (c *consoleResultStash) put(taskID, result string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.m == nil {
		c.m = make(map[string]string)
	}
	// At the cap one other entry goes, not the whole map: clearing it
	// would drop a deliverable another worker put a moment ago and is
	// about to take.
	if _, have := c.m[taskID]; !have && len(c.m) >= consoleResultStashCap {
		for k := range c.m {
			delete(c.m, k)
			break
		}
	}
	c.m[taskID] = result
}

func (c *consoleResultStash) take(taskID string) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	result, ok := c.m[taskID]
	delete(c.m, taskID)
	return result, ok
}

// errNoTerminalFrames is a conversation whose backend takes no terminal
// frames. Nothing is posted in the frame's place: the relay's notices for a
// failed, canceled or rejected task go out whatever PostTerminal answers,
// and a completed answer reaches such a backend through its own path, if
// any.
var errNoTerminalFrames = errors.New("the conversation's backend takes no terminal frames")

// TerminalPoster is the optional adapter operation a console conversation's
// terminals go through, so they reach .out as terminal frames rather than as
// notices. The mux and the side door forward it to the backend that owns the
// conversation.
type TerminalPoster interface {
	PostTerminal(conversation string, t ConsoleTerminal) error
}

// consoleConversationToken splits "console:<token>" and validates the token.
func consoleConversationToken(conversation string) (string, bool) {
	token, ok := strings.CutPrefix(conversation, consoleKeyPrefix)
	// One dot-free DNS-1123 label, so the `*` in the subscription covers
	// exactly one conversation. lib owns that rule rather than this file
	// re-stating it: the regex here used to accept a trailing hyphen, which
	// is not a label, so the comment claiming DNS-1123 was false.
	if !ok || !lib.ValidSubjectToken(token) {
		return "", false
	}
	return token, true
}

func consoleOutSubject(token string) string { return "chat.console." + token + ".out" }

// isConsoleConversation reports whether a conversation is the console's, and
// it is the key's prefix and nothing else. Which backend a MESSAGE came
// through is the message's own (InboundMessage.Backend, Gateway.backendFor);
// this is the outbound question, asked where there is no message to ask -
// the relay holds a session record, and the record's key is
// backend-qualified for exactly this, the same test MultiAdapter.pick and
// the side door's forDoor make on the way out.
func isConsoleConversation(conversation string) bool {
	return strings.HasPrefix(conversation, consoleKeyPrefix)
}

// ConsoleAdapter is the five-operation Adapter over core NATS. It owns its
// own connection: lib.Client is a JetStream envelope client and this is
// plain pub/sub, and the two reconnect independently.
type ConsoleAdapter struct {
	nc  *nats.Conn
	log *slog.Logger

	subscribedFlag atomic.Bool
	// closingFlag distinguishes our own Close from a real drop: nats.go runs
	// DisconnectErrHandler for a user-initiated Close too, with a nil err, so
	// without this every orderly shutdown logs a reconnect that never comes.
	// Same guard as the bus client's (lib/client.go).
	closingFlag atomic.Bool
	// closedCh is closed when nats.go abandons the connection for good, so
	// Run can return instead of blocking on a door that will never open
	// again. lib.Client rebuilds on the same event; this adapter cannot,
	// because the mux owns the restart (mux.go Run).
	closedCh   chan struct{}
	closedOnce sync.Once
	mu         sync.Mutex
	nextID     uint64
	// bootID is minted per adapter so notice ids (c-<boot>-<n>) do not
	// repeat across gateway restarts, where a page still holding c-1 from
	// the last boot would otherwise take a new c-1's edits as its own.
	bootID string
	// identity checks the login token a frame carries; nil checks none.
	identity *identitytoken.Verifier
	// replies holds each conversation's latest turn's reply subject, by
	// conversation token (ConsoleInFrame.ReplySubject). Guarded by mu.
	replies map[string]consoleReply
	// now is the clock, for tests.
	now func() time.Time
}

// SetIdentityVerifier makes the adapter check each frame's login token
// (#9208). Called before Run.
func (a *ConsoleAdapter) SetIdentityVerifier(v *identitytoken.Verifier) {
	a.identity = v
}

// consolePublishViolationRe pulls the subject out of nats-server's
// "Permissions Violation for Publish to \"<subject>\"" line.
var consolePublishViolationRe = regexp.MustCompile(`for Publish to "(\S+)"`)

// consoleSubscribeViolationRe pulls the subject out of nats-server's
// "Permissions Violation for Subscription to \"<subject>\"" line, which is
// how a refusal names which of the adapter's two subscriptions it hit.
var consoleSubscribeViolationRe = regexp.MustCompile(`for Subscription to "(\S+)"`)

// NewConsoleAdapter dials the bus with the gateway's own options. The async
// error handler is the whole point of owning the connection: a subscribe
// refused by the server (a NATS render that predates the console identity)
// arrives there and nowhere else, and silence would be the failure mode. The
// adapter's own handlers are appended after natsOpts, so a caller's options
// cannot replace them.
func NewConsoleAdapter(url string, natsOpts []nats.Option, log *slog.Logger) (*ConsoleAdapter, error) {
	if log == nil {
		log = slog.Default()
	}
	boot := make([]byte, consoleBootIDBytes)
	if _, err := rand.Read(boot); err != nil {
		return nil, fmt.Errorf("console adapter: boot id: %w", err)
	}
	a := &ConsoleAdapter{log: log, bootID: hex.EncodeToString(boot), closedCh: make(chan struct{})}
	opts := append([]nats.Option{nats.Name(consoleConnName), nats.MaxReconnects(-1)}, natsOpts...)
	opts = append(opts,
		nats.ErrorHandler(func(_ *nats.Conn, sub *nats.Subscription, err error) {
			if !errors.Is(err, nats.ErrPermissionViolation) && !strings.Contains(err.Error(), "Permissions Violation") {
				log.Warn("console connection error", "console", consoleConnName, "err", err)
				return
			}
			// nats.go's transient-error path hands a nil sub for every
			// permissions violation, so the subject comes from the error
			// text, or failing that from the .in subscription.
			if m := consolePublishViolationRe.FindStringSubmatch(err.Error()); m != nil {
				log.Error("console publish refused: the NATS config predates the console identity, or the NATS pod has not rolled onto the new config yet; notices and terminal frames are lost until the config carries chat.console.*.out for the gateway",
					"subject", m[1], "err", err)
				return
			}
			subject := consoleInSubjectWildcard
			if m := consoleSubscribeViolationRe.FindStringSubmatch(err.Error()); m != nil {
				subject = m[1]
			}
			if sub != nil {
				subject = sub.Subject
			}
			log.Error("console subscription refused: the NATS config predates the console identity, or the NATS pod has not rolled onto the new config yet; the subscription is resent on reconnect and recovers once the config carries chat.console.*.in and chat.console.*.confirm for the gateway",
				"subject", subject, "err", err)
		}),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			if a.closingFlag.Load() {
				return
			}
			log.Warn("console connection lost; reconnecting", "console", consoleConnName, "err", err)
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			log.Info("console connection restored", "console", consoleConnName, "url", nc.ConnectedUrl())
		}),
		nats.ClosedHandler(func(nc *nats.Conn) {
			// Wake Run either way, and let only the log line distinguish
			// our own Close. The console is the mux's essential backend:
			// its Run returning is what ends the process (mux.go), so a
			// Run still parked in its select leaves the process up with a
			// shut console door, which is the state this handler exists
			// to prevent. That applies to a deliberate early
			// Close too: Close's own doc offers it for an adapter that
			// needs closing early, and an early close that never ends Run
			// is the same half-deaf gateway by another route.
			defer a.signalClosed()
			if a.closingFlag.Load() {
				return
			}
			// Terminal, and not the same event as a disconnect: nats.go
			// abandons a connection for good even under MaxReconnects(-1)
			// when the server refuses the credential twice running on a
			// reconnect, which is the shape a gateway-password rotation
			// takes while this pod still holds the old password. Nothing
			// reconnects after this. The earlier "reconnecting" line is
			// false from here on, and only Run returning can say so - a
			// process left Running with a shut console door drops every
			// frame in silence.
			log.Error("console connection closed for good; the gateway cannot serve the console door until it restarts",
				"console", consoleConnName, "err", nc.LastError())
		}),
	)
	nc, err := nats.Connect(url, append(opts, lib.TLSOptions()...)...)
	if err != nil {
		return nil, fmt.Errorf("console adapter: connect: %w", err)
	}
	a.nc = nc
	return a, nil
}

// Close closes the connection. Run closes it itself only when the connection
// fails; a cancelled ctx stops ingress and leaves the connection open, because
// the relay may still be rendering onto it, and Gateway.Run calls Close once
// the relay's stop drain is done. A caller running the adapter on its own
// closes it after Run returns. IsClosed makes this idempotent.
func (a *ConsoleAdapter) Close() {
	if a.nc != nil && !a.nc.IsClosed() {
		a.closingFlag.Store(true)
		a.nc.Close()
	}
}

// signalClosed wakes Run once. nats.go can run ClosedHandler after Run has
// already returned, so the close is guarded rather than repeated.
func (a *ConsoleAdapter) signalClosed() {
	a.closedOnce.Do(func() { close(a.closedCh) })
}

// subscribed reports whether Run has bound its subscriptions (tests).
func (a *ConsoleAdapter) subscribed() bool { return a.subscribedFlag.Load() }

// closed reports whether the connection has been closed (tests).
func (a *ConsoleAdapter) closed() bool { return a.nc != nil && a.nc.IsClosed() }

// Run delivers frames as InboundMessages until ctx is done, or until the
// connection is closed for good, which it reports as an error. On either
// exit it unsubscribes. When ctx ends it leaves the connection open, because
// the relay may still be rendering onto it, and the caller closes it (Close;
// Gateway.Run does once its relay drain is done).
//
// The subscriptions are plain core NATS with no queue group, so every gateway
// process holding the console identity answers every frame rather than one
// of them taking it. The deployment is single-replica with a Recreate
// strategy (platformagent_a2a_manifests.go, a2aGatewayRecreateStrategyPatch),
// which is what keeps that from double-handling today - so for the console
// that replica count is an invariant, not a capacity setting. A second
// replica, or a developer's gateway on a port-forward, becomes a second
// subscriber on the same door.
func (a *ConsoleAdapter) Run(ctx context.Context, handler func(InboundMessage)) error {
	deliver := func(m *nats.Msg) {
		msg, notice, ok := a.inbound(m)
		if notice != "" {
			// Best effort; the frame was already refused. Its notice goes to
			// .out and to the refused frame's own reply subject, not the
			// conversation's current one, which is another turn's.
			_, _ = a.PostRefusal(msg.Conversation, notice, msg.ConsoleReplySubject, msg.MessageID)
		}
		if ok {
			handler(msg)
		}
	}
	var subs []*nats.Subscription
	unsubscribe := func() {
		for _, sub := range subs {
			_ = sub.Unsubscribe()
		}
	}
	for _, subject := range []string{consoleInSubjectWildcard, consoleConfirmSubjectWildcard} {
		sub, err := a.nc.Subscribe(subject, deliver)
		if err != nil {
			unsubscribe()
			return fmt.Errorf("console adapter: subscribe %s: %w", subject, err)
		}
		subs = append(subs, sub)
	}
	if err := a.nc.Flush(); err != nil {
		return fmt.Errorf("console adapter: flush: %w", err)
	}
	a.subscribedFlag.Store(true)
	var runErr error
	select {
	case <-ctx.Done():
	case <-a.closedCh:
		// Returning is the whole point: MultiAdapter.Run ends the process
		// when its essential backend, the console, returns, which is how a
		// dead console becomes a restart rather than a half-deaf gateway.
		switch last := a.nc.LastError(); {
		case a.closingFlag.Load():
			runErr = errors.New("console adapter: closed while running")
		case last != nil:
			runErr = fmt.Errorf("console adapter: connection closed for good: %w", last)
		default:
			runErr = errors.New("console adapter: connection closed for good")
		}
	}
	unsubscribe()
	// On a stop the connection stays open: ingress has ended, but the
	// relay may still be rendering a batch onto it, and the gateway closes
	// it once that drain is done (Gateway.Run).
	if runErr != nil {
		a.Close()
	}
	return runErr
}

// inbound parses one frame. It returns the message, an optional notice to
// post back on the conversation, and whether the message should be handled.
// Every drop is logged: a silent drop of a real user is the failure the
// gateway's own drop notice exists to avoid.
func (a *ConsoleAdapter) inbound(m *nats.Msg) (InboundMessage, string, bool) {
	// Subject is chat.console.<token>.in or chat.console.<token>.confirm;
	// the token is the third field and the door the fourth. The prefix is
	// checked here too, not left to the subscription: the door decides the
	// intent, so it is read only off a subject that is a console door.
	parts := strings.Split(m.Subject, ".")
	if len(parts) != consoleSubjectTokens || parts[0] != consoleSubjectRoot || parts[1] != consoleSubjectFamily ||
		(parts[3] != consoleInSuffix && parts[3] != consoleConfirmSuffix) {
		a.log.Warn("console frame dropped", "reason", "subject shape", "subject", m.Subject)
		return InboundMessage{}, "", false
	}
	conversation := consoleKeyPrefix + parts[2]
	if _, ok := consoleConversationToken(conversation); !ok {
		a.log.Warn("console frame dropped", "reason", "conversation token", "subject", m.Subject)
		return InboundMessage{}, "", false
	}
	var f ConsoleInFrame
	if err := json.Unmarshal(m.Data, &f); err != nil {
		a.log.Warn("console frame dropped", "reason", "not a frame", "conversation", conversation, "err", err)
		return InboundMessage{}, "", false
	}
	// Before any log line that carries the id: every drop below logs it,
	// so checking it later would be logging the thing being refused.
	if len(f.MessageID) > consoleMessageIDCap {
		a.log.Warn("console frame dropped", "reason", "oversize messageId", "conversation", conversation, "bytes", len(f.MessageID))
		return InboundMessage{}, "", false
	}
	// kind is sender-chosen too, so it is logged bounded, by the same cap.
	cancelFrame := f.Kind == consoleFrameKindCancel && parts[3] == consoleInSuffix
	if f.Kind != "" && f.Kind != "text" && !cancelFrame {
		a.log.Warn("console frame dropped", "reason", "unknown kind", "kind", truncateRunes(f.Kind, consoleMessageIDCap), "conversation", conversation, "messageId", f.MessageID)
		return InboundMessage{}, "", false
	}
	if cancelFrame && (f.Cancel == "" || len(f.Cancel) > consoleMessageIDCap) {
		a.log.Warn("console frame dropped", "reason", "cancel names no turn", "conversation", conversation, "messageId", f.MessageID)
		return InboundMessage{}, "", false
	}
	text := strings.TrimSpace(f.Text)
	if cancelFrame {
		// The cancel is the frame's whole meaning; any text it carries is
		// not an ask and is not read.
		text = "stop"
	}
	if text == "" {
		a.log.Warn("console frame dropped", "reason", "empty text", "conversation", conversation, "messageId", f.MessageID)
		return InboundMessage{}, "", false
	}
	// Backend is stamped here so the frame is attributed to the console with
	// or without a mux. Behind the mux an unstamped frame would get the
	// console key from the mux; a console without a mux (no real backend)
	// has no one else to stamp it, and Gateway.backendFor would fall back to
	// the gateway's configured backend (the door default).
	// The addressee is sender-chosen and becomes a subject token, so it is
	// held to a profile name's shape here; the parameters are checked where
	// the turn is routed (resolveProfile), which says why in the room.
	if f.Addressee != "" && !lib.ValidSubjectToken(f.Addressee) {
		a.log.Warn("console frame dropped", "reason", "addressee", "addressee", truncateRunes(f.Addressee, consoleMessageIDCap), "conversation", conversation, "messageId", f.MessageID)
		return InboundMessage{}, "", false
	}
	msg := InboundMessage{
		Conversation: conversation, Kind: "dm", Backend: consoleBackend,
		AuthorID: consoleAuthor, MessageID: f.MessageID,
		Profile: f.Addressee, Parameters: f.Parameters, ReplyTo: f.ReplyTo,
	}
	// The turn's reply subject, checked here and taken only once the
	// gateway admits the turn (Gateway.routeTurn, after the conversation's
	// owner check), so a turn refused there can't redirect the owner's
	// output.
	if f.ReplySubject != "" {
		if lib.ValidConsoleTurnReplySubject(f.ReplySubject) {
			msg.ConsoleReplySubject = f.ReplySubject
		} else {
			a.log.Warn("console reply subject ignored: not a2a.console.reply.<32 hex>", "conversation", conversation, "messageId", f.MessageID, "replySubject", truncateRunes(f.ReplySubject, consoleMessageIDCap))
		}
	}
	// A login token, checked when the gateway checks them: a verified one
	// makes the turn that person's (and lets it own the conversation,
	// Gateway.consoleOwnerCheck); a refused one drops the frame, said so,
	// rather than sending it as the shared console principal.
	if f.Token != "" && a.identity != nil {
		ctx, cancel := context.WithTimeout(context.Background(), consoleIdentityTimeout)
		subject, err := a.identity.Verify(ctx, f.Token)
		cancel()
		if err != nil || !consoleSubjectUsable(subject) {
			a.log.Warn("console frame dropped", "reason", "login token", "conversation", conversation, "messageId", f.MessageID, "err", err)
			// msg, not an empty message: Run posts the notice to
			// msg.Conversation, as the oversize refusal below does.
			return msg, "⚠️ your login could not be checked, so this message was not sent; reload the page to sign in again", false
		}
		msg.ConsolePerson = consolePersonID(a.identity.Issuer(), subject)
		msg.AuthorID = consolePersonPrefix + msg.ConsolePerson
	}
	if parts[3] == consoleConfirmSuffix {
		msg.Intent = IntentConfirm
	}
	if cancelFrame {
		msg.Intent, msg.ConsoleCancelTurn = IntentCancel, f.Cancel
	} else if f.Deadline > 0 {
		deadline := time.UnixMilli(f.Deadline).UTC()
		if now := a.clock(); deadline.After(now) && deadline.Sub(now) <= consoleDeadlineMax {
			msg.ConsoleDeadline = deadline
		} else {
			a.log.Warn("console turn deadline ignored: past, or beyond the bound", "conversation", conversation, "messageId", f.MessageID)
		}
	}
	if len(text) > consoleTextCap {
		a.log.Warn("console frame dropped", "reason", "oversize", "conversation", conversation, "messageId", f.MessageID, "bytes", len(text))
		return msg, fmt.Sprintf("⚠️ that message is %d bytes and the console takes at most %d KiB per turn; it was not sent", len(text), consoleTextCap/bytesPerKiB), false
	}
	msg.Text = text
	return msg, "", true
}

// AcceptReply records subject as conversation's reply subject
// (ConsoleReplySink), for a turn the gateway admitted; an empty subject, or
// one that isn't a console turn's (lib.ValidConsoleTurnReplySubject, checked
// again here since the caller passes it on), clears the conversation's.
func (a *ConsoleAdapter) AcceptReply(conversation, subject string) {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if !lib.ValidConsoleTurnReplySubject(subject) {
		delete(a.replies, token)
		return
	}
	if a.replies == nil {
		a.replies = map[string]consoleReply{}
	}
	now := a.clock()
	// Drop expired entries as new ones arrive, so the map stays bounded by
	// the conversations active within consoleReplyTTL.
	for k, r := range a.replies {
		if !now.Before(r.until) {
			delete(a.replies, k)
		}
	}
	a.replies[token] = consoleReply{subject: subject, until: now.Add(consoleReplyTTL)}
}

func (a *ConsoleAdapter) clock() time.Time {
	if a.now != nil {
		return a.now()
	}
	return time.Now()
}

// replyFor is the reply subject conversation token's output also goes to,
// "" when none is current.
func (a *ConsoleAdapter) replyFor(token string) string {
	a.mu.Lock()
	defer a.mu.Unlock()
	r, ok := a.replies[token]
	if !ok || !a.clock().Before(r.until) {
		return ""
	}
	return r.subject
}

// publishOut publishes a frame's bytes on the conversation's .out, and on
// its current turn's reply subject too. The .out publish is the answer of
// record; a reply-subject publish that fails is logged, not returned.
func (a *ConsoleAdapter) publishOut(token string, data []byte) error {
	if err := a.nc.Publish(consoleOutSubject(token), data); err != nil {
		return err
	}
	if reply := a.replyFor(token); reply != "" {
		if err := a.nc.Publish(reply, data); err != nil {
			a.log.Warn("console reply subject publish failed", "err", err)
		}
	}
	return nil
}

func (a *ConsoleAdapter) publish(conversation, messageID, text string, edit bool) error {
	return a.publishFrame(conversation, ConsoleOutFrame{MessageID: messageID, Text: text, Edit: edit})
}

func (a *ConsoleAdapter) publishFrame(conversation string, f ConsoleOutFrame) error {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	data, err := json.Marshal(f)
	if err != nil {
		return err
	}
	return a.publishOut(token, data)
}

// PostTerminal publishes one task's terminal frame (TerminalPoster), bounded
// as publishBounded says.
func (a *ConsoleAdapter) PostTerminal(conversation string, t ConsoleTerminal) error {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	return a.publishBounded(token, consoleResultCutNote, ConsoleOutFrame{
		MessageID:    consoleResultIDPrefix + t.TaskID + "-" + string(t.State),
		Text:         t.Text,
		Kind:         consoleFrameKindResult,
		State:        t.State,
		Addressee:    t.Addressee,
		TaskID:       t.TaskID,
		CardsPending: t.CardsPending,
		InReplyTo:    t.InReplyTo,
	})
}

// PostNotifyFrame publishes a chat.notify post aimed at the conversation as
// a notify frame and returns its id. An empty messageID mints a new one;
// edit republishes messageID with new text, for a keyed post (Update).
func (a *ConsoleAdapter) PostNotifyFrame(conversation, messageID, text, replyTo string, report, edit bool) (string, error) {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return "", fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	if messageID == "" {
		a.mu.Lock()
		a.nextID++
		messageID = fmt.Sprintf("%s%s-%d", consoleNotifyIDPrefix, a.bootID, a.nextID)
		a.mu.Unlock()
	}
	err := a.publishBounded(token, consoleNotifyCutNote, ConsoleOutFrame{
		MessageID: messageID, Text: text, Edit: edit, Kind: consoleFrameKindNotify, ReplyTo: replyTo, Report: report,
	})
	if err != nil {
		return "", err
	}
	return messageID, nil
}

// publishBounded publishes a frame whose text may be answer-sized: cut to
// consoleResultTextCap, and cut again while the encoded frame is still past
// the server's max_payload, since JSON escaping can grow a string up to six
// times and the byte cap alone does not bound the frame.
func (a *ConsoleAdapter) publishBounded(token, note string, f ConsoleOutFrame) error {
	f.Text = cutConsoleText(f.Text, consoleResultTextCap, note)
	limit := a.nc.MaxPayload()
	for {
		data, err := json.Marshal(f)
		if err != nil {
			return err
		}
		if int64(len(data)) <= limit {
			return a.publishOut(token, data)
		}
		// Shrink the text by the share of the frame that is over, and a
		// tenth more, so the loop ends in a step or two.
		keep := int(int64(len(f.Text)) * limit / int64(len(data)) * consoleResultShrinkNum / consoleResultShrinkDen)
		if keep <= len(note) {
			return fmt.Errorf("console adapter: frame %s does not fit under max_payload %d", f.MessageID, limit)
		}
		f.Text = cutConsoleText(f.Text, keep, note)
	}
}

// cutConsoleText cuts text to at most max bytes, ending with note
// and dropping a rune the cut would split. Text within max is returned as is.
func cutConsoleText(text string, max int, note string) string {
	if len(text) <= max {
		return text
	}
	return strings.ToValidUTF8(text[:max-len(note)], "") + note
}

// mintID is a new notice frame's id.
func (a *ConsoleAdapter) mintID() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.nextID++
	return fmt.Sprintf("c-%s-%d", a.bootID, a.nextID)
}

// PostRefusal publishes a refusal notice for a frame the gateway didn't
// admit (ConsoleRefusalPoster): on .out, and on the refused frame's own reply
// subject when it named a valid one, but never on the conversation's current
// reply subject, which belongs to another turn (its owner's, on an owned
// conversation). So the sender sees why, and the owner's stream doesn't
// carry someone else's refusals.
func (a *ConsoleAdapter) PostRefusal(conversation, text, replySubject, inReplyTo string) (string, error) {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return "", fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	id := a.mintID()
	// .out's copy is a plain notice, as before #9982: no kind, and no frame
	// named. A console client that predates the refused kind (the MCP
	// server, which deploys apart from the gateway) reads only a frame
	// with no kind as a notice, and would lose the refusal and wait out
	// its turn. And anyone with the conversation's token can send a frame
	// with any id, the owner's included, and have it refused, so a frame
	// there naming an id would let them end the owner's turn for a client
	// reading .out. The frame's own reply subject, which only its sender
	// reads and which a client that predates #9982 doesn't read at all,
	// gets the kind and the id.
	data, err := json.Marshal(ConsoleOutFrame{MessageID: id, Text: text})
	if err != nil {
		return "", err
	}
	if err := a.nc.Publish(consoleOutSubject(token), data); err != nil {
		return "", err
	}
	if lib.ValidConsoleTurnReplySubject(replySubject) {
		named, err := json.Marshal(ConsoleOutFrame{MessageID: id, Text: text, Kind: consoleFrameKindRefused, InReplyTo: inReplyTo})
		if err != nil {
			return "", err
		}
		if err := a.nc.Publish(replySubject, named); err != nil {
			a.log.Warn("console refusal notice to the frame's reply subject failed", "err", err)
		}
	}
	return id, nil
}

// PostTurnEnd publishes the end of inReplyTo's turn (ConsoleTurnEnder): a
// notice frame with no text, after whatever the turn posted, on that
// frame's own reply subject, never the conversation's current one, as a
// refusal's notice is, and on .out when onOut is set.
func (a *ConsoleAdapter) PostTurnEnd(conversation, inReplyTo, replySubject string, onOut bool) error {
	token, ok := consoleConversationToken(conversation)
	if !ok {
		return fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	data, err := json.Marshal(ConsoleOutFrame{MessageID: a.mintID(), Kind: consoleFrameKindNotice, InReplyTo: inReplyTo})
	if err != nil {
		return err
	}
	if onOut {
		if err := a.nc.Publish(consoleOutSubject(token), data); err != nil {
			return err
		}
	}
	if lib.ValidConsoleTurnReplySubject(replySubject) {
		if err := a.nc.Publish(replySubject, data); err != nil {
			a.log.Warn("console turn end to the frame's reply subject failed", "err", err)
		}
	}
	return nil
}

// Post publishes a new notice frame and returns its id.
func (a *ConsoleAdapter) Post(conversation, text string) (string, error) {
	id := a.mintID()
	if err := a.publish(conversation, id, text, false); err != nil {
		return "", err
	}
	return id, nil
}

// Edit republishes an existing notice id with new text.
func (a *ConsoleAdapter) Edit(conversation, messageID, text string) error {
	return a.publish(conversation, messageID, text, true)
}

// PostMessage and EditMessage publish text only: a chat message falls back
// to its text (ErrTextOnly). A profile task's status line also names its
// task and profile (addressee, taskId), and the inbound frame it answers
// (inReplyTo) or, for a delegated child, the task that delegated it
// (parentTaskId): the one notice that does. A console client sees no
// profile submission to learn the task from.
func (a *ConsoleAdapter) PostMessage(conversation string, m OutMessage) (string, error) {
	if m.Chat != nil || m.Stop == "" || m.Profile == "" {
		return postTextOnly(a.Post, conversation, m)
	}
	id := a.mintID()
	if err := a.publishFrame(conversation, ConsoleOutFrame{MessageID: id, Text: m.Text, Addressee: m.Profile, TaskID: m.Stop, InReplyTo: m.InReplyTo, ParentTaskID: m.ParentTaskID}); err != nil {
		return "", err
	}
	return id, nil
}

func (a *ConsoleAdapter) EditMessage(conversation, messageID string, m OutMessage) error {
	return editTextOnly(a.Edit, conversation, messageID, m)
}

// Roster is the one author: a console conversation is a DM by construction.
func (a *ConsoleAdapter) Roster(conversation string) ([]string, bool, error) {
	if _, ok := consoleConversationToken(conversation); !ok {
		return nil, false, fmt.Errorf("console adapter: malformed conversation id %q", conversation)
	}
	return []string{consoleAuthor}, true, nil
}

// OpenDirect has nothing to open: the conversation already is the direct
// channel. Refusing is the honest answer; the gateway does not call this yet.
func (a *ConsoleAdapter) OpenDirect(string) (string, error) {
	return "", errors.New("console adapter: no direct channel beyond the conversation")
}

// React and RemoveReaction: the console has no reactions (Adapter).
func (a *ConsoleAdapter) React(string, string, string) error          { return nil }
func (a *ConsoleAdapter) RemoveReaction(string, string, string) error { return nil }
