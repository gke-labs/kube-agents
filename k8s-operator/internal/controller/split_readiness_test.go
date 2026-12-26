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

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// What Ready has to mean now that the agent is three Pods. The gateway holds no
// credential and runs no command, so a CR that reads Ready on the gateway alone
// is telling an operator the agent works when the shell it runs commands in may
// not exist. These tests are that claim, and the sentence a reader gets while it
// is not yet true.

// splitReadinessAgent is the CR these tests report on. Deliberately plainer than
// brokerPodAgent: no chat integration, because nothing here depends on the
// relays. Every install renders the A2A stack, so the tests on the three
// split workloads stand it up (a2aStackUp and a2aGatewayWorkload) and hold
// the status under test to the workload each is about.
func splitReadinessAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
}

func readyGateway(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-gateway", Namespace: agent.Namespace},
		Status:     appsv1.DeploymentStatus{ReadyReplicas: 1},
	}
}

func shellSandbox(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.StatefulSet {
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: shellSandboxName(agent), Namespace: agent.Namespace},
		Status:     appsv1.StatefulSetStatus{ReadyReplicas: ready},
	}
}

func credentialBroker(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: credentialBrokerName(agent), Namespace: agent.Namespace},
		Status:     appsv1.DeploymentStatus{ReadyReplicas: ready},
	}
}

// discordBotSecret is the hand-made Secret that gives the A2A gateway a chat
// backend. Without one the gateway still runs, on the console door alone.
func discordBotSecret(agent *agentv1alpha1.PlatformAgent) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aDiscordBotSecretName, Namespace: agent.Namespace},
		Data:       map[string][]byte{"token": []byte("test-token")},
	}
}

func a2aNATS(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.StatefulSet {
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSName(agent), Namespace: agent.Namespace},
		Status:     appsv1.StatefulSetStatus{ReadyReplicas: ready},
	}
}

func a2aCallout(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutName(agent), Namespace: agent.Namespace},
		Status:     appsv1.DeploymentStatus{ReadyReplicas: ready},
	}
}

// a2aProvisionJob is the provisioning Job under the digest name the render
// gives it, complete or still running.
func a2aProvisionJob(agent *agentv1alpha1.PlatformAgent, complete bool) *batchv1.Job {
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: buildA2AProvisionJob(agent).Name, Namespace: agent.Namespace}}
	if complete {
		job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
	}
	return job
}

// a2aStackUp is everything a next install renders beside the gateway, all
// ready, plus a backend Secret.
func a2aStackUp(agent *agentv1alpha1.PlatformAgent) []client.Object {
	return []client.Object{discordBotSecret(agent), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true)}
}

// a2aStateFrom is the provision state reconcileA2A would have handed the status
// writer this pass: the Job's digest name, done when the Job in the fake client
// reports Complete, and gatewayWaking when the gateway Deployment exists with no
// ready replica and the CR carries the A2AGateway condition (the way back on an
// install an older operator darkened). It is a stand-in for the render so the
// tests below can drive the status writer alone against exact workload states;
// it is not the render, and it does not guard it. The render's own rule is
// pinned where it lives (TestAGatewayIsRenderedWithoutAChatBackend and its
// neighbours), and the two are driven together end to end, through Reconcile,
// by TestTheReadyWriterCountsAConsoleOnlyGateway and the Degraded-path tests
// beside it.
func a2aStateFrom(t *testing.T, ctx context.Context, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) a2aProvisionState {
	t.Helper()
	cl := r.Client
	// The server count as the CR already carries it: a settled pass has
	// nothing to write for it (busReplicasStatusCurrent).
	state := a2aProvisionState{jobName: buildA2AProvisionJob(agent).Name, busReplicasPersisted: agent.Status.BusReplicas}
	// So is the bus version the guard last reported.
	if c := meta.FindStatusCondition(agent.Status.Conditions, a2aBusServerVersionConditionType); c != nil {
		state.busVersion = a2aBusVersionState{status: c.Status, reason: c.Reason, message: c.Message}
	}
	gw := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aGatewayName(agent), Namespace: agent.Namespace}, gw); err == nil {
		state.gatewayWaking = gw.Status.ReadyReplicas < 1 && a2aGatewayConditionStands(agent)
	} else if !errors.IsNotFound(err) {
		t.Fatal(err)
	}
	job := &batchv1.Job{}
	if err := cl.Get(ctx, types.NamespacedName{Name: state.jobName, Namespace: agent.Namespace}, job); err != nil {
		return state
	}
	for _, c := range job.Status.Conditions {
		if c.Type == batchv1.JobComplete && c.Status == corev1.ConditionTrue {
			state.done = true
		}
	}
	return state
}

// settleStatus runs the status update against a fake holding exactly `objects`,
// and hands back the phase and the Ready condition's message.
func settleStatus(t *testing.T, agent *agentv1alpha1.PlatformAgent, objects ...client.Object) (string, string) {
	t.Helper()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(append([]client.Object{agent}, objects...)...).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}

	ctx := context.Background()
	phase, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent))
	if err != nil {
		t.Fatalf("updateStatusReady failed: %v", err)
	}
	cond := meta.FindStatusCondition(agent.Status.Conditions, "Ready")
	if cond == nil {
		t.Fatal("no Ready condition was written, so there is nothing for an operator to read")
	}
	return phase, cond.Message
}

// TestAGatewayWithoutItsShellIsNotReady is the regression the split introduced.
// Before it, the credential runtime was a native sidecar and a sandbox that
// could not start held the gateway Pod out of readiness; afterwards the gateway
// becomes Ready on its own while the model cannot run a single command.
func TestAGatewayWithoutItsShellIsNotReady(t *testing.T) {
	agent := splitReadinessAgent()
	phase, msg := settleStatus(t, agent, append(a2aStackUp(agent), readyGateway(agent), credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1))...)

	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning: the agent has no shell to run commands in", phase)
	}
	if want := "Waiting for StatefulSet test-agent-shell to become ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// TestAGatewayWithoutItsBrokerIsNotReady is the other half. Here the shell
