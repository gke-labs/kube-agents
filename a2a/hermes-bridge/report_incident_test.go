package hermesbridge

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// incidentKV is session-kv's POST /v1/incidents as the bridge calls it,
// answering status for each write and recording the bodies.
type incidentKV struct {
	mu     sync.Mutex
	status int
	bodies []map[string]any
	auth   []string
	// rows is the table as session-kv keeps it: a write with replace
	// true replaces the thread's row, any other keeps the first.
	rows    map[string]string
	sources map[string]string
}

func (k *incidentKV) serve(t *testing.T) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != incidentStorePath {
			http.NotFound(w, r)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		_ = json.Unmarshal(raw, &body)
		k.mu.Lock()
		if k.rows == nil {
			k.rows, k.sources = map[string]string{}, map[string]string{}
		}
		row := fmt.Sprint(body["chat_id"], "|", body["thread_id"])
		kept := false
		if _, have := k.rows[row]; !have {
			k.rows[row], _ = body["report"].(string)
			k.sources[row], _ = body["source"].(string)
		} else if body["replace"] == true && k.sources[row] == body["source"] {
			k.rows[row], _ = body["report"].(string)
		} else {
			kept = true
		}
		k.bodies = append(k.bodies, body)
		k.auth = append(k.auth, r.Header.Get("Authorization"))
		status := k.status
		k.mu.Unlock()
		if status == 0 {
			status = http.StatusOK
		}
		w.WriteHeader(status)
		if kept {
			_, _ = io.WriteString(w, `{"status":"kept"}`)
			return
		}
		_, _ = io.WriteString(w, `{"status":"stored"}`)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func (k *incidentKV) writes() []map[string]any {
	k.mu.Lock()
	defer k.mu.Unlock()
	return append([]map[string]any(nil), k.bodies...)
}

// incidentBridge is a bridge whose session-kv is kv and which serves the
// Slack home C0HOME and the Google Chat home spaces/HOME.
func incidentBridge(t *testing.T, kv *incidentKV) *Bridge {
	t.Helper()
	srv := kv.serve(t)
	return &Bridge{cfg: Config{RouteURL: srv.URL, RouteKey: "kv-key", Logger: discardLogger(),
		IncidentSlackHome: "C0HOME", IncidentGchatHome: "spaces/HOME"}, routeClient: http.DefaultClient}
}

func keepRequest(t *testing.T, keep lib.IncidentKeep) []byte {
	t.Helper()
	data, err := json.Marshal(keep)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// TestAnIncidentIsStoredWhereItsThreadsReplyLooksForIt: a report posted in a
// home-channel thread is stored with session-kv's POST /v1/incidents, with the
// bearer, replace: true (the day's newest report is the one a reply reads)
// and its own source, under the address the bridge's own lookup reads for a reply in that
// thread: on Slack the channel and the bare ts, on Google Chat the space and
// the thread's full name.
func TestAnIncidentIsStoredWhereItsThreadsReplyLooksForIt(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name             string
		keep             lib.IncidentKeep
		replyKey         string
		wantChat, wantTh string
	}{
		{"slack bare ts", lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100"},
			"slack:C0HOME/1763100000.000100", "C0HOME", "1763100000.000100"},
		{"slack qualified ts", lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "C0HOME/1763100000.000100"},
			"slack:C0HOME/1763100000.000100", "C0HOME", "1763100000.000100"},
		{"gchat thread name", lib.IncidentKeep{Platform: lib.NotifyPlatformGchat, ChatID: "spaces/HOME", ThreadID: "spaces/HOME/threads/t1"},
			"gchat:spaces/HOME/threads/t1", "spaces/HOME", "spaces/HOME/threads/t1"},
		{"gchat bare thread", lib.IncidentKeep{Platform: lib.NotifyPlatformGchat, ChatID: "spaces/HOME", ThreadID: "t1"},
			"gchat:spaces/HOME/threads/t1", "spaces/HOME", "spaces/HOME/threads/t1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			kv := &incidentKV{}
			b := incidentBridge(t, kv)
			tc.keep.Report = "Two findings."
			if err := b.keepIncident(keepRequest(t, tc.keep)); err != nil {
				t.Fatal(err)
			}
			got := kv.writes()
			if len(got) != 1 || got[0]["chat_id"] != tc.wantChat || got[0]["thread_id"] != tc.wantTh || got[0]["report"] != "Two findings." ||
				got[0]["replace"] != true || got[0]["source"] != incidentStoreSource {
				t.Fatalf("writes = %v", got)
			}
			if kv.auth[0] != "Bearer kv-key" {
				t.Fatalf("auth = %q", kv.auth[0])
			}
			read, ok := incidentThread(tc.replyKey)
			if !ok || read.chatID != tc.wantChat || read.threadID != tc.wantTh {
				t.Fatalf("a reply in %s reads %+v; the write went to (%s, %s)", tc.replyKey, read, tc.wantChat, tc.wantTh)
			}
		})
	}
}

