// Copyright 2026 The Kubernetes Authors.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	dirPermMode       = 0o750
	filePermMode      = 0o600
	defaultBranchName = "main"
	reposDirName      = "repos"
	stateDirName      = "state"
	stateFileName     = "state.json"
	stateTempSuffix   = ".tmp"
	defaultSeedReadme = "# GitOps Infrastructure Repo\n"
	seedReadmeFile    = "README.md"
	seederAuthorName  = "Mock GitHub Seeder"
	seederAuthorEmail = "seeder@kube-agents.invalid"
	writerAuthorName  = "Mock GitHub"
	writerAuthorEmail = "mock-github@kube-agents.invalid"
	gitBinaryName     = "git"
	gitNoSystemEnv    = "GIT_CONFIG_NOSYSTEM=1"
	gitNoGlobalEnv    = "GIT_CONFIG_GLOBAL=/dev/null"
	gitShowFormat     = "%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%B"
	gitLogFormat      = "%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%B%x1e"
	gitFieldSep       = "\x1f"
	gitRecordSep      = "\x1e"
	gitCommitFields   = 8
)

// User represents a GitHub user or app bot.
type User struct {
	Login string `json:"login"`
	ID    int64  `json:"id"`
	Type  string `json:"type"`
}

// Label represents a repository label.
type Label struct {
	ID          int64  `json:"id"`
	Name        string `json:"name"`
	Color       string `json:"color"`
	Description string `json:"description"`
}

// IssueRecord stores an issue or pull request in state.json.
type IssueRecord struct {
	Number         int        `json:"number"`
	Title          string     `json:"title"`
	Body           string     `json:"body"`
	State          string     `json:"state"`
	StateReason    string     `json:"state_reason,omitempty"`
	Draft          bool       `json:"draft,omitempty"`
	Labels         []string   `json:"labels,omitempty"`
	Assignees      []User     `json:"assignees,omitempty"`
	User           User       `json:"user"`
	CreatedAt      time.Time  `json:"created_at"`
	UpdatedAt      time.Time  `json:"updated_at"`
	ClosedAt       *time.Time `json:"closed_at,omitempty"`
	MergedAt       *time.Time `json:"merged_at,omitempty"`
	MergeCommitSHA string     `json:"merge_commit_sha,omitempty"`
	IsPullRequest  bool       `json:"is_pull_request,omitempty"`
	HeadRef        string     `json:"head_ref,omitempty"`
	HeadSHA        string     `json:"head_sha,omitempty"`
	BaseRef        string     `json:"base_ref,omitempty"`
	BaseSHA        string     `json:"base_sha,omitempty"`
	ClosedBy       *User      `json:"closed_by,omitempty"`
}

// CommentRecord stores an issue comment or PR inline review comment.
type CommentRecord struct {
	ID        int64     `json:"id"`
	Body      string    `json:"body"`
	User      User      `json:"user"`
	CreatedAt time.Time `json:"created_at"`
	UpdatedAt time.Time `json:"updated_at"`
	Path      string    `json:"path,omitempty"`
	Line      *int      `json:"line,omitempty"`
}

// ReviewRecord stores a pull request review.
type ReviewRecord struct {
	ID          int64     `json:"id"`
	State       string    `json:"state"`
	Body        string    `json:"body"`
	User        User      `json:"user"`
	SubmittedAt time.Time `json:"submitted_at"`
}

// EventRecord stores an issue timeline event (such as closed).
type EventRecord struct {
	ID        int64     `json:"id"`
	Event     string    `json:"event"`
	Actor     User      `json:"actor"`
	CreatedAt time.Time `json:"created_at"`
}

// StatusRecord stores a commit status.
type StatusRecord struct {
	ID          int64     `json:"id"`
	State       string    `json:"state"`
	Context     string    `json:"context"`
	Description string    `json:"description"`
	CreatedAt   time.Time `json:"created_at"`
}

