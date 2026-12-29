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
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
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
	"k8s.io/apimachinery/pkg/types"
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
// repositories the rendered policy names, which pinRepositories gives the
// operator too.
func pinnedHelpersProfileFor(t *testing.T) *agentv1alpha1.AgentProfile {
	t.Helper()
	harness, persona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	return pinnedHelpersProfile(helpersProfileName, harness+":1.2.3", persona+"@"+helpersTestDigest, saRoleWatchAt(helpersSaRoleWatchPath))
}

// pinDocumentEntries is the pin document as the chart writes it where both
// policies render, with the repositories the rendered policies name: the
// helpers entry and the fleet-audit entry, by profile.
func pinDocumentEntries(t *testing.T) map[string]map[string]any {
	t.Helper()
	helpersHarness, helpersPersona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	auditHarness, auditPersona := helpersPolicyRepositories(t, fleetAuditPinPolicyFile)
	return map[string]map[string]any{
		helpersProfileName: {
			"admissionPolicy": true, "profileShips": true,
			"images":      map[string]any{"harness": helpersHarness, "persona": helpersPersona},
			"scriptsOnly": true, "tools": "none",
			"scriptPaths": map[string]any{saRoleWatchScript: testSARoleWatchPath, upgradeReadinessWatchScriptForTest: "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"},
			// The bus pin's two lists (#11168), empty as the chart renders them: an entry
			// without them is an older chart's, and its pin is not in force.
			"scriptBus": []string{}, "scriptBusAllowed": []string{},
		},
		fleetAuditProfileName: {
			"admissionPolicy": true,
			"images":          map[string]any{"harness": auditHarness, "persona": auditPersona},
		},
	}
}

// pinDocumentWithoutPolicies is the pin document a chart writes with
// admission policies off: a fleet-audit entry whose admissionPolicy is false,
// so schedules on the profile run as they would without the pin. TestMain
// sets it as the package's default, so a test that isn't about the pins
// doesn't meet them; a test about the document sets its own.
const pinDocumentWithoutPolicies = `{"fleet-audit":{"admissionPolicy":false,"images":{"harness":"ghcr.io/gke-labs/kube-agents/a2a-worker","persona":"ghcr.io/gke-labs/kube-agents/persona-fleet-audit"}}}`

// setPinDocument sets profilePinsEnv to entries, each edit applied first.
func setPinDocument(t *testing.T, entries map[string]map[string]any, edits ...func(map[string]map[string]any)) {
	t.Helper()
	for _, edit := range edits {
		edit(entries)
	}
	raw, err := json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(profilePinsEnv, string(raw))
}

// pinRepositories sets profilePinsEnv to the chart's pin document
// (pinDocumentEntries), each edit applied.
func pinRepositories(t *testing.T, edits ...func(map[string]map[string]any)) {
	t.Helper()
	setPinDocument(t, pinDocumentEntries(t), edits...)
}

// pinImages is an edit of the pin document that sets profile's images.
func pinImages(profile, harness, persona string) func(map[string]map[string]any) {
	return func(e map[string]map[string]any) {
		e[profile]["images"] = map[string]any{"harness": harness, "persona": persona}
	}
}

// pinAdmissionPolicy is an edit of the pin document that sets profile's
// admissionPolicy.
func pinAdmissionPolicy(profile string, on bool) func(map[string]map[string]any) {
	return func(e map[string]map[string]any) { e[profile]["admissionPolicy"] = on }
}

// withoutPinChecks removes profile's checks (profilePinChecks) for the test.
func withoutPinChecks(t *testing.T, profile string) {
	t.Helper()
	check := profilePinChecks[profile]
	delete(profilePinChecks, profile)
	t.Cleanup(func() { profilePinChecks[profile] = check })
}

// pinDocumentCases are the pin document's own cases, for pin: each fails
// closed but an unknown key and the other pin's entry gone, and the document
// unset for a pin not expected without one (the fleet-audit pin), which
// reads not expected.
func pinDocumentCases(pin profilePin, other string) []pinCase {
	noDocument := pinCase{name: "no pin document", env: func(t *testing.T) { t.Setenv(profilePinsEnv, "") }, why: profilePinNoDocument}
	if pin.notExpectedWithoutDocument {
		noDocument = pinCase{name: "no pin document", env: noDocument.env, notExpected: true}
	}
	return []pinCase{
		noDocument,
		{name: "a malformed pin document", env: func(t *testing.T) { t.Setenv(profilePinsEnv, "{") }, why: "the pin document is malformed"},
		{name: "a null pin document", env: func(t *testing.T) { t.Setenv(profilePinsEnv, "null") }, why: "the pin document is malformed"},
		{name: "no entry for the profile", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { delete(e, pin.profile) })
		}, why: "no pins configured for profile " + pin.profile},
		{name: "a null entry", env: func(t *testing.T) { t.Setenv(profilePinsEnv, `{"`+pin.profile+`":null}`) }, why: "no pins configured for profile " + pin.profile},
		{name: "an entry that is not an object", env: func(t *testing.T) { t.Setenv(profilePinsEnv, `{"`+pin.profile+`":"on"}`) }, why: "the pins for profile " + pin.profile + " are malformed"},
		{name: "an entry without admissionPolicy", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { delete(e[pin.profile], "admissionPolicy") })
		}, why: "the pins for profile " + pin.profile + " are malformed"},
		{name: "an entry without images", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { delete(e[pin.profile], "images") })
		}, why: "the pins for profile " + pin.profile + " are malformed"},
		{name: "a profile the operator has no checks for", env: func(t *testing.T) { withoutPinChecks(t, pin.profile) }, why: "the operator has no pin checks for profile " + pin.profile},
		{name: "a key the operator doesn't know", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { e["another-profile"] = map[string]any{"anything": 1} })
		}},
		{name: "a field the operator doesn't know in the entry", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { e[pin.profile]["later"] = "x" })
		}},
		{name: "the other pin's entry gone", env: func(t *testing.T) {
			pinRepositories(t, func(e map[string]map[string]any) { delete(e, other) })
		}},
	}
}

// pinTestAgent is a PlatformAgent in pinTestNS with env as spec.deployment.env.
func pinTestAgent(env ...corev1.EnvVar) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: pinTestNS, UID: "agent-uid", Generation: 2}}
	if len(env) > 0 {
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: env}
	}
	return agent
}

