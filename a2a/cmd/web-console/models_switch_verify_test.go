package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func peerModelInfoJSON(defaultModel string) []byte {
	payload := map[string]any{
		"data": []map[string]any{
			{
				"model_name":     "model-default",
				"litellm_params": map[string]any{"model": defaultModel},
				"model_info":     map[string]any{"supports_reasoning": true},
			},
			{
				"model_name":     "gemini-3.8-flash",
				"litellm_params": map[string]any{"model": "vertex_ai/gemini-3.8-flash"},
				"model_info":     map[string]any{"supports_reasoning": true},
			},
			{
				"model_name":     "gemma-4-26b",
				"litellm_params": map[string]any{"model": "hosted_vllm/gemma-4-26b"},
				"model_info":     map[string]any{"supports_reasoning": false},
			},
		},
	}
	b, _ := json.Marshal(payload)
	return b
}

func TestReadServedModelsAllPeersSplitBrain(t *testing.T) {
	var mu sync.RWMutex
	peerState := map[string]string{
		"10.0.0.1": "hosted_vllm/gemma-4-26b",
		"10.0.0.2": "vertex_ai/gemini-3.8-flash",
	}

	kube, _ := recordedAgent(t, map[string]string{
		activeModelAnnotation:  "gemini-3.8-flash",
		activeTargetAnnotation: "vertex_ai/gemini-3.8-flash",
	})
	s := newServer(config{
		LiteLLMURL:        "http://litellm.example",
		LiteLLMPeersHost:  "litellm-peers",
		PodNamespace:      "kubeagents-system",
		PlatformAgentName: "platform-agent",
	})
	s.kube = kube
	s.resolver = &fakeResolver{addrs: []string{"10.0.0.1", "10.0.0.2"}}
	// 1. Peer 1 old, peer 2 new -> split-brain 1/2 reconciling.
	// 2. Peer 1 fails/errors, peer 2 new -> 1/2 reconciling (unreachable peer must not shrink peersTotal).
	var peer1Err error
	s.fetchPeerModelInfo = func(_ context.Context, addr string) ([]byte, error) {
		mu.RLock()
		m := peerState[addr]
		err := peer1Err
		mu.RUnlock()
		if addr == "10.0.0.1" && err != nil {
			return nil, err
		}
		return peerModelInfoJSON(m), nil
	}

	// Split-brain: 1 old pod + 1 new pod must stay reconciling (never flicker to synced).
	resp := s.getModelsResponse(context.Background())
	if resp.SwitchStatus != switchStatusReconciling {
		t.Fatalf("split-brain switch_status = %q, want %q", resp.SwitchStatus, switchStatusReconciling)
	}
	if resp.PeersSynced != 1 || resp.PeersTotal != 2 {
		t.Fatalf("split-brain peers = %d/%d, want 1/2", resp.PeersSynced, resp.PeersTotal)
	}
	if resp.ModelInUse != "gemma-4-26b" {
		t.Fatalf("split-brain model_in_use = %q, want old model gemma-4-26b until all peers roll", resp.ModelInUse)
	}

	// Unreachable peer must still count toward peersTotal (1/2 reconciling, never 1/1 synced).
	mu.Lock()
	peer1Err = context.DeadlineExceeded
	mu.Unlock()
	respErr := s.getModelsResponse(context.Background())
	if respErr.SwitchStatus != switchStatusReconciling || respErr.PeersSynced != 1 || respErr.PeersTotal != 2 {
		t.Fatalf("unreachable peer = (%q, %d/%d), want (%q, 1/2)", respErr.SwitchStatus, respErr.PeersSynced, respErr.PeersTotal, switchStatusReconciling)
	}

	// Once peer 1 recovers and rolls to gemini-3.8-flash, 2/2 peers match -> synced.
	mu.Lock()
	peer1Err = nil
	peerState["10.0.0.1"] = "vertex_ai/gemini-3.8-flash"
	mu.Unlock()

	resp2 := s.getModelsResponse(context.Background())
	if resp2.SwitchStatus != switchStatusSynced {
		t.Fatalf("synced switch_status = %q, want %q", resp2.SwitchStatus, switchStatusSynced)
	}
	if resp2.PeersSynced != 2 || resp2.PeersTotal != 2 {
		t.Fatalf("synced peers = %d/%d, want 2/2", resp2.PeersSynced, resp2.PeersTotal)
	}
	if resp2.ModelInUse != "gemini-3.8-flash" {
		t.Fatalf("synced model_in_use = %q, want gemini-3.8-flash", resp2.ModelInUse)
	}
}

