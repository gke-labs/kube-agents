package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The running-bus meta-group check (#7907): the bus-stream poller reads each
// server's view of the JetStream meta group on a provisioned multi-server
// bus, and A2ABusServersCurrent names a server the agreed leader hasn't
// listed as current for busMetaOutsideAfter.

// metaViews is a three-server bus whose leader is nats-1 and whose leader
// lists every pod in current as current.
func metaViews(current ...string) []a2aBusServerView {
	leader := "test-agent-a2a-nats-1"
	var peers []a2aBusMetaPeer
	for _, pod := range []string{"test-agent-a2a-nats-0", "test-agent-a2a-nats-2"} {
		peers = append(peers, a2aBusMetaPeer{Name: pod, Current: containsString(current, pod)})
	}
	return []a2aBusServerView{
		{Pod: "test-agent-a2a-nats-0", Leader: leader, ClusterSize: 3},
		{Pod: leader, Leader: leader, ClusterSize: 3, Replicas: peers},
		{Pod: "test-agent-a2a-nats-2", Leader: leader, ClusterSize: 3},
	}
}

func containsString(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}

func newBusMetaRig(t *testing.T, replicas int) *busStreamsRig {
	t.Helper()
	agent := busStreamsAgent(replicas)
	rig := newBusStreamsRig(t, replicas, busStreamsJob(agent, busStreamsTestNow.Add(-30*time.Minute), batchv1.JobComplete))
	rig.serve(replicas, a2aProvisionedStreams...)
	return rig
}

func (rig *busStreamsRig) views(v []a2aBusServerView) {
	rig.poller.r.busServerViews = func(context.Context, *agentv1alpha1.PlatformAgent, *appsv1.StatefulSet) ([]a2aBusServerView, error) {
		return v, nil
	}
}

func (rig *busStreamsRig) metaCondition() *metav1.Condition {
	return meta.FindStatusCondition(rig.agent().Status.Conditions, busMetaCurrentConditionType)
}

func TestAFormedMetaGroupReadsAllCurrent(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0", "test-agent-a2a-nats-2"))
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != busMetaReasonAllCurrent {
		t.Fatalf("condition = %+v, want True/%s", c, busMetaReasonAllCurrent)
	}
}

// A server outside is named only once it has been outside busMetaOutsideAfter:
// the first poll that sees it starts the clock, a later one at least that long
// after reports it, with the command that restarts it.
func TestAServerOutsideAProvisionedBusIsNamedAfterTheFloor(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	if c := rig.metaCondition(); c != nil && c.Status == metav1.ConditionFalse {
		t.Fatalf("named on the first sighting: %+v", c)
	}
	rig.poll() // busStreamsPollInterval later, which is busMetaOutsideAfter
	c := rig.metaCondition()
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != busMetaReasonServerOutside {
		t.Fatalf("condition = %+v, want False/%s", c, busMetaReasonServerOutside)
	}
	// The operator's repair runs for one stray, and its outcome is the next
	// step: this rig serves no stream reports, so the repair is held, and
	// the message names why rather than giving a delete command.
	for _, want := range []string{"test-agent-a2a-nats-2", "test-agent-a2a-nats-1", a2aBusRepairGuardUnreadable} {
		if !strings.Contains(c.Message, want) {
			t.Errorf("message lacks %q: %s", want, c.Message)
		}
	}
}

func TestAServerBackClearsIt(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	rig.views(metaViews("test-agent-a2a-nats-0", "test-agent-a2a-nats-2"))
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("condition = %+v after the server came back, want True", c)
	}
	// And it starts again from nothing: a new drop waits out the floor.
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	if c := rig.metaCondition(); c.Status != metav1.ConditionTrue {
		t.Fatalf("a fresh drop was named on its first sighting: %+v", c)
	}
}