// RepoState is persisted as state.json on the PV for a single owner/repo.
type RepoState struct {
	NextNumber     int                        `json:"next_number"`
	NextID         int64                      `json:"next_id"`
	DefaultBranch  string                     `json:"default_branch"`
	SeedCommitSHA  string                     `json:"seed_commit_sha,omitempty"`
	Labels         map[string]Label           `json:"labels"`
	Issues         map[int]*IssueRecord       `json:"issues"`
	Comments       map[int][]*CommentRecord   `json:"comments"`
	ReviewComments map[int][]*CommentRecord   `json:"review_comments"`
	Reviews        map[int][]*ReviewRecord    `json:"reviews"`
	Events         map[int][]*EventRecord     `json:"events"`
	Statuses       map[string][]*StatusRecord `json:"statuses"`
}

// CommitInfo holds commit metadata extracted from git.
type CommitInfo struct {
	SHA            string
	AuthorName     string
	AuthorEmail    string
	AuthorDate     string
	CommitterName  string
	CommitterEmail string
	CommitterDate  string
	Message        string
}

// PRFileInfo holds per-file diff stats and unified patch hunk for /pulls/{n}/files.
type PRFileInfo struct {
	SHA       string `json:"sha"`
	Filename  string `json:"filename"`
	Status    string `json:"status"`
	Additions int    `json:"additions"`
	Deletions int    `json:"deletions"`
	Changes   int    `json:"changes"`
	Patch     string `json:"patch,omitempty"`
}

// Store manages persistent JSON state and bare git repositories under DataDir.
type Store struct {
	mu       sync.Mutex
	dataDir  string
	seedRepo string
	seedDir  string
	repos    map[string]*RepoState
}

func NewStore(dataDir, seedRepo, seedDir string) (*Store, error) {
	if err := os.MkdirAll(filepath.Join(dataDir, reposDirName), dirPermMode); err != nil {
		return nil, fmt.Errorf("create repos dir: %w", err)
	}
	if err := os.MkdirAll(filepath.Join(dataDir, stateDirName), dirPermMode); err != nil {
		return nil, fmt.Errorf("create state dir: %w", err)
	}
	store := &Store{
		dataDir: dataDir,
		seedDir: seedDir,
		repos:   make(map[string]*RepoState),
	}
	trimmedSeedRepo := strings.Trim(strings.TrimSpace(seedRepo), "/")
	if trimmedSeedRepo != "" {
		validSlug, err := store.parseRepoSlug(trimmedSeedRepo)
		if err != nil {
			return nil, fmt.Errorf("invalid seed repo %q: %w", seedRepo, err)
		}
		store.seedRepo = validSlug
		if err := store.EnsureRepoSeeded(store.seedRepo, false); err != nil {
			return nil, fmt.Errorf("seed initial repo %s: %w", store.seedRepo, err)
		}
	}
	return store, nil
}

func (s *Store) ReposRoot() string {
	return filepath.Join(s.dataDir, reposDirName)
}

func (s *Store) stateDirRoot() string {
	return filepath.Join(s.dataDir, stateDirName)
}

func (s *Store) repoKey(owner, repo string) (string, error) {
	if !isSafeSegment(owner) || !isSafeSegment(repo) {
		return "", fmt.Errorf("invalid repository %q/%q", owner, repo)
	}
	return owner + "/" + repo, nil
}

func (s *Store) parseRepoSlug(slug string) (string, error) {
	parts := strings.Split(slug, "/")
	if len(parts) != 2 {
		return "", fmt.Errorf("invalid repository %q", slug)
	}
	return s.repoKey(parts[0], parts[1])
}

func isSafeSegment(segment string) bool {
	if segment == "" || segment == "." || segment == ".." {
		return false
	}
	for _, r := range segment {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '-' || r == '_' || r == '.' {
			continue
		}
		return false
	}
	return true
}

// validateGitRef rejects empty refs, leading dashes (git flag injection),
// whitespace, NUL bytes, and control characters.
func validateGitRef(ref string) error {
	if ref == "" {
		return fmt.Errorf("empty git ref")
	}
	if strings.HasPrefix(ref, "-") {
		return fmt.Errorf("invalid git ref %q: leading dash not allowed", ref)
	}
	for _, r := range ref {
		if r <= 0x20 || r == 0x7f {
			return fmt.Errorf("invalid git ref %q: control or whitespace character", ref)
		}
	}
	return nil
}

