/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"
)

const (
	// customModelsAnnotation stores registered self-hosted / on-prem
	// OpenAI-compatible model metadata on the PlatformAgent CR. Plaintext
	// API keys are never stored here; only the env var name referencing
	// Secret/litellm-custom-model-keys.
	customModelsAnnotation = "kubeagents.x-k8s.io/custom-models"

	customModelKeysSecretName = "litellm-custom-model-keys"        // #nosec G101 -- Kubernetes Secret resource name, not a credential
	secretsAPIPath            = "/api/v1/namespaces/%s/secrets/%s" // #nosec G101 -- Kubernetes API path template, not a credential

	customModelEnvPrefix       = "CUSTOM_MODEL_KEY_"
	customModelDefaultSlug     = "MODEL"
	customModelSlugMaxLen      = 40
	customModelHashBytes       = 4
	customModelDisplayMaxLen   = 128
	maxCustomModels            = 20
	customModelDiscoverTimeout = 10 * time.Second
	customModelProbeTimeout    = 15 * time.Second
	customModelPersistTimeout  = 10 * time.Second
	customModelDialTimeout     = 5 * time.Second
	maxDiscoverResponseBytes   = 1 << 20
	customModelTestFailedCode  = "custom_model_test_failed"
	customModelDiscoverPath    = "/models"
	customModelCompletionsPath = "/chat/completions"
	customModelDescription     = "Self-hosted OpenAI-compatible endpoint"
	officialOpenAIHost         = "api.openai.com"
	vertexAIProviderName       = "vertex_ai"
	vertexAIHostMarker         = "aiplatform."
	providerOllama             = "ollama"
	providerVLLM               = "vllm"
	switchStatusSynced         = "synced"
	switchStatusReconciling    = "reconciling"
	switchStatusManual         = "manual"
	probePingRole              = "user"
	probePingContent           = "Reply with one word: ok"
	probePingMaxTokens         = 16
	hermesAgentModelAlias      = "hermes-agent"
	gkeIPv6MetadataIP          = "fd20:ce::254"
	ipv6ZoneDelimiter          = "%"
	minCustomTargetPort        = 1
	maxCustomTargetPort        = 65535
	clusterServiceLabel        = "svc"
	clusterPodLabel            = "pod"
	clusterShortHostLabels     = 2
)

var (
	blockedEndpointHosts = map[string]bool{
		"localhost":                true,
		"metadata.google.internal": true,
		"metadata.goog":            true,
		"metadata":                 true,
	}

	// blockedSystemServiceNamespaces mirrors the operator's NetworkPolicy
	// refusal so the console never probes Kubernetes/GKE control-plane services.
	blockedSystemServiceNamespaces = map[string]bool{
		"kube-system":        true,
		"kube-public":        true,
		"kube-node-lease":    true,
		"gke-system":         true,
		"gke-managed-system": true,
		"istio-system":       true,
	}

	gkeMetadataIPv6 = net.ParseIP(gkeIPv6MetadataIP)

	// validEndpointURLPattern enforces strict http(s) base URL syntax with no
	// whitespace, userinfo, query string, or fragment before outbound requests.
	validEndpointURLPattern = regexp.MustCompile(`(?i)^https?://[A-Za-z0-9._:\[\]-]+(?:/[A-Za-z0-9._~/%:@!$&'()*+,;=-]*)?$`)

	// nonDottedNumericHostPattern catches shorthand numeric IPv4 literals
	// (e.g. 2852039166, 127.1, 0x7f000001) that net.ParseIP returns nil for
	// but getaddrinfo still resolves to loopback or metadata IPs.
	nonDottedNumericHostPattern = regexp.MustCompile(`^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}$`)

	errBlockedEndpointAddress = errors.New("endpoint address is not permitted (loopback, link-local, metadata, system namespace, or multicast)")
	errRedirectNotAllowed     = errors.New("HTTP redirects are not allowed for custom model endpoints")
)

// CustomModelRecord is the JSON shape stored in the PlatformAgent's
// kubeagents.x-k8s.io/custom-models annotation. It never carries raw API keys.
type CustomModelRecord struct {
	ID            string `json:"id"`
	Name          string `json:"name,omitempty"`
	ModelTarget   string `json:"model_target"`
	APIBase       string `json:"api_base"`
	TargetPort    int    `json:"target_port,omitempty"`
	CredentialEnv string `json:"api_key_env,omitempty"`
	UpdatedAt     string `json:"updated_at,omitempty"`
}

