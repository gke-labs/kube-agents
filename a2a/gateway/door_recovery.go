package gateway

import (
	"context"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// SetTaskLocator receives the door task index (TaskLocatorSink).
func (d *A2ADoor) SetTaskLocator(locate TaskLocator) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.locate = locate
}

// recoverTask is the read for a task this door doesn't hold for caller (a
// handover, a restart, an eviction): the door task index names the
// conversation whose record lists the task, the record must be caller's own
// conversation, and the probe's fold of the record and the stream gives the
// task's state, terminal and result. It reports whether the task is now
// held for caller (#7454).
//
// The record decides whether a task without a terminal on its stream is
// still running: only the record's active task reads as working. Anything
// else, a terminal past the stream's window or an end the record knows and
// the stream doesn't, stays a miss: the not-found answer, with mayHaveRun,
// rather than a task that reads as running forever.
//
// Ownership is the conversation key: the index must name one under caller's
// own prefix (a2a:<caller>:) before anything of the task is read. The
// prefix is caller's alone for the reason the conversation key is: an eval
// caller never contains a colon (callerOf), and a token-signed caller is
// its provider's prefix (":google:", ":entra:", each opening with a colon no
// eval caller has) and an identity with none, an email or an object id. The
// task's contextId is the rest of the key: the door's, which is what the
// caller sent or was given, not the record's bus contextId. A miss for any
// reason is the same miss, so the answer confirms nothing about another
// caller's ids.
func (d *A2ADoor) recoverTask(ctx context.Context, taskID, caller string) bool {
	if !lib.ValidSubjectToken(taskID) {
		// Not a task id: nothing is formatted into a KV key or a subject.
		return false
	}
	d.mu.Lock()
	locate, probe := d.locate, d.probe
	// heldEnd is a relay stub this door holds with its end: the end the
	// relay told it, which the stream may lack (a task the gateway declared
	// never started publishes nothing).
	var heldEnd lib.TaskState
	if held := d.tasks[taskID]; held != nil && held.caller == "" && held.terminal {
		heldEnd = held.state
	}
	if held := d.tasks[taskID]; held != nil && held.caller != "" {
		// Held for someone else (taskFor already missed for caller).
		d.mu.Unlock()
		return false
	}
	d.mu.Unlock()
	if locate == nil || probe == nil {
		return false
	}
	key, err := locate(ctx, taskID)
	if err != nil {
		d.log.Warn("the A2A door could not look up a task it doesn't hold", lib.LogKeyTask, taskID, "err", err)
		return false
	}
	contextID, own := strings.CutPrefix(key, a2aConversationKey(caller, ""))
	if !own || contextID == "" {
		return false
	}
	st, err := probe(ctx, key, taskID)
	if err != nil {
		d.log.Warn("the A2A door could not read a task it doesn't hold", lib.LogKeyTask, taskID, "err", err)
		return false
	}
	// A task the gateway canceled ends canceled, whatever its executor
	// reported after, and its result stays muted, as the relay reported it
	// (relayTerminal); its cancel is on the bus, so a retried tasks/cancel
	// is answered with the task.
	canceled := st.Canceled || st.Detached
	var state lib.TaskState
	switch {
	case st.Final && canceled:
		state = lib.StateCanceled
	case st.Final:
		state = st.ExecutorState
	case st.Active && st.TaskID == taskID:
		state = st.ExecutorState
		if state == "" {
			state = lib.StateSubmitted
		}
	case heldEnd != "":
		// No terminal on the stream and not running, but the door holds the
		// end the relay reported: that end, once the record has said the
		// conversation is the caller's.
		state = heldEnd
	default:
		return false
	}

	d.mu.Lock()
	defer d.mu.Unlock()
	task := d.tasks[taskID]
	if task != nil && task.caller != "" && task.caller != caller {
		return false
	}
	if task == nil {
		// Created when it was submitted, where the record says: a running
		// task's conversation stays live (liveLocked) for the task deadline
		// from then, not from this read.
		created := time.Now()
		if st.Active && !st.SubmittedAt.IsZero() {
			created = st.SubmittedAt
		}
		task = &a2aTask{id: taskID, created: created}
		d.taskOrder = append(d.taskOrder, taskID)
		for len(d.taskOrder) > a2aMaxTasks {
			d.evictOldestTaskLocked(task)
		}
		d.tasks[taskID] = task
	}
	task.caller, task.contextID, task.key = caller, contextID, key
	task.recovered = true
	task.updated = time.Now()
	if canceled {
		task.cancelPublished = true
	}
	if task.lineID == "" && st.StatusMsgID != "" {
		// The rolling line the relay edits, so its edits move the task on
		// and its deliverable posts as a post, not as the line.
		task.lineID = st.StatusMsgID
	}
	if !task.terminal {
		// What the relay told this door since the handover, a stub with its
		// terminal, stays; otherwise the fold's word is taken.
		task.state = state
		if st.Final {
			task.terminal = true
			task.source = st.TerminalSource
			task.reason = truncateRunes(st.Reason, injectMaxEntryBytes)
		}
	}
	if st.Final && !canceled && state == lib.StateCompleted && !task.delivered && st.Result != "" {
		result := st.Result
		if len(result) > a2aMaxResultBytes {
			task.resultCutFrom = len(result)
			result = truncateRunes(result, a2aMaxResultBytes)
		}
		d.chargeLocked(task, len(result)-len(task.result))
		task.result, task.delivered = result, true
	}
	if state == lib.StateCanceled && task.cardStopText == "" && st.CardStopText != "" {
		// The canceled task's card-stop result, as TaskCardStop keeps it:
		// bounded like a deliverable, the part dropped when cut.
		text, part := st.CardStopText, st.CardStop
		if whole := len(text) + len(part.Data); whole > a2aMaxResultBytes {
			task.resultCutFrom = whole
			text, part = truncateRunes(text, a2aMaxResultBytes), nil
		}
		task.cardStopText, task.cardStop = text, part
		size := len(text)
		if part != nil {
			size += len(part.Data)
		}
		d.chargeLocked(task, size)
	}
	conv := d.conversationLocked(key)
	if conv.caller == "" {
		conv.caller, conv.contextID = caller, contextID
	}
	// Not added to conv.tasks: that log is what a waiting send reads its own
	// turn's task from, by position, and a read must not hand it this one.
	// The link the relay's posts and edits follow. An active pointer left by
	// an eviction (no longer the held task) or by a task that ended is no
	// link to keep, as activeTaskOf and liveLocked read it.
	if !task.terminal && (conv.active == nil || conv.active.terminal || d.tasks[conv.active.id] != conv.active) {
		conv.active = task
	}
	d.enforceBudgetLocked(task)
	return d.tasks[taskID] == task
}

// heldOrRecovered is taskFor, falling back to recoverTask on a miss.
func (d *A2ADoor) heldOrRecovered(ctx context.Context, taskID, caller string) (*a2aTask, bool) {
	if task, ok := d.taskFor(taskID, caller); ok {
		return task, true
	}
	if !d.recoverTask(ctx, taskID, caller) {
		return nil, false
	}
	return d.taskFor(taskID, caller)
}
