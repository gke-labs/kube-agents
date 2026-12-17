package teamsinbound

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/prometheus/client_golang/prometheus"
)

// Socket mode: the receiver opens one connection per geo outward to
// Microsoft and reads the bot's activities from it, in place of the public
// listener. The credential broker makes the one call that needs the bot's
// token and hands back a ticket (a socket URL and an access token good for
// one socket); this file asks for tickets, keeps a socket per geo open and
// replaced before its ticket expires, and puts each activity through the
// same checks and the same hand-off as the HTTPS path. signalr.go is the
// SignalR client under it.
const (
	// relaySocketPath is the broker's route for a ticket.
	relaySocketPath = "/v1/chat/teams/socket"
	// The client methods Microsoft's socket mode calls.
	targetSocketReady   = "SocketReady"
	targetActivity      = "Activity"
	targetSocketClosing = "SocketClosing"
	// Microsoft's closing codes. Replaced needs nothing; TokenReused and
	// NoIdentity mean a new ticket; SocketModeDisabled means the bot is no
	// longer in socket mode.
	closeReplaced           = "Replaced"
	closeTokenReused        = "TokenReused"
	closeNoIdentity         = "NoIdentity"
	closeSocketModeDisabled = "SocketModeDisabled"
	// closeNone labels a socket that ended with no closing notice, and
	// closeOther one whose notice named a code not listed above, so the
	// label's values stay bounded.
	closeNone  = "none"
	closeOther = "other"
	// supportedProtocolVersion is the one socket-mode protocol version this
	// receiver speaks. A ticket or an envelope naming another is refused.
	supportedProtocolVersion = 1
	// Microsoft's recommended client settings. readyWait is how long a new
	// socket has to report SocketReady. replaceBefore is how long before its
	// ticket expires a socket is replaced. retireLinger is how long the
	// replaced socket is kept after its replacement is ready, on top of the
	// calls it still has in flight. retryCeiling is the wait between
	// attempts once retrySchedule is used up.
	readyWait     = 30 * time.Second
	replaceBefore = 60 * time.Second
	retireLinger  = 5 * time.Second
	retryCeiling  = 15 * time.Second
	// stableUptime is how long a geo must have had a ready socket before its
	// failure count starts again. Longer than retryCeiling, so a socket that
	// reports ready and is closed soon after is retried on the schedule and
	// not every second.
	stableUptime = 30 * time.Second
	// minReplaceInterval is the least time a socket serves before it is
	// replaced, however short a lifetime its ticket names: replacements ask
	// for a ticket no more often than retries at retryCeiling do.
	minReplaceInterval = 15 * time.Second
	// refusedRetry is the wait after Microsoft's 403 on the connect call,
	// and after any other refusal, or a bot sign-in the broker reports
	// failed, once its quick tries are spent.
	// Microsoft's page says to stop on a 401 or a 403; this receiver retries
	// once a minute so the admin's switch at Microsoft is picked up without
	// a restart.
	refusedRetry = time.Minute
	// refusedQuickTries is how many refusals in a row, other than
	// Microsoft's 403, a geo retries on the schedule (1, 2, 4, 8 and 15
	// seconds) before it falls back to refusedRetry. A refusal at pod start
	// can pass by itself; a socket that comes up starts the count again.
	refusedQuickTries = 5
	// retryJitter is the share of a scheduled wait added at random, so the
	// three geos do not retry in step.
	retryJitter = 0.2
	// shortLifetimeDivisor places the replacement of a socket whose ticket
	// lives no longer than replaceBefore: at this fraction of its lifetime.
	shortLifetimeDivisor = 2
	// rateLimitMaxWait caps the Retry-After of a rate-limited connect call.
	rateLimitMaxWait = 5 * time.Minute
	// maxCallsInFlight bounds the activities one socket serves at a time.
	// At the bound the socket is not read until a call ends.
	maxCallsInFlight = 32
	// ticketTimeout bounds a ticket request: above the broker's own 30 s
	// bound on its call to Microsoft.
	ticketTimeout = 35 * time.Second
	// ticketMaxBytes bounds the broker's answer to a ticket request.
	ticketMaxBytes = 64 << 10
	// refusalMessageMaxChars bounds Microsoft's refusal message in a log
	// line.
	refusalMessageMaxChars = 256
	// The keys of a ticket request, a ticket, and the broker's refusal.
	ticketKeyGeo        = "geo"
	ticketKeyReplaces   = "replaces"
	ticketKeyURL        = "url"
	ticketKeyToken      = "accessToken"
	ticketKeyExpiresIn  = "expiresIn"
	ticketKeyVersion    = "protocolVersion"
	retryAfterHeader    = "Retry-After"
	contentTypeHeader   = "Content-Type"
	authorizationHeader = "Authorization"
	jsonContentType     = "application/json"
	// The keys of the envelope an Activity call carries, of the reply frame
	// that answers it, and of the SocketReady and SocketClosing arguments.
	envelopeKeyPayload  = "payload"
	envelopeKeyHeaders  = "headers"
	envelopeKeyBotKey   = "botKey"
	envelopeKeyVersion  = "protocolVersion"
	envelopeKeyID       = "envelopeId"
	replyKeyVersion     = "protocolVersion"
	replyKeyEnvelopeID  = "envelopeId"
	replyKeyStatus      = "status"
	replyKeyBody        = "body"
	readyKeyConnection  = "connectionId"
	closingKeyCode      = "code"
	closingCodeMaxChars = 64
	// The refusal-log keys, per geo, of a connect call Microsoft refused, of
	// a ticket request the broker itself did not admit, and of a bot sign-in
	// the broker reports failed.
	refusedLogKeyPrefix     = "socket_refused_"
	notAdmittedLogKeyPrefix = "socket_not_admitted_"
	tokenFailedLogKeyPrefix = "socket_token_failed_"
	// brokerTokenFailedError is the "error" text of the broker's 502 when the
	// bot's sign-in at Microsoft's identity provider failed
	// (TEAMS_SOCKET_ERROR_TOKEN_FAILED), as when the app password is wrong.
	brokerTokenFailedError = "Teams bot token request failed" // #nosec G101 -- an error text, not a credential
	// ticketLogWord is all a ticket ever logs as.
	ticketLogWord = "[ticket]"
	// jsonNull is the JSON null literal.
	jsonNull = "null"
	// maxTicketLifetime caps the lifetime a ticket is taken to have, so a
	// socket is replaced at least this often whatever the ticket says.
	// Microsoft's tickets last ten minutes.
	maxTicketLifetime = 24 * time.Hour
	// The socket metrics' names and labels.
	metricSocketState        = "socket_state"
	metricSocketConnects     = "socket_connects_total"
	metricSocketCloses       = "socket_closes_total"
	metricSocketReplacements = "socket_replacements_total"
	metricSocketReconnects   = "socket_reconnects_total"
	labelGeo                 = "geo"
	labelOutcome             = "outcome"
	labelCode                = "code"
)

