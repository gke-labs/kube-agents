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
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// agentPluginAgentSecretSuffix ends the name of a PlatformAgent's own Secret,
// <agent name>-secrets, which an AgentPlugin secretKeyRef may not name.
const agentPluginAgentSecretSuffix = "-secrets" // #nosec G101 -- Secret name suffix, not a credential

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

// isAgentPluginReservedSecretName reports whether secretName names an
// operator-owned or PlatformAgent-owned Secret (excluding broker forge/MCP
// secrets, which are reported separately) that an AgentPlugin may not read via
// secretKeyRef.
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
	if secretName == defaultPlatformAgentSecrets {
		return true
	}
	if agent != nil {
		if agent.Name != "" && secretName == agent.Name+agentPluginAgentSecretSuffix {
			return true
		}
		if h := agent.Spec.Harness; h != nil && h.Hermes != nil {
			for _, ref := range []*corev1.SecretKeySelector{
				h.Hermes.ApiServerSecretRef,
				h.Hermes.SessionKVApiKeySecretRef,
				h.Hermes.SessionKVSaltSecretRef,
			} {
				if ref != nil && ref.Name == secretName {
					return true
				}
			}
		}
	}
	return false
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
	reserved := make(map[string]bool, len(existingEnv))
	for _, e := range existingEnv {
		reserved[e.Name] = true
	}

	var kept []corev1.EnvVar
	indexByName := make(map[string]int, len(extEnvs))
	pluginNames := make(map[string]bool, len(extEnvs))
	for _, e := range extEnvs {
		if isAgentPluginDisallowedEnvName(e.Name) || reserved[e.Name] {
			continue
		}
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil &&
			isAgentPluginForbiddenSecretName(agent, e.ValueFrom.SecretKeyRef.Name, brokerSecrets) {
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
