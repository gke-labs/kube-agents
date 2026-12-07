package main

import (
	"net/http"
	"testing"
)

// A project repository the cluster holds round-trips through a console save,
// takes no base branch, and makes the layout custom, as a context one does.
func TestRepositoriesSetKeepsAProjectRepository(t *testing.T) {
	s := newServer(config{ListenPort: "8080", ModelName: "gemini-3.5-flash"})
	s.kube = nil
	repos := []repositoryInfo{
		{Repository: "org/infra", Role: "gitops", BaseBranch: "main"},
		{Repository: "org/plans", Role: "project"},
	}
	if rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", repositoriesSetRequest{Repositories: repos}); rec.Code != http.StatusOK {
		t.Fatalf("save with a project repository: status %d: %s", rec.Code, rec.Body)
	}
	withBranch := []repositoryInfo{
		{Repository: "org/infra", Role: "gitops"},
		{Repository: "org/plans", Role: "project", BaseBranch: "main"},
	}
	if rec := postJSON(t, s.handleRepositoriesSet, "/api/repositories", repositoriesSetRequest{Repositories: withBranch}); rec.Code != http.StatusBadRequest {
		t.Fatalf("a project repository with a base branch: status %d, want 400", rec.Code)
	}
	if got := deriveTopology(repos, ""); got != "custom" {
		t.Errorf("topology = %q, want custom", got)
	}
}
