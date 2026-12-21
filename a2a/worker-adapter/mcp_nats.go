package workeradapter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"maps"
	"net"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

const (
	// SessionMCPCommand is the subcommand that relays stdio MCP JSON-RPC over a Unix socket.
	SessionMCPCommand = "mcp-nats"
	// EnvSessionMCPSocket carries the per-turn Unix socket path (off toolChildAllowedNames).
	EnvSessionMCPSocket = "A2A_SESSION_MCP_SOCKET"

	sessionMCPSocketName = "a2a-session-mcp.sock"
	sessionMCPSocketBase = "/scratch/" + sessionMCPSocketName
	sessionMCPSocketTag  = "session-mcp"
	sessionMCPUnixNet    = "unix"
	sessionMCPDirMode    = 0o700
	sessionMCPSockMode   = 0o600

	// Timeout nesting: NATS RPC (12s) < local conn deadline (14s) < client exchange (15s).
	sessionMCPNATSTimeout     = 12 * time.Second
	sessionMCPConnDeadline    = 14 * time.Second
	sessionMCPExchangeTimeout = 15 * time.Second

	sessionMCPWireOverhead = 4 * 1024
	sessionMCPLocalReqMax  = lib.SessionMCPRequestMaxBytes + sessionMCPWireOverhead
	sessionMCPLocalRespMax = lib.SessionMCPResponseMaxBytes + sessionMCPWireOverhead
	sessionMCPJSONRPCVer   = "2.0"
	sessionMCPNull         = "null"
	sessionMCPNewline      = '\n'

	sessionMCPErrUnavailable = "session MCP unavailable"
	sessionMCPErrBadRequest  = "invalid session MCP request"
	sessionMCPErrTurnEnded   = "session turn ended"
	sessionMCPErrRPCFailed   = "gateway MCP request failed"
	sessionMCPErrTooLarge    = "session MCP request exceeds size limit"
)

type sessionMCPLocalRequest struct {
	Server  string          `json:"server"`
	Payload json.RawMessage `json:"payload"`
}

type sessionMCPCaller interface {
	Call(ctx context.Context, req lib.SessionMCPRequest) (lib.SessionMCPResponse, error)
}

type natsSessionMCPCaller struct {
	nc      *nats.Conn
	pod     string
	timeout time.Duration
}

