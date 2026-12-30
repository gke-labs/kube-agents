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
	"fmt"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// The two sources and their kinds. They must equal the gateway's admitted
// kinds, which the operator renders from the same names
// (platformagent_triage_watchers.go) and the triage profile is held to
// (a2a/gateway/trigger_ingress.go triageProfileTriggers).
const (
	SourceEventWatcher  = "event-watcher"
	KindK8sEvent        = "k8s-event"
	SourceDriftDetector = "drift-detector"
	KindGitOpsDrift     = "gitops-drift"
	// Profile is the chart-rendered AgentProfile the runs go to.
	Profile = "triage"
)

// The wire shapes, as a2a/lib/trigger_submit.go defines them (TriggerSubmit,
// TriggerClaim, ScheduleDelivery, TriggerSubmitReply). The operator module
// does not import the a2a module; a conformance test holds the field names
// equal.
type triggerClaim struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
}

type delivery struct {
	Mode     string `json:"mode"`
	JobKey   string `json:"jobKey"`
	Platform string `json:"platform,omitempty"`
	ChatID   string `json:"chatId,omitempty"`
	ThreadID string `json:"threadId,omitempty"`
}

type triggerSubmit struct {
	Trigger        triggerClaim      `json:"trigger"`
	IdempotencyKey string            `json:"idempotencyKey"`
	Profile        string            `json:"profile"`
	Prompt         string            `json:"prompt"`
	Parameters     map[string]string `json:"parameters,omitempty"`
	Delivery       delivery          `json:"delivery"`
}

type triggerRefusal struct {
	Reason string `json:"reason"`
	Detail string `json:"detail,omitempty"`
}

type triggerReply struct {
	TaskID  string          `json:"taskId,omitempty"`
	Refused *triggerRefusal `json:"refused,omitempty"`
}

// The gateway's refusal reasons this client acts on (lib.TriggerRefused*).
const (
	RefusedUnavailable = "unavailable"
	RefusedRateLimited = "rate_limited"
)

const (
	originBuiltin  = "builtin"
	modeLocal      = "local"
	modeThread     = "thread"
	promptMaxChars = 16384 // lib.TriggerSubmitPromptMaxLen, in characters
	// threadTargetMaxLen is lib's scheduleDeliveryTargetMaxLen.
	threadTargetMaxLen = 256
	paramsMax          = 16
)

// paramName and paramValue are lib's task parameter rules (payload.go
// ValidateTaskParameters): a lower-case identifier, and one token of a letter
// or digit then letters, digits, . _ : -, at most 128 characters; at most 16
// parameters.
var (
	paramName  = regexp.MustCompile(`^[a-z][a-z0-9_]{0,62}$`)
	paramValue = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)
	// sessionToken is a session id the store issues and its gate takes
	// (the watcher's sessionIDPattern), within the idempotency token's
	// charset the gateway takes after <source>/<kind>/.
	sessionToken = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
)

// Submission is one triage the watcher submits after an allow. Everything in
// it comes from the event the watcher observed and the gate's answer.
type Submission struct {
	Source string
	Kind   string
	// SessionID is the gate's session; it keys the run, so a replayed allow
	// (same session) is the same run at the gateway.
	SessionID  string
	Prompt     string
	Parameters map[string]string
	// Alert is the gate's alert account, which picks the delivery.
	Alert *Alert
}

// Key is the run's idempotency key: <source>/<kind>/<session_id>.
func (s Submission) Key() string { return s.Source + "/" + s.Kind + "/" + s.SessionID }

// JobKey is the delivery's record key, one per source.
func (s Submission) JobKey() string { return s.Source + "-triage" }

// delivery picks where the result goes: the alert's thread when the gate
// named its platform, chat and thread and the gateway holds it, or local on an
// install with no chat surface. Anything else has no delivery (ok false), and
// the row goes back to the store with /legacy rather than being submitted: the
// gateway posts an event trigger's run only into a thread (deliversRunReport in
// a2a/gateway/scheduled_reports.go), so a chat delivery would start a run whose
// result nobody sees. Never a thread the gate did not name.
func (s Submission) delivery() (d delivery, ok bool) {
	d = delivery{JobKey: s.JobKey()}
	a := s.Alert
	switch {
	case a == nil:
		return d, false
	case a.Status == AlertStatusHeadless:
		d.Mode = modeLocal
	case a.GatewayHeld && threadPlatforms[a.Platform] && plainTarget(a.ChatID) && plainTarget(a.ThreadID):
		d.Mode, d.Platform, d.ChatID, d.ThreadID = modeThread, a.Platform, a.ChatID, a.ThreadID
	default:
		return d, false
	}
	return d, true
}

// noDelivery is why s has no delivery the gateway posts or keeps, a short
// content-free reason for the log, or "" when it has one. It names no chat or
// thread.
func (s Submission) noDelivery() string {
	if _, ok := s.delivery(); ok {
		return ""
	}
	a := s.Alert
	switch {
	case a == nil:
		return "no alert in the answer"
	case !a.GatewayHeld:
		return "alert " + a.Status + ", not held by the gateway"
	case a.Platform == "":
		return "no platform in the answer"
	case !threadPlatforms[a.Platform]:
		return "no thread delivery on " + a.Platform
	}
	return "chat or thread not a plain target"
}

// threadPlatforms are the platforms the gateway delivers into a thread on
// (notifyThreadPlatform in a2a/gateway/notify_threads.go). An alert on any
// other platform goes back to the store with /legacy rather than to a refusal.
var threadPlatforms = map[string]bool{"slack": true, "google_chat": true, "teams": true}

