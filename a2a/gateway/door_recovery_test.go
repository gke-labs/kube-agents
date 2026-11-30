package gateway

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// handOver stops r's gateway and starts a fresh one on the same bus, as a
// failover or a rollout hands the door to the other replica: the bus, the
// session records and the task streams survive; the door's memory does not.
func handOver(t *testing.T, r *a2aRig, whileDown ...func()) *a2aRig {
	t.Helper()
	r.stop()
	select {
	case <-r.ran:
	case <-time.After(10 * time.Second):
		t.Fatal("the first gateway did not stop")
	}
	// Run with no gateway serving, so nothing rewrites what they write.
	for _, f := range whileDown {
		f()
	}
	return startA2ARigTuned(t, func(door *A2ADoor) Adapter {
		return WithSideDoors(newFakeAdapter(), []DoorSpec{A2ADoorSpec(door)}, nil)
	}, a2aRigTuning{url: r.url})
}

// startA2ADoorRig is the door under the composite the shipped gateway builds.
func startA2ADoorRig(t *testing.T) *a2aRig {
	t.Helper()
	return startA2ARigWith(t, func(door *A2ADoor) Adapter {
		return WithSideDoors(newFakeAdapter(), []DoorSpec{A2ADoorSpec(door)}, nil)
	})
}

// A task that finished before the handover: its route was retired at the
// terminal, and the new gateway still answers tasks/get from the record and
// the stream, with the terminal and the deliverable (#7454).
func TestADoorTaskFinishedBeforeAHandoverIsReadByTheNextGateway(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("finish first", "m-before", "", false)))
	before.complete(t, before.awaitTask(t, "platform"), "the answer")
	before.getUntil(t, a2aTestCaller, task.ID, "the first gateway to see the terminal", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCompleted
	})

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	if got.Status.State != lib.StateCompleted {
		t.Fatalf("state = %q, want completed", got.Status.State)
	}
	if got.ContextID != task.ContextID {
		t.Errorf("contextId = %q, want %q", got.ContextID, task.ContextID)
	}
	if len(got.Artifacts) != 1 || joinTextParts(got.Artifacts[0].Parts) != "the answer" {
		t.Errorf("artifacts = %+v, want the one result", got.Artifacts)
	}
	if got.Metadata["recovered"] != true {
		t.Errorf("metadata = %v, want recovered: true", got.Metadata)
	}
}

// A task that finished after the handover, rendered by the new gateway's
// relay: the door learns its end from the relay but not its caller, and the
// read fills the caller in from the record.
func TestADoorTaskFinishedAfterAHandoverIsReadByTheNextGateway(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("finish later", "m-after", "", false)))
	origin := before.awaitTask(t, "platform")

	after := handOver(t, before)
	after.complete(t, origin, "late answer")
	got := after.getUntil(t, a2aTestCaller, task.ID, "the next gateway to answer with the terminal", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCompleted
	})
	if len(got.Artifacts) != 1 || joinTextParts(got.Artifacts[0].Parts) != "late answer" {
		t.Errorf("artifacts = %+v, want the one result", got.Artifacts)
	}
}

// A task still running at the handover reads as working on the next gateway,
// and can be cancelled there: the record has what the cancel needs.
func TestADoorTaskRunningAtAHandoverIsWorkingAndCancellableOnTheNextGateway(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("still running", "m-run", "", false)))
	origin := before.awaitTask(t, "platform")
	if err := before.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	if got.Status.State != lib.StateWorking {
		t.Fatalf("state = %q, want working", got.Status.State)
	}
	resp := after.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": task.ID})
	if resp.Error != nil {
		t.Fatalf("cancel: %d %s", resp.Error.Code, resp.Error.Message)
	}
	waitFor(t, "the cancel on the bus", func() bool {
		for _, env := range inSubjectEnvelopes(t, after.url, "platform") {
			if env.Kind == lib.KindCancel && env.TaskID == task.ID {
				return true
			}
		}
		return false
	})
}

