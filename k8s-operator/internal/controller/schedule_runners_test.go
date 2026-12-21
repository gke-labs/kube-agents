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
	"errors"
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
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// runnersCreatorPolicy is the shipped policy and binding, which take
// ScheduleRunners as their param (#9233).
func runnersCreatorPolicy(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	return shippedCreatorPolicy(t)
}

// agentScheduleCreatorPolicyFallbackFile is the paramless policy and binding
// the chart renders while the ScheduleRunners kind isn't served.
var agentScheduleCreatorPolicyFallbackFile = filepath.Join("..", "..", "config", "admission", "fallback", "agentschedule-creator-policy-paramless.yaml")

// paramlessCreatorPolicy is the policy and binding in
// agentScheduleCreatorPolicyFallbackFile: the shape the release before
// #9233's second step shipped, no param and the three paramless rules.
func paramlessCreatorPolicy(t *testing.T) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	return creatorPolicyFromFile(t, agentScheduleCreatorPolicyFallbackFile)
}

// The shipped policy takes ScheduleRunners, and its file's rules are the
// operator's constants word for word: each paramless rule or its runner
// alternative. The paramless shape the release before shipped still reads as
// in place, so a chart rolled back beside this operator admits as before; it
// is the stricter policy (no one but the operator may stamp a creator).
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
		if !strings.HasPrefix(normalizeCEL(v.Expression), normalizeCEL(agentScheduleCreatorPolicyValidations[i])+" ||") {
			t.Errorf("rule %d doesn't start with its paramless rule: an alternative may only add a runner's case", i+1)
		}
	}
	old, oldBinding := paramlessCreatorPolicy(t)
	if why := creatorPolicyLoosened(old, oldBinding, testOperatorUsername, "kubeagents-system"); why != "" {
		t.Fatalf("the paramless fallback reads as loosened: %s", why)
	}
	if old.Spec.ParamKind != nil || oldBinding.Spec.ParamRef != nil {
		t.Fatal("the fallback names a param: with the kind unserved it would fail to configure")
	}
	for i, v := range old.Spec.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(agentScheduleCreatorPolicyValidations[i]) {
			t.Errorf("the fallback's rule %d isn't the paramless rule", i+1)
		}
	}
	// Everything but the param and the alternatives is the shipped file's.
	if len(old.Spec.Variables) != len(p.Spec.Variables) || old.Spec.MatchConditions[0].Expression != p.Spec.MatchConditions[0].Expression {
		t.Error("the fallback's variables or match condition drifted from the shipped file's")
	}
}

