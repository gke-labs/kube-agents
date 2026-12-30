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
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func rosterIDs(t *testing.T, path string) []string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var roster struct {
		Jobs []struct {
			ID string `json:"id"`
		} `json:"jobs"`
	}
	if err := json.Unmarshal(raw, &roster); err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, j := range roster.Jobs {
		ids = append(ids, j.ID)
	}
	return ids
}

// Every job the image's two Hermes cron rosters ship has exactly one gate, and
// every gate names a shipped job, so a roster edit fails here until the table
// says how that job leaves Hermes cron.
func TestHermesCronGatesCoverTheRosters(t *testing.T) {
	shipped := append(rosterIDs(t, "../../../agents/platform/cron/jobs.json"), rosterIDs(t, "../../../agents/chat/defaults/cron/jobs.json")...)
	slices.Sort(shipped)
	if !slices.Equal(shipped, hermesCronShippedRoster) {
		t.Fatalf("hermesCronGates is out of step with the rosters:\n got %v\nwant %v", hermesCronShippedRoster, shipped)
	}
	for id, g := range hermesCronGates {
		kinds := 0
		for _, set := range []bool{g.replaced, g.droppedWith != "", g.sweeps != nil, g.derived} {
			if set {
				kinds++
			}
		}
		if kinds != 1 {
			t.Errorf("%s: a gate is exactly one of replaced, droppedWith, sweeps or derived; it sets %d", id, kinds)
		}
		if g.sweeps != nil && len(g.sweeps) == 0 {
			t.Errorf("%s: a sweeps gate names its sweeps", id)
		}
	}
	// oobe runs bootstrap-inventory-scan's work, so the scan leaves with oobe's
	// replacement, not as a job of its own; the tick goes after everything.
	if g := hermesCronGates["bootstrap-inventory-scan"]; g.droppedWith != "#5623" {
		t.Errorf("bootstrap-inventory-scan should be dropped with oobe's change (#5623): %+v", g)
	}
	if !hermesCronGates[hermesCronTickJob].derived {
		t.Errorf("%s should be the derived gate", hermesCronTickJob)
	}
}

// The repo watcher leaves the roster only once every sweep it runs has a home,
// so its gate names exactly the sweeps github_scan_gate.py registers: a sweep
// added there fails here until the gate says where it moves.
func TestTheRepoWatcherGateNamesEverySweep(t *testing.T) {
	raw, err := os.ReadFile("../../../agents/platform/scripts/github_scan_gate.py")
	if err != nil {
		t.Fatal(err)
	}
	block := regexp.MustCompile(`(?ms)^SWEEPS = \{\n(.*?)^\}`).FindSubmatch(raw)
	if block == nil {
		t.Fatal("github_scan_gate.py has no SWEEPS = { ... } block")
	}
	// Every line of the block is a sweep entry, a comment or blank: a line in
	// any other spelling (a single-quoted or constant key) fails rather than
	// being skipped, so no entry can slip past the gate.
	entry := regexp.MustCompile(`^\s+"([a-z][a-z0-9_]*)":`)
	var want []string
	for _, line := range strings.Split(string(block[1]), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		m := entry.FindStringSubmatch(line)
		if m == nil {
			t.Fatalf("SWEEPS has a line this test can't read as a sweep entry: %q", line)
		}
		want = append(want, m[1])
	}
	slices.Sort(want)
	var got []string
	for name := range hermesCronGates["github-repo-watcher"].sweeps {
		got = append(got, name)
	}
	slices.Sort(got)
	if len(want) == 0 || !slices.Equal(got, want) {
		t.Fatalf("github-repo-watcher's gate names sweeps %v; github_scan_gate.py registers %v", got, want)
	}
}

