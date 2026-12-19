package workeradapter

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Narrow conversational memory MCP server (`worker-adapter memory-mcp`).
//
// Exposes four tools (remember, forget, forget_all, list_memories) over stdio
// MCP and forwards each call to the parent adapter over a per-turn 0600 Unix
// socket. The adapter binds the call to the active task ID and sends an
// attested-pod RPC to the gateway, which enforces user attribution and scope.
const (
	// UserMemoryMCPCommand is the subcommand cmd/worker-adapter dispatches to
	// run this stdio MCP server.
	UserMemoryMCPCommand = "memory-mcp"
	// UserMemoryMCPServer is the MCP server name registered with core-agent.
	UserMemoryMCPServer = "memory"

	UserMemoryToolRemember  = lib.UserMemoryOpRemember
	UserMemoryToolForget    = lib.UserMemoryOpForget
	UserMemoryToolForgetAll = lib.UserMemoryOpForgetAll
	UserMemoryToolList      = lib.UserMemoryOpList

	EnvUserMemorySocket     = "A2A_MEMORY_SOCKET"
	DefaultUserMemorySocket = "/scratch/a2a-memory.sock"
	// EnvUserMemoryState carries the gateway-classified turn state
	// (attributed, shared-space, unattributable) into the MCP server so tool
	// descriptions reflect whether personal memory is available on this turn.
	EnvUserMemoryState = "A2A_MEMORY_STATE"

	userMemoryExchangeTimeout    = 15 * time.Second
	userMemoryJSONRPCVersion     = "2.0"
	userMemoryServerVersion      = "1"
	userMemoryMethodNotFoundCode = -32601

	userMemoryDescRemember          = "Save a short preference or fact to conversational memory so it is recalled in future conversations. Defaults to personal scope (private to the speaking user). Never store operational runbooks, cluster procedures, secrets, or credentials here."
	userMemoryDescRememberSharedTip = " Personal memory is unavailable in this conversation; pass scope=\"shared\" only for team-wide conversational facts."
	userMemoryDescList              = "List saved conversational memory notes with their IDs. Defaults to personal scope."
	userMemoryDescForget            = "Remove a saved conversational memory note by its note ID (from list_memories) or a short matching phrase."
	userMemoryDescForgetAll         = "Remove all of the speaking user's personal conversational memory notes. Never removes shared team notes."

	userMemoryParamTextDesc      = "Concise note text to remember (for example, 'Default cluster is prod-us-east' or 'Prefer brief bullet summaries')."
	userMemoryParamScopeDesc     = "Memory scope: \"personal\" (default, private to the speaker in direct conversations) or \"shared\" (visible across team conversations)."
	userMemoryParamIDDesc        = "The note ID returned by list_memories (preferred), or a short phrase identifying the note to remove."
	userMemoryErrUnknownTool     = "unknown tool"
	userMemoryErrBadArgs         = "invalid tool arguments"
	userMemoryErrTextRequired    = "text is required"
	userMemoryErrTextTooLong     = "memory note exceeds the maximum allowed length"
	userMemoryErrIDRequired      = "id is required"
	userMemoryErrInvalidScope    = "scope must be \"personal\" or \"shared\""
	userMemoryErrChannelUnavail  = "the memory channel is unavailable: "
	userMemoryMethodInitialize   = "initialize"
	userMemoryMethodToolsList    = "tools/list"
	userMemoryMethodToolsCall    = "tools/call"
	userMemoryMethodPing         = "ping"
	userMemoryMethodNotFoundPref = "method not found: "
)

// UserMemoryTools returns the exact tool names served by ServeUserMemoryMCP,
// in registration order.
func UserMemoryTools() []string {
	return []string{
		UserMemoryToolRemember,
		UserMemoryToolForget,
		UserMemoryToolForgetAll,
		UserMemoryToolList,
	}
}

// UserMemorySocketPath resolves the Unix socket agreed on by the adapter and
// memory-mcp subcommand: EnvUserMemorySocket if set, else DefaultUserMemorySocket.
func UserMemorySocketPath() string {
	if p := os.Getenv(EnvUserMemorySocket); p != "" {
		return p
	}
	return DefaultUserMemorySocket
}

// UserMemoryStateFromEnv reads the gateway-classified turn state written by
// turnUserMemoryServer into EnvUserMemoryState.
func UserMemoryStateFromEnv() string {
	return strings.TrimSpace(os.Getenv(EnvUserMemoryState))
}

func userMemoryToolSchemas(state string) []any {
	scopeProp := map[string]any{
		"type":        "string",
		"enum":        []string{lib.UserMemoryScopePersonal, lib.UserMemoryScopeShared},
		"description": userMemoryParamScopeDesc,
	}
	rememberDesc := userMemoryDescRemember
	if state == lib.UserMemoryStateSharedSpace || state == lib.UserMemoryStateUnattributable {
		rememberDesc += userMemoryDescRememberSharedTip
	}
	return []any{
		map[string]any{
			"name":        UserMemoryToolRemember,
			"description": rememberDesc,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"text":  map[string]any{"type": "string", "description": userMemoryParamTextDesc},
					"scope": scopeProp,
				},
				"required": []string{"text"},
			},
		},
		map[string]any{
			"name":        UserMemoryToolList,
			"description": userMemoryDescList,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"scope": scopeProp,
				},
				"required": []string{},
			},
		},
		map[string]any{
			"name":        UserMemoryToolForget,
			"description": userMemoryDescForget,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"id":    map[string]any{"type": "string", "description": userMemoryParamIDDesc},
					"scope": scopeProp,
				},
				"required": []string{"id"},
			},
		},
		map[string]any{
			"name":        UserMemoryToolForgetAll,
			"description": userMemoryDescForgetAll,
			"inputSchema": map[string]any{
				"type":       "object",
				"properties": map[string]any{},
				"required":   []string{},
			},
		},
	}
}