// pinRoutes is spec.deployment.env's helper route switches, as the chart sets
// them.
func pinRoutes() []corev1.EnvVar {
	var env []corev1.EnvVar
	for _, name := range helperRoutesEnv {
		env = append(env, corev1.EnvVar{Name: name, Value: "1"})
	}
	return env
}

// pinFaults are the failures a pinReader's client returns.
type pinFaults struct {
	// policyGet, when set, answers each Get of a policy or a binding first
	// (nil: go on to the store).
	policyGet func(obj client.Object) error
	// profileGet fails each Get of an AgentProfile.
	profileGet error
	// dryRun fails each empty dry-run patch of an AgentProfile, as
	// admission would.
	dryRun error
	// probe, when set, is the answer to each pin probe of an AgentProfile
	// (nil from it: admitted). Unset, the probe is refused by the pin's
	// policy (pinProbeRefusal), as a real API server enforcing it does.
	probe func(profile string) error
}

// pinCounts counts a pinReader's calls.
type pinCounts struct {
	// policyReads is the Gets of a policy or a binding.
	policyReads int
	// dryRuns is the empty dry-run patches of an AgentProfile.
	dryRuns int
	// probes is the pin probes of an AgentProfile.
	probes int
}

// pinClient is a fake client holding objs that fails as faults says and
// counts into counts. A patch that is not a dry-run is a test failure: the
// check writes nothing.
func pinClient(t *testing.T, faults pinFaults, counts *pinCounts, objs ...client.Object) client.WithWatch {
	t.Helper()
	return fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}, &agentv1alpha1.AgentSchedule{}).
		WithInterceptorFuncs(interceptor.Funcs{
			Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				switch obj.(type) {
				case *admissionregistrationv1.ValidatingAdmissionPolicy, *admissionregistrationv1.ValidatingAdmissionPolicyBinding:
					counts.policyReads++
					if faults.policyGet != nil {
						if err := faults.policyGet(obj); err != nil {
							return err
						}
					}
				case *agentv1alpha1.AgentProfile:
					if faults.profileGet != nil {
						return faults.profileGet
					}
				}
				return c.Get(ctx, key, obj, opts...)
			},
			Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
				if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
					po := &client.PatchOptions{}
					po.ApplyOptions(opts)
					if !slices.Contains(po.DryRun, metav1.DryRunAll) {
						t.Errorf("a patch of AgentProfile %s that is not a dry-run", obj.GetName())
					}
					pin, pinned := pinOfProfile(obj.GetName())
					raw, _ := patch.Data(obj)
					var stored agentv1alpha1.AgentProfile
					if err := c.Get(ctx, client.ObjectKeyFromObject(obj), &stored); err == nil {
						if string(raw) != string(profilePinDryRunPatch(stored.ResourceVersion)) && string(raw) != string(profilePinProbePatch(pin.probe, stored.ResourceVersion)) {
							t.Errorf("the dry-run patch is %s, want %s or %s", raw, profilePinDryRunPatch(stored.ResourceVersion), profilePinProbePatch(pin.probe, stored.ResourceVersion))
						}
					}
					if pinned && strings.Contains(string(raw), pin.probe.spec) {
						counts.probes++
						if faults.probe != nil {
							return faults.probe(obj.GetName())
						}
						return pinProbeRefusal(obj.GetName(), pin.policy)
					}
					counts.dryRuns++
					if faults.dryRun != nil {
						return faults.dryRun
					}
				}
				return c.Patch(ctx, obj, patch, opts...)
			},
		}).Build()
}

// pinReader is a PlatformAgent reconciler over pinClient.
func pinReader(t *testing.T, faults pinFaults, objs ...client.Object) (*PlatformAgentReconciler, *pinCounts) {
	t.Helper()
	counts := &pinCounts{}
	c := pinClient(t, faults, counts, objs...)
	return &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), Recorder: record.NewFakeRecorder(pinTestEventBuffer)}, counts
}

// pinCase is one change to a pin's rendered objects and the reason the pin
// is then not in force, or "" for in force.
type pinCase struct {
	name    string
	policy  func(*admissionregistrationv1.ValidatingAdmissionPolicy) bool
	binding func(*admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool
	profile func(*agentv1alpha1.AgentProfile)
	faults  pinFaults
	env     func(t *testing.T)
	why     string
	// notExpected: the pin reads not expected, with nothing read.
	notExpected bool
}

// pinOfProfile is the pin of the AgentProfile named profile, and whether it
// has one.
func pinOfProfile(profile string) (profilePin, bool) {
	for _, pin := range fireTimeProfilePins {
		if pin.profile == profile {
			return pin, true
		}
	}
	return profilePin{}, false
}

// pinEnforcingClient is c, with each dry-run pin probe of a pinned
// AgentProfile refused by the pin's policy while policies holds that policy,
// as a real API server enforcing it refuses it; without it, the probe goes
// to c, which admits it.
func pinEnforcingClient(c client.WithWatch, policies client.Reader) client.WithWatch {
	return interceptor.NewClient(c, interceptor.Funcs{
		Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			pin, pinned := pinOfProfile(obj.GetName())
			raw, _ := patch.Data(obj)
			po := &client.PatchOptions{}
			po.ApplyOptions(opts)
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok && pinned && slices.Contains(po.DryRun, metav1.DryRunAll) && strings.Contains(string(raw), pin.probe.spec) {
				if policies.Get(ctx, types.NamespacedName{Name: pin.policy}, &admissionregistrationv1.ValidatingAdmissionPolicy{}) == nil {
					return pinProbeRefusal(obj.GetName(), pin.policy)
				}
			}
			return c.Patch(ctx, obj, patch, opts...)
		},
	})
}

// pinProbeRefusal is the API server's refusal of an update of the
// AgentProfile profile by the ValidatingAdmissionPolicy policy, through its
// binding of the same name, as its validating admission policy dispatcher
// words it.
func pinProbeRefusal(profile, policy string) error {
	message := fmt.Sprintf("ValidatingAdmissionPolicy '%s' with binding '%s' denied request: the AgentProfile must have no spec.tools", policy, policy)
	err := apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, profile, errors.New(message))
	err.ErrStatus.Details.Causes = append(err.ErrStatus.Details.Causes, metav1.StatusCause{Message: message})
	return err
}

