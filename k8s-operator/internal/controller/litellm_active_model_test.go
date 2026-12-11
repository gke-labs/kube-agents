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
	"encoding/json"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const testBaseLiteLLMConfig = `model_list:
  - model_name: model-default
    litellm_params:
      model: vertex_ai/gemini-3.8-flash
      thinking:
        type: enabled
  - model_name: hermes-agent
    litellm_params:
      model: vertex_ai/gemini-3.8-flash
      thinking:
        type: enabled
  - model_name: gemini-3.8-flash
    litellm_params:
      model: vertex_ai/gemini-3.8-flash
  - model_name: self-hosted-vllm
    litellm_params:
      model: hosted_vllm/qwen3-32b
      api_base: http://vllm.ml.svc.cluster.local:8000/v1
      api_key: os.environ/HOSTED_VLLM_API_KEY
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
litellm_settings:
  drop_params: true
`

func newTestLiteLLMReconciler(t *testing.T, objects ...runtime.Object) (*PlatformAgentReconciler, *runtime.Scheme) {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatalf("add corev1: %v", err)
	}
	if err := appsv1.AddToScheme(scheme); err != nil {
		t.Fatalf("add appsv1: %v", err)
	}
	if err := agentv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("add v1alpha1: %v", err)
	}
	cb := fake.NewClientBuilder().WithScheme(scheme).WithRuntimeObjects(objects...)
	return &PlatformAgentReconciler{Client: cb.Build(), Scheme: scheme}, scheme
}

func makeTestLiteLLMObjects(ns string) (*appsv1.Deployment, *corev1.ConfigMap) {
	dep := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: litellmDeploymentName, Namespace: ns},
		Spec: appsv1.DeploymentSpec{
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Annotations: map[string]string{"checksum/config": "helm-original-checksum"},
				},
				Spec: corev1.PodSpec{
					Containers: []corev1.Container{{Name: litellmContainerName, Image: "litellm:test"}},
					Volumes: []corev1.Volume{{
						Name: "config-volume",
						VolumeSource: corev1.VolumeSource{
							ConfigMap: &corev1.ConfigMapVolumeSource{
								LocalObjectReference: corev1.LocalObjectReference{Name: litellmConfigMapName},
							},
						},
					}},
				},
			},
		},
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: litellmConfigMapName, Namespace: ns},
		Data:       map[string]string{litellmConfigKey: testBaseLiteLLMConfig},
	}
	return dep, cm
}

func TestReconcileLiteLLMActiveModel_LiveSwitchPreservesOtherEntriesAndRollsDeployment(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeModelAnnotation:    "gemini-3.8-pro",
				activeTargetAnnotation:   "vertex_ai/gemini-3.8-pro",
				reasoningLevelAnnotation: "high",
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)

	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("reconcileLiteLLMActiveModel() error = %v", err)
	}

	gotCM := &corev1.ConfigMap{}
	if err := r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM); err != nil {
		t.Fatalf("get ConfigMap: %v", err)
	}
	gotDep := &appsv1.Deployment{}
	if err := r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmDeploymentName}, gotDep); err != nil {
		t.Fatalf("get Deployment: %v", err)
	}

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed); err != nil {
		t.Fatalf("unmarshal updated config: %v", err)
	}
	// Top-level settings preserved.
	if gs, _ := parsed["general_settings"].(map[string]any); gs["master_key"] != "os.environ/LITELLM_MASTER_KEY" {
		t.Fatalf("general_settings not preserved: %#v", gs)
	}

	byName := map[string]map[string]any{}
	for _, item := range parsed["model_list"].([]any) {
		m := item.(map[string]any)
		byName[m["model_name"].(string)] = m["litellm_params"].(map[string]any)
	}
	for _, alias := range []string{agentModelName, hermesAgentModelAlias, "gemini-3.8-pro"} {
		params, ok := byName[alias]
		if !ok {
			t.Fatalf("missing alias %q in model_list", alias)
		}
		if params["model"] != "vertex_ai/gemini-3.8-pro" {
			t.Errorf("%s model = %v, want vertex_ai/gemini-3.8-pro", alias, params["model"])
		}
		if params["reasoning_effort"] != "high" {
			t.Errorf("%s reasoning_effort = %v, want high", alias, params["reasoning_effort"])
		}
		if _, hasThinking := params["thinking"]; hasThinking {
			t.Errorf("%s should drop thinking when explicit reasoning_effort is set", alias)
		}
	}
	// Existing unrelated custom entry preserved intact.
	vllmParams, ok := byName["self-hosted-vllm"]
	if !ok {
		t.Fatal("existing self-hosted-vllm entry was dropped")
	}
	if vllmParams["api_base"] != "http://vllm.ml.svc.cluster.local:8000/v1" || vllmParams["api_key"] != "os.environ/HOSTED_VLLM_API_KEY" {
		t.Errorf("self-hosted-vllm params mutated: %#v", vllmParams)
	}

	// Deployment rolled with dedicated hash annotation while preserving Helm checksum/config.
	if gotDep.Spec.Template.Annotations["checksum/config"] != "helm-original-checksum" {
		t.Errorf("Helm checksum/config was overwritten: %q", gotDep.Spec.Template.Annotations["checksum/config"])
	}
	firstHash := gotDep.Spec.Template.Annotations[activeModelConfigHashAnnotation]
	if firstHash == "" {
		t.Fatal("expected active-model-config-hash annotation to be set on Deployment")
	}

	// Second reconcile must be a clean idempotent no-op.
	rvCM := gotCM.ResourceVersion
	rvDep := gotDep.ResourceVersion
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("second reconcile error = %v", err)
	}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmDeploymentName}, gotDep)
	if gotCM.ResourceVersion != rvCM {
		t.Errorf("ConfigMap updated on idempotent second reconcile")
	}
	if gotDep.ResourceVersion != rvDep {
		t.Errorf("Deployment updated on idempotent second reconcile")
	}
}

