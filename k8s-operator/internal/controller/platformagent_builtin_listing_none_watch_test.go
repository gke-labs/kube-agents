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
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// testListingNoneWatchPath is the listing-none-watch script's pinned path, as the chart's pin
// document carries it (kube-agents.helpersScriptPaths).
const testListingNoneWatchPath = "/opt/kube-agents/scripts/helpers/listing_none_watch.py"

// withListingNoneWatchPins sets the chart's pin document with both gated helpers scripts.
func withListingNoneWatchPins(t *testing.T) {
	t.Helper()
	doc, err := json.Marshal(pinDoc(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath, listingNoneWatchScript: testListingNoneWatchPath}))
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(profilePinsEnv, string(doc))
}

// listingNoneWatchTestAgent is a PlatformAgent whose incident count reads the listing.
func listingNoneWatchTestAgent() *agentv1alpha1.PlatformAgent {
	agent := saRoleWatchTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: envIncidentTriageOpenPullRequest, Value: "true"},
		{Name: envIncidentTriageMaxOpenPullRequests, Value: "5"},
	}}
	return agent
}

// listingNonePinnedProfile is the chart's helpers profile, with the listing-none-watch entry.
func listingNonePinnedProfile(namespace string) *agentv1alpha1.AgentProfile {
	profile := passingHelpersProfile(namespace)
	profile.Spec.Scripts = append(profile.Spec.Scripts, agentv1alpha1.AgentProfileScript{Name: listingNoneWatchScript, Path: testListingNoneWatchPath})
	return profile
}

func listingNoneWatchOnly(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	return listingNoneWatchRows(agent)
}

func hasRow(rows []builtinSchedule, name string) bool {
	return slices.ContainsFunc(rows, func(row builtinSchedule) bool { return row.Name == name })
}

// The canary runs the helpers profile's listing-none-watch script at the Hermes
// github-repo-watcher job's time, in shadow, gated on the helpers pins, posting nothing for
// a clean run.
func TestListingNoneWatchCanaryRow(t *testing.T) {
	row := listingNoneWatchRow()
	if row.Name != "listing-none-watch-canary" || !row.Canary || !row.PinGate || row.StoredReport || row.RunNowOnly || row.ReplacesHermes {
		t.Fatalf("row %s canary=%v pinGate=%v storedReport=%v runNowOnly=%v replacesHermes=%v, want listing-none-watch-canary, a gated canary",
			row.Name, row.Canary, row.PinGate, row.StoredReport, row.RunNowOnly, row.ReplacesHermes)
	}
	if row.Spec.ProfileRef.Name != "helpers" || row.Spec.Script != "listing-none-watch" || row.Spec.Prompt != "" || row.Spec.Schedule != "*/10 * * * *" {
		t.Fatalf("row spec %+v, want the helpers profile's listing-none-watch script every ten minutes with no prompt", row.Spec)
	}
	if !row.Spec.Delivery.SilentWhenClean {
		t.Fatal("the row doesn't set silentWhenClean: a clean run would post")
	}
	if len(row.Spec.Parameters) != 0 {
		t.Fatalf("parameters %v, want none: the script reads nothing but dry_run", row.Spec.Parameters)
	}
	spec, _ := desiredBuiltinSpec(listingNoneWatchTestAgent(), row, nil)
	if want := map[string]string{builtinDryRunParameter: "true"}; !maps.Equal(spec.Parameters, want) ||
		spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal || !spec.Delivery.SilentWhenClean {
		t.Fatalf("rendered parameters %v, delivery %+v: a canary runs dry and delivers locally, and this one keeps silentWhenClean", spec.Parameters, spec.Delivery)
	}
	// The schedule is the Hermes job's.
	raw, err := os.ReadFile("../../../agents/platform/cron/jobs.json")
	if err != nil {
		t.Fatal(err)
	}
	type cronJob struct {
		ID       string `json:"id"`
		Schedule struct {
			Expr string `json:"expr"`
		} `json:"schedule"`
	}
	var roster struct {
		Jobs []cronJob `json:"jobs"`
	}
	if err := json.Unmarshal(raw, &roster); err != nil {
		t.Fatal(err)
	}
	i := slices.IndexFunc(roster.Jobs, func(j cronJob) bool { return j.ID == "github-repo-watcher" })
	if i < 0 || roster.Jobs[i].Schedule.Expr != listingNoneWatchSchedule {
		t.Fatalf("the canary runs at %q; the github-repo-watcher job's time is not that (job index %d)", listingNoneWatchSchedule, i)
	}
}

