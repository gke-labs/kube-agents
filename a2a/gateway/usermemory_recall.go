package gateway

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// Per-user memory recall for the session route (#8071, part of #6538;
// spec-chatops-gateway.md, "Per-user memory"). The gateway is the only place a
// turn's memory scope is decided: it holds the verified authority, and
// session pods get no path to Hindsight. A recall runs beside the turn's
// placement and joins just before the submission; whatever it found rides
// a userMemory data part, never the user's text. A recall that misses its
// deadline or fails never holds or fails the turn.

// userMemoryRecaller is the slice of the Hindsight client recall needs.
type userMemoryRecaller interface {
	RecallScoped(ctx context.Context, bankID string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error)
}

const (
	// userMemoryBank is the conversational bank: the Hermes provider's
	// DEFAULT_BANK_ID (agents/chat/plugins/memory/kube_agents_memory/
	// config_schema.py), so memories already filed there carry over.
	userMemoryBank = "kube-agents-memory"

	// userMemoryStandingQuery is the standing-profile query, run once per
	// pod incarnation.
	userMemoryStandingQuery = "Preferences, clusters and projects this person works with, and how they like answers."
	// userMemoryStandingTokens and userMemoryTopicalTokens are the two
	// queries' Hindsight max_tokens: about 6.4 KB of notes together.
	userMemoryStandingTokens = 600
	userMemoryTopicalTokens  = 1000
	// userMemoryJoinGrace is how long past the deadline a join still waits
	// for the recall goroutine to hand its answer over; the HTTP calls
	// honour the deadline, so this only covers scheduling.
	userMemoryJoinGrace = 100 * time.Millisecond
	// userMemoryItemIDLen is the length of an item's short id.
	userMemoryItemIDLen = 8
)

// Recall outcomes, as the metric and the log name them.
const (
	recallOutcomeFound     = "found"
	recallOutcomeNoMatch   = "no_match"
	recallOutcomeError     = "error"
	recallOutcomeTimeout   = "timeout"
	recallOutcomeAbandoned = "abandoned"
)

// memoryRecall is one turn's recall in flight.
type memoryRecall struct {
	scope   usermemory.Scope
	done    chan struct{}
	timeout time.Duration
	cancel  context.CancelFunc
	// joined says the turn joined or abandoned it; only the turn's own
	// goroutine touches it.
	joined bool
	// standingRan says the standing-profile query ran.
	standingRan bool

	mu       sync.Mutex
	standing []memory.HindsightRecallResult
	topical  []memory.HindsightRecallResult
	errs     []error
	// standingOK says the standing query answered (with notes or none).
	standingOK bool
}

// MemoryStandingMark is a turn that carried the standing profile, waiting
// for that turn's end (SessionRecord.MemoryStandingPending).
type MemoryStandingMark struct {
	Task string `json:"task"`
	For  string `json:"for"`
}

// memoryStandingKey names an incarnation's standing profile: the
// incarnation and the scope it was recalled under. A turn under another
// scope (the same conversation attributed after an unattributed turn, or
// the reverse) doesn't match, and gets its own profile.
func memoryStandingKey(session string, scope usermemory.Scope) string {
	return session + "|" + string(scope.State) + "|" + scope.UserTag
}

// markMemoryStandingSent records that the submission taskID carried the
// standing profile for scope to the record's incarnation.
func (rec *SessionRecord) markMemoryStandingSent(taskID string, scope usermemory.Scope) {
	rec.MemoryStandingPending = &MemoryStandingMark{Task: taskID, For: memoryStandingKey(rec.BusSession, scope)}
}

// settleMemoryStanding is the end of taskID, under the chain's root: a
// completed turn that carried the standing profile leaves it in the
// worker's history; any other end leaves the next turn to send it again.
func (rec *SessionRecord) settleMemoryStanding(taskID string, state lib.TaskState) {
	p := rec.MemoryStandingPending
	if p == nil || p.Task != taskID {
		return
	}
	if state == lib.StateCompleted {
		rec.MemoryStandingFor = p.For
	}
	rec.MemoryStandingPending = nil
}

// userMemoryTurn is the classifier's view of a human turn on the session
// route. Steer authors are always empty for a human turn at submission:
// steers are recorded on the running task after it starts.
func userMemoryTurn(authority Authority, requester TaskRequester) usermemory.Turn {
	return usermemory.Turn{
		Kind:         usermemory.TurnHuman,
		Principal:    authority.Requester.Principal,
		Backend:      authority.Requester.Backend,
		VerifiedBy:   authority.Requester.VerifiedBy,
		Conversation: authority.Audience.Conversation,
		AudienceKind: authority.Audience.Kind,
		Requester:    usermemory.Author{Backend: requester.Backend, Subject: requester.Subject},
	}
}

// sessionTurnRequester is the requester startTask records for msg.
func sessionTurnRequester(ps *Pseudonymizer, backend string, msg InboundMessage) TaskRequester {
	return TaskRequester{Backend: backend, Subject: requesterSubject(ps, backend, msg.AuthorID)}
}