// exists and every credentialed command in it fails, because the Service it
// dials has no endpoints. The message also says what that costs meanwhile
// (gke-labs/kube-agents#2711): an eviction of the one broker pod stalled
// chat for minutes while the CR named the Deployment and nothing else.
func TestAGatewayWithoutItsBrokerIsNotReady(t *testing.T) {
	agent := splitReadinessAgent()
	phase, msg := settleStatus(t, agent, append(a2aStackUp(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 0), a2aGatewayWorkload(agent, 1))...)

	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning: nothing in the agent can mint a credential", phase)
	}
	want := "Waiting for Deployment test-agent-credential-proxy to become ready; " +
		"while the credential broker is away, brokered commands fail"
	if msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// With Google Chat on, the clause also names the queue the Chat messages wait
// in: the A2A gateway pulls Chat through the broker's relay. Without it (the
// test above) there is no such queue, and the message must not name one.
func TestABrokerlessInstallWithGoogleChatNamesThePubSubWait(t *testing.T) {
	agent := splitReadinessAgent()
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		GoogleChat: &agentv1alpha1.GoogleChatSpec{Enabled: ptr.To(true)},
	}
	_, msg := settleStatus(t, agent, append(a2aStackUp(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 0), a2aGatewayWorkload(agent, 1))...)

	want := "Waiting for Deployment test-agent-credential-proxy to become ready; " +
		"while the credential broker is away, brokered commands fail and Google Chat messages wait in Pub/Sub"
	if msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// TestTheMessageNamesEveryWorkloadItIsWaitingOn matters because the reader's
// next command is `kubectl describe` on whatever the message names. Naming one
// of two sends them back for a second round after they have fixed it.
func TestTheMessageNamesEveryWorkloadItIsWaitingOn(t *testing.T) {
	agent := splitReadinessAgent()
	phase, msg := settleStatus(t, agent, append(a2aStackUp(agent), readyGateway(agent), a2aGatewayWorkload(agent, 1))...)

	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning", phase)
	}
	want := "Waiting for StatefulSet test-agent-shell and Deployment test-agent-credential-proxy to become ready; " +
		"while the credential broker is away, brokered commands fail"
	if msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// TestAGatewayThatIsNotUpKeepsItsOwnMessage. The sentence above replaces the
// generic one only when the gateway is the workload that is fine; with nothing
// ready at all, pointing at the other two would bury the fact that the agent
// itself has not started.
func TestAGatewayThatIsNotUpKeepsItsOwnMessage(t *testing.T) {
	agent := splitReadinessAgent()
	gateway := readyGateway(agent)
	gateway.Status.ReadyReplicas = 0
	phase, msg := settleStatus(t, agent, gateway)

	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning", phase)
	}
	if want := "Waiting for deployment replicas to be ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// TestReadSplitWorkloadsReportsAnAbsentObjectAsNotReady pins the read itself.
// NotFound is the ordinary state between applying the objects and the API server
// serving them back, so it has to read as not-ready rather than fail the
// reconcile — and the name still has to come back, because that is what the
// message is built from.
func TestReadSplitWorkloadsReportsAnAbsentObjectAsNotReady(t *testing.T) {
	agent := splitReadinessAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}

	workloads, _, err := r.readSplitWorkloads(context.Background(), agent, a2aProvisionState{})
	if err != nil {
		t.Fatalf("an absent workload is not a read failure: %v", err)
	}
	want := []splitWorkloadStatus{
		{name: "test-agent-shell", kind: "StatefulSet", ready: 0},
		{name: "test-agent-credential-proxy", kind: "Deployment", ready: 0},
		{name: "test-agent-a2a-nats", kind: "StatefulSet", ready: 0},
		{name: "test-agent-a2a-callout", kind: "Deployment", ready: 0},
		{name: strings.TrimSuffix(agent.Name+a2aProvisionJobNameInfix, "-"), kind: "Job", ready: 0},
		{name: "test-agent-a2a-gateway", kind: "Deployment", ready: 0},
	}
	if len(workloads) != len(want) {
		t.Fatalf("got %d workloads, want %d: %#v", len(workloads), len(want), workloads)
	}
	for i := range want {
		if workloads[i] != want[i] {
			t.Errorf("workload %d: got %#v, want %#v", i, workloads[i], want[i])
		}
	}
}

// The rest of the stack counts too: NATS, the auth callout, the provisioning
// Job's first completion and the A2A gateway. They belong here for the same
// reason the shell and the broker do — an install without them serves no A2A
// request, and the agent gateway's own readiness
// says nothing about that — and the gateway for one more reason the others do
// not have: the operator withholds it deliberately, in
// a2aGatewayWaitsForCallout while the auth callout is short of serving, and
// in reconcileA2A's backend gate while the install configures no chat
// backend. These tests are what a reader sees during those holds.

// splitReadinessNextAgent is the same CR; every install renders the A2A
// stack, and the name marks the tests that count its workloads.
func splitReadinessNextAgent() *agentv1alpha1.PlatformAgent {
	return splitReadinessAgent()
}

func a2aGatewayWorkload(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: a2aGatewayName(agent), Namespace: agent.Namespace},
		Status:     appsv1.DeploymentStatus{ReadyReplicas: ready},
	}
}

// TestReadyMeansEveryWorkload is the whole point of the gating: only the
// full set, the A2A gateway among it, earns the phase, and the sentence says so.
func TestReadyMeansEveryWorkload(t *testing.T) {
	agent := splitReadinessNextAgent()
	objects := append(a2aStackUp(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1))
	phase, msg := settleStatus(t, agent, objects...)

	if phase != "Ready" {
		t.Errorf("got phase %q, want Ready: every workload the operator renders has a ready replica", phase)
	}
	if want := "Gateway, shell sandbox, credential broker, NATS, auth callout, bus provisioning and A2A gateway are all ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// TestAWithheldA2AGatewayIsNotReady is the one that matters. The creation gate
// holds the A2A gateway until one callout replica is ready on the current spec
// (a2aCalloutCanServeANewGateway), which on a callout with no such replica is
// indefinite. Before this, the CR read Ready: True the whole time with no
// dispatcher in the namespace and nothing saying the absent gateway was the
// consequence. The hold is still the behaviour; what changes is that the phase
// admits it and the message names the object.
func TestAWithheldA2AGatewayIsNotReady(t *testing.T) {
	agent := splitReadinessNextAgent()
	objects := append(a2aStackUp(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1))
	phase, msg := settleStatus(t, agent, objects...)

	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning: the install renders an A2A gateway and has none", phase)
	}
	if want := "Waiting for Deployment test-agent-a2a-gateway to become ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
}