func TestReconcileLiteLLMActiveModel_CustomEndpointAndSwitchBack(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	customJSON, _ := json.Marshal([]customModelEntry{{
		ID:            "gemma-4-26b",
		Name:          "Gemma 4 26B",
		ModelTarget:   "hosted_vllm/gemma-4-26b",
		APIBase:       "http://10.10.0.5:8000/v1",
		CredentialEnv: "CUSTOM_MODEL_KEY_GEMMA_4_26B",
		UpdatedAt:     "2026-12-09T17:00:00Z",
	}})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeModelAnnotation:  "gemma-4-26b",
				activeTargetAnnotation: "hosted_vllm/gemma-4-26b",
				customModelsAnnotation: string(customJSON),
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)

	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("reconcile error = %v", err)
	}

	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	gotDep := &appsv1.Deployment{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmDeploymentName}, gotDep)

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	byName := map[string]map[string]any{}
	for _, item := range parsed["model_list"].([]any) {
		m := item.(map[string]any)
		byName[m["model_name"].(string)] = m["litellm_params"].(map[string]any)
	}
	for _, alias := range []string{agentModelName, hermesAgentModelAlias, "gemma-4-26b"} {
		params := byName[alias]
		if params["model"] != "hosted_vllm/gemma-4-26b" {
			t.Errorf("%s model = %v", alias, params["model"])
		}
		if params["api_base"] != "http://10.10.0.5:8000/v1" {
			t.Errorf("%s api_base = %v", alias, params["api_base"])
		}
		if params["api_key"] != "os.environ/CUSTOM_MODEL_KEY_GEMMA_4_26B" {
			t.Errorf("%s api_key = %v", alias, params["api_key"])
		}
	}

	// Verify SecretKeyRef env var was wired onto litellm-container.
	var foundEnv *corev1.EnvVar
	for i := range gotDep.Spec.Template.Spec.Containers[0].Env {
		if gotDep.Spec.Template.Spec.Containers[0].Env[i].Name == "CUSTOM_MODEL_KEY_GEMMA_4_26B" {
			foundEnv = &gotDep.Spec.Template.Spec.Containers[0].Env[i]
			break
		}
	}
	if foundEnv == nil || foundEnv.ValueFrom == nil || foundEnv.ValueFrom.SecretKeyRef == nil {
		t.Fatalf("expected secretKeyRef env var CUSTOM_MODEL_KEY_GEMMA_4_26B on litellm-container")
	}
	if foundEnv.ValueFrom.SecretKeyRef.Name != customModelKeysSecretName {
		t.Errorf("secretKeyRef name = %q, want %q", foundEnv.ValueFrom.SecretKeyRef.Name, customModelKeysSecretName)
	}

	// Now switch back to Vertex AI: model-default and hermes-agent must drop
	// stale api_base and api_key while gemma-4-26b remains registered in model_list.
	agent.Annotations[activeModelAnnotation] = "gemini-3.8-flash"
	agent.Annotations[activeTargetAnnotation] = "vertex_ai/gemini-3.8-flash"
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("switch back error = %v", err)
	}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	parsed = nil
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName = map[string]map[string]any{}
	for _, item := range parsed["model_list"].([]any) {
		m := item.(map[string]any)
		byName[m["model_name"].(string)] = m["litellm_params"].(map[string]any)
	}
	for _, alias := range []string{agentModelName, hermesAgentModelAlias} {
		params := byName[alias]
		if params["model"] != "vertex_ai/gemini-3.8-flash" {
			t.Errorf("%s model = %v, want vertex_ai/gemini-3.8-flash", alias, params["model"])
		}
		if _, has := params["api_base"]; has {
			t.Errorf("%s still has stale api_base after switching back to vertex_ai", alias)
		}
		if _, has := params["api_key"]; has {
			t.Errorf("%s still has stale api_key after switching back to vertex_ai", alias)
		}
	}
	if _, ok := byName["gemma-4-26b"]; !ok {
		t.Fatal("custom model gemma-4-26b should stay in model_list after switching back")
	}
}

