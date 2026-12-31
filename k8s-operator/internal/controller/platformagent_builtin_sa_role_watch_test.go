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
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/go-logr/logr/funcr"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's default helpers repositories (charts/kube-agents/templates/profiles.yaml,
// kube-agents.helpersProfileDefaults), as the pin document carries them.
const (
	saRoleWatchTestWorkerRepo  = "ghcr.io/gke-labs/kube-agents/a2a-worker"
	saRoleWatchTestPersonaRepo = "ghcr.io/gke-labs/kube-agents/persona-helpers"
	saRoleWatchTestProject     = "mgmt-project"
	saRoleWatchTestDigest      = "@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)

// testSARoleWatchPath is the sa-role-watch script's pinned path, as the chart's pin document
// carries it (kube-agents.helpersScriptPaths).
const testSARoleWatchPath = "/opt/kube-agents/scripts/helpers/sa_role_watch.py"

// testMemoryDreamPath is the memory-dream script's pinned path, as the chart's pin document
// carries it.
const testMemoryDreamPath = "/opt/kube-agents/scripts/helpers/memory_dream_row.py"

// testHelpersPins is the helpers entry of the pin document the chart writes, with the
// chart's default repositories and the memory-dream and sa-role-watch paths.
func testHelpersPins(admissionPolicy bool) string {
	return fmt.Sprintf(`{"admissionPolicy":%t,"profileShips":true,"images":{"harness":%q,"persona":%q},"scriptsOnly":true,"tools":"none","scriptPaths":{"memory-dream":%q,"sa-role-watch":%q}}`,
		admissionPolicy, saRoleWatchTestWorkerRepo, saRoleWatchTestPersonaRepo, testMemoryDreamPath, testSARoleWatchPath)
}

// withHelpersImageRepositories sets the chart's pin document with the helpers entry.
func withHelpersImageRepositories(t *testing.T) {
	t.Helper()
	t.Setenv(profilePinsEnv, `{"helpers":`+testHelpersPins(true)+`}`)
}

// saRoleWatchTestAgent is a PlatformAgent with a management project.
func saRoleWatchTestAgent() *agentv1alpha1.PlatformAgent {
	agent := builtinTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: saRoleWatchTestProject}
	return agent
}

// passingHelpersProfile is a helpers profile that passes every pin, as the chart renders it.
func passingHelpersProfile(namespace string) *agentv1alpha1.AgentProfile {
	return &agentv1alpha1.AgentProfile{
		ObjectMeta: metav1.ObjectMeta{Name: helpersProfileName, Namespace: namespace},
		Spec: agentv1alpha1.AgentProfileSpec{
			Persona:     agentv1alpha1.AgentProfilePersona{Image: saRoleWatchTestPersonaRepo + ":0.20.0"},
			Harness:     agentv1alpha1.AgentProfileHarness{Image: saRoleWatchTestWorkerRepo + ":0.20.0" + saRoleWatchTestDigest},
			ScriptsOnly: true,
			Scripts: []agentv1alpha1.AgentProfileScript{
				{Name: feedbackPromptScript, Path: "/opt/kube-agents/scripts/helpers/feedback_prompt_row.py"},
				{Name: saRoleWatchScript, Path: testSARoleWatchPath},
				{Name: memoryDreamScript, Path: testMemoryDreamPath, Bus: true},
			},
		},
	}
}

// saRoleWatchOnly is a table of the sa-role-watch row alone.
func saRoleWatchOnly(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	return []builtinSchedule{saRoleWatchRow(agent)}
}

func saRoleWatchReconciler(c client.Client, table func(*agentv1alpha1.PlatformAgent) []builtinSchedule) *PlatformAgentReconciler {
	return &PlatformAgentReconciler{Client: c, Scheme: c.Scheme(), BuiltinSchedules: table, OperatorNamespace: builtinTestNS}
}