// Deny: another caller asking after a recovered task, cancelling it or
// following up on it gets exactly the answer an id no door minted gets. The
// record lookup is a new way in, so it confirms nothing the in-memory one
// doesn't.
func TestAnotherCallerCannotReachARecoveredTask(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("mine alone", "m-deny", "", false)))
	before.complete(t, before.awaitTask(t, "platform"), "private answer")
	before.getUntil(t, a2aTestCaller, task.ID, "the terminal", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCompleted })

	after := handOver(t, before)
	const unknownID = "task-0000000000000000"
	follow := func(id string) map[string]any {
		p := sendParams("let me in", "m-intruder-"+id, "", false)
		p["message"].(map[string]any)["taskId"] = id
		return p
	}
	for _, c := range []struct {
		method string
		params func(id string) map[string]any
	}{
		{a2aMethodGet, func(id string) map[string]any { return map[string]any{"id": id} }},
		{a2aMethodCancel, func(id string) map[string]any { return map[string]any{"id": id} }},
		{a2aMethodSend, follow},
	} {
		other := notHeldData(t, after.rpc(t, a2aTestOtherCaller, c.method, c.params(task.ID)))
		unknown := notHeldData(t, after.rpc(t, a2aTestOtherCaller, c.method, c.params(unknownID)))
		if other != unknown || !other.MayHaveRun {
			t.Errorf("%s: another caller's recovered task reads %+v, an unknown id %+v: want them alike", c.method, other, unknown)
		}
	}
	// And the owner still can: the denial was the caller, not the read.
	if got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID})); got.Status.State != lib.StateCompleted {
		t.Errorf("the owner reads %q, want completed", got.Status.State)
	}
}

// A task the record still lists, with no terminal on its stream and no
// longer the record's active task, has an outcome the gateway doesn't know:
// mayHaveRun, never working (a recovered task must not read as running
// forever).
func TestARecoveredTaskWithNoTerminalAndNotActiveIsMayHaveRun(t *testing.T) {
	t.Parallel()
	r := startA2ADoorRig(t)
	ctx := context.Background()
	const taskID = "task-00000000000000aa"
	key := a2aConversationKey(a2aTestCaller, "ctx-00000000000000aa")
	if err := r.g.reg.Put(ctx, &SessionRecord{Key: key, ContextID: "ctx-00000000000000aa", Addressee: "platform", Kind: a2aConversationKind,
		Tasks: []TaskRef{{ID: taskID, Addressee: "platform"}}}); err != nil {
		t.Fatal(err)
	}
	if err := r.g.reg.IndexDoorTask(ctx, taskID, key); err != nil {
		t.Fatal(err)
	}
	if data := notHeldData(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": taskID})); !data.MayHaveRun {
		t.Errorf("data = %+v, want mayHaveRun", data)
	}
}

// An id that isn't a task id never reaches the registry: no KV key or
// subject is built from it.
func TestARecoveryReadRefusesAnIDThatIsNotATaskID(t *testing.T) {
	t.Parallel()
	r := startA2ADoorRig(t)
	var asked []string
	r.door.mu.Lock()
	inner := r.door.locate
	r.door.locate = func(ctx context.Context, taskID string) (string, error) {
		asked = append(asked, taskID)
		return inner(ctx, taskID)
	}
	r.door.mu.Unlock()
	for _, id := range []string{"tasks.>", "a.b", "*", "task-ABC"} {
		notHeldData(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": id}))
	}
	if len(asked) != 0 {
		t.Errorf("the locator was asked about %q", asked)
	}
}

// A caller signed in with a token is named with its provider's prefix
// (":google:<email>", ":entra:<oid>"), which carries colons by design so no
// eval caller can spell it. Recovery serves those callers too, and the
// prefix still keeps every class to its own conversations.
func TestATokenSignedCallerRecoversItsOwnTaskAndNoOneElses(t *testing.T) {
	t.Parallel()
	const taskID = "task-00000000000000bb"
	for _, c := range []struct {
		caller, owner string
		want          bool
	}{
		{a2aGoogleCallerPrefix + "alice@example.com", a2aGoogleCallerPrefix + "alice@example.com", true},
		{a2aEntraCallerPrefix + "0f8fad5b-d9cb-469f-a165-70867728950e", a2aEntraCallerPrefix + "0f8fad5b-d9cb-469f-a165-70867728950e", true},
		// An eval caller named like the email does not reach the token
		// caller's conversation, nor the other way round.
		{"alice@example.com", a2aGoogleCallerPrefix + "alice@example.com", false},
		{a2aGoogleCallerPrefix + "alice@example.com", "alice@example.com", false},
		{a2aGoogleCallerPrefix + "bob@example.com", a2aGoogleCallerPrefix + "alice@example.com", false},
	} {
		d, err := NewA2ADoor("127.0.0.1:0", a2aTestToken, A2ADoorOptions{PublicURL: a2aTestPublicURL, DefaultAddressee: "platform"})
		if err != nil {
			t.Fatal(err)
		}
		key := a2aConversationKey(c.owner, "ctx-00000000000000bb")
		d.SetTaskLocator(func(context.Context, string) (string, error) { return key, nil })
		d.SetProbe(func(context.Context, string, string) (ConversationState, error) {
			return ConversationState{ContextID: "ctx-bus", TaskID: taskID, Final: true, ExecutorState: lib.StateCompleted, Result: "r"}, nil
		})
		if got := d.recoverTask(context.Background(), taskID, c.caller); got != c.want {
			t.Errorf("caller %q on %q's conversation: recovered = %v, want %v", c.caller, c.owner, got, c.want)
		}
	}
}

// A task cancelled before the handover keeps its cancel on the next
// gateway: a retried tasks/cancel is answered with the task, as on the
// gateway that published the cancel, and an end the executor reported after
// the cancel reads canceled with no result, as the relay muted it.
func TestACancelledTaskKeepsItsCancelAcrossAHandover(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("cancel me", "m-cancel", "", false)))
	origin := before.awaitTask(t, "platform")
	if err := before.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	before.getUntil(t, a2aTestCaller, task.ID, "working", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
	if resp := before.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": task.ID}); resp.Error != nil {
		t.Fatalf("cancel: %+v", resp.Error)
	}
	// The executor ends completed after the cancel; the relay mutes it.
	before.complete(t, origin, "a result the cancel muted")
	before.getUntil(t, a2aTestCaller, task.ID, "canceled", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCanceled })

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	if got.Status.State != lib.StateCanceled || len(got.Artifacts) != 0 {
		t.Errorf("recovered as %q with artifacts %+v, want canceled and none", got.Status.State, got.Artifacts)
	}
	if resp := after.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": task.ID}); resp.Error != nil {
		t.Errorf("a retried cancel after the handover: %d %s, want the task back", resp.Error.Code, resp.Error.Message)
	}
}

