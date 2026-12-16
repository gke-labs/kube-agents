package dispatch

import (
	"context"
	"slices"
	"time"

	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
)

const (
	// deliverySpanName is the dispatcher's hop of a profile task: the first
	// delivery of its submission, from the take until its handling returns (a
	// queued or refused answer, or, when it hands the task off or adopts it,
	// the task's settlement or the dispatcher's stop), and a later delivery
	// only when it ends the task (endOnSpan). It continues the gateway's
	// submit span.
	deliverySpanName = "a2a.dispatch.delivery"
	// taskSpanName is a held task's run, from its worker's confirm to its
	// end: under the first delivery's span when that delivery handed it off or
	// adopted it, under the gateway's submit span when a later delivery did,
	// or a root of its own when the envelope had no traceparent
	// (recordTaskSpan).
	taskSpanName = "a2a.dispatch.task"
)

// spanKindOf is kind as the counter labels it: a kind outside the closed list
// is other, so a span carries no value the counter would not.
func spanKindOf(kind string) string {
	if !slices.Contains(metricsKinds, kind) {
		return metricsLabelOther
	}
	return kind
}

// startDeliverySpan starts the span of a submission's first delivery, joined
// to the trace the submission's traceparent names (the gateway's submit
// span). A later delivery, which a queued submission gets every retry delay,
// starts none: ctx carries the gateway's span alone, so a span started from
// it (endOnSpan, a held task's run) still joins that trace, and the returned
// span is that remote, non-recording one, whose End does nothing.
func startDeliverySpan(ctx context.Context, del lib.Delivery, profile, tier, kind, taskID string) (context.Context, trace.Span) {
	var traceparent string
	if env := del.Envelope(); env != nil {
		traceparent = env.Traceparent
	}
	ctx = spans.FromTraceparent(ctx, traceparent)
	if del.NumDelivered() > 1 {
		return ctx, trace.SpanFromContext(ctx)
	}
	attrs := append(spans.TaskAttributes(profile, tier, spanKindOf(kind)), spans.TaskKeys(taskID, "", "", "")...)
	return spans.Tracer().Start(ctx, deliverySpanName,
		trace.WithSpanKind(trace.SpanKindConsumer),
		trace.WithAttributes(attrs...))
}

// endOnSpan names the end of a task that no worker held: on the delivery's
// span when the delivery has one, or on a span of its own when a later
// delivery (which starts none) ends it.
func endOnSpan(ctx context.Context, hk holdKey, end string) {
	if span := trace.SpanFromContext(ctx); span.IsRecording() {
		span.SetAttributes(spans.End(end))
		return
	}
	attrs := append(spans.TaskAttributes(hk.profile, hk.tier, spanKindOf(hk.kind)), spans.TaskKeys(hk.taskID, "", "", "")...)
	attrs = append(attrs, spans.End(end))
	_, span := spans.Tracer().Start(ctx, deliverySpanName, trace.WithSpanKind(trace.SpanKindConsumer), trace.WithAttributes(attrs...))
	span.End()
}

// recordTaskSpan records a held task's run once it is settled: from start
// (its worker's confirm; now when the record has none) to now, with its end,
// under spanParent. That is the first delivery's span when the first delivery
// handed the task off or adopted it; a later delivery starts none, so it is
// then the gateway's submit span, or nothing (a root, joined by its task key)
// when the envelope had no traceparent.
func (d *Dispatcher) recordTaskSpan(h *holding, start time.Time, end string) {
	now := d.now()
	if start.IsZero() || start.After(now) {
		start = now
	}
	parent := context.Background()
	if h.spanParent.IsValid() {
		parent = trace.ContextWithRemoteSpanContext(parent, h.spanParent)
	}
	var triggerName, triggerOrigin string
	if h.trigger != nil {
		triggerName, triggerOrigin = h.trigger.Name, h.trigger.Origin
	}
	attrs := append(spans.TaskAttributes(h.profile, h.tier, spanKindOf(h.kind)), spans.TaskKeys(h.taskID, h.proxyJTI, triggerName, triggerOrigin)...)
	attrs = append(attrs, spans.End(end))
	_, span := spans.Tracer().Start(parent, taskSpanName, trace.WithTimestamp(start), trace.WithAttributes(attrs...))
	span.End(trace.WithTimestamp(now))
}
