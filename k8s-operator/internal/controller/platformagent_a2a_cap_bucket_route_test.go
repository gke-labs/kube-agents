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
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	batchv1 "k8s.io/api/batch/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func TestSubjectsOverlap(t *testing.T) {
	for _, c := range []struct {
		a, b string
		want bool
	}{
		{"$KV.cap.>", "$KV.cap.>", true},
		{">", "$KV.cap.>", true},
		{"$KV.>", "$KV.cap.>", true},
		{"*.cap.>", "$KV.cap.>", true},
		{"$KV.cap.root.x", "$KV.cap.>", true},
		{"$KV.*.x", "$KV.cap.>", true},
		{"$KV.cap", "$KV.cap.>", false},
		{"$KV.capx.>", "$KV.cap.>", false},
		{"a2a.tasks.>", "$KV.cap.>", false},
		{"$KV.session-state.>", "$KV.cap.>", false},
	} {
		if got := subjectsOverlap(c.a, c.b); got != c.want {
			t.Errorf("subjectsOverlap(%q, %q) = %v, want %v", c.a, c.b, got, c.want)
		}
	}
}

func TestTheCapBucketsRoutes(t *testing.T) {
	capStream := "KV_" + a2aCapBucket
	if r := capBucketRoutes(map[string]a2aBusStream{capStream: {}, a2aTasksStream: {}, "TOPICS-STATE": {RePublishDest: "a2a.topics.x.>"}}); r != nil {
		t.Fatalf("a provisioned bus has routes %v", r)
	}
	got := capBucketRoutes(map[string]a2aBusStream{
		capStream:      {Sources: 1, Mirror: true, SubjectTransform: true, RePublishDest: "x.>"},
		a2aTasksStream: {RePublishDest: "$KV.cap.>"},
		"TOPICS-STATE": {RePublishDest: ">"},
		"DIRECTORY":    {RePublishDest: "a2a.agents.>", Origins: []string{a2aTasksStream}},
		"BACKUP":       {Origins: []string{capStream}},
		"SOURCER":      {Origins: []string{"OTHER", capStream}},
	})
	want := []string{
		`KV_cap sources from 1 other stream(s)`,
		`KV_cap mirrors another stream`,
		`KV_cap rewrites the subjects it stores`,
		`KV_cap republishes onto "x.>"`,
		`stream "BACKUP" copies KV_cap`,
		`stream "SOURCER" copies KV_cap`,
		`stream "TASKS" republishes onto "$KV.cap.>"`,
		`stream "TOPICS-STATE" republishes onto ">"`,
	}
	if !slices.Equal(got, want) {
		t.Fatalf("routes:\n got %q\nwant %q", got, want)
	}
	long := strings.Repeat("a", 500)
	if r := capBucketRoutes(map[string]a2aBusStream{long: {RePublishDest: ">"}}); len(r) != 1 || len(r[0]) > 2*capBucketRouteTextMax+64 {
		t.Fatalf("a long stream name was not cut: %d bytes", len(r[0]))
	}
}

