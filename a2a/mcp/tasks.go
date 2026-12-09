package mcp

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// taskReadTimeout bounds one plain read of a task.
	taskReadTimeout = 10 * time.Second
	// taskConsumerIdle is how long the server keeps a read's consumer once
	// it goes idle; the gap between one pull and the next has to stay well
	// inside it.
	taskConsumerIdle = 5 * time.Second
	taskFetchBatch   = 256
	taskFetchWait    = 2 * time.Second
	// maxTaskEvents bounds what one fold holds. Past it the task is
	// reported as too large to read here rather than read without limit.
	maxTaskEvents = 4096

	// maxTaskReaders bounds the consumers this server holds at once, across
	// every caller and every reader (tasks, topics). A slot is held for a
	// read or watch, or for a create attempt that timed out
	// (createReadConsumer), and then for taskConsumerIdle after it, which is how
	// long the server keeps the consumer before reaping it: the console
	// grant cannot delete one, so a slot freed at the end of the read would
	// let rapid reads pile consumers up against the stream's cap, which the
	// gateway, the bridges, every session pod and the console page share.
	maxTaskReaders = 8

	// gatewaySupervisor is the gateway's session on the bus, the writer the
	// supervisor subject is checked against, as the gateway's own fold does.
	gatewaySupervisor = "gateway"

	// taskRefSep joins an addressee and a task id in the reference the tools
	// show and take.
	taskRefSep = "/"
)

// ErrTaskNotFound is a task with no events on TASKS: never submitted, or aged
// out of the stream's retention.
var ErrTaskNotFound = errors.New("no such task on the bus")

// errReadersBusy is every task reader slot in use, by reads or by create
// attempts that timed out.
var errReadersBusy = fmt.Errorf("this server already holds its %d bus readers; try again in a few seconds", maxTaskReaders)

// TaskRef names a task as the bus does: by the addressee it was submitted to
// and its id. The addressee is part of the name on purpose: events for the
// same id under another addressee are another principal's writes, not this
// task's.
type TaskRef struct {
	Addressee string
	TaskID    string
}

func (r TaskRef) String() string { return r.Addressee + taskRefSep + r.TaskID }

// ParseTaskRef reads "<addressee>/<task-id>", or a bare task id with the
// addressee given separately.
func ParseTaskRef(ref, addressee string) (TaskRef, error) {
	if a, id, ok := strings.Cut(ref, taskRefSep); ok {
		ref, addressee = id, a
	}
	r := TaskRef{Addressee: addressee, TaskID: ref}
	if !lib.ValidSubjectToken(r.TaskID) {
		return TaskRef{}, fmt.Errorf("%q is not a task id", r.TaskID)
	}
	if !lib.ValidSubjectToken(r.Addressee) {
		return TaskRef{}, fmt.Errorf("task %q needs its addressee, as <addressee>%s<task-id>", r.TaskID, taskRefSep)
	}
	return r, nil
}

// readerSlot takes one of the server's reader slots, or reports them all busy
// without waiting. Release hands the slot back: once the consumer the read (or
// one create attempt of it) created has had time to be reaped
// (taskConsumerIdle) when created says it may have left one, and at once when
// it cannot have.
func (b *NATSBus) readerSlot() (release func(created bool), err error) {
	select {
	case b.readers <- struct{}{}:
		var once sync.Once
		return func(created bool) {
			once.Do(func() {
				if !created {
					<-b.readers
					return
				}
				time.AfterFunc(b.reapDelay, func() { <-b.readers })
			})
		}, nil
	default:
		return nil, errReadersBusy
	}
}