func (c natsSessionMCPCaller) Call(ctx context.Context, req lib.SessionMCPRequest) (lib.SessionMCPResponse, error) {
	if err := ctx.Err(); err != nil {
		return lib.SessionMCPResponse{}, err
	}
	if c.nc == nil || c.pod == "" {
		return lib.SessionMCPResponse{}, errors.New(sessionMCPErrUnavailable)
	}
	data, err := lib.MarshalSessionMCPRequest(req)
	if err != nil {
		return lib.SessionMCPResponse{}, err
	}
	timeout := c.timeout
	if timeout <= 0 {
		timeout = sessionMCPNATSTimeout
	}
	reply := lib.SessionMCPReplySubject(c.pod, nuid.Next())
	sub, err := c.nc.SubscribeSync(reply)
	if err != nil {
		return lib.SessionMCPResponse{}, err
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := ctx.Err(); err != nil {
		return lib.SessionMCPResponse{}, err
	}
	if err := c.nc.PublishRequest(lib.SessionMCPAskSubject(c.pod), reply, data); err != nil {
		return lib.SessionMCPResponse{}, err
	}
	rctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	msg, err := sub.NextMsgWithContext(rctx)
	if err != nil {
		return lib.SessionMCPResponse{}, err
	}
	return lib.ParseSessionMCPResponse(msg.Data)
}

// ServeSessionMCP relays newline-delimited JSON-RPC 2.0 requests from in to socketPath
// and writes replies to out. Notifications (no id, or id null) are silently skipped.
func ServeSessionMCP(ctx context.Context, in io.Reader, out io.Writer, socketPath, serverName string, log *slog.Logger) error {
	if socketPath == "" || serverName == "" {
		return errors.New("session MCP requires socket path and server name")
	}
	if log == nil {
		log = slog.Default()
	}
	sc := bufio.NewScanner(in)
	sc.Buffer(make([]byte, 0, scannerInitialBytes), mcpLineMaxBytes)
	for sc.Scan() {
		if err := ctx.Err(); err != nil {
			return err
		}
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		var probe struct {
			ID json.RawMessage `json:"id"`
		}
		if json.Unmarshal(line, &probe) != nil {
			log.Warn("mcp-nats: dropped non-object JSON-RPC line", "server", serverName)
			continue
		}
		id := bytes.TrimSpace(probe.ID)
		if len(id) == 0 || string(id) == sessionMCPNull {
			continue
		}
		resp, err := exchangeSessionMCP(ctx, socketPath, serverName, line)
		if err != nil && ctx.Err() != nil {
			return ctx.Err()
		}
		reply := sessionMCPStdioReply(id, resp, err, serverName, log)
		if _, err := out.Write(reply); err != nil {
			return err
		}
	}
	return sc.Err()
}

func sessionMCPStdioReply(id json.RawMessage, resp lib.SessionMCPResponse, err error, server string, log *slog.Logger) []byte {
	if err != nil {
		log.Warn("mcp-nats: socket exchange failed", "server", server)
		return sessionMCPJSONRPCError(id, sessionMCPErrUnavailable)
	}
	if payload := bytes.TrimSpace(resp.Payload); len(payload) > 0 && string(payload) != sessionMCPNull {
		return append(compactJSON(payload), sessionMCPNewline)
	}
	if resp.Error != "" {
		return sessionMCPJSONRPCError(id, resp.Error)
	}
	return sessionMCPJSONRPCError(id, sessionMCPErrUnavailable)
}

func exchangeSessionMCP(ctx context.Context, socketPath, serverName string, rawLine json.RawMessage) (lib.SessionMCPResponse, error) {
	reqBytes, err := json.Marshal(sessionMCPLocalRequest{Server: serverName, Payload: rawLine})
	if err != nil || len(rawLine) > lib.SessionMCPRequestMaxBytes || len(reqBytes) > sessionMCPLocalReqMax {
		return lib.SessionMCPResponse{Error: sessionMCPErrTooLarge}, nil
	}
	rctx, cancel := context.WithTimeout(ctx, sessionMCPExchangeTimeout)
	defer cancel()
	c, err := (&net.Dialer{Timeout: sessionMCPExchangeTimeout}).DialContext(rctx, sessionMCPUnixNet, socketPath)
	if err != nil {
		return lib.SessionMCPResponse{}, err
	}
	defer c.Close()
	if dl, ok := rctx.Deadline(); ok {
		_ = c.SetDeadline(dl)
	}
	defer context.AfterFunc(rctx, func() { _ = c.SetDeadline(time.Now()) })()
	if _, err := c.Write(append(reqBytes, sessionMCPNewline)); err != nil {
		return lib.SessionMCPResponse{}, err
	}
	var resp lib.SessionMCPResponse
	dec := json.NewDecoder(io.LimitReader(c, sessionMCPLocalRespMax+1))
	dec.DisallowUnknownFields()
	return resp, dec.Decode(&resp)
}

func sessionMCPJSONRPCError(id json.RawMessage, msg string) []byte {
	b, _ := json.Marshal(rpcResponse{JSONRPC: sessionMCPJSONRPCVer, ID: id, Error: &rpcError{Code: jsonRPCServerError, Message: msg}})
	return append(b, sessionMCPNewline)
}

// startSessionMCPListener binds a 0600 Unix socket for one session turn. stop closes the
// listener and removes the socket before canceling in-flight RPCs.
func startSessionMCPListener(ctx context.Context, sockPath, taskID string, allowed map[string]bool, caller sessionMCPCaller, log *slog.Logger) (func(), error) {
	if sockPath == "" || caller == nil || len(allowed) == 0 {
		return nil, errors.New("session MCP listener requires socket path, caller, and allowed servers")
	}
	if log == nil {
		log = slog.Default()
	}
	if err := os.MkdirAll(filepath.Dir(sockPath), sessionMCPDirMode); err != nil {
		return nil, err
	}
	_ = os.Remove(sockPath)
	ln, err := net.Listen(sessionMCPUnixNet, sockPath)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(sockPath, sessionMCPSockMode); err != nil {
		_ = ln.Close()
		_ = os.Remove(sockPath)
		return nil, err
	}
	allowedSet := maps.Clone(allowed)
	turnCtx, cancelTurn := context.WithCancel(ctx)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go serveSessionMCPConn(turnCtx, c, taskID, allowedSet, caller, log)
		}
	}()
	var once sync.Once
	return func() {
		once.Do(func() {
			_ = ln.Close()
			_ = os.Remove(sockPath)
			cancelTurn()
		})
	}, nil
}

