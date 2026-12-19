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

// Pre-turn conversational memory recall on the session route. The gateway is
// the only component that holds the verified requester and conversation
// audience, so it classifies each human session turn with usermemory.Classify,
// recalls only the notes permitted for that scope, sanitizes them, and
// attaches a bounded lib.UserMemoryPayload data part to the submission.
//
// Fail-open on transport/store errors: a missing bucket, timeout, or store
// error never delays or blocks a turn. Fail-closed on scope: personal notes
// are recalled and attached ONLY when scope.Personal() holds.
//
// Logs carry only the task id, correlation id, scope state, entry count, and
// fixed error reason tokens — never user tags, note text, query text, or raw
// store error strings that may embed a user key.
const (
	// userMemoryRecallTimeout bounds one pre-turn store Recall call in file
	// mode; userMemoryHindsightRecallTimeout gives Hindsight HTTP+embedding
	// recall slightly more headroom while still bounding turn submission.
	userMemoryRecallTimeout          = 2 * time.Second
	userMemoryHindsightRecallTimeout = 4 * time.Second
	// userMemoryRecallCooldown pauses pre-turn recall briefly after a timeout
	// so consecutive turns do not each stall for userMemoryRecallTimeout.
	userMemoryRecallCooldown = 30 * time.Second
	// userMemoryMaxQueryBytes bounds the turn query passed to Store.Recall,
	// matching projectQueryTextCap in project_recall.go.
	userMemoryMaxQueryBytes = 2048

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
)

// newUserMemoryStore wires the gateway's conversational memory store for cfg.
// File mode opens lib.UserMemoryBucket lazily per operation via
// usermemory.NewKVStoreFromOpener so boot never blocks on bucket creation and
// handles survive terminal NATS reconnects. Hindsight mode connects to
// cfg.HindsightAPIURL on usermemory.DefaultHindsightBankID.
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