// A roll judges nothing and restarts the clock (a provision Job held or
// running doesn't: TestAServerOutsideIsNamedWhileTheProvisionJobIsHeld):
// a server rejoining after its own restart is not outside.
func TestARollRestartsTheOutsideClock(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		t.Fatal(err)
	}
	sts.Status.ReadyReplicas = 2
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.poll()
	sts.Status.ReadyReplicas = 3
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.poll()
	if c := rig.metaCondition(); c != nil && c.Status == metav1.ConditionFalse {
		t.Fatalf("named across a roll on the first sighting after it: %+v", c)
	}
}

// Unreadable or down servers say nothing about the meta group: the condition
// stays as it was and the clock doesn't run on them.
func TestAnUnknownOrDownVerdictLeavesTheCondition(t *testing.T) {
	for name, views := range map[string][]a2aBusServerView{
		"unreadable": {{Pod: "test-agent-a2a-nats-0", Err: errString("refused")}, metaViews()[1], metaViews()[2]},
		"down":       {{Pod: "test-agent-a2a-nats-0", Down: true}, metaViews()[1], metaViews()[2]},
	} {
		t.Run(name, func(t *testing.T) {
			rig := newBusMetaRig(t, 3)
			rig.views(metaViews("test-agent-a2a-nats-0", "test-agent-a2a-nats-2"))
			rig.poll()
			rig.views(views)
			rig.poll()
			rig.poll()
			if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionTrue {
				t.Fatalf("condition = %+v, want the earlier True left alone", c)
			}
		})
	}
}

// A one-server bus reports no meta leader, which on a bigger bus would read
// as every server outside; it has no meta group to judge.
func TestASingleServerBusHasNoMetaCondition(t *testing.T) {
	rig := newBusMetaRig(t, 1)
	rig.views([]a2aBusServerView{{Pod: "test-agent-a2a-nats-0"}})
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Fatalf("condition on a one-server bus: %+v", c)
	}
}

type errString string

func (e errString) Error() string { return string(e) }

// markA2AWorkloadsReady marks every rendered Deployment and StatefulSet ready,
// so updateStatusReady reaches Ready=True before the Degraded chain.
func markA2AWorkloadsReady(t *testing.T, r *PlatformAgentReconciler, ns string) {
	t.Helper()
	ctx := context.Background()
	var deps appsv1.DeploymentList
	if err := r.List(ctx, &deps, client.InNamespace(ns)); err != nil {
		t.Fatal(err)
	}
	for i := range deps.Items {
		d := &deps.Items[i]
		want := int32(1)
		if d.Spec.Replicas != nil && *d.Spec.Replicas > want {
			want = *d.Spec.Replicas
		}
		d.Status.Replicas, d.Status.ReadyReplicas, d.Status.AvailableReplicas = want, want, want
		if err := r.Status().Update(ctx, d); err != nil {
			t.Fatal(err)
		}
	}
	var stss appsv1.StatefulSetList
	if err := r.List(ctx, &stss, client.InNamespace(ns)); err != nil {
		t.Fatal(err)
	}
	for i := range stss.Items {
		s := &stss.Items[i]
		want := int32(1)
		if s.Spec.Replicas != nil && *s.Spec.Replicas > want {
			want = *s.Spec.Replicas
		}
		s.Status.Replicas, s.Status.ReadyReplicas = want, want
		if err := r.Status().Update(ctx, s); err != nil {
			t.Fatal(err)
		}
	}
}

