package teamsinbound

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const (
	// postCloseReadDelay holds a closed WebSocket connection's final Read
	// return open long enough to catch a shutdown that returns before reader
	// cleanup finishes.
	postCloseReadDelay = 50 * time.Millisecond
)

func TestSocketDeliveryIsReadyOnceOneGeoIsConnected(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.geos = socketGeos
	r.ms.holdReady = true
	if code, _ := r.status(ReadyzPath); code != http.StatusServiceUnavailable {
		t.Fatalf("before any socket: readyz = %d, want 503", code)
	}
	if code, _ := r.status(HealthzPath); code != http.StatusOK {
		t.Fatalf("healthz = %d", code)
	}
	r.start()
	sockets := map[string]*fakeSocket{}
	for range socketGeos {
		fs := r.socket()
		sockets[fs.geo] = fs
	}
	if len(sockets) != len(socketGeos) {
		t.Fatalf("sockets opened for %d geos, want one in each of %v", len(sockets), socketGeos)
	}
	// Three sockets open and none ready: still unready.
	if code, body := r.status(ReadyzPath); code != http.StatusServiceUnavailable || !strings.Contains(body, "no socket to Microsoft is ready") {
		t.Fatalf("open and not ready: readyz = %d %q, want 503", code, body)
	}
	sockets["emea"].ready()
	r.eventually("readyz 200 with one geo ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	if r.metric(`socket_state{geo="emea"}`) != 1 || r.metric(`socket_state{geo="amer"}`) != 0 || r.metric(`socket_state{geo="apac"}`) != 0 {
		t.Fatal("the state gauge should be 1 for emea alone")
	}
	sockets["amer"].ready()
	sockets["apac"].ready()
	r.eventually("every geo ready", func() bool {
		return r.metric(`socket_state{geo="amer"}`) == 1 && r.metric(`socket_state{geo="apac"}`) == 1
	})
	for _, geo := range socketGeos {
		if got := r.metric(`socket_connects_total{geo="` + geo + `",outcome="ready"}`); got != 1 {
			t.Fatalf("%s: connects ready = %v, want 1", geo, got)
		}
	}
	// One geo lost: the others keep the receiver ready.
	sockets["emea"].drop()
	r.eventually("emea's gauge at 0", func() bool { return r.metric(`socket_state{geo="emea"}`) == 0 })
	if code, _ := r.status(ReadyzPath); code != http.StatusOK {
		t.Fatalf("one geo lost: readyz = %d, want 200", code)
	}
	// Each geo asked the broker for its own ticket under the pod's token.
	geos := map[string]bool{}
	for i := 0; i < len(socketGeos); i++ {
		ask := r.br.ask(i)
		geos[ask.Geo] = true
		if ask.bearer != "projected-sa-token" || ask.Replaces != "" {
			t.Fatalf("ticket ask %+v: want the pod's token and no replaces", ask)
		}
	}
	if len(geos) != len(socketGeos) {
		t.Fatalf("tickets asked for %v, want one per geo", geos)
	}
}

func TestASocketThatDoesNotReportReadyInTimeIsClosedAndStartedAgain(t *testing.T) {
	r := newSocketRig(t)
	r.ms.holdNext = 1
	r.srv.socket.timing.readyWait = 500 * time.Millisecond
	r.start()
	first := r.socket()
	if code, _ := r.status(ReadyzPath); code != http.StatusServiceUnavailable {
		t.Fatalf("readyz = %d with no ready socket", code)
	}
	select {
	case <-first.gone:
	case <-time.After(testWait):
		t.Fatal("a socket that never reported ready was kept open")
	}
	second := r.socket()
	if got := r.metric(`socket_connects_total{geo="amer",outcome="no_ready"}`); got != 1 {
		t.Fatalf("connects no_ready = %v, want 1", got)
	}
	if !strings.Contains(r.logs.String(), "did not report ready in time") {
		t.Fatal("the log does not say the socket never reported ready")
	}
	r.eventually("ready on the next socket", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	if first.bearer == second.bearer {
		t.Fatal("the second socket was opened on the first socket's ticket")
	}
	if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{time.Second}) {
		t.Fatalf("waits = %v, want the schedule's first, 1s", p)
	}
	if r.metric(`socket_closes_total{code="none",geo="amer"}`) != 0 {
		t.Fatal("a socket this receiver gave up on is not an unexplained close")
	}
}

func TestASocketThatEndsRightAfterItReportsReadyStillCountsAsReady(t *testing.T) {
	r := newSocketRig(t)
	const flaps = 20
	var opened atomic.Int32
	r.ms.session = func(fs *fakeSocket) {
		if _, ok := fs.take(); !ok {
			return
		}
		if opened.Add(1) > flaps {
			fs.send(map[string]any{})
			fs.ready()
			return
		}
		// The handshake's answer and SocketReady in one frame, then gone.
		fs.send(map[string]any{}, map[string]any{"type": 1, "target": "SocketReady", "arguments": []any{fs.id}})
		fs.drop()
	}
	r.start()
	r.eventually("every socket counted as ready", func() bool {
		return r.metric(`socket_connects_total{geo="amer",outcome="ready"}`) == flaps+1
	})
	if got := r.metric(`socket_connects_total{geo="amer",outcome="no_ready"}`); got != 0 {
		t.Fatalf("connects no_ready = %v; a socket that reported ready is not one that did not", got)
	}
	if r.metric(`socket_reconnects_total{geo="amer"}`) != flaps || r.metric(`socket_closes_total{code="none",geo="amer"}`) != flaps {
		t.Fatalf("want %d reconnects and %d closes", flaps, flaps)
	}
}

func TestAnActivityOverTheSocketIsQueuedAndAnswered(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	payload := activityJSON(nil)
	fs.activity("inv-1", envelopeFor(payload, nil))
	got := fs.completion(t)
	if got.InvocationID != "inv-1" || got.Result.Status != http.StatusOK || got.Result.Body != nil || got.Error != "" {
		t.Fatalf("reply = %+v, want status 200 and no body on inv-1", got)
	}
	if !got.names(testEnvelopeID) {
		t.Fatalf("reply = %+v, want protocolVersion 1 and the envelope's envelopeId", got.Result)
	}
	if r.br.eventCount() != 1 || r.br.event(0) != payload {
		t.Fatalf("the broker got %d events; the payload must arrive unchanged", r.br.eventCount())
	}
	if r.br.eventBearer != "Bearer projected-sa-token" {
		t.Fatalf("intake bearer = %q", r.br.eventBearer)
	}
	// A payload carried as a string, and an envelope that names the
	// protocol version and a key this receiver does not know.
	asText, _ := json.Marshal(payload)
	fs.activity("inv-2", envelopeFor(payload, map[string]any{"payload": json.RawMessage(asText), "protocolVersion": 1, "somethingNew": true}))
	if got := fs.completion(t); got.InvocationID != "inv-2" || got.Result.Status != http.StatusOK {
		t.Fatalf("string payload: reply = %+v", got)
	}
	if r.br.eventCount() != 2 || r.br.event(1) != payload {
		t.Fatal("a payload carried as a string must reach the broker as the activity itself")
	}
	if got := r.metric(`requests_total{outcome="accepted"}`); got != 2 {
		t.Fatalf("requests accepted = %v, want 2", got)
	}
}

func TestAMessageActionsClickOverTheSocketIsAnsweredWithTheSameDialog(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	click := activityJSON(map[string]any{"type": "invoke", "name": "composeExtension/fetchTask", "text": nil})
	fs.activity("inv-click", envelopeFor(click, nil))
	got := fs.completion(t)
	if got.Result.Status != http.StatusOK || !jsonEqual(got.Result.Body, fetchTaskBody) {
		t.Fatalf("reply = %d %s, want 200 with the HTTPS path's dialog", got.Result.Status, got.Result.Body)
	}
	// The dialog is a JSON object in the frame, not a string holding one,
	// and the frame names the version and the click's envelope.
	if len(got.Result.Body) == 0 || got.Result.Body[0] != '{' || !got.names(testEnvelopeID) {
		t.Fatalf("reply = %s %+v, want the body as an object, protocolVersion 1 and the envelope's envelopeId", got.Result.Body, got.Result)
	}
	if r.br.eventCount() != 1 {
		t.Fatal("the click was not handed to the install")
	}
	// A click the install did not take gets no dialog.
	r.br.eventStatus.Store(http.StatusServiceUnavailable)
	fs.activity("inv-full", envelopeFor(click, nil))
	if got := fs.completion(t); got.Result.Status != http.StatusServiceUnavailable || got.Result.Body != nil {
		t.Fatalf("queue full: reply = %+v, want 503 and no body", got)
	}
}

