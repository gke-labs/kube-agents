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

	"github.com/gke-labs/kube-agents/a2a/capability"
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
	ctx, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindTop, nil)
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
	want := map[string]string{spans.AttrProfile: "cluster", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop, spans.AttrTask: "task-1"}
	if len(s.Attributes()) != len(want) {
		t.Errorf("attributes %v, want exactly %v (no correlationId)", s.Attributes(), want)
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
	_, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindChild, nil)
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
	_, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindTop, nil)
	endSubmitSpan(span, errors.New("publish to kubeagents.tasks.cluster.read.top.task-1: timeout"))

	s := recorder.Ended()[0]
	if s.Status().Code != codes.Error || s.Status().Description != submitFailedStatus {
		t.Errorf("status %v, want error %q (a fixed text: the error names the task id)", s.Status(), submitFailedStatus)
	}
}

func TestATriggerRunsSubmitSpanCarriesItsTrigger(t *testing.T) {
	recorder := recordGatewaySpans(t)
	env := &lib.Envelope{TaskID: "task-7", CorrelationID: "corr-7"}
	trigger := &capability.Trigger{Name: "schedule/compliance", Origin: "builtin", Stream: "reports"}
	_, span := startSubmitSpan(context.Background(), env, "fleet-audit", "unattended", lib.SubmitKindTop, trigger)
	endSubmitSpan(span, nil)

	got := map[string]string{}
	for _, kv := range recorder.Ended()[0].Attributes() {
		got[string(kv.Key)] = kv.Value.Emit()
	}
	want := map[string]string{
		spans.AttrProfile: "fleet-audit", spans.AttrTier: "unattended", spans.AttrKind: lib.SubmitKindTop,
		spans.AttrTask: "task-7", spans.AttrTrigger: "schedule/compliance", spans.AttrTriggerOrigin: "builtin",
	}
	if len(got) != len(want) {
		t.Errorf("attributes %v, want exactly %v (no stream, no correlationId)", got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
}

// A user schedule's run binds no trigger, so its submit span names none: not
// the submission's own claim (origin user), which no other signal records.
func TestAUserSchedulesSubmitSpanNamesNoTrigger(t *testing.T) {
	recorder := recordGatewaySpans(t)
	env := &lib.Envelope{TaskID: "task-8"}
	_, span := startSubmitSpan(context.Background(), env, "cluster", "read", lib.SubmitKindTop, nil)
	endSubmitSpan(span, nil)
	for _, kv := range recorder.Ended()[0].Attributes() {
		if string(kv.Key) == spans.AttrTrigger || string(kv.Key) == spans.AttrTriggerOrigin {
			t.Errorf("a run that binds no trigger carries %s=%q", kv.Key, kv.Value.Emit())
		}
	}
}

func submitSpanOf(t *testing.T, recorder *tracetest.SpanRecorder, task string) map[string]string {
	t.Helper()
	for _, s := range recorder.Ended() {
		if s.Name() != submitSpanName {
			continue
		}
		got := map[string]string{}
		for _, kv := range s.Attributes() {
			got[string(kv.Key)] = kv.Value.Emit()
		}
		if got[spans.AttrTask] == task {
			return got
		}
	}
	t.Fatalf("no %s span for %s", submitSpanName, task)
	return nil
}

// Through the trigger ingress: a user schedule's run binds no trigger, so its
// submit span names none, though its submission claims schedule/<name> with
// origin user. publishTriggerRun hands the span the bound trigger.
func TestAUserSchedulesRunPublishesASubmitSpanWithNoTrigger(t *testing.T) {
	recorder := recordGatewaySpans(t)
	tr := startUserScheduleRig(t, true, nil)
	reply := tr.submit(t, "schedule", goodUserScheduleSubmit(tr, userScheduleCreator))
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	got := submitSpanOf(t, recorder, reply.TaskID)
	if _, ok := got[spans.AttrTrigger]; ok {
		t.Errorf("a user schedule's run carries trigger=%q; its grant binds none", got[spans.AttrTrigger])
	}
	if _, ok := got[spans.AttrTriggerOrigin]; ok {
		t.Errorf("a user schedule's run carries triggerOrigin=%q", got[spans.AttrTriggerOrigin])
	}
}

// And a built-in schedule's run carries the trigger its grant binds.
func TestABuiltinSchedulesRunPublishesASubmitSpanWithItsTrigger(t *testing.T) {
	recorder := recordGatewaySpans(t)
	tr := startTriggerRig(t, nil)
	reply := tr.submit(t, "schedule", goodScheduleSubmit())
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	got := submitSpanOf(t, recorder, reply.TaskID)
	if got[spans.AttrTrigger] != "schedule/compliance-audit" || got[spans.AttrTriggerOrigin] != lib.TriggerOriginBuiltin {
		t.Errorf("trigger=%q triggerOrigin=%q, want schedule/compliance-audit builtin", got[spans.AttrTrigger], got[spans.AttrTriggerOrigin])
	}
}
