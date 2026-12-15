package stagecopy_test

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy/stagecopytest"
)

type entry = stagecopytest.Entry

func TestPluginWithoutFilesLeavesSystemAndHiddenEntriesBehind(t *testing.T) {
	root := t.TempDir()
	stagecopytest.Build(t, root, []entry{
		{Path: "plugin.yaml", Body: "name: x"},
		{Path: "skills/a/SKILL.md", Body: "a"},
		{Path: "libraries-of-mine/x", Body: "a lib* name is a system dir too, as in the script"},
		{Path: "lib64/ld.so", Body: "elf"},
		{Path: "usr/bin/env", Body: "elf"},
		{Path: ".dockerenv", Body: ""},
		{Path: "home/hermes/keep", Body: ""},
	})
	dst := filepath.Join(root, "home", "hermes", "plugins", "x")
	if err := stagecopy.Plugin(root, dst); err != nil {
		t.Fatal(err)
	}
	var names []string
	entries, _ := os.ReadDir(dst)
	for _, e := range entries {
		names = append(names, e.Name())
	}
	if want := []string{"plugin.yaml", "skills"}; !slices.Equal(names, want) {
		t.Fatalf("staged %v, want %v", names, want)
	}
}

func TestPluginWithOnlySystemEntriesFails(t *testing.T) {
	root := t.TempDir()
	stagecopytest.Build(t, root, []entry{{Path: "etc/passwd", Body: "x"}, {Path: ".hidden", Body: "x"}})
	err := stagecopy.Plugin(root, filepath.Join(root, "opt", "p"))
	if !errors.Is(err, stagecopy.ErrEmpty) {
		t.Fatalf("got %v, want ErrEmpty", err)
	}
}

// The two plugin branches fail with their own reason: an empty /files is
// not "no /files", and that text reaches the plugin's StagingFailed
// condition.
func TestAnEmptyFilesDirectoryIsNamedAsEmpty(t *testing.T) {
	root := t.TempDir()
	stagecopytest.Build(t, root, []entry{{Path: "files", Dir: true}, {Path: "plugin.yaml", Body: "beside /files, so not staged"}})
	err := stagecopy.Plugin(root, filepath.Join(root, "opt", "p"))
	if !errors.Is(err, stagecopy.ErrEmpty) || !strings.Contains(err.Error(), "/files is empty") || strings.Contains(err.Error(), "has no /files") {
		t.Fatalf("got %v, want ErrEmpty saying /files is empty", err)
	}
	root = t.TempDir()
	stagecopytest.Build(t, root, []entry{{Path: "etc/passwd", Body: "x"}})
	if err := stagecopy.Plugin(root, filepath.Join(root, "opt", "p")); err == nil || !strings.Contains(err.Error(), "has no /files") {
		t.Fatalf("got %v, want the no-/files reason", err)
	}
}

func TestPayloadNeedsItsDirectory(t *testing.T) {
	root := t.TempDir()
	dst := t.TempDir()
	err := stagecopy.Payload(filepath.Join(root, "files"), dst)
	if err == nil || !strings.Contains(err.Error(), "image has no") {
		t.Fatalf("got %v, want the missing-directory error", err)
	}
	stagecopytest.Build(t, root, []entry{{Path: "files", Dir: true}})
	if err := stagecopy.Payload(filepath.Join(root, "files"), dst); !errors.Is(err, stagecopy.ErrEmpty) {
		t.Fatalf("got %v, want ErrEmpty", err)
	}
}

