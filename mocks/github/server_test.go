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
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestMockGitHubEndToEnd(t *testing.T) {
	for _, key := range []string{"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"} {
		t.Setenv(key, "")
	}
	dataDir := t.TempDir()
	store, err := NewStore(dataDir, "gke-agentic/eval-infra", "seed")
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	server := NewServer(store, ServerConfig{
		PublicHost: "github-mock.kubeagents-system.svc.cluster.local",
		BotLogin:   "kube-agents-evals[bot]",
	})
	ts := httptest.NewServer(server)
	defer ts.Close()

	// 1. Minty /token returns a plain-text installation token.
	resp, err := http.Post(ts.URL+"/token", "application/json", strings.NewReader(`{"org_name":"gke-agentic","repositories":["eval-infra"],"scope":"platform-agent-scope"}`))
	if err != nil {
		t.Fatalf("POST /token: %v", err)
	}
	tokenBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.HasPrefix(strings.TrimSpace(string(tokenBytes)), "ghs_") {
		t.Fatalf("unexpected /token response: status=%d body=%q", resp.StatusCode, string(tokenBytes))
	}

	// 2. GraphQL viewer returns bot login.
	resp, err = http.Post(ts.URL+"/api/graphql", "application/json", strings.NewReader(`{"query":"{ viewer { login } }"}`))
	if err != nil {
		t.Fatalf("POST /api/graphql: %v", err)
	}
	var gqlResp struct {
		Data struct {
			Viewer struct {
				Login string `json:"login"`
			} `json:"viewer"`
		} `json:"data"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&gqlResp); err != nil {
		t.Fatalf("decode graphql: %v", err)
	}
	resp.Body.Close()
	if gqlResp.Data.Viewer.Login != "kube-agents-evals[bot]" {
		t.Fatalf("viewer login = %q, want kube-agents-evals[bot]", gqlResp.Data.Viewer.Login)
	}

	// 3. Git clone seeded repo over smart HTTP, commit a new PDB file, push a feature branch.
	workDir := t.TempDir()
	cloneDir := filepath.Join(workDir, "repo")
	if _, err := runGit("", "clone", ts.URL+"/gke-agentic/eval-infra.git", cloneDir); err != nil {
		t.Fatalf("git clone: %v", err)
	}
	if _, err := os.Stat(filepath.Join(cloneDir, "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml")); err != nil {
		t.Fatalf("seeded checkout-gateway.yaml missing: %v", err)
	}
	if _, err := os.Stat(filepath.Join(cloneDir, "knowledge/notification-relay-no-pdb.md")); err != nil {
		t.Fatalf("seeded declared-intent note missing: %v", err)
	}
	if _, err := runGit(cloneDir, "config", "user.name", "Platform Agent"); err != nil {
		t.Fatalf("git config user.name: %v", err)
	}
	if _, err := runGit(cloneDir, "config", "user.email", "platform-agent@kube-agents.invalid"); err != nil {
		t.Fatalf("git config user.email: %v", err)
	}
	if _, err := runGit(cloneDir, "checkout", "-b", "platform-agent/add-pdb"); err != nil {
		t.Fatalf("git checkout -b: %v", err)
	}
	pdbContent := "apiVersion: policy/v1\nkind: PodDisruptionBudget\nmetadata:\n  name: checkout-gateway\n  namespace: seeded-reliability\nspec:\n  minAvailable: 1\n"
	pdbPath := filepath.Join(cloneDir, "clusters/seeded-a/seeded-reliability/checkout-gateway-pdb.yaml")
	if err := os.WriteFile(pdbPath, []byte(pdbContent), 0o644); err != nil {
		t.Fatalf("write pdb: %v", err)
	}
	if _, err := runGit(cloneDir, "add", "."); err != nil {
		t.Fatalf("git add: %v", err)
	}
	if _, err := runGit(cloneDir, "commit", "-m", "Add PDB for checkout-gateway"); err != nil {
		t.Fatalf("git commit: %v", err)
	}
	if _, err := runGit(cloneDir, "push", "origin", "platform-agent/add-pdb"); err != nil {
		t.Fatalf("git push: %v", err)
	}

	// 4. Open pull request via GHES /api/v3 prefix and verify /files, /commits, diff, and matching-refs.
	prResp := mustJSONRequest(t, http.MethodPost, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/pulls", map[string]any{
		"title": "Add PodDisruptionBudget for checkout-gateway",
		"body":  "Adds minAvailable: 1 PDB.",
		"head":  "platform-agent/add-pdb",
		"base":  "main",
	}, http.StatusCreated)
	prNumber := int(prResp["number"].(float64))
	if prNumber != 1 {
		t.Fatalf("pr number = %d, want 1", prNumber)
	}
	if gotURL := prResp["html_url"].(string); gotURL != "https://github-mock.kubeagents-system.svc.cluster.local/gke-agentic/eval-infra/pull/1" {
		t.Fatalf("pr html_url = %q", gotURL)
	}
	if commitsCount := int(prResp["commits"].(float64)); commitsCount != 1 {
		t.Fatalf("pr commits = %d, want 1", commitsCount)
	}

	files := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/pulls/1/files", nil, http.StatusOK)
	if len(files) != 1 {
		t.Fatalf("expected 1 changed file, got %d", len(files))
	}
	if files[0]["filename"] != "clusters/seeded-a/seeded-reliability/checkout-gateway-pdb.yaml" || files[0]["status"] != "added" {
		t.Fatalf("unexpected file entry: %#v", files[0])
	}
	if patch, _ := files[0]["patch"].(string); !strings.Contains(patch, "+kind: PodDisruptionBudget") {
		t.Fatalf("unexpected file patch: %q", patch)
	}

	commits := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/pulls/1/commits", nil, http.StatusOK)
	if len(commits) != 1 {
		t.Fatalf("expected 1 PR commit, got %d", len(commits))
	}

	refs := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/git/matching-refs/heads/platform-agent/", nil, http.StatusOK)
	if len(refs) != 1 || refs[0]["ref"] != "refs/heads/platform-agent/add-pdb" {
		t.Fatalf("unexpected matching-refs: %#v", refs)
	}

	// 5. Create ledger issue, label, comment, search, and verify persistence on disk.
	issueResp := mustJSONRequest(t, http.MethodPost, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/issues", map[string]any{
		"title":  "Compliance Audit Ledger",
		"body":   "debug-binding grants cluster-admin in seeded-security",
		"labels": []string{"audit-ledger", "compliance"},
	}, http.StatusCreated)
	issueNum := int(issueResp["number"].(float64))
	if issueNum != 2 {
		t.Fatalf("issue number = %d, want 2", issueNum)
	}
	mustJSONRequest(t, http.MethodPost, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/issues/2/comments", map[string]any{
		"body": "Run completed.",
	}, http.StatusCreated)

	searchResp := mustJSONRequest(t, http.MethodGet, ts.URL+"/api/v3/search/issues?q=repo:gke-agentic/eval-infra+is:issue+label:compliance+debug-binding", nil, http.StatusOK)
	if int(searchResp["total_count"].(float64)) != 1 {
		t.Fatalf("expected 1 search hit, got %#v", searchResp)
	}

	// Verify state.json exists on disk.
	if _, err := os.Stat(filepath.Join(dataDir, "state/gke-agentic/eval-infra/state.json")); err != nil {
		t.Fatalf("state.json not persisted: %v", err)
	}

	// 6. Reset wipes issues, PRs, and feature branches while preserving seeded files.
	mustJSONRequest(t, http.MethodPost, ts.URL+"/_mock/reset", nil, http.StatusOK)

	issuesAfter := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/issues?state=all", nil, http.StatusOK)
	if len(issuesAfter) != 0 {
		t.Fatalf("expected 0 issues after reset, got %d", len(issuesAfter))
	}
	refsAfter := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/git/matching-refs/heads/platform-agent/", nil, http.StatusOK)
	if len(refsAfter) != 0 {
		t.Fatalf("expected 0 feature branches after reset, got %d", len(refsAfter))
	}
	contents := mustJSONRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", nil, http.StatusOK)
	if contents["type"] != "file" {
		t.Fatalf("expected seeded file after reset, got %#v", contents)
	}

	// 7. Contents API PUT (create & update), directory GET, SHA conflict, and DELETE.
	plantedContent := "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
	putCreated := mustJSONRequest(t, http.MethodPut, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/kustomization.yaml", map[string]any{
		"message": "plant kustomization",
		"content": base64.StdEncoding.EncodeToString([]byte(plantedContent)),
		"branch":  "main",
	}, http.StatusCreated)
	createdContentObj := putCreated["content"].(map[string]any)
	firstSHA := createdContentObj["sha"].(string)
	if firstSHA == "" {
		t.Fatalf("expected non-empty blob sha on PUT create")
	}

	dirEntries := mustJSONArrayRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability?ref=main", nil, http.StatusOK)
	if len(dirEntries) != 2 {
		t.Fatalf("expected 2 entries in seeded-reliability dir, got %d: %#v", len(dirEntries), dirEntries)
	}

	// Wrong SHA returns 409 Conflict.
	mustJSONRequest(t, http.MethodPut, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/kustomization.yaml", map[string]any{
		"message": "bad sha update",
		"content": base64.StdEncoding.EncodeToString([]byte("updated\n")),
		"branch":  "main",
		"sha":     "0000000000000000000000000000000000000000",
	}, http.StatusConflict)

	// Matching SHA updates the file.
	putUpdated := mustJSONRequest(t, http.MethodPut, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/kustomization.yaml", map[string]any{
		"message": "update kustomization",
		"content": base64.StdEncoding.EncodeToString([]byte(plantedContent + "# updated\n")),
		"branch":  "main",
		"sha":     firstSHA,
	}, http.StatusOK)
	secondSHA := putUpdated["content"].(map[string]any)["sha"].(string)
	if secondSHA == "" || secondSHA == firstSHA {
		t.Fatalf("expected new blob sha after update, got %q (prev %q)", secondSHA, firstSHA)
	}

	// DELETE removes the file from main.
	mustJSONRequest(t, http.MethodDelete, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/kustomization.yaml", map[string]any{
		"message": "remove kustomization",
		"sha":     secondSHA,
		"branch":  "main",
	}, http.StatusOK)
	mustJSONRequest(t, http.MethodGet, ts.URL+"/api/v3/repos/gke-agentic/eval-infra/contents/clusters/seeded-a/seeded-reliability/kustomization.yaml?ref=main", nil, http.StatusNotFound)
}

func mustJSONRequest(t *testing.T, method, url string, body any, wantStatus int) map[string]any {
	t.Helper()
	var reader io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			t.Fatalf("marshal: %v", err)
		}
		reader = bytes.NewReader(encoded)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, url, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != wantStatus {
		t.Fatalf("%s %s status=%d want=%d body=%s", method, url, resp.StatusCode, wantStatus, string(raw))
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("decode %s %s: %v (raw=%s)", method, url, err, string(raw))
	}
	return out
}

func mustJSONArrayRequest(t *testing.T, method, url string, body any, wantStatus int) []map[string]any {
	t.Helper()
	req, err := http.NewRequest(method, url, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, url, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != wantStatus {
		t.Fatalf("%s %s status=%d want=%d body=%s", method, url, resp.StatusCode, wantStatus, string(raw))
	}
	var out []map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("decode %s %s: %v (raw=%s)", method, url, err, string(raw))
	}
	return out
}

func TestSecurityInputValidation(t *testing.T) {
	for _, key := range []string{"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"} {
		t.Setenv(key, "")
	}
	dataDir := t.TempDir()
	store, err := NewStore(dataDir, "gke-agentic/eval-infra", "seed")
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	server := NewServer(store, ServerConfig{
		PublicHost: "github-mock.kubeagents-system.svc.cluster.local",
		BotLogin:   "kube-agents-evals[bot]",
	})
	ts := httptest.NewServer(server)
	defer ts.Close()

	// Search issues rejects path traversal in repo: filter.
	resp, err := http.Get(ts.URL + "/api/v3/search/issues?q=repo:../../etc/passwd")
	if err != nil {
		t.Fatalf("GET search traversal: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("search traversal status = %d, want %d", resp.StatusCode, http.StatusBadRequest)
	}

	// Git ref helpers reject leading-dash flag injection.
	if _, err := store.ResolveRef("gke-agentic/eval-infra", "--help"); err == nil {
		t.Fatalf("ResolveRef accepted leading-dash ref")
	}
	if _, _, _, _, err := store.ReadPath("gke-agentic/eval-infra", "--upload-pack=sh", "README.md"); err == nil {
		t.Fatalf("ReadPath accepted leading-dash ref")
	}
	if _, _, _, err := store.WriteFile("gke-agentic/eval-infra", "-c", "test.txt", []byte("x"), "", "msg"); err == nil {
		t.Fatalf("WriteFile accepted leading-dash branch")
	}
}