// The outcomes of one attempt to bring a socket up, as the
// socket_connects_total metric labels them.
const (
	connectReady           = "ready"
	connectRefused         = "refused"
	connectRateLimited     = "rate_limited"
	connectTicketFailed    = "ticket_failed"
	connectSocketFailed    = "socket_failed"
	connectNoReady         = "no_ready"
	connectProtocolVersion = "protocol_version"
)

// Reasons only a socket activity is refused under.
const (
	reasonBotKey          = "bot_key"
	reasonProtocolVersion = "protocol_version"
)

// socketGeos are Microsoft's three geos; the receiver keeps one socket in
// each. Not a const: Go has no constant slices.
var socketGeos = []string{"amer", "emea", "apac"}

// retrySchedule is the wait before each attempt after a close or a failure;
// past its end the wait is retryCeiling.
var retrySchedule = []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second}

var (
	errTicketUsed      = errors.New("the ticket was already used for a socket")
	errTicketMalformed = errors.New("the broker's ticket is malformed")
	errTicketVersion   = errors.New("the ticket names a protocol version this receiver does not speak")
	errEnvelope        = errors.New("the Activity call does not carry one envelope with a payload")
	errEnvelopeVersion = errors.New("the envelope names a protocol version this receiver does not speak")
)

// socketTiming is the set of waits a socket lives by. The defaults are the
// constants above; tests shorten them.
type socketTiming struct {
	readyWait     time.Duration
	replaceBefore time.Duration
	retireLinger  time.Duration
	refusedRetry  time.Duration
	stableUptime  time.Duration
	minReplace    time.Duration
	handshake     time.Duration
	keepAlive     time.Duration
	serverTimeout time.Duration
}

// socketMode is what the receiver holds in socket mode and not otherwise.
type socketMode struct {
	signalr *signalrClient
	timing  *socketTiming
	geos    []string
	// tickets makes the ticket requests to the broker.
	tickets *http.Client
	// pause waits between attempts and reports false when ctx ended first;
	// jitter spreads a scheduled wait. Tests replace both.
	pause  func(ctx context.Context, d time.Duration) bool
	jitter func(d time.Duration) time.Duration

	state        *prometheus.GaugeVec
	connects     *prometheus.CounterVec
	closes       *prometheus.CounterVec
	replacements *prometheus.CounterVec
	reconnects   *prometheus.CounterVec

	// mu guards current: the ready socket of each geo.
	mu      sync.Mutex
	current map[string]*socket
}

// newSocketMode wires socket mode and registers its metrics.
func newSocketMode(reg *prometheus.Registry) *socketMode {
	timing := &socketTiming{
		readyWait: readyWait, replaceBefore: replaceBefore, retireLinger: retireLinger, refusedRetry: refusedRetry,
		stableUptime: stableUptime, minReplace: minReplaceInterval,
		handshake: hubHandshakeTimeout, keepAlive: keepAliveInterval, serverTimeout: serverTimeout,
	}
	m := &socketMode{
		signalr: newSignalrClient(timing),
		timing:  timing,
		geos:    socketGeos,
		tickets: &http.Client{Timeout: ticketTimeout},
		pause:   pauseFor,
		jitter:  withJitter,
		state: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Namespace: metricsNamespace, Name: metricSocketState,
			Help: "1 while the geo's socket to Microsoft is ready.",
		}, []string{labelGeo}),
		connects: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: metricSocketConnects,
			Help: "Attempts to bring a socket up, by geo and outcome.",
		}, []string{labelGeo, labelOutcome}),
		closes: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: metricSocketCloses,
			Help: "Sockets that ended other than by this receiver's own replacement or shutdown, by geo and Microsoft's closing code.",
		}, []string{labelGeo, labelCode}),
		replacements: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: metricSocketReplacements,
			Help: "Sockets replaced before their ticket expired, by geo.",
		}, []string{labelGeo}),
		reconnects: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: metricSocketReconnects,
			Help: "Sockets brought up after the geo's previous socket had ended, by geo.",
		}, []string{labelGeo}),
		current: map[string]*socket{},
	}
	reg.MustRegister(m.state, m.connects, m.closes, m.replacements, m.reconnects)
	for _, geo := range m.geos {
		m.state.WithLabelValues(geo).Set(0)
		m.replacements.WithLabelValues(geo)
		m.reconnects.WithLabelValues(geo)
		for _, o := range []string{connectReady, connectRefused, connectRateLimited, connectTicketFailed, connectSocketFailed, connectNoReady, connectProtocolVersion} {
			m.connects.WithLabelValues(geo, o)
		}
		for _, c := range []string{closeReplaced, closeTokenReused, closeNoIdentity, closeSocketModeDisabled, closeNone, closeOther} {
			m.closes.WithLabelValues(geo, c)
		}
	}
	return m
}