// A server outside the meta group is lost redundancy, not lost function:
// Degraded names it and Ready stays as the workloads say. It ranks above the
// spec's resource refusals and below every reason that reports lost function.
func TestABusServerOutsideSetsDegradedWhileKeepingReadyTrue(t *testing.T) {
	r, stored, state := settledA2AInstall(t)
	ctx := context.Background()
	markA2AWorkloadsReady(t, r, stored.Namespace)
	const outsideMsg = "test-agent-a2a-nats-2 has been outside the JetStream meta group led by test-agent-a2a-nats-1 since 2026-12-02T00:00:00Z."
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside, Message: outsideMsg,
	})
	phase, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state)
	if err != nil {
		t.Fatal(err)
	}
	if phase != readyPhase {
		t.Fatalf("phase = %q, want %q: a server outside doesn't drop Ready", phase, readyPhase)
	}
	if ready := meta.FindStatusCondition(stored.Status.Conditions, readyConditionType); ready == nil || ready.Status != metav1.ConditionTrue {
		t.Fatalf("Ready = %+v, want True", ready)
	}
	d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType)
	if d == nil || d.Status != metav1.ConditionTrue || d.Reason != conditionReasonA2ABusServerOutsideMetaGroup || d.Message != outsideMsg {
		t.Fatalf("Degraded = %+v, want True/%s with the condition's message", d, conditionReasonA2ABusServerOutsideMetaGroup)
	}

	// Above a spec resource refusal.
	stored.Spec.Deployment = &agentv1alpha1.DeploymentSpec{CredentialProxy: &agentv1alpha1.CredentialProxySpec{
		Resources: &corev1.ResourceRequirements{Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1Mi")}},
	}}
	if err := r.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonA2ABusServerOutsideMetaGroup {
		t.Fatalf("Degraded with a resource refusal = %+v, want %s to outrank it", d, conditionReasonA2ABusServerOutsideMetaGroup)
	}

	// Below a confirmed loss of the bus's streams.
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type: busStreamsPresentConditionType, Status: metav1.ConditionFalse, Reason: busStreamsReasonMissing, Message: "Missing from the A2A bus: TASKS.",
	})
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonA2ABusStreamsMissing {
		t.Fatalf("Degraded with missing streams = %+v, want %s to outrank %s", d, conditionReasonA2ABusStreamsMissing, conditionReasonA2ABusServerOutsideMetaGroup)
	}

	// The server back, and the rest cleared: Degraded falls to the resource
	// refusal.
	meta.RemoveStatusCondition(&stored.Status.Conditions, busStreamsPresentConditionType)
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonAllCurrent, Message: "all current",
	})
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason == conditionReasonA2ABusServerOutsideMetaGroup {
		t.Fatalf("Degraded after the server came back = %+v, want the resource refusal", d)
	}

	// Below a Slack connection failure, which is lost function.
	fresh := &agentv1alpha1.PlatformAgent{}
	if err := r.Get(ctx, client.ObjectKeyFromObject(stored), fresh); err != nil {
		t.Fatal(err)
	}
	fresh.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Slack: &agentv1alpha1.SlackSpec{Enabled: ptr.To(true)}}
	if err := r.Update(ctx, fresh); err != nil {
		t.Fatal(err)
	}
	meta.SetStatusCondition(&fresh.Status.Conditions, metav1.Condition{
		Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside, Message: outsideMsg,
	})
	meta.SetStatusCondition(&fresh.Status.Conditions, metav1.Condition{
		Type: slackConnectedConditionType, Status: metav1.ConditionFalse, Reason: slackConnectedReasonFailed,
		Message: slackConnectedFailedMessage, ObservedGeneration: fresh.Generation,
	})
	if _, _, err := r.updateStatusReady(ctx, fresh, "", otlpSourceNone, r.resolveNetpolProfile(ctx, fresh), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(fresh.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonSlackConnectionFailed {
		t.Fatalf("Degraded with Slack down = %+v, want %s to outrank %s", d, conditionReasonSlackConnectionFailed, conditionReasonA2ABusServerOutsideMetaGroup)
	}
}

func busMetaOutside() metav1.Condition {
	return metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside, Message: "nats-2 outside"}
}