// The report's republish, sources and mirror, read from a real server's /jsz
// rather than a hand-written body, so the field names are the server's.
func TestTheJszReportDecodesEachStreamsRoutes(t *testing.T) {
	s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, HTTPHost: "127.0.0.1", HTTPPort: -1,
		JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	for _, cfg := range []*nats.StreamConfig{
		{Name: a2aTasksStream, Subjects: []string{"a2a.tasks.>"}, RePublish: &nats.RePublish{Source: "a2a.tasks.>", Destination: "$KV.cap.>"}},
		{Name: "KV_" + a2aCapBucket, Subjects: []string{"$KV.cap.>"}, Sources: []*nats.StreamSource{{Name: "OTHER"}},
			SubjectTransform: &nats.SubjectTransformConfig{Source: "$KV.cap.hop.*.*", Destination: "$KV.cap.root.{{wildcard(2)}}"}},
		{Name: "MIRRORED", Mirror: &nats.StreamSource{Name: a2aTasksStream}},
		{Name: "CAP-BACKUP", Mirror: &nats.StreamSource{Name: "KV_" + a2aCapBucket}},
	} {
		if _, err := js.AddStream(cfg); err != nil {
			t.Fatalf("add %s: %v", cfg.Name, err)
		}
	}
	resp, err := http.Get(fmt.Sprintf("http://%s:%d%s", "127.0.0.1", s.MonitorAddr().Port, a2aBusJszStreamsPath))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	got, err := decodeA2AJsz("jsz", resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	if d := got[a2aTasksStream].RePublishDest; d != "$KV.cap.>" {
		t.Errorf("TASKS republish dest = %q", d)
	}
	if n := got["KV_"+a2aCapBucket].Sources; n != 1 {
		t.Errorf("KV_cap sources = %d", n)
	}
	if !got["KV_"+a2aCapBucket].SubjectTransform || got[a2aTasksStream].SubjectTransform {
		t.Errorf("subject transform flags: KV_cap %v, TASKS %v", got["KV_"+a2aCapBucket].SubjectTransform, got[a2aTasksStream].SubjectTransform)
	}
	if !got["MIRRORED"].Mirror || got[a2aTasksStream].Mirror || got["KV_"+a2aCapBucket].Mirror {
		t.Errorf("mirror flags: MIRRORED %v, TASKS %v, KV_cap %v", got["MIRRORED"].Mirror, got[a2aTasksStream].Mirror, got["KV_"+a2aCapBucket].Mirror)
	}
	for name, want := range map[string][]string{"MIRRORED": {a2aTasksStream}, "CAP-BACKUP": {"KV_" + a2aCapBucket}, "KV_" + a2aCapBucket: {"OTHER"}, a2aTasksStream: nil} {
		if o := got[name].Origins; !slices.Equal(o, want) {
			t.Errorf("%s origins = %q, want %q", name, o, want)
		}
	}
	if r := capBucketRoutes(got); !slices.Contains(r, `stream "CAP-BACKUP" copies KV_cap`) {
		t.Errorf("routes from a real report %q lack the bucket's copy", r)
	}
}

func TestThePollWritesTheCapBucketsRoutes(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
	var tasks, capBucket a2aBusStream
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		cb := capBucket
		cb.MaxAge = a2aCapBucketMinAge
		return map[string]a2aBusStream{a2aTasksStream: tasks, "KV_" + a2aCapBucket: cb}, nil
	}
	rig.serve(1, a2aProvisionedStreams...)
	rig.source.bodies[busStreamsAddr(0)] += fmt.Sprintf("jetstream_stream_total_bytes{stream_name=\"KV_cap\"} %d\njetstream_stream_limit_bytes{stream_name=\"KV_cap\"} %d\n", 10<<20, 100<<20)
	cond := func() *metav1.Condition {
		return meta.FindStatusCondition(rig.agent().Status.Conditions, capBucketConditionType)
	}
	rig.poll()
	if c := cond(); c == nil || c.Reason != capBucketReasonHealthy {
		t.Fatalf("no routes: %+v, want %s", c, capBucketReasonHealthy)
	}
	tasks.RePublishDest = "$KV.cap.>"
	rig.poll()
	if c := cond(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != capBucketReasonUnprovisionedRoute || !strings.Contains(c.Message, `stream "TASKS" republishes onto "$KV.cap.>"`) {
		t.Fatalf("a republish into the bucket: %+v, want False %s naming TASKS", c, capBucketReasonUnprovisionedRoute)
	}
	tasks.RePublishDest, capBucket.Sources = "", 1
	rig.poll()
	if c := cond(); c == nil || c.Reason != capBucketReasonUnprovisionedRoute || !strings.Contains(c.Message, "KV_cap sources from 1 other stream(s)") {
		t.Fatalf("a source on the bucket: %+v, want %s naming it", c, capBucketReasonUnprovisionedRoute)
	}
	capBucket.Sources = 0
	rig.poll()
	if c := cond(); c == nil || c.Reason != capBucketReasonHealthy {
		t.Fatalf("routes removed: %+v, want %s again", c, capBucketReasonHealthy)
	}
}
