package gateway

import (
	"strings"
	"testing"
)

// The line-level markdown Slack cannot show is rewritten into what it can: a
// heading into a bold line, a rule dropped, a bullet into "•", and a compact
// plain table into an aligned monospace block (wider or linked tables into
// bullets). Fenced code is left as written.
func TestRewriteSlackBlocks(t *testing.T) {
	for _, tc := range []struct {
		name, in, want string
	}{
		{"heading", "### Pods", "**Pods**"},
		{"heading with a closing run", "## Nodes ##", "**Nodes**"},
		{"heading already bold", "# **Summary**", "**Summary**"},
		{"not a heading", "#hashtag and #2 issues", "#hashtag and #2 issues"},
		{"dash rule", "above\n\n---\nbelow", "above\n\nbelow"},
		{"star rule", "***", ""},
		{"spaced rule", "- - -", ""},
		{"mixed marks are not a rule", "- * -", "• * -"},
		{"bullets", "* one\n- two\n+ three", "• one\n• two\n• three"},
		{"nested bullet keeps its indent", "- top\n  - sub", "• top\n  • sub"},
		{"bold at line start is not a bullet", "**Done** today", "**Done** today"},
		{"numbered list unchanged", "1. first\n2. second", "1. first\n2. second"},
		{"fenced code untouched", "```\n# not a heading\n- not a bullet\n---\n```", "```\n# not a heading\n- not a bullet\n---\n```"},
		{
			"table",
			"| Name | Status |\n|:---|---:|\n| web-7 | **Running** |\n| db | `CrashLoop` |",
			"```\nName  | Status\n------+----------\nweb-7 | Running\ndb    | CrashLoop\n```",
		},
		{
			"table without outer pipes, then prose",
			"pod | ready\n--- | ---\na | 1/1\nafter the table",
			"```\npod | ready\n----+------\na   | 1/1\n```\nafter the table",
		},
		{
			"escaped pipe stays in its cell",
			"| expr |\n|---|\n| a \\| b |",
			"```\nexpr\n-----\na | b\n```",
		},
		{"a line with a pipe and no delimiter row is prose", "use a | b in the shell", "use a | b in the shell"},
		{"a heading glued to a sentence gets its own line", "summarizing its health status.# GKE Cluster Health Report", "summarizing its health status.\n\n**GKE Cluster Health Report**"},
		{"a hash after a word is not a heading", "see issue #2 and C# code", "see issue #2 and C# code"},
		{"inline code keeps its hashes", "run `echo done.# not` now", "run `echo done.# not` now"},
		{"a heading ending on a star stays plain", "### Pods in kube-*", "Pods in kube-*"},
		{"a heading starting on a star stays plain", "## *.yaml files", "*.yaml files"},
		{"a dash run under an ordered item is a rule", "1. restart\n2. check\n---\n## Next", "1. restart\n2. check\n**Next**"},
		{"a dash run under a list continuation is a rule", "- item\n  more detail\n---", "• item\n  more detail"},
		{"a dash run under a blockquote is a rule", "> quoted\n---", "> quoted"},
		{"a tilde fence is code", "~~~yaml\n# comment\n- name: web\nkind: Pod\n---\n~~~", "~~~yaml\n# comment\n- name: web\nkind: Pod\n---\n~~~"},
		{"a setext underline makes the line above a heading", "Summary\n---\nthree pods\nTitle\n===", "**Summary**\nthree pods\n**Title**"},
		{"a setext underline under a bullet is a rule", "- item\n---", "• item"},
		{"a heading holding an unpaired ** stays plain", "## Files matching **/*.yaml", "Files matching **/*.yaml"},
		{"a heading holding dunder names keeps them", "## __init__ vs __main__", "**__init__ vs __main__**"},
		{"a heading with a pipe above a delimiter row is not a table header", "## Pods | Nodes\n|---|---|\n| a | b |", "**Pods | Nodes**\n|---|---|\n| a | b |"},
		{"a glued heading is repaired beside an inline code span", "Ran `ls`.# Report", "Ran `ls`.\n\n**Report**"},
		{"a dot-hash inside a link's label is the label's", "see <https://x.example|v1.# Notes> and [v2.# Notes](https://y.example/p) now.# Report", "see <https://x.example|v1.# Notes> and [v2.# Notes](https://y.example/p) now.\n\n**Report**"},
		{"two marks are not a rule", "sig\n\n--\n**\n__", "sig\n\n--\n**\n__"},
		{"a spaced pair of dashes is a bullet, not a rule", "- -", "• -"},
		{"a heading sheds inline bold before it is bolded whole", "## Status: **Critical**", "**Status: Critical**"},
		{"a heading sheds a leading bold pair", "### **Critical:** 3 pods down", "**Critical: 3 pods down**"},
		{"a cell keeps a star that is not half of a pair", "| arg | glob |\n|---|---|\n| **kwargs | **/*.yaml |", "```\narg      | glob\n---------+----------\n**kwargs | **/*.yaml\n```"},
		{"a cell sheds a closed bold pair", "| state |\n|---|\n| **Running** |", "```\nstate\n-------\nRunning\n```"},
		{"a heading keeps underscores and stars that are not a wrap", "## Editing __init__.py", "**Editing __init__.py**"},
		{"a heading keeps a code span as written", "## The `**kwargs` parameter", "**The `**kwargs` parameter**"},
		{"a trailing hash joined to a word stays", "## Using C#", "**Using C#**"},
		{"a cell keeps its code span's content", "| file | arg |\n|---|---|\n| `__init__.py` | `**kwargs` |", "```\nfile        | arg\n------------+---------\n__init__.py | **kwargs\n```"},
		{"a cell's link turns the table into bullets so the link stays clickable", "| pr |\n|---|\n| [#123](https://github.com/x/y/pull/123) |", "• [#123](https://github.com/x/y/pull/123)"},
		{"a cell's <url|text> link is one cell and keeps the link live", "| pr | state |\n|---|---|\n| <https://github.com/x/y/pull/1|#1> | open |", "• **<https://github.com/x/y/pull/1|#1>** · open"},
		{"a link inside inline code does not switch a compact table to bullets", "| syntax |\n|---|\n| `[a](https://x.example)` |", "```\nsyntax\n----------------------\n[a](https://x.example)\n```"},
		{"a link whose label holds inline code still switches to bullets", "| cluster | link |\n|---|---|\n| a | [`a`](https://x.example) |", "• **a** · [`a`](https://x.example)"},
		{"a host-misnaming link does not switch a compact table to bullets", "| url |\n|---|\n| [https://good.example](https://evil.example) |", "```\nurl\n-------------------------------------------\nhttps://good.example (https://evil.example)\n```"},
		{"a host-misnaming <url|text> link does not switch a compact table to bullets", "| url |\n|---|\n| <https://evil.example|https://good.example> |", "```\nurl\n-------------------------------------------\nhttps://good.example (https://evil.example)\n```"},
		{"a URL rejected by SafeURL does not switch a compact table to bullets", "| Link |\n|---|\n| [doc](https://user@host.example) |", "```\nLink\n-------------------------------\ndoc (https://user@host.example)\n```"},
		{"a lead ending in *<char> is left plain on mrkdwn rather than leaking **", "| Cluster | Link |\n|---|---|\n| cluster-a (*) | [logs](https://example.com) |", "• cluster-a (*) · [logs](https://example.com)"},
		{"a lead link whose URL contains ** keeps its destination intact", "| Query | State |\n|---|---|\n| [search](https://github.com/org/repo/search?q=**foo**) | open |", "• [search](https://github.com/org/repo/search?q=**foo**) · open"},
		{"a compact table with a link only in its header stays monospace so the header link is kept", "| Cluster | [Runbook](https://docs.example/rb) |\n|---|---|\n| prod-a | healthy |", "```\nCluster | Runbook (https://docs.example/rb)\n--------+----------------------------------\nprod-a  | healthy\n```"},
		{
			"a wide table handles already-bold, star-edged, code-span and empty lead cells",
			"| Pattern | Finding |\n|---|---|\n| **prod-a** | " + strings.Repeat("x", 55) + " |\n| *.yaml | matches all manifests |\n| `**/*.yaml` | matches nested manifests |\n| | unnamed finding |",
			"• **prod-a** · " + strings.Repeat("x", 55) + "\n• *.yaml · matches all manifests\n• **`**/*.yaml`** · matches nested manifests\n• unnamed finding",
		},
		{
			"a ragged row in a two-column wide table does not label column 1",
			"| Cluster | Finding |\n|---|---|\n| prod-a | healthy |\n| prod-b | crash | " + strings.Repeat("x", 50) + " |",
			"• **prod-a** · healthy\n• **prod-b** · crash · " + strings.Repeat("x", 50),
		},
		{
			"a three-column header with inline code keeps its code span on the mrkdwn path",
			"| Cluster | `**kwargs` | Finding |\n|---|---|---|\n| prod-a | set | " + strings.Repeat("x", 45) + " **bold** |",
			"• **prod-a** · `**kwargs`: set · Finding: " + strings.Repeat("x", 45) + " **bold**",
		},
		{
			"a wide two-column table becomes bullets",
			"| Cluster | Finding |\n|---|---|\n| seeded-a | 3 failing workloads: inference-server is Pending and payments-api is CrashLoopBackOff. |\n| seeded-b | kube-dns is stuck Pending due to insufficient CPU/memory on the default pool. |",
			"• **seeded-a** · 3 failing workloads: inference-server is Pending and payments-api is CrashLoopBackOff.\n• **seeded-b** · kube-dns is stuck Pending due to insufficient CPU/memory on the default pool.",
		},
		{
			"a wide multi-column table labels columns after the lead and skips empty cells",
			"| Cluster | Severity | Primary Findings | Link |\n|---|---|---|---|\n| seeded-a | Critical | Privilege escalation via cluster-admin | [seeded-a](https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a) |\n| seeded-b | | Healthy | |",
			"• **seeded-a** · Severity: Critical · Primary Findings: Privilege escalation via cluster-admin · Link: [seeded-a](https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a)\n• **seeded-b** · Primary Findings: Healthy",
		},
		{
			"a header-only wide table emits its headers rather than a wrapped rule",
			"| " + strings.Repeat("a", 35) + " | " + strings.Repeat("b", 35) + " |\n|---|---|",
			"• " + strings.Repeat("a", 35) + " · " + strings.Repeat("b", 35),
		},
		{
			"a table at the width cap stays monospace",
			"| a | " + strings.Repeat("b", slackTableWidthMax-4) + " |\n|---|---|\n| 1 | 2 |",
			"```\na | " + strings.Repeat("b", slackTableWidthMax-4) + "\n--+-" + strings.Repeat("-", slackTableWidthMax-4) + "\n1 | 2\n```",
		},
		{
			"a table one rune past the width cap becomes bullets",
			"| a | " + strings.Repeat("b", slackTableWidthMax-3) + " |\n|---|---|\n| 1 | 2 |",
			"• **1** · 2",
		},
		{"a delimiter row needs as many cells as the header", "| a | b |\n|---|\n| 1 | 2 |", "| a | b |\n|---|\n| 1 | 2 |"},
		{"a prose pipe over a dash underline is a heading, not a table", "Status: ready | 3 pods\n---\nNext section", "**Status: ready | 3 pods**\nNext section"},
		{"a fence opened mid-line is code", "Here:```\n# comment\n- item\n---\n```", "Here:```\n# comment\n- item\n---\n```"},
		{"an inline triple-backtick span does not open a fence", "```inline``` first\n# real heading\n```\n# shell comment\n```", "```inline``` first\n**real heading**\n```\n# shell comment\n```"},
		{"a shell prompt is not a glued heading", "root@node:# systemctl restart kubelet", "root@node:# systemctl restart kubelet"},
		{"a URL fragment is not a glued heading", "See https://example.com/faq?# x", "See https://example.com/faq?# x"},
		{"CRLF lines are rewritten", "a\r\n\r\n---\r\n| a | b |\r\n|---|---|\r\n| 1 | 2 |", "a\n\n```\na | b\n--+--\n1 | 2\n```"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := rewriteSlackBlocks(tc.in); got != tc.want {
				t.Errorf("rewriteSlackBlocks(%q) =\n%s\nwant\n%s", tc.in, got, tc.want)
			}
		})
	}
}