// The row is in the table only where the install's incident count reads the listing, as the
// sweep's _listing_is_counted_from reads the two settings: the switch "true" in any case, and
// a whole-number limit above 0. Anywhere else it is absent, with nothing said.
func TestListingNoneWatchIsInTheTableOnlyWhereTheIncidentCountReadsTheListing(t *testing.T) {
	str := func(s string) *string { return &s }
	for _, c := range []struct {
		name        string
		open, max   *string
		extra       []corev1.EnvVar
		wantInTable bool
	}{
		{"both unset", nil, nil, nil, false},
		{"switch unset", nil, str("5"), nil, false},
		{"limit unset", str("true"), nil, nil, false},
		{"switch false", str("false"), str("5"), nil, false},
		{"switch yes", str("yes"), str("5"), nil, false},
		{"switch empty", str(""), str("5"), nil, false},
		{"limit 0", str("true"), str("0"), nil, false},
		{"limit negative", str("true"), str("-2"), nil, false},
		{"limit not a number", str("true"), str("banana"), nil, false},
		{"limit empty", str("true"), str(""), nil, false},
		{"limit fractional", str("true"), str("1.5"), nil, false},
		{"on", str("true"), str("5"), nil, true},
		{"on, spaced and capitalised", str(" TRUE "), str(" 12 "), nil, true},
		// The last entry of a name is what the container gets.
		{"switched off by a later entry", str("true"), str("5"), []corev1.EnvVar{{Name: envIncidentTriageOpenPullRequest, Value: "false"}}, false},
		{"switched on by a later entry", str("false"), str("5"), []corev1.EnvVar{{Name: envIncidentTriageOpenPullRequest, Value: "true"}}, true},
		// A valueFrom entry reaches neither container (incidentCountEnv).
		{"limit from a secret", str("true"), nil, []corev1.EnvVar{{Name: envIncidentTriageMaxOpenPullRequests, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}}}}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := saRoleWatchTestAgent()
			var env []corev1.EnvVar
			if c.open != nil {
				env = append(env, corev1.EnvVar{Name: envIncidentTriageOpenPullRequest, Value: *c.open})
			}
			if c.max != nil {
				env = append(env, corev1.EnvVar{Name: envIncidentTriageMaxOpenPullRequests, Value: *c.max})
			}
			env = append(env, c.extra...)
			if env != nil {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: env}
			}
			if got := hasRow(builtinSchedules(agent), listingNoneWatchCanaryName); got != c.wantInTable {
				t.Fatalf("in the table: %v, want %v", got, c.wantInTable)
			}
			if got := incidentCountReadsListing(agent); got != c.wantInTable {
				t.Fatalf("incidentCountReadsListing = %v, want %v", got, c.wantInTable)
			}
		})
	}
	if hasRow(builtinSchedules(builtinTestAgent()), listingNoneWatchCanaryName) {
		t.Fatal("an agent with no spec.deployment has the row")
	}
}

// The row's name is on pinGateRetiredRows: it leaves the table whenever the incident count
// stops reading the listing, and a later release may drop it, and either way the withdraw
// at the top of each pass still deletes it. With the incident count on, every gated row in
// the shipped table, this one included, is on the list.
func TestListingNoneWatchIsOnTheRetiredList(t *testing.T) {
	if !slices.Contains(pinGateRetiredRows, listingNoneWatchCanaryName) {
		t.Fatalf("pinGateRetiredRows %v doesn't name %s", pinGateRetiredRows, listingNoneWatchCanaryName)
	}
	rows := builtinSchedules(listingNoneWatchTestAgent())
	if !hasRow(rows, listingNoneWatchCanaryName) {
		t.Fatal("the shipped table has no listing-none-watch-canary with the incident count on")
	}
	for _, row := range rows {
		if row.PinGate && !slices.Contains(pinGateRetiredRows, row.Name) {
			t.Errorf("%s sets PinGate but isn't on pinGateRetiredRows", row.Name)
		}
	}
}

