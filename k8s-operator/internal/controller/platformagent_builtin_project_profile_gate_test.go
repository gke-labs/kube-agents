/*
Copyright 2026 The Kubernetes Authors.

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
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's default fleet-audit-project repositories (charts/kube-agents/templates/profiles.yaml,
// kube-agents.fleetAuditProjectProfileDefaults), as the fleet-audit-project entry of the pin
// document carries them.
const (
	fapTestWorkerRepo  = "ghcr.io/gke-labs/kube-agents/a2a-worker"
	fapTestPersonaRepo = "ghcr.io/gke-labs/kube-agents/persona-fleet-audit-project"
)

func withFleetAuditProjectImageRepositories(t *testing.T) {
	t.Helper()
	t.Setenv(profilePinsEnv, `{"helpers":`+testHelpersPins(true)+`,"fleet-audit-project":`+testFleetAuditProjectPins(true, true)+`}`)
}

// testFleetAuditProjectPins is the fleet-audit-project entry of the pin document, as the chart
// writes it, with the policy and the profile shipping or not.
func testFleetAuditProjectPins(admissionPolicy, profileShips bool) string {
	return fmt.Sprintf(`{"admissionPolicy":%t,"profileShips":%t,"images":{"harness":%q,"persona":%q}}`, admissionPolicy, profileShips, fapTestWorkerRepo, fapTestPersonaRepo)
}

// passingFleetAuditProjectProfile is the profile as the chart renders it, which passes every pin.
func passingFleetAuditProjectProfile(namespace string) *agentv1alpha1.AgentProfile {
	return &agentv1alpha1.AgentProfile{
		ObjectMeta: metav1.ObjectMeta{Name: fleetAuditProjectProfileName, Namespace: namespace},
		Spec: agentv1alpha1.AgentProfileSpec{
			Persona:      agentv1alpha1.AgentProfilePersona{Image: fapTestPersonaRepo + ":0.20.0"},
			Harness:      agentv1alpha1.AgentProfileHarness{Image: fapTestWorkerRepo + ":0.20.0" + saRoleWatchTestDigest},
			AllowedTiers: []string{"read", "unattended"},
			Parameters:   []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}, {Name: "dry_run"}},
		},
	}
}

// gceCanaryOnly is a table of the gce-compute-fleet-audit canary alone.
func gceCanaryOnly(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	for _, row := range builtinSchedules(agent) {
		if row.Name == gceComputeFleetAuditCanaryName {
			return []builtinSchedule{row}
		}
	}
	return nil
}

// ownedGCECanarySchedule is the gce canary as an earlier pass rendered it.
func ownedGCECanarySchedule(t *testing.T, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentSchedule {
	t.Helper()
	row := gceCanaryOnly(agent)[0]
	spec, applied := desiredBuiltinSpec(agent, row, nil)
	sched := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{
		Name: row.Name, Namespace: agent.Namespace,
		Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
	}, Spec: spec}
	setBuiltinAnnotations(row, sched, applied)
	if err := controllerutil.SetControllerReference(agent, sched, setupScheme()); err != nil {
		t.Fatal(err)
	}
	return sched
}

// The row carries the pin gate, as every row on the profile must; the profile has its pin
// check and the row its project requirement; and the row is on the retired list, so a later
// release that drops it still withdraws it.
func TestTheGCECanaryIsTheGatedProjectRow(t *testing.T) {
	agent := saRoleWatchTestAgent()
	for _, row := range builtinSchedules(agent) {
		if row.Spec.ProfileRef.Name != fleetAuditProjectProfileName {
			continue
		}
		if !row.PinGate {
			t.Errorf("%s runs the fleet-audit-project profile without the pin gate", row.Name)
		}
		// Every row on the profile runs for a project, so each has the project
		// requirement: the profile's pins alone don't check the row's parameter.
		if _, ok := pinRowRequirements[row.Name]; !ok {
			t.Errorf("%s runs the fleet-audit-project profile with no pinRowRequirements entry", row.Name)
		}
	}
	if _, ok := profilePinChecks[fleetAuditProjectProfileName]; !ok {
		t.Fatal("no pin check for the fleet-audit-project profile")
	}
	if _, ok := pinRowRequirements[gceComputeFleetAuditCanaryName]; !ok {
		t.Fatal("no project requirement for the gce canary")
	}
	if !slices.Contains(pinGateRetiredRows, gceComputeFleetAuditCanaryName) {
		t.Fatal("the gce canary isn't on pinGateRetiredRows")
	}
}

// On a profile that passes every pin, in the release namespace, with the repositories set and a
// management project, the row renders and nothing is said.
func TestTheGCECanaryRendersOnAPinnedProjectProfile(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, gceCanaryOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	sched := scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName)
	if sched == nil || !ownedBuiltinSchedule(sched, agent) {
		t.Fatalf("the canary wasn't rendered as the operator's on a pinned profile: %+v", sched)
	}
	if got := sched.Spec.Parameters[builtinProjectParameter]; got != saRoleWatchTestProject {
		t.Fatalf("project %q, want %q", got, saRoleWatchTestProject)
	}
}

// Every shape the chart's policy refuses withholds the row, the condition naming that pin and
// the row, and the targetShape the CRD refuses before the policy runs does too.
func TestTheGCECanaryIsWithheldOnEachFailedPin(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	cases := fapRefusedShapes(fapTestWorkerRepo, fapTestPersonaRepo)
	cases = append(cases, fapRefusedShape{"a target shape", "", "targetShape:", func(p *agentv1alpha1.AgentProfile) { p.Spec.TargetShape = "namespace" }})
	for _, c := range cases {
		t.Run(c.what, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			profile := passingFleetAuditProjectProfile(agent.Namespace)
			c.mutate(profile)
			if failed := fleetAuditProjectPinFailures(profile, fapTestWorkerRepo, fapTestPersonaRepo); !fapPinFailuresName(failed, c.pin) {
				t.Fatalf("pin failures %q, want only %s", failed, c.pin)
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(cl, gceCanaryOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if scheduleIn(t, cl, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
				t.Fatal("the row was rendered on a profile that fails a pin")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, c.pin) ||
				!strings.Contains(cond.Message, gceComputeFleetAuditCanaryName) || !strings.Contains(cond.Message, fleetAuditProjectProfileName) {
				t.Fatalf("condition %+v, want %s naming the row, the profile and %s", cond, builtinSchedulesReasonWithheld, c.pin)
			}
		})
	}
	// The chart's own shape, with a tag only, a digest only, or both, passes.
	for _, image := range []string{fapTestPersonaRepo + ":1", fapTestPersonaRepo + saRoleWatchTestDigest, fapTestPersonaRepo + ":1" + saRoleWatchTestDigest} {
		p := passingFleetAuditProjectProfile(builtinTestNS)
		p.Spec.Persona.Image = image
		if failed := fleetAuditProjectPinFailures(p, fapTestWorkerRepo, fapTestPersonaRepo); len(failed) > 0 {
			t.Errorf("persona %s: %q, want no failure", image, failed)
		}
	}
	// No tiers at all is what the policy admits too (!has(allowedTiers)).
	p := passingFleetAuditProjectProfile(builtinTestNS)
	p.Spec.AllowedTiers = nil
	if failed := fleetAuditProjectPinFailures(p, fapTestWorkerRepo, fapTestPersonaRepo); len(failed) > 0 {
		t.Errorf("no tiers: %q, want no failure", failed)
	}
}

// The pin document decides too: unset (an operator ahead of its chart) withholds the row
// silently; a document without the profile's entry, an entry the chart wouldn't write, or one
// saying the chart ships no policy or no profile withholds it with the reason.
func TestTheGCECanaryIsWithheldWithoutAUsablePinEntry(t *testing.T) {
	for _, c := range []struct {
		name, doc, want string
	}{
		{name: "document unset"},
		{name: "no entry", doc: `{"helpers":` + testHelpersPins(true) + `}`, want: "no pins configured for profile fleet-audit-project"},
		{name: "no persona", doc: `{"fleet-audit-project":{"admissionPolicy":true,"profileShips":true,"images":{"harness":"` + fapTestWorkerRepo + `"}}}`, want: "malformed"},
		{name: "no admissionPolicy", doc: `{"fleet-audit-project":{"profileShips":true,"images":{"harness":"` + fapTestWorkerRepo + `","persona":"` + fapTestPersonaRepo + `"}}}`, want: "malformed"},
		{name: "no profileShips", doc: `{"fleet-audit-project":{"admissionPolicy":true,"images":{"harness":"` + fapTestWorkerRepo + `","persona":"` + fapTestPersonaRepo + `"}}}`, want: "malformed"},
		{name: "not an object", doc: `{"fleet-audit-project":"` + fapTestWorkerRepo + `"}`, want: "malformed"},
		{name: "no policy", doc: `{"fleet-audit-project":` + testFleetAuditProjectPins(false, true) + `}`, want: "no-admission-policy"},
		{name: "profile not shipped", doc: `{"fleet-audit-project":` + testFleetAuditProjectPins(true, false) + `}`, want: "profile-not-shipped"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv(profilePinsEnv, c.doc)
			if c.doc == "" {
				os.Unsetenv(profilePinsEnv)
			}
			agent := saRoleWatchTestAgent()
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
			cond, _, err := saRoleWatchReconciler(cl, gceCanaryOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if scheduleIn(t, cl, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
				t.Fatal("the row was rendered without a usable pin entry")
			}
			if c.want == "" {
				if cond != nil {
					t.Fatalf("condition %+v with the document unset, want none", cond)
				}
				return
			}
			if cond == nil || !strings.Contains(cond.Message, c.want) {
				t.Fatalf("condition %+v, want one naming %q", cond, c.want)
			}
		})
	}
}

// Outside the release namespace the row is withheld silently: the policy holds a profile of
// that name only in the release's own namespace.
func TestTheGCECanaryRendersOnlyInTheReleaseNamespace(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
	for _, ns := range []string{"", "another-namespace"} {
		r := saRoleWatchReconciler(c, gceCanaryOnly)
		r.OperatorNamespace = ns
		cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
		if err != nil || cond != nil {
			t.Fatalf("operator namespace %q: err = %v, condition = %+v, want neither", ns, err, cond)
		}
		if scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
			t.Fatalf("operator namespace %q: the row was rendered outside the release namespace", ns)
		}
	}
}

// Without a management project the row is withheld with the reason.
func TestTheGCECanaryIsWithheldWithoutAManagementProject(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := builtinTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, gceCanaryOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
		t.Fatal("the row was rendered with no project")
	}
	if cond == nil || !strings.Contains(cond.Message, "management project") {
		t.Fatalf("condition %+v, want one naming the management project", cond)
	}
}

// A profile read that fails withholds the row with the error.
func TestTheGCECanaryIsWithheldWhenTheProfileCannotBeRead(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).
		WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
				return apierrors.NewInternalError(errors.New("etcd unavailable"))
			}
			return cl.Get(ctx, key, obj, opts...)
		}}).Build()
	r := saRoleWatchReconciler(c, gceCanaryOnly)
	reason, render := r.pinGateVerdict(context.Background(), agent, gceCanaryOnly(agent)[0])
	if render || !strings.Contains(reason, "could not be read") {
		t.Fatalf("verdict %v %q, want withheld naming the read", render, reason)
	}
}

// With no fleet-audit-project profile to read (not found, or no AgentProfile CRD) or a role
// that can't read AgentProfiles, the gate itself withholds the row, whatever else would also
// drop it.
func TestTheGCECanaryIsWithheldWithNoReadableProfile(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	noMatch := &meta.NoKindMatchError{GroupKind: schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "AgentProfile"}}
	for _, c := range []struct {
		name   string
		objs   []client.Object
		get    error
		unread bool
	}{
		{name: "profile not found"},
		{name: "no AgentProfile CRD", objs: []client.Object{passingFleetAuditProjectProfile(agent.Namespace)}, get: noMatch},
		{name: "AgentProfiles unreadable", objs: []client.Object{passingFleetAuditProjectProfile(agent.Namespace)}, unread: true},
	} {
		t.Run(c.name, func(t *testing.T) {
			getErr := c.get
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append([]client.Object{agent}, c.objs...)...).
				WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, w client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
					if _, ok := obj.(*agentv1alpha1.AgentProfile); ok && getErr != nil {
						return getErr
					}
					return w.Get(ctx, key, obj, opts...)
				}}).Build()
			r := saRoleWatchReconciler(cl, gceCanaryOnly)
			r.agentProfilesUnreadable = c.unread
			if _, render := r.pinGateVerdict(context.Background(), agent, gceCanaryOnly(agent)[0]); render {
				t.Fatalf("%s: the gate rendered the row", c.name)
			}
		})
	}
}

// An already-rendered row is deleted first in the pass once its profile fails a pin, and nothing
// else is touched.
func TestARenderedGCECanaryIsDeletedWhenAPinFails(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	profile := passingFleetAuditProjectProfile(agent.Namespace)
	profile.Spec.Delegates = true
	// sa-role-watch on a passing helpers profile, which the same withdrawal judges and keeps.
	other := ownedSARoleWatchSchedule(t, agent)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile, passingHelpersProfile(agent.Namespace), ownedGCECanarySchedule(t, agent), other).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	if d := r.withdrawPinGateRows(context.Background(), agent); d != 0 {
		t.Fatalf("requeue %s, want none", d)
	}
	if scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
		t.Fatal("the rendered row survived a failed pin")
	}
	if scheduleIn(t, c, agent.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatal("withdrawing the project row deleted another schedule")
	}
}
