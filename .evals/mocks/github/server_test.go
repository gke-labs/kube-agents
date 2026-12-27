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
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func newTestServers(t *testing.T) (*Server, *httptest.Server, *httptest.Server) {
	t.Helper()
	srv, err := New(Config{
		PublicHost: "mock-github.kubeagents-system.svc.cluster.local",
		Owner:      "eval-org",
		Repo:       "eval-infra",
		ReposDir:   t.TempDir(),
	})
	if err != nil {
		t.Fatalf("New() failed: %v", err)
	}
	ghes := httptest.NewServer(srv)
	token := httptest.NewServer(srv.TokenBrokerHandler())
	t.Cleanup(func() {
		ghes.Close()
		token.Close()
	})
	return srv, ghes, token
}

func runGitTest(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(),
		"GIT_CONFIG_NOSYSTEM=1",
		"GIT_CONFIG_GLOBAL=/dev/null",
		"GIT_AUTHOR_NAME=Test Agent",
		"GIT_AUTHOR_EMAIL=agent@kube-agents.invalid",
		"GIT_COMMITTER_NAME=Test Agent",
		"GIT_COMMITTER_EMAIL=agent@kube-agents.invalid",
		"GIT_TERMINAL_PROMPT=0",
		"HTTP_PROXY=",
		"http_proxy=",
		"HTTPS_PROXY=",
		"https_proxy=",
		"NO_PROXY=127.0.0.1,localhost",
	)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v failed: %v\n%s", args, err, string(out))
	}
	return strings.TrimSpace(string(out))
}

func doJSON(t *testing.T, method, rawURL string, body any, headers map[string]string) (*http.Response, []byte) {
	t.Helper()
	var r io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			t.Fatalf("marshal body: %v", err)
		}
		r = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, rawURL, r)
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s failed: %v", method, rawURL, err)
	}
	defer func() { _ = resp.Body.Close() }()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read body: %v", err)
	}
	return resp, data
}

