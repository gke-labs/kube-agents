package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// fakeIncidentBridge answers the incident route on the rig's bus as the
// bridge does, refusing the writes refuse says to, and records them.
type fakeIncidentBridge struct {
	mu     sync.Mutex
	keeps  []lib.IncidentKeep
	refuse func(n int) bool
	// refusal is the error text of a refused write; empty is session-kv's
	// busy answer.
	refusal string
	// rowKept marks the refusal of the nth write as a kept row, as a
	// bridge that has the field does.
	rowKept func(n int) bool
	// okMarked answers the nth write as kept, with the mark set all the
	// same: an answer no bridge gives, which the gateway reads as kept.
	okMarked func(n int) bool
}

func (f *fakeIncidentBridge) answer(m *nats.Msg) {
	var k lib.IncidentKeep
	_ = json.Unmarshal(m.Data, &k)
	f.mu.Lock()
	f.keeps = append(f.keeps, k)
	n := len(f.keeps)
	f.mu.Unlock()
	r := lib.IncidentKeepResult{OK: true}
	if f.refuse != nil && f.refuse(n) {
		r = lib.IncidentKeepResult{Error: "session-kv answered HTTP 503: busy"}
		if f.refusal != "" {
			r.Error = f.refusal
		}
	}
	if f.rowKept != nil && f.rowKept(n) {
		r = lib.IncidentKeepResult{Error: "thread t0 in C0HOME holds another writer's report, which was kept", RowKept: true}
	}
	if f.okMarked != nil && f.okMarked(n) {
		r = lib.IncidentKeepResult{OK: true, RowKept: true}
	}
	data, _ := json.Marshal(r)
	_ = m.Respond(data)
}

func (f *fakeIncidentBridge) all() []lib.IncidentKeep {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]lib.IncidentKeep(nil), f.keeps...)
}

// busIncidentRig is a thread rig whose incident writer is the gateway's own,
// over the bus.
func busIncidentRig(t *testing.T) (*rig, *threadedReporter) {
	t.Helper()
	r, home, _, _ := threadRig(t)
	r.g.reportIncidents = busIncidentWriter{client: r.client}
	return r, home
}

// TestEveryScheduledPostAsksTheBridgeToKeepIt: each post sends one incident
// write on the route, with its platform, channel, thread and stored report;
// a write the bridge could not store is logged and the post stands.
func TestEveryScheduledPostAsksTheBridgeToKeepIt(t *testing.T) {
	t.Parallel()
	r, _ := busIncidentRig(t)
	bridge := &fakeIncidentBridge{refuse: func(n int) bool { return n == 2 }}
	nc, err := connectTest(r.url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	if _, err := nc.Subscribe(lib.IncidentSubject, bridge.answer); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	first := deliverRun(t, r, r.g, "task-00000000000000c1", "One finding.")
	second := deliverRun(t, r, r.g, "task-00000000000000c2", "Two findings.")
	if first.Status != scheduledPosted || second.Status != scheduledPosted {
		t.Fatalf("records = %+v / %+v, want both posted though the second's keep failed", first, second)
	}
	want := []lib.IncidentKeep{
		{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "t1", Report: "One finding."},
		{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "t1", Report: "Two findings."},
	}
	if got := bridge.all(); len(got) != 2 || got[0] != want[0] || got[1] != want[1] {
		t.Fatalf("incident writes = %+v, want %+v", got, want)
	}
}

// TestAKeptRowIsItsOwnErrorOnlyWhenTheBridgeMarksIt: the bridge's answer
// that the thread holds another writer's row is errIncidentRowKept when the
// answer marks it, and a plain error when it says so in its text alone, as a
// bridge from before the field does.
func TestAKeptRowIsItsOwnErrorOnlyWhenTheBridgeMarksIt(t *testing.T) {
	t.Parallel()
	r, _ := busIncidentRig(t)
	const olderBridgeText = "thread t0 in C0HOME holds another writer's report, which was kept"
	bridge := &fakeIncidentBridge{rowKept: func(n int) bool { return n == 1 }, refuse: func(n int) bool { return n == 2 }, refusal: olderBridgeText,
		okMarked: func(n int) bool { return n == 3 }}
	nc, err := connectTest(r.url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	if _, err := nc.Subscribe(lib.IncidentSubject, bridge.answer); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	keep := func() error {
		return r.g.reportIncidents.keepReportIncident(context.Background(), lib.NotifyPlatformSlack, "C0HOME", "t0", "A report.", lib.IncidentSourceAlert)
	}
	if err := keep(); !errors.Is(err, errIncidentRowKept) || !strings.Contains(err.Error(), olderBridgeText) {
		t.Fatalf("err = %v, want the marked answer as errIncidentRowKept, with the bridge's text", err)
	}
	if err := keep(); err == nil || errors.Is(err, errIncidentRowKept) || !strings.Contains(err.Error(), olderBridgeText) {
		t.Fatalf("err = %v, want the unmarked answer as a plain error with its text", err)
	}
	// The mark counts only on a refusal: a kept report is kept.
	if err := keep(); err != nil {
		t.Fatalf("err = %v, want none for an answer that is ok", err)
	}
}

// TestAScheduledPostStandsWithNoBridgeToKeepIt: with nothing answering the
// route, the write fails at once, and the post is recorded posted.
func TestAScheduledPostStandsWithNoBridgeToKeepIt(t *testing.T) {
	t.Parallel()
	r, home := busIncidentRig(t)
	start := time.Now()
	rep := deliverRun(t, r, r.g, "task-00000000000000c3", "One finding.")
	if rep.Status != scheduledPosted || len(home.all()) != 1 {
		t.Fatalf("record = %+v, posts %+v", rep, home.all())
	}
	if waited := time.Since(start); waited > incidentKeepTimeout+2*time.Second {
		t.Fatalf("the post took %s; the keep's bound is %s", waited, incidentKeepTimeout)
	}
}

// TestAGatewayWithABusKeepsReportsOverTheIncidentRoute: a gateway built with
// a bus client writes its posted reports' incidents over the bus, with no
// test wiring it by hand.
func TestAGatewayWithABusKeepsReportsOverTheIncidentRoute(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	if _, ok := r.g.reportIncidents.(busIncidentWriter); !ok {
		t.Fatalf("incident writer = %T, want the bus writer", r.g.reportIncidents)
	}
}