// On a helpers profile that passes every pin, with the incident count on, the row is
// created, with what it runs.
func TestListingNoneWatchRendersOnAPinnedProfile(t *testing.T) {
	withListingNoneWatchPins(t)
	agent := listingNoneWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, listingNonePinnedProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, builtinSchedules).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil || cond != nil {
		t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
	}
	sched := scheduleIn(t, c, agent.Namespace, listingNoneWatchCanaryName)
	if sched == nil {
		t.Fatal("listing-none-watch-canary wasn't rendered on a pinned helpers profile")
	}
	if !ownedBuiltinSchedule(sched, agent) {
		t.Fatalf("the schedule doesn't carry the operator's marks: %+v", sched.ObjectMeta)
	}
	s := sched.Spec
	if s.Script != listingNoneWatchScript || s.ProfileRef.Name != helpersProfileName || s.Schedule != listingNoneWatchSchedule ||
		!s.Delivery.SilentWhenClean || s.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Fatalf("schedule spec %+v", s)
	}
	if want := map[string]string{"dry_run": "true"}; !maps.Equal(s.Parameters, want) {
		t.Fatalf("parameters %v, want %v", s.Parameters, want)
	}
}

// Each failed pin withholds the row, and the condition names that pin and the row.
func TestListingNoneWatchIsWithheldOnAFailedPin(t *testing.T) {
	withListingNoneWatchPins(t)
	last := func(p *agentv1alpha1.AgentProfile) *agentv1alpha1.AgentProfileScript {
		return &p.Spec.Scripts[len(p.Spec.Scripts)-1]
	}
	for _, c := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentProfile)
		pin    string
		says   string
	}{
		{"path repointed", func(p *agentv1alpha1.AgentProfile) { last(p).Path = "/opt/kube-agents/scripts/helpers/other.py" },
			"scriptPaths.listing-none-watch:", `"/opt/kube-agents/scripts/helpers/other.py"`},
		{"no entry", func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = p.Spec.Scripts[:len(p.Spec.Scripts)-1] },
			"scriptPaths.listing-none-watch:", "no listing-none-watch entry"},
		{"scriptsOnly off", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = false }, "scriptsOnly:", "isn't true"},
		{"harness elsewhere", func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = "example.com/worker:1" }, "images.harness:", `"example.com/worker:1"`},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := listingNoneWatchTestAgent()
			profile := listingNonePinnedProfile(agent.Namespace)
			c.mutate(profile)
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, profile).Build()
			cond, _, err := saRoleWatchReconciler(cl, listingNoneWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if scheduleIn(t, cl, agent.Namespace, listingNoneWatchCanaryName) != nil {
				t.Fatal("the row was rendered on a profile that fails a pin")
			}
			if cond == nil || cond.Reason != builtinSchedulesReasonWithheld || !strings.Contains(cond.Message, c.pin) ||
				!strings.Contains(cond.Message, c.says) || !strings.Contains(cond.Message, listingNoneWatchCanaryName) {
				t.Fatalf("condition %+v, want %s naming %s %s", cond, builtinSchedulesReasonWithheld, c.pin, c.says)
			}
		})
	}
}

// Without a pinned path for the script in the pin document (a chart ahead of no image, say),
// the row is withheld, naming the missing pin.
func TestListingNoneWatchIsWithheldWithoutItsPinnedPath(t *testing.T) {
	withHelpersImageRepositories(t)
	agent := listingNoneWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, listingNonePinnedProfile(agent.Namespace)).Build()
	cond, _, err := saRoleWatchReconciler(c, listingNoneWatchOnly).reconcileBuiltinSchedules(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if scheduleIn(t, c, agent.Namespace, listingNoneWatchCanaryName) != nil {
		t.Fatal("the row was rendered with no pinned path")
	}
	if cond == nil || !strings.Contains(cond.Message, "scriptPaths.listing-none-watch: no pinned path") {
		t.Fatalf("condition %+v, want the missing pin named", cond)
	}
}

