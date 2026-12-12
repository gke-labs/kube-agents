package coreagent_test

import (
	"bytes"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// The fleet-audit persona (#5623, fleetAuditPersonaDir): the parent of the install's fleet-wide
// audits. Its report scripts are in the worker image (/opt/kube-agents/scripts/fleet-audit,
// a2a/Dockerfile.worker), copied from their sources at build time, so the
// persona carries only text.

// fleetAuditVendored maps each vendored file of the persona's fleet-audit
// skill to the source it copies: its source with only
// fleetAuditReferenceEdits applied.
var fleetAuditVendored = map[string]string{
	"references/findings-document.md": "../../../../agents/platform/skills/fleet-audit/references/findings-document.md",
}

// fleetAuditReferenceEdits is every way a vendored reference may differ from
// its source, as {old, new, occurrences in the source}: the platform agent's
// path to its own skill, and links to references the persona doesn't carry.
var fleetAuditReferenceEdits = map[string][]tseSkillEdit{
	"references/findings-document.md": {
		{"(`/opt/data/profiles/platform/skills/fleet-audit/SKILL.md`)", "(`/var/lib/agent-persona/skills/fleet-audit/SKILL.md`)", 1},
		{"collector stream ([finish.md](finish.md#step-3--finish))", "collector stream (one that takes a collector manifest)", 1},
		{"(see [The clean run](clean-run.md#the-clean-run))", "(the platform skill's clean-run reference)", 1},
		{"see the answers list under [Remediation pull requests](remediation.md#remediation-pull-requests).", "see the platform skill's remediation reference.", 1},
	},
}

// The persona loads and renders for core-agent, with its
// one skill, no MCP server, and one optional parameter, dry_run, a name the
// gateway accepts (lib.TaskParameterNameRE): it runs fleet-wide, so a task
// names no target.
func TestTheFleetAuditPersonaRendersWhole(t *testing.T) {
	p := load(t, fleetAuditPersonaDir)
	grantsExactly(t, renderShipped(t, p), persona.ToolReadFile, persona.ToolShell)
	var skills []string
	for _, s := range p.Skills {
		skills = append(skills, s.Name)
	}
	if want := []string{"fleet-audit"}; !slices.Equal(skills, want) {
		t.Errorf("skills = %v, want %v", skills, want)
	}
	if len(p.Manifest.Parameters) != 1 || p.Manifest.Parameters[0].Name != "dry_run" || p.Manifest.Parameters[0].Required {
		t.Errorf("parameters = %+v, want dry_run alone, not required", p.Manifest.Parameters)
	}
	for _, prm := range p.Manifest.Parameters {
		if !lib.TaskParameterNameRE.MatchString(prm.Name) {
			t.Errorf("parameter %q isn't a name the gateway accepts", prm.Name)
		}
	}
	if len(p.MCP.Servers) != 0 {
		t.Errorf("MCP servers = %v, want none", p.MCP.Servers)
	}
}

// No persona text points at the platform agent's home, its board or its
// Hermes settings, none of which a profile worker has.
func TestTheFleetAuditPersonaNamesNoBoardOrPlatformHome(t *testing.T) {
	p := load(t, fleetAuditPersonaDir)
	texts := map[string]string{persona.InstructionsFile: p.Instructions}
	for _, s := range p.Skills {
		for _, f := range s.Files {
			if persona.IsMarkdown(f.Path) {
				texts[path.Join(persona.SkillsDir, s.Name, f.Path)] = string(f.Data)
			}
		}
	}
	for name, text := range texts {
		for _, banned := range []string{"get-credentials", "kanban_", "/opt/data", "skill_view", "$HERMES_", "SETTINGS.md", "mcp-", "USER.md", "cluster_preflight"} {
			if strings.Contains(text, banned) {
				t.Errorf("%s still says %q", name, banned)
			}
		}
	}
}

// Every vendored file is its source with only its listed edits. A change to the platform agent's copy reaches the
// persona or fails here.
func TestTheFleetAuditPersonaVendoredFilesMatchTheirSources(t *testing.T) {
	skill := path.Join(fleetAuditPersonaDir, persona.SkillsDir, "fleet-audit")
	for rel, srcPath := range fleetAuditVendored {
		src, err := os.ReadFile(srcPath)
		if err != nil {
			t.Fatal(err)
		}
		dst, err := os.ReadFile(path.Join(skill, rel))
		if err != nil {
			t.Errorf("%s: %v (copy %s there)", rel, err, srcPath)
			continue
		}
		want := string(src)
		for _, ed := range fleetAuditReferenceEdits[rel] {
			if c := strings.Count(want, ed.old); c != ed.n {
				t.Errorf("%s: the edit of %q expects %d occurrences in the source, found %d", rel, ed.old, ed.n, c)
			}
			want = strings.ReplaceAll(want, ed.old, ed.new)
		}
		if !bytes.Equal([]byte(want), dst) {
			t.Errorf("%s differs from %s beyond its listed edits; copy the source over it", rel, srcPath)
		}
	}
}

// The skill carries nothing but its own SKILL.md and the vendored files, so
// nothing in it is unpinned.
func TestTheFleetAuditPersonaSkillHoldsOnlyPinnedFiles(t *testing.T) {
	root := path.Join(fleetAuditPersonaDir, persona.SkillsDir, "fleet-audit")
	err := filepath.WalkDir(root, func(full string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, err := filepath.Rel(root, full)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if _, ok := fleetAuditVendored[rel]; !ok && rel != persona.SkillFile {
			t.Errorf("skills/fleet-audit/%s is neither the skill's SKILL.md nor a vendored file in fleetAuditVendored", rel)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

// fleetAuditRenderedDir is where a profile pod finds the persona's rendered
// files (worker-adapter's coreAgentProfilePersonaDir, the operator's
// coreAgentPersonaPath). The worker's own directory is /scratch, so a
// relative path in the persona's text names a file that isn't there. A
// read_file of a path under it is outside the workspace, which the harness
// allows only because the persona grants the shell
// (TestTheFleetAuditPersonaRendersWhole holds that grant).
const fleetAuditRenderedDir = "/var/lib/agent-persona"

var (
	inlineCodeRE        = regexp.MustCompile("`[^`]*`")
	markdownLinkRE      = regexp.MustCompile(`\]\(\s*<?([^)\s>]+)`)
	linkDefinitionRE    = regexp.MustCompile(`^\s*\[[^\]]+\]:\s*<?([^\s>]+)`)
	renderedPersonaPath = regexp.MustCompile(regexp.QuoteMeta(fleetAuditRenderedDir) + `/[A-Za-z0-9_./-]*[A-Za-z0-9_-]`)
	skillResourcePrefix = regexp.MustCompile(`^(references|assets|scripts)/`)
)

// Every file the persona's rendered text points at resolves where a profile
// worker reads it (#8843): a parent whose first read failed on a relative
// link left its prompt's steps and never delegated. So, in the instructions
// and every skill's markdown: no relative link or link definition; a path
// under the rendered persona names a file the rendering writes; and a skill
// file named by its path within the skill is one load_skill_resource serves
// (references/, assets/ or scripts/), named for that tool on the same line.
func TestTheFleetAuditPersonasFileReferencesResolveOnTheWorker(t *testing.T) {
	p := load(t, fleetAuditPersonaDir)
	out := renderShipped(t, p)
	rendered := map[string]bool{}
	for _, f := range out.Files {
		rendered[f.Path] = true
	}
	skillFiles := map[string][]string{}
	for _, s := range p.Skills {
		for _, f := range s.Files {
			skillFiles[s.Name] = append(skillFiles[s.Name], f.Path)
		}
	}
	for _, f := range out.Files {
		if !persona.IsMarkdown(f.Path) {
			continue
		}
		var own []string
		if rest, ok := strings.CutPrefix(f.Path, persona.SkillsDir+"/"); ok {
			own = skillFiles[strings.SplitN(rest, "/", 2)[0]]
		}
		for i, line := range strings.Split(string(f.Data), "\n") {
			// A code span becomes a placeholder, not nothing, so a backticked
			// link label ([`reporting.md`]: ...) keeps the label a definition needs.
			prose := inlineCodeRE.ReplaceAllString(line, "code")
			var targets []string
			for _, m := range markdownLinkRE.FindAllStringSubmatch(prose, -1) {
				targets = append(targets, m[1])
			}
			if m := linkDefinitionRE.FindStringSubmatch(prose); m != nil {
				targets = append(targets, m[1])
			}
			for _, target := range targets {
				if strings.HasPrefix(target, "http://") || strings.HasPrefix(target, "https://") || strings.HasPrefix(target, "#") {
					continue
				}
				t.Errorf("%s:%d: relative link %q: the worker's directory isn't the skill's, so name the file for load_skill_resource or by its path under %s", f.Path, i+1, target, fleetAuditRenderedDir)
			}
			for _, ref := range renderedPersonaPath.FindAllString(line, -1) {
				if !rendered[strings.TrimPrefix(ref, fleetAuditRenderedDir+"/")] {
					t.Errorf("%s:%d: %s names no file the rendering writes", f.Path, i+1, ref)
				}
			}
			for _, file := range own {
				for _, form := range []string{"`" + file + "`", "`./" + file + "`", "`" + file + "#"} {
					if !strings.Contains(line, form) {
						continue
					}
					if !skillResourcePrefix.MatchString(file) || !strings.Contains(line, "load_skill_resource") {
						t.Errorf("%s:%d: `%s` is a path within the skill, which read_file resolves against the worker's directory: name it by its path under %s, or, for a file under references/, assets/ or scripts/, for load_skill_resource on the same line", f.Path, i+1, file, fleetAuditRenderedDir)
					}
				}
			}
		}
	}
}

// The parent delegates before it reads (#8843, #7966): a parent that opened
// the findings reference or read files first explored for minutes and never
// delegated, with no failed read before it. So the instructions put the step
// right before the delegate step, and the skill says its reference is for
// after the results are in.
func TestTheFleetAuditPersonaDelegatesBeforeItReads(t *testing.T) {
	instructions, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "instructions.md"))
	if err != nil {
		t.Fatal(err)
	}
	// The numbered steps, by their opening words: the delegate-first step is
	// the one right before the step that sends the batch.
	var steps []string
	for _, line := range strings.Split(string(instructions), "\n") {
		if m := regexp.MustCompile(`^\d+\. (.*)$`).FindStringSubmatch(line); m != nil {
			steps = append(steps, m[1])
		}
	}
	at := -1
	for i, step := range steps {
		if strings.HasPrefix(step, "Delegate before you read.") {
			at = i
		}
	}
	if at < 0 || at+1 >= len(steps) || !strings.HasPrefix(steps[at+1], "Delegate one `cluster` task") {
		t.Fatalf("the instructions don't put \"Delegate before you read\" as the step right before the delegate step: %q", steps)
	}
	step := steps[at]
	// It keeps the skill's own body open (start's command is in SKILL.md),
	// holds the ban until the last batch, and lets an empty scope finish.
	for _, part := range []string{"Load the `fleet-audit` skill and run its `start`", "these instructions or your task's request", "until every batch's results are in", "With no cluster in scope there is nothing to wait for"} {
		if !strings.Contains(step, part) {
			t.Errorf("the delegate-first step doesn't say %q", part)
		}
	}
	skill, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "skills", "fleet-audit", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(skill), "once every child's result is in: delegating needs nothing in it, so don't open it before you delegate.") {
		t.Errorf("the skill doesn't say its findings reference is for after the children's results")
	}
}

// The parent writes its findings document in pieces (#9058): a command's text
// reaches the worker only whole, and the obtainability-audit canary's parent
// (#9462's row, held twin #9466), which wrote its document in one command,
// went silent past the gateway proxy's idle bound on every run and stored
// nothing. The persona has only a shell to
// write with, so the skill caps each shell command, bans the whole document in
// one (scope entries included, since each carries every check's command),
// names the two ways to write it, and the instructions repeat the cap.
func TestTheFleetAuditPersonaWritesItsDocumentInPieces(t *testing.T) {
	skill, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "skills", "fleet-audit", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{
		"keep every shell command under about 12,000 characters",
		"or a block of findings in one command",
		"write no report text in your reply",
		"a cluster's whole `scope` entry with its `checks_run`",
		"a short Python script that reads the manifest and writes `findings.json`",
		"as when your children reported in prose",
		"one short command per cluster adds its `scope` entry",
		"one short command per finding adds that finding",
		"Run `finish` before you reply. Your reply stores nothing",
	} {
		if !strings.Contains(string(skill), part) {
			t.Errorf("the skill doesn't say %q", part)
		}
	}
	instructions, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "instructions.md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(instructions), "in pieces of under about 12,000 characters per shell command, never the whole document in one command") {
		t.Errorf("the instructions' Finishing doesn't repeat the per-command cap")
	}
	if !strings.Contains(string(instructions), "Run `finish` before you reply: the reply stores nothing") {
		t.Errorf("the instructions' Finishing doesn't say to finish before replying")
	}
}
