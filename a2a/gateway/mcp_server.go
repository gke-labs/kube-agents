package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/mcpproto"
)

const (
	sessionMCPAskRetry          = 10 * time.Second
	sessionMCPCallTimeout       = 10 * time.Second
	sessionMCPMaxInFlight       = 16
	sessionMCPMaxPerPod         = 4
	sessionMCPServerVersion     = "1.0.0"
	sessionMCPNullID            = "null"
	sessionMCPEmptyObject       = "{}"
	sessionMCPObjectOpen        = '{'
	sessionMCPSchemaTypeKey     = "type"
	sessionMCPSchemaTypeObject  = "object"
	sessionMCPPermViolation     = "Permissions Violation"
	sessionMCPSubRefusedPattern = `Subscription to "` + lib.SessionMCPAskWildcard + `"`
	sessionMCPErrMalformed      = "malformed request"
	sessionMCPErrUnauthorized   = "unauthorized"
	sessionMCPErrBusy           = "gateway busy"
	sessionMCPErrReadFailed     = "session unavailable"
	sessionMCPErrResponseTooBig = "response exceeds size limit"
	sessionMCPErrInvalidRequest = "invalid JSON-RPC request"
	sessionMCPErrInvalidParams  = "invalid params"
	sessionMCPErrToolDenied     = "tool not authorized for this turn"
	sessionMCPErrToolFailed     = "tool call failed"
	sessionMCPErrMethodNotFound = "method not found"
)

var (
	errSessionMCPAskRefused = errors.New("session MCP ask subscription refused (permissions violation)")
	errSessionMCPNoClient   = errors.New("session MCP: no bus client")
)

// sessionMCPTool is one gateway-served MCP tool authorized for a specific turn.
type sessionMCPTool struct {
	Name        string
	Description string
	InputSchema map[string]any
	Call        func(ctx context.Context, args json.RawMessage) (text string, isErr bool, err error)
}

// sessionMCPProvider serves one named MCP server to session pods over NATS.
// Tools returns the exact tools authorized for (rec, ref) at this instant;
// returning nil/empty omits the server from projection and refuses all calls.
// Projection runs pre-spawn before PodName, ActiveTask, or cold rehydration
// authors are stored; providers needing incarnation history should use
// delegateAuthors.
type sessionMCPProvider interface {
	Name() string
	Tools(rec *SessionRecord, ref *TaskRef) []sessionMCPTool
}

type sessionMCPInitResult struct {
	ProtocolVersion string `json:"protocolVersion"`
	Capabilities    struct {
		Tools struct{} `json:"tools"`
	} `json:"capabilities"`
	ServerInfo struct {
		Name    string `json:"name"`
		Version string `json:"version"`
	} `json:"serverInfo"`
}

type sessionMCPLimiter struct {
	mu     sync.Mutex
	total  int
	max    int
	perPod int
	byPod  map[string]int
}

func newSessionMCPLimiter(maxTotal, maxPerPod int) *sessionMCPLimiter {
	return &sessionMCPLimiter{max: maxTotal, perPod: maxPerPod, byPod: map[string]int{}}
}

func (l *sessionMCPLimiter) take(pod string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.total >= l.max || l.byPod[pod] >= l.perPod {
		return false
	}
	l.total++
	l.byPod[pod]++
	return true
}

func (l *sessionMCPLimiter) release(pod string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.total--
	if n := l.byPod[pod] - 1; n <= 0 {
		delete(l.byPod, pod)
	} else {
		l.byPod[pod] = n
	}
}