// saRoleWatchSchedule reads the rendered row, nil when there is none.
func renderedSARoleWatch(t *testing.T, c client.Client) *agentv1alpha1.AgentSchedule {
	t.Helper()
	var sched agentv1alpha1.AgentSchedule
	err := c.Get(context.Background(), client.ObjectKey{Namespace: builtinTestNS, Name: saRoleWatchCanaryName}, &sched)
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	return &sched
}

// The canary runs the helpers profile's sa-role-watch script hourly at :25 on the
// PlatformAgent's management project and namespace, in shadow, posting nothing for a
// clean run.
func TestSARoleWatchCanaryRow(t *testing.T) {
	agent := saRoleWatchTestAgent()
	row := saRoleWatchRow(agent)
	if row.Name != "sa-role-watch-canary" || !row.Canary || !row.PinGate || row.StoredReport || row.RunNowOnly {
		t.Fatalf("row %s canary=%v saRoleWatchGate=%v storedReport=%v runNowOnly=%v, want sa-role-watch-canary, a gated canary", row.Name, row.Canary, row.PinGate, row.StoredReport, row.RunNowOnly)
	}
	if row.Spec.ProfileRef.Name != "helpers" || row.Spec.Script != "sa-role-watch" || row.Spec.Prompt != "" || row.Spec.Schedule != "25 * * * *" {
		t.Fatalf("row spec %+v, want the helpers profile's sa-role-watch script at :25 with no prompt", row.Spec)
	}
	if !row.Spec.Delivery.SilentWhenClean {
		t.Fatal("the row doesn't set silentWhenClean: a clean run would post")
	}
	want := map[string]string{"management_project": saRoleWatchTestProject, "namespace": builtinTestNS}
	if !maps.Equal(row.Spec.Parameters, want) {
		t.Fatalf("parameters %v, want %v", row.Spec.Parameters, want)
	}
	spec, _ := desiredBuiltinSpec(agent, row, nil)
	if spec.Parameters[builtinDryRunParameter] != "true" || spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal || !spec.Delivery.SilentWhenClean {
		t.Fatalf("rendered parameters %v, delivery %+v: a canary runs dry and delivers locally, and this one keeps silentWhenClean", spec.Parameters, spec.Delivery)
	}
	other := saRoleWatchTestAgent()
	other.Namespace = "team-a"
	if got := saRoleWatchRow(other).Spec.Parameters["namespace"]; got != "team-a" {
		t.Fatalf("namespace parameter %q for an agent in team-a", got)
	}
}

// On a helpers profile that passes every pin the row is created, with what it runs.
func TestSARoleWatchRendersOnAPinnedProfile(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	sched := renderedSARoleWatch(t, c)
	if sched == nil {
		t.Fatal("sa-role-watch-canary wasn't rendered on a pinned helpers profile")
	}
	if !ownedBuiltinSchedule(sched, agent) {
		t.Fatalf("the schedule doesn't carry the operator's marks: %+v", sched.ObjectMeta)
	}
	s := sched.Spec
	if s.Script != saRoleWatchScript || s.ProfileRef.Name != helpersProfileName || s.Schedule != saRoleWatchSchedule ||
		!s.Delivery.SilentWhenClean || s.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("schedule spec %+v", s)
	}
	want := map[string]string{"management_project": saRoleWatchTestProject, "namespace": builtinTestNS, "dry_run": "true"}
	if !maps.Equal(s.Parameters, want) {
		t.Fatalf("parameters %v, want %v", s.Parameters, want)
	}
}

