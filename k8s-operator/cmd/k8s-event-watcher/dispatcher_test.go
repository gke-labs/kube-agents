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
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

func TestDispatcherDispatch_NewIncidentAndFollowUp(t *testing.T) {
	sessionID := "active-session-123"
	var createCount, injectCount int
	var lastInjectPayload InjectPayload

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("expected POST request, got %s", r.Method)
		}
		if r.URL.Path == "/sessions" {
			createCount++
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			return
		}
		if r.URL.Path == "/sessions/"+sessionID+"/inject" {
			injectCount++
			var req injectMessageRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Fatalf("failed to decode body: %v", err)
			}
			if err := json.Unmarshal([]byte(req.Message), &lastInjectPayload); err != nil {
				t.Fatalf("failed to unmarshal message payload: %v", err)
			}
			w.WriteHeader(http.StatusOK)
			return
		}
		t.Errorf("unexpected endpoint %s", r.URL.Path)
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}

	filter := newFilter(newFilterConfig(nil, nil, nil, filterThresholds{}))
	dedup, err := newDedupCache(5*time.Minute, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}

	m := newMetrics()

	disp := &dispatcher{
		filter:   filter,
		dedup:    dedup,
		injector: inj,
		metrics:  m,
		mode:     "per-incident",
		dryRun:   false,
	}

	ev := TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "billing-service",
		LastSeen:  time.Now(),
		Message:   "back-off restarting failed container",
		// At the crash-loop debounce threshold, so this exercises dispatch and
		// dedup rather than the leading-edge gate. Stated explicitly: leaving it
		// zero would also pass, but only via belowMinCount's fail-open branch,
		// which is a different behaviour than "a real crash loop got through".
		Count: 3,
	}

	// 1. Dispatch first event -> should create session and inject first event
	disp.Dispatch(context.Background(), ev)
	if createCount != 1 {
		t.Errorf("expected 1 session creation, got %d", createCount)
	}
	if injectCount != 1 {
		t.Errorf("expected 1 injection, got %d", injectCount)
	}
	if lastInjectPayload.Kind != injectKindEvent {
		t.Errorf("expected first event kind to be %q, got %q", injectKindEvent, lastInjectPayload.Kind)
	}
	if lastInjectPayload.Cluster != "test-cluster" {
		t.Errorf("expected payload Cluster to come from ev.Cluster (%q), got %q", "test-cluster", lastInjectPayload.Cluster)
	}

	// 2. Dispatch same event again -> should not create session and should suppress injection
	disp.Dispatch(context.Background(), ev)
	if createCount != 1 {
		t.Errorf("expected session creation count to remain 1, got %d", createCount)
	}
	if injectCount != 1 {
		t.Errorf("expected injections count to remain 1, got %d", injectCount)
	}
}

// TestDispatcherCountsATriageSessionOnlyWhenTheInjectWasDelivered pins the
// series the operator reads into status.usage.sessionsTotal: one per session
// the dispatcher opened whose event the daemon then delivered. A create whose
// inject the daemon filtered or suppressed, or that failed, opened a session
// nobody was told about and counts nothing; a targeted-session mode opens no
// session per event and counts nothing either, delivered or not.
func TestDispatcherCountsATriageSessionOnlyWhenTheInjectWasDelivered(t *testing.T) {
	cases := []struct {
		name   string
		mode   string
		status int
		body   string
		want   float64
	}{
		{"delivered in per-incident mode", "per-incident", http.StatusOK, `{"status":"delivered"}`, 1},
		{"policy filtered", "per-incident", http.StatusOK, `{"status":"filtered"}`, 0},
		{"folded into the workload's open incident", "per-incident", http.StatusOK, `{"status":"folded","duplicate_of":"7"}`, 0},
		{"quota suppressed", "per-incident", http.StatusOK, `{"status":"suppressed","severity":"Warning","suppressed_today":"3"}`, 0},
		{"inject failed", "per-incident", http.StatusInternalServerError, ``, 0},
		{"delivered to a targeted session", "targeted", http.StatusOK, `{"status":"delivered"}`, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/sessions" {
					w.WriteHeader(http.StatusCreated)
					_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
					return
				}
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer server.Close()
			inj, err := newInjector(injectorConfig{daemonURL: server.URL, bearerToken: "mock-token", httpClient: server.Client()})
			if err != nil {
				t.Fatalf("failed to build injector: %v", err)
			}
			dedup, err := newDedupCache(24*time.Hour, "")
			if err != nil {
				t.Fatalf("failed to build cache: %v", err)
			}
			m := newMetrics()
			disp := &dispatcher{
				filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
				dedup:       dedup,
				pullClasses: newPullClassMemo(0, 0),
				injector:    inj,
				metrics:     m,
				mode:        tc.mode,
				targetSid:   "targeted-session",
			}
			disp.Dispatch(context.Background(), TriageEvent{
				Key:       EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
				Cluster:   "test-cluster",
				Project:   "p",
				Location:  "l",
				Namespace: "default",
				Name:      "billing-service",
				LastSeen:  time.Now(),
				Message:   "back-off restarting failed container",
				Type:      "Warning",
				Count:     3,
			})
			if got := testutil.ToFloat64(m.triageSessions.WithLabelValues("test-cluster", "p", "l")); got != tc.want {
				t.Fatalf("triage sessions = %v, want %v", got, tc.want)
			}
		})
	}
}

// TestDispatcherRollsBackDedupOnDeliveryFailure pins the invariant that makes a
// long dedup window safe: an entry must not outlive an alert that was never
// delivered. Observe writes the entry before either network call, and with a
// deployed window of 24h a steadily-failing workload never produces the quiet
// gap Case 2 needs, so an un-rolled-back entry means permanent silence for
// exactly the failure the window is tuned for.
func TestDispatcherRollsBackDedupOnDeliveryFailure(t *testing.T) {
	const sessionID = "session-1"

	for _, tc := range []struct {
		name            string
		failCreate      bool
		wantCreateCalls int
	}{
		// The daemon is not listening at all — a first-install pod whose
		// Session KV server has not come up yet.
		{name: "create session fails", failCreate: true, wantCreateCalls: 2},
		// The session is created but the payload cannot be delivered.
		{name: "inject fails", failCreate: false, wantCreateCalls: 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var createCount, injectCount int
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/sessions" {
					createCount++
					if tc.failCreate {
						w.WriteHeader(http.StatusServiceUnavailable)
						return
					}
					w.WriteHeader(http.StatusCreated)
					_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
					return
				}
				injectCount++
				w.WriteHeader(http.StatusInternalServerError)
			}))
			defer server.Close()

			inj, err := newInjector(injectorConfig{
				daemonURL:   server.URL,
				bearerToken: "mock-token",
				httpClient:  server.Client(),
			})
			if err != nil {
				t.Fatalf("failed to build injector: %v", err)
			}
			dedup, err := newDedupCache(24*time.Hour, "")
			if err != nil {
				t.Fatalf("failed to build cache: %v", err)
			}
			disp := &dispatcher{
				filter:   newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
				dedup:    dedup,
				injector: inj,
				metrics:  newMetrics(),
				mode:     "per-incident",
			}

			ev := TriageEvent{
				Key:       EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
				Cluster:   "test-cluster",
				Namespace: "default",
				Name:      "billing-service",
				LastSeen:  time.Now(),
				Message:   "back-off restarting failed container",
			}

			disp.Dispatch(context.Background(), ev)
			if dedup.Len() != 0 {
				t.Fatalf("a failed dispatch left %d dedup entries; want 0", dedup.Len())
			}

			// The kubelet's next repeat, well inside the window. It must be
			// treated as a new incident, not suppressed against the alert
			// that never went out.
			ev.LastSeen = ev.LastSeen.Add(5 * time.Minute)
			disp.Dispatch(context.Background(), ev)
			if createCount != tc.wantCreateCalls {
				t.Errorf("got %d create-session calls; want %d (the retry was suppressed)",
					createCount, tc.wantCreateCalls)
			}
		})
	}
}

// TestDispatcherRollsBackDedupOnQuotaSuppression covers the delivery failure
// that arrives as a success. The daemon answers 200 {"status":"suppressed"}
// when the day's ceiling for the event's severity is spent — no chat post, no
// agent turn. HTTP-wise that is indistinguishable from a delivered alert, so
// without reading the body the watcher would keep a dedup entry for an alert
// nobody received, and at a 24h window the ceiling would reset at 00:00 UTC
// long before the entry did.
func TestDispatcherRollsBackDedupOnQuotaSuppression(t *testing.T) {
	const sessionID = "session-1"
	var createCount, injectCount int

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			createCount++
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			return
		}
		injectCount++
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"suppressed","severity":"Warning","suppressed_today":"1"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:   newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:    dedup,
		injector: inj,
		metrics:  newMetrics(),
		mode:     "per-incident",
	}

	ev := TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "billing-service",
		LastSeen:  time.Now(),
		Message:   "back-off restarting failed container",
	}

	disp.Dispatch(context.Background(), ev)
	if dedup.Len() != 0 {
		t.Fatalf("a quota-suppressed alert left %d dedup entries; want 0", dedup.Len())
	}

	ev.LastSeen = ev.LastSeen.Add(5 * time.Minute)
	disp.Dispatch(context.Background(), ev)
	if injectCount != 2 {
		t.Errorf("got %d inject calls; want 2 (the re-offer was suppressed locally)", injectCount)
	}
	if createCount != 2 {
		t.Errorf("got %d create-session calls; want 2", createCount)
	}
}

// TestDispatcherKeepsDedupOnPolicyFilter is the other half of the test above,
// and the reason the two statuses are spelled differently. A ceiling drop is
// transient and reopens; an Info grade is not, and will grade the same way on
// every future sighting. If this path rolled the entry back too, a workload
// emitting a routine Normal-type event would be re-offered at its own repeat
// cadence forever — one session and one inject per sighting, for an alert that
// was never going to be sent.
func TestDispatcherKeepsDedupOnPolicyFilter(t *testing.T) {
	const sessionID = "session-1"
	var createCount, injectCount int

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			createCount++
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			return
		}
		injectCount++
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"filtered"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     newMetrics(),
		mode:        "per-incident",
	}

	// An image-pull back-off, which is both the routine Info event this path
	// exists for and one the crash-loop debounce above deliberately exempts —
	// `canonicalizeReason` splits it out of the crash-loop family on the
	// message, so it reaches the dispatcher on its first sighting with
	// Count unset. Change that message and this test starts measuring the
	// filter instead of the dispatcher.
	//
	// Type has to be set, and set to exactly what kubelet emits here.
	// reopenPolicyFiltered lets a Warning-typed event re-open the incident, so
	// typing this one Warning would measure that escape hatch instead of the
	// entry surviving.
	ev := TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: "BackOff"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "billing-service",
		LastSeen:  time.Now(),
		Message:   "Back-off pulling image",
		Type:      "Normal",
	}

	disp.Dispatch(context.Background(), ev)
	if dedup.Len() != 1 {
		t.Fatalf("a policy-filtered event left %d dedup entries; want 1 (the incident stays open)", dedup.Len())
	}

	ev.LastSeen = ev.LastSeen.Add(5 * time.Minute)
	disp.Dispatch(context.Background(), ev)
	if injectCount != 1 {
		t.Errorf("got %d inject calls; want 1 (the second sighting was deduped locally)", injectCount)
	}
	if createCount != 1 {
		t.Errorf("got %d create-session calls; want 1", createCount)
	}
}