func (g *Gateway) registerSessionMCPProvider(p sessionMCPProvider) {
	if p == nil || p.Name() == "" {
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if i := slices.IndexFunc(g.sessionMCPProviders, func(cur sessionMCPProvider) bool { return cur.Name() == p.Name() }); i >= 0 {
		g.sessionMCPProviders[i] = p
		return
	}
	g.sessionMCPProviders = append(g.sessionMCPProviders, p)
}

func (g *Gateway) sessionMCPProvidersSnapshot() []sessionMCPProvider {
	g.mu.Lock()
	defer g.mu.Unlock()
	return slices.Clone(g.sessionMCPProviders)
}

// sessionMCPPart projects each provider's authorized tools for (rec, ref) into
// a validated sessionMCP data part, or returns false when none are authorized.
func (g *Gateway) sessionMCPPart(rec *SessionRecord, ref *TaskRef) (lib.Part, bool) {
	providers := g.sessionMCPProvidersSnapshot()
	if rec == nil || ref == nil || len(providers) == 0 {
		return lib.Part{}, false
	}
	var servers []lib.SessionMCPServer
	for _, p := range providers {
		tools := p.Tools(rec, ref)
		if len(tools) == 0 {
			continue
		}
		names := make([]string, len(tools))
		for i, t := range tools {
			names[i] = t.Name
		}
		servers = append(servers, lib.SessionMCPServer{Name: p.Name(), Tools: names})
	}
	if len(servers) == 0 {
		return lib.Part{}, false
	}
	part, err := lib.SessionMCPPart(lib.SessionMCPPayload{Servers: servers})
	if err != nil {
		g.log.Warn("session MCP part not attached", lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "err", err)
		return lib.Part{}, false
	}
	return part, true
}

// startSessionMCPAsks subscribes to mcp.session.ask.* and dispatches each valid
// ask in a concurrency-bounded goroutine, retrying on initial subscribe errors
// and NATS permission refusals until ctx ends or stop is called.
func (g *Gateway) startSessionMCPAsks(ctx context.Context) (func(), error) {
	if g.client == nil {
		return func() {}, errSessionMCPNoClient
	}
	if err := ctx.Err(); err != nil {
		return func() {}, err
	}
	subCtx, cancel := context.WithCancel(ctx)
	limiter := newSessionMCPLimiter(sessionMCPMaxInFlight, sessionMCPMaxPerPod)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isSessionMCPAskRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	handler := func(m *nats.Msg) {
		pod, ok := lib.ParseSessionMCPAskSubject(m.Subject)
		if subCtx.Err() != nil || !ok || m.Reply == "" || !lib.ValidSessionMCPReplySubject(pod, m.Reply) {
			return
		}
		if !limiter.take(pod) {
			g.respondSessionMCP(subCtx, m, lib.SessionMCPResponse{Error: sessionMCPErrBusy})
			return
		}
		go func(m *nats.Msg) {
			defer limiter.release(pod)
			g.respondSessionMCP(subCtx, m, g.handleSessionMCPAsk(subCtx, pod, m.Data))
		}(m)
	}
	ready, done := make(chan error, 1), make(chan struct{})
	go func() {
		defer close(done)
		defer remove()
		first := true
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(lib.SessionMCPAskWildcard, handler)
			if first {
				first = false
				ready <- err
			}
			if err == nil {
				select {
				case <-subCtx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errSessionMCPAskRefused
				}
			}
			g.log.Warn("session MCP ask subscription failed; retrying", "err", err, "in", sessionMCPAskRetry)
			select {
			case <-subCtx.Done():
				return
			case <-time.After(sessionMCPAskRetry):
			}
		}
	}()
	var stopOnce sync.Once
	return func() { stopOnce.Do(func() { cancel(); <-done }) }, <-ready
}

func isSessionMCPAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, sessionMCPPermViolation)) &&
		strings.Contains(text, sessionMCPSubRefusedPattern)
}

func (g *Gateway) respondSessionMCP(ctx context.Context, m *nats.Msg, resp lib.SessionMCPResponse) {
	data, err := lib.MarshalSessionMCPResponse(resp)
	if err != nil {
		data, err = lib.MarshalSessionMCPResponse(lib.SessionMCPResponse{Error: sessionMCPErrResponseTooBig})
	}
	if err != nil || ctx.Err() != nil {
		return
	}
	if err := m.Respond(data); err != nil {
		g.log.Warn("session MCP response publish failed", "subject", m.Subject, "err", err)
	}
}

