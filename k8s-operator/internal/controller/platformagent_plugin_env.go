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
	"fmt"
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentPluginAgentSecretSuffix ends the name of a PlatformAgent's own Secret,
// <agent name>-secrets, which an AgentPlugin secretKeyRef may not name.
const agentPluginAgentSecretSuffix = "-secrets" // #nosec G101 -- Secret name suffix, not a credential

// The classes filterAgentPluginEnvVars drops an AgentPlugin spec.env entry
// under, as pluginEnvIssues reports them on status and in the log.
const (
	agentPluginEnvDropReserved = "reserved name"
	agentPluginEnvDropRendered = "operator-rendered name"
	agentPluginEnvDropSecret   = "forbidden Secret ref"
)

// agentPluginDisallowedEnvPrefixes names prefixes reserved for the runtime,
// dynamic linker, Python interpreter, or operator-managed control surfaces.
// Custom plugins pass their own credentials and settings under plugin-specific
// names (for example EXAMPLE_MCP_TOKEN) rather than altering process loading,
// bus wiring, or harness state.
var agentPluginDisallowedEnvPrefixes = []string{
	"LD_",
	"PYTHON",
	"HERMES_",
	"A2A_",
	"NATS_",
	"CREDENTIAL_PROXY_",
	"KUBE_AGENTS_",
}

// agentPluginDisallowedEnvExact names exact environment variables (matched
// case-insensitively on uppercase) that an AgentPlugin may not set because they
// alter process execution, TLS trust roots, outbound proxy routing, cloud/kube
// credential lookup, Go runtime limits, or operator-managed API keys.
var agentPluginDisallowedEnvExact = map[string]struct{}{
	"PATH":                                   {},
	"HOME":                                   {},
	"USER":                                   {},
	"SHELL":                                  {},
	"TMPDIR":                                 {},
	"ENV":                                    {},
	"BASH_ENV":                               {},
	"CDPATH":                                 {},
	"IFS":                                    {},
	"NODE_OPTIONS":                           {},
	"NODE_EXTRA_CA_CERTS":                    {},
	"NODE_TLS_REJECT_UNAUTHORIZED":           {},
	"SSL_CERT_FILE":                          {},
	"SSL_CERT_DIR":                           {},
	"REQUESTS_CA_BUNDLE":                     {},
	"CURL_CA_BUNDLE":                         {},
	"AWS_CA_BUNDLE":                          {},
	"GRPC_DEFAULT_SSL_ROOTS_FILE_PATH":       {},
	"HTTP_PROXY":                             {},
	"HTTPS_PROXY":                            {},
	"NO_PROXY":                               {},
	"ALL_PROXY":                              {},
	"GOOGLE_APPLICATION_CREDENTIALS":         {},
	"CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": {},
	"KUBECONFIG":                             {},
	"GOMEMLIMIT":                             {},
	"GOGC":                                   {},
	"GODEBUG":                                {},
	"GOTRACEBACK":                            {},
	"API_SERVER_EXTERNAL_KEY":                {},
	"SESSION_KV_API_KEY":                     {},
	"SESSION_KV_SALT":                        {},
}

// isAgentPluginDisallowedEnvName reports whether name is reserved by the
// operator or runtime and therefore may not be supplied by an AgentPlugin.
func isAgentPluginDisallowedEnvName(name string) bool {
	if name == "" {
		return true
	}
	if agentv1alpha1.IsSensitiveEnvVar(name) || isIncidentCountEnv(name) {
		return true
	}
	if name == a2aNATSTLSServerNameEnv || name == a2aCuratorAgentEnvVar || name == agentInferenceKeyEnv {
		return true
	}
	upper := strings.ToUpper(name)
	if _, ok := agentPluginDisallowedEnvExact[upper]; ok {
		return true
	}
	for _, prefix := range agentPluginDisallowedEnvPrefixes {
		if strings.HasPrefix(upper, prefix) {
			return true
		}
	}
	return false
}

// litellmMasterKeySecretName is the chart's LiteLLM master key Secret
// (charts/kube-agents/templates/litellm.yaml).
const litellmMasterKeySecretName = "litellm-master-key" // #nosec G101 -- Secret name, not a credential

// webhookCertsSecretSuffix ends the operator's webhook certificate Secret's
// name (kube-agents.webhookCertSecretName, k8s-operator/config/certmanager).
const webhookCertsSecretSuffix = "-webhook-certs" // #nosec G101 -- part of a Secret name, not a credential

