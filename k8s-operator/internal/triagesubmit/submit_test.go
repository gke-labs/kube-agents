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

package triagesubmit

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeBus answers each Request with the next scripted step; a step with err
// set fails the try as a lost reply would.
type fakeBus struct {
	mu    sync.Mutex
	steps []busStep
	sent  [][]byte
	srcs  []string
	dls   []time.Duration
}

type busStep struct {
	reply string
	err   error
}

func (b *fakeBus) Request(ctx context.Context, source string, data []byte) ([]byte, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.sent = append(b.sent, append([]byte(nil), data...))
	b.srcs = append(b.srcs, source)
	if dl, ok := ctx.Deadline(); ok {
		b.dls = append(b.dls, time.Until(dl))
	}
	if len(b.steps) == 0 {
		return nil, errors.New("fakeBus: no step left")
	}
	s := b.steps[0]
	b.steps = b.steps[1:]
	if s.err != nil {
		return nil, s.err
	}
	return []byte(s.reply), nil
}

func (b *fakeBus) count() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return len(b.sent)
}

func noSleep(waits *[]time.Duration) func(context.Context, time.Duration) error {
	return func(_ context.Context, d time.Duration) error {
		*waits = append(*waits, d)
		return nil
	}
}

func sampleSubmission() Submission {
	return Submission{
		Source:     SourceEventWatcher,
		Kind:       KindK8sEvent,
		SessionID:  "evt-abc123",
		Prompt:     "Triage the CrashLoopBackOff of pod web-1 in namespace shop.",
		Parameters: map[string]string{"cluster": "prod-1"},
		Alert:      &Alert{Status: "posted", GatewayHeld: true, Platform: "slack", ChatID: "C1", ThreadID: "1700.1"},
	}
}

func decodeSubmit(t *testing.T, raw []byte) triggerSubmit {
	t.Helper()
	var s triggerSubmit
	if err := json.Unmarshal(raw, &s); err != nil {
		t.Fatalf("decode submit: %v", err)
	}
	return s
}

func TestSubmitSendsTheWatchersOwnTaskUnderTheSessionKey(t *testing.T) {
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
	sub := &Submitter{Bus: bus}
	res := sub.Submit(context.Background(), sampleSubmission())
	if res.TaskID != "t-1" || res.Err != nil {
		t.Fatalf("result %+v, want task t-1", res)
	}
	if bus.srcs[0] != SourceEventWatcher {
		t.Errorf("source %q", bus.srcs[0])
	}
	got := decodeSubmit(t, bus.sent[0])
	if got.Trigger != (triggerClaim{Name: "event-watcher/k8s-event", Origin: "builtin"}) {
		t.Errorf("trigger %+v", got.Trigger)
	}
	if got.IdempotencyKey != "event-watcher/k8s-event/evt-abc123" || got.Profile != Profile {
		t.Errorf("key %q profile %q", got.IdempotencyKey, got.Profile)
	}
	if got.Delivery != (delivery{Mode: "thread", JobKey: "event-watcher-triage", Platform: "slack", ChatID: "C1", ThreadID: "1700.1"}) {
		t.Errorf("delivery %+v, want the alert's thread", got.Delivery)
	}
	if bus.dls[0] > submitTryTimeout || bus.dls[0] <= 0 {
		t.Errorf("try deadline %v, want at most %v", bus.dls[0], submitTryTimeout)
	}
}

// TestDeliveryIsTheAlertsThreadOrNone: a thread only when the gate named all
// of it, local on a headless install, and otherwise no delivery at all. Never
// chat: the gateway posts an event trigger's chat run nowhere
// (deliversRunReport), so it would be a run whose result nobody sees.
func TestDeliveryIsTheAlertsThreadOrNone(t *testing.T) {
	held := func(p, c, th string) *Alert {
		return &Alert{Status: "posted", GatewayHeld: true, Platform: p, ChatID: c, ThreadID: th}
	}
	none := delivery{}
	for _, c := range []struct {
		name  string
		alert *Alert
		want  delivery // zero: no delivery
	}{
		{"no alert", nil, none},
		{"headless", &Alert{Status: AlertStatusHeadless}, delivery{Mode: modeLocal, JobKey: "event-watcher-triage"}},
		{"slack thread", held("slack", "C1", "1700.1"), delivery{Mode: modeThread, JobKey: "event-watcher-triage", Platform: "slack", ChatID: "C1", ThreadID: "1700.1"}},
		{"google chat thread", held("google_chat", "spaces/A", "spaces/A/threads/B"), delivery{Mode: modeThread, JobKey: "event-watcher-triage", Platform: "google_chat", ChatID: "spaces/A", ThreadID: "spaces/A/threads/B"}},
		{"not gateway held (queued)", &Alert{Status: "queued", Platform: "slack", ChatID: "C1", ThreadID: "1700.1"}, none},
		{"thread but no platform (store before the platform field)", &Alert{Status: "posted", GatewayHeld: true, ThreadID: "1700.1"}, none},
		{"thread but no chat id", &Alert{Status: "posted", GatewayHeld: true, Platform: "slack", ThreadID: "1700.1"}, none},
		{"teams thread", held("teams", "19:x", "t1"), delivery{Mode: modeThread, JobKey: "event-watcher-triage", Platform: "teams", ChatID: "19:x", ThreadID: "t1"}},
		{"a platform with no thread delivery", held("discord", "c1", "t1"), none},
		{"padded chat id", held("slack", " C1", "1700.1"), none},
		{"control character in thread", held("slack", "C1", "17\n00"), none},
		{"over-long thread", held("slack", "C1", strings.Repeat("x", threadTargetMaxLen+1)), none},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := sampleSubmission()
			s.Alert = c.alert
			got, ok := s.delivery()
			if why := s.noDelivery(); ok != (c.want != none) || (why == "") != ok {
				t.Fatalf("delivery ok=%v noDelivery=%q, want ok=%v", ok, why, c.want != none)
			}
			if ok && got != c.want {
				t.Errorf("delivery %+v, want %+v", got, c.want)
			}
		})
	}
}

