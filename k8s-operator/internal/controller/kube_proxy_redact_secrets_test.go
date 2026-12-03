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

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const kubeProxyRedactSecretsEnvVar = "KUBE_PROXY_REDACT_SECRETS"

// assertKubeProxyRedactsSecrets checks the kube-proxy container carries
// KUBE_PROXY_REDACT_SECRETS exactly once, as "true", with no valueFrom.
func assertKubeProxyRedactsSecrets(t *testing.T, dep *appsv1.Deployment) {
	t.Helper()
	var found []corev1.EnvVar
	for _, c := range dep.Spec.Template.Spec.Containers {
		if c.Name != kubeProxyContainerName {
			continue
		}
		for _, e := range c.Env {
			if e.Name == kubeProxyRedactSecretsEnvVar {
				found = append(found, e)
			}
		}
		if len(c.EnvFrom) != 0 {
			t.Errorf("kube-proxy container has envFrom %v, want none", c.EnvFrom)
		}
	}
	if len(found) != 1 {
		t.Fatalf("kube-proxy container has %d %s entries (%v), want exactly 1", len(found), kubeProxyRedactSecretsEnvVar, found)
	}
	if found[0].Value != "true" || found[0].ValueFrom != nil {
		t.Errorf("%s = %q (valueFrom %v), want \"true\" with no valueFrom", kubeProxyRedactSecretsEnvVar, found[0].Value, found[0].ValueFrom)
	}
}

// KUBE_PROXY_REDACT_SECRETS renders "true" on kube-proxy whatever the CR
// sets, including a spec.deployment.env entry of the same name, which goes to
// the agent's containers and not to kube-proxy.
func TestKubeProxyRedactSecretsIsAlwaysTrue(t *testing.T) {
	session := agentv1alpha1.DefaultRouteSession
	platform := agentv1alpha1.DefaultRoutePlatform
	cases := map[string]struct {
		clusterViewEnv string
		mutate         func(*agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent
		gate           credentialProxyProfileConfig
	}{
		"plain":                            {},
		"session cluster view on by flag":  {clusterViewEnv: "true"},
		"session cluster view off by flag": {clusterViewEnv: "false"},
		"session default route": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: &session}}
			return a
		}},
		"platform default route": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: &platform}}
			return a
		}},
		"deployment env names the variable": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
				{Name: kubeProxyRedactSecretsEnvVar, Value: "false"},
				{Name: "CREDENTIAL_PROXY_REDACT_SECRETS", Value: "false"},
			}}
			return a
		}},
		"proxy":       {mutate: withProxy},
		"outbound CA": {mutate: withOutboundCA},
		"scoped service account pool": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Security = &agentv1alpha1.SecuritySpec{ScopedServiceAccountPool: &agentv1alpha1.ScopedServiceAccountPoolSpec{Enabled: true}}
			return a
		}},
		"workload identity federation": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Security = &agentv1alpha1.SecuritySpec{WorkloadIdentityFederation: &agentv1alpha1.WorkloadIdentityFederationSpec{
				Audience:            "//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/p/providers/q",
				ServiceAccountEmail: "sa@example.iam.gserviceaccount.com",
			}}
			return a
		}},
		"image pull policy": {mutate: func(a *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
			a.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ImagePullPolicy: ptr.To(corev1.PullIfNotPresent)}
			return a
		}},
		"profile gate": {gate: credentialProxyProfileConfig{
			TaskSigningPublic: "CTESTKEY",
			MaxLifetime:       corev1.EnvVar{Name: credentialProxyTaskCredentialMaxLifetimeEnvVar, Value: "1h"},
			Identities: []credentialProxyProfileIdentity{
				{ServiceAccount: "system:serviceaccount:profiles:worker", Profile: "p", Tier: "read"},
			},
		}},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			t.Setenv(a2aSessionClusterViewEnvVar, tc.clusterViewEnv)
			agent := shellSandboxTestAgent()
			if tc.mutate != nil {
				agent = tc.mutate(agent)
			}
			assertKubeProxyRedactsSecrets(t, buildKubeProxyDeploymentForProfiles(agent, "", false, "tls-hash", tc.gate))
			assertKubeProxyRedactsSecrets(t, buildKubeProxyDeployment(agent, "otel:4317", true, ""))
		})
	}
}

// A live Deployment's gate variables carried over a failed profile read are
// the gate's four names only, so a KUBE_PROXY_REDACT_SECRETS entry on the
// live object is not carried into the render.
func TestKubeProxyLiveGateEnvCarriesOnlyGateVariables(t *testing.T) {
	live := buildKubeProxyDeployment(shellSandboxTestAgent(), "", true, "")
	c := &live.Spec.Template.Spec.Containers[0]
	c.Env = append(c.Env,
		corev1.EnvVar{Name: kubeProxyRedactSecretsEnvVar, Value: "false"},
		corev1.EnvVar{Name: credentialProxyProfileAudienceEnvVar, Value: "aud"},
	)
	carried := kubeProxyLiveGateEnv(live)
	for _, e := range carried {
		if e.Name == kubeProxyRedactSecretsEnvVar {
			t.Errorf("kubeProxyLiveGateEnv carried %s=%q", e.Name, e.Value)
		}
	}
	if len(carried) != 1 || carried[0].Name != credentialProxyProfileAudienceEnvVar {
		t.Errorf("kubeProxyLiveGateEnv = %v, want only %s", carried, credentialProxyProfileAudienceEnvVar)
	}
	assertKubeProxyRedactsSecrets(t, buildKubeProxyDeploymentWithGateEnv(shellSandboxTestAgent(), "", true, "", carried))
}
