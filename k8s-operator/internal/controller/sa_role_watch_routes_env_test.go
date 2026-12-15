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

// The chart turns the broker's sa-role-watch routes on (#5622) with this
// variable in the PlatformAgent's spec.deployment.env, where it also renders
// the helpers profile's admission policy (charts/kube-agents/templates/
// platform-agent-cr.yaml, kube-agents.helpersScriptPinShips). The operator
// passes it to the broker container once, with an outbound proxy set or not.
const saRoleWatchRoutesEnv = "CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES"

func TestTheSaRoleWatchSwitchReachesTheBrokerFromDeploymentEnv(t *testing.T) {
	plain := reportStoreAgent("")
	plain.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: saRoleWatchRoutesEnv, Value: "1"}}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no proxy": plain, "a proxy": withProxy(plain)} {
		if value, count := envValueCount(buildCredentialProxyContainer(agent).Env, saRoleWatchRoutesEnv); count != 1 || value != "1" {
			t.Errorf("%s: the broker container has %s %d times (value %q), want once with 1", name, saRoleWatchRoutesEnv, count, value)
		}
	}
	off := reportStoreAgent("")
	if _, count := envValueCount(buildCredentialProxyContainer(off).Env, saRoleWatchRoutesEnv); count != 0 {
		t.Errorf("the broker container has %s with no spec.deployment.env entry", saRoleWatchRoutesEnv)
	}
}