// A rendered row goes, with nothing said, once the incident count stops reading the
// listing: the withdraw at the top of the pass deletes it as a row that left the table, and
// the renderer adds no condition for it. It comes back once the count reads it again.
func TestListingNoneWatchGoesWhenTheIncidentCountStopsReadingTheListing(t *testing.T) {
	withListingNoneWatchPins(t)
	agent := listingNoneWatchTestAgent()
	c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, listingNonePinnedProfile(agent.Namespace)).Build()
	pass := func() {
		t.Helper()
		r := saRoleWatchReconciler(c, builtinSchedules)
		r.withdrawPinGateRows(context.Background(), agent)
		cond, _, err := r.reconcileBuiltinSchedules(context.Background(), agent)
		if err != nil || cond != nil {
			t.Fatalf("err = %v, condition = %+v, want neither", err, cond)
		}
	}
	pass()
	if scheduleIn(t, c, agent.Namespace, listingNoneWatchCanaryName) == nil {
		t.Fatal("setup: the row wasn't rendered")
	}
	agent.Spec.Deployment.Env[1].Value = "0"
	pass()
	if scheduleIn(t, c, agent.Namespace, listingNoneWatchCanaryName) != nil {
		t.Fatal("the row stayed after the incident limit went to 0")
	}
	if scheduleIn(t, c, agent.Namespace, saRoleWatchCanaryName) == nil {
		t.Fatal("sa-role-watch-canary went with it")
	}
	agent.Spec.Deployment.Env[1].Value = "5"
	pass()
	if scheduleIn(t, c, agent.Namespace, listingNoneWatchCanaryName) == nil {
		t.Fatal("the row didn't come back with the incident count on")
	}
	// The withdraw alone deletes it, before any stage that could stop the pass.
	agent.Spec.Deployment = nil
	saRoleWatchReconciler(c, builtinSchedules).withdrawPinGateRows(context.Background(), agent)
	var gone agentv1alpha1.AgentSchedule
	if err := c.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: listingNoneWatchCanaryName}, &gone); err == nil {
		t.Fatal("the withdraw left the row with the incident count off")
	}
}

// The operator's path is the admission policy's, as rendered from the chart:
// tests/test_chart_helpers_script_paths_policy.py holds these copies equal to the render, and
// the policy's pinned path equal to the chart's helpers profile entry.
func TestListingNoneWatchScriptPathIsTheChartsPin(t *testing.T) {
	for _, name := range []string{"default", "registry", "custom"} {
		raw, err := os.ReadFile(filepath.Join("testdata", "helpers-script-paths-policy-"+name+".yaml"))
		if err != nil {
			t.Fatal(err)
		}
		var policy struct {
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
		var at []string
		for _, v := range policy.Spec.Variables {
			if v.Name != "pinned" {
				continue
			}
			for _, m := range regexp.MustCompile(`'([^']+)':\s*'([^']+)'`).FindAllStringSubmatch(v.Expression, -1) {
				if m[1] == listingNoneWatchScript {
					at = append(at, m[2])
				}
			}
		}
		if len(at) != 1 || at[0] != testListingNoneWatchPath {
			t.Errorf("%s: the policy pins %v for %s, want one entry at %s", name, at, listingNoneWatchScript, testListingNoneWatchPath)
		}
	}
}

// The Hermes repo watcher's gate names this row as the listing_none sweep's home.
func TestTheRepoWatcherGateNamesTheListingNoneWatchAsItsHome(t *testing.T) {
	home := hermesCronGates["github-repo-watcher"].sweeps["listing_none"]
	if !strings.Contains(home, listingNoneWatchScript) {
		t.Fatalf("the listing_none sweep's home is %q, want it to name %s", home, listingNoneWatchScript)
	}
}