// pinDryRunRefusal is the API server's answer to an update the pin's policy
// refuses.
func pinDryRunRefusal(profile string) error {
	return apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, profile,
		errors.New("ValidatingAdmissionPolicy denied request"))
}

// structuralPinCases are the policy and binding changes both pins share: each
// part the operator holds of the chart's render, changed one at a time.
func structuralPinCases(t *testing.T, pin profilePin, policyFile string) []pinCase {
	harnessRepository, _ := helpersPolicyRepositories(t, policyFile)
	autopilot := &metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
		Key: corev1.LabelMetadataName, Operator: metav1.LabelSelectorOpNotIn, Values: []string{"kube-system", "gke-managed-system"},
	}}}
	ignore := admissionregistrationv1.Ignore
	nameCondition := fmt.Sprintf(profilePinNameConditionNameFormat, pin.profile)
	return []pinCase{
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
		{name: "no policy", policy: func(*admissionregistrationv1.ValidatingAdmissionPolicy) bool { return false }, why: "ValidatingAdmissionPolicy " + pin.policy + " is not in the cluster"},
		{name: "no binding", binding: func(*admissionregistrationv1.ValidatingAdmissionPolicyBinding) bool { return false }, why: "ValidatingAdmissionPolicyBinding " + pin.policy + " is not in the cluster"},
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
			b.Spec.MatchResources = &admissionregistrationv1.MatchResources{ExcludeResourceRules: []admissionregistrationv1.NamedRuleWithOperations{{ResourceNames: []string{pin.profile}}}}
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
		{name: "an edited name condition", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions[0].Expression = "false"
			return true
		}, why: `match condition "` + nameCondition + `" differs`},
		{name: "another namespace's match condition", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions[1].Expression = "object.metadata.namespace == 'elsewhere'"
			return true
		}, why: `match condition "is-this-releases-namespace" differs`},
		{name: "an edited finalizer-removal condition", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions[2].Expression = "request.operation != 'UPDATE'"
			return true
		}, why: `match condition "is-not-a-finalizer-removal" differs`},
		{name: "a match condition added", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.MatchConditions = append(p.Spec.MatchConditions, admissionregistrationv1.MatchCondition{Name: "also", Expression: "false"})
			return true
		}, why: "it has 4 match conditions, not 3"},
		{name: "the match conditions reordered", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			mc := p.Spec.MatchConditions
			mc[0], mc[1] = mc[1], mc[0]
			return true
		}, why: `match condition "is-this-releases-namespace" differs`},
		{name: "an edited harness image rule", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinRule(t, p, profilePinHarnessImageRule)
			return true
		}, why: "it lacks validation"},
		{name: "an edited persona image rule", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinRule(t, p, profilePinPersonaImageRule)
			return true
		}, why: "it lacks validation"},
		{name: "an edited image variable", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinHarnessImageName, "'ghcr.io/x:1'")
			return true
		}, why: "its variable harnessImage differs"},
		{name: "an edited image suffix", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinImageSuffixName, "'.*'")
			return true
		}, why: "its variable imageSuffix differs"},
		{name: "a repository variable widened", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinHarnessRepositoryName, `"ghcr.io/"`)
			return true
		}, why: "its variable harnessRepository is not the one string"},
		{name: "a repository variable that is not a literal", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinPersonaRepositoryName, "object.spec.persona.image")
			return true
		}, why: "its variable personaRepository is not the one string"},
		{name: "a repository variable that is an expression giving the same string", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			editPinVariable(t, p, profilePinHarnessRepositoryName, `"`+harnessRepository+`" + ""`)
			return true
		}, why: "its variable harnessRepository is not the one string"},
		{name: "a repository variable removed", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Variables = slices.DeleteFunc(p.Spec.Variables, func(v admissionregistrationv1.Variable) bool { return v.Name == profilePinHarnessRepositoryName })
			return true
		}, why: "its variable harnessRepository is not the one string"},
		{name: "a pin document naming another repository", env: func(t *testing.T) {
			pinRepositories(t, pinImages(pin.profile, "registry.example/worker", "registry.example/persona"))
		}, why: "is not the one string"},
		{name: "the live profile refused by a dry-run update", faults: pinFaults{dryRun: pinDryRunRefusal(pin.profile)}, why: "a server-side dry-run of an unchanged update of the AgentProfile " + pin.profile + " is refused"},
		{name: "a dry-run update that fails otherwise", faults: pinFaults{dryRun: apierrors.NewServiceUnavailable("busy")}, why: "a server-side dry-run of an unchanged update of the AgentProfile " + pin.profile + " failed"},
		{name: "a dry-run update at a resourceVersion since changed", faults: pinFaults{dryRun: apierrors.NewConflict(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, pin.profile, errors.New("the object has been modified"))},
			why: fmt.Sprintf(profilePinDryRunStale, pin.profile)},
		{name: "the pin probe admitted", faults: pinFaults{probe: func(string) error { return nil }},
			why: profilePinProbeAdmitted},
		{name: "the pin probe refused by another policy", faults: pinFaults{probe: func(profile string) error { return pinProbeRefusal(profile, "another-policy") }},
			why: fmt.Sprintf(profilePinProbeRefusedAnother, pin.profile, pin.policy)},
		{name: "the pin probe refused by a webhook", faults: pinFaults{probe: func(profile string) error {
			return apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, profile,
				fmt.Errorf("admission webhook %q denied the request: ValidatingAdmissionPolicy '%s' with binding '%s' denied request: no", "w.example", pin.policy, pin.policy))
		}}, why: fmt.Sprintf(profilePinProbeRefusedAnother, pin.profile, pin.policy)},
		{name: "the pin probe invalid", faults: pinFaults{probe: func(profile string) error {
			return apierrors.NewInvalid(schema.GroupKind{Group: agentv1alpha1.GroupVersion.Group, Kind: profilePinAgentProfileKind}, profile, nil)
		}}, why: fmt.Sprintf(profilePinProbeRefusedAnother, pin.profile, pin.policy)},
		{name: "the pin probe failed", faults: pinFaults{probe: func(string) error { return apierrors.NewServiceUnavailable("busy") }},
			why: fmt.Sprintf(profilePinProbeFailed, pin.profile)},
		{name: "the pin probe at a resourceVersion since changed", faults: pinFaults{probe: func(profile string) error {
			return apierrors.NewConflict(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, profile, errors.New("the object has been modified"))
		}}, why: fmt.Sprintf(profilePinDryRunStale, pin.profile)},
		{name: "a repository variable declared again at the end", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Variables = append(p.Spec.Variables, admissionregistrationv1.Variable{Name: profilePinHarnessRepositoryName, Expression: `"registry.example/elsewhere"`})
			return true
		}, why: "it declares the variable harnessRepository more than once"},
		{name: "a held variable declared again with its own expression", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Variables = append(p.Spec.Variables, admissionregistrationv1.Variable{Name: pin.policyCopy.variables[0][0], Expression: pin.policyCopy.variables[0][1]})
			return true
		}, why: "it declares the variable " + pin.policyCopy.variables[0][0] + " more than once"},
		{name: "a variable the chart doesn't render", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Variables = append(p.Spec.Variables, admissionregistrationv1.Variable{Name: "extra", Expression: "true"})
			return true
		}, why: "it declares the variable extra, which the chart doesn't render"},
		{name: "a validation the chart doesn't render", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Validations = append(p.Spec.Validations, admissionregistrationv1.Validation{Expression: "true"})
			return true
		}, why: fmt.Sprintf("it has %d validations, not the %d", len(pin.policyCopy.validations)+1, len(pin.policyCopy.validations))},
		{name: "a validation repeated in place of another", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Validations[1] = p.Spec.Validations[0]
			return true
		}, why: "it lacks validation"},
		{name: "the validations reordered", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			v := p.Spec.Validations
			v[0], v[len(v)-1] = v[len(v)-1], v[0]
			return true
		}},
		{name: "a validation's message changed", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Validations[0].Message = "another message"
			return true
		}},
	}
}

