package main

import (
	"context"
	"path/filepath"
	"strings"
	"testing"

	"google.golang.org/adk/v2/tool/skilltoolset/skill"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/coreagent"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/render"
)

// A persona's "@" lines reach the model as the text they are: the harness
// expands no import, whether written Claude Code's way ("@path") or
// core-agent's ("@include path"), inside the persona or out of it, in the
// instructions or in a skill the model loads. The persona loader has no
// import guard because of this (#8198).
//
// These are tripwires. If this harness ever expands an import (core-agent's
// instruction.Expand, or a loader of its own, on the instructions or on a
// loaded skill), one of them fails, and the persona loader's traversal guard
// (an import may not leave the persona) must come back in the same change.

// atLines are the "@" lines a tripwire plants. include is a path, from where
// the lines sit, to a file the persona ships that holds no "@" line, so an
// @include expansion has a real file to pull in rather than failing.
func atLines(include string) []string {
	return []string{
		"@" + persona.InstructionsFile,
		"@include " + include,
		"@../../etc/passwd",
		"@/etc/hostname",
	}
}

// renderWithAtLines renders the cluster persona with atLines added to its
// instructions and to its first skill's SKILL.md, sealed as the render step
// seals it. Each @include names the second skill's SKILL.md, which is left
// as it is. It returns the rendering's directory, the persona, and the lines
// planted in the instructions and in the skill.
func renderWithAtLines(t *testing.T) (string, *persona.Persona, []string, []string) {
	t.Helper()
	p, err := persona.Load(filepath.Join("../../../agents", "cluster", "persona"))
	if err != nil {
		t.Fatal(err)
	}
	if len(p.Skills) < 2 {
		t.Fatal("the cluster persona has fewer than two skills")
	}
	other := p.Skills[1].Name
	inInstructions := atLines("skills/" + other + "/" + persona.SkillFile)
	inSkill := atLines("../" + other + "/" + persona.SkillFile)
	p.Instructions = strings.TrimRight(p.Instructions, "\n") + "\n\n" + strings.Join(inInstructions, "\n") + "\n"
	planted := false
	for i, f := range p.Skills[0].Files {
		if f.Path == persona.SkillFile {
			p.Skills[0].Files[i].Data = append([]byte(strings.TrimRight(string(f.Data), "\n")), "\n\n"+strings.Join(inSkill, "\n")+"\n"...)
			planted = true
		}
	}
	if !planted {
		t.Fatalf("the cluster persona's %s has no %s", p.Skills[0].Name, persona.SkillFile)
	}
	out, err := coreagent.Adapter{}.Render(p, persona.Target{Relay: testRelay})
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(t.TempDir(), "agent-persona")
	if err := render.WriteFiles(dir, out.Files); err != nil {
		t.Fatal(err)
	}
	sealRendering(t, dir, out.Files)
	return dir, p, inInstructions, inSkill
}

// The instructions' "@" lines are in the system prompt of a real turn, each
// as its own line.
func TestAPersonasAtLinesReachTheModelVerbatim(t *testing.T) {
	m := &promptModel{}
	withModel(t, m)
	dir, _, lines, _ := renderWithAtLines(t)

	runTurnWith(t, t.TempDir(), coreagentwire.Envelope{Message: "hello"}, "--persona-dir", dir)
	if len(m.prompts) == 0 {
		t.Fatal("no model call")
	}
	for _, l := range lines {
		if !strings.Contains(m.prompts[0], "\n"+l+"\n") {
			t.Errorf("the system prompt doesn't carry %q as its own line: it was expanded, dropped or changed", l)
		}
	}
}

// A loaded skill's "@" lines come back from the harness's skill source,
// which is what the model's load_skill reads, each as its own line.
func TestALoadedSkillsAtLinesReachTheModelVerbatim(t *testing.T) {
	dir, p, _, lines := renderWithAtLines(t)
	r, err := coreagent.Snapshot(dir)
	if err != nil {
		t.Fatal(err)
	}
	exec, err := executables(r.Skills)
	if err != nil {
		t.Fatal(err)
	}
	src := baseDirSource{Source: skill.NewFileSystemSource(r.Skills), base: filepath.Join(dir, coreagent.SkillsDir), exec: exec}
	text, err := src.LoadInstructions(context.Background(), p.Skills[0].Name)
	if err != nil {
		t.Fatal(err)
	}
	text += "\n"
	for _, l := range lines {
		if !strings.Contains(text, "\n"+l+"\n") {
			t.Errorf("the loaded skill doesn't carry %q as its own line: it was expanded, dropped or changed", l)
		}
	}
}
