package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRunCopiesFilesDirectoriesSymlinksAndDotfiles(t *testing.T) {
	src := t.TempDir()
	dst := t.TempDir()

	if err := os.WriteFile(filepath.Join(src, "manifest.yaml"), []byte("name: cluster\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, ".hidden"), []byte("dot\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	sub := filepath.Join(src, "skills", "diag")
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sub, "run.sh"), []byte("#!/bin/sh\necho ok\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("manifest.yaml", filepath.Join(src, "alias.yaml")); err != nil {
		t.Fatal(err)
	}
	roDir := filepath.Join(src, "readonly")
	if err := os.MkdirAll(roDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(roDir, "note.txt"), []byte("ro\n"), 0o444); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(roDir, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(roDir, 0o755) })

	if err := run([]string{"stage-files", src, dst}); err != nil {
		t.Fatalf("run() error = %v", err)
	}
	t.Cleanup(func() { _ = os.Chmod(filepath.Join(dst, "readonly"), 0o755) })

	got, err := os.ReadFile(filepath.Join(dst, "manifest.yaml"))
	if err != nil || string(got) != "name: cluster\n" {
		t.Fatalf("manifest.yaml = %q, err=%v", got, err)
	}
	dot, err := os.ReadFile(filepath.Join(dst, ".hidden"))
	if err != nil || string(dot) != "dot\n" {
		t.Fatalf(".hidden = %q, err=%v", dot, err)
	}
	info, err := os.Stat(filepath.Join(dst, "skills", "diag", "run.sh"))
	if err != nil || info.Mode()&0o111 == 0 {
		t.Fatalf("run.sh mode = %v, err=%v", info.Mode(), err)
	}
	target, err := os.Readlink(filepath.Join(dst, "alias.yaml"))
	if err != nil || target != "manifest.yaml" {
		t.Fatalf("alias.yaml link = %q, err=%v", target, err)
	}
}

func TestRunFailsOnMissingOrEmptySource(t *testing.T) {
	dst := t.TempDir()
	if err := run([]string{"stage-files", filepath.Join(t.TempDir(), "missing"), dst}); err == nil || !strings.Contains(err.Error(), "image has no") {
		t.Fatalf("missing src error = %v, want missing dir message", err)
	}

	empty := t.TempDir()
	if err := run([]string{"stage-files", empty, dst}); err == nil || !strings.Contains(err.Error(), "is empty") {
		t.Fatalf("empty src error = %v, want empty dir message", err)
	}
}
