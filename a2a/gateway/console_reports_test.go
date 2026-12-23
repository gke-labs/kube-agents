package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

func crReport(job, task, trigger, origin string, at time.Time) *ScheduledReport {
	return &ScheduledReport{JobKey: job, TaskID: task, TriggerName: trigger, Origin: origin, FinishedAt: at,
		State: lib.StateCompleted, Text: "report of " + task, Status: scheduledPosted}
}

func reportTasks(ans lib.ConsoleReadAnswer) []string {
	var out []string
	for _, r := range ans.Reports {
		out = append(out, r.TaskID)
	}
	return out
}

// #scheduled shows a built-in or a migrated schedule's runs to everyone
// admitted (a migrated schedule is operator-owned and names no person), and a
// user schedule's runs to its creator and to people an explicit membership
// entry lists at the creator's tier. The default tier doesn't count, a record
// from before the origin field is shown to no one, and an event run recorded
// for its thread delivery is left to #alerts.
func TestTheScheduledChannelShowsEachReportOnlyToWhoMayReadIt(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	alice, bob, carol := *crPerson("alice"), *crPerson("bob"), *crPerson("carol")
	user := func(task string, creator TaskRequester, tier string, at time.Time) *ScheduledReport {
		r := crReport("morning-check", task, "schedule/morning-check", lib.TriggerOriginUser, at)
		r.Creator, r.Tier = &creator, tier
		return r
	}
	noCreator := crReport("morning-check", "t-user-nocreator", "schedule/morning-check", lib.TriggerOriginUser, now.Add(-7*time.Minute))
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {
			"compliance-audit.t-builtin":   crReport("compliance-audit", "t-builtin", "schedule/compliance-audit", lib.TriggerOriginBuiltin, now.Add(-1*time.Minute)),
			"migrated-job.t-migrated":      crReport("migrated-job", "t-migrated", "schedule/migrated-job", lib.TriggerOriginMigrated, now.Add(-90*time.Second)),
			"morning-check.t-alice":        user("t-alice", alice, "ops", now.Add(-2*time.Minute)),
			"morning-check.t-alice-read":   user("t-alice-read", alice, "read", now.Add(-3*time.Minute)),
			"old-audit.t-old":              crReport("old-audit", "t-old", "schedule/old-audit", "", now.Add(-4*time.Minute)),
			"k8s-event.t-thread":           crReport("k8s-event", "t-thread", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, now.Add(-5*time.Minute)),
			"morning-check.t-user-nocreat": noCreator,
		}},
		// bob is listed at alice's tier, carol at another; dave is unlisted,
		// at the default read tier like the second user run. No membership
		// entry can list a console login before #9346; the rule is held here
		// for when one can.
		tiers: map[TaskRequester]string{bob: "ops", carol: "admin"},
	}
	for _, c := range []struct {
		who  string
		want []string
	}{
		{"alice", []string{"t-builtin", "t-migrated", "t-alice", "t-alice-read"}},
		{"bob", []string{"t-builtin", "t-migrated", "t-alice"}},
		{"carol", []string{"t-builtin", "t-migrated"}},
		{"dave", []string{"t-builtin", "t-migrated"}},
	} {
		ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, c.who, nil)}))
		if ans.Code != "" || strings.Join(reportTasks(ans), ",") != strings.Join(c.want, ",") {
			t.Errorf("%s reads %v (code %q), want %v", c.who, reportTasks(ans), ans.Code, c.want)
		}
	}
}

// #alerts shows every event run's report to everyone admitted, newest first.
func TestTheAlertsChannelShowsEveryEventRun(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {
		"k8s-event.t1": crReport("k8s-event", "t1", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, now.Add(-2*time.Minute)),
		"drift.t2":     crReport("drift", "t2", "event-watcher/gitops-drift", lib.TriggerOriginUser, now.Add(-1*time.Minute)),
	}}}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadAlerts, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "dave", nil)}))
	if ans.Code != "" || strings.Join(reportTasks(ans), ",") != "t2,t1" {
		t.Fatalf("alerts = %v (code %q), want t2,t1", reportTasks(ans), ans.Code)
	}
}

