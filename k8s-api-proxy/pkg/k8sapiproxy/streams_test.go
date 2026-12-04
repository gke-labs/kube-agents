package k8sapiproxy

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

// streamEndWait bounds how long a test waits for a closed stream's handler to return.
const streamEndWait = 5 * time.Second

func isLimitedCaller(c *CallerIdentity) bool { return c.Username == limitedCaller }

// eventsFor is every audit event recorded for caller.
func eventsFor(sink *recordingSink, caller string) []AuditEvent {
	sink.mu.Lock()
	defer sink.mu.Unlock()
	var out []AuditEvent
	for _, ev := range sink.events {
		if ev.Caller != nil && ev.Caller.Username == caller {
			out = append(out, ev)
		}
	}
	return out
}

// Close ends the matching caller's watch and log follow, leaves another caller's open, and
// the ended ones say why in their audit events. A request that is not long-running is never
// tracked, so Close does not end it.
func TestStreamsCloseEndsTheMatchingCallersLongRunningRequests(t *testing.T) {
	streams := NewStreams()
	h, _, up, sink := newLimitedHandler(t, Config{Streams: streams})

	watch := up.hold(context.Background(), h, limitedCaller, limitWatchPath)
	logs := up.hold(context.Background(), h, limitedCaller, limitLogPath)
	list := up.hold(context.Background(), h, limitedCaller, limitPodsPath)
	other := up.hold(context.Background(), h, unlimitedCaller, limitWatchPath)
	if got := streams.Len(); got != 3 {
		t.Fatalf("%d streams tracked, want 3: two of the limited caller's and one of the other's, and no list", got)
	}

	if got := streams.Close(isLimitedCaller); got != 2 {
		t.Errorf("Close ended %d streams, want 2", got)
	}
	for name, done := range map[string]<-chan *httptest.ResponseRecorder{"watch": watch, "log follow": logs} {
		select {
		case <-done:
		case <-time.After(streamEndWait):
			t.Fatalf("the limited caller's %s is still open after Close", name)
		}
	}
	select {
	case <-other:
		t.Fatal("another caller's watch ended on a Close that did not match it")
	case <-list:
		t.Fatal("a list request ended on Close; it is not long-running and is not tracked")
	default:
	}
	if got := streams.Len(); got != 1 {
		t.Errorf("%d streams tracked after Close, want the other caller's 1", got)
	}
	closed := 0
	for _, ev := range eventsFor(sink, limitedCaller) {
		if errors.Is(ev.Err, ErrStreamClosed) {
			closed++
		}
	}
	if closed != 2 {
		t.Errorf("%d of the limited caller's audit events carry ErrStreamClosed, want 2", closed)
	}

	// A watch opened after Close is admitted and tracked as any other. Opened before the
	// release, which ends every held request, including any opened after it.
	again := up.hold(context.Background(), h, limitedCaller, limitWatchPath)
	if got := streams.Len(); got != 2 {
		t.Errorf("%d streams tracked with a new watch open, want 2", got)
	}

	up.release()
	<-other
	<-list
	<-again
	if got := streams.Len(); got != 0 {
		t.Errorf("%d streams tracked after every request ended, want 0", got)
	}
	for _, ev := range eventsFor(sink, unlimitedCaller) {
		if errors.Is(ev.Err, ErrStreamClosed) {
			t.Error("the other caller's watch, which ended by itself, is audited as closed")
		}
	}
}