// Any other mix of params reads as loosened: the runners shape is the
// param, the Deny paramRef and all three alternatives exactly, or none.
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
		{"policy takes no param but its rules read one", func(x pb) { x.p.Spec.ParamKind = nil; x.b.Spec.ParamRef = nil }},
		{"run-now rule without the alternative", func(x pb) {
			x.p.Spec.Validations[2].Expression = agentScheduleCreatorPolicyValidations[2]
		}},
		{"alternative that lets a runner change more than run-now", func(x pb) {
			x.p.Spec.Validations[2].Expression = strings.Replace(x.p.Spec.Validations[2].Expression, "!variables.specChanged &&", "", 1)
		}},
		{"alternative that skips the param check", func(x pb) {
			x.p.Spec.Validations[2].Expression = strings.Replace(x.p.Spec.Validations[2].Expression, "params != null &&", "true ||", 1)
		}},
		{"creator alternative on update too", func(x pb) {
			x.p.Spec.Validations[0].Expression = strings.Replace(x.p.Spec.Validations[0].Expression, "request.operation == 'CREATE'", "true", 1)
		}},
		{"creator alternative for anyone", func(x pb) {
			x.p.Spec.Validations[0].Expression = strings.Replace(x.p.Spec.Validations[0].Expression, "request.userInfo.username in params.spec.usernames", "true", 1)
		}},
		{"spec alternative that lets the creator change", func(x pb) {
			x.p.Spec.Validations[1].Expression = agentScheduleCreatorPolicyValidations[1] + " ||\n(" + agentScheduleCreatorPolicyRunnerIs +
				" &&\n  request.operation == 'UPDATE' &&\n  variables.creatorKeys.all(k, k in variables.newAnnotations && k in variables.oldAnnotations))"
		}},
		{"spec alternative without the creator check", func(x pb) {
			x.p.Spec.Validations[1].Expression = agentScheduleCreatorPolicyValidations[1] + " ||\n(" + agentScheduleCreatorPolicyRunnerIs + ")"
		}},
		{"step 1's shape: run-now alone, the creator rules paramless", func(x pb) {
			x.p.Spec.Validations[0].Expression = agentScheduleCreatorPolicyValidations[0]
			x.p.Spec.Validations[1].Expression = agentScheduleCreatorPolicyValidations[1]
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
	// The paramless policy with a param-taking binding is loosened too.
	p, b := paramlessCreatorPolicy(t)
	deny := admissionregistrationv1.DenyAction
	b.Spec.ParamRef = &admissionregistrationv1.ParamRef{Name: agentv1alpha1.ScheduleRunnersName, ParameterNotFoundAction: &deny}
	if why := creatorPolicyLoosened(p, b, testOperatorUsername, "kubeagents-system"); why == "" {
		t.Fatal("the paramless policy with a param-taking binding reads as in place")
	}
}

// agedAgent is agent created at a fixed base time plus after, so the
// namespace's active agent (the oldest) is the one a test means.
func agedAgent(agent *agentv1alpha1.PlatformAgent, after time.Duration) *agentv1alpha1.PlatformAgent {
	agent.CreationTimestamp = metav1.NewTime(time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC).Add(after))
	return agent
}

