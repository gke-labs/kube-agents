package lib

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
)

// Core-NATS subjects, turn data part, and RPC envelopes for gateway-served
// session tools. Both subjects sit outside a2a.* and _INBOX so no a2a.> grant
// reaches them and the gateway's reply grant never touches a pod's JetStream
// inbox.
const (
	SessionToolAskPrefix     = "tools.session.ask."
	SessionToolReplyPrefix   = "tools.session.reply."
	SessionToolAskWildcard   = SessionToolAskPrefix + "*"
	SessionToolReplyWildcard = SessionToolReplyPrefix + ">"

	SessionToolsPartKind      = "sessionTools"
	SessionToolsMaxTools      = 32
	SessionToolsPartMaxBytes  = 32 * 1024
	SessionToolDescMaxBytes   = 2048
	SessionToolParamsMaxBytes = 8 * 1024

	SessionToolRequestMaxBytes  = 32 * 1024
	SessionToolResponseMaxBytes = 96 * 1024
	SessionToolErrorMaxBytes    = 512

	sessionToolSubjectSep     = "."
	sessionToolPartDataKind   = "data"
	sessionToolJSONObjectOpen = '{'
	sessionToolNamePattern    = `^[a-z][a-z0-9_]{0,63}$`
)

var (
	sessionToolNameRE = regexp.MustCompile(sessionToolNamePattern)

	// ErrSessionToolTooLarge marks a session tool call, request, or response
	// that exceeds its wire byte bound.
	ErrSessionToolTooLarge = errors.New("session tool payload exceeds maximum size")
)

// SessionToolAskSubject is where pod sends tool invocation asks to the gateway.
func SessionToolAskSubject(pod string) string {
	return SessionToolAskPrefix + pod
}

// SessionToolReplySubject is where the gateway answers pod's ask id.
func SessionToolReplySubject(pod, id string) string {
	return SessionToolReplyPrefix + pod + sessionToolSubjectSep + id
}

// ParseSessionToolAskSubject returns the single-token pod from
// tools.session.ask.<pod>.
func ParseSessionToolAskSubject(subject string) (string, bool) {
	pod, ok := strings.CutPrefix(subject, SessionToolAskPrefix)
	if !ok || !oneToken(pod) {
		return "", false
	}
	return pod, true
}

// ValidSessionToolReplySubject reports whether reply is
// tools.session.reply.<pod>.<id> with both pod and id single subject tokens.
func ValidSessionToolReplySubject(pod, reply string) bool {
	if !oneToken(pod) {
		return false
	}
	id, ok := strings.CutPrefix(reply, SessionToolReplyPrefix+pod+sessionToolSubjectSep)
	return ok && oneToken(id)
}

// ValidSessionToolName reports whether name matches ^[a-z][a-z0-9_]{0,63}$.
func ValidSessionToolName(name string) bool {
	return sessionToolNameRE.MatchString(name)
}

// SessionToolDecl describes one authorized gateway tool for a turn.
type SessionToolDecl struct {
	Name        string          `json:"name"`
	Description string          `json:"description"`
	Parameters  json.RawMessage `json:"parameters,omitempty"`
	ReadOnly    bool            `json:"readOnly,omitempty"`
}

// SessionToolsPayload is the sessionTools data part payload.
type SessionToolsPayload struct {
	Tools []SessionToolDecl `json:"tools"`
}

// SessionToolsPart encodes p as the sessionTools data part.
func SessionToolsPart(p SessionToolsPayload) (Part, error) {
	if err := validateSessionTools(p); err != nil {
		return Part{}, err
	}
	data, err := marshalBounded(map[string]SessionToolsPayload{SessionToolsPartKind: p}, SessionToolsPartMaxBytes)
	if err != nil {
		return Part{}, fmt.Errorf("session tools: %w", err)
	}
	return Part{Kind: sessionToolPartDataKind, Data: data}, nil
}

