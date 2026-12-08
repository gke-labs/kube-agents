package gateway

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// syncBuffer is a bytes.Buffer safe for the gateway's goroutines to write
// while the test reads it.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// logRecords parses the JSON log (the handler cmd/gateway uses) into one map
// per line, keeping those whose msg is msg. A record that is not one line of
// valid JSON fails the test: that is the log-injection shape.
func logRecords(t *testing.T, logs *syncBuffer, msg string) []map[string]any {
	t.Helper()
	var out []map[string]any
	sc := bufio.NewScanner(strings.NewReader(logs.String()))
	sc.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for sc.Scan() {
		var rec map[string]any
		if err := json.Unmarshal(sc.Bytes(), &rec); err != nil {
			t.Fatalf("log line is not one JSON record: %v: %q", err, sc.Text())
		}
		if rec["msg"] == msg {
			out = append(out, rec)
		}
	}
	return out
}

// publishTerminal publishes a final status with message text on subject, from
// party: the executor's own on the events subject, the gateway's on the
// supervisor subject (an executor is not its own supervisor).
func publishTerminal(t *testing.T, r *rig, origin *lib.Envelope, party lib.Party, subject string, state lib.TaskState, text string) {
	t.Helper()
	update := lib.StatusUpdate{
		TaskID: origin.TaskID, ContextID: origin.ContextID,
		Status: lib.TaskStatus{State: state},
		Final:  true,
	}
	if text != "" {
		update.Status.Message = &lib.Message{Role: "agent", MessageID: "msg-terminal",
			Parts: []lib.Part{{Kind: "text", Text: text}}}
	}
	payload, err := json.Marshal(update)
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewStatusUpdateEnvelope(party, origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.bus.Publish(context.Background(), subject, env); err != nil {
		t.Fatal(err)
	}
}

// Each terminal the relay delivers logs one "task terminal" line that joins
// its "ingress" line on taskId and names how the task ended: state, whose
// word (executor or supervisor) and the executor's reason token. Before this
// line the gateway logged a task going out and nothing about how it ended
// (#2406).
func TestTaskTerminalLogsOneLinePerTerminal(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name       string
		state      lib.TaskState
		supervisor bool
		message    string
		wantReason string
		wantCause  string // "" means the line has no cause key
	}{
		{name: "completed", state: lib.StateCompleted, wantReason: ""},
		{name: "failed", state: lib.StateFailed,
			message: "reason: hermes-exited-nonzero - exit status 1; stdout tail: ; stderr tail: boom", wantReason: "hermes-exited-nonzero"},
		{name: "canceled", state: lib.StateCanceled, message: "reason: canceled-by-request", wantReason: "canceled-by-request"},
		{name: "rejected", state: lib.StateRejected,
			message: "reason: capability-refused - the verifier could not be reached", wantReason: "capability-refused"},
		{name: "failed-by-supervisor", state: lib.StateFailed, supervisor: true,
			message: "reason: bridge-died-without-terminal-event", wantReason: "bridge-died-without-terminal-event"},
		// #7966: a harness's API error reads "success" as its token, so the
		// line also carries a cause classified from the detail: fixed words
		// and a status code, never the executor's text.
		{name: "failed-claude-api-error", state: lib.StateFailed,
			message:    "reason: success\npartial output:\nAPI Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\nsecond line",
			wantReason: "success", wantCause: "api-error-529-overloaded_error"},
		{name: "failed-core-agent-cut-stream", state: lib.StateFailed,
			message:    "reason: error_during_execution - gemini: the streamed answer ended before the model finished it\npartial output:\nhalf an answer",
			wantReason: "error_during_execution", wantCause: "incomplete-stream"},
		// A core-agent failure whose detail matches no shape logs the
		// constant, never the detail (#7966).
		{name: "failed-core-agent-unknown", state: lib.StateFailed,
			message:    "reason: error_during_execution - turn: something new password=hunter2-example",
			wantReason: "error_during_execution", wantCause: "unknown"},
		// Only the executor's own failed terminal gets a cause: a
		// supervisor's words are the gateway's, and its token says it all.
		{name: "failed-by-supervisor-no-cause", state: lib.StateFailed, supervisor: true,
			message: "reason: bridge-died-without-terminal-event\nAPI Error: 529", wantReason: "bridge-died-without-terminal-event"},
		{name: "canceled-no-cause", state: lib.StateCanceled,
			message: "reason: success\nAPI Error: 529", wantReason: "success"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			logs := &syncBuffer{}
			r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
			conv := "discord:g1/thread-terminal-log-" + tc.name
			r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tl-1", Text: "start"}
			origin := r.awaitTask(t, "platform")
			exec := r.execFor(t, origin, "platform")
			if err := exec.PublishStatus(context.Background(), lib.StateSubmitted, false); err != nil {
				t.Fatal(err)
			}
			if tc.state == lib.StateCompleted {
				if err := exec.PublishArtifact(context.Background(), lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "done"}}}); err != nil {
					t.Fatal(err)
				}
			}
			party, subject, wantSource := lib.Party{Session: "platform"}, lib.TaskEventsSubject("platform", origin.TaskID), TerminalFromExecutor
			if tc.supervisor {
				party, subject, wantSource = gatewayParty, lib.TaskSupervisorSubject("platform", origin.TaskID), TerminalFromSupervisor
			}
			publishTerminal(t, r, origin, party, subject, tc.state, tc.message)

			waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, "task terminal")) > 0 })
			holdsAt(t, "task terminal lines", 1, func() int { return len(logRecords(t, logs, "task terminal")) })

			got := logRecords(t, logs, "task terminal")
			ingress := logRecords(t, logs, "ingress")
			if len(ingress) != 1 {
				t.Fatalf("want one ingress line, got %d", len(ingress))
			}
			line := got[0]
			want := map[string]any{
				"level":        "INFO",
				"taskId":       origin.TaskID,
				"conversation": conv,
				"addressee":    "platform",
				"state":        string(tc.state),
				"source":       string(wantSource),
				"reason":       tc.wantReason,
			}
			for k, v := range want {
				if line[k] != v {
					t.Errorf("%s = %v, want %v (line %v)", k, line[k], v, line)
				}
			}
			if c, has := line["cause"]; tc.wantCause == "" && has {
				t.Errorf("cause = %v, want none (line %v)", c, line)
			} else if tc.wantCause != "" && c != tc.wantCause {
				t.Errorf("cause = %v, want %q (line %v)", c, tc.wantCause, line)
			}
			if raw, _ := json.Marshal(line); strings.Contains(string(raw), "hunter2") {
				t.Errorf("the executor's detail reached the line: %v", line)
			}
			// The pairing the issue asks for: the same keys as ingress.
			for _, k := range []string{"taskId", "conversation", "addressee"} {
				if line[k] != ingress[0][k] {
					t.Errorf("%s does not join ingress: %v vs %v", k, line[k], ingress[0][k])
				}
			}
		})
	}
}