// pinLoosenedVariables is a looser expression of the same type for each
// held variable, so the API server stores the change.
var pinLoosenedVariables = map[string]string{
	profilePinPinnedName:       `{'sa-role-watch': '/opt/kube-agents/scripts/helpers/sa_role_watch.py'}`,
	profilePinImageSuffixName:  `'.*'`,
	profilePinHarnessImageName: `''`,
	profilePinPersonaImageName: `''`,
	profilePinParametersName:   `[]`,
	profilePinBusAllowedName:   `['sa-role-watch']`,
}

// heldPartPinCases strip each variable and each validation of the pin's
// policy copy in turn, and change each held variable: each reads not in
// force.
func heldPartPinCases(pin profilePin) []pinCase {
	var cases []pinCase
	for _, held := range pin.policyCopy.variables {
		name := held[0]
		cases = append(cases,
			pinCase{name: "the variable " + name + " removed", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
				p.Spec.Variables = slices.DeleteFunc(p.Spec.Variables, func(v admissionregistrationv1.Variable) bool { return v.Name == name })
				return true
			}, why: "it lacks the variable " + name},
			pinCase{name: "the variable " + name + " changed", policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
				for i := range p.Spec.Variables {
					if p.Spec.Variables[i].Name == name {
						p.Spec.Variables[i].Expression = pinLoosenedVariables[name]
					}
				}
				return true
			}, why: "its variable " + name + " differs"})
	}
	for i, rule := range pin.policyCopy.validations {
		cases = append(cases, pinCase{name: fmt.Sprintf("validation %d removed", i+1), policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
			p.Spec.Validations = slices.DeleteFunc(p.Spec.Validations, func(v admissionregistrationv1.Validation) bool {
				return normalizeCEL(v.Expression) == normalizeCEL(rule)
			})
			return true
		}, why: fmt.Sprintf("it lacks validation %d of the %d", i+1, len(pin.policyCopy.validations))})
	}
	return cases
}

// runPinCases reads pin once per case against the rendered policy in
// policyFile and the profile profile makes.
func runPinCases(t *testing.T, pin profilePin, policyFile string, profile func(t *testing.T) *agentv1alpha1.AgentProfile, cases []pinCase) {
	agent := pinTestAgent()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			pinRepositories(t)
			if c.env != nil {
				c.env(t)
			}
			policy, binding := pinPolicyObjects(t, policyFile)
			live := profile(t)
			var objs []client.Object
			if c.policy == nil || c.policy(policy) {
				objs = append(objs, policy)
			}
			if c.binding == nil || c.binding(binding) {
				objs = append(objs, binding)
			}
			if c.profile != nil {
				c.profile(live)
			}
			r, counts := pinReader(t, c.faults, append(objs, live)...)
			read := r.readProfilePin(context.Background(), agent, pin)
			if c.notExpected {
				if !read.notExpected || read.inForce() || counts.policyReads != 0 || counts.dryRuns != 0 {
					t.Errorf("read = %+v after %d policy reads and %d dry-runs, want not expected with nothing read", read, counts.policyReads, counts.dryRuns)
				}
				return
			}
			if c.why == "" {
				if !read.inForce() {
					t.Fatalf("not in force (%q), want in force", read.notInForce)
				}
				if counts.dryRuns != 1 || counts.probes != 1 {
					t.Errorf("%d dry-run updates and %d probes, want 1 of each", counts.dryRuns, counts.probes)
				}
				return
			}
			if read.inForce() || !read.reportable() || !strings.Contains(read.notInForce, c.why) {
				t.Errorf("read = %+v, want not in force, reported, naming %q", read, c.why)
			}
		})
	}
}