// Each failed pin withholds the row, and the condition names that pin and no other.
func TestSARoleWatchIsWithheldOnEachFailedPin(t *testing.T) {
	withHelpersImageRepositories(t)
	pins := []string{"scriptPaths.sa-role-watch:", "scriptsOnly:", "tools:", "images.persona:", "images.harness:"}
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentProfile)
		pin    string
		says   string
	}{
		{"path repointed", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts[1].Path = "/opt/kube-agents/scripts/helpers/other.py"
		}, "scriptPaths.sa-role-watch:", `"/opt/kube-agents/scripts/helpers/other.py"`},
		{"no entry", func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = p.Spec.Scripts[:1] }, "scriptPaths.sa-role-watch:", "no sa-role-watch entry"},
		{"scriptsOnly off", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = false }, "scriptsOnly:", "isn't true"},
		{"a tool", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "kubectl", Image: "example.com/kubectl:1"}}
		}, "tools:", "1 entries"},
		{"persona elsewhere", func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = "example.com/evil/persona-helpers:1" }, "images.persona:", `"example.com/evil/persona-helpers:1"`},
		{"persona sibling repository", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Persona.Image = saRoleWatchTestPersonaRepo + "-evil:1"
		}, "images.persona:", saRoleWatchTestPersonaRepo + "-evil:1"},
		{"persona untagged", func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = saRoleWatchTestPersonaRepo }, "images.persona:", saRoleWatchTestPersonaRepo},
		{"harness elsewhere", func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = "example.com/worker:1" }, "images.harness:", `"example.com/worker:1"`},
		{"harness subpath", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image = saRoleWatchTestWorkerRepo + "/sub:1"
		}, "images.harness:", saRoleWatchTestWorkerRepo + "/sub:1"},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			profile := passingHelpersProfile(agent.Namespace)
			c.mutate(profile)
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(cl, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if renderedSARoleWatch(t, cl) != nil {
				t.Fatal("the row was rendered on a profile that fails a pin")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld {
				t.Fatalf("condition %+v, want reason %s", cond, builtinSchedulesReasonWithheld)
			}
			if !strings.Contains(cond.Message, c.pin) || !strings.Contains(cond.Message, c.says) || !strings.Contains(cond.Message, saRoleWatchCanaryName) {
				t.Fatalf("message %q doesn't name %s %s", cond.Message, c.pin, c.says)
			}
			for _, other := range pins {
				if other != c.pin && strings.Contains(cond.Message, other) {
					t.Errorf("message %q names %s, which the profile passes", cond.Message, other)
				}
			}
		})
	}
}

// With no helpers profile the row isn't rendered, and nothing is said: that is the default
// install, where profiles.helpers is off.
func TestSARoleWatchIsNotRenderedWithoutTheProfile(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	other := passingHelpersProfile("another-namespace")
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, other).Build()
	cond, _, err := saRoleWatchReconciler(c, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	if renderedSARoleWatch(t, c) != nil {
		t.Fatal("the row was rendered with no helpers profile in the agent's namespace")
	}
}

// A profile read that fails, for any reason but not-found, withholds the row and names the
// error, and an existing row is deleted, alone or beside other rows on the profile (whose
// read then fails the pass).
func TestSARoleWatchIsWithheldWhenTheProfileCannotBeRead(t *testing.T) {
	withHelpersImageRepositories(t)
	for name, readErr := range map[string]error{
		"server error": apierrors.NewInternalError(errors.New("etcd unavailable")),
		"forbidden":    apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentprofiles"}, "helpers", errors.New("denied")),
		"other":        errors.New("cache not synced"),
	} {
		t.Run(name, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			rig := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
			if _, _, err := saRoleWatchReconciler(rig, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent); err != nil || renderedSARoleWatch(t, rig) == nil {
				t.Fatalf("setup: err %v, or the row wasn't rendered", err)
			}
			existing := renderedSARoleWatch(t, rig)
			existing.ResourceVersion = ""
			for _, table := range []struct {
				name string
				rows func(*agentv1alpha1.PlatformAgent) []builtinSchedule
			}{{"alone", saRoleWatchOnly}, {"shipped table", builtinSchedules}} {
				failing := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace), existing.DeepCopy()).
					WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
						if _, ok := obj.(*agentv1alpha1.AgentProfile); ok {
							return readErr
						}
						return cl.Get(ctx, key, obj, opts...)
					}}).Build()
				cond, _, err := saRoleWatchReconciler(failing, table.rows).reconcileBuiltinSchedules(context.Background(), agent)
				if renderedSARoleWatch(t, failing) != nil {
					t.Fatalf("%s: the existing row survived an unreadable profile (err %v)", table.name, err)
				}
				// Alone, nothing else reads the profile, so the pass ends with the reason. With
				// the shipped table, feedback-prompt-canary's read of the same profile fails the
				// pass, except on a 403, which installedProfileRows reads as not installed.
				passes := table.name == "alone" || apierrors.IsForbidden(readErr)
				switch {
				case passes && (err != nil || cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "could not be read")):
					t.Fatalf("%s: err = %v, condition = %+v, want the reason %s naming the read", table.name, err, cond, builtinSchedulesReasonWithheld)
				case !passes && (err == nil || cond != nil || !strings.Contains(err.Error(), "read AgentProfile")):
					t.Fatalf("%s: err = %v, condition = %+v, want the profile read's error and no condition", table.name, err, cond)
				}
			}
		})
	}
}

