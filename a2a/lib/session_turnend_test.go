package lib

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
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

// A granted publish returns nil once the server has answered the round trip
// behind it; with the server gone it is an error, and nothing waits in the
// reconnect buffer.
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

// turnEndBusUsers is a bus with a "gateway" user refused the publish on each
// of deny, and a "watcher" user refused nothing.
func turnEndBusUsers(deny ...string) []*natsserver.User {
	return []*natsserver.User{
		{Username: "gateway", Password: "gw", Permissions: &natsserver.Permissions{
			Publish: &natsserver.SubjectPermission{Deny: deny},
		}},
		{Username: "watcher", Password: "w"},
	}
}

// turnEndBus starts that bus, connects a Client as the gateway user, and
// returns a channel of what the watcher hears on SessionTurnEndSubject, and
// a func that reloads the bus with nothing refused.
func turnEndBus(t *testing.T, deny ...string) (*Client, chan []byte, func()) {
	t.Helper()
	var opts *natsserver.Options
	s := runJetStreamServer(t, -1, t.TempDir(), func(o *natsserver.Options) {
		o.Users = turnEndBusUsers(deny...)
		opts = o
	})
	grant := func() {
		t.Helper()
		granted := opts.Clone()
		granted.Users = turnEndBusUsers()
		if err := s.ReloadOptions(granted); err != nil {
			t.Fatalf("ReloadOptions: %v", err)
		}
	}
	c, err := Connect(testCtx(t), clientURL(s), WithName("turnend-refused"),
		WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))), WithNATSOptions(nats.UserInfo("gateway", "gw")))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	t.Cleanup(c.Close)
	w, err := nats.Connect(clientURL(s), nats.UserInfo("watcher", "w"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(w.Close)
	heard := make(chan []byte, 256)
	if _, err := w.Subscribe(SessionTurnEndSubject, func(m *nats.Msg) { heard <- m.Data }); err != nil {
		t.Fatal(err)
	}
	if err := w.Flush(); err != nil {
		t.Fatal(err)
	}
	return c, heard, grant
}

// A publish the bus refuses is an error that names the subject, and an
// error for every one of several publishers at once; once the bus grants
// the subject to the same connection, the earlier refusals fail nothing.
func TestPublishSessionTurnEndRefusedByTheBusIsAnError(t *testing.T) {
	t.Parallel()
	c, heard, grant := turnEndBus(t, SessionTurnEndSubject)

	for name, err := range map[string]error{
		"turn end":  c.PublishSessionTurnEnd("jti-refused", time.Unix(1700000000, 0)),
		"heartbeat": c.PublishSessionTurnEndHeartbeat("gateway-0", 1, time.Unix(1700000001, 0)),
	} {
		if !errors.Is(err, nats.ErrPermissionViolation) {
			t.Fatalf("%s: a refused publish returned %v", name, err)
		}
		if msg := err.Error(); !strings.Contains(msg, turnEndRefusedText) {
			t.Fatalf("%s: %q does not say the bus refused the subject", name, msg)
		}
	}

	const publishers = 8
	errs := make([]error, 2*publishers)
	var wg sync.WaitGroup
	for i := range errs {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if i%2 == 0 {
				errs[i] = c.PublishSessionTurnEnd("jti-concurrent", time.Unix(1700000000, 0))
			} else {
				errs[i] = c.PublishSessionTurnEndHeartbeat("gateway-0", 1, time.Unix(1700000001, 0))
			}
		}()
	}
	wg.Wait()
	for i, err := range errs {
		if err == nil {
			t.Fatalf("concurrent publisher %d: a refused publish returned nil", i)
		}
	}
	select {
	case got := <-heard:
		t.Fatalf("a refused publish was delivered: %s", got)
	case <-time.After(200 * time.Millisecond):
	}

	grant()
	if err := c.PublishSessionTurnEnd("jti-granted", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("after the grant: %v", err)
	}
	select {
	case got := <-heard:
		if string(got) != `{"jti":"jti-granted","exp":1700000000}` {
			t.Fatalf("heard %s", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the granted publish was not delivered")
	}
}

// refuseOther keeps the bus refusing publishes on subject for the
// connection until the returned func is called, which also waits for the
// last refusal to arrive.
func refuseOther(t *testing.T, nc *nats.Conn, subject string) func() {
	t.Helper()
	stop := make(chan struct{})
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			select {
			case <-stop:
				return
			default:
				_ = nc.Publish(subject, nil)
				_ = nc.Flush()
			}
		}
	}()
	return func() {
		t.Helper()
		close(stop)
		<-done
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}
}