// TestTheHelpersPinIsInForceOnlyAsTheChartRendersIt reads the helpers pin
// against the chart's rendered policy, as rendered and with each part the
// operator holds changed one at a time; with the live profile changed
// against each pin the operator checks (helpersPinFailures); and with
// the dry-run update refused or failed.
func TestTheHelpersPinIsInForceOnlyAsTheChartRendersIt(t *testing.T) {
	cases := append(slices.Concat(structuralPinCases(t, helpersProfilePin, helpersPinPolicyFile), heldPartPinCases(helpersProfilePin), pinDocumentCases(helpersProfilePin, fleetAuditProfileName)),
		pinCase{name: "a harness image outside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image = "registry.example/elsewhere:1"
		}, why: "images.harness: \"registry.example/elsewhere:1\""},
		pinCase{name: "a persona image beside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Persona.Image += "-other:1"
		}, why: "images.persona:"},
		pinCase{name: "sa-role-watch repointed", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{saRoleWatchAt("/opt/kube-agents/scripts/fleet-audit/collect.py")}
		}, why: "scriptPaths.sa-role-watch: its path"},
		pinCase{name: "scriptsOnly off", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.ScriptsOnly = false
		}, why: "scriptsOnly"},
		pinCase{name: "a tool added", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
		}, why: "tools: spec.tools has 1 entries"},
	)
	runPinCases(t, helpersProfilePin, helpersPinPolicyFile, pinnedHelpersProfileFor, cases)
}

// TestTheFleetAuditPinIsInForceOnlyAsTheChartRendersIt: the same for the
// fleet-audit pin, whose live checks are its images against the repositories
// in its entry of the pin document and the dry-run update: a live profile
// whose images are in place but which the policy refuses otherwise (a tool
// added) is in force here unless the API server refuses the dry-run, which
// the envtest shows it does.
func TestTheFleetAuditPinIsInForceOnlyAsTheChartRendersIt(t *testing.T) {
	cases := append(slices.Concat(structuralPinCases(t, fleetAuditProfilePin, fleetAuditPinPolicyFile), heldPartPinCases(fleetAuditProfilePin), pinDocumentCases(fleetAuditProfilePin, helpersProfileName)),
		pinCase{name: "a harness image outside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image = "registry.example/elsewhere:1"
		}, why: "images.harness: \"registry.example/elsewhere:1\""},
		pinCase{name: "a persona image beside the repository", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Persona.Image += "-other:1"
		}, why: "images.persona:"},
		pinCase{name: "a tool added, the dry-run refused", profile: func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
		}, faults: pinFaults{dryRun: pinDryRunRefusal(fleetAuditProfileName)}, why: "is refused"},
	)
	runPinCases(t, fleetAuditProfilePin, fleetAuditPinPolicyFile, func(t *testing.T) *agentv1alpha1.AgentProfile {
		p := chartFleetAuditProfile(t, fleetAuditPinProfile)
		p.Namespace = pinTestNS
		return p
	}, cases)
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
// report. One being deleted, held by a finalizer, is still there: not in
// force, and reported. Every failed read, of the policy, the
// binding or the profile, whatever the error, is not in force with the
// reason: no reading is kept from an earlier pass.
func TestAPinReadThatCannotSeeTheObjects(t *testing.T) {
	pinRepositories(t)
	agent := pinTestAgent()
	policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
	r, counts := pinReader(t, pinFaults{}, policy, binding)
	if read := r.readProfilePin(context.Background(), agent, helpersProfilePin); read.inForce() || read.reportable() || !read.noProfile || counts.dryRuns != 0 {
		t.Errorf("no profile: read = %+v after %d dry-runs, want not in force, not reported, no dry-run", read, counts.dryRuns)
	}
	deleting := pinnedHelpersProfileFor(t)
	deleting.DeletionTimestamp = &metav1.Time{Time: time.Now()}
	deleting.Finalizers = []string{"kubeagents.x-k8s.io/agentprofile-finalizer"}
	r, _ = pinReader(t, pinFaults{}, policy.DeepCopy(), binding.DeepCopy(), deleting)
	if read := r.readProfilePin(context.Background(), agent, helpersProfilePin); read.inForce() || !read.reportable() || read.noProfile || !strings.Contains(read.notInForce, "is being deleted") {
		t.Errorf("profile being deleted: read = %+v, want not in force and reported", read)
	}

	gr := schema.GroupResource{Group: admissionregistrationv1.GroupName, Resource: "validatingadmissionpolicies"}
	for name, c := range map[string]struct {
		faults pinFaults
		why    string
	}{
		"policy read refused": {pinFaults{policyGet: func(client.Object) error {
			return apierrors.NewForbidden(gr, helpersProfilePinPolicyName, errors.New("no get grant"))
		}}, "lacks the get grant"},
		"policy kind unserved": {pinFaults{policyGet: func(client.Object) error {
			return &apimeta.NoKindMatchError{GroupKind: schema.GroupKind{Group: admissionregistrationv1.GroupName, Kind: profilePinPolicyKind}}
		}}, "is not in the cluster"},
		"policy read failed": {pinFaults{policyGet: func(client.Object) error { return apierrors.NewServiceUnavailable("busy") }}, "could not read the ValidatingAdmissionPolicy"},
		"binding read failed": {pinFaults{policyGet: func(obj client.Object) error {
			if _, ok := obj.(*admissionregistrationv1.ValidatingAdmissionPolicyBinding); ok {
				return apierrors.NewTimeoutError("slow", 1)
			}
			return nil
		}}, "could not read the ValidatingAdmissionPolicyBinding"},
		"profile read refused": {pinFaults{profileGet: apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}, helpersProfileName, errors.New("no"))}, profilePinProfilesUnreadable},
		"profile read failed":  {pinFaults{profileGet: apierrors.NewServiceUnavailable("busy")}, "could not read the AgentProfile"},
	} {
		r, _ := pinReader(t, c.faults, policy.DeepCopy(), binding.DeepCopy(), pinnedHelpersProfileFor(t))
		if read := r.readProfilePin(context.Background(), agent, helpersProfilePin); read.inForce() || !read.reportable() || !strings.Contains(read.notInForce, c.why) {
			t.Errorf("%s: read = %+v, want not in force and reported, naming %q", name, read, c.why)
		}
	}
}

