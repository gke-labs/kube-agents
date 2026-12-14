package gateway

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A user schedule (#5624, Track 7) runs as the person who wrote it: at the
// tier their own turn takes, with no trigger bound, and with the run claims
// (the creator as requester, the schedule it belongs to) behind
// A2A_MINT_RUN_CLAIMS.

const userScheduleCreator = "alice@example.com"

// startUserScheduleRig is a trigger rig whose gchat backend is armed with
// userScheduleCreator listed at the read tier, plus a profile that takes
// unattended work only.
func startUserScheduleRig(t *testing.T, mint bool, tweak func(*Config)) *triggerRig {
	t.Helper()
	tr := startTriggerRig(t, func(c *Config) {
		c.GchatRelayURL = "http://relay.invalid"
		c.GchatAllowedUsers = []string{userScheduleCreator}
		c.TierMembership = append(c.TierMembership, TierMember{Backend: gchatBackend, User: userScheduleCreator, Tier: capability.TierRead})
		c.MintRunClaims = mint
		if tweak != nil {
			tweak(c)
		}
	})
	tr.g.profiles.put("nightly", &lib.AgentCard{Name: "nightly", Tiers: []string{"unattended"}})
	return tr
}

// goodUserScheduleSubmit is a user schedule's submission, written by id on
// gchat, for the operator's schedule team/morning-check.
func goodUserScheduleSubmit(tr *triggerRig, id string) lib.TriggerSubmit {
	return lib.TriggerSubmit{
		Trigger:        lib.TriggerClaim{Name: "schedule/morning-check", Origin: lib.TriggerOriginUser},
		IdempotencyKey: "schedule/kubeagents-system/morning-check/1763100000",
		Schedule:       lib.ScheduleRef{Namespace: "kubeagents-system", Name: "morning-check"},
		Profile:        "fleet-audit",
		Prompt:         "Check last night's alerts.",
		Delivery:       lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "morning-check"},
		Creator:        &lib.TriggerCreator{Backend: gchatBackend, Subject: requesterSubject(tr.g.ps, gchatBackend, id)},
	}
}

func userScheduleRecord(t *testing.T, tr *triggerRig) *SessionRecord {
	t.Helper()
	rec, err := tr.g.reg.Get(context.Background(), "trigger:schedule/kubeagents-system/morning-check")
	if err != nil || rec == nil {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	return rec
}

func envelopeOf(t *testing.T, m *nats.Msg) lib.Envelope {
	t.Helper()
	var env lib.Envelope
	if err := json.Unmarshal(m.Data, &env); err != nil {
		t.Fatal(err)
	}
	return env
}

// With the mint armed, a user schedule's run goes on the creator's tier's
// intake, binds no trigger, and its grant and authority block carry the
// same run claims: the creator and the schedule, never interactive. The
// run's entry names the creator as requester and the schedule it belongs to.
func TestAUserSchedulesRunGoesAtItsCreatorsTierWithTheRunClaims(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	m := tr.submissions()[0]
	if want := lib.TaskSubmitSubject("fleet-audit", "read", lib.SubmitKindTop, reply.TaskID); m.Subject != want {
		t.Fatalf("published on %s, want %s", m.Subject, want)
	}
	env := envelopeOf(t, m)
	if trig, err := capability.TriggerFromAuthority(env.Authority); err != nil || trig != nil {
		t.Fatalf("authority trigger = %+v, %v; a user schedule's run claims none", trig, err)
	}
	claims, err := capability.RunClaimsFromAuthority(env.Authority)
	if err != nil {
		t.Fatal(err)
	}
	wantReq := capability.Requester{Backend: gchatBackend, Subject: s.Creator.Subject}
	wantRun := capability.ScheduledRun{Origin: lib.ScheduledRunOriginUser, Schedule: "kubeagents-system/morning-check"}
	if claims.Requester == nil || *claims.Requester != wantReq || claims.ScheduledRun == nil || *claims.ScheduledRun != wantRun || claims.Interactive {
		t.Fatalf("authority run claims = %+v", claims)
	}
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		t.Fatalf("authority grant: %v, %v", present, err)
	}
	entry := readCapEntry(t, tr.url, ref)
	if entry.Tier != capability.TierRead || entry.Trigger != nil || entry.Interactive ||
		entry.Requester == nil || *entry.Requester != wantReq || entry.ScheduledRun == nil || *entry.ScheduledRun != wantRun {
		t.Fatalf("grant = %+v", entry)
	}

	rec := userScheduleRecord(t, tr)
	ref0, ok := rec.TaskRefFor(reply.TaskID)
	if !ok {
		t.Fatal("no entry for the run")
	}
	if ref0.Tier != "read" || ref0.ScheduledRun != "kubeagents-system/morning-check" || ref0.Scheduled ||
		ref0.Requester == nil || ref0.Requester.Backend != gchatBackend || ref0.Requester.Subject != s.Creator.Subject {
		t.Fatalf("the run's entry = tier %q scheduledRun %q scheduled %v requester %+v", ref0.Tier, ref0.ScheduledRun, ref0.Scheduled, ref0.Requester)
	}
	if len(rec.TriggerRuns) != 1 || rec.TriggerRuns[0].Trigger != nil || rec.TriggerRuns[0].Tier != "read" {
		t.Fatalf("recorded runs = %+v", rec.TriggerRuns)
	}
}

