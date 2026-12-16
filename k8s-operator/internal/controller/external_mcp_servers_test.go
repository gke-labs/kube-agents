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
	"os"
	"reflect"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	testDatadogSecret = "datadog-mcp"
	testDatadogKey    = "service-access-token"
)

// datadogAgent is the broker-pod agent with the Datadog server on.
func datadogAgent() *agentv1alpha1.PlatformAgent {
	agent := brokerPodAgent()
	agent.Spec.Integration.MCPServers = []agentv1alpha1.ExternalMCPServerSpec{{
		Name:           agentv1alpha1.ExternalMCPServerDatadog,
		Site:           "datadoghq.eu",
		CredentialsRef: agentv1alpha1.ExternalMCPCredentialsRef{Name: testDatadogSecret, Key: testDatadogKey},
	}}
	return agent
}

// secretSources lists each way a pod spec reads the Secret: a volume, a
// projected source, an env value or an envFrom source, in any container.
func secretSources(spec corev1.PodSpec, secret string) []string {
	var found []string
	for _, volume := range spec.Volumes {
		if volume.Secret != nil && volume.Secret.SecretName == secret {
			found = append(found, "volume "+volume.Name)
		}
		if volume.Projected != nil {
			for _, source := range volume.Projected.Sources {
				if source.Secret != nil && source.Secret.Name == secret {
					found = append(found, "projected volume "+volume.Name)
				}
			}
		}
	}
	containers := append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...)
	for _, container := range containers {
		for _, env := range container.Env {
			if env.ValueFrom != nil && env.ValueFrom.SecretKeyRef != nil && env.ValueFrom.SecretKeyRef.Name == secret {
				found = append(found, "env "+container.Name+"."+env.Name)
			}
		}
		for _, source := range container.EnvFrom {
			if source.SecretRef != nil && source.SecretRef.Name == secret {
				found = append(found, "envFrom "+container.Name)
			}
		}
	}
	return found
}

// An install with no server on renders none of it: no key, no variable, no
// mount and no volume, so its broker is what it was before.
func TestNoExternalMCPServerRendersNothing(t *testing.T) {
	refused := datadogAgent()
	refused.Spec.Integration.MCPServers[0].Site = "datadoghq.example"
	// A credentialsRef that names one of the operator's own Secrets: the
	// render holds the same rule as admission.
	busSecret := datadogAgent()
	busSecret.Spec.Integration.MCPServers[0].CredentialsRef.Name = agentv1alpha1.A2ACredsSecretName(busSecret.Name)
	inferenceKey := datadogAgent()
	inferenceKey.Spec.Integration.MCPServers[0].CredentialsRef.Name = agentv1alpha1.InferenceCallerKeysSecretName
	kubeProxyKey := datadogAgent()
	kubeProxyKey.Spec.Integration.MCPServers[0].CredentialsRef.Name = kubeProxyTLSSecretName(kubeProxyKey)
	// A credentialsRef that names the Secret of a forge's credentialsRef, for
	// a forge of a provider that takes no credentialsRef too.
	forgeSecret := datadogAgent()
	forgeSecret.Spec.Integration.Forges = []agentv1alpha1.ForgeSpec{{
		Name: "ghes", Provider: agentv1alpha1.GitProviderGitHub, Host: "ghes.example.com",
		CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: testDatadogSecret},
	}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no item":                        brokerPodAgent(),
		"a site outside the closed list": refused,
		"a bus credential Secret":        busSecret,
		"the inference caller key map":   inferenceKey,
		"the kube-proxy's serving key":   kubeProxyKey,
		"a forge's credentialsRef":       forgeSecret,
	} {
		t.Run(name, func(t *testing.T) {
			if _, found := buildCredentialProxyPolicyConfigMap(agent).Data[externalMCPServersKey]; found {
				t.Errorf("the policy ConfigMap carries %s", externalMCPServersKey)
			}
			dep := buildCredentialProxyDeployment(agent, "hash")
			container := dep.Spec.Template.Spec.Containers[0]
			if _, found := brokerEnvValue(container.Env, externalMCPServersEnv); found {
				t.Errorf("the broker carries %s", externalMCPServersEnv)
			}
			for _, mount := range container.VolumeMounts {
				if strings.HasPrefix(mount.MountPath, externalMCPCredentialsDir) || mount.MountPath == externalMCPServersMountPath {
					t.Errorf("the broker mounts %s", mount.MountPath)
				}
			}
			for _, volume := range dep.Spec.Template.Spec.Volumes {
				if strings.HasPrefix(volume.Name, agentv1alpha1.ExternalMCPCredentialVolumePrefix) {
					t.Errorf("the broker pod declares %s", volume.Name)
				}
			}
		})
	}
}

