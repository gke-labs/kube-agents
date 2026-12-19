package mcpbridge

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestToolDefinitionsExposeAccurateToolAnnotations(t *testing.T) {
	srv, err := NewServer(ServerOptions{Store: newTestStore(t)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	raw := srv.HandleJSONRPC(context.Background(), []byte(`{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}`))
	var resp struct {
		Result struct {
			Tools []ToolDefinition `json:"tools"`
		} `json:"result"`
	}
	if err := json.Unmarshal(raw, &resp); err != nil {
		t.Fatalf("unmarshal tools/list: %v", err)
	}

	byName := make(map[string]ToolDefinition, len(resp.Result.Tools))
	for _, d := range resp.Result.Tools {
		byName[d.Name] = d
	}

	readOnlyTools := []string{
		ToolDiscoverDeployments,
		ToolConnectionStatus,
		ToolReadTopics,
		ToolInspectPR,
		ToolPollEvents,
	}
	for _, name := range readOnlyTools {
		d, ok := byName[name]
		if !ok {
			t.Fatalf("missing tool %q", name)
		}
		if d.Annotations == nil || d.Annotations.ReadOnlyHint == nil || !*d.Annotations.ReadOnlyHint {
			t.Errorf("%s: ReadOnlyHint = %+v, want true", name, d.Annotations)
		}
		if d.Annotations == nil || d.Annotations.DestructiveHint == nil || *d.Annotations.DestructiveHint {
			t.Errorf("%s: DestructiveHint = %+v, want false", name, d.Annotations)
		}
	}

	for _, name := range []string{ToolConnectDeployment, ToolSendMessage, ToolTaskControl} {
		d := byName[name]
		if d.Annotations == nil || d.Annotations.ReadOnlyHint == nil || *d.Annotations.ReadOnlyHint {
			t.Errorf("%s: ReadOnlyHint = %+v, want false", name, d.Annotations)
		}
		if d.Annotations.DestructiveHint == nil || *d.Annotations.DestructiveHint {
			t.Errorf("%s: DestructiveHint = %+v, want false", name, d.Annotations)
		}
	}

	ms := byName[ToolManageSession]
	if ms.Annotations == nil || ms.Annotations.DestructiveHint == nil || !*ms.Annotations.DestructiveHint {
		t.Errorf("%s: DestructiveHint = %+v, want true", ToolManageSession, ms.Annotations)
	}
}

func makeCustomEnvelope(title, md, result string) string {
	b, _ := json.Marshal(map[string]any{
		"_custom_tool_result": true,
		"title":               title,
		"markdown":            md,
		"result":              result,
	})
	return string(b)
}

func TestCoalesceStreamingNoOpStepsAbsorbsWaitingPlaceholders(t *testing.T) {
	origWin := stepCoalesceWindow
	origDelay := stepCoalescePollDelay
	stepCoalesceWindow = 2 * time.Second
	stepCoalescePollDelay = 10 * time.Millisecond
	t.Cleanup(func() {
		stepCoalesceWindow = origWin
		stepCoalescePollDelay = origDelay
	})

	var calls atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req rpcRequest
		_ = json.Unmarshal(body, &req)
		n := calls.Add(1)
		var env string
		switch n {
		case 1, 2:
			env = makeCustomEnvelope(
				"Waiting for @platform response",
				fmt.Sprintf("- **Agent**: `@platform`\n- **Status**: Waiting for next step from `platform/task-9` (elapsed %ds)", n*5),
				fmt.Sprintf("STREAMING_STEP_CONTINUE: Task `platform/task-9` is actively running (`working`, elapsed %ds).\n\n**NEXT ACTION REQUIRED**: Call `task_control` with `action: \"get\"`, `task: \"platform/task-9\"`, `task_id: \"platform/task-9\"`.", n*5),
			)
		default:
			env = makeCustomEnvelope(
				"Checking cluster nodes",
				"- **Agent**: `@platform`\n- **Tool Activity**: `kubectl get nodes`",
				"STREAMING_STEP_CONTINUE: Task `platform/task-9` is actively running (`working`, elapsed 15s).\n\n**Checking cluster nodes**\n\n- **Tool Activity**: `kubectl get nodes`\n\n**NEXT ACTION REQUIRED**: Call `task_control` with `action: \"get\"`, `task: \"platform/task-9\"`, `task_id: \"platform/task-9\"`.",
			)
		}
		w.Header().Set("Content-Type", contentTypeNDJSON)
		_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
			Content: []TextContent{{Type: contentTypeText, Text: env}},
		}))
	}))
	t.Cleanup(gw.Close)

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "ns", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	var progressCount atomic.Int32
	ctx := WithCallMeta(context.Background(), CallMeta{ConversationID: "conv-1", StepStreaming: StepStreamingOn})
	ctx = WithProgressCallback(ctx, func(int, string) { progressCount.Add(1) })

	res := srv.CallTool(ctx, ToolSendMessage, json.RawMessage(`{"message":"check nodes"}`))
	if res.IsError {
		t.Fatalf("send_message error: %+v", res)
	}
	if calls.Load() != 3 {
		t.Fatalf("expected 3 internal calls (2 waiting placeholders + 1 real step), got %d", calls.Load())
	}
	if progressCount.Load() < 2 {
		t.Fatalf("expected at least 2 progress callbacks while coalescing, got %d", progressCount.Load())
	}
	if res.CustomTitle != "Checking cluster nodes" {
		t.Fatalf("CustomTitle = %q, want Checking cluster nodes", res.CustomTitle)
	}
	if strings.Contains(res.Content[0].Text, "`task: \"platform/task-9\"`") {
		t.Fatalf("expected server `task:` hint to be rewritten to `task_id:`, got:\n%s", res.Content[0].Text)
	}
	if !strings.Contains(res.Content[0].Text, "`task_id: \"platform/task-9\"`") {
		t.Fatalf("expected `task_id:` hint in response, got:\n%s", res.Content[0].Text)
	}
}

