package sessionrevoke

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// DefaultSocketPath is where the check API listens: the credential-proxy
// container's own memory-backed runtime directory (the credential-proxy-runtime
// emptyDir, which no other container mounts), beside the broker's backend
// socket. credential_proxy.py's SESSION_REVOCATIONS_SOCKET spells the same
// path. The socket is created 0600, so only the container's own user can
// connect to it.
const DefaultSocketPath = "/var/run/credential-proxy/session-revocations.sock"

// BusUser is the inbox owner InboxOwner falls back to when the broker
// container carries no A2A_BUS_USER: under an operator older than the one that
// renders it. The callout chooses this program's principal by its
// ServiceAccount token, never by a name it sends, so the name only sets the
// inbox prefix (lib.KSATokenNATSOptions), and nothing on this identity uses
// its inbox: it makes no request (TestTheBrokerIdentityMakesNoInboxRequest).
// The operator's broker identity is "broker" (brokerBusIdentity,
// gke-labs/kube-agents#9149). The fallback keeps the older name for one
// release, so a broker under an older operator dials with the prefix that
// operator's map grants. Remove on or after 2026-12-17: from then the
// fallback is "broker".
const BusUser = "session-revocations"

// InboxOwner is this program's inbox owner: A2A_BUS_USER, which the operator
// writes into the broker container from the same constant as the broker's
// identity-map entry, or BusUser when it is unset or not one subject token.
func InboxOwner() string {
	if u := strings.TrimSpace(os.Getenv(lib.EnvBusUser)); u != "" && lib.ValidSubjectToken(u) {
		return u
	}
	return BusUser
}

const (
	// confirmTimeout bounds the round trip that confirms the subscription.
	confirmTimeout = 5 * time.Second
	// pruneInterval paces the sweep that forgets expired ends.
	pruneInterval = 30 * time.Second
	// reconnectJitter matches the verifier's.
	reconnectJitter    = 500 * time.Millisecond
	reconnectJitterTLS = 2 * time.Second
	// shutdownTimeout bounds the HTTP server's stop.
	shutdownTimeout = 2 * time.Second
)

// checkAnswer is the body of every answer.
type checkAnswer struct {
	OK     bool   `json:"ok"`
	Reason string `json:"reason,omitempty"`
}

// Handler serves the check API on set:
//
//	GET /check?jti=<jti>&iat=<unix seconds>  200 {"ok":true}, or 403 {"ok":false,"reason":...}
//	GET /healthz                             200 while subscribed, 503 otherwise
//
// A malformed query is 400 and any other method 405, each with ok false.
func Handler(set *Set) http.Handler {
	return HandlerWithRelay(set, nil)
}

// HandlerWithRelay is Handler plus the schedule tool's relay on
// POST /schedule (relay.go). A nil relay answers 503 there.
func HandlerWithRelay(set *Set, relay *ScheduleRelay) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/schedule", scheduleHandler(relay))
	mux.HandleFunc("/check", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			answer(w, http.StatusMethodNotAllowed, false, "GET only")
			return
		}
		q := r.URL.Query()
		jti := q.Get("jti")
		iat, err := strconv.ParseInt(q.Get("iat"), 10, 64)
		if jti == "" || err != nil || iat <= 0 {
			answer(w, http.StatusBadRequest, false, "jti and a positive integer iat are required")
			return
		}
		if ok, reason := set.Check(jti, iat); !ok {
			answer(w, http.StatusForbidden, false, reason)
			return
		}
		answer(w, http.StatusOK, true, "")
	})
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			answer(w, http.StatusMethodNotAllowed, false, "GET only")
			return
		}
		if ok, _ := set.Connected(); !ok {
			answer(w, http.StatusServiceUnavailable, false, "not subscribed to session turn ends")
			return
		}
		answer(w, http.StatusOK, true, "")
	})
	return mux
}

func answer(w http.ResponseWriter, status int, ok bool, reason string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(checkAnswer{OK: ok, Reason: reason})
}

// ListenSocket listens on a unix socket at path, created 0600: the umask is
// narrowed across the bind so the socket never exists with wider bits, and
// the mode is set again after it. A stale socket at path is removed first;
// anything else there is an error.
func ListenSocket(path string) (net.Listener, error) {
	path = filepath.Clean(path)
	if fi, err := os.Lstat(path); err == nil {
		if fi.Mode()&os.ModeSocket == 0 {
			return nil, fmt.Errorf("%s exists and is not a socket", path)
		}
		if err := os.Remove(path); err != nil {
			return nil, fmt.Errorf("remove the stale socket %s: %w", path, err)
		}
	}
	old := syscall.Umask(0o177)
	l, err := net.Listen("unix", path)
	syscall.Umask(old)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, 0o600); err != nil {
		_ = l.Close()
		return nil, err
	}
	return l, nil
}

// Config is what Run needs.
type Config struct {
	// URL is the bus (NATS_URL).
	URL string
	// Socket is the check API's path (DefaultSocketPath).
	Socket string
	// MaxLifetime is the credential lifetime ceiling
	// (A2A_TASK_CREDENTIAL_MAX_LIFETIME); 0 is the default.
	MaxLifetime time.Duration
	// NATSOptions authenticate the connection: the projected token
	// (lib.KSATokenNATSOptions) and the bus CA (lib.TLSOptions).
	NATSOptions []nats.Option
	Log         *slog.Logger
	// Now is the clock (nil is time.Now).
	Now func() time.Time
}

