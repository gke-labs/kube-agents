package authcallout

import (
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A task credential's end (lib.TaskCredentialEndSubject): the dispatcher is
// its one writer and one broker principal its one reader (the task reader's
// own entry where the map renders it, else the broker), measured on a
// server running the shipped nats.conf and the fullest rendered map. Every
// other principal publishing it is refused (sys, in its own account, is
// heard by no one), and no principal but the broker may subscribe to it.
func TestOnlyTheDispatcherReachesTheBrokerWithTaskCredentialEnds(t *testing.T) {
	t.Parallel()
	h, others := connectEveryRenderedPrincipal(t)

	var reader, writer, broker *scheduledReportsPrincipal
	for i := range others {
		switch others[i].name {
		case "broker":
			broker = &others[i]
		case "broker-taskends":
			reader = &others[i]
		case "dispatcher":
			writer = &others[i]
		}
	}
	if reader == nil {
		reader = broker
	}
	if reader == nil || writer == nil {
		t.Fatalf("the render lacks the broker (%v) or the dispatcher (%v)", reader != nil, writer != nil)
	}
	heard := make(chan string, 64)
	if _, err := reader.nc.Subscribe(lib.TaskCredentialEndSubject, func(m *nats.Msg) { heard <- string(m.Data) }); err != nil {
		t.Fatal(err)
	}
	if err := reader.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-reader.v:
		t.Fatalf("the broker's subscription was refused: %v", err)
	case <-time.After(300 * time.Millisecond):
	}
	if !publishRefused(t, reader.nc, reader.v, lib.TaskCredentialEndSubject) {
		t.Error("the broker may publish " + lib.TaskCredentialEndSubject)
	}

	for _, p := range others {
		if p.name == reader.name || p.name == "dispatcher" {
			continue
		}
		t.Run(p.name, func(t *testing.T) {
			if p.name == "sys" {
				if err := p.nc.Publish(lib.TaskCredentialEndSubject, []byte(p.name)); err != nil {
					t.Fatal(err)
				}
				if err := p.nc.Flush(); err != nil {
					t.Fatal(err)
				}
				return
			}
			if !publishRefused(t, p.nc, p.v, lib.TaskCredentialEndSubject) {
				t.Errorf("%s may publish %s", p.name, lib.TaskCredentialEndSubject)
			}
			if !subscribeRefused(t, p.nc, p.v, lib.TaskCredentialEndSubject) {
				t.Errorf("%s may subscribe to %s", p.name, lib.TaskCredentialEndSubject)
			}
		})
	}
	if !subscribeRefused(t, writer.nc, writer.v, lib.TaskCredentialEndSubject) {
		t.Error("the dispatcher may subscribe to " + lib.TaskCredentialEndSubject)
	}
	gw, gv := connectStatic(t, h, "gateway", renderedGatewayPassword)
	if !publishRefused(t, gw, gv, lib.TaskCredentialEndSubject) {
		t.Error("the gateway may publish " + lib.TaskCredentialEndSubject)
	}

	if err := writer.nc.Publish(lib.TaskCredentialEndSubject, []byte("dispatcher")); err != nil {
		t.Fatal(err)
	}
	if err := writer.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case got := <-heard:
		if got != "dispatcher" {
			t.Fatalf("the broker heard %q before the dispatcher", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the broker never heard the dispatcher's task credential end")
	}
	select {
	case got := <-heard:
		t.Fatalf("the broker also heard %q", got)
	case <-time.After(500 * time.Millisecond):
	}
}

// The task reader (broker-taskends, keyed on the broker's ServiceAccount
// and its own token audience) reads the task credential end subject and its
// own inbox, publishes its own inbox, and nothing else; the broker's own
// token still resolves to the broker.
func TestTheTaskReaderReadsTaskCredentialEndsAlone(t *testing.T) {
	t.Parallel()
	_, others := connectEveryRenderedPrincipal(t)
	var reader *scheduledReportsPrincipal
	for i := range others {
		if others[i].name == "broker-taskends" {
			reader = &others[i]
		}
	}
	if reader == nil {
		t.Fatal("the render carries no task reader")
	}
	checkPublish(t, reader.nc, reader.v, map[string]bool{
		"_INBOX.broker-taskends.x":      false,
		lib.TaskCredentialEndSubject:    true,
		lib.SessionTurnEndSubject:       true,
		lib.ScheduleAskPrefix + "pod-a": true,
		"_INBOX.broker.x":               true,
		"a2a.tasks.t.x.in":              true,
	})
	for _, subject := range []string{lib.SessionTurnEndSubject, lib.ScheduleReplyWildcard, "_INBOX.broker.>", "credential.>", "a2a.>", ">"} {
		if !subscribeRefused(t, reader.nc, reader.v, subject) {
			t.Errorf("the task reader may subscribe to %s", subject)
		}
	}
	for _, subject := range []string{lib.TaskCredentialEndSubject, "_INBOX.broker-taskends.>"} {
		if subscribeRefused(t, reader.nc, reader.v, subject) {
			t.Errorf("the task reader may not subscribe to %s", subject)
		}
	}
}
