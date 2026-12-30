/*
Copyright 2026 Google LLC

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

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The pinned-bases ConfigMap's name is the operator's. One already there that
// the PlatformAgent does not control is taken over when a base is pinned, and
// these tests hold that the takeover is said: one Warning event on the
// PlatformAgent, once.

const (
	testPinnedBasesTakenOverReason = "PinnedBasesConfigMapTakenOver"
	testPinnedBasesTakenOverLog    = "took over a ConfigMap this PlatformAgent did not control"
	testPinnedBasesAgentUID        = types.UID("11111111-1111-1111-1111-111111111111")
	testPinnedBasesOtherOwnerUID   = types.UID("22222222-2222-2222-2222-222222222222")
	// More than any pass here records, so a recorder never blocks.
	testPinnedBasesRecorderBuffer = 32
)

// drainTakeoverEvents empties the recorder and returns the takeover events.
func drainTakeoverEvents(recorder *record.FakeRecorder) []string {
	var found []string
	for {
		select {
		case event := <-recorder.Events:
			if strings.Contains(event, testPinnedBasesTakenOverReason) {
				found = append(found, event)
			}
		default:
			return found
		}
	}
}

func foreignPinnedBasesConfigMap(namespace string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: testPinnedBasesConfigMap, Namespace: namespace},
		Data:       map[string]string{testPinnedBasesKey: "theirs", "someone": "else"},
	}
}

// reconcileBrokerForTakeover runs the broker's step and returns the takeover
// lines it logged.
func reconcileBrokerForTakeover(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) []string {
	t.Helper()
	var lines []string
	if _, err := r.reconcileCredentialProxy(loggingContext(&lines), agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	return takeoverLogLines(lines)
}

func takeoverLogLines(lines []string) []string {
	var found []string
	for _, line := range lines {
		if strings.Contains(line, testPinnedBasesTakenOverLog) {
			found = append(found, line)
		}
	}
	return found
}

// TestAPinnedBasesConfigMapTheOperatorDidNotCreateIsTakenOverAndSaidOnce: the
// key is overwritten with the operator's list, the PlatformAgent becomes the
// controller, one Warning event names the ConfigMap and what happened to it,
// and the pass after it, which finds the object controlled, records nothing.
func TestAPinnedBasesConfigMapTheOperatorDidNotCreateIsTakenOverAndSaidOnce(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	agent.UID = testPinnedBasesAgentUID
	r, cl := newSplitReconciler(t, agent, foreignPinnedBasesConfigMap(agent.Namespace))
	recorder := record.NewFakeRecorder(testPinnedBasesRecorderBuffer)
	r.Recorder = recorder

	logged := reconcileBrokerForTakeover(t, r, agent)
	if len(logged) != 1 {
		t.Fatalf("the takeover logged %d lines, want 1: %q", len(logged), logged)
	}
	for _, want := range []string{
		`"configMap"="test-ns/` + testPinnedBasesConfigMap + `"`,
		`"key"="` + testPinnedBasesKey + `"`,
		`"owner"="test-ns/test-agent"`,
		`"keyOverwritten"=true`,
		`"deletedWithLastBase"=true`,
	} {
		if !strings.Contains(logged[0], want) {
			t.Errorf("the takeover's log line %q does not carry %s", logged[0], want)
		}
	}
	events := drainTakeoverEvents(recorder)
	if len(events) != 1 {
		t.Fatalf("the takeover recorded %d %s events, want 1: %q", len(events), testPinnedBasesTakenOverReason, events)
	}
	if !strings.HasPrefix(events[0], "Warning "+testPinnedBasesTakenOverReason+" ") {
		t.Errorf("the takeover's event is %q, want a Warning %s", events[0], testPinnedBasesTakenOverReason)
	}
	for _, want := range []string{
		"test-ns/" + testPinnedBasesConfigMap,
		"which this PlatformAgent did not control (the operator did not create it, or its owner reference was removed)",
		testPinnedBasesKey + " key is overwritten",
		"the PlatformAgent is now its owner",
		"deleted when the last baseBranch is removed",
	} {
		if !strings.Contains(events[0], want) {
			t.Errorf("the takeover's event %q does not say %q", events[0], want)
		}
	}
	cm := getPinnedBasesConfigMap(t, cl)
	if got, want := cm.Data[testPinnedBasesKey], pinnedBasesJSON(agent); got != want {
		t.Errorf("key %s is %q after the takeover, want the operator's list %q", testPinnedBasesKey, got, want)
	}
	if !metav1.IsControlledBy(cm, agent) {
		t.Errorf("the PlatformAgent does not control the ConfigMap after the takeover: %v", cm.OwnerReferences)
	}

	for pass := 2; pass <= 3; pass++ {
		logged := reconcileBrokerForTakeover(t, r, agent)
		if events := drainTakeoverEvents(recorder); len(events) != 0 || len(logged) != 0 {
			t.Errorf("pass %d, on a ConfigMap the PlatformAgent controls, recorded %q and logged %q", pass, events, logged)
		}
	}
}

// TestThePinnedBasesConfigMapTheOperatorWroteRecordsNoTakeover: with nothing
// under the name the operator creates the ConfigMap, and with its own there
// it updates it. Neither is a takeover.
func TestThePinnedBasesConfigMapTheOperatorWroteRecordsNoTakeover(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	agent.UID = testPinnedBasesAgentUID
	r, cl := newSplitReconciler(t, agent)
	recorder := record.NewFakeRecorder(testPinnedBasesRecorderBuffer)
	r.Recorder = recorder

	if logged := reconcileBrokerForTakeover(t, r, agent); len(logged) != 0 {
		t.Errorf("creating the ConfigMap logged %q", logged)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 0 {
		t.Errorf("creating the ConfigMap recorded %q", events)
	}
	if cm := getPinnedBasesConfigMap(t, cl); !metav1.IsControlledBy(cm, agent) {
		t.Fatalf("the PlatformAgent does not control the ConfigMap it created: %v", cm.OwnerReferences)
	}
	// A changed base rewrites the operator's own object.
	agent.Spec.Integration.IntegrationSpec = gitopsIntegration("main")
	if logged := reconcileBrokerForTakeover(t, r, agent); len(logged) != 0 {
		t.Errorf("updating its own ConfigMap logged %q", logged)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 0 {
		t.Errorf("updating its own ConfigMap recorded %q", events)
	}
	if got, want := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey], pinnedBasesJSON(agent); got != want {
		t.Errorf("key %s is %q, want %q", testPinnedBasesKey, got, want)
	}
}

// TestWithNoBasePinnedAForeignConfigMapRecordsNoTakeover: the operator writes
// the ConfigMap only while a base is pinned, so with none it takes nothing
// over and says nothing.
func TestWithNoBasePinnedAForeignConfigMapRecordsNoTakeover(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration(""))
	agent.UID = testPinnedBasesAgentUID
	r, cl := newSplitReconciler(t, agent, foreignPinnedBasesConfigMap(agent.Namespace))
	recorder := record.NewFakeRecorder(testPinnedBasesRecorderBuffer)
	r.Recorder = recorder

	if logged := reconcileBrokerForTakeover(t, r, agent); len(logged) != 0 {
		t.Errorf("a pass with no base pinned logged %q", logged)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 0 {
		t.Errorf("a pass with no base pinned recorded %q", events)
	}
	if got := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey]; got != "theirs" {
		t.Errorf("the ConfigMap was changed with no base pinned: %q", got)
	}
}

// takeoverEnvtest is a reconciler on a real API server with the agent and its
// namespace created, and the pinned-bases ConfigMap rendered for an apply.
func takeoverEnvtest(t *testing.T) (*PlatformAgentReconciler, *record.FakeRecorder, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	// The apply needs the agent's name and UID and nothing of its spec.
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	mustCreate(ctx, t, cl, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}})
	mustCreate(ctx, t, cl, agent)
	recorder := record.NewFakeRecorder(testPinnedBasesRecorderBuffer)
	return &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}, recorder, agent
}

func renderedPinnedBasesConfigMap(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	t.Helper()
	cm := buildPinnedBasesConfigMap(agent, testPinnedBasesGoldenDocument)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		t.Fatalf("SetControllerReference: %v", err)
	}
	return cm
}

// TestTheAPIServerTakesOverAnUncontrolledPinnedBasesConfigMapEnvtest is the
// takeover on a real API server, whose apply is what merges the owner and
// the keys: the operator's key is overwritten, a key the operator does not
// write stays, the PlatformAgent becomes the controller, and the event is
// written once.
func TestTheAPIServerTakesOverAnUncontrolledPinnedBasesConfigMapEnvtest(t *testing.T) {
	r, recorder, agent := takeoverEnvtest(t)
	ctx := context.Background()
	mustCreate(ctx, t, r.Client, foreignPinnedBasesConfigMap(agent.Namespace))

	if err := r.applyPinnedBasesConfigMap(ctx, agent, renderedPinnedBasesConfigMap(t, r, agent)); err != nil {
		t.Fatalf("applyPinnedBasesConfigMap: %v", err)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 1 {
		t.Fatalf("the takeover recorded %d events, want 1: %q", len(events), events)
	}
	cm := getPinnedBasesConfigMap(t, r.Client)
	if got := cm.Data[testPinnedBasesKey]; got != testPinnedBasesGoldenDocument {
		t.Errorf("key %s is %q after the takeover, want %q", testPinnedBasesKey, got, testPinnedBasesGoldenDocument)
	}
	if got := cm.Data["someone"]; got != "else" {
		t.Errorf("a key the operator does not write is %q after the takeover, want it left", got)
	}
	if !metav1.IsControlledBy(cm, agent) {
		t.Errorf("the PlatformAgent does not control the ConfigMap after the takeover: %v", cm.OwnerReferences)
	}

	if err := r.applyPinnedBasesConfigMap(ctx, agent, renderedPinnedBasesConfigMap(t, r, agent)); err != nil {
		t.Fatalf("applyPinnedBasesConfigMap, second pass: %v", err)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 0 {
		t.Errorf("the second pass recorded %q", events)
	}
}

// TestAPinnedBasesConfigMapWithAnotherControllerIsNotTakenOverEnvtest: an
// object has one controller owner, so the API server refuses the apply that
// would add this PlatformAgent as a second. The apply's error is returned,
// the object is left as it was, and no event claims a takeover.
func TestAPinnedBasesConfigMapWithAnotherControllerIsNotTakenOverEnvtest(t *testing.T) {
	r, recorder, agent := takeoverEnvtest(t)
	ctx := context.Background()
	held := foreignPinnedBasesConfigMap(agent.Namespace)
	held.OwnerReferences = []metav1.OwnerReference{{
		APIVersion: "v1", Kind: "ConfigMap", Name: "another-owner", UID: testPinnedBasesOtherOwnerUID,
		Controller: ptr.To(true),
	}}
	mustCreate(ctx, t, r.Client, held)

	err := r.applyPinnedBasesConfigMap(ctx, agent, renderedPinnedBasesConfigMap(t, r, agent))
	if err == nil {
		t.Fatalf("the apply onto a ConfigMap with another controller succeeded")
	}
	if !apierrors.IsInvalid(err) {
		t.Errorf("the apply failed with %v, want the API server's Invalid for a second controller", err)
	}
	if events := drainTakeoverEvents(recorder); len(events) != 0 {
		t.Errorf("a refused apply recorded a takeover: %q", events)
	}
	cm := getPinnedBasesConfigMap(t, r.Client)
	if got := cm.Data[testPinnedBasesKey]; got != "theirs" {
		t.Errorf("key %s is %q after the refused apply, want it left", testPinnedBasesKey, got)
	}
	if metav1.IsControlledBy(cm, agent) {
		t.Errorf("the PlatformAgent controls the ConfigMap after the refused apply")
	}
}
