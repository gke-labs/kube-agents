// The profile dispatcher (#3655): the only fetcher and holder of profile
// submissions. The work is in a2a/dispatch; this program watches its config
// and its worker pools through the API, connects as the `dispatcher` bus
// identity and runs it. PR 2 of #3655 renders its Deployment, identity,
// grants, Role and the dispatch ConfigMap.
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"
	"golang.org/x/net/netutil"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/dispatch"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// natsUser is the principal this program authenticates as and its inbox
// owner: the contract's static identity-map entry, whose grants include
// _INBOX.dispatcher.>.
const natsUser = "dispatcher"

const (
	// envNamespace is the dispatcher's own namespace, where its ConfigMap is.
	envNamespace = "POD_NAMESPACE"
	// envPodName is the dispatcher's pod name, when the Deployment renders
	// it; the host name stands in otherwise.
	envPodName = "POD_NAME"
	// envConfigMap names the dispatch ConfigMap (<agent>-a2a-dispatch) the
	// operator renders.
	envConfigMap = "DISPATCH_CONFIGMAP"
	// envTaskSigningSeedFile is the path of the task-signing seed (#3889,
	// a2a/taskcred; a cluster seed, SC...) the dispatcher mints each
	// confirmed task's credentials with. Unset, confirms carry none.
	envTaskSigningSeedFile = "A2A_TASK_SIGNING_SEED_FILE"
	// envTaskCredentialMaxLifetime caps those credentials' expiry: the
	// callout's setting of the same name, parsed by the callout's parser so
	// the two never disagree on what a value means.
	envTaskCredentialMaxLifetime = "A2A_TASK_CREDENTIAL_MAX_LIFETIME" // #nosec G101 -- an env var name, not a credential
	// envBucketedGrants is set to "true" by the operator when it renders the
	// dispatcher's identity-map entry narrowed on "dispatcher" (#5381): the
	// callout then grants the per-profile subjects only on bucket
	// connections, and this process opens lib.DispatcherBuckets of them
	// beside its control connection. Only the exact string turns it on here;
	// the operator renders exactly "true" or "false" (it reads anything but
	// "false" as on).
	envBucketedGrants = "A2A_DISPATCHER_BUCKETED_GRANTS"

	// configWait bounds the wait for the first config at startup: past it
	// the process exits and the kubelet's restart says so.
	configWait = 2 * time.Minute
	// namespaceCheckInterval paces the check that the profile namespace the
	// pool watches is still the config's.
	namespaceCheckInterval = 10 * time.Second

	// statusAddr serves /readyz and /healthz: the container port the
	// Deployment names "status" and probes.
	statusAddr    = ":8080"
	statusTimeout = 5 * time.Second

	// envMetricsPort is the metrics-only listener's port, which the operator
	// renders from the constant that also declares the container port
	// (a2aDispatcherMetricsPort in platformagent_a2a_dispatcher.go). Unset
	// means no listener, which is what an older operator gets. The listener
	// serves the task counter and duration (dispatch/metrics.go) on
	// metricsPath and nothing else.
	envMetricsPort = "A2A_DISPATCHER_METRICS_PORT"
	metricsPath    = "/metrics"
	// metricsPortMin and metricsPortMax bound the port: unprivileged, so the
	// non-root container can bind it.
	metricsPortMin = 1024
	metricsPortMax = 65535
	// metricsMaxConnections caps the listener's open connections, as the
	// gateway's metrics listener does; a scrape holds one.
	metricsMaxConnections = 16
	// metricsTimeout bounds each scrape's read and write, and
	// metricsIdleTimeout closes a kept-alive connection between scrapes.
	metricsTimeout     = 10 * time.Second
	metricsIdleTimeout = 10 * time.Second

	clientName = "a2a-dispatcher"
)

