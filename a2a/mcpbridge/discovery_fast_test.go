package mcpbridge

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

type currentContextStubCluster struct {
	mu          sync.Mutex
	curCtx      string
	calls       []string
	byFilter    map[string][]DeploymentProfile
	errByFilter map[string]error
	mcpURL      string
}

func (c *currentContextStubCluster) CurrentContext() (string, error) {
	return c.curCtx, nil
}

func (c *currentContextStubCluster) DiscoverDeployments(_ context.Context, filter string) ([]DeploymentProfile, error) {
	c.mu.Lock()
	c.calls = append(c.calls, filter)
	profs := append([]DeploymentProfile(nil), c.byFilter[filter]...)
	err := c.errByFilter[filter]
	c.mu.Unlock()
	return profs, err
}

func (c *currentContextStubCluster) PopulateDeploymentCredentials(_ context.Context, prof *DeploymentProfile) error {
	if prof != nil {
		prof.MCPToken = "test-token"
	}
	return nil
}

type noopURLTunnel struct{ url string }

func (t noopURLTunnel) MCPURL() string { return t.url }
func (t noopURLTunnel) Restart()       {}
func (t noopURLTunnel) Close()         {}

func (c *currentContextStubCluster) StartGatewayPortForward(_ context.Context, _ DeploymentProfile) (Tunnel, error) {
	return noopURLTunnel{url: c.mcpURL}, nil
}

func TestEnsureConnectedProbesCurrentContextFirst(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	}))
	defer gw.Close()

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	cluster := &currentContextStubCluster{
		curCtx: "ctx-current",
		mcpURL: gw.URL,
		byFilter: map[string][]DeploymentProfile{
			"ctx-current": {{
				Name:              "cur-cluster",
				ClusterName:       "cur-cluster",
				KubeContext:       "ctx-current",
				Namespace:         "kubeagents-system",
				PlatformAgentName: "platform-agent",
				Ready:             true,
			}},
		},
	}
	srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	if _, err := srv.ensureConnected(context.Background()); err != nil {
		t.Fatalf("ensureConnected() failed: %v", err)
	}
	cluster.mu.Lock()
	calls := append([]string(nil), cluster.calls...)
	cluster.mu.Unlock()
	if len(calls) != 1 || calls[0] != "ctx-current" {
		t.Fatalf("DiscoverDeployments calls = %v, want single current-context probe [ctx-current]", calls)
	}
}

func TestEnsureConnectedNegativeDiscoveryCache(t *testing.T) {
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	cluster := &currentContextStubCluster{
		curCtx: "",
		errByFilter: map[string]error{
			"": errors.New("all contexts failed"),
		},
	}
	srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	if _, err := srv.ensureConnected(context.Background()); err == nil {
		t.Fatal("first ensureConnected() = nil, want error")
	}
	// Second immediate call must hit the negative cache without rescanning.
	if _, err := srv.ensureConnected(context.Background()); err == nil || !strings.Contains(err.Error(), "discover_deployments") {
		t.Fatalf("second ensureConnected() error = %v, want cached error mentioning discover_deployments", err)
	}
	cluster.mu.Lock()
	countBefore := len(cluster.calls)
	cluster.mu.Unlock()
	if countBefore != 1 {
		t.Fatalf("DiscoverDeployments calls after 2 ensureConnected = %d, want 1", countBefore)
	}

	// Explicit discover_deployments clears the negative cache and probes again.
	_, _ = srv.handleDiscoverDeployments(context.Background(), nil)
	cluster.mu.Lock()
	countAfter := len(cluster.calls)
	cluster.mu.Unlock()
	if countAfter != 2 {
		t.Fatalf("DiscoverDeployments calls after explicit discover_deployments = %d, want 2", countAfter)
	}
}

