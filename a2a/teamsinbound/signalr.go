package teamsinbound

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gorilla/websocket"
)

// The part of SignalR socket mode needs: negotiate, the JSON hub handshake,
// pings, an invocation from the server answered with a completion, and close.
// This file is that client and knows nothing of Teams; socket.go is the
// supervisor that uses it. Every value below is the SignalR protocol's own,
// taken from its published transport and hub protocol specifications, not
// from Microsoft's socket-mode pages.
const (
	// recordSeparator ends every JSON hub protocol message.
	recordSeparator byte = 0x1e
	// hubProtocolName and hubProtocolVersion are what the handshake asks
	// for: the JSON hub protocol, version 1.
	hubProtocolName    = "json"
	hubProtocolVersion = 1
	// negotiatePathSuffix is appended to the hub URL's path for the
	// negotiate call; negotiateVersionParam asks for the version whose
	// answer carries a connection token.
	negotiatePathSuffix   = "/negotiate"
	negotiateVersionParam = "negotiateVersion"
	negotiateVersionAsked = "1"
	// connectionTokenParam carries the negotiated connection token on the
	// WebSocket URL.
	connectionTokenParam = "id"
	// webSocketsTransport and textTransferFormat are the one transport and
	// format this client speaks; a negotiate answer that offers neither is
	// refused.
	webSocketsTransport = "WebSockets"
	textTransferFormat  = "Text"
	// The schemes: the ticket and a negotiate redirect name an https URL,
	// and the WebSocket is opened on the same host over wss.
	socketURLScheme    = "https"
	webSocketURLScheme = "wss"
	// socketHostSuffix is Azure SignalR Service: a socket URL names this
	// host or a name under it, or nothing is dialled. The broker holds the
	// ticket's URL to the same rule (TEAMS_SOCKET_SIGNALR_HOST).
	socketHostSuffix = "service.signalr.net"
	// An IP literal is not a name under the suffix, even when its zone or
	// its text ends with it, so a socket URL's host that opens with
	// socketHostIPLiteralPrefix or holds one of socketHostRefusedChars is
	// refused. The broker refuses the same
	// (TEAMS_SOCKET_HOST_IP_LITERAL_PREFIX, TEAMS_SOCKET_HOST_REFUSED_CHARS).
	socketHostIPLiteralPrefix = "["
	socketHostRefusedChars    = ":%["
	// The JSON hub protocol's message types this client acts on. Every
	// other type is read and dropped.
	hubInvocation = 1
	hubCompletion = 3
	hubPing       = 6
	hubClose      = 7
	// The keys of a hub message, a negotiate answer and a handshake.
	hubKeyType           = "type"
	hubKeyTarget         = "target"
	hubKeyInvocationID   = "invocationId"
	hubKeyArguments      = "arguments"
	hubKeyError          = "error"
	hubKeyAllowReconnect = "allowReconnect"
	negotiateKeyURL      = "url"
	negotiateKeyToken    = "accessToken"
	negotiateKeyID       = "connectionId"
	negotiateKeyConnTok  = "connectionToken"
	negotiateKeyVersion  = "negotiateVersion"
	negotiateKeyOffers   = "availableTransports"
	negotiateKeyName     = "transport"
	negotiateKeyFormats  = "transferFormats"
	// maxFrameBytes is the hard bound on one WebSocket message. An
	// activity is at most maxBodyBytes; the envelope around it and the
	// escaping of a payload carried as a string fit in four times that. A
	// larger frame closes the socket unread.
	maxFrameBytes = 4 * maxBodyBytes
	// negotiateMaxBytes bounds a negotiate answer: a URL, two ids and a
	// token.
	negotiateMaxBytes = 64 << 10
	// negotiateMaxRedirects bounds how many times a negotiate answer may
	// name another URL before the attempt is abandoned.
	negotiateMaxRedirects = 3
	// negotiateTimeout bounds one negotiate call, and webSocketDialTimeout
	// the WebSocket's opening handshake.
	negotiateTimeout     = 15 * time.Second
	webSocketDialTimeout = 15 * time.Second
	// hubHandshakeTimeout bounds the wait for the hub handshake's answer,
	// SignalR's default.
	hubHandshakeTimeout = 15 * time.Second
	// keepAliveInterval is how often this client pings, and serverTimeout
	// how long the socket may stay silent before it is taken for dead:
	// SignalR's defaults for a client.
	keepAliveInterval = 15 * time.Second
	serverTimeout     = 30 * time.Second
	// frameWriteTimeout bounds one write.
	frameWriteTimeout = 10 * time.Second
	// The stages an open can fail at, as a log line names them.
	stageURL       = "url"
	stageNegotiate = "negotiate"
	stageDial      = "websocket"
	stageHandshake = "handshake"
	// The remaining keys this client writes.
	hubKeyProtocol = "protocol"
	hubKeyVersion  = "version"
	hubKeyResult   = "result"
	// The base and width a URL's port is parsed with.
	portBase = 10
	portBits = 16
	// errMethodNotFound answers an invocation this client has no handler
	// for and that asks for a result.
	errMethodNotFound = "this client serves no such method"
)

