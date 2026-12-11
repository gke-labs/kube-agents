package k8sapiproxy

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httputil"
	"net/url"
	"slices"
	"sync"
	"time"

	"go.opentelemetry.io/otel/trace"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apiserver/pkg/endpoints/request"
)

const (
	authFailedMessage      = messagePrefix + "caller authentication failed"
	authUnavailableMessage = messagePrefix + "caller authentication is unavailable; retry"
	unclassifiedMessage    = messagePrefix + "the request path could not be classified"
	throttledMessage       = messagePrefix + "too many requests in flight; retry"
	upstreamFailed         = "kube-proxy could not reach cluster %q"

	// flushImmediately streams each upstream write to the caller, which watch and log
	// follow need.
	flushImmediately = -1

	// HealthzPath is the unauthenticated health probe path for the proxy itself.
	HealthzPath = "/_kube_proxy/healthz"

	// headerRetryAfter on a 429 is what client-go waits on before it retries, so a throttled
	// kubectl backs off and retries without the caller seeing the 429.
	headerRetryAfter  = "Retry-After"
	retryAfterSeconds = "1"

	// proxyBufferSize is the copy buffer size for httputil.ReverseProxy.BufferPool, replacing
	// the per-request 32 KiB allocation with a pooled 64 KiB buffer.
	proxyBufferSize = 64 << 10
)

