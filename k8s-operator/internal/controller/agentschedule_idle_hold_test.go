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
	"math"
	"strconv"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var idleNow = time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)

func idleDaysAgo(d float64) *metav1.Time {
	t := metav1.NewTime(idleNow.Add(-time.Duration(d * float64(24*time.Hour))))
	return &t
}

func idleAgent(human *metav1.Time, inbound int64, createdDaysAgo float64, env ...corev1.EnvVar) *agentv1alpha1.PlatformAgent {
	a := &agentv1alpha1.PlatformAgent{}
	a.CreationTimestamp = *idleDaysAgo(createdDaysAgo)
	a.Status.Usage.LastHumanActiveTime = human
	a.Status.Usage.ChatMessagesInboundTotal = inbound
	if len(env) > 0 {
		a.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: env}
	}
	return a
}

func idleBuiltin(name string, mutate ...func(*agentv1alpha1.AgentSchedule)) *agentv1alpha1.AgentSchedule {
	s := &agentv1alpha1.AgentSchedule{}
	s.Name = name
	s.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}
	s.Spec.Prompt = "audit the fleet"
	for _, m := range mutate {
		m(s)
	}
	return s
}

func ranDaysAgo(d float64) func(*agentv1alpha1.AgentSchedule) {
	return func(s *agentv1alpha1.AgentSchedule) { s.Status.LastScheduleTime = idleDaysAgo(d) }
}

// The idle hold holds what profile-cron-tick's idle policy held, by the same
// signal, stages, defaults and opt-out (#10784): one case per rule.
func TestTheIdleHoldFollowsTheHermesPolicy(t *testing.T) {
	migrated := func(s *agentv1alpha1.AgentSchedule) {
		s.Labels = map[string]string{
			agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser,
			MigratedFromLabel:                      MigratedFromHermesCron,
		}
		s.Annotations = map[string]string{MigratedJobIDAnnotation: "nightly"}
	}
	userStamped := func(s *agentv1alpha1.AgentSchedule) {
		s.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}
		s.Annotations = map[string]string{
			agentv1alpha1.AgentScheduleCreatedByBackendAnnotation: "google-chat",
			agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation: "hmac:0123456789abcdef0123456789abcdef",
		}
	}
	env := func(name, value string) corev1.EnvVar { return corev1.EnvVar{Name: name, Value: value} }
	for _, tc := range []struct {
		name  string
		sched *agentv1alpha1.AgentSchedule
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		{"a person wrote yesterday: runs", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(1), 3, 30), ""},
		{"8 idle days, ran 2 days ago: throttled", idleBuiltin("b", ranDaysAgo(2)), idleAgent(idleDaysAgo(8), 3, 30), idleStageThrottle},
		{"8 idle days, ran 8 days ago: a window passed, runs", idleBuiltin("b", ranDaysAgo(8)), idleAgent(idleDaysAgo(8), 3, 30), ""},
		{"8 idle days, never ran: runs", idleBuiltin("b"), idleAgent(idleDaysAgo(8), 3, 30), ""},
		{"15 idle days: hibernates whenever it last ran", idleBuiltin("b", ranDaysAgo(30)), idleAgent(idleDaysAgo(15), 3, 30), idleStageHibernate},
		{"never messaged, created 15 days ago: idle since creation", idleBuiltin("b", ranDaysAgo(30)), idleAgent(nil, 0, 15), idleStageHibernate},
		{"messages counted but the field not yet written: unknown, runs", idleBuiltin("b", ranDaysAgo(1)), idleAgent(nil, 2, 30), ""},
		{"a signal in the future: runs", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(-1), 3, 30), ""},
		{"no agent: runs", idleBuiltin("b", ranDaysAgo(1)), nil, ""},
		{"throttle 0 opts out of both", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleThrottleDaysEnv, "0")), ""},
		{"hibernate 0 leaves the throttle", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"a custom throttle", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(3), 3, 60, env(idleThrottleDaysEnv, "2")), idleStageThrottle},
		// 8 idle days: the default throttle (7) holds, where a value read as
		// 0 would turn the hold off.
		{"a value that isn't a whole number of days is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "two")), idleStageThrottle},
		// More days than a time.Duration holds saturates rather than wrapping
		// negative (999999 days) or short (213504 days is about 25 minutes).
		{"a huge hibernate never holds an active install", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(0), 3, 60, env(idleHibernateDaysEnv, "999999")), ""},
		{"a huge hibernate leaves the throttle", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleHibernateDaysEnv, "999999")), idleStageThrottle},
		{"a huge throttle never holds", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(1), 3, 60, env(idleThrottleDaysEnv, "213504"), env(idleHibernateDaysEnv, "0")), ""},
		// Past math.MaxInt64: Python's int() reads it so the stage never fires,
		// rather than falling back to the 7- or 14-day default.
		{"a throttle past MaxInt64 never holds", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleThrottleDaysEnv, "99999999999999999999"), env(idleHibernateDaysEnv, "0")), ""},
		{"a hibernate past MaxInt64 leaves the throttle", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleHibernateDaysEnv, "99999999999999999999")), idleStageThrottle},
		{"a negative value past MinInt64 is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "-99999999999999999999")), idleStageThrottle},
		// Underscore digit separators match Python's base-10 int().
		{"underscore digit separators are read as in Python", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "1_000"), env(idleHibernateDaysEnv, "0")), ""},
		{"underscore in zero opts out of both", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleThrottleDaysEnv, "0_0")), ""},
		{"a leading underscore is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "_100"), env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"a trailing underscore is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "100_"), env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"consecutive underscores are the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "1__000"), env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"a hex prefix is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "0x10"), env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"an octal prefix is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "0o10"), env(idleHibernateDaysEnv, "0")), idleStageThrottle},
		{"a negative value is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, env(idleThrottleDaysEnv, "-1")), idleStageThrottle},
		{"a built-in script row runs", idleBuiltin("b", ranDaysAgo(1), func(s *agentv1alpha1.AgentSchedule) { s.Spec.Prompt, s.Spec.Script = "", "collect" }), idleAgent(idleDaysAgo(30), 3, 60), ""},
		{"a canary runs", idleBuiltin("compliance-audit"+builtinCanarySuffix, ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60), ""},
		{"a dry-run row runs", idleBuiltin("b", ranDaysAgo(1), func(s *agentv1alpha1.AgentSchedule) {
			s.Spec.Parameters = map[string]string{builtinDryRunParameter: "true"}
		}), idleAgent(idleDaysAgo(30), 3, 60), ""},
		{"a migrated schedule is held", idleBuiltin("m", ranDaysAgo(1), migrated), idleAgent(idleDaysAgo(30), 3, 60), idleStageHibernate},
		// A schedule a person created through chat is held, as the same
		// chat action's Hermes job was (the planner's call); one made from a
		// manifest with no creator keeps firing.
		{"a person's chat-created schedule is held", idleBuiltin("u", ranDaysAgo(1), userStamped), idleAgent(idleDaysAgo(30), 3, 60), idleStageHibernate},
		{"a schedule with no creator keeps firing", idleBuiltin("k", ranDaysAgo(1), func(s *agentv1alpha1.AgentSchedule) {
			s.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}
		}), idleAgent(idleDaysAgo(30), 3, 60), ""},
		// Exactly a window after the last scheduled run: it runs, as Hermes'
		// first slot at or after last run plus the window does.
		{"exactly a window after its last run: runs", idleBuiltin("b", ranDaysAgo(7)), idleAgent(idleDaysAgo(8), 3, 30), ""},
		{"just inside the window: throttled", idleBuiltin("b", ranDaysAgo(6.99)), idleAgent(idleDaysAgo(8), 3, 30), idleStageThrottle},
		// Two entries of a name: the last wins, as in the container.
		{"the last of two entries wins", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(30), 3, 60, env(idleThrottleDaysEnv, "7"), env(idleThrottleDaysEnv, "0")), ""},
		{"a value from a source is the default", idleBuiltin("b", ranDaysAgo(1)), idleAgent(idleDaysAgo(8), 3, 60, corev1.EnvVar{Name: idleThrottleDaysEnv, ValueFrom: &corev1.EnvVarSource{}}), idleStageThrottle},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := idleHold(tc.sched, tc.agent, idleNow); got != tc.want {
				t.Fatalf("idleHold = %q, want %q", got, tc.want)
			}
		})
	}
}

