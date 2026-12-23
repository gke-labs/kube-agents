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

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestTheRunnersCreatorPolicyLetsOnlyThisNamespacesGatewayRunNow runs the
// shipped creator policy (ScheduleRunners as its param, #9233) in a
// real API server, with the operator writing each namespace's list first.
//
//   - The namespace's gateway may set a creator's schedule's run-now, by a
//     change to run-now alone; another writer, a name-alike ServiceAccount
//     and another namespace's gateway may not.
//   - The creator stamp: the namespace's gateway may set a creator and its
//     provenance on CREATE, and change a creator's schedule's spec while every
//     creator key stays as it was; it can't change or drop a creator on
//     UPDATE. Anyone else, another namespace's gateway included, may do none
//     of it. A stale provenance is admitted but never counts (NeedsAdoption).
//   - Deny without a param: a namespace with no PlatformAgent (no list) has
//     every AgentSchedule write refused, the operator's own included: the API
//     server looks the param up before it evaluates the match condition that
//     exempts the operator. The list itself, not an AgentSchedule, is always
//     writable, so the operator writes it first; once it reconciles an agent
//     there, schedules are admitted. That agent is newer than the first
//     namespace's, so it is parked in the cluster: its list names no one, and
//     its gateway may not run a schedule now.
//   - Allow without a param (the shape rejected): the binding is a no-op for
//     that request, and a writer forges a creator. This is why the shipped
//     binding denies.
func TestTheRunnersCreatorPolicyLetsOnlyThisNamespacesGatewayRunNow(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const (
		ns, other, fresh, open = agentScheduleBuiltinPolicyNamespace, "team-b", "team-fresh", "team-open"
		agentName              = "platform-agent"
		operatorSA, writerSA   = "kubeagents-controller", "schedule-writer"
	)
	gatewaySA := a2aGatewayName(&agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: agentName}})
	nameAlikeSA := gatewaySA + "2"
	for _, n := range []string{ns, other, fresh, open} {
		mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: n}})
		// The gateway's own account is created with its agent, below.
		for _, sa := range []string{writerSA, nameAlikeSA} {
			mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: n}})
		}
		// Every identity may write schedules here, the other namespace's
		// gateway included, so only the policy tells them apart.
		mustCreate(ctx, t, admin, &rbacv1.Role{
			ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: n},
			Rules: []rbacv1.PolicyRule{{
				APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"agentschedules"},
				Verbs: []string{"get", "create", "update", "patch"},
			}},
		})
		mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
			ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: n},
			RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "schedules"},
			Subjects: []rbacv1.Subject{
				{Kind: "ServiceAccount", Name: operatorSA, Namespace: ns},
				{Kind: "ServiceAccount", Name: gatewaySA, Namespace: n},
				{Kind: "ServiceAccount", Name: writerSA, Namespace: n},
				{Kind: "ServiceAccount", Name: nameAlikeSA, Namespace: n},
				{Kind: "ServiceAccount", Name: gatewaySA, Namespace: other},
			},
		})
	}
	mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: operatorSA, Namespace: ns}})

	agent := func(namespace string) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: agentName, Namespace: namespace},
			Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
				ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
			}},
		}
	}
	reconciler := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme}
	// An agent and its A2A gateway as the operator renders it: the
	// Deployment and its pod's ServiceAccount, both controlled by the agent.
	withGateway := func(n string) {
		a := agent(n)
		mustCreate(ctx, t, admin, a)
		for _, obj := range renderedGateway(a) {
			obj.SetOwnerReferences([]metav1.OwnerReference{*metav1.NewControllerRef(a, agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))})
			mustCreate(ctx, t, admin, obj)
		}
		if err := reconciler.reconcileScheduleRunners(ctx, n); err != nil {
			t.Fatal(err)
		}
	}
	for _, n := range []string{ns, other} {
		withGateway(n)
	}

	applyAdmissionPolicyFile(ctx, t, admin, agentScheduleCreatorPolicyFile)
	var storedPolicy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := admin.Get(ctx, client.ObjectKey{Name: agentScheduleCreatorPolicyName}, &storedPolicy); err != nil {
		t.Fatal(err)
	}
	livePolicyUID := string(storedPolicy.UID)
	// As the API server stores them, the operator reads the runners shape as
	// in place in a namespace whose list it wrote.
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	if uid, why, err := creatorPolicyInPlace(ctx, true, admin, self, ns); err != nil || uid == "" {
		t.Fatalf("the stored runners policy reads as not in place: %s %v", why, err)
	}
	if uid, _, err := creatorPolicyInPlace(ctx, true, admin, self, fresh); err != nil || uid != "" {
		t.Fatalf("in a namespace with no list the runners policy reads as in place (%v)", err)
	}

	as := func(namespace, sa string) client.Client { return impersonatedClientWith(t, cfg, scheme, namespace, sa) }
	operator := as(ns, operatorSA)
	gateway, writer, nameAlike, otherGateway := as(ns, gatewaySA), as(ns, writerSA), as(ns, nameAlikeSA), as(other, gatewaySA)

	schedule := func(namespace, name string, ann map[string]string) *agentv1alpha1.AgentSchedule {
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, Annotations: ann,
				Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}},
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule: "0 * * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Prompt: "Run the audit.",
			},
		}
	}
	stamped := func() map[string]string {
		ann := creator("slack", testCreatorSubject)
		ann[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = livePolicyUID
		return ann
	}
	const setRefusal, specRefusal, runNowRefusal = "may set or change an AgentSchedule's kubeagents.x-k8s.io/created-by-backend",
		"must remove its kubeagents.x-k8s.io/created-by-backend",
		"may add or change kubeagents.x-k8s.io/run-now"
	refusedWith := func(err error, want, what string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v, want the policy's refusal (%q)", what, err, want)
		}
	}
	allowed := func(err error, what string) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: %v", what, err)
		}
	}
	waitEnforced := func(namespace string) {
		t.Helper()
		deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
		probe := as(namespace, writerSA)
		for {
			// Enforced once the policy itself refuses: its own message, or its
			// binding's refusal for want of the list (a namespace with none).
			err := probe.Create(ctx, schedule(namespace, "probe", stamped()))
			if err != nil && (strings.Contains(err.Error(), setRefusal) || strings.Contains(err.Error(), "no params found")) {
				return
			}
			_ = admin.Delete(ctx, schedule(namespace, "probe", nil))
			if time.Now().After(deadline) {
				t.Fatalf("the policy was not enforced in %s within %s", namespace, agentScheduleBuiltinPolicyActivation)
			}
			time.Sleep(250 * time.Millisecond)
		}
	}
	waitEnforced(ns)
	update := func(c client.Client, namespace, name string, mutate func(*agentv1alpha1.AgentSchedule)) error {
		var s agentv1alpha1.AgentSchedule
		if err := admin.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &s); err != nil {
			t.Fatal(err)
		}
		if s.Annotations == nil {
			s.Annotations = map[string]string{}
		}
		mutate(&s)
		return c.Update(ctx, &s)
	}
	runNow := func(token string) func(*agentv1alpha1.AgentSchedule) {
		return func(s *agentv1alpha1.AgentSchedule) {
			s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = token
		}
	}

	allowed(operator.Create(ctx, schedule(ns, "stamped", stamped())), "the operator's schedule with a creator")

	// Who may run it now.
	refusedWith(update(writer, ns, "stamped", runNow("w1")), runNowRefusal, "a writer asking a stamped schedule to run now")
	refusedWith(update(nameAlike, ns, "stamped", runNow("n1")), runNowRefusal, "a name-alike ServiceAccount asking it to run now")
	refusedWith(update(otherGateway, ns, "stamped", runNow("o1")), runNowRefusal, "another namespace's gateway asking it to run now")
	allowed(update(gateway, ns, "stamped", runNow("g1")), "this namespace's gateway asking a stamped schedule to run now")
	allowed(update(gateway, ns, "stamped", runNow("g2")), "this namespace's gateway changing the run-now token")

	// The gateway, by a change beyond run-now.
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "g3"
		s.Annotations["example.com/note"] = "x"
	}), runNowRefusal, "the gateway's run-now with another annotation")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "g4"
		s.Labels["example.com/team"] = "x"
	}), runNowRefusal, "the gateway's run-now with a label change")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "g6"
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedByBackendAnnotation)
	}), runNowRefusal, "the gateway's run-now that also drops a creator annotation")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "hmac:ffffffffffffffffffffffffffffffff"
	}), setRefusal, "the gateway changing the creator")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "g5"
		s.Spec.Prompt = "Do something else as them."
	}), runNowRefusal, "the gateway changing the spec with a run-now")

	// The creator stamp on CREATE: this namespace's gateway alone.
	allowed(gateway.Create(ctx, schedule(ns, "gw-created", stamped())), "this namespace's gateway creating a schedule with a creator")
	refusedWith(writer.Create(ctx, schedule(ns, "w-created", stamped())), setRefusal, "a writer creating a schedule with a creator")
	refusedWith(nameAlike.Create(ctx, schedule(ns, "n-created", stamped())), setRefusal, "a name-alike creating a schedule with a creator")
	refusedWith(otherGateway.Create(ctx, schedule(ns, "o-created", stamped())), setRefusal, "another namespace's gateway creating a schedule with a creator here")
	withRunNow := stamped()
	withRunNow[agentv1alpha1.AgentScheduleRunNowAnnotation] = "c1"
	refusedWith(gateway.Create(ctx, schedule(ns, "gw-create-run", withRunNow)), runNowRefusal, "the gateway creating a creator's schedule that already asks to run now")
	refusedWith(update(gateway, ns, "gw-created", func(s *agentv1alpha1.AgentSchedule) {
		s.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "another-policy-uid"
	}), setRefusal, "the gateway moving a schedule's provenance by an update")

	// The schedule tool's confirmed create and update, in the exact shape the
	// gateway's commit writes (a2a/gateway/schedule_confirm.go): no origin
	// label, the three creator keys from the record, the content fields; then
	// an update of the content with every creator key kept.
	hookShape := schedule(ns, "hook-created", stamped())
	hookShape.Labels = nil
	hookShape.Spec.Delivery = agentv1alpha1.AgentScheduleDelivery{Mode: "chat"}
	hookShape.Spec.Parameters = map[string]string{"cluster": "prod"}
	allowed(gateway.Create(ctx, hookShape), "the gateway's confirmed create, as the commit writes it")
	allowed(update(gateway, ns, "hook-created", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "A confirmed new prompt."
		s.Spec.Delivery.Mode = "local"
	}), "the gateway's confirmed update, with the creator kept")

	// The gateway can't adopt: adding a creator to a creatorless schedule on
	// UPDATE is refused.
	allowed(writer.Create(ctx, schedule(ns, "plain", nil)), "a writer's schedule with no creator")
	refusedWith(update(gateway, ns, "plain", func(s *agentv1alpha1.AgentSchedule) {
		for k, v := range stamped() {
			s.Annotations[k] = v
		}
	}), setRefusal, "the gateway adding a creator to a creatorless schedule")

	// A spec change on UPDATE: this namespace's gateway, with every creator
	// key exactly as it was.
	allowed(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Run the audit, then summarize."
		delete(s.Annotations, agentv1alpha1.AgentScheduleRunNowAnnotation)
	}), "this namespace's gateway changing a creator's schedule's spec with the creator unchanged")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Run it as someone else."
		s.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "hmac:ffffffffffffffffffffffffffffffff"
	}), setRefusal, "the gateway changing the spec and the creator's subject")
	refusedWith(update(gateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) {
		s.Spec.Prompt = "Run it with half a creator."
		delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation)
	}), specRefusal, "the gateway changing the spec and dropping one creator key")
	refusedWith(update(writer, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "A writer's change." }),
		specRefusal, "a writer changing a creator's schedule's spec with the creator unchanged")
	refusedWith(update(otherGateway, ns, "stamped", func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt = "Another namespace's change." }),
		specRefusal, "another namespace's gateway changing a creator's schedule's spec here")

	// A stale provenance: admission bounds who may stamp a creator, not which
	// stamps count. The API server admits this namespace's gateway's create
	// with a provenance that isn't the live policy's uid; the reconciler
	// reads it NeedsAdoption and the submitter never submits it.
	staleAnn := stamped()
	staleAnn[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = "a-stale-policy-uid"
	allowed(gateway.Create(ctx, schedule(ns, "gw-stale", staleAnn)), "this namespace's gateway creating a schedule with a stale provenance")
	var stored agentv1alpha1.AgentSchedule
	if err := admin.Get(ctx, client.ObjectKey{Namespace: ns, Name: "gw-stale"}, &stored); err != nil {
		t.Fatal(err)
	}
	staleFixture := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		userScheduleMut(true)(s)
		s.Annotations = stored.Annotations
	})
	staleFixture.at(t, hourAt(0, 45))
	staleFixture.at(t, hourAt(1, 0))
	if cond := acceptedOf(t, staleFixture); cond == nil || cond.Reason != agentScheduleReasonNeedsAdoption {
		t.Errorf("the gateway's stale-provenance schedule reads Accepted = %+v, want NeedsAdoption", cond)
	}
	if n := len(staleFixture.gw.sends); n != 0 {
		t.Errorf("the gateway's stale-provenance schedule was submitted %d times, want never", n)
	}

	// Deny without a param: a namespace with no PlatformAgent.
	waitEnforced(fresh)
	freshWriter := as(fresh, writerSA)
	noParam := freshWriter.Create(ctx, schedule(fresh, "no-creator", nil))
	if noParam == nil {
		t.Error("with no list in its namespace, a writer's schedule with no creator was admitted; Deny should refuse it")
	} else {
		t.Logf("Deny with no param refuses a writer's creatorless schedule: %v", noParam)
	}
	// The param is looked up before the match condition is evaluated, so the
	// operator's own schedule write is refused too in a namespace with no
	// list: the operator must write the list before any schedule there.
	if err := operator.Create(ctx, schedule(fresh, "op-stamped", stamped())); err == nil {
		t.Error("with no list in its namespace, the operator's schedule was admitted; the API server was expected to look the param up first")
	} else {
		t.Logf("Deny with no param refuses the operator's own schedule too (param lookup before the match condition): %v", err)
	}

	// The operator reconciles an agent there, list first: then admitted.
	withGateway(fresh)
	if uid, why, err := creatorPolicyInPlace(ctx, true, admin, self, fresh); err != nil || uid == "" {
		t.Fatalf("after the list was written the runners policy reads as not in place: %s %v", why, err)
	}
	deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
	for {
		err := freshWriter.Create(ctx, schedule(fresh, "no-creator", nil))
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("after the list was written, a writer's creatorless schedule is still refused: %v", err)
		}
		time.Sleep(250 * time.Millisecond)
	}
	allowed(operator.Create(ctx, schedule(fresh, "op-stamped", stamped())), "the operator's stamped schedule once the list is there")
	// The fresh namespace's agent is newer than the first namespace's, so it
	// is parked in the cluster: its list is written but names no gateway, and
	// its gateway may not run a schedule now.
	var freshList agentv1alpha1.ScheduleRunners
	if err := admin.Get(ctx, client.ObjectKey{Namespace: fresh, Name: agentv1alpha1.ScheduleRunnersName}, &freshList); err != nil {
		t.Fatal(err)
	}
	if len(freshList.Spec.Usernames) != 0 {
		t.Fatalf("the list of a namespace whose agent is parked in the cluster names %v, want no one", freshList.Spec.Usernames)
	}
	refusedWith(update(as(fresh, gatewaySA), fresh, "op-stamped", runNow("f1")), runNowRefusal, "a cluster-parked namespace's gateway running a stamped schedule now")
	refusedWith(freshWriter.Create(ctx, schedule(fresh, "forged", stamped())), setRefusal, "a writer forging a creator once the list is there")

	// Allow without a param, the shape the binding must not take.
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := admin.Get(ctx, client.ObjectKey{Name: agentScheduleCreatorPolicyName}, &binding); err != nil {
		t.Fatal(err)
	}
	allow := admissionregistrationv1.AllowAction
	binding.Spec.ParamRef.ParameterNotFoundAction = &allow
	if err := admin.Update(ctx, &binding); err != nil {
		t.Fatal(err)
	}
	openWriter := as(open, writerSA)
	deadline = time.Now().Add(agentScheduleBuiltinPolicyActivation)
	var forged error
	for {
		forged = openWriter.Create(ctx, schedule(open, "forged", stamped()))
		if forged == nil || time.Now().After(deadline) {
			break
		}
		time.Sleep(250 * time.Millisecond)
	}
	if forged != nil {
		t.Errorf("with Allow and no list, a writer's forged creator was refused (%v); the binding was expected to be a no-op", forged)
	} else {
		t.Log("Allow with no param: the binding is a no-op for the request, and a writer forged a creator (rule 1 off); the shipped binding must deny")
	}
	if uid, _, err := creatorPolicyInPlace(ctx, true, admin, self, ns); err != nil || uid != "" {
		t.Errorf("a binding that allows a missing param reads as in place (%v)", err)
	}
}

