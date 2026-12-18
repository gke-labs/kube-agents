package lib

// Regression tests for the tasks/get replay path: it must terminate and fold
// what the stream still holds even when the snapshot horizon has aged out,
// honor the caller's context, survive hostile writes to the events subject,
// and answer a never-existed task with TaskNotFound rather than an empty Task.

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

func replayAddressee(taskID string) string { return "worker-" + taskID }

// replayFixture publishes n status events for taskID and returns the client.
// opts are appended to the client's, for a fixture that must connect as a
// particular user.
func replayFixture(t *testing.T, url, taskID string, states []TaskState, opts ...ClientOption) *Client {
	t.Helper()
	ctx := testCtx(t)
	c, err := Connect(ctx, url, append([]ClientOption{WithName("replay-test")}, opts...)...)
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	t.Cleanup(c.Close)
	origin, err := NewMessageEnvelope(Party{Session: "chatops"}, taskID, "ctx-"+taskID, "corr-rp",
		validMessagePayload())
	if err != nil {
		t.Fatal(err)
	}
	exec, err := c.NewTaskExecution(origin, Party{Session: "worker-" + taskID}, replayAddressee(taskID))
	if err != nil {
		t.Fatal(err)
	}
	for i, st := range states {
		final := i == len(states)-1 && st.Terminal()
		if err := exec.PublishStatus(ctx, st, final); err != nil {
			t.Fatalf("publish %s: %v", st, err)
		}
	}
	return c
}

// deleteLastMsg removes the newest message on subject from the stream — what
// retention aging looks like to a replay that already snapshotted its horizon.
func deleteLastMsg(t *testing.T, url, stream, subject string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	st, err := js.Stream(ctx, stream)
	if err != nil {
		t.Fatal(err)
	}
	last, err := st.GetLastMsgForSubject(ctx, subject)
	if err != nil {
		t.Fatal(err)
	}
	if err := st.DeleteMsg(ctx, last.Sequence); err != nil {
		t.Fatal(err)
	}
}

// TasksGet must terminate when messages behind the snapshotted horizon are
// gone, folding what remains instead of blocking forever.
func TestTasksGet_HorizonDeleted(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	c := replayFixture(t, clientURL(s), "task-hd", []TaskState{StateSubmitted, StateWorking, StateInputRequired})

	// TasksGet snapshots the horizon from the stream itself, so delete the
	// last event first: the replay must then finish on pending-exhaustion.
	deleteLastMsg(t, clientURL(s), TasksStream, TaskEventsSubject(replayAddressee("task-hd"), "task-hd"))

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	done := make(chan struct{})
	var task *Task
	var err error
	go func() {
		task, err = c.TasksGet(ctx, replayAddressee("task-hd"), "task-hd")
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Fatal("TasksGet hung with a deleted horizon message")
	}
	if err != nil {
		t.Fatalf("TasksGet: %v", err)
	}
	want := []TaskState{StateSubmitted, StateWorking}
	if len(task.StatusHistory) != len(want) {
		t.Fatalf("status history = %v, want %v", task.StatusHistory, want)
	}
}

// TasksGet must honor the caller's context even while the iterator is blocked.
func TestTasksGet_ContextCanceled(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	c := replayFixture(t, clientURL(s), "task-cc", []TaskState{StateSubmitted})

	ctx, cancel := context.WithCancel(context.Background())
	cancel() // already canceled: replay must not deliver anything or hang
	done := make(chan error, 1)
	go func() {
		_, err := c.TasksGet(ctx, replayAddressee("task-cc"), "task-cc")
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			// A fold that completed before noticing cancellation is
			// acceptable; a hang is not. Nothing to assert.
			t.Log("replay completed before observing cancellation")
		}
	case <-time.After(10 * time.Second):
		t.Fatal("TasksGet ignored a canceled context")
	}
}

// TasksGetOpened reports whether the read created its ordered consumer: true
// on a task with events (the consumer is then live for its inactive
// threshold, which is what a caller pacing or retrying reads needs to know),
// false on a task with none, where the direct horizon gets answer not-found
// and nothing was opened. The error-after-creation branch (a read that
// fails once the consumer exists) is covered through the bridge's seam
// rather than here: the replay's screen keeps a hostile payload from ever
// reaching the fold, and a post-creation read failure cannot be staged
// deterministically against an embedded server.
func TestTasksGetOpened_ReportsWhetherTheReadOpenedAConsumer(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	c := replayFixture(t, clientURL(s), "task-fo", []TaskState{StateSubmitted})

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	task, opened, err := c.TasksGetOpened(ctx, replayAddressee("task-fo"), "task-fo")
	if err != nil || task == nil || !opened {
		t.Fatalf("TasksGetOpened on a task with events = (%v, opened=%v, %v), want the task and opened", task, opened, err)
	}
	var a2aErr *A2AError
	if _, opened, err := c.TasksGetOpened(ctx, replayAddressee("task-none"), "task-none"); !errors.As(err, &a2aErr) || a2aErr.Code != CodeTaskNotFound || opened {
		t.Fatalf("a task with no events: opened=%v err=%v, want false and TaskNotFound", opened, err)
	}
	// TasksGet and TasksGetAttributed are the same read without the bit.
	if got, err := c.TasksGet(ctx, replayAddressee("task-fo"), "task-fo"); err != nil || got.ID != task.ID {
		t.Fatalf("TasksGet disagrees with TasksGetOpened: %v %v", got, err)
	}
}

