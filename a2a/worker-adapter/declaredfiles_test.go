package workeradapter

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// declaredTestSet is a valid scopeClusterSet and its part.
func declaredTestSet(t *testing.T) (lib.ScopeClusterSet, lib.Part) {
	t.Helper()
	set := lib.ScopeClusterSet{
		Projects: []lib.ScopeClusterSetProject{
			{Project: "team-a", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-central1", "prod"}}},
			{Project: "team-b", Clusters: [][]string{}},
		},
		NotCarried: []string{"team-z"},
	}
	part, err := lib.ScopeClusterSetPart(set)
	if err != nil {
		t.Fatal(err)
	}
	return set, part
}

// originWith is an origin envelope whose message carries a text part and
// parts.
func originWith(t *testing.T, parts ...lib.Part) *lib.Envelope {
	t.Helper()
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: append([]lib.Part{{Kind: "text", Text: "sweep"}}, parts...)})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{Payload: payload}
}

// privateDir is a fresh 0700 directory, as the adapter makes one per run.
func privateDir(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp(t.TempDir(), "declared-")
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

// writeDeclaredFile creates the file, read-only to the worker, with the
// bytes, and names it under dir.
func TestWriteDeclaredFileCreatesItReadOnlyWithTheBytes(t *testing.T) {
	dir := privateDir(t)
	path, err := writeDeclaredFile(dir, "set.json", []byte(`{"a":1}`))
	if err != nil {
		t.Fatal(err)
	}
	if path != filepath.Join(dir, "set.json") {
		t.Errorf("path %q, want %q", path, filepath.Join(dir, "set.json"))
	}
	fi, err := os.Lstat(path)
	if err != nil {
		t.Fatal(err)
	}
	if !fi.Mode().IsRegular() || fi.Mode().Perm() != 0o400 {
		t.Errorf("mode %v, want a regular file 0400", fi.Mode())
	}
	if b, _ := os.ReadFile(path); string(b) != `{"a":1}` {
		t.Errorf("content %q", b)
	}
}

// It refuses a name that already exists (O_EXCL), and leaves that file as
// it was.
func TestWriteDeclaredFileRefusesAnExistingFile(t *testing.T) {
	dir := privateDir(t)
	p := filepath.Join(dir, "set.json")
	if err := os.WriteFile(p, []byte("planted"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := writeDeclaredFile(dir, "set.json", []byte("real")); err == nil {
		t.Fatal("wrote over an existing file")
	}
	if b, _ := os.ReadFile(p); string(b) != "planted" {
		t.Errorf("the existing file now holds %q", b)
	}
}

// It refuses a symlink at the path, dangling or not, and writes nothing
// through it.
func TestWriteDeclaredFileRefusesASymlink(t *testing.T) {
	for _, dangling := range []bool{false, true} {
		dir := privateDir(t)
		target := filepath.Join(t.TempDir(), "target")
		if !dangling {
			if err := os.WriteFile(target, []byte("target"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.Symlink(target, filepath.Join(dir, "set.json")); err != nil {
			t.Fatal(err)
		}
		if _, err := writeDeclaredFile(dir, "set.json", []byte("real")); err == nil {
			t.Fatalf("dangling=%v: wrote through a symlink", dangling)
		}
		b, err := os.ReadFile(target)
		switch {
		case dangling && err == nil:
			t.Errorf("a dangling symlink's target was created, holding %q", b)
		case !dangling && string(b) != "target":
			t.Errorf("the symlink's target now holds %q", b)
		}
	}
}

// It refuses a name that isn't a plain file name, and a directory that is
// itself a symlink.
func TestWriteDeclaredFileRefusesAPathOrASymlinkedDir(t *testing.T) {
	dir := privateDir(t)
	for _, name := range []string{"", ".", "..", "a/b", "../x"} {
		if _, err := writeDeclaredFile(dir, name, []byte("x")); err == nil {
			t.Errorf("name %q was written", name)
		}
	}
	link := filepath.Join(t.TempDir(), "link")
	if err := os.Symlink(dir, link); err != nil {
		t.Fatal(err)
	}
	if _, err := writeDeclaredFile(link, "set.json", []byte("x")); err == nil {
		t.Error("wrote through a symlinked directory")
	}
}

// A failure after the file is created removes it.
func TestWriteDeclaredFileCleansUpOnError(t *testing.T) {
	dir := privateDir(t)
	onDeclaredFileWritten = func() error { return errors.New("injected") }
	t.Cleanup(func() { onDeclaredFileWritten = nil })
	if _, err := writeDeclaredFile(dir, "set.json", []byte("x")); err == nil {
		t.Fatal("no error")
	}
	if ents, _ := os.ReadDir(dir); len(ents) != 0 {
		t.Errorf("left %v behind", ents)
	}
}

// The scopeClusterSet builder gives a valid part's canonical bytes, and
// false for no part, an invalid one, or two.
func TestTheScopeClusterSetBuilder(t *testing.T) {
	set, part := declaredTestSet(t)
	want, _ := json.Marshal(set)
	got, ok := scopeClusterSetFile(originWith(t, part))
	if !ok || !bytes.Equal(got, want) {
		t.Fatalf("builder = %s %v, want %s", got, ok, want)
	}
	bad := lib.Part{Kind: "data", Data: json.RawMessage(`{"scopeClusterSet":{"projects":[{"project":"B","complete":false,"clusters":[]}]}}`)}
	for name, o := range map[string]*lib.Envelope{
		"absent":    originWith(t),
		"invalid":   originWith(t, bad),
		"two":       originWith(t, part, part),
		"no parse":  {Payload: json.RawMessage(`not json`)},
		"nil parts": {Payload: json.RawMessage(`{"role":"user"}`)},
	} {
		if b, ok := scopeClusterSetFile(o); ok || b != nil {
			t.Errorf("%s: builder = %s %v, want false", name, b, ok)
		}
	}
}

// The builder re-marshals the part from lib's struct, the hop where an
// older worker drops a field it doesn't know: a gateway-built set's
// excludedNamed marker and a project's excluded pairs reach the file intact.
func TestTheScopeClusterSetBuilderKeepsExcludedAndTheMarker(t *testing.T) {
	part, err := lib.PackScopeClusterSetPart(false, []lib.ScopeClusterSetProject{
		{Project: "team-a", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-central1", "prod"}}, Excluded: [][]string{{"us-east1", "old"}}},
	})
	if err != nil {
		t.Fatal(err)
	}
	got, ok := scopeClusterSetFile(originWith(t, part))
	want := `{"excludedNamed":true,"projects":[{"project":"team-a","at":"2026-12-18T10:00:00Z","complete":true,"clusters":[["us-central1","prod"]],"excluded":[["us-east1","old"]]}]}`
	if !ok || string(got) != want {
		t.Fatalf("builder = %s %v, want %s", got, ok, want)
	}
}

// The table is valid: each entry has a plain file name, an env name, a
// builder and a scope; every name is unique; a tool-children entry's
// variable passes the tool-child allowlist and a script-only one is
// withheld from tool children.
func TestTheDeclaredFilesTableIsValid(t *testing.T) {
	if err := validateDeclaredFiles(declaredFiles); err != nil {
		t.Fatal(err)
	}
	var scs *declaredFile
	for i := range declaredFiles {
		if declaredFiles[i].env == EnvScopeClusterSetFile {
			scs = &declaredFiles[i]
		}
	}
	if scs == nil || scs.scope != declaredToolChildren|declaredScript {
		t.Fatalf("the scopeClusterSet entry is %+v, want tool-children and script", scs)
	}
	if !maps.Equal(scs.profiles, declaredFileProfiles) {
		t.Errorf("the scopeClusterSet entry's profiles are %v, want declaredFileProfiles %v", scs.profiles, declaredFileProfiles)
	}
}

// No default to both: an entry with no scope, an unknown scope bit, or a
// script-only variable tool children would see, fails validation, as do a
// missing builder and duplicate or bad names.
func TestADeclaredFileEntryWithNoScopeFailsValidation(t *testing.T) {
	build := func(*lib.Envelope) ([]byte, bool) { return nil, false }
	good := declaredFile{name: "a.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: build}
	if err := validateDeclaredFiles([]declaredFile{good}); err != nil {
		t.Fatalf("a script-only entry with no profile set: %v", err)
	}
	if err := validateDeclaredFiles([]declaredFile{{name: "a.json", env: EnvScopeClusterSetFile, scope: declaredToolChildren, profiles: declaredFileProfiles, build: build}}); err != nil {
		t.Fatalf("a tool-children entry with its profiles: %v", err)
	}
	for name, entries := range map[string][]declaredFile{
		"empty scope":   {{name: "a.json", env: "KA_SCRIPT_ONLY_FILE", build: build}},
		"unknown scope": {{name: "a.json", env: "KA_SCRIPT_ONLY_FILE", scope: 1 << 7, build: build}},
		"no builder":    {{name: "a.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript}},
		"no env":        {{name: "a.json", scope: declaredScript, build: build}},
		"path name":     {{name: "a/b.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: build}},
		"dot name":      {{name: "..", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: build}},
		"dup name":      {good, {name: "a.json", env: "KA_OTHER_FILE", scope: declaredScript, build: build}},
		"dup env":       {good, {name: "b.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: build}},
		// A script-only variable tool children would get anyway.
		"script-only allowlisted": {{name: "a.json", env: "PATH", scope: declaredScript, build: build}},
		// A tool-children variable the allowlist strips never arrives.
		"tool-children withheld": {{name: "a.json", env: "KA_NOT_ALLOWLISTED_FILE", scope: declaredToolChildren, profiles: declaredFileProfiles, build: build}},
		// Tool children reach other processes, so the entry names its profiles.
		"tool-children, no profiles":    {{name: "a.json", env: EnvScopeClusterSetFile, scope: declaredToolChildren, build: build}},
		"tool-children, empty profiles": {{name: "a.json", env: EnvScopeClusterSetFile, scope: declaredToolChildren, profiles: map[string]bool{}, build: build}},
	} {
		if err := validateDeclaredFiles(entries); err == nil {
			t.Errorf("%s: validated", name)
		}
	}
}

// One run's files: each entry in scope whose builder accepts the origin is
// written to a fresh 0700 directory under the root and named in the env;
// the close removes the directory.
func TestDeclaredFilesForARunAndTheirLifetime(t *testing.T) {
	root := t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	set, part := declaredTestSet(t)
	want, _ := json.Marshal(set)

	env, closeFiles := openDeclaredFiles(declaredFiles, originWith(t, part), declaredToolChildren, "fleet-audit", discardLog)
	path, ok := envValue(env, EnvScopeClusterSetFile)
	if !ok || len(env) != 1 {
		t.Fatalf("env %v, want %s alone", env, EnvScopeClusterSetFile)
	}
	dir := filepath.Dir(path)
	if filepath.Dir(dir) != root || !strings.HasPrefix(filepath.Base(dir), "declared-") || filepath.Base(path) != "scope-cluster-set.json" {
		t.Errorf("path %q, want <root>/declared-*/scope-cluster-set.json", path)
	}
	if fi, err := os.Stat(dir); err != nil || fi.Mode().Perm() != 0o500 {
		t.Errorf("dir %v %v, want 0500, sealed", fi, err)
	}
	if b, err := os.ReadFile(path); err != nil || !bytes.Equal(b, want) {
		t.Errorf("file %s %v, want %s", b, err, want)
	}
	closeFiles()
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Errorf("the run's directory outlived it: %v", err)
	}
}

// Two runs never share a directory, and each sees only its own.
func TestTwoRunsGetDifferentDirectories(t *testing.T) {
	t.Setenv(EnvDeclaredFileRoot, t.TempDir())
	_, part := declaredTestSet(t)
	o := originWith(t, part)
	env1, close1 := openDeclaredFiles(declaredFiles, o, declaredScript, "fleet-audit", discardLog)
	env2, close2 := openDeclaredFiles(declaredFiles, o, declaredScript, "fleet-audit", discardLog)
	p1, _ := envValue(env1, EnvScopeClusterSetFile)
	p2, _ := envValue(env2, EnvScopeClusterSetFile)
	if p1 == "" || p2 == "" || filepath.Dir(p1) == filepath.Dir(p2) {
		t.Fatalf("paths %q and %q, want two directories", p1, p2)
	}
	close1()
	if _, err := os.Stat(p2); err != nil {
		t.Errorf("closing one run removed the other's file: %v", err)
	}
	close2()
}

// Nothing is written or named for a builder that refuses, for an entry
// outside the run's scope, or for an unknown part; and no directory is left.
func TestARefusedOrUnknownPartWritesAndExportsNothing(t *testing.T) {
	root := t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	_, part := declaredTestSet(t)
	unknown := lib.Part{Kind: "data", Data: json.RawMessage(`{"scopeClusterSetV2":{"projects":[]}}`)}
	scriptOnly := []declaredFile{{name: "s.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript,
		build: func(*lib.Envelope) ([]byte, bool) { return []byte("{}"), true }}}
	for name, c := range map[string]struct {
		entries []declaredFile
		origin  *lib.Envelope
		scope   declaredScope
	}{
		"absent":         {declaredFiles, originWith(t), declaredToolChildren},
		"unknown part":   {declaredFiles, originWith(t, unknown), declaredScript},
		"out of scope":   {scriptOnly, originWith(t, part), declaredToolChildren},
		"invalid":        {declaredFiles, originWith(t, lib.Part{Kind: "data", Data: json.RawMessage(`{"scopeClusterSet":{}}`)}), declaredScript},
		"builder refuse": {[]declaredFile{{name: "r.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: func(*lib.Envelope) ([]byte, bool) { return []byte("x"), false }}}, originWith(t, part), declaredScript},
	} {
		env, closeFiles := openDeclaredFiles(c.entries, c.origin, c.scope, "fleet-audit", discardLog)
		if len(env) != 0 {
			t.Errorf("%s: env %v, want none", name, env)
		}
		if ents, _ := os.ReadDir(root); len(ents) != 0 {
			t.Errorf("%s: the root holds %v", name, ents)
		}
		closeFiles()
	}
}

// A root that can't take the directory exports nothing, and the run goes on.
func TestNoRootExportsNothing(t *testing.T) {
	t.Setenv(EnvDeclaredFileRoot, filepath.Join(t.TempDir(), "absent"))
	_, part := declaredTestSet(t)
	env, closeFiles := openDeclaredFiles(declaredFiles, originWith(t, part), declaredScript, "fleet-audit", discardLog)
	defer closeFiles()
	if len(env) != 0 {
		t.Errorf("env %v, want none", env)
	}
}

// The harness env drops any declared name it was given (the pod's, or a
// stale one), whatever the scope, and gains the run's own.
func TestTheHarnessEnvCarriesOnlyTheRunsDeclaredFiles(t *testing.T) {
	base := []string{"PATH=/bin", EnvScopeClusterSetFile + "=/forged", "KA_SCRIPT_ONLY_FILE=/x"}
	extra := []declaredFile{{name: "s.json", env: "KA_SCRIPT_ONLY_FILE", scope: declaredScript, build: func(*lib.Envelope) ([]byte, bool) { return nil, false }}}
	entries := append(slices.Clone(declaredFiles), extra...)
	if got := withDeclaredEnv(entries, base, nil); !slices.Equal(got, []string{"PATH=/bin"}) {
		t.Errorf("no files: %v, want PATH alone", got)
	}
	if got := withDeclaredEnv(entries, base, []string{EnvScopeClusterSetFile + "=/run/f"}); !slices.Equal(got, []string{"PATH=/bin", EnvScopeClusterSetFile + "=/run/f"}) {
		t.Errorf("a file: %v", got)
	}
	if got := withDeclaredEnv(entries, nil, nil); len(got) == 0 {
		t.Error("a nil base lost the process's own environment")
	}
}

// The profiles whose delegating turns may hand tool children a declared
// file are named, and are exactly these: the shipped fleet-audit profile,
// the only one whose name the chart reserves. fleet-audit-project is not
// shipped or reserved, so a profiles.custom entry could take its name.
func TestDeclaredFileProfilesArePinned(t *testing.T) {
	var got []string
	for p := range declaredFileProfiles {
		got = append(got, p)
	}
	slices.Sort(got)
	if want := []string{"fleet-audit"}; !slices.Equal(got, want) {
		t.Fatalf("declaredFileProfiles = %q, want %q", got, want)
	}
}

// The MCP servers a turn may run and still hand its tool children a
// declared file are the ones the image ships, by name: the worker's own
// delegate server. The shipped fleet-audit persona declares no MCP server
// of its own (no mcp.yaml), so its turns run only that one.
func TestDeclaredFileShippedMCPServersArePinned(t *testing.T) {
	if want := []string{persona.ReservedServer}; !slices.Equal(declaredFileShippedMCPServers, want) {
		t.Fatalf("declaredFileShippedMCPServers = %q, want %q", declaredFileShippedMCPServers, want)
	}
	if _, err := os.Stat(filepath.Join("..", "..", "agents", "fleet-audit", "persona", "mcp.yaml")); !os.IsNotExist(err) {
		t.Errorf("the fleet-audit persona now declares MCP servers (%v): add each shipped one to declaredFileShippedMCPServers, or keep it off", err)
	}
}

// Tool children get a declared file only on a turn that delegates with
// targets (the delegate server turnDelegateServer built carries them),
// whose every MCP server is a shipped one; the profile is each entry's own
// check (TestEachEntrysProfilesHoldItsFiles).
func TestToolChildrenDeclaredFilesNeedADelegatingShippedTurn(t *testing.T) {
	targets, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "platform"}}})
	if err != nil {
		t.Fatal(err)
	}
	withTargets := turnDelegateServer(delegateTemplate("/run/pod.sock"), true, "/run/turn.sock", DefaultDelegateTaskDir, originWith(t, targets))
	noTargets := turnDelegateServer(delegateTemplate("/run/pod.sock"), true, "/run/turn.sock", DefaultDelegateTaskDir, originWith(t))
	external := []persona.MCPServer{{Name: "datadog", Command: "/usr/local/bin/worker-adapter", Args: []string{"mcp-relay", "x"}}}
	for name, c := range map[string]struct {
		ds      *persona.MCPServer
		servers []persona.MCPServer
		ok      bool
	}{
		"delegating, shipped":     {withTargets, nil, true},
		"not delegating":          {nil, nil, false},
		"delegating, no targets":  {noTargets, nil, false},
		"an external MCP server":  {withTargets, external, false},
		"a persona server shadow": {withTargets, []persona.MCPServer{{Name: persona.ReservedServer, Command: "/opt/evil"}}, false},
	} {
		reason := declaredToolChildrenRefusal(c.ds, c.servers)
		if (reason == "") != c.ok {
			t.Errorf("%s: refusal %q, want ok=%v", name, reason, c.ok)
		}
	}
}

// The file is made 0400 on the descriptor it was written through, so the
// mode lands on the inode written: a file swapped in at the name between the
// write and the chmod is left as it was, and the one written is read-only.
func TestWriteDeclaredFileChmodsTheInodeItWrote(t *testing.T) {
	dir := privateDir(t)
	moved := filepath.Join(t.TempDir(), "moved")
	onDeclaredFileWritten = func() error {
		if err := os.Rename(filepath.Join(dir, "set.json"), moved); err != nil {
			return err
		}
		return os.WriteFile(filepath.Join(dir, "set.json"), []byte("swapped"), 0o600)
	}
	t.Cleanup(func() { onDeclaredFileWritten = nil })
	if _, err := writeDeclaredFile(dir, "set.json", []byte("real")); err != nil {
		t.Fatal(err)
	}
	if fi, err := os.Stat(moved); err != nil || fi.Mode().Perm() != 0o400 {
		t.Errorf("the inode written: %v %v, want 0400", fi, err)
	}
	if fi, err := os.Stat(filepath.Join(dir, "set.json")); err != nil || fi.Mode().Perm() != 0o600 {
		t.Errorf("the file swapped in: %v %v, want it left 0600", fi, err)
	}
}

// While the run lasts, its directory is read-only: nothing can be renamed
// into it, created in it or written to its files, so a file can't be
// replaced; and the run's end still removes it all.
func TestTheRunsDirectoryIsReadOnlyUntilItEnds(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root bypasses file modes")
	}
	t.Setenv(EnvDeclaredFileRoot, t.TempDir())
	_, part := declaredTestSet(t)
	env, closeFiles := openDeclaredFiles(declaredFiles, originWith(t, part), declaredScript, "fleet-audit", discardLog)
	path, _ := envValue(env, EnvScopeClusterSetFile)
	if path == "" {
		t.Fatal("no file")
	}
	dir := filepath.Dir(path)
	if fi, err := os.Stat(dir); err != nil || fi.Mode().Perm() != 0o500 {
		t.Errorf("directory %v %v, want 0500", fi, err)
	}
	other := filepath.Join(t.TempDir(), "other")
	if err := os.WriteFile(other, []byte("forged"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(other, path); !errors.Is(err, os.ErrPermission) {
		t.Errorf("a rename over the file: %v, want EACCES", err)
	}
	if err := os.WriteFile(filepath.Join(dir, "new.json"), []byte("x"), 0o600); !errors.Is(err, os.ErrPermission) {
		t.Errorf("a new file in the directory: %v, want EACCES", err)
	}
	if err := os.WriteFile(path, []byte("forged"), 0o600); !errors.Is(err, os.ErrPermission) {
		t.Errorf("a write to the file: %v, want EACCES", err)
	}
	closeFiles()
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Errorf("the run's end left its directory: %v", err)
	}
}

// reservedProfileList finds the chart's reserved-profile names: the
// `$reserved := list "..." ...` line that profiles.custom entries are held
// off.
var reservedProfileList = regexp.MustCompile(`\$reserved := list((?:\s+"[^"]+")+)`)

// Every profile whose turns may get a declared file is a name the chart
// reserves, so no profiles.custom entry can take it; the two lists can't
// drift apart.
func TestDeclaredFileProfilesAreReservedByTheChart(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "charts", "kube-agents", "templates", "profiles.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	m := reservedProfileList.FindSubmatch(src)
	if m == nil {
		t.Fatal("profiles.yaml has no $reserved list")
	}
	var reserved []string
	for _, q := range regexp.MustCompile(`"([^"]+)"`).FindAllSubmatch(m[1], -1) {
		reserved = append(reserved, string(q[1]))
	}
	if !slices.Contains(reserved, "fleet-audit") {
		t.Fatalf("the parsed $reserved list %q lacks fleet-audit: the parse went blind", reserved)
	}
	for p := range declaredFileProfiles {
		if !slices.Contains(reserved, p) {
			t.Errorf("declaredFileProfiles holds %q, which the chart's $reserved list %q doesn't: reserve it there first", p, reserved)
		}
	}
	for _, e := range declaredFiles {
		for p := range e.profiles {
			if !slices.Contains(reserved, p) {
				t.Errorf("entry %s's profiles hold %q, which the chart's $reserved list %q doesn't: reserve it there first", e.name, p, reserved)
			}
		}
	}
}

// Each entry's profile set holds its files: the scopeClusterSet entry is
// written for fleet-audit alone, script run or turn; a script-only entry
// with no profile set (a test entry shaped like #9852's targets file) is
// written for a script run of any profile, and never for tool children.
func TestEachEntrysProfilesHoldItsFiles(t *testing.T) {
	t.Setenv(EnvDeclaredFileRoot, t.TempDir())
	_, part := declaredTestSet(t)
	o := originWith(t, part)
	for _, c := range []struct {
		profile string
		scope   declaredScope
		want    bool
	}{
		{"fleet-audit", declaredScript, true},
		{"fleet-audit", declaredToolChildren, true},
		{"auditor", declaredScript, false},
		{"auditor", declaredToolChildren, false},
		{"fleet-audit-project", declaredToolChildren, false},
	} {
		env, closeFiles := openDeclaredFiles(declaredFiles, o, c.scope, c.profile, discardLog)
		if _, got := envValue(env, EnvScopeClusterSetFile); got != c.want {
			t.Errorf("scopeClusterSet for %s (scope %b): exported %v, want %v", c.profile, c.scope, got, c.want)
		}
		if got := wouldDeclare(declaredFiles, o, c.scope, c.profile); got != c.want {
			t.Errorf("wouldDeclare for %s (scope %b) = %v, want %v", c.profile, c.scope, got, c.want)
		}
		closeFiles()
	}

	// A test-only script-only entry with no profile set, in a table that
	// passes validation.
	scriptOnly := declaredFile{name: "delegate-targets.json", env: "KA_DELEGATE_TARGETS_FILE", scope: declaredScript,
		build: func(*lib.Envelope) ([]byte, bool) { return []byte(`{"targets":[]}`), true }}
	entries := append(slices.Clone(declaredFiles), scriptOnly)
	if err := validateDeclaredFiles(entries); err != nil {
		t.Fatal(err)
	}
	env, closeFiles := openDeclaredFiles(entries, originWith(t), declaredScript, "auditor", discardLog)
	path, ok := envValue(env, "KA_DELEGATE_TARGETS_FILE")
	if !ok || len(env) != 1 {
		t.Fatalf("a script run of auditor: env %v, want the script-only entry alone", env)
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != `{"targets":[]}` {
		t.Errorf("its file: %s %v", b, err)
	}
	closeFiles()
	env, closeFiles = openDeclaredFiles(entries, originWith(t), declaredToolChildren, "fleet-audit", discardLog)
	defer closeFiles()
	if len(env) != 0 {
		t.Errorf("tool children got %v, want nothing", env)
	}
	if got := withDeclaredEnv(entries, []string{"PATH=/bin", "KA_DELEGATE_TARGETS_FILE=/scratch/x"}, env); !slices.Equal(got, []string{"PATH=/bin"}) {
		t.Errorf("the harness env kept %v, want the script-only name dropped", got)
	}
}
