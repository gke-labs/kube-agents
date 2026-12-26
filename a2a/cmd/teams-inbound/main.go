// Command teams-inbound is the Microsoft Teams inbound receiver: the address
// Bot Framework delivers Teams messages to. It verifies Microsoft's signed
// token on each request, pins the tenant, and hands the activity to the
// credential broker's Teams queue. It holds no credential of the install's
// own. Under socket delivery it listens on no public address and reads the
// activities from connections it opens to Microsoft. See a2a/teamsinbound.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/gke-labs/kube-agents/a2a/teamsinbound"
)

const (
	// shutdownGrace is how long in-flight requests get once a stop arrives.
	shutdownGrace = 10 * time.Second
	// headerTimeout bounds a slow client's headers on the public listener;
	// readTimeout the whole request, body included, so a client that trickles
	// bytes under a bearer it never proves cannot hold a goroutine; writeTimeout
	// the answer; idleTimeout a kept-alive connection that sends nothing.
	headerTimeout = 10 * time.Second
	readTimeout   = 20 * time.Second
	writeTimeout  = 20 * time.Second
	idleTimeout   = 60 * time.Second
	// warmTimeout bounds each attempt to read Microsoft's signing keys at
	// startup (WarmUntilReady runs Warm on a context with this timeout); a
	// failed attempt is logged and tried again.
	warmTimeout = 15 * time.Second
	// warmRetryFirst and warmRetryMost bound the wait between attempts to
	// read the keys when the first fails: 2 s, doubling to a minute.
	warmRetryFirst = 2 * time.Second
	warmRetryMost  = time.Minute
)

func main() {
	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	cfg, err := teamsinbound.FromEnv(os.Getenv)
	if err != nil {
		log.Error("teams inbound: configuration refused", "err", err)
		os.Exit(1)
	}
	srv := teamsinbound.NewServer(cfg, log)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	socketMode := cfg.Delivery == teamsinbound.DeliverySocket
	// socketsDone is closed when every socket is closed; nil under https
	// delivery, where nothing waits on it.
	var socketsDone chan struct{}
	status := &http.Server{Addr: cfg.StatusListen, Handler: srv.StatusHandler(), ReadHeaderTimeout: headerTimeout, ReadTimeout: readTimeout, WriteTimeout: writeTimeout, IdleTimeout: idleTimeout}
	var public *http.Server
	errs := make(chan error, 2)
	if socketMode {
		// Socket mode opens connections outward and starts no public
		// listener and no signature verifier: /readyz answers 503 until one
		// geo's socket is ready.
		socketsDone = make(chan struct{})
		go func() {
			defer close(socketsDone)
			srv.RunSockets(ctx)
		}()
		log.Info("teams inbound: socket mode; no public listener", "status", cfg.StatusListen, "relay", cfg.RelayURL)
	} else {
		// The key read runs beside the listeners: /readyz answers 503 until it
		// succeeds, and it retries on its own, so an outage of Microsoft's
		// endpoints at startup delays readiness rather than requiring a restart.
		go srv.Verifier().WarmUntilReady(ctx, warmTimeout, warmRetryFirst, warmRetryMost, func(err error, next time.Duration) {
			log.Warn("teams inbound: Microsoft's signing keys were not read; the pod stays unready and tries again", "err", err, "next", next)
		})
		public = &http.Server{Addr: cfg.Listen, Handler: srv.Handler(), ReadHeaderTimeout: headerTimeout, ReadTimeout: readTimeout, WriteTimeout: writeTimeout, IdleTimeout: idleTimeout}
		go func() { errs <- public.ListenAndServe() }()
		log.Info("teams inbound: listening", "public", cfg.Listen, "status", cfg.StatusListen, "relay", cfg.RelayURL)
	}
	go func() { errs <- status.ListenAndServe() }()

	failed := false
	select {
	case <-ctx.Done():
	case err := <-errs:
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("teams inbound: a listener failed", "err", err)
			failed = true
		}
	}
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), shutdownGrace)
	defer cancelShutdown()
	if public != nil {
		_ = public.Shutdown(shutdownCtx)
	}
	_ = status.Shutdown(shutdownCtx)
	if socketsDone != nil {
		// Calls in flight are answered before their socket closes.
		stop()
		select {
		case <-socketsDone:
		case <-shutdownCtx.Done():
		}
	}
	if failed {
		// A listener that could not bind is a crashed pod, not a completed one.
		os.Exit(1)
	}
}
