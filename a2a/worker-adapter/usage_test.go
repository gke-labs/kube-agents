package workeradapter

import (
	"context"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// usageRun runs one task against a core-agent harness that writes lines
// after the init, and returns the folded task and the run's outcome.
func usageRun(t *testing.T, session, taskID, model string, lines ...string) (*lib.Task, runOutcome) {
	t.Helper()
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "a question")
	body := `echo '{"type":"init","session":"stub-` + taskID + `","model":"` + model + `"}'
read first || exit 1
`
	for _, l := range lines {
		body += "echo '" + l + "'\n"
	}
	out := waitOutcome(t, runAdapter(context.Background(), adapterConfig(url, taskID, session, stub(t, body))), 30*time.Second)
	return foldTask(t, c, session, taskID), out
}

func usageParts(t *testing.T, task *lib.Task) []lib.Usage {
	t.Helper()
	a := task.Artifact(lib.ArtifactUsage)
	if a == nil {
		return nil
	}
	var out []lib.Usage
	for _, p := range a.Parts {
		u, ok := lib.UsageOf(p)
		if !ok {
			t.Fatalf("usage part is not usage: %s", p.Data)
		}
		out = append(out, u)
	}
	return out
}

// The result line's token counts reach the bus as one usage part on the
// turn, with the model the init line named, before the terminal.
func TestLifecycle_UsageArtifact(t *testing.T) {
	task, out := usageRun(t, "chat-otter-u1", "task-usage-1", "gemini-model",
		`{"type":"text","text":"three"}`,
		`{"type":"result","text":"three pods are pending","usage":{"input":150,"output":7}}`)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if err := task.ValidateArtifacts(); err != nil {
		t.Fatalf("artifacts: %v", err)
	}
	got := usageParts(t, task)
	want := lib.Usage{Model: "gemini-model", InputTokens: 150, OutputTokens: 7}
	if len(got) != 1 || got[0] != want {
		t.Fatalf("usage = %+v, want %+v", got, want)
	}
}

// A result line with no usage figures publishes no usage artifact: the
// reader sees absence, never zeroes.
func TestUsageArtifactAbsentWithoutFigures(t *testing.T) {
	task, out := usageRun(t, "chat-otter-u2", "task-usage-2", "m", `{"type":"result","text":"hi"}`)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if task.Artifact(lib.ArtifactUsage) != nil {
		t.Fatalf("usage artifact published with no figures: %+v", task.Artifact(lib.ArtifactUsage))
	}
}

// A turn that failed still cost tokens: its usage is on the stream ahead of
// the failed terminal.
func TestUsageArtifactOnHarnessError(t *testing.T) {
	task, out := usageRun(t, "chat-otter-u3", "task-usage-3", "gemini-model",
		`{"type":"result","failed":true,"reason":"max_turns","error":"the turn used its model calls (20)","usage":{"input":5,"output":1}}`)
	if out.res.State != lib.StateFailed {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if err := task.ValidateArtifacts(); err != nil {
		t.Fatalf("artifacts: %v", err)
	}
	got := usageParts(t, task)
	if len(got) != 1 || got[0].InputTokens != 5 || got[0].OutputTokens != 1 || got[0].Model != "gemini-model" {
		t.Fatalf("usage = %+v", got)
	}
}

// An off-shape figure is that field dropped, never the part: a negative
// input count still publishes the output count.
func TestOffShapeFiguresDropTheFieldNotThePart(t *testing.T) {
	task, out := usageRun(t, "chat-otter-u6", "task-usage-6", "m",
		`{"type":"result","text":"still here","usage":{"input":-5,"output":4}}`)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	got := usageParts(t, task)
	if len(got) != 1 || got[0].InputTokens != 0 || got[0].OutputTokens != 4 {
		t.Fatalf("usage = %+v, want output tokens 4 with the input count dropped", got)
	}
}
