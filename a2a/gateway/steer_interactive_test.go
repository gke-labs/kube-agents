package gateway

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// startSteerClaimsRig is a profile rig with the run-claims mint armed and
// the gateway's log kept, so a person's own profile turn carries the
// interactive claim and a test can read a refusal's audit line.
func startSteerClaimsRig(t *testing.T) *rig {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	logs := &lockedBuffer{}
	r := startRigWithLogger(t, func(c *Config) {
		c.ScopeFile, c.Namespace, c.MintRunClaims = scope, "kubeagents-system", true
	}, slog.New(slog.NewTextHandler(io.MultiWriter(os.Stderr, logs), nil)))
	r.logs = logs
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	return r
}

// startInteractiveTask opens a profile turn by 1001 on conv and waits for its
// entry to record the interactive claim.
func startInteractiveTask(t *testing.T, r *rig, conv string) string {
	t.Helper()
	turn := profileTurn(conv, "cluster", targetParams("p1", "us-east1", "prod"))
	turn.Kind = "group"
	r.adapter.inbox <- turn
	var taskID string
	waitForRecord(t, r, conv, "the interactive entry", func(rec *SessionRecord) bool {
		if rec.ActiveTask == nil {
			return false
		}
		ref, ok := rec.TaskRefFor(rec.ActiveTask.TaskID)
		taskID = rec.ActiveTask.TaskID
		return ok && ref.Interactive
	})
	return taskID
}

// A steer from another person, at the same tier, into a task whose grant
// carries the interactive claim is refused: their text would otherwise ride
// the requester's own-turn grant. The author isn't recorded, the
// conversation is told, and an audit line names the rule.
func TestASteerFromAnotherPersonIntoAnInteractiveTaskIsRefused(t *testing.T) {
	r := startSteerClaimsRig(t)
	conv := "discord:steer-int/1"
	taskID := startInteractiveTask(t, r, conv)

	since := lastUserMessage(t, r, conv)
	steerAs(r, conv, "st-1", "1002", "and make it a daily schedule")
	waitFor(t, "the refusal", postedContaining(r, noticeSteerNotRequester))
	waitFor(t, "the audit line", loggedContaining(r, "steer refused", "rule="+ruleSteerNotRequester, taskID))
	if got := steerAuthorsAfterTurn(t, r, conv, taskID, since); len(got) != 0 {
		t.Fatalf("a refused steer recorded its author: %+v", got)
	}
}

// The requester's own steer into their interactive task still goes through.
func TestTheRequestersOwnSteerIntoAnInteractiveTaskGoes(t *testing.T) {
	r := startSteerClaimsRig(t)
	conv := "discord:steer-int/2"
	taskID := startInteractiveTask(t, r, conv)

	steerAs(r, conv, "st-1", "1001", "only the prod namespace")
	rec, _ := r.g.reg.Get(context.Background(), conv)
	waitFor(t, "the steer on the task's input", func() bool {
		for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject(rec.Addressee, taskID)) {
			if e.env.Kind == lib.KindMessage {
				return true
			}
		}
		return false
	})
	if loggedContaining(r, "steer refused")() {
		t.Fatal("the requester's own steer was refused")
	}
}

// A task below an interactive turn is held to the same rule: its own grant
// lacks the claim, but what it reports goes back to the turn that holds it,
// so only that turn's requester may steer it. A chain whose root carries no
// claim is unaffected.
func TestASteerIntoATaskBelowAnInteractiveTurnIsTheRootRequestersAlone(t *testing.T) {
	alice := TaskRequester{Backend: discordBackend, Subject: "hmac:aa"}
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "root", RootTaskID: "root", Requester: &alice, Interactive: true},
		{ID: "child", RootTaskID: "root", Role: taskRoleChild, Requester: &alice},
		{ID: "plain-root", RootTaskID: "plain-root", Requester: &alice},
		{ID: "plain-child", RootTaskID: "plain-root", Role: taskRoleChild, Requester: &alice},
	}}
	for _, tc := range []struct {
		task      string
		wantOwned bool
	}{{"root", true}, {"child", true}, {"plain-root", false}, {"plain-child", false}} {
		owner, owned := interactiveOwner(rec, tc.task)
		if owned != tc.wantOwned {
			t.Errorf("%s: owned = %v, want %v", tc.task, owned, tc.wantOwned)
		}
		if owned && (owner == nil || *owner != alice) {
			t.Errorf("%s: owner %+v, want the root's requester", tc.task, owner)
		}
	}
}

