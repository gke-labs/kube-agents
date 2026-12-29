package coreagent_test

import (
	"io/fs"
	"path/filepath"
	"slices"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/coreagent"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/render"
)

// renderShipped renders a shipped persona for core-agent, the harness every
// profile worker runs: core-agent refuses what it can't take rather than
// warn, so a render error is the failure the older warning check caught.
func renderShipped(t *testing.T, p *persona.Persona) persona.Output {
	t.Helper()
	out, err := coreagent.Adapter{}.Render(p, persona.Target{Relay: relay})
	if err != nil {
		t.Fatalf("render: %v", err)
	}
	if err := render.CheckOutput(out); err != nil {
		t.Fatal(err)
	}
	return out
}

// renderedPaths is every file path a rendering holds.
func renderedPaths(out persona.Output) []string {
	var files []string
	for _, f := range out.Files {
		files = append(files, f.Path)
	}
	return files
}

// mcpServer is the rendered server by name, or false.
func mcpServer(out persona.Output, name string) (persona.MCPServer, bool) {
	i := slices.IndexFunc(out.MCPServers, func(s persona.MCPServer) bool { return s.Name == name })
	if i < 0 {
		return persona.MCPServer{}, false
	}
	return out.MCPServers[i], true
}

// grantsExactly checks a rendering grants these tools and nothing more:
// core-agent takes an allowlist, so pinning it per persona means a new grant
// in a shipped persona.yaml (a write or fetch tool, say) fails here until
// the test is changed with it.
func grantsExactly(t *testing.T, out persona.Output, want ...string) {
	t.Helper()
	if !slices.Equal(out.Allowed, want) {
		t.Errorf("granted %v, want exactly %v", out.Allowed, want)
	}
}

// A shipped persona's skills reach the model on core-agent: the skills
// toolset (list_skills, load_skill) serves what the rendering's snapshot
// holds, so every skill must read back from it under its own name. This is
// what the older check that the persona granted Claude Code's Skill tool
// stood for.
func TestAShippedPersonasSkillsAreLoadable(t *testing.T) {
	for name, dir := range map[string]string{"cluster": clusterPersonaDir, "tse": tsePersonaDir, "project-planner": projectPlannerPersonaDir} {
		t.Run(name, func(t *testing.T) {
			p := load(t, dir)
			out := renderShipped(t, p)
			root := filepath.Join(t.TempDir(), "agent-persona")
			if err := render.WriteFiles(root, out.Files); err != nil {
				t.Fatal(err)
			}
			r, err := coreagent.Snapshot(root)
			if err != nil {
				t.Fatalf("snapshot: %v", err)
			}
			if len(p.Skills) == 0 {
				t.Fatal("the persona has no skills")
			}
			for _, s := range p.Skills {
				if _, err := fs.ReadFile(r.Skills, s.Name+"/"+persona.SkillFile); err != nil {
					t.Errorf("skill %s isn't loadable: %v", s.Name, err)
				}
			}
		})
	}
}
