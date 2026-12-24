package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Core-NATS request-reply server and per-turn authorization dispatcher for
// gateway-executed session tools. Each sessionToolProvider is the single source
// of truth for turn-time projection and RPC-time authorization.

const (
	sessionToolAskRetry    = 10 * time.Second
	sessionToolCallTimeout = 10 * time.Second
	sessionToolMaxInFlight = 16
	sessionToolMaxPerPod   = 4

	sessionToolOutcomeOK           = "ok"
	sessionToolOutcomeBadRequest   = "bad_request"
	sessionToolOutcomeUnauthorized = "unauthorized"
	sessionToolOutcomeDenied       = "denied"
	sessionToolOutcomeUnavailable  = "unavailable"
	sessionToolOutcomeTimeout      = "timeout"
	sessionToolOutcomeFailed       = "failed"
	sessionToolOutcomeTooLarge     = "response_too_large"

	sessionToolErrBusy             = "too many session tool calls in flight"
	sessionToolErrBadRequest       = "malformed session tool request"
	sessionToolErrUnauthorized     = "session tool call is not authorized for this pod and task"
	sessionToolErrDenied           = "tool is not authorized for this session turn"
	sessionToolErrUnavailable      = "session state temporarily unavailable"
	sessionToolErrTimeout          = "session tool call timed out"
	sessionToolErrFailed           = "tool execution failed"
	sessionToolErrResponseTooLarge = "tool response exceeds maximum size"
	sessionToolTruncatedSuffix     = "..."

	sessionToolPermViolationText = "Permissions Violation"
	sessionToolSubViolationText  = "Subscription to \"" + lib.SessionToolAskWildcard + "\""
)

var errSessionToolAskRefused = errors.New("the server refused the session tool ask subscription (permissions violation)")

// sessionTool is one gateway-executed tool authorized for a single session turn.
// Any non-read-only tool must name its PermitCheck; collectSessionTools fails
// closed when ReadOnly is false and PermitCheck is blank.
type sessionTool struct {
	Decl        lib.SessionToolDecl
	PermitCheck string
	Call        func(ctx context.Context, args json.RawMessage) (string, error)
}

// sessionToolProvider returns the tools authorized for one session turn.
// Tools is called while holding the conversation's lockSession mutex (both at
// turn projection and RPC-time authorization), so it must not perform network
// or blocking I/O; tool Call closures execute after the lock is released.
type sessionToolProvider interface {
	Tools(rec *SessionRecord, ref TaskRef) []sessionTool
}

// sessionToolMemoryProjection carries the per-turn eval memory attribution
// fields needed to project session tools before TaskRef is appended to rec.
type sessionToolMemoryProjection struct {
	injectEvalAttributed  bool
	injectMemoryPrincipal string
}

// registerSessionToolProvider appends p for turn projection and RPC authz.
// Must be called before RunWith, when startSessionToolAsks checks whether any
// provider is registered and before concurrent turns read g.sessionTools.
func (g *Gateway) registerSessionToolProvider(p sessionToolProvider) {
	if p != nil {
		g.sessionTools = append(g.sessionTools, p)
	}
}

func (g *Gateway) collectSessionTools(rec *SessionRecord, ref TaskRef) ([]sessionTool, error) {
	var out []sessionTool
	seen := map[string]struct{}{}
	for _, p := range g.sessionTools {
		for _, t := range p.Tools(rec, ref) {
			if !lib.ValidSessionToolName(t.Decl.Name) {
				return nil, fmt.Errorf("invalid session tool name %q", t.Decl.Name)
			}
			if _, dup := seen[t.Decl.Name]; dup {
				return nil, fmt.Errorf("duplicate session tool %q", t.Decl.Name)
			}
			if t.Call == nil {
				return nil, fmt.Errorf("session tool %q has nil handler", t.Decl.Name)
			}
			if !t.Decl.ReadOnly && strings.TrimSpace(t.PermitCheck) == "" {
				return nil, fmt.Errorf("non-read-only session tool %q requires a PermitCheck", t.Decl.Name)
			}
			seen[t.Decl.Name] = struct{}{}
			out = append(out, t)
		}
	}
	return out, nil
}

