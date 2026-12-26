package persona

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strings"

	"sigs.k8s.io/yaml"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// maxDescription is the Agent Skills limit on a skill's description,
	// applied to the manifest's too.
	maxDescription = 1024
	// maxFileBytes and maxTotalBytes bound what Load reads into memory. A
	// persona is prose and a few scripts; anything near these is a mistake.
	maxFileBytes  = 1 << 20
	maxTotalBytes = 16 << 20
)

// skillFrontmatterKeys are the SKILL.md frontmatter keys Load accepts.
var skillFrontmatterKeys = []string{"name", "description", "license", "metadata"}

var (
	// nameRE is a DNS label: a persona's name ends up in image and object names.
	nameRE = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`)
	// skillNameRE is the Agent Skills name rule.
	skillNameRE = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]{0,62}[a-z0-9])?$`)
	// serverRE keeps "__" out of server names: Claude Code spells an MCP
	// tool mcp__<server>__<tool>.
	serverRE  = regexp.MustCompile(`^[a-z0-9]([-a-z0-9_]{0,30}[a-z0-9])?$`)
	mcpToolRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
	// paramRE is lib's, so a name a persona declares is one a submission
	// can carry (lib.TaskParameters).
	paramRE   = lib.TaskParameterNameRE
	harnessRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,30}$`)
	commandRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$`)
)

// Load reads and validates the persona directory dir. A validation failure
// is an *InvalidError listing every problem found; any other error is I/O.
// A persona that ships an IntegrityManifestFile has its content checked
// against it; one that doesn't loads as IntegrityUnverified.
func Load(dir string) (*Persona, error) {
	return LoadWithOptions(dir, Options{})
}

// LoadWithOptions is Load with what Options change.
func LoadWithOptions(dir string, opts Options) (*Persona, error) {
	l := &loader{dir: dir, opts: opts}
	p := l.load()
	if l.err != nil {
		return nil, l.err
	}
	if len(l.problems) > 0 {
		return nil, &InvalidError{Dir: dir, Problems: l.problems}
	}
	return p, nil
}

type loader struct {
	dir  string
	opts Options
	// scope limits the integrity check to the paths it selects (CheckTree);
	// nil covers everything, as Load does.
	scope func(rel string) bool
	// readSums are the SHA-256 digests of the bytes readFile returned, by
	// persona-relative path: the integrity check compares what was read and
	// will be rendered, not a second read of the file.
	readSums map[string]string
	problems []Problem
	err      error
	total    int
}

func (l *loader) add(file, field, format string, args ...any) {
	l.problems = append(l.problems, Problem{File: file, Field: field, Msg: fmt.Sprintf(format, args...)})
}

