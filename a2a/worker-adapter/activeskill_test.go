package workeradapter

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestValidActiveSkill(t *testing.T) {
	maxName := strings.Repeat("a", ActiveSkillMaxBytes)
	overName := strings.Repeat("a", ActiveSkillMaxBytes+1)
	for _, tc := range []struct {
		in   string
		want string
		ok   bool
	}{
		{"gke-upgrades", "gke-upgrades", true},
		{"  gke-basics\n", "gke-basics", true},
		{"gke_ops.v1-beta", "gke_ops.v1-beta", true},
		{maxName, maxName, true},
		{"", "", false},
		{"   ", "", false},
		{"GKE-UPPER", "", false},
		{"-leading-dash", "", false},
		{".leading-dot", "", false},
		{"skill/with/slash", "", false},
		{"gke-upgrades; version:1.0", "", false},
		{"gke-upgrades\ninjected", "", false},
		{"gke-upgrades)", "", false},
		{overName, "", false},
	} {
		got, ok := ValidActiveSkill(tc.in)
		if ok != tc.ok || got != tc.want {
			t.Errorf("ValidActiveSkill(%q) = (%q, %v), want (%q, %v)", tc.in, got, ok, tc.want, tc.ok)
		}
	}
}

func TestActiveSkillReadWriteClearAndSymlinkSafety(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, ActiveSkillFileName)

	if got := ReadActiveSkill(path); got != "" {
		t.Fatalf("missing file returned %q", got)
	}

	// Maximum-length 128-byte skill written with trailing newline must round-trip.
	maxSkill := "gke-" + strings.Repeat("a", ActiveSkillMaxBytes-4)
	if err := WriteActiveSkill(path, maxSkill); err != nil {
		t.Fatalf("WriteActiveSkill(maxSkill): %v", err)
	}
	if got := ReadActiveSkill(path); got != maxSkill {
		t.Fatalf("ReadActiveSkill(maxSkill) = %q, want %q", got, maxSkill)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("Stat(%s): %v", path, err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Errorf("active-skill mode = %o, want 0600", mode)
	}

	// Overwrite with another skill atomically updates value.
	if err := WriteActiveSkill(path, "gke-upgrades"); err != nil {
		t.Fatalf("WriteActiveSkill(gke-upgrades): %v", err)
	}
	if got := ReadActiveSkill(path); got != "gke-upgrades" {
		t.Fatalf("ReadActiveSkill = %q, want gke-upgrades", got)
	}

	// Invalid skill names are rejected and leave the existing file intact.
	if err := WriteActiveSkill(path, "BAD_UPPER"); err == nil {
		t.Fatal("WriteActiveSkill accepted uppercase skill name")
	}
	if got := ReadActiveSkill(path); got != "gke-upgrades" {
		t.Fatalf("ReadActiveSkill after rejected write = %q, want gke-upgrades", got)
	}

	// ClearActiveSkill removes the file and ignores missing files.
	ClearActiveSkill(path)
	if got := ReadActiveSkill(path); got != "" {
		t.Fatalf("ReadActiveSkill after Clear = %q, want empty", got)
	}
	ClearActiveSkill(path)

	// ReadActiveSkill refuses symlinks, directories, FIFOs, and oversized files.
	realFile := filepath.Join(dir, "real-skill")
	if err := os.WriteFile(realFile, []byte("gke-basics\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	linkPath := filepath.Join(dir, "link-skill")
	if err := os.Symlink(realFile, linkPath); err != nil {
		t.Fatal(err)
	}
	if got := ReadActiveSkill(linkPath); got != "" {
		t.Fatalf("ReadActiveSkill followed symlink and returned %q", got)
	}
	if got := ReadActiveSkill(dir); got != "" {
		t.Fatalf("ReadActiveSkill read directory and returned %q", got)
	}
	fifoPath := filepath.Join(dir, "fifo-skill")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatal(err)
	}
	if got := ReadActiveSkill(fifoPath); got != "" {
		t.Fatalf("ReadActiveSkill read FIFO and returned %q", got)
	}
	bigPath := filepath.Join(dir, "big-skill")
	if err := os.WriteFile(bigPath, []byte(strings.Repeat("a", ActiveSkillMaxBytes+activeSkillReadMarginBytes+5)), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := ReadActiveSkill(bigPath); got != "" {
		t.Fatalf("ReadActiveSkill read oversized file and returned %q", got)
	}

	// WriteActiveSkill and ClearActiveSkill refuse a symlinked parent directory.
	outside := t.TempDir()
	outsideFile := filepath.Join(outside, ActiveSkillFileName)
	if err := os.WriteFile(outsideFile, []byte("keep\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	symlinkDir := filepath.Join(dir, "linked-dir")
	if err := os.Symlink(outside, symlinkDir); err != nil {
		t.Fatal(err)
	}
	if err := WriteActiveSkill(filepath.Join(symlinkDir, ActiveSkillFileName), "gke-upgrades"); err == nil {
		t.Fatal("WriteActiveSkill wrote through symlinked parent directory")
	}
	ClearActiveSkill(filepath.Join(symlinkDir, ActiveSkillFileName))
	if _, err := os.Stat(outsideFile); err != nil {
		t.Fatalf("ClearActiveSkill removed file through symlinked parent directory: %v", err)
	}
}

func TestProfileWorkerMakeActiveSkillFileLifecycle(t *testing.T) {
	tokenDir := t.TempDir()
	tokenFile := filepath.Join(tokenDir, "token")
	wantPath := filepath.Join(tokenDir, ActiveSkillFileName)

	// Pre-populate a stale active-skill file from a previous task.
	if err := os.WriteFile(wantPath, []byte("stale-skill\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	w := &profileWorker{pw: ProfileWorkerConfig{TaskTokenFile: tokenFile}}
	var cfg Config
	cleanup := w.makeActiveSkillFile(&cfg)

	if cfg.ActiveSkillFile != wantPath {
		t.Fatalf("cfg.ActiveSkillFile = %q, want %q", cfg.ActiveSkillFile, wantPath)
	}
	if got := ReadActiveSkill(wantPath); got != "" {
		t.Fatalf("stale active-skill file was not cleared on task start: %q", got)
	}
	if err := WriteActiveSkill(cfg.ActiveSkillFile, "gke-observability"); err != nil {
		t.Fatalf("WriteActiveSkill: %v", err)
	}
	if got := ReadActiveSkill(wantPath); got != "gke-observability" {
		t.Fatalf("ReadActiveSkill during task = %q, want gke-observability", got)
	}
	cleanup()
	if got := ReadActiveSkill(wantPath); got != "" {
		t.Fatalf("active-skill file was not cleared on task end: %q", got)
	}

	// Empty TaskTokenFile leaves ActiveSkillFile unset.
	wEmpty := &profileWorker{}
	var cfgEmpty Config
	wEmpty.makeActiveSkillFile(&cfgEmpty)()
	if cfgEmpty.ActiveSkillFile != "" {
		t.Fatalf("cfgEmpty.ActiveSkillFile = %q, want empty", cfgEmpty.ActiveSkillFile)
	}
}
