/*
Copyright 2026.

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

	"github.com/prometheus/client_golang/prometheus/testutil"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A chat schedule's deliveries, end to end through a real API server: the
// AgentSchedule reconciler records two failed posts into the schedule's
// status (deliveryFailing survives the API server's schema, so the CRD
// carries it), the poller turns the PlatformAgent's ChatDeliveryHealthy False
// with one Warning, a fresh poller (an operator restart) keeps it False with
// no Event, and a posted run turns it True with one Normal. The gateway is
// the only fake: it hands out task ids and answers each run's delivery.
func TestChatDeliveryEndToEndEnvtest(t *testing.T) {
	ctx := context.Background()
	c, _ := startEnvtest(t)
	const ns = "chat-delivery-e2e"
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, c, agent)
	profile := testAgentProfile(ns, "fleet-audit", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	})
	mustCreate(ctx, t, c, &profile)
	sched := &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: "compliance-audit", Namespace: ns,
			Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
				Name: agent.Name, UID: agent.UID, Controller: ptr.To(true),
			}},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   "0 * * * *",
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: profile.Name},
			Prompt:     "Run the compliance audit.",
			Delivery:   agentv1alpha1.AgentScheduleDelivery{Mode: "chat"},
		},
	}
	mustCreate(ctx, t, c, sched)
	key := client.ObjectKeyFromObject(sched)

	gw := &fakeScheduleGateway{}
	tracker := &fakeScheduleTracker{state: ScheduleTaskState{Found: true}}
	var clock time.Time
	policy, binding := shippedCreatorPolicy(t)
	r := &AgentScheduleReconciler{Client: c, Scheme: c.Scheme(), Submitter: gw, Tracker: tracker,
		Stopper: &fakeScheduleStopper{result: triggerStopStopped}, Now: func() time.Time { return clock },
		BuiltinNames:           func(*agentv1alpha1.PlatformAgent) []string { return []string{sched.Name} },
		CreatorPolicySignalled: func() bool { return true },
		OperatorUsername:       func(context.Context) (string, error) { return testOperatorUsername, nil },
		APIReader:              fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(policy, binding, testRunners(ns)).Build(),
	}
	reconcileAt := func(when time.Time) {
		t.Helper()
		clock = when
		if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
			t.Fatalf("Reconcile at %s: %v", when.Format(time.RFC3339), err)
		}
	}
	// One run: its slot fires it, and a later pass settles it with the
	// gateway's answer for its report.
	base := time.Now().UTC().Truncate(time.Hour).Add(time.Hour)
	run := func(hour int, delivery, reason string) {
		t.Helper()
		slot := base.Add(time.Duration(hour) * time.Hour)
		tracker.state = ScheduleTaskState{Found: true}
		reconcileAt(slot.Add(time.Minute))
		tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded,
			CompletedAt: slot.Add(10 * time.Minute), Delivery: delivery, DeliveryReason: reason}
		reconcileAt(slot.Add(11 * time.Minute))
		reconcileAt(slot.Add(12 * time.Minute))
	}
	stored := func() *agentv1alpha1.AgentSchedule {
		t.Helper()
		var s agentv1alpha1.AgentSchedule
		if err := c.Get(ctx, key, &s); err != nil {
			t.Fatal(err)
		}
		return &s
	}

	recorder := record.NewFakeRecorder(16)
	newPoller := func() *ChatDeliveryPoller {
		p := NewChatDeliveryPoller(&PlatformAgentReconciler{Client: c, APIReader: c, Scheme: c.Scheme(), Recorder: recorder})
		p.ScheduleReconcilerRegistered()
		return p
	}
	condition := func() *metav1.Condition {
		t.Helper()
		var pa agentv1alpha1.PlatformAgent
		if err := c.Get(ctx, client.ObjectKeyFromObject(agent), &pa); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(pa.Status.Conditions, chatDeliveryConditionType)
	}
	events := func() []string {
		var out []string
		for {
			select {
			case e := <-recorder.Events:
				out = append(out, e)
			default:
				return out
			}
		}
	}
	counted := func(delivery, reason string) float64 {
		return testutil.ToFloat64(agentScheduleDeliveriesTotal.WithLabelValues(sched.Name, delivery, reason))
	}
	failedBefore := counted(agentv1alpha1.AgentScheduleReportPostFailed, "channel_refused")
	postedBefore := counted(agentv1alpha1.AgentScheduleReportPosted, "")

	// Two failed posts in a row.
	run(0, agentv1alpha1.AgentScheduleReportPostFailed, "channel_refused")
	run(1, agentv1alpha1.AgentScheduleReportPostFailed, "channel_refused")
	if s := stored(); !s.Status.DeliveryFailing || s.Status.DeliveryFailingReason != "channel_refused" {
		t.Fatalf("after two failed posts the stored status reads deliveryFailing=%v reason=%q", s.Status.DeliveryFailing, s.Status.DeliveryFailingReason)
	}
	if got := counted(agentv1alpha1.AgentScheduleReportPostFailed, "channel_refused") - failedBefore; got != 2 {
		t.Fatalf("post_failed counted %v times, want 2", got)
	}
	poller := newPoller()
	poller.pollOnce(ctx)
	if c := condition(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != chatDeliveryReasonNotDelivered ||
		!strings.Contains(c.Message, "compliance-audit (channel_refused)") {
		t.Fatalf("after two failed posts the condition is %+v", c)
	}
	if ev := events(); len(ev) != 1 || !strings.HasPrefix(ev[0], corev1.EventTypeWarning+" "+chatDeliveryReasonNotDelivered) {
		t.Fatalf("want one Warning, got %v", ev)
	}

	// An operator restart: a new poller reads the stored status.
	poller = newPoller()
	poller.pollOnce(ctx)
	if c := condition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("after a restart the condition is %+v", c)
	}
	if ev := events(); len(ev) != 0 {
		t.Fatalf("a restart sent events: %v", ev)
	}

	// A posted run recovers it.
	run(2, agentv1alpha1.AgentScheduleReportPosted, "")
	if s := stored(); s.Status.DeliveryFailing || s.Status.DeliveryFailingReason != "" {
		t.Fatalf("after a post the stored status reads deliveryFailing=%v reason=%q", s.Status.DeliveryFailing, s.Status.DeliveryFailingReason)
	}
	if got := counted(agentv1alpha1.AgentScheduleReportPosted, "") - postedBefore; got != 1 {
		t.Fatalf("posted counted %v times, want 1", got)
	}
	poller.pollOnce(ctx)
	if c := condition(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != chatDeliveryReasonDelivered {
		t.Fatalf("after a post the condition is %+v", c)
	}
	if ev := events(); len(ev) != 1 || !strings.HasPrefix(ev[0], corev1.EventTypeNormal+" "+chatDeliveryReasonDelivered) {
		t.Fatalf("want one Normal, got %v", ev)
	}
}
