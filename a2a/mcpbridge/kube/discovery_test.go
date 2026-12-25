package kube

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"k8s.io/client-go/kubernetes"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"

	"github.com/gke-labs/kube-agents/a2a/mcpbridge"
)

// Deployment discovery and credential population through in-process client-go.

const (
	// testForbiddenCtx reaches an API server that denies the PlatformAgent list.
	testForbiddenCtx = "gke_example-project_us-central1_forbidden"
	// testNoCRDCtx reaches an API server without the kube-agents CRDs.
	testNoCRDCtx = "gke_example-project_us-central1_nocrd"
)

func TestDiscoverDeploymentsAndCredentials(t *testing.T) {
	var secretHits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case crdAbsPathPlatformAgents:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiVersion": "kubeagents.x-k8s.io/v1alpha1",
				"kind":       "PlatformAgentList",
				"items": []map[string]any{
					{
						"metadata": map[string]any{
							"name":      testPAName,
							"namespace": testNamespace,
						},
						"spec": map[string]any{
							"mode":       "next",
							"deployment": map[string]any{"tag": "0fe1c8ce"},
							"harness": map[string]any{
								"projectId":   testProjectID,
								"clusterName": testClusterName,
								"location":    testLocation,
							},
							"integration": map[string]any{
								"github": map[string]any{
									"gitRepo": testGitHubRepo,
								},
								"googleChat": map[string]any{"enabled": true},
							},
						},
						"status": map[string]any{
							"conditions": []map[string]any{
								{"type": "Ready", "status": "True", "message": "Reconciled"},
							},
						},
					},
				},
			})
		case crdAbsPathAgentProfiles:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiVersion": "kubeagents.x-k8s.io/v1alpha1",
				"kind":       "AgentProfileList",
				"items": []map[string]any{
					{"metadata": map[string]any{"name": "default", "namespace": testNamespace}},
					{
						"metadata": map[string]any{"name": "cluster-upgrade", "namespace": testNamespace},
						"spec": map[string]any{
							"clusterRef": map[string]any{"cluster": testClusterName},
						},
					},
				},
			})
		case fmt.Sprintf("/api/v1/namespaces/%s/secrets/%s%s", testNamespace, testPAName, mcpbridge.MCPTokenSecretSuffix):
			secretHits.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiVersion": "v1",
				"kind":       "Secret",
				"metadata": map[string]any{
					"name":      testPAName + mcpbridge.MCPTokenSecretSuffix,
					"namespace": testNamespace,
				},
				"data": map[string]string{
					mcpbridge.MCPTokenSecretKey: base64.StdEncoding.EncodeToString([]byte(testMCPToken + "\n")),
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	// A cluster whose API server denies the PlatformAgent list (expired credential, RBAC):
	// it must surface as a probe failure, not as "no deployments".
	forbiddenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"kind":"Status","apiVersion":"v1","status":"Failure","message":"platformagents.kubeagents.x-k8s.io is forbidden","reason":"Forbidden","code":403}`))
	}))
	defer forbiddenSrv.Close()

	// A reachable cluster without the kube-agents CRDs: legitimately no deployments.
	noCRDSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.NotFound(w, r)
	}))
	defer noCRDSrv.Close()

	kubeconfigYAML := fmt.Sprintf(`apiVersion: v1
kind: Config
clusters:
- name: reachable
  cluster:
    server: %s
- name: unreachable
  cluster:
    server: http://127.0.0.1:1
- name: forbidden
  cluster:
    server: %s
- name: nocrd
  cluster:
    server: %s
contexts:
- name: %s
  context:
    cluster: reachable
- name: %s
  context:
    cluster: unreachable
- name: %s
  context:
    cluster: forbidden
- name: %s
  context:
    cluster: nocrd
