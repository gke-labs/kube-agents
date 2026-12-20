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
// non-detached, non-terminal human session turn owned by that pod, classifies
// the turn's usermemory.Scope from the gateway's own session record and
// attribution, releases the session lock, and serves the operation through
// g.userMemoryStore.
//
// Logs carry only fixed tokens, task/correlation IDs, pod name, operation,
// scope name, state, and counts — never note text, queries, user tags, or raw
// store error strings.
const (
	userMemoryAskRetry      = 10 * time.Second
	userMemoryRPCTimeout    = 10 * time.Second
	userMemoryAsksInFlight  = 32
	userMemoryAsksPerPodMax = 4

	userMemoryRPCErrMalformed      = "invalid memory request"
	userMemoryRPCErrDisabled       = "conversational memory is disabled"
	userMemoryRPCErrNotThisPods    = "the turn is not active on this pod"
	userMemoryRPCErrTaskRead       = "the turn could not be verified"
	userMemoryRPCErrTurnEnded      = "the turn has ended"
	userMemoryRPCErrNotHumanTurn   = "conversational memory tools are unavailable for delegated, wake, profile, or scheduled turns"
	userMemoryRPCErrNoRequester    = "the turn has no verified requester"
	userMemoryRPCErrPersonalGroup  = "personal memory is unavailable in a shared conversation; tell the user nothing was saved and that personal facts can be saved in a direct message (do not save personal facts to shared memory or mention internal scope names)"
	userMemoryRPCErrPersonalUnattr = "personal memory is unavailable because the speaker cannot be attributed to a single verified person"
	userMemoryRPCErrSharedUnavail  = "shared memory is unavailable for this turn"
	userMemoryRPCErrForgetAllScope = "forget_all clears only your personal memories; use forget with a specific note id to remove a shared note"
	userMemoryRPCErrInvalidScope   = "scope must be \"personal\" or \"shared\""
	userMemoryRPCErrEmptyNote      = "memory note text is empty"
	userMemoryRPCErrEmptyQuery     = "forget id is empty"
	userMemoryRPCErrNoteTooLarge   = "memory note exceeds the maximum allowed length"
	userMemoryRPCErrLimitReached   = "memory note limit reached; forget older notes before saving more"
	userMemoryRPCErrRecordTooLarge = "memory storage limit reached; forget older notes before saving more"
	userMemoryRPCErrStoreFailed    = "memory store request failed"
	userMemoryRPCErrBusy           = "too many concurrent memory requests for this pod; try again"

	userMemoryRPCLogOp      = "op"
	userMemoryRPCLogScope   = "scope"
	userMemoryRPCLogRemoved = "removed"
	userMemoryRPCLogPod     = "pod"
)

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

var errUserMemoryAskRefused = errors.New("the server refused the user memory ask subscription (permissions violation)")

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
					g.log.Info("user memory ask dropped: no reply subject in the pod's own namespace", "subject", m.Subject)
					return
				}
				if !inFlight.take(pod) {
					g.log.Info("user memory ask dropped: pod or gateway in-flight limit reached", userMemoryRPCLogPod, pod)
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
						g.log.Warn("user memory answer not encodable", userMemoryRPCLogPod, pod, "err", err)
						data, err = lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{Error: userMemoryRPCErrStoreFailed})
						if err != nil {
							return
						}
					}
					if ctx.Err() != nil {
						return
					}
					if err := m.Respond(data); err != nil {
						g.log.Warn("user memory answer failed", userMemoryRPCLogPod, pod, "err", err)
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
			g.log.Warn("user memory ask subscription failed; retrying", "err", err, "in", userMemoryAskRetry)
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
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+lib.UserMemoryAskWildcard+"\"")
}

