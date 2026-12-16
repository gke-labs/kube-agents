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
	"fmt"
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"
)

const (
	// ExternalMCPCredentialVolumePrefix starts the name of each volume the
	// operator mounts an external MCP server's credentialsRef Secret on.
	ExternalMCPCredentialVolumePrefix = "external-mcp-credentials-" // #nosec G101 -- Volume name prefix, not a credential

	// ExternalMCPServerDatadog is the code entry for Datadog's hosted MCP
	// server.
	ExternalMCPServerDatadog = "datadog"

	// externalMCPServerSkippedFmt is the warning for an item the operator
	// does not give to the broker. It names the field path and no value.
	externalMCPServerSkippedFmt = "spec.integration.mcpServers[%d] is not given to the credential broker: this operator does not know its name or its site, the list names the server a second time, its credentialsRef names the Secret of a forge's credentialsRef, or its credentialsRef names a Secret whose name has one of the forms that the field credentialsRef lists"

	// externalMCPBusRunSecretInfix is between the agent's name and the run
	// in the name of the Secret that the operator writes for a bus migration
	// run: <name>-bus-run-<run>. That Secret holds the stream digests and the
	// stream policies of the run, and no credential.
	externalMCPBusRunSecretInfix = "-bus-run-" // #nosec G101 -- Part of a Secret name, not a credential
)

// externalMCPReservedSecretEndings are the endings of the names of the
// Secrets that the operator writes beside the Secrets of
// IsOperatorCredentialSecretName: the access token of the A2A MCP server, the
// tokens of the inject door and of the A2A door, the serving key of the
// kube-proxy, the control token of the credential broker, and the profile
// identity map that the credential broker and the kube-proxy mount, which
// holds no credential. The operator package builds each name from the
// agent's name and the ending, and a test there holds each of those names,
// and the name of a bus migration run's Secret, against the rule.
var externalMCPReservedSecretEndings = []string{ // #nosec G101 -- Secret name endings, not credentials
	"-a2a-mcp-token",
	"-a2a-inject",
	"-a2a-door",
	"-kube-proxy-tls",
	"-credential-proxy-control",
	"-profile-identities",
}

// externalMCPServerSites is the closed list of sites of each code entry: the
// site domains that have a hosted server. The CRD schema holds the same list
// (ExternalMCPServerSpec), and a test holds the two equal. The broker builds
// the host from the site, so a site outside the list would send the credential
// to a host the code does not name. The Datadog list is from the vendor's site
// table and MCP setup page, read on 2026-12-03; its two government sites have
// no server.
var externalMCPServerSites = map[string][]string{
	ExternalMCPServerDatadog: {
		"datadoghq.com",
		"us3.datadoghq.com",
		"us5.datadoghq.com",
		"datadoghq.eu",
		"ap1.datadoghq.com",
		"ap2.datadoghq.com",
		"uk1.datadoghq.com",
	},
}

// ExternalMCPServerSpec turns on one external MCP server behind the
// credential broker. The server's host, path, tools and credential mode are in
// the broker's code; this item gives only the site and the credential.
// +kubebuilder:validation:XValidation:rule="self.name != 'datadog' || self.site in ['datadoghq.com', 'us3.datadoghq.com', 'us5.datadoghq.com', 'datadoghq.eu', 'ap1.datadoghq.com', 'ap2.datadoghq.com', 'uk1.datadoghq.com']",message="site is not a Datadog site with a hosted MCP server: use datadoghq.com, us3.datadoghq.com, us5.datadoghq.com, datadoghq.eu, ap1.datadoghq.com, ap2.datadoghq.com or uk1.datadoghq.com"
type ExternalMCPServerSpec struct {
	// Name is the code entry to turn on.
	// +kubebuilder:validation:Enum=datadog
	Name string `json:"name"`

	// Site selects one host from the closed list of the entry. For datadog it
	// is the site domain of the organization, such as datadoghq.eu.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	Site string `json:"site"`

	// CredentialsRef names the Secret key that holds the credential the broker
	// sends to the server. For this reference the operator mounts that one
	// key into the stateful credential broker's pod only. It mounts the key
	// for each item that it gives to the broker, also on a broker image that
	// has no code that reads it. It may not name the Secret of a forge's
	// credentialsRef, or a Secret with one of these name forms: a name that
	// ends with -a2a-nats-creds, -a2a-nats-config, -a2a-callout-keys,
	// -a2a-nats-tls, -a2a-nats-ca, -a2a-task-signing-key,
	// -a2a-session-signing-key, -a2a-cap-signing-key, -a2a-mcp-token, -a2a-inject, -a2a-door,
	// -kube-proxy-tls, -credential-proxy-control or -profile-identities, a
	// name of the form <name>-inference-key-<class> or <name>-bus-run-<run>,
	// and litellm-caller-keys. The operator leaves such an item out.
	CredentialsRef ExternalMCPCredentialsRef `json:"credentialsRef"`
}

