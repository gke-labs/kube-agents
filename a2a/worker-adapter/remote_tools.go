package workeradapter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
)

const (
	// DefaultRemoteToolsSocket is the default base path for a session turn's
	// per-turn remote-tools Unix socket on the pod's scratch emptyDir.
	DefaultRemoteToolsSocket = "/scratch/a2a-tools.sock"

	remoteToolsSocketLabel = "remote-tools"
	remoteToolsUnixNetwork = "unix"
	remoteToolsDirPerm     = 0o700
	remoteToolsSockPerm    = 0o600
	remoteToolsReadMargin  = 2
	remoteToolsNewline     = '\n'
	remoteToolsMCPNameSep  = "_"

	// Nested timeout ladder (strictly increasing from bus to harness):
	// NATS RPC (12s) < adapter socket deadline (14s) < harness client (15s).
	sessionToolRPCTimeout   = 12 * time.Second
	sessionToolConnDeadline = 14 * time.Second

	remoteToolErrUnreadable  = "unreadable tool call request"
	remoteToolErrArgsTooBig  = "tool arguments exceed the maximum allowed size"
	remoteToolErrNotAllowed  = "tool is not allowed in this turn"
	remoteToolErrTurnEnded   = "the turn has ended"
	remoteToolErrUnavailable = "the remote tool service is temporarily unavailable"
)

type remoteToolsDriver interface {
	Driver
	WithRemoteTools(tools []lib.SessionToolDecl, socket string) Driver
}

func withRemoteTools(d Driver, tools []lib.SessionToolDecl, socket string) Driver {
	if r, ok := d.(remoteToolsDriver); ok && len(tools) > 0 && socket != "" {
		return r.WithRemoteTools(tools, socket)
	}
	return d
}

type sessionToolCaller interface {
	Call(ctx context.Context, req lib.SessionToolRequest) (lib.SessionToolResponse, error)
}

type natsSessionToolCaller struct {
	nc      *nats.Conn
	pod     string
	timeout time.Duration
}

func (c natsSessionToolCaller) Call(ctx context.Context, req lib.SessionToolRequest) (lib.SessionToolResponse, error) {
	if c.nc == nil || c.pod == "" {
		return lib.SessionToolResponse{}, errors.New("no bus connection or pod identity")
	}
	data, err := lib.MarshalSessionToolRequest(req)
	if err != nil {
		return lib.SessionToolResponse{}, err
	}
	timeout := c.timeout
	if timeout <= 0 {
		timeout = sessionToolRPCTimeout
	}
	reply := lib.SessionToolReplySubject(c.pod, nuid.Next())
	sub, err := c.nc.SubscribeSync(reply)
	if err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("subscribing to tool reply: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	rctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	if err := c.nc.PublishRequest(lib.SessionToolAskSubject(c.pod), reply, data); err != nil {
		return lib.SessionToolResponse{}, fmt.Errorf("sending tool ask: %w", err)
	}
	msg, err := sub.NextMsgWithContext(rctx)
	if err != nil {
		return lib.SessionToolResponse{}, err
	}
	return lib.ParseSessionToolResponse(msg.Data)
}

func (a *adapter) sessionToolCallerFor() sessionToolCaller {
	if a.remoteToolCaller != nil {
		return a.remoteToolCaller
	}
	return natsSessionToolCaller{nc: a.nc, pod: a.cfg.Addressee()}
}

// startTurnRemoteTools reads the submission's sessionTools part, drops names
// colliding with local tools, and opens a private per-turn Unix socket that
// relays allowed calls to the gateway with a.taskID stamped onto every ask.
func (a *adapter) startTurnRemoteTools(ctx context.Context, origin *lib.Envelope, drv Driver) ([]lib.SessionToolDecl, string, func()) {
	noop := func() {}
	if !a.cfg.RemoteToolsEnabled || a.cfg.ProfileExecutor || a.dispatched || origin == nil {
		return nil, "", noop
	}
	if _, ok := drv.(remoteToolsDriver); !ok {
		return nil, "", noop
	}
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		a.log.Warn("remote tools: unreadable submission payload; running without session tools", "err", err)
		return nil, "", noop
	}
	payload, ok, err := lib.SessionToolsOf(m.Parts)
	if err != nil {
		a.log.Warn("remote tools: malformed sessionTools part; running without session tools", "err", err)
		return nil, "", noop
	}
	if !ok || len(payload.Tools) == 0 {
		return nil, "", noop
	}
	reserved := reservedRemoteToolNames(drv, a.cfg.PersonaMCP)
	projected := make([]lib.SessionToolDecl, 0, len(payload.Tools))
	allowed := make(map[string]bool, len(payload.Tools))
	for _, d := range payload.Tools {
		if reserved[d.Name] {
			a.log.Warn("remote tools: skipping tool that collides with a local tool", "tool", d.Name)
			continue
		}
		projected = append(projected, d)
		allowed[d.Name] = true
	}
	if len(projected) == 0 {
		return nil, "", noop
	}
	base := a.cfg.RemoteToolsSocket
	if base == "" {
		base = DefaultRemoteToolsSocket
	}
	sock, err := taskRandomSocket(base, remoteToolsSocketLabel)
	if err != nil {
		a.log.Warn("remote tools: could not allocate socket path; running without session tools", "err", err)
		return nil, "", noop
	}
	stop, err := startSessionToolsListener(ctx, sock, a.taskID, allowed, a.sessionToolCallerFor(), a.log)
	if err != nil {
		a.log.Warn("remote tools: could not start socket listener; running without session tools", "err", err)
		return nil, "", noop
	}
	return projected, sock, stop
}

