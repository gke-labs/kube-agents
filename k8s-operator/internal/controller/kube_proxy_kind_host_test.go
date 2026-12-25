/*
Copyright 2026.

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
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func TestKubeProxyAliasesKindHostClusterInCluster(t *testing.T) {
	t.Parallel()

	agent := shellSandboxTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID:   "kind",
		Location:    kindLocation,
		ClusterName: "kube-agents-eval",
	}

	dep := buildKubeProxyDeployment(agent, "", true, "")
	env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)

	wantHostID := "gke_kind_kind_kube-agents-eval"
	if got := env[kubeProxyHostClusterIDEnv]; got.Value != wantHostID || got.ValueFrom != nil {
		t.Errorf("%s = %+v, want value %q", kubeProxyHostClusterIDEnv, got, wantHostID)
	}
	if got := env[kubeProxyUniverseDomainEnv]; got.Value != agentv1alpha1.DefaultUniverseDomain || got.ValueFrom != nil {
		t.Errorf("%s = %+v, want value %q", kubeProxyUniverseDomainEnv, got, agentv1alpha1.DefaultUniverseDomain)
	}
	if got, set := env["KUBE_PROXY_EXCLUDE_HOST_CLUSTER_ID"]; set {
		t.Errorf("KUBE_PROXY_EXCLUDE_HOST_CLUSTER_ID must stay unset on kind, got %+v", got)
	}
}

func TestKubeProxyLeavesHostClusterAliasUnsetOnGKE(t *testing.T) {
	t.Parallel()

	agent := shellSandboxTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID:   "kagents-dev",
		Location:    "us-central1",
		ClusterName: "host-cluster",
	}

	dep := buildKubeProxyDeployment(agent, "", true, "")
	env := envMapOf(dep.Spec.Template.Spec.Containers[0].Env)

	if got, set := env[kubeProxyHostClusterIDEnv]; set {
		t.Errorf("%s must stay unset on GKE, got %+v", kubeProxyHostClusterIDEnv, got)
	}
	if got, set := env[kubeProxyUniverseDomainEnv]; set {
		t.Errorf("%s must stay unset on commercial GKE, got %+v", kubeProxyUniverseDomainEnv, got)
	}
	wantExcludeHost := "gke_kagents-dev_us-central1_host-cluster"
	if got := env["KUBE_PROXY_EXCLUDE_HOST_CLUSTER_ID"]; got.Value != wantExcludeHost || got.ValueFrom != nil {
		t.Errorf("KUBE_PROXY_EXCLUDE_HOST_CLUSTER_ID = %+v, want value %q", got, wantExcludeHost)
	}
}
