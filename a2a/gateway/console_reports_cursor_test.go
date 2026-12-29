package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The report pages' cursor (#10223): pages follow the KV revision, newest
// first; Next names the last record a page read; a record rewritten while
// someone pages moves to the head, so a later page never repeats it, and the
// head read again brings it back.

// crPage is one ask of the scheduled op as dave, after cursor.
func crPage(t *testing.T, ctx context.Context, src consoleReportSource, cursor string) lib.ConsoleReadAnswer {
	t.Helper()
	var before uint64
	if cursor != "" {
		var err error
		if before, err = lib.ParseConsoleReportCursor(cursor); err != nil {
			t.Fatalf("the gateway's own cursor %q doesn't parse: %v", cursor, err)
		}
	}
	ans := consoleReports(ctx, src, *crPerson("dave"), lib.ConsoleReadScheduled, 0, before)
	if ans.Code != "" {
		t.Fatalf("page after %q: %+v", cursor, ans)
	}
	if ans.More != (ans.Next != "") {
		t.Fatalf("page after %q: more %v but next %q; want Next exactly when More", cursor, ans.More, ans.Next)
	}
	return ans
}

// crPutBuiltins writes n built-in schedule reports, t00 first, on the bus,
// each a write of its own.
func crPutBuiltins(t *testing.T, ctx context.Context, r *rig, n int) {
	t.Helper()
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	for i := range n {
		task := fmt.Sprintf("t%02d", i)
		if _, err := putScheduledReport(ctx, kv, "audit."+task, *crReport("audit", task, "schedule/audit", lib.TriggerOriginBuiltin, now.Add(time.Duration(i)*time.Second)), 0); err != nil {
			t.Fatal(err)
		}
	}
}

// Pages of 20 walk every record once, newest written first, and the last
// page carries no cursor.
func TestReportPagesWalkTheBucketOnceNewestFirst(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	crPutBuiltins(t, ctx, r, 45)
	src := gatewayReportSource{r.g}
	var seen []string
	var sizes []int
	cursor := ""
	for range 5 {
		ans := crPage(t, ctx, src, cursor)
		seen = append(seen, reportTasks(ans)...)
		sizes = append(sizes, len(ans.Reports))
		if !ans.More {
			break
		}
		cursor = ans.Next
	}
	if !slices.Equal(sizes, []int{20, 20, 5}) {
		t.Fatalf("page sizes = %v, want [20 20 5]", sizes)
	}
	want := make([]string, 0, 45)
	for i := 44; i >= 0; i-- {
		want = append(want, fmt.Sprintf("t%02d", i))
	}
	if !slices.Equal(seen, want) {
		t.Fatalf("pages = %v, want every record once, newest first", seen)
	}
}

// A record rewritten between two page fetches moves to the head. One already
// shown isn't repeated; one not yet shown is skipped by the later pages,
// which is why the console reads the head again when it pages, and that read
// brings it back. Together the pages and the head re-read show every record,
// and the duplicates they share are the same taskIds.
func TestARecordRewrittenBetweenPagesMovesToTheHeadAndTheHeadReReadRecoversIt(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	crPutBuiltins(t, ctx, r, 25)
	src := gatewayReportSource{r.g}

	first := crPage(t, ctx, src, "")
	if got := reportTasks(first); len(got) != 20 || got[0] != "t24" || got[19] != "t05" || !first.More {
		t.Fatalf("first page = %v (more %v), want t24..t05 with more", got, first.More)
	}
	// Rewrite one record the first page showed (t10) and one it didn't (t02),
	// as a post settling or a late terminal does.
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	for _, task := range []string{"t10", "t02"} {
		e, err := kv.Get(ctx, "audit."+task)
		if err != nil {
			t.Fatal(err)
		}
		// The run's finishedAt doesn't change; only the write is new.
		was, err := decodeScheduledReportForTest(e.Value())
		if err != nil {
			t.Fatal(err)
		}
		rep := crReport("audit", task, "schedule/audit", lib.TriggerOriginBuiltin, was.FinishedAt)
		rep.Text = "settled report of " + task
		if _, err := putScheduledReport(ctx, kv, "audit."+task, *rep, e.Revision()); err != nil {
			t.Fatal(err)
		}
	}

	second := crPage(t, ctx, src, first.Next)
	if got := reportTasks(second); !slices.Equal(got, []string{"t04", "t03", "t01", "t00"}) || second.More {
		t.Fatalf("second page = %v (more %v), want t04 t03 t01 t00 and no more: t10 not repeated, t02 skipped", got, second.More)
	}
	// The head, read again, holds both rewritten records: they were read
	// first, as the newest writes (the page itself is shown by finishedAt).
	head := crPage(t, ctx, src, "")
	if got := reportTasks(head); !slices.Contains(got, "t02") || !slices.Contains(got, "t10") {
		t.Fatalf("head re-read = %v, want t02 and t10 in it", got)
	}
	// The console's merge by taskId: every record, once.
	merged := map[string]bool{}
	for _, ans := range []lib.ConsoleReadAnswer{first, second, head} {
		for _, task := range reportTasks(ans) {
			merged[task] = true
		}
	}
	if len(merged) != 25 {
		t.Fatalf("pages plus the head re-read show %d distinct records, want all 25", len(merged))
	}
}