// TestASkippedReleaseAdmitsSchedulesOnceTheListIsWritten is the upgrade that
// skips the release writing the list (N straight to N+2): the next release's
// policy and binding are in place, and the namespace has a PlatformAgent but
// no ScheduleRunners yet, as an N operator leaves it. Every schedule write is
// refused, the operator's own included, until the operator writes the list;
// then they're admitted. This is the window the step's fragment describes.
func TestASkippedReleaseAdmitsSchedulesOnceTheListIsWritten(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns, operatorSA, writerSA = agentScheduleBuiltinPolicyNamespace, "kubeagents-controller", "schedule-writer"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	for _, sa := range []string{operatorSA, writerSA} {
		mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
	}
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
			{Kind: "ServiceAccount", Name: operatorSA, Namespace: ns},
			{Kind: "ServiceAccount", Name: writerSA, Namespace: ns},
		},
	})
	mustCreate(ctx, t, admin, &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	})
	// The N+2 chart's policy, with no list in the namespace.
	applyAdmissionPolicyFile(ctx, t, admin, agentScheduleCreatorPolicyFile)
	var storedPolicy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := admin.Get(ctx, client.ObjectKey{Name: agentScheduleCreatorPolicyName}, &storedPolicy); err != nil {
		t.Fatal(err)
	}

	operator := impersonatedClientWith(t, cfg, scheme, ns, operatorSA)
	writer := impersonatedClientWith(t, cfg, scheme, ns, writerSA)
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
		ann[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] = string(storedPolicy.UID)
		return ann
	}
	const noParams = "no params found"

	// Wait for the policy, then: the operator's stamped schedule and a
	// writer's creatorless one are both refused for want of the list.
	deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
	var opErr error
	for {
		opErr = operator.Create(ctx, schedule("op-stamped", stamped()))
		if opErr != nil && strings.Contains(opErr.Error(), noParams) {
			break
		}
		if opErr == nil {
			_ = admin.Delete(ctx, schedule("op-stamped", nil))
		}
		if time.Now().After(deadline) {
			t.Fatalf("with no list, the operator's schedule was not refused within %s (last: %v)", agentScheduleBuiltinPolicyActivation, opErr)
		}
		time.Sleep(250 * time.Millisecond)
	}
	if err := writer.Create(ctx, schedule("w-none", nil)); err == nil || !strings.Contains(err.Error(), noParams) {
		t.Fatalf("with no list, a writer's creatorless schedule: %v, want the missing-param refusal", err)
	}
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	if uid, _, err := creatorPolicyInPlace(ctx, true, admin, self, ns); err != nil || uid != "" {
		t.Fatalf("with no list, the policy reads as in place (%v)", err)
	}

	// The N+2 operator rolls and writes the list first: admitted.
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	deadline = time.Now().Add(agentScheduleBuiltinPolicyActivation)
	for {
		opErr = operator.Create(ctx, schedule("op-stamped", stamped()))
		if opErr == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("after the list was written, the operator's schedule is still refused: %v", opErr)
		}
		time.Sleep(250 * time.Millisecond)
	}
	if err := writer.Create(ctx, schedule("w-none", nil)); err != nil {
		t.Errorf("after the list was written, a writer's creatorless schedule: %v", err)
	}
	if uid, why, err := creatorPolicyInPlace(ctx, true, admin, self, ns); err != nil || uid == "" {
		t.Errorf("after the list was written, the policy reads as not in place: %s %v", why, err)
	}
}

