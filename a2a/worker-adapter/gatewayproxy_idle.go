package workeradapter

import (
	"context"
	"io"
	"log/slog"
	"net/http"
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
	if resp.StatusCode < 200 || resp.StatusCode > 299 || strings.HasSuffix(resp.Request.URL.Path, ":countTokens") {
		return
	}
	cancel, _ := resp.Request.Context().Value(cancelKey{}).(context.CancelFunc)
	if cancel == nil {
		return
	}
	path := resp.Request.URL.Path
	resp.Body = &idleBody{r: resp.Body, d: d, tm: tm, t: time.AfterFunc(d, func() {
		log.Warn("gateway proxy: the model's answer sent nothing for too long; breaking the connection", "path", path, "idle", d.String())
		tm.cut()
		cancel()
	})}
}

// timingKey carries a generation call's callTiming from the request handler
// to ModifyResponse.
type timingKey struct{}

// callTiming is one model call's timing, logged once the call ends (#9058):
// how long the gateway took to send headers and the answer's first byte,
// the whole call, the bytes relayed, and whether the idle bound cut it. It
// holds no request or answer content. A nil *callTiming records nothing.
type callTiming struct {
	mu        sync.Mutex
	start     time.Time
	status    int
	headersAt time.Time
	firstAt   time.Time
	bytes     int64
	idleCut   bool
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
	if c.firstAt.IsZero() {
		c.firstAt = time.Now()
	}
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
// -1: headersMs for a call the gateway never answered, firstByteMs for an
// answer that sent no body. firstByteMs and bytes count 2xx answers only,
// the ones the idle bound watches; a refusal has its status and headersMs.
func (c *callTiming) log(log *slog.Logger, path string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	since := func(t time.Time) int64 {
		if t.IsZero() {
			return -1
		}
		return t.Sub(c.start).Milliseconds()
	}
	log.Info("gateway proxy: model call", "path", path, "status", c.status,
		"headersMs", since(c.headersAt), "firstByteMs", since(c.firstAt),
		"totalMs", time.Since(c.start).Milliseconds(), "bytes", c.bytes, "idleCut", c.idleCut)
}
