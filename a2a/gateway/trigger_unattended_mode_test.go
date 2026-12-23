package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// loadModeTiers loads nightly at the unattended mode and oncall at the
// interactive mode for one test, as an install's Tier resources would
// (#9769). weekly is left out: a tier the table doesn't hold. The table is
// the process's, so these tests don't run in parallel.
func loadModeTiers(t *testing.T) {
	t.Helper()
	t.Cleanup(func() { capability.LoadTiers(nil) })
	if skipped := capability.LoadTiers([]capability.TierDefinition{{Name: "nightly", Mode: capability.TierModeUnattended}, {Name: "oncall", Mode: capability.TierModeInteractive}}); len(skipped) != 0 {
		t.Fatalf("skipped %v", skipped)
	}
}

// clusterSchedule is the rig's schedule run on the cluster profile, at the
// prod target.
func clusterSchedule() lib.TriggerSubmit {
	s := goodScheduleSubmit()
	s.Profile, s.Parameters = "cluster", targetParams("p1", "us-east1", "prod")
	return s
}

// A profile whose unattended-mode tier is a Tier resource takes its own
// built-in run at that tier (#9769): the submission is on that tier's
// subject, the grant binds the trigger at it, and the run's record keeps it
// so a retry publishes the run at the tier its grant names. A built-in run
// at the built-in tier records no tier, as before.
func TestABuiltinRunGoesAtTheProfilesUnattendedModeTier(t *testing.T) {
	for _, tc := range []struct {
		name, tier, recorded string
	}{
		{name: "a Tier resource of the unattended mode", tier: "nightly", recorded: "nightly"},
		{name: "the built-in unattended tier", tier: "unattended", recorded: ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			tr.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", tc.tier}, Parameters: clusterParams})
			s := clusterSchedule()
			origin := scheduledOrigin(t, tr, s)
			if profile, tier, kind, _, ok := lib.ParseSubmitSubject(tr.submissions()[0].Subject); !ok || profile != "cluster" || tier != tc.tier || kind != lib.SubmitKindTop {
				t.Fatalf("the run was submitted on %s, want cluster's top-level subject at %s", tr.submissions()[0].Subject, tc.tier)
			}
			ref, present, err := capability.RefFromAuthority(origin.Authority)
			if err != nil || !present {
				t.Fatalf("the run pins no grant: %v", err)
			}
			if entry := readCapEntry(t, tr.url, ref); string(entry.Tier) != tc.tier || entry.Trigger == nil {
				t.Fatalf("the run's grant = %+v, want the trigger bound at %s", entry, tc.tier)
			}
			rec, err := tr.g.reg.Get(context.Background(), triggerConversationKey(lib.TriggerSourceSchedule, s.Schedule))
			if err != nil || rec == nil {
				t.Fatalf("the run's record: %v", err)
			}
			run := rec.triggerRun(s.IdempotencyKey)
			if run == nil || run.Tier != tc.recorded {
				t.Fatalf("the recorded run = %+v, want tier %q", run, tc.recorded)
			}
		})
	}
}

// A pin caps its cluster by tier name for a run there (#9769): a task runs
// with its tier's identity, so a pin that lists the built-in unattended tier
// doesn't admit a run at a Tier resource of the same mode, and one that lists
// that Tier resource does.
func TestAPinnedClusterTakesARunAtAnUnattendedModeTierResourceByName(t *testing.T) {
	prodTarget := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	for _, tc := range []struct {
		name  string
		tiers []string
		ok    bool
	}{
		{name: "a pin listing the Tier resource", tiers: []string{"read", "nightly"}, ok: true},
		{name: "a pin listing the built-in tier alone", tiers: []string{"read", "unattended"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			tr.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "nightly"}, Parameters: clusterParams})
			tr.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Tiers: tc.tiers, ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
			reply := tr.submit(t, "schedule", clusterSchedule())
			if tc.ok {
				if reply.Refused != nil {
					t.Fatalf("refused: %+v", reply.Refused)
				}
				return
			}
			want := fmt.Sprintf(noticePinnedTier, prodTarget, "prod-east", "nightly")
			if reply.Refused == nil || !strings.Contains(reply.Refused.Detail, want) {
				t.Fatalf("reply = %+v, want a refusal naming %q", reply, want)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("%d submissions, want none", n)
			}
		})
	}
}