// Config configures NewHandler.
type Config struct {
	// Authenticator verifies the caller of each request. Required.
	Authenticator CallerAuthenticator
	// Upstream forwards an approved request to its target cluster. Required.
	Upstream UpstreamTransport
	// Policy decides which requests are forwarded. Its Mode must be set.
	Policy Policy
	// Audit receives an AuditEvent for every request; NewSlogAuditSink(Logger) when nil.
	Audit AuditSink
	// Logger receives the reverse proxy's own errors, such as a response body that failed to
	// copy, and the warning about a CallerLimits group that can fill MaxInFlight;
	// slog.Default() when nil.
	Logger *slog.Logger
	// Metrics records Prometheus metrics for requests, rejections, and Secret redactions; optional.
	// Give each handler its own: the slot-capacity gauge holds one handler's MaxInFlight, so
	// two handlers sharing a Metrics would report the last one's capacity beside both's use.
	Metrics *Metrics
	// TracerProvider emits OpenTelemetry server and upstream client spans; optional.
	TracerProvider trace.TracerProvider
	// Cache configures HTTP response caching and in-flight request coalescing; disabled when nil.
	Cache *CacheConfig
	// Exclusions refuses every request to a cluster spec.scope.exclude.clusters names,
	// before policy, cache or upstream; nil excludes nothing.
	Exclusions *Exclusions
	// Holds refuses every request to a cluster spec.hold names, at the same point;
	// nil holds nothing.
	Holds *Holds
	// Streams tracks the long-running requests the handler forwards, by caller, so the
	// embedder can end those of a caller it revokes (Streams.Close); nil tracks none.
	Streams *Streams
	// Authorize decides whether an authenticated caller may make this request, for a rule
	// the embedder owns, such as one that binds a caller to the clusters it may reach. It
	// runs on every request that names a cluster and classifies as an API request: after
	// Exclusions and Holds, and before Policy, the response cache, in-flight coalescing and
	// the upstream, so a refused caller is never served a response fetched for another. Nil
	// authorizes every request.
	//
	// Any non-nil error refuses the request with 403 Forbidden, audited as refused; there
	// is no "could not decide" answer, so a hook that depends on something unavailable fails
	// closed. The error is recorded in the audit event and not shown to the caller, except
	// for an AuthorizeError, whose Reason and Message are used. On a discovery path the
	// refusal is plain text, as a scope refusal is. A hook that panics refuses the request
	// the same way, with the panic value in the audit event only.
	//
	// The hook does not hide a cluster's scope state: route validation, Exclusions, Holds
	// and classification answer first, so a caller the hook would refuse still gets those
	// refusals, a hold's reason text included. An embedder that must keep that from
	// unauthorized callers cannot rely on the hook for it.
	//
	// The hook is called on the request's goroutine and must be safe for concurrent use. It
	// runs before the request is counted for CallerLimits or takes a MaxInFlight slot and
	// gets no deadline beyond the request's context, so a hook that does I/O must bound it
	// itself.
	Authorize func(AuthorizeAttributes) error
	// ExtraCallerHeaders names request headers the handler strips before forwarding, on
	// every path (plain, watch and upgrade), besides the ones it always strips: headers
	// that carry a caller's identity or credential to the Authenticator or to Authorize and
	// that the upstream must not see. Both still read them: they run on the request as
	// received. A name matches a whole header name, in any case, never a prefix or a
	// pattern. An entry that is empty, is not an HTTP header name, or is one of Host,
	// Content-Length, Transfer-Encoding, Connection and Upgrade is an error: net/http and
	// the handler manage those themselves.
	ExtraCallerHeaders []string
	// UserAgentSuffix, when non-empty, is appended (space-separated) to the outbound
	// User-Agent header of every forwarded request after caller header sanitization, or set
	// as the outbound User-Agent when the caller sent none. Preserving the caller's leading
	// product token keeps API server client-skew checks and audit-log classifiers working.
	// AuditEvent.UserAgent continues to record the caller's incoming User-Agent. An invalid
	// value (control characters, leading/trailing spaces, or over 128 bytes) is an error
	// from NewHandler. Empty leaves outbound User-Agent unchanged.
	UserAgentSuffix string
	// CallerPartition names the upstream credential an authenticated caller's requests use,
	// for an Upstream that chooses a credential per caller or tenant. Its value is part of
	// the cache key and the in-flight coalescing key, so requests share a cached response or
	// an upstream fetch only within one partition, and the Upstream reads it with
	// PartitionFromContext. Nil puts every caller in one partition: the handler then shares
	// responses across callers, which is safe only when the Upstream uses one credential.
	// It runs once per authenticated request, refused ones included, with a non-nil caller,
	// and must not panic.
	CallerPartition func(*CallerIdentity) string
	// MaxInFlight caps the forwarded requests in flight; one over it is answered 429 with
	// Retry-After. Each in-flight response holds upstream buffers in the proxy, so the cap
	// bounds its memory. Watches and long-running subresources do not count. Zero is no cap.
	MaxInFlight int
	// CallerLimits bounds what one caller may have open at once, so that a single caller can
	// neither fill MaxInFlight, which every caller shares, nor open watches without end,
	// which MaxInFlight does not count; and, through CallerLimits.Group, what a set of
	// callers may have open between them. It is asked on every request that reaches the
	// MaxInFlight check, and a caller that is at the limit for the request's kind, or whose
	// group is, is answered 429 with Retry-After, as MaxInFlight answers, audited as
	// throttled with the rejection reason ReasonCallerInFlightLimit,
	// ReasonCallerLongRunningLimit, ReasonCallerGroupInFlightLimit or
	// ReasonCallerGroupLongRunningLimit. Nil limits no caller, and so does a zero
	// CallerLimits for the callers it is returned for.
	//
	// The check runs after Authorize and Policy, so a request they refuse counts for
	// nothing, and before the MaxInFlight slot, so a caller at its own limit never takes a
	// shared one. A request is counted until the handler finishes it: when the response has
	// been copied, when a watch or a log follow ends or its caller disconnects, and when an
	// upgraded connection closes. One answered from the response cache or joined to
	// another's fetch is counted like any other, as MaxInFlight counts it.
	//
	// Callers are told apart by CallerIdentity.Username, or by CallerLimits.Key when the
	// func sets one. The partition is not part of the default: it names an upstream
	// credential, usually one many callers share, and a caller whose requests fall in
	// several partitions would get the limit once for each. An embedder whose authenticators
	// can give two principals one username, or that wants a count per pod of one
	// ServiceAccount, sets the Key.
	//
	// The func runs on the request's goroutine with the authenticated caller, which it must
	// not modify. It must be safe for concurrent use, must not block and must not panic. Its
	// answer may differ from one request to the next: a lowered limit turns new requests
	// away and leaves the open ones alone.
	CallerLimits func(*CallerIdentity) CallerLimits
	// DefaultClusterID routes requests without a /clusters/<id> prefix to that cluster ID
	// in single-upstream deployments. Empty requires a /clusters/<id> prefix on every path.
	DefaultClusterID string
	// ConnectFailureTTL, when positive, makes the handler answer a cluster's requests
	// without calling Upstream, for that long, once Upstream has failed to connect to it
	// (an *UpstreamConnectError) twice: the second attempt begun after the first was seen
	// to fail, within a minute of it, and with no sign from the cluster between. The
	// answer is the same 502 as the failure itself, audited as an upstream error with the
	// reason ReasonUpstreamFailFast. A cluster that cannot be reached then holds one
	// MaxInFlight slot, its probe's, and not one per request. After the window one request
	// is forwarded as the probe, and the rest are still answered here until a probe gives
	// a sign or ends; a probe silent for a whole window is joined by another. A sign that
	// the cluster is reachable, which is a response of any status or a newly established
	// connection, ends the window and the count; a probe that fails to connect starts the
	// next window. No other failure seen while a window is open lengthens it, and a probe
	// is admitted at most one window after the one before, so a cluster that came back is
	// refused for less than two windows and the time a probe takes to connect. It is kept per
	// cluster and partition, in this handler only, and no response is ever replayed.
	//
	// Zero, the default, and any negative value turn it off: the handler then forwards
	// every request and RoundTripUpstream is a plain round trip. Turning it on trades a
	// short failure of something that is not the cluster, such as an egress proxy or a
	// resolver, for up to a window of refusals after it recovers.
	ConnectFailureTTL time.Duration
}