// Through the reconciler: on an install nobody has written to for 20 days, a
// built-in's slot is skipped as idle_held, counted, and nothing is sent; once
// a person writes, the next slot runs.
func TestAnIdleInstallsBuiltinSlotIsHeldUntilAPersonWrites(t *testing.T) {
	ctx := context.Background()
	f := newScheduleFixture(t, nil)
	setHuman := func(when time.Time) {
		t.Helper()
		var agent agentv1alpha1.PlatformAgent
		if err := f.c.Get(ctx, client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &agent); err != nil {
			t.Fatal(err)
		}
		at := metav1.NewTime(when)
		agent.Status.Usage.LastHumanActiveTime = &at
		if err := f.c.Update(ctx, &agent); err != nil {
			t.Fatal(err)
		}
	}
	setHuman(hourAt(0, 0).Add(-20 * 24 * time.Hour))
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if got := f.get(t).Status.SkipCounts.IdleHeld; got != 1 || len(f.gw.sends) != 0 {
		t.Fatalf("idle install: idleHeld %d, sends %v; want 1 and none", got, f.gw.sends)
	}
	setHuman(hourAt(1, 30))
	f.at(t, hourAt(2, 0))
	if len(f.gw.sends) != 1 {
		t.Fatalf("after a person wrote: sends %v, want one run", f.gw.sends)
	}
}