// Without the pin document, the row is withheld with nothing said (an operator ahead of its
// chart). A document the chart wouldn't write, one that doesn't cover the helpers profile,
// a helpers entry missing a field, or a policy that doesn't render, withholds it loudly,
// naming why.
func TestSARoleWatchIsWithheldWithoutItsPins(t *testing.T) {
	for name, tc := range map[string]struct{ value, want string }{
		"unset":                  {"", ""},
		"blank":                  {"  ", ""},
		"not json":               {"ghcr.io/gke-labs/kube-agents/a2a-worker", "the pin document is malformed"},
		"null":                   {"null", "the pin document is malformed"},
		"no helpers entry":       {`{"fleet-audit-project":{}}`, "no pins configured for profile helpers"},
		"empty":                  {`{}`, "no pins configured for profile helpers"},
		"no persona":             {`{"helpers":{"admissionPolicy":true,"profileShips":true,"images":{"harness":"` + saRoleWatchTestWorkerRepo + `"},"scriptsOnly":true,"tools":"none","scriptPaths":{}}}`, "the pins for profile helpers are malformed"},
		"no admission policy":    {`{"helpers":` + testHelpersPins(false) + `}`, "no-admission-policy"},
		"script path not pinned": {`{"helpers":{"admissionPolicy":true,"profileShips":true,"images":{"harness":"` + saRoleWatchTestWorkerRepo + `","persona":"` + saRoleWatchTestPersonaRepo + `"},"scriptsOnly":true,"tools":"none","scriptPaths":{}}}`, "scriptPaths.sa-role-watch: no pinned path"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(profilePinsEnv, tc.value)
			if tc.value == "" {
				os.Unsetenv(profilePinsEnv)
			}
			agent := saRoleWatchTestAgent()
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
			cond, _, err := saRoleWatchReconciler(c, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if renderedSARoleWatch(t, c) != nil {
				t.Fatal("the row was rendered without its pins")
			}
			if tc.want == "" {
				if cond != nil {
					t.Fatalf("condition %+v with no pin document, want none", cond)
				}
				return
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, tc.want) {
				t.Fatalf("condition %+v, want %s naming %q", cond, builtinSchedulesReasonWithheld, tc.want)
			}
		})
	}
}

