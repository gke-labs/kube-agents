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
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
)

var capRaiseTestNow = time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)

const capRaiseTestTarget = 10 * 24 * time.Hour

func capRaiseRig(t *testing.T, objs ...client.Object) (*PlatformAgentReconciler, client.Client, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	r, cl := kvCompactRig(t, objs...)
	return r, cl, kvCompactAgent(t, cl)
}

func capRaiseJobs(t *testing.T, cl client.Client) []batchv1.Job {
	t.Helper()
	var jobs batchv1.JobList
	if err := cl.List(context.Background(), &jobs, client.MatchingLabels{a2aComponentLabel: capRaiseComponent}); err != nil {
		t.Fatal(err)
	}
	return jobs.Items
}

func capRaiseSAs(t *testing.T, cl client.Client) []corev1.ServiceAccount {
	t.Helper()
	var sas corev1.ServiceAccountList
	if err := cl.List(context.Background(), &sas, client.MatchingLabels{a2aComponentLabel: capRaiseComponent}); err != nil {
		t.Fatal(err)
	}
	return sas.Items
}

func capRaiseRecordOf(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) capRaiseRecord {
	t.Helper()
	rec, _, ok, err := r.readCapRaiseRecord(context.Background(), agent)
	if err != nil || !ok {
		t.Fatalf("no run record: ok=%v err=%v", ok, err)
	}
	return rec
}

// setCapRaiseJobStatus marks the run's Job finished.
func setCapRaiseJobStatus(t *testing.T, cl client.Client, cond batchv1.JobConditionType) {
	t.Helper()
	jobs := capRaiseJobs(t, cl)
	if len(jobs) != 1 {
		t.Fatalf("%d raise Jobs, want 1", len(jobs))
	}
	job := jobs[0]
	job.Status.Conditions = append(job.Status.Conditions, batchv1.JobCondition{Type: cond, Status: corev1.ConditionTrue})
	if err := cl.Status().Update(context.Background(), &job); err != nil {
		t.Fatal(err)
	}
}

// The run's principal holds exactly the bucket's info and update and its own
// inbox, and expires at the end of the run's window.
func TestTheCapRaisePrincipalHoldsOnlyTheBucketsInfoAndUpdate(t *testing.T) {
	agent := a2aTestAgent()
	run := capRaiseAttempt{RunID: "20261210-120000", At: capRaiseTestNow, TargetSeconds: 864000}
	id := capRaiseIdentity(agent, run)
	if want := []string{"$JS.API.STREAM.INFO.KV_cap", "$JS.API.STREAM.UPDATE.KV_cap"}; !slices.Equal(id.publish, want) {
		t.Errorf("publish %q, want %q", id.publish, want)
	}
	if want := []string{"_INBOX.cap-raise-20261210-120000.>"}; !slices.Equal(id.subscribe, want) {
		t.Errorf("subscribe %q, want %q", id.subscribe, want)
	}
	if id.denyPublish != nil || id.denySubscribe != nil || id.narrowing != "" {
		t.Errorf("unexpected deny or narrowing: %+v", id)
	}
	if id.notAfter == nil || !id.notAfter.Equal(capRaiseTestNow.Add(capRaiseWindow)) {
		t.Errorf("notAfter %v, want %v", id.notAfter, capRaiseTestNow.Add(capRaiseWindow))
	}
	if id.account != a2aAccountControl || id.auth != a2aAuthCallout {
		t.Errorf("account %q auth %v", id.account, id.auth)
	}
	if want := a2aServiceAccountName(agent.Namespace, capRaiseWorkloadName(agent, run.RunID)); id.serviceAccount != want {
		t.Errorf("service account %q, want %q", id.serviceAccount, want)
	}
	// It renders into the map, which the map's own validation accepts.
	if _, _, err := buildA2AAuthMapConfigMapsHeld(agent, nil, nil, nil, []a2aIdentity{id}); err != nil {
		t.Fatalf("the map refused the raise principal: %v", err)
	}
}

