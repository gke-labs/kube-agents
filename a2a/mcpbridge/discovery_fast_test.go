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
	mu           sync.Mutex
	curCtx       string
	curErr       error
	kubeContexts []string
	calls        []string
	exactCalls   []string
	ignoredSeen  [][]string
	byFilter     map[string][]DeploymentProfile
	errByFilter  map[string]error
	mcpURL       string
	onDiscoverFn func(ctx context.Context, filter string)
}

func (c *currentContextStubCluster) KubeContexts() ([]string, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.kubeContexts != nil {
		return append([]string(nil), c.kubeContexts...), nil
	}
	if c.curCtx != "" {
		return []string{c.curCtx}, nil
	}
	return nil, nil
}

func (c *currentContextStubCluster) CurrentContext() (string, error) {
	return c.curCtx, c.curErr
}

func (c *currentContextStubCluster) DiscoverDeployments(ctx context.Context, filter string) ([]DeploymentProfile, error) {
	if c.onDiscoverFn != nil {
		c.onDiscoverFn(ctx, filter)
	}
	c.mu.Lock()
	c.calls = append(c.calls, filter)
	profs := append([]DeploymentProfile(nil), c.byFilter[filter]...)
	err := c.errByFilter[filter]
	c.mu.Unlock()
	if err == nil && ctx.Err() != nil {
		err = ctx.Err()
	}
	return profs, err
}

func (c *currentContextStubCluster) DiscoverExactContext(ctx context.Context, kubeContext string) ([]DeploymentProfile, error) {
	c.mu.Lock()
	c.exactCalls = append(c.exactCalls, kubeContext)
	c.mu.Unlock()
	return c.DiscoverDeployments(ctx, kubeContext)
}

func (c *currentContextStubCluster) DiscoverDeploymentsExcluding(ctx context.Context, filter string, ignored []string) ([]DeploymentProfile, error) {
	c.mu.Lock()
	c.ignoredSeen = append(c.ignoredSeen, append([]string(nil), ignored...))
	c.mu.Unlock()
	return c.DiscoverDeployments(ctx, filter)
}

func (c *currentContextStubCluster) PopulateDeploymentCredentials(_ context.Context, prof *DeploymentProfile) error {
	if prof != nil {
		prof.MCPToken = "test-token"
	}
	return nil
}

func (c *currentContextStubCluster) StartGatewayPortForward(_ context.Context, _ DeploymentProfile) (Tunnel, error) {
	return fixedTunnel(c.mcpURL), nil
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
	_ = store.WithUpdateLock(func(cfg *PersistentConfig) bool {
		cfg.IgnoredContexts = []string{"gke_proj-b_us-west1_ignored"}
		return true
	})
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
			"": {
				{
					Name:              "c1",
					ClusterName:       "c1",
					ProjectID:         "proj-a",
					KubeContext:       "gke_proj-a_us-central1_c1",
					Namespace:         "kubeagents-system",
					PlatformAgentName: "platform-agent",
					Ready:             true,
				},
				{
					Name:              "c2",
					ClusterName:       "c2",
					ProjectID:         "proj-b",
					KubeContext:       "prod-renamed",
					Namespace:         "kubeagents-system",
					PlatformAgentName: "platform-agent",
					Ready:             true,
				},
				ContextProbeFailure("gke_proj-a_us-west1_broken", errors.New("unreachable")),
			},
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
	if !strings.Contains(outProj, "c2") || strings.Contains(outProj, "c1") || strings.Contains(outProj, "gke_proj-a_us-west1_broken") {
		t.Errorf("project=proj-b output = %s, want only c2", outProj)
	}
	// Verify project filter used an unfiltered scan (honoring ignoredContexts and never
	// passing the project ID as a synthetic kube_context filter).
	cluster.mu.Lock()
	calls := append([]string(nil), cluster.calls...)
	ignoredSeen := append([][]string(nil), cluster.ignoredSeen...)
	cluster.mu.Unlock()
	if len(calls) < 2 || calls[1] != "" {
		t.Errorf("project=proj-b calls = %v, want unfiltered scan \"\" so ignoredContexts apply and no fake context is probed", calls)
	}
	if len(ignoredSeen) == 0 || len(ignoredSeen[0]) != 1 || ignoredSeen[0][0] != "gke_proj-b_us-west1_ignored" {
		t.Errorf("project=proj-b ignoredSeen = %v, want [[gke_proj-b_us-west1_ignored]]", ignoredSeen)
	}

	// Nonexistent project returns cleanly with no invented probe failure.
	rawMissing, _ := json.Marshal(map[string]any{"project": "proj-nonexistent"})
	outMissing, err := srv.handleDiscoverDeployments(context.Background(), rawMissing)
	if err != nil {
		t.Fatalf("handleDiscoverDeployments(project=proj-nonexistent) failed: %v", err)
	}
	if strings.Contains(outMissing, "proj-nonexistent") && strings.Contains(outMissing, "could not be scanned") {
		t.Errorf("project=proj-nonexistent invented fake probe failure:\n%s", outMissing)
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

func TestEnsureConnectedCancellationDoesNotPoisonNegativeCacheOrFallThrough(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	}))
	defer gw.Close()

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cluster := &currentContextStubCluster{
		curCtx: "ctx-current",
		mcpURL: gw.URL,
		onDiscoverFn: func(_ context.Context, filter string) {
			if filter == "ctx-current" {
				cancel()
			}
		},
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

	if _, err := srv.ensureConnected(ctx); !errors.Is(err, context.Canceled) {
		t.Fatalf("ensureConnected(canceled) error = %v, want errors.Is(context.Canceled)", err)
	}
	cluster.mu.Lock()
	callsAfterCancel := append([]string(nil), cluster.calls...)
	cluster.mu.Unlock()
	if len(callsAfterCancel) != 1 || callsAfterCancel[0] != "ctx-current" {
		t.Fatalf("canceled ensureConnected fell through to extra scans: calls = %v, want [ctx-current]", callsAfterCancel)
	}

	// Subsequent call with live context must not hit a poisoned negative cache.
	cluster.onDiscoverFn = nil
	if _, err := srv.ensureConnected(context.Background()); err != nil {
		t.Fatalf("follow-up ensureConnected(live) failed (cache poisoned): %v", err)
	}
}

