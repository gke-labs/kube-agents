package gateway

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// seedProfileTask puts a conversation holding a top-level task to the
// `cluster` profile, asked from backend, submitted age ago, with a status
// line (msgID) and relay state still at submitted when active.
func seedProfileTask(t *testing.T, r *rig, conv, taskID, msgID, backend string, age time.Duration) *SessionRecord {
	t.Helper()
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-" + taskID, Kind: "dm", LastActivity: time.Now().UTC(), Addressee: "cluster",
		ActiveTask: &ActiveTask{TaskID: taskID, CorrelationID: "corr-" + taskID, Ask: "check the cluster",
			SubmittedAt: time.Now().Add(-age), StatusMsgID: msgID},
		Tasks: []TaskRef{{ID: taskID, Addressee: "cluster", Tier: "read", CorrelationID: "corr-" + taskID,
			Requester: &TaskRequester{Backend: backend, Subject: "s"}, StartedAt: time.Now().Add(-age).UTC()}},
	}
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	r.g.mu.Lock()
	r.g.relays[taskID] = &relayState{}
	r.g.mu.Unlock()
	return rec
}

// publishProfileStatus puts state on a `cluster` task's events subject, as
// its profile worker does.
func publishProfileStatus(t *testing.T, r *rig, rec *SessionRecord, taskID string, state lib.TaskState, final bool) {
	t.Helper()
	payload, err := messagePayload("seeded", taskID, rec.ContextID)
	if err != nil {
		t.Fatal(err)
	}
	origin, err := lib.NewMessageEnvelope(gatewayParty, taskID, rec.ContextID,
		"corr-"+taskID, payload, lib.WithTo(lib.Party{Session: "cluster"}))
	if err != nil {
		t.Fatal(err)
	}
	if err := r.execFor(t, origin, "cluster").PublishStatus(context.Background(), state, final); err != nil {
		t.Fatal(err)
	}
}

func queuedEdits(a *fakeAdapter, msgID string) []string {
	var out []string
	for _, e := range a.editsOf(msgID) {
		if strings.Contains(e, "**queued**") {
			out = append(out, e)
		}
	}
	return out
}

// A profile already running its concurrency's worth of tasks: the new
// task's line says so, in place, with the limit; the record carries the mark
// and the relay keeps its submitted render off the line.
func TestAProfileAtItsLimitSaysSoOnTheNewTasksLine(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Concurrency: 1})
	running := seedProfileTask(t, r, "console:full/running", "task-running", "msg-running", consoleBackend, time.Minute)
	publishProfileStatus(t, r, running, "task-running", lib.StateWorking, false)
	seedProfileTask(t, r, "console:full/new", "task-new", "msg-new", consoleBackend, 0)

	r.g.noticeProfileFull("console:full/new", "task-new", "", "cluster", false, 1)
	got := queuedEdits(r.adapter, "msg-new")
	if len(got) != 1 || got[0] != profileFullNotice("cluster", 1) {
		t.Fatalf("edits = %q, want the at-limit notice", got)
	}
	if !strings.Contains(got[0], "the cluster agent already has as many requests as it takes at once (1)") ||
		strings.Contains(got[0], "starts") || strings.Contains(got[0], "task-") {
		t.Fatalf("notice = %q, want plain words naming the agent and no id", got[0])
	}
	rec, _ := r.g.reg.Get(ctx, "console:full/new")
	if rec.ActiveTask.ProfileFullAt.IsZero() {
		t.Fatal("the record has no ProfileFullAt mark, so the waiting notice would replace the line")
	}
	r.g.mu.Lock()
	shown := r.g.relays["task-new"].busyShown
	r.g.mu.Unlock()
	if !shown {
		t.Fatal("busyShown not set, so the relay's submitted render would replace the notice")
	}
	if len(r.adapter.postTexts()) != 0 {
		t.Fatalf("the notice was posted: %q", r.adapter.postTexts())
	}
	if got := profileFullNotice("cluster", 3); !strings.Contains(got, "as it takes at once (3)") {
		t.Fatalf("plural notice = %q", got)
	}
}