// anyReady reports whether at least one geo has a ready socket: socket
// mode's readiness.
func (m *socketMode) anyReady() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.current) > 0
}

// setCurrent records sock as its geo's ready socket, unless it has already
// ended.
func (m *socketMode) setCurrent(sock *socket) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if sock.ended() {
		return
	}
	m.current[sock.geo] = sock
	m.state.WithLabelValues(sock.geo).Set(1)
}

// clearCurrent drops sock as its geo's ready socket, if it still is, and
// closes sock.done under the same lock setCurrent checks sock.ended under.
func (m *socketMode) clearCurrent(sock *socket) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.current[sock.geo] == sock {
		delete(m.current, sock.geo)
		m.state.WithLabelValues(sock.geo).Set(0)
	}
	close(sock.done)
}

// pauseFor waits d, or until ctx ends.
func pauseFor(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}

// withJitter adds up to retryJitter of d to it.
func withJitter(d time.Duration) time.Duration {
	return d + time.Duration(rand.Float64()*retryJitter*float64(d)) // #nosec G404 -- spreads retries; not a credential
}

// retryDelay is the scheduled wait before attempt number attempt (from 0)
// after a close or a failure: 1, 2, 4 and 8 seconds, then 15.
func retryDelay(attempt int) time.Duration {
	if attempt >= 0 && attempt < len(retrySchedule) {
		return retrySchedule[attempt]
	}
	return retryCeiling
}

// replaceDelay is how long after it is ready a socket is replaced: before
// short of its ticket's lifetime, or part-way through a lifetime that is no
// longer than that, and never sooner than floor.
func replaceDelay(lifetime, before, floor time.Duration) time.Duration {
	delay := lifetime / shortLifetimeDivisor
	if lifetime > before {
		delay = lifetime - before
	}
	return max(delay, floor)
}

// ticket is the broker's answer to a connect call: where the socket is, the
// access token that opens it, and how long that token lasts. It is good for
// one socket: take hands the URL and token out once.
type ticket struct {
	url      string
	token    string
	lifetime time.Duration
	used     bool
}

// take returns the ticket's URL and token the first time and an error after.
func (t *ticket) take() (string, string, error) {
	if t.used {
		return "", "", errTicketUsed
	}
	t.used = true
	url, token := t.url, t.token
	t.url, t.token = "", ""
	return url, token, nil
}

// ticketError is a ticket request that produced no ticket: the outcome it is
// counted under, the broker's status, the refusal's message (Microsoft's
// where the broker passed one on, the broker's own where notAdmitted), and
// the wait a rate limit asked for. notAdmitted marks a 401 or 403 the broker
// answered itself, before any call to Microsoft; tokenFailed marks the
// broker's 502 for a bot sign-in that failed.
type ticketError struct {
	outcome     string
	status      int
	message     string
	retryAfter  time.Duration
	cause       error
	notAdmitted bool
	tokenFailed bool
}

func (e *ticketError) Error() string {
	if e.status != 0 {
		return "no ticket: the broker answered " + strconv.Itoa(e.status)
	}
	return "no ticket: " + describeFailure(e.cause)
}

// protocolVersionAccepted reports whether a ticket's or an envelope's
// protocolVersion is one this receiver speaks: absent or null (the broker
// passes on a ticket Microsoft sent no version with), the number
// supportedProtocolVersion, or that number as a string.
func protocolVersionAccepted(raw json.RawMessage) bool {
	want := strconv.Itoa(supportedProtocolVersion)
	switch string(bytes.TrimSpace(raw)) {
	case "", jsonNull, want, strconv.Quote(want):
		return true
	}
	return false
}

// parseTicket reads the broker's four fields strictly.
func parseTicket(body []byte) (*ticket, error) {
	obj, err := strictObject(body)
	if err != nil {
		return nil, errTicketMalformed
	}
	if !protocolVersionAccepted(obj[ticketKeyVersion]) {
		return nil, errTicketVersion
	}
	rawURL, _, err := strictString(obj, ticketKeyURL)
	if err != nil || rawURL == "" {
		return nil, errTicketMalformed
	}
	token, _, err := strictString(obj, ticketKeyToken)
	if err != nil || token == "" {
		return nil, errTicketMalformed
	}
	var seconds float64
	if err := json.Unmarshal(obj[ticketKeyExpiresIn], &seconds); err != nil || !(seconds > 0) {
		return nil, errTicketMalformed
	}
	lifetime := maxTicketLifetime
	if seconds < maxTicketLifetime.Seconds() {
		lifetime = time.Duration(seconds * float64(time.Second))
	}
	if lifetime <= 0 {
		return nil, errTicketMalformed
	}
	return &ticket{url: rawURL, token: token, lifetime: lifetime}, nil
}

