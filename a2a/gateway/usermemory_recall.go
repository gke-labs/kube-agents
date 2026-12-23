package gateway

import (
	"context"
	"errors"
	"strings"
	"time"
	"unicode"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// Pre-turn conversational memory recall on the session route. The gateway
// classifies each human session turn with usermemory.Classify, recalls only
// permitted notes, neutralizes them, and attaches a bounded lib.UserMemoryPart.
// Fail-open on transport/store errors; fail-closed on scope. Logs carry only
// fixed tokens, task/correlation IDs, state, and counts.
const (
	userMemoryRecallTimeout          = 2 * time.Second
	userMemoryHindsightRecallTimeout = 4 * time.Second
	userMemoryRecallCooldown         = 30 * time.Second
	userMemoryMaxQueryBytes          = 2048

	userMemoryErrTimeout  = "timeout"
	userMemoryErrNoBucket = "no-bucket"
	userMemoryErrScope    = "scope"
	userMemoryErrStore    = "store"

	userMemoryLogState               = "state"
	userMemoryLogEntries             = "entries"
	userMemoryLogReason              = "reason"
	userMemoryLogSkipped             = "user memory recall skipped; the store missed its last deadline"
	userMemoryLogFailed              = "user memory recall failed; the turn starts without it"
	userMemoryLogRecalled            = "user memory recalled"
	userMemoryLogEncodeFailed        = "user memory part not attached; the turn starts without it"
	userMemoryLogHindsightMissingURL = "conversational memory mode hindsight has no HINDSIGHT_API_URL configured; conversational memory is off"
	userMemoryLogInjectResetListFail = "inject memory reset list failed"
	userMemoryLogInjectResetFail     = "inject memory reset failed"
	injectMemoryResetConversation    = "reset"
)

func newUserMemoryStore(cfg *Config, client *lib.Client) usermemory.Store {
	if cfg == nil {
		return nil
	}
	switch cfg.MemoryMode {
	case MemoryModeFile:
		if client == nil {
			return nil
		}
		return usermemory.NewKVStoreFromOpener(func(ctx context.Context) (jetstream.KeyValue, error) {
			return client.KV(ctx, lib.UserMemoryBucket)
		})
	case MemoryModeHindsight:
		if strings.TrimSpace(cfg.HindsightAPIURL) == "" {
			return nil
		}
		return usermemory.NewHindsightStore(memory.NewHindsightClient(cfg.HindsightAPIURL, usermemory.DefaultHindsightBankID))
	default:
		return nil
	}
}

func (g *Gateway) userMemoryTimeout() time.Duration {
	if g.userMemoryRecallTimeout > 0 {
		return g.userMemoryRecallTimeout
	}
	if g.cfg != nil && g.cfg.MemoryMode == MemoryModeHindsight {
		return userMemoryHindsightRecallTimeout
	}
	return userMemoryRecallTimeout
}

func (g *Gateway) userMemoryCooldown() time.Duration {
	if g.userMemoryRecallCooldown > 0 {
		return g.userMemoryRecallCooldown
	}
	return userMemoryRecallCooldown
}

// turnHasWritePermit reports whether a turn carries a confirmed-change write
// permit; pre-turn memory recall and session memory tools are skipped on such
// turns.
func turnHasWritePermit(changeRequested bool) bool {
	return changeRequested
}

// injectEvalMemoryAllowed opts an armed inject-door turn into per-user memory
// only when it carries a verified eval: principal AND a non-empty memoryScope,
// so ordinary single-conversation evals never share a persistent eval bucket.
func (g *Gateway) injectEvalMemoryAllowed(ts taskStart) bool {
	if g.cfg == nil || g.cfg.InjectListen == "" || g.injectPM == nil || g.ps == nil {
		return false
	}
	if strings.TrimSpace(ts.MemoryScope) == "" {
		return false
	}
	if ts.Authority.Requester.Backend != injectBackend ||
		ts.Authority.Requester.VerifiedBy != injectVerifiedBy ||
		!strings.HasPrefix(ts.Authority.Audience.Conversation, injectKeyPrefix) {
		return false
	}
	suffix, ok := strings.CutPrefix(strings.TrimSpace(ts.Principal), injectEvalPrincipalPrefix)
	return ok && strings.TrimSpace(suffix) != ""
}

func (g *Gateway) userMemoryPrincipalFor(authorityPrincipal, rawPrincipal, memoryScope string, allowInject bool) string {
	scope := strings.TrimSpace(memoryScope)
	if allowInject && scope != "" && rawPrincipal != "" && g.ps != nil {
		return g.ps.Hash(rawPrincipal + injectMemoryScopeSep + scope)
	}
	return authorityPrincipal
}

func (g *Gateway) resetInjectUserMemory(ctx context.Context, author, memoryScope string) (int, error) {
	if g.cfg == nil || g.cfg.InjectListen == "" || g.injectPM == nil || g.ps == nil {
		return 0, errInjectAuthorUnknown
	}
	rawPrincipal := g.resolveInjectPrincipal(author)
	if rawPrincipal == "" {
		return 0, errInjectAuthorUnknown
	}
	if g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff || g.userMemoryStore == nil {
		return 0, nil
	}
	principal := g.ps.Hash(rawPrincipal)
	if memoryScope != "" {
		principal = g.ps.Hash(rawPrincipal + injectMemoryScopeSep + memoryScope)
	}
	scope := usermemory.Classify(usermemory.Turn{
		Kind: usermemory.TurnHuman, Principal: principal, Backend: injectBackend, VerifiedBy: injectVerifiedBy,
		Conversation: injectKeyPrefix + injectMemoryResetConversation, AudienceKind: injectConversationKind,
		AllowInjectEvalAttribution: true,
	})
	if !scope.Personal() {
		return 0, nil
	}
	notes, err := g.userMemoryStore.ListScoped(ctx, scope, usermemory.NoteScopePersonal)
	if err != nil && !errors.Is(err, jetstream.ErrBucketNotFound) {
		g.log.Warn(userMemoryLogInjectResetListFail, userMemoryLogReason, userMemoryErrorName(err))
		return 0, err
	}
	if err := g.userMemoryStore.ForgetAll(ctx, scope); err != nil {
		if errors.Is(err, jetstream.ErrBucketNotFound) {
			return 0, nil
		}
		g.log.Warn(userMemoryLogInjectResetFail, userMemoryLogReason, userMemoryErrorName(err))
		return 0, err
	}
	return len(notes), nil
}

func (g *Gateway) userMemoryTurn(rec *SessionRecord, ts taskStart, ownSession bool) usermemory.Turn {
	var kind usermemory.TurnKind
	switch {
	case ts.Role == taskRoleWake:
		kind = usermemory.TurnWake
	case ts.Role == taskRoleChild || ts.Route != nil || ts.Authority.Via != nil:
		kind = usermemory.TurnChild
	case ts.Scheduled || ts.ScheduledRun != "" || ts.Authority.Trigger != nil:
		kind = usermemory.TurnScheduled
	case ownSession && ts.Role == "":
		kind = usermemory.TurnHuman
	}
	audienceKind := ts.Authority.Audience.Kind
	if rec != nil && rec.Kind == sessionKindGroup {
		audienceKind = sessionKindGroup
	}
	steerAuthors, overflow := collectUserMemoryAuthors(rec, ts.Requester, ts.SteerAuthors, ts.SteerAuthorsOverflow)
	allowInject := g.injectEvalMemoryAllowed(ts)
	return usermemory.Turn{
		Kind:                       kind,
		Principal:                  g.userMemoryPrincipalFor(ts.Authority.Requester.Principal, ts.Principal, ts.MemoryScope, allowInject),
		Backend:                    ts.Authority.Requester.Backend,
		VerifiedBy:                 ts.Authority.Requester.VerifiedBy,
		Conversation:               ts.Authority.Audience.Conversation,
		AudienceKind:               audienceKind,
		Requester:                  usermemory.Author{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject},
		SteerAuthors:               steerAuthors,
		AuthorsOverflow:            overflow,
		AllowInjectEvalAttribution: allowInject,
	}
}

func collectUserMemoryAuthors(rec *SessionRecord, req TaskRequester, steers []TaskRequester, overflow bool) ([]usermemory.Author, bool) {
	out := make([]usermemory.Author, 0, len(steers))
	for _, a := range steers {
		out = append(out, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
	}
	if rec != nil {
		authors, unknown, _ := delegateAuthors(rec, req)
		for _, a := range authors {
			out = append(out, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
		}
		overflow = overflow || unknown
	}
	return out, overflow
}

func (g *Gateway) userMemoryRecallPart(ctx context.Context, rec *SessionRecord, ts taskStart, ownSession bool, taskID, correlationID string) (lib.Part, bool) {
	if g.cfg == nil || g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff || g.userMemoryStore == nil {
		return lib.Part{}, false
	}
	if !ownSession || ts.Route != nil || ts.Role != "" || turnHasWritePermit(ts.ChangeRequested) {
		return lib.Part{}, false
	}
	scope := usermemory.Classify(g.userMemoryTurn(rec, ts, ownSession))
	if len(scope.RecallTags()) == 0 {
		return lib.Part{}, false
	}
	if until := g.userMemoryPausedUntil.Load(); until != 0 && time.Now().UnixNano() < until {
		g.log.Info(userMemoryLogSkipped, lib.LogKeyTask, taskID, correlationAttr(correlationID), userMemoryLogState, string(scope.State))
		return lib.Part{}, false
	}
	query := strings.TrimSpace(truncateBytes(strings.TrimSpace(ts.Text), userMemoryMaxQueryBytes))
	rctx, cancel := context.WithTimeout(ctx, g.userMemoryTimeout())
	defer cancel()
	res, err := g.userMemoryStore.Recall(rctx, scope, query)
	if err != nil {
		reason := userMemoryErrorName(err)
		if reason == userMemoryErrTimeout && ctx.Err() == nil {
			g.userMemoryPausedUntil.Store(time.Now().Add(g.userMemoryCooldown()).UnixNano())
		}
		g.log.Warn(userMemoryLogFailed, lib.LogKeyTask, taskID, correlationAttr(correlationID),
			userMemoryLogState, string(scope.State), userMemoryLogReason, reason)
		return lib.Part{}, false
	}
	payload := buildUserMemoryPayload(scope, res.Notes)
	if len(payload.Entries) == 0 {
		return lib.Part{}, false
	}
	part, kept, ok := encodeUserMemoryPayload(payload)
	if !ok {
		g.log.Warn(userMemoryLogEncodeFailed, lib.LogKeyTask, taskID, correlationAttr(correlationID), userMemoryLogState, string(scope.State))
		return lib.Part{}, false
	}
	g.log.Info(userMemoryLogRecalled, lib.LogKeyTask, taskID, correlationAttr(correlationID),
		userMemoryLogState, payload.State, userMemoryLogEntries, kept)
	return part, true
}

func buildUserMemoryPayload(scope usermemory.Scope, notes []usermemory.Note) lib.UserMemoryPayload {
	payload := lib.UserMemoryPayload{State: string(scope.State)}
	totalBytes := 0
	for _, n := range notes {
		if len(payload.Entries) >= lib.UserMemoryMaxEntries {
			break
		}
		var entryScope string
		switch n.Scope {
		case usermemory.NoteScopePersonal:
			if !scope.Personal() {
				continue
			}
			entryScope = lib.UserMemoryScopePersonal
		case usermemory.NoteScopeShared:
			entryScope = lib.UserMemoryScopeShared
		default:
			continue
		}
		text := strings.TrimSpace(truncateBytes(strings.TrimSpace(lib.NeutralizeUserMemory(n.Text)), lib.UserMemoryMaxEntryBytes))
		if text == "" {
			continue
		}
		if totalBytes+len(text) > lib.UserMemoryMaxTotalBytes {
			break
		}
		entry := lib.UserMemoryEntry{ID: sanitizeUserMemoryID(n.ID), Scope: entryScope, Text: text}
		if !n.UpdatedAt.IsZero() {
			entry.UpdatedAt = n.UpdatedAt.UTC().Format(time.RFC3339)
		}
		payload.Entries = append(payload.Entries, entry)
		totalBytes += len(text)
	}
	return payload
}

func encodeUserMemoryPayload(payload lib.UserMemoryPayload) (lib.Part, int, bool) {
	for len(payload.Entries) > 0 {
		if part, err := lib.UserMemoryPart(payload); err == nil {
			return part, len(payload.Entries), true
		}
		payload.Entries = payload.Entries[:len(payload.Entries)-1]
	}
	return lib.Part{}, 0, false
}

func sanitizeUserMemoryID(id string) string {
	id = strings.TrimSpace(id)
	if id == "" || len(id) > lib.UserMemoryMaxIDBytes {
		return ""
	}
	for _, r := range id {
		if unicode.IsControl(r) || unicode.IsSpace(r) {
			return ""
		}
	}
	return id
}

func userMemoryErrorName(err error) string {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return userMemoryErrTimeout
	case errors.Is(err, jetstream.ErrBucketNotFound), errors.Is(err, usermemory.ErrNilBucket):
		return userMemoryErrNoBucket
	case errors.Is(err, usermemory.ErrPersonalUnavailable), errors.Is(err, usermemory.ErrSharedUnavailable), errors.Is(err, usermemory.ErrInvalidScope):
		return userMemoryErrScope
	default:
		return userMemoryErrStore
	}
}
