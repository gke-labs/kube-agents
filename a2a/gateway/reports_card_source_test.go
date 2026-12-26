package gateway

import (
	"context"
	"reflect"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// cardReport is an actionable kanban card's report, as the card relay posts
// it with --report --source kanban-triage.
const cardReport = "## What to do\n- Option A: roll back checkout to v41\n**To authorize:** reply `apply Option A`."

// wantCardReport is cardReport as a reply under it carries it, on root's
// behalf ("" for a thread's report).
func wantCardReport(root string) lib.PushedReport {
	return lib.PushedReport{TaskID: root, Text: cardReport, CardSource: lib.IncidentSourceKanbanTriage}
}

// gatewayKeptConversations is fakeConversations whose report keep is the
// gateway's own (gatewayConversations.KeepReportMemory) on g, recorded in
// the fake's kept lists too.
type gatewayKeptConversations struct {
	*fakeConversations
	g *Gateway
}

func (c gatewayKeptConversations) KeepReportMemory(conversation, root, message, text, incidentSource string) (func(), func()) {
	c.fakeConversations.KeepReport(conversation, root, message, text, incidentSource)
	return gatewayConversations{g: c.g}.KeepReportMemory(conversation, root, message, text, incidentSource)
}

// A card's report posted through the notify route is kept with the request's
// source when it is on lib.CardReportSources, and with none for any other
// value or none at all, on both keep paths: the console route's, which keeps
// it in memory before the frame (KeepReportMemory), and a chat thread's,
// which keeps it once the post lands (keepReport). A source on a request
// that is not a card's report is dropped and the post still goes out. The
// stored row carries a listed source as card_source.
// Catches: a keep that drops the source; a value off the list that is kept;
// a source that refuses or drops the post.
func TestANotifiedCardReportIsKeptWithItsListedSourceAlone(t *testing.T) {
	t.Parallel()
	const thread = "slack:C1/1699.1"
	for _, tc := range []struct {
		name, source, want string
	}{
		{"listed", lib.IncidentSourceKanbanTriage, lib.IncidentSourceKanbanTriage},
		{"off the list", "kanban-other", ""},
		{"an alert source", lib.IncidentSourceAlert, ""},
		{"absent", "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			for _, route := range []string{"console", "thread"} {
				store := &fakeReports{}
				g := &Gateway{reports: pushedReports{durable: store}}
				conv := gatewayKeptConversations{
					fakeConversations: &fakeConversations{contexts: map[string]string{testConsoleConversation: testConsoleContext, thread: "ctx-1"}},
					g:                 g,
				}
				var n *Notifier
				req := lib.NotifyRequest{Text: cardReport, Report: true, Source: tc.source}
				rec, replyTo, root := &SessionRecord{Key: thread}, "", ""
				if route == "console" {
					n = NewConsoleNotifier(&fakeFrames{}, nil)
					req.Conversation, req.ContextID, req.ReplyTo = testConsoleConversation, testConsoleContext, "task-7"
					rec, replyTo, root = &SessionRecord{Key: testConsoleConversation}, "task-7", "task-7"
				} else {
					n = newTestSlackNotifier(t, &fakeNotifyPoster{})
					req.Conversation, req.ContextID = thread, "ctx-1"
				}
				n.SetConversations(conv)
				if got := serveJSON(t, n, req); got.Error != "" || got.MessageID == "" {
					t.Fatalf("%s: reply = %+v, want a post", route, got)
				}
				if !reflect.DeepEqual(conv.keptSources, []string{tc.want}) {
					t.Fatalf("%s: kept with sources %q, want [%q]", route, conv.keptSources, tc.want)
				}
				want := lib.PushedReport{TaskID: root, Text: cardReport, CardSource: tc.want}
				if got, _, ok := g.relayedReport(rec, replyTo, false, ""); !ok || got != want {
					t.Fatalf("%s: relayed %+v %v, want %+v", route, got, ok, want)
				}
				if len(store.rows) != 1 {
					t.Fatalf("%s: rows = %+v, want one", route, store.rows)
				}
				for _, row := range store.rows {
					if row.CardSource != tc.want || row.IncidentSource != "" {
						t.Fatalf("%s: the stored row = %+v, want card_source %q and no incident_source", route, row, tc.want)
					}
				}
			}
		})
	}

	// Without the report mark the request keeps nothing, and its source is
	// dropped without refusing the post.
	conv := &fakeConversations{contexts: map[string]string{thread: "ctx-1"}}
	n := newTestSlackNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(conv)
	if got := serveJSON(t, n, lib.NotifyRequest{Text: "⏳ reading pod state", Conversation: thread, ContextID: "ctx-1", Source: lib.IncidentSourceKanbanTriage}); got.Error != "" || got.MessageID == "" {
		t.Fatalf("a note with a source: reply = %+v, want a post", got)
	}
	if len(conv.kept) != 0 {
		t.Fatalf("a note with a source was kept: %q", conv.kept)
	}
	req, _, refusal := n.validate([]byte(`{"text":"x","conversation":"slack:C1/1699.1","context_id":"ctx-1","source":"kanban-triage"}`))
	if refusal != nil || req.Source != "" {
		t.Fatalf("validate = %+v %+v, want the source dropped from a request that is no report", req, refusal)
	}
}

