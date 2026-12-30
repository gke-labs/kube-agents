package lib

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A message is exactly a task end or a heartbeat; anything else, including
// a mix of the two or an extra key, is malformed.
func TestParseTaskCredentialEndRecordIsExactlyOneShape(t *testing.T) {
	t.Parallel()
	rec, err := ParseTaskCredentialEndRecord([]byte(`{"jti":"ABC","exp":1700000000}`))
	if err != nil || rec.End == nil || rec.Heartbeat != nil || rec.End.JTI != "ABC" || rec.End.Exp != 1700000000 {
		t.Fatalf("task end: %+v, %v", rec, err)
	}
	rec, err = ParseTaskCredentialEndRecord([]byte(`{"heartbeat":1700000000,"source":"dispatcher-0","term":1765000000123456789}`))
	if err != nil || rec.Heartbeat == nil || rec.End != nil || rec.Heartbeat.Source != "dispatcher-0" || rec.Heartbeat.Term != 1765000000123456789 {
		t.Fatalf("heartbeat: %+v, %v", rec, err)
	}
	if got := rec.Heartbeat.Publisher(); got != "dispatcher-0/1765000000123456789" {
		t.Fatalf("publisher %q", got)
	}
	long := make([]byte, SessionTurnEndMaxJTI+1)
	for i := range long {
		long[i] = 'A'
	}
	for _, bad := range []string{
		`not json`,
		`null`,
		`{}`,
		`[]`,
		`{"jti":"","exp":1}`,
		`{"jti":"` + string(long) + `","exp":1}`,
		`{"jti":"a","exp":0}`,
		`{"jti":"a","exp":-1}`,
		`{"jti":"a"}`,
		`{"jti":"a","exp":1.5}`,
		`{"jti":1,"exp":1}`,
		`{"jti":"a","exp":1,"extra":1}`,
		`{"jti":"a","exp":1,"heartbeat":1}`,
		`{"jti":"a","exp":1,"heartbeat":1,"source":"s","term":1}`,
		`{"heartbeat":1}`,
		`{"heartbeat":1,"source":"s"}`,
		`{"heartbeat":1,"source":"s","term":1,"extra":1}`,
		`{"heartbeat":0,"source":"s","term":1}`,
		`{"heartbeat":1,"source":"","term":1}`,
		`{"heartbeat":1,"source":"s","term":-1}`,
		`{"heartbeat":"1","source":"s","term":1}`,
	} {
		if rec, err := ParseTaskCredentialEndRecord([]byte(bad)); err == nil {
			t.Errorf("%s parsed as %+v", bad, rec)
		}
	}
}

// The two subjects' records are told apart by subject alone: the shapes are
// the same, the errors name their own subject, and the session messages are
// what they were.
func TestCredentialEndErrorsNameTheirSubject(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		data, session, task string
	}{
		{`{"jti":"","exp":1}`, "session turn end: jti is empty or longer than 128 bytes", "task credential end: jti is empty or longer than 128 bytes"},
		{`{"jti":"a","exp":0}`, `session turn end for jti "a": exp 0 is not a Unix time`, `task credential end for jti "a": exp 0 is not a Unix time`},
		{`{"heartbeat":0,"source":"s","term":1}`, "session turn end heartbeat: 0 is not a Unix time", "task credential end heartbeat: 0 is not a Unix time"},
		{`{"a":1}`, "session turn end: keys [a] are neither a turn end's [exp jti] nor a heartbeat's [heartbeat source term]",
			"task credential end: keys [a] are neither a task end's [exp jti] nor a heartbeat's [heartbeat source term]"},
	} {
		if _, err := ParseSessionTurnEndRecord([]byte(c.data)); err == nil || err.Error() != c.session {
			t.Errorf("session %s: %v, want %q", c.data, err, c.session)
		}
		if _, err := ParseTaskCredentialEndRecord([]byte(c.data)); err == nil || err.Error() != c.task {
			t.Errorf("task %s: %v, want %q", c.data, err, c.task)
		}
	}
}

// The heartbeat on the wire is its three keys.
func TestTaskCredentialEndHeartbeatWireShape(t *testing.T) {
	t.Parallel()
	body, err := json.Marshal(TaskCredentialEndHeartbeat{At: 1700000000, Source: "dispatcher-0", Term: 3})
	if err != nil {
		t.Fatal(err)
	}
	if string(body) != `{"heartbeat":1700000000,"source":"dispatcher-0","term":3}` {
		t.Fatalf("heartbeat %s", body)
	}
}