// Every built-in row the operator renders that prompts a model and isn't a
// canary or dry run is held, so a live row that replaces a Hermes job (named
// for it, ReplacesHermes) can't drop out of the hold by its name or
// parameters; the shipped canaries and script rows run.
func TestEveryLiveBuiltinPromptRowIsIdleHeld(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{}
	rows := append(builtinSchedules(agent), builtinTestRow("compliance-audit", func(r *builtinSchedule) { r.ReplacesHermes = true }))
	for _, row := range rows {
		spec, _ := desiredBuiltinSpec(agent, row, nil)
		sched := &agentv1alpha1.AgentSchedule{Spec: spec}
		sched.Name = row.Name
		sched.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}
		want := !row.Canary && spec.Prompt != "" && spec.Script == ""
		if got := idleHeldSchedule(sched); got != want {
			t.Errorf("%s (canary %v, script %q): held %v, want %v", row.Name, row.Canary, spec.Script, got, want)
		}
		// A replacing script row runs, as Hermes never held a script job.
		if row.ReplacesHermes && spec.Script == "" && !idleHeldSchedule(sched) {
			t.Errorf("%s replaces a Hermes job and isn't held", row.Name)
		}
	}
}

// Through the reconciler, hibernate holds every slot, whenever the schedule
// last ran.
func TestAHibernatingInstallHoldsEverySlot(t *testing.T) {
	ctx := context.Background()
	f := newScheduleFixture(t, nil)
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(ctx, client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &agent); err != nil {
		t.Fatal(err)
	}
	at := metav1.NewTime(hourAt(0, 0).Add(-30 * 24 * time.Hour))
	agent.Status.Usage.LastHumanActiveTime = &at
	if err := f.c.Update(ctx, &agent); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	for h := 1; h <= 3; h++ {
		f.at(t, hourAt(h, 0))
	}
	if got := f.get(t).Status.SkipCounts.IdleHeld; got != 3 || len(f.gw.sends) != 0 {
		t.Fatalf("hibernating: idleHeld %d, sends %v; want 3 and none", got, f.gw.sends)
	}
}

// Through the reconciler, the throttle lets a schedule that never ran fire
// once, then holds its slots until a window has passed since that run.
func TestAThrottledInstallRunsOnceAWindow(t *testing.T) {
	ctx := context.Background()
	f := newScheduleFixture(t, nil)
	var agent agentv1alpha1.PlatformAgent
	if err := f.c.Get(ctx, client.ObjectKey{Namespace: "kubeagents-system", Name: "platform-agent"}, &agent); err != nil {
		t.Fatal(err)
	}
	at := metav1.NewTime(hourAt(0, 0).Add(-8 * 24 * time.Hour))
	agent.Status.Usage.LastHumanActiveTime = &at
	if err := f.c.Update(ctx, &agent); err != nil {
		t.Fatal(err)
	}
	f.at(t, hourAt(0, 45))
	f.at(t, hourAt(1, 0))
	if got := len(f.gw.sends); got != 1 {
		t.Fatalf("throttled, never ran: sends %d, want 1", got)
	}
	f.tracker.state = ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: hourAt(1, 20)}
	f.at(t, hourAt(1, 30))
	for h := 2; h <= 3; h++ {
		f.at(t, hourAt(h, 0))
	}
	if got := f.get(t).Status.SkipCounts.IdleHeld; got != 2 || len(f.gw.sends) != 1 {
		t.Fatalf("throttled after a run: idleHeld %d, sends %d; want 2 and 1 (skips %+v)", got, len(f.gw.sends), f.get(t).Status.SkipCounts)
	}
}

func TestParseIdleDays(t *testing.T) {
	maxStr := strconv.Itoa(math.MaxInt)
	for _, tc := range []struct {
		raw    string
		want   int
		wantOK bool
	}{
		{"0", 0, true},
		{"+0", 0, true},
		{"-0", 0, true},
		{"-0_0", 0, true},
		{"0_0", 0, true},
		{" 7 ", 7, true},
		{"+14", 14, true},
		{"1_000", 1000, true},
		{"+1_000", 1000, true},
		{"1_0_0", 100, true},
		{maxStr, math.MaxInt, true},
		{"99999999999999999999", math.MaxInt, true},
		{"+99999999999999999999", math.MaxInt, true},
		{"99999999999999999999_000", math.MaxInt, true},
		{"", 0, false},
		{"   ", 0, false},
		{"+", 0, false},
		{"-", 0, false},
		{"-1", 0, false},
		{"-1_000", 0, false},
		{"-99999999999999999999", 0, false},
		{"_1", 0, false},
		{"1_", 0, false},
		{"1__0", 0, false},
		{"+_1", 0, false},
		{"-_1", 0, false},
		{"99999999999999999999_", 0, false},
		{"99999999999999999999a", 0, false},
		{"0x10", 0, false},
		{"0o10", 0, false},
		{"0b10", 0, false},
		{"1e5", 0, false},
		{"1.0", 0, false},
		{"1 000", 0, false},
		{"two", 0, false},
	} {
		t.Run(tc.raw, func(t *testing.T) {
			got, ok := parseIdleDays(tc.raw)
			if got != tc.want || ok != tc.wantOK {
				t.Fatalf("parseIdleDays(%q) = (%d, %v), want (%d, %v)", tc.raw, got, ok, tc.want, tc.wantOK)
			}
		})
	}
}
