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
	"context"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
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

// A2ACapBucketHealthy: True under 80% with an age at or past the bound;
// False from 80% with the refusal and the two ways out; False for a bucket
// with no age, or one short of the bound, with the edit an admin runs; the
// fill nearer the outage named first. The age is given in days, and the
// profile that raised the bound past the floor is named.
func TestTheCapBucketCondition(t *testing.T) {
	const day = 24 * time.Hour
	const mib = 1 << 20
	week := 7 * day
	for _, c := range []struct {
		name         string
		st           capBucketState
		wantStatus   metav1.ConditionStatus
		wantReason   string
		wantInMsg    []string
		wantNotInMsg []string
	}{
		{"under 80% at the bound", capBucketState{held: 79 * mib, limit: 100 * mib, bound: week, live: week, liveKnown: true},
			metav1.ConditionTrue, capBucketReasonHealthy, []string{"under 80% of its 100 MiB", "after 7d, the 7-day floor"}, []string{"nats stream edit"}},
		{"past the bound", capBucketState{held: 1, limit: 100 * mib, bound: week, live: 30 * day, liveKnown: true},
			metav1.ConditionTrue, capBucketReasonHealthy, []string{"under 10%"}, []string{"nats stream edit"}},
		{"at 80%", capBucketState{held: 80 * mib, limit: 100 * mib, bound: week, live: week, liveKnown: true},
			metav1.ConditionFalse, capBucketReasonNearFull, []string{"80% or more of its 100 MiB", "At 100% it refuses new capability entries", "nats stream edit KV_cap --max-bytes=", "wait for older entries to expire"}, []string{"--max-age"}},
		{"full", capBucketState{held: 100 * mib, limit: 100 * mib, bound: week, live: week, liveKnown: true},
			metav1.ConditionFalse, capBucketReasonNearFull, []string{"100% or more"}, nil},
		{"no age", capBucketState{held: 1, limit: 100 * mib, bound: week, live: 0, liveKnown: true},
			metav1.ConditionFalse, capBucketReasonAgeShort, []string{"no max age, so nothing ever leaves it and it fills", "nats stream edit KV_cap --max-age=604800s"}, nil},
		{"an age short of a raised bound", capBucketState{held: 1, limit: 100 * mib, bound: 8*day + 7*time.Hour, driver: "long", live: week, liveKnown: true},
			metav1.ConditionFalse, capBucketReasonAgeShort, []string{"max age is 7d, so an entry can expire while its task still needs it", "past the 7-day floor for AgentProfile long's queue timeout", "--max-age=716400s"}, nil},
		{"near full with no age", capBucketState{held: 90 * mib, limit: 100 * mib, bound: week, live: 0, liveKnown: true},
			metav1.ConditionFalse, capBucketReasonNearFull, []string{"90% or more", "no max age", "--max-age=604800s"}, nil},
		{"no byte limit", capBucketState{held: 5, limit: -1, bound: week, live: week, liveKnown: true},
			metav1.ConditionTrue, capBucketReasonHealthy, []string{"no byte limit"}, nil},
		{"an unread age", capBucketState{held: 1, limit: 100 * mib, bound: week},
			metav1.ConditionTrue, capBucketReasonHealthy, []string{"live max age could not be read"}, []string{"nats stream edit"}},
	} {
		got := capBucketCondition(c.st)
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
	at := func(held int64) string {
		return capBucketCondition(capBucketState{held: held << 20, limit: 100 << 20, bound: a2aCapBucketMinAge, live: a2aCapBucketMinAge, liveKnown: true}).Message
	}
	if at(31) != at(39) {
		t.Errorf("31%% and 39%% differ:\n%s\n%s", at(31), at(39))
	}
	if at(31) == at(40) {
		t.Errorf("31%% and 40%% read the same: %s", at(31))
	}
}

// The poll writes A2ACapBucketHealthy from the exporter's fill and the live
// age off the monitor port: False while the bucket has no age, True once an
// admin has set it, and removed when the operator can no longer read the bus.
func TestThePollWritesTheCapBucketCondition(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
	rig.serve(1, a2aProvisionedStreams...)
	rig.source.bodies[busStreamsAddr(0)] += "jetstream_stream_limit_bytes{stream_name=\"KV_cap\"} 268435456\n"
	live := time.Duration(0)
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {MaxAge: live}}, nil
	}
	cond := func() *metav1.Condition {
		return meta.FindStatusCondition(rig.agent().Status.Conditions, capBucketConditionType)
	}
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != capBucketReasonAgeShort {
		t.Fatalf("with no age: %+v, want False %s", c, capBucketReasonAgeShort)
	}
	live = a2aCapBucketMinAge
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != capBucketReasonHealthy {
		t.Fatalf("with the age set: %+v, want True %s", c, capBucketReasonHealthy)
	}
	t.Setenv(operatorNamespaceEnvVar, "")
	rig.poll()
	if c := cond(); c != nil {
		t.Errorf("with the operator's identity unknown: %+v, want no condition", c)
	}
}
