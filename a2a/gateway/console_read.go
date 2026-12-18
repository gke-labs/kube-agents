package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

// The console read route (#9208): the web console server asks, on
// a2a.console.read.<op>, for one person's conversations, a conversation's
// metadata or its transcript, with the ingress login token it read for that
// person. The gateway checks the token itself and answers only from the
// conversations that person owns (SessionRecord.Owner), on the reply subject
// the ask names in a2a.console.reply.>. A refused or unchecked token, an ask naming a conversation someone
// else owns or none owns, and an ask with no token setting all get a refusal
// and nothing about any conversation.
//
// Beside the asker's own console conversations, the route answers the report
// channels the asker may read (scheduled, alerts: consoleReports) and an
// install-wide metadata list of chat conversations (chats, #10221:
// consoleChats), whoever's, to anyone whose token the gateway checks. A chats
// row can't be opened: the conversation and transcript ops still take a
// console conversation the asker owns, and nothing else.

const (
	consoleReadRetry   = 10 * time.Second
	consoleReadTimeout = 20 * time.Second
	// consoleReadInFlight bounds the asks handled at once; past it an ask
	// is answered unavailable rather than queued behind a TASKS read.
	consoleReadInFlight = 16
	// consoleChatIDPrefix separates the chats op's ids from every other
	// value the install salt is used on.
	consoleChatIDPrefix = "console-chat:"
	// pseudonymPrefix starts every Pseudonymizer.Hash value; a chat id is
	// the hex after it.
	pseudonymPrefix = "hmac:"
	// consoleChatDirectIDPrefix keys a backend's aggregate direct row's id
	// (consoleChatsAt).
	consoleChatDirectIDPrefix = "console-chat-direct:"
	// consoleChatDayLayout is the UTC date a direct conversation's own chats
	// id is keyed on, so the id changes daily (consoleChatRowID).
	consoleChatDayLayout = "2006-01-02"
	// consoleChatAggregatePrecision is what an aggregate direct row's last
	// activity is cut to, and consoleChatDirectPrecision a direct
	// conversation's own row's.
	consoleChatAggregatePrecision = time.Hour
	consoleChatDirectPrecision    = 24 * time.Hour
)

// aggregateDirectChats is the switch on how the chats op lists direct
// conversations (DMs, and group DMs an adapter placed as such), until that
// is decided. On, the default, they get no rows of their own: one row per
// backend says how many there are (Count) and when the latest was active, to
// the hour, under an id fixed per backend. The first read of each UTC hour
// computes both, counting direct conversations created before the hour
// (SessionRecord.CreatedAt; one from before that field counts) and taking
// the latest activity any had before it (consoleChatBeforeHour), and stores
// them in the session-state bucket (console_chats_freeze.go). Every read
// until the hour turns, on any replica, serves the stored values, whatever
// happens to the records meanwhile: a DM deleted, or a conversation marked
// direct, changes the row only in the next hour. A read that can't read or
// store the hour's values omits that backend's row. A poller learns nothing
// finer than the hour. Off, each gets its
// own row with an id that changes daily and its last activity to the UTC
// day; such rows can still be followed from one day to the next by their
// times.
const aggregateDirectChats = true

var errConsoleReadRefused = errors.New("the server refused the console read subscription (permissions violation)")

// startConsoleReads subscribes to the web console's read asks and answers
// each on the reply subject it names, which must be in a2a.console.reply.>.
func (g *Gateway) startConsoleReads(ctx context.Context) {
	var inFlight atomic.Int32
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isConsoleReadRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(lib.ConsoleReadWildcard, func(m *nats.Msg) {
				op, err := lib.ParseConsoleReadSubject(m.Subject)
				if err != nil || !lib.ValidConsoleReadReplySubject(m.Reply) {
					g.log.Info("console read ask dropped: unknown op, or a reply subject outside a2a.console.reply.>", "subject", m.Subject)
					return
				}
				if inFlight.Add(1) > consoleReadInFlight {
					inFlight.Add(-1)
					g.respondConsoleRead(m, lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway is answering too many console reads; try again"})
					return
				}
				go func(m *nats.Msg) {
					defer inFlight.Add(-1)
					actx, cancel := context.WithTimeout(ctx, consoleReadTimeout)
					defer cancel()
					g.respondConsoleRead(m, g.handleConsoleRead(actx, op, m.Data))
				}(m)
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errConsoleReadRefused
				}
			}
			g.log.Warn("console read subscription failed; retrying", "err", err, "in", consoleReadRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(consoleReadRetry):
			}
		}
	}()
}

