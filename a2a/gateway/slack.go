package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/slack-go/slack"
	"github.com/slack-go/slack/slackevents"
	"github.com/slack-go/slack/socketmode"
)

// slackDMPrefix marks a DM conversation key. A Slack DM is threaded like a
// channel, and each thread in it is its own session: a top-level DM starts
// one keyed by its own ts, slack:dm/{channel}/{ts}, and a reply inside that
// thread is the same conversation. The thread-less form, slack:dm/{channel},
// is what this adapter keyed every DM as before it threaded them; it still
// parses, and posts top-level, so a record minted under it relays its
// terminal where its ask was.
const slackDMPrefix = lib.SlackDMKeyPrefix

// slackKeyPrefix begins every Slack conversation key.
const slackKeyPrefix = "slack:"

// slackSeenCap bounds the at-least-once dedupe ring: Socket Mode redelivers
// unacked envelopes, so delivered (channel, ts) pairs are remembered and
// re-deliveries dropped. Sized to roughly a busy hour of messages.
const slackSeenCap = 2048

// slackThreadsCap bounds the session-thread cache the same way; one entry
// accrues per distinct thread replied to, and a busy workspace should not
// grow the gateway forever.
const slackThreadsCap = 2048

// slackForeignNoticesCap bounds the once-per-sender memory of the notice a
// refused member of another workspace gets (foreignSender); one entry per
// such sender, evicted wholesale at the cap, which at worst repeats a notice.
// A var so a test can lower it.
var slackForeignNoticesCap = 2048

// slackForeignNoticeKeySep joins the sender's workspace and member id in the
// notice memory's key.
const slackForeignNoticeKeySep = "/"

// slackForeignNoticeText is what a refused member of another workspace is told,
// with their member id, the one thing an admin needs to find the refusal in the log.
const slackForeignNoticeText = "⛔ I only take asks from members of this Slack workspace, and you are " +
	"posting from another workspace, so I can't answer you here. Your member id is %s."

// slackForeignNoticeEntryText follows it when the sender's workspace is clear
// (senderWorkspace): the allowlist entry that would admit them
// (slackGuestEntry), so they can hand it to an admin. Both ids are ones they
// already hold. Left out when their two workspace fields disagree, since then
// no entry admits them.
const slackForeignNoticeEntryText = " To be admitted, ask an admin of this install to add `%s` to its allowed Slack users."

// slackGuestSep joins a Slack Connect guest's workspace id and member id in an
// allowlist entry (integration.slack.allowedUsers: "T…:U…") and in the author
// id the adapter gives an admitted guest's turns, so the gateway's exact-match
// allowlist and the target allowlist read one string. The principal map cannot
// name a guest: its keys are Secret keys, which cannot hold this separator.
const slackGuestSep = ":"

// slackGuestEntryPattern is a well-formed guest entry: a workspace id (T…, or
// E… for an Enterprise Grid org), the separator, and a member id (U… or W…).
var slackGuestEntryPattern = regexp.MustCompile(`^[TE][A-Z0-9]+:[UW][A-Z0-9]+$`)

// slackTurnSubtypes are the message subtypes that are genuine user turns.
// Plain messages have no subtype; thread_broadcast is a thread reply with
// "also send to channel" checked (dropping it would eat a steer silently),
// and file_share is an ask with an attachment. Everything else — edits,
// deletes, joins, bot_message — is not a turn.
var slackTurnSubtypes = map[string]bool{"": true, "thread_broadcast": true, "file_share": true}

// slackEscaper is Slack's documented escaping for the three characters that
// open control sequences. Relayed text is executor-authored — model output,
// by definition — so without this a prompt-injected result containing
// <!channel> would ping the room.
var slackEscaper = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;")

// slackUnescaper reverses that same escaping on the way in. Slack's Events
// API delivers message text with &, < and > already replaced by &amp;, &lt;
// and &gt; — the encoding side of the control sequences slackEscaper writes
// — so an ask of "get pods && describe node <name>" arrives entity-encoded,
// reaches the executor that way, and comes back double-escaped in the status
// card's echo of the user's own words.
//
// One Replacer, not three passes: it scans the input once and never rescans
// what it wrote, so a literally-typed "&lt;" (on the wire as "&amp;lt;")
// decodes back to "&lt;" rather than collapsing to "<". These three and no
// more — html.UnescapeString would also decode &copy;, &#123; and the rest
// of the HTML5 entity set, which Slack never produces and a user may type.
var slackUnescaper = strings.NewReplacer("&amp;", "&", "&lt;", "<", "&gt;", ">")

// slackRosterPage is one conversations.members page; a channel past it is
// reported rosterComplete=false, not paged — rosterCap (32) truncates far
// below it anyway, and larger rooms are live-read territory for the LCD
// tool (gateway design, roster cap decision).
const slackRosterPage = 200

// slackSessionLookupTimeout bounds the one synchronous read the event pump
// makes on its own goroutine (the session registry lookup on a cache miss).
// Envelopes are acked before it runs, but the pump reads the NEXT envelope
// only after it returns, so this value is the worst-case delay to that
// envelope's ack, and it has to sit under Slack's delivery deadline. The
// Events API docs require "an HTTP 2xx within three seconds" or the delivery
// is retried, and Socket Mode inherits that window for the envelope_id ack.
// Two seconds leaves headroom for the ack write and the rest of inbound; a
// lookup slower than that reports false, which is safe (the user can
// @mention) and is retried on the next reply.
const slackSessionLookupTimeout = 2 * time.Second

// slackAPITimeout bounds every Web API call the adapter makes through the
// context-free slack-go methods (PostMessage, UpdateMessage, the roster and
// DM reads). slack-go's default client has no timeout at all, and the
// gateway holds a conversation's session lock for as long as a Post or Edit
// takes, so a black-holed connection to slack.com would otherwise wedge that
// conversation's worker for the kernel's whole TCP retransmit budget. The
// siblings are bounded the same way: gchat's relay client carries
// gchatRelayTimeout, discordgo's carries 20s.
//
// A var, not a const, so a test can shorten it and drive a real Post through
// newSlackAdapter against a server that never answers; the bound is only
// worth pinning at the client the constructor actually hands slack-go.
var slackAPITimeout = 30 * time.Second

// slackHTTPClient is the bounded client NewSlackAdapter hands slack-go.
func slackHTTPClient() *http.Client { return &http.Client{Timeout: slackAPITimeout} }

const (
	// slackBackend names the backend in authority blocks and config.
	slackBackend = "slack"
	// slackVerifiedBy names what ingress verification actually checked:
	// Slack authenticated the sender over the Socket Mode connection and
	// asserted the immutable user_id, and the install's mapping table
	// joined that id to a principal. Both halves, because either alone
	// would overstate it.
	slackVerifiedBy = "slack-socket-mode+principal-map"
	// slackMemberVerifiedBy is the same check without the join: a listed
	// sender the map does not name is attributed by the member id Slack
	// asserted, and the authority block says no map was consulted.
	slackMemberVerifiedBy = "slack-socket-mode"
	// slackMemberPrincipalPrefix qualifies that member id as a principal,
	// so it cannot be read as an email or another backend's id. It is
	// reserved: a map entry whose value carries it is refused, so the map
	// can never assert a principal that claims to be a bare member id.
	slackMemberPrincipalPrefix = "slack:"
	// slackChannelTypeIM is a direct message's channel_type.
	slackChannelTypeIM = "im"
	// slackChannelTypeChannel is a public channel's channel_type; a home
	// channel is never a DM.
	slackChannelTypeChannel = "channel"
)

// Slack token prefixes, checked at construction so a swapped pair fails at
// boot with a message instead of as an opaque 401 from the first API call.
const (
	slackBotTokenPrefix = "xoxb-"
	slackAppTokenPrefix = "xapp-"
)

// slackAPI is the slice of the Slack Web API the adapter uses; *slack.Client
// satisfies it, tests fake it.
type slackAPI interface {
	AuthTestContext(ctx context.Context) (*slack.AuthTestResponse, error)
	PostMessage(channelID string, options ...slack.MsgOption) (string, string, error)
	UpdateMessage(channelID, timestamp string, options ...slack.MsgOption) (string, string, string, error)
	GetUsersInConversation(params *slack.GetUsersInConversationParameters) ([]string, string, error)
	OpenConversation(params *slack.OpenConversationParameters) (*slack.Channel, bool, bool, error)
	AddReaction(name string, item slack.ItemRef) error
	RemoveReaction(name string, item slack.ItemRef) error
	GetUserInfo(user string, options ...slack.GetUserInfoOption) (*slack.User, error)
	GetUserInfoContext(ctx context.Context, user string, options ...slack.GetUserInfoOption) (*slack.User, error)
	GetConversationInfoContext(ctx context.Context, input *slack.GetConversationInfoInput) (*slack.Channel, error)
	SetAssistantThreadsSuggestedPrompts(params slack.AssistantThreadsSetSuggestedPromptsParameters) error
	PublishView(userID string, view slack.HomeTabViewRequest, hash string) (*slack.ViewResponse, error)
}

