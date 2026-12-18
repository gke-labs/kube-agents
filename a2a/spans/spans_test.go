package spans

import (
	"context"
	"io"
	"log/slog"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func TestExportIsOffWithoutAnEndpointOrWhenDisabled(t *testing.T) {
	for _, tc := range []struct {
		name, endpoint, disabled string
		want                     bool
	}{
		{"no endpoint", "", "", false},
		{"endpoint", "http://otel.obs.svc:4318", "", true},
		{"disabled wins", "http://otel.obs.svc:4318", "true", false},
		{"disabled in any case", "http://otel.obs.svc:4318", "TRUE", false},
		{"disabled false", "http://otel.obs.svc:4318", "false", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(endpointEnvVar, tc.endpoint)
			t.Setenv(disabledEnvVar, tc.disabled)
			if got := exportEnabled(); got != tc.want {
				t.Errorf("exportEnabled() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestSetupWithExportOffStillPassesTraceparentThrough(t *testing.T) {
	t.Setenv(endpointEnvVar, "")
	shutdown, err := Setup(context.Background())
	if err != nil {
		t.Fatalf("Setup: %v", err)
	}
	defer func() { _ = shutdown(context.Background()) }()
	const tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
	if got := Traceparent(FromTraceparent(context.Background(), tp)); got != tp {
		t.Errorf("traceparent through a remote context = %q, want %q", got, tp)
	}
}

func TestAChildSpanJoinsTheSendersTrace(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	otel.SetTracerProvider(provider)
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() { _ = provider.Shutdown(context.Background()) })

	sendCtx, send := Tracer().Start(context.Background(), "send")
	tp := Traceparent(sendCtx)
	send.End()
	if tp == "" {
		t.Fatal("no traceparent for a recorded span")
	}
	_, recv := Tracer().Start(FromTraceparent(context.Background(), tp), "receive")
	recv.End()

	ended := recorder.Ended()
	if len(ended) != 2 {
		t.Fatalf("%d spans ended, want 2", len(ended))
	}
	if ended[0].SpanContext().TraceID() != ended[1].SpanContext().TraceID() {
		t.Errorf("the receiver's trace %s is not the sender's %s", ended[1].SpanContext().TraceID(), ended[0].SpanContext().TraceID())
	}
	if ended[1].Parent().SpanID() != ended[0].SpanContext().SpanID() {
		t.Errorf("the receiver's parent %s is not the sender's span %s", ended[1].Parent().SpanID(), ended[0].SpanContext().SpanID())
	}
}

func TestATraceparentNeedsASpan(t *testing.T) {
	otel.SetTextMapPropagator(propagation.TraceContext{})
	if got := Traceparent(context.Background()); got != "" {
		t.Errorf("traceparent with no span = %q, want empty", got)
	}
	if got := Traceparent(FromTraceparent(context.Background(), "not-a-traceparent")); got != "" {
		t.Errorf("traceparent from a malformed one = %q, want empty", got)
	}
}

func TestTaskAttributesAreTheAllowedKeysAlone(t *testing.T) {
	allowed := map[string]bool{
		AttrTask: true, AttrJTI: true, AttrProfile: true, AttrTier: true, AttrTrigger: true, AttrTriggerOrigin: true,
		AttrKind: true, AttrEnd: true,
	}
	attrs := append(TaskAttributes("cluster", "read", "top"), TaskKeys("task-1", "jti-1", "schedule/x", "builtin")...)
	attrs = append(attrs, End("finished"))
	if len(attrs) != len(allowed) {
		t.Fatalf("%d attributes, want %d", len(attrs), len(allowed))
	}
	for _, a := range attrs {
		if !allowed[string(a.Key)] {
			t.Errorf("attribute %s is not one the design allows on a task span", a.Key)
		}
	}
}

func TestTaskKeysUseTheBrokersNamesAndLeaveEmptyOnesOff(t *testing.T) {
	// One name per task key, the same in each signal.
	// The names, and the same names as lib's log keys, which the log lines
	// use and the broker's record is to use.
	if AttrTask != "task" || AttrJTI != "jti" || AttrProfile != "profile" || AttrTier != "tier" ||
		AttrTrigger != "trigger" || AttrTriggerOrigin != "triggerOrigin" {
		t.Fatal("a task key's name is not the broker's")
	}
	if AttrTask != lib.LogKeyTask || AttrJTI != lib.LogKeyJTI || AttrProfile != lib.LogKeyProfile || AttrTier != lib.LogKeyTier ||
		AttrTrigger != lib.LogKeyTrigger || AttrTriggerOrigin != lib.LogKeyTriggerOrigin {
		t.Fatal("a task key's name is not the log lines' and the broker's")
	}
	keys := TaskKeys("task-1", "", "", "")
	if len(keys) != 1 || string(keys[0].Key) != AttrTask || keys[0].Value.Emit() != "task-1" {
		t.Errorf("TaskKeys with only a task = %v, want the task alone", keys)
	}
	if keys := TaskKeys("", "", "", ""); len(keys) != 0 {
		t.Errorf("TaskKeys with nothing = %v, want none", keys)
	}
}

// Flush bounds the last export by flushTimeout from a context of its own,
// since the binary's context is already done at shutdown.
func TestFlushGivesTheShutdownItsOwnBoundedContext(t *testing.T) {
	var deadline time.Time
	var bounded bool
	start := time.Now()
	Flush(func(ctx context.Context) error {
		deadline, bounded = ctx.Deadline()
		return ctx.Err()
	}, slog.New(slog.NewTextHandler(io.Discard, nil)))
	end := time.Now()
	if !bounded {
		t.Fatal("the shutdown's context has no deadline")
	}
	// The deadline is flushTimeout from a moment inside [start, end].
	if got := deadline.Sub(start); got < flushTimeout || got > flushTimeout+end.Sub(start) {
		t.Errorf("the shutdown's deadline is %s after the call began, want flushTimeout (%s)", got, flushTimeout)
	}
}