func TestACopyDropsSetuidAndKeepsTheRest(t *testing.T) {
	src := t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "files/tool", Body: "x", Mode: os.ModeSetuid | 0o755}, {Path: "files/shared", Dir: true, Mode: os.ModeSticky | 0o777}})
	if fi, _ := os.Stat(filepath.Join(src, "files", "tool")); fi.Mode()&os.ModeSetuid == 0 {
		t.Fatal("the fixture's tool lacks setuid, so the test proves nothing")
	}
	dst := t.TempDir()
	if err := stagecopy.Payload(filepath.Join(src, "files"), dst); err != nil {
		t.Fatal(err)
	}
	fi, err := os.Stat(filepath.Join(dst, "tool"))
	if err != nil {
		t.Fatal(err)
	}
	if got := fi.Mode() & (os.ModePerm | os.ModeSetuid | os.ModeSetgid); got != 0o755 {
		t.Fatalf("tool mode %v, want 0755 without setuid", got)
	}
	di, err := os.Stat(filepath.Join(dst, "shared"))
	if err != nil {
		t.Fatal(err)
	}
	if di.Mode()&os.ModeSticky == 0 {
		t.Fatalf("shared mode %v lost the sticky bit", di.Mode())
	}
}

func TestAFIFOIsRefused(t *testing.T) {
	src := t.TempDir()
	if err := os.MkdirAll(filepath.Join(src, "files"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(filepath.Join(src, "files", "pipe"), 0o644); err != nil {
		t.Skip("no mkfifo here:", err)
	}
	err := stagecopy.Payload(filepath.Join(src, "files"), t.TempDir())
	if err == nil || !strings.Contains(err.Error(), "unsupported file type") {
		t.Fatalf("got %v, want the unsupported-type error", err)
	}
}

func TestARerunOverwritesAPartialCopy(t *testing.T) {
	src := t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "files/a", Body: "new"}, {Path: "files/d/b", Body: "b"}})
	dst := t.TempDir()
	// What a killed first run can leave: a stale file, and a read-only directory.
	if err := os.WriteFile(filepath.Join(dst, "a"), []byte("old"), 0o400); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dst, "d"), 0o500); err != nil {
		t.Fatal(err)
	}
	if err := stagecopy.Payload(filepath.Join(src, "files"), dst); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(filepath.Join(dst, "a")); string(got) != "new" {
		t.Fatalf("a = %q, want new", got)
	}
	if _, err := os.Stat(filepath.Join(dst, "d", "b")); err != nil {
		t.Fatal(err)
	}
}

func TestInstallCopiesTheRunningExecutableReadAndExecuteOnly(t *testing.T) {
	dst := filepath.Join(t.TempDir(), "bin", "stage")
	for range 2 { // a restarted init container installs over its own copy
		if err := stagecopy.Install(dst); err != nil {
			t.Fatal(err)
		}
	}
	fi, err := os.Stat(dst)
	if err != nil {
		t.Fatal(err)
	}
	if fi.Mode().Perm() != 0o555 {
		t.Fatalf("mode %v, want 0555", fi.Mode().Perm())
	}
	self, _ := os.Executable()
	si, _ := os.Stat(self)
	if fi.Size() != si.Size() {
		t.Fatalf("size %d, want the executable's %d", fi.Size(), si.Size())
	}
}

// Hard links stay hard links, as cp -a keeps them: a tools image that links
// many names to one binary stages one copy, not one per name.
func TestHardLinksStayLinkedToOneCopy(t *testing.T) {
	src, dst := t.TempDir(), t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "libexec/git-core/git", Body: "elf", Mode: 0o755}})
	for _, name := range []string{"git-add", "git-commit"} {
		if err := os.Link(filepath.Join(src, "libexec/git-core/git"), filepath.Join(src, "libexec/git-core", name)); err != nil {
			t.Fatal(err)
		}
	}
	if err := stagecopy.Payload(src, dst); err != nil {
		t.Fatal(err)
	}
	ino := func(p string) uint64 {
		fi, err := os.Lstat(filepath.Join(dst, "libexec/git-core", p))
		if err != nil {
			t.Fatal(err)
		}
		return fi.Sys().(*syscall.Stat_t).Ino
	}
	if a, b, c := ino("git"), ino("git-add"), ino("git-commit"); a != b || a != c {
		t.Fatalf("inodes %d %d %d, want one shared copy", a, b, c)
	}
	// A file with one link is still copied, not linked to its source.
	single := filepath.Join(src, "solo")
	if err := os.WriteFile(single, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	dst2 := t.TempDir()
	if err := stagecopy.Payload(src, dst2); err != nil {
		t.Fatal(err)
	}
	s1, _ := os.Lstat(single)
	s2, _ := os.Lstat(filepath.Join(dst2, "solo"))
	if os.SameFile(s1, s2) {
		t.Fatal("a single-link file was linked to its source, want a copy")
	}
}