// TestAnIncidentKeepsTheSourceItNames: a request naming one of the
// gateway's sources, a thread delivery's or the alert runs' own, is stored
// under it; one naming none under the scheduled reports'; one naming any
// other is refused and stores nothing.
func TestAnIncidentKeepsTheSourceItNames(t *testing.T) {
	t.Parallel()
	keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: "Triage report."}
	for _, tc := range []struct{ source, want string }{
		{"a2a-watch", "a2a-watch"}, {lib.IncidentSourceAlert, lib.IncidentSourceAlert}, {"", incidentStoreSource},
	} {
		kv := &incidentKV{}
		b := incidentBridge(t, kv)
		k := keep
		k.Source = tc.source
		if err := b.keepIncident(keepRequest(t, k)); err != nil {
			t.Fatal(err)
		}
		if got := kv.writes(); len(got) != 1 || got[0]["source"] != tc.want || got[0]["replace"] != true {
			t.Fatalf("source %q: writes = %v, want source %q", tc.source, got, tc.want)
		}
	}
	for _, bad := range []string{"kanban", "a2a-Triage", "a2a-", "a2a-" + strings.Repeat("a", 29), lib.IncidentSourceSchedule} {
		kv := &incidentKV{}
		b := incidentBridge(t, kv)
		k := keep
		k.Source = bad
		if err := b.keepIncident(keepRequest(t, k)); err == nil {
			t.Fatalf("source %q accepted", bad)
		}
		if got := kv.writes(); len(got) != 0 {
			t.Fatalf("source %q: writes = %v, want none", bad, got)
		}
	}
}