// Below the limit nothing is shown; an ended task (a terminal on its
// stream) and one that never started (empty past the grace) don't count.
func TestTheAtLimitCountLeavesOutEndedAndNeverStartedTasks(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Concurrency: 2})
	ended := seedProfileTask(t, r, "console:count/ended", "task-ended", "msg-ended", consoleBackend, time.Minute)
	publishProfileStatus(t, r, ended, "task-ended", lib.StateCompleted, true)
	seedProfileTask(t, r, "console:count/stale", "task-stale", "msg-stale", consoleBackend, defaultFirstEventGrace+time.Minute)
	waiting := seedProfileTask(t, r, "console:count/waiting", "task-waiting", "msg-waiting", consoleBackend, time.Second)
	_ = waiting // inside the grace with nothing on it: a task waiting ahead, counted
	seedProfileTask(t, r, "console:count/new", "task-new", "msg-new", consoleBackend, 0)

	n, err := r.g.profileOutstanding(context.Background(), "cluster", "task-new", false, 2)
	if err != nil || n != 1 {
		t.Fatalf("outstanding = %d, %v; want 1 (the waiting one)", n, err)
	}
	r.g.noticeProfileFull("console:count/new", "task-new", "", "cluster", false, 2)
	if got := queuedEdits(r.adapter, "msg-new"); len(got) != 0 {
		t.Fatalf("a profile below its limit got the notice: %q", got)
	}
}

// The limit is per kind: a delegated child has its own durable and its own
// share of the dispatcher's reserve, so a running top-level task doesn't
// fill a child's slot, and a running child does.
func TestTheAtLimitCountIsPerKind(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	top := seedProfileTask(t, r, "console:kind/top", "task-top", "msg-top", consoleBackend, time.Minute)
	publishProfileStatus(t, r, top, "task-top", lib.StateWorking, false)
	seedWaitingChild(t, r, "discord:kind/new-child", "task-new-child", "msg-new-child", "read", "discord", 0)

	r.g.noticeProfileFull("discord:kind/new-child", "task-new-child", "", "cluster", true, 1)
	if got := queuedEdits(r.adapter, "msg-new-child"); len(got) != 0 {
		t.Fatalf("a running top-level task filled a child's slot: %q", got)
	}
	if n, err := r.g.profileOutstanding(ctx, "cluster", "task-new-child", true, 1); err != nil || n != 0 {
		t.Fatalf("children outstanding = %d, %v; want 0", n, err)
	}

	seedWaitingChild(t, r, "discord:kind/old-child", "task-old-child", "msg-old-child", "read", "discord", time.Second)
	r.g.noticeProfileFull("discord:kind/new-child", "task-new-child", "", "cluster", true, 1)
	got := queuedEdits(r.adapter, "msg-new-child")
	if len(got) != 1 || got[0] != profileFullNotice("cluster", 1) {
		t.Fatalf("edits = %q, want the at-limit notice with no delegation note, a child already waiting", got)
	}
}

// A card with no concurrency (an operator that predates the field) starts
// no check; a door conversation, or a task that isn't a profile's, isn't a
// candidate.
func TestNoAtLimitCheckWithoutConcurrencyOrOnADoor(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	started := make(chan string, 4)
	r.g.beforeProfileFullCount = func(taskID string) { started <- taskID }
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster"})
	rec := seedProfileTask(t, r, "console:none/new", "task-none", "msg-none", consoleBackend, 0)
	r.g.queueProfileFullCheck(rec, "task-none")
	door := seedProfileTask(t, r, "inject:none/new", "task-door", "msg-door", injectBackend, 0)
	if _, ok := profileFullCandidate(door, "task-door"); ok {
		t.Fatal("an inject-door task is a candidate: the door reads its line as data")
	}
	plain := seedProfileTask(t, r, "console:none/plain", "task-plain", "msg-plain", consoleBackend, 0)
	plain.Tasks[0].Tier = ""
	if _, ok := profileFullCandidate(plain, "task-plain"); ok {
		t.Fatal("a task with no tier (not a profile's) is a candidate")
	}
	select {
	case id := <-started:
		t.Fatalf("a check started for %s with no concurrency on the card", id)
	case <-time.After(300 * time.Millisecond):
	}
}

