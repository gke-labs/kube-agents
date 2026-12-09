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
	customModelKeysSecretName = "litellm-custom-model-keys"

	// hermesAgentModelAlias is the secondary LiteLLM alias kept in lockstep
	// with agentModelName ("model-default").
	hermesAgentModelAlias = "hermes-agent"

	// litellmOSVarPrefix is LiteLLM's syntax for reading an api_key from an
	// environment variable at runtime rather than storing it in config.yaml.
	litellmOSVarPrefix = "os.environ/"

	// maxCustomModels bounds the number of custom model entries reconciled
	// from the PlatformAgent annotation.
	maxCustomModels = 20

	reasoningLevelDynamic = "dynamic"
	reasoningLevelOff     = "off"
)

var (
	// validActiveModelToken matches the same safe model token characters as
	// a2a/cmd/web-console/models.go's validModelTokenPattern.
	validActiveModelToken = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/@:-]{0,127}$`)

	// validCustomModelEnvName restricts env var names referenced in
	// os.environ/<NAME> so a crafted annotation can never point LiteLLM at an
	// unrelated env var such as LITELLM_MASTER_KEY or OPENAI_API_KEY.
	validCustomModelEnvName = regexp.MustCompile(`^CUSTOM_MODEL_KEY_[A-Z0-9_]{1,80}$`)

	allowedExplicitReasoningEfforts = map[string]bool{
		"low":    true,
		"medium": true,
		"high":   true,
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
	CredentialEnv string `json:"api_key_env,omitempty"`
	UpdatedAt     string `json:"updated_at,omitempty"`
}

// reconcileLiteLLMActiveModel reconciles the Web Console's live model switching
// and custom model annotations on PlatformAgent into the mounted LiteLLM
// ConfigMap (config.yaml) and triggers a RollingUpdate of Deployment/litellm
// whenever the effective config or credential revision changes.
//
// It preserves all unrelated entries in model_list and all top-level LiteLLM
// settings (general_settings, router_settings, litellm_settings). When no live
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

	if activeTarget == "" && rawCustomModels == "" {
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
	if activeTarget == "" && len(customModels) == 0 {
		return nil
	}

	dep := &appsv1.Deployment{}
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmDeploymentName}, dep); err != nil {
		if errors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("reading LiteLLM Deployment for live model switch: %w", err)
	}

	cm, deployed, err := r.mountedLiteLLMConfigMap(ctx, agent.Namespace)
	if err != nil {
		return fmt.Errorf("reading mounted LiteLLM ConfigMap for live model switch: %w", err)
	}
	if !deployed || cm == nil {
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
		log.Info("reconciled live model switch onto LiteLLM", "activeModel", activeModel, "activeTarget", activeTarget, "customModels", len(customModels))
	}
	return nil
}

func validActiveModelTarget(target string) bool {
	if !validActiveModelToken.MatchString(target) {
		return false
	}
	provider, model, found := strings.Cut(target, inferenceProviderSeparator)
	return found && provider != "" && model != ""
}

func validCustomModelAPIBase(raw string) bool {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.Host == "" || u.User != nil {
		return false
	}
	scheme := strings.ToLower(u.Scheme)
	return scheme == "http" || scheme == "https"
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
		if !validActiveModelToken.MatchString(e.ID) || !validActiveModelTarget(e.ModelTarget) || !validCustomModelAPIBase(e.APIBase) {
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

// reconcileLiteLLMConfigYAML applies custom model registrations and the active
// model/reasoning switch onto config.yaml while preserving all other entries in
// model_list and all top-level settings.
func reconcileLiteLLMConfigYAML(existingYAML, activeModel, activeTarget, reasoningLevel string, customModels []customModelEntry) (string, bool, error) {
	var doc map[string]any
	if err := yaml.Unmarshal([]byte(existingYAML), &doc); err != nil {
		return existingYAML, false, err
	}
	if doc == nil {
		return existingYAML, false, fmt.Errorf("empty LiteLLM config")
	}

	rawList, _ := doc["model_list"].([]any)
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

	// 2. Switch model-default and hermes-agent if activeTarget is set.
	if activeTarget != "" {
		if activeModel == "" {
			if _, m, found := strings.Cut(activeTarget, inferenceProviderSeparator); found {
				activeModel = m
			} else {
				activeModel = activeTarget
			}
		}

		// Look up any existing entry matching activeTarget (or activeModel) so
		// custom api_base / api_key / ssl_verify parameters are carried over.
		sourceParams := findSourceLitellmParams(entries, activeModel, activeTarget, customModels)

		hasDefault := false
		hasHermes := false
		hasDirect := false
		for _, entry := range entries {
			name, _ := entry["model_name"].(string)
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
		if !hasDirect && activeModel != "" && activeModel != agentModelName && activeModel != hermesAgentModelAlias {
			entry := newAliasEntry(activeModel, activeTarget, reasoningLevel, sourceParams)
			entries = append(entries, entry)
			mutated = true
		}
	}

	if !mutated {
		return existingYAML, false, nil
	}

	outList := make([]any, len(entries))
	for i, e := range entries {
		outList[i] = e
	}
	doc["model_list"] = outList

	encoded, err := yaml.Marshal(doc)
	if err != nil {
		return existingYAML, false, err
	}
	updated := string(encoded)
	return updated, updated != existingYAML, nil
}

func upsertCustomModelEntry(entries *[]map[string]any, cm customModelEntry) bool {
	desiredParams := map[string]any{
		"model":    cm.ModelTarget,
		"api_base": cm.APIBase,
	}
	if cm.CredentialEnv != "" {
		desiredParams["api_key"] = litellmOSVarPrefix + cm.CredentialEnv
	}

	for _, entry := range *entries {
		name, _ := entry["model_name"].(string)
		if name != cm.ID {
			continue
		}
		params, _ := entry["litellm_params"].(map[string]any)
		if params == nil {
			params = map[string]any{}
			entry["litellm_params"] = params
		}
		changed := false
		if params["model"] != desiredParams["model"] {
			params["model"] = desiredParams["model"]
			changed = true
		}
		if params["api_base"] != desiredParams["api_base"] {
			params["api_base"] = desiredParams["api_base"]
			changed = true
		}
		if desiredKey, ok := desiredParams["api_key"]; ok {
			if params["api_key"] != desiredKey {
				params["api_key"] = desiredKey
				changed = true
			}
		} else if _, hadKey := params["api_key"]; hadKey {
			delete(params, "api_key")
			changed = true
		}
		return changed
	}

	*entries = append(*entries, map[string]any{
		"model_name":     cm.ID,
		"litellm_params": desiredParams,
	})
	return true
}

func findSourceLitellmParams(entries []map[string]any, activeModel, activeTarget string, customModels []customModelEntry) map[string]any {
	for _, cm := range customModels {
		if cm.ModelTarget == activeTarget || cm.ID == activeModel {
			p := map[string]any{
				"api_base": cm.APIBase,
			}
			if cm.CredentialEnv != "" {
				p["api_key"] = litellmOSVarPrefix + cm.CredentialEnv
			}
			return p
		}
	}
	for _, entry := range entries {
		name, _ := entry["model_name"].(string)
		if name == agentModelName || name == hermesAgentModelAlias {
			continue
		}
		params, _ := entry["litellm_params"].(map[string]any)
		if params == nil {
			continue
		}
		model, _ := params["model"].(string)
		if model == activeTarget || name == activeModel {
			copied := map[string]any{}
			for _, k := range []string{"api_base", "api_key", "ssl_verify"} {
				if v, ok := params[k]; ok {
					copied[k] = v
				}
			}
			return copied
		}
	}
	return nil
}

func applyActiveTargetToEntry(entry map[string]any, activeTarget, reasoningLevel string, sourceParams map[string]any) bool {
	params, _ := entry["litellm_params"].(map[string]any)
	if params == nil {
		params = map[string]any{}
		entry["litellm_params"] = params
	}
	changed := false

	if params["model"] != activeTarget {
		params["model"] = activeTarget
		changed = true
	}

	for _, k := range []string{"api_base", "api_key", "ssl_verify"} {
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

	if reasoningLevel != "" {
		if allowedExplicitReasoningEfforts[reasoningLevel] {
			if params["reasoning_effort"] != reasoningLevel {
				params["reasoning_effort"] = reasoningLevel
				changed = true
			}
			if _, hasThinking := params["thinking"]; hasThinking {
				delete(params, "thinking")
				changed = true
			}
		} else if reasoningLevel == reasoningLevelOff || reasoningLevel == reasoningLevelDynamic {
			if _, hasEffort := params["reasoning_effort"]; hasEffort {
				delete(params, "reasoning_effort")
				changed = true
			}
			if reasoningLevel == reasoningLevelOff {
				if _, hasThinking := params["thinking"]; hasThinking {
					delete(params, "thinking")
					changed = true
				}
			}
		}
	}

	return changed
}

func newAliasEntry(alias, activeTarget, reasoningLevel string, sourceParams map[string]any) map[string]any {
	entry := map[string]any{
		"model_name":     alias,
		"litellm_params": map[string]any{},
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
