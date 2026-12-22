package capability

import (
	"context"
	"testing"
)

var migratedTrigger = Trigger{Name: "schedule/nightly-digest", Origin: "migrated"}

// A migrated schedule's trigger (#9880) binds as a built-in's does: on an
// unattended grant only, with no run claims beside it, and in its own shape (no
// stream, no script).
func TestAMigratedTriggerIsForTheUnattendedTierAloneWithNoStream(t *testing.T) {
	ok := migratedTrigger
	if err := triggeredGrant(&ok).Validate(); err != nil {
		t.Fatalf("an unattended grant with a migrated trigger should validate: %v", err)
	}
	read := profileGrant(TierRead, "tse")
	read.Trigger = &ok
	mustRefuse(t, read.Validate(), "trigger at a tier that is not of the unattended mode")
	stream := Trigger{Name: "schedule/nightly-digest", Origin: "migrated", Stream: "nightly-digest"}
	mustRefuse(t, triggeredGrant(&stream).Validate(), "trigger whose shape is not valid")
	script := Trigger{Name: "schedule/nightly-digest", Origin: "migrated", Script: "feedback-prompt"}
	mustRefuse(t, triggeredGrant(&script).Validate(), "trigger whose shape is not valid")
	scheduled := triggeredGrant(&ok)
	scheduled.ScheduledRun = &ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly-digest"}
	mustRefuse(t, scheduled.Validate(), "both a scheduled run and a trigger")
	requested := triggeredGrant(&ok)
	r := testRequester
	requested.Requester = &r
	mustRefuse(t, requested.Validate(), "requester beside a migrated trigger")
}

// A Tier resource of the unattended mode takes a built-in trigger (#9769),
// but not a migrated one: its credential is carried at the built-in
// unattended tier alone.
func TestAMigratedTriggerIsRefusedAtATierResourceOfTheUnattendedMode(t *testing.T) {
	restoreTiers(t)
	LoadTiers([]TierDefinition{{Name: "read", Mode: TierModeInteractive}, {Name: "nightly", Mode: TierModeUnattended}})
	builtin := Trigger{Name: "schedule/nightly-digest", Origin: "builtin"}
	atNightly := profileGrant("nightly", "fleet-audit")
	atNightly.Trigger = &builtin
	if err := atNightly.Validate(); err != nil {
		t.Fatalf("a built-in trigger at a Tier resource of the unattended mode should validate: %v", err)
	}
	migrated := migratedTrigger
	atNightly.Trigger = &migrated
	mustRefuse(t, atNightly.Validate(), "migrated trigger at a tier other than the built-in unattended")
}

// The verifier holds the request's trigger to the grant's whole: a built-in
// trigger of the same name is not a migrated grant's, and the reverse.
func TestTheVerifierTellsAMigratedTriggerFromABuiltinOne(t *testing.T) {
	s := newStore()
	migrated := migratedTrigger
	builtin := Trigger{Name: "schedule/nightly-digest", Origin: "builtin"}
	withMigrated := s.write(t, rootKey(t, gwTask), triggeredGrant(&migrated))
	withBuiltin := s.write(t, rootKey(t, "gw-task-2"), triggeredGrant(&builtin))
	nc := serveVerifier(t, s)
	c := clientAs(t, nc, podA)
	ctx := context.Background()

	same := migratedTrigger
	if err := c.CheckProfileRun(ctx, withMigrated, "fleet-audit", TierUnattended, targetInScope, &same); err != nil {
		t.Fatalf("the grant's own migrated trigger should be permitted: %v", err)
	}
	asBuiltin := builtin
	mustRefuse(t, c.CheckProfileRun(ctx, withMigrated, "fleet-audit", TierUnattended, targetInScope, &asBuiltin), "trigger is not the grant's")
	asMigrated := migratedTrigger
	mustRefuse(t, c.CheckProfileRun(ctx, withBuiltin, "fleet-audit", TierUnattended, targetInScope, &asMigrated), "trigger is not the grant's")
}
