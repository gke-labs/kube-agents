package coreagent_test

import (
	"regexp"
	"strings"
	"testing"

	"github.com/go-steer/core-agent/v3/pkg/permissions"

	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// bashBlockLines is every command line in a markdown text's ```bash fenced
// blocks: comments and blank lines dropped, a line continued with a
// trailing backslash joined to the next.
func bashBlockLines(text string) []string {
	var lines []string
	in, cont := false, ""
	for _, raw := range strings.Split(text, "\n") {
		trimmed := strings.TrimSpace(raw)
		if strings.HasPrefix(trimmed, "```") {
			in = !in && strings.TrimPrefix(trimmed, "```") == "bash"
			cont = ""
			continue
		}
		if !in || trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		if strings.HasSuffix(trimmed, "\\") {
			cont += strings.TrimSpace(strings.TrimSuffix(trimmed, "\\")) + " "
			continue
		}
		lines = append(lines, cont+trimmed)
		cont = ""
	}
	return lines
}

// innermostSubstitution is a $( ... ) holding no parenthesis of its own.
var innermostSubstitution = regexp.MustCompile(`\$\(([^()]*)\)`)

// commandsIn is a command line and each command substitution inside it,
// innermost first, as the model may run any of them on its own: the gate's
// search check reads only a line's top-level commands.
func commandsIn(line string) []string {
	cmds := []string{}
	for {
		m := innermostSubstitution.FindStringSubmatchIndex(line)
		if m == nil {
			return append(cmds, line)
		}
		cmds = append(cmds, line[m[2]:m[3]])
		line = line[:m[0]] + "x" + line[m[1]:]
	}
}

// A shipped persona's instructions and skills show the model commands to
// run. core-agent's gate, the profile worker's harness, refuses a bash call
// its denylist matches or that is search-shaped (find, grep and the like,
// which it sends to the native glob and grep tools), before any policy
// applies. A command the persona itself shows that the gate refuses costs
// the run a refused call, and a model that doesn't find its own way round
// it works without what the command would have given it. So every command
// line in a shipped persona's bash blocks gets past both checks.
func TestAShippedPersonasCommandsGetPastTheGatesOwnChecks(t *testing.T) {
	for name, dir := range map[string]string{"cluster": clusterPersonaDir, "tse": tsePersonaDir, "fleet-audit": fleetAuditPersonaDir, "project-planner": projectPlannerPersonaDir} {
		t.Run(name, func(t *testing.T) {
			p := load(t, dir)
			texts := map[string]string{"instructions.md": p.Instructions}
			for _, s := range p.Skills {
				for _, f := range s.Files {
					if persona.IsMarkdown(f.Path) {
						texts[s.Name+"/"+f.Path] = string(f.Data)
					}
				}
			}
			for file, text := range texts {
				for _, line := range bashBlockLines(text) {
					for _, line := range commandsIn(line) {
						if denied, reason := permissions.IsBashDenied(line); denied {
							t.Errorf("%s shows %q, which the gate's denylist refuses: %s", file, line, reason)
						}
						if binary, native, hit := permissions.SearchShapedCommand(line); hit {
							t.Errorf("%s shows %q, which the gate's search gate refuses (%s, use the %s tool)", file, line, binary, native)
						}
					}
				}
			}
		})
	}
}

// The extraction the check above reads: a fenced bash block's command lines,
// and nothing outside one.
func TestBashBlockLinesReadsOnlyBashBlocks(t *testing.T) {
	text := "prose `find /`\n```bash\n# a comment\nS=\"$(find / -name x)\"\npython3 \"$S\" a \\\n  --b c\n```\n```text\nfind /\n```\n"
	got := bashBlockLines(text)
	want := []string{`S="$(find / -name x)"`, `python3 "$S" a --b c`}
	if strings.Join(got, "|") != strings.Join(want, "|") {
		t.Fatalf("bashBlockLines = %q, want %q", got, want)
	}
	cmds := commandsIn(`S="$(dirname "$(find / -name x -print -quit)")/p"`)
	if len(cmds) != 3 || cmds[0] != "find / -name x -print -quit" {
		t.Fatalf("commandsIn = %q, want the inner find first", cmds)
	}
	if _, _, hit := permissions.SearchShapedCommand(cmds[0]); !hit {
		t.Fatalf("the search gate doesn't refuse %q", cmds[0])
	}
}