func (s *Store) bareRepoPath(slug string) string {
	return filepath.Join(s.dataDir, reposDirName, filepath.FromSlash(slug)+".git")
}

func stateRelPath(slug string) string {
	return filepath.Join(filepath.FromSlash(slug), stateFileName)
}

func newEmptyRepoState() *RepoState {
	return &RepoState{
		NextNumber:     1,
		NextID:         1,
		DefaultBranch:  defaultBranchName,
		Labels:         make(map[string]Label),
		Issues:         make(map[int]*IssueRecord),
		Comments:       make(map[int][]*CommentRecord),
		ReviewComments: make(map[int][]*CommentRecord),
		Reviews:        make(map[int][]*ReviewRecord),
		Events:         make(map[int][]*EventRecord),
		Statuses:       make(map[string][]*StatusRecord),
	}
}

func (s *Store) loadRepoLocked(slug string) (*RepoState, error) {
	validSlug, err := s.parseRepoSlug(slug)
	if err != nil {
		return nil, err
	}
	if state, ok := s.repos[validSlug]; ok {
		return state, nil
	}
	root, err := os.OpenRoot(s.stateDirRoot())
	if err != nil {
		return nil, err
	}
	defer root.Close()

	relPath := stateRelPath(validSlug)
	raw, err := root.ReadFile(relPath)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		state := newEmptyRepoState()
		s.repos[validSlug] = state
		return state, nil
	}
	state := newEmptyRepoState()
	if err := json.Unmarshal(raw, state); err != nil {
		return nil, fmt.Errorf("parse %s: %w", relPath, err)
	}
	if state.NextNumber < 1 {
		state.NextNumber = 1
	}
	if state.NextID < 1 {
		state.NextID = 1
	}
	if state.DefaultBranch == "" {
		state.DefaultBranch = defaultBranchName
	}
	s.repos[validSlug] = state
	return state, nil
}

func (s *Store) saveRepoLocked(slug string, state *RepoState) error {
	validSlug, err := s.parseRepoSlug(slug)
	if err != nil {
		return err
	}
	root, err := os.OpenRoot(s.stateDirRoot())
	if err != nil {
		return err
	}
	defer root.Close()

	relPath := stateRelPath(validSlug)
	if err := root.MkdirAll(filepath.Dir(relPath), dirPermMode); err != nil {
		return err
	}
	encoded, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return err
	}
	tmpPath := relPath + stateTempSuffix
	if err := root.WriteFile(tmpPath, encoded, filePermMode); err != nil {
		return err
	}
	return root.Rename(tmpPath, relPath)
}

func (s *Store) EnsureRepoSeeded(slug string, forceReset bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ensureRepoSeededLocked(slug, forceReset, nil)
}

func (s *Store) SeedFiles(slug string, files map[string]string, resetState bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ensureRepoSeededLocked(slug, resetState, files)
}

func (s *Store) ResetAll() error {
	s.mu.Lock()
	defer s.mu.Unlock()

	slugs := make(map[string]struct{})
	if s.seedRepo != "" {
		slugs[s.seedRepo] = struct{}{}
	}
	for slug := range s.repos {
		slugs[slug] = struct{}{}
	}
	stateRoot := s.stateDirRoot()
	_ = filepath.WalkDir(stateRoot, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() || entry.Name() != stateFileName {
			return nil
		}
		rel, relErr := filepath.Rel(stateRoot, filepath.Dir(path))
		if relErr == nil && rel != "." {
			if validSlug, slugErr := s.parseRepoSlug(filepath.ToSlash(rel)); slugErr == nil {
				slugs[validSlug] = struct{}{}
			}
		}
		return nil
	})

	for slug := range slugs {
		if err := s.ensureRepoSeededLocked(slug, true, nil); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) ensureRepoSeededLocked(slug string, forceReset bool, extraFiles map[string]string) error {
	validSlug, err := s.parseRepoSlug(slug)
	if err != nil {
		return err
	}
	barePath := s.bareRepoPath(validSlug)
	_, statErr := os.Stat(barePath)
	needsInit := errors.Is(statErr, os.ErrNotExist) || forceReset || len(extraFiles) > 0
	if needsInit {
		if forceReset {
			if err := os.RemoveAll(barePath); err != nil {
				return fmt.Errorf("remove bare repo: %w", err)
			}
		}
		if errors.Is(statErr, os.ErrNotExist) || forceReset {
			if err := os.MkdirAll(filepath.Dir(barePath), dirPermMode); err != nil {
				return err
			}
			if _, err := runGit("", "init", "--bare", "--initial-branch="+defaultBranchName, "--", barePath); err != nil {
				return fmt.Errorf("git init --bare: %w", err)
			}
			if _, err := runGit("", "--git-dir", barePath, "config", "http.receivepack", "true"); err != nil {
				return fmt.Errorf("enable receivepack: %w", err)
			}
		}

		seedSHA, err := s.commitSeedTree(barePath, extraFiles)
		if err != nil {
			return err
		}
		state := newEmptyRepoState()
		if !forceReset {
			if existing, loadErr := s.loadRepoLocked(validSlug); loadErr == nil {
				state = existing
			}
		}
		state.SeedCommitSHA = seedSHA
		s.repos[validSlug] = state
		return s.saveRepoLocked(validSlug, state)
	}

	_, err = s.loadRepoLocked(validSlug)
	return err
}

