// Copyright 2026 The Kubernetes Authors.
// Licensed under the Apache License, Version 2.0 (the "License");

package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/cgi" // #nosec G504 -- Go 1.27+ is unaffected by Go <1.6.3 CVE-2016-5386; cgi delegates smart-HTTP to git-http-backend
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

const (
	gitBin          = "git"
	gitCmdTimeout   = 30 * time.Second
	gitSuffix       = ".git"
	refsHeadsPrefix = "refs/heads/"
	gitNoSystemEnv  = "GIT_CONFIG_NOSYSTEM=1"
	gitNoGlobalEnv  = "GIT_CONFIG_GLOBAL=/dev/null"
)

type gitStore struct{ reposDir, bareDir, defaultBranch, backendBin string }
type gitRef struct{ Ref, SHA string }
type gitCommit struct {
	SHA, AuthorName, AuthorEmail, AuthorDate, CommitterName, CommitterMail, CommitterDate, Message string
}
type prFile struct {
	Filename  string  `json:"filename"`
	Status    string  `json:"status"`
	SHA       string  `json:"sha"`
	Additions int     `json:"additions"`
	Deletions int     `json:"deletions"`
	Changes   int     `json:"changes"`
	Patch     *string `json:"patch,omitempty"`
}

func newGitStore(cfg Config) (*gitStore, error) {
	ctx, cancel := context.WithTimeout(context.Background(), gitCmdTimeout)
	defer cancel()
	backend := "/usr/lib/git-core/git-http-backend"
	if out, err := exec.CommandContext(ctx, gitBin, "--exec-path").Output(); err == nil {
		if p := filepath.Join(strings.TrimSpace(string(out)), "git-http-backend"); fileExists(p) {
			backend = p
		}
	}
	if !fileExists(backend) {
		return nil, errors.New("git-http-backend not found")
	}
	absDir, err := filepath.Abs(cfg.ReposDir)
	if err != nil {
		return nil, err
	}
	return &gitStore{absDir, filepath.Join(absDir, cfg.Owner, cfg.Repo+gitSuffix), cfg.DefaultBranch, backend}, nil
}

func fileExists(p string) bool { info, err := os.Stat(p); return err == nil && !info.IsDir() }

func (g *gitStore) run(ctx context.Context, dir string, extraEnv []string, args ...string) ([]byte, error) {
	runCtx, cancel := context.WithTimeout(ctx, gitCmdTimeout)
	defer cancel()
	cmd := exec.CommandContext(runCtx, gitBin, args...) // #nosec G204 -- constant git binary; all args are static or untainted SHAs/paths from git stdout
	cmd.Dir = dir
	cmd.Env = append(append(os.Environ(), gitNoSystemEnv, gitNoGlobalEnv), extraEnv...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("git %s: %w (%s)", strings.Join(args, " "), err, strings.TrimSpace(stderr.String()))
	}
	return out, nil
}

func (g *gitStore) bare(ctx context.Context, args ...string) ([]byte, error) {
	return g.run(ctx, g.reposDir, nil, append([]string{"--git-dir", g.bareDir}, args...)...)
}

func (g *gitStore) seed(ctx context.Context) error {
	if err := os.RemoveAll(g.bareDir); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(g.bareDir), 0o750); err != nil {
		return err
	}
	for _, args := range [][]string{
		{"init", "--bare", "-b", g.defaultBranch, g.bareDir},
		{"--git-dir", g.bareDir, "config", "http.receivepack", "true"},
		{"--git-dir", g.bareDir, "config", "uploadpack.allowFilter", "true"},
		{"--git-dir", g.bareDir, "config", "uploadpack.allowAnySHA1InWant", "true"},
	} {
		if _, err := g.run(ctx, filepath.Dir(g.bareDir), nil, args...); err != nil {
			return err
		}
	}
	work, err := os.MkdirTemp("", "mock-github-seed-*")
	if err != nil {
		return err
	}
	defer func() { _ = os.RemoveAll(work) }()
	if err := os.WriteFile(filepath.Join(work, "README.md"), []byte("# Mock Eval GitOps Repository\n"), 0o600); err != nil {
		return err
	}
	env := []string{
		"GIT_AUTHOR_NAME=Mock Eval Seed", "GIT_AUTHOR_EMAIL=seed@kube-agents.invalid",
		"GIT_COMMITTER_NAME=Mock Eval Seed", "GIT_COMMITTER_EMAIL=seed@kube-agents.invalid",
	}
	for _, args := range [][]string{
		{"init", "-b", g.defaultBranch},
		{"add", "-A"},
		{"commit", "-m", "chore: seed mock gitops repository"},
		{"push", g.bareDir, refsHeadsPrefix + g.defaultBranch},
	} {
		if _, err := g.run(ctx, work, env, args...); err != nil {
			return err
		}
	}
	_, err = g.bare(ctx, "symbolic-ref", "HEAD", refsHeadsPrefix+g.defaultBranch)
	return err
}

