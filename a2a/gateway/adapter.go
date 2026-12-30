// Package gateway implements the chatops gateway: adapters, a session
// manager, and a bus client. It is deterministic code — no prompt, no tools,
// nothing to inject into (spec-chatops-gateway.md, "The gateway holds no
// model"). The judgment the demo gateway exercised lives in the executors.
package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// InboundMessage is one chat message, normalized across backends. AuthorID is
// the sender's id as the backend's own identity mechanism reported it — the
// immutable snowflake over Discord's authenticated gateway websocket, the
// Google-asserted email on Google Chat, where the email IS the id
// (spec-chatops-gateway.md, "The Google Chat adapter"). Verification —
// against the principal map, or the allowlist — happens in the session
// manager; adapters never see principals.
type InboundMessage struct {
	// Conversation is the backend-qualified conversation id — the session key
	// (eg discord:1234/5678). A channel or space is not a session; a
	// conversation in it is.
	Conversation string
	// Kind is "dm" or "group".
	Kind string
	// Channel marks a message in a channel or space a member joins as a
	// room rather than a direct conversation, as the adapter read it from
	// the platform: a Slack public or private channel, a Google Chat space
	// (spaceType SPACE), a Teams channel, a Discord guild channel. False
	// for a DM, a group DM (Slack mpim, Google Chat GROUP_CHAT, a Teams
	// group chat), and wherever an adapter can't tell, so such a
	// conversation is never titled (SessionRecord.Title).
	Channel bool
	// Open, beside Channel, says the platform positively marks the channel
	// open: a Slack public channel (channel_type channel, or what
	// conversations.info says on the message shortcut), a Google Chat space
	// discoverable to the org-default audience (gchatOpenSpace). False for a
	// private channel, on Teams
	// and Discord, which give nothing to build it on, and wherever the event
	// doesn't say. Read by chatTitled.
	Open bool
	// GroupDM marks a message the adapter read as a group direct
	// conversation from the platform's own word: a Slack mpim, a Google
	// Chat GROUP_CHAT, a Teams groupChat. With Kind "dm" it is what the
	// console read route's chats op counts as direct (consoleChatDirect);
	// a conversation with neither, nor Channel, is unplaced and not listed.
	GroupDM bool
	// SentAt is when the platform says the message was sent (a Slack
	// message's ts, a Google Chat message's createTime), or zero where the
	// adapter has none. A placing turn's state time (SessionRecord.OpenAt)
	// is taken from it, so a turn delivered late can't reopen a channel a
	// newer turn saw made private.
	SentAt time.Time
	// AuthorID is the sender id in the backend's own identity vocabulary.
	AuthorID string
	// ConsolePerson is the issuer and subject (consolePersonID) of the
	// ingress login token a console
	// frame carried, as the gateway verified it (#9208); empty when the frame
	// carried none or the gateway checks none. AuthorID is then
	// consolePersonPrefix plus it, so the turn's requester is that person.
	ConsolePerson string
	// ConsoleReplySubject is the reply subject a console turn frame named,
	// already checked to be a2a.console.reply.<32 hex> (#9346). The gateway
	// hands it to its ConsoleReplySink only once it admits the turn.
	ConsoleReplySubject string
	// MessageID is the backend-native message id, recorded against the
	// correlationId in the ingress log so the audit chain runs chat message ->
	// correlationId -> every hop -> change.
	MessageID string
	// SubmissionKey, set by the A2A door on a send that names a messageId,
	// is a hash of the caller, that id and the text (a2aSubmissionKey). The gateway
	// stamps it on the task the turn starts (TaskRef.SubmissionKey) and
	// answers a repeat of it on the conversation with that task instead of
	// starting another (matchSubmission): the dedupe a gateway handover
	// doesn't forget.
	SubmissionKey string
	// Text is the message content.
	Text string
	// Quoted is the turn's text when it reaches an agent: the member's words
	// followed by the message they quoted, framed; empty when the message
	// quotes nothing. Text stays the member's own words so the gateway's
	// command matchers read them: a stop or a status ask quoted onto an
	// alert is answered on the words alone, and the router puts Quoted in
	// Text's place only for a turn that reaches an agent (agentText). Set by
	// Google Chat's quote-in-reply (gchat.go, quotedAsk); empty on every
	// other path.
	Quoted string
	// QuotedUnread marks a message that quoted one the adapter could not
	// read (the read refused or timed out, or a card or an image with no
	// text), so the words travel alone: Quoted is empty and the member is
	// owed one line saying so. The router posts that line only for a turn
	// that reaches an agent (noteUnreadQuote), since a command it answers
	// itself never needed the quote. Set with words beside the quote; a
	// bare quote that could not be read is no turn (gchat.go, quotedAsk).
	QuotedUnread bool

	// Backend names the ingress this message arrived through. It exists
	// because one gateway has several ingresses: every armed chat backend
	// runs behind the mux, and the side doors sit beside them, so
	// attribution is a property of the message rather than of the process.
	// Behind the mux every chat message carries its adapter's key (mux.go,
	// Run). Empty means the gateway's own configured backend, which is only
	// the case for a hand-built single-adapter gateway with no mux.
	Backend string
	// MemoryScope is an optional eval-only key suffix set exclusively by the
	// armed inject door (POST /inject memoryScope) to isolate concurrent or
	// repeated multi-conversation eval runs under a shared eval author.
	MemoryScope string

	// Profile, when set, addresses this turn to an AgentProfile, with
	// Parameters its task parameters (the target cluster's project, location
	// and cluster for cluster work). Only the console sets it today, whose
	// clients name an agent; every chat backend leaves it empty and its
	// turns go to the conversation's route.
	Profile    string
	Parameters map[string]string
	// ReplyTo, when set, is the task whose stored report this message
	// answers, carried on the submission as a replyTo part
	// (lib.ReplyToPart). The console door sets it from its frame's replyTo,
	// the inject door from its request's, or from its record of the plant
	// for a click (Click).
	ReplyTo string

	// Intent, when set, is a control action the backend expressed directly
	// rather than a message to be understood. Empty is an ordinary message.
	Intent string
	// TaskID, when set beside Intent, names the task the control action is
	// about. Empty means the conversation's active task, which is every chat
	// backend's case. A program that was answered with a task id names it,
	// so its cancel still reaches the bus when the record has released the
	// task in the meantime (the never-started heal runs before routing, and
	// a submission nobody took is still on the in subject for a bridge that
	// binds later to run).
	TaskID string
	// TopLevel marks a message that roots a conversation of its own in a
	// space whose questions each get their own thread, rather than one
	// typed inside a thread: a top-level Slack DM, or a top-level Google
	// Chat DM whose message has a thread of its own, which the adapter keys
	// on its own message id or thread. Such a conversation
	// has nothing running in it, so a stop or a status question there gets
	// a reply saying where to send it instead of being read as an ask.
	// False is every other message, and every other backend's case.
	TopLevel bool
	// Click marks a message that is a click on a choice button rather than a
	// message of its own: MessageID then names the click (the audit chain's
	// join), not a message anything can be drawn on. A chain a click starts
	// carries its mark on the conversation's previous ask instead (mark.go).
	// False for a typed message, and for every backend but Slack, Google
	// Chat, Teams and the inject door. The inject door sets it for a request
	// that names a clicked planted report (injectRequest.Clicked), and sets
	// ReplyTo to the root of that report.
	Click bool
	// GatewayPressOn is the message a press of a gateway-owned choice
	// (chatmsg.Choice.Gateway) was made on, as the backend names it (the
	// id PostMessage returned for it); "" for any other message. Set by an
	// adapter only on its gateway-owned press path, so a confirm can be
	// held to a press on the gateway's own card (confirm.go), never to a
	// look-alike button on another message. Non-empty marks a gateway-owned
	// press (#8959): the gateway, not the adapter, settles the message it
	// was pressed on, and a press it finds no open prompt for is dropped
	// rather than read as a turn, since nobody typed it. Never authority.
	GatewayPressOn string
	// Clicked, beside Click, is the id of the message the clicked button is
	// on, as the adapter's post of that message returned it. A click that
	// opens a turn in a chat thread is under the report the notify route
	// posted as that message and no other, whatever the thread's newest is
	// (relayedReport). Empty on every message that is not a choice click.
	Clicked string
	// NewestOnly, beside Click and Clicked, says that the clicked button
	// carried the mark of a card held to its thread's newest report
	// (chatmsg.Choice.NewestOnly), as the adapter read it from the click:
	// Slack from the button's action id, Google Chat from the button's
	// parameters. An option click with it starts its turn only while the
	// report posted as the clicked message is the newest of the thread
	// (routeTurn, heldClickRefusal). The mark is the click's own word, so it
	// is never authority: forged, it only holds the click to the stricter
	// rule, and left out, the click takes the rule of a click with no mark.
	// False on a typed message, on a gateway-owned press, and on every
	// backend but Slack and Google Chat.
	NewestOnly bool
	// Answer marks a typed message that answers a question the conversation
	// has open (one the adapter laid out with choices). Like a click, it
	// continues that ask's work rather than starting an ask of its own, so
	// its chain marks the previous ask: otherwise the card that asked
	// settles on the answer, and the ask keeps ⏸️. False on every backend
	// but Slack.
	Answer bool
	// ArrivedAt is when the adapter received the message, set by the Slack
	// adapter only: the start of slack_first_ack_seconds, which ends when the
	// gateway has drawn the ask's arrival reaction (drawArrivalMark).
	ArrivedAt time.Time
	// Unaddressed marks a message the sender did not address to the bot,
	// delivered only because of where it was typed: today an unmentioned
	// Slack reply under one of the bot's own posts (an alert, or another
	// post it roots in the home channel), which is often people talking to each other. An unverified
	// sender's such message is dropped without the public refusal notice,
	// since they asked the bot nothing. False on every other path.
	Unaddressed bool
	// Shortcut marks a message a member sent by using the "ask about this"
	// message shortcut on someone's message: the conversation is the thread
	// under that message, MessageID names it, and Text quotes it. A sender
	// the gateway cannot verify gets no refusal in that thread, which the
	// channel reads; the Slack adapter tells them privately. False on every
	// other path, and on every backend but Slack and Microsoft Teams
	// (teams_shortcut.go), whose message action it marks the same way.
	Shortcut bool
	// ShortcutID names one use of the shortcut, where MessageID names the
	// message it was used on: two members can use it on one message, and a
	// typed turn can carry that message's id too. The adapter sets it to
	// anything unique to the use and gets it back with the verdict
	// (ShortcutVerifiedObserver). Empty where the adapter does not need it.
	ShortcutID string
	// Viewer is the sender as the backend addresses a message to one reader
	// alone: Google Chat's `users/<id>` resource name, which a click's event
	// carries beside the email in AuthorID, and which a private post names
	// (PrivatePoster). The gateway posts a refused Stop press's notice to
	// it (stopgate.go). Empty when the event named the sender by no such
	// name, so nothing is addressed to a name that is not a user's; empty
	// on a typed message, and on every backend but Google Chat.
	Viewer string

	// capRetry is set by the gateway, never an adapter: the id of one try
	// of a session-cap waiter (session_cap_queue.go), the parked turn
	// re-delivered to try for a slot again. Zero on every message a backend
	// delivers. capReplay marks any message the line delivers again, the
	// parked turn and the follow-ups behind it, which were counted as
	// inbound when they first arrived.
	capRetry  uint64
	capReplay bool
}