// The fixed frames this client sends.
var (
	hubHandshakeRequest = hubRecord(map[string]any{hubKeyProtocol: hubProtocolName, hubKeyVersion: hubProtocolVersion})
	hubPingFrame        = hubRecord(map[string]any{hubKeyType: hubPing})
	hubCloseFrame       = hubRecord(map[string]any{hubKeyType: hubClose})
)

// Errors of the strict decoder and the frame parser. None carries input.
var (
	errNotUTF8        = errors.New("the frame is not UTF-8")
	errDuplicateKey   = errors.New("a JSON object names a key twice")
	errTrailingData   = errors.New("data follows the JSON value")
	errUnterminated   = errors.New("the frame does not end with the record separator")
	errEmptyRecord    = errors.New("the frame holds an empty record")
	errWrongType      = errors.New("a field has the wrong JSON type")
	errMissingField   = errors.New("a required field is missing")
	errBinaryFrame    = errors.New("the frame is not a text frame")
	errSocketURL      = errors.New("the socket URL is not an https URL on Azure SignalR Service")
	errNoWebSockets   = errors.New("the negotiate answer does not offer WebSockets with the text format")
	errTooManyHops    = errors.New("the negotiate answer redirected too many times")
	errNegotiateError = errors.New("the negotiate answer is an error")
	errHandshakeError = errors.New("the hub refused the handshake")
)

// socketError is a failure to open a socket, worded for a log line: the
// stage, the HTTP status where one was answered, and a fixed description.
// It never holds a URL, a token or anything read from the peer.
type socketError struct {
	stage  string
	status int
	detail string
}

func (e *socketError) Error() string {
	if e.status != 0 {
		return fmt.Sprintf("%s: %s (status %d)", e.stage, e.detail, e.status)
	}
	return e.stage + ": " + e.detail
}

// describeFailure words an error without its text: net/http and the
// WebSocket dialer put the URL, query included, into theirs.
func describeFailure(err error) string {
	var (
		dnsErr   *net.DNSError
		certErr  *tls.CertificateVerificationError
		closeErr *websocket.CloseError
		opErr    *net.OpError
		netErr   net.Error
		own      *socketError
	)
	switch {
	case errors.As(err, &own):
		return own.detail
	case isOwnError(err):
		return err.Error()
	case errors.Is(err, context.Canceled):
		return "stopped"
	case errors.Is(err, context.DeadlineExceeded):
		return "timed out"
	case errors.Is(err, websocket.ErrBadHandshake):
		return "the WebSocket request was not accepted"
	case errors.Is(err, websocket.ErrReadLimit):
		return "a frame is larger than this receiver accepts"
	case errors.As(err, &closeErr):
		return "closed by the peer with WebSocket code " + strconv.Itoa(closeErr.Code)
	case errors.As(err, &dnsErr):
		return "the host name did not resolve"
	case errors.As(err, &certErr):
		return "the certificate was not accepted"
	case errors.As(err, &netErr) && netErr.Timeout():
		return "timed out"
	case errors.As(err, &opErr):
		return "the connection failed on " + opErr.Op
	case errors.Is(err, io.EOF), errors.Is(err, io.ErrUnexpectedEOF):
		return "the connection ended"
	default:
		return "failed"
	}
}

