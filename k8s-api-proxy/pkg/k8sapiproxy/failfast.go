package k8sapiproxy

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptrace"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// ReasonUpstreamFailFast is the reason of an OutcomeUpstreamError request the handler
	// answered without a connection attempt, because the last attempts to connect to its
	// cluster failed. An upstream error with no reason reached the transport.
	ReasonUpstreamFailFast RejectionReason = "upstream_fail_fast"

	// connectFailuresBeforeFailFast is how many connection attempts must fail one after the
	// other, each begun after the one before it was seen to fail and with no sign from the
	// cluster between them, before the handler answers for it. One failed dial, or the
	// several one event fails together (a handshake blip, a proxy's 503 to a CONNECT), say
	// too little about a cluster that pooled connections may still be serving.
	connectFailuresBeforeFailFast = 2
	// connectFailureMemory is how long a counted failure, and anything else known about a
	// cluster with no window open, is kept. The second failure opens a window only when
	// the first was seen within it, so a failure from long ago adds nothing to one blip
	// now. A minute covers the 30-second dial and 10-second handshake timeouts of an
	// attempt that began as the first one failed.
	connectFailureMemory = time.Minute
	// maxConnectStates bounds the clusters and partitions tracked. Past it a new one is not
	// tracked and never answered for.
	maxConnectStates = 4096

	failFastFormat = "cluster %q: not dialled: the last connection attempts failed, and one request tries again every %s: %v"
)

// connNone, connWanted and connObtained are how far a round trip got with its connection:
// it asked for none, asked and has none yet, or was given one.
const (
	connNone int32 = iota
	connWanted
	connObtained
)

// UpstreamConnectError is the error of an UpstreamTransport that could not establish a
// connection to the cluster: a name that did not resolve, a refused or timed out dial, a
// failed or timed out TLS handshake, a proxy that refused the tunnel. After two, one after
// the other, the handler answers the cluster's requests without calling the transport
// when Config.ConnectFailureTTL turns that on. It is never the error of a request the cluster answered, of
// a connection that broke after it was established, of a credential the transport could
// not obtain, or of a request whose context ended. RoundTripUpstream returns it for a
// transport built on net/http; another transport wraps its own. Error is the wrapped
// error's text.
type UpstreamConnectError struct {
	Err error
}

func (e *UpstreamConnectError) Error() string { return e.Err.Error() }

func (e *UpstreamConnectError) Unwrap() error { return e.Err }

// connHooksKey carries a *connHooks to RoundTripUpstream. The value also reaches whatever
// else the transport does on the request's context, such as resolving the cluster's
// endpoint, and only RoundTripUpstream reads it: a connection to anything but the cluster
// says nothing about the cluster.
type connHooksKey struct{}

// connHooks is what its caller learns from a round trip while it is still in flight. Either
// func may be nil.
type connHooks struct {
	// wanted is called each time the round trip asks for a connection.
	wanted func()
	// established is called when it is given a connection made for it.
	established func()
}

// WithConnectFailures returns ctx marked so that RoundTripUpstream, for a request with
// that context, reports a failure to connect as an *UpstreamConnectError. The handler
// marks the requests it forwards when Config.ConnectFailureTTL is positive; a caller that
// uses an UpstreamTransport without the handler and wants the error marks its own.
func WithConnectFailures(ctx context.Context) context.Context {
	if _, marked := ctx.Value(connHooksKey{}).(*connHooks); marked {
		return ctx
	}
	return context.WithValue(ctx, connHooksKey{}, &connHooks{})
}