// IntentCancel stops the conversation's running
// task. A chat message cannot express it -- a human types "stop" and the
// text matcher reads it -- but a program should not have to spell a phrase
// to reach a control path, and a phrase that changes meaning is a class of
// bug an API does not have. The inject door has an explicit route for it,
// Slack's Stop button arrives as it (slack_stop.go), and it lands on the bus
// as kind: cancel exactly as the text route does.
const IntentCancel = "cancel"

// IntentConfirm confirms a change the agent proposed: the message is a new
// ask, as any other, and its task (and every child it delegates) is
// submitted with TaskParameters.ChangeRequested, the one way a worker is
// granted the permit to open a pull request. Free text never expresses it,
// so a reply that merely says "yes, do it" gets an answer, not a change.
// The console sends it as a frame on chat.console.<token>.confirm, a
// subject only the human console user may publish on, and the inject door as
// intent "confirm"; no chat backend has a confirm button yet. A confirm
// while a task runs is refused rather than steered, since a steer cannot
// change what the running task was granted.
const IntentConfirm = "confirm"

// Adapter is the five-operation backend interface from the gateway design:
// inbound message with verified sender, conversation and thread identity
// (both carried on InboundMessage), roster read, post-to-conversation, and
// openDirect. If a backend leaks backend-isms through this interface, that is
// a bug in the interface.
type Adapter interface {
	// Run delivers inbound messages to handler until ctx is done. The adapter
	// only delivers messages whose sender the backend itself authenticated.
	Run(ctx context.Context, handler func(InboundMessage)) error

	// Post writes text to a conversation and returns the backend message id,
	// used by the rolling progress line's Edit. It is PostMessage for a
	// message that is text alone.
	Post(conversation, text string) (messageID string, err error)

	// Edit replaces the text of a previously posted message — the rolling
	// progress line edits one message as progress artifacts arrive, at zero
	// model cost.
	Edit(conversation, messageID, text string) error

	// PostMessage writes one message value. With m.Chat set, a backend that
	// renders chat messages posts it laid out, as one message, with m.Text
	// as its fallback; a backend that renders none returns ErrTextOnly, and
	// a backend that cannot hold this one, or whose API refuses it, returns
	// the reason. Either way nothing was posted, and the gateway posts
	// m.Text instead, chunked under the backend's cap (Gateway.postMessage).
	// With m.Chat nil it is Post(conversation, m.Text), unless m.Feedback
	// marks an answer a backend draws rating controls on (feedback.go), or
	// m.Stop a task's live message a backend draws a Stop control on.
	PostMessage(conversation string, m OutMessage) (messageID string, err error)

	// EditMessage replaces a posted message with m, laid out or not, under
	// PostMessage's rules: ErrTextOnly from a backend that renders no chat
	// message, which the gateway answers with Edit. With m.Chat nil a
	// backend that laid the message out before replaces the layout with the
	// text; any other backend makes it Edit. m.Stop is read as on
	// PostMessage, and an edit without it takes the Stop control off.
	EditMessage(conversation, messageID string, m OutMessage) error

	// Roster returns the members of a conversation in the same vocabulary
	// as AuthorID (so a member who is also the requester matches), and
	// whether the list is complete. The session manager pseudonymizes and
	// caps it; adapters return it raw.
	Roster(conversation string) (ids []string, complete bool, err error)

	// OpenDirect returns a DM conversation id for a backend user — the
	// DM-switch primitive. The gateway ships the primitive; the classifier
	// that decides to use it comes later. Until then everything posts to the
	// room it came from, but for one Microsoft Teams notice
	// (noticeBotNotInChat).
	OpenDirect(userID string) (conversation string, err error)

	// React puts the reaction for a mark token on a message the conversation
	// received, and RemoveReaction takes it off: the `mark` of a chat
	// message (spec-a2a-payloads.md, "mark"), an ask kind (question,
	// investigate, ...) or a settle (blocked, failed). The gateway decides
	// which tokens a message carries; the adapter only owns which emoji, if
	// any, a token shows, and a token it has none for is a nil no-op.
	//
	// Both are best effort, and the rule is the adapter's own: the gateway
	// holds the bot token, so no credential-proxy rule applies here. An
	// adapter removes only a reaction the bot itself put on, never anyone
	// else's, and a backend that cannot react returns nil from both, as
	// does a reaction that is already there or already gone. A failure is
	// returned for the caller to log; it never holds up the answer.
	React(conversation, messageID, token string) error
	RemoveReaction(conversation, messageID, token string) error
}

