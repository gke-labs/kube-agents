package dispatch

import (
	"context"
	"sync"
	"testing"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// gatewayTraceparent stands for the gateway's submit span.
const gatewayTraceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

// swapsPackageStateEnv marks a test that swaps a package-level or process-wide
// variable. The helpers that do the swap set it with t.Setenv, which panics in
// a parallel test, so t.Parallel() on a test that calls one fails at once and
// not as a rare race.
const swapsPackageStateEnv = "A2A_TEST_SWAPS_PACKAGE_STATE"

// recordSpans installs a recording tracer provider for one test and gives the
// old one back after it.
func recordSpans(t *testing.T) *tracetest.SpanRecorder {
	t.Helper()
	t.Setenv(swapsPackageStateEnv, "1")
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

func (b *bus) submitTraced(profile, tier, kind, taskID, capKey, traceparent string) {
	b.t.Helper()
	env := submissionEnv(b.t, profile, taskID, capKey, nil)
	env.Traceparent = traceparent
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject(profile, tier, kind, taskID), env); err != nil {
		b.t.Fatalf("submit %s: %v", taskID, err)
	}
}

func endedNamed(recorder *tracetest.SpanRecorder, name string) []sdktrace.ReadOnlySpan {
	var out []sdktrace.ReadOnlySpan
	for _, s := range recorder.Ended() {
		if s.Name() == name {
			out = append(out, s)
		}
	}
	return out
}

func attrsOf(s sdktrace.ReadOnlySpan) map[string]string {
	m := map[string]string{}
	for _, kv := range s.Attributes() {
		m[string(kv.Key)] = kv.Value.Emit()
	}
	return m
}

// assertTaskAttrs checks a span carries the allowed task attributes and no
// other key, so no span gains one outside the allowed set (the correlationId
// included).
func assertTaskAttrs(t *testing.T, s sdktrace.ReadOnlySpan, want map[string]string) {
	t.Helper()
	got := attrsOf(s)
	if len(got) != len(want) {
		t.Errorf("%s attributes %v, want exactly %v", s.Name(), got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s %s = %q, want %q", s.Name(), k, got[k], v)
		}
	}
}

func TestAHeldTaskRecordsItsDeliveryAndItsRunInTheGatewaysTrace(t *testing.T) {
	recorder := recordSpans(t)
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, 1500*time.Millisecond)
	b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})

	b.submitTraced("tse", "read", lib.SubmitKindTop, "task-1", "cap-ok", gatewayTraceparent)
	// The delivery span ends when its handler returns, just after the task
	// span is recorded at settlement: wait for both.
	waitFor(t, 15*time.Second, "the task and delivery spans", func() bool {
		return len(endedNamed(recorder, taskSpanName)) == 1 && len(endedNamed(recorder, deliverySpanName)) >= 1
	})

	gateway := trace.SpanContextFromContext(spans.FromTraceparent(context.Background(), gatewayTraceparent))
	deliveries := endedNamed(recorder, deliverySpanName)
	if len(deliveries) == 0 {
		t.Fatal("no delivery span")
	}
	delivery := deliveries[0]
	if delivery.SpanContext().TraceID() != gateway.TraceID() || delivery.Parent().SpanID() != gateway.SpanID() {
		t.Errorf("the delivery span is in trace %s under %s, want the gateway's span %s in %s",
			delivery.SpanContext().TraceID(), delivery.Parent().SpanID(), gateway.SpanID(), gateway.TraceID())
	}
	if delivery.SpanKind() != trace.SpanKindConsumer {
		t.Errorf("the delivery span's kind is %s, want consumer", delivery.SpanKind())
	}
	assertTaskAttrs(t, delivery, map[string]string{
		spans.AttrProfile: "tse", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop, spans.AttrTask: "task-1",
	})

	run := endedNamed(recorder, taskSpanName)[0]
	if run.SpanContext().TraceID() != gateway.TraceID() || run.Parent().SpanID() != delivery.SpanContext().SpanID() {
		t.Errorf("the task span is under %s in %s, want the delivery span %s in the gateway's trace",
			run.Parent().SpanID(), run.SpanContext().TraceID(), delivery.SpanContext().SpanID())
	}
	if !run.EndTime().After(run.StartTime()) {
		t.Errorf("the task span runs %s to %s, want from the confirm to the end", run.StartTime(), run.EndTime())
	}
	assertTaskAttrs(t, run, map[string]string{
		spans.AttrProfile: "tse", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop, spans.AttrEnd: EndFinished,
		spans.AttrTask: "task-1",
	})
}