func (g *Gateway) respondConsoleRead(m *nats.Msg, ans lib.ConsoleReadAnswer) {
	data, err := json.Marshal(ans)
	if err != nil {
		g.log.Warn("console read answer not encodable", "err", err)
		return
	}
	if err := m.Respond(data); err != nil {
		g.log.Warn("console read answer failed", "err", err)
	}
}

func isConsoleReadRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+lib.ConsoleReadWildcard+"\"")
}

// consoleReader is what handleConsoleRead reads through, so a test can stand
// in for the registry and TASKS.
type consoleReader interface {
	Sessions(ctx context.Context) ([]*SessionRecord, error)
	Get(ctx context.Context, key string) (*SessionRecord, error)
	// Probe is the gateway's status read of one turn (probeConversation),
	// settled the way every reader of a turn settles it.
	Probe(ctx context.Context, key, taskID string) (ConversationState, error)
	// The report channels' reads (consoleReports).
	consoleReportSource
	// The chats op's hourly direct aggregates and its channels' open
	// states (consoleChatsFrozen).
	consoleChatsSource
}

// consoleChatsSource is what the chats op reads beside the records: each
// backend's frozen direct aggregate and the open state of the channels on
// its page.
type consoleChatsSource interface {
	directChatsFreezer
	chatChannelReader
}

// chatChannelReader reads channels' open states from their own keys
// (Registry.ChatChannels). A channel with no entry reads closed.
type chatChannelReader interface {
	ChatChannels(ctx context.Context, channels []string) map[string]chatChannelWord
}

// directChatsFreezer stores and serves each backend's direct aggregate for an
// hour (Registry.FreezeDirectChats): the stored value when the hour has one,
// else live, stored. An error means neither is served.
type directChatsFreezer interface {
	FreezeDirectChats(ctx context.Context, backend string, hour time.Time, live frozenDirectChats) (frozenDirectChats, error)
}

type gatewayConsoleReader struct {
	g *Gateway
	gatewayReportSource
	kvDirectChatsFreezer
}

func (r gatewayConsoleReader) Sessions(ctx context.Context) ([]*SessionRecord, error) {
	return r.g.reg.Sessions(ctx)
}
func (r gatewayConsoleReader) Get(ctx context.Context, key string) (*SessionRecord, error) {
	return r.g.reg.Get(ctx, key)
}
func (r gatewayConsoleReader) Probe(ctx context.Context, key, taskID string) (ConversationState, error) {
	return r.g.probeConversation(ctx, key, taskID)
}

func (g *Gateway) handleConsoleRead(ctx context.Context, op string, data []byte) lib.ConsoleReadAnswer {
	return consoleRead(ctx, g.consoleIdentity, g.ps, gatewayConsoleReader{g, gatewayReportSource{g}, g.chatsStore()}, op, data)
}

// consoleRead answers one ask. The person is the token's, checked here; the
// web console's word is never taken for who is asking.
func consoleRead(ctx context.Context, identity *identitytoken.Verifier, ps *Pseudonymizer, r consoleReader, op string, data []byte) lib.ConsoleReadAnswer {
	if identity == nil {
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused, Message: "this install checks no console login, so the console reads no conversations"}
	}
	ask, err := lib.DecodeConsoleReadAsk(data)
	if err != nil {
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: err.Error()}
	}
	subject, err := identity.Verify(ctx, ask.Token)
	switch {
	case errors.Is(err, identitytoken.ErrUnchecked):
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnchecked, Message: "your login could not be checked; try again"}
	case err != nil || subject == "":
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused, Message: "your login was refused; reload the page to sign in again"}
	}
	person := TaskRequester{Backend: consoleBackend, Subject: requesterSubject(ps, consoleBackend, consolePersonPrefix+subject)}
	notFound := lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound, Message: "no such conversation of yours"}
	unavailable := lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read its conversations; try again"}

	owned := func(rec *SessionRecord) bool {
		return rec != nil && rec.Owner != nil && *rec.Owner == person && strings.HasPrefix(rec.Key, consoleKeyPrefix)
	}
	switch op {
	case lib.ConsoleReadScheduled, lib.ConsoleReadAlerts:
		return consoleReports(ctx, r, person, op, ask.Limit)
	case lib.ConsoleReadChats:
		recs, err := r.Sessions(ctx)
		if err != nil {
			return unavailable
		}
		return consoleChatsFrozen(ctx, r, ps, recs, ask.Limit, time.Now())
	case lib.ConsoleReadConversations:
		recs, err := r.Sessions(ctx)
		if err != nil {
			return unavailable
		}
		var out []lib.ConsoleConversation
		for _, rec := range recs {
			if owned(rec) {
				out = append(out, consoleConversationOf(rec))
			}
		}
		slices.SortFunc(out, func(a, b lib.ConsoleConversation) int { return b.LastActivity.Compare(a.LastActivity) })
		limit := ask.Limit
		if limit <= 0 || limit > lib.ConsoleReadListMax {
			limit = lib.ConsoleReadListMax
		}
		if len(out) > limit {
			out = out[:limit]
		}
		if out == nil {
			out = []lib.ConsoleConversation{}
		}
		return lib.ConsoleReadAnswer{Conversations: out}
	case lib.ConsoleReadConversation, lib.ConsoleReadTranscript:
		if _, ok := consoleConversationToken(ask.Conversation); !ok {
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "the ask names no console conversation"}
		}
		rec, err := r.Get(ctx, ask.Conversation)
		if err != nil {
			return unavailable
		}
		if !owned(rec) {
			return notFound
		}
		if op == lib.ConsoleReadConversation {
			c := consoleConversationOf(rec)
			return lib.ConsoleReadAnswer{Conversation: &c}
		}
		entries := make([]lib.ConsoleTranscriptEntry, 0, len(rec.Tasks))
		for _, ref := range rec.Tasks {
			// One entry per turn a person sent: a chain's root. Its children
			// and the wakes that answer them are the gateway's own.
			if !consoleTurnRoot(ref) {
				continue
			}
			// The turn as the gateway's status read settles it: a chain
			// reads as its running task or its announced end, a refused
			// hand-off as failed, no events as not started.
			st, err := r.Probe(ctx, rec.Key, ref.ID)
			if err != nil {
				return unavailable
			}
			entries = append(entries, consoleTranscriptEntry(ref, st, time.Now()))
		}
		return lib.ConsoleReadAnswer{Transcript: entries}
	}
	return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "not a console read op"}
}