func TestVerifyModelDefaultPassAndFail(t *testing.T) {
	var failCompletions atomic.Bool
	var seenModels []string
	var mu sync.Mutex

	hermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer hermes.Close()

	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/health/readiness":
			w.WriteHeader(http.StatusOK)
		case "/model/info":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(peerModelInfoJSON("vertex_ai/gemini-3.8-flash"))
		case "/v1/chat/completions":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			if m, ok := body["model"].(string); ok {
				seenModels = append(seenModels, m)
			}
			mu.Unlock()
			if failCompletions.Load() {
				w.WriteHeader(http.StatusBadGateway)
				_, _ = w.Write([]byte(`{"error":{"message":"upstream GPU unreachable"}}`))
				return
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer gw.Close()

	s := newServer(config{
		HermesURL:  hermes.URL,
		LiteLLMURL: gw.URL,
	})

	// Pass case: verify hits model-default and populates /api/status.
	rec := httptest.NewRecorder()
	s.handleModelsVerify(rec, httptest.NewRequest(http.MethodPost, "/api/models/verify", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("verify status = %d: %s", rec.Code, rec.Body.String())
	}
	var mh modelHealthStatus
	if err := json.NewDecoder(rec.Body).Decode(&mh); err != nil {
		t.Fatalf("decode verify: %v", err)
	}
	if !mh.Verified || !mh.Healthy || mh.Model != "gemini-3.8-flash" {
		t.Fatalf("unexpected verify pass result: %+v", mh)
	}

	mu.Lock()
	if len(seenModels) != 1 || seenModels[0] != "model-default" {
		t.Fatalf("verify probed models %v, want [model-default]", seenModels)
	}
	mu.Unlock()

	stRec := httptest.NewRecorder()
	s.handleStatus(stRec, httptest.NewRequest(http.MethodGet, "/api/status", nil))
	var st statusResponse
	if err := json.NewDecoder(stRec.Body).Decode(&st); err != nil {
		t.Fatalf("decode status: %v", err)
	}
	if !st.Agent.Healthy || st.Gateway == nil || !st.Gateway.Healthy || st.Model == nil || !st.Model.Healthy || !st.Model.Verified {
		t.Fatalf("unexpected /api/status pass response: %+v", st)
	}

	// Failure case: model-default returns 502 -> model.healthy becomes false with error detail.
	failCompletions.Store(true)
	rec2 := httptest.NewRecorder()
	s.handleModelsVerify(rec2, httptest.NewRequest(http.MethodPost, "/api/models/verify", nil))
	var mh2 modelHealthStatus
	_ = json.NewDecoder(rec2.Body).Decode(&mh2)
	if !mh2.Verified || mh2.Healthy || !strings.Contains(mh2.Detail, "upstream GPU unreachable") {
		t.Fatalf("unexpected verify failure result: %+v", mh2)
	}
}

func TestModelsPostReturnsReconcilingAndResetsModelHealth(t *testing.T) {
	gw := servedGateway(t, "gemma-4-26b", "gemini-3.8-flash")
	kube, _ := recordedAgent(t, map[string]string{
		activeModelAnnotation:  "gemma-4-26b",
		activeTargetAnnotation: "hosted_vllm/gemma-4-26b",
	})
	s := modelsServer(gw.URL, kube)
	s.modelHealth.mu.Lock()
	s.modelHealth.value = modelHealthStatus{Model: "gemma-4-26b", Healthy: true, Verified: true}
	s.modelHealth.mu.Unlock()

	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/api/models", strings.NewReader(`{"model":"gemini-3.8-flash","provider":"vertex_ai","model_target":"vertex_ai/gemini-3.8-flash"}`))
	s.handleModelsPost(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/models status = %d: %s", rec.Code, rec.Body.String())
	}
	var resp ModelsResponse
	if err := json.NewDecoder(rec.Body).Decode(&resp); err != nil {
		t.Fatalf("decode POST response: %v", err)
	}
	if !resp.LiveSwitchSupported {
		t.Errorf("POST response missing live_switch_supported=true")
	}
	if resp.SwitchStatus != switchStatusReconciling {
		t.Errorf("POST response switch_status = %q, want %q", resp.SwitchStatus, switchStatusReconciling)
	}
	if resp.ModelHealth == nil || resp.ModelHealth.Verified || !resp.ModelHealth.Checking {
		t.Errorf("POST should reset model health to checking=true, verified=false; got %+v", resp.ModelHealth)
	}
}

func TestParseServedModelsRecognizesGemma4Reasoning(t *testing.T) {
	served, err := parseServedModels(peerModelInfoJSON("hosted_vllm/gemma-4-26b"))
	if err != nil {
		t.Fatalf("parseServedModels: %v", err)
	}
	var found bool
	for _, opt := range served.options {
		if opt.ID == "gemma-4-26b" {
			found = true
			if !opt.SupportsReasoning {
				t.Errorf("expected gemma-4-26b SupportsReasoning=true")
			}
			if opt.ReasoningLevel != defaultGemma4ReasoningLevel {
				t.Errorf("expected gemma-4-26b ReasoningLevel=%q, got %q", defaultGemma4ReasoningLevel, opt.ReasoningLevel)
			}
		}
	}
	if !found {
		t.Fatalf("gemma-4-26b not found in parsed options: %+v", served.options)
	}
}

func TestObservedReasoningSyncGeminiAndGemma4(t *testing.T) {
	makeInfo := func(model string, params map[string]any) []byte {
		p := map[string]any{"model": model}
		for k, v := range params {
			p[k] = v
		}
		b, _ := json.Marshal(map[string]any{
			"data": []map[string]any{
				{"model_name": "model-default", "litellm_params": p, "model_info": map[string]any{"supports_reasoning": true}},
			},
		})
		return b
	}

	cases := []struct {
		name       string
		model      string
		target     string
		desired    string
		peerParams map[string]any
		wantStatus string
	}{
		{"gemini low synced", "gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "low", map[string]any{"reasoning_effort": "low"}, switchStatusSynced},
		{"gemini low still dynamic reconciling", "gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "low", map[string]any{"thinking": map[string]any{"type": "enabled"}}, switchStatusReconciling},
		{"gemini off synced when omitted", "gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "off", nil, switchStatusSynced},
		{"gemini off still thinking reconciling", "gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "off", map[string]any{"thinking": map[string]any{"type": "enabled"}}, switchStatusReconciling},
		{"gemini dynamic synced", "gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "dynamic", map[string]any{"thinking": map[string]any{"type": "enabled"}}, switchStatusSynced},
		{"gemma4 off matches none", "gemma-4-26b", "hosted_vllm/gemma-4-26b", "off", map[string]any{"reasoning_effort": "none"}, switchStatusSynced},
		{"gemma4 dynamic matches medium", "gemma-4-26b", "hosted_vllm/gemma-4-26b", "dynamic", map[string]any{"reasoning_effort": "medium"}, switchStatusSynced},
		{"gemma4 high still medium reconciling", "gemma-4-26b", "hosted_vllm/gemma-4-26b", "high", map[string]any{"reasoning_effort": "medium"}, switchStatusReconciling},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			kube, _ := recordedAgent(t, map[string]string{
				activeModelAnnotation:    tc.model,
				activeTargetAnnotation:   tc.target,
				reasoningLevelAnnotation: tc.desired,
			})
			s := newServer(config{
				LiteLLMURL:        "http://litellm.example",
				LiteLLMPeersHost:  "litellm-peers",
				PodNamespace:      "kubeagents-system",
				PlatformAgentName: "platform-agent",
			})
			s.kube = kube
			s.resolver = &fakeResolver{addrs: []string{"10.0.0.1"}}
			s.fetchPeerModelInfo = func(_ context.Context, _ string) ([]byte, error) {
				return makeInfo(tc.target, tc.peerParams), nil
			}
			got := s.getModelsResponse(context.Background())
			if got.SwitchStatus != tc.wantStatus {
				t.Fatalf("switch_status = %q (peers %d/%d), want %q", got.SwitchStatus, got.PeersSynced, got.PeersTotal, tc.wantStatus)
			}
		})
	}
}

func TestStaleRecordedAnnotationDroppedDoesNotStickReconciling(t *testing.T) {
	kube, _ := recordedAgent(t, map[string]string{
		activeModelAnnotation:  "removed-old-model",
		activeTargetAnnotation: "vertex_ai/removed-old-model",
	})
	s := newServer(config{
		LiteLLMURL:        "http://litellm.example",
		LiteLLMPeersHost:  "litellm-peers",
		PodNamespace:      "kubeagents-system",
		PlatformAgentName: "platform-agent",
	})
	s.kube = kube
	s.resolver = &fakeResolver{addrs: []string{"10.0.0.1", "10.0.0.2"}}
	s.fetchPeerModelInfo = func(_ context.Context, _ string) ([]byte, error) {
		return peerModelInfoJSON("vertex_ai/gemini-3.8-flash"), nil
	}

	resp := s.getModelsResponse(context.Background())
	if resp.ActiveModel != "gemini-3.8-flash" {
		t.Fatalf("active_model = %q, want fallback gemini-3.8-flash", resp.ActiveModel)
	}
	if resp.SwitchStatus != switchStatusSynced || resp.PeersSynced != 2 || resp.PeersTotal != 2 {
		t.Fatalf("stale annotation fallback = (%q, %d/%d), want (%q, 2/2)", resp.SwitchStatus, resp.PeersSynced, resp.PeersTotal, switchStatusSynced)
	}
}

func TestVerifyModelDefaultCancelDoesNotPoisonAndRespectsGeneration(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/model/info":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(peerModelInfoJSON("vertex_ai/gemini-3.8-flash"))
		case "/v1/chat/completions":
			select {
			case <-started:
			default:
				close(started)
			}
			select {
			case <-release:
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
			case <-r.Context().Done():
				return
			}
		}
	}))
	defer gw.Close()

	s := newServer(config{LiteLLMURL: gw.URL})

	// 1. Caller cancels mid-verify: shared cache must NOT be marked Verified=true, Healthy=false.
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan modelHealthStatus, 1)
	go func() {
		done <- s.verifyModelDefault(ctx, true)
	}()
	<-started
	cancel()
	<-done
	if cur := s.currentModelHealth(); cur.Verified || cur.Checking {
		t.Fatalf("canceled verify poisoned cache: %+v", cur)
	}

	// 2. Generation isolation: switch starts while verify is in flight -> old verify cannot overwrite it.
	started = make(chan struct{})
	done2 := make(chan modelHealthStatus, 1)
	go func() {
		done2 <- s.verifyModelDefault(context.Background(), true)
	}()
	<-started
	s.markModelSwitchStarted("gemma-4-26b")
	close(release)
	<-done2
	cur := s.currentModelHealth()
	if cur.Model != "gemma-4-26b" || !cur.Checking || cur.Verified {
		t.Fatalf("stale verify overwrote newer switch generation: %+v", cur)
	}
}