func TestARefusedTaskEndsOnItsDeliverySpan(t *testing.T) {
	recorder := recordSpans(t)
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{refuse: map[string]bool{"cap-bad": true}})

	b.submitTraced("tse", "read", lib.SubmitKindTop, "task-refused", "cap-bad", gatewayTraceparent)
	waitFor(t, 15*time.Second, "the refusal counted", func() bool {
		return endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected) == 1
	})
	var ended sdktrace.ReadOnlySpan
	waitFor(t, 5*time.Second, "a delivery span with its end", func() bool {
		for _, s := range endedNamed(recorder, deliverySpanName) {
			if attrsOf(s)[spans.AttrEnd] != "" {
				ended = s
				return true
			}
		}
		return false
	})
	assertTaskAttrs(t, ended, map[string]string{
		spans.AttrProfile: "tse", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop, spans.AttrEnd: EndRejected,
		spans.AttrTask: "task-refused",
	})
	if n := len(endedNamed(recorder, taskSpanName)); n != 0 {
		t.Errorf("%d task spans for a task no worker held, want none", n)
	}
}

// A queued submission comes back every retry delay. Only its first delivery
// records a span; the delivery that ends it records its end.
func TestAQueuedTaskRecordsOneDeliverySpanAndItsEnd(t *testing.T) {
	recorder := recordSpans(t)
	b := newBus(t, "tse-0")
	withStopStream(t, b)
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	b.runDispatcher(testConfig(), oneProfile("tse", 1, "tse-0"), &fakeVerifier{})

	b.submitTraced("tse", "read", lib.SubmitKindTop, "task-1", "cap-ok", gatewayTraceparent)
	waitFor(t, 10*time.Second, "task-1 running", func() bool { return w.startedTask("task-1") })
	b.submitTraced("tse", "read", lib.SubmitKindTop, "task-2", "cap-ok", gatewayTraceparent) // over the cap of 1
	// Ten retry delays: task-2 is redelivered about ten times.
	time.Sleep(10 * testConfig().RetryDelay)
	// task-1's delivery span is still open (its handle holds it); task-2's
	// first delivery ended queued. No redelivery added one.
	if n := len(endedNamed(recorder, deliverySpanName)); n != 1 {
		t.Fatalf("%d delivery spans ended while task-2 waited, want 1 (its first delivery)", n)
	}

	b.stop("tse", "task-2")
	var ended sdktrace.ReadOnlySpan
	waitFor(t, 15*time.Second, "a delivery span with task-2's end", func() bool {
		for _, s := range endedNamed(recorder, deliverySpanName) {
			if attrsOf(s)[spans.AttrEnd] != "" {
				ended = s
				return true
			}
		}
		return false
	})
	assertTaskAttrs(t, ended, map[string]string{
		spans.AttrProfile: "tse", spans.AttrTier: "read", spans.AttrKind: lib.SubmitKindTop, spans.AttrEnd: EndCanceled,
		spans.AttrTask: "task-2",
	})
	gateway := trace.SpanContextFromContext(spans.FromTraceparent(context.Background(), gatewayTraceparent))
	if ended.SpanContext().TraceID() != gateway.TraceID() {
		t.Errorf("the end's span is in trace %s, want the gateway's %s", ended.SpanContext().TraceID(), gateway.TraceID())
	}
}

func TestASubmissionWithoutTraceparentStartsItsOwnTrace(t *testing.T) {
	recorder := recordSpans(t)
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, 1500*time.Millisecond)
	b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})

	b.submitTraced("tse", "read", lib.SubmitKindTop, "task-1", "cap-ok", "")
	// The delivery span ends when its handler returns, just after the task
	// span is recorded at settlement: wait for both.
	waitFor(t, 15*time.Second, "the task and delivery spans", func() bool {
		return len(endedNamed(recorder, taskSpanName)) == 1 && len(endedNamed(recorder, deliverySpanName)) >= 1
	})
	delivery := endedNamed(recorder, deliverySpanName)[0]
	if delivery.Parent().IsValid() {
		t.Errorf("the delivery span has parent %s, want a root span", delivery.Parent().SpanID())
	}
	if run := endedNamed(recorder, taskSpanName)[0]; run.SpanContext().TraceID() != delivery.SpanContext().TraceID() {
		t.Errorf("the task span is in trace %s, want the delivery's %s", run.SpanContext().TraceID(), delivery.SpanContext().TraceID())
	}
}

func TestSpanKindOfBoundsTheKind(t *testing.T) {
	if got := spanKindOf(lib.SubmitKindTop); got != lib.SubmitKindTop {
		t.Errorf("spanKindOf(top) = %q", got)
	}
	if got := spanKindOf("made-up"); got != metricsLabelOther {
		t.Errorf("spanKindOf(made-up) = %q, want %q", got, metricsLabelOther)
	}
}