// With the mint off, every user schedule's run is refused run_claims_off,
// before anything else is checked: a user run never goes without its
// scheduledRun marker. Nothing is minted or published, even for a creator the
// install would accept.
func TestAUserSchedulesRunIsRefusedWhileTheGatewayMintsNoRunClaims(t *testing.T) {
	tr := startUserScheduleRig(t, false, nil)
	for _, creator := range []string{userScheduleCreator, "mallory@example.com"} {
		reply := tr.submit(t, "schedule", goodUserScheduleSubmit(tr, creator))
		if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedRunClaimsOff || reply.TaskID != "" {
			t.Fatalf("creator %s: reply = %+v, want run_claims_off", creator, reply)
		}
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
	// A built-in schedule is untouched by the switch.
	if reply := tr.submit(t, "schedule", goodScheduleSubmit()); reply.Refused != nil {
		t.Fatalf("a built-in schedule with the mint off: %+v", reply.Refused)
	}
}

// A creator the install no longer accepts is refused creator_unauthorized,
// and nothing is minted or published; so is a creator whose tier the
// profile doesn't take, as tier_not_allowed. Neither falls back to the
// unattended tier a built-in schedule takes.
func TestAUserSchedulesRunIsRefusedForItsCreator(t *testing.T) {
	for _, tc := range []struct {
		name    string
		tweak   func(*Config)
		creator string
		profile string
		reason  string
	}{
		{"unlisted creator", nil, "mallory@example.com", "fleet-audit", lib.TriggerRefusedCreatorUnauthorized},
		{"backend disarmed", func(c *Config) { c.GchatRelayURL = "" }, userScheduleCreator, "fleet-audit", lib.TriggerRefusedCreatorUnauthorized},
		{"profile takes unattended only", nil, userScheduleCreator, "nightly", lib.TriggerRefusedTierNotAllowed},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := startUserScheduleRig(t, true, tc.tweak)
			s := goodUserScheduleSubmit(tr, tc.creator)
			s.Profile = tc.profile
			reply := tr.submit(t, "schedule", s)
			if reply.Refused == nil || reply.Refused.Reason != tc.reason || reply.TaskID != "" {
				t.Fatalf("reply = %+v, want %s", reply, tc.reason)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("%d submissions published", n)
			}
		})
	}
}