func TestASocketActivityThatFailsACheckIsRefusedBeforeTheBroker(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	good := activityJSON(nil)
	otherTenant := activityJSON(map[string]any{"channelData": map[string]any{"tenant": map[string]any{"id": "11111111-2222-4333-8444-555555555555"}}, "conversation": map[string]any{"id": "x"}})
	big := `{"text":"` + strings.Repeat("x", maxBodyBytes) + `"}`
	for i, tc := range []struct {
		name     string
		envelope any
		reason   string
	}{
		{"oversize", envelopeFor(big, nil), "oversize"},
		{"payload not JSON", envelopeFor(`"not json"`, nil), "body"},
		{"payload an array", envelopeFor(`[]`, nil), "body"},
		{"payload null", envelopeFor(`null`, nil), "body"},
		{"no payload", envelopeFor(good, map[string]any{"payload": nil}), "body"},
		{"envelope not an object", "an envelope", "body"},
		{"headers not an object", envelopeFor(good, map[string]any{"headers": "x"}), "body"},
		{"botKey not a string", envelopeFor(good, map[string]any{"botKey": 7}), "body"},
		{"another bot", envelopeFor(good, map[string]any{"botKey": "00000000-0000-0000-0000-000000000000"}), "bot_key"},
		{"no botKey", envelopeFor(good, map[string]any{"botKey": nil}), "bot_key"},
		{"another channel", envelopeFor(activityJSON(map[string]any{"channelId": "webchat"}), nil), "channel"},
		{"another tenant", envelopeFor(otherTenant, nil), "tenant"},
		{"no tenant", envelopeFor(activityJSON(map[string]any{"channelData": nil, "conversation": map[string]any{"id": "x"}}), nil), "tenant"},
		{"another protocol version", envelopeFor(good, map[string]any{"protocolVersion": 2}), "protocol_version"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := r.metric(`refusals_total{reason="` + tc.reason + `"}`)
			fs.activity("inv-"+tc.name, tc.envelope)
			got := fs.completion(t)
			if got.InvocationID != "inv-"+tc.name || got.Result.Status != http.StatusForbidden || got.Result.Body != nil {
				t.Fatalf("reply = %+v, want status 403 and no body", got)
			}
			// A refusal's frame names its envelope too, where there was
			// one to read.
			if _, isEnvelope := tc.envelope.(map[string]any); isEnvelope != got.names(testEnvelopeID) {
				t.Fatalf("reply = %+v: envelopeId named = %v, want %v", got.Result, got.names(testEnvelopeID), isEnvelope)
			}
			if r.br.eventCount() != 0 {
				t.Fatal("the broker was reached")
			}
			if after := r.metric(`refusals_total{reason="` + tc.reason + `"}`); after != before+1 {
				t.Fatalf("refusals %s: %v -> %v, want one more", tc.reason, before, after)
			}
			if got := r.metric(`requests_total{outcome="refused"}`); got != float64(i+1) {
				t.Fatalf("requests refused = %v, want %d", got, i+1)
			}
		})
	}
	// The order is the HTTPS path's: a payload that is both oversize and
	// for another bot is refused for its size; one that is not JSON and for
	// another bot, for its body.
	before := r.metric(`refusals_total{reason="bot_key"}`)
	fs.activity("inv-order-1", envelopeFor(big, map[string]any{"botKey": "other"}))
	fs.completion(t)
	fs.activity("inv-order-2", envelopeFor(`[]`, map[string]any{"botKey": "other"}))
	fs.completion(t)
	// And the bot key before the channel and the tenant.
	fs.activity("inv-order-3", envelopeFor(otherTenant, map[string]any{"botKey": "other"}))
	fs.completion(t)
	if after := r.metric(`refusals_total{reason="bot_key"}`); after != before+1 {
		t.Fatalf("bot_key refusals %v -> %v, want exactly one more", before, after)
	}
	// The refusals are logged as the HTTPS path logs them, and the socket
	// still serves.
	if !strings.Contains(r.logs.String(), `"reason":"bot_key"`) {
		t.Fatal("a refusal was not logged")
	}
	fs.activity("inv-good", envelopeFor(good, nil))
	if got := fs.completion(t); got.Result.Status != http.StatusOK {
		t.Fatalf("after the refusals: reply = %+v", got)
	}
}

