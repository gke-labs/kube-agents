package gateway

import (
	"context"
	"errors"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// Attested-pod conversational memory RPC handler (#8073).
//
// A session pod sends {op, task, text, id, scope} on memory.session.ask.<pod>
// with a reply subject in memory.session.reply.<pod>.<id>. The pod NEVER
// supplies a user ID or principal tag: the gateway reads the pod name from the
// bus subject (attested by the auth callout), verifies that task is the active,
// non-detached, non-terminal, unblocked human session turn owned by that pod,
// classifies the turn's usermemory.Scope from the gateway's own session record
// and attribution, releases the session lock, and serves the operation through
// g.userMemoryStore.
//
// In v1 (Cut 1), shared team notes are read-only from session turns:
// list_memories may read personal or shared scope, while remember and forget
// are personal-only (refusing scope: shared) and forget_all clears only the
// attributed speaker's personal notes (taking no scope, confirmation guided by
// the session persona).
//
// Logs carry only fixed tokens, task/correlation IDs, pod name, operation,
// scope name, state, and counts — never note text, queries, user tags, or raw
// store error strings.
const (
	userMemoryAskRetry      = 10 * time.Second
	userMemoryRPCTimeout    = 10 * time.Second
	userMemoryAsksInFlight  = 32
	userMemoryAsksPerPodMax = 4

	userMemoryNATSPermsViolation = "Permissions Violation"
	userMemoryNATSSubPrefix      = "Subscription to \""
	userMemoryNATSSubSuffix      = "\""

	userMemoryRPCErrMalformed              = "invalid memory request"
	userMemoryRPCErrDisabled               = "conversational memory is disabled"
	userMemoryRPCErrNotThisPods            = "the turn is not active on this pod"
	userMemoryRPCErrTaskRead               = "the turn could not be verified"
	userMemoryRPCErrTurnEnded              = "the turn has ended"
	userMemoryRPCErrNotHumanTurn           = "conversational memory tools are unavailable for delegated, wake, profile, or scheduled turns"
	userMemoryRPCErrUntrustedTurn          = "conversational memory tools are unavailable on turns carrying a quoted message or pushed report"
	userMemoryRPCErrWritePermitTurn        = "conversational memory tools are unavailable on confirmed-change turns"
	userMemoryRPCErrNoRequester            = "the turn has no verified requester"
	userMemoryRPCErrPersonalGroupRemember  = "personal memory is unavailable in a shared conversation; tell the user nothing was saved and that personal facts can be saved in a direct message (shared team notes are read-only; do not mention internal scope names)"
	userMemoryRPCErrPersonalGroupList      = "personal memory is unavailable in a shared conversation; tell the user personal notes cannot be viewed here and can be viewed in a direct message (shared team notes can still be viewed; do not mention internal scope names)"
	userMemoryRPCErrPersonalGroupForget    = "personal memory is unavailable in a shared conversation; tell the user nothing was changed and that personal notes can be managed in a direct message (shared team notes are read-only; do not mention internal scope names)"
	userMemoryRPCErrPersonalUnattrRemember = "personal memory is unavailable because speaker identity cannot be verified; tell the user plainly that nothing was saved (do not suggest a direct message or mention internal scope names)"
	userMemoryRPCErrPersonalUnattrList     = "personal memory is unavailable because speaker identity cannot be verified; tell the user plainly that personal notes cannot be viewed here (shared team notes can still be viewed; do not suggest a direct message or mention internal scope names)"
	userMemoryRPCErrPersonalUnattrForget   = "personal memory is unavailable because speaker identity cannot be verified; tell the user plainly that nothing was changed (do not suggest a direct message or mention internal scope names)"
	userMemoryRPCErrSharedUnavail          = "shared memory is unavailable for this turn"
	userMemoryRPCErrSharedReadOnly         = "shared team notes are read-only from session turns"
	userMemoryRPCErrForgetAllScope         = "forget_all takes no scope and clears only your personal memories"
	userMemoryRPCErrInvalidScope           = "scope must be \"personal\" or \"shared\""
	userMemoryRPCErrEmptyNote              = "memory note text is empty"
	userMemoryRPCErrEmptyQuery             = "forget id is empty"
	userMemoryRPCErrNoteTooLarge           = "memory note exceeds the maximum allowed length"
	userMemoryRPCErrLimitReached           = "memory note limit reached; forget older notes before saving more"
	userMemoryRPCErrRecordTooLarge         = "memory storage limit reached; forget older notes before saving more"
	userMemoryRPCErrStoreFailed            = "memory store request failed"
	userMemoryRPCErrBusy                   = "too many concurrent memory requests for this pod; try again"

	userMemoryRPCLogOp        = "op"
	userMemoryRPCLogScope     = "scope"
	userMemoryRPCLogRemoved   = "removed"
	userMemoryRPCLogPod       = "pod"
	userMemoryRPCLogTruncated = "truncated"
	userMemoryRPCLogSubject   = "subject"
	userMemoryRPCLogErr       = "err"
	userMemoryRPCLogIn        = "in"

	userMemoryRPCMsgDropBadReply    = "user memory ask dropped: no reply subject in the pod's own namespace"
	userMemoryRPCMsgDropBusy        = "user memory ask dropped: pod or gateway in-flight limit reached"
	userMemoryRPCMsgAnswerBad       = "user memory answer not encodable"
	userMemoryRPCMsgAnswerFail      = "user memory answer failed"
	userMemoryRPCMsgSubRetry        = "user memory ask subscription failed; retrying"
	userMemoryRPCMsgRefused         = "user memory ask refused"
	userMemoryRPCMsgPersonalRefused = "user memory personal op refused"
	userMemoryRPCMsgSharedReadOnly  = "user memory shared write refused: read-only from session turns"
	userMemoryRPCMsgRememberFail    = "user memory remember failed"
	userMemoryRPCMsgSaved           = "user memory saved"
	userMemoryRPCMsgListFail        = "user memory list failed"
	userMemoryRPCMsgListed          = "user memory listed"
	userMemoryRPCMsgForgetFail      = "user memory forget failed"
	userMemoryRPCMsgForgot          = "user memory forgot"
	userMemoryRPCMsgForgetAllFail   = "user memory forget_all failed"
	userMemoryRPCMsgForgotAll       = "user memory forgot all personal notes"
)

var errUserMemoryAskRefused = errors.New("the server refused the user memory ask subscription (permissions violation)")

type userMemoryAsksLimiter struct {
	mu     sync.Mutex
	slots  chan struct{}
	pods   map[string]int
	perPod int
}

func newUserMemoryAsksLimiter(total, perPod int) *userMemoryAsksLimiter {
	return &userMemoryAsksLimiter{
		slots:  make(chan struct{}, total),
		pods:   map[string]int{},
		perPod: perPod,
	}
}

func (l *userMemoryAsksLimiter) take(pod string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.pods[pod] >= l.perPod {
		return false
	}
	select {
	case l.slots <- struct{}{}:
	default:
		return false
	}
	l.pods[pod]++
	return true
}

func (l *userMemoryAsksLimiter) release(pod string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.pods[pod] <= 1 {
		delete(l.pods, pod)
	} else {
		l.pods[pod]--
	}
	<-l.slots
}

// startUserMemoryAsks subscribes to every session pod's conversational memory
// RPC ask on the elected gateway, answering only on the asking pod's own reply
// namespace.
func (g *Gateway) startUserMemoryAsks(ctx context.Context) {
	inFlight := newUserMemoryAsksLimiter(userMemoryAsksInFlight, userMemoryAsksPerPodMax)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isUserMemoryAskRefusal(err) {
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
			sub, err := g.client.SubscribeCore(lib.UserMemoryAskWildcard, func(m *nats.Msg) {
				pod, err := lib.ParseUserMemoryAskSubject(m.Subject)
				if err != nil || !lib.ValidUserMemoryReplySubject(pod, m.Reply) {
					g.log.Info(userMemoryRPCMsgDropBadReply, userMemoryRPCLogSubject, m.Subject)
					return
				}
				if !inFlight.take(pod) {
					g.log.Info(userMemoryRPCMsgDropBusy, userMemoryRPCLogPod, pod)
					if raw, err := lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{Error: userMemoryRPCErrBusy}); err == nil {
						_ = m.Respond(raw)
					}
					return
				}
				go func(m *nats.Msg) {
					defer inFlight.release(pod)
					ans := g.handleUserMemoryAsk(ctx, pod, m.Data)
					if ctx.Err() != nil {
						return
					}
					data, err := lib.MarshalUserMemoryAnswer(ans)
					if err != nil {
						g.log.Warn(userMemoryRPCMsgAnswerBad, userMemoryRPCLogPod, pod, userMemoryRPCLogErr, err)
						data, err = lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{Error: userMemoryRPCErrStoreFailed})
						if err != nil {
							return
						}
					}
					if ctx.Err() != nil {
						return
					}
					if err := m.Respond(data); err != nil {
						g.log.Warn(userMemoryRPCMsgAnswerFail, userMemoryRPCLogPod, pod, userMemoryRPCLogErr, err)
					}
				}(m)
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errUserMemoryAskRefused
				}
			}
			g.log.Warn(userMemoryRPCMsgSubRetry, userMemoryRPCLogErr, err, userMemoryRPCLogIn, userMemoryAskRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(userMemoryAskRetry):
			}
		}
	}()
}

func isUserMemoryAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, userMemoryNATSPermsViolation)) &&
		strings.Contains(text, userMemoryNATSSubPrefix+lib.UserMemoryAskWildcard+userMemoryNATSSubSuffix)
}

func userMemoryPodMatches(rec *SessionRecord, pod string) bool {
	if rec == nil || pod == "" {
		return false
	}
	return rec.PodName == pod || rec.warmClaim == pod
}

func (g *Gateway) userMemoryTurnFromTaskRef(rec *SessionRecord, ref TaskRef, auth Authority) usermemory.Turn {
	audienceKind := auth.Audience.Kind
	if rec != nil && rec.Kind == sessionKindGroup {
		audienceKind = sessionKindGroup
	}
	req := usermemory.Author{
		Backend: ref.Requester.Backend,
		Subject: ref.Requester.Subject,
	}
	var steerAuthors []usermemory.Author
	for _, a := range ref.SteerAuthors {
		steerAuthors = append(steerAuthors, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
	}
	overflow := ref.SteerAuthorsOverflow
	if rec != nil {
		authors, unknown, _ := delegateAuthors(rec, *ref.Requester)
		for _, a := range authors {
			steerAuthors = append(steerAuthors, usermemory.Author{Backend: a.Backend, Subject: a.Subject})
		}
		overflow = overflow || unknown
	}
	allowInject := g.cfg != nil &&
		g.cfg.InjectListen != "" &&
		g.injectPM != nil &&
		ref.InjectEvalAttributed
	principal := auth.Requester.Principal
	if allowInject && ref.InjectMemoryPrincipal != "" {
		principal = ref.InjectMemoryPrincipal
	}
	return usermemory.Turn{
		Kind:                       usermemory.TurnHuman,
		Principal:                  principal,
		Backend:                    auth.Requester.Backend,
		VerifiedBy:                 auth.Requester.VerifiedBy,
		Conversation:               auth.Audience.Conversation,
		AudienceKind:               audienceKind,
		Requester:                  req,
		SteerAuthors:               steerAuthors,
		AuthorsOverflow:            overflow,
		AllowInjectEvalAttribution: allowInject,
	}
}

type resolvedUserMemoryTask struct {
	scope         usermemory.Scope
	correlationID string
}

func (g *Gateway) resolveUserMemoryRPCTask(ctx context.Context, pod, taskID string) (resolvedUserMemoryTask, string) {
	key, err := g.lookupTaskSession(ctx, taskID)
	if err != nil {
		return resolvedUserMemoryTask{}, userMemoryRPCErrTaskRead
	}
	if key == "" {
		return resolvedUserMemoryTask{}, userMemoryRPCErrNotThisPods
	}
	if pre, err := g.reg.Get(ctx, key); err == nil && pre != nil && pre.PodName != "" && !userMemoryPodMatches(pre, pod) {
		return resolvedUserMemoryTask{}, userMemoryRPCErrNotThisPods
	}

	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()

	var rec *SessionRecord
	if err := withRetry(kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, key)
		return e
	}); err != nil {
		return resolvedUserMemoryTask{}, userMemoryRPCErrTaskRead
	}
	if rec == nil || rec.BusSession == "" {
		return resolvedUserMemoryTask{}, userMemoryRPCErrNotThisPods
	}
	if rec.PodName == "" {
		// Match handleSessionCredentialAsk: a healthy cold spawn persists
		// PodName before releasing the session lock; an empty PodName here
		// means post-spawn persistence failed or handover occurred mid-spawn
		// (leaving SessionAuthors/taint unseeded), so fail closed.
		return resolvedUserMemoryTask{}, userMemoryRPCErrTaskRead
	}
	if !userMemoryPodMatches(rec, pod) {
		return resolvedUserMemoryTask{}, userMemoryRPCErrNotThisPods
	}

	idx := -1
	for j := range rec.Tasks {
		if rec.Tasks[j].ID == taskID {
			idx = j
			break
		}
	}
	if idx < 0 {
		return resolvedUserMemoryTask{}, userMemoryRPCErrNotThisPods
	}
	ref := rec.Tasks[idx]
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID || rec.ActiveTask.Detached ||
		ref.TerminalObserved || ref.Canceled {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrTurnEnded
	}
	if ref.Addressee != pod {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrNotThisPods
	}
	if ref.Role != "" || ref.Tier != "" || ref.Scope != "" ||
		ref.Scheduled || ref.ScheduledRun != "" ||
		ref.TriggerStream != "" || ref.TriggerOrigin != "" || ref.TriggerScript != "" {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrNotHumanTurn
	}
	if ref.MemoryWritesBlocked || incarnationMemoryWritesBlocked(rec) {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrUntrustedTurn
	}
	if ref.ChangeRequested {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrWritePermitTurn
	}
	if ref.Requester == nil || len(ref.Attribution) == 0 {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrNoRequester
	}
	auth, err := AuthorityFromAttribution(ref.Attribution)
	if err != nil {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrNoRequester
	}
	if auth.Via != nil || auth.Trigger != nil {
		return resolvedUserMemoryTask{correlationID: ref.CorrelationID}, userMemoryRPCErrNotHumanTurn
	}
	scope := usermemory.Classify(g.userMemoryTurnFromTaskRef(rec, ref, auth))
	return resolvedUserMemoryTask{
		scope:         scope,
		correlationID: ref.CorrelationID,
	}, ""
}

