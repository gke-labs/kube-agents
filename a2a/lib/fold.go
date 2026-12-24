package lib

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

const (
	// TasksStream is the JetStream stream holding a2a.tasks.> (provisioned by
	// the deployment, W2).
	TasksStream = "TASKS"

	// EphemeralConsumerInactiveThreshold is how long the server keeps an
	// ephemeral consumer this module creates on TASKS after its last client
	// went away. TasksGet sets it on the replay's ordered consumer,
	// lastBySubject on its stored-time consumer (supervisor_cutoff.go), and
	// the worker adapter on a session's named consumers, so all three reap on
	// the same clock.
	//
	// It is set explicitly because nats.go's ordered-consumer default is five
	// MINUTES (v1.53.1, jetstream/ordered.go:635; the caller's value replaces
	// it only when non-zero, :646), and stopping an ordered iterator never
	// deletes the consumer behind it (orderedSubscription.Stop, :364). With
	// the default in place every tasks/get left a consumer on TASKS for five
	// minutes, so the count tracked the call rate over that window rather
	// than the replays in flight, against a max_consumers sized for the
	// latter (#1739).
	//
	// The threshold is the only cleanup: TasksGet does not delete the
	// consumer it creates, and must not be made to. The delete is a publish
	// on $JS.API.CONSUMER.DELETE.TASKS.*, a subject the rendered bridge
	// grant withholds, and a refused publish on a request subject gets no
	// reply at all -- the caller blocks to its own deadline while the
	// violation arrives out of band, on the connection's async error
	// handler. Both halves were measured: re-adding a synchronous delete
	// here takes a replay from 0.11s to 30.07s and logs one Error-level
	// permissions violation per call, which is the line an operator is
	// taught to read as a missing grant.
	//
	// Widening the grant instead is the fix that suggests itself, and it is
	// worse than the leak it closes. A wildcard is the only form on offer:
	// nats.go names an ordered consumer <prefix>_<serial> and bumps the
	// serial on every reset (v1.53.1, jetstream/ordered.go:629), so no
	// exact-name grant can cover one. And DELETE.TASKS.* is a wildcard over
	// consumer names, not over the consumers its holder created, so it would
	// hand everything carrying the bridge password delete on any consumer on
	// TASKS -- the gateway's own gateway-relay durable included. That is the
	// same argument sessionConsumer makes for MSG.NEXT in the worker adapter
	// (adapter.go:816), and the stated reason the adapter uses named
	// consumers rather than ordered ones. Reclaim the slot sooner by
	// shortening this constant, not by adding a delete or a grant.
	EphemeralConsumerInactiveThreshold = 5 * time.Second
)

// Task is the A2A Task materialized by folding a task's event stream —
// tasks/get with no live executor required.
type Task struct {
	ID            string
	ContextID     string
	CorrelationID string
	State         TaskState
	Final         bool
	StatusHistory []TaskState
	Artifacts     []Artifact
	// PostFinalDropped counts events that arrived after the final event and
	// were dropped from the fold (assertion 10): surfaced as a warning and a
	// metric by the caller, never allowed to disturb the terminal state or
	// kill the fold.
	PostFinalDropped int
	// FinalMessage is the terminal status-update's message, when it carried
	// one. The executors write their reason there (`reason: <token>[ -
	// detail]`), and a reader classifying a failed terminal needs it from
	// the fold as much as from the live event.
	FinalMessage *Message
	// AskMessage is the question of the latest status-update, when that
	// update left the task input-required and carried a message: the ask a
	// paused task is waiting on. Nil once a later update moves the task on.
	// input-required is not final, so FinalMessage never holds it, and a
	// reader after the pause (the gateway's probe of a delegated child)
	// would otherwise have the state without the question.
	AskMessage *Message
	// SubmittedMissing reports that the first event folded was not a
	// `submitted` status-update — assertion 9's observation, the sibling of
	// PostFinalDropped for assertion 10.
	//
	// Surfaced like it but NOT counted like it: TasksGet logs it, and does
	// not add it to protocolViolations. PostFinalDropped counts a publisher
	// breaking the protocol, with one expected case: a dispatcher terminal
	// written twice (a restart between its publish and its settle, or a lost
	// ack, #6883). The common cause of this one is TASKS' own
	// per-subject limit doing exactly what it was configured to do, and a
	// counter that rises when our own retention policy works is a counter
	// nobody can alert on.
	//
	// It exists because the head of a task's history can now go missing
	// without anything else saying so. TASKS carries a per-subject message
	// limit with discard=old, so a task that outruns it loses its OLDEST
	// events first, and its oldest event is exactly the `submitted` one.
	// Without this field a truncated replay is a short history that reads
	// like a real one; with it, the degradation is observable at the reader.
	//
	// Truncation is not the only way to set it. A task whose executor died
	// before publishing anything replays as its supervisor's synthesized
	// terminal alone, and that is also a history that does not start at
	// `submitted`. The field says what was observed — the head is not
	// there — and does not claim to know which.
	//
	// Never set on an empty fold: no events is not a missing head, it is a
	// task with nothing on the stream, which the caller can already see.
	SubmittedMissing bool
}

