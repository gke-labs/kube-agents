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

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The port findings_listener.py binds (its LISTEN_PORT).
const findingsListenerTestPort = int32(8701)

// The operator renders nothing for the listener: none of its names on a
// container of the gateway pod or of the broker, and no container port.
func TestFindingsListenerIsNotRendered(t *testing.T) {
	agent := reportStoreAgent("")
	containers := buildDeployment(agent, "", "", "", "", nil, renderOptions{}).Spec.Template.Spec.Containers
	containers = append(containers, buildAgentAPIAuthSidecar(agent, "/opt/data"), buildCredentialProxyContainer(agent))
	for _, c := range containers {
		for _, name := range findingsListenerEnvNames {
			if value, ok := storeEnvValue(c.Env, name); ok {
				t.Errorf("container %s carries %s=%q", c.Name, name, value)
			}
		}
		for _, p := range c.Ports {
			if p.ContainerPort == findingsListenerTestPort {
				t.Errorf("container %s declares the listener's port", c.Name)
			}
		}
	}
}

// A CR cannot set a name of the listener, or of the broker's two, through
// spec.deployment.env.
func TestFindingsListenerEnvIsReserved(t *testing.T) {
	const fromTheCR = "from-the-cr"
	names := append(append([]string{}, findingsListenerEnvNames...), findingsReadEnvNames...)
	if len(findingsListenerEnvNames) != 6 || len(findingsReadEnvNames) != 2 {
		t.Fatalf("the reserved names are %q and %q, want the switch, the subject, the prefix and the three keys, then the address and the allowlist",
			findingsListenerEnvNames, findingsReadEnvNames)
	}
	agent := reportStoreAgent("")
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
	for _, name := range names {
		agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: name, Value: fromTheCR})
	}
	reserved := map[string]bool{}
	for _, name := range findingsListenerEnvNames {
		reserved[name] = true
	}
	for _, name := range []string{"FINDINGS_LISTENER_API_KEY", "FINDINGS_LISTENER_EVENTS_API_KEY", "FINDINGS_LISTENER_RECORD_INSERT_API_KEY"} {
		if !reserved[name] {
			t.Errorf("%s is not reserved", name)
		}
	}
	for _, env := range [][]corev1.EnvVar{buildAgentAPIAuthEnv(agent), buildCredentialProxyContainer(agent).Env} {
		for _, e := range env {
			if e.Value == fromTheCR {
				t.Errorf("spec.deployment.env set %s", e.Name)
			}
		}
	}
}
