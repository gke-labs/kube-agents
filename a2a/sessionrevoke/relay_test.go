package sessionrevoke

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// relayFixture is a server, the relay's connection and a gateway connection.
func relayFixture(t *testing.T, timeout time.Duration) (*ScheduleRelay, *nats.Conn) {
	t.Helper()
	s := startServer(t, -1)
	t.Cleanup(s.Shutdown)
	rc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(rc.Close)
	gw, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(gw.Close)
	return NewScheduleRelay(func() *nats.Conn { return rc }, timeout), gw
}

func TestTheRelayAsksOnThePodsSubjectAndTakesTheAnswer(t *testing.T) {
	relay, gw := relayFixture(t, 2*time.Second)
	var subject, reply atomic.Value
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		subject.Store(m.Subject)
		reply.Store(m.Reply)
		_ = m.Respond([]byte(`{"code":"ok","text":"done"}`))
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	got, err := relay.Ask(context.Background(), "chat-otter-0001", []byte(`{"credential":"c","action":"list"}`))
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != `{"code":"ok","text":"done"}` {
		t.Fatalf("answer %s", got)
	}
	if subject.Load() != "credential.schedule.ask.chat-otter-0001" {
		t.Fatalf("asked on %v", subject.Load())
	}
	if r, _ := reply.Load().(string); !lib.ValidScheduleReplySubject(r) {
		t.Fatalf("reply subject %q isn't one in the schedule reply namespace", r)
	}
}

func TestEachAskHasAReplySubjectOfItsOwn(t *testing.T) {
	relay, gw := relayFixture(t, 2*time.Second)
	replies := make(chan string, 2)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		replies <- m.Reply
		_ = m.Respond([]byte(`{"code":"ok","text":""}`))
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	for i := 0; i < 2; i++ {
		if _, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); err != nil {
			t.Fatal(err)
		}
	}
	a, b := <-replies, <-replies
	if a == b {
		t.Fatalf("two asks shared the reply subject %q", a)
	}
}

func TestTheRelayGivesUpWithoutAnAnswer(t *testing.T) {
	relay, _ := relayFixture(t, 200*time.Millisecond)
	if _, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("err = %v, want no answer", err)
	}
}