// busVerifier is the dispatcher's verifier: capability.Client's
// CheckProfileRunClaims (profile.run, #3734), asked as natsUser on the bus
// client's current connection. A capability.Client is bound to one
// connection, and the dispatcher replaces its connection when its grants
// change (lib.Client.Reconnect), so one is built per check: it is only the
// connection and a subject, and the check's reply subscription ends with
// the check. A verifier nobody answers (or no connection at all) is
// dispatch.ErrVerifierUnreachable, which holds the submission; any other
// error is a refusal.
type busVerifier struct {
	conn func() *nats.Conn
	log  *slog.Logger
}

func (v busVerifier) CheckProfileRun(ctx context.Context, ref capability.Ref, profile string, tier capability.Tier, target capability.Scope, trigger *capability.Trigger, childScript string, claims capability.RunClaims) (capability.Response, error) {
	nc := v.conn()
	if nc == nil {
		return capability.Response{}, fmt.Errorf("%w: the dispatcher is not connected to the bus", dispatch.ErrVerifierUnreachable)
	}
	c, err := capability.NewClient(nc, natsUser)
	if err != nil {
		return capability.Response{}, err
	}
	c.Log = v.log
	answer, err := c.CheckProfileRunScript(ctx, ref, profile, tier, target, trigger, childScript, claims)
	if capability.IsUnreachable(err) {
		return capability.Response{}, fmt.Errorf("%w: %w", dispatch.ErrVerifierUnreachable, err)
	}
	return answer, err
}

// errProfileNamespaceMoved ends the process when the config's profile
// namespace changes under the pool's watch, so the restart re-watches it.
var errProfileNamespaceMoved = errors.New("the profile namespace changed; restarting to watch the new one")

func main() { os.Exit(run(os.Getenv)) }

func run(getenv func(string) string) int {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	slog.SetDefault(log)
	settings, err := readSettings(getenv)
	if err != nil {
		log.Error("config", "err", err)
		return 2
	}
	settings.taskKey, settings.taskMaxLifetime, err = taskSigning(getenv, log)
	if err != nil {
		log.Error("task signing: refusing to start", "err", err)
		return 2
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	// Task spans (spans.Setup): off unless the operator named a collector. A
	// failure to start the exporter leaves the binary running without them.
	if shutdownSpans, err := spans.Setup(ctx); err != nil {
		log.Warn("task spans: the exporter did not start; spans are off", "err", err)
	} else {
		defer spans.Flush(shutdownSpans, log)
	}

	restCfg, err := rest.InClusterConfig()
	if err != nil {
		log.Error("in-cluster config", "err", err)
		return 1
	}
	kube, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		log.Error("kubernetes client", "err", err)
		return 1
	}
	if err := serve(ctx, log, settings, kube); err != nil {
		log.Error("dispatcher stopped", "err", err)
		return 1
	}
	log.Info("stopped")
	return 0
}

// settings is what the environment gives the process.
type settings struct {
	natsURL, namespace, configMap string
	auth                          []nats.Option
	// taskKey is the task-signing key, nil without one; taskMaxLifetime
	// caps the credentials it signs (zero is the callout's default).
	taskKey         nkeys.KeyPair
	taskMaxLifetime time.Duration
	// bucketAuth is each bucket connection's credentials, in bucket order,
	// when the grants are bucketed; nil when every grant rides the one
	// connection.
	bucketAuth [][]nats.Option
	// metricsPort is the metrics listener's port, 0 for no listener.
	metricsPort int
	// podName is POD_NAME, the source of the task credential end
	// heartbeat; empty is the host name.
	podName string
}

