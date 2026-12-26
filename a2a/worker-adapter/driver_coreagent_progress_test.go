package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// The harness streams the model's text in pieces, so the decoder marks a text
// line that isn't marked whole as a delta, and a thinking line, which goes to
// its own artifact, not.
func TestACoreAgentTextLineIsADelta(t *testing.T) {
	d := newCoreAgentDriver().NewDecoder()
	for _, line := range []map[string]any{
		{"type": "init", "session": "s-delta-1", "model": "model-default"},
	} {
		b, _ := json.Marshal(line)
		if _, err := d.Decode(b); err != nil {
			t.Fatalf("init: %v", err)
		}
	}
	for kind, want := range map[string]bool{coreagentwire.TypeText: true, coreagentwire.TypeThinking: false} {
		b, _ := json.Marshal(map[string]any{"type": kind, "text": "a piece"})
		evs, err := d.Decode(b)
		if err != nil || len(evs) != 1 {
			t.Fatalf("%s: events %+v err %v", kind, evs, err)
		}
		if evs[0].Delta != want {
			t.Errorf("%s line: Delta = %v, want %v", kind, evs[0].Delta, want)
		}
	}
}

// A text line the harness marks whole is a whole text block, sent when no
// partial carried it, so it is not a delta: an older harness that never marks
// one keeps every text line a delta.
func TestACoreAgentWholeTextLineIsNotADelta(t *testing.T) {
	d := newCoreAgentDriver().NewDecoder()
	b, _ := json.Marshal(map[string]any{"type": "init", "session": "s-whole-1", "model": "model-default"})
	if _, err := d.Decode(b); err != nil {
		t.Fatalf("init: %v", err)
	}
	b, _ = json.Marshal(map[string]any{"type": coreagentwire.TypeText, "text": "Up.", "whole": true})
	evs, err := d.Decode(b)
	if err != nil || len(evs) != 1 {
		t.Fatalf("events %+v err %v", evs, err)
	}
	if evs[0].Kind != EventProgress || evs[0].Delta {
		t.Errorf("whole text line: %+v, want progress that is not a delta", evs[0])
	}
}

