package hermesbridge

import (
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// getIncident reads the source of the stored row with the report: the alert
// runs' own for the post of an alert route's run, the scheduled reports'
// for a scheduled post, and "" for a row whose writer named none and for a
// store whose answer has no source.
func TestAStoredReportIsReadWithTheSourceOfItsRow(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct{ answer, source string }{
		"the post of an alert run":    {`{"chat_id":"C0HOME","thread_id":"1763100000.000100","report":"Alert report.","source":"` + lib.IncidentSourceAlert + `"}`, lib.IncidentSourceAlert},
		"a scheduled post":            {`{"chat_id":"C0HOME","thread_id":"1763100000.000100","report":"Alert report.","source":"` + lib.IncidentSourceSchedule + `"}`, lib.IncidentSourceSchedule},
		"a row with no source":        {`{"chat_id":"C0HOME","thread_id":"1763100000.000100","report":"Alert report.","source":""}`, ""},
		"an answer with no source":    {`{"chat_id":"C0HOME","thread_id":"1763100000.000100","report":"Alert report."}`, ""},
		"an answer with one more key": {`{"chat_id":"C0HOME","thread_id":"1763100000.000100","report":"Alert report.","source":"a2a-triage","later":"x"}`, "a2a-triage"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != incidentPath {
					t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
				}
				_, _ = io.WriteString(w, c.answer)
			}))
			t.Cleanup(srv.Close)
			b := retryBridge(strings.TrimPrefix(srv.URL, "http://"), time.Minute)
			got, err := b.getIncident(testCtx(t), incidentAddress{chatID: "C0HOME", threadID: "1763100000.000100"})
			if err != nil {
				t.Fatal(err)
			}
			if got.report != "Alert report." || got.source != c.source {
				t.Fatalf("getIncident = %+v, want the report with the source %q", got, c.source)
			}
		})
	}
}

// A reply under a stored report whose row has a source is attached as one
// under a row with none: the prompt is the same frame, and the source is on
// the log line of the attach and nowhere in the prompt.
func TestAPI_TheAttachLogLineNamesTheSourceOfTheRow(t *testing.T) {
	_, url := startServer(t)
	const report = "## checkout-gateway\n\nThe memory limit is too low."
	thread := [2]string{"C0HOME", "1712.0001"}
	store := newIncidentStore(t, map[[2]string]string{thread: report})
	store.sources = map[[2]string]string{thread: lib.IncidentSourceAlert}
	stub := newAPIStub(t, nil)
	var logs lockedBuffer
	startAPIBridge(t, url, stub, func(c *Config) {
		c.RouteURL, c.RouteKey = store.srv.URL, "kv-key"
		c.Logger = slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelInfo}))
	})
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-src", "ctx-src", "slack:C0HOME/1712.0001", "why does that matter?")
	if task := waitTerminal(t, c, "task-src"); task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	calls := stub.seen()
	want := incidentReplyOpen + report + incidentReplyClose + incidentReplyUser + "why does that matter?"
	if len(calls) != 1 || calls[0].prompt != want {
		t.Fatalf("API calls = %+v, want one with the frame of a row that has no source:\n%q", calls, want)
	}
	var attached []string
	for _, line := range strings.Split(logs.String(), "\n") {
		if strings.Contains(line, "pushed report attached to the reply under it") {
			attached = append(attached, line)
		}
	}
	if len(attached) != 1 || !strings.Contains(attached[0], "source="+lib.IncidentSourceAlert) {
		t.Fatalf("attach log lines = %q, want one with source=%s", attached, lib.IncidentSourceAlert)
	}
}

// A reply under a report that the gateway relayed with an incident source
// is attached as one under a relayed report with none: the prompt is the
// same frame, nothing is looked up, and the source is on the log line of the
// attach and nowhere in the prompt. A relayed report with no source logs an
// empty source. The key is the one that the attach of a stored row uses, so
// one word names the source on both paths.
func TestAPI_TheRelayAttachLogLineNamesTheIncidentSourceOfThePart(t *testing.T) {
	for name, source := range map[string]string{"the post of an alert run": lib.IncidentSourceAlert, "a report with no source": ""} {
		t.Run(name, func(t *testing.T) {
			_, url := startServer(t)
			const report = "## checkout-gateway\n\nThe memory limit is too low."
			store := newIncidentStore(t, map[[2]string]string{{"C0HOME", "1712.0002"}: "the stored copy"})
			stub := newAPIStub(t, nil)
			var logs lockedBuffer
			startAPIBridge(t, url, stub, func(c *Config) {
				c.RouteURL, c.RouteKey = store.srv.URL, "kv-key"
				c.Logger = slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelInfo}))
			})
			c := gatewayClient(t, url)
			relayed, err := lib.PushedReportPart(lib.PushedReport{Text: report, IncidentSource: source})
			if err != nil {
				t.Fatal(err)
			}

			submitParts(t, c, "task-relsrc", "ctx-relsrc", "slack:C0HOME/1712.0002", "why does that matter?", relayed)
			if task := waitTerminal(t, c, "task-relsrc"); task.State != lib.StateCompleted {
				t.Fatalf("state = %s, want completed", task.State)
			}
			want := incidentReplyOpen + report + incidentReplyClose + incidentReplyUser + "why does that matter?"
			if calls := stub.seen(); len(calls) != 1 || calls[0].prompt != want {
				t.Fatalf("API calls = %+v, want one with the frame of a relayed report that has no source:\n%q", calls, want)
			}
			if gets := store.seen(); len(gets) != 0 {
				t.Fatalf("lookups = %+v, want none", gets)
			}
			var attached []string
			for _, line := range strings.Split(logs.String(), "\n") {
				if strings.Contains(line, "pushed report attached from the gateway's relay") {
					attached = append(attached, line)
				}
			}
			wantKey := "source=" + source
			if source == "" {
				// The text handler quotes an empty value.
				wantKey = "source=\"\""
			}
			if len(attached) != 1 || !strings.Contains(attached[0], wantKey) {
				t.Fatalf("attach log lines = %q, want one with %s", attached, wantKey)
			}
		})
	}
}
