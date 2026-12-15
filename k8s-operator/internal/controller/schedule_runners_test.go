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
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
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
		{"param a ConfigMap", func(x pb) {
			x.p.Spec.ParamKind = &admissionregistrationv1.ParamKind{APIVersion: "v1", Kind: "ConfigMap"}
		}},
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
	return &agentv1alpha1.PlatformAgent{
		TypeMeta:   metav1.TypeMeta{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent"},
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name, UID: types.UID("uid-" + name)},
	}
}

func testRunners(ns string, usernames ...string) *agentv1alpha1.ScheduleRunners {
	return &agentv1alpha1.ScheduleRunners{
		ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: agentv1alpha1.ScheduleRunnersName},
		Spec:       agentv1alpha1.ScheduleRunnersSpec{Usernames: usernames},
	}
}

// renderedGateway is agent's A2A gateway as the operator renders it: the
// Deployment buildA2AGatewayDeployment returns and a ServiceAccount of its
// pod's name, both controlled by agent.
func renderedGateway(agent *agentv1alpha1.PlatformAgent) []client.Object {
	controller := []metav1.OwnerReference{*metav1.NewControllerRef(agent, agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))}
	dep := buildA2AGatewayDeployment(agent)
	dep.OwnerReferences = controller
	sa := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{
		Namespace: agent.Namespace, Name: dep.Spec.Template.Spec.ServiceAccountName, OwnerReferences: controller,
	}}
	return []client.Object{dep, sa}
}

// The list names the A2A gateway's ServiceAccount as the rendered gateway
// Deployment's pod runs it, derived from that Deployment, not from
// scheduleRunnersUsername; and never the main agent pod's account
// (gatewayServiceAccountName), where the model runs.
func TestTheListNamesTheRenderedA2AGatewaysAccountNeverTheModelPods(t *testing.T) {
	agent := testAgent("kubeagents-system", "platform-agent")
	want := "system:serviceaccount:kubeagents-system:" + buildA2AGatewayDeployment(agent).Spec.Template.Spec.ServiceAccountName
	objs := append([]client.Object{agent}, renderedGateway(agent)...)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
	got, _, err := scheduleRunnersFor(context.Background(), c, agent.Namespace)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(got, []string{want}) {
		t.Fatalf("the list names %v, want the rendered A2A gateway's account %q", got, want)
	}
	model := "system:serviceaccount:kubeagents-system:" + gatewayServiceAccountName(agent)
	if slices.Contains(got, model) || scheduleRunnersUsername(agent) == model {
		t.Fatalf("the list names the model pod's account %q", model)
	}
}

// The list names a gateway only while it's rendered as the agent's own: no
// Deployment, a Deployment another owner controls, a pod on another account,
// or a ServiceAccount the agent doesn't control (a namespace admin's, or
// another agent's broker through spec.security.serviceAccountName) each
// leave it out.
func TestTheListNamesOnlyAGatewayRenderedAsTheAgentsOwn(t *testing.T) {
	const ns = "kubeagents-system"
	agent := testAgent(ns, "platform-agent")
	other := testAgent(ns, "other")
	// The other agent is newer, so parked: agent is the active one whose
	// gateway the list may name.
	agent.CreationTimestamp = metav1.NewTime(time.Unix(1_700_000_000, 0))
	other.CreationTimestamp = metav1.NewTime(time.Unix(1_700_000_600, 0))
	for _, tc := range []struct {
		name   string
		mutate func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object
		listed bool
	}{
		{"rendered", func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object {
			return []client.Object{dep, sa}
		}, true},
		{"no Deployment", func(_ *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object { return []client.Object{sa} }, false},
		{"no ServiceAccount", func(dep *appsv1.Deployment, _ *corev1.ServiceAccount) []client.Object { return []client.Object{dep} }, false},
		{"a ServiceAccount nobody controls", func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object {
			sa.OwnerReferences = nil
			return []client.Object{dep, sa}
		}, false},
		{"a ServiceAccount another agent controls", func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object {
			sa.OwnerReferences = []metav1.OwnerReference{*metav1.NewControllerRef(other, agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))}
			return []client.Object{dep, sa}
		}, false},
		{"a Deployment another agent controls", func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object {
			dep.OwnerReferences = []metav1.OwnerReference{*metav1.NewControllerRef(other, agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))}
			return []client.Object{dep, sa}
		}, false},
		{"a pod on another account", func(dep *appsv1.Deployment, sa *corev1.ServiceAccount) []client.Object {
			dep.Spec.Template.Spec.ServiceAccountName = "something-else"
			return []client.Object{dep, sa}
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gw := renderedGateway(agent)
			objs := append([]client.Object{agent, other}, tc.mutate(gw[0].(*appsv1.Deployment), gw[1].(*corev1.ServiceAccount))...)
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			got, _, err := scheduleRunnersFor(context.Background(), c, ns)
			if err != nil {
				t.Fatal(err)
			}
			if listed := slices.Contains(got, scheduleRunnersUsername(agent)); listed != tc.listed {
				t.Fatalf("listed = %v (%v), want %v", listed, got, tc.listed)
			}
		})
	}
}

