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
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A console is removed (#8701). These tests hold the operator to
// removing what an older release rendered for it, to rendering nothing for it
// now, and to keeping its bus login's name reserved.

// retiredConsoleHarness runs one PlatformAgent on a fake client seeded with
// whatever an older release left behind.
type retiredConsoleHarness struct {
	t      *testing.T
	ctx    context.Context
	scheme *runtime.Scheme
	cl     client.Client
	r      *PlatformAgentReconciler
	agent  *agentv1alpha1.PlatformAgent
}

func newRetiredConsoleHarness(t *testing.T, seed func(agent *agentv1alpha1.PlatformAgent, scheme *runtime.Scheme) []client.Object) *retiredConsoleHarness {
	t.Helper()
	scheme := setupScheme()
	agent := a2aTestAgent()
	objs := []client.Object{agent}
	if seed != nil {
		objs = append(objs, seed(agent, scheme)...)
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	return &retiredConsoleHarness{t: t, ctx: context.Background(), scheme: scheme, cl: cl, r: &PlatformAgentReconciler{Client: cl, Scheme: scheme}, agent: agent}
}

// reconcile runs n passes (the first adds the finalizer).
func (h *retiredConsoleHarness) reconcile(n int) {
	h.t.Helper()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: h.agent.Name, Namespace: h.agent.Namespace}}
	for i := 0; i < n; i++ {
		if _, err := h.r.Reconcile(h.ctx, req); err != nil {
			h.t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
}

// stored is the PlatformAgent as the fake API server holds it.
func (h *retiredConsoleHarness) stored() *agentv1alpha1.PlatformAgent {
	h.t.Helper()
	var pa agentv1alpha1.PlatformAgent
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
		h.t.Fatal(err)
	}
	return &pa
}

// present reports which of the console's three objects exist.
func (h *retiredConsoleHarness) present() (deployment, service, fence bool) {
	h.t.Helper()
	name := types.NamespacedName{Name: a2aConsoleName(h.agent), Namespace: h.agent.Namespace}
	fenceName := types.NamespacedName{Name: a2aConsoleNetpolName(h.agent), Namespace: h.agent.Namespace}
	return h.cl.Get(h.ctx, name, &appsv1.Deployment{}) == nil,
		h.cl.Get(h.ctx, name, &corev1.Service{}) == nil,
		h.cl.Get(h.ctx, fenceName, &networkingv1.NetworkPolicy{}) == nil
}

// olderReleasesConsole is what a release that ran the console left: its
// Deployment, Service and fence, each controlled by the PlatformAgent when
// owned is true.
func olderReleasesConsole(t *testing.T, owned bool) func(*agentv1alpha1.PlatformAgent, *runtime.Scheme) []client.Object {
	return func(agent *agentv1alpha1.PlatformAgent, scheme *runtime.Scheme) []client.Object {
		meta := func(name string) metav1.ObjectMeta {
			return metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: map[string]string{"app": a2aConsoleName(agent)}}
		}
		objs := []client.Object{
			&appsv1.Deployment{ObjectMeta: meta(a2aConsoleName(agent))},
			&corev1.Service{ObjectMeta: meta(a2aConsoleName(agent))},
			&networkingv1.NetworkPolicy{ObjectMeta: meta(a2aConsoleNetpolName(agent))},
		}
		if owned {
			for _, obj := range objs {
				if err := ctrl.SetControllerReference(agent, obj, scheme); err != nil {
					t.Fatal(err)
				}
			}
		}
		return objs
	}
}

// consolePod is a console server pod still terminating.
func consolePod(agent *agentv1alpha1.PlatformAgent) *corev1.Pod {
	return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: a2aConsoleName(agent) + "-abc", Namespace: agent.Namespace,
		Labels: map[string]string{"app": a2aConsoleName(agent)},
	}}
}