// TestAnIncidentOutsideTheServedChannelsIsRefused: a write naming a channel
// this install's chat backend does not serve is refused and stores nothing,
// so the gateway cannot attach a report to an arbitrary thread; the Slack
// home a gateway learned, read from its projected file, is served.
func TestAnIncidentOutsideTheServedChannelsIsRefused(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b := incidentBridge(t, kv)
	for name, keep := range map[string]lib.IncidentKeep{
		"another slack channel":   {Platform: lib.NotifyPlatformSlack, ChatID: "C0OTHER", ThreadID: "1763100000.000100", Report: "x"},
		"another space":           {Platform: lib.NotifyPlatformGchat, ChatID: "spaces/OTHER", ThreadID: "spaces/OTHER/threads/t1", Report: "x"},
		"a platform with no home": {Platform: "discord", ChatID: "C0HOME", ThreadID: "1", Report: "x"},
	} {
		if err := b.keepIncident(keepRequest(t, keep)); err == nil {
			t.Errorf("%s: kept", name)
		}
	}
	for name, raw := range map[string]string{
		"a thread of another channel": `{"platform":"slack","chat_id":"C0HOME","thread_id":"C0OTHER/1763100000.000100","report":"x"}`,
		"a thread of another space":   `{"platform":"google_chat","chat_id":"spaces/HOME","thread_id":"spaces/OTHER/threads/t1","report":"x"}`,
		"not a ts":                    `{"platform":"slack","chat_id":"C0HOME","thread_id":"abc","report":"x"}`,
		"no report":                   `{"platform":"slack","chat_id":"C0HOME","thread_id":"1763100000.000100","report":" "}`,
		"a report over the cap":       `{"platform":"slack","chat_id":"C0HOME","thread_id":"1763100000.000100","report":"` + strings.Repeat("x", incidentReportMaxBytes+1) + `"}`,
	} {
		if err := b.keepIncident([]byte(raw)); err == nil {
			t.Errorf("%s: kept", name)
		}
	}
	if got := kv.writes(); len(got) != 0 {
		t.Fatalf("stored %v", got)
	}

	// The learned home, projected into the pod.
	file := filepath.Join(t.TempDir(), "slack_home")
	if err := os.WriteFile(file, []byte("C0LEARNED\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	b.cfg.IncidentSlackHome, b.cfg.IncidentSlackHomeFile = "", file
	learned := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0LEARNED", ThreadID: "1763100000.000100", Report: "x"}
	if err := b.keepIncident(keepRequest(t, learned)); err != nil {
		t.Fatalf("the learned home was refused: %v", err)
	}
	elsewhere := learned
	elsewhere.ChatID = "C0OTHER"
	if err := b.keepIncident(keepRequest(t, elsewhere)); err == nil {
		t.Fatal("kept in a Slack channel that isn't the learned home")
	}
	b.cfg.IncidentSlackHomeFile = ""
	if err := b.keepIncident(keepRequest(t, learned)); err == nil {
		t.Fatal("kept with no served channel at all")
	}

	// A learned Google Chat home, projected the same way.
	gfile := filepath.Join(t.TempDir(), "gchat_home")
	if err := os.WriteFile(gfile, []byte("spaces/LEARNED\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	b.cfg.IncidentGchatHome, b.cfg.IncidentGchatHomeFile = "", gfile
	glearned := lib.IncidentKeep{Platform: lib.NotifyPlatformGchat, ChatID: "spaces/LEARNED", ThreadID: "spaces/LEARNED/threads/t1", Report: "x"}
	if err := b.keepIncident(keepRequest(t, glearned)); err != nil {
		t.Fatalf("the learned Google Chat home was refused: %v", err)
	}
	other := glearned
	other.ChatID, other.ThreadID = "spaces/OTHER", "spaces/OTHER/threads/t1"
	if err := b.keepIncident(keepRequest(t, other)); err == nil {
		t.Fatal("kept in a Google Chat space that isn't the learned home")
	}
	b.cfg.IncidentGchatHomeFile = ""
	if err := b.keepIncident(keepRequest(t, glearned)); err == nil {
		t.Fatal("kept a Google Chat write with no served channel")
	}
}

// TestTheIncidentRouteAnswersOverTheBus: the gateway's request on
// lib.IncidentSubject, its reply in the gateway's namespace, is answered ok
// once session-kv stores it, with session-kv's refusal when it does not, and
// a request whose reply is outside the namespace gets no answer.
func TestTheIncidentRouteAnswersOverTheBus(t *testing.T) {
	t.Parallel()
	_, url := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, url, lib.WithName("bridge-incident-test"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	kv := &incidentKV{}
	b := incidentBridge(t, kv)
	b.c = client
	sub := b.serveIncidents()
	if sub == nil {
		t.Fatal("the route was not bound")
	}
	t.Cleanup(sub.Stop)

	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	ask := func(reply string) (lib.IncidentKeepResult, error) {
		in, err := nc.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = in.Unsubscribe() }()
		body := keepRequest(t, lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: "Two findings."})
		if err := nc.PublishRequest(lib.IncidentSubject, reply, body); err != nil {
			t.Fatal(err)
		}
		msg, err := in.NextMsg(2 * time.Second)
		if err != nil {
			return lib.IncidentKeepResult{}, err
		}
		var r lib.IncidentKeepResult
		if err := json.Unmarshal(msg.Data, &r); err != nil {
			t.Fatal(err)
		}
		return r, nil
	}
	if r, err := ask(lib.IncidentReplyPrefix + "r1"); err != nil || !r.OK {
		t.Fatalf("answer = %+v (%v), want ok", r, err)
	}
	kv.mu.Lock()
	kv.status = http.StatusServiceUnavailable
	kv.mu.Unlock()
	if r, err := ask(lib.IncidentReplyPrefix + "r2"); err != nil || r.OK || r.Error == "" {
		t.Fatalf("answer = %+v (%v), want session-kv's refusal", r, err)
	}
	if _, err := ask("_INBOX.elsewhere"); err == nil {
		t.Fatal("a request with a reply outside the gateway's namespace was answered")
	}
}

// TestTheNewestReportInAThreadIsTheOneKept: two reports posted into one
// thread leave the second stored, since the bridge asks session-kv to
// replace; and a request carrying a field this bridge does not know (a newer
// gateway) is still kept.
func TestTheNewestReportInAThreadIsTheOneKept(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b := incidentBridge(t, kv)
	for _, report := range []string{"The day's first report.", "The day's second report."} {
		keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: report}
		if err := b.keepIncident(keepRequest(t, keep)); err != nil {
			t.Fatal(err)
		}
	}
	kv.mu.Lock()
	got := kv.rows["C0HOME|1763100000.000100"]
	kv.mu.Unlock()
	if got != "The day's second report." {
		t.Fatalf("stored %q, want the second report", got)
	}
	newer := `{"platform":"slack","chat_id":"C0HOME","thread_id":"1763100000.000200","report":"x","priority":"high"}`
	if err := b.keepIncident([]byte(newer)); err != nil {
		t.Fatalf("a request with an unknown field was refused: %v", err)
	}
}

// TestIncidentWritesPastTheCapAreAnsweredBusy: with every slot taken, a
// write is answered busy at once and stores nothing.
func TestIncidentWritesPastTheCapAreAnsweredBusy(t *testing.T) {
	t.Parallel()
	_, url := startServer(t)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	kv := &incidentKV{}
	b := incidentBridge(t, kv)
	b.incidentSlots = make(chan struct{}, incidentKeepsInFlight)
	for range incidentKeepsInFlight {
		b.incidentSlots <- struct{}{}
	}
	if _, err := nc.Subscribe(lib.IncidentSubject, b.answerIncident); err != nil {
		t.Fatal(err)
	}
	body := keepRequest(t, lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: "x"})
	reply := lib.IncidentReplyPrefix + "busy"
	in, err := nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	if err := nc.PublishRequest(lib.IncidentSubject, reply, body); err != nil {
		t.Fatal(err)
	}
	msg, err := in.NextMsg(2 * time.Second)
	if err != nil {
		t.Fatal(err)
	}
	var r lib.IncidentKeepResult
	if err := json.Unmarshal(msg.Data, &r); err != nil || r.OK || r.Error != errIncidentBusy.Error() {
		t.Fatalf("answer = %s (%v), want busy", msg.Data, err)
	}
	if got := kv.writes(); len(got) != 0 {
		t.Fatalf("stored %v past the cap", got)
	}
}

// TestAnotherWritersReportInAThreadIsLeftAndSaidSo: a home thread whose
// report another writer stored (session-kv answers that it kept it) is not
// counted as kept for the scheduled report: the bridge answers an error the
// gateway logs.
func TestAnotherWritersReportInAThreadIsLeftAndSaidSo(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{rows: map[string]string{"C0HOME|1763100000.000100": "a triage card's report"},
		sources: map[string]string{"C0HOME|1763100000.000100": ""}}
	b := incidentBridge(t, kv)
	keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: "Scheduled."}
	if err := b.keepIncident(keepRequest(t, keep)); err == nil || !strings.Contains(err.Error(), "another writer") {
		t.Fatalf("err = %v, want the other writer's report named as kept", err)
	}
	kv.mu.Lock()
	defer kv.mu.Unlock()
	if got := kv.rows["C0HOME|1763100000.000100"]; got != "a triage card's report" {
		t.Fatalf("stored %q", got)
	}
}