// TestDispatcherKeepsDedupOnFold pins injectStatusFolded: the entry stays, so the
// pod is not re-offered while its workload's triage runs, and it is not flagged
// policy-filtered, so a later Warning sighting does not reopen it either.
func TestDispatcherKeepsDedupOnFold(t *testing.T) {
	var injectCount int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
			return
		}
		injectCount++
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"folded","duplicate_of":"7"}`))
	}))
	defer server.Close()
	inj, err := newInjector(injectorConfig{daemonURL: server.URL, bearerToken: "mock-token", httpClient: server.Client()})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	m := newMetrics()
	disp := &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     m,
		mode:        "per-incident",
	}
	ev := TriageEvent{
		Key:       EventKey{UID: "pod-2", Reason: "CrashLoopBackOff"},
		Cluster:   "test-cluster",
		Project:   "p",
		Location:  "l",
		Namespace: "default",
		Name:      "billing-service-6cfdb6b98b-zwv24",
		LastSeen:  time.Now(),
		Message:   "back-off restarting failed container",
		Type:      "Warning",
		Count:     3,
	}

	disp.Dispatch(context.Background(), ev)
	if dedup.Len() != 1 {
		t.Fatalf("a folded event left %d dedup entries; want 1", dedup.Len())
	}
	ev.LastSeen = ev.LastSeen.Add(5 * time.Minute)
	ev.Count = 4
	disp.Dispatch(context.Background(), ev)
	if injectCount != 1 {
		t.Errorf("got %d inject calls; want 1 (the Warning re-sighting stays deduped)", injectCount)
	}
	labels := []string{"test-cluster", "p", "l", "CrashLoopBackOff", "default"}
	if got := testutil.ToFloat64(m.eventsFolded.WithLabelValues(labels...)); got != 1 {
		t.Errorf("folded events = %v, want 1", got)
	}
	if got := testutil.ToFloat64(m.eventsInjected.WithLabelValues(labels...)); got != 0 {
		t.Errorf("injected events = %v, want 0", got)
	}
}

// TestDispatcherReopensPolicyFilteredKeyForWarning is the limit on the test
// above. Keeping the dedup entry is right for the event that was graded, and
// the entry is not keyed on that event: canonicalizeReason folds kubelet's
// Normal-type `BackOff` ("Back-off pulling image"), `ErrImagePull` and the
// Warning-type `Failed` beside them onto the single key
// (uid, "ImagePullBackOff").
//
// So a bad image tag can put the routine member of the family in front, and
// every Warning behind it then takes dedupDuplicate. Case 3 slides LastSeen on
// each of those sightings, so the window never expires while the pull keeps
// failing and the alert never comes at all. The first Warning must get through.
func TestDispatcherReopensPolicyFilteredKeyForWarning(t *testing.T) {
	// Reasons the daemon graded Info and asked us to hold back, in arrival
	// order — the Normal-type back-off is deliberately first.
	var injected []string

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
			return
		}
		body, _ := io.ReadAll(r.Body)
		var env injectMessageRequest
		_ = json.Unmarshal(body, &env) // the wire body is {"message": "<json>"}
		var p InjectPayload
		_ = json.Unmarshal([]byte(env.Message), &p)
		w.WriteHeader(http.StatusOK)
		// Stands in for session_kv_server.get_severity_details, which grades on
		// Event.Type alone: anything not typed Warning comes back Info.
		if p.Type == "Normal" {
			_, _ = w.Write([]byte(`{"status":"filtered"}`))
			return
		}
		injected = append(injected, p.Reason)
		_, _ = w.Write([]byte(`{"status":"injected"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     newMetrics(),
		mode:        "per-incident",
	}

	base := time.Now()
	disp.Dispatch(context.Background(), TriageEvent{
		Key: EventKey{UID: "pod-1", Reason: "BackOff"}, Type: "Normal",
		Cluster: "test-cluster", Namespace: "prod", Name: "api",
		Message: `Back-off pulling image "repo/api:typo"`, LastSeen: base, Count: 1,
	})
	if dedup.Len() != 1 {
		t.Fatalf("the policy-filtered event left %d dedup entries; want 1", dedup.Len())
	}

	// The three Warning-typed members of the same family, all of which
	// canonicalize onto the key the back-off above is holding.
	for i, ev := range []TriageEvent{
		{Key: EventKey{UID: "pod-1", Reason: "Failed"},
			Message: `Failed to pull image "repo/api:typo": not found`},
		{Key: EventKey{UID: "pod-1", Reason: "ErrImagePull"},
			Message: "rpc error: code = NotFound"},
		{Key: EventKey{UID: "pod-1", Reason: "Failed"},
			Message: "Error: ImagePullBackOff"},
	} {
		ev.Type, ev.Cluster, ev.Namespace, ev.Name, ev.Count = "Warning", "test-cluster", "prod", "api", 5
		ev.LastSeen = base.Add(time.Duration(i+1) * 10 * time.Minute)
		disp.Dispatch(context.Background(), ev)
	}

	// Exactly one: the first Warning re-opens the incident, and the two behind
	// it are then ordinary duplicates of a real, announced alert. More than one
	// would mean the escape hatch fires per sighting rather than per window.
	if len(injected) != 1 {
		t.Errorf("got %d Warning image-pull events through to the daemon (%v); want exactly 1 — "+
			"0 means the policy-filtered BackOff is still swallowing the whole family",
			len(injected), injected)
	}
}

// TestDispatcherUntypedEventCannotBurnTheReopenBudget is the adversarial limit
// on the test above.
//
// The reopen is one-shot per window: ReopenIfPolicyFiltered's guard needs
// PolicyFiltered set and Reopened clear, and the entry it installs carries
// Reopened. Spend that single firing on an event the daemon then grades Info
// and the reopened entry's own inject comes back filtered, at which point
// MarkPolicyFiltered deletes the key. The family does recover — the next
// sighting opens a fresh incident — but at one session per sighting until the
// daemon stops filtering it, which is the churn keeping the entry exists to
// avoid. Without that delete the key would be dead outright: the guard can
// never satisfy {PolicyFiltered: true, Reopened: true} again, Observe's Case 3
// slides LastSeen on every later sighting so it never expires, all three
// Forget call sites sit behind an attempted inject that no sighting now
// reaches, and restore rehydrates both flags across a restart.
//
// Barring only a literal "Normal" admitted exactly the events that do this: a
// lowercase or unrecognised Type passed the Go guard and came back Info. Since
// toTriageEvent passes Event.Type through as given and Decide never inspects it,
// anyone able to create an Event carrying the victim pod's UID could arm it
// deliberately.
//
// The mirror has to be the *endpoint*, not get_severity_details. inject_message
// runs `event_type = payload.get("type") or "Warning"` first, so an empty type
// alerts — testing against a bare "Warning" would withhold the reopen from an
// event that does reach chat. Both directions are covered below, and the fake
// daemon implements the coercion so a fixture written against the grader alone
// cannot make either case pass.
func TestDispatcherUntypedEventCannotBurnTheReopenBudget(t *testing.T) {
	var injected []string

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
			return
		}
		body, _ := io.ReadAll(r.Body)
		var env injectMessageRequest
		_ = json.Unmarshal(body, &env)
		var p InjectPayload
		_ = json.Unmarshal([]byte(env.Message), &p)
		w.WriteHeader(http.StatusOK)
		// inject_message, faithfully — the coercion and then the grade:
		//   event_type = payload.get("type") or "Warning"
		//   event_lower == "warning" ? alert : Info
		// Both lines, because the bug this test exists for was the Go guard
		// mirroring only the second one.
		effectiveType := p.Type
		if effectiveType == "" {
			effectiveType = "Warning"
		}
		if !strings.EqualFold(effectiveType, "Warning") {
			_, _ = w.Write([]byte(`{"status":"filtered"}`))
			return
		}
		injected = append(injected, p.Reason)
		_, _ = w.Write([]byte(`{"status":"injected"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}

	// Both sides of the guard. The Info-graded types are the ones a bare
	// "Normal" test waved through; the empty type is the one a bare "Warning"
	// test would wrongly withhold the reopen from, since the daemon coerces it
	// and alerts. Each case runs against its own cache: one poisoned key is
	// enough, and a shared cache would let the first case decide the rest.
	// Exactly one alert per family either way — the family is one incident and
	// dedup is doing its job. What separates a healthy run from the bug is
	// *which* event it was, so that is what the assertion reads.
	for _, tc := range []struct {
		evType string
		want   []string
		why    string
	}{
		{"normal", []string{"ErrImagePull"}, "graded Info, so it must not spend the reopen the ErrImagePull needs"},
		{"Info", []string{"ErrImagePull"}, "graded Info, so it must not spend the reopen"},
		{"Unknown", []string{"ErrImagePull"}, "graded Info, so it must not spend the reopen"},
		{"", []string{"BackOff"}, "coerced to Warning by inject_message, so it alerts itself; the " +
			"ErrImagePull behind it is then an ordinary duplicate of a reported incident"},
	} {
		evType := tc.evType
		t.Run("type="+evType, func(t *testing.T) {
			injected = nil
			dedup, err := newDedupCache(24*time.Hour, "")
			if err != nil {
				t.Fatalf("failed to build cache: %v", err)
			}
			disp := &dispatcher{
				filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
				dedup:       dedup,
				pullClasses: newPullClassMemo(0, 0),
				injector:    inj,
				metrics:     newMetrics(),
				mode:        "per-incident",
			}

			base := time.Now()
			// 1. kubelet's routine back-off takes the canonical key.
			disp.Dispatch(context.Background(), TriageEvent{
				Key: EventKey{UID: "pod-1", Reason: "BackOff"}, Type: "Normal",
				Cluster: "test-cluster", Namespace: "prod", Name: "api",
				Message: `Back-off pulling image "repo/api:typo"`, LastSeen: base, Count: 1,
			})

			// 2. The event that used to spend the reopen for nothing.
			disp.Dispatch(context.Background(), TriageEvent{
				Key: EventKey{UID: "pod-1", Reason: "BackOff"}, Type: evType,
				Cluster: "test-cluster", Namespace: "prod", Name: "api",
				Message:  `Back-off pulling image "repo/api:typo"`,
				LastSeen: base.Add(5 * time.Minute), Count: 1,
			})

			// 3. The real failure, which must still get through. ErrImagePull
			// rather than the `Failed` beside it: `Failed`/"not found" is held
			// by the filter's own transient-pull debounce, so using it here
			// would measure that gate rather than the reopen. It is the same
			// event TestDispatcherReopensPolicyFilteredKeyForWarning's reopen
			// actually fires on.
			disp.Dispatch(context.Background(), TriageEvent{
				Key: EventKey{UID: "pod-1", Reason: "ErrImagePull"}, Type: "Warning",
				Cluster: "test-cluster", Namespace: "prod", Name: "api",
				Message:  "rpc error: code = NotFound",
				LastSeen: base.Add(10 * time.Minute), Count: 5,
			})

			if !reflect.DeepEqual(injected, tc.want) {
				t.Errorf("Type=%q: alerts through = %v, want %v — %s.\n"+
					"An empty list means the sighting burned the reopen and silenced the family permanently.",
					evType, injected, tc.want, tc.why)
			}
		})
	}
}

// TestMarkPolicyFilteredDropsAReopenedEntry pins the local escape hatch, so a
// family's recovery does not rest on reopenPolicyFiltered's guard agreeing with
// a grading rule written in Python and shipped on a different container image.
//
// A reopened entry is dead to ReopenIfPolicyFiltered whatever PolicyFiltered
// says: the guard requires Reopened clear, and nothing clears it. Leaving that
// entry in the map — flagged or not — silences the family for as long as
// sightings keep arriving, because Case 3 slides LastSeen and the three Forget
// callers all sit behind an inject no sighting reaches. So the entry must be
// gone, and the next sighting must open a new incident.
func TestMarkPolicyFilteredDropsAReopenedEntry(t *testing.T) {
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	key := EventKey{UID: "pod-1", Reason: "BackOff"}
	msg := `Back-off pulling image "repo/api:typo"`
	now := time.Now()

	dedup.Observe(key, msg, now)
	dedup.MarkPolicyFiltered(key, msg)
	if !dedup.ReopenIfPolicyFiltered(key, msg, now) {
		t.Fatal("the first reopen did not fire; the rest of this test measures nothing")
	}

	// The reopened incident's own inject comes back filtered.
	dedup.MarkPolicyFiltered(key, msg)

	canonical := key
	canonical.Reason = canonicalizeReason(key.Reason, msg)
	if _, ok := dedup.entries[canonical]; ok {
		t.Error("a reopened entry survived a second policy-filter; Reopened is already set, " +
			"so the guard can never fire again and Case 3 keeps the key alive forever")
	}

	// The property that actually matters: the family is reportable again.
	if got := dedup.Observe(key, msg, now.Add(time.Minute)); got.Kind != dedupNewIncident {
		t.Errorf("next sighting was %v, want dedupNewIncident — the family is still silenced", got.Kind)
	}
}

// TestMarkPolicyFilteredFlagsAnEntryThatWasNeverReopened is the control for the
// test above: the ordinary path must still flag rather than delete, or the
// filtered-keeps-the-entry design collapses into one session per sighting.
func TestMarkPolicyFilteredFlagsAnEntryThatWasNeverReopened(t *testing.T) {
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	key := EventKey{UID: "pod-2", Reason: "BackOff"}
	msg := `Back-off pulling image "repo/api:typo"`
	now := time.Now()

	dedup.Observe(key, msg, now)
	dedup.MarkPolicyFiltered(key, msg)

	canonical := key
	canonical.Reason = canonicalizeReason(key.Reason, msg)
	entry, ok := dedup.entries[canonical]
	if !ok {
		t.Fatal("the entry was deleted; a first policy-filter must keep it")
	}
	if !entry.PolicyFiltered {
		t.Error("the entry was not flagged, so the Warning behind it can never reopen")
	}
}

// TestReplayCannotSpendTheReopenBudget pins the one-shot reopen against an
// informer relist, which re-delivers events verbatim. The re-delivered Warning
// is the same sighting the daemon already graded, so spending the family's
// single firing on it pages a human about an hour-old event and leaves the next
// real Warning with nothing to spend.
func TestReplayCannotSpendTheReopenBudget(t *testing.T) {
	var injected []string

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
			return
		}
		body, _ := io.ReadAll(r.Body)
		var env injectMessageRequest
		_ = json.Unmarshal(body, &env)
		var p InjectPayload
		_ = json.Unmarshal([]byte(env.Message), &p)
		w.WriteHeader(http.StatusOK)
		if p.Type == "Normal" {
			_, _ = w.Write([]byte(`{"status":"filtered"}`))
			return
		}
		injected = append(injected, p.Reason)
		_, _ = w.Write([]byte(`{"status":"injected"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     newMetrics(),
		mode:        "per-incident",
	}

	base := time.Now().Add(-time.Hour)
	warning := TriageEvent{
		Key: EventKey{UID: "pod-1", Reason: "ErrImagePull"}, Type: "Warning",
		Cluster: "test-cluster", Namespace: "prod", Name: "api",
		Message: "rpc error: code = NotFound", LastSeen: base, Count: 1,
	}

	// The Normal-typed back-off takes the canonical key first and comes back
	// filtered, arming the reopen for the Warnings behind it.
	disp.Dispatch(context.Background(), TriageEvent{
		Key: EventKey{UID: "pod-1", Reason: "BackOff"}, Type: "Normal",
		Cluster: "test-cluster", Namespace: "prod", Name: "api",
		Message: `Back-off pulling image "repo/api:typo"`, LastSeen: base, Count: 1,
	})

	disp.Dispatch(context.Background(), warning)
	if len(injected) != 0 {
		t.Errorf("a replay alerted: %v — the sighting is as old as the entry holding the key", injected)
	}

	// The control: the budget survived, so the next real sighting still gets through.
	warning.LastSeen = base.Add(time.Minute)
	disp.Dispatch(context.Background(), warning)
	if len(injected) != 1 {
		t.Errorf("alerts through = %v, want one ErrImagePull; the guard is refusing live events", injected)
	}
}

// TestDispatcherReopenedPayloadCountsFromOne pins the number the reopen puts on
// the wire, which is not the number Observe returned.
//
// Observe reports the count of the entry it just replaced: every sighting in the
// canonical family, nearly all of which were deduped locally and reached nobody.
// Injecting that writes it to `occurrences` in the ledger, and the recap sums
// that column into "Forwarded N events" and ranks its incident list by it — so a
// workload with two forwarded events would outrank one with nine, on the strength
// of sightings nobody was ever told about.
func TestDispatcherReopenedPayloadCountsFromOne(t *testing.T) {
	var counts []int

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: "session-1"})
			return
		}
		body, _ := io.ReadAll(r.Body)
		var env injectMessageRequest
		_ = json.Unmarshal(body, &env)
		var p InjectPayload
		_ = json.Unmarshal([]byte(env.Message), &p)
		w.WriteHeader(http.StatusOK)
		if p.Type == "Normal" {
			_, _ = w.Write([]byte(`{"status":"filtered"}`))
			return
		}
		counts = append(counts, p.Count)
		_, _ = w.Write([]byte(`{"status":"injected"}`))
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     newMetrics(),
		mode:        "per-incident",
	}

	// A bad image tag: one Normal BackOff opens the incident and is graded
	// Info, then eight more sightings pile onto the same entry unseen.
	base := time.Now()
	for i := 0; i < 9; i++ {
		disp.Dispatch(context.Background(), TriageEvent{
			Key: EventKey{UID: "pod-1", Reason: "BackOff"}, Type: "Normal",
			Cluster: "test-cluster", Namespace: "prod", Name: "api",
			Message:  `Back-off pulling image "repo/api:typo"`,
			LastSeen: base.Add(time.Duration(i) * time.Minute), Count: 1,
		})
	}
	disp.Dispatch(context.Background(), TriageEvent{
		Key: EventKey{UID: "pod-1", Reason: "ErrImagePull"}, Type: "Warning",
		Cluster: "test-cluster", Namespace: "prod", Name: "api",
		Message: "rpc error: code = NotFound", LastSeen: base.Add(30 * time.Minute), Count: 1,
	})

	// 10, not 9: the reopening event's own Observe increments the outgoing
	// entry once more before the reopen replaces it.
	if len(counts) != 1 || counts[0] != 1 {
		t.Errorf("reopened payload carried counts %v; want [1] — 10 means the whole "+
			"canonical family's sightings were injected as this event's occurrences", counts)
	}
}