func TestTheReplyFrameIsTheShapeMicrosoftDocuments(t *testing.T) {
	for _, tc := range []struct {
		name       string
		envelopeID string
		status     int
		body       string
		want       string
	}{
		{"an acknowledgment", "pod-1:abc", http.StatusOK, "", `{"protocolVersion":1,"envelopeId":"pod-1:abc","status":200}`},
		{"an invoke's body is embedded as JSON", "pod-1:abc", http.StatusOK, `{"task":{"type":"continue"}}`, `{"protocolVersion":1,"envelopeId":"pod-1:abc","status":200,"body":{"task":{"type":"continue"}}}`},
		{"a failure", "pod-1:abc", http.StatusBadGateway, "", `{"protocolVersion":1,"envelopeId":"pod-1:abc","status":502}`},
		{"an envelope with no id", "", http.StatusForbidden, "", `{"protocolVersion":1,"status":403}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := replyFrame(tc.envelopeID, tc.status, tc.body); !jsonEqual(got, tc.want) {
				t.Fatalf("replyFrame = %s, want %s", got, tc.want)
			}
		})
	}
	// The envelopeId comes back whatever else the envelope holds, and only
	// when it is a string.
	payload := json.RawMessage(activityJSON(nil))
	for _, tc := range []struct {
		name string
		env  map[string]any
		want string
	}{
		{"a served envelope", map[string]any{"envelopeId": "e-1", "botKey": testAppID, "payload": payload}, "e-1"},
		{"another protocol version", map[string]any{"envelopeId": "e-2", "protocolVersion": 2, "payload": payload}, "e-2"},
		{"no payload", map[string]any{"envelopeId": "e-3"}, "e-3"},
		{"headers not an object", map[string]any{"envelopeId": "e-4", "headers": 1, "payload": payload}, "e-4"},
		{"botKey not a string", map[string]any{"envelopeId": "e-5", "botKey": 7, "payload": payload}, "e-5"},
		{"an id that is not a string", map[string]any{"envelopeId": 7, "botKey": testAppID, "payload": payload}, ""},
		{"no id", map[string]any{"botKey": testAppID, "payload": payload}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env, _ := decodeEnvelope([]json.RawMessage{mustJSON(tc.env)})
			if env.id != tc.want {
				t.Fatalf("envelope id = %q, want %q", env.id, tc.want)
			}
		})
	}
}

func TestTheBrokersAnswerMapsToTheReplyFrame(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	env := envelopeFor(activityJSON(nil), nil)
	r.br.eventStatus.Store(http.StatusServiceUnavailable)
	fs.activity("inv-full", env)
	if got := fs.completion(t); got.Result.Status != http.StatusServiceUnavailable {
		t.Fatalf("queue full: reply = %+v, want 503", got)
	}
	r.br.eventStatus.Store(http.StatusInternalServerError)
	fs.activity("inv-500", env)
	if got := fs.completion(t); got.Result.Status != http.StatusBadGateway {
		t.Fatalf("broker 500: reply = %+v, want 502", got)
	}
	// The broker restarts: the open socket keeps working and the activity
	// gets a 502 reply frame.
	r.br.srv.Close()
	fs.activity("inv-down", env)
	if got := fs.completion(t); got.Result.Status != http.StatusBadGateway {
		t.Fatalf("broker down: reply = %+v, want 502", got)
	}
	if fs.closed() {
		t.Fatal("the socket closed when the broker went away")
	}
	if r.metric(`requests_total{outcome="queue_full"}`) != 1 || r.metric(`requests_total{outcome="relay_failed"}`) != 2 {
		t.Fatal("the outcomes should count one queue_full and two relay_failed")
	}
}

func TestCallsOnOneSocketAreServedConcurrently(t *testing.T) {
	r := newSocketRig(t)
	gate := make(chan struct{})
	r.br.hold = func(n int) <-chan struct{} {
		if n == 1 {
			return gate
		}
		return nil
	}
	r.start()
	fs := r.socket()
	env := envelopeFor(activityJSON(nil), nil)
	fs.activity("inv-slow", env)
	r.eventually("the first call reaching the broker", func() bool { return r.br.eventCount() == 1 })
	fs.activity("inv-fast", env)
	// The second is answered while the first is still held.
	if got := fs.completion(t); got.InvocationID != "inv-fast" || got.Result.Status != http.StatusOK {
		t.Fatalf("reply = %+v, want inv-fast answered first", got)
	}
	close(gate)
	if got := fs.completion(t); got.InvocationID != "inv-slow" || got.Result.Status != http.StatusOK {
		t.Fatalf("reply = %+v, want inv-slow answered once released", got)
	}
}

func TestASocketIsReplacedBeforeItsTicketExpiresWithCallsInFlight(t *testing.T) {
	r := newSocketRig(t)
	// The first ticket lasts 1.3 s and sockets are replaced 1 s before
	// expiry: the replacement is due 300 ms after the first is ready.
	r.srv.socket.timing.replaceBefore = time.Second
	r.srv.socket.timing.retireLinger = 100 * time.Millisecond
	r.br.expiresIn = func(n int) float64 {
		if n == 1 {
			return 1.3
		}
		return 600
	}
	gate := make(chan struct{})
	r.br.hold = func(n int) <-chan struct{} {
		if n == 1 {
			return gate
		}
		return nil
	}
	r.start()
	old := r.socket()
	env := envelopeFor(activityJSON(nil), nil)
	old.activity("inv-in-flight", env)
	r.eventually("the call reaching the broker", func() bool { return r.br.eventCount() == 1 })

	fresh := r.socket()
	if ask := r.br.ask(1); ask.Geo != "amer" || ask.Replaces != old.id {
		t.Fatalf("the replacement's ticket ask = %+v, want replaces %q, the old socket's SocketReady id", ask, old.id)
	}
	if old.bearer == fresh.bearer {
		t.Fatal("the replacement was opened on the old socket's ticket")
	}
	r.eventually("the replacement counted", func() bool { return r.metric(`socket_replacements_total{geo="amer"}`) == 1 })
	// The new socket serves at once.
	fresh.activity("inv-new", env)
	if got := fresh.completion(t); got.Result.Status != http.StatusOK {
		t.Fatalf("on the new socket: reply = %+v", got)
	}
	// Past the linger the old socket is still open: its call is in flight.
	time.Sleep(testQuiet)
	if old.closed() {
		t.Fatal("the old socket was closed with a call in flight")
	}
	close(gate)
	if got := old.completion(t); got.InvocationID != "inv-in-flight" || got.Result.Status != http.StatusOK {
		t.Fatalf("the call in flight: reply = %+v, want 200 on the old socket", got)
	}
	select {
	case <-old.gone:
	case <-time.After(testWait):
		t.Fatal("the old socket was never closed")
	}
	if !old.saidGoodbye.Load() {
		t.Fatal("the old socket was dropped without the hub's close message")
	}
	if code, _ := r.status(ReadyzPath); code != http.StatusOK || r.metric(`socket_state{geo="amer"}`) != 1 {
		t.Fatal("the geo should have stayed ready across the replacement")
	}
	if r.metric(`socket_closes_total{code="none",geo="amer"}`) != 0 || r.metric(`socket_reconnects_total{geo="amer"}`) != 0 {
		t.Fatal("a replacement is neither an unexplained close nor a reconnect")
	}
	if len(r.pausesSoFar()) != 0 {
		t.Fatalf("a replacement waits for nothing: waits = %v", r.pausesSoFar())
	}
}

func TestRunSocketsWaitsForAReplacedSocketStillRetiring(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.timing.replaceBefore = time.Second
	r.srv.socket.timing.retireLinger = 10 * time.Millisecond
	r.br.expiresIn = func(n int) float64 {
		if n == 1 {
			return 1.3
		}
		return 600
	}
	gate := make(chan struct{})
	r.br.hold = func(n int) <-chan struct{} {
		if n == 1 {
			return gate
		}
		return nil
	}
	r.start()
	old := r.socket()
	old.activity("inv-in-flight", envelopeFor(activityJSON(nil), nil))
	r.eventually("the call reaching the broker", func() bool { return r.br.eventCount() == 1 })
	r.socket()
	r.eventually("the replacement counted", func() bool { return r.metric(`socket_replacements_total{geo="amer"}`) == 1 })

	// The old socket's call is still in flight when socket mode is told to
	// end: RunSockets may not return before that socket is closed.
	r.cancel()
	select {
	case <-r.done:
		t.Fatalf("RunSockets returned with the replaced socket still open (closed = %v)", old.closed())
	case <-time.After(testQuiet):
	}
	close(gate)
	select {
	case <-r.done:
	case <-time.After(testWait):
		t.Fatal("RunSockets never returned once the call in flight was answered")
	}
	select {
	case <-old.gone:
	case <-time.After(testWait):
		t.Fatal("RunSockets returned and the replaced socket was never closed")
	}
}

func TestAnEmptyRedirectURLInANegotiateAnswerIsRefused(t *testing.T) {
	for _, body := range []string{
		`{"url":""}`,
		`{"url":"","accessToken":"token"}`,
		`{"url":"","connectionId":"c","connectionToken":"t","availableTransports":[{"transport":"WebSockets","transferFormats":["Text"]}]}`,
	} {
		if n, err := parseNegotiate([]byte(body)); !errors.Is(err, errMissingField) {
			t.Errorf("parseNegotiate(%s) = %+v, %v, want errMissingField", body, n, err)
		}
	}

	// Through the client the failure is a negotiate failure: no socket is
	// dialed on an answer with no connection in it.
	r := newSocketRig(t)
	r.ms.negotiate = func(*http.Request, int) (int, string) { return http.StatusOK, `{"url":""}` }
	r.start()
	r.eventually("the answer refused", func() bool {
		return strings.Contains(r.logs.String(), stageNegotiate+": ")
	})
	if strings.Contains(r.logs.String(), stageDial+": ") {
		t.Fatal("a socket was dialed on an empty redirect")
	}
}

func TestAFailedReplacementIsTriedAgainWhileTheOldSocketServes(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.timing.replaceBefore = time.Second
	r.br.expiresIn = func(n int) float64 {
		if n == 1 {
			return 1.2
		}
		return 600
	}
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n == 2 || n == 3 {
			return http.StatusServiceUnavailable, nil, `{"error":"Teams socket connect unavailable"}`
		}
		return 0, nil, ""
	}
	r.start()
	old := r.socket()
	fresh := r.socket()
	for i := 1; i <= 3; i++ {
		if ask := r.br.ask(i); ask.Replaces != old.id {
			t.Fatalf("ask %d = %+v, want every replacement attempt to name the old socket", i, ask)
		}
	}
	if fresh.bearer == old.bearer {
		t.Fatal("ticket reused")
	}
	if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{time.Second, 2 * time.Second}) {
		t.Fatalf("waits = %v, want 1s then 2s", p)
	}
	r.eventually("the replacement counted", func() bool { return r.metric(`socket_replacements_total{geo="amer"}`) == 1 })
	if r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`) != 2 {
		t.Fatal("the two failed attempts should count under ticket_failed")
	}
}

func TestEachClosingCode(t *testing.T) {
	env := envelopeFor(activityJSON(nil), nil)

	t.Run("Replaced needs nothing", func(t *testing.T) {
		r := newSocketRig(t)
		r.start()
		fs := r.socket()
		fs.closing("Replaced")
		fs.activity("inv-after", env)
		if got := fs.completion(t); got.Result.Status != http.StatusOK {
			t.Fatalf("after Replaced: reply = %+v", got)
		}
		time.Sleep(testQuiet)
		if fs.closed() || r.br.askCount() != 1 {
			t.Fatalf("Replaced must not close the socket or ask for a ticket: closed=%v asks=%d", fs.closed(), r.br.askCount())
		}
		// When Microsoft then closes it, the close carries the code.
		fs.drop()
		r.eventually("the close counted under Replaced", func() bool { return r.metric(`socket_closes_total{code="Replaced",geo="amer"}`) == 1 })
	})

	for _, code := range []string{"TokenReused", "NoIdentity"} {
		t.Run(code+" means a new ticket", func(t *testing.T) {
			r := newSocketRig(t)
			r.start()
			fs := r.socket()
			fs.closing(code)
			select {
			case <-fs.gone:
			case <-time.After(testWait):
				t.Fatalf("the socket was kept after %s", code)
			}
			next := r.socket()
			if ask := r.br.ask(1); ask.Replaces != "" || next.bearer == fs.bearer {
				t.Fatalf("after %s: ask = %+v; want a new ticket that replaces nothing", code, ask)
			}
			if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{time.Second}) {
				t.Fatalf("waits = %v, want 1s", p)
			}
			r.eventually("counters", func() bool {
				return r.metric(`socket_closes_total{code="`+code+`",geo="amer"}`) == 1 && r.metric(`socket_reconnects_total{geo="amer"}`) == 1
			})
		})
	}

	t.Run("SocketModeDisabled is retried once a minute", func(t *testing.T) {
		r := newSocketRig(t)
		r.start()
		fs := r.socket()
		fs.closing("SocketModeDisabled")
		select {
		case <-fs.gone:
		case <-time.After(testWait):
			t.Fatal("the socket was kept after SocketModeDisabled")
		}
		r.socket()
		if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{refusedRetry}) {
			t.Fatalf("waits = %v, want one minute", p)
		}
		if !strings.Contains(r.logs.String(), "no longer in socket mode") {
			t.Fatal("the log does not say the bot left socket mode")
		}
		if r.metric(`socket_closes_total{code="SocketModeDisabled",geo="amer"}`) != 1 {
			t.Fatal("the close was not counted under its code")
		}
	})

	t.Run("a call in flight is answered before the socket goes", func(t *testing.T) {
		r := newSocketRig(t)
		gate := make(chan struct{})
		r.br.hold = func(n int) <-chan struct{} {
			if n == 1 {
				return gate
			}
			return nil
		}
		r.start()
		fs := r.socket()
		fs.activity("inv-held", env)
		r.eventually("the call reaching the broker", func() bool { return r.br.eventCount() == 1 })
		fs.closing("TokenReused")
		time.Sleep(testQuiet)
		if fs.closed() {
			t.Fatal("the socket was closed with a call in flight")
		}
		close(gate)
		if got := fs.completion(t); got.InvocationID != "inv-held" || got.Result.Status != http.StatusOK {
			t.Fatalf("reply = %+v", got)
		}
	})

	t.Run("a code this receiver does not know, and no code", func(t *testing.T) {
		r := newSocketRig(t)
		r.start()
		fs := r.socket()
		fs.closing("SomethingMicrosoftAddedLater")
		time.Sleep(testQuiet)
		if fs.closed() {
			t.Fatal("an unknown code closed the socket")
		}
		fs.drop()
		r.eventually("the close counted under other", func() bool { return r.metric(`socket_closes_total{code="other",geo="amer"}`) == 1 })
		next := r.socket()
		next.drop()
		r.eventually("the close counted under none", func() bool { return r.metric(`socket_closes_total{code="none",geo="amer"}`) == 1 })
		// The hub's own close message ends a socket too.
		last := r.socket()
		last.send(map[string]any{"type": 7, "error": "the service is restarting", "allowReconnect": true})
		r.eventually("the hub's close counted under none", func() bool { return r.metric(`socket_closes_total{code="none",geo="amer"}`) == 2 })
		r.socket()
		r.eventually("three reconnects", func() bool { return r.metric(`socket_reconnects_total{geo="amer"}`) == 3 })
	})
}

