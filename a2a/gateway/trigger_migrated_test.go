package gateway

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A migrated schedule's run (#9880) goes at unattended with its own trigger and
// no run claims, and only for an accepted, creatorless schedule that carries
// both provenance marks, while the PlatformAgent reports the provenance policy
// in place and the profile allows unattended.

func migratedSchedule() scheduleView {
	return scheduleView{Name: "nightly-digest", Profile: "cluster", Prompt: "Summarise last night's alerts.",
		Parameters: targetParams("p1", "us-east1", "prod"), Migrated: true, Accepted: true}
}

func migratedSubmit() lib.TriggerSubmit {
	return lib.TriggerSubmit{
		Trigger:        lib.TriggerClaim{Name: "schedule/nightly-digest", Origin: lib.TriggerOriginMigrated},
		IdempotencyKey: "schedule/kubeagents-system/nightly-digest/1763100000",
		Schedule:       lib.ScheduleRef{Namespace: "kubeagents-system", Name: "nightly-digest"},
		Profile:        "cluster",
		Parameters:     targetParams("p1", "us-east1", "prod"),
		Prompt:         "Summarise last night's alerts.",
		Delivery:       lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "nightly-digest"},
	}
}

func provenancePolicyCR(status string) map[string]any {
	conditions := []any{map[string]any{"type": "Ready", "status": "True"}}
	if status != "" {
		conditions = append(conditions, map[string]any{"type": "ProvenancePolicy", "status": status, "reason": "ProvenancePolicyInPlace"})
	}
	return map[string]any{"status": map[string]any{"conditions": conditions}}
}

// startMigratedRig is a trigger rig with the schedule check on, the migrated
// schedule in its view, and a PlatformAgent that reports the policy in place.
func startMigratedRig(t *testing.T, view scheduleView) *triggerRig {
	t.Helper()
	tr := startTriggerRig(t, func(c *Config) { c.ScheduleCheck = true })
	tr.g.schedules = settledSource(view)
	tr.g.usage = fakeUsageSource{cr: provenancePolicyCR("True")}
	return tr
}

func TestAMigratedSchedulesRunGoesAtUnattendedWithItsTriggerAndNoRunClaims(t *testing.T) {
	tr := startMigratedRig(t, migratedSchedule())
	reply := tr.submit(t, "schedule", migratedSubmit())
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	m := tr.submissions()[0]
	if want := lib.TaskSubmitSubject("cluster", "unattended", lib.SubmitKindTop, reply.TaskID); m.Subject != want {
		t.Fatalf("published on %s, want %s", m.Subject, want)
	}
	env := envelopeOf(t, m)
	want := capability.Trigger{Name: "schedule/nightly-digest", Origin: lib.TriggerOriginMigrated}
	if trig, err := capability.TriggerFromAuthority(env.Authority); err != nil || trig == nil || *trig != want {
		t.Fatalf("authority trigger = %+v, %v; want %+v", trig, err, want)
	}
	if claims, err := capability.RunClaimsFromAuthority(env.Authority); err != nil || claims.Requester != nil || claims.Interactive || claims.ScheduledRun != nil {
		t.Fatalf("authority run claims = %+v, %v; a migrated run carries none", claims, err)
	}
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		t.Fatalf("authority grant: %v, %v", present, err)
	}
	entry := readCapEntry(t, tr.url, ref)
	if entry.Tier != capability.TierUnattended || entry.Trigger == nil || *entry.Trigger != want ||
		entry.Requester != nil || entry.Interactive || entry.ScheduledRun != nil {
		t.Fatalf("grant = %+v", entry)
	}
}

// Every way the schedule falls short is refused before anything is minted or
// published, and never falls back to another tier.
func TestAMigratedRunIsRefusedForAScheduleThatIsNotAnAcceptedMigratedOne(t *testing.T) {
	for name, mutate := range map[string]func(*scheduleView){
		"no migration marks": func(v *scheduleView) { v.Migrated = false },
		"not Accepted":       func(v *scheduleView) { v.Accepted = false },
		"a built-in":         func(v *scheduleView) { v.Builtin = true },
		"a creator":          func(v *scheduleView) { v.CreatedByBackend, v.CreatedBySubject = gchatBackend, "u-1" },
		"another prompt":     func(v *scheduleView) { v.Prompt = "Delete everything." },
	} {
		t.Run(name, func(t *testing.T) {
			view := migratedSchedule()
			mutate(&view)
			tr := startMigratedRig(t, view)
			reply := tr.submit(t, "schedule", migratedSubmit())
			if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid {
				t.Fatalf("reply = %+v; want refused invalid", reply)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("a refused run published %d submission(s)", n)
			}
		})
	}
}

