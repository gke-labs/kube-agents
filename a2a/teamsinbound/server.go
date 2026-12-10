package teamsinbound

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

// Paths and bounds of the two listeners.
const (
	// EventsPath is where Microsoft is told to deliver: the path the admin
	// registers, under their host, as the bot's messaging endpoint.
	EventsPath = "/api/v1/teams/events"
	// relayEventsPath is the broker's intake route.
	relayEventsPath = "/v1/chat/teams/events"
	// HealthzPath and ReadyzPath are the probes; MetricsPath the collector's.
	HealthzPath = "/healthz"
	ReadyzPath  = "/readyz"
	MetricsPath = "/metrics"
	// maxBodyBytes bounds an activity. Teams messages are small; a card or
	// an attachment reference is tens of KiB at most, and the broker caps
	// its own intake too. Past this the request is refused unread.
	maxBodyBytes = 256 << 10
	// refusalLogInterval bounds the log: at most one warning per refusal
	// reason in this window, carrying the count held back since the last,
	// so a scanner hammering the public endpoint cannot flood the log while
	// a misconfigured install still names its reason within a minute.
	refusalLogInterval = time.Minute
	// relayTimeout bounds the hand-off to the broker for every activity but
	// a message action's click. Bot Framework waits fifteen seconds for the
	// endpoint on those; this leaves room for the token check and the
	// answer.
	relayTimeout = 5 * time.Second
	// fetchTaskRelayTimeout bounds the hand-off of a message action's click
	// (fetchTaskInvoke). Teams gives that invoke about five seconds in all,
	// so the hand-off stops short of it and leaves room for the token check
	// and the dialog. A broker slower than this bound has still received
	// the click: the member is shown Teams's error, and the install may
	// answer the ask all the same.
	fetchTaskRelayTimeout = 4 * time.Second
	// bearerScheme is the Authorization scheme Microsoft uses.
	bearerScheme = "Bearer "
	// The challenges a refusal answers with, and the body an acceptance
	// answers with. Neither is a credential.
	challengeNoBearer     = `Bearer realm="teams-inbound"` // #nosec G101 -- a WWW-Authenticate challenge, not a credential
	challengeInvalidToken = `Bearer error="invalid_token"` // #nosec G101 -- a WWW-Authenticate challenge, not a credential
	acceptedBody          = `{"status":"accepted"}`
	// invokeActivity and fetchTaskInvoke name a message action's click, and
	// fetchTaskBody is its answer: a small dialog holding one line, which
	// the member closes. Teams waits five seconds for a dialog and shows
	// "Unable to reach app" on anything else, a bare message included
	// (seen on a live tenant), so the receiver answers once the install has
	// taken the click. The line is a receipt and promises no answer: the
	// receiver answers before the install has decided whether the click is
	// an ask it serves. It names the two places the install speaks, the
	// conversation and the member's personal chat.
	invokeActivity  = "invoke"
	fetchTaskInvoke = "composeExtension/fetchTask"
	fetchTaskBody   = `{"task":{"type":"continue","value":{"title":"Ask about this message","height":"small","width":"small",` +
		`"card":{"contentType":"application/vnd.microsoft.card.adaptive","content":{"type":"AdaptiveCard",` +
		`"$schema":"http://adaptivecards.io/schemas/adaptive-card.json","version":"1.5",` +
		`"body":[{"type":"TextBlock","text":"Received. If Kage can answer, it replies in this conversation. If it can't, it may message you directly. You can close this.","wrap":true}]}}}}}`
	// metricsNamespace prefixes the receiver's metrics.
	metricsNamespace = "kubeagents_teams_inbound"
)

// Outcomes a request can have, as the requests_total metric labels them.
const (
	outcomeAccepted  = "accepted"
	outcomeRefused   = "refused"
	outcomeUnchecked = "unchecked"
	outcomeRelay     = "relay_failed"
	outcomeQueueFull = "queue_full"
)

// Reasons a request is refused, as the refusals_total metric labels them.
// Coarse by design: a spike in any one is what an operator acts on.
const (
	reasonMethod   = "method"
	reasonBearer   = "no_bearer"
	reasonBody     = "body"
	reasonToken    = "token"
	reasonTenant   = "tenant"
	reasonChannel  = "channel"
	reasonOversize = "oversize"
)

// fetchTaskRelayBound is the bound a message action's click is handed over
// within: fetchTaskRelayTimeout, a variable so a test can shorten it.
var fetchTaskRelayBound = fetchTaskRelayTimeout

// msteamsChannel is the one channel this receiver serves; an activity from
// another Bot Framework channel is refused.
const msteamsChannel = "msteams"

