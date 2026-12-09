/*
Copyright 2026 Google LLC.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"strings"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// The exporter's body gives the cap bucket's bytes and byte limit, and only
// the cap bucket's: another stream's series leave the reading alone.
func TestTheExporterReadingCarriesTheCapBucketsFill(t *testing.T) {
	body := strings.Join([]string{
		`jetstream_server_total_streams{server_id="nats-0",meta_leader="nats-0"} 9`,
		`jetstream_stream_total_bytes{stream_name="TASKS"} 999`,
		`jetstream_stream_limit_bytes{stream_name="TASKS"} 5000`,
		`jetstream_stream_total_bytes{stream_name="KV_cap"} 1234`,
		`jetstream_stream_limit_bytes{stream_name="KV_cap"} 268435456`,
	}, "\n") + "\n"
	reading, err := foldBusStreamsBody(strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if !reading.capHeldRead || !reading.capLimitRead || reading.capHeld != 1234 || reading.capLimit != 268435456 {
		t.Errorf("reading %+v, want the cap bucket at 1234 of 268435456 bytes", reading)
	}
	if !reading.streams["KV_cap"] || !reading.streams["TASKS"] {
		t.Errorf("streams %v, want both listed", reading.streams)
	}
	// An exporter that reads no config writes no limit: no fill.
	reading, err = foldBusStreamsBody(strings.NewReader(`jetstream_stream_total_bytes{stream_name="KV_cap"} 1234` + "\n"))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, ok := capBucketFill([]busServerReading{reading}); ok {
		t.Errorf("a reading with no byte limit gave a fill")
	}
}

// The fill is the fullest server's: a replica behind its leader holds less.
func TestTheCapBucketFillIsTheFullestServers(t *testing.T) {
	held, limit, ok := capBucketFill([]busServerReading{
		{capHeld: 10, capHeldRead: true, capLimit: 100, capLimitRead: true},
		{capHeld: 30, capHeldRead: true, capLimit: 100, capLimitRead: true},
		{capHeld: 99, capHeldRead: true},
	})
	if !ok || held != 30 || limit != 100 {
		t.Errorf("fill %d of %d (%v), want 30 of 100", held, limit, ok)
	}
}

// A2ACapBucketHasRoom: True under 80%, False from 80% with the refusal and
// the two ways out, True with no byte limit; the age is given in days, and
// the profile that raised it past the floor is named.
func TestTheCapBucketCondition(t *testing.T) {
	const day = 24 * time.Hour
	for _, c := range []struct {
		name         string
		held, limit  int64
		age          time.Duration
		driver       string
		wantStatus   metav1.ConditionStatus
		wantReason   string
		wantInMsg    []string
		wantNotInMsg []string
	}{
		{"under 80%", 79 << 20, 100 << 20, 7 * day, "", metav1.ConditionTrue, capBucketReasonRoom,
			[]string{"under 80% of its 100 MiB", "after 7d, the 7-day floor"}, []string{"nats stream edit"}},
		{"at 80%", 80 << 20, 100 << 20, 7 * day, "", metav1.ConditionFalse, capBucketReasonNearFull,
			[]string{"80% or more of its 100 MiB", "At 100% it refuses new capability entries", "nats stream edit KV_cap --max-bytes=", "wait for older entries to expire"}, nil},
		{"full", 100 << 20, 100 << 20, 7 * day, "", metav1.ConditionFalse, capBucketReasonNearFull,
			[]string{"100% or more"}, nil},
		{"no byte limit", 5, -1, 7 * day, "", metav1.ConditionTrue, capBucketReasonRoom,
			[]string{"no byte limit"}, nil},
		{"raised past the floor", 1, 100 << 20, 8*day + 7*time.Hour, "long", metav1.ConditionTrue, capBucketReasonRoom,
			[]string{"under 10%", "after 8d 7h0m0s, past the 7-day floor for AgentProfile long's queue timeout"}, nil},
	} {
		got := capBucketCondition(c.held, c.limit, c.age, c.driver)
		if got.Type != capBucketConditionType || got.Status != c.wantStatus || got.Reason != c.wantReason {
			t.Errorf("%s: %s %s %s, want %s %s", c.name, got.Type, got.Status, got.Reason, c.wantStatus, c.wantReason)
		}
		for _, w := range c.wantInMsg {
			if !strings.Contains(got.Message, w) {
				t.Errorf("%s: message lacks %q:\n%s", c.name, w, got.Message)
			}
		}
		for _, w := range c.wantNotInMsg {
			if strings.Contains(got.Message, w) {
				t.Errorf("%s: message has %q:\n%s", c.name, w, got.Message)
			}
		}
	}
}

// The message moves only when the fill crosses a tenth, so a busy bucket
// doesn't patch the status on every poll.
func TestTheCapBucketConditionIsStableWithinATenth(t *testing.T) {
	a := capBucketCondition(31<<20, 100<<20, a2aCapBucketMinAge, "")
	b := capBucketCondition(39<<20, 100<<20, a2aCapBucketMinAge, "")
	c := capBucketCondition(40<<20, 100<<20, a2aCapBucketMinAge, "")
	if a.Message != b.Message {
		t.Errorf("31%% and 39%% differ:\n%s\n%s", a.Message, b.Message)
	}
	if a.Message == c.Message {
		t.Errorf("31%% and 40%% read the same: %s", a.Message)
	}
}