// isOwnError reports an error declared in this file, whose text is fixed.
func isOwnError(err error) bool {
	for _, own := range []error{
		errNotUTF8, errDuplicateKey, errTrailingData, errUnterminated, errEmptyRecord, errWrongType,
		errMissingField, errBinaryFrame, errSocketURL, errNoWebSockets, errTooManyHops, errNegotiateError,
		errHandshakeError, errNotAnObject,
	} {
		if errors.Is(err, own) {
			return true
		}
	}
	return false
}

// strictObject decodes one JSON object and nothing else: valid UTF-8, an
// object at the top, no key named twice, and no data after it. Keys keep
// their exact spelling, so a caller that looks one up does not match another
// case of it, which encoding/json's struct decoding would.
func strictObject(data []byte) (map[string]json.RawMessage, error) {
	if !utf8.Valid(data) {
		return nil, errNotUTF8
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	tok, err := dec.Token()
	if err != nil {
		return nil, errNotAnObject
	}
	if d, ok := tok.(json.Delim); !ok || d != '{' {
		return nil, errNotAnObject
	}
	out := map[string]json.RawMessage{}
	for dec.More() {
		keyTok, err := dec.Token()
		if err != nil {
			return nil, errNotAnObject
		}
		key, ok := keyTok.(string)
		if !ok {
			return nil, errNotAnObject
		}
		if _, dup := out[key]; dup {
			return nil, errDuplicateKey
		}
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil {
			return nil, errNotAnObject
		}
		out[key] = raw
	}
	if _, err := dec.Token(); err != nil {
		return nil, errNotAnObject
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errTrailingData
	}
	return out, nil
}

// strictString reads key as a JSON string. Absent is ("", false, nil); any
// other JSON type, null included, is errWrongType.
func strictString(obj map[string]json.RawMessage, key string) (string, bool, error) {
	raw, ok := obj[key]
	if !ok {
		return "", false, nil
	}
	if len(raw) == 0 || raw[0] != '"' {
		return "", true, errWrongType
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return "", true, errWrongType
	}
	return s, true, nil
}

// strictInt reads key as a JSON integer. Absent is (0, false, nil); a
// fraction, an exponent or any other JSON type is errWrongType.
func strictInt(obj map[string]json.RawMessage, key string) (int, bool, error) {
	raw, ok := obj[key]
	if !ok {
		return 0, false, nil
	}
	n, err := strconv.Atoi(string(raw))
	if err != nil {
		return 0, true, errWrongType
	}
	return n, true, nil
}

// strictArray reads key as a JSON array of raw elements.
func strictArray(obj map[string]json.RawMessage, key string) ([]json.RawMessage, bool, error) {
	raw, ok := obj[key]
	if !ok {
		return nil, false, nil
	}
	if len(raw) == 0 || raw[0] != '[' {
		return nil, true, errWrongType
	}
	var out []json.RawMessage
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, true, errWrongType
	}
	return out, true, nil
}

// hubMessage is the part of a JSON hub protocol message this client reads.
type hubMessage struct {
	Type           int
	Target         string
	InvocationID   string
	Arguments      []json.RawMessage
	HasError       bool
	AllowReconnect bool
}

// parseFrame splits one WebSocket text message into its hub messages. Every
// record ends with the record separator and is one strict JSON object with an
// integer type; an invocation names its target and carries an arguments
// array. A frame that breaks any of that is an error and the socket is
// closed: nothing in it is acted on.
func parseFrame(data []byte) ([]hubMessage, error) {
	records, err := splitRecords(data)
	if err != nil {
		return nil, err
	}
	out := make([]hubMessage, 0, len(records))
	for _, rec := range records {
		msg, err := parseHubMessage(rec)
		if err != nil {
			return nil, err
		}
		out = append(out, msg)
	}
	return out, nil
}

// splitRecords cuts a frame at its record separators. The frame must end with
// one, and no record may be empty.
func splitRecords(data []byte) ([][]byte, error) {
	if len(data) == 0 || data[len(data)-1] != recordSeparator {
		return nil, errUnterminated
	}
	records := bytes.Split(data[:len(data)-1], []byte{recordSeparator})
	for _, rec := range records {
		if len(bytes.TrimSpace(rec)) == 0 {
			return nil, errEmptyRecord
		}
	}
	return records, nil
}