// ---- the rest of the next stack (#1701), and the gateway with no backend

// TestANextInstallWithNoChatBackendWaitsOnItsGateway: no discord-bot Secret
// and no door armed. The gateway runs anyway, on the console door alone, so
// it is a workload Ready waits on like any other, and no A2AGateway
// condition is written. Absent, Ready names it; ready, the install is Ready
// with the full sentence.
func TestANextInstallWithNoChatBackendWaitsOnItsGateway(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	t.Setenv(a2aAgentDoorEnvVar, "")
	agent := splitReadinessNextAgent()
	rest := func(a *agentv1alpha1.PlatformAgent) []client.Object {
		return []client.Object{readyGateway(a), shellSandbox(a, 1), credentialBroker(a, 1),
			a2aNATS(a, 1), a2aCallout(a, 1), a2aProvisionJob(a, true)}
	}
	phase, msg := settleStatus(t, agent, rest(agent)...)
	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning: the gateway runs with no backend, and it has no replica", phase)
	}
	if want := "Waiting for Deployment test-agent-a2a-gateway to become ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
	if cond := meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType); cond != nil {
		t.Errorf("an A2AGateway condition was written for a gateway that runs with no backend: %+v", cond)
	}

	up := splitReadinessNextAgent()
	phase, msg = settleStatus(t, up, append(rest(up), a2aGatewayWorkload(up, 1))...)
	if phase != "Ready" {
		t.Errorf("got phase %q, want Ready: every workload, the console-only gateway among them, is ready", phase)
	}
	if want := "Gateway, shell sandbox, credential broker, NATS, auth callout, bus provisioning and A2A gateway are all ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
	if cond := meta.FindStatusCondition(up.Status.Conditions, a2aGatewayConditionType); cond != nil {
		t.Errorf("an A2AGateway condition was written over a ready gateway: %+v", cond)
	}
}

// TestTheInjectDoorCountsAsAChatBackend: the eval install arms the door and
// has no Discord Secret; its gateway is expected, and its absence is the
// callout gate holding.
func TestTheInjectDoorCountsAsAChatBackend(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "true")
	agent := splitReadinessNextAgent()
	phase, msg := settleStatus(t, agent,
		readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
		a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true))
	if phase != "Provisioning" {
		t.Errorf("got phase %q, want Provisioning: the door is a backend, so the missing gateway is being waited on", phase)
	}
	if want := "Waiting for Deployment test-agent-a2a-gateway to become ready"; msg != want {
		t.Errorf("got message %q, want %q", msg, want)
	}
	if meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType) != nil {
		t.Error("an A2AGateway condition was written for a gateway that is expected")
	}
}

// TestALegacyConditionClearsWhenNoGatewayExists: a NoChatBackend condition
// an older operator wrote on an install whose gateway it withheld (never
// created). This operator creates it; with no Deployment yet there is nothing
// to wake, so the condition is removed on the EventWatcher pattern and the
// absent gateway is a workload Ready waits on.
func TestALegacyConditionClearsWhenNoGatewayExists(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := splitReadinessNextAgent()
	agent.Status.Conditions = []metav1.Condition{{
		Type: a2aGatewayConditionType, Status: metav1.ConditionFalse, Reason: "NoChatBackend", Message: "stale",
		LastTransitionTime: metav1.Now(),
	}}
	objects := []client.Object{readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
		a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true)}
	phase, msg := settleStatus(t, agent, objects...)
	if meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType) != nil {
		t.Error("the legacy A2AGateway condition survived")
	}
	if phase != "Provisioning" || !strings.Contains(msg, "Deployment "+a2aGatewayName(agent)) {
		t.Errorf("got %q / %q, want Provisioning naming the gateway Deployment", phase, msg)
	}
}

// TestALegacyConditionOnADarkGatewayWaitsForTheReplica: a NoChatBackend
// condition and the gateway an older operator left at zero, now asking for
// one replica (the render's apply) with none ready. The condition becomes
// WaitingForReplica, with its own message, and the gateway is counted not
// ready. Once a replica is ready the condition clears and the install is
// Ready.
func TestALegacyConditionOnADarkGatewayWaitsForTheReplica(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	legacy := []metav1.Condition{{
		Type: a2aGatewayConditionType, Status: metav1.ConditionFalse, Reason: "NoChatBackend", Message: "stale",
		LastTransitionTime: metav1.Now(),
	}}
	rest := func(a *agentv1alpha1.PlatformAgent) []client.Object {
		return []client.Object{readyGateway(a), shellSandbox(a, 1), credentialBroker(a, 1),
			a2aNATS(a, 1), a2aCallout(a, 1), a2aProvisionJob(a, true)}
	}
	agent := splitReadinessNextAgent()
	agent.Status.Conditions = append([]metav1.Condition(nil), legacy...)
	phase, msg := settleStatus(t, agent, append(rest(agent), a2aGatewayWorkload(agent, 0))...)
	cond := meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "WaitingForReplica" || cond.Message != a2aGatewayWakingMessage {
		t.Errorf("A2AGateway = %+v, want False/WaitingForReplica with the way back's message", cond)
	}
	if phase != "Provisioning" || !strings.Contains(msg, "Deployment "+a2aGatewayName(agent)) {
		t.Errorf("got %q / %q, want Provisioning naming the gateway Deployment", phase, msg)
	}

	up := splitReadinessNextAgent()
	up.Status.Conditions = append([]metav1.Condition(nil), legacy...)
	phase, _ = settleStatus(t, up, append(rest(up), a2aGatewayWorkload(up, 1))...)
	if cond := meta.FindStatusCondition(up.Status.Conditions, a2aGatewayConditionType); cond != nil {
		t.Errorf("the legacy condition survived over a ready gateway: %+v", cond)
	}
	if phase != "Ready" {
		t.Errorf("got phase %q, want Ready", phase)
	}
}

