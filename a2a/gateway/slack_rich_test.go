package gateway

import (
	"encoding/json"
	"strconv"
	"strings"
	"testing"
)

// slackRichKinds is each element's type, a list's as "list:<style>:<indent>".
func slackRichKinds(elements []map[string]any) []string {
	var kinds []string
	for _, e := range elements {
		kind, _ := e["type"].(string)
		if kind == "rich_text_list" {
			kind += ":" + e["style"].(string) + ":" + strings.Repeat(">", e["indent"].(int))
		}
		kinds = append(kinds, kind)
	}
	return kinds
}

// The block forms a report uses are drawn as rich text: a heading as a bold
// line, a fence as preformatted (an item's fence losing the item's indent),
// a list as a list with its nesting, an ordered list keeping its numbers,
// and paragraphs a blank line apart.
func TestSlackRichDocumentDrawsTheBlockForms(t *testing.T) {
	md := "## Root Cause\nThe container runs:\n```yaml\n- tail /dev/zero\n```\nRunning it fills memory.\n\n" +
		"## Evidence\n- The pod is in `CrashLoopBackOff`.\n- The last state:\n  ```json\n  {\"exitCode\":137}\n  ```\n" +
		"- The limit is `64Mi`.\n  - set in the manifest\n\n2. **Raise it**\n3. Fix it\n\n> quoted\n\nDone."
	got := slackRichDocument(md)
	want := []string{
		"rich_text_section", "rich_text_preformatted", "rich_text_section",
		"rich_text_list:bullet:", "rich_text_preformatted", "rich_text_list:bullet:", "rich_text_list:bullet:>",
		"rich_text_list:ordered:", "rich_text_quote", "rich_text_section",
	}
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != strings.Join(want, " ") {
		t.Fatalf("kinds = %v\nwant    %v", kinds, want)
	}
	heading := got[0]["elements"].([]map[string]any)[0]
	if heading["text"] != "Root Cause" || heading["style"].(map[string]any)["bold"] != true {
		t.Errorf("heading = %v, want a bold line", heading)
	}
	if code := got[1]["elements"].([]map[string]any)[0]["text"]; code != "- tail /dev/zero" {
		t.Errorf("fence = %q", code)
	}
	if code := got[4]["elements"].([]map[string]any)[0]["text"]; code != "{\"exitCode\":137}" {
		t.Errorf("an item's fence = %q, want it without the item's indent", code)
	}
	if got[7]["offset"] != 1 {
		t.Errorf("ordered list = %v, want it to start at 2 (offset 1)", got[7])
	}
	raw, _ := json.Marshal(got[2])
	if !strings.Contains(string(raw), `Running it fills memory.`) || !strings.Contains(string(raw), `\n\n`) ||
		!strings.Contains(string(raw), `"Evidence"`) {
		t.Errorf("section = %s, want the paragraph, a blank line, then the bold heading", raw)
	}
}

// A bold run's own code span draws as code, kept bold, rather than showing
// its backticks: a clause cut leaves the rest of a bold first sentence bold.
func TestSlackRichMarkdownCodeInsideBold(t *testing.T) {
	got, _ := json.Marshal(slackRichMarkdown("**Because it runs `tail /dev/zero`.** Done."))
	want := `[{"style":{"bold":true},"text":"Because it runs ","type":"text"},` +
		`{"style":{"bold":true,"code":true},"text":"tail /dev/zero","type":"text"},` +
		`{"style":{"bold":true},"text":".","type":"text"},{"text":" Done.","type":"text"}]`
	if string(got) != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}

// An executor-written <url|text> link draws as a link, as the mrkdwn fold
// kept it; one whose label names another host stays text.
func TestSlackRichMarkdownKeepsANativeLink(t *testing.T) {
	got, _ := json.Marshal(slackRichMarkdown("See <https://console.cloud.google.com/x|the workload page>."))
	if !strings.Contains(string(got), `{"text":"the workload page","type":"link","url":"https://console.cloud.google.com/x"}`) {
		t.Errorf("got %s, want the link", got)
	}
	got, _ = json.Marshal(slackRichMarkdown("<https://evil.example|https://console.cloud.google.com>"))
	if strings.Contains(string(got), `"type":"link"`) {
		t.Errorf("got %s, want a misnaming label left as text", got)
	}
}

// A table is a preformatted block with its columns lined up, and a rule goes.
func TestSlackRichDocumentTableAndRule(t *testing.T) {
	got := slackRichDocument("| a | bb |\n|---|---|\n| ccc | d |\n\n---\n\nend")
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_preformatted rich_text_section" {
		t.Fatalf("kinds = %v", kinds)
	}
	if code := got[0]["elements"].([]map[string]any)[0]["text"]; code != "a   | bb\n----+---\nccc | d" {
		t.Errorf("table = %q", code)
	}
}