// taskSigning loads the task-signing key from envTaskSigningSeedFile and the
// credential lifetime cap. Unset, there is no key: a warning says so, once,
// and the dispatcher's confirms carry no task credentials, so a profile
// worker runs none of its tasks. Set, the file must hold a task-signing
// seed: one that can't be read or isn't one is an error, and the process
// refuses to start rather than run minting nothing. An unusable lifetime is
// an error too. Neither the seed nor any token is ever logged.
func taskSigning(getenv func(string) string, log *slog.Logger) (nkeys.KeyPair, time.Duration, error) {
	maxLifetime, err := authcallout.ParseTaskCredentialMaxLifetime(getenv(envTaskCredentialMaxLifetime))
	if err != nil {
		return nil, 0, err
	}
	path := strings.TrimSpace(getenv(envTaskSigningSeedFile))
	if path == "" {
		log.Warn("running without a task-signing key ("+envTaskSigningSeedFile+" is unset): confirms will carry no task credentials, so profile workers will run no task",
			"env", envTaskSigningSeedFile)
		return nil, maxLifetime, nil
	}
	seed, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return nil, 0, fmt.Errorf("%s: read the task-signing seed: %w", envTaskSigningSeedFile, err)
	}
	// The key pair keeps its own copy: the bytes read are zeroed on every
	// way out, so the seed doesn't linger in this buffer.
	defer clear(seed)
	kp, err := taskcred.ParseSigningKey(bytes.TrimSpace(seed))
	if err != nil {
		return nil, 0, fmt.Errorf("%s=%s: %w", envTaskSigningSeedFile, path, err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		return nil, 0, fmt.Errorf("%s: the task-signing key: %w", envTaskSigningSeedFile, err)
	}
	log.Info("task-signing key loaded; confirms carry task credentials", "publicKey", pub)
	return kp, maxLifetime, nil
}

func readSettings(getenv func(string) string) (settings, error) {
	s := settings{natsURL: getenv("NATS_URL"), namespace: getenv(envNamespace), configMap: getenv(envConfigMap),
		podName: strings.TrimSpace(getenv(envPodName))}
	switch {
	case s.natsURL == "":
		return s, errors.New("NATS_URL is required")
	case s.namespace == "":
		return s, fmt.Errorf("%s is required", envNamespace)
	case s.configMap == "":
		return s, fmt.Errorf("%s is required", envConfigMap)
	}
	port, err := metricsPort(getenv(envMetricsPort))
	if err != nil {
		return s, err
	}
	s.metricsPort = port
	auth, err := authOptions(getenv)
	if err != nil {
		return s, fmt.Errorf("bus credentials: %w", err)
	}
	s.auth = auth
	if strings.TrimSpace(getenv(envBucketedGrants)) == "true" {
		if getenv("NATS_USER") != "" {
			return s, fmt.Errorf("%s needs the bus token: a static NATS_USER has no callout to split its grants", envBucketedGrants)
		}
		tokenFile := getenv(lib.EnvBusTokenFile)
		if tokenFile == "" {
			tokenFile = lib.BusTokenPath
		}
		for b := 0; b < lib.DispatcherBuckets; b++ {
			opts, err := lib.DispatcherBucketNATSOptions(tokenFile, natsUser, b)
			if err != nil {
				return s, fmt.Errorf("bus credentials for bucket %d: %w", b, err)
			}
			s.bucketAuth = append(s.bucketAuth, opts)
		}
	}
	return s, nil
}

