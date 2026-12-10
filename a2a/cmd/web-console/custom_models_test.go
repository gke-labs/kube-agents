package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestValidateEndpointURL_SSRFProtection(t *testing.T) {
	blocked := []string{
		"",
		"ftp://10.0.0.1/v1",
		"file:///etc/passwd",
		"http://127.0.0.1:8000/v1",
		"http://[::1]:8000/v1",
		"http://localhost:8000/v1",
		"http://localhost.:8000/v1",
		"http://sub.localhost:8000/v1",
		"http://169.254.169.254/computeMetadata/v1",
		"http://[fd20:ce::254]/computeMetadata/v1",
		"http://metadata.google.internal/computeMetadata/v1",
		"http://metadata.google.internal./computeMetadata/v1",
		"http://[::1%25lo]:8000/v1",
		"http://2852039166/v1",
		"http://127.1:8000/v1",
		"http://user:pass@10.0.0.5:8000/v1",
		"http://0.0.0.0:8000/v1",
		"http://10.0.0.5:8000/v1?foo=bar",
		"http://10.0.0.5:8000/v1#frag",
		"http://kube-dns.kube-system.svc.cluster.local:53/v1",
		"http://kube-dns.kube-system:53/v1",
		"http://pod-0.headless.kube-system.svc.cluster.local:8080/v1",
		"http://10-0-0-5.kube-system.pod.cluster.local:8080/v1",
		"http://internal.gke-system.svc/v1",
		"http://istiod.istio-system.svc.cluster.local:15014/v1",
	}
	for _, raw := range blocked {
		if _, _, err := validateEndpointURL(raw); err == nil {
			t.Errorf("validateEndpointURL(%q) succeeded, want error", raw)
		}
	}

	allowed := []string{
		"http://10.128.0.10:8000/v1",
		"http://192.168.1.50:11434/v1/",
		"https://vllm.ml-serving.svc.cluster.local:8443/v1",
		"https://inference.corp.example.com/v1",
		"HTTPS://inference.corp.example.com/v1",
	}
	for _, raw := range allowed {
		if _, norm, err := validateEndpointURL(raw); err != nil || norm == "" {
			t.Errorf("validateEndpointURL(%q) = (%q, %v), want allowed", raw, norm, err)
		}
	}
}

func TestIsCustomOpenAIEndpointAndParseServedModels(t *testing.T) {
	body := []byte(`{
		"data": [
			{
				"model_name": "model-default",
				"litellm_params": {"model": "vertex_ai/gemini-3.8-flash"},
				"model_info": {"litellm_provider": "vertex_ai"}
			},
			{
				"model_name": "gpt-5.4",
				"litellm_params": {"model": "openai/gpt-5.4", "api_base": "https://api.openai.com/v1"},
				"model_info": {"litellm_provider": "openai"}
			},
			{
				"model_name": "on-prem-gemma",
				"litellm_params": {"model": "openai/gemma-4-26b", "api_base": "http://10.10.0.5:8000/v1"},
				"model_info": {"litellm_provider": "openai"}
			},
			{
				"model_name": "vllm-qwen",
				"litellm_params": {"model": "hosted_vllm/qwen3-32b", "api_base": "http://vllm.ml.svc.cluster.local:8000/v1"},
				"model_info": {"litellm_provider": "hosted_vllm"}
			}
		]
	}`)
	served, err := parseServedModels(body)
	if err != nil {
		t.Fatalf("parseServedModels() error = %v", err)
	}
	byID := map[string]ModelOption{}
	for _, opt := range served.options {
		byID[opt.ID] = opt
	}
	if byID["gemini-3.8-flash"].IsCustomEndpoint {
		t.Error("vertex_ai/gemini-3.8-flash should not be marked IsCustomEndpoint")
	}
	if byID["gpt-5.4"].IsCustomEndpoint {
		t.Error("official api.openai.com gpt-5.4 should not be marked IsCustomEndpoint")
	}
	if !byID["gemma-4-26b"].IsCustomEndpoint {
		t.Error("openai/gemma-4-26b with non-OpenAI api_base must be marked IsCustomEndpoint")
	}
	if byID["gemma-4-26b"].APIBase != "http://10.10.0.5:8000/v1" {
		t.Errorf("gemma-4-26b api_base = %q", byID["gemma-4-26b"].APIBase)
	}
	if !byID["qwen3-32b"].IsCustomEndpoint {
		t.Error("hosted_vllm/qwen3-32b must be marked IsCustomEndpoint")
	}
}