// The whole run: the poll opens it, the map carries the principal, the
// reconcile creates the ServiceAccount and Job, and once the Job completes
// the run closes, both are deleted, and the map carries nothing.
func TestACapRaiseRunOpensRunsAndCleansUp(t *testing.T) {
	for _, outcome := range []batchv1.JobConditionType{batchv1.JobComplete, batchv1.JobFailed} {
		t.Run(string(outcome), func(t *testing.T) {
			r, cl, agent := capRaiseRig(t)
			ctx := context.Background()
			if ids := r.capRaiseIdentities(ctx, agent, capRaiseTestNow); ids != nil {
				t.Fatalf("a principal with no run: %+v", ids)
			}
			if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
				t.Fatal(err)
			}
			now := capRaiseTestNow.Add(time.Second)
			ids := r.capRaiseIdentities(ctx, agent, now)
			if len(ids) != 1 || ids[0].user != "cap-raise-20261210-120000" {
				t.Fatalf("principals for an open run: %+v", ids)
			}
			if d := r.reconcileA2ACapRaise(ctx, agent, now, true); d != capRaiseRecheck {
				t.Errorf("requeue %v while the run is open, want %v", d, capRaiseRecheck)
			}
			jobs, sas := capRaiseJobs(t, cl), capRaiseSAs(t, cl)
			if len(jobs) != 1 || len(sas) != 1 || jobs[0].Name != sas[0].Name || !metav1.IsControlledBy(&jobs[0], agent) || !metav1.IsControlledBy(&sas[0], agent) {
				t.Fatalf("jobs %d, service accounts %d, want one each, owned, same name", len(jobs), len(sas))
			}
			job := jobs[0]
			if got := job.Spec.Template.Spec.ServiceAccountName; got != sas[0].Name {
				t.Errorf("the Job runs as %q, want %q", got, sas[0].Name)
			}
			if job.Spec.ActiveDeadlineSeconds == nil || time.Duration(*job.Spec.ActiveDeadlineSeconds)*time.Second >= capRaiseWindow {
				t.Errorf("the Job's deadline %v is not inside the run's window", job.Spec.ActiveDeadlineSeconds)
			}
			if job.Spec.TTLSecondsAfterFinished == nil {
				t.Error("the Job has no TTL, so one an older operator doesn't close stays")
			}
			cmd := strings.Join(job.Spec.Template.Spec.Containers[0].Command, " ")
			if !strings.Contains(cmd, "cap-raise") || !strings.Contains(cmd, "--max-age-seconds 864000") || !strings.Contains(cmd, "--user cap-raise-20261210-120000") {
				t.Errorf("command %q", cmd)
			}

			setCapRaiseJobStatus(t, cl, outcome)
			if d := r.reconcileA2ACapRaise(ctx, agent, now.Add(time.Minute), true); d != 0 {
				t.Errorf("requeue %v after the Job finished, want 0", d)
			}
			if jobs, sas := capRaiseJobs(t, cl), capRaiseSAs(t, cl); len(jobs) != 0 || len(sas) != 0 {
				t.Errorf("after the run: %d Jobs, %d ServiceAccounts, want none", len(jobs), len(sas))
			}
			rec := capRaiseRecordOf(t, r, agent)
			want := map[batchv1.JobConditionType]string{batchv1.JobComplete: capRaiseOutcomeComplete, batchv1.JobFailed: capRaiseOutcomeFailed}[outcome]
			if rec.open() != nil || rec.Attempts[0].Outcome != want {
				t.Errorf("record %+v, want the run closed %s", rec, want)
			}
			if ids := r.capRaiseIdentities(ctx, agent, now.Add(time.Minute)); ids != nil {
				t.Errorf("a principal after the run closed: %+v", ids)
			}
		})
	}
}