// A check that would need more reads than its cap gives no notice rather
// than a slow one, and so does one whose stream reads fail.
func TestAnAtLimitCheckThatCantAnswerShowsNothing(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	for i := range profileFullReadCap + 1 {
		seedProfileTask(t, r, fmt.Sprintf("console:cap/%d", i), fmt.Sprintf("task-cap-%d", i), "", consoleBackend, time.Second)
	}
	seedProfileTask(t, r, "console:cap/new", "task-new", "msg-new", consoleBackend, 0)
	if _, err := r.g.profileOutstanding(ctx, "cluster", "task-new", false, profileFullReadCap+5); err != errProfileFullReadCap {
		t.Fatalf("err = %v, want the read cap", err)
	}
	r.g.noticeProfileFull("console:cap/new", "task-new", "", "cluster", false, profileFullReadCap+5)
	if got := queuedEdits(r.adapter, "msg-new"); len(got) != 0 {
		t.Fatalf("a check past its read cap showed the notice: %q", got)
	}

	// The stream gone: every read fails, and nothing is shown.
	if err := r.client.JetStream().DeleteStream(ctx, lib.TasksStream); err != nil {
		t.Fatal(err)
	}
	if _, err := r.g.profileOutstanding(ctx, "cluster", "task-new", false, 1); err == nil {
		t.Fatal("a count with no stream to read answered")
	}
	r.g.noticeProfileFull("console:cap/new", "task-new", "", "cluster", false, 1)
	if got := queuedEdits(r.adapter, "msg-new"); len(got) != 0 {
		t.Fatalf("a check whose reads failed showed the notice: %q", got)
	}
}

// One notice per task: with the at-limit notice on a delegated child's
// line, the waiting notice leaves it there, and the grace still closes it.
func TestTheAtLimitNoticeKeepsTheWaitingNoticeOffItsLine(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	conv := "discord:g1/full-child"
	rec := seedWaitingChild(t, r, conv, "task-full-child", "msg-full-child", "read", "discord", waitingNoticeAfter+10*time.Second)
	rec.ActiveTask.ProfileFullAt = time.Now().UTC()
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.g.reapOnce(ctx)
	if got := waitingEdits(r.adapter, "msg-full-child"); len(got) != 0 {
		t.Fatalf("the waiting notice replaced the at-limit notice: %q", got)
	}
	rec, _ = r.g.reg.Get(ctx, conv)
	rec.ActiveTask.SubmittedAt = time.Now().Add(-(defaultFirstEventGrace + time.Minute))
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.g.reapOnce(ctx)
	edits := r.adapter.editsOf("msg-full-child")
	if len(edits) == 0 || !strings.Contains(edits[len(edits)-1], "**didn't start**") {
		t.Fatalf("edits = %q, want the grace to close the line in place", edits)
	}
	if got := noticePosts(r.adapter, "task-full-child"); len(got) != 0 {
		t.Fatalf("the grace posted its notice beside the line: %q", got)
	}
}

// The check runs off the submit path: a console turn to a profile is
// submitted and its record written while the count hasn't started, and the
// notice lands once it runs.
func TestTheSubmitReturnsBeforeTheAtLimitCount(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	ctx := context.Background()
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Concurrency: 1})
	release := make(chan struct{})
	entered := make(chan string, 1)
	done := make(chan string, 1)
	r.g.beforeProfileFullCount = func(taskID string) { entered <- taskID; <-release }
	r.g.profileFullDone = func(taskID string) { done <- taskID }

	// One chat task already running.
	busy := "console:tab-full-busy"
	first := profileTurn(busy, "chat", nil)
	first.Backend, first.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- first
	origin := submissionOn(t, r, "chat")
	select {
	case <-entered:
	case <-time.After(10 * time.Second):
		t.Fatal("no at-limit check started for a profile task submitted from the console")
	}
	release <- struct{}{}
	<-done
	if err := r.execFor(t, origin, "chat").PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}

	conv := "console:tab-full-new"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID, turn.MessageID = consoleBackend, consoleAuthor, "m-full-new"
	r.adapter.inbox <- turn
	var newTask string
	select {
	case newTask = <-entered:
	case <-time.After(10 * time.Second):
		t.Fatal("no at-limit check started for the second task")
	}
	// The count is held: the turn has finished anyway, its record written.
	rec := waitForRecord(t, r, conv, "the second turn's record", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && rec.ActiveTask.TaskID == newTask
	})
	if !rec.ActiveTask.ProfileFullAt.IsZero() {
		t.Fatal("the notice landed before its count ran")
	}
	close(release)
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the at-limit check never finished")
	}
	waitForRecord(t, r, conv, "the at-limit mark", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && !rec.ActiveTask.ProfileFullAt.IsZero()
	})
	if got := queuedEdits(r.adapter, rec.ActiveTask.StatusMsgID); len(got) != 1 {
		t.Fatalf("edits on the second task's line = %q, want the one at-limit notice", got)
	}
}