// TestReadyWaitsOnEveryWorkloadTheOperatorRenders: NATS, the callout and the
// provisioning Job each hold Ready on their own and are named when they do.
func TestReadyWaitsOnEveryWorkloadTheOperatorRenders(t *testing.T) {
	agent := splitReadinessNextAgent()
	base := func() []client.Object {
		return []client.Object{discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1)}
	}
	cases := []struct {
		name    string
		objects []client.Object
		want    string
	}{
		{"nats not ready", append(base(), a2aNATS(agent, 0), a2aCallout(agent, 1), a2aProvisionJob(agent, true)),
			"Waiting for StatefulSet " + a2aNATSName(agent) + " to become ready"},
		{"callout not ready", append(base(), a2aNATS(agent, 1), a2aCallout(agent, 0), a2aProvisionJob(agent, true)),
			"Waiting for Deployment " + a2aCalloutName(agent) + " to become ready"},
		{"job not complete", append(base(), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, false)),
			"Waiting for Job " + buildA2AProvisionJob(agent).Name + " to become ready"},
		{"job absent", append(base(), a2aNATS(agent, 1), a2aCallout(agent, 1)),
			"Waiting for Job " + buildA2AProvisionJob(agent).Name + " to become ready"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			a := splitReadinessNextAgent()
			phase, msg := settleStatus(t, a, tc.objects...)
			if phase != "Provisioning" {
				t.Errorf("got phase %q, want Provisioning", phase)
			}
			if msg != tc.want {
				t.Errorf("got message %q, want %q", msg, tc.want)
			}
		})
	}
}

// TestAProvisionedBusStaysReadyThroughTheJobReRun: the finished Job's TTL
// removes it a day after completion and the render builds it again; a CR
// that already read Ready must not drop to Provisioning for the minute the
// re-run takes. A CR that has never been Ready still waits on it.
func TestAProvisionedBusStaysReadyThroughTheJobReRun(t *testing.T) {
	agent := splitReadinessNextAgent()
	agent.Status.Conditions = []metav1.Condition{{Type: busProvisionedConditionType, Status: metav1.ConditionTrue, Reason: busProvisionedReason, LastTransitionTime: metav1.Now()}}
	objects := []client.Object{discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
		a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, false)}
	phase, _ := settleStatus(t, agent, objects...)
	if phase != "Ready" {
		t.Errorf("got phase %q, want Ready: the bus was provisioned once and the Job is only re-running", phase)
	}
	if !busProvisioned(agent) {
		t.Error("the re-run removed the provisioned-once record; the next pass would count the Job again")
	}
}

// TestAReadyInheritedFromAnOlderOperatorDoesNotLatchTheJob: the latch is keyed
// on a condition only this code writes. An install upgraded from an operator
// that never counted the Job arrives with Ready=True/Reconciled and an
// unprovisioned bus (#1701's state), and that Ready must not stand in for a
// completion nobody saw.
func TestAReadyInheritedFromAnOlderOperatorDoesNotLatchTheJob(t *testing.T) {
	agent := splitReadinessNextAgent()
	agent.Status.Conditions = []metav1.Condition{{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Reconciled",
		Message: "Gateway, shell sandbox, credential broker and A2A gateway are all ready", LastTransitionTime: metav1.Now()}}
	objects := []client.Object{discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
		a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, false)}
	phase, msg := settleStatus(t, agent, objects...)
	if phase != "Provisioning" {
		t.Fatalf("got phase %q, want Provisioning: the inherited Ready says nothing about the bus and the Job is not complete", phase)
	}
	if !strings.Contains(msg, "Job "+buildA2AProvisionJob(agent).Name) {
		t.Errorf("the message does not name the Job Ready waits on: %q", msg)
	}
	if busProvisioned(agent) {
		t.Error("BusProvisioned was written without a completion")
	}
}

// TestTheFirstCompletionRecordsBusProvisioned: the pass that sees the Job
// complete is Ready and writes the record; the record then carries a later
// pass whose Job is re-running.
func TestTheFirstCompletionRecordsBusProvisioned(t *testing.T) {
	agent := splitReadinessNextAgent()
	objects := []client.Object{discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
		a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true)}
	phase, _ := settleStatus(t, agent, objects...)
	if phase != "Ready" {
		t.Fatalf("got phase %q, want Ready on the pass that sees the Job complete", phase)
	}
	cond := meta.FindStatusCondition(agent.Status.Conditions, busProvisionedConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != busProvisionedReason {
		t.Fatalf("the completion was not recorded: %+v", cond)
	}
	if !strings.Contains(cond.Message, buildA2AProvisionJob(agent).Name) {
		t.Errorf("the record does not name the Job that provisioned the bus: %q", cond.Message)
	}

	// The TTL removed the Job and create-if-absent built a new one that has
	// not finished: still Ready, on the record alone.
	rerun := splitReadinessNextAgent()
	rerun.Status.Conditions = append([]metav1.Condition(nil), agent.Status.Conditions...)
	objects = []client.Object{discordBotSecret(rerun), readyGateway(rerun), shellSandbox(rerun, 1), credentialBroker(rerun, 1),
		a2aGatewayWorkload(rerun, 1), a2aNATS(rerun, 1), a2aCallout(rerun, 1), a2aProvisionJob(rerun, false)}
	if phase, msg := settleStatus(t, rerun, objects...); phase != "Ready" {
		t.Errorf("got phase %q (%q) on the re-run, want Ready", phase, msg)
	}
}

// TestBusProvisionedIsPersistedWhenNothingElseChanged: the record has its
// own term in the unchanged-status early return. Without one, a pass whose
// phase, message and generation already match (a same-build restart on an
// install whose record was lost, a Ready written by hand) would see the Job
// complete and skip the write, and the next TTL re-run would count the Job
// again.
func TestBusProvisionedIsPersistedWhenNothingElseChanged(t *testing.T) {
	agent := splitReadinessNextAgent()
	agent.Generation = 3
	agent.Status.Phase = "Ready"
	agent.Status.ObservedGeneration = 3
	agent.Status.Conditions = []metav1.Condition{{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Reconciled",
		Message:            "Gateway, shell sandbox, credential broker, NATS, auth callout, bus provisioning and A2A gateway are all ready",
		ObservedGeneration: 3, LastTransitionTime: metav1.Now()}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
			a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true)).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	// Settle the rest of the status the writer compares, then take the
	// record away and persist that, so the record is the only thing the
	// next pass finds different.
	if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent)); err != nil {
		t.Fatal(err)
	}
	meta.RemoveStatusCondition(&agent.Status.Conditions, busProvisionedConditionType)
	if err := cl.Status().Update(ctx, agent); err != nil {
		t.Fatal(err)
	}
	ready := meta.FindStatusCondition(agent.Status.Conditions, "Ready")
	if ready == nil || ready.Status != metav1.ConditionTrue {
		t.Fatalf("precondition: the settled CR is not Ready: %+v", ready)
	}

	phase, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent))
	if err != nil {
		t.Fatal(err)
	}
	if phase != "Ready" {
		t.Fatalf("got phase %q, want Ready", phase)
	}
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}, stored); err != nil {
		t.Fatal(err)
	}
	if !busProvisioned(stored) {
		t.Error("BusProvisioned was not persisted on a pass where nothing else about the status changed")
	}
}

