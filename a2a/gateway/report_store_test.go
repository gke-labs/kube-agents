package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// fakeReportStore answers latest with what answer returns for the audit,
// and records the audits it was asked for.
type fakeReportStore struct {
	mu     sync.Mutex
	asked  []string
	answer func(auditID string) (*reportEnvelope, error)
}

func (f *fakeReportStore) latest(_ context.Context, auditID string) (*reportEnvelope, error) {
	f.mu.Lock()
	f.asked = append(f.asked, auditID)
	f.mu.Unlock()
	return f.answer(auditID)
}

func (f *fakeReportStore) calls() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.asked...)
}

// goodRunTask is the task id goodScheduleSubmit's run is minted under.
var goodRunTask = triggerTaskID(goodScheduleSubmit().IdempotencyKey, 0)

// storedEnvelope is the envelope goodScheduleSubmit's run's finish stores,
// stamped by the broker as that run's, decoded as the relay decodes the
// broker's answer.
func storedEnvelope(t *testing.T, auditID string, finished time.Time, report string) *reportEnvelope {
	t.Helper()
	return stampedEnvelope(t, reportStoreWriterSchedule+auditID+":"+goodRunTask, auditID, finished, report)
}

// stampedEnvelope is a scheduled-looking envelope with writer as the
// broker's stamp ("" for none).
func stampedEnvelope(t *testing.T, writer, auditID string, finished time.Time, report string) *reportEnvelope {
	t.Helper()
	env := reportEnvelopeOf(t, fmt.Sprintf(`{"audit_id":%q,"repo":"acme/gitops","started_at":%q,"finished_at":%q,"scheduled":true,"status":"OK","new_ids":["a"],%s}`,
		auditID, finished.Format(time.RFC3339Nano), finished.Format(time.RFC3339Nano), report))
	env.Writer = writer
	return env
}

// reportEnvelopeOf decodes raw as the relay decodes the broker's answer.
func reportEnvelopeOf(t *testing.T, raw string) *reportEnvelope {
	t.Helper()
	var env reportEnvelope
	if err := json.Unmarshal([]byte(raw), &env); err != nil {
		t.Fatal(err)
	}
	return &env
}

const (
	storedCard       = `{"schema":"kube-agents.chat/v1","kind":"report","title":"Compliance audit: 2 critical findings"}`
	storedReportJSON = `"report":{"schema":"kube-agents.report/v1","card":` + storedCard + `,"text":"Compliance audit: 2 critical findings — https://github.com/acme/gitops/issues/7","silent":false}`
)

// TestABuiltinAuditRunPostsItsStoredReport: a builtin audit's completed run
// posts the report its finish stored, card and text, in place of the
// model's trailing message, read by the run's own stream.
func TestABuiltinAuditRunPostsItsStoredReport(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	home := &fakeHomeReporter{home: "C0HOME"}
	tr.g.setHomeReporters(home)
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	tr.g.reportStore = store
	taskID := runScheduled(t, tr, goodScheduleSubmit(), "Done! I ran the audit and everything went great.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the posted record", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
	if rep.Source != scheduledSourceStore || !strings.HasPrefix(rep.Text, "Compliance audit: 2 critical findings") || string(rep.Chat) != storedCard {
		t.Fatalf("record = %+v, want the stored report", rep)
	}
	posts := home.calls()
	if len(posts) != 1 || posts[0] != rep.Text {
		t.Fatalf("posted %q, want the stored text", posts)
	}
	home.mu.Lock()
	chat := string(home.chats[0])
	home.mu.Unlock()
	if chat != storedCard {
		t.Fatalf("posted card %s, want the stored card", chat)
	}
	if asked := store.calls(); len(asked) != 1 || asked[0] != "compliance-audit" {
		t.Fatalf("asked the store for %q, want the run's own stream", asked)
	}
}

// TestAStoredSilentReportOfASilentScheduleIsNotPosted: the stored report's
// silent flag decides, not the trailing message.
func TestAStoredSilentReportOfASilentScheduleIsNotPosted(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	home := &fakeHomeReporter{home: "C0HOME"}
	tr.g.setHomeReporters(home)
	tr.g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), `"report":{"schema":"kube-agents.report/v1","text":"Compliance audit: clean.","silent":true}`), nil
	}}
	taskID := runScheduled(t, tr, goodScheduleSubmit(), "All clean, nothing to report!", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the silent record", func(r *ScheduledReport) bool { return true })
	if rep.Status != scheduledSilent || !rep.Silent || rep.Source != scheduledSourceStore {
		t.Fatalf("record = %+v, want silent from the store", rep)
	}
	waitForRunEnded(t, tr)
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("posted %q", posts)
	}
}