// TestAnOrphanedLastAgentReleasesItsSchedules is `kubectl delete
// --cascade=orphan` of a namespace's last PlatformAgent under the shipped
// creator policy. The binding refuses every AgentSchedule write in a
// namespace with no list, so the list must outlive the agent's deletion pass:
// while the agent object exists the operator keeps it (empty, since no agent
// is live), and the garbage collector's patch that drops the agent's owner
// reference from a built-in schedule is admitted, as is the operator's own
// write. Without the list the patch would be refused and the agent would
// stay Terminating. envtest runs no garbage collector, so the test makes its
// patch as its ServiceAccount.
func TestAnOrphanedLastAgentReleasesItsSchedules(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns, operatorSA, writerSA = agentScheduleBuiltinPolicyNamespace, "kubeagents-controller", "schedule-writer"
	const gcNS, gcSA = "kube-system", "generic-garbage-collector"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	for _, sa := range []string{operatorSA, writerSA} {
		mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
	}
	mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: gcSA, Namespace: gcNS}})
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
			{Kind: "ServiceAccount", Name: operatorSA, Namespace: ns},
			{Kind: "ServiceAccount", Name: writerSA, Namespace: ns},
			{Kind: "ServiceAccount", Name: gcSA, Namespace: gcNS},
		},
	})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: ns, Finalizers: []string{platformAgentFinalizer}},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	mustCreate(ctx, t, admin, agent)
	r := &PlatformAgentReconciler{Client: admin, APIReader: admin, Scheme: scheme}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	applyAdmissionPolicyFile(ctx, t, admin, agentScheduleCreatorPolicyFile)

	operator := impersonatedClientWith(t, cfg, scheme, ns, operatorSA)
	gc := impersonatedClientWith(t, cfg, scheme, gcNS, gcSA)
	writer := impersonatedClientWith(t, cfg, scheme, ns, writerSA)
	builtin := &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{Name: "compliance-audit", Namespace: ns,
			Labels:          map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
			OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(agent, agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))}},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule: "0 * * * *", ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Prompt: "Run the audit.",
		},
	}
	mustAllow(t, operator.Create(ctx, builtin), "the operator's built-in schedule")
	// The policy is enforced once a writer's forged creator is refused.
	deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
	for {
		probe := &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: "probe", Namespace: ns, Annotations: creator("slack", testCreatorSubject),
				Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}},
			Spec: builtin.Spec,
		}
		err := writer.Create(ctx, probe)
		if err != nil && strings.Contains(err.Error(), "may set or change an AgentSchedule's") {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, probe)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the creator policy was not enforced within %s (last: %v)", agentScheduleBuiltinPolicyActivation, err)
		}
		time.Sleep(250 * time.Millisecond)
	}

	// Orphan-cascade delete of the namespace's last agent; the operator's
	// deletion pass then runs the list's reconcile, as handleDeletion does.
	if err := admin.Delete(ctx, agent, client.PropagationPolicy(metav1.DeletePropagationOrphan)); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	var list agentv1alpha1.ScheduleRunners
	if err := admin.Get(ctx, client.ObjectKey{Namespace: ns, Name: agentv1alpha1.ScheduleRunnersName}, &list); err != nil {
		t.Fatalf("the list went while the last agent was terminating: %v", err)
	}
	if len(list.Spec.Usernames) != 0 {
		t.Fatalf("with no live agent the list names %v, want no one", list.Spec.Usernames)
	}

	// The garbage collector orphans the built-in schedule: admitted.
	var s agentv1alpha1.AgentSchedule
	if err := admin.Get(ctx, client.ObjectKeyFromObject(builtin), &s); err != nil {
		t.Fatal(err)
	}
	orphaned := s.DeepCopy()
	orphaned.OwnerReferences = nil
	if err := gc.Patch(ctx, orphaned, client.MergeFrom(&s)); err != nil {
		t.Fatalf("the garbage collector's orphaning patch was refused: %v", err)
	}
	// The operator's own write in that namespace: admitted.
	if err := admin.Get(ctx, client.ObjectKeyFromObject(builtin), &s); err != nil {
		t.Fatal(err)
	}
	s.Spec.Suspend = true
	if err := operator.Update(ctx, &s); err != nil {
		t.Fatalf("the operator's own write under a terminating last agent was refused: %v", err)
	}

	// The deletion completes once the finalizers are gone (the operator's,
	// and the garbage collector's orphan finalizer, here removed by hand).
	var gone agentv1alpha1.PlatformAgent
	if err := admin.Get(ctx, client.ObjectKeyFromObject(agent), &gone); err != nil {
		t.Fatal(err)
	}
	gone.Finalizers = nil
	if err := admin.Update(ctx, &gone); err != nil {
		t.Fatal(err)
	}
	deadline = time.Now().Add(10 * time.Second)
	for {
		err := admin.Get(ctx, client.ObjectKeyFromObject(agent), &gone)
		if apierrors.IsNotFound(err) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the agent is still there after its finalizers went: %v", err)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

func mustAllow(t *testing.T, err error, what string) {
	t.Helper()
	if err != nil {
		t.Errorf("%s: %v", what, err)
	}
}