// A run whose window ends before its Job finishes closes as expired, and
// the principal is gone at the window's end whatever the record says.
func TestACapRaiseRunPastItsWindowCloses(t *testing.T) {
	r, cl, agent := capRaiseRig(t)
	ctx := context.Background()
	if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
		t.Fatal(err)
	}
	r.reconcileA2ACapRaise(ctx, agent, capRaiseTestNow.Add(time.Second), true)
	end := capRaiseTestNow.Add(capRaiseWindow)
	if ids := r.capRaiseIdentities(ctx, agent, end); ids != nil {
		t.Errorf("a principal at the window's end: %+v", ids)
	}
	if d := r.reconcileA2ACapRaise(ctx, agent, end, true); d != 0 {
		t.Errorf("requeue %v, want 0", d)
	}
	if jobs, sas := capRaiseJobs(t, cl), capRaiseSAs(t, cl); len(jobs) != 0 || len(sas) != 0 {
		t.Errorf("after the window: %d Jobs, %d ServiceAccounts, want none", len(jobs), len(sas))
	}
	if rec := capRaiseRecordOf(t, r, agent); rec.Attempts[0].Outcome != capRaiseOutcomeExpired {
		t.Errorf("record %+v, want expired", rec)
	}
}

// A run opens at most once an hour and three times a day, and never while
// one is open.
func TestCapRaiseRunsAreRateLimited(t *testing.T) {
	r, _, agent := capRaiseRig(t)
	ctx := context.Background()
	open := func(at time.Time) int {
		t.Helper()
		if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, at); err != nil {
			t.Fatal(err)
		}
		return len(capRaiseRecordOf(t, r, agent).Attempts)
	}
	closeOpen := func(at time.Time) {
		t.Helper()
		r.reconcileA2ACapRaise(ctx, agent, at.Add(capRaiseWindow), true)
	}
	if n := open(capRaiseTestNow); n != 1 {
		t.Fatalf("%d runs, want 1", n)
	}
	if n := open(capRaiseTestNow.Add(2 * time.Hour)); n != 1 {
		t.Errorf("a second run opened while the first was open: %d", n)
	}
	closeOpen(capRaiseTestNow)
	if n := open(capRaiseTestNow.Add(30 * time.Minute)); n != 1 {
		t.Errorf("a run opened inside the hour: %d", n)
	}
	for i, at := range []time.Time{capRaiseTestNow.Add(time.Hour), capRaiseTestNow.Add(2 * time.Hour)} {
		if n := open(at); n != i+2 {
			t.Fatalf("run %d: %d runs", i+2, n)
		}
		closeOpen(at)
	}
	if n := open(capRaiseTestNow.Add(5 * time.Hour)); n != 3 {
		t.Errorf("a fourth run opened inside the day: %d", n)
	}
	// A day after the second run: the third (23 hours old) is kept, the
	// older two are dropped, and a new one opens.
	if n := open(capRaiseTestNow.Add(25 * time.Hour)); n != 2 {
		t.Errorf("after a day: %d runs in the record, want the last day's one plus the new one", n)
	}
}