// RoundTripUpstream is rt.RoundTrip(req), and nothing more, unless req's context asks for
// connect failures (WithConnectFailures, which the handler does when
// Config.ConnectFailureTTL is positive). Then it returns the round trip's error as an
// *UpstreamConnectError when rt asked net/http for a connection, was given none, and the
// request's context is still live. An error from before a connection was asked for (a
// token source) or after one was given (a reset, a response that could not be read) is
// returned as it is, and so is any response. It also tells the handler when a new
// connection was established, which shows the cluster reachable before it answers. It
// reads the connection through req's context and changes nothing about rt, which must
// reach net/http's Transport with that context for either to be seen.
//
// An UpstreamTransport calls it for the requests whose connection says something about
// the cluster's other requests. pkg/upstream leaves an upgrade (exec, attach,
// port-forward) out: that goes over an HTTP/1.1 transport of its own that dials for every
// request, so its failed dial does not show that the pooled connections reads use are gone.
func RoundTripUpstream(rt http.RoundTripper, req *http.Request) (*http.Response, error) {
	hooks, _ := req.Context().Value(connHooksKey{}).(*connHooks)
	if hooks == nil {
		return rt.RoundTrip(req)
	}
	var conn atomic.Int32
	// net/http reports no failure to obtain a connection, only the two ends. When a pooled
	// connection turns out to be dead it asks again for the retry (GetConn, GotConn, then
	// GetConn once more), so the last word is the attempt the error came from. A reused
	// connection was established some time ago and shows nothing about the cluster now;
	// only one made for this request does.
	ctx := httptrace.WithClientTrace(req.Context(), &httptrace.ClientTrace{
		GetConn: func(string) {
			conn.Store(connWanted)
			if hooks.wanted != nil {
				hooks.wanted()
			}
		},
		GotConn: func(info httptrace.GotConnInfo) {
			conn.Store(connObtained)
			if hooks.established != nil && !info.Reused {
				hooks.established()
			}
		},
	})
	resp, err := rt.RoundTrip(req.WithContext(ctx))
	if err != nil && conn.Load() == connWanted && req.Context().Err() == nil {
		return nil, &UpstreamConnectError{Err: err}
	}
	return resp, err
}

// errRoundTripUnfinished stands for the error of an upstream round trip that panicked.
var errRoundTripUnfinished = errors.New("the upstream round trip did not return")

// failFastError is the error of a request answered without a connection attempt.
type failFastError struct {
	clusterID string
	ttl       time.Duration
	last      error
}

func (e *failFastError) Error() string {
	return fmt.Sprintf(failFastFormat, e.clusterID, e.ttl, e.last)
}

// upstreamKey names what connection failures are counted for. The partition is part of it
// because it names the upstream credential, which can be a client certificate the
// handshake depends on: one partition's failures never answer another's request. The
// cluster ID is the one the request's audit event carries, so the cluster the proxy runs
// in is counted under two keys when it has a gke_ name: the response cache files it under
// in-cluster, and a request the cache does not handle keeps the name it came with. Each
// key needs its own two failures.
type upstreamKey struct {
	clusterID, partition string
}

// connectAttempt is one admitted request, handed back to observe when it ends.
type connectAttempt struct {
	// id names a probe; zero on any other attempt.
	id uint64
	// began is when, on the clock attempts and observations are numbered by, the attempt
	// last asked for a connection. Zero is before anything was tracked, which is before
	// every number the clock has given out.
	began atomic.Uint64
	// probe is set on a request admitted after a window.
	probe bool
}

// connectState is what is known about one key that has failed to connect within
// connectFailureMemory. A key with no state has nothing counted against it.
type connectState struct {
	// reachable is the number of the last sign that the cluster is reachable: a response
	// or a newly established connection. A failure of an attempt that began before it is
	// stale. It is atomic because the signs for a key with nothing counted are recorded
	// under the read lock, by many requests at once.
	reachable atomic.Uint64

	// The rest is written under connectFailures.mu held exclusively.

	// failures counts the connection failures since the last sign, while no window is open.
	failures int
	// counted is the number of the last failure counted. The next one counts only if its
	// attempt began after it, so the requests one event fails together count once.
	counted uint64
	// open says the handler is answering for the key: until the window's end, and after
	// it while the probe numbered probing, admitted at probeAt, has given no sign for
	// less than one more window.
	open    bool
	until   time.Time
	probing uint64
	probeAt time.Time
	// err is the failure that opened the window.
	err error
	// used is when a failure was last counted or the state last reset.
	used time.Time
}

