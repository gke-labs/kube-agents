package gateway

import (
	"context"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// reusablePodThread is a live session on a pod the spawner vouches for, so
// the next turn reuses it unless something else says not to, stamped with
// stamp (empty: a record from a gateway before #9693, with no stamp).
func (c *credRig) reusablePodThread(t *testing.T, key, pod, stamp string) *SessionRecord {
	t.Helper()
	rec := c.liveSessionRecord(t, key, pod)
	if stamp != "" {
		rec.SessionTier, rec.SessionTierFor = stamp, pod
	}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	c.spawn.mu.Lock()
	c.spawn.reusable = map[string]bool{pod: true}
	c.spawn.mu.Unlock()
	return rec
}

// turnFromTheRig routes a plain turn from the rig's requester (AuthorID 1001)
// and returns the stored record and the pods deleted.
func (c *credRig) turnFromTheRig(t *testing.T, rec *SessionRecord) (*SessionRecord, []string) {
	t.Helper()
	c.g.handleInbound(InboundMessage{Conversation: rec.Key, Kind: "group", AuthorID: "1001", MessageID: "m-" + rec.PodName, Text: "what is running in prod"})
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	if got == nil || got.ActiveTask == nil {
		t.Fatalf("the turn didn't start: %+v", got)
	}
	c.spawn.mu.Lock()
	defer c.spawn.mu.Unlock()
	return got, append([]string(nil), c.spawn.deletes...)
}

func wantFreshPod(t *testing.T, before, got *SessionRecord, deletes []string) {
	t.Helper()
	if got.BusSession == before.BusSession || len(deletes) != 1 || deletes[0] != before.PodName {
		t.Fatalf("want a fresh pod with %s retired; bus %s -> %s, deletes %v", before.PodName, before.BusSession, got.BusSession, deletes)
	}
}

func wantReusedPod(t *testing.T, before, got *SessionRecord, deletes []string) {
	t.Helper()
	if got.BusSession != before.BusSession || len(deletes) != 0 {
		t.Fatalf("want %s reused; bus %s -> %s, deletes %v", before.PodName, before.BusSession, got.BusSession, deletes)
	}
}

func tierSwitchOnWithReuse(cfg *Config) { cfg.TierIdentity, cfg.SessionReuse = true, true }

// A pod stamped with the tier the next turn runs at is reused, as before.
func TestASessionPodIsReusedAtTheTierItWasStampedWith(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-same", "chat-otter-0201", string(capability.TierRead))
	got, deletes := c.turnFromTheRig(t, rec)
	wantReusedPod(t, rec, got, deletes)
}

// An author demoted since the pod's turns ran (from oncall to read): the pod
// holds a higher tier's working state, so the turn starts a fresh pod. Not
// parallel: it loads oncall into the process-wide table, as tierGateway does.
func TestADemotionBetweenTurnsStartsAFreshPod(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}})
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-demoted", "chat-otter-0202", "oncall")
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
}

// An author promoted since: a lower tier's leftovers never run under the
// higher tier either. Not parallel: it loads an interactive tier besides
// read into the process-wide table, as tierGateway does.
func TestAPromotionBetweenTurnsStartsAFreshPod(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}})
	c := startCredRig(t, tierSwitchOnWithReuse)
	c.g.tierMembers = map[TaskRequester]capability.Tier{{Backend: rigRequester.Backend, Subject: rigRequester.Subject}: "oncall"}
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-promoted", "chat-otter-0203", string(capability.TierRead))
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
}

// Upgrade: a record from a gateway before the stamp has none, so the first
// turn with the switch on starts a fresh pod, and stamps it.
func TestAnUnstampedPodStartsFreshOnTheFirstSwitchOnTurn(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-upgrade", "chat-otter-0204", "")
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
	if got.SessionTier != string(capability.TierRead) || got.SessionTierFor != got.BusSession {
		t.Fatalf("the fresh pod's stamp is %q for %q, want %q for %q", got.SessionTier, got.SessionTierFor, capability.TierRead, got.BusSession)
	}
}

// With the switch off, nothing changes: an unstamped pod is reused, and the
// turn writes no stamp.
func TestWithTheSwitchOffAnUnstampedPodIsReused(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.SessionReuse = true })
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-off", "chat-otter-0205", "")
	got, deletes := c.turnFromTheRig(t, rec)
	wantReusedPod(t, rec, got, deletes)
	if got.SessionTier != "" || got.SessionTierFor != "" {
		t.Fatalf("a switch-off turn stamped the pod: %q for %q", got.SessionTier, got.SessionTierFor)
	}
}