// Artifact returns the merged artifact with the given name, or nil.
func (t *Task) Artifact(name string) *Artifact {
	for i := range t.Artifacts {
		if t.Artifacts[i].Name == name {
			return &t.Artifacts[i]
		}
	}
	return nil
}

// FoldTask folds a task's events (status-update and artifact-update
// envelopes, in stream order) into a Task. Events after the final one are
// dropped and counted in PostFinalDropped (assertion 10) — the caller
// surfaces them as a warning and a metric; the fold survives.
func FoldTask(taskID string, events []*Envelope) (*Task, error) {
	task := &Task{ID: taskID}
	for i, env := range events {
		if i == 0 {
			task.SubmittedMissing = !isSubmittedEvent(env)
		}
		if env.TaskID != taskID {
			return nil, &ProtocolError{Msg: fmt.Sprintf("event for task %q on task %q's stream", env.TaskID, taskID)}
		}
		if task.Final {
			// Assertion 10: nothing follows the final event. The violation is
			// surfaced (warning + metric, by the caller) and the event
			// dropped; the fold survives - a hostile post-final write must
			// not revoke tasks/get.
			task.PostFinalDropped++
			continue
		}
		if task.CorrelationID == "" {
			task.CorrelationID = env.CorrelationID
		}
		if task.ContextID == "" {
			task.ContextID = env.ContextID
		}
		switch env.Kind {
		case KindStatusUpdate:
			var s StatusUpdate
			if err := json.Unmarshal(env.Payload, &s); err != nil {
				return nil, &ProtocolError{Msg: fmt.Sprintf("malformed status-update %s: %v", env.EnvelopeID, err)}
			}
			if s.TaskID != "" && s.TaskID != taskID {
				return nil, &ProtocolError{Msg: fmt.Sprintf("status-update %s payload names task %q inside task %q", env.EnvelopeID, s.TaskID, taskID)}
			}
			task.State = s.Status.State
			task.Final = s.Final
			task.StatusHistory = append(task.StatusHistory, s.Status.State)
			if s.Final {
				task.FinalMessage = s.Status.Message
			}
			task.AskMessage = nil
			if s.Status.State == StateInputRequired {
				task.AskMessage = s.Status.Message
			}
		case KindArtifactUpdate:
			var a ArtifactUpdate
			if err := json.Unmarshal(env.Payload, &a); err != nil {
				return nil, &ProtocolError{Msg: fmt.Sprintf("malformed artifact-update %s: %v", env.EnvelopeID, err)}
			}
			if a.TaskID != "" && a.TaskID != taskID {
				return nil, &ProtocolError{Msg: fmt.Sprintf("artifact-update %s payload names task %q inside task %q", env.EnvelopeID, a.TaskID, taskID)}
			}
			task.mergeArtifact(a)
		default:
			return nil, &ProtocolError{Msg: fmt.Sprintf("kind %q on an events subject", env.Kind)}
		}
	}
	return task, nil
}