// CustomModelSummary is the API response view of a registered custom model.
// It exposes only whether a credential is configured, never the key itself.
type CustomModelSummary struct {
	ID          string `json:"id"`
	Name        string `json:"name"`
	ModelTarget string `json:"model_target"`
	APIBase     string `json:"api_base"`
	TargetPort  int    `json:"target_port,omitempty"`
	HasAPIKey   bool   `json:"has_api_key"`
}

type CustomModelDiscoverRequest struct {
	APIBase string `json:"api_base"`
	APIKey  string `json:"api_key,omitempty"`
}

type CustomModelDiscoverResponse struct {
	OK      bool     `json:"ok"`
	APIBase string   `json:"api_base,omitempty"`
	Models  []string `json:"models,omitempty"`
	Detail  string   `json:"detail,omitempty"`
	Hint    string   `json:"hint,omitempty"`
}

type CustomModelRegisterRequest struct {
	DisplayName  string `json:"display_name,omitempty"`
	ModelID      string `json:"model_id"`
	APIBase      string `json:"api_base"`
	TargetPort   int    `json:"target_port,omitempty"`
	APIKey       string `json:"api_key,omitempty"`
	SwitchActive bool   `json:"switch_active"`
	DryRun       bool   `json:"dry_run,omitempty"`
}

// isBlockedEndpointIP rejects loopback, link-local (including cloud metadata
// 169.254.169.254), GKE IPv6 metadata (fd20:ce::254), multicast, and
// unspecified addresses while permitting private RFC1918/RFC4193 VPC and
// in-cluster pod/service IPs needed for on-prem and self-hosted models.
func isBlockedEndpointIP(ip net.IP) bool {
	if ip == nil {
		return true
	}
	if gkeMetadataIPv6 != nil && ip.Equal(gkeMetadataIPv6) {
		return true
	}
	return ip.IsLoopback() ||
		ip.IsLinkLocalUnicast() ||
		ip.IsLinkLocalMulticast() ||
		ip.IsMulticast() ||
		ip.IsUnspecified()
}

// isBlockedSystemServiceHost rejects Kubernetes Service and Pod DNS names
// targeting blocked system namespaces across 2-label short DNS
// (<svc>.<ns>), headless-service pod DNS (<pod>.<svc>.<ns>.svc...), and pod
// DNS (<ip>.<ns>.pod...).
func isBlockedSystemServiceHost(host string) bool {
	labels := strings.Split(strings.TrimSuffix(strings.ToLower(host), "."), ".")
	if len(labels) == clusterShortHostLabels && blockedSystemServiceNamespaces[labels[1]] {
		return true
	}
	for i := 1; i+1 < len(labels); i++ {
		if blockedSystemServiceNamespaces[labels[i]] && (labels[i+1] == clusterServiceLabel || labels[i+1] == clusterPodLabel) {
			return true
		}
	}
	return false
}

// validateEndpointURL checks that rawURL is a clean http(s) base URL with no
// embedded credentials, query/fragment, zoned IPv6, shorthand numeric IPv4,
// trailing-dot loopback/metadata hosts, system-namespace services, or blocked IPs.
func validateEndpointURL(rawURL string) (*url.URL, string, error) {
	trimmed := strings.TrimRight(strings.TrimSpace(rawURL), "/")
	if trimmed == "" {
		return nil, "", errors.New("endpoint base URL (api_base) is required")
	}
	u, err := url.Parse(trimmed)
	if err != nil {
		return nil, "", fmt.Errorf("invalid endpoint URL: %w", err)
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return nil, "", errors.New("endpoint URL must use http:// or https://")
	}
	if u.Host == "" || u.Hostname() == "" {
		return nil, "", errors.New("endpoint URL must include a host")
	}
	if u.User != nil {
		return nil, "", errors.New("endpoint URL must not include embedded credentials; use the API Key field instead")
	}
	if u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || strings.ContainsAny(trimmed, "?#") {
		return nil, "", errors.New("endpoint URL must not include a query string or fragment")
	}
	if !validEndpointURLPattern.MatchString(trimmed) {
		return nil, "", errors.New("endpoint URL contains unsupported characters")
	}
	rawHost := strings.ToLower(u.Hostname())
	if strings.Contains(rawHost, ipv6ZoneDelimiter) {
		return nil, "", errBlockedEndpointAddress
	}
	host := strings.TrimSuffix(rawHost, ".")
	if host == "" || blockedEndpointHosts[host] || strings.HasSuffix(host, ".localhost") || isBlockedSystemServiceHost(host) {
		return nil, "", errBlockedEndpointAddress
	}
	if ip := net.ParseIP(host); ip != nil {
		if isBlockedEndpointIP(ip) {
			return nil, "", errBlockedEndpointAddress
		}
		return u, trimmed, nil
	}
	if nonDottedNumericHostPattern.MatchString(host) {
		return nil, "", errBlockedEndpointAddress
	}
	return u, trimmed, nil
}

