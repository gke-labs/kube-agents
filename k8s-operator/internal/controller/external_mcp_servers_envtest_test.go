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
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// externalMCPEnvtestNamespace holds the CRs of the schema test below.
const externalMCPEnvtestNamespace = "external-mcp-servers"

// TestTheAPIServerRefusesAnMCPServerItemOutsideTheClosedListsEnvtest sends
// spec.integration.mcpServers to a real API server with the operator's CRD and
// no webhook, which is the chart's default install. The schema alone must
// refuse an entry or a site the code does not name, because the broker builds
// the host it sends the credential to from the site.
func TestTheAPIServerRefusesAnMCPServerItemOutsideTheClosedListsEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: externalMCPEnvtestNamespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	item := func(name, site, secretName, key string) agentv1alpha1.ExternalMCPServerSpec {
		return agentv1alpha1.ExternalMCPServerSpec{
			Name:           name,
			Site:           site,
			CredentialsRef: agentv1alpha1.ExternalMCPCredentialsRef{Name: secretName, Key: key},
		}
	}
	create := func(name string, items ...agentv1alpha1.ExternalMCPServerSpec) error {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: externalMCPEnvtestNamespace},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: items},
			},
		}
		return cl.Create(ctx, agent)
	}

	for _, site := range agentv1alpha1.ExternalMCPServerSites(agentv1alpha1.ExternalMCPServerDatadog) {
		if err := create(dnsLabel("ok-"+site), item("datadog", site, "datadog-mcp", "token")); err != nil {
			t.Errorf("the API server refused the listed site %s: %v", site, err)
		}
	}
	for name, items := range map[string][]agentv1alpha1.ExternalMCPServerSpec{
		"government-site":   {item("datadog", "ddog-gov.com", "datadog-mcp", "token")},
		"site-with-a-path":  {item("datadog", "datadoghq.com/path", "datadog-mcp", "token")},
		"site-with-a-case":  {item("datadog", "Datadoghq.com", "datadog-mcp", "token")},
		"site-with-a-dot":   {item("datadog", "datadoghq.com.", "datadog-mcp", "token")},
		"empty-site":        {item("datadog", "", "datadog-mcp", "token")},
		"unknown-entry":     {item("other", "datadoghq.com", "datadog-mcp", "token")},
		"entry-two-times":   {item("datadog", "datadoghq.com", "a", "token"), item("datadog", "datadoghq.eu", "b", "token")},
		"no-secret-name":    {item("datadog", "datadoghq.com", "", "token")},
		"bad-secret-name":   {item("datadog", "datadoghq.com", "Not_A_Name", "token")},
		"no-key":            {item("datadog", "datadoghq.com", "datadog-mcp", "")},
		"key-with-a-slash":  {item("datadog", "datadoghq.com", "datadog-mcp", "a/b")},
		"key-of-two-points": {item("datadog", "datadoghq.com", "datadog-mcp", "..")},
	} {
		if err := create(name, items...); err == nil {
			t.Errorf("the API server admitted the item set %q: %+v", name, items)
		}
	}
}

// dnsLabel makes a test name a DNS-1123 label: a site has points, and an
// object name may not.
func dnsLabel(name string) string {
	out := []rune(name)
	for i, r := range out {
		if r == '.' {
			out[i] = '-'
		}
	}
	return string(out)
}
