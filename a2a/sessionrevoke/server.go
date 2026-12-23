package sessionrevoke

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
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
// container carries no A2A_BUS_USER, or one that is not a subject token. The
// callout chooses this program's principal by its ServiceAccount token, never
// by a name it sends, so the name only sets the inbox prefix
// (lib.KSATokenNATSOptions), and nothing on this identity uses its inbox: it
// makes no request (TestTheBrokerIdentityMakesNoInboxRequest). It is the
// operator's broker identity's user (a2aBrokerBusUser, brokerBusIdentity).
const BusUser = "broker"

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
	// Kind is set on the task check's ok answer alone, so a caller can tell
	// it from the answer of a process that predates kind=task, which answers
	// every check as a session one. The session answer carries none.
	Kind string `json:"kind,omitempty"`
}

// The check API's kinds: the session check, the default when the query names
// none, and the task check.
const (
	KindSession = "session"
	KindTask    = "task"
)

// Handler serves the check API on set, the session set, with no task set:
// a task check is refused (HandlerFor).
func Handler(set *Set) http.Handler { return HandlerFor(set, nil) }

// HandlerFor serves the check API on session, the session turn ends, and
// task, the task credential ends, either of which may be nil:
//
//	GET /check?jti=<jti>&iat=<unix seconds>            the session check: 200 {"ok":true}, or 403 {"ok":false,"reason":...}
//	GET /check?kind=task&jti=<jti>&iat=<unix seconds>  the task check: 200 {"ok":true,"kind":"task"}, or 403 as above
//	GET /healthz                                       200 while subscribed, 503 otherwise
//
// kind=session is the session check too. Any other kind, or kind given more
// than once, is 400; so is a malformed query. Any other method is 405. Each
// refusal carries ok false. A check of a nil set is 403, as a check with
// nothing listening on the socket is refused; /healthz reads the first set
// that is not nil.
func HandlerFor(session, task *Set) http.Handler { return HandlerForWithRelay(session, task, nil) }

// HandlerWithRelay is Handler plus the schedule tool's relay on
// POST /schedule (relay.go). A nil relay answers 503 there.
func HandlerWithRelay(set *Set, relay *ScheduleRelay) http.Handler {
	return HandlerForWithRelay(set, nil, relay)
}

// HandlerForWithRelay is HandlerFor plus the schedule relay, as
// HandlerWithRelay is Handler plus it.
func HandlerForWithRelay(session, task *Set, relay *ScheduleRelay) http.Handler {
	set := session
	mux := http.NewServeMux()
	mux.HandleFunc("/schedule", scheduleHandler(relay))
	mux.HandleFunc("/check", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			answer(w, http.StatusMethodNotAllowed, false, "GET only")
			return
		}
		// A pair ParseQuery can't read is dropped, and a dropped kind
		// would read as the session check: a malformed query is refused.
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			answer(w, http.StatusBadRequest, false, "malformed query")
			return
		}
		check, isTask := set, false
		switch kinds := q["kind"]; {
		case len(kinds) == 0 || (len(kinds) == 1 && kinds[0] == KindSession):
		case len(kinds) == 1 && kinds[0] == KindTask:
			check, isTask = task, true
		default:
			answer(w, http.StatusBadRequest, false, "kind, if given, is session or task")
			return
		}
		jti := q.Get("jti")
		iat, err := strconv.ParseInt(q.Get("iat"), 10, 64)
		if jti == "" || err != nil || iat <= 0 {
			answer(w, http.StatusBadRequest, false, "jti and a positive integer iat are required")
			return
		}
		if check == nil {
			answer(w, http.StatusForbidden, false, "not served by this revocation process")
			return
		}
		if ok, reason := check.Check(jti, iat); !ok {
			answer(w, http.StatusForbidden, false, reason)
			return
		}
		if isTask {
			writeAnswer(w, http.StatusOK, checkAnswer{OK: true, Kind: KindTask})
			return
		}
		answer(w, http.StatusOK, true, "")
	})
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			answer(w, http.StatusMethodNotAllowed, false, "GET only")
			return
		}
		health := set
		if health == nil {
			health = task
		}
		if health == nil {
			answer(w, http.StatusServiceUnavailable, false, "not subscribed")
			return
		}
		if ok, _ := health.Connected(); !ok {
			answer(w, http.StatusServiceUnavailable, false, "not subscribed to "+health.kind.ends)
			return
		}
		answer(w, http.StatusOK, true, "")
	})
	return mux
}

func answer(w http.ResponseWriter, status int, ok bool, reason string) {
	writeAnswer(w, status, checkAnswer{OK: ok, Reason: reason})
}

func writeAnswer(w http.ResponseWriter, status int, a checkAnswer) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(a)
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
	// SkipSession leaves out the session turn ends: no subscription, and
	// the session check is refused, as with no process at all. SkipTask
	// leaves out the task credential ends the same way. Not both.
	SkipSession, SkipTask bool
}

// subscriptions maps each subscription to the set it feeds, so a
// slow-consumer drop gaps that set alone.
type subscriptions struct {
	mu    sync.Mutex
	bySub map[*nats.Subscription]*Set
	all   []*Set
}

func (s *subscriptions) add(sub *nats.Subscription, set *Set) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.bySub == nil {
		s.bySub = map[*nats.Subscription]*Set{}
	}
	s.bySub[sub] = set
}

// dropped gaps the set sub feeds, or every set when sub is not one of
// them (nil, or not yet recorded).
func (s *subscriptions) dropped(sub *nats.Subscription) {
	s.mu.Lock()
	set := s.bySub[sub]
	s.mu.Unlock()
	if set != nil {
		set.Gap()
		return
	}
	for _, set := range s.all {
		set.Gap()
	}
}