// isSubmittedEvent reports whether this envelope is the `submitted`
// status-update assertion 9 requires a task's history to open with.
//
// A malformed payload answers false rather than raising: FoldTask reaches its
// own parse below and reports the malformation as the ProtocolError it is, and
// this must not pre-empt that with a worse-scoped error. False is also the
// right answer on its own terms — an event nobody can parse is not a readable
// `submitted`.
func isSubmittedEvent(env *Envelope) bool {
	if env == nil || env.Kind != KindStatusUpdate {
		return false
	}
	var s StatusUpdate
	if err := json.Unmarshal(env.Payload, &s); err != nil {
		return false
	}
	return s.Status.State == StateSubmitted
}

// mergeArtifact applies one artifact-update: append chunks extend the
// artifact's parts per A2A chunking rules, otherwise the update replaces or
// introduces the artifact.
func (t *Task) mergeArtifact(u ArtifactUpdate) {
	key := u.Artifact.ArtifactID
	if key == "" {
		key = u.Artifact.Name
	}
	for i := range t.Artifacts {
		k := t.Artifacts[i].ArtifactID
		if k == "" {
			k = t.Artifacts[i].Name
		}
		if k == key {
			if u.Append {
				t.Artifacts[i].Parts = append(t.Artifacts[i].Parts, u.Artifact.Parts...)
			} else {
				t.Artifacts[i] = u.Artifact
			}
			return
		}
	}
	t.Artifacts = append(t.Artifacts, u.Artifact)
}

// TaskReplaySubjects is what tasks/get folds, in one stream order: the
// executor's events and the supervisor's terminal, if it wrote one, in either
// supervisor form (ProfileSupervisorSubject: a profile task's, when the
// dispatch config selects it). All three are on TASKS, and no two overlap.
// Every message on them is replayed, and a supervisor message is screened by
// AcceptsSupervisorEvent before the fold: past the install's cutoff, a
// profile task's five-token terminal is not folded.
func TaskReplaySubjects(addressee, taskID string) []string {
	return []string{TaskEventsSubject(addressee, taskID), TaskSupervisorSubject(addressee, taskID), ProfileSupervisorSubject(addressee, taskID)}
}

// TasksGet replays the task's events and supervisor subjects from sequence 1
// on an ephemeral ordered consumer and folds the result — the durability
// payoff: no live executor required. On a client with a cutoff
// (WithProfileSupervisorCutoff), a five-token supervisor message on a
// profile's addressee (WithProfileNames) stored after it is left out of the
// fold (AcceptSupervisorEvent), and a task with nothing else is
// TaskNotFound. The two subjects share the TASKS stream
// sequence, so the ordered consumer supplies their total order and the fold
// needs no merge: a supervisor terminal that raced an executor's own lands
// wherever the stream put it, and whichever came second is the post-final
// drop.
func (c *Client) TasksGet(ctx context.Context, addressee, taskID string) (*Task, error) {
	task, _, _, err := c.tasksGet(ctx, addressee, taskID)
	return task, err
}

// TasksGetOpened is TasksGet plus whether the read opened an ordered consumer
// on the TASKS stream, reported on an error as well as on success, the way
// TaskInReplay reports it: a caller that retries a failed read needs to know
// whether the failure came before the consumer existed (a creation refusal,
// such as the stream's consumer cap, which clears) or after (a consumer is
// now live for the inactive threshold, and a retry would open another).
func (c *Client) TasksGetOpened(ctx context.Context, addressee, taskID string) (*Task, bool, error) {
	task, _, opened, err := c.tasksGet(ctx, addressee, taskID)
	return task, opened, err
}

// TasksGetAttributed is TasksGet plus the subject the terminal arrived on:
// the task's events subject when an executor wrote it, its supervisor
// subject when the gateway did, "" when the task is not final. The subject
// rides beside the Task rather than in it, because a Task is the fold of
// bare envelopes and the live fold and the replay must stay equal (assertion
// 11); which subject carried the terminal is a fact about the replay.
func (c *Client) TasksGetAttributed(ctx context.Context, addressee, taskID string) (*Task, string, error) {
	task, terminal, _, err := c.tasksGet(ctx, addressee, taskID)
	return task, terminal.subject, err
}

