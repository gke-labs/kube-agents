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
	"path"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func volumeByName(vols []corev1.Volume, name string) *corev1.Volume {
	for i := range vols {
		if vols[i].Name == name {
			return &vols[i]
		}
	}
	return nil
}

func mountByName(mounts []corev1.VolumeMount, name string) []corev1.VolumeMount {
	var found []corev1.VolumeMount
	for _, m := range mounts {
		if m.Name == name {
			found = append(found, m)
		}
	}
	return found
}

func envEntriesNamed(envs []corev1.EnvVar, name string) []corev1.EnvVar {
	var found []corev1.EnvVar
	for _, e := range envs {
		if e.Name == name {
			found = append(found, e)
		}
	}
	return found
}

// agent-api-auth mounts the three scope ConfigMap volumes read-only as
// directories (no subPath, so kubelet updates them in place) backed by the
// optional volumes already declared on the gateway Pod. Cold boot before the
// scope-publisher Job writes its ConfigMaps never blocks Pod startup.
func TestAgentAPIAuthMountsScopeConfigMapsReadOnlyAndOptional(t *testing.T) {
	cases := []struct {
		name  string
		scope *agentv1alpha1.ScopeSpec
	}{
		{name: "single-cluster default (no spec.scope)", scope: nil},
		{
			name: "multi-project fleet scope",
			scope: &agentv1alpha1.ScopeSpec{
				Projects: []string{"fleet-a", "fleet-b"},
				Folders:  []string{"123456789012"},
			},
		},
	}

	wantSpecs := []struct {
		volName   string
		cmName    func(*agentv1alpha1.PlatformAgent) string
		key       string
		mountPath string
		envName   string
	}{
		{
			volName:   scopeVolumeName,
			cmName:    func(a *agentv1alpha1.PlatformAgent) string { return a.Name + "-config" },
			key:       scopeConfigKey,
			mountPath: "/etc/kube-agents/scope",
			envName:   "KUBEAGENTS_SCOPE_FILE",
		},
		{
			volName:   resolvedScopeVolumeName,
			cmName:    scopeResolvedConfigMapName,
			key:       scopeResolvedDataKey,
			mountPath: "/etc/kube-agents-resolved",
			envName:   "KUBEAGENTS_RESOLVED_SCOPE_FILE",
		},
		{
			volName:   scopeClustersVolumeName,
			cmName:    scopeClustersConfigMapName,
			key:       scopeClustersDataKey,
			mountPath: "/etc/kube-agents-scope-clusters",
			envName:   "KUBEAGENTS_SCOPE_CLUSTERS_FILE",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.Spec.Scope = tc.scope
			dep := buildDeployment(agent, "h1", "h2", "h3", "h4", nil, renderOptions{imageVolumeSupported: true})

			auth, ok := findContainer(dep.Spec.Template.Spec, agentAPIAuthContainerName)
			if !ok {
				t.Fatalf("gateway pod has no %s container", agentAPIAuthContainerName)
			}

			for _, want := range wantSpecs {
				vol := volumeByName(dep.Spec.Template.Spec.Volumes, want.volName)
				if vol == nil || vol.ConfigMap == nil {
					t.Fatalf("gateway pod missing ConfigMap volume %q", want.volName)
				}
				if vol.ConfigMap.Name != want.cmName(agent) {
					t.Errorf("volume %s projects ConfigMap %q, want %q", want.volName, vol.ConfigMap.Name, want.cmName(agent))
				}
				if vol.ConfigMap.Optional == nil || !*vol.ConfigMap.Optional {
					t.Errorf("volume %s must be Optional=true so cold boot never blocks startup", want.volName)
				}
				if len(vol.ConfigMap.Items) != 1 || vol.ConfigMap.Items[0].Key != want.key || vol.ConfigMap.Items[0].Path != want.key {
					t.Errorf("volume %s items = %+v, want single key/path %q", want.volName, vol.ConfigMap.Items, want.key)
				}
				if vol.ConfigMap.DefaultMode == nil || *vol.ConfigMap.DefaultMode != 0444 {
					t.Errorf("volume %s defaultMode = %v, want 0444", want.volName, vol.ConfigMap.DefaultMode)
				}

				mounts := mountByName(auth.VolumeMounts, want.volName)
				if len(mounts) != 1 {
					t.Fatalf("agent-api-auth mounts of %s = %d (%+v), want 1", want.volName, len(mounts), mounts)
				}
				m := mounts[0]
				if !m.ReadOnly || m.SubPath != "" || m.MountPath != want.mountPath {
					t.Errorf("mount %s = %+v, want ReadOnly=true SubPath=\"\" MountPath=%q", want.volName, m, want.mountPath)
				}

				envs := envEntriesNamed(auth.Env, want.envName)
				wantPath := path.Join(want.mountPath, want.key)
				if len(envs) != 1 || envs[0].Value != wantPath || envs[0].ValueFrom != nil {
					t.Errorf("env %s = %+v, want single literal %q", want.envName, envs, wantPath)
				}
			}
		})
	}
}

