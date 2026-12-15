// Package persona is the harness-neutral persona format of an AgentProfile
// (#3656): what an agent is told, which skills it has and which tools and MCP
// servers it may reach, written once and rendered for each harness by an
// adapter (coreagent; Antigravity to follow). A persona is a directory:
//
//	persona.yaml     the manifest (Manifest)
//	instructions.md  the agent's instructions, AGENTS.md-compatible
//	skills/<name>/   Agent Skills: SKILL.md plus its files
//	mcp.yaml         optional: MCP servers on the broker's relay (MCP)
//	README.md        optional, never rendered
//	skills_manifest.sha256  optional: the build-time content manifest
//	                 (IntegrityManifestFile), checked when present
//
// The persona image carries this directory as its /files payload, and the
// profile pod mounts it at /persona (#3662, the profile pod contract).
// Nothing here reads the network, credentials or the environment: Load reads
// one directory, and an adapter maps what Load returned.
package persona

import (
	"errors"
	"fmt"
	"path"
	"strings"
)

// APIVersion is the one manifest version Load accepts.
const APIVersion = "persona.kube-agents.x-k8s.io/v1alpha1"

// The files and directories of a persona.
const (
	ManifestFile     = "persona.yaml"
	InstructionsFile = "instructions.md"
	SkillsDir        = "skills"
	SkillFile        = "SKILL.md"
	MCPFile          = "mcp.yaml"
	ReadmeFile       = "README.md"
)

// The neutral names of the harness built-in tools a manifest's tools list
// may grant. Every other entry names an MCP server from mcp.yaml, whole
// ("gke") or one of its tools ("gke.get_cluster").
const (
	ToolReadFile  = "read_file"
	ToolWebSearch = "web_search"
	ToolShell     = "shell"
)

// BuiltinTools are the neutral built-in tool names, for validation and for
// adapters that map them.
var BuiltinTools = []string{ToolReadFile, ToolWebSearch, ToolShell}

// Harness names a harness an adapter renders for: the value the profile
// worker is started with (#3662).
type Harness string

const (
	ClaudeCode  Harness = "claude-code"
	Antigravity Harness = "antigravity"
	CoreAgent   Harness = "core-agent"
)

// Persona is a loaded, validated persona directory.
type Persona struct {
	Manifest     Manifest
	Instructions string
	// Skills are sorted by name.
	Skills []Skill
	// MCP is empty when the persona has no mcp.yaml.
	MCP MCP
	// Integrity says whether the persona's files were checked against its
	// IntegrityManifestFile, and IntegrityFiles how many were checked.
	Integrity      Integrity
	IntegrityFiles int
	// IgnoredOptional are the keys of the manifest's optional block this
	// worker doesn't act on, sorted: a key it doesn't know (a persona ahead
	// of its worker) and an allowed key it doesn't honour yet. The worker
	// logs them, so a rollback that drops one is visible.
	IgnoredOptional []string
}

// Manifest is persona.yaml.
type Manifest struct {
	APIVersion  string `json:"apiVersion"`
	Name        string `json:"name"`
	Description string `json:"description"`
	// Model is a hint; the worker decides whether to honour it.
	Model string `json:"model,omitempty"`
	// Tools is the allowlist: BuiltinTools and MCP server references.
	Tools []string `json:"tools,omitempty"`
	// Parameters are the values each task supplies (the target cluster,
	// say): the dispatcher states them in the task, and the profile worker
	// exports each as PROFILE_TASK_<NAME>. They are never stamped in.
	Parameters []Parameter `json:"parameters,omitempty"`
	Requires   Requires    `json:"requires,omitempty"`
	// Harness holds per-harness hints keyed by Harness. An adapter reads its
	// own key and ignores the others.
	Harness map[string]map[string]any `json:"harness,omitempty"`
	// Answer is the shape the persona's final answer takes, which the profile
	// worker enforces whatever the harness (#8767). Nil means no contract.
	Answer *Answer `json:"answer,omitempty"`
	// Optional is the optional block (#9071): fields an older worker may
	// ignore. Load decodes it apart from the rest of the manifest, so it
	// isn't a JSON field here.
	Optional Optional `json:"-"`
}

