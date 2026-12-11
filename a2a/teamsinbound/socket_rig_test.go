package teamsinbound

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// The rig socket mode's tests run on: a fake SignalR service, a fake broker
// that hands out tickets and takes activities, and a receiver wired to both.

const (
	// dialsPerSocket is how many connections one socket takes: the
	// negotiate call's and the WebSocket's.
	dialsPerSocket = 2
	// testWait bounds every wait for something the receiver must do.
	testWait = 15 * time.Second
	// testQuiet is how long a test watches for something that must not
	// happen.
	testQuiet = 300 * time.Millisecond
	// testStableUptime stands in for stableUptime where a test needs a
	// socket to count as having stayed up.
	testStableUptime = 50 * time.Millisecond
	// testEnvelopeID is the envelopeId envelopeFor gives an envelope.
	testEnvelopeID = "pod-59ceeb2a:e118ef0dde1f40ebb215369ec9cfda28"
	// foreignHost is outside the allowed hosts, and the fake's certificate
	// is valid for it: only the receiver's own check keeps it from going
	// there.
	foreignHost = "evil.example.com"
)

// lockedBuffer is a log sink the receiver's goroutines write to and the test
// reads.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// signalrFake is a fake Azure SignalR Service: the negotiate call and the
// WebSocket, over TLS under a certificate for *.service.signalr.net. Every
// geo's host reaches this one server through the rig's dial function.
type signalrFake struct {
	t    *testing.T
	srv  *httptest.Server
	pool *x509.CertPool

	mu sync.Mutex
	// negotiated and upgraded are the bearer tokens presented to negotiate
	// and on the WebSocket's opening request, in order; hosts is where each
	// negotiate call was sent.
	negotiated []string
	upgraded   []string
	hosts      []string
	// connTokens are the connection tokens negotiate handed out.
	connTokens map[string]string
	nextConn   int

	// negotiate, when set, answers a negotiate call in place of the default.
	negotiate func(r *http.Request, n int) (int, string)
	// upgradeStatus, when set, answers the next WebSocket requests with a
	// plain HTTP status, as a proxy that blocks WebSocket does; upgradeFails
	// is how many times.
	upgradeStatus int
	upgradeFails  int
	// holdReady keeps the fake from sending SocketReady on its own;
	// holdNext does so for that many sockets and then stops.
	holdReady bool
	holdNext  int
	// dropNext closes that many sockets right after the handshake, before
	// SocketReady.
	dropNext int
	// handshakeError answers the hub handshake with an error.
	handshakeError bool
	// session, when set, is handed each raw connection in place of the
	// default handshake.
	session func(fs *fakeSocket)

	conns chan *fakeSocket
}

// fakeSocket is the service's end of one socket.
type fakeSocket struct {
	t      *testing.T
	ws     *websocket.Conn
	geo    string
	id     string
	bearer string

	writeMu sync.Mutex
	// in holds the records the receiver sent, pings and its close aside.
	in    chan json.RawMessage
	pings atomic.Int32
	// saidGoodbye is set when the receiver sent the hub's close message.
	saidGoodbye atomic.Bool
	// gone is closed when the receiver's end is closed.
	gone chan struct{}
}

func newSignalrFake(t *testing.T) *signalrFake {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "fake Azure SignalR Service"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
		IsCA:                  true,
		DNSNames:              []string{socketHostSuffix, "*." + socketHostSuffix, foreignHost},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	ms := &signalrFake{t: t, pool: x509.NewCertPool(), connTokens: map[string]string{}, conns: make(chan *fakeSocket, 64)}
	ms.pool.AddCert(cert)
	mux := http.NewServeMux()
	mux.HandleFunc("/client/negotiate", ms.serveNegotiate)
	mux.HandleFunc("/client/", ms.serveSocket)
	ms.srv = httptest.NewUnstartedServer(mux)
	ms.srv.TLS = &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}}
	// A connection the receiver abandons mid-handshake is not this test's news.
	ms.srv.Config.ErrorLog = log.New(io.Discard, "", 0)
	ms.srv.StartTLS()
	t.Cleanup(ms.srv.Close)
	return ms
}

func bearerOf(r *http.Request) string {
	return strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
}

