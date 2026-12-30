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
		ToolPollEvents,
	}
	for _, name := range readOnlyTools {
		d, ok := byName[name]
		if !ok {
			t.Fatalf("missing tool %q", name)
		}
		if d.Annotations == nil {
			t.Fatalf("%s: Annotations = nil, want non-nil", name)
		}
		if d.Annotations.ReadOnlyHint == nil || !*d.Annotations.ReadOnlyHint {
			t.Errorf("%s: ReadOnlyHint = %+v, want true", name, d.Annotations)
		}
		if d.Annotations.DestructiveHint == nil || *d.Annotations.DestructiveHint {
			t.Errorf("%s: DestructiveHint = %+v, want false", name, d.Annotations)
		}
	}

	for _, name := range []string{ToolConnectDeployment, ToolSendMessage, ToolTaskControl, ToolInspectPR} {
		d, ok := byName[name]
		if !ok {
			t.Fatalf("missing tool %q", name)
		}
		if d.Annotations == nil {
			t.Fatalf("%s: Annotations = nil, want non-nil", name)
		}
		if d.Annotations.ReadOnlyHint == nil || *d.Annotations.ReadOnlyHint {
			t.Errorf("%s: ReadOnlyHint = %+v, want false", name, d.Annotations)
		}
		if d.Annotations.DestructiveHint == nil || *d.Annotations.DestructiveHint {
			t.Errorf("%s: DestructiveHint = %+v, want false", name, d.Annotations)
		}
	}
	if d := byName[ToolInspectPR]; d.Annotations == nil || d.Annotations.IdempotentHint == nil || !*d.Annotations.IdempotentHint {
		t.Errorf("%s: IdempotentHint = %+v, want true", ToolInspectPR, d.Annotations)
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
	origDelay := stepCoalescePollDelay
	stepCoalescePollDelay = 10 * time.Millisecond
	t.Cleanup(func() {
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
	origDelay := stepCoalescePollDelay
	stepCoalescePollDelay = 10 * time.Millisecond
	t.Cleanup(func() {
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
		case 3:
			env = makeCustomEnvelope(
				"Inspecting pods",
				"- **Agent**: `@platform`\n- **Tool Activity**: `kubectl get pods`",
				"Task `platform/task-repeat`: **completed**\n\nAll pods healthy.\n",
			)
		default:
			env = makeCustomEnvelope(
				"Waiting for @platform response",
				"- **Status**: Waiting for next step from `platform/task-zero`",
				"STREAMING_STEP_CONTINUE: Task `platform/task-zero` is actively running (`working`, elapsed 5s).\n",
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
	// Real agent step titled "Waiting for ..." must NOT be treated as a waiting placeholder.
	if isWaitingPlaceholderStep("Waiting for deployment rollout", "- **Tool Activity**: `kubectl rollout status`", "STREAMING_STEP_CONTINUE: Task `platform/task-9`") {
		t.Fatalf("isWaitingPlaceholderStep treated real agent rollout step as placeholder")
	}
	if isWaitingPlaceholderStep("Waiting for pods to become ready", "", "STREAMING_STEP_CONTINUE: Task `platform/task-9`") {
		t.Fatalf("isWaitingPlaceholderStep treated arbitrary 'Waiting for ...' agent title as placeholder")
	}
	if !isWaitingPlaceholderStep("Waiting for @platform response", "", "STREAMING_STEP_CONTINUE: Task `platform/task-9`") {
		t.Fatalf("isWaitingPlaceholderStep missed server waiting placeholder")
	}
	if !isWaitingPlaceholderStep("Waiting for @platform response (elapsed 4s)", "- **Progress**: *Checking*", "STREAMING_STEP_CONTINUE: Task `platform/task-9`") {
		t.Fatalf("isWaitingPlaceholderStep missed server elapsed waiting placeholder")
	}

	// Explicit wait_timeout_seconds: 0 on task_control get must NOT block/coalesce.
	callsBeforeZero := calls.Load()
	resZero := srv.CallTool(ctx, ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"platform/task-zero","wait_timeout_seconds":0}`))
	if resZero.IsError {
		t.Fatalf("wait_timeout_seconds=0 error: %+v", resZero)
	}
	if got := calls.Load() - callsBeforeZero; got != 1 {
		t.Fatalf("wait_timeout_seconds=0 made %d calls, want 1 (no coalescing)", got)
	}
}

func TestNormalizeToolOutputFixesBoldDedupAndDirectoryTombstones(t *testing.T) {
	srv, err := NewServer(ServerOptions{Store: newTestStore(t)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	// Verbatim duplicate answer containing an inner triple-backtick YAML block wrapped in a
	// 4-backtick outer fence must be cleanly removed without corrupting fences or poll_events.
	dupAnswer := "All 12 nodes in the cluster are Ready:\n```yaml\nversion: 1.33.1\nsecret: ****\n```\n\nDocs note: `task_control` takes `task: \"platform/task-1\"` on the server."
	rawTask := "Task `platform/task-1`: **completed**\n\n" + dupAnswer +
		"\n\nCard reports on this turn (1), in the order they arrived:\n\nReport from a card (`n-1` on task `task-1`):\n````text\n" + dupAnswer + "\n````\n\nThe turn's tasks ended; later reports can be read with poll_events (conversation_token `mcp1`, since 2).\n"
	gotText, gotMD := srv.normalizeToolOutput(ToolTaskControl, nil, rawTask, "```kubectl get pods```\n****Processing** pods**\n********\n****1234\n****-****-****-1234\nMask: ****\n**NEXT ACTION REQUIRED**: Call `task_control` with `task: \"platform/task-1\"`")
	if !strings.Contains(gotText, "Docs note: `task_control` takes `task: \"platform/task-1\"` on the server.") {
		t.Errorf("agent answer mentioning task_control + task was altered:\n%s", gotText)
	}
	if strings.Count(gotText, "All 12 nodes in the cluster are Ready:") != 1 {
		t.Errorf("expected duplicated YAML card report answer to appear once, got %d:\n%s", strings.Count(gotText, "All 12 nodes in the cluster are Ready:"), gotText)
	}
	if !strings.Contains(gotText, "secret: ****") {
		t.Errorf("masked secret inside fenced block was corrupted:\n%s", gotText)
	}
	if strings.Contains(gotText, "````") {
		t.Errorf("orphaned outer 4-backtick fence left behind:\n%s", gotText)
	}
	if !strings.Contains(gotText, "poll_events (conversation_token `mcp1`, since 2)") {
		t.Errorf("poll_events tail was stripped:\n%s", gotText)
	}
	if !strings.Contains(gotMD, "\n**Processing pods**\n") || strings.Contains(gotMD, "**Processing** pods**") {
		t.Errorf("collapseNestedBold did not balance nested bold header after inline backticks: %q", gotMD)
	}
	if strings.Contains(gotMD, "NEXT ACTION REQUIRED") {
		t.Errorf("NEXT ACTION REQUIRED boilerplate not stripped from markdown: %q", gotMD)
	}
	if !strings.Contains(gotMD, "\n********\n") || !strings.Contains(gotMD, "\n****1234\n") || !strings.Contains(gotMD, "\n****-****-****-1234\n") || !strings.Contains(gotMD, "Mask: ****") {
		t.Errorf("masked value in markdown was corrupted: %q", gotMD)
	}

	// Distinct report whose body is merely a substring of a longer answer must NOT be dropped.
	longerAnswer := "Task `platform/task-2`: **completed**\n\nIntro paragraph.\n\nAll 12 nodes are healthy and ready.\n\nExtra details." +
		"\n\nCard reports on this turn (1), in the order they arrived:\n\nReport from a card:\n```text\nAll 12 nodes are healthy and ready.\n```\n"
	gotDistinct, _ := srv.normalizeToolOutput(ToolTaskControl, nil, longerAnswer, "")
	if !strings.Contains(gotDistinct, "Card reports on this turn (1)") {
		t.Errorf("distinct substring card report was erroneously dropped:\n%s", gotDistinct)
	}

	statusRaw := "### Streams\n\n| Stream | Messages | Size | Capacity | Consumers |\n| :--- | ---: | ---: | ---: | ---: |\n| `DIRECTORY` | 2 | 128 B | 10.0 MiB | 0 |\n\n### Agents on DIRECTORY\n\n_No agent cards on DIRECTORY._\n"
	gotStatus, _ := srv.normalizeToolOutput(ToolConnectionStatus, nil, statusRaw, "")
	if !strings.Contains(gotStatus, "2 tombstone/historical entries") {
		t.Errorf("expected DIRECTORY tombstone annotation, got:\n%s", gotStatus)
	}
}

func TestSendMessageAcceptsConversationTokenAlias(t *testing.T) {
	var seenArgs []map[string]any
	var reqCount atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req rpcRequest
		_ = json.Unmarshal(body, &req)
		var params struct {
			Arguments map[string]any `json:"arguments"`
		}
		_ = json.Unmarshal(req.Params, &params)
		seenArgs = append(seenArgs, params.Arguments)
		text := "ok"
		if reqCount.Add(1) == 2 {
			text = "STREAMING_STEP_CONTINUE: Task `platform/task-tok1` is actively running (`working`, elapsed 5s).\n\n**Inspecting**\n\n- **Tool Activity**: `kubectl get pods`\n"
		}
		w.Header().Set("Content-Type", contentTypeNDJSON)
		_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
			Content: []TextContent{{Type: contentTypeText, Text: text}},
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

	// 2. Non-string conversation_token must be refused instead of routing to active conversation.
	resBad := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"bad","conversation_token":12345}`))
	if !resBad.IsError {
		t.Fatalf("non-string conversation_token succeeded, want error (seenArgs=%v)", seenArgs)
	}
	if len(seenArgs) != 1 {
		t.Fatalf("non-string conversation_token still sent remote request: %v", seenArgs)
	}

	// 3. Passing an unknown non-minted conversation_token forwards conversation_token directly
	// and preserves conversation_token when stopping the running task by task_id.
	res2 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"resume","conversation_token":"console:conv-1a2b3c4d5e6f"}`))
	if res2.IsError {
		t.Fatalf("server conversation_token failed: %+v", res2)
	}
	if got := seenArgs[1]["conversation_token"]; got != "console:conv-1a2b3c4d5e6f" {
		t.Fatalf("forwarded conversation_token = %v, want console:conv-1a2b3c4d5e6f (args %v)", got, seenArgs[1])
	}
	if _, hasConv := seenArgs[1]["conversation"]; hasConv {
		t.Fatalf("server conversation_token should not also set conversation: %v", seenArgs[1])
	}

	resStop := srv.CallTool(context.Background(), ToolTaskControl, json.RawMessage(`{"action":"stop","task_id":"platform/task-tok1"}`))
	if resStop.IsError {
		t.Fatalf("task_control stop for unknown conversation_token failed: %+v", resStop)
	}
	stopFwd := seenArgs[len(seenArgs)-1]
	if got := stopFwd["conversation_token"]; got != "console:conv-1a2b3c4d5e6f" {
		t.Fatalf("task_control stop conversation_token = %v, want console:conv-1a2b3c4d5e6f (args %v)", got, stopFwd)
	}
	if _, hasConv := stopFwd["conversation"]; hasConv {
		t.Fatalf("task_control stop for token owner should not set conversation alias: %v", stopFwd)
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
	entry, err := store.CreateConversation("triage", "cluster outage | triage\nsecond line")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.SetConversationSessionMode("triage", true); err != nil {
		t.Fatal(err)
	}
	_ = store.WithUpdateLock(func(cfg *PersistentConfig) bool {
		c := cfg.Conversations["triage"]
		c.SubagentRole = "Ops | Lead\nInjected"
		cfg.Conversations["triage"] = c
		return true
	})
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
		"cluster outage",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("enriched manage_session list missing %q:\n%s", want, got)
		}
	}
	// Verify inerttext.Cell prevented pipes and newlines from breaking the 5-column table row.
	var triageRow string
	for line := range strings.SplitSeq(got, "\n") {
		if strings.HasPrefix(line, "| `triage` |") {
			triageRow = line
			break
		}
	}
	if triageRow == "" {
		t.Fatalf("missing triage row in:\n%s", got)
	}
	if gotCols := len(strings.Split(strings.Trim(triageRow, "|"), "|")); gotCols != 5 {
		t.Errorf("triage row column count = %d, want 5 (unescaped pipe broke table):\n%s", gotCols, triageRow)
	}
	if strings.Contains(got, "\nsecond line") || strings.Contains(got, "\nInjected") {
		t.Errorf("newline injected out of markdown table row:\n%s", got)
	}
}
