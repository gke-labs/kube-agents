package gateway

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// finishSessionTurn runs one session turn to its end on rig r and returns
// the pod it ran on.
func finishSessionTurn(t *testing.T, r *rig, spawn *fakeSpawner, conv, id, text string) string {
	t.Helper()
	before := len(spawn.calls())
	sessionRigTurn(r, conv, id, text)
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == before+1 })
	call := spawn.calls()[before]
	origin := r.awaitTask(t, call.Session)
	exec := r.execFor(t, origin, call.Session)
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitForRecord(t, r, conv, "turn ended", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })
	return call.Session
}

// On the session route, "/new" ends the conversation's session: its pod
// goes, its record goes, the gateway says so in one line, and the next
// message starts a conversation with no history (a new context, holding
// only that turn).
func TestNewOnTheSessionRouteStartsAFreshConversation(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new1"
	ctx := context.Background()
	pod := finishSessionTurn(t, r, spawn, conv, "n-1", "I have 3 fig trees")
	old, _ := r.g.reg.Get(ctx, conv)
	if old == nil || !old.SessionRouted {
		t.Fatalf("record before /new: %+v", old)
	}

	sessionRigTurn(r, conv, "n-2", "/new")
	waitFor(t, "the fresh-start line", postedContaining(r, noticeFreshConversation))
	waitFor(t, "the pod retired", func() bool {
		for _, d := range spawn.deleted() {
			if d == pod {
				return true
			}
		}
		return false
	})
	waitFor(t, "the record retired", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec == nil
	})

	before := len(spawn.calls())
	sessionRigTurn(r, conv, "n-3", "what fruit trees do I have?")
	waitFor(t, "a fresh spawn", func() bool { return len(spawn.calls()) == before+1 })
	fresh := waitForRecord(t, r, conv, "a fresh record", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	if fresh.ContextID == old.ContextID {
		t.Fatalf("the conversation after /new kept its context %q", fresh.ContextID)
	}
	origin := r.awaitTask(t, spawn.calls()[before].Session)
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "what fruit trees do I have?" {
		t.Fatalf("the next turn's text = %q", got)
	}
}

// "/new" with a session task running is refused in one line that says what
// works, and changes nothing: the pod, the record and the task stay.
func TestNewRefusesWhileASessionTaskRuns(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new2"
	ctx := context.Background()
	sessionRigTurn(r, conv, "n-10", "a long task")
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == 1 })
	call := spawn.calls()[0]
	origin := r.awaitTask(t, call.Session)
	if err := r.execFor(t, origin, call.Session).PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	waitForRecord(t, r, conv, "the task running", func(rec *SessionRecord) bool { return rec.ActiveTask != nil })

	sessionRigTurn(r, conv, "n-11", "/new")
	waitFor(t, "the refusal", postedContaining(r, noticeFreshWhileRunning))
	if d := spawn.deleted(); len(d) != 0 {
		t.Fatalf("/new deleted %v while the task ran", d)
	}
	rec, _ := r.g.reg.Get(ctx, conv)
	if rec == nil || rec.ActiveTask == nil || rec.ActiveTask.TaskID != origin.TaskID {
		t.Fatalf("record changed by a refused /new: %+v", rec)
	}
}

// Off the session route, "/new" isn't the gateway's: it's the platform front
// door's own command, and reaches it as typed.
func TestNewOffTheSessionRouteReachesThePlatform(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-new3"
	sessionRigTurn(r, conv, "n-20", "/new")
	task := r.awaitTask(t, "platform")
	var m lib.Message
	if err := json.Unmarshal(task.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "/new" {
		t.Fatalf("the platform's turn = %q, want /new as typed", got)
	}
	for _, p := range r.adapter.postTexts() {
		if p == noticeFreshConversation {
			t.Fatal("the gateway answered /new off the session route")
		}
	}
}