// The tick is derived: it waits while any other job's gate, the migration or
// the idle hold does, and is met once they all are, though it is still
// rostered.
func TestTheTicksGateWaitsForEveryOtherGate(t *testing.T) {
	live := []builtinSchedule{{Name: "compliance-audit", ReplacesHermes: true}}
	roster := []string{"compliance-audit", hermesCronTickJob}
	tick := hermesCronTickJob + " (after every other job, the migration and the idle hold)"
	if got := hermesCronUnmet(live, roster, true, true); len(got) != 0 {
		t.Errorf("every other gate met, the migration and the idle hold in: the tick should be met, got %v", got)
	}
	if got := hermesCronUnmet(live, roster, false, true); !slices.Equal(got, []string{hermesCronMigrationPrerequisite, tick}) {
		t.Errorf("without the migration the tick waits: got %v", got)
	}
	// Without the idle hold the tick waits even with everything else met:
	// stopping it would end Hermes' idle policy before the operator's starts
	// (#10784).
	if got := hermesCronUnmet(live, roster, true, false); !slices.Equal(got, []string{tick}) {
		t.Errorf("without the idle hold the tick waits: got %v", got)
	}
	if got := hermesCronUnmet(nil, roster, true, true); !slices.Equal(got, []string{"compliance-audit", tick}) {
		t.Errorf("with a job unreplaced the tick waits: got %v", got)
	}
	if got := hermesCronUnmet(nil, []string{"chat-delivery-watch", "github-repo-watcher"}, true, true); !slices.Contains(got, "chat-delivery-watch (dropped with #5622)") ||
		!slices.ContainsFunc(got, func(u string) bool {
			return strings.HasPrefix(u, "github-repo-watcher (moves with its sweeps: issues (#5622), listing_none (")
		}) {
		t.Errorf("a dropped or sweeps job is unmet while rostered: got %v", got)
	}
}

// The removal release can't be chosen while any gate is unmet or without the
// migration, nor unless the release before it (where a rollback lands) could
// keep every yielded job off: the marks, the profiles map, the fire path and
// the zoned marks and the idle hold shipped at least two releases earlier,
// and every replaced job's row live before removal.
func TestTheRemovalReleaseMeetsEveryGate(t *testing.T) {
	if got := hermesCronRemovalProblems(hermesCronRemovalSince, builtinSchedules(a2aTestAgent()), hermesCronShippedRoster, hermesCronMigrationInRelease,
		hermesCronRemovalSinces{hermesCronMarkerSince, hermesCronProfilesSince, hermesCronMigratedSince, hermesCronTimeZoneSince, hermesCronIdleHoldSince, hermesCronMigratedRefusedSince}); len(got) != 0 {
		t.Fatalf("hermesCronRemovalSince %q can't remove Hermes cron in this release:\n%s", hermesCronRemovalSince, strings.Join(got, "\n"))
	}
	saved := hermesCronGates["compliance-audit"]
	t.Cleanup(func() { hermesCronGates["compliance-audit"] = saved })
	live := []builtinSchedule{{Name: "compliance-audit", ReplacesHermes: true}}
	roster := []string{"compliance-audit", hermesCronTickJob}
	ok := hermesCronRemovalSinces{marker: "0.68.0", profiles: "0.67.0", migrated: "0.68.0", timeZone: "0.68.0", idleHold: "0.68.0", migratedRefused: "0.68.0"}
	with := func(f func(*hermesCronRemovalSinces)) hermesCronRemovalSinces { s := ok; f(&s); return s }
	tick := "unmet: " + hermesCronTickJob + " (after every other job, the migration and the idle hold)"
	for _, tc := range []struct {
		name, removal, liveSince string
		rows                     []builtinSchedule
		migration                bool
		since                    hermesCronRemovalSinces
		want                     []string
	}{
		{name: "not chosen", removal: ""},
		{name: "everything shipped two releases earlier, the row live the release before", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true, since: ok},
		{name: "not a release", removal: "latest", want: []string{"the removal release latest isn't a release (X.Y.0)"}},
		{name: "a new major", removal: "1.0.0", want: []string{"the removal release 1.0.0 opens a major version, so the release before it can't be told"}},
		{name: "a job unreplaced", removal: "0.70.0", liveSince: "0.69.0", migration: true, since: ok, want: []string{"unmet: compliance-audit", tick}},
		{name: "no migration", removal: "0.70.0", liveSince: "0.69.0", rows: live, since: ok, want: []string{"unmet: " + hermesCronMigrationPrerequisite, tick}},
		{name: "marks in the release before", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.marker = "0.69.0" }),
			want:  []string{"hermesCronMarkerSince 0.69.0 isn't strictly before 0.69.0, the release a rollback out of 0.70.0 lands on"}},
		{name: "no profiles release", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.profiles = "" }),
			want:  []string{"hermesCronProfilesSince names no release (X.Y.0), so a rollback out of 0.70.0 would run yielded jobs again"}},
		{name: "fire path in the release before", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.migrated = "0.69.0" }),
			want:  []string{"hermesCronMigratedSince 0.69.0 isn't strictly before 0.69.0, the release a rollback out of 0.70.0 lands on"}},
		{name: "zoned marks unset", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.timeZone = "" }),
			want:  []string{"hermesCronTimeZoneSince names no release (X.Y.0), so a rollback out of 0.70.0 would run yielded jobs again"}},
		{name: "no idle-hold release", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.idleHold = "" }),
			want:  []string{"hermesCronIdleHoldSince names no release (X.Y.0), so a rollback out of 0.70.0 would run idle installs' schedules unheld"}},
		{name: "the idle hold in the release before", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.idleHold = "0.69.0" }),
			want:  []string{"hermesCronIdleHoldSince 0.69.0 isn't strictly before 0.69.0, the release a rollback out of 0.70.0 lands on"}},
		{name: "the idle hold in the removal release", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.idleHold = "0.70.0" }),
			want:  []string{"hermesCronIdleHoldSince 0.70.0 isn't strictly before 0.69.0, the release a rollback out of 0.70.0 lands on"}},
		{name: "no migrated-refusal stop release", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.migratedRefused = "" }),
			want:  []string{"hermesCronMigratedRefusedSince names no release (X.Y.0), so a rollback out of 0.70.0 would keep yielding migrated jobs whose runs the gateway refuses, so they run nowhere"}},
		{name: "the migrated-refusal stop in the release before", removal: "0.70.0", liveSince: "0.69.0", rows: live, migration: true,
			since: with(func(s *hermesCronRemovalSinces) { s.migratedRefused = "0.69.0" }),
			want:  []string{"hermesCronMigratedRefusedSince 0.69.0 isn't strictly before 0.69.0, the release a rollback out of 0.70.0 lands on"}},
		{name: "the replacement goes live in the removal release", removal: "0.70.0", liveSince: "0.70.0", rows: live, migration: true, since: ok,
			want: []string{`compliance-audit: its replacement isn't live before 0.70.0 (liveSince "0.70.0"), so Off couldn't take effect in 0.69.0`}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := saved
			g.liveSince = tc.liveSince
			hermesCronGates["compliance-audit"] = g
			if got := hermesCronRemovalProblems(tc.removal, tc.rows, roster, tc.migration, tc.since); !slices.Equal(got, tc.want) {
				t.Errorf("got  %q\nwant %q", got, tc.want)
			}
		})
	}
}