// readHeaderTimeout bounds how long the check API waits for a request's
// headers on its socket.
const readHeaderTimeout = 2 * time.Second

// Run subscribes to session turn ends and serves the check API until ctx
// ends or the bus connection closes for good. The set starts not connected,
// so every check is refused until the subscription is confirmed and the
// gateway's first heartbeat has arrived.
func Run(ctx context.Context, cfg Config) error {
	log := cfg.Log
	if log == nil {
		log = slog.Default()
	}
	set := NewSet(cfg.MaxLifetime, cfg.Now)
	log.Info("session revocations starting", "socket", cfg.Socket, "cap", set.Cap(), "maxLifetime", set.maxLifetime)

	l, err := ListenSocket(cfg.Socket)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", cfg.Socket, err)
	}
	// The schedule relay's own connection: the broker's identity again, but
	// not the turn-end consumer's connection, so an answer to an ask never
	// shares its inbox or its subscriptions.
	var relayConn atomic.Pointer[nats.Conn]
	relay := NewScheduleRelay(relayConn.Load, 0)
	srv := &http.Server{Handler: HandlerWithRelay(set, relay), ReadHeaderTimeout: readHeaderTimeout}
	serveErr := make(chan error, 1)
	go func() { serveErr <- srv.Serve(l) }()
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		_ = srv.Shutdown(sctx)
		_ = os.Remove(cfg.Socket)
	}()

	closed := make(chan struct{})
	// subscribed is set once Subscribe has returned: a confirmation before
	// then would vouch for a subscription the server may not hold yet.
	var subscribed atomic.Bool
	confirm := func(nc *nats.Conn) {
		if !subscribed.Load() {
			return
		}
		epoch := set.Epoch()
		if err := nc.FlushTimeout(confirmTimeout); err != nil {
			log.Warn("the subscription is not confirmed; session credentials stay refused", "err", err)
			return
		}
		if set.Confirm(epoch) {
			_, since := set.Connected()
			log.Info("subscribed to session turn ends; credentials issued before now are refused", "since", since)
		}
	}
	opts := []nats.Option{
		nats.Name("a2a-session-revocations"),
		// The callout's TokenReview runs inside every connect and every
		// grant-expiry reconnect; the client's 2s default leaves too little
		// for it (lib.DialTimeout).
		nats.Timeout(lib.DialTimeout),
		nats.RetryOnFailedConnect(true),
		nats.MaxReconnects(-1),
		nats.ReconnectJitter(reconnectJitter, reconnectJitterTLS),
		nats.ConnectHandler(func(nc *nats.Conn) { go confirm(nc) }),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			set.Disconnected()
			log.Warn("disconnected from the bus; every session credential is refused until the subscription is confirmed again", "err", err)
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			// A reconnect without a disconnect callback still starts a
			// new epoch: nothing heard before it counts.
			set.Disconnected()
			go confirm(nc)
		}),
		nats.ClosedHandler(func(_ *nats.Conn) {
			set.Disconnected()
			close(closed)
		}),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			if errors.Is(err, nats.ErrSlowConsumer) {
				set.Gap()
				log.Error("session turn ends were dropped; credentials issued before now are refused", "err", err)
				return
			}
			log.Error("bus error", "err", err)
		}),
	}
	nc, err := nats.Connect(cfg.URL, append(opts, cfg.NATSOptions...)...)
	if err != nil {
		return fmt.Errorf("connect to the bus: %w", err)
	}
	defer nc.Close()
	rc, err := nats.Connect(cfg.URL, append([]nats.Option{
		nats.Name("a2a-schedule-relay"),
		nats.Timeout(lib.DialTimeout),
		nats.RetryOnFailedConnect(true),
		nats.MaxReconnects(-1),
		nats.ReconnectJitter(reconnectJitter, reconnectJitterTLS),
	}, cfg.NATSOptions...)...)
	if err != nil {
		// The relay is optional: without it the broker answers the tool as
		// not available, and revocation is unaffected.
		log.Warn("the schedule relay has no bus connection; the schedule tool answers not available", "err", err)
	} else {
		relayConn.Store(rc)
		defer rc.Close()
	}
	if _, err := nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) {
		rec, err := lib.ParseSessionTurnEndRecord(m.Data)
		if err != nil {
			// A record that cannot be read may be an end that mattered.
			set.Gap()
			log.Error("a session turn end did not parse; credentials issued before now are refused", "err", err)
			return
		}
		if hb := rec.Heartbeat; hb != nil {
			if set.Heartbeat(*hb) {
				log.Warn("the gateway's heartbeat resumed after a silence or came from another publisher; credentials issued before now are refused",
					"source", hb.Source, "term", hb.Term)
			}
			return
		}
		if err := set.Add(*rec.End); err != nil {
			log.Error("session turn end not kept", "jti", rec.End.JTI, "err", err)
		}
	}); err != nil {
		return fmt.Errorf("subscribe to %s: %w", lib.SessionTurnEndSubject, err)
	}
	subscribed.Store(true)
	// The round trip goes out behind the SUB, so the server answering it
	// holds the subscription. Not connected yet, the ConnectHandler
	// confirms instead.
	go confirm(nc)

	tick := time.NewTicker(pruneInterval)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-closed:
			return errors.New("the bus connection closed for good")
		case err := <-serveErr:
			return fmt.Errorf("the check API stopped: %w", err)
		case <-tick.C:
			if n := set.Prune(); n > 0 {
				log.Debug("forgot expired session turn ends", "forgot", n, "kept", set.Len())
			}
		}
	}
}