func TestTheRetryScheduleIsOneTwoFourEightThenFifteenSeconds(t *testing.T) {
	want := []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second, 15 * time.Second, 15 * time.Second, 15 * time.Second}
	for attempt, d := range want {
		if got := retryDelay(attempt); got != d {
			t.Fatalf("retryDelay(%d) = %v, want %v", attempt, got, d)
		}
	}
	for i := 0; i < 200; i++ {
		for _, d := range want {
			if got := withJitter(d); got < d || got > d+d/5 {
				t.Fatalf("withJitter(%v) = %v, want within a fifth above", d, got)
			}
		}
	}
	// Microsoft's recommended settings.
	if readyWait != 30*time.Second || replaceBefore != 60*time.Second || retireLinger != 5*time.Second || refusedRetry != time.Minute {
		t.Fatal("the socket timings moved off Microsoft's recommended settings")
	}
	if got := replaceDelay(600*time.Second, replaceBefore, minReplaceInterval); got != 540*time.Second {
		t.Fatalf("a 600 s ticket is replaced after %v, want 540s", got)
	}
	if got := replaceDelay(40*time.Second, replaceBefore, minReplaceInterval); got != 20*time.Second {
		t.Fatalf("a 40 s ticket is replaced after %v, want half its lifetime", got)
	}

	// The supervisor follows it: seven failures, then a socket, then the
	// schedule starts over after the next close.
	r := newSocketRig(t)
	r.srv.socket.timing.stableUptime = testStableUptime
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n <= len(want) {
			return http.StatusBadGateway, nil, `{"error":"Teams socket connect failed"}`
		}
		return 0, nil, ""
	}
	r.start()
	fs := r.socket()
	if p := r.pausesSoFar(); !slices.Equal(p, want) {
		t.Fatalf("waits = %v, want %v", p, want)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`); got != float64(len(want)) {
		t.Fatalf("connects ticket_failed = %v", got)
	}
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	time.Sleep(2 * testStableUptime)
	fs.drop()
	r.socket()
	if p := r.pausesSoFar(); p[len(p)-1] != time.Second {
		t.Fatalf("after a socket stayed up the schedule starts over: last wait %v, want 1s", p[len(p)-1])
	}
}

func TestASocketThatReportsReadyAndIsClosedAgainBacksOffOnTheSchedule(t *testing.T) {
	if stableUptime <= retryCeiling {
		t.Fatalf("stableUptime = %v, want longer than the retry ceiling %v", stableUptime, retryCeiling)
	}
	want := []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second, 15 * time.Second, 15 * time.Second}
	r := newSocketRig(t)
	r.start()
	// Each socket reports ready and is closed at once: none stays up for
	// stableUptime, so the failure count is never started again.
	for range want {
		fs := r.socket()
		r.eventually("ready", func() bool { return r.metric(`socket_state{geo="amer"}`) == 1 })
		fs.drop()
	}
	r.socket()
	if p := r.pausesSoFar(); !slices.Equal(p, want) {
		t.Fatalf("waits = %v, want %v: a socket that is ready and then closed is not retried every second", p, want)
	}
	r.eventually("every socket counted as ready", func() bool {
		return r.metric(`socket_connects_total{geo="amer",outcome="ready"}`) == float64(len(want)+1)
	})
}

func TestAVeryShortTicketLifetimeDoesNotReplaceTheSocketInALoop(t *testing.T) {
	if got := replaceDelay(time.Millisecond, replaceBefore, minReplaceInterval); got != minReplaceInterval {
		t.Fatalf("a 1 ms ticket is replaced after %v, want the floor %v", got, minReplaceInterval)
	}
	if got := replaceDelay(replaceBefore+time.Second, replaceBefore, minReplaceInterval); got != minReplaceInterval {
		t.Fatalf("a ticket 1 s longer than replaceBefore is replaced after %v, want the floor %v", got, minReplaceInterval)
	}
	if got := replaceDelay(time.Millisecond, replaceBefore, 0); got != time.Millisecond/2 {
		t.Fatalf("with no floor a 1 ms ticket is replaced after %v, want half its lifetime", got)
	}
	// A ticket Microsoft's answer gives a millisecond: the receiver asks for
	// no replacement inside the floor.
	r := newSocketRig(t)
	r.srv.socket.timing.minReplace = minReplaceInterval
	r.br.expiresIn = func(int) float64 { return 0.001 }
	r.start()
	r.socket()
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	time.Sleep(testQuiet)
	if asks := r.br.askCount(); asks != 1 {
		t.Fatalf("%d ticket requests, want 1: a short lifetime must not replace the socket again and again", asks)
	}
	if got := r.metric(`socket_replacements_total{geo="amer"}`); got != 0 {
		t.Fatalf("replacements = %v, want 0 inside the floor", got)
	}
}

func TestAFailedBotSignInAtTheBrokerIsRetriedOnTheScheduleThenOnceAMinute(t *testing.T) {
	for _, tc := range []struct {
		body string
		want bool
	}{
		{`{"error":"Teams bot token request failed","teams":{"status":401}}`, true},
		{`{"error":"Teams bot token request failed"}`, true},
		{`{"error":"Teams socket connect failed","teams":{"status":500}}`, false},
		{`{"error":"Teams socket connect answer is malformed"}`, false},
		{`{"error":{"message":"Teams bot token request failed"}}`, false},
		{`Teams bot token request failed`, false},
		{``, false},
	} {
		if got := tokenRequestFailed([]byte(tc.body)); got != tc.want {
			t.Fatalf("tokenRequestFailed(%q) = %v, want %v", tc.body, got, tc.want)
		}
	}
	r := newSocketRig(t)
	now := time.Date(2026, 12, 7, 12, 0, 0, 0, time.UTC)
	r.srv.now = func() time.Time { return now }
	failUntil := len(quickThenSlow)
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n <= failUntil {
			// The broker's answer when the identity provider refuses the
			// bot's sign-in.
			return http.StatusBadGateway, nil, `{"error":"Teams bot token request failed","teams":{"status":401}}`
		}
		return 0, nil, ""
	}
	r.start()
	r.socket()
	if p := r.pausesSoFar(); !slices.Equal(p, quickThenSlow) {
		t.Fatalf("waits = %v, want %v", p, quickThenSlow)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`); got != float64(failUntil) {
		t.Fatalf("connects ticket_failed = %v, want %d", got, failUntil)
	}
	if got := strings.Count(r.logs.String(), "the broker could not sign the bot in at Microsoft"); got != 1 {
		t.Fatalf("the failed sign-in was logged %d times inside one interval, want 1\n%s", got, r.logs.String())
	}
	if r.dials.Load() != dialsPerSocket {
		t.Fatalf("the SignalR service was dialled %d times; a failed sign-in opens nothing", r.dials.Load())
	}
}

func TestAnActivityThatArrivesWhileItsSocketIsBeingClosedIsAnswered503(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	r.eventually("ready", func() bool { return r.metric(`socket_state{geo="amer"}`) == 1 })
	r.srv.socket.mu.Lock()
	sock := r.srv.socket.current["amer"]
	r.srv.socket.mu.Unlock()
	// One slot is held as a call in flight would hold it, so the close waits
	// with every other slot taken.
	sock.slots <- struct{}{}
	fs.closing("TokenReused")
	r.eventually("the close holding every free slot", func() bool { return len(sock.slots) == cap(sock.slots) })
	fs.activity("inv-late", envelopeFor(activityJSON(nil), nil))
	// The reader now waits for a slot behind the close. Once the held slot
	// is given up the close goes ahead and the call is turned away.
	time.Sleep(testQuiet)
	<-sock.slots
	got := fs.completion(t)
	if got.InvocationID != "inv-late" || got.Result.Status != http.StatusServiceUnavailable || !got.names(testEnvelopeID) {
		t.Fatalf("reply = %+v, want a 503 reply frame for inv-late that names the envelope", got)
	}
	if len(got.Result.Body) != 0 {
		t.Fatalf("reply body = %s, want none", got.Result.Body)
	}
	select {
	case <-fs.gone:
	case <-time.After(testWait):
		t.Fatal("the socket was never closed")
	}
	if !fs.saidGoodbye.Load() {
		t.Fatal("the socket was dropped without the hub's close message")
	}
	if r.br.eventCount() != 0 {
		t.Fatalf("%d activities reached the broker, want 0: the call was turned away", r.br.eventCount())
	}
}

