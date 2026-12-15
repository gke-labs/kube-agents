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

package webhook

import (
	"context"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The Secret of an external MCP server is the credential broker's alone, as a
// forge credential is: the CR may not mount it, read it into an env value, or
// use the volume name prefix and the variable the operator renders for it.
func TestWebhookRejectsExternalMCPCredentialVolumeAndEnvOverrides(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	integration := &agentv1alpha1.PlatformAgentIntegrationSpec{
		MCPServers: []agentv1alpha1.ExternalMCPServerSpec{{
			Name:           agentv1alpha1.ExternalMCPServerDatadog,
			Site:           "datadoghq.eu",
			CredentialsRef: agentv1alpha1.ExternalMCPCredentialsRef{Name: "datadog-mcp", Key: "token"},
		}},
	}
	secretEnv := corev1.EnvVar{
		Name: "DD_TOKEN",
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: "datadog-mcp"}, Key: "token",
		}},
	}

	for _, tc := range []struct {
		name string
		dep  *agentv1alpha1.DeploymentSpec
		path string
	}{
		{
			name: "EXTERNAL_MCP_SERVERS_CONFIG env override",
			dep: &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: "EXTERNAL_MCP_SERVERS_CONFIG", Value: "/etc/servers.json"}},
			},
			path: "spec.deployment.env[0].name",
		},
		{
			name: "reserved volume name in extraVolumes",
			dep: &agentv1alpha1.DeploymentSpec{
				ExtraVolumes: []corev1.Volume{{
					Name:         "external-mcp-credentials-datadog",
					VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}},
				}},
			},
			path: "spec.deployment.extraVolumes[0].name",
		},
		{
			name: "reserved volume name in extraVolumeMounts",
			dep: &agentv1alpha1.DeploymentSpec{
				ExtraVolumeMounts: []corev1.VolumeMount{{Name: "external-mcp-credentials-datadog", MountPath: "/x"}},
			},
			path: "spec.deployment.extraVolumeMounts[0].name",
		},
		{
			name: "extraVolumes mounting the Secret",
			dep: &agentv1alpha1.DeploymentSpec{
				ExtraVolumes: []corev1.Volume{{
					Name:         "take-datadog",
					VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "datadog-mcp"}},
				}},
			},
			path: "spec.deployment.extraVolumes[0].secret.secretName",
		},
		{
			name: "sidecarVolumes projecting the Secret",
			dep: &agentv1alpha1.DeploymentSpec{
				SidecarVolumes: []corev1.Volume{{
					Name: "take-datadog",
					VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{{
						Secret: &corev1.SecretProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "datadog-mcp"}},
					}}}},
				}},
			},
			path: "spec.deployment.sidecarVolumes[0].projected.sources[0].secret.name",
		},
		{
			name: "deployment env secretKeyRef",
			dep:  &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{secretEnv}},
			path: "spec.deployment.env[0].valueFrom.secretKeyRef.name",
		},
		{
			name: "sidecar env secretKeyRef",
			dep: &agentv1alpha1.DeploymentSpec{
				Sidecars: []corev1.Container{{Name: "side", Image: "busybox", Env: []corev1.EnvVar{secretEnv}}},
			},
			path: "spec.deployment.sidecars[0].env[0].valueFrom.secretKeyRef.name",
		},
		{
			name: "initContainer envFrom secretRef",
			dep: &agentv1alpha1.DeploymentSpec{
				InitContainers: []corev1.Container{{
					Name: "init", Image: "busybox",
					EnvFrom: []corev1.EnvFromSource{{SecretRef: &corev1.SecretEnvSource{LocalObjectReference: corev1.LocalObjectReference{Name: "datadog-mcp"}}}},
				}},
			},
			path: "spec.deployment.initContainers[0].envFrom[0].secretRef.name",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
				Spec: agentv1alpha1.PlatformAgentSpec{
					AgentSpec:   agentv1alpha1.AgentSpec{Deployment: tc.dep},
					Integration: integration,
				},
			}
			_, err := val.ValidateCreate(ctx, agent)
			assertFieldError(t, err, tc.path)
		})
	}
}

