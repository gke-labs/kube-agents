package main

// The console door (#9346): with WEB_CONSOLE_GATEWAY_TURNS=true the web
// console sends a turn to the A2A gateway on chat.console.<conversation>.in,
// with the person's login token, instead of the agent API door. Its bus
// identity (web-console) publishes there and reads only
// a2a.console.reply.>, so each turn names a fresh reply subject the gateway
// mirrors that conversation's output to, and the answer is the one terminal
// frame that names this turn's frame (inReplyTo). An older gateway does
// neither, and the turn ends with errConsoleDoorSilent after
// consoleDoorFirstFrame rather than waiting out the turn.

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	envGatewayTurns = "WEB_CONSOLE_GATEWAY_TURNS"
	envNATSURL      = "NATS_URL"
	// consoleDoorBusUser is the web console's bus principal, the inbox it
	// owns (_INBOX.web-console.>).
	consoleDoorBusUser = "web-console"
	// consoleDoorFirstFrame bounds the wait for the gateway's first frame on
	// the reply subject: it posts a status line as soon as it takes a turn,
	// so silence this long is a gateway that doesn't mirror (older than
	// this console) or isn't answering.
	consoleDoorFirstFrame = 30 * time.Second

	// consoleDoorFlushTimeout bounds the round trip that registers a turn's
	// reply subscription before the turn is sent.
	consoleDoorFlushTimeout = 5 * time.Second

	// consoleDoorKeepalive is how often a waiting turn calls its tick, so a
	// streamed page's connection carries something while the gateway is
	// quiet (a turn whose cards are still running).
	consoleDoorKeepalive = 15 * time.Second

	consoleFrameKindResult = "result"
	consoleFrameKindNotify = "notify"
	// consoleFrameKindRefused and consoleFrameKindNotice end a turn that gets
	// no result frame, naming the frame they answer (inReplyTo, #9982): a
	// frame the gateway refused, with its notice, and one it handled without
	// a task (a stop, a status ask, a command, a steer), after the notices
	// that answer it. A gateway older than that marks neither, and such a
	// turn waits out its deadline.
	consoleFrameKindRefused = "refused"
	consoleFrameKindNotice  = "notice"

	// consoleDoorEarlyReports bounds the card reports a turn keeps while it
	// waits for its own result frame (see turn).
	consoleDoorEarlyReports = 64
)

// errConsoleDoorSilent is a turn the gateway never answered on its reply
// subject.
var errConsoleDoorSilent = errors.New("the A2A gateway did not answer on the console door: it may be older than this console, which runs the turn but answers where the console can't read, or not running; check the conversation before sending the turn again")

// errConsoleDoorDown is a turn not sent because the bus connection is down.
var errConsoleDoorDown = errors.New("the web console is not connected to the A2A bus; the turn was not sent")

// consoleDoorRefused is a turn the gateway refused, with its notice.
type consoleDoorRefused struct{ notice string }

func (e *consoleDoorRefused) Error() string { return "the A2A gateway refused the turn: " + e.notice }

// consoleInFrame is the turn frame the gateway's console adapter reads.
type consoleInFrame struct {
	MessageID    string `json:"messageId"`
	Text         string `json:"text,omitempty"`
	Token        string `json:"token,omitempty"`
	ReplySubject string `json:"replySubject"`
	// Kind "cancel" with Cancel naming a turn's messageId cancels that turn
	// (#10021): sent when this console gives up waiting on it.
	Kind   string `json:"kind,omitempty"`
	Cancel string `json:"cancel,omitempty"`
	// Deadline is when this console stops waiting for the turn, in Unix
	// milliseconds: the gateway cancels the turn itself once it passes, in
	// case the cancel frame is lost (#10021).
	Deadline int64 `json:"deadline,omitempty"`
}

// consoleDoorCancelWait bounds how long a turn the console gave up on waits
// for the gateway to answer its cancel before the tab is released.
const consoleDoorCancelWait = 10 * time.Second