func (g *gitStore) serveSmartHTTP(w http.ResponseWriter, r *http.Request, remoteUser string) {
	(&cgi.Handler{
		Path: g.backendBin,
		Dir:  g.reposDir,
		Env:  []string{gitNoSystemEnv, gitNoGlobalEnv, "GIT_PROJECT_ROOT=" + g.reposDir, "GIT_HTTP_EXPORT_ALL=1", "REMOTE_USER=" + remoteUser},
	}).ServeHTTP(w, r)
}

// resolveRef resolves a branch name, full refs/heads/ ref, "HEAD", or reachable commit SHA
// without ever passing user-supplied strings into git subprocess arguments.
func (g *gitStore) resolveRef(ctx context.Context, ref string) (string, bool) {
	if ref == "" {
		return "", false
	}
	if ref == "HEAD" {
		ref = refsHeadsPrefix + g.defaultBranch
	}
	refs, err := g.listRefs(ctx, "")
	if err == nil {
		for _, r := range refs {
			if r.Ref == ref || r.Ref == refsHeadsPrefix+ref {
				return r.SHA, true
			}
		}
	}
	if len(ref) < 4 || !isHex(ref) {
		return "", false
	}
	want := strings.ToLower(ref)
	out, err := g.bare(ctx, "rev-list", "--all")
	if err != nil {
		return "", false
	}
	for _, line := range strings.Split(strings.TrimSpace(string(out)), "\n") {
		if line != "" && (line == want || strings.HasPrefix(line, want)) {
			return line, true
		}
	}
	return "", false
}

func isHex(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')) {
			return false
		}
	}
	return true
}

func (g *gitStore) listRefs(ctx context.Context, prefix string) ([]gitRef, error) {
	out, err := g.bare(ctx, "for-each-ref", "--format=%(refname) %(objectname)", refsHeadsPrefix)
	if err != nil {
		return nil, err
	}
	wantPrefix := refsHeadsPrefix + strings.TrimPrefix(prefix, "/")
	var refs []gitRef
	for _, line := range strings.Split(strings.TrimSpace(string(out)), "\n") {
		if p := strings.SplitN(line, " ", 2); len(p) == 2 && strings.HasPrefix(p[0], wantPrefix) {
			refs = append(refs, gitRef{p[0], p[1]})
		}
	}
	return refs, nil
}

func (g *gitStore) logCommits(ctx context.Context, revRange string, limit int, reverse bool) ([]gitCommit, error) {
	args := []string{"log", "--format=%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%B%x1e"}
	if reverse {
		args = append(args, "--reverse")
	}
	out, err := g.bare(ctx, append(args, revRange)...)
	if err != nil {
		return nil, err
	}
	var commits []gitCommit
	for _, rec := range strings.Split(string(out), "\x1e") {
		if f := strings.Split(strings.TrimLeft(rec, "\n"), "\x1f"); len(f) >= 8 {
			commits = append(commits, gitCommit{
				SHA: f[0], AuthorName: f[1], AuthorEmail: f[2], AuthorDate: f[3],
				CommitterName: f[4], CommitterMail: f[5], CommitterDate: f[6],
				Message: strings.TrimRight(f[7], "\n"),
			})
		}
	}
	if limit > 0 && len(commits) > limit {
		commits = commits[:limit]
	}
	return commits, nil
}

func (g *gitStore) diffFiles(ctx context.Context, baseSHA, headSHA string) ([]prFile, error) {
	rawOut, err := g.bare(ctx, "diff", "--raw", "--no-renames", "--no-abbrev", "-z", baseSHA, headSHA)
	if err != nil {
		return nil, err
	}
	tokens := bytes.Split(rawOut, []byte{0})
	var files []prFile
	for i := 0; i+1 < len(tokens); i += 2 {
		fields := strings.Fields(strings.TrimPrefix(string(tokens[i]), ":"))
		if len(fields) < 5 {
			continue
		}
		name, sha, status := string(tokens[i+1]), fields[3], "modified"
		if strings.HasPrefix(fields[4], "A") {
			status = "added"
		} else if strings.HasPrefix(fields[4], "D") {
			status, sha = "removed", fields[2]
		}
		f := prFile{Filename: name, Status: status, SHA: sha}
		if patchOut, pErr := g.bare(ctx, "diff", "--no-renames", "-U3", baseSHA, headSHA, "--", name); pErr == nil && len(patchOut) > 0 {
			lines := strings.Split(strings.TrimRight(string(patchOut), "\n"), "\n")
			if j := slices.IndexFunc(lines, func(l string) bool { return strings.HasPrefix(l, "@@") }); j >= 0 {
				var adds, dels int
				for _, hl := range lines[j:] {
					if strings.HasPrefix(hl, "+") {
						adds++
					} else if strings.HasPrefix(hl, "-") {
						dels++
					}
				}
				p := strings.Join(lines[j:], "\n")
				f.Patch, f.Additions, f.Deletions, f.Changes = &p, adds, dels, adds+dels
			}
		}
		files = append(files, f)
	}
	return files, nil
}