// fetchTicket asks the broker for a ticket for geo under the pod's projected
// ServiceAccount token, naming the connection the new socket replaces when
// there is one.
func (s *Server) fetchTicket(ctx context.Context, geo, replaces string) (*ticket, error) {
	saToken, err := os.ReadFile(s.cfg.TokenPath)
	if err != nil {
		return nil, &ticketError{outcome: connectTicketFailed, cause: errors.New("the pod's ServiceAccount token could not be read")}
	}
	ask := map[string]string{ticketKeyGeo: geo}
	if replaces != "" {
		ask[ticketKeyReplaces] = replaces
	}
	body, _ := json.Marshal(ask)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.cfg.RelayURL+relaySocketPath, bytes.NewReader(body))
	if err != nil {
		return nil, &ticketError{outcome: connectTicketFailed, cause: err}
	}
	req.Header.Set(contentTypeHeader, jsonContentType)
	req.Header.Set(authorizationHeader, bearerScheme+strings.TrimSpace(string(saToken)))
	resp, err := s.socket.tickets.Do(req)
	if err != nil {
		return nil, &ticketError{outcome: connectTicketFailed, cause: err}
	}
	defer func() { _ = resp.Body.Close() }()
	answer, err := io.ReadAll(io.LimitReader(resp.Body, ticketMaxBytes+1))
	if err != nil || len(answer) > ticketMaxBytes {
		return nil, &ticketError{outcome: connectTicketFailed, status: resp.StatusCode, cause: errTicketMalformed}
	}
	switch resp.StatusCode {
	case http.StatusOK:
		t, err := parseTicket(answer)
		if errors.Is(err, errTicketVersion) {
			return nil, &ticketError{outcome: connectProtocolVersion, cause: err}
		}
		if err != nil {
			return nil, &ticketError{outcome: connectTicketFailed, cause: err}
		}
		return t, nil
	case http.StatusUnauthorized, http.StatusForbidden:
		message, fromMicrosoft := readRefusal(answer)
		if !fromMicrosoft {
			return nil, &ticketError{outcome: connectTicketFailed, status: resp.StatusCode, message: message, notAdmitted: true}
		}
		return nil, &ticketError{outcome: connectRefused, status: resp.StatusCode, message: message}
	case http.StatusTooManyRequests:
		wait := time.Duration(0)
		if secs, err := strconv.Atoi(strings.TrimSpace(resp.Header.Get(retryAfterHeader))); err == nil && secs > 0 {
			wait = min(time.Duration(secs)*time.Second, rateLimitMaxWait)
		}
		return nil, &ticketError{outcome: connectRateLimited, status: resp.StatusCode, retryAfter: wait}
	case http.StatusBadGateway:
		return nil, &ticketError{outcome: connectTicketFailed, status: resp.StatusCode, tokenFailed: tokenRequestFailed(answer)}
	default:
		return nil, &ticketError{outcome: connectTicketFailed, status: resp.StatusCode}
	}
}

// readRefusal reads the body of the broker's 401 or 403 and reports whose
// refusal it is. The broker puts Microsoft's status under "teams" when it
// relays Microsoft's answer, and never when it refuses the receiver itself
// (a token it could not authenticate, a role the route does not admit). The
// message is Microsoft's own for the first and the broker's "error" for the
// second, bounded and stripped of control characters, or empty.
func readRefusal(body []byte) (message string, fromMicrosoft bool) {
	var refusal struct {
		Error any `json:"error"`
		Teams *struct {
			Status  json.Number `json:"status"`
			Message string      `json:"message"`
		} `json:"teams"`
	}
	if err := json.Unmarshal(body, &refusal); err != nil {
		return "", false
	}
	if refusal.Teams != nil && refusal.Teams.Status != "" {
		return printable(refusal.Teams.Message, refusalMessageMaxChars), true
	}
	text, _ := refusal.Error.(string)
	return printable(text, refusalMessageMaxChars), false
}

// tokenRequestFailed reports whether the body of the broker's 502 says the
// bot's sign-in failed: its "error" is brokerTokenFailedError.
func tokenRequestFailed(body []byte) bool {
	var answer struct {
		Error any `json:"error"`
	}
	if err := json.Unmarshal(body, &answer); err != nil {
		return false
	}
	text, _ := answer.Error.(string)
	return text == brokerTokenFailedError
}

// refusedHold is the wait after a refused ticket request, and whether it
// used one of the geo's quick tries. Microsoft's 403 says socket mode is not
// on for the bot, which only the admin changes: once a minute. Any other
// refusal (Microsoft's 401, the broker's own 401 or 403, or a bot sign-in
// the broker reports failed) may pass by itself, as at pod start: the
// schedule for refusedQuickTries tries, of which quickUsed are spent, then
// once a minute.
func (m *socketMode) refusedHold(te *ticketError, quickUsed int) (time.Duration, bool) {
	notEnabled := !te.notAdmitted && te.status == http.StatusForbidden
	if notEnabled || quickUsed >= refusedQuickTries {
		return m.timing.refusedRetry, false
	}
	return m.jitter(retryDelay(quickUsed)), true
}

// printable keeps the printable characters of s, up to limit of them.
func printable(s string, limit int) string {
	var b strings.Builder
	n := 0
	for _, r := range s {
		if n == limit {
			break
		}
		if unicode.IsPrint(r) {
			b.WriteRune(r)
			n++
		}
	}
	return b.String()
}

// envelope is what an Activity call carries, as far as the receiver reads
// it: the activity, exactly as the HTTPS endpoint would receive it, and the
// bot it is for.
type envelope struct {
	payload []byte
	botKey  string
	// id is the envelope's envelopeId, which the reply frame returns.
	id string
}

