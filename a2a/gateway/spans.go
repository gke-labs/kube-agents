package gateway

import (
	"context"

	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
)

const (
	// submitSpanName is the gateway's hop of a profile task: its publish of
	// the submission the dispatcher takes.
	submitSpanName = "a2a.gateway.submit"
	// submitFailedStatus is the span's status text when the publish fails. A
	// fixed text: the publish error can name the subject, which carries the
	// task id, and the task keys stay off spans.
	submitFailedStatus = "the submission was not published"
)

// startSubmitSpan starts the gateway's span for publishing a profile task's
// submission and writes its trace context into the envelope's traceparent,
// which the dispatcher continues. An envelope that already carries one keeps
// its trace: the span joins it.
func startSubmitSpan(ctx context.Context, env *lib.Envelope, profile, tier, kind string) (context.Context, trace.Span) {
	ctx, span := spans.Tracer().Start(spans.FromTraceparent(ctx, env.Traceparent), submitSpanName,
		trace.WithSpanKind(trace.SpanKindProducer),
		trace.WithAttributes(spans.TaskAttributes(profile, tier, kind)...))
	if tp := spans.Traceparent(ctx); tp != "" {
		env.Traceparent = tp
	}
	return ctx, span
}

// endSubmitSpan ends the submit span, marked failed when the publish was.
func endSubmitSpan(span trace.Span, err error) {
	if err != nil {
		span.SetStatus(codes.Error, submitFailedStatus)
	}
	span.End()
}
