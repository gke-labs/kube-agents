package authcallout

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestSessionMCPGrantsAndIsolation(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)

	// Ask path: podA -> gateway works; podA -> podB and non-session principals refused.
	heardAsk := listen(t, p.gateway, p.gatewayV, lib.SessionMCPAskWildcard)
	if publishRefused(t, p.podA.nc, p.podA.v, lib.SessionMCPAskSubject(p.podA.name)) {
		t.Fatal("podA was refused publish on its own mcp.session.ask subject")
	}
	select {
	case got := <-heardAsk:
		if !strings.HasPrefix(got, lib.SessionMCPAskSubject(p.podA.name)+" ") {
			t.Fatalf("gateway heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("gateway never heard podA's ask")
	}
	if !publishRefused(t, p.podA.nc, p.podA.v, lib.SessionMCPAskSubject(p.podB.name)) {
		t.Error("podA was allowed to publish on podB's ask subject")
	}

	// Reply path: gateway -> podA works; podA/podB/others cannot subscribe to asks or another pod's replies.
	askA := lib.SessionMCPAskSubject(p.podA.name)
	replyA := lib.SessionMCPReplySubject(p.podA.name, "1")
	heardReply := listen(t, p.podA.nc, p.podA.v, lib.SessionMCPReplyPrefix+p.podA.name+".>")
	for _, subj := range []string{askA, lib.SessionMCPAskWildcard} {
		if !subscribeRefused(t, p.podA.nc, p.podA.v, subj) {
			t.Errorf("podA was allowed to subscribe to %s", subj)
		}
	}
	for _, subj := range []string{askA, lib.SessionMCPAskWildcard, replyA, lib.SessionMCPReplyPrefix + p.podA.name + ".>", lib.SessionMCPReplyWildcard, "mcp.>"} {
		if !subscribeRefused(t, p.podB.nc, p.podB.v, subj) {
			t.Errorf("podB was allowed to subscribe to %s", subj)
		}
	}
	for _, o := range p.others {
		if o.name == "sys" {
			continue
		}
		if !publishRefused(t, o.nc, o.v, askA) {
			t.Errorf("%s was allowed to publish podA's ask", o.name)
		}
		if !publishRefused(t, o.nc, o.v, replyA) {
			t.Errorf("%s was allowed to publish podA's reply", o.name)
		}
		for _, subj := range []string{askA, lib.SessionMCPAskWildcard, replyA, lib.SessionMCPReplyWildcard, "mcp.>"} {
			if !subscribeRefused(t, o.nc, o.v, subj) {
				t.Errorf("%s was allowed to subscribe to %s", o.name, subj)
			}
		}
	}
	if !publishRefused(t, p.podA.nc, p.podA.v, replyA) || !publishRefused(t, p.podB.nc, p.podB.v, replyA) {
		t.Error("a session pod was allowed to publish on an MCP reply subject")
	}
	if publishRefused(t, p.gateway, p.gatewayV, replyA) {
		t.Fatal("gateway was refused publish on podA's reply subject")
	}
	select {
	case got := <-heardReply:
		if !strings.HasPrefix(got, replyA+" ") {
			t.Fatalf("podA heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("podA never heard gateway's reply")
	}
}

func TestSessionMCPRoundTripAcrossAccounts(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	if _, err := p.gateway.Subscribe(lib.SessionMCPAskWildcard, func(m *nats.Msg) {
		pod, ok := lib.ParseSessionMCPAskSubject(m.Subject)
		if !ok || !lib.ValidSessionMCPReplySubject(pod, m.Reply) {
			return
		}
		if _, err := lib.ParseSessionMCPRequest(m.Data); err != nil {
			return
		}
		resp, err := lib.MarshalSessionMCPResponse(lib.SessionMCPResponse{Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"result":{"ok":true}}`)})
		if err == nil {
			_ = m.Respond(resp)
		}
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.gateway.Flush(); err != nil {
		t.Fatal(err)
	}

	reply := lib.SessionMCPReplySubject(p.podA.name, "1")
	sub, err := p.podA.nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	req, err := lib.MarshalSessionMCPRequest(lib.SessionMCPRequest{TaskID: "task-1", Server: "notes", Payload: json.RawMessage(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`)})
	if err != nil {
		t.Fatal(err)
	}
	if err := p.podA.nc.PublishRequest(lib.SessionMCPAskSubject(p.podA.name), reply, req); err != nil {
		t.Fatal(err)
	}
	msg, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("podA never received MCP reply: %v", err)
	}
	if got, err := lib.ParseSessionMCPResponse(msg.Data); err != nil || string(got.Payload) != `{"jsonrpc":"2.0","id":1,"result":{"ok":true}}` {
		t.Fatalf("unexpected MCP response: %+v, %v", got, err)
	}
	select {
	case err := <-p.gatewayV:
		t.Fatalf("gateway violation: %v", err)
	case err := <-p.podA.v:
		t.Fatalf("podA violation: %v", err)
	default:
	}
}