// consoleChats is the chats op's page at now, at the switches' positions,
// with the channels' open states words and the direct aggregates as
// computed now, not frozen (consoleChatsAt).
func consoleChats(ps *Pseudonymizer, recs []*SessionRecord, words map[string]chatChannelWord, limit int, now time.Time) lib.ConsoleReadAnswer {
	return consoleChatsAt(ps, recs, words, limit, now, titlePrivateChannels, aggregateDirectChats)
}

// consoleChatsFrozen is the chats op's page at now, at the switches'
// positions, with each backend's direct aggregate the one f serves for the
// hour now is in (a backend whose hour holds no direct conversation has no
// row, and one whose freeze fails has none either) and the open states f
// reads for the channels on the page.
func consoleChatsFrozen(ctx context.Context, f consoleChatsSource, ps *Pseudonymizer, recs []*SessionRecord, limit int, now time.Time) lib.ConsoleReadAnswer {
	hour := now.UTC().Truncate(consoleChatAggregatePrecision)
	return consoleChatsPage(ps, recs, limit, now, titlePrivateChannels, aggregateDirectChats, func(backend string, live frozenDirectChats) (frozenDirectChats, bool) {
		v, err := f.FreezeDirectChats(ctx, backend, hour, live)
		return v, err == nil
	}, func(channels []string) map[string]chatChannelWord {
		return f.ChatChannels(ctx, channels)
	})
}

// consoleChatsAt is the chats op's page: the chat conversations among recs,
// most recently active first, at most limit (ConsoleReadListMax when zero or
// past it). A channel conversation's row carries a stable id, the backend,
// the kind, its exact last activity, and a title only when it may show one
// (chatTitledAt) and, with private channels untitled, its channel's own key
// (words) reads open too (chatChannelTitled). Direct
// conversations (consoleChatDirect) are listed as aggregateDirect says; the
// aggregate is computed here from the records as they are now, with the
// gates of the hour now is in, and not frozen (consoleChatsFrozen is). A
// conversation no adapter placed (neither a channel nor known direct: a
// record from before the marks, say) is in no row and no count until a turn
// places it. No row carries anything else of a record: no key, no
// requester, no turn and no text but a title.
func consoleChatsAt(ps *Pseudonymizer, recs []*SessionRecord, words map[string]chatChannelWord, limit int, now time.Time, privateChannels, aggregateDirect bool) lib.ConsoleReadAnswer {
	return consoleChatsPage(ps, recs, limit, now, privateChannels, aggregateDirect, nil, func([]string) map[string]chatChannelWord { return words })
}

// consoleDirectFreeze is the hour's value of a backend's direct aggregate
// given the one computed now, and whether there is one to serve.
type consoleDirectFreeze func(backend string, live frozenDirectChats) (frozenDirectChats, bool)

