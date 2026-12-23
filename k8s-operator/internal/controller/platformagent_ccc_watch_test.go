/*
Copyright 2026 Google LLC.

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
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func agentWithCapacityMetrics(enabled *bool) *agentv1alpha1.PlatformAgent {
	a := newTestPlatformAgent()
	a.Spec.Harness = &agentv1alpha1.HarnessSpec{
		EventWatcher: &agentv1alpha1.EventWatcherSpec{
			CapacityMetricsEnabled: enabled,
		},
	}
	return a
}

func TestCapacityMetricsDefaultsOffAndRendersCCCWatchJSON(t *testing.T) {
	cases := []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		want  string
	}{
		{
			name:  "no harness",
			agent: newTestPlatformAgent(),
			want:  "{\"capacityMetricsEnabled\":false}\n",
		},
		{
			name:  "no eventWatcher block",
			agent: agentWithEventWatcher(nil),
			want:  "{\"capacityMetricsEnabled\":false}\n",
		},
		{
			name:  "nil capacityMetricsEnabled",
			agent: agentWithCapacityMetrics(nil),
			want:  "{\"capacityMetricsEnabled\":false}\n",
		},
		{
			name:  "explicit false",
			agent: agentWithCapacityMetrics(ptr.To(false)),
			want:  "{\"capacityMetricsEnabled\":false}\n",
		},
		{
			name:  "explicit true",
			agent: agentWithCapacityMetrics(ptr.To(true)),
			want:  "{\"capacityMetricsEnabled\":true}\n",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cm := buildEventWatcherAlertExcludeConfigMap(tc.agent)
			if got := cm.Data[eventWatcherCCCWatchKey]; got != tc.want {
				t.Errorf("ccc-watch.json = %q, want %q", got, tc.want)
			}
			// rules.json stays untouched alongside ccc-watch.json.
			if got := cm.Data[eventWatcherAlertExcludeKey]; got != "" {
				t.Errorf("rules.json = %q, want empty", got)
			}
		})
	}
}

func TestCapacityMetricsAndHoldChangesLeaveGatewayPodTemplate(t *testing.T) {
	base := newTestPlatformAgent()
	base.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	want := gatewayTemplate(t, base)

	cases := map[string]*agentv1alpha1.PlatformAgent{
		"capacityMetricsEnabled false": agentWithCapacityMetrics(ptr.To(false)),
		"capacityMetricsEnabled true":  agentWithCapacityMetrics(ptr.To(true)),
		"hold all": func() *agentv1alpha1.PlatformAgent {
			a := base.DeepCopy()
			a.Spec.Hold = &agentv1alpha1.HoldSpec{All: true, Reason: "maintenance"}
			return a
		}(),
		"hold single cluster": func() *agentv1alpha1.PlatformAgent {
			a := base.DeepCopy()
			a.Spec.Hold = &agentv1alpha1.HoldSpec{
				Clusters: []agentv1alpha1.ScopeClusterRef{heldCluster("p1", "us-central1", "c1")},
			}
			return a
		}(),
	}
	for name, agent := range cases {
		t.Run(name, func(t *testing.T) {
			if got := gatewayTemplate(t, agent); !reflect.DeepEqual(got, want) {
				t.Errorf("gateway pod template changed for %s", name)
			}
		})
	}
}

func TestAgentAPIAuthMountsHoldAndWiresCCCWatchEnv(t *testing.T) {
	agent := newTestPlatformAgent()
	sidecar := buildAgentAPIAuthSidecar(agent, "/opt/data")
	volumes := buildAgentAPIAuthVolumes(agent)

	if got := alertExcludeEnv(agent, watcherCCCWatchConfigFileEnv); len(got) != 1 || got[0].Value != "/etc/kube-agents/event-watcher/ccc-watch.json" {
		t.Errorf("WATCHER_CCC_WATCH_CONFIG_FILE = %+v, want mounted ccc-watch.json path", got)
	}
	if got := alertExcludeEnv(agent, watcherHoldFileEnvVar); len(got) != 1 || got[0].Value != "/etc/kube-agents/hold/hold.json" {
		t.Errorf("WATCHER_HOLD_FILE = %+v, want mounted hold.json path", got)
	}

	var holdMounts []corev1.VolumeMount
	for _, m := range sidecar.VolumeMounts {
		if m.Name == eventWatcherHoldVolumeName {
			holdMounts = append(holdMounts, m)
		}
	}
	if len(holdMounts) != 1 || holdMounts[0].MountPath != "/etc/kube-agents/hold" || holdMounts[0].SubPath != "" || !holdMounts[0].ReadOnly {
		t.Errorf("hold mounts on agent-api-auth = %+v, want single read-only directory mount without subPath", holdMounts)
	}

	var holdVols []corev1.Volume
	for _, v := range volumes {
		if v.Name == eventWatcherHoldVolumeName {
			holdVols = append(holdVols, v)
		}
	}
	if len(holdVols) != 1 || holdVols[0].ConfigMap == nil || holdVols[0].ConfigMap.Name != agent.Name+"-hold" ||
		holdVols[0].ConfigMap.Optional == nil || !*holdVols[0].ConfigMap.Optional ||
		holdVols[0].ConfigMap.DefaultMode == nil || *holdVols[0].ConfigMap.DefaultMode != holdFileMode ||
		len(holdVols[0].ConfigMap.Items) != 1 || holdVols[0].ConfigMap.Items[0].Key != "hold.json" || holdVols[0].ConfigMap.Items[0].Path != "hold.json" {
		t.Errorf("hold volumes on agent-api-auth = %+v, want optional <agent>-hold ConfigMap with hold.json item", holdVols)
	}

	if !GatewayVolumeNameReserved(agent, eventWatcherHoldVolumeName) {
		t.Errorf("GatewayVolumeNameReserved(%q) = false, want true", eventWatcherHoldVolumeName)
	}
}

func TestCCCWatchAndHoldEnvVarsAreReservedInMerge(t *testing.T) {
	merged := mergeCredentialProxyEnv(nil, []corev1.EnvVar{
		{Name: watcherCCCWatchConfigFileEnv, Value: "/tmp/evil.json"},
		{Name: watcherHoldFileEnvVar, Value: "/dev/null"},
	})
	for _, name := range []string{watcherCCCWatchConfigFileEnv, watcherHoldFileEnvVar} {
		if _, count := envValueCount(merged, name); count != 0 {
			t.Errorf("%s survived mergeCredentialProxyEnv from spec.deployment.env", name)
		}
	}
}

func TestCCCWatchAndHoldEnvNamesMatchStartServices(t *testing.T) {
	script, err := os.ReadFile(filepath.Join("..", "..", "..", "deploy", "shared", "start-services.sh"))
	if err != nil {
		t.Fatalf("read start-services.sh: %v", err)
	}
	for _, want := range []string{
		`--ccc-watch-config-file="${` + watcherCCCWatchConfigFileEnv + `:-}"`,
		`--hold-file="${` + watcherHoldFileEnvVar + `:-}"`,
	} {
		if !strings.Contains(string(script), want) {
			t.Errorf("start-services.sh does not pass %s", want)
		}
	}
}