// Close ends an upgraded connection: the handler, which the reverse proxy keeps in the copy
// for as long as the session lasts, returns while the caller still holds its end open.
func TestStreamsCloseEndsAnUpgradedConnection(t *testing.T) {
	backendRead, backendWrite := io.Pipe()
	t.Cleanup(func() { _ = backendWrite.Close() })
	upstream := transportFunc(func(_ context.Context, _ string, req *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode: http.StatusSwitchingProtocols,
			ProtoMajor: 1,
			ProtoMinor: 1,
			Header:     http.Header{"Upgrade": {"SPDY/3.1"}, "Connection": {"Upgrade"}},
			// The backend sends nothing, so the session lasts until something closes it.
			// Closing it ends the read, as closing a real upstream connection does.
			Body:    closingUpgradedStream{upgradedStream: upgradedStream{Reader: backendRead, Writer: io.Discard}, close: backendRead.Close},
			Request: req,
		}, nil
	})
	streams := NewStreams()
	h, _ := newTestHandler(t, Config{
		Authenticator: headerAuthenticator{},
		Upstream:      upstream,
		Audit:         &recordingSink{},
		Policy:        Policy{Mode: ModeReadWrite, AllowUpgradeSubresources: true},
		Streams:       streams,
	})
	req := callerRequest(context.Background(), limitedCaller, http.MethodPost, limitExecPath)
	req.Header.Set("Upgrade", "SPDY/3.1")
	req.Header.Set("Connection", "Upgrade")

	proxySide, callerSide := net.Pipe()
	t.Cleanup(func() { _ = callerSide.Close(); _ = proxySide.Close() })
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.ServeHTTP(&hijackableRecorder{ResponseRecorder: httptest.NewRecorder(), conn: proxySide}, req)
	}()
	resp, err := http.ReadResponse(bufio.NewReader(callerSide), nil)
	if err != nil || resp.StatusCode != http.StatusSwitchingProtocols {
		t.Fatalf("the caller read (%v, %v), want a 101", resp, err)
	}
	if got := streams.Close(func(c *CallerIdentity) bool { return c.Username == unlimitedCaller }); got != 0 {
		t.Errorf("a Close matching another caller ended %d streams, want 0", got)
	}
	if got := streams.Close(isLimitedCaller); got != 1 {
		t.Fatalf("Close ended %d streams, want the exec session's 1", got)
	}
	select {
	case <-done:
	case <-time.After(streamEndWait):
		t.Fatal("the upgraded connection is still being served after Close")
	}
	if got := streams.Len(); got != 0 {
		t.Errorf("%d streams tracked after the session ended, want 0", got)
	}
}

// closingUpgradedStream is an upgraded backend connection whose Close ends its reads, as a
// network connection's does; upgradedStream's Close does nothing.
type closingUpgradedStream struct {
	upgradedStream
	close func() error
}

func (c closingUpgradedStream) Close() error { return c.close() }

// Without a Streams the handler tracks nothing and behaves as before; a nil Streams answers
// every method.
func TestNilStreams(t *testing.T) {
	var streams *Streams
	if streams.Len() != 0 || streams.Close(isLimitedCaller) != 0 {
		t.Error("a nil Streams reports a stream")
	}
	ctx, untrack := streams.track(context.Background(), &CallerIdentity{Username: limitedCaller})
	untrack()
	if ctx.Err() != nil {
		t.Error("a nil Streams canceled the request's context")
	}
	if NewStreams().Close(nil) != 0 {
		t.Error("Close with no match func ended a stream")
	}

	h, _, up, _ := newLimitedHandler(t, Config{})
	held := up.hold(context.Background(), h, limitedCaller, limitWatchPath)
	up.release()
	if rec := <-held; rec.Code != http.StatusOK {
		t.Errorf("a watch without Streams: code = %d, want 200", rec.Code)
	}
}

// Close hands match a copy: what match does to it reaches neither the tracked stream nor a
// later match.
func TestStreamsCloseHandsMatchACopy(t *testing.T) {
	streams := NewStreams()
	_, untrack := streams.track(context.Background(), &CallerIdentity{Username: limitedCaller, Groups: []string{"g"}})
	defer untrack()
	streams.Close(func(c *CallerIdentity) bool {
		c.Username, c.Groups[0] = "someone-else", "changed"
		return false
	})
	seen := ""
	streams.Close(func(c *CallerIdentity) bool {
		seen = c.Username + "/" + c.Groups[0]
		return false
	})
	if seen != limitedCaller+"/g" {
		t.Errorf("the second match saw %q, want the caller as tracked", seen)
	}
}

// Register serves an embedder's collector from the proxy's registry, refuses a second
// registration of it, and a nil Metrics registers nothing.
func TestMetricsRegister(t *testing.T) {
	m := NewMetrics()
	gauge := prometheus.NewGauge(prometheus.GaugeOpts{Name: "embedder_gate_generation", Help: "test"})
	gauge.Set(3)
	if err := m.Register(gauge); err != nil {
		t.Fatalf("Register: %v", err)
	}
	if !strings.Contains(scrapeMetricsText(t, m), "embedder_gate_generation 3\n") {
		t.Error("the registered gauge is not served")
	}
	if err := m.Register(gauge); err == nil {
		t.Error("a second Register of the same collector succeeded")
	}
	var none *Metrics
	if err := none.Register(gauge); err != nil {
		t.Errorf("Register on a nil Metrics: %v", err)
	}
}