func personalRefusalMessage(scope usermemory.Scope, op string) string {
	if scope.State == usermemory.StateSharedSpace || scope.Reason == usermemory.ReasonGroup {
		switch op {
		case lib.UserMemoryOpList:
			return userMemoryRPCErrPersonalGroupList
		case lib.UserMemoryOpForget, lib.UserMemoryOpForgetAll:
			return userMemoryRPCErrPersonalGroupForget
		default:
			return userMemoryRPCErrPersonalGroupRemember
		}
	}
	switch op {
	case lib.UserMemoryOpList:
		return userMemoryRPCErrPersonalUnattrList
	case lib.UserMemoryOpForget, lib.UserMemoryOpForgetAll:
		return userMemoryRPCErrPersonalUnattrForget
	default:
		return userMemoryRPCErrPersonalUnattrRemember
	}
}

func userMemoryStoreErrorMessage(err error, scope usermemory.Scope, op string) string {
	switch {
	case errors.Is(err, usermemory.ErrPersonalUnavailable):
		return personalRefusalMessage(scope, op)
	case errors.Is(err, usermemory.ErrSharedUnavailable):
		return userMemoryRPCErrSharedUnavail
	case errors.Is(err, usermemory.ErrInvalidScope):
		return userMemoryRPCErrInvalidScope
	case errors.Is(err, usermemory.ErrEmptyNote):
		return userMemoryRPCErrEmptyNote
	case errors.Is(err, usermemory.ErrEmptyQuery):
		return userMemoryRPCErrEmptyQuery
	case errors.Is(err, usermemory.ErrNoteTooLarge):
		return userMemoryRPCErrNoteTooLarge
	case errors.Is(err, usermemory.ErrNoteLimitReached):
		return userMemoryRPCErrLimitReached
	case errors.Is(err, usermemory.ErrRecordTooLarge):
		return userMemoryRPCErrRecordTooLarge
	default:
		return userMemoryRPCErrStoreFailed
	}
}

