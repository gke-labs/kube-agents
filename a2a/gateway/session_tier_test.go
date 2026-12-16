package gateway

import (
	"context"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// otherRequester is a second person in the rig's conversations.
var otherRequester = TaskRequester{Backend: rigRequester.Backend, Subject: "test:someone-else"}

// sessionWithPriorAuthor is a live session whose record already holds a
// turn by author, so the thread's authors are author and whoever asks next.
func (c *credRig) sessionWithPriorAuthor(t *testing.T, key, pod string, author TaskRequester) *SessionRecord {
	t.Helper()
	rec := c.liveSessionRecord(t, key, pod)
	rec.Tasks = append(rec.Tasks, TaskRef{ID: "task-earlier", Requester: &author})
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

// With the tier-identity switch on (A2A_TIER_IDENTITY), a session thread runs
// at one tier, as a profile task's does: a turn by someone at a different
// tier from the thread's other authors is refused before it starts, with the
// profile rule's notice, so the pod never holds two tiers' working state.
func TestASessionTurnAtADifferentTierIsRefusedWithTheSwitchOn(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	c.g.tierMembers = map[TaskRequester]capability.Tier{otherRequester: capability.TierUnattended}
	rec := c.sessionWithPriorAuthor(t, "discord:g1/t-tier-mixed", "chat-otter-0101", otherRequester)
	if _, ok := c.g.startTaskWith(context.Background(), rec, humanSessionTurn()); ok {
		t.Fatal("a turn at a different tier from the thread's other author was started")
	}
	waitFor(t, "the tiers-differ notice", postedContaining(c.rig, strings.SplitN(noticeProfileTiersDiffer, " (", 2)[0]))
}

// With the switch off, nothing changes: each turn carries its own author's
// tier and the mixed thread runs, as before.
func TestASessionTurnAtADifferentTierRunsWithTheSwitchOff(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	c.g.tierMembers = map[TaskRequester]capability.Tier{otherRequester: capability.TierUnattended}
	rec := c.sessionWithPriorAuthor(t, "discord:g1/t-tier-off", "chat-otter-0102", otherRequester)
	_, parts := c.submitTurn(t, rec, humanSessionTurn())
	if _, claims := c.verifySession(t, parts, c.pub); claims.Tier != string(capability.TierRead) {
		t.Fatalf("tier %q, want the turn's own author's, %q", claims.Tier, capability.TierRead)
	}
}

// With the switch on and every author at one tier, the turn runs and its
// credential carries that tier: the person's tier, as #9489 has it.
func TestASessionTurnAtTheThreadsTierRunsWithTheSwitchOn(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.sessionWithPriorAuthor(t, "discord:g1/t-tier-same", "chat-otter-0103", otherRequester)
	_, parts := c.submitTurn(t, rec, humanSessionTurn())
	if _, claims := c.verifySession(t, parts, c.pub); claims.Tier != string(capability.TierRead) {
		t.Fatalf("tier %q, want the thread's, %q", claims.Tier, capability.TierRead)
	}
}

// Through routeTurn, the refusal comes before anything about the route
// moves: an open /new prompt stays open and unedited, no task starts, and
// the notice carries the not-started prefix a profile refusal does.
func TestARefusedSessionTurnLeavesTheConversationAsItWas(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	c.g.tierMembers = map[TaskRequester]capability.Tier{otherRequester: capability.TierUnattended}
	rec := c.sessionWithPriorAuthor(t, "discord:g1/t-tier-route", "chat-otter-0104", otherRequester)
	rec.FreshPrompt = &FreshPrompt{Requester: otherRequester, At: time.Now().UTC(), MessageID: "prompt-1"}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	c.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "group", AuthorID: "1001", MessageID: "m-route", Text: "what is running in prod"}
	waitFor(t, "the refusal", postedContaining(c.rig, noticeTurnNotStarted+strings.SplitN(noticeProfileTiersDiffer, " (", 2)[0]))
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	if got == nil || got.ActiveTask != nil || got.FreshPrompt == nil || got.BusSession != rec.BusSession {
		t.Fatalf("the refused turn moved the conversation: %+v", got)
	}
	c.adapter.mu.Lock()
	defer c.adapter.mu.Unlock()
	for _, e := range c.adapter.edits {
		if e.MessageID == "prompt-1" {
			t.Fatalf("the refused turn edited the open /new prompt: %+v", e)
		}
	}
}

// An author list that overflowed, with membership configured, is refused
// rather than guessed at, as a profile task's is.
func TestASessionTurnWithUnknownAuthorsIsRefusedWithTheSwitchOn(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	c.g.tierMembers = map[TaskRequester]capability.Tier{otherRequester: capability.TierRead}
	rec := c.liveSessionRecord(t, "discord:g1/t-tier-unknown", "chat-otter-0105")
	for i := range sessionAuthorCap + 1 {
		a := TaskRequester{Backend: rigRequester.Backend, Subject: fmt.Sprintf("test:author-%d", i)}
		rec.Tasks = append(rec.Tasks, TaskRef{ID: fmt.Sprintf("task-%d", i), Requester: &a})
	}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	if _, ok := c.g.startTaskWith(context.Background(), rec, humanSessionTurn()); ok {
		t.Fatal("a turn whose thread's authors overflowed the list was started")
	}
	waitFor(t, "the unknown-authors notice", postedContaining(c.rig, noticeProfileAuthorsUnknown))
}

// tiersDifferNotice is the start of the refusal a mixed-tier turn gets.
var tiersDifferNotice = noticeTurnNotStarted + strings.SplitN(noticeProfileTiersDiffer, " (", 2)[0]

// mixedTierThread is a live session whose pod has seen only the rig's
// requester (its author set is started), with an earlier turn by someone at
// another tier still on the record and a /new prompt open: a fresh pod would
// be checked for both people, the live pod for the rig's requester alone.
func (c *credRig) mixedTierThread(t *testing.T, key, pod string, mutate func(*SessionRecord)) *SessionRecord {
	t.Helper()
	c.g.tierMembers = map[TaskRequester]capability.Tier{otherRequester: capability.TierUnattended}
	rec := c.sessionWithPriorAuthor(t, key, pod, otherRequester)
	rec.SessionAuthors = []TaskRequester{{Backend: rigRequester.Backend, Subject: rigRequester.Subject}}
	rec.SessionAuthorsFor = pod
	rec.FreshPrompt = &FreshPrompt{Requester: otherRequester, At: time.Now().UTC(), MessageID: "prompt-" + pod}
	if mutate != nil {
		mutate(rec)
	}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

// sendAndWantRefused routes text from the rig's requester on rec, then
// checks the turn was refused with the tiers-differ notice and left the
// conversation as it was: the record as stored before, no pod deleted, and
// the open /new prompt unedited.
func (c *credRig) sendAndWantRefused(t *testing.T, before *SessionRecord, text string) {
	t.Helper()
	c.g.handleInbound(InboundMessage{Conversation: before.Key, Kind: "group", AuthorID: "1001", MessageID: "m-" + before.PodName, Text: text})
	waitFor(t, "the refusal", postedContaining(c.rig, tiersDifferNotice))
	got, _ := c.g.reg.Get(context.Background(), before.Key)
	if got == nil || got.ActiveTask != nil || got.FreshPrompt == nil || got.BusSession != before.BusSession ||
		got.Addressee != before.Addressee || got.SessionRouted != before.SessionRouted || got.PodName != before.PodName {
		t.Fatalf("the refused turn moved the conversation:\n got %+v\nwant %+v", got, before)
	}
	c.spawn.mu.Lock()
	deletes := append([]string(nil), c.spawn.deletes...)
	c.spawn.mu.Unlock()
	if len(deletes) > 0 {
		t.Fatalf("the refused turn deleted pods %v", deletes)
	}
	c.adapter.mu.Lock()
	defer c.adapter.mu.Unlock()
	for _, e := range c.adapter.edits {
		if e.MessageID == before.FreshPrompt.MessageID {
			t.Fatalf("the refused turn edited the open /new prompt: %+v", e)
		}
	}
}

// A turn whose live pod can't take it runs on a fresh pod, which is checked
// for everyone still on the record: the refusal comes before the old pod is
// retired, not after.
func TestASessionTurnBoundForAFreshPodIsRefusedBeforeTheOldPodGoes(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.mixedTierThread(t, "discord:g1/t-tier-fresh", "chat-otter-0106", nil)
	c.sendAndWantRefused(t, rec, "what is running in prod")
}

// The same thread whose live pod can take the turn is checked for the pod's
// own authors, and runs: the earlier incarnation's author isn't held
// against it.
func TestASessionTurnOnTheLivePodIsCheckedForThePodsOwnAuthors(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true; cfg.SessionReuse = true })
	// Stamped as the pod's switch-on turns leave it (#9693), so it may be
	// reused at the asker's tier.
	rec := c.mixedTierThread(t, "discord:g1/t-tier-live", "chat-otter-0107", func(r *SessionRecord) {
		r.SessionTier, r.SessionTierFor = string(capability.TierRead), r.BusSession
	})
	c.spawn.mu.Lock()
	c.spawn.reusable = map[string]bool{rec.PodName: true}
	c.spawn.mu.Unlock()
	c.g.handleInbound(InboundMessage{Conversation: rec.Key, Kind: "group", AuthorID: "1001", MessageID: "m-live", Text: "what is running in prod"})
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	if got == nil || got.ActiveTask == nil || got.BusSession != rec.BusSession {
		t.Fatalf("the turn on the live pod didn't start there: %+v", got)
	}
}