// decodeEnvelope reads the envelope of an Activity call: the call's one
// argument, a JSON object. Its payload is the activity, as a JSON object or
// as a string holding one. Its headers, where present, are an object the
// receiver does not read. Keys this receiver does not know are passed over:
// the design names payload, headers and botKey and does not say the set is
// closed. An envelope refused here still comes back with its id where that
// could be read, so the refusal's reply frame names it.
func decodeEnvelope(args []json.RawMessage) (envelope, error) {
	if len(args) != 1 {
		return envelope{}, errEnvelope
	}
	obj, err := strictObject(args[0])
	if err != nil {
		return envelope{}, errEnvelope
	}
	id, _, _ := strictString(obj, envelopeKeyID)
	if !protocolVersionAccepted(obj[envelopeKeyVersion]) {
		return envelope{id: id}, errEnvelopeVersion
	}
	if raw, ok := obj[envelopeKeyHeaders]; ok && (len(raw) == 0 || raw[0] != '{') {
		return envelope{id: id}, errEnvelope
	}
	env := envelope{id: id}
	if env.botKey, _, err = strictString(obj, envelopeKeyBotKey); err != nil {
		return envelope{id: id}, errEnvelope
	}
	raw, ok := obj[envelopeKeyPayload]
	if !ok || len(raw) == 0 {
		return envelope{id: id}, errEnvelope
	}
	if raw[0] == '"' {
		var text string
		if err := json.Unmarshal(raw, &text); err != nil || text == "" {
			return envelope{id: id}, errEnvelope
		}
		env.payload = []byte(text)
		return env, nil
	}
	env.payload = raw
	return env, nil
}

// replyFrame is the return value of an Activity call, in the shape
// Microsoft's page gives: the protocol version, the envelope's envelopeId,
// the status as a number, and for an invoke the body the HTTPS endpoint would
// return, embedded as a JSON object. Microsoft takes the delivery as failed
// when the version is not 1 or the envelopeId is not the envelope's, and the
// user of an invoke then sees an error. An envelope that carried no readable
// id gets a frame without one.
func replyFrame(envelopeID string, status int, body string) json.RawMessage {
	reply := map[string]any{replyKeyVersion: supportedProtocolVersion, replyKeyStatus: status}
	if envelopeID != "" {
		reply[replyKeyEnvelopeID] = envelopeID
	}
	if body != "" {
		reply[replyKeyBody] = json.RawMessage(body)
	}
	out, err := json.Marshal(reply)
	if err != nil {
		// The one body passed is fetchTaskBody, a constant.
		panic(err)
	}
	return out
}

// socketReadyConnectionID reads the connection id a SocketReady call
// carries: its first argument, as a string or as an object's connectionId.
// Empty when the call carries neither.
func socketReadyConnectionID(args []json.RawMessage) string {
	return firstArgumentField(args, readyKeyConnection)
}

// socketClosingCode reads the code a SocketClosing call carries: its first
// argument, as a string or as an object's code. Empty when the call carries
// neither.
func socketClosingCode(args []json.RawMessage) string {
	return firstArgumentField(args, closingKeyCode)
}

// firstArgumentField reads args[0] as a string, or key of args[0] as an
// object.
func firstArgumentField(args []json.RawMessage, key string) string {
	if len(args) == 0 || len(args[0]) == 0 {
		return ""
	}
	if args[0][0] == '"' {
		var s string
		_ = json.Unmarshal(args[0], &s)
		return s
	}
	obj, err := strictObject(args[0])
	if err != nil {
		return ""
	}
	s, _, _ := strictString(obj, key)
	return s
}

// closeLabel maps a closing code to its metric label.
func closeLabel(code string) string {
	switch code {
	case closeReplaced, closeTokenReused, closeNoIdentity, closeSocketModeDisabled:
		return code
	case "":
		return closeNone
	}
	return closeOther
}

// handleSocketActivity puts one Activity call through the checks the HTTPS
// path applies, in the same order, with the envelope's botKey where the
// signature check is: payload size, JSON object, botKey, channel, tenant,
// and only then the broker. It returns the envelope's id and the reply
// frame's status and body.
func (s *Server) handleSocketActivity(ctx context.Context, args []json.RawMessage) (string, int, string) {
	env, err := decodeEnvelope(args)
	status, body := s.serveEnvelope(ctx, env, err)
	return env.id, status, body
}

// serveEnvelope is handleSocketActivity past the envelope's decoding: err is
// what decodeEnvelope returned.
func (s *Server) serveEnvelope(ctx context.Context, env envelope, err error) (int, string) {
	switch {
	case errors.Is(err, errEnvelopeVersion):
		return s.refuseFrame(reasonProtocolVersion, errEnvelopeVersion.Error())
	case err != nil:
		return s.refuseFrame(reasonBody, "the Activity call carries no readable envelope")
	}
	if len(env.payload) > maxBodyBytes {
		return s.refuseFrame(reasonOversize, "the activity is larger than this receiver accepts")
	}
	act, err := decodeActivity(env.payload)
	if err != nil {
		return s.refuseFrame(reasonBody, "the activity is not a JSON object")
	}
	if !strings.EqualFold(strings.TrimSpace(env.botKey), s.cfg.AppID) {
		return s.refuseFrame(reasonBotKey, "the activity is not for this install's bot")
	}
	if act.ChannelID != msteamsChannel {
		return s.refuseFrame(reasonChannel, "this receiver serves Microsoft Teams activities only")
	}
	if !strings.EqualFold(act.tenantID(), s.cfg.TenantID) {
		return s.refuseFrame(reasonTenant, "the activity is not from the tenant this install serves")
	}
	status, err := s.forward(ctx, env.payload, act.relayBound())
	switch {
	case err != nil:
		s.requests.WithLabelValues(outcomeRelay).Inc()
		s.log.Error("teams inbound: the broker did not take the activity", "err", describeFailure(err))
		return http.StatusBadGateway, ""
	case status == http.StatusAccepted && act.fetchesTask():
		s.requests.WithLabelValues(outcomeAccepted).Inc()
		return http.StatusOK, fetchTaskBody
	case status == http.StatusAccepted:
		s.requests.WithLabelValues(outcomeAccepted).Inc()
		return http.StatusOK, ""
	case status == http.StatusServiceUnavailable:
		s.requests.WithLabelValues(outcomeQueueFull).Inc()
		s.log.Warn("teams inbound: the broker's Teams queue is full; the activity was dropped")
		return http.StatusServiceUnavailable, ""
	default:
		s.requests.WithLabelValues(outcomeRelay).Inc()
		s.log.Error("teams inbound: the broker answered unexpectedly", "status", status)
		return http.StatusBadGateway, ""
	}
}

