package k8sapiproxy

import (
	"context"
	"errors"
	"sync"
)

// ErrStreamClosed is the cause a long-running request's context carries when Streams.Close
// ends it, and the error its audit event records. A stream a Close matched before it opened
// is refused with it instead.
var ErrStreamClosed = errors.New("k8sapiproxy: the stream was closed because its caller may no longer hold it open")

// Streams tracks the long-running requests a handler serves (every request isLongRunning
// classifies: a watch, any pod log read, and the exec, attach, port-forward and proxy
// subresources), so an embedder can end the ones a caller may no longer hold open. A caller
// is authenticated once, when its request arrives, so a stream opened before the caller
// lost access would otherwise run until it ends by itself; an embedder that revokes callers
// at runtime (tokenreview.CallerSet) calls Close after each revocation.
//
// A Close also reaches requests that were already past authentication but not yet tracked
// when it ran: every request notes the Close sequence before it authenticates (begin), and a
// stream that registers later is held to every Close since (track). So a caller the
// embedder revoked and then closed never keeps a stream, however its request raced the
// revocation.
//
// The zero value is not usable: use NewStreams. A Streams may be shared by handlers and is
// safe for concurrent use. Close's match runs under the Streams' lock, so it must not call
// back into the Streams. It is also kept while any request that began before the Close is
// pending, and called from that request's goroutine after Close has returned, so it must be
// safe for concurrent use and decide on what it captured when Close was called (a fixed set
// of usernames, say), not on state the embedder goes on changing. A match that panics
// releases the lock as it unwinds: the panic carries on to Close's caller, or to the handler
// of each pending request it is called for, and every other request is served.
type Streams struct {
	mu   sync.Mutex
	open map[*openStream]struct{}
	// seq counts Closes; closes holds the ones a pending request may still need, oldest
	// first; pending counts the requests begun at each seq and not finished.
	seq     uint64
	closes  []closeRecord
	pending map[uint64]int
}

type openStream struct {
	caller CallerIdentity
	cancel context.CancelCauseFunc
}

type closeRecord struct {
	seq   uint64
	match func(*CallerIdentity) bool
}

// NewStreams returns an empty Streams.
func NewStreams() *Streams {
	return &Streams{open: map[*openStream]struct{}{}, pending: map[uint64]int{}}
}

// begin notes a request that may become a stream, before its caller is authenticated, and
// returns the Close sequence it saw and the func that ends the note. The handler ends it as
// soon as the request is tracked or known not to be long-running, so a stream that runs for
// hours holds no Close record, and defers it for every other way out; it may be called more
// than once. A nil Streams notes nothing.
func (s *Streams) begin() (uint64, func()) {
	if s == nil {
		return 0, func() {}
	}
	s.mu.Lock()
	since := s.seq
	s.pending[since]++
	s.mu.Unlock()
	return since, sync.OnceFunc(func() {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.pending[since]--; s.pending[since] == 0 {
			delete(s.pending, since)
		}
		s.pruneLocked()
	})
}

// pruneLocked drops the Close records no pending request can still need: those at or before
// the oldest sequence a pending request began at.
func (s *Streams) pruneLocked() {
	if len(s.pending) == 0 {
		s.closes = nil
		return
	}
	oldest := s.seq
	for seq := range s.pending {
		oldest = min(oldest, seq)
	}
	keep := 0
	for keep < len(s.closes) && s.closes[keep].seq <= oldest {
		keep++
	}
	s.closes = s.closes[keep:]
}

// track registers a long-running request by caller, held to every Close after since (the
// sequence its begin returned). It returns the context to serve it with, the func that
// unregisters it, which the caller defers, and whether a Close since begin already matched
// the caller, in which case the stream is not registered and must be refused. A nil Streams
// tracks nothing.
func (s *Streams) track(ctx context.Context, caller *CallerIdentity, since uint64) (context.Context, func(), bool) {
	if s == nil || caller == nil {
		return ctx, func() {}, false
	}
	streamCtx, cancel := context.WithCancelCause(ctx)
	registered := false
	// A match that panics in register leaves nothing registered: release the context here.
	defer func() {
		if !registered {
			cancel(nil)
		}
	}()
	st, closed := s.register(caller, since, cancel)
	if closed {
		return ctx, func() {}, true
	}
	registered = true
	return streamCtx, func() {
		s.mu.Lock()
		delete(s.open, st)
		s.mu.Unlock()
		cancel(nil)
	}, false
}

// register adds a stream for caller with cancel, unless a Close after since matched the
// caller first, in which case it adds nothing and reports true. The lock is released by a
// deferred unlock, so a match that panics does not leave it held.
func (s *Streams) register(caller *CallerIdentity, since uint64, cancel context.CancelCauseFunc) (*openStream, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, c := range s.closes {
		if c.seq > since && c.match(caller.clone()) {
			return nil, true
		}
	}
	st := &openStream{caller: *caller.clone(), cancel: cancel}
	s.open[st] = struct{}{}
	return st, false
}

// Close ends every tracked stream whose caller match reports true, refuses every stream
// whose request had begun but was not yet tracked when it ran and whose caller match
// reports true, and returns how many tracked streams it ended. match gets a copy of the
// caller as authenticated. Each ended stream's request context is canceled with
// ErrStreamClosed: a watch or a log follow stops at the upstream, and an upgraded
// connection (exec, attach, port-forward) is closed by the reverse proxy.
func (s *Streams) Close(match func(*CallerIdentity) bool) int {
	if s == nil || match == nil {
		return 0
	}
	var hit []*openStream
	// Deferred so that the streams already taken out of the set are ended even when a later
	// call to match panics, and run after the deferred unlock below.
	defer func() {
		for _, st := range hit {
			st.cancel(ErrStreamClosed)
		}
	}()
	s.mu.Lock()
	defer s.mu.Unlock()
	s.seq++
	if len(s.pending) > 0 {
		s.closes = append(s.closes, closeRecord{seq: s.seq, match: match})
	}
	for st := range s.open {
		if match(st.caller.clone()) {
			hit = append(hit, st)
			delete(s.open, st)
		}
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
