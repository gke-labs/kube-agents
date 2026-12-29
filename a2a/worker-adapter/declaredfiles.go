package workeradapter

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"golang.org/x/sys/unix"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// Declared-part files (#10284). Some data parts the gateway puts on a
// submission are for a command the task runs, not for the model to read:
// scopeClusterSet is the whole per-project cluster set a split merge checks
// against. The adapter writes each such part, as an allowlisted entry's
// builder renders it from the origin envelope, to a fresh file before the
// model or the script starts, and names the file's path in an env var.
//
// Integrity: a builder is handed only the origin envelope, the submission
// the gateway published and the adapter fetched (fetchOrigin) before any
// model turn or script ran. Nothing later feeds it: not a steered or
// follow-up message, a tool result, a delegated child's result, or model
// output. The file is created with O_EXCL in a directory the adapter just
// made, so nothing the model writes can stand in for it, and a merge takes
// only the env var's path.
//
// Threat scope: the model runs in the same pod, likely as the same user. So
// this guards against relay mix-ups and model-typed lists, not a hostile
// agent in the pod. The file is made 0400 once written, and the run's
// directory 0500 once its files are, so a careless write, an in-place
// rewrite (sed -i) or a rename over the file fails while the run lasts. A
// process of the same uid can still chmod the directory back, and the model
// can set the variable itself when it runs the merge.

const (
	// EnvScopeClusterSetFile names the file holding the submission's
	// scopeClusterSet part (the part's value, as JSON), for a split merge's
	// --cluster-set. Set only when the origin carries a valid part.
	EnvScopeClusterSetFile = "KA_SCOPE_CLUSTER_SET_FILE"

	// EnvDeclaredFileRoot overrides where each run's directory is made;
	// DefaultDeclaredFileRoot is the default, the scratch mount the worker
	// empties after every task. A pod with no such directory (no scratch
	// mount) gets no files and no variables.
	EnvDeclaredFileRoot     = "A2A_DECLARED_FILE_ROOT"
	DefaultDeclaredFileRoot = "/scratch"

	// declaredDirPrefix starts each run's directory name (os.MkdirTemp,
	// 0700, a random suffix).
	declaredDirPrefix = "declared-"
	// declaredFileCreateMode is a file's mode while it is written, and
	// declaredFileMode once it is closed.
	declaredFileCreateMode = 0o600
	declaredFileMode       = 0o400
	// declaredDirSealedMode is a run's directory once its files are
	// written: nothing can be created in it or renamed into it, so a file
	// can't be replaced while the run lasts. declaredDirMode is restored
	// at the run's end so the directory can be removed.
	declaredDirSealedMode = 0o500
	declaredDirMode       = 0o700
)

// declaredScope is where an entry's variable is exported. There is no
// default: an entry names one or both, and validateDeclaredFiles refuses
// one that names neither.
type declaredScope uint8

const (
	// declaredScript: a script run's environment (runScript).
	declaredScript declaredScope = 1 << iota
	// declaredToolChildren: the harness's environment, which core-agent
	// hands, minus what the tool-child allowlist withholds, to every process
	// a turn starts: the shell tool, MCP stdio servers, hooks and sciontool
	// alike (core-agent's childenv.Environ). The harness can't tell its
	// shell from the rest.
	declaredToolChildren

	declaredScopeAll = declaredScript | declaredToolChildren
)

// declaredFiles is the allowlist. A part no entry builds from is ignored.
var declaredFiles = []declaredFile{
	{name: "scope-cluster-set.json", env: EnvScopeClusterSetFile, scope: declaredToolChildren | declaredScript, profiles: declaredFileProfiles, build: scopeClusterSetFile},
}

// declaredFileProfiles are the profiles the scopeClusterSet entry is held
// to, for tool children and scripts alike: the shipped fleet-audit profile,
// whose MCP servers are all the worker's own. The name is the AgentProfile's, as the
// operator renders it into the pod (PROFILE), not anything a task or the
// model says. A user can still make an AgentProfile of the same name, so a
// turn must also run only shipped MCP servers (declaredFileShippedMCPServers).
//
// Only fleet-audit, the one whose name the chart reserves
// (charts/kube-agents/templates/profiles.yaml's reserved list), so a
// profiles.custom entry can't take it (TestDeclaredFileProfilesAreReservedByTheChart).
// fleet-audit-project joins with #6667 part 2, a parent delegating a project
// child: until then it can't take a delegating turn, and the gateway attaches
// scopeClusterSet only where the page goes, so the name would do nothing.
// Whoever adds it reserves it in the chart too, or that test fails.
var declaredFileProfiles = map[string]bool{"fleet-audit": true}

// declaredFileShippedMCPServers are the MCP servers, by name, that the image
// ships and a turn may run while its tool children get a declared file: the
// worker's own delegate server (persona.ReservedServer, which no persona may
// declare). A turn with any other server, a broker relay to an external
// server included, gets none.
var declaredFileShippedMCPServers = []string{persona.ReservedServer}