// TestDispatcherKeepsDedupEntryOnSuccess is the other half: a delivered alert
// must still suppress its repeats, or the rollback above would have traded
// silence for a flood.
func TestDispatcherKeepsDedupEntryOnSuccess(t *testing.T) {
	const sessionID = "session-1"
	var createCount int

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			createCount++
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("failed to build injector: %v", err)
	}
	dedup, err := newDedupCache(24*time.Hour, "")
	if err != nil {
		t.Fatalf("failed to build cache: %v", err)
	}
	disp := &dispatcher{
		filter:   newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		dedup:    dedup,
		injector: inj,
		metrics:  newMetrics(),
		mode:     "per-incident",
	}

	ev := TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "billing-service",
		LastSeen:  time.Now(),
		Message:   "back-off restarting failed container",
	}

	disp.Dispatch(context.Background(), ev)
	if dedup.Len() != 1 {
		t.Fatalf("a delivered alert left %d dedup entries; want 1", dedup.Len())
	}

	ev.LastSeen = ev.LastSeen.Add(5 * time.Minute)
	disp.Dispatch(context.Background(), ev)
	if createCount != 1 {
		t.Errorf("got %d create-session calls; want 1 (the repeat was not suppressed)", createCount)
	}
}

// newCountingDispatcher builds a dispatcher against a stub daemon, returning the
// dispatcher, its metrics, a pointer to the running inject count, and the payloads
// the daemon actually received. Zero thresholds take the shipped defaults, the same
// as on the command line.
//
// The payloads matter as much as the count: a debounce that fires the right number
// of times but hands the agent a message with no error text in it has not done its
// job, and a count-only assertion cannot tell the difference.
func newCountingDispatcher(t *testing.T, th filterThresholds) (*dispatcher, *metrics, *int, *[]InjectPayload) {
	t.Helper()
	sessionID := "sess-1"
	injectCount := 0
	var injected []InjectPayload
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == healthzPath {
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "ok", injectFeaturesKey: []string{injectFeatureFollowup}})
			return
		}
		if r.URL.Path == "/sessions" {
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			return
		}
		injectCount++
		var req injectMessageRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode inject request: %v", err)
		}
		var p InjectPayload
		if err := json.Unmarshal([]byte(req.Message), &p); err != nil {
			t.Errorf("unmarshal inject payload: %v", err)
		}
		injected = append(injected, p)
		w.WriteHeader(http.StatusOK)
		// The daemon this fake stands for posts follow-ups (session_kv_server
		// INJECT_RESPONSE_FEATURES); TestDispatcherSweepSendsNoFollowUpToAnOlderDaemon
		// is the one without.
		_ = json.NewEncoder(w).Encode(injectResponse{Status: "injected", Features: []string{injectFeatureFollowup}})
	}))
	t.Cleanup(server.Close)

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("build injector: %v", err)
	}
	dedup, err := newDedupCache(5*time.Minute, "")
	if err != nil {
		t.Fatalf("build cache: %v", err)
	}
	m := newMetrics()
	return &dispatcher{
		filter:      newFilter(newFilterConfig(nil, nil, nil, th)),
		dedup:       dedup,
		pullClasses: newPullClassMemo(0, 0),
		injector:    inj,
		metrics:     m,
		mode:        "per-incident",
	}, m, &injectCount, &injected
}

