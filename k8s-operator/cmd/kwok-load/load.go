// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// A 429 without a Retry-After the generator can read waits this long:
	// the one second k8s-api-proxy itself sends (retryAfterSeconds in its
	// handler.go).
	fallbackRetryAfter = time.Second
	// errorPause follows a request that failed below HTTP, so a proxy that
	// is down costs a worker ten dials a second rather than a spinning core.
	errorPause = 100 * time.Millisecond
	// errorSampleLimit bounds the distinct error strings the result carries,
	// and errorSampleLength each one of them.
	errorSampleLimit  = 5
	errorSampleLength = 200

	dialTimeout         = 10 * time.Second
	dialKeepAlive       = 30 * time.Second
	tlsHandshakeTimeout = 10 * time.Second
	// idleConnTimeout only has to outlast the longest wait between two
	// requests of one worker, a Retry-After at its cap, so that a wait never
	// costs the connection.
	idleConnTimeout = 5 * time.Minute

	schemeHTTP  = "http"
	schemeHTTPS = "https"

	headerUserAgent      = "User-Agent"
	headerAuthorization  = "Authorization"
	headerAcceptEncoding = "Accept-Encoding"
	headerRetryAfter     = "Retry-After"
	bearerPrefix         = "Bearer "
	encodingGzip         = "gzip"
	userAgent            = programName

	querySeparatorFirst = "?"
	querySeparatorNext  = "&"
	pathPrefix          = "/"
	fragmentMarker      = "#"
	// firstWorkerIndex is the index of the first worker; validateTargets compares
	// its request with the next worker's.
	firstWorkerIndex = 0

	// proxyMessagePrefix opens the message of every Status k8s-api-proxy
	// writes itself (messagePrefix in its policy.go;
	// tests/test_scale_lane_wiring.py holds the two equal). A 429 whose body
	// carries it is the proxy's own refusal; one without it was relayed from
	// the API server, whose priority and fairness answers 429 as well.
	proxyMessagePrefix = "kube-proxy rejected request: "
	// refusalBodyLimit is how much of a 429's body is kept to look for that
	// prefix; a Status is a few hundred bytes. The rest is discarded unread.
	refusalBodyLimit = 4 << 10

	statusClassDivisor = 100
	statusClass2xx     = 2
	statusClass3xx     = 3
	statusClass4xx     = 4
	statusClass5xx     = 5
)

// config is one run: the flags, and wait, the seam the tests replace so that
// none of them sleeps.
type config struct {
	// baseURL is the proxy's URL with the cluster's path prefix, as the
	// sweep's kubeconfig carries it: https://127.0.0.1:<port>/clusters/<id>.
	baseURL string
	// paths are the requests, each a path and query appended to baseURL; a
	// worker makes them in order, over and over.
	paths   []string
	workers int
	// duration is the run's length. A request in flight when it ends is cut
	// off.
	duration time.Duration
	// maxRequests ends the run once that many requests have been started;
	// zero leaves the duration as the only end.
	maxRequests int64
	tokenFile   string
	caFile      string
	// distinctQuery, when set, is appended to every request with the
	// worker's index after it, so no two workers send the same request and
	// the proxy cannot answer them from one upstream fetch.
	distinctQuery string
	// acceptGzip asks for gzip as the CLI does. The body is discarded as it
	// arrives, never decoded.
	acceptGzip bool
	// maxRetries is how many times one request is sent again after a 429.
	maxRetries int
	// retryAfterCap bounds how long one Retry-After is honoured.
	retryAfterCap time.Duration
	// wait blocks for d or until ctx ends, returning ctx's error then.
	wait func(ctx context.Context, d time.Duration) error
	// transport builds the one transport of the run; newTransport outside
	// the tests, which count its calls.
	transport func(config) (*http.Transport, error)
}

// statusClasses counts completed requests by the class of their final status.
type statusClasses struct {
	Class2xx int64 `json:"2xx"`
	Class3xx int64 `json:"3xx"`
	Class4xx int64 `json:"4xx"`
	Class5xx int64 `json:"5xx"`
	Other    int64 `json:"other"`
}