// The reason is the executor's, and the bus carries whatever a publisher
// wrote: a forged token with a newline must not start a second log record,
// and the detail (the bridge puts subprocess output there) stays out of the
// log: only a cause classified from it is (terminalCause).
func TestTaskTerminalLogKeepsOnlyASafeReasonToken(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	conv := "discord:g1/thread-terminal-log-forged"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tl-2", Text: "start"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishStatus(context.Background(), lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}
	const forged = "reason: spawn-failed\n{\"level\":\"INFO\",\"msg\":\"task terminal\",\"state\":\"completed\"} - stderr tail: API_TOKEN=sk-live-0123456789"
	publishTerminal(t, r, origin, lib.Party{Session: "platform"}, lib.TaskEventsSubject("platform", origin.TaskID), lib.StateFailed, forged)

	// The chat reads the token's plain sentence, and the detail, with the
	// credential the bridge put in a stderr tail, never reaches the room
	// (reasonInPlainWords).
	waitFor(t, "the forged failure posts to chat", func() bool {
		for _, p := range r.adapter.postTexts() {
			if p == noticeFailed+noticeDetailSeparator+reasonSentences["spawn-failed"] {
				return true
			}
		}
		return false
	})
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, "sk-live") {
			t.Fatalf("the forged detail reached chat: %q", p)
		}
	}
	waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, "task terminal")) > 0 })
	holdsAt(t, "task terminal lines", 1, func() int { return len(logRecords(t, logs, "task terminal")) })

	got := logRecords(t, logs, "task terminal")
	if got[0]["reason"] != "spawn-failed" || got[0]["state"] != string(lib.StateFailed) {
		t.Fatalf("line = %v, want reason spawn-failed and state failed", got[0])
	}
	// A detail that isn't a known harness error gives no cause.
	if c, has := got[0]["cause"]; has {
		t.Fatalf("cause = %v, want none for a detail that isn't a known harness error", c)
	}
	if strings.Contains(logs.String(), "sk-live") {
		t.Fatalf("the reason's credential reached the log:\n%s", logs.String())
	}
}

