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
	"encoding/json"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestMemoryDreamCanaryRow (#9951): the memory_dream sweep's port ships as a
// canary on the helpers profile, running its script with no prompt.
func TestMemoryDreamCanaryRow(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{}
	r := memoryDreamRow(agent)
	if r.Name != "memory-dream-canary" || !r.Canary {
		t.Fatalf("row = %q (canary %v), want the canary memory-dream-canary", r.Name, r.Canary)
	}
	if r.Spec.ProfileRef.Name != helpersProfileName || r.Spec.Script != "memory-dream" || r.Spec.Prompt != "" {
		t.Fatalf("spec = profile %q script %q prompt %q, want helpers running memory-dream with no prompt",
			r.Spec.ProfileRef.Name, r.Spec.Script, r.Spec.Prompt)
	}
	found := false
	for _, b := range builtinSchedules(agent) {
		if b.Name == memoryDreamCanaryName {
			found = true
		}
	}
	if !found {
		t.Fatal("builtinSchedules does not render the memory-dream canary")
	}
}

// TestMemoryDreamParametersCarryTheSweepsInterval: the canary decides on the
// interval the Hermes sweep uses, read from the agent's own env; an unset,
// malformed or secret-referenced value leaves the script's default.
func TestMemoryDreamParametersCarryTheSweepsInterval(t *testing.T) {
	withEnv := func(env ...corev1.EnvVar) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{Env: env}}}
	}
	cases := map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		"no deployment": {agent: &agentv1alpha1.PlatformAgent{}},
		"unset":         {agent: withEnv()},
		"set":           {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: " 12 "}), want: "12"},
		"malformed":     {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "daily"})},
		"negative, clamped to the sweep's minimum":         {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "-5"}), want: "1"},
		"zero, clamped to the minimum":                     {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "0"}), want: "1"},
		"a plus sign, read as the number":                  {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "+3"}), want: "3"},
		"over the maximum, clamped":                        {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "999"}), want: "168"},
		"past the int range, clamped to the maximum":       {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "99999999999999999999"}), want: "168"},
		"past the int range below, clamped to the minimum": {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "-99999999999999999999"}), want: "1"},
		"from a secret":                                    {agent: withEnv(corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, ValueFrom: &corev1.EnvVarSource{}})},
		"the last entry wins, as in the container": {agent: withEnv(
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "6"},
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "48"}), want: "48"},
		"a later valueFrom hides an earlier literal": {agent: withEnv(
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, Value: "6"},
			corev1.EnvVar{Name: memoryDreamIntervalHoursEnv, ValueFrom: &corev1.EnvVarSource{}})},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			got := memoryDreamParameters(c.agent)[memoryDreamIntervalHoursParameter]
			if got != c.want {
				t.Fatalf("interval_hours = %q, want %q", got, c.want)
			}
			// Every value rendered is one the gateway's task-parameter check takes.
			for k, v := range memoryDreamParameters(c.agent) {
				if !taskParameterValue.MatchString(v) {
					t.Errorf("%s = %q is not a task parameter value", k, v)
				}
			}
		})
	}
}

// TestMemoryDreamIsOffWhereTheSweepIsOff: DECISION_MEMORY_DREAM's off values
// (github_scan_gate.py _FALSY_ENV_VALUES) turn the canary off too; any other
// value, or none, leaves it on.
func TestMemoryDreamIsOffWhereTheSweepIsOff(t *testing.T) {
	for value, want := range map[string]string{"false": "false", " OFF ": "false", "disabled": "false", "0": "false", "no": "false", "true": "", "yes": "", "": ""} {
		agent := &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
			Env: []corev1.EnvVar{{Name: memoryDreamEnabledEnv, Value: value}}}}}
		if got := memoryDreamParameters(agent)[memoryDreamEnabledParameter]; got != want {
			t.Errorf("DECISION_MEMORY_DREAM=%q: enabled = %q, want %q", value, got, want)
		}
	}
}