func (l *loader) load() *Persona {
	entries, err := os.ReadDir(l.dir)
	if err != nil {
		l.err = err
		return nil
	}
	known := map[string]bool{ManifestFile: true, InstructionsFile: true, SkillsDir: true, MCPFile: true, ReadmeFile: true, IntegrityManifestFile: true}
	for _, e := range entries {
		// README.md is never read, so its symlink check is here; the files
		// that are read get theirs at the open.
		if known[e.Name()] && e.Name() == ReadmeFile && e.Type()&fs.ModeSymlink != 0 {
			l.add(e.Name(), "", "is not a regular file (symlinks and devices are refused)")
		}
		if !known[e.Name()] {
			l.add(e.Name(), "", "not part of the persona format (%s, %s, %s/, %s, %s or %s)",
				ManifestFile, InstructionsFile, SkillsDir, MCPFile, ReadmeFile, IntegrityManifestFile)
		}
	}
	p := &Persona{}
	if data, ok := l.read(ManifestFile, true); ok {
		// A tier gets its own problem rather than the strict decoder's
		// "unknown field": a tier is authority, which the AgentProfile
		// grants, never the persona. It is decoded beside the manifest,
		// from the file as written, so the rest is still checked and every
		// other error keeps its place in the file.
		// The optional block is decoded beside it too, and read key by key
		// (optional), so an unknown key there is a persona ahead of its
		// worker rather than a refusal.
		var m struct {
			Manifest
			Tier     json.RawMessage            `json:"tier"`
			Optional map[string]json.RawMessage `json:"optional"`
		}
		if err := yaml.UnmarshalStrict(data, &m); err != nil {
			l.add(ManifestFile, "", "%v", err)
		}
		p.Manifest = m.Manifest
		if m.Tier != nil {
			l.add(ManifestFile, "tier", "is not a persona field: which tiers a profile may run is decided by its AgentProfile, not its persona")
		}
		p.Manifest.Optional, p.IgnoredOptional = l.optional(m.Optional)
	}
	if data, ok := l.read(MCPFile, false); ok {
		p.MCP = l.mcp(data)
	}
	if data, ok := l.read(InstructionsFile, true); ok {
		if len(bytes.TrimSpace(data)) == 0 {
			l.add(InstructionsFile, "", "is empty")
		}
		p.Instructions = string(data)
	}
	p.Skills = l.skills()
	if l.err != nil {
		return nil
	}
	// After every read, so the files checked against the manifest are the
	// bytes this persona renders from.
	p.Integrity, p.IntegrityFiles = l.checkIntegrity(l.opts.RequireIntegrity)
	if l.err != nil {
		return nil
	}
	l.validateMCP(p.MCP)
	l.validateManifest(&p.Manifest, p.MCP)
	return p
}

// errSymlink is what openNoFollow returns for a symlink.
var errSymlink = errors.New("symlink")

// read returns a top-level file's content. A missing optional file is
// (nil, false) with no problem.
func (l *loader) read(name string, required bool) ([]byte, bool) {
	data, ok, missing := l.readFile(name, filepath.Join(l.dir, name))
	if missing && required {
		l.add(name, "", "is missing")
	}
	return data, ok
}

// readFile reads one file, refusing anything but a regular file: a symlink
// could name a file outside the persona, and the image that carries the
// persona would not carry its target. It opens without following a link and
// checks the open file, so nothing can be swapped in between.
func (l *loader) readFile(rel, full string) (data []byte, ok, missing bool) {
	f, err := openNoFollow(full)
	switch {
	case errors.Is(err, errSymlink):
		l.add(rel, "", "is not a regular file (symlinks and devices are refused)")
		return nil, false, false
	case errors.Is(err, fs.ErrNotExist):
		return nil, false, true
	case err != nil:
		l.err = err
		return nil, false, false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		l.err = err
		return nil, false, false
	}
	if !info.Mode().IsRegular() {
		l.add(rel, "", "is not a regular file (symlinks and devices are refused)")
		return nil, false, false
	}
	if info.Size() > maxFileBytes {
		l.add(rel, "", "is %d bytes; the limit is %d", info.Size(), maxFileBytes)
		return nil, false, false
	}
	data, err = io.ReadAll(io.LimitReader(f, maxFileBytes+1))
	if err != nil {
		l.err = err
		return nil, false, false
	}
	if len(data) > maxFileBytes {
		l.add(rel, "", "is over %d bytes", maxFileBytes)
		return nil, false, false
	}
	l.total += len(data)
	if l.total > maxTotalBytes {
		l.add(rel, "", "the persona passes %d bytes in total", maxTotalBytes)
		return nil, false, false
	}
	if l.readSums == nil {
		l.readSums = map[string]string{}
	}
	sum := sha256.Sum256(data)
	l.readSums[rel] = hex.EncodeToString(sum[:])
	return data, true, false
}

func (l *loader) skills() []Skill {
	root := filepath.Join(l.dir, SkillsDir)
	info, err := os.Lstat(root)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		l.err = err
		return nil
	}
	if !info.IsDir() {
		l.add(SkillsDir, "", "is not a directory")
		return nil
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		l.err = err
		return nil
	}
	var skills []Skill
	for _, e := range entries {
		rel := path.Join(SkillsDir, e.Name())
		if e.Type()&fs.ModeSymlink != 0 {
			l.add(rel, "", "is a symlink; a skill is a directory inside the persona")
			continue
		}
		if !e.IsDir() {
			l.add(rel, "", "a skill is a directory holding %s", SkillFile)
			continue
		}
		if s, ok := l.skill(rel, e.Name()); ok {
			skills = append(skills, s)
		}
	}
	return skills
}

