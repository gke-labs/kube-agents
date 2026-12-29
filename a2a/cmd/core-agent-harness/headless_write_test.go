package main

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// TestAHeadlessWriteRunsWithNoApprover: a turn whose policy grants a
// write runs it and completes, with no approver attached. core-agent
// v3.3 parks a mutating call for durable operator approval on the runners
// it builds itself (RunOneShot, compose, its CLI); this harness builds its
// own agent, so a granted write must not park, and the turn must end in a
// result rather than an approval request no one can answer. A write the
// policy doesn't grant is still refused, not parked.
func TestAHeadlessWriteRunsWithNoApprover(t *testing.T) {
	for _, c := range []struct {
		name   string
		policy coreagentwire.Policy
		calls  func(dir string) []*genai.FunctionCall
		wrote  []string
		absent []string
	}{
		{
			// Allow mode: a file write and a prefix-limited shell.
			name: "allow mode",
			policy: coreagentwire.Policy{
				Tools: []string{"write_file", "bash"},
				Allow: []string{"write_file:*", "bash:touch *"},
			},
			calls: func(dir string) []*genai.FunctionCall {
				return []*genai.FunctionCall{
					{ID: "c1", Name: "write_file", Args: map[string]any{"path": filepath.Join(dir, "a.txt"), "content": "from write_file"}},
					{ID: "c2", Name: "bash", Args: map[string]any{"command": "touch " + filepath.Join(dir, "b.txt")}},
					// Not granted: the shell grant is touch only, and the
					// allowlist matches no redirection.
					{ID: "c3", Name: "bash", Args: map[string]any{"command": "echo x > " + filepath.Join(dir, "c.txt")}},
				}
			},
			wrote:  []string{"a.txt", "b.txt"},
			absent: []string{"c.txt"},
		},
		{
			// Yolo mode: any shell command, no file-write tool.
			name:   "any shell command",
			policy: coreagentwire.Policy{Tools: []string{"bash"}, Allow: []string{"bash:*"}, AnyShellCommand: true},
			calls: func(dir string) []*genai.FunctionCall {
				return []*genai.FunctionCall{
					{ID: "c1", Name: "bash", Args: map[string]any{"command": "echo from-bash > " + filepath.Join(dir, "b.txt")}},
					// Not registered in this mode.
					{ID: "c2", Name: "write_file", Args: map[string]any{"path": filepath.Join(dir, "a.txt"), "content": "x"}},
				}
			},
			wrote:  []string{"b.txt"},
			absent: []string{"a.txt"},
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			dir := t.TempDir()
			f := &fakeLLM{calls: c.calls(dir)}
			prev := newModel
			newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
			t.Cleanup(func() { newModel = prev })

			evs := runTurn(t, dir, coreagentwire.Envelope{Message: "write the files", Policy: c.policy})

			last := evs[len(evs)-1]
			if last.Type != coreagentwire.TypeResult || last.Failed {
				t.Fatalf("the turn ended in %+v, want a completed result", last)
			}
			for _, ev := range evs {
				raw, _ := json.Marshal(ev)
				if strings.Contains(string(raw), "adk_request_confirmation") {
					t.Fatalf("the turn asked for an approval: %s", raw)
				}
			}
			for _, name := range c.wrote {
				if _, err := os.Stat(filepath.Join(dir, name)); err != nil {
					t.Errorf("a granted write didn't happen: %v", err)
				}
			}
			for _, name := range c.absent {
				if _, err := os.Stat(filepath.Join(dir, name)); err == nil {
					t.Errorf("a write the policy doesn't grant happened: %s", name)
				}
			}
		})
	}
}