// A creator whose membership names a tier that isn't an interactive profile
// tier is refused tier_not_allowed: a user schedule never runs unattended.
func TestAUserSchedulesRunNeverTakesTheUnattendedTier(t *testing.T) {
	tr := startUserScheduleRig(t, true, func(c *Config) {
		c.TierMembership = []TierMember{{Backend: gchatBackend, User: userScheduleCreator, Tier: capability.TierUnattended}}
	})
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	s.Profile = "nightly"
	reply := tr.submit(t, "schedule", s)
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed {
		t.Fatalf("reply = %+v, want tier_not_allowed", reply)
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
}

// A user run's pending publish is sent again at the tier and with the run
// claims it was minted with, and the block still equals the grant.
func TestAPendingUserScheduleRunIsPublishedAgainAtItsTierWithItsClaims(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	ctx := context.Background()
	rec := userScheduleRecord(t, tr)
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	again := tr.submit(t, "schedule", s)
	if again.Refused != nil || again.TaskID != first.TaskID {
		t.Fatalf("the pending run's repeat = %+v, want task %s", again, first.TaskID)
	}
	waitFor(t, "the run published again", func() bool { return len(tr.submissions()) == 2 })
	m := tr.submissions()[1]
	if want := lib.TaskSubmitSubject("fleet-audit", "read", lib.SubmitKindTop, first.TaskID); m.Subject != want {
		t.Fatalf("republished on %s, want %s", m.Subject, want)
	}
	env := envelopeOf(t, m)
	claims, err := capability.RunClaimsFromAuthority(env.Authority)
	if err != nil {
		t.Fatal(err)
	}
	ref, _, err := capability.RefFromAuthority(env.Authority)
	if err != nil {
		t.Fatal(err)
	}
	entry := readCapEntry(t, tr.url, ref)
	if claims.Requester == nil || entry.Requester == nil || *claims.Requester != *entry.Requester ||
		claims.ScheduledRun == nil || entry.ScheduledRun == nil || *claims.ScheduledRun != *entry.ScheduledRun || claims.Interactive {
		t.Fatalf("republished claims %+v, grant %+v: they must be equal", claims, entry)
	}
}

// A user run's child copies the run's requester and schedule, carries the
// same claims in its grant and its block, and is never interactive.
func TestAUserSchedulesRunsChildCarriesTheCreatorAndTheSchedule(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	ctx := context.Background()
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	origin := envelopeOf(t, tr.submissions()[0])
	parent := tr.execFor(t, &origin, "fleet-audit")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "cluster", "list this cluster's nodes",
		targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	var childMsg *nats.Msg
	waitFor(t, "the child's submission", func() bool {
		for _, m := range tr.submissions() {
			if _, _, kind, _, ok := lib.ParseSubmitSubject(m.Subject); ok && kind == lib.SubmitKindChild {
				childMsg = m
				return true
			}
		}
		return false
	})
	if p, tier, _, _, _ := lib.ParseSubmitSubject(childMsg.Subject); p != "cluster" || tier != "read" {
		t.Fatalf("child submitted on %s", childMsg.Subject)
	}
	childEnv := envelopeOf(t, childMsg)
	claims, err := capability.RunClaimsFromAuthority(childEnv.Authority)
	if err != nil {
		t.Fatal(err)
	}
	wantReq := capability.Requester{Backend: gchatBackend, Subject: s.Creator.Subject}
	wantRun := capability.ScheduledRun{Origin: lib.ScheduledRunOriginUser, Schedule: "kubeagents-system/morning-check"}
	if claims.Requester == nil || *claims.Requester != wantReq || claims.ScheduledRun == nil || *claims.ScheduledRun != wantRun || claims.Interactive {
		t.Fatalf("the child's authority claims = %+v", claims)
	}
	ref, _, err := capability.RefFromAuthority(childEnv.Authority)
	if err != nil {
		t.Fatal(err)
	}
	entry := readCapEntry(t, tr.url, ref)
	if entry.Trigger != nil || entry.Interactive || entry.Requester == nil || *entry.Requester != wantReq ||
		entry.ScheduledRun == nil || *entry.ScheduledRun != wantRun {
		t.Fatalf("the child's grant = %+v", entry)
	}
	rec := userScheduleRecord(t, tr)
	child, ok := rec.TaskRefFor(childEnv.TaskID)
	if !ok || child.ScheduledRun != wantRun.Schedule || child.Requester == nil || child.Requester.Subject != s.Creator.Subject {
		t.Fatalf("the child's entry = %+v", child)
	}
	if strings.Contains(string(childEnv.Authority), `"interactive"`) {
		t.Fatalf("the child's block names interactive: %s", childEnv.Authority)
	}
	// The block's requester stays the trigger's, so the dispatcher reads the
	// child as below an unattended run (unattendedChainChild) and mints it no
	// repository-read credential, as below a built-in schedule's run.
	if backend, err := capability.RequesterBackendFromAuthority(childEnv.Authority); err != nil || backend != capability.TriggerRequesterBackend {
		t.Fatalf("the child's block requester backend = %q, %v; want %q", backend, err, capability.TriggerRequesterBackend)
	}
}

// runClaimsFor below a user run: the creator and the schedule, never
// interactive, even for a top-level task with no role; nothing when the
// switch is off or the requester or schedule is malformed.
func TestRunClaimsFor_BelowAUserSchedulesRun(t *testing.T) {
	ts := humanRoot()
	ts.ScheduledRun = "kubeagents-system/morning-check"
	got := claimsGateway(true).runClaimsFor(ts)
	if got.Requester == nil || got.ScheduledRun == nil || got.Interactive ||
		got.ScheduledRun.Schedule != ts.ScheduledRun || got.ScheduledRun.Origin != lib.ScheduledRunOriginUser {
		t.Fatalf("claims = %+v", got)
	}
	if got := claimsGateway(false).runClaimsFor(ts); got.Requester != nil || got.ScheduledRun != nil {
		t.Fatalf("switch off: %+v", got)
	}
	bad := ts
	bad.ScheduledRun = "no-slash"
	if got := claimsGateway(true).runClaimsFor(bad); got.Requester != nil || got.ScheduledRun != nil {
		t.Fatalf("malformed schedule: %+v", got)
	}
	bad = ts
	bad.Requester.Backend = consoleBackend
	if got := claimsGateway(true).runClaimsFor(bad); got.Requester != nil || got.ScheduledRun != nil {
		t.Fatalf("console requester: %+v", got)
	}
}

// Each child of a user run's batch copies the run's schedule, as a single
// child does, and carries its claims in its grant.
func TestAUserSchedulesRunsBatchChildrenCarryTheSchedule(t *testing.T) {
	tr := startUserScheduleRig(t, true, func(c *Config) { c.DelegationWidthMax = 10 })
	ctx := context.Background()
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	origin := envelopeOf(t, tr.submissions()[0])
	parent := tr.execFor(t, &origin, "fleet-audit")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	art := delegateBatchArtifact(t,
		lib.DelegateTask{Addressee: "cluster", Text: "a", Parameters: targetParams("p1", "us-east1", "a")},
		lib.DelegateTask{Addressee: "cluster", Text: "b", Parameters: targetParams("p1", "us-east1", "b")})
	if err := parent.PublishArtifact(ctx, art); err != nil {
		t.Fatal(err)
	}
	var kids []TaskRef
	waitFor(t, "both children's entries", func() bool {
		rec, _ := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/morning-check")
		if rec == nil {
			return false
		}
		kids = rec.batchChildren(origin.TaskID)
		return len(kids) == 2
	})
	for _, k := range kids {
		if k.ScheduledRun != "kubeagents-system/morning-check" || k.Scheduled || k.Requester == nil || k.Requester.Subject != s.Creator.Subject {
			t.Fatalf("batch child %d = scheduledRun %q scheduled %v requester %+v", k.BatchIndex, k.ScheduledRun, k.Scheduled, k.Requester)
		}
		if k.Capability == nil {
			t.Fatalf("batch child %d has no grant", k.BatchIndex)
		}
		if e := readCapEntry(t, tr.url, *k.Capability); e.ScheduledRun == nil || e.ScheduledRun.Schedule != k.ScheduledRun || e.Interactive {
			t.Fatalf("batch child %d's grant = %+v", k.BatchIndex, e)
		}
	}
}

// A wake continues its parent's chain, so it copies the parent's schedule
// as it copies the schedule mark.
func TestAWakeBelowAUserScheduleKeepsTheSchedule(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	rec := &SessionRecord{Key: "discord:g1/t-wk-user", ContextID: "ctx-wk-user", Kind: "group"}
	r.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "group", AuthorID: "1001", MessageID: "wku-1", Text: "hello"}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	r.awaitTask(t, session)
	got := waitForRecord(t, r, rec.Key, "the record", func(rec *SessionRecord) bool { return rec.BusSession == session })
	req := TaskRequester{Backend: "discord", Subject: "u1"}
	parent := TaskRef{ID: "task-parent", Requester: &req, ScheduledRun: "kubeagents-system/morning-check"}
	child := TaskRef{ID: "task-child", CorrelationID: "corr-1", Depth: 1}
	ok, why := r.g.startWake(context.Background(), got, child, parent, Authority{}, TaskRef{}, "the child came back", false, r.g.log)
	if !ok {
		t.Fatalf("the wake wasn't started: %s", why)
	}
	var wake TaskRef
	for _, ref := range got.Tasks {
		if ref.Role == taskRoleWake {
			wake = ref
		}
	}
	if wake.ID == "" || wake.ScheduledRun != parent.ScheduledRun {
		t.Fatalf("the wake's entry = %+v, want the parent's schedule", wake)
	}
}