current-context: %s
`, srv.URL, forbiddenSrv.URL, noCRDSrv.URL, testKubeContext, testUnreachableCtx, testForbiddenCtx, testNoCRDCtx, testKubeContext)

	kcPath := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kcPath, []byte(kubeconfigYAML), 0o600); err != nil {
		t.Fatalf("WriteFile kubeconfig: %v", err)
	}
	t.Setenv("KUBECONFIG", kcPath)

	entries, err := DiscoverDeployments(context.Background(), "")
	if err != nil {
		t.Fatalf("DiscoverDeployments: %v", err)
	}
	if got := secretHits.Load(); got != 0 {
		t.Fatalf("DiscoverDeployments read %d Secrets during discovery, want 0", got)
	}
	var profiles []mcpbridge.DeploymentProfile
	failures := make(map[string]string)
	for _, e := range entries {
		if e.IsContextProbeFailure() {
			failures[e.KubeContext] = e.StatusMessage
			continue
		}
		profiles = append(profiles, e)
	}
	if len(profiles) != 1 {
		t.Fatalf("got %d profiles, want 1 (entries: %+v)", len(profiles), entries)
	}
	p := profiles[0]
	if p.Name != testClusterName || !p.Ready || p.GitHubRepo != testGitHubRepo || p.Version != "0fe1c8ce" || p.ChatPlatform != mcpbridge.ChatPlatformGChat {
		t.Errorf("unexpected profile metadata: %+v", p)
	}
	if p.MCPService != testPAName+mcpbridge.MCPServiceSuffix || p.MCPPort != mcpbridge.DefaultMCPPort || p.TokenSecretName != testPAName+mcpbridge.MCPTokenSecretSuffix {
		t.Errorf("unexpected MCP target metadata: service=%q port=%d secret=%q", p.MCPService, p.MCPPort, p.TokenSecretName)
	}
	if len(p.AgentProfiles) != 1 || p.AgentProfiles[0] != "default" {
		t.Errorf("expected only interactive AgentProfile 'default', got %v", p.AgentProfiles)
	}
	// KUBE_AGENTS_MCP_TOKEN is the bridge's to apply (mcpbridge.EnvMCPTokenFor), never read
	// here, so the Secret is read whatever the env holds.
	t.Setenv(mcpbridge.EnvMCPToken, "token-from-env")
	if err := PopulateDeploymentCredentials(context.Background(), &p); err != nil {
		t.Fatalf("PopulateDeploymentCredentials: %v", err)
	}
	if p.MCPToken != testMCPToken {
		t.Errorf("MCPToken = %q, want %q", p.MCPToken, testMCPToken)
	}
	if got := secretHits.Load(); got != 1 {
		t.Errorf("secretHits = %d after PopulateDeploymentCredentials, want 1", got)
	}
	if len(failures) != 2 {
		t.Fatalf("got probe failures %v, want exactly the unreachable and forbidden contexts", failures)
	}
	if msg := failures[testUnreachableCtx]; msg == "" {
		t.Errorf("expected a probe failure for the unreachable context, got %v", failures)
	}
	if msg := failures[testForbiddenCtx]; !strings.Contains(msg, "forbidden") {
		t.Errorf("expected the forbidden context's failure to carry the API server's reason, got %q", msg)
	}
	if _, ok := failures[testNoCRDCtx]; ok {
		t.Errorf("a cluster without the kube-agents CRDs must read as no deployments, not as a probe failure: %v", failures)
	}

	// With only the forbidden context in scope nothing could be scanned, so the error names it.
	entries, err = DiscoverDeployments(context.Background(), testForbiddenCtx)
	if err == nil || !strings.Contains(err.Error(), testForbiddenCtx) {
		t.Fatalf("expected an error naming the only (unscannable) context, got err=%v entries=%+v", err, entries)
	}
	if len(entries) != 1 || !entries[0].IsContextProbeFailure() {
		t.Fatalf("expected exactly one probe failure entry, got %+v", entries)
	}
}

func TestResolveServiceTargetPodPrefersReadyPod(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case fmt.Sprintf("/api/v1/namespaces/%s/services/%s%s", testNamespace, testPAName, mcpbridge.MCPServiceSuffix):
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiVersion": "v1",
				"kind":       "Service",
				"metadata":   map[string]any{"name": testPAName + mcpbridge.MCPServiceSuffix, "namespace": testNamespace},
				"spec": map[string]any{
					"selector": map[string]string{"app": "a2a-mcp"},
				},
			})
		case fmt.Sprintf("/api/v1/namespaces/%s/pods", testNamespace):
			if r.URL.Query().Get("labelSelector") != "app=a2a-mcp" {
				_ = json.NewEncoder(w).Encode(map[string]any{"apiVersion": "v1", "kind": "PodList", "items": []any{}})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiVersion": "v1",
				"kind":       "PodList",
				"items": []map[string]any{
					{
						"metadata": map[string]any{"name": "mcp-0-not-ready", "namespace": testNamespace},
						"status": map[string]any{
							"phase": "Running",
							"conditions": []map[string]any{
								{"type": "Ready", "status": "False"},
							},
						},
					},
					{
						"metadata": map[string]any{"name": "mcp-1-ready", "namespace": testNamespace},
						"status": map[string]any{
							"phase": "Running",
							"conditions": []map[string]any{
								{"type": "Ready", "status": "True"},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	kubeconfigYAML := fmt.Sprintf(`apiVersion: v1
