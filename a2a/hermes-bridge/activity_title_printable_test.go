package hermesbridge

import (
	"encoding/json"
	"strings"
	"testing"
	"unicode"
)

// printableOnly reports the first non-printing rune in s other than a plain
// space, or -1 when there is none.
func printableOnly(s string) rune {
	for _, r := range s {
		if r != ' ' && !unicode.IsPrint(r) {
			return r
		}
	}
	return -1
}

// A step title built from a call's arguments carries none of their
// non-printing characters: line breaks, escape sequences, bidirectional
// overrides and zero-width characters are dropped from a file path, a
// cluster, a search query, a skill name and a card title alike, and an
// ordinary value reads as before.
func TestAStepTitleDropsAnArgumentsNonPrintingCharacters(t *testing.T) {
	for _, c := range []struct {
		tool string
		args map[string]any
		want string
	}{
		{"read_file", map[string]any{"path": "/scratch/out/deploy\n.yaml"}, "Reading out/deploy.yaml."},
		{"read_file", map[string]any{"path": "/scratch/invoice\u202egpj.exe"}, "Reading scratch/invoicegpj.exe."},
		{"write_file", map[string]any{"path": "/scratch/\x1b[31mred\x1b[0m.txt"}, "Writing scratch/[31mred[0m.txt."},
		{"search_files", map[string]any{"pattern": "*.ya\u200bml"}, "Inspecting workspace files (*.yaml)."},
		{"tool_search", map[string]any{"query": "list\r\nclusters"}, "Searching available tools (listclusters)."},
		{"skill_view", map[string]any{"name": "gke-\u2066triage"}, "Loading skill gke-triage."},
		{"mcp__gke__get_cluster", map[string]any{"name": "seeded\u200b-a"}, "Inspecting GKE cluster seeded-a."},
		{kanbanCreateTool, map[string]any{"title": "Check\tnodes for seeded-a"}, "Delegating specialist task: seeded-a."},
		// Ordinary values, as before.
		{"read_file", map[string]any{"path": "/scratch/clusters/seeded-a/deploy.yaml"}, "Reading seeded-a/deploy.yaml."},
		{"tool_search", map[string]any{"query": "list clusters"}, "Searching available tools (list clusters)."},
	} {
		if got := describePlannedTool(c.tool, c.args, nil); got != c.want {
			t.Errorf("describePlannedTool(%s, %q) = %q, want %q", c.tool, c.args, got, c.want)
		}
	}
}

// A space character in an argument becomes a plain space rather than going
// with the other non-printing characters, so a value written with a
// no-break or ideographic space keeps its gap. A value that is only
// non-printing characters names no subject.
func TestAStepTitleKeepsSpacesAndDropsAnEmptiedValue(t *testing.T) {
	if got, want := describePlannedTool("tool_search", map[string]any{"query": "list\u00a0clusters"}, nil), "Searching available tools (list clusters)."; got != want {
		t.Errorf("no-break space: got %q, want %q", got, want)
	}
	if got, want := describePlannedTool("read_file", map[string]any{"path": "\n\u202e\u200b"}, nil), "Reading file in the workspace."; got != want {
		t.Errorf("emptied path: got %q, want %q", got, want)
	}
}

// A card's title reaches its step and the card's synthesis line with its
// non-printing characters dropped, from kanban.db as from kanban_create.
func TestACardTitleDropsItsNonPrintingCharacters(t *testing.T) {
	row := kanbanCardRow{ID: "t_1", Title: "Inspect\nnodes\u202e on seeded-a", Status: "done"}
	step := cardStep(row, 1, 1, "task-1", nil)
	for name, text := range map[string]string{"step title": step.Title, "subtask title": step.Subtask.Title} {
		if r := printableOnly(text); r != -1 {
			t.Errorf("%s %q carries %U", name, text, r)
		}
	}
	if !strings.Contains(step.Subtask.Title, "Inspectnodes on seeded-a") {
		t.Errorf("subtask title %q, want the title with its non-printing characters dropped", step.Subtask.Title)
	}
	a := &activityState{sessionID: "s"}
	a.SyncKanbanCard("t_1", row.Title, "")
	if got := a.trace.cardTitles["t_1"]; printableOnly(got) != -1 || got == "" {
		t.Errorf("recorded card title %q, want it printable and non-empty", got)
	}
}