// An external MCP server may not take a Secret with a name form of the
// operator's credential Secrets as its credential, and not the Secret of a
// forge's credentialsRef. The name is read by its form, for an agent of any
// name. A Secret of the CR's author with another name is admitted.
func TestWebhookRejectsAnExternalMCPCredentialsRefToAnOperatorSecret(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	const agentName = "test-agent"
	agentWith := func(secrets ...string) *agentv1alpha1.PlatformAgent {
		// One entry is in the code today, so the CRD admits one item. The
		// webhook reads each item of the list, as this test gives it.
		var servers []agentv1alpha1.ExternalMCPServerSpec
		for _, secret := range secrets {
			servers = append(servers, agentv1alpha1.ExternalMCPServerSpec{
				Name:           agentv1alpha1.ExternalMCPServerDatadog,
				Site:           "datadoghq.eu",
				CredentialsRef: agentv1alpha1.ExternalMCPCredentialsRef{Name: secret, Key: "token"},
			})
		}
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: agentName, Namespace: "default"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: servers},
			},
		}
	}

	own := append(agentv1alpha1.A2ACredentialSecretNames(agentName),
		agentName+"-inference-key-platform", agentv1alpha1.InferenceCallerKeysSecretName,
		agentv1alpha1.A2ACredsSecretName("another"), "another-inference-key-platform",
		agentName+"-a2a-mcp-token", agentName+"-a2a-inject", agentName+"-a2a-door",
		agentName+"-kube-proxy-tls", agentName+"-credential-proxy-control", "another-kube-proxy-tls",
		agentName+"-profile-identities", "another-profile-identities",
		agentName+"-bus-run-20261207t0101")
	for _, secret := range own {
		t.Run(secret, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, agentWith(secret))
			assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.name")
		})
	}

	t.Run("the Secret of a forge's credentialsRef", func(t *testing.T) {
		agent := agentWith("gitea-token")
		agent.Spec.Integration.Forges = []agentv1alpha1.ForgeSpec{{
			Name: "gitea", Provider: agentv1alpha1.GitProviderGitea, Host: "gitea.example.com",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"},
		}}
		_, err := val.ValidateCreate(ctx, agent)
		assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.name")
		if err == nil || !strings.Contains(err.Error(), "the Secret of a forge's credentialsRef") {
			t.Errorf("the refusal does not say that a forge names the Secret: %v", err)
		}
	})

	// A Secret that a forge names and that has a reserved name form gets one
	// refusal, the one of the name form.
	t.Run("a forge's credentialsRef with a reserved name form", func(t *testing.T) {
		secret := agentName + "-kube-proxy-tls"
		agent := agentWith(secret)
		agent.Spec.Integration.Forges = []agentv1alpha1.ForgeSpec{{
			Name: "gitea", Provider: agentv1alpha1.GitProviderGitea, Host: "gitea.example.com",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: secret},
		}}
		_, err := val.ValidateCreate(ctx, agent)
		assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.name")
		if err == nil || !strings.Contains(err.Error(), "one of the forms that the field credentialsRef lists") ||
			strings.Contains(err.Error(), "the Secret of a forge's credentialsRef") {
			t.Errorf("expected the refusal of the name form alone: %v", err)
		}
	})

	t.Run("the error names the item", func(t *testing.T) {
		_, err := val.ValidateCreate(ctx, agentWith("datadog-mcp", agentv1alpha1.InferenceCallerKeysSecretName))
		assertFieldError(t, err, "spec.integration.mcpServers[1].credentialsRef.name")
	})

	for _, secret := range []string{"datadog-mcp", "team-credentials", "a2a-nats-creds"} {
		t.Run("admitted: "+secret, func(t *testing.T) {
			if _, err := val.ValidateCreate(ctx, agentWith(secret)); err != nil {
				t.Errorf("a Secret that is not the operator's own is refused: %v", err)
			}
		})
	}
}

// With no server on, the same Secret name is a Secret of the CR's own: the
// refusal is for a Secret the declaration names, not for a name.
func TestWebhookLeavesASecretAloneThatNoServerNames(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
				ExtraVolumes: []corev1.Volume{{
					Name:         "own-secret",
					VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "datadog-mcp"}},
				}},
			}},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{},
		},
	}
	if _, err := (&PlatformAgentCustomValidator{}).ValidateCreate(context.Background(), agent); err != nil {
		t.Errorf("a Secret that no server names is refused: %v", err)
	}
}