// serve watches the config, waits for the first one, watches the worker
// pools in its profile namespace, then dispatches until ctx ends.
func serve(ctx context.Context, log *slog.Logger, s settings, kube kubernetes.Interface) error {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	store := dispatch.NewConfigStore(log)
	// The status server comes up before the config wait, which can take up
	// to configWait: a /healthz that isn't answering yet fails liveness at
	// 10s x 6 whatever the reason. /readyz stays false until the rest is up.
	pr := &probes{configLoaded: store.Ready}
	srv := serveStatus(log, pr)
	defer func() {
		sctx, scancel := context.WithTimeout(context.Background(), statusTimeout)
		defer scancel()
		_ = srv.Shutdown(sctx)
	}()
	go func() { _ = store.WatchConfigMap(ctx, kube, s.namespace, s.configMap, lib.DispatchConfigKey) }()
	if err := store.WaitForConfig(ctx, configWait); err != nil {
		return stopped(ctx, err)
	}
	profileNS := store.Config().ProfileNamespace
	pool := dispatch.NewPodPool(ctx, kube, profileNS, log)
	go pool.Run(ctx)
	go watchProfileNamespace(ctx, cancel, store, profileNS)

	client, err := connectWithRetry(ctx, log, dialBackoff, func(ctx context.Context) (*lib.Client, error) {
		return lib.Connect(ctx, s.natsURL, lib.WithName(clientName), lib.WithLogger(log),
			lib.WithAgreementPolicy(lib.AgreementPolicy{Submitter: dispatch.DefaultSubmitter}),
			lib.WithNATSOptions(s.auth...))
	})
	if err != nil {
		return stopped(ctx, fmt.Errorf("bus connect: %w", err))
	}
	defer client.Close()
	buckets, err := connectBuckets(ctx, log, s)
	for _, b := range buckets {
		defer b.Close()
	}
	if err != nil {
		return stopped(ctx, fmt.Errorf("bus connect: %w", err))
	}
	// Ready needs every connection: a bucket that's down holds back its
	// profiles' durables, stops and terminals.
	pr.setBus(func() bool {
		if !client.Conn().IsConnected() {
			return false
		}
		for _, b := range buckets {
			if !b.Conn().IsConnected() {
				return false
			}
		}
		return true
	})
	cfg := dispatch.DefaultConfig()
	cfg.TaskSigningKey, cfg.TaskCredentialMaxLifetime = s.taskKey, s.taskMaxLifetime
	cfg.PodName = s.podName
	d, err := dispatch.New(cfg, client, store, pool, busVerifier{conn: client.Conn, log: log}, log)
	if err != nil {
		return err
	}
	if buckets != nil {
		if err := d.UseBuckets(buckets); err != nil {
			return err
		}
		log.Info("bucketed grants: per-profile subjects ride the bucket connections", "buckets", len(buckets))
	}
	// Job mode for the unattended tier. It runs only for a profile with a
	// Job template in the config, which the operator renders (with this
	// dispatcher's Jobs Role) only where the chart installed the Job
	// admission policy; other profiles' unattended tasks have no worker (the
	// operator builds warm pools for the read tier only).
	d.UseJobs(dispatch.NewKubeJobs(kube, store.Config))
	if s.metricsPort != 0 {
		// A listener that can't bind costs the counters, never the
		// dispatching, as the gateway's metrics listener never stops the
		// gateway: logged, and the scrape alert sees the job down.
		msrv, err := serveMetrics(log, s.metricsPort, d.Metrics().Handler())
		if err != nil {
			log.Error("metrics listener not started; dispatching without it", "err", err)
		} else {
			defer func() {
				sctx, scancel := context.WithTimeout(context.Background(), statusTimeout)
				defer scancel()
				_ = msrv.Shutdown(sctx)
			}()
		}
	}
	pr.setDispatcher(d.Ready)
	log.Info("dispatching", "configmap", s.configMap, "profileNamespace", profileNS)
	if err := d.Run(ctx); err != nil {
		return err
	}
	if cause := context.Cause(ctx); errors.Is(cause, errProfileNamespaceMoved) {
		return cause
	}
	return nil
}

// connectBuckets opens the bucket connections when the grants are bucketed,
// in bucket order, each named for its bucket; nil, nil when they aren't. On
// an error it returns the ones it opened, for the caller to close.
//
// Each connection's first dial retries in the background
// (RetryOnFailedConnect, first dial only) instead of being waited for here: a bucket the callout refuses (its mint over the
// reply cap, a bad entry) must stop only that bucket's profiles, as it does at
// runtime, not hold the whole process before Run. Ready still needs every
// connection up, so a bucket that never connects is visible, not silent.
func connectBuckets(ctx context.Context, log *slog.Logger, s settings) ([]*lib.Client, error) {
	if s.bucketAuth == nil {
		return nil, nil
	}
	var out []*lib.Client
	for b, auth := range s.bucketAuth {
		c, err := lib.Connect(ctx, s.natsURL, lib.WithName(fmt.Sprintf("%s-b%d", clientName, b)), lib.WithLogger(log),
			lib.WithAgreementPolicy(lib.AgreementPolicy{Submitter: dispatch.DefaultSubmitter}),
			lib.WithNATSOptions(auth...),
			// The first dial only: a later rebuild keeps lib's own backoff
			// and sees a failed dial as the failure it is.
			lib.WithFirstDialNATSOptions(nats.RetryOnFailedConnect(true)))
		if err != nil {
			return out, fmt.Errorf("bucket %d: %w", b, err)
		}
		out = append(out, c)
	}
	return out, nil
}