// Only the run record the operator writes opens a principal. An annotation
// on the PlatformAgent, a ServiceAccount or Job made by hand under the
// run's name, a ConfigMap under the record's name with the wrong labels, no
// owner or another agent's UID, and a record whose run starts in the future
// or carries a run ID the operator doesn't write: none renders one.
func TestOnlyTheOperatorsRunRecordOpensACapRaisePrincipal(t *testing.T) {
	ctx := context.Background()
	runID := capRaiseTestNow.Format(capRaiseRunIDLayout)
	record := func(uid types.UID, a capRaiseAttempt) string {
		raw, _ := json.Marshal(capRaiseRecord{AgentUID: uid, Attempts: []capRaiseAttempt{a}})
		return string(raw)
	}
	good := capRaiseAttempt{RunID: runID, At: capRaiseTestNow, TargetSeconds: 864000}
	agentOf := func() *agentv1alpha1.PlatformAgent {
		a := a2aTestAgent()
		a.UID = types.UID("agent-uid")
		return a
	}
	cm := func(mutate func(*corev1.ConfigMap)) *corev1.ConfigMap {
		agent := agentOf()
		c := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
			Name: capRaiseRecordName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, capRaiseComponent),
		}, Data: map[string]string{capRaiseRecordKey: record(agent.UID, good)}}
		if err := ctrl.SetControllerReference(agent, c, setupScheme()); err != nil {
			t.Fatal(err)
		}
		mutate(c)
		return c
	}
	sa := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: capRaiseWorkloadName(agentOf(), runID), Namespace: agentOf().Namespace, Labels: a2aLabels(agentOf(), capRaiseComponent)}}
	job := buildCapRaiseJob(agentOf(), good)

	// The control: the operator's own record renders the principal.
	r, _, agent := capRaiseRig(t, cm(func(*corev1.ConfigMap) {}))
	if ids := r.capRaiseIdentities(ctx, agent, capRaiseTestNow.Add(time.Second)); len(ids) != 1 {
		t.Fatalf("the operator's record rendered %d principals, want 1", len(ids))
	}

	for _, c := range []struct {
		name     string
		objs     []client.Object
		annotate bool
	}{
		{"an annotation on the agent", nil, true},
		{"a hand-made ServiceAccount and Job", []client.Object{sa, job}, false},
		{"wrong labels", []client.Object{cm(func(c *corev1.ConfigMap) { c.Labels[a2aComponentLabel] = "other" })}, false},
		{"no owner", []client.Object{cm(func(c *corev1.ConfigMap) { c.OwnerReferences = nil })}, false},
		{"no UID", []client.Object{cm(func(c *corev1.ConfigMap) { c.Data[capRaiseRecordKey] = record("", good) })}, false},
		{"another agent's UID", []client.Object{cm(func(c *corev1.ConfigMap) { c.Data[capRaiseRecordKey] = record("other-uid", good) })}, false},
		{"a run starting in the future", []client.Object{cm(func(c *corev1.ConfigMap) {
			a := good
			a.At = capRaiseTestNow.Add(time.Hour)
			c.Data[capRaiseRecordKey] = record("agent-uid", a)
		})}, false},
		{"a run ID the operator doesn't write", []client.Object{cm(func(c *corev1.ConfigMap) {
			a := good
			a.RunID = "x.>"
			c.Data[capRaiseRecordKey] = record("agent-uid", a)
		})}, false},
		{"unreadable", []client.Object{cm(func(c *corev1.ConfigMap) { c.Data[capRaiseRecordKey] = "{" })}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			r, cl, agent := capRaiseRig(t, c.objs...)
			if c.annotate {
				agent.Annotations = map[string]string{"kubeagents.x-k8s.io/a2a-cap-raise": record(agent.UID, good)}
				if err := cl.Update(ctx, agent); err != nil {
					t.Fatal(err)
				}
			}
			if ids := r.capRaiseIdentities(ctx, agent, capRaiseTestNow.Add(time.Second)); ids != nil {
				t.Errorf("rendered %+v", ids)
			}
		})
	}
}

// A ServiceAccount or Job a closed run left, as an older operator after a
// rollback leaves them, is deleted on the next pass. One this agent doesn't
// control is left alone.
func TestALeftoverCapRaiseWorkloadIsRemoved(t *testing.T) {
	agent := a2aTestAgent()
	agent.UID = types.UID("agent-uid")
	left := capRaiseAttempt{RunID: "20261209-120000", At: capRaiseTestNow.Add(-24 * time.Hour), TargetSeconds: 864000}
	job := buildCapRaiseJob(agent, left)
	sa := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: job.Name, Namespace: agent.Namespace, Labels: a2aLabels(agent, capRaiseComponent)}}
	for _, obj := range []client.Object{job, sa} {
		if err := ctrl.SetControllerReference(agent, obj, setupScheme()); err != nil {
			t.Fatal(err)
		}
	}
	foreign := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: "someone-elses", Namespace: agent.Namespace, Labels: a2aLabels(agent, capRaiseComponent)}}
	r, cl, live := capRaiseRig(t, job, sa, foreign)
	if d := r.reconcileA2ACapRaise(context.Background(), live, capRaiseTestNow, true); d != 0 {
		t.Errorf("requeue %v with no run open, want 0", d)
	}
	if jobs := capRaiseJobs(t, cl); len(jobs) != 0 {
		t.Errorf("%d leftover Jobs, want none", len(jobs))
	}
	if sas := capRaiseSAs(t, cl); len(sas) != 1 || sas[0].Name != "someone-elses" {
		t.Errorf("service accounts %v, want only the foreign one", sas)
	}
}