func TestTerminalCause(t *testing.T) {
	cases := map[string]string{
		"":                                   "",
		"reason: success":                    "",
		"reason: success\n":                  "",
		"reason: success\npartial output:\n": "",
		// Claude Code: the first line after the heading, if it is an API error.
		"reason: success\npartial output:\nAPI Error: 529 overloaded_error\nmore":                                     "api-error-529-overloaded_error",
		"reason: success\npartial output:\nAPI Error: 500 {\"type\":\"api_error\"}":                                   "api-error-500-api_error",
		"reason: success\npartial output:\nAPI Error: Overloaded":                                                     "api-error",
		"reason: success\npartial output:\nAPI Error: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\"}}": "api-error-overloaded_error",
		"reason: success\n\n  API Error: Request timed out.  ":                                                        "api-error-timeout",
		"reason: success\npartial output:\nAPI Error: Connection error.":                                              "api-error-connection",
		"reason: success\npartial output:\nthe model's partial answer\nAPI Error: 529":                                "",
		"reason: success\npassword=hunter2-example":                                                                   "",
		// Whatever follows "API Error" in model or tool text, only fixed
		// words and a status code come out.
		"reason: success\nAPI Error: password=hunter2-example sk-live-0123": "api-error",
		"reason: success\nAPI Error: 4040 see https://evil.example/?k=v":    "api-error",
		"reason: success\nAPI Error: Request timed out; token=sk-live-0123": "api-error-timeout",
		// core-agent: its error is on the reason line after the token.
		"reason: error_during_execution - gemini: the streamed answer ended before the model finished it":               "incomplete-stream",
		"reason: error_during_execution - turn: Error 503, Message: The model is overloaded., Status: UNAVAILABLE":      "api-error-503",
		"reason: error_during_execution - turn: context deadline exceeded":                                              "timeout",
		"reason: error_during_execution - something else: password=hunter2-example":                                     "unknown",
		"reason: error_during_execution - retry: no response headers within the header timeout (30s): context canceled": "timeout",
		// The core-agent shapes count on the reason line only.
		"reason: error_during_execution - x\npartial output:\nError 503, Message: echoed":                             "unknown",
		"reason: error_during_execution - x\npartial output:\nthe streamed answer ended before the model finished it": "unknown",
		// A detail that matches no shape still says the turn failed for a
		// reason not classified here (#7966), never the text itself.
		"reason: error_during_execution - turn: model returned no usable content": "empty-response",
		"reason: error_during_execution":                                          "unknown",
		// #7966's buckets, each from the error text core-models, ADK or
		// core-agent writes.
		"reason: error_during_execution - turn: gemini: model returned no usable content with no finish reason and no error — likely a silent safety filter (model returned no usable content)": "empty-response",
		"reason: error_during_execution - turn: Error 400, Message: The input token count (1200000) exceeds the maximum number of tokens allowed (1048576)., Status: INVALID_ARGUMENT":          "context-length",
		"reason: error_during_execution - turn: finish_reason=MAX_TOKENS":                                           "max-tokens",
		"reason: error_during_execution - turn: context compaction failed: summarize: Error 503, Message: busy":     "compaction",
		"reason: error_during_execution - panic in agent turn: runtime error: index out of range [3] with length 3": "panic",
		"reason: error_during_execution - turn: error=SAFETY: blocked":                                              "blocked",
		// A status code wins over a safety word in its message, and a word
		// that only contains one isn't one.
		"reason: error_during_execution - turn: Error 400, Message: check the SAFETY settings, Status: INVALID_ARGUMENT":              "api-error-400",
		"reason: error_during_execution - turn: UNSAFETY_MARGIN reached":                                                              "unknown",
		"reason: error_during_execution - turn: Post \"https://example.invalid/v1\": read tcp 10.0.0.1:443: connection reset by peer": "transport",
		"reason: error_during_execution - turn: unexpected EOF":                                                                       "transport",
		// A bucket's words count only on the reason line, and never under
		// another token.
		"reason: success - model returned no usable content":                               "",
		"reason: error_during_execution - x\npartial output:\npanic in agent turn: echoed": "unknown",
		// Claude Code ends a turn with the same token: no API error after its
		// heading is a miss too.
		"reason: error_during_execution\npartial output:\nsome text": "unknown",
		// Claude Code's error_during_execution result falls through to its shape.
		"reason: error_during_execution\npartial output:\nAPI Error: 529 overloaded_error": "api-error-529-overloaded_error",
		// The type word that comes first on the line wins, whatever the list order.
		"reason: success\nAPI Error: 400 {\"type\":\"invalid_request_error\",\"message\":\"api_error\"}": "api-error-400-invalid_request_error",
		// core-agent's shapes count only under its token.
		"reason: success - context deadline exceeded": "",
	}
	for in, want := range cases {
		got := terminalCause(in)
		if got != want {
			t.Errorf("terminalCause(%q) = %q, want %q", in, got, want)
		}
		if strings.Contains(got, "hunter2") || strings.Contains(got, "sk-live") {
			t.Errorf("terminalCause(%q) copied executor text: %q", in, got)
		}
	}
}

