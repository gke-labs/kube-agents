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
		if r != ' ' && (!unicode.IsPrint(r) ||
			unicode.Is(unicode.Other_Default_Ignorable_Code_Point, r) ||
			unicode.Is(unicode.Variation_Selector, r) ||
			r == '\u2800') {
			return r
		}
	}
	return -1
}

// A step title built from a call's arguments carries none of their
// non-printing characters: line breaks and tabs become spaces, and escape
// sequences, bidirectional overrides and zero-width characters are dropped
// from a file path, a
// cluster, a search query, a skill name and a card title alike, and an
// ordinary value reads as before.
func TestAStepTitleDropsAnArgumentsNonPrintingCharacters(t *testing.T) {
	for _, c := range []struct {
		tool string
		args map[string]any
		want string
	}{
		{"read_file", map[string]any{"path": "/scratch/out/deploy\n.yaml"}, "Reading out/deploy .yaml."},
		{"read_file", map[string]any{"path": "/scratch/invoice\u202egpj.exe"}, "Reading scratch/invoicegpj.exe."},
		{"write_file", map[string]any{"path": "/scratch/\x1b[31mred\x1b[0m.txt"}, "Writing scratch/[31mred[0m.txt."},
		{"search_files", map[string]any{"pattern": "*.ya\u200bml"}, "Inspecting workspace files (*.yaml)."},
		{"tool_search", map[string]any{"query": "list\u034fclusters"}, "Searching available tools (listclusters)."},
		{"tool_search", map[string]any{"query": "list\ufe0fclusters"}, "Searching available tools (listclusters)."},
		{"tool_search", map[string]any{"query": "list\u115fclusters"}, "Searching available tools (listclusters)."},
		{"tool_search", map[string]any{"query": "list\u3164clusters"}, "Searching available tools (listclusters)."},
		{"tool_search", map[string]any{"query": "list\u2800clusters"}, "Searching available tools (listclusters)."},
		{"tool_search", map[string]any{"query": "list\r\nclusters"}, "Searching available tools (list clusters)."},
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
	if !strings.Contains(step.Subtask.Title, "Inspect nodes on seeded-a") {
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
	// A seen value split by a zero-width character, a default-ignorable
	// code point, or a blank character: the strip comes before the scrub,
	// so the scrub sees it whole.
	for _, tc := range []struct {
		name string
		char string
	}{
		{"zero-width space", "\u200b"},
		{"combining grapheme joiner", "\u034f"},
		{"variation selector-16", "\ufe0f"},
		{"Hangul choseong filler", "\u115f"},
		{"Hangul filler", "\u3164"},
		{"braille pattern blank", "\u2800"},
	} {
		split := seenValue[:4] + tc.char + seenValue[4:]
		readTitle := describePlannedTool("read_file", map[string]any{"path": "/scratch/" + split}, &a.secrets)
		if strings.Contains(readTitle, seenValue[:4]) || strings.Contains(readTitle, seenValue[4:]) || printableOnly(readTitle) != -1 {
			t.Errorf("%s split read_file title = %q, carries seen value fragment or non-printing character", tc.name, readTitle)
		}
		toolTitle := describePlannedTool("tool_search", map[string]any{"query": split}, &a.secrets)
		if strings.Contains(toolTitle, seenValue[:4]) || strings.Contains(toolTitle, seenValue[4:]) || printableOnly(toolTitle) != -1 {
			t.Errorf("%s split tool_search title = %q, carries seen value fragment or non-printing character", tc.name, toolTitle)
		}
	}
	raw, _ := json.Marshal(map[string]any{"path": "/scratch/" + seenValue})
	check("entry title", a.entryTitleLocked("call-1", "read_file", raw))
	longTitle := "Inspect " + strings.Repeat("n", shortCardTitleCap-15) + " " + seenValue
	row := kanbanCardRow{ID: "t_1", Title: longTitle, Status: "done"}
	step := cardStep(row, 1, 1, "task-1", a)
	check("card step title", step.Title)
	check("card subtask title", step.Subtask.Title)
	check("card answer line", cardAnswerText(kanbanCardRow{ID: "t_2", Title: longTitle, Status: "failed"}, a))
	a.SyncKanbanCard("t_3", longTitle, "")
	check("recorded card title", a.trace.cardTitles["t_3"])
	// A title naming its subject after "for", which the short title keeps.
	forTitle := "Check nodes for " + seenValue
	check("short card step title", cardStep(kanbanCardRow{ID: "t_4", Title: forTitle, Status: "done"}, 1, 1, "task-1", a).Title)
	check("short card answer line", cardAnswerText(kanbanCardRow{ID: "t_5", Title: forTitle, Status: "failed"}, a))
	a.SyncKanbanCard("t_6", forTitle, "")
	check("short recorded card title", a.trace.cardTitles["t_6"])
}

// A shell command keeps its line breaks and tabs as separators while it is
// parsed, so a multi-line command's program, verb and cluster read as they
// did, and no word joins its neighbour across a line.
func TestAShellTitleReadsAMultiLineCommandAsBefore(t *testing.T) {
	for cmd, want := range map[string]string{
		"cd /work\nkubectl get pods -n x":              "Running kubectl get.",
		"kubectl\tget pods":                            "Running kubectl get.",
		"true\nhelm list":                              "Running helm list.",
		"kubectl get pods --context prod-a\necho done": "Running kubectl get (prod-a).",
		"kubectl get pods --context prod-a\u200b":      "Running kubectl get (prod-a).",
	} {
		if got := describeShellTool("terminal", map[string]any{"command": cmd}, nil); got != want {
			t.Errorf("describeShellTool(%q) = %q, want %q", cmd, got, want)
		}
	}
}

// A planned call's tool name is the model's, and the default title names
// it: it gets the same cleaning and full scrub as an argument, the name a
// tool_call wrapper's calls carry included.
func TestAPlannedToolNameGetsTheFullScrub(t *testing.T) {
	a := &activityState{sessionID: "s"}
	a.secrets.Add(seenValue)
	for name, raw := range map[string]struct {
		tool string
		args string
	}{
		"top level": {"y\u200b" + seenValue, `{}`},
		"wrapped":   {hermesToolCallWrapper, `{"calls":[{"name":"y\u200b` + seenValue + `","arguments":{}}]}`},
	} {
		for _, title := range expandPlannedToolCall(raw.tool, json.RawMessage(raw.args), true, 0, &a.secrets) {
			if strings.Contains(title, seenValue[:7]) || printableOnly(title) != -1 {
				t.Errorf("%s: title %q carries the seen value or a non-printing character", name, title)
			}
		}
	}
}

// The delivery paths pass the run's own seen values: a post_api_request's
// plan step and a kanban_create's recorded card title, as the bridge
// observes them.
func TestTheDeliveryPathsScrubTitlesWithTheRunsSeenValues(t *testing.T) {
	a := newActivityState(false)
	a.sessionID = "a2a-coord"
	a.secrets.Add(seenValue)
	plan := delivery(t, hookPostAPIRequest, "a2a-coord", map[string]any{"extra": map[string]any{
		"api_call_count": 1, "finish_reason": "tool_calls",
		"response": map[string]any{"finish_reason": "tool_calls", "assistant_message": map[string]any{
			"tool_calls": []any{map[string]any{"id": "c1", "type": "function", "function": map[string]any{
				"name": "read_file", "arguments": `{"path":"/scratch/` + seenValue + `.yaml"}`}}}}},
	}})
	_, _, steps := a.observe(plan)
	if len(steps) == 0 {
		t.Fatal("the plan delivery closed no step")
	}
	for _, st := range steps {
		if strings.Contains(st.Title, seenValue[:7]) {
			t.Errorf("plan step title %q carries the seen value", st.Title)
		}
	}
	create := delivery(t, hookPostToolCall, "a2a-coord", map[string]any{
		"delivery_id": "d-create", "tool_name": kanbanCreateTool,
		"tool_input": map[string]any{"title": "Check nodes for " + seenValue},
		"extra":      map[string]any{"tool_call_id": "c2", "status": "ok", "result": map[string]any{"id": "t_card1"}},
	})
	a.observe(create)
	got, ok := a.trace.cardTitles["t_card1"]
	if !ok {
		t.Fatal("the kanban_create recorded no card title")
	}
	if strings.Contains(got, seenValue[:7]) {
		t.Errorf("recorded card title %q carries the seen value", got)
	}
}

// A card-stop answer's titles are cleaned and get the run's full scrub
// before their cap, in every list: a seen value placed so the cap would
// keep its head, and a title's non-printing characters, reach none of them.
func TestACardStopResultScrubsItsTitlesBeforeTheCap(t *testing.T) {
	a := &activityState{sessionID: "s"}
	a.secrets.Add(seenValue)
	title := strings.Repeat("c", cardStopTitleMax-8) + seenValue
	answer := map[string]any{
		"stopped":    []any{map[string]any{"id": "t_1", "title": title, "prior_status": "running"}},
		"settled":    []any{map[string]any{"id": "t_2", "title": "Check\nnodes for " + seenValue}},
		"pending":    []any{map[string]any{"id": "t_3", "title": "drain\u202e " + seenValue}},
		"unresolved": []any{map[string]any{"id": "t_4", "title": seenValue}},
	}
	raw, err := json.Marshal(answer)
	if err != nil {
		t.Fatal(err)
	}
	var r cardStopResponse
	if err := json.Unmarshal(raw, &r); err != nil {
		t.Fatal(err)
	}
	got := cardStopResult(&r, a)
	var titles []string
	for _, c := range got.Stopped {
		titles = append(titles, c.Title)
	}
	for _, c := range got.Settled {
		titles = append(titles, c.Title)
	}
	for _, c := range got.NotStopped {
		titles = append(titles, c.Title)
	}
	if len(titles) != 4 {
		t.Fatalf("got %d titles, want 4: %+v", len(titles), got)
	}
	for _, title := range titles {
		if strings.Contains(title, seenValue[:7]) || printableOnly(title) != -1 {
			t.Errorf("card-stop title %q carries the seen value or a non-printing character", title)
		}
	}
}

// A value the task has seen that holds a tab or a line break is scrubbed
// while the text still has that whitespace, before it becomes a space.
func TestAStepTitleScrubsBeforeItsWhitespaceChanges(t *testing.T) {
	const withTab = "Zq8v\tT2mWc4xLp9Rb"
	a := &activityState{sessionID: "s"}
	a.secrets.Add(withTab)
	for name, title := range map[string]string{
		"read_file title":   describePlannedTool("read_file", map[string]any{"path": "/scratch/x" + withTab}, &a.secrets),
		"tool_search title": describePlannedTool("tool_search", map[string]any{"query": withTab}, &a.secrets),
		"shell title":       describePlannedTool("terminal", map[string]any{"command": "kubectl get pods", "cluster": withTab}, &a.secrets),
		"card step title":   cardStep(kanbanCardRow{ID: "t_1", Title: "Check nodes for " + withTab, Status: "done"}, 1, 1, "task-1", a).Title,
	} {
		if strings.Contains(title, "T2mWc4xLp9Rb") {
			t.Errorf("%s = %q, carries a seen value", name, title)
		}
	}
}

// A canceled turn's card-stop result, text and CardStop part alike, gets the
// run's full scrub on its titles.
func TestACanceledCardStopResultScrubsWithTheRunsSeenValues(t *testing.T) {
	a := &activityState{sessionID: "s"}
	a.secrets.Add(seenValue)
	raw, err := json.Marshal(map[string]any{
		"stopped": []any{map[string]any{"id": "t_1", "title": "Check nodes for " + seenValue, "prior_status": "running"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	var r cardStopResponse
	if err := json.Unmarshal(raw, &r); err != nil {
		t.Fatal(err)
	}
	text, data := canceledCardStopResult(&r, "", a)
	if !strings.Contains(string(data), "t_1") {
		t.Fatalf("the CardStop part lacks the stopped card: %s", data)
	}
	for name, got := range map[string]string{"text": text, "CardStop part": string(data)} {
		if strings.Contains(got, seenValue[:7]) {
			t.Errorf("%s carries the seen value: %q", name, got)
		}
	}
}

// A seen value inside the shell command itself, not only in its cluster
// argument, is scrubbed from the title the command's words make.
func TestAShellTitleScrubsASeenValueInTheCommand(t *testing.T) {
	a := &activityState{sessionID: "s"}
	a.secrets.Add(seenValue)
	for _, cmd := range []string{
		"kubectl --context " + seenValue + " get pods",
		"kubectl get pods --context " + seenValue,
		"cd /work\nkubectl get pods --context " + seenValue,
		// Split by a zero-width character, which the cleaning drops: only
		// the scrub after it sees the value whole.
		"kubectl get pods --context " + seenValue[:4] + "\u200b" + seenValue[4:],
	} {
		got := describePlannedTool("terminal", map[string]any{"command": cmd}, &a.secrets)
		if strings.Contains(got, seenValue[:4]) {
			t.Errorf("shell title for %q = %q, carries the seen value", cmd, got)
		}
	}
	// A seen value holding a tab, which the cleaning turns into a space and
	// so into two words: only the scrub before it sees the value whole, and
	// without it the title names the value's first word.
	b := &activityState{sessionID: "s"}
	const withTab = "Zq8v\tT2mWc4xLp9Rb"
	b.secrets.Add(withTab)
	if got := describePlannedTool("terminal", map[string]any{"command": "kubectl get pods --context " + withTab}, &b.secrets); strings.Contains(got, "Zq8v") {
		t.Errorf("shell title for a tab-holding seen value = %q, carries part of it", got)
	}
}
