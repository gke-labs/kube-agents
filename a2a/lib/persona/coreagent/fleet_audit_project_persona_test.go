package coreagent_test

import (
	"bytes"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// The fleet-audit-project persona (#6667, fleetAuditProjectPersonaDir): a
// built-in schedule's run of one project's audit. Its credential reaches the
// task's project alone, read-only; it runs no child (profile-reads-with-no-cluster.md
// row 10). Its report scripts and collectors are in the worker image, so the
// persona carries only text.

// fleetAuditProjectVendored maps each vendored file of the persona's skill to
// the source it copies, with only fleetAuditProjectReferenceEdits applied.
var fleetAuditProjectVendored = map[string]string{
	"references/findings-document.md": "../../../../agents/platform/skills/fleet-audit/references/findings-document.md",
}

// fleetAuditProjectReferenceEdits is every way a vendored reference may
// differ from its source: the platform agent's path to its own skill (this
// persona's skill name), and links to references the persona doesn't carry,
// as the fleet-audit persona's copy rewrites them.
var fleetAuditProjectReferenceEdits = map[string][]tseSkillEdit{
	"references/findings-document.md": {
		{"Part of the `fleet-audit` skill (`/opt/data/profiles/platform/skills/fleet-audit/SKILL.md`)", "Part of the `fleet-audit-project` skill (`/var/lib/agent-persona/skills/fleet-audit-project/SKILL.md`)", 1},
		{"collector stream ([finish.md](finish.md#step-3--finish))", "collector stream (one that takes a collector manifest)", 1},
		{"(see [The clean run](clean-run.md#the-clean-run))", "(the platform skill's clean-run reference)", 1},
		{"see the answers list under [Remediation pull requests](remediation.md#remediation-pull-requests).", "see the platform skill's remediation reference.", 1},
	},
}

// The persona loads and renders for core-agent with read_file and shell, its
// one skill, no MCP server, and two parameters: project, required (the
// project-shaped card row 4 gives a project target), and dry_run. It
// declares neither location nor cluster, or it would take no project target.
func TestTheFleetAuditProjectPersonaRendersWhole(t *testing.T) {
	p := load(t, fleetAuditProjectPersonaDir)
	grantsExactly(t, renderShipped(t, p), persona.ToolReadFile, persona.ToolShell)
	var skills []string
	for _, s := range p.Skills {
		skills = append(skills, s.Name)
	}
	if want := []string{"fleet-audit-project"}; !slices.Equal(skills, want) {
		t.Errorf("skills = %v, want %v", skills, want)
	}
	params := map[string]bool{}
	for _, prm := range p.Manifest.Parameters {
		params[prm.Name] = prm.Required
		if !lib.TaskParameterNameRE.MatchString(prm.Name) {
			t.Errorf("parameter %q isn't a name the gateway accepts", prm.Name)
		}
	}
	dryRunRequired, hasDryRun := params["dry_run"]
	if len(params) != 2 || !params["project"] || !hasDryRun || dryRunRequired {
		t.Errorf("parameters = %+v, want project (required) and dry_run (optional) alone", p.Manifest.Parameters)
	}
	if len(p.MCP.Servers) != 0 {
		t.Errorf("MCP servers = %v, want none", p.MCP.Servers)
	}
}

// No persona text points at the platform agent's home, its board, a cluster
// credential, or delegation, none of which a project task has.
func TestTheFleetAuditProjectPersonaNamesNoBoardClusterOrDelegation(t *testing.T) {
	p := load(t, fleetAuditProjectPersonaDir)
	texts := map[string]string{persona.InstructionsFile: p.Instructions}
	for _, s := range p.Skills {
		for _, f := range s.Files {
			if persona.IsMarkdown(f.Path) && f.Path == persona.SkillFile {
				texts[path.Join(persona.SkillsDir, s.Name, f.Path)] = string(f.Data)
			}
		}
	}
	for name, text := range texts {
		for _, banned := range []string{"get-credentials", "kanban_", "/opt/data", "skill_view", "$HERMES_", "SETTINGS.md", "mcp-", "USER.md", "cluster_preflight", "kubectl", "Delegate ", "delegate call"} {
			if strings.Contains(text, banned) {
				t.Errorf("%s still says %q", name, banned)
			}
		}
	}
}

// The instructions keep the rules the profile also enforces: read-only, one
// project, no delegation, dry_run store-only, no hand-written issue or pull
// request.
func TestTheFleetAuditProjectPersonaKeepsItsRules(t *testing.T) {
	p := load(t, fleetAuditProjectPersonaDir)
	for _, rule := range []string{
		"**Read-only, one project.**",
		"You have no delegate tool, and you start no other task.",
		"`--store-only`",
		"don't run `remediate`",
		"**No issue or pull request by hand.**",
		"Never fill a gap with a guess.",
		"printenv PROFILE_TASK_PROJECT",
	} {
		if !strings.Contains(p.Instructions, rule) {
			t.Errorf("instructions.md no longer says %q", rule)
		}
	}
}

// Every vendored file is its source with only its listed edits.
func TestTheFleetAuditProjectPersonaVendoredFilesMatchTheirSources(t *testing.T) {
	skill := path.Join(fleetAuditProjectPersonaDir, persona.SkillsDir, "fleet-audit-project")
	for rel, srcPath := range fleetAuditProjectVendored {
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
		for _, ed := range fleetAuditProjectReferenceEdits[rel] {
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

// The skill carries nothing but its own SKILL.md and the vendored files.
func TestTheFleetAuditProjectPersonaSkillHoldsOnlyPinnedFiles(t *testing.T) {
	root := path.Join(fleetAuditProjectPersonaDir, persona.SkillsDir, "fleet-audit-project")
	err := filepath.WalkDir(root, func(full string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, err := filepath.Rel(root, full)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if _, ok := fleetAuditProjectVendored[rel]; !ok && rel != persona.SkillFile {
			t.Errorf("skills/fleet-audit-project/%s is neither the skill's SKILL.md nor a vendored file", rel)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

// Every file the persona's rendered text points at resolves where a profile
// worker reads it.
func TestTheFleetAuditProjectPersonasFileReferencesResolveOnTheWorker(t *testing.T) {
	assertPersonaFileReferencesResolve(t, fleetAuditProjectPersonaDir)
}