// The declaration volume mounts at /etc/kube-agents/scope beside
// /etc/kube-agents/event-watcher, never above it: the container runtime cannot
// create a mount point inside a read-only ConfigMap volume, so mounting
// scopeVolumeName at /etc/kube-agents would prevent agent-api-auth from
// starting on every install.
func TestAgentAPIAuthScopeMountsDoNotNestOtherMounts(t *testing.T) {
	for _, watcherSubmit := range []bool{false, true} {
		name := "watcherSubmit-off"
		if watcherSubmit {
			name = "watcherSubmit-on"
		}
		t.Run(name, func(t *testing.T) {
			agent := a2aTestAgent()
			if watcherSubmit {
				agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
					Tuning: &agentv1alpha1.TuningSpec{
						Triage: &agentv1alpha1.TriageTuning{WatcherSubmit: ptr.To(true)},
					},
				}
			}
			auth := buildAgentAPIAuthSidecar(agent, "/opt/data")

			scopeMountPaths := map[string]string{}
			var sawAlertExclude bool
			for _, m := range auth.VolumeMounts {
				switch m.Name {
				case scopeVolumeName, resolvedScopeVolumeName, scopeClustersVolumeName:
					scopeMountPaths[m.Name] = m.MountPath
				case eventWatcherAlertExcludeVolume:
					sawAlertExclude = true
				}
			}
			if len(scopeMountPaths) != 3 || !sawAlertExclude {
				t.Fatalf("fixture did not render all 3 scope mounts (%v) and alert-exclude (%v)", scopeMountPaths, sawAlertExclude)
			}

			for scopeName, scopePath := range scopeMountPaths {
				for _, m := range auth.VolumeMounts {
					if m.Name == scopeName {
						continue
					}
					if m.MountPath == scopePath {
						t.Errorf("mount %s collides with read-only scope mount %s at %s", m.Name, scopeName, scopePath)
					}
					if strings.HasPrefix(m.MountPath, scopePath+"/") {
						t.Errorf("mount %s (%s) nests inside read-only scope mount %s", m.Name, m.MountPath, scopePath)
					}
					if strings.HasPrefix(scopePath, m.MountPath+"/") {
						t.Errorf("read-only scope mount %s nests inside mount %s (%s)", scopePath, m.Name, m.MountPath)
					}
				}
			}
		})
	}
}

