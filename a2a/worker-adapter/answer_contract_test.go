package workeradapter

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// plannerOpenings are the project planner's verdict lines, as its persona
// will declare them (#8767).
var plannerOpenings = []string{"Yes:", "Not that I can find", "Partly:"}

// leadingWorking is a synthetic final answer in the shape #8767 reports:
// the model's working first, quoting the persona's own openings ("Partly: …"
// among them), then the answer, which starts partway into the working's last
// line.
func leadingWorking(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", "answer-contract", "leading-working.txt"))
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// runLinesWith is runLines with the adapter's config adjusted first.
func runLinesWith(t *testing.T, session, taskID string, adjust func(*Config), lines ...string) (*lib.Task, lib.StatusUpdate, Result) {
	t.Helper()
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "has anyone fixed this before?")
	cfg := adapterConfig(url, taskID, session, linesStub(t, "stub-"+taskID, lines...))
	adjust(&cfg)
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	if out.err != nil {
		t.Fatalf("run: %v", out.err)
	}
	events := replayEvents(t, url, session, taskID)
	return foldTask(t, c, session, taskID), statusOf(t, events[len(events)-1]), out.res
}

// The leak is withheld whole when the persona declares its openings: the
// task fails with the reasoning token and notice, nothing is published as the
// result, and neither the reason nor partial output carries any of the text.
// The token is the one the gateway's reason sentences and the bench's reason
// list already key on, so a gateway a release behind renders it.
func TestAnAnswerThatDoesNotOpenAsDeclaredIsWithheld(t *testing.T) {
	leak := leadingWorking(t)
	if !strings.HasPrefix(leak, "Let me go through the answer rules") || !strings.Contains(leak, "\"Partly: this install") || !strings.Contains(leak, "reply.Partly: ") {
		t.Fatalf("the fixture lacks the shape it stands for: %.80q", leak)
	}
	task, final, res := runLinesWith(t, "chat-heron-c1", "task-contract-leak",
		func(c *Config) { c.AnswerOpensWith = plannerOpenings },
		resultLine(t, leak),
	)
	if res.State != lib.StateFailed || task.State != lib.StateFailed {
		t.Fatalf("state %q, folded %q, want failed", res.State, task.State)
	}
	if a := task.Artifact(lib.ArtifactResult); a != nil {
		t.Errorf("a withheld answer was published as the result: %+v", a)
	}
	reason := final.Status.Message.Parts[0].Text
	want := "reason: hermes-unstructured-reasoning - " + answerscrub.UnstructuredReasoningNotice + "; session: stub-task-contract-leak"
	if reason != want {
		t.Errorf("reason = %q, want %q", reason, want)
	}
	if answerscrub.UnstructuredReasoningToken != "hermes-unstructured-reasoning" {
		t.Errorf("token %q: the gateway's reasonSentences and the bench's REASON_HERMES_UNSTRUCTURED_REASONING key on hermes-unstructured-reasoning", answerscrub.UnstructuredReasoningToken)
	}
	for _, piece := range []string{"answer rules", "REC-0002", "example/other-repo", "partial output"} {
		if strings.Contains(reason, piece) {
			t.Errorf("the reason carries %q from the withheld text: %q", piece, reason)
		}
	}
}

// With no contract the same result is published, as it was before #8767: the
// check is the persona's to opt into.
func TestWithoutAContractTheSameAnswerIsPublished(t *testing.T) {
	leak := leadingWorking(t)
	task, _, res := runLinesWith(t, "chat-heron-c2", "task-contract-none",
		func(*Config) {},
		resultLine(t, leak),
	)
	if res.State != lib.StateCompleted {
		t.Fatalf("state %q, want completed", res.State)
	}
	if got := artifactText(task, lib.ArtifactResult); !strings.HasPrefix(got, "Let me go through the answer rules") {
		t.Errorf("result = %.80q, want the answer as the harness gave it", got)
	}
}