// parseHubMessage reads one record.
func parseHubMessage(rec []byte) (hubMessage, error) {
	obj, err := strictObject(rec)
	if err != nil {
		return hubMessage{}, err
	}
	kind, ok, err := strictInt(obj, hubKeyType)
	if err != nil {
		return hubMessage{}, err
	}
	if !ok {
		return hubMessage{}, errMissingField
	}
	msg := hubMessage{Type: kind}
	switch kind {
	case hubInvocation:
		target, ok, err := strictString(obj, hubKeyTarget)
		if err != nil {
			return hubMessage{}, err
		}
		if !ok || target == "" {
			return hubMessage{}, errMissingField
		}
		msg.Target = target
		args, ok, err := strictArray(obj, hubKeyArguments)
		if err != nil {
			return hubMessage{}, err
		}
		if !ok {
			return hubMessage{}, errMissingField
		}
		msg.Arguments = args
		if msg.InvocationID, _, err = strictString(obj, hubKeyInvocationID); err != nil {
			return hubMessage{}, err
		}
	case hubClose:
		if _, msg.HasError, err = strictString(obj, hubKeyError); err != nil {
			return hubMessage{}, err
		}
		if raw, ok := obj[hubKeyAllowReconnect]; ok {
			if err := json.Unmarshal(raw, &msg.AllowReconnect); err != nil {
				return hubMessage{}, errWrongType
			}
		}
	}
	return msg, nil
}

// hubRecord encodes v and ends it with the record separator.
func hubRecord(v any) []byte {
	b, err := json.Marshal(v)
	if err != nil {
		// Every caller passes maps and strings this package builds.
		panic(err)
	}
	return append(b, recordSeparator)
}

// completionFrame answers the invocation id with a result, and
// completionErrorFrame with an error.
func completionFrame(id string, result json.RawMessage) []byte {
	return hubRecord(map[string]any{hubKeyType: hubCompletion, hubKeyInvocationID: id, hubKeyResult: result})
}

func completionErrorFrame(id, msg string) []byte {
	return hubRecord(map[string]any{hubKeyType: hubCompletion, hubKeyInvocationID: id, hubKeyError: msg})
}

// allowedSocketURL parses a socket URL and refuses any that is not https, on
// Azure SignalR Service, and free of userinfo. The host is compared on whole
// labels, so "xservice.signalr.net" and "service.signalr.net.example.com"
// are refused, and so is an IP literal. The suffix bounds where this receiver
// dials; it does not show who answers there.
func allowedSocketURL(raw string) (*url.URL, error) {
	for i := 0; i < len(raw); i++ {
		// Printable ASCII alone, and no backslash, which URL parsers
		// disagree on.
		if raw[i] <= ' ' || raw[i] > '~' || raw[i] == '\\' {
			return nil, errSocketURL
		}
	}
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != socketURLScheme || u.User != nil || u.Opaque != "" {
		return nil, errSocketURL
	}
	if port := u.Port(); port != "" {
		if _, err := strconv.ParseUint(port, portBase, portBits); err != nil {
			return nil, errSocketURL
		}
	}
	host := strings.ToLower(u.Hostname())
	if strings.HasPrefix(u.Host, socketHostIPLiteralPrefix) || strings.ContainsAny(host, socketHostRefusedChars) {
		return nil, errSocketURL
	}
	if host != socketHostSuffix && !strings.HasSuffix(host, "."+socketHostSuffix) {
		return nil, errSocketURL
	}
	return u, nil
}

// negotiateURL is where the negotiate call for hub goes: the hub URL with
// the negotiate suffix on its path and the version asked for in its query.
func negotiateURL(hub *url.URL) string {
	u := *hub
	u.Path = strings.TrimSuffix(u.Path, "/") + negotiatePathSuffix
	u.RawPath = ""
	q := u.Query()
	q.Set(negotiateVersionParam, negotiateVersionAsked)
	u.RawQuery = q.Encode()
	return u.String()
}

// webSocketURL is the hub URL over wss with the negotiated connection token.
func webSocketURL(hub *url.URL, connectionToken string) string {
	u := *hub
	u.Scheme = webSocketURLScheme
	q := u.Query()
	q.Set(connectionTokenParam, connectionToken)
	u.RawQuery = q.Encode()
	return u.String()
}

// negotiated is a negotiate answer: either another URL to negotiate at, with
// the token to present there, or a connection.
type negotiated struct {
	redirectURL     string
	redirectToken   string
	connectionID    string
	connectionToken string
}