// injectEvalMemoryAllowed reports whether ts qualifies for eval-only per-user
// memory attribution on an armed inject door. Never true on customer doors
// (InjectListen == "" or injectPM == nil), and only true when ts arrived on
// the inject door with a verified eval: principal from A2A_INJECT_PRINCIPAL_MAP.
func (g *Gateway) injectEvalMemoryAllowed(ts taskStart) bool {
	if g.cfg == nil || g.cfg.InjectListen == "" || g.injectPM == nil {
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

// userMemoryTurn maps one gateway taskStart and its SessionRecord into the
// classifier's input. It reads identity and audience from ts.Authority (never
// fabricating missing values) and carries every author known to have spoken in
// the current session so a multi-author pod fails closed to unattributable.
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

	requester := usermemory.Author{
		Backend: ts.Requester.Backend,
		Subject: ts.Requester.Subject,
	}
	var steerAuthors []usermemory.Author
	for _, a := range ts.SteerAuthors {
		steerAuthors = append(steerAuthors, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
	}
	overflow := ts.SteerAuthorsOverflow
	if rec != nil {
		authors, unknown, _ := delegateAuthors(rec, ts.Requester)
		for _, a := range authors {
			steerAuthors = append(steerAuthors, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
		}
		overflow = overflow || unknown
	}

	return usermemory.Turn{
		Kind:                       kind,
		Principal:                  ts.Authority.Requester.Principal,
		Backend:                    ts.Authority.Requester.Backend,
		VerifiedBy:                 ts.Authority.Requester.VerifiedBy,
		Conversation:               ts.Authority.Audience.Conversation,
		AudienceKind:               audienceKind,
		Requester:                  requester,
		SteerAuthors:               steerAuthors,
		AuthorsOverflow:            overflow,
		AllowInjectEvalAttribution: g.injectEvalMemoryAllowed(ts),
	}
}

// userMemoryEnabledPart returns the lib.UserMemoryEnabledPart advertising that
// conversational memory tools are armed for this human session turn, or false
// when memory is off, unconfigured, or the turn's scope carries no memory.
func (g *Gateway) userMemoryEnabledPart(rec *SessionRecord, ts taskStart, ownSession bool) (lib.Part, bool) {
	if g.cfg == nil || g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff {
		return lib.Part{}, false
	}
	if g.userMemoryStore == nil {
		return lib.Part{}, false
	}
	if !ownSession || ts.Route != nil || ts.Role != "" ||
		ts.Scheduled || ts.ScheduledRun != "" || ts.Authority.Trigger != nil {
		return lib.Part{}, false
	}
	scope := usermemory.Classify(g.userMemoryTurn(rec, ts, ownSession))
	if !scope.Shared() || scope.State == usermemory.StateUnattended {
		return lib.Part{}, false
	}
	part, err := lib.UserMemoryEnabledPart(lib.UserMemoryEnabled{State: string(scope.State)})
	if err != nil {
		return lib.Part{}, false
	}
	return part, true
}

// userMemoryRecallPart recalls permitted conversational memories for a human
// session turn and returns the encoded lib.UserMemoryPart, or false when
// memory is off, the turn's scope recalls nothing, no notes match, or recall
// fails.
func (g *Gateway) userMemoryRecallPart(ctx context.Context, rec *SessionRecord, ts taskStart, ownSession bool, taskID, correlationID string) (lib.Part, bool) {
	if g.cfg == nil || g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff {
		return lib.Part{}, false
	}
	if g.userMemoryStore == nil {
		return lib.Part{}, false
	}
	if !ownSession || ts.Route != nil || ts.Role != "" {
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
		g.log.Warn(userMemoryLogFailed,
			lib.LogKeyTask, taskID, correlationAttr(correlationID),
			userMemoryLogState, string(scope.State), userMemoryLogReason, reason)
		return lib.Part{}, false
	}

	payload := buildUserMemoryPayload(scope, res.Notes)
	if len(payload.Entries) == 0 {
		return lib.Part{}, false
	}
	part, ok := encodeUserMemoryPayload(payload)
	if !ok {
		g.log.Warn(userMemoryLogEncodeFailed,
			lib.LogKeyTask, taskID, correlationAttr(correlationID),
			userMemoryLogState, string(scope.State))
		return lib.Part{}, false
	}
	g.log.Info(userMemoryLogRecalled,
		lib.LogKeyTask, taskID, correlationAttr(correlationID),
		userMemoryLogState, payload.State, userMemoryLogEntries, len(payload.Entries))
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
		sanitized := lib.NeutralizeUserMemory(n.Text)
		text := strings.TrimSpace(truncateBytes(strings.TrimSpace(sanitized), lib.UserMemoryMaxEntryBytes))
		if text == "" {
			continue
		}
		if totalBytes+len(text) > lib.UserMemoryMaxTotalBytes {
			break
		}
		entry := lib.UserMemoryEntry{
			ID:    sanitizeUserMemoryID(n.ID),
			Scope: entryScope,
			Text:  text,
		}
		if !n.UpdatedAt.IsZero() {
			entry.UpdatedAt = n.UpdatedAt.UTC().Format(time.RFC3339)
		}
		payload.Entries = append(payload.Entries, entry)
		totalBytes += len(text)
	}
	return payload
}

// encodeUserMemoryPayload builds a validated userMemory Part, dropping
// trailing entries if heavy JSON escaping pushes the serialized form past
// lib.UserMemoryMaxEncodedBytes.
func encodeUserMemoryPayload(payload lib.UserMemoryPayload) (lib.Part, bool) {
	for len(payload.Entries) > 0 {
		part, err := lib.UserMemoryPart(payload)
		if err == nil {
			return part, true
		}
		payload.Entries = payload.Entries[:len(payload.Entries)-1]
	}
	return lib.Part{}, false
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

// userMemoryErrorName maps a store error to a fixed log token so raw error
// text (which may include a user's KV key) never reaches gateway logs.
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