// Two whole text blocks, the first ending on a step line, as the harness sends
// them when the model's responses arrive unstreamed: the step line stays off
// progress, and the next block goes out as its own prose instead of joined to
// the step line held from the first.
func TestACoreAgentStepLineEndingAWholeTextStaysOffProgress(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-whole-2", "model": "model-default"}),
		line(map[string]any{"type": "text", "text": "payments-api is OOMKilled.\n\n[next: raise its memory limit]", "whole": true}),
		line(map[string]any{"type": "text", "text": "One more check first.", "whole": true}),
		line(map[string]any{"type": "result", "text": "One more check first."}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-coreagent-whole-a1", "task-coreagent-whole-1"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "why is payments-api restarting")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	got := artifactText(task, lib.ArtifactProgress)
	if !strings.Contains(got, "OOMKilled") || !strings.Contains(got, "One more check first.") {
		t.Fatalf("progress %q, want both blocks' prose", got)
	}
	if strings.Contains(got, "[") || strings.Contains(got, "memory limit") {
		t.Errorf("progress %q carries the step line", got)
	}
}

// A tail a streamed piece held goes out before a whole block that follows
// it, not after it at the next tool call or the result.
func TestAHeldTailGoesOutBeforeAWholeBlock(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-whole-3", "model": "model-default"}),
		line(map[string]any{"type": "text", "text": "Checking.\n[ne"}),
		line(map[string]any{"type": "text", "text": "Next block.", "whole": true}),
		line(map[string]any{"type": "result", "text": "Next block."}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-coreagent-whole-a3", "task-coreagent-whole-3"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "why is payments-api restarting")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	got := artifactText(task, lib.ArtifactProgress)
	held, block := strings.Index(got, "[ne"), strings.Index(got, "Next block.")
	if held < 0 || block < 0 || held > block {
		t.Errorf("progress %q, want the held %q before %q", got, "[ne", "Next block.")
	}
}

// A step line the harness streamed across two text lines stays off progress,
// as it does for agy (TestAnAgyStepLineSplitAcrossDeltasStaysOffProgress).
func TestACoreAgentStepLineSplitAcrossTextLinesStaysOffProgress(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	answer := "payments-api is OOMKilled on every start.\n\n[next: raise payments-api's memory limit]"
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-delta-2", "model": "model-default"}),
		line(map[string]any{"type": "text", "text": "payments-api is OOMKilled on every start.\n\n[next: raise"}),
		line(map[string]any{"type": "text", "text": " payments-api's memory limit]"}),
		line(map[string]any{"type": "result", "text": answer}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-coreagent-delta-a1", "task-coreagent-delta-1"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "why is payments-api restarting")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	// The driver's own turn gate is skipped, as the scrub test's core-agent
	// leg skips it (TestACoreAgentTaskRedactsWhatItsToolStepPrinted).
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	got := artifactText(task, lib.ArtifactProgress)
	if !strings.Contains(got, "OOMKilled") {
		t.Fatalf("progress %q, want the answer's prose", got)
	}
	if strings.Contains(got, "[") || strings.Contains(got, "memory limit") {
		t.Errorf("progress %q carries part of the step line", got)
	}
}

// runCoreAgentLines runs one task through the adapter on the core-agent
// driver, the harness printing lines, and returns its outcome and events.
func runCoreAgentLines(t *testing.T, session, taskID string, lines []string) (runOutcome, []*lib.Envelope) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "why is payments-api restarting")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	return out, replayEvents(t, url, session, taskID)
}

// publishOrder is the task's progress text, usage and result in the order
// they went out.
func publishOrder(events []*lib.Envelope) string {
	var order []string
	for _, env := range events {
		var upd lib.ArtifactUpdate
		if env.Kind != lib.KindArtifactUpdate || json.Unmarshal(env.Payload, &upd) != nil {
			continue
		}
		switch upd.Artifact.Name {
		case lib.ArtifactProgress:
			for _, p := range upd.Artifact.Parts {
				if p.Kind == "text" {
					order = append(order, p.Text)
				}
			}
		case lib.ArtifactUsage:
			order = append(order, "<usage>")
		case lib.ArtifactResult:
			order = append(order, "<result>")
		}
	}
	return strings.Join(order, "|")
}

// A tail held at the turn's result goes out once, at the result and ahead of
// what the result publishes first, its usage: the stream's end then finds
// nothing left to publish.
func TestAHeldTailGoesOutOnceAtTheResult(t *testing.T) {
	line := func(v any) string { return mustJSON(t, v) }
	out, events := runCoreAgentLines(t, "chat-coreagent-tail-once", "task-coreagent-tail-once", []string{
		line(map[string]any{"type": "init", "session": "s-tail-once", "model": "model-default"}),
		line(map[string]any{"type": "text", "text": "Checking the pods.\n[ne"}),
		line(map[string]any{"type": "result", "text": "Done.", "usage": map[string]any{"input": 10, "output": 5}}),
	})
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	order := publishOrder(events)
	if n := strings.Count(order, "[ne"); n != 1 {
		t.Errorf("the held tail went out %d times (%q), want once", n, order)
	}
	if !strings.Contains(order, "[ne|<usage>") {
		t.Errorf("published in order %q, want the held tail just before the result's usage", order)
	}
}

// A step line directly above a line held at a piece's end stays on progress
// when the next piece shows neither ends the answer: the result keeps both
// lines, and progress, read as a whole, does too.
func TestAStepLineAboveAHeldLineStaysOnProgress(t *testing.T) {
	line := func(v any) string { return mustJSON(t, v) }
	answer := "Up.\n[next: a]\n[next: b]\nMore."
	out, events := runCoreAgentLines(t, "chat-coreagent-step-above", "task-coreagent-step-above", []string{
		line(map[string]any{"type": "init", "session": "s-step-above", "model": "model-default"}),
		line(map[string]any{"type": "text", "text": "Up.\n[next: a]\n["}),
		line(map[string]any{"type": "text", "text": "next: b]\nMore."}),
		line(map[string]any{"type": "result", "text": answer}),
	})
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	progress := strings.ReplaceAll(publishOrder(events), "|", "")
	progress = strings.TrimSuffix(progress, "<result>")
	if progress != answer {
		t.Errorf("progress %q, want %q", progress, answer)
	}
}
