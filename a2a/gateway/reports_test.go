package gateway

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A report is found by the root it was on; a root nothing was posted on,
// and an unknown conversation, find nothing.
func TestPushedReportsByRoot(t *testing.T) {
	var p pushedReports
	p.put("console:tab-1", "task-a", "", "report a")
	p.put("console:tab-1", "task-b", "", "report b")
	if text, ok := p.byRoot("console:tab-1", "task-a"); !ok || text != "report a" {
		t.Fatalf("byRoot = %q %v, want report a", text, ok)
	}
	if _, ok := p.byRoot("console:tab-1", "task-c"); ok {
		t.Fatal("a root nothing was posted on was found")
	}
	if _, ok := p.byRoot("console:tab-2", "task-a"); ok {
		t.Fatal("an unknown conversation found a report")
	}
}

// Past the per-conversation cap the oldest report is forgotten, and nothing
// finds it by its root; two reports on one root give the newer.
func TestPushedReportsCapEvictsTheOldest(t *testing.T) {
	var p pushedReports
	for i := 1; i <= pushedReportsPerConversation+1; i++ {
		p.put("slack:C1/1.1", fmt.Sprintf("task-%d", i), "", fmt.Sprintf("report %d", i))
	}
	if _, ok := p.byRoot("slack:C1/1.1", "task-1"); ok {
		t.Fatal("the oldest report outlived the cap")
	}
	if text, ok := p.byRoot("slack:C1/1.1", "task-2"); !ok || text != "report 2" {
		t.Fatalf("the second report = %q %v, want kept", text, ok)
	}
	p.put("slack:C1/1.1", "task-9", "", "report 9, again")
	if text, _ := p.byRoot("slack:C1/1.1", "task-9"); text != "report 9, again" {
		t.Fatalf("two reports on one root gave %q, want the newer", text)
	}
}

// Past the byte budget the conversation least recently posted a report to
// is forgotten first, whole, and the budget holds.
func TestPushedReportsByteBudgetForgetsTheStalestConversation(t *testing.T) {
	var p pushedReports
	report := strings.Repeat("x", lib.PushedReportTextCap)
	n := pushedReportsBytesMax/lib.PushedReportTextCap + 1
	for i := 0; i < n; i++ {
		p.put(fmt.Sprintf("console:tab-%d", i), "task-1", "", report)
	}
	if _, ok := p.byRoot("console:tab-0", "task-1"); ok {
		t.Fatal("the first conversation survived the budget")
	}
	if _, ok := p.byRoot(fmt.Sprintf("console:tab-%d", n-1), "task-1"); !ok {
		t.Fatal("the newest conversation was forgotten")
	}
	if p.bytes > pushedReportsBytesMax {
		t.Fatalf("kept %d bytes, budget %d", p.bytes, pushedReportsBytesMax)
	}
	p.put("console:tab-1", "task-2", "", "a late report")
	p.put("console:tab-2", "task-2", "", report)
	if _, ok := p.byRoot("console:tab-1", "task-2"); !ok {
		t.Fatal("the conversation posted to last was forgotten before an older one")
	}
}

// A report past the cap is cut and says so.
func TestPushedReportsCutsAtTheCap(t *testing.T) {
	var p pushedReports
	p.put("console:tab-1", "task-b", "", strings.Repeat("x", lib.PushedReportTextCap+100))
	text, _ := p.byRoot("console:tab-1", "task-b")
	if len(text) > lib.PushedReportTextCap || !strings.HasSuffix(text, pushedReportCutNote) {
		t.Fatalf("cut report: %d bytes, ends %q", len(text), text[len(text)-40:])
	}
}

// A reply that names a task reads the report kept under the root of its
// chain, so a client echoing a child's id finds the report kept under the
// root; one naming no task reads nothing.
func TestRelayedReportIsReadByTheChainsRoot(t *testing.T) {
	g := &Gateway{}
	rec := &SessionRecord{Key: "console:tab-k", Tasks: []TaskRef{
		{ID: "task-root"},
		{ID: "task-child", Role: taskRoleChild, ParentTaskID: "task-root", RootTaskID: "task-root"},
	}}
	g.reports.put(rec.Key, "task-root", "", "the helper's report")
	for _, id := range []string{"task-root", "task-child"} {
		got, _, ok := g.relayedReport(rec, id, false, "")
		if !ok || got != (lib.PushedReport{TaskID: "task-root", Text: "the helper's report"}) {
			t.Fatalf("by %s: %+v %v, want the report under the root", id, got, ok)
		}
	}
	if _, _, ok := g.relayedReport(rec, "task-other", false, ""); ok {
		t.Fatal("an unknown task found a report")
	}
	if _, _, ok := g.relayedReport(rec, "", false, ""); ok {
		t.Fatal("a turn naming no task read a report")
	}
}