// backoffEvent is the event kubelet actually emits while a container is
// restarting: Reason=BackOff, not Reason=CrashLoopBackOff.
func backoffEvent(count int) TriageEvent {
	return TriageEvent{
		Key:       EventKey{UID: "pod-1", Reason: "BackOff"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "api",
		Message:   "Back-off restarting failed container app in pod api-7d9f",
		LastSeen:  time.Now(),
		Count:     count,
	}
}

// TestDispatcherCrashLoopDebounce walks the sequence the gate exists for: a pod
// blips twice during a node scale-up and recovers. Under the shipped default of
// 3 that must produce no session at all — not a session plus a later "resolved".
//
// The dedup cache is asserted empty afterwards because a held event must not
// leave state behind: an entry created by the blip would make the *real* crash
// loop that follows an hour later look like a duplicate and suppress it.
func TestDispatcherCrashLoopDebounce(t *testing.T) {
	disp, m, injectCount, _ := newCountingDispatcher(t, filterThresholds{backoffMinCount: 3})
	ctx := context.Background()

	disp.Dispatch(ctx, backoffEvent(1))
	disp.Dispatch(ctx, backoffEvent(2))

	if *injectCount != 0 {
		t.Errorf("transient crash loop fired %d injects; want 0", *injectCount)
	}
	if got := disp.dedup.Len(); got != 0 {
		t.Errorf("held events left %d dedup entries; want 0", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateBackoffMinCount))); got != 2 {
		t.Errorf("events_filtered_total{gate=backoff_min_count} = %v; want 2", got)
	}

	// The same pod keeps crashing. At the threshold it has to get through.
	disp.Dispatch(ctx, backoffEvent(3))
	if *injectCount != 1 {
		t.Errorf("sustained crash loop fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherCrashLoopDebounceDisabled pins the escape hatch: --backoff-min-count=1
// is the pre-debounce behaviour, firing on the first event.
func TestDispatcherCrashLoopDebounceDisabled(t *testing.T) {
	disp, _, injectCount, _ := newCountingDispatcher(t, filterThresholds{backoffMinCount: 1})

	disp.Dispatch(context.Background(), backoffEvent(1))

	if *injectCount != 1 {
		t.Errorf("with backoff-min-count=1, first event fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherImagePullNotDebounced guards the exemption from the *crash-loop*
// gate. Nothing established a cause for this pod, so the class is unknown and the
// event has to fire on #1 — the pre-classifier behaviour.
func TestDispatcherImagePullNotDebounced(t *testing.T) {
	disp, _, injectCount, _ := newCountingDispatcher(t, filterThresholds{backoffMinCount: 3, imagePullTransientMinCount: 3})

	ev := backoffEvent(1)
	ev.Message = `Back-off pulling image "example.com/app:nope"`
	disp.Dispatch(context.Background(), ev)

	if *injectCount != 1 {
		t.Errorf("image-pull back-off fired %d injects; want 1", *injectCount)
	}
}

// pullFailedEvent is the cause-bearing half of the kubelet pair. Reason=Failed
// is not in the shipped default --reason list, so the filter drops it — the
// point of dispatching it is the class the memo records on the way past.
func pullFailedEvent(msg string) TriageEvent {
	ev := backoffEvent(1)
	ev.Key.Reason = "Failed"
	ev.Message = msg
	return ev
}

// pullBackOffEvent is the causeless half kubelet emits ten seconds later.
func pullBackOffEvent(count int) TriageEvent {
	ev := backoffEvent(count)
	ev.Message = `Back-off pulling image "us-docker.pkg.dev/proj/repo/app:v1"`
	ev.Count = count
	return ev
}

// TestDispatcherRegistryThrottleDebounced is the drill the memo exists for. The
// registry throttles a pull; kubelet says so once, on an event the filter then
// drops, and every event after that is a back-off carrying no cause at all.
// Classifying each message where it stands would hold the 429 and fire on the
// causeless back-off, which is worse than not classifying — so this fails
// without the carry-forward, not merely without the gate.
func TestDispatcherRegistryThrottleDebounced(t *testing.T) {
	disp, m, injectCount, injected := newCountingDispatcher(t, filterThresholds{imagePullTransientMinCount: 3})
	ctx := context.Background()

	const throttle = `Failed to pull image "us-docker.pkg.dev/proj/repo/app:v1": failed to pull and unpack image: unexpected status from HEAD request: 429 Too Many Requests`
	disp.Dispatch(ctx, pullFailedEvent(throttle))
	disp.Dispatch(ctx, pullBackOffEvent(1))
	disp.Dispatch(ctx, pullBackOffEvent(2))

	if *injectCount != 0 {
		t.Errorf("throttled pull fired %d injects; want 0", *injectCount)
	}
	if got := disp.dedup.Len(); got != 0 {
		t.Errorf("held events left %d dedup entries; want 0", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateImagePullTransient))); got != 2 {
		t.Errorf("events_filtered_total{gate=imagepull_transient_min_count} = %v; want 2", got)
	}

	// The registry has not let up. At the threshold it stops being transient.
	disp.Dispatch(ctx, pullBackOffEvent(3))
	if *injectCount != 1 {
		t.Fatalf("sustained throttle fired %d injects; want 1", *injectCount)
	}

	// Firing is only half of it. The event that won is a back-off with no error
	// text in it, and there is no follow-up inject, so without pull_cause the
	// agent is handed a sustained registry throttle and told nothing about it.
	got := (*injected)[0]
	if strings.Contains(got.Message, "429") {
		t.Fatalf("message unexpectedly carries the cause (%q) — this drill no longer covers the causeless case", got.Message)
	}
	if got.PullCause != throttle {
		t.Errorf("pull_cause = %q; want the 429 text the earlier event carried", got.PullCause)
	}
}

// TestDispatcherThrottleFiresOnCauseBearingEvent runs the same incident with the
// deployed --reason list, which does include Failed, and with both counters
// climbing the way kubelet actually increments them.
//
// Measured on GKE v1.36.2-gke.2064000, the causeless events do outrun the
// cause-bearing one over a few minutes (12 versus 5), because "still backing off"
// is re-emitted on the pod-worker sync while the cause is re-emitted only when a
// retry fires. They overtake once the backoff interval exceeds the sync interval,
// which is after a threshold of 3 has already released — every live run opened
// with the cause. This pins that ordering so a threshold change has to confront
// it, and asserts pull_cause is omitted when the message already says it.
func TestDispatcherThrottleFiresOnCauseBearingEvent(t *testing.T) {
	disp, _, injectCount, injected := newCountingDispatcher(t, filterThresholds{imagePullTransientMinCount: 3})
	disp.filter = newFilter(newFilterConfig([]string{"Failed", "BackOff"}, nil, nil, filterThresholds{imagePullTransientMinCount: 3}))
	ctx := context.Background()

	const throttle = `Failed to pull image "us-docker.pkg.dev/proj/repo/app:v1": unexpected status from HEAD request: 429 Too Many Requests`
	cause := func(count int) TriageEvent {
		ev := pullFailedEvent(throttle)
		ev.Count = count
		return ev
	}

	// Attempt 1, then backoff; attempt 2, then backoff. The cause event reaches
	// the threshold on attempt 3, before the back-off counter gets there.
	disp.Dispatch(ctx, cause(1))
	disp.Dispatch(ctx, pullBackOffEvent(1))
	disp.Dispatch(ctx, cause(2))
	disp.Dispatch(ctx, pullBackOffEvent(2))
	if *injectCount != 0 {
		t.Fatalf("fired %d injects before the threshold; want 0", *injectCount)
	}

	disp.Dispatch(ctx, cause(3))
	if *injectCount != 1 {
		t.Fatalf("sustained throttle fired %d injects; want 1", *injectCount)
	}
	got := (*injected)[0]
	if got.Message != throttle {
		t.Errorf("message = %q; want the cause-bearing event to be the one injected", got.Message)
	}
	if got.PullCause != "" {
		t.Errorf("pull_cause = %q; want it omitted when message already carries the cause", got.PullCause)
	}
}

// TestDispatcherBadTagNotDebounced is the same shape with the opposite cause.
// A tag that does not exist is not going to start existing, so the carry-forward
// must not delay it.
func TestDispatcherBadTagNotDebounced(t *testing.T) {
	disp, _, injectCount, _ := newCountingDispatcher(t, filterThresholds{imagePullTransientMinCount: 3})
	ctx := context.Background()

	disp.Dispatch(ctx, pullFailedEvent(`Failed to pull image "us-docker.pkg.dev/proj/repo/app:v1": manifest unknown`))
	disp.Dispatch(ctx, pullBackOffEvent(1))

	if *injectCount != 1 {
		t.Errorf("bad tag fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherPullClassIsPerObject pins the memo key. One pod being throttled
// must not delay a different pod's bad tag.
func TestDispatcherPullClassIsPerObject(t *testing.T) {
	disp, _, injectCount, _ := newCountingDispatcher(t, filterThresholds{imagePullTransientMinCount: 3})
	ctx := context.Background()

	disp.Dispatch(ctx, pullFailedEvent(`Failed to pull image "us-docker.pkg.dev/proj/repo/app:v1": 429 Too Many Requests`))

	other := pullBackOffEvent(1)
	other.Key.UID = "pod-2"
	disp.Dispatch(ctx, other)

	if *injectCount != 1 {
		t.Errorf("unrelated pod fired %d injects; want 1", *injectCount)
	}
}

// scaleUpReasons is the deployed allow-list's FailedScheduling slice: the
// reason itself plus the two autoscaler verdicts it correlates with.
var scaleUpReasons = []string{"FailedScheduling", "TriggeredScaleUp", "NotTriggerScaleUp"}

// newScaleUpDispatcher is newCountingDispatcher with the FailedScheduling
// reasons admitted and a pinned clock shared by the filter and the memo, so
// a test walks the sequence in event time.
func newScaleUpDispatcher(t *testing.T, th filterThresholds, now *time.Time) (*dispatcher, *metrics, *int) {
	t.Helper()
	disp, m, injectCount, _ := newCountingDispatcher(t, th)
	disp.filter = newFilter(newFilterConfig(scaleUpReasons, nil, nil, th))
	disp.filter.now = func() time.Time { return *now }
	disp.scaleUps = newScaleUpMemo(24*time.Hour, 0)
	disp.scaleUps.now = func() time.Time { return *now }
	return disp, m, injectCount
}

func failedSchedulingEvent(uid string, count int, at time.Time) TriageEvent {
	return TriageEvent{
		Key:       EventKey{UID: uid, Reason: "FailedScheduling"},
		Cluster:   "test-cluster",
		Namespace: "default",
		Name:      "api",
		Message:   "0/3 nodes are available: 3 Insufficient cpu.",
		Type:      "Warning",
		LastSeen:  at,
		Count:     count,
	}
}

func autoscalerEvent(uid, reason string, at time.Time) TriageEvent {
	ev := failedSchedulingEvent(uid, 1, at)
	ev.Key.Reason = reason
	ev.Type = "Normal"
	ev.Reporter = scaleUpReporter
	ev.Message = "pod triggered scale-up"
	if reason == "NotTriggerScaleUp" {
		ev.Message = "pod didn't trigger scale-up: 1 max node group size reached"
	}
	return ev
}

// TestDispatcherScaleUpMarksAreRecordedNotForwarded: the two autoscaler events
// create no session, inject nothing, leave no dedup entry, and are remembered.
func TestDispatcherScaleUpMarksAreRecordedNotForwarded(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	disp.Dispatch(ctx, autoscalerEvent("pod-2", "NotTriggerScaleUp", now))

	if *injectCount != 0 {
		t.Errorf("autoscaler events fired %d injects; want 0", *injectCount)
	}
	if got := disp.dedup.Len(); got != 0 {
		t.Errorf("autoscaler events left %d dedup entries; want 0", got)
	}
	if got := disp.scaleUps.Len(); got != 2 {
		t.Errorf("memo holds %d marks; want 2", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateScaleUpMark))); got != 2 {
		t.Errorf("events_filtered_total{gate=scaleup_mark} = %v; want 2", got)
	}
}

// TestDispatcherScaleUpMarkFromExcludedNamespaceIsNotRecorded: the namespace
// rules decide which verdicts are remembered, as they decide everything else.
func TestDispatcherScaleUpMarkFromExcludedNamespaceIsNotRecorded(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, _ := newScaleUpDispatcher(t, filterThresholds{}, &now)
	disp.filter = newFilter(newFilterConfig(scaleUpReasons, nil, []string{"kube-system"}, filterThresholds{}))

	ev := autoscalerEvent("pod-1", "NotTriggerScaleUp", now)
	ev.Namespace = "kube-system"
	disp.Dispatch(context.Background(), ev)

	if got := disp.scaleUps.Len(); got != 0 {
		t.Errorf("excluded namespace recorded %d marks; want 0", got)
	}
}

// TestDispatcherFailedSchedulingDeclinedFiresOnce is the decline path as the
// cluster delivers it: the scheduler's first FailedScheduling is held on the
// count, cluster-autoscaler declines a second later, and the scheduler's next
// retry, minutes later, opens the incident. Every retry after that is deduped.
func TestDispatcherFailedSchedulingDeclinedFiresOnce(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 1, now))
	if *injectCount != 0 {
		t.Fatalf("first FailedScheduling fired %d injects before any verdict; want 0", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateFailedSchedulingMinCount))); got != 1 {
		t.Errorf("events_filtered_total{gate=failedscheduling_min_count} = %v; want 1", got)
	}

	now = now.Add(time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-1", "NotTriggerScaleUp", now))

	now = now.Add(5 * time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 2, now))
	if *injectCount != 1 {
		t.Fatalf("FailedScheduling after the decline fired %d injects; want 1", *injectCount)
	}

	now = now.Add(5 * time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 3, now))
	now = now.Add(5 * time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 4, now))
	if *injectCount != 1 {
		t.Errorf("later retries fired %d injects in total; want 1", *injectCount)
	}
}

// TestDispatcherFailedSchedulingHeldWhileScaleUpTriggered is the hold path,
// timed as the first live attempt measured it on Autopilot: TriggeredScaleUp
// two seconds after the pod, the count past five within fifteen seconds, the
// node Ready at fifty. Nothing may fire.
func TestDispatcherFailedSchedulingHeldWhileScaleUpTriggered(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 1, now))
	now = now.Add(2 * time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	for count := 2; count <= 9; count++ {
		now = now.Add(2 * time.Second)
		disp.Dispatch(ctx, failedSchedulingEvent("pod-1", count, now))
	}

	if *injectCount != 0 {
		t.Errorf("scale-up in progress fired %d injects; want 0", *injectCount)
	}
	if got := disp.dedup.Len(); got != 0 {
		t.Errorf("held events left %d dedup entries; want 0", got)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateScaleUpHold))); got != 8 {
		t.Errorf("events_filtered_total{gate=scaleup_hold} = %v; want 8", got)
	}
}

