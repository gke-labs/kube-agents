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
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A console requires NetworkPolicy enforcement. These tests hold the
// operator to that on an install recorded as enforcing none
// (kubeagents.x-k8s.io/network-policy-enforcement: absent-accepted).

// consoleNetpolHarness runs full reconciles of one PlatformAgent on a fake
// client.
type consoleNetpolHarness struct {
	t     *testing.T
	ctx   context.Context
	cl    client.Client
	r     *PlatformAgentReconciler
	agent *agentv1alpha1.PlatformAgent
}

func newConsoleNetpolHarness(t *testing.T, annotation string) *consoleNetpolHarness {
	t.Helper()
	scheme := setupScheme()
	agent := a2aTestAgent()
	if annotation != "" {
		agent.Annotations = map[string]string{networkPolicyEnforcementAnnotation: annotation}
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	return &consoleNetpolHarness{t: t, ctx: context.Background(), cl: cl, r: &PlatformAgentReconciler{Client: cl, Scheme: scheme}, agent: agent}
}

// reconcile runs n passes (the first adds the finalizer).
func (h *consoleNetpolHarness) reconcile(n int) {
	h.t.Helper()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: h.agent.Name, Namespace: h.agent.Namespace}}
	for i := 0; i < n; i++ {
		if _, err := h.r.Reconcile(h.ctx, req); err != nil {
			h.t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
}

// setAnnotation sets (or, empty, removes) the enforcement record on the
// stored PlatformAgent.
func (h *consoleNetpolHarness) setAnnotation(value string) {
	h.t.Helper()
	var pa agentv1alpha1.PlatformAgent
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
		h.t.Fatal(err)
	}
	if value == "" {
		delete(pa.Annotations, networkPolicyEnforcementAnnotation)
	} else {
		if pa.Annotations == nil {
			pa.Annotations = map[string]string{}
		}
		pa.Annotations[networkPolicyEnforcementAnnotation] = value
	}
	if err := h.cl.Update(h.ctx, &pa); err != nil {
		h.t.Fatal(err)
	}
}

func (h *consoleNetpolHarness) consolePresent() (deployment, service bool) {
	h.t.Helper()
	name := types.NamespacedName{Name: a2aConsoleName(h.agent), Namespace: h.agent.Namespace}
	return h.cl.Get(h.ctx, name, &appsv1.Deployment{}) == nil, h.cl.Get(h.ctx, name, &corev1.Service{}) == nil
}

func (h *consoleNetpolHarness) condition() *metav1.Condition {
	h.t.Helper()
	var pa agentv1alpha1.PlatformAgent
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
		h.t.Fatal(err)
	}
	return meta.FindStatusCondition(pa.Status.Conditions, a2aConsoleCondition)
}

// natsConf is the rendered nats.conf.
func (h *consoleNetpolHarness) natsConf() string {
	h.t.Helper()
	var s corev1.Secret
	if err := h.cl.Get(h.ctx, types.NamespacedName{Name: a2aNATSConfigSecretName(h.agent), Namespace: h.agent.Namespace}, &s); err != nil {
		h.t.Fatalf("nats.conf Secret: %v", err)
	}
	return string(s.Data[a2aNATSConfKey])
}

// renderedConf is nats.conf as the operator would render it now for the
// stored PlatformAgent.
func (h *consoleNetpolHarness) renderedConf() string {
	h.t.Helper()
	var pa agentv1alpha1.PlatformAgent
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
		h.t.Fatal(err)
	}
	return renderA2ANATSConf(&pa, func(string) string { return "pw" }, &a2aCalloutKeys{IssuerPublic: "AISSUER", XKeyPublic: "XKEY"}, nil)
}

// hasConsoleUser is whether conf admits the console's login.
func hasConsoleUser(conf string) bool {
	return strings.Contains(conf, `user: "`+a2aConsoleConfUser+`"`) || strings.Contains(conf, `user: `+a2aConsoleConfUser+"\n")
}