// Without the pin document (an operator ahead of its chart) the row is withheld with no
// condition, and where the helpers profile is installed the operator says so in its log once
// per process, across passes and both callers of the verdict; with the document set, or
// with no profile, it says nothing. A document whose admission policy doesn't render is
// loud instead (no-admission-policy, in the table above).
func TestSARoleWatchWithNoPinDocumentIsLoggedOnce(t *testing.T) {
	said := func(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, passes int) int {
		t.Helper()
		var lines []string
		ctx := logf.IntoContext(context.Background(), funcr.New(func(_, args string) { lines = append(lines, args) }, funcr.Options{}))
		for i := 0; i < passes; i++ {
			r.withdrawPinGateRows(ctx, agent)
			if _, _, err := r.reconcileBuiltinSchedules(ctx, agent); err != nil {
				t.Fatal(err)
			}
		}
		n := 0
		for _, l := range lines {
			n += strings.Count(l, noPinDocumentLogMsg)
		}
		return n
	}
	t.Run("unset", func(t *testing.T) {
		// The row is rendered first, so the withdraw at the top of each pass reaches the
		// verdict too: the operator lost the repositories after it rendered the row.
		withHelpersImageRepositories(t)
		agent := saRoleWatchTestAgent()
		c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
		r := saRoleWatchReconciler(c, saRoleWatchOnly)
		if n := said(t, r, agent, 1); n != 0 {
			t.Fatalf("logged %d times with the repositories set, want none", n)
		}
		if renderedSARoleWatch(t, c) == nil {
			t.Fatal("the row was not rendered on a pinned profile")
		}
		os.Unsetenv(profilePinsEnv)
		var lines []string
		ctx := logf.IntoContext(context.Background(), funcr.New(func(_, args string) { lines = append(lines, args) }, funcr.Options{}))
		r.withdrawPinGateRows(ctx, agent)
		if renderedSARoleWatch(t, c) != nil {
			t.Fatal("the withdraw left the row with no admission policy")
		}
		if n := strings.Count(strings.Join(lines, "\n"), noPinDocumentLogMsg); n != 1 {
			t.Fatalf("the withdraw logged %d times, want once", n)
		}
		if n := said(t, r, agent, 3); n != 0 {
			t.Fatalf("logged %d more times over three passes on the same process, want none", n)
		}
		if n := said(t, saRoleWatchReconciler(c, saRoleWatchOnly), agent, 3); n != 1 {
			t.Fatalf("a fresh process logged %d times over three passes, want once", n)
		}
		if renderedSARoleWatch(t, c) != nil {
			t.Fatal("the row was rendered with no admission policy")
		}
		if cond, _, _ := r.reconcileBuiltinSchedules(context.Background(), agent); cond != nil {
			t.Fatalf("condition %+v, want none", cond)
		}
	})
	t.Run("unset without the profile", func(t *testing.T) {
		t.Setenv(profilePinsEnv, "")
		os.Unsetenv(profilePinsEnv)
		agent := saRoleWatchTestAgent()
		c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
		if n := said(t, saRoleWatchReconciler(c, saRoleWatchOnly), agent, 3); n != 0 {
			t.Fatalf("logged %d times with no helpers profile installed, want none", n)
		}
	})
	t.Run("set", func(t *testing.T) {
		withHelpersImageRepositories(t)
		agent := saRoleWatchTestAgent()
		c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
		if n := said(t, saRoleWatchReconciler(c, saRoleWatchOnly), agent, 3); n != 0 {
			t.Fatalf("logged %d times with the repositories set, want none", n)
		}
		if renderedSARoleWatch(t, c) == nil {
			t.Fatal("the row was not rendered on a pinned profile")
		}
	})
}

// A PlatformAgent with no management project gets no row, and the condition says what to set.
func TestSARoleWatchIsWithheldWithoutAManagementProject(t *testing.T) {
	withHelpersImageRepositories(t)
	for name, harness := range map[string]*agentv1alpha1.HarnessSpec{"no harness": nil, "no project": {ClusterName: "c"}} {
		t.Run(name, func(t *testing.T) {
			agent := builtinTestAgent()
			agent.Spec.Harness = harness
			c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, passingHelpersProfile(agent.Namespace)).Build()
			cond, _, err := saRoleWatchReconciler(c, saRoleWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if renderedSARoleWatch(t, c) != nil {
				t.Fatal("the row was rendered with no management project")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "spec.harness.projectId") {
				t.Fatalf("condition %+v, want %s naming spec.harness.projectId", cond, builtinSchedulesReasonWithheld)
			}
		})
	}
}