// TestTheStatusWriterReadsTheReadyCountItself: the render said the gateway
// was waking (its informer read predated the replica turning ready); the
// status writer's own read of the ready count wins, so a pod that turned ready
// since the render clears the condition on this pass rather than the next.
func TestTheStatusWriterReadsTheReadyCountItself(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := splitReadinessNextAgent()
	agent.Status.Conditions = []metav1.Condition{{
		Type: a2aGatewayConditionType, Status: metav1.ConditionFalse, Reason: a2aGatewayWakingReason, Message: a2aGatewayWakingMessage,
		LastTransitionTime: metav1.Now(),
	}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
			a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true), a2aGatewayWorkload(agent, 1)).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	decided := a2aProvisionState{done: true, jobName: buildA2AProvisionJob(agent).Name, gatewayWaking: true}
	phase, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), decided)
	if err != nil {
		t.Fatal(err)
	}
	if phase != "Ready" {
		t.Fatalf("got phase %q, want Ready: the gateway's replica is ready by the writer's own read", phase)
	}
	if cond := meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType); cond != nil {
		t.Errorf("the writer kept the condition off the render's stale answer: %+v", cond)
	}
}

// TestALegacyConditionClearsEvenWhenTheReadyMessageDoesNot: a NoChatBackend
// condition on a CR whose gateway is already ready (left by an older operator)
// where phase and message are already what this pass writes (another workload
// holding Provisioning). The A2AGateway term in the unchanged-status check is
// what makes the pass write, so the condition still clears.
func TestALegacyConditionClearsEvenWhenTheReadyMessageDoesNot(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := splitReadinessNextAgent()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, readyGateway(agent), shellSandbox(agent, 0), credentialBroker(agent, 1),
			a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true), a2aGatewayWorkload(agent, 1)).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent)); err != nil {
		t.Fatal(err)
	}
	// The legacy condition lands on the settled CR; nothing else changes.
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: a2aGatewayConditionType, Status: metav1.ConditionFalse, Reason: "NoChatBackend", Message: "stale",
	})
	if err := cl.Status().Update(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent)); err != nil {
		t.Fatal(err)
	}
	persisted := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), persisted); err != nil {
		t.Fatal(err)
	}
	if meta.FindStatusCondition(persisted.Status.Conditions, a2aGatewayConditionType) != nil {
		t.Error("the NoChatBackend condition survived on a CR whose gateway is running and ready")
	}
}

func a2aVerifierWorkload(agent *agentv1alpha1.PlatformAgent, ready int32) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: a2aVerifierName(agent), Namespace: agent.Namespace},
		Status:     appsv1.DeploymentStatus{ReadyReplicas: ready},
	}
}

// TestADownVerifierIsReportedWithoutMovingReady is the pair of claims the
// verifier's exclusion from Ready rests on, and the second one is the half that
// was missing.
//
// Excluding it from Ready is deliberate: it is a request-path workload, and a
// rollout of it should not flip a serving install to Provisioning. What did not
// follow, and was the defect, is reporting nothing at all. Every executor turns
// a capability Check that gets no answer into a terminal rejected, so an
// install whose verifier cannot come up refuses every submission -- and it did
// that behind Ready=True with nothing anywhere in status to read.
//
// The pod scan could not have covered this and it is worth saying why, because
// it is the obvious place to look: updateStatusReady returns Ready from the
// first arm of its switch, before getDeploymentStatusDetails is ever called. A
// fault in a workload that nothing else waits on never reaches the scan. It has
// to be a condition, and a condition a Ready CR can carry.
func TestADownVerifierIsReportedWithoutMovingReady(t *testing.T) {
	full := func(agent *agentv1alpha1.PlatformAgent, verifierReady int32) []client.Object {
		return []client.Object{discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1),
			credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1),
			a2aCallout(agent, 1), a2aProvisionJob(agent, true), a2aVerifierWorkload(agent, verifierReady)}
	}

	t.Run("down verifier: still Ready, and the condition says so", func(t *testing.T) {
		agent := splitReadinessNextAgent()
		phase, _ := settleStatus(t, agent, full(agent, 0)...)
		if phase != "Ready" {
			t.Errorf("got phase %q, want Ready -- the verifier is not a readiness-path workload", phase)
		}
		cond := meta.FindStatusCondition(agent.Status.Conditions, a2aVerifierConditionType)
		if cond == nil {
			t.Fatal("verifier has no ready replica and the CR reads Ready, but no A2AVerifier condition was written: " +
				"every submission is refused terminally and status says nothing about why")
		}
		if cond.Status != metav1.ConditionFalse || cond.Reason != a2aVerifierNotReadyReason {
			t.Errorf("got status=%s reason=%s, want False/%s", cond.Status, cond.Reason, a2aVerifierNotReadyReason)
		}
		if !strings.Contains(cond.Message, "refused") {
			t.Errorf("the message does not say what a down verifier costs: %q", cond.Message)
		}
	})

	t.Run("ready verifier: no condition at all", func(t *testing.T) {
		agent := splitReadinessNextAgent()
		phase, _ := settleStatus(t, agent, full(agent, 1)...)
		if phase != "Ready" {
			t.Errorf("got phase %q, want Ready", phase)
		}
		if cond := meta.FindStatusCondition(agent.Status.Conditions, a2aVerifierConditionType); cond != nil {
			t.Errorf("a healthy verifier left an A2AVerifier condition behind: %+v", cond)
		}
	})

	t.Run("the condition clears when the verifier comes up", func(t *testing.T) {
		agent := splitReadinessNextAgent()
		agent.Status.Conditions = []metav1.Condition{{
			Type: a2aVerifierConditionType, Status: metav1.ConditionFalse,
			Reason: a2aVerifierNotReadyReason, Message: a2aVerifierNotReadyMessage,
			LastTransitionTime: metav1.Now(),
		}}
		if _, _ = settleStatus(t, agent, full(agent, 1)...); true {
			if cond := meta.FindStatusCondition(agent.Status.Conditions, a2aVerifierConditionType); cond != nil {
				t.Errorf("the condition outlived the fault it reports: %+v", cond)
			}
		}
	})
}