// consoleTurnGaveUp is a turn the console stopped waiting for: it asked the
// gateway to cancel it, and outcome says what the gateway answered (a line
// it posted), or "" when no line came. ended is whether the cancel's own
// turn ended within consoleDoorCancelWait: an end with no line before it is
// still the gateway taking the cancel, whose outcome went elsewhere (on an
// unowned conversation, a turn taken out of the session cap's line gets its
// "won't run" line on that turn's reply subject, not the cancel's).
type consoleTurnGaveUp struct {
	cause   error
	outcome string
	ended   bool
}

func (e *consoleTurnGaveUp) Error() string {
	if e.outcome == "" && e.ended {
		return "the console stopped waiting for the agent and asked it to stop; the gateway took the cancel, so check the conversation for the outcome"
	}
	if e.outcome == "" {
		return "the console stopped waiting for the agent and asked it to stop, but heard nothing back, so it may still be running; check the conversation before sending again"
	}
	return "the console stopped waiting for the agent and asked it to stop: " + e.outcome
}

func (e *consoleTurnGaveUp) Unwrap() error { return e.cause }

// consoleOutFrame is a frame the gateway publishes for a conversation.
type consoleOutFrame struct {
	MessageID    string `json:"messageId"`
	Text         string `json:"text"`
	Edit         bool   `json:"edit,omitempty"`
	Kind         string `json:"kind,omitempty"`
	State        string `json:"state,omitempty"`
	TaskID       string `json:"taskId,omitempty"`
	InReplyTo    string `json:"inReplyTo,omitempty"`
	ReplyTo      string `json:"replyTo,omitempty"`
	Report       bool   `json:"report,omitempty"`
	CardsPending bool   `json:"cardsPending,omitempty"`
}

// consoleDoor is the web console's bus connection for console-door turns.
type consoleDoor struct {
	nc         *nats.Conn
	firstFrame time.Duration
	// keepaliveEvery overrides consoleDoorKeepalive in tests.
	keepaliveEvery time.Duration
	// cancelWait overrides consoleDoorCancelWait in tests.
	cancelWait time.Duration
	// closing is set by close, so the connection's closed handler tells the
	// console's own drain from a close it didn't ask for.
	closing atomic.Bool
}

// newConsoleDoorFromEnv dials the bus when WEB_CONSOLE_GATEWAY_TURNS is
// true, and is nil otherwise. The chart gives the pod the bus's address
// (NATS_URL), its CA (NATS_CA_FILE) and its projected bus token. onClosed
// runs if the connection ends for good other than by close (see
// connOptions).
func newConsoleDoorFromEnv(onClosed func(error)) (*consoleDoor, error) {
	if os.Getenv(envGatewayTurns) != "true" {
		return nil, nil
	}
	url := os.Getenv(envNATSURL)
	if url == "" {
		return nil, fmt.Errorf("%s is on but %s is not set", envGatewayTurns, envNATSURL)
	}
	tokenFile := os.Getenv(lib.EnvBusTokenFile)
	if tokenFile == "" {
		tokenFile = lib.BusTokenPath
	}
	user := os.Getenv(lib.EnvBusUser)
	if user == "" {
		user = consoleDoorBusUser
	}
	opts, err := lib.KSATokenNATSOptions(tokenFile, user)
	if err != nil {
		return nil, err
	}
	opts = append(opts, lib.TLSOptions()...)
	d := &consoleDoor{firstFrame: consoleDoorFirstFrame}
	opts = append(opts, d.connOptions(onClosed)...)
	nc, err := nats.Connect(url, opts...)
	if err != nil {
		return nil, fmt.Errorf("console door: %w", err)
	}
	d.nc = nc
	return d, nil
}

