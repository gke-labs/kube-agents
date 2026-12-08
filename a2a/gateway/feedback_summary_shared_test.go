package gateway

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
)

// gatewayTasksPrefix starts the one line the gateway fills from its session
// records and the shared block leaves unavailable.
const gatewayTasksPrefix = "gateway tasks ("

// gatewayTasksUnavailable ends that line when no roll-up was handed to the render.
const gatewayTasksUnavailable = ": unavailable"

// TestFeedbackSummaryPostsTheSharedBlock: what the gateway posts for the
// shared fixture is lib/feedbacksummary's block_without_rollup.txt, the file
// the web console's endpoint is held to, line for line, but for the three
// lines that are the door's or the day's: the title's date, the install's
// age, and the task roll-up only the gateway can count.
func TestFeedbackSummaryPostsTheSharedBlock(t *testing.T) {
	t.Parallel()
	want, err := os.ReadFile(filepath.Join("..", "lib", "feedbacksummary", "testdata", "block_without_rollup.txt"))
	if err != nil {
		t.Fatal(err)
	}
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4-gke.1234000"}
	conv := "discord:g1/thread-fbs5"
	sessionRigTurn(r, conv, "fbs-140", "/feedback summary")
	waitFor(t, "summary", postedContaining(r, feedbacksummary.Title))
	var got string
	for _, p := range postsIn(r, conv) {
		if strings.Contains(p.Text, feedbacksummary.Title) {
			got = p.Text
		}
	}
	gotLines, wantLines := strings.Split(got, "\n"), strings.Split(strings.TrimSuffix(string(want), "\n"), "\n")
	if len(gotLines) != len(wantLines) {
		t.Fatalf("the gateway posted %d lines, the shared block has %d:\n%s", len(gotLines), len(wantLines), got)
	}
	varying := []string{feedbacksummary.Title + " (", "  installed: ", gatewayTasksPrefix}
	rollupDiffered := false
	for i := range wantLines {
		if gotLines[i] == wantLines[i] {
			continue
		}
		// The gateway's line carries its count; the shared block's ends in the
		// word the render prints with no roll-up.
		if strings.HasPrefix(gotLines[i], gatewayTasksPrefix) && !strings.HasSuffix(gotLines[i], gatewayTasksUnavailable) {
			rollupDiffered = true
		}
		ok := false
		for _, prefix := range varying {
			ok = ok || (strings.HasPrefix(gotLines[i], prefix) && strings.HasPrefix(wantLines[i], prefix))
		}
		if !ok {
			t.Errorf("line %d: the gateway posted %q, the shared block has %q", i+1, gotLines[i], wantLines[i])
		}
	}
	if !rollupDiffered {
		t.Fatal("the gateway tasks line must differ: the gateway counts the roll-up the shared block lacks")
	}
}