// In this release no Hermes cron job has a live replacement, and the
// migration isn't in, so Off is refused and names them.
func TestHermesCronGatesAreUnmetInThisRelease(t *testing.T) {
	unmet := hermesCronUnmetInRelease(builtinSchedules(a2aTestAgent()), hermesCronShippedRoster)
	for _, want := range []string{"compliance-audit", "post-merge-check", "oobe", "profile-cron-tick (after every other job, the migration and the idle hold)", hermesCronMigrationPrerequisite} {
		if !slices.Contains(unmet, want) {
			t.Errorf("unmet gates lack %q: %v", want, unmet)
		}
	}
	// A canary isn't live.
	if slices.Contains(unmet, "compliance-audit-canary") {
		t.Errorf("a canary row was read as a roster job: %v", unmet)
	}
}

// ownedBuiltin is name as the operator's own built-in AgentSchedule for agent.
func ownedBuiltin(agent *agentv1alpha1.PlatformAgent, name, profile string, suspend bool) *agentv1alpha1.AgentSchedule {
	return &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{
			Name: name, Namespace: agent.Namespace,
			Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin},
			OwnerReferences: []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
				Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}},
		},
		Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: profile}, Schedule: "0 6 * * *", Suspend: suspend},
	}
}

func liveRow(name string) builtinSchedule {
	return builtinSchedule{Name: name, ReplacesHermes: true, Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"}, Schedule: "0 6 * * *"}}
}

func TestHermesCronYieldAndDecide(t *testing.T) {
	rows := []builtinSchedule{liveRow("compliance-audit"), liveRow("stall-watch"), {Name: "ai-security-audit" + builtinCanarySuffix, Canary: true}}
	owner := hermesCronAgent("", 0)
	rows = append(rows, liveRow("post-merge-check"))
	scheds := map[string]*agentv1alpha1.AgentSchedule{
		"compliance-audit": ownedBuiltin(owner, "compliance-audit", "fleet-audit", false),
		"stall-watch":      ownedBuiltin(owner, "stall-watch", "helpers", true),
		// A schedule someone else made at a built-in's name never silences
		// the Hermes cron job.
		"post-merge-check": {ObjectMeta: metav1.ObjectMeta{Name: "post-merge-check", Namespace: owner.Namespace}},
	}
	// A schedule being deleted doesn't yield either.
	deleting := ownedBuiltin(owner, "upgrade-retrospective", "fleet-audit", false)
	deleting.DeletionTimestamp = &metav1.Time{}
	scheds["upgrade-retrospective"] = deleting
	rows = append(rows, liveRow("upgrade-retrospective"))
	yield, lost := hermesCronYield(owner, rows, scheds)
	if !slices.Equal(yield, []string{"compliance-audit"}) || !slices.Equal(lost, []string{"post-merge-check", "stall-watch", "upgrade-retrospective"}) {
		t.Fatalf("yield %v lost %v", yield, lost)
	}
	for _, tc := range []struct {
		name                  string
		was                   bool
		unmet, missing, lostL []string
		reason                string
		inEffect              bool
		contains              string
	}{
		{"unmet release", false, []string{"oobe"}, nil, nil, reasonHermesCronGatesUnmet, false, "oobe"},
		{"install missing", false, nil, []string{"the built-in AgentSchedule x"}, nil, reasonHermesCronInstallNotReady, false, "the built-in AgentSchedule x"},
		{"all met", false, nil, nil, nil, reasonHermesCronOff, true, "1 jobs"},
		{"sticky through unmet", true, []string{"oobe"}, []string{"y"}, nil, reasonHermesCronOff, true, "1 jobs"},
		{"replacement lost", true, nil, nil, []string{"stall-watch"}, reasonHermesCronReplacementLost, true, "stall-watch"},
	} {
		v := decideHermesCron(tc.was, tc.unmet, tc.missing, yield, tc.lostL)
		if v.reason != tc.reason || v.inEffect != tc.inEffect || !strings.Contains(v.message, tc.contains) {
			t.Errorf("%s: verdict %+v", tc.name, v)
		}
	}
}

// The env, the volume and the mount render only while Off is in effect.
func TestHermesCronRendersOnlyInEffect(t *testing.T) {
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"unset":          a2aTestAgent(),
		"Off, not yet":   hermesCronAgent(hermesCronOff, 0),
		"On after Off":   hermesCronAgent("Enabled", 4),
		"Off, in effect": hermesCronAgent(hermesCronOff, 4),
	} {
		want := name == "Off, in effect"
		if got := hermesCronEnv(agent) != nil; got != want {
			t.Errorf("%s: env %v, want %v", name, got, want)
		}
		if got := hermesCronVolumes(agent) != nil && hermesCronMounts(agent) != nil; got != want {
			t.Errorf("%s: volume and mount %v, want %v", name, got, want)
		}
	}
}

