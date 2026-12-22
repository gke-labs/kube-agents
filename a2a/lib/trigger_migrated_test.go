package lib

import (
	"strings"
	"testing"
)

// A migrated schedule's trigger (#9880) is schedule/<name> with no stream and
// no script; every other shape of that origin is refused.
func TestValidateTriggerHoldsAMigratedTriggerToAScheduleWithNoStreamOrScript(t *testing.T) {
	t.Parallel()
	if err := ValidateTrigger("schedule/nightly-digest", TriggerOriginMigrated, "", ""); err != nil {
		t.Fatalf("a migrated schedule's trigger: %v", err)
	}
	for name, c := range map[string][4]string{
		"a stream":          {"schedule/nightly-digest", TriggerOriginMigrated, "nightly-digest", ""},
		"a script":          {"schedule/nightly-digest", TriggerOriginMigrated, "", "feedback-prompt"},
		"a bare source":     {"stall-watch", TriggerOriginMigrated, "", ""},
		"a bare schedule":   {"schedule", TriggerOriginMigrated, "", ""},
		"an event source":   {"pubsub/nightly-digest", TriggerOriginMigrated, "", ""},
		"an upper-case one": {"schedule/nightly-digest", "Migrated", "", ""},
	} {
		if err := ValidateTrigger(c[0], c[1], c[2], c[3]); err == nil {
			t.Errorf("%s: accepted %q", name, c)
		}
	}
}

// Every holder of a trigger reads the migrated origin before the gateway admits
// a submission of it: until then a submission naming it is refused, whatever
// its shape.
func TestAMigratedSubmissionIsNotAdmittedYet(t *testing.T) {
	t.Parallel()
	s := TriggerSubmit{
		Trigger:        TriggerClaim{Name: "schedule/nightly-digest", Origin: TriggerOriginMigrated},
		Schedule:       ScheduleRef{Namespace: "kubeagents-system", Name: "nightly-digest"},
		IdempotencyKey: "schedule/kubeagents-system/nightly-digest/2026-12-18T00:00:00Z",
		Profile:        "cluster",
		Prompt:         "summarise",
	}
	err := ValidateTriggerSubmit(TriggerSourceSchedule, s)
	if err == nil || !strings.Contains(err.Error(), "isn't admitted yet") {
		t.Fatalf("a migrated submission: %v, want it refused as not admitted yet", err)
	}
}

// The operator's migrated-schedule submission (rendered by the operator's
// TestTheMigratedTriggerSubmitFixtureIsWhatTheOperatorSends) names the origin
// this package reads as migrated, with a trigger of that origin's shape and
// no creator: the two modules can't share the constant, so this pins it.
func TestTheOperatorsMigratedSubmissionCarriesTheLibsOrigin(t *testing.T) {
	t.Parallel()
	s := readOperatorTriggerSubmit(t, "testdata/rendered-trigger-submit-migrated.json")
	if s.Trigger.Origin != TriggerOriginMigrated {
		t.Fatalf("the operator's migrated origin = %q, want %q", s.Trigger.Origin, TriggerOriginMigrated)
	}
	if err := ValidateTrigger(s.Trigger.Name, s.Trigger.Origin, s.Trigger.Stream, s.Trigger.Script); err != nil {
		t.Fatalf("the operator's migrated trigger: %v", err)
	}
	if s.Creator != nil {
		t.Errorf("the operator's migrated submission names creator %+v", s.Creator)
	}
}