// clean says nothing is counted against the key, so a sign that it is reachable changes
// nothing but the sign's number.
func (s *connectState) clean() bool { return s.failures == 0 && !s.open }

// forgettable says the state holds nothing a later request should meet: a count or a
// reset older than connectFailureMemory, or a window that ended that long ago with no
// request since to probe it.
func (s *connectState) forgettable(now time.Time) bool {
	if !s.open {
		return !now.Before(s.used.Add(connectFailureMemory))
	}
	return !now.Before(s.until.Add(connectFailureMemory)) &&
		(s.probing == 0 || !now.Before(s.probeAt.Add(connectFailureMemory)))
}

// connectFailures decides, per cluster and partition, whether the handler answers without
// the transport. It holds no response and no upstream state beyond the last connect error.
// It exists only when Config.ConnectFailureTTL is positive.
//
// While no key is tracked, which is whenever no cluster has failed to connect within
// connectFailureMemory, a request reads the tracked count twice and writes nothing shared.
// While any key is tracked, each request advances the clock, an atomic counter, and takes
// the read lock for one map lookup. The map and every field but connectState.reachable
// change only under the exclusive lock and are read under either; reachable, tracked,
// clock and nextSweep are atomic.
type connectFailures struct {
	ttl time.Duration
	now func() time.Time

	// clock numbers attempts and observations in one order, from 1.
	clock atomic.Uint64
	// tracked is len(states), readable without the lock.
	tracked atomic.Int64
	// nextSweep is when, in Unix nanoseconds, the forgettable states are next dropped.
	nextSweep atomic.Int64

	mu     sync.RWMutex
	states map[upstreamKey]*connectState
}

// newConnectFailures returns nil for a ttl that is not positive: the handler then forwards
// as if this file did not exist.
func newConnectFailures(ttl time.Duration) *connectFailures {
	if ttl <= 0 {
		return nil
	}
	return &connectFailures{ttl: ttl, now: time.Now, states: make(map[upstreamKey]*connectState)}
}

