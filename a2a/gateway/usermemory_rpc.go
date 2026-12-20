package gateway

import (
	"context"
	"errors"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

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
	userMemoryAskRetry              = 10 * time.Second
	userMemoryRPCTimeout            = 10 * time.Second
	userMemoryForgetAllConfirmTTL   = 15 * time.Minute
	userMemoryAsksInFlight          = 32
	userMemoryAsksPerPodMax         = 4
	userMemoryConfirmMaxRunes       = 80
	userMemoryConfirmTargetMaxRunes = 160
	userMemoryMinFenceLen           = 3
	userMemoryBacktickChar          = '`'
	userMemoryTildeChar             = '~'
	userMemoryQuotePrefix           = ">"
	userMemoryQuestionMark          = "?"
	userMemoryActorSep              = ":"
	userMemoryLF                    = "\n"
	userMemorySpace                 = " "
	userMemoryRightSingleQuote      = "\u2019"
	userMemoryLeftSingleQuote       = "\u2018"
	userMemoryASCIIApostrophe       = "'"

	userMemoryRPCErrMalformed                  = "invalid memory request"
	userMemoryRPCErrDisabled                   = "conversational memory is disabled"
	userMemoryRPCErrNotThisPods                = "the turn is not active on this pod"
	userMemoryRPCErrTaskRead                   = "the turn could not be verified"
	userMemoryRPCErrTurnEnded                  = "the turn has ended"
	userMemoryRPCErrNotHumanTurn               = "conversational memory tools are unavailable for delegated, wake, profile, or scheduled turns"
	userMemoryRPCErrUntrustedTurn              = "conversational memory tools are unavailable on turns carrying a quoted message or pushed report"
	userMemoryRPCErrWritePermitTurn            = "conversational memory tools are unavailable on confirmed-change turns"
	userMemoryRPCErrNoRequester                = "the turn has no verified requester"
	userMemoryRPCErrPersonalGroup              = "personal memory is unavailable in a shared conversation; tell the user nothing was saved and that personal facts can be saved in a direct message (do not save personal facts to shared memory or mention internal scope names)"
	userMemoryRPCErrPersonalUnattr             = "personal memory is unavailable because the speaker cannot be attributed to a single verified person"
	userMemoryRPCErrSharedUnavail              = "shared memory is unavailable for this turn"
	userMemoryRPCErrSharedNotRequested         = "shared memory changes require the user to explicitly ask to save or remove a shared team note"
	userMemoryRPCErrSharedForgetConfirm        = "confirmation required before removing a shared memory note; state back the note text and ask the user to confirm in their next reply"
	userMemoryRPCErrSharedForgetUnattributable = "removing a shared memory note requires a single attributable speaker so the gateway can confirm the request"
	userMemoryRPCErrForgetAllScope             = "forget_all clears only your personal memories; use forget with a specific note id to remove a shared note"
	userMemoryRPCErrForgetAllNotAsked          = "clearing all personal memories requires an explicit request from the user first"
	userMemoryRPCErrForgetAllConfirm           = "confirmation required before clearing all personal memories; state back that all saved personal memories will be deleted and ask the user to confirm in their next reply"
	userMemoryRPCErrInvalidScope               = "scope must be \"personal\" or \"shared\""
	userMemoryRPCErrEmptyNote                  = "memory note text is empty"
	userMemoryRPCErrEmptyQuery                 = "forget id is empty"
	userMemoryRPCErrNoteTooLarge               = "memory note exceeds the maximum allowed length"
	userMemoryRPCErrLimitReached               = "memory note limit reached; forget older notes before saving more"
	userMemoryRPCErrRecordTooLarge             = "memory storage limit reached; forget older notes before saving more"
	userMemoryRPCErrStoreFailed                = "memory store request failed"
	userMemoryRPCErrBusy                       = "too many concurrent memory requests for this pod; try again"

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

var (
	errUserMemoryAskRefused = errors.New("the server refused the user memory ask subscription (permissions violation)")

	// userMemoryApostrophes normalizes typographic curly single quotes (such as
	// Slack/macOS smart quotes) to ASCII apostrophes before negation/decline
	// checks so "don\u2019t" matches identically to "don't".
	userMemoryApostrophes = strings.NewReplacer(
		userMemoryRightSingleQuote, userMemoryASCIIApostrophe,
		userMemoryLeftSingleQuote, userMemoryASCIIApostrophe,
	)

	// Shared-scope cues and memory/note nouns used to gate shared remember and
	// shared forget separately on the user's own unquoted, unfenced turn text.
	userMemorySharedScopeRE = regexp.MustCompile(`(?i)\b(` +
		`shared\s+(?:[a-z0-9_-]+\s+){0,4}(?:memory|memories|note|notes)` +
		`|team\s+(?:[a-z0-9_-]+\s+){0,4}(?:memory|memories|note|notes)` +
		`|team(?:\s|-)+wide` +
		`|for\s+(?:everyone|the\s+team|our\s+team|all\s+users|this\s+channel|the\s+channel|this\s+room|the\s+room)` +
		`|(?:in|to|as|from)\s+shared` +
		`|shared\s+with\s+(?:the\s+team|our\s+team|everyone|this\s+channel|the\s+channel|this\s+room|the\s+room)` +
		`|with\s+(?:the\s+team|our\s+team|everyone)` +
		`|everyone\s+in\s+(?:this|the)\s+(?:channel|room)` +
		`)\b`)
	userMemoryNounRE                   = regexp.MustCompile(`(?i)\b(memory|memories|note|notes)\b`)
	userMemorySharedWriteVerbRE        = regexp.MustCompile(`(?i)(?:\b(?:remember|save|memorize|memorise)\b|\bstore\s+(?:this\s+|that\s+|it\s+)?(?:in|to|as)\s+shared\b|\bnote\s+(?:down|this|in|to)\b|(?:^|[.!?;]\s+|\bplease\s+)note\s+for\b|\b(?:make|take)\s+a\s+note\b)`)
	userMemorySharedGenericWriteVerbRE = regexp.MustCompile(`(?i)\b(keep|add|write|update|store|record|share)\b`)
	userMemorySharedRememberNegRE      = regexp.MustCompile(`(?i)\b(?:don'?t|do\s+not|never|do\s+n't|shouldn'?t|won'?t|not\s+to)\s+(?:[a-z]+\s+){0,2}(?:remember|save|store|keep|note|record|memorize|memorise|add|write|share|update)\b`)
	userMemoryForgetExactVerbRE        = regexp.MustCompile(`(?i)\bforget\b`)
	userMemoryDeleteVerbRE             = regexp.MustCompile(`(?i)\b(delete|remove|drop|clear|erase)\b`)
	userMemorySharedForgetNegRE        = regexp.MustCompile(`(?i)\b(?:don'?t|do\s+not|never|do\s+n't|shouldn'?t|won'?t|not\s+to)\s+(?:[a-z]+\s+){0,2}(?:forget|delete|remove|drop|clear|erase)\b`)

	// userMemoryForgetAllRequestRE and userMemoryForgetAllNegRE match an
	// explicit, unnegated user ask to wipe all personal conversational memories
	// without matching unrelated ops deletions (e.g., "delete everything in staging").
	userMemoryForgetAllRequestRE = regexp.MustCompile(`(?i)\b(` +
		`(?:forget|clear|wipe|delete|erase|remove)\s+` +
		`(?:` +
		`all(?:\s+of)?\s+(?:the\s+|my\s+|personal\s+|saved\s+)*(?:memories|memory|notes)` +
		`|(?:my\s+(?:personal\s+|saved\s+)?|personal\s+)(?:memories|memory|notes)` +
		`|(?:all(?:\s+of)?\s+)?everything\s+(?:you\s+(?:know|remember|saved|have)|about\s+me)` +
		`)` +
		`|forget\s+everything` +
		`|reset\s+(?:all\s+)?(?:my\s+)?(?:personal\s+)?(?:memories|memory)` +
		`)\b`)
	userMemoryForgetAllNegRE = regexp.MustCompile(`(?i)\b(?:don'?t|do\s+not|never|do\s+n't|shouldn'?t|won'?t|not\s+to)\s+(?:[a-z]+\s+){0,2}(?:forget|clear|wipe|delete|erase|remove|reset)\b`)

	// userMemoryConfirmStandaloneRE, userMemoryConfirmAffirmRE,
	// userMemoryConfirmDeleteTargetRE, and userMemoryConfirmDeclineRE gate the
	// second-turn confirmation required by the gateway before executing
	// forget_all or shared memory_forget. Decline tokens and questions always
	// fail closed, and non-standalone confirmations must name an explicit
	// memory/note target within userMemoryConfirmTargetMaxRunes.
	userMemoryConfirmStandaloneRE = regexp.MustCompile(`(?i)^\s*(?:(?:please|ok|okay|sure)[\s,;:-]+)?` +
		`(?:yes|yeah|yep|yup|i\s+confirm|confirm|confirmed|go\s+ahead|proceed|do\s+it|please\s+do)` +
		`(?:[\s,;:-]+(?:please\s+|and\s+)?` +
		`(?:please|i\s+confirm|confirm|confirmed|go\s+ahead|proceed|do\s+it|please\s+do` +
		`|(?:forget|clear|delete|remove|wipe|erase)(?:\s+(?:everything|it|them|all(?:\s+of\s+them)?|my\s+(?:personal\s+)?(?:memories|memory|notes)|the\s+(?:shared\s+|team\s+)?(?:[a-z0-9_-]+\s+){0,4}note|that(?:\s+note)?))?` +
		`))*[\s.!]*$`)
	userMemoryConfirmAffirmRE       = regexp.MustCompile(`(?i)(?:^\s*(?:(?:please|ok|okay|sure)[\s,;:-]+)?confirm\b|\b(?:yes|yeah|yep|yup|confirmed|i\s+confirm|go\s+ahead|proceed|do\s+it)\b)`)
	userMemoryConfirmDeleteTargetRE = regexp.MustCompile(`(?i)\b(?:forget|clear|delete|remove|wipe|erase)\s+` +
		`(?:` +
		`(?:all(?:\s+of)?\s+)?(?:the\s+|my\s+|personal\s+|saved\s+|shared\s+|team\s+)*(?:memories|memory|notes)` +
		`|(?:the\s+|that\s+)?(?:shared\s+|team\s+)?(?:[a-z0-9_-]+\s+){0,5}note` +
		`)\b`)
	userMemoryConfirmDeclineRE = regexp.MustCompile(`(?i)\b(` +
		`no|nope|nah|cancel|stop|never\s*mind|don'?t|do\s+not|abort` +
		`|not|won'?t|shouldn'?t|wouldn'?t|can'?t|hold\s+off|wait|leave|changed\s+my\s+mind` +
		`|keep\s+(?:it|them|my|all|the)` +
		`)\b`)
)

func openingFence(trimmed string) (byte, int) {
	if len(trimmed) < userMemoryMinFenceLen {
		return 0, 0
	}
	ch := trimmed[0]
	if ch != userMemoryBacktickChar && ch != userMemoryTildeChar {
		return 0, 0
	}
	n := 0
	for n < len(trimmed) && trimmed[n] == ch {
		n++
	}
	if n < userMemoryMinFenceLen {
		return 0, 0
	}
	return ch, n
}

func isClosingFence(trimmed string, fenceChar byte, minLen int) bool {
	if len(trimmed) < minLen {
		return false
	}
	n := 0
	for n < len(trimmed) && trimmed[n] == fenceChar {
		n++
	}
	return n >= minLen && n == len(trimmed)
}

func findFenceRun(s string) (int, byte, int) {
	for i := 0; i < len(s); {
		ch := s[i]
		if ch != userMemoryBacktickChar && ch != userMemoryTildeChar {
			i++
			continue
		}
		j := i
		for j < len(s) && s[j] == ch {
			j++
		}
		if j-i >= userMemoryMinFenceLen {
			return i, ch, j - i
		}
		i = j
	}
	return -1, 0, 0
}

func findMatchingClosingRun(s string, ch byte, minLen int) (int, int) {
	for i := 0; i < len(s); {
		if s[i] != ch {
			i++
			continue
		}
		j := i
		for j < len(s) && s[j] == ch {
			j++
		}
		if j-i >= minLen {
			return i, j - i
		}
		i = j
	}
	return -1, 0
}

// stripQuotedAndFenced removes Markdown blockquote lines and backtick/tilde
// fenced code blocks (line-start, mid-line inline/multiline, and unclosed to
// EOF) after normalizing all Unicode line breaks via shortcutAskLineEnds and
// curly apostrophes via userMemoryApostrophes so pasted alerts, logs, or quoted
// text cannot satisfy memory matchers and smart-quote negations still match.
func stripQuotedAndFenced(raw string) string {
	normalized := userMemoryApostrophes.Replace(shortcutAskLineEnds.Replace(raw))
	lines := strings.Split(normalized, userMemoryLF)
	kept := make([]string, 0, len(lines))
	var inFence byte
	fenceLen := 0
	for _, line := range lines {
		trimmed := strings.TrimSpace(line)
		if inFence != 0 {
			if isClosingFence(trimmed, inFence, fenceLen) {
				inFence = 0
				fenceLen = 0
			}
			continue
		}
		if strings.HasPrefix(trimmed, userMemoryQuotePrefix) {
			continue
		}
		if ch, n := openingFence(trimmed); n >= userMemoryMinFenceLen {
			// Fail closed: any line-start fence opens a fenced block until a
			// matching closing fence line or EOF, even if the info string
			// repeats the fence characters.
			inFence = ch
			fenceLen = n
			continue
		}
		unclosedMidLine := false
		for {
			idx, ch, n := findFenceRun(line)
			if idx < 0 {
				break
			}
			before := line[:idx]
			after := line[idx+n:]
			if closeIdx, closeLen := findMatchingClosingRun(after, ch, n); closeIdx >= 0 {
				line = before + userMemorySpace + after[closeIdx+closeLen:]
				continue
			}
			if strings.TrimSpace(before) != "" {
				kept = append(kept, before)
			}
			inFence = ch
			fenceLen = n
			unclosedMidLine = true
			break
		}
		if unclosedMidLine {
			continue
		}
		kept = append(kept, line)
	}
	return strings.TrimSpace(strings.Join(kept, userMemoryLF))
}

func userTextRequestsSharedRemember(text string) bool {
	cleaned := stripQuotedAndFenced(text)
	if cleaned == "" || !userMemorySharedScopeRE.MatchString(cleaned) || userMemorySharedRememberNegRE.MatchString(cleaned) {
		return false
	}
	return userMemorySharedWriteVerbRE.MatchString(cleaned) ||
		(userMemorySharedGenericWriteVerbRE.MatchString(cleaned) && userMemoryNounRE.MatchString(cleaned))
}

func userTextRequestsSharedForget(text string) bool {
	cleaned := stripQuotedAndFenced(text)
	if cleaned == "" || !userMemorySharedScopeRE.MatchString(cleaned) || userMemorySharedForgetNegRE.MatchString(cleaned) {
		return false
	}
	return userMemoryForgetExactVerbRE.MatchString(cleaned) ||
		(userMemoryDeleteVerbRE.MatchString(cleaned) && userMemoryNounRE.MatchString(cleaned))
}

func userTextRequestsForgetAll(text string) bool {
	cleaned := stripQuotedAndFenced(text)
	if cleaned == "" || userMemoryForgetAllNegRE.MatchString(cleaned) {
		return false
	}
	return userMemoryForgetAllRequestRE.MatchString(cleaned)
}

func userTextConfirmsMemoryAction(text string) bool {
	cleaned := stripQuotedAndFenced(text)
	if cleaned == "" || strings.Contains(cleaned, userMemoryQuestionMark) {
		return false
	}
	if userMemoryConfirmDeclineRE.MatchString(cleaned) {
		return false
	}
	runes := utf8.RuneCountInString(cleaned)
	if runes <= userMemoryConfirmMaxRunes && userMemoryConfirmStandaloneRE.MatchString(cleaned) {
		return true
	}
	return runes <= userMemoryConfirmTargetMaxRunes &&
		userMemoryConfirmAffirmRE.MatchString(cleaned) &&
		userMemoryConfirmDeleteTargetRE.MatchString(cleaned)
}

// userMemorySharedActor returns the verified pseudonymized speaker identifier
// bound to a two-turn shared-note deletion challenge, or "" (fail closed) on
// unattributable turns.
func userMemorySharedActor(scope usermemory.Scope, req *TaskRequester) string {
	if scope.Personal() {
		return scope.UserTag
	}
	if scope.State == usermemory.StateSharedSpace && req != nil && req.Backend != "" && req.Subject != "" {
		return req.Backend + userMemoryActorSep + req.Subject
	}
	return ""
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

type resolvedUserMemoryTask struct {
	key                   string
	scope                 usermemory.Scope
	sharedActor           string
	correlationID         string
	sharedMemoryRequested bool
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
	if rec == nil || rec.BusSession == "" || !userMemoryPodMatches(rec, pod) {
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
	if ref.MemoryWritesBlocked {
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
		key:                   key,
		scope:                 scope,
		sharedActor:           userMemorySharedActor(scope, ref.Requester),
		correlationID:         ref.CorrelationID,
		sharedMemoryRequested: ref.SharedMemoryRequested,
	}, ""
}

// loadActiveMemoryTaskLocked reloads the session record and verifies that
// taskID is still the active, non-detached, non-terminal, unblocked human
// session turn owned by pod. Caller must hold g.lockSession(key).
func (g *Gateway) loadActiveMemoryTaskLocked(ctx context.Context, key, pod, taskID string) (*SessionRecord, TaskRef, string) {
	var rec *SessionRecord
	if err := withRetry(kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, key)
		return e
	}); err != nil {
		return nil, TaskRef{}, userMemoryRPCErrTaskRead
	}
	if rec == nil || rec.BusSession == "" || !userMemoryPodMatches(rec, pod) {
		return nil, TaskRef{}, userMemoryRPCErrNotThisPods
	}
	idx := -1
	for j := range rec.Tasks {
		if rec.Tasks[j].ID == taskID {
			idx = j
			break
		}
	}
	if idx < 0 {
		return nil, TaskRef{}, userMemoryRPCErrNotThisPods
	}
	ref := rec.Tasks[idx]
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID || rec.ActiveTask.Detached ||
		ref.TerminalObserved || ref.Canceled {
		return nil, TaskRef{}, userMemoryRPCErrTurnEnded
	}
	if ref.MemoryWritesBlocked {
		return nil, TaskRef{}, userMemoryRPCErrUntrustedTurn
	}
	if ref.ChangeRequested {
		return nil, TaskRef{}, userMemoryRPCErrWritePermitTurn
	}
	return rec, ref, ""
}

// confirmOrArmForgetAll enforces gateway-side two-turn confirmation before
// executing forget_all. Under the session lock it reloads the active TaskRef
// and either consumes a matching unexpired pending challenge from an earlier
// turn (when this turn carries an explicit user confirmation) or arms one on
// an explicit forget-all request. An unrelated turn or duplicate call on a
// confirm turn is refused without arming any pending state.
func (g *Gateway) confirmOrArmForgetAll(ctx context.Context, resolved resolvedUserMemoryTask, pod, taskID string) string {
	l := g.lockSession(resolved.key)
	l.Lock()
	defer l.Unlock()

	rec, ref, refusal := g.loadActiveMemoryTaskLocked(ctx, resolved.key, pod, taskID)
	if refusal != "" {
		return refusal
	}

	now := time.Now().UTC()
	if p := rec.PendingMemoryForgetAll; p != nil &&
		now.Before(p.ExpiresAt) &&
		p.Actor == resolved.scope.UserTag &&
		p.RequestedTaskID != taskID &&
		ref.ForgetAllConfirmed {
		rec.PendingMemoryForgetAll = nil
		if err := withRetry(kvRetryAttempts, func() error {
			return g.reg.Put(ctx, rec)
		}); err != nil {
			g.log.Warn("user memory forget_all confirm persist failed",
				lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
				userMemoryRPCLogPod, pod, userMemoryLogReason, userMemoryErrorName(err))
			return userMemoryRPCErrTaskRead
		}
		return ""
	}

	if !ref.ForgetAllRequested || ref.ForgetAllConfirmed {
		return userMemoryRPCErrForgetAllNotAsked
	}

	rec.PendingMemoryForgetAll = &PendingMemoryConfirmation{
		Actor:           resolved.scope.UserTag,
		RequestedTaskID: taskID,
		ExpiresAt:       now.Add(userMemoryForgetAllConfirmTTL),
	}
	if err := withRetry(kvRetryAttempts, func() error {
		return g.reg.Put(ctx, rec)
	}); err != nil {
		g.log.Warn("user memory forget_all arm persist failed",
			lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
			userMemoryRPCLogPod, pod, userMemoryLogReason, userMemoryErrorName(err))
		return userMemoryRPCErrTaskRead
	}
	return userMemoryRPCErrForgetAllConfirm
}

// confirmOrArmSharedForget enforces gateway-side two-turn confirmation before
// executing a shared-scope memory_forget RPC, mirroring confirmOrArmForgetAll.
// Under the session lock it reloads the active TaskRef and either consumes a
// matching unexpired pending challenge from an earlier turn by the same speaker
// or arms one on an explicit shared-forget request; an unattributable speaker,
// duplicate call on a confirm turn, or unrelated turn is refused without arming.
func (g *Gateway) confirmOrArmSharedForget(ctx context.Context, resolved resolvedUserMemoryTask, pod, taskID string) string {
	l := g.lockSession(resolved.key)
	l.Lock()
	defer l.Unlock()

	rec, ref, refusal := g.loadActiveMemoryTaskLocked(ctx, resolved.key, pod, taskID)
	if refusal != "" {
		return refusal
	}

	now := time.Now().UTC()
	if p := rec.PendingSharedMemoryForget; p != nil &&
		now.Before(p.ExpiresAt) &&
		resolved.sharedActor != "" &&
		p.Actor == resolved.sharedActor &&
		p.RequestedTaskID != taskID &&
		ref.SharedForgetConfirmed {
		rec.PendingSharedMemoryForget = nil
		if err := withRetry(kvRetryAttempts, func() error {
			return g.reg.Put(ctx, rec)
		}); err != nil {
			g.log.Warn("user memory shared forget confirm persist failed",
				lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
				userMemoryRPCLogPod, pod, userMemoryLogReason, userMemoryErrorName(err))
			return userMemoryRPCErrTaskRead
		}
		return ""
	}

	if !ref.SharedForgetRequested || ref.SharedForgetConfirmed {
		return userMemoryRPCErrSharedNotRequested
	}
	if resolved.sharedActor == "" {
		return userMemoryRPCErrSharedForgetUnattributable
	}

	rec.PendingSharedMemoryForget = &PendingMemoryConfirmation{
		Actor:           resolved.sharedActor,
		RequestedTaskID: taskID,
		ExpiresAt:       now.Add(userMemoryForgetAllConfirmTTL),
	}
	if err := withRetry(kvRetryAttempts, func() error {
		return g.reg.Put(ctx, rec)
	}); err != nil {
		g.log.Warn("user memory shared forget arm persist failed",
			lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
			userMemoryRPCLogPod, pod, userMemoryLogReason, userMemoryErrorName(err))
		return userMemoryRPCErrTaskRead
	}
	return userMemoryRPCErrSharedForgetConfirm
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
	resolved, refusal := g.resolveUserMemoryRPCTask(ctx, pod, ask.Task)
	scope := resolved.scope
	correlationID := resolved.correlationID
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
	if target == usermemory.NoteScopeShared && ask.Op == lib.UserMemoryOpRemember && !resolved.sharedMemoryRequested {
		g.log.Info("user memory shared write refused: not requested by user",
			lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
			userMemoryRPCLogPod, pod, userMemoryRPCLogOp, ask.Op, userMemoryLogState, string(scope.State))
		return lib.UserMemoryAnswer{Error: userMemoryRPCErrSharedNotRequested}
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
		if target == usermemory.NoteScopeShared {
			if refusal := g.confirmOrArmSharedForget(ctx, resolved, pod, ask.Task); refusal != "" {
				g.log.Info("user memory shared forget gated",
					lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
					userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State),
					userMemoryLogReason, refusal)
				return lib.UserMemoryAnswer{Error: refusal}
			}
		}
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
		if refusal := g.confirmOrArmForgetAll(ctx, resolved, pod, ask.Task); refusal != "" {
			g.log.Info("user memory forget_all gated",
				lib.LogKeyTask, ask.Task, correlationAttr(correlationID),
				userMemoryRPCLogPod, pod, userMemoryLogState, string(scope.State),
				userMemoryLogReason, refusal)
			return lib.UserMemoryAnswer{Error: refusal}
		}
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
