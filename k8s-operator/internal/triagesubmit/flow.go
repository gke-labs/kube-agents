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
	"fmt"
	"time"
)

// FlowWorstCase is the longest Run takes: every submit try timing out, then
// one /started or /legacy call timing out. The store expires a gate-allowed
// row after 15 minutes and starts its own triage for it; Run finishes well
// inside that, so a row is never both submitted here and started by expiry
// unless the store itself is unreachable for the whole of it.
func FlowWorstCase() time.Duration { return SubmitWorstCase() + RouteTimeout }

// Route names which store route Run called.
const (
	RouteStarted = "started"
	RouteLegacy  = "legacy"
)

// Outcome is what Run did for one allowed row.
type Outcome struct {
	Row   int64
	Entry Entry
	// Replayed: the Record already held a task for the row, so nothing was
	// submitted and /started was re-sent with that task.
	Replayed    bool
	Route       string
	RouteStatus RouteStatus
	RouteErr    error
}

// Flow takes an allowed row from the gate to a run: submit, then tell the
// store.
type Flow struct {
	Gate      *GateClient
	Submitter *Submitter
	Record    *Record
	// Now is the clock; nil is time.Now.
	Now func() time.Time
}

func (f *Flow) now() time.Time {
	if f.Now != nil {
		return f.Now()
	}
	return time.Now()
}

// Run submits s for the allowed answer ans and reports the outcome to the
// store: /started with the task id, or /legacy on a refusal, when no try got
// an answer, or when the alert has no thread to deliver into (not submitted at
// all), so the store's own start triages the row instead. The answer
// supplies the row, the session and the alert; s supplies everything the run
// is built from. A row the Record already holds a task for is not submitted
// again: a replayed allow is one run.
func (f *Flow) Run(ctx context.Context, ans Answer, s Submission, gatedAt time.Time) (Outcome, error) {
	if ans.Decision != DecisionAllow {
		return Outcome{}, fmt.Errorf("triagesubmit: decision %q is not an allow", ans.Decision)
	}
	row, err := ParseRowID(ans.LedgerRowID)
	if err != nil {
		return Outcome{}, fmt.Errorf("triagesubmit: %w", err)
	}
	ctx, cancel := context.WithTimeout(ctx, FlowWorstCase())
	defer cancel()

	out := Outcome{Row: row}
	if prev, ok := f.Record.Lookup(row); ok && prev.Reply == ReplySubmitted {
		out.Entry, out.Replayed = prev, true
		out.Route = RouteStarted
		out.RouteStatus, out.RouteErr = f.Gate.Started(ctx, row, prev.TaskID)
		return out, nil
	}

	s.SessionID = ans.SessionID
	s.Alert = ans.Alert
	e := Entry{At: f.now(), GatedAt: gatedAt}
	why := s.noDelivery()
	var res Result
	if why == "" {
		res = f.Submitter.Submit(ctx, s)
	}
	switch {
	case why != "":
		e.Reply, e.Refusal = ReplyNoDelivery, why
	case res.Submitted():
		e.Reply, e.TaskID = ReplySubmitted, res.TaskID
	case res.Err == nil:
		e.Reply, e.Refusal = ReplyRefused, res.Refusal
	default:
		e.Reply = ReplyNone
	}
	f.Record.Put(row, e)
	out.Entry = e

	if e.Reply == ReplySubmitted {
		out.Route = RouteStarted
		out.RouteStatus, out.RouteErr = f.Gate.Started(ctx, row, e.TaskID)
	} else {
		out.Route = RouteLegacy
		out.RouteStatus, out.RouteErr = f.Gate.Legacy(ctx, row)
	}
	return out, res.Err
}