// With the runners shape, the policy is in place only while the schedule's
// namespace's ScheduleRunners lists exactly the rendered A2A gateway of that
// namespace's active agent: with two agents (the singleton webhook off) the
// older one's alone, never the parked one's (#9261); missing, with it left
// out, one more, or another namespace's gateway, it isn't. An empty list where no gateway is rendered is in place (run-now
// simply has no runner); a non-empty one there isn't. Another namespace's list
// never enters this namespace's verdict.
func TestTheRunnersCreatorPolicyIsInPlaceOnlyWithThisNamespacesList(t *testing.T) {
	const ns = "kubeagents-system"
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	a, b2 := testAgent(ns, "platform-agent"), testAgent(ns, "second")
	gwA, gwB := scheduleRunnersUsername(a), scheduleRunnersUsername(b2)
	elsewhere := testAgent("team-b", "platform-agent")
	rendered := append(renderedGateway(a), renderedGateway(b2)...)
	for _, tc := range []struct {
		name     string
		gateways []client.Object
		runners  []client.Object
		inPlace  bool
	}{
		{"the active agent's gateway", rendered, []client.Object{testRunners(ns, gwA)}, true},
		{"another namespace's list drifted", rendered, []client.Object{testRunners(ns, gwA), testRunners("team-b", "system:serviceaccount:team-b:evil")}, true},
		{"a gateway rendered and no list", rendered, nil, false},
		{"the parked agent's gateway listed too", rendered, []client.Object{testRunners(ns, gwA, gwB)}, false},
		{"the parked agent's gateway alone", rendered, []client.Object{testRunners(ns, gwB)}, false},
		{"one more username", rendered, []client.Object{testRunners(ns, gwA, "system:serviceaccount:kubeagents-system:evil")}, false},
		{"another namespace's gateway", rendered, []client.Object{testRunners(ns, gwA, scheduleRunnersUsername(elsewhere))}, false},
		{"the model pod's account", rendered, []client.Object{testRunners(ns, gwA, "system:serviceaccount:kubeagents-system:"+gatewayServiceAccountName(a))}, false},
		{"a gateway twice", rendered, []client.Object{testRunners(ns, gwA, gwA)}, false},
		{"no gateway rendered and an empty list", nil, []client.Object{testRunners(ns)}, true},
		{"no gateway rendered and a listed one", nil, []client.Object{testRunners(ns, gwA)}, false},
		{"no gateway rendered and no list", nil, nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, bind := runnersCreatorPolicy(t)
			objs := append([]client.Object{p, bind, a, b2, elsewhere}, tc.gateways...)
			objs = append(objs, tc.runners...)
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

// The ScheduleRunners kind not served (its CRD missing) reads as not in
// place, a verdict, not an error: the schedule shows CreatorPolicyMissing
// rather than requeueing for ever.
func TestAnUnservedScheduleRunnersKindIsNotInPlace(t *testing.T) {
	const ns = "kubeagents-system"
	a := testAgent(ns, "platform-agent")
	objs := append([]client.Object{a}, renderedGateway(a)...)
	base := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
	reader := noMatchRunners{Client: base}
	why, err := scheduleRunnersInPlace(context.Background(), reader, ns)
	if err != nil || why == "" {
		t.Fatalf("an unserved ScheduleRunners kind: %q, %v; want not in place with a reason", why, err)
	}
	// A list the operator can't read (its ClusterRole behind its image) is
	// not in place either: the policy can't be trusted without checking whom
	// the list names, so a Forbidden read must fail closed, never read as in place.
	why, err = scheduleRunnersInPlace(context.Background(), forbiddenRunners{Client: base}, ns)
	if err != nil || why == "" {
		t.Fatalf("a ScheduleRunners list the operator can't read: %q, %v; want not in place with a reason", why, err)
	}
}

// noMatchRunners answers every ScheduleRunners read and write as an unserved
// kind, as the API server does before the CRD is applied.
type noMatchRunners struct{ client.Client }

func (c noMatchRunners) runnersErr(obj client.Object) error {
	if _, ok := obj.(*agentv1alpha1.ScheduleRunners); ok {
		return &meta.NoKindMatchError{GroupKind: agentv1alpha1.GroupVersion.WithKind("ScheduleRunners").GroupKind()}
	}
	return nil
}

func (c noMatchRunners) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if err := c.runnersErr(obj); err != nil {
		return err
	}
	return c.Client.Get(ctx, key, obj, opts...)
}

// forbiddenRunners answers every ScheduleRunners read and write as Forbidden,
// as the API server does for an operator whose role is behind its image.
type forbiddenRunners struct{ client.Client }

func (c forbiddenRunners) runnersErr(obj client.Object) error {
	if _, ok := obj.(*agentv1alpha1.ScheduleRunners); ok {
		return apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: "schedulerunners"}, obj.GetName(), errors.New("no"))
	}
	return nil
}

func (c forbiddenRunners) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if err := c.runnersErr(obj); err != nil {
		return err
	}
	return c.Client.Get(ctx, key, obj, opts...)
}

