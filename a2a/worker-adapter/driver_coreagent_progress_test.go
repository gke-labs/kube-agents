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
// line as a delta, and a thinking line, which goes to its own artifact, not.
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