// connOptions are the door connection's reconnect and close behaviour. A bus
// that isn't reachable yet (the operator hasn't admitted this pod, or the
// bus is down) leaves the console up: it keeps dialing, and only
// console-door turns fail meanwhile (errConsoleDoorDown).
//
// MaxReconnects(-1) alone does not keep dialing: nats.go closes a connection
// for good when the same server refuses it twice running with the same
// authorization error (processAuthError), and this connection authenticates
// through the auth callout with a projected token, so a bus that restarts
// ahead of its callout, or a callout that briefly loses the web console's
// user, lands exactly there. IgnoreAuthErrorAbort keeps it dialing, as the
// worker adapter's raw connection does. A close that is still terminal (an
// -ERR nats.go has no recovery for) runs onClosed, which in the console
// ends the process so the pod restarts with a fresh connection: a closed
// connection never reconnects, and every turn would fail errConsoleDoorDown
// until a restart.
func (d *consoleDoor) connOptions(onClosed func(error)) []nats.Option {
	return []nats.Option{
		nats.Name("web-console"),
		nats.MaxReconnects(-1),
		nats.RetryOnFailedConnect(true),
		nats.IgnoreAuthErrorAbort(),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			if err != nil && !d.closing.Load() {
				log.Printf(logPrefix+"console door: the bus connection dropped; reconnecting: %v", err)
			}
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			log.Printf(logPrefix+"console door: the bus connection is back (%s)", nc.ConnectedUrlRedacted())
		}),
		nats.ClosedHandler(func(nc *nats.Conn) {
			if d.closing.Load() {
				return
			}
			if onClosed != nil {
				onClosed(nc.LastError())
			}
		}),
	}
}

// randomHex is n random bytes as lowercase hex.
func randomHex(n int) (string, error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return hex.EncodeToString(b), nil
}

