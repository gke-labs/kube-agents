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
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	pinTestNS          = "kubeagents-system"
	pinTestEventBuffer = 16
	pinRowFirst        = "first-on-fleet-audit"
	pinRowSecond       = "second-on-fleet-audit"
	pinRowHelpers      = "one-on-helpers"
)

var (
	helpersPinPolicyFile    = filepath.Join("testdata", "helpers-script-paths-policy-default.yaml")
	fleetAuditPinPolicyFile = filepath.Join("testdata", "fleet-audit-policy-default.yaml")
	fleetAuditPinProfile    = filepath.Join("testdata", "fleet-audit-profile-default.yaml")
)

// pinPolicyObjects reads a rendered policy file into its policy and binding.
func pinPolicyObjects(t *testing.T, path string) (*admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding) {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	policy := &admissionregistrationv1.ValidatingAdmissionPolicy{}
	binding := &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}
	decoder := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), len(raw))
	for {
		u := &unstructured.Unstructured{}
		if err := decoder.Decode(&u.Object); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		var into any
		switch u.GetKind() {
		case profilePinPolicyKind:
			into = policy
		case profilePinBindingKind:
			into = binding
		default:
			continue
		}
		if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, into); err != nil {
			t.Fatal(err)
		}
	}
	if policy.Name == "" || binding.Name == "" {
		t.Fatalf("%s holds no policy and binding", path)
	}
	return policy, binding
}

// pinnedHelpersProfileFor is a helpers profile whose images are in the
// repositories the rendered policy names.
func pinnedHelpersProfileFor(t *testing.T) *agentv1alpha1.AgentProfile {
	t.Helper()
	harness, persona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	return pinnedHelpersProfile(helpersProfileName, harness+":1.2.3", persona+"@"+helpersTestDigest, saRoleWatchAt(helpersSaRoleWatchPath))
}

// pinTestAgent is a PlatformAgent in pinTestNS with env as spec.deployment.env.
func pinTestAgent(env ...corev1.EnvVar) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: pinTestNS, UID: "agent-uid", Generation: 2}}
	if len(env) > 0 {
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: env}
	}
	return agent
}

func pinEnv(name string) corev1.EnvVar {
	return corev1.EnvVar{Name: name, Value: profilePinExpectedValue}
}

// pinReader is a reconciler over a fake client holding objs, whose Gets of a
// policy or binding call fail first (nil: none).
func pinReader(t *testing.T, fail func(obj client.Object) error, objs ...client.Object) (*PlatformAgentReconciler, *int) {
	t.Helper()
	reads := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			switch obj.(type) {
			case *admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding:
				reads++
				if fail != nil {
					if err := fail(obj); err != nil {
						return err
					}
				}
			}
			return c.Get(ctx, key, obj, opts...)
		}}).Build()
	return &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), Recorder: record.NewFakeRecorder(pinTestEventBuffer)}, &reads
}