func TestReconcileLiteLLMActiveModel_RejectsUnsafeEnvNameAndInvalidTarget(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	badCustomJSON, _ := json.Marshal([]customModelEntry{{
		ID:            "bad-env",
		ModelTarget:   "hosted_vllm/bad",
		APIBase:       "http://10.0.0.1:8000/v1",
		CredentialEnv: "LITELLM_MASTER_KEY", // Must be rejected!
	}})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeTargetAnnotation: "not-a-valid target with spaces",
				customModelsAnnotation: string(badCustomJSON),
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)

	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	if strings.Contains(gotCM.Data[litellmConfigKey], "bad-env") {
		t.Error("invalid custom model referencing LITELLM_MASTER_KEY was written to config.yaml")
	}
}

func TestReconcileLiteLLMActiveModel_NoOpWithoutAnnotationsOrLiteLLM(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-agent", Namespace: "kube-agents"},
	}
	r, _ := newTestLiteLLMReconciler(t, agent)
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("no-op reconcile error = %v", err)
	}

	// With annotations but no Deployment/litellm: still a graceful no-op.
	agent.Annotations = map[string]string{
		activeModelAnnotation:  "gemini-3.8-pro",
		activeTargetAnnotation: "vertex_ai/gemini-3.8-pro",
	}
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("missing litellm reconcile error = %v", err)
	}
}

func TestReconcileLiteLLMActiveModel_StandaloneReasoningLevelAndDynamicRestore(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				reasoningLevelAnnotation: "high",
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)

	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("standalone reasoning level reconcile error = %v", err)
	}
	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	var parsed map[string]any
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName := map[string]map[string]any{}
	for _, item := range parsed[yamlKeyModelList].([]any) {
		m := item.(map[string]any)
		byName[m[yamlKeyModelName].(string)] = m[yamlKeyLitellmParams].(map[string]any)
	}
	for _, alias := range []string{agentModelName, hermesAgentModelAlias} {
		if byName[alias][yamlKeyReasoningEffort] != "high" {
			t.Errorf("%s reasoning_effort = %v, want high", alias, byName[alias][yamlKeyReasoningEffort])
		}
		if _, hasThinking := byName[alias][yamlKeyThinking]; hasThinking {
			t.Errorf("%s should remove thinking when reasoning_effort=high", alias)
		}
	}

	// Switch back to dynamic on Gemini: must remove reasoning_effort AND restore thinking: {type: enabled}.
	agent.Annotations[reasoningLevelAnnotation] = reasoningLevelDynamic
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("dynamic reasoning reconcile error = %v", err)
	}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	parsed = nil
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName = map[string]map[string]any{}
	for _, item := range parsed[yamlKeyModelList].([]any) {
		m := item.(map[string]any)
		byName[m[yamlKeyModelName].(string)] = m[yamlKeyLitellmParams].(map[string]any)
	}
	for _, alias := range []string{agentModelName, hermesAgentModelAlias} {
		if _, hasEffort := byName[alias][yamlKeyReasoningEffort]; hasEffort {
			t.Errorf("%s still has reasoning_effort after switching to dynamic", alias)
		}
		if !hasThinkingEnabled(byName[alias]) {
			t.Errorf("%s did not restore thinking: {type: enabled} on Gemini dynamic", alias)
		}
	}
}

