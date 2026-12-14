// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"google.golang.org/api/googleapi"
	"google.golang.org/api/option"
	"google.golang.org/api/pubsub/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

// syncBuffer collects log output written from the goroutine running Run while
// the test goroutine reads it. A bare bytes.Buffer races under -race here,
// because log.SetOutput hands the writer to whichever goroutine is logging.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

// fakeSource stands in for the subscription. It hands out one batch per Pull
// and records how each message was settled.
type fakeSource struct {
	batches [][]receivedMessage
	pulls   int
	pullErr error

	acked  []string
	nacked []string

	// recordCtxErr captures the context state each settle call was made on, so
	// a test can assert that shutdown does not abort them.
	recordCtxErr bool
	ackCtxErr    error
	nackCtxErr   error
}

func (f *fakeSource) Pull(ctx context.Context, maxMessages int64) ([]receivedMessage, error) {
	f.pulls++
	if f.pullErr != nil {
		return nil, f.pullErr
	}
	if len(f.batches) == 0 {
		return nil, nil
	}
	batch := f.batches[0]
	f.batches = f.batches[1:]
	return batch, nil
}

func (f *fakeSource) Ack(ctx context.Context, ackIDs []string) error {
	if f.recordCtxErr && len(ackIDs) > 0 {
		f.ackCtxErr = ctx.Err()
	}
	f.acked = append(f.acked, ackIDs...)
	return nil
}

func (f *fakeSource) Nack(ctx context.Context, ackIDs []string) error {
	if f.recordCtxErr && len(ackIDs) > 0 {
		f.nackCtxErr = ctx.Err()
	}
	f.nacked = append(f.nacked, ackIDs...)
	return nil
}

const (
	notKubernetesEntry = `{"protoPayload":{"serviceName":"compute.googleapis.com","resourceName":"projects/x/zones/y/instances/z"}}`
	malformedEntry     = `{"protoPayload": not json`
)

// The whole point of T1's settle logic: a record that parses is handled and
// acked, one that is understood but not ours is acked without being handled,
// and one that does not parse is nacked so it comes back.
func TestProcessBatchSettlesEachOutcome(t *testing.T) {
	source := &fakeSource{}
	var handled []AuditRecord
	sub := newSubscriber(source, func(_ context.Context, r AuditRecord) { handled = append(handled, r) }, defaultMaxMessages, defaultBatchJoinBudget)

	sub.processBatch(context.Background(), []receivedMessage{
		{AckID: "ack-parsed", Data: []byte(humanPatchEntry)},
		{AckID: "ack-skipped", Data: []byte(notKubernetesEntry)},
		{AckID: "ack-failed", Data: []byte(malformedEntry)},
	})

	if len(handled) != 1 {
		t.Fatalf("handler called %d time(s), want 1", len(handled))
	}
	if handled[0].Principal != "engineer@example.com" {
		t.Errorf("handled record principal = %q, want engineer@example.com", handled[0].Principal)
	}

	wantAcked := []string{"ack-parsed", "ack-skipped"}
	if !equalStrings(source.acked, wantAcked) {
		t.Errorf("acked = %v, want %v", source.acked, wantAcked)
	}
	wantNacked := []string{"ack-failed"}
	if !equalStrings(source.nacked, wantNacked) {
		t.Errorf("nacked = %v, want %v", source.nacked, wantNacked)
	}

	want := subscriberCounts{Parsed: 1, Skipped: 1, Failed: 1}
	if got := sub.Counts(); got != want {
		t.Errorf("counts = %+v, want %+v", got, want)
	}
}

// A message that could not be base64-decoded arrives with nil Data. It must
// nack like any other unparseable payload rather than being acked away.
func TestProcessBatchNacksUndecodableMessage(t *testing.T) {
	source := &fakeSource{}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)

	sub.processBatch(context.Background(), []receivedMessage{{AckID: "ack-nil"}})

	if len(source.acked) != 0 {
		t.Errorf("acked = %v, want nothing acked", source.acked)
	}
	if !equalStrings(source.nacked, []string{"ack-nil"}) {
		t.Errorf("nacked = %v, want [ack-nil]", source.nacked)
	}
	if got := sub.Counts().Failed; got != 1 {
		t.Errorf("failed count = %d, want 1", got)
	}
}

// On SIGTERM the loop's context is already cancelled by the time the batch it
// was working on has to be settled. Settling on that context would abort every
// ack, and the whole batch -- already handled -- would be redelivered to the
// next instance. With --daemon-url set that is a duplicate inject on every
// non-graceful restart, which the in-memory insertId set cannot suppress.
func TestProcessBatchSettlesAfterContextCancelled(t *testing.T) {
	source := &fakeSource{recordCtxErr: true}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	sub.processBatch(ctx, []receivedMessage{
		{AckID: "ack-parsed", Data: []byte(humanPatchEntry)},
		{AckID: "ack-failed", Data: []byte(malformedEntry)},
	})

	// Both go back to the subscription. Acking the parsed one would say it was
	// handled, and on a cancelled context nothing was: the join fails at once
	// and so does the inject.
	if len(source.acked) != 0 {
		t.Errorf("acked = %v, want none: a record handled on a dead context was not handled", source.acked)
	}
	if !equalStrings(source.nacked, []string{"ack-parsed", "ack-failed"}) {
		t.Errorf("nacked = %v, want [ack-parsed ack-failed]", source.nacked)
	}
	if source.nackCtxErr != nil {
		t.Errorf("Nack ran on a cancelled context (%v); it must survive shutdown", source.nackCtxErr)
	}
	// The matching assertion for Ack is not here, and deliberately: nothing in
	// this batch is acked, so `fakeSource.Ack` records no context state to
	// assert on and the check would pass whatever settleContext did. It lives
	// in TestProcessBatchReturnsTheRestOfTheBatchOnShutdown, where the record
	// handled before the cancellation gives Ack something to carry.
}

func TestProcessBatchReturnsTheRestOfTheBatchOnShutdown(t *testing.T) {
	// The records after the one being handled when SIGTERM lands. Before this
	// was fixed they were handled on a dead context -- join fails instantly,
	// inject fails with it -- and acked anyway, so a rolling restart that
	// caught a full batch silently dropped the escalation for every surviving
	// human change in it, with no redelivery.
	const batchSize = 5

	ctx, cancel := context.WithCancel(context.Background())
	source := &fakeSource{recordCtxErr: true}

	handled := 0
	sub := newSubscriber(source, func(context.Context, AuditRecord) {
		handled++
		// SIGTERM lands while the first record is in flight.
		cancel()
	}, defaultMaxMessages, defaultBatchJoinBudget)
	defer cancel()

	messages := make([]receivedMessage, 0, batchSize)
	for i := range batchSize {
		messages = append(messages, receivedMessage{
			AckID: fmt.Sprintf("ack-%d", i),
			Data:  []byte(humanPatchEntry),
		})
	}
	sub.processBatch(ctx, messages)

	if handled != 1 {
		t.Errorf("handled %d records after cancellation, want 1: the loop kept going past SIGTERM", handled)
	}
	// The first was genuinely handled before the cancel, so it is acked.
	if !equalStrings(source.acked, []string{"ack-0"}) {
		t.Errorf("acked = %v, want [ack-0]", source.acked)
	}
	if !equalStrings(source.nacked, []string{"ack-1", "ack-2", "ack-3", "ack-4"}) {
		t.Errorf("nacked = %v, want the four unhandled records returned to the subscription", source.nacked)
	}
	// This batch is the one that settles both ways on a cancelled parent, so it
	// is where settleContext is worth asserting on: an Ack aborted by the
	// cancellation would put ack-0 -- genuinely handled, inject and all -- back
	// on the subscription for the next instance to handle again.
	if source.ackCtxErr != nil {
		t.Errorf("Ack ran on a cancelled context (%v); it must survive shutdown", source.ackCtxErr)
	}
	if source.nackCtxErr != nil {
		t.Errorf("Nack ran on a cancelled context (%v); it must survive shutdown", source.nackCtxErr)
	}
}

