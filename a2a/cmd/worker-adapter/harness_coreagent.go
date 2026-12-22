package main

import (
	"fmt"
	"os"
	"strconv"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/coreagent"
)

// coreAgentBuilder starts core-agent-harness (a2a/cmd/core-agent-harness),
// one process per turn. The turn's tool policy and MCP servers reach it in
// the stdin envelope (workeradapter's coreAgentDriver), never in its argv or
// a file.
type coreAgentBuilder struct{}

// coreAgentPersonaRequiredEnv is "true" on a core-agent profile pod (set by
// the operator with its persona-render init container). The harness refuses
// a missing, writable or unmanifested persona on every pod whatever it says
// (coreAgentPersonaRequired); the operator still sets it, for an older worker
// image that reads it.
const coreAgentPersonaRequiredEnv = "A2A_CORE_AGENT_PERSONA_REQUIRED"

// The two places a core-agent worker's persona can be, one per role, so a
// pod reads only its own: a profile pod whose rendered persona is missing
// fails, rather than find the session's persona the image carries and run
// the profile with it. Variables so a test can point them elsewhere.
var (
	// coreAgentProfilePersonaDir is a profile pod's persona, rendered by
	// the operator's persona-render init container as a second UID and
	// mounted read-only (#6713).
	coreAgentProfilePersonaDir = "/var/lib/agent-persona"
	// coreAgentSessionPersonaDir is a session pod's persona, built into the
	// worker image root-owned with no write bit (a2a/Dockerfile.worker,
	// cmd/session-persona -core-agent-out): the same persona and skills a
	// Claude Code session pod ships, with core-agent's tool names.
	coreAgentSessionPersonaDir = "/usr/share/kube-agents/persona/session"
)

// coreAgentPersonaDir is the persona this pod's harness reads, by role.
func coreAgentPersonaDir(getenv func(string) string) string {
	if getenv(lib.EnvProfileWorker) == "true" {
		return coreAgentProfilePersonaDir
	}
	return coreAgentSessionPersonaDir
}

// coreAgentPersonaRequired is whether this pod's harness refuses a missing,
// writable or unmanifested persona: always. A session pod's persona is in
// the image; a profile pod's is rendered for every core-agent profile, the
// default included, whatever the operator's coreAgentPersonaRequiredEnv says
// (an older operator, or a render that didn't follow the default, would
// otherwise run it persona-less).
func coreAgentPersonaRequired(func(string) string) bool { return true }

// coreAgentHarnessPath is where the worker image puts core-agent-harness
// (a2a/Dockerfile.worker).
const coreAgentHarnessPath = "/usr/local/bin/core-agent-harness"

func (coreAgentBuilder) defaultPath() string { return coreAgentHarnessPath }

// command takes no session or history: those are the adapter's and travel
// in the stdin envelope.
func (coreAgentBuilder) command(spec harnessSpec) []string {
	argv := []string{spec.path, "--model", spec.model, "--persona-dir", coreAgentPersonaDir(os.Getenv)}
	if coreAgentPersonaRequired(os.Getenv) {
		argv = append(argv, "--persona-required")
	}
	if spec.routeProvider != "" && spec.routeModel != "" {
		argv = append(argv, "--route-provider", spec.routeProvider, "--route-model", spec.routeModel)
	}
	return append(argv, spec.extra...)
}

// env is the pod environment less coreAgentWithheldPrefixes: no model
// credential, endpoint or Vertex setting. startHarnessGateway then points
// GOOGLE_GEMINI_BASE_URL at the loopback gateway proxy, and the harness
// sends only a placeholder key.
func (coreAgentBuilder) env(env []string) []string {
	out := make([]string, 0, len(env))
	for _, kv := range env {
		if i := strings.Index(kv, "="); i > 0 && coreAgentWithheld(kv[:i]) {
			continue
		}
		out = append(out, kv)
	}
	return out
}

// userSettings: none; the harness reads no settings file.
func (coreAgentBuilder) userSettings(func(string) string) string { return "" }

// configDir is the persona the harness reads, by role, which the session
// check verifies against its manifest; personaCovers is what a rendering
// holds there (coreagent.Names).
func (coreAgentBuilder) configDir(getenv func(string) string) string {
	return coreAgentPersonaDir(getenv)
}

func (coreAgentBuilder) personaCovers(rel string) bool { return coreagent.Covers(rel) }

// coreAgentMaxTurns is the worker's turn budget for core-agent, which caps
// each turn's model calls: A2A_MAX_TURNS (an AgentProfile's
// spec.harness.maxTurns), else defaultMaxTurns, the
// budget Claude Code's --max-turns gave the same workers. A value that isn't
// a positive whole number stops the worker at start rather than run a turn
// with no cap or a wrong one.
func coreAgentMaxTurns(getenv func(string) string) (int, error) {
	v := getenv("A2A_MAX_TURNS")
	if v == "" {
		v = defaultMaxTurns
	}
	n, err := strconv.Atoi(v)
	if err != nil || n < 1 {
		return 0, fmt.Errorf("A2A_MAX_TURNS=%q is not a positive whole number", v)
	}
	return n, nil
}

// harnessPersonaDir is the rendered persona a profile pod's harness reads,
// or "" for a harness that reads none this adapter knows of.
func harnessPersonaDir(h persona.Harness) string {
	if h == persona.CoreAgent {
		return coreAgentProfilePersonaDir
	}
	return ""
}