// While parked, Degraded follows A2ABusServersCurrent as it follows the other
// poller conditions: the reason is set with the condition's message, gives way
// to a poller reason ranked above it, and goes once the server is back.
func TestAParkFollowsTheServerOutsideReason(t *testing.T) {
	agent := a2aTestAgent()
	meta.SetStatusCondition(&agent.Status.Conditions, busMetaOutside())
	edit, cond := parkBusStreamsDegraded(agent)
	if edit != busStreamsDegradedSet || cond.Reason != conditionReasonA2ABusServerOutsideMetaGroup || cond.Message != "nats-2 outside" {
		t.Fatalf("server outside: edit %d cond %+v, want set %s with its message", edit, cond, conditionReasonA2ABusServerOutsideMetaGroup)
	}
	applyParkBusStreamsDegraded(agent, edit, cond, metav1.Now())

	// Streams missing as well: the higher poller reason takes it.
	meta.SetStatusCondition(&agent.Status.Conditions, busStreamsPresent(metav1.ConditionFalse))
	if edit, cond := parkBusStreamsDegraded(agent); edit != busStreamsDegradedSet || cond.Reason != conditionReasonA2ABusStreamsMissing {
		t.Fatalf("streams missing too: edit %d cond %+v, want %s", edit, cond, conditionReasonA2ABusStreamsMissing)
	}

	// The server back, nothing else: its reason clears.
	meta.RemoveStatusCondition(&agent.Status.Conditions, busStreamsPresentConditionType)
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonAllCurrent})
	if edit, _ := parkBusStreamsDegraded(agent); edit != busStreamsDegradedClear {
		t.Errorf("server back: edit %d, want clear", edit)
	}
}

// A poller reason no longer active doesn't hold Degraded above a lower active
// one: a stale SlackConnectionFailed gives way to a server outside.
func TestAStalePollerReasonDoesNotBlockTheServerOutsideReason(t *testing.T) {
	agent := a2aTestAgent()
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: degradedConditionType, Status: metav1.ConditionTrue, Reason: conditionReasonSlackConnectionFailed, Message: "slack down"})
	meta.SetStatusCondition(&agent.Status.Conditions, busMetaOutside())
	if edit, cond := parkBusStreamsDegraded(agent); edit != busStreamsDegradedSet || cond.Reason != conditionReasonA2ABusServerOutsideMetaGroup {
		t.Fatalf("stale Slack reason: edit %d cond %+v, want set %s", edit, cond, conditionReasonA2ABusServerOutsideMetaGroup)
	}
	// A non-poller reason ranked above it stays.
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: degradedConditionType, Status: metav1.ConditionTrue, Reason: conditionReasonMinterPruningHeld, Message: "held"})
	if edit, _ := parkBusStreamsDegraded(agent); edit != busStreamsDegradedKeep {
		t.Errorf("under a minter hold: edit %d, want keep", edit)
	}
}

// The /jsz read goes to each server's monitor port, which the bus fence
// admits by the operator's identity, not through the exporter: a bus run
// without its exporter still gets the meta check.
func TestTheMetaCheckRunsWithoutTheExporter(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/nats:2.10.29")
	t.Setenv(a2aNATSExporterImageEnvVar, "")
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("condition = %+v without the exporter, want False", c)
	}
}

// Without its own identity the operator can't reach the monitor port, so it
// can't tell: a condition it wrote earlier is removed rather than left to hold
// Degraded on a stale verdict.
func TestTheMetaConditionGoesWhenTheOperatorCantRead(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("setup: condition = %+v, want False", c)
	}
	t.Setenv(operatorServiceAccountEnvVar, "")
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Fatalf("condition = %+v with no operator identity, want removed", c)
	}
}

// A poll that can't read a server pauses the clock rather than restarting it:
// a stuck server whose /jsz sometimes times out is still reported.
func TestAnUnreadablePollPausesTheClock(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.views([]a2aBusServerView{metaViews()[0], metaViews()[1], {Pod: "test-agent-a2a-nats-2", Err: errString("timeout")}})
	rig.poll()
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("condition = %+v, want False: the unreadable poll restarted the clock", c)
	}
}

// The named server back while another is newly outside: the condition stops
// naming the one that came back, and Degraded goes until the other has been
// out long enough.
func TestARejoinedServerIsNotStillNamed(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	rig.views(metaViews("test-agent-a2a-nats-2"))
	rig.poll()
	c := rig.metaCondition()
	if c == nil || c.Status == metav1.ConditionFalse || strings.Contains(c.Message, "test-agent-a2a-nats-2 has been outside") {
		t.Fatalf("condition = %+v, still naming the server that rejoined", c)
	}
}

