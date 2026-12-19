package authcallout

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session pod's conversational memory RPC (#8073), measured on a server
// running the shipped nats.conf and the fullest rendered map, with two session
// pods. The ask: a session publishes memory.session.ask.<its own pod> and no
// other pod's, no other principal publishes any, and the gateway hears it. The
// answer: the gateway's answer on memory.session.reply.<pod>.<id> reaches that
// pod alone; no other principal (other session pods, web, console) may
// subscribe to it or hear it.

func TestOnlyASessionAsksForItsOwnUserMemoryAndTheGatewayHearsIt(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	heard := listen(t, p.gateway, p.gatewayV, lib.UserMemoryAskWildcard)

	// The pod's own ask: allowed, and the gateway hears it named for the pod.
	if publishRefused(t, p.podA.nc, p.podA.v, lib.UserMemoryAskSubject(p.podA.name)) {
		t.Fatal("a session may not publish its own user memory ask")
	}
	select {
	case got := <-heard:
		if !strings.HasPrefix(got, lib.UserMemoryAskSubject(p.podA.name)+" ") {
			t.Fatalf("the gateway heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the gateway never heard the session's user memory ask")
	}

	// Asking in another pod's name: refused.
	if !publishRefused(t, p.podA.nc, p.podA.v, lib.UserMemoryAskSubject(p.podB.name)) {
		t.Error("a session may publish a user memory ask in another pod's name")
	}

	// No other principal asks, in any pod's name.
	for _, o := range p.others {
		if o.name == "sys" {
			continue
		}
		t.Run(o.name, func(t *testing.T) {
			pods := []string{p.podA.name}
			if !p.sessionPods[o.name] {
				pods = append(pods, o.name)
			}
			for _, pod := range pods {
				if !publishRefused(t, o.nc, o.v, lib.UserMemoryAskSubject(pod)) {
					t.Errorf("%s may publish %s", o.name, lib.UserMemoryAskSubject(pod))
				}
			}
		})
	}
	select {
	case got := <-heard:
		t.Fatalf("the gateway also heard %q", got)
	case <-time.After(500 * time.Millisecond):
	}
}

func TestAUserMemoryAnswerReachesItsOwnPodAlone(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	replyA := lib.UserMemoryReplySubject(p.podA.name, "r1")
	heardA := listen(t, p.podA.nc, p.podA.v, lib.UserMemoryReplyPrefix+p.podA.name+".>")

	// Another session pod may not subscribe to podA's answers or any wider subject.
	for _, subject := range []string{
		lib.UserMemoryReplyPrefix + p.podA.name + ".>",
		replyA,
		lib.UserMemoryReplyWildcard,
		"memory.>",
		">",
	} {
		if !subscribeRefused(t, p.podB.nc, p.podB.v, subject) {
			t.Errorf("another session pod may subscribe to %s", subject)
		}
	}

	// No other principal may subscribe to the reply namespace or hear answers
	// through a2a.> (web and console hold a2a.>).
	var webs []chan string
	for _, o := range p.others {
		o := o
		t.Run(o.name, func(t *testing.T) {
			if o.name == "sys" {
				return
			}
			for _, subject := range []string{replyA, lib.UserMemoryReplyWildcard, "memory.>"} {
				if !subscribeRefused(t, o.nc, o.v, subject) {
					t.Errorf("%s may subscribe to %s", o.name, subject)
				}
			}
		})
		if o.name == "web" || o.name == "console" || o.name == "sys" {
			heard := make(chan string, 8)
			for _, subject := range []string{"a2a.>", ">"} {
				_, _ = o.nc.Subscribe(subject, func(m *nats.Msg) {
					if strings.HasPrefix(m.Subject, "memory.") {
						heard <- o.name + " " + m.Subject
					}
				})
			}
			_ = o.nc.Flush()
			webs = append(webs, heard)
		}
	}
	if len(webs) < 2 {
		t.Fatalf("the render carries no web or console principal to check (%d checked)", len(webs))
	}

	// Gateway answers podA.
	if publishRefused(t, p.gateway, p.gatewayV, replyA) {
		t.Fatal("the gateway may not answer a session's user memory ask")
	}
	select {
	case got := <-heardA:
		if !strings.HasPrefix(got, replyA+" ") {
			t.Fatalf("the session heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the session never heard the gateway's answer")
	}
	time.Sleep(500 * time.Millisecond)
	for _, heard := range webs {
		select {
		case got := <-heard:
			t.Errorf("heard the answer: %s", got)
		default:
		}
	}

	// No principal other than the gateway may publish an answer.
	for _, o := range append(append([]scheduledReportsPrincipal{}, p.others...), p.podA, p.podB) {
		if o.name == "sys" {
			continue
		}
		if !publishRefused(t, o.nc, o.v, replyA) {
			t.Errorf("%s may publish an answer on %s", o.name, replyA)
		}
	}
}

func TestAUserMemoryAskIsAnsweredAcrossTheAccounts(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	if _, err := p.gateway.Subscribe(lib.UserMemoryAskWildcard, func(m *nats.Msg) {
		pod, err := lib.ParseUserMemoryAskSubject(m.Subject)
		if err != nil || !lib.ValidUserMemoryReplySubject(pod, m.Reply) {
			return
		}
		_ = m.Respond([]byte(`{"ok":true}`))
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.gateway.Flush(); err != nil {
		t.Fatal(err)
	}
	reply := lib.UserMemoryReplySubject(p.podA.name, "r1")
	sub, err := p.podA.nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	if err := p.podA.nc.PublishRequest(lib.UserMemoryAskSubject(p.podA.name), reply, []byte(`{"op":"list_memories","task":"t-1"}`)); err != nil {
		t.Fatal(err)
	}
	m, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("the pod never heard the gateway's answer: %v", err)
	}
	if string(m.Data) != `{"ok":true}` {
		t.Fatalf("the pod heard %q", m.Data)
	}
	select {
	case err := <-p.gatewayV:
		t.Fatalf("the gateway's answer was refused: %v", err)
	case err := <-p.podA.v:
		t.Fatalf("the pod's ask was refused: %v", err)
	default:
	}
}