// A task minted below an interactive turn carries that turn's requester as
// its steer owner, so the rule holds once the turn's own entry has left the
// history; its grant still carries no interactive claim.
func TestAChildOfAnInteractiveTurnCarriesItsOwner(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, true)
	ctx := context.Background()
	conv := "discord:steer-int/owner"
	r.adapter.inbox <- profileTurn(conv, "chat", nil)
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "look at prod", nil)); err != nil {
		t.Fatal(err)
	}
	child := submissionOn(t, r, "prod-east")
	want := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	waitForRecord(t, r, conv, "the child's owner", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(child.TaskID)
		return ok && !ref.Interactive && ref.InteractiveBelow && ref.InteractiveOwner != nil && *ref.InteractiveOwner == want
	})
	// With the turn's entry gone from the history, the child is still owned.
	rec, _ := r.g.reg.Get(ctx, conv)
	trimmed := &SessionRecord{}
	for _, ref := range rec.Tasks {
		if ref.ID != origin.TaskID {
			trimmed.Tasks = append(trimmed.Tasks, ref)
		}
	}
	if owner, owned := interactiveOwner(trimmed, child.TaskID); !owned || owner == nil || *owner != want {
		t.Fatalf("with the root trimmed: owner %+v owned %v, want the turn's requester", owner, owned)
	}
}

// With the mint off, nothing carries the claim or an owner, and another
// person's steer at the same tier goes through as before.
func TestWithTheMintOffAnotherPersonsSteerGoesAsBefore(t *testing.T) {
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	logs := &lockedBuffer{}
	r := startRigWithLogger(t, func(c *Config) { c.ScopeFile, c.Namespace = scope, "kubeagents-system" },
		slog.New(slog.NewTextHandler(io.MultiWriter(os.Stderr, logs), nil)))
	r.logs = logs
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	conv := "discord:steer-int/off"
	turn := profileTurn(conv, "cluster", targetParams("p1", "us-east1", "prod"))
	turn.Kind = "group"
	r.adapter.inbox <- turn
	var taskID string
	waitForRecord(t, r, conv, "the active entry", func(rec *SessionRecord) bool {
		if rec.ActiveTask == nil {
			return false
		}
		taskID = rec.ActiveTask.TaskID
		ref, ok := rec.TaskRefFor(taskID)
		return ok && !ref.Interactive && ref.InteractiveOwner == nil
	})
	steerAs(r, conv, "st-1", "1002", "include costs")
	waitFor(t, "the steer recorded", func() bool { return len(steerAuthors(t, r, conv, taskID)) == 1 })
	if loggedContaining(r, "steer refused")() {
		t.Fatal("a steer was refused with the mint off")
	}
}

// Past AskTTL the ask bound clears the owner copied below an interactive
// turn, as it clears the turn's own requester, and the mark stays: the child
// then refuses every steer, as its turn's entry does, even with that entry
// gone from the history.
func TestTheAskBoundClearsTheInteractiveOwnerAndKeepsTheMark(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	r.g.cfg.AskTTL = time.Hour
	start := time.Now().UTC().Truncate(time.Second)
	alice := TaskRequester{Backend: discordBackend, Subject: "hmac:aa"}
	conv := "discord:steer-int/bound"
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-int-bound", Kind: "group", LastActivity: start,
		Tasks: []TaskRef{
			{ID: "child", RootTaskID: "root", Role: taskRoleChild, Requester: &alice, StartedAt: start,
				InteractiveBelow: true, InteractiveOwner: &alice},
		},
	}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.g.boundAskCopyAt(ctx, rec, start.Add(time.Hour))
	got, _ := r.g.reg.Get(ctx, conv)
	child, _ := got.TaskRefFor("child")
	if child.InteractiveOwner != nil || !child.InteractiveBelow {
		t.Fatalf("after the bound: owner %+v below %v, want the owner cleared and the mark kept", child.InteractiveOwner, child.InteractiveBelow)
	}
	if owner, owned := interactiveOwner(got, "child"); !owned || owner != nil {
		t.Fatalf("after the bound: owner %+v owned %v, want owned with no owner (every steer refused)", owner, owned)
	}
}

// Past AskTTL the ask bound clears the requester's copy on an interactive
// turn, and then even the requester's own steer is refused, with a notice
// that says the task no longer takes input rather than naming someone else.
func TestPastTheAskBoundTheRequestersOwnSteerIsRefusedAsTooLate(t *testing.T) {
	r := startSteerClaimsRig(t)
	ctx := context.Background()
	r.g.cfg.AskTTL = time.Hour
	conv := "discord:steer-int/late"
	taskID := startInteractiveTask(t, r, conv)
	rec, _ := r.g.reg.Get(ctx, conv)
	r.g.boundAskCopyAt(ctx, rec, time.Now().Add(2*time.Hour))
	waitForRecord(t, r, conv, "the requester cleared", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(taskID)
		return ok && ref.Interactive && ref.Requester == nil
	})

	steerAs(r, conv, "st-1", "1001", "one more thing")
	waitFor(t, "the refusal", postedContaining(r, noticeSteerOwnerCleared))
	waitFor(t, "the audit line", loggedContaining(r, "steer refused", "rule="+ruleSteerNotRequester, taskID))
	if postedContaining(r, noticeSteerNotRequester)() {
		t.Fatal("the requester was told someone else asked for the task")
	}
}