// SlackAdapter is the first real mapped-identity backend. Transport is
// Socket Mode — an outbound websocket, so no inbound endpoint on the
// cluster and no ingress to secure, the property that made Discord cheap.
// The sender is whatever user_id Slack's authenticated connection asserted;
// admitting it (the allowlist) and attributing it (the install's mapping
// table when it names the member, the member id otherwise) is the gateway's
// job (resolveSlackPrincipal). Never profile.email: whether that
// field is IdP-asserted or user-editable is workspace configuration we do
// not control, and a user-editable field feeding a principal is an
// impersonation primitive (gateway design, identity section).
type SlackAdapter struct {
	api       slackAPI
	sm        *socketmode.Client // nil in unit tests
	log       *slog.Logger
	botUserID string
	// teamID is the bot's own workspace, from auth.test. A message whose
	// sender belongs to another workspace (a Slack Connect channel shared
	// with another organisation) is not a turn: see inbound.
	teamID string

	mu sync.Mutex
	// sessions is the gateway's session registry as a read (SessionLookup),
	// set through SetSessionLookup when the gateway is built; nil in an
	// embedder that offers none, and then a cache miss is a false: there is
	// nothing to ask. It is the source of truth for which threads the
	// gateway has started a task in and not gone idle since; sessionThreads
	// is a cache in front of it. sessionTTL is the gateway's idle TTL,
	// handed over beside the lookup; a true written on TaskStarted expires
	// a TTL after it (a registry positive expires on the bound the registry
	// hands back instead); zero means such a true never expires, which is
	// the embedder that offers no lookup either.
	sessions   SessionLookup
	sessionTTL time.Duration
	// sessionThreads caches whether a thread is a SESSION thread — one the
	// gateway has started a task in, which is the rule that lets such a
	// thread carry every message without making every thread in a joined
	// channel a session. It is filled from two places, both the gateway's
	// word: TaskStarted records the thread a task started in — a channel
	// ask's own thread and a thread someone else rooted alike, once a
	// verified sender's ask has started a task there — and a miss consults
	// the registry for the same fact and caches its answer. Nothing is
	// derived from the root message: a channel mention from an unverified
	// sender roots nothing. A session thread stays one while its session is
	// active or has been active within the idle TTL, and no longer: a
	// cached true carries the moment it expires in sessionExpiresAt --
	// sessionTTL after a TaskStarted, or the bound the registry handed
	// back with a positive answer, which is the registry's own -- and past
	// it the thread is re-asked of the registry. The session record is not
	// the bound — it outlives the reap, which deletes the pod and keeps the
	// record — so a thread whose session has gone idle needs a fresh
	// mention whether or not its record is still there. threadsOrder gives
	// the cache the same eviction ring as seen; sessionExpiresAt holds an
	// expiry for every true and nothing for a false.
	sessionThreads   map[string]bool
	sessionExpiresAt map[string]time.Time
	threadsOrder     []string
	// now is the clock the session cache expires by; time.Now outside a
	// test, which drives it by hand so an expiry is a fact and not a race
	// against the runner.
	now func() time.Time
	// seen and seenOrder are the at-least-once dedupe ring over (channel, ts).
	seen      map[string]bool
	seenOrder []string
	// foreignNoticed records which members of other workspaces have been told
	// they are refused, so the notice is once per sender, not once per
	// message. Created on first use; bounded by slackForeignNoticesCap.
	foreignNoticed map[string]bool
	// guests is the set of other workspaces' members the allowlist names,
	// as "T…:U…" entries (SetAllowedGuests). foreignSender admits exactly
	// these; set before Run, read-only after.
	guests map[string]bool
	// testUsers are the end-to-end test users' member ids (SetTestUsers),
	// whose app-attributed posts are read as theirs; set before Run,
	// read-only after. Meant for CI and eval installs; the allowlist still
	// decides who is served.
	testUsers map[string]bool

	// sessionsAPI drives Agent Sessions (slack_sessions.go); nil in a test
	// that does not fake it, which then sends no status. sessionStates holds
	// each thread's session state, made on first use, sessionOrder its
	// eviction ring. syncSessions runs the session and prompt sends inline,
	// for tests.
	sessionsAPI   slackSessionsAPI
	sessionStates map[string]*slackSession
	sessionOrder  []string
	syncSessions  bool
	// sessionErrorsSeen is the setStatus error texts already logged at Warn
	// (firstSessionError), under s.mu.
	sessionErrorsSeen map[string]bool
	// pressers caches each Stop presser's workspace answer (slack_stop.go,
	// presserInWorkspace), so a press costs at most one users.info call.
	pressers map[string]slackPresser
	// boardActor acts on a board-health row's Retry or Drop, and boardTaps
	// holds each row whose tap is running or landed, under s.mu
	// (slack_board.go).
	boardActor     BoardActor
	boardTaps      map[string]bool
	boardTapsOrder []string
	// boardSent is the blocks each board card's last edit sent, by
	// channel/ts, under s.mu, bounded oldest first like boardTaps
	// (remember); boardEditMu runs one board edit at a time.
	boardSent      map[string]json.RawMessage
	boardSentOrder []string
	boardEditMu    sync.Mutex

	// ux is the click and question state (slack_interactive.go), made on
	// first use.
	ux *slackUX

	// postWebhook posts to a shortcut's response_url (slack_shortcut.go);
	// nil is slack-go's, through the bounded client. Tests fake it.
	postWebhook func(ctx context.Context, url string, msg *slack.WebhookMessage) error

	// homeLearn is the learned home channel's state (slack_home_channel.go).
	homeLearn homeLearner

	// workspaceURL is the bot's workspace as auth.test names it
	// ("https://acme.slack.com/"), the root of a message's permalink; home is
	// the Home tab's state (slack_home.go).
	workspaceURL string
	home         slackHome

	// feedback is the gateway's answer-feedback recorder, under s.mu; until
	// it is handed over, no rating controls are drawn.
	// feedbackAPI is the Web API answer feedback calls
	// (slack_feedback.go); nil in a test that does not fake it.
	feedback    FeedbackRecorder
	feedbackAPI slackFeedbackAPI

	// metrics is the gateway's counters, where the pump reports the Socket
	// Mode connection and each event it receives (SetMetrics); nil counts
	// nothing.
	metrics *Metrics
	// apiMetrics is the same counters as the Web API client's transport reads
	// them (slackAPITransport): the client is built before SetMetrics, so it
	// holds this pointer rather than the counters. nil in a test adapter.
	apiMetrics *atomic.Pointer[Metrics]
}

// SetMetrics gives the adapter the gateway's counters, so the Socket Mode
// connection's state, the last event's time, the ingress lag and the Web API
// calls are served beside them. Called once, before Run.
func (s *SlackAdapter) SetMetrics(m *Metrics) {
	s.metrics = m
	if s.apiMetrics != nil {
		s.apiMetrics.Store(m)
	}
}

// slackLinkRE matches the markdown links the relay emits, for rewriteLinks
// to turn into mrkdwn's <url|text> form; anything fancier is presentation
// polish, not this card. The URL class excludes `|`: Slack splits the
// generated <url|text> at its first pipe, so a crafted link whose URL carried
// one would render as a link to a truncated target under display text of the
// URL's own choosing. `<` and `>` are already escaped before this runs
// (toMrkdwn), so the pipe is the one character left to refuse; it is not
// legal in a URL unencoded, so refusing it costs nothing real. The class
// admits one level of balanced parentheses, which CommonMark admits in a
// destination and documentation URLs carry (`.../wiki/Foo_(bar)`); ending at
// the first `)` made those a link to a 404 with a stray `)` after it.
var slackLinkRE = regexp.MustCompile(`\[([^\]\n]+)\]\((https?://(?:[^()\s|]|\([^()\s|]*\))+)\)`)

// slackConversationID is the backend-qualified session key. A channel is
// not a session; a thread in it is — and Slack threads are implicit
// (replying with thread_ts creates one), so a channel mention binds the
// session to the mention message's own ts as thread root, with no
// thread-creation failure mode to handle. A DM is keyed the same way under
// its own prefix, slack:dm/{channel}/{thread_ts}, so a top-level DM roots a
// thread on its own ts exactly as a channel mention does; an empty threadTS
// gives the thread-less DM key, which posts top-level (OpenDirect, and
// records from before DMs threaded).
func slackConversationID(channelType, channel, threadTS string) string {
	if channelType == slackChannelTypeIM {
		if threadTS == "" {
			return slackDMPrefix + channel
		}
		return slackDMPrefix + channel + "/" + threadTS
	}
	return "slack:" + channel + "/" + threadTS
}

// slackIsDM reports a DM conversation key, threaded or not.
func slackIsDM(conversation string) bool {
	return strings.HasPrefix(conversation, slackDMPrefix)
}

// slackChannelThread inverts slackConversationID for the adapter's own use;
// threadTS is "" for the thread-less DM key, the one form that posts
// top-level.
func slackChannelThread(conversation string) (channel, threadTS string, ok bool) {
	if dm, found := strings.CutPrefix(conversation, slackDMPrefix); found {
		channel, threadTS, threaded := strings.Cut(dm, "/")
		if channel == "" || (threaded && (threadTS == "" || strings.Contains(threadTS, "/"))) {
			return "", "", false
		}
		return channel, threadTS, true
	}
	rest, found := strings.CutPrefix(conversation, "slack:")
	if !found {
		return "", "", false
	}
	channel, threadTS, found = strings.Cut(rest, "/")
	if !found || channel == "" || threadTS == "" {
		return "", "", false
	}
	return channel, threadTS, true
}

// toMrkdwn rewrites the line-level markdown Slack cannot show (headings,
// rules, list markers, tables: rewriteSlackBlocks), escapes Slack's control
// characters, then translates the two inline markdown forms the relay emits
// (bold pairs, links) into mrkdwn. Escaping first, over the whole text, so
// the only < and > on the wire are the ones our own deterministic link
// translation writes or keeps (below), and so a prompt-injected <!channel>
// inside a code span is as inert as one in prose; the two translations then
// leave code spans as written, since the task's result is executor output of
// arbitrary shape and a `**kwargs` or a `**/*.yaml` in it is the answer, not
// bold. The rules are the ones markdown.go holds for both chat surfaces.
// Narrow on purpose: full markdown fidelity is presentation polish, and the
// legacy Hermes path's converter is not this code path's to reuse.
//
// One <url|text> the executor wrote is not escaped: a closed one, in prose,
// whose URL is http(s) with no whitespace, angle bracket or pipe and whose
// text does not name another host (keepChatLinks), which is the link
// rewriteLinks would have written from [text](url), refused on the same
// label-host ground. Its URL and text are escaped as the rest of the text is,
// and only its own angle brackets stay live. Its URL must start with
// http(s)://, so a <!channel>, <@U…> or <#C…> is never one, and its text
// admits no angle bracket, so none rides out inside it.
func toMrkdwn(text string) string {
	return rewriteMarkdown(keepChatLinks(rewriteSlackBlocks(text), slackEscaper.Replace, func(dest, label string) string {
		return chatLinkOpen + slackEscaper.Replace(dest) + chatLinkSep + slackEscaper.Replace(label) + chatLinkClose
	}), slackLinkRE)
}

var (
	_ Adapter                  = (*SlackAdapter)(nil)
	_ TaskObserver             = (*SlackAdapter)(nil)
	_ SessionLookupSink        = (*SlackAdapter)(nil)
	_ MarkObserver             = (*SlackAdapter)(nil)
	_ StatusShower             = (*SlackAdapter)(nil)
	_ VerifiedObserver         = (*SlackAdapter)(nil)
	_ ShortcutVerifiedObserver = (*SlackAdapter)(nil)
)