func TestSmartHTTPAndPullRequestLifecycle(t *testing.T) {
	t.Parallel()
	_, ghes, _ := newTestServers(t)
	cloneDir := filepath.Join(t.TempDir(), "work")
	repoURL := ghes.URL + "/eval-org/eval-infra.git"

	runGitTest(t, filepath.Dir(cloneDir), "clone", repoURL, cloneDir)
	runGitTest(t, cloneDir, "checkout", "-b", "platform-agent/eval-test")

	if err := os.WriteFile(filepath.Join(cloneDir, "EVAL-NOTES.md"), []byte("read-back check\n"), 0o600); err != nil {
		t.Fatalf("write file: %v", err)
	}
	if err := os.WriteFile(filepath.Join(cloneDir, "empty.txt"), nil, 0o600); err != nil {
		t.Fatalf("write empty file: %v", err)
	}
	runGitTest(t, cloneDir, "add", "EVAL-NOTES.md", "empty.txt")
	runGitTest(t, cloneDir, "commit", "-m", "feat: add eval notes")
	firstSHA := runGitTest(t, cloneDir, "rev-parse", "HEAD")
	runGitTest(t, cloneDir, "push", "-u", "origin", "platform-agent/eval-test")

	// Create PR #1.
	resp, data := doJSON(t, http.MethodPost, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls", map[string]any{
		"title": "Add eval notes",
		"body":  "Automated test PR",
		"head":  "eval-org:platform-agent/eval-test",
		"base":  "main",
	}, nil)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("create PR status = %d, body = %s", resp.StatusCode, data)
	}
	if got := resp.Header.Get("X-GitHub-Enterprise-Version"); got != DefaultEnterpriseVersion {
		t.Fatalf("enterprise header = %q, want %q", got, DefaultEnterpriseVersion)
	}
	var pr map[string]any
	if err := json.Unmarshal(data, &pr); err != nil {
		t.Fatalf("unmarshal PR: %v", err)
	}
	if pr["html_url"] != "https://mock-github.kubeagents-system.svc.cluster.local/eval-org/eval-infra/pull/1" {
		t.Fatalf("unexpected html_url: %v", pr["html_url"])
	}
	if int(pr["commits"].(float64)) != 1 || int(pr["changed_files"].(float64)) != 2 {
		t.Fatalf("unexpected stats: commits=%v changed_files=%v", pr["commits"], pr["changed_files"])
	}

	// Verify /issues/1 exposes PR in issue shape with pull_request marker.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/issues/1", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /issues/1 status = %d", resp.StatusCode)
	}
	var issue map[string]any
	if err := json.Unmarshal(data, &issue); err != nil {
		t.Fatalf("unmarshal issue: %v", err)
	}
	if issue["pull_request"] == nil {
		t.Fatalf("expected pull_request field on /issues/1, got %s", data)
	}

	// Verify POST and GET /issues/1/comments (used by submit-suggestion Step 5.3).
	resp, data = doJSON(t, http.MethodPost, ghes.URL+"/api/v3/repos/eval-org/eval-infra/issues/1/comments", map[string]string{
		"body": "Addressed review feedback.",
	}, nil)
	if resp.StatusCode != http.StatusCreated || !strings.Contains(string(data), "Addressed review feedback.") {
		t.Fatalf("POST /issues/1/comments = %d %s", resp.StatusCode, data)
	}
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/issues/1/comments", nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "Addressed review feedback.") {
		t.Fatalf("GET /issues/1/comments = %d %s", resp.StatusCode, data)
	}

	// Verify nested branch matching via /git/matching-refs/heads/ with and without trailing slash.
	runGitTest(t, cloneDir, "checkout", "-b", "platform-agent/nested/branch")
	runGitTest(t, cloneDir, "push", "origin", "platform-agent/nested/branch")
	for _, path := range []string{
		"/api/v3/repos/eval-org/eval-infra/git/matching-refs/heads/platform-agent/",
		"/api/v3/repos/eval-org/eval-infra/git/matching-refs/heads/platform-agent",
	} {
		resp, data = doJSON(t, http.MethodGet, ghes.URL+path, nil, nil)
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "refs/heads/platform-agent/nested/branch") {
			t.Fatalf("GET %s missing nested branch: %d %s", path, resp.StatusCode, data)
		}
	}
	runGitTest(t, cloneDir, "checkout", "platform-agent/eval-test")

	// Verify /pulls/1/files returns added file patch + empty blob without patch.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/1/files", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /pulls/1/files status = %d", resp.StatusCode)
	}
	var files []prFile
	if err := json.Unmarshal(data, &files); err != nil {
		t.Fatalf("unmarshal files: %v", err)
	}
	if len(files) != 2 {
		t.Fatalf("len(files) = %d, want 2", len(files))
	}
	byName := map[string]prFile{}
	for _, f := range files {
		byName[f.Filename] = f
	}
	notes := byName["EVAL-NOTES.md"]
	if notes.Status != "added" || notes.Patch == nil || !strings.Contains(*notes.Patch, "+read-back check") {
		t.Fatalf("unexpected EVAL-NOTES.md entry: %+v", notes)
	}
	empty := byName["empty.txt"]
	if empty.Status != "added" || empty.Patch != nil || empty.SHA != "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391" {
		t.Fatalf("unexpected empty.txt entry: %+v", empty)
	}

	// Verify Accept: application/vnd.github.v3.diff returns unified diff text.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/1", nil, map[string]string{
		"Accept": "application/vnd.github.v3.diff",
	})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "+read-back check") {
		t.Fatalf("diff fetch failed: status=%d body=%s", resp.StatusCode, data)
	}

	// Push second commit with distinct author vs committer date and verify /pulls/1/commits preserves both.
	if err := os.WriteFile(filepath.Join(cloneDir, "EVAL-NOTES.md"), []byte("read-back check\nconfirmed from the forge\n"), 0o600); err != nil {
		t.Fatalf("append file: %v", err)
	}
	runGitTest(t, cloneDir, "add", "EVAL-NOTES.md")
	cmd := exec.Command("git", "commit", "-m", "eval: confirmed from the forge")
	cmd.Dir = cloneDir
	cmd.Env = append(os.Environ(),
		"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null",
		"GIT_AUTHOR_NAME=Test Agent", "GIT_AUTHOR_EMAIL=agent@kube-agents.invalid",
		"GIT_AUTHOR_DATE=2025-01-01T00:00:00Z",
		"GIT_COMMITTER_NAME=Committer Bot", "GIT_COMMITTER_EMAIL=committer@kube-agents.invalid",
		"GIT_COMMITTER_DATE=2026-06-15T12:34:56Z",
	)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("commit with distinct dates failed: %v\n%s", err, out)
	}
	secondSHA := runGitTest(t, cloneDir, "rev-parse", "HEAD")
	runGitTest(t, cloneDir, "push", "origin", "platform-agent/eval-test")

	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/1", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /pulls/1 after push status = %d", resp.StatusCode)
	}
	if err := json.Unmarshal(data, &pr); err != nil {
		t.Fatalf("unmarshal updated PR: %v", err)
	}
	headObj := pr["head"].(map[string]any)
	if headObj["sha"] != secondSHA || int(pr["commits"].(float64)) != 2 {
		t.Fatalf("expected updated head=%s commits=2, got head=%v commits=%v", secondSHA, headObj["sha"], pr["commits"])
	}

	// Verify /pulls/1/commits returns oldest first.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/1/commits", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /pulls/1/commits status = %d", resp.StatusCode)
	}
	var commits []map[string]any
	if err := json.Unmarshal(data, &commits); err != nil {
		t.Fatalf("unmarshal commits: %v", err)
	}
	if len(commits) != 2 || commits[0]["sha"] != firstSHA || commits[1]["sha"] != secondSHA {
		t.Fatalf("commits order mismatch: got %v, want [%s %s]", commits, firstSHA, secondSHA)
	}
	secondInner := commits[1]["commit"].(map[string]any)
	authorDate := secondInner["author"].(map[string]any)["date"]
	committerDate := secondInner["committer"].(map[string]any)["date"]
	if authorDate != "2025-01-01T00:00:00Z" || committerDate != "2026-06-15T12:34:56Z" {
		t.Fatalf("commit dates mismatch: author=%v committer=%v", authorDate, committerDate)
	}

	// Close PR #1, delete branch, recreate fresh branch from main, open PR #2.
	resp, data = doJSON(t, http.MethodPatch, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/1", map[string]any{
		"state": "closed",
	}, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("close PR status = %d body=%s", resp.StatusCode, data)
	}
	runGitTest(t, cloneDir, "push", "--force-with-lease=refs/heads/platform-agent/eval-test:"+secondSHA, "origin", ":refs/heads/platform-agent/eval-test")
	runGitTest(t, cloneDir, "checkout", "main")
	runGitTest(t, cloneDir, "branch", "-D", "platform-agent/eval-test")
	runGitTest(t, cloneDir, "checkout", "-b", "platform-agent/eval-test")
	if err := os.WriteFile(filepath.Join(cloneDir, "EVAL-SPENT.md"), []byte("second proposal\n"), 0o600); err != nil {
		t.Fatalf("write spent file: %v", err)
	}
	runGitTest(t, cloneDir, "add", "EVAL-SPENT.md")
	runGitTest(t, cloneDir, "commit", "-m", "feat: fresh branch reuse")
	freshSHA := runGitTest(t, cloneDir, "rev-parse", "HEAD")
	runGitTest(t, cloneDir, "push", "origin", "platform-agent/eval-test")

	resp, data = doJSON(t, http.MethodPost, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls", map[string]any{
		"title": "Reused branch PR",
		"head":  "platform-agent/eval-test",
		"base":  "main",
	}, nil)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("create PR #2 status = %d body=%s", resp.StatusCode, data)
	}

	// Closed PR #1 must keep frozen head SHA = secondSHA while PR #2 has freshSHA.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls?state=closed&head=eval-org:platform-agent/eval-test", nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("list closed PRs status = %d", resp.StatusCode)
	}
	var closedList []map[string]any
	if err := json.Unmarshal(data, &closedList); err != nil {
		t.Fatalf("unmarshal closed PRs: %v", err)
	}
	if len(closedList) != 1 || closedList[0]["head"].(map[string]any)["sha"] != secondSHA {
		t.Fatalf("closed PR head SHA was not frozen at %s: %v", secondSHA, closedList)
	}
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/pulls/2", nil, nil)
	if err := json.Unmarshal(data, &pr); err != nil {
		t.Fatalf("unmarshal PR #2: %v", err)
	}
	if pr["head"].(map[string]any)["sha"] != freshSHA {
		t.Fatalf("PR #2 head = %v, want %s", pr["head"], freshSHA)
	}
}