// newCustomEndpointHTTPClient returns an HTTP client whose dialer validates
// every resolved IP against isBlockedEndpointIP (preventing DNS rebinding
// SSRF) and refuses HTTP redirects.
func newCustomEndpointHTTPClient() *http.Client {
	dialer := &net.Dialer{Timeout: customModelDialTimeout}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
			if err != nil {
				return nil, err
			}
			if len(ips) == 0 {
				return nil, fmt.Errorf("no IP addresses found for host %q", host)
			}
			for _, ipAddr := range ips {
				if isBlockedEndpointIP(ipAddr.IP) {
					return nil, errBlockedEndpointAddress
				}
			}
			var lastErr error
			for _, ipAddr := range ips {
				conn, dialErr := dialer.DialContext(ctx, network, net.JoinHostPort(ipAddr.IP.String(), port))
				if dialErr == nil {
					return conn, nil
				}
				lastErr = dialErr
			}
			return nil, lastErr
		},
	}
	return &http.Client{
		Transport: transport,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return errRedirectNotAllowed
		},
	}
}

// isCustomOpenAIEndpoint reports whether a model option represents a
// self-hosted / on-prem OpenAI-compatible endpoint rather than hosted OpenAI
// or Vertex AI.
func isCustomOpenAIEndpoint(provider, apiBase string) bool {
	p := strings.ToLower(strings.TrimSpace(provider))
	switch p {
	case chartOpenAICompatibleProvider, liteLLMHostedVLLMProvider, providerOllama, providerVLLM:
		return true
	}
	base := strings.TrimSpace(apiBase)
	if base == "" {
		return false
	}
	u, err := url.Parse(base)
	if err != nil || u.Hostname() == "" {
		return false
	}
	host := strings.ToLower(u.Hostname())
	if host == officialOpenAIHost {
		return false
	}
	if p == vertexAIProviderName && strings.Contains(host, vertexAIHostMarker) {
		return false
	}
	return true
}

// customModelCredentialEnvName derives a deterministic, valid environment
// variable name matching ^CUSTOM_MODEL_KEY_[A-Z0-9_]+$ for a custom model ID.
func customModelCredentialEnvName(modelID string) string {
	var b strings.Builder
	for _, r := range strings.ToUpper(modelID) {
		if (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		} else {
			b.WriteByte('_')
		}
		if b.Len() >= customModelSlugMaxLen {
			break
		}
	}
	slug := strings.Trim(b.String(), "_")
	if slug == "" {
		slug = customModelDefaultSlug
	}
	sum := sha256.Sum256([]byte(modelID))
	suffix := strings.ToUpper(hex.EncodeToString(sum[:customModelHashBytes]))
	return customModelEnvPrefix + slug + "_" + suffix
}

func parseDiscoveredModels(body []byte) []string {
	var payload struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
		Models []struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"models"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return nil
	}
	seen := map[string]bool{}
	out := make([]string, 0, len(payload.Data)+len(payload.Models))
	add := func(id string) {
		id = strings.TrimSpace(id)
		if id != "" && !seen[id] {
			seen[id] = true
			out = append(out, id)
		}
	}
	for _, item := range payload.Data {
		add(item.ID)
	}
	for _, item := range payload.Models {
		if item.ID != "" {
			add(item.ID)
		} else {
			add(item.Name)
		}
	}
	sort.Strings(out)
	return out
}

