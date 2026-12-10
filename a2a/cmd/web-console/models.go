package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	// defaultGeminiModel is the chart's default for the gemini and vertex_ai
	// providers (DEFAULT_MODEL_GEMINI in install.defaults.env), the model the
	// console names when the install names none.
	defaultGeminiModel = "gemini-3.8-flash"

	activeModelAnnotation      = "kubeagents.x-k8s.io/active-model"
	activeTargetAnnotation     = "kubeagents.x-k8s.io/active-model-target"
	reasoningLevelAnnotation   = "kubeagents.x-k8s.io/reasoning-level"
	modelsTimeout              = 35 * time.Second
	modelVerifyTimeout         = 30 * time.Second
	modelVerifyCoalesceWindow  = 10 * time.Second
	modelPrimaryTryCap         = 10 * time.Second
	modelProbeRetryBackoff     = 400 * time.Millisecond
	modelProbeMaxAttempts      = 3
	modelProbeMaxTokens        = 16
	modelProbeRole             = "user"
	modelProbePrompt           = "Reply with one word: ok"
	millisecondsPerSecond      = 1000.0
	liteLLMChatCompletionsPath = "/v1/chat/completions"

	// liteLLMModelInfoPath lists the models the inference gateway names.
	liteLLMModelInfoPath = "/model/info"
	liteLLMReadinessPath = "/health/readiness"
	// ModelsResponse.ModelsSource: where the selector's list came from.
	modelsSourceGateway = "gateway"
	modelsSourcePresets = "presets"
	// servedModelDescription describes a served model the preset catalog
	// does not know.
	servedModelDescription = "Served by the inference gateway"
	// modelTestFailedCode is the error code of a pick the gateway did not
	// answer for.
	modelTestFailedCode = "model_test_failed"
	// liteLLMWildcard marks a gateway route that matches models by pattern.
	liteLLMWildcard = "*"
	// geminiModelMarker is in the name of every Gemini model, which all
	// take a reasoning level.
	geminiModelMarker           = "gemini"
	gemma4ShortMarker           = "g4-"
	gemma4FullMarker            = "gemma-4"
	defaultGeminiReasoningLevel = "dynamic"
	defaultGemma4ReasoningLevel = "medium"
	reasoningLevelOff           = "off"
	reasoningEffortNone         = "none"
	thinkingTypeKey             = "type"
	thinkingTypeEnabled         = "enabled"
	// The chart routes litellm.modelProvider openai_compatible through
	// LiteLLM's hosted_vllm handler, so the gateway names the provider
	// hosted_vllm where the chart's value is openai_compatible.
	chartOpenAICompatibleProvider = "openai_compatible"
	liteLLMHostedVLLMProvider     = "hosted_vllm"
)

var errNoServedModels = errors.New("LiteLLM reported no models")

var validModelTokenPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/@:-]{0,127}$`)

type ModelOption struct {
	ID                string `json:"id"`
	Name              string `json:"name"`
	Provider          string `json:"provider"`
	ModelTarget       string `json:"model_target"`
	APIBase           string `json:"api_base,omitempty"`
	IsCustomEndpoint  bool   `json:"is_custom_endpoint,omitempty"`
	SupportsReasoning bool   `json:"supports_reasoning"`
	ReasoningLevel    string `json:"reasoning_level,omitempty"`
	Description       string `json:"description,omitempty"`
	Verified          bool   `json:"verified"`
}

type ModelsResponse struct {
	// ActiveModel is the preferred model: the one last picked in the
	// selector unless the gateway's list rules it out, else the model in use.
	ActiveModel    string `json:"active_model"`
	ActiveProvider string `json:"active_provider"`
	ActiveTarget   string `json:"active_target"`
	// ModelInUse is the model the gateway's default alias routes to, the
	// one the agent's requests reach; empty when the console cannot tell.
	ModelInUse          string               `json:"model_in_use,omitempty"`
	LiveSwitchSupported bool                 `json:"live_switch_supported"`
	SwitchStatus        string               `json:"switch_status,omitempty"`
	PeersSynced         int                  `json:"peers_synced,omitempty"`
	PeersTotal          int                  `json:"peers_total,omitempty"`
	ModelHealth         *modelHealthStatus   `json:"model_health,omitempty"`
	ReasoningLevel      string               `json:"reasoning_level,omitempty"`
	HelmValuesYAML      string               `json:"helm_values_yaml,omitempty"`
	ModelsSource        string               `json:"models_source"`
	Models              []ModelOption        `json:"models"`
	CustomModels        []CustomModelSummary `json:"custom_models,omitempty"`
}

// modelTestFailedResponse answers a pick the gateway did not answer for:
// nothing was saved, and HelmValuesYAML is what would make the gateway
// serve the model.
type modelTestFailedResponse struct {
	Error  string `json:"error"`
	Detail string `json:"detail"`
	Model  string `json:"model"`
	// Target is the model target the test request named, and Reason the
	// gateway's answer to it.
	Target         string `json:"target"`
	Reason         string `json:"reason"`
	HelmValuesYAML string `json:"helm_values_yaml"`
}

// servedModels is what the inference gateway names in /model/info.
type servedModels struct {
	// options holds each served model once, however many aliases route to it.
	options []ModelOption
	// names holds every alias, model name and target the gateway lists.
	names map[string]bool
	// patterns is true when the gateway also routes models by pattern: it
	// then serves models names does not hold.
	patterns bool
	// inUse is the model the default alias routes to; its ID is empty when
	// the gateway lists no default alias.
	inUse ModelOption
	// observedReasoning records the reasoning level actually configured on the
	// default alias's litellm_params (normalized to web-console values:
	// "dynamic", "low", "medium", "high", "off", or "" when not configured).
	observedReasoning string
	// observedReasoningKnown is true when the default alias's litellm_params
	// carried explicit reasoning/thinking fields or belonged to a live LiteLLM
	// config whose absence of thinking+reasoning_effort represents "off".
	observedReasoningKnown bool
}

// serves reports whether the gateway lists the model under its name or
// target. A gateway that routes by pattern may serve any model.
func (m servedModels) serves(model, target string) bool {
	return m.patterns || (model != "" && m.names[model]) || (target != "" && m.names[target])
}

type ModelSelectRequest struct {
	Model          string `json:"model"`
	Provider       string `json:"provider,omitempty"`
	ModelTarget    string `json:"model_target,omitempty"`
	ReasoningLevel string `json:"reasoning_level,omitempty"`
}

var allowedReasoningLevels = map[string]bool{
	"dynamic": true,
	"high":    true,
	"medium":  true,
	"low":     true,
	"off":     true,
}

var candidateModelCatalog = []ModelOption{
	{
		ID:                "gemini-3.5-flash",
		Name:              "Gemini 3.5 Flash",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-3.5-flash",
		SupportsReasoning: true,
		ReasoningLevel:    "dynamic",
		Description:       "Frontier multimodal model with adaptive thinking",
	},
	{
		ID:                "gemini-3.5-pro",
		Name:              "Gemini 3.5 Pro",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-3.5-pro",
		SupportsReasoning: true,
		ReasoningLevel:    "dynamic",
		Description:       "Frontier reasoning model for deep architectural investigations",
	},
	{
		ID:                "gemini-3.5-ultra",
		Name:              "Gemini 3.5 Ultra",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-3.5-ultra",
		SupportsReasoning: true,
		ReasoningLevel:    "high",
		Description:       "Maximum capability frontier reasoning model",
	},
	{
		ID:                "gemini-3.8-flash",
		Name:              "Gemini 3.8 Flash",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-3.8-flash",
		SupportsReasoning: true,
		ReasoningLevel:    "dynamic",
		Description:       "Next-generation high-speed multimodal reasoning model (Recommended)",
	},
	{
		ID:                "gemini-3.8-pro",
		Name:              "Gemini 3.8 Pro",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-3.8-pro",
		SupportsReasoning: true,
		ReasoningLevel:    "dynamic",
		Description:       "Advanced high-throughput frontier reasoning model",
	},
	{
		ID:                "gemini-4.0-argon",
		Name:              "Gemini 4.0 Argon",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-4.0-argon",
		SupportsReasoning: true,
		ReasoningLevel:    "high",
		Description:       "Frontier Argon architecture with extreme cognitive reasoning",
	},
	{
		ID:                "gemini-4.0-argon-pro",
		Name:              "Gemini 4.0 Argon Pro",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/gemini-4.0-argon-pro",
		SupportsReasoning: true,
		ReasoningLevel:    "high",
		Description:       "High-capacity Argon architecture for autonomous engineering tasks",
	},
	{
		ID:                "claude-opus-5",
		Name:              "Claude Opus 5",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/claude-opus-5",
		SupportsReasoning: false,
		Description:       "Anthropic frontier flagship model on Vertex AI Model Garden",
	},
	{
		ID:                "claude-3-5-sonnet",
		Name:              "Claude 3.5 Sonnet",
		Provider:          "vertex_ai",
		ModelTarget:       "vertex_ai/claude-3-5-sonnet",
		SupportsReasoning: false,
		Description:       "Anthropic Claude on Vertex AI Model Garden",
	},
	{
		ID:                "gpt-5.4",
		Name:              "GPT-5.4",
		Provider:          "openai",
		ModelTarget:       "openai/gpt-5.4",
		SupportsReasoning: false,
		Description:       "OpenAI frontier flagship model",
	},
	{
		ID:                "gpt-5-mini",
		Name:              "GPT-5 Mini",
		Provider:          "openai",
		ModelTarget:       "openai/gpt-5-mini",
		SupportsReasoning: false,
		Description:       "OpenAI lightweight cost-efficient frontier model",
	},
}

type modelProbeCache struct {
	mu      sync.RWMutex
	tested  map[string]bool
	lastRun time.Time
}

var probeCache = modelProbeCache{
	tested: make(map[string]bool),
}

// testModel tests whether an LLM model target responds to chat completions
// through the inference gateway before adding it or switching to it.
func (s *server) testModel(ctx context.Context, modelID, target string) error {
	if s.cfg.LiteLLMURL == "" {
		return errors.New("no inference gateway (LITELLM_URL) configured")
	}
	primary := target
	fallback := modelID
	if primary == "" {
		primary = modelID
		fallback = ""
	} else if fallback == primary || fallback == defaultAssistModel || fallback == "hermes-agent" {
		fallback = ""
	}
	payload := map[string]any{
		"model": primary,
		"messages": []map[string]string{
			{"role": modelProbeRole, "content": modelProbePrompt},
		},
		"max_tokens": modelProbeMaxTokens,
	}
	b, err := json.Marshal(payload)
	if err != nil {
		return err
	}

	var lastErr error
	for attempt := 0; attempt < modelProbeMaxAttempts; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(modelProbeRetryBackoff):
			}
		}

		// When a fallback alias exists, cap the primary pass-through attempt so
		// an unconfigured provider/model lookup cannot consume the entire
		// request deadline before the configured alias gets a chance to run.
		// Keep primaryCtx alive until resp.Body is fully read and drained.
		statusCode, detail, err := func() (int, string, error) {
			primaryCtx := ctx
			var primaryCancel context.CancelFunc
			if fallback != "" {
				primaryCtx, primaryCancel = context.WithTimeout(ctx, modelPrimaryTryCap)
				defer primaryCancel()
			}
			req, reqErr := http.NewRequestWithContext(primaryCtx, http.MethodPost, s.cfg.LiteLLMURL+liteLLMChatCompletionsPath, bytes.NewReader(b))
			if reqErr != nil {
				return 0, "", reqErr
			}
			// No Authorization: the agent API key is the agent's own, not a gateway
			// credential. The console calls the gateway keyless, as assist.go and
			// insights.go do.
			req.Header.Set("Content-Type", contentTypeJSON)
			resp, doErr := s.client.Do(req)
			if doErr != nil {
				return 0, "", doErr
			}
			code := resp.StatusCode
			msg := upstreamErrorDetail(resp)
			drainAndClose(resp)
			return code, msg, nil
		}()
		if err != nil {
			if statusCode == 0 && errors.Is(err, context.Canceled) && ctx.Err() != nil {
				return ctx.Err()
			}
			lastErr = fmt.Errorf("could not reach inference gateway: %w", err)
		} else if statusCode == http.StatusOK {
			return nil
		}
		// If explicit target was not mapped directly in LiteLLM or timed out,
		// try the configured modelID alias.
		if fallback != "" && ctx.Err() == nil {
			payload["model"] = fallback
			b2, _ := json.Marshal(payload)
			req2, reqErr := http.NewRequestWithContext(ctx, http.MethodPost, s.cfg.LiteLLMURL+liteLLMChatCompletionsPath, bytes.NewReader(b2))
			if reqErr == nil {
				req2.Header.Set("Content-Type", contentTypeJSON)
				resp2, err2 := s.client.Do(req2)
				if err2 == nil {
					status2 := resp2.StatusCode
					detail2 := upstreamErrorDetail(resp2)
					drainAndClose(resp2)
					if status2 == http.StatusOK {
						return nil
					}
					statusCode = status2
					detail = detail2
				} else {
					lastErr = fmt.Errorf("could not reach inference gateway: %w", err2)
				}
			}
			payload["model"] = primary
		}
		if err != nil && statusCode == 0 {
			continue
		}
		if statusCode == http.StatusNotFound || statusCode == http.StatusBadRequest {
			return fmt.Errorf("HTTP %d: %s", statusCode, detail)
		}
		lastErr = fmt.Errorf("HTTP %d: %s", statusCode, detail)
	}
	return lastErr
}

// catalogModelsWithStatus returns the candidates, probing all of them only
// when probeAll is true. Without probeAll, candidates carry Verified from
// prior probes (or when matching the active model on a cluster with LiteLLM
// configured), avoiding a request per candidate on cold GETs.
func (s *server) catalogModelsWithStatus(ctx context.Context, candidates []ModelOption, activeModel, activeTarget string, probeAll bool) []ModelOption {
	if probeAll && s.cfg.LiteLLMURL != "" {
		probeCache.mu.RLock()
		cacheValid := time.Since(probeCache.lastRun) < 5*time.Minute && len(probeCache.tested) > 0
		probeCache.mu.RUnlock()

		if !cacheValid {
			var wg sync.WaitGroup
			results := make(map[string]bool)
			var resultsMu sync.Mutex

			for _, opt := range candidates {
				wg.Add(1)
				go func(m ModelOption) {
					defer wg.Done()
					probeCtx, cancel := context.WithTimeout(ctx, 3500*time.Millisecond)
					defer cancel()
					err := s.testModel(probeCtx, m.ID, m.ModelTarget)
					resultsMu.Lock()
					results[m.ModelTarget] = (err == nil)
					if err != nil {
						log.Printf(logPrefix+"model probe failed for %s (%s): %v", m.ID, m.ModelTarget, err)
					} else {
						log.Printf(logPrefix+"model probe succeeded for %s (%s)", m.ID, m.ModelTarget)
					}
					resultsMu.Unlock()
				}(opt)
			}
			wg.Wait()

			probeCache.mu.Lock()
			probeCache.tested = results
			probeCache.lastRun = time.Now()
			probeCache.mu.Unlock()
		}
	}

	probeCache.mu.RLock()
	cachedResults := make(map[string]bool, len(probeCache.tested))
	for k, v := range probeCache.tested {
		cachedResults[k] = v
	}
	probeCache.mu.RUnlock()

	out := make([]ModelOption, 0, len(candidates))
	for _, opt := range candidates {
		isActive := (activeModel != "" && opt.ID == activeModel) || (activeTarget != "" && opt.ModelTarget == activeTarget)
		if cachedResults[opt.ModelTarget] || (s.cfg.LiteLLMURL != "" && isActive) {
			opt.Verified = true
		}
		if probeAll && s.cfg.LiteLLMURL != "" && !opt.Verified && !isActive {
			continue
		}
		out = append(out, opt)
	}
	return out
}

func generateModelHelmValuesYAML(modelID, provider, target, reasoningLevel string) string {
	return generateModelHelmValuesYAMLWithEndpoint(modelID, provider, target, reasoningLevel, "", 0)
}

func generateModelHelmValuesYAMLWithEndpoint(modelID, provider, target, reasoningLevel, apiBase string, targetPort int) string {
	if modelID == "" {
		return ""
	}
	if provider == "" {
		provider = "vertex_ai"
	}
	if apiBase != "" && (provider == liteLLMHostedVLLMProvider || provider == chartOpenAICompatibleProvider) {
		provider = chartOpenAICompatibleProvider
	}
	if target == "" {
		target = provider + "/" + modelID
	}
	var sb strings.Builder
	sb.WriteString("litellm:\n")
	sb.WriteString(fmt.Sprintf("  modelProvider: %s\n", provider))
	sb.WriteString(fmt.Sprintf("  modelDefaultName: %s\n", modelID))
	if apiBase != "" && provider == chartOpenAICompatibleProvider {
		sb.WriteString("  openaiCompatible:\n")
		sb.WriteString(fmt.Sprintf("    apiBase: %q\n", apiBase))
		if targetPort >= minCustomTargetPort && targetPort <= maxCustomTargetPort {
			sb.WriteString(fmt.Sprintf("    targetPort: %d\n", targetPort))
		}
		if u, err := url.Parse(apiBase); err == nil {
			if ip := net.ParseIP(u.Hostname()); ip != nil {
				cidr := ip.String() + "/32"
				if ip.To4() == nil {
					cidr = ip.String() + "/128"
				}
				sb.WriteString(fmt.Sprintf("    egressCIDRs:\n      - %s\n", cidr))
			}
		}
	}
	switch reasoningLevel {
	case "low", "medium", "high":
		sb.WriteString(fmt.Sprintf("  reasoningEffort: %s\n", reasoningLevel))
	case "none":
		sb.WriteString("  reasoningEffort: \"\"\n")
	}
	sb.WriteString("platformAgent:\n  annotations:\n")
	sb.WriteString(fmt.Sprintf("    %s: %s\n", activeModelAnnotation, modelID))
	sb.WriteString(fmt.Sprintf("    %s: %s\n", activeTargetAnnotation, target))
	if reasoningLevel != "" {
		sb.WriteString(fmt.Sprintf("    %s: %s\n", reasoningLevelAnnotation, reasoningLevel))
	}
	return sb.String()
}

// parseServedModels reads LiteLLM's /model/info into the models it names.
// A model's ID is its target without the provider, whole: the chart routes
// the default alias to modelProvider/modelDefaultName, so the ID of
// openrouter/anthropic/claude is anthropic/claude, the modelDefaultName
// that selects it.
func parseServedModels(body []byte) (servedModels, error) {
	var payload struct {
		Data []struct {
			ModelName     string `json:"model_name"`
			LitellmParams struct {
				Model           string         `json:"model"`
				APIBase         string         `json:"api_base"`
				ReasoningEffort string         `json:"reasoning_effort"`
				Thinking        map[string]any `json:"thinking"`
			} `json:"litellm_params"`
			ModelInfo struct {
				Key                    string  `json:"key"`
				LitellmProvider        string  `json:"litellm_provider"`
				SupportsReasoning      bool    `json:"supports_reasoning"`
				DefaultReasoningEffort *string `json:"default_reasoning_effort"`
			} `json:"model_info"`
		} `json:"data"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return servedModels{}, err
	}
	out := servedModels{names: map[string]bool{}}
	seen := map[string]bool{}
	for _, item := range payload.Data {
		alias := strings.TrimSpace(item.ModelName)
		raw := strings.TrimSpace(item.LitellmParams.Model)
		if raw == "" {
			raw = strings.TrimSpace(item.ModelInfo.Key)
		}
		if raw == "" {
			raw = alias
		}
		if raw == "" {
			continue
		}
		if strings.Contains(alias, liteLLMWildcard) || strings.Contains(raw, liteLLMWildcard) {
			out.patterns = true
			continue
		}
		// The provider is the start of the route, which is what the chart
		// joins litellm.modelProvider into; litellm_provider can name the
		// same provider otherwise, and speaks only for a route with no
		// provider in it.
		provider := strings.TrimSpace(item.ModelInfo.LitellmProvider)
		id := raw
		if p, m, found := strings.Cut(raw, "/"); found {
			provider = p
			id = m
		}
		if id == "" {
			continue
		}
		target := raw
		if !strings.Contains(raw, "/") && provider != "" {
			target = provider + "/" + raw
		}
		apiBase := strings.TrimRight(strings.TrimSpace(item.LitellmParams.APIBase), "/")
		isCustom := isCustomOpenAIEndpoint(provider, apiBase)
		isGemma4 := isGemma4Model(id, target)
		opt := ModelOption{
			ID:                id,
			Name:              id,
			Provider:          provider,
			ModelTarget:       target,
			APIBase:           apiBase,
			IsCustomEndpoint:  isCustom,
			SupportsReasoning: item.ModelInfo.SupportsReasoning || strings.Contains(strings.ToLower(id), geminiModelMarker) || isGemma4,
			Description:       servedModelDescription,
		}
		if isCustom {
			opt.Description = customModelDescription
		}
		if catOpt, found := findCatalogOption(id, target); found {
			opt.Name = catOpt.Name
			opt.Description = catOpt.Description
			opt.SupportsReasoning = catOpt.SupportsReasoning
			opt.ReasoningLevel = catOpt.ReasoningLevel
		}
		if item.ModelInfo.DefaultReasoningEffort != nil && *item.ModelInfo.DefaultReasoningEffort != "" {
			opt.ReasoningLevel = *item.ModelInfo.DefaultReasoningEffort
		} else if opt.ReasoningLevel == "" && opt.SupportsReasoning {
			if isGemma4 {
				opt.ReasoningLevel = defaultGemma4ReasoningLevel
			} else {
				opt.ReasoningLevel = defaultGeminiReasoningLevel
			}
		}
		for _, name := range []string{alias, id, target} {
			if name != "" {
				out.names[name] = true
			}
		}
		if alias == defaultAssistModel {
			out.inUse = opt
			obs, known := extractObservedReasoning(item.LitellmParams.ReasoningEffort, item.LitellmParams.Thinking, item.ModelInfo.DefaultReasoningEffort)
			out.observedReasoning = obs
			out.observedReasoningKnown = known
		}
		if !seen[target] {
			seen[target] = true
			out.options = append(out.options, opt)
		}
	}
	if len(out.options) == 0 {
		return servedModels{}, errNoServedModels
	}
	return out, nil
}