kind: Config
clusters:
- name: reachable
  cluster:
    server: %s
contexts:
- name: %s
  context:
    cluster: reachable
current-context: %s
`, srv.URL, testKubeContext, testKubeContext)

	kcPath := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kcPath, []byte(kubeconfigYAML), 0o600); err != nil {
		t.Fatalf("WriteFile kubeconfig: %v", err)
	}
	t.Setenv("KUBECONFIG", kcPath)

	restCfg, err := restConfigForKubeContext(testKubeContext)
	if err != nil {
		t.Fatalf("restConfigForKubeContext: %v", err)
	}
	clientset, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		t.Fatalf("kubernetes.NewForConfig: %v", err)
	}
	podName, targetPort, err := resolveServiceTargetPod(context.Background(), clientset, testNamespace, testPAName+mcpbridge.MCPServiceSuffix, mcpbridge.DefaultMCPPort)
	if err != nil || podName != "mcp-1-ready" || targetPort != mcpbridge.DefaultMCPPort {
		t.Fatalf("resolveServiceTargetPod = (%q, %d, %v), want ('mcp-1-ready', %d)", podName, targetPort, err, mcpbridge.DefaultMCPPort)
	}

	// With neither the Service nor any pod found, the reason is returned instead of a guessed
	// StatefulSet-style pod name.
	if name, _, err := resolveServiceTargetPod(context.Background(), clientset, testNamespace, "missing", mcpbridge.DefaultMCPPort); err == nil ||
		!strings.Contains(err.Error(), "get service") {
		t.Fatalf("resolveServiceTargetPod(missing) = %q, %v; want an error naming the failed lookups", name, err)
	}
}

func TestFullScanWithNoKubeconfigFileIsAnErrorNotAnEmptyScan(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("KUBECONFIG", filepath.Join(dir, "missing-a")+string(os.PathListSeparator)+filepath.Join(dir, "missing-b"))
	if entries, err := DiscoverDeployments(context.Background(), ""); err == nil || !strings.Contains(err.Error(), "no kubeconfig file found") {
		t.Fatalf("full scan with no kubeconfig file = %v, %v; want an error, not a clean empty scan the store would prune on", entries, err)
	}

	// An unreadable one is an error too (client-go reports it; pinned here beside the missing case).
	unreadable := filepath.Join(dir, "unreadable")
	if err := os.WriteFile(unreadable, []byte("apiVersion: v1\nkind: Config\n"), 0o000); err != nil {
		t.Fatal(err)
	}
	if f, err := os.Open(unreadable); err == nil {
		_ = f.Close() // running as root: the mode does not stop the read
	} else {
		t.Setenv("KUBECONFIG", unreadable)
		if entries, err := DiscoverDeployments(context.Background(), ""); err == nil {
			t.Fatalf("full scan with an unreadable kubeconfig = %v, nil; want an error", entries)
		}
	}

	// A kubeconfig that exists and has no contexts is a clean empty scan.
	empty := filepath.Join(dir, "empty")
	if err := os.WriteFile(empty, []byte("apiVersion: v1\nkind: Config\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KUBECONFIG", filepath.Join(dir, "missing-a")+string(os.PathListSeparator)+empty)
	if entries, err := DiscoverDeployments(context.Background(), ""); err != nil || len(entries) != 0 {
		t.Fatalf("full scan of a kubeconfig with no contexts = %v, %v; want a clean empty scan", entries, err)
	}
}

func TestProbeSkipsTheAgentProfileListWhenNoPlatformAgentExists(t *testing.T) {
	// The state helm uninstall leaves: the CRDs stay, with no PlatformAgent.
	var profileLists atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case crdAbsPathPlatformAgents:
			_, _ = w.Write([]byte(`{"items":[]}`))
		case crdAbsPathAgentProfiles:
			profileLists.Add(1)
			_, _ = w.Write([]byte(`{"items":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	kc := fmt.Sprintf("apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster:\n    server: %s\ncontexts:\n- name: crds-only\n  context:\n    cluster: c\ncurrent-context: crds-only\n", srv.URL)
	kcPath := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kcPath, []byte(kc), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KUBECONFIG", kcPath)
	entries, err := probeKubeContext(context.Background(), "crds-only")
	if err != nil || len(entries) != 0 {
		t.Fatalf("probe of a context with the CRDs and no PlatformAgent = %v, %v; want nothing", entries, err)
	}
	if n := profileLists.Load(); n != 0 {
		t.Fatalf("the probe listed AgentProfiles %d time(s) in a context with no PlatformAgent", n)
	}
}

