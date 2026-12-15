// Package spans is the task tracing of the A2A gateway and the profile
// dispatcher (docs/designs/profile-pod-telemetry.md, "Task spans"): an OTLP/HTTP
// exporter configured from the standard OpenTelemetry variables the operator
// renders, W3C trace context carried on the envelope's traceparent, and the
// span attributes the design allows. No profile worker imports it.
package spans

import (
	"context"
	"log/slog"
	"os"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

const (
	// endpointEnvVar and disabledEnvVar are the OpenTelemetry variables the
	// operator sets on both pods (a2aSpanExportEnv): the collector, or export
	// off.
	endpointEnvVar = "OTEL_EXPORTER_OTLP_ENDPOINT"
	disabledEnvVar = "OTEL_SDK_DISABLED"
	// traceparentKey is the W3C header the propagator reads and writes.
	traceparentKey = "traceparent"
	// instrumentationName names the tracer every span here comes from.
	instrumentationName = "github.com/gke-labs/kube-agents/a2a/spans"
	// flushTimeout bounds the exporter's last flush at shutdown, when the
	// process's own context is already done.
	flushTimeout = 5 * time.Second

	// The attributes a task span may carry, and nothing else: the profile,
	// the tier, the submission kind and, on the span that ends the task, its
	// end. The task id, the correlationId and the trigger's name stay off
	// every span until the design's task keys reach spans.
	AttrProfile = "kubeagents.profile"
	AttrTier    = "kubeagents.tier"
	AttrKind    = "kubeagents.kind"
	AttrEnd     = "kubeagents.end"
)

// Setup installs the process's tracer provider and the W3C trace-context
// propagator. With OTEL_SDK_DISABLED=true, or no collector endpoint, spans are
// recorded nowhere and Setup installs only the propagator, so traceparent
// still passes through. The returned function flushes and stops the exporter.
func Setup(ctx context.Context) (func(context.Context) error, error) {
	otel.SetTextMapPropagator(propagation.TraceContext{})
	if !exportEnabled() {
		return func(context.Context) error { return nil }, nil
	}
	exporter, err := otlptracehttp.New(ctx)
	if err != nil {
		return nil, err
	}
	// The default resource takes OTEL_SERVICE_NAME, which the operator sets.
	provider := sdktrace.NewTracerProvider(sdktrace.WithBatcher(exporter))
	otel.SetTracerProvider(provider)
	return provider.Shutdown, nil
}

func exportEnabled() bool {
	if strings.EqualFold(strings.TrimSpace(os.Getenv(disabledEnvVar)), "true") {
		return false
	}
	return strings.TrimSpace(os.Getenv(endpointEnvVar)) != ""
}

// Flush exports the spans still buffered and stops the exporter, for a
// binary's shutdown. shutdown is what Setup returned.
func Flush(shutdown func(context.Context) error, log *slog.Logger) {
	ctx, cancel := context.WithTimeout(context.Background(), flushTimeout)
	defer cancel()
	if err := shutdown(ctx); err != nil {
		log.Warn("task spans: the last flush failed", "err", err)
	}
}

// Tracer is the tracer the gateway's and the dispatcher's spans come from.
func Tracer() trace.Tracer {
	return otel.Tracer(instrumentationName)
}

// Traceparent is the W3C traceparent of the span in ctx, for an envelope's
// traceparent field; empty when ctx carries no sampled or valid span.
func Traceparent(ctx context.Context) string {
	carrier := propagation.MapCarrier{}
	otel.GetTextMapPropagator().Inject(ctx, carrier)
	return carrier.Get(traceparentKey)
}

// FromTraceparent is ctx with the remote span context a traceparent names, so
// a span started from it joins the sender's trace. An empty or malformed
// traceparent leaves ctx as it is.
func FromTraceparent(ctx context.Context, traceparent string) context.Context {
	if traceparent == "" {
		return ctx
	}
	return otel.GetTextMapPropagator().Extract(ctx, propagation.MapCarrier{traceparentKey: traceparent})
}

// TaskAttributes are the attributes of a span for one task.
func TaskAttributes(profile, tier, kind string) []attribute.KeyValue {
	return []attribute.KeyValue{
		attribute.String(AttrProfile, profile),
		attribute.String(AttrTier, tier),
		attribute.String(AttrKind, kind),
	}
}

// End is the attribute naming how a task ended.
func End(end string) attribute.KeyValue {
	return attribute.String(AttrEnd, end)
}