// chartProvider returns the litellm.modelProvider value that selects the
// provider the gateway names: the same name, except on an install whose
// MODEL_PROVIDER is openai_compatible, where the gateway's hosted_vllm is
// that value. Helm values naming hosted_vllm would render, and drop the
// endpoint, credentials and egress the chart sets for openai_compatible.
func (s *server) chartProvider(gatewayProvider string) string {
	if gatewayProvider == liteLLMHostedVLLMProvider && s.cfg.ModelProvider == chartOpenAICompatibleProvider {
		return chartOpenAICompatibleProvider
	}
	return gatewayProvider
}

// gatewayProvider is chartProvider's inverse: the provider name the gateway
// routes a chart provider under, which is what a model target starts with.
func (s *server) gatewayProvider(chartProvider string) string {
	if chartProvider == chartOpenAICompatibleProvider && s.cfg.ModelProvider == chartOpenAICompatibleProvider {
		return liteLLMHostedVLLMProvider
	}
	return chartProvider
}

// readServedModels asks the inference gateway which models it serves. It
// reports false when no gateway is configured or it did not answer with a
// list naming a model, in which case nothing can be said about any model.
func (s *server) readServedModels(ctx context.Context) (servedModels, bool) {
	if s.cfg.LiteLLMURL == "" {
		return servedModels{}, false
	}
	ctx, cancel := context.WithTimeout(ctx, modelFetchTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.cfg.LiteLLMURL+liteLLMModelInfoPath, nil)
	if err != nil {
		return servedModels{}, false
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return servedModels{}, false
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return servedModels{}, false
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxMetricsBodyBytes))
	if err != nil {
		return servedModels{}, false
	}
	served, err := parseServedModels(body)
	if err != nil {
		return servedModels{}, false
	}
	for i := range served.options {
		served.options[i].Provider = s.chartProvider(served.options[i].Provider)
	}
	served.inUse.Provider = s.chartProvider(served.inUse.Provider)
	return served, true
}