// createReadConsumer creates one of this server's read consumers on s, which
// the log lines call stream, bounding and retrying each attempt
// (lib.CreateEphemeralConsumer), which splits a short deadline across its
// attempts. Each attempt takes a reader slot: one whose create timed out stays
// taken until the consumer it may have left would be reaped, and one the
// server refused goes back at once. The returned release is the consumer's
// slot.
func (b *NATSBus) createReadConsumer(ctx context.Context, s lib.ConsumerCreator, stream string, cfg jetstream.ConsumerConfig) (jetstream.Consumer, func(created bool), error) {
	return lib.CreateEphemeralConsumer(ctx, s, cfg, lib.EphemeralCreateOptions{
		Slot: b.readerSlot, Logger: b.logger(), Stream: stream, AttemptTimeout: b.createAttemptTimeout,
	})
}

// ReadTask folds a task from TASKS as it stands now.
func (b *NATSBus) ReadTask(ctx context.Context, ref TaskRef) (*lib.Task, error) {
	ctx, cancel := context.WithTimeout(ctx, taskReadTimeout)
	defer cancel()
	w, err := b.watchTask(ctx, ref)
	if err != nil {
		return nil, err
	}
	defer w.close()
	if w.pending == 0 {
		return nil, ErrTaskNotFound
	}
	for w.pending > 0 {
		if err := w.next(ctx); err != nil {
			return nil, err
		}
	}
	if w.empty() && (w.dropped > 0 || len(w.events) > 0) {
		// Nothing on the task but what the cutoff refused: no events, as
		// lib's replay answers it.
		return nil, ErrTaskNotFound
	}
	return w.fold()
}

// WaitForTask folds a task until it is final or wait has passed, on one
// consumer for the whole wait: the read follows the task's events as they
// land rather than opening a consumer per look. A task with no events is not
// found at once, as ReadTask says: waiting on a reference a caller named
// would hold a reader for the whole wait to say the same.
func (b *NATSBus) WaitForTask(ctx context.Context, ref TaskRef, wait time.Duration) (*lib.Task, error) {
	return b.waitForTask(ctx, ref, wait, false)
}

// waitForSubmittedTask is WaitForTask for a task whose submission was seen:
// its first event can trail the submission by a cold start, so having none
// yet is not "not found" until the wait has passed.
func (b *NATSBus) waitForSubmittedTask(ctx context.Context, ref TaskRef, wait time.Duration) (*lib.Task, error) {
	return b.waitForTask(ctx, ref, wait, true)
}

func (b *NATSBus) waitForTask(ctx context.Context, ref TaskRef, wait time.Duration, submitted bool) (*lib.Task, error) {
	ctx, cancel := context.WithTimeout(ctx, wait)
	defer cancel()
	w, err := b.watchTask(ctx, ref)
	if err != nil {
		return nil, err
	}
	defer w.close()
	if w.pending == 0 && !submitted {
		return nil, ErrTaskNotFound
	}
	for {
		if t, final := w.ended(); final {
			return t, nil
		}
		if err := w.next(ctx); err != nil {
			if ctx.Err() != nil {
				if w.empty() {
					return nil, ErrTaskNotFound
				}
				return w.fold()
			}
			return nil, err
		}
		if !submitted && w.pending == 0 && w.empty() && (w.dropped > 0 || len(w.events) > 0) {
			// Everything the task had was refused by the cutoff: not found
			// at once, as ReadTask answers it, rather than holding a reader
			// for the rest of the wait. The refusal is decided from the
			// operator's inputs and the stored time alone, so it never
			// waits on a read that could still fail and later succeed.
			return nil, ErrTaskNotFound
		}
	}
}

// taskWatch is one plain pull consumer on one task's subjects: no acks, in
// memory, reaped by the server once idle. Not an ordered consumer, whose reset
// deletes its consumer, a delete the console grant refuses.
type taskWatch struct {
	ref     TaskRef
	r       *budgetReader
	events  []*lib.Envelope
	seen    int
	pending uint64
	release func(created bool)
	// accept is the supervisor cutoff (lib.Client.AcceptSupervisorEvent);
	// dropped counts what it refused.
	accept func(subject string, storedAt time.Time) bool
	// finalUnfolded is a final status-update taken since ended last folded.
	finalUnfolded bool
	dropped       int
	// started counts the admitted events that are not the dispatcher's hold
	// notice, which says the task is queued, not started (#4362).
	started int
	// lastFold is what foldOnChange last folded, and lastFoldEvents how many
	// events it folded; lastFoldDone says one was made, since a fold of
	// events that do not make a task is nil.
	lastFold       *lib.Task
	lastFoldEvents int
	lastFoldDone   bool
}