// stopped is err from a wait before dispatching starts (the config, the
// first connect), or nil if the wait ended on a stop: a SIGTERM there ends
// the process as cleanly as one while dispatching, where Run returns nil. A
// moved profile namespace cancels the same context and stays the error it
// is.
func stopped(ctx context.Context, err error) error {
	if !errors.Is(err, context.Canceled) {
		return err
	}
	if cause := context.Cause(ctx); errors.Is(cause, errProfileNamespaceMoved) {
		return cause
	}
	return nil
}

func watchProfileNamespace(ctx context.Context, cancel context.CancelCauseFunc, src dispatch.Source, watched string) {
	t := time.NewTicker(namespaceCheckInterval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if ns := src.Config().ProfileNamespace; ns != watched {
				cancel(errProfileNamespaceMoved)
				return
			}
		}
	}
}

// authOptions is the projected-token identity the deployment uses, or a
// static user for a run by hand against a bus with no callout. The token
// path is the verifier's: lib.KSATokenNATSOptions (what lib.WithKSAToken
// wraps), read here so a missing token fails before the config wait. The
// bus CA (NATS_CA_FILE) is lib.Connect's, through lib.TLSOptions.
func authOptions(getenv func(string) string) ([]nats.Option, error) {
	if user := getenv("NATS_USER"); user != "" {
		return []nats.Option{nats.UserInfo(user, getenv("NATS_PASSWORD")), nats.CustomInboxPrefix("_INBOX." + user)}, nil
	}
	tokenFile := getenv(lib.EnvBusTokenFile)
	if tokenFile == "" {
		tokenFile = lib.BusTokenPath
	}
	return lib.KSATokenNATSOptions(tokenFile, natsUser)
}

// probes is the status server's view of the process. Ready means the
// dispatch config is loaded, the bus is connected, and the dispatcher is
// serving with every derived durable bound (dispatch.Dispatcher.Ready). The
// bus and the dispatcher arrive after the config, so until each is set it
// reads as not ready.
type probes struct {
	configLoaded func() bool

	mu        sync.Mutex
	connected func() bool
	serving   func() (bool, string)
}

func (p *probes) setBus(connected func() bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.connected = connected
}

func (p *probes) setDispatcher(serving func() (bool, string)) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.serving = serving
}

func (p *probes) ready() (bool, string) {
	if !p.configLoaded() {
		return false, "the dispatch config is not loaded yet"
	}
	p.mu.Lock()
	connected, serving := p.connected, p.serving
	p.mu.Unlock()
	if connected == nil || !connected() {
		return false, "not connected to the bus"
	}
	if serving == nil {
		return false, "the dispatcher is not running yet"
	}
	return serving()
}

// mux routes the two probes. /healthz is unconditional: a bus disconnect
// or a durable the operator hasn't made yet must not get a dispatcher that
// is about to recover killed, and holding tasks across a restart costs a
// restart grace.
func (p *probes) mux() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		if ok, why := p.ready(); !ok {
			http.Error(w, why, http.StatusServiceUnavailable)
			return
		}
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("ok"))
	})
	return mux
}