// auditEventKey carries the request's *AuditEvent to the transport and the error handler.
type auditEventKey struct{}

// proxyBufferPool implements httputil.BufferPool backed by a sync.Pool of fixed-size
// buffers so reverse-proxied responses reuse copy buffers across requests.
type proxyBufferPool struct {
	pool sync.Pool
}

func (p *proxyBufferPool) Get() []byte {
	if v := p.pool.Get(); v != nil {
		return v.(*[proxyBufferSize]byte)[:]
	}
	return new([proxyBufferSize]byte)[:]
}

func (p *proxyBufferPool) Put(b []byte) {
	if cap(b) != proxyBufferSize {
		return
	}
	b = b[:proxyBufferSize]
	p.pool.Put((*[proxyBufferSize]byte)(b))
}

type handler struct {
	authenticator    CallerAuthenticator
	exclusions       *Exclusions
	holds            *Holds
	authorize        func(AuthorizeAttributes) error
	extraHeaders     map[string]struct{}
	userAgentSuffix  string
	policy           Policy
	defaultClusterID string
	audit            AuditSink
	metrics          *Metrics
	tracerProvider   trace.TracerProvider
	cache            *responseCache
	partition        func(*CallerIdentity) string
	factory          *request.RequestInfoFactory
	proxy            *httputil.ReverseProxy
	// slots holds one token per counted request in flight; nil when there is no cap.
	slots chan struct{}
	// callers counts each limited caller's open requests; nil when Config.CallerLimits is.
	callers *callerLimiter
	// streams is Config.Streams.
	streams *Streams
	// connectFailures answers for a cluster whose last connection attempts failed; nil
	// unless Config.ConnectFailureTTL is positive.
	connectFailures *connectFailures
}

