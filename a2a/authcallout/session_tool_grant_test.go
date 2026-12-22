package authcallout

import (
	"slices"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestSessionToolGrantsDerivedPerPod(t *testing.T) {
	t.Parallel()

	const pod, other = "chat-otter-a001", "chat-otter-b002"
	g, err := sessionGrants(pod)
	if err != nil {
		t.Fatalf("sessionGrants(%q): %v", pod, err)
	}
	wantPub := lib.SessionToolAskSubject(pod)
	wantSub := lib.SessionToolReplyPrefix + pod + ".*"
	if !slices.Contains(g.Publish, wantPub) {
		t.Errorf("publish grants %v missing %q", g.Publish, wantPub)
	}
	if !slices.Contains(g.Subscribe, wantSub) {
		t.Errorf("subscribe grants %v missing %q", g.Subscribe, wantSub)
	}
	for _, forbidden := range []string{
		lib.SessionToolAskWildcard,
		lib.SessionToolAskSubject(other),
		lib.SessionToolReplyWildcard,
		lib.SessionToolReplyPrefix + pod + ".>",
		lib.SessionToolReplyPrefix + other + ".*",
	} {
		if slices.Contains(g.Publish, forbidden) {
			t.Errorf("publish grants unexpectedly include %q", forbidden)
		}
		if slices.Contains(g.Subscribe, forbidden) {
			t.Errorf("subscribe grants unexpectedly include %q", forbidden)
		}
	}
	if slices.Contains(g.Subscribe, wantPub) {
		t.Errorf("session pod must not subscribe to %q", wantPub)
	}
}

func TestSessionToolRPCGrantsEnforcedOnServer(t *testing.T) {
	t.Parallel()

	p := connectForTurnCredential(t)
	askA := lib.SessionToolAskSubject(p.podA.name)
	replyA := lib.SessionToolReplySubject(p.podA.name, "r1")

	// Cross-account round trip: podA asks on its own subject, gateway responds
	// on podA's reply subject, and podA receives it.
	if _, err := p.gateway.Subscribe(lib.SessionToolAskWildcard, func(m *nats.Msg) {
		pod, ok := lib.ParseSessionToolAskSubject(m.Subject)
		if !ok || !lib.ValidSessionToolReplySubject(pod, m.Reply) {
			return
		}
		_ = m.Respond([]byte(`{"result":"ok-` + pod + `"}`))
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.gateway.Flush(); err != nil {
		t.Fatal(err)
	}
	sub, err := p.podA.nc.SubscribeSync(lib.SessionToolReplyPrefix + p.podA.name + ".*")
	if err != nil {
		t.Fatal(err)
	}
	if err := p.podA.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if err := p.podA.nc.PublishRequest(askA, replyA, []byte(`{"taskId":"t1","tool":"ping"}`)); err != nil {
		t.Fatal(err)
	}
	msg, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("podA did not receive gateway reply: %v", err)
	}
	if string(msg.Data) != `{"result":"ok-`+p.podA.name+`"}` {
		t.Fatalf("podA received %q", msg.Data)
	}

	// Session pods cannot spoof asks, subscribe to asks, intercept another
	// pod's replies, or publish answers.
	if !publishRefused(t, p.podA.nc, p.podA.v, lib.SessionToolAskSubject(p.podB.name)) {
		t.Error("podA may publish ask in podB's name")
	}
	if !publishRefused(t, p.podA.nc, p.podA.v, replyA) {
		t.Error("podA may publish on its own reply subject")
	}
	for _, subj := range []string{
		lib.SessionToolAskWildcard,
		askA,
		lib.SessionToolReplyPrefix + p.podA.name + ".*",
		replyA,
		lib.SessionToolReplyWildcard,
	} {
		if !subscribeRefused(t, p.podB.nc, p.podB.v, subj) {
			t.Errorf("podB may subscribe to %s", subj)
		}
	}

	// No other rendered principal may ask as podA, subscribe asks, or touch replies.
	for _, o := range p.others {
		if o.name == "sys" {
			continue
		}
		if !publishRefused(t, o.nc, o.v, askA) {
			t.Errorf("%s may publish %s", o.name, askA)
		}
		if !publishRefused(t, o.nc, o.v, replyA) {
			t.Errorf("%s may publish %s", o.name, replyA)
		}
		for _, subj := range []string{lib.SessionToolAskWildcard, replyA, lib.SessionToolReplyWildcard} {
			if !subscribeRefused(t, o.nc, o.v, subj) {
				t.Errorf("%s may subscribe to %s", o.name, subj)
			}
		}
	}

	// Confirm the gateway incurred no unexpected permission errors on its valid
	// subjects.
	select {
	case err := <-p.gatewayV:
		t.Fatalf("gateway violation: %v", err)
	default:
	}
}