func (b *NATSBus) watchTask(ctx context.Context, ref TaskRef) (*taskWatch, error) {
	s, err := b.client.JetStream().Stream(ctx, lib.TasksStream)
	if err != nil {
		return nil, err
	}
	cons, release, err := b.createReadConsumer(ctx, s, lib.TasksStream, jetstream.ConsumerConfig{
		FilterSubjects:    lib.TaskReplaySubjects(ref.Addressee, ref.TaskID),
		DeliverPolicy:     jetstream.DeliverAllPolicy,
		AckPolicy:         jetstream.AckNonePolicy,
		MemoryStorage:     true,
		InactiveThreshold: taskConsumerIdle,
	})
	if err != nil {
		return nil, err
	}
	pending := cons.CachedInfo().NumPending
	// The watch keeps every event it folds, so its byte budget runs over
	// its whole life, as maxTaskEvents does.
	r, err := b.newBudgetReader(cons, taskFetchBatch, readMaxBytes)
	if err != nil {
		release(true)
		return nil, err
	}
	return &taskWatch{ref: ref, r: r, pending: pending, release: release, accept: b.client.AcceptSupervisorEvent}, nil
}

// admit adds one event read off the stream to the watch, unless the
// supervisor cutoff refuses it (lib.Client.AcceptSupervisorEvent: a
// five-token supervisor message on a profile's addressee, as the operator's
// profile names say, stored after the install's cutoff), which is counted.
func (w *taskWatch) admit(subject string, storedAt time.Time, env *lib.Envelope) {
	if w.accept != nil && !w.accept(subject, storedAt) {
		w.dropped++
		return
	}
	w.events = append(w.events, env)
	if !lib.IsDispatcherHoldNoticeEnvelope(subject, env) {
		w.started++
	}
	w.noteTaken(env)
}

// empty is whether the watch has taken no event of the task's own: none, or
// only the dispatcher's hold notice. A held task reads as one with no events,
// as lib's replay reads it.
func (w *taskWatch) empty() bool { return w.started == 0 }

// noteTaken records, for ended, that an event the watch took is a final
// status-update.
func (w *taskWatch) noteTaken(env *lib.Envelope) {
	w.finalUnfolded = w.finalUnfolded || lib.IsFinalStatus(env)
}

// errTooManyEvents is a task with more than maxTaskEvents events.
var errTooManyEvents = errors.New("too many to read here")

// tooLargeToRead is a read that will fail the same way every time: the task
// has more events, or more bytes of them, than a read here takes.
func tooLargeToRead(err error) bool {
	return errors.Is(err, ErrReadByteBudget) || errors.Is(err, errTooManyEvents)
}

func (w *taskWatch) close() {
	w.r.stop()
	w.release(true)
}

// next reads what is pending, up to taskFetchBatch events at a time, or
// waits up to taskFetchWait for the next event when nothing is.
func (w *taskWatch) next(ctx context.Context) error {
	return w.nextWait(ctx, taskFetchWait)
}