// SessionToolsOf extracts and strictly validates the sessionTools data part
// among parts.
func SessionToolsOf(parts []Part) (SessionToolsPayload, bool, error) {
	var found *SessionToolsPayload
	for _, p := range parts {
		if p.Kind != sessionToolPartDataKind || len(p.Data) == 0 {
			continue
		}
		var wrap map[string]json.RawMessage
		if err := json.Unmarshal(p.Data, &wrap); err != nil {
			continue
		}
		raw, ok := wrap[SessionToolsPartKind]
		if !ok {
			continue
		}
		if found != nil {
			return SessionToolsPayload{}, true, errors.New("session tools: more than one sessionTools part")
		}
		if len(p.Data) > SessionToolsPartMaxBytes {
			return SessionToolsPayload{}, true, fmt.Errorf("session tools: %d bytes, at most %d", len(p.Data), SessionToolsPartMaxBytes)
		}
		if len(wrap) != 1 {
			return SessionToolsPayload{}, true, errors.New("session tools: part must carry sessionTools alone")
		}
		var payload SessionToolsPayload
		if err := decodeStrictJSONObject(raw, &payload); err != nil {
			return SessionToolsPayload{}, true, fmt.Errorf("session tools: %w", err)
		}
		if err := validateSessionTools(payload); err != nil {
			return SessionToolsPayload{}, true, err
		}
		found = &payload
	}
	if found == nil {
		return SessionToolsPayload{}, false, nil
	}
	return *found, true, nil
}

// SessionToolCall is one local Unix-socket call from core-agent-harness to
// worker-adapter. The adapter stamps its authoritative TaskID to build a
// SessionToolRequest before forwarding over NATS.
type SessionToolCall struct {
	Tool string          `json:"tool"`
	Args json.RawMessage `json:"args,omitempty"`
}

// ParseSessionToolCall strictly decodes and validates a SessionToolCall.
func ParseSessionToolCall(data []byte) (SessionToolCall, error) {
	if len(data) > SessionToolRequestMaxBytes {
		return SessionToolCall{}, fmt.Errorf("session tool call: %w: %d bytes, at most %d", ErrSessionToolTooLarge, len(data), SessionToolRequestMaxBytes)
	}
	var c SessionToolCall
	if err := decodeStrictJSONObject(data, &c); err != nil {
		return SessionToolCall{}, fmt.Errorf("session tool call: %w", err)
	}
	if !ValidSessionToolName(c.Tool) {
		return SessionToolCall{}, fmt.Errorf("session tool call: invalid tool name %q", c.Tool)
	}
	if len(c.Args) > 0 && !isJSONObject(c.Args) {
		return SessionToolCall{}, errors.New("session tool call: args must be a JSON object")
	}
	return c, nil
}

// ValidateSessionTools checks every declaration in decls against the wire name,
// duplicate, description, and JSON-object parameter bounds.
func ValidateSessionTools(decls []SessionToolDecl) error {
	if len(decls) == 0 {
		return nil
	}
	return validateSessionTools(SessionToolsPayload{Tools: decls})
}

// SessionToolRequest is a session pod's tool invocation ask to the gateway.
type SessionToolRequest struct {
	TaskID string          `json:"taskId"`
	Tool   string          `json:"tool"`
	Args   json.RawMessage `json:"args,omitempty"`
}