// TestAStoredReportThatIsNotTheRunsFallsBackToItsResult: anything short of a
// report this run stored posts the run's result, as before the store.
func TestAStoredReportThatIsNotTheRunsFallsBackToItsResult(t *testing.T) {
	t.Parallel()
	now := time.Now().UTC()
	cases := map[string]func(id string) (*reportEnvelope, error){
		"none stored":           func(string) (*reportEnvelope, error) { return nil, errReportStoreMissing },
		"the store unreachable": func(string) (*reportEnvelope, error) { return nil, errors.New("dial tcp: connection refused") },
		// This run's stamp on another audit's body: only the audit id check
		// refuses it.
		"another audit's report": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, reportStoreWriterSchedule+id+":"+goodRunTask, "cost-audit", now, storedReportJSON), nil
		},
		"an earlier run's": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, reportStoreWriterSchedule+id+":task-0123456789abcdef", id, now.Add(-24*time.Hour), storedReportJSON), nil
		},
		"a stamp naming another audit": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, reportStoreWriterSchedule+"cost-audit:"+goodRunTask, id, now, storedReportJSON), nil
		},
		"an on-demand run that says scheduled": func(id string) (*reportEnvelope, error) {
			// The shell's run passed finish --scheduled inside this run's
			// window: the body says scheduled, the broker says shell.
			return stampedEnvelope(t, "shell", id, now, storedReportJSON), nil
		},
		"no stamp": func(id string) (*reportEnvelope, error) {
			return stampedEnvelope(t, "", id, now, storedReportJSON), nil
		},
		"a body that claims the stamp": func(id string) (*reportEnvelope, error) {
			return reportEnvelopeOf(t, fmt.Sprintf(`{"audit_id":%q,"writer":%q,"X-Report-Writer":%q,%s}`, id, reportStoreWriterSchedule+id+":"+goodRunTask, reportStoreWriterSchedule+id+":"+goodRunTask, storedReportJSON)), nil
		},
		"no report object": func(id string) (*reportEnvelope, error) { return storedEnvelope(t, id, now, `"x":1`), nil },
		"another schema": func(id string) (*reportEnvelope, error) {
			return storedEnvelope(t, id, now, `"report":{"schema":"kube-agents.report/v2","text":"v2"}`), nil
		},
		"an empty text": func(id string) (*reportEnvelope, error) {
			return storedEnvelope(t, id, now, `"report":{"schema":"kube-agents.report/v1","text":"  "}`), nil
		},
	}
	for name, answer := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			home := &fakeHomeReporter{home: "C0HOME"}
			tr.g.setHomeReporters(home)
			tr.g.reportStore = &fakeReportStore{answer: answer}
			taskID := runScheduled(t, tr, goodScheduleSubmit(), "Two findings.", nil)
			rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the posted record", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
			if rep.Source != "" || rep.Text != "Two findings." || len(rep.Chat) != 0 {
				t.Fatalf("record = %+v, want the run's result", rep)
			}
			if posts := home.calls(); len(posts) != 1 || posts[0] != "Two findings." {
				t.Fatalf("posted %q", posts)
			}
		})
	}
}

