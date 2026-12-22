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
	"os"
	"strings"
	"testing"

	"github.com/go-logr/logr/funcr"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's default fleet-audit-project repositories (charts/kube-agents/templates/profiles.yaml,
// kube-agents.fleetAuditProjectProfileDefaults), as FLEET_AUDIT_PROJECT_PROFILE_IMAGE_REPOSITORIES
// carries them.
const (
	fapTestWorkerRepo  = "ghcr.io/gke-labs/kube-agents/a2a-worker"
	fapTestPersonaRepo = "ghcr.io/gke-labs/kube-agents/persona-fleet-audit-project"
)

func withFleetAuditProjectImageRepositories(t *testing.T) {
	t.Helper()
	t.Setenv(fleetAuditProjectImageRepositoriesEnv, `{"harness":"`+fapTestWorkerRepo+`","persona":"`+fapTestPersonaRepo+`"}`)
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

// The row carries the gate, and it is the only row on the profile and the only one that does.
func TestTheGCECanaryIsTheGatedProjectRow(t *testing.T) {
	agent := saRoleWatchTestAgent()
	for _, row := range builtinSchedules(agent) {
		onProfile := row.Spec.ProfileRef.Name == fleetAuditProjectProfileName
		if row.ProjectProfileGate != onProfile {
			t.Errorf("%s: ProjectProfileGate %v, on the fleet-audit-project profile %v; every row there, and none elsewhere, is gated", row.Name, row.ProjectProfileGate, onProfile)
		}
		if row.ProjectProfileGate != (row.Name == gceComputeFleetAuditCanaryName) {
			t.Errorf("%s: ProjectProfileGate %v", row.Name, row.ProjectProfileGate)
		}
	}
	if len(fleetAuditProjectGatedRows) != 1 || fleetAuditProjectGatedRows[0] != gceComputeFleetAuditCanaryName {
		t.Fatalf("fleetAuditProjectGatedRows %v", fleetAuditProjectGatedRows)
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
				!strings.Contains(cond.Message, gceComputeFleetAuditCanaryName) || !strings.Contains(cond.Message, fleetAuditProjectPolicyName) {
				t.Fatalf("condition %+v, want %s naming the row, the policy and %s", cond, builtinSchedulesReasonWithheld, c.pin)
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

// Without the repositories the row is withheld; unset, as on an install without the policy,
// silently, and a value the chart wouldn't write is named.
func TestTheGCECanaryIsWithheldWithoutImageRepositories(t *testing.T) {
	for name, value := range map[string]string{
		"unset":      "",
		"not json":   fapTestWorkerRepo,
		"no persona": `{"harness":"` + fapTestWorkerRepo + `"}`,
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(fleetAuditProjectImageRepositoriesEnv, value)
			if value == "" {
				os.Unsetenv(fleetAuditProjectImageRepositoriesEnv)
			}
			// The helpers variable doesn't stand in for this one.
			withHelpersImageRepositories(t)
			agent := saRoleWatchTestAgent()
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
			cond, _, err := saRoleWatchReconciler(c, gceCanaryOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
				t.Fatal("the row was rendered with no repositories to check against")
			}
			if value == "" {
				if cond != nil {
					t.Fatalf("condition %+v with the variable unset, want none", cond)
				}
				return
			}
			if cond == nil || !strings.Contains(cond.Message, fleetAuditProjectImageRepositoriesEnv) {
				t.Fatalf("condition %+v, want one naming %s", cond, fleetAuditProjectImageRepositoriesEnv)
			}
		})
	}
}

// Without the policy, the operator says so in its log once per process, and only where the
// profile is installed.
func TestTheProjectRowWithoutThePolicyIsLoggedOnce(t *testing.T) {
	os.Unsetenv(fleetAuditProjectImageRepositoriesEnv)
	t.Setenv(fleetAuditProjectImageRepositoriesEnv, "")
	for _, installed := range []bool{true, false} {
		agent := saRoleWatchTestAgent()
		objs := []client.Object{agent}
		if installed {
			objs = append(objs, passingFleetAuditProjectProfile(agent.Namespace))
		}
		c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
		r := saRoleWatchReconciler(c, gceCanaryOnly)
		var lines []string
		ctx := logf.IntoContext(context.Background(), funcr.New(func(_, args string) { lines = append(lines, args) }, funcr.Options{}))
		for i := 0; i < 3; i++ {
			r.withdrawGatedBuiltinRows(ctx, agent, gatedBuiltinRowNames()...)
			if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
				t.Fatal(err)
			}
		}
		n := 0
		for _, l := range lines {
			if strings.Contains(l, fleetAuditProjectNoPolicyLogMsg) {
				n++
			}
		}
		if want := map[bool]int{true: 1, false: 0}[installed]; n != want {
			t.Errorf("installed %v: logged %d times, want %d", installed, n, want)
		}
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
	reason, render := r.fleetAuditProjectVerdict(context.Background(), agent, gceCanaryOnly(agent)[0])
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
			if _, render := r.fleetAuditProjectVerdict(context.Background(), agent, gceCanaryOnly(agent)[0]); render {
				t.Fatalf("%s: the gate rendered the row", c.name)
			}
		})
	}
}