// metricsPort reads envMetricsPort's value: 0 when unset, else a port in
// metricsPortMin-metricsPortMax.
func metricsPort(value string) (int, error) {
	value = strings.TrimSpace(value)
	if value == "" {
		return 0, nil
	}
	port, err := strconv.Atoi(value)
	if err != nil || port < metricsPortMin || port > metricsPortMax {
		return 0, fmt.Errorf("%s=%q is not a port in %d-%d", envMetricsPort, value, metricsPortMin, metricsPortMax)
	}
	return port, nil
}

// serveMetrics serves handler on metricsPath at port, on every interface:
// its caller, the collector, is on the pod network (the operator's fence
// admits it alone). Every other path is 404, and every method but GET (and
// HEAD) 405. A port that can't be bound is an error to the caller, which
// logs it and dispatches on.
func serveMetrics(log *slog.Logger, port int, handler http.Handler) (*http.Server, error) {
	ln, err := net.Listen("tcp", fmt.Sprintf(":%d", port))
	if err != nil {
		return nil, fmt.Errorf("metrics listener: %w", err)
	}
	ln = netutil.LimitListener(ln, metricsMaxConnections)
	mux := http.NewServeMux()
	mux.Handle(http.MethodGet+" "+metricsPath, handler)
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: metricsTimeout, ReadTimeout: metricsTimeout,
		WriteTimeout: metricsTimeout, IdleTimeout: metricsIdleTimeout}
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("metrics listener", "err", err)
		}
	}()
	log.Info("metrics listening", "address", ln.Addr().String(), "path", metricsPath)
	return srv, nil
}

func serveStatus(log *slog.Logger, p *probes) *http.Server {
	srv := &http.Server{Addr: statusAddr, Handler: p.mux(), ReadHeaderTimeout: statusTimeout}
	go func() {
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("status listener", "err", err)
		}
	}()
	return srv
}

const (
	// dialBackoff is the wait after the first failed bus connect, doubled
	// up to maxDialBackoff: the bus is often still rolling when the
	// dispatcher starts in the same operator pass, and exiting on it would
	// cost a CrashLoopBackOff whose delay grows with each restart.
	dialBackoff    = time.Second
	maxDialBackoff = 30 * time.Second
)

// connectWithRetry calls dial until it succeeds, the bus refuses the
// certificate (connectRefused, which no retry fixes), or ctx is done,
// logging each failure with the wait before the next attempt.
func connectWithRetry[C any](ctx context.Context, log *slog.Logger, backoff time.Duration, dial func(context.Context) (C, error)) (C, error) {
	for {
		c, err := dial(ctx)
		if err == nil {
			return c, nil
		}
		if connectRefused(err) {
			var zero C
			return zero, fmt.Errorf("the bus refused the connection (check the bus CA): %w", err)
		}
		msg := "the bus is not reachable yet; retrying"
		if authorizationViolation(err) {
			msg = "the bus refused the connection: a bad bus token, or the auth callout not answering yet; retrying"
		}
		log.Warn(msg, "in", backoff, "err", err)
		select {
		case <-ctx.Done():
			var zero C
			return zero, ctx.Err()
		case <-time.After(backoff):
		}
		backoff = min(2*backoff, maxDialBackoff)
	}
}

// connectRefused reports a connect failure no retry fixes: an untrusted
// certificate. An authorization violation is not one: the bus gives the
// same text for a refused token as for an auth callout that is down, not
// yet subscribed, or still filling its identity map, and those pass.
func connectRefused(err error) bool {
	var unknownCA x509.UnknownAuthorityError
	var wrongName x509.HostnameError
	var unverified *tls.CertificateVerificationError
	return errors.As(err, &unknownCA) || errors.As(err, &wrongName) || errors.As(err, &unverified)
}

// authorizationViolation reports the bus's refusal at connect, whatever its
// cause.
func authorizationViolation(err error) bool {
	return errors.Is(err, nats.ErrAuthorization) ||
		strings.Contains(strings.ToLower(err.Error()), "authorization violation")
}