// TestASubmissionWithNoDeliveryIsNeverSent: Submit itself refuses to send one,
// whatever its caller checked.
func TestASubmissionWithNoDeliveryIsNeverSent(t *testing.T) {
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
	s := sampleSubmission()
	s.Alert = &Alert{Status: "posted", GatewayHeld: true, Platform: "discord", ChatID: "c1", ThreadID: "t1"}
	res := (&Submitter{Bus: bus}).Submit(context.Background(), s)
	if !errors.Is(res.Err, ErrNoDelivery) || res.Submitted() || bus.count() != 0 {
		t.Fatalf("result %+v after %d sends, want ErrNoDelivery and nothing sent", res, bus.count())
	}
}

func TestSubmitRetriesUnavailableAndLostRepliesWithTheSameKey(t *testing.T) {
	bus := &fakeBus{steps: []busStep{
		{reply: `{"refused":{"reason":"unavailable"}}`},
		{err: context.DeadlineExceeded},
		{reply: `{"taskId":"t-9"}`},
	}}
	var waits []time.Duration
	sub := &Submitter{Bus: bus, sleep: noSleep(&waits)}
	res := sub.Submit(context.Background(), sampleSubmission())
	if res.TaskID != "t-9" {
		t.Fatalf("result %+v, want t-9 on the third try", res)
	}
	if bus.count() != 3 {
		t.Fatalf("%d tries, want 3", bus.count())
	}
	for i := 1; i < 3; i++ {
		if string(bus.sent[i]) != string(bus.sent[0]) {
			t.Errorf("try %d sent a different submission", i+1)
		}
	}
	if len(waits) != 2 || waits[0] != submitBackoff[0] || waits[1] != submitBackoff[1] {
		t.Errorf("backoffs %v, want %v", waits, submitBackoff)
	}
}

func TestSubmitStopsAfterThreeTries(t *testing.T) {
	bus := &fakeBus{steps: []busStep{{err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}, {reply: `{"taskId":"never"}`}}}
	var waits []time.Duration
	res := (&Submitter{Bus: bus, sleep: noSleep(&waits)}).Submit(context.Background(), sampleSubmission())
	if res.Err == nil || res.Submitted() || bus.count() != submitTries {
		t.Fatalf("result %+v after %d tries, want an error after %d", res, bus.count(), submitTries)
	}
}

func TestSubmitReturnsOtherRefusalsAtOnce(t *testing.T) {
	for _, reason := range []string{RefusedRateLimited, "invalid", "profile_unknown", "tier_not_allowed"} {
		bus := &fakeBus{steps: []busStep{{reply: `{"refused":{"reason":"` + reason + `","detail":"d"}}`}}}
		var waits []time.Duration
		res := (&Submitter{Bus: bus, sleep: noSleep(&waits)}).Submit(context.Background(), sampleSubmission())
		if res.Refusal != reason || res.Detail != "d" || bus.count() != 1 || len(waits) != 0 {
			t.Errorf("%s: result %+v after %d tries", reason, res, bus.count())
		}
	}
}

func TestSubmitRefusesWhatTheGatewayWouldBeforeSending(t *testing.T) {
	long := strings.Repeat("é", promptMaxChars) // 16384 characters, twice as many bytes
	for _, c := range []struct {
		name   string
		mutate func(*Submission)
		ok     bool
	}{
		{"prompt at the character limit", func(s *Submission) { s.Prompt = long }, true},
		{"prompt over it", func(s *Submission) { s.Prompt = long + "x" }, false},
		{"blank prompt", func(s *Submission) { s.Prompt = "  \n" }, false},
		{"session with a slash", func(s *Submission) { s.SessionID = "a/b" }, false},
		{"empty session", func(s *Submission) { s.SessionID = "" }, false},
		{"session of dots", func(s *Submission) { s.SessionID = ".." }, false},
		{"session over 128", func(s *Submission) { s.SessionID = strings.Repeat("a", 129) }, false},
		{"parameter value with a slash", func(s *Submission) { s.Parameters = map[string]string{"cluster": "a/b"} }, false},
		{"parameter value over 128", func(s *Submission) { s.Parameters = map[string]string{"cluster": strings.Repeat("a", 129)} }, false},
		{"upper-case parameter name", func(s *Submission) { s.Parameters = map[string]string{"Cluster": "a"} }, false},
		{"seventeen parameters", func(s *Submission) {
			s.Parameters = map[string]string{}
			for i := 0; i < 17; i++ {
				s.Parameters["p"+string(rune('a'+i))] = "v"
			}
		}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := sampleSubmission()
			c.mutate(&s)
			bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t"}`}}}
			res := (&Submitter{Bus: bus}).Submit(context.Background(), s)
			if c.ok != (res.Err == nil) {
				t.Fatalf("result %+v, want ok=%v", res, c.ok)
			}
			if !c.ok && bus.count() != 0 {
				t.Errorf("sent a submission the gateway would refuse")
			}
		})
	}
}

func TestSubmitWorstCaseIsBounded(t *testing.T) {
	if got := SubmitWorstCase(); got != 36*time.Second {
		t.Errorf("worst case %v, want 36s (3 x 10s tries, 2s and 4s backoff)", got)
	}
}
