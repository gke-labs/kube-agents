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
	"testing"
	"time"
)

func TestHistogramEmpty(t *testing.T) {
	var h histogram
	if got := h.summary(); got != (latencySummary{}) {
		t.Errorf("empty summary = %+v, want zeros", got)
	}
}

func TestHistogramPercentilesWithinTheStatedError(t *testing.T) {
	var h histogram
	for i := 1; i <= 1000; i++ {
		h.record(time.Duration(i) * time.Millisecond)
	}
	cases := []struct {
		q    float64
		want time.Duration
	}{{0.50, 500 * time.Millisecond}, {0.90, 900 * time.Millisecond}, {0.99, 990 * time.Millisecond}}
	for _, c := range cases {
		got := h.percentile(c.q)
		// The bucket's upper bound: at most the growth factor over the
		// sample, and a hair of floating point either side of that.
		if float64(got) < float64(c.want)*0.9999 || float64(got) > float64(c.want)*1.0201 {
			t.Errorf("percentile(%v) = %v, want within 2%% above %v", c.q, got, c.want)
		}
	}
	if h.max != time.Second {
		t.Errorf("max = %v, want 1s exactly", h.max)
	}
	if got := h.percentile(1); got != time.Second {
		t.Errorf("percentile(1) = %v, want the exact maximum", got)
	}
	if got := h.summary().Max; got != 1000 {
		t.Errorf("summary max = %v ms, want 1000", got)
	}
}

func TestHistogramEdges(t *testing.T) {
	var short histogram
	short.record(10 * time.Microsecond)
	if got := short.percentile(0.5); got != 10*time.Microsecond {
		t.Errorf("a sample under the floor read as %v, want it capped at the maximum, 10µs", got)
	}

	var long histogram
	long.record(time.Hour)
	if got, bound := long.percentile(0.5), bucketUpperBound(histogramBuckets-1); got != bound {
		t.Errorf("a sample past the last bucket read as %v, want the last bound %v", got, bound)
	}
	if long.max != time.Hour {
		t.Errorf("max = %v, want 1h", long.max)
	}
	if bound := bucketUpperBound(histogramBuckets - 1); bound < 10*time.Minute {
		t.Errorf("the last bucket ends at %v, want at least ten minutes", bound)
	}
}

func TestHistogramMerge(t *testing.T) {
	var a, b, both histogram
	for i := 1; i <= 100; i++ {
		d := time.Duration(i) * time.Millisecond
		if i%2 == 0 {
			a.record(d)
		} else {
			b.record(d)
		}
		both.record(d)
	}
	a.merge(&b)
	if a != both {
		t.Errorf("merged histogram differs from one fed every sample: total %d max %v, want %d %v", a.total, a.max, both.total, both.max)
	}
}