// Synchronous pull does not extend the ack deadline while a handler runs, and
// since T3 the handler does a network lookup per record. Without a bound on the
// batch, a slow control plane holds a hundred messages past the deadline and
// Pub/Sub redelivers the batch this process is still working on -- duplicate
// drift lines, and a duplicate inject per cycle. The guard is the deadline
// on the context the handler is given, so that is what this asserts: not that
// the lookups are fast, but that they cannot run unbounded.
func TestProcessBatchBoundsHandlingWithABudget(t *testing.T) {
	source := &fakeSource{}
	var deadline time.Time
	var ok bool
	sub := newSubscriber(source, func(ctx context.Context, _ AuditRecord) {
		deadline, ok = ctx.Deadline()
	}, defaultMaxMessages, defaultBatchJoinBudget)

	start := time.Now()
	sub.processBatch(context.Background(), []receivedMessage{{AckID: "ack-parsed", Data: []byte(humanPatchEntry)}})
	after := time.Now()

	if !ok {
		t.Fatal("the handler's context carries no deadline; a slow batch would run past the ack deadline")
	}
	// Bounded from both ends, and exactly, with no tolerance. processBatch sets
	// the deadline from its own clock reading, which lies somewhere in [start,
	// after]: so the distance from start always exceeds the budget by however
	// long parsing took, and the distance from after never reaches it. Measuring
	// the upper bound from after is what makes it hold by construction -- from
	// start it fails by microseconds, which is the bug this pair replaces, and
	// papering over that with a tolerance would let a subscriber inflate the
	// budget by most of a second and still pass.
	if left := deadline.Sub(after); left > defaultBatchJoinBudget {
		t.Errorf("handler deadline is %s past the call, want at most %s", left, defaultBatchJoinBudget)
	}
	if left := deadline.Sub(start); left <= 0 {
		t.Errorf("handler deadline is %s away, want a deadline in the future", left)
	}
}

// The budget is derived from the pull loop's context rather than replacing it.
// A context.WithTimeout(context.Background(), ...) would compile, pass the test
// above, and quietly make SIGTERM wait out the full budget on every in-flight
// batch.
//
// The cancel has to land from inside the handler, because that is the only
// place left where it proves anything. processBatch now checks the parent
// between records and stops, so a batch entered on an already-dead context
// never reaches a handler at all -- asserting from out here would pass against
// a detached handleCtx, since the guard reads the parent directly and would
// break out either way. Mid-record is the case the guard cannot cover and
// derivation is the only thing that does.
func TestProcessBatchBudgetStillHonoursShutdown(t *testing.T) {
	// A detached handleCtx never fires, so the wait needs its own end. Long
	// enough not to flake on a loaded machine, short enough that a real
	// regression fails quickly rather than sitting out the join budget.
	const cancelPropagation = 5 * time.Second

	source := &fakeSource{recordCtxErr: true}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var handlerErr error
	sub := newSubscriber(source, func(handleCtx context.Context, _ AuditRecord) {
		cancel()
		select {
		case <-handleCtx.Done():
			handlerErr = handleCtx.Err()
		case <-time.After(cancelPropagation):
		}
	}, defaultMaxMessages, defaultBatchJoinBudget)

	sub.processBatch(ctx, []receivedMessage{{AckID: "ack-parsed", Data: []byte(humanPatchEntry)}})

	if handlerErr == nil {
		t.Error("the handler's context outlived SIGTERM; the budget must derive from the loop's context, not replace it")
	}
}

// What the budget must not do is drop the records it runs out of time for. It
// bounds the batch so Pub/Sub does not redeliver it; the records after the
// expiry still have to reach the drift log unenriched, be counted, and be
// acked, because a record the detector silently discarded is a human change
// nobody ever sees. This drives a real joiner rather than a stub handler, since
// fail-open is the joiner's behaviour and asserting it anywhere else would pass
// against a subscriber that threw the expired records away.
func TestProcessBatchForwardsRecordsTheBudgetRanOutOn(t *testing.T) {
	// Never closed: every lookup in this batch waits for the context instead,
	// which is what an unreachable control plane does to a batch.
	blocked := make(chan struct{})
	getter := &stubGetter{block: blocked}
	// humanPatchEntry's cluster, so the records reach the lookup rather than
	// being routed nowhere as another cluster's.
	identity := clusterIdentity{Project: "example-project", Location: "us-central1", Cluster: "prod-1"}
	var forwarded []DriftEvent
	join := newJoiner(map[clusterIdentity]objectGetter{identity: getter}, nil, nil, nil, func(_ context.Context, e DriftEvent) {
		forwarded = append(forwarded, e)
	})
	// The joiner's own per-request timeout has to be the slower of the two, or
	// it, and not the budget, is what ends the blocked lookup -- the batch would
	// then come out failed-open whether or not processBatch honoured the budget
	// at all, and the elapsed assertion below is what notices the difference.
	join.timeout = time.Minute

	source := &fakeSource{}
	filter := newDriftFilter(NewClassifier("", ""), join.Handle, false)
	sub := newSubscriber(source, filter.Handle, defaultMaxMessages, time.Millisecond)

	start := time.Now()
	sub.processBatch(context.Background(), []receivedMessage{
		{AckID: "ack-first", Data: []byte(humanPatchEntry)},
		{AckID: "ack-second", Data: []byte(humanPatchEntry)},
	})
	elapsed := time.Since(start)

	// A thousand times the budget and a thirtieth of the default: wide enough
	// that a loaded CI runner does not redden it, narrow enough that a batch
	// falling back to defaultBatchJoinBudget cannot pass.
	if elapsed > time.Second {
		t.Errorf("processBatch took %s for a 1ms budget; the budget argument is not reaching the handler's context", elapsed)
	}
	if len(forwarded) != 2 {
		t.Fatalf("forwarded %d events, want 2: an expired budget must fail open, not drop", len(forwarded))
	}
	for i, e := range forwarded {
		if e.Outcome != joinFailed {
			t.Errorf("forwarded[%d].Outcome = %q, want %q", i, e.Outcome, joinFailed)
		}
	}
	if counts := join.Counts(); counts.Failed != 2 {
		t.Errorf("join counts = %s, want failed=2", counts)
	}
	if want := []string{"ack-first", "ack-second"}; !equalStrings(source.acked, want) {
		t.Errorf("acked = %v, want %v: an expired budget must not leave records for redelivery", source.acked, want)
	}
	if got := sub.Counts(); got.Parsed != 2 {
		t.Errorf("subscriber counts = %+v, want parsed=2", got)
	}
}

func TestRunStopsOnContextCancel(t *testing.T) {
	source := &fakeSource{batches: [][]receivedMessage{
		{{AckID: "ack-1", Data: []byte(humanPatchEntry)}},
	}}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.idleWait = time.Millisecond

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- sub.Run(ctx) }()

	// Let the loop drain the batch and reach its idle poll, then stop it.
	time.Sleep(20 * time.Millisecond)
	cancel()

	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("Run returned %v, want context.Canceled", err)
		}
	case <-time.After(time.Second):
		t.Fatal("Run did not return within a second of cancellation")
	}

	if got := sub.Counts().Parsed; got != 1 {
		t.Errorf("parsed = %d, want 1", got)
	}
	if !equalStrings(source.acked, []string{"ack-1"}) {
		t.Errorf("acked = %v, want [ack-1]", source.acked)
	}
}

// A failing subscription must not spin: the loop backs off and stays
// cancellable while it waits.
func TestRunBacksOffOnPullError(t *testing.T) {
	source := &fakeSource{pullErr: errors.New("subscription unavailable")}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()

	if err := sub.Run(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("Run returned %v, want context.DeadlineExceeded", err)
	}

	// pullBackoffInitial is a second, so within 50ms the loop gets one attempt
	// and then waits. More than a couple means it is spinning.
	if source.pulls > 2 {
		t.Errorf("pulled %d times while backing off, want at most 2", source.pulls)
	}
}