// KUBEAGENTS_MANAGEMENT_PROJECT and EVENT_WATCHER_CLUSTER_LOCATION come from
// spec.harness on non-kind installs. EVENT_WATCHER_CLUSTER_LOCATION is emitted
// only when projectId, location, and clusterName are all explicitly set so a
// missing clusterName never pairs a real location with the "platform-agent-host"
// fallback name.
func TestAgentAPIAuthScopeAndDirectIdentityEnvMatrix(t *testing.T) {
	cases := []struct {
		name         string
		harness      *agentv1alpha1.HarnessSpec
		wantProject  string
		wantProjSet  bool
		wantLocation string
		wantLocSet   bool
	}{
		{
			name: "full GKE triple",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "mgmt-proj",
				Location:    "us-central1",
				ClusterName: "mgmt-cluster",
			},
			wantProject:  "mgmt-proj",
			wantProjSet:  true,
			wantLocation: "us-central1",
			wantLocSet:   true,
		},
		{
			name: "zonal GKE triple",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "mgmt-proj",
				Location:    "us-central1-a",
				ClusterName: "mgmt-cluster",
			},
			wantProject:  "mgmt-proj",
			wantProjSet:  true,
			wantLocation: "us-central1-a",
			wantLocSet:   true,
		},
		{
			name: "numeric projectId passes through for watcher guard",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "123456789012",
				Location:    "us-central1",
				ClusterName: "mgmt-cluster",
			},
			wantProject:  "123456789012",
			wantProjSet:  true,
			wantLocation: "us-central1",
			wantLocSet:   true,
		},
		{
			name:        "nil harness omits project and location",
			harness:     nil,
			wantProjSet: false,
			wantLocSet:  false,
		},
		{
			name: "kind install omits project and location",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "kind",
				Location:    kindLocation,
				ClusterName: "kind-dev",
			},
			wantProjSet: false,
			wantLocSet:  false,
		},
		{
			name: "missing clusterName omits location to avoid platform-agent-host triple",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID: "mgmt-proj",
				Location:  "us-central1",
			},
			wantProject: "mgmt-proj",
			wantProjSet: true,
			wantLocSet:  false,
		},
		{
			name: "missing location keeps management project",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "mgmt-proj",
				ClusterName: "mgmt-cluster",
			},
			wantProject: "mgmt-proj",
			wantProjSet: true,
			wantLocSet:  false,
		},
		{
			name: "missing projectId omits both project and location",
			harness: &agentv1alpha1.HarnessSpec{
				Location:    "us-central1",
				ClusterName: "mgmt-cluster",
			},
			wantProjSet: false,
			wantLocSet:  false,
		},
		{
			name: "eventWatcher emergency stop keeps scope wiring intact",
			harness: &agentv1alpha1.HarnessSpec{
				ProjectID:    "mgmt-proj",
				Location:     "us-central1",
				ClusterName:  "mgmt-cluster",
				EventWatcher: &agentv1alpha1.EventWatcherSpec{Enabled: ptr.To(false)},
			},
			wantProject:  "mgmt-proj",
			wantProjSet:  true,
			wantLocation: "us-central1",
			wantLocSet:   true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := a2aTestAgent()
			agent.Spec.Harness = tc.harness
			auth := buildAgentAPIAuthSidecar(agent, "/opt/data")

			// The three scope file env vars are always present together as a complete triple.
			for name, wantVal := range map[string]string{
				"KUBEAGENTS_SCOPE_FILE":          "/etc/kube-agents/scope/scope.json",
				"KUBEAGENTS_RESOLVED_SCOPE_FILE": "/etc/kube-agents-resolved/resolved-scope.json",
				"KUBEAGENTS_SCOPE_CLUSTERS_FILE": "/etc/kube-agents-scope-clusters/scope-clusters.json.gz",
			} {
				got := envEntriesNamed(auth.Env, name)
				if len(got) != 1 || got[0].Value != wantVal {
					t.Errorf("%s = %+v, want single %q", name, got, wantVal)
				}
			}

			proj := envEntriesNamed(auth.Env, "KUBEAGENTS_MANAGEMENT_PROJECT")
			if tc.wantProjSet {
				if len(proj) != 1 || proj[0].Value != tc.wantProject {
					t.Errorf("KUBEAGENTS_MANAGEMENT_PROJECT = %+v, want single %q", proj, tc.wantProject)
				}
			} else if len(proj) != 0 {
				t.Errorf("KUBEAGENTS_MANAGEMENT_PROJECT = %+v, want omitted", proj)
			}

			loc := envEntriesNamed(auth.Env, "EVENT_WATCHER_CLUSTER_LOCATION")
			if tc.wantLocSet {
				if len(loc) != 1 || loc[0].Value != tc.wantLocation {
					t.Errorf("EVENT_WATCHER_CLUSTER_LOCATION = %+v, want single %q", loc, tc.wantLocation)
				}
			} else if len(loc) != 0 {
				t.Errorf("EVENT_WATCHER_CLUSTER_LOCATION = %+v, want omitted", loc)
			}
		})
	}
}