// The same reading gates the broker's helper route switches: they reach the
// broker only while the pin is in force, and a pass that does not ask for
// them reads nothing, changes nothing and doesn't look again. A pass that
// asks for them looks again in profilePinRetry, in force or not. Where the
// pin document says the helpers policy doesn't ship they never reach it: the
// chart sets them only where it does.
func TestTheHelperRoutesReachTheBrokerOnlyWhileTheHelpersPinIsInForce(t *testing.T) {
	pinRepositories(t)
	routes := pinRoutes()
	requested := pinTestAgent(routes...)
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
		"requested, not expected": {requested, credentialProxyProfileConfig{HelpersPin: profilePinRead{notExpected: true}}, 0},
		"requested, waiting":      {requested, credentialProxyProfileConfig{HelpersPin: profilePinRead{checked: true, waiting: true, notInForce: profilePinNoDocument}}, 0},
		"not requested":           {pinTestAgent(), inForce, 0},
	} {
		env := buildCredentialProxyEnvForPlugins(c.agent, nil, allBrokerCallersOwned, c.config)
		for _, route := range helperRoutesEnv {
			if value, count := envValueCount(env, route); count != c.want || (c.want == 1 && value != "1") {
				t.Errorf("%s: the broker has %s %d times (value %q), want %d", name, route, count, value, c.want)
			}
		}
		if got := requested.Spec.Deployment.Env; len(got) != len(routes) {
			t.Fatalf("%s: the render changed spec.deployment.env: %v", name, got)
		}
	}

	policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
	r, counts := pinReader(t, pinFaults{}, policy, binding, pinnedHelpersProfileFor(t))
	if read := r.helpersPinForBroker(context.Background(), pinTestAgent()); read.checked || counts.policyReads != 0 || counts.dryRuns != 0 {
		t.Errorf("not requested: read = %+v after %d reads and %d dry-runs, want no read", read, counts.policyReads, counts.dryRuns)
	}
	if d := helpersPinRecheck(pinTestAgent()); d != 0 {
		t.Errorf("not requested: recheck in %v, want none", d)
	}
	if read := r.helpersPinForBroker(context.Background(), requested); !read.inForce() {
		t.Errorf("requested: read = %+v, want in force", read)
	}
	if d := helpersPinRecheck(requested); d != profilePinRetry {
		t.Errorf("requested, in force: recheck in %v, want %v", d, profilePinRetry)
	}

	// The document says the helpers policy doesn't ship: nothing is read.
	pinRepositories(t, pinAdmissionPolicy(helpersProfileName, false))
	r, counts = pinReader(t, pinFaults{}, policy.DeepCopy(), binding.DeepCopy(), pinnedHelpersProfileFor(t))
	if read := r.helpersPinForBroker(context.Background(), requested); !read.notExpected || read.checked || counts.policyReads != 0 {
		t.Errorf("requested, not expected: read = %+v after %d reads, want not expected and no read", read, counts.policyReads)
	}
}

// The agent-api-auth container serves no helper route: the switches never
// reach it, whatever the pin, while the rest of spec.deployment.env does.
// Where the pin document says the helpers policy doesn't ship, route
// switches in spec.deployment.env reach neither the broker nor
// agent-api-auth, with the policy, its binding and a pinned profile in the
// cluster all the same, and the condition says why the routes are off.
func TestTheHelperRoutesStayOffWhereTheHelpersPolicyDoesNotShip(t *testing.T) {
	pinRepositories(t, pinAdmissionPolicy(helpersProfileName, false), pinAdmissionPolicy(fleetAuditProfileName, false))
	agent := pinTestAgent(pinRoutes()...)
	policy, binding := pinPolicyObjects(t, helpersPinPolicyFile)
	r, _ := pinReader(t, pinFaults{}, policy, binding, pinnedHelpersProfileFor(t))
	read := r.helpersPinForBroker(context.Background(), agent)
	if !read.notExpected {
		t.Fatalf("read = %+v, want not expected", read)
	}
	broker := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HelpersPin: read})
	auth := buildAgentAPIAuthEnv(agent)
	for _, route := range helperRoutesEnv {
		if _, count := envValueCount(broker, route); count != 0 {
			t.Errorf("the broker has %s", route)
		}
		if _, count := envValueCount(auth, route); count != 0 {
			t.Errorf("agent-api-auth has %s", route)
		}
	}
	g, _ := newPinRig(t, agent, pinFaults{})
	cond, _, err := g.r.reconcileBuiltinSchedules(withHelpersPinRead(context.Background(), read), g.agent)
	if err != nil {
		t.Fatal(err)
	}
	if cond == nil || !strings.Contains(cond.Message, "pins the helpers profile is not in force: "+profilePinNotShipped) || !strings.Contains(cond.Message, profilePinRoutesOff) {
		t.Errorf("condition = %+v, want it to say the routes are off and why", cond)
	}
}

// Each helper route switch, set alone in spec.deployment.env, reaches the
// broker only while the helpers pin is in force, is never passed while it is
// not, not read, or not expected, never reaches agent-api-auth, and alone
// makes a schedule on the helpers profile one the pin holds.
func TestEachHelperRouteSwitchFollowsTheHelpersPin(t *testing.T) {
	if len(helperRoutesEnv) != 4 || !slices.Contains(helperRoutesEnv, helperRoutesListingNoneEnv) || !slices.Contains(helperRoutesEnv, helperRoutesEodReportEnv) {
		t.Fatalf("helperRoutesEnv = %v, want the four switches", helperRoutesEnv)
	}
	for _, route := range helperRoutesEnv {
		agent := pinTestAgent(corev1.EnvVar{Name: route, Value: "1"})
		if !helperRoutesRequested(agent) {
			t.Errorf("%s alone doesn't request the helper routes", route)
		}
		for name, c := range map[string]struct {
			read profilePinRead
			want int
		}{
			"in force":     {profilePinRead{checked: true}, 1},
			"not in force": {profilePinRead{checked: true, notInForce: "the binding is not in the cluster"}, 0},
			"not read":     {profilePinRead{}, 0},
			"not expected": {profilePinRead{notExpected: true}, 0},
		} {
			env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{HelpersPin: c.read})
			if _, count := envValueCount(env, route); count != c.want {
				t.Errorf("%s, %s: the broker has it %d times, want %d", route, name, count, c.want)
			}
		}
		if _, count := envValueCount(buildAgentAPIAuthEnv(agent), route); count != 0 {
			t.Errorf("agent-api-auth has %s", route)
		}
	}
}