// A symbolic link is copied as a link with its target unchanged, never
// followed (a link out of the image would otherwise copy the target's tree).
func TestASymlinkIsCopiedAsALink(t *testing.T) {
	src, dst := t.TempDir(), t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "bin/tool", Body: "elf", Mode: 0o755}})
	if err := os.Symlink("../bin/tool", filepath.Join(src, "bin", "alias")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("/etc", filepath.Join(src, "outside")); err != nil {
		t.Fatal(err)
	}
	if err := stagecopy.Payload(src, dst); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"bin/alias": "../bin/tool", "outside": "/etc"} {
		got, err := os.Readlink(filepath.Join(dst, name))
		if err != nil || got != want {
			t.Errorf("%s: link %q (%v), want %q", name, got, err, want)
		}
	}
}

// Under a setgid destination (what an fsGroup volume is), each directory the
// copy creates keeps the setgid bit the kernel gives it, as cp -a does, so
// files nested below get the volume's group (#9370 review). A source
// directory's own setgid is still dropped where the parent has none
// (TestASourceDirectorysSetgidIsDroppedUnderAPlainParent).
func TestNewDirectoriesKeepTheSetgidBitTheirParentGives(t *testing.T) {
	root := t.TempDir()
	stagecopytest.Build(t, root, []entry{
		{Path: "files/skills/a/SKILL.md", Body: "a"},
		{Path: "files/plugin.yaml", Body: "name: x"},
	})
	vol := t.TempDir()
	if err := os.Chmod(vol, 0o775|os.ModeSetgid); err != nil {
		t.Fatal(err)
	}
	if fi, _ := os.Stat(vol); fi.Mode()&os.ModeSetgid == 0 {
		t.Skip("this filesystem doesn't keep setgid on a directory the test owns")
	}
	if err := stagecopy.Payload(filepath.Join(root, "files"), vol); err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{"skills", "skills/a"} {
		fi, err := os.Stat(filepath.Join(vol, dir))
		if err != nil {
			t.Fatal(err)
		}
		if fi.Mode()&os.ModeSetgid == 0 {
			t.Errorf("%s: mode %v, want the setgid bit its parent gave it", dir, fi.Mode())
		}
	}
}

// An unreadable file or directory fails the copy, and the error names it. The
// script failed there too; a copy that passed over the entry would stage a
// plugin with a file missing.
func TestAnUnreadableEntryFailsTheCopyAndIsNamed(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads every file")
	}
	src := t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "a-first", Body: "ok"}, {Path: "sub/locked", Body: "no"}})
	locked := filepath.Join(src, "sub", "locked")
	if err := os.Chmod(locked, 0); err != nil {
		t.Fatal(err)
	}
	err := stagecopy.Payload(src, t.TempDir())
	if err == nil || !strings.Contains(err.Error(), locked) || !errors.Is(err, os.ErrPermission) {
		t.Fatalf("got %v, want a permission error that names %s", err, locked)
	}

	closedSrc := t.TempDir()
	stagecopytest.Build(t, closedSrc, []entry{{Path: "closed/f", Body: "no"}})
	closed := filepath.Join(closedSrc, "closed")
	if err := os.Chmod(closed, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(closed, 0o700) }) // #nosec G302 -- so t.TempDir can remove the fixture
	err = stagecopy.Payload(closedSrc, t.TempDir())
	if err == nil || !strings.Contains(err.Error(), closed) || !errors.Is(err, os.ErrPermission) {
		t.Fatalf("got %v, want a permission error that names %s", err, closed)
	}
}