// A PlatformAgent the operator parked (an older one shares its namespace, or
// is the cluster's active agent elsewhere) runs nothing, so discovery leaves it out; any other Ready reason keeps it.
func TestAParkedPlatformAgentIsNotADeployment(t *testing.T) {
	for _, tc := range []struct {
		json   string
		parked bool
	}{
		{`{"status":{"conditions":[{"type":"Ready","status":"False","reason":"AnotherPlatformAgentInNamespace"}]}}`, true},
		{`{"status":{"conditions":[{"type":"Ready","status":"False","reason":"AnotherPlatformAgentInCluster"}]}}`, true},
		{`{"status":{"conditions":[{"type":"Ready","status":"False","reason":"ReservedServiceAccountName"}]}}`, false},
		{`{"status":{"conditions":[{"type":"Ready","status":"True","reason":"Reconciled"}]}}`, false},
		{`{"status":{"conditions":[{"type":"Other","status":"False","reason":"AnotherPlatformAgentInNamespace"}]}}`, false},
		{`{}`, false},
	} {
		var item k8sPlatformAgentItem
		if err := json.Unmarshal([]byte(tc.json), &item); err != nil {
			t.Fatal(err)
		}
		if got := platformAgentParked(item); got != tc.parked {
			t.Errorf("%s: parked = %v, want %v", tc.json, got, tc.parked)
		}
	}
}

