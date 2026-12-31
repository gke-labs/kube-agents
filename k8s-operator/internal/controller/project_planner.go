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
	"encoding/json"
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// credentialProxyPlannerProfileEnv is the profile the credential broker
	// serves a project repository's reads to
	// (credential_proxy.PLANNER_PROFILE_ENV). Unset, nobody reads one, the
	// curator included.
	credentialProxyPlannerProfileEnv = "CREDENTIAL_PROXY_PLANNER_PROFILE" // #nosec G101 -- Env var name, not a credential

	// a2aProjectPlannerProfileEnv is the profile the gateway's project memory
	// recall serves (a2a/gateway Config.ProjectPlannerProfile).
	a2aProjectPlannerProfileEnv = "A2A_PROJECT_PLANNER_PROFILE"

	// a2aGatewayGitopsStateVolumeName mounts the managed_repos and
	// project_repos lists and the github_host key of the agent's gitops-state
	// ConfigMap into the gateway, at the path the memory package reads them
	// from (memory.ConfiguredManagedRepos, memory.ConfiguredProjectRepos): the
	// asker's half of the project records' source check. github_host is how
	// the gateway knows, as the broker does, that a GitHub Enterprise install
	// keys no github.com repository.
	a2aGatewayGitopsStateVolumeName = "gitops-state"
	a2aGatewayGitopsStateMountPath  = "/etc/gitops"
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

// gatewayAsksProjectMemory is true when the gateway runs the project memory
// recall: a planner is named and the curator, which answers it, is rendered.
func gatewayAsksProjectMemory(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aCuratorEnabled() && projectPlannerProfile(agent) != ""
}

// withGatewayProjectRecall gives the gateway container what the project
// memory recall reads, only when it runs (gatewayAsksProjectMemory): the
// planner's name, the managed and project repository lists it checks a
// record's sources against (the planner reads both), and the github_host,
// served_forges and served_forge_paths keys that say which of their entries
// the broker's gate can match. An install that names
// no planner renders the gateway it had. Both lists are optional: a
// ConfigMap without one is an empty list, so a pr or issue source passes
// only on a list that names its repository.
func withGatewayProjectRecall(agent *agentv1alpha1.PlatformAgent, spec *corev1.PodSpec, container string) {
	if !gatewayAsksProjectMemory(agent) {
		return
	}
	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != container {
			continue
		}
		c.Env = append(c.Env, projectPlannerEnv(agent, a2aProjectPlannerProfileEnv)...)
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{
			Name: a2aGatewayGitopsStateVolumeName, MountPath: a2aGatewayGitopsStateMountPath, ReadOnly: true,
		})
	}
	spec.Volumes = append(spec.Volumes, corev1.Volume{
		Name: a2aGatewayGitopsStateVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + gitopsStateConfigMapSuffix},
			Items: []corev1.KeyToPath{
				{Key: gitopsStateManagedReposKey, Path: gitopsStateManagedReposKey},
				{Key: gitopsStateProjectReposKey, Path: gitopsStateProjectReposKey},
				{Key: gitopsStateGitHubHostKey, Path: gitopsStateGitHubHostKey},
				{Key: gitopsStateServedForgesKey, Path: gitopsStateServedForgesKey},
				{Key: gitopsStateServedForgePathsKey, Path: gitopsStateServedForgePathsKey},
			},
			DefaultMode: ptr.To(int32(0444)),
			Optional:    ptr.To(true),
		}},
	})
}

// declaredServedForges is the served_forges value and whether the key is
// written: only while the gateway runs the project recall, the one reader.
func declaredServedForges(agent *agentv1alpha1.PlatformAgent) (string, bool) {
	if !gatewayAsksProjectMemory(agent) {
		return "", false
	}
	return servedForgesJSON(brokerForges(agent)), true
}

// servedForgesJSON is the "<provider>:<host>" of each forge the broker is
// handed, sorted and without repeats: the providers.registry's forge name
// and hosts[0] for that configuration, which prefix every key its gate
// matches. No configuration (nil) is the broker's GitHub-only default,
// github.com. Provider and host are lower-cased and trimmed as the
// registry's loader does; BrokerForges has already folded each provider's
// host spellings to its canonical host.
func servedForgesJSON(forges []agentv1alpha1.BrokerForge) string {
	served := []string{agentv1alpha1.GitProviderGitHub + ":" + agentv1alpha1.DefaultGitHubHost}
	if forges != nil {
		served = served[:0]
		for _, f := range forges {
			entry := servedForgeEntry(f)
			if !slices.Contains(served, entry) {
				served = append(served, entry)
			}
		}
	}
	slices.Sort(served)
	document, _ := json.Marshal(served)
	return string(document)
}

// servedForgeEntry is a forge's "<provider>:<host>", lower-cased and trimmed
// as the registry's loader reads them.
func servedForgeEntry(f agentv1alpha1.BrokerForge) string {
	return strings.ToLower(strings.TrimSpace(f.Provider)) + ":" + strings.ToLower(strings.TrimSpace(f.Host))
}

// declaredServedForgePaths is the served_forge_paths value and whether the
// key is written: under the rule declaredServedForges writes served_forges
// by, from the same forge configuration.
func declaredServedForgePaths(agent *agentv1alpha1.PlatformAgent) (string, bool) {
	if !gatewayAsksProjectMemory(agent) {
		return "", false
	}
	return servedForgePathsJSON(brokerForges(agent)), true
}

// servedForgePathsJSON is a JSON object keyed by each servedForgesJSON entry:
// the forge's allowedPaths as the broker is handed them, in that order, or
// null when it has none. The broker reads none, or an empty list, as the
// whole host (`if self.allowed_paths and ...` in each provider's parse), and
// GitHub's entry never carries any. No configuration (nil) is github.com with
// null. A second forge at an entry already listed is left out, as
// servedForgesJSON leaves it out. json.Marshal sorts the keys.
func servedForgePathsJSON(forges []agentv1alpha1.BrokerForge) string {
	paths := map[string][]string{agentv1alpha1.GitProviderGitHub + ":" + agentv1alpha1.DefaultGitHubHost: nil}
	if forges != nil {
		paths = make(map[string][]string, len(forges))
		for _, f := range forges {
			entry := servedForgeEntry(f)
			if _, listed := paths[entry]; listed {
				continue
			}
			var allowed []string
			if len(f.AllowedPaths) > 0 {
				allowed = slices.Clone(f.AllowedPaths)
			}
			paths[entry] = allowed
		}
	}
	document, _ := json.Marshal(paths)
	return string(document)
}
