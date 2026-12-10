package authcallout

import (
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session turn's end (lib.SessionTurnEndSubject) is what makes the broker
// refuse a session credential before it expires. The gateway is its one
// writer and the broker's revocation process its one reader, measured on a
// server running the shipped nats.conf and the fullest rendered map: every
// other principal, narrowed ones with their attested pods included, publishes
// the subject and is refused, or (sys, in its own account) is heard by no
// one; and the revocation principal publishes only the schedule asks (cron
// epic #4685, piece 4) and its own inbox, and subscribes to nothing beyond the
// turn-end subject and the schedule answers.
func TestOnlyTheGatewayReachesTheSessionRevocationsPrincipal(t *testing.T) {
	h, others := connectEveryRenderedPrincipal(t)

	var reader *scheduledReportsPrincipal
	for i := range others {
		if others[i].name == "session-revocations" {
			reader = &others[i]
		}
	}
	if reader == nil {
		t.Fatal("the render carries no session-revocations principal")
	}
	heard := make(chan string, 64)
	if _, err := reader.nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) { heard <- string(m.Data) }); err != nil {
		t.Fatal(err)
	}
	if err := reader.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-reader.v:
		t.Fatalf("the revocation principal's subscription was refused: %v", err)
	case <-time.After(300 * time.Millisecond):
	}

	// The revocation principal's own surface: it publishes the schedule asks
	// and its own inbox (which nothing reads) and nothing else, the answers
	// and the turn-end subject included, and subscribes to nothing beyond the
	// turn-end subject and the schedule answers.
	t.Run("session-revocations", func(t *testing.T) {
		checkPublish(t, reader.nc, reader.v, map[string]bool{
			lib.SessionTurnEndSubject:              true,
			lib.ScheduleAskPrefix + "pod-a":        false,
			lib.ScheduleReplyPrefix + "r1":         true,
			"_INBOX.session-revocations.x":         false,
			"credential.schedule.other":            true,
			"a2a.tasks.chat-otter-0001.task-1.in":  true,
			"$JS.API.STREAM.INFO.TASKS":            true,
			"credential.session.turnend.something": true,
		})
		for _, subject := range []string{"a2a.>", "credential.>", lib.ScheduleAskWildcard, "_INBOX.session-revocations.>", "$JS.API.>", ">"} {
			if !subscribeRefused(t, reader.nc, reader.v, subject) {
				t.Errorf("the revocation principal may subscribe to %s", subject)
			}
		}
	})

	for _, p := range others {
		if p.name == "session-revocations" {
			continue
		}
		t.Run(p.name, func(t *testing.T) {
			if p.name == "sys" {
				// Its own account: the publish is allowed and lands
				// where the gateway's account never hears it (below).
				if err := p.nc.Publish(lib.SessionTurnEndSubject, []byte(p.name)); err != nil {
					t.Fatal(err)
				}
				if err := p.nc.Flush(); err != nil {
					t.Fatal(err)
				}
				return
			}
			if !publishRefused(t, p.nc, p.v, lib.SessionTurnEndSubject) {
				t.Errorf("%s may publish %s", p.name, lib.SessionTurnEndSubject)
			}
		})
	}

	gw, _ := connectStatic(t, h, "gateway", renderedGatewayPassword)
	if err := gw.Publish(lib.SessionTurnEndSubject, []byte("gateway")); err != nil {
		t.Fatal(err)
	}
	if err := gw.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case got := <-heard:
		if got != "gateway" {
			t.Fatalf("the revocation principal heard %q before the gateway", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the revocation principal never heard the gateway's turn end")
	}
	select {
	case got := <-heard:
		t.Fatalf("the revocation principal also heard %q", got)
	case <-time.After(500 * time.Millisecond):
	}
}
