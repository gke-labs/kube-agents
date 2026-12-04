package feedbacksummary

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestAnswerWithoutARollupIsTheSharedBlock: testdata/block_without_rollup.txt
// is the block for the shared fixture with no task roll-up, the form the web
// console serves. The gateway's and the console's tests hold what each door
// answers with to the same file, so the two cannot drift apart unseen.
func TestAnswerWithoutARollupIsTheSharedBlock(t *testing.T) {
	want, err := os.ReadFile(filepath.Join("testdata", "block_without_rollup.txt"))
	if err != nil {
		t.Fatal(err)
	}
	text, leaked := Answer(summaryNow, summaryCR(), "v1.33.4-gke.1234000", DefaultWindow, TaskRollup{}, false)
	if leaked != 0 || text != strings.TrimSuffix(string(want), "\n") {
		t.Fatalf("Answer = %d leaked,\n%s\nwant\n%s", leaked, text, want)
	}
}

// TestAnswerRefusesABlockThatNamesTheInstall: the answer is the fixed notice
// and the count, never the block or the identifier.
func TestAnswerRefusesABlockThatNamesTheInstall(t *testing.T) {
	cr := summaryCR()
	cr["status"].(map[string]any)["usage"].(map[string]any)["activeInterfaces"] = []any{"slack", "prod-eu-1"}
	text, leaked := Answer(summaryNow, cr, "v1", DefaultWindow, TaskRollup{}, false)
	if text != RefusedNotice || leaked != 1 {
		t.Fatalf("Answer = %q, %d; want the refused notice and one identifier", text, leaked)
	}
}

// TestUsageLinesAreTheRendersUsageToolsAndPerformanceLines: UsageLines is the
// slice of the block between the environment lines and the latency note.
func TestUsageLinesAreTheRendersUsageToolsAndPerformanceLines(t *testing.T) {
	cr := summaryCR()
	usage := cr["status"].(map[string]any)["usage"].(map[string]any)
	lines := UsageLines(usage)
	if lines[0] != "usage:" || lines[len(lines)-1] != "  spend (since install): 3.03 USD" {
		t.Fatalf("UsageLines = %q", lines)
	}
	text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	if want := "\n" + strings.Join(lines, "\n") + "\n" + usageSummaryLatencyNote + "\n"; !strings.Contains(text, want) {
		t.Fatalf("the block does not carry UsageLines in place:\n%s", text)
	}
}
