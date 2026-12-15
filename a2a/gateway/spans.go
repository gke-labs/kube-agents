package gateway

import (
	"context"

	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
)

const (
	// submitSpanName is the gateway's hop of a profile task: its publish of
	// the submission the dispatcher takes.
	submitSpanName = "a2a.gateway.submit"
	// submitFailedStatus is the span's status text when the publish fails. A
	// fixed text: the span's attributes are its closed set of keys, and the
	// publish error is caller-shaped text.
	submitFailedStatus = "the submission was not published"
)

// startSubmitSpan starts the gateway's span for publishing a profile task's
// submission and writes its trace context into the envelope's traceparent,
// which the dispatcher continues. An envelope that already carries one keeps
// its trace: the span joins it. trigger is the trigger the run's grant binds,
// nil for a task none started and for a user schedule's run, which binds none:
// the submission's own trigger claim is never read, so the span names the
// trigger the dispatcher, the credential and the broker see.
func startSubmitSpan(ctx context.Context, env *lib.Envelope, profile, tier, kind string, trigger *capability.Trigger) (context.Context, trace.Span) {
	var triggerName, triggerOrigin string
	if trigger != nil {
		triggerName, triggerOrigin = trigger.Name, trigger.Origin
	}
	attrs := append(spans.TaskAttributes(profile, tier, kind), spans.TaskKeys(env.TaskID, "", triggerName, triggerOrigin)...)
	ctx, span := spans.Tracer().Start(spans.FromTraceparent(ctx, env.Traceparent), submitSpanName,
		trace.WithSpanKind(trace.SpanKindProducer),
		trace.WithAttributes(attrs...))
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