// A built-in run is refused, and nothing submitted, when its profile lists no
// tier of the unattended mode: one that lists only an interactive Tier
// resource beside read, or a tier the table doesn't hold.
func TestABuiltinRunNeedsAnUnattendedModeTier(t *testing.T) {
	for _, tc := range []struct {
		name   string
		card   *lib.AgentCard
		submit lib.TriggerSubmit
		want   string
	}{
		{name: "an interactive Tier resource",
			card:   &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "oncall"}, Parameters: clusterParams},
			submit: clusterSchedule(), want: "does not allow the unattended tier"},
		{name: "a tier the table doesn't hold",
			card:   &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "weekly"}, Parameters: clusterParams},
			submit: clusterSchedule(), want: "does not allow the unattended tier"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			tr.g.profiles.put(tc.card.Name, tc.card)
			reply := tr.submit(t, "schedule", tc.submit)
			if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(reply.Refused.Detail, tc.want) {
				t.Fatalf("reply = %+v, want %s naming %q", reply, lib.TriggerRefusedTierNotAllowed, tc.want)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("%d submissions, want none", n)
			}
		})
	}
}

// A built-in run at a Tier resource of the unattended mode may name no
// cluster: the dispatcher mints its report credential at that tier's mode,
// as it does at the built-in tier. It is submitted at that tier, and its
// grant binds the trigger there.
func TestABuiltinRunWithNoClusterGoesAtAnUnattendedModeTierResource(t *testing.T) {
	loadModeTiers(t)
	tr := startTriggerRig(t, nil)
	tr.g.profiles.put("fleet-audit", &lib.AgentCard{Name: "fleet-audit", Tiers: []string{"nightly"}, Delegates: true})
	s := goodScheduleSubmit()
	origin := scheduledOrigin(t, tr, s)
	if profile, tier, kind, _, ok := lib.ParseSubmitSubject(tr.submissions()[0].Subject); !ok || profile != "fleet-audit" || tier != "nightly" || kind != lib.SubmitKindTop {
		t.Fatalf("the run was submitted on %s, want fleet-audit's top-level subject at nightly", tr.submissions()[0].Subject)
	}
	ref, present, err := capability.RefFromAuthority(origin.Authority)
	if err != nil || !present {
		t.Fatalf("the run pins no grant: %v", err)
	}
	if entry := readCapEntry(t, tr.url, ref); string(entry.Tier) != "nightly" || entry.Trigger == nil {
		t.Fatalf("the run's grant = %+v, want the trigger bound at nightly", entry)
	}
}

// A script run is the exception: the worker re-verifies its credential with
// no tier table, so a script run at a Tier resource of the unattended mode
// that names no cluster is still refused, and nothing is submitted. At the
// built-in tier it goes as before.
func TestAScriptRunWithNoClusterAtAnUnattendedModeTierResourceIsRefused(t *testing.T) {
	for _, tc := range []struct {
		tier   string
		refuse bool
	}{{tier: "nightly", refuse: true}, {tier: "unattended", refuse: false}} {
		t.Run(tc.tier, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			tr.g.profiles.put("fleet-audit", &lib.AgentCard{Name: "fleet-audit", Tiers: []string{tc.tier}, Delegates: true, Scripts: []string{"compliance-audit"}})
			s := goodScheduleSubmit()
			s.Trigger.Script = "compliance-audit"
			reply := tr.submit(t, "schedule", s)
			if !tc.refuse {
				if reply.Refused != nil {
					t.Fatalf("reply = %+v, want the script run started at the built-in tier", reply)
				}
				return
			}
			if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(reply.Refused.Detail, "script run at tier nightly must name a cluster") {
				t.Fatalf("reply = %+v, want the script run refused for naming no cluster", reply)
			}
			if n := len(tr.submissions()); n != 0 {
				t.Fatalf("%d submissions, want none", n)
			}
		})
	}
}