// TestRunReportsAnIdleSubscription pins the only signal a detector gives when
// its subscription delivers nothing at all. An empty Pull is not an error, so
// there is no retry line; no message means no batch-skip line; and the progress
// line is driven from driftFilter.Handle, which a record that never arrives
// never reaches. Without this branch a Log Router sink whose filter stopped
// matching reads in the pod log exactly like a fleet nobody is changing, which
// is the steady state -- so nobody looks.
func TestRunReportsAnIdleSubscription(t *testing.T) {
	var buf syncBuffer
	prev := log.Writer()
	log.SetOutput(&buf)
	t.Cleanup(func() { log.SetOutput(prev) })

	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.idleWait = time.Millisecond

	// A clock that jumps a whole interval per reading, so the branch is reached
	// without the test waiting a quarter of an hour. Read only from the loop's
	// goroutine, so the counter needs no lock.
	ticks := 0
	sub.now = func() time.Time {
		ticks++
		return time.Unix(0, 0).Add(time.Duration(ticks) * idleReportInterval)
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- sub.Run(ctx) }()

	logged := false
	for i := 0; i < 2000 && !logged; i++ {
		logged = strings.Contains(buf.String(), "idle, no messages delivered")
		if !logged {
			time.Sleep(time.Millisecond)
		}
	}
	cancel()
	<-done

	if !logged {
		t.Fatalf("no idle line after the interval elapsed; log = %q", buf.String())
	}
	// The totals are what separate "working, and quiet right now" from "never
	// received anything since it started", which is the case worth paging on.
	if !strings.Contains(buf.String(), "parsed=0 skipped=0 failed=0") {
		t.Errorf("idle line does not carry the running totals; log = %q", buf.String())
	}
}

// TestRunDoesNotReportIdleBeforeTheInterval guards the other side: the line is
// owed once an interval has passed, not on every empty poll. idlePollInterval
// is five seconds, so an unguarded report would be 17,000 lines a day saying
// nothing.
func TestRunDoesNotReportIdleBeforeTheInterval(t *testing.T) {
	var buf syncBuffer
	prev := log.Writer()
	log.SetOutput(&buf)
	t.Cleanup(func() { log.SetOutput(prev) })

	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.idleWait = time.Millisecond

	// A clock that never advances: the loop polls repeatedly and no interval
	// ever elapses.
	frozen := time.Unix(0, 0)
	sub.now = func() time.Time { return frozen }

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if err := sub.Run(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("Run returned %v, want context.DeadlineExceeded", err)
	}

	if strings.Contains(buf.String(), "idle") {
		t.Errorf("idle line printed before the interval elapsed; log = %q", buf.String())
	}
}

// TestRunIdleIntervalRestartsAfterADelivery is the case a mutation of the two
// tests above slips through: both use a subscription that delivers nothing, so
// neither notices if Run forgets to reset the interval once a batch arrives.
// Forgotten, the clock still runs from start-up, and a detector that is pulling
// records perfectly well announces itself idle a quarter of an hour in -- a
// false statement in the log, and worse than the silence it replaced, because
// it is the line an operator would act on.
func TestRunIdleIntervalRestartsAfterADelivery(t *testing.T) {
	var buf syncBuffer
	prev := log.Writer()
	log.SetOutput(&buf)
	t.Cleanup(func() { log.SetOutput(prev) })

	source := &fakeSource{batches: [][]receivedMessage{
		{{AckID: "ack-1", Data: []byte(humanPatchEntry)}},
	}}

	// The clock jumps a whole interval the moment a record is handled and then
	// stands still, so what the assertion turns on is which side of that jump
	// lastDelivery was read on -- nothing else. Both the handler and the clock
	// run on the loop's goroutine, so the flag needs no lock.
	base := time.Unix(0, 0)
	delivered := false
	sub := newSubscriber(source, func(context.Context, AuditRecord) { delivered = true }, defaultMaxMessages, defaultBatchJoinBudget)
	sub.idleWait = time.Millisecond
	sub.now = func() time.Time {
		if delivered {
			return base.Add(idleReportInterval)
		}
		return base
	}

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if err := sub.Run(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("Run returned %v, want context.DeadlineExceeded", err)
	}

	if got := sub.Counts().Parsed; got != 1 {
		t.Fatalf("parsed = %d, want 1: the batch never reached the handler", got)
	}
	if strings.Contains(buf.String(), "idle") {
		t.Errorf("reported idle after delivering a record; log = %q", buf.String())
	}
}

func TestNextBackoffCapsAtCeiling(t *testing.T) {
	tests := []struct {
		current time.Duration
		want    time.Duration
	}{
		{pullBackoffInitial, 2 * time.Second},
		{30 * time.Second, pullBackoffMax},
		{pullBackoffMax, pullBackoffMax},
	}
	for _, tc := range tests {
		if got := nextBackoff(tc.current); got != tc.want {
			t.Errorf("nextBackoff(%s) = %s, want %s", tc.current, got, tc.want)
		}
	}
}

// The budget's own validation is against Pub/Sub's maximum deadline, which is
// six times what the drift-pubsub module configures, so a budget that passes
// validation can still overrun the subscription it is pointed at. This is the
// arithmetic behind the startup warning that closes that gap.
func TestAckDeadlineWarning(t *testing.T) {
	tests := []struct {
		name     string
		budget   time.Duration
		deadline time.Duration
		wantWarn bool
	}{
		{
			// The shipped pairing: the module's deadline and the flag's default.
			name:     "default budget against the module's deadline",
			budget:   defaultBatchJoinBudget,
			deadline: 60 * time.Second,
		},
		{
			// Exactly half. The boundary is inclusive, so the default above is
			// not warned about by the check that is meant to endorse it.
			name:     "budget at exactly half the deadline",
			budget:   30 * time.Second,
			deadline: 60 * time.Second,
		},
		{
			name:     "budget one second past half",
			budget:   31 * time.Second,
			deadline: 60 * time.Second,
			wantWarn: true,
		},
		{
			// The case the ceiling lets through: valid flag, stock module.
			name:     "budget inside the ceiling but past the deadline",
			budget:   120 * time.Second,
			deadline: 60 * time.Second,
			wantWarn: true,
		},
		{
			// A subscription created outside the module carries Pub/Sub's own
			// 10s default, against which even the flag's default is too long.
			name:     "default budget against a hand-made subscription",
			budget:   defaultBatchJoinBudget,
			deadline: 10 * time.Second,
			wantWarn: true,
		},
		{
			// An operator who raised the deadline has bought the headroom, and
			// warning them would train them to ignore the line.
			name:     "raised deadline accommodates a raised budget",
			budget:   120 * time.Second,
			deadline: 600 * time.Second,
		},
		{
			// Nothing to compare against. Substituting a default here would
			// warn about a number nobody configured.
			name:     "no deadline reported",
			budget:   defaultBatchJoinBudget,
			deadline: 0,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := ackDeadlineWarning(tc.budget, tc.deadline)
			if (got != "") != tc.wantWarn {
				t.Fatalf("ackDeadlineWarning(%s, %s) = %q, want warning=%v", tc.budget, tc.deadline, got, tc.wantWarn)
			}
			// A warning an operator cannot act on is noise. Both numbers it is
			// comparing have to be in it, or the line says a budget is wrong
			// without saying what it is wrong against.
			if tc.wantWarn {
				for _, want := range []string{tc.budget.String(), tc.deadline.String()} {
					if !strings.Contains(got, want) {
						t.Errorf("warning %q does not name %s", got, want)
					}
				}
			}
		})
	}
}