// Polls land a little early or late in their tick: a server outside on two
// polls one interval apart is named even if the gap came out a second short.
func TestTheFloorAllowsAPollThatLandsEarly(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.now = rig.now.Add(-time.Second)
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("condition = %+v after a gap a second short of the floor, want False", c)
	}
}

// setReady sets the bus StatefulSet's ready count, as a roll does.
func (rig *busStreamsRig) setReady(n int32) {
	rig.t.Helper()
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		rig.t.Fatal(err)
	}
	sts.Status.ReadyReplicas = n
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		rig.t.Fatal(err)
	}
}

// The outside clock lives in the poller's memory, but a standing report is on
// the agent: an operator restart must not read a server still outside as back.
// The report keeps naming it, from when the report says it left.
func TestAStandingReportSurvivesAnOperatorRestart(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	firstSeen := rig.now
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("condition = %+v, want False before the restart", c)
	}
	rig.poller.streaks = map[types.UID]*busStreamStreak{} // a new operator process
	rig.poll()
	c := rig.metaCondition()
	if c == nil || c.Status != metav1.ConditionFalse || !strings.Contains(c.Message, "test-agent-a2a-nats-2") {
		t.Fatalf("condition = %+v after an operator restart, want False still naming test-agent-a2a-nats-2", c)
	}
	if want := firstSeen.UTC().Format(time.RFC3339); !strings.Contains(c.Message, want) {
		t.Errorf("message lost the time the server left (%s): %s", want, c.Message)
	}
}

// A poll that finds the bus unsettled restarts the clock, but a server a
// standing report names that is still outside once the bus settles stays
// named.
func TestAStandingReportSurvivesAnUnsettledPoll(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	rig.setReady(2)
	rig.poll()
	rig.setReady(3)
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse || !strings.Contains(c.Message, "test-agent-a2a-nats-2") {
		t.Fatalf("condition = %+v after an unsettled poll, want False still naming test-agent-a2a-nats-2", c)
	}
}

// More than one server outside under an agreed leader is not one stray to
// restart: deleting pods takes the streams' other copies away, so the
// message gives no delete command.
func TestTwoServersOutsideGetNoRestartAdvice(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews())
	rig.poll()
	rig.poll()
	c := rig.metaCondition()
	if c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("condition = %+v, want False", c)
	}
	for _, want := range []string{"test-agent-a2a-nats-0", "test-agent-a2a-nats-2", "leave the pods"} {
		if !strings.Contains(c.Message, want) {
			t.Errorf("message lacks %q: %s", want, c.Message)
		}
	}
	if strings.Contains(c.Message, "delete pod") {
		t.Errorf("message advises a delete with two servers out: %s", c.Message)
	}
}

// A roll whose new build re-creates the provision Job leaves the Job absent
// until the provision path sees the meta group formed, so a server stuck
// outside after that roll is exactly when the Job is held. The meta check
// doesn't depend on the Job, and judges a settled bus all the same; the
// stream check still waits for the Job (#7907, reproduced on a live
// re-baseline where nothing but A2ABusMetaGroup said so).
func TestAServerOutsideIsNamedWhileTheProvisionJobIsHeld(t *testing.T) {
	for name, jobs := range map[string]func() []client.Object{
		"absent (held, or not yet re-created)": func() []client.Object { return nil },
		"running": func() []client.Object {
			return []client.Object{busStreamsJob(busStreamsAgent(3), busStreamsTestNow.Add(-time.Minute), "")}
		},
	} {
		t.Run(name, func(t *testing.T) {
			rig := newBusStreamsRig(t, 3, jobs()...)
			// TASKS missing too, so a stream check that ran would turn
			// BusStreamsPresent False and re-run the Job.
			rig.serve(3, allStreamsBut("TASKS")...)
			rig.views(metaViews("test-agent-a2a-nats-0"))
			rig.poll()
			rig.poll()
			rig.poll()
			c := rig.metaCondition()
			if c == nil || c.Status != metav1.ConditionFalse || c.Reason != busMetaReasonServerOutside || !strings.Contains(c.Message, "test-agent-a2a-nats-2") {
				t.Fatalf("condition = %+v, want False/%s naming test-agent-a2a-nats-2 while the provision Job is %s", c, busMetaReasonServerOutside, name)
			}
			if s := rig.condition(); s != nil && s.Status == metav1.ConditionFalse {
				t.Errorf("BusStreamsPresent = %+v; the stream check must still wait for the provision Job", s)
			}
			if len(rig.deleted) != 0 {
				t.Errorf("deleted %v while the provision Job is %s; the stream check must still wait for it", rig.deleted, name)
			}
		})
	}
}

