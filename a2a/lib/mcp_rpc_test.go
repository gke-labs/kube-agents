package lib

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

func TestSessionMCPSubjects(t *testing.T) {
	t.Parallel()
	if got := SessionMCPAskSubject("pod-1"); got != "mcp.session.ask.pod-1" {
		t.Fatalf("ask = %q", got)
	}
	if got := SessionMCPReplySubject("pod-1", "r1"); got != "mcp.session.reply.pod-1.r1" {
		t.Fatalf("reply = %q", got)
	}
	for _, s := range []string{SessionMCPAskWildcard, SessionMCPReplyWildcard, SessionMCPAskSubject("p"), SessionMCPReplySubject("p", "1")} {
		if strings.HasPrefix(s, "a2a.") || strings.HasPrefix(s, "_INBOX.") {
			t.Errorf("%q must stay outside a2a.* and _INBOX.*", s)
		}
	}
	if pod, ok := ParseSessionMCPAskSubject("mcp.session.ask.pod-1"); !ok || pod != "pod-1" {
		t.Fatalf("ParseSessionMCPAskSubject = %q, %v", pod, ok)
	}
	for _, bad := range []string{"mcp.session.ask.", "mcp.session.ask.a.b", "mcp.session.ask.*", "mcp.session.ask.>", "mcp.session.ask.a b", "a2a.session.ask.p"} {
		if _, ok := ParseSessionMCPAskSubject(bad); ok {
			t.Errorf("ParseSessionMCPAskSubject(%q) accepted", bad)
		}
	}
	if !ValidSessionMCPReplySubject("pod-a", "mcp.session.reply.pod-a.r1") {
		t.Fatal("valid reply rejected")
	}
	for _, bad := range []string{"mcp.session.reply.pod-b.r1", "mcp.session.reply.pod-a.", "mcp.session.reply.pod-a.r1.r2", "mcp.session.reply.pod-a.*", "_INBOX.pod-a.r1"} {
		if ValidSessionMCPReplySubject("pod-a", bad) {
			t.Errorf("ValidSessionMCPReplySubject(%q) accepted", bad)
		}
	}
}

func TestSessionMCPPartRoundTripAndValidation(t *testing.T) {
	t.Parallel()
	want := SessionMCPPayload{Servers: []SessionMCPServer{{Name: "notes", Tools: []string{"list", "get"}}, {Name: "metrics", Tools: []string{"query"}}}}
	part, err := SessionMCPPart(want)
	if err != nil {
		t.Fatalf("SessionMCPPart: %v", err)
	}
	if got, ok, err := SessionMCPOf([]Part{{Kind: "text", Text: "hi"}, part}); err != nil || !ok || !reflect.DeepEqual(got, want) {
		t.Fatalf("SessionMCPOf = %+v, %v, %v", got, ok, err)
	}
	if _, ok, err := SessionMCPOf([]Part{{Kind: "text", Text: "hi"}}); ok || err != nil {
		t.Fatalf("absent part: ok=%v err=%v", ok, err)
	}
	if empty, err := SessionMCPPart(SessionMCPPayload{}); err != nil {
		t.Fatalf("empty SessionMCPPart: %v", err)
	} else if got, ok, err := SessionMCPOf([]Part{empty}); err != nil || !ok || len(got.Servers) != 0 {
		t.Fatalf("empty SessionMCPOf = %+v, %v, %v", got, ok, err)
	}

	tooManyServers := make([]SessionMCPServer, SessionMCPMaxServers+1)
	for i := range tooManyServers {
		tooManyServers[i] = SessionMCPServer{Name: fmt.Sprintf("s%d", i), Tools: []string{"t"}}
	}
	tooManyTools := make([]string, SessionMCPMaxToolsPerServer+1)
	for i := range tooManyTools {
		tooManyTools[i] = fmt.Sprintf("t%d", i)
	}
	bigServers := make([]SessionMCPServer, SessionMCPMaxServers)
	for i := range bigServers {
		tools := make([]string, SessionMCPMaxToolsPerServer)
		for j := range tools {
			tools[j] = fmt.Sprintf("tool_%02d_%02d_%s", i, j, strings.Repeat("a", 20))
		}
		bigServers[i] = SessionMCPServer{Name: fmt.Sprintf("srv_%02d", i), Tools: tools}
	}
	for name, bad := range map[string]SessionMCPPayload{
		"too many servers": {Servers: tooManyServers},
		"too many tools":   {Servers: []SessionMCPServer{{Name: "srv", Tools: tooManyTools}}},
		"oversized part":   {Servers: bigServers},
		"bad server name":  {Servers: []SessionMCPServer{{Name: "bad-name", Tools: []string{"t"}}}},
		"empty tools":      {Servers: []SessionMCPServer{{Name: "srv"}}},
		"dup server":       {Servers: []SessionMCPServer{{Name: "srv", Tools: []string{"a"}}, {Name: "srv", Tools: []string{"b"}}}},
		"dup tool":         {Servers: []SessionMCPServer{{Name: "srv", Tools: []string{"a", "a"}}}},
		"builtin collide":  {Servers: []SessionMCPServer{{Name: "read", Tools: []string{"file"}}}},
	} {
		if _, err := SessionMCPPart(bad); err == nil {
			t.Errorf("%s: SessionMCPPart accepted", name)
		}
	}

	if _, ok, err := SessionMCPOf([]Part{part, part}); !ok || err == nil {
		t.Errorf("duplicate parts: ok=%v err=%v", ok, err)
	}
	for name, raw := range map[string]string{
		"extra wrap key": `{"sessionMCP":{"servers":[]},"x":1}`,
		"unknown field":  `{"sessionMCP":{"servers":[],"extra":true}}`,
		"missing list":   `{"sessionMCP":{}}`,
		"null payload":   `{"sessionMCP":null}`,
		"oversized raw":  `{"sessionMCP":{"servers":[{"name":"s","tools":["` + strings.Repeat("a", SessionMCPPartMaxBytes) + `"]}]}}`,
	} {
		if _, ok, err := SessionMCPOf([]Part{{Kind: "data", Data: json.RawMessage(raw)}}); !ok || err == nil {
			t.Errorf("%s: ok=%v err=%v", name, ok, err)
		}
	}
}

