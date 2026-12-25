package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// TestOnlyARefusedCallLineReachesTheWorkerLog: of everything a harness
// writes to stderr, only lines in the refused-call format are logged, each
// once with its tool and reason, whether a write splits a line or holds
// several; other text, a line that only starts like one, and an over-long
// line are never logged, in whole or in part.
func TestOnlyARefusedCallLineReachesTheWorkerLog(t *testing.T) {
	var out bytes.Buffer
	r := &refusalLines{log: slog.New(slog.NewJSONHandler(&out, nil)).With("task", "t1")}
	for _, w := range []string{
		"some model text: tool refused: \"bash\" (no allow rule matches)\n",
		"tool refused: \"ba",
		"sh\" (no allow rule matches)\ntool refused: \"read_file\" (outside the workspace)\n",
		"tool refused: \"bash\" (no allow rule matches) and the command was secret\n",
		"tool refused: \"x\\nforged\" (no such tool)\n",
		"tool refused: \"" + strings.Repeat("a", 600) + "\" (no such tool)\n",
		"tool refused: \"grep\" (outside the workspace) call \"adk-7f3a\"\n",
		"tool refused: \"grep\" (outside the workspace) call \"x\" and more\n",
		"tool refused: \"edit_file\" (not in the turn's grant)",
	} {
		if _, err := r.Write([]byte(w)); err != nil {
			t.Fatal(err)
		}
	}
	var got []string
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if rec["task"] != "t1" {
			t.Errorf("record %v has no task", rec)
		}
		entry := rec["tool"].(string) + "|" + rec["reason"].(string)
		if call, ok := rec["call"].(string); ok {
			entry += "|" + call
		}
		got = append(got, entry)
	}
	want := []string{"bash|no allow rule matches", "read_file|outside the workspace", "x\nforged|no such tool", "grep|outside the workspace|adk-7f3a"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("logged %q, want %q", got, want)
	}
	if strings.Contains(out.String(), "secret") || strings.Contains(out.String(), "model text") {
		t.Errorf("non-refusal text reached the log: %s", out.String())
	}
}

// TestARefusedCallTheHarnessReportsReachesTheWorkerLog: end to end, a
// refused-call line the harness writes to stderr lands in the adapter's log
// with the task's id; the rest of its stderr doesn't.
func TestARefusedCallTheHarnessReportsReachesTheWorkerLog(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-refusal-a1", "task-refusal-1"
	submit(t, c, session, taskID, "try it")
	harness := stub(t, `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo 'chatter with a secret' >&2
echo 'tool refused: "bash" (no allow rule matches)' >&2
echo '{"type":"result","text":"ok"}'
`)
	cfg := adapterConfig(url, taskID, session, harness)
	var logs syncBuffer
	cfg.Logger = slog.New(slog.NewJSONHandler(&logs, nil))
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.err != nil {
		t.Fatalf("run: %v", out.err)
	}
	var found int
	for _, line := range strings.Split(logs.String(), "\n") {
		if strings.Contains(line, "the harness refused a tool call") {
			found++
			if !strings.Contains(line, `"task":"`+taskID+`"`) || !strings.Contains(line, `"tool":"bash"`) {
				t.Errorf("refusal record %s", line)
			}
		}
	}
	if found != 1 {
		t.Errorf("%d refusal records, want 1: %s", found, logs.String())
	}
	if strings.Contains(logs.String(), "secret") {
		t.Errorf("other stderr reached the log: %s", logs.String())
	}
}