// The dispatcher's hold notice and the at-limit notice on one line don't
// flap: a hold notice already shown keeps the at-limit notice off; one that
// arrives after the at-limit notice replaces it; and the task's start moves
// the line on from either.
func TestTheHoldNoticeAndTheAtLimitNoticeDontFlap(t *testing.T) {
	t.Parallel()
	for _, holdFirst := range []bool{true, false} {
		r := startCutoffRig(t, time.Now().Add(-time.Minute))
		r.g.profiles.put(cutoffProfileAddressee, &lib.AgentCard{Name: cutoffProfileAddressee, Concurrency: 1})
		conv := "console:hold-full"
		rec := cutoffRecord(conv, cutoffProfileAddressee, cutoffProfileTask, false)
		rec.ActiveTask.StatusMsgID = "line-hold-full"
		rec.Tasks[0].Requester = &TaskRequester{Backend: consoleBackend, Subject: "s"}
		other := cutoffRecord("console:hold-full-other", cutoffProfileAddressee, "task-other", false)
		r.putRecord(t, rec)
		r.putRecord(t, other)
		r.g.mu.Lock()
		r.g.relays[cutoffProfileTask] = &relayState{}
		r.g.mu.Unlock()
		supervisor := lib.ProfileSupervisorSubject(cutoffProfileAddressee, cutoffProfileTask)
		events := lib.TaskEventsSubject(cutoffProfileAddressee, cutoffProfileTask)
		last := func() string {
			edits := r.adapter.editsOf("line-hold-full")
			if len(edits) == 0 {
				return ""
			}
			return edits[len(edits)-1]
		}
		if holdFirst {
			relayOne(r, conv, supervisor, holdNotice(t, cutoffProfileTask), 901)
			waitFor(t, "the hold notice on the line", func() bool { return last() == "⏳ "+holdNoticeText })
			r.g.noticeProfileFull(conv, cutoffProfileTask, "", cutoffProfileAddressee, false, 1)
			if got := last(); got != "⏳ "+holdNoticeText {
				t.Fatalf("hold first: the at-limit notice replaced the hold notice: %q", got)
			}
		} else {
			r.g.noticeProfileFull(conv, cutoffProfileTask, "", cutoffProfileAddressee, false, 1)
			if got := last(); got != profileFullNotice(cutoffProfileAddressee, 1) {
				t.Fatalf("at-limit first: line = %q, want the at-limit notice", got)
			}
			relayOne(r, conv, supervisor, holdNotice(t, cutoffProfileTask), 901)
			waitFor(t, "the later hold notice on the line", func() bool { return last() == "⏳ "+holdNoticeText })
		}
		n := len(r.adapter.editsOf("line-hold-full"))
		if n > 2 {
			t.Fatalf("holdFirst=%v: %d edits before the start, want at most two: %q", holdFirst, n, r.adapter.editsOf("line-hold-full"))
		}
		relayOne(r, conv, events, executorStatus(t, cutoffProfileTask, lib.StateWorking), 902)
		waitFor(t, "the start moving the line on", func() bool {
			got := last()
			return got != "" && !strings.Contains(got, "⏳")
		})
	}
}