// A one-shot delegate always gets a fresh pod: refused before the cap, the
// old pod and the route move.
func TestADelegateTurnAtADifferentTierIsRefusedBeforeTheRouteMoves(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.mixedTierThread(t, "discord:g1/t-tier-delegate", "chat-otter-0108", nil)
	c.sendAndWantRefused(t, rec, "delegate check what is running in prod")
}

// A record minted before the session route became the default is upgraded
// onto a fresh pod: refused before the upgrade retires anything.
func TestAPreFlipTurnAtADifferentTierIsRefusedBeforeTheUpgrade(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.mixedTierThread(t, "discord:g1/t-tier-preflip", "chat-otter-0109", func(r *SessionRecord) {
		r.SessionRouted, r.Addressee = false, "platform"
	})
	c.sendAndWantRefused(t, rec, "what is running in prod")
}

// "/session <text>" on a fixed-route install starts a session turn: refused
// before the conversation is marked session-routed.
func TestASessionCommandTurnAtADifferentTierIsRefusedBeforeTheRouteMoves(t *testing.T) {
	t.Parallel()
	c := startCredRigTo(t, "platform", func(cfg *Config) { cfg.TierIdentity = true })
	rec := c.mixedTierThread(t, "discord:g1/t-tier-command", "chat-otter-0110", func(r *SessionRecord) {
		r.SessionRouted, r.Addressee = false, "platform"
	})
	c.sendAndWantRefused(t, rec, "/session what is running in prod")
}

// The switch is on only for exactly "true", as the gateway's other A2A_*
// switches are and as the operator renders it (#9489): anything else, unset
// included, is off, so a misspelling fails off, never on.
func TestFromEnvTierIdentityIsOnOnlyForTrue(t *testing.T) {
	for _, tc := range []struct {
		value string
		set   bool
		want  bool
	}{
		{value: "true", set: true, want: true},
		{value: "1", set: true, want: false},
		{value: "TRUE", set: true, want: false},
		{value: "Enabled", set: true, want: false},
		{value: "", set: true, want: false},
		{set: false, want: false},
	} {
		setBaseEnv(t)
		if tc.set {
			t.Setenv("A2A_TIER_IDENTITY", tc.value)
		} else {
			t.Setenv("A2A_TIER_IDENTITY", "")
			if err := os.Unsetenv("A2A_TIER_IDENTITY"); err != nil {
				t.Fatal(err)
			}
		}
		cfg, err := FromEnv()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.TierIdentity != tc.want {
			t.Errorf("A2A_TIER_IDENTITY=%q (set %v): TierIdentity = %v, want %v", tc.value, tc.set, cfg.TierIdentity, tc.want)
		}
	}
}