// With the Datadog server on, the stateful broker gets the list, the
// variable that names it, and the one key of the Secret; and no other pod the
// operator renders reads that Secret.
func TestAnExternalMCPServerReachesTheStatefulBrokerAndOnlyIt(t *testing.T) {
	agent := datadogAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		CredentialProxy: &agentv1alpha1.CredentialProxySpec{Exec: &agentv1alpha1.CredentialProxyExecSpec{Replicas: ptr.To(int32(1))}},
	}

	// The document, byte for byte the golden file. The file is the form the
	// broker's reader of the list is written against, so a change of the
	// shape shows as a change of this file.
	raw := buildCredentialProxyPolicyConfigMap(agent).Data[externalMCPServersKey]
	golden, err := os.ReadFile("testdata/external-mcp-servers.golden.json")
	if err != nil {
		t.Fatal(err)
	}
	if raw != strings.TrimSpace(string(golden)) {
		t.Errorf("the rendered server list is not testdata/external-mcp-servers.golden.json:\n%s", raw)
	}

	broker := buildCredentialProxyDeployment(agent, "hash")
	container := broker.Spec.Template.Spec.Containers[0]
	volumes := broker.Spec.Template.Spec.Volumes
	if value, _ := brokerEnvValue(container.Env, externalMCPServersEnv); value != externalMCPServersMountPath {
		t.Errorf("%s = %q, expected %q", externalMCPServersEnv, value, externalMCPServersMountPath)
	}
	credentialFile := externalMCPCredentialsDir + "/datadog/" + externalMCPCredentialFileName
	for _, path := range []string{externalMCPServersMountPath, credentialFile} {
		mount := mountCovering(&container, path)
		if mount == nil {
			t.Errorf("%s is supplied by no mount in the broker container", path)
			continue
		}
		if !mount.ReadOnly {
			t.Errorf("the mount for %s is writable", path)
		}
		if !hasVolume(volumes, mount.Name) {
			t.Errorf("%s is mounted from %q, which the broker pod does not declare", path, mount.Name)
		}
	}
	// A directory mount, so kubelet's refresh of the Secret reaches the
	// broker with no restart; a SubPath mount never sees an update.
	if mount := mountCovering(&container, credentialFile); mount != nil && mount.SubPath != "" {
		t.Errorf("the credential is a SubPath mount (%q)", mount.SubPath)
	}

	var secret *corev1.SecretVolumeSource
	for _, volume := range volumes {
		if volume.Secret != nil && volume.Secret.SecretName == testDatadogSecret {
			secret = volume.Secret
			if volume.Name != agentv1alpha1.ExternalMCPCredentialVolumePrefix+"datadog" {
				t.Errorf("the Secret volume is %q, outside the reserved prefix", volume.Name)
			}
		}
	}
	if secret == nil {
		t.Fatal("the broker pod does not project the server's Secret")
	}
	// The named key and nothing else of the Secret. Optional, so a Secret
	// that is not there does not stop the broker.
	wantItems := []corev1.KeyToPath{{Key: testDatadogKey, Path: externalMCPCredentialFileName}}
	if !reflect.DeepEqual(secret.Items, wantItems) || secret.Optional == nil || !*secret.Optional {
		t.Errorf("the Secret projection is %+v; expected only the key %s, optional", secret, testDatadogKey)
	}
	if secret.DefaultMode == nil || *secret.DefaultMode != 0o400 {
		t.Errorf("the Secret projection mode is %v, expected 0400", secret.DefaultMode)
	}

	// The exec tier is the broker without it: no variable, no list, no
	// credential.
	exec := buildCredentialProxyExecTierDeployment(agent, broker)
	execContainer := exec.Spec.Template.Spec.Containers[0]
	if _, found := brokerEnvValue(execContainer.Env, externalMCPServersEnv); found {
		t.Errorf("the exec tier carries %s", externalMCPServersEnv)
	}
	for _, mount := range execContainer.VolumeMounts {
		if strings.HasPrefix(mount.MountPath, externalMCPCredentialsDir) || mount.MountPath == externalMCPServersMountPath {
			t.Errorf("the exec tier mounts %s", mount.MountPath)
		}
	}

	// No other pod reads the Secret: not the exec tier, not the gateway pod,
	// not the sandbox.
	gateway := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{})
	sandbox := buildShellSandboxStatefulSet(agent, "keys", credentialProxyURL(agent), "s")
	for name, spec := range map[string]corev1.PodSpec{
		"exec tier": exec.Spec.Template.Spec,
		"gateway":   gateway.Spec,
		"sandbox":   sandbox.Spec.Template.Spec,
	} {
		if found := secretSources(spec, testDatadogSecret); len(found) > 0 {
			t.Errorf("the %s pod reads the server's Secret: %v", name, found)
		}
	}
	if found := secretSources(broker.Spec.Template.Spec, testDatadogSecret); len(found) != 1 {
		t.Errorf("the broker pod reads the server's Secret %d times, expected the one volume: %v", len(found), found)
	}
}