// result is the JSON object a run prints. Every request a worker started
// ends as exactly one of RequestsCompleted, ExhaustedAfterRetries, Errors
// and CutOff.
type result struct {
	Workers         int     `json:"workers"`
	DurationSeconds float64 `json:"duration_seconds"`
	WallSeconds     float64 `json:"wall_seconds"`
	// Attempts counts HTTP responses received, the 429s among them.
	Attempts int64 `json:"attempts"`
	// RequestsCompleted counts requests answered with anything but a 429
	// and read to the end of the body, whatever the status; ByStatusClass
	// splits them. Only its 2xx are reads the proxy served.
	RequestsCompleted int64         `json:"requests_completed"`
	ByStatusClass     statusClasses `json:"by_status_class"`
	// Refusals counts the proxy's own 429 responses, each attempt of each
	// request; Upstream429 the 429s that do not carry the proxy's message,
	// which the API server sent and the proxy relayed. Both are retried.
	Refusals    int64 `json:"refusals"`
	Upstream429 int64 `json:"upstream_429"`
	// ExhaustedAfterRetries counts requests still answered 429, by either,
	// once their retries were spent.
	ExhaustedAfterRetries int64 `json:"exhausted_after_retries"`
	// Errors counts requests that failed below HTTP while the run was still
	// going: a refused dial, a reset, a body that broke off.
	Errors       int64    `json:"errors"`
	ErrorSamples []string `json:"error_samples"`
	// CutOff counts requests the end of the run interrupted, in flight or
	// waiting out a Retry-After.
	CutOff int64 `json:"cut_off"`
	// BytesRead counts the bodies read to their end, refusals included;
	// BytesIncomplete what arrived of a body that an error or the end of
	// the run broke off.
	BytesRead       int64 `json:"bytes_read"`
	BytesIncomplete int64 `json:"bytes_incomplete"`
	// RequestsPerSecond2xx is the 2xx completions over the wall time. A
	// request answered 4xx or 5xx is often answered faster than a page is
	// served, so it counts toward neither the rate nor the latencies.
	RequestsPerSecond2xx float64 `json:"requests_per_second_2xx"`
	// Latency2xxMS times the attempt that completed a request with a 2xx,
	// from sending it to the end of its body. LatencyIncludingRetriesMS
	// times a request from its first attempt, refusals and their waits
	// included, for the requests that ended in a 2xx and for those that
	// spent their retries; without the latter the slowest requests would
	// leave the series as refusals grew. Requests cut off, failed below
	// HTTP or answered another status are in neither.
	Latency2xxMS              latencySummary `json:"latency_2xx_ms"`
	LatencyIncludingRetriesMS latencySummary `json:"latency_including_retries_ms"`
}

// errorSamples keeps the first few distinct error strings of a run.
type errorSamples struct {
	mu   sync.Mutex
	seen map[string]bool
	list []string
}

func (s *errorSamples) add(err error) {
	text := errorText(err)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.seen[text] || len(s.list) >= errorSampleLimit {
		return
	}
	s.seen[text] = true
	s.list = append(s.list, text)
}

// errorText is the error without the request's URL, which differs per worker
// and would make every worker's copy of one failure a sample of its own.
func errorText(err error) string {
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		err = urlErr.Err
	}
	text := err.Error()
	if len(text) > errorSampleLength {
		text = text[:errorSampleLength]
	}
	return text
}

// tally is one worker's counts, merged into the result when it stops.
type tally struct {
	attempts, completed, refusals, upstream429, exhausted, errors, cutOff int64
	bytes, bytesIncomplete                                                int64
	classes                                                               statusClasses
	latency, latencyWithRetries                                           histogram
}

func (c *statusClasses) count(status int) {
	switch status / statusClassDivisor {
	case statusClass2xx:
		c.Class2xx++
	case statusClass3xx:
		c.Class3xx++
	case statusClass4xx:
		c.Class4xx++
	case statusClass5xx:
		c.Class5xx++
	default:
		c.Other++
	}
}

func (c *statusClasses) merge(other statusClasses) {
	c.Class2xx += other.Class2xx
	c.Class3xx += other.Class3xx
	c.Class4xx += other.Class4xx
	c.Class5xx += other.Class5xx
	c.Other += other.Other
}

// worker is one caller: its own requests and counts over the shared client.
type worker struct {
	cfg     config
	client  *http.Client
	bearer  string
	targets []string
	started *atomic.Int64
	samples *errorSamples
	tally   tally
}