// TestDispatcherFailedSchedulingHoldExpires: a scale-up the autoscaler never
// delivers does not silence the pod. Past the hold the event fires.
func TestDispatcherFailedSchedulingHoldExpires(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	now = now.Add(defaultScaleUpHold - time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 12, now))
	if *injectCount != 0 {
		t.Fatalf("fired %d injects inside the hold; want 0", *injectCount)
	}

	now = now.Add(2 * time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 13, now))
	if *injectCount != 1 {
		t.Errorf("fired %d injects after the hold expired; want 1", *injectCount)
	}
}

// newChurnedFailedScheduling is a FailedScheduling on an object the scheduler
// started span ago, at count: what a pod's event looks like after the
// scheduler's message changed ("0/3 nodes" becoming "0/4 nodes"), which starts
// a new object at count 1. The count backstop and the minimum span would hold
// it; past the scale-up hold neither applies.
func newChurnedFailedScheduling(uid string, count int, at time.Time, span time.Duration) TriageEvent {
	ev := failedSchedulingEvent(uid, count, at)
	ev.FirstSeen = at.Add(-span)
	return ev
}

// TestDispatcherRetryLoopFiresFifteenMinutesFromTheFirstAttempt is the retry
// loop the hold used to hide: cluster-autoscaler records a fresh
// TriggeredScaleUp every minute for a pod it cannot provision, the scheduler
// keeps failing the pod in between, and the hold runs from the first attempt.
// Held at 14m59s and at 15m00s, forwarded at 15m01s with a retry a second old,
// at count 1 on a three-second object, and only once however long the loop
// goes on.
func TestDispatcherRetryLoopFiresFifteenMinutesFromTheFirstAttempt(t *testing.T) {
	for _, tc := range []struct {
		name        string
		sinceFirst  time.Duration
		wantInjects int
	}{
		{name: "14m59s", sinceFirst: defaultScaleUpHold - time.Second, wantInjects: 0},
		{name: "15m00s", sinceFirst: defaultScaleUpHold, wantInjects: 0},
		{name: "15m01s", sinceFirst: defaultScaleUpHold + time.Second, wantInjects: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t0 := time.Unix(1_700_000_000, 0)
			now := t0
			disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
			ctx := context.Background()

			disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, t0))
			for k := 1; time.Duration(k)*time.Minute < tc.sinceFirst; k++ {
				now = t0.Add(time.Duration(k) * time.Minute)
				disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now))
				if sighting := now.Add(30 * time.Second); sighting.Sub(t0) < tc.sinceFirst {
					now = sighting
					disp.Dispatch(ctx, failedSchedulingEvent("pod-1", k+1, now))
				}
			}
			if *injectCount != 0 {
				t.Fatalf("the retry loop fired %d injects inside the hold; want 0", *injectCount)
			}

			now = t0.Add(tc.sinceFirst - time.Second)
			disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now))
			now = t0.Add(tc.sinceFirst)
			disp.Dispatch(ctx, newChurnedFailedScheduling("pod-1", 1, now, 3*time.Second))
			if *injectCount != tc.wantInjects {
				t.Fatalf("a sighting %s after the first attempt, the latest retry 1s old, fired %d injects; want %d", tc.sinceFirst, *injectCount, tc.wantInjects)
			}
			if got := disp.scaleUps.Lookup("default", "pod-1"); !got.FirstAt.Equal(t0) {
				t.Errorf("FirstAt after the retries = %v; want %v", got.FirstAt, t0)
			}
			if tc.wantInjects == 0 {
				if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateScaleUpHold))); got == 0 {
					t.Errorf("events_filtered_total{gate=scaleup_hold} = 0; want the held sightings counted there")
				}
				return
			}

			for k := 1; k <= 30; k++ {
				now = now.Add(time.Minute)
				disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now))
				disp.Dispatch(ctx, newChurnedFailedScheduling("pod-1", k+1, now.Add(time.Second), 3*time.Second))
			}
			if *injectCount != 1 {
				t.Errorf("retries after the pass fired %d injects in total; want 1", *injectCount)
			}
		})
	}
}

// TestDispatcherRetriesThatStopFireFromTheFirstAttempt: a pod the autoscaler
// tried once and then went quiet on is held for the hold and then fires on its
// next sighting, at count 1 on a short object, which the count backstop used
// to hold. A pod whose retries stopped because it scheduled is sighted no
// more and opens nothing, and its mark ages out with the memo.
func TestDispatcherRetriesThatStopFireFromTheFirstAttempt(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ttl := scaleUpMemoTTL(5*time.Minute, defaultScaleUpHold)
	disp.scaleUps = newScaleUpMemo(ttl, 0)
	disp.scaleUps.now = func() time.Time { return now }
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-quiet", reasonTriggeredScaleUp, t0))
	disp.Dispatch(ctx, autoscalerEvent("pod-placed", reasonTriggeredScaleUp, t0))
	for k := 1; k <= 5; k++ {
		now = t0.Add(time.Duration(k) * time.Minute)
		disp.Dispatch(ctx, autoscalerEvent("pod-placed", reasonTriggeredScaleUp, now))
		disp.Dispatch(ctx, failedSchedulingEvent("pod-placed", k+1, now.Add(time.Second)))
	}
	// pod-placed is Running from here: no event names it again.

	now = t0.Add(defaultScaleUpHold - time.Second)
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-quiet", 1, now, 3*time.Second))
	if *injectCount != 0 {
		t.Fatalf("pod-quiet at 14m59s fired %d injects; want 0", *injectCount)
	}
	now = t0.Add(defaultScaleUpHold + time.Second)
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-quiet", 1, now, 3*time.Second))
	if *injectCount != 1 {
		t.Fatalf("pod-quiet at 15m01s fired %d injects; want 1", *injectCount)
	}

	now = t0.Add(5*time.Minute + ttl + time.Second)
	if got := disp.scaleUps.Lookup("default", "pod-placed"); got.Verdict != scaleUpNone || !got.FirstAt.IsZero() {
		t.Errorf("pod-placed's mark a TTL after its last retry = %+v; want gone", got)
	}
	if *injectCount != 1 {
		t.Errorf("the pod that scheduled fired; %d injects in total, want 1", *injectCount)
	}
}

// TestDispatcherPodPendingAgainStartsAFreshClock: a pod that scheduled does
// not carry its first attempt to the next time its workload is unschedulable.
// A bound pod never returns to Pending under its UID, so "again" is either the
// workload's next pod (a new UID, the same name) or, for the same UID, marks
// that resume after the memo forgot the old ones. Either way the hold runs
// from the new first attempt, not from the old one an hour and more before.
func TestDispatcherPodPendingAgainStartsAFreshClock(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ttl := scaleUpMemoTTL(5*time.Minute, defaultScaleUpHold)
	disp.scaleUps = newScaleUpMemo(ttl, 0)
	disp.scaleUps.now = func() time.Time { return now }
	ctx := context.Background()

	for k := 0; k <= 10; k++ {
		now = t0.Add(time.Duration(k) * time.Minute)
		disp.Dispatch(ctx, autoscalerEvent("uid-old", reasonTriggeredScaleUp, now))
		disp.Dispatch(ctx, failedSchedulingEvent("uid-old", k+1, now.Add(time.Second)))
	}
	// uid-old scheduled at t0+11m.

	again := t0.Add(2 * time.Hour)
	for _, uid := range []string{"uid-new", "uid-old"} {
		now = again
		disp.Dispatch(ctx, autoscalerEvent(uid, reasonTriggeredScaleUp, now))
		now = again.Add(defaultScaleUpHold - time.Minute)
		disp.Dispatch(ctx, autoscalerEvent(uid, reasonTriggeredScaleUp, now))
		disp.Dispatch(ctx, newChurnedFailedScheduling(uid, 1, now.Add(time.Second), 3*time.Second))
		if got := disp.scaleUps.Lookup("default", uid); !got.FirstAt.Equal(again) {
			t.Errorf("%s pending again: FirstAt = %v; want the new first attempt %v", uid, got.FirstAt, again)
		}
	}
	if *injectCount != 0 {
		t.Fatalf("pending again, 14m01s from the new first attempt, fired %d injects; want 0", *injectCount)
	}

	now = again.Add(defaultScaleUpHold + time.Second)
	for _, uid := range []string{"uid-new", "uid-old"} {
		disp.Dispatch(ctx, newChurnedFailedScheduling(uid, 1, now, 3*time.Second))
	}
	if *injectCount != 2 {
		t.Errorf("pending again, 15m01s from the new first attempt, fired %d injects; want 2", *injectCount)
	}
}

// TestDispatcherRetryLoopOnStandardFiresAtTheSeriesRefresh is the GKE Standard
// path: upstream kube-scheduler records through events.k8s.io/v1, which writes
// a continuing series back to the API server every 30 minutes, so the watcher
// sees the pod's first attempt and then nothing new until the refresh. The
// autoscaler retries every minute throughout. An unchanged re-delivery of the
// first object past the staleness check is held as stale, and the refresh at
// 30 minutes, at the series' count and its own span, fires once.
func TestDispatcherRetryLoopOnStandardFiresAtTheSeriesRefresh(t *testing.T) {
	const seriesRefresh = 30 * time.Minute
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	first := newChurnedFailedScheduling("pod-1", 1, t0, 0)
	disp.Dispatch(ctx, first)
	now = t0.Add(2 * time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now))
	for k := 1; time.Duration(k)*time.Minute < seriesRefresh; k++ {
		now = t0.Add(time.Duration(k) * time.Minute)
		disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now))
		if k == 16 {
			disp.Dispatch(ctx, first)
		}
	}
	if *injectCount != 0 {
		t.Fatalf("fired %d injects before the series refresh; want 0", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateFailedSchedulingStale))); got != 1 {
		t.Errorf("events_filtered_total{gate=failedscheduling_stale} = %v; want 1 (the re-delivery at 16m)", got)
	}

	now = t0.Add(seriesRefresh)
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-1", 7, now, seriesRefresh))
	if *injectCount != 1 {
		t.Fatalf("the series refresh at 30m fired %d injects; want 1", *injectCount)
	}
	now = t0.Add(2 * seriesRefresh)
	disp.Dispatch(ctx, autoscalerEvent("pod-1", reasonTriggeredScaleUp, now.Add(-time.Minute)))
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-1", 13, now, 2*seriesRefresh))
	if *injectCount != 1 {
		t.Errorf("the next refresh fired %d injects in total; want 1", *injectCount)
	}
}