// nextWait is next with a caller-chosen maximum wait when nothing is pending.
func (w *taskWatch) nextWait(ctx context.Context, maxWait time.Duration) error {
	wait := fetchWait(ctx, maxWait)
	// Never below minFetchWait, even with less than that left: what is
	// pending still arrives at once, and an empty fetch ends just past the
	// deadline, which the caller then sees as ctx done and keeps what it has
	// folded. Refusing the fetch instead would end the read on an error
	// with ctx not yet done, and drop the fold.
	wait = max(wait, minFetchWait)
	got := 0
	for got < taskFetchBatch {
		msg, err := w.r.next(wait)
		if errors.Is(err, nats.ErrTimeout) {
			break
		}
		if err != nil {
			return fmt.Errorf("task %s: %w", w.ref, err)
		}
		got++
		w.seen++
		if w.seen > maxTaskEvents {
			return fmt.Errorf("task %s has more than %d events: %w", w.ref, maxTaskEvents, errTooManyEvents)
		}
		md, mdErr := msg.Metadata()
		var storedAt time.Time
		if mdErr == nil {
			storedAt = md.Timestamp
		}
		if env := agreedEnvelope(msg.Subject(), msg.Data()); env != nil {
			w.admit(msg.Subject(), storedAt, env)
		}
		if mdErr == nil {
			w.pending = md.NumPending
		}
		if w.pending == 0 {
			break
		}
	}
	if got == 0 {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		// Events were pending and the fetch brought none: the read stalled,
		// which is not the end of the task. Saying so beats folding what was
		// read as the task's state.
		if w.pending > 0 {
			return fmt.Errorf("task %s: a fetch came back empty with %d events still pending", w.ref, w.pending)
		}
	}
	return nil
}

func (w *taskWatch) fold() (*lib.Task, error) { return lib.FoldTask(w.ref.TaskID, w.events) }

// foldOnChange is fold for a caller that looks at the task again and again
// (a streamed poll): it folds only when the watch has taken an event since
// its last fold, and answers that fold otherwise, nil where the fold failed.
// The watch only ever appends events, so the same count is the same events.
// A fold parses every payload read so far, so folding a task near
// readMaxBytes on each look cost a streamed poll seconds per look on a loaded
// runner, and the task it reads again unchanged was most of them.
func (w *taskWatch) foldOnChange() *lib.Task {
	if w.lastFoldDone && w.lastFoldEvents == len(w.events) {
		return w.lastFold
	}
	t, err := w.fold()
	if err != nil {
		t = nil
	}
	w.lastFold, w.lastFoldEvents, w.lastFoldDone = t, len(w.events), true
	return t
}

// ended reports a final task, one time for each final status-update taken: it
// folds only when one has been taken since the last fold, because nothing
// else ends a task (FoldTask sets Final from a status-update's final field
// alone). A fold parses every payload read so far, so folding after each
// artifact or progress status of a task near readMaxBytes costs the whole
// task again between one pull and the next. On a loaded test runner that took
// the gap between pulls past taskConsumerIdle, the server reaped the consumer
// under the read, and the next pull failed with "no responders".
func (w *taskWatch) ended() (*lib.Task, bool) {
	if !w.finalUnfolded {
		return nil, false
	}
	w.finalUnfolded = false
	t, err := w.fold()
	if err != nil || !t.Final {
		return nil, false
	}
	return t, true
}

// taskAgreement is the supervisor check agreedEnvelope applies, the same
// writers gateway.SupervisorAgreement accepts.
var taskAgreement = lib.AgreementPolicy{Supervisor: gatewaySupervisor, OtherSupervisors: []string{lib.DispatcherSession}}

// agreedEnvelope parses one TASKS message, dropping what the gateway's own
// fold drops: an unparseable write, and an envelope that disagrees with the
// subject it arrived on. The supervisor subject is checked by name against
// the gateway and the profile dispatcher, which writes the terminal of a
// profile task it fails or refuses.
func agreedEnvelope(subject string, data []byte) *lib.Envelope {
	env, err := lib.ParseEnvelope(data)
	if err != nil {
		return nil
	}
	if aerr := lib.CheckSubjectAgreement(subject, env, taskAgreement); aerr != nil && !lib.IsAdvisoryDisagreement(aerr) {
		return nil
	}
	return env
}
