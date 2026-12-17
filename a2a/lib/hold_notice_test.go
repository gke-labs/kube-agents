package lib

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// The dispatcher's hold notice says a task is queued, not started (#4362).
// Both of lib's readers that decide whether a task has started, the replay
// fold (TasksGet) and the newest-message read (TaskReplayEmpty), count a
// stream holding only the notice as empty, on either supervisor subject. A
// notice followed by anything of the task's own is a task with events, and
// a look-alike on the events subject is not a notice at all.
func TestTheDispatchersHoldNoticeIsNotAFirstEvent(t *testing.T) {
	t.Parallel()
	const addressee = "chat"
	notice := func(taskID string) []byte {
		return cutoffEnvelope(t, DispatcherSession, taskID, StateSubmitted, false)
	}
	rows := []struct {
		name   string
		writes func(url, taskID string)
		// empty is the task read as never started: TaskNotFound from the
		// fold, true from TaskReplayEmpty.
		empty bool
		state TaskState
		final bool
	}{
		{name: "the notice alone, five-token subject", empty: true, writes: func(url, id string) {
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), notice(id))
		}},
		{name: "the notice alone, four-token subject", empty: true, writes: func(url, id string) {
			publishRaw(t, url, TaskSupervisorSubject(addressee, id), notice(id))
		}},
		{name: "the notice twice", empty: true, writes: func(url, id string) {
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), notice(id))
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), notice(id))
		}},
		{name: "the notice, then the executor starts", state: StateWorking, writes: func(url, id string) {
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), notice(id))
			publishRaw(t, url, TaskEventsSubject(addressee, id), cutoffEnvelope(t, addressee, id, StateWorking, false))
		}},
		{name: "the notice, then the dispatcher's queue timeout", state: StateFailed, final: true, writes: func(url, id string) {
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), notice(id))
			publishRaw(t, url, ProfileSupervisorSubject(addressee, id), cutoffEnvelope(t, DispatcherSession, id, StateFailed, true))
		}},
		{name: "a look-alike on the events subject", state: StateSubmitted, writes: func(url, id string) {
			publishRaw(t, url, TaskEventsSubject(addressee, id), notice(id))
		}},
	}
	for _, direct := range []bool{true, false} {
		for _, r := range rows {
			t.Run(map[bool]string{true: "allow_direct", false: "no allow_direct"}[direct]+"/"+r.name, func(t *testing.T) {
				s := startServer(t)
				url := clientURL(s)
				provisionCutoffTasksStream(t, url, direct)
				r.writes(url, "task-1")
				c := cutoffReader(t, url, time.Time{}, nil)
				ctx := testCtx(t)

				task, err := c.TasksGet(ctx, addressee, "task-1")
				empty, eerr := c.TaskReplayEmpty(ctx, nil, addressee, "task-1")
				if eerr != nil {
					t.Fatalf("TaskReplayEmpty: %v", eerr)
				}
				if empty != r.empty {
					t.Errorf("TaskReplayEmpty = %v, want %v", empty, r.empty)
				}
				if r.empty {
					var aerr *A2AError
					if !errors.As(err, &aerr) || aerr.Code != CodeTaskNotFound {
						t.Errorf("TasksGet = %+v, %v; want TaskNotFound", task, err)
					}
					return
				}
				if err != nil {
					t.Fatalf("TasksGet: %v", err)
				}
				if task.State != r.state || task.Final != r.final {
					t.Errorf("TasksGet folded %s (final %v), want %s (final %v)", task.State, task.Final, r.state, r.final)
				}
			})
		}
	}
}

