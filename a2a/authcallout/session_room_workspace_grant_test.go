package authcallout

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session pod's ask for its room workspace (hydrate/flush), measured on a
// real server running the shipped nats.conf and the fullest rendered map, with
// two session pods:
//   - a session publishes workspace.session.ask.<its own pod> and no other
//     pod's, no other principal publishes any, and the gateway hears it;
//   - the gateway's answer on workspace.session.reply.<pod>.<id> reaches that
//     pod alone; no other principal (the other session pod, web, console) may
//     subscribe to it or publish to it;
//   - no session pod (and no non-gateway principal beyond seed/provision's
//     stream create/info) can read or write KV_ROOM_WORKSPACES directly.

func TestOnlyASessionAsksForItsOwnRoomWorkspaceAndTheGatewayHearsIt(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	heard := listen(t, p.gateway, p.gatewayV, lib.RoomWorkspaceAskWildcard)

	// The pod's own ask: allowed, and the gateway hears it named for the pod.
	if publishRefused(t, p.podA.nc, p.podA.v, lib.RoomWorkspaceAskSubject(p.podA.name)) {
		t.Fatal("a session may not ask for its own room workspace")
	}
	select {
	case got := <-heard:
		if !strings.HasPrefix(got, lib.RoomWorkspaceAskSubject(p.podA.name)+" ") {
			t.Fatalf("the gateway heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the gateway never heard the session's workspace ask")
	}

	// Spoofing another pod's name: refused.
	if !publishRefused(t, p.podA.nc, p.podA.v, lib.RoomWorkspaceAskSubject(p.podB.name)) {
		t.Error("a session may ask for another pod's room workspace")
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
				if !publishRefused(t, o.nc, o.v, lib.RoomWorkspaceAskSubject(pod)) {
					t.Errorf("%s may publish %s", o.name, lib.RoomWorkspaceAskSubject(pod))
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

func TestARoomWorkspaceAnswerReachesItsOwnPodAlone(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	replyA := lib.RoomWorkspaceReplySubject(p.podA.name, "r1")
	heardA := listen(t, p.podA.nc, p.podA.v, lib.RoomWorkspaceReplyPrefix+p.podA.name+".>")

	// Another session pod cannot subscribe to podA's reply namespace or any wider subject.
	for _, subject := range []string{
		lib.RoomWorkspaceReplyPrefix + p.podA.name + ".>",
		replyA,
		lib.RoomWorkspaceReplyWildcard,
		"workspace.>",
		">",
	} {
		if !subscribeRefused(t, p.podB.nc, p.podB.v, subject) {
			t.Errorf("another session pod may subscribe to %s", subject)
		}
	}

	// Every other principal cannot subscribe to the reply namespace, and web/console
	// (which hold a2a.>) never hear workspace answers.
	var webs []chan string
	for _, o := range p.others {
		o := o
		t.Run(o.name, func(t *testing.T) {
			if o.name == "sys" {
				return
			}
			for _, subject := range []string{replyA, lib.RoomWorkspaceReplyWildcard, "workspace.>"} {
				if !subscribeRefused(t, o.nc, o.v, subject) {
					t.Errorf("%s may subscribe to %s", o.name, subject)
				}
			}
		})
		if o.name == "web" || o.name == "console" || o.name == "sys" {
			heard := make(chan string, 8)
			for _, subject := range []string{"a2a.>", ">"} {
				_, _ = o.nc.Subscribe(subject, func(m *nats.Msg) {
					if strings.HasPrefix(m.Subject, "workspace.") {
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

	// The gateway answers podA.
	if publishRefused(t, p.gateway, p.gatewayV, replyA) {
		t.Fatal("the gateway may not answer a session's workspace ask")
	}
	select {
	case got := <-heardA:
		if !strings.HasPrefix(got, replyA+" ") {
			t.Fatalf("the session heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the session never heard the gateway's workspace answer")
	}
	time.Sleep(500 * time.Millisecond)
	for _, heard := range webs {
		select {
		case got := <-heard:
			t.Errorf("heard the workspace answer: %s", got)
		default:
		}
	}

	// No principal except the gateway may publish an answer.
	for _, o := range append(append([]scheduledReportsPrincipal{}, p.others...), p.podA, p.podB) {
		if o.name == "sys" {
			continue
		}
		if !publishRefused(t, o.nc, o.v, replyA) {
			t.Errorf("%s may publish an answer on %s", o.name, replyA)
		}
	}
}

func TestSessionPodsCannotAccessRoomWorkspacesKVDirectly(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	const (
		kvDataSubject    = "$KV." + lib.RoomWorkspacesBucket + ".room-0123456789abcdef"
		kvStreamInfo     = "$JS.API.STREAM.INFO.KV_" + lib.RoomWorkspacesBucket
		kvDirectGet      = "$JS.API.DIRECT.GET.KV_" + lib.RoomWorkspacesBucket + "." + kvDataSubject
		kvConsumerCreate = "$JS.API.CONSUMER.CREATE.KV_" + lib.RoomWorkspacesBucket + ".peek"
	)
	nonGateway := append(append([]scheduledReportsPrincipal{}, p.others...), p.podA, p.podB)
	for _, principal := range nonGateway {
		if principal.name == "sys" {
			continue
		}
		for _, subj := range []string{kvDataSubject, kvDirectGet, kvConsumerCreate} {
			if !publishRefused(t, principal.nc, principal.v, subj) {
				t.Errorf("%s may publish directly to %s", principal.name, subj)
			}
		}
		if principal.name != "seed" && principal.name != "provision" {
			if !publishRefused(t, principal.nc, principal.v, kvStreamInfo) {
				t.Errorf("%s may publish directly to %s", principal.name, kvStreamInfo)
			}
		}
		if !subscribeRefused(t, principal.nc, principal.v, "$KV."+lib.RoomWorkspacesBucket+".>") {
			t.Errorf("%s may subscribe directly to $KV.%s.>", principal.name, lib.RoomWorkspacesBucket)
		}
	}
}

func TestARoomWorkspaceAskWithHeadersIsAnsweredAcrossTheAccounts(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	if _, err := p.gateway.Subscribe(lib.RoomWorkspaceAskWildcard, func(m *nats.Msg) {
		pod, err := lib.ParseRoomWorkspaceAskSubject(m.Subject)
		if err != nil || !lib.ValidRoomWorkspaceReplySubject(pod, m.Reply) {
			return
		}
		resp := nats.NewMsg(m.Reply)
		resp.Header.Set(lib.RoomWorkspaceHeaderStatus, lib.RoomWorkspaceStatusOK)
		resp.Header.Set(lib.RoomWorkspaceHeaderRev, "7")
		resp.Data = []byte("archive-for-" + pod + "-" + m.Header.Get(lib.RoomWorkspaceHeaderTask))
		_ = m.RespondMsg(resp)
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.gateway.Flush(); err != nil {
		t.Fatal(err)
	}
	reply := lib.RoomWorkspaceReplySubject(p.podA.name, "r1")
	sub, err := p.podA.nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	req := nats.NewMsg(lib.RoomWorkspaceAskSubject(p.podA.name))
	req.Reply = reply
	req.Header.Set(lib.RoomWorkspaceHeaderOp, lib.RoomWorkspaceOpHydrate)
	req.Header.Set(lib.RoomWorkspaceHeaderTask, "task-42")
	if err := p.podA.nc.PublishMsg(req); err != nil {
		t.Fatal(err)
	}
	m, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("the pod never heard the gateway's workspace answer: %v", err)
	}
	if got := m.Header.Get(lib.RoomWorkspaceHeaderStatus); got != lib.RoomWorkspaceStatusOK {
		t.Fatalf("status header = %q, want %q", got, lib.RoomWorkspaceStatusOK)
	}
	if got := m.Header.Get(lib.RoomWorkspaceHeaderRev); got != "7" {
		t.Fatalf("rev header = %q, want 7", got)
	}
	if want := "archive-for-" + p.podA.name + "-task-42"; string(m.Data) != want {
		t.Fatalf("data = %q, want %q", m.Data, want)
	}
	select {
	case err := <-p.gatewayV:
		t.Fatalf("the gateway's answer was refused: %v", err)
	case err := <-p.podA.v:
		t.Fatalf("the pod's ask was refused: %v", err)
	default:
	}
}
