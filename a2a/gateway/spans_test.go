package gateway

import (
	"context"
	"errors"
	"testing"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
)

func recordGatewaySpans(t *testing.T) *tracetest.SpanRecorder {
	t.Helper()
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	prevProvider, prevPropagator := otel.GetTracerProvider(), otel.GetTextMapPropagator()
	otel.SetTracerProvider(provider)
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() {
		_ = provider.Shutdown(context.Background())
		otel.SetTracerProvider(prevProvider)
		otel.SetTextMapPropagator(prevPropagator)
	})
	return recorder
}

func TestTheSubmitSpanWritesTheEnvelopesTraceparent(t *testing.T) {
	recorder := recordGatewaySpans(t)
	env := &lib.Envelope{TaskID: "task-1", CorrelationID: "corr-1"}
	ctx, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindTop)
	endSubmitSpan(span, nil)

	if env.Traceparent == "" || env.Traceparent != spans.Traceparent(ctx) {
		t.Fatalf("envelope traceparent %q, want the submit span's %q", env.Traceparent, spans.Traceparent(ctx))
	}
	ended := recorder.Ended()
	if len(ended) != 1 || ended[0].Name() != submitSpanName {
		t.Fatalf("ended spans %v, want one %s", ended, submitSpanName)
	}
	s := ended[0]
	if s.SpanKind() != trace.SpanKindProducer {
		t.Errorf("kind %s, want producer", s.SpanKind())
	}
	if s.Status().Code == codes.Error {
		t.Errorf("status %v for a publish that succeeded", s.Status())
	}
	want := map[string]string{spans.AttrProfile: "cluster", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop}
	if len(s.Attributes()) != len(want) {
		t.Errorf("attributes %v, want exactly %v (no task id, no correlationId)", s.Attributes(), want)
	}
	for _, kv := range s.Attributes() {
		if want[string(kv.Key)] != kv.Value.Emit() {
			t.Errorf("attribute %s = %q, want %q", kv.Key, kv.Value.Emit(), want[string(kv.Key)])
		}
	}
}

func TestTheSubmitSpanJoinsAnEnvelopesTrace(t *testing.T) {
	recorder := recordGatewaySpans(t)
	const upstream = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
	env := &lib.Envelope{Traceparent: upstream}
	_, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindChild)
	endSubmitSpan(span, nil)

	parent := trace.SpanContextFromContext(spans.FromTraceparent(context.Background(), upstream))
	s := recorder.Ended()[0]
	if s.SpanContext().TraceID() != parent.TraceID() || s.Parent().SpanID() != parent.SpanID() {
		t.Errorf("the submit span is under %s in %s, want the envelope's span %s in %s",
			s.Parent().SpanID(), s.SpanContext().TraceID(), parent.SpanID(), parent.TraceID())
	}
	if env.Traceparent == upstream {
		t.Error("the envelope still names the upstream span, want the submit span")
	}
}

func TestAFailedPublishMarksTheSubmitSpanWithoutItsError(t *testing.T) {
	recorder := recordGatewaySpans(t)
	env := &lib.Envelope{}
	_, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindTop)
	endSubmitSpan(span, errors.New("publish to kubeagents.tasks.cluster.read.top.task-1: timeout"))

	s := recorder.Ended()[0]
	if s.Status().Code != codes.Error || s.Status().Description != submitFailedStatus {
		t.Errorf("status %v, want error %q (a fixed text: the error names the task id)", s.Status(), submitFailedStatus)
	}
}
