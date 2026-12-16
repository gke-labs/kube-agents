package mcp

import (
	"fmt"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// statusEvents is an Events with the named conversations tokens watched.
func statusEvents(t *testing.T, tokens ...string) *Events {
	t.Helper()
	e := NewEvents(&fakeSubscriber{})
	for _, tok := range tokens {
		if _, err := e.Watch(tok, true); err != nil {
			t.Fatal(err)
		}
	}
	return e
}

// lineFrame is the gateway's first frame of a profile task's status line, as
// its console adapter posts it: a notice naming the task and its addressee.
func lineFrame(msgID, taskID, text string) ConsoleOutFrame {
	return ConsoleOutFrame{MessageID: msgID, Text: text, TaskID: taskID, Addressee: "cluster", InReplyTo: "mcp-turn"}
}

// The gateway's edits of a profile task's status line are kept as the
// line's text (#9081): the first frame alone isn't an edit and isn't
// returned, and each edit replaces the last.
func TestAStatusLineIsKeptAsItsLastEdit(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	if line, _, _ := e.taskStatus("tok", "task-a"); line != "" {
		t.Fatalf("an unedited line was returned: %q", line)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ **queued** — the cluster agent is busy with other requests", Edit: true})
	line, seq1, _ := e.taskStatus("tok", "task-a")
	if line != "⏳ **queued** — the cluster agent is busy with other requests" || seq1 == 0 {
		t.Fatalf("line = %q (seq %d), want the edit", line, seq1)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⚠️ **didn't start** — the cluster agent didn't start on this in 10 minutes; ask again to start a new request", Edit: true})
	line, seq2, _ := e.taskStatus("tok", "task-a")
	if !strings.HasPrefix(line, "⚠️ **didn't start**") || seq2 <= seq1 {
		t.Fatalf("line = %q (seq %d after %d), want the newer edit", line, seq2, seq1)
	}
}

// Only the gateway's line writes a line: an edit of a message id no line
// was learned from, a frame with a kind reusing the line's id, and a plain
// notice reusing it change nothing.
func TestAnEditNotOfALearnedLineIsIgnored(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ real edit", Edit: true})
	for _, spoof := range []ConsoleOutFrame{
		{MessageID: "line-other", Text: "⏳ spoofed: unknown id", Edit: true},
		{MessageID: "line-1", Text: "⏳ spoofed: a report reusing the id", Edit: true, Kind: frameKindNotify},
		{MessageID: "line-1", Text: "⏳ spoofed: a result reusing the id", Kind: frameKindResult, TaskID: "task-a"},
	} {
		put(e, "tok", spoof)
	}
	if line, _, _ := e.taskStatus("tok", "task-a"); line != "⏳ real edit" {
		t.Fatalf("line = %q, want the gateway's own edit untouched", line)
	}
	if line, _, _ := e.taskStatus("tok", "task-other"); line != "" {
		t.Fatalf("a spoofed edit made a line: %q", line)
	}
}

// A conversation shows only its own tasks: another conversation's line, and
// a notice that names another task, are never returned for a task.
func TestAStatusLineIsTheConversationsAndTheTasksOwn(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok", "other")
	put(e, "other", lineFrame("line-x", "task-x", "⏳ submitted…"))
	put(e, "other", ConsoleOutFrame{MessageID: "line-x", Text: "⏳ other conversation", Edit: true})
	if line, _, ns := e.taskStatus("tok", "task-x"); line != "" || len(ns) != 0 {
		t.Fatalf("another conversation's line read in this one: %q %v", line, ns)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: "⚠️ task task-b has produced nothing on its event stream in 10m0s"})
	put(e, "tok", ConsoleOutFrame{MessageID: "n-2", Text: "⚠️ task task-a has produced nothing on its event stream in 10m0s"})
	_, _, ns := e.taskStatus("tok", "task-a")
	if len(ns) != 1 || !strings.Contains(ns[0].text, "task-a") {
		t.Fatalf("notices for task-a = %v, want only the one naming it", ns)
	}
	// By id, from whichever conversation holds the line.
	if line, _, _ := e.taskStatusAnywhere("task-x"); line != "⏳ other conversation" {
		t.Fatalf("taskStatusAnywhere = %q", line)
	}
}

// The bounds: at most maxStatusLines lines and maxLateNotices notices per
// conversation, the oldest going first, and each text cut at
// maxStatusTextRunes.
func TestStatusLinesAndNoticesAreBounded(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	for i := range maxStatusLines + 3 {
		id := fmt.Sprintf("task-%02d", i)
		put(e, "tok", lineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "⏳ queued " + id, Edit: true})
	}
	for i := range maxLateNotices + 3 {
		put(e, "tok", ConsoleOutFrame{MessageID: fmt.Sprintf("n-%d", i), Text: fmt.Sprintf("notice %d task-00", i)})
	}
	put(e, "tok", lineFrame("line-long", "task-long", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-long", Text: "⏳ " + strings.Repeat("x", maxStatusTextRunes*2), Edit: true})
	e.mu.Lock()
	l := e.logs["tok"]
	lines, notices := len(l.lines), len(l.notices)
	e.mu.Unlock()
	if lines != maxStatusLines || notices != maxLateNotices {
		t.Fatalf("kept %d lines and %d notices, want %d and %d", lines, notices, maxStatusLines, maxLateNotices)
	}
	if line, _, _ := e.taskStatus("tok", "task-00"); line != "" {
		t.Fatalf("the oldest line wasn't the one dropped: %q", line)
	}
	if line, _, _ := e.taskStatus("tok", "task-long"); !strings.HasSuffix(line, textShortened) ||
		len([]rune(strings.TrimSuffix(line, textShortened))) != maxStatusTextRunes {
		t.Fatalf("a long line was kept as %d runes, want %d and the cut mark", len([]rune(line)), maxStatusTextRunes)
	}
	if maxStatusLines != 32 || maxLateNotices != 16 || maxStatusTextRunes != 512 || maxStatusBytesTotal != 4<<20 {
		t.Fatalf("the bounds moved: %d lines, %d notices, %d runes, %d bytes", maxStatusLines, maxLateNotices, maxStatusTextRunes, maxStatusBytesTotal)
	}
}

// What a step shows of them (statusNoticesLocked): a waiting line once, a
// notice naming the task once, and nothing for a working line.
func TestAStepShowsAWaitingLineAndANoticeOnce(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	st := &taskStepState{token: "tok"}
	root := TaskRef{Addressee: "cluster", TaskID: "task-a"}
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	if got := b.statusNoticesLocked(st, root); len(got) != 0 {
		t.Fatalf("an unedited line was shown: %q", got)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ **queued** — the cluster agent is busy with other requests", Edit: true})
	got := b.statusNoticesLocked(st, root)
	if len(got) != 1 || got[0] != "⏳ **queued** — the cluster agent is busy with other requests" {
		t.Fatalf("step notices = %q, want the queued line once", got)
	}
	if got := b.statusNoticesLocked(st, root); len(got) != 0 {
		t.Fatalf("the same line was shown again: %q", got)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: "⚠️ task task-a has produced nothing on its event stream in 10m0s"})
	if got := b.statusNoticesLocked(st, root); len(got) != 1 || !strings.Contains(got[0], "produced nothing") {
		t.Fatalf("step notices = %q, want the late notice once", got)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⚙️ **working**", Edit: true})
	if got := b.statusNoticesLocked(st, root); len(got) != 0 {
		t.Fatalf("a working line was shown: %q", got)
	}
}

// A line rewritten lately is kept over older ones when the log is full, and
// a repeat of a line's first frame doesn't hide its edit.
func TestTheLeastRecentlyWrittenLineGoesFirst(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-root", Text: "⏳ queued root", Edit: true})
	for i := range maxStatusLines - 1 {
		id := fmt.Sprintf("task-%02d", i)
		put(e, "tok", lineFrame("line-"+id, id, "⏳ submitted…"))
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-root", Text: "⏳ still queued root", Edit: true})
	put(e, "tok", lineFrame("line-new", "task-new", "⏳ submitted…"))
	if line, _, _ := e.taskStatus("tok", "task-root"); line != "⏳ still queued root" {
		t.Fatalf("the lately rewritten root line was dropped: %q", line)
	}
	e.mu.Lock()
	before := len(e.logs["tok"].lines)
	e.mu.Unlock()
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	if line, _, _ := e.taskStatus("tok", "task-root"); line != "⏳ still queued root" {
		t.Fatalf("a repeated first frame hid the edit: %q", line)
	}
	e.mu.Lock()
	after := len(e.logs["tok"].lines)
	e.mu.Unlock()
	if after != before {
		t.Fatalf("a repeated first frame changed the lines kept: %d, was %d", after, before)
	}
}

// Across conversations, lines and notices hold at most maxStatusBytesTotal:
// past it an older write in any conversation goes to make room, one that
// alone is past it isn't kept, and a removed conversation gives its bytes
// back.
func TestStatusBytesAreBoundedAcrossConversations(t *testing.T) {
	t.Setenv(swapsPackageStateEnv, "1")
	old := maxStatusBytesTotal
	maxStatusBytesTotal = 200
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "b")
	put(e, "a", ConsoleOutFrame{MessageID: "n-1", Text: strings.Repeat("a", 150) + " task-x"})
	put(e, "b", ConsoleOutFrame{MessageID: "n-2", Text: strings.Repeat("b", 150) + " task-y"})
	if _, _, ns := e.taskStatus("b", "task-y"); len(ns) != 1 {
		t.Fatalf("a notice that fits once the oldest goes wasn't kept: %v", ns)
	}
	if _, _, ns := e.taskStatus("a", "task-x"); len(ns) != 0 {
		t.Fatalf("the oldest notice wasn't the one that made room: %v", ns)
	}
	put(e, "a", ConsoleOutFrame{MessageID: "n-big", Text: strings.Repeat("a", 250) + " task-x"})
	if _, _, ns := e.taskStatus("b", "task-y"); len(ns) != 1 {
		t.Fatalf("a notice past the total on its own pushed out another: %v", ns)
	}
	if _, _, ns := e.taskStatus("a", "task-x"); len(ns) != 0 {
		t.Fatalf("a notice past the total on its own was kept: %v", ns)
	}
	e.mu.Lock()
	e.removeLocked(e.logs["b"])
	freed := e.statusBytes
	e.mu.Unlock()
	if freed != 0 {
		t.Fatalf("a removed conversation kept %d status bytes", freed)
	}
	// A line is held to the same total: past it, the oldest notice goes.
	put(e, "a", ConsoleOutFrame{MessageID: "n-3", Text: strings.Repeat("a", 150) + " task-x"})
	put(e, "a", lineFrame("line-z", "task-z", "⏳ "+strings.Repeat("z", 100)))
	put(e, "a", ConsoleOutFrame{MessageID: "line-z", Text: "⏳ queued z", Edit: true})
	if line, _, _ := e.taskStatus("a", "task-z"); line != "⏳ queued z" {
		t.Fatalf("a line that fits once the oldest goes wasn't kept: %q", line)
	}
	if _, _, ns := e.taskStatus("a", "task-x"); len(ns) != 0 {
		t.Fatalf("the notice older than the line wasn't the one that made room: %v", ns)
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.statusBytes > maxStatusBytesTotal {
		t.Fatalf("status bytes %d past the total %d", e.statusBytes, maxStatusBytesTotal)
	}
}

// A total filled by one conversation's finished tasks doesn't keep another
// conversation from learning its waiting line: the least recently written
// settled line across every log goes to make room (#9386).
func TestAFullTotalStillKeepsAnotherConversationsLine(t *testing.T) {
	const fillTotal, fillTasks = 600, 17
	queued := "⏳ **queued** — the cluster agent is busy with other requests"
	old := maxStatusBytesTotal
	maxStatusBytesTotal = fillTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "b")
	for i := range fillTasks {
		id := fmt.Sprintf("task-a%02d", i)
		put(e, "a", lineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "a", ConsoleOutFrame{MessageID: "line-" + id, Text: "✅ **done**", Edit: true})
	}
	put(e, "a", ConsoleOutFrame{MessageID: "n-a", Text: "⚠️ task task-a00 has produced nothing on its event stream in 10m0s"})
	put(e, "b", lineFrame("line-b", "task-b", "⏳ submitted…"))
	put(e, "b", ConsoleOutFrame{MessageID: "line-b", Text: queued, Edit: true})
	if line, _, _ := e.taskStatus("b", "task-b"); line != queued {
		t.Fatalf("with the total full of another conversation's lines, task-b's line = %q, want %q", line, queued)
	}
	put(e, "b", ConsoleOutFrame{MessageID: "n-b", Text: "⚠️ task task-b has produced nothing on its event stream in 10m0s"})
	if _, _, ns := e.taskStatus("b", "task-b"); len(ns) != 1 {
		t.Fatalf("with the total full, task-b's notices = %v, want one", ns)
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.statusBytes > maxStatusBytesTotal {
		t.Fatalf("status bytes %d past the total %d", e.statusBytes, maxStatusBytesTotal)
	}
	held := 0
	for _, l := range e.logs {
		held += l.statusBytes
	}
	if held != e.statusBytes {
		t.Fatalf("logs hold %d status bytes, the total counts %d", held, e.statusBytes)
	}
	if slices.ContainsFunc(e.logs["a"].lines, func(sl statusLine) bool { return sl.taskID == "task-a00" }) {
		t.Fatalf("the oldest line, task-a00's, wasn't the one evicted")
	}
}

// A repeat of a line's first frame changes nothing: no second line, and the
// edit stays.
func TestARepeatedFirstFrameChangesNothing(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ queued", Edit: true})
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	e.mu.Lock()
	n := len(e.logs["tok"].lines)
	e.mu.Unlock()
	if line, _, _ := e.taskStatus("tok", "task-a"); n != 1 || line != "⏳ queued" {
		t.Fatalf("after a repeated first frame: %d lines, line %q; want 1 and the edit", n, line)
	}
}

// A plain task_control get of a profile turn's task that has nothing on its
// stream yet answers with the gateway's waiting line, as a queued task,
// instead of the bare not-found; another turn's line on the conversation
// isn't shown for it, and a working line isn't shown at all (#9081).
func TestAPlainGetOfAWaitingTaskShowsItsLine(t *testing.T) {
	t.Parallel()
	queued := "⏳ **queued** — the cluster agent is busy with other requests"
	// The root's stream stays empty, as a held or queued profile task's is.
	s, js, _, _ := turnServer(t, gatewayScenario{strayLine: true, profileHeld: true})
	res := callTool(t, s, ToolSendMessage, map[string]any{"text": "check the cluster", "addressee": "cluster", "wait_seconds": 2})
	if res.IsError {
		t.Fatalf("send = %+v", res)
	}
	m := regexp.MustCompile("token `(mcp[0-9a-f]+)`").FindStringSubmatch(res.Content[0].Text)
	if m == nil {
		t.Fatalf("no token in %q", res.Content[0].Text)
	}
	subj := fmt.Sprintf(consoleOutSubject, m[1])
	nc := js.Conn()
	_ = nc.Publish(subj, mustJSON(t, ConsoleOutFrame{MessageID: "s0", Text: "⏳ the other turn's line", Edit: true}))
	_ = nc.Publish(subj, mustJSON(t, ConsoleOutFrame{MessageID: "s1", Text: queued, Edit: true}))
	_ = nc.Flush()
	var got string
	deadline := time.Now().Add(10 * time.Second)
	for {
		r := callTool(t, s, ToolTaskControl, map[string]any{"action": "get", "task": "cluster/task-root1"})
		got = r.Content[0].Text
		if !r.IsError && strings.Contains(got, queued) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("no waiting line on a plain get; last = %+v", r)
		}
		time.Sleep(100 * time.Millisecond)
	}
	// The bridge's running-task shape (mcpbridge runningTaskRefRegex), so it
	// keeps the task's owner and a stop by task id reaches it.
	if !strings.HasPrefix(got, "Task `cluster/task-root1`: **queued** (still running") {
		t.Fatalf("answer %q doesn't open as a running task's get", got)
	}
	mustNotContain(t, got, "the other turn's line")
	// A line that doesn't say waiting adds nothing: the get is the bare
	// not-found again.
	_ = nc.Publish(subj, mustJSON(t, ConsoleOutFrame{MessageID: "s1", Text: "⚙️ **working**", Edit: true}))
	_ = nc.Flush()
	deadline = time.Now().Add(10 * time.Second)
	for {
		r := callTool(t, s, ToolTaskControl, map[string]any{"action": "get", "task": "cluster/task-root1"})
		if strings.Contains(r.Content[0].Text, "⚙️") {
			t.Fatalf("a working line was shown: %q", r.Content[0].Text)
		}
		if !strings.Contains(r.Content[0].Text, queued) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the queued line stayed after the working edit: %q", r.Content[0].Text)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// An edit alone past the total keeps the line's last text, so its later edits
// still find it; a notice naming no task isn't kept; and a step state with
// no conversation reads the task's own (#9081).
func TestStatusEdgeCases(t *testing.T) {
	t.Setenv(swapsPackageStateEnv, "1")
	old := maxStatusBytesTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-1", "task-a", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ q", Edit: true})
	e.mu.Lock()
	maxStatusBytesTotal = e.statusBytes + 5
	e.mu.Unlock()
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ " + strings.Repeat("x", 50), Edit: true})
	if line, _, _ := e.taskStatus("tok", "task-a"); line != "⏳ q" {
		t.Fatalf("an edit past the total lost the line: %q", line)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-1", Text: "⏳ r", Edit: true})
	if line, _, _ := e.taskStatus("tok", "task-a"); line != "⏳ r" {
		t.Fatalf("a later edit didn't find the line: %q", line)
	}
	maxStatusBytesTotal = old
	put(e, "tok", ConsoleOutFrame{MessageID: "n-0", Text: "⏳ submitted…"})
	e.mu.Lock()
	n := len(e.logs["tok"].notices)
	e.mu.Unlock()
	if n != 0 {
		t.Fatalf("a notice naming no task was kept (%d)", n)
	}
	b := &NATSBus{events: e}
	got := b.statusNoticesLocked(&taskStepState{}, TaskRef{Addressee: "cluster", TaskID: "task-a"})
	if len(got) != 1 || got[0] != "⏳ r" {
		t.Fatalf("a step state with no conversation showed %q, want the task's own line", got)
	}
}

// childLineFrame is the gateway's first frame of a delegated child's status
// line (#9238): its task and profile, and no inReplyTo, since only a
// top-level task's line names the turn that started it.
func childLineFrame(msgID, taskID, text string) ConsoleOutFrame {
	return ConsoleOutFrame{MessageID: msgID, Text: text, TaskID: taskID, Addressee: "cluster"}
}

// A delegated child's line, in the shape the gateway sends it (#9238), is
// learned under the child and readable by its task id, though no turn
// follows the child.
func TestADelegatedChildsLineIsLearnedAndReadableByID(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", childLineFrame("line-c", "task-child", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c", Text: "⏳ **waiting** — the cluster agent hasn't started on this yet", Edit: true})
	if line, _, _ := e.taskStatusAnywhere("task-child"); line != "⏳ **waiting** — the cluster agent hasn't started on this yet" {
		t.Fatalf("the child's line read by id = %q", line)
	}
}

// A full log drops a delegated child's line before a turn's own, however
// recently the turn's was written.
func TestAChildsLineIsDroppedBeforeATurnsOwn(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-root", Text: "⏳ queued root", Edit: true})
	for i := range maxStatusLines {
		id := fmt.Sprintf("task-c%02d", i)
		put(e, "tok", childLineFrame("line-"+id, id, "⏳ submitted…"))
	}
	if line, _, _ := e.taskStatus("tok", "task-root"); line != "⏳ queued root" {
		t.Fatalf("children's lines pushed out the turn's own: %q", line)
	}
	e.mu.Lock()
	n := len(e.logs["tok"].lines)
	e.mu.Unlock()
	if n != maxStatusLines {
		t.Fatalf("kept %d lines, want %d", n, maxStatusLines)
	}
}

// A child's line that arrives in a log full of turns' lines is kept, and
// its edit lands: the least recently written turn line goes instead.
func TestANewChildsLineIsKeptInALogFullOfTurns(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	for i := range maxStatusLines {
		id := fmt.Sprintf("task-r%02d", i)
		put(e, "tok", lineFrame("line-"+id, id, "⏳ submitted…"))
	}
	put(e, "tok", childLineFrame("line-child", "task-child", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-child", Text: "⏳ waiting child", Edit: true})
	if line, _, _ := e.taskStatusAnywhere("task-child"); line != "⏳ waiting child" {
		t.Fatalf("a new child's line in a full log = %q, want its edit", line)
	}
	if line, _, _ := e.taskStatus("tok", "task-r00"); line != "" {
		t.Fatalf("the oldest turn line stayed: %q", line)
	}
}

// A batch of children that arrives in a log full of finished turns keeps
// every child's waiting line: a line an edit moved past waiting goes first,
// and the log still holds maxStatusLines lines (#9547).
func TestABatchsWaitingChildrenOutlastFinishedLines(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	for i := range maxStatusLines {
		id := fmt.Sprintf("task-r%02d", i)
		put(e, "tok", lineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "✅ done", Edit: true})
	}
	for i := range 3 {
		id := fmt.Sprintf("task-c%d", i)
		put(e, "tok", childLineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "⏳ waiting " + id, Edit: true})
	}
	for i := range 3 {
		id := fmt.Sprintf("task-c%d", i)
		if line, _, _ := e.taskStatusAnywhere(id); line != "⏳ waiting "+id {
			t.Fatalf("child %s's line = %q, want its waiting edit", id, line)
		}
	}
	for i := range 3 {
		if line, _, _ := e.taskStatus("tok", fmt.Sprintf("task-r%02d", i)); line != "" {
			t.Fatalf("finished line task-r%02d stayed over a waiting child's: %q", i, line)
		}
	}
	if line, _, _ := e.taskStatus("tok", "task-r03"); line != "✅ done" {
		t.Fatalf("a finished line past the three dropped went too: %q", line)
	}
	e.mu.Lock()
	n := len(e.logs["tok"].lines)
	e.mu.Unlock()
	if n != maxStatusLines {
		t.Fatalf("kept %d lines, want the cap, %d", n, maxStatusLines)
	}
}

// A line no edit has rewritten yet isn't taken for finished, whatever its
// first frame says: its waiting edit may still come, so a full log of fresh
// turn lines drops a child's line first, as before, and the oldest turn's
// fresh line, whose first frame isn't a waiting one, still takes its edit.
func TestAFreshLineIsNotDroppedAsFinished(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	for i := range maxStatusLines - 1 {
		id := fmt.Sprintf("task-r%02d", i)
		first := "⏳ submitted…"
		if i == 0 {
			first = "📨 sent"
		}
		put(e, "tok", lineFrame("line-"+id, id, first))
	}
	put(e, "tok", childLineFrame("line-c", "task-c", "⏳ submitted…"))
	put(e, "tok", lineFrame("line-new", "task-new", "⏳ submitted…"))
	if line, _, _ := e.taskStatusAnywhere("task-c"); line != "" {
		t.Fatalf("the child's line stayed over a turn's fresh line: %q", line)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-task-r00", Text: "⏳ queued r00", Edit: true})
	if line, _, _ := e.taskStatus("tok", "task-r00"); line != "⏳ queued r00" {
		t.Fatalf("the oldest turn's fresh line lost its edit: %q", line)
	}
}

// A child's line never sets the turn's task: noticedTask takes only a line
// that names the turn's own frame (#9238).
func TestAChildsLineNeverSetsTheTurnsTask(t *testing.T) {
	t.Parallel()
	w := &turnWatch{addressed: true, messageID: "mcp-turn", known: map[string]bool{}}
	child := &nats.Msg{Data: mustJSON(t, childLineFrame("line-c", "task-child", "⏳ submitted…"))}
	if ref, ok := w.noticedTask(child); ok {
		t.Fatalf("a child's line was taken for the turn's task: %+v", ref)
	}
	own := &nats.Msg{Data: mustJSON(t, lineFrame("line-r", "task-root", "⏳ submitted…"))}
	if ref, ok := w.noticedTask(own); !ok || ref.TaskID != "task-root" {
		t.Fatalf("the turn's own line wasn't taken: %+v %v", ref, ok)
	}
}

// A plain task_control get of a delegated child that has nothing on its
// stream answers with the child's waiting line, learned from the line in the
// shape the gateway sends it (#9238).
func TestAPlainGetOfAWaitingChildShowsItsLine(t *testing.T) {
	t.Parallel()
	waiting := "⏳ **waiting** — the cluster agent hasn't started on this yet"
	s, js, _, _ := turnServer(t, gatewayScenario{profileHeld: true})
	res := callTool(t, s, ToolSendMessage, map[string]any{"text": "check the cluster", "addressee": "cluster", "wait_seconds": 2})
	if res.IsError {
		t.Fatalf("send = %+v", res)
	}
	m := regexp.MustCompile("token `(mcp[0-9a-f]+)`").FindStringSubmatch(res.Content[0].Text)
	if m == nil {
		t.Fatalf("no token in %q", res.Content[0].Text)
	}
	subj := fmt.Sprintf(consoleOutSubject, m[1])
	nc := js.Conn()
	_ = nc.Publish(subj, mustJSON(t, childLineFrame("line-child", "task-child1", "⏳ submitted…")))
	_ = nc.Publish(subj, mustJSON(t, ConsoleOutFrame{MessageID: "line-child", Text: waiting, Edit: true}))
	_ = nc.Flush()
	deadline := time.Now().Add(10 * time.Second)
	for {
		r := callTool(t, s, ToolTaskControl, map[string]any{"action": "get", "task": "cluster/task-child1"})
		if !r.IsError && strings.Contains(r.Content[0].Text, waiting) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("a plain get of the child never showed its line; last = %+v", r)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// heldTurn sends a turn to the cluster profile on s and rewrites its status
// line to text, as the gateway does, returning the console token.
func heldTurn(t *testing.T, s *Server, js jetstream.JetStream, text string) string {
	t.Helper()
	res := callTool(t, s, ToolSendMessage, map[string]any{"text": "check the cluster", "addressee": "cluster", "wait_seconds": 2})
	if res.IsError {
		t.Fatalf("send = %+v", res)
	}
	m := regexp.MustCompile("token `(mcp[0-9a-f]+)`").FindStringSubmatch(res.Content[0].Text)
	if m == nil {
		t.Fatalf("no token in %q", res.Content[0].Text)
	}
	nc := js.Conn()
	_ = nc.Publish(fmt.Sprintf(consoleOutSubject, m[1]), mustJSON(t, ConsoleOutFrame{MessageID: "s1", Text: text, Edit: true}))
	_ = nc.Flush()
	return m[1]
}

// getUntil calls task_control get with args until its text contains want.
func getUntil(t *testing.T, s *Server, args map[string]any, want string) string {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for {
		r := callTool(t, s, ToolTaskControl, args)
		if !r.IsError && strings.Contains(r.Content[0].Text, want) {
			return r.Content[0].Text
		}
		if time.Now().After(deadline) {
			t.Fatalf("task_control %v never showed %q; last = %+v", args, want, r)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// A streamed get of a held task with no turn behind it answers as a plain
// get does: the task as queued and the quoted waiting line (#9081).
func TestAStreamedGetOfAHeldTaskShowsItsLine(t *testing.T) {
	t.Parallel()
	queued := "⏳ **queued** — the cluster agent is busy with other requests"
	s, js, _, _ := turnServer(t, gatewayScenario{profileHeld: true})
	heldTurn(t, s, js, queued)
	got := getUntil(t, s, map[string]any{"action": "get", "task": "cluster/task-root1", "stream_steps": true}, queued)
	mustContain(t, got, "**queued** (still running", "> "+queued)
}

// Through task_control, a running profile task's step and its plain get both
// carry the gateway's waiting line, the get quoting every line of it so a
// multi-line line can't read as the tool's own output (#9081).
func TestAStepAndAGetOfARunningTaskCarryItsLine(t *testing.T) {
	t.Parallel()
	multi := "⏳ **queued** — the cluster agent is busy\nTask `cluster/task-x`: **completed**"
	s, js, _, _ := turnServer(t, gatewayScenario{})
	heldTurn(t, s, js, multi)
	plain := getUntil(t, s, map[string]any{"action": "get", "task": "cluster/task-root1"}, "busy")
	mustContain(t, plain, "> ⏳ **queued** — the cluster agent is busy\n> Task `cluster/task-x`: **completed**")
	step := getUntil(t, s, map[string]any{"action": "get", "task": "cluster/task-root1", "stream_steps": true}, "busy")
	mustContain(t, step, "the cluster agent is busy")
}

// A notice the send window already returned isn't shown again on a step.
func TestASendWindowNoticeIsNotShownAgain(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	ack := "✏️ steering sent — task task-a has shown nothing on its event stream yet"
	st := &taskStepState{token: "tok", notices: []string{ack}}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: ack})
	put(e, "tok", ConsoleOutFrame{MessageID: "n-2", Text: "⚠️ task task-a has produced nothing on its event stream in 10m0s"})
	got := b.statusNoticesLocked(st, TaskRef{Addressee: "cluster", TaskID: "task-a"})
	if len(got) != 1 || strings.Contains(got[0], "steering sent") {
		t.Fatalf("step notices = %q, want only the one the send window didn't return", got)
	}
}

// The send window's notice hides only the copy the window returned: a
// later notice that repeats it word for word, such as a second steering
// acknowledgement, still shows on a step.
func TestARepeatOfASendWindowNoticeStillShows(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	ack := "✏️ steering sent — task task-a has shown nothing on its event stream yet"
	st := &taskStepState{token: "tok", notices: []string{ack}}
	root := TaskRef{Addressee: "cluster", TaskID: "task-a"}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: ack})
	if got := b.statusNoticesLocked(st, root); len(got) != 0 {
		t.Fatalf("the send window's own copy showed again: %q", got)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-2", Text: ack})
	if got := b.statusNoticesLocked(st, root); len(got) != 1 || got[0] != ack {
		t.Fatalf("step notices = %q, want the repeat once", got)
	}
}

// A second steer of a task returns the same acknowledgement as the first:
// the first steer's copy, written before the second was sent, doesn't use
// up the second window's count, so the second's copy isn't shown again.
func TestASecondSteersAcknowledgementIsNotShownAgain(t *testing.T) {
	t.Parallel()
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	ack := "✏️ steering sent — task task-a has shown nothing on its event stream yet"
	root := TaskRef{Addressee: "cluster", TaskID: "task-a"}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: ack})
	first := &taskStepState{token: "tok", notices: []string{ack}}
	if got := b.statusNoticesLocked(first, root); len(got) != 0 {
		t.Fatalf("the first steer's step showed its own ack: %q", got)
	}
	second := &taskStepState{token: "tok", notices: []string{ack}, windowSince: e.StatusCursor()}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-2", Text: ack})
	if got := b.statusNoticesLocked(second, root); len(got) != 0 {
		t.Fatalf("the second steer's step showed an ack its send already returned: %q", got)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-3", Text: ack})
	if got := b.statusNoticesLocked(second, root); len(got) != 1 {
		t.Fatalf("a later repeat after the second steer = %q, want it once", got)
	}
}

// Through send_message: a second turn steered into the same task, which the
// gateway acknowledges in the same words as the first, carries the
// acknowledgement once. SendTurn takes the status cursor before it sends, so
// the first turn's copy isn't taken for the one the second's window
// returned (#9546).
func TestASecondSteerThroughSendMessageCarriesItsAckOnce(t *testing.T) {
	t.Parallel()
	ack := "✏️ steering sent — task `task-root1` has shown nothing on its event stream yet"
	s, _, _, b := turnServer(t, gatewayScenario{
		root: func(turn int32) (string, bool) { return "task-root1", true },
		ack:  ack,
	})
	send(t, s, map[string]any{"text": "long job", "conversation": "steer", "wait_seconds": 1})
	deadline := time.Now().Add(5 * time.Second)
	for {
		if b.Events().StatusCursor() > 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the first turn's acknowledgement was never kept")
		}
		time.Sleep(20 * time.Millisecond)
	}
	text := send(t, s, map[string]any{"text": "also check the pods", "conversation": "steer", "wait_seconds": 5, "stream_steps": true})
	if n := strings.Count(text, "steering sent"); n != 1 {
		t.Fatalf("the second turn's answer carries the acknowledgement %d times, want once:\n%s", n, text)
	}
}

// quoteLines drops a trailing newline before quoting, and the send-window
// check compares trimmed text, as noticeText trims what the window kept.
func TestQuotingAndTheTrimmedSendWindowCheck(t *testing.T) {
	t.Parallel()
	if got := quoteLines("⏳ a\nb\n"); got != "> ⏳ a\n> b" {
		t.Fatalf("quoteLines = %q", got)
	}
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	st := &taskStepState{token: "tok", notices: []string{"✏️ steering sent — task task-a"}}
	put(e, "tok", ConsoleOutFrame{MessageID: "n-1", Text: "  ✏️ steering sent — task task-a\n"})
	if got := b.statusNoticesLocked(st, TaskRef{Addressee: "cluster", TaskID: "task-a"}); len(got) != 0 {
		t.Fatalf("a send-window notice with surrounding space showed again: %q", got)
	}
}

// A task whose line the gateway closed at the grace ("⚠️ didn't start")
// isn't answered as queued and to be read again: its header says it didn't
// start, still in the bridge's running-task shape (#9081).
func TestANotStartedTasksGetSaysSo(t *testing.T) {
	t.Parallel()
	closed := "⚠️ **didn't start** — the cluster agent didn't start on this in 10 minutes; ask again to start a new request"
	s, js, _, _ := turnServer(t, gatewayScenario{profileHeld: true})
	heldTurn(t, s, js, closed)
	got := getUntil(t, s, map[string]any{"action": "get", "task": "cluster/task-root1"}, closed)
	if !strings.HasPrefix(got, "Task `cluster/task-root1`: **not started** (still running") {
		t.Fatalf("answer %q doesn't open as a not-started task in the running-task shape", got)
	}
	mustNotContain(t, got, "**queued**", "read it again")
}

// parentLineFrame is a delegated child's first frame from a gateway that
// names its parent (#9395).
func parentLineFrame(msgID, taskID, addressee, parent string) ConsoleOutFrame {
	return ConsoleOutFrame{MessageID: msgID, Text: "⏳ submitted…", TaskID: taskID, Addressee: addressee, ParentTaskID: parent}
}

func childIDs(cs []childLine) []string {
	var ids []string
	for _, c := range cs {
		ids = append(ids, fmt.Sprintf("%s@%d", c.taskID, c.depth))
	}
	return ids
}

// A turn's descendants are found from its root down through the lines that
// name a parent: a child and a grandchild, nearest first. Another turn's
// child, a line that names no parent (an older gateway's), and a turn's own
// line are never among them (#9395).
func TestATurnsDescendantsAreWalkedFromItsRoot(t *testing.T) {
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", parentLineFrame("line-c1", "task-c1", "prod-east", "task-root"))
	put(e, "tok", parentLineFrame("line-g1", "task-g1", "prod-west", "task-c1"))
	put(e, "tok", lineFrame("line-other", "task-other", "⏳ submitted…"))
	put(e, "tok", parentLineFrame("line-oc", "task-oc", "prod-east", "task-other"))
	put(e, "tok", childLineFrame("line-old", "task-old", "⏳ submitted…"))
	got := childIDs(e.descendants("tok", "task-root"))
	if want := []string{"task-c1@1", "task-g1@2"}; !slices.Equal(got, want) {
		t.Fatalf("descendants = %q, want %q", got, want)
	}
	if got := childIDs(e.descendants("other-tok", "task-root")); len(got) != 0 {
		t.Fatalf("another conversation's walk found %q", got)
	}
}

// The walk stops at maxChildLineDepth, and a cycle in what frames claim ends
// it rather than looping.
func TestTheDescendantWalkIsBounded(t *testing.T) {
	e := statusEvents(t, "tok")
	parent := "task-root"
	for i := 1; i <= maxChildLineDepth+2; i++ {
		id := fmt.Sprintf("task-d%02d", i)
		put(e, "tok", parentLineFrame("line-"+id, id, "prod-east", parent))
		parent = id
	}
	got := e.descendants("tok", "task-root")
	// Eight, written out: the bound is part of what steps show, and a test
	// that read it from the constant would follow any change to it.
	if len(got) != 8 || got[len(got)-1].depth != 8 {
		t.Fatalf("walk found %d tasks to depth %d, want 8", len(got), got[len(got)-1].depth)
	}
	c := statusEvents(t, "cyc")
	put(c, "cyc", parentLineFrame("line-a", "task-a", "prod-east", "task-b"))
	put(c, "cyc", parentLineFrame("line-b", "task-b", "prod-east", "task-a"))
	if got := childIDs(c.descendants("cyc", "task-a")); !slices.Equal(got, []string{"task-b@1"}) {
		t.Fatalf("a cycle walked to %q, want task-b once", got)
	}
}

// A step shows a waiting descendant's line once, prefixed with the agent it
// runs on, a grandchild's too; a working line isn't shown, and a line from an
// older gateway, which names no parent, shows on no step (#9395).
func TestAStepShowsAWaitingDescendantsLineWithItsAgent(t *testing.T) {
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	root := TaskRef{Addressee: "cluster", TaskID: "task-root"}
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", parentLineFrame("line-c1", "task-c1", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c1", Text: "⏳ queued c1", Edit: true})
	put(e, "tok", parentLineFrame("line-g1", "task-g1", "prod-west", "task-c1"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-g1", Text: "⚠️ didn't start g1", Edit: true})
	put(e, "tok", parentLineFrame("line-c2", "task-c2", "prod-north", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c2", Text: "🔄 working c2", Edit: true})
	put(e, "tok", childLineFrame("line-old", "task-old", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-old", Text: "⏳ queued old", Edit: true})
	st := &taskStepState{token: "tok"}
	got := b.statusNoticesLocked(st, root)
	if want := []string{"prod-east: ⏳ queued c1", "prod-west: ⚠️ didn't start g1"}; !slices.Equal(got, want) {
		t.Fatalf("step notices = %q, want %q", got, want)
	}
	if again := b.statusNoticesLocked(st, root); len(again) != 0 {
		t.Fatalf("a second step repeated %q", again)
	}
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c1", Text: "⏳ still queued c1", Edit: true})
	if got := b.statusNoticesLocked(st, root); !slices.Equal(got, []string{"prod-east: ⏳ still queued c1"}) {
		t.Fatalf("after an edit, step notices = %q, want the edit once", got)
	}
}

// A line whose first frame names a turn (InReplyTo) is that turn's own,
// whatever parent it also claims: it is never taken for a child.
func TestATurnsOwnLineIsNeverAChild(t *testing.T) {
	e := statusEvents(t, "tok")
	f := lineFrame("line-x", "task-x", "⏳ submitted…")
	f.ParentTaskID = "task-root"
	put(e, "tok", f)
	if got := e.descendants("tok", "task-root"); len(got) != 0 {
		t.Fatalf("a turn's own line was walked as a child: %q", childIDs(got))
	}
}

// A profile child delegated by a task the turn follows (a session's wake, a
// platform child), not by the root itself, shows on the step too: the walk
// starts from every task the turn holds.
func TestAFollowedTasksChildShowsOnAStep(t *testing.T) {
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	root := TaskRef{Addressee: "session", TaskID: "task-root"}
	put(e, "tok", parentLineFrame("line-c", "task-c", "prod-west", "task-wake"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c", Text: "⏳ queued c", Edit: true})
	st := &taskStepState{token: "tok", followedRefs: []TaskRef{{Addressee: "session", TaskID: "task-wake"}}}
	if got := b.statusNoticesLocked(st, root); !slices.Equal(got, []string{"prod-west: ⏳ queued c"}) {
		t.Fatalf("step notices = %q, want the followed task's child", got)
	}
}

// A step state made for a task by id alone (a streamed get with no turn
// behind it) knows no conversation: the walk reads the root's own, found by
// the root's line.
func TestAStepStateWithNoConversationWalksTheRootsOwn(t *testing.T) {
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	root := TaskRef{Addressee: "cluster", TaskID: "task-root"}
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", parentLineFrame("line-c", "task-c", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c", Text: "⏳ queued c", Edit: true})
	if got := b.statusNoticesLocked(&taskStepState{}, root); !slices.Equal(got, []string{"prod-east: ⏳ queued c"}) {
		t.Fatalf("step notices = %q, want the root's child from the root's conversation", got)
	}
}

// A full log keeps a settled line that another kept line names as its
// parent: a working child that delegated stays, so its waiting grandchild is
// still reached from the turn's root (#9395). A finished line that is no one's
// parent goes instead.
func TestAFullLogKeepsAParentLineSoItsChildStaysReachable(t *testing.T) {
	e := statusEvents(t, "tok")
	put(e, "tok", parentLineFrame("line-c1", "task-c1", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c1", Text: "🔄 working c1", Edit: true})
	put(e, "tok", parentLineFrame("line-g1", "task-g1", "prod-west", "task-c1"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-g1", Text: "⏳ queued g1", Edit: true})
	for i := range maxStatusLines - 2 {
		id := fmt.Sprintf("task-r%02d", i)
		put(e, "tok", lineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "✅ done", Edit: true})
	}
	put(e, "tok", lineFrame("line-new", "task-new", "⏳ submitted…"))
	if got := childIDs(e.descendants("tok", "task-root")); !slices.Equal(got, []string{"task-c1@1", "task-g1@2"}) {
		t.Fatalf("descendants after the cap = %q, want the working parent and its grandchild", got)
	}
	if line, _, _ := e.taskStatus("tok", "task-r00"); line != "" {
		t.Fatalf("the oldest finished line, no one's parent, stayed: %q", line)
	}
}

// A streamed get with no turn behind it walks a root that has no line of its
// own (a turn to the session or platform agent posts none naming its task):
// the conversation is the one whose lines name the root as a parent.
func TestAStepStateWithNoConversationWalksARootWithoutALine(t *testing.T) {
	e := statusEvents(t, "tok")
	b := &NATSBus{events: e}
	root := TaskRef{Addressee: "session", TaskID: "task-root"}
	put(e, "tok", parentLineFrame("line-c", "task-c", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c", Text: "⏳ queued c", Edit: true})
	if got := b.statusNoticesLocked(&taskStepState{}, root); !slices.Equal(got, []string{"prod-east: ⏳ queued c"}) {
		t.Fatalf("step notices = %q, want the child of a root with no line", got)
	}
}

// When no settled line can go, a full log drops a child line that is no one's
// parent before a working child that delegated, so the grandchild stays
// reachable.
func TestAFullLogOfWaitingChildrenKeepsTheParentLine(t *testing.T) {
	e := statusEvents(t, "tok")
	// The working child's edit moves it last; another turn's batch of
	// children follows, none of them edited yet, and only then does the
	// child delegate: the working parent sits ahead of every other child.
	put(e, "tok", parentLineFrame("line-c1", "task-c1", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-c1", Text: "🔄 working c1", Edit: true})
	for i := range maxStatusLines - 2 {
		id := fmt.Sprintf("task-b%02d", i)
		put(e, "tok", parentLineFrame("line-"+id, id, "prod-north", "task-other"))
	}
	put(e, "tok", parentLineFrame("line-g1", "task-g1", "prod-west", "task-c1"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-g1", Text: "⏳ queued g1", Edit: true})
	put(e, "tok", parentLineFrame("line-new", "task-new", "prod-north", "task-other"))
	if got := childIDs(e.descendants("tok", "task-root")); !slices.Equal(got, []string{"task-c1@1", "task-g1@2"}) {
		t.Fatalf("descendants after the cap = %q, want the working parent and its grandchild", got)
	}
	if got := childIDs(e.descendants("tok", "task-other")); slices.Contains(got, "task-b00@1") {
		t.Fatalf("the oldest child that is no one's parent stayed: %q", got)
	}
}

// A child line's parent counts toward the bytes the lines hold, so the
// add and the drop stay in balance.
func TestAChildLinesParentCountsTowardTheBytes(t *testing.T) {
	e := statusEvents(t, "tok")
	put(e, "tok", parentLineFrame("line-c", "task-c", "prod-east", "task-root"))
	e.mu.Lock()
	got, want := e.statusBytes, len("line-c")+len("task-c")+len("prod-east")+len("⏳ submitted…")+len("task-root")
	e.mu.Unlock()
	if got != want {
		t.Fatalf("statusBytes = %d, want %d with the parent counted", got, want)
	}
}

// A full conversation keeps a waiting child's line over a turn's own working
// line, even when the children name that turn as their parent: the walk
// starts from task ids and doesn't need the turn's own line, and no step
// shows a working line, so passing over a parent line protects a child's
// parent only (#9762).
func TestAFullLogDropsATurnsWorkingLineBeforeAWaitingChild(t *testing.T) {
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-root", Text: "🔄 working root", Edit: true})
	for i := range maxStatusLines {
		id := fmt.Sprintf("task-c%02d", i)
		put(e, "tok", parentLineFrame("line-"+id, id, "prod-east", "task-root"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "⏳ queued " + id, Edit: true})
	}
	if line, _, _ := e.taskStatus("tok", "task-c00"); line != "⏳ queued task-c00" {
		t.Fatalf("the oldest waiting child's line = %q, want it kept over the turn's working line", line)
	}
	if got := len(e.descendants("tok", "task-root")); got != maxStatusLines {
		t.Fatalf("the walk found %d children, want all %d", got, maxStatusLines)
	}
}

// A parent that isn't a task id's shape (spaces, a subject separator, empty)
// links nothing: the child's line is kept and readable by its own id, but the
// walk never reaches it (#9762).
func TestAnInvalidParentLinksNothing(t *testing.T) {
	e := statusEvents(t, "tok")
	for i, bad := range []string{"task root", "task.root", "task-root>"} {
		id := fmt.Sprintf("task-c%d", i)
		put(e, "tok", parentLineFrame("line-"+id, id, "prod-east", bad))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "⏳ queued " + id, Edit: true})
		if line, _, _ := e.taskStatus("tok", id); line != "⏳ queued "+id {
			t.Fatalf("parent %q: the child's own line = %q, want it kept", bad, line)
		}
	}
	for _, root := range []string{"task root", "task.root", "task-root>"} {
		if got := e.descendants("tok", root); len(got) != 0 {
			t.Fatalf("an invalid parent %q linked %q", root, childIDs(got))
		}
	}
}

// A full conversation that passes over a working child's line for its
// waiting grandchild keeps that grandchild too, while another child's line
// can go instead: otherwise the pass-over keeps a parent for a child whose
// line is already gone (#9771).
func TestAFullLogKeepsAPassedOverParentsChild(t *testing.T) {
	e := statusEvents(t, "tok")
	put(e, "tok", lineFrame("line-root", "task-root", "⏳ submitted…"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-root", Text: "🔄 working root", Edit: true})
	put(e, "tok", parentLineFrame("line-a", "task-a", "prod-east", "task-root"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-a", Text: "🔄 working a", Edit: true})
	put(e, "tok", parentLineFrame("line-g", "task-g", "prod-west", "task-a"))
	put(e, "tok", ConsoleOutFrame{MessageID: "line-g", Text: "⏳ queued g", Edit: true})
	for i := range maxStatusLines - 1 {
		id := fmt.Sprintf("task-c%02d", i)
		put(e, "tok", parentLineFrame("line-"+id, id, "prod-north", "task-root"))
		put(e, "tok", ConsoleOutFrame{MessageID: "line-" + id, Text: "⏳ queued " + id, Edit: true})
	}
	if line, _, _ := e.taskStatus("tok", "task-g"); line != "⏳ queued g" {
		t.Fatalf("the passed-over parent's waiting child = %q, want it kept", line)
	}
	if got := childIDs(e.descendants("tok", "task-root")); !slices.Contains(got, "task-g@2") {
		t.Fatalf("descendants = %q, want task-g still reached", got)
	}
}

// A conversation at its line cap frees its own line before the total takes
// another conversation's: its 33rd line, no larger than the one its count
// bound drops, leaves another conversation's waiting line in place.
func TestALogAtItsCapDoesNotEvictAnotherConversationsLine(t *testing.T) {
	old := maxStatusBytesTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "c")
	put(e, "c", lineFrame("line-c", "task-c", "⏳ submitted…"))
	put(e, "c", ConsoleOutFrame{MessageID: "line-c", Text: "⏳ queued c", Edit: true})
	for i := range maxStatusLines {
		id := fmt.Sprintf("task-a%02d", i)
		put(e, "a", lineFrame("line-"+id, id, "⏳ submitted…"))
	}
	e.mu.Lock()
	maxStatusBytesTotal = e.statusBytes
	e.mu.Unlock()
	put(e, "a", lineFrame("line-task-a99", "task-a99", "⏳ submitted…"))
	if line, _, _ := e.taskStatus("c", "task-c"); line != "⏳ queued c" {
		t.Fatalf("a log at its cap took another conversation's line: task-c's line = %q", line)
	}
}

// The total's eviction passes over a child's line another kept line names as
// its parent, as the count bound does (#9395): the grandchild's line goes
// before its older parent's, so no kept line is left out of the turn's walk.
func TestTheTotalSparesAParentChildLine(t *testing.T) {
	old := maxStatusBytesTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "b")
	put(e, "a", parentLineFrame("line-child", "task-child", "cluster", "task-root"))
	put(e, "a", ConsoleOutFrame{MessageID: "line-child", Text: "⏳ working", Edit: true})
	put(e, "a", parentLineFrame("line-grand", "task-grand", "cluster", "task-child"))
	put(e, "a", ConsoleOutFrame{MessageID: "line-grand", Text: "⏳ queued grand", Edit: true})
	e.mu.Lock()
	maxStatusBytesTotal = e.statusBytes
	e.mu.Unlock()
	put(e, "b", ConsoleOutFrame{MessageID: "n-b", Text: "⚠️ task task-b is slow"})
	if got := childIDs(e.descendants("a", "task-root")); !slices.Equal(got, []string{"task-child@1"}) {
		t.Fatalf("the total dropped a parent child's line: descendants = %v, want [task-child@1]", got)
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.statusBytes > maxStatusBytesTotal {
		t.Fatalf("status bytes %d past the total %d", e.statusBytes, maxStatusBytesTotal)
	}
}

// The total never takes the write that filled it: a line just edited past
// waiting, the only settled line held, keeps its text and its later edits,
// and the oldest other entry makes room.
func TestTheTotalSparesTheLineJustEdited(t *testing.T) {
	old := maxStatusBytesTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "b")
	put(e, "b", lineFrame("line-b", "task-b", "⏳ submitted…"))
	put(e, "a", lineFrame("line-a", "task-a", "⏳ submitted…"))
	e.mu.Lock()
	maxStatusBytesTotal = e.statusBytes
	e.mu.Unlock()
	put(e, "a", ConsoleOutFrame{MessageID: "line-a", Text: "✅ done, with a longer text", Edit: true})
	if line, _, _ := e.taskStatus("a", "task-a"); line != "✅ done, with a longer text" {
		t.Fatalf("the total took the line just edited: task-a's line = %q", line)
	}
	put(e, "a", ConsoleOutFrame{MessageID: "line-a", Text: "⚠️ failed", Edit: true})
	if line, _, _ := e.taskStatus("a", "task-a"); line != "⚠️ failed" {
		t.Fatalf("a later edit didn't find the line: %q", line)
	}
	if line, _, _ := e.taskStatus("b", "task-b"); line != "" {
		t.Fatalf("the oldest other line wasn't the one that made room: task-b's line = %q", line)
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.statusBytes > maxStatusBytesTotal {
		t.Fatalf("status bytes %d past the total %d", e.statusBytes, maxStatusBytesTotal)
	}
}

// The total takes a finished line before a waiting one, as the count bound
// does: a conversation whose task has waited longest keeps its line while
// another conversation's done lines go.
func TestTheTotalTakesAFinishedLineBeforeAWaitingOne(t *testing.T) {
	const doneTasks = 10
	old := maxStatusBytesTotal
	t.Cleanup(func() { maxStatusBytesTotal = old })
	e := statusEvents(t, "a", "b")
	put(e, "b", lineFrame("line-b", "task-b", "⏳ submitted…"))
	put(e, "b", ConsoleOutFrame{MessageID: "line-b", Text: "⏳ queued b", Edit: true})
	for i := range doneTasks {
		id := fmt.Sprintf("task-a%02d", i)
		put(e, "a", lineFrame("line-"+id, id, "⏳ submitted…"))
		put(e, "a", ConsoleOutFrame{MessageID: "line-" + id, Text: "✅ done", Edit: true})
	}
	e.mu.Lock()
	maxStatusBytesTotal = e.statusBytes
	e.mu.Unlock()
	put(e, "a", lineFrame("line-task-a99", "task-a99", "⏳ submitted…"))
	if line, _, _ := e.taskStatus("b", "task-b"); line != "⏳ queued b" {
		t.Fatalf("the total took a waiting line before a finished one: task-b's line = %q", line)
	}
	if line, _, _ := e.taskStatus("a", "task-a00"); line != "" {
		t.Fatalf("the oldest finished line wasn't the one that made room: task-a00's line = %q", line)
	}
}
