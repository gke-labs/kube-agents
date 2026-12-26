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

// Package triagesubmit is the event watcher's and the drift detector's own
// triage submission (#6572). The session store decides whether an observed
// event is triaged and posts its alert (POST /v1/triage-gate); on an allow the
// watcher builds the task itself, from the event it observed, and submits it to
// the A2A gateway's trigger ingress under its own bus principal
// (triage-watchers). It then tells the store which task runs the row
// (/started), or hands the row back to the store's own triage start (/legacy).
//
// The store's answer carries the decision and where the alert went, and nothing
// the task is built from: the prompt, profile, parameters, idempotency key and
// delivery are the watcher's. Nothing read from the shared data volume reaches
// a submission.
package triagesubmit

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// The environment the operator renders on agent-api-auth when
// spec.harness.tuning.triage.watcherSubmit is on
// (k8s-operator/internal/controller/platformagent_triage_watchers.go).
const (
	// EnvSubmit switches a watcher onto the gate and submit path: "true" on.
	EnvSubmit = "TRIAGE_SUBMIT"
	// EnvBusTokenFile is the projected token for the a2a-bus-agent-api-auth
	// audience, read at each connect and never logged.
	EnvBusTokenFile = "A2A_BUS_TOKEN_FILE" // #nosec G101 -- Environment variable name, not a credential
	// EnvNATSURL and EnvNATSCAFile are the bus address and its CA.
	EnvNATSURL    = "NATS_URL"
	EnvNATSCAFile = "NATS_CA_FILE"
)

// Config is the submit path's environment.
type Config struct {
	TokenFile string
	NATSURL   string
	CAFile    string
}

// ConfigFromEnv reads the submit path's environment. ok is false when
// TRIAGE_SUBMIT is not "true", and the watcher keeps today's /inject path. On
// but incomplete is an error: the operator renders the four together, so a
// partial set is a mis-rendered pod, and the watcher stays on /inject rather
// than guess.
func ConfigFromEnv(getenv func(string) string) (Config, bool, error) {
	if strings.TrimSpace(getenv(EnvSubmit)) != "true" {
		return Config{}, false, nil
	}
	cfg := Config{
		TokenFile: getenv(EnvBusTokenFile),
		NATSURL:   getenv(EnvNATSURL),
		CAFile:    getenv(EnvNATSCAFile),
	}
	var missing []string
	for _, kv := range [][2]string{{EnvBusTokenFile, cfg.TokenFile}, {EnvNATSURL, cfg.NATSURL}, {EnvNATSCAFile, cfg.CAFile}} {
		if kv[1] == "" {
			missing = append(missing, kv[0])
		}
	}
	if len(missing) > 0 {
		return Config{}, false, fmt.Errorf("triagesubmit: %s is true but %s unset", EnvSubmit, strings.Join(missing, ", "))
	}
	return cfg, true, nil
}

// The store's side of the contract (agents/platform/scripts/session_kv_server.py).
const (
	// GateFeature is what the store lists in /healthz features once it serves
	// /v1/triage-gate (TRIAGE_GATE_FEATURE). A store without it keeps the
	// watcher on /inject.
	GateFeature = "triage-gate"
	// WatcherFeatureSubmitTriage is the X-Watcher-Features token a gate call
	// must carry (WATCHER_FEATURE_SUBMIT_TRIAGE).
	WatcherFeatureSubmitTriage = "submit-triage"
	gatePath                   = "/v1/triage-gate"
	featuresHeader             = "X-Watcher-Features"
	// gateDeciding is the detail.reason of the 503 a retry gets while the call
	// it repeats is still posting the alert (TRIAGE_GATE_DECIDING).
	gateDeciding = "deciding"
	// GateTimeout is the watcher's bound on one gate call; the store answers
	// inside 8 s (TRIAGE_GATE_BUDGET_S).
	GateTimeout = 10 * time.Second
	// RouteTimeout bounds one /started or /legacy call.
	RouteTimeout = 10 * time.Second
	bodyMax      = 64 * 1024
)