// NewHandler returns an http.Handler that authenticates the caller, resolves the target
// cluster from the path, asks cfg.Authorize when set, evaluates cfg.Policy against the API
// server's classification of the request, strips caller credentials and identity headers,
// and forwards the request through cfg.Upstream.
func NewHandler(cfg Config) (http.Handler, error) {
	if cfg.Authenticator == nil {
		return nil, errors.New("k8sapiproxy: Config.Authenticator is required")
	}
	if cfg.Upstream == nil {
		return nil, errors.New("k8sapiproxy: Config.Upstream is required")
	}
	if !cfg.Policy.Mode.valid() {
		return nil, fmt.Errorf("k8sapiproxy: invalid Config.Policy.Mode %q", cfg.Policy.Mode)
	}
	if cfg.MaxInFlight < 0 {
		return nil, fmt.Errorf("k8sapiproxy: Config.MaxInFlight %d is negative", cfg.MaxInFlight)
	}
	if cfg.DefaultClusterID != "" && !validClusterID.MatchString(cfg.DefaultClusterID) {
		return nil, fmt.Errorf("k8sapiproxy: invalid Config.DefaultClusterID %q", cfg.DefaultClusterID)
	}
	extraCallerHeaders, err := newExtraCallerHeaders(cfg.ExtraCallerHeaders)
	if err != nil {
		return nil, err
	}
	if err := ValidateUserAgentSuffix(cfg.UserAgentSuffix); err != nil {
		return nil, fmt.Errorf("k8sapiproxy: Config.UserAgentSuffix %w", err)
	}
	var slots chan struct{}
	if cfg.MaxInFlight > 0 {
		slots = make(chan struct{}, cfg.MaxInFlight)
	}

	logger := cfg.Logger
	if logger == nil {
		logger = slog.Default()
	}
	audit := cfg.Audit
	if audit == nil {
		audit = NewSlogAuditSink(logger)
	}

	upstream := cfg.Upstream
	metrics := cfg.Metrics
	metrics.setSlotsCapacity(cfg.MaxInFlight)
	tp := cfg.TracerProvider
	cache := newResponseCache(cfg.Cache, metrics)
	// nil unless Config.ConnectFailureTTL is positive. Everything it does below sits behind
	// that check, so a handler without it forwards exactly as before.
	failures := newConnectFailures(cfg.ConnectFailureTTL)
	baseRoundTrip := func(req *http.Request) (resp *http.Response, err error) {
		ev := eventFrom(req)
		var (
			key      upstreamKey
			attempt  *connectAttempt
			returned bool
		)
		if failures != nil {
			key = upstreamKey{clusterID: ev.ClusterID}
			key.partition, _ = PartitionFromContext(req.Context())
			var last error
			if attempt, last = failures.admit(key); last != nil {
				return nil, &failFastError{clusterID: ev.ClusterID, ttl: failures.ttl, last: last}
			}
			// Deferred, so that a round trip that panics still lets go of the probe.
			defer func() {
				if !returned {
					failures.observe(key, attempt, errRoundTripUnfinished)
					return
				}
				failures.observe(key, attempt, err)
			}()
		}
		upCtx, upSpan := startUpstreamSpan(req.Context(), tp, ev.ClusterID, req.Method)
		defer upSpan.End()
		if failures != nil {
			upCtx = failures.watch(upCtx, key, attempt)
		}
		resp, err = upstream.RoundTripCluster(upCtx, ev.ClusterID, req.WithContext(upCtx))
		returned = true
		// Redacting here rather than in ModifyResponse keeps the plan off resp.Request,
		// which a transport may replace with a request of its own.
		if plan, ok := req.Context().Value(secretRedactionKey{}).(*secretRedaction); ok && resp != nil {
			if redactSecretResponse(resp, plan, func(cause error) { ev.Err = cause }) {
				metrics.recordSecretRedaction(SecretActionPayloadScrubbed)
			}
		}
		if plan, ok := req.Context().Value(nodeMetadataRedactionKey{}).(*nodeMetadataRedaction); ok && resp != nil {
			redactNodeMetadataResponse(resp, plan, func(cause error) { ev.Err = cause })
		}
		return resp, err
	}
	return &handler{
		authenticator:    cfg.Authenticator,
		exclusions:       cfg.Exclusions,
		holds:            cfg.Holds,
		authorize:        cfg.Authorize,
		extraHeaders:     extraCallerHeaders,
		userAgentSuffix:  cfg.UserAgentSuffix,
		policy:           cfg.Policy,
		defaultClusterID: cfg.DefaultClusterID,
		audit:            audit,
		metrics:          metrics,
		tracerProvider:   tp,
		cache:            cache,
		partition:        cfg.CallerPartition,
		factory:          NewRequestInfoFactory(),
		slots:            slots,
		callers:          newCallerLimiter(cfg.CallerLimits, cfg.MaxInFlight, logger),
		streams:          cfg.Streams,
		connectFailures:  failures,
		proxy: &httputil.ReverseProxy{
			// Rewrite rather than Director: the reverse proxy then also drops the caller's
			// Forwarded, X-Forwarded-For, X-Forwarded-Host and X-Forwarded-Proto headers. The
			// outbound URL keeps only the path and query, so a scheme, host or userinfo from an
			// absolute-form request URI never reaches the transport.
			Rewrite: func(pr *httputil.ProxyRequest) {
				pr.Out.Host = ""
				pr.Out.URL = &url.URL{Path: pr.In.URL.Path, RawQuery: pr.In.URL.RawQuery}
			},
			Transport: roundTripperFunc(func(req *http.Request) (*http.Response, error) {
				if cache != nil {
					return cache.roundTrip(req, baseRoundTrip)
				}
				return baseRoundTrip(req)
			}),
			BufferPool:    &proxyBufferPool{},
			FlushInterval: flushImmediately,
			// The transport's error goes to the audit event, not to the caller: it can name
			// the upstream endpoint.
			ErrorHandler: func(w http.ResponseWriter, req *http.Request, err error) {
				ev := eventFrom(req)
				ev.Err = err
				switch {
				case errors.Is(context.Cause(req.Context()), ErrStreamClosed) && !isHijacked(w):
					// Streams.Close ended the stream before the upstream answered: the caller
					// gets what a stream Close reached before it was tracked gets.
					ev.Outcome = OutcomeCanceled
					writeStatus(w, http.StatusUnauthorized, metav1.StatusReasonUnauthorized, authFailedMessage)
					return
				case req.Context().Err() != nil:
					ev.Outcome = OutcomeCanceled
				case isHijacked(w):
					// The upgrade failed after the connection was handed over, so there is no
					// response left to write.
					ev.Outcome = OutcomeAborted
					return
				default:
					ev.Outcome = OutcomeUpstreamError
					var failedFast *failFastError
					if errors.As(err, &failedFast) {
						ev.Reason = ReasonUpstreamFailFast
						metrics.recordUpstreamFailFast()
					}
				}
				writeStatus(w, http.StatusBadGateway, metav1.StatusReasonInternalError,
					fmt.Sprintf(upstreamFailed, ev.ClusterID))
			},
			ErrorLog: slog.NewLogLogger(logger.Handler(), slog.LevelError),
		},
	}, nil
}

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == HealthzPath {
		h.metrics.recordRequest("healthz", "healthz", "none", h.policy.Mode, false, OutcomeAllowed, http.StatusOK, 0)
		w.Header().Set(headerContentType, contentTypeJSON)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
		return
	}

	start := time.Now()
	h.metrics.incInFlight()
	rCtx, span := startRequestSpan(h.tracerProvider, r, h.policy.Mode)
	r = r.WithContext(rCtx)
	rec := &statusRecorder{ResponseWriter: w}
	ev := &AuditEvent{HTTPMethod: r.Method, Path: r.URL.Path, UserAgent: r.UserAgent()}
	var info *request.RequestInfo
	defer func() {
		h.metrics.decInFlight()
		// The reverse proxy panics with http.ErrAbortHandler when a response fails mid-copy;
		// the event is recorded before the panic carries on to the server.
		p := recover()
		switch {
		case p == nil && ev.Outcome == OutcomeForwarded && errors.Is(ev.Err, ErrStreamClosed):
			// The reverse proxy ends an upgraded session Streams.Close closed without the
			// abort panic: canceled too, not a forwarded request that failed.
			ev.Outcome = OutcomeCanceled
		case p == nil:
		case p == http.ErrAbortHandler && (r.Context().Err() != nil || errors.Is(ev.Err, ErrStreamClosed)):
			// A stream Streams.Close ended aborts the copy too; it is canceled, not an
			// upstream failure.
			ev.Outcome = OutcomeCanceled
		case p == http.ErrAbortHandler:
			ev.Outcome = OutcomeAborted
		default:
			ev.Err = fmt.Errorf("panic: %v", p)
		}
		ev.StatusCode, ev.Duration = rec.code, time.Since(start)
		h.recordObservability(r, info, ev, span)
		h.audit.Record(r.Context(), *ev)
		if p != nil {
			panic(p)
		}
	}()
	h.serve(rec, r, ev, &info)
}