// A pending user run whose recorded tier is not the creator's tier now is
// refused, not published at the tier it was minted at; nor is a pending
// built-in run retried as a user run.
func TestAPendingUserScheduleRunIsRefusedWhenTheTierChanged(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	if first := tr.submit(t, "schedule", s); first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec := userScheduleRecord(t, tr)
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	rec.TriggerRuns[0].Tier = string(capability.TierDeveloperTeam)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	again := tr.submit(t, "schedule", s)
	if again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedTierNotAllowed {
		t.Fatalf("the pending run's repeat = %+v, want tier_not_allowed", again)
	}

	// The same tier with another creator (the schedule re-adopted by someone
	// else between attempts) is refused too.
	rec = userScheduleRecord(t, tr)
	other := TaskRequester{Backend: gchatBackend, Subject: requesterSubject(tr.g.ps, gchatBackend, "bob@example.com")}
	rec.TriggerRuns[0].Tier, rec.TriggerRuns[0].Creator = string(capability.TierRead), &other
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	if again := tr.submit(t, "schedule", s); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedTierNotAllowed {
		t.Fatalf("a pending run minted for another creator = %+v, want tier_not_allowed", again)
	}

	rec = userScheduleRecord(t, tr)
	rec.TriggerRuns[0].Tier, rec.TriggerRuns[0].Creator = "", nil
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	if again := tr.submit(t, "schedule", s); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid {
		t.Fatalf("a built-in pending run retried as a user run = %+v, want invalid", again)
	}
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}