// A ServiceAccount under the run's name that this agent doesn't control is
// never used: the run closes without a Job.
func TestAForeignServiceAccountClosesTheCapRaiseRun(t *testing.T) {
	agent := a2aTestAgent()
	foreign := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: capRaiseWorkloadName(agent, capRaiseTestNow.Format(capRaiseRunIDLayout)), Namespace: agent.Namespace}}
	r, cl, live := capRaiseRig(t, foreign)
	ctx := context.Background()
	if err := r.openCapRaise(ctx, live, capRaiseTestTarget, capRaiseTestNow); err != nil {
		t.Fatal(err)
	}
	r.reconcileA2ACapRaise(ctx, live, capRaiseTestNow.Add(time.Second), true)
	if jobs := capRaiseJobs(t, cl); len(jobs) != 0 {
		t.Errorf("%d Jobs on a foreign ServiceAccount, want none", len(jobs))
	}
	if rec := capRaiseRecordOf(t, r, live); rec.Attempts[0].Outcome != capRaiseOutcomeForeign {
		t.Errorf("record %+v, want closed foreign", rec)
	}
}

func TestCapRaiseWorkloadNameFitsALabel(t *testing.T) {
	agent := a2aTestAgent()
	agent.Name = strings.Repeat("a", 60)
	if got := capRaiseWorkloadName(agent, "20261210-120000"); len(got) > maxLabelValueLength || strings.HasSuffix(got, "-") {
		t.Errorf("name %q (%d)", got, len(got))
	}
	if got := capRaiseWorkloadName(a2aTestAgent(), "20261210-120000"); got != "test-agent-cap-raise-20261210-120000" {
		t.Errorf("short name %q", got)
	}
}

// The bus poll opens a run when the bucket's max age is under the bound, and
// none when it is at or past it.
func TestTheBusPollOpensACapRaiseUnderTheBound(t *testing.T) {
	for _, c := range []struct {
		name string
		age  time.Duration
		want bool
	}{
		{"no age", 0, true},
		{"shorter", a2aCapBucketMinAge - time.Hour, true},
		{"at the bound", a2aCapBucketMinAge, false},
		{"longer", 2 * a2aCapBucketMinAge, false},
		{"no age, without the exporter", 0, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			if strings.Contains(c.name, "without the exporter") {
				t.Setenv(a2aNATSImageEnvVar, "example.test/nats:1")
				t.Setenv(a2aNATSExporterImageEnvVar, "")
			}
			agent := busStreamsAgent(1)
			rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
			reads := 0
			rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
				reads++
				return map[string]a2aBusStream{a2aTasksStream: {}, "KV_" + a2aCapBucket: {MaxAge: c.age}}, nil
			}
			rig.serve(1, a2aProvisionedStreams...)
			rig.source.bodies[busStreamsAddr(0)] += "jetstream_stream_total_bytes{stream_name=\"KV_cap\"} 1048576\njetstream_stream_limit_bytes{stream_name=\"KV_cap\"} 104857600\n"
			rig.poll()
			if reads != 1 {
				t.Errorf("one poll read the bus's stream report %d times, want once for the raise and the fill together", reads)
			}
			rec, _, ok, err := rig.poller.r.readCapRaiseRecord(context.Background(), rig.agent())
			if err != nil {
				t.Fatal(err)
			}
			if got := ok && rec.open() != nil; got != c.want {
				t.Fatalf("run opened %v, want %v (record %+v)", got, c.want, rec)
			}
			if c.want && rec.open().TargetSeconds != int64(a2aCapBucketMinAge/time.Second) {
				t.Errorf("target %d, want the bound", rec.open().TargetSeconds)
			}
		})
	}
}