// TestTheHelpersPinIsInForceOnlyAsTheChartRendersIt reads the helpers pin
// against the chart's rendered policy, as rendered and with each part the
// operator holds changed one at a time.
func TestTheHelpersPinIsInForceOnlyAsTheChartRendersIt(t *testing.T) {
	agent := pinTestAgent()
	autopilot := &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
		Key: corev1.LabelMetadataName, Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kube-system", "gke-managed-system"},
	}}}
	ignore := admissionregistrationv1.Ignore
	cases := []struct {
		name    string
		policy  func(*admissionregistrationv1.ValidatingAdmissionPolicy) bool
		binding func(*admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool
		profile func(*agentv1alpha1.AgentProfile)
		why     string
	}{
		{name: "as rendered"},
		{name: "a binding that denies and warns", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn, admissionregistrationv1.Deny}
			return true
		}},
		{name: "a binding with GKE Autopilot's namespace exclusions", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: autopilot}
			return true
		}},
		{name: "a policy with GKE Autopilot's namespace exclusions", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConstraints.NamespaceSelector = autopilot
			return true
		}},
		{name: "no policy", policy: func(*admissionregistrationv1.ValidatingAdmissionPolicy) bool { return false }, why: "ValidatingAdmissionPolicy kube-agents-helpers-script-paths is not in the cluster"},
		{name: "no binding", binding: func(*admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool { return false }, why: "ValidatingAdmissionPolicyBinding kube-agents-helpers-script-paths is not in the cluster"},
		{name: "a binding that warns only", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.ValidationActions = []admissionregistrationv1.ValidationAction{admissionregistrationv1.Warn}
			return true
		}, why: "it does not deny"},
		{name: "a binding of another policy", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.PolicyName = "another"
			return true
		}, why: `it names policy "another"`},
		{name: "a binding with params", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.ParamRef = &admissionregistrationv1.ParamRef{Name: "p"}
			return true
		}, why: "it takes params"},
		{name: "a binding narrowed by namespace label", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"a": "b"}}}
			return true
		}, why: "it narrows"},
		{name: "a binding excluding this namespace", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{NamespaceSelector: &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: corev1.LabelMetadataName, Operator: metav1.LabelSelectorOpNotIn, Values: []string{pinTestNS},
			}}}}
			return true
		}, why: "it narrows"},
		{name: "a binding narrowed by object label", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ObjectSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"a": "b"}}}
			return true
		}, why: "it narrows"},
		{name: "a binding with excluded resources", binding: func(b *admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool {
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ExcludeResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{ResourceNames: []string{helpersProfileName}}}}
			return true
		}, why: "it narrows"},
		{name: "a policy that fails open", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.FailurePolicy = &ignore
			return true
		}, why: "failurePolicy is not Fail"},
		{name: "a policy matching creates only", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConstraints.ResourceRules[0].Operations = []admissionregistrationv1.OperationType{admissionregistrationv1.Create}
			return true
		}, why: "doesn't match every create and update"},
		{name: "an edited match condition", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions[0].Expression = "false"
			return true
		}, why: `match condition "is-the-helpers-profile" differs`},
		{name: "another namespace's match condition", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions[1].Expression = "object.metadata.namespace == 'elsewhere'"
			return true
		}, why: `match condition "is-this-releases-namespace" differs`},
		{name: "an edited harness image rule", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinRule(t, p, profilePinHarnessImageRule)
			return true
		}, why: "it lacks an image rule"},
		{name: "an edited persona image rule", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinRule(t, p, profilePinPersonaImageRule)
			return true
		}, why: "it lacks an image rule"},
		{name: "an edited image variable", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinHarnessImageName, "'ghcr.io/x:1'")
			return true
		}, why: "its variable harnessImage differs"},
		{name: "an edited image suffix", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinImageSuffixName, "'.*'")
			return true
		}, why: "its variable imageSuffix differs"},
		{name: "a repository that is not a string", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinHarnessRepositoryName, "object.spec.harness.image")
			return true
		}, why: "its variable harnessRepository is not one string"},
		{name: "a harness image outside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image = "registry.example/elsewhere:1"
		}, why: "the harness image \"registry.example/elsewhere:1\""},
		{name: "a persona image beside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Persona.Image += "-evil:1"
		}, why: "the persona image"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
			profile := pinnedHelpersProfileFor(t)
			var objs []client.Object
			if c.policy == nil || c.policy(policy) {
				objs = append(objs, policy)
			}
			if c.binding == nil || c.binding(binding) {
				objs = append(objs, binding)
			}
			if c.profile != nil {
				c.profile(profile)
			}
			r, _ := pinReader(t, nil, append(objs, profile)...)
			read, err := r.readProfilePin(context.Background(), agent, helpersProfilePin)
			if err != nil {
				t.Fatal(err)
			}
			if c.why == "" {
				if !read.inForce() {
					t.Fatalf("not in force (%q), want in force", read.notInForce)
				}
				return
			}
			if read.inForce() || !read.reportable() || !strings.Contains(read.notInForce, c.why) {
				t.Errorf("read = %+v, want not in force, reported, naming %q", read, c.why)
			}
		})
	}
}

func editPinRule(t *testing.T, p *admissionregistrationv1.ValidatingAdmissionPolicy, rule string) {
	t.Helper()
	for i, v := range p.Spec.Validations {
		if normalizeCEL(v.Expression) == normalizeCEL(rule) {
			p.Spec.Validations[i].Expression = "true"
			return
		}
	}
	t.Fatalf("the rendered policy has no rule %q", rule)
}

func editPinVariable(t *testing.T, p *admissionregistrationv1.ValidatingAdmissionPolicy, name, expr string) {
	t.Helper()
	for i, v := range p.Spec.Variables {
		if v.Name == name {
			p.Spec.Variables[i].Expression = expr
			return
		}
	}
	t.Fatalf("the rendered policy has no variable %q", name)
}