// Discovery drops a PlatformAgent the operator parked before it routes or
// lists profiles: with an active and a parked agent only the active one comes
// back, and with only a parked one the context has no deployment and the
// AgentProfile list isn't paid for.
func TestDiscoveryLeavesOutAParkedPlatformAgent(t *testing.T) {
	agent := func(name, status, reason string) map[string]any {
		return map[string]any{
			"metadata": map[string]any{"name": name, "namespace": testNamespace},
			"spec":     map[string]any{"mode": "next"},
			"status": map[string]any{"conditions": []map[string]any{
				{"type": "Ready", "status": status, "reason": reason},
			}},
		}
	}
	active := agent("platform-agent", "True", "Reconciled")
	parked := agent("platform-agent-2", "False", "AnotherPlatformAgentInNamespace")
	parkedInCluster := agent("platform-agent-3", "False", "AnotherPlatformAgentInCluster")
	for _, tc := range []struct {
		name         string
		items        []map[string]any
		want         []string
		wantProfiles bool
	}{
		{"an active and a parked agent", []map[string]any{active, parked}, []string{"platform-agent"}, true},
		{"only a parked agent", []map[string]any{parked}, nil, false},
		{"an active agent and one parked in the cluster", []map[string]any{active, parkedInCluster}, []string{"platform-agent"}, true},
		{"only an agent parked in the cluster", []map[string]any{parkedInCluster}, nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var profileLists atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case crdAbsPathPlatformAgents:
					_ = json.NewEncoder(w).Encode(map[string]any{"items": tc.items})
				case crdAbsPathAgentProfiles:
					profileLists.Add(1)
					_, _ = w.Write([]byte(`{"items":[]}`))
				default:
					http.NotFound(w, r)
				}
			}))
			defer srv.Close()
			kc := fmt.Sprintf("apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster:\n    server: %s\ncontexts:\n- name: two-agents\n  context:\n    cluster: c\ncurrent-context: two-agents\n", srv.URL)
			kcPath := filepath.Join(t.TempDir(), "kubeconfig")
			if err := os.WriteFile(kcPath, []byte(kc), 0o600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("KUBECONFIG", kcPath)
			entries, err := probeKubeContext(context.Background(), "two-agents")
			if err != nil {
				t.Fatal(err)
			}
			var got []string
			for _, e := range entries {
				got = append(got, e.PlatformAgentName)
			}
			if fmt.Sprint(got) != fmt.Sprint(tc.want) {
				t.Fatalf("discovered agents = %v; want %v (a parked agent must not be routed to)", got, tc.want)
			}
			if listed := profileLists.Load() > 0; listed != tc.wantProfiles {
				t.Fatalf("AgentProfile list fetched = %v; want %v", listed, tc.wantProfiles)
			}
		})
	}
}