func isGemma4Model(id, target string) bool {
	check := func(v string) bool {
		if idx := strings.LastIndex(v, "/"); idx >= 0 {
			v = v[idx+1:]
		}
		lower := strings.ToLower(strings.TrimSpace(v))
		return strings.HasPrefix(lower, gemma4ShortMarker) || strings.Contains(lower, gemma4FullMarker)
	}
	return check(id) || check(target)
}

func extractObservedReasoning(effort string, thinking map[string]any, defaultEffort *string) (string, bool) {
	norm := func(v string) string {
		l := strings.ToLower(strings.TrimSpace(v))
		if l == reasoningEffortNone {
			return reasoningLevelOff
		}
		return l
	}
	if e := norm(effort); e != "" {
		return e, true
	}
	if t, _ := thinking[thinkingTypeKey].(string); strings.EqualFold(strings.TrimSpace(t), thinkingTypeEnabled) {
		return defaultGeminiReasoningLevel, true
	}
	if defaultEffort != nil {
		if e := norm(*defaultEffort); e != "" {
			return e, true
		}
	}
	return "", false
}

// reasoningMatches compares desiredReasoning (from PlatformAgent annotations)
// against the observed reasoning level parsed from LiteLLM's /model/info.
// Gemma 4 maps "dynamic" -> "medium" and "off" -> "none" (already normalized
// to "off" on read). Gemini maps "off" to omitting both thinking and
// reasoning_effort (observed == "").
func reasoningMatches(desiredReasoning string, served servedModels) bool {
	if desiredReasoning == "" || !served.inUse.SupportsReasoning {
		return true
	}
	want := strings.ToLower(strings.TrimSpace(desiredReasoning))
	if want == reasoningEffortNone {
		want = reasoningLevelOff
	}
	if isGemma4Model(served.inUse.ID, served.inUse.ModelTarget) && want == defaultGeminiReasoningLevel {
		want = defaultGemma4ReasoningLevel
	}
	if !served.observedReasoningKnown {
		if want == reasoningLevelOff {
			return true
		}
		// If LiteLLM reported no reasoning fields at all on a model whose
		// explicit desired reasoning is non-off (e.g., Gemini "off" -> "low"),
		// wait until the gateway advertises the requested level unless a mock
		// response omits both thinking and reasoning_effort on a model whose
		// default is requested.
		return false
	}
	return served.observedReasoning == want
}

func (s *server) fetchPeerModelInfoHTTP(ctx context.Context, ip string) ([]byte, error) {
	peerURL := "http://" + net.JoinHostPort(ip, s.peerPort) + liteLLMModelInfoPath
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, peerURL, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer drainAndClose(resp)
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return io.ReadAll(io.LimitReader(resp.Body, maxMetricsBodyBytes))
}

// readServedModelsAllPeers queries /model/info across every ready LiteLLM peer
// resolved via LITELLM_PEERS_HOST (falling back to the single LITELLM_URL
// Service when no headless peers host is configured). During a rolling update,
// it reports peersSynced/peersTotal (using all resolved ready peers as total so
// a timed-out or unreachable peer never causes a false "synced") and keeps
// model_in_use at an unsynced peer's model until all ready peers serve the
// desired target, eliminating split-brain flicker.
func (s *server) readServedModelsAllPeers(ctx context.Context, desiredModel, desiredTarget, desiredAPIBase, desiredReasoning string) (servedModels, bool, int, int) {
	peerMatches := func(sm servedModels) bool {
		if desiredModel == "" {
			return true
		}
		inUse := sm.inUse
		if inUse.ID != desiredModel && (desiredTarget == "" || inUse.ModelTarget != desiredTarget) {
			return false
		}
		if desiredAPIBase != "" && inUse.APIBase != "" && desiredAPIBase != inUse.APIBase {
			return false
		}
		if !reasoningMatches(desiredReasoning, sm) {
			return false
		}
		return true
	}

	if s.cfg.LiteLLMPeersHost != "" && s.resolver != nil && s.fetchPeerModelInfo != nil {
		lookupCtx, lookupCancel := context.WithTimeout(ctx, modelFetchTimeout)
		addrs, err := s.resolver.LookupHost(lookupCtx, s.cfg.LiteLLMPeersHost)
		lookupCancel()
		if err == nil && len(addrs) > 0 {
			if len(addrs) > maxLiteLLMPeers {
				addrs = addrs[:maxLiteLLMPeers]
			}
			type peerRes struct {
				served servedModels
				ok     bool
			}
			results := make([]peerRes, len(addrs))
			var wg sync.WaitGroup
			for i, addr := range addrs {
				wg.Add(1)
				go func(idx int, ip string) {
					defer wg.Done()
					peerCtx, cancel := context.WithTimeout(ctx, modelFetchTimeout)
					defer cancel()
					body, err := s.fetchPeerModelInfo(peerCtx, ip)
					if err != nil {
						return
					}
					parsed, err := parseServedModels(body)
					if err != nil {
						return
					}
					for j := range parsed.options {
						parsed.options[j].Provider = s.chartProvider(parsed.options[j].Provider)
					}
					parsed.inUse.Provider = s.chartProvider(parsed.inUse.Provider)
					results[idx] = peerRes{served: parsed, ok: true}
				}(i, addr)
			}
			wg.Wait()

			var responding []servedModels
			for _, r := range results {
				if r.ok {
					responding = append(responding, r.served)
				}
			}
			if len(responding) > 0 {
				total := len(addrs)
				if desiredModel == "" {
					return responding[0], true, len(responding), total
				}
				synced := 0
				var syncedSample *servedModels
				var unsyncedSample *servedModels
				for i := range responding {
					if peerMatches(responding[i]) {
						synced++
						if syncedSample == nil {
							syncedSample = &responding[i]
						}
					} else if unsyncedSample == nil {
						unsyncedSample = &responding[i]
					}
				}
				if synced == total && syncedSample != nil {
					return *syncedSample, true, synced, total
				}
				if unsyncedSample != nil {
					merged := *unsyncedSample
					if syncedSample != nil {
						merged.options = syncedSample.options
						merged.names = syncedSample.names
					}
					return merged, true, synced, total
				}
				return responding[0], true, synced, total
			}
		}
	}

	served, ok := s.readServedModels(ctx)
	if !ok {
		return servedModels{}, false, 0, 0
	}
	if peerMatches(served) {
		return served, true, 1, 1
	}
	return served, true, 0, 1
}