// readHeaderTimeout bounds how long the check API waits for a request's
// headers on its socket.
const readHeaderTimeout = 2 * time.Second

// disconnected marks every set's subscription down.
func disconnected(sets []*Set) {
	for _, s := range sets {
		s.Disconnected()
	}
}

// Run subscribes to session turn ends and task credential ends and serves
// the check API until ctx ends or the bus connection closes for good. Each
// set starts not
// connected, so every check is refused until the subscription is confirmed
// and the first heartbeat on that set's subject has arrived: the gateway's
// for the session check, the dispatcher's for the task check.
func Run(ctx context.Context, cfg Config) error {
	log := cfg.Log
	if log == nil {
		log = slog.Default()
	}
	if cfg.SkipSession && cfg.SkipTask {
		return errors.New("neither session turn ends nor task credential ends are on")
	}
	var set, taskSet *Set
	var sets []*Set
	if !cfg.SkipSession {
		set = NewSet(cfg.MaxLifetime, cfg.Now)
		sets = append(sets, set)
	}
	if !cfg.SkipTask {
		taskSet = NewTaskSet(cfg.MaxLifetime, cfg.Now)
		sets = append(sets, taskSet)
	}
	subs := &subscriptions{all: sets}
	log.Info("session revocations starting", "socket", cfg.Socket, "cap", sets[0].Cap(), "maxLifetime", sets[0].maxLifetime,
		"session", set != nil, "task", taskSet != nil)

	l, err := ListenSocket(cfg.Socket)
	if err != nil {
		return fmt.Errorf("listen on %s: %w", cfg.Socket, err)
	}
	// The schedule relay's own connection: the broker's identity again, but
	// not the turn-end consumer's connection, so an answer to an ask never
	// shares its inbox or its subscriptions.
	var relayConn atomic.Pointer[nats.Conn]
	relay := NewScheduleRelay(relayConn.Load, 0)
	srv := &http.Server{Handler: HandlerForWithRelay(set, taskSet, relay), ReadHeaderTimeout: readHeaderTimeout}
	serveErr := make(chan error, 1)
	go func() { serveErr <- srv.Serve(l) }()
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		_ = srv.Shutdown(sctx)
		_ = os.Remove(cfg.Socket)
	}()

	refused := refusedCredentials(cfg)
	closed := make(chan struct{})
	// subscribed is set once Subscribe has returned: a confirmation before
	// then would vouch for a subscription the server may not hold yet.
	var subscribed atomic.Bool
	confirm := func(nc *nats.Conn) {
		if !subscribed.Load() {
			return
		}
		epochs := make([]uint64, len(sets))
		for i, s := range sets {
			epochs[i] = s.Epoch()
		}
		if err := nc.FlushTimeout(confirmTimeout); err != nil {
			log.Warn("the subscription is not confirmed; "+refused+" stay refused", "err", err)
			return
		}
		for i, s := range sets {
			if s.Confirm(epochs[i]) {
				_, since := s.Connected()
				log.Info("subscribed to "+s.kind.ends+"; credentials issued before now are refused", "since", since)
			}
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
			disconnected(sets)
			log.Warn("disconnected from the bus; "+refused+" are refused until the subscription is confirmed again", "err", err)
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			// A reconnect without a disconnect callback still starts a
			// new epoch: nothing heard before it counts.
			disconnected(sets)
			go confirm(nc)
		}),
		nats.ClosedHandler(func(_ *nats.Conn) {
			disconnected(sets)
			close(closed)
		}),
		nats.ErrorHandler(func(_ *nats.Conn, sub *nats.Subscription, err error) {
			if errors.Is(err, nats.ErrSlowConsumer) {
				subs.dropped(sub)
				subject := ""
				if sub != nil {
					subject = sub.Subject
				}
				log.Error("records were dropped; credentials issued before now are refused", "subject", subject, "err", err)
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
	// The relay speaks as the broker identity, which this process holds only
	// with the session set; a task reader alone answers the tool as not
	// available, as it did when the process didn't run without the session set.
	if set != nil {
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
	}
	if set != nil {
		sub, err := nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) {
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
		})
		if err != nil {
			return fmt.Errorf("subscribe to %s: %w", lib.SessionTurnEndSubject, err)
		}
		subs.add(sub, set)
	}
	if taskSet != nil {
		sub, err := nc.Subscribe(lib.TaskCredentialEndSubject, func(m *nats.Msg) {
			rec, err := lib.ParseTaskCredentialEndRecord(m.Data)
			if err != nil {
				taskSet.Gap()
				log.Error("a task credential end did not parse; task credentials issued before now are refused", "err", err)
				return
			}
			if hb := rec.Heartbeat; hb != nil {
				if taskSet.HeartbeatTask(*hb) {
					log.Warn("the dispatcher's heartbeat resumed after a silence or came from another publisher; task credentials issued before now are refused",
						"source", hb.Source, "term", hb.Term)
				}
				return
			}
			if err := taskSet.AddTaskEnd(*rec.End); err != nil {
				log.Error("task credential end not kept", "jti", rec.End.JTI, "err", err)
			}
		})
		if err != nil {
			return fmt.Errorf("subscribe to %s: %w", lib.TaskCredentialEndSubject, err)
		}
		subs.add(sub, taskSet)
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
			for _, s := range sets {
				if n := s.Prune(); n > 0 {
					log.Debug("forgot expired "+s.kind.ends, "forgot", n, "kept", s.Len())
				}
			}
		}
	}
}

// refusedCredentials names the credentials a gap refuses in a process
// running cfg's halves, for its log lines.
func refusedCredentials(cfg Config) string {
	switch {
	case cfg.SkipTask:
		return "session credentials"
	case cfg.SkipSession:
		return "task credentials"
	}
	return "session and task credentials"
}