func (g *Gateway) handleSessionMCPAsk(ctx context.Context, pod string, data []byte) lib.SessionMCPResponse {
	req, err := lib.ParseSessionMCPRequest(data)
	if err != nil {
		return lib.SessionMCPResponse{Error: sessionMCPErrMalformed}
	}
	providers := g.sessionMCPProvidersSnapshot()
	idx := slices.IndexFunc(providers, func(p sessionMCPProvider) bool { return p.Name() == req.Server })
	if idx < 0 {
		return lib.SessionMCPResponse{Error: sessionMCPErrUnauthorized}
	}
	callCtx, cancel := context.WithTimeout(ctx, sessionMCPCallTimeout)
	defer cancel()
	tools, correlationID, deny := g.resolveSessionMCPTools(callCtx, pod, req.TaskID, providers[idx])
	if deny != "" {
		return lib.SessionMCPResponse{Error: deny}
	}
	var rpcReq mcpproto.Request
	if err := json.Unmarshal(req.Payload, &rpcReq); err != nil || !validSessionMCPRequestID(rpcReq.ID) ||
		rpcReq.JSONRPC != mcpproto.JSONRPCVersion || rpcReq.Method == "" {
		id := json.RawMessage(sessionMCPNullID)
		if validSessionMCPRequestID(rpcReq.ID) {
			id = rpcReq.ID
		}
		return encodeSessionMCPRPC(mcpproto.Response{JSONRPC: mcpproto.JSONRPCVersion, ID: id, Error: &mcpproto.Error{Code: mcpproto.ErrInvalidRequest, Message: sessionMCPErrInvalidRequest}})
	}
	return encodeSessionMCPRPC(g.dispatchSessionMCPRPC(callCtx, providers[idx].Name(), req.TaskID, correlationID, tools, rpcReq))
}

func (g *Gateway) resolveSessionMCPTools(ctx context.Context, pod, taskID string, provider sessionMCPProvider) ([]sessionMCPTool, string, string) {
	key, err := g.lookupTaskSession(ctx, taskID)
	switch {
	case err != nil:
		return nil, "", sessionMCPErrReadFailed
	case key == "":
		return nil, "", sessionMCPErrUnauthorized
	}
	if pre, err := g.reg.Get(ctx, key); err == nil && pre != nil && pre.PodName != "" && pre.PodName != pod {
		return nil, "", sessionMCPErrUnauthorized
	}
	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()

	var rec *SessionRecord
	if err := withRetry(kvRetryAttempts, func() (e error) { rec, e = g.reg.Get(ctx, key); return e }); err != nil {
		return nil, "", sessionMCPErrReadFailed
	}
	if rec == nil || rec.PodName == "" || rec.PodName != pod ||
		rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID || rec.ActiveTask.Detached {
		return nil, "", sessionMCPErrUnauthorized
	}
	ref, ok := rec.TaskRefFor(taskID)
	if !ok || ref.TerminalObserved || ref.Canceled || ref.Addressee != pod || ref.Role != "" || ref.Tier != "" {
		return nil, "", sessionMCPErrUnauthorized
	}
	if tools := provider.Tools(rec, &ref); len(tools) > 0 {
		return tools, ref.CorrelationID, ""
	}
	return nil, "", sessionMCPErrUnauthorized
}