const (
	turnEndRefusedText     = "the bus refused the publish on " + SessionTurnEndSubject
	turnEndUnconfirmedText = "the publish on " + SessionTurnEndSubject + " could not be confirmed in 3 attempts"
)

// A refusal on another subject of the same connection is not this
// publish's. One already on the connection changes nothing: one publish,
// nil. While they keep arriving a granted publish is repeated, at most
// three times, and is nil or unconfirmed, never refused.
func TestPublishSessionTurnEndIgnoresARefusalOnAnotherSubject(t *testing.T) {
	t.Parallel()
	const other = "other.refused"
	c, heard, _ := turnEndBus(t, other)
	nc, _ := c.conn()

	if err := nc.Publish(other, nil); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(nc.LastError(), nats.ErrPermissionViolation) {
		t.Fatalf("the other subject was not refused: %v", nc.LastError())
	}
	if err := c.PublishSessionTurnEnd("jti-1", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("with an older refusal on %s: %v", other, err)
	}

	stop := refuseOther(t, nc, other)
	const publishes = 50
	for i := 0; i < publishes; i++ {
		err := c.PublishSessionTurnEndHeartbeat("gateway-0", 1, time.Unix(1700000001, 0))
		if err != nil && (!strings.Contains(err.Error(), turnEndUnconfirmedText) || !strings.Contains(err.Error(), other)) {
			t.Fatalf("with refusals arriving on %s: %v", other, err)
		}
	}
	stop()
	if err := c.PublishSessionTurnEnd("jti-last", time.Unix(1700000000, 0)); err != nil {
		t.Fatalf("once the refusals stopped: %v", err)
	}

	var ends []string
	beats := 0
	for len(ends) < 2 {
		select {
		case got := <-heard:
			if rec, err := ParseSessionTurnEndRecord(got); err != nil {
				t.Fatal(err)
			} else if rec.End != nil {
				ends = append(ends, rec.End.JTI)
			} else {
				beats++
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("heard turn ends %v and %d heartbeats", ends, beats)
		}
	}
	if ends[0] != "jti-1" || ends[1] != "jti-last" {
		t.Fatalf("turn ends %v, want each quiet publish once", ends)
	}
	if beats < publishes || beats > 3*publishes {
		t.Fatalf("%d heartbeats delivered for %d publishes of at most 3 attempts", beats, publishes)
	}
}

// A refused publish is an error though other refusals keep replacing it as
// the connection's last error: refused when its own is still the last,
// unconfirmed when it is not, never nil.
func TestPublishSessionTurnEndRefusedBesideOtherRefusalsIsNeverNil(t *testing.T) {
	t.Parallel()
	const other = "other.refused"
	c, heard, _ := turnEndBus(t, SessionTurnEndSubject, other)
	nc, _ := c.conn()
	stop := refuseOther(t, nc, other)
	const publishes = 300
	for i := 0; i < publishes; i++ {
		err := c.PublishSessionTurnEnd("jti-refused", time.Unix(1700000000, 0))
		if err == nil {
			t.Fatalf("publish %d: a refused publish returned nil", i)
		}
		if msg := err.Error(); !strings.Contains(msg, turnEndRefusedText) && !strings.Contains(msg, turnEndUnconfirmedText) {
			t.Fatalf("publish %d: %v", i, err)
		}
	}
	stop()
	select {
	case got := <-heard:
		t.Fatalf("a refused publish was delivered: %s", got)
	case <-time.After(200 * time.Millisecond):
	}
}