func TestPushedReportsLatestAndForgetThrough(t *testing.T) {
	var p pushedReports
	if _, _, ok := p.latest("slack:C1/1699.1"); ok {
		t.Fatal("an empty cache had a latest report")
	}
	p.put("slack:C1/1699.1", "", "", "the first card's report")
	p.put("slack:C1/1699.1", "task-x", "", "the second card's report")
	p.put("console:tab-k", "task-root", "", "a console report")
	got, seq, ok := p.latest("slack:C1/1699.1")
	if !ok || got.text != "the second card's report" || seq != 2 {
		t.Fatalf("latest = %q %d %v, want the second card's report, numbered 2", got, seq, ok)
	}
	if got, _, ok := p.latest("slack:C1/1699.1"); !ok || got.text != "the second card's report" {
		t.Fatalf("latest read twice = %q %v, want the same report (a read forgets nothing)", got, ok)
	}
	// A report kept between the read and the forget stays for the next turn.
	p.put("slack:C1/1699.1", "", "", "the third card's report")
	p.forgetThrough("slack:C1/1699.1", seq)
	if got, seq, ok := p.latest("slack:C1/1699.1"); !ok || got.text != "the third card's report" || seq != 4 {
		t.Fatalf("after forgetThrough: %q %d %v, want the third card's report alone, numbered 4", got, seq, ok)
	}
	p.forgetThrough("slack:C1/1699.1", 4)
	if _, _, ok := p.latest("slack:C1/1699.1"); ok {
		t.Fatal("the thread's reports were kept after forgetting them all")
	}
	if p.bytes != len("a console report") || len(p.order) != 1 || p.order[0] != "console:tab-k" {
		t.Fatalf("after forgetting: bytes %d, order %v; want the console report alone", p.bytes, p.order)
	}
	if got, ok := p.byRoot("console:tab-k", "task-root"); !ok || got != "a console report" {
		t.Fatalf("the console report was touched: %q %v", got, ok)
	}
	p.forget("slack:C1/never-kept")
	p.forgetThrough("slack:C1/never-kept", 3)
}

// At the per-conversation cap a put evicts the oldest report, so a count
// of the reports read would name a report kept since the read; the number
// does not. Eight kept, the newest read, one more kept, the read ones
// forgotten: the ninth stays, and the bytes follow.
func TestForgetThroughAtTheCapKeepsTheReportKeptDuringThePublish(t *testing.T) {
	var p pushedReports
	for i := 1; i <= pushedReportsPerConversation; i++ {
		p.put("slack:C1/1699.1", "", "", fmt.Sprintf("report %d", i))
	}
	_, seq, ok := p.latest("slack:C1/1699.1")
	if !ok || seq != pushedReportsPerConversation {
		t.Fatalf("latest numbered %d %v, want %d", seq, ok, pushedReportsPerConversation)
	}
	p.put("slack:C1/1699.1", "", "", "the report kept during the publish")
	p.forgetThrough("slack:C1/1699.1", seq)
	got, _, ok := p.latest("slack:C1/1699.1")
	if !ok || got.text != "the report kept during the publish" || len(p.byConversation["slack:C1/1699.1"]) != 1 {
		t.Fatalf("after the forget: %q %v, %d kept; want the ninth report alone", got, ok, len(p.byConversation["slack:C1/1699.1"]))
	}
	if p.bytes != len("the report kept during the publish") {
		t.Fatalf("bytes %d, want the ninth report's %d", p.bytes, len("the report kept during the publish"))
	}
}

