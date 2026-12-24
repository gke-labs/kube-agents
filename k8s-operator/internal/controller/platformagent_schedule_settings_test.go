package controller

import (
	"encoding/json"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A default install, one that sets no spec.harness.stallWatch, renders an
// empty stallWatch section, never an absent one: the script applies its
// defaults to it, and only skew leaves a run without the section. A set
// install renders its values, copied, not shared.
func TestTheStallWatchRowAlwaysCarriesItsSettingsSection(t *testing.T) {
	min := int32(30)
	set := &agentv1alpha1.StallWatchSpec{ExcludeNamespaces: []string{"payments"}, Kinds: []string{"deployments"}, MinStallAgeMinutes: &min}
	for _, tc := range []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		{name: "no harness", agent: &agentv1alpha1.PlatformAgent{}, want: `{"stallWatch":{}}`},
		{name: "a harness without stallWatch", agent: &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{}}}, want: `{"stallWatch":{}}`},
		{name: "an empty stallWatch", agent: &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{StallWatch: &agentv1alpha1.StallWatchSpec{}}}}, want: `{"stallWatch":{}}`},
		{name: "set", agent: &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{StallWatch: set}}},
			want: `{"stallWatch":{"excludeNamespaces":["payments"],"minStallAgeMinutes":30,"kinds":["deployments"]}}`},
		{name: "no PlatformAgent", want: `{"stallWatch":{}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := stallWatchScheduleSettings(tc.agent)
			raw, err := json.Marshal(got)
			if err != nil {
				t.Fatal(err)
			}
			if string(raw) != tc.want {
				t.Fatalf("settings %s, want %s", raw, tc.want)
			}
		})
	}
	agent := &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{StallWatch: set}}}
	stallWatchScheduleSettings(agent).StallWatch.ExcludeNamespaces[0] = "changed"
	if set.ExcludeNamespaces[0] != "payments" {
		t.Fatal("the render shares the PlatformAgent's list")
	}
}

// Only a built-in schedule may carry spec.settings: any other that does is not
// accepted, as with spec.writes.
func TestOnlyABuiltinScheduleMayCarrySettings(t *testing.T) {
	sched := func() *agentv1alpha1.AgentSchedule {
		return &agentv1alpha1.AgentSchedule{Spec: agentv1alpha1.AgentScheduleSpec{Script: "stall-watch",
			Settings: &agentv1alpha1.AgentScheduleSettings{StallWatch: &agentv1alpha1.StallWatchSpec{}}}}
	}
	if p := agentScheduleScriptProblem(sched(), agentv1alpha1.AgentScheduleOriginBuiltin); p != "" {
		t.Fatalf("a built-in with settings: %s", p)
	}
	prompt := sched()
	prompt.Spec.Script, prompt.Spec.Prompt = "", "check my pods"
	for _, origin := range []string{agentv1alpha1.AgentScheduleOriginUser, ""} {
		if p := agentScheduleScriptProblem(prompt, origin); p == "" || !strings.Contains(p, "spec.settings") || !strings.Contains(p, "built-in") {
			t.Errorf("origin %q with settings: %q, want the settings refusal", origin, p)
		}
	}
}

// A row that carries settings replaces its Hermes job only from the release
// after the one that first writes them, so a rollback one release lands on an
// operator that keeps the row's settings.
func TestARowWithSettingsGoesLiveOnlyAReleaseAfterTheSettings(t *testing.T) {
	savedGate, savedMarker, savedSettings := hermesCronGates["stall-watch"], hermesCronMarkerSince, hermesCronScheduleSettingsSince
	t.Cleanup(func() {
		hermesCronGates["stall-watch"], hermesCronMarkerSince, hermesCronScheduleSettingsSince = savedGate, savedMarker, savedSettings
	})
	hermesCronMarkerSince = "0.60.0"
	hermesCronGates["stall-watch"] = hermesCronGate{replaced: true, liveSince: "0.70.0"}
	row := builtinSchedule{Name: "stall-watch", ReplacesHermes: true, Spec: agentv1alpha1.AgentScheduleSpec{
		Settings: &agentv1alpha1.AgentScheduleSettings{StallWatch: &agentv1alpha1.StallWatchSpec{}}}}
	for _, tc := range []struct {
		settingsSince string
		problem       bool
	}{
		{"", true},
		{"0.70.0", true},
		{"0.71.0", true},
		{"0.69.0", false},
		{"0.65.0", false},
	} {
		hermesCronScheduleSettingsSince = tc.settingsSince
		got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{row}), "\n")
		if hasProblem := strings.Contains(got, "carries settings"); hasProblem != tc.problem {
			t.Errorf("settings since %q: problem %v, want %v (%q)", tc.settingsSince, hasProblem, tc.problem, got)
		}
	}
	// A row without settings isn't held to it.
	hermesCronScheduleSettingsSince = ""
	plain := builtinSchedule{Name: "stall-watch", ReplacesHermes: true}
	if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{plain}), "\n"); strings.Contains(got, "carries settings") {
		t.Fatalf("a row without settings: %q", got)
	}
}