// turn sends text to conversation on the console door as the person loginToken
// names, calls status with each line the gateway shows while it works, and
// returns the answer: the terminal frame naming this turn's frame, or, when
// that turn handed work to cards, the cards' report.
// tick, when not nil, is called every consoleDoorKeepalive the gateway is
// quiet after its first frame.
func (d *consoleDoor) turn(ctx context.Context, conversation, text, loginToken string, status func(string), tick func()) (string, error) {
	if !d.nc.IsConnected() {
		return "", errConsoleDoorDown
	}
	messageID, err := randomHex(16)
	if err != nil {
		return "", err
	}
	// 128 random bits, 32 lowercase hex digits: the one shape the gateway
	// takes (lib.ValidConsoleTurnReplySubject, #9878).
	replyToken, err := randomHex(16)
	if err != nil {
		return "", err
	}
	replySubject := lib.ConsoleReadReplyPrefix + replyToken
	sub, err := d.nc.SubscribeSync(replySubject)
	if err != nil {
		return "", fmt.Errorf("console door: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	// The subscription reaches the server before the turn does, so no
	// frame is published before anyone listens.
	if err := d.nc.FlushTimeout(consoleDoorFlushTimeout); err != nil {
		return "", fmt.Errorf("console door: %w", err)
	}
	in := consoleInFrame{MessageID: messageID, Text: text, Token: loginToken, ReplySubject: replySubject}
	if deadline, ok := ctx.Deadline(); ok {
		in.Deadline = deadline.UnixMilli()
	}
	frame, err := json.Marshal(in)
	if err != nil {
		return "", err
	}
	if err := d.nc.Publish("chat.console."+conversation+".in", frame); err != nil {
		return "", fmt.Errorf("console door: %w", err)
	}

	seen := false
	cardsTask := ""
	lastLine := ""
	// early holds card reports heard before this turn's result frame, by the
	// task they name: in a delegated chain the gateway can post the report
	// first, and a report dropped then would leave the turn waiting out its
	// deadline. Only the one naming the task the result names is taken, so
	// another chain's report is never this turn's answer.
	early := map[string]string{}
	for {
		wait := d.firstFrame
		if seen {
			wait = min(time.Until(deadlineOr(ctx, time.Now().Add(time.Hour))), d.keepalive())
		}
		waitCtx, cancel := context.WithTimeout(ctx, wait)
		m, err := sub.NextMsgWithContext(waitCtx)
		cancel()
		if err != nil {
			if ctx.Err() != nil {
				if !seen && errors.Is(ctx.Err(), context.DeadlineExceeded) {
					// Nothing heard at all: the gateway may never have
					// taken the turn, and it would not answer a cancel.
					return "", ctx.Err()
				}
				// The console gives up on the turn, at its own timeout
				// after the gateway answered, or (on the JSON route,
				// whose context is the request's) when the request ends,
				// a closed tab included. The gateway is told, so the
				// task doesn't run on and take the next message as a
				// steer (#10021).
				outcome, ended := d.cancelTurn(conversation, messageID, loginToken)
				return "", &consoleTurnGaveUp{cause: ctx.Err(), outcome: outcome, ended: ended}
			}
			// Only a wait that ran out is the gateway's silence; a closed
			// connection or a bad subscription is the door's own failure.
			if !errors.Is(err, context.DeadlineExceeded) {
				return "", fmt.Errorf("console door: %w", err)
			}
			if !seen {
				return "", errConsoleDoorSilent
			}
			if tick != nil {
				tick()
			}
			continue
		}
		seen = true
		var f consoleOutFrame
		if json.Unmarshal(m.Data, &f) != nil {
			continue
		}
		switch {
		case f.Kind == consoleFrameKindResult && f.InReplyTo == messageID:
			if f.CardsPending {
				// The answer is the cards' report, a notify frame
				// naming this chain's task.
				cardsTask = f.TaskID
				if f.Text != "" {
					status(f.Text)
				}
				if report, ok := early[cardsTask]; ok && cardsTask != "" {
					return report, nil
				}
				continue
			}
			return f.Text, nil
		case f.Kind == consoleFrameKindNotify && f.Report && cardsTask != "" && f.ReplyTo == cardsTask:
			return f.Text, nil
		case f.Kind == consoleFrameKindNotify && f.Report && cardsTask == "" && f.ReplyTo != "":
			if _, kept := early[f.ReplyTo]; !kept && len(early) < consoleDoorEarlyReports {
				early[f.ReplyTo] = f.Text
			}
		case f.Kind == consoleFrameKindRefused && f.InReplyTo == messageID:
			return "", &consoleDoorRefused{notice: f.Text}
		case f.Kind == consoleFrameKindNotice && f.InReplyTo == messageID:
			// The turn's answer is the notice the gateway posted before
			// this frame; one that carries text is its own answer.
			if f.Text != "" {
				return f.Text, nil
			}
			return lastLine, nil
		case f.Kind == "" && (f.InReplyTo == "" || f.InReplyTo == messageID):
			// The conversation's output is mirrored to the newest turn's
			// subject, so a line naming an earlier turn's frame is not this
			// turn's progress.
			if f.Text != "" {
				lastLine = f.Text
				status(f.Text)
			}
		}
	}
}

// cancelTurn tells the gateway this console gave up on the turn messageID,
// and returns the line the gateway answered with (that the task was stopped,
// or had already ended) and whether the cancel's own turn ended. It waits at
// most consoleDoorCancelWait, on its own clock: the turn's context has
// already ended. An end with no line before it is the gateway taking the
// cancel with its outcome posted elsewhere: "", true. Nothing at all within
// the wait is "", false.
func (d *consoleDoor) cancelTurn(conversation, messageID, loginToken string) (string, bool) {
	if !d.nc.IsConnected() {
		return "", false
	}
	cancelID, err := randomHex(16)
	if err != nil {
		return "", false
	}
	replyToken, err := randomHex(16)
	if err != nil {
		return "", false
	}
	replySubject := lib.ConsoleReadReplyPrefix + replyToken
	sub, err := d.nc.SubscribeSync(replySubject)
	if err != nil {
		return "", false
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := d.nc.FlushTimeout(consoleDoorFlushTimeout); err != nil {
		return "", false
	}
	frame, err := json.Marshal(consoleInFrame{MessageID: cancelID, Kind: "cancel", Cancel: messageID, Token: loginToken, ReplySubject: replySubject})
	if err != nil {
		return "", false
	}
	if err := d.nc.Publish("chat.console."+conversation+".in", frame); err != nil {
		return "", false
	}
	ctx, cancel := context.WithTimeout(context.Background(), d.cancelBound())
	defer cancel()
	last := ""
	for {
		m, err := sub.NextMsgWithContext(ctx)
		if err != nil {
			return last, false
		}
		var f consoleOutFrame
		if json.Unmarshal(m.Data, &f) != nil {
			continue
		}
		switch {
		case f.InReplyTo == cancelID && (f.Kind == consoleFrameKindNotice || f.Kind == consoleFrameKindResult || f.Kind == consoleFrameKindRefused):
			// The cancel's turn is over; a notice that carries text is
			// the answer itself.
			if f.Text != "" {
				return f.Text, true
			}
			return last, true
		case f.Kind == "" && f.Text != "" && (f.InReplyTo == "" || f.InReplyTo == cancelID):
			last = f.Text
		}
	}
}

// cancelBound is how long cancelTurn waits for the gateway's answer.
func (d *consoleDoor) cancelBound() time.Duration {
	if d.cancelWait > 0 {
		return d.cancelWait
	}
	return consoleDoorCancelWait
}

func (d *consoleDoor) keepalive() time.Duration {
	if d.keepaliveEvery > 0 {
		return d.keepaliveEvery
	}
	return consoleDoorKeepalive
}

// deadlineOr is ctx's deadline, or fallback when it has none.
func deadlineOr(ctx context.Context, fallback time.Time) time.Time {
	if d, ok := ctx.Deadline(); ok {
		return d
	}
	return fallback
}

// close drains the connection.
func (d *consoleDoor) close() {
	if d != nil && d.nc != nil {
		d.closing.Store(true)
		_ = d.nc.Drain()
	}
}

// loginToken is the request's login token as the web console read it, the
// header its identity check reads; "" with no check (a port-forward), which
// the gateway takes as the shared console principal.
func (s *server) loginToken(r *http.Request) string {
	if s.identity == nil {
		return ""
	}
	return r.Header.Get(s.identity.cfg.Header)
}

// doorTurnStream is handleChatStream's console-door turn: the gateway's
// status lines as status events, then its answer as the reply.
func (s *server) doorTurnStream(w http.ResponseWriter, r *http.Request, sid, msg string) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.Context()), s.streamCeiling)
	defer cancel()
	w.Header().Set("Content-Type", contentTypeEventStream)
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
	out := &sseWriter{w: w, rc: http.NewResponseController(w), page: r.Context()}
	_ = out.rc.SetWriteDeadline(time.Now().Add(s.streamCeiling + streamWriteGrace))
	out.send(eventStatus, statusEvent{Text: statusSending})
	reply, err := s.door.turn(ctx, strings.TrimPrefix(sid, sessionIDPrefix), msg, s.loginToken(r), func(line string) {
		out.send(eventStatus, statusEvent{Text: clip(line, statusLineRunes)})
	}, out.keepalive)
	if err != nil {
		code, detail := doorErrorCode(err), err.Error()
		log.Printf(logPrefix+"session %s: console door turn failed: %v", sid, err)
		out.send(eventError, errorResponse{Error: code, Detail: detail, SessionID: sid})
		return
	}
	out.send(eventReply, chatResponse{SessionID: sid, Reply: reply})
}