// A reply in a chat thread names no task; it is under the newest report
// kept for the thread's key, with the number the caller forgets through once the
// turn is on the bus. A key every top-level message shares (a whole space,
// a thread-less DM) is no thread, and a console turn naming no task is
// under nothing.
func TestRelayedReportForAThreadKeyIsTheNewestKept(t *testing.T) {
	g := &Gateway{}
	for _, key := range []string{"slack:C1/1699.1", "gchat:spaces/A/threads/B", "gchat:space/spaces/A", "slack:dm/D1", "console:tab-k"} {
		g.reports.put(key, "", "", "the first card's report")
		g.reports.put(key, "", "", "the newest card's report")
	}
	for _, key := range []string{"slack:C1/1699.1", "gchat:spaces/A/threads/B"} {
		got, seq, ok := g.relayedReport(&SessionRecord{Key: key}, "", false, "")
		if !ok || seq == 0 || got != (lib.PushedReport{Text: "the newest card's report"}) {
			t.Fatalf("%s: %+v %d %v, want the newest report under the thread with its number", key, got, seq, ok)
		}
	}
	for _, key := range []string{"gchat:space/spaces/A", "slack:dm/D1", "console:tab-k"} {
		if got, n, ok := g.relayedReport(&SessionRecord{Key: key}, "", false, ""); ok || n != 0 {
			t.Fatalf("%s: a turn naming no task read %+v %d", key, got, n)
		}
	}
}

// A click in a chat thread names the message it was made on; it is under
// the report kept as that message, with that report's number, whatever was
// kept since. A click on a message no report was kept as, or one that names
// no message, is under none, whatever the thread's newest is. A key that is
// no thread carries none for a click either.
func TestRelayedReportForAClickIsTheClickedMessagesReport(t *testing.T) {
	g := &Gateway{}
	for _, key := range []string{"slack:C1/1699.1", "gchat:spaces/A/threads/B", "gchat:space/spaces/A", "console:tab-k"} {
		g.reports.put(key, "", "m-first", "the first card's report")
		g.reports.put(key, "", "m-newest", "the newest card's report")
	}
	for _, key := range []string{"slack:C1/1699.1", "gchat:spaces/A/threads/B"} {
		rec := &SessionRecord{Key: key}
		got, seq, ok := g.relayedReport(rec, "", true, "m-first")
		if !ok || seq == 0 || got != (lib.PushedReport{Text: "the first card's report"}) {
			t.Fatalf("%s: a click on the first report's message read %+v %d %v, want that report with its number", key, got, seq, ok)
		}
		_, newest, _ := g.reports.latest(key)
		if seq >= newest {
			t.Fatalf("%s: the clicked report is numbered %d, want one before the newest's %d", key, seq, newest)
		}
		for _, clicked := range []string{"m-alert", ""} {
			if got, n, ok := g.relayedReport(rec, "", true, clicked); ok || n != 0 {
				t.Fatalf("%s: a click on %q read %+v %d, want no report", key, clicked, got, n)
			}
		}
	}
	for _, key := range []string{"gchat:space/spaces/A", "console:tab-k"} {
		if got, n, ok := g.relayedReport(&SessionRecord{Key: key}, "", true, "m-first"); ok || n != 0 {
			t.Fatalf("%s: a click read %+v %d", key, got, n)
		}
	}
}

// A report is found by the message it was posted as, within its
// conversation: the newest when an edit kept a second report as the same
// message. A message nothing was kept as, an empty one, and another
// conversation's find nothing.
func TestPushedReportsByMessage(t *testing.T) {
	var p pushedReports
	p.put("slack:C1/1699.1", "", "100.1", "the triage")
	p.put("slack:C1/1699.1", "", "100.2", "a card's report")
	p.put("slack:C1/1699.1", "", "100.1", "the triage, edited")
	p.put("slack:C2/1.1", "", "100.2", "another thread's report")
	p.put("slack:C1/1699.1", "", "", "a report kept with no message")
	if got, seq, ok := p.byMessage("slack:C1/1699.1", "100.2"); !ok || got.text != "a card's report" || seq != 2 {
		t.Fatalf("byMessage = %q %d %v, want the card's report, numbered 2", got, seq, ok)
	}
	if got, seq, ok := p.byMessage("slack:C1/1699.1", "100.1"); !ok || got.text != "the triage, edited" || seq != 3 {
		t.Fatalf("byMessage = %q %d %v, want the newest report kept as the message, numbered 3", got, seq, ok)
	}
	for _, message := range []string{"100.3", ""} {
		if got, _, ok := p.byMessage("slack:C1/1699.1", message); ok {
			t.Fatalf("byMessage(%q) = %q, want none", message, got)
		}
	}
	if got, _, ok := p.byMessage("slack:C3/1.1", "100.2"); ok {
		t.Fatalf("a thread with no report had %q", got)
	}
}