// TestOnlyABuiltinScheduleRunReadsTheStore: a run with no builtin trigger
// stream (a user schedule, an entry from before the fields, a gateway with
// no reader) never reads the store, and its report is its result.
func TestOnlyABuiltinScheduleRunReadsTheStore(t *testing.T) {
	t.Parallel()
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	g := &Gateway{reportStore: store, scheduleClock: time.Now, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	started := time.Now().UTC().Add(-time.Minute)
	for name, ref := range map[string]TaskRef{
		"a user schedule":         {TriggerOrigin: "user", TriggerStream: "compliance-audit", StartedAt: started, ID: goodRunTask},
		"an entry with no stream": {TriggerOrigin: lib.TriggerOriginBuiltin, StartedAt: started, ID: goodRunTask},
		"an entry with no origin": {TriggerStream: "compliance-audit", StartedAt: started, ID: goodRunTask},
	} {
		if got, _ := g.storedReportFor(context.Background(), ref, nil); got != nil {
			t.Errorf("%s: read %+v from the store", name, got)
		}
	}
	if asked := store.calls(); len(asked) != 0 {
		t.Fatalf("asked the store for %q", asked)
	}
	builtin := TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: "compliance-audit", StartedAt: started, ID: goodRunTask}
	if got, _ := g.storedReportFor(context.Background(), builtin, nil); got == nil || string(got.Card) != storedCard {
		t.Fatalf("builtin run read %+v, want the stored report", got)
	}
	g.reportStore = nil
	if got, _ := g.storedReportFor(context.Background(), builtin, nil); got != nil {
		t.Fatalf("no reader read %+v", got)
	}
}

// TestAStoredCardOverItsCapPostsTheTextAlone: the card is bounded on the
// run's record; one over the cap is dropped and the text stands.
func TestAStoredCardOverItsCapPostsTheTextAlone(t *testing.T) {
	t.Parallel()
	big := `{"schema":"kube-agents.chat/v1","kind":"report","title":"` + strings.Repeat("x", reportStoreCardMax) + `"}`
	g := &Gateway{scheduleClock: time.Now, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), `"report":{"schema":"kube-agents.report/v1","card":`+big+`,"text":"Two findings."}`), nil
	}}
	got, _ := g.storedReportFor(context.Background(), TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: "compliance-audit", StartedAt: time.Now().Add(-time.Minute), ID: goodRunTask}, nil)
	if got == nil || got.Text != "Two findings." || len(got.Card) != 0 {
		t.Fatalf("read %+v, want the text with no card", got)
	}
}