// TestTheProfileGitopsStateKeysAreExactlyTodays (#9951): helper scripts read
// the repo list from this copy, mounted on every profile worker. A key added
// here reaches every worker, so it must be a deliberate change, made with a
// look at what the helpers can then read.
func TestTheProfileGitopsStateKeysAreExactlyTodays(t *testing.T) {
	want := []string{gitopsStateContextReposKey, gitopsStateGitHubHostKey, gitopsStateGitOpsRepoKey, gitopsStateManagedReposKey}
	got := slices.Clone(profileGitopsStateKeys)
	slices.Sort(got)
	slices.Sort(want)
	if !slices.Equal(got, want) {
		t.Fatalf("profileGitopsStateKeys = %v, want exactly %v", got, want)
	}
}

// TestMemoryDreamIntervalBoundsAreTheSweeps holds the canary's clamp to the
// Hermes sweep's own bounds, read from github_scan_gate.py.
func TestMemoryDreamIntervalBoundsAreTheSweeps(t *testing.T) {
	raw, err := os.ReadFile("../../../agents/platform/scripts/github_scan_gate.py")
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]int{"MIN_DREAM_INTERVAL_HOURS": memoryDreamMinIntervalHours, "MAX_DREAM_INTERVAL_HOURS": memoryDreamMaxIntervalHours} {
		m := regexp.MustCompile(`(?m)^` + name + ` = (\d+)$`).FindSubmatch(raw)
		if m == nil {
			t.Fatalf("github_scan_gate.py has no %s", name)
		}
		if got, _ := strconv.Atoi(string(m[1])); got != want {
			t.Errorf("%s is %d in the sweep, %d in the canary", name, got, want)
		}
	}
}

// memoryDreamAgentOn is a PlatformAgent pinned to agentImage, under an
// operator whose verified image is ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0.
func memoryDreamAgentOn(t *testing.T, agentImage, agentTag string) *agentv1alpha1.PlatformAgent {
	t.Helper()
	saved := runningOperatorImageRef()
	t.Cleanup(func() { SetRunningOperatorImage(saved) })
	t.Setenv(operatorImageEnvVar, "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0")
	SetRunningOperatorImage("ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0")
	return &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{
		Deployment: &agentv1alpha1.DeploymentSpec{Image: agentImage, Tag: &agentTag}}}
}

// withoutTheWatcher stands for the release whose image no longer ships the
// Hermes github-repo-watcher job in its cron roster.
func withoutTheWatcher(t *testing.T) {
	t.Helper()
	saved := imageCronJobIDs
	t.Cleanup(func() { imageCronJobIDs = saved })
	var kept []string
	for _, id := range saved {
		if id != repoWatcherJob {
			kept = append(kept, id)
		}
	}
	imageCronJobIDs = kept
}

// TestMemoryDreamStaysACanaryWhileTheWatcherShips (#9951): while this
// release's image still ships the watcher, whose memory_dream sweep does the
// work, the row is the canary, whatever the agent image.
func TestMemoryDreamStaysACanaryWhileTheWatcherShips(t *testing.T) {
	if !imageCronJob(repoWatcherJob) {
		t.Fatal("this release's roster no longer ships the watcher: the live row is due, so this test's premise and the docs need updating")
	}
	agent := memoryDreamAgentOn(t, "ghcr.io/gke-labs/kube-agents/platform-agent", "0.70.0")
	if r := memoryDreamRow(agent); r.Name != memoryDreamCanaryName || !r.Canary {
		t.Fatalf("row = %q (canary %v), want the canary while the watcher ships", r.Name, r.Canary)
	}
}