// startUserMemoryRecall classifies a human session-route turn and starts
// its recall. It returns nil when recall is off or the turn may read no
// memory, and the turn then carries no userMemory part.
func (g *Gateway) startUserMemoryRecall(ctx context.Context, rec *SessionRecord, authority Authority, requester TaskRequester, text string) *memoryRecall {
	if g.userMemory == nil {
		return nil
	}
	scope := usermemory.Classify(userMemoryTurn(authority, requester))
	tags := scope.RecallTags()
	if len(tags) == 0 {
		// Never for a human turn, which always reads at least the shared
		// tag; refused rather than recalled unscoped.
		return nil
	}
	// Which tags the turn reads, by kind, never their values: the audit
	// line for "this turn could read only the team's notes".
	g.log.Info("user memory recall", "conversation", rec.Key, "state", scope.State,
		"tags", userMemoryTagKinds(scope, tags))
	timeout := g.cfg.UserMemoryRecallTimeout
	if timeout <= 0 {
		// A Config built in code rather than by FromEnv: the default, not
		// a deadline every recall misses.
		timeout = defaultUserMemoryRecallTimeout
	}
	r := &memoryRecall{scope: scope, done: make(chan struct{}), timeout: timeout}
	// The standing profile goes to an incarnation until a turn carrying it
	// completes there: the worker keeps it in its session history after
	// that. A live pod that already has it, under this scope, is skipped; a
	// turn whose placement then rotates to a fresh incarnation misses it
	// once, and the next turn sends it.
	r.standingRan = rec.PodName == "" || rec.MemoryStandingFor != memoryStandingKey(rec.BusSession, scope)
	query := capAsk(strings.TrimSpace(text))
	rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), r.timeout)
	r.cancel = cancel
	go func() {
		defer close(r.done)
		defer cancel()
		var wg sync.WaitGroup
		run := func(q memory.RecallQuery, into *[]memory.HindsightRecallResult, ok *bool) {
			defer wg.Done()
			res, err := g.userMemory.RecallScoped(rctx, userMemoryBank, q)
			if errors.Is(err, memory.ErrBankNotFound) {
				// Nothing has been saved on this install yet: an empty bank,
				// not an outage.
				res, err = nil, nil
			}
			r.mu.Lock()
			defer r.mu.Unlock()
			if err != nil {
				r.errs = append(r.errs, err)
				return
			}
			*into = res
			if ok != nil {
				*ok = true
			}
		}
		if query != "" {
			wg.Add(1)
			go run(memory.RecallQuery{Query: query, Tags: tags, MaxTokens: userMemoryTopicalTokens}, &r.topical, nil)
		}
		if r.standingRan {
			wg.Add(1)
			go run(memory.RecallQuery{Query: userMemoryStandingQuery, Tags: tags, MaxTokens: userMemoryStandingTokens}, &r.standing, &r.standingOK)
		}
		wg.Wait()
	}()
	return r
}

// userMemoryTagKinds names the recall's tags by kind (personal, shared), for
// the log: a person's tag is pseudonymous but still theirs.
func userMemoryTagKinds(scope usermemory.Scope, tags []string) []string {
	kinds := make([]string, 0, len(tags))
	for _, t := range tags {
		switch {
		case t == usermemory.SharedTag:
			kinds = append(kinds, "shared")
		case scope.UserTag != "" && t == scope.UserTag:
			kinds = append(kinds, "personal")
		default:
			kinds = append(kinds, "other")
		}
	}
	return kinds
}

// joinUserMemoryRecall waits for the recall up to its deadline and returns
// the turn's userMemory part, and whether it carries the standing profile.
// The part is always there when the
// recall ran: unreachable when it failed or ran out of time, so the model
// can tell "memory is down" from "nothing matched".
func (g *Gateway) joinUserMemoryRecall(r *memoryRecall) (part lib.Part, standingSent bool, ok bool) {
	if r == nil || r.joined {
		return lib.Part{}, false, false
	}
	r.joined = true
	timer := time.NewTimer(r.timeout + userMemoryJoinGrace)
	defer timer.Stop()
	timedOut := false
	select {
	case <-r.done:
	case <-timer.C:
		timedOut = true
	}
	r.mu.Lock()
	standing, topical, errs, standingOK := r.standing, r.topical, r.errs, r.standingOK
	r.mu.Unlock()
	if timedOut {
		// Whatever arrives after the deadline is not this turn's.
		standing, topical, standingOK = nil, nil, false
	}

	um, outcome := buildUserMemory(r.scope, standing, topical, errs, timedOut)
	g.metrics.userMemoryRecalled(outcome)
	if outcome == recallOutcomeError || outcome == recallOutcomeTimeout {
		// Never the errors' text: the Hindsight client folds a failed
		// response's body into its error, and that body can echo the
		// person's message or a note back.
		g.log.Warn("user memory recall did not complete; the turn goes ahead without it",
			"outcome", outcome, "state", r.scope.State, "errors", len(errs))
	}
	part, err := lib.UserMemoryPart(um)
	if err != nil {
		// buildUserMemory only builds valid parts; a refusal is a bug, and
		// the turn still goes ahead with no memory.
		g.log.Error("user memory part refused", "err", err)
		return lib.Part{}, false, false
	}
	// The profile is the person's, not an incarnation's: whichever
	// incarnation the turn lands on gets it when its query answered.
	return part, r.standingRan && standingOK, true
}