// An upgrade from a release that ran the console removes its Deployment,
// Service and fence, and the A2AConsole condition that release wrote.
func TestAnUpgradeRemovesTheRetiredA2AConsole(t *testing.T) {
	h := newRetiredConsoleHarness(t, olderReleasesConsole(t, true))
	pa := h.stored()
	meta.SetStatusCondition(&pa.Status.Conditions, metav1.Condition{
		Type: a2aConsoleCondition, Status: metav1.ConditionFalse, Reason: "NetworkPolicyNotEnforced", Message: "from an older release",
	})
	if err := h.cl.Status().Update(h.ctx, pa); err != nil {
		t.Fatal(err)
	}

	h.reconcile(2)

	if dep, svc, fence := h.present(); dep || svc || fence {
		t.Errorf("after the upgrade: console Deployment %v, Service %v, fence %v; want none", dep, svc, fence)
	}
	if c := meta.FindStatusCondition(h.stored().Status.Conditions, a2aConsoleCondition); c != nil {
		t.Errorf("A2AConsole condition = %+v, want none", c)
	}
}

// A fresh install renders nothing for the console.
func TestANewInstallRendersNoA2AConsole(t *testing.T) {
	h := newRetiredConsoleHarness(t, nil)
	h.reconcile(2)
	if dep, svc, fence := h.present(); dep || svc || fence {
		t.Errorf("console Deployment %v, Service %v, fence %v; want none", dep, svc, fence)
	}
}

// The fence outlives the console's pods: Delete returns before a pod exits, so
// the fence waits for a later pass rather than leaving a terminating pod
// unfenced.
func TestTheRetiredConsoleFenceWaitsForItsPods(t *testing.T) {
	h := newRetiredConsoleHarness(t, func(agent *agentv1alpha1.PlatformAgent, scheme *runtime.Scheme) []client.Object {
		return append(olderReleasesConsole(t, true)(agent, scheme), consolePod(agent))
	})
	if err := h.r.removeRetiredA2AConsole(h.ctx, h.stored()); err != nil {
		t.Fatal(err)
	}
	if dep, svc, fence := h.present(); dep || svc || !fence {
		t.Errorf("with a pod left: console Deployment %v, Service %v, fence %v; want only the fence", dep, svc, fence)
	}

	if err := h.cl.Delete(h.ctx, consolePod(h.agent)); err != nil {
		t.Fatal(err)
	}
	if err := h.r.removeRetiredA2AConsole(h.ctx, h.stored()); err != nil {
		t.Fatal(err)
	}
	if _, _, fence := h.present(); fence {
		t.Error("the console's fence survived its last pod")
	}
}

// Objects under the console's names that the PlatformAgent doesn't control
// are someone else's, and are left alone.
func TestTheRetiredConsoleCleanupLeavesWhatItDoesntOwn(t *testing.T) {
	h := newRetiredConsoleHarness(t, olderReleasesConsole(t, false))
	h.reconcile(2)
	if dep, svc, fence := h.present(); !dep || !svc || !fence {
		t.Errorf("unowned console Deployment %v, Service %v, fence %v; want all three left", dep, svc, fence)
	}
}

// With nothing left to remove, the cleanup does nothing and returns no error,
// pass after pass.
func TestTheRetiredConsoleCleanupIsANoOpOnceDone(t *testing.T) {
	h := newRetiredConsoleHarness(t, nil)
	for i := 0; i < 2; i++ {
		if err := h.r.removeRetiredA2AConsole(h.ctx, h.stored()); err != nil {
			t.Fatalf("pass %d: %v", i+1, err)
		}
		if err := h.r.clearRetiredA2AConsoleCondition(h.ctx, h.stored()); err != nil {
			t.Fatalf("pass %d: %v", i+1, err)
		}
	}
}