// isAgentPluginReservedSecretName reports whether secretName names an
// operator-owned or PlatformAgent-owned Secret, or one the chart creates in the
// release namespace (excluding broker forge/MCP secrets, which are reported
// separately), that an AgentPlugin may not read via secretKeyRef.
func isAgentPluginReservedSecretName(agent *agentv1alpha1.PlatformAgent, secretName string) bool {
	if secretName == "" {
		return false
	}
	// IsOperatorSecretName reads every form of OperatorSecretNameForms, so it
	// covers IsOperatorCredentialSecretName and IsInferenceKeySecretName, which
	// read subsets of the same list.
	if agentv1alpha1.IsOperatorSecretName(secretName) {
		return true
	}
	// discord-bot is the fixed Secret the A2A gateway reads its Discord token
	// from, whether or not this PlatformAgent arms a chat backend.
	if secretName == defaultPlatformAgentSecrets || secretName == a2aDiscordBotSecretName {
		return true
	}
	// Chart-created Secrets in the release namespace that no PlatformAgent
	// field names: the LiteLLM gateway's master key, and the operator's
	// webhook TLS key, <release>-webhook-certs in the chart (any release
	// name) and kubeagents-webhook-certs in the kustomize install.
	if secretName == litellmMasterKeySecretName || strings.HasSuffix(secretName, webhookCertsSecretSuffix) {
		return true
	}
	if agent != nil {
		if agent.Name != "" && secretName == agent.Name+agentPluginAgentSecretSuffix {
			return true
		}
		if slices.ContainsFunc(agentSpecSecretRefs(agent), func(ref *corev1.SecretKeySelector) bool {
			return ref != nil && ref.Name == secretName
		}) {
			return true
		}
	}
	return false
}

// agentSpecSecretRefs lists the Secret refs a PlatformAgent's spec hands to
// the operator's own containers: the Hermes API and session store keys, the
// Slack tokens (A2A gateway, credential broker) and the Teams app identity
// (Teams inbound, credential broker). Entries may be nil.
func agentSpecSecretRefs(agent *agentv1alpha1.PlatformAgent) []*corev1.SecretKeySelector {
	var refs []*corev1.SecretKeySelector
	if h := agent.Spec.Harness; h != nil && h.Hermes != nil {
		refs = append(refs, h.Hermes.ApiServerSecretRef, h.Hermes.SessionKVApiKeySecretRef, h.Hermes.SessionKVSaltSecretRef)
	}
	if in := agent.Spec.Integration; in != nil {
		if in.Slack != nil {
			refs = append(refs, in.Slack.BotTokenSecretRef, in.Slack.AppTokenSecretRef)
		}
		if in.Teams != nil {
			refs = append(refs, in.Teams.AppIdSecretRef, in.Teams.AppPasswordSecretRef)
		}
	}
	return refs
}

// isAgentPluginForbiddenSecretName reports whether secretName is forbidden for
// an AgentPlugin secretKeyRef, covering both credential-proxy broker Secrets
// and operator/PlatformAgent Secrets.
func isAgentPluginForbiddenSecretName(agent *agentv1alpha1.PlatformAgent, secretName string, brokerSecrets []string) bool {
	if secretName == "" {
		return false
	}
	return slices.Contains(brokerSecrets, secretName) || isAgentPluginReservedSecretName(agent, secretName)
}

// filterAgentPluginEnvVars returns the deduplicated subset of the AgentPlugin
// spec.env entries in extEnvs (extractAgentPluginEnvVars' output) allowed onto
// the platform-agent container, together with the set of surviving plugin env
// var names (so withoutEnvNames can omit them from hermes-bridge).
//
// Entries are dropped when:
//   - the name is disallowed by isAgentPluginDisallowedEnvName,
//   - the name is already present in existingEnv (plugins never overwrite
//     operator-rendered env vars), or
//   - the entry uses secretKeyRef pointing at a broker or operator/agent Secret.
func filterAgentPluginEnvVars(agent *agentv1alpha1.PlatformAgent, extEnvs []corev1.EnvVar, existingEnv []corev1.EnvVar) ([]corev1.EnvVar, map[string]bool) {
	if len(extEnvs) == 0 {
		return nil, nil
	}
	var brokerSecrets []string
	if agent != nil && agent.Spec.Integration != nil {
		brokerSecrets = agent.Spec.Integration.BrokerCredentialSecretNames()
	}
	rendered := make(map[string]bool, len(existingEnv))
	for _, e := range existingEnv {
		rendered[e.Name] = true
	}

	var kept []corev1.EnvVar
	indexByName := make(map[string]int, len(extEnvs))
	pluginNames := make(map[string]bool, len(extEnvs))
	for _, e := range extEnvs {
		if agentPluginEnvDropClass(agent, e, rendered, brokerSecrets) != "" {
			continue
		}
		if idx, exists := indexByName[e.Name]; exists {
			kept[idx] = e
		} else {
			indexByName[e.Name] = len(kept)
			kept = append(kept, e)
		}
		pluginNames[e.Name] = true
	}
	if len(kept) == 0 {
		return nil, nil
	}
	return kept, pluginNames
}