func endpointDiagnosticHint(statusCode int, err error) string {
	if err != nil {
		if errors.Is(err, errBlockedEndpointAddress) {
			return "Loopback, link-local, and cloud metadata addresses are blocked. Use a cluster Service DNS name or VPC IP reachable from the cluster."
		}
		return "Check that the endpoint URL is reachable from inside the cluster and that egress NetworkPolicy / firewall rules permit traffic to this host and port."
	}
	switch statusCode {
	case http.StatusUnauthorized, http.StatusForbidden:
		return "The endpoint rejected authentication (HTTP 401/403). Provide or verify the API key."
	case http.StatusNotFound:
		return "The endpoint did not expose /models (HTTP 404). Verify the base URL includes /v1, or enter the served model ID manually."
	default:
		return "Verify the endpoint URL, port, and that the inference server is healthy."
	}
}

func (s *server) handleModelsDiscover(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req CustomModelDiscoverRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}
	_, normalizedBase, err := validateEndpointURL(req.APIBase)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, CustomModelDiscoverResponse{
			OK:     false,
			Detail: err.Error(),
			Hint:   endpointDiagnosticHint(0, err),
		})
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), customModelDiscoverTimeout)
	defer cancel()

	discoverURL := normalizedBase + customModelDiscoverPath
	if !validEndpointURLPattern.MatchString(discoverURL) {
		writeJSON(w, http.StatusBadRequest, CustomModelDiscoverResponse{
			OK:     false,
			Detail: "endpoint URL is not valid",
		})
		return
	}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodGet, discoverURL, nil)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, CustomModelDiscoverResponse{
			OK:     false,
			Detail: err.Error(),
		})
		return
	}
	httpReq.Header.Set("Accept", contentTypeJSON)
	apiKey := strings.TrimSpace(req.APIKey)
	if apiKey != "" {
		httpReq.Header.Set("Authorization", bearerPrefix+apiKey)
	}

	resp, err := s.customEndpointClient.Do(httpReq)
	if err != nil {
		writeJSON(w, http.StatusOK, CustomModelDiscoverResponse{
			OK:      false,
			APIBase: normalizedBase,
			Detail:  fmt.Sprintf("Could not reach %s%s.", normalizedBase, customModelDiscoverPath),
			Hint:    endpointDiagnosticHint(0, err),
		})
		return
	}
	defer drainAndClose(resp)

	if resp.StatusCode != http.StatusOK {
		// Never echo the upstream response body so /api/models/discover cannot
		// be used to read internal service error banners or payloads.
		writeJSON(w, http.StatusOK, CustomModelDiscoverResponse{
			OK:      false,
			APIBase: normalizedBase,
			Detail:  fmt.Sprintf("Endpoint returned HTTP %d from %s%s.", resp.StatusCode, normalizedBase, customModelDiscoverPath),
			Hint:    endpointDiagnosticHint(resp.StatusCode, nil),
		})
		return
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, maxDiscoverResponseBytes))
	if err != nil {
		writeJSON(w, http.StatusOK, CustomModelDiscoverResponse{
			OK:      false,
			APIBase: normalizedBase,
			Detail:  "Failed to read response from endpoint /models.",
		})
		return
	}
	models := parseDiscoveredModels(body)
	if len(models) == 0 {
		writeJSON(w, http.StatusOK, CustomModelDiscoverResponse{
			OK:      false,
			APIBase: normalizedBase,
			Detail:  "Endpoint responded HTTP 200 but listed no models.",
			Hint:    "Enter the served model ID manually and run Test Connection.",
		})
		return
	}
	writeJSON(w, http.StatusOK, CustomModelDiscoverResponse{
		OK:      true,
		APIBase: normalizedBase,
		Models:  models,
	})
}

