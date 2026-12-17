package lib

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A message is exactly a turn end or a heartbeat; anything else, including
// a mix of the two or an extra key, is malformed.
func TestParseSessionTurnEndRecordIsExactlyOneShape(t *testing.T) {
	t.Parallel()
	rec, err := ParseSessionTurnEndRecord([]byte(`{"jti":"ABC","exp":1700000000}`))
	if err != nil || rec.End == nil || rec.Heartbeat != nil || rec.End.JTI != "ABC" || rec.End.Exp != 1700000000 {
		t.Fatalf("turn end: %+v, %v", rec, err)
	}
	rec, err = ParseSessionTurnEndRecord([]byte(`{"heartbeat":1700000000,"source":"gateway-0","term":7}`))
	if err != nil || rec.Heartbeat == nil || rec.End != nil || rec.Heartbeat.Source != "gateway-0" || rec.Heartbeat.Term != 7 {
		t.Fatalf("heartbeat: %+v, %v", rec, err)
	}
	if got := rec.Heartbeat.Publisher(); got != "gateway-0/7" {
		t.Fatalf("publisher %q", got)
	}
	for _, bad := range []string{
		`not json`,
		`null`,
		`{}`,
		`[]`,
		`{"jti":"","exp":1}`,
		`{"jti":"a","exp":0}`,
		`{"jti":"a"}`,
		`{"jti":"a","exp":1.5}`,
		`{"jti":"a","exp":1,"extra":1}`,
		`{"jti":"a","exp":1,"heartbeat":1}`,
		`{"jti":"a","exp":1,"heartbeat":1,"source":"s","term":1}`,
		`{"heartbeat":1}`,
		`{"heartbeat":1,"source":"s"}`,
		`{"heartbeat":0,"source":"s","term":1}`,
		`{"heartbeat":1,"source":"","term":1}`,
		`{"heartbeat":1,"source":"s","term":-1}`,
		`{"heartbeat":"1","source":"s","term":1}`,
	} {
		if rec, err := ParseSessionTurnEndRecord([]byte(bad)); err == nil {
			t.Errorf("%s parsed as %+v", bad, rec)
		}
	}
	if _, err := ParseSessionTurnEnd([]byte(`{"heartbeat":1,"source":"s","term":1}`)); err == nil {
		t.Error("ParseSessionTurnEnd took a heartbeat")
	}
}

// The heartbeat on the wire is its three keys.
func TestSessionTurnEndHeartbeatWireShape(t *testing.T) {
	t.Parallel()
	body, err := json.Marshal(SessionTurnEndHeartbeat{At: 1700000000, Source: "gateway-0", Term: 3})
	if err != nil {
		t.Fatal(err)
	}
	if string(body) != `{"heartbeat":1700000000,"source":"gateway-0","term":3}` {
		t.Fatalf("heartbeat %s", body)
	}
}

// A publish returns nil only once the server has the record; with the
// server gone it is an error, and nothing waits in the reconnect buffer.
func TestPublishSessionTurnEndConfirmsDelivery(t *testing.T) {
	t.Parallel()
	s := runJetStreamServer(t, -1, t.TempDir(), nil)
	ctx := testCtx(t)
	c, err := Connect(ctx, clientURL(s), WithName("turnend-publish"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer c.Close()
	sub, err := nats.Connect(clientURL(s))
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Close()
	heard := make(chan []byte, 4)
	if _, err := sub.Subscribe(SessionTurnEndSubject, func(m *nats.Msg) { heard <- m.Data }); err != nil {
		t.Fatal(err)
	}
	if err := sub.Flush(); err != nil {
		t.Fatal(err)
	}

	if err := c.PublishSessionTurnEnd("jti-1", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("connected: %v", err)
	}
	if err := c.PublishSessionTurnEndHeartbeat("gateway-0", 2, time.Unix(1700000001, 0)); err != nil {
		t.Fatalf("heartbeat: %v", err)
	}
	for _, want := range []string{`{"jti":"jti-1","exp":1700000000}`, `{"heartbeat":1700000001,"source":"gateway-0","term":2}`} {
		select {
		case got := <-heard:
			if string(got) != want {
				t.Fatalf("heard %s, want %s", got, want)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("nothing heard for %s", want)
		}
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
	if err := c.PublishSessionTurnEnd("jti-2", time.Unix(1700000000, 0)); err == nil {
		t.Fatal("a publish with the server gone returned nil")
	}
	if err := c.PublishSessionTurnEndHeartbeat("gateway-0", 2, time.Now()); err == nil {
		t.Fatal("a heartbeat with the server gone returned nil")
	}
	if err := c.PublishSessionTurnEndHeartbeat("", 2, time.Now()); err == nil {
		t.Fatal("a heartbeat with no source was published")
	}
}