// Optional is persona.yaml's optional block: fields a worker that predates
// them ignores and logs instead of refusing the persona, so a persona can set
// one in the release that adds it. Only a field whose absence costs
// reliability or quality, never safety, belongs here: a field that grants or
// limits authority stays at the top level, where an older worker refuses the
// persona.
type Optional struct {
	// MaxOutputTokens caps one model response (#9572). Not honoured yet.
	MaxOutputTokens *int `json:"maxOutputTokens,omitempty"`
}

// OptionalKeys are the keys the optional block may hold. Validating a
// persona (persona validate, and CI over the shipped personas) refuses any
// other; a profile worker ignores and logs one it doesn't know, which is a
// persona ahead of it. Adding a key is a deliberate change, pinned by a test.
var OptionalKeys = []string{"maxOutputTokens"}

// HonouredOptionalKeys are the OptionalKeys this worker acts on. A persona's
// optional key outside it is reported in Persona.IgnoredOptional.
var HonouredOptionalKeys = []string{}

// Answer is a persona's answer contract: how its final answer opens.
type Answer struct {
	// OpensWith are the lines an answer may open with. The profile worker
	// refuses a final answer whose first non-empty line, trimmed and with
	// AnswerOpeningMarks dropped from its start, starts with none of them
	// (case-sensitive). It never trims an answer down to a matching line: a
	// model's working can quote the same lines.
	OpensWith []string `json:"opensWith"`
}

// AnswerOpeningMarks are markdown emphasis and quote marks, which a model
// adds around an opening because a persona's instructions often show the
// openings bold and quoted (**"Yes: …"**). The worker drops them from the
// start of an answer's first line, and drops emphasis ('*', '_') anywhere in
// the part it compares, so "**Yes**: …" reads as "Yes: …". An opening can't
// hold emphasis or start with a quote mark.
const AnswerOpeningMarks = "*_\"\u201c"

// answerInvisibles are characters with no width that can lead a line and
// that strings.TrimSpace keeps: a byte-order mark and the zero-width space,
// joiners and non-joiner.
const answerInvisibles = "\ufeff\u200b\u200c\u200d\u2060"

// OpensAsDeclared reports whether answer's first non-empty line starts with
// one of opensWith, case-sensitive, once the line is trimmed of space and
// answerInvisibles, AnswerOpeningMarks are dropped from its start, and
// emphasis is dropped from the rest. Lines split on "\n" only.
func OpensAsDeclared(answer string, opensWith []string) bool {
	for _, line := range strings.Split(answer, "\n") {
		line = strings.TrimSpace(strings.TrimLeft(strings.TrimSpace(line), answerInvisibles))
		if line == "" {
			continue
		}
		line = strings.TrimLeft(line, AnswerOpeningMarks)
		line = strings.NewReplacer("*", "", "_", "").Replace(line)
		for _, o := range opensWith {
			if strings.HasPrefix(line, o) {
				return true
			}
		}
		return false
	}
	return false
}

// Parameter is one value a task supplies.
type Parameter struct {
	Name        string `json:"name"`
	Description string `json:"description,omitempty"`
	Required    bool   `json:"required,omitempty"`
}

// Requires lists what the persona expects to find in the pod. It is a hint
// for whoever composes the profile's tools images; nothing enforces it.
type Requires struct {
	Commands []string `json:"commands,omitempty"`
}

// Skill is one skills/<name> directory.
type Skill struct {
	Name        string
	Description string
	// Files are every file of the skill, SKILL.md included, by path
	// relative to the skill directory, sorted.
	Files []File
}

// File is one file to write, by slash-separated path relative to a root.
type File struct {
	Path       string
	Data       []byte
	Executable bool
}

// MCP is mcp.yaml.
type MCP struct {
	Servers map[string]Server `json:"servers"`
}

