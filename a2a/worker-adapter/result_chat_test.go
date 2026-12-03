package workeradapter

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// resultChat is the chat message on a task's result artifact, or nil.
func resultChat(t *testing.T, task *lib.Task) *chatmsg.Message {
	t.Helper()
	a := task.Artifact(lib.ArtifactResult)
	if a == nil {
		t.Fatal("no result artifact")
	}
	var found *chatmsg.Message
	for _, p := range a.Parts {
		if p.Kind != "data" {
			continue
		}
		if found != nil {
			t.Fatal("the result carries more than one data part")
		}
		m, err := chatmsg.Parse(p.Data)
		if err != nil {
			t.Fatalf("the result's data part is no chat message: %v (%s)", err, p.Data)
		}
		found = &m
	}
	return found
}

// A completed answer is laid out as the Hermes bridge lays one out
// (a2a/lib/chatanswer): its first sentence the headline, the rest the
// detail, a declared next step its one choice; the text is the deliverable,
// unchanged, beside it (#6538).
func TestACompletedAnswerCarriesItsChatLayout(t *testing.T) {
	answer := "**payments-api is OOMKilled on every start.** It hits its 64Mi limit within seconds.\n\n[next: raise payments-api's memory limit]"
	task, _, res := runLines(t, "chat-heron-c1", "task-chat-layout", resultLine(t, answer))
	if res.State != lib.StateCompleted {
		t.Fatalf("state %q", res.State)
	}
	msg := resultChat(t, task)
	if msg == nil {
		t.Fatal("the completed answer carries no chat message")
	}
	if msg.Headline == "" || !strings.Contains(msg.Headline, "OOMKilled") {
		t.Errorf("headline %q, want the answer's first sentence", msg.Headline)
	}
	if len(msg.Choices) != 1 || !msg.Choices[0].Next || msg.Choices[0].Text != "raise payments-api's memory limit" {
		t.Errorf("choices %+v, want the declared next step as one next choice", msg.Choices)
	}
	// The text carries no step line: the step is the button.
	want := "**payments-api is OOMKilled on every start.** It hits its 64Mi limit within seconds."
	if got := artifactText(task, lib.ArtifactResult); got != want {
		t.Errorf("result text %q, want the answer without its step line, %q", got, want)
	}
}

// The chat message is read off the scrubbed answer, so a value the scrub
// takes out is in no field of it either.
func TestTheChatLayoutIsReadOffTheScrubbedAnswer(t *testing.T) {
	task, _, res := runLines(t, "chat-heron-c2", "task-chat-scrubbed",
		toolResultLine(t, secretManifest(t, synthSeenValue)),
		resultLine(t, "The database secret decodes to "+synthSeenValue+". Rotate it.\n\n[next: rotate "+synthSeenValue+"]"),
	)
	if res.State != lib.StateCompleted {
		t.Fatalf("state %q", res.State)
	}
	a := task.Artifact(lib.ArtifactResult)
	var data []string
	for _, p := range a.Parts {
		if p.Kind == "data" {
			data = append(data, string(p.Data))
		}
	}
	if len(data) != 1 {
		t.Fatalf("data parts %d, want the chat message", len(data))
	}
	if strings.Contains(data[0], synthSeenValue) || !strings.Contains(data[0], answerscrub.Redacted) {
		t.Errorf("chat message %s, want the seen value redacted in it", data[0])
	}
}

// An answer the layout can't lay out (it opens on a code fence, so it has no
// headline) goes as text alone.
func TestAnAnswerWithNoHeadlineGoesAsTextAlone(t *testing.T) {
	answer := "```\nkubectl get pods -n seeded-debug\n```"
	task, _, res := runLines(t, "chat-heron-c3", "task-chat-none", resultLine(t, answer))
	if res.State != lib.StateCompleted {
		t.Fatalf("state %q", res.State)
	}
	if msg := resultChat(t, task); msg != nil {
		raw, _ := json.Marshal(msg)
		t.Errorf("chat message %s, want none for an answer with no headline", raw)
	}
	if got := artifactText(task, lib.ArtifactResult); got != answer {
		t.Errorf("result text %q, want the answer", got)
	}
}

// A last chunk the bus refuses as too large with its chat message goes out
// without it: the text is the deliverable, and the task completes.
func TestAResultTooLargeWithItsChatMessageGoesAsText(t *testing.T) {
	const session, taskID = "chat-heron-c4", "task-chat-too-large"
	// Fits alone, not twice over: the chat message carries the answer again.
	answer := "The fleet is fine. " + strings.Repeat("Every cluster answered its health probe in time. ", 220)
	url := startServerSized(t, true, int32(len(answer)+6000))
	c := testClient(t, url)
	submit(t, c, session, taskID, "is the fleet fine")
	out := waitOutcome(t, runAdapter(context.Background(), adapterConfig(url, taskID, session, linesStub(t, "stub-"+taskID, resultLine(t, answer)))), 30*time.Second)
	if out.err != nil {
		t.Fatalf("run: %v", out.err)
	}
	if out.res.State != lib.StateCompleted {
		t.Fatalf("state %q, want completed", out.res.State)
	}
	task := foldTask(t, c, session, taskID)
	if msg := resultChat(t, task); msg != nil {
		t.Error("a result too large with its chat message still carries it")
	}
	if got := artifactText(task, lib.ArtifactResult); got != answer {
		t.Errorf("result text of %d bytes, want the answer's %d", len(got), len(answer))
	}
}

// The answer's last text block also goes out as progress, where a reader
// takes its last line: it carries no step line there either.
func TestProgressCarriesNoStepLine(t *testing.T) {
	answer := "**payments-api is OOMKilled on every start.** It hits its 64Mi limit.\n\n[next: raise payments-api's memory limit]"
	task, _, res := runLines(t, "chat-heron-c5", "task-chat-progress", assistantTextLine(t, answer), resultLine(t, answer))
	if res.State != lib.StateCompleted {
		t.Fatalf("state %q", res.State)
	}
	got := artifactText(task, lib.ArtifactProgress)
	if !strings.Contains(got, "OOMKilled") {
		t.Fatalf("progress %q, want the answer's prose", got)
	}
	if strings.Contains(got, "[next:") {
		t.Errorf("progress %q carries the step line", got)
	}
}