// A task still running at the handover, recovered before its first status,
// moves to working when the new gateway's relay edits its line, and its
// deliverable is its artifact, not its status line.
func TestARecoveredRunningTaskFollowsItsLineOnTheNextGateway(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("slow start", "m-line", "", false)))
	origin := before.awaitTask(t, "platform")

	after := handOver(t, before)
	if got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID})); got.Status.State != lib.StateSubmitted {
		t.Fatalf("state = %q, want submitted before any status", got.Status.State)
	}
	if err := after.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	after.getUntil(t, a2aTestCaller, task.ID, "working on the next gateway", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
	after.complete(t, origin, "the deliverable")
	got := after.getUntil(t, a2aTestCaller, task.ID, "completed", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCompleted })
	if got.Status.Message != nil && joinTextParts(got.Status.Message.Parts) == "the deliverable" {
		t.Errorf("the deliverable landed on the status line")
	}
	if len(got.Artifacts) != 1 || joinTextParts(got.Artifacts[0].Parts) != "the deliverable" {
		t.Errorf("artifacts = %+v, want the deliverable", got.Artifacts)
	}
}

// A running task evicted from the door and read back is linked as its
// conversation's active task, not left behind the evicted copy, so the
// relay's edits reach the task the caller polls.
func TestAnEvictedRunningTaskReadBackFollowsItsLine(t *testing.T) {
	t.Parallel()
	r := startA2ADoorRig(t)
	task := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("evicted while running", "m-evict-run", "", false)))
	origin := r.awaitTask(t, "platform")
	r.door.mu.Lock()
	for len(r.door.taskOrder) > 0 {
		r.door.evictOldestTaskLocked(nil)
	}
	r.door.mu.Unlock()
	if got := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID})); got.Metadata["recovered"] != true {
		t.Fatalf("not recovered: %+v", got)
	}
	if err := r.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	r.getUntil(t, a2aTestCaller, task.ID, "working after the read-back", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
}

