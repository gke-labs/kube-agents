package main

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	personafmt "github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/coreagent"
	"google.golang.org/adk/v2/tool/skilltoolset"
	"google.golang.org/adk/v2/tool/skilltoolset/skill"
)

// The tree ships with a content manifest that covers exactly what was
// written: the persona file and every skill, checked the way the worker
// checks it at start.
func TestShippedTreeVerifiesAgainstItsManifest(t *testing.T) {
	out := buildShipped(t)
	integrity, files, err := personafmt.CheckTree(out, coreagent.Covers)
	if err != nil {
		t.Fatal(err)
	}
	if integrity != personafmt.IntegrityVerified || files != 1+len(sessionSkills) {
		t.Errorf("CheckTree = %v over %d files, want verified over %d", integrity, files, 1+len(sessionSkills))
	}
}

// The tool's file names and the worker's scope agree: a file written
// outside what coreagent.Covers selects would never be checked.
func TestShippedTreeIsInsideTheCheckedScope(t *testing.T) {
	out := buildShipped(t)
	err := filepath.WalkDir(out, func(p string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, _ := filepath.Rel(out, p)
		rel = filepath.ToSlash(rel)
		if rel != personafmt.IntegrityManifestFile && !coreagent.Covers(rel) {
			t.Errorf("%s is shipped but outside the checked scope", rel)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

// A shipped skill changed after the build is caught, and a file beside the
// tree outside a rendering's names is not part of the check.
func TestShippedTreeCatchesAChangedSkillNotAStrayFile(t *testing.T) {
	out := buildShipped(t)
	if err := os.MkdirAll(filepath.Join(out, "projects"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(out, "projects", "state.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(out, ".credentials.json"), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := personafmt.CheckTree(out, coreagent.Covers); err != nil {
		t.Fatalf("a stray file beside the tree failed the check: %v", err)
	}
	skill := filepath.Join(out, skillsDir, sessionSkills[0], skillFile)
	if err := os.Chmod(skill, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(skill, []byte("changed\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, _, err := personafmt.CheckTree(out, coreagent.Covers)
	var inv *personafmt.InvalidError
	if !errors.As(err, &inv) || !strings.Contains(err.Error(), sessionSkills[0]+"/"+skillFile) {
		t.Errorf("CheckTree = %v, want the changed skill named", err)
	}
}

// The core-agent layout holds the persona and skills, with core-agent's tool
// names, under the file names a core-agent rendering has. Once its write bits
// are cleared, as the worker image does, it passes the harness's
// required-persona check and reads as every session skill.
func TestTheCoreAgentTreeIsARenderingTheHarnessAccepts(t *testing.T) {
	out := filepath.Join(t.TempDir(), "core-agent-session")
	if err := buildLayout(repoSkillsDir, repoPersona, out, coreAgentLayout); err != nil {
		t.Fatal(err)
	}
	sealTree(t, out)
	if err := coreagent.VerifyRendering(out, -1); err != nil {
		t.Fatal(err)
	}
	snap, err := coreagent.Snapshot(out)
	if err != nil {
		t.Fatal(err)
	}
	entries, err := fs.ReadDir(snap.Skills, ".")
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != len(sessionSkills) {
		t.Errorf("snapshot has %d skills, want %d", len(entries), len(sessionSkills))
	}
	if snap.Instructions == "" {
		t.Error("the snapshot has no instructions")
	}
	// What the harness does with the skills at each turn: its loader lists
	// every skill's frontmatter and builds the skill toolset, and refuses a
	// name outside core-agent's rule, so a skill that would fail every
	// core-agent session turn fails here instead.
	for _, name := range sessionSkills {
		if !coreagent.ValidSkillName(name) {
			t.Errorf("%s is not a skill name core-agent takes", name)
		}
	}
	src := skill.NewFileSystemSource(snap.Skills)
	listed, err := src.ListFrontmatters(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(listed) != len(sessionSkills) {
		t.Errorf("the skill loader lists %d skills, want %d", len(listed), len(sessionSkills))
	}
	if _, err := skilltoolset.New(context.Background(), skilltoolset.Config{Source: src}); err != nil {
		t.Errorf("the skill toolset refuses the session skills: %v", err)
	}
}

// sealTree clears every write bit under root, as the worker image's
// `chmod -R a-w` does, and restores them for cleanup.
func sealTree(t *testing.T, root string) {
	t.Helper()
	var dirs []string
	err := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			dirs = append(dirs, p)
			return nil
		}
		return os.Chmod(p, 0o444)
	})
	if err != nil {
		t.Fatal(err)
	}
	for i := len(dirs) - 1; i >= 0; i-- {
		if err := os.Chmod(dirs[i], 0o555); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		for _, d := range dirs {
			_ = os.Chmod(d, 0o755)
		}
	})
}

// The tree carries exactly the sessionSkills, by name: no skill beyond them
// and none of them missing.
func TestTheCoreAgentTreeShipsTheSessionSkills(t *testing.T) {
	entries, err := os.ReadDir(filepath.Join(buildShipped(t), coreagent.SkillsDir))
	if err != nil {
		t.Fatal(err)
	}
	var core []string
	for _, e := range entries {
		core = append(core, e.Name())
	}
	want := slices.Sorted(slices.Values(sessionSkills))
	if !slices.Equal(core, want) {
		t.Errorf("skills shipped %v, want the sessionSkills %v", core, sessionSkills)
	}
}

// claudeOnlyToolNames are Claude Code's tool names as the session text could
// refer to them; none may reach the core-agent tree, whose tools are named
// otherwise (the skills come through load_skill, the shell is the harness's).
var claudeOnlyToolNames = regexp.MustCompile(`\b(Skill|Bash|BashOutput|KillShell|Read|Glob|Grep|LS|Task|Agent|TodoWrite|WebFetch|WebSearch|Edit|MultiEdit|Write|NotebookEdit|NotebookRead)` + "`?" + `\s+tool(s|set)?\b|\bBash\b|\b(Skill|Read|Write|Edit|WebFetch|Glob|Grep)\(`)

// The core-agent tree names core-agent's tools, and its persona tells the
// model to load a skill with load_skill.
func TestTheCoreAgentTreeCarriesNoClaudeToolNames(t *testing.T) {
	coreAgent := filepath.Join(t.TempDir(), "core-agent-session")
	if err := buildLayout(repoSkillsDir, repoPersona, coreAgent, coreAgentLayout); err != nil {
		t.Fatal(err)
	}
	err := filepath.WalkDir(coreAgent, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		body, err := os.ReadFile(p) // #nosec G304 -- a test's own temp tree
		if err != nil {
			return err
		}
		if m := claudeOnlyToolNames.Find(body); m != nil {
			t.Errorf("%s names a Claude Code tool: %q", strings.TrimPrefix(p, coreAgent+"/"), m)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	instructions, err := os.ReadFile(filepath.Join(coreAgent, coreagent.InstructionsFile)) // #nosec G304 -- a test's own temp tree
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(instructions), "with `load_skill`") {
		t.Error("the core-agent persona doesn't name load_skill for loading a skill")
	}
}

// The rewrite matches across the source's hard line wraps.
func TestTheCoreAgentRewriteSurvivesALineWrap(t *testing.T) {
	got := string(coreAgentLayout.rename([]byte("load it with the\nSkill tool and follow it")))
	if got != "load it with `load_skill` and follow it" {
		t.Errorf("rewrite across a wrap gave %q", got)
	}
	// The pattern ends at a word: a longer word is left whole rather than
	// rewritten into "`load_skill`s" or "`load_skill`set". The tree check
	// (claudeOnlyToolNames) flags it instead, so such source text needs a
	// rewrite of its own before it ships.
	for _, in := range []string{"with the Skill tools", "with the Skill toolset"} {
		if got := string(coreAgentLayout.rename([]byte(in))); got != in {
			t.Errorf("rename(%q) = %q, want it left whole", in, got)
		}
		if !claudeOnlyToolNames.MatchString(in) {
			t.Errorf("the tree check doesn't flag %q", in)
		}
	}
}

// A skill's text gets the same rewrite as the persona: buildLayout renames
// each skill it writes. No shipped skill has the phrase today, so the test
// puts it in a copy of one.
func TestTheCoreAgentLayoutRewritesASkill(t *testing.T) {
	src := t.TempDir()
	for i, name := range sessionSkills {
		body, err := os.ReadFile(filepath.Join(repoSkillsDir, name, skillFile)) // #nosec G304 -- the repository's skill sources
		if err != nil {
			t.Fatal(err)
		}
		if i == 0 {
			body = append(body, []byte("\nLoad the next skill with the\nSkill tool when you need it.\n")...)
		}
		if err := os.MkdirAll(filepath.Join(src, name), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(src, name, skillFile), body, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for _, c := range []struct {
		l    layout
		want string
	}{{coreAgentLayout, "with `load_skill` when you need it"}} {
		out := t.TempDir()
		if err := buildLayout(src, repoPersona, out, c.l); err != nil {
			t.Fatal(err)
		}
		got, err := os.ReadFile(filepath.Join(out, c.l.skillsDir, sessionSkills[0], skillFile)) // #nosec G304 -- a test's own temp tree
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(got), c.want) {
			t.Errorf("%s layout: %s doesn't contain %q", c.l.personaFile, sessionSkills[0], c.want)
		}
	}
}