func (h *handler) recordObservability(r *http.Request, info *request.RequestInfo, ev *AuditEvent, span trace.Span) {
	verbLabel, resLabel, subLabel := ClassifyRequestLabels(r, info)
	var metricOutcome string
	var spanReason RejectionReason
	switch {
	case ev.Outcome == OutcomeUnauthenticated:
		metricOutcome = OutcomeRejectedAuth
		spanReason = ReasonUnauthenticated
		h.metrics.recordRejection(ReasonUnauthenticated, verbLabel, resLabel, subLabel, h.policy.Mode)
	case ev.Outcome == OutcomeRefused:
		if ev.Reason == ReasonInvalidRoute {
			metricOutcome = OutcomeRejectedRoute
		} else {
			metricOutcome = OutcomeRejectedPolicy
		}
		spanReason = ev.Reason
		h.metrics.recordRejection(ev.Reason, verbLabel, resLabel, subLabel, h.policy.Mode)
	// Neither is the upstream failing: the TokenReview did (503), the caller left before or during the copy,
	// or the in-flight cap or a caller's own limit turned the request away (429).
	case ev.Outcome == OutcomeAuthUnavailable, ev.Outcome == OutcomeCanceled, ev.Outcome == OutcomeThrottled:
		metricOutcome = string(ev.Outcome)
		// Only a caller's own limit names a reason; the shared cap's 429 has none.
		if ev.Outcome == OutcomeThrottled && ev.Reason != ReasonNone {
			spanReason = ev.Reason
			h.metrics.recordRejection(ev.Reason, verbLabel, resLabel, subLabel, h.policy.Mode)
		}
	case ev.Outcome == OutcomeUpstreamError || ev.Outcome == OutcomeAborted || ev.StatusCode >= http.StatusInternalServerError:
		metricOutcome = string(OutcomeUpstreamError)
	default:
		metricOutcome = OutcomeAllowed
	}
	h.metrics.recordRequest(verbLabel, resLabel, subLabel, h.policy.Mode, ev.DryRun, metricOutcome, ev.StatusCode, ev.Duration)
	finishRequestSpan(span, metricOutcome, spanReason, ev.StatusCode)
}