// consoleChatChannels reads the open states of the given channels.
type consoleChatChannels func(channels []string) map[string]chatChannelWord

// consoleChatsPage is consoleChatsAt with, when freeze is set and aggregate
// is on, every chat backend's aggregate replaced by the hour's frozen value,
// a zero count included, so a backend with no row at the hour's first read
// gets none until the hour turns. The page is cut first; channels then reads
// the states of the channels its titled rows are threads of, and of no
// other.
func consoleChatsPage(ps *Pseudonymizer, recs []*SessionRecord, limit int, now time.Time, privateChannels, aggregateDirect bool, freeze consoleDirectFreeze, channels consoleChatChannels) lib.ConsoleReadAnswer {
	hour := now.UTC().Truncate(consoleChatAggregatePrecision)
	out := []lib.ConsoleChat{}
	// titled holds, by row id, each channel row's record that may carry a
	// title (chatTitledAt), for the title pass after the cut.
	titled := map[string]*SessionRecord{}
	direct := map[string]*lib.ConsoleChat{}
	for _, rec := range recs {
		if rec == nil {
			continue
		}
		backend := chatBackendOf(rec.Key)
		if backend == "" {
			continue
		}
		if consoleChatDirect(rec) {
			if !aggregateDirect {
				out = append(out, lib.ConsoleChat{ID: consoleChatRowID(ps, rec, now), Backend: backend, Kind: rec.Kind,
					LastActivity: rec.LastActivity.UTC().Truncate(consoleChatDirectPrecision)})
				continue
			}
			if !rec.CreatedAt.IsZero() && !rec.CreatedAt.Before(hour) {
				continue
			}
			agg := direct[backend]
			if agg == nil {
				agg = &lib.ConsoleChat{ID: consoleChatHash(ps, consoleChatDirectIDPrefix+backend), Backend: backend, Kind: sessionKindDM}
				direct[backend] = agg
			}
			agg.Count++
			if before := consoleChatBeforeHour(rec, hour); !before.IsZero() {
				if t := before.UTC().Truncate(consoleChatAggregatePrecision); t.After(agg.LastActivity) {
					agg.LastActivity = t
				}
			}
			continue
		}
		if !rec.Channel {
			continue
		}
		c := lib.ConsoleChat{ID: consoleChatRowID(ps, rec, now), Backend: backend, Kind: rec.Kind, LastActivity: rec.LastActivity}
		if rec.Title != "" && chatTitledAt(rec, privateChannels) {
			titled[c.ID] = rec
		}
		out = append(out, c)
	}
	if aggregateDirect && freeze != nil {
		for _, b := range chatKeyBackends {
			live := frozenDirectChats{}
			if agg := direct[b.backend]; agg != nil {
				live = frozenDirectChats{Count: agg.Count, Latest: agg.LastActivity}
			}
			delete(direct, b.backend)
			v, ok := freeze(b.backend, live)
			if !ok || v.Count <= 0 {
				continue
			}
			direct[b.backend] = &lib.ConsoleChat{ID: consoleChatHash(ps, consoleChatDirectIDPrefix+b.backend), Backend: b.backend, Kind: sessionKindDM,
				Count: v.Count, LastActivity: v.Latest.UTC()}
		}
	}
	for _, agg := range direct {
		out = append(out, *agg)
	}
	slices.SortFunc(out, func(a, b lib.ConsoleChat) int {
		if c := b.LastActivity.Compare(a.LastActivity); c != 0 {
			return c
		}
		return strings.Compare(a.ID, b.ID)
	})
	if limit <= 0 || limit > lib.ConsoleReadListMax {
		limit = lib.ConsoleReadListMax
	}
	more := len(out) > limit
	if more {
		out = out[:limit]
	}
	consoleChatTitles(out, titled, recs, privateChannels, channels)
	return lib.ConsoleReadAnswer{Chats: out, More: more}
}

// consoleChatTitles sets the title of each row of page whose record may
// carry one (titled): with privateChannels on, every such row; off, only a
// row whose channel's key reads open (chatChannelTitled), the keys read
// for those rows' channels alone.
func consoleChatTitles(page []lib.ConsoleChat, titled map[string]*SessionRecord, recs []*SessionRecord, privateChannels bool, channels consoleChatChannels) {
	if privateChannels {
		for i := range page {
			if rec := titled[page[i].ID]; rec != nil {
				page[i].Title = rec.Title
			}
		}
		return
	}
	var want []string
	for _, c := range page {
		if rec := titled[c.ID]; rec != nil {
			if ch := chatChannelOf(rec.Key); ch != "" && !slices.Contains(want, ch) {
				want = append(want, ch)
			}
		}
	}
	if len(want) == 0 || channels == nil {
		return
	}
	words := channels(want)
	unmarked := chatChannelUnmarked(recs)
	for i := range page {
		if rec := titled[page[i].ID]; rec != nil && chatChannelTitled(chatChannelOf(rec.Key), words, unmarked) {
			page[i].Title = rec.Title
		}
	}
}