func geoOf(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.Host)
	if err != nil {
		host = r.Host
	}
	return strings.Split(host, ".")[0]
}

func (ms *signalrFake) serveNegotiate(w http.ResponseWriter, r *http.Request) {
	ms.mu.Lock()
	ms.negotiated = append(ms.negotiated, bearerOf(r))
	ms.hosts = append(ms.hosts, r.Host)
	n := len(ms.negotiated)
	custom := ms.negotiate
	ms.nextConn++
	connID := "negotiated-" + strconv.Itoa(ms.nextConn)
	connToken := "ctok-" + strconv.Itoa(ms.nextConn)
	ms.connTokens[connToken] = connID
	ms.mu.Unlock()
	if r.Method != http.MethodPost || r.URL.Query().Get("negotiateVersion") != "1" {
		http.Error(w, "not a negotiate call", http.StatusBadRequest)
		return
	}
	if custom != nil {
		if status, body := custom(r, n); status != 0 {
			w.WriteHeader(status)
			_, _ = io.WriteString(w, body)
			return
		}
	}
	_ = json.NewEncoder(w).Encode(map[string]any{
		"negotiateVersion": 1, "connectionId": connID, "connectionToken": connToken,
		"availableTransports": []map[string]any{
			{"transport": "ServerSentEvents", "transferFormats": []string{"Text"}},
			{"transport": "WebSockets", "transferFormats": []string{"Text", "Binary"}},
		},
	})
}

func (ms *signalrFake) serveSocket(w http.ResponseWriter, r *http.Request) {
	ms.mu.Lock()
	ms.upgraded = append(ms.upgraded, bearerOf(r))
	_, known := ms.connTokens[r.URL.Query().Get("id")]
	refuse := 0
	if ms.upgradeFails > 0 {
		ms.upgradeFails--
		refuse = ms.upgradeStatus
	}
	hold, hsErr, session := ms.holdReady, ms.handshakeError, ms.session
	dropNow := false
	if refuse == 0 && known {
		if ms.holdNext > 0 {
			ms.holdNext--
			hold = true
		}
		if dropNow = ms.dropNext > 0; dropNow {
			ms.dropNext--
		}
	}
	ms.nextConn++
	id := "ms-" + geoOf(r) + "-" + strconv.Itoa(ms.nextConn)
	ms.mu.Unlock()
	if refuse != 0 {
		http.Error(w, "WebSocket is not allowed here", refuse)
		return
	}
	if !known {
		http.Error(w, "no such connection", http.StatusNotFound)
		return
	}
	ws, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
	if err != nil {
		return
	}
	fs := &fakeSocket{t: ms.t, ws: ws, geo: geoOf(r), id: id, bearer: bearerOf(r), in: make(chan json.RawMessage, 256), gone: make(chan struct{})}
	go fs.read()
	if session != nil {
		session(fs)
		return
	}
	hello, ok := fs.take()
	if !ok || !jsonEqual(hello, `{"protocol":"json","version":1}`) {
		ms.t.Errorf("the hub handshake was %q, want the JSON protocol at version 1", hello)
		_ = ws.Close()
		return
	}
	if hsErr {
		fs.sendText(`{"error":"the hub does not speak that protocol"}` + "\x1e")
		return
	}
	fs.send(map[string]any{})
	if dropNow {
		_ = ws.Close()
		return
	}
	if !hold {
		fs.ready()
	}
	ms.conns <- fs
}

// read collects what the receiver sends until its end closes.
func (fs *fakeSocket) read() {
	defer close(fs.gone)
	for {
		_, data, err := fs.ws.ReadMessage()
		if err != nil {
			return
		}
		for _, rec := range bytes.Split(bytes.TrimSuffix(data, []byte{recordSeparator}), []byte{recordSeparator}) {
			var probe struct {
				Type int `json:"type"`
			}
			_ = json.Unmarshal(rec, &probe)
			switch probe.Type {
			case hubPing:
				fs.pings.Add(1)
			case hubClose:
				fs.saidGoodbye.Store(true)
			default:
				fs.in <- json.RawMessage(bytes.Clone(rec))
			}
		}
	}
}