// TestACoreAgentToolCallsActivityCarriesItsCallID: end to end, a core-agent
// tool call's activity entry carries the harness's call id as callId beside
// the tool and its scrubbed title, so it joins a refused-call record; the
// call's arguments are not published (no input key, and the title stops at
// the subcommand). A call with no id, or with an id outside
// activityCallID's alphabet or length bound, gets no callId key at all.
func TestACoreAgentToolCallsActivityCarriesItsCallID(t *testing.T) {
	maxLenID := strings.Repeat("a", 128)
	overLenID := strings.Repeat("a", 129)
	for _, c := range []struct {
		name, script string
		driver       Driver
		wantCallID   string
	}{
		{"core-agent", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","id":"adk-42","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"tool_result","id":"adk-42","tool":"bash","text":"ok"}'
echo '{"type":"result","text":"done"}'
`, NewCoreAgentDriver(coreagentwire.Policy{}, nil), "adk-42"},
		{"default-driver", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","id":"toolu_1","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"result","text":"done"}'
`, nil, "toolu_1"},
		{"no-id", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"result","text":"done"}'
`, nil, ""},
		{"off-shape-id", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","id":"toolu 1/../x","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"result","text":"done"}'
`, nil, ""},
		{"max-len-id", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","id":"` + maxLenID + `","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"result","text":"done"}'
`, nil, maxLenID},
		{"over-len-id", `
