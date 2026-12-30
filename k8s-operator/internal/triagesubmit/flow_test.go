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
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

// fakeStore serves the gate routes and records what the watcher called.
type fakeStore struct {
	mu        sync.Mutex
	calls     []string
	bodies    []string
	features  []string
	gateReply string
	status    int
	header    http.Header
}

func (s *fakeStore) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, _ := io.ReadAll(r.Body)
	s.calls = append(s.calls, r.URL.Path)
	s.bodies = append(s.bodies, string(b))
	s.features = append(s.features, r.Header.Get(featuresHeader))
	if r.Header.Get("Authorization") != "Bearer k" {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	if r.URL.Path == gatePath {
		for k, v := range s.header {
			w.Header()[k] = v
		}
		if s.status != 0 {
			w.WriteHeader(s.status)
		}
		_, _ = io.WriteString(w, s.gateReply)
		return
	}
	_, _ = io.WriteString(w, `{}`)
}

func (s *fakeStore) routeCalls() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []string
	for i, c := range s.calls {
		if c != gatePath {
			out = append(out, c+" "+s.bodies[i])
		}
	}
	return out
}

func newFlow(t *testing.T, bus Requester, store *fakeStore) (*Flow, *fakeClock) {
	t.Helper()
	srv := httptest.NewServer(store)
	t.Cleanup(srv.Close)
	clk := &fakeClock{t: time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)}
	var waits []time.Duration
	return &Flow{
		Gate:      &GateClient{BaseURL: srv.URL, Bearer: "k", Features: WatcherFeatureSubmitTriage},
		Submitter: &Submitter{Bus: bus, sleep: noSleep(&waits)},
		Record:    NewRecord(16, RecordTTL(time.Hour), clk.now),
		Now:       clk.now,
	}, clk
}

func allow(row string) Answer {
	return Answer{Decision: DecisionAllow, LedgerRowID: row, SessionID: "evt-abc123",
		Alert: &Alert{Status: "posted", GatewayHeld: true, Platform: "slack", ChatID: "C1", ThreadID: "1700.1"}}
}

func TestFlowSubmitsThenTellsTheStoreTheTask(t *testing.T) {
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
	store := &fakeStore{}
	f, clk := newFlow(t, bus, store)
	out, err := f.Run(context.Background(), allow("42"), sampleSubmission(), clk.t)
	if err != nil || out.Route != RouteStarted || out.RouteStatus != http.StatusOK || out.RouteErr != nil {
		t.Fatalf("outcome %+v err %v", out, err)
	}
	if got := store.routeCalls(); len(got) != 1 || got[0] != `/v1/triage-gate/42/started {"task_id":"t-1"}` {
		t.Errorf("store calls %q", got)
	}
	d := decodeSubmit(t, bus.sent[0]).Delivery
	if d.Mode != modeThread || d.ThreadID != "1700.1" {
		t.Errorf("delivery %+v, want the alert's thread", d)
	}
	if e, ok := f.Record.Lookup(42); !ok || e.Reply != ReplySubmitted || e.TaskID != "t-1" || !e.GatedAt.Equal(clk.t) {
		t.Errorf("record %+v %v", e, ok)
	}
}

func TestAReplayedAllowIsOneRun(t *testing.T) {
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}, {reply: `{"taskId":"t-other"}`}}}
	store := &fakeStore{}
	f, clk := newFlow(t, bus, store)
	if _, err := f.Run(context.Background(), allow("42"), sampleSubmission(), clk.t); err != nil {
		t.Fatal(err)
	}
	out, err := f.Run(context.Background(), allow("42"), sampleSubmission(), clk.t)
	if err != nil || !out.Replayed {
		t.Fatalf("second run %+v %v, want a replay", out, err)
	}
	if bus.count() != 1 {
		t.Errorf("%d submissions for one row, want 1", bus.count())
	}
	calls := store.routeCalls()
	if len(calls) != 2 || calls[0] != calls[1] {
		t.Errorf("store calls %q, want the same /started twice", calls)
	}
}

func TestADifferentRowForTheSameSessionSendsTheSameKey(t *testing.T) {
	// The store replays an allow for a second event with the same fingerprint
	// under the pending row's session; even when the watcher has no record of
	// it (restart), the gateway sees the same idempotency key.
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}, {reply: `{"taskId":"t-1"}`}}}
	f, clk := newFlow(t, bus, &fakeStore{})
	_, _ = f.Run(context.Background(), allow("42"), sampleSubmission(), clk.t)
	f.Record = NewRecord(16, time.Hour, clk.now) // restart
	_, _ = f.Run(context.Background(), allow("42"), sampleSubmission(), clk.t)
	if k0, k1 := decodeSubmit(t, bus.sent[0]).IdempotencyKey, decodeSubmit(t, bus.sent[1]).IdempotencyKey; k0 != k1 {
		t.Errorf("keys %q and %q differ", k0, k1)
	}
}