func (s *Store) commitSeedTree(barePath string, extraFiles map[string]string) (string, error) {
	workDir, err := os.MkdirTemp("", "mock-github-seed-*")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(workDir)

	if _, err := runGit(workDir, "init", "--initial-branch="+defaultBranchName); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "config", "user.name", seederAuthorName); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "config", "user.email", seederAuthorEmail); err != nil {
		return "", err
	}

	workRoot, err := os.OpenRoot(workDir)
	if err != nil {
		return "", err
	}
	defer workRoot.Close()

	wroteAny := false
	if s.seedDir != "" {
		if info, statErr := os.Stat(s.seedDir); statErr == nil && info.IsDir() {
			srcRoot, openErr := os.OpenRoot(s.seedDir)
			if openErr != nil {
				return "", fmt.Errorf("open seed dir %s: %w", s.seedDir, openErr)
			}
			err = fs.WalkDir(srcRoot.FS(), ".", func(relPath string, entry fs.DirEntry, walkErr error) error {
				if walkErr != nil {
					return walkErr
				}
				if entry.IsDir() {
					return nil
				}
				parentDir := filepath.Dir(relPath)
				if parentDir != "." {
					if err := workRoot.MkdirAll(parentDir, dirPermMode); err != nil {
						return err
					}
				}
				data, readErr := srcRoot.ReadFile(relPath)
				if readErr != nil {
					return readErr
				}
				wroteAny = true
				return workRoot.WriteFile(relPath, data, filePermMode)
			})
			_ = srcRoot.Close()
			if err != nil {
				return "", fmt.Errorf("copy seed dir %s: %w", s.seedDir, err)
			}
		}
	}

	for relPath, content := range extraFiles {
		clean, cleanErr := cleanRepoFilePath(relPath)
		if cleanErr != nil {
			return "", fmt.Errorf("unsafe seed path %q: %w", relPath, cleanErr)
		}
		localRel := filepath.FromSlash(clean)
		if parentDir := filepath.Dir(localRel); parentDir != "." {
			if err := workRoot.MkdirAll(parentDir, dirPermMode); err != nil {
				return "", err
			}
		}
		if err := workRoot.WriteFile(localRel, []byte(content), filePermMode); err != nil {
			return "", err
		}
		wroteAny = true
	}

	if !wroteAny {
		if err := workRoot.WriteFile(seedReadmeFile, []byte(defaultSeedReadme), filePermMode); err != nil {
			return "", err
		}
	}

	if _, err := runGit(workDir, "add", "-A"); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "commit", "-m", "Initial seeded GitOps repository"); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "push", "--force", "--", barePath, "HEAD:refs/heads/"+defaultBranchName); err != nil {
		return "", err
	}
	sha, err := runGit(workDir, "rev-parse", "HEAD")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(sha), nil
}