// refuseFrame counts and logs a refused socket activity as the HTTPS path
// does a refused request, and returns the reply frame's status.
func (s *Server) refuseFrame(reason, msg string) (int, string) {
	s.noteRefusal(http.StatusForbidden, reason, msg)
	return http.StatusForbidden, ""
}

// socket is one open socket in one geo.
type socket struct {
	geo      string
	conn     *signalrConn
	lifetime time.Duration
	// ready is closed when SocketReady arrives, done when the socket ends.
	ready chan struct{}
	done  chan struct{}
	// slots bounds the calls in flight: a call holds one while it runs.
	slots chan struct{}
	// stop is closed when this side closes the socket, so a read waiting
	// for a slot gives up.
	stop chan struct{}
	// turnAway is held by the reader from the arrival of an Activity call
	// until the call has a slot or its refusal is written, so retire closes
	// the connection only after a call it turned away is answered.
	turnAway sync.Mutex

	readyOnce  sync.Once
	retireOnce sync.Once
	mu         sync.Mutex
	connID     string
	code       string
	retired    bool
}

func (k *socket) ended() bool {
	select {
	case <-k.done:
		return true
	default:
		return false
	}
}

// reportedReady reports whether SocketReady has arrived.
func (k *socket) reportedReady() bool {
	select {
	case <-k.ready:
		return true
	default:
		return false
	}
}

// connectionID is the id SocketReady reported: the one a replacement names.
func (k *socket) connectionID() string {
	k.mu.Lock()
	defer k.mu.Unlock()
	return k.connID
}

// closingCode is the code of the closing notice the socket got, or empty.
func (k *socket) closingCode() string {
	k.mu.Lock()
	defer k.mu.Unlock()
	return k.code
}

func (k *socket) wasRetired() bool {
	k.mu.Lock()
	defer k.mu.Unlock()
	return k.retired
}

// retire closes the socket from this side: after linger, and once every
// call in flight has been answered. It returns once the reader has exited and
// cleared the socket's state. A socket that ends first is left alone.
func (k *socket) retire(linger time.Duration) {
	k.retireOnce.Do(func() {
		k.mu.Lock()
		k.retired = true
		k.mu.Unlock()
		t := time.NewTimer(linger)
		defer t.Stop()
		select {
		case <-t.C:
		case <-k.done:
			return
		}
		// Taking every slot waits out the calls that hold one.
		for i := 0; i < cap(k.slots); i++ {
			select {
			case k.slots <- struct{}{}:
			case <-k.done:
				return
			}
		}
		close(k.stop)
		// A call the reader was holding for a slot is answered first.
		k.turnAway.Lock()
		k.conn.close()
		k.turnAway.Unlock()
	})
	<-k.done
}

// startSocket begins reading and pinging a connection that has completed
// its handshake.
func (s *Server) startSocket(geo string, conn *signalrConn, lifetime time.Duration) *socket {
	sock := &socket{
		geo: geo, conn: conn, lifetime: lifetime,
		ready: make(chan struct{}), done: make(chan struct{}), stop: make(chan struct{}),
		slots: make(chan struct{}, maxCallsInFlight),
	}
	go s.readSocket(sock)
	go s.pingSocket(sock)
	return sock
}

// pingSocket sends the client's keep-alive until the socket ends.
func (s *Server) pingSocket(sock *socket) {
	t := time.NewTicker(s.socket.timing.keepAlive)
	defer t.Stop()
	for {
		select {
		case <-sock.done:
			return
		case <-t.C:
			if sock.conn.write(hubPingFrame) != nil {
				return
			}
		}
	}
}

// readSocket serves the socket until it ends: SocketReady, Activity calls,
// SocketClosing notices, and the hub's own close.
func (s *Server) readSocket(sock *socket) {
	defer s.socketEnded(sock)
	for {
		msgs, err := sock.conn.read()
		if err != nil {
			if !sock.wasRetired() {
				s.log.Info("teams inbound: a socket ended", "geo", sock.geo, "connection", sock.connectionID(), "cause", describeFailure(err))
			}
			return
		}
		for _, msg := range msgs {
			switch msg.Type {
			case hubInvocation:
				s.dispatch(sock, msg)
			case hubClose:
				s.log.Info("teams inbound: the hub closed a socket", "geo", sock.geo, "connection", sock.connectionID(), "with_error", msg.HasError)
				return
			}
		}
	}
}

// socketEnded closes the connection, counts the close unless this receiver
// retired the socket with no notice from Microsoft, clears readiness, and
// marks the socket done.
func (s *Server) socketEnded(sock *socket) {
	_ = sock.conn.ws.Close()
	code := sock.closingCode()
	if code != "" || !sock.wasRetired() {
		s.socket.closes.WithLabelValues(sock.geo, closeLabel(code)).Inc()
	}
	s.socket.clearCurrent(sock)
}