// delegateFromScheduledParent has parent, a running scheduled task, ask for
// one child, and returns the child's submission, or the parent's delegation
// end on the record under key when nothing was minted.
func delegateFromScheduledParent(t *testing.T, tr *triggerRig, key string, origin lib.Envelope, parent *lib.TaskExecution, body map[string]any) (*nats.Msg, string) {
	t.Helper()
	ctx := context.Background()
	if err := parent.PublishArtifact(ctx, rawDelegateArtifact(t, body)); err != nil {
		t.Fatal(err)
	}
	var child *nats.Msg
	var end string
	waitFor(t, "a child or the refusal", func() bool {
		for _, m := range tr.submissions() {
			if _, _, kind, _, ok := lib.ParseSubmitSubject(m.Subject); ok && kind == lib.SubmitKindChild {
				child = m
				return true
			}
		}
		if rec, _ := tr.g.reg.Get(ctx, key); rec != nil {
			end = rec.delegationEndFor(origin.TaskID)
		}
		return end != ""
	})
	return child, end
}

// A child below a scheduled run goes to a profile whose card lists a tier of
// the unattended mode by its mode, whatever the tier is called (#9769), and a
// profile pinned to the child's target is held to the same mode. An
// interactive Tier resource, or a tier the table doesn't hold, takes no
// scheduled work, on the target or on a pin.
func TestAScheduledChildsTargetIsHeldToTheUnattendedModeByMode(t *testing.T) {
	prod := targetParams("p1", "us-east1", "prod")
	prodTarget := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	pin := func(tiers ...string) *lib.AgentCard {
		return &lib.AgentCard{Name: "prod-east", Tiers: tiers, ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}}
	}
	for _, tc := range []struct {
		name        string
		cards       []*lib.AgentCard
		body        map[string]any
		wantProfile string
		notice      string
	}{
		{name: "a Tier resource of the unattended mode",
			cards:       []*lib.AgentCard{{Name: "mode", Tiers: []string{"read", "nightly"}}},
			body:        map[string]any{"addressee": "mode", "text": "look"},
			wantProfile: "mode"},
		{name: "an interactive Tier resource",
			cards:  []*lib.AgentCard{{Name: "mode", Tiers: []string{"read", "oncall"}}},
			body:   map[string]any{"addressee": "mode", "text": "look"},
			notice: fmt.Sprintf(noticeUnattendedChild, "mode")},
		{name: "a tier the table doesn't hold",
			cards:  []*lib.AgentCard{{Name: "mode", Tiers: []string{"read", "weekly"}}},
			body:   map[string]any{"addressee": "mode", "text": "look"},
			notice: fmt.Sprintf(noticeUnattendedChild, "mode")},
		{name: "a pin listing a Tier resource of the unattended mode",
			cards:       []*lib.AgentCard{pin("read", "nightly")},
			body:        map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			wantProfile: "cluster"},
		{name: "a pin listing an interactive Tier resource",
			cards:  []*lib.AgentCard{pin("read", "oncall")},
			body:   map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			notice: fmt.Sprintf(noticePinnedTier, prodTarget, "prod-east", capability.TierUnattended)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			for _, c := range tc.cards {
				tr.g.profiles.put(c.Name, c)
			}
			origin, parent := startScheduledParent(t, tr)
			key := "trigger:schedule/kubeagents-system/compliance-audit"
			child, end := delegateFromScheduledParent(t, tr, key, origin, parent, tc.body)
			if tc.notice != "" {
				want := "reason: " + reasonDelegationRefused + " - " + noticeDelegationRefusedFor + tc.notice
				if child != nil || end != want {
					t.Fatalf("child %v, end %q; want no child and %q", child, end, want)
				}
				return
			}
			if child == nil {
				t.Fatalf("no child; the delegation ended %q", end)
			}
			if profile, tier, _, _, _ := lib.ParseSubmitSubject(child.Subject); profile != tc.wantProfile || tier != string(capability.TierRead) {
				t.Fatalf("child submitted on %s, want a read child of %s", child.Subject, tc.wantProfile)
			}
		})
	}
}

