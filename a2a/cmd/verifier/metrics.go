package main

import (
	"net/http"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// metricsPath serves the verifier's own series on the status listener. They
// are the signed-since gate's, which the operator reads to confirm a drop has
// reached every verifier before it rolls a gateway (#9150 step 2).
const metricsPath = "/metrics"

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