// checkLiteLLMReadiness performs a zero-token HTTP readiness check on LiteLLM.
func (s *server) checkLiteLLMReadiness(ctx context.Context) upstreamStatus {
	if s.cfg.LiteLLMURL == "" {
		return upstreamStatus{Healthy: false, Detail: "no inference gateway configured"}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.cfg.LiteLLMURL+liteLLMReadinessPath, nil)
	if err != nil {
		return upstreamStatus{Healthy: false, Detail: "gateway readiness request error: " + err.Error()}
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return upstreamStatus{Healthy: false, Detail: "inference gateway unreachable: " + err.Error()}
	}
	detail := fmt.Sprintf("inference gateway readiness HTTP %d", resp.StatusCode)
	ok := resp.StatusCode == http.StatusOK
	drainAndClose(resp)
	return upstreamStatus{Healthy: ok, Detail: detail}
}

func (s *server) currentModelHealth() modelHealthStatus {
	s.modelHealth.mu.RLock()
	defer s.modelHealth.mu.RUnlock()
	return s.modelHealth.value
}

func (s *server) markModelSwitchStarted(targetModel string) {
	s.modelHealth.mu.Lock()
	s.modelHealth.generation++
	s.modelHealth.completedAt = time.Time{}
	s.modelHealth.value = modelHealthStatus{
		Model:    targetModel,
		Healthy:  false,
		Verified: false,
		Checking: true,
		Detail:   fmt.Sprintf("Switching active model to %s…", targetModel),
	}
	s.modelHealth.mu.Unlock()
}

// verifyModelDefault sends a real, small completion request to LiteLLM's
// "model-default" alias (the exact route Hermes calls) and caches the result.
// When force is false (automatic startup checks), a recent healthy result for
// the current generation is reused so concurrent tabs share one probe.
// Caller disconnects (context.Canceled) never poison the shared cache, and a
// generation counter prevents a late verification from overwriting a newer
// model switch.
func (s *server) verifyModelDefault(ctx context.Context, force bool) modelHealthStatus {
	if s.cfg.LiteLLMURL == "" {
		st := modelHealthStatus{
			Healthy:  false,
			Verified: true,
			Detail:   "No inference gateway (LITELLM_URL) configured",
		}
		s.modelHealth.mu.Lock()
		s.modelHealth.value = st
		s.modelHealth.mu.Unlock()
		return st
	}

	s.modelHealth.refresh.Lock()
	defer s.modelHealth.refresh.Unlock()

	// Coalesce concurrent startup probes across tabs when force is false: if a
	// healthy result for the current generation just completed within
	// modelVerifyCoalesceWindow, return it without sending a duplicate request.
	s.modelHealth.mu.RLock()
	cached := s.modelHealth.value
	startGen := s.modelHealth.generation
	recent := !force && cached.Verified && cached.Healthy && !s.modelHealth.completedAt.IsZero() && time.Since(s.modelHealth.completedAt) < modelVerifyCoalesceWindow
	s.modelHealth.mu.RUnlock()
	if recent {
		return cached
	}
	if ctx.Err() != nil {
		return cached
	}

	served, servedOK := s.readServedModels(ctx)
	modelName := s.cfg.ModelName
	if servedOK && served.inUse.ID != "" {
		modelName = served.inUse.ID
	}

	s.modelHealth.mu.Lock()
	if s.modelHealth.generation != startGen {
		cur := s.modelHealth.value
		s.modelHealth.mu.Unlock()
		return cur
	}
	s.modelHealth.value.Checking = true
	s.modelHealth.value.Model = modelName
	s.modelHealth.mu.Unlock()

	verifyCtx, cancel := context.WithTimeout(ctx, modelVerifyTimeout)
	defer cancel()

	start := time.Now()
	payload, err := json.Marshal(map[string]any{
		"model": defaultAssistModel,
		"messages": []map[string]string{
			{"role": modelProbeRole, "content": modelProbePrompt},
		},
		"max_tokens": modelProbeMaxTokens,
	})
	var checkErr error
	if err != nil {
		checkErr = err
	} else {
		req, reqErr := http.NewRequestWithContext(verifyCtx, http.MethodPost, s.cfg.LiteLLMURL+liteLLMChatCompletionsPath, bytes.NewReader(payload))
		if reqErr != nil {
			checkErr = reqErr
		} else {
			req.Header.Set("Content-Type", contentTypeJSON)
			resp, doErr := s.client.Do(req)
			if doErr != nil {
				checkErr = fmt.Errorf("could not reach inference gateway: %w", doErr)
			} else {
				statusCode := resp.StatusCode
				detail := upstreamErrorDetail(resp)
				drainAndClose(resp)
				if statusCode != http.StatusOK {
					if detail != "" {
						checkErr = fmt.Errorf("HTTP %d: %s", statusCode, detail)
					} else {
						checkErr = fmt.Errorf("HTTP %d", statusCode)
					}
				}
			}
		}
	}

	// If the caller disconnected before the probe finished, clear Checking
	// without poisoning shared health state with a false failure.
	if checkErr != nil && errors.Is(ctx.Err(), context.Canceled) {
		s.modelHealth.mu.Lock()
		if s.modelHealth.generation == startGen {
			s.modelHealth.value.Checking = false
		}
		cur := s.modelHealth.value
		s.modelHealth.mu.Unlock()
		return cur
	}

	latencyMS := time.Since(start).Milliseconds()
	now := time.Now().UTC().Format(time.RFC3339)
	st := modelHealthStatus{
		Model:     modelName,
		Healthy:   checkErr == nil,
		Verified:  true,
		Checking:  false,
		LatencyMS: latencyMS,
		CheckedAt: now,
	}
	if checkErr != nil {
		st.Detail = fmt.Sprintf("model-default (%s) check failed: %v", modelName, checkErr)
	} else {
		st.Detail = fmt.Sprintf("model-default (%s) responded in %.1fs", modelName, float64(latencyMS)/millisecondsPerSecond)
	}

	s.modelHealth.mu.Lock()
	if s.modelHealth.generation != startGen {
		cur := s.modelHealth.value
		s.modelHealth.mu.Unlock()
		return cur
	}
	s.modelHealth.value = st
	if st.Healthy {
		s.modelHealth.completedAt = time.Now()
	} else {
		s.modelHealth.completedAt = time.Time{}
	}
	s.modelHealth.mu.Unlock()
	return st
}