// Through toMrkdwn: the heading ends as Slack bold, the table as a code block
// whose cells are escaped like everything else (Slack decodes them back), and
// the report vamp-49's run showed raw renders.
func TestToMrkdwnRendersAMarkdownReport(t *testing.T) {
	in := "# GKE Cluster Health Report\n\n---\n\n## Nodes\n\n* 3 nodes, all **Ready**\n\n| Node | CPU |\n|:---|---:|\n| a<b | 12% |"
	got := toMrkdwn(in)
	for _, want := range []string{"*GKE Cluster Health Report*", "*Nodes*", "• 3 nodes, all *Ready*", "```\nNode | CPU\n-----+----\na&lt;b  | 12%\n```"} {
		if !strings.Contains(got, want) {
			t.Errorf("toMrkdwn output lacks %q:\n%s", want, got)
		}
	}
	for _, raw := range []string{"# ", "\n---\n", "|:---|", "* 3"} {
		if strings.Contains(got, raw) {
			t.Errorf("toMrkdwn output still carries raw %q:\n%s", raw, got)
		}
	}
}

// Through toMrkdwn, a wide table or a table with links becomes bullets whose
// links convert to clickable <url|text> and whose mentions are escaped.
func TestToMrkdwnWideTableKeepsClickableLinksAndEscapesMentions(t *testing.T) {
	in := "| Cluster | Severity | Primary Findings | Link |\n" +
		"|---|---|---|---|\n" +
		"| seeded-a | Critical | Privilege escalation <!channel> | [seeded-a](https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a) |"
	got := toMrkdwn(in)
	if strings.Contains(got, "```") {
		t.Fatalf("wide table should not render as a code block:\n%s", got)
	}
	for _, want := range []string{
		"• *seeded-a* · Severity: Critical · Primary Findings: Privilege escalation &lt;!channel&gt; · Link: <https://console.cloud.google.com/kubernetes/clusters/details/us-central1/seeded-a|seeded-a>",
	} {
		if got != want {
			t.Errorf("toMrkdwn =\n%s\nwant\n%s", got, want)
		}
	}
}