// A refused pass (one that returns before reconcileA2A) still removes the
// retired console: the guardrails it does run take it down.
func TestARefusedPassStillRemovesTheRetiredConsole(t *testing.T) {
	h := newRetiredConsoleHarness(t, olderReleasesConsole(t, true))
	if err := h.r.reconcileAgentNetworkGuardrails(h.ctx, h.stored()); err != nil {
		t.Fatalf("guardrails: %v", err)
	}
	if dep, svc, fence := h.present(); dep || svc || fence {
		t.Errorf("after the guardrails alone: console Deployment %v, Service %v, fence %v; want none", dep, svc, fence)
	}
	if err := h.cl.Get(h.ctx, types.NamespacedName{Name: a2aConsoleName(h.agent), Namespace: h.agent.Namespace}, &appsv1.Deployment{}); !errors.IsNotFound(err) {
		t.Errorf("console Deployment: err = %v, want NotFound", err)
	}
}

// The console's bus login is gone, from the users and from auth_users (a name
// exempt from the callout with no user block is a nats-server error at every
// load), but its name stays reserved, so no narrowed pod can be named after it
// and take its inbox prefix.
func TestTheConsoleLoginIsWithheldButItsNameStaysReserved(t *testing.T) {
	agent := a2aTestAgent()
	conf := renderA2ANATSConf(agent, func(string) string { return "pw" }, &a2aCalloutKeys{IssuerPublic: "AISSUER", XKeyPublic: "XKEY"}, nil)
	if strings.Contains(conf, `user: "`+a2aConsoleConfUser+`"`) || strings.Contains(conf, `user: `+a2aConsoleConfUser+"\n") {
		t.Error("nats.conf admits the retired console's login")
	}
	if !strings.Contains(conf, `user: "`+a2aConsoleMCPUser+`"`) && !strings.Contains(conf, `user: `+a2aConsoleMCPUser+"\n") {
		t.Error("nats.conf lacks the MCP server's console-mcp login; only the console's should go")
	}
	if slices.Contains(strings.Split(renderA2AAuthUsers(agent), a2aAuthUsersSeparator), a2aConsoleConfUser) {
		t.Errorf("auth_users lists %q with its login withheld: %q", a2aConsoleConfUser, renderA2AAuthUsers(agent))
	}
	if !slices.Contains(strings.Split(renderA2AReservedPrincipals(agent), a2aReservedPrincipalsSeparator), a2aConsoleConfUser) {
		t.Errorf("the console's name is no longer a reserved principal: %q", renderA2AReservedPrincipals(agent))
	}
}

// The bus has no websocket listener: the console server was its only client.
// Not in nats.conf, the server's container ports, its Service or its fence.
func TestTheBusRendersNoWebsocketListener(t *testing.T) {
	const retiredWebsocketPort = 9222
	agent := a2aTestAgent()
	conf := renderA2ANATSConf(agent, func(string) string { return "pw" }, &a2aCalloutKeys{IssuerPublic: "AISSUER", XKeyPublic: "XKEY"}, nil)
	if strings.Contains(conf, "websocket {") || strings.Contains(conf, "allowed_origins") {
		t.Error("nats.conf still renders a websocket listener")
	}
	for _, replicas := range []int{1, 3} {
		for _, p := range a2aNATSContainerPorts(replicas) {
			if p.ContainerPort == retiredWebsocketPort || p.Name == "websocket" {
				t.Errorf("%d-server bus: container port %+v is the retired websocket listener", replicas, p)
			}
		}
	}
	for _, p := range buildA2ANATSService(agent).Spec.Ports {
		if p.Port == retiredWebsocketPort || p.Name == "websocket" {
			t.Errorf("bus Service port %+v is the retired websocket listener", p)
		}
	}
	for _, rule := range buildA2ANATSNetworkPolicy(agent).Spec.Ingress {
		for _, p := range rule.Ports {
			if p.Port != nil && p.Port.IntValue() == retiredWebsocketPort {
				t.Errorf("bus fence admits %d, the retired websocket listener", retiredWebsocketPort)
			}
		}
	}
}