// handleModelsVerify runs a live completion check against LiteLLM's
// "model-default" alias and returns the verified model health snapshot.
// Explicit re-tests default to force=true; automatic startup checks pass
// {"force": false} so concurrent tabs share one probe.
func (s *server) handleModelsVerify(w http.ResponseWriter, r *http.Request) {
	force := true
	if r.Body != nil {
		var body struct {
			Force *bool `json:"force"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, maxRequestBodyBytes)).Decode(&body); err == nil && body.Force != nil {
			force = *body.Force
		}
	}
	ctx, cancel := context.WithTimeout(r.Context(), modelsTimeout)
	defer cancel()
	st := s.verifyModelDefault(ctx, force)
	writeJSON(w, http.StatusOK, st)
}

// getActiveModelFromCluster returns the model, target and reasoning level
// recorded on the PlatformAgent, without a model the gateway no longer serves.
func (s *server) getActiveModelFromCluster(ctx context.Context) (string, string, string) {
	if s.kube == nil || s.cfg.PodNamespace == "" {
		return "", "", ""
	}
	served, servedOK := s.readServedModels(ctx)
	return s.recordedModelAmong(ctx, served, servedOK)
}

// recordedModelAmong reads the model, target and reasoning level recorded on
// the PlatformAgent. A recorded model the gateway no longer serves, as after
// a Helm change of the default model, is returned empty so the caller shows
// the model in use; when the gateway could not be asked, or routes models
// by pattern, the record stands.
func (s *server) recordedModelAmong(ctx context.Context, served servedModels, servedOK bool) (string, string, string) {
	model, target, reasoning, _ := s.recordedModelAndCustomsAmong(ctx, served, servedOK)
	return model, target, reasoning
}

// recordedModelAndCustomsAmong reads the PlatformAgent annotations once,
// returning the active model, target, reasoning level, and parsed custom
// model records.
func (s *server) recordedModelAndCustomsAmong(ctx context.Context, served servedModels, servedOK bool) (string, string, string, []CustomModelRecord) {
	if s.kube == nil || s.cfg.PodNamespace == "" {
		return "", "", "", nil
	}
	var pa struct {
		Metadata struct {
			Annotations map[string]string `json:"annotations"`
		} `json:"metadata"`
	}
	path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
	if err := s.kube.get(ctx, path, &pa); err == nil {
		model := pa.Metadata.Annotations[activeModelAnnotation]
		target := pa.Metadata.Annotations[activeTargetAnnotation]
		reasoning := pa.Metadata.Annotations[reasoningLevelAnnotation]
		var customRecords []CustomModelRecord
		if raw := strings.TrimSpace(pa.Metadata.Annotations[customModelsAnnotation]); raw != "" {
			_ = json.Unmarshal([]byte(raw), &customRecords)
		}
		if servedOK && !served.serves(model, target) && !hasRegisteredCustomModel(customRecords, model, target) {
			model, target = "", ""
		}
		return model, target, reasoning, customRecords
	}
	return "", "", "", nil
}

func hasRegisteredCustomModel(records []CustomModelRecord, model, target string) bool {
	for _, r := range records {
		if (model != "" && r.ID == model) || (target != "" && r.ModelTarget == target) {
			return true
		}
	}
	return false
}

func findCatalogOption(id, target string) (ModelOption, bool) {
	for _, opt := range candidateModelCatalog {
		if opt.ID == id || opt.ModelTarget == target {
			return opt, true
		}
	}
	return ModelOption{}, false
}

func (s *server) getModelsResponse(ctx context.Context, probeAll ...bool) ModelsResponse {
	// Read recorded desired state on PlatformAgent first so all-peer checking
	// knows which model/target/reasoning each LiteLLM replica should be serving.
	desiredModel, desiredTarget, clusterReasoning, customRecords := s.recordedModelAndCustomsAmong(ctx, servedModels{}, false)
	desiredAPIBase := ""
	for i := range customRecords {
		if customRecords[i].ModelTarget == desiredTarget || (desiredTarget == "" && customRecords[i].ID == desiredModel) {
			desiredAPIBase = customRecords[i].APIBase
			break
		}
	}
	served, servedOK, peersSynced, peersTotal := s.readServedModelsAllPeers(ctx, desiredModel, desiredTarget, desiredAPIBase, clusterReasoning)
	activeModel, activeTarget := desiredModel, desiredTarget
	if servedOK && activeModel != "" && !served.serves(activeModel, activeTarget) && !hasRegisteredCustomModel(customRecords, activeModel, activeTarget) {
		activeModel, activeTarget, clusterReasoning = "", "", ""
		// Recompute peer agreement against the gateway's actual default model
		// so a stale annotation dropped after a Helm change does not stick at 0/N.
		if peersTotal > 0 {
			peersSynced = peersTotal
		}
	}
	recorded := activeModel != ""
	activeProvider := ""
	reasoningLevel := clusterReasoning

	modelInUse := s.cfg.ModelName
	candidates := candidateModelCatalog
	modelsSource := modelsSourcePresets
	if servedOK {
		candidates = served.options
		modelsSource = modelsSourceGateway
		if served.inUse.ID != "" {
			modelInUse = served.inUse.ID
		}
	}

	s.model.mu.Lock()
	cachedModel := s.model.value
	s.model.mu.Unlock()
	if servedOK && !served.serves(cachedModel.Name, "") {
		cachedModel = modelInfo{}
	}
	if activeModel == "" && (s.kube != nil || cachedModel.Name == "") && servedOK && served.inUse.ID != "" {
		// Nothing recorded: the preferred model is the model in use, under
		// the same ID the selector lists it by. With a cluster to record
		// on, the name held in memory is no record: the Insights read
		// refreshes it under its display name, which for a nested target
		// is shorter than the ID.
		activeModel = served.inUse.ID
		activeTarget = served.inUse.ModelTarget
		activeProvider = served.inUse.Provider
	}
	if activeModel == "" && cachedModel.Name != "" {
		activeModel = cachedModel.Name
		activeProvider = cachedModel.Provider
		if reasoningLevel == "" {
			reasoningLevel = cachedModel.ReasoningLevel
		}
	}

	// Read live model info from LiteLLM / cached insights model
	liveInfo, _ := s.readModel(ctx)
	if activeModel == "" {
		if liveInfo.Name != "" {
			activeModel = liveInfo.Name
			activeProvider = liveInfo.Provider
			if reasoningLevel == "" {
				reasoningLevel = liveInfo.ReasoningLevel
			}
		} else if s.cfg.AssistModel != "" && s.cfg.AssistModel != defaultAssistModel {
			activeModel = s.cfg.AssistModel
		} else if s.cfg.ModelName != "" {
			activeModel = s.cfg.ModelName
		} else {
			activeModel = defaultGeminiModel
		}
	}
	if activeProvider == "" && recorded {
		// A recorded pick carries no provider. Its own is the start of its
		// target, or the provider of the model the gateway lists under
		// that name; the default alias's provider, read below, is another
		// model's. The presets are no evidence: they assume a provider.
		if p, _, found := strings.Cut(activeTarget, "/"); found {
			activeProvider = p
		} else if servedOK {
			for _, c := range candidates {
				if c.ID == activeModel {
					activeProvider = c.Provider
					break
				}
			}
		}
	}
	if activeProvider == "" {
		activeProvider = liveInfo.Provider
		if activeProvider == "" {
			activeProvider = s.cfg.ModelProvider
			if activeProvider == "" {
				activeProvider = "vertex_ai"
			}
		}
	}
	activeProvider = s.chartProvider(activeProvider)
	if reasoningLevel == "" {
		reasoningLevel = liveInfo.ReasoningLevel
	}

	shouldProbe := len(probeAll) > 0 && probeAll[0]
	verifiedModels := s.catalogModelsWithStatus(ctx, candidates, activeModel, activeTarget, shouldProbe)

	models := make([]ModelOption, len(verifiedModels))
	copy(models, verifiedModels)

	// Merge custom OpenAI-compatible models registered on PlatformAgent (read
	// once above) so they appear immediately in the On-Prem / Open-Weight group
	// even while LiteLLM is rolling out, and build the key-free summary.
	var customSummaries []CustomModelSummary
	if len(customRecords) > 0 {
		customSummaries = make([]CustomModelSummary, 0, len(customRecords))
		existingIdx := make(map[string]int, len(models))
		for i, m := range models {
			existingIdx[m.ID] = i
			if m.ModelTarget != "" {
				existingIdx[m.ModelTarget] = i
			}
		}
		for _, rec := range customRecords {
			name := rec.Name
			if name == "" {
				name = rec.ID
			}
			customSummaries = append(customSummaries, CustomModelSummary{
				ID:          rec.ID,
				Name:        name,
				ModelTarget: rec.ModelTarget,
				APIBase:     rec.APIBase,
				TargetPort:  rec.TargetPort,
				HasAPIKey:   rec.CredentialEnv != "",
			})
			if idx, ok := existingIdx[rec.ID]; ok {
				models[idx].APIBase = rec.APIBase
				models[idx].IsCustomEndpoint = true
				if rec.Name != "" {
					models[idx].Name = rec.Name
				}
			} else if idx, ok := existingIdx[rec.ModelTarget]; ok {
				models[idx].APIBase = rec.APIBase
				models[idx].IsCustomEndpoint = true
				if rec.Name != "" {
					models[idx].Name = rec.Name
				}
			} else {
				customGemma4 := isGemma4Model(rec.ID, rec.ModelTarget)
				customReasoning := ""
				if customGemma4 {
					customReasoning = defaultGemma4ReasoningLevel
				}
				models = append(models, ModelOption{
					ID:                rec.ID,
					Name:              name,
					Provider:          chartOpenAICompatibleProvider,
					ModelTarget:       rec.ModelTarget,
					APIBase:           rec.APIBase,
					IsCustomEndpoint:  true,
					SupportsReasoning: customGemma4,
					ReasoningLevel:    customReasoning,
					Description:       customModelDescription,
					Verified:          true,
				})
				existingIdx[rec.ID] = len(models) - 1
			}
		}
	}

	foundActive := false
	for i, m := range models {
		if m.ID == activeModel || (activeTarget != "" && m.ModelTarget == activeTarget) {
			foundActive = true
			if s.cfg.LiteLLMURL != "" {
				models[i].Verified = true
			}
			if activeTarget == "" {
				activeTarget = m.ModelTarget
			}
			if activeProvider == "" {
				activeProvider = m.Provider
			}
			if reasoningLevel == "" {
				reasoningLevel = m.ReasoningLevel
			}
			break
		}
	}

	if !foundActive && activeModel != "" {
		if activeTarget == "" {
			activeTarget = s.gatewayProvider(activeProvider) + "/" + activeModel
		}
		catOpt, found := findCatalogOption(activeModel, activeTarget)
		name := activeModel
		desc := "Active custom model"
		supports := strings.Contains(strings.ToLower(activeModel), geminiModelMarker) || isGemma4Model(activeModel, activeTarget)
		catReasoning := reasoningLevel
		if found {
			name = catOpt.Name
			desc = catOpt.Description
			supports = catOpt.SupportsReasoning
			if catReasoning == "" {
				catReasoning = catOpt.ReasoningLevel
			}
		}
		if catReasoning == "" && supports {
			if isGemma4Model(activeModel, activeTarget) {
				catReasoning = defaultGemma4ReasoningLevel
			} else {
				catReasoning = defaultGeminiReasoningLevel
			}
		}
		probeCache.mu.RLock()
		customVerified := probeCache.tested[activeTarget] || s.cfg.LiteLLMURL != ""
		probeCache.mu.RUnlock()
		customOpt := ModelOption{
			ID:                activeModel,
			Name:              name,
			Provider:          activeProvider,
			ModelTarget:       activeTarget,
			SupportsReasoning: supports,
			ReasoningLevel:    catReasoning,
			Verified:          customVerified,
			Description:       desc,
		}
		models = append([]ModelOption{customOpt}, models...)
		if reasoningLevel == "" {
			reasoningLevel = catReasoning
		}
	}

	if activeTarget == "" {
		activeTarget = s.gatewayProvider(activeProvider) + "/" + activeModel
	}
	var activeCustom *CustomModelRecord
	for i := range customRecords {
		if customRecords[i].ModelTarget == activeTarget || (activeTarget == "" && customRecords[i].ID == activeModel) {
			activeCustom = &customRecords[i]
			break
		}
	}
	activeAPIBase := ""
	activeTargetPort := 0
	if activeCustom != nil {
		activeProvider = chartOpenAICompatibleProvider
		activeAPIBase = activeCustom.APIBase
		activeTargetPort = activeCustom.TargetPort
	}
	if reasoningLevel == "" && activeCustom == nil && !isCustomOpenAIEndpoint(activeProvider, activeAPIBase) {
		reasoningLevel = defaultGeminiReasoningLevel
	} else if reasoningLevel == "" && isGemma4Model(activeModel, activeTarget) {
		reasoningLevel = defaultGemma4ReasoningLevel
	}

	liveSwitchSupported := s.kube != nil && s.cfg.PodNamespace != "" && s.cfg.LiteLLMURL != ""
	switchStatus := computeSwitchStatus(liveSwitchSupported, activeModel, activeTarget, activeAPIBase, clusterReasoning, modelInUse, served, peersSynced, peersTotal)

	var modelHealth *modelHealthStatus
	if s.cfg.LiteLLMURL != "" {
		mh := s.currentModelHealth()
		modelHealth = &mh
	}

	return ModelsResponse{
		ActiveModel:         activeModel,
		ActiveProvider:      activeProvider,
		ActiveTarget:        activeTarget,
		ModelInUse:          modelInUse,
		LiveSwitchSupported: liveSwitchSupported,
		SwitchStatus:        switchStatus,
		PeersSynced:         peersSynced,
		PeersTotal:          peersTotal,
		ModelHealth:         modelHealth,
		ReasoningLevel:      reasoningLevel,
		HelmValuesYAML:      generateModelHelmValuesYAMLWithEndpoint(activeModel, activeProvider, activeTarget, reasoningLevel, activeAPIBase, activeTargetPort),
		ModelsSource:        modelsSource,
		Models:              models,
		CustomModels:        customSummaries,
	}
}

func computeSwitchStatus(liveSwitchSupported bool, activeModel, activeTarget, activeAPIBase, desiredReasoning, modelInUse string, served servedModels, peersSynced, peersTotal int) string {
	if activeModel == "" || modelInUse == "" {
		return ""
	}
	inUse := served.inUse
	synced := activeModel == modelInUse
	if synced && peersTotal > 0 && peersSynced < peersTotal {
		synced = false
	}
	if synced && activeTarget != "" && inUse.ModelTarget != "" && activeTarget != inUse.ModelTarget {
		synced = false
	}
	if synced && activeAPIBase != "" && inUse.APIBase != "" && activeAPIBase != inUse.APIBase {
		synced = false
	}
	if synced && !reasoningMatches(desiredReasoning, served) {
		synced = false
	}
	if synced {
		return switchStatusSynced
	}
	if liveSwitchSupported {
		return switchStatusReconciling
	}
	return switchStatusManual
}

func (s *server) handleModelsGet(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), modelsTimeout)
	defer cancel()

	probeAll := r.URL.Query().Get("probe") == "1" || strings.EqualFold(r.URL.Query().Get("probe"), "true")
	resp := s.getModelsResponse(ctx, probeAll)
	writeJSON(w, http.StatusOK, resp)
}

func (s *server) handleModelsTest(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req ModelSelectRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}
	modelID := strings.TrimSpace(req.Model)
	target := strings.TrimSpace(req.ModelTarget)
	if modelID == "" && target == "" {
		writeError(w, http.StatusBadRequest, "missing_target", "Model name or model_target is required.")
		return
	}
	if modelID != "" && !validModelTokenPattern.MatchString(modelID) {
		writeError(w, http.StatusBadRequest, "invalid_model", "Model name contains invalid characters.")
		return
	}
	if target != "" && !validModelTokenPattern.MatchString(target) {
		writeError(w, http.StatusBadRequest, "invalid_target", "Model target contains invalid characters.")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), modelsTimeout)
	defer cancel()
	if err := s.testModel(ctx, modelID, target); err != nil {
		writeJSON(w, http.StatusOK, map[string]any{
			"model":    modelID,
			"target":   target,
			"verified": false,
			"error":    err.Error(),
		})
		return
	}
	if target != "" {
		probeCache.mu.Lock()
		probeCache.tested[target] = true
		probeCache.mu.Unlock()
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"model":    modelID,
		"target":   target,
		"verified": true,
	})
}

func (s *server) handleModelsPost(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBodyBytes)
	var req ModelSelectRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_json", "Request body is not valid JSON.")
		return
	}

	reqReasoning := strings.ToLower(strings.TrimSpace(req.ReasoningLevel))
	if reqReasoning != "" && !allowedReasoningLevels[reqReasoning] {
		writeError(w, http.StatusBadRequest, "invalid_reasoning_level",
			"Invalid reasoning level. Allowed values: dynamic, high, medium, low, off.")
		return
	}

	modelID := strings.TrimSpace(req.Model)
	if modelID == "" && reqReasoning == "" {
		writeError(w, http.StatusBadRequest, "invalid_request", "Either model or reasoning_level must be specified.")
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), modelsTimeout)
	defer cancel()

	// Resolve the current active model. Only a request with a reasoning
	// level reads it, so a plain pick skips the gateway and cluster reads.
	activeModel := ""
	if reqReasoning != "" {
		activeModel, _, _ = s.getActiveModelFromCluster(ctx)
		if activeModel == "" {
			s.model.mu.Lock()
			activeModel = s.model.value.Name
			s.model.mu.Unlock()
		}
		if activeModel == "" {
			activeModel = s.cfg.AssistModel
			if activeModel == "" || activeModel == defaultAssistModel {
				activeModel = s.cfg.ModelName
			}
			if activeModel == "" {
				activeModel = defaultGeminiModel
			}
		}
	}

	// If model is omitted or is unchanged and reasoning level is specified, update reasoning level in-place
	if (modelID == "" || modelID == activeModel) && reqReasoning != "" {
		modelID = activeModel

		if s.kube != nil && s.cfg.PodNamespace != "" {
			patch := map[string]any{
				"metadata": map[string]any{
					"annotations": map[string]string{
						reasoningLevelAnnotation: reqReasoning,
					},
				},
			}
			path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
			if _, err := s.kube.doJSON(ctx, http.MethodPatch, path, patch, nil); err != nil {
				log.Printf(logPrefix+"could not persist %s on PlatformAgent: %v", reasoningLevelAnnotation, err)
				writeError(w, http.StatusInternalServerError, "persist_failed", fmt.Sprintf("Failed to update PlatformAgent annotations: %v", err))
				return
			}
		}

		s.model.mu.Lock()
		s.model.value.ReasoningLevel = reqReasoning
		s.model.readAt = time.Time{}
		s.model.mu.Unlock()
		if s.kube != nil && s.cfg.PodNamespace != "" && s.cfg.LiteLLMURL != "" {
			s.markModelSwitchStarted(modelID)
		}

		resp := s.getModelsResponse(ctx)
		resp.ReasoningLevel = reqReasoning
		writeJSON(w, http.StatusOK, resp)
		return
	}

	if !validModelTokenPattern.MatchString(modelID) {
		writeError(w, http.StatusBadRequest, "invalid_model", "Model name contains invalid characters.")
		return
	}

	provider := strings.TrimSpace(req.Provider)
	if provider != "" && !validModelTokenPattern.MatchString(provider) {
		writeError(w, http.StatusBadRequest, "invalid_provider", "Provider name contains invalid characters.")
		return
	}
	target := strings.TrimSpace(req.ModelTarget)
	if target != "" && !validModelTokenPattern.MatchString(target) {
		writeError(w, http.StatusBadRequest, "invalid_target", "Model target contains invalid characters.")
		return
	}
	reasoningLevel := reqReasoning
	supportsReasoning := false

	// Resolve against candidate catalog if not fully specified
	for _, opt := range candidateModelCatalog {
		if opt.ID == modelID || opt.ModelTarget == target {
			if provider == "" {
				provider = opt.Provider
			}
			if target == "" {
				target = opt.ModelTarget
			}
			supportsReasoning = opt.SupportsReasoning
			if reasoningLevel == "" {
				reasoningLevel = opt.ReasoningLevel
			}
			break
		}
	}

	if provider == "" {
		if strings.Contains(modelID, "/") {
			parts := strings.SplitN(modelID, "/", 2)
			provider = parts[0]
			modelID = parts[1]
			target = provider + "/" + modelID
		} else {
			provider = "vertex_ai"
		}
	}
	if target == "" {
		target = s.gatewayProvider(provider) + "/" + modelID
	}
	provider = s.chartProvider(provider)
	if !validModelTokenPattern.MatchString(modelID) || !validModelTokenPattern.MatchString(provider) || !validModelTokenPattern.MatchString(target) {
		writeError(w, http.StatusBadRequest, "invalid_model", "Model, provider, or target contains invalid characters.")
		return
	}
	if !supportsReasoning && (strings.Contains(strings.ToLower(modelID), geminiModelMarker) || isGemma4Model(modelID, target)) {
		supportsReasoning = true
	}
	if supportsReasoning && reasoningLevel == "" {
		if isGemma4Model(modelID, target) {
			reasoningLevel = defaultGemma4ReasoningLevel
		} else {
			reasoningLevel = defaultGeminiReasoningLevel
		}
	}

	// Pre-flight check when an inference gateway is configured
	if s.cfg.LiteLLMURL != "" {
		if err := s.testModel(ctx, modelID, target); err != nil {
			log.Printf(logPrefix+"model pre-flight test failed for %s (%s): %v", modelID, target, err)
			writeJSON(w, http.StatusUnprocessableEntity, modelTestFailedResponse{
				Error:          modelTestFailedCode,
				Detail:         fmt.Sprintf("Pre-flight check failed: model %s (%s) did not respond successfully in this environment: %v. Active model was not changed.", modelID, target, err),
				Model:          modelID,
				Target:         target,
				Reason:         err.Error(),
				HelmValuesYAML: generateModelHelmValuesYAML(modelID, provider, target, reasoningLevel),
			})
			return
		}
		probeCache.mu.Lock()
		probeCache.tested[target] = true
		probeCache.mu.Unlock()
	}

	// Record model selection on PlatformAgent annotations. Always include
	// reasoningLevelAnnotation (empty when switching to a non-reasoning or
	// custom model) so a prior explicit reasoning level does not linger.
	if s.kube != nil && s.cfg.PodNamespace != "" {
		annotations := map[string]string{
			activeModelAnnotation:    modelID,
			activeTargetAnnotation:   target,
			reasoningLevelAnnotation: reasoningLevel,
		}
		patch := map[string]any{
			"metadata": map[string]any{
				"annotations": annotations,
			},
		}
		path := fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName)
		if _, err := s.kube.doJSON(ctx, http.MethodPatch, path, patch, nil); err != nil {
			log.Printf(logPrefix+"could not persist annotations on PlatformAgent: %v", err)
			writeError(w, http.StatusInternalServerError, "persist_failed", fmt.Sprintf("Failed to update PlatformAgent annotations: %v", err))
			return
		}
	}

	// Invalidate the cached insights model and mark model health as switching so
	// subsequent polls report the live rollout state rather than stale data.
	s.model.mu.Lock()
	s.model.value = modelInfo{
		Name:           modelID,
		Provider:       provider,
		ReasoningLevel: reasoningLevel,
	}
	s.model.readAt = time.Time{}
	s.model.mu.Unlock()
	if s.kube != nil && s.cfg.PodNamespace != "" && s.cfg.LiteLLMURL != "" {
		s.markModelSwitchStarted(modelID)
	}

	current := s.getModelsResponse(ctx)
	writeJSON(w, http.StatusOK, ModelsResponse{
		ActiveModel:         modelID,
		ActiveProvider:      current.ActiveProvider,
		ActiveTarget:        target,
		ModelInUse:          current.ModelInUse,
		LiveSwitchSupported: current.LiveSwitchSupported,
		SwitchStatus:        current.SwitchStatus,
		PeersSynced:         current.PeersSynced,
		PeersTotal:          current.PeersTotal,
		ModelHealth:         current.ModelHealth,
		ReasoningLevel:      reasoningLevel,
		HelmValuesYAML:      current.HelmValuesYAML,
		ModelsSource:        current.ModelsSource,
		Models:              current.Models,
		CustomModels:        current.CustomModels,
	})
}