// parseNegotiate reads a negotiate answer strictly. A connection must offer
// WebSockets with the text format.
func parseNegotiate(body []byte) (negotiated, error) {
	obj, err := strictObject(body)
	if err != nil {
		return negotiated{}, err
	}
	if _, isErr := obj[hubKeyError]; isErr {
		return negotiated{}, errNegotiateError
	}
	var n negotiated
	if next, ok, err := strictString(obj, negotiateKeyURL); err != nil {
		return negotiated{}, err
	} else if ok {
		// An empty url is no redirect: read as one it would pass for an
		// answer with no connection in it.
		if next == "" {
			return negotiated{}, errMissingField
		}
		n.redirectURL = next
		if n.redirectToken, _, err = strictString(obj, negotiateKeyToken); err != nil {
			return negotiated{}, err
		}
		return n, nil
	}
	var ok bool
	if n.connectionID, ok, err = strictString(obj, negotiateKeyID); err != nil {
		return negotiated{}, err
	} else if !ok || n.connectionID == "" {
		return negotiated{}, errMissingField
	}
	// From negotiate version 1 the answer carries a connection token for the
	// URL beside the connection id; before it, the id is both.
	version, _, err := strictInt(obj, negotiateKeyVersion)
	if err != nil {
		return negotiated{}, err
	}
	n.connectionToken = n.connectionID
	if version > 0 {
		if n.connectionToken, ok, err = strictString(obj, negotiateKeyConnTok); err != nil {
			return negotiated{}, err
		} else if !ok || n.connectionToken == "" {
			return negotiated{}, errMissingField
		}
	}
	offers, _, err := strictArray(obj, negotiateKeyOffers)
	if err != nil {
		return negotiated{}, err
	}
	for _, raw := range offers {
		offer, err := strictObject(raw)
		if err != nil {
			return negotiated{}, err
		}
		name, _, err := strictString(offer, negotiateKeyName)
		if err != nil {
			return negotiated{}, err
		}
		formats, _, err := strictArray(offer, negotiateKeyFormats)
		if err != nil {
			return negotiated{}, err
		}
		if name != webSocketsTransport {
			continue
		}
		for _, f := range formats {
			if string(f) == strconv.Quote(textTransferFormat) {
				return n, nil
			}
		}
	}
	return negotiated{}, errNoWebSockets
}

// signalrClient opens SignalR connections. http makes the negotiate call and
// follows no HTTP redirect; dialer opens the WebSocket. Both read the proxy
// from the environment, which the receiver's pod carries where spec.proxy is
// set, and verify the peer against the system roots or the bundle the
// environment names. Tests replace both.
type signalrClient struct {
	http   *http.Client
	dialer *websocket.Dialer
	timing *socketTiming
}

