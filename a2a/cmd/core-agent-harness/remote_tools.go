package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"time"

	"google.golang.org/adk/v2/agent"
	"google.golang.org/adk/v2/model"
	adktool "google.golang.org/adk/v2/tool"
	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/tools"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	remoteToolsetName = "session_remote_tools"

	// remoteToolExchangeTimeout bounds one Unix-socket round-trip to
	// worker-adapter. Strictly wider than the adapter's connection deadline
	// (14s) and NATS RPC timeout (12s) so the adapter's own timeout reply wins.
	remoteToolExchangeTimeout = 15 * time.Second

	remoteToolUnixNetwork      = "unix"
	remoteToolJSONOpen         = '{'
	remoteToolJSONNull         = "null"
	remoteToolEmptyArgs        = "{}"
	remoteToolNewline          = '\n'
	remoteToolReadMargin       = 2
	remoteToolSchemaTypeKey    = "type"
	remoteToolSchemaObjectType = "object"
	remoteToolOutputKey        = "output"

	remoteToolErrUnavailable = "the remote tool service is temporarily unavailable"
	remoteToolErrArgsTooBig  = "tool arguments exceed the maximum allowed size"
	remoteToolErrArgsInvalid = "tool arguments must be a JSON object"
)

func validateRemoteTools(decls []lib.SessionToolDecl, reserved map[string]bool) error {
	if err := lib.ValidateSessionTools(decls); err != nil {
		return err
	}
	for _, d := range decls {
		if reserved[d.Name] {
			return fmt.Errorf("remote tool %q collides with an existing tool", d.Name)
		}
	}
	return nil
}

func buildRemoteTools(decls []lib.SessionToolDecl, socketPath string) ([]adktool.Toolset, error) {
	if len(decls) == 0 {
		return nil, nil
	}
	if socketPath == "" {
		return nil, errors.New("remote tools declared without a socket path")
	}
	if err := lib.ValidateSessionTools(decls); err != nil {
		return nil, err
	}
	list := make([]adktool.Tool, 0, len(decls))
	for _, d := range decls {
		params, err := parseRemoteToolParams(d.Parameters)
		if err != nil {
			return nil, fmt.Errorf("remote tool %q: %w", d.Name, err)
		}
		list = append(list, remoteTool{name: d.Name, description: d.Description, params: params, readOnly: d.ReadOnly, socketPath: socketPath})
	}
	return []adktool.Toolset{&remoteToolset{tools: list}}, nil
}

type remoteToolset struct{ tools []adktool.Tool }

func (s *remoteToolset) Name() string                                          { return remoteToolsetName }
func (s *remoteToolset) Tools(_ agent.ReadonlyContext) ([]adktool.Tool, error) { return s.tools, nil }

type remoteTool struct {
	name, description, socketPath string
	params                        map[string]any
	readOnly                      bool
}

func (t remoteTool) Name() string        { return t.name }
func (t remoteTool) Description() string { return t.description }
func (t remoteTool) IsLongRunning() bool { return false }

// ReadOnlyHint uses a value receiver so remoteTool values returned by Tools()
// satisfy core-agent's tools.ReadOnlyHinter.
func (t remoteTool) ReadOnlyHint() bool { return t.readOnly }

func (t remoteTool) Declaration() *genai.FunctionDeclaration {
	return &genai.FunctionDeclaration{Name: t.name, Description: t.description, ParametersJsonSchema: t.params}
}

func (t remoteTool) ProcessRequest(_ agent.Context, req *model.LLMRequest) error {
	return tools.PackTool(req, t)
}

func (t remoteTool) Run(ctx agent.Context, args any) (map[string]any, error) {
	rawArgs, err := normalizeRemoteToolArgs(args)
	if err != nil {
		return nil, err
	}
	payload, err := json.Marshal(lib.SessionToolCall{Tool: t.name, Args: rawArgs})
	if err != nil {
		return nil, errors.New(remoteToolErrArgsInvalid)
	}
	if len(payload) > lib.SessionToolRequestMaxBytes {
		return nil, errors.New(remoteToolErrArgsTooBig)
	}
	var runCtx context.Context = ctx
	if runCtx == nil {
		runCtx = context.Background()
	}
	callCtx, cancel := context.WithTimeout(runCtx, remoteToolExchangeTimeout)
	defer cancel()
	var dialer net.Dialer
	conn, err := dialer.DialContext(callCtx, remoteToolUnixNetwork, t.socketPath)
	if err != nil {
		return nil, errors.New(remoteToolErrUnavailable)
	}
	defer conn.Close()
	if dl, ok := callCtx.Deadline(); ok {
		_ = conn.SetDeadline(dl)
	}
	stopCancel := context.AfterFunc(callCtx, func() { _ = conn.SetDeadline(time.Now()) })
	defer stopCancel()
	if _, err := conn.Write(append(payload, remoteToolNewline)); err != nil {
		return nil, errors.New(remoteToolErrUnavailable)
	}
	rawResp, err := bufio.NewReader(io.LimitReader(conn, lib.SessionToolResponseMaxBytes+remoteToolReadMargin)).ReadBytes(remoteToolNewline)
	if err != nil && (!errors.Is(err, io.EOF) || len(bytes.TrimSpace(rawResp)) == 0) {
		return nil, errors.New(remoteToolErrUnavailable)
	}
	resp, err := lib.ParseSessionToolResponse(bytes.TrimSpace(rawResp))
	if err != nil {
		return nil, errors.New(remoteToolErrUnavailable)
	}
	if resp.Error != "" {
		return nil, errors.New(resp.Error)
	}
	return map[string]any{remoteToolOutputKey: resp.Result}, nil
}

func parseRemoteToolParams(raw json.RawMessage) (map[string]any, error) {
	var obj map[string]any
	if len(raw) > 0 {
		if err := json.Unmarshal(raw, &obj); err != nil || obj == nil {
			return nil, errors.New("parameters must be a JSON object")
		}
	}
	if len(obj) == 0 {
		return map[string]any{remoteToolSchemaTypeKey: remoteToolSchemaObjectType}, nil
	}
	return obj, nil
}

func normalizeRemoteToolArgs(args any) (json.RawMessage, error) {
	if args == nil {
		return json.RawMessage(remoteToolEmptyArgs), nil
	}
	raw, err := json.Marshal(args)
	if err != nil {
		return nil, errors.New(remoteToolErrArgsInvalid)
	}
	trimmed := bytes.TrimSpace(raw)
	if bytes.Equal(trimmed, []byte(remoteToolJSONNull)) {
		return json.RawMessage(remoteToolEmptyArgs), nil
	}
	if len(trimmed) == 0 || trimmed[0] != remoteToolJSONOpen {
		return nil, errors.New(remoteToolErrArgsInvalid)
	}
	return json.RawMessage(trimmed), nil
}
