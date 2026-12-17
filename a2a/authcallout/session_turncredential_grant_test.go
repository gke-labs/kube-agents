package authcallout

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session pod's ask for its turn's credential (#7878), measured on a server
// running the shipped nats.conf and the fullest rendered map, with two
// session pods. The ask: a session publishes credential.session.turn.<its own
// pod> and no other pod's, no other principal publishes any, and the gateway
// hears it. The answer, which carries a credential: the gateway's answer on a
// pod's reply namespace reaches that pod alone. No other principal, the other
// session pod, web and console among them, may subscribe to it or hears it.

type turnCredentialPrincipals struct {
	h        *harness
	podA     scheduledReportsPrincipal
	podB     scheduledReportsPrincipal
	others   []scheduledReportsPrincipal
	gateway  *nats.Conn
	gatewayV chan error
	// sessionPods are the rendered set's own pod-narrowed principals: each
	// may ask in its own name, as podA and podB may.
	sessionPods map[string]bool
}

func connectForTurnCredential(t *testing.T) turnCredentialPrincipals {
	t.Helper()
	m, err := ParseIdentityMap([]byte(renderedProfilesMap(t)))
	if err != nil {
		t.Fatalf("the rendered profiles map does not parse: %v", err)
	}
	tokens := map[string]Attested{}
	type callout struct{ user, token string }
	var callouts []callout
	var sessionSA string
	for _, id := range m.Identities {
		if id.User == "gateway" {
			continue
		}
		token := "token-for-" + id.User + "-padded-to-a-realistic-length-for-the-review"
		a := Attested{ServiceAccount: id.ServiceAccount}
		user := id.User
		if id.Narrowing == NarrowingPod || id.Narrowing == NarrowingProfile {
			a.PodName, a.PodUID = id.User+"-pod-k3j8w", "uid-"+id.User
			user = a.PodName
		}
		if id.Narrowing == NarrowingPod {
			sessionSA = id.ServiceAccount
		}
		tokens[token] = a
		callouts = append(callouts, callout{user, token})
	}
	if sessionSA == "" {
		t.Fatal("the render carries no pod-narrowed (session) identity")
	}
	const podA, podB = "chat-otter-a001", "chat-otter-b002"
	tokens["token-session-pod-a-padded-to-a-realistic-length"] = Attested{ServiceAccount: sessionSA, PodName: podA, PodUID: "uid-a"}
	tokens["token-session-pod-b-padded-to-a-realistic-length"] = Attested{ServiceAccount: sessionSA, PodName: podB, PodUID: "uid-b"}
	h := startHarness(t, renderedProfilesMap(t), tokens)

	out := turnCredentialPrincipals{h: h, sessionPods: map[string]bool{}}
	for _, id := range m.Identities {
		if id.Narrowing == NarrowingPod {
			out.sessionPods[id.User+"-pod-k3j8w"] = true
		}
	}
	ncA, vA := h.connectAs(t, podA, "token-session-pod-a-padded-to-a-realistic-length")
	ncB, vB := h.connectAs(t, podB, "token-session-pod-b-padded-to-a-realistic-length")
	out.podA = scheduledReportsPrincipal{podA, ncA, vA}
	out.podB = scheduledReportsPrincipal{podB, ncB, vB}
	for _, user := range renderedFixtureAuthUsers(t) {
		if user == "gateway" {
			continue
		}
		nc, v := connectStatic(t, h, user, "pw-"+user)
		out.others = append(out.others, scheduledReportsPrincipal{user, nc, v})
	}
	for _, c := range callouts {
		nc, v := h.connectAs(t, c.user, c.token)
		out.others = append(out.others, scheduledReportsPrincipal{c.user, nc, v})
	}
	out.gateway, out.gatewayV = connectStatic(t, h, "gateway", renderedGatewayPassword)
	return out
}

func listen(t *testing.T, nc *nats.Conn, v chan error, subject string) chan string {
	t.Helper()
	heard := make(chan string, 64)
	if _, err := nc.Subscribe(subject, func(m *nats.Msg) { heard <- m.Subject + " " + string(m.Data) }); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-v:
		t.Fatalf("subscribing %s was refused: %v", subject, err)
	case <-time.After(300 * time.Millisecond):
	}
	return heard
}