func TestEnsureConnectedSkipsIgnoredCurrentContext(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	}))
	defer gw.Close()

	t.Setenv(EnvIgnoredContexts, "ctx-ignored")
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	cluster := &currentContextStubCluster{
		curCtx: "ctx-ignored",
		mcpURL: gw.URL,
		byFilter: map[string][]DeploymentProfile{
			"": {{
				Name:              "other-cluster",
				ClusterName:       "other-cluster",
				KubeContext:       "ctx-other",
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
	if len(calls) != 1 || calls[0] != "" {
		t.Fatalf("ensureConnected with ignored current-context calls = %v, want [\"\"] (never probing ctx-ignored)", calls)
	}
}

func TestDiscoverDeploymentsCurrentContextOnlyErrorsWhenUnresolvable(t *testing.T) {
	rawCur, _ := json.Marshal(map[string]any{"current_context_only": true})

	t.Run("empty_current_context", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		cluster := &currentContextStubCluster{curCtx: ""}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()
		if _, err := srv.handleDiscoverDeployments(context.Background(), rawCur); err == nil {
			t.Fatal("handleDiscoverDeployments(current_context_only with empty curCtx) = nil, want error")
		}
		cluster.mu.Lock()
		n := len(cluster.calls)
		cluster.mu.Unlock()
		if n != 0 {
			t.Errorf("DiscoverDeployments called %d times on empty current-context, want 0", n)
		}
	})

	t.Run("current_context_error", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		cluster := &currentContextStubCluster{curErr: errors.New("kubeconfig unreadable")}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()
		if _, err := srv.handleDiscoverDeployments(context.Background(), rawCur); err == nil || !strings.Contains(err.Error(), "kubeconfig unreadable") {
			t.Fatalf("handleDiscoverDeployments(curErr) = %v, want kubeconfig unreadable error", err)
		}
	})

	t.Run("no_provider_support", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: noClusterAccess{}})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()
		if _, err := srv.handleDiscoverDeployments(context.Background(), rawCur); err == nil || !strings.Contains(err.Error(), "not supported") {
			t.Fatalf("handleDiscoverDeployments(no provider) = %v, want not supported error", err)
		}
	})
}

