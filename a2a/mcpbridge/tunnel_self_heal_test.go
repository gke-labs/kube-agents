package mcpbridge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/mcp"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func ndjsonToolOKResponse(text string) *http.Response {
	line := string(marshalRPCResult(json.RawMessage("1"), CallToolResult{
		Content: []TextContent{{Type: contentTypeText, Text: text}},
	})) + "\n"
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{contentTypeNDJSON}},
		Body:       io.NopCloser(strings.NewReader(line)),
	}
}

func TestCallRemoteToolTransparentlyRetriesReadOnlyOnStaleTunnelEOF(t *testing.T) {
	var attempts atomic.Int32
	tun := &countingTunnel{}
	g := &gatewayBridgeSession{
		tunnel:  tun,
		baseURL: "http://a2a-mcp",
		httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if attempts.Add(1) == 1 {
				return nil, io.EOF
			}
			return ndjsonToolOKResponse("recovered status"), nil
		})},
	}
	g.markSuccess()

	txt, _, _, err := g.callRemoteTool(context.Background(), ToolConnectionStatus, nil, CallMeta{}, PersistentConfig{}, nil)
	if err != nil {
		t.Fatalf("callRemoteTool failed instead of recovering: %v", err)
	}
	if txt != "recovered status" {
		t.Fatalf("text = %q, want recovered status", txt)
	}
	if attempts.Load() != 2 {
		t.Fatalf("attempts = %d, want 2", attempts.Load())
	}
	if tun.restarts.Load() != 1 {
		t.Fatalf("restarts = %d, want 1", tun.restarts.Load())
	}
}