func TestAMigratedRunNeedsTheProvenancePolicyInPlace(t *testing.T) {
	for name, c := range map[string]struct {
		usage  usageSource
		reason string
	}{
		"the condition False":          {fakeUsageSource{cr: provenancePolicyCR("False")}, lib.TriggerRefusedTierNotAllowed},
		"the condition missing":        {fakeUsageSource{cr: provenancePolicyCR("")}, lib.TriggerRefusedTierNotAllowed},
		"the condition Unknown":        {fakeUsageSource{cr: provenancePolicyCR("Unknown")}, lib.TriggerRefusedTierNotAllowed},
		"no status":                    {fakeUsageSource{cr: map[string]any{}}, lib.TriggerRefusedTierNotAllowed},
		"the PlatformAgent unreadable": {fakeUsageSource{err: errors.New("forbidden")}, lib.TriggerRefusedUnavailable},
		"no PlatformAgent reader":      {nil, lib.TriggerRefusedTierNotAllowed},
	} {
		t.Run(name, func(t *testing.T) {
			tr := startMigratedRig(t, migratedSchedule())
			tr.g.usage = c.usage
			reply := tr.submit(t, "schedule", migratedSubmit())
			if reply.Refused == nil || reply.Refused.Reason != c.reason {
				t.Fatalf("reply = %+v; want refused %s", reply, c.reason)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("a refused run published %d submission(s)", n)
			}
		})
	}
}

// With the schedule check off nothing holds the run to its schedule, so a
// migrated run is refused, whatever the PlatformAgent says.
func TestAMigratedRunIsRefusedWithTheScheduleCheckOff(t *testing.T) {
	tr := startMigratedRig(t, migratedSchedule())
	tr.g.cfg.ScheduleCheck = false
	reply := tr.submit(t, "schedule", migratedSubmit())
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(reply.Refused.Detail, "A2A_SCHEDULE_CHECK") {
		t.Fatalf("reply = %+v", reply)
	}
}

// A migrated run that names no cluster gets no report credential, and the
// dispatcher refuses it at admission, so the gateway refuses it first: nothing
// is minted or published.
func TestAMigratedRunThatNamesNoClusterIsRefused(t *testing.T) {
	view := migratedSchedule()
	view.Profile, view.Parameters = "fleet-audit", nil
	tr := startMigratedRig(t, view)
	s := migratedSubmit()
	s.Profile, s.Parameters = "fleet-audit", nil
	reply := tr.submit(t, "schedule", s)
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(reply.Refused.Detail, "must name a cluster") {
		t.Fatalf("reply = %+v; want refused tier_not_allowed for naming no cluster", reply)
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("a refused run published %d submission(s)", n)
	}
}

// A profile that doesn't allow unattended refuses a migrated run, as it does a
// built-in's.
func TestAMigratedRunIsRefusedByAProfileWithoutUnattended(t *testing.T) {
	view := migratedSchedule()
	view.Profile = "readonly"
	tr := startMigratedRig(t, view)
	s := migratedSubmit()
	s.Profile = "readonly"
	reply := tr.submit(t, "schedule", s)
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed {
		t.Fatalf("reply = %+v; want refused tier_not_allowed", reply)
	}
}