func TestHandleModelsDiscover(t *testing.T) {
	// Mock an OpenAI-compatible vLLM server reached via a custom transport so
	// we can test against an allowed private-IP URL without hitting the network.
	var gotAuth string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		switch r.URL.Path {
		case "/v1/models":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"gemma-4-26b"},{"id":"qwen3-32b"}]}`))
		case "/auth/models":
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":"invalid token"}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()

	s := newServer(config{})
	s.customEndpointClient = &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			clone := req.Clone(req.Context())
			clone.URL.Scheme = "http"
			clone.URL.Host = strings.TrimPrefix(upstream.URL, "http://")
			return http.DefaultTransport.RoundTrip(clone)
		}),
	}
	h := s.routes()

	// 1. Successful discovery with Bearer token.
	body := `{"api_base":"http://10.20.0.5:8000/v1","api_key":"tok-test-value"}`
	req := httptest.NewRequest(http.MethodPost, "/api/models/discover", strings.NewReader(body))
	req.Host = "localhost:8080"
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(consoleHeader, consoleHeaderValue)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	if gotAuth != "Bearer tok-test-value" {
		t.Errorf("upstream Authorization = %q, want Bearer tok-test-value", gotAuth)
	}
	var disc CustomModelDiscoverResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &disc); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if !disc.OK || len(disc.Models) != 2 || disc.Models[0] != "gemma-4-26b" {
		t.Errorf("unexpected discover response: %+v", disc)
	}

	// 2. 401 returns clear auth hint and must NOT echo upstream body.
	req401 := httptest.NewRequest(http.MethodPost, "/api/models/discover", strings.NewReader(`{"api_base":"http://10.20.0.5:8000/auth"}`))
	req401.Host = "localhost:8080"
	req401.Header.Set("Content-Type", "application/json")
	req401.Header.Set(consoleHeader, consoleHeaderValue)
	rec401 := httptest.NewRecorder()
	h.ServeHTTP(rec401, req401)
	var disc401 CustomModelDiscoverResponse
	_ = json.Unmarshal(rec401.Body.Bytes(), &disc401)
	if disc401.OK || !strings.Contains(disc401.Hint, "401/403") {
		t.Errorf("expected 401/403 auth hint, got: %+v", disc401)
	}
	if strings.Contains(rec401.Body.String(), "invalid token") {
		t.Errorf("discover error echoed upstream body: %s", rec401.Body.String())
	}

	// 3. SSRF address rejected with HTTP 400.
	reqSSRF := httptest.NewRequest(http.MethodPost, "/api/models/discover", strings.NewReader(`{"api_base":"http://169.254.169.254/v1"}`))
	reqSSRF.Host = "localhost:8080"
	reqSSRF.Header.Set("Content-Type", "application/json")
	reqSSRF.Header.Set(consoleHeader, consoleHeaderValue)
	recSSRF := httptest.NewRecorder()
	h.ServeHTTP(recSSRF, reqSSRF)
	if recSSRF.Code != http.StatusBadRequest {
		t.Errorf("SSRF status = %d, want 400", recSSRF.Code)
	}
}

func TestHandleModelsCustom_RegisterStoresKeyInSecretAndNeverEchoes(t *testing.T) {
	// Mock vLLM endpoint.
	vllm := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"pong"}}]}`))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer vllm.Close()

	// Mock LiteLLM serving initial Vertex AI model.
	litellm := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/model/info" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"model_name":"model-default","litellm_params":{"model":"vertex_ai/gemini-3.8-flash"},"model_info":{"litellm_provider":"vertex_ai"}}]}`))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer litellm.Close()

	// Mock Kubernetes API server recording Secret and PlatformAgent patches.
	var secretPatchBody string
	var paPatchBody string
	paAnnotations := map[string]string{}
	k8sAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPatch && r.URL.Path == "/api/v1/namespaces/kube-agents/secrets/"+customModelKeysSecretName:
			b, _ := io.ReadAll(r.Body)
			secretPatchBody = string(b)
			_, _ = w.Write([]byte(`{}`))
		case r.Method == http.MethodGet && r.URL.Path == "/apis/kubeagents.x-k8s.io/v1alpha1/namespaces/kube-agents/platformagents/platform-agent":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"metadata": map[string]any{"annotations": paAnnotations},
			})
		case r.Method == http.MethodPatch && r.URL.Path == "/apis/kubeagents.x-k8s.io/v1alpha1/namespaces/kube-agents/platformagents/platform-agent":
			b, _ := io.ReadAll(r.Body)
			paPatchBody = string(b)
			var p struct {
				Metadata struct {
					Annotations map[string]string `json:"annotations"`
				} `json:"metadata"`
			}
			_ = json.Unmarshal(b, &p)
			for k, v := range p.Metadata.Annotations {
				paAnnotations[k] = v
			}
			_, _ = w.Write([]byte(`{}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer k8sAPI.Close()

	s := newServer(config{
		PodNamespace:      "kube-agents",
		PlatformAgentName: "platform-agent",
		LiteLLMURL:        litellm.URL,
		ModelName:         "gemini-3.8-flash",
		ModelProvider:     "vertex_ai",
	})
	s.kube = &kubeClient{base: k8sAPI.URL, token: "sa-token", client: k8sAPI.Client()}
	s.customEndpointClient = &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			clone := req.Clone(req.Context())
			clone.URL.Scheme = "http"
			clone.URL.Host = strings.TrimPrefix(vllm.URL, "http://")
			return http.DefaultTransport.RoundTrip(clone)
		}),
	}
	h := s.routes()

	const sampleKey = "ep-test-credential-do-not-leak"
	reqPayload := map[string]any{
		"display_name":  "Gemma 4 26B On-Prem",
		"model_id":      "gemma-4-26b",
		"api_base":      "http://10.20.0.5:8000/v1",
		"api_key":       sampleKey,
		"switch_active": true,
	}
	b, _ := json.Marshal(reqPayload)
	req := httptest.NewRequest(http.MethodPost, "/api/models/custom", bytes.NewReader(b))
	req.Host = "localhost:8080"
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(consoleHeader, consoleHeaderValue)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	// Secret patch must carry the key under CUSTOM_MODEL_KEY_*.
	if !strings.Contains(secretPatchBody, sampleKey) || !strings.Contains(secretPatchBody, customModelEnvPrefix) {
		t.Errorf("Secret patch missing expected key/env: %s", secretPatchBody)
	}
	// PlatformAgent annotation and HTTP response must NEVER contain the raw API key.
	if strings.Contains(paPatchBody, sampleKey) {
		t.Fatal("raw API key leaked into PlatformAgent annotation patch")
	}
	if strings.Contains(rec.Body.String(), sampleKey) {
		t.Fatal("raw API key leaked into HTTP response")
	}
	var resp ModelsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if resp.ActiveModel != "gemma-4-26b" {
		t.Errorf("ActiveModel = %q, want gemma-4-26b", resp.ActiveModel)
	}
	if resp.SwitchStatus != switchStatusReconciling {
		t.Errorf("SwitchStatus = %q, want %q", resp.SwitchStatus, switchStatusReconciling)
	}
	if !resp.LiveSwitchSupported {
		t.Error("expected LiveSwitchSupported = true")
	}
	if len(resp.CustomModels) != 1 || !resp.CustomModels[0].HasAPIKey {
		t.Errorf("unexpected CustomModels: %+v", resp.CustomModels)
	}

	// Re-registering the same model_id on a new api_base with an empty api_key
	// must clear CredentialEnv so the old key is never sent to the new host.
	reRegBody := `{"model_id":"gemma-4-26b","api_base":"http://10.20.0.99:8000/v1","switch_active":true}`
	reqRe := httptest.NewRequest(http.MethodPost, "/api/models/custom", strings.NewReader(reRegBody))
	reqRe.Host = "localhost:8080"
	reqRe.Header.Set("Content-Type", "application/json")
	reqRe.Header.Set(consoleHeader, consoleHeaderValue)
	recRe := httptest.NewRecorder()
	h.ServeHTTP(recRe, reqRe)
	if recRe.Code != http.StatusOK {
		t.Fatalf("re-register status = %d, want 200: %s", recRe.Code, recRe.Body.String())
	}
	var respRe ModelsResponse
	_ = json.Unmarshal(recRe.Body.Bytes(), &respRe)
	if len(respRe.CustomModels) != 1 || respRe.CustomModels[0].HasAPIKey {
		t.Fatalf("expected HasAPIKey=false after re-registering without key, got %+v", respRe.CustomModels)
	}

	// Reserved model IDs must be rejected.
	reqRes := httptest.NewRequest(http.MethodPost, "/api/models/custom", strings.NewReader(`{"model_id":"model-default","api_base":"http://10.20.0.5:8000/v1"}`))
	reqRes.Host = "localhost:8080"
	reqRes.Header.Set("Content-Type", "application/json")
	reqRes.Header.Set(consoleHeader, consoleHeaderValue)
	recRes := httptest.NewRecorder()
	h.ServeHTTP(recRes, reqRes)
	if recRes.Code != http.StatusBadRequest {
		t.Fatalf("reserved model_id status = %d, want 400", recRes.Code)
	}
}

func TestHandleModelsCustom_FailsClosedOnMissingKubeOrGetError(t *testing.T) {
	vllm := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"pong"}}]}`))
	}))
	defer vllm.Close()

	rt := roundTripFunc(func(req *http.Request) (*http.Response, error) {
		clone := req.Clone(req.Context())
		clone.URL.Scheme = "http"
		clone.URL.Host = strings.TrimPrefix(vllm.URL, "http://")
		return http.DefaultTransport.RoundTrip(clone)
	})

	// 1. s.kube == nil must return 503 on non-dry-run save.
	sNoKube := newServer(config{})
	sNoKube.customEndpointClient = &http.Client{Transport: rt}
	body := `{"model_id":"gemma-4-26b","api_base":"http://10.20.0.5:8000/v1","switch_active":true}`
	req := httptest.NewRequest(http.MethodPost, "/api/models/custom", strings.NewReader(body))
	req.Host = "localhost:8080"
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(consoleHeader, consoleHeaderValue)
	rec := httptest.NewRecorder()
	sNoKube.routes().ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("missing kube status = %d, want 503", rec.Code)
	}

	// 2. Transient K8s GET failure must abort with 500 without patching Secret or PlatformAgent.
	patched := false
	k8sErr := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPatch {
			patched = true
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer k8sErr.Close()

	sErr := newServer(config{PodNamespace: "kube-agents", PlatformAgentName: "platform-agent"})
	sErr.kube = &kubeClient{base: k8sErr.URL, token: "sa-token", client: k8sErr.Client()}
	sErr.customEndpointClient = &http.Client{Transport: rt}
	req2 := httptest.NewRequest(http.MethodPost, "/api/models/custom", strings.NewReader(`{"model_id":"gemma-4-26b","api_base":"http://10.20.0.5:8000/v1","api_key":"k","switch_active":true}`))
	req2.Host = "localhost:8080"
	req2.Header.Set("Content-Type", "application/json")
	req2.Header.Set(consoleHeader, consoleHeaderValue)
	rec2 := httptest.NewRecorder()
	sErr.routes().ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusInternalServerError {
		t.Fatalf("K8s GET error status = %d, want 500", rec2.Code)
	}
	if patched {
		t.Fatal("must not patch Secret or PlatformAgent when existing custom models GET fails")
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}