// An unsettled bus (a roll under way) is still not judged, Job or no Job.
func TestARollStillHoldsTheMetaCheckWithoutAJob(t *testing.T) {
	rig := newBusStreamsRig(t, 3)
	rig.serve(3, a2aProvisionedStreams...)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		t.Fatal(err)
	}
	sts.Status.ReadyReplicas = 2
	if err := rig.cl.Status().Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Fatalf("condition = %+v during a roll, want none", c)
	}
}

// A bus migration holds the provision Job uncreated for its whole run, and
// its streams are cleared or mid-restore meanwhile: the meta check waits for
// it as it did before, rather than name a server with advice meant for a
// serving bus.
func TestABusMigrationStillHoldsTheMetaCheck(t *testing.T) {
	rig := newBusStreamsRig(t, 3)
	agent := rig.agent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "1-3", Phase: string(busMigrationRestoring)}
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	if !busMigrationHoldsProvision(rig.agent()) {
		t.Fatal("setup: the migration doesn't hold provisioning")
	}
	rig.serve(3, a2aProvisionedStreams...)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Fatalf("condition = %+v during a bus migration, want none", c)
	}
}

// A bus migration holds the meta check while it runs, with the provision Job
// complete or not, and a report standing from before it can't be kept fresh
// meanwhile: it is removed with its outside record when the hold starts,
// rather than left False (and Degraded with it) for the length of a run that
// may wait for a person. The migration reports itself (A2ABusMigrating).
func TestABusMigrationRemovesAStandingMetaReport(t *testing.T) {
	rig := newBusMetaRig(t, 3) // a completed provision Job
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("setup: condition = %+v, want False", c)
	}
	if _, ok := rig.agent().Annotations[busMetaOutsideAnnotation]; !ok {
		t.Fatal("setup: no outside record")
	}
	agent := rig.agent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "1-3", Phase: string(busMigrationSnapshot)}
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Errorf("condition = %+v once a migration holds the check, want it removed", c)
	}
	if rec, ok := rig.agent().Annotations[busMetaOutsideAnnotation]; ok {
		t.Errorf("outside record %q kept once a migration holds the check", rec)
	}
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Errorf("condition = %+v written during the migration", c)
	}
}

// The removal doesn't wait for a settled bus: a migration's own steps leave
// the bus unsettled for stretches (a shrink changes the StatefulSet, and a
// Failed run can stop with a server never Ready), and a report kept False
// through them would hold Degraded for as long as the run waits for a person.
func TestABusMigrationRemovesAStandingMetaReportWhileTheBusIsUnsettled(t *testing.T) {
	rig := newBusMetaRig(t, 3)
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.poll()
	rig.poll()
	if c := rig.metaCondition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("setup: condition = %+v, want False", c)
	}
	rig.setReady(2)
	agent := rig.agent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationShrink), RunID: "3-1", Phase: string(busMigrationShrinking)}
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.poll()
	if c := rig.metaCondition(); c != nil {
		t.Errorf("condition = %+v kept while a migration holds the check on an unsettled bus, want it removed", c)
	}
	if rec, ok := rig.agent().Annotations[busMetaOutsideAnnotation]; ok {
		t.Errorf("outside record %q kept while a migration holds the check on an unsettled bus", rec)
	}
}
