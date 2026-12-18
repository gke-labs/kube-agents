package sessionrevoke

import (
	"context"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The schedule tool's relay (cron epic #4685, piece 4): the broker hands each
// schedule tool call to this process on its socket (POST /schedule), and it
// asks the gateway over the bus as the broker's one bus identity (BusUser),
// on a connection of its own, so the gateway's answers never share a
// connection, an inbox or a subscription with the turn-end consumer.
//
// Each ask goes on lib.ScheduleAskSubject(pod), the calling worker's pod,
// with a reply subject of its own: lib.ScheduleReplySubject(<random id>). The
// relay subscribes to that one subject for that one ask, takes its first
// answer, and unsubscribes, so a late answer (after the timeout), a second
// answer, or an answer on any other subject is never read as this ask's.

// ScheduleAskTimeout bounds one ask's round trip to the gateway.
const ScheduleAskTimeout = 15 * time.Second

// maxScheduleRelayBody bounds the broker's request on the socket: the ask
// plus the pod's name.
const maxScheduleRelayBody = lib.MaxScheduleAskBytes + 1024

var (
	errScheduleBadPod       = errors.New("the calling pod's name is not one subject token")
	errScheduleNotConnected = errors.New("the relay is not connected to the bus")
	errScheduleNoAnswer     = errors.New("the gateway did not answer in time")
)

// ScheduleRelay asks the gateway. conn returns the relay's own connection, or
// nil before it has one.
type ScheduleRelay struct {
	conn    func() *nats.Conn
	timeout time.Duration
	newID   func() (string, error)
}

// NewScheduleRelay is a relay over conn's connection with timeout per ask (0
// is ScheduleAskTimeout).
func NewScheduleRelay(conn func() *nats.Conn, timeout time.Duration) *ScheduleRelay {
	if timeout <= 0 {
		timeout = ScheduleAskTimeout
	}
	return &ScheduleRelay{conn: conn, timeout: timeout, newID: randomReplyID}
}

// randomReplyID is 128 random bits, hex: one subject token no other caller
// can guess.
func randomReplyID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
}

// Ask relays one ask for pod and returns the gateway's answer, as it sent it.
// It refuses a pod name that isn't one subject token, a relay with no live
// connection (before its first connect, and between a reconnect and the
// server's acceptance of it, the grant it holds is not assumed), and an ask
// the gateway doesn't answer within the timeout.
func (r *ScheduleRelay) Ask(ctx context.Context, pod string, ask []byte) ([]byte, error) {
	subject := lib.ScheduleAskSubject(pod)
	if got, err := lib.ParseScheduleAskSubject(subject); err != nil || got != pod {
		return nil, errScheduleBadPod
	}
	nc := r.conn()
	if nc == nil || !nc.IsConnected() {
		return nil, errScheduleNotConnected
	}
	id, err := r.newID()
	if err != nil {
		return nil, fmt.Errorf("the reply subject: %w", err)
	}
	reply := lib.ScheduleReplySubject(id)
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		return nil, fmt.Errorf("subscribe to the reply: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	// The SUB reaches the server before the ask does: one connection,
	// written in order.
	if err := nc.PublishRequest(subject, reply, ask); err != nil {
		return nil, fmt.Errorf("publish the ask: %w", err)
	}
	ctx, cancel := context.WithTimeout(ctx, r.timeout)
	defer cancel()
	msg, err := sub.NextMsgWithContext(ctx)
	if err != nil {
		return nil, errScheduleNoAnswer
	}
	if msg.Subject != reply || isStatusReply(msg) {
		return nil, errScheduleNoAnswer
	}
	return msg.Data, nil
}

// isStatusReply is a server status message on the reply subject (no
// responders, and the like) or an empty one: no gateway answer either way.
func isStatusReply(msg *nats.Msg) bool {
	return len(msg.Data) == 0 || (msg.Header != nil && msg.Header.Get("Status") != "")
}

// scheduleRelayRequest is the broker's body on POST /schedule.
// Ask stays raw, so lib.ParseScheduleAsk reads it as the broker sent it,
// unknown fields included.
type scheduleRelayRequest struct {
	Pod string          `json:"pod"`
	Ask json.RawMessage `json:"ask"`
}

// scheduleHandler serves POST /schedule: the gateway's answer as the body
// (200), or 400 for a malformed request and 503 with {"ok":false} when there
// is no answer, which the broker answers as the tool not being available.
func scheduleHandler(relay *ScheduleRelay) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			answer(w, http.StatusMethodNotAllowed, false, "POST only")
			return
		}
		if relay == nil {
			answer(w, http.StatusServiceUnavailable, false, "no schedule relay")
			return
		}
		body, err := io.ReadAll(io.LimitReader(r.Body, maxScheduleRelayBody+1))
		if err != nil || len(body) > maxScheduleRelayBody {
			answer(w, http.StatusBadRequest, false, "the request is unreadable or too large")
			return
		}
		// Strict at both levels: an unknown field, a second value after the
		// first, or an ask lib.ParseScheduleAsk refuses is the caller's
		// malformed request (400), never relayed.
		var req scheduleRelayRequest
		dec := json.NewDecoder(bytes.NewReader(body))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&req); err != nil || req.Pod == "" || len(req.Ask) == 0 {
			answer(w, http.StatusBadRequest, false, "the request needs a pod and an ask, and nothing else")
			return
		}
		if _, err := dec.Token(); err != io.EOF {
			answer(w, http.StatusBadRequest, false, "the request has data after its one value")
			return
		}
		ask, err := lib.ParseScheduleAsk(req.Ask)
		if err != nil {
			answer(w, http.StatusBadRequest, false, err.Error())
			return
		}
		askBytes, err := json.Marshal(ask)
		if err != nil {
			answer(w, http.StatusBadRequest, false, "the ask is not encodable")
			return
		}
		data, err := relay.Ask(r.Context(), req.Pod, askBytes)
		if err != nil {
			answer(w, http.StatusServiceUnavailable, false, err.Error())
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(data)
	}
}