func hermesCronAgent(setting string, offSince int64) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.UID, agent.Generation = "agent-uid", 4
	if setting != "" {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{HermesCron: setting}
	}
	if offSince > 0 {
		agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{OffSinceGeneration: offSince}
	}
	return agent
}

// The switch's life on one agent, with this release's gates met by a narrowed
// roster: On records lastImage alone; Off takes effect and renders the yield
// list; a replacement lost drops out with a Warning; On removes the list.
func TestReconcileHermesCron(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit", "stall-watch"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)

	agent := hermesCronAgent("", 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	scheme := setupScheme()
	scheds := []client.Object{
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false),
		ownedBuiltin(agent, "stall-watch", "helpers", false),
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append(scheds, agent)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit"), liveRow("stall-watch")}
		}}
	live := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		return got
	}
	yieldFile := func() (string, bool) {
		t.Helper()
		cm := &corev1.ConfigMap{}
		err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm)
		if apierrors.IsNotFound(err) {
			return "", false
		}
		if err != nil {
			t.Fatal(err)
		}
		// The operator's common labels, not ones of its own: managed-by
		// matches the field owner, as on every other object it applies.
		if got := cm.Labels[labelManagedBy]; got != fieldOwner {
			t.Errorf("the yield list's %s label is %q, want %q", labelManagedBy, got, fieldOwner)
		}
		return cm.Data[hermesCronYieldKey], true
	}

	// Unset: lastImage only, no condition, no list.
	if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	if got := live(); got.Status.HermesCron == nil || got.Status.HermesCron.LastImage != hermesCronTestImage() || apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType) != nil {
		t.Fatalf("unset: status %+v", got.Status.HermesCron)
	}
	if _, ok := yieldFile(); ok {
		t.Fatalf("unset: a yield list exists")
	}

	// A status write reads the stored object back, spec included, so a spec
	// change goes to the store first.
	setSpec := func(setting string) {
		t.Helper()
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{HermesCron: setting}
		if err := cl.Update(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}

	// Off: takes effect, yields both.
	setSpec(hermesCronOff)
	if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	c := apimeta.FindStatusCondition(live().Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronOff || !hermesCronInEffect(agent) {
		t.Fatalf("Off: condition %+v, in effect %v", c, hermesCronInEffect(agent))
	}
	if data, ok := yieldFile(); !ok || !strings.Contains(data, `"compliance-audit"`) || !strings.Contains(data, `"stall-watch"`) {
		t.Fatalf("Off: yield list %q", data)
	}

	// A replacement suspended: it leaves the list, Warning event, still in effect.
	sw := &agentv1alpha1.AgentSchedule{}
	if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: "stall-watch"}, sw); err != nil {
		t.Fatal(err)
	}
	sw.Spec.Suspend = true
	if err := cl.Update(ctx, sw); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	c = apimeta.FindStatusCondition(live().Status.Conditions, hermesCronConditionType)
	if c == nil || c.Reason != reasonHermesCronReplacementLost || !strings.Contains(c.Message, "stall-watch") || !hermesCronInEffect(agent) {
		t.Fatalf("lost: condition %+v", c)
	}
	if data, _ := yieldFile(); strings.Contains(data, "stall-watch") {
		t.Fatalf("lost: stall-watch still yields: %q", data)
	}
	select {
	case e := <-rec.Events:
		if !strings.Contains(e, "ReplacementLost") {
			t.Errorf("event %q", e)
		}
	default:
		t.Errorf("no Warning event for the lost replacement")
	}

	// On: the condition and the list go, history kept.
	setSpec("Enabled")
	if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	got := live()
	if apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType) != nil || got.Status.HermesCron.OffSinceGeneration != 0 {
		t.Fatalf("On: status %+v", got.Status.HermesCron)
	}
	if _, ok := yieldFile(); ok {
		t.Fatalf("On: the yield list remains")
	}
}

