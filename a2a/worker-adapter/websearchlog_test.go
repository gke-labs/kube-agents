package workeradapter

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// webSearchLines is the web search lines of a JSON log.
func webSearchLines(t *testing.T, log string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, raw := range strings.Split(strings.TrimSpace(log), "\n") {
		if raw == "" {
			continue
		}
		var line map[string]any
		if err := json.Unmarshal([]byte(raw), &line); err != nil {
			t.Fatalf("log line %q: %v", raw, err)
		}
		if line["msg"] == webSearchesMsg {
			out = append(out, line)
		}
	}
	return out
}

// webSearchRun runs one task against a core-agent harness whose result line
// carries usage, with the adapter's log captured.
func webSearchRun(t *testing.T, session, taskID, usage string) (*lib.Task, string) {
	t.Helper()
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "a question")
	body := `echo '{"type":"init","session":"stub-` + taskID + `","model":"model-default"}'
read first || exit 1
echo '{"type":"result","text":"an answer","usage":` + usage + `}'
`
	log := &lockedLog{}
	cfg := adapterConfig(url, taskID, session, stub(t, body))
	cfg.Logger = slog.New(slog.NewJSONHandler(log, nil))
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	return foldTask(t, c, session, taskID), log.String()
}

// A core-agent result's web search count reaches the decoder's usage, and a
// bad count is that field dropped and named while the token counts stay.
func TestACoreAgentResultCarriesItsWebSearches(t *testing.T) {
	for _, c := range []struct {
		name, usage string
		want        lib.Usage
		dropped     []string
	}{
		{"a count", `{"input":150,"output":7,"web_searches":3}`, lib.Usage{InputTokens: 150, OutputTokens: 7, WebSearches: 3}, nil},
		{"no count", `{"input":150,"output":7}`, lib.Usage{InputTokens: 150, OutputTokens: 7}, nil},
		{"a negative count", `{"input":150,"output":7,"web_searches":-2}`, lib.Usage{InputTokens: 150, OutputTokens: 7}, []string{"usage.web_searches"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			dec := newCoreAgentDriver().NewDecoder()
			if _, err := dec.Decode([]byte(`{"type":"init","session":"s1","model":"m"}`)); err != nil {
				t.Fatal(err)
			}
			evs, err := dec.Decode([]byte(`{"type":"result","text":"ok","usage":` + c.usage + `}`))
			if err != nil {
				t.Fatal(err)
			}
			if len(evs) != 1 {
				t.Fatalf("got %d events, want 1", len(evs))
			}
			tel := evs[0].Telemetry
			c.want.Model = tel.usage.Model
			if tel.usage != c.want {
				t.Errorf("usage %+v, want %+v", tel.usage, c.want)
			}
			if strings.Join(tel.dropped, ",") != strings.Join(c.dropped, ",") {
				t.Errorf("dropped %v, want %v", tel.dropped, c.dropped)
			}
		})
	}
}

// A turn that searched publishes its count on the usage part and writes the
// one web search line: the count, the label of the content and the label of
// the line, on the task's logger.
func TestATurnsWebSearchesReachTheUsagePartAndTheLog(t *testing.T) {
	task, log := webSearchRun(t, "chat-otter-search1", "task-ws-1", `{"input":150,"output":7,"web_searches":3}`)
	got := usageParts(t, task)
	want := lib.Usage{Model: "model-default", InputTokens: 150, OutputTokens: 7, WebSearches: 3}
	if len(got) != 1 || got[0] != want {
		t.Fatalf("usage = %+v, want %+v", got, want)
	}
	lines := webSearchLines(t, log)
	if len(lines) != 1 {
		t.Fatalf("got %d web search lines, want 1:\n%s", len(lines), log)
	}
	line := lines[0]
	if line[webSearchesKey] != float64(3) || line[webSearchesContentKey] != webSearchesContentUntrusted || line[toolLineReportedByKey] != toolLineReportedByWorker {
		t.Errorf("web search line %v, want the count 3, content %q and reportedBy %q", line, webSearchesContentUntrusted, toolLineReportedByWorker)
	}
	if line[lib.LogKeyTask] != "task-ws-1" {
		t.Errorf("the web search line has the task key %v, want task-ws-1", line[lib.LogKeyTask])
	}
}

// A turn that did not search writes no web search line, and its usage part
// carries no count.
func TestATurnWithNoWebSearchWritesNoLine(t *testing.T) {
	task, log := webSearchRun(t, "chat-otter-search2", "task-ws-2", `{"input":150,"output":7}`)
	got := usageParts(t, task)
	if want := (lib.Usage{Model: "model-default", InputTokens: 150, OutputTokens: 7}); len(got) != 1 || got[0] != want {
		t.Fatalf("usage = %+v, want %+v", got, want)
	}
	if lines := webSearchLines(t, log); len(lines) != 0 {
		t.Errorf("a turn with no search wrote %d web search lines: %v", len(lines), lines)
	}
}