// A secret split by a zero-width character is still found, since the
// characters go before the scrub, and one crossing a title's cap is
// scrubbed whole before the cap cuts it.
func TestAStepTitleScrubsBeforeItCaps(t *testing.T) {
	const token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
	head := token[len("ghp_") : len("ghp_")+8]
	for name, query := range map[string]string{
		"split":    "ghp_\u200b" + token[len("ghp_"):],
		"over cap": strings.Repeat("q", toolSearchQueryCap-len("ghp_")-8) + token,
	} {
		got := describePlannedTool("tool_search", map[string]any{"query": query}, nil)
		if strings.Contains(got, head) {
			t.Errorf("%s: title %q carries part of the token", name, got)
		}
	}
}

// seenValue is made up for these tests: sixteen bytes with no shape the
// scrubber knows, so only the task's seen values can redact it.
const seenValue = "Zq8vT2mWc4xLp9Rb"

// A step title gets the task's full scrub, as the answer does: a value the
// task has seen is redacted from an argument before any cap, so a cap can't
// cut it in two and publish its head. The same for a card's title, on its
// step, in the answer line and as recorded from kanban.db.
func TestAStepTitleGetsTheTasksFullScrubBeforeItsCap(t *testing.T) {
	a := &activityState{sessionID: "s"}
	a.secrets.Add(seenValue)
	head := seenValue[:7]
	check := func(name, got string) {
		t.Helper()
		if strings.Contains(got, head) {
			t.Errorf("%s = %q, carries the head of a seen value", name, got)
		}
	}
	check("read_file title", describePlannedTool("read_file", map[string]any{"path": "/scratch/" + seenValue + ".yaml"}, &a.secrets))
	// Placed so a cap at toolSearchQueryCap would keep the value's first seven bytes.
	query := strings.Repeat("q", toolSearchQueryCap-7) + seenValue
	check("tool_search title", describePlannedTool("tool_search", map[string]any{"query": query}, &a.secrets))
	check("shell title", describePlannedTool("terminal", map[string]any{"command": "kubectl get pods", "cluster": seenValue}, &a.secrets))
	raw, _ := json.Marshal(map[string]any{"path": "/scratch/" + seenValue})
	check("entry title", a.entryTitleLocked("call-1", "read_file", raw))
	longTitle := "Inspect " + strings.Repeat("n", shortCardTitleCap-15) + " " + seenValue
	row := kanbanCardRow{ID: "t_1", Title: longTitle, Status: "done"}
	step := cardStep(row, 1, 1, "task-1", &a.secrets)
	check("card step title", step.Title)
	check("card subtask title", step.Subtask.Title)
	check("card answer line", cardAnswerText(kanbanCardRow{ID: "t_2", Title: longTitle, Status: "failed"}, &a.secrets))
	a.SyncKanbanCard("t_3", longTitle, "")
	check("recorded card title", a.trace.cardTitles["t_3"])
	// A title naming its subject after "for", which the short title keeps.
	forTitle := "Check nodes for " + seenValue
	check("short card step title", cardStep(kanbanCardRow{ID: "t_4", Title: forTitle, Status: "done"}, 1, 1, "task-1", &a.secrets).Title)
	check("short card answer line", cardAnswerText(kanbanCardRow{ID: "t_5", Title: forTitle, Status: "failed"}, &a.secrets))
	a.SyncKanbanCard("t_6", forTitle, "")
	check("short recorded card title", a.trace.cardTitles["t_6"])
}