// The paths that must not fail the reconcile or render a stale switch: an
// unreadable AgentSchedule API makes no list call and yields nothing; a yield
// write that fails while in effect says so loudly; a pass that changes nothing
// writes nothing.
func TestReconcileHermesCronEdges(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	scheme := setupScheme()
	rows := func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
		return []builtinSchedule{liveRow("compliance-audit")}
	}
	newAgent := func() *agentv1alpha1.PlatformAgent {
		a := hermesCronAgent(hermesCronOff, 0)
		a.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
		return a
	}

	t.Run("unreadable schedules", func(t *testing.T) {
		agent := newAgent()
		lists := 0
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{List: func(ctx context.Context, c client.WithWatch, l client.ObjectList, o ...client.ListOption) error {
				if _, ok := l.(*agentv1alpha1.AgentScheduleList); ok {
					lists++
				}
				return c.List(ctx, l, o...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4), BuiltinSchedules: rows, schedulesUnreadable: true}
		if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
			t.Fatal(err)
		}
		c := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
		if lists != 0 || c == nil || c.Reason != reasonHermesCronInstallNotReady || hermesCronInEffect(agent) {
			t.Fatalf("lists %d, condition %+v", lists, c)
		}
	})

	t.Run("yield write fails while the agent image is overridden", func(t *testing.T) {
		agent := newAgent()
		agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{OffSinceGeneration: 2}
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, ownedBuiltin(agent, "compliance-audit", "fleet-audit", false)).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{Patch: func(ctx context.Context, c client.WithWatch, o client.Object, p client.Patch, opts ...client.PatchOption) error {
				if _, ok := o.(*corev1.ConfigMap); ok {
					return apierrors.NewServiceUnavailable("down")
				}
				return c.Patch(ctx, o, p, opts...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4), BuiltinSchedules: rows}
		if err := r.reconcileHermesCron(ctx, agent, "registry.example/custom/platform-agent:mine"); err != nil {
			t.Fatal(err)
		}
		// The override stays the reason, the failed write is added, and no
		// empty "should yield" list is printed.
		c := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
		if c == nil || c.Reason != reasonHermesCronImagesOverridden || !strings.Contains(c.Message, "can't be emptied") || strings.Contains(c.Message, "yield exactly: ") {
			t.Fatalf("condition %+v", c)
		}
	})

	t.Run("yield write fails while in effect", func(t *testing.T) {
		agent := newAgent()
		agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{OffSinceGeneration: 2}
		rec := record.NewFakeRecorder(4)
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, ownedBuiltin(agent, "compliance-audit", "fleet-audit", false)).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{Patch: func(ctx context.Context, c client.WithWatch, o client.Object, p client.Patch, opts ...client.PatchOption) error {
				if _, ok := o.(*corev1.ConfigMap); ok {
					return apierrors.NewServiceUnavailable("down")
				}
				return c.Patch(ctx, o, p, opts...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: rec, BuiltinSchedules: rows}
		if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
			t.Fatal(err)
		}
		c := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
		if c == nil || c.Reason != reasonHermesCronYieldNotApplied || !strings.Contains(c.Message, "compliance-audit") || !hermesCronInEffect(agent) {
			t.Fatalf("condition %+v", c)
		}
		select {
		case e := <-rec.Events:
			if !strings.Contains(e, reasonHermesCronYieldNotApplied) {
				t.Errorf("event %q", e)
			}
		default:
			t.Errorf("no Warning event")
		}
	})

	t.Run("a failed write before it takes effect renders nothing", func(t *testing.T) {
		agent := newAgent()
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, ownedBuiltin(agent, "compliance-audit", "fleet-audit", false)).
			WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{Patch: func(ctx context.Context, c client.WithWatch, o client.Object, p client.Patch, opts ...client.PatchOption) error {
				if _, ok := o.(*corev1.ConfigMap); ok {
					return apierrors.NewServiceUnavailable("down")
				}
				return c.Patch(ctx, o, p, opts...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4), BuiltinSchedules: rows}
		if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
			t.Fatal(err)
		}
		if hermesCronInEffect(agent) || hermesCronEnv(agent) != nil {
			t.Fatalf("an unapplied list took effect: %+v", agent.Status.HermesCron)
		}
	})

	t.Run("no write when nothing changed", func(t *testing.T) {
		agent := a2aTestAgent()
		agent.UID = "agent-uid"
		writes := 0
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
			WithInterceptorFuncs(interceptor.Funcs{SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, o client.Object, opts ...client.SubResourceUpdateOption) error {
				writes++
				return c.SubResource(sub).Update(ctx, o, opts...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4), BuiltinSchedules: rows}
		for range 3 {
			if err := r.reconcileHermesCron(ctx, agent, hermesCronTestImage()); err != nil {
				t.Fatal(err)
			}
		}
		if writes != 1 {
			t.Errorf("status writes over three unchanged passes = %d, want 1", writes)
		}
	})
}