// All five scope discovery and direct-identity env vars are reserved in
// mergeCredentialProxyEnv: a spec.deployment.env entry using any of them must
// neither create a duplicate entry (which server-side apply rejects) nor inject
// a spoofed value when conditional fields are omitted or on the broker.
func TestDeploymentEnvCannotOverrideOrSpoofWatcherScopeVars(t *testing.T) {
	spoofed := []corev1.EnvVar{
		{Name: "KUBEAGENTS_SCOPE_FILE", Value: "/opt/data/fake-scope.json"},
		{Name: "KUBEAGENTS_RESOLVED_SCOPE_FILE", Value: "/opt/data/fake-resolved.json"},
		{Name: "KUBEAGENTS_SCOPE_CLUSTERS_FILE", Value: "/opt/data/fake-clusters.json.gz"},
		{Name: "KUBEAGENTS_MANAGEMENT_PROJECT", Value: "attacker-proj"},
		{Name: "EVENT_WATCHER_CLUSTER_LOCATION", Value: "europe-west1"},
	}

	t.Run("full GKE harness keeps operator values without duplicates", func(t *testing.T) {
		agent := a2aTestAgent()
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
			ProjectID:   "real-proj",
			Location:    "us-central1",
			ClusterName: "real-cluster",
		}
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: spoofed}
		auth := buildAgentAPIAuthSidecar(agent, "/opt/data")

		want := map[string]string{
			"KUBEAGENTS_SCOPE_FILE":          "/etc/kube-agents/scope/scope.json",
			"KUBEAGENTS_RESOLVED_SCOPE_FILE": "/etc/kube-agents-resolved/resolved-scope.json",
			"KUBEAGENTS_SCOPE_CLUSTERS_FILE": "/etc/kube-agents-scope-clusters/scope-clusters.json.gz",
			"KUBEAGENTS_MANAGEMENT_PROJECT":  "real-proj",
			"EVENT_WATCHER_CLUSTER_LOCATION": "us-central1",
		}
		for name, wantVal := range want {
			got := envEntriesNamed(auth.Env, name)
			if len(got) != 1 || got[0].Value != wantVal {
				t.Errorf("%s = %+v, want single operator value %q", name, got, wantVal)
			}
		}
	})

	t.Run("kind harness rejects spoofed management project and location", func(t *testing.T) {
		agent := a2aTestAgent()
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
			ProjectID:   "kind",
			Location:    kindLocation,
			ClusterName: "kind-dev",
		}
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: spoofed}
		auth := buildAgentAPIAuthSidecar(agent, "/opt/data")

		for _, name := range []string{"KUBEAGENTS_MANAGEMENT_PROJECT", "EVENT_WATCHER_CLUSTER_LOCATION"} {
			if got := envEntriesNamed(auth.Env, name); len(got) != 0 {
				t.Errorf("spec.deployment.env spoofed %s on kind: %+v", name, got)
			}
		}
	})

	t.Run("credential broker also drops all five reserved names", func(t *testing.T) {
		agent := a2aTestAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: spoofed}
		broker := buildCredentialProxyContainer(agent)

		for _, e := range spoofed {
			if got := envEntriesNamed(broker.Env, e.Name); len(got) != 0 {
				t.Errorf("spec.deployment.env leaked %s into credential-proxy: %+v", e.Name, got)
			}
		}
	})
}
