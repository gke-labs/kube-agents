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

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestTheCreatorPolicyLeavesTheCreatorToTheOperator runs the shipped creator
// policy in a real API server (#5624). Anyone but the operator is refused when
// a write would set or change either creator annotation, or would change a
// schedule's spec (spec.suspend aside) while keeping a creator. Removing the
// creator, pausing, annotating run-now and writing a schedule with no creator
// all pass, and the operator may do anything; the other install path's
// operator name is not exempt.
func TestTheCreatorPolicyLeavesTheCreatorToTheOperator(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ns := agentScheduleBuiltinPolicyNamespace
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	for _, sa := range []string{agentScheduleBuiltinPolicyOperator, "kubeagents-controller", "schedule-writer"} {
		// kube-agents-operator-sa is the chart's operator name, which this
		// file (the kustomize path's) doesn't exempt.
		mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
	}
	// Every identity may write schedules, so only the policy tells them apart.
	mustCreate(ctx, t, admin, &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: ns},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"agentschedules"},
			Verbs: []string{"get", "create", "update", "patch"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: ns},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "schedules"},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: agentScheduleBuiltinPolicyOperator, Namespace: ns},
			{Kind: "ServiceAccount", Name: "kubeagents-controller", Namespace: ns},
			{Kind: "ServiceAccount", Name: "schedule-writer", Namespace: ns},
		},
	})
	// The policy takes this namespace's ScheduleRunners as its param (#9233)
	// and denies without it. This namespace has no PlatformAgent, so the list
	// the operator writes, and checks, is empty: no gateway is listed here.
	mustCreate(ctx, t, admin, testRunners(ns))
	applyAdmissionPolicyFile(ctx, t, admin, agentScheduleCreatorPolicyFile)
	// As the API server stores them, defaults and all, the operator reads the
	// policy and binding as in place: creatorPolicyInPlace on the real objects.
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	if inPlace, why, err := creatorPolicyInPlace(ctx, true, admin, self, "kubeagents-system"); err != nil || inPlace == "" {
		t.Fatalf("the stored creator policy reads as not in place: %s %v", why, err)
	}
	operator := impersonatedClientWith(t, cfg, scheme, ns, "kubeagents-controller")
	otherOperator := impersonatedClientWith(t, cfg, scheme, ns, agentScheduleBuiltinPolicyOperator)
	// The operator learns its own username from the API server, and that is
	// the identity the stored policy must exempt.
	asOperator := &AgentScheduleReconciler{Client: operator}
	if name, err := asOperator.operatorUsername(ctx); err != nil || name != testOperatorUsername {
		t.Fatalf("operatorUsername = %q, %v; want %q", name, err, testOperatorUsername)
	}
	if inPlace, why, err := creatorPolicyInPlace(ctx, true, admin, asOperator.operatorUsername, "kubeagents-system"); err != nil || inPlace == "" {
		t.Fatalf("run as the operator, the stored creator policy reads as not in place: %s %v", why, err)
	}
	asOther := &AgentScheduleReconciler{Client: otherOperator}
	if inPlace, _, err := creatorPolicyInPlace(ctx, true, admin, asOther.operatorUsername, "kubeagents-system"); err != nil || inPlace != "" {
		t.Fatalf("run as an operator the policy doesn't exempt, it reads as in place (%v)", err)
	}
	writer := impersonatedClientWith(t, cfg, scheme, ns, "schedule-writer")

	schedule := func(name string, ann map[string]string) *agentv1alpha1.AgentSchedule {
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns, Annotations: ann,
				Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}},
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule: "0 * * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Prompt: "Run the audit.",
			},
		}
	}
	stamped := func() map[string]string {
		ann := creator("slack", testCreatorSubject)
		ann[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "the-live-policy-uid"
		return ann
	}
	refusedWith := func(err error, want, what string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v, want the policy's refusal (%q)", what, err, want)
		}
	}
	const setRefusal, specRefusal = "may set or change an AgentSchedule's kubeagents.x-k8s.io/created-by-backend", "must remove its kubeagents.x-k8s.io/created-by-backend"
	allowed := func(err error, what string) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: %v", what, err)
		}
	}

	// The policy takes a moment to be enforced after it's stored.
	deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
	for {
		err := writer.Create(ctx, schedule("probe", stamped()))
		if err != nil && strings.Contains(err.Error(), setRefusal) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, schedule("probe", nil))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", agentScheduleBuiltinPolicyActivation, err)
		}
		time.Sleep(250 * time.Millisecond)
	}

	// Create.
	refusedWith(writer.Create(ctx, schedule("w-both", stamped())), setRefusal, "a writer's create naming a creator")
	refusedWith(writer.Create(ctx, schedule("w-backend", creator("slack", ""))), setRefusal, "a writer's create naming a backend")
	refusedWith(writer.Create(ctx, schedule("w-subject", creator("", testCreatorSubject))), setRefusal, "a writer's create naming a subject")
	refusedWith(writer.Create(ctx, schedule("w-blank", map[string]string{agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation: ""})), setRefusal,
		"a writer's create with a blank creator subject")
	refusedWith(writer.Create(ctx, schedule("w-provenance", map[string]string{agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation: "some-uid"})), setRefusal,
		"a writer's create naming a provenance")
	allowed(writer.Create(ctx, schedule("w-none", nil)), "a writer's schedule with no creator")
	allowed(operator.Create(ctx, schedule("stamped", stamped())), "the operator's schedule with a creator")
	allowed(operator.Create(ctx, schedule("stamped-k", stamped())), "the operator's second schedule with a creator")
	refusedWith(otherOperator.Create(ctx, schedule("other-op", stamped())), setRefusal, "another install path's operator naming a creator")
	withDeadline := schedule("stamped-d", stamped())
	withDeadline.Spec.ActiveDeadlineSeconds = ptr.To[int64](900)
	allowed(operator.Create(ctx, withDeadline), "the operator's schedule with a creator and a deadline")

	update := func(c client.Client, name string, mutate func(*agentv1alpha1.AgentSchedule)) error {
		var s agentv1alpha1.AgentSchedule
		if err := admin.Get(ctx, client.ObjectKey{Namespace: ns, Name: name}, &s); err != nil {
			t.Fatal(err)
		}
		if s.Annotations == nil {
			s.Annotations = map[string]string{}
		}
		mutate(&s)
		return c.Update(ctx, &s)
	}

	// A schedule with no creator: anyone may write it, but not give it one.
	allowed(update(writer, "w-none", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "Run it differently." }),
		"a writer editing a schedule with no creator")
	refusedWith(update(writer, "w-none", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedByBackendAnnotation] = "slack"
		s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = testCreatorSubject
	}), setRefusal, "a writer adopting a schedule as its creator")

	// A stamped schedule.
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "hmac:ffffffffffffffffffffffffffffffff"
	}), setRefusal, "a writer changing the creator's subject")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedByBackendAnnotation] = "gchat"
	}), setRefusal, "a writer changing the creator's backend")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "another-policy-uid"
	}), setRefusal, "a writer changing a stamped schedule's provenance")
	refusedWith(update(writer, "w-none", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "the-live-policy-uid"
	}), setRefusal, "a writer stamping a provenance on a schedule with no creator")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Do something else as them."
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation)
	}), specRefusal, "a writer rewriting a stamped schedule and clearing the creator but not its provenance")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "Do something else as them." }),
		specRefusal, "a writer rewriting what a stamped schedule runs")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Schedule = "30 * * * *" }),
		specRefusal, "a writer moving a stamped schedule's time")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Do something else as them."
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
	}), specRefusal, "a writer rewriting a stamped schedule and clearing half its creator")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.ActiveDeadlineSeconds = ptr.To[int64](900) }),
		specRefusal, "a writer changing a stamped schedule's deadline")
	refusedWith(update(writer, "stamped-d", func(s *agentv1alpha1.AgentSchedule) { s.Spec.ActiveDeadlineSeconds = nil }),
		specRefusal, "a writer removing a stamped schedule's deadline")
	allowed(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true }),
		"a writer pausing a stamped schedule")
	allowed(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = false }),
		"a writer resuming a stamped schedule")
	// Run-now on a schedule that names a creator fires it at the creator's
	// tier, so only the operator or an admin may add or change it; anyone
	// may clear it. A built-in or creatorless schedule's run-now is anyone's.
	const runNowRefusal = "may add or change kubeagents.x-k8s.io/run-now"
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
	}), runNowRefusal, "a writer asking a stamped schedule to run now")
	allowed(update(operator, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
	}), "the operator asking a stamped schedule to run now")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t2"
	}), runNowRefusal, "a writer changing a stamped schedule's run-now token")
	allowed(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Suspend = true }),
		"a writer pausing a stamped schedule that carries a run-now token")
	allowed(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Suspend = false
		delete(s.Annotations, agentv1alpha1.AgentScheduleRunNowAnnotation)
	}), "a writer clearing a stamped schedule's run-now token")
	refusedWith(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation)
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation)
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t9"
	}), runNowRefusal, "a writer clearing the creator and asking it to run now in one write")
	allowed(update(admin, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t3"
	}), "an admin (system:masters) asking a stamped schedule to run now")
	allowed(update(writer, "w-none", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
	}), "a writer asking a schedule with no creator to run now")
	builtin := schedule("builtin-like", nil)
	builtin.Labels[agentv1alpha1.AgentScheduleOriginLabel] = agentv1alpha1.AgentScheduleOriginBuiltin
	allowed(operator.Create(ctx, builtin), "the operator's built-in schedule")
	allowed(update(writer, "builtin-like", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "t1"
	}), "a writer asking a built-in schedule to run now")
	allowed(update(operator, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "The operator's change." }),
		"the operator changing a stamped schedule's spec")
	allowed(update(writer, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Mine now, with no one's tier."
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation)
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation)
	}), "a writer rewriting a stamped schedule and clearing its creator and provenance")
	allowed(update(writer, "stamped-k", func(s *agentv1alpha1.AgentSchedule) {
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation)
	}), "a writer clearing half a creator without other change")
}