func TestReasonToken(t *testing.T) {
	cases := map[string]string{
		"":                                      "",
		"no prefix at all":                      "",
		"Reason: spawn-failed":                  "",
		"reason: spawn-failed":                  "spawn-failed",
		"reason: spawn-failed - exec: boom":     "spawn-failed",
		"reason: bus-publish-failed at working": "bus-publish-failed",
		// The worker adapter's no-text-parts refusal, written as the bridge
		// writes it; it was prose once and logged as `no`.
		"reason: no-text-parts - the submission message carries nothing to execute": "no-text-parts",
		"reason: spawn-failed\nforged line":                                         "spawn-failed",
		"reason: spawn-failed\tx":                                                   "spawn-failed",
		"reason: ":                                                                  reasonTokenMalformed,
		"reason:  leading-space":                                                    reasonTokenMalformed,
		"reason: bad\"quote":                                                        reasonTokenMalformed,
		"reason: ünïcode":                                                           reasonTokenMalformed,
		"reason: " + strings.Repeat("a", reasonTokenCap):                            strings.Repeat("a", reasonTokenCap),
		"reason: " + strings.Repeat("a", reasonTokenCap+1):                          reasonTokenMalformed,
	}
	for in, want := range cases {
		if got := reasonToken(in); got != want {
			t.Errorf("reasonToken(%q) = %q, want %q", in, got, want)
		}
	}
}