// withoutEnvNames returns a copy of c whose env omits every name in names.
// The hermes-bridge render copies the finished platform-agent container, and
// AgentPlugin env belongs on that container alone.
func withoutEnvNames(c corev1.Container, names map[string]bool) corev1.Container {
	if len(names) == 0 {
		return c
	}
	env := make([]corev1.EnvVar, 0, len(c.Env))
	for _, e := range c.Env {
		if !names[e.Name] {
			env = append(env, e)
		}
	}
	c.Env = env
	return c
}

// agentPluginEnvDropClass returns the class filterAgentPluginEnvVars drops e
// under, or "" when e is kept. rendered holds the names the operator renders
// on the platform-agent container.
func agentPluginEnvDropClass(agent *agentv1alpha1.PlatformAgent, e corev1.EnvVar, rendered map[string]bool, brokerSecrets []string) string {
	switch {
	case isAgentPluginDisallowedEnvName(e.Name):
		return agentPluginEnvDropReserved
	case rendered[e.Name]:
		return agentPluginEnvDropRendered
	case e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil &&
		isAgentPluginForbiddenSecretName(agent, e.ValueFrom.SecretKeyRef.Name, brokerSecrets):
		return agentPluginEnvDropSecret
	}
	return ""
}

// agentPluginRenderedEnvNames returns the names the operator renders on the
// platform-agent container for agent, from a render with no plugins.
// Options the status pass does not have (OTLP discovery, the held GitHub
// org, inference keys, optional profiles) are left at their zero values, so
// a name only one of those options renders can be reported differently from
// the live render. The report is informational: filterAgentPluginEnvVars in
// buildPodTemplateSpec is what decides which entries reach the container.
func agentPluginRenderedEnvNames(agent *agentv1alpha1.PlatformAgent, imageVolumeSupported bool) map[string]bool {
	if agent == nil {
		return nil
	}
	pt := buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{imageVolumeSupported: imageVolumeSupported})
	names := map[string]bool{}
	for _, c := range pt.Spec.Containers {
		if c.Name != platformAgentContainerName {
			continue
		}
		for _, e := range c.Env {
			names[e.Name] = true
		}
	}
	return names
}

// pluginEnvIssues reports the spec.env entries of plugin that
// filterAgentPluginEnvVars drops, by index, name and class (and the Secret
// name for a refused secretKeyRef); it never reports a value. It mirrors that
// filter as pluginConfigIssues mirrors the spec.config allowlist, so the
// findings are surfaced on status and logged once rather than logged from the
// render path on every reconcile. rendered is agentPluginRenderedEnvNames'
// result, computed once per pass by the caller.
func pluginEnvIssues(agent *agentv1alpha1.PlatformAgent, plugin *agentv1alpha1.AgentPlugin, rendered map[string]bool) []string {
	if plugin == nil || len(plugin.Spec.Env) == 0 {
		return nil
	}
	var brokerSecrets []string
	if agent != nil && agent.Spec.Integration != nil {
		brokerSecrets = agent.Spec.Integration.BrokerCredentialSecretNames()
	}
	var issues []string
	for i, e := range plugin.Spec.Env {
		switch class := agentPluginEnvDropClass(agent, e, rendered, brokerSecrets); class {
		case "":
		case agentPluginEnvDropSecret:
			issues = append(issues, fmt.Sprintf("Ignored spec.env[%d] %s: %s (Secret %s).", i, e.Name, class, e.ValueFrom.SecretKeyRef.Name))
		default:
			issues = append(issues, fmt.Sprintf("Ignored spec.env[%d] %s: %s.", i, e.Name, class))
		}
	}
	return issues
}

// anyAgentPluginSetsEnv reports whether any of plugins declares spec.env, so a
// status pass renders the operator's env names only when a plugin needs them.
func anyAgentPluginSetsEnv(plugins []*agentv1alpha1.AgentPlugin) bool {
	return slices.ContainsFunc(plugins, func(p *agentv1alpha1.AgentPlugin) bool {
		return p != nil && len(p.Spec.Env) > 0
	})
}