// olderCRDWithoutHermesCronDir is the CRD directory with spec.schedules
// hermesCron removed, as a release before #5625 serves it.
func olderCRDWithoutHermesCronDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	files, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range files {
		raw, err := os.ReadFile(filepath.Join(envtestCRDDir, file.Name()))
		if err != nil {
			t.Fatal(err)
		}
		if file.Name() == platformAgentCRDFile {
			doc := parseCRD(t, raw)
			for _, spec := range crdSpecSchemas(t, doc) {
				schedules := spec["properties"].(map[string]any)["schedules"].(map[string]any)["properties"].(map[string]any)
				if _, ok := schedules["hermesCron"]; !ok {
					t.Fatal("this release's CRD has no spec.schedules.hermesCron; the fixture would not be a skew")
				}
				delete(schedules, "hermesCron")
			}
			for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
				status := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)["properties"].(map[string]any)["status"].(map[string]any)["properties"].(map[string]any)
				if _, ok := status["hermesCron"]; !ok {
					t.Fatal("this release's CRD has no status.hermesCron; the fixture would not be a skew")
				}
				delete(status, "hermesCron")
			}
			if raw, err = yaml.Marshal(doc); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(dir, file.Name()), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// An older CRD and this release's operator (N+1 operator, N CRD): the API
