package main

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/toolgrant"
)

// TestASessionAllowlistReadsAsANeutralGrant: each Claude Code entry a
// session pod's allowlist can carry maps to its grant; a denied name grants
// nothing; TodoWrite and the delegate tool are dropped; an unrestricted
// Bash, a scoped deny or a name with no grant is an error.
func TestASessionAllowlistReadsAsANeutralGrant(t *testing.T) {
	for _, c := range []struct {
		name, allowed, disallowed string
		want                      toolgrant.Policy
		wantErr                   string
	}{
		{"session default", defaultAllowedTools, defaultDisallowedTools, toolgrant.Policy{ReadFiles: true, WriteFiles: true}, ""},
		{"cluster view", clusterViewAllowedTools, clusterViewDisallowed, toolgrant.Policy{ReadFiles: true, WriteFiles: true, ShellPrefixes: []string{"kubectl", "gcloud"}}, ""},
		{"with the delegate tool", defaultAllowedTools + "," + delegateToolID, defaultDisallowedTools, toolgrant.Policy{ReadFiles: true, WriteFiles: true}, ""},
		{"denied wins", "Read,Write", "Write", toolgrant.Policy{ReadFiles: true}, ""},
		{"a denied Bash drops its prefixes", "Bash(kubectl:*)", "Bash", toolgrant.Policy{}, ""},
		{"space-separated", "Read Write", "", toolgrant.Policy{ReadFiles: true, WriteFiles: true}, ""},
		{"a space inside a scoped entry", "Read Bash(gh pr list:*)", "", toolgrant.Policy{ReadFiles: true, ShellPrefixes: []string{"gh pr list"}}, ""},
		{"unrestricted Bash", "Read,Bash", "", toolgrant.Policy{}, "unrestricted Bash"},
		{"WebFetch", "WebFetch", "", toolgrant.Policy{}, `"WebFetch" has no grant`},
		{"Edit", "Edit", "", toolgrant.Policy{}, `"Edit" has no grant`},
		{"another MCP tool", "mcp__gke__get_cluster", "", toolgrant.Policy{}, "has no grant"},
		{"a scoped deny", "Bash(kubectl:*)", "Bash(kubectl delete:*)", toolgrant.Policy{}, "scoped disallowed"},
	} {
		t.Run(c.name, func(t *testing.T) {
			got, err := sessionToolPolicy(c.allowed, c.disallowed)
			if c.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), c.wantErr) {
					t.Fatalf("err %v, want one containing %q", err, c.wantErr)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if got.ReadFiles != c.want.ReadFiles || got.WriteFiles != c.want.WriteFiles || got.WebSearch != c.want.WebSearch ||
				!slices.Equal(got.ShellPrefixes, c.want.ShellPrefixes) || len(got.MCP) != 0 {
				t.Errorf("policy %+v, want %+v", got, c.want)
			}
		})
	}
}

// TestASessionPodsCoreAgentGrantIsItsAllowlist: the wire policy for each
// session configuration. Read tools and write_file in the workspace by
// default, bash for exactly the cluster view's command prefixes, and never a
// tool outside them. The default needs no egress the session fence denies (a
// denied connect hangs to its timeout rather than failing): no shell, no
// web search, no MCP. Under the view the shell is confined to its prefixes:
// a shell that runs any command could reach the keyless inference gateway
// the fence admits. An A2A_ALLOWED_TOOLS override without Bash wins over
// the view.
func TestASessionPodsCoreAgentGrantIsItsAllowlist(t *testing.T) {
	reads := []string{"glob", "grep", "list_dir", "read_file", "read_many_files", "stat", "view_file_outline"}
	for _, c := range []struct {
		name     string
		env      map[string]string
		tools    []string
		prefixes []string
	}{
		{"default", nil, append(slices.Clone(reads), "write_file"), nil},
		{"cluster view", map[string]string{lib.EnvClusterView: "true"}, append([]string{"bash"}, append(slices.Clone(reads), "write_file")...), []string{"gcloud", "kubectl"}},
		{"cluster view, override without Bash", map[string]string{lib.EnvClusterView: "true", "A2A_ALLOWED_TOOLS": "Read,Grep"}, slices.Clone(reads), nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			p, err := coreAgentSessionGrant(func(k string) string { return c.env[k] }, "/work")
			if err != nil {
				t.Fatal(err)
			}
			slices.Sort(c.tools)
			if !slices.Equal(p.Tools, c.tools) {
				t.Errorf("tools %q, want %q", p.Tools, c.tools)
			}
			if slices.Contains(p.Tools, "write_file") && !slices.Contains(p.Allow, "write_file:/work/*") {
				t.Errorf("allow %q: the write rule must name the workdir", p.Allow)
			}
			var prefixes []string
			for _, a := range p.Allow {
				switch {
				case strings.HasPrefix(a, "bash:") && !strings.HasSuffix(a, " *"):
					prefixes = append(prefixes, strings.TrimPrefix(a, "bash:"))
					if !slices.Contains(p.Allow, a+" *") {
						t.Errorf("prefix rule %q has no form with arguments", a)
					}
				case strings.HasPrefix(a, "bash:"):
					if !slices.Contains(p.Allow, strings.TrimSuffix(a, " *")) {
						t.Errorf("shell rule %q has no bare prefix rule: it isn't a prefix grant", a)
					}
				case strings.HasSuffix(a, ":/work/*") && slices.Contains(p.Tools, strings.TrimSuffix(a, ":/work/*")):
				default:
					t.Errorf("allow rule %q is outside the session grant", a)
				}
			}
			slices.Sort(prefixes)
			if !slices.Equal(prefixes, c.prefixes) {
				t.Errorf("shell prefixes %q, want %q", prefixes, c.prefixes)
			}
			if p.AnyShellCommand || p.WebSearch {
				t.Errorf("a session's grant reaches past its tools: %+v", p)
			}
			if slices.ContainsFunc(p.Allow, func(a string) bool { return strings.HasPrefix(a, "mcp:") }) {
				t.Errorf("policy %+v grants MCP; only the delegate server may add MCP", p)
			}
		})
	}
}

