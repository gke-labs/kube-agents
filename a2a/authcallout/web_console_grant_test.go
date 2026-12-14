package authcallout

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// TestTheWebConsoleAsksAndReadsNothingElse measures the web console server's
// principal (#9208) on the shipped nats.conf and the fullest rendered map,
// against a real server:
//   - the callout mints it into CONSOLE, and a console turn it publishes on
//     chat.console.<token>.in reaches the gateway's console adapter;
//   - a read request it publishes on a2a.console.read.<op> reaches no
//     principal that reads a2a.> (the browser credentials, console-mcp),
//     because the request carries a person's login token;
//   - it may not subscribe a2a.>, nor touch the JetStream API.
func TestTheWebConsoleAsksAndReadsNothingElse(t *testing.T) {
	h, others := connectEveryRenderedPrincipalWith(t, onTheNamedBinary())
	var console *scheduledReportsPrincipal
	for i := range others {
		if others[i].name == "web-console" {
			console = &others[i]
		}
	}
	if console == nil {
		t.Fatal("the render carries no web-console principal")
	}

	// The gateway's console adapter subscribes the inbound door.
	gw, gv := connectStatic(t, h, "gateway", renderedGatewayPassword)
	turns, err := gw.SubscribeSync("chat.console.*.in")
	if err != nil {
		t.Fatal(err)
	}
	if err := gw.Flush(); err != nil {
		t.Fatal(err)
	}
	// Every principal that reads a2a.> listens for a read request.
	leaked := make(chan string, 16)
	for _, o := range others {
		if o.name == "web" || o.name == "console-mcp" || o.name == "console" {
			name := o.name
			if _, err := o.nc.Subscribe("a2a.>", func(m *nats.Msg) {
				if strings.HasPrefix(m.Subject, "a2a.console.read.") {
					leaked <- name + " " + m.Subject
				}
			}); err != nil {
				t.Fatal(err)
			}
			if err := o.nc.Flush(); err != nil {
				t.Fatal(err)
			}
		}
	}

	if err := console.nc.Publish("chat.console.tok123.in", []byte(`{"text":"hi"}`)); err != nil {
		t.Fatal(err)
	}
	if err := console.nc.Publish("a2a.console.read.conversations", []byte(`{"token":"redacted"}`)); err != nil {
		t.Fatal(err)
	}
	if err := console.nc.Flush(); err != nil {
		t.Fatal(err)
	}
	m, err := turns.NextMsg(10 * time.Second)
	if err != nil {
		t.Fatalf("the console's turn did not reach the gateway's console adapter: %v", err)
	}
	if m.Subject != "chat.console.tok123.in" {
		t.Fatalf("the gateway got %q", m.Subject)
	}
	select {
	case got := <-leaked:
		t.Fatalf("a read request reached an a2a.> reader: %s", got)
	case err := <-console.v:
		t.Fatalf("the console's own publishes were refused: %v", err)
	case err := <-gv:
		t.Fatalf("the gateway's subscription was refused: %v", err)
	case <-time.After(time.Second):
	}

	// Outside its grants: a bus read and the JetStream API.
	if _, err := console.nc.Subscribe("a2a.>", func(*nats.Msg) {}); err != nil {
		t.Fatal(err)
	}
	_ = console.nc.Flush()
	select {
	case err := <-console.v:
		if !strings.Contains(err.Error(), "Subscription") {
			t.Fatalf("want the a2a.> subscription refused, got %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the web console's a2a.> subscription was not refused")
	}
	if err := console.nc.Publish("$JS.API.INFO", nil); err != nil {
		t.Fatal(err)
	}
	_ = console.nc.Flush()
	select {
	case err := <-console.v:
		if !strings.Contains(err.Error(), "Publish") {
			t.Fatalf("want the JetStream API publish refused, got %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the web console's JetStream API publish was not refused")
	}
}