// sessionToolsPartForTurn builds the sessionTools data part for a direct
// session turn without mutating rec before submission publish.
func (g *Gateway) sessionToolsPartForTurn(rec *SessionRecord, ts taskStart, taskID, addressee, correlationID string, ownSession bool, capRef *capability.Ref, interactive bool, sessionCredential *SessionCredentialRef, credentialDue bool, mem sessionToolMemoryProjection) (lib.Part, bool, error) {
	if !ownSession || len(g.sessionTools) == 0 {
		return lib.Part{}, false, nil
	}
	rootTaskID := ts.RootTaskID
	if rootTaskID == "" {
		rootTaskID = taskID
	}
	reqText := ts.Request
	if ts.Role == "" {
		reqText = capAsk(strings.TrimSpace(ts.Text))
	}
	requester := ts.Requester
	ref := TaskRef{
		ID: taskID, Addressee: addressee, CorrelationID: correlationID, Capability: capRef,
		Requester: &requester, Attribution: ts.Authority.Attribution(),
		Role: ts.Role, RootTaskID: rootTaskID, Request: reqText,
		ChangeRequested:       ts.ChangeRequested,
		Interactive:           interactive,
		SessionCredential:     sessionCredential,
		SessionCredentialDue:  credentialDue,
		InjectEvalAttributed:  mem.injectEvalAttributed,
		InjectMemoryPrincipal: mem.injectMemoryPrincipal,
		Scheduled:             ts.Scheduled, ScheduledRun: ts.ScheduledRun,
	}
	ref.carrySteerAuthors(TaskRef{SteerAuthors: ts.SteerAuthors, SteerAuthorsOverflow: ts.SteerAuthorsOverflow})
	if ts.Route != nil {
		ref.Tier, ref.Scope = string(ts.Route.Tier), string(ts.Route.Scope)
	}
	if !isSessionToolTaskRef(ref) {
		return lib.Part{}, false, nil
	}
	projRec := *rec
	projRec.SessionAuthors = slices.Clone(rec.SessionAuthors)
	if rec.SessionAuthorsFor != rec.BusSession {
		authors, unknown, _ := delegateAuthors(rec, requester)
		projRec.seedSessionAuthors(authors, unknown, time.Time{})
	}
	projRec.addTurnToSession(requester, ref.SteerAuthors, ref.SteerAuthorsOverflow)
	tools, err := g.collectSessionTools(&projRec, ref)
	if err != nil || len(tools) == 0 {
		return lib.Part{}, false, err
	}
	decls := make([]lib.SessionToolDecl, len(tools))
	for i, t := range tools {
		decls[i] = t.Decl
	}
	part, err := lib.SessionToolsPart(lib.SessionToolsPayload{Tools: decls})
	if err != nil {
		return lib.Part{}, false, err
	}
	return part, true, nil
}