// The landing hazard of #9769: once a built-in run goes at a Tier resource
// of the unattended mode, the run is a scheduled run by that tier's mode, not
// its name. Its child is minted at read and marked scheduled, and goes only
// to a profile that takes scheduled work. If the run's tier moved to the
// Tier resource's name while belowSchedule or the read downgrade still read
// the built-in name, this child would go to readonly unmarked, at the run's
// tier: the schedule rules skipped.
func TestARunAtAnUnattendedModeTierResourceIsHeldToTheScheduleRules(t *testing.T) {
	prod := targetParams("p1", "us-east1", "prod")
	for _, tc := range []struct {
		name, addressee string
		wantChild       bool
	}{
		{name: "a profile that takes no scheduled work is refused", addressee: "readonly"},
		{name: "a profile that takes scheduled work gets a read child, marked", addressee: "mode", wantChild: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			tr.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "nightly"}, Parameters: clusterParams, Delegates: true})
			// Both take the parent's target: a child stays on its parent's scope.
			tr.g.profiles.put("mode", &lib.AgentCard{Name: "mode", Tiers: []string{"read", "nightly"}, Parameters: clusterParams})
			tr.g.profiles.put("readonly", &lib.AgentCard{Name: "readonly", Tiers: []string{"read"}, Parameters: clusterParams})
			s := clusterSchedule()
			origin := scheduledOrigin(t, tr, s)
			if _, tier, _, _, _ := lib.ParseSubmitSubject(tr.submissions()[0].Subject); tier != "nightly" {
				t.Fatalf("the run went at %q, want nightly", tier)
			}
			parent := tr.execFor(t, &origin, "cluster")
			if err := parent.PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
				t.Fatal(err)
			}
			key := triggerConversationKey(lib.TriggerSourceSchedule, s.Schedule)
			child, end := delegateFromScheduledParent(t, tr, key, origin, parent, map[string]any{"addressee": tc.addressee, "text": "look", "parameters": prod})
			if !tc.wantChild {
				want := "reason: " + reasonDelegationRefused + " - " + noticeDelegationRefusedFor + fmt.Sprintf(noticeUnattendedChild, tc.addressee)
				if child != nil || end != want {
					t.Fatalf("child %v, end %q; want no child and %q", child, end, want)
				}
				return
			}
			if child == nil {
				t.Fatalf("no child; the delegation ended %q", end)
			}
			if _, tier, _, _, _ := lib.ParseSubmitSubject(child.Subject); tier != string(capability.TierRead) {
				t.Fatalf("the child went at %q, want read", tier)
			}
			var env lib.Envelope
			if err := json.Unmarshal(child.Data, &env); err != nil {
				t.Fatal(err)
			}
			rec, _ := tr.g.reg.Get(context.Background(), key)
			if ref, ok := rec.TaskRefFor(env.TaskID); !ok || ref.Tier != string(capability.TierRead) || !ref.Scheduled {
				t.Fatalf("the child's entry = %+v, want read and marked scheduled", ref)
			}
		})
	}
}

// belowSchedule reads a task's tier by its mode: a profile task at a tier of
// the unattended mode, built in or a Tier resource, is a scheduled run, and
// so is one at a tier the table doesn't hold, held to the schedule rules
// rather than let past them. A profile task at an interactive tier isn't,
// nor a task with no tier (platform or a session), unless marked.
func TestBelowScheduleReadsTheTiersMode(t *testing.T) {
	loadModeTiers(t)
	for _, tc := range []struct {
		ref  TaskRef
		want bool
	}{
		{TaskRef{Tier: "unattended"}, true},
		{TaskRef{Tier: "nightly"}, true},
		{TaskRef{Tier: "weekly"}, true},
		{TaskRef{Tier: "read"}, false},
		{TaskRef{Tier: "oncall"}, false},
		{TaskRef{}, false},
		{TaskRef{Tier: "read", Scheduled: true}, true},
		// A built-in trigger's run stays a scheduled run whatever becomes of
		// its tier's Tier resource: one deleted and made again interactive
		// under the same name doesn't let its children past the rules.
		{TaskRef{Tier: "oncall", TriggerOrigin: lib.TriggerOriginBuiltin}, true},
		{TaskRef{Tier: "oncall", TriggerOrigin: lib.TriggerOriginUser}, false},
	} {
		if got := tc.ref.belowSchedule(); got != tc.want {
			t.Errorf("belowSchedule(tier %q, scheduled %v, origin %q) = %v, want %v", tc.ref.Tier, tc.ref.Scheduled, tc.ref.TriggerOrigin, got, tc.want)
		}
	}
}