func TestFlowHandsTheRowBackOnARefusalOrNoAnswer(t *testing.T) {
	for _, c := range []struct {
		name    string
		steps   []busStep
		reply   string
		refusal string
		wantErr bool
	}{
		{"invalid", []busStep{{reply: `{"refused":{"reason":"invalid"}}`}}, ReplyRefused, "invalid", false},
		{"rate limited", []busStep{{reply: `{"refused":{"reason":"rate_limited"}}`}}, ReplyRefused, "rate_limited", false},
		{"unavailable every try", []busStep{
			{reply: `{"refused":{"reason":"unavailable"}}`}, {reply: `{"refused":{"reason":"unavailable"}}`}, {reply: `{"refused":{"reason":"unavailable"}}`},
		}, ReplyRefused, "unavailable", false},
		{"no reply", []busStep{{err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}}, ReplyNone, "", true},
	} {
		t.Run(c.name, func(t *testing.T) {
			store := &fakeStore{}
			bus := &fakeBus{steps: c.steps}
			f, clk := newFlow(t, bus, store)
			out, err := f.Run(context.Background(), allow("7"), sampleSubmission(), clk.t)
			// Every try is the thread delivery: a refusal is never resent
			// as chat, a run the gateway would post nowhere.
			if bus.count() != len(c.steps) {
				t.Errorf("%d sends, want %d", bus.count(), len(c.steps))
			}
			for i, raw := range bus.sent {
				if d := decodeSubmit(t, raw).Delivery; d.Mode != modeThread {
					t.Errorf("send %d delivery %+v, want the thread on every try", i+1, d)
				}
			}
			if (err != nil) != c.wantErr {
				t.Errorf("err %v", err)
			}
			if out.Route != RouteLegacy || out.Entry.Reply != c.reply || out.Entry.Refusal != c.refusal {
				t.Errorf("outcome %+v", out)
			}
			if got := store.routeCalls(); len(got) != 1 || got[0] != "/v1/triage-gate/7/legacy {}" {
				t.Errorf("store calls %q", got)
			}
		})
	}
}

// TestAnAlertThatCannotThreadIsHandedBackUnsubmitted: with no thread to
// deliver into, nothing is submitted (a chat run would post nowhere) and the
// row goes back with /legacy, so the store's own start triages it.
func TestAnAlertThatCannotThreadIsHandedBackUnsubmitted(t *testing.T) {
	for _, c := range []struct {
		name  string
		alert *Alert
		why   string
	}{
		{"no alert", nil, "no alert in the answer"},
		{"no chat id (a store before the gate named it)", &Alert{Status: "posted", GatewayHeld: true, Platform: "slack", ThreadID: "1700.1"}, "chat or thread not a plain target"},
		{"no platform", &Alert{Status: "posted", GatewayHeld: true, ThreadID: "1700.1"}, "no platform in the answer"},
		{"queued, not gateway held", &Alert{Status: "queued", Platform: "slack", ChatID: "C1", ThreadID: "1700.1"}, "alert queued, not held by the gateway"},
		{"a platform with no thread delivery", &Alert{Status: "posted", GatewayHeld: true, Platform: "discord", ChatID: "c1", ThreadID: "t1"}, "no thread delivery on discord"},
	} {
		t.Run(c.name, func(t *testing.T) {
			store := &fakeStore{}
			bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
			f, clk := newFlow(t, bus, store)
			ans := allow("8")
			ans.Alert = c.alert
			out, err := f.Run(context.Background(), ans, sampleSubmission(), clk.t)
			if err != nil || out.Route != RouteLegacy || out.Entry.Reply != ReplyNoDelivery || out.Entry.Refusal != c.why {
				t.Fatalf("outcome %+v err %v", out, err)
			}
			if bus.count() != 0 {
				t.Errorf("%d submissions, want none", bus.count())
			}
			if got := store.routeCalls(); len(got) != 1 || got[0] != "/v1/triage-gate/8/legacy {}" {
				t.Errorf("store calls %q", got)
			}
			if e, ok := f.Record.Lookup(8); !ok || e.Reply != ReplyNoDelivery || e.TaskID != "" {
				t.Errorf("record %+v %v", e, ok)
			}
		})
	}
}