// A thread turn whose publish fails leaves the thread's kept report for the
// retry: the forget follows the publish, not the read.
func TestAFailedPublishLeavesTheThreadsReportForTheRetry(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1701.1"
	r.g.reports.put(thread, "", "", "card report: np-quartz-7 is at 92%")
	_, before, _ := r.g.reports.latest(thread)
	deleteTasksStream(t, r.url)
	// busyTurn runs the turn to its end before returning: with the stream
	// gone, PublishSeq fails and the turn is dropped (noticeBusUnreachable).
	busyTurn(r, thread, "slack", "and the other pool?")
	rec, err := r.g.reg.Get(context.Background(), thread)
	if err != nil || rec == nil || rec.ActiveTask != nil {
		t.Fatalf("after the failed publish the turn is still active: %+v %v", rec, err)
	}
	if got, after, ok := r.g.reports.latest(thread); !ok || after != before || got.text != "card report: np-quartz-7 is at 92%" {
		t.Fatalf("after the failed publish: %q %d %v, want the same report still kept (numbered %d)", got, after, ok, before)
	}
}

// A message steered into a chat thread's running task carries no report
// and forgets the thread's kept reports, so a later opening turn there is
// not under a report it was not about.
func TestASteerIntoAThreadForgetsItsKeptReports(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1700.1"
	rec := seedFixedRouteTask(t, r, thread, time.Minute)
	r.g.reports.put(thread, "", "", "card report: np-quartz-7 is at 92%")
	busyTurn(r, thread, "slack", "apply option B")
	waitFor(t, "the steer forgot the thread's reports", func() bool {
		_, _, ok := r.g.reports.latest(thread)
		return !ok
	})
	if _, _, ok := r.g.relayedReport(rec, "", false, ""); ok {
		t.Fatal("the thread still had a report to carry after the steer")
	}
}

// A human turn in a Slack thread the notify route posted a card's report
// into carries that report to the executor with no task named; once it is
// on the bus the thread's reports are forgotten, so the turn after it
// carries none; one in a whole space carries none.
func TestASlackThreadReplyCarriesTheNewestRelayedReportOnce(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	r.g.reports.put(thread, "", "", "card report: np-quartz-7 is at 92%")
	r.g.reports.put("gchat:space/spaces/A", "", "", "a report under a whole space")
	busyTurn(r, thread, "slack", "and the other pool?")
	origin := r.awaitTask(t, "platform")
	got, found, err := lib.PushedReportOf(messageParts(t, origin))
	if err != nil || !found || got != (lib.PushedReport{Text: "card report: np-quartz-7 is at 92%"}) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want the thread's newest report", got, found, err)
	}
	seen := map[string]bool{origin.TaskID: true}
	next := func(name, conv, text string) *lib.Envelope {
		busyTurn(r, conv, "slack", text)
		var env *lib.Envelope
		waitFor(t, name, func() bool {
			for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
				if e.Kind == lib.KindMessage && !seen[e.TaskID] {
					env = e
					return true
				}
			}
			return false
		})
		seen[env.TaskID] = true
		return env
	}
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the first turn released", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), thread)
		return rec != nil && rec.ActiveTask == nil
	})
	if _, found, _ := lib.PushedReportOf(messageParts(t, next("the turn after the reply", thread, "and after that?"))); found {
		t.Fatal("the turn after the reply carried the report again")
	}
	if _, found, _ := lib.PushedReportOf(messageParts(t, next("the whole-space turn", "gchat:space/spaces/A", "and the other pool?"))); found {
		t.Fatal("a turn in a whole space carried a report")
	}
}