// MarkObserver is the optional extension an Adapter implements to learn a
// conversation's session mark whenever it changes: the latest ask's whole
// mark state, or the newest older ask's while that one still has open card
// work (SessionRecord.sessionMark), beside the React and RemoveReaction calls that draw it. The
// Slack adapter uses it to hold the thread's Agent Sessions status: an ask
// whose chain has ended but still carries its kind is card work still open,
// and a blocked settle is work waiting on the user. Called where the mark is
// applied, on the conversation's worker under its session lock: record and
// return.
type MarkObserver interface {
	MarkChanged(conversation string, ask, settle string)
}

// VerifiedObserver is the optional extension an Adapter implements to learn
// whether a message it handed over passed sender verification (verified:
// it goes on as a turn) or was dropped. A backend that has to act on the
// message itself -- the Slack adapter rewriting a clicked question to say
// who answered, or titling the thread -- must not act for a sender the
// gateway drops, and only the gateway holds the principal map. A verified
// click on an incident option that the gateway refuses (a task is running,
// a turn waits at the session cap, the cap refuses the click's own turn,
// its turn would run on a session pod with no report kept for the clicked
// message, or the click carries the mark of a card held to its thread's
// newest report and the clicked message is not the post of that report)
// is reported as dropped too: no turn
// runs, so the clicked message must keep its buttons. Called once per
// message, and again for each retry of a turn from the session cap's line,
// on the conversation's inbox worker: before the session lock is
// taken, but for a verified option click, whose word waits until routeTurn
// has decided, under the lock (optionClickVerdict). Record and return. A
// shortcut's turn is told to a ShortcutVerifiedObserver instead, when the
// adapter is one.
type VerifiedObserver interface {
	InboundVerified(conversation, messageID string, verified bool)
}

// ShortcutVerifiedObserver is the optional extension an Adapter implements
// to take the verdict on a shortcut's turn (InboundMessage.Shortcut) apart
// from every other turn's. A shortcut's MessageID is the message it was
// used on, which a typed turn in the same conversation, or another use of
// the shortcut, can carry too, so that id alone does not say whose verdict
// it is: shortcutID is the turn's InboundMessage.ShortcutID. An adapter
// that implements it gets a shortcut's verdict here and not through
// InboundVerified; one that does not gets it through InboundVerified as
// before. A turn parked at the session cap gets its verdict again when it
// is handed over. Called as InboundVerified is: record and return.
type ShortcutVerifiedObserver interface {
	ShortcutVerified(conversation, messageID, shortcutID string, verified bool)
}

// StatusShower is the optional extension an Adapter implements when its
// backend shows a task's status itself, so the relay's rolling line ("⏳
// submitted…" edited on to "✅ completed", or on a LineAnswerer to the
// acknowledgement or a bare mark) would only repeat it. The Slack
// adapter does, with Agent Sessions' Working… status, the ask's reaction and
// the plan rows, as the today path shows no receipt either. With it true the
// gateway posts no placeholder for a task, so the relay has no line to edit
// and every line edit is skipped, except for a session turn's child
// delegated to an AgentProfile, whose progress nothing else shows
// (childKeepsLine, #6532), and a turn on the conversation's own session
// pod, which posts nothing else until it ends (sessionTurnKeepsLine); the notices that stand on their own (the
// queue notice, a publish failure, a failed or canceled task) still post.
// Asked per conversation, so a wrapper (the mux, the side door) answers for
// the backend that owns it.
type StatusShower interface {
	ShowsTaskStatus(conversation string) bool
}

