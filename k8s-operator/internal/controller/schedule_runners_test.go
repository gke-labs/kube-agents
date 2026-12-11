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
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentScheduleCreatorPolicyRunnersFile is the creator policy as the next
// release renders it, with ScheduleRunners as its param (#9233).
var agentScheduleCreatorPolicyRunnersFile = filepath.Join("testdata", "agentschedule-creator-policy-runners.yaml")

// runnersCreatorPolicy is the policy and binding in
// agentScheduleCreatorPolicyRunnersFile.
func runnersCreatorPolicy(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	raw, err := os.ReadFile(agentScheduleCreatorPolicyRunnersFile)
	if err != nil {
		t.Fatal(err)
	}
	var policy *admissionregistrationv1.ValidatingAdmissionPolicy
	var binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding
	dec := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), len(raw))
	for {
		u := &unstructured.Unstructured{}
		if err := dec.Decode(&u.Object); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		switch u.GetKind() {
		case "ValidatingAdmissionPolicy":
			policy = &admissionregistrationv1.ValidatingAdmissionPolicy{}
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, policy); err != nil {
				t.Fatal(err)
			}
		case "ValidatingAdmissionPolicyBinding":
			binding = &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}
			if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, binding); err != nil {
				t.Fatal(err)
			}
		}
	}
	if policy == nil || binding == nil {
		t.Fatalf("%s holds no policy and binding", agentScheduleCreatorPolicyRunnersFile)
	}
	policy.UID = testPolicyUID
	return policy, binding
}

// The next release's policy shape reads as in place, and its file's rules are
// the operator's constants word for word: the first two unchanged, the third
// today's run-now rule plus the runner alternative. Today's shape still reads
// as in place too, so either release's chart may sit beside this operator.
func TestTheRunnersCreatorPolicyShapeIsInPlace(t *testing.T) {
	p, b := runnersCreatorPolicy(t)
	if why := creatorPolicyLoosened(p, b, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the runners shape reads as loosened: %s", why)
	}
	if !creatorPolicyTakesRunners(p) {
		t.Fatal("the runners shape doesn't take ScheduleRunners")
	}
	rules := agentScheduleCreatorPolicyRunnerValidations()
	for i, v := range p.Spec.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(rules[i]) {
			t.Errorf("rule %d: the file reads\n%s\nthe operator\n%s", i+1, normalizeCEL(v.Expression), normalizeCEL(rules[i]))
		}
	}
	shipped, shippedBinding := shippedCreatorPolicy(t)
	for i := range 2 {
		if normalizeCEL(p.Spec.Validations[i].Expression) != normalizeCEL(shipped.Spec.Validations[i].Expression) {
			t.Errorf("rule %d differs from today's policy: the creator rules must not change", i+1)
		}
	}
	if why := creatorPolicyLoosened(shipped, shippedBinding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("today's shape reads as loosened: %s", why)
	}
}

