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
	"testing"
	"time"
)

type fakeClock struct{ t time.Time }

func (c *fakeClock) now() time.Time          { return c.t }
func (c *fakeClock) advance(d time.Duration) { c.t = c.t.Add(d) }

func TestRecordSinceStartsAtProcessStart(t *testing.T) {
	clk := &fakeClock{t: time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)}
	r := NewRecord(4, time.Hour, clk.now)
	if !r.Since().Equal(clk.t) {
		t.Fatalf("since %v, want process start %v", r.Since(), clk.t)
	}
	clk.advance(time.Minute)
	r.Put(1, Entry{Reply: ReplySubmitted, TaskID: "t1", At: clk.t, GatedAt: clk.t})
	if e, ok := r.Lookup(1); !ok || e.TaskID != "t1" {
		t.Fatalf("lookup %+v %v", e, ok)
	}
	if _, ok := r.Lookup(2); ok {
		t.Fatalf("row 2 was never put")
	}
	if !r.Since().Equal(clk.t.Add(-time.Minute)) {
		t.Errorf("since moved with no drop")
	}
}

func TestRecordCapDropsTheOldestAndMovesSince(t *testing.T) {
	clk := &fakeClock{t: time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)}
	r := NewRecord(2, time.Hour, clk.now)
	gate := func(i int) time.Time { return clk.t.Add(time.Duration(i) * time.Second) }
	for i := 1; i <= 3; i++ {
		r.Put(int64(i), Entry{Reply: ReplyRefused, At: clk.t, GatedAt: gate(i)})
	}
	if _, ok := r.Lookup(1); ok {
		t.Errorf("row 1 should be dropped by the cap")
	}
	for _, row := range []int64{2, 3} {
		if _, ok := r.Lookup(row); !ok {
			t.Errorf("row %d dropped", row)
		}
	}
	if !r.Since().Equal(gate(1)) {
		t.Errorf("since %v, want the dropped row's gate time %v", r.Since(), gate(1))
	}
}

func TestRecordTTLDropsAndMovesSince(t *testing.T) {
	clk := &fakeClock{t: time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)}
	ttl := RecordTTL(time.Hour)
	if ttl != 2*time.Hour {
		t.Fatalf("ttl %v, want the watchdog plus an hour", ttl)
	}
	r := NewRecord(10, ttl, clk.now)
	g1 := clk.t
	r.Put(1, Entry{Reply: ReplySubmitted, TaskID: "t1", At: clk.t, GatedAt: g1})
	clk.advance(time.Hour)
	r.Put(2, Entry{Reply: ReplySubmitted, TaskID: "t2", At: clk.t, GatedAt: clk.t})
	clk.advance(ttl - time.Hour + time.Second)
	if _, ok := r.Lookup(1); ok {
		t.Errorf("row 1 outlived the TTL")
	}
	if _, ok := r.Lookup(2); !ok {
		t.Errorf("row 2 dropped early")
	}
	if !r.Since().Equal(g1) {
		t.Errorf("since %v, want %v", r.Since(), g1)
	}
}

func TestRecordRePutMovesTheRowToTheBack(t *testing.T) {
	clk := &fakeClock{t: time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)}
	r := NewRecord(2, time.Hour, clk.now)
	r.Put(1, Entry{Reply: ReplyNone, At: clk.t})
	r.Put(2, Entry{Reply: ReplyNone, At: clk.t})
	r.Put(1, Entry{Reply: ReplySubmitted, TaskID: "t1", At: clk.t})
	r.Put(3, Entry{Reply: ReplyNone, At: clk.t})
	if _, ok := r.Lookup(2); ok {
		t.Errorf("row 2 should be the one the cap dropped")
	}
	if e, ok := r.Lookup(1); !ok || e.TaskID != "t1" {
		t.Errorf("row 1: %+v %v", e, ok)
	}
}