// Server is the receiver: the public handler Microsoft reaches and the
// status handler the probes and collector reach.
type Server struct {
	cfg      Config
	verifier *Verifier
	relay    *http.Client
	log      *slog.Logger
	registry *prometheus.Registry
	requests *prometheus.CounterVec
	refusals *prometheus.CounterVec
	now      func() time.Time

	// socket is socket mode's state: nil under https delivery.
	socket *socketMode

	// refusalMu guards the per-reason log window below.
	refusalMu   sync.Mutex
	refusalLast map[string]time.Time
	refusalHeld map[string]int
}

// NewServer wires a receiver from its config. The verifier is created here
// so a caller cannot run the handler without one.
func NewServer(cfg Config, log *slog.Logger) *Server {
	if log == nil {
		log = slog.Default()
	}
	reg := prometheus.NewRegistry()
	requests := prometheus.NewCounterVec(prometheus.CounterOpts{
		Namespace: metricsNamespace, Name: "requests_total",
		Help: "Requests to the Teams inbound endpoint by outcome.",
	}, []string{"outcome"})
	refusals := prometheus.NewCounterVec(prometheus.CounterOpts{
		Namespace: metricsNamespace, Name: "refusals_total",
		Help: "Requests refused before reaching the broker, by reason.",
	}, []string{"reason"})
	reg.MustRegister(requests, refusals)
	for _, o := range []string{outcomeAccepted, outcomeRefused, outcomeUnchecked, outcomeRelay, outcomeQueueFull} {
		requests.WithLabelValues(o)
	}
	for _, r := range []string{reasonMethod, reasonBearer, reasonBody, reasonToken, reasonTenant, reasonChannel, reasonOversize} {
		refusals.WithLabelValues(r)
	}
	s := &Server{
		cfg:      cfg,
		relay:    &http.Client{Timeout: relayTimeout},
		log:      log,
		registry: reg,
		requests: requests,
		refusals: refusals,
		now:      time.Now,

		refusalLast: map[string]time.Time{},
		refusalHeld: map[string]int{},
	}
	if cfg.Delivery == DeliverySocket {
		// Socket mode starts no signature verifier: nothing arrives signed.
		for _, r := range []string{reasonBotKey, reasonProtocolVersion} {
			refusals.WithLabelValues(r)
		}
		s.socket = newSocketMode(reg)
		return s
	}
	s.verifier = NewVerifier(cfg.AppID, cfg.OpenIDConfigURL)
	return s
}

// Verifier is the server's token verifier, for Warm at startup. Nil under
// socket delivery, which has none.
func (s *Server) Verifier() *Verifier { return s.verifier }

// Handler is the public listener: EventsPath and nothing else.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(EventsPath, s.handleEvents)
	return mux
}

// StatusHandler is the status listener: probes and metrics.
func (s *Server) StatusHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(HealthzPath, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc(ReadyzPath, func(w http.ResponseWriter, _ *http.Request) {
		if s.socket != nil {
			// Socket mode is ready when at least one geo is connected.
			if s.socket.anyReady() {
				w.WriteHeader(http.StatusOK)
				return
			}
			http.Error(w, "no socket to Microsoft is ready yet", http.StatusServiceUnavailable)
			return
		}
		if s.verifier.Ready() {
			w.WriteHeader(http.StatusOK)
			return
		}
		http.Error(w, "Microsoft's signing keys have not been read yet", http.StatusServiceUnavailable)
	})
	mux.Handle(MetricsPath, promhttp.HandlerFor(s.registry, promhttp.HandlerOpts{}))
	return mux
}