// The gate's decisions: allow admits the event; the other three are /inject's
// own statuses, and a watcher reads them as it reads /inject's.
const (
	DecisionAllow      = "allow"
	DecisionFolded     = "folded"
	DecisionFiltered   = "filtered"
	DecisionSuppressed = "suppressed"
)

// AlertStatusHeadless is the alert status of an install with no chat surface:
// the result is kept, not posted.
const AlertStatusHeadless = "headless"

// Answer is the gate's 200 answer.
type Answer struct {
	Decision    string `json:"decision"`
	Reason      string `json:"reason"`
	DuplicateOf string `json:"duplicate_of"`
	PullRequest string `json:"pull_request"`
	// LedgerRowID is the row an allow admitted, as a decimal string; empty
	// on the other decisions.
	LedgerRowID string `json:"ledger_row_id"`
	SessionID   string `json:"session_id"`
	// Alert is where the admitted event's alert went; set on allow.
	Alert *Alert `json:"alert,omitempty"`
}

// Alert is the gate's account of the alert post.
type Alert struct {
	Status string `json:"status"`
	// GatewayHeld says the gateway posted it and recorded its thread.
	GatewayHeld bool   `json:"gateway_held"`
	ThreadID    string `json:"thread_id"`
	// Platform and ChatID name the thread's chat. The store answers them
	// only with ThreadID; a store that doesn't (before #10589) leaves the
	// watcher no thread, and the row goes back to it with /legacy.
	Platform string `json:"platform,omitempty"`
	ChatID   string `json:"chat_id,omitempty"`
}

// GateError is a gate call that did not decide. Each kind says what the
// watcher does next.
type GateError struct {
	Status int
	// Deciding: the store is still posting this event's alert for an earlier
	// call. Retry next sweep; it says nothing about the store's health.
	Deciding bool
	// RetryAfter is the answer's Retry-After header, when it carried one.
	RetryAfter string
	Body       string
}

func (e *GateError) Error() string {
	if e.Deciding {
		return fmt.Sprintf("triage gate: still deciding (status %d)", e.Status)
	}
	return fmt.Sprintf("triage gate: status %d: %s", e.Status, e.Body)
}

// Permanent reports a request the store will refuse again as it stands: a 400
// (an input it rejects) or a 413 (a payload over its size bound). The same
// event re-asked next sweep gets the same answer.
func (e *GateError) Permanent() bool {
	return e.Status == http.StatusBadRequest || e.Status == http.StatusRequestEntityTooLarge
}

// CountsAgainstStore reports whether the failure feeds a watcher's breaker: a
// 429 or a 5xx that is not "still deciding". A 400 or a 401 says nothing
// about the store's load.
func (e *GateError) CountsAgainstStore() bool {
	if e.Deciding {
		return false
	}
	return e.Status == http.StatusTooManyRequests || e.Status >= http.StatusInternalServerError
}

// GateClient calls the store's gate routes.
type GateClient struct {
	// BaseURL is the store's loopback address, without a trailing slash.
	BaseURL string
	// Bearer is SESSION_KV_API_KEY, the inject route's bearer.
	Bearer string
	// Features is the X-Watcher-Features value; it must list
	// WatcherFeatureSubmitTriage.
	Features string
	HTTP     *http.Client
}

type gateRequest struct {
	SessionID string `json:"session_id"`
	// Message is the inject payload, JSON-encoded, as /inject takes it.
	Message string `json:"message"`
}