func (h *handler) serve(w http.ResponseWriter, r *http.Request, ev *AuditEvent, infoOut **request.RequestInfo) {
	// The authenticator's error goes to the audit event, not to the caller, as the transport's
	// does: it can describe the proxy's own authentication setup.
	// Before authentication, so a Streams.Close that runs while this request is between its
	// authentication and its tracking still reaches it (Streams.track).
	streamsSince, endPending := h.streams.begin()
	defer endPending()
	caller, err := h.authenticator.AuthenticateRequest(r)
	if errors.Is(err, ErrAuthenticationUnavailable) {
		// The cause can name the host API server; it is not the caller's to read.
		ev.Outcome, ev.Err = OutcomeAuthUnavailable, err
		writeStatus(w, http.StatusServiceUnavailable, metav1.StatusReasonServiceUnavailable, authUnavailableMessage)
		return
	}
	if err != nil || caller == nil {
		ev.Outcome, ev.Err = OutcomeUnauthenticated, err
		writeStatus(w, http.StatusUnauthorized, metav1.StatusReasonUnauthorized, authFailedMessage)
		return
	}
	ev.Caller = caller
	// Before anything is recorded as forwarded: a panic in the embedder's func is then
	// audited as the panic it is.
	var partition string
	if h.partition != nil {
		partition = h.partition(caller)
	}

	clusterID, apiPath, perr := SplitClusterPathWithDefault(r.URL, h.defaultClusterID)
	if perr != nil {
		refuse(w, ev, perr)
		return
	}
	ev.ClusterID, ev.Path = clusterID, apiPath
	// Before anything reads the request or a cached answer: an excluded cluster's API is
	// never reached, whatever the request asks of it.
	// On a discovery path the refusal is plain text (refuseScope), which kubectl's
	// discovery client shows; it can't decode a Status there.
	if perr := h.exclusions.check(clusterID); perr != nil {
		refuseScope(w, ev, perr, apiPath)
		return
	}
	// A held cluster likewise: an operator paused the agents' access to it.
	if perr := h.holds.check(clusterID); perr != nil {
		refuseScope(w, ev, perr, apiPath)
		return
	}

	out := r.Clone(r.Context())
	if out.Header == nil {
		out.Header = make(http.Header)
	}
	out.URL.Path = apiPath
	out.URL.RawPath = ""

	info, err := h.factory.NewRequestInfo(out)
	if err != nil {
		ev.Outcome, ev.Reason = OutcomeRefused, ReasonInvalidRoute
		writeStatus(w, http.StatusBadRequest, metav1.StatusReasonBadRequest, unclassifiedMessage)
		return
	}
	*infoOut = info
	ev.Verb, ev.APIGroup, ev.APIVersion = info.Verb, info.APIGroup, info.APIVersion
	ev.Resource, ev.Subresource, ev.Namespace, ev.Name = info.Resource, info.Subresource, info.Namespace, info.Name
	ev.DryRun = HasStrictDryRunAll(out)
	secretRedacted := h.policy.RedactSecrets && isCoreV1Secret(info)
	annotateRequestSpanInfo(trace.SpanFromContext(out.Context()), clusterID, info, ev.DryRun, secretRedacted)
	// After classification, which a rule on the verb or the resource needs, and before the
	// policy, the cache and the coalescer: nothing below runs for a caller the hook refuses.
	if h.authorize != nil {
		if perr, cause := runAuthorize(h.authorize, h.authorizeAttributes(r, caller, clusterID, info)); perr != nil {
			ev.Err = cause
			refuseReadably(w, ev, perr, apiPath)
			return
		}
	}
	if perr := h.policy.Evaluate(out, info); perr != nil {
		refuse(w, ev, perr)
		return
	}

	longRunning := isLongRunning(info)
	// Before the shared slot: a caller at its own limit never holds one. The deferred
	// release runs when the reverse proxy returns, which for a watch, a log follow or an
	// upgraded connection is when the stream ends, and on a panic too.
	releaseCaller, reason, ok := h.callers.acquire(caller, longRunning)
	if !ok {
		ev.Outcome, ev.Reason = OutcomeThrottled, reason
		writeThrottled(w, callerLimitMessage(reason))
		return
	}
	defer releaseCaller()
	if !longRunning {
		endPending()
		release, ok := h.acquireSlot()
		if !ok {
			ev.Outcome = OutcomeThrottled
			h.metrics.recordSlotRefusal()
			writeThrottled(w, throttledMessage)
			return
		}
		// The reverse proxy copies the whole response before it returns, so the slot covers
		// the body the proxy buffers.
		defer release()
	} else {
		h.metrics.addLongRunning(1)
		defer h.metrics.addLongRunning(-1)
		streamCtx, untrack, revoked := h.streams.track(out.Context(), caller, streamsSince)
		endPending()
		if revoked {
			// A Close matched this caller after it was authenticated: refused as a caller
			// whose authentication no longer holds.
			ev.Outcome, ev.Err = OutcomeUnauthenticated, ErrStreamClosed
			writeStatus(w, http.StatusUnauthorized, metav1.StatusReasonUnauthorized, authFailedMessage)
			return
		}
		defer untrack()
		// Deferred after untrack, so it runs first: a stream Streams.Close ended says so in
		// its audit event, whatever outcome the reverse proxy left there.
		defer func() {
			if errors.Is(context.Cause(streamCtx), ErrStreamClosed) {
				ev.Err = ErrStreamClosed
			}
		}()
		out = out.WithContext(streamCtx)
	}

	sanitizeRequestHeaders(out.Header, h.extraHeaders, h.policy.permitsUpgrade(info))
	appendUserAgentSuffix(out.Header, h.userAgentSuffix)
	ev.Outcome = OutcomeForwarded
	ctx := context.WithValue(out.Context(), auditEventKey{}, ev)
	if h.partition != nil {
		// Read by the cache key and by the Upstream; a coalesced fetch inherits it.
		ctx = context.WithValue(ctx, partitionKey{}, partition)
	}
	callerAccept := normalizeAcceptHeader(out.Header)
	if h.cache != nil {
		ctx = context.WithValue(ctx, cacheRequestMetaKey{}, cacheRequestMeta{info: info, callerAccept: callerAccept})
	}
	if secretRedacted {
		plan := rewriteSecretRequest(out.Header, info)
		if plan.view != viewTable {
			h.metrics.recordSecretRedaction(SecretActionAcceptHeaderRewritten)
		}
		ctx = context.WithValue(ctx, secretRedactionKey{}, plan)
	}
	// Config Connector's GKE cluster and node pool objects carry the customer's node metadata
	// (nodemetadata.go); under the same policy switch their values are redacted.
	if h.policy.RedactSecrets && isKCCNodeMetadataResource(info) {
		ctx = context.WithValue(ctx, nodeMetadataRedactionKey{}, rewriteNodeMetadataRequest(out.Header, info))
	}
	out = out.WithContext(ctx)
	h.proxy.ServeHTTP(w, out)
}

