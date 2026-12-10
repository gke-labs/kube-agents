package authcallout

import (
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The schedule tool's relay (cron epic #4685, piece 4), measured on the shipped
// nats.conf and the fullest rendered map, on the nats-server the environment
// names (bus-nats-server-versions.yml) or embedded:
//   - the broker's identity asks on lib.ScheduleAskPrefix plus a pod with a
//     reply subject under lib.ScheduleReplyPrefix, the gateway hears the ask,
//     and its answer reaches the asking connection;
//   - a publish just outside the grant is refused;
//   - the revocation process, a second connection on the same identity, hears
//     neither the answer nor anything on its turn-end subject;
//   - no other principal may ask, read the asks, answer them or read the
//     answers.
func TestTheBrokerAsksTheGatewayOnTheScheduleSubjectAlone(t *testing.T) {
	h, others := connectEveryRenderedPrincipalWith(t, onTheNamedBinary())

	var revocation *scheduledReportsPrincipal
	for i := range others {
		if others[i].name == "session-revocations" {
			revocation = &others[i]
		}
	}
	if revocation == nil {
		t.Fatal("the render carries no session-revocations principal")
	}

	// The revocation process: its turn-end subscription, as it runs.
	stray := make(chan string, 8)
	if _, err := revocation.nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) { stray <- m.Subject }); err != nil {
		t.Fatal(err)
	}
	if err := revocation.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-revocation.v:
		t.Fatalf("the revocation process's subscription was refused: %v", err)
	default:
	}

	// The gateway serves the asks, answering only a reply subject in the
	// schedule namespace (lib.ValidScheduleReplySubject), as its handler must.
	gw, gv := connectStatic(t, h, "gateway", renderedGatewayPassword)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		if !lib.ValidScheduleReplySubject(m.Reply) {
			return
		}
		_ = m.Respond([]byte("answered " + m.Subject))
	}); err != nil {
		t.Fatal(err)
	}
	if err := gw.Flush(); err != nil {
		t.Fatal(err)
	}

	// The relay: a second connection as the broker's identity, naming a reply
	// subject of its own under the answers' namespace.
	relay, rv := h.connectAs(t, "session-revocations", renderedPrincipalToken("session-revocations"))
	reply := lib.ScheduleReplyPrefix + nats.NewInbox()[len("_INBOX."):]
	answers, err := relay.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	if err := relay.PublishRequest(lib.ScheduleAskPrefix+"pod-a", reply, []byte("ask")); err != nil {
		t.Fatal(err)
	}
	m, err := answers.NextMsg(10 * time.Second)
	if err != nil {
		t.Fatalf("the relay's ask got no answer: %v", err)
	}
	if got, want := string(m.Data), "answered "+lib.ScheduleAskPrefix+"pod-a"; got != want {
		t.Fatalf("the relay heard %q, want %q", got, want)
	}
	for _, v := range []chan error{gv, rv} {
		select {
		case e := <-v:
			t.Fatalf("the ask or its answer was refused: %v", e)
		default:
		}
	}

	// Just outside the grant.
	for _, subject := range []string{"credential.schedule.other", "credential.schedul.x", "credential.schedule.ask", lib.ScheduleReplyPrefix + "r1", lib.SessionTurnEndSubject} {
		if !publishRefused(t, relay, rv, subject) {
			t.Errorf("the broker's identity may publish %s", subject)
		}
	}

	select {
	case got := <-stray:
		t.Fatalf("the revocation process's connection heard %q", got)
	case <-time.After(500 * time.Millisecond):
	}

	for _, p := range others {
		if p.name == "session-revocations" || p.name == "sys" {
			// sys is its own account: whatever it does lands where the
			// gateway's account never hears it.
			continue
		}
		t.Run(p.name, func(t *testing.T) {
			for _, subject := range []string{lib.ScheduleAskPrefix + "pod-a", lib.ScheduleReplyPrefix + "r1"} {
				if !publishRefused(t, p.nc, p.v, subject) {
					t.Errorf("%s may publish %s", p.name, subject)
				}
			}
			for _, subject := range []string{lib.ScheduleAskWildcard, lib.ScheduleReplyWildcard} {
				if !subscribeRefused(t, p.nc, p.v, subject) {
					t.Errorf("%s may subscribe to %s", p.name, subject)
				}
			}
		})
	}
}