// A row that sets the gate but isn't one of the profile's own is withheld with the reason, not
// checked against this profile's pins.
func TestAnotherRowSettingTheProjectGateIsWithheld(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingFleetAuditProjectProfile(agent.Namespace)).Build()
	r := saRoleWatchReconciler(c, gceCanaryOnly)
	row := gceCanaryOnly(agent)[0]
	for name, mutate := range map[string]func(*builtinSchedule){
		"another name":    func(b *builtinSchedule) { b.Name = "other-canary" },
		"another profile": func(b *builtinSchedule) { b.Spec.ProfileRef.Name = "fleet-audit" },
	} {
		b := row
		b.Spec.ProfileRef = row.Spec.ProfileRef
		mutate(&b)
		if reason, render := r.gatedRowVerdict(context.Background(), agent, b); render || !strings.Contains(reason, "pin gate") {
			t.Errorf("%s: verdict %v %q, want withheld with the reason", name, render, reason)
		}
	}
}

// An already-rendered row is deleted first in the pass once its profile fails a pin, and nothing
// else is touched.
func TestARenderedGCECanaryIsDeletedWhenAPinFails(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	agent := saRoleWatchTestAgent()
	profile := passingFleetAuditProjectProfile(agent.Namespace)
	profile.Spec.Delegates = true
	other := ownedSARoleWatchSchedule(t, agent)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile, ownedGCECanarySchedule(t, agent), other).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	if d := r.withdrawGatedBuiltinRows(context.Background(), agent, fleetAuditProjectGatedRows...); d != 0 {
		t.Fatalf("requeue %s, want none", d)
	}
	if scheduleIn(t, c, agent.Namespace, gceComputeFleetAuditCanaryName) != nil {
		t.Fatal("the rendered row survived a failed pin")
	}
	if scheduleIn(t, c, agent.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatal("withdrawing the project row deleted another schedule")
	}
}

// Two gated rows that can't be withdrawn in one pass write one condition naming both, and the
// next pass, failing the same way, writes nothing: no status write loop between them.
func TestTwoFailedWithdrawalsWriteOneCondition(t *testing.T) {
	withFleetAuditProjectImageRepositories(t)
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	writes := 0
	c := fake.NewClientBuilder().WithScheme(setupScheme()).
		WithObjects(agent, failingHelpersProfile(agent.Namespace), func() *agentv1alpha1.AgentProfile {
			p := passingFleetAuditProjectProfile(agent.Namespace)
			p.Spec.Delegates = true
			return p
		}(), ownedSARoleWatchSchedule(t, agent), ownedGCECanarySchedule(t, agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{
			Delete: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
				return apierrors.NewInternalError(errors.New("delete refused"))
			},
			SubResourceUpdate: func(ctx context.Context, cl client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
				writes++
				return cl.SubResource(sub).Update(ctx, obj, opts...)
			},
		}).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	for pass := 1; pass <= 2; pass++ {
		var stored agentv1alpha1.PlatformAgent
		if err := c.Get(context.Background(), client.ObjectKeyFromObject(agent), &stored); err != nil {
			t.Fatal(err)
		}
		if d := r.withdrawGatedBuiltinRows(context.Background(), &stored, gatedBuiltinRowNames()...); d != saRoleWatchWithdrawRequeue {
			t.Fatalf("pass %d: requeue %s, want %s", pass, d, saRoleWatchWithdrawRequeue)
		}
		if pass == 1 {
			cond := meta.FindStatusCondition(stored.Status.Conditions, builtinSchedulesConditionType)
			if cond == nil || !strings.Contains(cond.Message, saRoleWatchCanaryName) || !strings.Contains(cond.Message, gceComputeFleetAuditCanaryName) {
				t.Fatalf("condition %+v, want one naming both rows", cond)
			}
		}
	}
	if writes != 1 {
		t.Fatalf("%d status writes over two passes, want 1", writes)
	}
}