// dispatch acts on one call from Microsoft.
func (s *Server) dispatch(sock *socket, msg hubMessage) {
	switch msg.Target {
	case targetSocketReady:
		id := socketReadyConnectionID(msg.Arguments)
		if id == "" {
			// The id the SignalR negotiate answered with, where
			// SocketReady's arguments are not in a shape read above.
			id = sock.conn.connectionID
		}
		sock.readyOnce.Do(func() {
			sock.mu.Lock()
			sock.connID = id
			sock.mu.Unlock()
			close(sock.ready)
		})
		s.acknowledge(sock, msg)
	case targetActivity:
		// At the bound this waits, and the socket is not read meanwhile.
		sock.turnAway.Lock()
		select {
		case sock.slots <- struct{}{}:
			go s.serveCall(sock, msg)
		case <-sock.stop:
			s.turnAway(sock, msg)
		}
		sock.turnAway.Unlock()
	case targetSocketClosing:
		code := socketClosingCode(msg.Arguments)
		sock.mu.Lock()
		sock.code = code
		sock.mu.Unlock()
		s.log.Info("teams inbound: Microsoft is closing a socket", "geo", sock.geo, "connection", sock.connectionID(), "code", printable(code, closingCodeMaxChars))
		s.acknowledge(sock, msg)
		switch code {
		case closeTokenReused, closeNoIdentity, closeSocketModeDisabled:
			// The socket is of no further use: close it once its calls
			// are answered, and the supervisor starts again.
			go sock.retire(0)
		}
	default:
		if msg.InvocationID != "" {
			_ = sock.conn.write(completionErrorFrame(msg.InvocationID, errMethodNotFound))
		}
	}
}

// acknowledge completes a call that asks for a result and has none to give.
func (s *Server) acknowledge(sock *socket, msg hubMessage) {
	if msg.InvocationID != "" {
		_ = sock.conn.write(completionFrame(msg.InvocationID, nil))
	}
}

// turnAway answers an Activity call that arrived while this side was closing
// its socket: a 503 reply frame, so Microsoft has an answer for the call. The
// activity is not read past its envelope's id and reaches no check.
func (s *Server) turnAway(sock *socket, msg hubMessage) {
	s.log.Warn("teams inbound: an activity arrived on a socket this receiver was closing; answered 503", "geo", sock.geo)
	if msg.InvocationID == "" {
		return
	}
	env, _ := decodeEnvelope(msg.Arguments)
	_ = sock.conn.write(completionFrame(msg.InvocationID, replyFrame(env.id, http.StatusServiceUnavailable, "")))
}

// serveCall handles one Activity call and returns its reply frame on the
// same call. The hand-off is not tied to the socket's life: a call in flight
// when its socket is replaced is still answered.
func (s *Server) serveCall(sock *socket, msg hubMessage) {
	defer func() { <-sock.slots }()
	envelopeID, status, body := s.handleSocketActivity(context.Background(), msg.Arguments)
	if msg.InvocationID == "" {
		return
	}
	if err := sock.conn.write(completionFrame(msg.InvocationID, replyFrame(envelopeID, status, body))); err != nil {
		s.log.Warn("teams inbound: an activity's reply frame could not be sent", "geo", sock.geo, "status", status, "cause", describeFailure(err))
	}
}

// connectGeo makes one attempt to bring a socket up in geo: a new ticket,
// the socket it is good for, and SocketReady within readyWait. It returns
// the ready socket, the outcome the attempt is counted under, the wait the
// outcome itself asks for before the next attempt (zero for the schedule's),
// and whether that wait used one of the geo's quick tries after a refusal,
// of which quickUsed are spent (refusedHold).
func (s *Server) connectGeo(ctx context.Context, geo, replaces string, quickUsed int) (*socket, string, time.Duration, bool) {
	m := s.socket
	t, err := s.fetchTicket(ctx, geo, replaces)
	if err != nil {
		var te *ticketError
		if !errors.As(err, &te) {
			te = &ticketError{outcome: connectTicketFailed, cause: err}
		}
		switch {
		case te.notAdmitted:
			hold, quick := m.refusedHold(te, quickUsed)
			if held, ok := s.refusalLogDue(notAdmittedLogKeyPrefix + geo); ok {
				s.log.Warn("teams inbound: the broker did not admit this receiver's ticket request; trying again", "geo", geo, "status", te.status, "detail", te.message, "next", hold, "held_back", held)
			}
			return nil, connectTicketFailed, hold, quick
		case te.tokenFailed:
			hold, quick := m.refusedHold(te, quickUsed)
			if held, ok := s.refusalLogDue(tokenFailedLogKeyPrefix + geo); ok {
				s.log.Warn("teams inbound: the broker could not sign the bot in at Microsoft; trying again", "geo", geo, "status", te.status, "next", hold, "held_back", held)
			}
			return nil, connectTicketFailed, hold, quick
		case te.outcome == connectRefused:
			hold, quick := m.refusedHold(te, quickUsed)
			if held, ok := s.refusalLogDue(refusedLogKeyPrefix + geo); ok {
				s.log.Warn("teams inbound: Microsoft refused a socket; trying again", "geo", geo, "status", te.status, "detail", te.message, "next", hold, "held_back", held)
			}
			return nil, connectRefused, hold, quick
		case te.outcome == connectRateLimited:
			s.log.Warn("teams inbound: the socket connect call was rate limited", "geo", geo, "retry_after", te.retryAfter)
			return nil, connectRateLimited, te.retryAfter, false
		case te.outcome == connectProtocolVersion:
			s.log.Error("teams inbound: Microsoft's ticket names a socket-mode protocol version this receiver does not speak", "geo", geo, "supported", supportedProtocolVersion)
			return nil, connectProtocolVersion, m.timing.refusedRetry, false
		}
		s.log.Warn("teams inbound: no ticket for a socket", "geo", geo, "err", te.Error())
		return nil, connectTicketFailed, 0, false
	}
	rawURL, token, err := t.take()
	if err != nil {
		return nil, connectTicketFailed, 0, false
	}
	conn, err := m.signalr.open(ctx, rawURL, token)
	if err != nil {
		s.log.Warn("teams inbound: a socket could not be opened", "geo", geo, "err", describeOpenFailure(err))
		return nil, connectSocketFailed, 0, false
	}
	sock := s.startSocket(geo, conn, t.lifetime)
	wait := time.NewTimer(m.timing.readyWait)
	defer wait.Stop()
	select {
	case <-sock.ready:
	case <-sock.done:
	case <-wait.C:
	case <-ctx.Done():
	}
	// A socket that reported ready counts as ready even where it has ended
	// since, or the bound passed in the same moment: the supervisor sees the
	// close next.
	if sock.reportedReady() {
		s.log.Info("teams inbound: a socket is ready", "geo", geo, "connection", sock.connectionID(), "replacing", replaces != "", "lifetime", t.lifetime)
		return sock, connectReady, 0, false
	}
	if !sock.ended() && ctx.Err() == nil {
		s.log.Warn("teams inbound: a socket did not report ready in time", "geo", geo, "bound", m.timing.readyWait)
	}
	sock.retire(0)
	if sock.closingCode() == closeSocketModeDisabled {
		return nil, connectNoReady, s.socketModeDisabled(geo), false
	}
	return nil, connectNoReady, 0, false
}

