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
	"math"
	"time"
)

const (
	// The latency record is a fixed-size histogram, not a list of samples,
	// so a run of any length holds histogramBuckets counters per worker and
	// no more. Bucket i covers (histogramFloor*growth^(i-1),
	// histogramFloor*growth^i], and a percentile is reported as its bucket's
	// upper bound, so it overstates the true value by at most
	// histogramGrowth-1, two per cent. 800 buckets of that growth reach from
	// 100 microseconds to about 12 minutes; a shorter sample lands in the
	// first bucket and reads as the floor, a longer one in the last. The
	// maximum is kept exactly, and no percentile is reported above it.
	histogramFloor   = 100 * time.Microsecond
	histogramGrowth  = 1.02
	histogramBuckets = 800

	percentile50 = 0.50
	percentile90 = 0.90
	percentile99 = 0.99
)

// histogramLogGrowth is the divisor that turns a ratio to the floor into a
// bucket index.
var histogramLogGrowth = math.Log(histogramGrowth)

// histogram counts durations in geometric buckets. It is not safe for
// concurrent use: each worker owns one and run merges them at the end.
type histogram struct {
	counts [histogramBuckets]int64
	total  int64
	max    time.Duration
}

// latencySummary is a histogram as the result reports it, in milliseconds.
type latencySummary struct {
	P50 float64 `json:"p50"`
	P90 float64 `json:"p90"`
	P99 float64 `json:"p99"`
	Max float64 `json:"max"`
}

func bucketIndex(d time.Duration) int {
	if d <= histogramFloor {
		return 0
	}
	i := int(math.Ceil(math.Log(float64(d)/float64(histogramFloor)) / histogramLogGrowth))
	return min(i, histogramBuckets-1)
}

func bucketUpperBound(i int) time.Duration {
	return time.Duration(float64(histogramFloor) * math.Pow(histogramGrowth, float64(i)))
}

func (h *histogram) record(d time.Duration) {
	h.counts[bucketIndex(d)]++
	h.total++
	h.max = max(h.max, d)
}

func (h *histogram) merge(other *histogram) {
	for i, n := range other.counts {
		h.counts[i] += n
	}
	h.total += other.total
	h.max = max(h.max, other.max)
}

// percentile is the upper bound of the bucket holding the q-th sample in
// order, capped at the exact maximum; zero for an empty histogram.
func (h *histogram) percentile(q float64) time.Duration {
	if h.total == 0 {
		return 0
	}
	rank := max(int64(math.Ceil(q*float64(h.total))), 1)
	var seen int64
	for i, n := range h.counts {
		seen += n
		if seen >= rank {
			return min(bucketUpperBound(i), h.max)
		}
	}
	return h.max
}

func milliseconds(d time.Duration) float64 {
	return float64(d) / float64(time.Millisecond)
}

func (h *histogram) summary() latencySummary {
	return latencySummary{
		P50: milliseconds(h.percentile(percentile50)),
		P90: milliseconds(h.percentile(percentile90)),
		P99: milliseconds(h.percentile(percentile99)),
		Max: milliseconds(h.max),
	}
}