func TestConnectDeploymentProbesCurrentContextFirstAndHonorsIgnoredConfig(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	}))
	defer gw.Close()

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	_ = store.WithUpdateLock(func(cfg *PersistentConfig) bool {
		cfg.IgnoredContexts = []string{"ctx-dead"}
		return true
	})
	cluster := &currentContextStubCluster{
		curCtx: "dev",
		mcpURL: gw.URL,
		byFilter: map[string][]DeploymentProfile{
			"dev": {{
				Name:              "dev-cluster",
				ClusterName:       "dev-cluster",
				KubeContext:       "dev",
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

	rawArgs, _ := json.Marshal(map[string]any{"deployment": "dev-cluster"})
	if _, err := srv.handleConnectDeployment(context.Background(), rawArgs); err != nil {
		t.Fatalf("handleConnectDeployment(dev-cluster) failed: %v", err)
	}
	cluster.mu.Lock()
	exact := append([]string(nil), cluster.exactCalls...)
	calls := append([]string(nil), cluster.calls...)
	cluster.mu.Unlock()
	if len(exact) != 1 || exact[0] != "dev" || len(calls) != 1 {
		t.Fatalf("connect_deployment calls = %v exact = %v, want single exact current-context probe [dev]", calls, exact)
	}

	// Verify SyncDiscoveredDeployments preserves saved profiles on IgnoredContexts.
	savedIgnored := DeploymentProfile{
		Name:              "dead-cluster",
		ClusterName:       "dead-cluster",
		KubeContext:       "ctx-dead",
		Namespace:         "kubeagents-system",
		PlatformAgentName: "platform-agent",
		Ready:             true,
	}
	if err := store.UpsertDeployments([]DeploymentProfile{savedIgnored}); err != nil {
		t.Fatal(err)
	}
	if err := store.SyncDiscoveredDeployments(cluster.byFilter["dev"]); err != nil {
		t.Fatal(err)
	}
	if _, ok := store.Snapshot().Deployments["dead-cluster"]; !ok {
		t.Errorf("SyncDiscoveredDeployments pruned ignored context profile dead-cluster")
	}
}

func TestFallbackPreservesCurrentContextFailureAndClassification(t *testing.T) {
	t.Run("sole_context_fails_ensureConnected_and_connect_deployment", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		curFail := ContextProbeFailure("ctx-sole", errors.New("exec auth failed: run 'gcloud auth login'"))
		cluster := &currentContextStubCluster{
			curCtx:       "ctx-sole",
			kubeContexts: []string{"ctx-sole"},
			byFilter: map[string][]DeploymentProfile{
				"ctx-sole": {curFail},
			},
			errByFilter: map[string]error{
				"ctx-sole": NewDiscoveryError([]DeploymentProfile{curFail}),
			},
		}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		_, autoErr := srv.ensureConnected(context.Background())
		if autoErr == nil || !strings.Contains(autoErr.Error(), "could not scan any kubeconfig context") || !strings.Contains(autoErr.Error(), "ctx-sole") {
			t.Errorf("ensureConnected(sole failing ctx) = %v, want NewDiscoveryError naming ctx-sole", autoErr)
		}

		rawArgs, _ := json.Marshal(map[string]any{"deployment": "missing"})
		_, connErr := srv.handleConnectDeployment(context.Background(), rawArgs)
		if connErr == nil || !strings.Contains(connErr.Error(), "could not scan any kubeconfig context") || !strings.Contains(connErr.Error(), "ctx-sole") {
			t.Errorf("handleConnectDeployment(sole failing ctx) = %v, want discovery error naming ctx-sole", connErr)
		}
	})

	t.Run("all_contexts_fail_combines_current_and_fallback", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		curFail := ContextProbeFailure("ctx-cur", errors.New("auth expired"))
		otherFail := ContextProbeFailure("ctx-other", errors.New("connection refused"))
		cluster := &currentContextStubCluster{
			curCtx:       "ctx-cur",
			kubeContexts: []string{"ctx-cur", "ctx-other"},
			byFilter: map[string][]DeploymentProfile{
				"ctx-cur": {curFail},
				"":        {otherFail},
			},
			errByFilter: map[string]error{
				"ctx-cur": NewDiscoveryError([]DeploymentProfile{curFail}),
				"":        NewDiscoveryError([]DeploymentProfile{otherFail}),
			},
		}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		_, autoErr := srv.ensureConnected(context.Background())
		if autoErr == nil || !strings.Contains(autoErr.Error(), "ctx-cur") || !strings.Contains(autoErr.Error(), "ctx-other") || !strings.Contains(autoErr.Error(), "could not scan any kubeconfig context") {
			t.Errorf("ensureConnected(all failing) = %v, want combined NewDiscoveryError naming both ctx-cur and ctx-other", autoErr)
		}

		rawArgs, _ := json.Marshal(map[string]any{"deployment": "missing"})
		_, connErr := srv.handleConnectDeployment(context.Background(), rawArgs)
		if connErr == nil || !strings.Contains(connErr.Error(), "ctx-cur") || !strings.Contains(connErr.Error(), "ctx-other") {
			t.Errorf("handleConnectDeployment(all failing) = %v, want combined discovery error naming both ctx-cur and ctx-other", connErr)
		}
	})

	t.Run("current_fails_and_other_context_clean_returns_partial", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		curFail := ContextProbeFailure("ctx-cur", errors.New("auth expired"))
		cluster := &currentContextStubCluster{
			curCtx:       "ctx-cur",
			kubeContexts: []string{"ctx-cur", "ctx-clean"},
			byFilter: map[string][]DeploymentProfile{
				"ctx-cur": {curFail},
			},
			errByFilter: map[string]error{
				"ctx-cur": NewDiscoveryError([]DeploymentProfile{curFail}),
			},
		}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		_, autoErr := srv.ensureConnected(context.Background())
		if autoErr == nil || !strings.Contains(autoErr.Error(), "kubeconfig contexts that were scanned") || !strings.Contains(autoErr.Error(), "ctx-cur") {
			t.Errorf("ensureConnected(cur fails, other clean) = %v, want NewPartialDiscoveryError naming ctx-cur", autoErr)
		}

		rawArgs, _ := json.Marshal(map[string]any{"deployment": "missing"})
		_, connErr := srv.handleConnectDeployment(context.Background(), rawArgs)
		if connErr == nil || !strings.Contains(connErr.Error(), "kubeconfig contexts that were scanned") || !strings.Contains(connErr.Error(), "ctx-cur") {
			t.Errorf("handleConnectDeployment(cur fails, other clean) = %v, want NewPartialDiscoveryError naming ctx-cur", connErr)
		}
	})

	t.Run("connect_deployment_preserves_current_context_ambiguous_and_found_deployments", func(t *testing.T) {
		store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
		if err != nil {
			t.Fatal(err)
		}
		cluster := &currentContextStubCluster{
			curCtx:       "ctx-cur",
			kubeContexts: []string{"ctx-cur", "ctx-dead"},
			byFilter: map[string][]DeploymentProfile{
				"ctx-cur": {
					{Name: "app-a", ClusterName: "c1", KubeContext: "ctx-cur", Namespace: "ns-a", PlatformAgentName: "pa-a", Ready: true},
					{Name: "app-b", ClusterName: "c1", KubeContext: "ctx-cur", Namespace: "ns-b", PlatformAgentName: "pa-b", Ready: true},
				},
				"": {ContextProbeFailure("ctx-dead", errors.New("unreachable"))},
			},
			errByFilter: map[string]error{
				"": NewDiscoveryError([]DeploymentProfile{ContextProbeFailure("ctx-dead", errors.New("unreachable"))}),
			},
		}
		srv, err := NewServer(ServerOptions{Store: store, Cluster: cluster})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		// Empty selector with 2 installs in current-context must return errDeploymentAmbiguous immediately without fallback.
		_, ambErr := srv.handleConnectDeployment(context.Background(), json.RawMessage(`{}`))
		if !errors.Is(ambErr, errDeploymentAmbiguous) {
			t.Fatalf("handleConnectDeployment({}) = %v, want errDeploymentAmbiguous", ambErr)
		}
		cluster.mu.Lock()
		nCalls := len(cluster.calls)
		cluster.mu.Unlock()
		if nCalls != 1 {
			t.Fatalf("ambiguous current-context still fell back to extra scans: calls=%d, want 1", nCalls)
		}

		// Unknown selector when current-context has installs and fallback fails must NOT say "no kube-agents deployment found".
		rawMissing, _ := json.Marshal(map[string]any{"deployment": "nonexistent"})
		_, missErr := srv.handleConnectDeployment(context.Background(), rawMissing)
		if missErr == nil || strings.Contains(missErr.Error(), "no kube-agents deployment found") || strings.Contains(missErr.Error(), "no deployments configured") {
			t.Fatalf("handleConnectDeployment(nonexistent) = %v, want not-found error without false no-deployments text", missErr)
		}
	})
}