// describeOpenFailure words a failure to open a socket for the log: the
// stage and status of a *socketError, and never an error text that could
// hold the socket's URL.
func describeOpenFailure(err error) string {
	var se *socketError
	if errors.As(err, &se) {
		return se.Error()
	}
	return describeFailure(err)
}

// socketModeDisabled logs that Microsoft says the bot is no longer in socket
// mode and returns the wait before the geo is tried again.
func (s *Server) socketModeDisabled(geo string) time.Duration {
	s.log.Warn("teams inbound: Microsoft says the bot is no longer in socket mode; trying again", "geo", geo, "next", s.socket.timing.refusedRetry)
	return s.socket.timing.refusedRetry
}

// superviseGeo keeps one socket open in geo until ctx ends: it brings one
// up, replaces it before its ticket expires, and starts again with a new
// ticket after any close. Every attempt uses a ticket of its own. The failure
// count that sets the wait starts again only once the geo has had a ready
// socket for stableUptime.
func (s *Server) superviseGeo(ctx context.Context, geo string) {
	m := s.socket
	var current *socket
	failures := 0
	// quickUsed counts the quick tries spent on refusals since the geo last
	// had a socket (refusedHold).
	quickUsed := 0
	everReady := false
	// upSince is when the geo last went from no socket to a ready one.
	var upSince time.Time
	stable := func() bool { return time.Since(upSince) >= m.timing.stableUptime }
	// retiring counts the replaced sockets still closing: the supervisor
	// waits for them before it returns.
	var retiring sync.WaitGroup
	defer retiring.Wait()
	for ctx.Err() == nil {
		replaces := ""
		if current != nil && !current.ended() {
			replaces = current.connectionID()
		}
		next, outcome, hold, quick := s.connectGeo(ctx, geo, replaces, quickUsed)
		if ctx.Err() != nil {
			if next != nil {
				next.retire(0)
			}
			break
		}
		m.connects.WithLabelValues(geo, outcome).Inc()
		if next == nil {
			if hold == 0 {
				hold = m.jitter(retryDelay(failures))
			}
			failures++
			if quick {
				quickUsed++
			}
			if !m.pause(ctx, hold) {
				break
			}
			continue
		}
		quickUsed = 0
		replacing := current != nil && !current.ended()
		switch {
		case replacing:
			m.replacements.WithLabelValues(geo).Inc()
			retiring.Add(1)
			go func(old *socket) {
				defer retiring.Done()
				old.retire(m.timing.retireLinger)
			}(current)
		case everReady:
			m.reconnects.WithLabelValues(geo).Inc()
		}
		if !replacing {
			upSince = time.Now()
		}
		everReady = true
		current = next
		m.setCurrent(current)
		due := time.NewTimer(replaceDelay(current.lifetime, m.timing.replaceBefore, m.timing.minReplace))
		select {
		case <-ctx.Done():
		case <-due.C:
			if stable() {
				failures = 0
			}
		case <-current.done:
			if stable() {
				failures = 0
			}
			hold := m.jitter(retryDelay(failures))
			failures++
			if current.closingCode() == closeSocketModeDisabled {
				hold = s.socketModeDisabled(geo)
			}
			current = nil
			m.pause(ctx, hold)
		}
		due.Stop()
	}
	if current != nil {
		current.retire(0)
	}
}

// RunSockets runs socket mode until ctx ends: one supervisor per geo. It
// returns once every socket is closed. Under https delivery it returns at
// once.
func (s *Server) RunSockets(ctx context.Context) {
	if s.socket == nil {
		return
	}
	var wg sync.WaitGroup
	for _, geo := range s.socket.geos {
		wg.Add(1)
		go func() {
			defer wg.Done()
			s.superviseGeo(ctx, geo)
		}()
	}
	wg.Wait()
}

// LogValue keeps slog from ever printing a ticket's URL or token: a ticket
// logs as a fixed word.
func (t *ticket) LogValue() slog.Value { return slog.StringValue(ticketLogWord) }