// IsDispatcherHoldNoticeEnvelope is the notice's whole recognition: a
// non-final submitted status, from the dispatcher's session, on a supervisor
// subject. Anything else is not one.
func TestIsDispatcherHoldNoticeEnvelope(t *testing.T) {
	t.Parallel()
	parse := func(data []byte) *Envelope {
		env, err := ParseEnvelope(data)
		if err != nil {
			t.Fatal(err)
		}
		return env
	}
	five, four, events := ProfileSupervisorSubject("chat", "t1"), TaskSupervisorSubject("chat", "t1"), TaskEventsSubject("chat", "t1")
	for _, c := range []struct {
		name    string
		subject string
		data    []byte
		want    bool
	}{
		{"the notice, five-token", five, cutoffEnvelope(t, DispatcherSession, "t1", StateSubmitted, false), true},
		{"the notice, four-token", four, cutoffEnvelope(t, DispatcherSession, "t1", StateSubmitted, false), true},
		{"on the events subject", events, cutoffEnvelope(t, DispatcherSession, "t1", StateSubmitted, false), false},
		{"from the gateway", five, cutoffEnvelope(t, "gateway", "t1", StateSubmitted, false), false},
		{"working, not submitted", five, cutoffEnvelope(t, DispatcherSession, "t1", StateWorking, false), false},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := IsDispatcherHoldNoticeEnvelope(c.subject, parse(c.data)); got != c.want {
				t.Errorf("IsDispatcherHoldNoticeEnvelope = %v, want %v", got, c.want)
			}
			if got := IsDispatcherHoldNoticeOn(c.subject, c.data); got != c.want {
				t.Errorf("IsDispatcherHoldNoticeOn = %v, want %v", got, c.want)
			}
		})
	}
	if IsDispatcherHoldNoticeEnvelope(five, nil) || IsDispatcherHoldNoticeOn(five, []byte("not json")) {
		t.Error("nothing parseable was read as the notice")
	}
}

// countingStream counts the newest-message reads made through it.
type countingStream struct {
	jetstream.Stream
	gets []string
}

func (s *countingStream) GetLastMsgForSubject(ctx context.Context, subject string) (*jetstream.RawStreamMsg, error) {
	s.gets = append(s.gets, subject)
	return s.Stream.GetLastMsgForSubject(ctx, subject)
}

// TaskReplayEmpty reads past the hold notice but still stops at the first
// other head: a started task costs one newest-message read, the events
// subject's, notice or not (#4362).
func TestTaskReplayEmptyStopsAtTheFirstHeadPastTheNotice(t *testing.T) {
	t.Parallel()
	const addressee = "chat"
	s := startServer(t)
	url := clientURL(s)
	provisionCutoffTasksStream(t, url, true)
	publishRaw(t, url, ProfileSupervisorSubject(addressee, "task-1"), cutoffEnvelope(t, DispatcherSession, "task-1", StateSubmitted, false))
	publishRaw(t, url, TaskEventsSubject(addressee, "task-1"), cutoffEnvelope(t, addressee, "task-1", StateWorking, false))
	publishRaw(t, url, ProfileSupervisorSubject(addressee, "task-2"), cutoffEnvelope(t, DispatcherSession, "task-2", StateSubmitted, false))
	c := cutoffReader(t, url, time.Time{}, nil)
	ctx := testCtx(t)
	stream, err := c.JetStream().Stream(ctx, TasksStream)
	if err != nil {
		t.Fatal(err)
	}

	started := &countingStream{Stream: stream}
	if empty, err := c.TaskReplayEmpty(ctx, started, addressee, "task-1"); err != nil || empty {
		t.Fatalf("TaskReplayEmpty on the started task = %v, %v; want false", empty, err)
	}
	if len(started.gets) != 1 || started.gets[0] != TaskEventsSubject(addressee, "task-1") {
		t.Errorf("the started task took reads %v, want only its events subject", started.gets)
	}

	held := &countingStream{Stream: stream}
	if empty, err := c.TaskReplayEmpty(ctx, held, addressee, "task-2"); err != nil || !empty {
		t.Fatalf("TaskReplayEmpty on the held task = %v, %v; want true", empty, err)
	}
	if len(held.gets) != len(TaskReplaySubjects(addressee, "task-2")) {
		t.Errorf("the held task took reads %v, want every subject", held.gets)
	}
}