// The logged addressee is the one the task was published to, which is what
// ingress logged, not the record's current one: after a Delegate re-home the
// record points somewhere else while the delegated task is still running, and
// its terminal must still join its ingress line.
func TestTaskTerminalLogNamesTheTasksOwnAddressee(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	conv := "discord:g1/thread-terminal-log-rehomed"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tl-3", Text: "start"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}

	// The re-home, as the record sees it: the standing addressee moves on
	// while the task's own ref keeps the addressee it was published to.
	// Under the session lock, so a relay batch still applying the submitted
	// status cannot write back the record it read before this edit.
	waitFor(t, "the submitted status applied", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	})
	l := r.g.lockSession(conv)
	l.Lock()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatalf("no record after the ask: %+v err=%v", rec, err)
	}
	rec.Addressee = "chat-rehomed"
	err = r.g.reg.Put(ctx, rec)
	l.Unlock()
	if err != nil {
		t.Fatal(err)
	}

	publishTerminal(t, r, origin, lib.Party{Session: "platform"}, lib.TaskEventsSubject("platform", origin.TaskID), lib.StateFailed, "reason: spawn-failed")
	waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, "task terminal")) > 0 })

	got := logRecords(t, logs, "task terminal")[0]
	ingress := logRecords(t, logs, "ingress")[0]
	if got["addressee"] != "platform" || got["addressee"] != ingress["addressee"] {
		t.Fatalf("addressee = %v, want platform (ingress logged %v)", got["addressee"], ingress["addressee"])
	}
}

// terminalSettle is how long a count of "task terminal" lines must hold
// before a test calls it exact. Waiting on anything else first does not
// order the count: the relay retires the task route before it logs the
// line, and writes the session record back only after.
const terminalSettle = 300 * time.Millisecond

// holdsAt fails unless count() returns want on every poll for terminalSettle,
// so a second line written just after the first still fails the test.
func holdsAt(t *testing.T, what string, want int, count func() int) {
	t.Helper()
	deadline := time.Now().Add(terminalSettle)
	for {
		if n := count(); n != want {
			t.Fatalf("%s: got %d, want %d", what, n, want)
		}
		if time.Now().After(deadline) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// terminalLinesFor is the "task terminal" lines that name taskID.
func terminalLinesFor(t *testing.T, logs *syncBuffer, taskID string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range logRecords(t, logs, "task terminal") {
		if line["taskId"] == taskID {
			out = append(out, line)
		}
	}
	return out
}

// assertTerminalLine checks every field the line carries, so a dropped key
// fails as loudly as a wrong one.
func assertTerminalLine(t *testing.T, line map[string]any, want map[string]any) {
	t.Helper()
	for _, k := range []string{"level", "taskId", "conversation", "addressee", "state", "source", "reason"} {
		if _, ok := line[k]; !ok {
			t.Errorf("task terminal line has no %q key: %v", k, line)
		}
	}
	for k, v := range want {
		if line[k] != v {
			t.Errorf("%s = %v, want %v (line %v)", k, line[k], v, line)
		}
	}
}

// The terminals that never reach the relay log the same line: the heal of a
// terminal the relay missed, the heal of a task no executor took, and a
// submission that never reached the bus. Each of those paths calls
// logTaskTerminal, as the relay does, so an operator joining "ingress" to
// "task terminal" on taskId finds an outcome for each of these too (#2406,
// #2410 review).

// The stale-task heal: the relay missed a final the stream holds, and the
// next turn finds it and delivers it. One line, with the fold's state,
// whose word it was, and the reason token from the final message.
func TestTaskTerminalLogCoversTheStaleTaskHeal(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	conv := "discord:g1/thread-terminal-log-stale-heal"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "th-1", Text: "start"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}
	publishTerminal(t, r, origin, lib.Party{Session: "platform"}, lib.TaskEventsSubject("platform", origin.TaskID),
		lib.StateFailed, "reason: hermes-exited-nonzero - exit status 1")
	waitFor(t, "the relayed terminal's line", func() bool { return len(terminalLinesFor(t, logs, origin.TaskID)) >= 1 })
	// The relay writes the record back after it logs; the edit below must
	// land after that write, or the relay's would undo it.
	waitFor(t, "the relayed terminal written back", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec != nil && rec.ActiveTask == nil
	})
	holdsAt(t, "the relayed terminal's lines", 1, func() int { return len(terminalLinesFor(t, logs, origin.TaskID)) })

	// The relay having missed the terminal: the active task restored, the
	// state a transient KV failure on the final event leaves.
	l := r.g.lockSession(conv)
	l.Lock()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatalf("no record: %+v err=%v", rec, err)
	}
	rec.ActiveTask = &ActiveTask{TaskID: origin.TaskID, CorrelationID: origin.CorrelationID}
	err = r.g.reg.Put(ctx, rec)
	l.Unlock()
	if err != nil {
		t.Fatal(err)
	}

	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "th-2", Text: "next"}
	waitFor(t, "the heal's terminal line", func() bool { return len(terminalLinesFor(t, logs, origin.TaskID)) >= 2 })
	waitFor(t, "the next turn's ingress", func() bool { return len(logRecords(t, logs, "ingress")) == 2 })

	got := terminalLinesFor(t, logs, origin.TaskID)
	if len(got) != 2 {
		t.Fatalf("want one line from the relay and one from the heal, got %d: %v", len(got), got)
	}
	assertTerminalLine(t, got[1], map[string]any{
		"level": "INFO", "taskId": origin.TaskID, "conversation": conv, "addressee": "platform",
		"state": string(lib.StateFailed), "source": string(TerminalFromExecutor), "reason": "hermes-exited-nonzero",
	})
}