// A hostile or foreign write on the events subject must not revoke tasks/get
// for the task: unparseable bytes and non-event kinds are skipped in replay,
// the same way the live path terms poison instead of dying.
func TestTasksGet_SkipsPoisonEvents(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	c := replayFixture(t, clientURL(s), "task-po", []TaskState{StateSubmitted, StateWorking})

	events := TaskEventsSubject(replayAddressee("task-po"), "task-po")
	publishRaw(t, clientURL(s), events, []byte(`this is not json`))
	// A validly-enveloped kind that does not belong on an events subject.
	stray, err := NewMessageEnvelope(Party{Session: "intruder"}, "task-po", "ctx-task-po", "corr-x",
		validMessagePayload())
	if err != nil {
		t.Fatal(err)
	}
	strayRaw, _ := json.Marshal(stray)
	publishRaw(t, clientURL(s), events, strayRaw)
	// A valid event for ANOTHER task, landed on this task's subject: the
	// fourth poison class - FoldTask would hard-error on it, so the replay
	// screen must drop it.
	foreign, err := NewStatusUpdateEnvelope(Party{Session: "worker-other"}, "task-other", "ctx-other", "corr-f",
		json.RawMessage(`{"taskId":"task-other","contextId":"ctx-other","status":{"state":"working"}}`))
	if err != nil {
		t.Fatal(err)
	}
	foreignRaw, _ := json.Marshal(foreign)
	publishRaw(t, clientURL(s), events, foreignRaw)
	// An envelope for THIS task whose payload names another - refused at
	// parse (assertion 7's taskId-agreement clause), so replay skips it as
	// poison rather than letting the fold hard-error.
	mismatched := `{"protocol":"` + Protocol + `","envelopeId":"env-mm-1","correlationId":"corr-mm",` +
		`"ts":"2026-09-01T00:00:00Z","from":{"session":"intruder"},"identity":null,"authority":null,` +
		`"kind":"status-update","taskId":"task-po","contextId":"ctx-task-po",` +
		`"payload":{"taskId":"task-other","contextId":"ctx-task-po","status":{"state":"working"}}}`
	publishRaw(t, clientURL(s), events, []byte(mismatched))

	// The task keeps going after the garbage.
	origin, err := NewMessageEnvelope(Party{Session: "chatops"}, "task-po", "ctx-task-po", "corr-rp",
		validMessagePayload())
	if err != nil {
		t.Fatal(err)
	}
	exec, err := c.NewTaskExecution(origin, Party{Session: "worker-task-po"}, replayAddressee("task-po"))
	if err != nil {
		t.Fatal(err)
	}
	ctx := testCtx(t)
	if err := exec.PublishArtifact(ctx, Artifact{ArtifactID: "r", Name: ArtifactResult,
		Parts: []Part{{Kind: "text", Text: "done"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, StateCompleted, true); err != nil {
		t.Fatal(err)
	}

	task, err := c.TasksGet(ctx, replayAddressee("task-po"), "task-po")
	if err != nil {
		t.Fatalf("TasksGet with poison on the subject: %v", err)
	}
	if task.State != StateCompleted || task.Artifact(ArtifactResult) == nil {
		t.Errorf("task = %s, result artifact %v; poison must not distort the fold",
			task.State, task.Artifact(ArtifactResult))
	}
}

// A task with no events in the retention window is TaskNotFound, not an empty
// shell indistinguishable from a broken task.
func TestTasksGet_UnknownTask(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	ctx := testCtx(t)
	c, err := Connect(ctx, clientURL(s), WithName("replay-test"))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	_, err = c.TasksGet(ctx, "nobody", "task-never-existed")
	var a2aErr *A2AError
	if !errors.As(err, &a2aErr) || a2aErr.Code != CodeTaskNotFound {
		t.Fatalf("want A2AError TaskNotFound(%d), got %v", CodeTaskNotFound, err)
	}
}

// An event whose payload names a different task than its envelope must not
// fold silently into this task.
func TestFoldTask_PayloadTaskIDMismatch(t *testing.T) {
	t.Parallel()
	origin, err := NewMessageEnvelope(Party{Session: "chatops"}, "task-mm", "ctx-mm", "corr-mm",
		validMessagePayload())
	if err != nil {
		t.Fatal(err)
	}
	exec, err := (&Client{}).NewTaskExecution(origin, Party{Session: "w"}, "worker-mm")
	if err != nil {
		t.Fatal(err)
	}
	env, err := exec.StatusEnvelope(StateWorking, false)
	if err != nil {
		t.Fatal(err)
	}
	env.Payload = json.RawMessage(`{"taskId": "task-OTHER", "contextId": "ctx-mm", "status": {"state": "working"}, "final": false}`)
	_, err = FoldTask("task-mm", []*Envelope{env})
	var perr *ProtocolError
	if !errors.As(err, &perr) {
		t.Fatalf("want ProtocolError on payload/envelope taskId mismatch, got %v", err)
	}
}

// The fold carries the terminal's message and the subject it arrived on: a
// reader that materializes a finished task from the stream alone (the
// gateway's read route, after a lost record write) needs the executor's
// reason and needs to know whether the executor or the supervisor ended it.
func TestTasksGet_CarriesTheTerminalsMessageAndSubject(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	const taskID = "task-final-msg"
	addressee := replayAddressee(taskID)
	ctx := testCtx(t)
	c := replayFixture(t, clientURL(s), taskID, []TaskState{StateSubmitted, StateWorking})

	const reason = "reason: hermes-exited-nonzero - exit status 1"
	payload, err := json.Marshal(StatusUpdate{
		TaskID: taskID, ContextID: "ctx-" + taskID,
		Status: TaskStatus{State: StateFailed, Message: &Message{
			Role: "agent", MessageID: "msg-final", Parts: []Part{{Kind: "text", Text: reason}},
		}},
		Final: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	env, err := NewStatusUpdateEnvelope(Party{Session: addressee}, taskID, "ctx-"+taskID, "corr-rp", payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(ctx, TaskEventsSubject(addressee, taskID), env); err != nil {
		t.Fatal(err)
	}

	task, subject, err := c.TasksGetAttributed(ctx, addressee, taskID)
	if err != nil {
		t.Fatalf("TasksGetAttributed: %v", err)
	}
	if !task.Final || task.State != StateFailed {
		t.Fatalf("folded %s final=%v, want the failed terminal", task.State, task.Final)
	}
	if task.FinalMessage == nil || len(task.FinalMessage.Parts) != 1 || task.FinalMessage.Parts[0].Text != reason {
		t.Fatalf("FinalMessage = %+v, want the terminal's message verbatim", task.FinalMessage)
	}
	if subject != TaskEventsSubject(addressee, taskID) {
		t.Fatalf("terminal subject = %q, want the events subject the executor wrote on", subject)
	}
	// The subject rides beside the Task, not in it: the plain TasksGet and
	// a live FoldTask of the same events stay equal (assertion 11).
	plain, err := c.TasksGet(ctx, addressee, taskID)
	if err != nil {
		t.Fatal(err)
	}
	if plain.FinalMessage == nil || plain.FinalMessage.Parts[0].Text != reason || plain.State != task.State {
		t.Fatalf("TasksGet = %+v, want the same fold", plain)
	}

	// A task still running has no terminal to attribute.
	running, subject, err := replayFixture(t, clientURL(s), "task-running", []TaskState{StateWorking}).
		TasksGetAttributed(ctx, replayAddressee("task-running"), "task-running")
	if err != nil {
		t.Fatal(err)
	}
	if subject != "" || running.FinalMessage != nil {
		t.Fatalf("a running task carries a terminal attribution: %q %+v", subject, running)
	}
}

// TestTasksGetTerminal_TimesTheTerminalByTheServer: the stored time is the
// server's timestamp on the terminal's message, not the envelope's own ts,
// which the publisher wrote and can set to anything.
func TestTasksGetTerminal_TimesTheTerminalByTheServer(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	const taskID = "task-final-at"
	addressee := replayAddressee(taskID)
	ctx := testCtx(t)
	c := replayFixture(t, clientURL(s), taskID, []TaskState{StateSubmitted, StateWorking})

	if _, _, at, err := c.TasksGetTerminal(ctx, addressee, taskID); err != nil || !at.IsZero() {
		t.Fatalf("a running task's stored terminal time = %v (%v), want zero", at, err)
	}
	payload, err := json.Marshal(StatusUpdate{TaskID: taskID, ContextID: "ctx-" + taskID,
		Status: TaskStatus{State: StateCompleted}, Final: true})
	if err != nil {
		t.Fatal(err)
	}
	env, err := NewStatusUpdateEnvelope(Party{Session: addressee}, taskID, "ctx-"+taskID, "corr-rp", payload)
	if err != nil {
		t.Fatal(err)
	}
	env.TS = time.Date(2100, 1, 1, 0, 0, 0, 0, time.UTC)
	before := time.Now()
	if err := c.Publish(ctx, TaskEventsSubject(addressee, taskID), env); err != nil {
		t.Fatal(err)
	}
	after := time.Now()
	task, subject, at, err := c.TasksGetTerminal(ctx, addressee, taskID)
	if err != nil || !task.Final || subject != TaskEventsSubject(addressee, taskID) {
		t.Fatalf("TasksGetTerminal: %+v %q %v", task, subject, err)
	}
	if at.Before(before.Add(-time.Second)) || at.After(after.Add(time.Second)) {
		t.Fatalf("stored terminal time = %v, want the server's, between %v and %v (the envelope said %v)", at, before, after, env.TS)
	}
}