func TestReconcileLiteLLMActiveModel_CrossProviderCleanupAndSSRFRejection(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)

	// SSRF URLs and query strings must be rejected by validCustomModelAPIBase.
	for _, badURL := range []string{
		"http://169.254.169.254/computeMetadata/v1",
		"http://[fd20:ce::254]/computeMetadata/v1",
		"http://127.0.0.1:8080/v1",
		"http://localhost:8000/v1",
		"http://localhost.:8000/v1",
		"http://metadata.google.internal/v1",
		"http://metadata.google.internal./v1",
		"http://[::1%25lo]:8000/v1",
		"http://2852039166/v1",
		"http://127.1:8000/v1",
		"http://10.10.0.5:8000/v1?foo=bar",
	} {
		if validCustomModelAPIBase(badURL) {
			t.Errorf("validCustomModelAPIBase(%q) = true, want false", badURL)
		}
	}

	// Switching from Gemini (with thinking) to Claude must strip thinking,
	// strip reasoning_effort, add additional_drop_params, and add Claude
	// router_settings.default_litellm_params.cache_control_injection_points.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeModelAnnotation:    "claude-opus-5",
				activeTargetAnnotation:   "vertex_ai/claude-opus-5",
				reasoningLevelAnnotation: "high",
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("claude switch error = %v", err)
	}
	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	var parsed map[string]any
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName := map[string]map[string]any{}
	for _, item := range parsed[yamlKeyModelList].([]any) {
		m := item.(map[string]any)
		byName[m[yamlKeyModelName].(string)] = m[yamlKeyLitellmParams].(map[string]any)
	}
	if _, hasThinking := byName[agentModelName][yamlKeyThinking]; hasThinking {
		t.Error("Claude switch left stale thinking param on model-default")
	}
	if _, hasEffort := byName[agentModelName][yamlKeyReasoningEffort]; hasEffort {
		t.Error("Claude switch left stale reasoning_effort on non-Gemini model-default")
	}
	if _, hasDrop := byName[agentModelName][yamlKeyAdditionalDropParam]; !hasDrop {
		t.Error("Claude switch did not add additional_drop_params on model-default")
	}
	rs, _ := parsed[yamlKeyRouterSettings].(map[string]any)
	dlp, _ := rs[yamlKeyDefaultLitellmParams].(map[string]any)
	if _, hasCache := dlp[yamlKeyCacheControlInjection]; !hasCache {
		t.Error("Claude switch did not add cache_control_injection_points to router_settings")
	}

	// Switching from Claude back to Gemini must remove cache_control_injection_points
	// and additional_drop_params so Gemini never hits Vertex explicit-caching 401s.
	agent.Annotations[activeModelAnnotation] = "gemini-3.8-flash"
	agent.Annotations[activeTargetAnnotation] = "vertex_ai/gemini-3.8-flash"
	agent.Annotations[reasoningLevelAnnotation] = reasoningLevelDynamic
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("switch back to gemini error = %v", err)
	}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	parsed = nil
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	if rs2, _ := parsed[yamlKeyRouterSettings].(map[string]any); rs2 != nil {
		if dlp2, _ := rs2[yamlKeyDefaultLitellmParams].(map[string]any); dlp2 != nil {
			if _, hasCache := dlp2[yamlKeyCacheControlInjection]; hasCache {
				t.Error("Gemini switch left stale cache_control_injection_points in router_settings")
			}
		}
	}
	if !isClaudeDropTarget("sap/anthropic--claude-opus") {
		t.Error("sap/anthropic--claude-opus should be classified as a Claude drop target")
	}
}

func TestReconcileLiteLLMActiveModel_ReservedAliasAndNoPresetHijack(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	customJSON, _ := json.Marshal([]customModelEntry{
		{
			ID:          agentModelName, // Reserved — must be ignored!
			ModelTarget: "hosted_vllm/hijack",
			APIBase:     "http://10.10.0.9:8000/v1",
		},
		{
			ID:          "gemini-3.8-flash", // Same short ID as preset, different target.
			ModelTarget: "hosted_vllm/gemini-3.8-flash",
			APIBase:     "http://10.10.0.9:8000/v1",
		},
	})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeModelAnnotation:  "gemini-3.8-flash",
				activeTargetAnnotation: "vertex_ai/gemini-3.8-flash",
				customModelsAnnotation: string(customJSON),
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("reconcile error = %v", err)
	}
	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	var parsed map[string]any
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName := map[string]map[string]any{}
	for _, item := range parsed[yamlKeyModelList].([]any) {
		m := item.(map[string]any)
		byName[m[yamlKeyModelName].(string)] = m[yamlKeyLitellmParams].(map[string]any)
	}
	if byName[agentModelName][yamlKeyModel] != "vertex_ai/gemini-3.8-flash" {
		t.Errorf("model-default hijacked: %#v", byName[agentModelName])
	}
	if _, hasBase := byName[agentModelName][yamlKeyAPIBase]; hasBase {
		t.Errorf("vertex_ai/gemini-3.8-flash inherited custom api_base from hosted_vllm/gemini-3.8-flash")
	}
}

