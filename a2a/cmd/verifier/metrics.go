package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"golang.org/x/net/netutil"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// metricsPath serves the verifier's own series, on a listener of its own
// (A2A_METRICS_PORT) that serves nothing else: not the status listener's
// probes, and not the verify API, which is on the bus. They are the
// signed-since gate's (#9150 step 2). Unset, there is no listener, which is
// what an operator that declares no such port gets.
const metricsPath = "/metrics"

// envMetricsPort names the metrics listener's port, as on the gateway.
const envMetricsPort = "A2A_METRICS_PORT"

// The listener's bounds: an unprivileged port, never the status port, a
// few connections, and short deadlines, since a scrape is one small GET.
const (
	metricsPortMin        = 1024
	metricsPortMax        = 65535
	metricsMaxConnections = 8
	metricsDeadline       = 5 * time.Second
)

// metricsPort reads envMetricsPort: 0 when unset, an error when it isn't an
// unprivileged port other than the status port's.
func metricsPort(getenv func(string) string) (int, error) {
	raw := strings.TrimSpace(getenv(envMetricsPort))
	if raw == "" {
		return 0, nil
	}
	port, err := strconv.Atoi(raw)
	if err != nil || port < metricsPortMin || port > metricsPortMax {
		return 0, fmt.Errorf("%s=%q is not a port in %d-%d", envMetricsPort, raw, metricsPortMin, metricsPortMax)
	}
	if ":"+strconv.Itoa(port) == readyPort {
		return 0, fmt.Errorf("%s=%d is the status port", envMetricsPort, port)
	}
	return port, nil
}

// metricsMux serves GET metricsPath and nothing else: every other path is
// 404, and every other method on it 405.
func metricsMux(gate *capability.SignedSinceGate) *http.ServeMux {
	mux := http.NewServeMux()
	mux.Handle(http.MethodGet+" "+metricsPath, gateMetricsHandler(gate))
	return mux
}

// serveMetrics serves metricsMux on port until ctx ends. A listener that
// can't bind is logged and left off: the gauges are for observing the gate,
// and the verifier answers without them.
func serveMetrics(ctx context.Context, log *slog.Logger, port int, gate *capability.SignedSinceGate) {
	ln, err := net.Listen("tcp", fmt.Sprintf(":%d", port))
	if err != nil {
		log.Error("metrics listener", "port", port, "err", err)
		return
	}
	srv := &http.Server{
		Handler:           metricsMux(gate),
		ReadHeaderTimeout: metricsDeadline,
		ReadTimeout:       metricsDeadline,
		WriteTimeout:      metricsDeadline,
		IdleTimeout:       metricsDeadline,
	}
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), metricsDeadline)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
	}()
	log.Info("metrics listening", "port", port, "path", metricsPath)
	if err := srv.Serve(netutil.LimitListener(ln, metricsMaxConnections)); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Error("metrics listener", "port", port, "err", err)
	}
}

// The gate's series. Each is read from the gate at scrape time.
const (
	gateSequenceName    = "kubeagents_a2a_verifier_cap_gate_sequence"
	gateChangedName     = "kubeagents_a2a_verifier_cap_gate_changed_timestamp_seconds"
	gateFileMissingName = "kubeagents_a2a_verifier_cap_gate_file_missing"
)

// gateMetricsHandler serves the gate's gauges from a registry of its own, so
// nothing else the process links in is exported. A nil gate reads as none.
func gateMetricsHandler(gate *capability.SignedSinceGate) http.Handler {
	reg := prometheus.NewRegistry()
	reg.MustRegister(
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: gateSequenceName,
			Help: "The cap bucket sequence above which an unsigned capability entry is refused; 0 when no gate holds (none read, dropped, or recorded for a recreated bucket).",
		}, func() float64 { return float64(gate.Sequence()) }),
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: gateChangedName,
			Help: "When the gate in force last changed (set, moved, dropped or voided), as Unix seconds; 0 if never.",
		}, func() float64 {
			t := gate.ChangedAt()
			if t.IsZero() {
				return 0
			}
			return float64(t.UnixNano()) / 1e9
		}),
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: gateFileMissingName,
			Help: "1 while the gate file, once read, is missing, empty or unreadable; the gate last read is kept meanwhile.",
		}, func() float64 {
			if gate.FileMissing() {
				return 1
			}
			return 0
		}),
	)
	return promhttp.HandlerFor(reg, promhttp.HandlerOpts{})
}