func (g *Gateway) dispatchSessionMCPRPC(ctx context.Context, server, taskID, correlationID string, tools []sessionMCPTool, req mcpproto.Request) mcpproto.Response {
	resp := mcpproto.Response{JSONRPC: mcpproto.JSONRPCVersion, ID: req.ID}
	switch req.Method {
	case mcpproto.MethodInitialize:
		versions := mcpproto.SupportedProtocolVersions()
		var p struct {
			ProtocolVersion string `json:"protocolVersion"`
		}
		var initRes sessionMCPInitResult
		initRes.ProtocolVersion = versions[0]
		if len(req.Params) > 0 && json.Unmarshal(req.Params, &p) == nil && slices.Contains(versions, p.ProtocolVersion) {
			initRes.ProtocolVersion = p.ProtocolVersion
		}
		initRes.ServerInfo.Name, initRes.ServerInfo.Version = server, sessionMCPServerVersion
		resp.Result = initRes
	case mcpproto.MethodPing:
		resp.Result = struct{}{}
	case mcpproto.MethodToolsList:
		defs := make([]mcpproto.ToolDefinition, len(tools))
		for i, t := range tools {
			schema := t.InputSchema
			if schema == nil {
				schema = map[string]any{sessionMCPSchemaTypeKey: sessionMCPSchemaTypeObject}
			}
			defs[i] = mcpproto.ToolDefinition{Name: t.Name, Description: t.Description, InputSchema: schema}
		}
		resp.Result = struct {
			Tools []mcpproto.ToolDefinition `json:"tools"`
		}{Tools: defs}
	case mcpproto.MethodToolsCall:
		name, args, err := decodeSessionMCPCallParams(req.Params)
		if err != nil {
			resp.Error = &mcpproto.Error{Code: mcpproto.ErrInvalidParams, Message: sessionMCPErrInvalidParams}
			return resp
		}
		idx := slices.IndexFunc(tools, func(t sessionMCPTool) bool { return t.Name == name })
		if idx < 0 {
			resp.Error = &mcpproto.Error{Code: mcpproto.ErrInvalidParams, Message: sessionMCPErrToolDenied}
			return resp
		}
		text, isErr := sessionMCPErrToolFailed, true
		if tools[idx].Call != nil {
			var callErr error
			if text, isErr, callErr = tools[idx].Call(ctx, args); callErr != nil {
				g.log.Warn("session MCP tool call failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "server", server, "tool", name, "err", callErr)
				text, isErr = sessionMCPErrToolFailed, true
			}
		}
		resp.Result = mcpproto.CallToolResult{Content: []mcpproto.TextContent{{Type: mcpproto.ContentTypeText, Text: text}}, IsError: isErr}
	default:
		resp.Error = &mcpproto.Error{Code: mcpproto.ErrMethodNotFound, Message: sessionMCPErrMethodNotFound}
	}
	return resp
}

func decodeSessionMCPCallParams(raw json.RawMessage) (string, json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != sessionMCPObjectOpen {
		return "", nil, errors.New(sessionMCPErrInvalidParams)
	}
	var p struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments,omitempty"`
		Meta      json.RawMessage `json:"_meta,omitempty"`
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil || p.Name == "" {
		return "", nil, errors.New(sessionMCPErrInvalidParams)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return "", nil, errors.New(sessionMCPErrInvalidParams)
	}
	args := bytes.TrimSpace(p.Arguments)
	if len(args) == 0 || bytes.Equal(args, []byte(sessionMCPNullID)) {
		return p.Name, json.RawMessage(sessionMCPEmptyObject), nil
	}
	if args[0] != sessionMCPObjectOpen {
		return "", nil, errors.New(sessionMCPErrInvalidParams)
	}
	return p.Name, args, nil
}

func validSessionMCPRequestID(id json.RawMessage) bool {
	id = bytes.TrimSpace(id)
	return len(id) > 0 && (id[0] == '"' || id[0] == '-' || (id[0] >= '0' && id[0] <= '9'))
}

func encodeSessionMCPRPC(resp mcpproto.Response) lib.SessionMCPResponse {
	b, err := json.Marshal(resp)
	if err != nil {
		return lib.SessionMCPResponse{Error: sessionMCPErrToolFailed}
	}
	if len(b) > lib.SessionMCPResponseMaxBytes {
		return lib.SessionMCPResponse{Error: sessionMCPErrResponseTooBig}
	}
	return lib.SessionMCPResponse{Payload: b}
}
