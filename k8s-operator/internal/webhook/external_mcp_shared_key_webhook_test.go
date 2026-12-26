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

// An external MCP server may name the shared credentials Secret as its
// credential, and not one of the keys that the chart or the operator uses in
// it. The refusal is on the key, names the key and the Secret, and holds no
// value. Another key of that Secret is admitted, and so is a listed key in a
// Secret with another name.
func TestWebhookRejectsAnExternalMCPCredentialsRefToASharedCredentialsKey(t *testing.T) {
	ctx := context.Background()
	val := &PlatformAgentCustomValidator{}
	agentWith := func(refs ...agentv1alpha1.ExternalMCPCredentialsRef) *agentv1alpha1.PlatformAgent {
		// One entry is in the code today, so the CRD admits one item. The
		// webhook reads each item of the list, as this test gives it.
		var servers []agentv1alpha1.ExternalMCPServerSpec
		for _, ref := range refs {
			servers = append(servers, agentv1alpha1.ExternalMCPServerSpec{
				Name: agentv1alpha1.ExternalMCPServerDatadog, Site: "datadoghq.eu", CredentialsRef: ref,
			})
		}
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: servers},
			},
		}
	}
	shared := func(key string) agentv1alpha1.ExternalMCPCredentialsRef {
		return agentv1alpha1.ExternalMCPCredentialsRef{Name: agentv1alpha1.SharedCredentialsSecretName, Key: key}
	}

	for _, key := range agentv1alpha1.SharedCredentialsSecretKeys() {
		t.Run(key, func(t *testing.T) {
			_, err := val.ValidateCreate(ctx, agentWith(shared(key)))
			assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.key")
			if err == nil || !strings.Contains(err.Error(), "a key that the chart or the operator uses in the shared credentials Secret") ||
				!strings.Contains(err.Error(), key) || !strings.Contains(err.Error(), agentv1alpha1.SharedCredentialsSecretName) {
				t.Errorf("the refusal does not name the key and the Secret: %v", err)
			}
		})
	}

	t.Run("the error names the item", func(t *testing.T) {
		_, err := val.ValidateCreate(ctx, agentWith(shared("DD_API_KEY"), shared("API_SERVER_KEY")))
		assertFieldError(t, err, "spec.integration.mcpServers[1].credentialsRef.key")
	})

	t.Run("an update is refused as a create is", func(t *testing.T) {
		_, err := val.ValidateUpdate(ctx, agentWith(shared("DD_API_KEY")), agentWith(shared("SESSION_KV_SALT")))
		assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.key")
	})

	// The operator does not give such an item to the credential broker
	// (controller.RenderLeavesOut names the key field), so an update that
	// leaves the spec as stored, such as an annotation write of the operator
	// itself, is admitted with a warning that names the field. A change of
	// the spec of that object is still refused.
	t.Run("an update that leaves the spec as stored is admitted with a warning", func(t *testing.T) {
		stored := agentWith(shared("SESSION_KV_SALT"))
		metadataOnly := defaulted(t, stored)
		metadataOnly.Annotations = map[string]string{"example.com/note": "x"}
		warnings, err := val.ValidateUpdate(ctx, stored, metadataOnly)
		if err != nil {
			t.Fatalf("an update that leaves the spec as stored was refused: %v", err)
		}
		if !anyWarningNames(warnings, "spec.integration.mcpServers[0].credentialsRef.key") {
			t.Errorf("warnings %q do not name the key field", warnings)
		}
		changed := metadataOnly.DeepCopy()
		changed.Spec.Integration.MCPServers[0].Site = "datadoghq.com"
		_, err = val.ValidateUpdate(ctx, stored, changed)
		assertFieldError(t, err, "spec.integration.mcpServers[0].credentialsRef.key")
	})

	// A second refusal on the object that the render does not leave out is
	// not excused: the update that leaves the spec as stored is refused.
	t.Run("an update that leaves the spec as stored is refused beside a refusal that stays", func(t *testing.T) {
		stored := agentWith(shared("SESSION_KV_SALT"))
		stored.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
			ExtraVolumes: []corev1.Volume{{Name: "a2a-bus-token", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}},
		}
		metadataOnly := defaulted(t, stored)
		metadataOnly.Annotations = map[string]string{"example.com/note": "x"}
		_, err := val.ValidateUpdate(ctx, stored, metadataOnly)
		assertFieldErrorUnder(t, err, "spec.deployment.extraVolumes[0].name")
	})

	admitted := map[string]agentv1alpha1.ExternalMCPCredentialsRef{
		"another key of the shared credentials Secret": shared("DD_API_KEY"),
		"a listed key in a Secret with another name":   {Name: "team-credentials", Key: "API_SERVER_KEY"},
		"a key that differs in its letter case":        shared("api_server_key"),
	}
	for what, ref := range admitted {
		t.Run("admitted: "+what, func(t *testing.T) {
			if _, err := val.ValidateCreate(ctx, agentWith(ref)); err != nil {
				t.Errorf("%s is refused: %v", what, err)
			}
		})
	}
}