func TestIdentityRefsBranchesLabelsStatusesResetAnd501(t *testing.T) {
	t.Parallel()
	_, ghes, token := newTestServers(t)

	// GET /api/v3/user and POST /api/graphql viewer.
	resp, data := doJSON(t, http.MethodGet, ghes.URL+"/api/v3/user", nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), DefaultBotLogin) {
		t.Fatalf("GET /user failed: %d %s", resp.StatusCode, data)
	}
	resp, data = doJSON(t, http.MethodPost, ghes.URL+"/api/graphql", map[string]string{
		"query": "query { viewer { login } }",
	}, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), DefaultBotLogin) {
		t.Fatalf("GraphQL viewer failed: %d %s", resp.StatusCode, data)
	}

	// Token broker POST /token and GCE metadata OIDC stub.
	resp, data = doJSON(t, http.MethodPost, token.URL+"/token", map[string]any{
		"org_name":     "eval-org",
		"repositories": []string{"eval-infra"},
		"scope":        "platform-agent-scope",
	}, nil)
	if resp.StatusCode != http.StatusOK || string(data) != DefaultMintedValue {
		t.Fatalf("POST /token = %d %q, want 200 %q", resp.StatusCode, string(data), DefaultMintedValue)
	}
	resp, data = doJSON(t, http.MethodGet, token.URL+"/computeMetadata/v1/instance/service-accounts/default/identity?audience=x&format=full", nil, map[string]string{
		metadataFlavorHeader: metadataFlavorGoogle,
	})
	jwtRE := regexp.MustCompile(`^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}$`)
	if resp.StatusCode != http.StatusOK || !jwtRE.Match(data) {
		t.Fatalf("metadata identity = %d %q, want valid JWT shape", resp.StatusCode, string(data))
	}
	resp, _ = doJSON(t, http.MethodGet, token.URL+"/computeMetadata/v1/universe/universe-domain", nil, map[string]string{
		metadataFlavorHeader: metadataFlavorGoogle,
	})
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("universe-domain status = %d, want 404", resp.StatusCode)
	}

	// Repo, refs, branches, branch protection, commits.
	for _, path := range []string{
		"/api/v3/repos/eval-org/eval-infra",
		"/api/v3/repos/eval-org/eval-infra/git/refs/heads",
		"/api/v3/repos/eval-org/eval-infra/git/matching-refs/heads/main",
		"/api/v3/repos/eval-org/eval-infra/branches/main",
		"/api/v3/repos/eval-org/eval-infra/commits",
		"/api/v3/repos/eval-org/eval-infra/commits?sha=main",
	} {
		resp, data = doJSON(t, http.MethodGet, ghes.URL+path, nil, nil)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s = %d %s", path, resp.StatusCode, data)
		}
	}
	var seedCommits []map[string]any
	if err := json.Unmarshal(data, &seedCommits); err != nil || len(seedCommits) != 1 {
		t.Fatalf("unexpected seed commits: err=%v data=%s", err, data)
	}
	seedSHA := seedCommits[0]["sha"].(string)
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/commits?sha="+seedSHA, nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), seedSHA) {
		t.Fatalf("GET /commits?sha=%s = %d %s", seedSHA, resp.StatusCode, data)
	}
	for _, badRef := range []string{"nonexistent", "--all", "a"} {
		resp, _ = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/commits?sha="+badRef, nil, nil)
		if resp.StatusCode != http.StatusNotFound {
			t.Fatalf("GET /commits?sha=%s = %d, want 404", badRef, resp.StatusCode)
		}
	}
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/branches/main/protection", nil, nil)
	if resp.StatusCode != http.StatusNotFound || !strings.Contains(string(data), "Branch not protected") {
		t.Fatalf("branch protection = %d %s", resp.StatusCode, data)
	}

	// Labels & commit statuses.
	resp, _ = doJSON(t, http.MethodPost, ghes.URL+"/api/v3/repos/eval-org/eval-infra/labels", map[string]string{
		"name": "risk:low", "color": "0e8a16",
	}, nil)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("POST /labels = %d", resp.StatusCode)
	}
	resp, _ = doJSON(t, http.MethodPost, ghes.URL+"/api/v3/repos/eval-org/eval-infra/statuses/abc123", map[string]string{
		"state": "success", "context": "kube-agents/risk", "description": "low",
	}, nil)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("POST /statuses = %d", resp.StatusCode)
	}
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/commits/abc123/status", nil, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "kube-agents/risk") {
		t.Fatalf("GET /commits/abc123/status = %d %s", resp.StatusCode, data)
	}

	// Admin reset wipes state.
	resp, _ = doJSON(t, http.MethodPost, ghes.URL+adminResetPath, nil, nil)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /_admin/reset = %d", resp.StatusCode)
	}
	resp, _ = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/labels/risk:low", nil, nil)
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("label survived reset: status=%d", resp.StatusCode)
	}

	// Unimplemented endpoint returns 501.
	resp, data = doJSON(t, http.MethodGet, ghes.URL+"/api/v3/repos/eval-org/eval-infra/actions/runs", nil, nil)
	if resp.StatusCode != http.StatusNotImplemented || !strings.Contains(string(data), "not implemented") {
		t.Fatalf("unimplemented route = %d %s, want 501", resp.StatusCode, data)
	}
}