// On an install recorded as enforcing no NetworkPolicy, no console server
// runs, the bus admits no console login, and the A2AConsole condition says
// why, naming the record.
func TestAnInstallWithoutNetworkPolicyRunsNoA2AConsole(t *testing.T) {
	for _, value := range []string{"absent-accepted", " Absent-Accepted "} {
		t.Run(value, func(t *testing.T) {
			h := newConsoleNetpolHarness(t, value)
			h.reconcile(2)
			if dep, svc := h.consolePresent(); dep || svc {
				t.Errorf("console Deployment present %v, Service present %v; want neither", dep, svc)
			}
			if hasConsoleUser(h.natsConf()) {
				t.Errorf("nats.conf admits the console login on an install without NetworkPolicy")
			}
			// The login goes, the name doesn't: a narrowed pod may still not
			// be named after the console, whose name is its inbox prefix.
			if !slices.Contains(strings.Split(renderA2AReservedPrincipals(h.agent), a2aReservedPrincipalsSeparator), a2aConsoleConfUser) {
				t.Errorf("the console's name is no longer a reserved principal: %q", renderA2AReservedPrincipals(h.agent))
			}
			c := h.condition()
			if c == nil || c.Status != metav1.ConditionFalse || c.Reason != a2aConsoleReasonNetworkPolicyRequired ||
				!strings.Contains(c.Message, "requires NetworkPolicy enforcement") || !strings.Contains(c.Message, networkPolicyEnforcementAnnotation) {
				t.Errorf("A2AConsole condition = %+v, want False/%s naming the record", c, a2aConsoleReasonNetworkPolicyRequired)
			}
		})
	}
}

// With enforcement (no record, or any other value install.sh writes), the
// console runs as before: Deployment, Service, the console login, and no
// A2AConsole condition.
func TestAnInstallWithNetworkPolicyRunsTheA2AConsoleAsBefore(t *testing.T) {
	for _, value := range []string{"", "enforced", "enabled-by-install"} {
		t.Run("record="+value, func(t *testing.T) {
			h := newConsoleNetpolHarness(t, value)
			h.reconcile(2)
			if dep, svc := h.consolePresent(); !dep || !svc {
				t.Errorf("console Deployment present %v, Service present %v; want both", dep, svc)
			}
			if !hasConsoleUser(h.natsConf()) {
				t.Errorf("nats.conf lacks the console login on an enforcing install")
			}
			if c := h.condition(); c != nil {
				t.Errorf("A2AConsole condition = %+v, want none", c)
			}
		})
	}
}

// An upgrade onto a recorded install removes the console the earlier release
// ran, and its login; dropping the record (the cluster gained enforcement and
// the installer re-ran) brings both back and clears the condition.
func TestTheA2AConsoleFollowsTheRecordBothWays(t *testing.T) {
	h := newConsoleNetpolHarness(t, "")
	h.reconcile(2)
	if dep, svc := h.consolePresent(); !dep || !svc {
		t.Fatalf("before the record: console Deployment %v, Service %v; want both", dep, svc)
	}

	h.setAnnotation(networkPolicyAbsentAccepted)
	h.reconcile(1)
	if dep, svc := h.consolePresent(); dep || svc {
		t.Errorf("after the record: console Deployment %v, Service %v; want neither", dep, svc)
	}
	// The running bus takes a changed config only once the auth callout has
	// rolled (a2aBusWaitsForCallout), which a fake client never does, so the
	// render is checked: the config the bus is handed next has no console
	// login.
	if hasConsoleUser(h.renderedConf()) {
		t.Errorf("after the record: the bus config rendered for it admits the console login")
	}
	if c := h.condition(); c == nil || c.Reason != a2aConsoleReasonNetworkPolicyRequired {
		t.Errorf("after the record: A2AConsole condition = %+v", c)
	}

	h.setAnnotation("")
	h.reconcile(1)
	if dep, svc := h.consolePresent(); !dep || !svc {
		t.Errorf("after the record is cleared: console Deployment %v, Service %v; want both", dep, svc)
	}
	if !hasConsoleUser(h.renderedConf()) {
		t.Errorf("after the record is cleared: the bus config rendered for it lacks the console login")
	}
	if c := h.condition(); c != nil {
		t.Errorf("after the record is cleared: A2AConsole condition = %+v, want none", c)
	}
}

