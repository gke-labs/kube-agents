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
	"slices"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
)

// kubeProxyPlatformNamespace is the kube-proxy container's platform namespace
// entries.
func kubeProxyPlatformNamespace(dep *appsv1.Deployment) []corev1.EnvVar {
	var found []corev1.EnvVar
	for _, c := range dep.Spec.Template.Spec.Containers {
		if c.Name != kubeProxyContainerName {
			continue
		}
		for _, e := range c.Env {
			if e.Name == kubeProxyPlatformNamespaceEnv {
				found = append(found, e)
			}
		}
	}
	return found
}

// kube-proxy gets the platform namespace exactly once, as the agent's
// namespace, whether or not the profile gate renders: the gate's log read
// rule (kube-proxy/taskgate) reads it.
func TestKubeProxyGetsThePlatformNamespace(t *testing.T) {
	gate := credentialProxyProfileConfig{
		TaskSigningPublic: "CTESTKEY",
		MaxLifetime:       corev1.EnvVar{Name: credentialProxyTaskCredentialMaxLifetimeEnvVar, Value: "1h"},
		Identities: []credentialProxyProfileIdentity{
			{ServiceAccount: "system:serviceaccount:profiles:worker", Profile: "p", Tier: "read"},
		},
	}
	for _, namespace := range []string{"kubeagents-system", "team-a"} {
		agent := shellSandboxTestAgent()
		agent.Namespace = namespace
		for name, dep := range map[string]*appsv1.Deployment{
			"no gate":      buildKubeProxyDeployment(agent, "", true, ""),
			"profile gate": buildKubeProxyDeploymentForProfiles(agent, "", false, "tls-hash", gate),
		} {
			found := kubeProxyPlatformNamespace(dep)
			if len(found) != 1 || found[0].Value != namespace || found[0].ValueFrom != nil {
				t.Errorf("%s in %s: %s entries = %v, want exactly one with the value %q", name, namespace, kubeProxyPlatformNamespaceEnv, found, namespace)
			}
		}
	}
}

// A pass that keeps the gate over a failed profile read renders the gate's
// variables as the live Deployment carries them. The platform namespace is
// not one of those: the render sets it itself, so the kept render has it
// exactly once, as the agent's namespace, whatever the live object holds.
func TestKubeProxyKeepPassRendersThePlatformNamespace(t *testing.T) {
	if slices.Contains(kubeProxyGateEnvVars, kubeProxyPlatformNamespaceEnv) {
		t.Fatalf("%s is among the gate variables a keep pass carries over; the render would hold it twice", kubeProxyPlatformNamespaceEnv)
	}
	gate := credentialProxyProfileConfig{
		TaskSigningPublic: "CTESTKEY",
		MaxLifetime:       corev1.EnvVar{Name: credentialProxyTaskCredentialMaxLifetimeEnvVar, Value: "1h"},
		Identities: []credentialProxyProfileIdentity{
			{ServiceAccount: "system:serviceaccount:profiles:worker", Profile: "p", Tier: "read"},
		},
	}
	agent := shellSandboxTestAgent()
	agent.Namespace = "team-a"
	live := buildKubeProxyDeploymentForProfiles(agent, "", false, "tls-hash", gate)
	// The live object's entry edited by hand: a keep pass must not carry it.
	env := live.Spec.Template.Spec.Containers[0].Env
	for i := range env {
		if env[i].Name == kubeProxyPlatformNamespaceEnv {
			env[i].Value = "edited-by-hand"
		}
	}
	carried := kubeProxyLiveGateEnv(live)
	if len(carried) == 0 {
		t.Fatal("the live Deployment carries no gate variable; the keep pass has nothing to keep")
	}
	kept := buildKubeProxyDeploymentWithGateEnv(agent, "", false, "tls-hash", carried)
	found := kubeProxyPlatformNamespace(kept)
	if len(found) != 1 || found[0].Value != agent.Namespace {
		t.Errorf("the kept render's %s entries = %v, want exactly one with the value %q", kubeProxyPlatformNamespaceEnv, found, agent.Namespace)
	}
}