// A turn with the switch off clears a stamp an earlier switch-on turn left:
// turns while off run on one shared identity whatever their tier, so the
// pod's state is no longer one tier's, and the next switch-on turn starts
// fresh.
func TestASwitchOffTurnClearsTheStamp(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.SessionReuse = true })
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-cleared", "chat-otter-0206", string(capability.TierRead))
	got, deletes := c.turnFromTheRig(t, rec)
	wantReusedPod(t, rec, got, deletes)
	if got.SessionTier != "" || got.SessionTierFor != "" {
		t.Fatalf("the switch-off turn left the stamp: %q for %q", got.SessionTier, got.SessionTierFor)
	}
}

// A turn that carries no session turn credential (here a member mapped to a
// tier nothing defines) has no tier to match: it
// doesn't run on a pod a credentialed tier's turns stamped, and the fresh
// pod it starts is stamped as uncredentialed, so a credentialed turn won't
// reuse it either.
func TestAnUncredentialedTurnDoesntReuseATierStampedPod(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	c.g.tierMembers = map[TaskRequester]capability.Tier{{Backend: rigRequester.Backend, Subject: rigRequester.Subject}: "ghost"}
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-uncred", "chat-otter-0207", string(capability.TierRead))
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
	if got.SessionTier != sessionTierUncredentialed || got.SessionTierFor != got.BusSession {
		t.Fatalf("the fresh pod's stamp is %q for %q, want %q for %q", got.SessionTier, got.SessionTierFor, sessionTierUncredentialed, got.BusSession)
	}
}

// The reverse: a credentialed turn doesn't reuse a pod an uncredentialed
// turn's state is on.
func TestACredentialedTurnDoesntReuseAnUncredentialedPod(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-uncred-rev", "chat-otter-0208", sessionTierUncredentialed)
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
}

// A wake continues the turn that delegated, at that turn's tier, and
// carries no person of its own: on a fresh incarnation it carries the
// parent incarnation's stamp over, as it does the author set, so the next
// person's turn at that tier reuses the wake's pod.
func TestAWakeOnAFreshPodCarriesTheStampOver(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.liveSessionRecord(t, "discord:g1/t-stamp-wake", "chat-otter-0209")
	rec.SessionTier, rec.SessionTierFor = string(capability.TierRead), rec.BusSession
	c.startWakeOn(t, rec)
	if rec.BusSession == "chat-otter-0209" {
		t.Fatal("the wake reused the pod; this test needs a fresh incarnation")
	}
	if rec.SessionTier != string(capability.TierRead) || rec.SessionTierFor != rec.BusSession {
		t.Fatalf("the wake's pod is stamped %q for %q, want %q for %q", rec.SessionTier, rec.SessionTierFor, capability.TierRead, rec.BusSession)
	}
}

// A stamp names the incarnation it was left on: one left on an earlier
// incarnation (here a pod since replaced without a restamp) doesn't let the
// current pod be reused, even at the same tier.
func TestAStampFromAnEarlierIncarnationDoesntApproveReuse(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-earlier", "chat-otter-0210", "")
	rec.SessionTier, rec.SessionTierFor = string(capability.TierRead), "chat-otter-0199"
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	got, deletes := c.turnFromTheRig(t, rec)
	wantFreshPod(t, rec, got, deletes)
}

// A wake on the live pod leaves its stamp as it was: it continues the turn
// that delegated, at that turn's tier.
func TestAWakeOnTheLivePodLeavesTheStamp(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, tierSwitchOnWithReuse)
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-wake-live", "chat-otter-0211", "oncall")
	c.startWakeOn(t, rec)
	if rec.BusSession != "chat-otter-0211" {
		t.Fatal("the wake didn't reuse the pod; this test needs the live one")
	}
	if rec.SessionTier != "oncall" || rec.SessionTierFor != rec.BusSession {
		t.Fatalf("the wake restamped the pod: %q for %q", rec.SessionTier, rec.SessionTierFor)
	}
}

// With the switch off, a wake clears the stamp as every turn does: its pod
// holds shared-identity state from then on.
func TestAWakeWithTheSwitchOffClearsTheStamp(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.SessionReuse = true })
	rec := c.reusablePodThread(t, "discord:g1/t-stamp-wake-off", "chat-otter-0212", string(capability.TierRead))
	c.startWakeOn(t, rec)
	if rec.SessionTier != "" || rec.SessionTierFor != "" {
		t.Fatalf("the switch-off wake left the stamp: %q for %q", rec.SessionTier, rec.SessionTierFor)
	}
}

// startWakeOn starts a wake for the rig's requester's turn on rec's
// current incarnation.
func (c *credRig) startWakeOn(t *testing.T, rec *SessionRecord) {
	t.Helper()
	requester := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	parent := TaskRef{ID: "task-parent", Requester: &requester, Addressee: rec.BusSession}
	child := TaskRef{ID: "task-child", Requester: &requester}
	authority := Authority{Via: &AuthorityVia{TaskID: child.ID, Session: parent.Addressee}}
	if ok, why := c.g.startWake(context.Background(), rec, child, parent, authority, TaskRef{}, "the child's result", false, c.g.log); !ok {
		t.Fatalf("the wake didn't start: %s", why)
	}
}