// Any other mix of params reads as loosened: the runners shape is all three
// changes together or none.
func TestARunnersCreatorPolicyLoosenedIsNotInPlace(t *testing.T) {
	type pb = struct {
		p *admissionregistrationv1.ValidatingAdmissionPolicy
		b *admissionregistrationv1.ValidatingAdmissionPolicyBinding
	}
	allow := admissionregistrationv1.AllowAction
	for _, tc := range []struct {
		name   string
		loosen func(pb)
	}{
		{"param in another group", func(x pb) { x.p.Spec.ParamKind.APIVersion = "kubeagents.example.com/v1alpha1" }},
		{"param a ConfigMap", func(x pb) { x.p.Spec.ParamKind = &admissionregistrationv1.ParamKind{APIVersion: "v1", Kind: "ConfigMap"} }},
		{"binding names a namespace", func(x pb) { x.b.Spec.ParamRef.Namespace = "kubeagents-system" }},
		{"binding names another param", func(x pb) { x.b.Spec.ParamRef.Name = "anything" }},
		{"binding allows a missing param", func(x pb) { x.b.Spec.ParamRef.ParameterNotFoundAction = &allow }},
		{"binding sets no missing-param action", func(x pb) { x.b.Spec.ParamRef.ParameterNotFoundAction = nil }},
		{"binding selects params", func(x pb) {
			x.b.Spec.ParamRef.Name = ""
			x.b.Spec.ParamRef.Selector = &metav1.LabelSelector{}
		}},
		{"binding takes no param", func(x pb) { x.b.Spec.ParamRef = nil }},
		{"policy takes no param but its rule reads one", func(x pb) { x.p.Spec.ParamKind = nil; x.b.Spec.ParamRef = nil }},
		{"run-now rule without the alternative", func(x pb) {
			x.p.Spec.Validations[2].Expression = agentScheduleCreatorPolicyValidations[2]
		}},
		{"alternative that lets a runner change more than run-now", func(x pb) {
			x.p.Spec.Validations[2].Expression = strings.Replace(x.p.Spec.Validations[2].Expression, "!variables.specChanged &&", "", 1)
		}},
		{"alternative that skips the param check", func(x pb) {
			x.p.Spec.Validations[2].Expression = strings.Replace(x.p.Spec.Validations[2].Expression, "params != null &&", "true ||", 1)
		}},
		{"a creator rule loosened", func(x pb) { x.p.Spec.Validations[0].Expression = "true" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, b := runnersCreatorPolicy(t)
			tc.loosen(pb{p, b})
			if why := creatorPolicyLoosened(p, b, testOperatorUsername, "kubeagents-system"); why == "" {
				t.Fatal("reads as in place")
			}
		})
	}
	// Today's policy with a param-taking binding is loosened too.
	p, b := shippedCreatorPolicy(t)
	deny := admissionregistrationv1.DenyAction
	b.Spec.ParamRef = &admissionregistrationv1.ParamRef{Name: agentv1alpha1.ScheduleRunnersName, ParameterNotFoundAction: &deny}
	if why := creatorPolicyLoosened(p, b, testOperatorUsername, "kubeagents-system"); why == "" {
		t.Fatal("today's policy with a param-taking binding reads as in place")
	}
}

func testAgent(ns, name string) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name, UID: types.UID("uid-" + name)}}
}

func testRunners(ns string, usernames ...string) *agentv1alpha1.ScheduleRunners {
	return &agentv1alpha1.ScheduleRunners{
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: agentv1alpha1.ScheduleRunnersName},
		Spec:       agentv1alpha1.ScheduleRunnersSpec{Usernames: usernames},
	}
}

// With the runners shape, the policy is in place only while the schedule's
// namespace's ScheduleRunners lists exactly that namespace's gateways: with
// two agents (the singleton webhook off) both, in any order; missing, with
// one left out, one more, or another namespace's gateway, it isn't. Another
// namespace's list never enters this namespace's verdict.
func TestTheRunnersCreatorPolicyIsInPlaceOnlyWithThisNamespacesList(t *testing.T) {
	const ns = "kubeagents-system"
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	a, b2 := testAgent(ns, "platform-agent"), testAgent(ns, "second")
	gwA, gwB := scheduleRunnersUsername(a), scheduleRunnersUsername(b2)
	elsewhere := testAgent("team-b", "platform-agent")
	for _, tc := range []struct {
		name    string
		runners []client.Object
		inPlace bool
	}{
		{"both gateways", []client.Object{testRunners(ns, gwA, gwB)}, true},
		{"both gateways in another order", []client.Object{testRunners(ns, gwB, gwA)}, true},
		{"another namespace's list drifted", []client.Object{testRunners(ns, gwA, gwB), testRunners("team-b", "system:serviceaccount:team-b:evil")}, true},
		{"no list", nil, false},
		{"one gateway left out", []client.Object{testRunners(ns, gwA)}, false},
		{"one more username", []client.Object{testRunners(ns, gwA, gwB, "system:serviceaccount:kubeagents-system:evil")}, false},
		{"another namespace's gateway", []client.Object{testRunners(ns, gwA, scheduleRunnersUsername(elsewhere))}, false},
		{"empty", []client.Object{testRunners(ns)}, false},
		{"a gateway twice", []client.Object{testRunners(ns, gwA, gwA, gwB)}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, bind := runnersCreatorPolicy(t)
			objs := append([]client.Object{p, bind, a, b2, elsewhere}, tc.runners...)
			reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			uid, why, err := creatorPolicyInPlace(context.Background(), true, reader, self, ns)
			if err != nil {
				t.Fatal(err)
			}
			if got := uid != ""; got != tc.inPlace {
				t.Fatalf("in place = %v (%q), want %v", got, why, tc.inPlace)
			}
		})
	}
}