// A late answer, sent after the ask gave up, and a second answer to an ask
// already answered, are read as nobody's: the next ask gets its own answer.
// The order is held by the test, not by sleeps: the late answer is sent
// only once the first ask has given up, and the third ask goes out only
// once the duplicate is on the wire.
func TestALateOrDuplicateAnswerIsNotTheNextAsks(t *testing.T) {
	relay, gw := relayFixture(t, time.Second)
	var n atomic.Int32
	firstReply := make(chan string, 1)
	duplicated := make(chan struct{})
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		switch n.Add(1) {
		case 1:
			// Not answered now: the test answers it late, below.
			firstReply <- m.Reply
		case 2:
			// Answers twice.
			_ = m.Respond([]byte(`{"code":"ok","text":"first"}`))
			_ = m.Respond([]byte(`{"code":"ok","text":"second"}`))
			close(duplicated)
		default:
			_ = m.Respond([]byte(`{"code":"ok","text":"third"}`))
		}
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	if _, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("first ask: %v, want no answer", err)
	}
	// The first ask has given up: its answer now is late.
	_ = gw.Publish(<-firstReply, []byte(`{"code":"ok","text":"late"}`))
	_ = gw.Flush()
	got, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`))
	if err != nil || !strings.Contains(string(got), "first") {
		t.Fatalf("second ask got %s, %v; want its own first answer", got, err)
	}
	<-duplicated
	_ = gw.Flush()
	got, err = relay.Ask(context.Background(), "pod-a", []byte(`{}`))
	if err != nil || !strings.Contains(string(got), "third") {
		t.Fatalf("third ask got %s, %v; want its own answer, not a late or second one", got, err)
	}
}

// An answer on another reply subject, even one in the namespace, isn't this
// ask's.
func TestAnAnswerOnAnotherSubjectIsNotTaken(t *testing.T) {
	relay, gw := relayFixture(t, 300*time.Millisecond)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		_ = gw.Publish(lib.ScheduleReplySubject("someone-else"), []byte(`{"code":"ok","text":"not yours"}`))
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	if got, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("got %s, %v; want no answer", got, err)
	}
}

func TestTheRelayRefusesABadPodName(t *testing.T) {
	relay, _ := relayFixture(t, time.Second)
	for _, pod := range []string{"", "a.b", "*", ">", "a b"} {
		if _, err := relay.Ask(context.Background(), pod, []byte(`{}`)); !errors.Is(err, errScheduleBadPod) {
			t.Errorf("pod %q: err = %v, want a bad pod", pod, err)
		}
	}
}

func TestTheRelayAssumesNothingWithoutAConnection(t *testing.T) {
	relay := NewScheduleRelay(func() *nats.Conn { return nil }, time.Second)
	if _, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNotConnected) {
		t.Fatalf("err = %v, want not connected", err)
	}
}

func TestTheScheduleEndpointRelaysAndRefuses(t *testing.T) {
	relay, gw := relayFixture(t, time.Second)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		_ = m.Respond([]byte(`{"code":"refused","text":"no"}`))
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	h := HandlerWithRelay(NewSet(0, nil), relay)
	for _, c := range []struct {
		method, body string
		status       int
		contains     string
	}{
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"c","action":"run"}}`, 200, `"refused"`},
		{http.MethodGet, ``, 405, "POST only"},
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"","action":"run"}}`, 400, "credential"},
		{http.MethodPost, `{"ask":{"credential":"c","action":"run"}}`, 400, "pod"},
		{http.MethodPost, `{"pod":"a.b","ask":{"credential":"c","action":"run"}}`, 503, "subject token"},
		// Unknown fields, in the ask or around it, and trailing data are
		// the caller's malformed request, not relayed.
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"c","action":"list","extra":1}}`, 400, "unknown field"},
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"c","action":"list"},"extra":1}`, 400, "nothing else"},
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"c","action":"list"}} {}`, 400, "after its one value"},
		{http.MethodPost, `{"pod":"pod-a"}`, 400, "a pod and an ask"},
		{http.MethodPost, `{"pod":"pod-a","ask":{"credential":"c","action":"list","arguments":{"n":NaN}}}`, 400, ""},
	} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(c.method, "/schedule", strings.NewReader(c.body)))
		if rec.Code != c.status || !strings.Contains(rec.Body.String(), c.contains) {
			t.Errorf("%s %s: %d %s; want %d containing %q", c.method, c.body, rec.Code, rec.Body.String(), c.status, c.contains)
		}
	}
	rec := httptest.NewRecorder()
	HandlerWithRelay(NewSet(0, nil), nil).ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/schedule", strings.NewReader(`{}`)))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("no relay: %d, want 503", rec.Code)
	}
}

// No gateway subscribed: the server's no-responders status on the reply
// subject, and an empty answer from a gateway, are no answer, never an empty
// one handed to the broker as the gateway's.
func TestNoRespondersAndAnEmptyAnswerAreNoAnswer(t *testing.T) {
	relay, _ := relayFixture(t, 5*time.Second)
	start := time.Now()
	if _, err := relay.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("no gateway: err = %v, want no answer", err)
	}
	if time.Since(start) > 4*time.Second {
		t.Log("the server sent no no-responders status; the ask waited out its timeout")
	}

	relay2, gw := relayFixture(t, 2*time.Second)
	if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) { _ = m.Respond(nil) }); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	if _, err := relay2.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("an empty answer: err = %v, want no answer", err)
	}

	relay3, gw3 := relayFixture(t, 2*time.Second)
	if _, err := gw3.Subscribe(lib.ScheduleAskWildcard, func(m *nats.Msg) {
		r := nats.NewMsg(m.Reply)
		r.Header.Set("Status", "503")
		r.Data = []byte(`{"code":"ok"}`)
		_ = gw3.PublishMsg(r)
	}); err != nil {
		t.Fatal(err)
	}
	_ = gw3.Flush()
	if _, err := relay3.Ask(context.Background(), "pod-a", []byte(`{}`)); !errors.Is(err, errScheduleNoAnswer) {
		t.Fatalf("a status reply: err = %v, want no answer", err)
	}
}