func TestModelsPostManualInstallDoesNotStickChecking(t *testing.T) {
	gw := servedGateway(t, "gemma-4-26b", "gemini-3.8-flash")
	s := modelsServer(gw.URL, nil)
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/api/models", strings.NewReader(`{"model":"gemini-3.8-flash","provider":"vertex_ai","model_target":"vertex_ai/gemini-3.8-flash"}`))
	s.handleModelsPost(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/models status = %d: %s", rec.Code, rec.Body.String())
	}
	var resp ModelsResponse
	if err := json.NewDecoder(rec.Body).Decode(&resp); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if resp.ModelHealth != nil && resp.ModelHealth.Checking {
		t.Fatalf("manual (kube=nil) install should not stick model_health.checking=true: %+v", resp.ModelHealth)
	}
}

func TestPageModelDropdownSingleSelectedAndNoCheckmarks(t *testing.T) {
	script := `
const els = {};
function makeEl(id) {
  return {
    id, value: "", textContent: "", innerText: "", title: "", className: "",
    hidden: false, disabled: false, children: [], options: [],
    classList: { toggle() {} },
    set innerHTML(v) { if (v === "") this.children = []; },
    appendChild(c) { this.children.push(c); },
  };
}
const document = {
  createElement(tag) {
    return {
      tag, label: "", value: "", textContent: "", title: "", selected: false,
      children: [],
      appendChild(c) { this.children.push(c); },
    };
  },
};
const $ = (id) => (els[id] ||= makeEl(id));
function setText(id, text, title) { const e = $(id); e.innerText = text; e.title = title || ""; return e; }
let lastStatusData = { agent: { healthy: true, detail: "ok" }, gateway: { healthy: true, detail: "ok" } };
let statusFetchError = "";
let modelVerifyInFlight = false;
let startupVerifyAttempted = true;
` + pageJS(t,
		"renderAgentModelBadge",
		"MODEL_ROLLOUT_POLL_MS",
		"MODEL_ROLLOUT_MAX_POLLS",
		"MODEL_ROLLOUT_LOCK_MAX_MS",
		"MODEL_SYNCED_BANNER_MS",
		"lastModels",
		"modelsReqSeq",
		"previousModelBeforeSwitch",
		"awaitingPostSwitchVerify",
		"modelRolloutLockUntil",
		"modelRolloutLockTimedOutFor",
		"modelSwitchInFlight",
		"rolloutKey",
		"findSelectedModelOption",
		"capturePreviousModelBeforeSwitch",
		"isModelSwitchLocked",
		"syncModelSelectLocks",
		"syncModelTile",
		"renderModelDropdown",
		"dismissedModelNote",
		"pickedModel",
		"failedModelNote",
		"modelRolloutPollTimer",
		"modelRolloutPollCount",
		"modelSyncedDismissTimer",
		"stopModelRolloutPoll",
		"scheduleSyncedNoteDismiss",
		"scheduleModelRolloutPoll",
		"showModelNote",
		"showPostSwitchVerifyFailedNote",
		"renderPreferredModelNote",
	) + `
const data = {
  active_model: "gemini-3.8-flash",
  active_provider: "vertex_ai",
  // Deliberately mismatched target to prove opt.selected never fires twice.
  active_target: "hosted_vllm/gemma-4-26b",
  model_in_use: "gemini-3.8-flash",
  live_switch_supported: true,
  switch_status: "synced",
  peers_synced: 2,
  peers_total: 2,
  model_health: { model: "gemini-3.8-flash", healthy: true, verified: true, latency_ms: 1200, detail: "ok" },
  reasoning_level: "dynamic",
  models: [
    { id: "gemini-3.8-flash", name: "gemini-3.8-flash", provider: "vertex_ai", model_target: "vertex_ai/gemini-3.8-flash", supports_reasoning: true, reasoning_level: "dynamic", verified: true },
    { id: "gemini-3.8-pro", name: "gemini-3.8-pro", provider: "vertex_ai", model_target: "vertex_ai/gemini-3.8-pro", supports_reasoning: true, reasoning_level: "dynamic", verified: true },
    { id: "gemma-4-26b", name: "gemma-4-26b", provider: "hosted_vllm", model_target: "hosted_vllm/gemma-4-26b", supports_reasoning: true, reasoning_level: "medium", verified: true },
  ],
};
lastModels = data;
renderModelDropdown(data);
const allOpts = $("header-model-select").children.flatMap((g) => g.children);
const selected = allOpts.filter((o) => o.selected).map((o) => o.value);
const hasCheckmark = allOpts.some((o) => o.textContent.includes("\u2713"));

// Test badge transitions + lock during rollout + unlock on rollout timeout
const badgeReady = [$("agent-status-text").innerText, $("agent-badge").className];
lastModels = { ...data, switch_status: "reconciling", peers_synced: 1, peers_total: 2, model_in_use: "gemma-4-26b" };
modelRolloutLockUntil = Date.now() + 60000;
renderAgentModelBadge();
const badgeReconciling = [$("agent-status-text").innerText, $("agent-badge").className, isModelSwitchLocked()];
capturePreviousModelBeforeSwitch("gemini-3.8-pro");
const prevCaptured = previousModelBeforeSwitch;
stopModelRolloutPoll();
const unlockedAfterTimeout = !isModelSwitchLocked();
lastModels = { ...data, switch_status: "synced", model_health: { model: "gemini-3.8-flash", healthy: false, verified: true, detail: "HTTP 502" } };
renderAgentModelBadge();
const badgeFailed = [$("agent-status-text").innerText, $("agent-badge").className];

console.log(JSON.stringify({ selected, hasCheckmark, badgeReady, badgeReconciling, unlockedAfterTimeout, prevCaptured, badgeFailed }));
`
	got := runPageJS(t, script)
	want := `{"selected":["gemini-3.8-flash"],"hasCheckmark":false,"badgeReady":["Agent & model ready","badge badge-green"],"badgeReconciling":["Switching model (1/2)…","badge badge-amber",true],"unlockedAfterTimeout":true,"prevCaptured":{"id":"gemma-4-26b","provider":"hosted_vllm","target":"hosted_vllm/gemma-4-26b"},"badgeFailed":["Model check failed","badge badge-red"]}`
	if got != want {
		t.Errorf("page model state machine =\n  %s\nwant:\n  %s", got, want)
	}
}