// TasksGetTerminal is TasksGetAttributed plus when the stream stored the
// terminal: the JetStream server's timestamp on the message that carried
// it, zero when the task is not final. Not the envelope's own `ts`, which
// is the publisher's word and can say anything; a caller timing a window
// from the terminal needs a clock the publisher does not control. Beside
// the Task for the same reason as the subject (assertion 11).
func (c *Client) TasksGetTerminal(ctx context.Context, addressee, taskID string) (*Task, string, time.Time, error) {
	task, terminal, _, err := c.tasksGet(ctx, addressee, taskID)
	return task, terminal.subject, terminal.storedAt, err
}

// replayTerminal is what the replay knows about the event that made the fold
// final, beyond the envelope: the subject it arrived on and when the server
// stored it.
type replayTerminal struct {
	subject  string
	storedAt time.Time
}

// onlyDispatcherHoldNotices is whether events, all of a task's with the
// subject each arrived on in meta, are the dispatcher's hold notice and
// nothing else.
func onlyDispatcherHoldNotices(events []*Envelope, meta []replayTerminal) bool {
	if len(events) == 0 || len(meta) != len(events) {
		return false
	}
	for i, env := range events {
		if !IsDispatcherHoldNoticeEnvelope(meta[i].subject, env) {
			return false
		}
	}
	return true
}

// TasksGetEvents is TasksGet plus the events the fold was made from, in
// stream order and screened as the fold's were: what a reader needs to show
// a task's steps in the order they were published, which the fold, merging
// each artifact's parts, does not keep. A task with no events in the
// retention window is TaskNotFound, as for TasksGet.
func (c *Client) TasksGetEvents(ctx context.Context, addressee, taskID string) (*Task, []*Envelope, error) {
	task, _, _, events, err := c.tasksGetWithEvents(ctx, addressee, taskID)
	return task, events, err
}

// tasksGet's third result is replay's found: true from the moment the
// ordered consumer was created, which is also when a later error leaves a
// consumer live for the inactive threshold.
func (c *Client) tasksGet(ctx context.Context, addressee, taskID string) (*Task, replayTerminal, bool, error) {
	task, terminal, found, _, err := c.tasksGetWithEvents(ctx, addressee, taskID)
	return task, terminal, found, err
}

// tasksGetWithEvents is tasksGet plus the screened events the fold was made
// from, for TasksGetEvents.
func (c *Client) tasksGetWithEvents(ctx context.Context, addressee, taskID string) (*Task, replayTerminal, bool, []*Envelope, error) {
	events, eventMeta, found, err := c.replay(ctx, TaskReplaySubjects(addressee, taskID), taskID)
	if err != nil {
		return nil, replayTerminal{}, found, nil, err
	}
	// The cutoff, before the fold: a refused message is not the task's,
	// so it neither ends the fold nor counts as its post-final drop, and a
	// task with nothing else on its subjects has no events.
	empty := !found
	if found {
		var dropped bool
		events, eventMeta, dropped = c.screenSupervisorEvents(taskID, events, eventMeta)
		// The dispatcher's hold notice says the task is queued, not
		// started (#4362), so a task with nothing else is read as one with
		// no events, as it was before the notice existed: the
		// never-started heal and every TaskNotFound reader see it alike.
		empty = (dropped && len(events) == 0) || onlyDispatcherHoldNotices(events, eventMeta)
	}
	if empty {
		// No events in the retention window: the A2A answer is
		// TaskNotFound, not an empty Task indistinguishable from a broken
		// one. found still says whether the replay opened its consumer.
		return nil, replayTerminal{}, found, nil, &A2AError{Code: CodeTaskNotFound, Message: fmt.Sprintf("task %q has no events in the retention window", taskID)}
	}
	task, err := FoldTask(taskID, events)
	if err != nil {
		return nil, replayTerminal{}, true, nil, err
	}
	var terminal replayTerminal
	if task.Final {
		terminal = finalEvent(events, eventMeta)
	}
	if task.PostFinalDropped > 0 {
		c.protocolViolations.Add(int64(task.PostFinalDropped))
		c.log.Warn("a2a events after final dropped from fold",
			c.taskAttr(taskID), "dropped", task.PostFinalDropped)
	}
	if task.SubmittedMissing {
		// Not a protocol violation and not counted as one — see the
		// field. The line is the whole point of the field: without it a
		// replay whose head was evicted is a short history that reads
		// like a complete one.
		opensAt := "<no status event>"
		if len(task.StatusHistory) > 0 {
			opensAt = string(task.StatusHistory[0])
		}
		c.log.Warn("a2a task replayed without its submitted event",
			c.taskAttr(taskID), "events", len(events), "opensAt", opensAt)
	}
	return task, terminal, true, events, nil
}