// What the destination already holds under a staged name is replaced by the
// image's entry, whatever kind either is. A link there is removed and never
// written through, so nothing outside the destination changes.
func TestAnExistingDestinationEntryIsReplacedNotWrittenThrough(t *testing.T) {
	src := t.TempDir()
	stagecopytest.Build(t, src, []entry{
		{Path: "was-link-to-dir/inner/f", Body: "from the image"},
		{Path: "was-link-to-file", Body: "from the image"},
		{Path: "was-file/f", Body: "from the image"},
		{Path: "was-dir", Body: "from the image"},
		{Path: "was-read-only-file", Link: "was-dir"},
		{Path: "nested/was-link-to-dir/f", Body: "from the image"},
		{Path: "linked-a", Body: "one inode"},
	})
	if err := os.Link(filepath.Join(src, "linked-a"), filepath.Join(src, "linked-b")); err != nil {
		t.Fatal(err)
	}

	outside := t.TempDir()
	victim := filepath.Join(outside, "victim")
	outsideDir := filepath.Join(outside, "dir")
	stagecopytest.Build(t, outside, []entry{{Path: "victim", Body: "untouched"}, {Path: "dir", Dir: true}})

	dst := t.TempDir()
	stagecopytest.Build(t, dst, []entry{
		{Path: "was-link-to-dir", Link: outsideDir},
		{Path: "was-link-to-file", Link: victim},
		{Path: "was-file", Body: "stale"},
		{Path: "was-dir/stale/f", Body: "stale"},
		{Path: "was-read-only-file", Body: "stale"},
		{Path: "nested/was-link-to-dir", Link: outsideDir},
		{Path: "linked-b", Link: victim},
		{Path: "kept-extra", Body: "not in the image"},
	})
	if err := os.Chmod(filepath.Join(dst, "was-read-only-file"), 0o400); err != nil {
		t.Fatal(err)
	}

	if err := stagecopy.Payload(src, dst); err != nil {
		t.Fatal(err)
	}

	if got, err := os.ReadFile(victim); err != nil || string(got) != "untouched" {
		t.Errorf("the file outside the destination is now %q (%v)", got, err)
	}
	if left, err := os.ReadDir(outsideDir); err != nil || len(left) != 0 {
		t.Errorf("the directory outside the destination now holds %v (%v)", left, err)
	}
	for name, want := range map[string]os.FileMode{
		"was-link-to-dir":         os.ModeDir,
		"was-link-to-dir/inner/f": 0,
		"was-link-to-file":        0,
		"was-file":                os.ModeDir,
		"was-file/f":              0,
		"was-dir":                 0,
		"was-read-only-file":      os.ModeSymlink,
		"nested/was-link-to-dir":  os.ModeDir,
		"linked-b":                0,
		"kept-extra":              0,
	} {
		fi, err := os.Lstat(filepath.Join(dst, name))
		if err != nil || fi.Mode().Type() != want {
			t.Errorf("%s: staged as %v (%v), want type %s", name, fi, err, want)
		}
	}
	if _, err := os.Lstat(filepath.Join(dst, "was-dir", "stale")); err == nil {
		t.Error("the directory that a file replaced is still there")
	}
}

// foreignTreeCandidates are directories that another user owns and that every
// user reads on a usual Linux host. The copy by a user who does not own the
// source needs one.
var foreignTreeCandidates = []string{"/etc/default", "/etc/apt/apt.conf.d", "/usr/share/misc"}

// foreignTreeMaxBytes bounds the candidate, so the test copies a small tree.
const foreignTreeMaxBytes = 1 << 20

// foreignTree is the first candidate that holds only directories and regular
// files, each owned by another user and readable by this one.
func foreignTree(t *testing.T) string {
	t.Helper()
	me := uint32(os.Geteuid()) // #nosec G115 -- a uid
	for _, dir := range foreignTreeCandidates {
		var size int64
		files := 0
		err := filepath.WalkDir(dir, func(p string, d os.DirEntry, err error) error {
			if err != nil {
				return err
			}
			fi, err := d.Info()
			if err != nil {
				return err
			}
			st, ok := fi.Sys().(*syscall.Stat_t)
			if !ok || st.Uid == me || !(fi.IsDir() || fi.Mode().IsRegular()) || st.Nlink > 1 && !fi.IsDir() {
				return errors.New("not a tree for this test")
			}
			if fi.IsDir() {
				if fi.Mode().Perm()&0o005 != 0o005 {
					return errors.New("not a tree for this test")
				}
				return nil
			}
			if fi.Mode().Perm()&0o004 == 0 {
				return errors.New("not a tree for this test")
			}
			files++
			size += fi.Size()
			return nil
		})
		if err == nil && files > 0 && size <= foreignTreeMaxBytes {
			return dir
		}
	}
	return ""
}