// server prunes a stored hermesCron, so the operator reads it as unset,
// writes no HermesCron condition and renders no yield list. An older operator
// with this release's CRD never reads the field, so it suspends and resumes
// no AgentSchedule: the switch acts only on the agent image's Hermes cron.
func TestAnOlderCRDPrunesHermesCronEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfigWithCRDs(t, olderCRDWithoutHermesCronDir(t))
	base, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	// Counts the status writes sent: the API server drops one that changes
	// nothing once pruned, so the resourceVersion alone can't show it.
	statusWrites := 0
	cl := interceptor.NewClient(base, interceptor.Funcs{SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, o client.Object, opts ...client.SubResourceUpdateOption) error {
		if _, ok := o.(*agentv1alpha1.PlatformAgent); ok && sub == "status" {
			statusWrites++
		}
		return c.SubResource(sub).Update(ctx, o, opts...)
	}})
	ctx := context.Background()
	agent := hermesCronAgent(hermesCronOff, 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ClusterName: "c", Location: "l", ProjectID: "p"}
	mustCreate(ctx, t, cl, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}})
	agent.UID = ""
	mustCreate(ctx, t, cl, agent)
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
		t.Fatal(err)
	}
	if got := hermesCronSetting(stored); got != "" {
		t.Fatalf("the older CRD kept hermesCron %q; the fixture is not a skew", got)
	}
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return nil }}
	if err := r.reconcileHermesCron(ctx, stored, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	if apimeta.FindStatusCondition(stored.Status.Conditions, hermesCronConditionType) != nil || hermesCronInEffect(stored) || hermesCronEnv(stored) != nil {
		t.Fatalf("a pruned hermesCron acted: %+v", stored.Status)
	}
	// The CRD prunes status.hermesCron too, so what the first pass wrote never
	// comes back: the echo record stops the next pass writing it again.
	if !r.hermesCronPruned(stored) {
		t.Fatal("the first pass found status.hermesCron pruned but kept no record")
	}
	first := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), first); err != nil {
		t.Fatal(err)
	}
	if first.Status.HermesCron != nil {
		t.Fatalf("the older CRD stored status.hermesCron %+v; the fixture is not a skew", first.Status.HermesCron)
	}
	if statusWrites != 1 {
		t.Fatalf("the first pass sent %d status writes, want 1", statusWrites)
	}
	if err := r.reconcileHermesCron(ctx, first, hermesCronTestImage()); err != nil {
		t.Fatal(err)
	}
	if statusWrites != 1 {
		t.Fatalf("the second pass sent the status write again (%d sent) though the CRD prunes what it writes", statusWrites)
	}
}

// Every live built-in row that takes a Hermes cron job's name meets
// hermesCronLiveRowProblems: a replaced gate row naming the release it went
// live in, at or after the release whose image honours the yield mark.
func TestEveryLiveReplacementCarriesItsRelease(t *testing.T) {
	if problems := hermesCronLiveRowProblems(builtinSchedules(&agentv1alpha1.PlatformAgent{})); len(problems) > 0 {
		t.Errorf("built-in rows a rollback would run beside their Hermes cron job:\n%s", strings.Join(problems, "\n"))
	}
}