// screenSupervisorEvents drops from a replay what AcceptSupervisorEvent
// refuses, in step with its metadata, and reports whether it dropped any.
// The common case refuses nothing and returns its arguments as they are.
func (c *Client) screenSupervisorEvents(taskID string, events []*Envelope, meta []replayTerminal) ([]*Envelope, []replayTerminal, bool) {
	keep := -1
	for i := range events {
		if c.AcceptSupervisorEvent(meta[i].subject, meta[i].storedAt) {
			if keep >= 0 {
				events[keep], meta[keep] = events[i], meta[i]
				keep++
			}
			continue
		}
		c.log.Warn("a2a five-token supervisor message on a profile task, stored after the cutoff, left out of the fold",
			c.taskAttr(taskID), "subject", meta[i].subject, "storedAt", meta[i].storedAt, "cutoff", c.opts.profileSupervisorCutoff)
		if keep < 0 {
			keep = i
		}
	}
	if keep < 0 {
		return events, meta, false
	}
	return events[:keep], meta[:keep], true
}

// TaskInReplay replays a task's `…in` subject in stream order — the
// submission, any follow-ups, any cancel — and returns the envelopes. It is
// the one-subject form of the read TasksGet does on the event subjects:
// the same snapshotted horizon, the same ephemeral ordered consumer, the
// same screen on parse and subject agreement. An executor that has taken a
// task off the durable uses it to look ahead for a `cancel` the durable has
// not delivered yet, before it spends anything on the task.
//
// A subject holding nothing in the retention window is an empty slice and no
// error, not TaskNotFound: a task with no events is a task nobody can answer
// for, but a submission subject with nothing on it answers the question this
// read is asked (is there a cancel here?) with "no".
//
// The second result reports whether the read opened an ordered consumer,
// which it does when the subject held a message and the create succeeded,
// and it reports it on an error as well as on success: a caller pacing
// consumer slots learns whether one is now live for the inactive threshold,
// whatever the read did after creating it, or whether the read cost nothing
// past the horizon get.
func (c *Client) TaskInReplay(ctx context.Context, addressee, taskID string) (events []*Envelope, opened bool, err error) {
	events, _, opened, err = c.replay(ctx, []string{TaskInSubject(addressee, taskID)}, taskID)
	return events, opened, err
}

// LastEnvelope reads the newest message on one subject with a direct get and
// returns it parsed and screened the way the replay screens: nil, with no
// error, when the subject holds nothing in the retention window or when its
// newest message is one the replay would have dropped (unparseable, or in
// disagreement with its subject). It opens no consumer, but for a profile's
// five-token supervisor subject on a reader with a cutoff (LastEnvelopeOn),
// which is the point: a caller whose question the newest message answers does
// not pay the replay's five-second ephemeral for it. An error is the read failing, not the subject
// being empty.
func (c *Client) LastEnvelope(ctx context.Context, subject string) (*Envelope, error) {
	_, js := c.conn()
	stream, err := js.Stream(ctx, TasksStream)
	if err != nil {
		return nil, fmt.Errorf("stream %s: %w", TasksStream, err)
	}
	env, _, err := c.LastEnvelopeOn(ctx, stream, subject)
	return env, err
}