// The list names one gateway at most: the namespace's active agent's, the
// oldest by creationTimestamp then name, a terminating one included (#9261;
// the cluster rule parks a newer agent elsewhere too). A newer agent's gateway is never listed,
// so no gateway can stamp, change or run another agent's schedules. While the
// active agent is terminating the list names no one: a newer agent's gateway
// waits until the older one is gone.
func TestTheListNamesOnlyTheActiveAgentsGateway(t *testing.T) {
	const ns = "kubeagents-system"
	gone := metav1.NewTime(time.Date(2026, 12, 2, 0, 0, 0, 0, time.UTC))
	for _, tc := range []struct {
		name   string
		agents func() []*agentv1alpha1.PlatformAgent
		want   func(agents []*agentv1alpha1.PlatformAgent) []string
	}{
		{"two agents: the older's gateway alone", func() []*agentv1alpha1.PlatformAgent {
			return []*agentv1alpha1.PlatformAgent{agedAgent(testAgent(ns, "zeta"), 0), agedAgent(testAgent(ns, "alpha"), time.Minute)}
		}, func(a []*agentv1alpha1.PlatformAgent) []string { return []string{scheduleRunnersUsername(a[0])} }},
		{"a timestamp tie: the lower name", func() []*agentv1alpha1.PlatformAgent {
			return []*agentv1alpha1.PlatformAgent{agedAgent(testAgent(ns, "zeta"), 0), agedAgent(testAgent(ns, "alpha"), 0)}
		}, func(a []*agentv1alpha1.PlatformAgent) []string { return []string{scheduleRunnersUsername(a[1])} }},
		{"the older terminating: no one", func() []*agentv1alpha1.PlatformAgent {
			older := agedAgent(testAgent(ns, "zeta"), 0)
			older.DeletionTimestamp = &gone
			older.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
			return []*agentv1alpha1.PlatformAgent{older, agedAgent(testAgent(ns, "alpha"), time.Minute)}
		}, func([]*agentv1alpha1.PlatformAgent) []string { return []string{} }},
		{"the newer terminating: the older's", func() []*agentv1alpha1.PlatformAgent {
			newer := agedAgent(testAgent(ns, "alpha"), time.Minute)
			newer.DeletionTimestamp = &gone
			newer.Finalizers = []string{"kubeagents.x-k8s.io/finalizer"}
			return []*agentv1alpha1.PlatformAgent{agedAgent(testAgent(ns, "zeta"), 0), newer}
		}, func(a []*agentv1alpha1.PlatformAgent) []string { return []string{scheduleRunnersUsername(a[0])} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agents := tc.agents()
			var objs []client.Object
			for _, a := range agents {
				objs = append(objs, a)
				objs = append(objs, renderedGateway(a)...)
			}
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			got, _, err := scheduleRunnersFor(context.Background(), c, ns)
			if err != nil {
				t.Fatal(err)
			}
			if want := tc.want(agents); !slices.Equal(got, want) {
				t.Fatalf("the list names %v, want %v", got, want)
			}
		})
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
	// The agent is the namespace's active one (the older); other is parked.
	agent := agedAgent(testAgent(ns, "platform-agent"), 0)
	other := agedAgent(testAgent(ns, "other"), time.Minute)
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
// namespace's ScheduleRunners lists exactly that namespace's active agent's
// rendered A2A gateway: with two agents (the singleton webhook off) the older
// one's alone, never both; missing, with it left out, one more, or another
// namespace's gateway, it isn't. An empty list where no gateway is rendered
// is in place (the gateway alternatives simply have no runner); a non-empty
// one there isn't. Another namespace's list never enters this namespace's
// verdict.
func TestTheRunnersCreatorPolicyIsInPlaceOnlyWithThisNamespacesList(t *testing.T) {
	const ns = "kubeagents-system"
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	a, b2 := agedAgent(testAgent(ns, "platform-agent"), 0), agedAgent(testAgent(ns, "second"), time.Minute)
	gwA, gwB := scheduleRunnersUsername(a), scheduleRunnersUsername(b2)
	// Newer than both: parked across the cluster, so it runs no schedules.
	elsewhere := agedAgent(testAgent("team-b", "platform-agent"), time.Hour)
	rendered := append(renderedGateway(a), renderedGateway(b2)...)
	for _, tc := range []struct {
		name     string
		gateways []client.Object
		runners  []client.Object
		inPlace  bool
	}{
		{"the active agent's gateway", rendered, []client.Object{testRunners(ns, gwA)}, true},
		{"another namespace's list drifted", rendered, []client.Object{testRunners(ns, gwA), testRunners("team-b", "system:serviceaccount:team-b:evil")}, true},
		{"both agents' gateways", rendered, []client.Object{testRunners(ns, gwA, gwB)}, false},
		{"the parked agent's gateway", rendered, []client.Object{testRunners(ns, gwB)}, false},
		{"a gateway rendered and no list", rendered, nil, false},
		{"an empty list beside a rendered gateway", rendered, []client.Object{testRunners(ns)}, false},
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
// (no kind match) fails no pass: it is reported on the PlatformAgent's
// ScheduleRunnersWritten condition, False with a reason and a message naming
// the CRD or the RBAC, with a Warning event, and the condition goes once the
// list is written.
func TestAListTheOperatorCantReachIsReportedNotFailed(t *testing.T) {
	const ns = "kubeagents-system"
	for _, tc := range []struct {
		name, reason, names string
		c                   func(client.Client) client.Client
	}{
		{"forbidden", scheduleRunnersReasonForbidden, "ClusterRole", func(c client.Client) client.Client { return forbiddenRunners{Client: c} }},
		{"kind not served", scheduleRunnersReasonCRDNotServed, "charts/kube-agents/crds/", func(c client.Client) client.Client { return noMatchRunners{Client: c} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := testAgent(ns, "platform-agent")
			objs := append([]client.Object{a}, renderedGateway(a)...)
			base := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).WithStatusSubresource(a).Build()
			rec := record.NewFakeRecorder(4)
			r := &PlatformAgentReconciler{Client: tc.c(base), APIReader: tc.c(base), Recorder: rec}
			if err := r.syncScheduleRunners(context.Background(), a); err != nil {
				t.Fatalf("a pass: %v, want it to go on", err)
			}
			cond := meta.FindStatusCondition(a.Status.Conditions, scheduleRunnersCondition)
			if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != tc.reason || !strings.Contains(cond.Message, tc.names) {
				t.Fatalf("condition %+v, want False/%s naming %q", cond, tc.reason, tc.names)
			}
			select {
			case ev := <-rec.Events:
				if !strings.Contains(ev, tc.reason) {
					t.Fatalf("event %q, want %s", ev, tc.reason)
				}
			default:
				t.Fatal("no Warning event")
			}
			// The deletion path logs it and goes on: reconcileScheduleRunners
			// returns it as a blocked write, never a bare error.
			var blocked *scheduleRunnersBlockedError
			if err := r.reconcileScheduleRunners(context.Background(), ns); !errors.As(err, &blocked) {
				t.Fatalf("reconcileScheduleRunners: %v, want a blocked write", err)
			}
			// Fixed: the condition goes.
			r.Client, r.APIReader = base, base
			if err := r.syncScheduleRunners(context.Background(), a); err != nil {
				t.Fatal(err)
			}
			if cond := meta.FindStatusCondition(a.Status.Conditions, scheduleRunnersCondition); cond != nil {
				t.Fatalf("condition %+v stayed after the list was written", cond)
			}
		})
	}
}

// The writer lists the active agent's rendered A2A gateway, owned by every
// PlatformAgent object in the namespace (none a controller), and follows
// agents arriving and leaving; an agent with no rendered gateway leaves an
// empty list; the list stays, empty, while any agent object exists, and goes
// with the last. An agent on its way out is dropped from the names at once.
func TestTheOperatorWritesTheNamespacesScheduleRunners(t *testing.T) {
	const ns = "kubeagents-system"
	ctx := context.Background()
	// zeta is created first, so it stays the active agent when alpha joins.
	a, b2 := agedAgent(testAgent(ns, "zeta"), 0), agedAgent(testAgent(ns, "alpha"), time.Minute)
	// Newer than zeta: parked across the cluster.
	other := agedAgent(testAgent("team-b", "platform-agent"), time.Hour)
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

	// A second, newer agent with its gateway: still the active agent's alone,
	// with both agents as owners.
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

	// The active (older) agent starts to go: its gateway is dropped at once,
	// and the newer agent's isn't listed until the older one is gone.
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
	// Its owner reference stays while its object does, so the list is never
	// left without the agents that keep it.
	if len(got.Spec.Usernames) != 0 || len(got.OwnerReferences) != 2 {
		t.Fatalf("while the active agent is going: usernames %v owners %d, want none and 2", got.Spec.Usernames, len(got.OwnerReferences))
	}

	// Gone: the newer agent is active, and its gateway is listed.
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
		t.Fatalf("after the older agent is gone: usernames %v owners %d, want %v and 1", got.Spec.Usernames, len(got.OwnerReferences), want)
	}

	// The last agent starts to go: the list stays, empty, while its object
	// does (the creator policy's binding refuses every schedule write in a
	// namespace with no list, the garbage collector's orphaning patch and the
	// operator's own writes included).
	var last agentv1alpha1.PlatformAgent
	if err := c.Get(ctx, client.ObjectKeyFromObject(b2), &last); err != nil {
		t.Fatal(err)
	}
	last.Finalizers = []string{platformAgentFinalizer}
	if err := c.Update(ctx, &last); err != nil {
		t.Fatal(err)
	}
	if err := c.Delete(ctx, &last); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	got, err = read()
	if err != nil {
		t.Fatalf("the list went while the last agent was still terminating: %v", err)
	}
	if len(got.Spec.Usernames) != 0 || len(got.OwnerReferences) != 1 {
		t.Fatalf("while the last agent is going: usernames %v owners %d, want none and 1", got.Spec.Usernames, len(got.OwnerReferences))
	}
	if err := c.Get(ctx, client.ObjectKeyFromObject(b2), &last); err != nil {
		t.Fatal(err)
	}
	last.Finalizers = nil
	if err := c.Update(ctx, &last); err != nil {
		t.Fatal(err)
	}

	// The last agent is gone: the list goes.
	if err := c.Delete(ctx, b2); client.IgnoreNotFound(err) != nil {
		t.Fatal(err)
	}
	if err := r.reconcileScheduleRunners(ctx, ns); err != nil {
		t.Fatal(err)
	}
	if _, err := read(); err == nil {
		t.Fatal("the list outlived the namespace's last agent")
	}
}