// A pending user run is never published for a built-in submission under the
// same key: the origin the run was minted for must be the submission's.
func TestAPendingUserScheduleRunIsNotRepublishedAsABuiltInRun(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	if first := tr.submit(t, "schedule", s); first.Refused != nil {
		t.Fatalf("refused: %+v", first.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec := userScheduleRecord(t, tr)
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	builtin := s
	builtin.Trigger.Origin, builtin.Trigger.Stream, builtin.Creator = lib.TriggerOriginBuiltin, "morning-check", nil
	if again := tr.submit(t, "schedule", builtin); again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid {
		t.Fatalf("a pending user run retried as a built-in one = %+v, want invalid", again)
	}
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}
}

// A creator off the profile's allowlist is refused as their own delegation
// to that profile would be: the run reaches nothing their turn can't.
func TestAUserSchedulesRunIsRefusedOffTheProfilesAllowlist(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	listed := requesterSubject(tr.g.ps, gchatBackend, "carol@example.com")
	tr.g.targetAllowed = map[string]map[string]map[string]bool{"fleet-audit": {gchatBackend: {listed: true}}}
	reply := tr.submit(t, "schedule", goodUserScheduleSubmit(tr, userScheduleCreator))
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedCreatorUnauthorized {
		t.Fatalf("reply = %+v, want creator_unauthorized", reply)
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
}

// A profile task below a user run that would carry no scheduledRun claim
// (here the mint switched off mid-run) is not started: it would run unmarked.
func TestAUserRunsChildWithoutItsScheduledRunIsNotStarted(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	ctx := context.Background()
	reply := tr.submit(t, "schedule", goodUserScheduleSubmit(tr, userScheduleCreator))
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	origin := envelopeOf(t, tr.submissions()[0])
	parent := tr.execFor(t, &origin, "fleet-audit")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	tr.g.cfg.MintRunClaims = false
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "cluster", "look", targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the refusal on the run's entry", func() bool {
		rec, _ := tr.g.reg.Get(ctx, "trigger:schedule/kubeagents-system/morning-check")
		return rec != nil && rec.delegationEndFor(origin.TaskID) != ""
	})
	for _, m := range tr.submissions() {
		if _, _, kind, _, ok := lib.ParseSubmitSubject(m.Subject); ok && kind == lib.SubmitKindChild {
			t.Fatalf("a child was started on %s", m.Subject)
		}
	}
}