func (l *loader) skill(rel, name string) (Skill, bool) {
	s := Skill{Name: name}
	if !skillNameRE.MatchString(name) {
		l.add(rel, "", "skill directory name %q is not lowercase letters, digits and hyphens", name)
	}
	err := filepath.WalkDir(filepath.Join(l.dir, rel), func(full string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			return nil
		}
		fileRel, _ := filepath.Rel(filepath.Join(l.dir, rel), full)
		fileRel = filepath.ToSlash(fileRel)
		// The adapter writes the file under this path, and the output
		// check refuses one LocalPath does (a backslash in a name).
		if !LocalPath(fileRel) {
			l.add(path.Join(rel, fileRel), "", "is not a plain relative path (a backslash in a name?)")
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		data, ok, _ := l.readFile(path.Join(rel, fileRel), full)
		if ok {
			s.Files = append(s.Files, File{Path: fileRel, Data: data, Executable: info.Mode()&0o111 != 0})
		}
		return nil
	})
	if err != nil {
		l.err = err
		return s, false
	}
	sort.Slice(s.Files, func(i, j int) bool { return s.Files[i].Path < s.Files[j].Path })
	i := slices.IndexFunc(s.Files, func(f File) bool { return f.Path == SkillFile })
	if i < 0 {
		l.add(rel, "", "has no %s", SkillFile)
		return s, false
	}
	front, problem := frontmatter(s.Files[i].Data)
	file := path.Join(rel, SkillFile)
	if problem != "" {
		l.add(file, "", "%s", problem)
		return s, false
	}
	var meta map[string]any
	if err := yaml.Unmarshal(front, &meta); err != nil {
		l.add(file, "frontmatter", "%v", err)
		return s, false
	}
	// The file ships verbatim, and a harness can read keys such as
	// allowed-tools and hooks from it: a skill could grant what the persona
	// withholds. Only inert keys pass.
	for _, key := range sortedKeys(meta) {
		if !slices.Contains(skillFrontmatterKeys, key) {
			l.add(file, key, "is not an allowed frontmatter key (%s); a skill cannot grant tools or run hooks",
				strings.Join(skillFrontmatterKeys, ", "))
		}
	}
	if m, ok := meta["metadata"]; ok {
		if _, isMap := m.(map[string]any); !isMap {
			l.add(file, "metadata", "must be a map")
		}
	}
	skillName, _ := meta["name"].(string)
	desc, _ := meta["description"].(string)
	if skillName != name {
		l.add(file, "name", "is %q; it must be the directory name %q", skillName, name)
	}
	switch {
	case strings.TrimSpace(desc) == "":
		l.add(file, "description", "is required")
	case len(desc) > maxDescription:
		l.add(file, "description", "is %d bytes; the limit is %d", len(desc), maxDescription)
	}
	s.Description = desc
	return s, true
}

// IsMarkdown reports whether a path names a markdown file, in any case.
func IsMarkdown(p string) bool { return strings.EqualFold(path.Ext(p), ".md") }

