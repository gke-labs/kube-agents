package k8sapiproxy

import (
	"bufio"
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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
	sink := &recordingSink{}
	h, _ := newTestHandler(t, Config{
		Authenticator: headerAuthenticator{},
		Upstream:      upstream,
		Audit:         sink,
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
	// The reverse proxy ends an upgraded session without the abort panic, so only the
	// handler's own check can record it as canceled.
	evs := eventsFor(sink, limitedCaller)
	if len(evs) != 1 || evs[0].Outcome != OutcomeCanceled || !errors.Is(evs[0].Err, ErrStreamClosed) {
		t.Errorf("audit events %+v, want one canceled with ErrStreamClosed", evs)
	}
	if len(evs) == 1 && auditLevel(evs[0]) != slog.LevelInfo {
		t.Errorf("the closed session is logged at %v, want INFO", auditLevel(evs[0]))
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
	since, endPending := streams.begin()
	ctx, untrack, revoked := streams.track(context.Background(), &CallerIdentity{Username: limitedCaller}, since)
	untrack()
	endPending()
	if ctx.Err() != nil || revoked {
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
	_, untrack, _ := streams.track(context.Background(), &CallerIdentity{Username: limitedCaller, Groups: []string{"g"}}, 0)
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

// A Close that runs while a request is past authentication but not yet tracked still reaches
// it: the request is refused before it reaches the upstream, and nothing is left tracked.
// The Authorize hook holds the request in that window.
func TestStreamsCloseReachesARequestBetweenAuthenticationAndTracking(t *testing.T) {
	streams := NewStreams()
	inHook, resume := make(chan struct{}), make(chan struct{})
	var once sync.Once
	h, _, up, sink := newLimitedHandler(t, Config{
		Streams: streams,
		Authorize: func(attrs AuthorizeAttributes) error {
			if attrs.Caller.Username == limitedCaller {
				once.Do(func() { close(inHook) })
				<-resume
			}
			return nil
		},
	})
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- getAs(h, limitedCaller, limitWatchPath) }()
	<-inHook
	if got := streams.Close(isLimitedCaller); got != 0 {
		t.Errorf("Close ended %d tracked streams, want 0: the watch is not tracked yet", got)
	}
	close(resume)
	rec := <-done
	if rec.Code != http.StatusUnauthorized {
		t.Errorf("code = %d, want 401 for a watch whose caller was closed before it was tracked", rec.Code)
	}
	if got := streams.Len(); got != 0 {
		t.Errorf("%d streams tracked, want 0", got)
	}
	ev := lastEvent(t, sink)
	if ev.Outcome != OutcomeUnauthenticated || !errors.Is(ev.Err, ErrStreamClosed) {
		t.Errorf("audit = (%q, %v), want (%q, ErrStreamClosed)", ev.Outcome, ev.Err, OutcomeUnauthenticated)
	}
	select {
	case <-up.entered:
		t.Error("the refused watch reached the upstream")
	default:
	}
	// Another caller's watch, which the Close did not match, is admitted as usual.
	other := up.hold(context.Background(), h, unlimitedCaller, limitWatchPath)
	up.release()
	if rec := <-other; rec.Code != http.StatusOK {
		t.Errorf("another caller's watch: code = %d, want 200", rec.Code)
	}
}

// A long watch holds no Close record: its pending note ends once it is tracked, and the
// records are dropped once no request is pending.
func TestStreamsCloseRecordsDoNotOutliveThePendingRequests(t *testing.T) {
	streams := NewStreams()
	h, _, up, _ := newLimitedHandler(t, Config{Streams: streams})
	watch := up.hold(context.Background(), h, limitedCaller, limitWatchPath)
	counts := func() (int, int) {
		streams.mu.Lock()
		defer streams.mu.Unlock()
		return len(streams.pending), len(streams.closes)
	}
	if pending, records := counts(); pending != 0 || records != 0 {
		t.Errorf("with one tracked watch: %d pending notes and %d close records, want 0 and 0", pending, records)
	}
	_, endPending := streams.begin()
	streams.Close(func(*CallerIdentity) bool { return false })
	if _, records := counts(); records != 1 {
		t.Errorf("%d close records while a request is pending, want 1", records)
	}
	endPending()
	endPending() // a second call is a no-op
	if pending, records := counts(); pending != 0 || records != 0 {
		t.Errorf("after the pending request ended: %d pending notes and %d close records, want 0 and 0", pending, records)
	}
	up.release()
	<-watch
}

// Behind a real server the reverse proxy aborts the copy of a stream Close ends; that is
// audited as canceled, not as an aborted upstream response.
func TestStreamsCloseIsAuditedAsCanceledBehindARealServer(t *testing.T) {
	streams := NewStreams()
	h, _, up, sink := newLimitedHandler(t, Config{Streams: streams})
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	req, err := http.NewRequest(http.MethodGet, srv.URL+limitTestCluster+limitWatchPath, nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(testCallerHeader, limitedCaller)
	req.Header.Set(testHoldHeader, "1")
	got := make(chan error, 1)
	go func() {
		resp, err := http.DefaultClient.Do(req)
		if err == nil {
			_, err = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
		}
		got <- err
	}()
	<-up.entered
	deadline := time.Now().Add(streamEndWait)
	for streams.Len() == 0 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if n := streams.Close(isLimitedCaller); n != 1 {
		t.Fatalf("Close ended %d streams, want 1", n)
	}
	select {
	case <-got:
	case <-time.After(streamEndWait):
		t.Fatal("the client's watch did not end after Close")
	}
	deadline = time.Now().Add(streamEndWait)
	for len(eventsFor(sink, limitedCaller)) == 0 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	evs := eventsFor(sink, limitedCaller)
	if len(evs) != 1 || evs[0].Outcome != OutcomeCanceled || !errors.Is(evs[0].Err, ErrStreamClosed) {
		t.Errorf("audit events %+v, want one canceled with ErrStreamClosed", evs)
	}
}

// unchecked is a collector whose Describe sends nothing.
type unchecked struct{ prometheus.Gauge }

func (unchecked) Describe(chan<- *prometheus.Desc) {}

// An unchecked collector is refused: a clash it hid would fail every scrape.
func TestMetricsRegisterRefusesAnUncheckedCollector(t *testing.T) {
	m := NewMetrics()
	clash := unchecked{prometheus.NewGauge(prometheus.GaugeOpts{Name: "kubeagents_kube_proxy_long_running_requests", Help: "x"})}
	if err := m.Register(clash); err == nil {
		t.Fatal("an unchecked collector was registered")
	}
	if !strings.Contains(scrapeMetricsText(t, m), "kubeagents_kube_proxy_long_running_requests") {
		t.Error("the proxy's own metrics are not served")
	}
}

// servePanicking serves req and reports the value a panic in the handler carried, or nil.
func servePanicking(h http.Handler, req *http.Request) (p any) {
	defer func() { p = recover() }()
	serve(h, req)
	return nil
}

// A Close match that panics fails only the request it ran for: the Streams' lock is
// released as the panic unwinds, so an unrelated request and another caller's stream are
// still served. The Authorize hook holds the request between authentication and tracking,
// so the recorded Close reaches it in track.
func TestStreamsCloseMatchPanicInTrackLeavesTheProxyServing(t *testing.T) {
	streams := NewStreams()
	inHook, resume := make(chan struct{}), make(chan struct{})
	var once sync.Once
	h, _, up, _ := newLimitedHandler(t, Config{
		Streams: streams,
		Authorize: func(attrs AuthorizeAttributes) error {
			if attrs.Caller.Username == limitedCaller {
				once.Do(func() { close(inHook) })
				<-resume
			}
			return nil
		},
	})
	panicked := make(chan any, 1)
	go func() {
		panicked <- servePanicking(h, callerRequest(context.Background(), limitedCaller, http.MethodGet, limitWatchPath))
	}()
	<-inHook
	streams.Close(func(*CallerIdentity) bool { panic("match failed") })
	close(resume)
	select {
	case p := <-panicked:
		if p == nil {
			t.Fatal("the watch whose Close match panicked did not panic")
		}
	case <-time.After(streamEndWait):
		t.Fatal("the watch whose Close match panicked never returned")
	}

	list := make(chan *httptest.ResponseRecorder, 1)
	go func() { list <- getAs(h, unlimitedCaller, limitPodsPath) }()
	select {
	case rec := <-list:
		if rec.Code != http.StatusOK {
			t.Errorf("an unrelated list after the panic: code = %d, want 200", rec.Code)
		}
	case <-time.After(streamEndWait):
		t.Fatal("an unrelated list never returned after a Close match panicked: the lock is still held")
	}
	other := up.hold(context.Background(), h, unlimitedCaller, limitWatchPath)
	if got := streams.Len(); got != 1 {
		t.Errorf("%d streams tracked, want another caller's 1", got)
	}
	up.release()
	<-other
}

// A Close match that panics part-way through the tracked streams releases the lock, and the
// streams it had already matched are still ended, not left running untracked.
func TestStreamsCloseMatchPanicInCloseEndsWhatItMatched(t *testing.T) {
	streams := NewStreams()
	h, _, up, _ := newLimitedHandler(t, Config{Streams: streams})
	first := up.hold(context.Background(), h, limitedCaller, limitWatchPath)
	second := up.hold(context.Background(), h, limitedCaller, limitLogPath)
	calls := 0
	func() {
		defer func() {
			if recover() == nil {
				t.Error("Close did not carry the match's panic on to its caller")
			}
		}()
		streams.Close(func(*CallerIdentity) bool {
			if calls++; calls == 1 {
				return true
			}
			panic("match failed")
		})
	}()
	done := make(chan int, 1)
	go func() { done <- streams.Len() }()
	select {
	case got := <-done:
		if got != 1 {
			t.Errorf("%d streams tracked after the panic, want the 1 the match never decided", got)
		}
	case <-time.After(streamEndWait):
		t.Fatal("Len blocked after a Close match panicked: the lock is still held")
	}
	var left <-chan *httptest.ResponseRecorder
	select {
	case <-first:
		left = second
	case <-second:
		left = first
	case <-time.After(streamEndWait):
		t.Fatal("neither stream ended, though the match returned true for one before it panicked")
	}
	select {
	case <-left:
		t.Error("both streams ended, though the match decided only one before it panicked")
	default:
		up.release()
		<-left
	}
}

// stallingUpstream holds every request until its context ends, then fails it with that
// context's error: the upstream has not answered when the request is canceled.
type stallingUpstream struct{ entered chan struct{} }

func (u stallingUpstream) RoundTripCluster(_ context.Context, _ string, req *http.Request) (*http.Response, error) {
	u.entered <- struct{}{}
	<-req.Context().Done()
	return nil, req.Context().Err()
}

// A stream Close ends after it is tracked and before the upstream answers gets the 401 a
// stream Close reached before it was tracked gets, not a 502 naming the cluster.
func TestStreamsCloseBeforeTheUpstreamAnswersIsRefused(t *testing.T) {
	streams := NewStreams()
	up, sink := stallingUpstream{entered: make(chan struct{}, 1)}, &recordingSink{}
	h, _ := newTestHandler(t, Config{Streams: streams, Authenticator: headerAuthenticator{}, Upstream: up, Audit: sink})
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- getAs(h, limitedCaller, limitWatchPath) }()
	<-up.entered
	if got := streams.Close(isLimitedCaller); got != 1 {
		t.Fatalf("Close ended %d streams, want the tracked watch", got)
	}
	var rec *httptest.ResponseRecorder
	select {
	case rec = <-done:
	case <-time.After(streamEndWait):
		t.Fatal("the closed watch never returned")
	}
	if rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), authFailedMessage) {
		t.Errorf("code = %d body %q, want 401 with %q", rec.Code, rec.Body.String(), authFailedMessage)
	}
	if strings.Contains(rec.Body.String(), "could not reach") {
		t.Errorf("body %q names an upstream failure", rec.Body.String())
	}
	ev := lastEvent(t, sink)
	if ev.Outcome != OutcomeCanceled || !errors.Is(ev.Err, ErrStreamClosed) {
		t.Errorf("audit = (%q, %v), want (%q, ErrStreamClosed)", ev.Outcome, ev.Err, OutcomeCanceled)
	}
}