// TestTheVerifierConditionMovesOnASettledCR is the case the first version of
// this test missed, and the reason it missed it is worth keeping.
//
// updateStatusReady does not write status unconditionally: it compares the
// state it just computed against what is already on the CR and returns early
// when nothing moved. That early return requires an existing Ready condition
// (existingCond != nil), and splitReadinessNextAgent builds a bare ObjectMeta
// with no conditions at all -- so every subtest in
// TestADownVerifierIsReportedWithoutMovingReady takes the unconditional-write
// path, and all four stayed green against a tree where the verifier was not a
// term in the early-return check. They pinned "the condition can be written",
// never "the condition moves when only the verifier moves".
//
// That is the whole scenario: a settled Ready install whose verifier loses its
// last replica. Phase, message, replica counts and every other term are
// identical, because the verifier is deliberately not counted toward Ready --
// which is exactly why nothing else dirties the pass. So this test settles
// first, then moves only the verifier, and reads the PERSISTED CR rather than
// the in-memory one, because the early return skips the Update and an
// assertion against the local object would pass on a mutated copy.
func TestTheVerifierConditionMovesOnASettledCR(t *testing.T) {
	t.Setenv(a2aInjectBackendEnvVar, "")
	agent := splitReadinessNextAgent()
	scheme := setupScheme()
	verifier := a2aVerifierWorkload(agent, 1)
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1),
			credentialBroker(agent, 1), a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1),
			a2aCallout(agent, 1), a2aProvisionJob(agent, true), verifier).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()

	settle := func() {
		t.Helper()
		if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone,
			r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent)); err != nil {
			t.Fatal(err)
		}
	}
	persistedCond := func() *metav1.Condition {
		t.Helper()
		persisted := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), persisted); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(persisted.Status.Conditions, a2aVerifierConditionType)
	}
	setVerifierReplicas := func(ready int32) {
		t.Helper()
		live := &appsv1.Deployment{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(verifier), live); err != nil {
			t.Fatal(err)
		}
		live.Status.ReadyReplicas = ready
		if err := cl.Status().Update(ctx, live); err != nil {
			t.Fatal(err)
		}
	}

	// Settle twice: the second pass is the one that proves we are parked on
	// the early return, because by then nothing at all is moving.
	settle()
	settle()
	if persistedCond() != nil {
		t.Fatal("precondition: a settled install with a ready verifier carries no A2AVerifier condition")
	}
	if meta.FindStatusCondition(agent.Status.Conditions, "Ready") == nil {
		t.Fatal("precondition: the CR did not settle with a Ready condition, so the early return is not reachable " +
			"and this test cannot see the defect it exists for")
	}

	// 1 -> 0, and nothing else in status moves.
	setVerifierReplicas(0)
	settle()
	cond := persistedCond()
	if cond == nil {
		t.Fatal("the verifier lost its last replica on a settled CR and no A2AVerifier condition was persisted: " +
			"the write is being skipped by updateStatusReady's early return, so every submission is refused " +
			"terminally behind a Ready CR with nothing in status to read")
	}
	if cond.Status != metav1.ConditionFalse || cond.Reason != a2aVerifierNotReadyReason {
		t.Errorf("got status=%s reason=%s, want False/%s", cond.Status, cond.Reason, a2aVerifierNotReadyReason)
	}

	// 0 -> 1: recovery has to clear it, or `kubectl describe` keeps telling an
	// operator that submissions are being refused on an install that is fine.
	setVerifierReplicas(1)
	settle()
	if cond := persistedCond(); cond != nil {
		t.Errorf("the verifier recovered but the A2AVerifier condition survived: %+v", cond)
	}
}

// TestStaleCacheLaggingInformerDoesNotWriteSyncA2AConditions verifies that an
// in-flight reconcile pass with a lagging informer cache (which has not yet observed
// an earlier status update) checks live status via APIReader and avoids
// issuing a duplicate status update.
func TestStaleCacheLaggingInformerDoesNotWriteSyncA2AConditions(t *testing.T) {
	agent := splitReadinessNextAgent()
	now := metav1.Now()
	agent.Status.Conditions = []metav1.Condition{{
		Type:               a2aGatewayConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             a2aGatewayWakingReason,
		Message:            a2aGatewayWakingMessage,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	}}
	// The live object holds every condition this pass would write, the
	// chat-less install's NoChatPlatform included, or the pass has a write.
	setNoChatPlatformCondition(agent, noChatPlatformMsg(agent), now)
	counter := &statusWriteCounter{}
	scheme := setupScheme()
	base := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(counter.interceptors()).
		Build()

	// Cached client simulates an informer cache that has not yet observed the
	// A2AGateway status write:
	cached := interceptor.NewClient(base, interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if err := cl.Get(ctx, key, obj, opts...); err != nil {
				return err
			}
			if pa, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				// The pre-write copy: behind the store on resourceVersion as well as
				// status, so adopting only one of the two is a failure here.
				pa.ResourceVersion = "1"
				pa.Status.Conditions = nil
			}
			return nil
		},
	})

	r := &PlatformAgentReconciler{Client: cached, APIReader: base, Scheme: scheme}
	ctx := context.Background()

	staleAgent := &agentv1alpha1.PlatformAgent{}
	if err := cached.Get(ctx, client.ObjectKeyFromObject(agent), staleAgent); err != nil {
		t.Fatalf("reading stale agent: %v", err)
	}

	a2aState := a2aProvisionState{gatewayWaking: true}

	if err := r.syncA2AConditions(ctx, staleAgent, a2aState); err != nil {
		t.Fatalf("syncA2AConditions failed: %v", err)
	}

	if counter.writes != 0 {
		t.Fatalf("syncA2AConditions made %d status writes on a stale cache pass, want 0: the live object already held matching status", counter.writes)
	}
	if len(staleAgent.Status.Conditions) == 0 {
		t.Fatalf("syncA2AConditions did not adopt live conditions into agent; got empty conditions")
	}
	if staleAgent.ResourceVersion != agent.ResourceVersion {
		t.Fatalf("syncA2AConditions did not adopt live resourceVersion into agent; got %q, want %q", staleAgent.ResourceVersion, agent.ResourceVersion)
	}
}

