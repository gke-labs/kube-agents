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
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// credentialProxyPlannerProfileEnv is the profile the credential broker
	// serves a project repository's reads to
	// (credential_proxy.PLANNER_PROFILE_ENV). Unset, nobody reads one, the
	// curator included.
	credentialProxyPlannerProfileEnv = "CREDENTIAL_PROXY_PLANNER_PROFILE"
	// a2aProjectPlannerProfileEnv is the same name on the A2A gateway, for its
	// project recall on the profile-submit route.
	a2aProjectPlannerProfileEnv = "A2A_PROJECT_PLANNER_PROFILE"
)

// projectPlannerProfile is spec.projectPlanner.profile, trimmed, or "".
func projectPlannerProfile(agent *agentv1alpha1.PlatformAgent) string {
	if agent == nil || agent.Spec.ProjectPlanner == nil {
		return ""
	}
	return strings.TrimSpace(agent.Spec.ProjectPlanner.Profile)
}

// projectPlannerEnv is the planner's name under envName, or nothing when no
// planner is named: an absent variable already means nobody reads a project
// repository, so an install that names none renders what it did before.
func projectPlannerEnv(agent *agentv1alpha1.PlatformAgent, envName string) []corev1.EnvVar {
	profile := projectPlannerProfile(agent)
	if profile == "" {
		return nil
	}
	return []corev1.EnvVar{{Name: envName, Value: profile}}
}