// SetSessionLookup receives the gateway's session registry as a read, and
// the idle TTL the read is bounded by (SessionLookupSink). isSessionThread
// consults the lookup on a cache miss, so a thread the gateway started a
// task in survives a restart of this process and an eviction from the
// cache, and again when a cached true has expired, so a thread whose
// session has gone idle stops carrying every message on the same bound the
// registry answers by -- the one it hands back with each positive answer.
func (s *SlackAdapter) SetSessionLookup(lookup SessionLookup, idleTTL time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.sessions = lookup
	s.sessionTTL = idleTTL
}

// TaskStarted is the TaskObserver half the Slack adapter wants: a task
// starting in a thread is what makes that thread a session thread. It is the
// gateway's word, after it verified the sender and minted the session, and
// it is the only word: a channel ask's own thread becomes a session thread
// here when the gateway starts the task, the same as a thread someone else
// rooted, and a mention on its own -- a channel mention from an unverified
// sender, a bare "<@bot>" from anyone -- records nothing. A DM needs no
// record, threaded or not: a DM carries every message, so its threads never
// consult the cache. Called on the conversation's inbox worker under the
// session lock (TaskObserver): record and return.
//
// It also opens the thread's Agent Session, a DM thread's included:
// processing from here until the chain ends and its card work settles
// (slack_sessions.go). And when the task is a verified shortcut's, it posts
// the line naming who asked, before anything of the task's can post
// (creditShortcut): the one post this observer makes, under the session lock
// like the placeholder startTask posts right after it on a backend without
// Agent Sessions.
func (s *SlackAdapter) TaskStarted(conversation, _ string) {
	s.updateSession(conversation, func(st *slackSession) { st.running = true })
	// After the mark below: the credit is a Slack round trip, and a reply
	// typed in the thread meanwhile must find the thread a session thread.
	defer s.creditShortcut(conversation)
	channel, threadTS, ok := slackChannelThread(conversation)
	if !ok || threadTS == "" || slackIsDM(conversation) {
		return
	}
	s.markSessionThread(channel+"/"+threadTS, true)
}

// startedExpiry is the bound on a true the adapter writes on its own word
// (TaskStarted): sessionTTL from now. A zero TTL is the embedder that offers
// no lookup either, and there such a true never expires -- there is nothing
// to re-ask -- so its expiry is the zero time.
func (s *SlackAdapter) startedExpiry() time.Time {
	if s.sessionTTL <= 0 {
		return time.Time{}
	}
	return s.now().Add(s.sessionTTL)
}

// TaskTerminal ends the running half of the thread's Agent Session: it is
// called for the chain's end only (observedAs), and the session then holds
// processing while the chain's mark says card work is still open, suspended
// while it waits on the user, and closes otherwise (slackSession.wanted).
// TaskAccepted holds processing like TaskStarted; CancelPublished is not the
// Slack adapter's business: a human reads the thread. A thread stays a session thread past
// its task's end for as long as the session has been active within the idle
// TTL, and the relay stamps the task's end as activity, so that window
// starts at the answer. What TaskTerminal does here is expire the cached
// positive: while the task ran the entry's bound was a re-ask cadence
// (hasSession hands back now+TTL for a running task, since it cannot know
// when the task will end), and the moment it ends the next unmentioned
// reply must re-ask and take the registry's real bound, LastActivity+TTL,
// rather than ride the stale cadence past it. Nothing is unmarked; the
// re-ask decides. Called on the relay queue under the session lock: record
// and return.
func (s *SlackAdapter) TaskTerminal(conversation, _ string, _ lib.TaskState, _ TerminalSource, _ string) {
	s.updateSession(conversation, func(st *slackSession) { st.running = false })
	channel, threadTS, ok := slackChannelThread(conversation)
	if !ok || threadTS == "" || slackIsDM(conversation) {
		return
	}
	s.expireMark(channel + "/" + threadTS)
}

// expireMark makes a cached positive due for a re-ask on the next reply. It
// changes no answer by itself: an entry that is not a positive is left
// alone, and a positive keeps answering true until the re-ask says
// otherwise.
func (s *SlackAdapter) expireMark(key string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	// With no lookup wired there is nothing to re-ask, and the contract for
	// that embedder (see sessions and startedExpiry) is that a true never
	// expires; making it due would turn the next reply into a drop.
	if s.sessions == nil || s.sessionTTL <= 0 {
		return
	}
	if s.sessionThreads[key] {
		s.sessionExpiresAt[key] = s.now()
	}
}

// ShowsTaskStatus is the StatusShower answer: with Agent Sessions wired the
// thread's Working… status, the ask's reaction and the plan rows are the
// task's status, so the relay posts no rolling line, except for a child
// delegated to an AgentProfile (childKeepsLine, #6532). An adapter built
// without them (a test that fakes no sessions API) keeps the line, and so
// does a conversation with no thread (a legacy top-level DM key), which
// gets no Agent Session.
func (s *SlackAdapter) ShowsTaskStatus(conversation string) bool {
	_, thread, ok := slackChannelThread(conversation)
	return s.sessionsAPI != nil && ok && thread != ""
}

func (s *SlackAdapter) TaskAccepted(conversation, _ string) {
	s.updateSession(conversation, func(st *slackSession) { st.running = true })
}

func (s *SlackAdapter) CancelPublished(string, string) {}

// NewSlackAdapter builds the Socket Mode client pair. The bot token drives
// the Web API and the app token the outbound websocket — the two refs the
// existing SlackSpec already carries, and everything Socket Mode needs.
func NewSlackAdapter(botToken, appToken string, log *slog.Logger) (*SlackAdapter, error) {
	return NewSlackAdapterWithAPIURL(botToken, appToken, "", log)
}

// NewSlackAdapterWithAPIURL is NewSlackAdapter with an optional Slack Web API
// base URL override (Config.SlackAPIURL) for dev and test emulators such as
// tests/mocks/slack. Empty apiURL uses slack.APIURL.
func NewSlackAdapterWithAPIURL(botToken, appToken, apiURL string, log *slog.Logger) (*SlackAdapter, error) {
	if !strings.HasPrefix(botToken, slackBotTokenPrefix) || !strings.HasPrefix(appToken, slackAppTokenPrefix) {
		return nil, fmt.Errorf("slack tokens look wrong: bot tokens start %s, app tokens %s", slackBotTokenPrefix, slackAppTokenPrefix)
	}
	var extra []slack.Option
	if apiURL != "" {
		if !strings.HasSuffix(apiURL, slackAPIURLPathSuffix) {
			apiURL += slackAPIURLPathSuffix
		}
		extra = append(extra, slack.OptionAPIURL(apiURL))
		if log != nil {
			log.Warn("slack: using custom Slack API URL; this belongs on dev and test installs only", "apiURL", apiURL)
		}
	}
	adapter := newSlackAdapter(botToken, appToken, log, extra...)
	if apiURL != "" {
		if sc, ok := adapter.sessionsAPI.(slackSessionsClient); ok {
			sc.apiURL = apiURL
			adapter.sessionsAPI = sc
		}
	}
	return adapter, nil
}

// newSlackAdapter is NewSlackAdapter past the token check. The extra options
// are applied after the adapter's own, so a test can point the client at a
// stub server; production passes none.
func newSlackAdapter(botToken, appToken string, log *slog.Logger, extra ...slack.Option) *SlackAdapter {
	// The bounded client goes LAST so nothing in extra can displace it:
	// slack-go applies options in order, and a later OptionHTTPClient would
	// silently put the unbounded default back under every Post and Edit.
	apiMetrics := &atomic.Pointer[Metrics]{}
	opts := append([]slack.Option{slack.OptionAppLevelToken(appToken)}, extra...)
	opts = append(opts, slack.OptionHTTPClient(slackObservedHTTPClient(apiMetrics)))
	api := slack.New(botToken, opts...)
	return &SlackAdapter{
		apiMetrics:       apiMetrics,
		api:              api,
		sm:               socketmode.New(api),
		log:              log,
		sessionThreads:   map[string]bool{},
		sessionExpiresAt: map[string]time.Time{},
		seen:             map[string]bool{},
		now:              time.Now,
		sessionsAPI:      slackSessionsClient{token: botToken, apiURL: slack.APIURL, http: slackObservedHTTPClient(apiMetrics)},
		feedbackAPI:      api,
	}
}

