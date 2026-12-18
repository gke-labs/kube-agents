// Package stagecopytest builds image-like trees and snapshots copies of them,
// for the tests that hold the copier (internal/stagecopy) to the shell scripts
// it replaces.
package stagecopytest

import (
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"
)

// Stamp is the modification time every fixture entry is given, far enough in
// the past that a copy which failed to keep it stands out.
var Stamp = time.Date(2024, 3, 9, 10, 11, 12, 0, time.UTC)

// Entry is one fixture entry: a directory (Dir), a symbolic link (Link set),
// or a regular file holding Body.
type Entry struct {
	Path string
	Mode fs.FileMode
	Dir  bool
	Link string
	Body string
}

// Build creates entries under root, then stamps every regular file and
// directory with Stamp, deepest first, so filling a directory doesn't move
// its time.
func Build(t *testing.T, root string, entries []Entry) {
	t.Helper()
	for _, e := range entries {
		p := filepath.Join(root, e.Path)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil { // #nosec G301 -- a test fixture under t.TempDir
			t.Fatal(err)
		}
		switch {
		case e.Dir:
			if err := os.MkdirAll(p, 0o755); err != nil { // #nosec G301 -- a test fixture under t.TempDir
				t.Fatal(err)
			}
		case e.Link != "":
			if err := os.Symlink(e.Link, p); err != nil {
				t.Fatal(err)
			}
		default:
			if err := os.WriteFile(p, []byte(e.Body), 0o644); err != nil { // #nosec G306 -- a test fixture under t.TempDir
				t.Fatal(err)
			}
		}
	}
	var paths []string
	if err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		paths = append(paths, p)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	sort.Sort(sort.Reverse(sort.StringSlice(paths)))
	modes := map[string]fs.FileMode{}
	for _, e := range entries {
		if e.Link == "" && e.Mode != 0 {
			modes[filepath.Join(root, e.Path)] = e.Mode
		}
	}
	for _, p := range paths {
		fi, err := os.Lstat(p)
		if err != nil {
			t.Fatal(err)
		}
		if fi.Mode()&fs.ModeSymlink != 0 {
			continue
		}
		if m, ok := modes[p]; ok {
			if err := os.Chmod(p, m); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.Chtimes(p, Stamp, Stamp); err != nil {
			t.Fatal(err)
		}
	}
}

// Snapshot describes every entry under dir, not dir itself, one line per
// entry: its path, its type, its permission bits and time (a regular file or
// directory), and its body or link target. Two copies with equal snapshots
// staged the same tree.
func Snapshot(t *testing.T, dir string) []string {
	t.Helper()
	var lines []string
	if err := filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if p == dir {
			return nil
		}
		rel, _ := filepath.Rel(dir, p)
		fi, err := os.Lstat(p)
		if err != nil {
			return err
		}
		switch {
		case fi.Mode()&fs.ModeSymlink != 0:
			target, err := os.Readlink(p)
			if err != nil {
				return err
			}
			lines = append(lines, fmt.Sprintf("%s link -> %s", rel, target))
		case fi.IsDir():
			lines = append(lines, fmt.Sprintf("%s dir %v %s", rel, fi.Mode().Perm(), fi.ModTime().UTC().Format(time.RFC3339Nano)))
		default:
			body, err := os.ReadFile(p) // #nosec G304 G122 -- a test fixture under t.TempDir
			if err != nil {
				return err
			}
			lines = append(lines, fmt.Sprintf("%s file %v %s %q", rel, fi.Mode().Perm(), fi.ModTime().UTC().Format(time.RFC3339Nano), body))
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return lines
}

// RunScript runs a staging script under sh and fails the test on a non-zero
// exit, unless wantFail.
func RunScript(t *testing.T, script string, wantFail bool) {
	t.Helper()
	out, err := exec.Command("sh", "-c", script).CombinedOutput() // #nosec G204 -- the script under test
	if wantFail {
		if err == nil {
			t.Fatalf("script succeeded, want a failure:\n%s", script)
		}
		return
	}
	if err != nil {
		t.Fatalf("script failed: %v\n%s\n%s", err, out, script)
	}
}

// Rebase rewrites each old string in script to its new one, failing the test
// unless each occurs exactly once, so a change to the script under test can't
// leave it running against the real root.
func Rebase(t *testing.T, script string, pairs ...string) string {
	t.Helper()
	if len(pairs)%2 != 0 {
		t.Fatal("Rebase takes old, new pairs")
	}
	for i := 0; i < len(pairs); i += 2 {
		if n := strings.Count(script, pairs[i]); n != 1 {
			t.Fatalf("the script holds %q %d times, want once:\n%s", pairs[i], n, script)
		}
		script = strings.Replace(script, pairs[i], pairs[i+1], 1)
	}
	return script
}
