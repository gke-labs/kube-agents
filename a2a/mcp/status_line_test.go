package mcp

import (
	"fmt"
	"strings"
	"testing"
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
	if maxStatusLines != 32 || maxLateNotices != 16 || maxStatusTextRunes != 1024 {
		t.Fatalf("the bounds moved: %d lines, %d notices, %d runes", maxStatusLines, maxLateNotices, maxStatusTextRunes)
	}
}

// What a step shows of them (statusNoticesLocked): a waiting line once, a
// notice naming the task once, and nothing for a working line.
func TestAStepShowsAWaitingLineAndANoticeOnce(t *testing.T) {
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
	if len(got) != 1 || got[0] != statusLineLabel+"⏳ **queued** — the cluster agent is busy with other requests" {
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