// Run resolves the bot's own identity, consumes Socket Mode events, and
// holds the websocket open until ctx is done. It does not return until the
// event pump it starts has exited, so a caller that has seen Run return
// knows no handler call is still in flight.
//
// That guarantee covers the handler INVOCATION and nothing downstream of it.
// The gateway's handler is keyedQueue.enqueue, which appends under a mutex
// and returns, leaving a "go q.run(key)" worker to do the actual task
// dispatch and Web API writes; and Gateway.Run returns this Run's error
// directly (gateway.go) without waiting on those workers, on reapLoop or on
// sweepLoop. So "Run returned" means the pump is finished — not that the
// gateway is.
func (s *SlackAdapter) Run(ctx context.Context, handler func(InboundMessage)) error {
	// Down from the start until Socket Mode says it is connected, so a
	// stalled auth.test or a first dial that keeps failing reads as down.
	// Once Run returns nothing holds the socket: ended by its caller's
	// context (a replica that lost the lease, or a shutdown), the gauges are
	// disarmed, since this replica is no longer the one to report Slack;
	// ended by a failure, they read down. Registered first so it runs last,
	// after the pump below has exited and can write no state after it.
	parent := ctx
	s.metrics.slackDown()
	defer func() {
		if parent.Err() != nil {
			s.metrics.slackStopped()
			return
		}
		s.metrics.slackDown()
	}()
	// Deferred calls run LIFO, so the order these two are REGISTERED in is
	// the reverse of the order they run in, and it matters: wg.Wait is
	// registered first so that it runs last, after cancel has told the pump
	// to stop. Registered the other way round — cancel first, Wait second —
	// Run would block in Wait on a pump whose context is still live and
	// deadlock. Everything the pump can block on inside this file is
	// ctx-bounded — the Events receive selects on ctx.Done, isSessionThread's
	// registry lookup is capped at slackSessionLookupTimeout and takes this
	// ctx, and the ack below is AckCtx rather than Ack for exactly this
	// reason — so
	// the wait is finite for any handler that is. The gateway's handler is a
	// non-blocking enqueue (keyedQueue.enqueue takes a mutex and returns);
	// an embedder passing a handler that can block forever gets a Run that
	// blocks with it, which is the honest reading of "the pump is finished".
	var wg sync.WaitGroup
	defer wg.Wait()
	// A home-channel learn or adopt in flight finishes its write before Run
	// returns, and none starts after (slack_home_channel.go).
	defer s.closeHomeLearn()

	// The pump below exits only on ctx, so derive our own: any return from
	// Run — a failed auth.test, or RunContext giving up on an invalid token
	// or an unrecoverable connection error while the parent ctx is still
	// live — must signal it rather than leak it for the process's lifetime.
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	// Under ctx, like everything else Run blocks on: this is the one call
	// made before the pump exists, and a stalled auth.test with no context
	// would hold Run — and so realMain — past SIGTERM with nothing logged,
	// until the kubelet's grace period killed the pod.
	auth, err := s.api.AuthTestContext(ctx)
	if err != nil {
		return fmt.Errorf("slack auth.test: %w", err)
	}
	s.connected(auth)
	wg.Add(1)
	go func() {
		defer wg.Done()
		// socketmode never closes Events; exiting on ctx keeps embedders and
		// the live test from leaking this goroutine past Run.
		for {
			var evt socketmode.Event
			select {
			case <-ctx.Done():
				return
			case evt = <-s.sm.Events:
			}
			// Both cases above are ready at once on a shutdown — ctx.Done is
			// closed and Events still holds up to 50 buffered envelopes — and
			// a select picks uniformly at random among its ready cases, so
			// roughly half of all cancelled pumps take the envelope anyway.
			// Re-check here, where the answer is not a coin toss. A cancelled
			// pump acks nothing and starts nothing: every envelope left in
			// the buffer stays unacked, which is the safe half of
			// at-least-once, and Slack redelivers it to whoever is still up.
			if ctx.Err() != nil {
				return
			}
			// The connection's state rides the same channel as the events,
			// in order: socketmode sends connecting before every dial, the
			// first and each one after a drop, a ping timeout or Slack's own
			// disconnect request alike, and connected once the websocket is up.
			switch evt.Type {
			case socketmode.EventTypeConnected:
				s.metrics.slackUp()
			case socketmode.EventTypeConnecting, socketmode.EventTypeConnectionError, socketmode.EventTypeInvalidAuth:
				s.metrics.slackDown()
			case socketmode.EventTypeEventsAPI, socketmode.EventTypeInteractive:
				s.metrics.slackEvent(time.Now())
			}
			if evt.Type != socketmode.EventTypeEventsAPI && evt.Type != socketmode.EventTypeInteractive {
				// Everything that is neither an EventsAPI nor an interactive
				// envelope is dropped here, unacked. socketmode's parseEvent
				// attaches a Request to all five request types it knows
				// (socketmode/socket_mode_managed_conn.go): hello and
				// disconnect carry one whose EnvelopeID is empty — acking
				// those would write a junk frame back up the socket — while
				// slash_commands carry a real, non-empty one that this
				// continue throws away: the gateway answers no slash command.
				//
				// Interactive envelopes are acked below like an event, inside
				// the three seconds Slack allows before it redelivers and
				// shows the clicker a timeout, and a click on one of the
				// choice buttons a chat message's layout carries
				// (renderSlackChat), the home-channel cards the notify route
				// lays out (the fleet audit's, the first inventory's) among
				// them, becomes a turn (slack_interactive.go). A tap on an answer's
				// feedback buttons, and the note its 👎 opens, are ratings, never
				// turns (slack_feedback.go). A click on any
				// other button (one on a message posted under today, a link)
				// is acked and changes nothing. The route's raw blocks still
				// carry none. The "ask about this" message shortcut arrives
				// the same way and becomes a turn too (slack_shortcut.go).
				continue
			}
			// Ack before parsing, not after: unacked envelopes redeliver in
			// seconds, so a payload we fail to parse would redeliver forever.
			// Per-conversation ordering is the gateway queue's job, not the
			// socket's.
			//
			// AckCtx, not Ack: Ack passes context.TODO() and hands the
			// response to a 20-deep buffered channel drained by a sender
			// goroutine that itself exits on ctx. Once that sender is gone a
			// full buffer makes Ack block forever, and with Run now waiting
			// on this goroutine that is a hung shutdown rather than a leaked
			// one. Failing the ack on a cancelled ctx is the right answer
			// anyway — the socket is going away and Slack redelivers.
			if evt.Request != nil {
				if err := s.sm.AckCtx(ctx, evt.Request.EnvelopeID, nil); err != nil {
					// DROP the turn — do not fall through and handle it.
					// That reads like throwing away a user's message and is
					// the opposite. An envelope we did not ack is one Slack
					// redelivers, and redelivery is the safe half of
					// at-least-once: the copy that comes back is either
					// suppressed by alreadySeen or handled exactly once by
					// whichever instance receives it. Handling it HERE as
					// well is what makes it unsafe — the ack fails, we start
					// or steer a task anyway, the process exits with nothing
					// acked on the wire, and Slack redelivers to the next
					// instance, whose alreadySeen map is fresh and cannot
					// suppress it. One user message, two turns. The next
					// reader will be tempted to "recover" here by handling it
					// anyway; that recovery is the bug.
					if errors.Is(err, context.Canceled) {
						// The pod is terminating with envelopes still sitting
						// in the 50-deep Events buffer — routine, and a WARN
						// on every SIGTERM is a false positive for anything
						// alerting on logs. Return rather than continue: the
						// context is now definitively done, so every envelope
						// still buffered behind this one is going to end the
						// same way, and the loop has nothing left to do but
						// exit and let Slack redeliver the lot.
						s.log.Debug("socket mode ack abandoned; shutting down", "err", err)
						return
					}
					// Anything else is a real failure to write this one ack —
					// an oversized envelope ID, say — and keeps its WARN. It
					// says nothing about the next envelope, so keep pumping;
					// one bad ack should not take the adapter down.
					s.log.Warn("socket mode ack failed", "err", err)
					continue
				}
				// A nil from AckCtx does NOT mean Slack has the ack. It means
				// the response was QUEUED: SendCtx (socketmode's
				// socket_mode_managed_conn.go) selects ctx.Done against a send
				// into the 20-deep socketModeResponses channel, and in
				// production runResponseSender keeps that channel drained, so
				// there is always room and both cases are ready the moment ctx
				// is cancelled — uniformly at random again. Measured directly
				// against this version of the library: 537 of 1000 AckCtx
				// calls on an already-cancelled context with an empty buffer
				// returned nil. Meanwhile runResponseSender's own select has
				// the same shape and exits on ctx.Done WITHOUT flushing what
				// is queued. So a nil here on a dead context means the ack is
				// sitting in a buffer nobody will drain; handling the turn now
				// produces exactly the duplicate the error branch above exists
				// to prevent.
				//
				// The trade, stated here rather than left to be discovered:
				// if the sender goroutine won its own race and got the ack
				// onto the wire in the nanoseconds before this check, Slack
				// has it, will not redeliver, and we have just dropped that
				// turn on the floor. Landing in that window takes a completed
				// websocket write; the duplicate it replaces happens on
				// roughly half of all shutdowns. A dropped turn costs the user
				// a re-ask. A duplicate turn is two agent sessions doing real
				// work against the same cluster. Take the drop.
				//
				// And it is a smaller loss than it looks: Gateway.Run returns
				// this Run's error without waiting on the "go q.run(key)"
				// queue workers (gateway.go), so a turn started here on the
				// way out would likely be executed only partway anyway.
				// Declining to start new work during shutdown is the honest
				// answer regardless of the ack.
				if ctx.Err() != nil {
					s.log.Debug("socket mode ack queued but not flushed; dropping the turn",
						"envelopeID", evt.Request.EnvelopeID)
					return
				}
			}
			if evt.Type == socketmode.EventTypeInteractive {
				if evt.Request == nil {
					continue
				}
				if payload := evt.Request.Payload; slackIsShortcut(payload) {
					// The message shortcut reads from Slack before it has a
					// turn to hand over, so it runs off the pump; wg holds Run
					// until it is done, and every read it makes is under ctx.
					wg.Add(1)
					go func() {
						defer wg.Done()
						s.shortcut(ctx, payload, handler)
					}()
				} else if msg, ok := s.interactive(payload); ok {
					handler(msg)
				}
				continue
			}
			e, ok := evt.Data.(slackevents.EventsAPIEvent)
			if !ok {
				continue
			}
			if e.Type != slackevents.CallbackEvent {
				continue
			}
			switch inner := e.InnerEvent.Data.(type) {
			case *slackevents.MessageEvent:
				// The arrival is taken before the filter, which may read from
				// Slack; the lag is observed only for a message that becomes a
				// turn, so the bot's own posts and edits, and a redelivery the
				// dedupe drops, stay out of it. event_ts is when Slack raised
				// the event, which for an edit is the edit and not the
				// original message's ts.
				arrived := time.Now()
				eventTS := inner.EventTimeStamp
				if eventTS == "" {
					eventTS = inner.TimeStamp
				}
				var parent string
				if evt.Request != nil {
					parent = slackParentUserID(evt.Request.Payload)
				}
				if msg, ok := s.inboundEvent(ctx, inner, parent); ok {
					s.metrics.slackIngress(arrived, eventTS)
					msg.ArrivedAt = arrived
					// Recorded before the handoff, so the gateway's word on
					// the sender always finds it (InboundVerified).
					s.notePending(msg)
					s.noteHomeCandidate(msg, inner)
					msg.Answer = s.answersOpenQuestion(msg)
					handler(msg)
				}
			case *slackevents.AgentSessionStoppedEvent:
				// Not notePending: a Stop is no message, so there is
				// nothing to draw a mark or a refusal on.
				if msg, ok := s.inboundStop(inner); ok {
					handler(msg)
				}
			case *slackevents.AssistantThreadStartedEvent:
				s.suggestPrompts(inner)
			case *slackevents.AppHomeOpenedEvent:
				s.suggestPrompts(inner)
				s.homeOpened(inner)
			}
		}
	}()
	return s.sm.RunContext(ctx)
}

