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
	"sync"
	"time"
)

// Reply kinds a Record holds for a row.
const (
	// ReplySubmitted: the gateway answered with a task id.
	ReplySubmitted = "submitted"
	// ReplyRefused: the gateway refused the submission.
	ReplyRefused = "refused"
	// ReplyNone: the watcher submitted and no try got an answer, or the
	// submission never left the watcher (it failed validation).
	ReplyNone = "none"
	// ReplyNoDelivery: the alert has no thread the gateway would post the
	// result into, and the install is not headless, so nothing was
	// submitted; Entry.Refusal says why.
	ReplyNoDelivery = "no_delivery"
)

// Entry is what the watcher knows about one gated row.
type Entry struct {
	TaskID string
	Reply  string
	// Refusal is the gateway's refusal reason, or for ReplyNoDelivery why
	// the alert had no thread (content-free).
	Refusal string
	At      time.Time
	GatedAt time.Time
}

// DefaultRecordCap bounds a Record. A watcher gates at most a few rows a
// minute; the cap holds hours of them.
const DefaultRecordCap = 4096

// RecordTTL is how long a Record keeps an entry: past the store's triage
// watchdog (TRIAGE_WATCHDOG_SECONDS), plus an hour, so a row the watchdog asks
// about is still held.
func RecordTTL(watchdog time.Duration) time.Duration { return watchdog + time.Hour }

// Record is the watcher's bounded, in-memory account of the rows it gated:
// row -> task id, reply kind and times. It is the watcher's own memory, never
// read from or written to the shared data volume, so a planted file cannot add
// a submission to it. It forgets on restart and when the cap or the TTL drops
// an entry; Since says from when its absence of a row means anything.
type Record struct {
	mu      sync.Mutex
	cap     int
	ttl     time.Duration
	now     func() time.Time
	entries map[int64]Entry
	order   []int64 // rows by last Put, oldest first
	since   time.Time
}

// NewRecord returns an empty Record holding at most capacity entries for ttl.
func NewRecord(capacity int, ttl time.Duration, now func() time.Time) *Record {
	if capacity <= 0 {
		capacity = DefaultRecordCap
	}
	if now == nil {
		now = time.Now
	}
	return &Record{cap: capacity, ttl: ttl, now: now, entries: map[int64]Entry{}, since: now()}
}

// Put records e for row, replacing what was there.
func (r *Record) Put(row int64, e Entry) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.expireLocked()
	if _, ok := r.entries[row]; ok {
		for i, o := range r.order {
			if o == row {
				r.order = append(r.order[:i], r.order[i+1:]...)
				break
			}
		}
	}
	r.order = append(r.order, row)
	r.entries[row] = e
	for len(r.order) > r.cap {
		r.dropLocked()
	}
}

// Lookup returns row's entry. It changes nothing a later Lookup sees except
// what the TTL has already dropped.
func (r *Record) Lookup(row int64) (Entry, bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.expireLocked()
	e, ok := r.entries[row]
	return e, ok
}

// Since is the earliest gate time the Record answers for: the process start,
// or the gate time of the newest entry the cap or the TTL dropped, whichever
// is later. A row gated before Since and not held is unknown, not unsubmitted.
func (r *Record) Since() time.Time {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.expireLocked()
	return r.since
}

func (r *Record) expireLocked() {
	if r.ttl <= 0 {
		return
	}
	cutoff := r.now().Add(-r.ttl)
	for len(r.order) > 0 && r.entries[r.order[0]].At.Before(cutoff) {
		r.dropLocked()
	}
}

func (r *Record) dropLocked() {
	row := r.order[0]
	r.order = r.order[1:]
	if e, ok := r.entries[row]; ok {
		if e.GatedAt.After(r.since) {
			r.since = e.GatedAt
		}
		delete(r.entries, row)
	}
}