func runGitBytes(dir string, args ...string) ([]byte, error) {
	cmd := exec.Command(gitBinaryName, args...) // #nosec G204 G702 -- invokes fixed git binary with validated refs and end-of-options separators
	if dir != "" {
		cmd.Dir = dir
	}
	cmd.Env = append(os.Environ(), gitNoSystemEnv, gitNoGlobalEnv)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("git %s: %w (%s)", strings.Join(args, " "), err, strings.TrimSpace(stderr.String()))
	}
	return stdout.Bytes(), nil
}

func runGit(dir string, args ...string) (string, error) {
	out, err := runGitBytes(dir, args...)
	if err != nil {
		return "", err
	}
	return string(out), nil
}

func runBareGit(barePath string, args ...string) (string, error) {
	return runGit("", append([]string{"--git-dir", barePath}, args...)...)
}

func (s *Store) ResolveRef(slug, ref string) (string, error) {
	if err := validateGitRef(ref); err != nil {
		return "", err
	}
	barePath := s.bareRepoPath(slug)
	if _, err := os.Stat(barePath); err != nil {
		return "", err
	}
	candidates := []string{ref}
	if !strings.HasPrefix(ref, "refs/") {
		candidates = []string{"refs/heads/" + ref, ref}
	}
	for _, candidate := range candidates {
		out, err := runBareGit(barePath, "rev-parse", "--verify", "--end-of-options", candidate)
		if err == nil {
			return strings.TrimSpace(out), nil
		}
	}
	return "", os.ErrNotExist
}

func (s *Store) ListBranches(slug, prefix string) ([]struct{ Name, SHA string }, error) {
	barePath := s.bareRepoPath(slug)
	if _, err := os.Stat(barePath); err != nil {
		return nil, err
	}
	out, err := runBareGit(barePath, "for-each-ref", "--format=%(refname:short)\t%(objectname)", "refs/heads/")
	if err != nil {
		return nil, err
	}
	var branches []struct{ Name, SHA string }
	for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
		if line == "" {
			continue
		}
		parts := strings.SplitN(line, "\t", 2)
		if len(parts) != 2 {
			continue
		}
		if prefix != "" && !strings.HasPrefix(parts[0], prefix) {
			continue
		}
		branches = append(branches, struct{ Name, SHA string }{Name: parts[0], SHA: parts[1]})
	}
	sort.Slice(branches, func(i, j int) bool { return branches[i].Name < branches[j].Name })
	return branches, nil
}

func (s *Store) CommitInfo(slug, rev string) (*CommitInfo, error) {
	if err := validateGitRef(rev); err != nil {
		return nil, err
	}
	barePath := s.bareRepoPath(slug)
	out, err := runBareGit(barePath, "show", "-s", "--format="+gitShowFormat, "--end-of-options", rev)
	if err != nil {
		return nil, err
	}
	parts := strings.Split(out, gitFieldSep)
	if len(parts) < gitCommitFields {
		return nil, fmt.Errorf("unexpected git show output")
	}
	return &CommitInfo{
		SHA:            strings.TrimSpace(parts[0]),
		AuthorName:     parts[1],
		AuthorEmail:    parts[2],
		AuthorDate:     normalizeISO8601UTC(parts[3]),
		CommitterName:  parts[4],
		CommitterEmail: parts[5],
		CommitterDate:  normalizeISO8601UTC(parts[6]),
		Message:        strings.TrimSpace(parts[7]),
	}, nil
}

func normalizeISO8601UTC(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if parsed, err := time.Parse(time.RFC3339, trimmed); err == nil {
		return parsed.UTC().Format(time.RFC3339)
	}
	return trimmed
}

