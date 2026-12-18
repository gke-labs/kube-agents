package coreagent_test

import (
	"regexp"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// personaRenderedDir is where a profile pod finds a persona's rendered files
// (worker-adapter's coreAgentProfilePersonaDir, the operator's
// coreAgentPersonaPath). The worker's own directory is /scratch, so a
// relative path in the persona's text names a file that isn't there.
const personaRenderedDir = "/var/lib/agent-persona"

var (
	fileRefInlineCode     = regexp.MustCompile("`[^`]*`")
	fileRefMarkdownLink   = regexp.MustCompile(`\]\(\s*<?([^)\s>]+)`)
	fileRefLinkDefinition = regexp.MustCompile(`^\s*\[[^\]]+\]:\s*<?([^\s>]+)`)
	fileRefRenderedPath   = regexp.MustCompile(regexp.QuoteMeta(personaRenderedDir) + `/[A-Za-z0-9_./-]*[A-Za-z0-9_-]`)
	fileRefSkillResource  = regexp.MustCompile(`^(references|assets|scripts)/`)
)

// assertPersonaFileReferencesResolve fails for every file reference in a
// persona's rendered markdown (its instructions and each skill's markdown)
// that a profile worker can't follow: a relative link or link definition; a
// path under the rendered persona that names no file the rendering writes;
// and a skill file named by its path within its own skill, unless it is one
// load_skill_resource serves (references/, assets/ or scripts/) and the line
// names that tool. A script under scripts/ is exempt from that last check: the
// skill runs it with the shell from the skill's base directory, which the
// harness gives when it loads the skill (core-agent-harness's
// skillBaseDirPrefix), rather than reading it, and two of the cluster
// persona's skills write theirs that way (#10414); gke-workload-security names
// its script by its path under personaRenderedDir (#10225).
//
// Each error names the rendered file and its line there, a few lines below
// the source's where the rendering adds a header.
//
// Every core-agent persona this package tests uses it: fleet-audit
// (#8843), cluster (#9029), tse and project-planner. A read_file of a
// path under personaRenderedDir is outside the workspace, which the
// harness allows only because each of them grants the shell (their
// RendersWhole tests hold that grant).
func assertPersonaFileReferencesResolve(t *testing.T, dir string) {
	p := load(t, dir)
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
			prose := fileRefInlineCode.ReplaceAllString(line, "code")
			var targets []string
			for _, m := range fileRefMarkdownLink.FindAllStringSubmatch(prose, -1) {
				targets = append(targets, m[1])
			}
			if m := fileRefLinkDefinition.FindStringSubmatch(prose); m != nil {
				targets = append(targets, m[1])
			}
			for _, target := range targets {
				if strings.HasPrefix(target, "http://") || strings.HasPrefix(target, "https://") || strings.HasPrefix(target, "#") {
					continue
				}
				t.Errorf("rendered %s:%d: relative link %q: the worker's directory isn't the skill's, so name the file for load_skill_resource or by its path under %s", f.Path, i+1, target, personaRenderedDir)
			}
			for _, ref := range fileRefRenderedPath.FindAllString(line, -1) {
				if !rendered[strings.TrimPrefix(ref, personaRenderedDir+"/")] {
					t.Errorf("rendered %s:%d: %s names no file the rendering writes", f.Path, i+1, ref)
				}
			}
			for _, file := range own {
				if strings.HasPrefix(file, "scripts/") {
					continue
				}
				for _, form := range []string{"`" + file + "`", "`./" + file + "`", "`" + file + "#"} {
					if !strings.Contains(line, form) {
						continue
					}
					if !fileRefSkillResource.MatchString(file) || !strings.Contains(line, "load_skill_resource") {
						t.Errorf("rendered %s:%d: `%s` is a path within the skill, which read_file resolves against the worker's directory: name it by its path under %s, or, for a file under references/, assets/ or scripts/, for load_skill_resource on the same line", f.Path, i+1, file, personaRenderedDir)
					}
				}
			}
		}
	}
}

// Every file the cluster persona's rendered text points at resolves where a
// profile worker reads it (#9029), as for the fleet-audit persona (#8843).
func TestTheClusterPersonasFileReferencesResolveOnTheWorker(t *testing.T) {
	assertPersonaFileReferencesResolve(t, clusterPersonaDir)
}