// The bridge stores rows only under the gateway's sources (a2a-schedule, or a
// kept source: a2a-alert or a thread delivery's a2a-*), and an apply acts on
// none of them: lib.IncidentApplySources holds only the kanban notifier's
// today. a2a-triage is one the bridge stores (TestATriageReportIsKeptFirstWins)
// but stays off the apply list until #10588's later PR adds it with its eval
// case and a producer; this test is to be changed with that, not around it.
func TestBridgeStoredSourcesStayOffTheApplyListUntil10588AddsA2ATriage(t *testing.T) {
	if !lib.ValidKeptIncidentSource(lib.IncidentSourceTriage) {
		t.Errorf("%s is not a source the gateway may ask the bridge to store under", lib.IncidentSourceTriage)
	}
	for _, source := range lib.IncidentApplySources() {
		if source == incidentStoreSource {
			t.Errorf("the bridge's default source %q is on the apply list", source)
		}
		if lib.ValidKeptIncidentSource(source) {
			t.Errorf("apply source %q is one the gateway may ask the bridge to store under", source)
		}
	}
	for _, source := range lib.IncidentApplySources() {
		kv := &incidentKV{}
		b := incidentBridge(t, kv)
		keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: "r", Source: source}
		if err := b.keepIncident(keepRequest(t, keep)); err == nil {
			t.Errorf("a keep under apply source %q was stored", source)
		}
		if got := kv.writes(); len(got) != 0 {
			t.Errorf("source %q: writes = %v, want none", source, got)
		}
	}
}