// ExternalMCPCredentialsRef names one key of a Secret in the agent's
// namespace.
// +kubebuilder:validation:XValidation:rule="!(self.key == '.' || self.key.startsWith('..'))",message="credentialsRef.key may not be . or start with .."
type ExternalMCPCredentialsRef struct {
	// Name is the Secret's name: a lowercase DNS subdomain.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`
	Name string `json:"name"`

	// Key is the Secret key that holds the credential.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[-._a-zA-Z0-9]+$`
	Key string `json:"key"`
}

// ExternalMCPServerSites returns the closed list of sites of a code entry, or
// nil for a name that is no code entry.
func ExternalMCPServerSites(name string) []string {
	return slices.Clone(externalMCPServerSites[name])
}

// ExternalMCPServerNames returns the names of the code entries, sorted.
func ExternalMCPServerNames() []string {
	names := make([]string, 0, len(externalMCPServerSites))
	for name := range externalMCPServerSites {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

// IsOperatorCredentialSecretName reports whether name has one of these name
// forms, for a PlatformAgent of any name: a name and one of the endings of
// A2ACredentialSecretNames, <name>-inference-key-<class>, or
// InferenceCallerKeysSecretName. It is the name rule of the volume refusals:
// a volume of spec.deployment may not mount a Secret with one of these name
// forms (BusCredentialRoutes). It is also one part of
// IsExternalMCPReservedSecretName, the rule of an external MCP server's
// credentialsRef, which has more name forms. The rule reads the form of the
// name and no agent's name, so a Secret of an administrator's own that has
// such a name is refused too.
func IsOperatorCredentialSecretName(name string) bool {
	return IsA2ACredentialSecretName(name) || IsInferenceKeySecretName(name)
}

// IsExternalMCPReservedSecretName reports whether name has a form that an
// external MCP server's credentialsRef may not name: a form of
// IsOperatorCredentialSecretName, a name and one of the endings of
// externalMCPReservedSecretEndings, or <name>-bus-run-<run>. These are the
// name forms of the Secrets that the operator writes: its credential Secrets,
// the profile identity map, and the Secret of a bus migration run. The rule
// reads the form of the name and no agent's name, so a Secret of an
// administrator's own that has such a name is refused too. It says nothing of
// a Secret with another name.
func IsExternalMCPReservedSecretName(name string) bool {
	if IsOperatorCredentialSecretName(name) {
		return true
	}
	for _, ending := range externalMCPReservedSecretEndings {
		if len(name) > len(ending) && strings.HasSuffix(name, ending) {
			return true
		}
	}
	agent, run, found := strings.Cut(name, externalMCPBusRunSecretInfix)
	return found && agent != "" && run != ""
}

// ExternalMCPCredentialsRefNamesForgeSecret reports whether name is the
// Secret that the credentialsRef of a declared forge names, for a forge of
// any provider. An external MCP server's credentialsRef may not name that
// Secret: it holds the credential of the forge, and the server would get a
// key of it. The compare reads each item of the forge list, also one whose
// provider takes no credentialsRef, so it is wider than
// ForgeCredentialSecretNames.
func (in *PlatformAgentIntegrationSpec) ExternalMCPCredentialsRefNamesForgeSecret(name string) bool {
	if in == nil || name == "" {
		return false
	}
	for _, forge := range in.Forges {
		if forge.CredentialsRef != nil && strings.TrimSpace(forge.CredentialsRef.Name) == name {
			return true
		}
	}
	return false
}

// ValidExternalMCPServers returns the items the operator hands to the broker:
// each names a code entry and a site of that entry's closed list, its
// credentialsRef names no Secret of IsExternalMCPReservedSecretName and no
// Secret of a forge's credentialsRef, and a name counts once. The CRD schema
// refuses an unknown entry or site at admission, and the webhook refuses such
// a credentialsRef; this holds the same rules for a CR that reached the
// reconciler some other way.
func (in *PlatformAgentIntegrationSpec) ValidExternalMCPServers() []ExternalMCPServerSpec {
	var out []ExternalMCPServerSpec
	for _, i := range in.validExternalMCPServerIndexes() {
		out = append(out, in.MCPServers[i])
	}
	return out
}

// validExternalMCPServerIndexes returns the positions in MCPServers of the
// items ValidExternalMCPServers returns.
func (in *PlatformAgentIntegrationSpec) validExternalMCPServerIndexes() []int {
	if in == nil {
		return nil
	}
	var out []int
	seen := map[string]bool{}
	for i, server := range in.MCPServers {
		if seen[server.Name] || !slices.Contains(externalMCPServerSites[server.Name], server.Site) {
			continue
		}
		if server.CredentialsRef.Name == "" || server.CredentialsRef.Key == "" {
			continue
		}
		if IsExternalMCPReservedSecretName(server.CredentialsRef.Name) ||
			in.ExternalMCPCredentialsRefNamesForgeSecret(server.CredentialsRef.Name) {
			continue
		}
		seen[server.Name] = true
		out = append(out, i)
	}
	return out
}

// ExternalMCPServerWarnings names each item that ValidExternalMCPServers
// leaves out, by its field path. The CRD schema of this operator's version
// admits no item with an unknown entry or site, so for those this speaks only
// for a CR that a newer or an older CRD admitted. An item whose
// credentialsRef the rules above refuse reaches the reconciler on each
// install that runs without the webhook. Without the warning the item would
// turn nothing on and leave no trace.
func (in *PlatformAgentIntegrationSpec) ExternalMCPServerWarnings() []string {
	if in == nil {
		return nil
	}
	valid := in.validExternalMCPServerIndexes()
	var warnings []string
	for i := range in.MCPServers {
		if !slices.Contains(valid, i) {
			warnings = append(warnings, fmt.Sprintf(externalMCPServerSkippedFmt, i))
		}
	}
	return warnings
}

// ExternalMCPCredentialSecretNames returns the Secret names of each item's
// credentialsRef, in declaration order without duplicates. It reads each
// item, also one the operator does not hand to the broker, so that the
// refusal of a user-authored reference does not depend on the other fields.
func (in *PlatformAgentIntegrationSpec) ExternalMCPCredentialSecretNames() []string {
	if in == nil {
		return nil
	}
	var out []string
	for _, server := range in.MCPServers {
		name := server.CredentialsRef.Name
		if name != "" && !slices.Contains(out, name) {
			out = append(out, name)
		}
	}
	return out
}

// BrokerCredentialSecretNames returns the Secrets that only the credential
// broker's pod mounts: the credentialsRef Secret of each credentialed forge
// and of each external MCP server.
func (in *PlatformAgentIntegrationSpec) BrokerCredentialSecretNames() []string {
	if in == nil {
		return nil
	}
	out := in.ForgeCredentialSecretNames()
	for _, name := range in.ExternalMCPCredentialSecretNames() {
		if !slices.Contains(out, name) {
			out = append(out, name)
		}
	}
	return out
}

// BrokerCredentialRoutes lists the ways a user-authored volume would mount a
// Secret of BrokerCredentialSecretNames, either as a `secret` volume or as a
// projected `secret` source.
func (in *PlatformAgentIntegrationSpec) BrokerCredentialRoutes(v corev1.Volume) []BusCredentialRoute {
	names := in.BrokerCredentialSecretNames()
	if len(names) == 0 {
		return nil
	}
	var routes []BusCredentialRoute
	if v.Secret != nil && slices.Contains(names, v.Secret.SecretName) {
		routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: BusCredentialRouteVolumeSource, Secret: v.Secret.SecretName})
	}
	if v.Projected != nil {
		for i, src := range v.Projected.Sources {
			if src.Secret != nil && slices.Contains(names, src.Secret.Name) {
				routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: i, Secret: src.Secret.Name})
			}
		}
	}
	return routes
}