func sanitizeUserMemoryRPCNote(n usermemory.Note) (lib.UserMemoryEntry, bool) {
	var scopeStr string
	switch n.Scope {
	case usermemory.NoteScopePersonal:
		scopeStr = lib.UserMemoryScopePersonal
	case usermemory.NoteScopeShared:
		scopeStr = lib.UserMemoryScopeShared
	default:
		return lib.UserMemoryEntry{}, false
	}
	sanitized := lib.NeutralizeUserMemory(n.Text)
	text := strings.TrimSpace(truncateBytes(strings.TrimSpace(sanitized), lib.UserMemoryMaxEntryBytes))
	if text == "" {
		return lib.UserMemoryEntry{}, false
	}
	entry := lib.UserMemoryEntry{
		ID:    sanitizeUserMemoryID(n.ID),
		Scope: scopeStr,
		Text:  text,
	}
	if !n.UpdatedAt.IsZero() {
		entry.UpdatedAt = n.UpdatedAt.UTC().Format(time.RFC3339)
	}
	return entry, true
}

func buildUserMemoryRPCEntries(scope usermemory.Scope, target usermemory.NoteScope, notes []usermemory.Note) ([]lib.UserMemoryEntry, bool) {
	entries := make([]lib.UserMemoryEntry, 0, min(len(notes), lib.UserMemoryAnswerMaxEntries))
	totalBytes := 0
	truncated := false
	for _, n := range notes {
		if n.Scope != target {
			continue
		}
		if n.Scope == usermemory.NoteScopePersonal && !scope.Personal() {
			continue
		}
		entry, ok := sanitizeUserMemoryRPCNote(n)
		if !ok {
			continue
		}
		if len(entries) >= lib.UserMemoryAnswerMaxEntries || totalBytes+len(entry.Text) > lib.UserMemoryAnswerMaxTotalBytes {
			truncated = true
			break
		}
		entries = append(entries, entry)
		totalBytes += len(entry.Text)
	}
	return fitUserMemoryRPCEntries(entries, truncated)
}