// With a signing key, the task span carries the id of the credential-proxy
// credential the worker was confirmed with: the jti the broker records.
func TestAKeyedTasksSpanCarriesItsProxyCredentialsID(t *testing.T) {
	recorder := recordSpans(t)
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	b.worker("tse", "read", "tse-0", answerAccept, 1500*time.Millisecond)
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	kp, pub := signingKey(t)
	var mu sync.Mutex
	var proxyTokens []string
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		inner := d.mint
		d.mint = func(c taskcred.Claims, mode taskcred.UnattendedMode) (string, error) {
			token, err := inner(c, mode)
			if err == nil && c.Audience == taskcred.AudienceCredentialProxy {
				mu.Lock()
				proxyTokens = append(proxyTokens, token)
				mu.Unlock()
			}
			return token, err
		}
	})

	b.submitWith("tse", "read", lib.SubmitKindTop, "task-1", "cap-ok", clusterParams)
	// The delivery span ends when its handler returns, just after the task
	// span is recorded at settlement: wait for both.
	waitFor(t, 15*time.Second, "the task and delivery spans", func() bool {
		return len(endedNamed(recorder, taskSpanName)) == 1 && len(endedNamed(recorder, deliverySpanName)) >= 1
	})
	mu.Lock()
	defer mu.Unlock()
	if len(proxyTokens) != 1 {
		t.Fatalf("%d credential-proxy tokens minted, want 1", len(proxyTokens))
	}
	minted, err := taskcred.Verify(proxyTokens[0], []string{pub}, taskcred.AudienceCredentialProxy, time.Now(), time.Hour, time.Minute)
	if err != nil {
		t.Fatalf("the minted token does not verify: %v", err)
	}
	run := endedNamed(recorder, taskSpanName)[0]
	if got := attrsOf(run)[spans.AttrJTI]; got == "" || got != minted.ID {
		t.Errorf("the task span's jti is %q, want the confirmed credential's %q", got, minted.ID)
	}
	if _, ok := attrsOf(endedNamed(recorder, deliverySpanName)[0])[spans.AttrJTI]; ok {
		t.Error("the delivery span carries a jti; no credential exists when it starts")
	}
}

func TestATriggeredTasksSpanCarriesItsTriggersNameAndOrigin(t *testing.T) {
	recorder := recordSpans(t)
	d := &Dispatcher{now: time.Now}
	d.recordTaskSpan(&holding{
		profile: "fleet-audit", tier: "unattended", kind: lib.SubmitKindTop, taskID: "task-9",
		proxyJTI: "jti-1", trigger: &taskcred.Trigger{Name: "schedule/compliance", Origin: "builtin", Stream: "reports"},
	}, time.Time{}, EndFinished)
	runs := endedNamed(recorder, taskSpanName)
	if len(runs) != 1 {
		t.Fatalf("%d task spans, want 1", len(runs))
	}
	assertTaskAttrs(t, runs[0], map[string]string{
		spans.AttrProfile: "fleet-audit", spans.AttrTier: "unattended", spans.AttrKind: lib.SubmitKindTop, spans.AttrEnd: EndFinished,
		spans.AttrTask: "task-9", spans.AttrJTI: "jti-1", spans.AttrTrigger: "schedule/compliance", spans.AttrTriggerOrigin: "builtin",
	})
}

// Each branch of taskCredentials that mints a credential-proxy token records
// that token's id on the holding, the jti the task span carries: the
// repository-read, claims-only, cluster-target and report-tier trigger
// credentials. A trigger off the report tier mints none and records none.
func TestEachCredentialProxyBranchRecordsItsTokensID(t *testing.T) {
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", taskcred.ReportTier, "tse-0")
	ti.pool.SetUID("tse", taskcred.ReportTier, "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyed(ti, kp, 0)
	req := &taskcred.Requester{Backend: "slack", Subject: testSubject}
	trigger := &taskcred.Trigger{Name: "schedule/compliance", Origin: "builtin"}
	for _, tc := range []struct {
		name string
		h    *holding
		mint bool
	}{
		{"a repository-read task", &holding{kind: lib.SubmitKindTop, tier: "read", repositoryReads: true}, true},
		{"a claims-only turn", &holding{kind: lib.SubmitKindTop, tier: "read", claims: runClaims{requester: req, interactive: true}}, true},
		{"a cluster task", &holding{kind: lib.SubmitKindTop, tier: "read",
			cluster: &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}}, true},
		{"a report-tier trigger", &holding{kind: lib.SubmitKindTop, tier: taskcred.ReportTier, unattended: true, trigger: trigger}, true},
		{"a trigger off the report tier", &holding{kind: lib.SubmitKindTop, tier: "read", trigger: trigger}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := tc.h
			h.profile, h.taskID = "tse", "task-1"
			_, proxy, _, err := d.taskCredentials(quietLog(), h, "tse-0", "uid-0", time.Now().Add(time.Hour))
			if err != nil {
				t.Fatal(err)
			}
			if !tc.mint {
				if proxy != "" || h.proxyJTI != "" {
					t.Fatalf("minted %q, recorded jti %q; want neither", proxy, h.proxyJTI)
				}
				return
			}
			if proxy == "" {
				t.Fatal("no credential-proxy token minted")
			}
			if want := verifyAs(t, proxy, pub, taskcred.AudienceCredentialProxy).ID; h.proxyJTI == "" || h.proxyJTI != want {
				t.Fatalf("recorded jti %q, want the minted token's %q", h.proxyJTI, want)
			}
		})
	}
}
