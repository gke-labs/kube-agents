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