// PrivatePoster is the optional extension an Adapter implements when its
// backend can post a message in a conversation that one member alone sees:
// Google Chat's privateMessageViewer, the Chat adapter's note card
// mechanism (gchat_feedback.go). The gateway uses it for the one line a
// refused Stop press tells its presser (stopgate.go, refusedPressNotice),
// with viewer the presser as InboundMessage.Viewer named them. Asked per
// conversation, so a wrapper (the mux, the side door) forwards it to the
// backend that owns it, and answers errNoPrivatePosts for one that has no
// private post, which the caller logs.
type PrivatePoster interface {
	PostPrivate(conversation, viewer, text string) error
}

// errNoPrivatePosts is PostPrivate's answer from a wrapper whose owning
// backend implements no PrivatePoster.
var errNoPrivatePosts = errors.New("the conversation's backend posts no private message")

// LineAnswerer is the optional extension an Adapter implements when a
// completed task's live message, the "⏳ submitted…" line, should end as
// the ask's reaction comes off on Slack rather than read "✅ completed". A
// backend with no reaction and no Working… status (Google Chat) has the
// line as its only receipt of the ask, and the terminal edit left it
// reading "✅ completed" under the question, above the answer, where Slack
// shows no line at all. With it true the relay edits the line into the
// acknowledgement of a turn that handed the ask to cards (the plan and the
// report that follow are posts, and notify), and ends every other completed
// task's line as a bare "✅" (lineDoneMark) after its answer posts: a Chat
// edit raises no notification, so an answer that arrives minutes after the
// ask has to post. An edit that does not land posts the acknowledgement as
// on any backend, and the terminal edit follows. A failed, canceled or
// rejected task keeps its terminal edit and its notice. Asked per
// conversation, so a wrapper (the mux, the side door) answers for the
// backend that owns it, and a door keeps its line, which its caller reads
// as data.
type LineAnswerer interface {
	AnswersOnLine(conversation string) bool
}

// WholeLineAnswerer is a LineAnswerer that takes a completed task's whole
// answer on the task's live message when it fits one piece (PieceSizer):
// the line becomes the answer, in place of a post under a bare mark. Teams
// implements it: without it every direct answer sits under a card holding
// ✅ alone. An answer past the piece size posts
// as on any backend, and the line ends as lineDoneMark. An edit raises no
// notification where a post does; a backend takes that trade knowingly.
type WholeLineAnswerer interface {
	AnswersWholeOnLine(conversation string) bool
}

// HandOffObserver is the optional extension an Adapter implements when its
// caller is a program that grades a turn's answer: the inject door. It is told,
// just ahead of the chain's terminal (TaskObserver.TaskTerminal), that the
// chain's turn handed the ask to cards, so the turn's own result is the
// hand-off acknowledgement and a card's report is the answer. Every chat
// backend shows the acknowledgement as it always has and implements none.
// Asked per conversation, so a wrapper (the mux, the side door) forwards it
// to the backend that owns the conversation, and to nothing else.
type HandOffObserver interface {
	// ObservesHandOffs is whether conversation's backend takes the mark,
	// so the relay keeps it on the chain's root only where it is read.
	ObservesHandOffs(conversation string) bool
	TaskHandedOff(conversation, taskID string)
}

// PieceSizer names the most bytes one post or edit to conversation carries
// A backend that does not implement it takes discordChunk, Discord's cap,
// which every other backend fits under; one whose cap is far above it
// (Teams, 28 KiB an activity) says so, and a table that fits one card is not
// cut into two. The relay splits posts at it (Gateway.post) and truncates
// line edits to it; the notifier splits home and conversation posts at it.
type PieceSizer interface {
	PieceSize(conversation string) int
}

// pieceSizeOf is the backend's PieceSize for conversation, or discordChunk.
func pieceSizeOf(a any, conversation string) int {
	if sizer, ok := a.(PieceSizer); ok {
		if n := sizer.PieceSize(conversation); n > 0 {
			return n
		}
	}
	return discordChunk
}

// ContinuationPoster is the optional extension an Adapter implements to be
// told which posts continue the message before them: the chunks after the
// first of one long message (chatChunks). The inject door records it, so an
// eval reading its transcript joins a message's chunks as one and keeps
// separate messages apart (#9076). A backend that shows each post as its own
// message has no use for it.
type ContinuationPoster interface {
	PostContinuation(conversation, text string) (string, error)
}

// OutMessage is one post or edit as a value: the text, and the chat message
// that lays the same content out (spec-a2a-payloads.md, "Chat messages").
type OutMessage struct {
	// Text is the message as text, and the whole of it: what a backend that
	// renders no chat message posts, and the fallback (the notification,
	// what a read-back sees) on one that does.
	Text string
	// Chat, when set, is a kube-agents.chat/v1 message the gateway has
	// already read and validated for its carrier (chatmsg.Read); an adapter
	// renders it or declines it, and never repairs one.
	Chat *chatmsg.Message
	// Feedback, when set, is the task id an answer can be rated under: the
	// root of the chain whose final answer this message is (answer
	// feedback, feedback.go). A backend that draws rating controls draws
	// them on this message; every other backend ignores it.
	Feedback string
	// AnswerTo, when set, is the chain root a completed task's answer is the
	// final answer of (SessionRecord.answerTarget, feedbackTarget's rule
	// whatever the install's feedback). Only the inject door reads it, to tag
	// the chat entry it records (InjectEntry.AnswerTo).
	AnswerTo string
	// Stop, when set, is the id of the running task whose live message
	// this is: the status line the gateway posts for a task and edits as
	// it moves (relay.go). A backend that draws a Stop control draws it on
	// this message, naming that task, and an edit without Stop takes it
	// off, which is the terminal edit; every other backend ignores it.
	Stop string
	// Profile, on a profile task's status line (Stop set), top-level or a
	// delegated child, is the AgentProfile the task was published to. A
	// console client cannot see a profile's submission (a2a.submit is not on
	// its account), so the console door names the task and its profile on
	// the frame for it to follow (#9238); every other backend ignores it.
	Profile string
	// InReplyTo, on a top-level profile task's line only, is the backend
	// message id of the turn that started the task, so a console client takes
	// the task its own turn started and not another turn's on the same
	// conversation. A child's line has none, which is how a client tells it
	// from the turn's own.
	InReplyTo string
	// ParentTaskID, on a delegated profile child's line only, is the task
	// that delegated it, so a console client can link the child to the turn
	// it follows (#9395): the client walks from the turn's own task down
	// through the lines that name a parent. A top-level task's line has none.
	ParentTaskID string
	// Continues says the text continues the message posted just before it:
	// a chunk after the first of one long message (chatChunks). Only a
	// backend that records it (ContinuationPoster) reads it; every other
	// backend posts the text as it always has.
	Continues bool
}

