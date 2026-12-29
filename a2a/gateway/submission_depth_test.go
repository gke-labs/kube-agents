package gateway

import (
	"context"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A child submission's depth (#9355) is the gateway's own record of the
// chain, never a value handed in: the dispatcher lets a grandchild take the
// last shared slot a child may not, so a task that could claim depth 2 could
// take it. A scheduled run's child carries 1 and its grandchild 2, whatever
// depth the block the gateway was handed names; the run itself, a top-level
// task, carries none.
func TestASubmissionsDepthIsTheGatewaysRecordNeverTheBlocks(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	if strings.Contains(string(origin.Authority), `"depth"`) {
		t.Fatalf("a top-level run's block names a depth: %s", origin.Authority)
	}
	children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
		delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod")), 1)
	if len(children) != 1 {
		t.Fatalf("the child: %v", children)
	}
	if got := capability.DepthFromAuthority(children[0].env.Authority); got != 1 || !strings.Contains(string(children[0].env.Authority), `"depth":1`) {
		t.Fatalf("the run's child carries depth %d (%s), want 1 on the block", got, children[0].env.Authority)
	}
	childID := children[0].env.TaskID
	ctx := context.Background()
	l := tr.g.lockSession(scriptRunKey)
	l.Lock()
	defer l.Unlock()
	rec, err := tr.g.reg.Get(ctx, scriptRunKey)
	if err != nil || rec == nil {
		t.Fatalf("the run's record: %v", err)
	}
	child, ok := rec.TaskRefFor(childID)
	if !ok || child.Depth != 1 {
		t.Fatalf("the child's entry = %+v, want depth 1", child)
	}
	route, no := tr.g.delegateEntryCheck(rec, child, true, lib.DelegateTask{Addressee: "cluster", Text: "look", Parameters: targetParams("p1", "us-east1", "prod")}, true)
	if no != nil || route == nil {
		t.Fatalf("the grandchild's route: %+v, refusal %+v", route, no)
	}
	for _, forged := range []int{0, 1, 5} {
		authority, err := AuthorityFromAttribution(child.Attribution)
		if err != nil {
			t.Fatal(err)
		}
		authority.Via = &AuthorityVia{TaskID: childID, Session: child.Addressee, ProfileChain: child.ProfileChain, Scope: child.Scope}
		authority.Depth = forged
		grandchildID, ok := tr.g.startTaskWith(ctx, rec, taskStart{Text: "look", Requester: *child.Requester, Authority: authority,
			CorrelationID: child.CorrelationID, Role: taskRoleChild, ParentTaskID: childID, Depth: child.Depth + 1, Route: route,
			ProfileChain: childProfileChain(child, true), Scheduled: true, RootTaskID: child.rootID(), Addressee: route.Profile, KeepActive: true})
		if !ok {
			t.Fatalf("handed depth %d: the grandchild wasn't started", forged)
		}
		env := submissionFor(t, tr.rig, "cluster", grandchildID)
		if got := capability.DepthFromAuthority(env.Authority); got != 2 {
			t.Fatalf("handed depth %d: the grandchild carries %d (%s), want the record's 2", forged, got, env.Authority)
		}
	}
}

// A task can't name its own children's depth: the delegate request a worker
// sends has no such field, and a request carrying one is refused whole.
func TestADelegateRequestCarryingADepthIsRefused(t *testing.T) {
	t.Parallel()
	if _, err := lib.ParseDelegateRequest([]byte(`{"addressee":"cluster","text":"look"}`)); err != nil {
		t.Fatalf("the plain request: %v", err)
	}
	if _, err := lib.ParseDelegateRequest([]byte(`{"addressee":"cluster","text":"look","depth":2}`)); err == nil {
		t.Fatal("a delegate request naming a depth was accepted")
	}
	if _, err := lib.ParseDelegateRequest([]byte(`{"tasks":[{"addressee":"cluster","text":"look","depth":2}]}`)); err == nil {
		t.Fatal("a batch entry naming a depth was accepted")
	}
}

// Attribution, which a later task inherits, carries no depth: each task's
// is stamped from the record when it is started.
func TestAttributionLeavesTheDepthOut(t *testing.T) {
	t.Parallel()
	a := Authority{Depth: 3}
	if raw := a.Attribution(); strings.Contains(string(raw), `"depth"`) {
		t.Fatalf("attribution carries a depth: %s", raw)
	}
	if raw := a.Render(nil); !strings.Contains(string(raw), `"depth":3`) {
		t.Fatalf("the rendered block lost its depth: %s", raw)
	}
	if raw := (Authority{}).Render(nil); strings.Contains(string(raw), `"depth"`) {
		t.Fatalf("a top-level block names a depth: %s", raw)
	}
}

// Only a profile child's block carries a depth: a top-level profile task (a
// person's, a trigger's) and a task with no profile route get no key, and a
// child whose record names none reads as depth 1.
func TestOnlyAProfileChildsSubmissionHasADepth(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name string
		ts   taskStart
		want int
	}{
		{"a top-level profile task", taskStart{Route: &profileRoute{Kind: lib.SubmitKindTop}, Depth: 3}, 0},
		{"a top-level profile task with no recorded depth", taskStart{Route: &profileRoute{Kind: lib.SubmitKindTop}}, 0},
		{"no profile route", taskStart{Depth: 2}, 0},
		{"a profile child", taskStart{Route: &profileRoute{Kind: lib.SubmitKindChild}, Depth: 2}, 2},
		{"a profile child with no recorded depth", taskStart{Route: &profileRoute{Kind: lib.SubmitKindChild}}, 1},
	} {
		if got := submissionDepth(tc.ts); got != tc.want {
			t.Errorf("%s: depth %d, want %d", tc.name, got, tc.want)
		}
	}
}