// TestDispatcherAutopilotScaleToZeroHoldIsUnchanged: the first-attempt clock
// is a TriggeredScaleUp's, and the Autopilot scale-to-zero hold reads the
// absence of any verdict, so the two never meet. GKE's own system pods on a
// zero-node Autopilot cluster are held for an hour at any count, while a user
// pod in a retry loop on the same cluster fires 15m01s from its first attempt.
func TestDispatcherAutopilotScaleToZeroHoldIsUnchanged(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	now := t0
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()
	noNodes := func(uid string, count int, at time.Time) TriageEvent {
		ev := failedSchedulingEvent(uid, count, at)
		ev.Namespace = "kube-system"
		ev.Message = noNodesAvailableMessage
		ev.Autopilot = true
		return ev
	}
	userPod := func(count int, at time.Time) TriageEvent {
		ev := newChurnedFailedScheduling("user-pod", count, at, 3*time.Second)
		ev.Message = noNodesAvailableMessage
		ev.Autopilot = true
		return ev
	}

	disp.Dispatch(ctx, autoscalerEvent("user-pod", reasonTriggeredScaleUp, t0))
	for k := 1; k <= 60; k++ {
		now = t0.Add(time.Duration(k) * time.Minute)
		disp.Dispatch(ctx, noNodes("kube-dns", 5+k, now))
		if time.Duration(k)*time.Minute <= defaultScaleUpHold {
			disp.Dispatch(ctx, autoscalerEvent("user-pod", reasonTriggeredScaleUp, now))
			disp.Dispatch(ctx, userPod(1, now.Add(time.Second)))
		}
	}
	if *injectCount != 1 {
		t.Errorf("an hour of system-pod sightings and a 15m retry loop fired %d injects; want 1 (the user pod)", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateAutopilotScaleToZero))); got != 60 {
		t.Errorf("events_filtered_total{gate=autopilot_scale_to_zero} = %v; want 60", got)
	}
}

// TestDispatcherRestartReplaysRetryLoopsWithoutABurst covers a restart where
// the autoscaler's message changed and the earlier TriggeredScaleUp objects
// already expired from the API server (so each surviving single-occurrence
// object carries only its latest stamp, FirstSeen unset). Because the memo is
// in-process, the first attempt read back is never earlier than the real one,
// and the replay forwards nothing the live watcher would not have: ten pods
// with surviving stamps 30s old are held on the replay and fire once each
// 15m01s later; a pod whose older message is still on record fires when it
// would have live (even delivered newest-first); and pods that scheduled
// while the watcher was down open nothing. Nothing is persisted across the
// restart here. See TestDispatcherRestartRecoversFirstAttemptFromEventFirstSeen
// for repeated objects carrying core/v1 firstTimestamp or events.k8s.io/v1
// eventTime.
func TestDispatcherRestartReplaysRetryLoopsWithoutABurst(t *testing.T) {
	restart := time.Unix(1_700_000_000, 0)
	now := restart
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	var loops []string
	for i := range 10 {
		loops = append(loops, fmt.Sprintf("loop-%d", i))
	}
	const split = "loop-split"
	done := []string{"done-0", "done-1", "done-2", "done-3", "done-4"}

	// The list: marks first (recordMark), then the FailedScheduling objects.
	// loop-split's newer object comes first, as map order may hand it over.
	for _, uid := range loops {
		disp.RecordScaleUpMark(autoscalerEvent(uid, reasonTriggeredScaleUp, restart.Add(-30*time.Second)))
	}
	disp.RecordScaleUpMark(autoscalerEvent(split, reasonTriggeredScaleUp, restart.Add(-30*time.Second)))
	disp.RecordScaleUpMark(autoscalerEvent(split, reasonTriggeredScaleUp, restart.Add(-14*time.Minute-30*time.Second)))
	for _, uid := range done {
		disp.RecordScaleUpMark(autoscalerEvent(uid, reasonTriggeredScaleUp, restart.Add(-20*time.Minute)))
	}
	for _, uid := range append(append([]string{}, loops...), split) {
		disp.Dispatch(ctx, failedSchedulingEvent(uid, 20, restart.Add(-10*time.Second)))
	}
	for _, uid := range done {
		disp.Dispatch(ctx, failedSchedulingEvent(uid, 15, restart.Add(-6*time.Minute)))
	}
	if *injectCount != 0 {
		t.Fatalf("the replay fired %d injects; want 0", *injectCount)
	}

	for k := 1; k <= 16; k++ {
		now = restart.Add(time.Duration(k) * time.Minute)
		for _, uid := range append(append([]string{}, loops...), split) {
			disp.Dispatch(ctx, autoscalerEvent(uid, reasonTriggeredScaleUp, now.Add(-30*time.Second)))
			disp.Dispatch(ctx, failedSchedulingEvent(uid, 20+k, now))
		}
		switch k {
		case 1:
			if *injectCount != 1 {
				t.Fatalf("1m after the restart: %d injects; want 1 (%s, 15m from its oldest message)", *injectCount, split)
			}
		case 14:
			if *injectCount != 1 {
				t.Fatalf("14m after the restart: %d injects; want 1 (the ten loops 14m30s from the first attempt read)", *injectCount)
			}
		case 15, 16:
			if *injectCount != 1+len(loops) {
				t.Fatalf("%dm after the restart: %d injects; want %d, once per looping pod", k, *injectCount, 1+len(loops))
			}
		}
	}
}

// TestDispatcherRestartRecoversFirstAttemptFromEventFirstSeen verifies that
// after a restart the watcher recovers a pod's first scale-up attempt from
// core/v1 firstTimestamp and events.k8s.io/v1 eventTime (both read into
// FirstSeen by toTriageEvent), across both RecordScaleUpMark (list/relist)
// and Dispatch (watch), without firing before 15m01s from the real first
// attempt and without re-alerting pods already recorded in persisted dedup.
func TestDispatcherRestartRecoversFirstAttemptFromEventFirstSeen(t *testing.T) {
	restart := time.Unix(1_700_000_000, 0)
	now := restart
	dedupPath := filepath.Join(t.TempDir(), "dedup.json")
	cluster := targetCluster{Name: "test-cluster"}

	newCoreTrigger := func(uid, reason string, first, last time.Time, count int32) TriageEvent {
		return toTriageEvent(&corev1.Event{
			ObjectMeta: metav1.ObjectMeta{Namespace: "default", Name: uid + "-ev"},
			InvolvedObject: corev1.ObjectReference{
				Kind:      "Pod",
				Namespace: "default",
				Name:      uid,
				UID:       types.UID(uid),
			},
			Reason:         reason,
			Message:        "pod triggered scale-up",
			Type:           corev1.EventTypeNormal,
			Source:         corev1.EventSource{Component: scaleUpReporter},
			FirstTimestamp: metav1.NewTime(first),
			LastTimestamp:  metav1.NewTime(last),
			Count:          count,
		}, cluster)
	}
	newSeriesTrigger := func(uid string, first, last time.Time, count int32) TriageEvent {
		return toTriageEvent(&corev1.Event{
			ObjectMeta: metav1.ObjectMeta{Namespace: "default", Name: uid + "-ev"},
			InvolvedObject: corev1.ObjectReference{
				Kind:      "Pod",
				Namespace: "default",
				Name:      uid,
				UID:       types.UID(uid),
			},
			Reason:              reasonTriggeredScaleUp,
			Message:             "pod triggered scale-up",
			Type:                corev1.EventTypeNormal,
			ReportingController: scaleUpReporter,
			EventTime:           metav1.NewMicroTime(first),
			Series: &corev1.EventSeries{
				Count:            count,
				LastObservedTime: metav1.NewMicroTime(last),
			},
		}, cluster)
	}

	ctx := context.Background()

	// Pre-restart watcher: pod-alerted started 25m ago and already alerted;
	// snapshot its dedup state so the restarted watcher loads it.
	preDisp, _, preInjects := newScaleUpDispatcher(t, filterThresholds{}, &now)
	preDedup, err := newDedupCache(24*time.Hour, dedupPath)
	if err != nil {
		t.Fatalf("newDedupCache pre: %v", err)
	}
	preDedup.now = func() time.Time { return now }
	preDisp.dedup = preDedup
	preDisp.now = func() time.Time { return now }
	now = restart.Add(-25 * time.Minute)
	preDisp.Dispatch(ctx, newCoreTrigger("pod-alerted", reasonTriggeredScaleUp, now, now, 1))
	now = restart.Add(-9*time.Minute - 59*time.Second)
	preDisp.Dispatch(ctx, newChurnedFailedScheduling("pod-alerted", 1, now, 3*time.Second))
	if *preInjects != 1 {
		t.Fatalf("pre-restart pod-alerted fired %d injects; want 1", *preInjects)
	}
	if err := preDedup.Snapshot(); err != nil {
		t.Fatalf("snapshot dedup: %v", err)
	}

	// Post-restart watcher with persisted dedup and fresh in-process scaleUpMemo.
	now = restart
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	postDedup, err := newDedupCache(24*time.Hour, dedupPath)
	if err != nil {
		t.Fatalf("newDedupCache post: %v", err)
	}
	postDedup.now = func() time.Time { return now }
	disp.dedup = postDedup
	disp.now = func() time.Time { return now }
	const shortTTL = 30 * time.Minute
	disp.scaleUps = newScaleUpMemo(shortTTL, 0)
	disp.scaleUps.now = func() time.Time { return now }

	firstAt := restart.Add(-14*time.Minute - 30*time.Second)
	lastAt := restart.Add(-30 * time.Second)

	// Relist via RecordScaleUpMark for core/v1, events.k8s.io/v1, already-alerted,
	// scheduled-inside-hold, and a decline whose FirstTimestamp is old.
	disp.RecordScaleUpMark(newCoreTrigger("pod-core", reasonTriggeredScaleUp, firstAt, lastAt, 15))
	disp.RecordScaleUpMark(newSeriesTrigger("pod-series", firstAt, lastAt, 15))
	disp.RecordScaleUpMark(newCoreTrigger("pod-alerted", reasonTriggeredScaleUp, restart.Add(-25*time.Minute), lastAt, 25))
	disp.RecordScaleUpMark(newCoreTrigger("pod-done", reasonTriggeredScaleUp, restart.Add(-20*time.Minute), restart.Add(-6*time.Minute), 14))
	disp.RecordScaleUpMark(newCoreTrigger("pod-declined", reasonNotTriggerScaleUp, restart.Add(-25*time.Minute), lastAt, 5))

	// Watch delivery directly through Dispatch (not RecordScaleUpMark).
	disp.Dispatch(ctx, newCoreTrigger("pod-watch", reasonTriggeredScaleUp, firstAt, lastAt, 15))

	if got := disp.scaleUps.Lookup("default", "pod-declined"); !got.FirstAt.IsZero() {
		t.Errorf("NotTriggerScaleUp with old FirstTimestamp set FirstAt=%v; want zero", got.FirstAt)
	}

	// Replay at restart: nothing fires.
	for _, uid := range []string{"pod-core", "pod-series", "pod-watch"} {
		disp.Dispatch(ctx, newChurnedFailedScheduling(uid, 1, restart.Add(-10*time.Second), 3*time.Second))
	}
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-alerted", 2, restart.Add(-10*time.Second), 3*time.Second))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-done", 10, restart.Add(-6*time.Minute)))
	if *injectCount != 0 {
		t.Fatalf("replay at restart fired %d injects; want 0", *injectCount)
	}

	// 14m59s and 15m00s from the recovered FirstAt: still held (never early).
	for _, at := range []time.Time{firstAt.Add(defaultScaleUpHold - time.Second), firstAt.Add(defaultScaleUpHold)} {
		now = at
		for _, uid := range []string{"pod-core", "pod-series", "pod-watch"} {
			disp.Dispatch(ctx, newChurnedFailedScheduling(uid, 1, now, 3*time.Second))
		}
		if *injectCount != 0 {
			t.Fatalf("at %s after recovered FirstAt fired %d injects; want 0", at.Sub(firstAt), *injectCount)
		}
	}

	// 15m01s from the recovered FirstAt: all three fire without waiting a fresh 15m.
	now = firstAt.Add(defaultScaleUpHold + time.Second)
	for _, uid := range []string{"pod-core", "pod-series", "pod-watch"} {
		disp.Dispatch(ctx, newChurnedFailedScheduling(uid, 1, now, 3*time.Second))
	}
	// Already-alerted pod stays suppressed by persisted dedup on a fresh sighting too.
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-alerted", 3, now, 3*time.Second))
	if *injectCount != 3 {
		t.Fatalf("at 15m01s after recovered FirstAt fired %d injects; want 3", *injectCount)
	}

	// A repeated event whose FirstTimestamp is older than the memo TTL (30m)
	// while its LastTimestamp is fresh stays live and keeps the old FirstAt.
	disp.RecordScaleUpMark(newCoreTrigger("pod-long", reasonTriggeredScaleUp, now.Add(-45*time.Minute), now.Add(-30*time.Second), 45))
	disp.Dispatch(ctx, newChurnedFailedScheduling("pod-long", 1, now, 3*time.Second))
	if *injectCount != 4 {
		t.Fatalf("pod-long (FirstTimestamp 45m ago > 30m TTL, LastTimestamp 30s ago) fired %d total injects; want 4", *injectCount)
	}
}