// A publish goes on the task subject, never the session one, and returns
// nil only once the server has it.
func TestPublishTaskCredentialEndConfirmsDelivery(t *testing.T) {
	t.Parallel()
	s := runJetStreamServer(t, -1, t.TempDir(), nil)
	ctx := testCtx(t)
	c, err := Connect(ctx, clientURL(s), WithName("taskend-publish"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer c.Close()
	sub, err := nats.Connect(clientURL(s))
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Close()
	heard := make(chan *nats.Msg, 4)
	if _, err := sub.Subscribe("credential.>", func(m *nats.Msg) { heard <- m }); err != nil {
		t.Fatal(err)
	}
	if err := sub.Flush(); err != nil {
		t.Fatal(err)
	}
	if err := c.PublishTaskCredentialEnd("jti-1", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("connected: %v", err)
	}
	if err := c.PublishTaskCredentialEndHeartbeat("dispatcher-0", 9, time.Unix(1700000001, 0)); err != nil {
		t.Fatalf("heartbeat: %v", err)
	}
	for _, want := range []string{`{"jti":"jti-1","exp":1700000000}`, `{"heartbeat":1700000001,"source":"dispatcher-0","term":9}`} {
		select {
		case m := <-heard:
			if m.Subject != TaskCredentialEndSubject || string(m.Data) != want {
				t.Fatalf("heard %s on %s, want %s on %s", m.Data, m.Subject, want, TaskCredentialEndSubject)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("nothing heard for %s", want)
		}
	}
	if err := c.PublishTaskCredentialEnd("", time.Unix(1700000000, 0)); err == nil {
		t.Fatal("an end with no jti was published")
	}
	if err := c.PublishTaskCredentialEndHeartbeat("", 2, time.Now()); err == nil {
		t.Fatal("a heartbeat with no source was published")
	}
	s.Shutdown()
	s.WaitForShutdown()
	deadline := time.Now().Add(10 * time.Second)
	for {
		nc, _ := c.conn()
		if nc.Status() != nats.CONNECTED {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the client never noticed the server go")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := c.PublishTaskCredentialEnd("jti-2", time.Unix(1700000000, 0)); err == nil {
		t.Fatal("a publish with the server gone returned nil")
	}
}

// A task credential's end goes through the same confirmed publish as a
// session turn's (#10450): a publish the bus refuses is an error naming the
// task subject, and a refusal of the other subject is not this one's.
func TestPublishTaskCredentialEndRefusedByTheBusIsAnError(t *testing.T) {
	t.Parallel()
	c, _, grant := turnEndBus(t, TaskCredentialEndSubject)

	for name, err := range map[string]error{
		"end":       c.PublishTaskCredentialEnd("jti-refused", time.Unix(1700000000, 0)),
		"heartbeat": c.PublishTaskCredentialEndHeartbeat("dispatcher-0", 1, time.Unix(1700000001, 0)),
	} {
		if !errors.Is(err, nats.ErrPermissionViolation) {
			t.Fatalf("%s: a refused publish returned %v", name, err)
		}
		if msg := err.Error(); !strings.Contains(msg, "the bus refused the publish on "+TaskCredentialEndSubject) {
			t.Fatalf("%s: %q does not say the bus refused the task subject", name, msg)
		}
	}
	// The session subject is granted, so its publish is not taken for the
	// task subject's refusal.
	if err := c.PublishSessionTurnEnd("jti-session", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("a session turn end beside a refused task subject: %v", err)
	}
	grant()
	if err := c.PublishTaskCredentialEnd("jti-granted", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("after the grant: %v", err)
	}
}

func TestPublishTaskCredentialEndIgnoresARefusedSessionSubject(t *testing.T) {
	t.Parallel()
	c, _, _ := turnEndBus(t, SessionTurnEndSubject)
	if err := c.PublishSessionTurnEnd("jti-refused", time.Unix(1700000000, 0)); !errors.Is(err, nats.ErrPermissionViolation) {
		t.Fatalf("the session subject was not refused: %v", err)
	}
	if err := c.PublishTaskCredentialEnd("jti-1", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("with an older refusal on the session subject: %v", err)
	}
}
