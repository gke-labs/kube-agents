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

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The RunClaims condition's Enabled message, as a real API server stores it
// on the PlatformAgent's status: with the session cluster view off, it says
// chat turns carry the interactive claim only on the session route with the
// view on (#9806); turned on, the note goes and the condition stays Enabled.
func TestTheRunClaimsChatNoteIsStoredOnTheStatus(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	cl, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	runClaimsTestEnv(t, runClaimsTestOperator)
	agent := runClaimsTestAgent(ptr.To(true))
	agent.Spec.Harness.Tuning.DefaultRoute = ptr.To(agentv1alpha1.DefaultRouteSession)
	agent.Spec.Harness.ClusterName, agent.Spec.Harness.Location, agent.Spec.Harness.ProjectID = "c", "l", "p"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}}); err != nil {
		t.Fatal(err)
	}
	if err := cl.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16)}
	stored := func() *metav1.Condition {
		t.Helper()
		if err := r.syncRunClaims(ctx, agent); err != nil {
			t.Fatal(err)
		}
		live := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), live); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(live.Status.Conditions, runClaimsCondition)
	}
	const note = "chat turns carry the interactive claim only on the session default route with the session cluster view on"

	t.Setenv(a2aSessionClusterViewEnvVar, "false")
	c := stored()
	if c == nil || c.Status != metav1.ConditionTrue || c.Reason != runClaimsReasonEnabled || !strings.Contains(c.Message, note) {
		t.Fatalf("view off: stored condition %+v, want Enabled with the note", c)
	}
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	c = stored()
	if c == nil || c.Reason != runClaimsReasonEnabled || strings.Contains(c.Message, note) {
		t.Fatalf("view on: stored condition %+v, want Enabled without the note", c)
	}
}
