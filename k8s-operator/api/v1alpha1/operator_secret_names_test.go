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
	"reflect"
	"strings"
	"testing"
)

// The list has the name form of each Secret that the operator writes, in the
// form that the documents write, and the mark of the forms that the volume
// refusals read. A form that leaves the list, a new one, or a changed mark
// fails here: the rule of the volume refusals must not get a name form
// without a row on the upgrade page.
func TestOperatorSecretNameFormsIsTheListOfTheForms(t *testing.T) {
	type row struct {
		form          string
		volumeRefused bool
	}
	want := []row{
		{"<name>-a2a-nats-creds", true},
		{"<name>-a2a-nats-config", true},
		{"<name>-a2a-callout-keys", true},
		{"<name>-a2a-nats-tls", true},
		{"<name>-a2a-nats-ca", true},
		{"<name>-a2a-task-signing-key", true},
		{"<name>-a2a-session-signing-key", true},
		{"<name>-a2a-cap-signing-key", true},
		{"<name>-inference-key-<class>", true},
		{"litellm-caller-keys", true},
		{"<name>-a2a-mcp-token", false},
		{"<name>-a2a-inject", false},
		{"<name>-a2a-door", false},
		{"<name>-kube-proxy-tls", false},
		{"<name>-credential-proxy-control", false},
		{"<name>-profile-identities", false},
		{"<name>-report-seed-grant", false},
		{"<name>-bus-run-<run>", false},
		{"<name>-hermes-cron-originals-<profilehash>", false},
	}
	var got []row
	for _, form := range OperatorSecretNameForms() {
		got = append(got, row{form.Form, form.VolumeRefused})
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("the list is\n%v\nexpected\n%v", got, want)
	}
}

// Each name that a name function of this package builds has exactly one form
// of the list, for an agent of any name, and the two rules read the list: the
// rule of credentialsRef each form, the volume refusals the forms with the
// mark.
func TestEachOperatorSecretNameHasOneFormOfTheList(t *testing.T) {
	for _, agent := range []string{testMCPAgentName, "a", strings.Repeat("a", 60)} {
		names := map[string]string{
			InferenceKeySecretName(agent, "agent"):                "<name>-inference-key-<class>",
			InferenceCallerKeysSecretName:                         "litellm-caller-keys",
			A2AMCPTokenSecretName(agent):                          "<name>-a2a-mcp-token",
			A2AInjectName(agent):                                  "<name>-a2a-inject",
			A2ADoorName(agent):                                    "<name>-a2a-door",
			KubeProxyTLSSecretName(agent):                         "<name>-kube-proxy-tls",
			CredentialProxyControlSecretName(agent):               "<name>-credential-proxy-control",
			ProfileIdentitiesSecretName(agent):                    "<name>-profile-identities",
			ReportSeedGrantSecretName(agent):                      "<name>-report-seed-grant",
			agent + BusRunSecretInfix + "20261207t0101":           "<name>-bus-run-<run>",
			agent + HermesCronOriginalsSecretInfix + "a92c36e66a": "<name>-hermes-cron-originals-<profilehash>",
		}
		for _, name := range A2ACredentialSecretNames(agent) {
			names[name] = "<name>" + strings.TrimPrefix(name, agent)
		}
		for name, want := range names {
			var got []string
			refused := false
			for _, form := range OperatorSecretNameForms() {
				if form.Matches(name) {
					got = append(got, form.Form)
					refused = refused || form.VolumeRefused
				}
			}
			if !reflect.DeepEqual(got, []string{want}) {
				t.Errorf("%q has the forms %v, expected only %q", name, got, want)
			}
			if !IsOperatorSecretName(name) || !IsExternalMCPReservedSecretName(name) {
				t.Errorf("%q: IsOperatorSecretName and IsExternalMCPReservedSecretName must both report it", name)
			}
			if got := IsOperatorCredentialSecretName(name); got != refused {
				t.Errorf("%q: IsOperatorCredentialSecretName is %v, the mark of its form is %v", name, got, refused)
			}
		}
	}
	// A fixed part alone, with no agent part or no last part, has no form.
	for _, name := range []string{
		"", "team-credentials", "-kube-proxy-tls", "-a2a-inject", "kube-proxy-tls",
		"-inference-key-agent", testMCPAgentName + "-inference-key-", "-bus-run-20261207t0101",
		testMCPAgentName + "-bus-run-", "litellm-caller-keys-copy", SharedCredentialsSecretName,
		testMCPAgentName + "-shell-authorized-keys",
	} {
		if IsOperatorSecretName(name) {
			t.Errorf("%q has a form of the list", name)
		}
	}
}

// The key rule reads the shared credentials Secret by its default name and
// the keys of the list. Another key of that Secret, and a listed key in a
// Secret with another name, are not refused.
func TestIsSharedCredentialsSecretKey(t *testing.T) {
	keys := SharedCredentialsSecretKeys()
	if len(keys) == 0 {
		t.Fatal("the list of keys is empty")
	}
	for _, key := range keys {
		if !IsSharedCredentialsSecretKey(SharedCredentialsSecretName, key) {
			t.Errorf("key %q of %q is not refused", key, SharedCredentialsSecretName)
		}
		if IsSharedCredentialsSecretKey("team-credentials", key) {
			t.Errorf("key %q of a Secret with another name is refused", key)
		}
	}
	for _, key := range []string{"DD_API_KEY", "datadog-api-key", "api_server_key", "API_SERVER_KEY_2", ""} {
		if IsSharedCredentialsSecretKey(SharedCredentialsSecretName, key) {
			t.Errorf("key %q of %q is refused", key, SharedCredentialsSecretName)
		}
	}
	// The returned list is a copy: a caller cannot change the rule.
	keys[0] = "CHANGED"
	if IsSharedCredentialsSecretKey(SharedCredentialsSecretName, "CHANGED") {
		t.Error("a change of the returned list changed the rule")
	}
}

// An item whose credentialsRef names a listed key of the shared credentials
// Secret is left out and named in a warning. An item that names another key
// of that Secret is given to the broker, and the item left out hides no later
// item.
func TestASharedCredentialsKeyItemIsLeftOut(t *testing.T) {
	item := func(key string) ExternalMCPServerSpec {
		return ExternalMCPServerSpec{
			Name: ExternalMCPServerDatadog, Site: "datadoghq.com",
			CredentialsRef: ExternalMCPCredentialsRef{Name: SharedCredentialsSecretName, Key: key},
		}
	}
	for _, key := range SharedCredentialsSecretKeys() {
		in := &PlatformAgentIntegrationSpec{MCPServers: []ExternalMCPServerSpec{item(key), item("DD_API_KEY")}}
		valid := in.ValidExternalMCPServers()
		if len(valid) != 1 || valid[0].CredentialsRef.Key != "DD_API_KEY" {
			t.Errorf("key %q: the valid items are %v, expected only the item with the key DD_API_KEY", key, valid)
		}
		warnings := in.ExternalMCPServerWarnings()
		if len(warnings) != 1 || !strings.Contains(warnings[0], "spec.integration.mcpServers[0]") ||
			!strings.Contains(warnings[0], "a key of the shared credentials Secret") {
			t.Errorf("key %q: the warnings are %v, expected one for item 0 that names the key rule", key, warnings)
		}
		if strings.Contains(strings.Join(warnings, " "), key) {
			t.Errorf("key %q: a warning names the key", key)
		}
	}
}
