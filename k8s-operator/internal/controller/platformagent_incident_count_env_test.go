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
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// incidentCountPluginOwnEnv is a variable of the plugin's own, which every
// render below gives the plugin: it reaching the platform-agent container
// shows the plugin's env was merged, so an absent incident setting was dropped
// by name and not with the whole plugin.
const incidentCountPluginOwnEnv = "PLUGIN_OWN_KEY"

// incidentCountRender is the two containers the incident count runs across,
// rendered from one PlatformAgent and one AgentPlugin: the platform-agent
// container, where the session server counts, and the broker, which keeps the
// listing it counts from.
func incidentCountRender(t *testing.T, crEnv, pluginEnv []corev1.EnvVar) (agentEnv, brokerEnv []corev1.EnvVar) {
	t.Helper()
	agent := a2aTestAgent()
	if crEnv != nil {
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: crEnv}
	}
	pluginEnv = append([]corev1.EnvVar{{Name: incidentCountPluginOwnEnv, Value: "kept"}}, pluginEnv...)
	plugins := []*agentv1alpha1.AgentPlugin{{
		ObjectMeta: metav1.ObjectMeta{Name: "incidentsettings", Namespace: agent.Namespace},
		Spec:       agentv1alpha1.AgentPluginSpec{Env: pluginEnv},
	}}
	pod := buildPodTemplateSpec(agent, "", "", "", "", plugins, renderOptions{})
	agentEnv = containerByName(t, pod.Spec.Containers, platformAgentContainerName).Env
	brokerEnv = buildCredentialProxyContainerForPlugins(agent, plugins, allBrokerCallersOwned, credentialProxyProfileConfig{}, false).Env
	if got := incidentCountEntries(agentEnv, incidentCountPluginOwnEnv); len(got) != 1 || got[0].Value != "kept" {
		t.Fatalf("%s on the platform-agent container = %+v, want one entry \"kept\": the plugin's env was not merged", incidentCountPluginOwnEnv, got)
	}
	return agentEnv, brokerEnv
}

func incidentCountEntries(env []corev1.EnvVar, name string) []corev1.EnvVar {
	var found []corev1.EnvVar
	for _, e := range env {
		if e.Name == name {
			found = append(found, e)
		}
	}
	return found
}

func incidentCountFromConfigMap(name string) corev1.EnvVar {
	return corev1.EnvVar{Name: name, ValueFrom: &corev1.EnvVarSource{ConfigMapKeyRef: &corev1.ConfigMapKeySelector{
		LocalObjectReference: corev1.LocalObjectReference{Name: "incident-settings"}, Key: name,
	}}}
}

// The session server counts open incident pull requests from a listing the
// broker keeps only while the same two settings say the count runs, so the two
// containers have to hold the same values: the PlatformAgent's literal
// spec.deployment.env entries and nothing else. An AgentPlugin's spec.env
// reaches the agent container only, so its entries for these names are dropped.
func TestTheIncidentCountSettingsAgreeOnTheAgentAndTheBroker(t *testing.T) {
	const (
		optIn = "INCIDENT_TRIAGE_OPEN_PULL_REQUEST"
		limit = "INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS"
	)
	literal := func(name, value string) corev1.EnvVar { return corev1.EnvVar{Name: name, Value: value} }
	cases := []struct {
		name      string
		crEnv     []corev1.EnvVar
		pluginEnv []corev1.EnvVar
		// want is the literal value both containers hold; a name it lacks is
		// absent from both.
		want map[string]string
	}{
		{
			name:      "a plugin sets literals and the CR does not",
			pluginEnv: []corev1.EnvVar{literal(optIn, "true"), literal(limit, "5")},
		},
		{
			name:      "a plugin sets valueFrom and the CR does not",
			pluginEnv: []corev1.EnvVar{incidentCountFromConfigMap(optIn), incidentCountFromConfigMap(limit)},
		},
		{
			name:      "the CR sets literals and a plugin sets different ones",
			crEnv:     []corev1.EnvVar{literal(optIn, "true"), literal(limit, "5")},
			pluginEnv: []corev1.EnvVar{literal(optIn, "false"), literal(limit, "0")},
			want:      map[string]string{optIn: "true", limit: "5"},
		},
		{
			name:      "the CR sets literals and a plugin sets valueFrom",
			crEnv:     []corev1.EnvVar{literal(optIn, "true"), literal(limit, "5")},
			pluginEnv: []corev1.EnvVar{incidentCountFromConfigMap(optIn), incidentCountFromConfigMap(limit)},
			want:      map[string]string{optIn: "true", limit: "5"},
		},
		{
			name:      "the CR sets the switch and a plugin sets the limit",
			crEnv:     []corev1.EnvVar{literal(optIn, "true")},
			pluginEnv: []corev1.EnvVar{literal(limit, "5")},
			want:      map[string]string{optIn: "true"},
		},
		{
			name:  "the CR sets valueFrom",
			crEnv: []corev1.EnvVar{incidentCountFromConfigMap(optIn), incidentCountFromConfigMap(limit)},
		},
		{
			name:      "the CR sets valueFrom and a plugin sets literals",
			crEnv:     []corev1.EnvVar{incidentCountFromConfigMap(optIn), incidentCountFromConfigMap(limit)},
			pluginEnv: []corev1.EnvVar{literal(optIn, "true"), literal(limit, "5")},
		},
		{
			name:  "the CR sets literals and no plugin does",
			crEnv: []corev1.EnvVar{literal(optIn, "true"), literal(limit, "5")},
			want:  map[string]string{optIn: "true", limit: "5"},
		},
		{
			name: "neither sets them",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agentEnv, brokerEnv := incidentCountRender(t, tc.crEnv, tc.pluginEnv)
			for _, name := range []string{optIn, limit} {
				want, set := tc.want[name]
				for container, env := range map[string][]corev1.EnvVar{"platform-agent": agentEnv, "broker": brokerEnv} {
					got := incidentCountEntries(env, name)
					if !set {
						if len(got) != 0 {
							t.Errorf("%s on the %s container = %+v, want no entry", name, container, got)
						}
						continue
					}
					if len(got) != 1 || got[0].ValueFrom != nil || got[0].Value != want {
						t.Errorf("%s on the %s container = %+v, want one literal entry %q", name, container, got, want)
					}
				}
			}
		})
	}
}