// The preflight has two silent deaths and neither is reachable through
// ackDeadlineWarning: a reader that errors must still produce a line, and a
// deadline the budget fits must produce none. Deleting the comparison in
// realMain turns the check off for every install without reddening anything, so
// the comparison is tested where it now lives.
func TestAckDeadlinePreflight(t *testing.T) {
	const (
		fittingBudget = 20 * time.Second
		largeBudget   = 45 * time.Second
		moduleDefault = 60 * time.Second
	)
	probeErr := errors.New("get subscription: 403 permission denied")

	tests := []struct {
		name     string
		read     func(context.Context) (time.Duration, error)
		budget   time.Duration
		wantLine bool
		wantHas  []string
	}{
		{
			name:   "budget fits, nothing to say",
			read:   func(context.Context) (time.Duration, error) { return moduleDefault, nil },
			budget: fittingBudget,
		},
		{
			name:     "budget takes more than half",
			read:     func(context.Context) (time.Duration, error) { return moduleDefault, nil },
			budget:   largeBudget,
			wantLine: true,
			wantHas:  []string{largeBudget.String(), moduleDefault.String()},
		},
		{
			// The grant this probe needs is one roles/pubsub.subscriber does not
			// carry, so a denied probe is the ordinary case on a hand-made
			// install, not an exotic one. It has to say the budget went
			// unchecked rather than pass silently as though it had fit.
			name:     "probe denied, the budget is reported as unchecked",
			read:     func(context.Context) (time.Duration, error) { return 0, probeErr },
			budget:   largeBudget,
			wantLine: true,
			wantHas:  []string{"unchecked", probeErr.Error(), largeBudget.String()},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			deadline, got := ackDeadlinePreflight(context.Background(), tc.read, tc.budget)
			if want, err := tc.read(context.Background()); err == nil && deadline != want {
				t.Errorf("ackDeadlinePreflight(...) deadline = %s, want the %s it read", deadline, want)
			} else if err != nil && deadline != 0 {
				t.Errorf("ackDeadlinePreflight(...) deadline = %s after a failed probe, want 0", deadline)
			}
			if (got != "") != tc.wantLine {
				t.Fatalf("ackDeadlinePreflight(...) = %q, want a line=%v", got, tc.wantLine)
			}
			for _, want := range tc.wantHas {
				if !strings.Contains(got, want) {
					t.Errorf("line %q does not name %s", got, want)
				}
			}
		})
	}
}

// The probe bounds its own call rather than trusting the caller's context. A
// reader that blocks must give up at ackDeadlineProbeTimeout, not hold the first
// batch behind a slow control plane.
func TestAckDeadlinePreflightBoundsItsOwnProbe(t *testing.T) {
	var got time.Duration
	ackDeadlinePreflight(context.Background(), func(ctx context.Context) (time.Duration, error) {
		deadline, ok := ctx.Deadline()
		if !ok {
			t.Fatal("the probe's context carries no deadline; a hung subscriptions.get would block startup")
		}
		got = time.Until(deadline)
		return 0, errors.New("unused")
	}, defaultBatchJoinBudget)

	if got <= 0 || got > ackDeadlineProbeTimeout {
		t.Errorf("probe deadline is %s away, want (0, %s]", got, ackDeadlineProbeTimeout)
	}
}

