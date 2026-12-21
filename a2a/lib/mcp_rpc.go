package lib

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
)

const (
	// SessionMCPPartKind is the wrapper key of the sessionMCP data part.
	SessionMCPPartKind          = "sessionMCP"
	SessionMCPMaxServers        = 16
	SessionMCPMaxToolsPerServer = 64
	SessionMCPPartMaxBytes      = 16 * 1024

	// Core-NATS RPC subjects for session pod <-> gateway MCP calls, outside a2a.* and _INBOX.
	SessionMCPAskPrefix     = "mcp.session.ask."
	SessionMCPReplyPrefix   = "mcp.session.reply."
	SessionMCPAskWildcard   = SessionMCPAskPrefix + "*"
	SessionMCPReplyWildcard = SessionMCPReplyPrefix + ">"

	SessionMCPRequestMaxBytes  = 32 * 1024
	SessionMCPResponseMaxBytes = 96 * 1024
	SessionMCPErrorMaxBytes    = 512

	sessionMCPDataKind   = "data"
	sessionMCPSubjectSep = "."
	sessionMCPObjectOpen = '{'
)

// SessionMCPServer describes one authorized gateway MCP server for a turn.
type SessionMCPServer struct {
	Name  string   `json:"name"`
	Tools []string `json:"tools"`
}

// SessionMCPPayload is the sessionMCP data part payload.
type SessionMCPPayload struct {
	Servers []SessionMCPServer `json:"servers"`
}

// SessionMCPRequest is a session pod's MCP JSON-RPC ask to the gateway.
type SessionMCPRequest struct {
	TaskID  string          `json:"taskId"`
	Server  string          `json:"server"`
	Payload json.RawMessage `json:"payload"`
}

// SessionMCPResponse is the gateway's answer to a SessionMCPRequest.
type SessionMCPResponse struct {
	Payload json.RawMessage `json:"payload,omitempty"`
	Error   string          `json:"error,omitempty"`
}

// SessionMCPAskSubject returns mcp.session.ask.<pod>.
func SessionMCPAskSubject(pod string) string { return SessionMCPAskPrefix + pod }

// SessionMCPReplySubject returns mcp.session.reply.<pod>.<id>.
func SessionMCPReplySubject(pod, id string) string {
	return SessionMCPReplyPrefix + pod + sessionMCPSubjectSep + id
}

// ParseSessionMCPAskSubject extracts the single-token pod from mcp.session.ask.<pod>.
func ParseSessionMCPAskSubject(subject string) (string, bool) {
	pod, ok := strings.CutPrefix(subject, SessionMCPAskPrefix)
	if !ok || !oneToken(pod) {
		return "", false
	}
	return pod, true
}

// ValidSessionMCPReplySubject reports whether reply is mcp.session.reply.<pod>.<id>.
func ValidSessionMCPReplySubject(pod, reply string) bool {
	id, ok := strings.CutPrefix(reply, SessionMCPReplyPrefix+pod+sessionMCPSubjectSep)
	return ok && oneToken(pod) && oneToken(id)
}

// SessionMCPPart encodes p as a validated sessionMCP data part.
func SessionMCPPart(p SessionMCPPayload) (Part, error) {
	if p.Servers == nil {
		p.Servers = []SessionMCPServer{}
	}
	if err := validateSessionMCPPayload(p); err != nil {
		return Part{}, err
	}
	data, err := marshalBounded(map[string]SessionMCPPayload{SessionMCPPartKind: p}, SessionMCPPartMaxBytes, "session MCP")
	if err != nil {
		return Part{}, err
	}
	return Part{Kind: sessionMCPDataKind, Data: data}, nil
}

// SessionMCPOf extracts and strictly validates the sessionMCP part among parts.
func SessionMCPOf(parts []Part) (SessionMCPPayload, bool, error) {
	var found *SessionMCPPayload
	for _, p := range parts {
		if p.Kind != sessionMCPDataKind || len(p.Data) == 0 {
			continue
		}
		var wrap map[string]json.RawMessage
		if json.Unmarshal(p.Data, &wrap) != nil {
			continue
		}
		raw, ok := wrap[SessionMCPPartKind]
		if !ok {
			continue
		}
		if found != nil {
			return SessionMCPPayload{}, true, errors.New("session MCP: more than one sessionMCP part")
		}
		if len(wrap) != 1 || len(p.Data) > SessionMCPPartMaxBytes {
			return SessionMCPPayload{}, true, errors.New("session MCP: invalid wrapper or size")
		}
		var payload SessionMCPPayload
		if err := decodeStrictJSON(raw, SessionMCPPartMaxBytes, &payload); err != nil {
			return SessionMCPPayload{}, true, fmt.Errorf("session MCP: %w", err)
		}
		if payload.Servers == nil {
			return SessionMCPPayload{}, true, errors.New("session MCP: missing servers list")
		}
		if err := validateSessionMCPPayload(payload); err != nil {
			return SessionMCPPayload{}, true, err
		}
		found = &payload
	}
	if found == nil {
		return SessionMCPPayload{}, false, nil
	}
	return *found, true, nil
}