// TestATeamsAlertsRunGoesIntoItsThread: the gateway delivers into a Teams
// thread, so a Teams alert held by the gateway is submitted with its thread
// and started, not handed back.
func TestATeamsAlertsRunGoesIntoItsThread(t *testing.T) {
	store := &fakeStore{}
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
	f, clk := newFlow(t, bus, store)
	ans := allow("6")
	ans.Alert = &Alert{Status: "posted", GatewayHeld: true, Platform: "teams", ChatID: "19:x@thread.tacv2", ThreadID: "1700000000001"}
	out, err := f.Run(context.Background(), ans, sampleSubmission(), clk.t)
	if err != nil || out.Route != RouteStarted || bus.count() != 1 {
		t.Fatalf("outcome %+v err %v after %d sends", out, err, bus.count())
	}
	d := decodeSubmit(t, bus.sent[0]).Delivery
	if d.Mode != modeThread || d.Platform != "teams" || d.ChatID != "19:x@thread.tacv2" || d.ThreadID != "1700000000001" {
		t.Errorf("delivery %+v, want the alert's Teams thread", d)
	}
	if got := store.routeCalls(); len(got) != 1 || got[0] != `/v1/triage-gate/6/started {"task_id":"t-1"}` {
		t.Errorf("store calls %q", got)
	}
}

// TestAHeadlessAlertIsSubmittedLocal: an install with no chat surface keeps
// the result local; that is a delivery, so the run is submitted.
func TestAHeadlessAlertIsSubmittedLocal(t *testing.T) {
	store := &fakeStore{}
	bus := &fakeBus{steps: []busStep{{reply: `{"taskId":"t-1"}`}}}
	f, clk := newFlow(t, bus, store)
	ans := allow("5")
	ans.Alert = &Alert{Status: AlertStatusHeadless}
	out, err := f.Run(context.Background(), ans, sampleSubmission(), clk.t)
	if err != nil || out.Route != RouteStarted || bus.count() != 1 {
		t.Fatalf("outcome %+v err %v after %d sends", out, err, bus.count())
	}
	if d := decodeSubmit(t, bus.sent[0]).Delivery; d.Mode != modeLocal {
		t.Errorf("delivery %+v, want local", d)
	}
}

func TestFlowFinishesWellInsideTheStoresExpiry(t *testing.T) {
	const expiry = 15 * time.Minute
	if w := FlowWorstCase(); w > expiry/10 {
		t.Fatalf("worst case %v; the store expires a row after %v", w, expiry)
	}
	// And it holds the bound: a bus that never answers still reaches /legacy
	// with the whole run under one deadline no later than the worst case.
	bus := &fakeBus{steps: []busStep{{err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}, {err: context.DeadlineExceeded}}}
	store := &fakeStore{}
	f, clk := newFlow(t, bus, store)
	_, _ = f.Run(context.Background(), allow("9"), sampleSubmission(), clk.t)
	for i, dl := range bus.dls {
		if dl > submitTryTimeout {
			t.Errorf("try %d deadline %v", i+1, dl)
		}
	}
	if got := store.routeCalls(); len(got) != 1 {
		t.Errorf("store calls %q, want one /legacy", got)
	}
}

func TestFlowRefusesAnythingButAnAllow(t *testing.T) {
	bus := &fakeBus{}
	f, clk := newFlow(t, bus, &fakeStore{})
	for _, a := range []Answer{{Decision: DecisionFolded}, {Decision: DecisionAllow, LedgerRowID: "x", SessionID: "evt-abc123"}} {
		if _, err := f.Run(context.Background(), a, sampleSubmission(), clk.t); err == nil {
			t.Errorf("answer %+v ran", a)
		}
	}
	if bus.count() != 0 {
		t.Errorf("submitted without an allow")
	}
}