// LastEnvelopeOn is LastEnvelope on a TASKS stream handle the caller already
// holds, with the message's stream sequence: a caller reading several
// subjects in one pass looks the stream up once, and can order what it reads
// across subjects (they share the stream's sequence). The envelope is
// screened as LastEnvelope screens it; nil when the subject is empty or its
// newest message is dropped. The supervisor cutoff applies as
// TaskReplayHeads applies it: a refused newest message reads as an empty
// subject (sequence 0). As there, a direct get gives no stored time
// (storedTimeOf), so where the time decides, the subject is read again on
// lastBySubject's consumer for the server's time.
//
// The sequence is the direct get's Nats-Sequence header, which sits after the
// publisher's own header block and so can be forged (the replay's horizon
// note says how), except on that stored-time path, where it is the consumer's
// delivery metadata, which the server writes. So it is fit for present /
// absent, and for ordering subjects only the executor or the dispatcher can
// write (`.events`, the six-token supervisor subject), not the
// gateway-writable five-token supervisor subject, whose order comes from the
// consumer path when the cutoff decides. Where no cutoff decides (none set,
// or an addressee that isn't a listed profile), that subject is the task's
// legitimate supervisor's, and probeTask orders it by the direct get's
// sequence like the others.
func (c *Client) LastEnvelopeOn(ctx context.Context, stream jetstream.Stream, subject string) (*Envelope, uint64, error) {
	msg, err := stream.GetLastMsgForSubject(ctx, subject)
	if err != nil {
		if errors.Is(err, jetstream.ErrMsgNotFound) {
			return nil, 0, nil
		}
		return nil, 0, fmt.Errorf("newest message on %s: %w", subject, err)
	}
	// seq is the direct get's header, forgeable; where the cutoff decides,
	// lastBySubject replaces it with the consumer's, which the server writes.
	data, seq, storedAt := msg.Data, msg.Sequence, storedTimeOf(msg, directGets(stream))
	if c.storedTimeDecides(subject, storedAt) {
		if data, storedAt, seq, err = c.lastBySubject(ctx, subject); err != nil {
			return nil, 0, err
		}
	}
	// The cutoff, as TaskReplayHeads applies it: a profile task's five-token
	// supervisor message stored past it isn't the task's, so the subject
	// reads as empty (the conservative reading TaskReplayHeads names).
	if !c.AcceptSupervisorEvent(subject, storedAt) {
		return nil, 0, nil
	}
	env, err := ParseEnvelope(data)
	if err != nil {
		c.log.Error("a2a newest-message read skipping unparseable envelope", "subject", subject, "err", err)
		return nil, seq, nil
	}
	if aerr := CheckSubjectAgreement(subject, env, c.opts.agreement); aerr != nil {
		c.protocolViolations.Add(1)
		if !IsAdvisoryDisagreement(aerr) {
			c.log.Error("a2a newest-message read skipping envelope that disagrees with its subject", "subject", subject, "err", aerr)
			return nil, seq, nil
		}
		// The advisory writer check, as in the replay: counted, returned.
		c.log.Warn("a2a newest-message read returning envelope whose writer disagrees with its subject (advisory)", c.taskAttr(env.TaskID), "subject", subject, "err", aerr)
	}
	return env, seq, nil
}

// IsFinalStatus reports whether env is a status-update carrying final=true,
// the event that makes a fold final. A nil or malformed envelope is not one.
func IsFinalStatus(env *Envelope) bool {
	if env == nil || env.Kind != KindStatusUpdate {
		return false
	}
	var s StatusUpdate
	if err := json.Unmarshal(env.Payload, &s); err != nil {
		return false
	}
	return s.Final
}