// AckDeadlineSeconds is a count of seconds and the caller compares it against a
// Duration, so the conversion is the whole of what this method does beyond the
// call. Dropping the multiplication turns a stock 60-second subscription into
// 60ns, which warns every install on every boot about a deadline nobody
// configured -- and the arithmetic test above cannot see it, because it is
// handed a Duration already.
func TestPubsubSourceAckDeadlineConvertsSeconds(t *testing.T) {
	const (
		reportedSeconds = 60
		wantDeadline    = reportedSeconds * time.Second
		subscriptionID  = "projects/example-project/subscriptions/drift-audit-sub"
	)

	var gotPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"name":%q,"ackDeadlineSeconds":%d}`, subscriptionID, reportedSeconds)
	}))
	defer srv.Close()

	service, err := pubsub.NewService(context.Background(),
		option.WithEndpoint(srv.URL), option.WithoutAuthentication())
	if err != nil {
		t.Fatalf("pubsub.NewService: %v", err)
	}
	source := &pubsubSource{service: service, subscription: subscriptionID}

	got, err := source.AckDeadline(context.Background())
	if err != nil {
		t.Fatalf("AckDeadline: %v", err)
	}
	if got != wantDeadline {
		t.Errorf("AckDeadline = %s, want %s", got, wantDeadline)
	}
	// The subscription it asked about, not just the number that came back: a
	// probe reading some other subscription's deadline would compare the budget
	// against a deadline this run is not subject to.
	if !strings.Contains(gotPath, subscriptionID) {
		t.Errorf("probed %q, want a path naming %s", gotPath, subscriptionID)
	}
}

// A probe that fails has to surface the subscription it failed on. The detector
// pulls anyway, so this line is the operator's only notice, and one that named
// no subscription would not say which of a multi-subscription install was
// unreadable.
func TestPubsubSourceAckDeadlineReportsTheSubscriptionOnError(t *testing.T) {
	const subscriptionID = "projects/example-project/subscriptions/drift-audit-sub"

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, `{"error":{"code":403,"message":"permission denied"}}`, http.StatusForbidden)
	}))
	defer srv.Close()

	service, err := pubsub.NewService(context.Background(),
		option.WithEndpoint(srv.URL), option.WithoutAuthentication())
	if err != nil {
		t.Fatalf("pubsub.NewService: %v", err)
	}
	source := &pubsubSource{service: service, subscription: subscriptionID}

	if _, err := source.AckDeadline(context.Background()); err == nil {
		t.Fatal("AckDeadline returned no error on a 403; the preflight would report a zero deadline as a real one")
	} else if !strings.Contains(err.Error(), subscriptionID) {
		t.Errorf("error %q does not name %s", err, subscriptionID)
	}
}

// With the credential proxy named in the environment, newPubsubSource sends all
// four calls to the proxy's Pub/Sub route -- the URL the generated client
// builds from the endpoint the proxy contract names -- with the projected
// token, re-read after rotation, and never consults Application Default
// Credentials (pointed at a missing file here, so a fall back would fail).
func TestNewPubsubSourceThroughTheBroker(t *testing.T) {
	var (
		mu    sync.Mutex
		calls []string
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls = append(calls, r.Method+" "+r.URL.Path+" "+r.Header.Get("Authorization"))
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(r.URL.Path, ":pull"):
			fmt.Fprint(w, `{"receivedMessages":[{"ackId":"a1","message":{"messageId":"m1","data":"aGk="}}]}`)
		case r.Method == http.MethodGet:
			fmt.Fprint(w, `{"name":"projects/p/subscriptions/s","ackDeadlineSeconds":60}`)
		default:
			fmt.Fprint(w, `{}`)
		}
	}))
	defer srv.Close()

	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("token-1"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", filepath.Join(t.TempDir(), "no-such-adc.json"))
	t.Setenv(clusterprofiles.BrokerURLEnv, srv.URL)
	t.Setenv(clusterprofiles.BrokerTokenFileEnv, tokenFile)

	ctx := context.Background()
	source, err := newPubsubSource(ctx, "p", "s")
	if err != nil {
		t.Fatalf("newPubsubSource: %v", err)
	}
	if _, err := source.AckDeadline(ctx); err != nil {
		t.Fatalf("AckDeadline: %v", err)
	}
	msgs, err := source.Pull(ctx, 10)
	if err != nil || len(msgs) != 1 || string(msgs[0].Data) != "hi" {
		t.Fatalf("Pull = %+v, %v; want one message \"hi\"", msgs, err)
	}
	if err := os.WriteFile(tokenFile, []byte("token-2"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := source.Ack(ctx, []string{"a1"}); err != nil {
		t.Fatalf("Ack: %v", err)
	}
	if err := source.Nack(ctx, []string{"a1"}); err != nil {
		t.Fatalf("Nack: %v", err)
	}

	const base = "/v1/watcher/gcp/pubsub.googleapis.com/v1/projects/p/subscriptions/s"
	want := []string{
		"GET " + base + " Bearer token-1",
		"POST " + base + ":pull Bearer token-1",
		"POST " + base + ":acknowledge Bearer token-2",
		"POST " + base + ":modifyAckDeadline Bearer token-2",
	}
	mu.Lock()
	defer mu.Unlock()
	if strings.Join(calls, "\n") != strings.Join(want, "\n") {
		t.Errorf("calls:\n%s\nwant:\n%s", strings.Join(calls, "\n"), strings.Join(want, "\n"))
	}
}

// Half the pair is a broken install, not a reason to fall back to the pod's own
// Google identity.
func TestNewPubsubSourceRefusesHalfABroker(t *testing.T) {
	t.Setenv(clusterprofiles.BrokerURLEnv, "http://proxy.example.invalid:8765")
	t.Setenv(clusterprofiles.BrokerTokenFileEnv, "")
	if _, err := newPubsubSource(context.Background(), "p", "s"); err == nil ||
		!strings.Contains(err.Error(), clusterprofiles.BrokerTokenFileEnv) {
		t.Errorf("newPubsubSource error = %v, want one naming %s", err, clusterprofiles.BrokerTokenFileEnv)
	}
}

func TestNewSubscriberDefaultsMaxMessages(t *testing.T) {
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, 0, defaultBatchJoinBudget)
	if sub.maxMessages != defaultMaxMessages {
		t.Errorf("maxMessages = %d, want %d", sub.maxMessages, defaultMaxMessages)
	}
	if sub.window != defaultMaxMessages {
		t.Errorf("window = %d, want the ceiling %d", sub.window, defaultMaxMessages)
	}
}

// sizedMessage is a message with the size its serialized form would have on
// the relay, declared rather than carried: the cap arithmetic is what the
// capped source models, and 20 MiB of real padding would buy nothing.
type sizedMessage struct {
	msg  receivedMessage
	size int64
}

// oversizeRefusal is the error the generated client returns for the broker's
// refusal: a 502 whose raw body carries the broker's code.
func oversizeRefusal() error {
	return fmt.Errorf("pull sub: %w", &googleapi.Error{Code: http.StatusBadGateway, Body: `{"error":"the upstream answer could not be relayed","code":"UPSTREAM_UNRELAYABLE"}`})
}

// cappedSource models the credential broker's watcher relay in front of a
// subscription: a pull whose answer would serialize past capBytes is refused
// with the relay's 502, and Pub/Sub, which had already delivered the batch to
// the broker, holds it under its lease for leasePulls further pulls before it
// is available again. During the lease, trickle hands out one message per
// pull, the way a live subscription keeps receiving audit entries while a
// refused batch sits leased. Every delivery is counted per ack id, so a test
// can assert that nothing was handed out twice. Each pull also advances the
// clock the loop reads, by clockStep, so a test can drive the time-keyed hold.
type cappedSource struct {
	fakeSource
	capBytes   int64
	leasePulls int

	queue     []sizedMessage
	leased    []sizedMessage
	leaseLeft int
	trickle   []sizedMessage

	windows    []int64
	refusals   int
	deliveries map[string]int

	now       time.Time
	clockStep time.Duration

	// stopAfter cancels the loop once this many pulls have been made, so the
	// test can read the source without racing the goroutine running Run.
	stopAfter int
	stop      context.CancelFunc
}

func newCappedSource(capBytes int64, stopAfter int, stop context.CancelFunc) *cappedSource {
	return &cappedSource{
		capBytes:   capBytes,
		leasePulls: 1,
		deliveries: map[string]int{},
		now:        time.Date(2026, 11, 2, 12, 0, 0, 0, time.UTC),
		clockStep:  time.Minute,
		stopAfter:  stopAfter,
		stop:       stop,
	}
}

func (c *cappedSource) clock() time.Time { return c.now }

func (c *cappedSource) enqueue(prefix string, n int, size int64) {
	for i := 0; i < n; i++ {
		c.queue = append(c.queue, sizedMessage{
			msg:  receivedMessage{AckID: fmt.Sprintf("%s-%03d", prefix, i), Data: []byte(notKubernetesEntry)},
			size: size,
		})
	}
}

func (c *cappedSource) Pull(ctx context.Context, maxMessages int64) ([]receivedMessage, error) {
	c.pulls++
	c.now = c.now.Add(c.clockStep)
	c.windows = append(c.windows, maxMessages)
	if c.stopAfter > 0 && c.pulls >= c.stopAfter {
		c.stop()
	}
	if len(c.leased) > 0 {
		if c.leaseLeft == 0 {
			c.queue = append(c.leased, c.queue...)
			c.leased = nil
		} else {
			c.leaseLeft--
			if len(c.trickle) > 0 {
				c.queue = append(c.queue, c.trickle[0])
				c.trickle = c.trickle[1:]
			}
		}
	}
	n := int(maxMessages)
	if n > len(c.queue) {
		n = len(c.queue)
	}
	batch := c.queue[:n]
	var total int64
	for _, m := range batch {
		total += m.size
	}
	c.queue = c.queue[n:]
	if total > c.capBytes {
		c.refusals++
		c.leased = append([]sizedMessage(nil), batch...)
		c.leaseLeft = c.leasePulls
		return nil, oversizeRefusal()
	}
	out := make([]receivedMessage, 0, n)
	for _, m := range batch {
		c.deliveries[m.msg.AckID]++
		out = append(out, m.msg)
	}
	return out, nil
}

// runCapped runs a subscriber over source until the source stops it, with the
// loop's clock and hold set for the test, and returns the log it wrote.
func runCapped(t *testing.T, ctx context.Context, source *cappedSource, hold time.Duration) (*subscriber, string) {
	t.Helper()
	var buf syncBuffer
	prev := log.Writer()
	log.SetOutput(&buf)
	defer log.SetOutput(prev)

	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.idleWait = time.Millisecond
	sub.now = source.clock
	sub.refusalHold = hold

	done := make(chan error, 1)
	go func() { done <- sub.Run(ctx) }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("Run did not stop after the pulls were observed")
	}
	return sub, buf.String()
}

func assertDeliveredOnce(t *testing.T, source *cappedSource, want int) {
	t.Helper()
	if len(source.acked) != want {
		t.Errorf("acked %d message(s), want %d", len(source.acked), want)
	}
	for ackID, n := range source.deliveries {
		if n != 1 {
			t.Errorf("message %s delivered %d time(s), want once", ackID, n)
		}
	}
	if len(source.deliveries) != want {
		t.Errorf("%d distinct message(s) delivered, want %d", len(source.deliveries), want)
	}
}

const (
	// The issue's fixture: 100 messages totalling 20 MiB against the relay's
	// 16 MiB cap.
	fixtureMessages    = 100
	fixtureMessageSize = 200 * 1024
	fixtureRelayCap    = 16 * 1024 * 1024
	// A hold of three of the source's one-minute pulls: long enough to cover
	// the leased pull, short enough that the restore is observed.
	fixtureHold = 3 * time.Minute
)

// The issue's acceptance line, rewritten for the adaptive window: the fixture
// batch is drained within three pulls of the one refused pull, with no message
// delivered twice, and the window returns to the ceiling once the backlog is
// gone and the hold has passed.
//
// The refused pull strands its batch for one ack deadline, which this source
// models as one pull: the pull right after the refusal comes back empty. The
// window must hold at 50 through that empty pull rather than restore to 100,
// or the next deadline would see the same oversize pull refused again.
func TestRunDrainsAnOversizeBacklogByHalvingTheWindow(t *testing.T) {
	// Enough pulls to see the refusal, the leased empty pull, the two batches
	// that fit, the empty pull that restores the window, and one pull at the
	// restored ceiling.
	const pullsToObserve = 6
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	source := newCappedSource(fixtureRelayCap, pullsToObserve, cancel)
	source.enqueue("ack", fixtureMessages, fixtureMessageSize)

	sub, out := runCapped(t, ctx, source, fixtureHold)

	wantWindows := []int64{100, 50, 50, 50, 50, 100}
	if fmt.Sprint(source.windows) != fmt.Sprint(wantWindows) {
		t.Errorf("pull windows = %v, want %v", source.windows, wantWindows)
	}
	if source.refusals != 1 {
		t.Errorf("refused pulls = %d, want 1", source.refusals)
	}
	assertDeliveredOnce(t, source, fixtureMessages)
	if sub.window != defaultMaxMessages {
		t.Errorf("window after the drain = %d, want the ceiling %d", sub.window, defaultMaxMessages)
	}
	for _, want := range []string{"window halved to 50 of max-messages=100", "window restored to max-messages=100"} {
		if !strings.Contains(out, want) {
			t.Errorf("log lacks %q:\n%s", want, out)
		}
	}
}

// A live subscription keeps receiving entries while the refused batch sits
// under its lease, so the pulls in between are not all empty: one delivers a
// new message, the next is empty. An empty pull is therefore no proof that the
// refused batch has come back, and a window restored on it would ask for the
// same oversize batch again at the next deadline, forever. The hold has to be
// time-keyed: here the lease is two pulls, a message arrives during the first,
// and the window stays at 50 until the hold has passed and the backlog is gone.
func TestRunHoldsTheWindowThroughArrivalsDuringTheLease(t *testing.T) {
	// The refusal, two leased pulls (one with an arrival, one empty), the two
	// batches that fit, the empty pull that restores, and one at the ceiling.
	const pullsToObserve = 7
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	source := newCappedSource(fixtureRelayCap, pullsToObserve, cancel)
	source.enqueue("ack", fixtureMessages, fixtureMessageSize)
	source.leasePulls = 2
	source.trickle = []sizedMessage{{msg: receivedMessage{AckID: "late-000", Data: []byte(notKubernetesEntry)}, size: 1024}}

	sub, _ := runCapped(t, ctx, source, fixtureHold)

	wantWindows := []int64{100, 50, 50, 50, 50, 50, 100}
	if fmt.Sprint(source.windows) != fmt.Sprint(wantWindows) {
		t.Errorf("pull windows = %v, want %v", source.windows, wantWindows)
	}
	if source.refusals != 1 {
		t.Errorf("refused pulls = %d, want 1: the window was restored while the refused batch was still leased", source.refusals)
	}
	assertDeliveredOnce(t, source, fixtureMessages+1)
	if sub.window != defaultMaxMessages {
		t.Errorf("window after the drain = %d, want the ceiling %d", sub.window, defaultMaxMessages)
	}
}

// The floor: a refusal at a window of one leaves it at one, because a single
// message always fits under the relay's cap and no smaller pull exists.
func TestShrinkWindowFloorsAtOne(t *testing.T) {
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, 4, defaultBatchJoinBudget)
	for _, want := range []int64{2, 1, 1, 1} {
		sub.shrinkWindow(oversizeRefusal(), time.Now())
		if sub.window != want {
			t.Fatalf("window = %d, want %d", sub.window, want)
		}
	}
}

// Only the relay's refusal shrinks the window: a permission error, a plain
// transport failure, any other status, and a 502 that does not carry the
// broker's over-cap code leave it where it was.
func TestShrinkWindowIgnoresOtherErrors(t *testing.T) {
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	for _, err := range []error{
		errors.New("permission denied"),
		&googleapi.Error{Code: http.StatusServiceUnavailable, Body: `{"code":"UPSTREAM_UNRELAYABLE"}`},
		&googleapi.Error{Code: http.StatusForbidden},
		&googleapi.Error{Code: http.StatusBadGateway},
		&googleapi.Error{Code: http.StatusBadGateway, Body: `{"error":"connection reset","code":"API_RELAY_FAILED"}`},
		fmt.Errorf("pull sub: %w", &googleapi.Error{Code: http.StatusTooManyRequests}),
	} {
		sub.shrinkWindow(err, time.Now())
		if sub.window != defaultMaxMessages {
			t.Errorf("window = %d after %v, want %d", sub.window, err, defaultMaxMessages)
		}
	}
	sub.shrinkWindow(oversizeRefusal(), time.Now())
	if sub.window != defaultMaxMessages/2 {
		t.Errorf("window = %d after a wrapped refusal, want %d", sub.window, defaultMaxMessages/2)
	}
}

// An empty pull restores the window only once the hold has passed since the
// refusal; before that the refused batch may still be under its lease or its
// retry backoff, whatever the pulls in between delivered.
func TestRestoreWindowHoldsUntilTheRefusedBatchCanBeBack(t *testing.T) {
	refused := time.Date(2026, 11, 2, 12, 0, 0, 0, time.UTC)
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.refusalHold = fixtureHold
	sub.shrinkWindow(oversizeRefusal(), refused)
	for _, early := range []time.Duration{0, time.Second, fixtureHold - time.Second} {
		sub.restoreWindow(refused.Add(early))
		if sub.window != defaultMaxMessages/2 {
			t.Fatalf("window = %d on an empty pull %s after the refusal, want %d", sub.window, early, defaultMaxMessages/2)
		}
	}
	sub.restoreWindow(refused.Add(fixtureHold))
	if sub.window != defaultMaxMessages {
		t.Fatalf("window = %d once the hold passed, want %d", sub.window, defaultMaxMessages)
	}
}

// The hold is the subscription's own deadline plus the longest retry backoff
// when the startup probe read one, and the API ceilings on both when it did
// not: a shorter hold than the real redelivery time is the loop this exists
// to prevent, a longer one costs a few smaller pulls.
func TestSetAckDeadlineSizesTheHold(t *testing.T) {
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	if sub.refusalHold != pubsubMaxAckDeadline+pubsubMaxRetryBackoff {
		t.Errorf("default hold = %s, want %s", sub.refusalHold, pubsubMaxAckDeadline+pubsubMaxRetryBackoff)
	}
	sub.setAckDeadline(0)
	if sub.refusalHold != pubsubMaxAckDeadline+pubsubMaxRetryBackoff {
		t.Errorf("hold after an unread deadline = %s, want the default", sub.refusalHold)
	}
	sub.setAckDeadline(60 * time.Second)
	if sub.refusalHold != 60*time.Second+pubsubMaxRetryBackoff {
		t.Errorf("hold for a 60s deadline = %s, want %s", sub.refusalHold, 60*time.Second+pubsubMaxRetryBackoff)
	}
}

func equalStrings(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

// recordCollector gathers the records a loop running on another goroutine
// hands its handler, and runs that loop until it has handed over want.
type recordCollector struct {
	mu      sync.Mutex
	records []AuditRecord
}

func (c *recordCollector) handle(_ context.Context, r AuditRecord) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.records = append(c.records, r)
}

func (c *recordCollector) runUntil(t *testing.T, sub *subscriber, want int) []AuditRecord {
	t.Helper()
	sub.idleWait = time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- sub.Run(ctx) }()
	for {
		c.mu.Lock()
		n := len(c.records)
		c.mu.Unlock()
		if n >= want || ctx.Err() != nil {
			break
		}
		time.Sleep(time.Millisecond)
	}
	cancel()
	<-done
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]AuditRecord(nil), c.records...)
}

// The first-pull rule: a message published before this process first pulled
// successfully is backlog, whatever its age, and one published after is not.
func TestRunMarksRecordsPublishedBeforeTheFirstPullAsBacklog(t *testing.T) {
	firstPull := time.Date(2026, 10, 16, 20, 48, 15, 0, time.UTC)
	source := &fakeSource{batches: [][]receivedMessage{
		{
			{AckID: "install-tail", Data: []byte(humanPatchEntry), PublishTime: firstPull.Add(-3 * time.Minute)},
			{AckID: "just-before", Data: []byte(humanPatchEntry), PublishTime: firstPull.Add(-time.Second)},
			{AckID: "after", Data: []byte(humanPatchEntry), PublishTime: firstPull.Add(time.Second)},
			{AckID: "no-publish-time", Data: []byte(humanPatchEntry)},
		},
	}}
	collector := &recordCollector{}
	sub := newSubscriber(source, collector.handle, defaultMaxMessages, defaultBatchJoinBudget)
	sub.now = func() time.Time { return firstPull }

	want := []bool{true, true, false, false}
	handled := collector.runUntil(t, sub, len(want))
	if len(handled) != len(want) {
		t.Fatalf("handled %d record(s), want %d", len(handled), len(want))
	}
	for i, w := range want {
		if handled[i].Backlog != w {
			t.Errorf("record %d: Backlog = %t, want %t (publish time %s, first pull %s)", i, handled[i].Backlog, w, handled[i].PublishTime, firstPull)
		}
	}
	if !handled[0].PublishTime.Equal(firstPull.Add(-3 * time.Minute)) {
		t.Errorf("PublishTime = %s, want it carried from the message", handled[0].PublishTime)
	}
}

// A failed pull is not the first pull. A detector whose first attempts fail
// (an IAM grant still propagating) must start the first-pull clock at the
// pull that worked, or the records queued during the failures would be live.
func TestRunStartsTheFirstPullClockAtTheFirstSuccessfulPull(t *testing.T) {
	start := time.Date(2026, 10, 16, 20, 48, 0, 0, time.UTC)
	clock := start
	var mu sync.Mutex
	failing := &failingThenSource{fakeSource: fakeSource{batches: [][]receivedMessage{
		{{AckID: "queued", Data: []byte(humanPatchEntry), PublishTime: start.Add(30 * time.Second)}},
	}}, failures: 1, onPull: func() {
		mu.Lock()
		clock = clock.Add(time.Minute)
		mu.Unlock()
	}}
	collector := &recordCollector{}
	sub := newSubscriber(failing, collector.handle, defaultMaxMessages, defaultBatchJoinBudget)
	sub.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return clock
	}
	handled := collector.runUntil(t, sub, 1)

	if len(handled) != 1 {
		t.Fatalf("handled %d record(s), want 1", len(handled))
	}
	if !handled[0].Backlog {
		t.Error("a record published between a failed pull and the first successful one was not marked backlog")
	}
}

// failingThenSource fails its first failures pulls, then behaves as fakeSource.
type failingThenSource struct {
	fakeSource
	failures int
	onPull   func()
}

func (f *failingThenSource) Pull(ctx context.Context, maxMessages int64) ([]receivedMessage, error) {
	if f.onPull != nil {
		f.onPull()
	}
	if f.failures > 0 {
		f.failures--
		f.pulls++
		return nil, errors.New("permission denied")
	}
	return f.fakeSource.Pull(ctx, maxMessages)
}

// The age rule: after the first pull, a message that waited longer than
// backlogAge is backlog, and one that waited less is not.
func TestBacklogMarksAMessageThatWaitedPastTheMaxWait(t *testing.T) {
	firstPull := time.Date(2026, 10, 16, 20, 48, 0, 0, time.UTC)
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.firstPullAt = firstPull
	sub.pulledAt = firstPull.Add(2 * time.Hour)
	if sub.backlogAge != backlogMaxWait {
		t.Fatalf("backlogAge = %s, want backlogMaxWait (%s)", sub.backlogAge, backlogMaxWait)
	}

	published := sub.pulledAt.Add(-backlogMaxWait - time.Second)
	if !sub.backlog(published) {
		t.Errorf("a message that waited %s was not backlog", sub.pulledAt.Sub(published))
	}
	// The field, not the constant, is what the rule reads.
	sub.backlogAge = 3 * time.Hour
	if sub.backlog(published) {
		t.Errorf("a message that waited %s was backlog under a %s max wait", sub.pulledAt.Sub(published), sub.backlogAge)
	}
	sub.backlogAge = backlogMaxWait
	published = sub.pulledAt.Add(-backlogMaxWait + time.Second)
	if sub.backlog(published) {
		t.Errorf("a message that waited %s was backlog", sub.pulledAt.Sub(published))
	}
}

// Before any pull has succeeded nothing is backlog, so a test or caller that
// drives processBatch directly sees records exactly as before.
func TestBacklogIsFalseBeforeTheFirstPull(t *testing.T) {
	sub := newSubscriber(&fakeSource{}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	if sub.backlog(time.Date(2020, 1, 1, 0, 0, 0, 0, time.UTC)) {
		t.Error("backlog before the first pull")
	}
}

// The REST source carries the message's publishTime through, and a malformed
// one becomes zero rather than failing the message.
func TestPubsubSourcePullCarriesPublishTime(t *testing.T) {
	const subscriptionID = "projects/example-project/subscriptions/drift-audit-sub"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"receivedMessages":[`+
			`{"ackId":"a1","message":{"messageId":"m1","data":"e30=","publishTime":"2026-10-16T20:43:34.607524Z"}},`+
			`{"ackId":"a2","message":{"messageId":"m2","data":"e30=","publishTime":"not a time"}}]}`)
	}))
	defer srv.Close()

	service, err := pubsub.NewService(context.Background(), option.WithEndpoint(srv.URL), option.WithoutAuthentication())
	if err != nil {
		t.Fatalf("pubsub.NewService: %v", err)
	}
	source := &pubsubSource{service: service, subscription: subscriptionID}
	got, err := source.Pull(context.Background(), defaultMaxMessages)
	if err != nil {
		t.Fatalf("Pull: %v", err)
	}
	if len(got) != 2 {
		t.Fatalf("got %d message(s), want 2", len(got))
	}
	want := time.Date(2026, 10, 16, 20, 43, 34, 607524000, time.UTC)
	if !got[0].PublishTime.Equal(want) {
		t.Errorf("PublishTime = %s, want %s", got[0].PublishTime, want)
	}
	if !got[1].PublishTime.IsZero() {
		t.Errorf("malformed publishTime parsed to %s, want zero", got[1].PublishTime)
	}
}