// The condition's routes-off message names every helper route switch's route,
// so a switch added to helperRoutesEnv can't go unnamed there.
func TestTheRoutesOffMessageNamesEveryHelperRoute(t *testing.T) {
	routeName := map[string]string{
		helperRoutesSaRoleWatchEnv:      "sa-role-watch",
		helperRoutesUpgradeReadinessEnv: "upgrade-readiness watch",
		helperRoutesListingNoneEnv:      "listing-none watch",
		helperRoutesEodReportEnv:        "weekday recap",
	}
	for _, route := range helperRoutesEnv {
		name, ok := routeName[route]
		if !ok {
			t.Errorf("%s has no route name here: add it, and name its route in profilePinRoutesOff", route)
			continue
		}
		if !strings.Contains(profilePinRoutesOff, name) {
			t.Errorf("profilePinRoutesOff = %q, doesn't name %s's route (%s)", profilePinRoutesOff, route, name)
		}
	}
}

func TestTheHelperRoutesNeverReachAgentAPIAuth(t *testing.T) {
	agent := pinTestAgent(append(pinRoutes(), corev1.EnvVar{Name: "SOME_SETTING", Value: "x"})...)
	env := buildAgentAPIAuthEnv(agent)
	for _, route := range helperRoutesEnv {
		if _, count := envValueCount(env, route); count != 0 {
			t.Errorf("agent-api-auth has %s", route)
		}
	}
	if value, count := envValueCount(env, "SOME_SETTING"); count != 1 || value != "x" {
		t.Errorf("agent-api-auth has SOME_SETTING %d times (%q), want once", count, value)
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
func newPinRig(t *testing.T, agent *agentv1alpha1.PlatformAgent, faults pinFaults, objs ...client.Object) (*builtinRig, *pinCounts) {
	t.Helper()
	profile := chartFleetAuditProfile(t, fleetAuditPinProfile)
	profile.Namespace = agent.Namespace
	helpers := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Name: helpersProfileName, Namespace: agent.Namespace}}
	r, counts := pinReader(t, faults, append([]client.Object{agent, profile, helpers}, objs...)...)
	rows := pinRows()
	r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows }
	return &builtinRig{c: r.Client, r: r, agent: agent, rec: r.Recorder.(*record.FakeRecorder)}, counts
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