// The reread under the lock: a record that moved on to another task, or a
// line already past submitted, takes no at-limit edit.
func TestTheAtLimitEditNeedsTheTaskStillOnItsSubmittedLine(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	running := seedProfileTask(t, r, "console:reread/running", "task-running", "msg-running", consoleBackend, time.Minute)
	publishProfileStatus(t, r, running, "task-running", lib.StateWorking, false)

	moved := seedProfileTask(t, r, "console:reread/moved", "task-moved", "msg-moved", consoleBackend, 0)
	moved.ActiveTask.TaskID = "task-later"
	if err := r.g.reg.Put(ctx, moved); err != nil {
		t.Fatal(err)
	}
	r.g.noticeProfileFull("console:reread/moved", "task-moved", "", "cluster", false, 1)
	if got := queuedEdits(r.adapter, "msg-moved"); len(got) != 0 {
		t.Fatalf("a record that moved on to another task got the notice: %q", got)
	}

	seedProfileTask(t, r, "console:reread/working", "task-working", "msg-working", consoleBackend, 0)
	r.g.mu.Lock()
	r.g.relays["task-working"].state = lib.StateWorking
	r.g.mu.Unlock()
	r.g.noticeProfileFull("console:reread/working", "task-working", "", "cluster", false, 1)
	if got := queuedEdits(r.adapter, "msg-working"); len(got) != 0 {
		t.Fatalf("a line already past submitted got the notice: %q", got)
	}
}

// The count reads the newest entries first and stops at the limit, so a
// week of older history behind a running task never spends the read cap.
func TestTheAtLimitCountReadsNewestFirstAndStopsAtTheLimit(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	for i := range profileFullReadCap + 5 {
		// Old and never started: each costs a read, and none counts.
		seedProfileTask(t, r, fmt.Sprintf("console:aa-old-%02d", i), fmt.Sprintf("task-old-%02d", i), "",
			consoleBackend, defaultFirstEventGrace+time.Hour)
	}
	// Last in key order, newest by submission.
	running := seedProfileTask(t, r, "console:zz-running", "task-zz-running", "", consoleBackend, time.Second)
	publishProfileStatus(t, r, running, "task-zz-running", lib.StateWorking, false)
	n, err := r.g.profileOutstanding(ctx, "cluster", "task-new", false, 1)
	if err != nil || n != 1 {
		t.Fatalf("outstanding = %d, %v; want 1 from the newest entry, read first", n, err)
	}
}

// A line edit that fails takes the mark off again, so the waiting notice
// isn't kept off a line that never got the at-limit notice.
func TestAFailedAtLimitEditTakesItsMarkOff(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	running := seedProfileTask(t, r, "console:fail/running", "task-running", "msg-running", consoleBackend, time.Minute)
	publishProfileStatus(t, r, running, "task-running", lib.StateWorking, false)
	seedProfileTask(t, r, "console:fail/new", "task-new", "msg-new", consoleBackend, 0)
	r.adapter.mu.Lock()
	r.adapter.failEdits = 1
	r.adapter.mu.Unlock()
	r.g.noticeProfileFull("console:fail/new", "task-new", "", "cluster", false, 1)
	rec, _ := r.g.reg.Get(ctx, "console:fail/new")
	if !rec.ActiveTask.ProfileFullAt.IsZero() {
		t.Fatal("the mark stayed after the edit failed, so the waiting notice would skip this line")
	}
}

// A profile turn whose submission never reached the bus is over: its entry
// is marked ended, so the at-limit count doesn't take it for a request
// waiting ahead of the next one.
func TestAProfileTurnThatNeverReachedTheBusIsNotCounted(t *testing.T) {
	t.Parallel()
	r := startProfileRigWithLogs(t)
	ctx := context.Background()
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Concurrency: 1})
	closeProfileSubmissions(t, r.url)
	conv := "console:tab-nobus"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- turn
	waitFor(t, "the publish failure", loggedContaining(r, "task publish failed"))
	// The turn's last write carries the mark; waiting on the mark itself,
	// not on the entry's first appearance, doesn't race that write.
	waitForRecord(t, r, conv, "the failed turn's entry marked ended", func(rec *SessionRecord) bool {
		return len(rec.Tasks) > 0 && rec.Tasks[len(rec.Tasks)-1].TerminalObserved
	})
	if n, err := r.g.profileOutstanding(ctx, "chat", "task-next", false, 1); err != nil || n != 0 {
		t.Fatalf("outstanding = %d, %v; want 0", n, err)
	}
}