// A report never carries its creator or tier to the console, and a long
// report is cut to the page's bound, saying so.
func TestAReportPageNamesNoCreatorAndCutsLongReports(t *testing.T) {
	keys := newCRKeys(t)
	alice := *crPerson("alice")
	r := crReport("morning-check", "t-alice", "schedule/morning-check", lib.TriggerOriginUser, time.Now().UTC())
	r.Creator, r.Tier = &alice, "ops"
	r.Text = strings.Repeat("é", lib.ConsoleReadReportTextMax)
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {"morning-check.t-alice": r}}}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)}))
	if len(ans.Reports) != 1 {
		t.Fatalf("answer = %+v", ans)
	}
	got := ans.Reports[0]
	if !got.Truncated || len(got.Text) > lib.ConsoleReadReportTextMax || !strings.HasSuffix(got.Text, consoleReportTruncatedNote) || !utf8.ValidString(got.Text) {
		t.Fatalf("cut report: truncated %v, %d bytes", got.Truncated, len(got.Text))
	}
	raw, _ := json.Marshal(ans)
	for _, leak := range []string{alice.Subject, `"tier"`, `"creator"`, "ops"} {
		if strings.Contains(string(raw), leak) {
			t.Errorf("the answer carries %q", leak)
		}
	}
}

// A page holds at most ConsoleReadReportMax reports, newest first, and the
// ask's limit narrows it.
func TestAReportPageIsBoundedAndNewestFirst(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	recs := map[string]*ScheduledReport{}
	for i := range lib.ConsoleReadReportMax + 5 {
		task := fmt.Sprintf("t%02d", i)
		recs["audit."+task] = crReport("audit", task, "schedule/audit", lib.TriggerOriginBuiltin, now.Add(-time.Duration(i)*time.Minute))
	}
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: recs}}
	tok := keys.token(t, "dave", nil)
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: tok}))
	if got := reportTasks(ans); len(got) != lib.ConsoleReadReportMax || got[0] != "t00" || got[len(got)-1] != fmt.Sprintf("t%02d", lib.ConsoleReadReportMax-1) {
		t.Fatalf("page = %v", got)
	}
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: tok, Limit: 3}))
	if got := strings.Join(reportTasks(ans), ","); got != "t00,t01,t02" || !ans.More {
		t.Fatalf("limited page = %v, more %v", got, ans.More)
	}
	// A page that read every record says there is no more.
	small := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: {"audit.t00": recs["audit.t00"]}}}
	if ans := consoleRead(context.Background(), keys.v, crPS, small, lib.ConsoleReadScheduled, crAsk(t, lib.ConsoleReadAsk{Token: tok})); ans.More || len(ans.Reports) != 1 {
		t.Fatalf("whole page = %+v", ans)
	}
}

// The report ops take the same token check as the conversation reads: no
// setting, a refused token and an unreadable bucket each answer with no
// reports.
func TestTheReportChannelsRefuseWithoutAGoodToken(t *testing.T) {
	keys := newCRKeys(t)
	reader := fakeConsoleReader{reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {
		"k8s-event.t1": crReport("k8s-event", "t1", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, time.Now()),
	}}}
	for _, op := range []string{lib.ConsoleReadScheduled, lib.ConsoleReadAlerts} {
		if ans := consoleRead(context.Background(), nil, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)})); ans.Code != lib.ConsoleReadRefused || ans.Reports != nil {
			t.Errorf("%s with no setting = %+v", op, ans)
		}
		if ans := consoleRead(context.Background(), keys.v, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: "not-a-token"})); ans.Code != lib.ConsoleReadRefused || ans.Reports != nil {
			t.Errorf("%s with a forged token = %+v", op, ans)
		}
		broken := reader
		broken.reportErr = errors.New("bucket gone")
		if ans := consoleRead(context.Background(), keys.v, crPS, broken, op, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)})); ans.Code != lib.ConsoleReadUnavailable || ans.Reports != nil {
			t.Errorf("%s with the bucket unreadable = %+v", op, ans)
		}
	}
}