// TestDispatcherLatestScaleUpVerdictWins: a decline after a trigger releases
// the hold, and a trigger after a decline reinstates it.
func TestDispatcherLatestScaleUpVerdictWins(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	now = now.Add(30 * time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-1", "NotTriggerScaleUp", now))
	now = now.Add(30 * time.Second)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 2, now))
	if *injectCount != 1 {
		t.Errorf("decline after trigger fired %d injects; want 1", *injectCount)
	}

	now = now.Add(time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-2", "NotTriggerScaleUp", now))
	now = now.Add(30 * time.Second)
	disp.Dispatch(ctx, autoscalerEvent("pod-2", "TriggeredScaleUp", now))
	now = now.Add(30 * time.Second)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 7, now))
	if *injectCount != 1 {
		t.Errorf("trigger after decline fired %d more injects; want 0", *injectCount-1)
	}
}

// TestDispatcherScaleUpMarkIsPerPod: one pod's scale-up must not hold, and one
// pod's decline must not release, another pod's FailedScheduling.
func TestDispatcherScaleUpMarkIsPerPod(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	disp.Dispatch(ctx, autoscalerEvent("pod-3", "NotTriggerScaleUp", now))
	now = now.Add(time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 5, now))
	if *injectCount != 1 {
		t.Errorf("pod-2 at the count threshold fired %d injects; want 1 (pod-1's scale-up is not its own)", *injectCount)
	}
	disp.Dispatch(ctx, failedSchedulingEvent("pod-4", 1, now))
	if *injectCount != 1 {
		t.Errorf("pod-4 at count 1 fired; pod-3's decline is not its own")
	}
}

// TestDispatcherStaleFailedSchedulingReplayDoesNotFire is the restart case.
// The informer's initial list replays a pod's events in creation order, so the
// FailedScheduling that a TriggeredScaleUp held at count nine arrives before
// the mark that held it. The pod scheduled half an hour ago; the event's own
// timestamp says so, and that is what keeps it from opening a card.
func TestDispatcherStaleFailedSchedulingReplayDoesNotFire(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 9, now.Add(-30*time.Minute)))
	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now.Add(-30*time.Minute)))

	if *injectCount != 0 {
		t.Errorf("replayed FailedScheduling of a scheduled pod fired %d injects; want 0", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateFailedSchedulingStale))); got != 1 {
		t.Errorf("events_filtered_total{gate=failedscheduling_stale} = %v; want 1", got)
	}

	// A pod still stuck is re-sighted within minutes, and that sighting fires.
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 9, now.Add(-30*time.Minute)))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 10, now.Add(-time.Minute)))
	if *injectCount != 1 {
		t.Errorf("a stuck pod's fresh sighting fired %d injects; want 1", *injectCount)
	}
}

// TestNewDispatcherScaleUpMemoOutlivesAShortDedupWindow: with the binary's own
// defaults (a 5m dedup window, a 15m hold) the memo used to expire a mark
// five minutes after the scale-up triggered, so the sixth minute's
// FailedScheduling read as having no verdict and fired on the count. The memo
// now lives at least the hold plus the staleness check.
func TestNewDispatcherScaleUpMemoOutlivesAShortDedupWindow(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	f := &flags{dedupWindow: 5 * time.Minute, mode: "per-incident"}
	disp.scaleUps = newDispatcher(f, disp.filter, disp.dedup, disp.injector, disp.metrics).scaleUps
	disp.scaleUps.now = func() time.Time { return now }
	if got, want := disp.scaleUps.entries.ttl, defaultScaleUpHold+failedSchedulingStaleAfter; got != want {
		t.Fatalf("scale-up memo ttl = %v; want %v", got, want)
	}
	ctx := context.Background()
	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", now))
	now = now.Add(6 * time.Minute)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 9, now))
	if *injectCount != 0 {
		t.Errorf("fired %d injects six minutes into a 15m hold with a 5m dedup window; want 0", *injectCount)
	}
	if got := disp.scaleUps.Lookup("default", "pod-1"); got.Verdict != scaleUpTriggered {
		t.Errorf("mark after six minutes = %v; want triggered", got.Verdict)
	}
}

// TestDispatcherReplayedFailedSchedulingInsideTheHoldWindowIsHeld is the
// restart the live round's own hold pod would have tripped: TriggeredScaleUp
// at T, the last FailedScheduling (count 15) at T+38s, the pod Running from
// T+67s. A watcher restarted at T+15m04s replays the mark, then the event.
// Aged by the clock the mark had expired; aged by the sighting it had not,
// and the pod that scheduled fourteen minutes ago opens nothing. The same
// pod still pending is sighted again with a fresh timestamp and fires.
func TestDispatcherReplayedFailedSchedulingInsideTheHoldWindowIsHeld(t *testing.T) {
	triggeredAt := time.Unix(1_700_000_000, 0)
	now := triggeredAt.Add(defaultScaleUpHold + 4*time.Second)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "TriggeredScaleUp", triggeredAt))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 15, triggeredAt.Add(38*time.Second)))
	if *injectCount != 0 {
		t.Fatalf("replayed FailedScheduling sighted 38s after its mark fired %d injects at T+15m04s; want 0", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateScaleUpHold))); got != 1 {
		t.Errorf("events_filtered_total{gate=scaleup_hold} = %v; want 1", got)
	}

	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 16, now))
	if *injectCount != 1 {
		t.Errorf("a fresh sighting past the hold fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherReplayedFailedSchedulingSightedBeforeItsDeclineIsNotPassed
// pins the other restart case on the declined path: a pod the autoscaler
// declined in the second it was created (the live measurement: both events
// stamped 01:53:25Z) that was placed or deleted before the scheduler's next
// retry leaves one FailedScheduling object, and a watcher restart within
// fifteen minutes replays it after the decline is on record. It must not
// pass on a verdict that did not come later than it; the same pod sighted
// again after the decline fires.
func TestDispatcherReplayedFailedSchedulingSightedBeforeItsDeclineIsNotPassed(t *testing.T) {
	createdAt := time.Unix(1_700_000_000, 0)
	declinedAt := createdAt
	now := createdAt.Add(5 * time.Minute)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "NotTriggerScaleUp", declinedAt))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 1, createdAt))
	if *injectCount != 0 {
		t.Fatalf("replayed FailedScheduling sighted in the second of its decline fired %d injects; want 0", *injectCount)
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateFailedSchedulingMinCount))); got != 1 {
		t.Errorf("events_filtered_total{gate=failedscheduling_min_count} = %v; want 1", got)
	}

	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 2, now))
	if *injectCount != 1 {
		t.Errorf("a sighting after the decline fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherReplayedMicroTimeFailedSchedulingSightedInTheSecondOfItsDeclineIsNotPassed
// is the same restart case on an events.k8s.io/v1 scheduler (GKE Standard),
// whose sighting carries microseconds: created 400ms into the second the
// autoscaler's whole-second decline names, deleted before a retry, replayed
// after the decline is on record. Compared as stamped, 25.400 reads as later
// than 25 and the replay opens a card for a pod that is gone; read to the
// second it is the attempt that drew the decline and falls to the count.
func TestDispatcherReplayedMicroTimeFailedSchedulingSightedInTheSecondOfItsDeclineIsNotPassed(t *testing.T) {
	declinedAt := time.Unix(1_700_000_000, 0)
	createdAt := declinedAt.Add(400 * time.Millisecond)
	now := declinedAt.Add(5 * time.Minute)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	disp.Dispatch(ctx, autoscalerEvent("pod-1", "NotTriggerScaleUp", declinedAt))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 1, createdAt))
	if *injectCount != 0 {
		t.Fatalf("replayed microsecond FailedScheduling sighted in the second of its decline fired %d injects; want 0", *injectCount)
	}
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 2, declinedAt.Add(time.Second+400*time.Millisecond)))
	if *injectCount != 1 {
		t.Errorf("a sighting in the second after the decline fired %d injects; want 1", *injectCount)
	}
}

// TestDispatcherScaleUpMarkFromAnotherNamespaceIsNotThePodsVerdict: a mark
// is filed under the namespace it was written in, so a TriggeredScaleUp or
// NotTriggerScaleUp created in one namespace against the UID of a pod in
// another (the API server binds an event's namespace to its involved object's
// but does not check the UID names a real object) neither holds that pod's
// fifth attempt nor passes its first. The same mark is the verdict for a pod
// of that UID in its own namespace, on both recording paths.
func TestDispatcherScaleUpMarkFromAnotherNamespaceIsNotThePodsVerdict(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	disp, _, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	// A trigger written in tenant-a against pod-1's UID, through Dispatch.
	forged := autoscalerEvent("pod-1", "TriggeredScaleUp", now)
	forged.Namespace = "tenant-a"
	disp.Dispatch(ctx, forged)
	if got := disp.scaleUps.Lookup("tenant-a", "pod-1"); got.Verdict != scaleUpTriggered {
		t.Fatalf("the mark was not recorded in its own namespace: %+v", got)
	}
	if got := disp.scaleUps.Lookup("kube-system", "pod-1"); got.Verdict != scaleUpNone {
		t.Fatalf("a mark written in tenant-a was found by a kube-system pod: %+v", got)
	}
	now = now.Add(20 * time.Second)
	target := failedSchedulingEvent("pod-1", 5, now)
	target.Namespace = "kube-system"
	disp.Dispatch(ctx, target)
	if *injectCount != 1 {
		t.Fatalf("kube-system FailedScheduling at count 5 after a tenant-a TriggeredScaleUp on its UID: injects = %d; want 1 (not held)", *injectCount)
	}

	// A decline written in tenant-a against pod-2's UID, through the list
	// path (RecordScaleUpMark), does not pass kube-system's pod-2 at count 1.
	declined := autoscalerEvent("pod-2", "NotTriggerScaleUp", now)
	declined.Namespace = "tenant-a"
	if !disp.RecordScaleUpMark(declined) {
		t.Fatal("RecordScaleUpMark did not record the autoscaler's own decline in tenant-a")
	}
	other := failedSchedulingEvent("pod-2", 1, now.Add(time.Second))
	other.Namespace = "kube-system"
	disp.Dispatch(ctx, other)
	if *injectCount != 1 {
		t.Fatalf("kube-system FailedScheduling at count 1 after a tenant-a NotTriggerScaleUp on its UID: injects = %d; want 1 (held on the count)", *injectCount)
	}

	// In its own namespace the same decline passes the pod at count 1.
	own := failedSchedulingEvent("pod-2", 1, now.Add(time.Second))
	own.Namespace = "tenant-a"
	disp.Dispatch(ctx, own)
	if *injectCount != 2 {
		t.Fatalf("tenant-a FailedScheduling after cluster-autoscaler's decline in tenant-a: injects = %d; want 2", *injectCount)
	}
}

