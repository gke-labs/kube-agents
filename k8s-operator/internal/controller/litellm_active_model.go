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

package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"net/url"
	"regexp"
	"strings"

	"gopkg.in/yaml.v3"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// Web Console annotations on PlatformAgent that drive live model switching
	// and custom OpenAI-compatible model registration in LiteLLM.
	activeModelAnnotation    = "kubeagents.x-k8s.io/active-model"
	activeTargetAnnotation   = "kubeagents.x-k8s.io/active-model-target"
	reasoningLevelAnnotation = "kubeagents.x-k8s.io/reasoning-level"
	customModelsAnnotation   = "kubeagents.x-k8s.io/custom-models"

	// activeModelConfigHashAnnotation is stamped on Deployment/litellm's pod
	// template whenever live model switching updates litellm-config or custom
	// model credentials, triggering a clean RollingUpdate without clobbering
	// Helm's checksum/config annotation.
	activeModelConfigHashAnnotation = "kubeagents.x-k8s.io/active-model-config-hash"

	// customModelKeysSecretName is the dedicated Secret holding optional API
	// keys for custom OpenAI-compatible endpoints registered from the Web Console.
	customModelKeysSecretName = "litellm-custom-model-keys" // #nosec G101 -- Kubernetes Secret resource name, not a credential

	// customModelKeylessPlaceholder is written as a literal api_key on
	// key-less hosted_vllm entries so LiteLLM never falls back to the
	// install-wide HOSTED_VLLM_API_KEY environment variable.
	customModelKeylessPlaceholder = "no-key" // #nosec G101 -- intentional non-secret placeholder preventing env fallback

	// hermesAgentModelAlias is the secondary LiteLLM alias kept in lockstep
	// with agentModelName ("model-default").
	hermesAgentModelAlias = "hermes-agent"

	// litellmOSVarPrefix is LiteLLM's syntax for reading an api_key from an
	// environment variable at runtime rather than storing it in config.yaml.
	litellmOSVarPrefix = "os.environ/"

	// maxCustomModels bounds the number of custom model entries reconciled
	// from the PlatformAgent annotation.
	maxCustomModels = 20

	reasoningLevelDynamic       = "dynamic"
	reasoningLevelOff           = "off"
	reasoningEffortNone         = "none"
	defaultGemma4ReasoningLevel = "medium"
	gemma4ShortMarker           = "g4-"
	gemma4FullMarker            = "gemma-4"

	// YAML field keys in LiteLLM's config.yaml.
	yamlKeyModelList             = "model_list"
	yamlKeyModelName             = "model_name"
	yamlKeyLitellmParams         = "litellm_params"
	yamlKeyRouterSettings        = "router_settings"
	yamlKeyDefaultLitellmParams  = "default_litellm_params"
	yamlKeyCacheControlInjection = "cache_control_injection_points"
	yamlKeyModel                 = "model"
	yamlKeyAPIBase               = "api_base"
	yamlKeyAPIKey                = "api_key"
	yamlKeySSLVerify             = "ssl_verify"
	yamlKeyMaxTokens             = "max_tokens"
	yamlKeyReasoningEffort       = "reasoning_effort"
	yamlKeyThinking              = "thinking"
	yamlKeyThinkingType          = "type"
	yamlValThinkingEnabled       = "enabled"
	yamlKeyAdditionalDropParam   = "additional_drop_params"
	yamlKeyCacheLocation         = "location"
	yamlKeyCacheRole             = "role"
	yamlKeyCacheIndex            = "index"
	yamlKeyCacheControl          = "control"
	yamlKeyCacheControlType      = "type"
	yamlKeyCacheControlTTL       = "ttl"
	yamlValCacheLocationMessage  = "message"
	yamlValCacheRoleSystem       = "system"
	yamlValCacheTypeEphemeral    = "ephemeral"
	yamlValCacheTTL1h            = "1h"
	yamlValCachePrevTurnIndex    = -3
	yamlValCacheLastMessageIndex = -1

	providerPrefixVertexAI          = "vertex_ai/"
	providerPrefixGemini            = "gemini/"
	providerPrefixAnthropic         = "anthropic/"
	providerPrefixSAP               = "sap/"
	providerPrefixOpenRouter        = "openrouter/"
	providerPrefixHostedVLLM        = "hosted_vllm/"
	claudeModelNamePrefix           = "claude-"
	vertexAnthropicPublishersPrefix = "publishers/anthropic/models/claude-"
	sapAnthropicPrefix              = "anthropic--"
	openRouterAnthropicClaudePrefix = "anthropic/claude-"
	openRouterLatestAliasPrefix     = "~"
	localhostDomainSuffix           = ".localhost"
	schemeHTTP                      = "http"
	schemeHTTPS                     = "https"
	ipv6ZoneDelimiter               = "%"
	clusterServiceLabel             = "svc"
	clusterPodLabel                 = "pod"
	clusterShortHostLabels          = 2
)