read first || exit 1
echo '{"type":"init","session":"s1","model":"m"}'
echo '{"type":"tool_call","id":"` + overLenID + `","tool":"bash","input":{"command":"kubectl get pods --token=ARG-SECRET-MARKER"}}'
echo '{"type":"result","text":"done"}'
`, nil, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			url := startServer(t)
			cl := testClient(t, url)
			session, taskID := "chat-callid-"+c.name, "task-callid-"+c.name
			submit(t, cl, session, taskID, "look")
			if c.driver != nil {
				// core-agent's PrepareTurn wants the adapter as the
				// container's init; this stands in for it.
				useRespawnScope(t)
			}
			cfg := adapterConfig(url, taskID, session, stub(t, c.script))
			cfg.Driver = c.driver
			if out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second); out.err != nil {
				t.Fatalf("run: %v", out.err)
			}
			a := foldTask(t, cl, session, taskID).Artifact(lib.ArtifactActivity)
			if a == nil || len(a.Parts) != 1 {
				t.Fatalf("activity artifact %+v, want one entry", a)
			}
			var entry map[string]json.RawMessage
			if err := json.Unmarshal(a.Parts[0].Data, &entry); err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(a.Parts[0].Data), "ARG-SECRET-MARKER") {
				t.Errorf("the entry %s carries a value from the call's arguments", a.Parts[0].Data)
			}
			if raw, has := entry["input"]; has {
				t.Errorf("the entry carries input %s, want none", raw)
			}
			var title string
			if err := json.Unmarshal(entry["title"], &title); err != nil || title == "" || strings.Contains(title, "pods") {
				t.Errorf("title %s, want a non-empty title without the call's arguments", entry["title"])
			}
			raw, has := entry["callId"]
			if c.wantCallID == "" {
				if has {
					t.Errorf("entry %s has a callId, want none", a.Parts[0].Data)
				}
				return
			}
			var id string
			if err := json.Unmarshal(raw, &id); err != nil || id != c.wantCallID {
				t.Errorf("callId %s, want %q", raw, c.wantCallID)
			}
		})
	}
}

// TestOnlyTheExactCutRetryLineReachesTheWorkerLog: the harness's line for a
// model call it sends again after a cut (#9058) is logged with its
// milliseconds as a field; a line that adds anything to it, or puts anything
// before it, is dropped whole.
func TestOnlyTheExactCutRetryLineReachesTheWorkerLog(t *testing.T) {
	var out bytes.Buffer
	r := &refusalLines{log: slog.New(slog.NewJSONHandler(&out, nil)).With("task", "t1")}
	p := coreagentwire.ModelCutRetryLogPrefix
	for _, w := range []string{
		p + "120004 ms; retrying once\n",
		p + "5 ms; retrying once and the prompt was secret\n",
		"model text: " + p + "7 ms; retrying once\n",
		p + "-3 ms; retrying once\n",
		p + "1234567890 ms; retrying once\n",
		p + "secret ms; retrying once\n",
		p + "88",
		" ms; retrying once\n",
	} {
		if _, err := r.Write([]byte(w)); err != nil {
			t.Fatal(err)
		}
	}
	var got []string
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if rec["task"] != "t1" {
			t.Errorf("record %v has no task", rec)
		}
		got = append(got, fmt.Sprint(rec["cutAfterMs"]))
	}
	if want := []string{"120004", "88"}; strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("logged cutAfterMs %q, want %q", got, want)
	}
	if strings.Contains(out.String(), "secret") || strings.Contains(out.String(), "model text") {
		t.Errorf("other text reached the log: %s", out.String())
	}
}

// TestOnlyTheExactRefusedWebSearchLineReachesTheWorkerLog: the harness's line
// for a model route that refused a request with web search is logged once
// for each such line; a line that adds anything to it, or puts anything
// before it, is dropped whole.
func TestOnlyTheExactRefusedWebSearchLineReachesTheWorkerLog(t *testing.T) {
	var out bytes.Buffer
	r := &refusalLines{log: slog.New(slog.NewJSONHandler(&out, nil)).With("task", "t1")}
	l := coreagentwire.WebSearchRefusedLogLine
	for _, w := range []string{
		l + "\n",
		l + " and the prompt was secret\n",
		"model text: " + l + "\n",
		l[:len(l)-1] + "\n",
		l,
		"\n",
	} {
		if _, err := r.Write([]byte(w)); err != nil {
			t.Fatal(err)
		}
	}
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("the worker logged %d lines, want 2 (the exact line, whole and in two writes): %s", len(lines), out.String())
	}
	for _, line := range lines {
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if rec["task"] != "t1" || !strings.Contains(fmt.Sprint(rec["msg"]), "refused a request that carried web search") {
			t.Errorf("record %v, want the refused-web-search record of task t1", rec)
		}
	}
	if strings.Contains(out.String(), "secret") || strings.Contains(out.String(), "model text") {
		t.Errorf("other text reached the log: %s", out.String())
	}
}

// TestOnlyTheExactStreamErrorLineReachesTheWorkerLog: the harness's line for
// a streamed model call attempt that ended in an error (#9504) is logged with
// its counts as fields; a line that adds anything, puts anything before it,
// or bends a field is dropped whole.
func TestOnlyTheExactStreamErrorLineReachesTheWorkerLog(t *testing.T) {
	var out bytes.Buffer
	r := &refusalLines{log: slog.New(slog.NewJSONHandler(&out, nil)).With("task", "t1")}
	p := coreagentwire.ModelStreamErrorLogPrefix
	for _, w := range []string{
		p + "73226 ms; text 65875 B, thought 0 B, function call false, silent 12 ms\n",
		p + "5 ms; text 1 B, thought 0 B, function call false, silent 0 ms and the prompt was secret\n",
		"model text: " + p + "7 ms; text 1 B, thought 0 B, function call false, silent 0 ms\n",
		p + "5 ms; text secret B, thought 0 B, function call false, silent 0 ms\n",
		p + "5 ms; text 1 B, thought 0 B, function call maybe, silent 0 ms\n",
		p + "128265 ms; text 0 B, thought 3695 B, function call true, silent 120004 ms\n",
		p + "125473 ms; text 183 B, thought 0 B, function call true, silent 120004 ms, finish STOP\n",
		p + "9 ms; text 1 B, thought 0 B, function call false, silent 0 ms, finish stop\n",
		p + "9 ms; text 1 B, thought 0 B, function call false, silent 0 ms, finish STOP and more\n",
	} {
		if _, err := r.Write([]byte(w)); err != nil {
			t.Fatal(err)
		}
	}
	var got []string
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if rec["task"] != "t1" {
			t.Errorf("record %v has no task", rec)
		}
		got = append(got, fmt.Sprintf("%v/%v/%v/%v/%v/%v", rec["afterMs"], rec["textBytes"], rec["thoughtBytes"], rec["functionCall"], rec["silentMs"], rec["finishReason"]))
	}
	if want := []string{"73226/65875/0/false/12/unknown", "128265/0/3695/true/120004/unknown", "125473/183/0/true/120004/STOP"}; strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("logged %q, want %q", got, want)
	}
	if strings.Contains(out.String(), "secret") || strings.Contains(out.String(), "model text") || strings.Contains(out.String(), "maybe") {
		t.Errorf("other text reached the log: %s", out.String())
	}
}