// The fleet-audit built-ins are suspended while the pin document says the
// policy ships and it is not in force, with the condition naming why; they
// run while it is in force; the pass looks again in profilePinRetry either
// way. Where the document says it does not ship they render as they always
// have, with no read of the policy and no pass again for it.
func TestTheFleetAuditBuiltinsFollowTheirPin(t *testing.T) {
	pinRepositories(t)
	policy, binding := pinPolicyObjects(t, fleetAuditPinPolicyFile)

	g, _ := newPinRig(t, pinTestAgent(), pinFaults{}, policy.DeepCopy())
	cond, requeue := g.pass(t)
	want := map[string]bool{pinRowFirst: true, pinRowSecond: true, pinRowHelpers: false}
	if got := pinSuspended(t, g); !maps.Equal(got, want) {
		t.Errorf("expected, no binding: suspended = %v, want %v", got, want)
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonProfilePinNotInForce ||
		!strings.Contains(cond.Message, "the admission policy that pins the fleet-audit profile is not in force") ||
		!strings.Contains(cond.Message, "ValidatingAdmissionPolicyBinding kube-agents-fleet-audit-shape is not in the cluster") ||
		!strings.Contains(cond.Message, "no AgentSchedule on it runs") ||
		!strings.Contains(cond.Message, pinRowFirst) || !strings.Contains(cond.Message, pinRowSecond) || strings.Contains(cond.Message, pinRowHelpers) {
		t.Errorf("expected, no binding: condition = %+v, want %s naming why and the two rows", cond, builtinSchedulesReasonProfilePinNotInForce)
	}
	if requeue != profilePinRetry {
		t.Errorf("expected, no binding: requeue = %v, want %v", requeue, profilePinRetry)
	}

	// The binding arrives: the next pass runs them again, and still looks
	// again soon.
	if err := g.c.Create(context.Background(), binding.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	cond, requeue = g.pass(t)
	if got := pinSuspended(t, g); !maps.Equal(got, map[string]bool{pinRowFirst: false, pinRowSecond: false, pinRowHelpers: false}) {
		t.Errorf("expected, in force: suspended = %v, want none", got)
	}
	if cond != nil || requeue != profilePinRetry {
		t.Errorf("expected, in force: condition = %+v, requeue = %v, want none and %v", cond, requeue, profilePinRetry)
	}

	// The policy deleted while in force: the next pass suspends them.
	if err := g.c.Delete(context.Background(), policy.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	cond, _ = g.pass(t)
	if got := pinSuspended(t, g); !got[pinRowFirst] || !got[pinRowSecond] {
		t.Errorf("expected, policy deleted: suspended = %v, want both fleet-audit rows", got)
	}
	if cond == nil || !strings.Contains(cond.Message, "ValidatingAdmissionPolicy kube-agents-fleet-audit-shape is not in the cluster") {
		t.Errorf("expected, policy deleted: condition = %+v, want it to name the policy", cond)
	}

	// A read that fails is not in force, never the last reading.
	g, _ = newPinRig(t, pinTestAgent(), pinFaults{policyGet: func(client.Object) error { return apierrors.NewServiceUnavailable("busy") }}, policy.DeepCopy(), binding.DeepCopy())
	cond, requeue = g.pass(t)
	if got := pinSuspended(t, g); !got[pinRowFirst] || !got[pinRowSecond] || requeue != profilePinRetry || cond == nil || !strings.Contains(cond.Message, "could not read") {
		t.Errorf("expected, read failing: suspended = %v, condition = %+v, requeue = %v, want both suspended, the read named, a pass again in %v", got, cond, requeue, profilePinRetry)
	}

	// The document says the policy doesn't ship: as without the pin.
	pinRepositories(t, pinAdmissionPolicy(fleetAuditProfileName, false))
	g, counts := newPinRig(t, pinTestAgent(), pinFaults{})
	cond, requeue = g.pass(t)
	if got := pinSuspended(t, g); !maps.Equal(got, map[string]bool{pinRowFirst: false, pinRowSecond: false, pinRowHelpers: false}) {
		t.Errorf("not expected, no policy: suspended = %v, want none", got)
	}
	if cond != nil || requeue != 0 || counts.policyReads != 0 {
		t.Errorf("not expected: condition = %+v, requeue = %v, %d policy reads, want none", cond, requeue, counts.policyReads)
	}
}

// With no pin document on the operator, the helpers pin waits for the chart:
// the route switches are off and the condition says once that the operator
// waits, naming the helpers profile. The fleet-audit pin is not expected, as
// on an install made without the chart, which has no fleet-audit policy: its
// built-ins render as they would without the policy, its policy is not read,
// the BuiltinSchedules condition says nothing of it, and FleetAuditNotGated
// says, as information, that it is not gated. Once the document is set the
// informational condition is gone.
func TestTheBuiltinsWaitForThePinDocument(t *testing.T) {
	t.Setenv(profilePinsEnv, "")
	policy, binding := pinPolicyObjects(t, fleetAuditPinPolicyFile)
	agent := pinTestAgent(pinRoutes()...)
	g, counts := newPinRig(t, agent, pinFaults{}, policy, binding)
	helpersRead := g.r.helpersPinForBroker(context.Background(), agent)
	if !helpersRead.waiting || helpersRead.inForce() {
		t.Fatalf("helpers read = %+v, want waiting", helpersRead)
	}
	cond, requeue, err := g.r.reconcileBuiltinSchedules(withHelpersPinRead(context.Background(), helpersRead), g.agent)
	if err != nil {
		t.Fatal(err)
	}
	if got := pinSuspended(t, g); got[pinRowFirst] || got[pinRowSecond] || got[pinRowHelpers] {
		t.Errorf("suspended = %v, want none", got)
	}
	if counts.policyReads != 0 || counts.dryRuns != 0 {
		t.Errorf("%d policy reads and %d dry-runs, want none", counts.policyReads, counts.dryRuns)
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonProfilePinNotInForce || strings.Count(cond.Message, profilePinNoDocument) != 1 ||
		!strings.Contains(cond.Message, "on the helpers profile, "+profilePinRoutesOff) ||
		strings.Contains(cond.Message, fleetAuditProfileName) ||
		strings.Contains(cond.Message, "the admission policy that pins") {
		t.Errorf("condition = %+v, want one waiting part naming the helpers profile alone", cond)
	}
	if requeue != profilePinRetry {
		t.Errorf("requeue = %v, want %v", requeue, profilePinRetry)
	}
	info := g.r.fleetAuditNotGatedCondition(context.Background(), g.agent)
	if info == nil || info.Type != fleetAuditNotGatedConditionType || info.Status != metav1.ConditionTrue || info.Reason != fleetAuditNotGatedReason {
		t.Errorf("FleetAuditNotGated = %+v, want True/%s", info, fleetAuditNotGatedReason)
	}
	pinRepositories(t)
	if info := g.r.fleetAuditNotGatedCondition(context.Background(), g.agent); info != nil {
		t.Errorf("with the document set: FleetAuditNotGated = %+v, want none", info)
	}
}

// With no pin document and no fleet-audit AgentProfile in the namespace,
// FleetAuditNotGated says nothing: there is nothing on the profile to gate.
func TestFleetAuditNotGatedNeedsTheProfile(t *testing.T) {
	t.Setenv(profilePinsEnv, "")
	agent := pinTestAgent()
	r, _ := pinReader(t, pinFaults{}, agent)
	if info := r.fleetAuditNotGatedCondition(context.Background(), agent); info != nil {
		t.Errorf("FleetAuditNotGated = %+v, want none", info)
	}
}

// Each pass writes one BuiltinSchedules condition, whichever pins are not in
// force and for whatever reasons: their parts in its one message.
func TestOnePinConditionPerPass(t *testing.T) {
	pinRepositories(t)
	agent := pinTestAgent(pinRoutes()...)
	g, _ := newPinRig(t, agent, pinFaults{})
	off := profilePinRead{checked: true, notInForce: "the ValidatingAdmissionPolicy kube-agents-helpers-script-paths is not in the cluster"}
	for range 2 {
		cond, _, err := g.r.reconcileBuiltinSchedules(withHelpersPinRead(context.Background(), off), g.agent)
		if err != nil {
			t.Fatal(err)
		}
		if err := g.c.Get(context.Background(), client.ObjectKeyFromObject(g.agent), g.agent); err != nil {
			t.Fatal(err)
		}
		if cond == nil || strings.Count(cond.Message, "the admission policy that pins the") != 2 ||
			!strings.Contains(cond.Message, "pins the helpers profile") || !strings.Contains(cond.Message, "pins the fleet-audit profile") {
			t.Fatalf("condition = %+v, want one message with both pins", cond)
		}
		var found int
		for _, c := range g.agent.Status.Conditions {
			if c.Type == builtinSchedulesConditionType {
				found++
			}
		}
		if found > 1 {
			t.Errorf("%d %s conditions on the agent, want at most one", found, builtinSchedulesConditionType)
		}
	}
}

// An override that suspends a fleet-audit built-in is honoured whether or not
// the pin is in force; one that unsuspends it does not run it while the pin
// is not in force, nor does a direct edit of spec.suspend.
func TestAnOverrideCannotRunAFleetAuditBuiltinWhosePinIsNotInForce(t *testing.T) {
	pinRepositories(t)
	policy, binding := pinPolicyObjects(t, fleetAuditPinPolicyFile)
	agent := pinTestAgent()
	agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{Overrides: []agentv1alpha1.AgentScheduleOverride{
		{Name: pinRowFirst, Suspend: false},
		{Name: pinRowSecond, Suspend: true},
	}}

	g, _ := newPinRig(t, agent, pinFaults{})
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

	g, _ = newPinRig(t, agent, pinFaults{}, policy.DeepCopy(), binding.DeepCopy())
	g.pass(t)
	if got := pinSuspended(t, g); got[pinRowFirst] || !got[pinRowSecond] {
		t.Errorf("in force: suspended = %v, want only %s, which its override suspends", got, pinRowSecond)
	}
}

// The broker step's reading of the helpers pin reaches the BuiltinSchedules
// condition while spec.deployment.env asks for the helper routes.
func TestTheConditionSaysWhenTheHelperRoutesAreOff(t *testing.T) {
	pinRepositories(t, pinAdmissionPolicy(fleetAuditProfileName, false))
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
		g, _ := newPinRig(t, c.agent, pinFaults{})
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