// A task that ends on the next gateway, on a conversation whose caller that
// gateway already knows (it read an earlier task), says it was recovered:
// the door never saw it start.
func TestATaskEndingUnseenOnAKnownConversationSaysRecovered(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	first := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("first", "m-known-1", "ctx-known", false)))
	before.complete(t, before.awaitTask(t, "platform"), "first answer")
	before.getUntil(t, a2aTestCaller, first.ID, "first done", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCompleted })
	second := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("second", "m-known-2", "ctx-known", false)))
	var origin *lib.Envelope
	waitFor(t, "the second submission", func() bool {
		for _, env := range inSubjectEnvelopes(t, before.url, "platform") {
			if env.Kind == lib.KindMessage && env.TaskID == second.ID {
				origin = env
				return true
			}
		}
		return false
	})

	after := handOver(t, before)
	taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": first.ID})) // the door learns the caller
	after.complete(t, origin, "second answer")
	// The relay's end lands before any read of the second task, so the door
	// holds it as the stub the relay made, not as a task a read recovered.
	waitFor(t, "the relay's terminal stub", func() bool {
		after.door.mu.Lock()
		defer after.door.mu.Unlock()
		st := after.door.tasks[second.ID]
		return st != nil && st.terminal
	})
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": second.ID}))
	if got.Metadata["recovered"] != true {
		t.Errorf("metadata = %v, want recovered: true", got.Metadata)
	}
}

// A delegating task cancelled while its child runs keeps its cancel across
// a handover: the door's cancel names the root, the gateway marks the
// running child cancelled, and the next gateway reads the root back as
// canceled, with no result, and answers a retried cancel with the task.
func TestADelegatingTaskCancelledMidChainKeepsItsCancelAcrossAHandover(t *testing.T) {
	t.Parallel()
	spawn := &fakeSpawner{}
	before := startA2ARigOpts(t, func(d *A2ADoor) Adapter {
		return WithSideDoors(newFakeAdapter(), []DoorSpec{A2ADoorSpec(d)}, nil)
	}, spawn, func(c *Config) {
		c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {a2aBackend: {a2aTestCaller}}}
	})
	ctx := context.Background()
	root := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("/session how is the fleet?", "m-chain-cancel", "", false)))
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	origin := before.awaitTask(t, session)
	exec := before.execFor(t, origin, session)
	_ = exec.PublishStatus(ctx, lib.StateWorking, false)
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, "platform", "report fleet health")); err != nil {
		t.Fatal(err)
	}
	child := before.awaitTask(t, targetPlatform)
	completeTask(t, exec, "delegated to platform")
	cexec := before.execFor(t, child, targetPlatform)
	_ = cexec.PublishStatus(ctx, lib.StateWorking, false)
	time.Sleep(300 * time.Millisecond)
	if resp := before.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": root.ID}); resp.Error != nil {
		t.Fatalf("cancel: %+v", resp.Error)
	}
	// The child ends completed after the cancel; the relay mutes it.
	completeTask(t, cexec, "a result the cancel muted")
	before.getUntil(t, a2aTestCaller, root.ID, "canceled on the first gateway", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCanceled })

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": root.ID}))
	if got.Status.State != lib.StateCanceled || len(got.Artifacts) != 0 {
		t.Errorf("recovered as %q with artifacts %+v, want canceled and none", got.Status.State, got.Artifacts)
	}
	if resp := after.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": root.ID}); resp.Error != nil {
		t.Errorf("a retried cancel after the handover: %d %s, want the task back", resp.Error.Code, resp.Error.Message)
	}
}

// A task cancelled before the handover that ends on the next gateway, on a
// conversation whose caller that gateway already knows, keeps its cancel: the
// relay's stub is read back through the record, so a retried cancel gets the
// task back.
func TestACancelledTaskEndingUnseenOnAKnownConversationKeepsItsCancel(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	ctx := context.Background()
	first := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("first", "m-kc-1", "ctx-known-cancel", false)))
	before.complete(t, before.awaitTask(t, "platform"), "first answer")
	before.getUntil(t, a2aTestCaller, first.ID, "first done", func(o a2aTaskObject) bool { return o.Status.State == lib.StateCompleted })
	second := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("second", "m-kc-2", "ctx-known-cancel", false)))
	var origin *lib.Envelope
	waitFor(t, "the second submission", func() bool {
		for _, env := range inSubjectEnvelopes(t, before.url, "platform") {
			if env.Kind == lib.KindMessage && env.TaskID == second.ID {
				origin = env
				return true
			}
		}
		return false
	})
	if err := before.execFor(t, origin, "platform").PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	before.getUntil(t, a2aTestCaller, second.ID, "working", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
	if resp := before.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": second.ID}); resp.Error != nil {
		t.Fatalf("cancel: %+v", resp.Error)
	}
	// The cancel's mark rides the turn's record write (cancelTaskVoiced); the
	// case is a cancel the record holds when the handover comes.
	waitFor(t, "the record to hold the cancel", func() bool {
		rec, err := before.g.reg.Get(ctx, a2aConversationKey(a2aTestCaller, "ctx-known-cancel"))
		if err != nil || rec == nil {
			return false
		}
		ref, ok := rec.TaskRefFor(second.ID)
		return ok && ref.Canceled
	})

	after := handOver(t, before)
	taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": first.ID})) // the door learns the caller
	if err := after.execFor(t, origin, "platform").PublishStatus(ctx, lib.StateCanceled, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the relay's terminal stub", func() bool {
		after.door.mu.Lock()
		defer after.door.mu.Unlock()
		st := after.door.tasks[second.ID]
		return st != nil && st.terminal
	})
	if resp := after.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": second.ID}); resp.Error != nil {
		t.Errorf("a retried cancel after the handover: %d %s, want the task back", resp.Error.Code, resp.Error.Message)
	}
}