// frontmatter returns the YAML between a first line that is exactly "---"
// and the next line that is exactly "---", or a problem. Inside that block,
// any other line holding "---" (anywhere in it) or starting with "..." (a
// YAML document end) or "%" (a directive) is refused, and so is, anywhere in the file, a
// byte-order mark, a carriage return outside a CRLF line ending, or another
// character a YAML parser may read as a line break: the block checked is
// exactly one YAML document, whichever parser reads it next.
func frontmatter(data []byte) ([]byte, string) {
	text := strings.ReplaceAll(string(data), "\r\n", "\n")
	switch {
	case strings.Contains(text, "\ufeff"):
		return nil, "has a byte-order mark"
	case strings.ContainsAny(text, "\r\u0085\u2028\u2029"):
		return nil, "has a line break other than LF or CRLF"
	}
	lines := strings.Split(text, "\n")
	if lines[0] != "---" {
		return nil, "does not open with --- frontmatter"
	}
	for i := 1; i < len(lines); i++ {
		switch {
		case lines[i] == "---":
			return []byte(strings.Join(lines[1:i], "\n")), ""
		case strings.Contains(lines[i], "---"):
			return nil, "has a frontmatter line holding --- that isn't exactly ---"
		case strings.HasPrefix(lines[i], "..."):
			return nil, "has a frontmatter line starting with ... (a YAML document end)"
		case strings.HasPrefix(lines[i], "%"):
			return nil, "has a frontmatter line starting with % (a YAML directive)"
		}
	}
	return nil, "does not close its --- frontmatter"
}

// mcp decodes mcp.yaml strictly: an unknown key, at any level, or a
// repeated one is refused. A server with a url gets its own problem rather
// than the decoder's "unknown field": v1 reaches MCP servers only through the
// broker, whose policy and audit a direct URL would bypass.
func (l *loader) mcp(data []byte) MCP {
	var urls []string
	var raw struct {
		Servers map[string]map[string]any `json:"servers"`
	}
	if yaml.Unmarshal(data, &raw) == nil {
		for _, name := range sortedKeys(raw.Servers) {
			if _, ok := raw.Servers[name]["url"]; ok {
				urls = append(urls, name)
				l.add(MCPFile, "servers."+name+".url",
					"direct URLs are not supported; a server names a broker MCP server (broker: <name>)")
			}
		}
	}
	var m MCP
	if err := yaml.UnmarshalStrict(data, &m); err != nil {
		// The decoder stops at the first unknown field; when that is a url
		// already reported above, decode again without it to find the rest.
		if len(urls) == 0 || !strings.Contains(err.Error(), `unknown field "url"`) {
			l.add(MCPFile, "", "%v", err)
			return m
		}
		for _, name := range urls {
			delete(raw.Servers[name], "url")
		}
		cleaned, _ := yaml.Marshal(raw)
		m = MCP{}
		if err := yaml.UnmarshalStrict(cleaned, &m); err != nil {
			l.add(MCPFile, "", "%v", err)
		}
	}
	return m
}

// optional reads the manifest's optional block key by key. A key that names
// a top-level manifest field, or tier, is refused whatever the mode: a field
// that grants or limits authority is never optional, and one an older worker
// knows at the top level must stay there, where that worker checks it. A key
// outside OptionalKeys is refused under StrictOptional and otherwise ignored,
// as a persona ahead of its worker. It returns the block and the keys this
// worker doesn't act on, sorted.
func (l *loader) optional(raw map[string]json.RawMessage) (Optional, []string) {
	var o Optional
	var ignored []string
	top := manifestKeys()
	for _, key := range sortedKeys(raw) {
		field := "optional." + key
		// The decoder matches a field's name by Unicode case folding (Tools
		// is tools), so the check does too.
		if reservedOptionalKey(key, top) {
			l.add(ManifestFile, field, "is not an optional field: a persona field that grants or limits authority, and every field a worker checks at the top level, is set at the top level, never under optional")
			continue
		}
		// The block doesn't nest. Validating says so by name; a worker
		// ignores it as it ignores any key it doesn't know, as workers before
		// this check did, so a persona that loaded on the release before
		// still loads (#9721). Nothing reads an inner block either way.
		if strings.EqualFold(key, "optional") {
			if l.opts.StrictOptional {
				l.add(ManifestFile, field, "can't hold another optional block: the optional fields go directly under optional")
			} else {
				ignored = append(ignored, key)
			}
			continue
		}
		if !slices.Contains(OptionalKeys, key) {
			if l.opts.StrictOptional {
				l.add(ManifestFile, field, "is not a known optional field (%s); adding one is a deliberate change to persona.OptionalKeys",
					strings.Join(OptionalKeys, ", "))
			} else {
				ignored = append(ignored, key)
			}
			continue
		}
		switch key {
		case "maxOutputTokens":
			var n int
			if err := json.Unmarshal(raw[key], &n); err != nil || n < 1 {
				l.add(ManifestFile, field, "is not a positive whole number")
				continue
			}
			o.MaxOutputTokens = &n
		}
		if !slices.Contains(HonouredOptionalKeys, key) {
			ignored = append(ignored, key)
		}
	}
	return o, ignored
}