func TestARefusedConnectCallIsRetriedOnceAMinuteAndPickedUpWithoutARestart(t *testing.T) {
	r := newSocketRig(t)
	now := time.Date(2026, 12, 4, 12, 0, 0, 0, time.UTC)
	r.srv.now = func() time.Time { return now }
	const refusals = 4
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n <= refusals {
			// From the first attempt after start on: Microsoft's 403 is
			// never retried on the quick schedule.
			return http.StatusForbidden, nil, `{"error":"Teams socket connect refused","teams":{"status":403,"message":"Socket mode is not enabled for this bot."}}`
		}
		return 0, nil, ""
	}
	r.start()
	// The admin switches the bot at Microsoft: the next attempt succeeds.
	r.socket()
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{time.Minute, time.Minute, time.Minute, time.Minute}) {
		t.Fatalf("waits = %v, want one minute after each refusal", p)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="refused"}`); got != refusals {
		t.Fatalf("connects refused = %v, want %d", got, refusals)
	}
	if r.dials.Load() != dialsPerSocket {
		t.Fatalf("the SignalR service was dialled %d times; a refused connect call opens nothing", r.dials.Load())
	}
	// Microsoft's own message, once per interval.
	if got := strings.Count(r.logs.String(), "Socket mode is not enabled for this bot."); got != 1 {
		t.Fatalf("Microsoft's message was logged %d times inside one interval, want 1\n%s", got, r.logs.String())
	}
}

// quickThenSlow is the waits after refusals that may pass by themselves: the
// schedule for refusedQuickTries tries, then once a minute.
var quickThenSlow = []time.Duration{time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second, 15 * time.Second, time.Minute, time.Minute}

func TestAMicrosoft401IsRetriedOnTheScheduleForABoundedNumberOfTriesThenOnceAMinute(t *testing.T) {
	if refusedQuickTries != 5 {
		t.Fatalf("refusedQuickTries = %d, want the schedule's 1, 2, 4, 8 and 15 seconds", refusedQuickTries)
	}
	r := newSocketRig(t)
	r.srv.socket.timing.stableUptime = testStableUptime
	refuseUntil := len(quickThenSlow)
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n <= refuseUntil || n == refuseUntil+2 {
			// Microsoft's 401, as the broker relays it: no message.
			return http.StatusUnauthorized, nil, `{"error":"Teams socket connect refused","teams":{"status":401}}`
		}
		return 0, nil, ""
	}
	r.start()
	fs := r.socket()
	if p := r.pausesSoFar(); !slices.Equal(p, quickThenSlow) {
		t.Fatalf("waits = %v, want %v", p, quickThenSlow)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="refused"}`); got != float64(refuseUntil) {
		t.Fatalf("connects refused = %v, want %d", got, refuseUntil)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`); got != 0 {
		t.Fatalf("connects ticket_failed = %v, want 0: Microsoft's refusal is not the broker's", got)
	}
	if logs := r.logs.String(); !strings.Contains(logs, "Microsoft refused a socket") || strings.Contains(logs, "the broker did not admit") {
		t.Fatalf("the log must name Microsoft's refusal and not the broker's\n%s", logs)
	}
	// A socket that came up gives the geo its quick tries back: after the
	// close's own 1 s, the next 401 waits 1 s again, not a minute.
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	time.Sleep(2 * testStableUptime)
	fs.drop()
	r.socket()
	want := append(append([]time.Duration(nil), quickThenSlow...), time.Second, time.Second)
	if p := r.pausesSoFar(); !slices.Equal(p, want) {
		t.Fatalf("waits = %v, want %v", p, want)
	}
}

func TestTheBrokersOwnRefusalIsToldApartFromMicrosoftsAndRetriedQuickly(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		body   string
		detail string
	}{
		{"the token was not authenticated", http.StatusUnauthorized, `{"error":"caller could not be authenticated"}`, "caller could not be authenticated"},
		{"the role is not admitted", http.StatusForbidden, `{"error":"this route is not available to this caller","code":"CALLER_ROLE_FORBIDDEN"}`, "this route is not available to this caller"},
		{"a body that is not JSON", http.StatusUnauthorized, `Unauthorized`, ""},
		{"an empty body", http.StatusUnauthorized, ``, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newSocketRig(t)
			refuseUntil := len(quickThenSlow)
			r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
				if n <= refuseUntil {
					return tc.status, nil, tc.body
				}
				return 0, nil, ""
			}
			r.start()
			r.socket()
			// The first attempt after start is refused and the receiver
			// is back within the schedule, not after a minute.
			if p := r.pausesSoFar(); !slices.Equal(p, quickThenSlow) {
				t.Fatalf("waits = %v, want %v", p, quickThenSlow)
			}
			if got := r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`); got != float64(refuseUntil) {
				t.Fatalf("connects ticket_failed = %v, want %d", got, refuseUntil)
			}
			if got := r.metric(`socket_connects_total{geo="amer",outcome="refused"}`); got != 0 {
				t.Fatalf("connects refused = %v, want 0: the broker's refusal is not Microsoft's", got)
			}
			logs := r.logs.String()
			if !strings.Contains(logs, "the broker did not admit this receiver's ticket request") || strings.Contains(logs, "Microsoft refused") {
				t.Fatalf("the log must name the broker's refusal and not Microsoft's\n%s", logs)
			}
			if !strings.Contains(logs, `"status":`+strconv.Itoa(tc.status)) || !strings.Contains(logs, `"detail":"`+tc.detail+`"`) {
				t.Fatalf("the log must carry the status and the broker's words %q\n%s", tc.detail, logs)
			}
			if r.dials.Load() != dialsPerSocket {
				t.Fatalf("the SignalR service was dialled %d times; a refused ticket request opens nothing", r.dials.Load())
			}
		})
	}
}

func TestARefusalIsReadAsMicrosoftsOnlyWhenTheBrokerRelaysItsStatus(t *testing.T) {
	long := strings.Repeat("x", refusalMessageMaxChars+10)
	for _, tc := range []struct {
		name          string
		body          string
		message       string
		fromMicrosoft bool
	}{
		{"Microsoft's 403 with its message", `{"error":"Teams socket connect refused","teams":{"status":403,"message":"Socket mode is not enabled for this bot."}}`, "Socket mode is not enabled for this bot.", true},
		{"Microsoft's 401 with no message", `{"error":"Teams socket connect refused","teams":{"status":401}}`, "", true},
		{"control characters are dropped", `{"teams":{"status":403,"message":"a\nb"}}`, "ab", true},
		{"a long message is cut", `{"teams":{"status":403,"message":"` + long + `"}}`, long[:refusalMessageMaxChars], true},
		{"the broker's own 401", `{"error":"caller could not be authenticated"}`, "caller could not be authenticated", false},
		{"teams with no status", `{"error":"x","teams":{}}`, "x", false},
		{"teams null", `{"error":"x","teams":null}`, "x", false},
		{"an error that is not a string", `{"error":{"code":1}}`, "", false},
		{"not JSON", `nope`, "", false},
		{"empty", ``, "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			message, fromMicrosoft := readRefusal([]byte(tc.body))
			if message != tc.message || fromMicrosoft != tc.fromMicrosoft {
				t.Fatalf("readRefusal = %q, %v; want %q, %v", message, fromMicrosoft, tc.message, tc.fromMicrosoft)
			}
		})
	}
}