func (s *server) probeCustomEndpoint(ctx context.Context, normalizedBase, modelID, apiKey string) (int, error) {
	payload := map[string]any{
		"model": modelID,
		"messages": []map[string]string{
			{"role": probePingRole, "content": probePingContent},
		},
		"max_tokens": probePingMaxTokens,
	}
	b, err := json.Marshal(payload)
	if err != nil {
		return 0, err
	}
	completionsURL := normalizedBase + customModelCompletionsPath
	if !validEndpointURLPattern.MatchString(completionsURL) {
		return 0, errors.New("endpoint URL is not valid")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, completionsURL, bytes.NewReader(b))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", contentTypeJSON)
	if apiKey != "" {
		req.Header.Set("Authorization", bearerPrefix+apiKey)
	}
	resp, err := s.customEndpointClient.Do(req)
	if err != nil {
		return 0, errors.New("could not reach endpoint")
	}
	defer drainAndClose(resp)
	if resp.StatusCode != http.StatusOK {
		// Return status code only; never echo arbitrary upstream response bodies.
		return resp.StatusCode, fmt.Errorf("endpoint returned HTTP %d", resp.StatusCode)
	}
	return http.StatusOK, nil
}

func (s *server) readCustomModelsFromCluster(ctx context.Context) ([]CustomModelRecord, error) {
	if s.kube == nil || s.cfg.PodNamespace == "" {
		return nil, nil
	}
	var pa struct {
		Metadata struct {
			Annotations map[string]string `json:"annotations"`
		} `json:"metadata"`
	}
	path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
	if err := s.kube.get(ctx, path, &pa); err != nil {
		return nil, err
	}
	raw := strings.TrimSpace(pa.Metadata.Annotations[customModelsAnnotation])
	if raw == "" {
		return nil, nil
	}
	var records []CustomModelRecord
	if err := json.Unmarshal([]byte(raw), &records); err != nil {
		return nil, err
	}
	return records, nil
}