// An answer that opens with a declared line passes unchanged, including the
// shapes a model copies from instructions that show the openings bold and
// quoted, and one after blank lines. The comparison is case-sensitive and on
// the first non-empty line only.
func TestAnswersThatOpenAsDeclaredPass(t *testing.T) {
	for name, answer := range map[string]string{
		"yes":               "Yes: the synthetic widget restarted before.\n\n- finding",
		"partly":            "Partly: this install cannot read example/other-repo.",
		"not found no stop": "Not that I can find in the managed repositories",
		"not found stop":    "Not that I can find.",
		"bold":              "**Yes:** it has, twice.",
		"quoted":            "\"Yes: it has.\"",
		"bold and quoted":   "**\"Partly: one of two.\"**",
		"bold word":         "**Yes**: it has, twice.",
		"byte-order mark":   "\ufeffYes: it has.",
		"curly quote":       "“Yes: it has.”",
		"after blank lines": "\n\n   \nYes: it has.",
	} {
		t.Run(name, func(t *testing.T) {
			task, _, res := runLinesWith(t, "chat-heron-c3", "task-contract-pass-"+strings.ReplaceAll(name, " ", "-"),
				func(c *Config) { c.AnswerOpensWith = plannerOpenings },
				resultLine(t, answer),
			)
			if res.State != lib.StateCompleted {
				t.Fatalf("state %q, want completed", res.State)
			}
			if got := artifactText(task, lib.ArtifactResult); got != strings.TrimSpace(answer) && got != answer {
				t.Errorf("result = %q, want %q", got, answer)
			}
		})
	}
	for name, answer := range map[string]string{
		"lowercase":            "yes: it has.",
		"opening on line two":  "Here is what I found.\nYes: it has.",
		"opening mid-line":     "I checked. Yes: it has.",
		"working then opening": "Wait: should I start with Partly?\nPartly: one of two.",
	} {
		t.Run("refused/"+name, func(t *testing.T) {
			task, _, res := runLinesWith(t, "chat-heron-c4", "task-contract-refuse-"+strings.ReplaceAll(name, " ", "-"),
				func(c *Config) { c.AnswerOpensWith = plannerOpenings },
				resultLine(t, answer),
			)
			if res.State != lib.StateFailed || task.Artifact(lib.ArtifactResult) != nil {
				t.Fatalf("state %q, result %+v, want failed with nothing published", res.State, task.Artifact(lib.ArtifactResult))
			}
		})
	}
}

// A session turn that delegates ends with its one-line result, which is the
// delegation and not an answer, so the contract doesn't apply to it. (A
// profile task's delegation doesn't end its turn; see the next test.)
func TestADelegatingTurnIsNotHeldToTheContract(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session, taskID = "chat-contract-del", "task-contract-del"
	submit(t, c, session, taskID, "find out how the fleet is")
	sock := delegateSock(t)
	armed := filepath.Join(filepath.Dir(sock), "armed")
	harness := stub(t, `
trap '' TERM
touch `+armed+`
echo '{"type":"init","session":"stub-del","model":"m"}'
read first || exit 1
read -t 30 line || true
sleep 60
`)
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.DelegateSocket = sock
	cfg.TaskDeadline = 2 * time.Minute
	cfg.KillGrace = 5 * time.Second
	cfg.AnswerOpensWith = plannerOpenings
	done := runAdapter(context.Background(), cfg)
	waitPath(t, armed, "the stub never armed its TERM trap")
	if reply := askDelegate(t, sock, lib.DelegateRequest{Addressee: "platform", Text: "how is the fleet?"}); !reply.OK {
		t.Fatalf("refused: %+v", reply)
	}
	out := waitOutcome(t, done, 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v, want completed", out.res.State, out.err)
	}
	if r := artifactText(foldTask(t, c, session, taskID), lib.ArtifactResult); r != "delegated to platform" {
		t.Fatalf("result = %q, want the delegation line", r)
	}
}

// A profile task that delegates doesn't end its turn on the delegation: it
// waits, and the answer it gives once its children report is its answer, so
// the contract holds it. The leak is withheld; an answer that opens as
// declared is published.
func TestAProfileParentsAnswerAfterItsChildrenReportIsHeldToTheContract(t *testing.T) {
	for _, tc := range []struct {
		name, final string
		want        lib.TaskState
	}{
		{"leak", leadingWorking(t), lib.StateFailed},
		{"declared", "Yes: the fleet is healthy.", lib.StateCompleted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			url := startServer(t)
			c := testClient(t, url)
			addressee, taskID := "auditor-contract-"+tc.name, "task-wait-contract-"+tc.name
			submit(t, c, addressee, taskID, "how is the fleet?")
			p := newParentStub(t, nil, resultLine(t, tc.final))
			cfg := parentConfig(url, taskID, addressee, p)
			cfg.AnswerOpensWith = plannerOpenings
			done := runDispatched(context.Background(), cfg)
			p.armed(t)
			if reply := askDelegate(t, p.sock(), lib.DelegateRequest{Addressee: "cluster", Text: "how is the fleet?"}); !reply.OK {
				t.Fatalf("delegate reply = %+v", reply)
			}
			p.delegated(t)
			waitWorkingNote(t, url, addressee, taskID, "waiting on 1 delegated task")
			sendChildEnd(t, c, addressee, taskID, childPart(t, lib.ChildResult{ChildTaskID: "child-1", Addressee: "cluster", State: lib.StateCompleted, Text: "healthy"}))

			out := waitOutcome(t, done, 45*time.Second)
			if out.res.State != tc.want {
				t.Fatalf("run: state=%q err=%v, want %q", out.res.State, out.err, tc.want)
			}
			p.delivery(t)
			got := artifactText(foldTask(t, c, addressee, taskID), lib.ArtifactResult)
			if tc.want == lib.StateFailed && got != "" {
				t.Errorf("a withheld answer was published: %.80q", got)
			}
			if tc.want == lib.StateCompleted && got != tc.final {
				t.Errorf("result = %q, want %q", got, tc.final)
			}
		})
	}
}