// The writer lists every live agent's gateway, sorted, owned by each agent
// (none a controller), and follows agents arriving and leaving; with none
// left it deletes the list. An agent on its way out is dropped at once.
func TestTheOperatorWritesTheNamespacesScheduleRunners(t *testing.T) {
	const ns = "kubeagents-system"
	ctx := context.Background()
	a, b2 := testAgent(ns, "zeta"), testAgent(ns, "alpha")
	other := testAgent("team-b", "platform-agent")
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(a, other).Build()
	r := &PlatformAgentReconciler{Client: c, APIReader: c}
	read := func() (*agentv1alpha1.ScheduleRunners, error) {
		var got agentv1alpha1.ScheduleRunners
		err := c.Get(ctx, types.NamespacedName{Namespace: ns, Name: agentv1alpha1.ScheduleRunnersName}, &got)
		return &got, err
	}

	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, err := read()
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{scheduleRunnersUsername(a)}; !slices.Equal(got.Spec.Usernames, want) {
		t.Fatalf("usernames %v, want %v", got.Spec.Usernames, want)
	}
	if len(got.OwnerReferences) != 1 || got.OwnerReferences[0].UID != a.UID || got.OwnerReferences[0].Controller != nil {
		t.Fatalf("owners %+v, want the one agent, not as controller", got.OwnerReferences)
	}
	var elsewhere agentv1alpha1.ScheduleRunners
	if err := c.Get(ctx, types.NamespacedName{Namespace: "team-b", Name: agentv1alpha1.ScheduleRunnersName}, &elsewhere); err == nil {
		t.Fatal("writing one namespace's list wrote another's")
	}

	// A second agent: both, sorted.
	if err := c.Create(ctx, b2); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
	want := []string{scheduleRunnersUsername(b2), scheduleRunnersUsername(a)}
	slices.Sort(want)
	if !slices.Equal(got.Spec.Usernames, want) || len(got.OwnerReferences) != 2 {
		t.Fatalf("usernames %v owners %d, want %v and 2", got.Spec.Usernames, len(got.OwnerReferences), want)
	}

	// A hand edit is put back.
	got.Spec.Usernames = append(got.Spec.Usernames, "system:serviceaccount:kubeagents-system:evil")
	if err := c.Update(ctx, got); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
	if !slices.Equal(got.Spec.Usernames, want) {
		t.Fatalf("a hand edit stayed: %v", got.Spec.Usernames)
	}

	// The first agent starts to go: dropped at once.
	var leaving agentv1alpha1.PlatformAgent
	if err := c.Get(ctx, client.ObjectKeyFromObject(a), &leaving); err != nil {
		t.Fatal(err)
	}
	leaving.Finalizers = []string{platformAgentFinalizer}
	if err := c.Update(ctx, &leaving); err != nil {
		t.Fatal(err)
	}
	if err := c.Delete(ctx, &leaving); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
	if want := []string{scheduleRunnersUsername(b2)}; !slices.Equal(got.Spec.Usernames, want) || len(got.OwnerReferences) != 1 {
		t.Fatalf("after an agent started to go: usernames %v owners %d, want %v and 1", got.Spec.Usernames, len(got.OwnerReferences), want)
	}

	// The last agent goes: the list goes.
	if err := c.Delete(ctx, b2); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	if _, err := read(); err == nil {
		t.Fatal("the list outlived the namespace's last agent")
	}
}