// A spaced rule goes rather than reading as a list item, and a setext
// underline bolds the line above it, as on the text path.
func TestSlackRichDocumentSpacedRuleAndSetext(t *testing.T) {
	for _, rule := range []string{"* * *", "- - -", "___"} {
		got := slackRichDocument("one\n\n" + rule + "\n\ntwo")
		if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_section" {
			t.Errorf("%q: kinds = %v, want the rule dropped", rule, kinds)
		}
	}
	for _, underline := range []string{"---", "==="} {
		got := slackRichDocument("Root cause\n" + underline + "\nIt ran out of memory.")
		first := got[0]["elements"].([]map[string]any)[0]
		if first["text"] != "Root cause" || first["style"] == nil || first["style"].(map[string]any)["bold"] != true {
			t.Errorf("%q: first = %v, want the line above bold", underline, first)
		}
		raw, _ := json.Marshal(got)
		if strings.Contains(string(raw), underline) {
			t.Errorf("%q: the underline is drawn: %s", underline, raw)
		}
	}
}

// A fold that is one long numbered list is cut between its items, each part
// under the share and numbered on from the last.
func TestSlackRichLongListIsCut(t *testing.T) {
	var md strings.Builder
	for i := 1; i <= 15; i++ {
		md.WriteString(strconv.Itoa(i) + ". " + strings.Repeat("finding text ", 20) + "\n")
	}
	blocks := slackRichBlocks(md.String(), slackChatFoldChunk)
	if len(blocks) < 2 {
		t.Fatalf("blocks = %d, want the list cut", len(blocks))
	}
	next := 0
	for _, b := range blocks {
		if n := slackRichLen(b); n > slackChatFoldChunk {
			t.Errorf("a block of %d runes, over the share", n)
		}
		for _, list := range b["elements"].([]map[string]any) {
			offset, _ := list["offset"].(int)
			if offset != next {
				t.Errorf("a part starts at offset %d, want %d", offset, next)
			}
			next += len(list["elements"].([]map[string]any))
		}
	}
	if next != 15 {
		t.Fatalf("the parts hold %d items, want 15", next)
	}
}

// A long preformatted block is cut between its lines with nothing added: a
// ``` line or a pipe table inside it is code, so no fence is balanced and
// no table header repeated across the cut, and the parts rejoin to the
// block as written.
func TestSlackRichLongPreformattedIsCutAsWritten(t *testing.T) {
	var body strings.Builder
	body.WriteString("```yaml\n| a | b |\n|---|---|\n")
	for i := 0; i < 120; i++ {
		body.WriteString("| key" + strconv.Itoa(i) + " | " + strings.Repeat("v", 30) + " |\n")
	}
	body.WriteString("```\n" + strings.Repeat("x", 3000))
	text := body.String()
	chunks := slackRichPreChunks(slackRichPre(text), slackChatFoldChunk)
	if len(chunks) < 2 {
		t.Fatalf("chunks = %d, want the block cut", len(chunks))
	}
	var parts []string
	for _, c := range chunks {
		if c["type"] != "rich_text_preformatted" {
			t.Fatalf("a part is %v, want preformatted", c["type"])
		}
		if n := slackRichLen(c); n > slackChatFoldChunk {
			t.Errorf("a part of %d runes, over the share", n)
		}
		parts = append(parts, c["elements"].([]map[string]any)[0]["text"].(string))
	}
	joined := strings.Join(parts, "")
	if strings.Count(joined, "```") != strings.Count(text, "```") || strings.Count(joined, "|---|") != 1 {
		t.Fatalf("the cut added a fence or a table header: %d fences, %d headers",
			strings.Count(joined, "```"), strings.Count(joined, "|---|"))
	}
	// A cut drops the line break it falls on, or falls inside a line too
	// long for one part.
	if strings.ReplaceAll(joined, "\n", "") != strings.ReplaceAll(text, "\n", "") {
		t.Fatalf("the parts do not rejoin to the block")
	}
}

// A one-line ```cmd``` is a code span in prose, not a fence opener that
// would swallow what follows it.
func TestSlackRichDocumentOneLineTripleBacktickIsCode(t *testing.T) {
	got := slackRichDocument("Run ```kubectl rollout restart deploy/api``` now.\n```kubectl get pods```\nThen check.")
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_section" {
		t.Fatalf("kinds = %v, want one section of prose", kinds)
	}
	raw, _ := json.Marshal(got)
	if !strings.Contains(string(raw), "Then check.") || !strings.Contains(string(raw), "kubectl get pods") {
		t.Fatalf("a line went missing: %s", raw)
	}
}

// A fence that never closes runs to the end, as CommonMark reads it.
func TestSlackRichDocumentUnclosedFence(t *testing.T) {
	got := slackRichDocument("look:\n```\nkubectl get pods")
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_section rich_text_preformatted" {
		t.Fatalf("kinds = %v", kinds)
	}
}