// A page that reaches the scan bound on records the asker may not read is
// empty, with a cursor past them, and the next page goes on from there.
func TestACursorMovesPastAStretchTheAskerMayNotRead(t *testing.T) {
	now := time.Now().UTC()
	reports := map[string]*ScheduledReport{}
	revisions := map[string]uint64{}
	// 30 visible built-in runs, oldest (revisions 1..30).
	for i := range 30 {
		task := fmt.Sprintf("v%02d", i)
		reports["audit."+task] = crReport("audit", task, "schedule/audit", lib.TriggerOriginBuiltin, now)
		revisions["audit."+task] = uint64(1 + i)
	}
	// Then 520 runs of another person's user schedule (revisions 31..550).
	for i := range 520 {
		task := fmt.Sprintf("u%03d", i)
		rep := crReport("mine", task, "schedule/mine", lib.TriggerOriginUser, now)
		rep.Creator = crPerson("erin")
		reports["mine."+task] = rep
		revisions["mine."+task] = uint64(31 + i)
	}
	src := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: reports}, revisions: revisions}
	ctx := context.Background()

	first := crPage(t, ctx, src, "")
	if len(first.Reports) != 0 || first.Next != lib.FormatConsoleReportCursor(51) {
		t.Fatalf("first page: %d reports, next %q; want none, and a cursor at the 500th record read (revision 51)", len(first.Reports), first.Next)
	}
	second := crPage(t, ctx, src, first.Next)
	if got := reportTasks(second); len(got) != 20 || got[0] != "v29" || !second.More {
		t.Fatalf("second page = %v (more %v), want v29.. with more", got, second.More)
	}
	third := crPage(t, ctx, src, second.Next)
	if got := reportTasks(third); len(got) != 10 || got[9] != "v00" || third.More {
		t.Fatalf("third page = %v (more %v), want the last ten visible and no more", got, third.More)
	}
}