// A keeper with no memory step (notifyReportKeeper alone) is handed the
// listed source too, and none for a value off the list.
func TestAReportKeeperWithNoMemoryStepIsHandedTheListedSource(t *testing.T) {
	t.Parallel()
	const thread = "slack:C1/1699.1"
	conv := &fakeConversations{contexts: map[string]string{thread: "ctx-1"}}
	n := newTestSlackNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(conv)
	for _, source := range []string{lib.IncidentSourceKanbanTriage, "kanban-other", ""} {
		if got := serveJSON(t, n, lib.NotifyRequest{Text: cardReport, Conversation: thread, ContextID: "ctx-1", Report: true, Source: source}); got.Error != "" {
			t.Fatalf("%q: reply = %+v, want a post", source, got)
		}
	}
	if want := []string{lib.IncidentSourceKanbanTriage, "", ""}; !reflect.DeepEqual(conv.keptSources, want) {
		t.Fatalf("kept with sources %q, want %q", conv.keptSources, want)
	}
}

// Every read that hands a kept card's report to a turn hands its card
// source with it: a click on the post, a typed turn on the session-pod
// route, the thread's typed turn, and a console reply naming the task, each
// from memory and from the stored row in a new process. The part that goes
// on the turn carries it under cardSource. A plant has none.
// Catches: a relayedReport branch that drops the source; a row read back
// without it; a console report relayed with text alone.
func TestEveryReadOfAKeptCardReportCarriesItsCardSource(t *testing.T) {
	t.Parallel()
	store := &fakeReports{}
	clock := time.Date(2026, 12, 19, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	const thread = "slack:C8/2200.9"
	const console = "console:tab-card"
	g := &Gateway{reports: pushedReports{durable: store, now: tick}}
	conv := gatewayConversations{g: g}
	if store, _ := conv.KeepReportMemory(thread, "", "m-card", cardReport, lib.IncidentSourceKanbanTriage); store != nil {
		store()
	}
	conv.KeepReport(console, "task-root", "f-1", cardReport, lib.IncidentSourceKanbanTriage)

	platform, session := &SessionRecord{Key: thread}, &SessionRecord{Key: thread, SessionRouted: true}
	consoleRec := &SessionRecord{Key: console}
	reads := func(g *Gateway, when string) {
		t.Helper()
		if got, _, ok := g.relayedReport(session, "", false, ""); !ok || got != wantCardReport("") {
			t.Errorf("%s: a typed turn on the session-pod route: %+v %v", when, got, ok)
		}
		if got, _, ok := g.relayedReport(consoleRec, "task-root", false, ""); !ok || got != wantCardReport("task-root") {
			t.Errorf("%s: a console reply naming the task: %+v %v", when, got, ok)
		}
		if got, _, ok := g.relayedReport(platform, "", false, ""); !ok || got != wantCardReport("") {
			t.Errorf("%s: the thread's typed turn: %+v %v", when, got, ok)
		}
	}
	if got, _, ok := g.relayedReport(platform, "", true, "m-card"); !ok || got != wantCardReport("") {
		t.Errorf("a click on the post: %+v %v", got, ok)
	}
	reads(g, "in memory")
	got, _, _ := g.relayedReport(consoleRec, "task-root", false, "")
	part, err := lib.PushedReportPart(got)
	if err != nil {
		t.Fatalf("the part of the turn: %v", err)
	}
	if read, found, err := lib.PushedReportOf([]lib.Part{part}); err != nil || !found || read != wantCardReport("task-root") || read.Source() != lib.IncidentSourceKanbanTriage {
		t.Fatalf("the part read back = %+v %v %v", read, found, err)
	}

	for _, addr := range []string{thread, console} {
		var rows int
		for _, row := range store.rows {
			if row.Conversation == addr {
				rows++
				if row.CardSource != lib.IncidentSourceKanbanTriage || row.IncidentSource != "" || row.Source != lib.ReportSourceRelay {
					t.Errorf("%s: the stored row = %+v, want card_source kanban-triage beside the writer", addr, row)
				}
			}
		}
		if rows != 1 {
			t.Fatalf("%s: %d stored rows, want one", addr, rows)
		}
	}
	reads(&Gateway{reports: pushedReports{durable: store, now: tick}}, "in a new process")

	g.planted.put(console, plantRootPrefix+"1", "", "a planted report")
	if got, _, ok := g.relayedReport(consoleRec, plantRootPrefix+"1", false, ""); !ok || got.CardSource != "" || got.IncidentSource != "" {
		t.Errorf("a planted report: %+v %v, want no source", got, ok)
	}
}

// A row whose card_source is off the list reads back as no source, and a
// row from before the field as none.
func TestAStoredCardSourceOffTheListReadsAsNone(t *testing.T) {
	t.Parallel()
	store := &fakeReports{rows: map[string]lib.ReportRecord{}}
	clock := time.Date(2026, 12, 19, 9, 0, 0, 0, time.UTC)
	tick := func() time.Time { clock = clock.Add(time.Second); return clock }
	for thread, card := range map[string]string{"slack:C8/2200.10": "kanban-other", "slack:C8/2200.11": ""} {
		addr, _ := lib.ReportThreadAddress(thread)
		store.rows[addr.Key()] = lib.ReportRecord{Text: cardReport, Source: lib.ReportSourceRelay, PostedAt: tick(),
			Conversation: thread, ChatID: addr.ChatID, ThreadID: addr.ThreadID, CardSource: card}
		g := &Gateway{reports: pushedReports{durable: store, now: tick}}
		if got, _, ok := g.relayedReport(&SessionRecord{Key: thread}, "", false, ""); !ok || got != (lib.PushedReport{Text: cardReport}) {
			t.Errorf("card_source %q: relayed %+v %v, want no source", card, got, ok)
		}
	}
}

// The whole chain, through the real console notifier and the submission: a
// card's report posted with the listed source reaches the reply under it
// with that source on its pushedReport part.
func TestACardReportsSourceReachesTheReplyUnderIt(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.adapter.roster = []string{consoleAuthor}
	ctx := context.Background()
	const conv = "console:tab-card-source"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m1", Text: "why is checkout down?"}
	origin := r.awaitTask(t, "platform")
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	n := NewConsoleNotifier(&fakeFrames{}, nil)
	n.SetConversations(r.g.Conversations(r.adapter))
	if got := serveJSON(t, n, lib.NotifyRequest{Text: cardReport, Conversation: conv, ContextID: rec.ContextID, ReplyTo: origin.TaskID,
		Report: true, Source: lib.IncidentSourceKanbanTriage}); got.Error != "" || got.MessageID == "" {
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
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", Backend: consoleBackend, AuthorID: consoleAuthor, MessageID: "m2", Text: "apply Option A", ReplyTo: origin.TaskID}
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
	if err != nil || !found || got != wantCardReport(origin.TaskID) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want %+v", got, found, err, wantCardReport(origin.TaskID))
	}
}

// A later report in the thread with no source becomes the thread's newest,
// so a typed reply carries it and its source reads none; a click on the
// card's own post still carries the card's report and kanban-triage.
// Catches: a source that sticks to the thread past the card's report.
func TestALaterUnsourcedReportReplacesTheCardsForATypedReply(t *testing.T) {
	t.Parallel()
	const thread = "slack:C8/2200.12"
	g := &Gateway{reports: pushedReports{durable: &fakeReports{}}}
	conv := gatewayConversations{g: g}
	conv.KeepReport(thread, "", "m-card", cardReport, lib.IncidentSourceKanbanTriage)
	conv.KeepReport(thread, "", "m-later", "a scheduled report", "")
	rec := &SessionRecord{Key: thread}
	if got, _, ok := g.relayedReport(rec, "", true, "m-card"); !ok || got != wantCardReport("") || got.Source() != lib.IncidentSourceKanbanTriage {
		t.Fatalf("a click on the card's post: %+v %v, want %+v", got, ok, wantCardReport(""))
	}
	got, _, ok := g.relayedReport(rec, "", false, "")
	if !ok || got != (lib.PushedReport{Text: "a scheduled report"}) || got.Source() != "" {
		t.Fatalf("the typed reply: %+v %v, want the later report with no source", got, ok)
	}
}