// A console turn on the conversation's own session that names the task a
// kept report was on carries the report to the session pod, beside the
// replyTo part; one naming a task nothing was kept for carries the replyTo
// part alone.
func TestAConsoleReplyNamingTheRootCarriesTheRelayedReport(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.adapter.roster = []string{consoleAuthor}
	r.g.reports.put("console:tab-rel", "task-root", "", "card report: np-quartz-7 is at 92%")
	r.adapter.inbox <- InboundMessage{
		Conversation: "console:tab-rel", Kind: "dm", Backend: consoleBackend,
		AuthorID: consoleAuthor, MessageID: "m1", Text: "and the other pool?", ReplyTo: "task-root",
	}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	origin := r.awaitTask(t, spawn.calls()[0].Session)
	parts := messageParts(t, origin)
	got, found, err := lib.PushedReportOf(parts)
	if err != nil || !found || got != (lib.PushedReport{TaskID: "task-root", Text: "card report: np-quartz-7 is at 92%"}) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v", got, found, err)
	}
	if rt, found, _ := lib.ReplyToOf(parts); !found || rt.TaskID != "task-root" {
		t.Fatalf("the replyTo part went missing beside the report: %+v %v", rt, found)
	}
}

func TestAConsoleReplyNamingAnUnknownTaskCarriesNoRelayedReport(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.adapter.roster = []string{consoleAuthor}
	r.g.reports.put("console:tab-unk", "task-a", "", "report a")
	r.adapter.inbox <- InboundMessage{
		Conversation: "console:tab-unk", Kind: "dm", Backend: consoleBackend,
		AuthorID: consoleAuthor, MessageID: "m1", Text: "and the other pool?", ReplyTo: "task-b",
	}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	if _, found, _ := lib.PushedReportOf(messageParts(t, r.awaitTask(t, spawn.calls()[0].Session))); found {
		t.Fatal("a reply naming an unknown task carried a report")
	}
}

// The relay rides a human turn on every route: the fixed platform route,
// where the hermes-bridge frames it, and a profile route, whose executor
// ignores a part it does not read.
func TestAPlatformTurnCarriesTheRelayedReport(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	r.g.reports.put("console:tab-pl", "task-root", "", "card report")
	r.adapter.inbox <- InboundMessage{
		Conversation: "console:tab-pl", Kind: "dm", Backend: consoleBackend,
		AuthorID: consoleAuthor, MessageID: "m1", Text: "and the other pool?", ReplyTo: "task-root",
	}
	got, found, err := lib.PushedReportOf(messageParts(t, r.awaitTask(t, "platform")))
	if err != nil || !found || got.Text != "card report" {
		t.Fatalf("platform turn: pushedReport part = %+v found=%v err=%v", got, found, err)
	}
}

func TestAProfileTurnCarriesTheRelayedReport(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat"})
	r.g.reports.put("console:tab-pr", "task-root", "", "card report")
	turn := profileTurn("console:tab-pr", "chat", nil)
	turn.Backend, turn.AuthorID, turn.ReplyTo = consoleBackend, consoleAuthor, "task-root"
	r.adapter.inbox <- turn
	got, found, err := lib.PushedReportOf(messageParts(t, submissionOn(t, r, "chat")))
	if err != nil || !found || got.Text != "card report" {
		t.Fatalf("profile turn: pushedReport part = %+v found=%v err=%v", got, found, err)
	}
}

// The whole chain, through the real console notifier: a report the route
// posts into a console conversation, naming the turn it answers, is kept
// by the gateway (gatewayConversations.KeepReport) and rides the next reply
// that names that turn.
func TestAReportTheConsoleRoutePostedReachesTheReplyUnderIt(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	ctx := context.Background()
	const conv = "console:tab-chain"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "list the pods"}
	origin := r.awaitTask(t, "platform")
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	n := NewConsoleNotifier(&fakeFrames{}, nil)
	n.SetConversations(r.g.Conversations(r.adapter))
	const report = "card report: np-quartz-7 is at 92%"
	if got := serveJSON(t, n, lib.NotifyRequest{Text: report, Conversation: conv, ContextID: rec.ContextID, ReplyTo: origin.TaskID, Report: true}); got.Error != "" || got.MessageID == "" {
		t.Fatalf("notify reply = %+v, want a post", got)
	}
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the first turn released", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		return rec != nil && rec.ActiveTask == nil
	})
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m2", Text: "and the other pool?", ReplyTo: origin.TaskID}
	var reply *lib.Envelope
	waitFor(t, "the reply's submission", func() bool {
		for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
			if e.Kind == lib.KindMessage && e.TaskID != origin.TaskID {
				reply = e
				return true
			}
		}
		return false
	})
	got, found, err := lib.PushedReportOf(messageParts(t, reply))
	if err != nil || !found || got != (lib.PushedReport{TaskID: origin.TaskID, Text: report}) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want the posted report under %s", got, found, err, origin.TaskID)
	}
}