// doorTurn is handleChat's console-door turn: the answer as one JSON reply.
func (s *server) doorTurn(w http.ResponseWriter, r *http.Request, sid, msg string) {
	ctx, cancel := context.WithTimeout(r.Context(), turnTimeout)
	defer cancel()
	reply, err := s.door.turn(ctx, strings.TrimPrefix(sid, sessionIDPrefix), msg, s.loginToken(r), func(string) {}, nil)
	if err != nil {
		log.Printf(logPrefix+"session %s: console door turn failed: %v", sid, err)
		writeJSON(w, http.StatusBadGateway, errorResponse{Error: doorErrorCode(err), Detail: err.Error(), SessionID: sid})
		return
	}
	writeJSON(w, http.StatusOK, chatResponse{SessionID: sid, Reply: reply})
}

// doorErrorCode is the page's error code for a failed console-door turn.
func doorErrorCode(err error) string {
	var refused *consoleDoorRefused
	var gaveUp *consoleTurnGaveUp
	switch {
	case errors.As(err, &gaveUp):
		return "turn_timeout"
	case errors.As(err, &refused):
		return "turn_refused"
	case errors.Is(err, errConsoleDoorSilent):
		return "gateway_not_answering"
	case errors.Is(err, errConsoleDoorDown):
		return "bus_not_connected"
	}
	return "turn_failed"
}