// TestStaleCacheLaggingInformerDoesNotWriteSyncA2AConditions_BusProvisionedLive verifies
// that when the live object carries BusProvisioned=True from a completed pass, but the
// cached object has not yet observed it and a2a.done is false (e.g. Job re-run in flight),
// syncA2AConditions evaluates wantBusProvisioned against live conditions rather than stale cache,
// avoids a 409 conflict, makes zero status writes, and adopts the live status/RV.
func TestStaleCacheLaggingInformerDoesNotWriteSyncA2AConditions_BusProvisionedLive(t *testing.T) {
	agent := splitReadinessNextAgent()
	now := metav1.Now()
	agent.Status.Conditions = []metav1.Condition{
		{
			Type:               a2aGatewayConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             a2aGatewayWakingReason,
			Message:            a2aGatewayWakingMessage,
			ObservedGeneration: agent.Generation,
			LastTransitionTime: now,
		},
		{
			Type:               busProvisionedConditionType,
			Status:             metav1.ConditionTrue,
			Reason:             busProvisionedReason,
			Message:            "provisioned by job a2a-provision-1",
			ObservedGeneration: agent.Generation,
			LastTransitionTime: now,
		},
	}
	setNoChatPlatformCondition(agent, noChatPlatformMsg(agent), now)
	counter := &statusWriteCounter{}
	scheme := setupScheme()
	base := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(counter.interceptors()).
		Build()

	// Cached client simulates an informer cache that has not yet observed the
	// A2AGateway and BusProvisioned status writes:
	cached := interceptor.NewClient(base, interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if err := cl.Get(ctx, key, obj, opts...); err != nil {
				return err
			}
			if pa, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				// Pre-write copy: behind store on RV and status conditions.
				pa.ResourceVersion = "1"
				pa.Status.Conditions = nil
			}
			return nil
		},
	})

	r := &PlatformAgentReconciler{Client: cached, APIReader: base, Scheme: scheme}
	ctx := context.Background()

	staleAgent := &agentv1alpha1.PlatformAgent{}
	if err := cached.Get(ctx, client.ObjectKeyFromObject(agent), staleAgent); err != nil {
		t.Fatalf("reading stale agent: %v", err)
	}

	// a2a.done is false (re-run in flight), but live object has BusProvisioned=True:
	a2aState := a2aProvisionState{gatewayWaking: true, done: false}

	if err := r.syncA2AConditions(ctx, staleAgent, a2aState); err != nil {
		t.Fatalf("syncA2AConditions failed: %v", err)
	}

	if counter.writes != 0 {
		t.Fatalf("syncA2AConditions made %d status writes on a stale cache pass, want 0: the live object already held matching status", counter.writes)
	}
	if !busProvisioned(staleAgent) {
		t.Fatalf("syncA2AConditions did not adopt live BusProvisioned condition into agent")
	}
	if staleAgent.ResourceVersion != agent.ResourceVersion {
		t.Fatalf("syncA2AConditions did not adopt live resourceVersion into agent; got %q, want %q", staleAgent.ResourceVersion, agent.ResourceVersion)
	}
}