func TestCurrentContextAndIgnoredContextsEnv(t *testing.T) {
	var ignoredHits atomic.Int32
	var prefixSiblingHits atomic.Int32
	activeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == crdAbsPathPlatformAgents {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"items": []map[string]any{{
					"metadata": map[string]any{"name": "pa", "namespace": testNamespace},
					"spec":     map[string]any{"harness": map[string]any{"clusterName": "active-c"}},
					"status":   map[string]any{"conditions": []map[string]any{{"type": "Ready", "status": "True"}}},
				}},
			})
			return
		}
		http.NotFound(w, r)
	}))
	defer activeSrv.Close()
	siblingSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		prefixSiblingHits.Add(1)
		http.NotFound(w, r)
	}))
	defer siblingSrv.Close()
	ignoredSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ignoredHits.Add(1)
		http.NotFound(w, r)
	}))
	defer ignoredSrv.Close()

	kc := fmt.Sprintf("apiVersion: v1\nkind: Config\ncurrent-context: dev\nclusters:\n- name: a\n  cluster:\n    server: %s\n- name: s\n  cluster:\n    server: %s\n- name: b\n  cluster:\n    server: %s\ncontexts:\n- name: dev\n  context:\n    cluster: a\n- name: dev-staging\n  context:\n    cluster: s\n- name: ctx-ignored\n  context:\n    cluster: b\n", activeSrv.URL, siblingSrv.URL, ignoredSrv.URL)
	kcPath := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kcPath, []byte(kc), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KUBECONFIG", kcPath)
	t.Setenv(envIgnoredContexts, "ctx-ignored")

	cur, err := (Access{}).CurrentContext()
	if err != nil || cur != "dev" {
		t.Fatalf("CurrentContext() = (%q, %v), want (dev, nil)", cur, err)
	}

	// DiscoverExactContext must probe only "dev", never substring match "dev-staging".
	exactGot, err := (Access{}).DiscoverExactContext(context.Background(), "dev")
	if err != nil {
		t.Fatalf("DiscoverExactContext(dev) failed: %v", err)
	}
	if deps := mcpbridge.Deployments(exactGot); len(deps) != 1 || deps[0].Name != "active-c" {
		t.Fatalf("DiscoverExactContext(dev) deployments = %+v, want [active-c]", deps)
	}
	if hits := prefixSiblingHits.Load(); hits != 0 {
		t.Errorf("DiscoverExactContext(dev) probed dev-staging %d times, want 0", hits)
	}

	// DiscoverDeploymentsExcluding skips both env-ignored and config-ignored contexts.
	got, err := (Access{}).DiscoverDeploymentsExcluding(context.Background(), "", []string{"dev-staging"})
	if err != nil {
		t.Fatalf("DiscoverDeploymentsExcluding() failed: %v", err)
	}
	if deps := mcpbridge.Deployments(got); len(deps) != 1 || deps[0].Name != "active-c" {
		t.Fatalf("Deployments = %+v, want [active-c]", deps)
	}
	if hits := ignoredHits.Load(); hits != 0 {
		t.Errorf("env-ignored context received %d requests, want 0", hits)
	}
	if hits := prefixSiblingHits.Load(); hits != 0 {
		t.Errorf("config-ignored context dev-staging received %d requests, want 0", hits)
	}
}

func TestEnrichExecAuthErrorDeduplicationAndRedaction(t *testing.T) {
	var calls atomic.Int32
	fakeOAuth := "ya" + "29.synthetic_test_token_value"
	fakeJWT := "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
	cache := newExecDiagCache()
	cache.diagFn = func(_ context.Context, _ *clientcmdapi.ExecConfig) string {
		calls.Add(1)
		return "ERROR: Reauthentication required; Bearer supersecret123456 " + fakeOAuth + " " + fakeJWT
	}

	ep := &clientcmdapi.ExecConfig{Command: "gke-gcloud-auth-plugin"}
	base := errors.New("listing PlatformAgents: exec: executable gke-gcloud-auth-plugin failed with exit code 1")
	e1 := enrichExecAuthError(context.Background(), ep, base, cache)
	e2 := enrichExecAuthError(context.Background(), ep, base, cache)
	if calls.Load() != 1 {
		t.Fatalf("diag calls = %d, want 1", calls.Load())
	}
	for _, e := range []error{e1, e2} {
		if !strings.Contains(e.Error(), "gcloud auth login") || !strings.Contains(e.Error(), "[redacted]") {
			t.Errorf("enriched error = %q, want hint and [redacted]", e.Error())
		}
		if strings.Contains(e.Error(), "supersecret123456") || strings.Contains(e.Error(), fakeOAuth) || strings.Contains(e.Error(), fakeJWT) {
			t.Errorf("enriched error leaked token: %q", e.Error())
		}
	}

	notFoundErr := errors.New("listing PlatformAgents: exec: executable gke-gcloud-auth-plugin not found")
	if got := enrichExecAuthError(context.Background(), ep, notFoundErr, cache).Error(); !strings.Contains(got, "gcloud components install gke-gcloud-auth-plugin") {
		t.Errorf("enrichExecAuthError(notFound) = %q, want install hint", got)
	}
	if got := execAuthRemediationHint("gke-gcloud-auth-plugin", "ERROR: credentials file not found"); !strings.Contains(got, "gcloud auth login") || strings.Contains(got, "gcloud components install") {
		t.Errorf("execAuthRemediationHint(installed, not-found stderr) = %q, want gcloud auth login without install hint", got)
	}
}