func (c forbiddenRunners) Create(ctx context.Context, obj client.Object, opts ...client.CreateOption) error {
	if err := c.runnersErr(obj); err != nil {
		return err
	}
	return c.Client.Create(ctx, obj, opts...)
}

// A role behind the image (Forbidden on the list) or a CRD not yet applied
// (no kind match) fails neither a pass nor a deletion: nothing reads the list
// in this release, and the next release's check reads a missing one as not in
// place.
func TestAListTheOperatorCantReachFailsNoPass(t *testing.T) {
	const ns = "kubeagents-system"
	a := testAgent(ns, "platform-agent")
	objs := append([]client.Object{a}, renderedGateway(a)...)
	for _, tc := range []struct {
		name string
		c    func(client.Client) client.Client
	}{
		{"forbidden", func(c client.Client) client.Client { return forbiddenRunners{Client: c} }},
		{"kind not served", func(c client.Client) client.Client { return noMatchRunners{Client: c} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := tc.c(fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build())
			r := &PlatformAgentReconciler{Client: c, APIReader: c}
			if err := r.reconcileScheduleRunners(context.Background(), ns); err != nil {
				t.Fatalf("a pass: %v, want it to go on", err)
			}
		})
	}
}

// The writer lists the active agent's rendered A2A gateway, owned by every
// live agent (none a controller), and follows agents arriving and leaving;
// an agent with no rendered gateway leaves an empty list; with no agent left
// it deletes the list. A newer, parked agent's gateway is never listed
// (#9261), and an active agent on its way out is dropped at once, without
// promoting the parked one while it is still there.
func TestTheOperatorWritesTheNamespacesScheduleRunners(t *testing.T) {
	const ns = "kubeagents-system"
	ctx := context.Background()
	a, b2 := testAgent(ns, "zeta"), testAgent(ns, "alpha")
	// b2's name sorts first; only its later timestamp makes it the newer one.
	a.CreationTimestamp = metav1.NewTime(time.Unix(1_700_000_000, 0))
	b2.CreationTimestamp = metav1.NewTime(time.Unix(1_700_000_600, 0))
	other := testAgent("team-b", "platform-agent")
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(a, other).Build()
	r := &PlatformAgentReconciler{Client: c, APIReader: c}
	read := func() (*agentv1alpha1.ScheduleRunners, error) {
		var got agentv1alpha1.ScheduleRunners
		err := c.Get(ctx, types.NamespacedName{Namespace: ns, Name: agentv1alpha1.ScheduleRunnersName}, &got)
		return &got, err
	}

	// No gateway rendered yet: an empty list.
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, err := read()
	if err != nil {
		t.Fatal(err)
	}
	if len(got.Spec.Usernames) != 0 {
		t.Fatalf("with no gateway rendered the list names %v", got.Spec.Usernames)
	}
	for _, obj := range renderedGateway(a) {
		if err := c.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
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

	// A second, newer agent with its gateway: it's parked, so only the
	// active agent's gateway is listed, and both agents own the list.
	if err := c.Create(ctx, b2); err != nil {
		t.Fatal(err)
	}
	for _, obj := range renderedGateway(b2) {
		if err := c.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
	want := []string{scheduleRunnersUsername(a)}
	if !slices.Equal(got.Spec.Usernames, want) || len(got.OwnerReferences) != 2 {
		t.Fatalf("usernames %v owners %d, want %v and 2", got.Spec.Usernames, len(got.OwnerReferences), want)
	}
	// Owners sorted by name whatever order the List returns, so an unchanged
	// set is never rewritten: a second pass leaves the object as it was.
	if got.OwnerReferences[0].Name != "alpha" || got.OwnerReferences[1].Name != "zeta" {
		t.Fatalf("owners %s, %s: want them sorted by name", got.OwnerReferences[0].Name, got.OwnerReferences[1].Name)
	}
	before := got.ResourceVersion
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	if again, _ := read(); again.ResourceVersion != before {
		t.Fatalf("an unchanged list was rewritten (resourceVersion %s → %s)", before, again.ResourceVersion)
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

	// The active agent starts to go: its gateway is dropped at once, and the
	// parked one isn't listed until the active one is gone.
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
	if len(got.Spec.Usernames) != 0 || len(got.OwnerReferences) != 1 {
		t.Fatalf("after the active agent started to go: usernames %v owners %d, want none and 1", got.Spec.Usernames, len(got.OwnerReferences))
	}

	// Once it's gone, the parked agent is the active one and is listed.
	if err := c.Get(ctx, client.ObjectKeyFromObject(a), &leaving); err != nil {
		t.Fatal(err)
	}
	leaving.Finalizers = nil
	if err := c.Update(ctx, &leaving); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, _ = read()
	if want := []string{scheduleRunnersUsername(b2)}; !slices.Equal(got.Spec.Usernames, want) || len(got.OwnerReferences) != 1 {
		t.Fatalf("after the active agent left: usernames %v owners %d, want %v and 1", got.Spec.Usernames, len(got.OwnerReferences), want)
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