// consoleChatDirect reports whether a chats row is a direct conversation's:
// a DM, or one an adapter placed as a group DM (SessionRecord.GroupDM) and
// never in a channel. A conversation neither placed nor known direct is
// neither this nor a channel's, and is not listed.
func consoleChatDirect(rec *SessionRecord) bool {
	return rec.Kind == sessionKindDM || (rec.GroupDM && !rec.Channel)
}

// consoleChatBeforeHour is rec's last activity before hour, the start of
// the current UTC hour: LastActivity when it is before hour, else the
// activity an update moving it into a later hour kept (PrevActivity), or
// zero for none known. A record whose PrevActivity a gateway without the
// field dropped gives none: it still counts, with no time.
func consoleChatBeforeHour(rec *SessionRecord, hour time.Time) time.Time {
	if rec.LastActivity.Before(hour) {
		return rec.LastActivity
	}
	if rec.PrevActivity.Before(hour) {
		return rec.PrevActivity
	}
	return time.Time{}
}

// consoleChatRowID is a conversation's own id in the chats op: the hex of an
// HMAC of its key under the install salt, the same keyed hash requester
// subjects use, behind its own prefix (consoleChatID). A direct
// conversation's, listed only with aggregateDirectChats off, is keyed on
// the UTC date at now as well, so it changes daily. No channel, thread or
// space id can be read back from either.
func consoleChatRowID(ps *Pseudonymizer, rec *SessionRecord, now time.Time) string {
	if consoleChatDirect(rec) {
		return consoleChatID(ps, rec.Key+":"+now.UTC().Format(consoleChatDayLayout))
	}
	return consoleChatID(ps, rec.Key)
}

// consoleChatID is the hex of the HMAC under the install salt of
// "console-chat:" and what follows it.
func consoleChatID(ps *Pseudonymizer, key string) string {
	return consoleChatHash(ps, consoleChatIDPrefix+key)
}

// consoleChatHash is the hex of the HMAC of s under the install salt.
func consoleChatHash(ps *Pseudonymizer, s string) string {
	return strings.TrimPrefix(ps.Hash(s), pseudonymPrefix)
}

func consoleConversationOf(rec *SessionRecord) lib.ConsoleConversation {
	turns := 0
	for _, ref := range rec.Tasks {
		if consoleTurnRoot(ref) {
			turns++
		}
	}
	return lib.ConsoleConversation{Key: rec.Key, LastActivity: rec.LastActivity, Turns: turns}
}

// consoleTranscriptRetention is how long TASKS keeps a task's events, the
// stream's age limit (72 h, the operator's a2aTasksMaxAge default): a turn
// with no events older than this has aged out; a younger one hasn't started.
const consoleTranscriptRetention = 72 * time.Hour

// consoleTranscriptEntry is one turn's entry from its settled state. The
// answer is the settled result, only once the turn is final; the reason is
// never the answer.
func consoleTranscriptEntry(ref TaskRef, st ConversationState, now time.Time) lib.ConsoleTranscriptEntry {
	entry := lib.ConsoleTranscriptEntry{TaskID: ref.ID, Asked: ref.StartedAt, Ask: ref.Request, State: string(st.ExecutorState)}
	switch {
	case st.Canceled || st.Detached:
		// A turn the gateway stopped reads canceled whatever its executor
		// said after, and its answer stays muted, as the relay ends it
		// (relayTerminal) and the door's recovery reports it.
		entry.State = string(lib.StateCanceled)
	case st.ExecutorState == "" && !ref.StartedAt.IsZero() && now.Sub(ref.StartedAt) > consoleTranscriptRetention:
		entry.Expired = true
	case st.ExecutorState == "" && st.Active:
		entry.State = string(lib.StateSubmitted)
	case st.ExecutorState == "":
		// No events and no longer the active turn: released as never
		// started (the never-started heal), which the room was told.
		entry.State = string(lib.StateFailed)
	case st.Final:
		entry.Answer = st.Result
	}
	return entry
}

// consoleTurnRoot reports whether ref is a turn a person sent, not a child
// the gateway delegated or a wake it started.
func consoleTurnRoot(ref TaskRef) bool {
	return ref.Role != taskRoleChild && ref.Role != taskRoleWake
}
