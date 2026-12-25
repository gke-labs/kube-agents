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
// and nothing about any conversation. Two asks read no person's records
// (#9348): the install's scope, which any verified login may read, and a
// ping, which needs no login and answers only that the route is up.

const (
	consoleReadRetry   = 10 * time.Second
	consoleReadTimeout = 20 * time.Second
	// consoleReadInFlight bounds the asks handled at once; past it an ask
	// is answered unavailable rather than queued behind a TASKS read.
	consoleReadInFlight = 16
)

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
				// A ping is answered right here on the subscription's
				// callback (dispatchConsoleRead): it reads nothing and takes
				// no slot, so even an unauthenticated /api/status loop costs
				// only serial bus pings.
				dispatchConsoleRead(op, &inFlight,
					func(ans lib.ConsoleReadAnswer) { g.respondConsoleRead(m, ans) },
					func() lib.ConsoleReadAnswer {
						actx, cancel := context.WithTimeout(ctx, consoleReadTimeout)
						defer cancel()
						return g.handleConsoleRead(actx, op, m.Data)
					})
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

// dispatchConsoleRead decides how one ask is answered. A ping is answered at
// once, with no read and no slot taken, so a burst of pings can't crowd out a
// person's reads (#9348). Any other ask takes one of consoleReadInFlight
// slots and runs on its own goroutine; past the bound it is answered
// unavailable rather than queued behind a TASKS read.
func dispatchConsoleRead(op string, inFlight *atomic.Int32, respond func(lib.ConsoleReadAnswer), run func() lib.ConsoleReadAnswer) {
	if op == lib.ConsoleReadPing {
		respond(consolePingAnswer())
		return
	}
	if inFlight.Add(1) > consoleReadInFlight {
		inFlight.Add(-1)
		respond(lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway is answering too many console reads; try again"})
		return
	}
	go func() {
		defer inFlight.Add(-1)
		respond(run())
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
	// Scope is the install's scope as the gateway reads it (consoleScope).
	Scope() (lib.ConsoleScope, error)
	// The run op's read of a run's events (consoleRun).
	consoleRunSource
}

type gatewayConsoleReader struct {
	g *Gateway
	gatewayReportSource
}

func (r gatewayConsoleReader) Sessions(ctx context.Context) ([]*SessionRecord, error) {
	return r.g.reg.Sessions(ctx)
}
func (r gatewayConsoleReader) Get(ctx context.Context, key string) (*SessionRecord, error) {
	return r.g.reg.Get(ctx, key)
}
func (r gatewayConsoleReader) Scope() (lib.ConsoleScope, error) { return r.g.consoleScope() }
func (r gatewayConsoleReader) Probe(ctx context.Context, key, taskID string) (ConversationState, error) {
	return r.g.probeConversation(ctx, key, taskID)
}

func (g *Gateway) handleConsoleRead(ctx context.Context, op string, data []byte) lib.ConsoleReadAnswer {
	return consoleRead(ctx, g.consoleIdentity, g.ps, gatewayConsoleReader{g, gatewayReportSource{g}}, op, data)
}

// consoleRead answers one ask. The person is the token's, checked here; the
// web console's word is never taken for who is asking.
func consoleRead(ctx context.Context, identity *identitytoken.Verifier, ps *Pseudonymizer, r consoleReader, op string, data []byte) lib.ConsoleReadAnswer {
	if op == lib.ConsoleReadPing {
		// Ahead of the login check: an install that checks no console
		// login still answers whether its route is up (#9348).
		return consolePingAnswer()
	}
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
	case err != nil || !consoleSubjectUsable(subject):
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused, Message: "your login was refused; reload the page to sign in again"}
	}
	person := TaskRequester{Backend: consoleBackend, Subject: requesterSubject(ps, consoleBackend, consolePersonPrefix+consolePersonID(identity.Issuer(), subject))}
	notFound := lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound, Message: "no such conversation of yours"}
	unavailable := lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read its conversations; try again"}

	owned := func(rec *SessionRecord) bool {
		return rec != nil && rec.Owner != nil && *rec.Owner == person && strings.HasPrefix(rec.Key, consoleKeyPrefix)
	}
	var before uint64
	if ask.Before != "" {
		// A cursor pages a report op or the run op, each with its own kind, and
		// a bad one is refused, never read as the first page (#10223). The run
		// op reads its cursors itself (consoleRun): a step cursor for a run
		// read from TASKS, or a kept-record cursor (#10231), never a report's.
		switch op {
		case lib.ConsoleReadScheduled, lib.ConsoleReadAlerts:
			if before, err = lib.ParseConsoleReportCursor(ask.Before); err != nil {
				return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: err.Error()}
			}
		case lib.ConsoleReadRun:
		default:
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: "before pages the scheduled, alerts and run asks alone"}
		}
	}
	switch op {
	case lib.ConsoleReadScope:
		// Any verified login, the read floor (#9348).
		sc, err := r.Scope()
		if err != nil {
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read the install's scope; try again"}
		}
		boundConsoleScope(&sc)
		return lib.ConsoleReadAnswer{Scope: &sc}
	case lib.ConsoleReadScheduled, lib.ConsoleReadAlerts:
		return consoleReports(ctx, r, person, op, ask.Limit, before)
	case lib.ConsoleReadRun:
		return consoleRun(ctx, r, r, person, ask)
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

// consolePingAnswer is the whole answer to a ping: empty. It says the route
// is up and nothing else, no version, build or identity (#9348).
func consolePingAnswer() lib.ConsoleReadAnswer { return lib.ConsoleReadAnswer{} }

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
