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
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The classifier of the API server's answer to the pin probe: only the
// API server's refusal by the pin's own policy, through its binding, of an
// update of the pinned AgentProfile counts; every other answer is not.
func TestThePinProbeOutcomeIsTheRefusalOfThePinsPolicyAlone(t *testing.T) {
	const profile, policy = fleetAuditProfileName, fleetAuditProfilePinPolicyName
	agentProfiles := schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: profilePinAgentProfileResource}
	policyMessage := func(name, binding string) string {
		return fmt.Sprintf("ValidatingAdmissionPolicy '%s' with binding '%s' denied request: no tools", name, binding)
	}
	asInvalidReason := func(err error) error {
		var status *apierrors.StatusError
		if errors.As(err, &status) {
			status.ErrStatus.Reason = metav1.StatusReasonInvalid
			status.ErrStatus.Code = 422
		}
		return err
	}
	for _, c := range []struct {
		name string
		err  error
		want profilePinProbeOutcome
	}{
		{"refused by the pin's policy", pinProbeRefusal(profile, policy), profilePinProbeRefusedByPolicyOutcome},
		{"refused by the pin's policy, wrapped", fmt.Errorf("patch: %w", pinProbeRefusal(profile, policy)), profilePinProbeRefusedByPolicyOutcome},
		{"admitted", nil, profilePinProbeAdmittedOutcome},
		{"refused by another policy", pinProbeRefusal(profile, "another-policy"), profilePinProbeRefusedElsewhereOutcome},
		{"refused by a policy whose name starts with the pin's", pinProbeRefusal(profile, policy+"-extra"), profilePinProbeRefusedElsewhereOutcome},
		{"refused by the pin's policy through another binding", apierrors.NewForbidden(agentProfiles, profile, errors.New(policyMessage(policy, "another-binding"))), profilePinProbeRefusedElsewhereOutcome},
		{"refused by the pin's policy without a binding named", apierrors.NewForbidden(agentProfiles, profile, fmt.Errorf("ValidatingAdmissionPolicy '%s' denied request: no tools", policy)), profilePinProbeRefusedElsewhereOutcome},
		{"refused by the pin's policy for another profile", pinProbeRefusal(helpersProfileName, policy), profilePinProbeRefusedElsewhereOutcome},
		{"refused by the pin's policy, of another resource", apierrors.NewForbidden(schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: "agentschedules"}, profile, errors.New(policyMessage(policy, policy))), profilePinProbeRefusedElsewhereOutcome},
		{"the pin's policy wording with reason Invalid", asInvalidReason(pinProbeRefusal(profile, policy)), profilePinProbeRefusedElsewhereOutcome},
		{"refused by a webhook quoting the policy", apierrors.NewForbidden(agentProfiles, profile, fmt.Errorf("admission webhook %q denied the request: %s", "w.example", policyMessage(policy, policy))), profilePinProbeRefusedElsewhereOutcome},
		{"refused by RBAC", apierrors.NewForbidden(agentProfiles, profile, errors.New(`User "x" cannot patch resource "agentprofiles"`)), profilePinProbeRefusedElsewhereOutcome},
		{"invalid", apierrors.NewInvalid(schema.GroupKind{Group: agentv1alpha1.GroupVersion.Group, Kind: profilePinAgentProfileKind}, profile, nil), profilePinProbeRefusedElsewhereOutcome},
		{"a conflict", apierrors.NewConflict(agentProfiles, profile, errors.New("the object has been modified")), profilePinProbeConflictOutcome},
		{"unavailable", apierrors.NewServiceUnavailable("busy"), profilePinProbeFailedOutcome},
		{"a plain error quoting the policy", errors.New(policyMessage(policy, policy)), profilePinProbeFailedOutcome},
	} {
		if got := profilePinProbeOutcomeOf(c.err, profile, policy); got != c.want {
			t.Errorf("%s: outcome %d, want %d", c.name, got, c.want)
		}
	}
	var zero profilePinProbeOutcome
	if zero != profilePinProbeFailedOutcome {
		t.Errorf("the zero outcome is %d, want the failure", zero)
	}
}

// Each pin's probe is a fixed update of spec.tools alone, tied to a
// validation of the pin's policy copy that refuses any spec.tools entry:
// a change of the copy that drops or rewrites that validation, or of the
// probe, fails here (and the envtest
// TestThePinProbeIsRefusedByTheValidationItNamesEnvtest runs the probe
// against that one validation in a real API server).
func TestThePinProbeIsTiedToAValidationOfThePolicyCopy(t *testing.T) {
	for _, pin := range fireTimeProfilePins {
		if !slices.Contains(pin.policyCopy.validations, pin.probe.refusedBy) {
			t.Errorf("%s: the probe's validation is not in the policy copy", pin.profile)
		}
		if !strings.Contains(normalizeCEL(pin.probe.refusedBy), "(!has(object.spec.tools) || size(object.spec.tools) == 0)") &&
			normalizeCEL(pin.probe.refusedBy) != "!has(object.spec.tools) || size(object.spec.tools) == 0" {
			t.Errorf("%s: the probe's validation %q does not refuse every spec.tools entry", pin.profile, pin.probe.refusedBy)
		}
		var spec map[string]json.RawMessage
		if err := json.Unmarshal([]byte(pin.probe.spec), &spec); err != nil {
			t.Fatalf("%s: the probe's spec: %v", pin.profile, err)
		}
		if len(spec) != 1 || spec["tools"] == nil {
			t.Errorf("%s: the probe's spec sets %v, want spec.tools alone", pin.profile, spec)
		}
		var typed agentv1alpha1.AgentProfileSpec
		if err := json.Unmarshal([]byte(pin.probe.spec), &typed); err != nil || len(typed.Tools) == 0 {
			t.Errorf("%s: the probe's spec is not a non-empty spec.tools (%v)", pin.profile, err)
		}
		// The patch is the probe and the resourceVersion read, nothing else.
		var patch map[string]map[string]json.RawMessage
		if err := json.Unmarshal(profilePinProbePatch(pin.probe, "42"), &patch); err != nil {
			t.Fatalf("%s: the probe patch: %v", pin.profile, err)
		}
		if len(patch) != 2 || len(patch["metadata"]) != 1 || string(patch["metadata"]["resourceVersion"]) != `"42"` || len(patch["spec"]) != 1 {
			t.Errorf("%s: the probe patch is %s", pin.profile, profilePinProbePatch(pin.probe, "42"))
		}
	}
}