// A wide table or a table holding a link draws as a rich_text bullet list
// rather than a wrapped preformatted block, keeping bold leads and clickable
// links intact and ending the list before following prose.
func TestSlackRichDocumentWideAndLinkedTablesBecomeLists(t *testing.T) {
	md := "Summary:\n" +
		"| Cluster | Severity | Primary Findings | Link |\n" +
		"|---|---|---|---|\n" +
		"| seeded-a | Critical | `cluster-admin` bound to default SA | [seeded-a](https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a) |\n" +
		"| seeded-b | Medium | Default SA token automounted on 3 pods | <https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-b|seeded-b> |\n" +
		"Next step."
	got := slackRichDocument(md)
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_section rich_text_list:bullet: rich_text_section" {
		t.Fatalf("kinds = %v, want section, bullet list, section", kinds)
	}
	raw, _ := json.Marshal(got[1])
	for _, want := range []string{
		`{"style":{"bold":true},"text":"seeded-a","type":"text"}`,
		`{"style":{"code":true},"text":"cluster-admin","type":"text"}`,
		`{"text":"seeded-a","type":"link","url":"https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a"}`,
		`{"text":"seeded-b","type":"link","url":"https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-b"}`,
		`{"text":"Severity: ","type":"text"},{"text":"Critical","type":"text"}`,
		`{"text":"Primary Findings: ","type":"text"}`,
	} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("list lacks %s:\n%s", want, raw)
		}
	}
	if strings.Contains(string(raw), "---") {
		t.Errorf("list should not carry a monospace rule:\n%s", raw)
	}
}

// Lead cells holding code spans with ** or trailing *, star-edged globs, or
// empty leads, and headers carrying markdown delimiters render cleanly as
// structured rich_text elements without leaking raw ** or strikethrough.
func TestSlackRichDocumentWideTableSpecialLeadsAndHeaders(t *testing.T) {
	md := "| Pattern | `~est~` | Finding |\n" +
		"|---|---|---|\n" +
		"| `**/*.yaml` | 2m | " + strings.Repeat("matches every manifest ", 3) + "|\n" +
		"| `kube-*` | 1m | excluded system namespace |\n" +
		"| *.yaml | 0m | star-edged lead |\n" +
		"| | 5m | unnamed lead |"
	got := slackRichDocument(md)
	if kinds := slackRichKinds(got); strings.Join(kinds, " ") != "rich_text_list:bullet:" {
		t.Fatalf("kinds = %v, want single rich_text_list", kinds)
	}
	raw, _ := json.Marshal(got[0])
	s := string(raw)
	for _, want := range []string{
		`{"style":{"bold":true,"code":true},"text":"**/*.yaml","type":"text"}`,
		`{"style":{"bold":true,"code":true},"text":"kube-*","type":"text"}`,
		`{"style":{"bold":true},"text":"*.yaml","type":"text"}`,
		`{"text":"~est~: ","type":"text"}`,
		`{"text":"5m","type":"text"}`,
	} {
		if !strings.Contains(s, want) {
			t.Errorf("list lacks %s:\n%s", want, s)
		}
	}
	if strings.Contains(s, `"strike":true`) {
		t.Errorf("header ~est~ was re-parsed as strikethrough:\n%s", s)
	}
	if strings.Contains(s, `"text":"**"`) {
		t.Errorf("lead cell leaked raw ** markers:\n%s", s)
	}
}

// A long wide table inside a fold chunks cleanly between rows through
// slackRichListChunks without exceeding slackChatFoldChunk.
func TestSlackRichWideTableChunksBetweenRows(t *testing.T) {
	var md strings.Builder
	md.WriteString("| Cluster | Finding |\n|---|---|\n")
	for i := 1; i <= 25; i++ {
		md.WriteString("| cluster-" + strconv.Itoa(i) + " | " + strings.Repeat("pod pending on pool ", 8) + " |\n")
	}
	blocks := slackRichBlocks(md.String(), slackChatFoldChunk)
	if len(blocks) < 2 {
		t.Fatalf("blocks = %d, want the wide table chunked across blocks", len(blocks))
	}
	rows := 0
	for _, b := range blocks {
		if n := slackRichLen(b); n > slackChatFoldChunk {
			t.Errorf("block len %d exceeds %d", n, slackChatFoldChunk)
		}
		for _, el := range b["elements"].([]map[string]any) {
			if el["type"] != "rich_text_list" {
				t.Fatalf("element type = %v, want rich_text_list", el["type"])
			}
			rows += len(el["elements"].([]map[string]any))
		}
	}
	if rows != 25 {
		t.Fatalf("chunked rows = %d, want 25", rows)
	}
}