func TestCallRemoteToolSendMessageRetryPolicy(t *testing.T) {
	t.Run("mid-stream EOF does not double submit", func(t *testing.T) {
		var attempts atomic.Int32
		tun := &countingTunnel{}
		g := &gatewayBridgeSession{
			tunnel:  tun,
			baseURL: "http://a2a-mcp",
			httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				attempts.Add(1)
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": []string{contentTypeNDJSON}},
					Body:       io.NopCloser(bytes.NewReader(nil)),
				}, nil
			})},
		}
		g.markSuccess()

		_, _, _, err := g.callRemoteTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"hi"}`), CallMeta{}, PersistentConfig{}, nil)
		if err == nil {
			t.Fatal("expected error on empty response for send_message")
		}
		if attempts.Load() != 1 {
			t.Fatalf("send_message retried %d times after HTTP response; must not double-submit", attempts.Load())
		}
		if tun.restarts.Load() != 1 {
			t.Fatalf("restarts = %d, want 1 (still restart tunnel for subsequent calls)", tun.restarts.Load())
		}
	})

	t.Run("http 500 with timeout text does not double submit send_message", func(t *testing.T) {
		var attempts atomic.Int32
		tun := &countingTunnel{}
		g := &gatewayBridgeSession{
			tunnel:  tun,
			baseURL: "http://a2a-mcp",
			httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				attempts.Add(1)
				return &http.Response{
					StatusCode: http.StatusInternalServerError,
					Header:     http.Header{"Content-Type": []string{"text/plain"}},
					Body:       io.NopCloser(strings.NewReader("upstream timed out after 30s")),
				}, nil
			})},
		}
		g.markSuccess()

		_, _, _, err := g.callRemoteTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"hi"}`), CallMeta{}, PersistentConfig{}, nil)
		if err == nil {
			t.Fatal("expected error on HTTP 500 for send_message")
		}
		if attempts.Load() != 1 {
			t.Fatalf("send_message retried %d times after HTTP 500 response; must not double-submit", attempts.Load())
		}
	})

	t.Run("pre-send port-forward dial error retries once", func(t *testing.T) {
		var attempts atomic.Int32
		tun := &countingTunnel{}
		g := &gatewayBridgeSession{
			tunnel:  tun,
			baseURL: "http://a2a-mcp",
			httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				if attempts.Add(1) == 1 {
					return nil, errors.New("creating port-forward error stream: Timeout occurred")
				}
				return ndjsonToolOKResponse("sent ok"), nil
			})},
		}
		g.markSuccess()

		txt, _, _, err := g.callRemoteTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"hi"}`), CallMeta{}, PersistentConfig{}, nil)
		if err != nil {
			t.Fatalf("pre-send dial failure did not retry: %v", err)
		}
		if txt != "sent ok" || attempts.Load() != 2 || tun.restarts.Load() != 1 {
			t.Fatalf("got txt=%q attempts=%d restarts=%d; want sent ok, 2, 1", txt, attempts.Load(), tun.restarts.Load())
		}
	})
}

func TestQueryRemoteSwarmRestartsAndRetriesOnTransportError(t *testing.T) {
	var attempts atomic.Int32
	tun := &countingTunnel{}
	g := &gatewayBridgeSession{
		tunnel:  tun,
		baseURL: "http://a2a-mcp",
		httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if attempts.Add(1) == 1 {
				return nil, errors.New("read tcp: connection reset by peer")
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"Content-Type": []string{contentTypeJSON}},
				Body:       io.NopCloser(strings.NewReader(`{"ok":true}`)),
			}, nil
		})},
	}
	g.markSuccess()

	var resp struct {
		OK bool `json:"ok"`
	}
	if err := g.queryRemoteSwarm(context.Background(), map[string]string{"op": "status"}, &resp); err != nil {
		t.Fatalf("queryRemoteSwarm failed: %v", err)
	}
	if !resp.OK || attempts.Load() != 2 || tun.restarts.Load() != 1 {
		t.Fatalf("resp=%+v attempts=%d restarts=%d; want ok=true, 2, 1", resp, attempts.Load(), tun.restarts.Load())
	}
}

func TestIdleTunnelProbedBeforeRequest(t *testing.T) {
	origThreshold := idleTunnelProbeThreshold
	idleTunnelProbeThreshold = 50 * time.Millisecond
	t.Cleanup(func() { idleTunnelProbeThreshold = origThreshold })

	var healthChecks, toolCalls atomic.Int32
	tun := &countingTunnel{}
	g := &gatewayBridgeSession{
		tunnel:  tun,
		baseURL: "http://a2a-mcp",
		httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			if r.URL.Path == remoteMCPHealthPath {
				healthChecks.Add(1)
				return nil, io.EOF
			}
			toolCalls.Add(1)
			return ndjsonToolOKResponse("fresh"), nil
		})},
	}
	g.lastSuccess.Store(time.Now().Add(-time.Second).UnixNano())

	txt, _, _, err := g.callRemoteTool(context.Background(), ToolReadTopics, nil, CallMeta{}, PersistentConfig{}, nil)
	if err != nil {
		t.Fatalf("callRemoteTool: %v", err)
	}
	if txt != "fresh" {
		t.Fatalf("txt = %q, want fresh", txt)
	}
	if healthChecks.Load() != 1 || tun.restarts.Load() != 1 || toolCalls.Load() != 1 {
		t.Fatalf("healthChecks=%d restarts=%d toolCalls=%d; want 1, 1, 1", healthChecks.Load(), tun.restarts.Load(), toolCalls.Load())
	}
}

func TestConnectionStatusBoundedByTimeout(t *testing.T) {
	origTimeout := connectionStatusTimeout
	connectionStatusTimeout = 120 * time.Millisecond
	t.Cleanup(func() { connectionStatusTimeout = origTimeout })

	release := make(chan struct{})
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-release:
		}
	}))
	t.Cleanup(gw.Close)
	t.Cleanup(func() { close(release) })

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name: "hang-cluster", DirectMCPURL: gw.URL, Namespace: "ns", PlatformAgentName: "pa", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	start := time.Now()
	res := srv.CallTool(context.Background(), ToolConnectionStatus, json.RawMessage(`{}`))
	elapsed := time.Since(start)
	if res.IsError {
		t.Fatalf("connection_status returned IsError=true instead of warning fallback: %+v", res)
	}
	if elapsed > 2*time.Second {
		t.Fatalf("connection_status took %v, want bounded near %v", elapsed, connectionStatusTimeout)
	}
	if !strings.Contains(res.Content[0].Text, "Remote Status Warning") {
		t.Fatalf("expected Remote Status Warning fallback, got %q", res.Content[0].Text)
	}
}

func TestConnectAndStatusEnrichClusterIdentityAndConsoleURL(t *testing.T) {
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req rpcRequest
		_ = json.Unmarshal(body, &req)
		statusMD := "## kube-agents A2A bus status\n\n| Property | Value |\n| :--- | :--- |\n| **Install** | `kubeagents-system/platform` on cluster `\u2014` |\n"
		w.Header().Set("Content-Type", contentTypeNDJSON)
		_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
			Content: []TextContent{{Type: contentTypeText, Text: statusMD}},
		}))
	}))
	t.Cleanup(gw.Close)

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name:              "prod-gke",
		KubeContext:       "gke_my-proj_us-central1_prod-gke",
		ProjectID:         "my-proj",
		Location:          "us-central1",
		ClusterName:       "prod-gke",
		Namespace:         "kubeagents-system",
		PlatformAgentName: "platform",
		DirectMCPURL:      gw.URL,
		Ready:             true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	connRes := srv.CallTool(context.Background(), ToolConnectDeployment, json.RawMessage(`{"deployment":"prod-gke"}`))
	if connRes.IsError {
		t.Fatalf("connect_deployment error: %+v", connRes)
	}
	connText := connRes.Content[0].Text
	for _, want := range []string{
		"**Connected to deployment** `prod-gke`",
		"gke_my-proj_us-central1_prod-gke",
		"https://console.cloud.google.com/kubernetes/clusters/details/us-central1/prod-gke/details?project=my-proj",
		"on cluster `prod-gke` (`my-proj/us-central1`)",
	} {
		if !strings.Contains(connText, want) {
			t.Errorf("connect_deployment output missing %q:\n%s", want, connText)
		}
	}
	if strings.Contains(connText, "on cluster `\u2014`") {
		t.Errorf("connect_deployment left blank cluster dash:\n%s", connText)
	}

	statusRes := srv.CallTool(context.Background(), ToolConnectionStatus, json.RawMessage(`{}`))
	if statusRes.IsError {
		t.Fatalf("connection_status error: %+v", statusRes)
	}
	statusText := statusRes.Content[0].Text
	if !strings.Contains(statusText, "on cluster `prod-gke` (`my-proj/us-central1`)") {
		t.Errorf("connection_status did not fill blank cluster:\n%s", statusText)
	}
	if strings.Contains(statusText, "**Connected to deployment**") {
		t.Errorf("connection_status should not prepend connect banner:\n%s", statusText)
	}
}

func TestStalledSubmittedTaskEmitsPlatformOfflineDiagnostic(t *testing.T) {
	origThreshold := stalledSubmittedThreshold
	stalledSubmittedThreshold = 15 * time.Millisecond
	t.Cleanup(func() { stalledSubmittedThreshold = origThreshold })

	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req struct {
			ID     json.RawMessage `json:"id"`
			Params struct {
				Name string `json:"name"`
			} `json:"params"`
		}
		_ = json.Unmarshal(body, &req)
		var text string
		switch req.Params.Name {
		case ToolSendMessage, ToolTaskControl:
			text = "Task `platform/task-stall-1`: **submitted** (still running; call task_control get)"
		case ToolConnectionStatus:
			text = "## kube-agents A2A bus status\n\n### Consumers\n\n| Stream | Consumer | Pending | Ack pending | Bound |\n| :--- | :--- | ---: | ---: | :--- |\n| `TASKS` | `bridge-platform` | 3 | 0 | false |\n"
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
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "kubeagents-system", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	res1 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"check cluster"}`))
	if res1.IsError {
		t.Fatalf("send_message error: %+v", res1)
	}
	time.Sleep(25 * time.Millisecond)

	res2 := srv.CallTool(context.Background(), ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"task-stall-1"}`))
	if res2.IsError {
		t.Fatalf("task_control get error: %+v", res2)
	}
	if !strings.Contains(res2.Content[0].Text, "Platform health warning") || !strings.Contains(res2.Content[0].Text, "bridge-platform") {
		t.Fatalf("expected platform offline diagnostic warning, got:\n%s", res2.Content[0].Text)
	}
}

func TestStalledStreamedContinueFormatAndMissingBridgeConsumerDiagnostic(t *testing.T) {
	origThreshold := stalledSubmittedThreshold
	stalledSubmittedThreshold = 15 * time.Millisecond
	t.Cleanup(func() { stalledSubmittedThreshold = origThreshold })

	// Build real streamed responses from a2a/mcp/format_steps.go rather than hand-written strings.
	_, _, streamedWaiting := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-stream-1"},
		},
		Elapsed:       15 * time.Second,
		StillRunning:  true,
		WaitStepTitle: "Waiting for @platform response (elapsed 15s)",
	})
	if !isTaskSubmittedWithNoSteps(streamedWaiting) {
		t.Fatalf("isTaskSubmittedWithNoSteps(real STREAMING_STEP_CONTINUE waiting) = false, want true:\n%s", streamedWaiting)
	}
	_, _, streamedWaitingFallback := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-stream-1"},
		},
		Elapsed:      15 * time.Second,
		StillRunning: true,
	})
	if !isTaskSubmittedWithNoSteps(streamedWaitingFallback) {
		t.Fatalf("isTaskSubmittedWithNoSteps(real STREAMING_STEP_CONTINUE waiting without WaitStepTitle) = false, want true:\n%s", streamedWaitingFallback)
	}

	activeStep := mcp.StepDetail{
		StepKey: "step-1",
		Agent:   "platform",
		Thought: "Checking cluster pods",
		Activities: []mcp.ActivityItem{{
			Tool:  "bash",
			Title: "kubectl get pods",
		}},
	}
	_, _, streamedActive := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-stream-1"},
			Task: &lib.Task{State: lib.StateWorking},
		},
		StepDetails:       []mcp.StepDetail{activeStep},
		NewStepDetails:    []mcp.StepDetail{activeStep},
		PrevReportedSteps: 0,
		LastReportedSteps: 1,
		Elapsed:           15 * time.Second,
		StillRunning:      true,
	})
	if isTaskSubmittedWithNoSteps(streamedActive) {
		t.Fatalf("isTaskSubmittedWithNoSteps(active tool step) = true, want false")
	}

	// Missing bridge-platform durable consumer under ### Problems must be detected as offline.
	missingConsumerStatus := mcp.FormatBusStatusMarkdown(mcp.BusStatus{
		Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
		URL:        "nats://nats:4222",
		User:       "console",
		Connected:  true,
		Problems:   []string{"consumer TASKS/bridge-platform: nats: consumer not found"},
	})
	if !platformAppearsOffline(missingConsumerStatus, nil) {
		t.Fatalf("platformAppearsOffline(missing bridge-platform durable) = false, want true")
	}

	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req struct {
			ID     json.RawMessage `json:"id"`
			Params struct {
				Name string `json:"name"`
			} `json:"params"`
		}
		_ = json.Unmarshal(body, &req)
		var text string
		switch req.Params.Name {
		case ToolSendMessage, ToolTaskControl:
			text = streamedWaiting
		case ToolConnectionStatus:
			text = missingConsumerStatus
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
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "kubeagents-system", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	res1 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"check cluster"}`))
	if res1.IsError {
		t.Fatalf("send_message error: %+v", res1)
	}
	time.Sleep(25 * time.Millisecond)

	res2 := srv.CallTool(context.Background(), ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"platform/task-stream-1"}`))
	if res2.IsError {
		t.Fatalf("task_control get error: %+v", res2)
	}
	if !strings.Contains(res2.Content[0].Text, "Platform health warning") {
		t.Fatalf("expected platform health warning on real STREAMING_STEP_CONTINUE + missing consumer, got:\n%s", res2.Content[0].Text)
	}
}

func TestHealthyWorkingQuietPollNotClassifiedAsSubmitted(t *testing.T) {
	origThreshold := stalledSubmittedThreshold
	stalledSubmittedThreshold = 15 * time.Millisecond
	t.Cleanup(func() { stalledSubmittedThreshold = origThreshold })

	priorStep := mcp.StepDetail{
		StepKey: "step-1",
		Agent:   "platform",
		Thought: "Checking cluster nodes",
		Activities: []mcp.ActivityItem{{
			Tool:  "bash",
			Title: "kubectl get nodes",
		}},
	}
	_, _, stepOne := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-working-1"},
			Task: &lib.Task{State: lib.StateWorking},
		},
		StepDetails:       []mcp.StepDetail{priorStep},
		NewStepDetails:    []mcp.StepDetail{priorStep},
		PrevReportedSteps: 0,
		LastReportedSteps: 1,
		Elapsed:           5 * time.Second,
		StillRunning:      true,
	})
	_, _, workingQuietPollWithTitle := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-working-1"},
			Task: &lib.Task{State: lib.StateWorking},
		},
		StepDetails:       []mcp.StepDetail{priorStep},
		NewStepDetails:    []mcp.StepDetail{},
		PrevReportedSteps: 1,
		LastReportedSteps: 1,
		Elapsed:           45 * time.Second,
		StillRunning:      true,
		WaitStepTitle:     "Checking cluster nodes (elapsed 45s)",
	})
	if isTaskSubmittedWithNoSteps(workingQuietPollWithTitle) {
		t.Fatalf("isTaskSubmittedWithNoSteps(working quiet poll with WaitStepTitle) = true, want false:\n%s", workingQuietPollWithTitle)
	}
	_, _, workingQuietPollFallbackTitle := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-working-1"},
			Task: &lib.Task{State: lib.StateWorking},
		},
		StepDetails:       []mcp.StepDetail{priorStep},
		NewStepDetails:    []mcp.StepDetail{},
		PrevReportedSteps: 1,
		LastReportedSteps: 1,
		Elapsed:           45 * time.Second,
		StillRunning:      true,
	})
	if isTaskSubmittedWithNoSteps(workingQuietPollFallbackTitle) {
		t.Fatalf("isTaskSubmittedWithNoSteps(working quiet poll) = true, want false:\n%s", workingQuietPollFallbackTitle)
	}
	_, _, workingProgress := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-working-1"},
			Task: &lib.Task{
				State: lib.StateWorking,
				Artifacts: []lib.Artifact{{
					Name:  lib.ArtifactProgress,
					Parts: []lib.Part{{Kind: "text", Text: "Scanning pods across namespaces"}},
				}},
			},
		},
		Elapsed:      45 * time.Second,
		StillRunning: true,
	})
	if isTaskSubmittedWithNoSteps(workingProgress) {
		t.Fatalf("isTaskSubmittedWithNoSteps(working progress response) = true, want false:\n%s", workingProgress)
	}

	var statusProbes atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req struct {
			ID     json.RawMessage `json:"id"`
			Params struct {
				Name string `json:"name"`
			} `json:"params"`
		}
		_ = json.Unmarshal(body, &req)
		var text string
		switch req.Params.Name {
		case ToolSendMessage:
			text = stepOne
		case ToolTaskControl:
			text = workingQuietPollWithTitle
		case ToolConnectionStatus:
			statusProbes.Add(1)
			text = mcp.FormatBusStatusMarkdown(mcp.BusStatus{
				Connected: true,
				Consumers: []mcp.ConsumerHealth{{Stream: "TASKS", Name: "bridge-platform", Bound: false}},
			})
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
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "kubeagents-system", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	res1 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"check nodes"}`))
	if res1.IsError {
		t.Fatalf("send_message error: %+v", res1)
	}
	time.Sleep(25 * time.Millisecond)

	res2 := srv.CallTool(context.Background(), ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"platform/task-working-1"}`))
	if res2.IsError {
		t.Fatalf("task_control get error: %+v", res2)
	}
	if strings.Contains(res2.Content[0].Text, "Platform health warning") {
		t.Fatalf("healthy working quiet-poll must not emit Platform health warning:\n%s", res2.Content[0].Text)
	}
	if got := statusProbes.Load(); got != 0 {
		t.Fatalf("connection_status probes = %d, want 0 for healthy working task", got)
	}
}

func TestStalledProbeErrorDoesNotEmitFalseOfflineWarning(t *testing.T) {
	origThreshold := stalledSubmittedThreshold
	stalledSubmittedThreshold = 15 * time.Millisecond
	t.Cleanup(func() { stalledSubmittedThreshold = origThreshold })

	if platformAppearsOffline("", context.DeadlineExceeded) {
		t.Fatal("platformAppearsOffline with statusErr != nil = true, want false")
	}
	if platformAppearsOffline("disconnected", errors.New("probe failed")) {
		t.Fatal("platformAppearsOffline with non-nil error = true, want false")
	}

	_, _, streamedWaiting := mcp.FormatTurnCustomToolEnvelope(mcp.TurnStepOutcome{
		Outcome: mcp.TurnOutcome{
			Root: mcp.TaskRef{Addressee: "platform", TaskID: "task-probe-err-1"},
		},
		Elapsed:       15 * time.Second,
		StillRunning:  true,
		WaitStepTitle: "Waiting for @platform response (elapsed 15s)",
	})

	var statusProbes atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var req struct {
			ID     json.RawMessage `json:"id"`
			Params struct {
				Name string `json:"name"`
			} `json:"params"`
		}
		_ = json.Unmarshal(body, &req)
		w.Header().Set("Content-Type", contentTypeNDJSON)
		switch req.Params.Name {
		case ToolSendMessage, ToolTaskControl:
			_, _ = fmt.Fprintf(w, "%s\n", marshalRPCResult(req.ID, CallToolResult{
				Content: []TextContent{{Type: contentTypeText, Text: streamedWaiting}},
			}))
		case ToolConnectionStatus:
			statusProbes.Add(1)
			http.Error(w, "transient upstream timeout", http.StatusGatewayTimeout)
		}
	}))
	t.Cleanup(gw.Close)

	store, err := NewConfigStore(filepath.Join(t.TempDir(), "mcp-config.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertDeployments([]DeploymentProfile{{
		Name: "c1", DirectMCPURL: gw.URL, Namespace: "kubeagents-system", PlatformAgentName: "platform", Ready: true,
	}}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewServer(ServerOptions{Store: store})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(srv.Close)

	res1 := srv.CallTool(context.Background(), ToolSendMessage, json.RawMessage(`{"message":"check cluster"}`))
	if res1.IsError {
		t.Fatalf("send_message error: %+v", res1)
	}
	time.Sleep(25 * time.Millisecond)

	res2 := srv.CallTool(context.Background(), ToolTaskControl, json.RawMessage(`{"action":"get","task_id":"platform/task-probe-err-1"}`))
	if res2.IsError {
		t.Fatalf("task_control get error: %+v", res2)
	}
	if statusProbes.Load() == 0 {
		t.Fatal("expected connection_status probe to be attempted after threshold")
	}
	if strings.Contains(res2.Content[0].Text, "Platform health warning") {
		t.Fatalf("transient probe error must not emit false Platform health warning:\n%s", res2.Content[0].Text)
	}
}

func TestPlatformAppearsOfflinePositiveSignals(t *testing.T) {
	tests := []struct {
		name      string
		status    mcp.BusStatus
		statusErr error
		want      bool
	}{
		{
			name: "unbound bridge-platform consumer",
			status: mcp.BusStatus{
				Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
				URL:        "nats://nats:4222",
				User:       "console",
				Connected:  true,
				Consumers:  []mcp.ConsumerHealth{{Stream: "TASKS", Name: "bridge-platform", NumPending: 2, Bound: false}},
			},
			want: true,
		},
		{
			name: "missing bridge-platform consumer problem",
			status: mcp.BusStatus{
				Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
				URL:        "nats://nats:4222",
				User:       "console",
				Connected:  true,
				Problems:   []string{"consumer TASKS/bridge-platform: nats: consumer not found"},
			},
			want: true,
		},
		{
			name: "disconnected bus",
			status: mcp.BusStatus{
				Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
				URL:        "nats://nats:4222",
				User:       "console",
				Connected:  false,
			},
			want: true,
		},
		{
			name: "healthy bound bridge-platform consumer",
			status: mcp.BusStatus{
				Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
				URL:        "nats://nats:4222",
				User:       "console",
				Connected:  true,
				Consumers:  []mcp.ConsumerHealth{{Stream: "TASKS", Name: "bridge-platform", Bound: true}},
			},
			want: false,
		},
		{
			name: "unrelated consumer unbound while bridge-platform bound",
			status: mcp.BusStatus{
				Deployment: mcp.Deployment{Namespace: "kubeagents-system", Agent: "platform"},
				URL:        "nats://nats:4222",
				User:       "console",
				Connected:  true,
				Consumers: []mcp.ConsumerHealth{
					{Stream: "TASKS", Name: "bridge-helper", Bound: false},
					{Stream: "TASKS", Name: "bridge-platform", Bound: true},
				},
			},
			want: false,
		},
		{
			name: "transient status probe error",
			status: mcp.BusStatus{
				Connected: false,
			},
			statusErr: context.DeadlineExceeded,
			want:      false,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			statusText := mcp.FormatBusStatusMarkdown(tc.status)
			if got := platformAppearsOffline(statusText, tc.statusErr); got != tc.want {
				t.Fatalf("platformAppearsOffline(..., %v) = %v, want %v\nstatus:\n%s", tc.statusErr, got, tc.want, statusText)
			}
		})
	}
}