// A staging container runs as the agent's user, which does not own the files
// of the image. The copy then cannot keep the owner: it passes, the copies
// belong to the user that ran it, and each keeps its content, permission bits
// and time.
func TestACopyByAUserWhoDoesNotOwnTheSourcePasses(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root owns the copy and keeps each owner")
	}
	src := foreignTree(t)
	if src == "" {
		t.Skipf("none of %v is a small tree that another user owns", foreignTreeCandidates)
	}
	dst := t.TempDir()
	if err := stagecopy.Payload(src, dst); err != nil {
		t.Fatal(err)
	}
	me := uint32(os.Geteuid()) // #nosec G115 -- a uid
	checked := 0
	err := filepath.WalkDir(src, func(p string, d os.DirEntry, err error) error {
		if err != nil || p == src {
			return err
		}
		rel, _ := filepath.Rel(src, p)
		want, err := d.Info()
		if err != nil {
			return err
		}
		got, err := os.Lstat(filepath.Join(dst, rel))
		if err != nil {
			return err
		}
		if st := got.Sys().(*syscall.Stat_t); st.Uid != me {
			t.Errorf("%s: owner %d, want the user that ran the copy (%d)", rel, st.Uid, me)
		}
		if got.Mode().Perm() != want.Mode().Perm() || !got.ModTime().Equal(want.ModTime()) {
			t.Errorf("%s: mode %v time %v, want %v %v", rel, got.Mode().Perm(), got.ModTime(), want.Mode().Perm(), want.ModTime())
		}
		if !want.IsDir() {
			a, errA := os.ReadFile(p)                       // #nosec G304 -- a path under a fixed candidate directory
			b, errB := os.ReadFile(filepath.Join(dst, rel)) // #nosec G304 -- a path under t.TempDir
			if errA != nil || errB != nil || string(a) != string(b) {
				t.Errorf("%s: the copy differs from the source (%v, %v)", rel, errA, errB)
			}
		}
		checked++
		return nil
	})
	if err != nil || checked == 0 {
		t.Fatalf("compared %d entries: %v", checked, err)
	}
}

// A source directory's own setgid bit doesn't come through where the
// destination's parent has none: only the bit a setgid parent gives a new
// directory is kept (TestNewDirectoriesKeepTheSetgidBitTheirParentGives).
func TestASourceDirectorysSetgidIsDroppedUnderAPlainParent(t *testing.T) {
	src := t.TempDir()
	stagecopytest.Build(t, src, []entry{{Path: "files/shared", Dir: true, Mode: os.ModeSetgid | 0o775}, {Path: "files/shared/f", Body: "x"}})
	if fi, _ := os.Stat(filepath.Join(src, "files", "shared")); fi.Mode()&os.ModeSetgid == 0 {
		t.Skip("this filesystem doesn't keep setgid on a directory the test owns")
	}
	dst := t.TempDir()
	if fi, _ := os.Stat(dst); fi.Mode()&os.ModeSetgid != 0 {
		t.Fatal("the destination is setgid already, so the test proves nothing")
	}
	if err := stagecopy.Payload(filepath.Join(src, "files"), dst); err != nil {
		t.Fatal(err)
	}
	fi, err := os.Stat(filepath.Join(dst, "shared"))
	if err != nil {
		t.Fatal(err)
	}
	if got := fi.Mode() & (os.ModePerm | os.ModeSetgid); got != 0o775 {
		t.Fatalf("shared mode %v, want 0775 without the source's setgid", got)
	}
}
