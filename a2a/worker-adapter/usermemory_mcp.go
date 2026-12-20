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

	userMemoryDescRemember               = "Save a short personal preference or fact to conversational memory (private to the speaking user) so it is recalled in future conversations. Personal notes only; never store shared team notes, operational runbooks, cluster procedures, secrets, or credentials here."
	userMemoryDescRememberSharedSpaceTip = " Personal memory is unavailable in this shared conversation; if the user asks to remember something, tell them nothing was saved and that personal preferences can be saved in a direct message."
	userMemoryDescRememberNoIdentityTip  = " Personal memory is unavailable in this session because speaker identity cannot be verified; if the user asks to remember something, tell them plainly that nothing was saved."
	userMemoryDescList                   = "List saved conversational memory notes with their IDs. Defaults to personal scope; pass scope=\"shared\" to view read-only shared team notes."
	userMemoryDescListSharedSpaceTip     = " Personal scope is unavailable in this shared conversation (personal notes can be viewed in a direct message); shared scope remains readable."
	userMemoryDescListNoIdentityTip      = " Personal scope is unavailable in this session because speaker identity cannot be verified; shared scope remains readable."
	userMemoryDescForget                 = "Remove one of the speaking user's saved personal conversational memory notes by its note ID (from memory_list_memories) or a short matching phrase. Personal notes only; shared team notes are read-only."
	userMemoryDescForgetAll              = "Remove all of the speaking user's personal conversational memory notes after explicit confirmation. Takes no arguments and never removes shared team notes."
	userMemoryDescPersonalSharedSpaceTip = " Personal memory is unavailable in this shared conversation; personal notes can be managed in a direct message."
	userMemoryDescPersonalNoIdentityTip  = " Personal memory is unavailable in this session because speaker identity cannot be verified; tell the user plainly that personal memory is unavailable here."

	userMemoryParamTextDesc      = "Concise personal note text to remember (for example, 'Default cluster is prod-us-east' or 'Prefer brief bullet summaries')."
	userMemoryParamListScopeDesc = "Memory scope: \"personal\" (default, private to the speaker in direct conversations) or \"shared\" (read-only team notes visible across team conversations)."
	userMemoryParamIDDesc        = "The personal note ID returned by memory_list_memories (preferred), or a short phrase identifying the personal note to remove."
	userMemoryErrUnknownTool     = "unknown tool"
	userMemoryErrBadArgs         = "invalid tool arguments"
	userMemoryErrTrailingData    = "trailing data"
	userMemoryErrTextRequired    = "text is required"
	userMemoryErrTextTooLong     = "memory note exceeds the maximum allowed length"
	userMemoryErrIDRequired      = "id is required"
	userMemoryErrIDTooLong       = "forget id exceeds the maximum allowed length"
	userMemoryErrInvalidScope    = "scope must be \"personal\" or \"shared\""
	userMemoryErrSharedReadOnly  = "shared team notes are read-only; only personal memories can be saved or forgotten"
	userMemoryErrPersonalScope   = "only personal scope is supported for this tool"
	userMemoryErrForgetAllScope  = "forget_all clears only your personal memories; shared team notes are read-only"
	userMemoryErrForgetAllArgs   = "forget_all takes no arguments"
	userMemoryMethodInitialize   = "initialize"
	userMemoryMethodToolsList    = "tools/list"
	userMemoryMethodToolsCall    = "tools/call"
	userMemoryMethodPing         = "ping"
	userMemoryMethodNotFoundPref = "method not found: "
	userMemoryJSONNull           = "null"
)

