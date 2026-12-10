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
//   - the broker's identity asks on lib.ScheduleAskPrefix plus a pod, the
//     gateway hears the ask, and its answer reaches the asker's own inbox;
//   - a publish just outside the grant is refused;
//   - the revocation process, a second connection on the same identity, hears
//     neither the ask's answer nor anything on its turn-end subject;
//   - no other principal may ask, read the asks or read the broker's inbox.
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

	// The revocation process: its turn-end subscription and an inbox of its
	// own, the way nats.go names one per connection.
	stray := make(chan string, 8)
	for _, subject := range []string{lib.SessionTurnEndSubject, revocation.nc.NewRespInbox()} {
		if _, err := revocation.nc.Subscribe(subject, func(m *nats.Msg) { stray <- m.Subject }); err != nil {
			t.Fatal(err)
		}
	}
	if err := revocation.nc.Flush(); err != nil {
		t.Fatal(err)
	}

	// The gateway serves the asks.
	gw, gv := connectStatic(t, h, "gateway", renderedGatewayPassword)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		_ = m.Respond([]byte("answered " + m.Subject))
	}); err != nil {
		t.Fatal(err)
	}
	if err := gw.Flush(); err != nil {
		t.Fatal(err)
	}

	// The relay: a second connection as the broker's identity.
	relay, rv := h.connectAs(t, "session-revocations", renderedPrincipalToken("session-revocations"))
	reply, err := relay.Request(lib.ScheduleAskPrefix+"pod-a", []byte("ask"), 10*time.Second)
	if err != nil {
		t.Fatalf("the relay's ask got no answer: %v", err)
	}
	if got, want := string(reply.Data), "answered "+lib.ScheduleAskPrefix+"pod-a"; got != want {
		t.Fatalf("the relay heard %q, want %q", got, want)
	}
	select {
	case e := <-gv:
		t.Fatalf("the gateway's answer was refused: %v", e)
	default:
	}

	// Just outside the grant.
	for _, subject := range []string{"credential.schedule.other", "credential.schedul.x", "credential.schedule.ask", lib.SessionTurnEndSubject} {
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
			if !publishRefused(t, p.nc, p.v, lib.ScheduleAskPrefix+"pod-a") {
				t.Errorf("%s may ask on %s", p.name, lib.ScheduleAskWildcard)
			}
			for _, subject := range []string{lib.ScheduleAskWildcard, "_INBOX.session-revocations.>"} {
				if !subscribeRefused(t, p.nc, p.v, subject) {
					t.Errorf("%s may subscribe to %s", p.name, subject)
				}
			}
		})
	}
}