// Gate asks the store to gate one observed event for sessionID. payload is
// the watcher's inject payload, marshalled as /inject would send it. A 200 is
// a decision; anything else is a *GateError or a transport error.
func (c *GateClient) Gate(ctx context.Context, sessionID string, payload any) (Answer, error) {
	inner, err := json.Marshal(payload)
	if err != nil {
		return Answer{}, fmt.Errorf("triage gate: marshal payload: %w", err)
	}
	body, err := json.Marshal(gateRequest{SessionID: sessionID, Message: string(inner)})
	if err != nil {
		return Answer{}, fmt.Errorf("triage gate: marshal request: %w", err)
	}
	ctx, cancel := context.WithTimeout(ctx, GateTimeout)
	defer cancel()
	status, header, respBody, err := c.post(ctx, gatePath, body, true)
	if err != nil {
		return Answer{}, err
	}
	if status != http.StatusOK {
		return Answer{}, gateError(status, header, respBody)
	}
	var ans Answer
	if err := json.Unmarshal(respBody, &ans); err != nil {
		return Answer{}, fmt.Errorf("triage gate: decode answer: %w", err)
	}
	switch ans.Decision {
	case DecisionAllow, DecisionFolded, DecisionFiltered, DecisionSuppressed:
	default:
		return Answer{}, fmt.Errorf("triage gate: decision %q is not one the gate answers", ans.Decision)
	}
	if ans.Decision == DecisionAllow {
		if _, err := ParseRowID(ans.LedgerRowID); err != nil {
			return Answer{}, fmt.Errorf("triage gate: allow with %w", err)
		}
		// A replayed allow (an event with the fingerprint of a row still
		// pending) carries that row's session, not the one asked: the run is
		// keyed to it, so the replay is the same run at the gateway.
		if ans.SessionID == "" {
			return Answer{}, errors.New("triage gate: allow with no session")
		}
	}
	return ans, nil
}

func gateError(status int, header http.Header, body []byte) *GateError {
	e := &GateError{Status: status, RetryAfter: header.Get("Retry-After"), Body: string(body)}
	if status == http.StatusServiceUnavailable {
		var parsed struct {
			Detail struct {
				Reason string `json:"reason"`
			} `json:"detail"`
		}
		if json.Unmarshal(body, &parsed) == nil && parsed.Detail.Reason == gateDeciding {
			e.Deciding = true
		}
	}
	return e
}

// ParseRowID reads a ledger row id: a positive decimal integer.
func ParseRowID(s string) (int64, error) {
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("ledger row id %q is not a positive integer", s)
	}
	return n, nil
}

// RouteStatus is the store's answer to /started or /legacy: 200 done, 404 no
// such row, 409 the row is not waiting (another call or the store's expiry
// already took it). Neither 404 nor 409 is retried.
type RouteStatus int

// Started records the task the watcher submitted for row.
func (c *GateClient) Started(ctx context.Context, row int64, taskID string) (RouteStatus, error) {
	body, err := json.Marshal(map[string]string{"task_id": taskID})
	if err != nil {
		return 0, err
	}
	return c.route(ctx, fmt.Sprintf("%s/%d/started", gatePath, row), body)
}

// Legacy hands row back to the store's own triage start.
func (c *GateClient) Legacy(ctx context.Context, row int64) (RouteStatus, error) {
	return c.route(ctx, fmt.Sprintf("%s/%d/legacy", gatePath, row), []byte("{}"))
}

func (c *GateClient) route(ctx context.Context, path string, body []byte) (RouteStatus, error) {
	ctx, cancel := context.WithTimeout(ctx, RouteTimeout)
	defer cancel()
	status, _, respBody, err := c.post(ctx, path, body, false)
	if err != nil {
		return 0, err
	}
	switch status {
	case http.StatusOK, http.StatusNotFound, http.StatusConflict:
		return RouteStatus(status), nil
	}
	return RouteStatus(status), fmt.Errorf("triage gate: POST %s: status %d: %s", path, status, string(respBody))
}

func (c *GateClient) post(ctx context.Context, path string, body []byte, features bool) (int, http.Header, []byte, error) {
	// #nosec G704 -- the store URL is the operator's own loopback address from the watcher's flags, and path is built here from a parsed integer row id
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+path, bytes.NewReader(body))
	if err != nil {
		return 0, nil, nil, fmt.Errorf("triage gate: build POST %s: %w", path, err)
	}
	req.Header.Set("Authorization", "Bearer "+c.Bearer)
	req.Header.Set("Content-Type", "application/json")
	if features {
		req.Header.Set(featuresHeader, c.Features)
	}
	client := c.HTTP
	if client == nil {
		client = http.DefaultClient
	}
	resp, err := client.Do(req) // #nosec G704 -- same URL as above
	if err != nil {
		return 0, nil, nil, fmt.Errorf("triage gate: POST %s: %w", path, err)
	}
	defer func() { _ = resp.Body.Close() }()
	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, bodyMax))
	return resp.StatusCode, resp.Header, respBody, nil
}
