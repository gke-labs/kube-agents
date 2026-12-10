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
	"errors"
	"fmt"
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

// A2ACapBucketHealthy: True under 80% or with no byte limit, False from 80%
// with the refusal and the two ways out; the fill to the nearest tenth, the
// age in days, and the profile that raised it past the floor named.
func TestTheCapBucketCondition(t *testing.T) {
	const day = 24 * time.Hour
	const mib = 1 << 20
	for _, c := range []struct {
		name         string
		held, limit  int64
		age, bound   time.Duration // the bucket's own max_age, and the operator's bound
		driver       string
		wantStatus   metav1.ConditionStatus
		wantReason   string
		wantInMsg    []string
		wantNotInMsg []string
	}{
		{"under 80%", 79 * mib, 100 * mib, 7 * day, 7 * day, "", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"under 80% of its 100 MiB", "after 7d, the 7-day floor"}, []string{"nats stream edit", "bound"}},
		{"at 80%", 80 * mib, 100 * mib, 7 * day, 7 * day, "", metav1.ConditionFalse, capBucketReasonNearFull,
			[]string{"80% or more of its 100 MiB", "At 100% it refuses new capability entries", "nats stream edit KV_cap --max-bytes=", "wait for older entries to expire"}, nil},
		{"full", 100 * mib, 100 * mib, 7 * day, 7 * day, "", metav1.ConditionFalse, capBucketReasonNearFull,
			[]string{"100% or more"}, nil},
		{"no byte limit", 5, -1, 7 * day, 7 * day, "", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"no byte limit"}, nil},
		{"raised past the floor", 1, 100 * mib, 8*day + 7*time.Hour, 8*day + 7*time.Hour, "long", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"under 10%", "after 8d 7h0m0s, past the 7-day floor for AgentProfile long's queue timeout"}, []string{"bound"}},
		{"a bucket with no age", 1, 100 * mib, 0, 7 * day, "", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"never age out", "no max age yet", "capability verifier raises it to the operator's bound, 7d, the 7-day floor, at start"}, []string{"age out after", "created"}},
		{"a bucket with no age, near full", 90 * mib, 100 * mib, 0, 7 * day, "", metav1.ConditionFalse, capBucketReasonNearFull,
			[]string{"never age out", "No entry expires while it has no max age", "nats stream edit KV_cap --max-bytes="}, []string{"wait for older entries to expire", "age out after"}},
		{"a bucket under a longer bound, not yet raised", 1, 100 * mib, 7 * day, 8*day + 7*time.Hour, "long", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"after 7d, the bucket's max age", "bound for its age is 8d 7h0m0s, past the 7-day floor for AgentProfile long's queue timeout", "verifier raises a shorter age to it"}, []string{"created with"}},
		{"a bucket over a bound that fell", 1, 100 * mib, 10 * day, 7 * day, "", metav1.ConditionTrue, capBucketReasonHealthy,
			[]string{"after 10d, the bucket's max age", "bound for its age is 7d, the 7-day floor", "nothing lowers a longer one"}, []string{"created with"}},
	} {
		got := capBucketCondition(c.held, c.limit, c.age, c.bound, c.driver)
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
		return capBucketCondition(held<<20, 100<<20, a2aCapBucketMinAge, a2aCapBucketMinAge, "").Message
	}
	if at(31) != at(39) {
		t.Errorf("31%% and 39%% differ:\n%s\n%s", at(31), at(39))
	}
	if at(31) == at(40) {
		t.Errorf("31%% and 40%% read the same: %s", at(31))
	}
}

// The poll writes A2ACapBucketHealthy from the exporter's fill and the
// bucket's own max_age off the bus's stream report: True with room, False
// near full, the age the bucket has rather than the operator's bound, nothing
// while that age can't be read, and removed when the operator can no longer
// read the bus.
func TestThePollWritesTheCapBucketCondition(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
	var bucketAge time.Duration
	var stateErr error
	listed := true
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		if stateErr != nil {
			return nil, stateErr
		}
		streams := map[string]a2aBusStream{a2aTasksStream: {MaxConsumers: -1}}
		if listed {
			streams["KV_"+a2aCapBucket] = a2aBusStream{MaxAge: bucketAge}
		}
		return streams, nil
	}
	serveCap := func(held int64) {
		rig.serve(1, a2aProvisionedStreams...)
		// After the stream list's own KV_cap line, so these values are the
		// ones the fold keeps.
		rig.source.bodies[busStreamsAddr(0)] += fmt.Sprintf("jetstream_stream_total_bytes{stream_name=\"KV_cap\"} %d\njetstream_stream_limit_bytes{stream_name=\"KV_cap\"} %d\n", held, 100<<20)
	}
	cond := func() *metav1.Condition {
		return meta.FindStatusCondition(rig.agent().Status.Conditions, capBucketConditionType)
	}
	// Before any age is read, nothing is written.
	stateErr = errors.New("connection refused")
	serveCap(10 << 20)
	rig.poll()
	if c := cond(); c != nil {
		t.Fatalf("with the stream report unreadable: %+v, want no condition", c)
	}
	stateErr, listed = nil, false
	rig.poll()
	if c := cond(); c != nil {
		t.Fatalf("with KV_cap missing from the stream report: %+v, want no condition", c)
	}
	listed = true
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionTrue || !strings.Contains(c.Message, "never age out") {
		t.Fatalf("a bucket with no age: %+v, want True saying its entries never age out", c)
	}
	bucketAge = a2aCapBucketMinAge
	serveCap(10 << 20)
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != capBucketReasonHealthy || !strings.Contains(c.Message, "age out after 7d, the 7-day floor") {
		t.Fatalf("with room and the bucket at the bound: %+v, want True %s with its age", c, capBucketReasonHealthy)
	}
	serveCap(90 << 20)
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != capBucketReasonNearFull {
		t.Fatalf("near full: %+v, want False %s", c, capBucketReasonNearFull)
	}
	t.Setenv(operatorNamespaceEnvVar, "")
	rig.poll()
	if c := cond(); c != nil {
		t.Errorf("with the operator's identity unknown: %+v, want no condition", c)
	}
}