var (
	// validActiveModelToken matches the same safe model token characters as
	// a2a/cmd/web-console/models.go's validModelTokenPattern.
	validActiveModelToken = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/@:-]{0,127}$`)

	// validCustomModelEnvName restricts env var names referenced in
	// os.environ/<NAME> so a crafted annotation can never point LiteLLM at an
	// unrelated env var such as LITELLM_MASTER_KEY or OPENAI_API_KEY.
	validCustomModelEnvName = regexp.MustCompile(`^CUSTOM_MODEL_KEY_[A-Z0-9_]{1,80}$`)

	// geminiThinkingModelPattern matches charts/kube-agents/templates/_helpers.tpl.
	geminiThinkingModelPattern = regexp.MustCompile(`^gemini-(2[.]5|[3-9]|(pro|flash|flash-lite)-latest$)`)

	// nonDottedNumericHostPattern catches shorthand numeric IPv4 literals
	// (e.g. 2852039166, 127.1, 0x7f000001) that net.ParseIP rejects as nil
	// but libc getaddrinfo still resolves to loopback or metadata IPs.
	nonDottedNumericHostPattern = regexp.MustCompile(`^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}$`)

	allowedExplicitReasoningEfforts = map[string]bool{
		"low":    true,
		"medium": true,
		"high":   true,
	}

	// carriedLitellmParamKeys are per-endpoint parameters copied onto active
	// aliases when switching to a custom endpoint and cleared when switching away.
	carriedLitellmParamKeys = []string{yamlKeyAPIBase, yamlKeyAPIKey, yamlKeySSLVerify}

	// claudeDroppedSamplingParams matches charts/kube-agents/templates/_helpers.tpl.
	claudeDroppedSamplingParams = []any{"temperature", "top_p", "top_k"}

	blockedCustomEndpointHosts = map[string]bool{
		"localhost":                true,
		"metadata.google.internal": true,
		"metadata.goog":            true,
		"metadata":                 true,
	}
)

// customModelEntry is one self-hosted / on-prem OpenAI-compatible model
// recorded in the PlatformAgent's custom-models annotation. It never holds
// plaintext credentials: CredentialEnv names the env var sourced from
// Secret/litellm-custom-model-keys.
type customModelEntry struct {
	ID            string `json:"id"`
	Name          string `json:"name,omitempty"`
	ModelTarget   string `json:"model_target"`
	APIBase       string `json:"api_base"`
	TargetPort    int    `json:"target_port,omitempty"`
	CredentialEnv string `json:"api_key_env,omitempty"`
	UpdatedAt     string `json:"updated_at,omitempty"`
}

// reconcileLiteLLMActiveModel reconciles the Web Console's live model switching,
// reasoning level, and custom model annotations on PlatformAgent into the
// mounted LiteLLM ConfigMap (config.yaml) and triggers a RollingUpdate of
// Deployment/litellm whenever the effective config or credential revision
// changes.
//
// It preserves all unrelated entries in model_list and unrelated top-level
// LiteLLM settings (general_settings, litellm_settings, and router_settings
// keys other than Claude cache_control_injection_points). When no live
// switching annotations are present, or when Deployment/litellm is absent, it
// is a zero-cost no-op.
func (r *PlatformAgentReconciler) reconcileLiteLLMActiveModel(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	log := logf.FromContext(ctx)
	anns := agent.GetAnnotations()
	if len(anns) == 0 {
		return nil
	}

	activeModel := strings.TrimSpace(anns[activeModelAnnotation])
	activeTarget := strings.TrimSpace(anns[activeTargetAnnotation])
	reasoningLevel := strings.ToLower(strings.TrimSpace(anns[reasoningLevelAnnotation]))
	rawCustomModels := strings.TrimSpace(anns[customModelsAnnotation])

	if activeTarget == "" && rawCustomModels == "" && reasoningLevel == "" {
		return nil
	}

	customModels, err := parseCustomModelsAnnotation(rawCustomModels)
	if err != nil {
		log.Info("ignoring malformed custom-models annotation on PlatformAgent", "error", err)
		customModels = nil
	}
	if activeTarget != "" && !validActiveModelTarget(activeTarget) {
		log.Info("ignoring invalid active-model-target annotation on PlatformAgent", "target", activeTarget)
		activeTarget = ""
		activeModel = ""
	}
	if reasoningLevel != "" && !allowedExplicitReasoningEfforts[reasoningLevel] &&
		reasoningLevel != reasoningLevelDynamic && reasoningLevel != reasoningLevelOff {
		log.Info("ignoring invalid reasoning-level annotation on PlatformAgent", "reasoningLevel", reasoningLevel)
		reasoningLevel = ""
	}
	if activeTarget == "" && len(customModels) == 0 && reasoningLevel == "" {
		return nil
	}

	dep := &appsv1.Deployment{}
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmDeploymentName}, dep); err != nil {
		if errors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("reading LiteLLM Deployment for live model switch: %w", err)
	}

	cm, err := r.mountedLiteLLMConfigMapFromDeployment(ctx, agent.Namespace, dep)
	if err != nil {
		return fmt.Errorf("reading mounted LiteLLM ConfigMap for live model switch: %w", err)
	}
	if cm == nil {
		return nil
	}

	existingYAML := cm.Data[litellmConfigKey]
	if strings.TrimSpace(existingYAML) == "" {
		return nil
	}

	updatedYAML, changed, err := reconcileLiteLLMConfigYAML(existingYAML, activeModel, activeTarget, reasoningLevel, customModels)
	if err != nil {
		log.Info("could not reconcile LiteLLM config.yaml for live model switch; leaving ConfigMap unchanged", "error", err)
		return nil
	}

	if changed {
		cmCopy := cm.DeepCopy()
		if cmCopy.Data == nil {
			cmCopy.Data = map[string]string{}
		}
		cmCopy.Data[litellmConfigKey] = updatedYAML
		if err := r.Update(ctx, cmCopy); err != nil {
			return fmt.Errorf("updating LiteLLM ConfigMap %s for live model switch: %w", cm.Name, err)
		}
	}

	// Build a deterministic hash over the reconciled config plus custom model
	// revision timestamps (so rotating an API key in Secret/litellm-custom-model-keys
	// also triggers a pod reload even when config.yaml bytes stay identical).
	desiredHash := computeActiveModelHash(updatedYAML, customModels)

	depCopy := dep.DeepCopy()
	depChanged := ensureCustomModelEnvVars(depCopy, customModels)
	if depCopy.Spec.Template.Annotations == nil {
		depCopy.Spec.Template.Annotations = map[string]string{}
	}
	if depCopy.Spec.Template.Annotations[activeModelConfigHashAnnotation] != desiredHash {
		depCopy.Spec.Template.Annotations[activeModelConfigHashAnnotation] = desiredHash
		depChanged = true
	}

	if depChanged {
		if err := r.Update(ctx, depCopy); err != nil {
			return fmt.Errorf("updating LiteLLM Deployment for live model switch: %w", err)
		}
		log.Info("reconciled live model switch onto LiteLLM", "activeModel", activeModel, "activeTarget", activeTarget, "reasoningLevel", reasoningLevel, "customModels", len(customModels))
	}
	return nil
}

func (r *PlatformAgentReconciler) mountedLiteLLMConfigMapFromDeployment(ctx context.Context, namespace string, dep *appsv1.Deployment) (*corev1.ConfigMap, error) {
	for _, v := range dep.Spec.Template.Spec.Volumes {
		if v.ConfigMap == nil || !isLiteLLMConfigMapName(v.ConfigMap.Name) {
			continue
		}
		mounted := &corev1.ConfigMap{}
		if err := r.Get(ctx, types.NamespacedName{Namespace: namespace, Name: v.ConfigMap.Name}, mounted); err != nil {
			if errors.IsNotFound(err) {
				continue
			}
			return nil, err
		}
		if _, ok := mounted.Data[litellmConfigKey]; ok {
			return mounted, nil
		}
	}
	return nil, nil
}

func validActiveModelTarget(target string) bool {
	if !validActiveModelToken.MatchString(target) {
		return false
	}
	provider, model, found := strings.Cut(target, inferenceProviderSeparator)
	return found && provider != "" && model != ""
}

func isReservedModelAlias(id string) bool {
	return id == agentModelName || id == hermesAgentModelAlias
}

func isBlockedCustomEndpointIP(ip net.IP) bool {
	if ip == nil {
		return true
	}
	if isMetadataAddress(ip.String()) {
		return true
	}
	return ip.IsLoopback() ||
		ip.IsLinkLocalUnicast() ||
		ip.IsLinkLocalMulticast() ||
		ip.IsMulticast() ||
		ip.IsUnspecified()
}

func isBlockedCustomEndpointSystemHost(host string) bool {
	labels := strings.Split(strings.TrimSuffix(strings.ToLower(host), "."), ".")
	if len(labels) == clusterShortHostLabels && blockedCustomEndpointNamespaces[labels[1]] {
		return true
	}
	for i := 1; i+1 < len(labels); i++ {
		if blockedCustomEndpointNamespaces[labels[i]] && (labels[i+1] == clusterServiceLabel || labels[i+1] == clusterPodLabel) {
			return true
		}
	}
	return false
}

// validCustomModelAPIBase enforces the same SSRF and URL hygiene rules as
// a2a/cmd/web-console/custom_models.go so a direct PlatformAgent annotation
// patch can never point LiteLLM at loopback, link-local/metadata (IPv4 or
// GKE IPv6 fd20:ce::254), zoned IPv6, shorthand numeric IPv4, system-namespace
// services/pods, multicast, or malformed URLs.
func validCustomModelAPIBase(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if strings.ContainsAny(trimmed, "?#") {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" || u.Hostname() == "" || u.User != nil {
		return false
	}
	if u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != schemeHTTP && scheme != schemeHTTPS {
		return false
	}
	rawHost := strings.ToLower(u.Hostname())
	if strings.Contains(rawHost, ipv6ZoneDelimiter) {
		return false
	}
	host := strings.TrimSuffix(rawHost, ".")
	if host == "" || blockedCustomEndpointHosts[host] || strings.HasSuffix(host, localhostDomainSuffix) || isBlockedCustomEndpointSystemHost(host) {
		return false
	}
	if ip := net.ParseIP(host); ip != nil {
		return !isBlockedCustomEndpointIP(ip)
	}
	// Reject non-dotted / shorthand numeric IPv4 literals (e.g. 2852039166, 127.1).
	if nonDottedNumericHostPattern.MatchString(host) {
		return false
	}
	return true
}

func parseCustomModelsAnnotation(raw string) ([]customModelEntry, error) {
	if raw == "" {
		return nil, nil
	}
	var entries []customModelEntry
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		return nil, err
	}
	valid := make([]customModelEntry, 0, len(entries))
	for _, e := range entries {
		e.ID = strings.TrimSpace(e.ID)
		e.Name = strings.TrimSpace(e.Name)
		e.ModelTarget = strings.TrimSpace(e.ModelTarget)
		e.APIBase = strings.TrimRight(strings.TrimSpace(e.APIBase), "/")
		e.CredentialEnv = strings.TrimSpace(e.CredentialEnv)
		if !validActiveModelToken.MatchString(e.ID) || isReservedModelAlias(e.ID) ||
			!validActiveModelTarget(e.ModelTarget) || !strings.HasPrefix(e.ModelTarget, providerPrefixHostedVLLM) ||
			!validCustomModelAPIBase(e.APIBase) {
			continue
		}
		if e.TargetPort != 0 && (e.TargetPort < minTCPPortNumber || e.TargetPort > maxTCPPortNumber) {
			continue
		}
		if e.CredentialEnv != "" && !validCustomModelEnvName.MatchString(e.CredentialEnv) {
			continue
		}
		valid = append(valid, e)
		if len(valid) >= maxCustomModels {
			break
		}
	}
	return valid, nil
}

// reconcileLiteLLMConfigYAML applies custom model registrations, active model
// switches, reasoning-level updates, and Claude cache_control_injection_points
// reconciliation onto config.yaml while preserving all other entries in
// model_list and unrelated top-level settings.
func reconcileLiteLLMConfigYAML(existingYAML, activeModel, activeTarget, reasoningLevel string, customModels []customModelEntry) (string, bool, error) {
	var doc map[string]any
	if err := yaml.Unmarshal([]byte(existingYAML), &doc); err != nil {
		return existingYAML, false, err
	}
	if doc == nil {
		return existingYAML, false, fmt.Errorf("empty LiteLLM config")
	}

	rawList, _ := doc[yamlKeyModelList].([]any)
	entries := make([]map[string]any, 0, len(rawList))
	for _, item := range rawList {
		if m, ok := item.(map[string]any); ok {
			entries = append(entries, m)
		}
	}

	mutated := false

	// 1. Upsert custom models into model_list.
	for _, cm := range customModels {
		if upsertCustomModelEntry(&entries, cm) {
			mutated = true
		}
	}

	// 2. Switch model-default, hermes-agent, and the direct alias if
	// activeTarget is set, or update reasoning level in-place on existing
	// primary/direct entries when only reasoningLevel was changed.
	if activeTarget != "" {
		if activeModel == "" {
			if _, m, found := strings.Cut(activeTarget, inferenceProviderSeparator); found {
				activeModel = m
			} else {
				activeModel = activeTarget
			}
		}

		// Look up any existing entry matching activeTarget so custom
		// api_base / api_key / ssl_verify parameters are carried over.
		sourceParams := findSourceLitellmParams(entries, activeTarget, customModels)
		defaultMaxTokens := findDefaultMaxTokens(entries)

		hasDefault := false
		hasHermes := false
		hasDirect := false
		for _, entry := range entries {
			name, _ := entry[yamlKeyModelName].(string)
			switch name {
			case agentModelName:
				hasDefault = true
				if applyActiveTargetToEntry(entry, activeTarget, reasoningLevel, sourceParams) {
					mutated = true
				}
			case hermesAgentModelAlias:
				hasHermes = true
				if applyActiveTargetToEntry(entry, activeTarget, reasoningLevel, sourceParams) {
					mutated = true
				}
			case activeModel:
				hasDirect = true
				if applyActiveTargetToEntry(entry, activeTarget, reasoningLevel, sourceParams) {
					mutated = true
				}
			}
		}
		if !hasDefault {
			entry := newAliasEntry(agentModelName, activeTarget, reasoningLevel, sourceParams)
			entries = append([]map[string]any{entry}, entries...)
			mutated = true
		}
		if !hasHermes {
			entry := newAliasEntry(hermesAgentModelAlias, activeTarget, reasoningLevel, sourceParams)
			entries = append(entries, entry)
			mutated = true
		}
		if !hasDirect && activeModel != "" && !isReservedModelAlias(activeModel) {
			entry := newAliasEntry(activeModel, activeTarget, reasoningLevel, sourceParams)
			if defaultMaxTokens != nil {
				if p, _ := entry[yamlKeyLitellmParams].(map[string]any); p != nil {
					p[yamlKeyMaxTokens] = defaultMaxTokens
				}
			}
			entries = append(entries, entry)
			mutated = true
		}

		if reconcileClaudeCacheControl(doc, activeTarget) {
			mutated = true
		}
	} else if reasoningLevel != "" {
		var defaultDirectName string
		for _, entry := range entries {
			name, _ := entry[yamlKeyModelName].(string)
			if name == agentModelName {
				if params, _ := entry[yamlKeyLitellmParams].(map[string]any); params != nil {
					if target, _ := params[yamlKeyModel].(string); target != "" {
						if _, m, found := strings.Cut(target, inferenceProviderSeparator); found {
							defaultDirectName = m
						} else {
							defaultDirectName = target
						}
					}
				}
				break
			}
		}
		for _, entry := range entries {
			name, _ := entry[yamlKeyModelName].(string)
			if name != agentModelName && name != hermesAgentModelAlias && (defaultDirectName == "" || name != defaultDirectName) {
				continue
			}
			params, _ := entry[yamlKeyLitellmParams].(map[string]any)
			if params == nil {
				continue
			}
			existingTarget, _ := params[yamlKeyModel].(string)
			if applyReasoningLevelToParams(params, existingTarget, reasoningLevel) {
				mutated = true
			}
		}
	}

	if !mutated {
		return existingYAML, false, nil
	}

	outList := make([]any, len(entries))
	for i, e := range entries {
		outList[i] = e
	}
	doc[yamlKeyModelList] = outList

	encoded, err := yaml.Marshal(doc)
	if err != nil {
		return existingYAML, false, err
	}
	updated := string(encoded)
	return updated, updated != existingYAML, nil
}

func upsertCustomModelEntry(entries *[]map[string]any, cm customModelEntry) bool {
	if isReservedModelAlias(cm.ID) {
		return false
	}
	apiKeyValue := customModelKeylessPlaceholder
	if cm.CredentialEnv != "" {
		apiKeyValue = litellmOSVarPrefix + cm.CredentialEnv
	}
	desiredParams := map[string]any{
		yamlKeyModel:   cm.ModelTarget,
		yamlKeyAPIBase: cm.APIBase,
		yamlKeyAPIKey:  apiKeyValue,
	}

	for _, entry := range *entries {
		name, _ := entry[yamlKeyModelName].(string)
		if name != cm.ID {
			continue
		}
		params, _ := entry[yamlKeyLitellmParams].(map[string]any)
		// Never overwrite an existing non-hosted_vllm built-in model entry.
		if params != nil {
			if existingModel, _ := params[yamlKeyModel].(string); existingModel != "" && !strings.HasPrefix(existingModel, providerPrefixHostedVLLM) {
				return false
			}
		}
		if params == nil {
			params = map[string]any{}
			entry[yamlKeyLitellmParams] = params
		}
		changed := false
		if params[yamlKeyModel] != desiredParams[yamlKeyModel] {
			params[yamlKeyModel] = desiredParams[yamlKeyModel]
			changed = true
		}
		if params[yamlKeyAPIBase] != desiredParams[yamlKeyAPIBase] {
			params[yamlKeyAPIBase] = desiredParams[yamlKeyAPIBase]
			changed = true
		}
		if params[yamlKeyAPIKey] != desiredParams[yamlKeyAPIKey] {
			params[yamlKeyAPIKey] = desiredParams[yamlKeyAPIKey]
			changed = true
		}
		return changed
	}

	*entries = append(*entries, map[string]any{
		yamlKeyModelName:     cm.ID,
		yamlKeyLitellmParams: desiredParams,
	})
	return true
}

func findSourceLitellmParams(entries []map[string]any, activeTarget string, customModels []customModelEntry) map[string]any {
	for _, cm := range customModels {
		if cm.ModelTarget == activeTarget {
			apiKeyValue := customModelKeylessPlaceholder
			if cm.CredentialEnv != "" {
				apiKeyValue = litellmOSVarPrefix + cm.CredentialEnv
			}
			return map[string]any{
				yamlKeyAPIBase: cm.APIBase,
				yamlKeyAPIKey:  apiKeyValue,
			}
		}
	}
	for _, entry := range entries {
		name, _ := entry[yamlKeyModelName].(string)
		if isReservedModelAlias(name) {
			continue
		}
		params, _ := entry[yamlKeyLitellmParams].(map[string]any)
		if params == nil {
			continue
		}
		model, _ := params[yamlKeyModel].(string)
		if model == activeTarget {
			copied := map[string]any{}
			for _, k := range carriedLitellmParamKeys {
				if v, ok := params[k]; ok {
					copied[k] = v
				}
			}
			return copied
		}
	}
	// Preserve install-wide endpoint settings (api_base / ssl_verify, such as
	// a custom Vertex universeDomain or Helm-configured openai_compatible
	// server) when switching between models on the same provider.
	activeProvider, _, _ := strings.Cut(activeTarget, inferenceProviderSeparator)
	for _, entry := range entries {
		name, _ := entry[yamlKeyModelName].(string)
		if name != agentModelName {
			continue
		}
		params, _ := entry[yamlKeyLitellmParams].(map[string]any)
		if params == nil {
			break
		}
		curModel, _ := params[yamlKeyModel].(string)
		curProvider, _, _ := strings.Cut(curModel, inferenceProviderSeparator)
		if curProvider != "" && curProvider == activeProvider {
			copied := map[string]any{}
			for _, k := range []string{yamlKeyAPIBase, yamlKeySSLVerify} {
				if v, ok := params[k]; ok {
					copied[k] = v
				}
			}
			if len(copied) > 0 {
				return copied
			}
		}
		break
	}
	return nil
}

func findDefaultMaxTokens(entries []map[string]any) any {
	for _, entry := range entries {
		name, _ := entry[yamlKeyModelName].(string)
		if name != agentModelName {
			continue
		}
		if params, _ := entry[yamlKeyLitellmParams].(map[string]any); params != nil {
			if v, ok := params[yamlKeyMaxTokens]; ok {
				return v
			}
		}
		break
	}
	return nil
}

func isGeminiThinkingTarget(target string) bool {
	if !strings.HasPrefix(target, providerPrefixVertexAI) && !strings.HasPrefix(target, providerPrefixGemini) {
		return false
	}
	baseName := target
	if idx := strings.LastIndex(target, inferenceProviderSeparator); idx >= 0 {
		baseName = target[idx+1:]
	}
	return geminiThinkingModelPattern.MatchString(baseName)
}

func isVertexClaudeTarget(target string) bool {
	if !strings.HasPrefix(target, providerPrefixVertexAI) {
		return false
	}
	model := strings.TrimPrefix(target, providerPrefixVertexAI)
	return strings.HasPrefix(model, claudeModelNamePrefix) || strings.HasPrefix(model, vertexAnthropicPublishersPrefix)
}

func isClaudeDropTarget(target string) bool {
	if strings.HasPrefix(target, providerPrefixAnthropic) || isVertexClaudeTarget(target) {
		return true
	}
	if strings.HasPrefix(target, providerPrefixSAP) {
		return strings.HasPrefix(strings.TrimPrefix(target, providerPrefixSAP), sapAnthropicPrefix)
	}
	return false
}

func isClaudeCacheTarget(target string) bool {
	if strings.HasPrefix(target, providerPrefixAnthropic) || isVertexClaudeTarget(target) {
		return true
	}
	if strings.HasPrefix(target, providerPrefixOpenRouter) {
		model := strings.TrimPrefix(strings.TrimPrefix(target, providerPrefixOpenRouter), openRouterLatestAliasPrefix)
		return strings.HasPrefix(model, openRouterAnthropicClaudePrefix)
	}
	return false
}

// reconcileClaudeCacheControl keeps router_settings.default_litellm_params.cache_control_injection_points
// in step with whether activeTarget is a Claude cache target (mirroring
// charts/kube-agents/templates/_helpers.tpl), so switching from Claude to
// Gemini never leaves cache_control markers that break Vertex Gemini requests.
func reconcileClaudeCacheControl(doc map[string]any, activeTarget string) bool {
	wantCache := isClaudeCacheTarget(activeTarget)
	rs, _ := doc[yamlKeyRouterSettings].(map[string]any)
	if !wantCache {
		if rs == nil {
			return false
		}
		dlp, _ := rs[yamlKeyDefaultLitellmParams].(map[string]any)
		if dlp == nil {
			return false
		}
		if _, exists := dlp[yamlKeyCacheControlInjection]; !exists {
			return false
		}
		delete(dlp, yamlKeyCacheControlInjection)
		if len(dlp) == 0 {
			delete(rs, yamlKeyDefaultLitellmParams)
		}
		if len(rs) == 0 {
			delete(doc, yamlKeyRouterSettings)
		}
		return true
	}

	if rs == nil {
		rs = map[string]any{}
		doc[yamlKeyRouterSettings] = rs
	}
	dlp, _ := rs[yamlKeyDefaultLitellmParams].(map[string]any)
	if dlp == nil {
		dlp = map[string]any{}
		rs[yamlKeyDefaultLitellmParams] = dlp
	}
	if _, exists := dlp[yamlKeyCacheControlInjection]; exists {
		return false
	}
	dlp[yamlKeyCacheControlInjection] = []any{
		map[string]any{
			yamlKeyCacheLocation: yamlValCacheLocationMessage,
			yamlKeyCacheRole:     yamlValCacheRoleSystem,
			yamlKeyCacheControl: map[string]any{
				yamlKeyCacheControlType: yamlValCacheTypeEphemeral,
				yamlKeyCacheControlTTL:  yamlValCacheTTL1h,
			},
		},
		map[string]any{yamlKeyCacheLocation: yamlValCacheLocationMessage, yamlKeyCacheIndex: yamlValCachePrevTurnIndex},
		map[string]any{yamlKeyCacheLocation: yamlValCacheLocationMessage, yamlKeyCacheIndex: yamlValCacheLastMessageIndex},
	}
	return true
}

func isGemma4ThinkingTarget(target string) bool {
	baseName := target
	if idx := strings.LastIndex(target, inferenceProviderSeparator); idx >= 0 {
		baseName = target[idx+1:]
	}
	lower := strings.ToLower(baseName)
	return strings.HasPrefix(lower, gemma4ShortMarker) || strings.Contains(lower, gemma4FullMarker)
}

func applyReasoningLevelToParams(params map[string]any, target, reasoningLevel string) bool {
	changed := false
	isGemini := isGeminiThinkingTarget(target)
	isGemma4 := isGemma4ThinkingTarget(target)

	if isGemma4 {
		if _, hasThinking := params[yamlKeyThinking]; hasThinking {
			delete(params, yamlKeyThinking)
			changed = true
		}
		desiredEffort := defaultGemma4ReasoningLevel
		switch {
		case allowedExplicitReasoningEfforts[reasoningLevel]:
			desiredEffort = reasoningLevel
		case reasoningLevel == reasoningLevelOff:
			desiredEffort = reasoningEffortNone
		}
		if params[yamlKeyReasoningEffort] != desiredEffort {
			params[yamlKeyReasoningEffort] = desiredEffort
			changed = true
		}
		return changed
	}

	if !isGemini {
		if _, hasThinking := params[yamlKeyThinking]; hasThinking {
			delete(params, yamlKeyThinking)
			changed = true
		}
		if _, hasEffort := params[yamlKeyReasoningEffort]; hasEffort {
			delete(params, yamlKeyReasoningEffort)
			changed = true
		}
		return changed
	}

	switch {
	case allowedExplicitReasoningEfforts[reasoningLevel]:
		if params[yamlKeyReasoningEffort] != reasoningLevel {
			params[yamlKeyReasoningEffort] = reasoningLevel
			changed = true
		}
		if _, hasThinking := params[yamlKeyThinking]; hasThinking {
			delete(params, yamlKeyThinking)
			changed = true
		}
	case reasoningLevel == reasoningLevelOff:
		if _, hasEffort := params[yamlKeyReasoningEffort]; hasEffort {
			delete(params, yamlKeyReasoningEffort)
			changed = true
		}
		if _, hasThinking := params[yamlKeyThinking]; hasThinking {
			delete(params, yamlKeyThinking)
			changed = true
		}
	case reasoningLevel == reasoningLevelDynamic || reasoningLevel == "":
		if _, hasEffort := params[yamlKeyReasoningEffort]; hasEffort {
			delete(params, yamlKeyReasoningEffort)
			changed = true
		}
		if !hasThinkingEnabled(params) {
			params[yamlKeyThinking] = map[string]any{yamlKeyThinkingType: yamlValThinkingEnabled}
			changed = true
		}
	}
	return changed
}

func hasThinkingEnabled(params map[string]any) bool {
	tm, ok := params[yamlKeyThinking].(map[string]any)
	if !ok {
		return false
	}
	v, _ := tm[yamlKeyThinkingType].(string)
	return v == yamlValThinkingEnabled
}

func applyActiveTargetToEntry(entry map[string]any, activeTarget, reasoningLevel string, sourceParams map[string]any) bool {
	params, _ := entry[yamlKeyLitellmParams].(map[string]any)
	if params == nil {
		params = map[string]any{}
		entry[yamlKeyLitellmParams] = params
	}
	changed := false

	if params[yamlKeyModel] != activeTarget {
		params[yamlKeyModel] = activeTarget
		changed = true
	}

	for _, k := range carriedLitellmParamKeys {
		if v, ok := sourceParams[k]; ok {
			if params[k] != v {
				params[k] = v
				changed = true
			}
		} else if _, exists := params[k]; exists {
			delete(params, k)
			changed = true
		}
	}

	if applyReasoningLevelToParams(params, activeTarget, reasoningLevel) {
		changed = true
	}

	// Reconcile Claude sampling parameter drops when switching to/from Claude.
	if isClaudeDropTarget(activeTarget) {
		if _, hasDrop := params[yamlKeyAdditionalDropParam]; !hasDrop {
			params[yamlKeyAdditionalDropParam] = append([]any(nil), claudeDroppedSamplingParams...)
			changed = true
		}
	} else if _, hasDrop := params[yamlKeyAdditionalDropParam]; hasDrop {
		delete(params, yamlKeyAdditionalDropParam)
		changed = true
	}

	return changed
}

func newAliasEntry(alias, activeTarget, reasoningLevel string, sourceParams map[string]any) map[string]any {
	entry := map[string]any{
		yamlKeyModelName:     alias,
		yamlKeyLitellmParams: map[string]any{},
	}
	applyActiveTargetToEntry(entry, activeTarget, reasoningLevel, sourceParams)
	return entry
}

func computeActiveModelHash(configYAML string, customModels []customModelEntry) string {
	h := sha256.New()
	_, _ = h.Write([]byte(configYAML))
	for _, cm := range customModels {
		_, _ = h.Write([]byte("\n" + cm.ID + "|" + cm.CredentialEnv + "|" + cm.UpdatedAt))
	}
	return hex.EncodeToString(h.Sum(nil))
}

// ensureCustomModelEnvVars attaches optional secretKeyRef env vars from
// Secret/litellm-custom-model-keys onto Deployment/litellm's gateway container
// for every custom model that names a credential env var.
func ensureCustomModelEnvVars(dep *appsv1.Deployment, customModels []customModelEntry) bool {
	if len(customModels) == 0 {
		return false
	}
	var targetContainer *corev1.Container
	for i := range dep.Spec.Template.Spec.Containers {
		if dep.Spec.Template.Spec.Containers[i].Name == litellmContainerName {
			targetContainer = &dep.Spec.Template.Spec.Containers[i]
			break
		}
	}
	if targetContainer == nil && len(dep.Spec.Template.Spec.Containers) > 0 {
		targetContainer = &dep.Spec.Template.Spec.Containers[0]
	}
	if targetContainer == nil {
		return false
	}

	existing := make(map[string]int, len(targetContainer.Env))
	for i, e := range targetContainer.Env {
		existing[e.Name] = i
	}

	optionalTrue := true
	changed := false
	for _, cm := range customModels {
		if cm.CredentialEnv == "" {
			continue
		}
		desired := corev1.EnvVar{
			Name: cm.CredentialEnv,
			ValueFrom: &corev1.EnvVarSource{
				SecretKeyRef: &corev1.SecretKeySelector{
					LocalObjectReference: corev1.LocalObjectReference{Name: customModelKeysSecretName},
					Key:                  cm.CredentialEnv,
					Optional:             &optionalTrue,
				},
			},
		}
		if idx, ok := existing[cm.CredentialEnv]; ok {
			cur := targetContainer.Env[idx]
			if cur.Value == "" && cur.ValueFrom != nil && cur.ValueFrom.SecretKeyRef != nil &&
				cur.ValueFrom.SecretKeyRef.Name == customModelKeysSecretName &&
				cur.ValueFrom.SecretKeyRef.Key == cm.CredentialEnv &&
				cur.ValueFrom.SecretKeyRef.Optional != nil && *cur.ValueFrom.SecretKeyRef.Optional {
				continue
			}
			targetContainer.Env[idx] = desired
			changed = true
		} else {
			targetContainer.Env = append(targetContainer.Env, desired)
			existing[cm.CredentialEnv] = len(targetContainer.Env) - 1
			changed = true
		}
	}
	return changed
}