func TestSessionMCPRequestAndResponse(t *testing.T) {
	t.Parallel()
	req := SessionMCPRequest{TaskID: "task-1", Server: "notes", Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`)}
	rawReq, err := MarshalSessionMCPRequest(req)
	if err != nil {
		t.Fatalf("MarshalSessionMCPRequest: %v", err)
	}
	if got, err := ParseSessionMCPRequest(rawReq); err != nil || got.TaskID != req.TaskID || got.Server != req.Server || string(got.Payload) != string(req.Payload) {
		t.Fatalf("ParseSessionMCPRequest = %+v, %v", got, err)
	}
	for name, bad := range map[string]string{
		"empty":         ``,
		"missing task":  `{"server":"notes","payload":{}}`,
		"dotted task":   `{"taskId":"a.b","server":"notes","payload":{}}`,
		"bad server":    `{"taskId":"t1","server":"bad-name","payload":{}}`,
		"empty payload": `{"taskId":"t1","server":"notes"}`,
		"null payload":  `{"taskId":"t1","server":"notes","payload":null}`,
		"array payload": `{"taskId":"t1","server":"notes","payload":[1]}`,
		"unknown field": `{"taskId":"t1","server":"notes","payload":{},"x":1}`,
		"trailing":      `{"taskId":"t1","server":"notes","payload":{}}{}`,
		"oversized":     `{"taskId":"t1","server":"notes","payload":{"x":"` + strings.Repeat("a", SessionMCPRequestMaxBytes) + `"}}`,
	} {
		if _, err := ParseSessionMCPRequest([]byte(bad)); err == nil {
			t.Errorf("request %s accepted", name)
		}
	}
	if _, err := MarshalSessionMCPRequest(SessionMCPRequest{TaskID: "t1", Server: "notes", Payload: json.RawMessage(`[]`)}); err == nil {
		t.Error("MarshalSessionMCPRequest accepted non-object payload")
	}

	for _, want := range []SessionMCPResponse{{Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"result":{}}`)}, {Error: "server unavailable"}} {
		raw, err := MarshalSessionMCPResponse(want)
		if err != nil {
			t.Fatalf("MarshalSessionMCPResponse(%+v): %v", want, err)
		}
		if got, err := ParseSessionMCPResponse(raw); err != nil || got.Error != want.Error || string(got.Payload) != string(want.Payload) {
			t.Fatalf("ParseSessionMCPResponse = %+v, %v", got, err)
		}
	}
	for name, bad := range map[string]string{
		"empty":          `{}`,
		"both":           `{"payload":{},"error":"boom"}`,
		"null payload":   `{"payload":null}`,
		"number payload": `{"payload":123}`,
		"string payload": `{"payload":"str"}`,
		"bool payload":   `{"payload":true}`,
		"array payload":  `{"payload":[]}`,
		"blank error":    `{"error":"   "}`,
		"long error":     `{"error":"` + strings.Repeat("e", SessionMCPErrorMaxBytes+1) + `"}`,
		"unknown field":  `{"error":"boom","x":1}`,
		"trailing":       `{"error":"boom"}{}`,
		"oversized":      `{"payload":{"x":"` + strings.Repeat("a", SessionMCPResponseMaxBytes) + `"}}`,
	} {
		if _, err := ParseSessionMCPResponse([]byte(bad)); err == nil {
			t.Errorf("response %s accepted", name)
		}
	}
	for name, bad := range map[string]SessionMCPResponse{
		"whitespace payload":       {Payload: json.RawMessage("   ")},
		"whitespace payload+error": {Payload: json.RawMessage(" \t "), Error: "boom"},
		"non-object payload":       {Payload: json.RawMessage(`[]`)},
	} {
		if _, err := MarshalSessionMCPResponse(bad); err == nil {
			t.Errorf("MarshalSessionMCPResponse %s accepted", name)
		}
	}
}