// The never-started heal: a task older than the grace with nothing on its
// stream is released as the install's failure, and logged as one.
func TestTaskTerminalLogCoversTheNeverStartedHeal(t *testing.T) {
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	conv := "discord:g1/thread-terminal-log-never-started"
	seedTasklessDelegate(t, r, conv, defaultFirstEventGrace+time.Minute)

	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tn-1", Text: "anyone there?"}
	waitFor(t, "the heal's terminal line", func() bool { return len(terminalLinesFor(t, logs, "task-never")) > 0 })
	waitFor(t, "the next turn's ingress", func() bool { return len(logRecords(t, logs, "ingress")) == 1 })

	got := terminalLinesFor(t, logs, "task-never")
	if len(got) != 1 {
		t.Fatalf("want one task terminal line, got %d: %v", len(got), got)
	}
	assertTerminalLine(t, got[0], map[string]any{
		"level": "INFO", "taskId": "task-never", "conversation": conv, "addressee": "chat-otter-dead",
		"state": string(lib.StateFailed), "source": string(TerminalNeverStarted), "reason": "",
	})
}

// The publish failure: the task was announced and never reached the bus.
// Its ingress line is already written, so the line is its only outcome.
func TestTaskTerminalLogCoversThePublishFailure(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	deleteTasksStream(t, r.url)
	conv := "discord:g1/thread-terminal-log-no-bus"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tp-1", Text: "start"}

	waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, "task terminal")) > 0 })
	waitFor(t, "the failure edit", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "could not reach the bus") {
				return true
			}
		}
		return false
	})

	got := logRecords(t, logs, "task terminal")
	ingress := logRecords(t, logs, "ingress")
	if len(got) != 1 || len(ingress) != 1 {
		t.Fatalf("want one ingress and one task terminal line, got %d and %d: %v", len(ingress), len(got), got)
	}
	assertTerminalLine(t, got[0], map[string]any{
		"level": "INFO", "taskId": ingress[0]["taskId"], "conversation": conv, "addressee": "platform",
		"state": string(lib.StateFailed), "source": string(TerminalFromGateway), "reason": "",
	})
}

// textLogLines is the lines of a rig's text log whose msg is msg and that
// carry every key=value in kv.
func textLogLines(logs *lockedBuffer, msg string, kv ...string) []string {
	var out []string
	for _, line := range strings.Split(logs.String(), "\n") {
		if !strings.Contains(line, "msg="+msg+" ") && !strings.Contains(line, `msg="`+msg+`" `) {
			continue
		}
		fields := strings.Fields(line)
		all := true
		for _, want := range kv {
			found := false
			for _, f := range fields {
				if f == want {
					found = true
					break
				}
			}
			if !found {
				all = false
				break
			}
		}
		if all {
			out = append(out, line)
		}
	}
	return out
}