// ErrTextOnly is a backend's answer to a message value with a chat message
// when it renders none: Discord, the inject door, the console and the A2A
// door. The gateway posts the text instead, so every one of them posts
// exactly what it posted before chat messages existed (the inject door also
// records the declined chat message as a transcript entry, InjectEntryChat,
// ahead of the text). Slack, Google Chat
// and Teams render one (slack_chat.go, gchat_chat.go, teams_chat.go); Teams
// with its cards turned off answers as these do.
var ErrTextOnly = errors.New("this backend posts text only")

// ErrLayoutRefused wraps a backend's refusal of one chat message's layout:
// more than one message holds, or the API's own refusal of the blocks. It
// is told apart from any other failure (a rate limit, an outage, a message
// that is gone), which says nothing about the layout and is retried as
// such rather than counted or remembered as a refusal.
var ErrLayoutRefused = errors.New("the backend refused this layout")

// ErrMessageGone wraps a backend's answer that the message an edit names
// cannot be edited at all (deleted, or past the backend's edit window), as
// distinct from a failure a retry may clear.
var ErrMessageGone = errors.New("the message can no longer be edited")

// postTextOnly is PostMessage for a backend that renders no chat message.
func postTextOnly(post func(conversation, text string) (string, error), conversation string, m OutMessage) (string, error) {
	if m.Chat != nil {
		return "", ErrTextOnly
	}
	return post(conversation, m.Text)
}

// editTextOnly is EditMessage for a backend that renders no chat message.
func editTextOnly(edit func(conversation, messageID, text string) error, conversation, messageID string, m OutMessage) error {
	if m.Chat != nil {
		return ErrTextOnly
	}
	return edit(conversation, messageID, m.Text)
}

// TaskObserver is the optional extension an Adapter implements when it has to
// answer questions ABOUT a task rather than only render one. The gateway type
// asserts for it and calls it where it mints and retires tasks; an adapter
// that does not implement it sees no change at all, which is Discord and
// Google Chat — a human reads the chat, so the chat text is the whole
// interface. The Slack adapter implements it for TaskStarted and TaskTerminal, because
// a task starting in a thread is what makes that thread a session thread and
// the adapter has to know (see SessionLookup).
//
// The inject backend is the case that needs more. Its caller is a program: it
// posts a message and has to know which task that started and when that task
// ended, and the only other way to learn either is to parse the rendered chat
// text — "⏳ submitted…" and "✅ **completed**" — which is presentation and is
// free to change. Passing the two ids the gateway already has in hand costs
// nothing and makes the eval transport independent of how the relay words
// itself.
//
// Every method is called on one of the conversation's own workers (the
// inbox worker for what a turn does -- TaskStarted, TaskAccepted,
// CancelPublished, and TaskTerminal from the heal; the relay queue for a
// relayed TaskTerminal) while the session lock is held, so an implementation
// must not block: record and return.
type TaskObserver interface {
	// TaskStarted names the task a turn on this conversation minted. Called
	// after the id exists and BEFORE the placeholder is posted, so a caller
	// watching for both sees the id first and never has to guess whether a
	// post belongs to the task it just submitted.
	TaskStarted(conversation, taskID string)

	// TaskTerminal names the state a task ended in, who says so, and the
	// executor's own reason for it -- the text of the terminal status
	// event's message, which the bridge and the worker adapter write as
	// `reason: <token>[ - detail]`, or "" when the terminal carried none.
	// Called after the relay has posted the deliverable and edited the
	// rolling line, so a caller that sees this has already seen everything
	// the conversation received for that task. The reason is passed through
	// verbatim: whether a token names the persona's failure or the
	// executor's own (bridge-shutdown, spawn-failed) is the caller's
	// classification, made against the executor's definitions.
	TaskTerminal(conversation, taskID string, state lib.TaskState, source TerminalSource, reason string)

	// TaskAccepted says the submission for a task this conversation started
	// is on the task's `in` subject. Called after the publish returns and
	// before the session pod, if any, is created.
	//
	// It exists because TaskStarted is announced before the placeholder and
	// before the publish, so the id alone does not mean an executor can ever
	// see the ask: startTask's publish may fail, and then it edits the
	// placeholder, clears ActiveTask and returns, leaving nothing on any
	// subject. A program that took the id as the answer would wait out its
	// whole budget for a terminal no executor can publish. A caller that
	// wants the two ends of a task still watches TaskStarted and
	// TaskTerminal; a caller that wants to know whether its submission was
	// taken watches this.
	TaskAccepted(conversation, taskID string)

	// CancelPublished says a kind:cancel envelope for taskID is on the
	// task's `in` subject. Called after the publish returns, on both cancel
	// routes (the active task's and a named task the conversation no longer
	// holds), and for the card-stop control a stop sends (cardstop.go), with
	// the control's id: that stop reached the bus too, whether or not a task
	// was running to cancel.
	//
	// Signalled on success only, like TaskAccepted, and read against the end
	// of the turn: the gateway's answer to a cancel it did not publish is a
	// posted line saying why -- the conversation never held the task, the
	// task predates the record's correlation ids, the publish failed -- and
	// a program that had to tell those from a success would be matching on
	// that prose. Absent at the turn's end, the cancel did not go.
	CancelPublished(conversation, taskID string)
}