func newSignalrClient(timing *socketTiming) *signalrClient {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	return &signalrClient{
		http: &http.Client{
			Transport:     transport,
			Timeout:       negotiateTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		dialer: &websocket.Dialer{Proxy: http.ProxyFromEnvironment, HandshakeTimeout: webSocketDialTimeout},
		timing: timing,
	}
}

// bearerHeader presents the socket's access token to the SignalR service, on
// the negotiate call and on the WebSocket's opening request alike. A header
// and not the access_token query parameter, so the token is in no URL.
func bearerHeader(token string) http.Header {
	return http.Header{authorizationHeader: []string{bearerScheme + token}}
}

// open negotiates at rawURL under token, follows a negotiate redirect only
// to another allowed URL, opens the WebSocket and completes the hub
// handshake. Every failure is a *socketError.
func (c *signalrClient) open(ctx context.Context, rawURL, token string) (*signalrConn, error) {
	hub, err := allowedSocketURL(rawURL)
	if err != nil {
		return nil, &socketError{stage: stageURL, detail: describeFailure(err)}
	}
	var conn negotiated
	for hop := 0; ; hop++ {
		if hop > negotiateMaxRedirects {
			return nil, &socketError{stage: stageNegotiate, detail: describeFailure(errTooManyHops)}
		}
		answer, status, err := c.negotiate(ctx, hub, token)
		if err != nil {
			return nil, &socketError{stage: stageNegotiate, status: status, detail: describeFailure(err)}
		}
		if answer.redirectURL == "" {
			conn = answer
			break
		}
		if hub, err = allowedSocketURL(answer.redirectURL); err != nil {
			return nil, &socketError{stage: stageURL, detail: describeFailure(err)}
		}
		if answer.redirectToken != "" {
			token = answer.redirectToken
		}
	}
	ws, resp, err := c.dialer.DialContext(ctx, webSocketURL(hub, conn.connectionToken), bearerHeader(token))
	if err != nil {
		status := 0
		if resp != nil {
			// What a proxy that blocks WebSocket answers with.
			status = resp.StatusCode
		}
		return nil, &socketError{stage: stageDial, status: status, detail: describeFailure(err)}
	}
	ws.SetReadLimit(maxFrameBytes)
	sc := &signalrConn{ws: ws, connectionID: conn.connectionID, timing: c.timing}
	if err := sc.handshake(); err != nil {
		_ = ws.Close()
		return nil, &socketError{stage: stageHandshake, detail: describeFailure(err)}
	}
	return sc, nil
}

// negotiate makes one negotiate call and reads its answer. The status is
// returned for the log where the call was answered.
func (c *signalrClient) negotiate(ctx context.Context, hub *url.URL, token string) (negotiated, int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, negotiateURL(hub), http.NoBody)
	if err != nil {
		return negotiated{}, 0, err
	}
	req.Header = bearerHeader(token)
	resp, err := c.http.Do(req)
	if err != nil {
		return negotiated{}, 0, err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return negotiated{}, resp.StatusCode, errNegotiateError
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, negotiateMaxBytes+1))
	if err != nil {
		return negotiated{}, resp.StatusCode, err
	}
	if len(body) > negotiateMaxBytes {
		return negotiated{}, resp.StatusCode, errNegotiateError
	}
	answer, err := parseNegotiate(body)
	return answer, resp.StatusCode, err
}

// signalrConn is one open SignalR connection. Reads come from one goroutine;
// writes from any, one at a time.
type signalrConn struct {
	ws           *websocket.Conn
	connectionID string
	timing       *socketTiming
	writeMu      sync.Mutex
	// pending holds messages that arrived in the same frame as the
	// handshake's answer.
	pending []hubMessage
}

// handshake asks for the JSON hub protocol and reads the answer: an empty
// object, or one with an error. The service may put its first messages in
// the same frame.
func (c *signalrConn) handshake() error {
	if err := c.write(hubHandshakeRequest); err != nil {
		return err
	}
	_ = c.ws.SetReadDeadline(time.Now().Add(c.timing.handshake))
	kind, data, err := c.ws.ReadMessage()
	if err != nil {
		return err
	}
	if kind != websocket.TextMessage {
		return errBinaryFrame
	}
	records, err := splitRecords(data)
	if err != nil {
		return err
	}
	answer, err := strictObject(records[0])
	if err != nil {
		return err
	}
	if _, refused := answer[hubKeyError]; refused {
		return errHandshakeError
	}
	for _, rec := range records[1:] {
		msg, err := parseHubMessage(rec)
		if err != nil {
			return err
		}
		c.pending = append(c.pending, msg)
	}
	return nil
}

// read returns the next frame's messages. A socket silent for the server
// timeout is an error, as is a binary frame, a frame over maxFrameBytes and
// one parseFrame refuses.
func (c *signalrConn) read() ([]hubMessage, error) {
	if len(c.pending) > 0 {
		out := c.pending
		c.pending = nil
		return out, nil
	}
	_ = c.ws.SetReadDeadline(time.Now().Add(c.timing.serverTimeout))
	kind, data, err := c.ws.ReadMessage()
	if err != nil {
		return nil, err
	}
	if kind != websocket.TextMessage {
		return nil, errBinaryFrame
	}
	return parseFrame(data)
}

// write sends one encoded record.
func (c *signalrConn) write(record []byte) error {
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	_ = c.ws.SetWriteDeadline(time.Now().Add(frameWriteTimeout))
	return c.ws.WriteMessage(websocket.TextMessage, record)
}

// close says goodbye in the hub protocol and on the WebSocket, then closes
// the connection. Errors are dropped: the peer may already be gone.
func (c *signalrConn) close() {
	_ = c.write(hubCloseFrame)
	c.writeMu.Lock()
	_ = c.ws.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(websocket.CloseNormalClosure, ""), time.Now().Add(frameWriteTimeout))
	c.writeMu.Unlock()
	_ = c.ws.Close()
}