func (s *Store) ListPRCommits(slug, baseRev, headRev string) ([]CommitInfo, error) {
	if err := validateGitRef(headRev); err != nil {
		return nil, err
	}
	if baseRev != "" {
		if err := validateGitRef(baseRev); err != nil {
			return nil, err
		}
	}
	barePath := s.bareRepoPath(slug)
	rangeSpec := headRev
	if baseRev != "" {
		rangeSpec = baseRev + ".." + headRev
	}
	out, err := runBareGit(barePath, "log", "--reverse", "--format="+gitLogFormat, "--end-of-options", rangeSpec)
	if err != nil {
		return nil, err
	}
	var commits []CommitInfo
	for _, rec := range strings.Split(out, gitRecordSep) {
		rec = strings.TrimLeft(rec, "\r\n")
		if rec == "" {
			continue
		}
		parts := strings.Split(rec, gitFieldSep)
		if len(parts) < gitCommitFields {
			continue
		}
		commits = append(commits, CommitInfo{
			SHA:            strings.TrimSpace(parts[0]),
			AuthorName:     parts[1],
			AuthorEmail:    parts[2],
			AuthorDate:     normalizeISO8601UTC(parts[3]),
			CommitterName:  parts[4],
			CommitterEmail: parts[5],
			CommitterDate:  normalizeISO8601UTC(parts[6]),
			Message:        strings.TrimSpace(parts[7]),
		})
	}
	return commits, nil
}

func (s *Store) DiffPR(slug, baseRev, headRev string) (string, error) {
	if err := validateGitRef(baseRev); err != nil {
		return "", err
	}
	if err := validateGitRef(headRev); err != nil {
		return "", err
	}
	barePath := s.bareRepoPath(slug)
	diffSpec := baseRev + "..." + headRev
	out, err := runBareGit(barePath, "diff", "--end-of-options", diffSpec)
	if err != nil {
		// Fall back to two-dot diff when merge-base is unavailable.
		return runBareGit(barePath, "diff", "--end-of-options", baseRev, headRev)
	}
	return out, nil
}

func (s *Store) ListPRFiles(slug, baseRev, headRev string) ([]PRFileInfo, error) {
	if err := validateGitRef(baseRev); err != nil {
		return nil, err
	}
	if err := validateGitRef(headRev); err != nil {
		return nil, err
	}
	barePath := s.bareRepoPath(slug)
	diffSpec := baseRev + "..." + headRev
	nameStatusOut, err := runBareGit(barePath, "diff", "--name-status", "--end-of-options", diffSpec)
	if err != nil {
		nameStatusOut, err = runBareGit(barePath, "diff", "--name-status", "--end-of-options", baseRev, headRev)
		if err != nil {
			return nil, err
		}
		diffSpec = ""
	}

	var files []PRFileInfo
	for _, line := range strings.Split(strings.TrimSpace(nameStatusOut), "\n") {
		if line == "" {
			continue
		}
		parts := strings.Split(line, "\t")
		if len(parts) < 2 {
			continue
		}
		statusCode := parts[0]
		filename := parts[len(parts)-1]
		statusName := mapGitStatus(statusCode)

		var numstatOut, patchOut string
		if diffSpec != "" {
			numstatOut, _ = runBareGit(barePath, "diff", "--numstat", "--end-of-options", diffSpec, "--", filename)
			patchOut, _ = runBareGit(barePath, "diff", "-U3", "--end-of-options", diffSpec, "--", filename)
		} else {
			numstatOut, _ = runBareGit(barePath, "diff", "--numstat", "--end-of-options", baseRev, headRev, "--", filename)
			patchOut, _ = runBareGit(barePath, "diff", "-U3", "--end-of-options", baseRev, headRev, "--", filename)
		}

		additions, deletions := parseNumstat(numstatOut)
		patch := extractUnifiedHunks(patchOut)
		blobSHA, _ := runBareGit(barePath, "rev-parse", "--verify", "--end-of-options", headRev+":"+filename)

		files = append(files, PRFileInfo{
			SHA:       strings.TrimSpace(blobSHA),
			Filename:  filename,
			Status:    statusName,
			Additions: additions,
			Deletions: deletions,
			Changes:   additions + deletions,
			Patch:     patch,
		})
	}
	return files, nil
}

func mapGitStatus(code string) string {
	switch {
	case strings.HasPrefix(code, "A"):
		return "added"
	case strings.HasPrefix(code, "D"):
		return "removed"
	case strings.HasPrefix(code, "R"):
		return "renamed"
	case strings.HasPrefix(code, "C"):
		return "copied"
	default:
		return "modified"
	}
}

