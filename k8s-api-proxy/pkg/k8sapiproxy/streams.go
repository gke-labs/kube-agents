package k8sapiproxy

import (
	"context"
	"errors"
	"sync"
)

// ErrStreamClosed is the cause a long-running request's context carries when Streams.Close
// ends it. The audit event records it as the request's error.
var ErrStreamClosed = errors.New("k8sapiproxy: the stream was closed because its caller may no longer hold it open")

// Streams tracks the long-running requests a handler serves (watches, log follows, exec,
// attach and port-forward streams), so an embedder can end the ones a caller may no longer
// hold open. A caller's admission is checked once, when its request arrives, so a stream
// opened before the caller lost access would otherwise run until it ends by itself; an
// embedder that revokes callers at runtime (tokenreview.CallerSet) calls Close after each
// revocation. The zero value is not usable: use NewStreams. A Streams may be shared by
// handlers and is safe for concurrent use.
type Streams struct {
	mu   sync.Mutex
	open map[*openStream]struct{}
}

type openStream struct {
	caller CallerIdentity
	cancel context.CancelCauseFunc
}

// NewStreams returns an empty Streams.
func NewStreams() *Streams {
	return &Streams{open: map[*openStream]struct{}{}}
}

// track registers a long-running request by caller and returns the context to serve it with
// and the func that unregisters it, which the caller defers. A nil Streams tracks nothing.
func (s *Streams) track(ctx context.Context, caller *CallerIdentity) (context.Context, func()) {
	if s == nil || caller == nil {
		return ctx, func() {}
	}
	ctx, cancel := context.WithCancelCause(ctx)
	st := &openStream{caller: *caller.clone(), cancel: cancel}
	s.mu.Lock()
	s.open[st] = struct{}{}
	s.mu.Unlock()
	return ctx, func() {
		s.mu.Lock()
		delete(s.open, st)
		s.mu.Unlock()
		cancel(nil)
	}
}

// Close ends every tracked stream whose caller match reports true, and returns how many it
// ended. match gets a copy of the caller as authenticated when the stream opened. Each
// stream's request context is canceled with ErrStreamClosed: a watch or a log follow stops
// at the upstream, and an upgraded connection (exec, attach, port-forward) is closed by the
// reverse proxy. Requests that are not long-running are never tracked; they end on their own.
func (s *Streams) Close(match func(*CallerIdentity) bool) int {
	if s == nil || match == nil {
		return 0
	}
	s.mu.Lock()
	var hit []*openStream
	for st := range s.open {
		if match(st.caller.clone()) {
			hit = append(hit, st)
			delete(s.open, st)
		}
	}
	s.mu.Unlock()
	for _, st := range hit {
		st.cancel(ErrStreamClosed)
	}
	return len(hit)
}

// Len is the number of streams tracked now.
func (s *Streams) Len() int {
	if s == nil {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.open)
}