// DeliverableObserver is told the text a completed task delivered, once,
// before the relay posts it. The relay posts a result in chat-sized chunks
// (g.post, discordChunk), so an adapter whose caller is a program cannot
// rebuild the deliverable from the posts it sees; this hands it over whole,
// and the heal path hands over the artifact the stream carries. Optional,
// like the observers above: the gateway asserts for it on the adapter it
// drives, and the side-door composite forwards it to the owning door.
type DeliverableObserver interface {
	TaskDelivered(conversation, taskID, result string)
}

// CardStopObserver is told a canceled task's card-stop result before the
// terminal, when the executor's canceled result carries the cardStop part
// (#5528): the gateway's text for it and the part re-encoded from the parsed
// result (observeCardStop). Nothing else of a canceled result is handed
// over, since a canceled turn's partial output stays away from a program's
// caller, as DeliverableObserver keeps it to completed tasks. The relay and
// the heal path may both tell it; a second call replaces the first.
// Optional, like the observers above, and forwarded by the side-door
// composite to the owning door.
type CardStopObserver interface {
	TaskCardStop(conversation, taskID, text string, cardStop lib.Part)
}

// InboundObserver is the optional extension an Adapter implements when it has
// to know what became of a message it handed over, rather than only what the
// conversation received. Every chat backend ignores both: a human reads the
// room and knows whether they were answered.
//
// A program cannot. It needs the two facts the transcript does not carry.
//
// The gateway drops a message whose sender it cannot verify, and tells the
// sender once per sender rather than once per message: a person who has been
// told they are unknown does not need the same line under every attempt. For
// a person that is right, and for a program it is a silence that looks
// exactly like a turn still running. MessageDropped hands the adapter the
// fact itself, on every drop; the notice's own dedupe stays the gateway's.
//
// TurnFinished says the turn is over, which is the only thing that makes "the
// gateway answered without starting a task" knowable rather than guessed. A
// door watching the transcript alone cannot tell a turn that answered and
// stopped from one that has posted something on its way to minting a task --
// the heal posts twice before startTask announces - and a guess that lands
// the wrong way answers the caller "nothing started" while the task it did
// start runs unobserved.
//
// Both are called on the conversation's inbox worker, like TaskStarted:
// record and return.
type InboundObserver interface {
	MessageDropped(conversation, authorID string)
	TurnFinished(conversation string)
}

// TerminalSource says whose word a terminal is. It exists because "the task
// failed" and "the gateway could not start the task" are the same TaskState
// and mean opposite things to a caller deciding whether it has an answer: the
// first is what the executor did with the ask, the second is that no executor
// ever saw it. A chat user reads the difference out of the posted text; a
// program cannot, and an eval that confuses them scores an outage as the
// agent's failure.
type TerminalSource string

const (
	// TerminalFromExecutor is a terminal that arrived on the task's event
	// stream -- the executor's own account of how the work ended.
	TerminalFromExecutor TerminalSource = "executor"
	// TerminalFromGateway is a terminal the gateway declared about a task no
	// executor could have run, because it never reached the bus. Nothing is
	// published for it: it is the gateway telling its own adapter, not a
	// claim on a stream that has never heard of the task.
	TerminalFromGateway TerminalSource = "gateway"
	// TerminalFromSupervisor is a terminal that arrived on the task's
	// supervisor subject -- the gateway's own word about an executor that
	// died or never ran, rather than the executor's account of the work.
	// The relay, the heal and the read route's fold report it, each from
	// the subject the terminal arrived on (terminalSourceOf under
	// relayBatch, healActiveTask, probeConversation), so one terminal is
	// attributed the same way on every path. It is not an
	// answer either, and it is not TerminalFromGateway, which says something
	// narrower and more useful -- that this gateway could not put the task
	// on the bus at all.
	TerminalFromSupervisor TerminalSource = "supervisor"
	// TerminalNeverStarted is the never-started heal: a task that reached the
	// bus and produced nothing on its events subject inside
	// A2A_FIRST_EVENT_GRACE, which handleInbound releases on the
	// conversation's next message. Nothing is published for this one either,
	// and age is not evidence of what happened -- but for a caller it is the
	// difference between "the agent answered badly" and "no executor was
	// listening". A program that sends no further message never sees this
	// source; it reads the same window off the read route (ConversationProbe)
	// and classifies for itself.
	TerminalNeverStarted TerminalSource = "gateway-never-started"
)

// ConversationProbe is the read route's source: what the gateway's session
// record holds for one conversation and what the task's stream shows, read
// and reported with nothing changed. It is a PURE READ. It does not run the
// stale-task heal, take the session lock, post, publish or write. The
// never-started heal is a write under the per-conversation lock inside the
// keyed queue, and a read that performed it would be a second writer racing
// the next inbound message (the A2A owner's constraint on the eval
// transport's design doc); so the heal stays handleInbound's, and the read
// reports the same facts the heal would decide on -- the active task's age
// against the gateway's grace, and whether the stream holds any executor
// event -- for the caller to classify. Whether the gateway has since
// released the conversation on some turn is immaterial to that caller: it
// keys every case and repetition to a fresh conversation.
//
// taskID names the task whose stream to read; "" reads the record's active
// task. A caller that names one reads that task whether or not the record
// still holds it as active -- the relay clears the active task when it
// posts the terminal, and a finished run's trace is read after that.
//
// Called off the adapter's own request goroutine, never from a gateway
// worker; it costs one KV read and one replay of the task's stream, so a
// caller bounds ctx.
type ConversationProbe func(ctx context.Context, conversation, taskID string) (ConversationState, error)

// ProbeSink is the optional extension an Adapter implements to receive the
// gateway's ConversationProbe. The gateway type asserts for it in New, the
// way it asserts for TaskObserver at each call site; an adapter that does
// not implement it is never offered one.
type ProbeSink interface {
	SetProbe(ConversationProbe)
}

// TaskLocator answers which door conversation's record lists a task, or ""
// when none does (Registry.LocateDoorTask). It says where a task is, not
// whose: the door checks the conversation is its caller's before it reads
// the task. It may delete an index entry it finds leading nowhere, so only
// the active gateway hands it out.
type TaskLocator func(ctx context.Context, taskID string) (string, error)

// SubmissionObserver is the optional extension a door implements to be told
// that a turn repeats a submission the conversation's record already holds
// (InboundMessage.SubmissionKey): the turn started nothing, and taskID is the
// task the first attempt started. ctx is the turn's. It reports whether it
// answered the turn with that task; false sends the turn on as a new one.
type SubmissionObserver interface {
	SubmissionMatched(ctx context.Context, conversation, taskID string) bool
}