// TestDispatcherScaleUpMarkFromAnotherReporterRecordsNoVerdict: a
// TriggeredScaleUp or NotTriggerScaleUp that names a reporter other than
// cluster-autoscaler is dropped at the filter, logged with its reporter and
// remembered as nothing, so it can neither hold a pod's FailedScheduling nor
// pass it at count one; the pod is judged on the count as if the autoscaler
// had said nothing. The same event from the autoscaler is the verdict it
// always was.
func TestDispatcherScaleUpMarkFromAnotherReporterRecordsNoVerdict(t *testing.T) {
	logs := captureLog(t)
	now := time.Unix(1_700_000_000, 0)
	disp, m, injectCount := newScaleUpDispatcher(t, filterThresholds{}, &now)
	ctx := context.Background()

	forged := autoscalerEvent("pod-1", "TriggeredScaleUp", now)
	forged.Reporter = "my-operator"
	disp.Dispatch(ctx, forged)
	if got := disp.scaleUps.Lookup("default", "pod-1"); got.Verdict != scaleUpNone {
		t.Fatalf("a mark from %q was recorded as %+v; want none", forged.Reporter, got)
	}
	if !strings.Contains(logs.String(), `ignored TriggeredScaleUp pod=default/api reported by "my-operator", not cluster-autoscaler`) {
		t.Errorf("no ignored line naming the reporter in:\n%s", logs.String())
	}
	if got := testutil.ToFloat64(m.eventsFiltered.WithLabelValues("test-cluster", "", "", string(gateScaleUpMarkReporter))); got != 1 {
		t.Errorf("filtered{gate=%s} = %v; want 1", gateScaleUpMarkReporter, got)
	}

	// With no verdict on record the count backstop decides: count 5 fires.
	now = now.Add(20 * time.Second)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-1", 5, now))
	if *injectCount != 1 {
		t.Fatalf("FailedScheduling at count 5 after a foreign TriggeredScaleUp: injects = %d; want 1 (not held)", *injectCount)
	}

	// A foreign decline does not pass a second pod at count one either.
	declined := autoscalerEvent("pod-2", "NotTriggerScaleUp", now)
	declined.Reporter = ""
	disp.Dispatch(ctx, declined)
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 1, now.Add(time.Second)))
	if *injectCount != 1 {
		t.Fatalf("FailedScheduling at count 1 after a foreign NotTriggerScaleUp: injects = %d; want 1 (held on the count)", *injectCount)
	}

	// The autoscaler's own decline still passes it.
	disp.Dispatch(ctx, autoscalerEvent("pod-2", "NotTriggerScaleUp", now.Add(2*time.Second)))
	disp.Dispatch(ctx, failedSchedulingEvent("pod-2", 2, now.Add(3*time.Second)))
	if *injectCount != 2 {
		t.Fatalf("FailedScheduling after cluster-autoscaler's decline: injects = %d; want 2", *injectCount)
	}
}

// TestDispatcherHoldsSessionCreatesWhileTheBreakerIsOpen is the acceptance
// test the breaker was asked for: the daemon answers POST /sessions 503
// three times, the next 20 events in the bucket make no HTTP call inside the
// 60s fake-clock window and each is counted as suppressed with the bucket's
// labels, and the next event POSTs once the clock has advanced 61s. The
// breaker is one per process, so a second cluster's dispatcher sharing the
// injector is held too, with its own labels on the counter.
func TestDispatcherHoldsSessionCreatesWhileTheBreakerIsOpen(t *testing.T) {
	const sessionID = "sess-1"
	var createCalls, injectCalls int
	createStatus := http.StatusServiceUnavailable
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/sessions" {
			createCalls++
			w.WriteHeader(createStatus)
			if createStatus == http.StatusCreated {
				_ = json.NewEncoder(w).Encode(createSessionResponse{SessionID: sessionID})
			}
			return
		}
		injectCalls++
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(injectResponse{Status: "injected"})
	}))
	defer server.Close()

	inj, err := newInjector(injectorConfig{
		daemonURL:   server.URL,
		bearerToken: "mock-token",
		httpClient:  server.Client(),
	})
	if err != nil {
		t.Fatalf("build injector: %v", err)
	}
	now := time.Date(2026, 11, 1, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	inj.breaker.now = clock
	m := newMetrics()
	newDisp := func() *dispatcher {
		dedup, err := newDedupCache(24*time.Hour, "")
		if err != nil {
			t.Fatalf("build cache: %v", err)
		}
		return &dispatcher{
			filter:   newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
			dedup:    dedup,
			injector: inj,
			metrics:  m,
			mode:     "per-incident",
			now:      clock,
		}
	}
	disp := newDisp()
	ev := TriageEvent{
		Key:          EventKey{UID: "pod-1", Reason: "CrashLoopBackOff"},
		Cluster:      "test-cluster",
		Project:      "proj",
		Location:     "us-central1",
		Namespace:    "default",
		KindOfObject: "Pod",
		Name:         "billing-service-7d9f8b6c4-xk2pq",
		LastSeen:     now,
		Message:      "back-off restarting failed container",
	}
	suppressed := func(cluster, workload string) float64 {
		return testutil.ToFloat64(m.sessionCreatesSuppressed.WithLabelValues(cluster, "proj", "us-central1", "default", "Pod", workload))
	}

	// Three 503s: each rolls back its dedup entry and is counted as a
	// create error, and the third opens the breaker.
	for i := 0; i < 3; i++ {
		disp.Dispatch(context.Background(), ev)
	}
	if createCalls != 3 {
		t.Fatalf("got %d POST /sessions before the breaker opened; want 3", createCalls)
	}
	if got := testutil.ToFloat64(m.sessionCreates.WithLabelValues("test-cluster", "proj", "us-central1", "error")); got != 3 {
		t.Errorf("session_creates_total{outcome=error} = %v; want 3", got)
	}

	// The next 20 events in the bucket, spread across the 60s window: no
	// HTTP call, no dedup entry left behind, 20 on the counter.
	for i := 0; i < 20; i++ {
		now = now.Add(2 * time.Second)
		ev.LastSeen = now
		disp.Dispatch(context.Background(), ev)
	}
	if createCalls != 3 || injectCalls != 0 {
		t.Fatalf("got %d creates and %d injects inside the cooldown; want 3 and 0", createCalls, injectCalls)
	}
	if disp.dedup.Len() != 0 {
		t.Errorf("a held dispatch left %d dedup entries; want 0, so the next sighting after the cooldown opens the incident", disp.dedup.Len())
	}
	if got := testutil.ToFloat64(m.activeIncidents.WithLabelValues("test-cluster", "proj", "us-central1")); got != 0 {
		t.Errorf("active_incidents = %v during the hold; want 0, the rolled-back entry re-read", got)
	}
	// The label is the Deployment's name, folded from the pod's as the
	// daemon folds incidents, not the pod name.
	if got := suppressed("test-cluster", "billing-service"); got != 20 {
		t.Errorf("session_creates_suppressed_total for the bucket = %v; want 20", got)
	}
	if got := testutil.ToFloat64(m.sessionCreates.WithLabelValues("test-cluster", "proj", "us-central1", "error")); got != 3 {
		t.Errorf("session_creates_total{outcome=error} = %v after the hold; want it unchanged at 3", got)
	}

	// Process-wide: another cluster's dispatcher, built on the same
	// injector, is held by the same breaker and counted under its own
	// labels. Two runs of a CronJob failing through the hold are two pod
	// names and two UIDs; neither folds, so both land on the one child with
	// an empty workload rather than minting a child per run.
	other := newDisp()
	otherEv := ev
	otherEv.Cluster = "other-cluster"
	otherEv.Name = "backup-29312345-k7x2p"
	other.Dispatch(context.Background(), otherEv)
	nextRun := otherEv
	nextRun.Key.UID = "cron-run-2"
	nextRun.Name = "backup-29312346-m3q8z"
	other.Dispatch(context.Background(), nextRun)
	if createCalls != 3 {
		t.Fatalf("a second cluster POSTed through the open breaker (%d creates); want the hold to be process-wide", createCalls)
	}
	if got := suppressed("other-cluster", ""); got != 2 {
		t.Errorf("session_creates_suppressed_total for the other cluster's unfolded pods = %v; want 2 on one child", got)
	}
	for _, name := range []string{otherEv.Name, nextRun.Name} {
		if got := suppressed("other-cluster", name); got != 0 {
			t.Errorf("session_creates_suppressed_total{workload=%q} = %v; want no child named after a CronJob run's pod", name, got)
		}
	}

	// 61s past the opening failure, the daemon is back: the next event POSTs
	// once and the incident opens.
	now = now.Add(61*time.Second - 40*time.Second)
	ev.LastSeen = now
	createStatus = http.StatusCreated
	disp.Dispatch(context.Background(), ev)
	if createCalls != 4 || injectCalls != 1 {
		t.Fatalf("got %d creates and %d injects after the cooldown; want 4 and 1", createCalls, injectCalls)
	}
	if disp.dedup.Len() != 1 {
		t.Errorf("the dispatch after the cooldown left %d dedup entries; want 1", disp.dedup.Len())
	}
	if got := suppressed("test-cluster", "billing-service"); got != 20 {
		t.Errorf("session_creates_suppressed_total moved to %v after the cooldown; want it at 20", got)
	}
}

// TestWorkloadOfKeepsOnlyNamedWorkloads pins the suppressed counter's
// workload label: a Deployment's pod on its Deployment (the daemon's
// _fold_key), a Deployment, StatefulSet, DaemonSet or CronJob on its own name,
// and everything else on the empty string: a pod that does not fold (a
// StatefulSet ordinal, a Job's or CronJob run's pod, a DaemonSet's or a bare
// pod) and a kind whose names are minted per instance (a Node, a ReplicaSet,
// a Job), so no name that changes per run, rollout or node mints a counter
// child of its own.
func TestWorkloadOfKeepsOnlyNamedWorkloads(t *testing.T) {
	for _, tc := range []struct {
		kind, name, want string
	}{
		{"Pod", "billing-service-7d9f8b6c4-xk2pq", "billing-service"},
		{"pod", "api-5b8c7d9f6-abcde", "api"},
		{"Pod", "web-0", ""},
		{"Pod", "backup-29312345-k7x2p", ""},
		{"Pod", "backup-29312346-m3q8z", ""},
		{"Pod", "db-migrate-20261021-abcde", ""},
		{"Pod", "node-exporter-x7k2p", ""},
		{"Pod", "bare", ""},
		{"Deployment", "api", "api"},
		{"deployment", "api", "api"},
		{"StatefulSet", "web", "web"},
		{"DaemonSet", "node-exporter", "node-exporter"},
		{"CronJob", "backup", "backup"},
		{"Node", "gk3-robot-host-pool-1-8f3a2b1c-x7k2", ""},
		{"Node", "gk3-robot-host-pool-1-8f3a2b1c-m3q8", ""},
		{"ReplicaSet", "api-5b8c7d9f6", ""},
		{"Job", "backup-29312345", ""},
		{"HorizontalPodAutoscaler", "api", ""},
	} {
		if got := workloadOf(TriageEvent{KindOfObject: tc.kind, Name: tc.name}); got != tc.want {
			t.Errorf("workloadOf(%s %s) = %q; want %q", tc.kind, tc.name, got, tc.want)
		}
	}
}