// TestSyncA2AConditionsPersistsVerifierConditionWithAPIReader verifies that
// syncA2AConditions writes and clears A2AVerifier on a settled CR when it is
// the sole condition changing and APIReader is set (as in production). If
// liveAgentSatisfies omits a2aVerifierConditionCurrent, the live re-read treats
// the unchanged CR as satisfied and silently drops both transitions.
func TestSyncA2AConditionsPersistsVerifierConditionWithAPIReader(t *testing.T) {
	t.Parallel()

	newFixture := func(t *testing.T, initialConds []metav1.Condition, verifierReady int32) (*agentv1alpha1.PlatformAgent, client.Client, *statusWriteCounter, *PlatformAgentReconciler) {
		t.Helper()
		agent := splitReadinessNextAgent()
		agent.Generation = 1
		agent.Status.Conditions = initialConds
		setNoChatPlatformCondition(agent, noChatPlatformMsg(agent), metav1.Now())
		verifier := a2aVerifierWorkload(agent, verifierReady)
		scheme := setupScheme()
		base := fake.NewClientBuilder().
			WithScheme(scheme).
			WithObjects(agent, verifier).
			WithStatusSubresource(agent, verifier).
			Build()
		stored := &agentv1alpha1.PlatformAgent{}
		if err := base.Get(context.Background(), client.ObjectKeyFromObject(agent), stored); err != nil {
			t.Fatalf("get initial agent: %v", err)
		}
		counter := &statusWriteCounter{}
		tracked := interceptor.NewClient(base, counter.interceptors())
		r := &PlatformAgentReconciler{Client: tracked, APIReader: base, Scheme: scheme}
		return stored, base, counter, r
	}

	setVerifierReplicas := func(t *testing.T, base client.Client, agent *agentv1alpha1.PlatformAgent, ready int32) {
		t.Helper()
		dep := &appsv1.Deployment{}
		key := types.NamespacedName{Namespace: agent.Namespace, Name: a2aVerifierName(agent)}
		if err := base.Get(context.Background(), key, dep); err != nil {
			t.Fatalf("get verifier deployment: %v", err)
		}
		dep.Status.ReadyReplicas = ready
		if err := base.Status().Update(context.Background(), dep); err != nil {
			t.Fatalf("update verifier status: %v", err)
		}
	}

	persistedVerifierCond := func(t *testing.T, base client.Client, agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
		t.Helper()
		stored := &agentv1alpha1.PlatformAgent{}
		if err := base.Get(context.Background(), client.ObjectKeyFromObject(agent), stored); err != nil {
			t.Fatalf("get persisted agent: %v", err)
		}
		return meta.FindStatusCondition(stored.Status.Conditions, a2aVerifierConditionType)
	}

	downCond := func() []metav1.Condition {
		return []metav1.Condition{{
			Type:               a2aVerifierConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             a2aVerifierNotReadyReason,
			Message:            a2aVerifierNotReadyMessage,
			ObservedGeneration: 1,
			LastTransitionTime: metav1.Now(),
		}}
	}

	t.Run("writes A2AVerifier=False when verifier drops to zero replicas", func(t *testing.T) {
		t.Parallel()
		ctx := context.Background()
		agent, base, counter, r := newFixture(t, nil, 1)
		if err := r.syncA2AConditions(ctx, agent, a2aProvisionState{}); err != nil {
			t.Fatalf("baseline syncA2AConditions: %v", err)
		}
		if counter.writes != 0 {
			t.Fatalf("precondition: settled ready verifier made %d status writes, want 0", counter.writes)
		}
		setVerifierReplicas(t, base, agent, 0)
		if err := r.syncA2AConditions(ctx, agent, a2aProvisionState{}); err != nil {
			t.Fatalf("syncA2AConditions: %v", err)
		}
		if counter.writes != 1 {
			t.Fatalf("syncA2AConditions made %d status writes, want 1", counter.writes)
		}
		cond := persistedVerifierCond(t, base, agent)
		if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != a2aVerifierNotReadyReason {
			t.Fatalf("got persisted A2AVerifier=%+v, want False/%s", cond, a2aVerifierNotReadyReason)
		}
		if err := r.syncA2AConditions(ctx, agent, a2aProvisionState{}); err != nil {
			t.Fatalf("repeat syncA2AConditions: %v", err)
		}
		if counter.writes != 1 {
			t.Fatalf("settled down verifier made %d total status writes, want 1", counter.writes)
		}
	})

	t.Run("clears A2AVerifier when verifier becomes ready", func(t *testing.T) {
		t.Parallel()
		ctx := context.Background()
		agent, base, counter, r := newFixture(t, downCond(), 0)
		if err := r.syncA2AConditions(ctx, agent, a2aProvisionState{}); err != nil {
			t.Fatalf("baseline syncA2AConditions: %v", err)
		}
		if counter.writes != 0 {
			t.Fatalf("precondition: settled down verifier made %d status writes, want 0", counter.writes)
		}
		setVerifierReplicas(t, base, agent, 1)
		if err := r.syncA2AConditions(ctx, agent, a2aProvisionState{}); err != nil {
			t.Fatalf("syncA2AConditions: %v", err)
		}
		if counter.writes != 1 {
			t.Fatalf("syncA2AConditions made %d status writes, want 1", counter.writes)
		}
		if cond := persistedVerifierCond(t, base, agent); cond != nil {
			t.Fatalf("A2AVerifier survived verifier recovery: %+v", cond)
		}
	})

	t.Run("skips write and adopts live A2AVerifier=False when only cache is stale", func(t *testing.T) {
		t.Parallel()
		liveAgent, _, counter, r := newFixture(t, downCond(), 0)
		staleAgent := liveAgent.DeepCopy()
		staleAgent.ResourceVersion = "1"
		if liveAgent.ResourceVersion == staleAgent.ResourceVersion {
			t.Fatalf("precondition: live ResourceVersion %q must differ from stale %q", liveAgent.ResourceVersion, staleAgent.ResourceVersion)
		}
		meta.RemoveStatusCondition(&staleAgent.Status.Conditions, a2aVerifierConditionType)

		if err := r.syncA2AConditions(context.Background(), staleAgent, a2aProvisionState{}); err != nil {
			t.Fatalf("syncA2AConditions: %v", err)
		}
		if counter.writes != 0 {
			t.Fatalf("syncA2AConditions made %d status writes, want 0 when live already holds A2AVerifier=False", counter.writes)
		}
		cond := meta.FindStatusCondition(staleAgent.Status.Conditions, a2aVerifierConditionType)
		if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != a2aVerifierNotReadyReason {
			t.Fatalf("did not adopt live A2AVerifier=False into stale agent: got %+v", cond)
		}
		if staleAgent.ResourceVersion != liveAgent.ResourceVersion {
			t.Fatalf("did not adopt live resourceVersion: got %q, want %q", staleAgent.ResourceVersion, liveAgent.ResourceVersion)
		}
	})
}

// The ProfileSupervisorForm latch (#5301) has its own term in the unchanged-
// status early return, as BusProvisioned does: a settled pass that reaches the
// switch and changes nothing else still saves it. Without the term the latch
// lived only in memory, so a gateway roll on the next release closed the gate
// and moved the dispatcher back for the length of the roll.
func TestTheSupervisorFormLatchIsPersistedWhenNothingElseChanged(t *testing.T) {
	agent := splitReadinessNextAgent()
	agent.Generation = 3
	agent.Status.Phase = "Ready"
	agent.Status.ObservedGeneration = 3
	agent.Status.Conditions = []metav1.Condition{{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Reconciled",
		Message:            "Gateway, shell sandbox, credential broker, NATS, auth callout, bus provisioning and A2A gateway are all ready",
		ObservedGeneration: 3, LastTransitionTime: metav1.Now()}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, discordBotSecret(agent), readyGateway(agent), shellSandbox(agent, 1), credentialBroker(agent, 1),
			a2aGatewayWorkload(agent, 1), a2aNATS(agent, 1), a2aCallout(agent, 1), a2aProvisionJob(agent, true)).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), a2aStateFrom(t, ctx, r, agent)); err != nil {
		t.Fatal(err)
	}
	if meta.IsStatusConditionTrue(agent.Status.Conditions, a2aProfileSupervisorFormCondition) {
		t.Fatal("precondition: the latch is set before any pass wanted it")
	}
	state := a2aStateFrom(t, ctx, r, agent)
	state.profileSupervisorFormLatch = true
	if _, _, err := r.updateStatusReady(ctx, agent, "", otlpSourceNone, r.resolveNetpolProfile(ctx, agent), state); err != nil {
		t.Fatal(err)
	}
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}, stored); err != nil {
		t.Fatal(err)
	}
	if !meta.IsStatusConditionTrue(stored.Status.Conditions, a2aProfileSupervisorFormCondition) {
		t.Error("the supervisor-form latch was not persisted on a pass where nothing else about the status changed")
	}
}