// TaskLocatorSink is the optional extension a door implements to find a
// task it didn't see start, as after a gateway handover (#7454).
type TaskLocatorSink interface {
	SetTaskLocator(TaskLocator)
}

// ConversationTasks answers which tasks a door conversation's record holds
// that a door may answer for: its chain roots (doorVisible), oldest first.
// Nothing when there is no record, or when conversation is not a door
// session's key, so a door can't read a chat conversation's tasks through
// it. A PURE READ, one KV get: it takes no session lock and writes nothing.
//
// It is how a door rebuilds a conversation it didn't hold, as after a
// gateway handover (#7456): the inject door's conversation key is the
// session key, so it needs the record's task list, not a task's location
// (TaskLocator).
type ConversationTasks func(ctx context.Context, conversation string) ([]string, error)

// ConversationTasksSink is the optional extension a door implements to
// receive the gateway's ConversationTasks. Wired in New the way
// TaskLocatorSink is.
type ConversationTasksSink interface {
	SetConversationTasks(ConversationTasks)
}

// SessionLookup answers whether the gateway has started a task in a
// conversation and the session is not idle past the idle TTL, and, with a
// true, the moment that answer stops being trustworthy. A running task
// counts regardless of age: the conversation is a session for as long as
// the task runs. Otherwise it is one only while its record shows activity
// within the TTL.
//
// A record alone is not the answer, in either direction. One is minted for
// any verified turn, including a "stop" with nothing running, so its
// existence does not say a task started; and the reap keeps the record --
// it deletes the idle session's pod and leaves the record, past tasks
// included, and nothing deletes records at all -- so its existence does not
// say the session is live either. The lookup reads the two facts the record
// does carry, the active task and the last activity, and answers from
// those. Running means what it means to the reap: an active task that is
// not detached.
//
// It is a PURE READ of the session registry, like ConversationProbe: no
// lock, no heal, no post, no write, one KV read.
//
// It exists because an adapter can be asked whether a conversation is one
// the gateway is in before it has been told so on this process, or after it
// has stopped being one. The Slack adapter's session-thread cache is process
// memory: a thread the gateway adopted mid-conversation -- a verified
// sender's mentioned ask in someone else's thread -- is forgotten on a
// restart or a cache eviction, and its unmentioned follow-ups ("stop") have
// no other source to be recognised from. The registry is the source of
// truth for which conversations the gateway is in, so a cold cache asks it
// first, and a positive entry that has expired asks it again.
//
// until is the registry's own bound on a true, handed back so the adapter's
// cache expires when the answer does and not later: for an idle-bounded
// session it is the last activity plus the TTL, the instant the registry
// would begin answering false; for a running task, which has no bound, it
// is a TTL from now, when the adapter asks again and is answered again. A
// cache that stamped its own clock instead would hold a true for up to a
// TTL past the registry's word whenever the message that made it ask moved
// no activity -- one the gateway refused, an unmapped sender's. With a
// false, until is the zero time and means nothing.
//
// The TTL is still handed over beside the lookup (SessionLookupSink): a
// true the adapter writes on its own word (TaskStarted) has no registry
// answer to take a bound from, and expires a TTL after the start.
//
// Called on the adapter's own event goroutine under the adapter's own
// bound, never from a gateway worker.
type SessionLookup func(ctx context.Context, conversation string) (held bool, until time.Time, err error)

// SessionLookupSink is the optional extension an Adapter implements to
// receive the gateway's SessionLookup and the idle TTL it is bounded by.
// Wired in New the way ProbeSink is; an adapter that does not implement it
// is never offered either.
type SessionLookupSink interface {
	SetSessionLookup(lookup SessionLookup, idleTTL time.Duration)
}

// SenderAdmission reports whether the gateway would take a turn from author
// on backend: the same gate verifySender applies, read ahead of the hand-over
// by an adapter that has to decide on its own goroutine whether to post
// anything in the sender's conversation before the gateway has seen them
// (the Google Chat adapter's line on a quote it could not read). It decides
// nothing about the turn: verifySender still rules on every message.
type SenderAdmission func(backend, author string) bool

// SenderAdmissionSink is the optional extension an Adapter implements to
// receive the gateway's SenderAdmission. Wired in New the way
// SessionLookupSink is; an adapter without it posts nothing ahead of the
// gateway.
type SenderAdmissionSink interface {
	SetSenderAdmission(admits SenderAdmission)
}