// reservedOptionalKey reports whether key names tier or a top-level manifest
// field, under the decoder's own match: Unicode case folding
// (strings.EqualFold), as encoding/json matches a key to a field.
func reservedOptionalKey(key string, top []string) bool {
	return strings.EqualFold(key, "tier") || slices.ContainsFunc(top, func(name string) bool { return strings.EqualFold(key, name) })
}

// manifestKeys are the top-level keys of persona.yaml, from Manifest's JSON
// names, so a field added there is refused under optional with no list to
// keep in step.
func manifestKeys() []string {
	var keys []string
	t := reflect.TypeOf(Manifest{})
	for i := range t.NumField() {
		name, _, _ := strings.Cut(t.Field(i).Tag.Get("json"), ",")
		if name != "" && name != "-" {
			keys = append(keys, name)
		}
	}
	return keys
}

func (l *loader) validateMCP(m MCP) {
	for _, name := range sortedKeys(m.Servers) {
		s := m.Servers[name]
		field := "servers." + name
		if !serverRE.MatchString(name) {
			l.add(MCPFile, field, "server name is not lowercase letters, digits, '-' and single '_'")
		} else if strings.Contains(name, "__") {
			l.add(MCPFile, field, "server name must not contain \"__\"")
		} else if slices.Contains(BuiltinTools, name) {
			l.add(MCPFile, field, "server name is a built-in tool name (%s); a tools entry could not tell them apart", strings.Join(BuiltinTools, ", "))
		} else if name == ReservedServer {
			l.add(MCPFile, field, "server name %q is reserved for the worker's own delegate server", ReservedServer)
		}
		switch {
		case s.Broker == "":
			l.add(MCPFile, field+".broker", "is required: a server names a broker MCP server")
		case !serverRE.MatchString(s.Broker):
			l.add(MCPFile, field+".broker", "%q is not a broker MCP server name", s.Broker)
		}
		seen := map[string]bool{}
		for i, t := range s.Include {
			f := fmt.Sprintf("%s.include[%d]", field, i)
			switch {
			case !mcpToolRE.MatchString(t):
				l.add(MCPFile, f, "%q is not an MCP tool name", t)
			case seen[t]:
				l.add(MCPFile, f, "%q repeats", t)
			}
			seen[t] = true
		}
	}
}

func (l *loader) validateManifest(m *Manifest, mcp MCP) {
	if m.APIVersion != APIVersion {
		l.add(ManifestFile, "apiVersion", "is %q; the supported version is %q", m.APIVersion, APIVersion)
	}
	if !nameRE.MatchString(m.Name) {
		l.add(ManifestFile, "name", "%q is not a DNS label", m.Name)
	}
	switch {
	case strings.TrimSpace(m.Description) == "":
		l.add(ManifestFile, "description", "is required")
	case len(m.Description) > maxDescription:
		l.add(ManifestFile, "description", "is %d bytes; the limit is %d", len(m.Description), maxDescription)
	}
	seen := map[string]bool{}
	for i, t := range m.Tools {
		field := fmt.Sprintf("tools[%d]", i)
		if seen[t] {
			l.add(ManifestFile, field, "%q repeats", t)
		}
		seen[t] = true
		if msg := checkTool(t, mcp); msg != "" {
			l.add(ManifestFile, field, "%s", msg)
		}
	}
	params := map[string]bool{}
	for i, p := range m.Parameters {
		field := fmt.Sprintf("parameters[%d]", i)
		switch {
		case !paramRE.MatchString(p.Name):
			l.add(ManifestFile, field+".name", "%q is not lowercase letters, digits and '_'", p.Name)
		case params[p.Name]:
			l.add(ManifestFile, field+".name", "%q repeats", p.Name)
		}
		params[p.Name] = true
	}
	for i, c := range m.Requires.Commands {
		if !commandRE.MatchString(c) {
			l.add(ManifestFile, fmt.Sprintf("requires.commands[%d]", i), "%q is not a command name", c)
		}
	}
	for _, h := range sortedKeys(m.Harness) {
		if !harnessRE.MatchString(h) {
			l.add(ManifestFile, "harness."+h, "is not a harness name")
		}
	}
	if m.Answer != nil {
		l.validateAnswer(*m.Answer)
	}
}