// abandonUserMemoryRecall ends a recall its turn never joined: the turn was
// refused after the recall started. Its calls are stopped and it is counted
// as abandoned. A joined recall, or none, is left alone.
func (g *Gateway) abandonUserMemoryRecall(r *memoryRecall) {
	if r == nil || r.joined {
		return
	}
	r.joined = true
	r.cancel()
	g.metrics.userMemoryRecalled(recallOutcomeAbandoned)
}

// buildUserMemory turns the two queries' results into the part. Items are
// standing first, then topical, deduplicated by Hindsight id, and cut to the
// part's caps whole: an item never goes in truncated, and a note over the
// per-item cap is left out.
func buildUserMemory(scope usermemory.Scope, standing, topical []memory.HindsightRecallResult, errs []error, timedOut bool) (lib.UserMemory, string) {
	um := lib.UserMemory{Version: lib.UserMemoryVersion, Scope: lib.UserMemoryScopeShared}
	if scope.Personal() {
		um.Scope = lib.UserMemoryScopePersonal
	}
	seen := map[string]bool{}
	ids := map[string]bool{}
	total := 0
	add := func(res []memory.HindsightRecallResult, standing bool) {
		for _, h := range res {
			text := strings.TrimSpace(h.Text)
			key := h.ID
			if key == "" {
				key = text
			}
			if text == "" || len(text) > lib.UserMemoryItemTextCap || seen[key] || len(um.Items) >= lib.UserMemoryMaxItems || total+len(text) > lib.UserMemoryTextCap {
				continue
			}
			itemScope, ok := userMemoryItemScope(scope, h.Tags)
			if !ok {
				continue
			}
			seen[key] = true
			total += len(text)
			um.Items = append(um.Items, lib.UserMemoryItem{
				ID:       userMemoryItemID(h, len(um.Items), ids),
				Scope:    itemScope,
				Saved:    userMemorySavedDate(h.MentionedAt),
				Standing: standing,
				Text:     text,
			})
		}
	}
	add(standing, true)
	add(topical, false)
	switch {
	case len(um.Items) > 0:
		um.Status = lib.UserMemoryFound
		return um, recallOutcomeFound
	case timedOut:
		um.Status = lib.UserMemoryUnreachable
		return um, recallOutcomeTimeout
	case len(errs) > 0:
		um.Status = lib.UserMemoryUnreachable
		if errors.Is(errors.Join(errs...), context.DeadlineExceeded) {
			return um, recallOutcomeTimeout
		}
		return um, recallOutcomeError
	default:
		um.Status = lib.UserMemoryNoMatch
		return um, recallOutcomeNoMatch
	}
}

// userMemoryItemScope says whose a recalled note is, and refuses one this
// turn's scope must not carry: a note the scoped recall should never have
// returned (no tag this turn may read) is dropped, not trusted.
func userMemoryItemScope(scope usermemory.Scope, tags []string) (string, bool) {
	personal, shared := false, false
	for _, t := range tags {
		switch {
		case scope.UserTag != "" && t == scope.UserTag:
			personal = true
		case t == usermemory.SharedTag:
			shared = true
		}
	}
	switch {
	case personal && scope.Personal():
		return lib.UserMemoryItemYou, true
	case shared:
		return lib.UserMemoryItemTeam, true
	default:
		return "", false
	}
}

// userMemoryItemID is a short id for the note: a prefix of its Hindsight
// id, or its position when that is missing or collides.
func userMemoryItemID(h memory.HindsightRecallResult, n int, used map[string]bool) string {
	id := h.ID
	if len(id) > userMemoryItemIDLen {
		id = id[:userMemoryItemIDLen]
	}
	if !lib.ValidUserMemoryItemID(id) || used[id] {
		id = fmt.Sprintf("n%d", n+1)
	}
	used[id] = true
	return id
}

// userMemorySavedDate is the YYYY-MM-DD part of a Hindsight timestamp, or
// "" when it doesn't start with one.
func userMemorySavedDate(ts string) string {
	if len(ts) < len(time.DateOnly) {
		return ""
	}
	d := ts[:len(time.DateOnly)]
	if _, err := time.Parse(time.DateOnly, d); err != nil {
		return ""
	}
	return d
}

// newUserMemoryRecaller builds the gateway's Hindsight client when recall
// is on and the install runs Hindsight, and nil otherwise.
func newUserMemoryRecaller(cfg *Config) userMemoryRecaller {
	if !cfg.UserMemoryRecall || cfg.HindsightAPIURL == "" {
		return nil
	}
	return memory.NewHindsightClient(cfg.HindsightAPIURL, userMemoryBank)
}
