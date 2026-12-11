// Command authcallout is the NATS auth callout service.
//
// It answers the bus server's authorization requests: a client presents a
// projected Kubernetes ServiceAccount token, this validates it against the
// cluster with a TokenReview, and answers with the account and permission set
// the operator mapped that ServiceAccount to.
//
// It renders under `mode: next` and nowhere else.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/nats-io/nats.go"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	envNATSURL       = "NATS_URL"
	envNATSUser      = "NATS_USER"
	envNATSPassword  = "NATS_PASSWORD"
	envNamespace     = "POD_NAMESPACE"
	envAuthMapName   = "A2A_AUTHMAP_NAME"
	envAuthMapKey    = "A2A_AUTHMAP_KEY"
	envAuthMapShards = "A2A_AUTHMAP_SHARDS"
	envAudience      = "A2A_TOKEN_AUDIENCE"
	envIssuerSeed    = "A2A_ISSUER_SEED"
	envXKeySeed      = "A2A_XKEY_SEED"
	envGrantTTL      = "A2A_GRANT_TTL_SECONDS"
	envStatusAddr    = "A2A_STATUS_ADDR"

	// envReservedPrincipals carries the static nats.conf user names, comma
	// separated, which the operator renders from the list it renders
	// auth_users from. Required: see authcallout.ParseReservedPrincipals.
	envReservedPrincipals = "A2A_RESERVED_PRINCIPALS"

	// envReservedAddressees carries the fixed-name addressees, comma
	// separated, which the operator renders from the constant the bridge's
	// grants name. Required: see authcallout.ParseReservedAddressees.
	envReservedAddressees = "A2A_RESERVED_ADDRESSEES"

	// envTaskSigningKeys carries the task-signing public keys, comma
	// separated, which the operator renders from the task-signing Secret it
	// generates beside the callout keys. Optional: see
	// authcallout.ParseTaskSigningKeys.
	envTaskSigningKeys = "A2A_TASK_SIGNING_PUBLIC_KEYS"

	// envTaskCredentialMaxLifetime is the furthest out a task credential's
	// expiry may be, as a Go duration. #4121's operator will render it with
	// time.Duration.String ("6h0m0s" by default, 60s to 21600s) from the
	// PlatformAgent's spec.harness.tuning.profiles.maxTaskDeadlineSeconds,
	// the same value it will clamp profile deadlines to; this PR's operator
	// doesn't set it. Optional; unset means the callout's 6h default, which
	// matches #4121's. See
	// authcallout.Config.TaskCredentialMaxLifetime.
	envTaskCredentialMaxLifetime = "A2A_TASK_CREDENTIAL_MAX_LIFETIME" // #nosec G101 -- an env var name, not a credential

	defaultAuthMapKey  = "identities.json"
	defaultStatusAddr  = ":8080"
	defaultMapWait     = 60 * time.Second
	statusReadTimeout  = 5 * time.Second
	statusWriteTimeout = 5 * time.Second
	shutdownGrace      = 5 * time.Second

	// natsClientName is what this process calls itself on the bus. It is
	// what `nats server report connections` shows, so it is the string
	// somebody debugging an authorization outage searches for.
	natsClientName = "a2a-auth-callout"

	// reconnectJitter and reconnectJitterTLS are the upper bounds of the
	// random delay added to each reconnect attempt, raised from the client
	// defaults of 100ms and 1s. Both replicas plus every other bus client
	// come back at once after a restart, and the callout is the one that
	// must not arrive inside that burst: while it is disconnected the server
	// authorizes nobody, so it is contending for the connection everything
	// else is waiting on. Same NR-6 reasoning as the callout's own
	// grantTTLJitter, one layer down.
	reconnectJitter    = 500 * time.Millisecond
	reconnectJitterTLS = 2 * time.Second

	// tokenReviewQPS and tokenReviewBurst are the client-go rate limit the
	// TokenReview client runs under, raised from client-go's defaults of 5
	// and 10. The callout decides calloutWorkers (authcallout) connections
	// at once per replica, each one a TokenReview, and a fleet reconnecting
	// together arrives as a burst; at the defaults the limiter itself
	// queued requests past the server's first-ping timer (#4332). Fifty a
	// second is well under what one API server sustains on this endpoint,
	// and a hundred absorbs one reconnecting fleet's burst.
	tokenReviewQPS   = 50
	tokenReviewBurst = 100

	// envPodName is this replica's pod and envPeerSelector the label selector
	// of the callout's own pods: what the worker key check lists
	// (authcallout/calloutpeers.go). The operator renders both.
	envPodName      = "POD_NAME"
	envPeerSelector = "A2A_CALLOUT_PEER_SELECTOR"

	// workerKeyQPS and workerKeyBurst are the rate limit of the worker key
	// check's own client: a pod read and a record read for each connection of
	// a profile pod, a list and a write more when a key is set, and one list
	// of the callout's pods each period. A client of its own, so a pool that
	// reconnects together does not queue behind the token reviews, or they
	// behind it. The allowance is the token reviews': each such connection
	// is one review too.
	workerKeyQPS   = 50
	workerKeyBurst = 100
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	if err := run(log); err != nil {
		log.Error("auth callout exiting", "error", err)
		os.Exit(1)
	}
}

