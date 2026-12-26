package gateway

import (
	"context"
	"encoding/json"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// TestAProposalIsConfirmedThroughTheA2ADoor: the A2A door (and the MCP
// send_message tool behind it) draws no buttons, so the card goes to the
// caller as text with its short code. The caller reads the code from the
// task it sees and confirms with a later message on the same conversation;
// that commits once and answers with the outcome. The same reply from
// another caller is on that caller's own conversation and commits nothing.
func TestAProposalIsConfirmedThroughTheA2ADoor(t *testing.T) {
	t.Parallel()
	r := startA2ARig(t)
	var commits atomic.Int32
	r.g.RegisterProposalKind(ProposalSchedule, func(context.Context, Proposal) CommitOutcome {
		commits.Add(1)
		return CommitOutcome{Done: true, Line: "Created schedule nightly-audit."}
	}, func([]byte) ProposalLabels {
		return ProposalLabels{Headline: "Create this schedule?", Keys: confirmLabels}
	})

	const ctxID = "ctx-schedule"
	conv := "a2a:" + a2aTestCaller + ":" + ctxID
	ask := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("make a nightly audit", "m-1", ctxID, false)))
	origin := r.awaitTask(t, "platform")
	// The agent's turn is under way (the relay's rolling line is up) when
	// its schedule tool proposes, then it answers and ends.
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	r.getUntil(t, a2aTestCaller, ask.ID, "the turn to be working", func(task a2aTaskObject) bool { return task.Status.State == lib.StateWorking })
	requester := TaskRequester{Backend: a2aBackend, Subject: requesterSubject(r.g.ps, a2aBackend, a2aTestCaller)}
	if _, err := r.g.Propose(ctx, ProposalSchedule, requester, origin.TaskID, conv, []byte(confirmSchedule)); err != nil {
		t.Fatalf("Propose: %v", err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "I have put the schedule to you to confirm."}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}

	codeRE := regexp.MustCompile(`"` + regexp.QuoteMeta(proposalConfirmPrefix) + `([0-9A-F]{6})"`)
	var code string
	r.getUntil(t, a2aTestCaller, ask.ID, "the card in what the caller sees", func(task a2aTaskObject) bool {
		for _, m := range task.History {
			if c := codeRE.FindStringSubmatch(joinTextParts(m.Parts)); c != nil {
				code = c[1]
				return task.Status.State == lib.StateCompleted
			}
		}
		return false
	})
	reply := proposalConfirmPrefix + code

	_ = r.rpc(t, a2aTestOtherCaller, a2aMethodSend, sendParams(reply, "m-2", ctxID, false))
	resp := r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams(reply, "m-3", ctxID, false))
	if n := commits.Load(); n != 1 {
		t.Fatalf("commits = %d, want the caller's confirm alone", n)
	}
	// The confirm's own send answers with the outcome: the card it edits
	// was posted on the earlier turn, which this send does not read.
	if resp.Error != nil {
		t.Fatalf("the confirm's send failed: %+v", resp.Error)
	}
	raw, _ := json.Marshal(resp.Result)
	if !strings.Contains(string(raw), "Created schedule nightly-audit.") {
		t.Errorf("the confirm's send answered %s, want the outcome line", raw)
	}
}