// Post writes into the conversation — into its thread for a channel session
// and a DM session alike, top-level for the thread-less DM key — and returns
// the message ts the rolling line edits.
func (s *SlackAdapter) Post(conversation, text string) (string, error) {
	channel, threadTS, ok := slackChannelThread(conversation)
	if !ok {
		return "", fmt.Errorf("malformed conversation id %q", conversation)
	}
	// No unfurls: an answer cites console and documentation links, and each
	// unfurled into a preview card (a console link previews as the Google
	// sign-in page), three or four under every answer.
	opts := []slack.MsgOption{
		slack.MsgOptionText(toMrkdwn(text), false),
		slack.MsgOptionDisableLinkUnfurl(),
		slack.MsgOptionDisableMediaUnfurl(),
	}
	if threadTS != "" {
		opts = append(opts, slack.MsgOptionTS(threadTS))
	}
	_, ts, err := s.api.PostMessage(channel, opts...)
	return ts, err
}

// PostNotify writes text into channel, top-level when thread is empty or as a
// reply on thread (a thread root's ts), and returns the posted message's ts
// and the thread it landed in: the given one, or the new message's own ts,
// which is the root a later notify replies on. It is Post for a caller with
// no conversation key (the chat.notify route, notify.go); it refuses a channel
// that is not a C/G channel id, and the Notifier is what keeps it to home.
func (s *SlackAdapter) PostNotify(channel, thread, text string) (message, landed string, err error) {
	if !slackIsHomeChannelID(channel) {
		return "", "", fmt.Errorf("slack: not a channel id: %q", channel)
	}
	// No link or media previews: an alert's console links would each unfurl
	// into a card (Post makes the same choice, #2820).
	opts := []slack.MsgOption{slack.MsgOptionText(toMrkdwn(text), false),
		slack.MsgOptionDisableLinkUnfurl(), slack.MsgOptionDisableMediaUnfurl()}
	if thread != "" {
		opts = append(opts, slack.MsgOptionTS(thread))
	}
	_, ts, err := s.api.PostMessage(channel, opts...)
	if err != nil {
		return "", "", err
	}
	if thread == "" {
		thread = ts
	}
	return ts, thread, nil
}

// PostNotifyBlocks is PostNotify for a Block Kit message: blocks as given,
// text as the notification and fallback. The blocks are decoded into
// slack-go's types to be sent; one it does not know travels as Slack wrote
// it, and Slack's own refusal (invalid_blocks) comes back as the error. A
// post marked for rating (feedback, a post the agent made on its own) ends
// with the rating controls when the blocks leave room for them.
func (s *SlackAdapter) PostNotifyBlocks(channel, thread, text string, raw json.RawMessage, feedback string) (message, landed string, err error) {
	if !slackIsHomeChannelID(channel) {
		return "", "", fmt.Errorf("slack: not a channel id: %q", channel)
	}
	if s.rates(OutMessage{Feedback: feedback}) {
		// Blocks that do not decode with the controls added post as they
		// came, and so does a report Slack refuses with them: the rating
		// must not cost the report its post.
		var probe slack.Blocks
		if rated, err := slackWithFeedbackBlock(raw, feedback); err == nil && json.Unmarshal(rated, &probe) == nil {
			message, landed, err = s.postNotifyBlocks(channel, thread, text, rated)
			if !errors.Is(slackLayoutError(err), ErrLayoutRefused) {
				return message, landed, err
			}
			s.log.Warn("slack: a rated Block Kit home post was refused; posting it without the rating controls", "channel", channel, "err", err)
		}
	}
	return s.postNotifyBlocks(channel, thread, text, raw)
}

// postNotifyBlocks is one PostNotifyBlocks attempt with raw as the blocks.
func (s *SlackAdapter) postNotifyBlocks(channel, thread, text string, raw json.RawMessage) (message, landed string, err error) {
	var blocks slack.Blocks
	if err := json.Unmarshal(raw, &blocks); err != nil {
		return "", "", fmt.Errorf("slack: blocks: %w", err)
	}
	opts := []slack.MsgOption{slack.MsgOptionText(toMrkdwn(text), false), slack.MsgOptionBlocks(blocks.BlockSet...),
		slack.MsgOptionDisableLinkUnfurl(), slack.MsgOptionDisableMediaUnfurl()}
	if thread != "" {
		opts = append(opts, slack.MsgOptionTS(thread))
	}
	_, ts, err := s.api.PostMessage(channel, opts...)
	if err != nil {
		return "", "", err
	}
	if thread == "" {
		thread = ts
	}
	return ts, thread, nil
}

// PostNotifyMessage is PostNotify for a message value: a chat message laid
// out as Block Kit (renderSlackChat), its text as the notification and
// fallback, link and media previews off. A post marked for rating
// (m.Feedback, a post the agent made on its own) ends with the rating
// controls, under its action buttons, laid out or as text alone. A layout the
// renderer will not send, or that Slack refuses, is an error wrapped in
// ErrLayoutRefused and nothing is posted; the Notifier posts the text instead.
func (s *SlackAdapter) PostNotifyMessage(channel, thread string, m OutMessage) (message, landed string, err error) {
	if !slackIsHomeChannelID(channel) {
		return "", "", fmt.Errorf("slack: not a channel id: %q", channel)
	}
	if !s.rates(m) {
		m.Feedback = ""
	}
	message, landed, err = s.postNotifyMessage(channel, thread, m)
	if m.Feedback != "" && errors.Is(err, ErrLayoutRefused) {
		// The rating controls must not cost the post its layout (a drift
		// alert's own buttons): the same message once more without them.
		s.log.Warn("slack: a rated home post was refused; posting it without the rating controls", "channel", channel, "err", err)
		m.Feedback = ""
		message, landed, err = s.postNotifyMessage(channel, thread, m)
	}
	return message, landed, err
}

// postNotifyMessage is one PostNotifyMessage attempt, with the rating
// controls when m is marked for rating.
func (s *SlackAdapter) postNotifyMessage(channel, thread string, m OutMessage) (message, landed string, err error) {
	var opts []slack.MsgOption
	if m.Feedback != "" {
		opts, err = slackRatedOptions(m)
	} else {
		opts, err = slackMessageOptions(m)
	}
	if err != nil {
		return "", "", err
	}
	opts = append(opts, slack.MsgOptionDisableLinkUnfurl(), slack.MsgOptionDisableMediaUnfurl())
	if thread != "" {
		opts = append(opts, slack.MsgOptionTS(thread))
	}
	_, ts, err := s.api.PostMessage(channel, opts...)
	if err != nil {
		return "", "", slackLayoutError(err)
	}
	if thread == "" {
		thread = ts
	}
	// A home card with choices is its thread's open question, as a
	// conversation's is, so a typed answer in the thread settles it and a
	// later click on it is dropped.
	s.trackQuestion(slackConversationID(slackChannelTypeChannel, channel, thread), ts, m)
	return ts, thread, nil
}

// EditNotifyMessage is EditMessage for the chat.notify route's home posts
// (notifyChatEditor): the message ts on channel's thread, edited in place,
// its question tracked under the thread's key as PostNotifyMessage tracks it.
func (s *SlackAdapter) EditNotifyMessage(channel, thread, messageID string, m OutMessage) error {
	if !slackIsHomeChannelID(channel) {
		return fmt.Errorf("slack: not a channel id: %q", channel)
	}
	return s.EditMessage(slackConversationID(slackChannelTypeChannel, channel, thread), messageID, m)
}

// slackIsHomeChannelID is lib.SlackIsHomeChannelID, the shape a schedule
// destination is held to as well, by this gateway and by the Hermes bridge: a public ("C...") or
// private ("G...") channel id. A DM ("D...") is not a home channel.
func slackIsHomeChannelID(id string) bool { return lib.SlackIsHomeChannelID(id) }

// slackIsTS reports a Slack message ts: digits, one dot, digits.
func slackIsTS(ts string) bool {
	secs, frac, ok := strings.Cut(ts, ".")
	return ok && allDigits(secs) && allDigits(frac)
}

func allDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// Edit replaces a previously posted message — the rolling progress line.
func (s *SlackAdapter) Edit(conversation, messageID, text string) error {
	channel, _, ok := slackChannelThread(conversation)
	if !ok {
		return fmt.Errorf("malformed conversation id %q", conversation)
	}
	// The whole message, blocks and side bar cleared: the rolling line may
	// have been laid out by EditMessage before, in this process or one a
	// restart replaced, and chat.update keeps whatever it is not sent.
	opts, _ := slackMessageOptions(OutMessage{Text: text})
	_, _, _, err := s.api.UpdateMessage(channel, messageID, opts...)
	return err
}

// PostMessage posts a message value: a chat message laid out as Block Kit
// (renderSlackChat) with the text, as mrkdwn, as its notification and
// fallback, into the conversation's thread as Post does, link and media
// previews off (its links are buttons). Without a chat message it is Post,
// unless it is an answer drawn with rating controls (slack_feedback.go).
// A chat message the renderer will not send, or that Slack refuses, is an
// error and nothing is posted; the gateway posts the text instead.
func (s *SlackAdapter) PostMessage(conversation string, m OutMessage) (string, error) {
	rated := s.rates(m)
	if m.Chat == nil && !rated {
		return s.Post(conversation, m.Text)
	}
	channel, threadTS, ok := slackChannelThread(conversation)
	if !ok {
		return "", fmt.Errorf("malformed conversation id %q", conversation)
	}
	var opts []slack.MsgOption
	var err error
	if rated {
		opts, err = slackRatedOptions(m)
	} else {
		opts, err = slackMessageOptions(m)
	}
	if err != nil {
		return "", err
	}
	opts = append(opts, slack.MsgOptionDisableLinkUnfurl(), slack.MsgOptionDisableMediaUnfurl())
	if threadTS != "" {
		opts = append(opts, slack.MsgOptionTS(threadTS))
	}
	_, ts, err := s.api.PostMessage(channel, opts...)
	if err == nil {
		s.trackQuestion(conversation, ts, m)
	}
	return ts, slackLayoutError(err)
}

// slackLayoutRefusals are the chat.postMessage and chat.update errors that
// refuse what a message carries rather than the call itself.
var slackLayoutRefusals = map[string]bool{
	"invalid_blocks": true, "invalid_blocks_format": true, "invalid_attachments": true,
	"msg_too_long": true, "too_many_attachments": true, "no_text": true,
}

// slackGoneErrors are the chat.update errors that say the message cannot be
// edited at all.
var slackGoneErrors = map[string]bool{
	"message_not_found": true, "cant_update_message": true, "edit_window_closed": true, "channel_not_found": true,
}