func TestARateLimitedConnectCallWaitsWhatMicrosoftAsks(t *testing.T) {
	r := newSocketRig(t)
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		switch n {
		case 1:
			return http.StatusTooManyRequests, http.Header{"Retry-After": []string{"12"}}, `{"error":"Teams socket connect rate limited","teams":{"status":429}}`
		case 2:
			return http.StatusTooManyRequests, http.Header{"Retry-After": []string{"86400"}}, `{}`
		case 3:
			return http.StatusTooManyRequests, nil, `{}`
		}
		return 0, nil, ""
	}
	r.start()
	r.socket()
	// The header's seconds; a huge value capped; none, the schedule's wait
	// for a third failure.
	if p := r.pausesSoFar(); !slices.Equal(p, []time.Duration{12 * time.Second, rateLimitMaxWait, 4 * time.Second}) {
		t.Fatalf("waits = %v", p)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="rate_limited"}`); got != 3 {
		t.Fatalf("connects rate_limited = %v", got)
	}
}

func TestATicketIsNeverUsedTwice(t *testing.T) {
	tk := &ticket{url: "https://amer.service.signalr.net/client/?hub=teams", token: "one-socket-token", lifetime: time.Minute}
	if _, _, err := tk.take(); err != nil {
		t.Fatal(err)
	}
	if u, tok, err := tk.take(); !errors.Is(err, errTicketUsed) || u != "" || tok != "" {
		t.Fatalf("a second take = %q %q %v, want nothing and errTicketUsed", u, tok, err)
	}

	// Whatever stage an attempt fails at, the next attempt asks for a
	// ticket of its own.
	r := newSocketRig(t)
	r.ms.upgradeStatus, r.ms.upgradeFails = http.StatusForbidden, 2
	r.ms.negotiate = func(_ *http.Request, n int) (int, string) {
		if n == 1 {
			return http.StatusInternalServerError, "down"
		}
		return 0, ""
	}
	r.ms.dropNext = 1
	r.start()
	// Attempt 1 fails at negotiate, 2 and 3 at the WebSocket, 4 is closed
	// before it reports ready, 5 is ready and then dropped, 6 follows the
	// close.
	fifth := r.socket()
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	fifth.drop()
	r.socket()
	r.eventually("ready again", func() bool { return r.metric(`socket_connects_total{geo="amer",outcome="ready"}`) == 2 })

	r.br.mu.Lock()
	issued := slices.Clone(r.br.issued)
	r.br.mu.Unlock()
	r.ms.mu.Lock()
	negotiated, upgraded := slices.Clone(r.ms.negotiated), slices.Clone(r.ms.upgraded)
	r.ms.mu.Unlock()
	if len(issued) != 6 || !slices.Equal(negotiated, issued) {
		t.Fatalf("negotiate saw %v; want each of the six tickets %v once, in order", negotiated, issued)
	}
	seen := map[string]bool{}
	for _, tok := range issued {
		if seen[tok] {
			t.Fatalf("the broker issued %q twice: the fake is wrong", tok)
		}
		seen[tok] = true
	}
	// Each WebSocket was opened under the ticket its own negotiate used.
	if !slices.Equal(upgraded, issued[1:]) {
		t.Fatalf("WebSocket requests carried %v, want %v", upgraded, issued[1:])
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`); got != 3 {
		t.Fatalf("connects socket_failed = %v, want 3", got)
	}
}

