package mcpbridge

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func hasTool(defs []ToolDefinition, name string) bool {
	for _, d := range defs {
		if d.Name == name {
			return true
		}
	}
	return false
}

func TestVerifyPRToolVisibilityTracksConfiguration(t *testing.T) {
	t.Setenv(envVerifyScript, "")
	t.Setenv("PATH", t.TempDir())

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}

	unconfigured, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(unconfigured.Close)
	if hasTool(unconfigured.toolDefinitions(), ToolVerifyPR) {
		t.Fatalf("expected %s to be omitted from tools/list when unconfigured", ToolVerifyPR)
	}

	// Explicit VerifyCommand advertises verify_pr.
	configured, err := NewServer(ServerOptions{
		Store:         store,
		VerifyCommand: []string{"python3", "/tmp/fake-verify.py"},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(configured.Close)
	if !hasTool(configured.toolDefinitions(), ToolVerifyPR) {
		t.Fatalf("expected %s in tools/list when VerifyCommand is configured", ToolVerifyPR)
	}

	// KUBE_AGENTS_VERIFY_SCRIPT pointing to an existing regular file advertises verify_pr.
	scriptFile := filepath.Join(t.TempDir(), "kube_agents_verify.py")
	if err := os.WriteFile(scriptFile, []byte("#!/usr/bin/env python3\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(envVerifyScript, scriptFile)
	if !hasTool(unconfigured.toolDefinitions(), ToolVerifyPR) {
		t.Fatalf("expected %s in tools/list when %s points to a regular file", ToolVerifyPR, envVerifyScript)
	}
}

func TestVerifyPRBuildsExactCLIArgsOffline(t *testing.T) {
	t.Setenv(envVerifyScript, "")

	var gotName string
	var gotArgs []string
	stubRunner := func(_ context.Context, name string, args ...string) ([]byte, error) {
		gotName = name
		gotArgs = slices.Clone(args)
		return []byte("# kube-agents Pre-Merge Verification: PASS\n"), nil
	}

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{
		Store:         store,
		Runner:        stubRunner,
		VerifyCommand: []string{"python3", "/opt/kube-agents/scripts/kube_agents_verify.py"},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	rawArgs, _ := json.Marshal(map[string]any{
		"repo_root":         "/work/gitops",
		"base_ref":          "main",
		"head_ref":          "HEAD",
		"knowledge_root":    "/work/knowledge",
		"max_risk":          "medium",
		"post_merge_marker": true,
		"post_merge_mode":   "report",
		"format":            "markdown",
		"files":             []string{"clusters/prod/app.yaml", "clusters/prod/pdb.yaml"},
	})
	res := srv.CallTool(context.Background(), ToolVerifyPR, rawArgs)
	if res.IsError {
		t.Fatalf("verify_pr failed: %s", res.Content[0].Text)
	}
	if gotName != "python3" {
		t.Fatalf("runner binary = %q, want python3", gotName)
	}
	wantArgs := []string{
		"/opt/kube-agents/scripts/kube_agents_verify.py",
		"--repo-root", "/work/gitops",
		"--format", "markdown",
		"--fail-on", "never",
		"--base-ref", "main",
		"--head-ref", "HEAD",
		"--knowledge-root", "/work/knowledge",
		"--max-risk", "medium",
		"--post-merge-marker",
		"--post-merge-mode", "report",
		"--files", "clusters/prod/app.yaml", "clusters/prod/pdb.yaml",
	}
	if !slices.Equal(gotArgs, wantArgs) {
		t.Fatalf("runner args = %q\nwant        = %q", gotArgs, wantArgs)
	}
	if !strings.Contains(res.Content[0].Text, "PASS") {
		t.Errorf("unexpected response text: %s", res.Content[0].Text)
	}
}

func TestVerifyPRRejectsUnsafeOrMalformedArguments(t *testing.T) {
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{
		Store:         store,
		VerifyCommand: []string{"python3", "/tmp/fake.py"},
		Runner: func(_ context.Context, _ string, _ ...string) ([]byte, error) {
			t.Fatal("runner must not be called for invalid arguments")
			return nil, nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	cases := []struct {
		name string
		args map[string]any
	}{
		{name: "missing repo_root", args: map[string]any{"base_ref": "main"}},
		{name: "missing base_ref and files", args: map[string]any{"repo_root": "/repo"}},
		{name: "worktree without base_ref", args: map[string]any{"repo_root": "/repo", "worktree": true, "files": []string{"a.yaml"}}},
		{name: "flag injection in repo_root", args: map[string]any{"repo_root": "--evil", "base_ref": "main"}},
		{name: "flag injection in base_ref", args: map[string]any{"repo_root": "/repo", "base_ref": "--upload-pack=x"}},
		{name: "flag injection in files", args: map[string]any{"repo_root": "/repo", "files": []string{"--output-file=/tmp/x"}}},
		{name: "invalid format", args: map[string]any{"repo_root": "/repo", "base_ref": "main", "format": "yaml"}},
		{name: "invalid max_risk", args: map[string]any{"repo_root": "/repo", "base_ref": "main", "max_risk": "unknown"}},
		{name: "invalid post_merge_mode", args: map[string]any{"repo_root": "/repo", "base_ref": "main", "post_merge_mode": "invalid"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw, _ := json.Marshal(tc.args)
			res := srv.CallTool(context.Background(), ToolVerifyPR, raw)
			if !res.IsError {
				t.Fatalf("expected error for %s, got success: %s", tc.name, res.Content[0].Text)
			}
		})
	}
}

func TestVerifyPRTruncatesOversizedOutput(t *testing.T) {
	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	big := strings.Repeat("a", maxVerifyOutputBytes+128)
	srv, err := NewServer(ServerOptions{
		Store:         store,
		VerifyCommand: []string{"python3", "/tmp/fake.py"},
		Runner: func(_ context.Context, _ string, _ ...string) ([]byte, error) {
			return []byte(big), nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	raw, _ := json.Marshal(map[string]any{"repo_root": "/repo", "base_ref": "main"})
	res := srv.CallTool(context.Background(), ToolVerifyPR, raw)
	if res.IsError {
		t.Fatalf("unexpected error: %s", res.Content[0].Text)
	}
	if !strings.HasSuffix(res.Content[0].Text, verifyTruncatedSuffix) {
		t.Errorf("expected truncation suffix on oversized output")
	}
}

func TestVerifyPREndToEndWithPythonScript(t *testing.T) {
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 not on PATH")
	}
	if err := exec.Command("python3", "-c", "import yaml").Run(); err != nil {
		t.Skip("PyYAML not installed in python3")
	}
	scriptPath, err := filepath.Abs(filepath.Join("..", "..", "scripts", "kube_agents_verify.py"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(scriptPath); err != nil {
		t.Fatalf("verifier script not found at %s: %v", scriptPath, err)
	}

	repo := t.TempDir()
	decDir := filepath.Join(repo, "knowledge", "decision")
	if err := os.MkdirAll(decDir, 0o755); err != nil {
		t.Fatal(err)
	}
	decContent := "---\n" +
		"type: decision\n" +
		"id: DEC-2026-042\n" +
		"title: Forbid hostNetwork on web\n" +
		"status: active\n" +
		"date: 2026-10-01\n" +
		"scope:\n" +
		"  paths:\n" +
		"    - clusters/**/web/**\n" +
		"guard:\n" +
		"  rule: web must not set hostNetwork.\n" +
		"  severity: block\n" +
		"  expect:\n" +
		"    file: \"clusters/**/web/*.yaml\"\n" +
		"    path: spec.template.spec.hostNetwork\n" +
		"    op: absent\n" +
		"---\n\nNever enable hostNetwork.\n"
	if err := os.WriteFile(filepath.Join(decDir, "DEC-2026-042.md"), []byte(decContent), 0o600); err != nil {
		t.Fatal(err)
	}
	manifestDir := filepath.Join(repo, "clusters", "dev-east", "web")
	if err := os.MkdirAll(manifestDir, 0o755); err != nil {
		t.Fatal(err)
	}
	manifest := "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: web\n" +
		"spec:\n  replicas: 2\n  selector:\n    matchLabels:\n      app: web\n" +
		"  template:\n    metadata:\n      labels:\n        app: web\n" +
		"    spec:\n      hostNetwork: true\n      containers:\n      - name: web\n        image: web:1.0\n"
	if err := os.WriteFile(filepath.Join(manifestDir, "deploy.yaml"), []byte(manifest), 0o600); err != nil {
		t.Fatal(err)
	}

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{
		Store:         store,
		VerifyCommand: []string{"python3", scriptPath},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	raw, _ := json.Marshal(map[string]any{
		"repo_root":         repo,
		"files":             []string{"clusters/dev-east/web/deploy.yaml"},
		"format":            "json",
		"post_merge_marker": true,
	})
	res := srv.CallTool(context.Background(), ToolVerifyPR, raw)
	if res.IsError {
		t.Fatalf("verify_pr end-to-end failed: %s", res.Content[0].Text)
	}
	var report struct {
		Verdict        string `json:"verdict"`
		DecisionMemory struct {
			Findings []struct {
				ID string `json:"id"`
			} `json:"findings"`
		} `json:"decision_memory"`
		PostMergeWatch struct {
			Switch string `json:"switch"`
		} `json:"post_merge_watch"`
	}
	if err := json.Unmarshal([]byte(res.Content[0].Text), &report); err != nil {
		t.Fatalf("parsing JSON output: %v\noutput:\n%s", err, res.Content[0].Text)
	}
	if report.Verdict != "block" {
		t.Errorf("verdict = %q, want block", report.Verdict)
	}
	if len(report.DecisionMemory.Findings) != 1 || report.DecisionMemory.Findings[0].ID != "DEC-2026-042" {
		t.Errorf("expected DEC-2026-042 finding, got %+v", report.DecisionMemory.Findings)
	}
	if report.PostMergeWatch.Switch != "KUBEAGENTS_POST_MERGE_CHECK=report" {
		t.Errorf("post_merge_watch.switch = %q, want KUBEAGENTS_POST_MERGE_CHECK=report", report.PostMergeWatch.Switch)
	}
}

type verifyPRRecordingHost struct {
	seenNames []string
}

func (h *verifyPRRecordingHost) AugmentToolSchemas(defs []ToolDefinition) []ToolDefinition {
	h.seenNames = h.seenNames[:0]
	for i := range defs {
		h.seenNames = append(h.seenNames, defs[i].Name)
		if defs[i].Name == ToolVerifyPR {
			defs[i].Description += " [host-augmented]"
		}
	}
	return defs
}

func (h *verifyPRRecordingHost) OnBeforeToolCall(context.Context, *Server, string, json.RawMessage, CallMeta) {
}
func (h *verifyPRRecordingHost) ResolveConversation(context.Context, *Server, string, json.RawMessage) (ConversationEntry, bool) {
	return ConversationEntry{}, false
}
func (h *verifyPRRecordingHost) OnConnectDeployment(context.Context, *Server, *DeploymentProfile, ConversationEntry, json.RawMessage, CallMeta) {
}
func (h *verifyPRRecordingHost) HandleManageSessionAction(context.Context, *Server, string, string, string, json.RawMessage, CallMeta) (bool, string, string, string, error) {
	return false, "", "", "", nil
}
func (h *verifyPRRecordingHost) HandlePollEvents(context.Context, *Server, json.RawMessage) (string, error) {
	return "", nil
}
func (h *verifyPRRecordingHost) OnAfterToolCall(_ context.Context, _ *Server, _ string, _ bool, text, md string) (string, string) {
	return text, md
}
func (h *verifyPRRecordingHost) OnKeepAliveTick(context.Context, *Server) bool { return false }
func (h *verifyPRRecordingHost) IsCascadeCanceled(context.Context, *Server, string, string) bool {
	return false
}
func (h *verifyPRRecordingHost) Close() {}

func TestVerifyPRVisibleToHostIntegrationAugmentToolSchemas(t *testing.T) {
	t.Setenv(envVerifyScript, "")

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	host := &verifyPRRecordingHost{}
	srv, err := NewServer(ServerOptions{
		Store:         store,
		Host:          host,
		VerifyCommand: []string{"python3", "/tmp/fake-verify.py"},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	defs := srv.toolDefinitions()
	if !slices.Contains(host.seenNames, ToolVerifyPR) {
		t.Fatalf("HostIntegration.AugmentToolSchemas saw %v, missing %q", host.seenNames, ToolVerifyPR)
	}
	var found bool
	for _, d := range defs {
		if d.Name == ToolVerifyPR {
			found = true
			if !strings.HasSuffix(d.Description, "[host-augmented]") {
				t.Errorf("expected host augmentation on %s description, got %q", ToolVerifyPR, d.Description)
			}
		}
	}
	if !found {
		t.Fatalf("%s missing from final toolDefinitions()", ToolVerifyPR)
	}
}