// slackLayoutError wraps Slack's refusal of a layout in ErrLayoutRefused, and
// its answer that the message cannot be edited in ErrMessageGone, and leaves
// any other error (a rate limit, an outage) as it is.
func slackLayoutError(err error) error {
	var resp slack.SlackErrorResponse
	switch {
	case !errors.As(err, &resp):
		return err
	case slackLayoutRefusals[resp.Err]:
		return fmt.Errorf("%w: %w", ErrLayoutRefused, err)
	case slackGoneErrors[resp.Err]:
		return fmt.Errorf("%w: %w", ErrMessageGone, err)
	}
	return err
}

// EditMessage replaces a posted message with a message value. Without a chat
// message the text replaces the layout too: the blocks and the side bar are
// sent empty, since chat.update keeps whatever it is not sent. A message
// marked for rating (m.Feedback: a home alert its triage rewrites) keeps its
// rating controls as the last block.
func (s *SlackAdapter) EditMessage(conversation, messageID string, m OutMessage) error {
	channel, _, ok := slackChannelThread(conversation)
	if !ok {
		return fmt.Errorf("malformed conversation id %q", conversation)
	}
	if !s.rates(m) {
		m.Feedback = ""
	}
	err := s.editMessage(channel, conversation, messageID, m)
	if m.Feedback != "" && errors.Is(err, ErrLayoutRefused) {
		// The rating controls must not cost the edit its layout, or the
		// keyed edit its message: the same edit once more without them.
		s.log.Warn("slack: a rated edit was refused; editing without the rating controls", "channel", channel, "err", err)
		m.Feedback = ""
		err = s.editMessage(channel, conversation, messageID, m)
	}
	return err
}

// editMessage is one EditMessage attempt, with the rating controls when m
// is marked for rating.
func (s *SlackAdapter) editMessage(channel, conversation, messageID string, m OutMessage) error {
	var opts []slack.MsgOption
	var err error
	if m.Feedback != "" {
		opts, err = slackRatedOptions(m)
		if m.Chat == nil {
			// The side bar a laid-out version had is cleared, as
			// slackMessageOptions clears it for text.
			opts = append(opts, slack.MsgOptionAttachments([]slack.Attachment{}...))
		}
	} else {
		opts, err = slackMessageOptions(m)
	}
	if line := s.answeredLine(channel, messageID); line != "" && (m.Chat == nil || !asksQuestion(m.Chat.Choices)) &&
		!chatmsg.MessageGatewayOwned(m.Chat) {
		// An answered question edited again without its choices (the card
		// settling it on the notify route, laid out or as text) keeps the
		// line that names who answered.
		opts, err = slackAnsweredOptions(m, line)
	}
	if err != nil {
		return err
	}
	_, _, _, err = s.api.UpdateMessage(channel, messageID, opts...)
	if err == nil {
		s.trackQuestion(conversation, messageID, m)
	}
	return slackLayoutError(err)
}

// slackMessageOptions is a message value as chat.postMessage and
// chat.update options: the text as mrkdwn, and the chat message's layout, or
// no blocks and no side bar when there is none.
func slackMessageOptions(m OutMessage) ([]slack.MsgOption, error) {
	text := toMrkdwn(m.Text)
	if m.Chat == nil {
		return []slack.MsgOption{slack.MsgOptionText(text, false), slack.MsgOptionBlocks(),
			slack.MsgOptionAttachments([]slack.Attachment{}...)}, nil
	}
	if utf8.RuneCountInString(text) > slackChatTextMax {
		return nil, fmt.Errorf("%w: %w", ErrLayoutRefused, errSlackChatTooLarge)
	}
	layout, err := renderSlackChat(m.Chat, text)
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrLayoutRefused, err)
	}
	return slackChatOptions(layout, text)
}

// Roster is the channel's membership. Slack has no per-thread membership,
// and anyone in the channel can read the thread, so the channel roster IS
// the "who could have read this" the audience snapshot exists to answer.
// One page; a channel past it is incomplete rather than paged.
func (s *SlackAdapter) Roster(conversation string) ([]string, bool, error) {
	channel, _, ok := slackChannelThread(conversation)
	if !ok {
		return nil, false, fmt.Errorf("malformed conversation id %q", conversation)
	}
	members, next, err := s.api.GetUsersInConversation(&slack.GetUsersInConversationParameters{
		ChannelID: channel, Limit: slackRosterPage,
	})
	if err != nil {
		return nil, false, err
	}
	return members, next == "", nil
}

// OpenDirect returns the DM conversation for a user — the DM-switch
// primitive. Shipped, unused: everything posts to the room it came from
// until the classifier exists. The key is the thread-less DM form, so a
// post to it is a new top-level message, which is what a message the user
// did not ask for should be; a reply the user types under it roots its own
// conversation.
func (s *SlackAdapter) OpenDirect(userID string) (string, error) {
	ch, _, _, err := s.api.OpenConversation(&slack.OpenConversationParameters{
		Users: []string{userID}, ReturnIM: true,
	})
	if err != nil {
		return "", err
	}
	return slackDMPrefix + ch.ID, nil
}

// slackMentionsBot reports whether text mentions the bot user. Slack encodes
// mentions as <@U123> or <@U123|display>; requiring the closing form keeps a
// longer id sharing the prefix (<@U123X>) from matching.
func slackMentionsBot(text, botID string) bool {
	marker := "<@" + botID
	for {
		i := strings.Index(text, marker)
		if i < 0 {
			return false
		}
		rest := text[i+len(marker):]
		if strings.HasPrefix(rest, ">") || strings.HasPrefix(rest, "|") {
			return true
		}
		text = text[i+1:]
	}
}

// stripSlackMention removes every mention of the bot (both encoded forms)
// and trims the remainder — the task text is the ask, not the addressing.
func stripSlackMention(text, botID string) string {
	marker := "<@" + botID
	var b strings.Builder
	for {
		i := strings.Index(text, marker)
		if i < 0 {
			break
		}
		rest := text[i+len(marker):]
		switch {
		case strings.HasPrefix(rest, ">"):
			b.WriteString(text[:i])
			text = rest[1:]
		case strings.HasPrefix(rest, "|"):
			j := strings.Index(rest, ">")
			if j < 0 {
				b.WriteString(text[:i+len(marker)])
				text = rest
				continue
			}
			b.WriteString(text[:i])
			text = rest[j+1:]
		default:
			// A longer id sharing the prefix; keep it and move past.
			b.WriteString(text[:i+len(marker)])
			text = rest
		}
	}
	b.WriteString(text)
	return strings.TrimSpace(b.String())
}

// alreadySeen records and reports (channel, ts) pairs — Socket Mode is
// at-least-once, and a redelivered ask must not become a steer.
func (s *SlackAdapter) alreadySeen(key string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.seen[key] {
		return true
	}
	s.seen[key] = true
	s.seenOrder = append(s.seenOrder, key)
	if len(s.seenOrder) > slackSeenCap {
		delete(s.seen, s.seenOrder[0])
		s.seenOrder = s.seenOrder[1:]
	}
	return false
}

// isSessionThread reports whether a thread carries every message: from the
// cache when a task started in it (TaskStarted records that) or when an
// earlier miss answered; otherwise from the gateway's session registry,
// which is the source of truth for the threads the gateway has started a
// task in. The lookup runs on the event pump's goroutine, under
// slackSessionLookupTimeout as well as ctx. A failure — the timeout
// included — reports false without caching: dropping is safe (the user can
// @mention), and the next reply asks again. With no lookup wired (an
// embedder that offers none) a miss is a false; there is nothing to ask.
//
// Nothing about a session thread is derived from the root message, and that
// is deliberate. (A reply under the bot's own post is a separate rule,
// decided in inboundEvent from the root's author, and it makes no session
// thread either.) The
// root can say that someone mentioned the bot; it cannot say that the
// gateway verified them and started a task, and only the latter makes a
// session thread. So a channel ask's own thread becomes a session thread
// when the gateway starts the task there — TaskStarted, the same as any
// other thread — and a channel mention from a sender the principal map
// refuses roots nothing.
//
// Nor is a session thread one forever. It stays one while its session is
// active or has been active within the idle TTL, and past that it needs a
// fresh mention. A cached true carries the moment it expires
// (sessionExpiresAt), and from then on the entry is treated as expired: the
// registry is asked again, and its answer -- true when a task is running
// there or the session has had a turn inside the TTL, false otherwise --
// overwrites the entry whichever way it goes. That is the one path a true
// is downgraded on, and it is deliberate: the registry's false here is not
// a stale read racing a TaskStarted, it is the gateway's word that the
// session went idle. A positive answer carries the registry's own bound
// (SessionLookup's until: the last activity plus the TTL, or a TTL from
// now for a task still running), and the entry expires on THAT, not on a
// TTL from the adapter's clock -- the message that made it ask may be one
// the gateway refused, which moves no activity, and a cache stamped from
// its own clock would then hold a true the registry had already withdrawn.
// So the cache and the source agree to the instant; the session record
// itself is not the bound, since it outlives the reap, and nothing here
// reads it as one. A thread the registry still holds is asked about once
// per bound, not once per reply. A lookup that fails on an expired entry
// leaves it as it was, reports false and does not cache, like a failed
// miss.
//
// A false cached here is not permanent, and must not be. TaskStarted for the
// same thread calls markSessionThread(key, true), which overwrites it, so a
// thread that becomes a session mid-conversation stops dropping its
// unmentioned messages from that task on. Without the overwrite the negative
// entry would outlive — and silence — the very session it was cached before.
// The reverse overwrite is refused for a true that has not expired
// (markSessionThread never downgrades).
//
// One stated limit: an unmentioned reply that reaches the pump after the
// ask that starts the task was enqueued but before its worker's TaskStarted
// finds no task in the registry, and is discarded. That window is about one
// Slack round trip (the worker's Roster read), it costs that one message and
// nothing after it, and closing it would mean not caching a false at all,
// which is a registry read per unmentioned reply in every busy thread the
// bot is not in.
func (s *SlackAdapter) isSessionThread(ctx context.Context, channel, threadTS string) bool {
	key := channel + "/" + threadTS
	s.mu.Lock()
	expired := false
	if v, ok := s.sessionThreads[key]; ok {
		if !v || !s.markExpiredLocked(key) {
			s.mu.Unlock()
			return v
		}
		// A true past the TTL: not an answer any more. Fall through to the
		// registry, and let its answer replace the entry either way.
		expired = true
	}
	lookup := s.sessions
	s.mu.Unlock()
	if lookup == nil {
		return false
	}
	ctx, cancel := context.WithTimeout(ctx, slackSessionLookupTimeout)
	defer cancel()
	held, until, err := lookup(ctx, slackConversationID("channel", channel, threadTS))
	if err != nil {
		// Not cached: an error is an unknown, not an answer, and a false
		// cached here would silence a thread whose task is already running
		// — its TaskStarted has been and gone — until the entry was evicted.
		// Canceled, and only Canceled, is demoted: that is the pod going
		// away mid-read on shutdown, not an operational problem.
		// Deliberately NOT DeadlineExceeded — at this site that means
		// slackSessionLookupTimeout genuinely expired on a slow registry
		// read, which cost a user their reply and is the signal worth
		// alerting on.
		if errors.Is(err, context.Canceled) {
			s.log.Debug("session lookup abandoned on shutdown; reply not delivered", "channel", channel, "thread", threadTS, "err", err)
		} else {
			s.log.Warn("session lookup failed; reply not delivered", "channel", channel, "thread", threadTS, "err", err)
		}
		return false
	}
	s.setMark(key, held, expired, until)
	return held
}