// A delegation chain is three tasks, each with its own ingress line: the
// turn that delegated, the child minted to platform, and the wake. Each
// logs its own terminal by its own id and addressee, though the observers
// hear of the chain only by its root (observedAs), so a join of "ingress"
// to "task terminal" on taskId finds an outcome for every one.
func TestTaskTerminalLogCoversEachTaskOfADelegationChain(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	conv := "discord:g1/t-terminal-log-chain"
	origin, session, child := delegated(t, r, spawn, conv, "")
	publishFinal(t, r, child, targetPlatform, lib.StateFailed, "reason: quota - exceeded")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	wakeSession := spawn.calls()[1].Session
	wake := r.awaitTask(t, wakeSession)
	exec := r.execFor(t, wake, wakeSession)
	if err := exec.PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "the fleet could not be read")
	waitFor(t, "the wake's terminal line", func() bool {
		return len(textLogLines(r.logs, "task terminal", "taskId="+wake.TaskID)) > 0
	})

	for _, tc := range []struct {
		name string
		id   string
		kv   []string
	}{
		{"the delegating turn", origin.TaskID, []string{"addressee=" + session, "state=completed", "source=executor"}},
		{"the child", child.TaskID, []string{"addressee=" + targetPlatform, "state=failed", "source=executor", "reason=quota"}},
		{"the wake", wake.TaskID, []string{"addressee=" + wakeSession, "state=completed", "source=executor"}},
	} {
		if n := len(textLogLines(r.logs, "ingress", "taskId="+tc.id)); n != 1 {
			t.Errorf("%s: %d ingress lines, want 1", tc.name, n)
		}
		all := textLogLines(r.logs, "task terminal", "taskId="+tc.id)
		if len(all) != 1 {
			t.Errorf("%s: %d task terminal lines, want 1: %v", tc.name, len(all), all)
			continue
		}
		if got := textLogLines(r.logs, "task terminal", append([]string{"taskId=" + tc.id, "conversation=" + conv}, tc.kv...)...); len(got) != 1 {
			t.Errorf("%s: terminal line %q, want %v", tc.name, all[0], tc.kv)
		}
	}
}

// A chain whose child ended and whose wake could not start (here, the
// requester is gone from the record) ends failed toward the adapter and the
// read route, with nothing but the root's own `completed` and the child's
// `completed` in the log. The root logs a second line for the chain's end:
// failed, reason wake-not-started, under a source of its own, so a search on
// "task terminal" and state=failed finds an install that cannot start wakes
// (#2622). The child still logs one line.
func TestTaskTerminalLogReportsAChainsWakeNotStartedEnd(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, doorDelegation(t))
	conv := "a2a:agent-1001/ctx-terminal-log-no-wake"
	origin, session, child := delegated(t, r, spawn, conv, a2aBackend)
	putRecord(t, r, conv, func(rec *SessionRecord) {
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == origin.TaskID {
				rec.Tasks[i].Requester, rec.Tasks[i].Attribution = nil, nil
			}
		}
	})
	completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	end, _ := obs.terminalFor(origin.TaskID)
	if end.state != lib.StateFailed || reasonToken(end.text) != reasonWakeNotStarted {
		t.Fatalf("observer's end = %+v, want failed with %s", end, reasonWakeNotStarted)
	}

	chainEnd := []string{"taskId=" + origin.TaskID, "conversation=" + conv, "addressee=" + session,
		"state=failed", "source=" + string(terminalLogChainEnd), "reason=" + reasonWakeNotStarted}
	waitFor(t, "the chain's end on the root's terminal lines", func() bool {
		return len(textLogLines(r.logs, "task terminal", chainEnd...)) > 0
	})
	holdsAt(t, "the root's task terminal lines", 2, func() int {
		return len(textLogLines(r.logs, "task terminal", "taskId="+origin.TaskID))
	})
	if got := textLogLines(r.logs, "task terminal", chainEnd...); len(got) != 1 {
		t.Errorf("chain-end lines = %v, want one with %v", got, chainEnd)
	}
	if got := textLogLines(r.logs, "task terminal", "taskId="+origin.TaskID, "addressee="+session, "state=completed", "source=executor"); len(got) != 1 {
		t.Errorf("the root's own terminal lines = %v, want one completed from the executor", got)
	}
	if got := textLogLines(r.logs, "task terminal", "taskId="+child.TaskID); len(got) != 1 {
		t.Errorf("the child's terminal lines = %v, want 1", got)
	}
}