// Two reports, each with its own Option B: a click's turn reads
// "apply Option B" against the report of the clicked message.
const (
	clickTestFirstReport  = "## What to do\n- Option A (Roll back to 14:02)\n- Option B (Restore the secret)"
	clickTestSecondReport = "## What to do\n- Option A (Scale to zero)\n- Option B (Raise the memory limit)"
	clickTestReply        = "apply Option B"
)

// clickTurn routes a click on a choice button of the message clicked.
func clickTurn(r *rig, conv, clicked, text string) {
	l := r.g.lockSession(conv)
	l.Lock()
	defer l.Unlock()
	r.g.routeTurn(context.Background(), InboundMessage{
		Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-" + randHex(4), Text: text, Click: true, Clicked: clicked,
	}, "slack", "test:bnaylor")
}

// nextOpeningTurn is the next turn's submission on the platform subject
// that seen does not hold yet, which it then holds.
func nextOpeningTurn(t *testing.T, r *rig, seen map[string]bool, what string) *lib.Envelope {
	t.Helper()
	var env *lib.Envelope
	waitFor(t, what, func() bool {
		for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
			if e.Kind == lib.KindMessage && !seen[e.TaskID] {
				env = e
				return true
			}
		}
		return false
	})
	seen[env.TaskID] = true
	return env
}

// endTurn completes the turn origin opened and waits for conv to release it.
func endTurn(t *testing.T, r *rig, conv string, origin *lib.Envelope) {
	t.Helper()
	if err := r.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the turn released", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		return rec != nil && rec.ActiveTask == nil
	})
}

// A thread holds two kept reports. A click on a button of the first one's
// message opens a turn under the first report, not under the newest; the
// newer report stays for the next typed turn.
func TestAClickCarriesTheReportOfItsMessageNotTheNewest(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	r.g.reports.put(thread, "", "1700.1", clickTestFirstReport)
	r.g.reports.put(thread, "", "1700.2", clickTestSecondReport)
	seen := map[string]bool{}
	clickTurn(r, thread, "1700.1", clickTestReply)
	click := nextOpeningTurn(t, r, seen, "the turn of the click")
	got, found, err := lib.PushedReportOf(messageParts(t, click))
	if err != nil || !found || got != (lib.PushedReport{Text: clickTestFirstReport}) {
		t.Fatalf("the click on the first report's message carried %+v found=%v err=%v, want the first report", got, found, err)
	}
	// The click took its report: once its turn is on the bus the report is
	// forgotten, as the newest is after a typed turn.
	if got, _, ok := r.g.reports.byMessage(thread, "1700.1"); ok {
		t.Fatalf("the clicked report %q was still kept after the click's turn was on the bus", got)
	}
	endTurn(t, r, thread, click)
	busyTurn(r, thread, "slack", "and what does the newer report say?")
	typed := nextOpeningTurn(t, r, seen, "the typed turn after the click")
	if got, found, err := lib.PushedReportOf(messageParts(t, typed)); err != nil || !found || got != (lib.PushedReport{Text: clickTestSecondReport}) {
		t.Fatalf("the typed turn after the click carried %+v found=%v err=%v, want the newer report, which the click did not take", got, found, err)
	}
}

// In an alert's thread, the alert's triage, the message
// with the option buttons, is not kept by the relay; a later card's report
// into the thread is. A click on the alert's button, or one that names no
// message, opens a turn that carries no report from the relay (the
// executor's own lookup serves it), and the kept report stays for the next
// typed turn.
func TestAClickOnAMessageWithNoKeptReportCarriesNone(t *testing.T) {
	t.Parallel()
	for name, clicked := range map[string]string{"the alert's message": "1699.1", "no message named": ""} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			const thread = "slack:C1/1699.1"
			r.g.reports.put(thread, "", "1700.2", clickTestSecondReport)
			seen := map[string]bool{}
			clickTurn(r, thread, clicked, clickTestReply)
			click := nextOpeningTurn(t, r, seen, "the turn of the click")
			if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || found {
				t.Fatalf("the click carried %+v found=%v err=%v, want no relayed report", got, found, err)
			}
			endTurn(t, r, thread, click)
			busyTurn(r, thread, "slack", "and what does the report say?")
			typed := nextOpeningTurn(t, r, seen, "the typed turn after the click")
			if got, found, err := lib.PushedReportOf(messageParts(t, typed)); err != nil || !found || got != (lib.PushedReport{Text: clickTestSecondReport}) {
				t.Fatalf("the typed turn after the click carried %+v found=%v err=%v, want the kept report", got, found, err)
			}
		})
	}
}

