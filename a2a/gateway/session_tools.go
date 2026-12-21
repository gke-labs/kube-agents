package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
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
type sessionTool struct {
	Decl lib.SessionToolDecl
	Call func(ctx context.Context, args json.RawMessage) (string, error)
}

// sessionToolProvider returns the tools authorized for one session turn.
type sessionToolProvider interface {
	Tools(rec *SessionRecord, ref TaskRef) []sessionTool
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
			seen[t.Decl.Name] = struct{}{}
			out = append(out, t)
		}
	}
	return out, nil
}

// sessionToolsPartForTurn builds the sessionTools data part for a direct
// session turn without mutating rec before submission publish.
func (g *Gateway) sessionToolsPartForTurn(rec *SessionRecord, ts taskStart, taskID, addressee, correlationID string, ownSession bool, capRef *capability.Ref, credentialed bool, sessionCredential *SessionCredentialRef, credentialDue bool) (lib.Part, bool, error) {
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
		ChangeRequested:      ts.ChangeRequested,
		Interactive:          credentialed,
		SessionCredential:    sessionCredential,
		SessionCredentialDue: credentialDue,
		Scheduled:            ts.Scheduled, ScheduledRun: ts.ScheduledRun,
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
				select {
				case sem <- struct{}{}:
				default:
					g.log.Info("session tool ask refused: concurrency cap reached", "pod", pod)
					g.replySessionTool(m, lib.SessionToolResponse{Error: sessionToolErrBusy})
					return
				}
				go func() {
					defer func() { <-sem }()
					g.dispatchSessionToolAsk(ctx, pod, m)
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

func (g *Gateway) dispatchSessionToolAsk(ctx context.Context, pod string, msg *nats.Msg) {
	if ctx.Err() != nil {
		return
	}
	req, err := lib.ParseSessionToolRequest(msg.Data)
	if err != nil {
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrBadRequest})
		return
	}
	callCtx, cancel := context.WithTimeout(ctx, sessionToolCallTimeout)
	defer cancel()

	tool, errMsg, authErr := g.authorizeSessionTool(callCtx, pod, req)
	if ctx.Err() != nil {
		return
	}
	if authErr != nil {
		g.log.Warn("session tool ask refused: session state unavailable", "pod", pod, "err", authErr)
	}
	if callCtx.Err() != nil {
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrTimeout})
		return
	}
	if errMsg != "" {
		g.replySessionTool(msg, lib.SessionToolResponse{Error: errMsg})
		return
	}

	result, callErr := tool.Call(callCtx, req.Args)
	if ctx.Err() != nil {
		return
	}
	if callErr != nil {
		if callCtx.Err() != nil {
			g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrTimeout})
			return
		}
		errText := strings.TrimSpace(callErr.Error())
		if errText == "" {
			errText = sessionToolErrFailed
		}
		g.replySessionTool(msg, lib.SessionToolResponse{Error: clampSessionToolError(errText)})
		return
	}
	if len(result) > lib.SessionToolResponseMaxBytes {
		g.replySessionTool(msg, lib.SessionToolResponse{Error: sessionToolErrResponseTooLarge})
		return
	}
	g.replySessionTool(msg, lib.SessionToolResponse{Result: result})
}

// authorizeSessionTool verifies (pod, taskId) ownership and resolves the tool
// under lockSession, releasing the lock before returning.
func (g *Gateway) authorizeSessionTool(ctx context.Context, pod string, req lib.SessionToolRequest) (sessionTool, string, error) {
	key, err := g.lookupTaskSession(ctx, req.TaskID)
	if err != nil {
		return sessionTool{}, sessionToolErrUnavailable, fmt.Errorf("task index lookup: %w", err)
	}
	if key == "" {
		return sessionTool{}, sessionToolErrUnauthorized, nil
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
		return sessionTool{}, sessionToolErrUnavailable, fmt.Errorf("session record read: %w", err)
	}
	ref, ok := TaskRef{}, false
	if rec != nil {
		ref, ok = rec.TaskRefFor(req.TaskID)
	}
	if !ok || !isActiveSessionToolTask(rec, ref, pod) {
		return sessionTool{}, sessionToolErrUnauthorized, nil
	}
	tool, found := g.resolveSessionTool(rec, ref, req.Tool)
	if !found {
		return sessionTool{}, sessionToolErrDenied, nil
	}
	return tool, "", nil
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

func (g *Gateway) replySessionTool(msg *nats.Msg, resp lib.SessionToolResponse) {
	data, err := lib.MarshalSessionToolResponse(resp)
	if err != nil && resp.Error == "" {
		data, err = lib.MarshalSessionToolResponse(lib.SessionToolResponse{Error: sessionToolErrResponseTooLarge})
	}
	if err != nil {
		g.log.Warn("session tool response not encodable", "subject", msg.Subject, "err", err)
		return
	}
	if err := msg.Respond(data); err != nil {
		g.log.Warn("session tool response publish failed", "subject", msg.Subject, "err", err)
	}
}