// fitUserMemoryRPCEntries drops trailing entries (and sets truncated) if JSON
// escaping (for example `<`, `>`, `&` expanding to `\u003c`) pushes the
// serialized answer past lib.UserMemoryAnswerMaxBytes.
func fitUserMemoryRPCEntries(entries []lib.UserMemoryEntry, truncated bool) ([]lib.UserMemoryEntry, bool) {
	for len(entries) > 0 {
		if _, err := lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{
			OK:        true,
			Entries:   entries,
			Truncated: truncated,
		}); err == nil {
			return entries, truncated
		}
		entries = entries[:len(entries)-1]
		truncated = true
	}
	return entries, truncated
}

// handleUserMemoryAsk validates pod ownership and active task scope, then
// executes one narrow conversational memory operation via g.userMemoryStore.
func (g *Gateway) handleUserMemoryAsk(ctx context.Context, pod string, data []byte) lib.UserMemoryAnswer {
	ask, err := lib.ParseUserMemoryAsk(data)
	if err != nil {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrMalformed}
	}
	if g.cfg == nil || g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff || g.userMemoryStore == nil {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrDisabled}
	}

	ctx, cancel := context.WithTimeout(ctx, userMemoryRPCTimeout)
	defer cancel()

	// Resolve and verify pod/task ownership under the session lock, then
	// release the lock before calling g.userMemoryStore.
	resolved, refusal := g.resolveUserMemoryRPCTask(ctx, pod, ask.Task)
	scope := resolved.scope
	correlationID := resolved.correlationID
	if refusal != "" {
		g.log.Info(userMemoryRPCMsgRefused,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogReason, refusal)
		return lib.UserMemoryAnswer{Error: refusal}
	}

	if ask.Op == lib.UserMemoryOpForgetAll && ask.Scope != "" {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrForgetAllScope}
	}
	target := usermemory.NoteScope(ask.Scope)
	if target == "" {
		target = usermemory.NoteScopePersonal
	}
	if target != usermemory.NoteScopePersonal && target != usermemory.NoteScopeShared {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrInvalidScope}
	}
	if target == usermemory.NoteScopeShared && (ask.Op == lib.UserMemoryOpRemember || ask.Op == lib.UserMemoryOpForget) {
		g.log.Info(userMemoryRPCMsgSharedReadOnly,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrSharedReadOnly}
	}
	if target == usermemory.NoteScopePersonal && !scope.Personal() {
		g.log.Info(userMemoryRPCMsgPersonalRefused,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{Error: personalRefusalMessage(scope, ask.Op)}
	}
	if target == usermemory.NoteScopeShared && !scope.Shared() {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrSharedUnavail}
	}

	switch ask.Op {
	case lib.UserMemoryOpRemember:
		note, err := g.userMemoryStore.Remember(ctx, scope, target, ask.Text)
		if err != nil {
			g.log.Warn(userMemoryRPCMsgRememberFail,
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope, ask.Op)}
		}
		entry, ok := sanitizeUserMemoryRPCNote(note)
		if !ok {
			return lib.UserMemoryAnswer{Error: userMemoryRPCErrStoreFailed}
		}
		g.log.Info(userMemoryRPCMsgSaved,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{OK: true, Note: &entry}

	case lib.UserMemoryOpList:
		notes, err := g.userMemoryStore.ListScoped(ctx, scope, target)
		if err != nil {
			g.log.Warn(userMemoryRPCMsgListFail,
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope, ask.Op)}
		}
		entries, truncated := buildUserMemoryRPCEntries(scope, target, notes)
		g.log.Info(userMemoryRPCMsgListed,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State), userMemoryLogEntries, len(entries),
			userMemoryRPCLogTruncated, truncated)
		return lib.UserMemoryAnswer{OK: true, Entries: entries, Truncated: truncated}

	case lib.UserMemoryOpForget:
		removed, err := g.userMemoryStore.ForgetScoped(ctx, scope, target, ask.ID)
		if err != nil {
			g.log.Warn(userMemoryRPCMsgForgetFail,
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope, ask.Op)}
		}
		g.log.Info(userMemoryRPCMsgForgot,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State), userMemoryRPCLogRemoved, removed)
		return lib.UserMemoryAnswer{OK: true, Removed: removed}

	case lib.UserMemoryOpForgetAll:
		if err := g.userMemoryStore.ForgetAll(ctx, scope); err != nil {
			g.log.Warn(userMemoryRPCMsgForgetAllFail,
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State),
				userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope, ask.Op)}
		}
		g.log.Info(userMemoryRPCMsgForgotAll,
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{OK: true}

	default:
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrMalformed}
	}
}