// admit says whether a request may reach the transport: last is the error to answer with
// when it may not. With a window open, requests are answered here until its end. The first
// one after that is the probe, and the rest are still answered here until a probe gives a
// sign or ends; a probe that has given none for a whole window is joined by another, so a
// probe waiting on a slow answer over a reused connection holds the key for one window
// and no longer.
func (c *connectFailures) admit(key upstreamKey) (attempt *connectAttempt, last error) {
	attempt = &connectAttempt{}
	if c.tracked.Load() == 0 {
		return attempt, nil
	}
	attempt.began.Store(c.clock.Add(1))
	now := c.now()
	if now.UnixNano() >= c.nextSweep.Load() {
		c.sweep(now)
	}
	c.mu.RLock()
	s := c.states[key]
	open := s != nil && s.open
	c.mu.RUnlock()
	if !open {
		return attempt, nil
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	if s = c.states[key]; s == nil || !s.open {
		return attempt, nil
	}
	if now.Before(s.until) || s.probing != 0 && now.Before(s.probeAt.Add(c.ttl)) {
		return attempt, s.err
	}
	attempt.id, attempt.probe = c.clock.Add(1), true
	s.probing, s.probeAt = attempt.id, now
	return attempt, nil
}

// watch returns ctx with the hooks RoundTripUpstream calls for attempt: asking for a
// connection is when the attempt begins, again on a retry, and a connection established
// for it shows the cluster reachable.
func (c *connectFailures) watch(ctx context.Context, key upstreamKey, attempt *connectAttempt) context.Context {
	return context.WithValue(ctx, connHooksKey{}, &connHooks{
		wanted: func() {
			if c.tracked.Load() != 0 {
				attempt.began.Store(c.clock.Add(1))
			}
		},
		established: func() { c.sawReachable(key) },
	})
}

// sawReachable records a sign that key's cluster is reachable, a response of any status
// or a newly established connection: it ends a window, frees the probe and forgets the
// failures counted. For a key with no state, which is every cluster that has not failed,
// it does nothing.
func (c *connectFailures) sawReachable(key upstreamKey) {
	if c.tracked.Load() == 0 {
		return
	}
	c.mu.RLock()
	s := c.states[key]
	if s == nil {
		c.mu.RUnlock()
		return
	}
	if s.clean() {
		advance(&s.reachable, c.clock.Add(1))
		c.mu.RUnlock()
		return
	}
	c.mu.RUnlock()

	c.mu.Lock()
	defer c.mu.Unlock()
	if s = c.states[key]; s == nil {
		return
	}
	advance(&s.reachable, c.clock.Add(1))
	// The state stays for connectFailureMemory, clean, so that a failure of an attempt that
	// began before this sign is still known to be stale.
	s.failures, s.open, s.probing, s.err, s.used = 0, false, 0, nil, c.now()
}

// advance raises v to n, never lowering it: two signs may record out of order.
func advance(v *atomic.Uint64, n uint64) {
	for {
		old := v.Load()
		if old >= n || v.CompareAndSwap(old, n) {
			return
		}
	}
}

// observe records how an admitted request ended. The handler defers it, with
// errRoundTripUnfinished when the round trip panicked, so a probe always lets go.
//
//   - A response, whatever its status, is a sign the cluster is reachable (sawReachable).
//   - A connection failure of the probe the key is waiting on opens the next window; one
//     of a probe a later probe replaced does nothing.
//   - Any other connection failure counts towards the first window when its attempt began
//     after the last sign and after the failure counted before it; the second such within
//     connectFailureMemory of the first opens the window. One seen while a window is open
//     does not lengthen it.
//   - A probe that ended any other way (its caller left, a credential was missing, it
//     panicked) hands the probe to the next request.
func (c *connectFailures) observe(key upstreamKey, attempt *connectAttempt, err error) {
	if err == nil {
		c.sawReachable(key)
		return
	}
	var connectErr *UpstreamConnectError
	failedToConnect := errors.As(err, &connectErr)
	if !failedToConnect && !attempt.probe {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.states[key]
	now := c.now()
	if !failedToConnect {
		if s != nil && s.open && s.probing == attempt.id {
			s.probing = 0
		}
		return
	}
	if s == nil {
		if s = c.track(key, now); s == nil {
			return
		}
	}
	began := attempt.began.Load()
	switch {
	case began < s.reachable.Load():
	case s.open:
		// Only the probe the key is waiting on. One a later probe replaced, like any other
		// attempt, is from before that probe and must not push the window's end out.
		if attempt.probe && s.probing == attempt.id {
			s.probing, s.until, s.err = 0, now.Add(c.ttl), err
		}
	case s.failures > 0 && began <= s.counted:
	default:
		if s.failures > 0 && !now.Before(s.used.Add(connectFailureMemory)) {
			s.failures = 0
		}
		s.failures++
		s.counted, s.used = c.clock.Add(1), now
		if s.failures >= connectFailuresBeforeFailFast {
			s.failures, s.open, s.until, s.probing, s.err = 0, true, now.Add(c.ttl), 0, err
		}
	}
}

// track starts a state for key, or returns nil when maxConnectStates are tracked. It is
// called with mu held exclusively.
func (c *connectFailures) track(key upstreamKey, now time.Time) *connectState {
	if len(c.states) >= maxConnectStates {
		return nil
	}
	if len(c.states) == 0 {
		c.nextSweep.Store(now.Add(connectFailureMemory).UnixNano())
	}
	s := &connectState{used: now}
	c.states[key] = s
	c.tracked.Store(int64(len(c.states)))
	return s
}

// sweep drops the forgettable states, at most once per connectFailureMemory, so that the
// map empties again, and requests stop taking the lock, once nothing has failed lately.
func (c *connectFailures) sweep(now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if now.UnixNano() < c.nextSweep.Load() {
		return
	}
	for k, s := range c.states {
		if s.forgettable(now) {
			delete(c.states, k)
		}
	}
	c.tracked.Store(int64(len(c.states)))
	c.nextSweep.Store(now.Add(connectFailureMemory).UnixNano())
}