func (c config) validate() error {
	switch {
	case c.baseURL == "":
		return errors.New("--base-url is required")
	case len(c.paths) == 0:
		return errors.New("at least one --path is required")
	case c.workers <= 0:
		return errors.New("--workers must be greater than zero")
	case c.duration <= 0:
		return errors.New("--duration must be greater than zero")
	case c.maxRequests < 0:
		return errors.New("--max-requests must not be negative")
	case c.maxRetries < 0:
		return errors.New("--max-retries must not be negative")
	case c.retryAfterCap <= 0:
		return errors.New("--retry-after-cap must be greater than zero")
	}
	base, err := url.Parse(c.baseURL)
	if err != nil {
		return fmt.Errorf("--base-url: %w", err)
	}
	if (base.Scheme != schemeHTTP && base.Scheme != schemeHTTPS) || base.Host == "" {
		return fmt.Errorf("--base-url %q must be an http or https URL with a host", c.baseURL)
	}
	// A bare trailing "?" parses to ForceQuery with an empty RawQuery, and a
	// bare "#" to nothing at all; either would turn every --path into the
	// base URL's query or fragment.
	if base.RawQuery != "" || base.ForceQuery || strings.Contains(c.baseURL, fragmentMarker) {
		return fmt.Errorf("--base-url %q must not carry a query or a fragment", c.baseURL)
	}
	for _, path := range c.paths {
		if !strings.HasPrefix(path, pathPrefix) {
			return fmt.Errorf("--path %q must start with %s", path, pathPrefix)
		}
		// net/http drops a fragment, and --distinct-query is appended after
		// the path, so a fragment would swallow it and every worker would
		// send the same request.
		if strings.Contains(path, fragmentMarker) {
			return fmt.Errorf("--path %q must not carry a fragment (%s)", path, fragmentMarker)
		}
		if _, err := url.Parse(c.baseURL + path); err != nil {
			return fmt.Errorf("--path %q: %w", path, err)
		}
	}
	if strings.Contains(c.distinctQuery, fragmentMarker) {
		return fmt.Errorf("--distinct-query %q must not carry a fragment (%s)", c.distinctQuery, fragmentMarker)
	}
	return c.validateTargets()
}

// validateTargets checks what the flags add up to, not each flag: targetURL
// joins strings, so this parses the request two workers would make for each
// path as net/http will, and refuses a run whose requests carry a fragment
// (which is never sent) or, with --distinct-query, are the same for both.
func (c config) validateTargets() error {
	for _, path := range c.paths {
		first, err := url.Parse(c.targetURL(path, firstWorkerIndex))
		if err != nil {
			return fmt.Errorf("--path %q: the request URL does not parse: %w", path, err)
		}
		second, err := url.Parse(c.targetURL(path, firstWorkerIndex+1))
		if err != nil {
			return fmt.Errorf("--path %q: the request URL does not parse: %w", path, err)
		}
		if first.Fragment != "" || second.Fragment != "" {
			return fmt.Errorf("--path %q: the request URL carries a fragment, which is never sent", path)
		}
		if c.distinctQuery != "" && first.RequestURI() == second.RequestURI() {
			return fmt.Errorf("--path %q with --distinct-query %q: two workers would send the same request", path, c.distinctQuery)
		}
	}
	return nil
}

// targetURL is the request the worker of that index makes for path.
func (c config) targetURL(path string, workerIndex int) string {
	target := strings.TrimRight(c.baseURL, pathPrefix) + path
	if c.distinctQuery == "" {
		return target
	}
	separator := querySeparatorFirst
	if strings.Contains(path, querySeparatorFirst) {
		separator = querySeparatorNext
	}
	return target + separator + c.distinctQuery + strconv.Itoa(workerIndex)
}

// newTransport is the one transport every worker shares.
//
// MaxIdleConnsPerHost is the worker count: the default of two would close
// the connection of every worker past the second each time it went idle
// between two requests, and the run would measure handshakes. MaxIdleConns is
// the same number, since there is one host. MaxConnsPerHost is the worker
// count as well: a worker has one request in flight at a time, so the run
// never needs more, and with the cap a fault that broke reuse would show as
// workers queueing for a connection, not as a burst of dials.
//
// HTTP/2 is off (the empty TLSNextProto map). Over HTTP/2 every worker would
// be a stream on one TCP connection, bounded by the server's stream limit
// and one flow-control window, which is a limit of the generator; N
// connections, one per worker, are N callers as the proxy's listener sees
// them. The CLI negotiates HTTP/2, one connection per process.
//
// Compression is the transport's to leave alone: a worker sets
// Accept-Encoding itself when asked to, and then the transport does not
// decode the body, so discarding it costs the generator no inflate.
func newTransport(cfg config) (*http.Transport, error) {
	tlsConfig := &tls.Config{MinVersion: tls.VersionTLS12}
	if cfg.caFile != "" {
		pem, err := os.ReadFile(cfg.caFile) // #nosec G304 -- the CA bundle the command line names; reading it is the point
		if err != nil {
			return nil, fmt.Errorf("CA file: %w", err)
		}
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM(pem) {
			return nil, fmt.Errorf("CA file %s holds no PEM certificate", cfg.caFile)
		}
		tlsConfig.RootCAs = pool
	}
	return &http.Transport{
		DialContext:         (&net.Dialer{Timeout: dialTimeout, KeepAlive: dialKeepAlive}).DialContext,
		TLSClientConfig:     tlsConfig,
		TLSHandshakeTimeout: tlsHandshakeTimeout,
		TLSNextProto:        map[string]func(string, *tls.Conn) http.RoundTripper{},
		MaxIdleConns:        cfg.workers,
		MaxIdleConnsPerHost: cfg.workers,
		MaxConnsPerHost:     cfg.workers,
		IdleConnTimeout:     idleConnTimeout,
		DisableCompression:  true,
	}, nil
}