// heldChildRecord is a single delegated child of the cutoff rig's profile,
// on conv, its line msgID, submitted age ago, with nothing on its stream.
func heldChildRecord(conv, taskID, msgID string, age time.Duration) *SessionRecord {
	parent := "parent-" + taskID
	return &SessionRecord{
		Key: conv, ContextID: "ctx-" + taskID, Kind: "group", LastActivity: time.Now().UTC(),
		BusSession: "chat-otter-1", Addressee: "chat-otter-1",
		ActiveTask: &ActiveTask{TaskID: taskID, CorrelationID: "corr-" + taskID,
			Ask: "check the cluster", SubmittedAt: time.Now().Add(-age), StatusMsgID: msgID,
			LineNote: fmt.Sprintf(delegatedProfileLineNote, cutoffProfileAddressee)},
		Tasks: []TaskRef{
			{ID: parent, Addressee: "chat-otter-1", Requester: &TaskRequester{Backend: "discord", Subject: "s"}},
			{ID: taskID, Addressee: cutoffProfileAddressee, Tier: "read", Role: taskRoleChild, ParentTaskID: parent,
				CorrelationID: "corr-" + taskID, StartedAt: time.Now().Add(-age).UTC()},
		},
	}
}

// All three queue notices on one delegated child's line, in the agreed
// order (hold, then at-limit, then waiting): the at-limit notice lands
// first, the dispatcher's hold notice replaces it, neither the at-limit
// check nor the waiting scan puts its own back, and at the grace the line
// is closed in place with no separate post.
func TestTheThreeQueueNoticesShareOneLine(t *testing.T) {
	t.Parallel()
	r := startCutoffRig(t, time.Now().Add(-time.Minute))
	ctx := context.Background()
	r.g.profiles.put(cutoffProfileAddressee, &lib.AgentCard{Name: cutoffProfileAddressee, Concurrency: 1})
	conv, task, line := "discord:g1/three-notices", "task-three-notices", "line-three-notices"
	r.putRecord(t, heldChildRecord(conv, task, line, waitingNoticeAfter+10*time.Second))
	r.putRecord(t, heldChildRecord("discord:g1/three-notices-other", "task-three-other", "line-other", time.Second))
	r.g.mu.Lock()
	r.g.relays[task] = &relayState{}
	r.g.mu.Unlock()
	last := func() string {
		edits := r.adapter.editsOf(line)
		if len(edits) == 0 {
			return ""
		}
		return edits[len(edits)-1]
	}

	r.g.noticeProfileFull(conv, task, "", cutoffProfileAddressee, true, 1)
	if got := last(); got != profileFullNotice(cutoffProfileAddressee, 1) {
		t.Fatalf("line = %q, want the at-limit notice first", got)
	}
	relayOne(r, conv, lib.ProfileSupervisorSubject(cutoffProfileAddressee, task), holdNotice(t, task), 951)
	waitFor(t, "the hold notice replacing the at-limit notice", func() bool {
		return strings.HasPrefix(last(), "⏳ "+holdNoticeText)
	})
	held := len(r.adapter.editsOf(line))

	r.g.noticeProfileFull(conv, task, "", cutoffProfileAddressee, true, 1)
	r.g.reapOnce(ctx) // the waiting pass
	if n := len(r.adapter.editsOf(line)); n != held {
		t.Fatalf("the at-limit check or the waiting scan edited the held line again: %q", r.adapter.editsOf(line)[held:])
	}

	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil {
		t.Fatal(err)
	}
	rec.ActiveTask.SubmittedAt = time.Now().Add(-(r.g.cfg.FirstEventGrace + time.Minute))
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.g.reapOnce(ctx) // the grace
	if got := last(); strings.Contains(got, "⏳") || !strings.Contains(got, "**didn't start**") {
		t.Fatalf("the line at the grace = %q, want it closed in place", got)
	}
	if posts := noticePosts(r.adapter, task); len(posts) != 0 {
		t.Fatalf("the grace posted the never-started notice beside the closed line: %q", posts)
	}
}