// replay reads subjects from sequence 1 up to a horizon snapshotted at the
// call, on an ephemeral ordered consumer, and returns the envelopes with the
// subject each arrived on, in step. found is false when no subject holds a
// message in the retention window; the caller decides what that means. On an
// error, found says whether the ordered consumer was created before it: true
// from the moment it exists, since it then outlives the error by its
// inactive threshold, false when the error came before. The subjects share
// the TASKS stream sequence, so the ordered consumer supplies their total
// order and the caller needs no merge.
func (c *Client) replay(ctx context.Context, subjects []string, taskID string) (events []*Envelope, eventMeta []replayTerminal, found bool, err error) {
	_, js := c.conn()
	stream, err := js.Stream(ctx, TasksStream)
	if err != nil {
		return nil, nil, false, fmt.Errorf("stream %s: %w", TasksStream, err)
	}
	// Snapshot the replay horizon first: fold what the stream holds now, and
	// terminate deterministically even while the task is still emitting.
	// The direct gets say only whether a subject holds a message, and a task
	// exists if any does. They do not give the horizon: a direct get's
	// Nats-Sequence is a header after the publisher's own header block, and
	// a blank line inside that block ends it for the client's parse, so the
	// server's sequence is hidden and a publisher's forged one is all the
	// client reads (the same forgery storedTimeOf refuses for the time). A
	// forged low one would stop the replay early and hide the task's later
	// events; a forged high one would let it fold events stored after the
	// call. The horizon is the stream's last sequence from STREAM.INFO, read
	// after the direct gets, so every message they found is at or under it.
	// It is the stream's, not the subjects', so the loop below also stops at
	// the first message past it and does not fold that one. The cost is one
	// STREAM.INFO round trip per replay that finds the task, on top of the
	// direct gets; the replay already opens a consumer, so it is the cheaper
	// of its two extra calls.
	for _, subject := range subjects {
		_, err := stream.GetLastMsgForSubject(ctx, subject)
		if err != nil {
			if errors.Is(err, jetstream.ErrMsgNotFound) {
				continue
			}
			return nil, nil, false, fmt.Errorf("replay horizon for %s: %w", taskID, err)
		}
		found = true
		break
	}
	if !found {
		return nil, nil, false, nil
	}
	info, err := stream.Info(ctx)
	if err != nil {
		return nil, nil, false, fmt.Errorf("replay horizon for %s: %w", taskID, err)
	}
	last := info.State.LastSeq
	if replayHorizonTaken != nil {
		replayHorizonTaken()
	}
	cons, err := js.OrderedConsumer(ctx, TasksStream, jetstream.OrderedConsumerConfig{
		FilterSubjects:    subjects,
		DeliverPolicy:     jetstream.DeliverAllPolicy,
		InactiveThreshold: EphemeralConsumerInactiveThreshold,
	})
	if err != nil {
		return nil, nil, false, fmt.Errorf("ordered consumer for %s: %w", taskID, err)
	}
	// From here the consumer exists and outlives an error by its inactive
	// threshold, so every return below reports found: a caller pacing
	// consumer slots on it must hold the slot whether or not the read then
	// succeeded.
	it, err := cons.Messages()
	if err != nil {
		return nil, nil, true, fmt.Errorf("replay messages for %s: %w", taskID, err)
	}
	defer it.Stop()
	// it.Next does not observe ctx on its own; stopping the iterator is what
	// unblocks it, so a canceled context cannot hang the replay.
	stopWatch := context.AfterFunc(ctx, it.Stop)
	defer stopWatch()
	// One subject and server timestamp per envelope, in step with events:
	// FoldTask sees only envelopes, the subject of the terminal is what
	// tells an executor's word from the supervisor's after the fold, and the
	// server's timestamp is when the terminal was stored, by a clock the
	// publisher does not control.
	for {
		msg, err := it.Next()
		if err != nil {
			if ctx.Err() != nil {
				return nil, nil, true, fmt.Errorf("replay for %s: %w", taskID, ctx.Err())
			}
			return nil, nil, true, fmt.Errorf("replay next for %s: %w", taskID, err)
		}
		meta, err := msg.Metadata()
		if err != nil {
			return nil, nil, true, fmt.Errorf("replay metadata for %s: %w", taskID, err)
		}
		if meta.Sequence.Stream > last {
			// Stored after the horizon: the call folds what the stream held
			// when it was made.
			break
		}
		subject := msg.Subject()
		env, err := ParseEnvelope(msg.Data())
		if err != nil {
			// A hostile or foreign write must not revoke tasks/get for the
			// task: the live path terms poison and keeps going, so replay
			// skips it the same way rather than failing the whole fold.
			c.log.Error("a2a replay skipping unparseable event", c.taskAttr(taskID), "subject", subject, "err", err)
		} else if aerr := CheckSubjectAgreement(subject, env, c.opts.agreement); aerr != nil && !IsAdvisoryDisagreement(aerr) {
			// A relocated envelope - the wrong kind for the class, another
			// task's id, a writer the subject does not imply - carries no
			// identity and does not fold. Replay's job is narrower than the
			// live path's: FoldTask would hard-error on a foreign kind or
			// taskId, and one foreign write must not revoke tasks/get for
			// the task, so the screen drops it and counts it instead.
			c.protocolViolations.Add(1)
			c.log.Error("a2a replay skipping envelope that disagrees with its subject", c.taskAttr(taskID), "subject", subject, "err", aerr)
		} else {
			if aerr != nil {
				// The advisory `…events` writer check: a pre-split
				// supervisor terminal, or a forged one. Counted, folded,
				// and attributed to the subject's principal - never to
				// its `from`.
				c.protocolViolations.Add(1)
				c.log.Warn("a2a replay folding envelope whose writer disagrees with its subject (advisory)", c.taskAttr(taskID), "subject", subject, "err", aerr)
			}
			events = append(events, env)
			eventMeta = append(eventMeta, replayTerminal{subject: subject, storedAt: meta.Timestamp})
		}
		// Two exits: the snapshotted horizon, or nothing left pending — the
		// horizon message itself may have aged out between snapshot and
		// replay, and waiting for it then would block forever.
		if meta.Sequence.Stream >= last || meta.NumPending == 0 {
			break
		}
	}
	return events, eventMeta, true, nil
}