// readBearer is the token file's content without surrounding whitespace, or
// empty when no file is named.
func readBearer(path string) (string, error) {
	if path == "" {
		return "", nil
	}
	raw, err := os.ReadFile(path) // #nosec G304 -- the token file the command line names; reading it is the point
	if err != nil {
		return "", fmt.Errorf("token file: %w", err)
	}
	bearer := strings.TrimSpace(string(raw))
	if bearer == "" {
		return "", fmt.Errorf("token file %s is empty", path)
	}
	return bearer, nil
}

// waitFor is config.wait outside the tests.
func waitFor(ctx context.Context, d time.Duration) error {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

// run drives cfg.workers workers over one transport until cfg.duration has
// passed, ctx ends or cfg.maxRequests requests have been started, and
// returns what they counted. The error is a run that could not start.
func run(ctx context.Context, cfg config) (result, error) {
	if err := cfg.validate(); err != nil {
		return result{}, err
	}
	if cfg.wait == nil {
		cfg.wait = waitFor
	}
	if cfg.transport == nil {
		cfg.transport = newTransport
	}
	bearer, err := readBearer(cfg.tokenFile)
	if err != nil {
		return result{}, err
	}
	transport, err := cfg.transport(cfg)
	if err != nil {
		return result{}, err
	}
	defer transport.CloseIdleConnections()
	client := &http.Client{
		Transport: transport,
		// A redirect is an answer to count, not a second request to make.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}

	ctx, cancel := context.WithTimeout(ctx, cfg.duration)
	defer cancel()
	var started atomic.Int64
	samples := &errorSamples{seen: map[string]bool{}}
	workers := make([]*worker, cfg.workers)
	var wg sync.WaitGroup
	start := time.Now()
	for i := range workers {
		targets := make([]string, len(cfg.paths))
		for j, path := range cfg.paths {
			targets[j] = cfg.targetURL(path, i)
		}
		workers[i] = &worker{cfg: cfg, client: client, bearer: bearer, targets: targets, started: &started, samples: samples}
		wg.Add(1)
		go func(w *worker) {
			defer wg.Done()
			w.loop(ctx)
		}(workers[i])
	}
	wg.Wait()
	wall := time.Since(start)

	r := result{Workers: cfg.workers, DurationSeconds: cfg.duration.Seconds(), WallSeconds: wall.Seconds(), ErrorSamples: []string{}}
	var latency, latencyWithRetries histogram
	for _, w := range workers {
		r.Attempts += w.tally.attempts
		r.RequestsCompleted += w.tally.completed
		r.Refusals += w.tally.refusals
		r.Upstream429 += w.tally.upstream429
		r.ExhaustedAfterRetries += w.tally.exhausted
		r.Errors += w.tally.errors
		r.CutOff += w.tally.cutOff
		r.BytesRead += w.tally.bytes
		r.BytesIncomplete += w.tally.bytesIncomplete
		r.ByStatusClass.merge(w.tally.classes)
		latency.merge(&w.tally.latency)
		latencyWithRetries.merge(&w.tally.latencyWithRetries)
	}
	r.ErrorSamples = append(r.ErrorSamples, samples.list...)
	if wall > 0 {
		r.RequestsPerSecond2xx = float64(r.ByStatusClass.Class2xx) / wall.Seconds()
	}
	r.Latency2xxMS = latency.summary()
	r.LatencyIncludingRetriesMS = latencyWithRetries.summary()
	return r, nil
}

// loop makes the worker's requests in order until the run ends.
func (w *worker) loop(ctx context.Context) {
	for i := 0; ctx.Err() == nil; i++ {
		if w.cfg.maxRequests > 0 && w.started.Add(1) > w.cfg.maxRequests {
			return
		}
		w.request(ctx, w.targets[i%len(w.targets)])
	}
}

// request makes one request, sending it again after each 429 until it is
// answered otherwise or the retries are spent, and counts how it ended.
func (w *worker) request(ctx context.Context, target string) {
	start := time.Now()
	for attempt := 0; ; attempt++ {
		attemptStart := time.Now()
		a, err := w.attempt(ctx, target)
		if err != nil {
			w.tally.bytesIncomplete += a.bytes
			if ctx.Err() != nil {
				w.tally.cutOff++
				return
			}
			w.tally.errors++
			w.samples.add(err)
			// The pause ends early only with the run, which the loop sees.
			_ = w.cfg.wait(ctx, errorPause)
			return
		}
		w.tally.bytes += a.bytes
		w.tally.attempts++
		if a.status != http.StatusTooManyRequests {
			w.tally.completed++
			w.tally.classes.count(a.status)
			if a.status/statusClassDivisor == statusClass2xx {
				now := time.Now()
				w.tally.latency.record(now.Sub(attemptStart))
				w.tally.latencyWithRetries.record(now.Sub(start))
			}
			return
		}
		if a.proxyRefusal {
			w.tally.refusals++
		} else {
			w.tally.upstream429++
		}
		if attempt >= w.cfg.maxRetries {
			w.tally.exhausted++
			w.tally.latencyWithRetries.record(time.Since(start))
			return
		}
		if err := w.cfg.wait(ctx, boundedRetryAfter(a.retryAfter, w.cfg.retryAfterCap)); err != nil {
			w.tally.cutOff++
			return
		}
	}
}

// answer is one response: its status, its Retry-After, whether it is a 429
// of the proxy's own, and the body bytes that arrived.
type answer struct {
	status       int
	retryAfter   string
	proxyRefusal bool
	bytes        int64
}

// attempt sends target once and reads the body to its end, discarding it;
// of a 429 it keeps the first refusalBodyLimit bytes long enough to tell
// whose it is. The error is the transport's or the body's, never a status,
// and the answer then carries only the bytes that arrived.
func (w *worker) attempt(ctx context.Context, target string) (answer, error) {
	// #nosec G704 -- the URL is the operator's own --base-url and --path, the proxy under test on loopback
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return answer{}, err
	}
	req.Header.Set(headerUserAgent, userAgent)
	if w.bearer != "" {
		req.Header.Set(headerAuthorization, bearerPrefix+w.bearer)
	}
	if w.cfg.acceptGzip {
		req.Header.Set(headerAcceptEncoding, encodingGzip)
	}
	resp, err := w.client.Do(req) // #nosec G704 -- same URL as above
	if err != nil {
		return answer{}, err
	}
	a := answer{status: resp.StatusCode, retryAfter: resp.Header.Get(headerRetryAfter)}
	var readErr error
	if a.status == http.StatusTooManyRequests {
		var head []byte
		head, readErr = io.ReadAll(io.LimitReader(resp.Body, refusalBodyLimit))
		a.bytes += int64(len(head))
		a.proxyRefusal = bytes.Contains(head, []byte(proxyMessagePrefix))
	}
	if readErr == nil {
		// The body is read to EOF before Close so the connection goes back
		// to the pool for this worker's next request.
		var n int64
		n, readErr = io.Copy(io.Discard, resp.Body)
		a.bytes += n
	}
	closeErr := resp.Body.Close()
	if readErr != nil {
		return answer{bytes: a.bytes}, readErr
	}
	if closeErr != nil {
		return answer{bytes: a.bytes}, closeErr
	}
	return a, nil
}

// boundedRetryAfter is how long a 429 with that Retry-After is waited out:
// its whole seconds, at most limit, or fallbackRetryAfter when the header is
// absent or not a count of seconds.
func boundedRetryAfter(header string, limit time.Duration) time.Duration {
	wait := fallbackRetryAfter
	if seconds, err := strconv.Atoi(strings.TrimSpace(header)); err == nil && seconds >= 0 {
		// Compared in seconds, so a huge header cannot overflow a Duration.
		if time.Duration(seconds) >= limit/time.Second+1 {
			return limit
		}
		wait = time.Duration(seconds) * time.Second
	}
	return min(wait, limit)
}