// triageOffers is a triage report that offers options (lib.ActionableReport).
const triageOffers = "## What's wrong\nOOMKilled.\n\n## What to do\n- **Option A (Raise the limit):** edit it.\n"

// TestATriageReportIsKeptFirstWins: a report under a2a-triage is written
// without replace, so session-kv keeps the thread's first; every other
// gateway source still replaces its own row.
func TestATriageReportIsKeptFirstWins(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b := incidentBridge(t, kv)
	keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: triageOffers, Source: lib.IncidentSourceTriage}
	if err := b.keepIncident(keepRequest(t, keep)); err != nil {
		t.Fatal(err)
	}
	later := keep
	later.Report = "## What to do\n- **Option B (Other):** other.\n"
	_ = b.keepIncident(keepRequest(t, later))
	got := kv.writes()
	if len(got) != 2 || got[0]["replace"] != false || got[1]["replace"] != false || got[0]["source"] != lib.IncidentSourceTriage {
		t.Fatalf("writes = %v, want two under %s without replace", got, lib.IncidentSourceTriage)
	}
	kv.mu.Lock()
	defer kv.mu.Unlock()
	if row := kv.rows["C0HOME|1763100000.000100"]; row != triageOffers {
		t.Fatalf("row = %q, want the first report", row)
	}
}

// TestATriageReportThatOffersNothingIsNotKept: the bridge checks a2a-triage
// as the gateway does, so a failure notice or a report with no options is
// refused and stores nothing, whatever the gateway that asked.
func TestATriageReportThatOffersNothingIsNotKept(t *testing.T) {
	t.Parallel()
	for _, report := range []string{
		"Triage run did not finish: the run timed out after 600s.",
		"## What's wrong\nNothing broke.\n\n## What to do\n- Wait for the rollout.\n",
	} {
		kv := &incidentKV{}
		b := incidentBridge(t, kv)
		keep := lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: "C0HOME", ThreadID: "1763100000.000100", Report: report, Source: lib.IncidentSourceTriage}
		if err := b.keepIncident(keepRequest(t, keep)); err == nil {
			t.Errorf("%q was kept", report)
		}
		if got := kv.writes(); len(got) != 0 {
			t.Errorf("%q: writes = %v, want none", report, got)
		}
	}
}