// SessionToolResponse is the gateway's answer to a SessionToolRequest.
type SessionToolResponse struct {
	Result string `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

// MarshalSessionToolRequest validates and encodes r within
// SessionToolRequestMaxBytes.
func MarshalSessionToolRequest(r SessionToolRequest) ([]byte, error) {
	if err := validateSessionToolRequest(r); err != nil {
		return nil, err
	}
	data, err := marshalBounded(r, SessionToolRequestMaxBytes)
	if err != nil {
		return nil, fmt.Errorf("session tool request: %w", err)
	}
	return data, nil
}

// ParseSessionToolRequest strictly decodes and validates a SessionToolRequest.
func ParseSessionToolRequest(data []byte) (SessionToolRequest, error) {
	if len(data) > SessionToolRequestMaxBytes {
		return SessionToolRequest{}, fmt.Errorf("session tool request: %d bytes, at most %d", len(data), SessionToolRequestMaxBytes)
	}
	var r SessionToolRequest
	if err := decodeStrictJSONObject(data, &r); err != nil {
		return SessionToolRequest{}, fmt.Errorf("session tool request: %w", err)
	}
	if err := validateSessionToolRequest(r); err != nil {
		return SessionToolRequest{}, err
	}
	return r, nil
}

// MarshalSessionToolResponse validates and encodes r within
// SessionToolResponseMaxBytes.
func MarshalSessionToolResponse(r SessionToolResponse) ([]byte, error) {
	if err := validateSessionToolResponse(r); err != nil {
		return nil, err
	}
	data, err := marshalBounded(r, SessionToolResponseMaxBytes)
	if err != nil {
		return nil, fmt.Errorf("session tool response: %w", err)
	}
	return data, nil
}

// ParseSessionToolResponse strictly decodes and validates a
// SessionToolResponse.
func ParseSessionToolResponse(data []byte) (SessionToolResponse, error) {
	if len(data) > SessionToolResponseMaxBytes {
		return SessionToolResponse{}, fmt.Errorf("session tool response: %d bytes, at most %d", len(data), SessionToolResponseMaxBytes)
	}
	var r SessionToolResponse
	if err := decodeStrictJSONObject(data, &r); err != nil {
		return SessionToolResponse{}, fmt.Errorf("session tool response: %w", err)
	}
	if err := validateSessionToolResponse(r); err != nil {
		return SessionToolResponse{}, err
	}
	return r, nil
}

func validateSessionTools(p SessionToolsPayload) error {
	if p.Tools == nil {
		return errors.New("session tools: tools list is required")
	}
	if len(p.Tools) > SessionToolsMaxTools {
		return fmt.Errorf("session tools: %d tools, at most %d", len(p.Tools), SessionToolsMaxTools)
	}
	seen := make(map[string]struct{}, len(p.Tools))
	for _, d := range p.Tools {
		if !ValidSessionToolName(d.Name) {
			return fmt.Errorf("session tools: invalid tool name %q", d.Name)
		}
		if _, dup := seen[d.Name]; dup {
			return fmt.Errorf("session tools: duplicate tool name %q", d.Name)
		}
		seen[d.Name] = struct{}{}
		if len(d.Description) == 0 || len(d.Description) > SessionToolDescMaxBytes {
			return fmt.Errorf("session tools: tool %q description is %d bytes, want 1..%d", d.Name, len(d.Description), SessionToolDescMaxBytes)
		}
		if len(d.Parameters) > 0 {
			if len(d.Parameters) > SessionToolParamsMaxBytes {
				return fmt.Errorf("session tools: tool %q parameters are %d bytes, at most %d", d.Name, len(d.Parameters), SessionToolParamsMaxBytes)
			}
			if !isJSONObject(d.Parameters) {
				return fmt.Errorf("session tools: tool %q parameters must be a JSON object", d.Name)
			}
			encoded, err := json.Marshal(d.Parameters)
			if err != nil {
				return fmt.Errorf("session tools: tool %q parameters: %w", d.Name, err)
			}
			if len(encoded) > SessionToolParamsMaxBytes {
				return fmt.Errorf("session tools: tool %q encoded parameters are %d bytes, at most %d", d.Name, len(encoded), SessionToolParamsMaxBytes)
			}
		}
	}
	return nil
}

func validateSessionToolRequest(r SessionToolRequest) error {
	if !oneToken(r.TaskID) {
		return fmt.Errorf("session tool request: taskId %q is not one subject token", r.TaskID)
	}
	if !ValidSessionToolName(r.Tool) {
		return fmt.Errorf("session tool request: invalid tool name %q", r.Tool)
	}
	if len(r.Args) > 0 && !isJSONObject(r.Args) {
		return errors.New("session tool request: args must be a JSON object")
	}
	return nil
}

func validateSessionToolResponse(r SessionToolResponse) error {
	if r.Result != "" && r.Error != "" {
		return errors.New("session tool response: cannot set both result and error")
	}
	if len(r.Error) > SessionToolErrorMaxBytes {
		return fmt.Errorf("session tool response: error is %d bytes, at most %d", len(r.Error), SessionToolErrorMaxBytes)
	}
	return nil
}

func marshalBounded(v any, maxBytes int) ([]byte, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	if len(data) > maxBytes {
		return nil, fmt.Errorf("%w: %d bytes, at most %d", ErrSessionToolTooLarge, len(data), maxBytes)
	}
	return data, nil
}

func decodeStrictJSONObject(data []byte, dst any) error {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 || trimmed[0] != sessionToolJSONObjectOpen {
		return errors.New("expected JSON object")
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New("trailing data")
	}
	return nil
}

func isJSONObject(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != sessionToolJSONObjectOpen {
		return false
	}
	var obj map[string]json.RawMessage
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	if err := dec.Decode(&obj); err != nil {
		return false
	}
	_, err := dec.Token()
	return errors.Is(err, io.EOF)
}