// take is the next record the receiver sent, or false when none arrives.
func (fs *fakeSocket) take() (json.RawMessage, bool) {
	select {
	case rec := <-fs.in:
		return rec, true
	case <-time.After(testWait):
		return nil, false
	}
}

// send writes records as one frame.
func (fs *fakeSocket) send(records ...any) {
	var frame []byte
	for _, rec := range records {
		b, err := json.Marshal(rec)
		if err != nil {
			fs.t.Fatal(err)
		}
		frame = append(append(frame, b...), recordSeparator)
	}
	fs.sendText(string(frame))
}

func (fs *fakeSocket) sendText(frame string) {
	fs.writeMu.Lock()
	defer fs.writeMu.Unlock()
	_ = fs.ws.WriteMessage(websocket.TextMessage, []byte(frame))
}

// ready calls SocketReady with the socket's connection id.
func (fs *fakeSocket) ready() {
	fs.send(map[string]any{"type": 1, "target": "SocketReady", "arguments": []any{map[string]any{"connectionId": fs.id}}})
}

// activity calls Activity under an invocation id.
func (fs *fakeSocket) activity(invocation string, envelope any) {
	fs.send(map[string]any{"type": 1, "invocationId": invocation, "target": "Activity", "arguments": []any{envelope}})
}

// closing calls SocketClosing with a code.
func (fs *fakeSocket) closing(code string) {
	fs.send(map[string]any{"type": 1, "target": "SocketClosing", "arguments": []any{map[string]any{"code": code}}})
}

// reply is a completion's parts.
type reply struct {
	Type         int    `json:"type"`
	InvocationID string `json:"invocationId"`
	Error        string `json:"error"`
	Result       struct {
		ProtocolVersion json.RawMessage `json:"protocolVersion"`
		EnvelopeID      *string         `json:"envelopeId"`
		Status          int             `json:"status"`
		Body            json.RawMessage `json:"body"`
	} `json:"result"`
}

// names reports whether the reply frame carries protocol version 1 and the
// given envelopeId, which Microsoft requires of every reply.
func (r reply) names(envelopeID string) bool {
	return string(r.Result.ProtocolVersion) == "1" && r.Result.EnvelopeID != nil && *r.Result.EnvelopeID == envelopeID
}

// completion is the next record the receiver sent, which must be a
// completion.
func (fs *fakeSocket) completion(t *testing.T) reply {
	t.Helper()
	rec, ok := fs.take()
	if !ok {
		t.Fatal("the receiver sent no completion")
	}
	var r reply
	if err := json.Unmarshal(rec, &r); err != nil || r.Type != hubCompletion {
		t.Fatalf("the receiver sent %q, want a completion", rec)
	}
	return r
}

// drop closes the service's end with no notice.
func (fs *fakeSocket) drop() { _ = fs.ws.Close() }

// closed reports whether the receiver's end has closed.
func (fs *fakeSocket) closed() bool {
	select {
	case <-fs.gone:
		return true
	default:
		return false
	}
}

func jsonEqual(got []byte, want string) bool {
	var a, b any
	if json.Unmarshal(got, &a) != nil || json.Unmarshal([]byte(want), &b) != nil {
		return false
	}
	ab, _ := json.Marshal(a)
	bb, _ := json.Marshal(b)
	return bytes.Equal(ab, bb)
}

// ticketAsk is one ticket request the broker got.
type ticketAsk struct {
	Geo      string `json:"geo"`
	Replaces string `json:"replaces"`
	bearer   string
}

// socketBroker is a fake credential broker for socket mode: the ticket
// route and the activity intake.
type socketBroker struct {
	t   *testing.T
	srv *httptest.Server

	mu     sync.Mutex
	asks   []ticketAsk
	issued []string
	// ticket, when set, answers the n-th ticket request (from 1) in place
	// of the default; a zero status falls through to the default.
	ticket func(ask ticketAsk, n int) (int, http.Header, string)
	// expiresIn is the lifetime of the n-th ticket, in seconds.
	expiresIn func(n int) float64
	// urlFor is the socket URL of the n-th ticket.
	urlFor func(geo string, n int) string

	events      []string
	eventBearer string
	// eventStatus answers the intake; hold, when set, keeps the n-th intake
	// call (from 1) waiting until the channel it returns is closed.
	eventStatus atomic.Int32
	hold        func(n int) <-chan struct{}
}