// markExpiredLocked reports whether the cached true for key has reached its
// expiry. Caller holds s.mu. A true with no expiry -- a zero time, which is
// what a zero TTL's TaskStarted writes, or no entry at all (there is none:
// every true is written with one) -- is read as fresh rather than as
// infinitely old, so a bookkeeping slip fails towards the never-downgrade
// rule and not towards dropping a live thread's replies.
func (s *SlackAdapter) markExpiredLocked(key string) bool {
	exp, ok := s.sessionExpiresAt[key]
	return ok && !exp.IsZero() && !s.now().Before(exp)
}

// markSessionThread records the answer for a thread. It is the public rule:
// it never downgrades. A true comes from the gateway's TaskStarted or from
// the registry; the only false that can arrive after one through this path
// is a registry read that was already in flight when the true landed
// (isSessionThread releases the lock across the read, and TaskStarted runs
// on a gateway worker, not the pump), and letting that stale read win would
// silence a live session thread for the life of the entry.
//
// A true does expire, though. It stays while the session is active or has
// been active within the idle TTL: a true marked here expires sessionTTL
// from now (the adapter's own word has no registry bound to take), and
// once it has isSessionThread re-asks the registry and overwrites the entry
// with its answer through setMark's force path, which is the one place a
// true gives way to a false. The session record is not what bounds that --
// it outlives the reap -- and a session that has since ended keeps its
// thread marked only until then.
func (s *SlackAdapter) markSessionThread(key string, isSession bool) {
	s.setMark(key, isSession, false, s.startedExpiry())
}

// setMark writes an entry. Overwriting an existing entry deliberately does
// NOT re-append to threadsOrder: the eviction ring holds one position per
// key, and a flip from false to true must not move a key's place in it or
// let it hold two. A true takes until as its expiry in sessionExpiresAt, an
// existing true's expiry is replaced; a false clears it, since only a true
// expires. until is the caller's bound: the registry's own, handed back
// with its answer (isSessionThread), or sessionTTL from now for a true the
// adapter writes on its own word (markSessionThread). It is ignored for a
// false.
//
// force is isSessionThread's expired-entry path: a false may replace a true
// there, but only one that is STILL expired at the write. A TaskStarted that
// landed while the registry read was in flight re-stamped the entry, and the
// read's false is then the stale read the never-downgrade rule exists for,
// not the registry's word on the entry it was asked about; the fresh true
// stands. The public rule for every other caller is markSessionThread's.
func (s *SlackAdapter) setMark(key string, isSession, force bool, until time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	existing, exists := s.sessionThreads[key]
	switch {
	case !exists:
		s.threadsOrder = append(s.threadsOrder, key)
		if len(s.threadsOrder) > slackThreadsCap {
			delete(s.sessionThreads, s.threadsOrder[0])
			delete(s.sessionExpiresAt, s.threadsOrder[0])
			s.threadsOrder = s.threadsOrder[1:]
		}
	case existing && !isSession:
		if !force || !s.markExpiredLocked(key) {
			return
		}
	}
	s.sessionThreads[key] = isSession
	if isSession {
		s.sessionExpiresAt[key] = until
	} else {
		delete(s.sessionExpiresAt, key)
	}
}

// connected records who the bot is from auth.test: its own user id, which
// the ingress filter drops its own posts by, and its workspace, which
// foreignSender compares a shared channel's senders against.
func (s *SlackAdapter) connected(auth *slack.AuthTestResponse) {
	s.botUserID = auth.UserID
	s.teamID = auth.TeamID
	s.workspaceURL = auth.URL
	s.log.Info("slack connected", "user", auth.User, "botUserID", auth.UserID, "team", auth.TeamID)
	if auth.TeamID == "" {
		// foreignSender fails closed without it, so a message that names any
		// workspace is refused; said once, loudly, rather than discovered as
		// a bot that has gone quiet.
		s.log.Warn("slack auth.test returned no team id; every message that names a workspace will be refused as another workspace's")
	}
	for entry := range s.guests {
		if team, _, _ := strings.Cut(entry, slackGuestSep); auth.TeamID != "" && team == auth.TeamID {
			// A member of our own workspace is matched by the plain id, so this
			// entry admits nobody; said once, so the admin is not left guessing.
			s.log.Warn("slack allowedUsers entry names this install's own workspace; list the plain member id instead",
				"entry", entry)
		}
	}
}

// SetTestUsers takes the end-to-end test users' member ids (Config.SlackTestUsers).
// A message from one of them that carries an app's bot_id, as a post with a
// user token through an app does, is read as the member's rather than dropped
// as bot traffic; nothing else about it changes, so the allowlist, the
// foreign-workspace refusal and the dedupe still apply, and the bot's own
// member id is refused whatever the list says. Call before Run.
func (s *SlackAdapter) SetTestUsers(ids []string) {
	s.testUsers = map[string]bool{}
	for _, id := range ids {
		if id = strings.TrimSpace(id); id != "" {
			s.testUsers[id] = true
		}
	}
	if len(s.testUsers) > 0 {
		s.log.Warn("slack: end-to-end test users' app-attributed posts are read as theirs; this belongs on CI and eval installs only",
			"testUsers", len(s.testUsers))
	}
}

// SetAllowedGuests takes the Slack allowlist (integration.slack.allowedUsers)
// and keeps its team-qualified entries, "T…:U…": the members of other
// workspaces this install serves in a Slack Connect channel. A plain "U…"
// entry is a member of the install's own workspace, matched by the gateway,
// and is not a guest. An entry that has the separator but is not well formed
// (slackGuestEntryPattern) is logged and admits nobody. Call before Run.
func (s *SlackAdapter) SetAllowedGuests(entries []string) {
	s.guests = map[string]bool{}
	for _, entry := range entries {
		entry = strings.TrimSpace(entry)
		if !strings.Contains(entry, slackGuestSep) {
			continue
		}
		if !slackGuestEntryPattern.MatchString(entry) {
			s.log.Warn("slack allowedUsers entry is not a member of another workspace in the form T…:U…; ignoring it",
				"entry", entry)
			continue
		}
		s.guests[entry] = true
	}
	if len(s.guests) > 0 {
		s.log.Info("slack guests from other workspaces loaded", "entries", len(s.guests))
	}
}

// senderWorkspace names the workspace a sender belongs to, from the two fields
// Slack may carry: the sender's own team (user_team, or a click's user.team_id)
// first, then the team the message or click names. ok is false when both are
// set and disagree: then which workspace the sender is in cannot be told, and
// no guest entry is matched. Both empty is "" and ok: the sender names no
// workspace, which is our own member's shape.
func senderWorkspace(userTeam, otherTeam string) (team string, ok bool) {
	if userTeam != "" && otherTeam != "" && userTeam != otherTeam {
		return "", false
	}
	if userTeam != "" {
		return userTeam, true
	}
	return otherTeam, true
}

// slackGuestEntry is the allowlist entry that names member user of workspace team.
func slackGuestEntry(team, user string) string {
	return team + slackGuestSep + user
}

// admitGuest reports whether the allowlist names this member of another
// workspace, and the author id their turns carry: "T…:U…", so the gateway's
// allowlist and target allowlist match the same entry. A
// workspace that cannot be told (senderWorkspace) or is unnamed admits nobody.
func (s *SlackAdapter) admitGuest(userTeam, otherTeam, user string) (string, bool) {
	team, ok := senderWorkspace(userTeam, otherTeam)
	if !ok || team == "" || user == "" {
		return "", false
	}
	entry := slackGuestEntry(team, user)
	return entry, s.guests[entry]
}

// foreignSender reports a message whose sender belongs to a workspace other
// than the bot's and is not admitted, and gives the author id a turn carries:
// the member id for our own member, "T…:U…" for an admitted guest. Slack names
// the sender's workspace as user_team on a message in a channel shared between
// workspaces, and a message's own team field names the workspace it was posted
// from; both are read, so a shape that carries only one is still checked. A
// message that names a workspace other than ours in either is a Slack Connect
// guest's, and is refused before the allowlist is consulted unless the
// allowlist names that member of that workspace (admitGuest): the member id is
// the principal for an unmapped sender, so admission must not reach past the
// install's own workspace without an entry that says so, and under allow-all
// nothing else would stop it. Allow-all admits no guest; a plain member id
// does not either. Fail-closed when auth.test gave no team id, for every
// sender the allowlist does not name by workspace. When the refused message
// addressed the bot (a DM, or a mention), the refusal is logged at Info with
// the sender's member id, and the sender is told once (noticeForeignSender),
// so a guest in a shared channel does not meet a bot that seems broken. A
// message that addressed nobody is dropped without a word, as a bot's or an
// edit's drop is. Under Enterprise Grid a member of a sister workspace in a
// shared channel is refused too unless named, since the event does not carry
// the sender's enterprise.
func (s *SlackAdapter) foreignSender(m *slackevents.MessageEvent) (refused bool, author string) {
	messageTeam := ""
	if m.Message != nil {
		messageTeam = m.Message.Team
	}
	if !s.otherWorkspace(m.UserTeam) && !s.otherWorkspace(messageTeam) {
		return false, m.User
	}
	if guest, ok := s.admitGuest(m.UserTeam, messageTeam, m.User); ok {
		return false, guest
	}
	if m.ChannelType == slackChannelTypeIM || slackMentionsBot(m.Text, s.botUserID) {
		// Both fields: either can be the one that named the other workspace.
		s.log.Info("slack: ignoring a message from another workspace's member",
			"user", m.User, "userTeam", m.UserTeam, "messageTeam", messageTeam, "team", s.teamID, "channel", m.Channel)
		thread := m.ThreadTimeStamp
		if thread == "" {
			thread = m.TimeStamp
		}
		s.noticeForeignSender(m.Channel, thread, m.UserTeam, messageTeam, m.User)
	}
	return true, ""
}