// TestTheBrokerReaderAsksForThePublishKeyWithAFreshToken: the reader names
// no repository (the broker resolves `publish`), presents the projected
// token re-read on every call, and maps the broker's answers.
func TestTheBrokerReaderAsksForThePublishKeyWithAFreshToken(t *testing.T) {
	t.Parallel()
	var mu sync.Mutex
	var seen []string
	status, body := http.StatusOK, `{"audit_id":"compliance-audit","finished_at":"2026-11-16T12:00:00.5+00:00","report":{"schema":"kube-agents.report/v1","text":"t"}}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.Method+" "+r.URL.EscapedPath()+" "+r.Header.Get("Authorization"))
		st, b := status, body
		mu.Unlock()
		if st == http.StatusTemporaryRedirect {
			w.Header().Set("Location", "/elsewhere")
		}
		w.Header().Set("X-Report-Writer", "builtin-schedule:compliance-audit:task-abc")
		w.WriteHeader(st)
		_, _ = io.WriteString(w, b)
	}))
	t.Cleanup(srv.Close)
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("tok-1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	s := newBrokerReportStore(srv.URL+"/", tokenFile)
	if s == nil {
		t.Fatal("no reader for a URL and a token file")
	}
	env, err := s.latest(context.Background(), "compliance-audit")
	if err != nil || env.AuditID != "compliance-audit" || env.Report == nil || env.Report.Text != "t" || env.Writer != "builtin-schedule:compliance-audit:task-abc" {
		t.Fatalf("latest = %+v, %v", env, err)
	}
	if err := os.WriteFile(tokenFile, []byte("tok-2"), 0o600); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	status = http.StatusNotFound
	mu.Unlock()
	if _, err := s.latest(context.Background(), "compliance-audit"); !errors.Is(err, errReportStoreMissing) {
		t.Fatalf("404 = %v, want errReportStoreMissing", err)
	}
	for _, st := range []int{http.StatusForbidden, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout, http.StatusTemporaryRedirect} {
		mu.Lock()
		status = st
		mu.Unlock()
		if _, err := s.latest(context.Background(), "compliance-audit"); err == nil || errors.Is(err, errReportStoreMissing) {
			t.Fatalf("%d = %v, want a failure", st, err)
		}
	}
	mu.Lock()
	status, body = http.StatusOK, `{"audit_id":"`+strings.Repeat("x", reportStoreBodyMax)+`"}`
	mu.Unlock()
	if _, err := s.latest(context.Background(), "compliance-audit"); err == nil {
		t.Fatal("an envelope over the cap was read")
	}
	mu.Lock()
	defer mu.Unlock()
	want := []string{
		"GET /v1/audit-reports/compliance-audit/publish/latest Bearer tok-1",
		"GET /v1/audit-reports/compliance-audit/publish/latest Bearer tok-2",
	}
	if len(seen) != 8 {
		t.Fatalf("%d requests, want 8 (a redirect is not followed)", len(seen))
	}
	for i, w := range want {
		if seen[i] != w {
			t.Fatalf("request %d = %q, want %q", i, seen[i], w)
		}
	}
}

// TestNoBrokerReaderWithoutItsURLAndToken: an install the operator renders
// no a2a-reports pair for reads nothing, and an empty token file is no
// token.
func TestNoBrokerReaderWithoutItsURLAndToken(t *testing.T) {
	t.Parallel()
	if newBrokerReportStore("", "/var/run/secrets/a2a-reports/token") != nil || newBrokerReportStore("http://broker:8080", " ") != nil {
		t.Fatal("a reader with half its configuration")
	}
	empty := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(empty, []byte("\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := newBrokerReportStore("http://127.0.0.1:1", empty).latest(context.Background(), "compliance-audit"); err == nil || !strings.Contains(err.Error(), "empty") {
		t.Fatalf("empty token = %v", err)
	}
}

// TestASilentStoredReportNeedsNoText: a clean run's report may carry no
// text; it is silent, not the model's chatter, and a null card is no card.
func TestASilentStoredReportNeedsNoText(t *testing.T) {
	t.Parallel()
	g := &Gateway{scheduleClock: time.Now, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), `"report":{"schema":"kube-agents.report/v1","card":null,"text":"","silent":true}`), nil
	}}
	got, _ := g.storedReportFor(context.Background(), TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: "compliance-audit", StartedAt: time.Now().Add(-time.Minute), ID: goodRunTask}, nil)
	if got == nil || !got.Silent || got.Text != scheduledSilentMarker || len(got.Card) != 0 {
		t.Fatalf("read %+v, want a silent report with no card", got)
	}
}

// TestARetriedScheduledPostKeepsItsFirstStoredReport: the store is read on
// the run's first try only; a retry posts the record's report, not what
// the store holds by then.
func TestARetriedScheduledPostKeepsItsFirstStoredReport(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.scheduledRetry = 100 * time.Millisecond
	home := &fakeHomeReporter{home: "C0HOME", fail: func(call int) bool { return call == 1 }}
	tr.g.setHomeReporters(home)
	var mu sync.Mutex
	reads := 0
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		mu.Lock()
		reads++
		n := reads
		mu.Unlock()
		return storedEnvelope(t, id, time.Now().UTC(), fmt.Sprintf(`"report":{"schema":"kube-agents.report/v1","text":"read %d"}`, n)), nil
	}}
	tr.g.reportStore = store
	taskID := runScheduled(t, tr, goodScheduleSubmit(), "Two findings.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "the posted record", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
	posts := home.calls()
	if len(posts) != 2 || posts[0] != "read 1" || posts[1] != "read 1" || rep.Text != "read 1" {
		t.Fatalf("posted %q, record %q; want the first read both times", posts, rep.Text)
	}
	if asked := store.calls(); len(asked) != 1 {
		t.Fatalf("read the store %d times, want once", len(asked))
	}
}

// builtinAuditRun is goodScheduleSubmit's run as the relay sees it at its
// terminal, ended in state, for the cases that call deliverScheduledReport
// directly.
func builtinAuditRun(state lib.TaskState, silentWhenClean bool) (*SessionRecord, TaskRef, lib.StatusUpdate) {
	d := &lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: "compliance-audit", SilentWhenClean: silentWhenClean}
	rec := &SessionRecord{Key: scheduleConversation, Delivery: d}
	ref := TaskRef{ID: goodRunTask, Addressee: "fleet-audit", Delivery: d,
		TriggerStream: "compliance-audit", TriggerOrigin: lib.TriggerOriginBuiltin,
		Requester: &TaskRequester{Backend: triggerRequesterBackend, Subject: "schedule/compliance-audit"}}
	return rec, ref, lib.StatusUpdate{TaskID: goodRunTask, Status: lib.TaskStatus{State: state}, Final: true}
}

// TestAFailedBuiltinRunPostsItsNoticeAndNeverAsksTheStore: only a completed
// run reads the store; a failed one posts its own notice, even with this
// run's report stored.
func TestAFailedBuiltinRunPostsItsNoticeAndNeverAsksTheStore(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	r.g.reportStore = store
	rec, ref, s := builtinAuditRun(lib.StateFailed, false)
	r.g.deliverScheduledReport(context.Background(), rec, ref, goodRunTask, s, "", terminalTry{redeliverable: true, delivery: 1})
	if asked := store.calls(); len(asked) != 0 {
		t.Fatalf("a failed run asked the store for %q", asked)
	}
	if posts := home.calls(); len(posts) != 1 || strings.Contains(posts[0], "Compliance audit: 2 critical findings") {
		t.Fatalf("posted %q, want the run's own notice", posts)
	}
}

// TestAStoredReportThatIsNotSilentPostsThoughTheResultIs: the stored silent
// flag decides in both directions; a result of [SILENT] doesn't quiet a
// stored report that isn't.
func TestAStoredReportThatIsNotSilentPostsThoughTheResultIs(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	r.g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	rec, ref, s := builtinAuditRun(lib.StateCompleted, true)
	r.g.deliverScheduledReport(context.Background(), rec, ref, goodRunTask, s, "[SILENT]", terminalTry{redeliverable: true, delivery: 1})
	if posts := home.calls(); len(posts) != 1 || !strings.HasPrefix(posts[0], "Compliance audit: 2 critical findings") {
		t.Fatalf("posted %q, want the stored report", posts)
	}
}

// TestAFirstTryWithNoTimeLeftReadsTheStoreOnItsNextTry: a first try whose
// batch has no time left to post goes back untried, and its store read (cut
// short by the same deadline) doesn't settle the report: the next try reads
// the store again and posts this run's report.
func TestAFirstTryWithNoTimeLeftReadsTheStoreOnItsNextTry(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	home := &fakeHomeReporter{home: "C0HOME"}
	r.g.setHomeReporters(home)
	var dead atomic.Bool
	dead.Store(true)
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		if dead.Load() {
			return nil, context.DeadlineExceeded
		}
		return storedEnvelope(t, id, time.Now().UTC(), storedReportJSON), nil
	}}
	r.g.reportStore = store
	rec, ref, s := builtinAuditRun(lib.StateCompleted, false)
	short, cancel := context.WithTimeout(context.Background(), scheduledKVReserve-time.Second)
	defer cancel()
	if !r.g.deliverScheduledReport(short, rec, ref, goodRunTask, s, "Done! Everything went great.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("a first try with no time left was not handed back")
	}
	if posts := home.calls(); len(posts) != 0 {
		t.Fatalf("posted %q with no time left", posts)
	}
	dead.Store(false)
	r.g.deliverScheduledReport(context.Background(), rec, ref, goodRunTask, s, "Done! Everything went great.", terminalTry{redeliverable: true, delivery: 2})
	if posts := home.calls(); len(posts) != 1 || !strings.HasPrefix(posts[0], "Compliance audit: 2 critical findings") {
		t.Fatalf("posted %q, want the stored report on the second try", posts)
	}
	if asked := store.calls(); len(asked) != 2 {
		t.Fatalf("asked the store %d times, want twice", len(asked))
	}
}

// TestPostHomeReportHandsTheCardToTheRoute: the stored card goes on the
// notify request the route posts, beside its text.
func TestPostHomeReportHandsTheCardToTheRoute(t *testing.T) {
	t.Parallel()
	n := newTestNotifier(t, &fakeNotifyPoster{})
	n.jobs, n.done = make(chan notifyJob, notifyQueueDepth), make(chan struct{})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := n.postHomeReport(ctx, testHome, "", "Compliance audit.", json.RawMessage(storedCard), "")
		done <- err
	}()
	var job notifyJob
	select {
	case job = <-n.jobs:
	case <-ctx.Done():
		t.Fatal("no job reached the route")
	}
	if string(job.req.Chat) != storedCard || job.req.Text != "Compliance audit." {
		t.Fatalf("job request = %+v, want the text and the stored card", job.req)
	}
	job.answer(lib.NotifyReply{MessageID: "m1", ThreadID: "t1"})
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

// TestTheBrokerReaderGivesUpOnABrokerThatDoesNotAnswer: a broker that
// holds the read is given up on within the reader's own bound, and the run
// falls back.
func TestTheBrokerReaderGivesUpOnABrokerThatDoesNotAnswer(t *testing.T) {
	t.Parallel()
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer srv.Close()
	defer close(release)
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("t0"), 0o600); err != nil {
		t.Fatal(err)
	}
	reader := newBrokerReportStore(srv.URL, tokenFile)
	start := time.Now()
	if _, err := reader.latest(context.Background(), "compliance-audit"); err == nil {
		t.Fatal("a broker that never answered gave a report")
	}
	if took := time.Since(start); took > reportStoreTimeout+2*time.Second {
		t.Fatalf("the read took %s, past its %s bound", took, reportStoreTimeout)
	}
}

// TestACutStoredReportPointsAtTheStore: a stored report over the record's
// cap is cut with a note naming the report store, not the task's stream.
func TestACutStoredReportPointsAtTheStore(t *testing.T) {
	t.Parallel()
	long := strings.Repeat("x", scheduledTextMax+100)
	got := truncateStoredReport(long)
	if !strings.Contains(got, "report store") || strings.Contains(got, "on its stream") {
		t.Fatalf("cut stored report ends %q", got[len(got)-120:])
	}
	if plain := truncateReport(long); !strings.Contains(plain, "on its stream") {
		t.Fatalf("cut result ends %q", plain[len(plain)-120:])
	}
}

// TestTheBrokerReaderIsARelayClient: the reader's client takes no proxy
// variables, as the gateway's other relay clients don't, and follows no
// redirect.
func TestTheBrokerReaderIsARelayClient(t *testing.T) {
	t.Parallel()
	reader, ok := newBrokerReportStore("http://broker.invalid", "/dev/null").(brokerReportStore)
	if !ok {
		t.Fatal("not the broker reader")
	}
	transport, ok := reader.client.Transport.(*http.Transport)
	if !ok || transport.Proxy != nil {
		t.Fatalf("transport = %#v, want an http.Transport with no proxy", reader.client.Transport)
	}
	if reader.client.CheckRedirect == nil {
		t.Fatal("the reader follows redirects")
	}
}

// canaryStream is compliance-audit's canary's stream: its AgentSchedule's
// name, the audit's with the operator's canary suffix.
const canaryStream = "compliance-audit-canary"

// canaryScheduleView is the operator's canary row for compliance-audit as
// the schedule watch reads it.
func canaryScheduleView() scheduleView {
	return scheduleView{Name: canaryStream, Builtin: true, Profile: "fleet-audit",
		Parameters: map[string]string{"dry_run": "true", "scope": "all"}}
}

// canaryWatch is a synced schedule watch holding views.
func canaryWatch(views ...scheduleView) *fakeScheduleSource {
	src := &fakeScheduleSource{isSynced: true, schedules: map[string]scheduleView{}}
	for _, v := range views {
		src.schedules[v.Name] = v
	}
	return src
}

// shadowEnvelope is a canary's shadow publish as audit_report.py writes it:
// audit_id the audit, shadow and shadow_stream naming the stream, stamped
// by the broker with writer.
func shadowEnvelope(t *testing.T, writer, auditID string, shadow bool, shadowStream, text string) *reportEnvelope {
	t.Helper()
	env := reportEnvelopeOf(t, fmt.Sprintf(`{"audit_id":%q,"finished_at":"2026-12-08T12:00:00Z","status":"OK","shadow":%t,"shadow_stream":%q,"report":{"schema":"kube-agents.report/v1","text":%q}}`,
		auditID, shadow, shadowStream, text))
	env.Writer = writer
	return env
}

// TestAShadowCanarysStoredReportIsItsRunsOnlyFromItsOwnCanarySchedule
// (#8623): a canary's envelope keeps audit_id <audit> and names its stream
// <audit>-canary in shadow_stream. It is the run's report only when all of
// shadow, shadow_stream, the canary suffix, and a built-in dry-run
// AgentSchedule of that name hold; every later check still applies, and the
// store is read by the run's stream whatever the envelope says.
func TestAShadowCanarysStoredReportIsItsRunsOnlyFromItsOwnCanarySchedule(t *testing.T) {
	t.Parallel()
	canaryStamp := reportStoreWriterSchedule + canaryStream + ":" + goodRunTask
	notBuiltin := canaryScheduleView()
	notBuiltin.Builtin = false
	noDryRun := canaryScheduleView()
	noDryRun.Parameters = map[string]string{"scope": "all"}
	dryRunFalse := canaryScheduleView()
	dryRunFalse.Parameters = map[string]string{"dry_run": "false"}
	shadowNamed := canaryScheduleView()
	shadowNamed.Name = "compliance-audit-shadow"
	unsynced := canaryWatch(canaryScheduleView())
	unsynced.isSynced = false
	cases := map[string]struct {
		stream    string
		env       *reportEnvelope
		schedules scheduleSource
		why       string // a fragment of the refusal, "" for the run's report
	}{
		"the base audit's own envelope": {
			stream: "compliance-audit", env: storedEnvelope(t, "compliance-audit", time.Now().UTC(), storedReportJSON), schedules: nil,
		},
		"a shadow canary's envelope": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()),
		},
		"not shadow": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", false, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "another audit's envelope",
		},
		"a non-shadow envelope of another audit": {
			stream: "compliance-audit", env: stampedEnvelope(t, reportStoreWriterSchedule+"compliance-audit:"+goodRunTask, "cost-audit", time.Now().UTC(), storedReportJSON),
			schedules: canaryWatch(canaryScheduleView()), why: "another audit's envelope",
		},
		"shadow_stream not the run's stream": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, "compliance-audit-shadow", "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "a shadow envelope of another stream",
		},
		"the stream not the audit's canary": {
			stream: "compliance-audit-shadow", env: shadowEnvelope(t, reportStoreWriterSchedule+"compliance-audit-shadow:"+goodRunTask, "compliance-audit", true, "compliance-audit-shadow", "Canary: clean."),
			schedules: canaryWatch(shadowNamed), why: "not its audit's canary",
		},
		"another audit's canary stream": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "cost-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "not its audit's canary",
		},
		"no canary schedule": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(complianceSchedule()), why: "no AgentSchedule " + canaryStream,
		},
		"a canary schedule that is not a built-in": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(notBuiltin), why: "not a built-in",
		},
		"a canary schedule with no dry_run": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(noDryRun), why: "not a dry run",
		},
		"a canary schedule with dry_run false": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(dryRunFalse), why: "not a dry run",
		},
		"no schedule watch": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: nil, why: "no schedule watch",
		},
		"a schedule watch not synced": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: unsynced, why: "no schedule watch",
		},
		"a canary envelope another task wrote": {
			stream: canaryStream, env: shadowEnvelope(t, reportStoreWriterSchedule+canaryStream+":task-0123456789abcdef", "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "another run's envelope",
		},
		"a canary envelope stamped for the base audit's stream": {
			stream: canaryStream, env: shadowEnvelope(t, reportStoreWriterSchedule+"compliance-audit:"+goodRunTask, "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "another run's envelope",
		},
		"a canary envelope the shell wrote": {
			stream: canaryStream, env: shadowEnvelope(t, "shell", "compliance-audit", true, canaryStream, "Canary: clean."),
			schedules: canaryWatch(canaryScheduleView()), why: "not written by a builtin schedule's run",
		},
		"a canary envelope with an empty report": {
			stream: canaryStream, env: shadowEnvelope(t, canaryStamp, "compliance-audit", true, canaryStream, " "),
			schedules: canaryWatch(canaryScheduleView()), why: "an empty report",
		},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			store := &fakeReportStore{answer: func(string) (*reportEnvelope, error) { return c.env, nil }}
			g := &Gateway{reportStore: store, schedules: c.schedules, scheduleClock: time.Now, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
			ref := TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: c.stream, StartedAt: time.Now().Add(-time.Minute), ID: goodRunTask}
			// Either check's refusal is why the store read posts the result
			// text: the run didn't write the envelope, or it carries no
			// usable report.
			why := g.envelopeNotTheRuns(c.env, ref)
			if why == "" {
				why = envelopeReportUnusable(c.env)
			}
			if c.why == "" && why != "" {
				t.Fatalf("refused: %s", why)
			}
			if c.why != "" && !strings.Contains(why, c.why) {
				t.Fatalf("why = %q, want it to say %q", why, c.why)
			}
			got, _ := g.storedReportFor(context.Background(), ref, nil)
			if (got != nil) != (c.why == "") {
				t.Fatalf("storedReportFor = %+v, want a report %t", got, c.why == "")
			}
			if asked := store.calls(); len(asked) != 1 || asked[0] != c.stream {
				t.Fatalf("asked the store for %q, want the run's stream %q", asked, c.stream)
			}
		})
	}
}

// TestACanaryRunReadsItsOwnStreamNotItsAudits: the store is read under the
// run's trigger stream, never the audit the envelope names, so a canary
// posts its own stream's report and never the base audit's.
func TestACanaryRunReadsItsOwnStreamNotItsAudits(t *testing.T) {
	t.Parallel()
	store := &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		switch id {
		case canaryStream:
			return shadowEnvelope(t, reportStoreWriterSchedule+canaryStream+":"+goodRunTask, "compliance-audit", true, canaryStream, "Canary: clean."), nil
		case "compliance-audit":
			return storedEnvelope(t, "compliance-audit", time.Now().UTC(), storedReportJSON), nil
		}
		return nil, errReportStoreMissing
	}}
	g := &Gateway{reportStore: store, schedules: canaryWatch(canaryScheduleView()), scheduleClock: time.Now, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	ref := TaskRef{TriggerOrigin: lib.TriggerOriginBuiltin, TriggerStream: canaryStream, StartedAt: time.Now().Add(-time.Minute), ID: goodRunTask}
	got, _ := g.storedReportFor(context.Background(), ref, nil)
	if got == nil || got.Text != "Canary: clean." {
		t.Fatalf("read %+v, want the canary's own report", got)
	}
	if asked := store.calls(); len(asked) != 1 || asked[0] != canaryStream {
		t.Fatalf("asked the store for %q, want only %q", asked, canaryStream)
	}
}