// declaredFile is one allowlisted entry: the file's name in the run's
// directory, the variable naming its path, where that variable goes, the
// profiles whose runs get it, and the builder that renders the file from
// the origin envelope, or says there is nothing to write. A nil profiles
// set restricts nothing, which only a script-only entry may have: a
// tool-children entry reaches other processes, so it names its profiles.
type declaredFile struct {
	name     string
	env      string
	scope    declaredScope
	profiles map[string]bool
	build    func(origin *lib.Envelope) ([]byte, bool)
}

// allows reports whether a run of profile gets e.
func (e declaredFile) allows(profile string) bool {
	return e.profiles == nil || e.profiles[profile]
}

// validateDeclaredFiles holds each entry to a plain file name, an env name,
// a builder and a known, non-empty scope, with no name used twice. A
// tool-children entry's variable must pass the tool-child allowlist, or it
// never arrives, and the entry must name its profiles; a script-only
// entry's must be withheld from tool children, so it can't reach them by
// way of the pod's environment.
func validateDeclaredFiles(entries []declaredFile) error {
	names, envs := map[string]bool{}, map[string]bool{}
	for _, e := range entries {
		switch {
		case e.scope == 0:
			return fmt.Errorf("declared file %q has no scope: name script, tool children, or both", e.name)
		case e.scope&^declaredScopeAll != 0:
			return fmt.Errorf("declared file %q has an unknown scope %b", e.name, e.scope)
		case !plainFileName(e.name):
			return fmt.Errorf("declared file name %q is not a plain file name", e.name)
		case e.env == "":
			return fmt.Errorf("declared file %q names no variable", e.name)
		case e.build == nil:
			return fmt.Errorf("declared file %q has no builder", e.name)
		case names[e.name] || envs[e.env]:
			return fmt.Errorf("declared file %q or its variable %s is listed twice", e.name, e.env)
		case e.scope&declaredToolChildren != 0 && Withheld(e.env):
			return fmt.Errorf("declared file %q is for tool children, but the tool-child allowlist withholds %s", e.name, e.env)
		case e.scope&declaredToolChildren == 0 && !Withheld(e.env):
			return fmt.Errorf("declared file %q is script-only, but tool children would get %s", e.name, e.env)
		case e.scope&declaredToolChildren != 0 && len(e.profiles) == 0:
			return fmt.Errorf("declared file %q is for tool children, which reach other processes, but names no profiles", e.name)
		}
		names[e.name], envs[e.env] = true, true
	}
	return nil
}

// plainFileName reports whether name names a file directly in a directory.
func plainFileName(name string) bool {
	return name != "" && name != "." && name != ".." && !strings.ContainsAny(name, "/\x00")
}

// scopeClusterSetFile is the origin's scopeClusterSet part, as the part's
// value in canonical JSON, and false when it has none, an invalid one, or
// two.
func scopeClusterSetFile(origin *lib.Envelope) ([]byte, bool) {
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		return nil, false
	}
	set, ok, err := lib.ScopeClusterSetOf(m.Parts)
	if !ok || err != nil {
		return nil, false
	}
	raw, err := json.Marshal(set)
	if err != nil {
		return nil, false
	}
	return raw, true
}

// onDeclaredFileWritten, when set (tests only), runs after a declared
// file's bytes are written, and its error fails the write.
var onDeclaredFileWritten func() error

// writeDeclaredFile writes data to a new file name in dir, a private
// directory the adapter just made, and returns its path. The directory is
// opened without following a symlink at any component and must be the
// worker's own, granting nothing to group or others (openPrivateDir). The
// file is created O_EXCL|O_NOFOLLOW, mode 0600, so an existing name or a
// symlink is refused; once written it is made 0400 through the descriptor
// it was written through, so the mode lands on that inode, and then
// closed. On any error the file it created is removed.
func writeDeclaredFile(dir, name string, data []byte) (path string, err error) {
	if !plainFileName(name) {
		return "", fmt.Errorf("declared file name %q is not a plain file name", name)
	}
	dirfd, err := openPrivateDir(dir, false)
	if err != nil {
		return "", err
	}
	defer unix.Close(dirfd)
	fd, err := unix.Openat(dirfd, name, unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_NOFOLLOW|unix.O_CLOEXEC, declaredFileCreateMode)
	if err != nil {
		return "", fmt.Errorf("%s: %w", name, err)
	}
	defer func() {
		if err != nil {
			_ = unix.Unlinkat(dirfd, name, 0)
		}
	}()
	f := os.NewFile(uintptr(fd), name) // #nosec G115 -- a descriptor Openat just returned
	_, werr := f.Write(data)
	if werr == nil && onDeclaredFileWritten != nil {
		werr = onDeclaredFileWritten()
	}
	if werr == nil {
		werr = f.Chmod(declaredFileMode)
	}
	if err := errors.Join(werr, f.Close()); err != nil {
		return "", fmt.Errorf("%s: %w", name, err)
	}
	return filepath.Join(dir, name), nil
}