// plainTarget is lib's thread target rule (ValidateScheduleDelivery): non-empty,
// at most 256 bytes, no surrounding space, no control character.
func plainTarget(v string) bool {
	return v != "" && len(v) <= threadTargetMaxLen && strings.TrimSpace(v) == v && !strings.ContainsFunc(v, unicode.IsControl)
}

// Validate holds the submission to what the gateway accepts, so a malformed
// one is caught here and handed to /legacy rather than refused at ingress.
func (s Submission) Validate() error {
	if !sessionToken.MatchString(s.SessionID) || strings.Trim(s.SessionID, ".") == "" {
		return fmt.Errorf("triagesubmit: session id %q is not an idempotency token", s.SessionID)
	}
	if strings.TrimSpace(s.Prompt) == "" || !utf8.ValidString(s.Prompt) || utf8.RuneCountInString(s.Prompt) > promptMaxChars {
		return fmt.Errorf("triagesubmit: prompt is empty, not UTF-8, or over %d characters", promptMaxChars)
	}
	if len(s.Parameters) > paramsMax {
		return fmt.Errorf("triagesubmit: %d parameters, at most %d", len(s.Parameters), paramsMax)
	}
	for k, v := range s.Parameters {
		if !paramName.MatchString(k) || !paramValue.MatchString(v) {
			return fmt.Errorf("triagesubmit: parameter %q=%q is not one the gateway takes", k, v)
		}
	}
	return nil
}

func (s Submission) wire(d delivery) triggerSubmit {
	return triggerSubmit{
		Trigger:        triggerClaim{Name: s.Source + "/" + s.Kind, Origin: originBuiltin},
		IdempotencyKey: s.Key(),
		Profile:        Profile,
		Prompt:         s.Prompt,
		Parameters:     s.Parameters,
		Delivery:       d,
	}
}

// Requester sends one submission and returns the gateway's reply: a request on
// a2a.trigger.<source>.submit, answered on a2a.trigger.reply.<source>.<id>.
type Requester interface {
	Request(ctx context.Context, source string, data []byte) ([]byte, error)
}

// The submit retry: an unavailable refusal or a request that got no reply is
// tried submitTries times, backoff apart. Every try uses the same idempotency
// key, so a try whose reply was lost is answered with the run it started.
const (
	submitTries      = 3
	submitTryTimeout = 10 * time.Second
)

// submitBackoff is the wait before the second and third tries.
var submitBackoff = []time.Duration{2 * time.Second, 4 * time.Second}

// SubmitWorstCase is the longest Submit can take: every try timing out, with
// the backoffs between them.
func SubmitWorstCase() time.Duration {
	d := time.Duration(submitTries) * submitTryTimeout
	for _, b := range submitBackoff {
		d += b
	}
	return d
}

// Result is a submission's outcome: a task id, or a refusal reason, or an
// error when no try got an answer.
type Result struct {
	TaskID  string
	Refusal string
	Detail  string
	Err     error
}

// Submitted reports a task id.
func (r Result) Submitted() bool { return r.TaskID != "" }

// ErrNoDelivery: the submission has no delivery the gateway posts or keeps
// (noDelivery), so it was not sent.
var ErrNoDelivery = errors.New("triagesubmit: the alert has no thread to deliver into and the install is not headless")

// Submitter submits triage runs.
type Submitter struct {
	Bus Requester
	// sleep is the backoff wait; tests replace it.
	sleep func(context.Context, time.Duration) error
}

func sleepCtx(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

// Submit sends s, retrying an unavailable refusal or an unanswered try. Any
// other refusal is returned at once: rate_limited waits for no slot here (the
// store's own start takes the row), and the rest say the submission or the
// install is wrong, which a retry won't fix.
func (sub *Submitter) Submit(ctx context.Context, s Submission) Result {
	if err := s.Validate(); err != nil {
		return Result{Err: err}
	}
	d, ok := s.delivery()
	if !ok {
		return Result{Err: ErrNoDelivery}
	}
	data, err := json.Marshal(s.wire(d))
	if err != nil {
		return Result{Err: fmt.Errorf("triagesubmit: marshal: %w", err)}
	}
	sleep := sub.sleep
	if sleep == nil {
		sleep = sleepCtx
	}
	var last Result
	for try := 0; try < submitTries; try++ {
		if try > 0 {
			if err := sleep(ctx, submitBackoff[try-1]); err != nil {
				return Result{Err: err}
			}
		}
		last = sub.once(ctx, s.Source, data)
		if last.Submitted() {
			return last
		}
		if last.Err == nil && last.Refusal != RefusedUnavailable {
			return last
		}
		if ctx.Err() != nil {
			return last
		}
	}
	return last
}

func (sub *Submitter) once(ctx context.Context, source string, data []byte) Result {
	ctx, cancel := context.WithTimeout(ctx, submitTryTimeout)
	defer cancel()
	raw, err := sub.Bus.Request(ctx, source, data)
	if err != nil {
		return Result{Err: err}
	}
	var rep triggerReply
	if err := json.Unmarshal(raw, &rep); err != nil {
		return Result{Err: fmt.Errorf("triagesubmit: decode reply: %w", err)}
	}
	switch {
	case rep.Refused != nil:
		return Result{Refusal: rep.Refused.Reason, Detail: rep.Refused.Detail}
	case rep.TaskID != "":
		return Result{TaskID: rep.TaskID}
	}
	return Result{Err: errors.New("triagesubmit: reply has neither a task id nor a refusal")}
}