func run(log *slog.Logger) error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	// The install's Tier resources, rendered by the operator (#3659): a
	// profile entry may name any tier the table holds.
	capability.StartTierFile(ctx, os.Getenv, log)

	namespace := os.Getenv(envNamespace)
	if namespace == "" {
		return fmt.Errorf("%s is required", envNamespace)
	}
	authMapName := os.Getenv(envAuthMapName)
	if authMapName == "" {
		return fmt.Errorf("%s is required", envAuthMapName)
	}
	authMapKey := os.Getenv(envAuthMapKey)
	if authMapKey == "" {
		authMapKey = defaultAuthMapKey
	}
	// The shard count. Refused rather than defaulted, like the reserved
	// names below: the operator cuts the map into numbered ConfigMaps and
	// renders the count here beside the Role that names them, so a callout
	// that guessed one would watch one name and serve part of a map whose
	// other parts it cannot see. An image newer than the operator rendering
	// it lands here, which is the safe direction: the rollout stalls on the
	// new pods and the old ones keep serving.
	rawShards, ok := os.LookupEnv(envAuthMapShards)
	if !ok {
		return fmt.Errorf("%s is required; the operator renders it from the number of identity map shards it cut", envAuthMapShards)
	}
	authMapShards, err := strconv.Atoi(strings.TrimSpace(rawShards))
	if err != nil || authMapShards < 1 {
		return fmt.Errorf("%s=%q is not a shard count of one or more", envAuthMapShards, rawShards)
	}
	audience := os.Getenv(envAudience)
	if audience == "" {
		// Refused rather than defaulted. A TokenReview with no audience
		// validates against the API server's own, which every pod's
		// default token carries — so an unset audience would quietly turn
		// every readable token in the cluster into a bus credential.
		return fmt.Errorf("%s is required; see authcallout.NewTokenValidator on why it may not be empty", envAudience)
	}
	issuerSeed := os.Getenv(envIssuerSeed)
	if issuerSeed == "" {
		return fmt.Errorf("%s is required", envIssuerSeed)
	}

	// Refused rather than defaulted, and before anything else starts. A
	// callout with no reserved names would admit a narrowed pod named
	// `gateway` and hand it the gateway's inbox. An image newer than the
	// operator rendering it lands here, which is the safe direction: the
	// rollout stalls on the new pods and the old ones keep serving.
	rawReserved, ok := os.LookupEnv(envReservedPrincipals)
	if !ok {
		return fmt.Errorf("%s is required; the operator renders it from nats.conf's static users", envReservedPrincipals)
	}
	reserved, err := authcallout.ParseReservedPrincipals(rawReserved)
	if err != nil {
		return fmt.Errorf("%s: %w", envReservedPrincipals, err)
	}

	// The same, for the fixed-name addressees: with none reserved, a narrowed
	// pod named `platform` would be handed the bridge's task subjects.
	rawAddressees, ok := os.LookupEnv(envReservedAddressees)
	if !ok {
		return fmt.Errorf("%s is required; the operator renders it from the bridge's addressee", envReservedAddressees)
	}
	reservedAddressees, err := authcallout.ParseReservedAddressees(rawAddressees)
	if err != nil {
		return fmt.Errorf("%s: %w", envReservedAddressees, err)
	}

	// The task-signing public keys. Unset is not a refusal, unlike the two
	// above: without a key no task connection is honoured, which narrows a
	// worker rather than widening anyone. A malformed one is, so a render
	// bug surfaces here rather than as every task connection refused.
	taskKeys, err := authcallout.ParseTaskSigningKeys(os.Getenv(envTaskSigningKeys))
	if err != nil {
		return fmt.Errorf("%s: %w", envTaskSigningKeys, err)
	}

	// The task credential lifetime. Unlike the variables above, a bad value
	// does not stop startup: it refuses every task credential and nothing
	// else (authcallout.Config.TaskCredentialMaxLifetimeInvalid says why),
	// so the error is logged and handed on rather than returned.
	taskMaxLifetime, taskLifetimeErr := authcallout.ParseTaskCredentialMaxLifetime(os.Getenv(envTaskCredentialMaxLifetime))
	if taskLifetimeErr != nil {
		log.Error("the task credential lifetime is unusable; task credentials will be refused", "error", taskLifetimeErr)
	}

	// The worker key check's two settings. Refused rather than defaulted, as
	// the shard count is: an image newer than the operator rendering it stops
	// here, and the rollout does not go on.
	podName := os.Getenv(envPodName)
	if podName == "" {
		return fmt.Errorf("%s is required; the operator renders it from the pod's own name", envPodName)
	}
	peerSelector := os.Getenv(envPeerSelector)
	if peerSelector == "" {
		return fmt.Errorf("%s is required; the operator renders it from the callout Deployment's selector", envPeerSelector)
	}

	restCfg, err := rest.InClusterConfig()
	if err != nil {
		return fmt.Errorf("in-cluster config: %w", err)
	}
	workerKeyClientset, err := kubernetes.NewForConfig(withWorkerKeyLimits(rest.CopyConfig(restCfg)))
	if err != nil {
		return fmt.Errorf("building the worker key check's Kubernetes client: %w", err)
	}
	clientset, err := kubernetes.NewForConfig(withTokenReviewLimits(restCfg))
	if err != nil {
		return fmt.Errorf("building the Kubernetes client: %w", err)
	}
	workerKeyClient, err := authcallout.NewKubeWorkerKeyClient(workerKeyClientset)
	if err != nil {
		return err
	}
	peerLister, err := authcallout.NewKubeCalloutPeerLister(workerKeyClientset, namespace, peerSelector)
	if err != nil {
		return err
	}
	peers, err := authcallout.NewCalloutPeerWatch(peerLister, podName, authcallout.DefaultCalloutPeerListPeriod, nil)
	if err != nil {
		return err
	}
	// One line each time the reason changes for which no worker key is set:
	// it names the pod that is not of this version.
	peers.Log = log
	go peers.Run(ctx)

	store, err := authcallout.NewShardedStore(log, authMapShards)
	if err != nil {
		return fmt.Errorf("%s: %w", envAuthMapShards, err)
	}
	// A map refused because a profile entry names a tier this process hadn't
	// loaded yet is re-judged when the tier table changes (#3659).
	capability.OnTiersChanged(store.Revalidate)
	validator, err := authcallout.NewTokenValidator(clientset, audience)
	if err != nil {
		return err
	}

	grantTTL := time.Duration(0)
	if raw := os.Getenv(envGrantTTL); raw != "" {
		secs, err := strconv.Atoi(raw)
		if err != nil {
			return fmt.Errorf("%s: %w", envGrantTTL, err)
		}
		grantTTL = time.Duration(secs) * time.Second
	}

	svc, err := authcallout.NewService(store, validator, authcallout.Config{
		IssuerSeed:         issuerSeed,
		XKeySeed:           os.Getenv(envXKeySeed),
		GrantTTL:           grantTTL,
		ReservedPrincipals: reserved,
		ReservedAddressees: reservedAddressees,
		TaskSigningKeys:    taskKeys,

		TaskCredentialMaxLifetime:        taskMaxLifetime,
		TaskCredentialMaxLifetimeInvalid: taskLifetimeErr,

		WorkerKeys: &authcallout.WorkerKeys{Client: workerKeyClient, Peers: peers},
	}, log)
	if err != nil {
		return err
	}

	// The status surface comes up first, so a callout that cannot reach the
	// API server fails its readiness probe and is taken out of the Service
	// rather than sitting in it answering nothing.
	statusAddr := os.Getenv(envStatusAddr)
	if statusAddr == "" {
		statusAddr = defaultStatusAddr
	}
	// busConn is set once the connection is up and read by the readiness
	// probe. Nil until then, which is the honest answer: a callout that has
	// not attached to the bus yet answers no authorization request either.
	var busConn atomic.Pointer[nats.Conn]
	busAttached := func() bool {
		nc := busConn.Load()
		return nc != nil && nc.IsConnected()
	}
	statusSrv := &http.Server{
		Addr:              statusAddr,
		Handler:           authcallout.StatusHandlerExpecting(store, busAttached, os.Getenv(authcallout.EnvExpectMapVersion)),
		ReadHeaderTimeout: statusReadTimeout,
		WriteTimeout:      statusWriteTimeout,
	}
	go func() {
		if err := statusSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("status server stopped", "error", err)
		}
	}()
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownGrace)
		defer cancel()
		_ = statusSrv.Shutdown(shutdownCtx)
	}()

	// WatchConfigMapShards returns only when the context ends, so there is
	// no error branch here to log: the informers retry internally and a
	// genuinely broken watch surfaces as the store never becoming ready,
	// which WaitForMap below reports with the reason attached. One by-name
	// watch per shard, <authMapName>-0 through -<authMapShards-1>.
	go func() { _ = store.WatchConfigMapShards(ctx, clientset, namespace, authMapName, authMapKey) }()

	// Serving nothing means refusing everything, so do not subscribe until
	// there is a map to answer from. Subscribing first would mean the window
	// between process start and first sync is one where the callout actively
	// refuses legitimate clients rather than leaving them to retry.
	if err := store.WaitForMap(ctx, defaultMapWait); err != nil {
		return fmt.Errorf("waiting for the identity map: %w", err)
	}

	// Buffered and fired at most once: the deferred Close below also runs the
	// handler, and a shutdown must not look like a failure.
	busClosed := make(chan struct{})
	var closeOnce sync.Once
	nc, err := connectToBus(log, func() { closeOnce.Do(func() { close(busClosed) }) })
	if err != nil {
		return err
	}
	defer nc.Close()

	busConn.Store(nc)

	if _, err := svc.Subscribe(nc); err != nil {
		return err
	}

	// Exit rather than sit here detached. Both halves of that are deliberate.
	//
	// Sitting here was the old behaviour and it is the worst of the options:
	// the process stays up, the pod stays Ready — readiness now says
	// otherwise, but the Deployment still holds a Pod that will never recover
	// — and nothing on the cluster says the bus has stopped authorizing
	// anyone. A component whose whole job is on one connection should not
	// outlive it.
	//
	// And restarting is not merely a way to retry. The connection ends for
	// good on a repeated authorization failure, whose live cause is a rotated
	// callout password; the password is read from the environment at startup,
	// so the new one reaches this process only through a new process. Retrying
	// in place would loop on the old credential forever.
	select {
	case <-ctx.Done():
		log.Info("shutting down")
		return nil
	case <-busClosed:
		return errors.New("the bus connection ended and will not recover in this process; " +
			"restarting to re-read the callout credential")
	}
}