func serveSessionMCPConn(ctx context.Context, c net.Conn, taskID string, allowed map[string]bool, caller sessionMCPCaller, log *slog.Logger) {
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(sessionMCPConnDeadline))
	var local sessionMCPLocalRequest
	dec := json.NewDecoder(io.LimitReader(c, sessionMCPLocalReqMax+1))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&local); err != nil {
		log.Warn("session MCP: rejected malformed local request")
		_ = json.NewEncoder(c).Encode(lib.SessionMCPResponse{Error: sessionMCPErrBadRequest})
		return
	}
	if !allowed[local.Server] {
		log.Warn("session MCP: rejected unprojected server", "server", local.Server)
		_ = json.NewEncoder(c).Encode(lib.SessionMCPResponse{Error: sessionMCPErrBadRequest})
		return
	}
	req := lib.SessionMCPRequest{TaskID: taskID, Server: local.Server, Payload: local.Payload}
	if _, err := lib.MarshalSessionMCPRequest(req); err != nil {
		log.Warn("session MCP: rejected invalid local request", "server", local.Server)
		_ = json.NewEncoder(c).Encode(lib.SessionMCPResponse{Error: sessionMCPErrBadRequest})
		return
	}
	if ctx.Err() != nil {
		_ = json.NewEncoder(c).Encode(lib.SessionMCPResponse{Error: sessionMCPErrTurnEnded})
		return
	}
	resp, err := caller.Call(ctx, req)
	if err != nil {
		log.Warn("session MCP: RPC failed", "server", req.Server, "err", err)
		resp = lib.SessionMCPResponse{Error: sessionMCPErrRPCFailed}
		if ctx.Err() != nil {
			resp.Error = sessionMCPErrTurnEnded
		}
	}
	_ = json.NewEncoder(c).Encode(resp)
}

func (a *adapter) startTurnSessionMCP(ctx context.Context, origin *lib.Envelope, drv Driver) ([]coreagentwire.MCPServer, func()) {
	if _, isMCP := drv.(mcpDriver); !isMCP || a.cfg.SessionMCPCommand == "" || a.cfg.ProfileExecutor || a.dispatched || origin == nil {
		return nil, func() {}
	}
	var m lib.Message
	if json.Unmarshal(origin.Payload, &m) != nil {
		return nil, func() {}
	}
	payload, ok, err := lib.SessionMCPOf(m.Parts)
	if err != nil {
		a.log.Warn("session MCP: ignoring malformed part", "err", err)
		return nil, func() {}
	}
	if !ok || len(payload.Servers) == 0 {
		return nil, func() {}
	}
	var servers []lib.SessionMCPServer
	for _, s := range payload.Servers {
		if s.Name == persona.ReservedServer || slices.ContainsFunc(a.cfg.PersonaMCP, func(p persona.MCPServer) bool { return p.Name == s.Name }) {
			a.log.Warn("session MCP: skipping colliding server name", "server", s.Name)
			continue
		}
		servers = append(servers, s)
	}
	if len(servers) == 0 {
		return nil, func() {}
	}
	base := sessionMCPSocketBase
	if a.cfg.SessionMCPSocket != "" {
		base = a.cfg.SessionMCPSocket
	} else if a.cfg.DelegateSocket != "" {
		base = filepath.Join(filepath.Dir(a.cfg.DelegateSocket), sessionMCPSocketName)
	}
	sock, err := taskRandomSocket(base, sessionMCPSocketTag)
	if err != nil {
		a.log.Warn("session MCP: socket setup failed; running without session MCP servers", "err", err)
		return nil, func() {}
	}
	allowed := make(map[string]bool, len(servers))
	for _, s := range servers {
		allowed[s.Name] = true
	}
	stop, err := startSessionMCPListener(ctx, sock, a.taskID, allowed, natsSessionMCPCaller{nc: a.nc, pod: a.cfg.Addressee()}, a.log)
	if err != nil {
		a.log.Warn("session MCP: listener failed; running without session MCP servers", "err", err)
		return nil, func() {}
	}
	wire := make([]coreagentwire.MCPServer, 0, len(servers))
	for _, s := range servers {
		wire = append(wire, coreagentwire.MCPServer{
			Name: s.Name, Command: a.cfg.SessionMCPCommand, Args: []string{SessionMCPCommand, s.Name},
			Env: map[string]string{EnvSessionMCPSocket: sock}, Tools: slices.Clone(s.Tools),
		})
	}
	return wire, stop
}