// UserMemoryTools returns the exact tool names served by ServeUserMemoryMCP,
// in registration order matching userMemoryToolSchemas.
func UserMemoryTools() []string {
	return []string{
		UserMemoryToolRemember,
		UserMemoryToolList,
		UserMemoryToolForget,
		UserMemoryToolForgetAll,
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
	listScopeProp := map[string]any{
		"type":        "string",
		"enum":        []string{lib.UserMemoryScopePersonal, lib.UserMemoryScopeShared},
		"description": userMemoryParamListScopeDesc,
	}
	rememberDesc := userMemoryDescRemember
	listDesc := userMemoryDescList
	forgetDesc := userMemoryDescForget
	forgetAllDesc := userMemoryDescForgetAll
	switch strings.TrimSpace(state) {
	case "", lib.UserMemoryStateAttributed:
		// Personal memory is available on this turn.
	case lib.UserMemoryStateSharedSpace:
		rememberDesc += userMemoryDescRememberSharedSpaceTip
		listDesc += userMemoryDescListSharedSpaceTip
		forgetDesc += userMemoryDescPersonalSharedSpaceTip
		forgetAllDesc += userMemoryDescPersonalSharedSpaceTip
	default:
		// Unattributable, unattended, or any unrecognized non-attributed state:
		// speaker identity cannot be verified; never redirect to a DM.
		rememberDesc += userMemoryDescRememberNoIdentityTip
		listDesc += userMemoryDescListNoIdentityTip
		forgetDesc += userMemoryDescPersonalNoIdentityTip
		forgetAllDesc += userMemoryDescPersonalNoIdentityTip
	}
	return []any{
		map[string]any{
			"name":        UserMemoryToolRemember,
			"description": rememberDesc,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"text": map[string]any{"type": "string", "description": userMemoryParamTextDesc},
				},
				"required":             []string{"text"},
				"additionalProperties": false,
			},
		},
		map[string]any{
			"name":        UserMemoryToolList,
			"description": listDesc,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"scope": listScopeProp,
				},
				"required":             []string{},
				"additionalProperties": false,
			},
		},
		map[string]any{
			"name":        UserMemoryToolForget,
			"description": forgetDesc,
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"id": map[string]any{"type": "string", "description": userMemoryParamIDDesc},
				},
				"required":             []string{"id"},
				"additionalProperties": false,
			},
		},
		map[string]any{
			"name":        UserMemoryToolForgetAll,
			"description": forgetAllDesc,
			"inputSchema": map[string]any{
				"type":                 "object",
				"properties":           map[string]any{},
				"required":             []string{},
				"additionalProperties": false,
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
			log.Warn("memory-mcp: unreadable line", userMemoryLogErr, err)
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

func validateUserMemoryListScopeArg(scope string) (string, string) {
	scope = strings.TrimSpace(scope)
	if scope == "" {
		return "", ""
	}
	if scope != lib.UserMemoryScopePersonal && scope != lib.UserMemoryScopeShared {
		return "", userMemoryErrInvalidScope
	}
	return scope, ""
}

func validateUserMemoryPersonalScopeArg(scope string) (string, string) {
	scope = strings.TrimSpace(scope)
	switch scope {
	case "", lib.UserMemoryScopePersonal:
		return scope, ""
	case lib.UserMemoryScopeShared:
		return "", userMemoryErrSharedReadOnly
	default:
		return "", userMemoryErrPersonalScope
	}
}

func decodeStrictUserMemoryArgs(raw json.RawMessage, dst any) error {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == userMemoryJSONNull {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New(userMemoryErrTrailingData)
	}
	return nil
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
		// Scope is omitted from the tool schema; if a caller still supplies it,
		// allow only personal and refuse shared locally before dialing the gateway.
		var args struct {
			Text  string `json:"text"`
			Scope string `json:"scope"`
		}
		if err := decodeStrictUserMemoryArgs(p.Arguments, &args); err != nil {
			return toolText(userMemoryErrBadArgs, true)
		}
		text := strings.TrimSpace(args.Text)
		if text == "" {
			return toolText(userMemoryErrTextRequired, true)
		}
		if len(text) > lib.UserMemoryMaxEntryBytes {
			return toolText(userMemoryErrTextTooLong, true)
		}
		scope, why := validateUserMemoryPersonalScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpRemember, Text: text, Scope: scope}

	case UserMemoryToolList:
		var args struct {
			Scope string `json:"scope"`
		}
		if err := decodeStrictUserMemoryArgs(p.Arguments, &args); err != nil {
			return toolText(userMemoryErrBadArgs, true)
		}
		scope, why := validateUserMemoryListScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpList, Scope: scope}

	case UserMemoryToolForget:
		// Scope is omitted from the tool schema; if a caller still supplies it,
		// allow only personal and refuse shared locally before dialing the gateway.
		var args struct {
			ID    string `json:"id"`
			Scope string `json:"scope"`
		}
		if err := decodeStrictUserMemoryArgs(p.Arguments, &args); err != nil {
			return toolText(userMemoryErrBadArgs, true)
		}
		id := strings.TrimSpace(args.ID)
		if id == "" {
			return toolText(userMemoryErrIDRequired, true)
		}
		if len(id) > lib.UserMemoryForgetQueryMaxBytes {
			return toolText(userMemoryErrIDTooLong, true)
		}
		scope, why := validateUserMemoryPersonalScopeArg(args.Scope)
		if why != "" {
			return toolText(why, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpForget, ID: id, Scope: scope}

	case UserMemoryToolForgetAll:
		var empty struct{}
		if err := decodeStrictUserMemoryArgs(p.Arguments, &empty); err != nil {
			var probe struct {
				Scope string `json:"scope"`
			}
			if json.Unmarshal(p.Arguments, &probe) == nil && strings.TrimSpace(probe.Scope) == lib.UserMemoryScopeShared {
				return toolText(userMemoryErrForgetAllScope, true)
			}
			return toolText(userMemoryErrForgetAllArgs, true)
		}
		req = userMemoryLocalRequest{Op: lib.UserMemoryOpForgetAll}

	default:
		return toolText(userMemoryErrUnknownTool, true)
	}

	reply, err := forwardUserMemory(socketPath, req)
	if err != nil {
		log.Warn("memory-mcp: forward failed", userMemoryRPCLogOp, req.Op, userMemoryLogErr, err)
		return toolText(userMemoryMsgUnavailable, true)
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