func TestGateAnswersAndErrors(t *testing.T) {
	allowJSON, _ := json.Marshal(allow("42"))
	for _, c := range []struct {
		name      string
		store     *fakeStore
		decision  string
		permanent bool
		deciding  bool
		counts    bool
		other     bool
	}{
		{name: "allow", store: &fakeStore{gateReply: string(allowJSON)}, decision: DecisionAllow},
		{name: "folded", store: &fakeStore{gateReply: `{"decision":"folded","duplicate_of":"s0"}`}, decision: DecisionFolded},
		{name: "unknown decision", store: &fakeStore{gateReply: `{"decision":"maybe"}`}, other: true},
		{name: "replayed allow for the pending row's session", store: &fakeStore{gateReply: `{"decision":"allow","ledger_row_id":"1","session_id":"evt-other"}`}, decision: DecisionAllow},
		{name: "allow with no session", store: &fakeStore{gateReply: `{"decision":"allow","ledger_row_id":"1"}`}, other: true},
		{name: "allow with no row", store: &fakeStore{gateReply: `{"decision":"allow","session_id":"evt-abc123"}`}, other: true},
		{name: "bad request", store: &fakeStore{status: 400, gateReply: `{"detail":"count"}`}, permanent: true},
		{name: "payload too large", store: &fakeStore{status: 413, gateReply: `{"detail":"too large"}`}, permanent: true},
		{name: "deciding", store: &fakeStore{status: 503, gateReply: `{"detail":{"reason":"deciding"}}`, header: http.Header{"Retry-After": {"30"}}}, deciding: true},
		{name: "failed", store: &fakeStore{status: 503, gateReply: `{"detail":{"reason":"failed"}}`}, counts: true},
		{name: "rate limited", store: &fakeStore{status: 429}, counts: true},
	} {
		t.Run(c.name, func(t *testing.T) {
			srv := httptest.NewServer(c.store)
			defer srv.Close()
			g := &GateClient{BaseURL: srv.URL, Bearer: "k", Features: "policy-filtered," + WatcherFeatureSubmitTriage}
			ans, err := g.Gate(context.Background(), "evt-abc123", map[string]any{"count": 3, "uid": "u-1"})
			if c.store.features[0] != g.Features {
				t.Errorf("features header %q", c.store.features[0])
			}
			var req gateRequest
			if json.Unmarshal([]byte(c.store.bodies[0]), &req) != nil || req.SessionID != "evt-abc123" || req.Message != `{"count":3,"uid":"u-1"}` {
				t.Errorf("request %q", c.store.bodies[0])
			}
			switch {
			case c.decision != "":
				if err != nil || ans.Decision != c.decision {
					t.Fatalf("answer %+v err %v", ans, err)
				}
			case c.other:
				if err == nil {
					t.Fatalf("answer %+v accepted", ans)
				}
				if _, ok := err.(*GateError); ok {
					t.Errorf("a malformed 200 is not a GateError: %v", err)
				}
			default:
				ge, ok := err.(*GateError)
				if !ok {
					t.Fatalf("err %v, want a GateError", err)
				}
				if ge.Permanent() != c.permanent || ge.Deciding != c.deciding || ge.CountsAgainstStore() != c.counts {
					t.Errorf("gate error %+v: permanent %v deciding %v counts %v", ge, ge.Permanent(), ge.Deciding, ge.CountsAgainstStore())
				}
				if c.deciding && ge.RetryAfter != "30" {
					t.Errorf("retry-after %q", ge.RetryAfter)
				}
			}
		})
	}
}

func TestRoutesTreat404And409AsAnswers(t *testing.T) {
	for _, status := range []int{200, 404, 409, 500} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(status) }))
		g := &GateClient{BaseURL: srv.URL, Bearer: "k"}
		st, err := g.Legacy(context.Background(), 5)
		srv.Close()
		if int(st) != status || (err != nil) != (status == 500) {
			t.Errorf("status %d: got %d err %v", status, st, err)
		}
	}
}

func TestConfigFromEnv(t *testing.T) {
	env := func(m map[string]string) func(string) string { return func(k string) string { return m[k] } }
	if _, ok, err := ConfigFromEnv(env(nil)); ok || err != nil {
		t.Errorf("unset: ok %v err %v", ok, err)
	}
	if _, ok, err := ConfigFromEnv(env(map[string]string{EnvSubmit: "true", EnvNATSURL: "tls://n:4222"})); ok || err == nil {
		t.Errorf("partial: ok %v err %v", ok, err)
	}
	cfg, ok, err := ConfigFromEnv(env(map[string]string{EnvSubmit: "true", EnvNATSURL: "tls://n:4222", EnvBusTokenFile: "/t", EnvNATSCAFile: "/ca"}))
	if !ok || err != nil || cfg != (Config{TokenFile: "/t", NATSURL: "tls://n:4222", CAFile: "/ca"}) {
		t.Errorf("full: %+v ok %v err %v", cfg, ok, err)
	}
}