// authorizeAttributes builds what Config.Authorize is handed from the request as received.
// The hook gets r without its body, which is the upstream's to read, and copies of the
// caller, which the audit event carries, and of info, which the policy and the cache go on
// to read.
func (h *handler) authorizeAttributes(r *http.Request, caller *CallerIdentity, clusterID string, info *request.RequestInfo) AuthorizeAttributes {
	view := r.WithContext(r.Context())
	view.Body = http.NoBody
	view.GetBody = nil
	infoCopy := *info
	infoCopy.Parts = slices.Clone(info.Parts)
	return AuthorizeAttributes{Request: view, Caller: caller.clone(), ClusterID: clusterID, RequestInfo: &infoCopy}
}

// acquireSlot takes an in-flight slot without waiting; ok is false when all are taken.
func (h *handler) acquireSlot() (release func(), ok bool) {
	if h.slots == nil {
		return func() {}, true
	}
	select {
	case h.slots <- struct{}{}:
		h.metrics.addSlotsInUse(1)
		return func() {
			// The gauge drops before the slot is freed, so a scrape never reads
			// more slots in use than there are.
			h.metrics.addSlotsInUse(-1)
			<-h.slots
		}, true
	default:
		return nil, false
	}
}

// writeThrottled answers 429 with the Retry-After client-go waits out before it retries.
func writeThrottled(w http.ResponseWriter, message string) {
	w.Header().Set(headerRetryAfter, retryAfterSeconds)
	writeStatus(w, http.StatusTooManyRequests, metav1.StatusReasonTooManyRequests, message)
}

// isLongRunning reports a request that stays open for as long as the caller follows it.
func isLongRunning(info *request.RequestInfo) bool {
	return info.Verb == verbWatch || longRunningSubresources.Has(info.Subresource)
}

func refuse(w http.ResponseWriter, ev *AuditEvent, perr *PolicyError) {
	ev.Outcome, ev.Reason = OutcomeRefused, perr.RejectionReason
	writePolicyError(w, perr)
}

func isHijacked(w http.ResponseWriter) bool {
	rec, ok := w.(*statusRecorder)
	return ok && rec.hijacked
}

// eventFrom returns the request's audit event, which ServeHTTP always sets before it
// forwards.
func eventFrom(req *http.Request) *AuditEvent {
	ev, _ := req.Context().Value(auditEventKey{}).(*AuditEvent)
	if ev == nil {
		ev = &AuditEvent{}
	}
	return ev
}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (f roundTripperFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}