// A value that isn't a report cursor, or one on an op that doesn't page, is
// malformed: never the first page.
func TestABadCursorIsMalformedNeverTheFirstPage(t *testing.T) {
	keys := newCRKeys(t)
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {
		"audit.t1": crReport("audit", "t1", "schedule/audit", lib.TriggerOriginBuiltin, time.Now().UTC()),
	}}}
	tok := keys.token(t, "alice", nil)
	for _, before := range []string{"x", "r1.", "r1.0", "r1.007", "r1.-3", "r1.+3", "r1.3 ", " r1.3", "r2.3", "R1.3", "r1.3.4", "r1.99999999999999999999", "r1.18446744073709551616"} {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: tok, Before: before}))
		if ans.Code != lib.ConsoleReadMalformed || ans.Reports != nil {
			t.Errorf("before %q: %+v, want malformed and no reports", before, ans)
		}
	}
	for _, op := range []string{lib.ConsoleReadConversations, lib.ConsoleReadConversation, lib.ConsoleReadTranscript} {
		// No kind of cursor pages a conversation op.
		for _, cursor := range []string{lib.FormatConsoleReportCursor(5), lib.ConsoleRunCursorPrefix + "5", lib.ConsoleRunKeptCursorPrefix + "5"} {
			ans := consoleRead(context.Background(), keys.v, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: tok, Conversation: "console:" + crTokenA, Before: cursor}))
			if ans.Code != lib.ConsoleReadMalformed {
				t.Errorf("%s with before %q: %+v, want malformed", op, cursor, ans)
			}
		}
	}
	// A run's step cursor doesn't page a report op: each op reads only its own kind.
	if ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: tok, Before: lib.ConsoleRunCursorPrefix + "5"})); ans.Code != lib.ConsoleReadMalformed || ans.Reports != nil {
		t.Errorf("scheduled with a step cursor: %+v, want malformed and no reports", ans)
	}
	// Nor does a run's kept-record cursor (#10231), on either report op.
	for _, op := range []string{lib.ConsoleReadScheduled, lib.ConsoleReadAlerts} {
		if ans := consoleRead(context.Background(), keys.v, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: tok, Before: lib.ConsoleRunKeptCursorPrefix + "5"})); ans.Code != lib.ConsoleReadMalformed || ans.Reports != nil {
			t.Errorf("%s with a kept-record cursor: %+v, want malformed and no reports", op, ans)
		}
	}
	// A good cursor on the alerts op is read.
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadAlerts, crAsk(t, lib.ConsoleReadAsk{Token: tok, Before: lib.FormatConsoleReportCursor(5)}))
	if ans.Code != "" {
		t.Errorf("alerts with a good cursor: %+v, want an answer", ans)
	}
	if !strings.HasPrefix(lib.FormatConsoleReportCursor(7), "r1.") {
		t.Errorf("cursor %q lacks its version", lib.FormatConsoleReportCursor(7))
	}
}

// decodeScheduledReportForTest is a stored record's report.
func decodeScheduledReportForTest(raw []byte) (*ScheduledReport, error) {
	var r ScheduledReport
	if err := json.Unmarshal(raw, &r); err != nil {
		return nil, err
	}
	return &r, nil
}

// A cursor at a revision no record holds any more (rewritten since), above
// every revision (a bucket recreated since), or below every one: the page
// below it, the head, and nothing.
func TestACursorAtAMissingOrOutOfRangeRevision(t *testing.T) {
	now := time.Now().UTC()
	reports := map[string]*ScheduledReport{}
	revisions := map[string]uint64{}
	// Revisions 10, 20, ..., 50: gaps where rewritten records were.
	for i := range 5 {
		task := fmt.Sprintf("t%d", i)
		reports["audit."+task] = crReport("audit", task, "schedule/audit", lib.TriggerOriginBuiltin, now.Add(time.Duration(i)*time.Second))
		revisions["audit."+task] = uint64(10 * (i + 1))
	}
	src := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: reports}, revisions: revisions}
	ctx := context.Background()
	for _, tc := range []struct {
		before uint64
		want   []string
	}{
		{35, []string{"t2", "t1", "t0"}},
		{30, []string{"t1", "t0"}},
		{1000, []string{"t4", "t3", "t2", "t1", "t0"}},
		{5, nil},
		{1, nil},
	} {
		got := reportTasks(crPage(t, ctx, src, lib.FormatConsoleReportCursor(tc.before)))
		if !slices.Equal(got, tc.want) {
			t.Errorf("before %d: %v, want %v", tc.before, got, tc.want)
		}
	}
}

// A bad cursor with a bad login is refused for the login: the cursor is read
// only after the token check.
func TestABadCursorWithABadLoginIsRefusedNotMalformed(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t)
	ans := consoleRead(context.Background(), keys.v, crPS, fakeConsoleReader{}, lib.ConsoleReadScheduled,
		crAsk(t, lib.ConsoleReadAsk{Token: other.token(t, "alice", nil), Before: "not-a-cursor"}))
	if ans.Code != lib.ConsoleReadRefused {
		t.Fatalf("a bad cursor with a forged login: %+v, want refused", ans)
	}
}