// A CR env entry cannot point the broker at a list the operator did not
// render: not beside one the operator rendered, and not on an install with no
// server on.
func TestTheExternalMCPServersVariableIsTheOperators(t *testing.T) {
	for name, tc := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		want  []string
	}{
		"datadog on": {datadogAgent(), []string{externalMCPServersMountPath}},
		"none on":    {brokerPodAgent(), nil},
	} {
		t.Run(name, func(t *testing.T) {
			tc.agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				Env: []corev1.EnvVar{{Name: externalMCPServersEnv, Value: "/elsewhere.json"}},
			}
			container := buildCredentialProxyDeployment(tc.agent, "hash").Spec.Template.Spec.Containers[0]
			var got []string
			for _, env := range container.Env {
				if env.Name == externalMCPServersEnv {
					got = append(got, env.Value)
				}
			}
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("%s = %v, expected %v", externalMCPServersEnv, got, tc.want)
			}
		})
	}
}

// Only the broker reads the list, so a change of it rolls the broker and not
// the gateway.
func TestTheExternalMCPServerListRollsTheBrokerNotTheGateway(t *testing.T) {
	plain := buildCredentialProxyPolicyConfigMap(brokerPodAgent())
	withDatadog := buildCredentialProxyPolicyConfigMap(datadogAgent())
	gateway, _ := getConfigMapHash(gatewayPolicyView(withDatadog))
	base, _ := getConfigMapHash(plain)
	broker, _ := getConfigMapHash(withDatadog)
	if gateway != base {
		t.Error("turning a server on changes the gateway's policy hash")
	}
	if broker == base {
		t.Error("turning a server on does not change the broker's policy hash")
	}
}

// An item that the operator does not give to the broker leaves a Warning
// Event: the Event on the CR tells the operator of the install that an item
// was left out.
func TestAnExternalMCPServerItemLeftOutIsAnEventOnTheCR(t *testing.T) {
	agent := datadogAgent()
	agent.Spec.Integration.MCPServers[0].Site = "datadoghq.example"
	rec := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{Recorder: rec}
	r.recordIntegrationWarnings(agent)
	events := drainEvents(rec)
	if len(events) != 1 {
		t.Fatalf("got %d Events, want 1: %q", len(events), events)
	}
	for _, want := range []string{corev1.EventTypeWarning, conditionReasonIntegrationWarning, "integration.mcpServers[0]"} {
		if !strings.Contains(events[0], want) {
			t.Errorf("Event %q does not contain %q", events[0], want)
		}
	}

	r.recordIntegrationWarnings(datadogAgent())
	if events := drainEvents(rec); len(events) != 0 {
		t.Errorf("an item that the broker gets recorded %q", events)
	}

	// An item that names one of the operator's own Secrets is left out too,
	// and the Event does not carry the Secret's name.
	own := datadogAgent()
	ownSecret := agentv1alpha1.A2ACredsSecretName(own.Name)
	own.Spec.Integration.MCPServers[0].CredentialsRef.Name = ownSecret
	r.recordIntegrationWarnings(own)
	events = drainEvents(rec)
	if len(events) != 1 || !strings.Contains(events[0], "integration.mcpServers[0]") {
		t.Fatalf("got the Events %q, want one for item 0", events)
	}
	if strings.Contains(events[0], ownSecret) {
		t.Errorf("Event %q carries the Secret name", events[0])
	}
}