func newSocketBroker(t *testing.T) *socketBroker {
	t.Helper()
	b := &socketBroker{t: t}
	b.eventStatus.Store(http.StatusAccepted)
	b.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == relaySocketPath:
			b.serveTicket(w, r)
		case r.Method == http.MethodPost && r.URL.Path == relayEventsPath:
			b.serveEvent(w, r)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(b.srv.Close)
	return b
}

func (b *socketBroker) serveTicket(w http.ResponseWriter, r *http.Request) {
	var ask ticketAsk
	body, _ := io.ReadAll(r.Body)
	if err := json.Unmarshal(body, &ask); err != nil {
		http.Error(w, "bad ask", http.StatusBadRequest)
		return
	}
	ask.bearer = bearerOf(r)
	b.mu.Lock()
	b.asks = append(b.asks, ask)
	n := len(b.asks)
	custom, expiresIn, urlFor := b.ticket, b.expiresIn, b.urlFor
	b.mu.Unlock()
	if custom != nil {
		if status, header, answer := custom(ask, n); status != 0 {
			for k, v := range header {
				w.Header()[k] = v
			}
			w.WriteHeader(status)
			_, _ = io.WriteString(w, answer)
			return
		}
	}
	token := fmt.Sprintf("one-socket-token-%s-%d", ask.Geo, n)
	b.mu.Lock()
	b.issued = append(b.issued, token)
	b.mu.Unlock()
	lifetime := 600.0
	if expiresIn != nil {
		lifetime = expiresIn(n)
	}
	socketURL := "https://" + ask.Geo + "." + socketHostSuffix + "/client/?hub=teams"
	if urlFor != nil {
		socketURL = urlFor(ask.Geo, n)
	}
	_ = json.NewEncoder(w).Encode(map[string]any{"url": socketURL, "accessToken": token, "expiresIn": lifetime, "protocolVersion": 1})
}

func (b *socketBroker) serveEvent(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	b.mu.Lock()
	b.events = append(b.events, string(body))
	b.eventBearer = r.Header.Get("Authorization")
	n := len(b.events)
	hold := b.hold
	b.mu.Unlock()
	if hold != nil {
		if gate := hold(n); gate != nil {
			select {
			case <-gate:
			case <-r.Context().Done():
				return
			}
		}
	}
	w.WriteHeader(int(b.eventStatus.Load()))
	_, _ = w.Write([]byte(`{"status":"accepted"}`))
}

func (b *socketBroker) askCount() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return len(b.asks)
}

func (b *socketBroker) ask(i int) ticketAsk {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.asks[i]
}

func (b *socketBroker) eventCount() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return len(b.events)
}

func (b *socketBroker) event(i int) string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.events[i]
}

// socketRig is a receiver in socket mode wired to the two fakes.
type socketRig struct {
	t    *testing.T
	ms   *signalrFake
	br   *socketBroker
	srv  *Server
	logs *lockedBuffer

	// dials counts the connections the SignalR client opened; failDial
	// makes the next ones fail.
	dials    atomic.Int32
	failDial atomic.Bool

	pauseMu sync.Mutex
	pauses  []time.Duration

	cancel context.CancelFunc
	done   chan struct{}
}