// The highest bound the operator can render, which the raise accepts as its
// ceiling (busmigrate.CapRaiseMaxAge): a submit stream held to the
// dispatcher's year, the CRD's ceiling on the task deadline cap, and the
// longest queue timeout. The floor is the operator's floor.
func TestTheCapRaisesBoundsAreTheOperatorsBounds(t *testing.T) {
	agent := a2aTestAgent()
	agent.Status.ProfileSubmitMaxAgeSeconds = ptr.To(int64(0))
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(21600)}}}
	got, _ := a2aCapBucketAge(agent, []agentv1alpha1.AgentProfile{capTestProfile("huge", 1<<31-1)})
	if got != busmigrate.CapRaiseMaxAge {
		t.Errorf("the highest bound is %s, the raise's ceiling %s", got, busmigrate.CapRaiseMaxAge)
	}
	if a2aCapBucketMinAge != busmigrate.CapRaiseMinAge {
		t.Errorf("the floor is %s, the raise's %s", a2aCapBucketMinAge, busmigrate.CapRaiseMinAge)
	}
}

// A run whose window has less left than the Job's deadline creates no Job:
// it closes, so no Job outlives its credential.
func TestALateCapRaiseRunCreatesNoJob(t *testing.T) {
	r, cl, agent := capRaiseRig(t)
	ctx := context.Background()
	if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
		t.Fatal(err)
	}
	late := capRaiseTestNow.Add(capRaiseWindow - capRaiseJobDeadline + time.Second)
	r.reconcileA2ACapRaise(ctx, agent, late, true)
	if jobs := capRaiseJobs(t, cl); len(jobs) != 0 {
		t.Errorf("%d Jobs created %s before the window's end, want none", len(jobs), capRaiseJobDeadline-time.Second)
	}
	if rec := capRaiseRecordOf(t, r, agent); rec.Attempts[0].Outcome != capRaiseOutcomeExpired {
		t.Errorf("record %+v, want closed expired", rec)
	}
}

// Unset, the override leaves the Job on the compact's image; set, it names
// the Job's image.
func TestTheCapRaiseImageOverride(t *testing.T) {
	t.Setenv(capRaiseImageEnvVar, "")
	if got, want := capRaiseImage(), a2aKVCompactImage(); got != want {
		t.Errorf("unset: %q, want the compact's %q", got, want)
	}
	t.Setenv(capRaiseImageEnvVar, "registry.example/k8s-operator:dev")
	job := buildCapRaiseJob(a2aTestAgent(), capRaiseAttempt{RunID: "20261210-120000", TargetSeconds: 604800})
	if got := job.Spec.Template.Spec.Containers[0].Image; got != "registry.example/k8s-operator:dev" {
		t.Errorf("set: the Job runs %q", got)
	}
}