// Run's two clocks across two pulls: the first-pull time is set once and
// kept, and the current pull's time moves, so the age rule fires on the second
// pull and the first-pull rule does not re-fire on it.
func TestRunKeepsTheFirstPullAndMovesTheCurrentPull(t *testing.T) {
	first := time.Date(2026, 10, 16, 20, 48, 0, 0, time.UTC)
	second := first.Add(time.Hour)
	var mu sync.Mutex
	clock := first
	source := &clockedSource{fakeSource: fakeSource{batches: [][]receivedMessage{
		{
			{AckID: "queued", Data: []byte(humanPatchEntry), PublishTime: first.Add(-time.Minute)},
			{AckID: "live-1", Data: []byte(humanPatchEntry), PublishTime: first.Add(time.Second)},
		},
		{
			{AckID: "stalled", Data: []byte(humanPatchEntry), PublishTime: first.Add(2 * time.Minute)},
			{AckID: "live-2", Data: []byte(humanPatchEntry), PublishTime: second.Add(-time.Minute)},
		},
	}}, afterPull: func(pulls int) {
		mu.Lock()
		defer mu.Unlock()
		if pulls == 1 {
			clock = second
		}
	}}
	collector := &recordCollector{}
	sub := newSubscriber(source, collector.handle, defaultMaxMessages, defaultBatchJoinBudget)
	sub.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return clock
	}

	want := []bool{true, false, true, false}
	handled := collector.runUntil(t, sub, len(want))
	if len(handled) != len(want) {
		t.Fatalf("handled %d record(s), want %d", len(handled), len(want))
	}
	for i, w := range want {
		if handled[i].Backlog != w {
			t.Errorf("record %d (published %s): Backlog = %t, want %t", i, handled[i].PublishTime, handled[i].Backlog, w)
		}
	}
}