// A console Deployment the PlatformAgent doesn't control (someone else's) is
// left alone on a recorded install.
func TestTheRefusalLeavesAConsoleItDoesntOwn(t *testing.T) {
	h := newConsoleNetpolHarness(t, networkPolicyAbsentAccepted)
	foreign := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: a2aConsoleName(h.agent), Namespace: h.agent.Namespace}}
	if err := h.cl.Create(h.ctx, foreign); err != nil {
		t.Fatal(err)
	}
	h.reconcile(2)
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(foreign), &appsv1.Deployment{}); errors.IsNotFound(err) {
		t.Errorf("the refusal deleted a console Deployment the PlatformAgent doesn't control")
	}
}

// The withheld console login leaves auth_users too: a name exempt from the
// callout with no user block is a nats-server error at every load.
func TestTheWithheldConsoleLoginLeavesTheAuthUsers(t *testing.T) {
	agent := a2aTestAgent()
	agent.Annotations = map[string]string{networkPolicyEnforcementAnnotation: networkPolicyAbsentAccepted}
	if slices.Contains(strings.Split(renderA2AAuthUsers(agent), a2aAuthUsersSeparator), a2aConsoleConfUser) {
		t.Errorf("auth_users lists %q with its login withheld: %q", a2aConsoleConfUser, renderA2AAuthUsers(agent))
	}
	if !slices.Contains(strings.Split(renderA2AAuthUsers(a2aTestAgent()), a2aAuthUsersSeparator), a2aConsoleConfUser) {
		t.Errorf("auth_users lacks %q on an enforcing install", a2aConsoleConfUser)
	}
}

// A console Service left behind after its Deployment is gone is removed too.
func TestTheRefusalRemovesAConsoleServiceLeftAlone(t *testing.T) {
	h := newConsoleNetpolHarness(t, "")
	h.reconcile(2)
	name := types.NamespacedName{Name: a2aConsoleName(h.agent), Namespace: h.agent.Namespace}
	dep := &appsv1.Deployment{}
	if err := h.cl.Get(h.ctx, name, dep); err != nil {
		t.Fatal(err)
	}
	if err := h.cl.Delete(h.ctx, dep); err != nil {
		t.Fatal(err)
	}
	if err := h.r.removeA2AConsole(h.ctx, func() *agentv1alpha1.PlatformAgent {
		var pa agentv1alpha1.PlatformAgent
		if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
			t.Fatal(err)
		}
		return &pa
	}()); err != nil {
		t.Fatal(err)
	}
	if err := h.cl.Get(h.ctx, name, &corev1.Service{}); !errors.IsNotFound(err) {
		t.Errorf("the console Service survived with its Deployment already gone (err=%v)", err)
	}
}

// The Warning event goes out once, when the condition is first stored, not on
// every pass.
func TestTheA2AConsoleWarningGoesOutOnce(t *testing.T) {
	h := newConsoleNetpolHarness(t, networkPolicyAbsentAccepted)
	rec := record.NewFakeRecorder(50)
	h.r.Recorder = rec
	h.reconcile(4)
	n := 0
	for len(rec.Events) > 0 {
		if e := <-rec.Events; strings.Contains(e, a2aConsoleReasonNetworkPolicyRequired) {
			n++
		}
	}
	if n != 1 {
		t.Errorf("%d %s events over four passes, want 1", n, a2aConsoleReasonNetworkPolicyRequired)
	}
}

// A refused pass (one that returns before reconcileA2A) still removes a
// console left running on an install recorded as enforcing none: the
// guardrails it does run take it down, so the condition never claims a
// removal that didn't happen.
func TestARefusedPassStillRemovesTheConsole(t *testing.T) {
	h := newConsoleNetpolHarness(t, "")
	h.reconcile(2)
	h.setAnnotation(networkPolicyAbsentAccepted)
	var pa agentv1alpha1.PlatformAgent
	if err := h.cl.Get(h.ctx, client.ObjectKeyFromObject(h.agent), &pa); err != nil {
		t.Fatal(err)
	}
	if err := h.r.reconcileAgentNetworkGuardrails(h.ctx, &pa); err != nil {
		t.Fatalf("guardrails: %v", err)
	}
	if dep, svc := h.consolePresent(); dep || svc {
		t.Errorf("after the guardrails alone: console Deployment %v, Service %v; want neither", dep, svc)
	}
}