// A user schedule's run is stopped as a built-in one is: its cancel's
// authority carries no trigger and the run claims its grant binds, so it
// matches the grant (#5624).
func TestAUserSchedulesRunIsStoppedWithItsClaims(t *testing.T) {
	tr := startUserScheduleRig(t, true, nil)
	var mu sync.Mutex
	var cancels []*nats.Msg
	if _, err := tr.nc.Subscribe("a2a.tasks.fleet-audit.*.in", func(m *nats.Msg) {
		mu.Lock()
		cancels = append(cancels, m)
		mu.Unlock()
	}); err != nil {
		t.Fatal(err)
	}
	s := goodUserScheduleSubmit(tr, userScheduleCreator)
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	grantEnv := envelopeOf(t, tr.submissions()[0])
	if got := tr.stop(t, s, reply.TaskID); got.Result != lib.TriggerStopStopped {
		t.Fatalf("the user schedule's stop = %+v, want stopped", got)
	}
	waitFor(t, "the cancel", func() bool { mu.Lock(); defer mu.Unlock(); return len(cancels) == 1 })
	mu.Lock()
	cancel := cancels[0]
	mu.Unlock()
	env := envelopeOf(t, cancel)
	if trig, err := capability.TriggerFromAuthority(env.Authority); err != nil || trig != nil {
		t.Fatalf("the cancel's authority claims trigger %+v (%v); the user run's grant binds none", trig, err)
	}
	got, err := capability.RunClaimsFromAuthority(env.Authority)
	if err != nil {
		t.Fatal(err)
	}
	want, err := capability.RunClaimsFromAuthority(grantEnv.Authority)
	if err != nil {
		t.Fatal(err)
	}
	if got.Requester == nil || want.Requester == nil || *got.Requester != *want.Requester ||
		got.ScheduledRun == nil || want.ScheduledRun == nil || *got.ScheduledRun != *want.ScheduledRun || got.Interactive {
		t.Fatalf("the cancel's run claims %+v, the submission's %+v: they must be equal", got, want)
	}
}

// A user schedule's run names its schedule, never its creator, as the trigger
// its report belongs to.
func TestAUserSchedulesRunsTriggerNameIsTheSchedules(t *testing.T) {
	creator := TaskRequester{Backend: gchatBackend, Subject: "hmac:0123456789abcdef0123456789abcdef"}
	if got := scheduledRunTriggerName(TaskRef{Requester: &creator, ScheduledRun: "kubeagents-system/morning-check"}); got != "schedule/morning-check" {
		t.Fatalf("a user run's trigger name = %q, want schedule/morning-check", got)
	}
	builtin := TaskRequester{Backend: triggerRequesterBackend, Subject: "schedule/compliance-audit"}
	if got := scheduledRunTriggerName(TaskRef{Requester: &builtin}); got != "schedule/compliance-audit" {
		t.Fatalf("a built-in run's trigger name = %q", got)
	}
	if got := scheduledRunTriggerName(TaskRef{Requester: &creator}); got != "" {
		t.Fatalf("a person's task with no schedule names trigger %q", got)
	}
}