func TestASocketURLOutsideTheAllowedHostsIsRefused(t *testing.T) {
	for raw, ok := range map[string]bool{
		"https://amer.service.signalr.net/client/?hub=teams":    true,
		"https://service.signalr.net/client/":                   true,
		"https://AMER.Service.SignalR.net:443/client/":          true,
		"http://amer.service.signalr.net/client/":               false,
		"wss://amer.service.signalr.net/client/":                false,
		"https://evil.example.com/client/?hub=teams":            false,
		"https://xservice.signalr.net/client/":                  false,
		"https://service.signalr.net.example.com/client/":       false,
		"https://user:pw@amer.service.signalr.net/client/":      false,
		"https://amer.service.signalr.net@evil.example.com/":    false,
		"https://evil.example.com/?x=.service.signalr.net":      false,
		"https://evil.example.com#.service.signalr.net":         false,
		"https://evil.example.com\\.service.signalr.net/":       false,
		"https://amer.service.signalr.net:port/client/":         false,
		"https://amer.service.signalr.net/client/ with a space": false,
		"https://amer.service.signalr.net/\x00":                 false,
		// A trailing dot names the root: not the suffix this receiver compares.
		"https://amer.service.signalr.net./client/": false,
		"https://service.signalr.net./client/":      false,
		// Hosts outside ASCII (IDN): a Cyrillic "е" in "net", an ideographic
		// full stop for a dot, and a name that only looks like the suffix.
		"https://amer.service.signalr.nеt/client/": false,
		"https://amer。service。signalr。net/client/": false,
		"https://amér.service.signalr.net/client/": false,
		// The ASCII (punycode) form of an IDN label elsewhere is another host.
		"https://xn--servce-signalr-9jb.net/client/": false,
		"//amer.service.signalr.net/client/":         false,
		// An IP literal is not a name under the suffix, whatever its zone or
		// its text ends with.
		"https://[v1.service.signalr.net]/client/":          false,
		"https://[::1%25.service.signalr.net]:8443/":        false,
		"https://[fe80::1%25x.service.signalr.net]/client/": false,
		"https://[::1]/client/":                             false,
		// No bracket: only the refused-characters half refuses it.
		"https://amer%25.service.signalr.net/": false,
		"":                                     false,
	} {
		if _, err := allowedSocketURL(raw); (err == nil) != ok {
			t.Errorf("allowedSocketURL(%q): err = %v, want allowed = %v", raw, err, ok)
		}
	}

	// A ticket whose URL is refused opens nothing: no connection is made.
	bad := []string{
		"https://evil.example.com/client/?hub=teams",
		"http://amer.service.signalr.net/client/?hub=teams",
		"https://user:pw@amer.service.signalr.net/client/?hub=teams",
		"https://xservice.signalr.net/client/?hub=teams",
		"https://service.signalr.net.example.com/client/?hub=teams",
	}
	r := newSocketRig(t)
	r.br.urlFor = func(geo string, n int) string {
		if n <= len(bad) {
			return bad[n-1]
		}
		return "https://" + geo + ".service.signalr.net/client/?hub=teams"
	}
	r.start()
	r.eventually("the bad URLs refused", func() bool {
		return r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`) == float64(len(bad))
	})
	r.socket()
	r.ms.mu.Lock()
	hosts := slices.Clone(r.ms.hosts)
	r.ms.mu.Unlock()
	if !slices.Equal(hosts, []string{"amer.service.signalr.net"}) {
		t.Fatalf("negotiate was sent to %v, want the one allowed host", hosts)
	}
	if got := r.dials.Load(); got != dialsPerSocket {
		t.Fatalf("%d connections were made, want the one good socket's %d: a refused URL is never dialled", got, dialsPerSocket)
	}
}

func TestANegotiateRedirectIsFollowedOnlyToAnAllowedHost(t *testing.T) {
	r := newSocketRig(t)
	r.ms.negotiate = func(req *http.Request, n int) (int, string) {
		switch {
		case n == 1:
			return http.StatusOK, `{"url":"https://` + foreignHost + `/client/?hub=teams","accessToken":"token-for-elsewhere"}`
		case strings.HasPrefix(req.Host, "amer."):
			return http.StatusOK, `{"url":"https://amer-2.service.signalr.net/client/?hub=teams","accessToken":"redirect-token"}`
		}
		return 0, ""
	}
	r.start()
	fs := r.socket()
	r.ms.mu.Lock()
	hosts, negotiated := slices.Clone(r.ms.hosts), slices.Clone(r.ms.negotiated)
	r.ms.mu.Unlock()
	if !slices.Equal(hosts, []string{"amer.service.signalr.net", "amer.service.signalr.net", "amer-2.service.signalr.net"}) {
		t.Fatalf("negotiate went to %v", hosts)
	}
	// The redirect's own token is presented where it points, and on the
	// socket.
	if negotiated[2] != "redirect-token" || fs.bearer != "redirect-token" || fs.geo != "amer-2" {
		t.Fatalf("after the redirect: negotiate bearer %q, socket bearer %q on %q", negotiated[2], fs.bearer, fs.geo)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`); got != 1 {
		t.Fatalf("the redirect elsewhere should count one socket_failed, got %v", got)
	}
	if strings.Contains(r.logs.String(), foreignHost) {
		t.Fatal("the refused redirect's URL was logged")
	}

	// A redirect that never ends is abandoned.
	loop := newSocketRig(t)
	loop.ms.negotiate = func(*http.Request, int) (int, string) {
		return http.StatusOK, `{"url":"https://amer.service.signalr.net/client/?hub=teams"}`
	}
	loop.start()
	loop.eventually("the loop abandoned", func() bool {
		return loop.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`) >= 1
	})
	loop.ms.mu.Lock()
	calls := len(loop.ms.negotiated)
	loop.ms.mu.Unlock()
	if calls < negotiateMaxRedirects+1 {
		t.Fatalf("negotiate was called %d times before giving up", calls)
	}
	if !strings.Contains(loop.logs.String(), "redirected too many times") {
		t.Fatal("the log does not name the redirect loop")
	}
}

func TestAProxyThatBlocksWebSocketIsCountedAndItsStatusLogged(t *testing.T) {
	r := newSocketRig(t)
	r.ms.upgradeStatus, r.ms.upgradeFails = http.StatusForbidden, 1
	r.start()
	r.socket()
	if got := r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`); got != 1 {
		t.Fatalf("connects socket_failed = %v, want 1", got)
	}
	if !strings.Contains(r.logs.String(), "websocket: the WebSocket request was not accepted (status 403)") {
		t.Fatalf("the log does not carry the proxy's status:\n%s", r.logs.String())
	}
}

func TestAHubThatRefusesTheHandshakeIsASocketFailure(t *testing.T) {
	r := newSocketRig(t)
	r.ms.handshakeError = true
	r.start()
	r.eventually("the failure counted", func() bool {
		return r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`) >= 1
	})
	if !strings.Contains(r.logs.String(), "handshake: the hub refused the handshake") {
		t.Fatalf("the log does not name the handshake:\n%s", r.logs.String())
	}
}

func TestAHubThatNeverAnswersTheHandshakeIsGivenUpOn(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.timing.handshake = 200 * time.Millisecond
	silent := make(chan *fakeSocket, 64)
	r.ms.session = func(fs *fakeSocket) {
		silent <- fs
		<-fs.gone
	}
	r.start()
	var fs *fakeSocket
	select {
	case fs = <-silent:
	case <-time.After(testWait):
		t.Fatal("the receiver opened no socket")
	}
	select {
	case <-fs.gone:
	case <-time.After(testWait):
		t.Fatal("a socket whose handshake was never answered was kept open")
	}
	r.eventually("the failure counted", func() bool {
		return r.metric(`socket_connects_total{geo="amer",outcome="socket_failed"}`) >= 1
	})
	if !strings.Contains(r.logs.String(), "handshake: timed out") {
		t.Fatalf("the log does not name the handshake's time limit:\n%s", r.logs.String())
	}
}

func TestATicketForAnotherProtocolVersionIsRefusedUnderItsOwnLabel(t *testing.T) {
	r := newSocketRig(t)
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		switch n {
		case 1:
			return http.StatusOK, nil, `{"url":"https://amer.service.signalr.net/client/?hub=teams","accessToken":"t","expiresIn":600,"protocolVersion":2}`
		case 2:
			return http.StatusOK, nil, `{"url":"https://amer.service.signalr.net/client/?hub=teams","accessToken":"t","expiresIn":600,"protocolVersion":"2"}`
		case 3:
			// A ticket that is not the four fields as they should be.
			return http.StatusOK, nil, `{"url":"https://amer.service.signalr.net/client/?hub=teams","accessToken":"t","expiresIn":0}`
		}
		return 0, nil, ""
	}
	r.start()
	r.socket()
	if got := r.metric(`socket_connects_total{geo="amer",outcome="protocol_version"}`); got != 2 {
		t.Fatalf("connects protocol_version = %v, want 2", got)
	}
	if got := r.metric(`socket_connects_total{geo="amer",outcome="ticket_failed"}`); got != 1 {
		t.Fatalf("connects ticket_failed = %v, want 1", got)
	}
	if r.dials.Load() != dialsPerSocket {
		t.Fatal("a refused ticket must open nothing")
	}
	if !strings.Contains(r.logs.String(), "protocol version this receiver does not speak") {
		t.Fatal("the log does not name the protocol version")
	}
	for raw, want := range map[string]bool{``: true, `null`: true, `1`: true, `"1"`: true, `2`: false, `"2"`: false, `1.0`: false, `true`: false, `[1]`: false, `0`: false} {
		if got := protocolVersionAccepted(json.RawMessage(raw)); got != want {
			t.Errorf("protocolVersionAccepted(%q) = %v", raw, got)
		}
	}
}

func TestAFrameOverTheLimitClosesTheSocketUnread(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	huge := `{"type":1,"target":"Activity","invocationId":"inv-huge","arguments":["` + strings.Repeat("x", maxFrameBytes) + `"]}` + "\x1e"
	fs.sendText(huge)
	select {
	case <-fs.gone:
	case <-time.After(testWait):
		t.Fatal("the socket stayed open after a frame over the limit")
	}
	next := r.socket()
	if r.br.eventCount() != 0 {
		t.Fatal("something from the oversize frame reached the broker")
	}
	// The peer sees the socket close before the server logs why (#9861): the
	// WebSocket library sends its close frame inside the read that fails,
	// and readSocket logs the cause after that read returns. socketEnded,
	// which runs after the log line, counts the close, so once the close is
	// counted the line is written.
	r.eventually("the socket's close counted", func() bool { return r.metric(`socket_closes_total{code="none",geo="amer"}`) == 1 })
	if !strings.Contains(r.logs.String(), "a frame is larger than this receiver accepts") {
		t.Fatalf("the log does not name the frame limit:\n%s", r.logs.String())
	}
	// A frame at the bound is read.
	pad := maxFrameBytes - len(`{"type":6,"pad":""}`) - 1
	next.sendText(`{"type":6,"pad":"` + strings.Repeat("x", pad) + `"}` + "\x1e")
	next.activity("inv-after", envelopeFor(activityJSON(nil), nil))
	if got := next.completion(t); got.Result.Status != http.StatusOK {
		t.Fatalf("after a frame at the bound: reply = %+v", got)
	}
}

func TestAFrameThatIsNotStrictJSONClosesTheSocketAndNothingInItIsServed(t *testing.T) {
	good := `{"type":1,"target":"Activity","invocationId":"inv-1","arguments":[` + string(mustJSON(envelopeFor(activityJSON(nil), nil))) + `]}`
	for name, frame := range map[string]string{
		"no record separator":       good,
		"a key twice":               `{"type":1,"type":1,"target":"Activity","arguments":[]}` + "\x1e",
		"data after the object":     `{"type":6} {"type":6}` + "\x1e",
		"type as a string":          `{"type":"1","target":"Activity","arguments":[]}` + "\x1e",
		"type as a fraction":        `{"type":1.5}` + "\x1e",
		"no type":                   `{"target":"Activity","arguments":[]}` + "\x1e",
		"type in another case":      `{"Type":1,"target":"Activity","arguments":[]}` + "\x1e",
		"target not a string":       `{"type":1,"target":7,"arguments":[]}` + "\x1e",
		"no target":                 `{"type":1,"arguments":[]}` + "\x1e",
		"arguments not an array":    `{"type":1,"target":"Activity","arguments":{}}` + "\x1e",
		"no arguments":              `{"type":1,"target":"Activity"}` + "\x1e",
		"invocation id a number":    `{"type":1,"target":"Activity","invocationId":7,"arguments":[]}` + "\x1e",
		"not an object":             `[]` + "\x1e",
		"an empty record":           `{"type":6}` + "\x1e\x1e",
		"not JSON":                  `{type:6}` + "\x1e",
		"not UTF-8":                 "{\"type\":6,\"x\":\"\xff\"}\x1e",
		"a good record then a bad":  good + "\x1e" + `{"type":1}` + "\x1e",
		"allowReconnect not a bool": `{"type":7,"allowReconnect":"yes"}` + "\x1e",
	} {
		t.Run(name, func(t *testing.T) {
			if msgs, err := parseFrame([]byte(frame)); err == nil {
				t.Fatalf("parseFrame accepted it: %+v", msgs)
			}
			r := newSocketRig(t)
			r.start()
			fs := r.socket()
			fs.sendText(frame)
			select {
			case <-fs.gone:
			case <-time.After(testWait):
				t.Fatal("the socket stayed open")
			}
			if r.br.eventCount() != 0 {
				t.Fatal("a record of a refused frame was served")
			}
		})
	}
	// What a strict frame may still hold: several records, a message type
	// this client does not act on, keys it does not know, and a binary
	// frame is refused.
	msgs, err := parseFrame([]byte(`{"type":6}` + "\x1e" + `{"type":2,"invocationId":"x","item":1}` + "\x1e" + good + "\x1e"))
	if err != nil || len(msgs) != 3 || msgs[2].Target != "Activity" || msgs[2].InvocationID != "inv-1" || len(msgs[2].Arguments) != 1 {
		t.Fatalf("parseFrame = %+v, %v", msgs, err)
	}
	// Keys are matched in their exact case: "BotKey" is not "botKey".
	fs := func() *fakeSocket { r := newSocketRig(t); r.start(); return r.socket() }()
	fs.activity("inv-case", map[string]any{"payload": json.RawMessage(activityJSON(nil)), "BotKey": testAppID})
	if got := fs.completion(t); got.Result.Status != http.StatusForbidden {
		t.Fatalf("an envelope with BotKey in another case: reply = %+v, want 403", got)
	}
	fs.activity("inv-dup", json.RawMessage(`{"payload":{},"botKey":"`+testAppID+`","botKey":"`+testAppID+`"}`))
	if got := fs.completion(t); got.Result.Status != http.StatusForbidden {
		t.Fatalf("an envelope naming botKey twice: reply = %+v, want 403", got)
	}
}

func mustJSON(v any) []byte {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return b
}

func TestACallThisClientDoesNotServeIsAnsweredWithAnError(t *testing.T) {
	r := newSocketRig(t)
	r.start()
	fs := r.socket()
	fs.send(map[string]any{"type": 1, "invocationId": "inv-x", "target": "SomethingElse", "arguments": []any{}})
	rec, _ := fs.take()
	var got reply
	if err := json.Unmarshal(rec, &got); err != nil || got.Type != hubCompletion || got.InvocationID != "inv-x" || got.Error == "" {
		t.Fatalf("reply = %s, want a completion with an error", rec)
	}
	// SocketReady under an invocation id is acknowledged, and an Activity
	// without one is served and not answered.
	fs.send(map[string]any{"type": 1, "invocationId": "inv-ready", "target": "SocketReady", "arguments": []any{fs.id}})
	if got := fs.completion(t); got.InvocationID != "inv-ready" || got.Error != "" {
		t.Fatalf("SocketReady's acknowledgement = %+v", got)
	}
	fs.send(map[string]any{"type": 1, "target": "Activity", "arguments": []any{envelopeFor(activityJSON(nil), nil)}})
	r.eventually("the activity queued", func() bool { return r.br.eventCount() == 1 })
	fs.activity("inv-next", envelopeFor(activityJSON(nil), nil))
	if got := fs.completion(t); got.InvocationID != "inv-next" {
		t.Fatalf("the next reply = %+v; the activity with no invocation id must get none", got)
	}
}

func TestTheClientPingsAndASilentSocketIsTakenForDead(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.timing.keepAlive = 20 * time.Millisecond
	r.start()
	fs := r.socket()
	r.eventually("pings", func() bool { return fs.pings.Load() >= 3 })
	if fs.closed() {
		t.Fatal("the socket closed while the service was within its timeout")
	}

	silent := newSocketRig(t)
	silent.srv.socket.timing.serverTimeout = 100 * time.Millisecond
	silent.start()
	dead := silent.socket()
	select {
	case <-dead.gone:
	case <-time.After(testWait):
		t.Fatal("a socket silent past the server timeout was kept")
	}
	silent.socket()
	silent.eventually("a reconnect", func() bool { return silent.metric(`socket_reconnects_total{geo="amer"}`) >= 1 })
}

func TestTheSocketURLAndTokensAreNeverLogged(t *testing.T) {
	r := newSocketRig(t)
	r.srv.socket.timing.readyWait = time.Second
	r.br.ticket = func(_ ticketAsk, n int) (int, http.Header, string) {
		if n == 1 {
			return http.StatusForbidden, nil, `{"error":"Teams socket connect refused","teams":{"status":403,"message":"Socket mode is not enabled for this bot."}}`
		}
		return 0, nil, ""
	}
	r.ms.negotiate = func(_ *http.Request, n int) (int, string) {
		switch n {
		case 1:
			return http.StatusInternalServerError, "negotiate is down"
		case 2:
			return http.StatusOK, `{"error":"no"}`
		}
		return 0, ""
	}
	r.ms.upgradeStatus, r.ms.upgradeFails = http.StatusBadGateway, 1
	// The first ticket is refused. The next ones cannot connect at all;
	// once they can, two fail at negotiate and one at the WebSocket.
	r.failDial.Store(true)
	r.start()
	r.eventually("the dial failure", func() bool { return strings.Contains(r.logs.String(), "the connection failed on dial") })
	r.failDial.Store(false)
	// Then a socket that serves and is dropped; one that never reports
	// ready; one Microsoft closes with a code; one that sends a bad frame.
	first := r.socket()
	first.activity("inv-1", envelopeFor(activityJSON(nil), nil))
	first.completion(t)
	first.activity("inv-2", envelopeFor(activityJSON(nil), map[string]any{"botKey": "someone-else"}))
	first.completion(t)
	r.ms.mu.Lock()
	r.ms.holdNext = 1
	r.ms.mu.Unlock()
	first.drop()
	late := r.socket()
	<-late.gone
	second := r.socket()
	second.closing("TokenReused")
	<-second.gone
	third := r.socket()
	third.sendText("not a frame")
	<-third.gone
	r.socket()
	r.eventually("ready at the end", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	r.stop()

	logged := r.logs.String()
	r.br.mu.Lock()
	secrets := slices.Clone(r.br.issued)
	r.br.mu.Unlock()
	r.ms.mu.Lock()
	for tok := range r.ms.connTokens {
		secrets = append(secrets, tok)
	}
	r.ms.mu.Unlock()
	if len(secrets) < 8 {
		t.Fatalf("the scenario issued only %d tokens", len(secrets))
	}
	secrets = append(secrets,
		"one-socket-token", "ctok-", "projected-sa-token",
		socketHostSuffix, "hub=teams", "/client/", "negotiateVersion", "wss://", "https://amer",
		r.ms.srv.Listener.Addr().String(),
	)
	for _, s := range secrets {
		if strings.Contains(logged, s) {
			t.Errorf("the log carries %q", s)
		}
	}
	// The scenario did log: each stage is named, and a connection id is.
	for _, want := range []string{
		"Microsoft refused a socket", "negotiate: the negotiate answer is an error (status 500)", "negotiate: the negotiate answer is an error (status 200)",
		"websocket: the WebSocket request was not accepted (status 502)", "the connection failed on dial", "a socket is ready", `"connection":"` + first.id + `"`,
		"did not report ready in time", "Microsoft is closing a socket", "request refused",
	} {
		if !strings.Contains(logged, want) {
			t.Errorf("the log lacks %q", want)
		}
	}
	if t.Failed() {
		t.Log(logged)
	}

	// A ticket handed to the logger by mistake prints as a fixed word.
	var buf strings.Builder
	slog.New(slog.NewJSONHandler(&buf, nil)).Info("x", "ticket", &ticket{url: "https://amer.service.signalr.net/?q=1", token: "tok"})
	if strings.Contains(buf.String(), "signalr") || strings.Contains(buf.String(), "tok\"") || !strings.Contains(buf.String(), "[ticket]") {
		t.Fatalf("a logged ticket prints as %s", buf.String())
	}
}

// delayedCloseReadConn delays the first Read return observed once delay is set,
// widening the window between closing the socket and readSocket running its
// deferred socketEnded cleanup.
type delayedCloseReadConn struct {
	net.Conn
	delay *atomic.Bool
	once  sync.Once
}

func (c *delayedCloseReadConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	if c.delay.Load() {
		c.once.Do(func() { time.Sleep(postCloseReadDelay) })
	}
	return n, err
}

func TestSocketModeStopsWhenTheProcessDoes(t *testing.T) {
	r := newSocketRig(t)
	var delayCloseRead atomic.Bool
	baseDial := r.srv.socket.signalr.dialer.NetDialContext
	r.srv.socket.signalr.dialer.NetDialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := baseDial(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		return &delayedCloseReadConn{Conn: conn, delay: &delayCloseRead}, nil
	}
	r.start()
	fs := r.socket()
	r.eventually("ready", func() bool { code, _ := r.status(ReadyzPath); return code == http.StatusOK })
	delayCloseRead.Store(true)
	r.stop()
	if code, _ := r.status(ReadyzPath); code != http.StatusServiceUnavailable {
		t.Fatalf("readyz = %d after the sockets closed", code)
	}
	if got := r.metric(`socket_state{geo="amer"}`); got != 0 {
		t.Fatalf("socket_state = %v after the sockets closed, want 0", got)
	}
	select {
	case <-fs.gone:
	case <-time.After(testWait):
		t.Fatal("the socket was left open at shutdown")
	}
	if !fs.saidGoodbye.Load() {
		t.Fatal("the socket was dropped at shutdown without the hub's close message")
	}
	if r.metric(`socket_closes_total{code="none",geo="amer"}`) != 0 {
		t.Fatal("a shutdown is not an unexplained close")
	}
}

func TestHTTPSDeliveryIsWhatItWasBeforeTheSetting(t *testing.T) {
	env := map[string]string{EnvAppID: testAppID, EnvTenantID: testTenantID, EnvRelayURL: "http://broker:8765", EnvTokenPath: "/var/run/token"}
	for _, value := range []string{"", "https"} {
		env[EnvDelivery] = value
		cfg, err := FromEnv(func(k string) string { return env[k] })
		if err != nil || cfg.Delivery != DeliveryHTTPS {
			t.Fatalf("delivery %q: %+v, %v", value, cfg, err)
		}
		srv := NewServer(cfg, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if srv.socket != nil || srv.Verifier() == nil {
			t.Fatalf("delivery %q: https delivery has a verifier and no socket mode", value)
		}
		// RunSockets has nothing to run.
		done := make(chan struct{})
		go func() { srv.RunSockets(context.Background()); close(done) }()
		select {
		case <-done:
		case <-time.After(testWait):
			t.Fatal("RunSockets did not return under https delivery")
		}
		rec := statusPage(srv, MetricsPath).Body.String()
		if strings.Contains(rec, "socket_") || strings.Contains(rec, "bot_key") || strings.Contains(rec, "protocol_version") {
			t.Fatalf("delivery %q: the metrics carry socket mode's series", value)
		}
		if code := statusPage(srv, ReadyzPath).Code; code != http.StatusServiceUnavailable {
			t.Fatalf("delivery %q: readyz = %d before the keys are read", value, code)
		}
	}
	env[EnvDelivery] = "socket"
	cfg, err := FromEnv(func(k string) string { return env[k] })
	if err != nil || cfg.Delivery != DeliverySocket {
		t.Fatalf("socket: %+v, %v", cfg, err)
	}
	srv := NewServer(cfg, nil)
	if srv.socket == nil || srv.Verifier() != nil {
		t.Fatal("socket delivery starts no signature verifier")
	}
	if rec := statusPage(srv, MetricsPath).Body.String(); !strings.Contains(rec, `kubeagents_teams_inbound_socket_state{geo="amer"} 0`) || !strings.Contains(rec, `reason="bot_key"`) {
		t.Fatal("socket delivery's metrics lack the socket series")
	}
	for _, bad := range []string{"sockets", "HTTPS", "both"} {
		env[EnvDelivery] = bad
		if _, err := FromEnv(func(k string) string { return env[k] }); err == nil || !strings.Contains(err.Error(), EnvDelivery) {
			t.Fatalf("delivery %q: err = %v", bad, err)
		}
	}
}