// A report a typed turn took is forgotten; a click on its message after a
// newer report was kept carries none, not the newer one.
func TestAClickOnATakenReportDoesNotCarryTheNewerOne(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	const thread = "slack:C1/1699.1"
	r.g.reports.put(thread, "", "1700.1", clickTestFirstReport)
	seen := map[string]bool{}
	busyTurn(r, thread, "slack", "what does option B change?")
	typed := nextOpeningTurn(t, r, seen, "the typed turn")
	if got, found, err := lib.PushedReportOf(messageParts(t, typed)); err != nil || !found || got != (lib.PushedReport{Text: clickTestFirstReport}) {
		t.Fatalf("the typed turn carried %+v found=%v err=%v, want the first report", got, found, err)
	}
	endTurn(t, r, thread, typed)
	r.g.reports.put(thread, "", "1700.2", clickTestSecondReport)
	clickTurn(r, thread, "1700.1", clickTestReply)
	click := nextOpeningTurn(t, r, seen, "the turn of the click")
	if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || found {
		t.Fatalf("the click on the taken report's message carried %+v found=%v err=%v, want no relayed report", got, found, err)
	}
}

// The whole chain, through the real Slack notifier: two reports the route
// posts into a thread are each kept with the id of their post, and a click
// that names the first post opens a turn under the first report.
func TestAReportTheNotifyRoutePostedIntoAThreadReachesTheClickOnIt(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	const thread = "slack:C1/1699.1"
	seen := map[string]bool{}
	busyTurn(r, thread, "slack", "why is checkout down?")
	endTurn(t, r, thread, nextOpeningTurn(t, r, seen, "the turn that opens the thread"))
	rec, err := r.g.reg.Get(ctx, thread)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	n := newTestSlackNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(r.g.Conversations(r.adapter))
	var posts []string
	for _, report := range []string{clickTestFirstReport, clickTestSecondReport} {
		got := serveJSON(t, n, lib.NotifyRequest{Text: report, Conversation: thread, ContextID: rec.ContextID, Report: true})
		if got.Error != "" || got.MessageID == "" {
			t.Fatalf("notify reply = %+v, want a post", got)
		}
		posts = append(posts, got.MessageID)
	}
	if posts[0] == posts[1] {
		t.Fatalf("the two reports landed as one message %q; the test needs two", posts[0])
	}
	clickTurn(r, thread, posts[0], clickTestReply)
	click := nextOpeningTurn(t, r, seen, "the turn of the click")
	if got, found, err := lib.PushedReportOf(messageParts(t, click)); err != nil || !found || got != (lib.PushedReport{Text: clickTestFirstReport}) {
		t.Fatalf("the click on the first post carried %+v found=%v err=%v, want the first report", got, found, err)
	}
}

// With nothing kept for the conversation, a session turn carries no
// pushedReport part, replyTo or not, so the session worker's reader (#6870)
// has nothing to frame: it acts only on a turn the gateway attached a kept
// report to (a thread reply, or a reply naming a kept report's root).
func TestASessionTurnWithNothingKeptCarriesNoPushedReport(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.adapter.roster = []string{consoleAuthor}
	r.adapter.inbox <- InboundMessage{
		Conversation: "console:tab-none", Kind: "dm", Backend: consoleBackend,
		AuthorID: consoleAuthor, MessageID: "m1", Text: "and the other pool?", ReplyTo: "task-root",
	}
	waitFor(t, "the session spawned", func() bool { return len(spawn.calls()) == 1 })
	if _, found, _ := lib.PushedReportOf(messageParts(t, r.awaitTask(t, spawn.calls()[0].Session))); found {
		t.Fatal("a session turn with nothing kept carried a pushedReport part")
	}
}
