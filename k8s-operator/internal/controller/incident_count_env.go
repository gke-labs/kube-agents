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
	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The incident count's two settings. The session server in the platform-agent
// container counts open incident pull requests from a listing the broker
// keeps only while the same two settings say the count runs
// (proposal_listing_default_on in credential_proxy.py), so the two containers
// must hold the same values. Only spec.deployment.env sets them.
const (
	// envIncidentTriageOpenPullRequest is the switch: "true" has an event
	// triage open its recommended fix as a pull request
	// (INCIDENT_TRIAGE_OPEN_PR_ENV in session_kv_server.py).
	envIncidentTriageOpenPullRequest = "INCIDENT_TRIAGE_OPEN_PULL_REQUEST"
	// envIncidentTriageMaxOpenPullRequests is the most such pull requests
	// open at once (INCIDENT_TRIAGE_MAX_OPEN_PR_ENV in session_kv_server.py).
	envIncidentTriageMaxOpenPullRequests = "INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS"
)

// isIncidentCountEnv reports whether name is one of the two settings.
func isIncidentCountEnv(name string) bool {
	return name == envIncidentTriageOpenPullRequest || name == envIncidentTriageMaxOpenPullRequests
}

// incidentCountEnv is the two settings as the broker gets them: the entries
// safeSandboxEnvOverrides passes to the platform-agent container, which are
// spec.deployment.env's literal ones. A valueFrom entry reaches neither
// container. Nothing else sets either name on either container: the broker's
// merge reserves both (mergeCredentialProxyEnv), and buildPodTemplateSpec
// drops both from an AgentPlugin's spec.env, which reaches the agent only.
func incidentCountEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var settings []corev1.EnvVar
	for _, env := range safeSandboxEnvOverrides(agent.Spec.Deployment.Env) {
		if isIncidentCountEnv(env.Name) {
			settings = append(settings, env)
		}
	}
	return settings
}
