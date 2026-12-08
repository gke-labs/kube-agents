package workeradapter

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

// Active-skill propagation for outbound GCP usage attribution.
//
// When core-agent-harness successfully loads a persona skill (load_skill or
// load_skill_resource), it writes the skill name synchronously to the
// per-task/per-session file named by EnvActiveSkillFile. Outbound callers in
// the same pod (worker-adapter mcp-relay, KubeProxyLoopback for kubectl, and
// credential_proxy_client.py for gcloud) read that file on every request and
// append standard agent-skills/1.0 (skill:<name>) attribution tokens. The file sits beside the
// pod's task/turn credential file (on the task-token tmpfs off /scratch;
// spoofing by same-UID tool children is possible and harmless because
// attribution is metrics-only) and is cleared at start and teardown so stale
// attribution never leaks across tasks.
const (
	// EnvActiveSkillFile names the file holding the currently active skill for
	// the running task or session. Matches credential_proxy_client.py
	// ACTIVE_SKILL_FILE_ENV and starts with CREDENTIAL_PROXY_ so
	// core-agent-harness passes it to tool children automatically.
	EnvActiveSkillFile = "CREDENTIAL_PROXY_ACTIVE_SKILL_FILE"

	// ActiveSkillFileName is the filename created beside a profile worker's
	// TaskTokenFile or a session pod's TurnCredentialFile.
	ActiveSkillFileName = "active-skill"

	// ActiveSkillMaxBytes bounds a skill name to match
	// credential_proxy_client.py ACTIVE_SKILL_MAX_BYTES and keeps the combined
	// MCP relay User-Agent within the broker's 256-byte limit.
	ActiveSkillMaxBytes = 128

	// activeSkillReadMarginBytes allows leading/trailing whitespace (such as a
	// trailing newline) on a maximum-length skill name before trimming.
	activeSkillReadMarginBytes = 16

	activeSkillFileMode fs.FileMode = 0o600
	activeSkillTempPat              = ".active-skill-*"
)

// activeSkillShape matches credential_proxy_client.py ACTIVE_SKILL_RE:
// lowercase ASCII letters, digits, dots, underscores, and hyphens (max 128
// bytes). Rejects whitespace, control characters, and delimiter injection.
var activeSkillShape = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,127}$`)

// ValidActiveSkill returns the trimmed skill name when it satisfies
// activeSkillShape, and ("", false) otherwise.
func ValidActiveSkill(name string) (string, bool) {
	trimmed := strings.TrimSpace(name)
	if trimmed == "" || len(trimmed) > ActiveSkillMaxBytes || !activeSkillShape.MatchString(trimmed) {
		return "", false
	}
	return trimmed, true
}

// ActiveSkillPathForTokenFile places ActiveSkillFileName beside tokenFile's
// directory (the pod's tmpfs task-token mount, off /scratch). Returns "" when
// tokenFile is empty.
func ActiveSkillPathForTokenFile(tokenFile string) string {
	if tokenFile == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(tokenFile), ActiveSkillFileName)
}

// ReadActiveSkill returns the validated active skill name from path, or "" if
// path is empty, absent, non-regular (symlink, FIFO, directory), oversized, or
// malformed. Attribution is best-effort and never blocks or fails a request.
func ReadActiveSkill(path string) string {
	if path == "" {
		return ""
	}
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0) // #nosec G304 G703 -- path is the pod's own EnvActiveSkillFile
	if err != nil {
		return ""
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return ""
	}
	limit := int64(ActiveSkillMaxBytes + activeSkillReadMarginBytes)
	raw, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(raw)) > limit {
		return ""
	}
	skill, ok := ValidActiveSkill(string(raw))
	if !ok {
		return ""
	}
	return skill
}

// verifyParentNotSymlink checks that path's parent directory exists and is a
// real directory, not a symlink, so writes and unlinks cannot be redirected.
func verifyParentNotSymlink(path string) error {
	dir := filepath.Dir(path)
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return fmt.Errorf("active-skill parent %q is not a regular directory", dir)
	}
	return nil
}

// WriteActiveSkill atomically writes skill to path (mode 0600) so concurrent
// readers in mcp-relay, KubeProxyLoopback, or credential_proxy_client never
// observe a partial write.
// Refuses symlinks on the parent directory and replaces any symlink at path via
// rename.
func WriteActiveSkill(path, skill string) error {
	if path == "" {
		return nil
	}
	valid, ok := ValidActiveSkill(skill)
	if !ok {
		return fmt.Errorf("invalid active skill name %q", skill)
	}
	if err := verifyParentNotSymlink(path); err != nil {
		return err
	}
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, activeSkillTempPat)
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if err := tmp.Chmod(activeSkillFileMode); err != nil {
		_ = tmp.Close()
		return err
	}
	if _, err := tmp.WriteString(valid + "\n"); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

// ClearActiveSkill removes path if present, ignoring ENOENT and refusing to
// unlink through a symlink parent directory.
func ClearActiveSkill(path string) {
	if path == "" {
		return
	}
	if err := verifyParentNotSymlink(path); err != nil {
		return
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return
	}
}