// noticeForeignSender tells a refused member of another workspace why the bot
// will not answer, once per sender: a reply in thread, the thread of the
// message they addressed the bot with or of the question whose button they
// clicked. Keyed by their workspace (userTeam, else otherTeam) and member id,
// so the same id in two workspaces is two senders. The notice names their own
// member id and, when their workspace is clear, the "T…:U…" entry that would
// admit them: ids they already hold, and nothing about this workspace. Not posted
// when auth.test gave no team id: then every message that names a workspace is
// refused, our own members' included, and telling them they are in another
// workspace would be false; connected has already warned the admin. Sent off
// the event pump, as suggestPrompts is, so a slow Slack API does not hold the
// acks behind it. A failed post is logged and not retried; the sender stays
// counted as told, as the gateway's own drop notice does.
func (s *SlackAdapter) noticeForeignSender(channel, thread, userTeam, otherTeam, user string) {
	if s.teamID == "" {
		return
	}
	team := userTeam
	if team == "" {
		team = otherTeam
	}
	text := fmt.Sprintf(slackForeignNoticeText, user)
	if clear, ok := senderWorkspace(userTeam, otherTeam); ok && clear != "" {
		text += fmt.Sprintf(slackForeignNoticeEntryText, slackGuestEntry(clear, user))
	}
	key := team + slackForeignNoticeKeySep + user
	s.mu.Lock()
	if s.foreignNoticed == nil || len(s.foreignNoticed) >= slackForeignNoticesCap {
		s.foreignNoticed = map[string]bool{}
	}
	told := s.foreignNoticed[key]
	s.foreignNoticed[key] = true
	s.mu.Unlock()
	if told {
		return
	}
	s.goSession(func() {
		if _, _, err := s.api.PostMessage(channel,
			slack.MsgOptionText(text, false),
			slack.MsgOptionTS(thread)); err != nil {
			s.log.Warn("slack: could not tell another workspace's member why they are refused",
				"user", user, "channel", channel, "err", err)
		}
	})
}

// otherWorkspace reports a workspace id that is named and is not the bot's.
// Unnamed is not other; named with no team id of our own to compare is.
func (s *SlackAdapter) otherWorkspace(team string) bool {
	return team != "" && (s.teamID == "" || team != s.teamID)
}

// inbound normalizes one message event, or reports it not-a-turn. The
// affordance rule, deterministic: DMs carry every message, a top-level one
// rooting its own thread and a reply in a thread being that thread's
// conversation; a channel
// message must mention the bot, and the ask's own ts becomes the session
// thread's root (Slack threads are implicit); a thread reply is a turn when
// it mentions the bot, the thread's root is the bot's own post (an alert or
// another home-channel post; read from the event, see inboundEvent), or the thread is
// already a session thread — one the gateway has started a task in, which a
// mention alone does not make it,
// the channel ask's own thread included: the gateway starting the task
// there does (TaskStarted), the same as for any other thread, and a channel
// mention from an unverified sender roots nothing. Everything else — bots,
// our own posts, edits and other subtypes, redeliveries, and a sender from
// another workspace — is not a turn.
func (s *SlackAdapter) inbound(ctx context.Context, m *slackevents.MessageEvent) (InboundMessage, bool) {
	return s.inboundEvent(ctx, m, "")
}

// slackParentUserID is the thread root's author on a thread reply, from the
// raw Events API payload: Slack sends it as event.parent_user_id, and
// slackevents.MessageEvent has no field for it. Empty on anything else, and
// on a payload that does not parse, which reads as "not known".
func slackParentUserID(payload json.RawMessage) string {
	var envelope struct {
		Event struct {
			ParentUserID string `json:"parent_user_id"`
		} `json:"event"`
	}
	if len(payload) == 0 || json.Unmarshal(payload, &envelope) != nil {
		return ""
	}
	return envelope.Event.ParentUserID
}

// inboundEvent is inbound with the thread root's author, when the event
// carried one (slackParentUserID).
func (s *SlackAdapter) inboundEvent(ctx context.Context, m *slackevents.MessageEvent, parentUserID string) (InboundMessage, bool) {
	if !slackTurnSubtypes[m.SubType] || m.User == "" || m.User == s.botUserID ||
		m.Channel == "" || m.TimeStamp == "" {
		return InboundMessage{}, false
	}
	if m.BotID != "" {
		if !s.testUsers[m.User] {
			return InboundMessage{}, false
		}
		// A listed test user's post through their driver app: Slack attributes
		// it to the app (bot_id), and it is read as the member's own. Logged
		// every time, so no such turn is ever silent.
		s.log.Info("slack: reading an app-attributed post from a listed test user as theirs",
			"user", m.User, "botId", m.BotID, "channel", m.Channel, "ts", m.TimeStamp)
	}
	refused, author := s.foreignSender(m)
	if refused {
		return InboundMessage{}, false
	}
	if s.alreadySeen(m.Channel + "/" + m.TimeStamp) {
		return InboundMessage{}, false
	}
	text := strings.TrimSpace(m.Text)
	// The mention is addressing, not ask, in a DM as much as in a channel:
	// Slack's composer autocompletes the bot's handle in a DM too, and an
	// unstripped "<@UBOT> stop" normalizes to "ubot stop", which is not a
	// stop. Stripped before the DM branch so the affordance matchers see
	// what the user meant on both paths.
	mentioned := slackMentionsBot(text, s.botUserID)
	if mentioned {
		text = stripSlackMention(text, s.botUserID)
	}
	if m.ChannelType == slackChannelTypeIM {
		if text == "" {
			// A bare mention has nothing to run, in a DM as in a channel.
			return InboundMessage{}, false
		}
		// Each DM question is its own conversation, answered in its own
		// thread, and a reply inside that thread stays in it: the thread
		// root's ts is the key either way, the message's own ts when it is
		// top-level (Slack threads are implicit, as for a channel ask).
		// No session-thread rule here, unlike a channel thread: a DM
		// carries every message, in a thread or not.
		threadTS := m.ThreadTimeStamp
		if threadTS == "" {
			threadTS = m.TimeStamp
		}
		if s.answerSetHome(author, slackConversationID(m.ChannelType, m.Channel, threadTS), text) {
			return InboundMessage{}, false
		}
		return InboundMessage{
			Conversation: slackConversationID(m.ChannelType, m.Channel, threadTS),
			Kind:         "dm",
			AuthorID:     author,
			MessageID:    m.TimeStamp,
			TopLevel:     m.ThreadTimeStamp == "",
			// Decoding also changes what the affordance matchers see. That is
			// intended, and it is not obvious: chattext.Normalize strips
			// every non-alphanumeric, so a typed "<stop>" — on the wire as
			// "&lt;stop&gt;" — used to normalize to "ltstopgt" and match
			// nothing, and decoded first it normalizes to "stop" and is a
			// hard task cancel. Matching what the user typed beats matching
			// Slack's entity mangling, so this is the right way round.
			Text: slackUnescaper.Replace(text),
		}, true
	}
	isReply := m.ThreadTimeStamp != "" && m.ThreadTimeStamp != m.TimeStamp
	threadTS := m.ThreadTimeStamp
	if !isReply {
		if !mentioned {
			return InboundMessage{}, false
		}
		// Slack threads are implicit, so the ask's own ts is the root of the
		// thread the session will live in.
		threadTS = m.TimeStamp
	}
	if text == "" {
		// A bare mention has nothing to run; same shape as Discord's rule.
		//
		// Checked before the session-thread lookup below, not after it. An
		// attachment-only (file_share with no caption) or whitespace-only
		// reply in an uncached thread is discarded either way, and
		// isSessionThread can spend slackSessionLookupTimeout on a registry
		// read with the event pump — and so the next envelope's ack —
		// blocked behind it. Nothing is lost by skipping that:
		// sessionThreads is a pure lookup cache with no reader outside
		// isSessionThread itself, and the next reply in the thread derives
		// the same answer from the same source. Nothing records here in the
		// channel case either: a bare "@bot" as a channel message starts no
		// task, so it makes nothing a session thread, and neither does a
		// bare mention as a reply.
		return InboundMessage{}, false
	}
	// A reply under one of the bot's own posts is addressed to it, mention or
	// not: an alert, or any other chat.notify post the bot roots in the home
	// channel, starts a thread no task started, so it is never a session
	// thread, and its
	// replies used to vanish without a log line (gke-labs/kube-agents#3246).
	// Same rule as the today path's Slack adapter (_bot_authored_thread_root,
	// upstream #63530), and like it, durable: Slack says who rooted the
	// thread on every reply, so a restart or an expired mark changes nothing.
	botRooted := isReply && parentUserID != "" && parentUserID == s.botUserID
	if isReply && !mentioned && !botRooted && !s.isSessionThread(ctx, m.Channel, threadTS) {
		return InboundMessage{}, false
	}
	if s.answerSetHome(author, slackConversationID(m.ChannelType, m.Channel, threadTS), text) {
		return InboundMessage{}, false
	}
	return InboundMessage{
		Conversation: slackConversationID(m.ChannelType, m.Channel, threadTS),
		Kind:         "group",
		Unaddressed:  botRooted && !mentioned,
		AuthorID:     author,
		MessageID:    m.TimeStamp,
		// Decoded last, after the mention match and strip above: both key on
		// Slack's raw "<@U…>" form, which decoding would have turned into
		// plain text they no longer recognize. Carries the same deliberate
		// effect on normalize and the affordance matchers as the DM path.
		Text: slackUnescaper.Replace(text),
	}, true
}