// clockedSource is fakeSource with a hook run after each pull that returned
// a batch, so a test can move the clock between batches.
type clockedSource struct {
	fakeSource
	afterPull func(pulls int)
	delivered int
}

func (c *clockedSource) Pull(ctx context.Context, maxMessages int64) ([]receivedMessage, error) {
	batch, err := c.fakeSource.Pull(ctx, maxMessages)
	if len(batch) > 0 {
		c.delivered++
		if c.afterPull != nil {
			c.afterPull(c.delivered)
		}
	}
	return batch, err
}

// One hung cluster in a fleet must not spend the batch budget the healthy
// clusters' records share. Before the bench, every record naming the hung
// cluster paid the full per-request timeout, so three of them exhausted this
// budget and the healthy records behind them came out failed.
func TestProcessBatchSlowClusterDoesNotStarveTheFleet(t *testing.T) {
	const (
		slowName = "prod-1"
		budget   = 500 * time.Millisecond
	)
	blocked := make(chan struct{})
	defer close(blocked)

	entryFor := func(cluster string) []byte {
		return []byte(strings.Replace(humanPatchEntry, `"cluster_name": "prod-1"`, `"cluster_name": "`+cluster+`"`, 1))
	}
	identity := func(cluster string) clusterIdentity {
		return clusterIdentity{Project: "example-project", Location: "us-central1", Cluster: cluster}
	}
	slow := &stubGetter{block: blocked}
	clusters := map[clusterIdentity]objectGetter{
		identity(slowName): slow,
		identity("prod-2"): &stubGetter{obj: &unstructured.Unstructured{}},
		identity("prod-3"): &stubGetter{obj: &unstructured.Unstructured{}},
	}
	var forwarded []DriftEvent
	join := newJoiner(clusters, nil, nil, nil, func(_ context.Context, e DriftEvent) { forwarded = append(forwarded, e) })
	join.timeout = 200 * time.Millisecond
	join.slowLookup = 100 * time.Millisecond

	var batch []receivedMessage
	for i, cluster := range []string{slowName, "prod-2", slowName, "prod-3", slowName, "prod-2", slowName, "prod-3"} {
		batch = append(batch, receivedMessage{AckID: fmt.Sprintf("ack-%d", i), Data: entryFor(cluster)})
	}

	source := &fakeSource{}
	filter := newDriftFilter(NewClassifier("", ""), join.Handle, false)
	sub := newSubscriber(source, filter.Handle, defaultMaxMessages, budget)

	start := time.Now()
	sub.processBatch(context.Background(), batch)
	elapsed := time.Since(start)

	if len(forwarded) != len(batch) {
		t.Fatalf("forwarded %d events, want %d: no record may be dropped", len(forwarded), len(batch))
	}
	for i, e := range forwarded {
		switch {
		case e.Record.Cluster != slowName:
			if e.Outcome != joinEnriched {
				t.Errorf("forwarded[%d] (%s) = %q %v, want enriched", i, e.Record.Cluster, e.Outcome, e.LookupError)
			}
		case e.Outcome != joinFailed || e.LookupError == nil:
			t.Errorf("forwarded[%d] (slow) = %q %v, want failed with a reason", i, e.Outcome, e.LookupError)
		}
	}
	if len(slow.refs) != 1 {
		t.Errorf("slow cluster saw %d lookups, want 1", len(slow.refs))
	}
	if elapsed >= budget {
		t.Errorf("batch took %s, want under the %s budget", elapsed, budget)
	}
	if len(source.acked) != len(batch) {
		t.Errorf("acked %d, want %d", len(source.acked), len(batch))
	}
}

