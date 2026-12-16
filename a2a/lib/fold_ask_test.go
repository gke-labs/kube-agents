package lib

import (
	"encoding/json"
	"testing"
)

// A task paused input-required keeps the question it paused on (AskMessage):
// input-required is not final, so FinalMessage never holds it, and a reader
// after the pause would otherwise have the state without the ask. A later
// update that moves the task on clears it, so a resumed or finished task
// never reports a question it is no longer waiting on.
func TestTheFoldKeepsTheAskOfAPausedTaskUntilItMovesOn(t *testing.T) {
	t.Parallel()
	const taskID = "task-ask"
	status := func(state TaskState, text string, final bool) *Envelope {
		t.Helper()
		st := TaskStatus{State: state}
		if text != "" {
			st.Message = &Message{Role: "agent", MessageID: "m-" + string(state), Parts: []Part{{Kind: "text", Text: text}}}
		}
		payload, err := json.Marshal(StatusUpdate{TaskID: taskID, ContextID: "ctx-ask", Status: st, Final: final})
		if err != nil {
			t.Fatal(err)
		}
		env, err := NewStatusUpdateEnvelope(Party{Session: "worker", AgentType: "test"}, taskID, "ctx-ask", "corr-ask", payload)
		if err != nil {
			t.Fatal(err)
		}
		return env
	}
	ask := func(task *Task) string {
		if task.AskMessage == nil {
			return ""
		}
		return task.AskMessage.Parts[0].Text
	}
	submitted, working := status(StateSubmitted, "", false), status(StateWorking, "", false)
	paused := status(StateInputRequired, "which cluster, east or west?", false)

	for _, tc := range []struct {
		name   string
		events []*Envelope
		want   string
	}{
		{"paused", []*Envelope{submitted, working, paused}, "which cluster, east or west?"},
		{"resumed", []*Envelope{submitted, working, paused, status(StateWorking, "", false)}, ""},
		{"finished", []*Envelope{submitted, working, paused, status(StateWorking, "", false), status(StateCompleted, "done", true)}, ""},
		{"paused without words", []*Envelope{submitted, working, status(StateInputRequired, "", false)}, ""},
		{"never paused", []*Envelope{submitted, working, status(StateCompleted, "done", true)}, ""},
	} {
		task, err := FoldTask(taskID, tc.events)
		if err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		if got := ask(task); got != tc.want {
			t.Errorf("%s: ask = %q (state %s), want %q", tc.name, got, task.State, tc.want)
		}
		if task.State == StateInputRequired && task.FinalMessage != nil {
			t.Errorf("%s: a pause set FinalMessage %+v", tc.name, task.FinalMessage)
		}
	}
}