// The profile worker reads the contract from the persona it loads and holds
// each task's answer to it: the leak is withheld on a dispatched task.
func TestAProfileWorkerHoldsItsTasksToThePersonasContract(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"persona.yaml", "instructions.md"} {
		b, err := os.ReadFile(filepath.Join(fleetAuditPersona, name))
		if err != nil {
			t.Fatal(err)
		}
		if name == "persona.yaml" {
			b = append(b, []byte("answer:\n  opensWith: [\"Yes:\", \"Not that I can find\", \"Partly:\"]\n")...)
		}
		if err := os.WriteFile(filepath.Join(dir, name), b, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	out, _, err := renderPersona(ProfileWorkerConfig{PersonaDir: dir, Harness: persona.CoreAgent}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(out.AnswerOpensWith, "|") != "Yes:|Not that I can find|Partly:" {
		t.Fatalf("rendered contract = %q", out.AnswerOpensWith)
	}

	url := startServer(t)
	d := newFakeDispatcher(t, url)
	resultFile := filepath.Join(t.TempDir(), "result")
	if err := os.WriteFile(resultFile, []byte(resultLine(t, leadingWorking(t))+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	harness := stub(t, `
read -r first || exit 1
echo '{"type":"init","session":"s-contract","model":"m"}'
cat `+resultFile+`
`)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, url, harness)
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
	startProfileWorkerWith(t, ctx, cfg, ProfileWorkerConfig{Tier: pwTier, PersonaDir: dir, Harness: persona.CoreAgent, Workdir: "/scratch"})

	const task = "task-pw-contract"
	d.offerAccepted(task, profileSubmission(t, task, "has anyone fixed the synthetic widget?", nil), 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	if _, final := drainLeases(d, task, 20*time.Second); !final {
		t.Fatal("no final renewal after the task ended")
	}
	got := foldTask(t, testClient(t, url), pwProfile, task)
	if got.State != lib.StateFailed || got.Artifact(lib.ArtifactResult) != nil {
		t.Fatalf("state %q, result %+v, want failed with nothing published", got.State, got.Artifact(lib.ArtifactResult))
	}
	f := finalStatuses(t, url, pwProfile, task)
	if len(f) != 1 || !strings.HasPrefix(joinParts(f[0].Status.Message.Parts), "reason: "+answerscrub.UnstructuredReasoningToken+" - ") {
		t.Fatalf("finals = %+v, want one failed with the reasoning token", f)
	}
}

// A failed turn's text is the terminal's partial output, which the contract
// holds too: the leak, ending a turn that ran out of its budget, isn't
// attached, and a failed turn whose text opens as declared still is. The
// turn keeps its own reason: the contract withholds the text, it doesn't
// relabel the failure as reasoning.
func TestTheContractHoldsAFailedTurnsPartialOutput(t *testing.T) {
	_, final, res := runLinesWith(t, "chat-heron-c5", "task-contract-evidence",
		func(c *Config) { c.AnswerOpensWith = plannerOpenings },
		failedResultLine(t, leadingWorking(t)),
	)
	if res.State != lib.StateFailed {
		t.Fatalf("state %q, want failed", res.State)
	}
	reason := final.Status.Message.Parts[0].Text
	if strings.Contains(reason, "partial output") || strings.Contains(reason, "answer rules") {
		t.Fatalf("reason = %q, want no partial output", reason)
	}
	if !strings.HasPrefix(reason, "reason: error_max_turns - ") || strings.Contains(reason, answerscrub.UnstructuredReasoningToken) {
		t.Fatalf("reason = %q, want the turn's own error_max_turns reason, not the reasoning token", reason)
	}
	_, final, _ = runLinesWith(t, "chat-heron-c6", "task-contract-evidence-ok",
		func(c *Config) { c.AnswerOpensWith = plannerOpenings },
		failedResultLine(t, "Partly: one repository checked before the budget ran out."),
	)
	if reason := final.Status.Message.Parts[0].Text; !strings.Contains(reason, "partial output:\nPartly: one repository") {
		t.Fatalf("reason = %q, want the declared opening attached as partial output", reason)
	}
}
