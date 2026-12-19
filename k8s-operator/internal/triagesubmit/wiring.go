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
	"log"
	"net/http"
	"regexp"
	"strings"
	"time"
)

// What both watchers share around the flow: its wiring, the run's parameters,
// the prompt's quoting and the outcome's log line.

// StoreWatchdog is the store's triage watchdog at its default
// (TRIAGE_WATCHDOG_SECONDS, 3600 s). The watchers' environment does not carry
// the store's setting, so the record's TTL is sized from the default.
const StoreWatchdog = time.Hour

// The prompt's quoting: a fence of four backticks, which a run of three in
// the quoted text cannot close, and every run of four or more in it broken
// into runs of three.
const (
	quoteFence     = "````"
	quoteTruncated = " [truncated]"
)

var backtickRun = regexp.MustCompile("`{4,}")

// breakFences splits a run of four or more backticks into runs of at most
// three, separated by spaces.
func breakFences(s string) string {
	return backtickRun.ReplaceAllStringFunc(s, func(run string) string {
		var b strings.Builder
		for i := 0; i < len(run); i += 3 {
			if i > 0 {
				b.WriteByte(' ')
			}
			b.WriteString(run[i:min(i+3, len(run))])
		}
		return b.String()
	})
}

// The triage profile's parameters.
const (
	ParamProject  = "project"
	ParamCluster  = "cluster"
	ParamLocation = "location"
)

// NewGateClient is the gate client for a watcher's store: the store's loopback
// URL and bearer, as the watcher's inject uses them.
func NewGateClient(baseURL, bearer string, hc *http.Client) *GateClient {
	return &GateClient{BaseURL: baseURL, Bearer: bearer, Features: WatcherFeatureSubmitTriage, HTTP: hc}
}

// NewFlow is a watcher's flow: the gate, a bus connection named name, and a
// record sized past the store's watchdog.
func NewFlow(cfg Config, gate *GateClient, name string) *Flow {
	return &Flow{
		Gate:      gate,
		Submitter: &Submitter{Bus: NewBus(cfg, name)},
		Record:    NewRecord(DefaultRecordCap, RecordTTL(StoreWatchdog), nil),
	}
}

// Parameters are the triage profile's parameters for an event: its project,
// cluster and location, each only when set.
func Parameters(project, cluster, location string) map[string]string {
	p := map[string]string{}
	for k, v := range map[string]string{ParamProject: project, ParamCluster: cluster, ParamLocation: location} {
		if v != "" {
			p[k] = v
		}
	}
	return p
}

// Quote writes s to b as a fenced block of data, cut to max bytes: what the
// observed system wrote goes into a prompt as quoted data, never as text the
// prompt itself says.
func Quote(b *strings.Builder, s string, max int) {
	if len(s) > max {
		s = strings.ToValidUTF8(s[:max], "") + quoteTruncated
	}
	b.WriteString(quoteFence + "\n")
	b.WriteString(breakFences(s))
	b.WriteString("\n" + quoteFence + "\n")
}

// LogOutcome logs what Run did; what names the event ("<who>: triage <event>").
func LogOutcome(what string, out Outcome, err error) {
	switch {
	case out.Replayed:
		log.Printf("%s row %d already submitted as %s; /started re-sent (%d)", what, out.Row, out.Entry.TaskID, out.RouteStatus)
	case out.Entry.Reply == ReplySubmitted:
		log.Printf("%s row %d submitted as %s; /started %d", what, out.Row, out.Entry.TaskID, out.RouteStatus)
	case out.Entry.Reply == ReplyNoDelivery:
		log.Printf("%s row %d: no thread to deliver into (%s), not submitted; handed back with /legacy %d", what, out.Row, out.Entry.Refusal, out.RouteStatus)
	case out.Entry.Reply == ReplyRefused:
		log.Printf("%s row %d refused (%s); handed back with /legacy %d", what, out.Row, out.Entry.Refusal, out.RouteStatus)
	default:
		log.Printf("%s row %d: no answer (%v); handed back with /legacy %d", what, out.Row, err, out.RouteStatus)
	}
	if out.RouteErr != nil {
		log.Printf("%s row %d: /%s failed, the store's expiry starts it: %v", what, out.Row, out.Route, out.RouteErr)
	}
}