// handleEvents is the one public route. The order is the containment: the
// method and the bearer's presence, the body bound, the token, the channel,
// the tenant, and only then the broker. A refusal says why in one plain
// sentence and never echoes the token or the body.
func (s *Server) handleEvents(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		s.refuse(w, http.StatusMethodNotAllowed, reasonMethod, "only POST is served here")
		return
	}
	authz := r.Header.Get("Authorization")
	if !strings.HasPrefix(authz, bearerScheme) || strings.TrimSpace(authz[len(bearerScheme):]) == "" {
		w.Header().Set("WWW-Authenticate", challengeNoBearer)
		s.refuse(w, http.StatusUnauthorized, reasonBearer, "the request carries no bearer token")
		return
	}
	token := strings.TrimSpace(authz[len(bearerScheme):])
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			s.refuse(w, http.StatusRequestEntityTooLarge, reasonOversize, "the activity is larger than this receiver accepts")
			return
		}
		s.refuse(w, http.StatusBadRequest, reasonBody, "the activity could not be read")
		return
	}
	act, err := decodeActivity(body)
	if err != nil {
		s.refuse(w, http.StatusBadRequest, reasonBody, "the activity is not a JSON object")
		return
	}
	if err := s.verifier.Verify(r.Context(), token, act); err != nil {
		if errors.Is(err, ErrUnchecked) {
			s.requests.WithLabelValues(outcomeUnchecked).Inc()
			s.log.Warn("teams inbound: a request could not be checked", "err", err)
			http.Error(w, err.Error(), http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("WWW-Authenticate", challengeInvalidToken)
		s.refuse(w, http.StatusUnauthorized, reasonToken, err.Error())
		return
	}
	if act.ChannelID != msteamsChannel {
		s.refuse(w, http.StatusForbidden, reasonChannel, "this receiver serves Microsoft Teams activities only")
		return
	}
	if !strings.EqualFold(act.tenantID(), s.cfg.TenantID) {
		s.refuse(w, http.StatusForbidden, reasonTenant, "the activity is not from the tenant this install serves")
		return
	}
	status, err := s.forward(r.Context(), body, act.relayBound())
	switch {
	case err != nil:
		s.requests.WithLabelValues(outcomeRelay).Inc()
		s.log.Error("teams inbound: the broker did not take the activity", "err", err)
		http.Error(w, "the activity could not be handed to the install", http.StatusBadGateway)
	case status == http.StatusAccepted && act.fetchesTask():
		s.requests.WithLabelValues(outcomeAccepted).Inc()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(fetchTaskBody))
	case status == http.StatusAccepted:
		s.requests.WithLabelValues(outcomeAccepted).Inc()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		_, _ = w.Write([]byte(acceptedBody))
	case status == http.StatusServiceUnavailable:
		s.requests.WithLabelValues(outcomeQueueFull).Inc()
		s.log.Warn("teams inbound: the broker's Teams queue is full; the activity was dropped")
		http.Error(w, "the install's Teams queue is full; retry shortly", http.StatusServiceUnavailable)
	default:
		s.requests.WithLabelValues(outcomeRelay).Inc()
		s.log.Error("teams inbound: the broker answered unexpectedly", "status", status)
		http.Error(w, "the activity could not be handed to the install", http.StatusBadGateway)
	}
}

// refuse answers a refusal, counts it, and logs it at most once per
// refusalLogInterval per reason, with the count held back since the last
// line. The message never carries the token or the body.
func (s *Server) refuse(w http.ResponseWriter, status int, reason, msg string) {
	s.noteRefusal(status, reason, msg)
	http.Error(w, msg, status)
}

// noteRefusal counts a refusal and logs it within the per-reason window.
func (s *Server) noteRefusal(status int, reason, msg string) {
	s.requests.WithLabelValues(outcomeRefused).Inc()
	s.refusals.WithLabelValues(reason).Inc()
	if held, ok := s.refusalLogDue(reason); ok {
		s.log.Warn("teams inbound: request refused", "reason", reason, "status", status, "detail", msg, "held_back", held)
	}
}

// refusalLogDue reports whether a refusal under reason gets a log line now,
// and how many were held back since the last one.
func (s *Server) refusalLogDue(reason string) (int, bool) {
	s.refusalMu.Lock()
	defer s.refusalMu.Unlock()
	now := s.now()
	last, seen := s.refusalLast[reason]
	if seen && now.Sub(last) < refusalLogInterval {
		s.refusalHeld[reason]++
		return 0, false
	}
	held := s.refusalHeld[reason]
	s.refusalHeld[reason] = 0
	s.refusalLast[reason] = now
	return held, true
}

// forward posts the activity to the broker's Teams intake under the pod's
// projected ServiceAccount token, read fresh because the kubelet rotates it.
// It returns the broker's status; the broker answers 202 when queued and 503
// when its queue is full, and anything else is a fault. bound is how long
// the hand-off may take (relayBound).
func (s *Server) forward(ctx context.Context, body []byte, bound time.Duration) (int, error) {
	token, err := os.ReadFile(s.cfg.TokenPath)
	if err != nil {
		return 0, fmt.Errorf("the pod's ServiceAccount token could not be read: %w", err)
	}
	ctx, cancel := context.WithTimeout(ctx, bound)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.cfg.RelayURL+relayEventsPath, bytes.NewReader(body))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", bearerScheme+strings.TrimSpace(string(token)))
	resp, err := s.relay.Do(req)
	if err != nil {
		return 0, err
	}
	defer func() { _ = resp.Body.Close() }()
	// Drain the small JSON the broker answers with so the connection is reused.
	var drained json.RawMessage
	_ = json.NewDecoder(io.LimitReader(resp.Body, maxBodyBytes)).Decode(&drained)
	return resp.StatusCode, nil
}