// A pinned profile that is not in the cluster: not in force, and nothing to
// report. A read the role refuses, or of a kind the API server does not
// serve, is not in force; any other failed read is an error.
func TestAPinReadThatCannotSeeTheObjects(t *testing.T) {
	agent := pinTestAgent()
	policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
	r, _ := pinReader(t, nil, policy, binding)
	read, err := r.readProfilePin(context.Background(), agent, helpersProfilePin)
	if err != nil || read.inForce() || read.reportable() || !read.noProfile {
		t.Errorf("no profile: read = %+v (err %v), want not in force and not reported", read, err)
	}

	gr := schema.GroupResource{Group: admissionregistrationv1.GroupName, Resource: "validatingadmissionpolicies"}
	for name, failure := range map[string]error{
		"refused":  apierrors.NewForbidden(gr, helpersProfilePinPolicyName, errors.New("no get grant")),
		"no match": &apimeta.NoKindMatchError{GroupKind: schema.GroupKind{Group: admissionregistrationv1.GroupName, Kind: profilePinPolicyKind}},
	} {
		r, _ := pinReader(t, func(client.Object) error { return failure }, policy.DeepCopy(), binding.DeepCopy(), pinnedHelpersProfileFor(t))
		read, err := r.readProfilePin(context.Background(), agent, helpersProfilePin)
		if err != nil || read.inForce() || !read.reportable() {
			t.Errorf("%s: read = %+v (err %v), want not in force and reported", name, read, err)
		}
	}
	r, _ = pinReader(t, func(client.Object) error { return apierrors.NewServiceUnavailable("busy") }, policy.DeepCopy(), binding.DeepCopy(), pinnedHelpersProfileFor(t))
	if _, err := r.readProfilePin(context.Background(), agent, helpersProfilePin); err == nil {
		t.Error("a failed read: no error, want one")
	}
}

// The same reading gates the broker's helper route switches: they reach the
// broker only while the pin is in force, and a pass that does not ask for
// them reads nothing and changes nothing. The pins' expected entries never
// reach a broker-side container.
func TestTheHelperRoutesReachTheBrokerOnlyWhileTheHelpersPinIsInForce(t *testing.T) {
	routes := []corev1.EnvVar{{Name: helperRoutesSaRoleWatchEnv, Value: "1"}, {Name: helperRoutesUpgradeReadinessEnv, Value: "1"}}
	requested := pinTestAgent(append(routes, pinEnv(helpersProfilePinExpectedEnv), pinEnv(fleetAuditProfilePinExpectedEnv))...)
	inForce := credentialProxyProfileConfig{HelpersPin: profilePinRead{checked: true}}
	notInForce := credentialProxyProfileConfig{HelpersPin: profilePinRead{checked: true, notInForce: "the binding is not in the cluster"}}
	for name, c := range map[string]struct {
		agent  *agentv1alpha1.PlatformAgent
		config credentialProxyProfileConfig
		want   int
	}{
		"requested, in force":     {requested, inForce, 1},
		"requested, not in force": {requested, notInForce, 0},
		"requested, not read":     {requested, credentialProxyProfileConfig{}, 0},
		"not requested":           {pinTestAgent(), inForce, 0},
	} {
		env := buildCredentialProxyEnvForPlugins(c.agent, nil, allBrokerCallersOwned, c.config)
		for _, route := range helperRoutesEnv {
			if value, count := envValueCount(env, route); count != c.want || (c.want == 1 && value != "1") {
				t.Errorf("%s: the broker has %s %d times (value %q), want %d", name, route, count, value, c.want)
			}
		}
		for _, expected := range profilePinExpectedEnvNames {
			if _, count := envValueCount(env, expected); count != 0 {
				t.Errorf("%s: the broker has %s", name, expected)
			}
		}
		if got := requested.Spec.Deployment.Env; len(got) != len(routes)+len(profilePinExpectedEnvNames) {
			t.Fatalf("%s: the render changed spec.deployment.env: %v", name, got)
		}
	}

	policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
	r, reads := pinReader(t, nil, policy, binding, pinnedHelpersProfileFor(t))
	if read, err := r.helpersPinForBroker(context.Background(), pinTestAgent()); err != nil || read.checked || *reads != 0 {
		t.Errorf("not requested: read = %+v (err %v) after %d reads, want no read", read, err, *reads)
	}
	if read, err := r.helpersPinForBroker(context.Background(), requested); err != nil || !read.inForce() {
		t.Errorf("requested: read = %+v (err %v), want in force", read, err)
	}
}

// pinRows is two rows on the fleet-audit profile and one on the helpers
// profile.
func pinRows() []builtinSchedule {
	return []builtinSchedule{
		builtinTestRow(pinRowFirst, nil),
		builtinTestRow(pinRowSecond, nil),
		builtinTestRow(pinRowHelpers, func(r *builtinSchedule) { r.Spec.ProfileRef.Name = helpersProfileName }),
	}
}