func parseNumstat(out string) (int, int) {
	line := strings.TrimSpace(out)
	if line == "" {
		return 0, 0
	}
	parts := strings.Split(line, "\t")
	if len(parts) < 2 {
		return 0, 0
	}
	additions, _ := strconv.Atoi(parts[0])
	deletions, _ := strconv.Atoi(parts[1])
	return additions, deletions
}

func extractUnifiedHunks(diffText string) string {
	idx := strings.Index(diffText, "@@ ")
	if idx < 0 {
		return ""
	}
	return strings.TrimRight(diffText[idx:], "\n")
}

// ErrConflict indicates an optimistic-concurrency SHA mismatch on a contents write or delete.
var ErrConflict = errors.New("sha mismatch")

// ContentEntry represents a single entry in a GitHub Contents API directory listing.
type ContentEntry struct {
	Name string `json:"name"`
	Path string `json:"path"`
	SHA  string `json:"sha"`
	Type string `json:"type"`
}

func cleanRepoFilePath(raw string) (string, error) {
	trimmed := strings.Trim(strings.TrimSpace(raw), "/")
	if trimmed == "" {
		return "", fmt.Errorf("empty file path")
	}
	cleaned := filepath.ToSlash(filepath.Clean(trimmed))
	if cleaned == "." || cleaned == ".." || strings.HasPrefix(cleaned, "../") || strings.HasPrefix(cleaned, "/") {
		return "", fmt.Errorf("invalid file path %q", raw)
	}
	return cleaned, nil
}

func (s *Store) ReadPath(slug, rev, filePath string) (isDir bool, data []byte, sha string, entries []ContentEntry, err error) {
	if rev == "" {
		rev = defaultBranchName
	}
	if err := validateGitRef(rev); err != nil {
		return false, nil, "", nil, err
	}
	barePath := s.bareRepoPath(slug)
	trimmed := strings.Trim(strings.TrimSpace(filePath), "/")
	spec := rev
	if trimmed != "" {
		cleanPath, cleanErr := cleanRepoFilePath(trimmed)
		if cleanErr != nil {
			return false, nil, "", nil, cleanErr
		}
		trimmed = cleanPath
		spec = rev + ":" + trimmed
	}
	objType, err := runGit("", "--git-dir", barePath, "cat-file", "-t", "--end-of-options", spec)
	if err != nil {
		return false, nil, "", nil, os.ErrNotExist
	}
	switch strings.TrimSpace(objType) {
	case "blob":
		shaOut, err := runGit("", "--git-dir", barePath, "rev-parse", "--verify", "--end-of-options", spec)
		if err != nil {
			return false, nil, "", nil, os.ErrNotExist
		}
		blob, err := runGitBytes("", "--git-dir", barePath, "show", "--end-of-options", spec)
		if err != nil {
			return false, nil, "", nil, err
		}
		return false, blob, strings.TrimSpace(shaOut), nil, nil
	case "tree", "commit":
		out, err := runGit("", "--git-dir", barePath, "ls-tree", "--end-of-options", spec)
		if err != nil {
			return false, nil, "", nil, err
		}
		entries = []ContentEntry{}
		for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
			if line == "" {
				continue
			}
			tabIdx := strings.IndexByte(line, '\t')
			if tabIdx < 0 {
				continue
			}
			meta := strings.Fields(line[:tabIdx])
			name := line[tabIdx+1:]
			if len(meta) < 3 {
				continue
			}
			entryType := "file"
			if meta[1] == "tree" {
				entryType = "dir"
			}
			entryPath := name
			if trimmed != "" {
				entryPath = trimmed + "/" + name
			}
			entries = append(entries, ContentEntry{
				Name: name,
				Path: entryPath,
				SHA:  meta[2],
				Type: entryType,
			})
		}
		return true, nil, "", entries, nil
	default:
		return false, nil, "", nil, os.ErrNotExist
	}
}

