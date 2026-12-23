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

package v1alpha1

import (
	"os"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/yaml"
)

// testMCPAgentName is a PlatformAgent name of these tests. The operator builds
// the names of its own Secrets from the name of an agent.
const testMCPAgentName = "test-agent"

// mcpServerItemSchema returns the schema of one spec.integration.mcpServers
// item from the generated CRD, the file the API server enforces.
func mcpServerItemSchema(t *testing.T) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(crdPath)
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	node := any(crd)
	for _, key := range []string{"spec", "versions"} {
		node = node.(map[string]any)[key]
	}
	node = node.([]any)[0]
	for _, key := range []string{"schema", "openAPIV3Schema", "properties", "spec", "properties", "integration", "properties", "mcpServers", "items"} {
		next, ok := node.(map[string]any)[key]
		if !ok {
			t.Fatalf("the CRD has no %q on the way to spec.integration.mcpServers items", key)
		}
		node = next
	}
	return node.(map[string]any)
}

// The closed lists are in two places: the CRD schema, which refuses another
// entry or site at admission, and the Go lists, which the operator renders
// from. A site in one and not in the other is either admitted and never
// rendered, or rendered for a CR the schema would refuse.
func TestTheCRDAndTheOperatorHoldTheSameClosedListsOfMCPServers(t *testing.T) {
	item := mcpServerItemSchema(t)
	props := item["properties"].(map[string]any)

	var names []string
	for _, value := range props["name"].(map[string]any)["enum"].([]any) {
		names = append(names, value.(string))
	}
	var codeNames []string
	for name := range externalMCPServerSites {
		codeNames = append(codeNames, name)
	}
	sort.Strings(names)
	sort.Strings(codeNames)
	if !reflect.DeepEqual(names, codeNames) {
		t.Errorf("the CRD admits the entries %v, and the operator knows %v", names, codeNames)
	}

	rules, _ := item["x-kubernetes-validations"].([]any)
	quoted := regexp.MustCompile(`'([^']+)'`)
	for _, name := range codeNames {
		var schemaSites []string
		for _, rule := range rules {
			text, _ := rule.(map[string]any)["rule"].(string)
			matches := quoted.FindAllStringSubmatch(text, -1)
			if len(matches) == 0 || matches[0][1] != name {
				continue
			}
			for _, match := range matches[1:] {
				schemaSites = append(schemaSites, match[1])
			}
		}
		if !reflect.DeepEqual(schemaSites, ExternalMCPServerSites(name)) {
			t.Errorf("for %s the CRD rule admits the sites %v, and the operator knows %v", name, schemaSites, ExternalMCPServerSites(name))
		}
	}

	// Each field of an item is required: an item with no site or no
	// credential turns nothing on.
	required, _ := item["required"].([]any)
	for _, field := range []string{"name", "site", "credentialsRef"} {
		if !slices.Contains(required, any(field)) {
			t.Errorf("the CRD does not require mcpServers[].%s", field)
		}
	}
}

func datadogItem(site, secretName, key string) ExternalMCPServerSpec {
	return ExternalMCPServerSpec{
		Name:           ExternalMCPServerDatadog,
		Site:           site,
		CredentialsRef: ExternalMCPCredentialsRef{Name: secretName, Key: key},
	}
}