// newSocketRig builds a receiver in socket mode for the one geo "amer"; a
// test that wants the three sets r.srv.socket.geos before start.
func newSocketRig(t *testing.T) *socketRig {
	t.Helper()
	r := &socketRig{t: t, ms: newSignalrFake(t), br: newSocketBroker(t), logs: &lockedBuffer{}, done: make(chan struct{})}
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("projected-sa-token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := FromEnv(func(k string) string {
		return map[string]string{
			EnvAppID: testAppID, EnvTenantID: testTenantID, EnvRelayURL: r.br.srv.URL,
			EnvTokenPath: tokenPath, EnvDelivery: DeliverySocket,
		}[k]
	})
	if err != nil {
		t.Fatal(err)
	}
	r.srv = NewServer(cfg, slog.New(slog.NewJSONHandler(r.logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	m := r.srv.socket
	m.geos = []string{"amer"}
	// The tests name ticket lifetimes of about a second; the floor on the
	// replacement interval has a test of its own.
	m.timing.minReplace = 0
	dial := func(ctx context.Context, _, addr string) (net.Conn, error) {
		r.dials.Add(1)
		if r.failDial.Load() {
			// The shape of a real dial failure, whose text names the address.
			return nil, &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("refused by the test: " + addr)}
		}
		return (&net.Dialer{}).DialContext(ctx, "tcp", r.ms.srv.Listener.Addr().String())
	}
	transport := &http.Transport{DialContext: dial, TLSClientConfig: &tls.Config{RootCAs: r.ms.pool}}
	t.Cleanup(transport.CloseIdleConnections)
	m.signalr.http.Transport = transport
	m.signalr.dialer = &websocket.Dialer{NetDialContext: dial, TLSClientConfig: &tls.Config{RootCAs: r.ms.pool}, HandshakeTimeout: webSocketDialTimeout}
	// Waits between attempts are recorded and cut to a moment; the schedule
	// is asserted on what was asked for.
	m.jitter = func(d time.Duration) time.Duration { return d }
	m.pause = func(ctx context.Context, d time.Duration) bool {
		r.pauseMu.Lock()
		r.pauses = append(r.pauses, d)
		r.pauseMu.Unlock()
		return pauseFor(ctx, 2*time.Millisecond)
	}
	return r
}

// start runs socket mode until the test ends.
func (r *socketRig) start() {
	ctx, cancel := context.WithCancel(context.Background())
	r.cancel = cancel
	go func() {
		defer close(r.done)
		r.srv.RunSockets(ctx)
	}()
	r.t.Cleanup(r.stop)
}

// stop ends socket mode and waits for it.
func (r *socketRig) stop() {
	r.cancel()
	select {
	case <-r.done:
	case <-time.After(testWait):
		r.t.Error("socket mode did not stop")
	}
}

// socket is the next socket the receiver opened and completed the handshake
// on.
func (r *socketRig) socket() *fakeSocket {
	r.t.Helper()
	select {
	case fs := <-r.ms.conns:
		return fs
	case <-time.After(testWait):
		r.t.Fatal("the receiver opened no socket")
		return nil
	}
}

func (r *socketRig) pausesSoFar() []time.Duration {
	r.pauseMu.Lock()
	defer r.pauseMu.Unlock()
	return append([]time.Duration(nil), r.pauses...)
}

// eventually waits for cond.
func (r *socketRig) eventually(what string, cond func() bool) {
	r.t.Helper()
	deadline := time.Now().Add(testWait)
	for !cond() {
		if time.Now().After(deadline) {
			r.t.Fatalf("never happened: %s\nlog:\n%s", what, r.logs.String())
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func (r *socketRig) status(path string) (int, string) {
	rec := httptest.NewRecorder()
	r.srv.StatusHandler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec.Code, rec.Body.String()
}

// metric reads one series of the receiver's metrics, named without the
// namespace.
func (r *socketRig) metric(series string) float64 {
	r.t.Helper()
	_, body := r.status(MetricsPath)
	for _, line := range strings.Split(body, "\n") {
		if rest, ok := strings.CutPrefix(line, metricsNamespace+"_"+series+" "); ok {
			v, err := strconv.ParseFloat(rest, 64)
			if err != nil {
				r.t.Fatalf("series %s: %v", series, err)
			}
			return v
		}
	}
	r.t.Fatalf("no series %s", series)
	return 0
}

// statusPage asks a server's status handler for path.
func statusPage(srv *Server, path string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	srv.StatusHandler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

// envelopeFor wraps an activity as Microsoft's Activity call does.
func envelopeFor(payload string, overrides map[string]any) map[string]any {
	env := map[string]any{
		"payload":    json.RawMessage(payload),
		"botKey":     testAppID,
		"headers":    map[string]any{"Content-Type": "application/json"},
		"envelopeId": testEnvelopeID,
	}
	for k, v := range overrides {
		if v == nil {
			delete(env, k)
		} else {
			env[k] = v
		}
	}
	return env
}
