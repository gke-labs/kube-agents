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

// A migrated schedule's submission (#9880) is the schedule source's, names
// its schedule and no creator, and carries a migrated trigger's own shape.
func TestAMigratedSubmissionIsHeldToItsShape(t *testing.T) {
	t.Parallel()
	good := func() TriggerSubmit {
		return TriggerSubmit{
			Trigger:        TriggerClaim{Name: "schedule/nightly-digest", Origin: TriggerOriginMigrated},
			Schedule:       ScheduleRef{Namespace: "kubeagents-system", Name: "nightly-digest"},
			IdempotencyKey: "schedule/kubeagents-system/nightly-digest/1763100000",
			Profile:        "cluster",
			Prompt:         "summarise",
			Delivery:       ScheduleDelivery{Mode: ScheduleDeliveryChat, JobKey: "nightly-digest"},
		}
	}
	if err := ValidateTriggerSubmit(TriggerSourceSchedule, good()); err != nil {
		t.Fatalf("a migrated schedule's submission: %v", err)
	}
	for name, c := range map[string]struct {
		source string
		mutate func(*TriggerSubmit)
		want   string
	}{
		"an event source": {"pubsub", func(*TriggerSubmit) {}, "source only"},
		"a creator": {TriggerSourceSchedule, func(s *TriggerSubmit) {
			s.Creator = &TriggerCreator{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
		}, "names no creator"},
		"a stream":             {TriggerSourceSchedule, func(s *TriggerSubmit) { s.Trigger.Stream = "nightly-digest" }, "no report stream"},
		"a script":             {TriggerSourceSchedule, func(s *TriggerSubmit) { s.Trigger.Script = "feedback-prompt" }, "no report stream"},
		"another schedule":     {TriggerSourceSchedule, func(s *TriggerSubmit) { s.Schedule.Name = "other" }, "does not name schedule"},
		"another schedule key": {TriggerSourceSchedule, func(s *TriggerSubmit) { s.IdempotencyKey = "schedule/kubeagents-system/other/1763100000" }, ""},
	} {
		s := good()
		c.mutate(&s)
		err := ValidateTriggerSubmit(c.source, s)
		if err == nil || (c.want != "" && !strings.Contains(err.Error(), c.want)) {
			t.Errorf("%s: %v, want a refusal naming %q", name, err, c.want)
		}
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