// The answer contract's bounds: enough for a persona's verdict lines, few
// and short enough that each is a line a person wrote, not a pattern.
const (
	maxAnswerOpenings     = 8
	maxAnswerOpeningBytes = 80
)

// validateAnswer checks an answer contract. Each opening is compared as the
// worker compares it (OpensAsDeclared), so one it could never match is
// refused here rather than refusing every answer at run time: empty, with
// surrounding space, an invisible character anywhere or a line break, holding
// emphasis, or starting with a quote mark.
func (l *loader) validateAnswer(a Answer) {
	switch {
	case len(a.OpensWith) == 0:
		l.add(ManifestFile, "answer.opensWith", "is required in answer and needs at least one opening")
	case len(a.OpensWith) > maxAnswerOpenings:
		l.add(ManifestFile, "answer.opensWith", "has %d openings; the limit is %d", len(a.OpensWith), maxAnswerOpenings)
	}
	seen := map[string]bool{}
	for i, o := range a.OpensWith {
		field := fmt.Sprintf("answer.opensWith[%d]", i)
		switch {
		case o == "":
			l.add(ManifestFile, field, "is empty")
		case len(o) > maxAnswerOpeningBytes:
			l.add(ManifestFile, field, "is %d bytes; the limit is %d", len(o), maxAnswerOpeningBytes)
		case strings.ContainsAny(o, "\r\n"):
			l.add(ManifestFile, field, "%q holds a line break; an opening is the start of one line", o)
		case strings.TrimSpace(o) != o:
			l.add(ManifestFile, field, "%q starts or ends with space, which the worker trims from the answer's line", o)
		case strings.ContainsAny(o, answerInvisibles):
			l.add(ManifestFile, field, "%q holds an invisible character (a byte-order mark or zero-width character), which an answer the model writes won't carry where the opening does", o)
		case strings.ContainsAny(o, "*_"):
			l.add(ManifestFile, field, "%q holds '*' or '_', which the worker drops from the answer's line", o)
		case strings.ContainsAny(o[:1], AnswerOpeningMarks) || strings.HasPrefix(o, "\u201c"):
			l.add(ManifestFile, field, "%q starts with a mark the worker drops from the answer's line (%s)", o, AnswerOpeningMarks)
		case seen[o]:
			l.add(ManifestFile, field, "%q repeats", o)
		}
		seen[o] = true
	}
}

// checkTool says what is wrong with one tools entry, or "".
func checkTool(t string, mcp MCP) string {
	if slices.Contains(BuiltinTools, t) {
		return ""
	}
	server, tool, scoped := strings.Cut(t, ".")
	s, ok := mcp.Servers[server]
	if !ok {
		return fmt.Sprintf("%q is neither a built-in tool (%s) nor a server in %s",
			t, strings.Join(BuiltinTools, ", "), MCPFile)
	}
	if scoped && len(s.Include) > 0 && !slices.Contains(s.Include, tool) {
		return fmt.Sprintf("%q names a tool outside servers.%s.include", t, server)
	}
	if scoped && !mcpToolRE.MatchString(tool) {
		return fmt.Sprintf("%q is not an MCP tool name", tool)
	}
	return ""
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// SortedServers returns the names of p's MCP servers in order.
func (p *Persona) SortedServers() []string { return sortedKeys(p.MCP.Servers) }