// A cancelled task whose executor ended it with a card-stop result shows that
// result on the next gateway, as it did on the gateway that saw the end.
func TestACancelledTasksCardStopResultSurvivesAHandover(t *testing.T) {
	t.Parallel()
	before := startA2ADoorRig(t)
	ctx := context.Background()
	task := taskOf(t, before.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("scale checkout-gateway to 4", "m-cardstop", "", false)))
	origin := before.awaitTask(t, "platform")
	exec := before.execFor(t, origin, "platform")
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	before.getUntil(t, a2aTestCaller, task.ID, "working", func(o a2aTaskObject) bool { return o.Status.State == lib.StateWorking })
	if resp := before.rpc(t, a2aTestCaller, a2aMethodCancel, map[string]any{"id": task.ID}); resp.Error != nil {
		t.Fatalf("cancel: %+v", resp.Error)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{
		{Kind: "text", Text: "canceled; stopped 1 card"}, cardStopResultPartFor(t, "t_1"),
	}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCanceled, true); err != nil {
		t.Fatal(err)
	}
	before.getUntil(t, a2aTestCaller, task.ID, "canceled with its card-stop result", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCanceled && len(o.Artifacts) == 1
	})

	after := handOver(t, before)
	got := taskOf(t, after.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": task.ID}))
	if got.Status.State != lib.StateCanceled || len(got.Artifacts) != 1 {
		t.Fatalf("recovered as %q with %d artifacts, want canceled with its card-stop result", got.Status.State, len(got.Artifacts))
	}
	res, ok := cardStopResultOf(got.Artifacts[0].Parts)
	if !ok || len(res.Stopped) != 1 || res.Stopped[0].ID != "t_1" {
		t.Errorf("the recovered artifact's card-stop result = %+v (%v), want t_1 stopped", res, ok)
	}
	if text := joinTextParts(got.Artifacts[0].Parts); !strings.HasPrefix(text, "canceled; ") {
		t.Errorf("the artifact's text = %q, want the gateway's card-stop text", text)
	}
}

// A relay stub the door holds with its end, for a task whose stream holds no
// terminal and the record no longer holds as active (the gateway declared it
// never started, say), is read back with that end, not answered as unknown:
// the door has the end the stream doesn't.
func TestAHeldStubWithAnEndTheStreamLacksIsReadBack(t *testing.T) {
	t.Parallel()
	r := startA2ADoorRig(t)
	ctx := context.Background()
	const taskID = "task-00000000000000dd"
	key := a2aConversationKey(a2aTestCaller, "ctx-00000000000000dd")
	if err := r.g.reg.Put(ctx, &SessionRecord{Key: key, ContextID: "ctx-bus-dd", Addressee: "platform", Kind: a2aConversationKind,
		Tasks: []TaskRef{{ID: taskID, Addressee: "platform"}}}); err != nil {
		t.Fatal(err)
	}
	if err := r.g.reg.IndexDoorTask(ctx, taskID, key); err != nil {
		t.Fatal(err)
	}
	r.door.TaskTerminal(key, taskID, lib.StateFailed, TerminalFromGateway, "")
	got := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": taskID}))
	if got.Status.State != lib.StateFailed || got.Metadata["terminalSource"] != string(TerminalFromGateway) {
		t.Errorf("read back as %q from %v, want the stub's failed from the gateway", got.Status.State, got.Metadata["terminalSource"])
	}
	// Still the caller's alone.
	if data := notHeldData(t, r.rpc(t, a2aTestOtherCaller, a2aMethodGet, map[string]any{"id": taskID})); !data.MayHaveRun {
		t.Errorf("another caller: data = %+v", data)
	}
}