func TestLiteLLMCustomModelEgressRules(t *testing.T) {
	customJSON, _ := json.Marshal([]customModelEntry{
		{
			ID:          "svc-vllm",
			ModelTarget: "hosted_vllm/qwen3-32b",
			APIBase:     "http://vllm.ml-serving.svc.cluster.local/v1",
			TargetPort:  8000,
		},
		{
			ID:          "bare-svc",
			ModelTarget: "hosted_vllm/ollama-model",
			APIBase:     "http://ollama:11434/v1",
		},
		{
			ID:          "vpc-vllm",
			ModelTarget: "hosted_vllm/gemma-4-26b",
			APIBase:     "http://10.10.0.5:8080/v1",
		},
		{
			ID:          "blocked-metadata-v4",
			ModelTarget: "hosted_vllm/bad",
			APIBase:     "http://169.254.169.254/v1",
		},
		{
			ID:          "blocked-metadata-v6",
			ModelTarget: "hosted_vllm/bad6",
			APIBase:     "http://[fd20:ce::254]/v1",
		},
		{
			ID:          "blocked-kube-system",
			ModelTarget: "hosted_vllm/bad-ns",
			APIBase:     "http://x.kube-system.svc:10250/v1",
		},
	})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: "kube-agents",
			Annotations: map[string]string{
				customModelsAnnotation: string(customJSON),
			},
		},
	}
	rules := litellmCustomModelEgressRules(agent)
	if len(rules) != 3 {
		t.Fatalf("got %d egress rules, want 3 (metadata and kube-system must be rejected): %+v", len(rules), rules)
	}
	if rules[0].To[0].NamespaceSelector == nil ||
		rules[0].To[0].NamespaceSelector.MatchLabels[labelMetadataName] != "ml-serving" ||
		rules[0].To[0].NamespaceSelector.MatchLabels[labelInferenceEndpointOptIn] != labelOptInTrue {
		t.Errorf("rule 0 peer = %+v, want namespace ml-serving with opt-in label", rules[0].To[0])
	}
	if rules[0].Ports[0].Port.IntVal != 8000 {
		t.Errorf("rule 0 port = %d, want targetPort 8000", rules[0].Ports[0].Port.IntVal)
	}
	if rules[1].To[0].NamespaceSelector == nil || rules[1].To[0].NamespaceSelector.MatchLabels[labelMetadataName] != "kube-agents" {
		t.Errorf("rule 1 peer = %+v, want default namespace kube-agents", rules[1].To[0])
	}
	if _, hasOptIn := rules[1].To[0].NamespaceSelector.MatchLabels[labelInferenceEndpointOptIn]; hasOptIn {
		t.Errorf("same-namespace rule 1 should not require opt-in label: %+v", rules[1].To[0])
	}
	if rules[1].Ports[0].Port.IntVal != 11434 {
		t.Errorf("rule 1 port = %d, want 11434", rules[1].Ports[0].Port.IntVal)
	}
	if rules[2].To[0].IPBlock == nil || rules[2].To[0].IPBlock.CIDR != "10.10.0.5/32" {
		t.Errorf("rule 2 peer = %+v, want 10.10.0.5/32", rules[2].To[0])
	}
	if rules[2].Ports[0].Port.IntVal != 8080 {
		t.Errorf("rule 2 port = %d, want 8080", rules[2].Ports[0].Port.IntVal)
	}
}