// TestMemoryDreamGoesLiveOnceTheWatcherIsRetired: in the release whose roster
// no longer ships the watcher, with the agent image this operator ships, the
// row is live: its own name, not a canary (so chat delivery and no dry_run
// once rendered), the same script and parameters.
func TestMemoryDreamGoesLiveOnceTheWatcherIsRetired(t *testing.T) {
	withoutTheWatcher(t)
	agent := memoryDreamAgentOn(t, "ghcr.io/gke-labs/kube-agents/platform-agent", "0.70.0")
	agent.Spec.Deployment.Env = []corev1.EnvVar{{Name: memoryDreamIntervalHoursEnv, Value: "6"}}
	r := memoryDreamRow(agent)
	if r.Name != memoryDreamName || r.Canary {
		t.Fatalf("row = %q (canary %v), want the live row %q", r.Name, r.Canary, memoryDreamName)
	}
	if r.Spec.ProfileRef.Name != helpersProfileName || r.Spec.Script != memoryDreamScript || r.Spec.Parameters[memoryDreamIntervalHoursParameter] != "6" {
		t.Fatalf("spec = %+v, want helpers running memory-dream with the agent's interval", r.Spec)
	}
	spec, _ := desiredBuiltinSpec(agent, r, nil)
	if spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryChat {
		t.Fatalf("delivery = %q, want chat (the diary)", spec.Delivery.Mode)
	}
	if _, dry := spec.Parameters[builtinDryRunParameter]; dry {
		t.Fatalf("parameters %v carry dry_run, want a live run", spec.Parameters)
	}
}

// TestMemoryDreamStaysACanaryUnderAnOlderAgentImage: with the watcher retired
// from this release but an older or custom agent image pinned, that image may
// still run the watcher's sweep, so the row stays the canary.
func TestMemoryDreamStaysACanaryUnderAnOlderAgentImage(t *testing.T) {
	withoutTheWatcher(t)
	for _, img := range [][2]string{{"ghcr.io/gke-labs/kube-agents/platform-agent", "0.65.0"}, {"example.com/me/agent", "dev"}} {
		agent := memoryDreamAgentOn(t, img[0], img[1])
		if r := memoryDreamRow(agent); r.Name != memoryDreamCanaryName || !r.Canary {
			t.Fatalf("agent image %s:%s: row = %q (canary %v), want the canary", img[0], img[1], r.Name, r.Canary)
		}
	}
}

// entrypointRetires is whether the agent entrypoint retires job on the platform profile's
// volume: the job id in the quoted --cron-retire argument of the command that names
// --name platform. Comment lines and the default profile's command don't count.
func entrypointRetires(t *testing.T, job string) bool {
	t.Helper()
	raw, err := os.ReadFile("../../../deploy/shared/docker-entrypoint.sh")
	if err != nil {
		t.Fatal(err)
	}
	return platformCronRetires(string(raw), job)
}

// platformCronRetireArg is a --cron-retire flag's quoted argument.
var platformCronRetireArg = regexp.MustCompile(`--cron-retire\s+"([^"]*)"`)

// platformCronRetires reads script as shell: each command is its lines joined while one ends
// in a backslash, comment lines left out.
func platformCronRetires(script, job string) bool {
	var cmd strings.Builder
	flush := func() bool {
		c := cmd.String()
		cmd.Reset()
		if !strings.Contains(c, "--name platform ") {
			return false
		}
		for _, m := range platformCronRetireArg.FindAllStringSubmatch(c, -1) {
			if slices.Contains(strings.Fields(m[1]), job) {
				return true
			}
		}
		return false
	}
	for _, line := range strings.Split(script, "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "#") {
			continue
		}
		trimmed := strings.TrimRight(line, " \t")
		cmd.WriteString(strings.TrimSuffix(trimmed, "\\") + " ")
		if !strings.HasSuffix(trimmed, "\\") && flush() {
			return true
		}
	}
	return flush()
}

// TestThePlatformRetireReaderCountsOnlyThePlatformCommand: the reader takes the job from the
// platform profile's command only, not the default profile's and not a comment.
func TestThePlatformRetireReaderCountsOnlyThePlatformCommand(t *testing.T) {
	const job = "some-job"
	for name, tc := range map[string]struct {
		script string
		want   bool
	}{
		"platform command": {"scaffold \\\n  --name platform \\\n  --cron-retire \"a some-job b\" \\\n  --x\n", true},
		"default command":  {"scaffold \\\n  --home \"$T\" \\\n  --cron-retire \"a some-job\"\nscaffold \\\n  --name platform \\\n  --cron-retire \"a\"\n", false},
		"a comment":        {"# --name platform --cron-retire \"some-job\"\nscaffold \\\n  --name platform \\\n  --cron-retire \"a\"\n", false},
		"another job":      {"scaffold \\\n  --name platform \\\n  --cron-retire \"some-job-2\"\n", false},
	} {
		if got := platformCronRetires(tc.script, job); got != tc.want {
			t.Errorf("%s: platformCronRetires = %v, want %v", name, got, tc.want)
		}
	}
}