// startSessionToolAsks subscribes to tools.session.ask.* on the elected
// gateway when at least one provider is registered; otherwise stays inert.
func (g *Gateway) startSessionToolAsks(ctx context.Context) {
	if g.client == nil || len(g.sessionTools) == 0 {
		return
	}
	sem := make(chan struct{}, sessionToolMaxInFlight)
	var podMu sync.Mutex
	perPod := map[string]int{}
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isSessionToolAskRefusal(err) {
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
			sub, err := g.client.SubscribeCore(lib.SessionToolAskWildcard, func(m *nats.Msg) {
				if ctx.Err() != nil {
					return
				}
				pod, ok := lib.ParseSessionToolAskSubject(m.Subject)
				if !ok || !lib.ValidSessionToolReplySubject(pod, m.Reply) {
					g.log.Info("session tool ask dropped: invalid subject or reply namespace", "subject", m.Subject)
					return
				}
				podMu.Lock()
				if perPod[pod] >= sessionToolMaxPerPod {
					podMu.Unlock()
					g.log.Info("session tool ask refused: per-pod concurrency cap reached", "pod", pod)
					g.replySessionTool(m, lib.SessionToolResponse{Error: sessionToolErrBusy}, nil)
					return
				}
				select {
				case sem <- struct{}{}:
					perPod[pod]++
					podMu.Unlock()
				default:
					podMu.Unlock()
					g.log.Info("session tool ask refused: concurrency cap reached", "pod", pod)
					g.replySessionTool(m, lib.SessionToolResponse{Error: sessionToolErrBusy}, nil)
					return
				}
				go func() {
					var releaseOnce sync.Once
					release := func() {
						releaseOnce.Do(func() {
							<-sem
							podMu.Lock()
							if perPod[pod]--; perPod[pod] <= 0 {
								delete(perPod, pod)
							}
							podMu.Unlock()
						})
					}
					defer release()
					g.dispatchSessionToolAsk(ctx, pod, m, release)
				}()
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errSessionToolAskRefused
				}
			}
			g.log.Warn("session tool ask subscription failed; retrying", "err", err, "in", sessionToolAskRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(sessionToolAskRetry):
			}
		}
	}()
}

func isSessionToolAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, sessionToolPermViolationText)) &&
		strings.Contains(text, sessionToolSubViolationText)
}

func (g *Gateway) dispatchSessionToolAsk(ctx context.Context, pod string, msg *nats.Msg, release func()) {
	if ctx.Err() != nil {
		return
	}
	var taskID, correlationID, toolName, outcome string
	defer func() {
		if outcome != "" {
			g.log.Info("session tool call", "pod", pod, lib.LogKeyTask, taskID, correlationAttr(correlationID), "tool", toolName, "outcome", outcome)
		}
	}()
	req, err := lib.ParseSessionToolRequest(msg.Data)
	if err != nil {
		outcome = sessionToolOutcomeBadRequest
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrBadRequest}, release)
		return
	}
	taskID, toolName = req.TaskID, req.Tool
	callCtx, cancel := context.WithTimeout(ctx, sessionToolCallTimeout)
	defer cancel()

	tool, corrID, errMsg, authErr := g.authorizeSessionTool(callCtx, pod, req)
	correlationID = corrID
	if ctx.Err() != nil {
		return
	}
	if authErr != nil {
		g.log.Warn("session tool ask refused: session state unavailable", "pod", pod, lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", authErr)
	}
	if callCtx.Err() != nil {
		outcome = sessionToolOutcomeTimeout
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrTimeout}, release)
		return
	}
	if errMsg != "" {
		outcome = sessionToolOutcomeForErr(errMsg)
		g.replySessionTool(msg, lib.SessionToolResponse{Error: errMsg}, release)
		return
	}

	result, callErr := tool.Call(callCtx, req.Args)
	if ctx.Err() != nil {
		return
	}
	if callErr != nil {
		if callCtx.Err() != nil {
			outcome = sessionToolOutcomeTimeout
			g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrTimeout}, release)
			return
		}
		outcome = sessionToolOutcomeFailed
		errText := strings.TrimSpace(callErr.Error())
		if errText == "" {
			errText = sessionToolErrFailed
		}
		g.replySessionTool(msg, lib.SessionToolResponse{Error: clampSessionToolError(errText)}, release)
		return
	}
	data, err := lib.MarshalSessionToolResponse(lib.SessionToolResponse{Result: result})
	if err != nil {
		outcome = sessionToolOutcomeTooLarge
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrResponseTooLarge}, release)
		return
	}
	outcome = sessionToolOutcomeOK
	g.respondSessionTool(msg, data, release)
}

func sessionToolOutcomeForErr(errMsg string) string {
	switch errMsg {
	case sessionToolErrUnavailable:
		return sessionToolOutcomeUnavailable
	case sessionToolErrDenied:
		return sessionToolOutcomeDenied
	default:
		return sessionToolOutcomeUnauthorized
	}
}