// The same starvation from a cluster that answers, slowly: four answers of
// 150ms spend a 500ms budget, and before slow answers benched, the healthy
// clusters' records after them came out failed. The second slow answer in a
// row benches, so the slow cluster is asked twice and both answers are kept.
func TestProcessBatchSlowAnswersDoNotStarveTheFleet(t *testing.T) {
	const budget = 500 * time.Millisecond
	entryFor := func(cluster string) []byte {
		return []byte(strings.Replace(humanPatchEntry, `"cluster_name": "prod-1"`, `"cluster_name": "`+cluster+`"`, 1))
	}
	identity := func(cluster string) clusterIdentity {
		return clusterIdentity{Project: "example-project", Location: "us-central1", Cluster: cluster}
	}
	slow := &slowAnswerGetter{delay: 150 * time.Millisecond}
	clusters := map[clusterIdentity]objectGetter{
		identity("prod-1"): slow,
		identity("prod-2"): &stubGetter{obj: &unstructured.Unstructured{}},
		identity("prod-3"): &stubGetter{obj: &unstructured.Unstructured{}},
	}
	var forwarded []DriftEvent
	join := newJoiner(clusters, nil, nil, nil, func(_ context.Context, e DriftEvent) { forwarded = append(forwarded, e) })
	join.timeout = time.Second
	join.slowLookup = 100 * time.Millisecond

	var batch []receivedMessage
	for i, cluster := range []string{"prod-1", "prod-1", "prod-1", "prod-1", "prod-2", "prod-3"} {
		batch = append(batch, receivedMessage{AckID: fmt.Sprintf("ack-%d", i), Data: entryFor(cluster)})
	}
	filter := newDriftFilter(NewClassifier("", ""), join.Handle, false)
	sub := newSubscriber(&fakeSource{}, filter.Handle, defaultMaxMessages, budget)
	sub.processBatch(context.Background(), batch)

	if len(forwarded) != len(batch) {
		t.Fatalf("forwarded %d events, want %d", len(forwarded), len(batch))
	}
	for _, e := range forwarded[:2] {
		if e.Outcome != joinEnriched {
			t.Errorf("slow answer's own record = %q, want enriched", e.Outcome)
		}
	}
	if slow.calls != slowAnswerStrikes {
		t.Errorf("slow cluster saw %d lookups, want %d", slow.calls, slowAnswerStrikes)
	}
	for _, e := range forwarded[4:] {
		if e.Outcome != joinEnriched {
			t.Errorf("%s record = %q %v, want enriched", e.Record.Cluster, e.Outcome, e.LookupError)
		}
	}
}

// #1936: a subscription that does not exist, or a missing subscriber grant,
// fails every pull. Past the first-pull deadline Run gives up with a
// *noPullError, which main turns into exitNoPull, so the entrypoint's ALERT can
// fire instead of the detector retrying for the life of the pod.
func TestRunGivesUpWhenNoPullSucceedsWithinTheDeadline(t *testing.T) {
	clock := time.Date(2026, 12, 8, 0, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	notFound := errors.New("pull projects/p/subscriptions/s: NotFound")
	source := &fakeSource{pullErr: notFound}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.firstPullDeadline = 10 * time.Minute
	// Each reading of the clock moves it on three minutes, so the deadline
	// passes after a few pulls rather than ten real minutes.
	sub.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		clock = clock.Add(3 * time.Minute)
		return clock
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	err := sub.Run(ctx)

	var noPull *noPullError
	if !errors.As(err, &noPull) {
		t.Fatalf("Run returned %v, want a *noPullError", err)
	}
	if !errors.Is(err, notFound) {
		t.Errorf("the error %q does not carry the last pull's error", err)
	}
	if got := exitStatus(fmt.Errorf("subscriber: %w", err)); got != exitNoPull {
		t.Errorf("exitStatus = %d through realMain's wrapping, want exitNoPull (%d)", got, exitNoPull)
	}
}

// Once one pull has succeeded the subscription and the grant exist, so a later
// outage is retried as before: restarting a detector mid-backlog would cost
// redeliveries and say nothing new.
func TestRunKeepsRetryingAfterTheFirstSuccessfulPull(t *testing.T) {
	clock := time.Date(2026, 12, 8, 0, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	source := &succeedingThenFailingSource{}
	sub := newSubscriber(source, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.firstPullDeadline = time.Minute
	sub.idleWait = 0
	sub.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		clock = clock.Add(time.Hour)
		return clock
	}

	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	if err := sub.Run(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("Run returned %v, want context.DeadlineExceeded: a failure after a successful pull must not end the run", err)
	}
	if source.pulls < 2 {
		t.Errorf("pulled %d times, want the successful pull and at least one failure after it", source.pulls)
	}
}

// Zero turns the deadline off: the loop retries until it is cancelled, as it
// did before the deadline existed.
func TestRunWithoutADeadlineRetriesUntilCancelled(t *testing.T) {
	clock := time.Date(2026, 12, 8, 0, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	sub := newSubscriber(&fakeSource{pullErr: errors.New("PermissionDenied")}, func(context.Context, AuditRecord) {}, defaultMaxMessages, defaultBatchJoinBudget)
	sub.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		clock = clock.Add(24 * time.Hour)
		return clock
	}

	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if err := sub.Run(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("Run returned %v with no deadline set, want context.DeadlineExceeded", err)
	}
}

// succeedingThenFailingSource answers its first pull with nothing, which is a
// success, and fails every pull after it.
type succeedingThenFailingSource struct {
	fakeSource
}

func (s *succeedingThenFailingSource) Pull(ctx context.Context, maxMessages int64) ([]receivedMessage, error) {
	s.pulls++
	if s.pulls == 1 {
		return nil, nil
	}
	return nil, errors.New("Unavailable")
}