// sealDeclaredDir makes dir, opened as writeDeclaredFile opens it,
// read-only to the worker (declaredDirSealedMode) through its descriptor.
func sealDeclaredDir(dir string) error {
	fd, err := openPrivateDir(dir, false)
	if err != nil {
		return err
	}
	err = unix.Fchmod(fd, declaredDirSealedMode)
	return errors.Join(err, unix.Close(fd))
}

// declaredFileRoot is where a run's directory is made.
func declaredFileRoot() string {
	if d := os.Getenv(EnvDeclaredFileRoot); d != "" {
		return d
	}
	return DefaultDeclaredFileRoot
}

// openDeclaredFiles writes one run's declared files: each entry in scope
// that allows profile and whose builder accepts origin, in a fresh 0700 directory of the run's own
// under declaredFileRoot. It returns the NAME=path entries for the files it
// wrote, and the close that removes the directory when the run ends,
// logging a removal that fails. Nothing to write makes no directory; an
// entry that can't be written is logged and not named, so no variable ever
// names a file that isn't there.
func openDeclaredFiles(entries []declaredFile, origin *lib.Envelope, scope declaredScope, profile string, log *slog.Logger) ([]string, func()) {
	type built struct {
		e    declaredFile
		data []byte
	}
	var todo []built
	for _, e := range entries {
		if e.scope&scope == 0 || !e.allows(profile) {
			continue
		}
		if data, ok := e.build(origin); ok {
			todo = append(todo, built{e, data})
		}
	}
	if len(todo) == 0 {
		return nil, func() {}
	}
	dir, err := os.MkdirTemp(declaredFileRoot(), declaredDirPrefix)
	if err != nil {
		log.Warn("could not make the run's declared-file directory; its declared files are left unset", "err", err)
		return nil, func() {}
	}
	closeDir := func() {
		err := os.Chmod(dir, declaredDirMode) // #nosec G302 -- a directory needs its search bit; 0700 is owner-only and the directory is about to be removed
		if rerr := os.RemoveAll(dir); rerr != nil || err != nil {
			log.Warn("could not remove the run's declared-file directory", "dir", dir, "err", errors.Join(err, rerr))
		}
	}
	var env []string
	for _, b := range todo {
		path, err := writeDeclaredFile(dir, b.e.name, b.data)
		if err != nil {
			log.Warn("could not write a declared file; its variable is left unset", "file", b.e.name, "err", err)
			continue
		}
		env = append(env, b.e.env+"="+path)
	}
	// Sealed through the directory's own descriptor. A directory that can't
	// be sealed exports nothing.
	if err := sealDeclaredDir(dir); err != nil {
		log.Warn("could not seal the run's declared-file directory; its declared files are left unset", "err", err)
		closeDir()
		return nil, func() {}
	}
	return env, closeDir
}

// withDeclaredEnv is the harness env base (the process's own when nil)
// with every entry's variable dropped, whatever its scope, so neither the
// pod's environment nor an earlier turn can name a file, and the run's own
// files added.
func withDeclaredEnv(entries []declaredFile, base, files []string) []string {
	if base == nil {
		base = os.Environ()
	}
	out := slices.DeleteFunc(slices.Clone(base), func(kv string) bool {
		name, _, _ := strings.Cut(kv, "=")
		return slices.ContainsFunc(entries, func(e declaredFile) bool { return e.env == name })
	})
	return append(out, files...)
}

// delegatesWithTargets reports whether ds, the turn's delegate server as
// turnDelegateServer built it, is there and carries the submission's
// delegateTargets: the turn delegates.
func delegatesWithTargets(ds *persona.MCPServer) bool {
	return ds != nil && ds.Env[EnvDelegateTargets] != ""
}

// declaredToolChildrenRefusal is why a turn's tool children get no declared
// file, whatever the entry, or "" when they may: the turn delegates
// (delegatesWithTargets), and every MCP server it runs (the persona's, then
// the delegate server, as coreAgentTurnMCP lists them) is a shipped one,
// each named once. Each entry's own profiles are checked besides
// (declaredFile.allows).
func declaredToolChildrenRefusal(ds *persona.MCPServer, personaMCP []persona.MCPServer) string {
	if !delegatesWithTargets(ds) {
		return "the turn does not delegate"
	}
	seen := map[string]bool{}
	for _, s := range coreAgentTurnMCP(personaMCP, ds) {
		if !slices.Contains(declaredFileShippedMCPServers, s.Name) || seen[s.Name] {
			return fmt.Sprintf("the turn runs MCP server %q, which is not one the image ships", s.Name)
		}
		seen[s.Name] = true
	}
	return ""
}

// wouldDeclare reports whether origin carries a part an entry in scope that
// allows profile would write, so a refusal is logged only where it costs a
// file.
func wouldDeclare(entries []declaredFile, origin *lib.Envelope, scope declaredScope, profile string) bool {
	for _, e := range entries {
		if e.scope&scope != 0 && e.allows(profile) {
			if _, ok := e.build(origin); ok {
				return true
			}
		}
	}
	return false
}