// TestTheWatcherLeavesTheVolumeWhenItLeavesTheRoster: an upgraded agent volume
// keeps its own copy of the cron roster, which the entrypoint's sync never
// prunes. So the release whose roster drops github-repo-watcher, where the
// live rows render, must also retire it on the volume with --cron-retire, or
// the volume's watcher keeps sweeping beside them.
func TestTheWatcherLeavesTheVolumeWhenItLeavesTheRoster(t *testing.T) {
	if !entrypointRetires(t, "github-issue-resolver") {
		t.Fatal("the reader finds no retired id: the entrypoint's --cron-retire changed shape")
	}
	if imageCronJob(repoWatcherJob) {
		if entrypointRetires(t, repoWatcherJob) {
			t.Fatalf("%s is retired on the volume while the roster still ships it", repoWatcherJob)
		}
		return // the canaries render; nothing to retire yet
	}
	if !entrypointRetires(t, repoWatcherJob) {
		t.Fatalf("the roster no longer ships %s but the entrypoint's --cron-retire doesn't retire it: an upgraded volume would keep running it beside the live rows", repoWatcherJob)
	}
}

// chartPinnedHelpersScripts is the script names the chart pins on the helpers profile
// (kube-agents.helpersScriptPaths in charts/kube-agents/templates/_helpers.tpl).
func chartPinnedHelpersScripts(t *testing.T) map[string]string {
	t.Helper()
	raw, err := os.ReadFile("../../../charts/kube-agents/templates/_helpers.tpl")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?s)define "kube-agents\.helpersScriptPaths" -\}\}\s*(\{[^\n]*\})`).FindSubmatch(raw)
	if m == nil {
		t.Fatal("kube-agents.helpersScriptPaths not found in _helpers.tpl")
	}
	var paths map[string]string
	if err := json.Unmarshal(m[1], &paths); err != nil {
		t.Fatalf("kube-agents.helpersScriptPaths: %v", err)
	}
	return paths
}

// TestEveryHelpersRowOnAPinnedScriptIsGated: a row that runs a script the chart pins on the
// helpers profile carries that script's broker grants on its trigger stream, so it sets
// PinGate (and, through TestEveryGatedRowIsOnTheRetiredList, is withdrawn when it may not
// render). Held for the rows this release renders and for those of the release that retires
// the watcher, where memory-dream renders live.
func TestEveryHelpersRowOnAPinnedScriptIsGated(t *testing.T) {
	pinned := chartPinnedHelpersScripts(t)
	if _, ok := pinned[memoryDreamScript]; !ok {
		t.Fatalf("the chart doesn't pin %s", memoryDreamScript)
	}
	check := func(label string, rows []builtinSchedule) {
		for _, row := range rows {
			if row.Spec.ProfileRef.Name != helpersProfileName {
				continue
			}
			if _, ok := pinned[row.Spec.Script]; ok && !row.PinGate {
				t.Errorf("%s: %s runs the pinned script %s without PinGate", label, row.Name, row.Spec.Script)
			}
		}
	}
	r := &PlatformAgentReconciler{}
	check("this release", r.builtinScheduleRows(saRoleWatchTestAgent()))
	withoutTheWatcher(t)
	live := memoryDreamRow(memoryDreamAgentOn(t, "ghcr.io/gke-labs/kube-agents/platform-agent", "0.70.0"))
	if live.Name != memoryDreamName {
		t.Fatalf("row = %q, want the live row once the watcher is retired", live.Name)
	}
	check("watcher retired", []builtinSchedule{live})
	if !slices.Contains(pinGateRetiredRows, memoryDreamName) {
		t.Errorf("%s isn't on pinGateRetiredRows", memoryDreamName)
	}
}