// withTokenReviewLimits sets the client-go rate limit the TokenReview client
// runs under; see tokenReviewQPS. The same client serves the identity-map
// informer, whose traffic is a watch and does not count against it.
func withTokenReviewLimits(cfg *rest.Config) *rest.Config {
	cfg.QPS = tokenReviewQPS
	cfg.Burst = tokenReviewBurst
	return cfg
}

// withWorkerKeyLimits sets the rate limit of the worker key check's client;
// see workerKeyQPS.
func withWorkerKeyLimits(cfg *rest.Config) *rest.Config {
	cfg.QPS = workerKeyQPS
	cfg.Burst = workerKeyBurst
	return cfg
}

// connectToBus dials as the callout's own statically-authenticated user. It
// cannot authenticate through itself, so nats.conf's auth_users exempts it.
//
// onClosed fires if the connection ends for good. MaxReconnects(-1) does not
// make that unreachable: nats.go aborts its own reconnect loop when the same
// server answers with the same authorization error twice running
// (processAuthError, nats.go v1.53.1), which is exactly what a rotated
// callout password looks like — and the password is read from the environment
// at startup, so no amount of retrying in this process would pick up the new
// one. See run for what the callout does about it.
func connectToBus(log *slog.Logger, onClosed func()) (*nats.Conn, error) {
	url := os.Getenv(envNATSURL)
	if url == "" {
		return nil, fmt.Errorf("%s is required", envNATSURL)
	}
	user, password := os.Getenv(envNATSUser), os.Getenv(envNATSPassword)
	if user == "" || password == "" {
		return nil, fmt.Errorf("%s and %s are required", envNATSUser, envNATSPassword)
	}

	nc, err := nats.Connect(url, append(lib.TLSOptions(),
		nats.UserInfo(user, password),
		nats.Name(natsClientName),
		// The callout must survive a bus restart, and it is the component
		// where failing to is worst: while it is disconnected the server
		// authorizes nobody. Retry forever rather than exiting, and jitter
		// the attempts so two replicas plus every other client do not
		// arrive together (NR-6).
		nats.RetryOnFailedConnect(true),
		nats.MaxReconnects(-1),
		nats.ReconnectJitter(reconnectJitter, reconnectJitterTLS),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			log.Warn("disconnected from the bus; no new connection can be authorized until this recovers", "error", err)
		}),
		nats.ReconnectHandler(func(c *nats.Conn) {
			log.Info("reconnected to the bus", "url", c.ConnectedUrl())
		}),
		nats.ClosedHandler(func(_ *nats.Conn) {
			log.Error("bus connection closed for good; the callout can no longer authorize anything")
			onClosed()
		}),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			log.Error("bus error", "error", err)
		}),
	)...)
	if err != nil {
		return nil, fmt.Errorf("connecting to the bus: %w", err)
	}
	return nc, nil
}