// ServeUserMemoryMCP runs the stdio MCP server for conversational memory tools
// until in closes or ctx ends.
func ServeUserMemoryMCP(ctx context.Context, in io.Reader, out io.Writer, socketPath, state string, log *slog.Logger) error {
	if log == nil {
		log = slog.Default()
	}
	sc := bufio.NewScanner(in)
	sc.Buffer(make([]byte, 0, scannerInitialBytes), mcpLineMaxBytes)
	enc := json.NewEncoder(out)
	for sc.Scan() {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		line := sc.Bytes()
		if len(line) == 0 {
			continue
		}
		var req rpcRequest
		if err := json.Unmarshal(line, &req); err != nil {
			log.Warn("memory-mcp: unreadable line", "err", err)
			continue
		}
		if len(req.ID) == 0 {
			continue
		}
		resp := rpcResponse{JSONRPC: userMemoryJSONRPCVersion, ID: req.ID}
		switch req.Method {
		case userMemoryMethodInitialize:
			resp.Result = map[string]any{
				"protocolVersion": mcpProtocolVersion,
				"capabilities":    map[string]any{"tools": map[string]any{}},
				"serverInfo":      map[string]any{"name": UserMemoryMCPServer, "version": userMemoryServerVersion},
			}
		case userMemoryMethodToolsList:
			resp.Result = map[string]any{"tools": userMemoryToolSchemas(state)}
		case userMemoryMethodToolsCall:
			resp.Result = callUserMemoryTool(req.Params, socketPath, log)
		case userMemoryMethodPing:
			resp.Result = map[string]any{}
		default:
			resp.Error = &rpcError{Code: userMemoryMethodNotFoundCode, Message: userMemoryMethodNotFoundPref + req.Method}
		}
		if err := enc.Encode(resp); err != nil {
			return err
		}
	}
	return sc.Err()
}

func validateUserMemoryScopeArg(scope string) (string, string) {
	scope = strings.TrimSpace(scope)
	if scope == "" {
		return "", ""
	}
	if scope != lib.UserMemoryScopePersonal && scope != lib.UserMemoryScopeShared {
		return "", userMemoryErrInvalidScope
	}
	return scope, ""
}

func callUserMemoryTool(params json.RawMessage, socketPath string, log *slog.Logger) map[string]any {
	var p struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
	}
	if err := json.Unmarshal(params, &p); err != nil {
		return toolText(userMemoryErrBadArgs, true)
	}
	var req userMemoryLocalRequest
	switch p.Name {
	case UserMemoryToolRemember:
		var args struct {
			Text  string `json:"text"`
			Scope string `json:"scope"`
		}
		if len(p.Arguments) > 0 {
			if err := json.Unmarshal(p.Arguments, &args); err != nil {
				return toolText(userMemoryErrBadArgs, true)
			}
		}
		text := strings.TrimSpace(args.Text)
		if text == "" {
			return toolText(userMemoryErrTextRequired, true)
		}
		if len(text) > lib.UserMemoryMaxEntryBytes {
			return toolText(userMemoryErrTextTooLong, true)
		}
		scope, why := validateUserMemoryScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpRemember, Text: text, Scope: scope}

	case UserMemoryToolList:
		var args struct {
			Scope string `json:"scope"`
		}
		if len(p.Arguments) > 0 {
			if err := json.Unmarshal(p.Arguments, &args); err != nil {
				return toolText(userMemoryErrBadArgs, true)
			}
		}
		scope, why := validateUserMemoryScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpList, Scope: scope}

	case UserMemoryToolForget:
		var args struct {
			ID    string `json:"id"`
			Scope string `json:"scope"`
		}
		if len(p.Arguments) > 0 {
			if err := json.Unmarshal(p.Arguments, &args); err != nil {
				return toolText(userMemoryErrBadArgs, true)
			}
		}
		id := strings.TrimSpace(args.ID)
		if id == "" {
			return toolText(userMemoryErrIDRequired, true)
		}
		scope, why := validateUserMemoryScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpForget, ID: id, Scope: scope}

	case UserMemoryToolForgetAll:
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpForgetAll}

	default:
		return toolText(userMemoryErrUnknownTool, true)
	}

	reply, err := forwardUserMemory(socketPath, req)
	if err != nil {
		log.Warn("memory-mcp: forward failed", userMemoryRPCLogOp, req.Op, "err", err)
		return toolText(userMemoryErrChannelUnavail+err.Error(), true)
	}
	return toolText(reply.Message, !reply.OK)
}

func forwardUserMemory(socketPath string, req userMemoryLocalRequest) (userMemoryLocalReply, error) {
	c, err := net.DialTimeout(userMemoryUnixNetwork, socketPath, userMemoryExchangeTimeout)
	if err != nil {
		return userMemoryLocalReply{}, err
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(userMemoryExchangeTimeout))
	if err := json.NewEncoder(c).Encode(req); err != nil {
		return userMemoryLocalReply{}, err
	}
	var reply userMemoryLocalReply
	if err := json.NewDecoder(c).Decode(&reply); err != nil {
		return userMemoryLocalReply{}, fmt.Errorf("reading memory reply: %w", err)
	}
	return reply, nil
}