// Dropping a plugin's incident count entries takes nothing else with it: the
// plugin's other variables, a literal and a valueFrom, still reach the agent
// container, and still not the broker.
func TestAPluginEnvBesideTheIncidentCountSettingsStillReachesTheAgent(t *testing.T) {
	const (
		ownLiteral = "PLUGIN_OTHER_KEY"
		ownRef     = "PLUGIN_OTHER_REF"
	)
	agentEnv, brokerEnv := incidentCountRender(t, nil, []corev1.EnvVar{
		{Name: "INCIDENT_TRIAGE_OPEN_PULL_REQUEST", Value: "true"},
		{Name: ownLiteral, Value: "kept"},
		{Name: "INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS", Value: "5"},
		incidentCountFromConfigMap(ownRef),
	})
	if got := incidentCountEntries(agentEnv, ownLiteral); len(got) != 1 || got[0].Value != "kept" {
		t.Errorf("%s on the platform-agent container = %+v, want one entry \"kept\"", ownLiteral, got)
	}
	if got := incidentCountEntries(agentEnv, ownRef); len(got) != 1 || got[0].ValueFrom == nil || got[0].ValueFrom.ConfigMapKeyRef == nil {
		t.Errorf("%s on the platform-agent container = %+v, want one configMapKeyRef entry", ownRef, got)
	}
	for _, name := range []string{ownLiteral, ownRef} {
		if got := incidentCountEntries(brokerEnv, name); len(got) != 0 {
			t.Errorf("%s on the broker container = %+v, want no entry", name, got)
		}
	}
	for _, name := range []string{"INCIDENT_TRIAGE_OPEN_PULL_REQUEST", "INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS"} {
		if got := incidentCountEntries(agentEnv, name); len(got) != 0 {
			t.Errorf("%s on the platform-agent container = %+v, want no entry", name, got)
		}
	}
}

// The repository watcher reads the two settings from the gateway's environment
// after the PVC .env is applied over the container env, so the managed .env pins
// both on every install: to the literal spec.deployment.env values the two
// containers get, and to empty where the CR sets none, which every reader takes
// as unset. An unpinned key is one the agent can write in its own .env.
func TestTheManagedEnvPinsTheIncidentCountSettings(t *testing.T) {
	literal := func(name, value string) corev1.EnvVar { return corev1.EnvVar{Name: name, Value: value} }
	cases := []struct {
		name  string
		crEnv []corev1.EnvVar
		want  map[string]string
	}{
		{name: "the CR sets neither"},
		{
			name:  "the CR sets literals",
			crEnv: []corev1.EnvVar{literal(envIncidentTriageOpenPullRequest, "true"), literal(envIncidentTriageMaxOpenPullRequests, "5")},
			want:  map[string]string{envIncidentTriageOpenPullRequest: "true", envIncidentTriageMaxOpenPullRequests: "5"},
		},
		{
			name:  "the CR sets the switch only",
			crEnv: []corev1.EnvVar{literal(envIncidentTriageOpenPullRequest, "true")},
			want:  map[string]string{envIncidentTriageOpenPullRequest: "true"},
		},
		{
			name:  "the CR sets valueFrom",
			crEnv: []corev1.EnvVar{incidentCountFromConfigMap(envIncidentTriageOpenPullRequest), incidentCountFromConfigMap(envIncidentTriageMaxOpenPullRequests)},
		},
		{
			name:  "the CR sets a name twice",
			crEnv: []corev1.EnvVar{literal(envIncidentTriageMaxOpenPullRequests, "5"), literal(envIncidentTriageMaxOpenPullRequests, "9")},
			want:  map[string]string{envIncidentTriageMaxOpenPullRequests: "9"},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			if tc.crEnv != nil {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: tc.crEnv}
			}
			managed := renderManagedEnv(agent)
			pod := buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{})
			container := envValues(containerByName(t, pod.Spec.Containers, platformAgentContainerName).Env)
			for _, name := range []string{envIncidentTriageOpenPullRequest, envIncidentTriageMaxOpenPullRequests} {
				got, pinned := managedEnvValue(managed, name)
				if !pinned {
					t.Errorf("the managed .env has no %s line: the agent's own .env can set it for the watcher", name)
					continue
				}
				if got != tc.want[name] {
					t.Errorf("the managed .env pins %s=%q, want %q", name, got, tc.want[name])
				}
				// What the container env holds is what the pin has to say.
				if got != container[name] {
					t.Errorf("the managed .env pins %s=%q and the platform-agent container has %q", name, got, container[name])
				}
			}
		})
	}
}