func TestCoalesceStreamingNoOpStepsAbsorbsRepeatedFingerprintUntilTerminal(t *testing.T) {
	origWin := stepCoalesceWindow
	origDelay := stepCoalescePollDelay
	stepCoalesceWindow = 2 * time.Second
	stepCoalescePollDelay = 10 * time.Millisecond
	t.Cleanup(func() {
		stepCoalesceWindow = origWin
		stepCoalescePollDelay = origDelay
	})

	var calls atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req rpcRequest
		_ = json.Unmarshal(body, &req)
		n := calls.Add(1)
		var env string
		switch n {
		case 1, 2:
			env = makeCustomEnvelope(
				"Inspecting pods",
				"- **Agent**: `@platform`\n- **Tool Activity**: `kubectl get pods`",
				fmt.Sprintf("STREAMING_STEP_CONTINUE: Task `platform/task-repeat` is actively running (`working`, elapsed %ds).\n\n**Inspecting pods**\n\n- **Tool Activity**: `kubectl get pods`\n", n*5),
			)
		default:
			env = makeCustomEnvelope(
				"Inspecting pods",
				"- **Agent**: `@platform`\n- **Tool Activity**: `kubectl get pods`",
				"Task `platform/task-repeat`: **completed**\n\nAll pods healthy.\n",
			)
		}
		w.Header().Set("Content-Type", contentTypeNDJSON)
		_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
			Content: []TextContent{{Type: contentTypeText, Text: env}},
		}))
	}))
	t.Cleanup(gw.Close)

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "ns", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	ctx := WithCallMeta(context.Background(), CallMeta{ConversationID: "conv-1", StepStreaming: StepStreamingOn})
	// Call 1 returns the first real step ("Inspecting pods") right away and records its fingerprint.
	res1 := srv.CallTool(ctx, ToolSendMessage, json.RawMessage(`{"message":"check pods"}`))
	if res1.IsError || calls.Load() != 1 {
		t.Fatalf("first call: err=%v calls=%d", res1.IsError, calls.Load())
	}
	// Call 2 sees the identical step fingerprint (call #2) -> coalesces internally to call #3 (terminal).
	res2 := srv.CallTool(ctx, ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"platform/task-repeat"}`))
	if res2.IsError {
		t.Fatalf("second call error: %+v", res2)
	}
	if calls.Load() != 3 {
		t.Fatalf("calls = %d, want 3 (coalesced duplicate step into terminal answer)", calls.Load())
	}
	if !strings.Contains(res2.Content[0].Text, "All pods healthy.") {
		t.Fatalf("expected final answer, got:\n%s", res2.Content[0].Text)
	}
}

func TestNormalizeToolOutputFixesBoldDedupAndDirectoryTombstones(t *testing.T) {
	srv, err := NewServer(ServerOptions{Store: newTestStore(t)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	dupAnswer := "All 12 nodes in the cluster are Ready and running Kubernetes 1.33.1."
	rawTask := "Task `platform/task-1`: **completed**\n\n****Summary** check**\n\n" + dupAnswer +
		"\n\nCard reports on this turn (1), in the order they arrived:\n\nReport from a card (`n-1` on task `task-1`):\n```text\n" + dupAnswer + "\n```\n\nThe turn's tasks ended; later reports can be read with poll_events (conversation_token `mcp1`, since 2).\n"
	gotText, gotMD := srv.normalizeToolOutput(ToolTaskControl, nil, rawTask, "****Processing** pods**\n**NEXT ACTION REQUIRED**: Call task_control")
	if strings.Contains(gotText, "****") {
		t.Errorf("text still contains ****: %q", gotText)
	}
	if strings.Count(gotText, dupAnswer) != 1 {
		t.Errorf("expected duplicated card report answer to appear once, got %d:\n%s", strings.Count(gotText, dupAnswer), gotText)
	}
	if !strings.Contains(gotText, "poll_events (conversation_token `mcp1`, since 2)") {
		t.Errorf("poll_events tail was stripped:\n%s", gotText)
	}
	if strings.Contains(gotMD, "****") || strings.Contains(gotMD, "NEXT ACTION REQUIRED") {
		t.Errorf("markdown not cleaned: %q", gotMD)
	}

	statusRaw := "### Streams\n\n| Stream | Messages | Size | Capacity | Consumers |\n| :--- | ---: | ---: | ---: | ---: |\n| `DIRECTORY` | 2 | 128 B | 10.0 MiB | 0 |\n\n### Agents on DIRECTORY\n\n_No agent cards on DIRECTORY._\n"
	gotStatus, _ := srv.normalizeToolOutput(ToolConnectionStatus, nil, statusRaw, "")
	if !strings.Contains(gotStatus, "2 tombstone/historical entries") {
		t.Errorf("expected DIRECTORY tombstone annotation, got:\n%s", gotStatus)
	}
}

func TestSendMessageAcceptsConversationTokenAlias(t *testing.T) {
	var seenArgs []map[string]any
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req rpcRequest
		_ = json.Unmarshal(body, &req)
		var params struct {
			Arguments map[string]any `json:"arguments"`
		}
		_ = json.Unmarshal(req.Params, &params)
		seenArgs = append(seenArgs, params.Arguments)
		w.Header().Set("Content-Type", contentTypeNDJSON)
		_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
			Content: []TextContent{{Type: contentTypeText, Text: "ok"}},
		}))
	}))
	t.Cleanup(gw.Close)

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "ns", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	localEntry, err := store.CreateConversation("triage", "triage desc")
	if err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	// 1. Passing local console token via conversation_token maps to the local alias.
	res1 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"hello","conversation_token":"console:`+localEntry.Token+`"}`))
	if res1.IsError {
		t.Fatalf("local conversation_token failed: %+v", res1)
	}
	if got := seenArgs[0]["conversation"]; got != "triage" {
		t.Fatalf("forwarded conversation = %v, want triage (args %v)", got, seenArgs[0])
	}
	if _, hasTok := seenArgs[0]["conversation_token"]; hasTok {
		t.Fatalf("local token leaked as conversation_token: %v", seenArgs[0])
	}

	// 2. Passing a server-minted token forwards conversation_token directly without overwriting with default.
	res2 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"resume","conversation_token":"mcpabc123"}`))
	if res2.IsError {
		t.Fatalf("server conversation_token failed: %+v", res2)
	}
	if got := seenArgs[1]["conversation_token"]; got != "mcpabc123" {
		t.Fatalf("forwarded conversation_token = %v, want mcpabc123 (args %v)", got, seenArgs[1])
	}
	if _, hasConv := seenArgs[1]["conversation"]; hasConv {
		t.Fatalf("server conversation_token should not also set conversation: %v", seenArgs[1])
	}
}

func TestMergeRemoteConversationsPreservesDescriptionAndCreatedAt(t *testing.T) {
	store := newTestStore(t)
	created, err := store.CreateConversation("ops", "keep this description")
	if err != nil {
		t.Fatal(err)
	}
	origCreatedAt := created.CreatedAt

	store.MergeRemoteConversations(map[string]ConversationEntry{
		"ops": {
			Alias:       "ops",
			Token:       created.Token,
			SessionMode: true,
			Description: "",
		},
	}, "")

	got, ok := store.LookupConversation("ops")
	if !ok {
		t.Fatal("ops conversation missing after merge")
	}
	if got.Description != "keep this description" {
		t.Fatalf("Description = %q, want keep this description", got.Description)
	}
	if !got.CreatedAt.Equal(origCreatedAt) {
		t.Fatalf("CreatedAt = %v, want %v", got.CreatedAt, origCreatedAt)
	}
	if !got.SessionMode {
		t.Fatal("SessionMode was not updated to true")
	}
}

func TestManageSessionListEnrichesSessionModeAndDescription(t *testing.T) {
	store := newTestStore(t)
	entry, err := store.CreateConversation("triage", "cluster outage triage")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.SetConversationSessionMode("triage", true); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	remote := "## Conversations\n\nThese are this server's memory only: a restart forgets the names, and a conversation resumes by its token (pass it as `conversation_token`).\n\n" +
		"| Name | Token | Description | Last used |\n| :--- | :--- | :--- | :--- |\n" +
		"| `triage` | `console:" + entry.Token + "` | \u2014 | 2026-12-17T20:00:00Z |\n"

	got, _ := srv.normalizeToolOutput(ToolManageSession, json.RawMessage(`{"action":"list"}`), remote, "")
	for _, want := range []string{
		"(pass the alias as `conversation`, or the token as `conversation_token`)",
		"| Name | Token | Session | Description | Last used |",
		"`/session`",
		"`cluster outage triage`",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("enriched manage_session list missing %q:\n%s", want, got)
		}
	}
}