// ConversationState is one read's answer: the record as it stands, plus the
// two gateway-wide facts a caller needs beside it.
type ConversationState struct {
	// Backend is the backend the gateway attributes messages to, and
	// InjectOnly whether that is the inject door alone -- no Discord token
	// and no Chat relay armed. Surfaced because a `mode: next` install whose
	// relay URL failed to render starts on the door and would otherwise be
	// silent about it; the gateway logs the same at start.
	Backend    string
	InjectOnly bool
	// Grace is the gateway's FirstEventGrace: the window inside which an
	// active task with nothing on its stream is legitimately pre-first-event.
	Grace time.Duration
	// ContextID is the A2A contextId the record carries for this
	// conversation, "" when there is no record. Every task the conversation
	// publishes carries it, and an executor keys its own state on it (the
	// bridge's api executor names its Hermes session after it), so a caller
	// can find that state without a turn.
	ContextID string
	// TaskID is the task this read describes: the one the caller named,
	// else the record's active task. Active is whether the record holds
	// that task as its active one; SubmittedAt and the active-task fields
	// after it describe the active task and are zero for a named task the
	// record has released.
	// Detached is one the gateway has already published a cancel for.
	Active      bool
	TaskID      string
	SubmittedAt time.Time
	Age         time.Duration
	Detached    bool
	// Canceled is the record's word that the gateway canceled TaskID
	// (TaskRef.Canceled), active or not: the relay mutes such a task's end
	// and reports it canceled, whatever its stream says. StatusMsgID is the
	// active task's rolling line, the message id the relay edits; "" when
	// TaskID isn't the active task.
	Canceled    bool
	StatusMsgID string
	// ExecutorState is the state the task's stream shows -- "" when the
	// stream has no events for it at all (no executor has touched it),
	// otherwise the latest status event's state, which for a stream that
	// does not regress is also the highest: submitted, working, or a
	// terminal. Final is whether that event was final.
	ExecutorState lib.TaskState
	Final         bool
	// ReachedWorking is whether the stream ever showed `working`, whatever
	// ExecutorState shows now. Two events can land between a caller's
	// reads -- working, then input-required -- and a caller deciding "a
	// model ran" from the states it saw would file a run that happened as
	// one that never started. Read off the fold's history, not its head.
	ReachedWorking bool
	// The terminal, when Final -- the fold of the task's stream, which is
	// what a caller has when the record still holds a task whose relay
	// already acked its terminal (a restart or a failed record write between
	// the ack and the release). TerminalSource says whose word it is: the
	// executor's when it arrived on the task's events subject, the
	// supervisor's when it arrived on the supervisor subject. Result is the text of the
	// result artifact, and Reason the terminal's status message, which the
	// executors write as `reason: <token>[ - detail]`.
	TerminalSource TerminalSource
	Result         string
	Reason         string
	// CardStopText and CardStop are a final task's card-stop result, read
	// off its result artifact as the relay's observeCardStop reads it: the
	// gateway's text for it and the cardStop part. A door shows them as a
	// canceled task's one artifact. Empty when the result carries none.
	CardStopText string
	CardStop     *lib.Part
	// Activity is the task's tool-call trace as the stream holds it: the
	// data part of every part of the activity artifact, in arrival order
	// (stream order for an executor that appends to one artifact id),
	// each one the executor's own JSON record of one tool invocation. Set
	// whenever the task's stream was read, final or not, and non-nil then
	// even with no calls -- nil means the stream was not read (no active
	// task, or the read failed), and a caller telling "this executor
	// called nothing" from "nobody looked" needs the two kept apart. The
	// relay deliberately never posts it; this is the only way a caller
	// sees it. Progress is the last text part of the progress artifact,
	// which is the line the relay's rolling edit shows.
	Activity []json.RawMessage
	Progress string
	// Usage is what the front door's own turns cost: the usage artifact's
	// parts summed (lib.UsageTotal) over TaskID's stream and, for a
	// delegation chain's root, every wake that continued it, whichever link
	// the read follows. ChildUsage is the same sum over the chain's child
	// tasks, the addressees the front door delegated to (the platform
	// router that files the cards among them), kept apart because it is
	// another addressee's work. Each is nil when none of its turns
	// published usage. UsagePartial is set when a link's stream could not
	// be read, so the sums leave out what that link cost. Each executor
	// publishes a turn's usage before its terminal, so a read after the
	// root's end carries all of it. Set only on a probe whose context asked
	// for it (withChainUsage): summing a chain reads one stream per link,
	// which a caller polling the read route has no use for on every poll.
	Usage        *lib.Usage
	ChildUsage   *lib.Usage
	UsagePartial bool
	// ChildAddressees names whom the chain delegated to: each child task's
	// addressee under TaskID's root, a profile's name or platform, once
	// each in the order delegated (chainChildAddressees), empty when it
	// delegated nothing, nil when the task is unknown. Read from the
	// record, so it costs no stream read. Only the inject door's read
	// route carries it, for a harness grading which agent a turn chose.
	ChildAddressees []string
	// ChildCount is how many child tasks the chain minted under TaskID's
	// root (chainChildCount): every delegation, so it counts the repeats
	// ChildAddressees names once. Zero when the chain delegated nothing,
	// nil when the task is unknown. Read from the record, and carried only
	// by the inject door's read route, like ChildAddressees.
	ChildCount *int
	// Route is the install's front door, RouteSession or "platform"
	// (Config.DefaultAddressee), and SessionPod the session pod that ran
	// TaskID: the record's pod when TaskID was published to it, "" when it
	// ran on none (the platform, or an earlier pod), nil when the task is
	// unknown (turnSessionPod). A warm-pool pod carries no session-key
	// annotation, so this is how a caller names the pod that ran a turn
	// (#7653). Carried only by the inject door's read route, like
	// ChildAddressees: no other door or route reports a pod name.
	Route      string
	SessionPod *string
	// Children is each child task the chain minted under TaskID's root, in
	// the order delegated, as its own stream reads at the probe
	// (chainUsage): what it returned, or the question it paused on. Read
	// only on a read that asked for the chain's usage, which already reads
	// every link's stream once, so the per-poll probe costs nothing more;
	// nil otherwise, and empty when the chain delegated nothing. The text
	// is the executor's as published (the executors scrub before they
	// publish): what the child returned, not what anyone saw, since the
	// relay may cut, lay out or withhold it (a fan-out child's question goes
	// to the session alone). Carried only by the inject door's read route,
	// like ChildAddressees, for a harness grading what a session delegated.
	Children []ChildState
}

// ChildState is one delegated child task at a probe (ConversationState.Children).
// State is its stream's latest state, "" when the stream holds no events,
// and Unread reports that the stream could not be read, so nothing past
// the record's TaskID and Addressee is known. Result is the result
// artifact's text, Reason the terminal message's, and Question the ask of
// a child paused input-required. TerminalSource, set once the child is
// final, is whose word its end is: the executor's own (its events subject)
// or the supervisor's (its supervisor subject, where the gateway or the
// dispatcher wrote the end: a pod that exited without one, a lease that
// expired, a stop the supervisor completed). An executor that fails on its
// own account (its harness crashed, it was evicted, its deadline passed)
// publishes on its events subject, so "executor" is not "ended cleanly":
// read it with State. The cancel the gateway sends writes no terminal, so a
// stopped child reads as ended once its executor confirms or the
// supervisor completes the stop.
type ChildState struct {
	TaskID    string
	Addressee string
	State     lib.TaskState
	Final     bool
	Unread    bool
	Result    string
	Reason    string
	Question  string
	// TerminalSource is empty until the child is final.
	TerminalSource TerminalSource
}

// chainUsageKey marks a probe's context as asking for the chain read:
// ConversationState.Usage, ChildUsage and Children (withChainUsage).
type chainUsageKey struct{}

// withChainUsage asks the probe run under ctx for the chain read: the usage
// sums and the children.
func withChainUsage(ctx context.Context) context.Context {
	return context.WithValue(ctx, chainUsageKey{}, true)
}

// chainUsageAsked reports whether ctx asks the probe for the chain read.
func chainUsageAsked(ctx context.Context) bool {
	asked, _ := ctx.Value(chainUsageKey{}).(bool)
	return asked
}