// authorizeSessionTool verifies (pod, taskId) ownership and resolves the tool
// under lockSession, releasing the lock before returning.
func (g *Gateway) authorizeSessionTool(ctx context.Context, pod string, req lib.SessionToolRequest) (sessionTool, string, string, error) {
	key, err := g.lookupTaskSession(ctx, req.TaskID)
	if err != nil {
		return sessionTool{}, "", sessionToolErrUnavailable, fmt.Errorf("task index lookup: %w", err)
	}
	if key == "" {
		return sessionTool{}, "", sessionToolErrUnauthorized, nil
	}
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()

	var rec *SessionRecord
	if err := withRetry(ctx, kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, key)
		return e
	}); err != nil {
		return sessionTool{}, "", sessionToolErrUnavailable, fmt.Errorf("session record read: %w", err)
	}
	ref, ok := TaskRef{}, false
	if rec != nil {
		ref, ok = rec.TaskRefFor(req.TaskID)
	}
	if !ok || !isActiveSessionToolTask(rec, ref, pod) {
		return sessionTool{}, ref.CorrelationID, sessionToolErrUnauthorized, nil
	}
	tool, found := g.resolveSessionTool(rec, ref, req.Tool)
	if !found {
		return sessionTool{}, ref.CorrelationID, sessionToolErrDenied, nil
	}
	return tool, ref.CorrelationID, "", nil
}

func (g *Gateway) resolveSessionTool(rec *SessionRecord, ref TaskRef, name string) (sessionTool, bool) {
	tools, err := g.collectSessionTools(rec, ref)
	if err != nil {
		g.log.Warn("session tool resolution refused: provider error", lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "tool", name, "err", err)
		return sessionTool{}, false
	}
	for _, t := range tools {
		if t.Decl.Name == name {
			return t, true
		}
	}
	return sessionTool{}, false
}

func isSessionToolTaskRef(ref TaskRef) bool {
	return ref.Role == "" && ref.Tier == "" && ref.Scope == ""
}

func isActiveSessionToolTask(rec *SessionRecord, ref TaskRef, pod string) bool {
	return rec != nil && pod != "" && rec.PodName == pod && ref.Addressee == pod &&
		isSessionToolTaskRef(ref) &&
		rec.ActiveTask != nil && rec.ActiveTask.TaskID == ref.ID &&
		!rec.ActiveTask.Detached && !ref.TerminalObserved && !ref.Canceled &&
		len(ref.Children) == 0 && ref.DelegationEnd == ""
}

func clampSessionToolError(msg string) string {
	if len(msg) <= lib.SessionToolErrorMaxBytes {
		return msg
	}
	cut := lib.SessionToolErrorMaxBytes - len(sessionToolTruncatedSuffix)
	for cut > 0 && !utf8.RuneStart(msg[cut]) {
		cut--
	}
	return msg[:cut] + sessionToolTruncatedSuffix
}

func (g *Gateway) replySessionTool(msg *nats.Msg, resp lib.SessionToolResponse, release func()) {
	data, err := lib.MarshalSessionToolResponse(resp)
	if err != nil && resp.Error == "" {
		data, err = lib.MarshalSessionToolResponse(lib.SessionToolResponse{Error: sessionToolErrResponseTooLarge})
	}
	if err != nil {
		g.log.Warn("session tool response not encodable", "subject", msg.Subject, "err", err)
		return
	}
	g.respondSessionTool(msg, data, release)
}

func (g *Gateway) respondSessionTool(msg *nats.Msg, data []byte, release func()) {
	// Release the concurrency slot before publishing the reply so a caller that
	// immediately issues its next call on receiving the reply cannot race its own
	// already-completed slot.
	if release != nil {
		release()
	}
	if err := msg.Respond(data); err != nil {
		g.log.Warn("session tool response publish failed", "subject", msg.Subject, "err", err)
	}
}