func validateSessionMCPPayload(p SessionMCPPayload) error {
	if len(p.Servers) > SessionMCPMaxServers {
		return fmt.Errorf("session MCP: %d servers, at most %d", len(p.Servers), SessionMCPMaxServers)
	}
	byServer := make(map[string][]string, len(p.Servers))
	for _, s := range p.Servers {
		if !toolgrant.ValidMCPName(s.Name) {
			return fmt.Errorf("session MCP: invalid server name %q", s.Name)
		}
		if _, dup := byServer[s.Name]; dup {
			return fmt.Errorf("session MCP: duplicate server %q", s.Name)
		}
		if len(s.Tools) == 0 || len(s.Tools) > SessionMCPMaxToolsPerServer {
			return fmt.Errorf("session MCP: server %q has %d tools, want 1..%d", s.Name, len(s.Tools), SessionMCPMaxToolsPerServer)
		}
		byServer[s.Name] = s.Tools
	}
	if err := toolgrant.CheckMCPNames(byServer); err != nil {
		return fmt.Errorf("session MCP: %w", err)
	}
	return nil
}

// MarshalSessionMCPRequest validates and encodes r under SessionMCPRequestMaxBytes.
func MarshalSessionMCPRequest(r SessionMCPRequest) ([]byte, error) {
	if err := validateSessionMCPRequest(r); err != nil {
		return nil, err
	}
	return marshalBounded(r, SessionMCPRequestMaxBytes, "session MCP request")
}

// ParseSessionMCPRequest strictly decodes and validates a SessionMCPRequest.
func ParseSessionMCPRequest(data []byte) (SessionMCPRequest, error) {
	var r SessionMCPRequest
	if err := decodeStrictJSON(data, SessionMCPRequestMaxBytes, &r); err != nil {
		return SessionMCPRequest{}, fmt.Errorf("session MCP request: %w", err)
	}
	if err := validateSessionMCPRequest(r); err != nil {
		return SessionMCPRequest{}, err
	}
	return r, nil
}

func validateSessionMCPRequest(r SessionMCPRequest) error {
	if !oneToken(r.TaskID) || !toolgrant.ValidMCPName(r.Server) {
		return errors.New("session MCP request: invalid taskId or server")
	}
	if !isJSONObject(bytes.TrimSpace(r.Payload)) {
		return errors.New("session MCP request: payload must be a JSON object")
	}
	return nil
}

// MarshalSessionMCPResponse validates and encodes r under SessionMCPResponseMaxBytes.
func MarshalSessionMCPResponse(r SessionMCPResponse) ([]byte, error) {
	if err := validateSessionMCPResponse(r); err != nil {
		return nil, err
	}
	return marshalBounded(r, SessionMCPResponseMaxBytes, "session MCP response")
}

// ParseSessionMCPResponse strictly decodes and validates a SessionMCPResponse.
func ParseSessionMCPResponse(data []byte) (SessionMCPResponse, error) {
	var r SessionMCPResponse
	if err := decodeStrictJSON(data, SessionMCPResponseMaxBytes, &r); err != nil {
		return SessionMCPResponse{}, fmt.Errorf("session MCP response: %w", err)
	}
	if err := validateSessionMCPResponse(r); err != nil {
		return SessionMCPResponse{}, err
	}
	return r, nil
}

func validateSessionMCPResponse(r SessionMCPResponse) error {
	trimmed := bytes.TrimSpace(r.Payload)
	if len(r.Payload) > 0 && len(trimmed) == 0 {
		return errors.New("session MCP response: payload is blank")
	}
	hasPayload, hasError := len(trimmed) > 0, r.Error != ""
	switch {
	case hasPayload == hasError:
		return errors.New("session MCP response: exactly one of payload or error must be set")
	case hasPayload && !isJSONObject(trimmed):
		return errors.New("session MCP response: payload must be a JSON object")
	case hasError && (strings.TrimSpace(r.Error) == "" || len(r.Error) > SessionMCPErrorMaxBytes):
		return fmt.Errorf("session MCP response: error must be 1..%d non-blank bytes", SessionMCPErrorMaxBytes)
	}
	return nil
}

func isJSONObject(b []byte) bool {
	return len(b) > 0 && b[0] == sessionMCPObjectOpen && json.Valid(b)
}

func marshalBounded(v any, maxBytes int, label string) ([]byte, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	if len(data) > maxBytes {
		return nil, fmt.Errorf("%s: %d bytes, at most %d", label, len(data), maxBytes)
	}
	return data, nil
}

func decodeStrictJSON(data []byte, maxBytes int, dst any) error {
	if len(data) > maxBytes {
		return fmt.Errorf("%d bytes, at most %d", len(data), maxBytes)
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New("trailing data")
	}
	return nil
}