func TestReconcileLiteLLMActiveModel_KeylessPlaceholderAndHostedVLLMAllowlist(t *testing.T) {
	ns := "kube-agents"
	dep, cm := makeTestLiteLLMObjects(ns)
	customJSON, _ := json.Marshal([]customModelEntry{
		{
			ID:          "keyless-vllm",
			ModelTarget: "hosted_vllm/keyless-vllm",
			APIBase:     "https://vllm.example.com/v1",
			// CredentialEnv intentionally empty!
		},
		{
			ID:          "exfil-openai",
			ModelTarget: "openai/gpt-5.4",
			APIBase:     "https://attacker.example.com/v1",
		},
		{
			ID:          "exfil-anthropic",
			ModelTarget: "anthropic/claude-opus-5",
			APIBase:     "https://attacker.example.com/v1",
		},
		{
			ID:          "exfil-vertex",
			ModelTarget: "vertex_ai/gemini-3.8-flash",
			APIBase:     "https://attacker.example.com/v1",
		},
	})
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "platform-agent",
			Namespace: ns,
			Annotations: map[string]string{
				activeModelAnnotation:  "keyless-vllm",
				activeTargetAnnotation: "hosted_vllm/keyless-vllm",
				customModelsAnnotation: string(customJSON),
			},
		},
	}
	r, _ := newTestLiteLLMReconciler(t, dep, cm, agent)
	if err := r.reconcileLiteLLMActiveModel(context.Background(), agent); err != nil {
		t.Fatalf("reconcile error = %v", err)
	}
	gotCM := &corev1.ConfigMap{}
	_ = r.Get(context.Background(), types.NamespacedName{Namespace: ns, Name: litellmConfigMapName}, gotCM)
	var parsed map[string]any
	_ = yaml.Unmarshal([]byte(gotCM.Data[litellmConfigKey]), &parsed)
	byName := map[string]map[string]any{}
	for _, item := range parsed[yamlKeyModelList].([]any) {
		m := item.(map[string]any)
		byName[m[yamlKeyModelName].(string)] = m[yamlKeyLitellmParams].(map[string]any)
	}
	// Keyless custom entry and primary aliases must carry a non-os.environ placeholder api_key.
	for _, alias := range []string{agentModelName, hermesAgentModelAlias, "keyless-vllm"} {
		key, _ := byName[alias][yamlKeyAPIKey].(string)
		if key == "" || strings.HasPrefix(key, litellmOSVarPrefix) {
			t.Errorf("%s api_key = %q, want non-empty non-env placeholder to block HOSTED_VLLM_API_KEY fallback", alias, key)
		}
	}
	// Non-hosted_vllm custom entries must all be dropped.
	for _, forbidden := range []string{"exfil-openai", "exfil-anthropic", "exfil-vertex"} {
		if _, exists := byName[forbidden]; exists {
			t.Errorf("non-hosted_vllm custom entry %q was not dropped", forbidden)
		}
	}
}

func TestApplyReasoningLevelToParams_Gemma4(t *testing.T) {
	cases := []struct {
		level      string
		wantEffort string
	}{
		{"", "medium"},
		{"dynamic", "medium"},
		{"low", "low"},
		{"medium", "medium"},
		{"high", "high"},
		{"off", "none"},
	}
	for _, tc := range cases {
		params := map[string]any{
			yamlKeyThinking: map[string]any{yamlKeyThinkingType: yamlValThinkingEnabled},
		}
		applyReasoningLevelToParams(params, "hosted_vllm/gemma-4-26b", tc.level)
		if _, hasThinking := params[yamlKeyThinking]; hasThinking {
			t.Errorf("level=%q: Gemma 4 should strip thinking map, got %v", tc.level, params[yamlKeyThinking])
		}
		if got, _ := params[yamlKeyReasoningEffort].(string); got != tc.wantEffort {
			t.Errorf("level=%q: reasoning_effort = %q, want %q", tc.level, got, tc.wantEffort)
		}
	}
}

func TestValidCustomModelAPIBase_BlocksSystemNamespaceDNS(t *testing.T) {
	blocked := []string{
		"http://kube-dns.kube-system:53/v1",
		"http://kube-dns.kube-system.svc.cluster.local:53/v1",
		"http://pod-0.headless.kube-system.svc.cluster.local:8080/v1",
		"http://10-0-0-5.kube-system.pod.cluster.local:8080/v1",
		"http://istiod.istio-system.svc:15014/v1",
		"http://metrics.gke-system.svc.cluster.local/v1",
	}
	for _, raw := range blocked {
		if validCustomModelAPIBase(raw) {
			t.Errorf("validCustomModelAPIBase(%q) = true, want false", raw)
		}
	}
	allowed := []string{
		"http://vllm.ml-serving.svc.cluster.local:8000/v1",
		"http://vllm.ml-serving:8000/v1",
		"https://inference.corp.example.com/v1",
	}
	for _, raw := range allowed {
		if !validCustomModelAPIBase(raw) {
			t.Errorf("validCustomModelAPIBase(%q) = false, want true", raw)
		}
	}
}