// A session turn whose delegate request minted no child ends `completed` on
// its hand-off line, and toward the adapter and the read route it ends failed
// with the delegation reason (SessionRecord.handOffEnd). Its "task terminal"
// line reports that same end, not the raw `completed`, on the relay's path
// and on the stale heal's, or a count of terminals by state calls every
// refused turn a success (#2410 review).
func TestTaskTerminalLogReportsAHandOffsEnd(t *testing.T) {
	t.Parallel()
	refuse := func(t *testing.T) func(*Config) {
		return func(c *Config) {
			armInjectMap(t, c)
			c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {injectBackend: {"someone-else"}}}
		}
	}
	for _, tc := range []struct {
		name, conv, text, token string
		tweak                   func(t *testing.T) func(*Config)
		heal                    bool
	}{
		{"refused, relayed", injectKeyPrefix + "tl-handoff-refused", "x", reasonDelegationRefused, refuse, false},
		{"not started, relayed", injectKeyPrefix + "tl-handoff-ignored", " ", reasonDelegationNotStarted,
			func(t *testing.T) func(*Config) { return func(c *Config) { armInjectMap(t, c) } }, false},
		{"refused, healed", injectKeyPrefix + "tl-handoff-healed", "x", reasonDelegationRefused, refuse, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, spawn, obs := startObservedRig(t, tc.tweak(t))
			exec, origin, session := sessionTurnVia(t, r, spawn, tc.conv, injectBackend, "do a thing")
			if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, tc.text)); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "the request handled", loggedContaining(r, "delegation", origin.TaskID))
			completeTask(t, exec, "delegated to platform")
			waitFor(t, "the turn's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
			end, _ := obs.terminalFor(origin.TaskID)
			if end.state != lib.StateFailed || reasonToken(end.text) != tc.token {
				t.Fatalf("observer's end = %+v, want failed with %s", end, tc.token)
			}
			want := []string{"taskId=" + origin.TaskID, "conversation=" + tc.conv, "addressee=" + session,
				"state=failed", "source=executor", "reason=" + tc.token}
			lines := 1
			if tc.heal {
				waitFor(t, "the turn released", func() bool {
					rec, _ := r.g.reg.Get(context.Background(), tc.conv)
					return rec != nil && rec.ActiveTask == nil
				})
				// The relay having missed the terminal, as in the stale
				// heal above: the next turn finds it on the stream.
				putRecord(t, r, tc.conv, func(rec *SessionRecord) {
					rec.ActiveTask = &ActiveTask{TaskID: origin.TaskID, CorrelationID: origin.CorrelationID}
				})
				r.adapter.inbox <- InboundMessage{Conversation: tc.conv, Kind: "group", AuthorID: "1001",
					MessageID: "tl-handoff-next", Text: "next", Backend: injectBackend}
				waitFor(t, "the heal", loggedContaining(r, "healing stale active task", origin.TaskID))
				lines = 2
			}
			waitFor(t, "the turn's terminal lines", func() bool {
				return len(textLogLines(r.logs, "task terminal", "taskId="+origin.TaskID)) >= lines
			})
			all := textLogLines(r.logs, "task terminal", "taskId="+origin.TaskID)
			if len(all) != lines {
				t.Fatalf("%d task terminal lines for the turn, want %d: %v", len(all), lines, all)
			}
			for _, line := range all {
				for _, kv := range want {
					if !strings.Contains(" "+line+" ", " "+kv+" ") {
						t.Errorf("task terminal line %q lacks %s: the adapter was told %+v", line, kv, end)
					}
				}
			}
		})
	}
}