func (s *server) handleModelsCustom(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req CustomModelRegisterRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}

	modelID := strings.TrimSpace(req.ModelID)
	if modelID == "" || !validModelTokenPattern.MatchString(modelID) {
		writeError(w, http.StatusBadRequest, "invalid_model", "Served model ID is required and may only contain letters, digits, and . _ / @ : -.")
		return
	}
	if modelID == defaultAssistModel || modelID == hermesAgentModelAlias {
		writeError(w, http.StatusBadRequest, "reserved_model_id",
			fmt.Sprintf("Model ID %q is reserved for internal gateway routing; use the model's actual served name.", modelID))
		return
	}
	if req.TargetPort != 0 && (req.TargetPort < minCustomTargetPort || req.TargetPort > maxCustomTargetPort) {
		writeError(w, http.StatusBadRequest, "invalid_target_port", "Target port must be between 1 and 65535.")
		return
	}
	_, normalizedBase, err := validateEndpointURL(req.APIBase)
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_api_base", err.Error())
		return
	}
	displayName := strings.TrimSpace(req.DisplayName)
	if displayName == "" {
		displayName = modelID
	}
	if len(displayName) > customModelDisplayMaxLen {
		displayName = displayName[:customModelDisplayMaxLen]
	}

	apiKey := strings.TrimSpace(req.APIKey)
	target := liteLLMHostedVLLMProvider + "/" + modelID

	ctx, cancel := context.WithTimeout(r.Context(), customModelProbeTimeout)
	defer cancel()

	// Verify the endpoint responds to a minimal chat completion before saving.
	statusCode, probeErr := s.probeCustomEndpoint(ctx, normalizedBase, modelID, apiKey)
	if probeErr != nil {
		if req.DryRun {
			writeJSON(w, http.StatusOK, map[string]any{
				"ok":       false,
				"model_id": modelID,
				"target":   target,
				"detail":   probeErr.Error(),
				"hint":     endpointDiagnosticHint(statusCode, probeErr),
			})
			return
		}
		writeJSON(w, http.StatusUnprocessableEntity, map[string]any{
			"error":    customModelTestFailedCode,
			"model_id": modelID,
			"target":   target,
			"detail":   fmt.Sprintf("Endpoint test failed for %s at %s: %v", modelID, normalizedBase, probeErr),
			"hint":     endpointDiagnosticHint(statusCode, probeErr),
		})
		return
	}

	if req.DryRun {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":       true,
			"model_id": modelID,
			"target":   target,
			"detail":   fmt.Sprintf("Verified %s at %s.", modelID, normalizedBase),
		})
		return
	}

	if s.kube == nil || s.cfg.PodNamespace == "" {
		writeError(w, http.StatusServiceUnavailable, "persistence_unavailable",
			"Cluster API access is unavailable (enable webConsole.environment.enabled to register custom models).")
		return
	}

	// Use a dedicated persistence context so a slow upstream probe never
	// starves the Kubernetes GET / Secret PATCH / PlatformAgent PATCH.
	persistCtx, persistCancel := context.WithTimeout(r.Context(), customModelPersistTimeout)
	defer persistCancel()

	// Read existing custom models strictly; abort on transient API error rather
	// than overwriting existing registrations.
	records, err := s.readCustomModelsFromCluster(persistCtx)
	if err != nil {
		log.Printf(logPrefix+"could not read existing custom models from PlatformAgent: %v", err)
		writeError(w, http.StatusInternalServerError, "read_failed",
			fmt.Sprintf("Failed to read existing custom models from PlatformAgent: %v", err))
		return
	}

	// Never inherit a prior credentialEnv when apiKey is blank: the pre-save
	// probe above already proved this endpoint works without a key, and
	// carrying an old key over would leak it if api_base changed.
	credentialEnv := ""
	existingIndex := -1
	for i, existing := range records {
		if existing.ID == modelID {
			existingIndex = i
			break
		}
	}
	if existingIndex < 0 && len(records) >= maxCustomModels {
		writeError(w, http.StatusBadRequest, "custom_models_limit", fmt.Sprintf("At most %d custom models can be registered.", maxCustomModels))
		return
	}

	if apiKey != "" {
		credentialEnv = customModelCredentialEnvName(modelID)
		secretPatch := map[string]any{
			"stringData": map[string]string{
				credentialEnv: apiKey,
			},
		}
		secretPath := fmt.Sprintf(secretsAPIPath, s.cfg.PodNamespace, customModelKeysSecretName)
		if _, err := s.kube.doJSON(persistCtx, http.MethodPatch, secretPath, secretPatch, nil); err != nil {
			log.Printf(logPrefix+"could not store custom model API key in Secret %s for model %s: %v", customModelKeysSecretName, modelID, err)
			writeError(w, http.StatusInternalServerError, "secret_persist_failed",
				fmt.Sprintf("Failed to store API key in Secret %s: %v", customModelKeysSecretName, err))
			return
		}
	}

	now := time.Now().UTC().Format(time.RFC3339)
	updated := CustomModelRecord{
		ID:            modelID,
		Name:          displayName,
		ModelTarget:   target,
		APIBase:       normalizedBase,
		TargetPort:    req.TargetPort,
		CredentialEnv: credentialEnv,
		UpdatedAt:     now,
	}
	if existingIndex >= 0 {
		records[existingIndex] = updated
	} else {
		records = append(records, updated)
	}

	encodedRecords, err := json.Marshal(records)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "encode_failed", "Failed to serialize custom model configuration.")
		return
	}

	annotations := map[string]string{
		customModelsAnnotation: string(encodedRecords),
	}
	if req.SwitchActive {
		annotations[activeModelAnnotation] = modelID
		annotations[activeTargetAnnotation] = target
		// Clear any prior provider-specific reasoning level (e.g. Gemini "high")
		// so it does not leak onto a custom OpenAI-compatible model.
		annotations[reasoningLevelAnnotation] = ""
	}
	patch := map[string]any{
		"metadata": map[string]any{
			"annotations": annotations,
		},
	}
	paPath := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
	if _, err := s.kube.doJSON(persistCtx, http.MethodPatch, paPath, patch, nil); err != nil {
		log.Printf(logPrefix+"could not persist custom model annotations on PlatformAgent: %v", err)
		writeError(w, http.StatusInternalServerError, "persist_failed", fmt.Sprintf("Failed to update PlatformAgent annotations: %v", err))
		return
	}

	probeCache.mu.Lock()
	probeCache.tested[target] = true
	probeCache.mu.Unlock()

	if req.SwitchActive {
		s.model.mu.Lock()
		s.model.value = modelInfo{
			Name:     modelID,
			Provider: chartOpenAICompatibleProvider,
		}
		s.model.readAt = time.Time{}
		s.model.mu.Unlock()
		if s.kube != nil && s.cfg.PodNamespace != "" && s.cfg.LiteLLMURL != "" {
			s.markModelSwitchStarted(modelID)
		}
	}

	resp := s.getModelsResponse(persistCtx)
	writeJSON(w, http.StatusOK, resp)
}