func TestDiscoverDeploymentsCurrentContextOnlyAndProjectFilter(t *testing.T) {
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	cluster := &currentContextStubCluster{
		curCtx: "gke_proj-a_us-central1_c1",
		byFilter: map[string][]DeploymentProfile{
			"gke_proj-a_us-central1_c1": {{
				Name:              "c1",
				ClusterName:       "c1",
				ProjectID:         "proj-a",
				KubeContext:       "gke_proj-a_us-central1_c1",
				Namespace:         "kubeagents-system",
				PlatformAgentName: "platform-agent",
				Ready:             true,
			}},
			"proj-b": {{
				Name:              "c2",
				ClusterName:       "c2",
				ProjectID:         "proj-b",
				KubeContext:       "gke_proj-b_us-east1_c2",
				Namespace:         "kubeagents-system",
				PlatformAgentName: "platform-agent",
				Ready:             true,
			}},
		},
	}
	srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	rawCur, _ := json.Marshal(map[string]any{"current_context_only": true})
	out, err := srv.handleDiscoverDeployments(context.Background(), rawCur)
	if err != nil {
		t.Fatalf("handleDiscoverDeployments(current_context_only) failed: %v", err)
	}
	if !strings.Contains(out, "c1") {
		t.Errorf("current_context_only output missing c1:\n%s", out)
	}

	rawProj, _ := json.Marshal(map[string]any{"project": "proj-b"})
	outProj, err := srv.handleDiscoverDeployments(context.Background(), rawProj)
	if err != nil {
		t.Fatalf("handleDiscoverDeployments(project=proj-b) failed: %v", err)
	}
	if !strings.Contains(outProj, "c2") || strings.Contains(outProj, "c1") {
		t.Errorf("project=proj-b output = %s, want only c2", outProj)
	}
}

func TestNewDiscoveryErrorGroupsRepeatedFailures(t *testing.T) {
	var failures []DeploymentProfile
	for _, ctx := range []string{"ctx-1", "ctx-2", "ctx-3", "ctx-4", "ctx-5"} {
		failures = append(failures, ContextProbeFailure(ctx, errors.New("exec: executable gke-gcloud-auth-plugin failed with exit code 1 (run 'gcloud auth login')")))
	}
	failures = append(failures, ContextProbeFailure("ctx-timeout", errors.New("i/o timeout")))

	err := NewDiscoveryError(failures)
	if err == nil {
		t.Fatal("NewDiscoveryError() = nil, want error")
	}
	msg := err.Error()
	if !strings.Contains(msg, "6 failed") || !strings.Contains(msg, "5 contexts (") || !strings.Contains(msg, "+2 more") {
		t.Errorf("NewDiscoveryError() did not group repeated failures cleanly:\n%s", msg)
	}
	if !strings.Contains(msg, "- ctx-timeout: i/o timeout") {
		t.Errorf("NewDiscoveryError() missing distinct failure bullet:\n%s", msg)
	}
}

func TestCrossProjectCollisionPrefersProjectPrefixAndPreservesMetadata(t *testing.T) {
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	err = store.UpsertDeployments([]DeploymentProfile{
		{
			Name:              "kube-agents",
			ClusterName:       "kube-agents",
			ProjectID:         "proj-alpha",
			KubeContext:       "gke_proj-alpha_us-central1_kube-agents",
			Namespace:         "kubeagents-system",
			PlatformAgentName: "platform-agent",
			Ready:             true,
		},
		{
			Name:              "kube-agents",
			ClusterName:       "kube-agents",
			ProjectID:         "proj-beta",
			KubeContext:       "gke_proj-beta_us-east1_kube-agents",
			Namespace:         "kubeagents-system",
			PlatformAgentName: "platform-agent",
			Ready:             true,
		},
	})
	if err != nil {
		t.Fatalf("UpsertDeployments() failed: %v", err)
	}
	snap := store.Snapshot()
	if _, ok := snap.Deployments["proj-alpha/kube-agents"]; !ok {
		t.Errorf("expected proj-alpha/kube-agents key, got %v", snap.Deployments)
	}
	if _, ok := snap.Deployments["proj-beta/kube-agents"]; !ok {
		t.Errorf("expected proj-beta/kube-agents key, got %v", snap.Deployments)
	}

	// MergeRemoteConversations preserves Description and CreatedAt.
	created := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	if _, err := store.EnsureConversation("session-rca", true, "Investigating pod crashes"); err != nil {
		t.Fatal(err)
	}
	_ = store.WithUpdateLock(func(cfg *PersistentConfig) bool {
		c := cfg.Conversations["session-rca"]
		c.CreatedAt = created
		cfg.Conversations["session-rca"] = c
		return true
	})
	store.MergeRemoteConversations(map[string]ConversationEntry{
		"session-rca": {Alias: "session-rca", Token: "mcp999", SessionMode: true},
	}, "")
	got := store.Snapshot().Conversations["session-rca"]
	if got.Description != "Investigating pod crashes" {
		t.Errorf("MergeRemoteConversations clobbered Description: got %q", got.Description)
	}
	if !got.CreatedAt.Equal(created) {
		t.Errorf("MergeRemoteConversations clobbered CreatedAt: got %v, want %v", got.CreatedAt, created)
	}
}