// replayHorizonTaken, when set, runs in replay right after the horizon is
// read and before the consumer is made. Tests set it to store a message
// past the horizon; it is nil otherwise.
var replayHorizonTaken func()

// finalEvent is the subject and stored time of the event that made the fold
// final: the first final status-update in stream order, which is the one
// FoldTask honoured (everything after it is a post-final drop). The
// envelopes were already parsed once by FoldTask, which rejected any
// malformed one, so the second parse here cannot fail on anything the fold
// accepted.
func finalEvent(events []*Envelope, meta []replayTerminal) replayTerminal {
	for i, env := range events {
		if IsFinalStatus(env) {
			return meta[i]
		}
	}
	return replayTerminal{}
}

// chatSchemaFamily prefixes the "schema" of every version of the chat
// message (lib/chatmsg, which imports this package, so it cannot be used
// here).
const chatSchemaFamily = "kube-agents.chat/"

// chatMessagePart reports whether p is a chat message: a data part whose
// object's "schema" is in the chat message's family.
func chatMessagePart(p Part) bool {
	if p.Kind != "data" {
		return false
	}
	// Through a map, so the key matches exactly, as chatmsg's reader does;
	// a struct decode would take "Schema" too.
	var head map[string]json.RawMessage
	var schema string
	return json.Unmarshal(p.Data, &head) == nil && json.Unmarshal(head["schema"], &schema) == nil &&
		strings.HasPrefix(schema, chatSchemaFamily)
}

// ValidateArtifacts enforces assertion 18: a completed task carries at least
// one result artifact, and reserved names carry only their defined content —
// result is the deliverable, thinking is text, progress is text with a chat
// message beside each chunk's text (spec "Chat messages"; the folded
// artifact holds every chunk's parts), activity is the structured tool-call
// trace, usage is one usage object per finished turn.
func (t *Task) ValidateArtifacts() error {
	if t.State == StateCompleted && t.Artifact(ArtifactResult) == nil {
		return &ProtocolError{Msg: fmt.Sprintf("task %q completed without a result artifact", t.ID)}
	}
	for _, a := range t.Artifacts {
		switch a.Name {
		case ArtifactThinking, ArtifactProgress:
			for _, p := range a.Parts {
				if p.Kind != "text" && !(a.Name == ArtifactProgress && chatMessagePart(p)) {
					allowed := "text only"
					if a.Name == ArtifactProgress {
						allowed = "text and chat messages only"
					}
					return &ProtocolError{Msg: fmt.Sprintf("artifact %q carries a %q part; reserved name carries %s", a.Name, p.Kind, allowed)}
				}
			}
		case ArtifactActivity:
			for _, p := range a.Parts {
				if p.Kind != "data" {
					return &ProtocolError{Msg: fmt.Sprintf("artifact %q carries a %q part; the tool-call trace is data parts", a.Name, p.Kind)}
				}
			}
		case ArtifactUsage:
			for _, p := range a.Parts {
				if _, ok := UsageOf(p); !ok {
					return &ProtocolError{Msg: fmt.Sprintf("artifact %q carries a %q part that is not a usage object; each part is one turn's usage", a.Name, p.Kind)}
				}
			}
		}
	}
	return nil
}