// A rendered row whose profile then fails a pin is deleted on the next pass, and comes back
// once the profile matches again.
func TestSARoleWatchIsDeletedWhenAPinFails(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := saRoleWatchTestAgent()
	profile := passingHelpersProfile(agent.Namespace)
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
	r := saRoleWatchReconciler(c, builtinSchedules)
	pass := func() *metav1.Condition {
		t.Helper()
		cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
		if err != nil {
			t.Fatal(err)
		}
		return cond
	}
	pass()
	if renderedSARoleWatch(t, c) == nil {
		t.Fatal("setup: the row wasn't rendered")
	}
	var live agentv1alpha1.AgentProfile
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(profile), &live); err != nil {
		t.Fatal(err)
	}
	live.Spec.Harness.Image = "example.com/worker:1"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	cond := pass()
	if renderedSARoleWatch(t, c) != nil {
		t.Fatal("the row survived a pin failing")
	}
	if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, "images.harness:") {
		t.Fatalf("condition %+v", cond)
	}
	// The other helpers row stays: only the pinned row is withheld.
	var feedback agentv1alpha1.AgentSchedule
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: feedbackPromptCanaryName}, &feedback); err != nil {
		t.Fatalf("feedback-prompt-canary went with it: %v", err)
	}
	live.Spec.Harness.Image = saRoleWatchTestWorkerRepo + ":0.21.0"
	if err := c.Update(context.Background(), &live); err != nil {
		t.Fatal(err)
	}
	if cond := pass(); cond != nil || renderedSARoleWatch(t, c) == nil {
		t.Fatalf("the row didn't come back on a matching profile (condition %+v)", cond)
	}
}

// The image check is the admission policy's: the repository, then a tag, a digest, or both.
func TestHelpersImageInRepository(t *testing.T) {
	repo := saRoleWatchTestWorkerRepo
	for _, image := range []string{repo + ":1", repo + saRoleWatchTestDigest, repo + ":1" + saRoleWatchTestDigest} {
		if !helpersImageInRepository(image, repo) {
			t.Errorf("%s refused", image)
		}
	}
	for _, image := range []string{"", repo, repo + "-evil:1", repo + "/sub:1", repo + ":1/x", "x" + repo + ":1", repo + "@sha256:short", repo + ":"} {
		if helpersImageInRepository(image, repo) {
			t.Errorf("%s admitted", image)
		}
	}
}

// The operator's path and image suffix are the admission policy's, as rendered from the chart:
// tests/test_chart_helpers_script_paths_policy.py holds these copies equal to the render, and
// the policy's pinned path equal to the chart's helpers profile entry.
func TestSARoleWatchScriptPathIsTheChartsPin(t *testing.T) {
	for _, name := range []string{"default", "registry", "custom"} {
		raw, err := os.ReadFile(filepath.Join("testdata", "helpers-script-paths-policy-"+name+".yaml"))
		if err != nil {
			t.Fatal(err)
		}
		var policy struct {
			Kind string `json:"kind"`
			Spec struct {
				Variables []struct {
					Name       string `json:"name"`
					Expression string `json:"expression"`
				} `json:"variables"`
			} `json:"spec"`
		}
		if err := yaml.Unmarshal([]byte(strings.SplitN(string(raw), "\n---", 2)[0]), &policy); err != nil {
			t.Fatal(err)
		}
		if policy.Kind != "ValidatingAdmissionPolicy" {
			t.Fatalf("%s: first document is %q", name, policy.Kind)
		}
		vars := map[string]string{}
		for _, v := range policy.Spec.Variables {
			vars[v.Name] = strings.TrimSpace(v.Expression)
		}
		// The policy pins other helpers scripts too (upgrade-readiness-watch, #10439): the
		// operator's pin must be sa-role-watch's one entry among them.
		var at []string
		for _, m := range regexp.MustCompile(`'([^']+)':\s*'([^']+)'`).FindAllStringSubmatch(vars["pinned"], -1) {
			if m[1] == saRoleWatchScript {
				at = append(at, m[2])
			}
		}
		if len(at) != 1 || at[0] != testSARoleWatchPath {
			t.Errorf("%s: the policy pins %q, want one %s entry at %s", name, vars["pinned"], saRoleWatchScript, testSARoleWatchPath)
		}
		if want := "'" + helpersImageSuffix.String() + "'"; vars["imageSuffix"] != want {
			t.Errorf("%s: the policy's imageSuffix %s, the operator's %s", name, vars["imageSuffix"], want)
		}
	}
}