func reservedRemoteToolNames(drv Driver, personaMCP []persona.MCPServer) map[string]bool {
	reserved := map[string]bool{persona.ReservedServer + remoteToolsMCPNameSep + DelegateToolName: true}
	for _, name := range toolgrant.CoreAgentReservedToolNames() {
		reserved[name] = true
	}
	addMCP := func(server string, tools []string) {
		for _, t := range tools {
			reserved[server+remoteToolsMCPNameSep+t] = true
		}
	}
	for _, s := range personaMCP {
		addMCP(s.Name, s.Tools)
	}
	if c, ok := drv.(coreAgentDriver); ok {
		for _, name := range c.Policy.Tools {
			reserved[name] = true
		}
		for _, s := range c.MCP {
			addMCP(s.Name, s.Tools)
		}
	}
	return reserved
}

func startSessionToolsListener(turnCtx context.Context, path, taskID string, allowed map[string]bool, caller sessionToolCaller, log *slog.Logger) (func(), error) {
	if log == nil {
		log = slog.Default()
	}
	if err := os.MkdirAll(filepath.Dir(path), remoteToolsDirPerm); err != nil {
		return nil, err
	}
	_ = os.Remove(path)
	ln, err := net.Listen(remoteToolsUnixNetwork, path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, remoteToolsSockPerm); err != nil {
		_ = ln.Close()
		_ = os.Remove(path)
		return nil, err
	}
	lctx, cancel := context.WithCancel(turnCtx)
	var once sync.Once
	stop := func() {
		once.Do(func() { cancel(); _ = ln.Close(); _ = os.Remove(path) })
	}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go serveSessionToolConn(lctx, conn, taskID, allowed, caller, log)
		}
	}()
	return stop, nil
}

func serveSessionToolConn(turnCtx context.Context, conn net.Conn, taskID string, allowed map[string]bool, caller sessionToolCaller, log *slog.Logger) {
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(sessionToolConnDeadline))
	stopRead := context.AfterFunc(turnCtx, func() { _ = conn.SetReadDeadline(time.Now()) })
	defer stopRead()
	replyErr := func(msg string) { writeSessionToolResponse(conn, lib.SessionToolResponse{Error: msg}) }

	if turnCtx.Err() != nil {
		replyErr(remoteToolErrTurnEnded)
		return
	}
	raw, err := bufio.NewReader(io.LimitReader(conn, lib.SessionToolRequestMaxBytes+remoteToolsReadMargin)).ReadBytes(remoteToolsNewline)
	if err != nil && (!errors.Is(err, io.EOF) || len(bytes.TrimSpace(raw)) == 0) {
		if turnCtx.Err() != nil {
			replyErr(remoteToolErrTurnEnded)
			return
		}
		log.Warn("remote tools: unreadable request", "err", err)
		replyErr(remoteToolErrUnreadable)
		return
	}
	local, err := lib.ParseSessionToolCall(bytes.TrimSpace(raw))
	if err != nil {
		log.Warn("remote tools: malformed request", "err", err)
		if errors.Is(err, lib.ErrSessionToolTooLarge) {
			replyErr(remoteToolErrArgsTooBig)
		} else {
			replyErr(remoteToolErrUnreadable)
		}
		return
	}
	if !allowed[local.Tool] {
		log.Warn("remote tools: rejected unprojected tool", "tool", local.Tool)
		replyErr(remoteToolErrNotAllowed)
		return
	}
	resp, err := caller.Call(turnCtx, lib.SessionToolRequest{TaskID: taskID, Tool: local.Tool, Args: local.Args})
	if err != nil {
		switch {
		case turnCtx.Err() != nil:
			replyErr(remoteToolErrTurnEnded)
		case errors.Is(err, lib.ErrSessionToolTooLarge):
			log.Warn("remote tools: request exceeds wire bound", "tool", local.Tool, "err", err)
			replyErr(remoteToolErrArgsTooBig)
		default:
			log.Warn("remote tools: gateway call failed", "tool", local.Tool, "err", err)
			replyErr(remoteToolErrUnavailable)
		}
		return
	}
	writeSessionToolResponse(conn, resp)
}

func writeSessionToolResponse(conn net.Conn, resp lib.SessionToolResponse) {
	data, err := lib.MarshalSessionToolResponse(resp)
	if err != nil {
		if data, err = lib.MarshalSessionToolResponse(lib.SessionToolResponse{Error: remoteToolErrUnavailable}); err != nil {
			return
		}
	}
	_, _ = conn.Write(append(data, remoteToolsNewline))
}