// On a real bus, the gateway lists a bucket's records by their headers
// alone and reads only the page it shows.
func TestTheGatewayReadsTheReportBucketsOnTheBus(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	now := time.Now().UTC()
	put := func(bucket, key string, rep *ScheduledReport) {
		kv, err := r.client.KV(ctx, bucket)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := putScheduledReport(ctx, kv, key, *rep, 0); err != nil {
			t.Fatal(err)
		}
	}
	put(lib.ScheduledReportsBucket, "audit.t1", crReport("audit", "t1", "schedule/audit", lib.TriggerOriginBuiltin, now.Add(-time.Minute)))
	put(lib.ScheduledReportsBucket, "audit.t2", crReport("audit", "t2", "schedule/audit", lib.TriggerOriginBuiltin, now))
	put(lib.EventReportsBucket, "k8s-event.t3", crReport("k8s-event", "t3", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, now))
	// A record that doesn't decode is skipped, not the whole channel.
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(ctx, "audit.t-bad", []byte("not json")); err != nil {
		t.Fatal(err)
	}
	src := gatewayReportSource{r.g}
	if got := strings.Join(reportTasks(consoleReports(ctx, src, *crPerson("dave"), lib.ConsoleReadScheduled, 0, 0)), ","); got != "t2,t1" {
		t.Fatalf("scheduled = %v", got)
	}
	if got := strings.Join(reportTasks(consoleReports(ctx, src, *crPerson("dave"), lib.ConsoleReadAlerts, 0, 0)), ","); got != "t3" {
		t.Fatalf("alerts = %v", got)
	}
}

// The default tier never matches, on the real tier source: an unlisted
// creator's run is recorded at it, and a person an entry lists explicitly at
// it reads none of those reports; a person listed at the creator's own,
// non-default tier still does.
func TestAPersonListedAtTheDefaultTierReadsNoUnlistedCreatorsReports(t *testing.T) {
	r := startRig(t)
	ctx := context.Background()
	now := time.Now().UTC()
	creator, atRead, atOps := *crPerson("creator"), *crPerson("pinned-low"), *crPerson("ops-peer")
	r.g.tierMembers = map[TaskRequester]capability.Tier{atRead: capability.TierRead, atOps: "ops"}
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	put := func(key, task, tier string) {
		rep := crReport("morning-check", task, "schedule/morning-check", lib.TriggerOriginUser, now)
		rep.Creator, rep.Tier = &creator, tier
		if _, err := putScheduledReport(ctx, kv, key, *rep, 0); err != nil {
			t.Fatal(err)
		}
	}
	put("morning-check.t-unlisted", "t-unlisted", string(capability.TierRead))
	put("morning-check.t-ops", "t-ops", "ops")
	src := gatewayReportSource{r.g}
	if got := reportTasks(consoleReports(ctx, src, atRead, lib.ConsoleReadScheduled, 0, 0)); len(got) != 0 {
		t.Fatalf("a person listed at the default tier reads %v", got)
	}
	if got := strings.Join(reportTasks(consoleReports(ctx, src, atOps, lib.ConsoleReadScheduled, 0, 0)), ","); got != "t-ops" {
		t.Fatalf("a person listed at ops reads %v, want t-ops", got)
	}
	if got := len(reportTasks(consoleReports(ctx, src, creator, lib.ConsoleReadScheduled, 0, 0))); got != 2 {
		t.Fatalf("the creator reads %d reports, want 2", got)
	}
}

// A record that can't be read mid-page fails the page closed: it answers
// unavailable rather than a page with a gap the reader can't see.
func TestAReportReadErrorMidPageAnswersUnavailable(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	reader := fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.EventReportsBucket: {
			"k8s-event.t1": crReport("k8s-event", "t1", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, now),
			"k8s-event.t2": crReport("k8s-event", "t2", "event-watcher/k8s-event", lib.TriggerOriginBuiltin, now.Add(-time.Minute)),
		}},
		readErr: errors.New("bus timeout"), readErrKey: "k8s-event.t2",
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadAlerts, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)}))
	if ans.Code != lib.ConsoleReadUnavailable || ans.Reports != nil {
		t.Fatalf("answer = %+v, want unavailable", ans)
	}
}