// The operator hands the broker only an item the closed lists admit, once for
// each entry.
func TestValidExternalMCPServersHoldsTheClosedLists(t *testing.T) {
	var absent *PlatformAgentIntegrationSpec
	if got := absent.ValidExternalMCPServers(); got != nil {
		t.Errorf("no integration gives %v", got)
	}
	for name, tc := range map[string]struct {
		items []ExternalMCPServerSpec
		want  int
	}{
		"a listed site":              {[]ExternalMCPServerSpec{datadogItem("us5.datadoghq.com", "s", "k")}, 1},
		"a site outside the list":    {[]ExternalMCPServerSpec{datadogItem("ddog-gov.com", "s", "k")}, 0},
		"a host that ends in a site": {[]ExternalMCPServerSpec{datadogItem("other.example/datadoghq.com", "s", "k")}, 0},
		"an unknown entry":           {[]ExternalMCPServerSpec{{Name: "other", Site: "datadoghq.com", CredentialsRef: ExternalMCPCredentialsRef{Name: "s", Key: "k"}}}, 0},
		"no Secret name":             {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", "", "k")}, 0},
		"no key":                     {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", "s", "")}, 0},
		"one entry two times":        {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", "s", "k"), datadogItem("datadoghq.eu", "t", "k")}, 1},
		"a bus credential Secret":    {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", A2ACredsSecretName(testMCPAgentName), "k")}, 0},
		"an inference key Secret":    {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", testMCPAgentName+"-inference-key-platform", "k")}, 0},
		"the caller key map":         {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", InferenceCallerKeysSecretName, "k")}, 0},
		"a bus Secret of any agent":  {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", A2ACalloutKeysSecretName("another"), "k")}, 0},
		"the kube-proxy's key":       {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", testMCPAgentName+"-kube-proxy-tls", "tls.key")}, 0},
		"the A2A MCP access token":   {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", testMCPAgentName+"-a2a-mcp-token", "token")}, 0},
		"the profile identity map":   {[]ExternalMCPServerSpec{datadogItem("datadoghq.com", testMCPAgentName+"-profile-identities", "k")}, 0},
	} {
		t.Run(name, func(t *testing.T) {
			in := &PlatformAgentIntegrationSpec{MCPServers: tc.items}
			got := in.ValidExternalMCPServers()
			if len(got) != tc.want {
				t.Fatalf("got %d items, expected %d: %v", len(got), tc.want, got)
			}
			if tc.want == 1 && !reflect.DeepEqual(got[0], tc.items[0]) {
				t.Errorf("got %v, expected the first item %v", got[0], tc.items[0])
			}
		})
	}
}

// An item whose credentialsRef names one of the operator's own Secrets does
// not take the place of a later item for the same entry: the later item is
// the one the broker gets.
func TestAnOperatorSecretItemDoesNotHideALaterItem(t *testing.T) {
	in := &PlatformAgentIntegrationSpec{MCPServers: []ExternalMCPServerSpec{
		datadogItem("datadoghq.com", A2ACredsSecretName(testMCPAgentName), "k"),
		datadogItem("datadoghq.eu", "datadog-mcp", "k"),
	}}
	got := in.ValidExternalMCPServers()
	if len(got) != 1 || got[0].CredentialsRef.Name != "datadog-mcp" {
		t.Errorf("got %v, expected only the item with the Secret datadog-mcp", got)
	}
	warnings := in.ExternalMCPServerWarnings()
	if len(warnings) != 1 || !strings.HasPrefix(warnings[0], "spec.integration.mcpServers[0] ") {
		t.Errorf("got the warnings %q, expected one for item 0", warnings)
	}
	if strings.Contains(warnings[0], A2ACredsSecretName(testMCPAgentName)) {
		t.Errorf("the warning carries the Secret name: %q", warnings[0])
	}
}

// The shared rule knows these Secrets by the form of the name, for an agent
// of any name: each Secret with a bus credential, each Secret with a caller
// key of the inference gateway, and the caller-key map. A name with no agent
// part or no class part does not have the form, and a Secret of the CR's
// author with another name is not among them.
func TestIsOperatorCredentialSecretName(t *testing.T) {
	var own []string
	for _, agent := range []string{testMCPAgentName, "another", "a"} {
		own = append(own, A2ACredentialSecretNames(agent)...)
		own = append(own, agent+"-inference-key-platform", agent+"-inference-key-a2a-session")
	}
	own = append(own, InferenceCallerKeysSecretName)
	for _, name := range own {
		if !IsOperatorCredentialSecretName(name) {
			t.Errorf("%q is not reported as a Secret of the operator's own", name)
		}
	}
	other := []string{
		"datadog-mcp",
		"",
		"a2a-nats-creds",
		"team-credentials",
		"inference-key",
		testMCPAgentName + "-inference-key-",
		"-inference-key-platform",
		InferenceCallerKeysSecretName + "-copy",
	}
	// Each ending alone, with no agent part before it.
	other = append(other, A2ACredentialSecretNames("")...)
	for _, name := range other {
		if IsOperatorCredentialSecretName(name) {
			t.Errorf("%q is reported as a Secret of the operator's own", name)
		}
	}
}

// The rule of an external MCP server's credentialsRef has each form of
// IsOperatorCredentialSecretName, the endings of the other credential Secrets
// that the operator writes and of its Secret with the profile identity map,
// and the form of a bus migration run's Secret, for an agent of any name. An
// ending alone, with no agent part before it, does not have the form.
func TestIsExternalMCPReservedSecretName(t *testing.T) {
	endings := []string{"-a2a-mcp-token", "-a2a-inject", "-a2a-door", "-kube-proxy-tls", "-credential-proxy-control", "-profile-identities", "-report-seed-grant"}
	var listed []string
	for _, form := range OperatorSecretNameForms() {
		if !form.VolumeRefused && form.kind == operatorSecretNameEnding {
			listed = append(listed, form.part)
		}
	}
	if !reflect.DeepEqual(listed, endings) {
		t.Fatalf("the endings of the list that the volume refusals do not read are %v, expected %v", listed, endings)
	}
	var reserved []string
	for _, agent := range []string{testMCPAgentName, "another", "a"} {
		for _, ending := range endings {
			reserved = append(reserved, agent+ending)
		}
		reserved = append(reserved, A2ACredentialSecretNames(agent)...)
		reserved = append(reserved, agent+"-inference-key-platform", agent+"-bus-run-20261207t0101")
	}
	reserved = append(reserved, InferenceCallerKeysSecretName)
	for _, name := range reserved {
		if !IsExternalMCPReservedSecretName(name) {
			t.Errorf("%q is not reserved", name)
		}
	}
	other := []string{
		"datadog-mcp", "", "team-credentials", "kube-proxy-tls", "a2a-door",
		testMCPAgentName + "-a2a-door-copy", testMCPAgentName + "-shell-authorized-keys",
		// The form of a bus migration run's Secret with no agent part or no run part.
		"-bus-run-20261207t0101", testMCPAgentName + "-bus-run-", testMCPAgentName + "-bus-run",
	}
	other = append(other, endings...)
	for _, name := range other {
		if IsExternalMCPReservedSecretName(name) {
			t.Errorf("%q is reserved", name)
		}
	}
	// The shared rule of the two first families does not read the new endings.
	for _, ending := range endings {
		if IsOperatorCredentialSecretName(testMCPAgentName + ending) {
			t.Errorf("IsOperatorCredentialSecretName reports %q", testMCPAgentName+ending)
		}
	}
}

// An item whose credentialsRef names the Secret of a forge's credentialsRef
// is left out, with a warning for its position, and it does not take the
// place of a later item. The compare reads the forge of any provider, also
// one that ForgeCredentialSecretNames leaves out. With no forge that names
// the Secret, the same item is given to the broker.
func TestAnExternalMCPCredentialsRefMayNotNameAForgeCredentialSecret(t *testing.T) {
	github := &PlatformAgentIntegrationSpec{
		IntegrationSpec: IntegrationSpec{Forges: []ForgeSpec{{
			Name: "ghes", Provider: GitProviderGitHub, Host: "ghes.example.com",
			CredentialsRef: &ForgeCredentialsRef{Name: " ghes-token "},
		}}},
		MCPServers: []ExternalMCPServerSpec{datadogItem("datadoghq.com", "ghes-token", "token")},
	}
	if names := github.ForgeCredentialSecretNames(); len(names) != 0 {
		t.Fatalf("the forge credential Secrets are %v, expected none for the provider github", names)
	}
	if got := github.ValidExternalMCPServers(); len(got) != 0 {
		t.Errorf("got %v, expected no item: a forge of the provider github names the Secret", got)
	}

	forges := IntegrationSpec{Forges: []ForgeSpec{{
		Name: "gitea", Provider: GitProviderGitea, Host: "gitea.example.com",
		CredentialsRef: &ForgeCredentialsRef{Name: "gitea-token"},
	}}}
	in := &PlatformAgentIntegrationSpec{
		IntegrationSpec: forges,
		MCPServers: []ExternalMCPServerSpec{
			datadogItem("datadoghq.com", "gitea-token", "token"),
			datadogItem("datadoghq.eu", "datadog-mcp", "k"),
		},
	}
	if names := in.ForgeCredentialSecretNames(); !reflect.DeepEqual(names, []string{"gitea-token"}) {
		t.Fatalf("the forge credential Secrets are %v, expected only gitea-token", names)
	}
	got := in.ValidExternalMCPServers()
	if len(got) != 1 || got[0].CredentialsRef.Name != "datadog-mcp" {
		t.Errorf("got %v, expected only the item with the Secret datadog-mcp", got)
	}
	warnings := in.ExternalMCPServerWarnings()
	if len(warnings) != 1 || !strings.HasPrefix(warnings[0], "spec.integration.mcpServers[0] ") {
		t.Errorf("got the warnings %q, expected one for item 0", warnings)
	}
	if !in.ExternalMCPCredentialsRefNamesForgeSecret("gitea-token") || in.ExternalMCPCredentialsRefNamesForgeSecret("datadog-mcp") || in.ExternalMCPCredentialsRefNamesForgeSecret("") {
		t.Errorf("ExternalMCPCredentialsRefNamesForgeSecret does not hold the forge Secret alone")
	}

	noForge := &PlatformAgentIntegrationSpec{MCPServers: in.MCPServers[:1]}
	if got := noForge.ValidExternalMCPServers(); len(got) != 1 {
		t.Errorf("with no forge that names the Secret, got %v, expected the item", got)
	}
	var absent *PlatformAgentIntegrationSpec
	if absent.ExternalMCPCredentialsRefNamesForgeSecret("gitea-token") {
		t.Errorf("no integration names a forge Secret")
	}
}

// The rule takes the endings of the bus Secrets from A2ACredentialSecretNames
// with no agent name. That holds only while each of those names is the
// agent's name and an ending.
func TestEachBusSecretNameIsTheAgentNameAndAnEnding(t *testing.T) {
	endings := A2ACredentialSecretNames("")
	names := A2ACredentialSecretNames(testMCPAgentName)
	if len(endings) == 0 || len(endings) != len(names) {
		t.Fatalf("got %d endings and %d names", len(endings), len(names))
	}
	for i, ending := range endings {
		if !strings.HasPrefix(ending, "-") || names[i] != testMCPAgentName+ending {
			t.Errorf("the bus Secret name %q is not the agent's name and the ending %q", names[i], ending)
		}
	}
}

// An item that the operator leaves out is named by its position, and by
// nothing of its content; an item that it gives to the broker is not named.
func TestExternalMCPServerWarningsNameEachItemLeftOut(t *testing.T) {
	in := &PlatformAgentIntegrationSpec{MCPServers: []ExternalMCPServerSpec{
		datadogItem("datadoghq.eu", "s", "k"),
		datadogItem("datadoghq.eu", "s", "k"),
		{Name: "other", Site: "site.example", CredentialsRef: ExternalMCPCredentialsRef{Name: "s", Key: "k"}},
	}}
	got := in.ExternalMCPServerWarnings()
	if len(got) != 2 {
		t.Fatalf("got %d warnings, expected one for each of the items 1 and 2: %q", len(got), got)
	}
	for i, position := range []string{"spec.integration.mcpServers[1]", "spec.integration.mcpServers[2]"} {
		if !strings.HasPrefix(got[i], position+" ") {
			t.Errorf("warning %d is %q, expected it to start with %s", i, got[i], position)
		}
		if strings.Contains(got[i], "site.example") || strings.Contains(got[i], "other") {
			t.Errorf("warning %d carries a value of the item: %q", i, got[i])
		}
	}
	if got := (&PlatformAgentIntegrationSpec{MCPServers: in.MCPServers[:1]}).ExternalMCPServerWarnings(); got != nil {
		t.Errorf("an item that the operator gives to the broker has the warning %q", got)
	}
	var absent *PlatformAgentIntegrationSpec
	if got := absent.ExternalMCPServerWarnings(); got != nil {
		t.Errorf("no integration gives %q", got)
	}
}

// The Secrets that only the broker's pod mounts are the forge credentials and
// the external MCP server credentials, and the refusal of a user-authored
// reference reads each item, also one the operator does not render.
func TestBrokerCredentialSecretNamesAndRoutes(t *testing.T) {
	in := &PlatformAgentIntegrationSpec{
		IntegrationSpec: IntegrationSpec{Forges: []ForgeSpec{{
			Name: "gitea", Provider: GitProviderGitea, Host: "gitea.example.com",
			CredentialsRef: &ForgeCredentialsRef{Name: "gitea-token"},
		}}},
		MCPServers: []ExternalMCPServerSpec{
			datadogItem("datadoghq.eu", "datadog-mcp", "token"),
			datadogItem("not-a-site", "second-secret", "token"),
			datadogItem("datadoghq.com", "gitea-token", "token"),
		},
	}
	want := []string{"gitea-token", "datadog-mcp", "second-secret"}
	if got := in.BrokerCredentialSecretNames(); !reflect.DeepEqual(got, want) {
		t.Errorf("BrokerCredentialSecretNames = %v, expected %v", got, want)
	}
	var absent *PlatformAgentIntegrationSpec
	if got := absent.BrokerCredentialSecretNames(); got != nil {
		t.Errorf("no integration gives %v", got)
	}

	secretVolume := corev1.Volume{Name: "v", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "datadog-mcp"}}}
	if routes := in.BrokerCredentialRoutes(secretVolume); len(routes) != 1 || routes[0].Secret != "datadog-mcp" || routes[0].Source != BusCredentialRouteVolumeSource {
		t.Errorf("a secret volume of the server's Secret gives %v", routes)
	}
	projected := corev1.Volume{Name: "v", VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{
		{ConfigMap: &corev1.ConfigMapProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "datadog-mcp"}}},
		{Secret: &corev1.SecretProjection{LocalObjectReference: corev1.LocalObjectReference{Name: "second-secret"}}},
	}}}}
	if routes := in.BrokerCredentialRoutes(projected); len(routes) != 1 || routes[0].Secret != "second-secret" || routes[0].Source != 1 {
		t.Errorf("a projected source of the server's Secret gives %v", routes)
	}
	other := corev1.Volume{Name: "v", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "own"}}}
	if routes := in.BrokerCredentialRoutes(other); len(routes) != 0 {
		t.Errorf("a Secret that the declaration does not name gives %v", routes)
	}
}

// The volume name prefix is reserved with the forge prefixes, so that the
// checks of a user-authored volume or mount refuse it.
func TestTheExternalMCPVolumePrefixIsReserved(t *testing.T) {
	if !slices.Contains(ReservedVolumePrefixes, ExternalMCPCredentialVolumePrefix) {
		t.Fatal("ReservedVolumePrefixes does not hold the external MCP prefix")
	}
	if !IsForgeCredentialVolumeName(ExternalMCPCredentialVolumePrefix + ExternalMCPServerDatadog) {
		t.Error("the reserved-name check does not refuse the external MCP volume name")
	}
	if !IsSensitiveEnvVar("EXTERNAL_MCP_SERVERS_CONFIG") {
		t.Error("EXTERNAL_MCP_SERVERS_CONFIG is not a reserved variable name")
	}
}

// ExternalMCPServerNames gives each code entry once, in order. The operator
// gives these names to a profile worker, which leaves such a server out of a
// persona.
func TestExternalMCPServerNamesAreTheCodeEntriesInOrder(t *testing.T) {
	if got, want := ExternalMCPServerNames(), []string{ExternalMCPServerDatadog}; !slices.Equal(got, want) {
		t.Errorf("ExternalMCPServerNames() = %v, want %v", got, want)
	}
	// With a second entry the names are in order, whatever the map gives.
	const first = "a-server"
	externalMCPServerSites[first] = nil
	t.Cleanup(func() { delete(externalMCPServerSites, first) })
	if got, want := ExternalMCPServerNames(), []string{first, ExternalMCPServerDatadog}; !slices.Equal(got, want) {
		t.Errorf("with a second entry ExternalMCPServerNames() = %v, want %v", got, want)
	}
}