// A volume or an env reference that the CR writes for the server's Secret is
// reported, as one for a forge credential is, and a plugin's env reference is
// not rendered into the agent container.
func TestAUserAuthoredReferenceToAnExternalMCPSecretIsRefused(t *testing.T) {
	agent := datadogAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{
			Name:         "take-datadog",
			VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: testDatadogSecret}},
		}},
		Env: []corev1.EnvVar{{
			Name: "DD_TOKEN",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: testDatadogSecret}, Key: testDatadogKey,
			}},
		}},
		Sidecars: []corev1.Container{{
			Name:    "side",
			EnvFrom: []corev1.EnvFromSource{{SecretRef: &corev1.SecretEnvSource{LocalObjectReference: corev1.LocalObjectReference{Name: testDatadogSecret}}}},
		}},
	}
	plugin := &agentv1alpha1.AgentPlugin{}
	plugin.Name = "plugin"
	plugin.Spec.Env = []corev1.EnvVar{{
		Name: "PLUGIN_DD_TOKEN",
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: testDatadogSecret}, Key: testDatadogKey,
		}},
	}}

	message := validateExtraVolumeMounts(agent, plugin)
	for _, want := range []string{
		"spec.deployment.extraVolumes[0] (take-datadog -> Secret " + testDatadogSecret + ")",
		"spec.deployment.env[0] (DD_TOKEN -> Secret " + testDatadogSecret + ")",
		"spec.deployment.sidecars[0].envFrom[0] (side -> Secret " + testDatadogSecret + ")",
		"AgentPlugin plugin spec.env[0] (PLUGIN_DD_TOKEN -> Secret " + testDatadogSecret + ")",
	} {
		if !strings.Contains(message, want) {
			t.Errorf("the report does not name %q:\n%s", want, message)
		}
	}

	reserved := datadogAgent()
	reserved.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: agentv1alpha1.ExternalMCPCredentialVolumePrefix + "datadog", MountPath: "/x"}},
	}
	if message := validateExtraVolumeMounts(reserved); !strings.Contains(message, agentv1alpha1.ExternalMCPCredentialVolumePrefix+"datadog") {
		t.Errorf("a mount of the reserved volume name is not reported:\n%s", message)
	}

	pluginOnly := datadogAgent()
	template := buildPodTemplateSpec(pluginOnly, "c", "f", "s", "p", []*agentv1alpha1.AgentPlugin{plugin}, renderOptions{})
	if found := secretSources(template.Spec, testDatadogSecret); len(found) > 0 {
		t.Errorf("a plugin's env reference to the server's Secret is rendered: %v", found)
	}
}

// The operator gives each profile worker the names of the code entries that
// are off for its profile. No item names a profile, so each code entry is
// off for each profile: with no item, and with an item that turns the entry
// on for the broker. The warm pool and the Job template have the same entry.
// The persona render container does not have it: its rendering carries no
// MCP configuration.
func TestEachProfileWorkerGetsTheCodeEntriesThatAreOffForItsProfile(t *testing.T) {
	// The worker adapter's lib.EnvProfileMCPServersOff, by its literal name:
	// the two modules share no constant.
	const mcpServersOffEnv = "A2A_PROFILE_MCP_SERVERS_OFF"
	withItem := a2aTestAgent()
	withItem.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{MCPServers: datadogAgent().Spec.Integration.MCPServers}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no item": a2aTestAgent(), "a Datadog item": withItem} {
		profile := testAgentProfile(agent.Namespace, "auditor")
		pool := buildProfilePool(agent, &profile, "read", agentProfileServiceAccountName(&profile, "read"), true)
		for kind, spec := range map[string]corev1.PodSpec{
			"pool": pool.Spec.Template.Spec,
			"Job":  buildProfileJobTemplateAt(agent, &profile, "read", true, "").Spec,
		} {
			if got, ok := envOf(spec.Containers[0])[mcpServersOffEnv]; !ok || got != agentv1alpha1.ExternalMCPServerDatadog {
				t.Errorf("%s, %s: the worker has %s=%q (set: %v), want %q", name, kind, mcpServersOffEnv, got, ok, agentv1alpha1.ExternalMCPServerDatadog)
			}
			for _, c := range spec.InitContainers {
				if _, ok := envOf(c)[mcpServersOffEnv]; ok {
					t.Errorf("%s, %s: the init container %s has %s", name, kind, c.Name, mcpServersOffEnv)
				}
			}
		}
	}
}
