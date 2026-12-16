package workeradapter

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

// DefaultGatewayProxyStreamIdle is how long a generation answer may send
// nothing before the proxy breaks the connection. It matches the bound the
// install's agents put on a stream with no chunk (stale_timeout_seconds,
// 120s, which the chart's LiteLLM fallback settings are held under). The
// harness's own client has no such bound once headers arrive: its model
// library times out only the wait for headers.
const DefaultGatewayProxyStreamIdle = 120 * time.Second

// GatewayProxyOptions are the gateway proxy's optional settings.
type GatewayProxyOptions struct {
	// StreamIdle bounds the silence in a 2xx generation answer, from its
	// headers on: no bytes for this long and the proxy breaks the
	// connection, as it does for an answer cut short, so the harness's
	// turn fails rather than waiting out the task deadline. Zero means
	// DefaultGatewayProxyStreamIdle.
	StreamIdle time.Duration
}

// cancelKey carries the outbound call's cancel func from the request handler
// to ModifyResponse.
type cancelKey struct{}

// idleBody passes the body through and cancels the call when no bytes
// arrive for d. The cancel ends the transport's read with an error, so
// ReverseProxy aborts the response to the harness.
type idleBody struct {
	r    io.ReadCloser
	d    time.Duration
	t    *time.Timer
	once sync.Once
	tm   *callTiming
}

func (b *idleBody) Read(p []byte) (int, error) {
	n, err := b.r.Read(p)
	if n > 0 {
		b.t.Reset(b.d)
		b.tm.read(n)
	}
	return n, err
}

func (b *idleBody) Close() error {
	b.once.Do(func() { b.t.Stop() })
	return b.r.Close()
}

// watchIdle wraps a 2xx generation answer's body with the idle bound.
func watchIdle(resp *http.Response, d time.Duration, log *slog.Logger) {
	tm, _ := resp.Request.Context().Value(timingKey{}).(*callTiming)
	tm.headers(resp.StatusCode)
	tm.upstreamCallID(resp.Header.Get(litellmCallIDHeader))
	if resp.StatusCode < 200 || resp.StatusCode > 299 || strings.HasSuffix(resp.Request.URL.Path, ":countTokens") {
		return
	}
	cancel, _ := resp.Request.Context().Value(cancelKey{}).(context.CancelFunc)
	if cancel == nil {
		return
	}
	path := resp.Request.URL.Path
	// The line of the cut is on the logger that the call took at its start.
	callLog := callLogger(resp.Request.Context(), log)
	resp.Body = &idleBody{r: resp.Body, d: d, tm: tm, t: time.AfterFunc(d, func() {
		callLog.Warn("gateway proxy: the model's answer sent nothing for too long; breaking the connection", "path", path, "idle", d.String())
		tm.cut()
		cancel()
	})}
}

// timingKey carries a generation call's callTiming from the request handler
// to ModifyResponse.
type timingKey struct{}

// callTiming is one model call's timing, logged once the call ends (#9058):
// how long the gateway took to send headers and the answer's first and last
// bytes, the whole call, the bytes relayed, whether the idle bound cut it,
// how the body ended when it ended in an error, and the gateway's call ID
// (#9504). It holds no request or answer content, and no error text. A nil
// *callTiming records nothing.
type callTiming struct {
	mu        sync.Mutex
	start     time.Time
	status    int
	headersAt time.Time
	firstAt   time.Time
	lastAt    time.Time
	bytes     int64
	idleCut   bool
	// callID is the gateway's own ID for the call (litellmCallIDHeader), so
	// its log line for the same call can be found (#9504). Empty when the
	// gateway sent none, or sent one that isn't a plain ID.
	callID string
	// bodyErr is how the answer's body ended, when it ended in an error
	// rather than EOF: one of the bodyErr* classes, never the error's text,
	// which can name a connection.
	bodyErr string
}

// litellmCallIDHeader is the response header LiteLLM puts its call ID in.
const litellmCallIDHeader = "X-Litellm-Call-Id"

// callIDPattern is what a call ID must look like to be logged: a UUID or a
// similar token. Anything else from the upstream is dropped, not logged.
var callIDPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// The classes a body error is logged as (callTiming.bodyErr).
const (
	bodyErrUnexpectedEOF = "unexpected EOF"
	bodyErrCanceled      = "canceled"
	bodyErrCutShort      = "cut short"
	bodyErrErrorEvent    = "error event"
	bodyErrTooLarge      = "too large"
	bodyErrOther         = "other"
)

// endWatch is the outermost wrapper on a generation answer's body. It sees
// how the body ended after every check inside it, the proxy's own breaks
// included (the answer check, the size cap, the idle cut), and records the
// class on the call's timing line (#9504).
type endWatch struct {
	r  io.ReadCloser
	tm *callTiming
}

func (e *endWatch) Read(p []byte) (int, error) {
	n, err := e.r.Read(p)
	if err != nil && err != io.EOF {
		e.tm.bodyError(err)
	}
	return n, err
}

func (e *endWatch) Close() error { return e.r.Close() }

// watchEnd wraps resp's body last, so its errors are the ones the harness
// reads. A call with no timing (a token count) is left as it is.
func watchEnd(resp *http.Response) {
	tm, _ := resp.Request.Context().Value(timingKey{}).(*callTiming)
	if tm == nil {
		return
	}
	resp.Body = &endWatch{r: resp.Body, tm: tm}
}

func (c *callTiming) upstreamCallID(id string) {
	if c == nil || !callIDPattern.MatchString(id) {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.callID = id
}

func (c *callTiming) bodyError(err error) {
	if c == nil {
		return
	}
	class := bodyErrOther
	switch {
	case errors.Is(err, errAnswerCutShort):
		class = bodyErrCutShort
	case errors.Is(err, errAnswerError):
		class = bodyErrErrorEvent
	case errors.Is(err, errGatewayResponseTooLarge):
		class = bodyErrTooLarge
	case errors.Is(err, io.ErrUnexpectedEOF):
		class = bodyErrUnexpectedEOF
	case errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		class = bodyErrCanceled
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.bodyErr == "" {
		c.bodyErr = class
	}
}

func (c *callTiming) headers(status int) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status, c.headersAt = status, time.Now()
}

func (c *callTiming) read(n int) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	if c.firstAt.IsZero() {
		c.firstAt = now
	}
	c.lastAt = now
	c.bytes += int64(n)
}

func (c *callTiming) cut() {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.idleCut = true
}

// log writes the call's one timing line. A field the call never reached is
// -1: headersMs for a call the gateway never answered, firstByteMs and
// lastByteMs for an answer that sent no body. bodyError and gatewayCallId
// appear only when there is one. firstByteMs and bytes count 2xx answers only,
// the ones the idle bound watches; a refusal has its status and headersMs.
func (c *callTiming) log(callLog *slog.Logger, path string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	since := func(t time.Time) int64 {
		if t.IsZero() {
			return -1
		}
		return t.Sub(c.start).Milliseconds()
	}
	attrs := []any{"path", path, "status", c.status,
		"headersMs", since(c.headersAt), "firstByteMs", since(c.firstAt), "lastByteMs", since(c.lastAt),
		"totalMs", time.Since(c.start).Milliseconds(), "bytes", c.bytes, "idleCut", c.idleCut}
	if c.bodyErr != "" {
		attrs = append(attrs, "bodyError", c.bodyErr)
	}
	if c.callID != "" {
		attrs = append(attrs, "gatewayCallId", c.callID)
	}
	callLog.Info("gateway proxy: model call", attrs...)
}