// A built-in run whose publish failed is published again only at the
// unattended-mode tier its grant was minted at (#9769), an empty record being
// the built-in tier. The retry's checks run at the card's tier now, so when
// the profile's tier changed in between, the run is refused rather than sent
// at a tier those checks never saw.
func TestAPendingBuiltinRunIsHeldToTheTierItWasMintedAt(t *testing.T) {
	for _, tc := range []struct {
		name, before, after string
		ok                  bool
	}{
		{name: "unchanged, at a Tier resource", before: "nightly", after: "nightly", ok: true},
		{name: "a Tier resource, then the built-in tier", before: "nightly", after: "unattended"},
		{name: "the built-in tier, then a Tier resource", before: "unattended", after: "nightly"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr, s := clusterProfileRig(t)
			card := func(tier string) *lib.AgentCard {
				return &lib.AgentCard{Name: "fleet-cluster", Tiers: []string{"read", tier}, Delegates: true,
					Parameters: []lib.ProfileParameter{{Name: "project"}, {Name: "location"}, {Name: "cluster"}}}
			}
			tr.g.profiles.put("fleet-cluster", card(tc.before))
			first := submitThenPending(t, tr, s, nil)
			tr.g.profiles.put("fleet-cluster", card(tc.after))
			again := tr.submit(t, "schedule", s)
			if tc.ok {
				if again.Refused != nil || again.TaskID != first.TaskID {
					t.Fatalf("the retry = %+v, want task %s published again", again, first.TaskID)
				}
				return
			}
			if again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedTierNotAllowed || !strings.Contains(again.Refused.Detail, "unattended-mode tier changed") {
				t.Fatalf("the retry = %+v, want it refused %s", again, lib.TriggerRefusedTierNotAllowed)
			}
			if n := len(tr.submissions()); n != 1 {
				t.Fatalf("%d submissions, want the first alone", n)
			}
		})
	}
}

// A built-in run's child is minted at read whatever becomes of the run's
// Tier resource (#9769): a Tier deleted and made again at the interactive
// mode under the same name, while the run is in flight, leaves the run below
// a schedule by its recorded origin, so its child still runs at read rather
// than at the run's own tier.
func TestABuiltinRunsChildStaysAtReadWhenItsTierTurnsInteractive(t *testing.T) {
	loadModeTiers(t)
	tr := startTriggerRig(t, nil)
	tr.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Tiers: []string{"read", "nightly"}, Parameters: clusterParams, Delegates: true})
	tr.g.profiles.put("kids", &lib.AgentCard{Name: "kids", Tiers: []string{"read", "nightly", "unattended"}, Parameters: clusterParams})
	s := clusterSchedule()
	origin := scheduledOrigin(t, tr, s)
	parent := tr.execFor(t, &origin, "cluster")
	if err := parent.PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if skipped := capability.LoadTiers([]capability.TierDefinition{{Name: "nightly", Mode: capability.TierModeInteractive}, {Name: "oncall", Mode: capability.TierModeInteractive}}); len(skipped) != 0 {
		t.Fatalf("skipped %v", skipped)
	}
	key := triggerConversationKey(lib.TriggerSourceSchedule, s.Schedule)
	child, end := delegateFromScheduledParent(t, tr, key, origin, parent, map[string]any{"addressee": "kids", "text": "look", "parameters": targetParams("p1", "us-east1", "prod")})
	if child == nil {
		t.Fatalf("no child; the delegation ended %q", end)
	}
	if profile, tier, _, _, _ := lib.ParseSubmitSubject(child.Subject); profile != "kids" || tier != string(capability.TierRead) {
		t.Fatalf("child submitted on %s, want a read child of kids", child.Subject)
	}
}
