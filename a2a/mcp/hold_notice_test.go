package mcp

import (
	"context"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// publishHoldNotice publishes the profile dispatcher's hold notice for
// taskID on its five-token supervisor subject (lib.IsDispatcherHoldNotice).
func publishHoldNotice(t *testing.T, js jetstream.JetStream, addressee, taskID string) {
	t.Helper()
	p := mustJSON(t, lib.StatusUpdate{TaskID: taskID, ContextID: "ctx-" + taskID,
		Status: lib.TaskStatus{State: lib.StateSubmitted, Message: &lib.Message{Role: "agent", MessageID: "m-hold-" + taskID,
			Parts: []lib.Part{{Kind: "text", Text: "queued: every worker for this profile is busy"}}}}})
	env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: lib.DispatcherSession}, taskID, "ctx-"+taskID, "corr-"+taskID, p)
	if err != nil {
		t.Fatal(err)
	}
	pub(t, js, lib.ProfileSupervisorSubject(addressee, taskID), env)
}

// A console turn's task that the dispatcher holds has only the hold notice on
// its stream, and the console reads it as a task with no events, as lib's
// replay does (#4362). A submitted turn's wait ends not found at its
// deadline, which lets the conversation go, rather than reading a queued
// task as running and refusing the conversation until the queue timeout.
func TestAHeldTaskWithOnlyTheHoldNoticeIsNotFound(t *testing.T) {
	t.Parallel()
	url, js := testBus(t)
	b := dial(t, url)
	ref := TaskRef{Addressee: fakeAddressee, TaskID: "task-held"}
	publishHoldNotice(t, js, ref.Addressee, ref.TaskID)
	ctx := context.Background()
	if _, err := b.ReadTask(ctx, ref); err != ErrTaskNotFound {
		t.Fatalf("ReadTask = %v, want ErrTaskNotFound", err)
	}
	if _, err := b.WaitForTask(ctx, ref, 2*time.Second); err != ErrTaskNotFound {
		t.Fatalf("WaitForTask = %v, want ErrTaskNotFound", err)
	}
	if _, err := b.waitForSubmittedTask(ctx, ref, 2*time.Second); err != ErrTaskNotFound {
		t.Fatalf("waitForSubmittedTask = %v, want ErrTaskNotFound", err)
	}

	// Once the executor starts, the task is found, notice and all.
	publishRun(t, js, ref.Addressee, ref.TaskID, "", false)
	task, err := b.ReadTask(ctx, ref)
	if err != nil {
		t.Fatalf("ReadTask after the start: %v", err)
	}
	if task.State == lib.StateSubmitted {
		t.Errorf("the started task folded as %s", task.State)
	}
}