func userMemoryPodMatches(rec *SessionRecord, pod string) bool {
	if rec == nil || pod == "" {
		return false
	}
	if rec.PodName == pod || rec.warmClaim == pod {
		return true
	}
	// On a cold spawn, ensureSessionPod writes rec.PodName shortly after
	// startTaskWith publishes the submission to rec.BusSession (the minted pod
	// name). Because authcallout attests pod from Kubernetes TokenReview and
	// ref.Addressee is checked against pod too, a pod matching rec.BusSession
	// before rec.PodName lands is strictly this incarnation's pod.
	return rec.PodName == "" && rec.BusSession == pod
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

func (g *Gateway) resolveUserMemoryRPCTask(ctx context.Context, pod, taskID string) (scope usermemory.Scope, correlationID, refusal string) {
	key, err := g.lookupTaskSession(ctx, taskID)
	if err != nil {
		return usermemory.Scope{}, "", userMemoryRPCErrTaskRead
	}
	if key == "" {
		return usermemory.Scope{}, "", userMemoryRPCErrNotThisPods
	}
	if pre, err := g.reg.Get(ctx, key); err == nil && pre != nil && pre.PodName != "" && !userMemoryPodMatches(pre, pod) {
		return usermemory.Scope{}, "", userMemoryRPCErrNotThisPods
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
		return usermemory.Scope{}, "", userMemoryRPCErrTaskRead
	}
	if rec == nil || rec.BusSession == "" || !userMemoryPodMatches(rec, pod) {
		return usermemory.Scope{}, "", userMemoryRPCErrNotThisPods
	}

	idx := -1
	for j := range rec.Tasks {
		if rec.Tasks[j].ID == taskID {
			idx = j
			break
		}
	}
	if idx < 0 {
		return usermemory.Scope{}, "", userMemoryRPCErrNotThisPods
	}
	ref := rec.Tasks[idx]
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID || rec.ActiveTask.Detached ||
		ref.TerminalObserved || ref.Canceled {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrTurnEnded
	}
	if ref.Addressee != pod {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrNotThisPods
	}
	if ref.Role != "" || ref.Tier != "" || ref.Scope != "" ||
		ref.Scheduled || ref.ScheduledRun != "" ||
		ref.TriggerStream != "" || ref.TriggerOrigin != "" || ref.TriggerScript != "" {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrNotHumanTurn
	}
	if ref.Requester == nil || len(ref.Attribution) == 0 {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrNoRequester
	}
	auth, err := AuthorityFromAttribution(ref.Attribution)
	if err != nil {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrNoRequester
	}
	if auth.Via != nil || auth.Trigger != nil {
		return usermemory.Scope{}, ref.CorrelationID, userMemoryRPCErrNotHumanTurn
	}
	return usermemory.Classify(g.userMemoryTurnFromTaskRef(rec, ref, auth)), ref.CorrelationID, ""
}

func personalRefusalMessage(scope usermemory.Scope) string {
	if scope.State == usermemory.StateSharedSpace || scope.Reason == usermemory.ReasonGroup {
		return userMemoryRPCErrPersonalGroup
	}
	return userMemoryRPCErrPersonalUnattr
}

func userMemoryStoreErrorMessage(err error, scope usermemory.Scope) string {
	switch {
	case errors.Is(err, usermemory.ErrPersonalUnavailable):
		return personalRefusalMessage(scope)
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

func buildUserMemoryRPCEntries(scope usermemory.Scope, target usermemory.NoteScope, notes []usermemory.Note) []lib.UserMemoryEntry {
	entries := make([]lib.UserMemoryEntry, 0, min(len(notes), lib.UserMemoryMaxEntries))
	totalBytes := 0
	for _, n := range notes {
		if len(entries) >= lib.UserMemoryMaxEntries {
			break
		}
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
		if totalBytes+len(entry.Text) > lib.UserMemoryMaxTotalBytes {
			break
		}
		entries = append(entries, entry)
		totalBytes += len(entry.Text)
	}
	return fitUserMemoryRPCEntries(entries)
}

// fitUserMemoryRPCEntries drops trailing entries if JSON escaping (for example
// `<`, `>`, `&` expanding to `\u003c`) pushes the serialized answer past
// lib.UserMemoryAnswerMaxBytes.
func fitUserMemoryRPCEntries(entries []lib.UserMemoryEntry) []lib.UserMemoryEntry {
	for len(entries) > 0 {
		if _, err := lib.MarshalUserMemoryAnswer(lib.UserMemoryAnswer{OK: true, Entries: entries}); err == nil {
			return entries
		}
		entries = entries[:len(entries)-1]
	}
	return entries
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
	scope, correlationID, refusal := g.resolveUserMemoryRPCTask(ctx, pod, ask.Task)
	if refusal != "" {
		g.log.Info("user memory ask refused",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogReason, refusal)
		return lib.UserMemoryAnswer{Error: refusal}
	}

	target := usermemory.NoteScope(ask.Scope)
	if target == "" {
		target = usermemory.NoteScopePersonal
	}
	if target != usermemory.NoteScopePersonal && target != usermemory.NoteScopeShared {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrInvalidScope}
	}
	if ask.Op == lib.UserMemoryOpForgetAll && target != usermemory.NoteScopePersonal {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrForgetAllScope}
	}
	if target == usermemory.NoteScopePersonal && !scope.Personal() {
		g.log.Info("user memory personal op refused",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{Error: personalRefusalMessage(scope)}
	}
	if target == usermemory.NoteScopeShared && !scope.Shared() {
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrSharedUnavail}
	}

	switch ask.Op {
	case lib.UserMemoryOpRemember:
		note, err := g.userMemoryStore.Remember(ctx, scope, target, ask.Text)
		if err != nil {
			g.log.Warn("user memory remember failed",
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope)}
		}
		entry, ok := sanitizeUserMemoryRPCNote(note)
		if !ok {
			return lib.UserMemoryAnswer{Error: userMemoryRPCErrStoreFailed}
		}
		g.log.Info("user memory saved",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{OK: true, Note: &entry}

	case lib.UserMemoryOpList:
		notes, err := g.userMemoryStore.ListScoped(ctx, scope, target)
		if err != nil {
			g.log.Warn("user memory list failed",
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope)}
		}
		entries := buildUserMemoryRPCEntries(scope, target, notes)
		g.log.Info("user memory listed",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State), userMemoryLogEntries, len(entries))
		return lib.UserMemoryAnswer{OK: true, Entries: entries}

	case lib.UserMemoryOpForget:
		removed, err := g.userMemoryStore.ForgetScoped(ctx, scope, target, ask.ID)
		if err != nil {
			g.log.Warn("user memory forget failed",
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
				userMemoryLogState, string(scope.State), userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope)}
		}
		g.log.Info("user memory forgot",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogScope, string(target),
			userMemoryLogState, string(scope.State), userMemoryRPCLogRemoved, removed)
		return lib.UserMemoryAnswer{OK: true, Removed: removed}

	case lib.UserMemoryOpForgetAll:
		if err := g.userMemoryStore.ForgetAll(ctx, scope); err != nil {
			g.log.Warn("user memory forget_all failed",
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State),
				userMemoryLogReason, userMemoryErrorName(err))
			return lib.UserMemoryAnswer{Error: userMemoryStoreErrorMessage(err, scope)}
		}
		g.log.Info("user memory forgot all personal notes",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{OK: true}

	default:
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrMalformed}
	}
}