// A migrated run stays at the built-in unattended tier, the only tier its
// credential is carried at: a profile whose unattended mode is a Tier
// resource (#9769) refuses it, where a built-in run there goes at that tier.
func TestAMigratedRunIsRefusedByAProfileWhoseUnattendedModeIsATierResource(t *testing.T) {
	loadModeTiers(t)
	view := migratedSchedule()
	// On a cluster, so the refusal isn't the one a run naming no cluster
	// gets at a Tier resource.
	view.Profile, view.Parameters = "nightlyonly", targetParams("p1", "us-east1", "prod")
	tr := startMigratedRig(t, view)
	tr.g.profiles.put("nightlyonly", &lib.AgentCard{Name: "nightlyonly", Tiers: []string{"read", "nightly"}, Parameters: clusterParams})
	s := migratedSubmit()
	s.Profile, s.Parameters = "nightlyonly", targetParams("p1", "us-east1", "prod")
	reply := tr.submit(t, "schedule", s)
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(reply.Refused.Detail, "does not allow the unattended tier") {
		t.Fatalf("reply = %+v; want refused tier_not_allowed for the unattended tier", reply)
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("a refused run published %d submission(s)", n)
	}
}

// The submission's own shape is lib's: a creator, a stream or a script, or an
// event source, on the migrated origin is refused as malformed.
func TestAMalformedMigratedSubmissionIsRefused(t *testing.T) {
	tr := startMigratedRig(t, migratedSchedule())
	for name, mutate := range map[string]func(*lib.TriggerSubmit){
		"a creator": func(s *lib.TriggerSubmit) { s.Creator = &lib.TriggerCreator{Backend: gchatBackend, Subject: "u-1"} },
		"a stream":  func(s *lib.TriggerSubmit) { s.Trigger.Stream = "nightly-digest" },
		"a script":  func(s *lib.TriggerSubmit) { s.Trigger.Script = "feedback-prompt" },
	} {
		s := migratedSubmit()
		mutate(&s)
		if reply := tr.submit(t, "schedule", s); reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid {
			t.Errorf("%s: reply = %+v; want refused invalid", name, reply)
		}
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("refused runs published %d submission(s)", n)
	}
}

// A pending migrated run is never published for a built-in submission under
// the same key, even when the schedule's view now says built-in: the origin
// its grant was minted for must be the submission's.
func TestAPendingMigratedRunIsNotRepublishedAsABuiltInRun(t *testing.T) {
	tr := startMigratedRig(t, migratedSchedule())
	s := migratedSubmit()
	if first := tr.submit(t, "schedule", s); first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/nightly-digest")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	view := migratedSchedule()
	view.Builtin, view.Migrated, view.Accepted = true, false, false
	tr.g.schedules = settledSource(view)
	builtin := s
	builtin.Trigger.Origin, builtin.Trigger.Stream = lib.TriggerOriginBuiltin, "nightly-digest"
	if again := tr.submit(t, "schedule", builtin); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid ||
		!strings.Contains(again.Refused.Detail, "another origin") {
		t.Fatalf("a pending migrated run retried as a built-in one = %+v, want invalid for another origin", again)
	}
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}

// A pending migrated run's retry takes the provenance gate again: with the
// policy no longer in place it is refused, and not published a second time.
func TestAPendingMigratedRunIsRefusedOnceThePolicyIsNoLongerInPlace(t *testing.T) {
	tr := startMigratedRig(t, migratedSchedule())
	s := migratedSubmit()
	if first := tr.submit(t, "schedule", s); first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/nightly-digest")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	tr.g.usage = fakeUsageSource{cr: provenancePolicyCR("False")}
	if again := tr.submit(t, "schedule", s); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedTierNotAllowed {
		t.Fatalf("a pending migrated run's retry with the policy gone = %+v, want tier_not_allowed", again)
	}
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}

// A pending built-in run is never published for a migrated submission under
// the same key, even when the schedule's view now says migrated.
func TestAPendingBuiltInRunIsNotRepublishedAsAMigratedRun(t *testing.T) {
	view := migratedSchedule()
	view.Builtin, view.Migrated, view.Accepted = true, false, false
	tr := startMigratedRig(t, view)
	builtin := migratedSubmit()
	builtin.Trigger.Origin, builtin.Trigger.Stream = lib.TriggerOriginBuiltin, "nightly-digest"
	if first := tr.submit(t, "schedule", builtin); first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/nightly-digest")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	asStillPending(t, tr.g, &rec.TriggerRuns[0], builtin)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	tr.g.schedules = settledSource(migratedSchedule())
	if again := tr.submit(t, "schedule", migratedSubmit()); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid ||
		!strings.Contains(again.Refused.Detail, "another origin") {
		t.Fatalf("a pending built-in run retried as a migrated one = %+v, want invalid for another origin", again)
	}
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}
