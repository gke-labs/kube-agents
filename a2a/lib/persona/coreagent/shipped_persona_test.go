package coreagent_test

import (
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