func (s *Store) WriteFile(slug, branch, filePath string, content []byte, expectedSHA, message string) (bool, string, string, error) {
	cleanPath, err := cleanRepoFilePath(filePath)
	if err != nil {
		return false, "", "", err
	}
	if branch == "" {
		branch = defaultBranchName
	}
	if err := validateGitRef(branch); err != nil {
		return false, "", "", err
	}
	if strings.TrimSpace(message) == "" {
		message = "Update " + cleanPath
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	barePath := s.bareRepoPath(slug)
	spec := branch + ":" + cleanPath
	existingSHA, existsErr := runGit("", "--git-dir", barePath, "rev-parse", "--verify", "--end-of-options", spec)
	created := existsErr != nil
	if !created {
		currentSHA := strings.TrimSpace(existingSHA)
		if expectedSHA != "" && currentSHA != expectedSHA {
			return false, "", "", ErrConflict
		}
	}

	workDir, err := os.MkdirTemp("", "mock-github-write-*")
	if err != nil {
		return false, "", "", err
	}
	defer os.RemoveAll(workDir)

	if _, err := runGit("", "clone", "--branch", branch, "--single-branch", "--", barePath, workDir); err != nil {
		return false, "", "", err
	}
	if _, err := runGit(workDir, "config", "user.name", writerAuthorName); err != nil {
		return false, "", "", err
	}
	if _, err := runGit(workDir, "config", "user.email", writerAuthorEmail); err != nil {
		return false, "", "", err
	}
	workRoot, err := os.OpenRoot(workDir)
	if err != nil {
		return false, "", "", err
	}
	defer workRoot.Close()

	localRel := filepath.FromSlash(cleanPath)
	if parentDir := filepath.Dir(localRel); parentDir != "." {
		if err := workRoot.MkdirAll(parentDir, dirPermMode); err != nil {
			return false, "", "", err
		}
	}
	if err := workRoot.WriteFile(localRel, content, filePermMode); err != nil {
		return false, "", "", err
	}
	if _, err := runGit(workDir, "add", "--", cleanPath); err != nil {
		return false, "", "", err
	}
	if _, err := runGit(workDir, "commit", "--allow-empty", "-m", message); err != nil {
		return false, "", "", err
	}
	if _, err := runGit(workDir, "push", "origin", "--", "HEAD:refs/heads/"+branch); err != nil {
		return false, "", "", err
	}
	commitSHA, err := runGit(workDir, "rev-parse", "HEAD")
	if err != nil {
		return false, "", "", err
	}
	blobSHA, err := runGit(workDir, "rev-parse", "--verify", "--end-of-options", "HEAD:"+cleanPath)
	if err != nil {
		return false, "", "", err
	}
	return created, strings.TrimSpace(blobSHA), strings.TrimSpace(commitSHA), nil
}

func (s *Store) DeleteFile(slug, branch, filePath, expectedSHA, message string) (string, error) {
	cleanPath, err := cleanRepoFilePath(filePath)
	if err != nil {
		return "", err
	}
	if branch == "" {
		branch = defaultBranchName
	}
	if err := validateGitRef(branch); err != nil {
		return "", err
	}
	if strings.TrimSpace(message) == "" {
		message = "Delete " + cleanPath
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	barePath := s.bareRepoPath(slug)
	spec := branch + ":" + cleanPath
	existingSHA, existsErr := runGit("", "--git-dir", barePath, "rev-parse", "--verify", "--end-of-options", spec)
	if existsErr != nil {
		return "", os.ErrNotExist
	}
	if expectedSHA != "" && strings.TrimSpace(existingSHA) != expectedSHA {
		return "", ErrConflict
	}

	workDir, err := os.MkdirTemp("", "mock-github-delete-*")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(workDir)

	if _, err := runGit("", "clone", "--branch", branch, "--single-branch", "--", barePath, workDir); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "config", "user.name", writerAuthorName); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "config", "user.email", writerAuthorEmail); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "rm", "--", cleanPath); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "commit", "-m", message); err != nil {
		return "", err
	}
	if _, err := runGit(workDir, "push", "origin", "--", "HEAD:refs/heads/"+branch); err != nil {
		return "", err
	}
	commitSHA, err := runGit(workDir, "rev-parse", "HEAD")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(commitSHA), nil
}

func (s *Store) ReadFile(slug, rev, filePath string) ([]byte, string, error) {
	isDir, data, sha, _, err := s.ReadPath(slug, rev, filePath)
	if err != nil {
		return nil, "", err
	}
	if isDir {
		return nil, "", os.ErrNotExist
	}
	return data, sha, nil
}