func TestOnlyASessionAsksForItsOwnTurnCredentialAndTheGatewayHearsIt(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	heard := listen(t, p.gateway, p.gatewayV, lib.SessionTurnCredentialAskWildcard)

	// The pod's own ask: allowed, and the gateway hears it, named for the pod.
	if publishRefused(t, p.podA.nc, p.podA.v, lib.SessionTurnCredentialAskSubject(p.podA.name)) {
		t.Fatal("a session may not ask for its own turn's credential")
	}
	select {
	case got := <-heard:
		if !strings.HasPrefix(got, lib.SessionTurnCredentialAskSubject(p.podA.name)+" ") {
			t.Fatalf("the gateway heard %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the gateway never heard the session's ask")
	}

	// Asking in another pod's name: refused.
	if !publishRefused(t, p.podA.nc, p.podA.v, lib.SessionTurnCredentialAskSubject(p.podB.name)) {
		t.Error("a session may ask for another pod's turn credential")
	}
	// No other principal asks, in any pod's name.
	for _, o := range p.others {
		if o.name == "sys" {
			continue // its own account: heard by no one in the gateway's (checked below)
		}
		t.Run(o.name, func(t *testing.T) {
			pods := []string{p.podA.name}
			if !p.sessionPods[o.name] {
				pods = append(pods, o.name) // a session pod's own ask is its right, as podA's is
			}
			for _, pod := range pods {
				if !publishRefused(t, o.nc, o.v, lib.SessionTurnCredentialAskSubject(pod)) {
					t.Errorf("%s may publish %s", o.name, lib.SessionTurnCredentialAskSubject(pod))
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

func TestATurnCredentialAnswerReachesItsOwnPodAlone(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	replyA := lib.SessionTurnCredentialReplySubject(p.podA.name, "r1")
	heardA := listen(t, p.podA.nc, p.podA.v, lib.SessionTurnCredentialReplyPrefix+p.podA.name+".>")

	// The other session pod may not subscribe to this pod's answers, nor to
	// any wider subject that covers them.
	for _, subject := range []string{lib.SessionTurnCredentialReplyPrefix + p.podA.name + ".>", replyA,
		lib.SessionTurnCredentialReplyWildcard, "credential.>", ">"} {
		if !subscribeRefused(t, p.podB.nc, p.podB.v, subject) {
			t.Errorf("another session pod may subscribe to %s", subject)
		}
	}

	// Every other principal: no subscription that covers the answer is
	// granted, and (below) none hears it. web and console, which subscribe
	// to a2a.>, are among them; the answer is outside a2a.*.
	var webs []chan string
	for _, o := range p.others {
		o := o
		t.Run(o.name, func(t *testing.T) {
			if o.name == "sys" {
				return // its own account: it can subscribe there and never hear the gateway's
			}
			for _, subject := range []string{replyA, lib.SessionTurnCredentialReplyWildcard, "credential.>"} {
				if !subscribeRefused(t, o.nc, o.v, subject) {
					t.Errorf("%s may subscribe to %s", o.name, subject)
				}
			}
		})
		if o.name == "web" || o.name == "console" || o.name == "sys" {
			heard := make(chan string, 8)
			for _, subject := range []string{"a2a.>", ">"} {
				// Whatever the principal may hold; a refusal is fine, a hearing is not.
				_, _ = o.nc.Subscribe(subject, func(m *nats.Msg) {
					if strings.HasPrefix(m.Subject, "credential.") {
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
		t.Fatal("the gateway may not answer a session's ask")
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

	// No principal but the gateway writes an answer, the session pods included.
	for _, o := range append(append([]scheduledReportsPrincipal{}, p.others...), p.podA, p.podB) {
		if o.name == "sys" {
			continue
		}
		if !publishRefused(t, o.nc, o.v, replyA) {
			t.Errorf("%s may publish an answer on %s", o.name, replyA)
		}
	}
}

// The round trip as the worker and the gateway make it, across the APP and
// TRUSTED accounts under the callout's grants: the pod asks with its own reply
// subject, the gateway answers with Respond, and the answer arrives. Proves
// the reply survives the cross-account import and the gateway may answer.
func TestATurnCredentialAskIsAnsweredAcrossTheAccounts(t *testing.T) {
	t.Parallel()
	p := connectForTurnCredential(t)
	if _, err := p.gateway.Subscribe(lib.SessionTurnCredentialAskWildcard, func(m *nats.Msg) {
		pod, err := lib.ParseSessionTurnCredentialAskSubject(m.Subject)
		if err != nil || !lib.ValidSessionTurnCredentialReplySubject(pod, m.Reply) {
			return
		}
		_ = m.Respond([]byte("answer-for-" + pod))
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.gateway.Flush(); err != nil {
		t.Fatal(err)
	}
	reply := lib.SessionTurnCredentialReplySubject(p.podA.name, "r1")
	sub, err := p.podA.nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	if err := p.podA.nc.PublishRequest(lib.SessionTurnCredentialAskSubject(p.podA.name), reply, []byte(`{"task":"t-1"}`)); err != nil {
		t.Fatal(err)
	}
	m, err := sub.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("the pod never heard the gateway's answer: %v", err)
	}
	if string(m.Data) != "answer-for-"+p.podA.name {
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