// A pass that may not start the run's Job (the provision Job isn't complete,
// or a bus migration holds it) still drives the run: one with no Job yet
// closes as held, and one whose Job exists is closed when it finishes and its
// workloads removed.
func TestACapRaiseRunIsDrivenWhileItsJobMayNotStart(t *testing.T) {
	t.Run("no Job yet", func(t *testing.T) {
		r, cl, agent := capRaiseRig(t)
		ctx := context.Background()
		if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
			t.Fatal(err)
		}
		now := capRaiseTestNow.Add(time.Second)
		if d := r.reconcileA2ACapRaise(ctx, agent, now, false); d != 0 {
			t.Errorf("requeue %v, want 0", d)
		}
		if jobs, sas := capRaiseJobs(t, cl), capRaiseSAs(t, cl); len(jobs) != 0 || len(sas) != 0 {
			t.Errorf("%d Jobs, %d ServiceAccounts, want none", len(jobs), len(sas))
		}
		if rec := capRaiseRecordOf(t, r, agent); rec.open() != nil || rec.Attempts[0].Outcome != capRaiseOutcomeHeld {
			t.Errorf("record %+v, want the run closed held", rec)
		}
		if ids := r.capRaiseIdentities(ctx, agent, now); ids != nil {
			t.Errorf("a principal after the run closed held: %+v", ids)
		}
	})
	t.Run("Job running", func(t *testing.T) {
		r, cl, agent := capRaiseRig(t)
		ctx := context.Background()
		if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
			t.Fatal(err)
		}
		now := capRaiseTestNow.Add(time.Second)
		r.reconcileA2ACapRaise(ctx, agent, now, true)
		if d := r.reconcileA2ACapRaise(ctx, agent, now.Add(time.Second), false); d != capRaiseRecheck {
			t.Errorf("requeue %v while its Job runs, want %v", d, capRaiseRecheck)
		}
		if jobs := capRaiseJobs(t, cl); len(jobs) != 1 {
			t.Fatalf("%d Jobs while it runs, want 1", len(jobs))
		}
		setCapRaiseJobStatus(t, cl, batchv1.JobComplete)
		if d := r.reconcileA2ACapRaise(ctx, agent, now.Add(time.Minute), false); d != 0 {
			t.Errorf("requeue %v after its Job finished, want 0", d)
		}
		if jobs, sas := capRaiseJobs(t, cl), capRaiseSAs(t, cl); len(jobs) != 0 || len(sas) != 0 {
			t.Errorf("after the run: %d Jobs, %d ServiceAccounts, want none", len(jobs), len(sas))
		}
		if rec := capRaiseRecordOf(t, r, agent); rec.open() != nil || rec.Attempts[0].Outcome != capRaiseOutcomeComplete {
			t.Errorf("record %+v, want the run closed complete", rec)
		}
	})
}

// A bus migration that holds the provision Job serves no raise principal,
// even for an open, live run.
func TestABusMigrationServesNoCapRaisePrincipal(t *testing.T) {
	r, _, agent := capRaiseRig(t)
	ctx := context.Background()
	if err := r.openCapRaise(ctx, agent, capRaiseTestTarget, capRaiseTestNow); err != nil {
		t.Fatal(err)
	}
	now := capRaiseTestNow.Add(time.Second)
	if ids := r.capRaiseIdentities(ctx, agent, now); len(ids) != 1 {
		t.Fatalf("precondition: %d principals for an open run, want 1", len(ids))
	}
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{
		Leg: string(busMigrationShrink), RunID: "1-1", Phase: string(busMigrationPinning),
		Deadline: metav1.NewTime(now.Add(time.Hour)),
	}
	if !busMigrationHoldsProvision(agent) {
		t.Fatal("precondition: the migration does not hold provisioning")
	}
	if ids := r.capRaiseIdentities(ctx, agent, now); ids != nil {
		t.Errorf("a raise principal during a bus migration: %+v", ids)
	}
}

// The bus poll opens no run while the provision Job has failed: the
// reconcile wouldn't create its Job.
func TestTheBusPollOpensNoCapRaiseOnAFailedProvisionJob(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobFailed))
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{a2aTasksStream: {}, "KV_" + a2aCapBucket: {}}, nil
	}
	rig.serve(1, a2aProvisionedStreams...)
	rig.poll()
	rec, _, ok, err := rig.poller.r.readCapRaiseRecord(context.Background(), rig.agent())
	if err != nil {
		t.Fatal(err)
	}
	if ok && rec.open() != nil {
		t.Errorf("a run opened on a failed provision Job: %+v", rec)
	}
}