// newPinRig is newBuiltinRig with the chart's fleet-audit profile and a
// helpers profile, and objs.
func newPinRig(t *testing.T, agent *agentv1alpha1.PlatformAgent, objs ...client.Object) (*builtinRig, *int) {
	t.Helper()
	profile := chartFleetAuditProfile(t, fleetAuditPinProfile)
	profile.Namespace = agent.Namespace
	helpers := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: helpersProfileName, Namespace: agent.Namespace}}
	r, reads := pinReader(t, nil, append([]client.Object{agent, profile, helpers}, objs...)...)
	rows := pinRows()
	r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }
	return &builtinRig{c: r.Client, r: r, agent: agent, rec: r.Recorder.(*record.FakeRecorder)}, reads
}

func pinSuspended(t *testing.T, g *builtinRig) map[string]bool {
	t.Helper()
	got := map[string]bool{}
	for _, name := range []string{pinRowFirst, pinRowSecond, pinRowHelpers} {
		s, ok := g.get(t, name)
		if !ok {
			t.Fatalf("schedule %s was not rendered", name)
		}
		got[name] = s.Spec.Suspend
	}
	return got
}

// The fleet-audit built-ins are suspended while the chart says the pin ships
// and it is not in force, with the condition naming why and a pass again
// soon; they run while it is in force; and where the chart says it does not
// ship they render as they always have, with no read of the policy.
func TestTheFleetAuditBuiltinsFollowTheirPin(t *testing.T) {
	expected := pinEnv(fleetAuditProfilePinExpectedEnv)
	policy, binding := pinPolicyObjects(t, fleetAuditPinPolicyFile)

	g, _ := newPinRig(t, pinTestAgent(expected), policy.DeepCopy())
	cond, requeue := g.pass(t)
	want := map[string]bool{pinRowFirst: true, pinRowSecond: true, pinRowHelpers: false}
	if got := pinSuspended(t, g); !maps.Equal(got, want) {
		t.Errorf("expected, no binding: suspended = %v, want %v", got, want)
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonProfilePinNotInForce ||
		!strings.Contains(cond.Message, "the admission policy that pins the fleet-audit profile is not in force") ||
		!strings.Contains(cond.Message, "ValidatingAdmissionPolicyBinding kube-agents-fleet-audit-shape is not in the cluster") ||
		!strings.Contains(cond.Message, pinRowFirst) || !strings.Contains(cond.Message, pinRowSecond) || strings.Contains(cond.Message, pinRowHelpers) {
		t.Errorf("expected, no binding: condition = %+v, want %s naming why and the two rows", cond, builtinSchedulesReasonProfilePinNotInForce)
	}
	if requeue != profilePinRetry {
		t.Errorf("expected, no binding: requeue = %v, want %v", requeue, profilePinRetry)
	}

	// The binding arrives: the next pass runs them again.
	if err := g.c.Create(context.Background(), binding.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	cond, requeue = g.pass(t)
	if got := pinSuspended(t, g); !maps.Equal(got, map[string]bool{pinRowFirst: false, pinRowSecond: false, pinRowHelpers: false}) {
		t.Errorf("expected, in force: suspended = %v, want none", got)
	}
	if cond != nil || requeue != 0 {
		t.Errorf("expected, in force: condition = %+v, requeue = %v, want none", cond, requeue)
	}

	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no entry":       pinTestAgent(),
		"another value":  pinTestAgent(corev1.EnvVar{Name: fleetAuditProfilePinExpectedEnv, Value: "0"}),
		"from valueFrom": pinTestAgent(corev1.EnvVar{Name: fleetAuditProfilePinExpectedEnv, ValueFrom: &corev1.EnvVarSource{ConfigMapKeyRef: &corev1.ConfigMapKeySelector{Key: "k"}}}),
	} {
		g, reads := newPinRig(t, agent)
		cond, requeue := g.pass(t)
		if got := pinSuspended(t, g); !maps.Equal(got, map[string]bool{pinRowFirst: false, pinRowSecond: false, pinRowHelpers: false}) {
			t.Errorf("not expected (%s), no policy: suspended = %v, want none", name, got)
		}
		if cond != nil || requeue != 0 || *reads != 0 {
			t.Errorf("not expected (%s): condition = %+v, requeue = %v, %d policy reads, want none", name, cond, requeue, *reads)
		}
	}
}

// An override that suspends a fleet-audit built-in is honoured whether or not
// the pin is in force; one that unsuspends it does not run it while the pin
// is not in force, nor does a direct edit of spec.suspend.
func TestAnOverrideCannotRunAFleetAuditBuiltinWhosePinIsNotInForce(t *testing.T) {
	expected := pinEnv(fleetAuditProfilePinExpectedEnv)
	policy, binding := pinPolicyObjects(t, fleetAuditPinPolicyFile)
	agent := pinTestAgent(expected)
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{Overrides: []agentv1alpha1.AgentScheduleOverride{
		{Name: pinRowFirst, Suspend: false},
		{Name: pinRowSecond, Suspend: true},
	}}

	g, _ := newPinRig(t, agent)
	g.pass(t)
	if got := pinSuspended(t, g); !got[pinRowFirst] || !got[pinRowSecond] {
		t.Errorf("not in force: suspended = %v, want both fleet-audit rows", got)
	}
	// A direct edit of spec.suspend is put back on the next pass.
	s, _ := g.get(t, pinRowFirst)
	s.Spec.Suspend = false
	if err := g.c.Update(context.Background(), s); err != nil {
		t.Fatal(err)
	}
	g.pass(t)
	if got := pinSuspended(t, g); !got[pinRowFirst] {
		t.Errorf("not in force, after a direct unsuspend: suspended = %v, want %s suspended", got, pinRowFirst)
	}

	g, _ = newPinRig(t, agent, policy.DeepCopy(), binding.DeepCopy())
	g.pass(t)
	if got := pinSuspended(t, g); got[pinRowFirst] || !got[pinRowSecond] {
		t.Errorf("in force: suspended = %v, want only %s, which its override suspends", got, pinRowSecond)
	}
}

// The broker step's reading of the helpers pin reaches the BuiltinSchedules
// condition while spec.deployment.env asks for the helper routes.
func TestTheConditionSaysWhenTheHelperRoutesAreOff(t *testing.T) {
	routes := corev1.EnvVar{Name: helperRoutesSaRoleWatchEnv, Value: "1"}
	off := profilePinRead{checked: true, notInForce: "the ValidatingAdmissionPolicy kube-agents-helpers-script-paths is not in the cluster"}
	for name, c := range map[string]struct {
		agent  *agentv1alpha1.PlatformAgent
		read   profilePinRead
		report bool
	}{
		"requested, not in force":  {pinTestAgent(routes), off, true},
		"requested, in force":      {pinTestAgent(routes), profilePinRead{checked: true}, false},
		"requested, no profile":    {pinTestAgent(routes), profilePinRead{checked: true, noProfile: true, notInForce: "no profile"}, false},
		"not requested, not read":  {pinTestAgent(), profilePinRead{}, false},
		"not requested, off (odd)": {pinTestAgent(), off, false},
	} {
		g, _ := newPinRig(t, c.agent)
		cond, requeue, err := g.r.reconcileBuiltinSchedules(withHelpersPinRead(context.Background(), c.read), g.agent)
		if err != nil {
			t.Fatal(err)
		}
		reported := cond != nil && cond.Reason == builtinSchedulesReasonProfilePinNotInForce &&
			strings.Contains(cond.Message, "the admission policy that pins the helpers profile is not in force: "+off.notInForce) &&
			strings.Contains(cond.Message, profilePinRoutesOff)
		if reported != c.report || (cond != nil && !reported) {
			t.Errorf("%s: condition = %+v, want reported = %v", name, cond, c.report)
		}
		if wantRequeue := map[bool]time.Duration{true: profilePinRetry, false: 0}[c.report]; requeue != wantRequeue {
			t.Errorf("%s: requeue = %v, want %v", name, requeue, wantRequeue)
		}
	}
}

// The operator's reserved env handling drops the pins' expected entries from
// every broker-side container, as it drops each name it renders itself.
func TestThePinEntriesAreReservedFromBrokerSideContainers(t *testing.T) {
	agent := pinTestAgent(pinEnv(helpersProfilePinExpectedEnv), pinEnv(fleetAuditProfilePinExpectedEnv))
	for name, env := range map[string][]corev1.EnvVar{
		"broker":         buildCredentialProxyEnv(agent),
		"agent-api-auth": buildAgentAPIAuthEnv(agent),
	} {
		for _, expected := range profilePinExpectedEnvNames {
			if _, count := envValueCount(env, expected); count != 0 {
				t.Errorf("%s has %s", name, expected)
			}
		}
	}
}