// TestACoreAgentWorkerCarriesItsGrant: the selector hands the core-agent
// driver the session grant, so every turn's envelope carries it, and stops
// a worker whose grant won't map or render.
func TestACoreAgentWorkerCarriesItsGrant(t *testing.T) {
	base := map[string]string{lib.EnvHarness: "core-agent", lib.EnvHarnessUnisolated: "allow", "A2A_HARNESS_PATH": "/bin/core-agent-harness", "A2A_WORKDIR": "/work"}
	getenv := func(extra map[string]string) func(string) string {
		return func(k string) string {
			if v, ok := extra[k]; ok {
				return v
			}
			return base[k]
		}
	}
	_, driver, _, err := selectHarness(getenv(nil))
	if err != nil {
		t.Fatal(err)
	}
	line, err := driver.EncodeUser("hi")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(line, &env); err != nil {
		t.Fatal(err)
	}
	// Without the cluster view the denylist drops a Bash override: nothing
	// shell-related is granted.
	if _, d, _, err := selectHarness(getenv(map[string]string{"A2A_ALLOWED_TOOLS": "Read,Bash"})); err != nil {
		t.Errorf("a denied Bash override refused: %v", err)
	} else if line, _ := d.EncodeUser("x"); strings.Contains(string(line), `"bash"`) {
		t.Errorf("a denied Bash override granted bash: %s", line)
	}
	if !slices.Contains(env.Policy.Tools, "read_file") || !slices.Contains(env.Policy.Allow, "write_file:/work/*") || slices.Contains(env.Policy.Tools, "bash") {
		t.Errorf("envelope policy %+v, want the session default's grant", env.Policy)
	}
	for name, extra := range map[string]map[string]string{
		// Under the cluster view Bash isn't denied, so these reach the
		// grant and are refused; without it the denylist drops them.
		"unrestricted Bash": {"A2A_ALLOWED_TOOLS": "Read,Bash", lib.EnvClusterView: "true"},
		"web search":        {"A2A_ALLOWED_TOOLS": "Read,WebSearch"},
		"bad prefix":        {"A2A_ALLOWED_TOOLS": "Bash(kubectl;sh:*)", lib.EnvClusterView: "true"},
		"relative workdir":  {"A2A_WORKDIR": "work"},
	} {
		if _, _, _, err := selectHarness(getenv(extra)); err == nil || !strings.Contains(err.Error(), "tool grant") {
			t.Errorf("%s: err %v, want a tool-grant refusal", name, err)
		}
	}
}

// TestACoreAgentProfileWorkerStartsWithNoSessionGrant: a profile worker's
// grant comes from its persona, so the selector gives its core-agent driver
// an empty one (every tool refused), never the session pod's allowlist,
// and a session allowlist the profile can't use doesn't stop it starting.
func TestACoreAgentProfileWorkerStartsWithNoSessionGrant(t *testing.T) {
	for name, extra := range map[string]map[string]string{
		"default":              nil,
		"cluster view":         {lib.EnvClusterView: "true"},
		"an unusable override": {"A2A_ALLOWED_TOOLS": "Read,Bash,WebFetch", lib.EnvClusterView: "true"},
	} {
		t.Run(name, func(t *testing.T) {
			env := map[string]string{
				lib.EnvProfileWorker: "true", lib.EnvProfileHarness: "core-agent", lib.EnvHarnessUnisolated: "allow",
				"A2A_HARNESS_PATH": "/bin/core-agent-harness", "A2A_WORKDIR": "/work",
			}
			for k, v := range extra {
				env[k] = v
			}
			_, d, _, err := selectHarness(func(k string) string { return env[k] })
			if err != nil {
				t.Fatal(err)
			}
			line, err := d.EncodeUser("hi")
			if err != nil {
				t.Fatal(err)
			}
			var e coreagentwire.Envelope
			if err := json.Unmarshal(line, &e); err != nil {
				t.Fatal(err)
			}
			if len(e.Policy.Tools) != 0 || len(e.Policy.Allow) != 0 {
				t.Errorf("a profile worker's envelope policy %+v, want an empty grant", e.Policy)
			}
		})
	}
}