// Server is one MCP server on the credential broker's MCP relay, by its
// relay name. There is no direct-URL kind: a server reached around the broker
// would be outside its policy and its audit log. The relay authenticates the
// pod, so a server carries no credential.
type Server struct {
	Broker string `json:"broker"`
	// Include narrows the server to these tools; empty means all of them.
	Include []string `json:"include,omitempty"`
}

// Relay is where the credential broker's MCP relay is and how a harness
// reaches it, supplied by the worker that runs the adapter (the adapter
// itself reads no environment). A server's URL is URL + "/" + its broker
// name. Command and Args start a stdio proxy to it; "{url}" in Args
// is replaced with the server's URL. The zero Relay means no relay: every
// server is dropped with a warning.
type Relay struct {
	URL     string
	Command string
	Args    []string
	Env     map[string]string
}

// ReservedServer is the MCP server name the worker keeps for its own
// per-turn delegate server; a persona's mcp.yaml can't declare it, so none of
// its tools can pass for the worker's.
const ReservedServer = "a2a"

// MCPServer is one MCP server a harness starts for a turn, in harness-neutral
// terms: a stdio command (the worker's relay to the credential broker, or the
// worker's own delegate server) and the tools the harness may use from it,
// by the names the server gives them. Every tool the harness registers from
// the server is in Tools, and no other.
type MCPServer struct {
	Name    string
	Command string
	Args    []string
	Env     map[string]string
	Tools   []string
}

// Target is what an adapter needs from the pod it renders for.
type Target struct {
	Relay Relay
}

// Output is one harness's rendering of a persona.
type Output struct {
	// Files are the rendering's files, relative to its root (for core-agent,
	// the sealed persona tree). Every path stays inside it.
	Files []File
	// Args are the flags the worker adds to the harness argv.
	Args []string
	// Allowed and Disallowed are the harness tool names the Args grant and
	// deny, for a worker that merges its own lists rather than parse Args.
	// A worker that adds a deny list of its own unions it with Disallowed.
	Allowed    []string
	Disallowed []string
	// Model is the manifest's model hint, for the worker to honour or not.
	Model string
	// AnswerOpensWith is the manifest's answer contract (Answer.OpensWith),
	// for the worker to enforce, or nil. It is the same for every harness,
	// so the worker sets it after rendering; an adapter leaves it alone.
	AnswerOpensWith []string
	// MCPServers are the MCP servers a harness that takes them in-process
	// starts, for an adapter that renders them so rather than as Args or
	// Files.
	MCPServers []MCPServer
	// Warnings name each part of the persona the harness cannot express.
	// Dropping something is never an error.
	Warnings []string
}

// Adapter renders a persona for one harness.
type Adapter interface {
	Render(p *Persona, t Target) (Output, error)
}

// Problem is one thing wrong with a persona directory.
type Problem struct {
	// File is the persona-relative path the problem is in.
	File string
	// Field locates it inside File, when it has a place there.
	Field string
	Msg   string
}

func (p Problem) Error() string {
	if p.Field == "" {
		return p.File + ": " + p.Msg
	}
	return p.File + ": " + p.Field + ": " + p.Msg
}

// InvalidError is every Problem Load found, so one pass reports them all.
type InvalidError struct {
	Dir      string
	Problems []Problem
}

func (e *InvalidError) Error() string {
	lines := make([]string, 0, len(e.Problems)+1)
	lines = append(lines, fmt.Sprintf("persona %s is invalid:", e.Dir))
	for _, p := range e.Problems {
		lines = append(lines, "  "+p.Error())
	}
	return strings.Join(lines, "\n")
}

// IsInvalid reports whether err is a persona validation failure, as opposed
// to an I/O error reading the directory.
func IsInvalid(err error) bool {
	var invalid *InvalidError
	return errors.As(err, &invalid)
}

// LocalPath reports whether p is a clean, relative, slash-separated path
// that stays inside its root.
func LocalPath(p string) bool {
	return p != "" && p != "." && path.Clean(p) == p && !path.IsAbs(p) &&
		p != ".." && !strings.HasPrefix(p, "../") && !strings.Contains(p, `\`)
}
