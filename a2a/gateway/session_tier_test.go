package gateway

import (
	"context"
	"fmt"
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
